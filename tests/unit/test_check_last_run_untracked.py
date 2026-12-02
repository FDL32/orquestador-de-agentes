"""Focused tests for the WOT-2026-073c tracked-runtime barrier."""

from __future__ import annotations

import importlib
import inspect
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import check_last_run_untracked, prepush_check
from scripts.check_last_run_untracked import main as guard_main


def _git(
    repo: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, check=check, capture_output=True, text=True
    )


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "external-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text(".agent/runtime/pytest-safe/\n", encoding="utf-8")
    stamp = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    stamp.parent.mkdir(parents=True)
    stamp.write_text('{"tested_commit_sha": ""}\n', encoding="utf-8")
    (repo / "README.md").write_text("synthetic\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, stamp


def test_w01_detects_tracked_ignored_last_run(capsys, tmp_path):
    """w-01: an ignored file forced into the index is a blocking finding."""
    repo, stamp = _repo(tmp_path)
    _git(repo, "add", "-f", str(stamp.relative_to(repo)))
    _git(repo, "commit", "-m", "track runtime")

    rc = guard_main(["--project-root", str(repo)])

    assert rc == 1
    output = capsys.readouterr().out
    assert "ERROR" in output
    assert ".agent/runtime/pytest-safe/last-run.json" in output


def test_w02_accepts_untracked_file_that_still_exists(capsys, tmp_path):
    """w-02: Git index state, rather than Path.exists(), is the measured fact."""
    repo, stamp = _repo(tmp_path)
    _git(repo, "add", "-f", str(stamp.relative_to(repo)))
    _git(repo, "commit", "-m", "track runtime")
    _git(repo, "rm", "--cached", str(stamp.relative_to(repo)))

    assert stamp.exists()
    rc = guard_main(["--project-root", str(repo)])

    assert rc == 0
    assert "OK: no hay rutas trackeadas" in capsys.readouterr().out


def test_w02_cli_reports_no_measured_for_non_git_root(capsys, tmp_path):
    """CO-247: standalone CLI distinguishes a non-Git root from a finding."""
    root = tmp_path / "not-a-repository"
    root.mkdir()

    rc = guard_main(["--project-root", str(root)])

    assert rc == 2
    assert capsys.readouterr().out == (f"NO MEDIDO: {root} no es un repositorio git\n")


def test_w02_cli_reports_generic_message_for_other_git_failure(
    capsys, monkeypatch, tmp_path
):
    """w-02 contrast: only ``not a git repository`` gets ``NO MEDIDO``.

    The preceding ``test_w02_cli_reports_no_measured_for_non_git_root`` is the
    positive control for the special diagnostic. This direct same-process CLI
    test keeps a different Git failure on the generic measurement-error path.
    """

    def fake_run(*_args, **_kwargs):
        return type(
            "Completed",
            (),
            {
                "returncode": 128,
                "stdout": "",
                "stderr": "fatal: bad object HEAD",
            },
        )()

    monkeypatch.setattr(check_last_run_untracked.subprocess, "run", fake_run)

    rc = guard_main(["--project-root", str(tmp_path)])
    output = capsys.readouterr().out

    assert rc == 2
    assert output == ("ERROR: no se pudo medir git ls-files: fatal: bad object HEAD\n")
    assert "NO MEDIDO" not in output


def test_w04_real_wrapper_skips_non_git_root(tmp_path):
    """CO-247: prepush wrapper returns a non-blocking SKIP for no-Git roots."""
    result = prepush_check.run_last_run_untracked_check(tmp_path)

    assert result.passed is True
    assert result.is_blocking is False
    assert result.skipped is True
    assert f"SKIP: {tmp_path} no es un repositorio git" in result.output


def test_w04_real_wrapper_does_not_skip_other_git_failures(tmp_path, monkeypatch):
    """CO-247: unrelated Git errors remain blocking rather than fail-open."""

    def fake_run(*_args, **_kwargs):
        return type(
            "Completed", (), {"returncode": 128, "stdout": "", "stderr": "bad object"}
        )()

    monkeypatch.setattr(check_last_run_untracked.subprocess, "run", fake_run)

    result = prepush_check.run_last_run_untracked_check(tmp_path)

    assert result.passed is False
    assert result.is_blocking is True
    assert not result.output.startswith("SKIP:")


def test_w03_real_controller_reader_accepts_detracked_stamp(tmp_path, monkeypatch):
    """w-03: the real controller reader still reads a detracked stamp."""
    repo, stamp = _repo(tmp_path)
    _git(repo, "add", "-f", str(stamp.relative_to(repo)))
    _git(repo, "commit", "-m", "track runtime")
    _git(repo, "rm", "--cached", str(stamp.relative_to(repo)))
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    stamp.write_text(
        '{"status":"finished","exit_code":0,"level":"all",'
        '"args_mode":"default_discovery","tested_commit_sha":"' + head + '"}\n',
        encoding="utf-8",
    )

    agent_dir = Path(__file__).resolve().parents[2] / ".agent"
    if str(agent_dir) not in sys.path:
        sys.path.insert(0, str(agent_dir))
    controller = importlib.import_module("agent_controller")
    monkeypatch.setattr(controller, "PROJECT_ROOT", repo)

    result = controller._read_pytest_safe_verdict()

    assert result["verdict"] == "green"


def test_w04_closeout_wires_guard_only_in_closeout(monkeypatch, tmp_path):
    """w-04: run_preflight_check invokes the guard only in closeout mode."""
    calls = []

    def failing_guard(_project_root):
        calls.append(True)
        return prepush_check.CheckResult(
            "Last-run untracked guard (WOT-2026-073c)",
            False,
            "ERROR: synthetic tracked runtime",
            True,
        )

    monkeypatch.setattr(prepush_check, "run_last_run_untracked_check", failing_guard)
    for name, _value in inspect.getmembers(prepush_check, inspect.isfunction):
        if name.startswith("run_") and name not in {
            "run_preflight_check",
            "run_last_run_untracked_check",
        }:
            monkeypatch.setattr(
                prepush_check,
                name,
                lambda *_args, **_kwargs: prepush_check.CheckResult(
                    "synthetic", True, "ok"
                ),
            )

    assert prepush_check.run_preflight_check(tmp_path, closeout_mode=False) == 0
    assert calls == []
    assert prepush_check.run_preflight_check(tmp_path, closeout_mode=True) == 1
    assert calls == [True]


def test_w06_guard_name_is_documented_and_wired():
    """w-06: the guard and its closeout comment expose the canonical name."""
    guard_text = Path(guard_main.__code__.co_filename).read_text(encoding="utf-8")
    prepush_text = inspect.getsource(prepush_check)
    assert "pytest-safe runtime" in guard_text
    assert "last-run untracked guard WOT-2026-073c" in prepush_text


@pytest.mark.parametrize("extra_path", ["nested.json"])
def test_external_project_root_path_is_measured(tmp_path, extra_path, capsys):
    """w-04 supplement: the CLI works against a repo outside this checkout."""
    repo, stamp = _repo(tmp_path)
    nested = stamp.parent / extra_path
    nested.write_text("runtime\n", encoding="utf-8")
    _git(repo, "add", "-f", str(nested.relative_to(repo)))
    _git(repo, "commit", "-m", "track nested runtime")

    rc = guard_main(["--project-root", str(repo)])

    assert rc == 1
    assert str(nested.relative_to(repo)).replace("\\", "/") in capsys.readouterr().out
