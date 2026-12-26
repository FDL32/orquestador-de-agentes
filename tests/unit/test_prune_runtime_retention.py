"""WOT-2026-013l: barriers for the opt-in runtime retention utility.

Every test is hermetic: it builds its OWN tmp project-root with the three target
surfaces (and, for the safety test, the forbidden versioned-history surfaces),
so nothing depends on the live dogfooding workspace.

Contract under test:
- The selector considers ONLY reviews/, review_packets/ and
  observations.jsonl.bak.* -- never versioned/history surfaces.
- Retention keeps the newest N per surface (deterministic by mtime then name).
- --dry-run never deletes; --apply removes only the selected candidates.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


# Motor root importable (tests/unit -> parents[2]).
_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from scripts.prune_runtime_retention import (  # noqa: E402
    SURFACES,
    prune,
    run,
    select_all,
    select_candidates,
)


# --- Hermetic workspace fixture --------------------------------------------


def _touch_with_mtime(path: Path, mtime: float, *, is_dir: bool = False) -> Path:
    """Create a file or dir and stamp a deterministic mtime."""
    if is_dir:
        path.mkdir(parents=True, exist_ok=True)
        # A dir's mtime is what we stamp; put a marker file inside so rmtree has work.
        (path / "decision.json").write_text("{}", encoding="utf-8")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Build a hermetic project-root with all three target surfaces populated and
    every forbidden history surface populated with OLD entries (to prove they are
    never selected)."""
    agent = tmp_path / ".agent"
    base = time.time()

    # reviews/: 5 ticket dirs, ascending mtime (older -> newer).
    reviews = agent / "runtime" / "reviews"
    for i in range(5):
        _touch_with_mtime(reviews / f"WT-2026-{100 + i}", base + i, is_dir=True)

    # review_packets/: 5 files.
    packets = agent / "runtime" / "review_packets"
    for i in range(5):
        _touch_with_mtime(packets / f"WT-2026-{100 + i}_attempt-1.md", base + i)

    # observations.jsonl.bak.*: 5 files + non-bak files that must be ignored.
    memory = agent / "runtime" / "memory"
    for i in range(5):
        _touch_with_mtime(memory / f"observations.jsonl.bak.2026010{i}120000", base + i)
    # Decoys in the same dir that must NEVER be candidates.
    _touch_with_mtime(memory / "observations.jsonl", base - 100)
    _touch_with_mtime(memory / "MEMORY.md", base - 100)
    _touch_with_mtime(memory / "archive" / "old_snapshot.md", base - 100, is_dir=False)

    # collaboration/archive/: 5 prunable notifications_<ts>.md + decoys that must
    # NEVER be candidates (WOT-2026-013k: only the notifications_ family is local).
    collab_archive = agent / "collaboration" / "archive"
    for i in range(5):
        _touch_with_mtime(
            collab_archive / f"notifications_2026010{i}_120000.md", base + i
        )
    # Decoys in collaboration/archive/ that share the dir but are NOT the family.
    _touch_with_mtime(collab_archive / "review_queue_2026-06-11.md", base - 100)
    _touch_with_mtime(collab_archive / "manager_feedback.md", base - 100)
    _touch_with_mtime(collab_archive / "recovered_work_plan.md", base - 100)
    _touch_with_mtime(collab_archive / "ancient.md", base - 1000)

    # Forbidden versioned/history surfaces, populated with OLD entries. Note
    # collaboration/archive/ is intentionally NOT here: it is reachable ONLY for
    # the notifications_ family; its non-notification files are decoys above.
    for rel in (
        "runtime/events/archive",
        "audits/system_health",
        "collaboration/_archive/plan_audit",
    ):
        _touch_with_mtime(agent / rel / "ancient.md", base - 1000)

    return tmp_path


def _names(paths: list[Path]) -> set[str]:
    return {p.name for p in paths}


# ═══════════════════════════════════════════════════════════════════════════
# TestRuntimeRetentionSelection
# ═══════════════════════════════════════════════════════════════════════════


