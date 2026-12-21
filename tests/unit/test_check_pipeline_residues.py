"""Focused tests for the read-only basic pipeline residue guard.

Before: synthetic roots model the closed basic census scope from WOT-2026-239g.
During: exercise the hashes, closed classification vocabulary, CLI contract,
wiring probe and real L2 dispatch path.
After: the guard is proven read-only and fail-closed without modifying any
production consumer or wiring policy.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.flight import check_pipeline_residues as guard, close_pipeline as cp


ROOT = Path(__file__).resolve().parents[2]


def _candidate_tree(root: Path) -> list[guard.Candidate]:
    """Before: ``root`` is an empty synthetic photo directory.
    During: create one candidate for each approved basic root family.
    After: return the same paths used by the m-01 and m-02 tests.
    """

    co = root / "Temp" / "co190"
    worktree_a = root / "worktrees" / "triaje-tr101"
    worktree_b = root / "worktrees" / "triaje-tr102"
    sandbox_a = worktree_a / "tests" / "sandbox"
    sandbox_b = worktree_b / "tests" / "sandbox"
    delivery = root / "w" / "i754"
    for path in (co, worktree_a, worktree_b, sandbox_a, sandbox_b, delivery):
        path.mkdir(parents=True, exist_ok=True)
    (co / "co.py").write_text("co\n", encoding="utf-8")
    (worktree_a / "branch.txt").write_text("triaje-tr101\n", encoding="utf-8")
    (worktree_b / "branch.txt").write_text("triaje-tr102\n", encoding="utf-8")
    (sandbox_a / "evidence.md").write_text("a\n", encoding="utf-8")
    (sandbox_b / "evidence.md").write_text("b\n", encoding="utf-8")
    (delivery / "receipt.json").write_text("{}\n", encoding="utf-8")
    return [
        guard.Candidate(co, "co"),
        guard.Candidate(worktree_a, "worktree"),
        guard.Candidate(worktree_b, "worktree"),
        guard.Candidate(sandbox_a, "sandbox"),
        guard.Candidate(sandbox_b, "sandbox"),
        guard.Candidate(delivery, "delivery"),
    ]


def _run(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    """Before: ``args`` is a complete executable command.
    During: run it with captured text and no shell pipeline.
    After: return the producer's real completed-process result.
    """

    return subprocess.run(
        list(args), cwd=cwd, text=True, capture_output=True, check=False
    )


def test_m01_basic_photo_emits_list_and_hashes_and_mutation_fails(tmp_path: Path):
    """The synthetic six-root photo emits list and per-entry hashes."""

    report = guard.census(_candidate_tree(tmp_path), pipeline="vuelo-test")
    assert report["status"] == "LIMPIO"
    assert len(report["entries"]) == 6
    assert len(report["list_sha256"]) == 64
    assert all(len(entry["sha256"]) == 64 for entry in report["entries"])
    report["entries"][0]["path"] += "-mutated"
    assert (
        guard._sha256_bytes(guard._canonical(report["entries"]))
        != report["list_sha256"]
    )


def test_m02_census_is_read_only(tmp_path: Path):
    """A before/after filesystem snapshot is identical after census."""

    candidates = _candidate_tree(tmp_path)
    before = sorted(
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    guard.census(candidates, pipeline="vuelo-test")
    after = sorted(
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    assert after == before


def test_m03_unknown_residue_is_sucio_and_unclassified(tmp_path: Path):
    """An unrecognized selector remains without a class and makes SUCIO."""

    unknown = tmp_path / "unexpected-residue"
    unknown.mkdir()
    report = guard.census([guard.Candidate(unknown, "unknown")], pipeline="vuelo-test")
    assert report["status"] == "SUCIO"
    assert report["entries"][0]["class"] is None
    assert report["entries"][0]["rule"] == "sin-regla-reconocida"


def test_m04_four_classes_are_closed_and_fifth_is_rejected(tmp_path: Path):
    """The four classes are accepted and an invented fifth class is rejected."""

    roots = [
        guard.Candidate(tmp_path / "co", "co"),
        guard.Candidate(tmp_path / "sandbox", "sandbox"),
        guard.Candidate(tmp_path / "delivery", "delivery"),
        guard.Candidate(tmp_path / "decision", "decision"),
    ]
    for candidate in roots:
        candidate.path.mkdir()
    report = guard.census(roots, pipeline="vuelo-test")
    assert {entry["class"] for entry in report["entries"]} == set(guard.CLASSES)
    report["entries"][0]["class"] = "QUARANTINE"
    with pytest.raises(ValueError, match="lista cerrada"):
        guard.validate_report(report)


def test_m17_wiring_and_real_receipt_probe_fail_when_l2_is_deleted(tmp_path: Path):
    """The existing wiring gate sees the guard and the declared probe sees absent L2."""

    wiring = _run(sys.executable, "scripts/check_guard_wiring.py")
    assert wiring.returncode == 0, wiring.stdout + wiring.stderr

    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    link = project / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"motor_root": str(project)}), encoding="utf-8")
    sha = "a" * 40
    receipt_dir = project / ".agent" / "runtime" / "pipeline_close"
    receipt_dir.mkdir(parents=True)
    receipt_path = receipt_dir / f"receipt_project_{sha}.json"
    receipt_path.write_text(
        json.dumps(
            {
                "pipeline_complete": True,
                "sha40": sha,
                "remote_sha": "remote",
                "phases": {"L2": {"verdict": "GREEN"}},
            }
        ),
        encoding="utf-8",
    )
    receipt_path.write_text(
        json.dumps(
            {
                "pipeline_complete": True,
                "sha40": sha,
                "remote_sha": "remote",
                "phases": {},
            }
        ),
        encoding="utf-8",
    )
    probe = _run(
        sys.executable,
        "scripts/flight/check_pipeline_close_receipt.py",
        "--project-root",
        str(project),
        "--sha",
        sha,
    )
    assert probe.returncode != 0
    assert "L2 ausente" in probe.stdout


def test_m19_cli_accepts_three_flags_and_reports_verdict(tmp_path: Path):
    """The subprocess contract is explicit and rc-zero only accompanies GREEN."""

    proc = _run(
        sys.executable,
        str(ROOT / "scripts" / "flight" / "check_pipeline_residues.py"),
        "--project-root",
        str(tmp_path),
        "--motor-root",
        str(tmp_path),
        "--pipeline",
        "vuelo-test",
    )
    assert proc.returncode == 0
    assert "VERDICT: GREEN" in proc.stdout
    assert sum(line.startswith("VERDICT:") for line in proc.stdout.splitlines()) == 1


def test_m19_default_phase_invokes_present_guard_instead_of_declaration(tmp_path: Path):
    """L2 dispatch uses the present guard from a synthetic motor root."""

    motor = tmp_path / "motor"
    project = tmp_path / "project"
    guard_path = motor / "scripts" / "flight" / "check_pipeline_residues.py"
    guard_path.parent.mkdir(parents=True)
    project.mkdir()
    shutil.copy2(ROOT / "scripts" / "flight" / "check_pipeline_residues.py", guard_path)
    state_path = project / ".agent" / "runtime" / "pipeline_close" / "p1" / "state.json"
    state = cp._new_state(project, motor, "p1", state_path)
    context = cp._make_context(project, motor, "p1", state_path)
    result = cp._default_phase("L2", context, state)
    assert result["verdict"] == "GREEN"
    assert result["rc"] == 0
    assert result.get("reason") != "guard-absent"
