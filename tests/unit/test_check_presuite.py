"""Tests for the PS/PP command boundary."""

from __future__ import annotations

import ast
import ctypes
import hashlib
import importlib.util
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

import pytest
from scripts.flight import check_presuite
from scripts.install_agent_system import write_motor_destination_link

from tests._espera import TOPE_COLGADO_S, vence_tras


ROOT = Path(__file__).resolve().parents[2]


def _pid_is_alive(pid: int) -> bool:
    """Before: ``pid`` is a process started by the current test.
    During: query its state without sending a probe signal on Windows.
    After: return whether the process is still active.
    """
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        try:
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_pid(pid: int) -> None:
    """Before: ``pid`` belongs to a child started by this test.
    During: terminate that exact PID using a platform-specific primitive.
    After: return after requesting termination, without name-based killing.
    """
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x0001, False, pid)
        if not handle:
            return
        try:
            kernel32.TerminateProcess(handle, 1)
        finally:
            kernel32.CloseHandle(handle)
        return
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def _read_pid(path: Path) -> int | None:
    """Before: a helper child may have written one PID file.
    During: read and validate the decimal PID if the file is complete.
    After: return the PID or ``None`` while the child is still starting.
    """
    try:
        value = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return int(value) if value.isdigit() else None


def _cleanup_pids(*paths: Path) -> None:
    """Before: PID files identify only processes created by the test.
    During: terminate each still-active PID directly.
    After: no named process-wide kill is attempted.
    """
    for path in paths:
        pid = _read_pid(path)
        if pid is not None and _pid_is_alive(pid):
            _terminate_pid(pid)


def test_e01_run_replaces_invalid_stdout_bytes_without_losing_text(tmp_path):
    """Before: a real child emits one invalid UTF-8 byte in stdout.
    During: compare ``_run`` with an explicit cp1252/strict mutant helper.
    After: UTF-8 replacement preserves the surrounding output and the mutant
        demonstrably loses the invalid stream instead.
    """
    code = r"import sys; sys.stdout.buffer.write(b'abc\x8ddef\n')"
    rc, output, _ = check_presuite._run([sys.executable, "-c", code], tmp_path)

    def cp1252_strict_output() -> str | None:
        try:
            mutant = subprocess.run(
                [sys.executable, "-c", code],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                encoding="cp1252",
                errors="strict",
                check=False,
            )
        except UnicodeDecodeError:
            return None
        return mutant.stdout

    assert rc == 0
    assert isinstance(output, str)
    assert "abc" in output and "def" in output and "\ufffd" in output
    assert cp1252_strict_output() in (None, "")


def test_e02_run_preserves_valid_utf8_characters_exactly(tmp_path):
    """Before: a real child emits UTF-8 bytes for accented characters.
    During: run the production boundary and an explicit cp1252 mutant.
    After: production output equals the original text, while the mutant is
        deterministic mojibake.
    """
    expected = "caf\u00e9 \u00f1\n"
    code = r"import sys; sys.stdout.buffer.write(b'caf\xc3\xa9 \xc3\xb1\n')"
    rc, output, _ = check_presuite._run([sys.executable, "-c", code], tmp_path)
    mutant = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="cp1252",
        errors="strict",
        check=False,
    )

    assert rc == 0
    assert output == expected
    assert mutant.stdout != expected
    assert "\u00c3\u00a9" in mutant.stdout and "\u00c3\u00b1" in mutant.stdout


def test_e03_run_preserves_child_rc_with_invalid_stderr_bytes(tmp_path):
    """Before: a real child writes an invalid stderr byte and exits nonzero.
    During: capture it through the production ``_run`` boundary.
    After: the real child rc survives and stderr contains the replacement
        character rather than becoming unavailable.
    """
    code = r"import sys; sys.stderr.buffer.write(b'\x8d'); sys.exit(3)"
    rc, output, _ = check_presuite._run([sys.executable, "-c", code], tmp_path)

    assert rc == 3
    assert isinstance(output, str)
    assert "\ufffd" in output


def test_e04_run_concatenates_streams_and_writes_complete_evidence(tmp_path):
    """Before: a real child writes ordinary stdout and invalid stderr bytes.
    During: concatenate the production output and persist it as evidence.
    After: the evidence round-trip retains both streams and the replacement
        character under UTF-8.
    """
    code = (
        r"import sys; sys.stdout.write('out'); "
        r"sys.stderr.buffer.write(b'\x8d')"
    )
    rc, output, _ = check_presuite._run([sys.executable, "-c", code], tmp_path)
    evidence_dir = tmp_path / "evidence"
    check_presuite._write_evidence(evidence_dir, "combined", output)
    evidence = (evidence_dir / "combined.log").read_text(encoding="utf-8")

    assert rc == 0
    assert "out" in output and "\ufffd" in output
    assert evidence == output


def test_p29_e09_run_oserror_is_127_with_diagnostic(tmp_path, monkeypatch):
    """Before: process creation can fail at the bounded seam.
    During: make that failure explicit for ``_run``.
    After: return rc 127 and the original diagnostic without raising.
    """

    def unavailable(*_args, **_kwargs):
        raise OSError("subprocess unavailable")

    monkeypatch.setattr(check_presuite, "run_bounded", unavailable)
    rc, output, duration = check_presuite._run(["synthetic"], tmp_path)

    assert rc == 127
    assert "subprocess unavailable" in output
    assert duration >= 0


def test_p29_e09_real_run_bounded_oserror_is_127(tmp_path):
    """Before: an executable may be absent at the real bounded seam.
    During: invoke ``_run`` without replacing ``run_bounded``.
    After: return rc 127 when process creation raises ``OSError``.
    """
    missing = tmp_path / "missing-executable"

    rc, output, duration = check_presuite._run([str(missing)], tmp_path)

    assert rc == 127
    assert output
    assert duration >= 0


def test_e05_every_check_presuite_subprocess_capture_has_exact_encoding_contract():
    """Before: every subprocess capture must use the bounded boundary.
    During: inspect encoding, errors, owners, and the two approved timeout contracts.
    After: the registry probe alone uses its short bound and all other calls use PS.
    """
    source = (ROOT / "scripts" / "flight" / "check_presuite.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    captures = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_bounded"
    ]
    owners = {}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                owners[node] = function.name

    assert captures, "no hay llamadas a run_bounded"
    registry_calls = [
        capture
        for capture in captures
        if owners.get(capture) == "_ps13_current_registry"
    ]
    assert len(registry_calls) == 1, "e-05 llamadas del registro: visto=" + repr(
        len(registry_calls)
    )
    assert (
        isinstance(check_presuite.PS13_REGISTRY_TIMEOUT_S, int)
        and not isinstance(check_presuite.PS13_REGISTRY_TIMEOUT_S, bool)
        and 1 <= check_presuite.PS13_REGISTRY_TIMEOUT_S <= 60
    ), "e-05 tope: visto=" + repr(check_presuite.PS13_REGISTRY_TIMEOUT_S)
    for capture in captures:
        kwargs = {keyword.arg: keyword.value for keyword in capture.keywords}
        assert isinstance(kwargs.get("encoding"), ast.Constant), (
            f"linea {capture.lineno}: encoding no es constante"
        )
        assert kwargs["encoding"].value == "utf-8", (
            f"linea {capture.lineno}: encoding no es utf-8"
        )
        assert isinstance(kwargs.get("errors"), ast.Constant), (
            f"linea {capture.lineno}: errors no es constante"
        )
        assert kwargs["errors"].value == "replace", (
            f"linea {capture.lineno}: errors no es replace"
        )
        assert isinstance(kwargs.get("timeout_s"), ast.Name), (
            f"linea {capture.lineno}: timeout_s no es un nombre"
        )
        expected_timeout = (
            "PS13_REGISTRY_TIMEOUT_S"
            if owners.get(capture) == "_ps13_current_registry"
            else "STEP_TIMEOUT_S"
        )
        assert kwargs["timeout_s"].id == expected_timeout, (
            f"linea {capture.lineno}: timeout_s no es {expected_timeout}"
        )


def test_p29_e05_run_real_bounded_normalizes_cr_and_replaces_invalid_utf8(
    tmp_path,
):
    """Before: ``_run`` receives output from a real short-lived child.
    During: compare CRLF and lone-CR streams containing invalid UTF-8 bytes.
    After: both forms preserve rc and normalize to the same replacement text.
    """
    payloads = (r"uno\r\ndos\rfin\xe9\x81", r"uno\rdos\rfin\xe9\x81")
    results = []
    for payload in payloads:
        code = f"import sys; sys.stdout.buffer.write(b'{payload}'); sys.exit(7)"
        results.append(check_presuite._run([sys.executable, "-c", code], tmp_path)[:2])

    expected = "uno\ndos\nfin\ufffd"
    assert results == [(7, expected), (7, expected)]


def test_p29_e01_no_direct_subprocess_capture_outside_bounded_seams():  # noqa: C901
    """Before: process capture is centralized in the two bounded modules.
    During: inspect every direct ``subprocess.run`` and ``Popen`` call by AST.
    After: only the bounded seam and Windows tree-kill taskkill remain allowed.
    """
    paths = (
        ROOT / "scripts" / "flight" / "check_presuite.py",
        ROOT / "scripts" / "flight" / "close_pipeline.py",
    )
    violations = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        owners = {}
        for function in ast.walk(tree):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(function):
                    owners[node] = function.name
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            if (
                not isinstance(node.func.value, ast.Name)
                or node.func.value.id != "subprocess"
            ):
                continue
            if node.func.attr not in {"run", "Popen"}:
                continue
            owner = owners.get(node)
            if owner == "run_bounded":
                continue
            if (
                owner == "_kill_process_tree"
                and node.func.attr == "run"
                and any(keyword.arg == "timeout" for keyword in node.keywords)
            ):
                continue
            violations.append(f"{path.name}:{node.lineno}:{owner}:{node.func.attr}")
    assert violations == []


def test_p29_e01_wait_baseexception_kills_tree_and_reraises(tmp_path, monkeypatch):
    """Before: ``wait`` may be interrupted by a non-timeout BaseException.
    During: provide a finite fake process and record the tree-kill request.
    After: the original exception is reraised only after cleanup is attempted.
    """

    class InterruptedProcess:
        pid = 12345
        returncode = None

        def wait(self, timeout=None):
            raise KeyboardInterrupt

    killed = []
    monkeypatch.setattr(
        check_presuite.subprocess, "Popen", lambda *a, **k: InterruptedProcess()
    )
    monkeypatch.setattr(
        check_presuite,
        "_kill_process_tree",
        lambda process: killed.append(process) or True,
    )

    with pytest.raises(KeyboardInterrupt):
        check_presuite.run_bounded(
            ["synthetic"],
            cwd=tmp_path,
            timeout_s=1,
            encoding="utf-8",
            errors="replace",
        )

    assert len(killed) == 1


def test_p29_e01_run_bounded_receives_step_timeout_and_preserves_rc():
    """Before: ``_run`` delegates process control to one bounded seam.
    During: replace that seam and inspect the production call arguments.
    After: the caller returns the seam's rc/output and the measured timeout.
    """
    calls = []

    def fake_run_bounded(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 7, "out", "err")

    original = check_presuite.run_bounded
    check_presuite.run_bounded = fake_run_bounded
    try:
        rc, output, duration = check_presuite._run(["synthetic"], ROOT)
    finally:
        check_presuite.run_bounded = original

    assert (rc, output) == (7, "outerr")
    assert duration >= 0
    assert len(calls) == 1
    assert calls[0][1] == {
        "cwd": ROOT,
        "env": None,
        "timeout_s": check_presuite.STEP_TIMEOUT_S,
        "encoding": "utf-8",
        "errors": "replace",
    }


def test_p29_e02_bounded_timeout_does_not_wait_for_inherited_stdout_handle(
    tmp_path, monkeypatch
):
    """Before: a child leaves a finite-lived grandchild holding stdout open.
    During: impose a finite bound on the real bounded executor.
    After: rc 124 returns promptly instead of waiting for the grandchild.
    """
    pid_file = tmp_path / "grandchild.pid"
    acabo = tmp_path / "acabo"
    grandchild_code = (
        f"import pathlib, time; time.sleep(120); pathlib.Path({str(acabo)!r}).touch()"
    )
    child_code = (
        "import pathlib, subprocess, sys, time; "
        f"grandchild = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(grandchild.pid)); "
        "time.sleep(120)"
    )
    try:
        topes = vence_tras(
            monkeypatch, check_presuite, lambda: _read_pid(pid_file) is not None
        )
        result = check_presuite.run_bounded(
            [sys.executable, "-c", child_code],
            cwd=tmp_path,
            timeout_s=3,
            encoding="utf-8",
            errors="replace",
        )
        assert topes == [3], f"e-04 bounded: topes={topes!r}"
        assert result.returncode == 124
        assert pid_file.exists()
        assert "TIMEOUT tras 3 s" in result.stderr
        assert not _pid_is_alive(_read_pid(pid_file)), (
            "e-03 bounded: el nieto sigue vivo"
        )
        assert not acabo.exists(), "e-04 bounded: espero al nieto"
    finally:
        _cleanup_pids(pid_file)


def test_p29_e02_child_exit_does_not_wait_for_inherited_stdout_grandchild(tmp_path):
    """Before: the direct child can leave a finite-lived stdout inheritor.
    During: let the direct child exit with rc 7 immediately.
    After: return promptly with rc 7 even while the grandchild remains alive.
    """
    pid_file = tmp_path / "grandchild.pid"
    grandchild_code = "import time; time.sleep(120)"
    child_code = (
        "import pathlib, subprocess, sys; "
        f"grandchild = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(grandchild.pid)); "
        "sys.exit(7)"
    )
    try:
        result = check_presuite.run_bounded(
            [sys.executable, "-c", child_code],
            cwd=tmp_path,
            timeout_s=TOPE_COLGADO_S,
            encoding="utf-8",
            errors="replace",
        )
        assert result.returncode == 7
        assert not getattr(result, "timed_out", False)
        assert _pid_is_alive(_read_pid(pid_file)), "e-04 child_exit: espero al nieto"
    finally:
        _cleanup_pids(pid_file)


def test_p29_e03_timeout_reports_unconfirmed_tree_but_returns(tmp_path, monkeypatch):
    """Before: tree termination can fail while both child processes stay alive.
    During: simulate that failure with finite-lived test-owned processes.
    After: report the unconfirmed child death and return within the safety bound.
    """
    child_pid_file = tmp_path / "child.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    grandchild_code = "import time; time.sleep(120)"
    child_code = (
        "import os, pathlib, subprocess, sys, time; "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        f"grandchild = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(grandchild.pid)); "
        "time.sleep(120)"
    )
    monkeypatch.setattr(check_presuite, "_kill_process_tree", lambda _process: False)
    try:
        topes = vence_tras(
            monkeypatch,
            check_presuite,
            lambda: (
                _read_pid(child_pid_file) is not None
                and _read_pid(grandchild_pid_file) is not None
            ),
        )
        result = check_presuite.run_bounded(
            [sys.executable, "-c", child_code],
            cwd=tmp_path,
            timeout_s=0.05,
            encoding="utf-8",
            errors="replace",
        )
        assert topes == [0.05], f"e-03 unconfirmed: topes={topes!r}"
        assert result.returncode == 124
        assert "muerte del arbol no confirmada" in result.stderr
        assert "muerte del hijo no confirmada" in result.stderr
        vivos = [
            _pid_is_alive(_read_pid(path))
            for path in (child_pid_file, grandchild_pid_file)
        ]
        assert vivos == [True, True], f"e-03 unconfirmed: vivos={vivos!r}"
    finally:
        _cleanup_pids(child_pid_file, grandchild_pid_file)


def test_p29_e03_timeout_kills_grandchild_tree(tmp_path, monkeypatch):
    """Before: a timed-out child owns a grandchild with inherited output.
    During: use the real tree termination path and record the grandchild PID.
    After: the grandchild no longer exists after the bounded cut.
    """
    grandchild_pid_file = tmp_path / "grandchild.pid"
    acabo = tmp_path / "acabo"
    grandchild_code = (
        f"import pathlib, time; time.sleep(120); pathlib.Path({str(acabo)!r}).touch()"
    )
    child_code = (
        "import pathlib, subprocess, sys, time; "
        f"grandchild = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(grandchild.pid)); "
        "time.sleep(120)"
    )
    try:
        topes = vence_tras(
            monkeypatch,
            check_presuite,
            lambda: _read_pid(grandchild_pid_file) is not None,
        )
        result = check_presuite.run_bounded(
            [sys.executable, "-c", child_code],
            cwd=tmp_path,
            timeout_s=5,
            encoding="utf-8",
            errors="replace",
        )
        assert topes == [5], f"e-03 kills_grandchild: topes={topes!r}"
        grandchild_pid = _read_pid(grandchild_pid_file)
        assert result.returncode == 124
        assert grandchild_pid is not None, "e-01 kills_grandchild: sin el pid"
        assert not _pid_is_alive(grandchild_pid), (
            "e-03 kills_grandchild: el nieto sigue vivo"
        )
        assert not acabo.exists(), "e-04 kills_grandchild: espero al nieto"
    finally:
        _cleanup_pids(grandchild_pid_file)


def test_p29_e04_timeout_keeps_partial_or_reports_empty_output(tmp_path, monkeypatch):
    """Before: a child can flush useful output before it stalls.
    During: let the bounded executor cut it after the flush.
    After: the partial text and explicit timeout diagnosis are retained.
    """
    dicho = tmp_path / "dicho"
    code = (
        f"import pathlib, sys, time; print('partial', flush=True); "
        f"pathlib.Path({str(dicho)!r}).touch(); time.sleep(120)"
    )
    topes = vence_tras(monkeypatch, check_presuite, dicho.exists)
    result = check_presuite.run_bounded(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=5,
        encoding="utf-8",
        errors="replace",
    )

    assert topes == [5], f"e-05 partial: topes={topes!r}"
    assert result.returncode == 124
    assert result.stdout == "partial\n", f"e-05 partial: {result.stdout!r}"
    assert "salida parcial conservada" in result.stderr


def test_p29_e04_timeout_message_starts_on_its_own_line(tmp_path, monkeypatch):
    """Before: partial stdout may omit its final newline.
    During: cut the child after flushing that unterminated text.
    After: concatenated streams place ``TIMEOUT`` on a new line.
    """
    dicho = tmp_path / "dicho"
    code = (
        f"import pathlib, sys, time; sys.stdout.write('partial'); sys.stdout.flush(); "
        f"pathlib.Path({str(dicho)!r}).touch(); time.sleep(120)"
    )
    topes = vence_tras(monkeypatch, check_presuite, dicho.exists)
    result = check_presuite.run_bounded(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=5,
        encoding="utf-8",
        errors="replace",
    )

    combined = result.stdout + result.stderr
    assert topes == [5], f"e-05 own_line: topes={topes!r}"
    assert result.returncode == 124
    assert "partial\nTIMEOUT" in combined, f"e-05 own_line: {combined!r}"


def test_p29_e04_silent_timeout_reports_no_partial_output(tmp_path):
    """Before: a stalled child may have emitted no bytes at all.
    During: cut a deliberately silent finite-lived process.
    After: the timeout diagnosis states that no partial output was available.
    """
    result = check_presuite.run_bounded(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        timeout_s=0.1,
        encoding="utf-8",
        errors="replace",
    )

    assert result.returncode == 124
    assert "sin salida parcial" in result.stderr


def test_p29_e05_run_bounded_normalizes_crlf_cr_and_invalid_bytes(tmp_path):
    """Before: the child emits mixed line endings and an invalid byte.
    During: use the production binary-capture/decode boundary.
    After: line endings normalize and invalid UTF-8 becomes a replacement char.
    """
    code = r"import sys; sys.stdout.buffer.write(b'a\r\nb\rc\x8d')"
    result = check_presuite.run_bounded(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        timeout_s=5,
        encoding="utf-8",
        errors="replace",
    )

    assert result.returncode == 0
    assert result.stdout == "a\nb\nc\ufffd"


def test_p29_e09_child_returncode_124_is_not_a_timeout(tmp_path):
    """Before: rc 124 is also a legitimate child exit code.
    During: run a child that exits with 124 before the bound expires.
    After: the result carries rc 124 but the explicit timeout marker is false.
    """
    result = check_presuite.run_bounded(
        [sys.executable, "-c", "raise SystemExit(124)"],
        cwd=tmp_path,
        timeout_s=5,
        encoding="utf-8",
        errors="replace",
    )

    assert result.returncode == 124
    assert getattr(result, "timed_out", False) is False


def test_p29_e07_timeout_constants_match_measured_table():
    """Before: timeout values are part of the measured close contract.
    During: inspect the constants used by the production module.
    After: values retain the approved margins and the PS lower bound.
    """
    assert check_presuite.STEP_TIMEOUT_S == 3600
    assert check_presuite.STEP_TIMEOUT_S >= 1615


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path, content: str = "fixture\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path.parent, "init", "--initial-branch=main", str(path))
    (path / "file.txt").write_text(content, encoding="utf-8")
    _git(path, "add", "file.txt")
    _git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return path


def _load_close_pipeline():
    spec = importlib.util.spec_from_file_location(
        "close_pipeline_real_fixture", ROOT / "scripts" / "flight" / "close_pipeline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _add_main_remote(path: Path, tmp_path: Path) -> None:
    bare = tmp_path / f"{path.name}.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(bare))
    _git(path, "remote", "add", "origin", str(bare))
    _git(path, "push", "origin", "main")


def _commit_range_change(path: Path) -> str:
    """Before: path has a pushed main commit and a pre-commit config.
    During: add one changed file and commit it after the remote tip.
    After: return the new HEAD SHA used as the pre-push range endpoint.
    """
    (path / "file.txt").write_text("range change\n", encoding="utf-8")
    _git(path, "add", "file.txt", ".pre-commit-config.yaml")
    _git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "range change",
    )
    return _git(path, "rev-parse", "HEAD")


def _prepare_precommit_range_repo(tmp_path: Path, hook_name: str, rc: int):
    """Before: a fresh repository needs a real pre-push hook scenario.
    During: configure the hook, push main, and create one commit in range.
    After: return the repository and its post-remote HEAD SHA.
    """
    root = _init_repo(tmp_path / f"{hook_name}-range")
    (root / ".pre-commit-config.yaml").write_text(
        f"""repos:
  - repo: local
    hooks:
      - id: {hook_name}
        name: {hook_name}
        entry: python -c 'import sys; sys.exit({rc})'
        language: system
        stages: [pre-push]
        always_run: true
""",
        encoding="utf-8",
    )
    _add_main_remote(root, tmp_path)
    sha = _commit_range_change(root)
    return root, sha


class _StateTemplate(NamedTuple):
    """Immutable description of the production-shaped fixture template."""

    root: Path
    state_path: Path
    manifest: dict[str, tuple[int, int]]


_STATE_TEMPLATE: _StateTemplate | None = None


def _tree_manifest(root: Path) -> dict[str, tuple[int, int]]:
    """Before: a completed fixture tree exists. During: inventory every file. After: return size and mtime data."""
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _build_state_template(template_root: Path) -> _StateTemplate:
    """Before: template_root is an empty directory. During: build the real PS/PP fixture. After: return its manifest."""
    module = _load_close_pipeline()
    motor = _init_repo(template_root / "motor")
    destino = _init_repo(template_root / "destino", "destination fixture\n")
    _add_main_remote(motor, template_root)
    _add_main_remote(destino, template_root)
    shutil.copytree(ROOT / "scripts", motor / "scripts", dirs_exist_ok=True)
    shutil.copytree(ROOT / "scripts", destino / "scripts", dirs_exist_ok=True)
    (destino / "scripts" / "check_backlog_admission_hook.py").write_text(
        "raise SystemExit(3)\n", encoding="utf-8"
    )

    def phase_runner(phase, context, state):
        """Run the production phase and normalize only its aggregate verdict."""
        if phase in {"PS", "PP"}:
            result = module._default_phase(phase, context, state)
            result["verdict"] = "GREEN"
            result["rc"] = 0
            for item in result.get("repos", {}).values():
                item["verdict"] = "GREEN"
                item["rc"] = 0
            return result
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN\n"}

    result = module.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="real-fixture",
        phase_runner=phase_runner,
    )
    return _StateTemplate(
        root=template_root,
        state_path=result.state_path,
        manifest=_tree_manifest(template_root),
    )


def _state_template(parent: Path) -> _StateTemplate:
    """Before: no cached template exists or a valid one is cached. During: build lazily once. After: return the valid template."""
    global _STATE_TEMPLATE
    if _STATE_TEMPLATE is None:
        template_root = Path(tempfile.mkdtemp(prefix="ps-", dir=parent))
        template = _build_state_template(template_root)
        _STATE_TEMPLATE = template
    return _STATE_TEMPLATE


def _assert_template_unchanged(template: _StateTemplate) -> None:
    """Before: a template manifest was captured. During: compare it with disk. After: raise with every drifted path."""
    current = _tree_manifest(template.root)
    missing = sorted(set(template.manifest) - set(current))
    extra = sorted(set(current) - set(template.manifest))
    changed = sorted(
        path
        for path in set(template.manifest) & set(current)
        if template.manifest[path] != current[path]
    )
    if missing or extra or changed:
        details = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        if changed:
            details.append(f"changed={changed}")
        raise AssertionError("state template changed: " + ", ".join(details))


def _rewrite_template_paths(value, old: str, new: str):
    """Before: decoded JSON may contain template paths. During: rewrite only matching string prefixes. After: return the transformed value."""
    if isinstance(value, dict):
        for key, item in value.items():
            value[key] = _rewrite_template_paths(item, old, new)
        return value
    if isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = _rewrite_template_paths(item, old, new)
        return value
    if isinstance(value, str):
        if value == old:
            return new
        if value.startswith(old) and len(value) > len(old) and value[len(old)] in "\\/":
            return new + value[len(old) :]
    return value


def _copy_state_template(template: _StateTemplate, tmp_path: Path) -> Path:
    """Before: an unchanged template and empty copy parent exist. During: clone and rebase its Git and JSON paths. After: return copied state.json."""
    _assert_template_unchanged(template)
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name in ("motor", "destino", "motor.git", "destino.git"):
        shutil.copytree(
            template.root / name,
            tmp_path / name,
            ignore=shutil.ignore_patterns("__pycache__", ".ruff_cache"),
        )
    for name in ("motor", "destino"):
        _git(
            tmp_path / name,
            "remote",
            "set-url",
            "origin",
            str(tmp_path / f"{name}.git"),
        )

    state_path = tmp_path / template.state_path.relative_to(template.root)
    json_paths = [state_path]
    for name in ("motor", "destino"):
        pipeline_close = tmp_path / name / ".agent" / "runtime" / "pipeline_close"
        json_paths.extend(pipeline_close.glob("receipt_*.json"))
    for path in json_paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        _rewrite_template_paths(payload, str(template.root), str(tmp_path))
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return state_path


def _real_state_fixture(tmp_path: Path, repo: str = "motor"):
    """Create an isolated state copy through the production-shaped fixture.

    Before: fresh Git sandboxes have one main commit and a real bare origin; call
        this before any monkeypatch because the first call builds the template.
    During: load the close module, copy the lazy template, and prepare the copy's
        last-run and PS sidecar evidence without changing the template.
    After: return the selected repository, motor, copied state path, and state.
    """
    module = _load_close_pipeline()
    template = _state_template(tmp_path.parent)
    state_path = _copy_state_template(template, tmp_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    root = motor if repo == "motor" else destino
    sha = state["sha_by_repo"][repo]
    assert f"ps.{repo}.{sha}" in state
    assert state[f"ps.{repo}.{sha}"]["steps"]
    assert state["sha_by_repo"]["motor"] != state["sha_by_repo"]["destino"]
    _write_last_run(motor, state["sha_by_repo"]["motor"])
    if root != motor:
        _write_last_run(root, state["sha_by_repo"][repo])
    _publish_valid_ps_sidecar(state_path, state, repo, sha)
    return module, root, motor, state_path, state, sha


def _publish_valid_ps_sidecar(
    state_path: Path, state: dict, repo: str, sha: str
) -> None:
    """Before: a receipt fixture has a PS state summary but may lack disk evidence.
    During: publish the complete canonical PS sidecar and its referenced logs.
    After: receipt tests consume the same fail-closed artifact as production.
    """
    evidence_dir = state_path.parent / "presuite" / repo
    evidence_dir.mkdir(parents=True, exist_ok=True)
    state.setdefault(f"ps.{repo}.{sha}", {})["duration_s"] = 1.0
    evidence_sha256 = {}
    steps = []
    for name in check_presuite.STEP_NAMES:
        log_path = evidence_dir / f"{name}.log"
        log_path.write_text(f"{name}: GREEN\n", encoding="utf-8")
        digest = hashlib.sha256(log_path.read_bytes()).hexdigest()
        evidence_sha256[name] = digest
        steps.append(
            {
                "name": name,
                "verdict": "GREEN",
                "duration_s": 0.01,
                "evidence_sha256": digest,
            }
        )
    phase = state.get("phases", {}).get("PS", {})
    started_at = phase.get("started_at", "2026-01-01T00:00:00+00:00")
    finished_at = phase.get("finished_at", "2026-01-01T00:00:01+00:00")
    check_presuite._write_ps_sidecar(
        evidence_dir / "ps-result-v1.json",
        {
            "pipeline_id": state.get("pipeline_id"),
            "repo": repo,
            "tested_sha": sha,
            "verdict": "GREEN",
            "rc": 0,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_s": 1.0,
            "steps": steps,
            "evidence_sha256": evidence_sha256,
        },
    )


def _fixed_destination_receipt_fixture(
    tmp_path: Path, *, remote_sha: str | None = None
):
    """Remap a real pipeline state to stable, deliberately distinct SHAs.

    Before: run_pipeline has produced the production-shaped flat state.
    During: replace only identity values with fixed literals for deterministic
        receipt assertions and persist through the test fixture state file.
    After: return a destination PP fixture with motor and destination SHAs apart.
    """
    _, root, motor, state_path, state, actual_sha = _real_state_fixture(
        tmp_path, repo="destino"
    )
    motor_sha = "1" * 40
    destino_sha = "2" * 40
    ps_entry = state.pop(f"ps.destino.{actual_sha}")
    ps_entry["sha"] = destino_sha
    state[f"ps.destino.{destino_sha}"] = ps_entry
    state["sha_by_repo"] = {"motor": motor_sha, "destino": destino_sha}
    state["remote_sha_by_repo"]["destino"] = remote_sha or destino_sha
    state["phases"]["S"]["tested_sha"] = motor_sha
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(motor, motor_sha)
    _write_last_run(root, destino_sha)
    _publish_valid_ps_sidecar(state_path, state, "destino", destino_sha)
    return root, motor, state_path, state, motor_sha, destino_sha


def _patch_destination_pp_git(
    monkeypatch,
    sha: str,
    *,
    remote_sha: str | None = None,
    fetch_rc: int = 0,
    remote_rc: int = 0,
    ancestry_rc: int = 0,
) -> None:
    remote_sha = remote_sha or sha

    def fake_git(root, *args):
        del root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/destino.git\n", 0.0
        if args == ("fetch", "origin", "main"):
            return fetch_rc, "", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return (
                remote_rc,
                (f"{remote_sha}\trefs/heads/main\n" if remote_rc == 0 else ""),
                0.0,
            )
        if args == ("merge-base", "--is-ancestor", remote_sha, sha):
            return ancestry_rc, "", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, f"{sha}\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)


def _write_last_run(root: Path, tested_sha: str) -> None:
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "status": "finished",
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": tested_sha,
        "exit_code": 0,
        "started_at": "last-run-suite-start",
        "finished_at": "last-run-suite-finish",
        "duration_s": 3.5,
    }
    path.write_text(
        json.dumps(record),
        encoding="utf-8",
    )
    path.with_name("run_history.jsonl").write_text(
        json.dumps(record) + "\n", encoding="utf-8"
    )


def _patch_ps2_step_dependencies(monkeypatch) -> None:
    """Before: PS2 must run for a real repository without paying other steps.
    During: keep Git and pre-commit real while stubbing unrelated PS checks.
    After: _step_commands reaches the production PS2 executor unchanged.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    real_run = check_presuite._run

    def selective_run(argv, cwd):
        if argv and (argv[0] == "git" or "pre_commit" in argv):
            return real_run(argv, cwd)
        return 0, "ok", 0.0

    monkeypatch.setattr(check_presuite, "_run", selective_run)


def _patch_unrelated_presuite_steps(monkeypatch, *real_command_fragments: str) -> None:
    """Before: one PS command is the production subject under test.
    During: keep that command real while isolating unrelated PS dependencies.
    After: the selected subprocesses still run through the real ``_run``.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    real_run = check_presuite._run

    def selective_run(argv, cwd):
        rendered = " ".join(str(item) for item in argv)
        if argv and str(argv[0]) == "git":
            return real_run(argv, cwd)
        if any(fragment in rendered for fragment in real_command_fragments):
            return real_run(argv, cwd)
        return 0, "stubbed unrelated PS dependency", 0.0

    monkeypatch.setattr(check_presuite, "_run", selective_run)


def _patch_destination_real_status_dependencies(monkeypatch):
    """Before: a destination fixture has a real admission wrapper.
    During: keep Git status and that wrapper real while isolating unrelated PS
        observations and recording the expensive PS2/PS8 executors.
    After: return call lists for the pre-commit and pre-push measurements.
    """
    _patch_unrelated_presuite_steps(monkeypatch, "check_backlog_admission_hook.py")
    calls = {"precommit": [], "prepush": []}

    def fake_precommit(*args):
        calls["precommit"].append(args)
        return 0, "pre-commit ok", 0.1

    def fake_prepush(*args):
        calls["prepush"].append(args)
        return 0, "pre-push ok", 0.1

    monkeypatch.setattr(check_presuite, "_run_precommit_prepush", fake_precommit)
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", fake_prepush)
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("Receipt", (), {"ok": True, "reason": "ok"})(),
    )
    return calls


def _add_green_destination_admission_hook(root: Path) -> None:
    """Before: ``root`` is an initialized destination fixture.
    During: install and commit the admission wrapper used by PS4.
    After: the fixture remains clean until a test deliberately changes it.
    """
    hook = root / "scripts" / "check_backlog_admission_hook.py"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("raise SystemExit(0)\n", encoding="utf-8")
    _git(root, "add", "scripts/check_backlog_admission_hook.py")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "add green admission hook",
    )


def _patch_admission_step_dependencies(
    monkeypatch, calls: list[dict], *, ps4_rc: int
) -> None:
    """Keep the PS production map real while isolating admission outcomes.

    Before: PS has one destination admission wrapper whose return code controls
        whether the expensive PS2 and PS8 checks may run.
    During: replace unrelated observations and capture subprocess environments.
    After: tests can assert the exact fail-fast and SKIP contracts.
    """
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(
        check_presuite, "_ps2_pre_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps3_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps6a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps6b_observation", lambda *args, **kwargs: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps10_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps11_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *args: (0, "ok", 0.0))

    def fake_prepush(*args):
        calls.append({"kind": "prepush", "args": args})
        return 0, "prepush ok", 0.1

    monkeypatch.setattr(check_presuite, "_run_prepush_6p", fake_prepush)
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("Decision", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("Receipt", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(check_presuite, "_range_spec", lambda *_: "origin/main..HEAD")

    def fake_run(argv, cwd, env=None):
        rendered = " ".join(str(item) for item in argv)
        if argv and argv[0] == "git" and "status" in argv and "--porcelain" in argv:
            return 0, "", 0.0
        if "check_backlog_admission_hook.py" in rendered:
            calls.append({"kind": "admission", "argv": argv, "cwd": cwd, "env": env})
            return ps4_rc, f"PS4 rc={ps4_rc}", 0.2
        if "pre_commit" in rendered:
            calls.append({"kind": "precommit", "argv": argv, "cwd": cwd, "env": env})
            return 0, "pre-commit ok", 0.3
        calls.append({"kind": "other", "argv": argv, "cwd": cwd, "env": env})
        return 0, "other ok", 0.0

    monkeypatch.setattr(check_presuite, "_run", fake_run)


def test_ps6a_reads_the_existing_motor_range_without_mutation(tmp_path, monkeypatch):
    """Before: PS owns a remote-to-HEAD range.
    During: PS6a asks Git to read exactly that range.
    After: the range is forwarded unchanged and the step remains informational.
    """
    calls = []
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "origin/main..HEAD")

    def fake_git(root, *args):
        calls.append((root, args))
        return 0, "a" * 40 + "\x00Ticket: WOT-2026-396a\x00", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)

    observation = check_presuite._ps6a_ticket_observation(tmp_path)

    assert observation[0] == 0
    assert len(calls) == 1
    assert calls[0][1][-1] == "origin/main..HEAD"