class TestRuntimeRetentionSelection:
    def test_collects_only_gitignored_runtime_targets(self, workspace: Path) -> None:
        """The selector considers ONLY reviews / review_packets / bak files, and
        never the memory decoys or any versioned-history surface."""
        # Keep 0 everywhere so EVERY prunable entry surfaces as a candidate.
        selection = select_all(
            workspace,
            {
                "keep_reviews": 0,
                "keep_packets": 0,
                "keep_observation_baks": 0,
                "keep_notification_archives": 0,
            },
        )
        all_candidates = [p for paths in selection.values() for p in paths]

        # Exactly the four surfaces are represented (WOT-2026-013k added the 4th).
        assert set(selection) == {
            "reviews",
            "review_packets",
            "observation_baks",
            "notification_archives",
        }
        # 5 per surface, nothing more (decoys excluded).
        assert len(selection["reviews"]) == 5
        assert len(selection["review_packets"]) == 5
        assert len(selection["observation_baks"]) == 5
        assert len(selection["notification_archives"]) == 5

        # No non-bak memory file is ever a candidate.
        for p in selection["observation_baks"]:
            assert p.name.startswith("observations.jsonl.bak.")
        # Only the notifications_ family in collaboration/archive/ is a candidate.
        for p in selection["notification_archives"]:
            assert p.name.startswith("notifications_") and p.name.endswith(".md")
        cand_names = _names(all_candidates)
        assert "observations.jsonl" not in cand_names
        assert "MEMORY.md" not in cand_names
        # collaboration/archive/ decoys must never be candidates.
        assert "review_queue_2026-06-11.md" not in cand_names
        assert "manager_feedback.md" not in cand_names
        assert "recovered_work_plan.md" not in cand_names
        assert "ancient.md" not in cand_names

        # No candidate lives outside the three target roots.
        target_roots = [workspace / ".agent" / s.rel_root for s in SURFACES]
        for cand in all_candidates:
            assert any(
                root.resolve() in cand.resolve().parents for root in target_roots
            ), cand

    def test_keep_count_prunes_old_review_and_packet_entries(
        self, workspace: Path
    ) -> None:
        """Keeping N retains the N NEWEST; the rest (oldest) are the candidates,
        deterministically. Spillover or a broken order would change the set."""
        reviews_keep2 = select_candidates(workspace, _surface("reviews"), keep=2)
        packets_keep2 = select_candidates(workspace, _surface("review_packets"), keep=2)

        # 5 entries, keep 2 -> 3 oldest pruned.
        assert len(reviews_keep2) == 3
        assert len(packets_keep2) == 3
        # The kept (newest) ones are 103, 104; pruned are the 3 oldest (100-102).
        assert _names(reviews_keep2) == {"WT-2026-100", "WT-2026-101", "WT-2026-102"}
        assert _names(packets_keep2) == {
            "WT-2026-100_attempt-1.md",
            "WT-2026-101_attempt-1.md",
            "WT-2026-102_attempt-1.md",
        }
        # Determinism: identical inputs -> identical selection.
        again = select_candidates(workspace, _surface("reviews"), keep=2)
        assert [p.name for p in reviews_keep2] == [p.name for p in again]

    def test_observation_backups_follow_the_same_retention_policy(
        self, workspace: Path
    ) -> None:
        """bak files use the SAME keep-newest-N policy, not a separate opaque one."""
        baks_keep2 = select_candidates(workspace, _surface("observation_baks"), keep=2)
        assert len(baks_keep2) == 3
        for p in baks_keep2:
            assert p.name.startswith("observations.jsonl.bak.")
        # Keeping all -> nothing pruned; keeping more than present -> nothing.
        assert select_candidates(workspace, _surface("observation_baks"), keep=5) == []
        assert select_candidates(workspace, _surface("observation_baks"), keep=99) == []

    def test_review_directories_are_ranked_by_directory_mtime_not_nested_file_mtime(
        self, tmp_path: Path
    ) -> None:
        """Construct two review dirs where DIRECTORY mtime and newest-inner-file
        mtime DISAGREE, then prove the selector follows the DIRECTORY mtime.

        - dir_new_dir: newest DIRECTORY mtime, but holds an OLD inner file.
        - dir_old_dir: oldest DIRECTORY mtime, but holds a NEW inner file.
        With keep=1, ranking by DIRECTORY mtime keeps dir_new_dir and prunes
        dir_old_dir. If anyone silently switched to ranking by the newest nested
        file, the kept/pruned sets would flip and this test FAILS.
        """
        reviews = tmp_path / ".agent" / "runtime" / "reviews"
        reviews.mkdir(parents=True)
        base = time.time()

        dir_new_dir = reviews / "WT-2026-NEWDIR"
        dir_new_dir.mkdir()
        # OLD inner file, but we stamp the DIRECTORY as NEW (after creating the file).
        old_inner = dir_new_dir / "decision.json"
        old_inner.write_text("{}", encoding="utf-8")
        os.utime(old_inner, (base - 1000, base - 1000))
        os.utime(dir_new_dir, (base + 1000, base + 1000))

        dir_old_dir = reviews / "WT-2026-OLDDIR"
        dir_old_dir.mkdir()
        # NEW inner file, but we stamp the DIRECTORY as OLD.
        new_inner = dir_old_dir / "decision.json"
        new_inner.write_text("{}", encoding="utf-8")
        os.utime(new_inner, (base + 9999, base + 9999))
        os.utime(dir_old_dir, (base - 9999, base - 9999))

        pruned = select_candidates(tmp_path, _surface("reviews"), keep=1)
        pruned_names = {p.name for p in pruned}

        # By DIRECTORY mtime: NEWDIR (dir mtime newest) is kept, OLDDIR is pruned.
        assert pruned_names == {"WT-2026-OLDDIR"}, pruned_names
        # Guard against the per-nested-file interpretation: NEWDIR (old inner file)
        # must NOT be the one pruned.
        assert "WT-2026-NEWDIR" not in pruned_names

    def test_notification_archives_are_collected_as_gitignored_local_surface(
        self, workspace: Path
    ) -> None:
        """WOT-2026-013k: notifications_<ts>.md is the 4th selectable surface.

        Regression: without the surface, notification_archives would be absent
        from the selection (or empty), and this test FAILS.
        """
        selection = select_all(
            workspace,
            {
                "keep_reviews": 99,
                "keep_packets": 99,
                "keep_observation_baks": 99,
                "keep_notification_archives": 0,
            },
        )
        assert "notification_archives" in selection
        archives = selection["notification_archives"]
        assert len(archives) == 5
        for p in archives:
            assert p.name.startswith("notifications_") and p.name.endswith(".md")
            assert p.parent.name == "archive"

    def test_keep_count_prunes_only_old_notification_archives(
        self, workspace: Path
    ) -> None:
        """keep=N retains the N newest notifications_*.md and prunes only the rest,
        deterministically; no non-notification file is ever returned."""
        kept2 = select_candidates(workspace, _surface("notification_archives"), keep=2)
        # 5 archives, keep 2 -> 3 oldest pruned.
        assert len(kept2) == 3
        assert _names(kept2) == {
            "notifications_20260100_120000.md",
            "notifications_20260101_120000.md",
            "notifications_20260102_120000.md",
        }
        # keep >= count -> nothing pruned.
        assert (
            select_candidates(workspace, _surface("notification_archives"), keep=5)
            == []
        )
        assert (
            select_candidates(workspace, _surface("notification_archives"), keep=99)
            == []
        )
        # Determinism.
        again = select_candidates(workspace, _surface("notification_archives"), keep=2)
        assert [p.name for p in kept2] == [p.name for p in again]


# ═══════════════════════════════════════════════════════════════════════════
# TestRuntimeRetentionCLI
# ═══════════════════════════════════════════════════════════════════════════


