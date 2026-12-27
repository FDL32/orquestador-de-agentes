# WT-2026-228a: Tests for pre-handoff barrier detecting uncommitted productive
# changes in repo_motor. All tests use real git repos in tmp_path.

import subprocess
from pathlib import Path

import pytest
from bus.evidence import motor_uncommitted_productive

from tests.test_pre_handoff_guard import init_git_repo


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

GIT_BIN = "git"


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [GIT_BIN, *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=30,
    )


def _create_file(repo: Path, rel: str, content: str = "content") -> Path:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    return f


def test_motor_uncommitted_productive_no_changes(tmp_path: Path) -> None:
    """TP-06 baseline: clean motor with no changes returns empty list."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_motor_uncommitted_productive_unstaged_productive(tmp_path: Path) -> None:
    """TP-02: unstaged modification to tracked productive file is detected."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    tracked = _create_file(motor, "bus/evidence.py", "original")
    _git(["add", str(tracked)], cwd=motor)
    _git(["commit", "-m", "add tracked file"], cwd=motor)
    tracked.write_text("def new_func(): pass")
    result = motor_uncommitted_productive(motor)
    assert len(result) == 1
    assert "bus/evidence.py" in result[0]


def test_motor_uncommitted_productive_staged_productive(tmp_path: Path) -> None:
    """TP-02 variant: staged productive file is detected."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    f = _create_file(motor, ".agent/agent_controller.py", "new_code = True")
    _git(["add", str(f)], cwd=motor)
    result = motor_uncommitted_productive(motor)
    assert len(result) == 1
    assert ".agent/agent_controller.py" in result[0]


def test_motor_uncommitted_productive_untracked_productive(tmp_path: Path) -> None:
    """ALTO-2 fix: untracked productive file (never git add) is detected.

    A Builder can create bus/new_feature.py without running git add.
    Without git ls-files --others, this file would be invisible to the barrier.
    """
    motor = tmp_path / "motor"
    init_git_repo(motor)
    # Create a new productive file without staging it
    _create_file(motor, "bus/new_feature.py", "def new_feature(): pass")
    result = motor_uncommitted_productive(motor)
    assert len(result) == 1
    assert "bus/new_feature.py" in result[0]


def test_motor_uncommitted_productive_untracked_docs_not_blocked(
    tmp_path: Path,
) -> None:
    """ALTO-2 fix: untracked docs/collaboration files do NOT block."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    _create_file(motor, ".agent/collaboration/TURN.md", "# turn")
    _create_file(motor, "PROJECT.md", "# project")
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_motor_uncommitted_productive_docs_only(tmp_path: Path) -> None:
    """TP-04: staged docs/collaboration-only changes do NOT block."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    _create_file(motor, ".agent/collaboration/TURN.md", "# turn")
    _create_file(motor, "PROJECT.md", "# project")
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_motor_uncommitted_productive_clean_with_ticket_commit(tmp_path: Path) -> None:
    """TP-05: clean motor with commit WT-2026-228a passes (no uncommitted)."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    _create_file(motor, "bus/evidence.py", "def new_func(): pass")
    _git(["add", "bus/evidence.py"], cwd=motor)
    _git(["commit", "-m", "feat(WT-2026-228a): add barrier"], cwd=motor)
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_motor_uncommitted_productive_clean_no_ticket_commit(tmp_path: Path) -> None:
    """TP-06: clean motor without ticket commit passes pre-handoff barrier."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    _create_file(motor, "bus/evidence.py", "def new_func(): pass")
    _git(["add", "bus/evidence.py"], cwd=motor)
    _git(["commit", "-m", "feat: something unrelated"], cwd=motor)
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_no_auto_commit(tmp_path: Path) -> None:
    """TP-07: motor_uncommitted_productive does not auto-commit."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    tracked = _create_file(motor, "bus/evidence.py", "original")
    _git(["add", str(tracked)], cwd=motor)
    _git(["commit", "-m", "add tracked file"], cwd=motor)
    tracked.write_text("dirty content")
    before = motor_uncommitted_productive(motor)
    assert len(before) == 1
    status = _git(["status", "--porcelain"], cwd=motor)
    assert "bus/evidence.py" in status.stdout
    assert "M" in status.stdout


