# WT-2026-232a: Tests for motor-aware scope gate in mark-ready.
# All tests use real git repos in tmp_path with monkeypatched globals.

from __future__ import annotations

import json
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest

from tests.test_pre_handoff_guard import init_git_repo


GIT_BIN = "git"


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [GIT_BIN, *args], capture_output=True, text=True, cwd=cwd, timeout=30
    )


def _create_file(repo: Path, rel: str, content: str = "content") -> Path:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    return f


def _create_work_plan(
    plan_dir: Path, ticket_id: str = "WT-2026-232a", flt_paths: list[str] | None = None
) -> Path:
    """Create work_plan.md with Files Likely Touched section."""
    flt = flt_paths or [".agent/agent_controller.py"]
    flt_lines = "\n".join(f"- `{p}`" for p in flt)
    wp = plan_dir / "work_plan.md"
    wp.write_text(
        f"# Work Plan\n\n"
        f"## Metadata\n"
        f"- **ID:** {ticket_id}\n"
        f"- **Estado:** APPROVED\n"
        f"- **deliverable_type:** code\n\n"
        f"## Files Likely Touched\n{flt_lines}\n"
    )
    return wp


def _setup_multi_repo(
    tmp_path: Path,
    ticket_id: str = "WT-2026-232a",
    motor_flt: list[str] | None = None,
) -> tuple[Path, Path, Path, Path, str]:
    """Create motor + dest repos with work_plan and exec_log.

    Returns (motor, dest, work_plan_path, exec_log_path, plan_content).
    """
    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)

    flt = motor_flt or [".agent/agent_controller.py"]
    wp = _create_work_plan(collab_dir, ticket_id, flt)
    exec_log = collab_dir / "execution_log.md"
    exec_log.write_text("# Execution Log\n\n**Estado:** IN_PROGRESS\n\n")
    runtime_dir = dest / ".agent" / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)

    # WOT-2026-009g: work_plan.md must be committed before handoff
    _git(["add", str(wp)], cwd=dest)
    _git(["commit", "-m", f"add work_plan for {ticket_id}"], cwd=dest)

    plan_content = wp.read_text()
    return motor, dest, wp, exec_log, plan_content


def _monkeypatch_mark_ready(
    monkeypatch,
    agent_controller,
    motor: Path,
    dest: Path,
    wp: Path,
    exec_log: Path,
    plan_content: str,
    plan_id: str = "WT-2026-232a",
) -> None:
    """Set up standard monkeypatches for testing _handle_mark_ready.

    Disables bus, evidence gates, pre-handoff guard, and side-effect emissions
    so the scope gate logic can be tested in isolation.
    """
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    # WOT-2026-011h: --mark-ready now resolves check_archive_rename_complete from
    # _MOTOR_ROOT/scripts; the patched motor must carry the real detector or the
    # new fail-closed guard (correctly) blocks. Seed it from the real motor.
    import shutil as _shutil

    real_motor_root = Path(agent_controller.__file__).resolve().parent.parent
    (motor / "scripts").mkdir(parents=True, exist_ok=True)
    _shutil.copy2(
        real_motor_root / "scripts" / "delivery_hygiene_check.py",
        motor / "scripts" / "delivery_hygiene_check.py",
    )
    monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
    monkeypatch.setattr(
        agent_controller,
        "_load_mark_ready_context",
        lambda: (plan_content, exec_log.read_text(), plan_id),
    )
    monkeypatch.setattr(
        agent_controller,
        "_ensure_active_builder_round",
        lambda *a, **kw: (True, None, None),
    )
    monkeypatch.setattr(
        agent_controller,
        "_check_implementation_evidence",
        lambda *a, **kw: [],
    )
    monkeypatch.setattr(
        agent_controller,
        "_run_pre_handoff_guard",
        lambda *a, **kw: {"valid": True},
    )
    monkeypatch.setattr(agent_controller, "_emit_builder_exit", lambda *a, **kw: None)
    monkeypatch.setattr(
        agent_controller, "_sync_mark_ready_targets", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        agent_controller, "_reset_circuit_breaker", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        agent_controller, "_release_builder_lock", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        agent_controller, "_auto_archive_closed_artifacts", lambda: None
    )