class TestRuntimeRetentionCLI:
    def test_dry_run_reports_without_deleting(
        self, workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--dry-run prints candidates and touches NOTHING on disk."""
        before = _surface_snapshot(workspace)
        rc = run(
            [
                "--project-root",
                str(workspace),
                "--dry-run",
                "--keep-reviews",
                "2",
                "--keep-packets",
                "2",
                "--keep-observation-baks",
                "2",
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "[DRY-RUN]" in out
        # Nothing deleted: the on-disk snapshot is identical.
        assert _surface_snapshot(workspace) == before

    def test_apply_deletes_only_selected_candidates(self, workspace: Path) -> None:
        """--apply removes exactly the selected (oldest) candidates and nothing in
        the forbidden surfaces."""
        forbidden_before = _forbidden_snapshot(workspace)
        rc = run(
            [
                "--project-root",
                str(workspace),
                "--apply",
                "--keep-reviews",
                "2",
                "--keep-packets",
                "2",
                "--keep-observation-baks",
                "2",
            ]
        )
        assert rc == 0
        # Each target surface keeps exactly 2 newest.
        reviews = workspace / ".agent" / "runtime" / "reviews"
        packets = workspace / ".agent" / "runtime" / "review_packets"
        memory = workspace / ".agent" / "runtime" / "memory"
        assert len(list(reviews.iterdir())) == 2
        assert len(list(packets.iterdir())) == 2
        baks = [
            p for p in memory.iterdir() if p.name.startswith("observations.jsonl.bak.")
        ]
        assert len(baks) == 2
        # Decoys survived.
        assert (memory / "observations.jsonl").exists()
        assert (memory / "MEMORY.md").exists()
        # Forbidden surfaces are byte-for-byte untouched.
        assert _forbidden_snapshot(workspace) == forbidden_before

    def test_requires_explicit_mode(self, workspace: Path) -> None:
        """Without --dry-run or --apply, argparse rejects the call (no deletion)."""
        before = _surface_snapshot(workspace)
        with pytest.raises(SystemExit) as exc:
            run(["--project-root", str(workspace), "--keep-reviews", "2"])
        assert exc.value.code != 0
        assert _surface_snapshot(workspace) == before


# ═══════════════════════════════════════════════════════════════════════════
# TestRuntimeRetentionSafety
# ═══════════════════════════════════════════════════════════════════════════


class TestRuntimeRetentionSafety:
    def test_versioned_history_surfaces_are_never_selected(
        self, workspace: Path
    ) -> None:
        """No matter how aggressive the keep-counts, the selector never reaches a
        versioned/history surface. With keep=0 everywhere (max aggression), the
        candidate set must contain ZERO paths under any forbidden root."""
        selection = select_all(
            workspace,
            {"keep_reviews": 0, "keep_packets": 0, "keep_observation_baks": 0},
        )
        all_candidates = [p for paths in selection.values() for p in paths]

        forbidden_roots = [
            workspace / ".agent" / "runtime" / "events" / "archive",
            workspace / ".agent" / "audits" / "system_health",
            workspace / ".agent" / "collaboration" / "_archive",
        ]
        for cand in all_candidates:
            resolved_parents = set(cand.resolve().parents)
            for root in forbidden_roots:
                assert root.resolve() not in resolved_parents, (
                    f"SPILLOVER: {cand} is under forbidden {root}"
                )
            assert cand.resolve() not in {r.resolve() for r in forbidden_roots}

        # And an apply with max aggression must leave fully-forbidden surfaces
        # intact AND must never touch the non-notification archive decoys.
        forbidden_before = _forbidden_snapshot(workspace)
        decoys_before = _archive_decoys_snapshot(workspace)
        prune(selection, apply=True)
        assert _forbidden_snapshot(workspace) == forbidden_before
        assert _archive_decoys_snapshot(workspace) == decoys_before

    def test_keep_negative_is_rejected(self, workspace: Path) -> None:
        """A negative keep-count is a programming error, not a silent delete-all."""
        with pytest.raises(ValueError):
            select_candidates(workspace, _surface("reviews"), keep=-1)

    def test_non_notification_collaboration_archive_files_are_never_selected(
        self, workspace: Path
    ) -> None:
        """WOT-2026-013k: only the notifications_<ts>.md family in
        collaboration/archive/ is prunable. review_queue_*.md, manager_feedback,
        recovered_*, ancient.md and any other archive file are NEVER candidates,
        even at maximum aggression (keep=0).

        Regression: if the surface filter widened to all archive files (or to a
        weaker pattern), these decoys would surface and this test FAILS.
        """
        archives = select_candidates(
            workspace, _surface("notification_archives"), keep=0
        )
        names = {p.name for p in archives}
        for decoy in (
            "review_queue_2026-06-11.md",
            "manager_feedback.md",
            "recovered_work_plan.md",
            "ancient.md",
        ):
            assert decoy not in names, f"{decoy} must never be selected"
        # Every selected entry IS a notifications_ family file.
        for p in archives:
            assert p.name.startswith("notifications_") and p.name.endswith(".md")
        # Apply at max aggression must leave the decoys on disk.
        decoys_before = _archive_decoys_snapshot(workspace)
        prune(
            {"notification_archives": archives},
            apply=True,
        )
        assert _archive_decoys_snapshot(workspace) == decoys_before


# --- helpers ---------------------------------------------------------------


def _surface(key: str):
    for s in SURFACES:
        if s.key == key:
            return s
    raise KeyError(key)


def _surface_snapshot(workspace: Path) -> dict[str, list[str]]:
    """Sorted names of the live entries in each target surface (for no-op checks)."""
    snap: dict[str, list[str]] = {}
    for s in SURFACES:
        root = workspace / ".agent" / s.rel_root
        if root.is_dir():
            snap[s.key] = sorted(p.name for p in root.iterdir())
        else:
            snap[s.key] = []
    return snap


def _forbidden_snapshot(workspace: Path) -> dict[str, list[str]]:
    """Sorted relative paths under each FULLY-forbidden root.

    WOT-2026-013k: collaboration/archive/ is intentionally NOT here, because its
    notifications_<ts>.md family is now a prunable surface. Its non-notification
    decoys are asserted intact separately (see _archive_decoys_snapshot).
    """
    snap: dict[str, list[str]] = {}
    for rel in (
        "runtime/events/archive",
        "audits/system_health",
        "collaboration/_archive",
    ):
        root = workspace / ".agent" / rel
        files = (
            sorted(str(p.relative_to(root)) for p in root.rglob("*"))
            if root.is_dir()
            else []
        )
        snap[rel] = files
    return snap


def _archive_decoys_snapshot(workspace: Path) -> list[str]:
    """Sorted names of the NON-notification files in collaboration/archive/ that
    must always survive (never selected by the notifications_ surface)."""
    root = workspace / ".agent" / "collaboration" / "archive"
    if not root.is_dir():
        return []
    return sorted(
        p.name
        for p in root.iterdir()
        if p.is_file()
        and not (p.name.startswith("notifications_") and p.name.endswith(".md"))
    )


def test_cli_subprocess_dry_run_is_hermetic(workspace: Path) -> None:
    """Smoke: the real CLI dispatch runs against a hermetic project-root and exits
    0 in dry-run without deleting (parity with the in-process tests)."""
    before = _surface_snapshot(workspace)
    result = subprocess.run(
        [
            sys.executable,
            str(_MOTOR_ROOT / "scripts" / "prune_runtime_retention.py"),
            "--project-root",
            str(workspace),
            "--dry-run",
            "--keep-reviews",
            "2",
            "--keep-packets",
            "2",
            "--keep-observation-baks",
            "2",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "[DRY-RUN]" in result.stdout
    assert _surface_snapshot(workspace) == before


# ===========================================================================
# WOT-2026-070j: suite heartbeat and watchdog dump listing for P7
# ===========================================================================


def _070j_root(tmp_path: Path) -> Path:
    """Return the toy runtime root used by the WOT-2026-070j tests."""
    root = tmp_path / ".agent" / "runtime" / "pytest-safe"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _070j_old(path: Path, age_days: int = 8) -> Path:
    """Create a toy artifact older than the requested number of days."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("old", encoding="utf-8")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


def _070j_disk_snapshot(root: Path) -> list[str]:
    """Return a stable recursive snapshot for no-write assertions."""
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def _070j_cli(root: Path, *extra: str) -> int:
    """Run the real in-process CLI against a toy project root."""
    return run(["--project-root", str(root.parents[2]), *extra])


def test_070j_c01_without_the_flag_nothing_participates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protects the no-flag compatibility path and the four existing surfaces."""
    import scripts.prune_runtime_retention as mod

    root = _070j_root(tmp_path)
    heartbeat = _070j_old(root / "heartbeat-999999999.jsonl")
    hang = _070j_old(root / "hang-999999999.txt")

    def fail_if_called(_pids: set[int]) -> set[int]:
        raise AssertionError("process lookup must not run without heartbeat-days")

    monkeypatch.setattr(mod, "_alive_pids", fail_if_called)
    assert (
        _070j_cli(
            root,
            "--apply",
            "--keep-reviews",
            "0",
            "--keep-packets",
            "0",
            "--keep-observation-baks",
            "0",
            "--keep-notification-archives",
            "0",
        )
        == 0
    )
    assert heartbeat.exists() and hang.exists()
    selection = select_all(tmp_path, {"keep_notification_archives": 10})
    assert set(selection) == {
        "reviews",
        "review_packets",
        "observation_baks",
        "notification_archives",
    }
    assert all(
        "heartbeat-" not in str(path) and "hang-" not in str(path)
        for paths in selection.values()
        for path in paths
    )


def test_070j_c02_only_direct_heartbeats_and_hangs(tmp_path: Path) -> None:
    """Protects exact direct-family matching, regular-file checks, and link rejection."""
    from scripts.prune_runtime_retention import select_suite_artifacts

    root = _070j_root(tmp_path)
    for name in (
        "last-run.json",
        "run_history.jsonl",
        "pytest.lock",
        "heartbeat-gw0-999999999.jsonl",
        "hang-gw0-999999999.txt",
        "heartbeat-999999999.jsonl.bak",
        "heartbeat-.jsonl",
        "hang-999999999.jsonl",
    ):
        _070j_old(root / name)
    _070j_old(root / "heartbeat-999999999.jsonl")
    _070j_old(root / "hang-999999999.txt")
    _070j_old(root / "telemetry" / "heartbeat-999999999.jsonl")
    folder = root / "heartbeat-999999997.jsonl"
    folder.mkdir()
    _070j_old(folder / "inside.txt")
    folder_stamp = time.time() - 8 * 86400
    os.utime(folder, (folder_stamp, folder_stamp))
    outside = _070j_old(tmp_path / "outside.jsonl")
    try:
        (root / "heartbeat-999999998.jsonl").symlink_to(outside)
    except OSError:
        print("symlink unavailable; link case omitted")

    selected = select_suite_artifacts(tmp_path, 1)
    assert [path.name for path in selected] == [
        "hang-999999999.txt",
        "heartbeat-999999999.jsonl",
    ]


def test_070j_c03_age_decides_not_count(tmp_path: Path) -> None:
    """Protects age-based selection instead of count-based retention."""
    from scripts.prune_runtime_retention import select_suite_artifacts

    root = _070j_root(tmp_path)
    for name in ("heartbeat-999999999.jsonl", "hang-999999999.txt"):
        _070j_old(root / name, age_days=6)
    for name in ("heartbeat-999999998.jsonl", "hang-999999998.txt"):
        _070j_old(root / name, age_days=8)
    folder = root / "heartbeat-999999997.jsonl"
    folder.mkdir()
    _070j_old(folder / "one-old-file.txt", age_days=8)
    second_root = _070j_root(tmp_path / "second")
    second = _070j_old(second_root / "heartbeat-999999997.jsonl", age_days=8)
    assert {path.name for path in select_suite_artifacts(tmp_path, 7)} == {
        "heartbeat-999999998.jsonl",
        "hang-999999998.txt",
    }
    assert select_suite_artifacts(tmp_path / "second", 7) == [second]


def test_070j_c04_a_live_process_is_never_a_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protects live-PID exclusion and the Windows no-os.kill invariant."""
    import scripts.prune_runtime_retention as mod

    root = _070j_root(tmp_path)
    _070j_old(root / f"heartbeat-{os.getpid()}.jsonl")
    _070j_old(root / f"hang-{os.getpid()}.txt")
    _070j_old(root / "heartbeat-999999999.jsonl")
    _070j_old(root / "hang-999999999.txt")
    if os.name == "nt":
        monkeypatch.setattr(
            os,
            "kill",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("os.kill is forbidden on Windows")
            ),
        )
    selected = mod.select_suite_artifacts(tmp_path, 1)
    assert {path.name for path in selected} == {
        "heartbeat-999999999.jsonl",
        "hang-999999999.txt",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
@pytest.mark.parametrize(
    "kind", ["missing", "oserror", "timeout", "status", "empty", "no-self"]
)
def test_070j_c05_any_doubt_means_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Protects fail-closed Windows tasklist handling for every doubt case."""
    import shutil
    import subprocess as child_subprocess

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    if kind == "missing":
        monkeypatch.setattr(shutil, "which", lambda _name: None)
    else:
        monkeypatch.setattr(shutil, "which", lambda _name: "tasklist")

        def fake_run(*_args, **_kwargs):
            if kind == "oserror":
                raise OSError("tasklist unavailable")
            if kind == "timeout":
                raise child_subprocess.TimeoutExpired("tasklist", 30)
            if kind == "status":
                return child_subprocess.CompletedProcess(
                    [], 1, f'"x","{os.getpid()}"', ""
                )
            if kind == "empty":
                return child_subprocess.CompletedProcess([], 0, "", "")
            if kind == "no-self":
                return child_subprocess.CompletedProcess([], 0, '"x","123456789"', "")
            return child_subprocess.CompletedProcess([], 0, f'"x","{os.getpid()}"', "")

        monkeypatch.setattr(child_subprocess, "run", fake_run)
    from scripts.prune_runtime_retention import select_suite_artifacts

    assert select_suite_artifacts(tmp_path, 1) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
def test_070j_c05_windows_good_output_keeps_dead_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protects the positive Windows tasklist result when the current PID is present."""
    import shutil
    import subprocess as child_subprocess

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    monkeypatch.setattr(shutil, "which", lambda _name: "tasklist")
    output = f'"python","{os.getpid()}"'
    monkeypatch.setattr(
        child_subprocess,
        "run",
        lambda *_args, **_kwargs: child_subprocess.CompletedProcess([], 0, output, ""),
    )
    from scripts.prune_runtime_retention import select_suite_artifacts

    assert [path.name for path in select_suite_artifacts(tmp_path, 1)] == [
        "heartbeat-999999999.jsonl"
    ]


def test_070j_c05_posix_doubt_means_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Protects POSIX PermissionError-as-alive and ProcessLookupError-as-dead."""
    if os.name == "nt":
        pytest.skip("POSIX os.kill contract")
    from scripts.prune_runtime_retention import _alive_pids

    def fake_kill(pid: int, _signal: int) -> None:
        if pid == 1:
            raise PermissionError(pid)
        raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", fake_kill)
    assert _alive_pids({1, 2}) == {1}


def test_070j_c06_a_failed_stat_keeps_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protects preservation when lstat or stat cannot inspect one candidate."""
    from scripts.prune_runtime_retention import select_suite_artifacts

    root = _070j_root(tmp_path)
    failed = _070j_old(root / "heartbeat-999999999.jsonl")
    kept = _070j_old(root / "hang-999999998.txt")
    original_lstat = Path.lstat
    original_stat = Path.stat

    def fail_one(path: Path, *args, **kwargs):
        if path == failed:
            raise OSError("simulated stat failure")
        return original_lstat(path, *args, **kwargs)

    def fail_one_stat(path: Path, *args, **kwargs):
        if path == failed:
            raise OSError("simulated stat failure")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fail_one)
    monkeypatch.setattr(Path, "stat", fail_one_stat)
    assert select_suite_artifacts(tmp_path, 1) == [kept]