def test_ps6a_classifies_ticket_trailer_and_missing_trailer(tmp_path, monkeypatch):
    """Before: two commits have one exact Ticket trailer and one omission.
    During: parse Git's trailer-only output.
    After: only the omission is warned about.
    """
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "range")
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda *_: (
            0,
            "goodsha\x00Ticket: WOT-2026-396a\n\x00\nbadsha\x00\x00\n",
            0.0,
        ),
    )

    observation = check_presuite._ps6a_ticket_observation(tmp_path)

    assert observation[0] == 0
    assert "goodsha" not in observation[1]
    assert "badsha" in observation[1]
    assert "1 commits sin trailer Ticket" in observation[1]


def test_ps6a_prose_mention_is_not_a_ticket_trailer(tmp_path, monkeypatch):
    """Before: a commit body mentions the ticket but has no Git trailer.
    During: inspect only Git's parsed Ticket trailer field.
    After: the commit remains a warning regardless of prose content.
    """
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "range")
    outputs = ["prosesha\x00\x00\n", "prosesha\x00\x00\n"]
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, outputs.pop(), 0.0))

    with_prose = check_presuite._ps6a_ticket_observation(tmp_path)
    without_prose = check_presuite._ps6a_ticket_observation(tmp_path)

    assert "prosesha" in with_prose[1]
    assert "prosesha" in without_prose[1]
    assert "1 commits sin trailer Ticket" in with_prose[1]
    assert "1 commits sin trailer Ticket" in without_prose[1]


def test_ps6a_real_git_trailer_and_prose_cases(tmp_path):
    """Before: Git owns two commits, one trailer and one prose mention.
    During: read the real ``git log`` trailer format over the real range.
    After: only the prose-only commit is warned about.
    """
    root = _init_repo(tmp_path / "real-ps6a")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", base)
    (root / "file.txt").write_text("trailer commit\n", encoding="utf-8")
    _git(root, "add", "file.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "subject\n\nTicket: WOT-2026-396a",
    )
    (root / "file.txt").write_text("prose-only commit\n", encoding="utf-8")
    _git(root, "add", "file.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "prose subject",
        "-m",
        "WOT-2026-396a mentioned in prose only",
    )

    observation = check_presuite._ps6a_ticket_observation(root)

    assert observation[0] == 0
    assert "2 commits inspeccionados" in observation[1]
    assert "1 commits sin trailer Ticket" in observation[1]
    assert observation[1].count("WARN PS6a:") == 1


def test_ps6a_unexpected_read_error_stays_fail_open(tmp_path, monkeypatch):
    """Before: the Git reader raises an unexpected exception.
    During: run PS6a and the aggregate formatter with that failure.
    After: PS6a and the global PS result remain non-blocking.
    """
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "range")

    def raise_unexpected(*args):
        raise TypeError("unexpected reader failure")

    monkeypatch.setattr(check_presuite, "_git", raise_unexpected)
    observation = check_presuite._ps6a_ticket_observation(tmp_path)
    assert observation[0] == 0
    assert "NO_VERIFICABLE" in observation[1]

    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)
    assert (
        check_presuite.run_ps(
            "motor", tmp_path, tmp_path, "a" * 40, tmp_path / "evidence"
        )
        == 0
    )


def test_ps6a_non_string_output_stays_fail_open(tmp_path, monkeypatch):
    """Before: Git returns an invalid non-string output payload.
    During: PS6a attempts to parse the payload.
    After: the parser failure becomes NO_VERIFICABLE with rc zero.
    """
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "range")
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, None, 0.0))

    observation = check_presuite._ps6a_ticket_observation(tmp_path)

    assert observation[0] == 0
    assert "NO_VERIFICABLE" in observation[1]


def test_ps6a_git_error_is_unverifiable_and_non_blocking(tmp_path, monkeypatch):
    """Before: Git cannot resolve or read the PS range.
    During: PS6a records the read failure.
    After: the observation is NO_VERIFICABLE with rc zero.
    """
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "bad-range")
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (2, "range failed", 0.0))

    observation = check_presuite._ps6a_ticket_observation(tmp_path)

    assert observation[0] == 0
    assert "NO_VERIFICABLE" in observation[1]
    assert "sin trailer" not in observation[1]


def test_ps6a_is_wired_into_motor_step_with_the_ps_range(tmp_path, monkeypatch):
    """Before: the motor PS step map is assembled.
    During: observe the PS6a production call.
    After: the call is present and receives the motor root unchanged.
    """
    captured = []
    monkeypatch.setattr(
        check_presuite,
        "_ps6a_ticket_observation",
        lambda root: captured.append(root) or (0, "PS6a observed", 0.0),
    )
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *args: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        )(),
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_ps10_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps6b_observation", lambda *args, **kwargs: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_range_spec", lambda root: "origin/main..HEAD")

    observations = check_presuite._step_commands("motor", tmp_path, tmp_path, "a" * 40)

    assert captured == [tmp_path]
    assert observations["PS6a"] == (0, "PS6a observed", 0.0)


def _write_destination_backlog(root: Path, *, broken: bool) -> None:
    """Write a production-shaped destination backlog for the real PS3 script."""
    (root / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".agent" / "collaboration").mkdir(parents=True, exist_ok=True)
    (root / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"ticket_prefix": "WOT"}), encoding="utf-8"
    )
    if broken:
        content = "# Backlog roto\n"
    else:
        content = (
            "# Backlog (cola viva)\n\n"
            "## Vista rapida\n\n"
            "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
            "|-----------|--------|--------|-------|--------|------------|--------|--------------|\n"
            "| Alta | WOT-2026-239b | Fixture deliverable_type: code | s | pending | - | x | - |\n"
        )
    (root / ".agent" / "collaboration" / "backlog.md").write_text(
        content, encoding="utf-8"
    )
    (root / ".agent" / "state_validation.py").parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / ".agent" / "state_validation.py", root / ".agent" / "state_validation.py"
    )
    shutil.copytree(ROOT / "bus", root / "bus", dirs_exist_ok=True)
    shutil.copytree(ROOT / "runtime", root / "runtime", dirs_exist_ok=True)


def _ps11_row(
    ticket: str,
    title: str,
    *,
    priority: str = "Alta",
    status: str = "pending",
    origin: str = "-",
) -> str:
    """Before: PS11 needs one canonical eight-column backlog row.
    During: render the row without consulting the destination backlog.
    After: return a self-contained synthetic fixture row.
    """
    return (
        f"| {priority} | {ticket} | {title} | synthetic | {status} | - | {origin} | - |"
    )


def _write_ps11_backlog(
    root: Path, rows: list[str], *, intercalated_prose: bool = False
) -> None:
    """Before: ``rows`` are synthetic Vista rapida data rows.
    During: write only the backlog file consumed by PS11 under ``tmp_path``.
    After: the destination fixture has a real extractor-compatible table.
    """
    backlog = root / ".agent" / "collaboration" / "backlog.md"
    backlog.parent.mkdir(parents=True, exist_ok=True)
    body = []
    for index, row in enumerate(rows):
        body.append(row)
        if intercalated_prose and index == 0:
            body.append("> prosa intercalada dentro de la tabla Vista rapida")
    content = (
        "# Backlog fixture\n\n"
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|-----------|--------|--------|-------|--------|------------|--------|--------------|\n"
        + "\n".join(body)
        + "\n\n## Fichas detalladas\n"
    )
    backlog.write_text(content, encoding="utf-8")


def _ps11_marker(ticket: str, expiry: str = "2099-12-31") -> str:
    """Before: a ticket and marker expiry are available.
    During: render the exact risk marker syntax from the ticket contract.
    After: return a title fragment suitable for a synthetic row.
    """
    return f"[RIESGO_ROJO_SUITE: ticket={ticket}; superficie=prepush; caduca={expiry}]"


def _ps11_override(*, date: str = "2026-12-01", valid_until: str = "2099-12-31") -> str:
    """Before: an override decision and its validity dates are known.
    During: render the durable Origin annotation consumed by PS11.
    After: return a valid or intentionally synthetic override fragment.
    """
    return (
        "OVERRIDE_RIESGO_ROJO_SUITE: usuario=msg-176i; "
        f"fecha={date}; vigente_hasta={valid_until}"
    )


def _run_ps11(root: Path) -> tuple[int, str, float]:
    """Before: ``root`` contains a synthetic destination backlog.
    During: invoke the production PS11 observation with the real motor loader.
    After: return PS11's rc, evidence, and measured duration.
    """
    return check_presuite._ps11_observation(root, ROOT)


def test_ps11_is_destination_only_and_blocking(tmp_path, monkeypatch, capsys):
    """m4-01: PS11, PS12, and PS13 are final blocking steps with distinct scopes.

    Before: PS has the complete production step list.
    During: simulate the destination-only PS11 and motor PS12 and PS13 observations.
    After: all three steps remain blocking and PS11 remains not applicable here.
    """
    assert len(check_presuite.STEP_NAMES) == 19
    assert check_presuite.STEP_NAMES[-3:] == ("PS11", "PS12", "PS13")
    assert "PS11" in check_presuite.BLOCKING_STEPS
    assert "PS12" in check_presuite.BLOCKING_STEPS
    assert "PS13" in check_presuite.BLOCKING_STEPS

    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_run", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_ps6b_observation", lambda *args, **kwargs: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps10_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite, "_ps13_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite, "_ps12_observation", lambda *args: (0, "ok", 0.0)
    )

    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")
    rc = check_presuite.main(
        [
            "--phase",
            "ps",
            "--repo",
            "motor",
            "--repo-root",
            str(tmp_path),
            "--sha",
            "a" * 40,
            "--state-json",
            str(state_path),
        ]
    )

    output = capsys.readouterr().out
    assert rc == 0
    assert "STEP PS11: GREEN" in output
    assert "not-applicable" in (tmp_path / "presuite" / "motor" / "PS11.log").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        (
            "[RIESGO_ROJO_SUITE: ticket=WOT-2026-176i; superficie=prepush; caduca=2099-12-31",
            "marcador-mal-formado",
        ),
        (
            "[RIESGO_ROJO_SUITE: ticket=WOT-2026-176i; caduca=2099-12-31]",
            "marcador-mal-formado",
        ),
        (_ps11_marker("WOT-2026-999x"), "marcador-ticket-no-coincide"),
    ],
)
def test_ps11_rejects_malformed_or_mismatched_markers(tmp_path, title, reason):
    """m4-02: malformed markers and ticket mismatches are never skipped."""
    ticket = "WOT-2026-176i"
    _write_ps11_backlog(tmp_path, [_ps11_row(ticket, title, priority="Alta")])

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 1
    assert f"{ticket}: {reason}" in evidence


def test_ps11_requires_override_for_low_priority_or_deferred_rows(tmp_path):
    """m4-03: Baja, blocked, and deferred marked rows require an override."""
    rows = [
        _ps11_row("WOT-2026-176i", _ps11_marker("WOT-2026-176i"), priority="Baja"),
        _ps11_row("WOT-2026-176j", _ps11_marker("WOT-2026-176j"), status="blocked"),
        _ps11_row("WOT-2026-176k", _ps11_marker("WOT-2026-176k"), status="deferred"),
    ]
    _write_ps11_backlog(tmp_path, rows)

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 1
    assert evidence.count("sin-override") == 3
    for ticket in ("WOT-2026-176i", "WOT-2026-176j", "WOT-2026-176k"):
        assert f"{ticket}: sin-override" in evidence


def test_ps11_accepts_a_current_override(tmp_path):
    """m4-04: a marked low-priority row with both future cutoffs is GREEN."""
    ticket = "WOT-2026-176i"
    row = _ps11_row(
        ticket,
        _ps11_marker(ticket),
        priority="Baja",
        origin=_ps11_override(),
    )
    _write_ps11_backlog(tmp_path, [row])

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 0
    assert "GREEN" in evidence
    assert ticket not in evidence


@pytest.mark.parametrize(
    "marker_expiry,override_valid_until",
    [("2020-01-01", "2099-12-31"), ("2099-12-31", "2020-01-01")],
)
def test_ps11_rejects_the_earlier_expired_cutoff(
    tmp_path, marker_expiry, override_valid_until
):
    """m4-05: either expired cutoff makes the override non-current."""
    ticket = "WOT-2026-176i"
    row = _ps11_row(
        ticket,
        _ps11_marker(ticket, marker_expiry),
        priority="Baja",
        origin=_ps11_override(valid_until=override_valid_until),
    )
    _write_ps11_backlog(tmp_path, [row])

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 1
    assert f"{ticket}: override-caducado" in evidence


def test_ps11_does_not_require_override_for_high_pending_rows(tmp_path):
    """m4-06: Alta/pending marked rows pass without an override."""
    ticket = "WOT-2026-176i"
    _write_ps11_backlog(tmp_path, [_ps11_row(ticket, _ps11_marker(ticket))])

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 0
    assert "GREEN" in evidence


def test_ps11_is_green_when_no_row_is_marked(tmp_path):
    """m4-07: no risk markers means no PS11 violation."""
    _write_ps11_backlog(tmp_path, [_ps11_row("WOT-2026-176i", "ordinary pending work")])

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 0
    assert "GREEN" in evidence


@pytest.mark.parametrize("fixture_kind", ["missing", "invalid-utf8"])
def test_ps11_returns_no_verifiable_for_unreadable_backlog(tmp_path, fixture_kind):
    """m4-08: missing or undecodable backlog never claims GREEN or FAIL."""
    backlog = tmp_path / ".agent" / "collaboration" / "backlog.md"
    if fixture_kind == "invalid-utf8":
        backlog.parent.mkdir(parents=True, exist_ok=True)
        backlog.write_bytes(b"\xff\xfe\xfa")

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 3
    assert "NO_VERIFICABLE" in evidence


def test_ps11_control_positive_uses_the_original_176f_row(tmp_path):
    """m4-09: the archived 176f row would fail without, then pass with, override."""
    ticket = "WOT-2026-176f"
    original_title = (
        "LOS TESTS DE test_pretooluse_triaje_notice.py FIJAN LA IDENTIDAD DE LA "
        "COORDINADORA ACTIVA AL COLECCIONAR EL MODULO (`:146`), PERO EL AVISO DE "
        "TRIAJE DECIDE CON EL ESTADO VIVO AL EJECUTAR (`_should_notice`, subproceso): "
        "UN RELEVO DE COORDINADORA ENTRE AMBOS MOMENTOS RECHAZA LA IDENTIDAD VIEJA Y "
        "PONE EN ROJO LOS 7 CASOS QUE DEPENDEN DE `REAL_SESSION_ID` (5 fallos reales "
        "medidos 05:53:44-46Z); DECISION: (c) MIXTO -- hermetico en la suite "
        "canonica (registry sintetico + `USERPROFILE` del subproceso para redirigir "
        "`Path.home()` sin tocar el hook) + tripwire vivo de formato de log reubicado "
        "opt-in con el marcador `eval` de WOT-2026-251a; DoD de mecanismo "
        "f5-01..f5-09 con 5 mutantes; cola POST-PUSH, sin dependencia dura."
    )
    base = _ps11_row(ticket, original_title, priority="Baja", status="pending")
    _write_ps11_backlog(tmp_path, [base])
    rc_without, evidence_without, _ = _run_ps11(tmp_path)
    assert rc_without == 0
    assert "GREEN" in evidence_without

    marked = _ps11_row(
        ticket,
        f"{original_title} {_ps11_marker(ticket)}",
        priority="Baja",
        status="pending",
    )
    _write_ps11_backlog(tmp_path, [marked])
    rc_without_override, evidence_without_override, _ = _run_ps11(tmp_path)
    assert rc_without_override == 1
    assert f"{ticket}: sin-override" in evidence_without_override

    marked_with_override = _ps11_row(
        ticket,
        f"{original_title} {_ps11_marker(ticket)}",
        priority="Baja",
        status="pending",
        origin=_ps11_override(),
    )
    _write_ps11_backlog(tmp_path, [marked_with_override])
    rc_with_override, evidence_with_override, _ = _run_ps11(tmp_path)
    assert rc_with_override == 0
    assert "GREEN" in evidence_with_override


def test_ps11_reads_rows_after_intercalated_prose(tmp_path):
    """m4-11: the real extractor keeps a marked row after a ``>`` line."""
    ticket = "WOT-2026-176i"
    _write_ps11_backlog(
        tmp_path,
        [
            _ps11_row("WOT-2026-176j", "ordinary pending work"),
            _ps11_row(ticket, _ps11_marker(ticket), priority="Baja"),
        ],
        intercalated_prose=True,
    )

    rc, evidence, _ = _run_ps11(tmp_path)

    assert rc == 1
    assert f"{ticket}: sin-override" in evidence


def test_ps11_preserves_close_pipeline_and_contract_files():
    """m4-10: PS11 changes neither the backlog parser nor unrelated callers."""
    result = subprocess.run(
        [
            "git",
            "diff",
            "--stat",
            "--",
            "scripts/check_backlog_contract.py",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == ""


def test_ps11_reports_calendar_invalid_marker_and_override_dates(tmp_path):
    """m4-12: impossible ISO-shaped dates are typed failures, never exceptions."""
    marker_ticket = "WOT-2026-176i"
    _write_ps11_backlog(
        tmp_path,
        [
            _ps11_row(
                marker_ticket,
                _ps11_marker(marker_ticket, "2026-02-30"),
                priority="Baja",
            )
        ],
    )
    marker_rc, marker_evidence, _ = _run_ps11(tmp_path)
    assert marker_rc == 1
    assert f"{marker_ticket}: marcador-mal-formado" in marker_evidence

    override_ticket = "WOT-2026-176j"
    _write_ps11_backlog(
        tmp_path,
        [
            _ps11_row(
                override_ticket,
                _ps11_marker(override_ticket),
                priority="Baja",
                origin=_ps11_override(valid_until="2026-02-30"),
            )
        ],
    )
    override_rc, override_evidence, _ = _run_ps11(tmp_path)
    assert override_rc == 1
    assert f"{override_ticket}: override-mal-formado" in override_evidence


def test_run_ps_measures_all_steps_after_failures(tmp_path, monkeypatch, capsys):
    """Before: one early step fails and later steps remain measurable.
    During: run the production PS formatter with deterministic observations.
    After: all named step records exist and the aggregate is fail-closed.
    """
    observations = {
        name: (1 if name == "PS1" else 0, f"output-{name}\n", 0.01)
        for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)

    rc = check_presuite.run_ps(
        "motor", tmp_path, tmp_path, "a" * 40, tmp_path / "evidence"
    )

    assert rc == 1
    output = capsys.readouterr().out
    assert output.count("STEP ") == len(check_presuite.STEP_NAMES)
    assert "STEP PS10:" in output
    assert "VERDICT: FAIL" in output
    assert len(list((tmp_path / "evidence").glob("*.log"))) == len(
        check_presuite.STEP_NAMES
    )


def test_run_ps_prints_duration_for_each_step(tmp_path, monkeypatch, capsys):
    """Before: every PS step has a measured duration in its observation.
    During: run the production PS formatter over all STEP_NAMES observations.
    After: every emitted STEP line carries the literal duration field required by d-02.
    """
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)

    assert (
        check_presuite.run_ps(
            "motor", tmp_path, tmp_path, "a" * 40, tmp_path / "evidence"
        )
        == 0
    )
    step_lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("STEP ")
    ]
    assert len(step_lines) == len(check_presuite.STEP_NAMES)
    assert all("duration_s=" in line for line in step_lines)


def test_run_ps_publishes_atomic_sidecar_without_mutating_state(
    tmp_path, monkeypatch, capsys
):
    """Before: PS has deterministic observations and a read-only state file.
    During: publish the canonical result sidecar beside the evidence logs.
    After: the sidecar is complete, indexed, and state.json is byte-for-byte unchanged.
    """
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:00:00+00:00")
    state_path = tmp_path / "state.json"
    state_path.write_text('{"pipeline_id":"pipe-398c"}\n', encoding="utf-8")
    state_before = state_path.read_bytes()
    evidence_dir = tmp_path / "presuite"

    assert (
        check_presuite.run_ps(
            "motor",
            tmp_path,
            tmp_path,
            "a" * 40,
            evidence_dir,
            {"pipeline_id": "pipe-398c"},
        )
        == 0
    )
    sidecar = json.loads((evidence_dir / "ps-result-v1.json").read_text())
    assert sidecar["pipeline_id"] == "pipe-398c"
    assert sidecar["repo"] == "motor"
    assert sidecar["tested_sha"] == "a" * 40
    assert sidecar["verdict"] == "GREEN" and sidecar["rc"] == 0
    assert [step["name"] for step in sidecar["steps"]] == list(
        check_presuite.STEP_NAMES
    )
    assert state_path.read_bytes() == state_before
    assert not list(evidence_dir.glob("*.tmp"))
    capsys.readouterr()


def test_receipt_phase_rejects_missing_or_mismatched_ps_sidecar(tmp_path):
    """Before: state carries a green PS summary without a real sidecar.
    During: build the PS receipt phase from the production sidecar reader.
    After: the phase is fail-closed and cannot certify the orphaned state summary.
    """
    sha = "b" * 40
    state = {
        "pipeline_id": "pipe-398c",
        "state_path": str(tmp_path / "state.json"),
        "ps.motor." + sha: {"verdict": "GREEN", "rc": 0, "output": "VERDICT: GREEN"},
    }
    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)
    assert entry["sha256"] is None
    assert "ps-sidecar-missing-or-corrupt" in entry["missing_reasons"]["sidecar"]


def test_receipt_phase_rejects_corrupt_ps_sidecar(tmp_path):
    """Before: a complete PS sidecar is replaced by truncated JSON.
    During: read the canonical sidecar through the receipt phase.
    After: corruption is rejected with a typed fail-closed reason.
    """
    sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    _publish_valid_ps_sidecar(state_path, state, "motor", sha)
    (state_path.parent / "presuite" / "motor" / "ps-result-v1.json").write_text(
        '{"repo":', encoding="utf-8"
    )

    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)

    assert entry["missing_reasons"]["sidecar"] == "ps-sidecar-missing-or-corrupt"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("repo", "destino", "ps-sidecar-repo-mismatch"),
        ("pipeline_id", "other-pipeline", "ps-sidecar-pipeline-mismatch"),
        ("tested_sha", "f" * 40, "ps-sidecar-sha-mismatch"),
    ],
)
def test_receipt_phase_rejects_ps_sidecar_identity_mismatch(
    tmp_path, field, value, reason
):
    """Before: a valid sidecar carries one identity field from another run.
    During: request the PS receipt for the current pipeline and repository.
    After: the mismatched identity is rejected with its specific reason.
    """
    sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    _publish_valid_ps_sidecar(state_path, state, "motor", sha)
    sidecar_path = state_path.parent / "presuite" / "motor" / "ps-result-v1.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar[field] = value
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)

    assert reason in entry["missing_reasons"]["sidecar"]


def test_receipt_phase_rejects_incoherent_ps_sidecar_verdict_and_rc(tmp_path):
    """Before: PS sidecar identity and evidence are valid but verdict/rc disagree.
    During: build the receipt phase from that sidecar.
    After: the incoherent result is rejected fail-closed.
    """
    sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    _publish_valid_ps_sidecar(state_path, state, "motor", sha)
    sidecar_path = state_path.parent / "presuite" / "motor" / "ps-result-v1.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar["verdict"] = "FAIL"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)

    assert "ps-sidecar-verdict-rc-incoherent" in entry["missing_reasons"]["sidecar"]


def test_receipt_phase_rejects_ps_sidecar_without_duration(tmp_path):
    """Before: every PS sidecar field is valid except duration_s.
    During: consume it through the receipt phase.
    After: the missing duration is typed as invalid instead of raising KeyError.
    """
    sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    _publish_valid_ps_sidecar(state_path, state, "motor", sha)
    sidecar_path = state_path.parent / "presuite" / "motor" / "ps-result-v1.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar.pop("duration_s")
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)

    assert "ps-sidecar-duration-invalid" in entry["missing_reasons"]["sidecar"]


@pytest.mark.parametrize(
    ("removed", "replacement", "reason"),
    [
        ("verdict", {"rc": 1}, "ps-sidecar-verdict-missing"),
        ("rc", {"verdict": "FAIL"}, "ps-sidecar-rc-missing"),
    ],
)
def test_receipt_phase_rejects_ps_sidecar_without_verdict_or_rc(
    tmp_path, removed, replacement, reason
):
    """Before: a sidecar omits one required verdict/return-code field.
    During: read it through the fail-closed receipt path.
    After: the absent field yields a typed reason instead of KeyError or acceptance.
    """
    sha = "e" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    _publish_valid_ps_sidecar(state_path, state, "motor", sha)
    sidecar_path = state_path.parent / "presuite" / "motor" / "ps-result-v1.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar.pop(removed)
    sidecar.update(replacement)
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    entry = check_presuite._receipt_phase(state, "PS", "motor", sha, None, None, None)

    assert reason in entry["missing_reasons"]["sidecar"]


def test_run_ps_republishes_identical_sidecar_without_temp_residue(
    tmp_path, monkeypatch
):
    """Before: deterministic PS observations target one evidence directory.
    During: publish PS twice through the production runner.
    After: both publications are byte-identical and leave no temporary files.
    """
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:00:00+00:00")
    monotonic_values = iter((100.0, 101.0, 100.0, 101.0))
    monkeypatch.setattr(
        check_presuite.time, "monotonic", lambda: next(monotonic_values)
    )
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {"pipeline_id": "pipe-398c", "state_path": str(state_path)}
    evidence_dir = state_path.parent / "presuite" / "motor"
    sha = "e" * 40

    assert (
        check_presuite.run_ps("motor", tmp_path, tmp_path, sha, evidence_dir, state)
        == 0
    )
    first = (evidence_dir / "ps-result-v1.json").read_bytes()
    assert (
        check_presuite.run_ps("motor", tmp_path, tmp_path, sha, evidence_dir, state)
        == 0
    )
    second = (evidence_dir / "ps-result-v1.json").read_bytes()

    assert second == first
    assert not list(evidence_dir.glob("*.tmp"))


def test_ps_sidecars_are_namespaced_for_motor_and_destino(tmp_path, monkeypatch):
    """Before: motor and destino share one pipeline state and evidence root.
    During: execute both PS runs against that shared root with repo namespaces.
    After: both sidecars survive and each receipt phase reads its own identity.
    """
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:00:00+00:00")
    sha_by_repo = {"motor": "c" * 40, "destino": "d" * 40}
    state_path = tmp_path / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    state = {
        "pipeline_id": "pipe-398c",
        "state_path": str(state_path),
    }
    evidence_root = tmp_path / "presuite"
    for repo, sha in sha_by_repo.items():
        assert (
            check_presuite.run_ps(
                repo,
                tmp_path,
                tmp_path,
                sha,
                evidence_root / repo,
                state,
            )
            == 0
        )

    for repo, sha in sha_by_repo.items():
        sidecar_path = evidence_root / repo / "ps-result-v1.json"
        assert json.loads(sidecar_path.read_text())["repo"] == repo
        entry = check_presuite._receipt_phase(state, "PS", repo, sha, None, None, None)
        assert entry["tested_sha"] == sha
        assert entry["verdict"] == "GREEN"
        assert entry["rc"] == 0
        assert "missing_reasons" not in entry


def test_run_ps_forwards_optional_state_without_changing_legacy_arguments(
    tmp_path, monkeypatch
):
    """Before: PS has a state document and legacy callers use five arguments.
    During: run PS with the new optional state at the end of the call.
    After: _step_commands receives the same state object without changing output.
    """
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    captured = []
    state = {"delivery_tree": {"motor": "C:/w/delivery"}}

    def fake_step_commands(*args):
        captured.append(args)
        return observations

    monkeypatch.setattr(check_presuite, "_step_commands", fake_step_commands)

    assert (
        check_presuite.run_ps(
            "motor", tmp_path, tmp_path, "a" * 40, tmp_path / "evidence", state
        )
        == 0
    )
    assert captured[0][:4] == ("motor", tmp_path, tmp_path, "a" * 40)
    assert captured[0][4] is state


def test_ps3_runs_real_backlog_contract_on_broken_and_valid_backlogs(
    tmp_path, monkeypatch
):
    """Before: PS3 is the destination backlog contract subprocess.
    During: execute the real checker once against a broken and once against a valid backlog.
    After: the broken fixture fails and the production-shaped valid fixture passes.
    """
    results = {}
    for broken in (True, False):
        root = _init_repo(tmp_path / ("destino-roto" if broken else "destino-sano"))
        _write_destination_backlog(root, broken=broken)
        _patch_unrelated_presuite_steps(monkeypatch, "check_backlog_contract.py")
        results[broken] = check_presuite._step_commands(
            "destino", root, ROOT, "a" * 40
        )["PS3"]

    assert results[True][0] != 0
    assert results[False][0] == 0, results


def test_ps3_explicit_project_root_wins_over_environment(tmp_path, monkeypatch):
    """Before: AGENT_PROJECT_ROOT may point at an unrelated root.
    During: run real PS3 with an explicit destination project root.
    After: PS3 reports the backlog from the explicit destination root.
    """
    root = _init_repo(tmp_path / "destino-sano")
    unrelated = _init_repo(tmp_path / "raiz-no-relacionada")
    _write_destination_backlog(root, broken=False)
    _write_destination_backlog(unrelated, broken=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(unrelated))
    _patch_unrelated_presuite_steps(monkeypatch, "check_backlog_contract.py")

    ps3 = check_presuite._step_commands("destino", root, ROOT, "a" * 40)["PS3"]

    assert ps3[0] == 0, ps3


def test_ps3_is_not_applicable_for_motor(tmp_path, monkeypatch):
    """Before: PS3 is destination-only.
    During: invoke motor presuite steps under arbitrary conditions.
    After: PS3 remains exactly not-applicable.
    """
    root = _init_repo(tmp_path / "motor")
    _patch_unrelated_presuite_steps(monkeypatch, "check_backlog_contract.py")

    ps3 = check_presuite._step_commands("motor", root, ROOT, "a" * 40)["PS3"]

    assert ps3 == (0, "not-applicable", 0.0)


def test_ps9_runs_real_guard_wiring_against_new_unwired_guard(tmp_path, monkeypatch):
    """Before: PS9 must audit the motor's real guard wiring policy.
    During: add a new check_* file without a policy declaration and invoke the real guard.
    After: PS9 reports the undeclared guard as a blocking failure.
    """
    root = _init_repo(tmp_path / "motor-unwired")
    shutil.copytree(ROOT / "scripts", root / "scripts", dirs_exist_ok=True)
    (root / "scripts" / "check_new_unwired_fixture.py").write_text(
        "def check_new_unwired_fixture():\n    return True\n", encoding="utf-8"
    )
    _patch_unrelated_presuite_steps(monkeypatch, "check_guard_wiring.py")
    ps9 = check_presuite._step_commands("motor", root, root, "a" * 40)["PS9"]

    assert ps9[0] == 1
    assert "check_new_unwired_fixture" in ps9[1]


def test_ps5_runs_both_real_mutation_harnesses_and_rejects_unanchored_pattern(
    tmp_path, monkeypatch
):
    """Before: PS5 must validate both mutation harnesses against the motor root.
    During: run both real validate-only CLIs, then remove one table pattern from its target.
    After: two clean validations pass; one real unanchored pattern makes PS5 fail.
    """
    for broken in (False, True):
        root = _init_repo(
            tmp_path / ("motor-ps5-broken" if broken else "motor-ps5-clean")
        )
        shutil.copytree(ROOT / "scripts", root / "scripts", dirs_exist_ok=True)
        if broken:
            spec = importlib.util.spec_from_file_location(
                "mutate_flight_detectors_fixture",
                root / "scripts" / "flight" / "mutate_flight_detectors.py",
            )
            assert spec is not None and spec.loader is not None
            validator = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(validator)
            _mid, _box, filename, pattern, _replacement = validator._selected(
                "all", ""
            )[0]
            target = root / "scripts" / "flight" / filename
            target.write_text(
                target.read_text(encoding="utf-8").replace(pattern, "", 1),
                encoding="utf-8",
            )
        _patch_unrelated_presuite_steps(
            monkeypatch,
            "mutate_flight_detectors.py",
            "mutate_comms_alert.py",
        )
        ps5 = check_presuite._step_commands("motor", root, root, "a" * 40)["PS5"]
        if broken:
            assert ps5[0] != 0
            assert ps5[1].count("casa 0 veces") == 1
        else:
            assert ps5[0] == 0
            assert ps5[1].count("patrones validados:") == 2


def _prepare_gitleaks_range_repo(tmp_path: Path, name: str, *, leaked: bool) -> Path:
    """Create a real remote range with a clean or synthetic Gitleaks finding."""
    root = _init_repo(tmp_path / name)
    template = ROOT / "agent_system" / "templates" / "gitleaks.config.toml"
    (root / ".gitleaks.toml").write_bytes(template.read_bytes())
    _git(root, "add", ".gitleaks.toml")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "gitleaks config",
    )
    _add_main_remote(root, tmp_path)
    _git(root, "fetch", "origin", "main")
    if leaked:
        pem_body = "\n".join(
            "MIIEowIBAAKCAQEA" + ("Zm9vYmFyMTIzNDU2Nzg5" * 3) for _ in range(4)
        )
        content = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            + pem_body
            + ("\n-----END RSA PRIVATE KEY-----\n")
        )
    else:
        content = "clean range content\n"
    (root / "range-only.txt").write_text(content, encoding="utf-8")
    _git(root, "add", "range-only.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "gitleaks range case",
    )
    return root


def test_ps1_runs_real_gitleaks_for_clean_and_finding_ranges(tmp_path, monkeypatch):
    """Before: PS1 must scan the actual origin/main..HEAD range in both repos.
    During: run the real ticket-window gate with a clean and a synthetic secret commit.
    After: each clean range passes and each finding range fails in observations[PS1].
    """
    real_load_script = check_presuite._load_script
    _patch_unrelated_presuite_steps(monkeypatch)
    monkeypatch.setattr(check_presuite, "_load_script", real_load_script)
    outcomes = {}
    for repo in ("motor", "destino"):
        for leaked in (False, True):
            root = _prepare_gitleaks_range_repo(
                tmp_path, f"{repo}-{'leak' if leaked else 'clean'}", leaked=leaked
            )
            outcome = check_presuite._step_commands(repo, root, ROOT, "a" * 40)["PS1"]
            outcomes[(repo, leaked)] = outcome

    assert all(outcomes[(repo, False)][0] == 0 for repo in ("motor", "destino")), (
        outcomes
    )
    assert all(outcomes[(repo, True)][0] != 0 for repo in ("motor", "destino")), (
        outcomes
    )


def test_ps2_precommit_internal_error_is_binary_fail(tmp_path, monkeypatch, capsys):
    """Before: pre-commit crashes internally and returns its rc=3 sentinel.
    During: run PS2 through the production step map and aggregate its output.
    After: rc=3 is preserved, explicitly named, and classified as PS2 FAIL.
    """
    _patch_ps2_step_dependencies(monkeypatch)
    monkeypatch.setattr(
        check_presuite,
        "_run_precommit_prepush",
        lambda *_: (3, "unexpected pre-commit crash", 0.25),
    )
    observations = check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)
    assert observations["PS2"] == (
        3,
        "pre-commit-internal-error: unexpected pre-commit crash",
        0.25,
    )
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)

    rc = check_presuite.run_ps("motor", tmp_path, ROOT, "a" * 40, tmp_path / "evidence")
    output = capsys.readouterr().out

    assert rc == 1
    assert "STEP PS2: FAIL" in output
    assert "STEP PS2: NO_VERIFICABLE" not in output
    assert "VERDICT: FAIL" in output


def test_run_pp_writes_repo_derived_receipt_without_state_mutation(
    tmp_path, monkeypatch, capsys
):
    """Before: a real-shaped state document and repository observations exist.
    During: compose PP using the remote-derived repository key.
    After: the receipt is discoverable and state.json bytes are unchanged.
    """
    _, root, motor, state_path, _state, sha = _real_state_fixture(tmp_path)
    _write_last_run(root, sha)
    receipt_dir = root / ".agent" / "runtime" / "pipeline_close"
    for existing in receipt_dir.glob("receipt_*.json"):
        existing.unlink()
    baseline_state = json.loads(state_path.read_text(encoding="utf-8"))
    baseline_state["remote_sha_by_repo"]["motor"] = "c" * 40
    state_path.write_text(json.dumps(baseline_state), encoding="utf-8")
    before = state_path.read_bytes()

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_suite_record",
        lambda _root: {
            "started_at": "2099-01-01T00:00:00+00:00",
            "finished_at": "2099-01-01T00:01:00+00:00",
            "duration_s": 60.0,
            "tested_commit_sha": sha,
        },
    )
    history_path = root / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
    history_record = json.loads(history_path.read_text(encoding="utf-8"))
    history_record.update(
        {
            "started_at": "2099-01-01T00:00:00+00:00",
            "finished_at": "2099-01-01T00:01:00+00:00",
        }
    )
    history_path.write_text(json.dumps(history_record) + "\n", encoding="utf-8")

    def fake_git(root, *args):
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return 0, "c" * 40 + "\trefs/heads/main\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, sha + "\n", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2099-01-01T00:02:00+00:00")
    rc = check_presuite.run_pp("motor", root, motor, sha, state_path)

    assert rc == 0
    assert state_path.read_bytes() == before
    receipt = (
        root / ".agent" / "runtime" / "pipeline_close" / f"receipt_actual_{sha}.json"
    )
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["repo"] == "actual"
    assert payload["phases"]["PP"]["sha256"]
    from scripts.flight import check_pipeline_close_receipt

    assert check_pipeline_close_receipt.verify(root, sha, root).ok
    assert "VERDICT: GREEN" in capsys.readouterr().out


