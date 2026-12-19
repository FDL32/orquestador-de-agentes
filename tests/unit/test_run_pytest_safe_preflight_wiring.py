"""Acceptance tests for WOT-2026-370e runner/preflight wiring."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"


def _git(repo: Path, *args: str) -> str:
    """Run a deterministic Git fixture command and return stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def _load_runner_module(name: str):
    """Load the real runner source under an isolated module name."""
    spec = importlib.util.spec_from_file_location(name, RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _prepare_main(
    module,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    events: list[str] | None = None,
    *,
    dry_run: bool = True,
) -> Path:
    """Prepare a minimal real ``main`` invocation without running pytest."""
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    run_dir = root / "run"
    runtime.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "PROJECT_ROOT", root)
    monkeypatch.setattr(module, "_PROJECT_ROOT", root)
    monkeypatch.setattr(module, "_PROJECT_ROOT_BOOTSTRAP", root)
    monkeypatch.setattr(module, "_AGENT_DIR", root / ".agent")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(module, "LAST_RUN_JSON", runtime / "last-run.json")
    monkeypatch.setattr(module, "LAST_RUN_LOG", runtime / "last-run.log")
    monkeypatch.setattr(module, "RUN_HISTORY_JSONL", runtime / "run_history.jsonl")
    monkeypatch.setattr(module, "make_run_dir", lambda: run_dir)
    monkeypatch.setattr(module, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(module, "_delivery_head_sha", lambda: "abc123")
    monkeypatch.setattr(
        module, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(module, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(module, "check_canonical_state_leak", lambda snapshot: [])
    monkeypatch.setattr(
        module,
        "_invariant_capture_state",
        lambda *args, **kwargs: SimpleNamespace(
            head="abc123", status="", head_reflog_len=0
        ),
    )
    monkeypatch.setattr(
        module, "_invariant_verify_unchanged", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        module,
        "_start_clock_gap_monitor",
        lambda level: SimpleNamespace(stop=lambda: None),
    )
    monkeypatch.setattr(module, "_collect_environment", lambda: {})
    monkeypatch.setattr(module, "_apply_sleep_preflight", lambda *args: None)
    monkeypatch.setattr(module, "append_run_history", lambda summary: None)
    monkeypatch.setattr(module, "emit_suite_regression_report", lambda: None)
    monkeypatch.setattr(module, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(
        module,
        "ensure_cross_worktree_slot",
        lambda **kwargs: (
            None,
            SimpleNamespace(
                acquired=True,
                holder=None,
                relevo_holder=None,
                forced_relevo_override=None,
            ),
        ),
    )
    monkeypatch.setattr(
        module,
        "select_test_runner",
        lambda interpreter, args, xdist, run_dir, test_dir: (["pytest"], "pytest"),
    )
    lock = {"pid": 0, "started_at": "2026-01-01T00:00:00+00:00", "cwd": str(root)}

    def _acquire(**kwargs):
        if events is not None:
            events.append("acquire_lock")
        return lock

    def _release() -> None:
        if events is not None:
            events.append("release_lock")

    monkeypatch.setattr(module, "acquire_lock", _acquire)
    monkeypatch.setattr(module, "release_lock", _release)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit"]
        + (["--dry-run"] if dry_run else ["--", "tests/unit/test_run_pytest_safe.py"]),
    )
    return runtime / "last-run.json"


def test_e01_preflight_red_never_changes_pytest_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A red preflight payload is informational while pytest remains authoritative."""
    active = _load_runner_module("run_pytest_safe_wot_370e_e01_active")
    last_run = _prepare_main(active, tmp_path / "active", monkeypatch, dry_run=False)
    monkeypatch.setattr(
        active,
        "emit_suite_preflight_report",
        lambda: {
            "present": True,
            "execution": {"status": "red", "first_red": {"candidate": "tests/test.py"}},
            "returncode": 1,
        },
    )
    monkeypatch.setattr(active, "stream_pytest", lambda command: (0, [], [], False))
    monkeypatch.setattr(active, "parse_run_metrics", lambda text: {})
    monkeypatch.setattr(
        active,
        "_parse_junit_report",
        lambda *args, **kwargs: {
            "failed_test_ids": [],
            "error_test_ids": [],
            "failure_details": {},
            "enumeration_status": "complete",
        },
    )
    monkeypatch.setattr(active, "_read_last_run_log_text", lambda: "1 passed")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--level",
            "unit",
            "--",
            "tests/unit/test_run_pytest_safe.py",
        ],
    )
    active_code = active.main()

    inactive = _load_runner_module("run_pytest_safe_wot_370e_e01_inactive")
    _prepare_main(inactive, tmp_path / "inactive", monkeypatch, dry_run=False)
    monkeypatch.setattr(inactive, "emit_suite_preflight_report", lambda: None)
    monkeypatch.setattr(inactive, "stream_pytest", lambda command: (0, [], [], False))
    monkeypatch.setattr(inactive, "parse_run_metrics", lambda text: {})
    monkeypatch.setattr(
        inactive,
        "_parse_junit_report",
        lambda *args, **kwargs: {
            "failed_test_ids": [],
            "error_test_ids": [],
            "failure_details": {},
            "enumeration_status": "complete",
        },
    )
    monkeypatch.setattr(inactive, "_read_last_run_log_text", lambda: "1 passed")
    inactive_code = inactive.main()

    assert active_code == inactive_code == 0
    assert (
        json.loads(last_run.read_text(encoding="utf-8"))["suite_preflight"][
            "execution"
        ]["status"]
        == "red"
    )


def test_e03_preflight_runs_between_lock_acquire_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preflight call is inside the intra-checkout lock window."""
    module = _load_runner_module("run_pytest_safe_wot_370e_e03")
    events: list[str] = []
    _prepare_main(module, tmp_path, monkeypatch, events)
    monkeypatch.setattr(
        module,
        "emit_suite_preflight_report",
        lambda: events.append("preflight") or {"present": True},
    )
    module.main()
    assert events == ["acquire_lock", "preflight", "release_lock"]


def test_e04_preflight_failure_returns_payload_and_still_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import or execution failures degrade to payload telemetry and teardown."""
    module = _load_runner_module("run_pytest_safe_wot_370e_e04")
    events: list[str] = []
    _prepare_main(module, tmp_path, monkeypatch, events)
    import scripts.flight.suite_preflight as suite_preflight

    def _raise(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(suite_preflight, "run_preflight", _raise)
    module.main()
    assert events == ["acquire_lock", "release_lock"]
    summary = json.loads(
        (tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["suite_preflight"]["present"] is False
    assert "boom" in summary["suite_preflight"]["info"]


def test_default_behavior_is_identical_except_for_additive_preflight_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activating the reporter changes only the additive summary key."""
    active = _load_runner_module("run_pytest_safe_wot_370e_active")
    root = tmp_path / "same-root"
    active_last_run = _prepare_main(active, root, monkeypatch)
    monkeypatch.setattr(active, "iso_now", lambda: "2026-12-09T00:00:00+00:00")
    monkeypatch.setattr(
        active, "emit_suite_preflight_report", lambda: {"present": True, "info": "ok"}
    )
    active_out = io.StringIO()
    with contextlib.redirect_stdout(active_out):
        active_code = active.main()
    active_summary = json.loads(active_last_run.read_text(encoding="utf-8"))

    inactive = _load_runner_module("run_pytest_safe_wot_370e_inactive")
    inactive_last_run = _prepare_main(inactive, root, monkeypatch)
    monkeypatch.setattr(inactive, "iso_now", lambda: "2026-12-09T00:00:00+00:00")
    monkeypatch.setattr(inactive, "emit_suite_preflight_report", lambda: None)
    inactive_out = io.StringIO()
    with contextlib.redirect_stdout(inactive_out):
        inactive_code = inactive.main()
    inactive_summary = json.loads(inactive_last_run.read_text(encoding="utf-8"))

    assert active_code == inactive_code == 0
    assert active_out.getvalue() == inactive_out.getvalue()
    active_summary.pop("run_id", None)
    inactive_summary.pop("run_id", None)
    assert active_summary == {
        **inactive_summary,
        "suite_preflight": active_summary["suite_preflight"],
    }


def test_e05_real_runner_persists_mutant_preflight_result(tmp_path: Path) -> None:
    """A real runner subset execution persists a seeded imported-module mutant."""
    repo = tmp_path / "fixture"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from src import calc\n\n\ndef test_add():\n    assert calc.add(2, 2) == 4\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    _git(repo, "add", "src/calc.py", "tests/test_calc.py")
    _git(repo, "commit", "-q", "-m", "initial")
    initial = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", initial)
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    _git(repo, "add", "src/calc.py")
    _git(repo, "commit", "-q", "-m", "seed mutant")

    env = os.environ.copy()
    env["AGENT_PROJECT_ROOT"] = str(repo)
    # WOT-2026-370h: decouple from the fixed 5s informative-preflight budget
    # (run_pytest_safe.py SUITE_PREFLIGHT_BUDGET_SECONDS) so a loaded machine
    # cannot turn the expected "red" execution into "timeout" (observed in
    # the 2026-12-14T07:30Z canonical run). This overrides only this
    # subprocess's env, never the productive default.
    env["PYTEST_SAFE_PREFLIGHT_BUDGET_S_TEST_OVERRIDE"] = "60"
    result = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--level",
            "unit",
            "--wait-lock",
            "60",
            "--",
            "tests/test_calc.py",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    last_run = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    assert result.returncode == 1, result.stdout + result.stderr
    summary = json.loads(last_run.read_text(encoding="utf-8"))
    assert summary["suite_preflight"]["execution"]["status"] == "red"
    assert (
        summary["suite_preflight"]["execution"]["first_red"]["candidate"]
        == "tests/test_calc.py"
    )