def test_070j_c07_the_script_never_deletes_the_family(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    """Protects no-delete behavior for both dry-run and rejected apply requests."""
    root = workspace / ".agent" / "runtime" / "pytest-safe"
    root.mkdir(parents=True, exist_ok=True)
    _070j_old(root / "heartbeat-999999999.jsonl")
    _070j_old(root / "hang-999999998.txt")
    before = _070j_disk_snapshot(workspace)
    assert (
        run(
            [
                "--project-root",
                str(workspace),
                "--dry-run",
                "--heartbeat-days",
                "7",
                "--keep-reviews",
                "0",
                "--keep-packets",
                "0",
                "--keep-observation-baks",
                "0",
                "--keep-notification-archives",
                "0",
            ]
        )
        == 0
    )
    assert "heartbeat-999999999.jsonl" in capsys.readouterr().out
    assert _070j_disk_snapshot(workspace) == before
    assert (
        run(
            [
                "--project-root",
                str(workspace),
                "--apply",
                "--heartbeat-days",
                "7",
                "--keep-reviews",
                "0",
                "--keep-packets",
                "0",
                "--keep-observation-baks",
                "0",
                "--keep-notification-archives",
                "0",
            ]
        )
        != 0
    )
    assert _070j_disk_snapshot(workspace) == before


def test_070j_c08_p7_accepts_the_list(tmp_path: Path) -> None:
    """Protects P7 list format, approved-list verification, and content hashes."""
    from scripts.flight.p7_common import (
        ArchiveError,
        load_approved_list,
        sha256_file,
        verify_list_entries,
    )

    root = _070j_root(tmp_path)
    first = _070j_old(root / "heartbeat-999999999.jsonl")
    second = _070j_old(root / "hang-999999998.txt")
    list_path = tmp_path / "approved.jsonl"
    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        == 0
    )
    entries = load_approved_list(list_path, sha256_file(list_path))
    assert len(entries) == 2
    assert all(set(entry) == {"rel", "sha256"} for entry in entries)
    verify_list_entries(entries, root)
    first.write_text(first.read_text(encoding="utf-8") + "changed", encoding="utf-8")
    with pytest.raises(ArchiveError):
        verify_list_entries(entries, root)
    assert {entry["rel"] for entry in entries} == {first.name, second.name}