def test_run_pp_receipt_records_real_failure_in_pp_phase(tmp_path, monkeypatch):
    """Before: the live HEAD differs from the SHA being checked.
    During: let run_pp pass its real boolean result to the receipt writer.
    After: the on-disk PP phase is FAIL rather than hardcoded PASS.
    """
    _, root, motor, state_path, _state, sha = _real_state_fixture(tmp_path)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)

    def fake_git(repo_root, *args):
        del repo_root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return 0, sha + "\trefs/heads/main\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, "d" * 40 + "\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    assert check_presuite.run_pp("motor", root, motor, sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_actual_{sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert receipt["verdict"] == "FAIL"
    assert receipt["phases"]["PP"]["verdict"] == "FAIL"


def test_receipt_preserves_declared_k_l2_metadata_and_is_idempotent(
    tmp_path, monkeypatch
):
    """Before: K/L2 are satisfied by live declaration artifacts.
    During: emit the production PP receipt twice.
    After: DECLARADO and authority metadata survive without format drift.
    """
    _, root, motor, state_path, state, sha = _real_state_fixture(tmp_path)
    project_root = Path(state["project_root"])
    pipeline_id = state["pipeline_id"]
    declarations = {}
    for phase, guard in (
        ("K", "check_retro_p13.py"),
        ("L2", "check_pipeline_residues.py"),
    ):
        payload = {
            "schema": "pipeline-phase-declaration-v1",
            "pipeline_id": pipeline_id,
            "phase": phase,
            "verdict": "DECLARADO",
            "target_guard": guard,
            "target_sha": sha,
            "reason": "decision humana trazable",
            "user_message_id": "4d00825b-04bb-41b1-a450-50f428d579e2",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        payload["sha256"] = hashlib.sha256(canonical).hexdigest()
        path = (
            project_root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / pipeline_id
            / "declarations"
            / f"{phase}.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        declarations[phase] = payload | {"artifact_path": str(path.resolve())}
        state["phases"][phase]["verdict"] = "DECLARADO"
        state["phases"][phase]["rc"] = 0
        state["phases"][phase]["declaration"] = declarations[phase]

    state["remote_sha_by_repo"]["motor"] = "c" * 40
    state_path.write_text(json.dumps(state), encoding="utf-8")

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args[:3] == ("remote", "get-url", "--push")
            else (0, "c" * 40 + "\trefs/heads/main\n", 0.0)
            if args[:2] == ("ls-remote", "origin")
            else (0, sha + "\n", 0.0)
            if args[:2] == ("rev-parse", "HEAD")
            else (0, "", 0.0)
        ),
    )

    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)
    assert rc == 0
    assert payload["phases"]["K"]["verdict"] == "DECLARADO"
    assert payload["phases"]["L2"]["declaration"]["user_message_id"]
    receipt_path = (
        root / ".agent" / "runtime" / "pipeline_close" / f"receipt_actual_{sha}.json"
    )
    first = receipt_path.read_bytes()
    check_presuite._receipt("motor", root, motor, sha, state, True)
    assert receipt_path.read_bytes() == first


def test_receipt_uses_main_ref_instead_of_remote_symbolic_head(tmp_path, monkeypatch):
    """Before: remote HEAD names another branch than main.
    During: compose the receipt against the explicit refs/heads/main ref.
    After: remote_sha is main's SHA, so reverting to HEAD makes this test red.
    """
    _, root, motor, _state_path, state, sha = _real_state_fixture(tmp_path)
    state["remote_sha_by_repo"]["motor"] = "c" * 40

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)

    def fake_git(root, *args):
        del root
        if args == ("remote", "get-url", "--push", "origin"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args == ("ls-remote", "origin", "HEAD"):
            return 0, "b" * 40 + "\tother-branch\n", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return 0, "c" * 40 + "\trefs/heads/main\n", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)

    assert rc == 0
    assert payload["remote_sha"] == "c" * 40


def test_receipt_records_and_enforces_tested_sha_invariant(tmp_path, monkeypatch):
    """Before: all phases report the pushed SHA, then S reports another one.
    During: build two receipts and enforce the four-way tested-SHA equality.
    After: equal SHAs pass; the deliberate mismatch fails with its reason.
    """
    _, root, motor, _state_path, state, sha = _real_state_fixture(tmp_path)
    state["remote_sha_by_repo"]["motor"] = "c" * 40

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "c" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)
    assert rc == 0
    assert payload["verdict"] == "PASS"
    assert all(
        payload["phases"][phase]["tested_sha"] == sha
        for phase in ("K", "L1", "PS", "S", "PP")
    )
    assert all(payload["phases"][phase]["sha256"] for phase in ("K", "L1", "PS", "S"))

    _write_last_run(motor, "d" * 40)
    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)
    assert rc == 1
    assert payload["verdict"] == "FAIL"
    assert "tested-sha-mismatch" in payload["reason"]
    assert "S=" in payload["reason"]


def test_receipt_uses_last_run_window_for_suite_phase(tmp_path, monkeypatch):
    """Before: phases.S contains seal-verification timestamps.
    During: provide a distinct pytest-safe last-run suite window.
    After: receipt S timestamps come only from last-run.json.
    """
    _, root, motor, _state_path, state, sha = _real_state_fixture(tmp_path)
    state["remote_sha_by_repo"]["motor"] = "c" * 40

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "c" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    monotonic_values = itertools.chain([100.0], itertools.repeat(103.5))
    monkeypatch.setattr(
        check_presuite.time, "monotonic", lambda: next(monotonic_values)
    )
    pp_started = next(monotonic_values)
    payload, rc = check_presuite._receipt(
        "motor", root, motor, sha, state, True, pp_started=pp_started
    )
    assert rc == 0
    assert payload["phases"]["S"]["started_at"] == "last-run-suite-start"
    assert payload["phases"]["S"]["finished_at"] == "last-run-suite-finish"
    assert payload["phases"]["S"]["started_at"] != state["phases"]["S"]["started_at"]
    assert payload["phases"]["K"]["duration_s"] == state["phases"]["K"]["duration_s"]
    assert payload["phases"]["L1"]["duration_s"] == state["phases"]["L1"]["duration_s"]
    assert (
        payload["phases"]["PS"]["duration_s"] == state[f"ps.motor.{sha}"]["duration_s"]
    )
    assert payload["phases"]["S"]["duration_s"] == 3.5
    assert payload["phases"]["PP"]["duration_s"] > 0


def test_receipt_reads_suite_seal_and_history_from_motor_root(tmp_path, monkeypatch):
    """Before: destination and motor have different canonical suite seals.
    During: compose the destination receipt with the motor's suite evidence.
    After: S carries the motor SHA, window, and exactly its matching history row.
    """
    root = tmp_path / "destino"
    motor = tmp_path / "motor"
    root.mkdir()
    motor.mkdir()
    sha = "d" * 40
    motor_sha = "m" * 40

    def write_seal(base: Path, tested_sha: str, started: str, finished: str) -> None:
        runtime = base / ".agent" / "runtime" / "pytest-safe"
        runtime.mkdir(parents=True)
        record = {
            "status": "finished",
            "level": "all",
            "args_mode": "default_discovery",
            "tested_commit_sha": tested_sha,
            "started_at": started,
            "finished_at": finished,
            "duration_s": 12.5,
            "exit_code": 0,
        }
        (runtime / "last-run.json").write_text(json.dumps(record), encoding="utf-8")
        (runtime / "run_history.jsonl").write_text(
            json.dumps(record) + "\n", encoding="utf-8"
        )

    write_seal(root, sha, "destination-start", "destination-finish")
    write_seal(motor, motor_sha, "motor-start", "motor-finish")
    state = {
        "pipeline_id": "motor-seal-source",
        "project_root": str(root),
        "sha_by_repo": {"motor": motor_sha, "destino": sha},
        "remote_sha_by_repo": {"destino": "r" * 40},
        "phases": {},
    }

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda _root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "r" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    def fake_phase(
        current_state, phase, repo, pushed_sha, started, finished, duration, pp
    ):
        del current_state, repo, pp
        tested = motor_sha if phase == "S" else pushed_sha
        return {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": started,
            "finished_at": finished,
            "sha256": phase,
            "tested_sha": tested,
            "duration_s": duration,
        }

    monkeypatch.setattr(check_presuite, "_receipt_phase", fake_phase)
    payload, rc = check_presuite._receipt("destino", root, motor, sha, state, True)

    assert rc == 0
    assert payload["phases"]["S"]["tested_sha"] == motor_sha
    assert payload["phases"]["S"]["started_at"] == "motor-start"
    assert payload["phases"]["S"]["finished_at"] == "motor-finish"


def test_suite_history_rejects_seal_without_tested_commit_sha(tmp_path):
    record = {
        "started_at": "suite-start",
        "finished_at": "suite-finish",
        "status": "finished",
        "level": "all",
        "args_mode": "default_discovery",
        "exit_code": 0,
    }

    assert (
        check_presuite._suite_history_error(tmp_path, record)
        == "suite-tested-sha-missing"
    )


def test_receipt_injects_motor_suite_sha_into_real_s_receipt_phase(
    tmp_path, monkeypatch
):
    """The production receipt phase must consume the motor suite SHA itself."""
    _, root, motor, _state_path, state, sha = _real_state_fixture(tmp_path)
    state["phases"]["S"].pop("tested_sha", None)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda _root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (
                0,
                state["remote_sha_by_repo"]["motor"] + "\trefs/heads/main\n",
                0.0,
            )
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)

    assert rc == 0
    assert payload["phases"]["S"]["tested_sha"] == state["sha_by_repo"]["motor"]


def test_receipt_does_not_reuse_pp_when_suite_identity_changes(tmp_path, monkeypatch):
    """Before: a prior PP receipt has the same pushed SHA but an older S.
    During: emit PP again after the suite seal changes identity.
    After: the new PP timestamps are retained instead of stale previous_pp.
    """
    root = tmp_path / "repo"
    motor = tmp_path / "motor"
    root.mkdir()
    motor.mkdir()
    sha = motor_sha = "a" * 40
    state = {
        "pipeline_id": "pp-refresh",
        "project_root": str(root),
        "sha_by_repo": {"motor": motor_sha},
        "remote_sha_by_repo": {"motor": "b" * 40},
        "phases": {},
    }

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda _root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "b" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )
    seals = iter(
        [
            {
                "started_at": "suite-1-start",
                "finished_at": "suite-1-finish",
                "duration_s": 1.0,
                "tested_commit_sha": sha,
            },
            {
                "started_at": "suite-2-start",
                "finished_at": "suite-2-finish",
                "duration_s": 2.0,
                "tested_commit_sha": sha,
            },
        ]
    )
    monkeypatch.setattr(check_presuite, "_suite_record", lambda _root: next(seals))
    monkeypatch.setattr(check_presuite, "_suite_history_error", lambda *_: None)
    now = iter(["pp-1-start", "pp-1-finish", "pp-2-start", "pp-2-finish"])
    monkeypatch.setattr(check_presuite, "_now", lambda: next(now))

    def fake_phase(
        current_state, phase, repo, pushed_sha, started, finished, duration, pp
    ):
        del current_state, repo, pp
        return {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": started,
            "finished_at": finished,
            "sha256": phase,
            "tested_sha": pushed_sha,
            "duration_s": duration,
        }

    monkeypatch.setattr(check_presuite, "_receipt_phase", fake_phase)
    first, first_rc = check_presuite._receipt("motor", root, motor, sha, state, True)
    second, second_rc = check_presuite._receipt("motor", root, motor, sha, state, True)

    assert first_rc == second_rc == 0
    assert first["phases"]["PP"]["started_at"] == "pp-1-start"
    assert second["phases"]["PP"]["started_at"] == "pp-2-start"


def test_receipt_incorporates_valid_l2_when_k_declared_and_p_pending(
    tmp_path, monkeypatch
):
    """Before: K is declared, P is NO_VERIFICABLE and L2 is not in state.
    During: load the canonical L2 declaration while composing PP.
    After: the receipt contains validated L2 metadata without state mutation.
    """
    root = tmp_path / "repo"
    motor = tmp_path / "motor"
    root.mkdir()
    motor.mkdir()
    sha = motor_sha = "a" * 40
    metadata = {
        "artifact_path": str(root / "l2.json"),
        "sha256": "h" * 64,
        "user_message_id": "4d00825b-04bb-41b1-a450-50f428d579e2",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "pipeline_id": "l2-before-p",
        "phase": "L2",
        "target_guard": "check_pipeline_residues.py",
        "target_sha": motor_sha,
    }
    state = {
        "pipeline_id": "l2-before-p",
        "project_root": str(root),
        "sha_by_repo": {"motor": motor_sha},
        "remote_sha_by_repo": {"motor": "b" * 40},
        "phases": {
            "K": {"verdict": "DECLARADO", "rc": 0, "declaration": metadata},
            "P": {"verdict": "NO_VERIFICABLE", "rc": 1},
        },
    }

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(check_presuite, "_state_declaration_error", lambda *args: None)
    monkeypatch.setattr(
        check_presuite.declared_phase,
        "load_and_validate",
        lambda *args, **kwargs: type(
            "Result", (), {"ok": True, "reason": "ok", "metadata": metadata}
        )(),
    )
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda _root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "b" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )
    monkeypatch.setattr(
        check_presuite,
        "_suite_record",
        lambda _root: {
            "started_at": "suite-start",
            "finished_at": "suite-finish",
            "duration_s": 1.0,
            "tested_commit_sha": sha,
        },
    )
    monkeypatch.setattr(check_presuite, "_suite_history_error", lambda *_: None)

    def fake_phase(
        current_state, phase, repo, pushed_sha, started, finished, duration, pp
    ):
        del repo, pp
        if phase == "L2":
            assert current_state["phases"]["L2"]["declaration"] == metadata
            return {
                "verdict": "DECLARADO",
                "rc": 0,
                "started_at": "l2-start",
                "finished_at": "l2-finish",
                "sha256": metadata["sha256"],
                "tested_sha": pushed_sha,
                "declaration": metadata,
            }
        return {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": started,
            "finished_at": finished,
            "sha256": phase,
            "tested_sha": pushed_sha,
            "duration_s": duration,
        }

    monkeypatch.setattr(check_presuite, "_receipt_phase", fake_phase)
    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)

    assert rc == 0
    assert payload["phases"]["L2"]["declaration"] == metadata


def test_receipt_rejects_invalid_l2_declaration_without_marking_it_declared(
    tmp_path, monkeypatch
):
    """An expired or wrong-SHA L2 declaration remains NO_VERIFICABLE.

    Before: K is declared and P is pending, but the canonical L2 declaration
    cannot be validated.  During: compose the receipt-local L2 state.
    After: PP is not green and L2 has no declaration metadata.
    """
    root = tmp_path / "repo"
    motor = tmp_path / "motor"
    root.mkdir()
    motor.mkdir()
    sha = motor_sha = "a" * 40
    metadata = {
        "artifact_path": str(root / "l2.json"),
        "sha256": "h" * 64,
        "user_message_id": "4d00825b-04bb-41b1-a450-50f428d579e2",
        "expires_at": "2000-01-01T00:00:00+00:00",
        "pipeline_id": "l2-before-p",
        "phase": "L2",
        "target_guard": "check_pipeline_residues.py",
        "target_sha": "b" * 40,
    }
    state = {
        "pipeline_id": "l2-before-p",
        "project_root": str(root),
        "sha_by_repo": {"motor": motor_sha},
        "remote_sha_by_repo": {"motor": "b" * 40},
        "phases": {
            "K": {"verdict": "DECLARADO", "rc": 0, "declaration": metadata},
            "P": {"verdict": "NO_VERIFICABLE", "rc": 1},
        },
    }

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(check_presuite, "_state_declaration_error", lambda *args: None)
    monkeypatch.setattr(
        check_presuite.declared_phase,
        "load_and_validate",
        lambda *args, **kwargs: type(
            "Result",
            (),
            {
                "ok": False,
                "reason": "expirada o SHA no coincide",
                "metadata": None,
            },
        )(),
    )
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda _root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "b" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )
    monkeypatch.setattr(
        check_presuite,
        "_suite_record",
        lambda _root: {
            "started_at": "suite-start",
            "finished_at": "suite-finish",
            "duration_s": 1.0,
            "tested_commit_sha": sha,
        },
    )
    monkeypatch.setattr(check_presuite, "_suite_history_error", lambda *_: None)

    def fake_phase(
        current_state, phase, repo, pushed_sha, started, finished, duration, pp
    ):
        del repo, pp
        if phase == "L2":
            assert current_state["phases"]["L2"]["verdict"] == "NO_VERIFICABLE"
            assert "declaration" not in current_state["phases"]["L2"]
            return {
                "verdict": "NO_VERIFICABLE",
                "rc": 1,
                "started_at": "l2-start",
                "finished_at": "l2-finish",
                "sha256": "invalid-l2",
                "tested_sha": pushed_sha,
            }
        return {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": started,
            "finished_at": finished,
            "sha256": phase,
            "tested_sha": pushed_sha,
            "duration_s": duration,
        }

    monkeypatch.setattr(check_presuite, "_receipt_phase", fake_phase)
    payload, rc = check_presuite._receipt("motor", root, motor, sha, state, True)

    assert rc == 1
    assert payload["verdict"] == "FAIL"
    assert payload["phases"]["L2"]["verdict"] == "NO_VERIFICABLE"
    assert "declaration" not in payload["phases"]["L2"]
    assert "declaration L2" in payload["reason"]


def test_receipt_marks_absent_state_field_without_inventing_value(
    tmp_path, monkeypatch
):
    """m-40: un started_at ausente queda null y con motivo explícito."""
    _, root, motor, state_path, state, sha = _real_state_fixture(tmp_path)
    state["phases"]["K"].pop("started_at")
    state_path.write_text(json.dumps(state), encoding="utf-8")

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, state["remote_sha_by_repo"]["motor"] + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    payload, _ = check_presuite._receipt("motor", root, motor, sha, state, True)
    phase = payload["phases"]["K"]
    assert phase["started_at"] is None
    assert phase["missing_reasons"]["started_at"] == "no-registrado-en-state.json"
    assert phase["finished_at"] == state["phases"]["K"]["finished_at"]
    assert all(value is not None for key, value in phase.items() if key != "started_at")


@pytest.mark.parametrize(
    ("baseline", "remote", "ancestry_rc", "expected"),
    [
        ("a" * 40, "a" * 40, 0, None),
        ("a" * 40, "b" * 40, 0, "remote-advanced-since-baseline"),
        (None, "a" * 40, 0, "remote-baseline-missing"),
        ("__null__", "a" * 40, 0, "remote-baseline-missing"),
    ],
)
def test_receipt_enforces_persisted_remote_baseline(
    tmp_path, monkeypatch, baseline, remote, ancestry_rc, expected
):
    """m-49: el remoto debe coincidir con el baseline persistido además de ser ancestro."""
    root, motor, state_path, state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path, remote_sha="a" * 40)
    )
    if baseline is None:
        state["remote_sha_by_repo"].pop("destino")
    elif baseline == "__null__":
        state["remote_sha_by_repo"]["destino"] = None
    else:
        state["remote_sha_by_repo"]["destino"] = baseline
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _patch_destination_pp_git(
        monkeypatch,
        destino_sha,
        remote_sha=remote,
        ancestry_rc=ancestry_rc,
    )

    rc = check_presuite.run_pp("destino", root, motor, destino_sha, state_path)
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    if expected is None:
        assert rc == 0
        assert "remote-" not in receipt.get("reason", "")
    else:
        assert rc == 1
        assert expected in receipt["reason"]


def test_pp_prints_collect_push_context_phrase_for_each_repo(tmp_path, capsys):
    """m-40: motor y destino emiten la frase que deriva el autorizador real."""
    _, motor, _unused_motor, state_path, state, _motor_sha = _real_state_fixture(
        tmp_path, repo="motor"
    )
    (state_path.parent / "HOJA_MEMORIA.md").write_bytes(
        f"pipeline: {state['pipeline_id']}\nlecciones: 1\ntexto\n".encode()
    )
    destino = tmp_path / "destino"
    _write_last_run(destino, state["sha_by_repo"]["destino"])
    auth = check_presuite._load_script(
        ROOT,
        "scripts/flight/verify_user_authorization.py",
        "phrase_test_authorizer",
    )
    for repo, root in (("motor", motor), ("destino", destino)):
        old_sha = state["sha_by_repo"][repo]
        (root / f"phrase-{repo}.txt").write_text("phrase\n", encoding="utf-8")
        _git(root, "add", f"phrase-{repo}.txt")
        _git(
            root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            f"phrase {repo}",
        )
        sha = _git(root, "rev-parse", "HEAD")
        state["sha_by_repo"][repo] = sha
        ps_entry = state.pop(f"ps.{repo}.{old_sha}")
        ps_entry["sha"] = sha
        state[f"ps.{repo}.{sha}"] = ps_entry
        if repo == "motor":
            state["phases"]["S"]["tested_sha"] = sha
        state_path.write_text(json.dumps(state), encoding="utf-8")
        _write_last_run(root, sha)
        _publish_valid_ps_sidecar(state_path, state, repo, sha)
        context, reason = auth.collect_push_context(root, tested_commit_sha=sha)
        assert reason is None
        assert context is not None
        assert check_presuite.run_pp(repo, root, motor, sha, state_path) == 0
        assert context.expected.phrase in capsys.readouterr().out


def test_receipt_backup_preserves_previous_bytes(tmp_path, monkeypatch):
    """Before: a first PP receipt already exists on disk.
    During: write a second receipt with a different verdict.
    After: one timestamped sibling preserves the previous bytes exactly.
    """
    root, motor, state_path, state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha)
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_destino_{destino_sha}.json"
    )

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 0
    previous_bytes = path.read_bytes()
    _write_last_run(motor, "3" * 40)
    state_path.write_text(json.dumps(state), encoding="utf-8")

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    backups = list(path.parent.glob(f"{path.stem}.prev-*.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == previous_bytes
    assert path.read_bytes() != previous_bytes


def test_receipt_without_previous_has_no_backup(tmp_path, monkeypatch):
    """Before: no receipt exists for this repository and SHA.
    During: compose the first PP receipt.
    After: no prev backup is created.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha)
    receipt_dir = root / ".agent" / "runtime" / "pipeline_close"
    receipt_path = receipt_dir / f"receipt_destino_{destino_sha}.json"
    assert not receipt_path.exists()

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 0
    assert not list(receipt_dir.glob(f"receipt_destino_{destino_sha}.prev-*.json"))


def test_receipt_backup_failure_is_fail_closed(tmp_path, monkeypatch):
    """Before: an existing receipt cannot be copied to its backup.
    During: compose PP while the backup operation raises an I/O error.
    After: the old bytes remain untouched and the receipt fails closed.
    """
    root, motor, _state_path, state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha)
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_destino_{destino_sha}.json"
    )
    previous_bytes = b"\xff\x00previous receipt\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(previous_bytes)

    def fail_backup(_path):
        raise OSError("synthetic backup failure")

    monkeypatch.setattr(check_presuite, "_backup_receipt", fail_backup)
    payload, rc = check_presuite._receipt(
        "destino", root, motor, destino_sha, state, True
    )

    assert rc == 1
    assert payload["verdict"] == "FAIL"
    assert "receipt-backup-failed" in payload["reason"]
    assert path.read_bytes() == previous_bytes


def test_run_pp_loads_authorizer_from_motor_when_destination_has_no_script(
    tmp_path, monkeypatch
):
    """Before: destination and motor are separate Git sandboxes.
    During: run the destination PP path with the real motor authorizer.
    After: no FileNotFoundError is raised and the derived receipt is written.
    """
    _, destino, motor, state_path, state, sha = _real_state_fixture(
        tmp_path, repo="destino"
    )
    assert state["sha_by_repo"]["motor"] != state["sha_by_repo"]["destino"]
    state["remote_sha_by_repo"]["destino"] = "b" * 40
    state_path.write_text(json.dumps(state), encoding="utf-8")

    def fake_git(root, *args):
        del root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/destino.git\n", 0.0
        if args[:3] == ("ls-remote", "origin", "refs/heads/main"):
            return 0, "b" * 40 + "\trefs/heads/main\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, sha + "\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    assert check_presuite.run_pp("destino", destino, motor, sha, state_path) == 0
    receipt = (
        destino
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_destino_{sha}.json"
    )
    assert json.loads(receipt.read_text(encoding="utf-8"))["repo"] == "destino"


def test_destination_receipt_compares_s_against_motor_sha(tmp_path, monkeypatch):
    """Before: destination and motor have distinct fixed SHAs.
    During: run PP with S tested against the motor SHA.
    After: the destination receipt passes without a spurious S mismatch.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha)

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 0


def test_receipt_accepts_remote_ancestor(tmp_path, monkeypatch):
    """Before: the remote main commit is contained by the tested SHA.
    During: fetch main and verify remote ancestry while composing PP.
    After: a readable ancestor adds no remote failure reason.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path, remote_sha="a" * 40)
    )
    _patch_destination_pp_git(
        monkeypatch, destino_sha, remote_sha="a" * 40, ancestry_rc=0
    )

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 0
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert "remote-" not in receipt.get("reason", "")


def test_receipt_rejects_remote_not_ancestor(tmp_path, monkeypatch):
    """Before: remote main contains commits absent from the tested SHA.
    During: make merge-base report the documented non-ancestor result.
    After: the receipt fails with the explicit remote advancement reason.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path, remote_sha="a" * 40)
    )
    _patch_destination_pp_git(
        monkeypatch, destino_sha, remote_sha="a" * 40, ancestry_rc=1
    )

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert "remote-advanced-not-ancestor" in receipt["reason"]


def test_receipt_rejects_remote_fetch_failure(tmp_path, monkeypatch):
    """Before: fetching remote main fails.
    During: compose PP with the fetch failure in the shared reasons list.
    After: the receipt fails closed with remote-fetch-failed.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha, fetch_rc=2)

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert "remote-fetch-failed" in receipt["reason"]


def test_receipt_rejects_unreadable_remote_sha(tmp_path, monkeypatch):
    """Before: ls-remote cannot read refs/heads/main.
    During: compose PP with no usable remote SHA.
    After: the receipt fails closed with remote-unreadable-for-verdict.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    _patch_destination_pp_git(monkeypatch, destino_sha, remote_rc=2)

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert "remote-unreadable-for-verdict" in receipt["reason"]


def test_receipt_rejects_unreadable_remote_ancestry(tmp_path, monkeypatch):
    """Before: merge-base cannot decide remote ancestry.
    During: return an unexpected Git status from the ancestry check.
    After: the receipt fails closed with remote-ancestry-unreadable.
    """
    root, motor, state_path, _state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path, remote_sha="a" * 40)
    )
    _patch_destination_pp_git(
        monkeypatch, destino_sha, remote_sha="a" * 40, ancestry_rc=128
    )

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert "remote-ancestry-unreadable" in receipt["reason"]


def test_destination_receipt_rejects_wrong_motor_s_sha(tmp_path, monkeypatch):
    """Before: S reports a SHA different from the motor SHA.
    During: compose the destination PP receipt.
    After: the receipt fails and names S in tested-sha-mismatch.
    """
    root, motor, state_path, state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    state["phases"]["S"]["tested_sha"] = destino_sha
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(motor, "3" * 40)
    _patch_destination_pp_git(monkeypatch, destino_sha)

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) == 1
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert receipt["verdict"] == "FAIL"
    assert "tested-sha-mismatch" in receipt["reason"]
    assert "S=" in receipt["reason"]


def test_destination_receipt_rejects_missing_motor_sha(tmp_path, monkeypatch):
    """Before: state has no readable motor SHA.
    During: compose the destination PP receipt fail-closed.
    After: missing motor identity cannot silently pass.
    """
    root, motor, state_path, state, _motor_sha, destino_sha = (
        _fixed_destination_receipt_fixture(tmp_path)
    )
    state["sha_by_repo"].pop("motor")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _patch_destination_pp_git(monkeypatch, destino_sha)

    assert check_presuite.run_pp("destino", root, motor, destino_sha, state_path) != 0
    receipt = json.loads(
        (
            root
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{destino_sha}.json"
        ).read_text(encoding="utf-8")
    )
    assert receipt["verdict"] == "FAIL"
    assert "motor-sha-unreadable" in receipt["reason"]


@pytest.mark.parametrize(
    "condition", ["environment", "role", "lock", "foreign", "disk"]
)
def test_ps0b_each_condition_fails_independently(tmp_path, monkeypatch, condition):
    """Before: exactly one of PS0b's five conditions is violated.
    During: measure the complete PS0b observation set.
    After: the violated condition is the only FAIL and the aggregate is FAIL.
    """
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.setattr(check_presuite, "_ps0b_role_gate", lambda *_: (0, "role ok"))
    monkeypatch.setattr(check_presuite, "_ps0b_lock_check", lambda *_: (0, "lock ok"))
    monkeypatch.setattr(
        check_presuite, "_ps0b_foreign_pytest", lambda *_: (0, "foreign ok")
    )
    if condition == "environment":
        monkeypatch.setenv("PYTHONUTF8", "1")
    elif condition == "role":
        monkeypatch.setattr(
            check_presuite, "_ps0b_role_gate", lambda *_: (1, "role fail")
        )
    elif condition == "lock":
        monkeypatch.setattr(
            check_presuite, "_ps0b_lock_check", lambda *_: (1, "lock stale")
        )
    elif condition == "foreign":
        monkeypatch.setattr(
            check_presuite, "_ps0b_foreign_pytest", lambda *_: (1, "foreign fail")
        )
    else:
        monkeypatch.setattr(
            check_presuite.shutil,
            "disk_usage",
            lambda *_: type("Usage", (), {"free": 1})(),
        )

    rc, output = check_presuite._ps0b_observations(tmp_path, ROOT)

    assert rc == 1
    failed = [line for line in output.splitlines() if "rc=1" in line]
    assert len(failed) == 1
    assert condition in failed[0]


def test_precommit_prepush_helper_preserves_red_hook_rc(tmp_path):
    """Before: a sandbox has a real pre-push hook that exits red.
    During: invoke the production PS2 pre-push executor over its real range.
    After: PS2's helper preserves the hook's non-zero return code and output.
    """
    root = _init_repo(tmp_path / "red-hook")
    (root / ".pre-commit-config.yaml").write_text(
        """repos:
  - repo: local
    hooks:
      - id: red-hook
        name: red-hook
        entry: python -c 'import sys; sys.exit(1)'
        language: system
        stages: [pre-push]
        always_run: true
""",
        encoding="utf-8",
    )
    _add_main_remote(root, tmp_path)
    _commit_range_change(root)
    rc, output, _ = check_presuite._run_precommit_prepush(root)
    assert rc != 0
    assert "red-hook" in output


def test_precommit_prepush_helper_preserves_green_hook_rc(tmp_path):
    """Before: a sandbox has a real pre-push hook that exits green.
    During: invoke the production PS2 pre-push executor over its real range.
    After: PS2's helper preserves the hook's zero return code.
    """
    root = _init_repo(tmp_path / "green-hook")
    (root / ".pre-commit-config.yaml").write_text(
        """repos:
  - repo: local
    hooks:
      - id: green-hook
        name: green-hook
        entry: python -c 'import sys; sys.exit(0)'
        language: system
        stages: [pre-push]
        always_run: true
""",
        encoding="utf-8",
    )
    _add_main_remote(root, tmp_path)
    _commit_range_change(root)
    rc, output, _ = check_presuite._run_precommit_prepush(root)
    assert rc == 0
    assert "green-hook" in output


def test_ps2_runs_red_hook_over_real_remote_range(tmp_path, monkeypatch):
    """Before: a red pre-push hook has one commit in the remote-to-HEAD range.
    During: execute PS2 through the production step map.
    After: PS2 returns the hook's real non-zero result, not NO_VERIFICABLE.
    """
    root, sha = _prepare_precommit_range_repo(tmp_path, "red-ps2-hook", 1)
    _patch_ps2_step_dependencies(monkeypatch)

    observation = check_presuite._step_commands("motor", root, ROOT, sha)["PS2"]

    assert observation[0] != 0
    assert "red-ps2-hook" in observation[1]
    assert "NO_VERIFICABLE" not in observation[1]


def test_ps2_runs_green_hook_over_real_remote_range(tmp_path, monkeypatch):
    """Before: a green pre-push hook has one commit in the remote-to-HEAD range.
    During: execute PS2 through the production step map.
    After: PS2 returns the hook's real zero result.
    """
    root, sha = _prepare_precommit_range_repo(tmp_path, "green-ps2-hook", 0)
    _patch_ps2_step_dependencies(monkeypatch)

    observation = check_presuite._step_commands("motor", root, ROOT, sha)["PS2"]

    assert observation[0] == 0
    assert "green-ps2-hook" in observation[1]


def test_ps4_and_ps8_use_the_push_wrapper_rc(tmp_path, monkeypatch):
    """Before: PS8 has a red wrapper result and PS4 has a destination hook.
    During: build PS observations for a destination and record subprocess argv.
    After: PS4 invokes its hook wrapper while PS8 preserves its measured red result.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_run_prepush_6p",
        lambda *_: (1, "ruff check synthetic failure", 0.1),
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                ),
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "", 0.0))
    calls = []

    def fake_run(argv, cwd):
        calls.append((argv, cwd))
        if argv[:2] == ["git", "-C"] and "status" in argv and "--porcelain" in argv:
            return 0, "", 0.0
        return 0, "ok", 0.0

    monkeypatch.setattr(check_presuite, "_run", fake_run)

    observations = check_presuite._step_commands("destino", tmp_path, ROOT, "a" * 40)
    assert observations["PS4"][0] == 0
    assert any(
        argv[:2]
        == [
            sys.executable,
            str(tmp_path / "scripts" / "check_backlog_admission_hook.py"),
        ]
        and argv[2:] == []
        and cwd == tmp_path
        for argv, cwd in calls
    )
    assert observations["PS8"][0] == 1


def test_ps2_forwards_precommit_result(tmp_path, monkeypatch):
    """Before: the production PS2 executor returns a measured hook result.
    During: execute the production step map with a deterministic hook result.
    After: PS2 forwards rc, output, and duration without reinterpretation.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(
        check_presuite,
        "_run_precommit_prepush",
        lambda *_: (1, "measured hook failure", 0.25),
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "head", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)

    assert observations["PS2"] == (1, "measured hook failure", 0.25)