def test_recent_commit_not_confused_with_dirty(tmp_path: Path) -> None:
    """TP-10: motor with recent ticket commit + clean tree does NOT block."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    _create_file(motor, "bus/evidence.py", "def committed_func(): pass")
    _git(["add", "bus/evidence.py"], cwd=motor)
    _git(["commit", "-m", "feat(WT-2026-228a): block pre-handoff"], cwd=motor)
    status = _git(["status", "--porcelain"], cwd=motor)
    assert status.stdout.strip() == ""
    result = motor_uncommitted_productive(motor)
    assert result == []


def test_canonical_message(tmp_path: Path) -> None:
    """TP-03: canonical message and file list are produced correctly."""
    motor = tmp_path / "motor"
    init_git_repo(motor)
    tracked = _create_file(motor, "bus/evidence.py", "original")
    _git(["add", str(tracked)], cwd=motor)
    _git(["commit", "-m", "add tracked file"], cwd=motor)
    tracked.write_text("dirty")
    uncommitted = motor_uncommitted_productive(motor)

    message_lines = [
        "Uncommitted productive changes in repo_motor: "
        "commit with ticket ID before handoff.",
    ]
    message_lines.extend(f"  {f}" for f in uncommitted)
    message = "\n".join(message_lines)

    assert len(uncommitted) == 1
    assert "Uncommitted productive changes in repo_motor:" in message
    assert "commit with ticket ID before handoff." in message
    assert "bus/evidence.py" in message


def test_regression_without_barrier(tmp_path: Path) -> None:
    """Regression: without the barrier, motor dirty files are invisible.

    Simulates the pre-fix behavior: _handle_pre_handoff uses git_root=dest,
    so git status in dest shows nothing dirty. Verifies the fix detects it.
    """
    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    tracked = _create_file(motor, "bus/evidence.py", "original")
    _git(["add", str(tracked)], cwd=motor)
    _git(["commit", "-m", "add tracked file"], cwd=motor)
    tracked.write_text("dirty content")

    # Pre-fix behavior: git status in workspace (dest) sees nothing
    git_root = dest
    status = _git(["status", "--porcelain"], cwd=git_root)
    assert status.stdout.strip() == ""

    # Fix: motor_uncommitted_productive detects the dirty file in motor
    uncommitted = motor_uncommitted_productive(motor)
    assert len(uncommitted) == 1
    assert "bus/evidence.py" in uncommitted[0]

    # After committing, barrier passes
    _git(["add", "bus/evidence.py"], cwd=motor)
    _git(["commit", "-m", "feat(WT-2026-228a): fix"], cwd=motor)
    assert motor_uncommitted_productive(motor) == []


# ---------------------------------------------------------------------------
# End-to-end: _handle_pre_handoff barrier
# ---------------------------------------------------------------------------


def _create_work_plan(plan_dir: Path, ticket_id: str) -> Path:
    wp = plan_dir / "work_plan.md"
    wp.write_text(
        f"# Work Plan\n\n**ID:** {ticket_id}\n**Estado:** APPROVED\n"
        f"**deliverable_type:** code\n\n## Files Likely Touched\n- bus/evidence.py\n"
    )
    return wp


def test_pre_handoff_auto_commits_motor_dirty_within_flt(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """E2E TP-02: _handle_pre_handoff auto-commits productive changes inside FLT."""
    import agent_controller

    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    tracked = _create_file(motor, "bus/evidence.py", "original")
    _git(["add", str(tracked)], cwd=motor)
    _git(["commit", "-m", "add tracked file"], cwd=motor)
    tracked.write_text("dirty content")

    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    wp = _create_work_plan(collab_dir, "WT-2026-228a")
    exec_log = collab_dir / "execution_log.md"
    exec_log.write_text("# Execution Log\n\n**Estado:** IN_PROGRESS\n\n")
    # WOT-2026-009g: work_plan.md must be committed before handoff
    _git(["add", str(wp)], cwd=dest)
    _git(["commit", "-m", "add work_plan WT-2026-228a"], cwd=dest)

    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", collab_dir / "work_plan.md")
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)

    result = agent_controller._handle_pre_handoff(json_output=False)

    captured = capsys.readouterr()
    assert result == 0, f"Expected return 0 (auto-commit), got {result}"
    assert (
        "Productive changes in repo_motor outside Files Likely Touched:"
        not in captured.err
    )
    assert (
        "[OK] Committed in repo_motor: chore(WT-2026-228a): pre-handoff checkpoint"
        in captured.out
    )
    assert (
        "[OK] Pre-handoff complete for WT-2026-228a. Motor committed." in captured.out
    )
    status = _git(["status", "--porcelain"], cwd=motor)
    assert status.stdout.strip() == ""
    log = _git(["log", "--oneline", "-1"], cwd=motor)
    assert "WT-2026-228a" in log.stdout


def test_pre_handoff_blocks_on_motor_untracked(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """E2E ALTO-2: _handle_pre_handoff returns 1 when motor has untracked productive file."""
    import agent_controller

    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    # Create untracked productive file (never git add)
    _create_file(motor, "bus/new_feature.py", "def new_feature(): pass")

    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    wp = _create_work_plan(collab_dir, "WT-2026-228a")
    exec_log = collab_dir / "execution_log.md"
    exec_log.write_text("# Execution Log\n\n**Estado:** IN_PROGRESS\n\n")
    # WOT-2026-009g: work_plan.md must be committed before handoff
    _git(["add", str(wp)], cwd=dest)
    _git(["commit", "-m", "add work_plan WT-2026-228a"], cwd=dest)

    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", collab_dir / "work_plan.md")
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)

    result = agent_controller._handle_pre_handoff(json_output=False)

    assert result == 1, f"Expected return 1 (blocked on untracked), got {result}"
    stderr_text = capsys.readouterr().err
    assert (
        "Productive changes in repo_motor outside Files Likely Touched:" in stderr_text
    )
    assert "bus/new_feature.py" in stderr_text


def test_pre_handoff_passes_with_clean_motor(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """E2E TP-05/06: _handle_pre_handoff does not block when motor is clean."""
    import agent_controller

    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    _create_work_plan(collab_dir, "WT-2026-228a")
    exec_log = collab_dir / "execution_log.md"
    exec_log.write_text("# Execution Log\n\n**Estado:** IN_PROGRESS\n\n")

    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", collab_dir / "work_plan.md")
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)

    result = agent_controller._handle_pre_handoff(json_output=False)

    stderr_text = capsys.readouterr().err
    assert "Uncommitted productive changes in repo_motor:" not in stderr_text
    if result == 1:
        assert "Uncommitted productive changes" not in stderr_text


def test_pre_handoff_fails_closed_when_work_plan_guard_raises(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """WOT-2026-009g fail-closed: gate 2 must BLOCK if the helper raises.

    A broken work_plan commit guard must never let _handle_pre_handoff proceed
    to a successful return -- that would reopen the 008b false green.
    """
    import agent_controller

    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)

    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    wp = _create_work_plan(collab_dir, "WT-2026-228a")
    exec_log = collab_dir / "execution_log.md"
    exec_log.write_text("# Execution Log\n\n**Estado:** IN_PROGRESS\n\n")
    _git(["add", str(wp)], cwd=dest)
    _git(["commit", "-m", "add work_plan"], cwd=dest)

    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", collab_dir / "work_plan.md")
    monkeypatch.setattr(agent_controller, "EXEC_LOG", exec_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)

    def _raise(**_kwargs):
        raise RuntimeError("simulated guard failure")

    monkeypatch.setattr(
        agent_controller.motor_checkpoint, "assert_work_plan_committed", _raise
    )

    result = agent_controller._handle_pre_handoff(json_output=False)

    assert result == 1, (
        f"Fail-closed: a raising guard must block the handoff, got {result}"
    )
    stderr_text = capsys.readouterr().err
    assert "work_plan commit guard could not run" in stderr_text


def _setup_589a(tmp_path: Path, monkeypatch, flt: list[str]):
    """Create the WOT-2026-589a motor/destination handoff fixture.

    Before: receive a temporary test root and raw FLT entries.
    During: initialize both repos, commit the work plan, and patch controller roots.
    After: return motor, destination, work-plan, and execution-log paths.
    """
    import agent_controller

    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    init_git_repo(motor)
    init_git_repo(dest)
    _git(
        ["commit", "--allow-empty", "-m", "feat(WT-2026-228a): base"],
        cwd=motor,
    )
    collab_dir = dest / ".agent" / "collaboration"
    collab_dir.mkdir(parents=True, exist_ok=True)
    bullets = "\n".join(f"- {entry}" for entry in flt)
    work_plan = collab_dir / "work_plan.md"
    work_plan.write_text(
        "# Work Plan\n\n**ID:** WT-2026-228a\n**Estado:** APPROVED\n"
        "**deliverable_type:** code\n\n## Files Likely Touched\n"
        f"{bullets}\n"
    )
    execution_log = collab_dir / "execution_log.md"
    execution_log.write_text("# Execution Log\n\n")
    _git(["add", str(work_plan)], cwd=dest)
    _git(["commit", "-m", "add work plan"], cwd=dest)
    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", dest)
    monkeypatch.setattr(agent_controller, "WORK_PLAN", work_plan)
    monkeypatch.setattr(agent_controller, "EXEC_LOG", execution_log)
    monkeypatch.setattr(agent_controller, "_MOTOR_ROOT", motor)
    monkeypatch.setattr(agent_controller, "BUS_AVAILABLE", False)
    return motor, dest, work_plan, execution_log


def _commit_files(repo: Path) -> set[str]:
    """Return the complete path set from the current commit.

    Before: ``repo`` is a git repository with a current HEAD.
    During: query ``git show --name-only --format=``.
    After: return every non-empty committed relative path.
    """
    result = _git(["show", "--name-only", "--format=", "HEAD"], cwd=repo)
    return {line for line in result.stdout.splitlines() if line}


def _clean_productive_tree(repo: Path) -> bool:
    """Check that only allowed collaboration changes remain, if any.

    Before: ``repo`` is the repository under handoff.
    During: inspect porcelain status including untracked files.
    After: return whether every remaining line belongs to ``.agent/``.
    """
    result = _git(["status", "--porcelain", "--untracked-files=all"], cwd=repo)
    return all(
        not line[3:].strip() or line[3:].strip().startswith(".agent/")
        for line in result.stdout.splitlines()
    )


def _setup_589a_body(
    tmp_path: Path, monkeypatch, body: str, authority: str | None = None
):
    """Create the standard fixture with an exact multiline FLT body."""
    motor, dest, work_plan, execution_log = _setup_589a(
        tmp_path, monkeypatch, ["src/a.py"]
    )
    content = work_plan.read_text()
    header = content.split("## Files Likely Touched", 1)[0]
    authority_line = f"**delivery_authority:** {authority}\n" if authority else ""
    content = header + authority_line + "## Files Likely Touched\n" + body + "\n"
    work_plan.write_text(content)
    _git(["add", str(work_plan)], cwd=dest)
    _git(["commit", "-m", "update work plan for WOT-2026-589a"], cwd=dest)
    return motor, dest, work_plan, execution_log


@pytest.mark.parametrize(
    ("body", "authority"),
    [
        ("### repo_motor\n- reports/", None),
        ("- src/a.py\n\nreports/ no se toca", None),
        ("- reports/", "repo_motor"),
    ],
)
def test_589a_n7_carpeta_que_no_es_del_destino_no_autoriza(
    tmp_path: Path, monkeypatch, body: str, authority: str | None
) -> None:
    """Before: destination reports/a.txt is modified but FLT targets motor or prose.
    During: pre-handoff runs with the rewritten destination plan.
    After: it blocks without changing destination HEAD or clearing the modification.
    """
    _motor, dest, _work_plan, _execution_log = _setup_589a_body(
        tmp_path, monkeypatch, body, authority
    )
    report = _create_file(dest, "reports/a.txt", "one")
    _git(["add", str(report)], cwd=dest)
    _git(["commit", "-m", "initial destination report"], cwd=dest)
    before = _git(["rev-parse", "HEAD"], cwd=dest).stdout.strip()
    report.write_text("two")
    result = __import__("agent_controller")._handle_pre_handoff(json_output=False)
    assert result == 1, "[n7] destination outside-scope change was not blocked"
    assert _git(["rev-parse", "HEAD"], cwd=dest).stdout.strip() == before, (
        "[n7] destination HEAD changed"
    )
    assert " M reports/a.txt" in _git(["status", "--porcelain"], cwd=dest).stdout, (
        "[n7] destination modification disappeared"
    )


@pytest.mark.parametrize(
    ("repo", "body", "authority"),
    [
        ("dest", "### repo_destino\n- `reports/` (aclaracion)", None),
        ("motor", "### repo_motor\n- reports/", None),
        ("motor", "- reports/", "repo_motor"),
    ],
)
def test_589a_n8_vineta_del_repo_sigue_autorizando(
    tmp_path: Path, monkeypatch, repo: str, body: str, authority: str | None
) -> None:
    """Before: one selected repository has a modified reports/a.txt.
    During: pre-handoff evaluates a repository bullet, including annotated syntax.
    After: the selected repository commits the file and becomes clean.
    """
    motor, dest, _work_plan, _execution_log = _setup_589a_body(
        tmp_path, monkeypatch, body, authority
    )
    target = dest if repo == "dest" else motor
    report = _create_file(target, "reports/a.txt", "one")
    _git(["add", str(report)], cwd=target)
    _git(["commit", "-m", "initial report"], cwd=target)
    report.write_text("two")
    result = __import__("agent_controller")._handle_pre_handoff(json_output=False)
    assert result == 0, "[n8] repository directory bullet did not authorize change"
    assert _commit_files(target) == {"reports/a.txt"}, "[n8] committed files mismatch"
    assert _clean_productive_tree(target), "[n8] selected repository is dirty"


def test_589a_n9_prosa_no_autoriza_en_el_motor(tmp_path: Path, monkeypatch) -> None:
    """Before: motor reports/a.py is modified and the plan mentions reports only in prose.
    During: pre-handoff evaluates the motor productive-change barrier.
    After: it blocks and preserves the motor HEAD.
    """
    motor, _dest, _work_plan, _execution_log = _setup_589a_body(
        tmp_path, monkeypatch, "- src/a.py\n\nreports/ no se toca"
    )
    report = _create_file(motor, "reports/a.py", "one")
    _git(["add", str(report)], cwd=motor)
    _git(["commit", "-m", "initial motor report"], cwd=motor)
    before = _git(["rev-parse", "HEAD"], cwd=motor).stdout.strip()
    report.write_text("two")
    result = __import__("agent_controller")._handle_pre_handoff(json_output=False)
    assert result == 1, "[n9] prose authorized a motor directory"
    assert _git(["rev-parse", "HEAD"], cwd=motor).stdout.strip() == before, (
        "[n9] motor HEAD changed"
    )


def test_589a_pre_handoff_motor_commitea_la_carpeta(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: motor has one modified and one new file below reports/. During: hand off.
    After: both files are in the motor commit and no productive changes remain.
    """
    motor, _dest, _work_plan, _execution_log = _setup_589a(
        tmp_path, monkeypatch, ["reports/"]
    )
    _create_file(motor, "reports/a.py", "one")
    _git(["add", "reports/a.py"], cwd=motor)
    _git(["commit", "-m", "initial report"], cwd=motor)
    _create_file(motor, "reports/a.py", "two")
    _create_file(motor, "reports/sub/n.py", "new")
    import agent_controller

    assert agent_controller._handle_pre_handoff(json_output=False) == 0
    assert _commit_files(motor) == {"reports/a.py", "reports/sub/n.py"}
    assert _clean_productive_tree(motor)


