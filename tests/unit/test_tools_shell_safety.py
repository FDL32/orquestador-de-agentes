"""Tests for the shell-safety wrappers (WOT-2026-022p).

run_and_exit.py: must report the REAL exit code of the command it runs, never
a downstream consumer's -- the anti-trap for `cmd | tail` + `$?`.

winpath.py: must convert an MSYS `/c/...` path to a literal Windows path, never
the broken `C:\\c\\...` that pathlib would produce.
"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT_ROOT / "scripts" / "tools"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", TOOLS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_and_exit = _load("run_and_exit")
winpath = _load("winpath")


# ---- run_and_exit -----------------------------------------------------------


def test_reports_real_exit_of_failing_command(capsys):
    """DoD (mutation target): a command that exits non-zero is reported with its
    REAL exit code, not 0.

    This is the anti-trap for `cmd | tail` + `$?`: the pipe would have masked
    the failure. Here run_and_exit runs the command directly, so the failure is
    visible.

    Mutation: make run_and_exit return 0 (or read a consumer's code) and this
    test fails.
    """
    rc = run_and_exit.run_and_exit([sys.executable, "-c", "import sys; sys.exit(7)"])
    assert rc == 7, "run_and_exit must return the command's real exit code"
    out = capsys.readouterr().out
    assert "[run-and-exit] exit_code: 7" in out


def test_reports_zero_for_success(capsys):
    rc = run_and_exit.run_and_exit([sys.executable, "-c", "print('ok')"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ok" in out
    assert "[run-and-exit] exit_code: 0" in out


def test_resolves_only_bare_python_aliases():
    aliases = ["python", "python.exe", "python3", "python3.exe", "PYTHON.EXE"]
    for alias in aliases:
        assert run_and_exit._resolve_command([alias, "-c", "pass"]) == [
            sys.executable,
            "-c",
            "pass",
        ]

    untouched = [
        "git",
        str(Path(sys.executable).resolve()),
        "tools/python",
        "./python",
    ]
    for executable in untouched:
        command = [executable, "-c", "pass"]
        assert run_and_exit._resolve_command(command) == command


def test_bare_python_uses_wrapper_interpreter_even_with_fake_path(monkeypatch, capsys):
    real_run = subprocess.run

    def fake_path_run(cmd, **kwargs):
        if cmd[0] == "python":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="fake-path-python\n", stderr=""
            )
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(run_and_exit.subprocess, "run", fake_path_run)

    # Without alias resolution, the fake PATH output makes this assertion fail.
    rc = run_and_exit.run_and_exit(
        ["python", "-c", "import sys; print(sys.executable)"]
    )

    assert rc == 0
    assert str(sys.executable) in capsys.readouterr().out


def test_tail_limits_output(capsys):
    code = "for i in range(100): print(i)"
    run_and_exit.run_and_exit([sys.executable, "-c", code], tail=3)
    out_lines = capsys.readouterr().out.splitlines()
    # omitted count + last 3 command lines (97,98,99) + exit_code = 5 lines
    assert out_lines == [
        "[run-and-exit] omitted_lines: 97",
        "97",
        "98",
        "99",
        "[run-and-exit] exit_code: 0",
    ]


@pytest.mark.parametrize(
    ("tail", "line_count", "expected"),
    [
        (
            3,
            4,
            [
                "[run-and-exit] omitted_lines: 1",
                "1",
                "2",
                "3",
                "[run-and-exit] exit_code: 0",
            ],
        ),
        (3, 3, ["0", "1", "2", "[run-and-exit] exit_code: 0"]),
        (3, 2, ["0", "1", "[run-and-exit] exit_code: 0"]),
        (0, 4, ["0", "1", "2", "3", "[run-and-exit] exit_code: 0"]),
    ],
    ids=["more", "equal", "fewer", "zero"],
)
def test_120e_f01_omission_count_only_when_tail_discards_lines(
    tail, line_count, expected
):
    """Check exact process output for more, equal, fewer, and zero tail limits."""
    result = subprocess.run(
        [
            sys.executable,
            "-u",
            str(PROJECT_ROOT / "scripts" / "tools" / "run_and_exit.py"),
            "--tail",
            str(tail),
            "--",
            sys.executable,
            "-c",
            f"for i in range({line_count}): print(i)",
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == expected


def test_120e_f02_save_keeps_complete_utf8_output_in_capture_order(tmp_path):
    """Check that save contains every UTF-8 line, stdout first and stderr second."""
    destination = tmp_path / "captured.txt"
    child_code = (
        "import sys; "
        "sys.stdout.buffer.write('stdout-✓\\nstdout-ñ\\n'.encode('utf-8')); "
        "sys.stderr.buffer.write('stderr-€\\nstderr-ø\\n'.encode('utf-8'))"
    )

    rc = run_and_exit.run_and_exit(
        [sys.executable, "-c", child_code], tail=1, save=str(destination)
    )

    assert rc == 0
    with destination.open("r", encoding="utf-8", newline="") as output_file:
        assert output_file.read() == "stdout-✓\nstdout-ñ\nstderr-€\nstderr-ø\n"


def test_120e_f03_save_warning_preserves_rc_and_missing_command_behavior(
    tmp_path, capsys
):
    """Check one save warning, unchanged rc, and no file for a missing command."""
    destination = tmp_path / "existing-folder"
    destination.mkdir()
    rc = run_and_exit.run_and_exit(
        [sys.executable, "-c", "import sys; sys.exit(9)"], save=str(destination)
    )
    captured = capsys.readouterr()
    warning = f"[run-and-exit] WARNING: could not save output to {destination}: "
    assert rc == 9
    assert captured.err.count(warning) == 1
    assert len(captured.err.splitlines()) == 1
    assert captured.err.startswith(warning)
    assert captured.out.splitlines()[-1] == "[run-and-exit] exit_code: 9"

    nul_destination = "bad\0name"
    rc = run_and_exit.run_and_exit(
        [sys.executable, "-c", "import sys; sys.exit(8)"], save=nul_destination
    )
    nul_captured = capsys.readouterr()
    assert rc == 8
    assert (
        nul_captured.err.count("[run-and-exit] WARNING: could not save output to bad")
        == 1
    )
    assert len(nul_captured.err.splitlines()) == 1

    missing_destination = tmp_path / "not-created.txt"
    rc = run_and_exit.run_and_exit(
        ["this_command_does_not_exist_xyz"], save=str(missing_destination)
    )
    missing_captured = capsys.readouterr()
    assert rc == 127
    assert not missing_destination.exists()
    assert "could not save" not in (missing_captured.out + missing_captured.err)


def test_120e_f04_process_output_ends_once_with_exit_code(tmp_path):
    """Check final exit-code ordering with combined process stdout and stderr."""
    wrapper = PROJECT_ROOT / "scripts" / "tools" / "run_and_exit.py"

    def invoke(*arguments):
        return subprocess.run(
            [sys.executable, "-u", str(wrapper), *arguments],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    omitted = invoke(
        "--tail",
        "1",
        "--",
        sys.executable,
        "-c",
        "print(1); print(2); print(3); print(4)",
    )
    assert omitted.stdout.splitlines() == [
        "[run-and-exit] omitted_lines: 3",
        "4",
        "[run-and-exit] exit_code: 0",
    ]
    assert omitted.returncode == 0

    equal = invoke(
        "--tail",
        "3",
        "--",
        sys.executable,
        "-c",
        "print(1); print(2); print(3)",
    )
    assert equal.returncode == 0
    assert equal.stdout.splitlines() == ["1", "2", "3", "[run-and-exit] exit_code: 0"]

    zero = invoke("--tail", "0", "--", sys.executable, "-c", "print(1); print(2)")
    assert zero.returncode == 0
    assert zero.stdout.splitlines() == ["1", "2", "[run-and-exit] exit_code: 0"]

    saved = invoke(
        "--tail",
        "1",
        "--save",
        str(tmp_path / "saved.txt"),
        "--",
        sys.executable,
        "-c",
        "print(1); print(2)",
    )
    assert saved.returncode == 0
    assert saved.stdout.splitlines() == [
        "[run-and-exit] omitted_lines: 1",
        "2",
        "[run-and-exit] exit_code: 0",
    ]
    assert saved.stdout.count("[run-and-exit] exit_code:") == 1

    failed_save = tmp_path / "folder"
    failed_save.mkdir()
    failed = invoke(
        "--tail",
        "1",
        "--save",
        str(failed_save),
        "--",
        sys.executable,
        "-c",
        "print(1); print(2); print(3); import sys; sys.exit(6)",
    )
    failed_lines = failed.stdout.splitlines()
    assert failed.returncode == 6
    assert failed_lines[-1] == "[run-and-exit] exit_code: 6"
    assert failed_lines.count("[run-and-exit] exit_code: 6") == 1
    assert any(
        line.startswith("[run-and-exit] WARNING: could not save output to ")
        for line in failed_lines
    )
    assert "[run-and-exit] omitted_lines: 2" in failed_lines


def test_missing_command_returns_127(capsys):
    rc = run_and_exit.run_and_exit(["this_command_does_not_exist_xyz"])
    assert rc == 127


def test_empty_command_is_error():
    assert run_and_exit.run_and_exit([]) == 2


def test_main_strips_leading_double_dash(capsys):
    rc = run_and_exit.main(
        ["--tail", "5", "--", sys.executable, "-c", "import sys; sys.exit(3)"]
    )
    assert rc == 3


def test_main_runs_command_after_double_dash(capsys):
    rc = run_and_exit.main(["--", sys.executable, "-c", "import sys; sys.exit(4)"])
    assert rc == 4


def test_b01_finally_prints_rc_even_if_emission_raises_unexpectedly(
    monkeypatch, capsys
):
    """The finally block reports the rc even for an unexpected emission error."""

    def boom(stream, text):
        raise RuntimeError("fallo no relacionado con encoding")

    monkeypatch.setattr(run_and_exit, "_emit_line", boom)
    with pytest.raises(RuntimeError):
        run_and_exit.run_and_exit(
            [sys.executable, "-c", "print('hola'); import sys; sys.exit(7)"]
        )
    out = capsys.readouterr().out
    assert "[run-and-exit] exit_code: 7" in out


def test_cli_preserves_exit_code_when_output_is_not_cp1252():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    child_code = (
        "import sys; sys.stdout.buffer.write('\\u274c\\n'.encode('utf-8')); sys.exit(7)"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "tools" / "run_and_exit.py"),
            "--tail",
            "60",
            "--",
            sys.executable,
            "-c",
            child_code,
        ],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 7
    assert "[run-and-exit] exit_code: 7" in result.stdout + result.stderr
    assert len(result.stdout.splitlines()) == 2
    assert "Traceback" not in result.stderr


def test_cli_preserves_exit_code_for_invalid_utf8_output():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    child_code = (
        "import sys; sys.stdout.buffer.write(b'\\xff\\xfe\\x00invalid\\n'); sys.exit(5)"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "tools" / "run_and_exit.py"),
            "--tail",
            "60",
            "--",
            sys.executable,
            "-c",
            child_code,
        ],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 5
    assert "[run-and-exit] exit_code: 5" in result.stdout + result.stderr
    assert len(result.stdout.splitlines()) == 2


def test_emit_line_degrades_encoding_for_streams_with_and_without_buffer():
    class NoBufferStream:
        encoding = "ascii"

        def __init__(self):
            self.calls = []

        def write(self, text):
            self.calls.append(text)
            if len(self.calls) == 1:
                raise UnicodeEncodeError("ascii", text, 0, 1, "not representable")
            return len(text)

    no_buffer = NoBufferStream()
    run_and_exit._emit_line(no_buffer, "❌")
    assert no_buffer.calls == ["❌\n", "\\u274c\n"]

    class BufferedStream:
        encoding = "ascii"

        def __init__(self):
            self.buffer = io.BytesIO()

        def write(self, text):
            raise UnicodeEncodeError("ascii", text, 0, 1, "not representable")

        def flush(self):
            return None

    buffered = BufferedStream()
    run_and_exit._emit_line(buffered, "❌")
    assert buffered.buffer.getvalue() == b"\\u274c\n"


# ---- winpath ----------------------------------------------------------------


def test_msys_drive_path_becomes_windows():
    assert winpath.to_windows_path("/c/Users/x/y") == "C:\\Users\\x\\y"


def test_msys_drive_uppercased():
    assert winpath.to_windows_path("/d/data") == "D:\\data"


def test_bare_drive_root():
    assert winpath.to_windows_path("/c/") == "C:\\"
    assert winpath.to_windows_path("/c") == "C:\\"


def test_already_windows_path_slashes_normalized():
    assert winpath.to_windows_path("C:/a/b") == "C:\\a\\b"


def test_relative_path_slashes_only():
    assert winpath.to_windows_path("rel/x/y") == "rel\\x\\y"


def test_empty_stays_empty():
    assert winpath.to_windows_path("") == ""


def test_not_broken_c_c_path():
    """The specific bug: /c/... must NOT become C:\\c\\... (the pathlib trap)."""
    result = winpath.to_windows_path("/c/Users/fdl")
    assert "\\c\\" not in result
    assert result.startswith("C:\\")