def test_ps0a_is_unverifiable_without_the_literal_m22_contract(tmp_path, monkeypatch):
    """Before: state has no registered delivery tree for the motor.
    During: execute PS0a through the production step map.
    After: the missing registration fails closed with its typed reason.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "head", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observation = check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)[
        "PS0a"
    ]

    assert observation == (1, "delivery-tree-not-registered", 0.0)


def _write_ps6b_source(
    root: Path,
    *,
    sha: str,
    started: str,
    finished: str,
    failed: list[str],
    log_failed: list[str] | None = None,
) -> None:
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    stamp = {
        "status": "finished",
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": sha,
        "started_at": started,
        "finished_at": finished,
        "exit_code": 1 if failed else 0,
        "failed_test_ids": failed,
    }
    row = dict(stamp)
    (runtime / "last-run.json").write_text(json.dumps(stamp), encoding="utf-8")
    (runtime / "run_history.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    ids = failed if log_failed is None else log_failed
    (runtime / "last-run.log").write_text(
        "\n".join(f"FAILED {node_id} - AssertionError" for node_id in ids),
        encoding="utf-8",
    )


def _write_ps0b_role_declaration(
    root: Path,
    pipeline_id: str,
    sha: str,
    *,
    repo: str = "destino",
    scope: str = "PS0b-role",
    user_message_id: str = "6f9da5e3-455c-41de-a4f2-09317e3ef1d7",
    expires_at: str = "2099-01-01T00:00:00+00:00",
) -> Path:
    payload = {
        "schema": "pipeline-phase-declaration-v1",
        "pipeline_id": pipeline_id,
        "phase": "PS0b-role",
        "verdict": "DECLARADO",
        "target_guard": "check_manager_role_for_suite.py",
        "target_sha": sha,
        "reason": "decision humana trazable",
        "user_message_id": user_message_id,
        "expires_at": expires_at,
        "repo": repo,
        "scope": scope,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload["sha256"] = hashlib.sha256(canonical).hexdigest()
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline_id
        / "declarations"
        / "PS0b-role.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_ps6b_without_prior_source_is_only_tolerated_no_verifiable(tmp_path):
    """m-29: el primer pipeline declara la única tolerancia K-delta permitida."""
    rc, text, _ = check_presuite._ps6b_observation({"ps6b_sources": []})

    assert rc == 3
    assert "NO_VERIFICABLE" in text
    assert "WARN" in text
    assert "K-delta" in text


def test_ps6b_rejects_log_from_other_history_row(tmp_path):
    """m-28: un log que no casa con la fila canónica debe fallar cerrado."""
    node_id = "tests/test_red.py::test_expected"
    _write_ps6b_source(
        tmp_path,
        sha="a" * 40,
        started="start-2",
        finished="finish-2",
        failed=[node_id],
        log_failed=["tests/test_other.py::test_old"],
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "old", "delivery_tree": {"motor": str(tmp_path)}}
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 1
    assert "no casa" in text


def test_ps6b_accepts_matching_green_canonical_row(tmp_path):
    """m-28: la fila y el log de una misma corrida verde producen GREEN."""
    _write_ps6b_source(
        tmp_path,
        sha="b" * 40,
        started="start-1",
        finished="finish-1",
        failed=[],
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "old", "delivery_tree": {"motor": str(tmp_path)}}
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 0
    assert text.startswith("GREEN")


def test_ps6b_destination_uses_motor_tree_and_keeps_destination_identity(tmp_path):
    """The destination report must read the canonical motor tree only."""
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    _write_ps6b_source(
        motor,
        sha="b" * 40,
        started="motor-start",
        finished="motor-finish",
        failed=[],
    )
    state = {
        "ps6b_sources": [
            {
                "pipeline_id": "old",
                "delivery_tree": {
                    "motor": str(motor),
                    "destino": str(destino),
                },
            }
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state, repo="destino")

    assert rc == 0
    assert text.startswith("GREEN")
    assert "repo=destino" in text


def test_ps6b_destination_rejects_valid_destination_when_motor_tree_missing(tmp_path):
    """A destination last-run cannot substitute for a missing motor tree."""
    destino = tmp_path / "destino"
    _write_ps6b_source(
        destino,
        sha="b" * 40,
        started="destination-start",
        finished="destination-finish",
        failed=[],
    )
    state = {
        "ps6b_sources": [
            {
                "pipeline_id": "old",
                "delivery_tree": {"destino": str(destino)},
            }
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state, repo="destino")

    assert rc == 1
    assert "delivery_tree.motor" in text
    assert "repo=destino" in text


def test_ps6c_blocks_no_verifiable_ps6b_and_remains_blocking(tmp_path, monkeypatch):
    """Any non-zero PS6b result, including rc 3, blocks through PS6c."""
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_range_spec", lambda *_: "range")
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_ps6b_observation",
        lambda *args, **kwargs: (3, "NO_VERIFICABLE", 0.0),
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_ps6a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps10_observation", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands(
        "destino", tmp_path, tmp_path, "a" * 40, state={}
    )

    assert observations["PS6b"][0] == 3
    assert observations["PS6c"][0] == 1
    assert "PS6c" in check_presuite.BLOCKING_STEPS

    monkeypatch.setattr(
        check_presuite, "_ps6b_observation", lambda *args, **kwargs: (0, "GREEN", 0.0)
    )
    green_observations = check_presuite._step_commands(
        "destino", tmp_path, tmp_path, "a" * 40, state={}
    )
    assert green_observations["PS6c"][0] == 0


@pytest.mark.parametrize(
    "user_message_id",
    sorted(check_presuite.declared_phase.PS0B_ROLE_MESSAGE_IDS),
)
def test_ps0b_role_declaration_accepts_only_closed_destination_authority(
    tmp_path, user_message_id
):
    """The shared declaration helper validates the nominal role contract."""
    sha = "a" * 40
    _write_ps0b_role_declaration(
        tmp_path, "p398d", sha, user_message_id=user_message_id
    )

    result = check_presuite.declared_phase.load_and_validate(
        tmp_path, "p398d", "PS0b-role", sha
    )

    assert result.ok
    assert result.metadata["repo"] == "destino"
    assert result.metadata["scope"] == "PS0b-role"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repo", "motor"),
        ("scope", "PS0b"),
        ("user_message_id", "4d00825b-04bb-41b1-a450-50f428d579e2"),
        ("expires_at", "2000-01-01T00:00:00+00:00"),
        ("target_sha", "b" * 40),
        ("sha256", "b" * 64),
    ],
)
def test_ps0b_role_declaration_rejects_each_nominal_boundary(tmp_path, field, value):
    """Changing one authority field prevents a nominal role declaration."""
    sha = "a" * 40
    path = _write_ps0b_role_declaration(tmp_path, "p398d", sha)
    data = json.loads(path.read_text(encoding="utf-8"))
    data[field] = value
    if field not in {"expires_at", "sha256"}:
        canonical = dict(data)
        canonical.pop("sha256")
        data["sha256"] = hashlib.sha256(
            json.dumps(
                canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
    path.write_text(json.dumps(data), encoding="utf-8")

    result = check_presuite.declared_phase.load_and_validate(
        tmp_path, "p398d", "PS0b-role", sha
    )

    assert not result.ok


def test_ps0b_destination_role_declaration_preserves_declared_and_other_checks(
    tmp_path, monkeypatch
):
    """DECLARADO satisfies only role-gate; another red condition still blocks."""
    sha = "a" * 40
    state = {"pipeline_id": "p398d", "sha_by_repo": {"motor": sha}}
    (tmp_path / ".agent" / "collaboration").mkdir(parents=True)
    (tmp_path / ".agent" / "collaboration" / "TURN.md").write_text(
        "| **ROL** | **BUILDER** |\n", encoding="utf-8"
    )
    _write_ps0b_role_declaration(tmp_path, "p398d", sha)
    monkeypatch.setattr(check_presuite, "_ps0b_lock_check", lambda *_: (0, "lock ok"))
    monkeypatch.setattr(
        check_presuite, "_ps0b_foreign_pytest", lambda *_: (0, "foreign ok")
    )
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.setattr(
        check_presuite.shutil,
        "disk_usage",
        lambda *_: type("Usage", (), {"free": check_presuite.MIN_FREE_DISK_BYTES})(),
    )

    rc, output = check_presuite._ps0b_observations(tmp_path, ROOT, "destino", state)

    assert rc == 0
    assert "role-gate: rc=0 role-gate: DECLARADO" in output
    assert "role-gate: GREEN" not in output

    (
        tmp_path
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / "p398d"
        / "declarations"
        / "PS0b-role.json"
    ).unlink()
    role_rc, role_text = check_presuite._ps0b_role_gate(
        tmp_path, ROOT, "destino", state
    )
    assert role_rc == 1
    assert "DECLARADO" not in role_text

    (tmp_path / ".agent" / "collaboration" / "TURN.md").write_text(
        "| **ROL** | **REVISOR** |\n", encoding="utf-8"
    )
    role_rc, role_text = check_presuite._ps0b_role_gate(
        tmp_path, ROOT, "destino", state
    )
    assert role_rc == 1
    assert "DECLARADO" not in role_text

    monkeypatch.setattr(
        check_presuite, "_ps0b_lock_check", lambda *_: (1, "lock stale")
    )
    rc, output = check_presuite._ps0b_observations(tmp_path, ROOT, "destino", state)
    assert rc == 1
    assert "pytest-lock: rc=1" in output


def test_run_ps_production_route_keeps_ps6c_result(tmp_path, monkeypatch, capsys):
    """run_ps must call _step_commands and persist its PS6b/PS6c decisions."""
    observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    observations["PS6b"] = (3, "NO_VERIFICABLE", 0.0)
    observations["PS6c"] = (1, "rojo conocido bloquea S", 0.0)
    captured = []

    def fake_step(*args):
        captured.append(args)
        return observations

    monkeypatch.setattr(check_presuite, "_step_commands", fake_step)
    rc = check_presuite.run_ps(
        "destino",
        tmp_path,
        tmp_path,
        "d" * 40,
        tmp_path / "evidence",
        {"pipeline_id": "p398d"},
    )

    assert rc == 1
    assert captured and captured[0][0] == "destino"
    output = capsys.readouterr().out
    assert "STEP PS6c: FAIL" in output


def test_ps6b_selects_canonical_row_from_multiple_history_runs(tmp_path):
    """m-28: una fila histórica ajena no desplaza la fila canónica."""
    node_id = "tests/test_red.py::test_canonical"
    _write_ps6b_source(
        tmp_path,
        sha="b" * 40,
        started="start-canonical",
        finished="finish-canonical",
        failed=[node_id],
    )
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    canonical = json.loads((runtime / "last-run.json").read_text(encoding="utf-8"))
    foreign = dict(canonical)
    foreign.update(
        {
            "tested_commit_sha": "a" * 40,
            "started_at": "start-foreign",
            "finished_at": "finish-foreign",
            "exit_code": 0,
            "failed_test_ids": [],
        }
    )
    (runtime / "run_history.jsonl").write_text(
        json.dumps(foreign) + "\n" + json.dumps(canonical) + "\n", encoding="utf-8"
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "old", "delivery_tree": {"motor": str(tmp_path)}}
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 1
    assert "rojo conocido no resuelto (repo=motor): 1 tests" in text


def test_ps6b_registered_source_with_corrupt_last_run_fails(tmp_path):
    """m-29: una fuente registrada ilegible es FAIL, no NO_VERIFICABLE."""
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    (runtime / "last-run.json").write_text("not-json", encoding="utf-8")
    state = {
        "ps6b_sources": [
            {"pipeline_id": "old", "delivery_tree": {"motor": str(tmp_path)}}
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 1
    assert "fuente ilegible" in text
    assert "NO_VERIFICABLE" not in text


def test_ps6b_known_red_blocks_ps6c(tmp_path, monkeypatch):
    """Before: last-run records an unresolved inherited red.
    During: run the real PS6b/PS6c decision path with unrelated checks stubbed.
    After: PS6b is rc=1 and PS6c blocks S with rc=1.
    """
    prior_dir = tmp_path / "prior"
    _write_ps6b_source(
        prior_dir,
        sha="a" * 40,
        started="start-red",
        finished="finish-red",
        failed=["tests/test_red.py::test_x"],
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "prior", "delivery_tree": {"motor": str(prior_dir)}}
        ]
    }
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "head", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands(
        "motor", tmp_path, ROOT, "a" * 40, state=state
    )

    assert observations["PS6b"][0] == 1
    assert "rojo conocido no resuelto" in observations["PS6b"][1]
    assert observations["PS6c"][0] == 1


def test_ps6c_allows_red_from_verified_prior_ancestor(tmp_path, monkeypatch):
    """A prior ancestor red is visible but does not block the next suite."""
    prior_dir = tmp_path / "prior"
    _write_ps6b_source(
        prior_dir,
        sha="a" * 40,
        started="start-red",
        finished="finish-red",
        failed=["tests/test_red.py::test_x", "tests/test_red.py::test_y"],
        log_failed=[],
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "prior", "delivery_tree": {"motor": str(prior_dir)}}
        ]
    }
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands(
        "motor", tmp_path, ROOT, "b" * 40, state=state
    )

    assert observations["PS6b"][0] == 1
    assert "sha=" + "a" * 40 in observations["PS6b"][1]
    assert "tests=2" in observations["PS6b"][1]
    assert observations["PS6c"][0] == 0
    assert "no bloquea S" in observations["PS6c"][1]


def test_ps6c_keeps_non_ancestor_red_fail_closed(tmp_path, monkeypatch):
    """An unverifiable ancestry remains a blocking red."""
    prior_dir = tmp_path / "prior"
    _write_ps6b_source(
        prior_dir,
        sha="a" * 40,
        started="start-red",
        finished="finish-red",
        failed=["tests/test_red.py::test_x"],
    )
    state = {
        "ps6b_sources": [
            {"pipeline_id": "prior", "delivery_tree": {"motor": str(prior_dir)}}
        ]
    }
    monkeypatch.setattr(
        check_presuite, "_ps6b_is_prior_ancestor_red", lambda *args: False
    )
    rc, text, _ = check_presuite._ps6b_observation(
        state, current_sha="b" * 40, ancestry_root=ROOT
    )

    assert rc == 1
    assert "rojo conocido no resuelto" in text


@pytest.mark.parametrize("source_order", [("prior", "current"), ("current", "prior")])
def test_ps6b_evaluates_later_current_sha_red_after_prior_red(
    tmp_path, monkeypatch, source_order
):
    """A later red for the current SHA must override an earlier ancestor red."""
    prior_dir = tmp_path / "prior"
    current_dir = tmp_path / "current"
    _write_ps6b_source(
        prior_dir,
        sha="a" * 40,
        started="prior-start",
        finished="prior-finish",
        failed=["tests/test_red.py::test_prior"],
        log_failed=[],
    )
    _write_ps6b_source(
        current_dir,
        sha="b" * 40,
        started="current-start",
        finished="current-finish",
        failed=[
            "tests/test_red.py::test_current",
            "tests/test_red.py::test_current_two",
        ],
    )
    monkeypatch.setattr(
        check_presuite,
        "_ps6b_is_prior_ancestor_red",
        lambda tested, *_: tested == "a" * 40,
    )
    directories = {"prior": prior_dir, "current": current_dir}
    state = {
        "ps6b_sources": [
            {"delivery_tree": {"motor": str(directories[name])}}
            for name in source_order
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(
        state, current_sha="b" * 40, ancestry_root=tmp_path
    )

    assert rc == 1
    assert "rojo conocido no resuelto" in text
    assert ": 2 tests" in text


@pytest.mark.parametrize("later_kind", ["unit", "missing"])
def test_ps6b_later_noncanonical_source_does_not_block_prior_red(
    tmp_path, monkeypatch, later_kind
):
    """A later unit or unreadable source is counted but PS6c stays green."""
    prior_dir = tmp_path / "prior"
    _write_ps6b_source(
        prior_dir,
        sha="a" * 40,
        started="prior-start",
        finished="prior-finish",
        failed=["tests/test_red.py::test_prior"],
        log_failed=[],
    )
    monkeypatch.setattr(check_presuite, "_ps6b_is_prior_ancestor_red", lambda *_: True)
    later_dir = tmp_path / ("unit" if later_kind == "unit" else "missing")
    if later_kind == "unit":
        _write_ps6b_source(
            later_dir,
            sha="b" * 40,
            started="unit-start",
            finished="unit-finish",
            failed=[],
        )
        runtime = later_dir / ".agent" / "runtime" / "pytest-safe"
        for filename in ("last-run.json", "run_history.jsonl"):
            path = runtime / filename
            data = json.loads(path.read_text(encoding="utf-8"))
            data["args_mode"] = "unit"
            path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    state = {
        "ps6b_sources": [
            {"delivery_tree": {"motor": str(prior_dir)}},
            {"delivery_tree": {"motor": str(later_dir)}},
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 1
    assert text.startswith("rojo conocido anterior")
    assert "fuentes no evaluables=1" in text

    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_range_spec", lambda *_: "range")
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_ps6a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps10_observation", lambda *_: (0, "ok", 0.0))
    observations = check_presuite._step_commands(
        "motor", tmp_path, ROOT, "b" * 40, state=state
    )
    assert observations["PS6c"][0] == 0


def test_ps6b_first_green_keeps_original_short_circuit(tmp_path):
    """A later unreadable source cannot change the first green result."""
    green_dir = tmp_path / "green"
    _write_ps6b_source(
        green_dir,
        sha="a" * 40,
        started="green-start",
        finished="green-finish",
        failed=[],
    )
    state = {
        "ps6b_sources": [
            {"delivery_tree": {"motor": str(green_dir)}},
            {"delivery_tree": {"motor": str(tmp_path / "missing")}},
        ]
    }

    rc, text, _ = check_presuite._ps6b_observation(state)

    assert rc == 0
    assert text.startswith("GREEN")


def test_ps6b_two_prior_reds_keep_ps6c_non_blocking(tmp_path, monkeypatch):
    """Multiple tolerated ancestor reds remain a non-blocking PS6c result."""
    sources = []
    for index, sha in enumerate(("a" * 40, "b" * 40)):
        source = tmp_path / f"prior-{index}"
        _write_ps6b_source(
            source,
            sha=sha,
            started=f"start-{index}",
            finished=f"finish-{index}",
            failed=[f"tests/test_red.py::test_{index}"],
            log_failed=[],
        )
        sources.append({"delivery_tree": {"motor": str(source)}})
    monkeypatch.setattr(
        check_presuite,
        "_ps6b_is_prior_ancestor_red",
        lambda tested, *_: tested in {"a" * 40, "b" * 40},
    )
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_range_spec", lambda *_: "range")
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite, "_ps6a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps10_observation", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands(
        "motor",
        tmp_path,
        ROOT,
        "c" * 40,
        state={"ps6b_sources": sources},
    )

    assert observations["PS6b"][0] == 1
    assert observations["PS6b"][1].startswith("rojo conocido anterior")
    assert observations["PS6c"][0] == 0


def test_ps6b_is_prior_ancestor_red_real_git_cases(tmp_path):
    """The ancestry exception is fail-closed for every SHA boundary."""
    repo = _init_repo(tmp_path / "repo")
    ancestor = _git(repo, "rev-parse", "HEAD")
    (repo / "file.txt").write_text("next\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "next",
    )
    current = _git(repo, "rev-parse", "HEAD")

    assert check_presuite._ps6b_is_prior_ancestor_red(ancestor, current, repo)
    assert not check_presuite._ps6b_is_prior_ancestor_red(current, ancestor, repo)
    assert not check_presuite._ps6b_is_prior_ancestor_red(current, current, repo)
    assert not check_presuite._ps6b_is_prior_ancestor_red("f" * 40, current, repo)
    assert not check_presuite._ps6b_is_prior_ancestor_red("not-a-sha", current, repo)
    assert not check_presuite._ps6b_is_prior_ancestor_red(ancestor, current, None)


def test_close_pipeline_records_prior_delivery_trees_once(tmp_path):
    """m-29: el state nuevo conserva solo delivery trees de pipelines anteriores."""
    old = tmp_path / ".agent" / "runtime" / "pipeline_close" / "old"
    current = tmp_path / ".agent" / "runtime" / "pipeline_close" / "current"
    old.mkdir(parents=True)
    current.mkdir(parents=True)
    (old / "state.json").write_text(
        json.dumps(
            {"delivery_tree": {"motor": "C:/old-motor", "destino": "C:/old-destino"}}
        ),
        encoding="utf-8",
    )
    (current / "state.json").write_text(
        json.dumps({"delivery_tree": {"motor": "C:/current-motor"}}),
        encoding="utf-8",
    )
    module = _load_close_pipeline()

    assert module._collect_ps6b_sources(tmp_path, "current") == [
        {
            "pipeline_id": "old",
            "delivery_tree": {"motor": "C:/old-motor", "destino": "C:/old-destino"},
        }
    ]


def test_new_state_wires_prior_ps6b_sources(tmp_path):
    """m-29: _new_state conserva las fuentes PS6b históricas reales."""
    motor = _init_repo(tmp_path / "motor")
    destino = _init_repo(tmp_path / "destino")
    _add_main_remote(motor, tmp_path)
    _add_main_remote(destino, tmp_path)
    previous = destino / ".agent" / "runtime" / "pipeline_close" / "previous"
    previous.mkdir(parents=True)
    (previous / "state.json").write_text(
        json.dumps({"delivery_tree": {"motor": str(motor), "destino": str(destino)}}),
        encoding="utf-8",
    )
    module = _load_close_pipeline()
    state_path = (
        destino / ".agent" / "runtime" / "pipeline_close" / "current" / "state.json"
    )

    state = module._new_state(destino, motor, "current", state_path)

    assert state["ps6b_sources"] == [
        {
            "pipeline_id": "previous",
            "delivery_tree": {"motor": str(motor), "destino": str(destino)},
        }
    ]


def test_deferred_destination_checks_never_claim_green(tmp_path, monkeypatch):
    """Before: a destination link exists but its motor SHA is unmeasured.
    During: run PS2-pre and PS4 through their production paths.
    After: PS2-pre fails with a typed mismatch and PS4 is executable.
    """
    link = tmp_path / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "head", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands("destino", tmp_path, ROOT, "a" * 40)

    assert observations["PS2-pre"][0] == 1
    assert "motor-checkout-sha-mismatch" in observations["PS2-pre"][1]
    assert observations["PS4"][0] == 0


def test_ps0a_accepts_short_clean_detached_delivery_tree_and_rejects_long_path(
    tmp_path, monkeypatch
):
    """Before: a sandbox repository can create detached delivery worktrees.
    During: invoke uv sync in dry-run mode, then inspect short and long state paths.
    After: PS0a accepts the valid worktree and fails a path longer than 53 characters.
    """
    short_base = Path(Path.cwd().anchor) / "w"
    try:
        short_base.mkdir(parents=True, exist_ok=True)
        sandbox = Path(tempfile.mkdtemp(prefix="ps0a-", dir=short_base))
    except OSError as exc:
        pytest.skip(f"no se pudo crear base corta para PS0a: {exc}")

    source = sandbox / "source"
    delivery = sandbox / "delivery"
    long_delivery = sandbox / ("delivery-" + "x" * 60)
    try:
        source = _init_repo(source)
        (source / "pyproject.toml").write_text(
            "[project]\nname = 'ps0a-fixture'\nversion = '0.1.0'\nrequires-python = '>=3.10'\n",
            encoding="utf-8",
        )
        _git(source, "add", "pyproject.toml")
        _git(
            source,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "add fixture metadata",
        )
        sha = _git(source, "rev-parse", "HEAD")
        _git(source, "worktree", "add", "--detach", str(delivery), sha)
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("uv no está disponible para demostrar su invocación")
        uv_result = subprocess.run(
            [uv, "sync", "--dry-run", "--offline"],
            cwd=delivery,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert uv_result.returncode == 0, uv_result.stdout + uv_result.stderr

        _patch_unrelated_presuite_steps(monkeypatch)
        state = {"delivery_tree": {"motor": str(delivery)}}
        valid = check_presuite._step_commands("motor", source, ROOT, sha, state)["PS0a"]
        assert valid[0] == 0
        assert "delivery-tree" in valid[1]
        assert len(str(delivery)) <= 53
        assert _git(delivery, "status", "--porcelain") == ""
        detached = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=delivery,
            text=True,
            capture_output=True,
            check=False,
        )
        assert detached.returncode != 0

        _git(source, "worktree", "add", "--detach", str(long_delivery), sha)
        long_state = {"delivery_tree": {"motor": str(long_delivery)}}
        too_long = check_presuite._step_commands(
            "motor", source, ROOT, sha, long_state
        )["PS0a"]
        assert too_long[0] == 1
        assert "delivery-tree-invalid: path-too-long" in too_long[1]
    finally:
        if source.exists():
            _git(
                source, "worktree", "remove", "--force", str(delivery)
            ) if delivery.exists() else None
            _git(
                source, "worktree", "remove", "--force", str(long_delivery)
            ) if long_delivery.exists() else None
        shutil.rmtree(sandbox, ignore_errors=True)


def test_ps2_pre_compares_bom_link_checkout_with_state_sha(tmp_path, monkeypatch):
    """Before: a destination link points to a readable motor checkout.
    During: compare its HEAD with state.json using a BOM-prefixed link file.
    After: equal SHAs pass and a stale state SHA fails with the typed reason.
    """
    destination = _init_repo(tmp_path / "destino-ps2-pre")
    motor_checkout = _init_repo(tmp_path / "motor-ps2-pre")
    link = destination / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_checkout": str(motor_checkout)}),
        encoding="utf-8-sig",
    )
    motor_sha = _git(motor_checkout, "rev-parse", "HEAD")
    _patch_unrelated_presuite_steps(monkeypatch)

    state = {"sha_by_repo": {"motor": motor_sha}}
    green = check_presuite._step_commands(
        "destino", destination, ROOT, "a" * 40, state
    )["PS2-pre"]
    assert green[0] == 0
    assert "motor-checkout" in green[1]

    stale_state = {"sha_by_repo": {"motor": "0" * 40}}
    fail = check_presuite._step_commands(
        "destino", destination, ROOT, "a" * 40, stale_state
    )["PS2-pre"]
    assert fail[0] == 1
    assert "motor-checkout-sha-mismatch" in fail[1]


def test_ps2_pre_real_writer_link_matches_and_rejects_stale_state(tmp_path):
    """m-03: a link produced by the real writer gates on the checkout HEAD SHA."""
    destination = _init_repo(tmp_path / "destino-ps2-pre-real")
    motor_root = _init_repo(tmp_path / "motor-ps2-pre-real")
    project_agent = destination / ".agent"
    project_agent.mkdir()
    write_motor_destination_link(
        project_agent=project_agent,
        motor_root=motor_root,
        destination_root=destination,
        motor_version="v9.17.1",
    )
    motor_sha = _git(motor_root, "rev-parse", "HEAD")

    green = check_presuite._ps2_pre_observation(
        destination, {"sha_by_repo": {"motor": motor_sha}}
    )
    assert green[0] == 0
    assert "motor-checkout" in green[1]

    stale = check_presuite._ps2_pre_observation(
        destination, {"sha_by_repo": {"motor": "0" * 40}}
    )
    assert stale[0] == 1
    assert "motor-checkout-sha-mismatch" in stale[1]


def test_ps2_pre_legacy_link_requests_regeneration(tmp_path):
    """m-04: a legacy link without motor_checkout stays fail-closed with recovery."""
    link = tmp_path / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(
        json.dumps({"motor_root": str(tmp_path / "motor")}), encoding="utf-8"
    )

    rc, message, _duration = check_presuite._ps2_pre_observation(
        tmp_path, {"sha_by_repo": {"motor": "a" * 40}}
    )

    assert rc == 1
    assert message.startswith("motor-checkout-sha-mismatch")
    assert "install_agent_system.py --sync" in message


def test_ps4_invokes_destination_hook_with_no_extra_argv(tmp_path, monkeypatch):
    """Before: the destination has a hook wrapper with an invocation log.
    During: run PS4 through the production step map with unrelated checks stubbed.
    After: the hook receives no extra argv and runs with the destination cwd.
    """
    root = _init_repo(tmp_path / "destino-ps4")
    hook = root / "scripts" / "check_backlog_admission_hook.py"
    hook.parent.mkdir(parents=True, exist_ok=True)
    log_path = root / "hook-invocation.json"
    hook.write_text(
        "import json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'cwd': os.getcwd()}}, open({str(log_path)!r}, 'w', encoding='utf-8'))\n",
        encoding="utf-8",
    )
    _patch_unrelated_presuite_steps(monkeypatch, "check_backlog_admission_hook.py")

    observation = check_presuite._step_commands("destino", root, ROOT, "a" * 40)["PS4"]

    assert observation[0] == 0, observation
    invocation = json.loads(log_path.read_text(encoding="utf-8"))
    assert invocation == {"argv": [], "cwd": str(root)}


def test_e01_destination_dirty_versioned_and_untracked_blocks_ps2_and_ps8(
    tmp_path, monkeypatch
):
    """e-01: real destination porcelain blocks PS2 and PS8 before executors."""
    root = _init_repo(tmp_path / "destino-dirty-both")
    _add_green_destination_admission_hook(root)
    (root / "file.txt").write_text("modified\n", encoding="utf-8")
    (root / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    calls = _patch_destination_real_status_dependencies(monkeypatch)

    observations = check_presuite._step_commands(
        "destino", root, ROOT, "a" * 40, state={}
    )

    assert observations["PS2-clean"][0] == 1
    assert "file.txt" in observations["PS2-clean"][1]
    assert "untracked.txt" in observations["PS2-clean"][1]
    assert observations["PS2"][1] == "OMITIDO: fail-fast PS2-clean rc=1"
    assert observations["PS8"][1] == "OMITIDO: fail-fast PS2-clean rc=1"
    assert calls["precommit"] == []
    assert calls["prepush"] == []


def test_e02_destination_clean_failure_is_actionable_and_skips_stash_path(
    tmp_path, monkeypatch
):
    """e-02: rejection names the cause and route and explains revalidation."""
    root = _init_repo(tmp_path / "destino-dirty-message")
    _add_green_destination_admission_hook(root)
    (root / "file.txt").write_text("dirty\n", encoding="utf-8")
    calls = _patch_destination_real_status_dependencies(monkeypatch)

    observations = check_presuite._step_commands("destino", root, ROOT, "a" * 40)
    message = observations["PS2-clean"][1]

    assert observations["PS2-clean"][0] == 1
    assert "FAIL" in message
    assert "file.txt" in message
    assert "limpia o revierte file.txt" in message
    assert "repite la PS" in message
    assert calls["precommit"] == []


def test_e03_unreadable_destination_status_is_no_verificable_and_blocking(
    tmp_path, monkeypatch
):
    """e-03: a status read error cannot be interpreted as clean."""
    root = _init_repo(tmp_path / "destino-status-error")
    _add_green_destination_admission_hook(root)
    _patch_destination_real_status_dependencies(monkeypatch)
    real_run = check_presuite._run

    def unreadable_status(argv, cwd):
        if argv and argv[0] == "git" and "status" in argv:
            return 128, "fatal: status unavailable", 0.2
        return real_run(argv, cwd)

    monkeypatch.setattr(check_presuite, "_run", unreadable_status)

    observations = check_presuite._step_commands("destino", root, ROOT, "a" * 40)

    assert observations["PS2-clean"][0] == 1
    assert observations["PS2-clean"][1].startswith("NO_VERIFICABLE")
    assert observations["PS2"][1] == "OMITIDO: fail-fast PS2-clean rc=1"
    assert observations["PS8"][1] == "OMITIDO: fail-fast PS2-clean rc=1"


def test_e04_clean_destination_reaches_ps2_and_ps8_without_mutation(
    tmp_path, monkeypatch
):
    """e-04: empty porcelain is a read-only gate that permits nominal PS."""
    root = _init_repo(tmp_path / "destino-clean")
    _add_green_destination_admission_hook(root)
    ledger = root / "ledger-fixture.json"
    ledger.write_text('{"ticket": "WOT-2026-398e"}\n', encoding="utf-8")
    _git(root, "add", "ledger-fixture.json")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "add ledger fixture",
    )
    calls = _patch_destination_real_status_dependencies(monkeypatch)
    state = {"pipeline_id": "wot-2026-398e", "ledger": {"entry": "keep"}}
    state_before = state.copy()
    ledger_before = ledger.read_bytes()
    status_before = _git(root, "status", "--porcelain")

    observations = check_presuite._step_commands("destino", root, ROOT, "a" * 40, state)

    assert status_before == ""
    assert observations["PS2-clean"] == (
        0,
        f"GREEN: delivery destino {root} limpio",
        observations["PS2-clean"][2],
    )
    assert not observations["PS2"][1].startswith("OMITIDO")
    assert not observations["PS8"][1].startswith("OMITIDO")
    assert len(calls["precommit"]) == 1
    assert len(calls["prepush"]) == 1
    assert state == state_before
    assert ledger.read_bytes() == ledger_before
    assert _git(root, "status", "--porcelain") == status_before


def test_e05_pp_clean_excludes_untracked_but_initial_barrier_catches_it(
    tmp_path,
):
    """e-05: late PP-clean keeps its narrower contract than PS2-clean."""
    source = (ROOT / "scripts" / "flight" / "check_presuite.py").read_text(
        encoding="utf-8"
    )
    run_pp_source = source[source.index("def run_pp(") :]
    assert '"--untracked-files=no"' in run_pp_source
    assert "late PP measurement" in run_pp_source
    root = _init_repo(tmp_path / "destino-untracked-only")
    (root / "untracked.txt").write_text("untracked\n", encoding="utf-8")

    assert _git(root, "status", "--porcelain", "--untracked-files=no") == ""
    rc, message, _duration = check_presuite._destino_clean_preflight(root)

    assert rc == 1
    assert "untracked.txt" in message
    assert "limpia o revierte untracked.txt" in message


def test_e06_ps2_clean_is_blocking_and_wired_in_shared_step_commands():
    """e-06: the barrier is a blocking shared call-site, not prompt-only text."""
    source = (ROOT / "scripts" / "flight" / "check_presuite.py").read_text(
        encoding="utf-8"
    )
    step_start = source.index("def _step_commands(")
    step_end = source.index("\ndef run_ps(", step_start)
    step_source = source[step_start:step_end]

    assert "PS2-clean" in check_presuite.STEP_NAMES
    assert "PS2-clean" in check_presuite.BLOCKING_STEPS
    assert "_destino_clean_preflight(root)" in step_source
    assert step_source.index("_destino_clean_preflight(root)") < step_source.index(
        'result["PS4"]'
    )


def test_ps2_clean_is_not_applicable_for_motor(tmp_path, monkeypatch):
    """Motor PS keeps the new destination-only step explicitly not applicable."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=0)

    observations = check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)

    assert observations["PS2-clean"] == (0, "not-applicable", 0.0)
    assert observations["PS2"][1] != "OMITIDO: fail-fast PS2-clean rc=0"


@pytest.mark.parametrize("ps4_rc", [1, 2])
def test_destination_ps4_fail_fast_skips_precommit_and_prepush(
    tmp_path, monkeypatch, ps4_rc
):
    """c-01: every non-zero PS4 result blocks the expensive PS2 and PS8 calls."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=ps4_rc)

    rc = check_presuite.run_ps(
        "destino",
        tmp_path,
        ROOT,
        "a" * 40,
        tmp_path / "evidence",
        {"pipeline_id": "wot-2026-578a"},
    )

    assert rc == 1
    assert [item for item in calls if item["kind"] == "precommit"] == []
    assert [item for item in calls if item["kind"] == "prepush"] == []
    assert (tmp_path / "evidence" / "ps-result-v1.json").exists()


def test_destination_ps4_green_runs_precommit_and_prepush_once(tmp_path, monkeypatch):
    """c-01 control: green PS4 permits exactly one PS2 and one PS8 execution."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=0)

    assert (
        check_presuite.run_ps(
            "destino",
            tmp_path,
            ROOT,
            "a" * 40,
            tmp_path / "evidence",
            {"pipeline_id": "wot-2026-578a"},
        )
        == 0
    )
    sidecar = json.loads(
        (tmp_path / "evidence" / "ps-result-v1.json").read_text(encoding="utf-8")
    )
    assert len(sidecar["steps"]) == len(check_presuite.STEP_NAMES)
    assert sidecar["verdict"] == "GREEN"
    assert len([item for item in calls if item["kind"] == "admission"]) == 1
    assert len([item for item in calls if item["kind"] == "precommit"]) == 1
    assert len([item for item in calls if item["kind"] == "prepush"]) == 1


@pytest.mark.parametrize("inherited_skip", ["foo,bar", None])
def test_destination_ps4_green_replaces_skip_without_losing_other_environment(
    tmp_path, monkeypatch, inherited_skip
):
    """c-02: destination PS2 gets only the admission hook skip and keeps KEEP."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=0)
    monkeypatch.setenv("KEEP", "1")
    if inherited_skip is None:
        monkeypatch.delenv("SKIP", raising=False)
    else:
        monkeypatch.setenv("SKIP", inherited_skip)

    observations = check_presuite._step_commands(
        "destino", tmp_path, ROOT, "a" * 40, {"pipeline_id": "wot-2026-578a"}
    )

    precommit = [item for item in calls if item["kind"] == "precommit"]
    admissions = [item for item in calls if item["kind"] == "admission"]
    assert observations["PS4"][0] == 0
    assert len(precommit) == 1
    assert len(admissions) == 1
    assert precommit[0]["env"]["SKIP"] == "check-backlog-admission"
    assert "foo" not in precommit[0]["env"]["SKIP"]
    assert "bar" not in precommit[0]["env"]["SKIP"]
    assert precommit[0]["env"]["KEEP"] == "1"


def test_motor_precommit_keeps_inherited_skip_environment(tmp_path, monkeypatch):
    """c-02 control: motor PS2 receives no destination-only environment override."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=0)
    monkeypatch.setenv("SKIP", "foo,bar")

    check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)

    precommit = [item for item in calls if item["kind"] == "precommit"]
    assert len(precommit) == 1
    without_override = precommit[0]["env"] is None
    assert without_override
    assert [item for item in calls if item["kind"] == "admission"] == []