@pytest.mark.parametrize(
    "extra",
    [
        ("--dry-run", "--heartbeat-days", "0"),
        ("--dry-run", "--heartbeat-days", "-1"),
        ("--dry-run", "--heartbeat-days", "7", "--heartbeat-list", "inside.jsonl"),
        ("--dry-run", "--heartbeat-days", "7", "--heartbeat-list", "nested/list.jsonl"),
        (
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            "nested/../inside.jsonl",
        ),
        ("--dry-run", "--heartbeat-list", "outside.jsonl"),
        ("--apply", "--heartbeat-days", "7", "--heartbeat-list", "outside.jsonl"),
    ],
)
def test_070j_c09_invalid_requests_write_nothing(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    """Protects invalid heartbeat requests from writing or deleting anything."""
    root = _070j_root(tmp_path)
    (root / "nested").mkdir()
    args = list(extra)
    target = tmp_path / "outside.jsonl"
    if "--heartbeat-list" in args:
        position = args.index("--heartbeat-list") + 1
        raw = args[position]
        if raw in {"inside.jsonl", "nested/list.jsonl", "nested/../inside.jsonl"}:
            target = root / raw
        else:
            target = tmp_path / raw
        args[position] = str(target)
    before = _070j_disk_snapshot(tmp_path)
    assert _070j_cli(root, *args) != 0
    assert _070j_disk_snapshot(tmp_path) == before
    assert not target.exists()


@pytest.mark.parametrize("days", [0, -1])
def test_070j_c09_invalid_days_raise_directly(tmp_path: Path, days: int) -> None:
    """Protects direct selector rejection of zero and negative ages."""
    from scripts.prune_runtime_retention import select_suite_artifacts

    with pytest.raises(ValueError):
        select_suite_artifacts(tmp_path, days)


def test_070j_c09_an_existing_list_is_not_overwritten(tmp_path: Path) -> None:
    """Protects an existing approved-list file from overwrite."""
    root = _070j_root(tmp_path)
    list_path = tmp_path / "approved.jsonl"
    list_path.write_bytes(b"keep these bytes\n")
    before = list_path.read_bytes()
    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        != 0
    )
    assert list_path.read_bytes() == before


