"""Acceptance tests for the WOT-2026-370c related-tests barrier.

Before: the selector is only the AST importer from WOT-2026-370a and the
dispatcher has no focal neighbour gate.
During: exercise static imports, subprocess references, filtering, ordering,
dispatcher wiring, and the historical f6e5ad52 regression fixture.
After: the seven ficha invariants have executable tests and mutation-sensitive
assertions.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import scripts.flight.suite_preflight as sp  # noqa: E402
import scripts.run_gates_dispatch as dispatch  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    """Run a deterministic Git fixture command and return its stdout.

    Before: ``repo`` is a temporary repository and ``args`` is a fixed Git
        command used only to make fixture files visible to ``git ls-files``.
    During: execute Git without a shell and capture text output.
    After: return stripped stdout or raise on fixture setup failure.
    """
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _tracked_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """Create a minimal tracked repository containing ``files``.

    Before: ``files`` maps repository-relative paths to UTF-8 test contents.
    During: write, initialise, configure, add, and commit the fixture.
    After: return a repository whose tracked test universe is deterministic.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fixture")
    return repo


def test_c01_static_and_historical_importer_are_selected(tmp_path: Path) -> None:
    """c-01: select both historical consumers of backlog_db_compare.py.

    Before: one test imports the script and the second consumes that importer.
    During: combine AST and literal-script-name discovery for the changed path.
    After: both historical test files are returned, including test_146s' file.
    """
    repo = _tracked_repo(
        tmp_path,
        {
            "tests/unit/test_check_backlog_admission.py": (
                "from scripts import backlog_db_compare as bdc\n"
                "\n"
                "def test_146s_emit_recibo_persiste_en_la_ficha():\n"
                "    assert bdc\n"
            ),
            "tests/unit/test_backlog_db_compare_emit_recibo.py": (
                '"""Tests for scripts/backlog_db_compare.py consumers."""\n'
                "from tests.unit.test_check_backlog_admission import (\n"
                "    test_146s_emit_recibo_persiste_en_la_ficha,\n"
                ")\n"
            ),
        },
    )

    selected = sp.find_related_tests_for_barrier(
        repo, ["scripts/backlog_db_compare.py"]
    )

    assert selected == [
        "tests/unit/test_backlog_db_compare_emit_recibo.py",
        "tests/unit/test_check_backlog_admission.py",
    ]


def test_c02_subprocess_only_reference_is_selected(tmp_path: Path) -> None:
    """c-02: select a test that invokes the changed script by subprocess.

    Before: the test has no AST import of the script module.
    During: scan plain text for the literal script filename.
    After: the subprocess-only test is selected as a related neighbour.
    """
    repo = _tracked_repo(
        tmp_path,
        {
            "tests/unit/test_subprocess_consumer.py": (
                "import subprocess\n\n"
                "def test_subprocess_consumer():\n"
                "    subprocess.run(['python', 'scripts/backlog_db_compare.py'])\n"
            ),
        },
    )

    assert sp.find_related_tests_for_barrier(
        repo, ["scripts/backlog_db_compare.py"]
    ) == ["tests/unit/test_subprocess_consumer.py"]