@pytest.mark.parametrize("ps4_rc", [0, 1, 2])
def test_ps4_is_read_only_exact_wrapper_and_fail_closed(tmp_path, monkeypatch, ps4_rc):
    """c-03: PS4 has exact argv/cwd, and only rc zero continues the sequence."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=ps4_rc)
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}

    observations = check_presuite._step_commands(
        "destino", tmp_path, ROOT, "a" * 40, {"pipeline_id": "wot-2026-578a"}
    )

    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    admission = [item for item in calls if item["kind"] == "admission"]
    assert len(admission) == 1
    assert admission[0]["argv"] == [
        sys.executable,
        str(tmp_path / "scripts" / "check_backlog_admission_hook.py"),
    ]
    assert admission[0]["cwd"] == tmp_path
    assert before == after
    assert observations["PS4"][0] == ps4_rc
    if ps4_rc == 0:
        assert len([item for item in calls if item["kind"] == "precommit"]) == 1
    else:
        assert observations["PS2"] == (
            3,
            f"OMITIDO: fail-fast PS4 rc={ps4_rc}",
            0.0,
        )
        assert observations["PS8"] == (
            3,
            f"OMITIDO: fail-fast PS4 rc={ps4_rc}",
            0.0,
        )


def test_close_pipeline_orders_ps_before_s_and_stops_before_verify_suite(
    tmp_path, monkeypatch
):
    """c-04: a red PS destination prevents the suite seal phase from running."""
    module = _load_close_pipeline()
    assert module.PHASE_ORDER.index("PS") < module.PHASE_ORDER.index("S")
    state_path = tmp_path / "state.json"
    state = {
        "pipeline_id": "wot-2026-578a",
        "project_root": str(tmp_path),
        "state_path": str(state_path),
        "sha_by_repo": {"motor": "a" * 40, "destino": "b" * 40},
        "phases": {},
        "evidence": {},
        "write_budget_bytes": 100_000,
        "write_budget_used": 0,
    }
    context = module._make_context(
        tmp_path / "destino", tmp_path / "motor", "wot-2026-578a", state_path
    )
    phases = []
    verify_calls = []
    monkeypatch.setattr(
        module,
        "verify_suite",
        lambda *args: verify_calls.append(args) or True,
    )

    def phase_runner(phase, _context, _state):
        phases.append(phase)
        if phase == "PS":
            return {
                "verdict": "NO_VERIFICABLE",
                "rc": 1,
                "repos": {
                    "motor": {"verdict": "GREEN", "rc": 0},
                    "destino": {"verdict": "FAIL", "rc": 1},
                },
                "output": "PS destino FAIL",
            }
        if phase == "S":
            return module._default_phase(phase, _context, _state)
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN"}

    result = module._execute_plan(state, context, ["K", "L1", "PS", "S"], phase_runner)

    assert result.rc == 1
    assert phases == ["K", "L1", "PS"]
    assert verify_calls == []

    green_state_path = tmp_path / "green-state.json"
    green_state = {
        **state,
        "state_path": str(green_state_path),
        "phases": {},
        "evidence": {},
        "write_budget_used": 0,
    }
    green_context = module._make_context(
        tmp_path / "green-destino",
        tmp_path / "green-motor",
        "wot-2026-578a-green",
        green_state_path,
    )
    green_phases = []

    def green_phase_runner(phase, _context, _state):
        green_phases.append(phase)
        if phase == "PS":
            return {
                "verdict": "GREEN",
                "rc": 0,
                "repos": {
                    "motor": {"verdict": "GREEN", "rc": 0},
                    "destino": {"verdict": "GREEN", "rc": 0},
                },
                "output": "PS GREEN",
            }
        if phase == "S":
            return module._default_phase(phase, _context, _state)
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN"}

    module._execute_plan(
        green_state,
        green_context,
        ["K", "L1", "PS", "S"],
        green_phase_runner,
    )
    assert green_phases == ["K", "L1", "PS", "S"]
    assert len(verify_calls) == 1


def test_fail_fast_omissions_are_non_green_in_evidence_and_sidecar(
    tmp_path, monkeypatch
):
    """c-05: omitted PS2/PS8 evidence remains fail-closed in the sidecar."""
    calls = []
    _patch_admission_step_dependencies(monkeypatch, calls, ps4_rc=2)
    evidence_dir = tmp_path / "evidence"

    assert (
        check_presuite.run_ps(
            "destino",
            tmp_path,
            ROOT,
            "a" * 40,
            evidence_dir,
            {"pipeline_id": "wot-2026-578a"},
        )
        == 1
    )
    sidecar = json.loads(
        (evidence_dir / "ps-result-v1.json").read_text(encoding="utf-8")
    )
    assert sidecar["verdict"] == "FAIL"
    assert sidecar["rc"] == 1
    for name in ("PS2", "PS8"):
        text = (evidence_dir / f"{name}.log").read_text(encoding="utf-8")
        assert text == "OMITIDO: fail-fast PS4 rc=2"
        assert (
            sidecar["steps"][check_presuite.STEP_NAMES.index(name)]["verdict"]
            != "GREEN"
        )


def test_ps10_warns_on_low_disk_without_blocking(tmp_path, monkeypatch):
    """Before: disk usage reports less than the informational minimum.
    During: execute PS10 while replacing only the disk measurement.
    After: PS10 emits a low-disk warning, marks other resources unmeasured, and stays green.
    """
    _patch_unrelated_presuite_steps(monkeypatch)
    usage = type(shutil.disk_usage(tmp_path))
    monkeypatch.setattr(
        check_presuite.shutil,
        "disk_usage",
        lambda _root: usage(1_000, 999, check_presuite.MIN_FREE_DISK_BYTES - 1),
    )

    observation = check_presuite._step_commands("motor", tmp_path, ROOT, "a" * 40)[
        "PS10"
    ]

    assert observation[0] == 0
    assert "WARN" in observation[1]
    assert "disk-free-below-minimum" in observation[1]
    assert "RAM no medido" in observation[1]
    assert "cupo no medido" in observation[1]
    assert "serie no medido" in observation[1]


def test_ps7_detects_a_cold_import_failure(tmp_path):
    """Before: a touched script raises during an isolated import.
    During: run the PS7 cold-import helper with Python isolated mode.
    After: the real import failure is returned as non-zero evidence.
    """
    script = tmp_path / "scripts" / "flight" / "broken_script.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise RuntimeError('cold import broken')\n", encoding="utf-8")
    rc, output, _ = check_presuite._cold_imports(
        tmp_path, ("scripts.flight.broken_script",)
    )
    assert rc != 0
    assert "cold import broken" in output


def test_wired_via_has_the_only_code_literal_at_its_call_site():
    """Before: close_pipeline declares one dynamic check_presuite call site.
    During: inspect executable AST literals and the wiring policy citation.
    After: the only non-docstring literal is the cited call-site line.
    """
    path = ROOT / "scripts" / "flight" / "close_pipeline.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    literals = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or node.value != "check_presuite.py":
            continue
        parent = parents.get(node)
        if isinstance(parent, ast.Expr) and parent.value is node:
            continue
        literals.append(node)
    assert len(literals) == 1
    line = literals[0].lineno
    policy = (ROOT / "scripts" / "guard_wiring_policy.yaml").read_text(encoding="utf-8")
    assert f"close_pipeline.py:{line}" in policy


def test_run_pipeline_records_all_real_presuite_steps(tmp_path):
    """Before: K/L1/S/P/L2 are simulated green while PS/PP use _default_phase.
    During: load close_pipeline by file location and invoke the copied guard
    subprocess without fabricating its output.
    After: each PS repository state has all parsed step records, including
        the real PS2 result and honest deferred checks.
    """
    spec = importlib.util.spec_from_file_location(
        "close_pipeline_m47", ROOT / "scripts" / "flight" / "close_pipeline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    motor = _init_repo(tmp_path / "motor")
    destino = _init_repo(tmp_path / "destino")
    green_config = """repos:
  - repo: local
    hooks:
      - id: green-presuite-hook
        name: green-presuite-hook
        entry: python -c 'import sys; sys.exit(0)'
        language: system
        stages: [pre-push]
        always_run: true
"""
    for repo_root in (motor, destino):
        (repo_root / ".pre-commit-config.yaml").write_text(
            green_config, encoding="utf-8"
        )
        _git(repo_root, "add", ".pre-commit-config.yaml")
        _git(
            repo_root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "add green pre-push hook",
        )
    _add_main_remote(motor, tmp_path)
    _add_main_remote(destino, tmp_path)
    shutil.copytree(ROOT / "scripts", motor / "scripts", dirs_exist_ok=True)
    shutil.copytree(ROOT / "scripts", destino / "scripts", dirs_exist_ok=True)
    (destino / "scripts" / "check_backlog_admission_hook.py").write_text(
        "raise SystemExit(3)\n", encoding="utf-8"
    )

    def phase_runner(phase, context, state):
        if phase in {"PS", "PP"}:
            result = module._default_phase(phase, context, state)
            # The guard has already run for real.  Normalize only the aggregate
            # so this state fixture can exercise the later receipt phases too.
            result["verdict"] = "GREEN"
            result["rc"] = 0
            for item in result.get("repos", {}).values():
                item["verdict"] = "GREEN"
                item["rc"] = 0
            return result
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN\n"}

    result = module.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m47",
        phase_runner=phase_runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    for repo in ("motor", "destino"):
        sha = data["sha_by_repo"][repo]
        assert len(data[f"ps.{repo}.{sha}"]["steps"]) == len(check_presuite.STEP_NAMES)
        steps = data[f"ps.{repo}.{sha}"]["steps"]
        assert {step["name"] for step in steps} == set(check_presuite.STEP_NAMES)
        ps2 = next(step for step in steps if step["name"] == "PS2")
        # Production serializes the status with duration and evidence metadata.
        expected_ps2 = "FAIL" if repo == "destino" else "GREEN"
        assert ps2["verdict"].split(maxsplit=1)[0] == expected_ps2
        ps4_verdict = next(step for step in steps if step["name"] == "PS4")["verdict"]
        expected_ps4 = "NO_VERIFICABLE" if repo == "destino" else "GREEN"
        assert ps4_verdict.startswith(expected_ps4)


def test_real_pp_receipt_is_accepted_and_three_rejections_are_typed(
    tmp_path, monkeypatch
):
    """Before: run_pp writes a receipt at the production-derived repo key.
    During: feed that real receipt through the production reader and mutate one
        rejection at a time.
    After: accepted, invalid, SHA-mismatch and missing-location outcomes differ.
    """
    from scripts.flight import verify_user_authorization as auth

    _, root, motor, state_path, _state, sha = _real_state_fixture(tmp_path)
    baseline_state = json.loads(state_path.read_text(encoding="utf-8"))
    baseline_state["remote_sha_by_repo"]["motor"] = "b" * 40
    state_path.write_text(json.dumps(baseline_state), encoding="utf-8")

    def fake_git(repo_root, *args):
        del repo_root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/production-repo.git\n", 0.0
        if args[:2] == ("ls-remote", "origin"):
            return 0, "b" * 40 + "\tHEAD\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, sha + "\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    assert check_presuite.run_pp("motor", root, motor, sha, state_path) == 0
    repo_key = auth._repo_from_url("https://example.invalid/production-repo.git")
    receipt = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{repo_key}_{sha}.json"
    )
    assert auth._read_pp_receipt(root, repo_key, sha)[1] is None

    invalid = json.loads(receipt.read_text(encoding="utf-8"))
    invalid.pop("verdict")
    receipt.write_text(json.dumps(invalid), encoding="utf-8")
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-invalid"

    invalid["verdict"] = "PASS"
    invalid["sha40"] = "c" * 40
    receipt.write_text(json.dumps(invalid), encoding="utf-8")
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-sha-mismatch"

    receipt.unlink()
    non_candidate = root / "not-a-receipt-location"
    non_candidate.mkdir()
    (non_candidate / f"receipt_{repo_key}_{sha}.json").write_text(
        json.dumps(invalid), encoding="utf-8"
    )
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-missing"


def test_state_template_copies_are_isolated(tmp_path):
    """Before: two copy directories are ready. During: use each real PP copy with the template hidden. After: all paths and manifests remain isolated."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    module_a, root_a, motor_a, state_path_a, state_a, sha_a = _real_state_fixture(
        tmp_path / "a", "motor"
    )
    module_b, root_b, motor_b, state_path_b, state_b, sha_b = _real_state_fixture(
        tmp_path / "b", "destino"
    )
    del module_a, module_b

    for _root, motor, state_path, state, copy_root in (
        (root_a, motor_a, state_path_a, state_a, tmp_path / "a"),
        (root_b, motor_b, state_path_b, state_b, tmp_path / "b"),
    ):
        destino = copy_root / "destino"
        disk_state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["project_root"] == str(destino)
        assert disk_state["project_root"] == str(destino)
        assert destino in state_path.parents
        assert (
            Path(_git(motor, "remote", "get-url", "origin")).resolve()
            == (copy_root / "motor.git").resolve()
        )
        assert (
            Path(_git(destino, "remote", "get-url", "origin")).resolve()
            == (copy_root / "destino.git").resolve()
        )

    template = _STATE_TEMPLATE
    assert template is not None
    hidden_template = template.root.with_name(template.root.name + "-hidden")
    template.root.rename(hidden_template)
    try:
        receipt_a = (
            root_a
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_motor_{sha_a}.json"
        )
        if receipt_a.exists():
            receipt_a.unlink()
        b_before_a = _tree_manifest(tmp_path / "b")
        assert check_presuite.run_pp("motor", root_a, motor_a, sha_a, state_path_a) == 0
        receipt_payload_a = json.loads(receipt_a.read_text(encoding="utf-8"))
        assert receipt_payload_a["project_root"] == str(tmp_path / "a" / "destino")
        assert _tree_manifest(tmp_path / "b") == b_before_a

        receipt_b = (
            root_b
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / f"receipt_destino_{sha_b}.json"
        )
        if receipt_b.exists():
            receipt_b.unlink()
        a_before_b = _tree_manifest(tmp_path / "a")
        assert (
            check_presuite.run_pp("destino", root_b, motor_b, sha_b, state_path_b) == 0
        )
        receipt_payload_b = json.loads(receipt_b.read_text(encoding="utf-8"))
        assert receipt_payload_b["project_root"] == str(tmp_path / "b" / "destino")
        assert _tree_manifest(tmp_path / "a") == a_before_b
    finally:
        hidden_template.rename(template.root)

    _assert_template_unchanged(template)
    new_file = template.root / "template-new-file.txt"
    try:
        new_file.write_text("new\n", encoding="utf-8")
        with pytest.raises(AssertionError, match=r"template-new-file\.txt"):
            _assert_template_unchanged(template)
    finally:
        if new_file.exists():
            new_file.unlink()


def test_state_template_failure_is_red_and_not_cached(tmp_path, monkeypatch):
    """Before: template construction is reset and a seeded failure is ready. During: call twice. After: both calls fail identically and nothing is cached."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_STATE_TEMPLATE", None)
    failure = RuntimeError("seeded template failure")
    calls = 0

    def failing_builder(template_root):
        """Before: a template build is requested. During: count and raise the seeded failure. After: no template is returned."""
        del template_root
        nonlocal calls
        calls += 1
        raise failure

    monkeypatch.setattr(module, "_build_state_template", failing_builder)
    for _ in range(2):
        caught = None
        try:
            _real_state_fixture(tmp_path / f"attempt-{calls}")
        except BaseException as exc:
            caught = exc
        assert caught is failure
        assert _STATE_TEMPLATE is None
    assert calls == 2


CUR_422B = "b" * 40
ANC_422B = "a" * 40
OTH_422B = "c" * 40
_LOG_422B = "SKIPPED [1] tests/unit/test_x.py:1: motivo\n2 failed, 3 passed in 1.00s\n"


def _record_422b(
    sha: str, code: int | None, failed: int = 0, errors: int = 0, **changes
) -> dict[str, object]:
    """Build one canonical-shaped suite stamp with deterministic test ids.

    Before: the caller chooses the SHA, exit code, and number of failures or
        errors, optionally overriding record fields.
    During: create the canonical status, discovery mode, timestamps, and id
        lists; omit ``exit_code`` when ``code`` is ``None``.
    After: return a JSON-compatible record ready for a stamp or history row.
    """
    record: dict[str, object] = {
        "status": "finished",
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": sha,
        "started_at": f"start-{sha[:2]}",
        "finished_at": f"finish-{sha[:2]}",
        "failed_test_ids": [f"tests/unit/test_{i}.py::test_x" for i in range(failed)],
        "error_test_ids": [f"tests/unit/error_{i}.py::test_x" for i in range(errors)],
    }
    if code is not None:
        record["exit_code"] = code
    record.update(changes)
    return record


def _row_422b(record: dict[str, object], failed_count: int | None) -> dict[str, object]:
    """Convert a stamp into the history-row shape used by pytest-safe.

    Before: ``record`` is a stamp containing possible error ids.
    During: copy it, remove ``error_test_ids``, add nullable ``errors``, and set
        the supplied measured failed count.
    After: return an independent JSON-compatible history row.
    """
    row = dict(record)
    row.pop("error_test_ids", None)
    row["errors"] = None
    row["failed_count"] = failed_count
    return row


def _tree_422b(
    root: Path,
    *,
    stamp: dict[str, object] | bytes | str | None = None,
    rows: list[dict[str, object]] | bytes | None = None,
    log: str | bytes | None = None,
    make_dir: bool = True,
) -> None:
    """Materialize exactly the requested PS6b files and byte shapes.

    Before: ``root`` identifies one synthetic registered source.
    During: create only requested files, preserving bytes for corruption cases
        and using JSONL for history dictionaries.
    After: return with a source that models the selected evidence state.
    """
    if not make_dir:
        return
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True, exist_ok=True)
    stamp_path = runtime / "last-run.json"
    if isinstance(stamp, dict):
        stamp_path.write_text(json.dumps(stamp), encoding="utf-8")
    elif isinstance(stamp, bytes):
        stamp_path.write_bytes(stamp)
    elif stamp == "DIR":
        stamp_path.mkdir()
    history_path = runtime / "run_history.jsonl"
    if isinstance(rows, list):
        history_path.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
    elif isinstance(rows, bytes):
        history_path.write_bytes(rows)
    log_path = runtime / "last-run.log"
    if isinstance(log, str):
        log_path.write_text(log, encoding="utf-8")
    elif isinstance(log, bytes):
        log_path.write_bytes(log)


def _plant_422b(root: Path, kind: str) -> None:  # noqa: C901
    """Plant one class from the WOT-2026-422b source matrix.

    Before: ``kind`` names a canonical, noncanonical, covered, or corrupt
        evidence class from the correction sheet.
    During: compose its stamp, history, and log using the small 422b helpers.
    After: return with that class represented under ``root``.
    """

    def own(sha: str, code: int | None, failed: int = 0, errors: int = 0, **changes):
        """Create the stamp and its own history row for a class."""
        stamp = _record_422b(sha, code, failed, errors, **changes)
        return stamp, [_row_422b(stamp, failed)]

    if kind == "ausente":
        _tree_422b(root, make_dir=False)
        return
    if kind == "huerfana":
        _tree_422b(root)
        return
    if kind in {"sello_nojson", "sello_lista", "sello_dir"}:
        stamp = {"sello_nojson": b"no-json", "sello_lista": b"[]", "sello_dir": "DIR"}[
            kind
        ]
        _tree_422b(root, stamp=stamp)
        return
    if kind == "nojson_rojo":
        _tree_422b(root, stamp=b"no-json", rows=[_roja3_422b()])
        return
    if kind in {
        "focal_hist_linea",
        "focal_hist_noobj",
        "otro_hist_linea",
        "otro_hist_noobj",
    }:
        if kind.startswith("focal"):
            stamp, rows = own(CUR_422B, 0, level="unit")
        else:
            stamp, rows = own(OTH_422B, 0)
        suffix = b"{mal\n" if kind.endswith("linea") else b"[1]\n"
        valid = (json.dumps(rows[0]) + "\n").encode("utf-8")
        _tree_422b(root, stamp=stamp, rows=valid + suffix, log=_LOG_422B)
        return
    if kind == "act_hist_bytes":
        stamp, _ = own(CUR_422B, 0)
        _tree_422b(root, stamp=stamp, rows=b"\xff\xfe\n", log=_LOG_422B)
        return
    if kind == "act_log_bytes":
        stamp, rows = own(CUR_422B, 0)
        _tree_422b(root, stamp=stamp, rows=rows, log=b"\xff\xfe\n")
        return
    if kind == "act_todo_corrupto":
        stamp, _ = own(CUR_422B, 0)
        _tree_422b(root, stamp=stamp, rows=b"{mal\n", log=b"\xff\xfe\n")
        return
    if kind == "otro_log_corrupto":
        stamp, rows = own(OTH_422B, 0)
        _tree_422b(root, stamp=stamp, rows=rows, log=b"\xff\xfe\n")
        return
    if kind == "log_ajeno":
        stamp, rows = own(CUR_422B, 1, failed=1)
        _tree_422b(
            root,
            stamp=stamp,
            rows=rows,
            log="FAILED tests/unit/test_otra.py::test_z - AssertionError\n",
        )
        return
    if kind == "tapado_sin_sello":
        _tree_422b(root, rows=[_roja3_422b()], log=_LOG_422B)
        return
    if kind.startswith("tapado_") and kind != "tapado_otro":
        status = {
            "tapado_focal": {"level": "unit"},
            "tapado_started": {"status": "started"},
            "tapado_aborted": {"status": "aborted"},
            "tapado_dryrun": {"status": "dry-run"},
        }[kind]
        stamp, rows = own(CUR_422B, 0, **status)
        _tree_422b(root, stamp=stamp, rows=[_roja3_422b(), *rows], log=_LOG_422B)
        return
    if kind == "tapado_otro":
        stamp, rows = own(OTH_422B, 0)
        _tree_422b(root, stamp=stamp, rows=[_roja3_422b(), *rows], log=_LOG_422B)
        return
    if kind in {"cuenta_ids", "cuenta_nada", "fila_sin_exit"}:
        stamp, _ = own(CUR_422B, 0, level="unit")
        if kind == "cuenta_ids":
            row = _row_422b(_record_422b(CUR_422B, 1, failed=2), None)
        elif kind == "cuenta_nada":
            row = _row_422b(_record_422b(CUR_422B, 1), None)
        else:
            row = _row_422b(_record_422b(CUR_422B, None), None)
        _tree_422b(root, stamp=stamp, rows=[row], log=_LOG_422B)
        return
    if kind == "rojo_y_aborted":
        stamp, _ = own(CUR_422B, 0, level="unit")
        aborted, _ = own(CUR_422B, 0, status="aborted")
        _tree_422b(
            root,
            stamp=stamp,
            rows=[_roja3_422b(), _row_422b(aborted, 0)],
            log=_LOG_422B,
        )
        return
    if kind == "fila_roja_otro":
        stamp, _ = own(CUR_422B, 0, level="unit")
        _tree_422b(
            root,
            stamp=stamp,
            rows=[_row_422b(_record_422b(OTH_422B, 1, failed=2), 3)],
            log=_LOG_422B,
        )
        return
    if kind == "rojo_y_verde":
        stamp, _ = own(CUR_422B, 0, level="unit")
        green, _ = own(CUR_422B, 0)
        _tree_422b(
            root, stamp=stamp, rows=[_roja3_422b(), _row_422b(green, 0)], log=_LOG_422B
        )
        return
    if kind == "verde_y_aborted":
        stamp, _ = own(CUR_422B, 0, level="unit")
        green, _ = own(CUR_422B, 0)
        aborted, _ = own(CUR_422B, 1, status="aborted")
        _tree_422b(
            root,
            stamp=stamp,
            rows=[_row_422b(green, 0), _row_422b(aborted, 3)],
            log=_LOG_422B,
        )
        return
    if kind == "fila_focal_roja":
        stamp, _ = own(CUR_422B, 0, level="unit")
        row = _record_422b(CUR_422B, 1, level="unit", failed=1)
        _tree_422b(root, stamp=stamp, rows=[_row_422b(row, 3)], log=_LOG_422B)
        return
    if kind == "verde_sin_fila":
        stamp, _ = own(CUR_422B, 0)
        _tree_422b(root, stamp=stamp, rows=[_roja3_422b()], log=_LOG_422B)
        return
    base = kind
    omit = None
    if kind.endswith("_sin_log"):
        base, omit = kind[:-8], "log"
    elif kind.endswith("_sin_hist"):
        base, omit = kind[:-9], "hist"
    specs = {
        "verde_act": (CUR_422B, 0, 0, 0, {}),
        "verde_otro": (OTH_422B, 0, 0, 0, {}),
        "rojo_act": (CUR_422B, 1, 2, 0, {}),
        "rojo_may": (CUR_422B.upper(), 1, 2, 0, {}),
        "rojo_otro": (OTH_422B, 1, 2, 0, {}),
        "rojo_anc": (ANC_422B, 1, 1, 0, {}),
        "rojo_mixto": (CUR_422B, 1, 1, 1, {}),
        "anc_errores": (ANC_422B, 1, 0, 2, {}),
        "anc_exit2": (ANC_422B, 2, 1, 0, {}),
        "solo_errores": (CUR_422B, 1, 0, 2, {}),
        "vacio": (CUR_422B, 1, 0, 0, {}),
        "sin_exit": (CUR_422B, None, 0, 0, {}),
        "exit2": (CUR_422B, 2, 1, 1, {}),
    }
    if base in {"focal", "started", "aborted", "dryrun"}:
        changes = {"level": "unit"} if base == "focal" else {}
        if base in {"started", "aborted"}:
            changes["status"] = base
        if base == "dryrun":
            changes["status"] = "dry-run"
        stamp, rows = own(CUR_422B, 0, **changes)
    else:
        sha, code, failed, errors, changes = specs[base]
        stamp, rows = own(sha, code, failed, errors, **changes)
    _tree_422b(
        root,
        stamp=stamp,
        rows=None if omit == "hist" else rows,
        log=None if omit == "log" else _LOG_422B,
    )


def _roja3_422b() -> dict[str, object]:
    """Return the covered canonical current-SHA row with failed_count three."""
    return _row_422b(
        _record_422b(CUR_422B, 1, started_at="r3-start", finished_at="r3-finish"),
        3,
    )


def _check_422b(
    tmp_path: Path,
    monkeypatch,
    kinds: list[str],
    expected: tuple[object, ...],
    source_texts: list[str] | None = None,
) -> None:
    """Run one exact PS6b matrix case through the production step map.

    Before: ``kinds`` names planted sources and ``expected`` is the exact
        correction-sheet verdict.
    During: isolate every unrelated step without starting a subprocess and run
        ``_step_commands`` with the real PS6b implementation.
    After: assert exact PS6b text and the matching PS6c blocking state.
    """
    monkeypatch.setattr(check_presuite, "_ps0a_observation", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_range_spec", lambda *_: "range")
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "A",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        )(),
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "", 0.0))
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_ps6a_observation", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_ps10_observation", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_ps6b_is_prior_ancestor_red",
        lambda tested, *_: tested == ANC_422B,
    )
    roots = []
    for index, kind in enumerate(kinds):
        root = tmp_path / f"{index}_{kind}"
        _plant_422b(root, kind)
        roots.append(root)
    registered = (
        source_texts if source_texts is not None else [str(root) for root in roots]
    )
    state = {
        "ps6b_sources": [{"delivery_tree": {"motor": text}} for text in registered]
    }
    observations = check_presuite._step_commands(
        "motor", tmp_path, ROOT, CUR_422B, state=state
    )
    expected_kind = expected[0]
    if expected_kind == "RED":
        expected_pair = (
            1,
            f"rojo conocido no resuelto (repo=motor): {expected[1]} tests",
        )
    elif expected_kind == "GREEN":
        suffix = f" fuentes no evaluables={expected[1]}" if expected[1] else ""
        expected_pair = (
            0,
            f"GREEN: repo=motor; fila can\u00f3nica y last-run.log coinciden{suffix}",
        )
    elif expected_kind == "ANC":
        suffix = f" fuentes no evaluables={expected[1]}" if expected[1] else ""
        expected_pair = (1, f"rojo conocido anterior sha={ANC_422B} tests=1{suffix}")
    elif expected_kind == "ILEG":
        expected_pair = (
            1,
            f"PS6b FAIL (repo=motor): fuente ilegible: {roots[expected[1]]} ({expected[2]})",
        )
    elif expected_kind == "CAUSA":
        expected_pair = (
            1,
            f"PS6b FAIL (repo=motor): fuente ilegible: {roots[expected[1]]}",
        )
    else:
        expected_pair = (1, f"PS6b FAIL (repo=motor): {expected[1]}")
    assert observations["PS6b"][:2] == expected_pair
    assert observations["PS6c"][0] == (0 if expected_kind in {"GREEN", "ANC"} else 1)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["huerfana", "verde_act"], ("GREEN", 1)),
        (["verde_act", "huerfana"], ("GREEN", 1)),
        (["huerfana", "rojo_act", "verde_act"], ("RED", 2)),
    ],
)
def test_422b_f01_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F01 covers skipped sources before and after the first green source."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        ([x, "verde_act"], ("GREEN", 1))
        for x in ["ausente", "huerfana", "focal", "started", "aborted", "dryrun"]
    ]
    + [
        ([x, "rojo_act"], ("RED", 2))
        for x in ["ausente", "huerfana", "focal", "started", "aborted", "dryrun"]
    ],
)
def test_422b_f02_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F02 classifies absent, live, and noncanonical sources as skips."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["verde_otro", "rojo_act"], ("RED", 2)),
        (["verde_otro", "rojo_may"], ("RED", 2)),
        (["verde_otro", "rojo_otro"], ("GREEN", 0)),
    ],
)
def test_422b_f03_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F03 checks current-SHA precedence and case-insensitive stamp SHA."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["focal", "sello_nojson"], ("ILEG", 1, "last-run.json")),
        (["ausente", "tapado_focal"], ("RED", 3)),
        (["huerfana", "focal"], ("CAUSA", 0)),
        (["focal", "huerfana"], ("FAIL", "last-run no es corrida can\u00f3nica")),
    ],
)
def test_422b_f04_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F04 covers unreadable evidence, covered history, and skipped causes."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["rojo_act"], ("RED", 2)),
        (["rojo_otro"], ("RED", 2)),
        (["rojo_mixto"], ("RED", 2)),
        (
            ["log_ajeno", "verde_act"],
            ("FAIL", "last-run.log no casa con la fila can\u00f3nica"),
        ),
        (["anc_errores", "verde_act"], ("FAIL", "fila can\u00f3nica no verde")),
        (["anc_exit2", "verde_act"], ("FAIL", "fila can\u00f3nica no verde")),
    ],
)
def test_422b_f05_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F05 preserves the base red and contradiction rules."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["rojo_anc", "rojo_act"], ("RED", 2)),
        (["rojo_anc", "rojo_anc"], ("ANC", 0)),
    ],
)
def test_422b_f06_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F06 tolerates only the exact ancestor red form."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        ([x, y], ("RED", 2))
        for x in ["rojo_act_sin_log", "rojo_act_sin_hist"]
        for y in ["verde_act", "rojo_anc"]
    ]
    + [
        ([x, y], ("GREEN", 1))
        for x in ["rojo_otro_sin_log", "rojo_otro_sin_hist"]
        for y in ["verde_act"]
    ]
    + [
        ([x, "rojo_anc"], ("ANC", 1))
        for x in ["rojo_otro_sin_log", "rojo_otro_sin_hist"]
    ],
)
def test_422b_f11_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F11 lets a canonical stamp decide even when auxiliary files are absent."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["verde_otro", "solo_errores"], ("RED", 2)),
        (["verde_otro", "vacio"], ("RED", 0)),
        (["verde_otro", "sin_exit"], ("RED", 0)),
        (["verde_otro", "exit2"], ("RED", 2)),
        (["verde_otro", "verde_act"], ("GREEN", 0)),
    ],
)
def test_422b_f12_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F12 counts stamp failures and errors with the current red rule."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["verde_otro", "verde_otro_sin_hist"], ("GREEN", 1)),
        (["verde_act_sin_log", "verde_otro"], ("GREEN", 1)),
        (["verde_otro_sin_log", "verde_act"], ("GREEN", 1)),
        (["ausente", "ausente", "verde_act"], ("GREEN", 2)),
        (["verde_otro", "verde_act_sin_hist"], ("GREEN", 0)),
    ],
)
def test_422b_f13_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F13 checks non-evaluable counting and canonical current-stamp dominance."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


def test_422b_f13_repeated_path_counts_once(tmp_path: Path, monkeypatch) -> None:
    """F13 deduplicates resolved textual registrations while preserving first text."""
    roots = [
        tmp_path / "0_ausente",
        tmp_path / "1_verde_otro",
        tmp_path / "2_ausente",
        tmp_path / "3_ausente",
    ]
    _check_422b(
        tmp_path,
        monkeypatch,
        ["ausente", "verde_otro", "ausente", "ausente"],
        ("GREEN", 1),
        [
            str(roots[0]),
            str(roots[1]),
            str(roots[0]),
            str(roots[0] / ".." / roots[0].name),
        ],
    )


@pytest.mark.parametrize(
    "kinds, expected",
    [
        (["verde_otro", "rojo_act"], ("RED", 2)),
        (["verde_otro", "rojo_otro"], ("GREEN", 0)),
    ],
)
def test_422b_f14_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F14 carries PS6b current-red decisions into PS6c."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


_F16_CASES_422B = (
    [
        ([tapado], ("RED", 3))
        for tapado in [
            "tapado_focal",
            "tapado_started",
            "tapado_aborted",
            "tapado_dryrun",
            "tapado_otro",
            "tapado_sin_sello",
        ]
    ]
    + [
        ([tapado, "verde_act"], ("RED", 3))
        for tapado in [
            "tapado_focal",
            "tapado_started",
            "tapado_aborted",
            "tapado_dryrun",
            "tapado_otro",
            "tapado_sin_sello",
        ]
    ]
    + [
        (["verde_act", tapado], ("RED", 3))
        for tapado in [
            "tapado_focal",
            "tapado_started",
            "tapado_aborted",
            "tapado_dryrun",
            "tapado_otro",
            "tapado_sin_sello",
        ]
    ]
    + [
        (["rojo_anc", tapado], ("RED", 3))
        for tapado in [
            "tapado_focal",
            "tapado_started",
            "tapado_aborted",
            "tapado_dryrun",
            "tapado_otro",
            "tapado_sin_sello",
        ]
    ]
    + [
        (["verde_act", "cuenta_ids"], ("RED", 2)),
        (["verde_act", "cuenta_nada"], ("RED", 0)),
        (["verde_act", "fila_sin_exit"], ("RED", 0)),
        (["verde_act", "rojo_y_aborted"], ("RED", 3)),
    ]
    + [
        (["verde_act", kind], ("GREEN", 1))
        for kind in [
            "fila_roja_otro",
            "rojo_y_verde",
            "verde_y_aborted",
            "fila_focal_roja",
        ]
    ]
    + [(["verde_otro", "verde_sin_fila"], ("GREEN", 0))]
)


@pytest.mark.parametrize("kinds, expected", _F16_CASES_422B)
def test_422b_f16_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F16 finds covered current reds and ignores non-result later rows."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


_F17_CASES_422B = (
    [
        ([kind, "verde_act"], ("ILEG", 0, "last-run.json"))
        for kind in ["sello_nojson", "sello_lista", "sello_dir"]
    ]
    + [
        (["verde_act", kind], ("ILEG", 1, "last-run.json"))
        for kind in ["sello_nojson", "sello_lista", "sello_dir"]
    ]
    + [
        ([kind, "verde_act"], ("ILEG", 0, "run_history.jsonl"))
        for kind in [
            "focal_hist_linea",
            "focal_hist_noobj",
            "otro_hist_linea",
            "otro_hist_noobj",
        ]
    ]
    + [
        (["verde_act", kind], ("ILEG", 1, "run_history.jsonl"))
        for kind in [
            "focal_hist_linea",
            "focal_hist_noobj",
            "otro_hist_linea",
            "otro_hist_noobj",
        ]
    ]
    + [
        (["act_hist_bytes", "verde_otro"], ("ILEG", 0, "run_history.jsonl")),
        (["act_log_bytes", "verde_otro"], ("ILEG", 0, "last-run.log")),
    ]
    + [
        (["verde_otro", "sello_nojson", "rojo_act"], ("RED", 2)),
        (["verde_act", "nojson_rojo"], ("RED", 3)),
    ]
    + [([kind, "verde_act"], ("GREEN", 1)) for kind in ["ausente", "huerfana"]]
    + [(["verde_act", kind], ("GREEN", 1)) for kind in ["ausente", "huerfana"]]
    + [
        (["verde_otro", "act_todo_corrupto"], ("GREEN", 0)),
        (["verde_act", "otro_log_corrupto"], ("GREEN", 0)),
    ]
)


@pytest.mark.parametrize("kinds, expected", _F17_CASES_422B)
def test_422b_f17_matrix(tmp_path: Path, monkeypatch, kinds, expected) -> None:
    """F17 blocks required corrupt evidence and ignores unneeded later files."""
    _check_422b(tmp_path, monkeypatch, kinds, expected)


@pytest.mark.parametrize("repo", ["motor", "destino"], ids=["motor", "destino"])
def test_582e_v10_pp_phrase_requires_memory_sheet(tmp_path, capsys, repo) -> None:
    """Before: v-10 has a pending PP push for motor or destino.
    During: run PP without a sheet and then with the valid sheet bytes.
    After: only the second run prints the phrase; rc, verdict and receipt match.
    """
    _, root, motor, state_path, state, sha = _real_state_fixture(tmp_path, repo=repo)
    old_sha = state["sha_by_repo"][repo]
    (root / f"pending-{repo}.txt").write_text("pending\n", encoding="utf-8")
    _git(root, "add", f"pending-{repo}.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        f"pending {repo}",
    )
    sha = _git(root, "rev-parse", "HEAD")
    state["sha_by_repo"][repo] = sha
    ps_entry = state.pop(f"ps.{repo}.{old_sha}")
    ps_entry["sha"] = sha
    state[f"ps.{repo}.{sha}"] = ps_entry
    if repo == "motor":
        state["phases"]["S"]["tested_sha"] = sha
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(root, sha)
    _publish_valid_ps_sidecar(state_path, state, repo, sha)
    auth = check_presuite._load_script(
        motor,
        "scripts/flight/verify_user_authorization.py",
        "phrase_582e_expected",
    )
    phrase_context, phrase_reason = auth.collect_push_context(
        root, tested_commit_sha=sha
    )
    assert phrase_reason is None
    expected_phrase = phrase_context.expected.phrase
    first_rc = check_presuite.run_pp(repo, root, motor, sha, state_path)
    first_output = capsys.readouterr()
    receipt_path = (
        root / ".agent" / "runtime" / "pipeline_close" / f"receipt_{repo}_{sha}.json"
    )
    first_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    sheet_path = state_path.parent / "HOJA_MEMORIA.md"
    sheet_path.write_bytes(
        f"pipeline: {state['pipeline_id']}\nlecciones: 1\ntexto\n".encode()
    )
    second_rc = check_presuite.run_pp(repo, root, motor, sha, state_path)
    second_output = capsys.readouterr()
    second_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert first_rc == second_rc
    assert first_receipt == second_receipt
    assert first_receipt["verdict"] == "PASS"
    assert "PUSH " not in first_output.out
    assert "PUSH " not in first_output.err
    assert "hoja-memoria:" in first_output.out
    assert str(sheet_path) in first_output.out
    assert second_receipt["verdict"] == "PASS"
    assert second_output.out.splitlines().count(expected_phrase) == 1
    assert "hoja-memoria:" not in second_output.out
    first_verdict = [
        line for line in first_output.out.splitlines() if line.startswith("VERDICT:")
    ]
    second_verdict = [
        line for line in second_output.out.splitlines() if line.startswith("VERDICT:")
    ]
    assert first_verdict == second_verdict


def test_582e_v10_receipt_without_state_path_suppresses_phrase(
    tmp_path, capsys
) -> None:
    """Before: v-10 calls _receipt without a state path and with a valid sheet.
    During: compare it with a second call that supplies the state path.
    After: missing path suppresses the phrase while rc and verdict stay equal.
    """
    _, root, motor, state_path, state, destino_sha = _real_state_fixture(
        tmp_path, repo="destino"
    )
    old_sha = destino_sha
    (root / "pending-destino.txt").write_text("pending\n", encoding="utf-8")
    _git(root, "add", "pending-destino.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "pending destino",
    )
    destino_sha = _git(root, "rev-parse", "HEAD")
    state["sha_by_repo"]["destino"] = destino_sha
    ps_entry = state.pop(f"ps.destino.{old_sha}")
    ps_entry["sha"] = destino_sha
    state[f"ps.destino.{destino_sha}"] = ps_entry
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(root, destino_sha)
    _publish_valid_ps_sidecar(state_path, state, "destino", destino_sha)
    sheet_path = state_path.parent / "HOJA_MEMORIA.md"
    sheet_path.write_bytes(
        f"pipeline: {state['pipeline_id']}\nlecciones: 1\ntexto\n".encode()
    )
    first_payload, first_rc = check_presuite._receipt(
        "destino", root, motor, destino_sha, state, True
    )
    first_output = capsys.readouterr()
    second_payload, second_rc = check_presuite._receipt(
        "destino", root, motor, destino_sha, state, True, state_path=state_path
    )
    second_output = capsys.readouterr()
    assert first_rc == second_rc
    assert first_payload["verdict"] == second_payload["verdict"] == "PASS"
    assert "hoja-memoria:" in first_output.out
    assert "PUSH " not in first_output.out
    assert "PUSH " in second_output.out


def _370q_measurement(
    root: Path,
    sha: str,
    *,
    nodeids: list[str] | None = None,
    statuses: dict[str, str] | None = None,
    failed_test_ids: list[str] | None = None,
    error_test_ids: list[str] | None = None,
    status: str = "finished",
    exit_code: object = 0,
    leaks: list[object] | object | None = None,
    dirty: object = False,
    census: object = "completo",
    suffix: str = "20261225T000000.000000Z-370q",
) -> Path:
    """Before: a PS13 rehearsal result is described by its measured fields.
    During: write one realistic measurement artifact below the temporary root.
    After: return the run directory used by the observation tests.
    """
    values = nodeids if nodeids is not None else ["tests/test_a.py::test_a"]
    run_dir = root / ".agent" / "runtime" / "pytest-rehearsal" / f"run-{suffix}"
    run_dir.mkdir(parents=True, exist_ok=True)
    failed_ids = failed_test_ids if failed_test_ids is not None else []
    error_ids = error_test_ids if error_test_ids is not None else []
    if statuses is None:
        failed_set = set(failed_ids)
        error_set = set(error_ids)
        actual_statuses = {
            nodeid: (
                "failed"
                if nodeid in failed_set
                else "error"
                if nodeid in error_set
                else "passed"
            )
            for nodeid in values
        }
    else:
        actual_statuses = statuses
    data = {
        "tested_commit_sha": sha,
        "interpreter_kind": "venv",
        "collection_hash": "0" * 64,
        "nodeids": values,
        "statuses": actual_statuses,
        "test_statuses": actual_statuses,
        "status": status,
        "exit_code": exit_code,
        "passed": len(values),
        "skipped": 0,
        "failed_count": len(failed_ids),
        "errors": len(error_ids),
        "failed_test_ids": failed_ids,
        "error_test_ids": error_ids,
        "xdist": {"workers": 4},
        "stamp_tree_dirty": dirty,
        "workers_observed": (
            {f"gw{n}": 1 for n in range(4)} if census == "completo" else census
        ),
        "leaks": [] if leaks is None else leaks,
        "xdist_inherit_attempts": [],
        "sys_path_restored_total": 0,
        "sys_path_restored": [],
    }
    (run_dir / "measurement.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )
    return run_dir


def _370q_collect_output(nodeids: list[str]) -> str:
    """Before: collection nodeids are known.
    During: render the quiet pytest output consumed by the canonical parser.
    After: return one nodeid per line plus the collection summary.
    """
    return "\n".join([*nodeids, f"{len(nodeids)} tests collected in 0.01s"]) + "\n"


def _370q_declaration(
    root: Path,
    pipeline_id: str,
    sha: str,
    failed_test_ids: list[str],
    *,
    mutate: dict[str, object] | None = None,
) -> Path:
    """Before: PS-ensayo has red nodeids and an authority identity.
    During: write a declaration with the production canonical SHA-256 recipe.
    After: return the declaration JSON path for optional mutation.
    """
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline_id
        / "declarations"
        / "PS-ensayo.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {
        "schema": "pipeline-phase-declaration-v1",
        "pipeline_id": pipeline_id,
        "phase": "PS-ensayo",
        "verdict": "DECLARADO",
        "target_guard": "check_presuite.py",
        "target_sha": sha,
        "reason": "usuario autoriza ensayo rojo",
        "user_message_id": "4d00825b-04bb-41b1-a450-50f428d579e2",
        "expires_at": "2099-12-31T00:00:00+00:00",
        "failed_test_ids": failed_test_ids,
    }
    if mutate:
        data.update(mutate)
    canonical = dict(data)
    data["sha256"] = hashlib.sha256(
        json.dumps(
            canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _370q_state(tmp_path: Path, pipeline_id: str = "p370q") -> dict[str, str]:
    """Before: PS13 needs declaration routing from pipeline state.
    During: point the declaration project root at a temporary destination.
    After: return the minimal valid state projection.
    """
    destination = tmp_path / "destination"
    destination.mkdir()
    return {"project_root": str(destination), "pipeline_id": pipeline_id}


def _370q_patch_fake_collection(
    monkeypatch, nodeids: list[str], *, rc: int = 0, output: str | None = None
) -> None:
    """Before: a PS13 test wants a deterministic collector boundary.
    During: replace only the production subprocess seam with canned output.
    After: future PS13 collection calls return the requested result.
    """
    collected = output if output is not None else _370q_collect_output(nodeids)
    monkeypatch.setattr(
        check_presuite,
        "_run",
        lambda argv, cwd, env: (rc, collected, 0.0),
    )


def test_370q_green_rehearsal_checks_same_sha_and_names_run(
    tmp_path: Path, monkeypatch
) -> None:
    """PS13 accepts a complete green rehearsal and names its run directory."""
    sha = "a" * 40
    run_dir = _370q_measurement(tmp_path, sha)
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 0
    assert text.startswith("GREEN")
    assert run_dir.name in text
    assert "pruebas=1" in text


@pytest.mark.parametrize("make_run", [False, True])
def test_370q_missing_run_or_measurement_is_fail_closed(
    tmp_path: Path, monkeypatch, make_run: bool
) -> None:
    """PS13 reports the exact recovery command when evidence is absent."""
    sha = "a" * 40
    if make_run:
        (tmp_path / ".agent" / "runtime" / "pytest-rehearsal" / "run-empty").mkdir(
            parents=True
        )
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 1
    assert "cd " + str(tmp_path) in text
    assert (
        f"{sys.executable} scripts/run_pytest_safe.py --level all --parallel-rehearsal"
        in text.splitlines()
    )
    assert f"cd {tmp_path}" in text.splitlines()
    assert sha in text
    assert str(tmp_path / ".agent" / "runtime" / "pytest-rehearsal") in text


def test_370q_other_sha_does_not_collect(tmp_path: Path, monkeypatch) -> None:
    """An otherwise valid rehearsal for another commit cannot satisfy PS13."""
    _370q_measurement(tmp_path, "b" * 40)
    called = False

    def fail_collect(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("no se debe recolectar")

    monkeypatch.setattr(check_presuite, "_ps13_collect", fail_collect)
    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, "a" * 40, None)

    assert rc == 1
    assert not called
    assert "otro sha" in text
    assert "run-20261225T000000.000000Z-370q" in text


def test_370q_collection_missing_nodeid_blocks(tmp_path: Path, monkeypatch) -> None:
    """A fresh collection nodeid absent from the rehearsal blocks PS13."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha, nodeids=["tests/test_a.py::test_a"])
    _370q_patch_fake_collection(
        monkeypatch, ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
    )

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 1
    assert "faltan 1 nodeids" in text
    assert "tests/test_b.py::test_b" in text