def test_070j_c11_a_failed_notification_removal_still_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Protects propagation of notification removal failures from prune."""
    import scripts.prune_runtime_retention as mod

    archive = tmp_path / ".agent" / "collaboration" / "archive"
    archive.mkdir(parents=True)
    notification = archive / "notifications_test.md"
    notification.write_text("notification", encoding="utf-8")
    selection = mod.select_all(tmp_path, {"keep_notification_archives": 0})

    def fail(_path: Path, *_args, **_kwargs) -> None:
        raise PermissionError("simulated notification removal failure")

    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(PermissionError):
        mod.prune(selection, apply=True)
    assert notification.exists()


def test_070j_c13_an_unreadable_candidate_is_left_out_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects omission, naming, and nonzero status for an unreadable candidate."""
    from scripts.flight.p7_common import load_approved_list, sha256_file

    root = _070j_root(tmp_path)
    unreadable = _070j_old(root / "heartbeat-999999999.jsonl")
    readable = _070j_old(root / "hang-999999998.txt")
    list_path = tmp_path / "approved.jsonl"
    original_open = Path.open

    def fail_one(path: Path, *args, **kwargs):
        if path == unreadable and args and args[0] == "rb":
            raise PermissionError("simulated unreadable candidate")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_one)
    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        != 0
    )
    captured = capsys.readouterr()
    assert unreadable.name in captured.err
    entries = load_approved_list(list_path, sha256_file(list_path))
    assert {entry["rel"] for entry in entries} == {readable.name}


@pytest.mark.skipif(os.name != "nt", reason="Windows device-path contract")
@pytest.mark.parametrize("layout", ["direct", "nested"])
def test_070l_c01_device_path_inside_pytest_safe_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture, layout: str
) -> None:
    """Protects the pytest-safe boundary when the list uses a device path."""
    root = _070j_root(tmp_path)
    absolute_root = str(root.absolute())
    if layout == "direct":
        raw_destination = f"{absolute_root}\\approved.jsonl"
    else:
        (root / "nested").mkdir()
        raw_destination = f"{absolute_root}\\nested\\approved.jsonl"
    destination = "\\\\?\\" + raw_destination
    before = _070j_disk_snapshot(tmp_path)

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            destination,
        )
        != 0
    )
    assert "outside pytest-safe" in capsys.readouterr().err
    assert _070j_disk_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "layout",
    [
        "normal",
        pytest.param(
            "device",
            marks=pytest.mark.skipif(
                os.name != "nt", reason="Windows device-path contract"
            ),
        ),
        "sibling",
        "dotdot",
        "missing-root",
    ],
)
def test_070l_c02_outside_destination_is_still_accepted(
    tmp_path: Path, layout: str
) -> None:
    """Protects accepted list destinations outside pytest-safe, including lookalikes."""
    if layout == "missing-root":
        (tmp_path / ".agent").mkdir()
        root = tmp_path / ".agent" / "runtime" / "pytest-safe"
        assert not root.exists()
        destination = tmp_path / "approved.jsonl"
    else:
        root = _070j_root(tmp_path)
        if layout == "normal":
            destination = tmp_path / "approved.jsonl"
        elif layout == "device":
            destination = Path(
                "\\\\?\\" + str((tmp_path / "approved.jsonl").absolute())
            )
        elif layout == "dotdot":
            destination = root / ".." / "approved.jsonl"
        else:
            destination = (
                tmp_path / ".agent" / "runtime" / "pytest-safe-lists" / "approved.jsonl"
            )
            destination.parent.mkdir()

    before_safe = _070j_disk_snapshot(root) if layout == "dotdot" else []
    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(destination),
        )
        == 0
    )
    assert destination.read_text(encoding="utf-8") == ""
    if layout == "dotdot":
        assert _070j_disk_snapshot(root) == before_safe


def _070l_mock_tasklist(
    monkeypatch: pytest.MonkeyPatch,
    *,
    output: str | None = None,
    returncode: int = 0,
    failure: BaseException | None = None,
) -> None:
    """Install a deterministic tasklist subprocess replacement for WOT-2026-070l."""
    import shutil
    import subprocess as child_subprocess

    monkeypatch.setattr(shutil, "which", lambda _name: "tasklist")

    def fake_run(*_args, **_kwargs):
        if failure is not None:
            raise failure
        tasklist_output = output if output is not None else f'"python","{os.getpid()}"'
        return child_subprocess.CompletedProcess([], returncode, tasklist_output, "")

    monkeypatch.setattr(child_subprocess, "run", fake_run)


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
@pytest.mark.parametrize(
    "kind", ["missing", "oserror", "timeout", "status", "empty", "no-self"]
)
def test_070l_c03_failed_tasklist_is_reported_without_a_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    kind: str,
) -> None:
    """Protects reporting and no-write behavior for every basic tasklist failure."""
    import shutil
    import subprocess as child_subprocess

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    list_path = tmp_path / "approved.jsonl"
    if kind == "missing":
        monkeypatch.setattr(shutil, "which", lambda _name: None)
    elif kind == "oserror":
        _070l_mock_tasklist(monkeypatch, failure=OSError("tasklist unavailable"))
    elif kind == "timeout":
        _070l_mock_tasklist(
            monkeypatch, failure=child_subprocess.TimeoutExpired("tasklist", 30)
        )
    elif kind == "status":
        _070l_mock_tasklist(monkeypatch, returncode=1)
    elif kind == "empty":
        _070l_mock_tasklist(monkeypatch, output="")
    else:
        _070l_mock_tasklist(monkeypatch, output='"python","123456789"')

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        != 0
    )
    assert "tasklist" in capsys.readouterr().err
    assert not list_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