def _create_checkpoint(
    motor: Path, file_rel: str, ticket_id: str, content: str = "code"
) -> None:
    """Create a tracked file, commit it with ticket_id, and tag as checkpoint."""
    f = _create_file(motor, file_rel, content)
    _git(["add", str(f)], cwd=motor)
    _git(["commit", "-m", f"feat({ticket_id}): implement {file_rel}"], cwd=motor)
    _git(
        ["tag", "-a", f"checkpoint/review-{ticket_id}", "-m", f"M3 for {ticket_id}"],
        cwd=motor,
    )


# ---------------------------------------------------------------------------
# TP-01: motor commit inside FLT -> mark-ready passes without --scope-override
# ---------------------------------------------------------------------------


class TestMotorScopeInsideFLT:
    """TP-01: productive motor changes within FLT -> mark-ready passes."""

    def test_motor_commit_inside_flt_passes(self, tmp_path: Path, monkeypatch) -> None:
        """Motor checkpoint with files inside FLT passes mark-ready."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)
        _create_checkpoint(motor, ".agent/agent_controller.py", "WT-2026-232a")

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        # Should pass without scope-override
        assert result == 0, f"Expected 0 (pass), got {result}"

    def test_motor_commit_inside_flt_json_output(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Verify JSON output contains marked_ready status."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)
        _create_checkpoint(motor, ".agent/agent_controller.py", "WT-2026-232a")

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        old_stdout = sys.stdout
        captured = StringIO()
        sys.stdout = captured
        try:
            result = agent_controller._handle_mark_ready(
                scope_override=None, json_output=True, force_mode=False
            )
        finally:
            sys.stdout = old_stdout

        assert result == 0
        output = json.loads(captured.getvalue().strip())
        assert output["status"] == "marked_ready"


# ---------------------------------------------------------------------------
# TP-02: motor commit outside FLT -> blocks with motor-relative paths
# ---------------------------------------------------------------------------


class TestMotorScopeOutsideFLT:
    """TP-02: motor checkpoint with files outside FLT -> blocks."""

    def test_motor_commit_outside_flt_blocks(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        """Motor checkpoint outside FLT blocks showing motor-relative paths."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(
            tmp_path, motor_flt=[".agent/agent_controller.py"]
        )
        # Create checkpoint touching a file NOT in FLT
        _create_checkpoint(motor, "src/outside.py", "WT-2026-232a")

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 1, f"Expected 1 (blocked), got {result}"
        captured = capsys.readouterr()
        assert (
            "outside Files Likely Touched" in captured.out or "outside" in captured.out
        )

    def test_motor_commit_outside_flt_remediation_in_payload(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Verify that the HANDOFF_BLOCKED event includes the remediation message."""
        from unittest.mock import MagicMock

        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(
            tmp_path, motor_flt=[".agent/agent_controller.py"]
        )
        # Create checkpoint touching a file NOT in FLT
        _create_checkpoint(motor, "src/outside.py", "WT-2026-232a")

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        # Re-enable bus and mock it as requested
        monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", True)
        mock_bus = MagicMock()
        monkeypatch.setattr(agent_controller, "event_bus", mock_bus)

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 1

        # Check for HANDOFF_BLOCKED event in the bus
        handoff_blocked_calls = [
            call
            for call in mock_bus.emit.call_args_list
            if call.kwargs.get("event_type") == "HANDOFF_BLOCKED"
        ]
        assert len(handoff_blocked_calls) > 0, "No HANDOFF_BLOCKED event emitted"

        payload = handoff_blocked_calls[0].kwargs["payload"]
        assert "remediation" in payload, "Payload missing 'remediation' key"
        assert "--scope-override" in payload["remediation"], (
            f"Remediation message did not mention --scope-override: {payload['remediation']}"
        )


# ---------------------------------------------------------------------------
# TP-03: no motor evidence -> blocks
# ---------------------------------------------------------------------------


class TestMotorNoEvidence:
    """TP-03: no motor checkpoint or evidence -> blocks."""

    def test_no_motor_checkpoint_blocks(self, tmp_path: Path, monkeypatch) -> None:
        """No checkpoint tag exists; mark-ready blocks."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)
        # Motor has a commit but NO checkpoint tag
        _create_file(motor, ".agent/agent_controller.py", "code")
        _git(["add", "."], cwd=motor)
        _git(["commit", "-m", "feat: implement without checkpoint"], cwd=motor)

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 1, f"Expected 1 (blocked), got {result}"

    def test_ancestor_checkpoint_with_real_delivery_passes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-019q: an ancestor (non-HEAD) checkpoint with a real,
        non-empty delivery now passes mark-ready. The commit stacked on top
        (`feat: commit after checkpoint`) has no ticket_id in its subject, so
        the contiguous walk from the checkpoint's own commit stops there and
        recovers only the checkpoint's own file, not the topmost commit's."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)
        _create_checkpoint(motor, ".agent/agent_controller.py", "WT-2026-232a")
        _create_file(motor, "README.md", "post-checkpoint change")
        _git(["add", "."], cwd=motor)
        _git(["commit", "-m", "feat: commit after checkpoint"], cwd=motor)

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 0, f"Expected 0 (real delivery, non-HEAD passes), got {result}"


# ---------------------------------------------------------------------------
# TP-04: FLT resolved against motor, not destination
# ---------------------------------------------------------------------------


class TestFLTResolvedMotorRelative:
    """TP-04: FLT parsing resolves motor-relative paths."""

    def test_flt_not_resolved_against_destination(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Destination has homonymous file but motor checkpoint uses motor-relative FLT."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)

        # Create homonymous file in destination (shouldn't affect scope)
        _create_file(dest, ".agent/agent_controller.py", "dest version")

        # Motor checkpoint touches .agent/agent_controller.py (motor-relative FLT)
        _create_checkpoint(motor, ".agent/agent_controller.py", "WT-2026-232a")

        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 0, f"Expected 0 (pass), got {result}"


# ---------------------------------------------------------------------------
# TP-05: stale/historical ticket commit not at checkpoint -> blocks
# ---------------------------------------------------------------------------


class TestStaleCommitRejected:
    """TP-05: historical commit with ticket_id but no valid checkpoint -> blocks."""

    def test_stale_commit_not_at_checkpoint_blocks(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Checkpoint tag exists but points to a stale commit not reachable from HEAD."""
        import agent_controller

        motor, dest, wp, exec_log, plan_content = _setup_multi_repo(tmp_path)

        # Create commit on a branch that is NOT merged
        _git(["checkout", "-b", "stale-branch"], cwd=motor)
        _create_checkpoint(motor, "src/stale.py", "WT-2026-232a")

        # Go back to main branch and create divergent history
        _git(["checkout", "main"], cwd=motor)
        _create_file(motor, "README.md", "new content")
        _git(["add", "."], cwd=motor)
        _git(["commit", "-m", "divergent change on main"], cwd=motor)

        # The checkpoint tag from stale-branch is NOT an ancestor of HEAD
        _monkeypatch_mark_ready(
            monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
        )

        result = agent_controller._handle_mark_ready(
            scope_override=None, json_output=True, force_mode=False
        )
        assert result == 1, f"Expected 1 (blocked), got {result}"


# ---------------------------------------------------------------------------
# Regression: WT-2026-231a pre-handoff still works
# ---------------------------------------------------------------------------


class TestRegressionPreHandoff:
    """Regression: pre-handoff still commits and tags motor."""

    def test_pre_handoff_still_commits_motor(self, tmp_path: Path, monkeypatch) -> None:
        """Pre-handoff commits motor changes within FLT (WT-2026-231a regression)."""
        import agent_controller

        motor, dest, wp, exec_log, _plan_content = _setup_multi_repo(tmp_path)

        # Create tracked productive file inside FLT, then modify it
        tracked = _create_file(motor, ".agent/agent_controller.py", "original")
        _git(["add", str(tracked)], cwd=motor)
        _git(["commit", "-m", "add tracked file"], cwd=motor)
        tracked.write_text("def new_handler(): pass")

        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
        monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
        monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
        # Bypass stale-Builder-shell guard so test works regardless of
        # AGENT_BUILDER_TICKET in the calling shell (same pattern as
        # _monkeypatch_mark_ready uses for mark-ready tests).
        monkeypatch.setattr(
            agent_controller,
            "_ensure_active_builder_round",
            lambda *a, **kw: (True, None, None),
        )

        result = agent_controller._handle_pre_handoff(json_output=True)

        assert result == 0, f"Expected 0 (committed), got {result}"

        # Verify commit exists in motor with ticket ID
        log = _git(["log", "--oneline", "-5"], cwd=motor)
        assert "WT-2026-232a" in log.stdout, (
            f"Expected ticket ID in commit message, got:\n{log.stdout}"
        )

        # Verify checkpoint tag exists
        tag_check = _git(["rev-parse", "checkpoint/review-WT-2026-232a"], cwd=motor)
        assert tag_check.returncode == 0, "Checkpoint tag should exist"


# ---------------------------------------------------------------------------
# Unit test for _resolve_motor_checkpoint_files
# ---------------------------------------------------------------------------


class TestResolveMotorCheckpointFiles:
    """Direct unit tests for _resolve_motor_checkpoint_files helper."""

    def test_valid_checkpoint_returns_files(self, tmp_path: Path) -> None:
        """Valid checkpoint tag returns the files from that commit."""
        import agent_controller

        motor = tmp_path / "motor"
        init_git_repo(motor)

        _create_checkpoint(motor, "src/feature.py", "TICKET-1")

        valid, files, error = agent_controller._resolve_motor_checkpoint_files(
            motor, "TICKET-1"
        )
        assert valid, f"Expected valid checkpoint, got error: {error}"
        assert "src/feature.py" in files, f"Expected src/feature.py in {files}"

    def test_checkpoint_includes_contiguous_ticket_commits(
        self, tmp_path: Path
    ) -> None:
        """Scope evidence includes every contiguous ticket commit before the tag."""
        import agent_controller

        motor = tmp_path / "motor"
        init_git_repo(motor)

        _create_file(motor, "src/outside.py", "first")
        _git(["add", "."], cwd=motor)
        _git(["commit", "-m", "feat(TICKET-1): first delivery commit"], cwd=motor)
        _create_checkpoint(motor, "src/inside.py", "TICKET-1")

        valid, files, error = agent_controller._resolve_motor_checkpoint_files(
            motor, "TICKET-1"
        )

        assert valid, error
        assert files == {"src/outside.py", "src/inside.py"}

    def test_missing_tag_returns_invalid(self, tmp_path: Path) -> None:
        """Missing checkpoint tag returns invalid."""
        import agent_controller

        motor = tmp_path / "motor"
        init_git_repo(motor)

        valid, _files, error = agent_controller._resolve_motor_checkpoint_files(
            motor, "NONEXISTENT"
        )
        assert not valid
        assert "not found" in error

    def test_non_ancestor_tag_returns_invalid(self, tmp_path: Path) -> None:
        """Tag pointing to non-ancestor commit returns invalid."""
        import agent_controller

        motor = tmp_path / "motor"
        init_git_repo(motor)

        # Create commit on detached branch, tag it, then diverge.
        # Capture the default branch first: git init yields main or master
        # depending on host config (CI runners default to master), and a
        # silent failed checkout would put the divergent commit ON TOP of
        # the tag, turning this into the wrong scenario.
        base_branch = _git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=motor
        ).stdout.strip()
        _git(["checkout", "-b", "orphan-branch"], cwd=motor)
        _create_checkpoint(motor, "src/orphan.py", "TICKET-1")
        checkout = _git(["checkout", base_branch], cwd=motor)
        assert checkout.returncode == 0, checkout.stderr
        _create_file(motor, "README.md", "divergent")
        _git(["add", "."], cwd=motor)
        _git(["commit", "-m", "divergent change"], cwd=motor)

        valid, _files, error = agent_controller._resolve_motor_checkpoint_files(
            motor, "TICKET-1"
        )
        assert not valid
        assert "not an ancestor" in error

    def test_ancestor_not_head_with_real_delivery_is_valid(
        self, tmp_path: Path
    ) -> None:
        """WOT-2026-019q: a tag on an older ancestor commit (not HEAD) is now
        valid when its own commit's subject contains the ticket_id and the
        contiguous walk from that commit recovers a non-empty file set. The
        walk starts at the tag's own commit (not HEAD), so it never reaches
        src/newer.py even though the commit stacked on top also happens to
        contain the ticket_id in its subject."""
        import agent_controller

        motor = tmp_path / "motor"
        init_git_repo(motor)

        _create_checkpoint(motor, "src/base.py", "TICKET-1")
        _create_file(motor, "src/newer.py", "newer")
        _git(["add", "."], cwd=motor)
        _git(
            ["commit", "-m", "feat(TICKET-1): newer commit after checkpoint"],
            cwd=motor,
        )

        valid, files, error = agent_controller._resolve_motor_checkpoint_files(
            motor, "TICKET-1"
        )
        assert valid, error
        assert files == {"src/base.py"}


class TestFallbackCheckpointMotor:
    """Fallback only repairs a missing destination checkpoint."""

    def test_dirty_tree_remains_blocked(self, tmp_path: Path, monkeypatch) -> None:
        """A motor checkpoint must not hide an independent dirty-tree failure."""
        import agent_controller

        motor = tmp_path / "motor"
        dest = tmp_path / "dest"
        init_git_repo(motor)
        init_git_repo(dest)
        _create_checkpoint(motor, "src/feature.py", "WT-2026-232a")
        monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
        monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)

        result = agent_controller._fallback_checkpoint_motor(
            {
                "valid": False,
                "missing_checkpoint": True,
                "dirty_tree": True,
                "dirty_files": ["uncommitted.py"],
            },
            "WT-2026-232a",
        )

        assert result["valid"] is False
        assert result["missing_checkpoint"] is True
        assert result["dirty_tree"] is True


@pytest.mark.parametrize(
    ("flt", "file_rel", "has_error"),
    [
        (["reports/"], "reports/x.py", False),
        (["reports/"], "src/x.py", True),
        (["reports/"], "src/reports", True),
        (["reports\\"], "src/reports", True),
        (["otra/x.py"], "src/x.py", False),
    ],
)
def test_589a_evidencia_carpeta(
    tmp_path: Path, monkeypatch, flt: list[str], file_rel: str, has_error: bool
) -> None:
    """Before: evidence contains one checkpoint file and a raw FLT entry.
    During: run the real implementation-evidence checker without its replacement.
    After: only the declared directory child avoids the exact best-effort error.
    """
    import agent_controller

    motor, dest, wp, exec_log, _plan_content = _setup_multi_repo(
        tmp_path, motor_flt=flt
    )
    _create_checkpoint(motor, file_rel, "WT-2026-232a")
    exec_log.write_text("# Execution Log\n\npytest y ruff: passed\n")
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    result = agent_controller._check_implementation_evidence("WT-2026-232a")
    expected = (
        ["No Files Likely Touched match git changes (best-effort)"] if has_error else []
    )
    assert result == expected


@pytest.mark.parametrize(
    ("file_rel", "expected_rc"),
    [("reports/sub/x.py", 0), ("reports_extra/x.py", 1)],
)
def test_589a_checkpoint_cubre_la_carpeta(
    tmp_path: Path, monkeypatch, file_rel: str, expected_rc: int
) -> None:
    """Before: a checkpoint has a file inside or beside reports/. During: mark-ready runs.
    After: only the inside checkpoint returns success.
    """
    import agent_controller

    motor, dest, wp, exec_log, _plan_content = _setup_multi_repo(
        tmp_path, motor_flt=["reports/"]
    )
    _create_checkpoint(motor, file_rel, "WT-2026-232a")
    _monkeypatch_mark_ready(
        monkeypatch, agent_controller, motor, dest, wp, exec_log, _plan_content
    )
    result = agent_controller._handle_mark_ready(
        scope_override=None, json_output=True, force_mode=False
    )
    assert result == expected_rc


def test_589a_validate_no_avisa_de_la_carpeta(tmp_path: Path, monkeypatch) -> None:
    """Before: motor has committed files, then both are modified. During: validate scope.
    After: only the file outside reports/ is warned about, and adding it to FLT clears it.
    """
    import agent_controller

    motor, dest, wp, exec_log, plan_content = _setup_multi_repo(
        tmp_path, motor_flt=["reports/"]
    )
    _create_file(motor, "reports/x.py", "one")
    _create_file(motor, "src/y.py", "one")
    _git(["add", "."], cwd=motor)
    _git(["commit", "-m", "initial files"], cwd=motor)
    _create_file(motor, "reports/x.py", "two")
    _create_file(motor, "src/y.py", "two")
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    errors, warnings = agent_controller._check_scope_for_validate(
        plan_content, "READY_FOR_REVIEW"
    )
    assert errors == []
    assert [
        warning.replace("\\", "/")
        for warning in warnings
        if warning.startswith("Out of scope (motor): ")
    ] == ["Out of scope (motor): src/y.py"]
    plan_content_with_src = plan_content.replace("reports/", "reports/\n- `src/y.py`")
    errors_with_src, warnings_with_src = agent_controller._check_scope_for_validate(
        plan_content_with_src, "READY_FOR_REVIEW"
    )
    assert errors_with_src == []
    assert [
        warning
        for warning in warnings_with_src
        if warning.startswith("Out of scope (motor): ")
    ] == []


def _plan_with_589a_body(plan_content: str, body: str) -> str:
    """Return the existing plan header with the requested FLT body."""
    return plan_content.split("## Files Likely Touched", 1)[0] + (
        "## Files Likely Touched\n" + body + "\n"
    )


@pytest.mark.parametrize(
    ("body", "has_error"),
    [
        ("### repo_destino\n- reports/", True),
        ("- src/a.py\n\nreports/ no se toca", True),
        ("### repo_motor\n- reports/", False),
    ],
)
def test_589a_n4_evidencia_respeta_el_repo(
    tmp_path: Path, monkeypatch, body: str, has_error: bool
) -> None:
    """Before: motor evidence contains reports/x.py and FLT names one repository.
    During: run the real implementation-evidence checker with the rewritten plan.
    After: only a motor directory declaration suppresses the exact scope error.
    """
    import agent_controller

    motor, dest, wp, exec_log, original = _setup_multi_repo(tmp_path)
    plan_content = _plan_with_589a_body(original, body)
    wp.write_text(plan_content)
    _create_checkpoint(motor, "reports/x.py", "WT-2026-232a")
    exec_log.write_text("# Execution Log\n\npytest y ruff: passed\n")
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    result = agent_controller._check_implementation_evidence("WT-2026-232a")
    expected = (
        ["No Files Likely Touched match git changes (best-effort)"] if has_error else []
    )
    assert result == expected, "[n4] evidence scope result mismatch"


@pytest.mark.parametrize(
    ("body", "expected_rc"),
    [("- src/a.py\n\nreports/ no se toca", 1), ("### repo_motor\n- reports/", 0)],
)
def test_589a_n5_checkpoint_no_vale_la_prosa(
    tmp_path: Path, monkeypatch, body: str, expected_rc: int
) -> None:
    """Before: a motor checkpoint contains reports/sub/x.py.
    During: mark-ready evaluates the exact rewritten FLT body.
    After: prose does not authorize the directory, while a motor bullet does.
    """
    import agent_controller

    motor, dest, wp, exec_log, original = _setup_multi_repo(tmp_path)
    plan_content = _plan_with_589a_body(original, body)
    wp.write_text(plan_content)
    _create_checkpoint(motor, "reports/sub/x.py", "WT-2026-232a")
    _monkeypatch_mark_ready(
        monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
    )
    result = agent_controller._handle_mark_ready(
        scope_override=None, json_output=True, force_mode=False
    )
    assert result == expected_rc, "[n5] checkpoint scope result mismatch"


def test_589a_n6_validate_no_vale_la_prosa(tmp_path: Path, monkeypatch) -> None:
    """Before: only reports/x.py is modified in the motor repository.
    During: validate once with prose and once with a motor directory bullet.
    After: prose emits exactly one motor warning and the bullet emits none.
    """
    import agent_controller

    motor, dest, wp, exec_log, original = _setup_multi_repo(tmp_path)
    _create_file(motor, "reports/x.py", "one")
    _git(["add", "."], cwd=motor)
    _git(["commit", "-m", "initial files"], cwd=motor)
    _create_file(motor, "reports/x.py", "two")
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", wp)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    prose = _plan_with_589a_body(original, "- src/a.py\n\nreports/ no se toca")
    errors, warnings = agent_controller._check_scope_for_validate(
        prose, "READY_FOR_REVIEW"
    )
    motor_warnings = [
        w.replace("\\", "/") for w in warnings if w.startswith("Out of scope (motor): ")
    ]
    assert errors == [], "[n6] prose validation errors mismatch"
    assert motor_warnings == ["Out of scope (motor): reports/x.py"], (
        "[n6] prose warning mismatch"
    )
    declared = _plan_with_589a_body(original, "### repo_motor\n- reports/")
    errors_declared, warnings_declared = agent_controller._check_scope_for_validate(
        declared, "READY_FOR_REVIEW"
    )
    assert errors_declared == [], "[n6] declared validation errors mismatch"
    assert [
        w for w in warnings_declared if w.startswith("Out of scope (motor): ")
    ] == [], "[n6] declared warning mismatch"


@pytest.mark.parametrize(
    ("body", "expected_rc"),
    [("### repo_motor\n- reports/", 1), ("### repo_destino\n- reports/", 0)],
)
def test_589a_n10_checkpoint_del_destino_respeta_el_repo(
    tmp_path: Path, monkeypatch, body: str, expected_rc: int
) -> None:
    """Before: a destination checkpoint contains reports/x.py and FLT names one repo.
    During: mark-ready evaluates the destination checkpoint scope.
    After: only the destination subsection authorizes the checkpoint directory.
    """
    import agent_controller

    motor, dest, wp, exec_log, original = _setup_multi_repo(tmp_path)
    plan_content = _plan_with_589a_body(original, body).replace(
        "## Files Likely Touched",
        "**delivery_authority:** repo_destino\n\n## Files Likely Touched",
        1,
    )
    wp.write_text(plan_content)
    _git(["add", str(wp)], cwd=dest)
    _git(["commit", "--amend", "-m", "plan"], cwd=dest)
    _create_checkpoint(dest, "reports/x.py", "WT-2026-232a")
    _monkeypatch_mark_ready(
        monkeypatch, agent_controller, motor, dest, wp, exec_log, plan_content
    )
    result = agent_controller._handle_mark_ready(
        scope_override=None, json_output=True, force_mode=False
    )
    assert result == expected_rc, "[n10] destination checkpoint scope mismatch"
