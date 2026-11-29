"""Tests for the PS/PP command boundary."""

from __future__ import annotations

import json

from scripts.flight import check_presuite


def test_run_ps_measures_all_steps_after_failures(tmp_path, monkeypatch, capsys):
    """Before: one early step fails and later steps remain measurable.
    During: run the production PS formatter with deterministic observations.
    After: all fifteen step records exist and the aggregate is fail-closed.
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
    assert output.count("STEP ") == 15
    assert "STEP PS10:" in output
    assert "VERDICT: FAIL" in output
    assert len(list((tmp_path / "evidence").glob("*.log"))) == 15


def test_run_pp_writes_repo_derived_receipt_without_state_mutation(
    tmp_path, monkeypatch, capsys
):
    """Before: a real-shaped state document and repository observations exist.
    During: compose PP using the remote-derived repository key.
    After: the receipt is discoverable and state.json bytes are unchanged.
    """
    state_path = tmp_path / "state.json"
    state = {
        "pipeline_id": "p1",
        "phases": {phase: {"verdict": "GREEN", "rc": 0} for phase in ("K", "L1", "S")},
        "ps": {"motor": {"a" * 40: {"verdict": "GREEN", "rc": 0}}},
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    before = state_path.read_bytes()

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)

    def fake_git(root, *args):
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args[:2] == ("ls-remote", "origin"):
            return 0, "b" * 40 + "\tHEAD\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, "a" * 40 + "\n", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:00:00+00:00")
    rc = check_presuite.run_pp("motor", tmp_path, tmp_path, "a" * 40, state_path)

    assert rc == 0
    assert state_path.read_bytes() == before
    receipt = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_actual_{'a' * 40}.json"
    )
    assert json.loads(receipt.read_text(encoding="utf-8"))["repo"] == "actual"
    assert "VERDICT: GREEN" in capsys.readouterr().out