@pytest.mark.parametrize("bad_row", ["", '"python"', '"python","not-a-pid"'])
def test_070l_c04_malformed_tasklist_row_is_reported_without_a_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    bad_row: str,
) -> None:
    """Protects reporting and no-write behavior for malformed tasklist rows."""
    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    list_path = tmp_path / "approved.jsonl"
    output = f'"python","{os.getpid()}"\n{bad_row}\n"python","123456789"'
    _070l_mock_tasklist(monkeypatch, output=output)

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        != 0
    )
    assert "tasklist" in capsys.readouterr().err
    assert not list_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
def test_070l_c05_csv_error_is_reported_without_traceback_or_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects reporting and no-write behavior for a real CSV field-size error."""
    import csv

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    list_path = tmp_path / "approved.jsonl"
    oversized = "x" * (csv.field_size_limit() + 1)
    _070l_mock_tasklist(
        monkeypatch, output=f'"{oversized}","1"\n"python","{os.getpid()}"'
    )

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        != 0
    )
    captured = capsys.readouterr()
    assert "tasklist" in captured.err
    assert "Traceback" not in captured.err
    assert not list_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
def test_070l_c06_tasklist_failure_without_list_is_not_sticky(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects one-run tasklist failure reporting when no output list is requested."""
    import shutil

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert _070j_cli(root, "--dry-run", "--heartbeat-days", "7") != 0
    assert "tasklist" in capsys.readouterr().err

    _070l_mock_tasklist(monkeypatch)
    assert _070j_cli(root, "--dry-run", "--heartbeat-days", "7") == 0
    assert capsys.readouterr().err == ""


def test_070l_c07_recent_artifacts_do_not_query_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects the no-query path when no artifact is old enough to inspect."""
    import scripts.prune_runtime_retention as mod

    root = _070j_root(tmp_path)
    _070j_old(root / "heartbeat-999999999.jsonl", age_days=0)
    list_path = tmp_path / "approved.jsonl"

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("process lookup must not run without old artifacts")

    monkeypatch.setattr(mod, "_alive_pids_windows", fail_if_called)
    monkeypatch.setattr(mod, "_pid_is_alive", fail_if_called)
    if os.name == "nt":
        import shutil

        monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        == 0
    )
    assert capsys.readouterr().err == ""
    assert list_path.read_text(encoding="utf-8") == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist contract")
def test_070l_c08_good_tasklist_lists_only_dead_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects exclusion of live PIDs after a valid tasklist query."""
    import json

    root = _070j_root(tmp_path)
    _070j_old(root / f"heartbeat-{os.getpid()}.jsonl")
    dead = _070j_old(root / "hang-999999999.txt")
    list_path = tmp_path / "approved.jsonl"
    _070l_mock_tasklist(
        monkeypatch, output=f'"python","{os.getpid()}"\n"python","123456789"'
    )

    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        == 0
    )
    assert capsys.readouterr().err == ""
    records = [json.loads(line) for line in list_path.read_text().splitlines()]
    assert [record["rel"] for record in records] == [dead.name]