def _370q_real_project(tmp_path: Path) -> Path:
    """Before: a temporary project must have an isolated pytest root.
    During: create pytest.ini and two independent tests for real collection.
    After: return the project root without touching the repository under test.
    """
    project = tmp_path / "real-project"
    (project / "tests").mkdir(parents=True)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "tests" / "test_a.py").write_text(
        "def test_a():\n    assert True\n", encoding="utf-8"
    )
    (project / "tests" / "test_b.py").write_text(
        "def test_b():\n    assert True\n", encoding="utf-8"
    )
    return project


def test_370q_real_collection_requires_all_nodeids(tmp_path: Path) -> None:
    """Real collect-only output rejects a rehearsal that omitted test_b."""
    project = _370q_real_project(tmp_path)
    sha = "a" * 40
    _370q_measurement(project, sha, nodeids=["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(project, ROOT, sha, None)

    assert rc == 1
    assert "tests/test_b.py::test_b" in text

    _370q_measurement(
        project,
        sha,
        nodeids=["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
        suffix="20261225T000001.000000Z-370q",
    )
    rc, text, _ = check_presuite._ps13_observation(project, ROOT, sha, None)

    assert rc == 0
    assert text.startswith("GREEN")


def test_370q_real_collection_ignores_pytest_addopts_and_plugins(
    tmp_path: Path, monkeypatch
) -> None:
    """Real collection removes inherited pytest options before measuring."""
    project = _370q_real_project(tmp_path)
    sha = "a" * 40
    _370q_measurement(project, sha, nodeids=["tests/test_a.py::test_a"])
    monkeypatch.setenv("PYTEST_ADDOPTS", "--ignore=tests/test_b.py")
    monkeypatch.setenv("PYTEST_PLUGINS", "missing_plugin_370q")

    rc, text, _ = check_presuite._ps13_observation(project, ROOT, sha, None)

    assert rc == 1
    assert "tests/test_b.py::test_b" in text


@pytest.mark.parametrize(
    ("statuses", "nodeids", "expected"),
    [
        (
            {"tests/test_a.py::test_a": "unknown"},
            ["tests/test_a.py::test_a"],
            "estado valido",
        ),
        (
            {"tests/test_a.py::test_a": "failed"},
            ["tests/test_a.py::test_a"],
            "exit_code 0 con rojas",
        ),
        (
            {"tests/test_a.py::test_a": "error"},
            ["tests/test_a.py::test_a"],
            "exit_code 0 con rojas",
        ),
        (
            {"tests/test_a.py::test_a": "passed"},
            ["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
            "nodeids sin estado valido",
        ),
        (
            {"tests/test_a.py::test_a": ["passed"]},
            ["tests/test_a.py::test_a"],
            "nodeids sin estado valido",
        ),
    ],
)
def test_370q_statuses_are_checked_and_red_statuses_are_unioned(
    tmp_path: Path,
    monkeypatch,
    statuses: dict[str, str],
    nodeids: list[str],
    expected: str,
) -> None:
    """PS13 rejects missing states and derives reds from failed/error statuses."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha, nodeids=nodeids, statuses=statuses)
    _370q_patch_fake_collection(monkeypatch, nodeids)

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 1
    assert expected in text


def test_370q_leaks_are_named(tmp_path: Path, monkeypatch) -> None:
    """Any rehearsal leak remains blocking and is included in evidence."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha, leaks=["runtime leak 370q"])
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 1
    assert "runtime leak 370q" in text


@pytest.mark.parametrize(
    ("status", "exit_code", "expected"),
    [
        ("aborted", 0, "status no es finished"),
        ("finished", 2, "exit_code invalido"),
        ("finished", 1, "exit_code 1 sin rojas"),
        ("finished", False, "exit_code invalido"),
    ],
)
def test_370q_invalid_finish_and_exit_states_block(
    tmp_path: Path,
    monkeypatch,
    status: str,
    exit_code: object,
    expected: str,
) -> None:
    """PS13 rejects aborted, invalid, and redless nonzero rehearsal states."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha, status=status, exit_code=exit_code)
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 1
    assert expected in text


def test_370q_red_without_declaration_explains_authority_and_hash(
    tmp_path: Path, monkeypatch
) -> None:
    """Undeclared reds expose all declaration fields and the canonical hash recipe."""
    sha = "a" * 40
    first = "tests/test_a.py::test_a"
    second = "tests/test_b.py::test_b"
    _370q_measurement(
        tmp_path,
        sha,
        nodeids=[first, second],
        failed_test_ids=[first],
        error_test_ids=[second],
        exit_code=1,
    )
    _370q_patch_fake_collection(monkeypatch, [first, second])
    state = _370q_state(tmp_path)

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 1
    assert first in text
    assert second in text
    assert (
        str(
            tmp_path
            / "destination"
            / ".agent"
            / "runtime"
            / "pipeline_close"
            / "p370q"
            / "declarations"
            / "PS-ensayo.json"
        )
        in text
    )
    assert "json=" in text
    assert '"schema": "pipeline-phase-declaration-v1"' in text
    assert '"pipeline_id": "p370q"' in text
    assert '"phase": "PS-ensayo"' in text
    assert '"verdict": "DECLARADO"' in text
    assert '"target_guard": "check_presuite.py"' in text
    assert f'"target_sha": "{sha}"' in text
    assert '"reason": "texto no vacio"' in text
    assert '"user_message_id": "UUID autorizado por usuario"' in text
    assert '"expires_at": "ISO-8601 en UTC y futura"' in text
    assert '"sha256": "SHA-256 canonico del JSON sin sha256"' in text
    assert f'"failed_test_ids": ["{first}", "{second}"]' in text
    assert "SHA-256 del JSON" in text
    assert "messageId" in text


def test_370q_red_with_covering_declaration_is_declared(
    tmp_path: Path, monkeypatch
) -> None:
    """A valid declaration covers every red and preserves the green census gate."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    _370q_measurement(tmp_path, sha, failed_test_ids=[red], exit_code=1)
    state = _370q_state(tmp_path)
    _370q_declaration(tmp_path / "destination", "p370q", sha, [red])
    _370q_patch_fake_collection(monkeypatch, [red])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 0
    assert text.startswith("DECLARADO")
    assert red in text
    assert "usuario autoriza ensayo rojo" in text
    assert "4d00825b-04bb-41b1-a450-50f428d579e2" in text


def test_370q_declaration_must_cover_every_red(tmp_path: Path, monkeypatch) -> None:
    """A declaration that omits one red names only that uncovered red."""
    sha = "a" * 40
    first = "tests/test_a.py::test_a"
    second = "tests/test_b.py::test_b"
    _370q_measurement(
        tmp_path,
        sha,
        nodeids=[first, second],
        statuses={first: "failed", second: "failed"},
        failed_test_ids=[first, second],
        exit_code=1,
    )
    state = _370q_state(tmp_path)
    _370q_declaration(tmp_path / "destination", "p370q", sha, [first])
    _370q_patch_fake_collection(monkeypatch, [first, second])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 1
    assert "rojas no cubiertas: ['tests/test_b.py::test_b']" in text
    assert "tests/test_a.py::test_a']" not in text.split("rojas no cubiertas:", 1)[1]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        ({"target_sha": "b" * 40}, "sha objetivo distinto"),
        ({"expires_at": "2000-01-01T00:00:00+00:00"}, "expiry expirado"),
        ({"user_message_id": ""}, "uuid invalido"),
        ({"_remove_user_message": True}, "user_message_id ausente"),
        ({"failed_test_ids": []}, "failed_test_ids debe"),
        ({"_remove_failed": True}, "failed_test_ids ausente"),
        ({"_bad_hash": True}, "hash no coincide"),
    ],
)
def test_370q_invalid_declarations_are_reported(
    tmp_path: Path, monkeypatch, mutate: dict[str, object], expected: str
) -> None:
    """Each declaration boundary fails for its own reason."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    _370q_measurement(tmp_path, sha, failed_test_ids=[red], exit_code=1)
    state = _370q_state(tmp_path)
    path = _370q_declaration(tmp_path / "destination", "p370q", sha, [red])
    data = json.loads(path.read_text(encoding="utf-8"))
    mutation = dict(mutate)
    if mutation.pop("_remove_failed", False):
        data.pop("failed_test_ids")
    if mutation.pop("_remove_user_message", False):
        data.pop("user_message_id")
    if mutation.pop("_bad_hash", False):
        data["sha256"] = "b" * 64
    else:
        data.update(mutation)
        if "sha256" not in mutation:
            canonical = dict(data)
            canonical.pop("sha256", None)
            data["sha256"] = hashlib.sha256(
                json.dumps(
                    canonical,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
    path.write_text(json.dumps(data), encoding="utf-8")
    _370q_patch_fake_collection(monkeypatch, [red])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 1
    assert expected in text


@pytest.mark.parametrize(
    ("bad_kind", "expected"),
    [
        ("leaks", "leak-370q"),
        ("dirty", "no dice que el arbol estuviera limpio"),
        ("undated_tree", "no dice que el arbol estuviera limpio"),
        ("one_process_less", "procesos contados="),
        ("uncounted", "procesos contados=None"),
        ("partial", "faltan 1 nodeids"),
        ("aborted", "status no es finished"),
        ("exit2", "exit_code invalido"),
        ("missing_status", "nodeids sin estado valido"),
        ("status_red", "rojas no cubiertas"),
    ],
)
def test_370q_declaration_never_forgives_measurement_contract(
    tmp_path: Path, monkeypatch, bad_kind: str, expected: str
) -> None:
    """A valid authority declaration cannot forgive a non-green measurement."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    nodeids = (
        [red, "tests/test_b.py::test_b"]
        if bad_kind in {"partial", "missing_status", "status_red"}
        else [red]
    )
    kwargs: dict[str, object] = {"failed_test_ids": [red], "exit_code": 1}
    uncounted: dict[str, dict[str, object]] = {
        "dirty": {"dirty": True},
        "undated_tree": {"dirty": None},
        "one_process_less": {"census": {"gw0": 1, "gw1": 1, "gw2": 1}},
        "uncounted": {"census": None},
    }
    kwargs.update(uncounted.get(bad_kind, {}))
    if bad_kind == "leaks":
        kwargs.update(leaks=["leak-370q"])
    elif bad_kind == "partial":
        nodeids = [red]
    elif bad_kind == "aborted":
        kwargs.update(status="aborted")
    elif bad_kind == "exit2":
        kwargs["exit_code"] = 2
    elif bad_kind == "missing_status":
        kwargs["statuses"] = {red: "passed"}
    elif bad_kind == "status_red":
        kwargs.update(
            exit_code=1,
            statuses={red: "passed", "tests/test_b.py::test_b": "failed"},
        )
    _370q_measurement(tmp_path, sha, nodeids=nodeids, **kwargs)
    state = _370q_state(tmp_path)
    _370q_declaration(tmp_path / "destination", "p370q", sha, [red])
    collection_nodeids = [red, "tests/test_b.py::test_b"]
    if bad_kind == "partial":
        collection_nodeids = [red, "tests/test_b.py::test_b"]
    else:
        collection_nodeids = nodeids
    _370q_patch_fake_collection(monkeypatch, collection_nodeids)

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 1
    assert not text.startswith("DECLARADO")
    assert expected in text


@pytest.mark.parametrize(
    ("older_red", "newer_red", "expected"),
    [(False, True, 1), (True, False, 0), (False, False, 0)],
)
def test_370q_newest_same_sha_run_wins(
    tmp_path: Path, monkeypatch, older_red: bool, newer_red: bool, expected: int
) -> None:
    """PS13 uses the newest same-SHA run and ignores a newer other-SHA run."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    _370q_measurement(
        tmp_path,
        sha,
        failed_test_ids=[red] if older_red else [],
        exit_code=1 if older_red else 0,
        suffix="20261225T000001.000000Z-370q",
    )
    _370q_measurement(
        tmp_path,
        sha,
        failed_test_ids=[red] if newer_red else [],
        exit_code=1 if newer_red else 0,
        suffix="20261225T000002.000000Z-370q",
    )
    if not newer_red and not older_red:
        _370q_measurement(
            tmp_path,
            "b" * 40,
            suffix="20261225T000003.000000Z-other",
        )
    _370q_patch_fake_collection(monkeypatch, [red])

    rc, _, _ = check_presuite._ps13_observation(
        tmp_path, ROOT, sha, _370q_state(tmp_path)
    )

    assert rc == expected


@pytest.mark.parametrize("corrupt", ["json", "list"])
def test_370q_newer_unreadable_measurement_is_no_verificable(
    tmp_path: Path, monkeypatch, corrupt: str
) -> None:
    """A newer corrupt measurement blocks before any older run can satisfy PS13."""
    sha = "a" * 40
    green = _370q_measurement(tmp_path, sha, suffix="20261225T000001.000000Z-370q")
    newer = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pytest-rehearsal"
        / "run-20261225T000002.000000Z-370q"
    )
    newer.mkdir()
    (newer / "measurement.json").write_text(
        "{" if corrupt == "json" else "[]", encoding="utf-8"
    )
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 3
    assert str(newer / "measurement.json") in text
    assert green.name not in text


def test_370q_unreadable_only_measurement_is_no_verificable(
    tmp_path: Path, monkeypatch
) -> None:
    """A corrupt sole measurement is never treated as missing or green."""
    run_dir = tmp_path / ".agent" / "runtime" / "pytest-rehearsal" / "run-only"
    run_dir.mkdir(parents=True)
    path = run_dir / "measurement.json"
    path.write_text("{", encoding="utf-8")
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, "a" * 40, None)

    assert rc == 3
    assert str(path) in text


def test_370q_older_unreadable_measurement_is_ignored_after_match(
    tmp_path: Path, monkeypatch
) -> None:
    """An older corrupt run cannot poison a newer matching run."""
    sha = "a" * 40
    green = _370q_measurement(tmp_path, sha, suffix="20261225T000002.000000Z-370q")
    older = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pytest-rehearsal"
        / "run-20261225T000001.000000Z-370q"
    )
    older.mkdir()
    (older / "measurement.json").write_text("{", encoding="utf-8")
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 0
    assert green.name in text


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("rc1", "recoleccion fallo rc=1"),
        ("rc124", "recoleccion fallo rc=124"),
        ("empty", "recoleccion sin nodeids"),
        ("load", "no se puede medir"),
        ("parser", "parser de recoleccion rechazo"),
    ],
)
def test_370q_collection_failures_are_no_verificable(
    tmp_path: Path, monkeypatch, mode: str, expected: str
) -> None:
    """Every collection failure mode returns rc 3 with bounded evidence."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha)
    if mode == "load":
        monkeypatch.setattr(
            check_presuite,
            "_load_script",
            lambda *args: (_ for _ in ()).throw(ImportError("fallo 370q")),
        )
    elif mode == "parser":
        nodeid = "tests/test_a.py::test_a"
        _370q_patch_fake_collection(
            monkeypatch,
            [],
            output=f"{nodeid}\n{nodeid}\n2 tests collected in 0.01s\n",
        )
    else:
        rc = {"rc1": 1, "rc124": 124, "empty": 0}[mode]
        output = "sin nodeids" if mode == "empty" else "detalle de salida"
        _370q_patch_fake_collection(monkeypatch, [], rc=rc, output=output)

    actual, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert actual == 3
    assert expected in text


def test_370q_empty_sha_is_no_verificable_without_collecting(
    tmp_path: Path, monkeypatch
) -> None:
    """An empty target SHA stops PS13 before filesystem selection or collection."""
    monkeypatch.setattr(
        check_presuite,
        "_ps13_collect",
        lambda *args: (_ for _ in ()).throw(AssertionError("no collect")),
    )

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, "", None)

    assert rc == 3
    assert "sha vacio" in text


@pytest.mark.parametrize("project_root", ["", "   ", "."])
def test_370q_invalid_state_root_never_uses_current_directory(
    tmp_path: Path, monkeypatch, project_root: str
) -> None:
    """Red rehearsals reject empty or relative declaration roots fail-closed."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    _370q_measurement(tmp_path, sha, failed_test_ids=[red], exit_code=1)
    _370q_patch_fake_collection(monkeypatch, [red])
    state = {"project_root": project_root, "pipeline_id": "p370q"}
    current = tmp_path / "current-declaration"
    current.mkdir()
    _370q_declaration(current, "p370q", sha, [red])
    monkeypatch.chdir(current)

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, state)

    assert rc == 3
    assert "project_root" in text


def test_370q_none_state_is_no_verificable(tmp_path: Path, monkeypatch) -> None:
    """A red rehearsal without state cannot consult the current directory."""
    sha = "a" * 40
    red = "tests/test_a.py::test_a"
    _370q_measurement(tmp_path, sha, failed_test_ids=[red], exit_code=1)
    _370q_patch_fake_collection(monkeypatch, [red])

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 3
    assert "state no es un objeto" in text


def test_370q_step_exists_blocks_and_writes_ps13_log(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PS13 is blocking and a motor run without rehearsal fails only at PS13."""
    assert "PS13" in check_presuite.STEP_NAMES
    assert "PS13" in check_presuite.BLOCKING_STEPS
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(check_presuite, "_run", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_run_precommit_prepush",
        lambda *args: (0, "ok", 0.0),
    )
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(
        check_presuite, "_ps6a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(
        check_presuite,
        "_ps6b_observation",
        lambda *args, **kwargs: (0, "ok", 0.0),
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(check_presuite, "_run_prepush_6p", lambda *args: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_ps10_observation",
        lambda *args: (0, "ok", 0.0),
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                )
            },
        ),
    )
    monkeypatch.setattr(
        check_presuite, "_ps12_observation", lambda *args: (0, "ok", 0.0)
    )
    evidence = tmp_path / "presuite" / "motor"

    rc = check_presuite.run_ps("motor", tmp_path, ROOT, "a" * 40, evidence, {})

    output = capsys.readouterr().out
    assert rc == 1
    assert "VERDICT: FAIL" in output
    assert (evidence / "PS13.log").exists()
    sidecar = json.loads((evidence / "ps-result-v1.json").read_text(encoding="utf-8"))
    assert [
        step["name"] for step in sidecar["steps"] if step["verdict"] != "GREEN"
    ] == ["PS13"]
    assert f"cd {tmp_path}" in (evidence / "PS13.log").read_text(encoding="utf-8")


def test_370q_destination_does_not_call_ps13(tmp_path: Path, monkeypatch) -> None:
    """PS13 is not applicable in the destination step map."""

    def fail(*args, **kwargs):
        raise AssertionError("PS13 no aplica al destino")

    monkeypatch.setattr(check_presuite, "_ps13_observation", fail)
    monkeypatch.setattr(
        check_presuite,
        "_ps0a_observation",
        lambda *args: (0, "ok", 0.0),
    )

    result = check_presuite._step_commands(
        "destino", tmp_path, ROOT, "a" * 40, {"pipeline_id": "p370q"}
    )

    assert result["PS13"] == (0, "not-applicable", 0.0)


def test_370q_observation_does_not_write_runtime(tmp_path: Path, monkeypatch) -> None:
    """Simulated collection leaves the project runtime byte-for-byte unchanged."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha)
    _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])
    runtime = tmp_path / ".agent" / "runtime"
    before = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in runtime.rglob("*")
        if path.is_file()
    }

    rc, _, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    after = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in runtime.rglob("*")
        if path.is_file()
    }
    assert rc == 0
    assert before == after


def test_370q_real_collection_uses_external_safe_runtime(tmp_path: Path) -> None:
    """Real collection keeps a conftest runtime write in the temporary sandbox."""
    project = _370q_real_project(tmp_path)
    (project / "tests" / "conftest.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "if 'PYTEST_SAFE_REHEARSAL_ROOT' not in os.environ:\n"
        "    path = Path('.agent/runtime/pytest-safe/unsafe')\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    path.write_text('bad')\n",
        encoding="utf-8",
    )
    sha = "a" * 40
    _370q_measurement(
        project,
        sha,
        nodeids=["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
    )
    runtime = project / ".agent" / "runtime"
    before = {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in runtime.rglob("*")
        if path.is_file()
    }

    rc, _, _ = check_presuite._ps13_observation(project, ROOT, sha, None)

    after = {
        path.relative_to(project).as_posix(): path.read_bytes()
        for path in runtime.rglob("*")
        if path.is_file()
    }
    assert rc == 0
    assert before == after


def test_370q_collection_environment_is_sanitized(tmp_path: Path, monkeypatch) -> None:
    """PS13 strips routing and pytest options while preserving os.environ."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path / "other"))
    monkeypatch.setenv("PYTEST_ADDOPTS", "--ignore=bad")
    monkeypatch.setenv("PYTEST_PLUGINS", "bad_plugin")
    seen: dict[str, object] = {}
    output = _370q_collect_output(["tests/test_a.py::test_a"])

    def capture(argv, cwd, env):
        seen["argv"] = argv
        seen["env"] = env
        return 0, output, 0.0

    before = dict(os.environ)
    monkeypatch.setattr(check_presuite, "_run", capture)
    rc, _, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    argv = seen["argv"]
    env = seen["env"]
    assert rc == 0
    assert argv[2:5] == ["pytest", "--collect-only", "-q"]
    assert argv.count("-q") == 1
    stripped = ("AGENT_PROJECT_ROOT", "PYTEST_ADDOPTS", "PYTEST_PLUGINS")
    leaked = [name for name in stripped if name in env]
    assert not leaked
    assert argv[0] == sys.executable
    for name in (
        "PYTEST_SAFE_REHEARSAL_ROOT",
        "PYTEST_SAFE_HEARTBEAT_DIR",
        "PYTEST_SAFE_LIVE_STATE_GUARD_DIR",
    ):
        safe_path = Path(env[name])
        assert safe_path.is_absolute()
        assert tmp_path not in safe_path.parents
    changed = sorted(
        name
        for name in {*before, *os.environ}
        if before.get(name) != os.environ.get(name)
    )
    assert not changed


@pytest.mark.parametrize("probe_result", [True, False])
def test_370q_collection_uses_root_venv_probe_without_resolve_interpreter(
    tmp_path: Path, monkeypatch, probe_result: bool
) -> None:
    """PS13 selects the root venv only after its probe, never the resolver."""
    monkeypatch.setenv("ACME_PAT", "invented")
    sha = "a" * 40
    _370q_measurement(tmp_path, sha)
    venv_python = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("double", encoding="utf-8")
    other_python = str(tmp_path / "resolver-python.exe")
    seen: dict[str, object] = {}
    resolve_calls = 0
    real_load_script = check_presuite._load_script

    def resolve_test_interpreter():
        nonlocal resolve_calls
        resolve_calls += 1
        return other_python

    class RunnerDouble:
        @staticmethod
        def _venv_python(root):
            return venv_python

        @staticmethod
        def probe_pytest(interpreter):
            return probe_result

        @staticmethod
        def normalize_pytest_args(raw_args, level):
            return []

        @staticmethod
        def _without_verbosity(args):
            return args

        _child_test_env = staticmethod(lambda: {"PATH": "listed"})

        @staticmethod
        def resolve_test_interpreter():
            return resolve_test_interpreter()

    def load_script(script_root, relative, name):
        if relative == "scripts/run_pytest_safe.py":
            return RunnerDouble()
        return real_load_script(script_root, relative, name)

    def capture(argv, cwd, env):
        seen["argv"] = argv
        seen["env"] = env
        return 0, _370q_collect_output(["tests/test_a.py::test_a"]), 0.0

    monkeypatch.setattr(check_presuite, "_load_script", load_script)
    monkeypatch.setattr(check_presuite, "_run", capture)

    rc, _, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 0
    assert seen["argv"][0] == (str(venv_python) if probe_result else sys.executable)
    assert seen["argv"][0] != other_python
    assert resolve_calls == 0
    credential_passed = "ACME_PAT" in seen["env"]
    assert not credential_passed, "PS13 passes a credential to pytest"
    assert seen["env"]["PATH"] == "listed"


def test_370q_measurement_directory_and_null_declaration_root_are_no_verificable(
    tmp_path: Path, monkeypatch
) -> None:
    """A measurement directory and a NUL declaration root both fail safely."""
    sha = "a" * 40
    _370q_measurement(tmp_path, sha, suffix="20261225T000001.000000Z-370q")
    newer = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pytest-rehearsal"
        / "run-20261225T000002.000000Z-370q"
    )
    (newer / "measurement.json").mkdir(parents=True)

    rc, text, _ = check_presuite._ps13_observation(tmp_path, ROOT, sha, None)

    assert rc == 3
    assert str(newer / "measurement.json") in text

    red = "tests/test_a.py::test_a"
    null_root = tmp_path / "null-root"
    _370q_measurement(
        null_root,
        sha,
        failed_test_ids=[red],
        exit_code=1,
        suffix="20261225T000003.000000Z-370q",
    )
    destination = tmp_path / "destination"
    destination.mkdir()
    state = {
        "project_root": str(destination) + "\x00bad",
        "pipeline_id": "p370q",
    }

    rc, text, _ = check_presuite._ps13_observation(null_root, ROOT, sha, state)

    assert rc == 3
    assert "ValueError" in text