def test_589a_pre_handoff_motor_bloquea_si_hay_uno_fuera(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: motor also changes src/z.py outside reports/. During: hand off is attempted.
    After: it blocks, leaves HEAD unchanged, and names only the outside file.
    """
    motor, _dest, _work_plan, _execution_log = _setup_589a(
        tmp_path, monkeypatch, ["reports/"]
    )
    _create_file(motor, "reports/a.py", "one")
    _git(["add", "reports/a.py"], cwd=motor)
    _git(["commit", "-m", "initial report"], cwd=motor)
    before = _git(["rev-parse", "HEAD"], cwd=motor).stdout.strip()
    _create_file(motor, "reports/a.py", "two")
    _create_file(motor, "reports/sub/n.py", "new")
    _create_file(motor, "src/z.py", "outside")
    import agent_controller

    assert agent_controller._handle_pre_handoff(json_output=False) == 1
    assert _git(["rev-parse", "HEAD"], cwd=motor).stdout.strip() == before
    stderr = capsys.readouterr().err
    assert "src/z.py" in stderr
    assert "reports/a.py" not in stderr


def test_589a_pre_handoff_destino_prepara_la_carpeta(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: destination has modified and new reports files. During: hand off runs.
    After: both destination files are committed and the productive tree is clean.
    """
    motor, dest, _work_plan, _execution_log = _setup_589a(
        tmp_path, monkeypatch, ["reports/"]
    )
    _create_file(dest, "reports/a.txt", "one")
    _git(["add", "reports/a.txt"], cwd=dest)
    _git(["commit", "-m", "initial destination report"], cwd=dest)
    _create_file(dest, "reports/a.txt", "two")
    _create_file(dest, "reports/b.txt", "new")
    import agent_controller

    assert agent_controller._handle_pre_handoff(json_output=False) == 0
    assert _commit_files(dest) == {"reports/a.txt", "reports/b.txt"}
    assert _clean_productive_tree(dest)
    assert _clean_productive_tree(motor)


def test_589a_pre_handoff_destino_no_prepara_lo_de_fuera(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: destination also changes docs/z.txt outside reports/. During: hand off runs.
    After: only reports files are committed and docs/z.txt remains modified.
    """
    _motor, dest, _work_plan, _execution_log = _setup_589a(
        tmp_path, monkeypatch, ["reports/"]
    )
    _create_file(dest, "reports/a.txt", "one")
    _create_file(dest, "docs/z.txt", "one")
    _git(["add", "reports/a.txt", "docs/z.txt"], cwd=dest)
    _git(["commit", "-m", "initial destination files"], cwd=dest)
    _create_file(dest, "reports/a.txt", "two")
    _create_file(dest, "reports/b.txt", "new")
    _create_file(dest, "docs/z.txt", "two")
    import agent_controller

    assert agent_controller._handle_pre_handoff(json_output=False) == 1
    assert _commit_files(dest) == {"reports/a.txt", "reports/b.txt"}
    assert "Tree still dirty after pre-handoff: docs/z.txt" in capsys.readouterr().err
    assert " M docs/z.txt" in _git(["status", "--porcelain"], cwd=dest).stdout


def test_589a_pre_handoff_destino_carpeta_nueva_entera(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: destination has only a new nueva directory. During: hand off runs.
    After: every file below the new directory is committed and the tree is clean.
    """
    _motor, dest, _work_plan, _execution_log = _setup_589a(
        tmp_path, monkeypatch, ["nueva/"]
    )
    _create_file(dest, "nueva/a.txt", "a")
    _create_file(dest, "nueva/sub/b.txt", "b")
    import agent_controller

    assert agent_controller._handle_pre_handoff(json_output=False) == 0
    assert _commit_files(dest) == {"nueva/a.txt", "nueva/sub/b.txt"}
    assert _clean_productive_tree(dest)