@pytest.mark.skipif(os.name == "nt", reason="POSIX process contract")
def test_070l_c10_posix_permission_doubt_stays_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Protects POSIX PermissionError-as-alive and ProcessLookupError-as-dead behavior."""
    import json

    root = _070j_root(tmp_path)
    alive = _070j_old(root / "heartbeat-111111111.jsonl")
    dead = _070j_old(root / "hang-222222222.txt")
    list_path = tmp_path / "approved.jsonl"

    def fake_kill(pid: int, _signal: int) -> None:
        if pid == 111111111:
            raise PermissionError(pid)
        raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", fake_kill)
    assert (
        _070j_cli(
            root,
            "--dry-run",
            "--heartbeat-days",
            "7",
            "--heartbeat-list",
            str(list_path),
        )
        == 0
    )
    assert capsys.readouterr().err == ""
    records = [
        json.loads(line) for line in list_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [record["rel"] for record in records] == [dead.name]
    assert alive.name not in {record["rel"] for record in records}


# ═══════════════════════════════════════════════════════════════════════════
# WOT-2026-013v: reviews/ recency semantics are DIRECTORY mtime (made explicit)
# ═══════════════════════════════════════════════════════════════════════════


def _help_text() -> str:
    """The real --help output of the CLI (subprocess, no live workspace dep)."""
    result = subprocess.run(
        [
            sys.executable,
            str(_MOTOR_ROOT / "scripts" / "prune_runtime_retention.py"),
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


class TestRuntimeRetentionDocs:
    """Nominal barriers locking the documented recency semantics of reviews/."""

    def test_help_makes_directory_mtime_semantics_explicit(self) -> None:
        """The --help must state that reviews/ is ranked by the DIRECTORY mtime.

        Regression barrier: if the help stops spelling out "DIRECTORY" mtime for
        reviews, the ambiguity returns and this test FAILS.
        """
        help_text = _help_text().lower()
        assert "directory" in help_text
        # The reviews keep-flag specifically must tie "review dirs" to dir mtime.
        assert "review dirs" in help_text
        # Must explicitly disclaim the per-nested-file reading.
        assert "newest file inside" in help_text

    def test_reviews_semantics_do_not_claim_last_logical_attempt(self) -> None:
        """The help/docstring must NOT (re)claim a 'last logical attempt' or
        per-inner-file semantics for reviews/.

        Regression barrier: any wording that sells reviews recency as the newest
        nested file / last logical attempt (without the explicit DIRECTORY
        qualifier) FAILS this test.
        """
        from scripts import prune_runtime_retention as mod

        sources = [_help_text(), mod.__doc__ or ""]
        for src in sources:
            low = src.lower()
            # If "last logical attempt" appears at all, it must appear only as the
            # NEGATED form ("not ... last logical attempt"), never as a claim.
            if "last logical attempt" in low:
                assert (
                    "not the most recent file inside" in low or "not the newest" in low
                ), src
            # A bare "newest file inside the dir" claim is only allowed when negated.
            if "newest file inside the dir" in low:
                assert "not the newest file inside the dir" in low, src


# ═══════════════════════════════════════════════════════════════════════════
# WOT-2026-036a: the prune is CABLED inside
# agent_controller.archive_old_notifications(), not just invocable standalone.
# ═══════════════════════════════════════════════════════════════════════════


class TestControllerArchiveWiresThePrune:
    """Contract-test that EXERCISES the wired path (not the standalone CLI).

    Mutation: if the `select_all`/`prune` invocation is removed from
    archive_old_notifications(), snapshots accumulate unbounded (>10) and this
    test FAILS.
    """

    def _import_controller(self):
        agent_dir = _MOTOR_ROOT / ".agent"
        if str(agent_dir) not in sys.path:
            sys.path.insert(0, str(agent_dir))
        import agent_controller

        return agent_controller

    def test_archiving_prunes_old_snapshots_to_keep_10_newest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fixture: 14 pre-existing notifications_*.md snapshots (ascending
        mtime) + a live notifications.md with >20 entries (forces a NEW
        archive to be written by archive_old_notifications() itself). After
        the call: exactly 10 snapshots remain on disk, and they are the 10
        NEWEST (the 4 oldest pre-existing snapshots are gone; the freshly
        written one survives; the 5 next-oldest pre-existing ones are pruned
        to make room)."""
        controller = self._import_controller()

        collab = tmp_path / ".agent" / "collaboration"
        archive_dir = collab / "archive"
        archive_dir.mkdir(parents=True)
        base = time.time()

        # 14 pre-existing snapshots, strictly ascending mtime (oldest -> newest),
        # ALL stamped in the past relative to `base` so the snapshot written
        # moments from now by archive_old_notifications() (real wall-clock mtime)
        # is unambiguously the newest of the 15 candidates.
        pre_existing_names = [f"notifications_pre_{i:02d}.md" for i in range(14)]
        pre_existing_mtimes: dict[str, float] = {}
        for i, name in enumerate(pre_existing_names):
            stamp = base - 1000 + i
            _touch_with_mtime(archive_dir / name, stamp)
            pre_existing_mtimes[name] = stamp

        # Live notifications.md: >20 entries triggers archiving.
        entries = [f"Entry {i}" for i in range(25)]
        notifications_content = (
            "# Registro de Notificaciones\n\n---\n\n" + "\n\n---\n\n".join(entries)
        )
        notifications_path = collab / "notifications.md"
        notifications_path.write_text(notifications_content, encoding="utf-8")

        # Redirect the controller's lazy path singletons at the hermetic tmp tree
        # (mirrors how NOTIFICATIONS/ARCHIVE_DIR/PROJECT_ROOT are consumed inside
        # archive_old_notifications(): plain Path objects satisfy every operation
        # the function performs on them).
        monkeypatch.setattr(controller, "NOTIFICATIONS", notifications_path)
        monkeypatch.setattr(controller, "ARCHIVE_DIR", archive_dir)
        monkeypatch.setattr(controller, "PROJECT_ROOT", tmp_path)

        result = controller.archive_old_notifications()

        assert result is not None, "archiving must have run (>20 entries)"
        new_archive = Path(result)
        assert new_archive.exists(), "the newly written snapshot must exist"

        remaining = sorted(archive_dir.glob("notifications_*.md"))
        # DoD (b): exactly 10 remain, never unbounded accumulation.
        assert len(remaining) == 10, (
            f"expected exactly 10 notifications_*.md snapshots after prune, "
            f"got {len(remaining)}: {[p.name for p in remaining]}"
        )

        # The newest-kept set is deterministic: the 15 candidates (14 pre-existing
        # + 1 freshly written) ranked by mtime, keep the top 10. Use the mtimes
        # RECORDED at stamp time (not re-read from disk): the pruned files no
        # longer exist by the time this assertion runs.
        candidate_mtimes = dict(pre_existing_mtimes)
        candidate_mtimes[new_archive.name] = new_archive.stat().st_mtime

        expected_kept = set(
            sorted(candidate_mtimes, key=lambda n: candidate_mtimes[n], reverse=True)[
                :10
            ]
        )
        actual_kept = {p.name for p in remaining}
        assert actual_kept == expected_kept, (
            f"kept snapshots must be the 10 newest by mtime.\n"
            f"expected: {sorted(expected_kept)}\nactual:   {sorted(actual_kept)}"
        )
        # The just-written snapshot (newest by construction) must survive.
        assert new_archive.name in actual_kept

        # The 4 oldest pre-existing snapshots must be gone (14 + 1 new - 10 kept
        # = 5 pruned; the oldest 5 of the 14 pre-existing ones).
        oldest_5 = pre_existing_names[:5]
        for name in oldest_5:
            assert not (archive_dir / name).exists(), f"{name} should have been pruned"

    def test_prune_failure_is_best_effort_and_does_not_break_archiving(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DoD (c): a prune failure must NOT break archiving. Force select_all to
        raise and confirm archive_old_notifications() still returns the new
        archive path (archiving succeeded despite the prune blowing up)."""
        controller = self._import_controller()

        collab = tmp_path / ".agent" / "collaboration"
        archive_dir = collab / "archive"
        archive_dir.mkdir(parents=True)

        entries = [f"Entry {i}" for i in range(25)]
        notifications_content = (
            "# Registro de Notificaciones\n\n---\n\n" + "\n\n---\n\n".join(entries)
        )
        notifications_path = collab / "notifications.md"
        notifications_path.write_text(notifications_content, encoding="utf-8")

        monkeypatch.setattr(controller, "NOTIFICATIONS", notifications_path)
        monkeypatch.setattr(controller, "ARCHIVE_DIR", archive_dir)
        monkeypatch.setattr(controller, "PROJECT_ROOT", tmp_path)

        def _boom(*_args, **_kwargs):
            raise RuntimeError("simulated prune failure")

        monkeypatch.setattr(
            "scripts.prune_runtime_retention.select_all",
            _boom,
        )

        result = controller.archive_old_notifications()

        assert result is not None
        assert Path(result).exists(), (
            "archiving must succeed even when the prune call raises"
        )