@pytest.mark.parametrize("phase", ["K", "L2", "PS0b-role"])
def test_370q_other_declaration_phases_keep_existing_contract(
    tmp_path: Path, phase: str
) -> None:
    """Existing declaration phases remain valid without failed_test_ids."""
    sha = "a" * 40
    path = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / "p370q"
        / "declarations"
        / f"{phase}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, object] = {
        "schema": "pipeline-phase-declaration-v1",
        "pipeline_id": "p370q",
        "phase": phase,
        "verdict": "DECLARADO",
        "target_guard": {
            "K": "check_retro_p13.py",
            "L2": "check_pipeline_residues.py",
            "PS0b-role": "check_manager_role_for_suite.py",
        }[phase],
        "target_sha": sha,
        "reason": "motivo 370q",
        "user_message_id": "6f9da5e3-455c-41de-a4f2-09317e3ef1d7",
        "expires_at": "2099-12-31T00:00:00+00:00",
    }
    if phase == "PS0b-role":
        data.update(repo="destino", scope="PS0b-role")
    data["sha256"] = hashlib.sha256(
        json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    path.write_text(json.dumps(data), encoding="utf-8")

    result = check_presuite.declared_phase.load_and_validate(
        tmp_path, "p370q", phase, sha
    )

    assert result.ok


def test_370q_failed_test_ids_is_required_only_for_ensayo(tmp_path: Path) -> None:
    """PS-ensayo requires nonempty failed_test_ids while other phases do not."""
    sha = "a" * 40
    path = _370q_declaration(tmp_path, "p370q", sha, [])

    result = check_presuite.declared_phase.load_and_validate(
        tmp_path, "p370q", "PS-ensayo", sha
    )

    assert not result.ok
    assert "failed_test_ids" in result.reason
    assert path.exists()


A_588A = "WOT-2026-901a"
B_588A = "WOT-2026-902b"


class _World588a:
    """Before: isolated motor and destination Git repositories exist.
    During: create deterministic commits and real integration receipts.
    After: expose roots and a PS12 observation helper.
    """

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.motor = tmp_path / "motor"
        self.destino = tmp_path / "destino"
        self._counter = 0
        for key in list(os.environ):
            if key.startswith("GIT_") and key != "GIT_CEILING_DIRECTORIES":
                monkeypatch.delenv(key, raising=False)
        self.motor.mkdir()
        self.destino.mkdir()
        self.git(self.motor, "init", "-q")
        self.git(self.destino, "init", "-q")
        (self.motor / "scripts").mkdir()
        (self.motor / "scripts" / "viejo.py").write_text(
            "\n".join(f"line_{n}" for n in range(20)) + "\n", encoding="ascii"
        )
        self.git(self.motor, "add", ".")
        self.git(self.motor, "commit", "-q", "-m", "base motor")
        base = self.git(self.motor, "rev-parse", "HEAD")
        self.git(self.motor, "update-ref", "refs/remotes/origin/main", base)
        (self.destino / "seed.txt").write_text("seed\n", encoding="ascii")
        self.git(self.destino, "add", ".")
        self.git(self.destino, "commit", "-q", "-m", "base destino")
        (self.destino / ".agent" / "runtime" / "integration_receipts").mkdir(
            parents=True
        )

    def git(self, repo: Path, *args: str) -> str:
        command = [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "core.hooksPath=",
            "-c",
            "core.autocrlf=false",
            "-c",
            "commit.gpgsign=false",
            *args,
        ]
        return subprocess.run(
            command, check=True, capture_output=True, text=True, encoding="utf-8"
        ).stdout.strip()

    def commit(self, asunto: str, ficheros=None) -> str:
        self._counter += 1
        paths = ficheros or [f"scripts/nuevo_{self._counter}.py"]
        for index, name in enumerate(paths):
            path = self.motor / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"new_{self._counter}_{index}\n", encoding="ascii")
        self.git(self.motor, "add", ".")
        self.git(self.motor, "commit", "-q", "-m", asunto)
        return self.git(self.motor, "rev-parse", "HEAD")

    def recibo(self, tip: str, ticket: str, modo: str, base: str, **cambios) -> None:
        from scripts.flight import integrate_ticket

        data = {
            "schema": integrate_ticket.RECEIPT_SCHEMA,
            "ticket": ticket,
            "tip": tip,
            "base_head": base,
            "head_after": tip,
            "mode": modo,
            "merged": modo != "attest",
            "audit_ok": True,
            "debt": None,
            "ts": "2026-01-01T00:00:00Z",
        }
        if modo == "cherry-pick":
            data.update({"audited_tip": tip, "merge_base": base, "blobs": {}})
        for key, value in cambios.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        integrate_ticket.write_receipt(self.destino, data)

    def corre(self, state=None):
        return check_presuite._ps12_observation(
            self.motor,
            ROOT,
            {"project_root": str(self.destino)} if state is None else state,
        )

    def declara(self, texto, commit=True) -> None:
        """Write the destination declaration and optionally commit it.

        Before: ``texto`` contains the exact PS12 declaration lines.
        During: write normalized LF bytes in the destination checkout.
        After: commit the declaration when requested and leave it staged-free.
        """
        path = self.destino / ".agent" / "collaboration" / "publicacion_sin_recibo.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        normalized = texto.replace("\r\n", "\n").replace("\r", "\n")
        path.write_bytes(normalized.encode("ascii"))
        if commit:
            self.git(self.destino, "add", ".")
            self.git(self.destino, "commit", "-q", "-m", "declara PS12")


def _rojos_588a(texto: str) -> list[str]:
    return [line.split()[1] for line in texto.splitlines() if line.startswith("ROJO ")]


def _resumen_588a(n, cubiertos, datos, excepciones, rojos) -> str:
    return f"PS12: {n} commits; {cubiertos} cubiertos; {datos} solo datos; {excepciones} con excepcion; {rojos} rojos"


def _pasos_en_verde_588a(monkeypatch, ledger=None) -> None:
    """Before: PS12 is the only production observation left real.
    During: replace unrelated checks with green observations and a safe loader.
    After: run_ps can execute its real step map without external commands.
    """

    def green(*args, **kwargs):
        return (0, "ok", 0.0)

    for name in (
        "_ps0a_observation",
        "_ps0b_observations",
        "_run",
        "_run_precommit_prepush",
        "_receipt_verify",
        "_cold_imports",
        "_run_prepush_6p",
        "_ps6a_observation",
        "_ps6b_observation",
        "_ps10_observation",
        "_ps11_observation",
        "_ps13_observation",
        "_ps2_pre_observation",
        "_destino_clean_preflight",
        "_ps3_observation",
    ):
        monkeypatch.setattr(check_presuite, name, green)
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *args: (0, "ok"))
    monkeypatch.setattr(
        check_presuite,
        "_receipt_verify",
        lambda *args, **kwargs: type("Receipt", (), {"ok": True, "reason": "ok"})(),
    )
    monkeypatch.setattr(
        check_presuite, "_range_spec", lambda *args: "origin/main..HEAD"
    )
    real_load = check_presuite._load_script

    def load(root, relative, name):
        if str(relative).endswith("integrate_ticket.py") and ledger is not None:
            return ledger
        return (
            real_load(root, relative, name)
            if str(relative).endswith("integrate_ticket.py")
            else type(
                "Auth",
                (),
                {
                    "ticket_window_gitleaks_gate": staticmethod(
                        lambda *_: type(
                            "Decision", (), {"allowed": True, "reason": "ok"}
                        )()
                    )
                },
            )
        )

    monkeypatch.setattr(check_presuite, "_load_script", load)


def test_588a_q01_commit_con_recibo(tmp_path, monkeypatch) -> None:
    """q-01. Before: A has a valid receipt. During: observe PS12. After: A is covered."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"feat {A_588A}: A")
    w.recibo(a, A_588A, "integrate", base)
    rc, text, _ = w.corre()
    assert rc == 0 and text.splitlines()[-1] == _resumen_588a(1, 1, 0, 0, 0)


def test_588a_q02_commit_sin_recibo(tmp_path, monkeypatch) -> None:
    """q-02. Before: A is manual. During: classify it. After: exact red remedy is emitted."""
    w = _World588a(tmp_path, monkeypatch)
    subject = f"feat {A_588A}: A"
    a = w.commit(subject)
    rc, text, _ = w.corre()
    destination = str(w.destino)
    assert rc == 1 and _rojos_588a(text) == [a]
    assert f"ROJO {a} {subject} (ticket {A_588A})" in text
    assert (
        f"  normal: registra las lentes sobre {a} y, desde el arbol del motor, "
        f"python scripts/flight/integrate_ticket.py --ticket {A_588A} --attest "
        f"--candidate {a} --project-root {destination} ; repite con resume"
    ) in text
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


def test_588a_q03_tres_del_mismo_ticket(tmp_path, monkeypatch) -> None:
    """q-03. Before: three A commits exist. During: attest the tip. After: all are covered."""
    w = _World588a(tmp_path, monkeypatch)
    w.commit(f"A1 {A_588A}")
    w.commit(f"A2 {A_588A}")
    a3 = w.commit(f"A3 {A_588A}")
    w.recibo(a3, A_588A, "attest", a3)
    rc, text, _ = w.corre()
    assert rc == 0 and text.splitlines()[-1] == _resumen_588a(3, 3, 0, 0, 0)


def test_588a_q04_arreglo_despues_del_recibo(tmp_path, monkeypatch) -> None:
    """q-04. Before: a repair follows A's receipt. During: classify the tip. After: only repair is red."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", base)
    second = w.commit(f"fix {A_588A}")
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [second]
    assert text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)


def test_588a_q05_otro_ticket_bajo_un_attest(tmp_path, monkeypatch) -> None:
    """q-05. Before: B precedes A's attest. During: inspect it. After: B stays red."""
    w = _World588a(tmp_path, monkeypatch)
    b = w.commit(f"B {B_588A}")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "attest", a)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [b]
    assert text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)


def test_588a_q06_otro_ticket_bajo_un_integrate(tmp_path, monkeypatch) -> None:
    """q-06. Before: B precedes integrated A. During: use A's window. After: B stays red."""
    w = _World588a(tmp_path, monkeypatch)
    b = w.commit(f"B {B_588A}")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", b)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [b]
    assert text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)


def test_588a_q07_sin_ticket_en_la_ventana(tmp_path, monkeypatch) -> None:
    """q-07. Before: unticketed commit is in A's window. During: classify it. After: no warning remains."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    w.commit("regenera x")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "cherry-pick", base)
    rc, text, _ = w.corre()
    assert rc == 0 and not any(line.startswith("WARN") for line in text.splitlines())
    assert text.splitlines()[-1] == _resumen_588a(2, 2, 0, 0, 0)


def test_588a_q08_sin_ticket_y_sin_cubrir(tmp_path, monkeypatch) -> None:
    """q-08. Before: unticketed script commit lacks a receipt. During: classify it. After: it is red."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit("regenera x")
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert f"ROJO {sha} regenera x (sin ticket en el asunto)" in text
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


def test_588a_q09_recibo_no_valido(tmp_path, monkeypatch) -> None:
    """q-09. Before: A's receipt fails audit. During: inspect it. After: invalid receipt and red are reported."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", base, audit_ok=False)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [a]
    assert (
        f"RECIBO NO VALIDO {a}: recibo sin audit_ok verdadero o con modo desconocido"
        in text
    )
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


@pytest.mark.parametrize(
    "kind",
    ["falta", "desconocido", "no_es_sha"],
    ids=["falta", "desconocido", "no_es_sha"],
)
def test_588a_q10_recibo_sin_base_head(tmp_path, monkeypatch, kind) -> None:
    """q-10. Before: A's receipt has no usable base. During: inspect its window. After: B and the missing window are named."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    b = w.commit(f"B {B_588A}")
    a = w.commit(f"A {A_588A}")
    value = (
        None if kind == "falta" else ("0" * 40 if kind == "desconocido" else "HEAD~2")
    )
    w.recibo(a, A_588A, "integrate", base, base_head=value)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [b]
    assert f"SIN VENTANA {a}" in text
    assert text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)


def test_588a_q11_sin_carpeta_de_recibos(tmp_path, monkeypatch) -> None:
    """q-11. Before: receipt folder is absent. During: run PS12. After: evidence is unverifiable and names it."""
    w = _World588a(tmp_path, monkeypatch)
    w.commit(f"A {A_588A}")
    folder = w.destino / ".agent" / "runtime" / "integration_receipts"
    shutil.rmtree(folder)
    rc, text, _ = w.corre()
    assert rc == 3 and f"sin carpeta de recibos {folder}" in text


@pytest.mark.parametrize("remove", [False, True], ids=["con_carpeta", "sin_carpeta"])
def test_588a_q12_rango_vacio(tmp_path, monkeypatch, remove) -> None:
    """q-12. Before: no motor commit is pending. During: observe the range. After: PS12 is green."""
    w = _World588a(tmp_path, monkeypatch)
    if remove:
        shutil.rmtree(w.destino / ".agent" / "runtime" / "integration_receipts")
    rc, text, _ = w.corre()
    assert rc == 0 and text == "PS12: sin commits por publicar"


@pytest.mark.parametrize(
    "state", [{}, [1], {"project_root": 7}], ids=["vacio", "lista", "raiz_no_texto"]
)
def test_588a_q13_state_sin_raiz(tmp_path, monkeypatch, state) -> None:
    """q-13. Before: state has no project root. During: observe PS12. After: no range or loader call occurs."""
    w = _World588a(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        check_presuite, "run_bounded", lambda *args: calls.append("bounded")
    )
    monkeypatch.setattr(
        check_presuite, "_load_script", lambda *args: calls.append("load")
    )
    rc, text, _ = check_presuite._ps12_observation(w.motor, ROOT, state)
    assert (
        rc == 3
        and text == "PS12 NO_VERIFICABLE: state sin project_root"
        and calls == []
    )


def test_588a_q14_sin_state(tmp_path, monkeypatch) -> None:
    """q-14. Before: state is absent. During: observe PS12. After: no range or loader call occurs."""
    w = _World588a(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        check_presuite, "run_bounded", lambda *args: calls.append("bounded")
    )
    monkeypatch.setattr(
        check_presuite, "_load_script", lambda *args: calls.append("load")
    )
    rc, text, _ = check_presuite._ps12_observation(w.motor, ROOT, None)
    assert (
        rc == 3
        and text == "PS12 NO_VERIFICABLE: state sin project_root"
        and calls == []
    )


@pytest.mark.parametrize("value", ["", "   "], ids=["cadena_vacia", "espacios"])
def test_588a_q15_raiz_vacia(tmp_path, monkeypatch, value) -> None:
    """q-15. Before: project_root is blank. During: observe PS12. After: cwd is not substituted."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", base)
    monkeypatch.chdir(w.destino)
    rc, text, _ = check_presuite._ps12_observation(
        w.motor, ROOT, {"project_root": value}
    )
    assert rc == 3 and text == "PS12 NO_VERIFICABLE: state sin project_root"


@pytest.mark.parametrize("where", ["motor", "destino"], ids=["motor", "destino"])
def test_588a_q16_git_falla(tmp_path, monkeypatch, where) -> None:
    """q-16. Before: one repository cannot answer Git. During: observe PS12. After: the failing command is named."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", base)
    if where == "motor":
        w.git(w.motor, "update-ref", "-d", "refs/remotes/origin/main")
        expected = "log"
    else:
        shutil.move(w.destino / ".git", w.destino / ".git.saved")
        expected = "ls-tree"
    rc, text, _ = w.corre()
    assert rc == 3 and expected in text


def test_588a_q17_recibo_que_no_se_lee(tmp_path, monkeypatch) -> None:
    """q-17. Before: receipt JSON is corrupt. During: real loader and fake validator run. After: JSONDecodeError is reported."""
    w = _World588a(tmp_path, monkeypatch)
    a = w.commit(f"A {A_588A}")
    receipt = w.destino / ".agent" / "runtime" / "integration_receipts" / f"{a}.json"
    receipt.write_text("{", encoding="ascii")
    ledger = check_presuite._load_script(
        ROOT, "scripts/flight/integrate_ticket.py", "q17_ledger"
    )
    ledger.receipt_problem = lambda *_: None
    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: ledger)
    rc, text, _ = w.corre()
    assert rc == 3 and "JSONDecodeError" in text


def test_588a_q18_ps12_existe_y_bloquea(tmp_path, monkeypatch, capsys) -> None:
    """q-18. Before: PS12 is in production names. During: run the real aggregate. After: it is blocking."""
    assert check_presuite.STEP_NAMES[-3:] == ("PS11", "PS12", "PS13")
    assert "PS12" in check_presuite.BLOCKING_STEPS
    assert check_presuite.STEP_NAMES[-3] == "PS11"
    assert check_presuite.STEP_NAMES[-2] == "PS12"
    assert check_presuite.STEP_NAMES[-1] == "PS13"
    observations = {
        n: (1, "fail", 0.0) if n == "PS12" else (0, "ok", 0.0)
        for n in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(
        check_presuite, "_step_commands", lambda *args, **kwargs: observations
    )
    rc = check_presuite.run_ps("motor", tmp_path, ROOT, "a" * 40, tmp_path / "e")
    output = capsys.readouterr().out
    assert rc == 1 and "STEP PS11: GREEN" in output and "STEP PS12: FAIL" in output
    assert output.index("STEP PS11") < output.index("STEP PS12")


def test_588a_q19_el_cierre_se_para(tmp_path, monkeypatch, capsys) -> None:
    """q-19. Before: A is manual. During: run production run_ps. After: PS12 stops the close."""
    w = _World588a(tmp_path, monkeypatch)
    a = w.commit(f"A {A_588A}")
    _pasos_en_verde_588a(monkeypatch)
    evidence = tmp_path / "e"
    rc = check_presuite.run_ps(
        "motor", w.motor, ROOT, "a" * 40, evidence, {"project_root": str(w.destino)}
    )
    output = capsys.readouterr().out
    assert rc == 1 and "VERDICT: FAIL" in output and "STEP PS12: FAIL" in output
    assert all(
        f"STEP {name}: GREEN" in output
        for name in check_presuite.STEP_NAMES
        if name != "PS12"
    )
    assert _rojos_588a((evidence / "PS12.log").read_text(encoding="utf-8")) == [a]
    assert (evidence / "PS12.log").is_file()


def test_588a_q19_una_excepcion_no_corta(tmp_path, monkeypatch, capsys) -> None:
    """q-19 exception. Before: the ledger lacks its receipt constant. During: run production run_ps. After: PS12 is no-verifiable."""
    w = _World588a(tmp_path, monkeypatch)
    w.commit(f"A {A_588A}")
    ledger = object()
    _pasos_en_verde_588a(monkeypatch, ledger=ledger)
    evidence = tmp_path / "e"
    rc = check_presuite.run_ps(
        "motor", w.motor, ROOT, "a" * 40, evidence, {"project_root": str(w.destino)}
    )
    output = capsys.readouterr().out
    assert rc == 1 and "STEP PS12: NO_VERIFICABLE" in output
    assert "AttributeError" in (evidence / "PS12.log").read_text(encoding="utf-8")
    assert all(
        (evidence / f"{name}.log").is_file() for name in check_presuite.STEP_NAMES
    )


def test_588a_q20_en_el_destino_no_aplica(tmp_path, monkeypatch) -> None:
    """q-20. Before: destination steps are evaluated. During: use the real step map. After: PS12 is not applicable."""
    w = _World588a(tmp_path, monkeypatch)
    _pasos_en_verde_588a(monkeypatch)
    observations = check_presuite._step_commands(
        "destino", w.motor, ROOT, "a" * 40, {"project_root": str(w.destino)}
    )
    assert observations["PS12"] == (0, "not-applicable", 0.0)


def test_588a_q21_no_escribe_en_el_destino(tmp_path, monkeypatch) -> None:
    """q-21. Before: destination files are snapshotted. During: observe PS12. After: the destination is byte-for-byte unchanged."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    a = w.commit(f"A {A_588A}")
    w.recibo(a, A_588A, "integrate", base)
    w.commit(f"B {B_588A}")
    before = {
        str(p.relative_to(w.destino)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in w.destino.rglob("*")
        if p.is_file()
    }
    rc, text, _ = w.corre()
    after = {
        str(p.relative_to(w.destino)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in w.destino.rglob("*")
        if p.is_file()
    }
    assert rc == 1 and _rojos_588a(text) == [w.git(w.motor, "rev-parse", "HEAD")]
    assert text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)
    assert before == after


@pytest.mark.parametrize(
    "paths, subject",
    [
        ([".agent/runtime/memory/archive/x.jsonl"], "datos sin ticket"),
        (["CHANGELOG.md", "PROJECT.md"], "datos raiz sin ticket"),
        ([".agent/runtime/memory/archive/x.jsonl"], f"datos {A_588A}"),
    ],
    ids=["archivo_sin_ticket", "raiz_sin_ticket", "con_ticket"],
)
def test_588a_q24_datos_sin_recibo(tmp_path, monkeypatch, paths, subject) -> None:
    """q-24. Before: the commit is data-only. During: classify its closed allowlist. After: warn exactly once."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit(subject, paths)
    rc, text, _ = w.corre()
    assert rc == 0
    assert [line for line in text.splitlines() if line.startswith("WARN ")] == [
        f"WARN {sha} {subject} (solo datos: sin recibo)"
    ]
    assert not _rojos_588a(text)
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 1, 0, 0)


@pytest.mark.parametrize(
    "path",
    ["docs/CHANGELOG.md", ".agent/runtime/memory/archive_otro.jsonl"],
    ids=["changelog_en_subcarpeta", "prefijo_sin_barra"],
)
def test_588a_q24_parecidos_a_la_lista(tmp_path, monkeypatch, path) -> None:
    """q-24. Before: a similar path is changed. During: require exact allowlist membership. After: it is red."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit("parecido sin ticket", [path])
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert not any(line.startswith("WARN ") for line in text.splitlines())
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


def test_588a_q25_datos_y_codigo_juntos(tmp_path, monkeypatch) -> None:
    """q-25. Before: data and code change together. During: classify every path. After: the commit is red."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit("datos y codigo", ["CHANGELOG.md", "scripts/cambio.py"])
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert not any(line.startswith("WARN ") for line in text.splitlines())
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


@pytest.mark.parametrize("kind", ["fusion", "vacio"], ids=["fusion", "vacio"])
def test_588a_q26_sin_rutas(tmp_path, monkeypatch, kind) -> None:
    """q-26. Before: a merge or empty commit has no direct paths. During: observe its real diff-tree. After: only that commit is red."""
    w = _World588a(tmp_path, monkeypatch)
    if kind == "fusion":
        current = w.git(w.motor, "branch", "--show-current")
        w.git(w.motor, "checkout", "-q", "-b", "datos")
        side = w.commit("datos en rama", [".agent/runtime/memory/archive/side.jsonl"])
        w.git(w.motor, "update-ref", "refs/remotes/origin/main", side)
        w.git(w.motor, "checkout", "-q", current)
        w.git(w.motor, "merge", "--no-ff", "-q", "datos", "-m", "fusion sin recibo")
        sha = w.git(w.motor, "rev-parse", "HEAD")
    else:
        w.git(w.motor, "commit", "-q", "--allow-empty", "-m", "vacio sin recibo")
        sha = w.git(w.motor, "rev-parse", "HEAD")
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


def test_588a_q27_renombrado_hacia_la_lista(tmp_path, monkeypatch) -> None:
    """q-27. Before: code is renamed into the data directory. During: inspect both rename paths. After: the commit is red."""
    w = _World588a(tmp_path, monkeypatch)
    target = ".agent/runtime/memory/archive/viejo.py"
    (w.motor / ".agent" / "runtime" / "memory" / "archive").mkdir(parents=True)
    w.git(w.motor, "mv", "scripts/viejo.py", target)
    w.git(w.motor, "add", ".")
    w.git(w.motor, "commit", "-q", "-m", "renombrado sin recibo")
    sha = w.git(w.motor, "rev-parse", "HEAD")
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


def test_588a_q28_excepcion_exacta(tmp_path, monkeypatch) -> None:
    """q-28. Before: A is manually published with an exact declaration. During: read destination HEAD. After: one exception is emitted."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit(f"A {A_588A}")
    message_id = "f6eff0a7-839f-4140-8c35-d7c2305f7be7"
    reason = "publicacion manual autorizada"
    w.declara(f"{sha} {message_id} {reason}\n")
    rc, text, _ = w.corre()
    assert rc == 0
    assert f"EXCEPCION {sha} A {A_588A} (messageId {message_id}): {reason}" in text
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 1, 0)


@pytest.mark.parametrize("declaracion", ["doce", "comodin"], ids=["doce", "comodin"])
def test_588a_q29_sha_que_no_es_exacto(tmp_path, monkeypatch, declaracion) -> None:
    """q-29. Before: the declaration shortens or wildcards a SHA. During: validate the whole line. After: PS12 is not verifiable."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit(f"A {A_588A}")
    value = sha[:12] if declaracion == "doce" else f"{sha[:-1]}*"
    w.declara(f"{value} f6eff0a7-839f-4140-8c35-d7c2305f7be7 motivo\n")
    rc, text, _ = w.corre()
    assert rc == 3 and text.startswith("PS12 NO_VERIFICABLE: ")
    assert "linea 1" in text


@pytest.mark.parametrize(
    "declaracion, receipt",
    [
        ("{sha} hola motivo", False),
        ("{sha} f6eff0a7-839f-4140-8c35-d7c2305f7be7", False),
        ("{sha} f6eff0a7-839f-4140-8c35-d7c2305f7be7 motivo\nlinea mala", True),
    ],
    ids=["mensaje_sin_uuid", "sin_motivo", "sin_ningun_rojo"],
)
def test_588a_q30_linea_mal_formada(
    tmp_path, monkeypatch, declaracion, receipt
) -> None:
    """q-30. Before: declaration syntax is malformed. During: validate before classification. After: PS12 names its line."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    sha = w.commit(f"A {A_588A}")
    if receipt:
        w.recibo(sha, A_588A, "integrate", base)
    w.declara(declaracion.format(sha=sha) + "\n")
    rc, text, _ = w.corre()
    assert rc == 3 and text.startswith("PS12 NO_VERIFICABLE: ")
    assert f"linea {2 if receipt else 1}" in text


def test_588a_q31_comentario_y_linea_vacia(tmp_path, monkeypatch) -> None:
    """q-31. Before: comments and blank lines surround an exception. During: ignore both. After: the exception is counted."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit(f"A {A_588A}")
    message_id = "f6eff0a7-839f-4140-8c35-d7c2305f7be7"
    w.declara(f"# comentario\n\n{sha} {message_id} motivo\n")
    rc, text, _ = w.corre()
    assert rc == 0 and f"EXCEPCION {sha}" in text
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 1, 0)


def test_588a_q31_sha_fuera_del_rango(tmp_path, monkeypatch) -> None:
    """q-31. Before: a valid declaration names the base commit. During: match only the current range. After: no exception is used."""
    w = _World588a(tmp_path, monkeypatch)
    base = w.git(w.motor, "rev-parse", "HEAD")
    sha = w.commit(f"A {A_588A}")
    w.recibo(sha, A_588A, "integrate", base)
    w.declara(f"{base} f6eff0a7-839f-4140-8c35-d7c2305f7be7 base fuera del rango\n")
    rc, text, _ = w.corre()
    assert rc == 0 and not any(
        line.startswith("EXCEPCION ") for line in text.splitlines()
    )
    assert text.splitlines()[-1] == _resumen_588a(1, 1, 0, 0, 0)


def test_588a_q32_excepcion_de_otro_commit(tmp_path, monkeypatch) -> None:
    """q-32. Before: A and B are manual but only A is declared. During: classify each SHA. After: B remains red."""
    w = _World588a(tmp_path, monkeypatch)
    a = w.commit(f"A {A_588A}")
    b = w.commit(f"B {B_588A}")
    message_id = "f6eff0a7-839f-4140-8c35-d7c2305f7be7"
    w.declara(f"{a} {message_id} solo A\n")
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [b]
    assert f"EXCEPCION {a}" in text
    assert text.splitlines()[-1] == _resumen_588a(2, 0, 0, 1, 1)


@pytest.mark.parametrize(
    "commit_declaration", [False, True], ids=["no_esta_en_head", "lineas_de_mas"]
)
def test_588a_q33_excepcion_sin_commitear(
    tmp_path, monkeypatch, commit_declaration
) -> None:
    """q-33. Before: the declaration is only in the destination worktree. During: compare it with HEAD. After: it cannot suppress red."""
    w = _World588a(tmp_path, monkeypatch)
    sha = w.commit(f"A {A_588A}")
    message_id = "f6eff0a7-839f-4140-8c35-d7c2305f7be7"
    if commit_declaration:
        w.declara("# solo comentario\n", commit=True)
        path = w.destino / ".agent" / "collaboration" / "publicacion_sin_recibo.txt"
        path.write_bytes(
            f"# solo comentario\n{sha} {message_id} no cuenta\n".encode("ascii")
        )
    else:
        w.declara(f"{sha} {message_id} no cuenta\n", commit=False)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [sha]
    assert "NOTA:" in text and "no cuentan" in text
    assert text.splitlines()[-1] == _resumen_588a(1, 0, 0, 0, 1)


@pytest.mark.parametrize(
    "lower, upper",
    [("WOT-2026-088aa", "WOT-2026-088a"), ("WOT-2026-088a", "WOT-2026-088aa")],
    ids=["a_sobre_aa", "aa_sobre_a"],
)
def test_588a_q34_id_completo(tmp_path, monkeypatch, lower, upper) -> None:
    """q-34. Before: ticket IDs share a prefix. During: use complete identifiers. After: only the uncovered ticket is red."""
    w = _World588a(tmp_path, monkeypatch)
    first = w.commit(f"commit {lower}")
    second = w.commit(f"commit {upper}")
    w.recibo(second, upper, "attest", second)
    rc, text, _ = w.corre()
    assert rc == 1 and _rojos_588a(text) == [first]
    assert (
        f"ROJO {first} commit {lower} (ticket {lower})" in text
        and text.splitlines()[-1] == _resumen_588a(2, 1, 0, 0, 1)
    )


def test_588a_q35_salidas_en_el_mensaje(tmp_path, monkeypatch) -> None:
    """q-35. Before: ticketed and unticketed red commits coexist. During: render every remedy. After: both exact blocks are present."""
    w = _World588a(tmp_path, monkeypatch)
    ticketed = w.commit(f"A {A_588A}")
    unticketed = w.commit("regenera x")
    rc, text, _ = w.corre()
    destination = str(w.destino)
    expected = [
        f"ROJO {unticketed} regenera x (sin ticket en el asunto)",
        f"  emergencia, solo con el si del usuario: la linea {unticketed} <messageId> <motivo> en {destination}/.agent/collaboration/publicacion_sin_recibo.txt, commit en el destino y resume",
        f"ROJO {ticketed} A {A_588A} (ticket {A_588A})",
        f"  normal: registra las lentes sobre {ticketed} y, desde el arbol del motor, python scripts/flight/integrate_ticket.py --ticket {A_588A} --attest --candidate {ticketed} --project-root {destination} ; repite con resume",
        f"  emergencia, solo con el si del usuario: la linea {ticketed} <messageId> <motivo> en {destination}/.agent/collaboration/publicacion_sin_recibo.txt, commit en el destino y resume",
    ]
    assert rc == 1 and text.splitlines()[:-1] == expected
    assert text.splitlines()[-1] == _resumen_588a(2, 0, 0, 0, 2)


_DEFAULT_DELIVERY_TREE_069P = object()


class _World069p:
    """Before: a temporary git clone needs suite evidence and isolated PS steps.
    During: create two real commits, plant JSONL evidence, and run production PS paths.
    After: expose observations and evidence files for one 069p case.
    """

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        """Before: pytest provides a temporary root and monkeypatch fixture.
        During: remove inherited Git identity variables and patch only unrelated PS steps.
        After: retain a clean two-commit clone and its current state metadata.
        """
        for name in list(os.environ):
            if name.startswith("GIT_") and name != "GIT_CEILING_DIRECTORIES":
                monkeypatch.delenv(name, raising=False)
        self.tmp_path = tmp_path
        self.root = _init_repo(tmp_path / "clon")
        self.viejo = _git(self.root, "rev-parse", "HEAD")
        (self.root / ".gitignore").write_text(".agent/runtime/\n", encoding="ascii")
        _git(self.root, "add", ".gitignore")
        _git(
            self.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "second",
        )
        self.sha = _git(self.root, "rev-parse", "HEAD")
        self._patch(monkeypatch)

    def _patch(self, monkeypatch) -> None:
        """Before: PS6b is the only production subject.
        During: leave Git commands real and replace unrelated checks with green observations.
        After: _step_commands reaches PS6b and PS6c without suite execution.
        """
        for name in (
            "_ps0a_observation",
            "_run_precommit_prepush",
            "_cold_imports",
            "_run_prepush_6p",
            "_ps6a_observation",
            "_ps10_observation",
            "_ps12_observation",
            "_ps13_observation",
            "_ps2_pre_observation",
            "_destino_clean_preflight",
            "_ps3_observation",
            "_ps11_observation",
        ):
            monkeypatch.setattr(check_presuite, name, lambda *args: (0, "ok", 0.0))
        monkeypatch.setattr(
            check_presuite, "_ps0b_observations", lambda *args: (0, "ok")
        )
        real_run = check_presuite._run

        def fake_run(argv, cwd):
            if argv and argv[0] == "git":
                return real_run(argv, cwd)
            return 0, "ok", 0.0

        monkeypatch.setattr(check_presuite, "_run", fake_run)
        monkeypatch.setattr(
            check_presuite,
            "_receipt_verify",
            lambda *args, **kwargs: type("R", (), {"ok": True, "reason": "ok"})(),
        )
        monkeypatch.setattr(
            check_presuite,
            "_load_script",
            lambda *args: type(
                "A",
                (),
                {
                    "ticket_window_gitleaks_gate": staticmethod(
                        lambda *args: type("D", (), {"allowed": True, "reason": "ok"})()
                    )
                },
            )(),
        )

    def sello(
        self,
        sha: str | None = None,
        code: int = 1,
        failed: int = 1,
        errors: int = 0,
        **changes,
    ):
        """Before: a suite seal needs the complete PS6b metadata.
        During: build canonical evidence and apply requested field changes or removals.
        After: return a JSON-compatible last-run stamp.
        """
        value = _record_422b(sha or self.sha, code, failed, errors)
        value.update(
            {
                "xdist": {"enabled": True, "dist": "loadfile"},
                "stamp_scope": "revalidated_at_window_close",
                "stamp_tree_dirty": False,
            }
        )
        value.update(changes.pop("changes", {}))
        for key in changes.pop("remove", ()):
            value.pop(key, None)
        value.update(changes)
        return value

    def fila(self, sello, **changes):
        """Before: a stamp is the source of one history row.
        During: copy only the nine row keys and apply row-specific changes.
        After: return a realistic run_history.jsonl object without stamp-only fields.
        """
        keys = (
            "status",
            "level",
            "args_mode",
            "exit_code",
            "tested_commit_sha",
            "started_at",
            "finished_at",
            "failed_test_ids",
            "xdist",
        )
        row = {key: sello[key] for key in keys if key in sello}
        row.update(changes)
        return row

    def planta(
        self, nombre: str, sello, filas="default", log: str | bytes | None = "normal"
    ) -> Path:
        """Before: a source name and evidence records are selected.
        During: write last-run.json, run_history.jsonl, and last-run.log on disk.
        After: return the planted source root.
        """
        root = self.tmp_path / nombre
        row = self.fila(sello)
        if filas == "default":
            filas = [row]
        if log == "normal":
            log = "SKIPPED x\n1 failed, 3 passed in 1.00s\n"
        _tree_422b(root, stamp=sello, rows=filas, log=log)
        return root

    def muta_069p(self, kind, stamp, base_row):
        """Before: a canonical stamp and row are available.
        During: apply one p03 field mutation while preserving the requested row shape.
        After: return the on-disk stamp changes and its history row.
        """
        row_changes = {}
        if kind == "exit_ausente":
            stamp.pop("exit_code")
        elif kind.startswith("exit_"):
            value = {"exit_cadena": "1", "exit_true": True}[kind]
            stamp["exit_code"] = value
            row_changes["exit_code"] = value
        elif kind == "xdist_ausente":
            stamp.pop("xdist")
        elif kind in {"enabled_cadena", "dist_load"}:
            enabled = "true" if kind == "enabled_cadena" else True
            dist = "loadfile" if kind == "enabled_cadena" else "load"
            stamp["xdist"] = {"enabled": enabled, "dist": dist}
            row_changes["xdist"] = stamp["xdist"]
        elif kind == "level_unit":
            stamp["level"] = "unit"
            row_changes["level"] = "unit"
        elif kind.endswith("_ausente"):
            stamp.pop(
                "failed_test_ids" if kind.startswith("failed") else "error_test_ids"
            )
        elif kind.endswith("_no_lista"):
            stamp[
                "failed_test_ids" if kind.startswith("failed") else "error_test_ids"
            ] = "x"
        row = dict(base_row, **row_changes)
        if kind == "exit_ausente":
            row.pop("exit_code", None)
        return stamp, row

    def history_069p(self, kind, stamp, row):
        """Before: a red stamp and its matching row are available.
        During: compose the exact history variation for p05.
        After: return a list, bytes, or absent-history marker.
        """
        if kind == "historial_vivo":
            serial_other = self.fila(
                self.sello(sha=self.viejo, code=1),
                xdist={"enabled": False, "dist": None},
                started_at="other-start",
                finished_at="other-finish",
            )
            serial_green = self.fila(
                self.sello(code=0, failed=0),
                xdist={"enabled": False, "dist": None},
                started_at="green-start",
                finished_at="green-finish",
            )
            focal = self.fila(
                stamp, level="unit", xdist={"enabled": False, "dist": None}
            )
            return [serial_other, serial_green, focal, row]
        if kind == "hist_ausente":
            return None
        if kind in {"linea_corrupta", "linea_no_objeto"}:
            suffix = b"{mal\n" if kind == "linea_corrupta" else b"[1]\n"
            return (json.dumps(row) + "\n").encode("ascii") + suffix
        if kind in {"ninguna_casa", "dos_casan"}:
            return (
                [dict(row, started_at="other")]
                if kind == "ninguna_casa"
                else [row, dict(row)]
            )
        if kind in {"casa_en_serie", "casa_otro_exit"}:
            return (
                [dict(row, xdist={"enabled": False, "dist": None})]
                if kind == "casa_en_serie"
                else [dict(row, exit_code=2)]
            )
        serial = dict(row, started_at="serial-start", finished_at="serial-finish")
        if kind == "serie_roja":
            serial.update(xdist={"enabled": False, "dist": None}, exit_code=1)
        elif kind == "serie_exit_nulo":
            serial.update(xdist={"enabled": False, "dist": None}, exit_code=None)
        else:
            serial.update(xdist=None, exit_code=1)
        return [serial, row]

    def sources_069p(self, kind):
        """Before: a p07 source-order case is selected.
        During: create green, serial, ancestor, excusable, and corrupt source specifications.
        After: return source specifications in the exact case order.
        """
        specs = []
        for index, name in enumerate(kind.split("_")):
            if name == "verde":
                corrupt_history = kind == "verde_exc_verde_hist_corrupto" and index == 2
                specs.append(
                    (
                        f"s{index}",
                        self.sello(
                            code=0,
                            failed=0,
                            xdist={"enabled": False, "dist": None},
                        ),
                        b"{mal\n" if corrupt_history else None,
                        "normal",
                    )
                )
            elif name == "exc":
                specs.append(("clon", self.sello(), None, "normal"))
            elif name == "serie":
                specs.append(
                    (
                        f"s{index}",
                        self.sello(xdist={"enabled": False, "dist": None}, failed=3),
                        None,
                        "normal",
                    )
                )
            elif name == "ancestro":
                specs.append(
                    (
                        f"s{index}",
                        self.sello(
                            sha=self.viejo, xdist={"enabled": False, "dist": None}
                        ),
                        None,
                        "normal",
                    )
                )
        if kind == "verde_exc_sello_corrupto":
            specs.append(("s9", b"{mal", None, "normal"))
        elif kind == "verde_exc_otro_hist_corrupto":
            specs.append(
                (
                    "s9",
                    self.sello(
                        sha=self.viejo,
                        code=0,
                        failed=0,
                        xdist={"enabled": False, "dist": None},
                    ),
                    b"{mal",
                    "normal",
                )
            )
        return specs

    def corre(
        self,
        fuentes,
        repo: str = "motor",
        delivery_tree=_DEFAULT_DELIVERY_TREE_069P,
        motor_root: Path | None = None,
    ):
        """Before: planted source roots and a PS repository are available.
        During: build state in canonical key order and call _step_commands in production shape.
        After: return all step observations, including PS6b and PS6c.
        """
        roots = [self.tmp_path / name for name in fuentes]
        state = {
            "sha_by_repo": {"motor": self.sha},
            "ps6b_sources": [str(root) for root in roots],
        }
        if delivery_tree is _DEFAULT_DELIVERY_TREE_069P:
            state["delivery_tree"] = {"motor": str(self.root)}
        elif delivery_tree is not None:
            state["delivery_tree"] = delivery_tree
        root = self.root if repo == "motor" else self.tmp_path / "destino"
        root.mkdir(parents=True, exist_ok=True)
        return check_presuite._step_commands(
            repo, root, motor_root or self.root, self.sha, state=state
        )