def test_c03_red_related_focal_stops_before_canonical_suite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """c-03: a red focal neighbour is returned before pytest-safe.

    Before: ruff and Git diff succeed, while the related pytest command fails.
    During: run the code gate with one changed script and one red neighbour.
    After: return the focal rc, name the nodeid, and never invoke --level all.
    """
    calls: list[list[str]] = []

    def fake_run(command, *args, **kwargs):
        del args, kwargs
        command = [str(part) for part in command]
        calls.append(command)
        if command[:2] == [sys.executable, "-m"] and "pytest" in command:
            return SimpleNamespace(returncode=7, stdout="", stderr="")
        if command[:2] == [sys.executable, "-m"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if command[:2] == ["git", "diff"]:
            return SimpleNamespace(
                returncode=0,
                stdout="scripts/backlog_db_compare.py\n",
                stderr="",
            )
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout="head-sha\n", stderr="")
        raise AssertionError(f"unexpected subprocess: {command}")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    monkeypatch.setattr(dispatch, "has_local_tests", lambda _root: True)
    monkeypatch.setattr(
        dispatch,
        "find_related_tests_for_barrier",
        lambda _root, _changed: ["tests/unit/test_red.py"],
        raising=False,
    )
    monkeypatch.setattr(
        dispatch,
        "run_motor_script",
        lambda *args, **kwargs: calls.append([str(part) for part in args]) or 0,
    )
    monkeypatch.setattr(dispatch, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(dispatch, "MOTOR_ROOT", tmp_path)

    rc = dispatch.run_code_gates("repo_motor", base="base-sha")

    output = capsys.readouterr().out
    assert rc == 7
    assert "RELATED_TESTS rc=7" in output
    assert "tests/unit/test_red.py" in output
    assert not any("run_pytest_safe.py" in part for call in calls for part in call)


def test_c03b_worktree_diff_is_unioned_with_commit_diff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """c-03b: uncommitted script changes still trigger the focal barrier.

    Before: ``base..HEAD`` is empty but ``git diff HEAD`` reports a changed
        script in the working tree.
    During: invoke the related barrier with both Git diff sources mocked.
    After: the working-tree script is selected and its red focal rc is returned.
    """
    calls: list[list[str]] = []

    def fake_run(command, *args, **kwargs):
        del args, kwargs
        command = [str(part) for part in command]
        calls.append(command)
        if command[:2] == [sys.executable, "-m"] and "pytest" in command:
            return SimpleNamespace(returncode=7, stdout="", stderr="")
        if command[:3] == ["git", "diff", "--name-only"]:
            if command[-2:] == ["base-sha", "HEAD"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if command[-1] == "HEAD":
                return SimpleNamespace(
                    returncode=0,
                    stdout="scripts/backlog_db_compare.py\n",
                    stderr="",
                )
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout="head-sha\n", stderr="")
        raise AssertionError(f"unexpected subprocess: {command}")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    monkeypatch.setattr(
        dispatch,
        "find_related_tests_for_barrier",
        lambda _root, _changed: ["tests/unit/test_red.py"],
    )
    monkeypatch.setattr(
        dispatch,
        "_nodeids_for_file",
        lambda _root, _path: ["tests/unit/test_red.py::test_red"],
    )

    rc = dispatch._run_related_tests_barrier(tmp_path, "base-sha")

    output = capsys.readouterr().out
    assert rc == 7
    assert "RELATED_TESTS rc=7" in output
    assert "tests/unit/test_red.py::test_red" in output
    assert any(
        command[:3] == ["git", "diff", "--name-only"] and command[-1] == "HEAD"
        for command in calls
    )


def test_c04_empty_script_diff_is_explicit_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """c-04: no changed scripts leaves the existing gate result unchanged.

    Before: Git reports an empty diff and all lightweight gates pass.
    During: execute ``run_code_gates`` with no scripts source change.
    After: return zero and print an explicit related-tests no-op declaration.
    """
    calls: list[list[str]] = []

    def fake_run(command, *args, **kwargs):
        del args, kwargs
        command = [str(part) for part in command]
        calls.append(command)
        if command[:2] == ["git", "diff"]:
            return SimpleNamespace(returncode=0, stdout="README.md\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    monkeypatch.setattr(dispatch, "has_local_tests", lambda _root: False)
    monkeypatch.setattr(dispatch, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(dispatch, "MOTOR_ROOT", tmp_path)
    monkeypatch.setattr(dispatch, "run_motor_script", lambda *a, **k: 0)

    rc = dispatch.run_code_gates("repo_motor", base="base-sha")

    output = capsys.readouterr().out
    assert rc == 0
    assert "RELATED_TESTS no-op" in output
    assert not any("pytest" in " ".join(call) for call in calls)


def test_d3_base_flag_and_unresolvable_default_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D3: explicit base parses and an unavailable default stops code gates.

    Before: the parser has no base option or silently proceeds without a base.
    During: parse ``--base`` and simulate an unavailable origin/main merge-base.
    After: explicit input is preserved and the default path returns rc 2.
    """
    assert dispatch.build_parser().parse_args(["--base", "base-sha"]).base == "base-sha"
    monkeypatch.setattr(dispatch, "read_deliverable_type", lambda: "code")
    monkeypatch.setattr(dispatch, "read_delivery_authority", lambda: "repo_motor")
    monkeypatch.setattr(dispatch, "resolve_authority_root", lambda _authority: tmp_path)
    monkeypatch.setattr(dispatch, "_resolve_default_base", lambda _root, _head: None)

    rc = dispatch.main([])

    assert rc == 2
    assert "use --base <revision>" in capsys.readouterr().err


def test_c05_selection_is_deterministic_under_input_permutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-05: permutation and hash-seed changes cannot reorder selection.

    Before: the same tracked fixture is queried with two input orderings.
    During: call the pure selector twice while changing the hash-seed setting.
    After: both outputs are byte-for-byte equal and sorted.
    """
    repo = _tracked_repo(
        tmp_path,
        {
            "tests/test_a.py": "from scripts import alpha\n",
            "tests/test_b.py": '"""scripts/beta.py"""\n',
        },
    )
    monkeypatch.setenv("PYTHONHASHSEED", "1")
    first = sp.find_related_tests_for_barrier(
        repo, ["scripts/beta.py", "scripts/alpha.py"]
    )
    monkeypatch.setenv("PYTHONHASHSEED", "987")
    second = sp.find_related_tests_for_barrier(
        repo, ["scripts/alpha.py", "scripts/beta.py"]
    )

    assert first == second == ["tests/test_a.py", "tests/test_b.py"]


def test_c06_sandbox_and_evals_are_filtered_after_discovery(tmp_path: Path) -> None:
    """c-06: sandbox and evals tests never become related neighbours.

    Before: both paths are tracked and each names the changed script.
    During: apply the new post-filter without changing shared test discovery.
    After: neither excluded-area path appears in the selector result.
    """
    repo = _tracked_repo(
        tmp_path,
        {
            "tests/sandbox/test_script.py": '"""scripts/backlog_db_compare.py"""\n',
            "tests/evals/test_script.py": '"""scripts/backlog_db_compare.py"""\n',
            "tests/evals/test_imports_script.py": (
                "from scripts import backlog_db_compare as bdc\n\n"
                "def test_imports_script():\n"
                "    assert bdc\n"
            ),
        },
    )

    selected = sp.find_related_tests_for_barrier(
        repo, ["scripts/backlog_db_compare.py"]
    )

    assert selected == []


OLD_F6E5AD52 = """from pathlib import Path\nimport os\n\ndef _persist(status, result):\n    Path(os.environ[\"RECEIPT_PATH\"]).write_text(status, encoding=\"utf-8\")\n    return result\n\ndef _bypass_or(code, detail):\n    return code\n\ndef _check_recibo_ficha(sin_ficha_contrato):\n    ficha_rc, lines_f = 1, [\"ficha invalida\"]\n    if ficha_rc != 0:\n        result = _bypass_or(1, \"\\n\".join(lines_f))\n        return result if sin_ficha_contrato else _persist(\"no_conforme\", result)\n    return _persist(\"conforme\", 0)\n"""

FIXED_F6E5AD52 = """from pathlib import Path\nimport os\n\ndef _persist(status, result):\n    Path(os.environ[\"RECEIPT_PATH\"]).write_text(status, encoding=\"utf-8\")\n    return result\n\ndef _bypass_or(code, detail):\n    return code\n\ndef _check_recibo_ficha(sin_ficha_contrato):\n    ficha_rc, lines_f = 1, [\"ficha invalida\"]\n    if ficha_rc != 0:\n        return _bypass_or(1, \"\\n\".join(lines_f))\n    return _persist(\"conforme\", 0)\n"""


def _run_focal_fixture(repo: Path) -> subprocess.CompletedProcess[str]:
    """Run the historical 146s nodeid in the isolated fixture repository.

    Before: ``repo`` contains the exact old or fixed branch of the focal
        fixture and its importing test file.
    During: invoke pytest through the active interpreter without a pipeline.
    After: return the real process result for rc and nodeid assertions.
    """
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--confcutdir",
            str(repo),
            "tests/unit/test_check_backlog_admission.py::test_146s_emit_recibo_persiste_en_la_ficha",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(repo)},
        check=False,
    )


def test_c07_f6e5ad52_focal_is_red_then_green(tmp_path: Path) -> None:
    """c-07: the historical 146s focal detects f6e5ad52 and its fix.

    Before: the old branch persists a receipt for an invalid ficha.
    During: run the exact nodeid once with f6e5ad52's old body, then fixed body.
    After: old is red with the nodeid named and fixed is green.
    """
    repo = _tracked_repo(
        tmp_path,
        {
            "scripts/__init__.py": "",
            "scripts/backlog_db_compare.py": OLD_F6E5AD52,
            "tests/__init__.py": "",
            "tests/unit/__init__.py": "",
            "tests/unit/test_check_backlog_admission.py": (
                "import os\n"
                "from scripts import backlog_db_compare as bdc\n\n"
                "def test_146s_emit_recibo_persiste_en_la_ficha(tmp_path, monkeypatch):\n"
                "    receipt = tmp_path / 'receipt'\n"
                "    monkeypatch.setenv('RECEIPT_PATH', str(receipt))\n"
                "    assert bdc._check_recibo_ficha(False) == 1\n"
                "    assert not receipt.exists()\n"
            ),
            "tests/unit/test_backlog_db_compare_emit_recibo.py": (
                '"""Consumer of scripts/backlog_db_compare.py via test_146s."""\n'
            ),
        },
    )

    old = _run_focal_fixture(repo)
    assert old.returncode != 0
    assert "test_146s_emit_recibo_persiste_en_la_ficha" in (old.stdout + old.stderr)

    (repo / "scripts" / "backlog_db_compare.py").write_text(
        FIXED_F6E5AD52, encoding="utf-8"
    )
    fixed = _run_focal_fixture(repo)
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr
