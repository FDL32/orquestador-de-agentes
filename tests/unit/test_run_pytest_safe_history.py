"""Acceptance tests for WOT-2026-370a run-history persistence."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import pre_handoff_guard  # noqa: E402
import run_pytest_safe as rps  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_finished_all_history_keeps_failed_id_and_all_duration_files(
    tmp_path: Path, monkeypatch
) -> None:
    """Persist every duration-table file together with the failed node id.

    Before: a finished level=all summary can lose failed ids and files after
        the top-25 duration projection.
    During: parse a synthetic table with three target files plus a 25-file
        filler tail, then append the resulting summary to isolated history.
    After: the history row contains all 28 files and the one failed node id.
    """
    history = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)

    target_files = [
        "tests/test_target_alpha.py",
        "tests/test_target_beta.py",
        "tests/test_target_gamma.py",
    ]
    filler_files = [f"tests/test_filler_{index:02d}.py" for index in range(25)]
    duration_rows = [
        f"10.00s call     {path}::test_filler" for path in filler_files
    ] + [f"1.00s call     {path}::test_target" for path in target_files]
    failed_id = f"{target_files[0]}::test_target"
    log = (
        "================ slowest durations ================\n"
        + "\n".join(duration_rows)
        + "\n================ 1 failed, 27 passed in 251.00s ================\n"
    )

    summary = {
        "status": "finished",
        "level": "all",
        "failed_test_ids": [failed_id],
        **rps.parse_run_metrics(log),
    }
    rps.append_run_history(summary)

    row = json.loads(history.read_text(encoding="utf-8").splitlines()[-1])
    persisted_files = {item["file"] for item in row["top_files"]}
    assert persisted_files == set(target_files + filler_files)
    assert row["failed_test_ids"] == [failed_id]


def test_runner_seal_shape_remains_accepted_and_missing_status_rejected(
    tmp_path: Path,
) -> None:
    """Keep the canonical seal contract intact while proving fail-closed status.

    Before: a seal missing a legacy required field may be accepted accidentally.
    During: write a synthetic runner seal and call the real handoff consumer,
        then remove ``status`` and call it again.
    After: the complete seal is accepted and the mutated seal is rejected.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "marker.txt").write_text("marker\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "initial")

    seal = {
        "status": "finished",
        "exit_code": 0,
        "tested_commit_sha": _git(repo, "rev-parse", "HEAD"),
        "level": "all",
        "args_mode": "default_discovery",
    }
    seal_path = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    seal_path.parent.mkdir(parents=True)
    seal_path.write_text(json.dumps(seal), encoding="utf-8")

    accepted, accepted_diag = pre_handoff_guard.assert_canonical_suite_green(
        repo, "code"
    )
    assert accepted, accepted_diag

    seal.pop("status")
    seal_path.write_text(json.dumps(seal), encoding="utf-8")
    rejected, rejected_diag = pre_handoff_guard.assert_canonical_suite_green(
        repo, "code"
    )
    assert not rejected
    assert "finished" in rejected_diag["reason"]