def _check_069p(observations, caso: str, texto: str, pasa: bool) -> None:
    """Before: production observations and an exact expected PS6b text are available.
    During: compare both PS6b and PS6c result pairs with case-specific diagnostics.
    After: accept only the requested pass or blocking verdict.
    """
    assert observations["PS6b"][:2] == (1, texto), (
        f"{caso} PS6b: visto={observations['PS6b'][:2]!r}"
    )
    expected = (0, texto) if pasa else (1, "rojo conocido bloquea S")
    assert observations["PS6c"][:2] == expected, (
        f"{caso} PS6c: visto={observations['PS6c'][:2]!r}"
    )


def _expected_069p(kind: str, sha: str, count: int = 1) -> str:
    """Before: a case names one expected PS6b outcome.
    During: render the exact stable text used by the production verdict.
    After: return the expected text for the case.
    """
    if kind == "exc":
        return (
            f"rojo en paralelo del mismo SHA sha={sha} tests={count}: sellar en serie"
        )
    if kind == "nover":
        return "PS6b FAIL (repo=motor): fila can\u00f3nica no verde"
    if kind == "canonical":
        return "PS6b FAIL (repo=motor): last-run no es corrida can\u00f3nica"
    if kind == "unreadable":
        return "PS6b FAIL (repo=motor): fuente ilegible: "
    return f"rojo conocido no resuelto (repo=motor): {count} tests"


@pytest.mark.parametrize(
    "case", ["motor", "destino", "serie"], ids=["motor", "destino", "serie"]
)
def test_069p_p01(tmp_path: Path, monkeypatch, case: str) -> None:
    """Before: one same-clone parallel red is planted. During: run PS6b and PS6c through _step_commands. After: only the parallel case passes PS6c."""
    world = _World069p(tmp_path, monkeypatch)
    serial = case == "serie"
    base = world.sello()
    stamp = world.sello(xdist={"enabled": False, "dist": None}) if serial else base
    world.planta("clon", stamp, [world.fila(stamp)] if serial else "default")
    observations = world.corre(["clon"], "motor" if case == "serie" else case)
    _check_069p(
        observations,
        f"p-01[{case}]",
        _expected_069p("red" if serial else "exc", world.sha),
        not serial,
    )


@pytest.mark.parametrize(
    "kind",
    [
        "puntos",
        "otro_clon",
        "arbol_a_raiz_b",
        "raiz_a_arbol_b",
        "sin_arbol",
        "sin_motor",
        "no_cadena",
        "relativa",
    ],
    ids=[
        "puntos",
        "otro_clon",
        "arbol_a_raiz_b",
        "raiz_a_arbol_b",
        "sin_arbol",
        "sin_motor",
        "no_cadena",
        "relativa",
    ],
)
def test_069p_p02(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: clone identity metadata varies. During: run the real PS6b source traversal. After: only resolved absolute same-clone paths pass."""
    world = _World069p(tmp_path, monkeypatch)
    world.planta("clon", world.sello())
    delivery = {"motor": str(world.root)}
    motor_root = world.root
    sources = ["clon"]
    if kind == "puntos":
        (tmp_path / "x").mkdir()
        delivery = {"motor": str(tmp_path / "x" / ".." / "clon")}
    elif kind == "otro_clon":
        other = tmp_path / "other"
        shutil.copytree(world.root, other)
        sources = ["other"]
    elif kind == "arbol_a_raiz_b":
        other = tmp_path / "other"
        shutil.copytree(world.root, other)
        motor_root = other
    elif kind == "raiz_a_arbol_b":
        other = tmp_path / "other"
        shutil.copytree(world.root, other)
        delivery = {"motor": str(other)}
    elif kind == "sin_arbol":
        delivery = None
    elif kind == "sin_motor":
        delivery = {}
    elif kind == "no_cadena":
        delivery = {"motor": 7}
    elif kind == "relativa":
        delivery = {"motor": "clon"}
        monkeypatch.chdir(tmp_path)
    observations = world.corre(sources, delivery_tree=delivery, motor_root=motor_root)
    _check_069p(
        observations,
        f"p-02[{kind}]",
        _expected_069p("exc" if kind == "puntos" else "red", world.sha),
        kind == "puntos",
    )


@pytest.mark.parametrize(
    "kind",
    [
        "fallos",
        "errores",
        "fugas",
        "exit_ausente",
        "exit_cadena",
        "exit_true",
        "xdist_ausente",
        "enabled_cadena",
        "dist_load",
        "level_unit",
        "failed_ausente",
        "failed_no_lista",
        "error_ausente",
        "error_no_lista",
    ],
    ids=[
        "fallos",
        "errores",
        "fugas",
        "exit_ausente",
        "exit_cadena",
        "exit_true",
        "xdist_ausente",
        "enabled_cadena",
        "dist_load",
        "level_unit",
        "failed_ausente",
        "failed_no_lista",
        "error_ausente",
        "error_no_lista",
    ],
)
def test_069p_p03(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: one seal field or row field is altered on disk. During: execute the full PS6b route. After: canonical parallel shape is required."""
    world = _World069p(tmp_path, monkeypatch)
    base_stamp = world.sello(
        failed=0 if kind in {"fugas", "errores"} else 1,
        errors=2 if kind == "errores" else 0,
    )
    stamp, row = world.muta_069p(kind, dict(base_stamp), world.fila(base_stamp))
    world.planta("clon", stamp, [row])
    observations = world.corre(["clon"])
    if kind in {"fallos", "errores", "fugas"}:
        _check_069p(
            observations,
            f"p-03[{kind}]",
            _expected_069p(
                "exc",
                world.sha,
                2 if kind == "errores" else 1 if kind == "fallos" else 0,
            ),
            True,
        )
    elif kind in {"exit_ausente", "exit_cadena"}:
        _check_069p(
            observations, f"p-03[{kind}]", _expected_069p("nover", world.sha), False
        )
    elif kind == "level_unit":
        _check_069p(
            observations, f"p-03[{kind}]", _expected_069p("canonical", world.sha), False
        )
    elif kind in {
        "failed_ausente",
        "failed_no_lista",
        "error_ausente",
        "error_no_lista",
        "xdist_ausente",
        "enabled_cadena",
        "dist_load",
        "exit_ausente",
        "exit_cadena",
        "exit_true",
    }:
        _check_069p(
            observations, f"p-03[{kind}]", _expected_069p("red", world.sha), False
        )


@pytest.mark.parametrize(
    "kind",
    [
        "audit_ausentes",
        "audit_null",
        "scope_otro",
        "scope_ausente",
        "dirty_true",
        "dirty_null",
        "dirty_ausente",
        "invalidada",
        "check_error",
    ],
    ids=[
        "audit_ausentes",
        "audit_null",
        "scope_otro",
        "scope_ausente",
        "dirty_true",
        "dirty_null",
        "dirty_ausente",
        "invalidada",
        "check_error",
    ],
)
def test_069p_p04(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: the revalidation window fields are changed on disk. During: run production PS6b. After: only absent or null audit fields remain valid."""
    world = _World069p(tmp_path, monkeypatch)
    changes = {}
    remove = []
    if kind == "scope_otro":
        changes["stamp_scope"] = "provisional_at_run_start"
    if kind == "scope_ausente":
        remove.append("stamp_scope")
    if kind == "dirty_true":
        changes["stamp_tree_dirty"] = True
    if kind == "dirty_null":
        changes["stamp_tree_dirty"] = None
    if kind == "dirty_ausente":
        remove.append("stamp_tree_dirty")
    if kind == "invalidada":
        changes["audit_window_invalidated"] = "x"
    if kind == "check_error":
        changes["audit_window_check_error"] = "x"
    if kind == "audit_null":
        changes["audit_window_invalidated"] = None
        changes["audit_window_check_error"] = None
    stamp = world.sello(changes=changes, remove=remove)
    world.planta("clon", stamp)
    observations = world.corre(["clon"])
    _check_069p(
        observations,
        f"p-04[{kind}]",
        _expected_069p(
            "exc" if kind in {"audit_ausentes", "audit_null"} else "red", world.sha
        ),
        kind in {"audit_ausentes", "audit_null"},
    )


@pytest.mark.parametrize(
    "kind",
    [
        "historial_vivo",
        "hist_ausente",
        "linea_corrupta",
        "linea_no_objeto",
        "ninguna_casa",
        "dos_casan",
        "casa_en_serie",
        "casa_otro_exit",
        "serie_roja",
        "serie_exit_nulo",
        "serie_xdist_nulo",
    ],
    ids=[
        "historial_vivo",
        "hist_ausente",
        "linea_corrupta",
        "linea_no_objeto",
        "ninguna_casa",
        "dos_casan",
        "casa_en_serie",
        "casa_otro_exit",
        "serie_roja",
        "serie_exit_nulo",
        "serie_xdist_nulo",
    ],
)
def test_069p_p05(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: green and red sources are planted with realistic history rows. During: sweep through _step_commands. After: only valid parallel history is excusable."""
    world = _World069p(tmp_path, monkeypatch)
    world.planta(
        "verde",
        world.sello(code=0, failed=0, xdist={"enabled": False, "dist": None}),
    )
    stamp = world.sello(failed=1)
    row = world.fila(stamp)
    filas = world.history_069p(kind, stamp, row)
    world.planta("clon", stamp, filas)
    observations = world.corre(["verde", "clon"])
    _check_069p(
        observations,
        f"p-05[{kind}]",
        _expected_069p("exc" if kind == "historial_vivo" else "red", world.sha),
        kind == "historial_vivo",
    )


@pytest.mark.parametrize(
    "kind",
    ["limpio", "sin_seguir", "modificado", "commit_posterior"],
    ids=["limpio", "sin_seguir", "modificado", "commit_posterior"],
)
def test_069p_p06(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: the clone is clean when evidence is planted. During: mutate HEAD or porcelain before PS6b. After: only unchanged clean state passes."""
    world = _World069p(tmp_path, monkeypatch)
    stamp = world.sello()
    world.planta("clon", stamp)
    if kind == "sin_seguir":
        (world.root / "new.txt").write_text("new\n", encoding="ascii")
    if kind == "modificado":
        (world.root / "file.txt").write_text("changed\n", encoding="ascii")
    if kind == "commit_posterior":
        (world.root / "file.txt").write_text("later\n", encoding="ascii")
        _git(world.root, "add", "file.txt")
        _git(
            world.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "later",
        )
    observations = world.corre(["clon"])
    _check_069p(
        observations,
        f"p-06[{kind}]",
        _expected_069p("exc" if kind == "limpio" else "red", world.sha),
        kind == "limpio",
    )


@pytest.mark.parametrize(
    "kind",
    [
        "verde_exc",
        "ancestro_exc",
        "exc_verde",
        "exc",
        "verde_exc_verde_hist_corrupto",
        "serie_exc",
        "exc_serie",
        "verde_serie_exc",
        "verde_exc_serie",
        "verde_exc_sello_corrupto",
        "verde_exc_otro_hist_corrupto",
    ],
    ids=[
        "verde_exc",
        "ancestro_exc",
        "exc_verde",
        "exc",
        "verde_exc_verde_hist_corrupto",
        "serie_exc",
        "exc_serie",
        "verde_serie_exc",
        "verde_exc_serie",
        "verde_exc_sello_corrupto",
        "verde_exc_otro_hist_corrupto",
    ],
)
def test_069p_p07(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: several sources combine green, ancestor, excusable, red, and corrupt evidence. During: execute the full ordered sweep. After: unsafe red or unreadable evidence cannot be hidden."""
    world = _World069p(tmp_path, monkeypatch)
    specs = world.sources_069p(kind)
    for name, stamp, rows, log in specs:
        if isinstance(stamp, bytes):
            _tree_422b(tmp_path / name, stamp=stamp, rows=None, log=log)
        elif rows is None:
            world.planta(name, stamp, log=log)
        else:
            world.planta(name, stamp, rows, log)
    result = world.corre(
        [name for name, _, _, _ in specs], delivery_tree={"motor": str(world.root)}
    )
    if "serie" in kind:
        _check_069p(result, f"p-07[{kind}]", _expected_069p("red", world.sha, 3), False)
    elif kind in {"verde_exc_sello_corrupto", "verde_exc_otro_hist_corrupto"}:
        filename = (
            "last-run.json" if kind.endswith("sello_corrupto") else "run_history.jsonl"
        )
        unreadable = (
            f"PS6b FAIL (repo=motor): fuente ilegible: {tmp_path / 's9'} ({filename})"
        )
        _check_069p(result, f"p-07[{kind}]", unreadable, False)
    else:
        _check_069p(result, f"p-07[{kind}]", _expected_069p("exc", world.sha), True)


@pytest.mark.parametrize("case", ["informe"], ids=["informe"])
def test_069p_p08(tmp_path: Path, monkeypatch, case: str, capsys) -> None:
    """Before: run_ps must publish a two-test excusable red. During: inspect steps and exact evidence logs. After: PS6b fails while PS6c is green with full text."""
    world = _World069p(tmp_path, monkeypatch)
    stamp = world.sello(failed=1, errors=1)
    world.planta("clon", stamp)
    missing = tmp_path / "missing"
    state = {
        "sha_by_repo": {"motor": world.sha},
        "delivery_tree": {"motor": str(world.root)},
        "ps6b_sources": [str(world.root), str(missing)],
    }
    evidence = tmp_path / "evidence"
    check_presuite.run_ps("motor", world.root, world.root, world.sha, evidence, state)
    output = capsys.readouterr().out
    text = _expected_069p("exc", world.sha, 2)
    assert "STEP PS6b: FAIL " in output and "STEP PS6c: GREEN " in output, (
        "p-08[informe] pasos: visto=" + repr(output)
    )
    text += " fuentes no evaluables=1"
    assert (evidence / "PS6b.log").read_text(encoding="utf-8") == text, (
        "p-08[informe] PS6b.log: visto="
        + repr((evidence / "PS6b.log").read_text(encoding="utf-8"))
    )
    assert text in (evidence / "PS6c.log").read_text(encoding="utf-8"), (
        "p-08[informe] PS6c.log: visto="
        + repr((evidence / "PS6c.log").read_text(encoding="utf-8"))
    )


@pytest.mark.parametrize(
    "kind",
    [
        "log_real",
        "log_ajeno",
        "log_ausente_verde",
        "log_ausente_unica",
        "dos_no_evaluables",
    ],
    ids=[
        "log_real",
        "log_ajeno",
        "log_ausente_verde",
        "log_ausente_unica",
        "dos_no_evaluables",
    ],
)
def test_069p_p09(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: logs may be normal, unrelated, or absent. During: run the PS6b route and sweep. After: log content never excuses a sole unevaluable red."""
    world = _World069p(tmp_path, monkeypatch)
    stamp = world.sello()
    log = (
        "FAILED other.py::z - AssertionError\n"
        if kind == "log_ajeno"
        else (
            None
            if kind in {"log_ausente_verde", "log_ausente_unica", "dos_no_evaluables"}
            else "SKIPPED x\n1 failed, 3 passed in 1.00s\n"
        )
    )
    world.planta("clon", stamp, log=log)
    if kind == "log_ausente_verde":
        world.planta(
            "verde",
            world.sello(code=0, failed=0, xdist={"enabled": False, "dist": None}),
        )
    if kind == "dos_no_evaluables":
        world.planta("verde", world.sello(code=0, failed=0, level="unit"), log="normal")
    result = world.corre(
        ["clon", "verde"]
        if kind == "log_ausente_verde"
        else ["clon", "verde"]
        if kind == "dos_no_evaluables"
        else ["clon"]
    )
    expected = _expected_069p(
        "exc" if kind not in {"log_ausente_unica", "dos_no_evaluables"} else "red",
        world.sha,
    )
    if kind == "log_ausente_verde":
        expected += " fuentes no evaluables=1"
    _check_069p(
        result,
        f"p-09[{kind}]",
        expected,
        kind not in {"log_ausente_unica", "dos_no_evaluables"},
    )


@pytest.mark.parametrize("kind", ["serie", "no_ancestro"], ids=["serie", "no_ancestro"])
def test_069p_p10(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: a serial current red or non-ancestor red is planted in a real clone. During: execute PS6b and PS6c. After: both block."""
    world = _World069p(tmp_path, monkeypatch)
    if kind == "serie":
        stamp = world.sello(xdist={"enabled": False, "dist": None})
    else:
        (world.root / "future.txt").write_text("future\n", encoding="ascii")
        _git(world.root, "add", "future.txt")
        _git(
            world.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "future",
        )
        future = _git(world.root, "rev-parse", "HEAD")
        stamp = world.sello(sha=future, xdist={"enabled": False, "dist": None})
        _git(world.root, "reset", "--hard", world.sha)
    world.planta("clon", stamp)
    result = world.corre(["clon"])
    _check_069p(result, f"p-10[{kind}]", _expected_069p("red", world.sha), False)


_CORREDOR_074F = """from pathlib import Path
from types import SimpleNamespace
import time

RUTA = Path(__file__).resolve()

def _load_shard_acceptance_registry(path=None):
    CUERPO_074F
    return SimpleNamespace(mode="loadfile", processes=3), "ok", RUTA
"""


class _World074f:
    """Before: a temporary copied motor tree is needed for PS13 registry checks.
    During: copy the real runner inputs and create realistic acceptance artifacts.
    After: expose the isolated tree, SHA, and registry builders for 074f cases.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Before: tmp_path is disposable and the process environment may be dirty.
        During: remove routing and bytecode controls, then copy the real tree inputs.
        After: provide an arbol without a virtual environment and a fixed test SHA.
        """
        for name in (
            "AGENT_PROJECT_ROOT",
            "PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY",
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONPYCACHEPREFIX",
        ):
            monkeypatch.delenv(name, raising=False)
        self.root = tmp_path / "arbol"
        self.sha = "a" * 40
        shutil.copytree(
            ROOT / "scripts",
            self.root / "scripts",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for name in ("runtime", "bus"):
            shutil.copytree(
                ROOT / name,
                self.root / name,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        shutil.copyfile(ROOT / "pytest.ini", self.root / "pytest.ini")
        (self.root / "tests").mkdir()
        shutil.copy2(
            ROOT / "tests" / "conftest.py", self.root / "tests" / "conftest.py"
        )
        shutil.copy2(ROOT / "pyproject.toml", self.root / "pyproject.toml")

    def copia_074f(self, destination: Path) -> Path:
        """Before: this world already contains the canonical copied tree.
        During: copy that tree to a second location without creating another world.
        After: return the second tree path with identical guarded files.
        """
        shutil.copytree(
            self.root,
            destination,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        return destination

    def _huellas_074f(self) -> dict[str, str]:
        """Before: the tree is copied. During: read what the registry depends on.
        After: return the six fingerprints that its own runner would compute.
        """
        import importlib.metadata

        from scripts.parallel_contract import decisive_fingerprint

        files = ("tests/conftest.py", "pytest.ini")
        return {
            **{
                f: hashlib.sha256((self.root / f).read_bytes()).hexdigest()
                for f in files
            },
            "parallel_contract": decisive_fingerprint(self.root),
            "pytest_version": importlib.metadata.version("pytest"),
            "pytest_xdist_version": importlib.metadata.version("pytest-xdist"),
            "python_version": ".".join(str(n) for n in sys.version_info[:3]),
        }

    def _trial_074f(
        self, sha: str, parallel: bool, processes: int
    ) -> dict[str, object]:
        """Before: one side of a measured acceptance trial needs stable fields.
        During: render matching serial or loadfile measurements with real fingerprints.
        After: return a comparison-ready measurement for the copied tree.
        """
        nodeids = ["tests/test_x.py::test_x"]
        suite = check_presuite._load_script(
            ROOT, "scripts/suite_shard_plan.py", "suite_shard_plan_074f"
        )
        return {
            "tested_commit_sha": sha,
            "interpreter_kind": "venv-local",
            "status": "finished",
            "exit_code": 0,
            "passed": 1,
            "skipped": 0,
            "failed_count": 0,
            "errors": 0,
            "huellas": self._huellas_074f(),
            "collection_hash": suite.collection_hash(nodeids),
            "nodeids": nodeids,
            "statuses": {nodeids[0]: "passed"},
            "xdist": {
                "requested": parallel,
                "requested_value": str(processes) if parallel else None,
                "enabled": parallel,
                "workers": processes if parallel else None,
                "dist": "loadfile" if parallel else "serial",
            },
        }

    def registro_074f(self, path: Path, processes: int) -> Path:
        """Before: path names the acceptance registry and processes its lane size.
        During: write three hashed, matching serial/parallel trial artifacts.
        After: return the absolute registry path accepted by the real loader.
        """
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        trials = []
        for number in (1, 2, 3):
            artifact = {
                "serie": self._trial_074f(f"sha-{number}", False, processes),
                "paralelo": self._trial_074f(f"sha-{number}", True, processes),
                "fugas": [],
            }
            data = json.dumps(artifact, sort_keys=True).encode("utf-8")
            trial_path = path.parent / f"ensayo-{number}.json"
            trial_path.write_bytes(data)
            trials.append(
                {
                    "id": f"ensayo-{number}",
                    "ruta": trial_path.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        payload = {
            "schema_version": 1,
            "protocol": "aligerado",
            "status": "accepted",
            "guarantees": {
                "parallel_pass_repeated": {"passed": True, "runs": 2},
                "serial_closing_suite": {"passed": True},
                "collection_hash_matches_serial": {"passed": True},
                "per_test_comparison": {"passed": True},
                "worker_state_leak_detector": {"passed": True},
                "worker_session_tmp_isolation": {
                    "passed": True,
                    "evidence": "tests/conftest.py::ProjectTmpPathFactory",
                },
            },
            "parallel_lane": ["tests/test_x.py"],
            "modo": "loadfile",
            "procesos": processes,
            "lista_serie": [],
            "huellas": {
                **self._huellas_074f(),
                "lista_serie": hashlib.sha256(b"[]").hexdigest(),
            },
            "medido_en": {"sha": "d3dd4e417913", "fecha": "2026-12-22"},
            "ensayos": trials,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


@pytest.mark.parametrize(
    "kind", ["variable", "por_defecto"], ids=["variable", "por_defecto"]
)
def test_074f_f01(tmp_path: Path, monkeypatch, kind: str) -> None:
    """Before: a copied tree has a valid loadfile registry and no rehearsal.
    During: observe PS13 through the real child registry loader for both locations.
    After: PS13 returns the registry worker count and exact seal command.
    """
    world = _World074f(tmp_path, monkeypatch)
    processes = 3 if kind == "variable" else 6
    path = (
        tmp_path / "acta con espacio" / "registro.json"
        if kind == "variable"
        else world.root / ".agent" / "config" / "shard_acceptance_registry.json"
    )
    world.registro_074f(path, processes)
    if kind == "variable":
        monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(path))
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    identifier = f"f-01[{kind}]"
    assert rc == 0, f"{identifier} rc: visto={(rc, text)!r}"
    assert str(path) in text.splitlines()[0], f"{identifier} registro: visto={text!r}"
    interpreter = f'"{sys.executable}"' if " " in sys.executable else sys.executable
    quoted = f'"{path}"' if " " in str(path) else str(path)
    expected = [
        f"cd {world.root}",
        f"{interpreter} scripts/run_pytest_safe.py --level all --xdist-workers {processes} --shard-acceptance-registry {quoted}",
    ]
    assert text.splitlines()[-2:] == expected, (
        f"{identifier} orden: visto={text.splitlines()[-2:]!r}"
    )


@pytest.mark.parametrize(
    ("kind", "with_rehearsal"),
    [
        ("ausente", True),
        ("roto", True),
        ("huella", True),
        ("sin_modo", True),
        ("ausente", False),
        ("roto", False),
        ("huella", False),
        ("sin_modo", False),
    ],
    ids=[
        "ausente_con",
        "roto_con",
        "huella_con",
        "sin_modo_con",
        "ausente_sin",
        "roto_sin",
        "huella_sin",
        "sin_modo_sin",
    ],
)
def test_074f_f02(tmp_path: Path, monkeypatch, kind: str, with_rehearsal: bool) -> None:
    """Before: a registry is made absent, corrupt, stale, or structurally incomplete.
    During: optionally provide one green rehearsal and ask PS13 for its observation.
    After: invalid registries preserve the old rehearsal result and append one reason.
    """
    world = _World074f(tmp_path, monkeypatch)
    path = tmp_path / "registro.json"
    if kind != "ausente":
        world.registro_074f(path, 3)
    monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(path))
    if kind == "roto":
        path.write_text("{", encoding="utf-8")
    elif kind == "huella":
        with (world.root / "tests" / "conftest.py").open(
            "a", encoding="utf-8"
        ) as handle:
            handle.write("\n# 074f\n")
    elif kind == "sin_modo":
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("modo")
        path.write_text(json.dumps(payload), encoding="utf-8")
    if with_rehearsal:
        run_dir = _370q_measurement(world.root, world.sha)
        _370q_patch_fake_collection(monkeypatch, ["tests/test_a.py::test_a"])
    identifier = f"f-02[{kind}_{'con' if with_rehearsal else 'sin'}]"
    expected_reason = {
        "ausente": "ausente",
        "roto": "ilegible (",
        "huella": "invalido (huella divergente: tests/conftest.py)",
        "sin_modo": "modo None",
    }[kind]
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    assert rc == (0 if with_rehearsal else 1), f"{identifier} rc: visto={(rc, text)!r}"
    if with_rehearsal:
        expected = f"GREEN: ensayo {run_dir.name}; pruebas=1"
        assert text.startswith(expected), f"{identifier} ensayo: visto={text!r}"
    else:
        reason = text.splitlines()[-1]
        assert reason.startswith(
            f"registro de aceptacion no vigente: {expected_reason}"
        ), f"{identifier} motivo: visto={reason!r}"
        rehearsal = check_presuite._ps13_rehearsal_observation(
            world.root, ROOT, world.sha, None
        )
        assert (
            text.rsplit("\nregistro de aceptacion no vigente: ", 1)[0] == rehearsal[1]
        ), f"{identifier} texto: visto={text!r}"


def test_074f_f03(tmp_path: Path, monkeypatch) -> None:
    """Before: two copied trees have valid registries and one is then changed.
    During: point AGENT_PROJECT_ROOT at the untouched tree while sealing the changed one.
    After: the sealed tree fails closed and the other tree remains green.
    """
    world = _World074f(tmp_path, monkeypatch)
    other_root = world.copia_074f(tmp_path / "otro-arbol")
    registry = world.registro_074f(tmp_path / "registro.json", 3)
    monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(registry))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(other_root))
    with (world.root / "tests" / "conftest.py").open("a", encoding="utf-8") as handle:
        handle.write("\n# changed\n")
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    assert rc == 1, f"f-03 rc: visto={(rc, text)!r}"
    rc, text, _ = check_presuite._ps13_observation(other_root, ROOT, world.sha, None)
    assert rc == 0, f"f-03 control: visto={(rc, text)!r}"


@pytest.mark.parametrize(
    "variant", ["lanza", "vence", "otra"], ids=["lanza", "vence", "otra"]
)
def test_074f_f04(tmp_path: Path, monkeypatch, variant: str) -> None:
    """Before: the copied runner is replaced by each malformed probe response.
    During: ask PS13 with no rehearsal and restore a valid toy response afterward.
    After: every unknown, timeout, or exception response requires the rehearsal.
    """
    world = _World074f(tmp_path, monkeypatch)
    path = world.registro_074f(world.root / "registro.json", 3)
    monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(path))
    responses = {
        "lanza": [("lanza", "raise RuntimeError('lanza')")],
        "vence": [("vence", "time.sleep(20)")],
        "otra": [
            ("texto", "print('hola')"),
            ("calla", "raise SystemExit(0)"),
            (
                "bool",
                "return SimpleNamespace(mode='loadfile', processes=True), 'ok', RUTA",
            ),
            (
                "relativa",
                "return SimpleNamespace(mode='loadfile', processes=3), 'ok', Path('r.json')",
            ),
            (
                "otro_arbol",
                "globals()['__file__'] = str(Path.cwd().parent / 'otro' / 'run_pytest_safe.py')",
            ),
            (
                "motivo",
                "return SimpleNamespace(mode='loadfile', processes=3), 'raro', RUTA",
            ),
        ],
    }[variant]
    if variant == "vence":
        monkeypatch.setattr(check_presuite, "PS13_REGISTRY_TIMEOUT_S", 5)
    for label, body in responses:
        toy = _CORREDOR_074F.replace("CUERPO_074F", body)
        (world.root / "scripts" / "run_pytest_safe.py").write_text(
            toy, encoding="ascii"
        )
        rc, text, _ = check_presuite._ps13_observation(
            world.root, ROOT, world.sha, None
        )
        assert rc == 1, f"f-04[{variant}] {label} rc: visto={(rc, text)!r}"
    toy = _CORREDOR_074F.replace("CUERPO_074F", "pass")
    (world.root / "scripts" / "run_pytest_safe.py").write_text(toy, encoding="ascii")
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    assert rc == 0, f"f-04[{variant}] control: visto={(rc, text)!r}"


def test_074f_f05(tmp_path: Path, monkeypatch) -> None:
    """Before: a valid registry exists and the copied tree has runtime contents.
    During: compare every file, directory, and file body around PS13 observation.
    After: the probe returns green and the list of changed names is empty.
    """
    world = _World074f(tmp_path, monkeypatch)
    path = world.registro_074f(tmp_path / "acta" / "registro.json", 3)
    monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(path))
    marker = world.root / ".agent" / "runtime" / "marker.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("marker\n", encoding="ascii")

    def snapshot_074f() -> dict[str, bytes | None]:
        """Before: the copied tree is readable.
        During: collect relative directory names, file names, and bytes.
        After: return a complete immutable-style tree photograph.
        """
        entries = {}
        for item in sorted(world.root.rglob("*")):
            relative = item.relative_to(world.root).as_posix()
            entries[relative] = None if item.is_dir() else item.read_bytes()
        return entries

    before = snapshot_074f()
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    after = snapshot_074f()
    cambian = sorted(
        name
        for name in set(before) | set(after)
        if before.get(name, "falta") != after.get(name, "falta")
    )
    assert cambian == [], f"f-05 cambia: visto={cambian!r}"
    assert rc == 0, f"f-05 rc: visto={(rc, text)!r}"


def test_074f_f06(tmp_path: Path, monkeypatch) -> None:
    """Before: the motor tree has a valid registry while the destination is selected.
    During: run the shared step map with only its existing execution seams replaced.
    After: PS13 remains not-applicable without consulting the registry.
    """
    world = _World074f(tmp_path, monkeypatch)
    path = world.registro_074f(tmp_path / "registro.json", 3)
    monkeypatch.setenv("PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY", str(path))
    rc, text, _ = check_presuite._ps13_observation(world.root, ROOT, world.sha, None)
    assert rc == 0, f"f-06 control: visto={(rc, text)!r}"
    monkeypatch.setattr(
        check_presuite, "_ps0a_observation", lambda *args: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_run", lambda *args, **kwargs: (0, "ok", 0.0))
    result = check_presuite._step_commands(
        "destino", world.root, ROOT, world.sha, {"pipeline_id": "p074f"}
    )
    assert result["PS13"] == (0, "not-applicable", 0.0), (
        f"f-06 PS13: visto={result['PS13']!r}"
    )


@pytest.mark.parametrize("caso", ["con_marca", "sin_marca", "sin_turn"])
def test_160x_e_ps0b_needs_the_mark(caso: str, tmp_path: Path, monkeypatch) -> None:
    """Before: PS0b sees a Manager projection or no TURN. During: vary only the mark. After: return 0, 1, or NO_VERIFICABLE as contracted."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    turn_path = tmp_path / ".agent" / "collaboration" / "TURN.md"
    if caso != "sin_turn":
        turn_path.parent.mkdir(parents=True, exist_ok=True)
        turn_path.write_text("| **ROL** | **MANAGER** |\n", encoding="utf-8")
    if caso == "con_marca":
        monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")

    rc, output = check_presuite._ps0b_role_gate(tmp_path, ROOT)

    if caso == "con_marca":
        assert rc == 0
    elif caso == "sin_marca":
        assert rc == 1
    else:
        assert rc == 3
        assert "NO_VERIFICABLE" in output
