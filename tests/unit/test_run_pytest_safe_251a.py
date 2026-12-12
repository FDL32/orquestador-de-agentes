"""Deterministic runner checks for WOT-2026-251a."""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import run_pytest_safe as rps


def test_all_excludes_eval_without_changing_explicit_marker_mode():
    """The all-level default excludes opt-in eval tests, explicit markers win."""
    assert rps.normalize_pytest_args([], "all") == [
        "-m",
        "not eval",
        *rps.DEFAULT_PYTEST_ARGS,
    ]
    assert rps.normalize_pytest_args(["-m", "eval"], "all") == ["-m", "eval"]
    assert rps.pytest_args_mode([]) == rps.DEFAULT_ARGS_MODE


def test_parse_args_keeps_passed_explanation_out_of_pytest_remainder(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--passed-explanation", "texto de cierre"],
    )

    args = rps.parse_args()

    assert args.passed_explanation == "texto de cierre"
    assert args.pytest_args == []


def test_append_run_history_omits_explanation_when_absent(tmp_path, monkeypatch):
    history = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)

    rps.append_run_history({"passed": 3, "exit_code": 0})
    rps.append_run_history({"passed": 4, "exit_code": 0, "explanation": "explicado"})

    rows = [
        json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()
    ]
    assert "explanation" not in rows[0]
    assert rows[1]["explanation"] == "explicado"


def test_dry_run_writes_explanation_to_seal_and_history(tmp_path, monkeypatch):
    """The runner flag reaches both durable artifacts without launching pytest."""
    agent_dir = tmp_path / ".agent"
    runtime_dir = agent_dir / "runtime" / "pytest-safe"
    runtime_dir.mkdir(parents=True)
    last_run = runtime_dir / "last-run.json"
    history = runtime_dir / "run_history.jsonl"
    lock_file = runtime_dir / "pytest.lock"
    cross_dir = runtime_dir / "cross"

    monkeypatch.setattr(rps, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(rps, "_AGENT_DIR", agent_dir)
    monkeypatch.setattr(rps, "_detect_mismatched_agent_dir", lambda: None)
    monkeypatch.setattr(rps, "RUNTIME_DIR", runtime_dir)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
    monkeypatch.setattr(rps, "LAST_RUN_LOG", runtime_dir / "last-run.log")
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LOCK_FILE", lock_file)
    monkeypatch.setattr(rps, "CROSS_WORKTREE_LOCK_DIR", cross_dir)
    monkeypatch.setattr(rps, "CROSS_WORKTREE_LOCK_FILE", cross_dir / "pytest.lock")
    monkeypatch.setattr(rps, "_delivery_repo_root", lambda: tmp_path)
    monkeypatch.setattr(rps, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        rps,
        "select_test_runner",
        lambda *_args, **_kwargs: (["pytest", "tests/"], "pytest"),
    )
    monkeypatch.setattr(rps, "_collect_environment", lambda: {})
    monkeypatch.setattr(rps, "_emit_env_preflight", lambda _summary: None)
    monkeypatch.setattr(rps, "_invariant_capture_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        rps,
        "ensure_cross_worktree_slot",
        lambda **_kwargs: (None, rps.CrossWorktreeLockResult(acquired=False)),
    )
    monkeypatch.setattr(rps, "release_cross_worktree_lock", lambda: None)

    class _ClockMonitor:
        def stop(self):
            return None

    monkeypatch.setattr(rps, "_start_clock_gap_monitor", lambda _level: _ClockMonitor())
    monkeypatch.setattr(
        rps,
        "parse_args",
        lambda: Namespace(
            cleanup_only=False,
            status=False,
            force_unlock=False,
            force_parallel=False,
            force_relevo=None,
            wait_lock=None,
            dry_run=True,
            allow_env=False,
            level="unit",
            select_from_diff=False,
            focal_range=None,
            xdist_workers=None,
            baseline_base=None,
            shards=1,
            shard_acceptance_registry=None,
            passed_explanation="WOT-2026-251a",
            pytest_args=[],
        ),
    )

    assert rps.main() == 0

    seal = json.loads(last_run.read_text(encoding="utf-8"))
    row = json.loads(history.read_text(encoding="utf-8").splitlines()[-1])
    assert seal["explanation"] == "WOT-2026-251a"
    assert row["explanation"] == "WOT-2026-251a"
    assert "--passed-explanation" not in " ".join(seal["pytest_args"])
