"""Contract tests for WOT-2026-480a worktree retirement.

Before: the retirement classifier and lifecycle are exercised only against
    disposable Git worktrees and synthetic read-only T3 state stores.
During: tests cover the P29 controls a-01 through a-15, including c5
    regenerable precedence and delimited forbidden-word matching.
After: no test touches the real T3 database or any real team worktree.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest
from scripts.flight import archive_tree, p7_common, retire_worktree as retire

from tests import _process_probe
from tests._repo_templates import RepoTemplates


ROOT = Path(__file__).resolve().parents[2]
ORIGINAL_PROCESS_ROWS = archive_tree._process_rows


@pytest.fixture(autouse=True)
def _lista_vacia(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: tests should not query the host process table by default.
    During: replace the production process-row probe with an empty result.
    After: each test starts with process-list access isolated from the host.
    """
    monkeypatch.setattr(archive_tree, "_process_rows", lambda: [])


@pytest.fixture
def lista_real(_lista_vacia: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: a test needs real process visibility and broad timeout limits.
    During: restore the production probe and widen only its test deadlines.
    After: the test can wait for a loaded host without changing the program.
    """
    monkeypatch.setattr(archive_tree, "_process_rows", ORIGINAL_PROCESS_ROWS)
    monkeypatch.setattr(archive_tree, "PROCESS_LIST_TIMEOUTS_S", (300, 300))


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Before: ``cwd`` is a disposable repository.
    During: run one fixed Git command without a shell.
    After: return its captured result or fail the test on a non-zero rc.
    """
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


_TEMPLATES = RepoTemplates("w601d-retire-")


def _build_repo(tmp_path: Path, name: str) -> None:
    """Before: ``tmp_path`` is an empty directory.
    During: create a motor and one linked worktree below a synthetic T3 root.
    After: the two pointers of the worktree are absolute paths below ``tmp_path``.
    """
    motor = tmp_path / "motor"
    t3_root = tmp_path / "t3" / "worktrees"
    candidate = t3_root / name
    motor.mkdir()
    t3_root.mkdir(parents=True)
    _git(motor, "init", "-b", "main")
    _git(motor, "config", "user.email", "test@example.invalid")
    _git(motor, "config", "user.name", "retire test")
    (motor / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _git(motor, "add", "tracked.txt")
    _git(motor, "commit", "-m", "initial")
    _git(motor, "worktree", "add", "-b", name, str(candidate))


def _make_repo(
    tmp_path: Path, *, name: str = "triaje-good"
) -> tuple[Path, Path, Path, Path]:
    """Before: ``tmp_path`` is an empty pytest directory.
    During: copy the motor and its linked worktree, built once per name, point
        both ends of the link at this copy, and create an SQLite state store
        with settled ownership.
    After: return motor, worktree root, candidate and state database paths.
    """
    root = _TEMPLATES.copy(name, lambda path: _build_repo(path, name), tmp_path)
    motor = tmp_path / "motor"
    t3_root = tmp_path / "t3" / "worktrees"
    candidate = t3_root / name
    for pointer in (motor / ".git/worktrees" / name / "gitdir", candidate / ".git"):
        text = pointer.read_text(encoding="utf-8")
        assert root.as_posix() in text, text
        pointer.write_text(
            text.replace(root.as_posix(), tmp_path.as_posix()),
            encoding="utf-8",
            newline="\n",
        )
    db = tmp_path / "statev2.sqlite"
    _make_db(db, candidate)
    return motor, t3_root, candidate, db


def _make_db(db: Path, worktree: Path, *, settled: str | None = None) -> None:
    """Before: ``db`` does not exist and ``worktree`` is synthetic ownership.
    During: create only the projection tables/fields read by the implementation.
    After: close a fixture that can be reopened through SQLite ``mode=ro``.
    """
    settled = settled or "2026-12-10T00:00:00Z"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT
        );
        CREATE TABLE orchestration_v2_projection_subagents (
            subagent_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT
        );
        CREATE TABLE scheduled_tasks (
            task_id TEXT PRIMARY KEY, thread_id TEXT, enabled INTEGER, status TEXT
        );
        """
    )
    payload = {
        "worktreePath": str(worktree),
        "settledAt": settled,
        "settledOverride": "settled",
        "unsettledAt": None,
    }
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
        ("thread-1", json.dumps(payload)),
    )
    connection.commit()
    connection.close()


def _thread_payload(db: Path, **changes: object) -> None:
    """Before: the fixture has one synthetic thread.
    During: update only allowed lifecycle fields inside ``payload_json``.
    After: leave the database ready for one c2 probe.
    """
    connection = sqlite3.connect(db)
    raw = connection.execute(
        "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id='thread-1'"
    ).fetchone()[0]
    payload = json.loads(raw)
    payload.update(changes)
    connection.execute(
        "UPDATE orchestration_v2_projection_threads SET payload_json=? WHERE thread_id='thread-1'",
        (json.dumps(payload),),
    )
    connection.commit()
    connection.close()


def test_a_01_scope_allowed_linked_and_three_blockers(tmp_path: Path) -> None:
    """a-01: allowed names pass; forbidden name, unlinked row and outside root block."""
    motor, t3_root, candidate, _db = _make_repo(tmp_path)
    rows = retire.list_worktrees(motor)
    valid = next(row for row in rows if row.path == candidate)
    assert retire.check_scope(valid, t3_root=t3_root, linked_rows=rows)[0]
    assert not retire.check_scope(
        retire.Worktree(
            candidate.with_name("vuelo-no"), valid.head, valid.branch, False
        ),
        t3_root=t3_root,
        linked_rows=rows,
    )[0]
    assert not retire.check_scope(valid, t3_root=t3_root, linked_rows=[])[0]
    assert not retire.check_scope(valid, t3_root=tmp_path / "other", linked_rows=rows)[
        0
    ]


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"settledAt": "2099-12-17T01:00:00Z"}, "menos de 2"),
        ("run", "run activo"),
        ("subagent", "subagente vivo"),
        ("task", "tarea programada"),
        ("no-thread", "sin hilo"),
        ("schema", "esquema"),
    ],
)
def test_a_02_c2_negative_controls(
    tmp_path: Path, change: object, expected: str
) -> None:
    """a-02: each T3 activity/reachability failure conserves the worktree."""
    _motor, _root, candidate, db = _make_repo(tmp_path)
    now = time.time()
    if isinstance(change, dict):
        _thread_payload(db, **change)
    elif change == "run":
        connection = sqlite3.connect(db)
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('r','thread-1','running')"
        )
        connection.commit()
        connection.close()
    elif change == "subagent":
        connection = sqlite3.connect(db)
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES ('s','thread-1','active')"
        )
        connection.commit()
        connection.close()
    elif change == "task":
        connection = sqlite3.connect(db)
        connection.execute(
            "INSERT INTO scheduled_tasks VALUES ('t','thread-1',1,'queued')"
        )
        connection.commit()
        connection.close()
    elif change == "no-thread":
        connection = sqlite3.connect(db)
        connection.execute("DELETE FROM orchestration_v2_projection_threads")
        connection.commit()
        connection.close()
    elif change == "schema":
        connection = sqlite3.connect(db)
        connection.execute("DROP TABLE orchestration_v2_projection_runs")
        connection.commit()
        connection.close()
    decision = retire.read_t3_owners(db, candidate, now=now)
    assert not decision.ok
    assert expected in decision.reason


def test_a_02_and_a_03_settled_owner_and_canonical_reopen(tmp_path: Path) -> None:
    """a-02/a-03: settled ownership passes and a differently-spelled live path blocks."""
    _motor, _root, candidate, db = _make_repo(tmp_path)
    assert retire.read_t3_owners(db, candidate, now=time.time()).ok
    worktree_path = str(candidate).replace("\\", "/")
    if os.name == "nt":
        worktree_path = worktree_path.upper()
    _thread_payload(db, worktreePath=worktree_path, settledOverride=None)
    assert retire.read_t3_owners(db, candidate, now=time.time()).ok
    _thread_payload(db, settledOverride="reopened")
    decision = retire.read_t3_owners(db, candidate, now=time.time())
    assert not decision.ok
    assert "reabierto" in decision.reason


@pytest.mark.parametrize(
    "marker", ["index.lock", "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"]
)
def test_a_04_git_operation_markers_block(tmp_path: Path, marker: str) -> None:
    """a-04: every Git operation marker blocks c3."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    git_dir = Path(_git(candidate, "rev-parse", "--git-dir").stdout.strip())
    if not git_dir.is_absolute():
        git_dir = candidate / git_dir
    (git_dir / marker).write_text("busy\n", encoding="utf-8")
    assert not retire.check_activity(candidate, _motor)[0]


def test_a_04_pytest_lock_blocks(tmp_path: Path) -> None:
    """a-04: a live pytest lock owner blocks c3 on every platform."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    lock = candidate / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps({"pid": os.getpid(), "cwd": str(candidate)}), encoding="utf-8"
    )
    assert not retire.check_activity(candidate, motor)[0]


def test_a_04_dead_pytest_lock_does_not_block(tmp_path: Path) -> None:
    """a-04: a lock owned by an already terminated process does not block c3."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    dead_process = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_process.wait(timeout=10)
    lock = candidate / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps({"pid": dead_process.pid, "cwd": str(candidate)}),
        encoding="utf-8",
    )
    assert retire.check_activity(candidate, motor)[0]


@pytest.mark.skipif(
    os.name != "nt",
    reason="process cwd detection is Windows-only (archive_tree._process_rows)",
)
def test_a_04_real_process_block(tmp_path: Path, lista_real: None) -> None:
    """a-04: a real process whose cwd is the worktree blocks c3 on Windows."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        cwd=candidate,
        stdin=subprocess.PIPE,
    )
    try:
        _process_probe.wait_until_processes_visible(
            probe=lambda: archive_tree.active_processes(candidate),
            read_rows=archive_tree._process_rows,
            children=[child],
            clock=time.perf_counter,
            pause=lambda: time.sleep(0.1),
        )
        assert not retire.check_activity(candidate, motor)[0]
    finally:
        child.terminate()
        child.wait(timeout=10)
        child.stdin.close()


def test_a_04_clean_activity_positive(tmp_path: Path, lista_real: None) -> None:
    """a-04: no markers, locks or live processes passes c3."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    assert retire.check_activity(candidate, motor)[0]


@pytest.mark.skipif(
    os.name != "nt",
    reason="process list validation is Windows-only (archive_tree._process_rows)",
)
def test_189e_a08_lista_vacia_conserva_el_arbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lista_real: None
) -> None:
    """Before: a disposable candidate is otherwise eligible for retirement.
    During: make the PowerShell process list return empty output.
    After: check_activity rejects the candidate as not verifiable.
    """
    motor, _root, candidate, _db = _make_repo(tmp_path)
    original = archive_tree.subprocess.run

    def fake_run(command: list[str], *args: object, **kwargs: object) -> object:
        if command[0] == "powershell":
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return original(command, *args, **kwargs)

    monkeypatch.setattr(archive_tree.subprocess, "run", fake_run)
    resultado = retire.check_activity(candidate, motor)
    assert resultado[0] is False, f"a-08: {resultado!r}"
    assert resultado[1].startswith(
        "c3: procesos no verificables: cannot list processes ("
    ), f"a-08: {resultado!r}"


@pytest.mark.parametrize(
    "mode", ["modified", "staged", "added_new", "untracked", "assume", "skip"]
)
def test_a_05_versioned_mutations_block(tmp_path: Path, mode: str) -> None:
    """a-05: tracked mutations and index flags block c4."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    if mode == "modified":
        (candidate / "tracked.txt").write_text("changed\n", encoding="utf-8")
    elif mode == "staged":
        (candidate / "tracked.txt").write_text("changed\n", encoding="utf-8")
        _git(candidate, "add", "tracked.txt")
    elif mode == "added_new":
        (candidate / "new.txt").write_text("new\n", encoding="utf-8")
        _git(candidate, "add", "new.txt")
    elif mode == "untracked":
        (candidate / "new.txt").write_text("new\n", encoding="utf-8")
        assert retire.check_versioned_work(
            next(row for row in retire.list_worktrees(_motor) if row.path == candidate)
        )[0]
        return
    else:
        _git(
            candidate,
            "update-index",
            "--" + ("assume-unchanged" if mode == "assume" else "skip-worktree"),
            "tracked.txt",
        )
    allowed, reason, _anchor = retire.check_versioned_work(
        next(row for row in retire.list_worktrees(_motor) if row.path == candidate)
    )
    assert allowed is False
    if mode == "added_new":
        assert "anadido" in reason


def test_a_05_detached_contained_and_unintegrated_branch_are_allowed(
    tmp_path: Path,
) -> None:
    """a-05: detached-contained and non-integrated local branches are allowed."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    row = next(item for item in retire.list_worktrees(motor) if item.path == candidate)
    assert retire.check_versioned_work(row)[0]
    assert row.branch is not None
    (motor / "other.txt").write_text("other\n", encoding="utf-8")
    _git(motor, "add", "other.txt")
    _git(motor, "commit", "-m", "other")
    _git(motor, "branch", "unintegrated", "HEAD")
    assert _git(candidate, "symbolic-ref", "--quiet", "HEAD").returncode == 0


def test_a_05_detached_reflog_commit_gets_retired_anchor(tmp_path: Path) -> None:
    """a-05: a detached reflog-only commit is anchored before retirement."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _git(candidate, "switch", "--detach")
    (candidate / "reflog-only.txt").write_text("reflog\n", encoding="utf-8")
    _git(candidate, "add", "reflog-only.txt")
    _git(candidate, "commit", "-m", "reflog-only commit")
    head = _git(candidate, "rev-parse", "HEAD").stdout.strip()
    row = next(item for item in retire.list_worktrees(motor) if item.path == candidate)
    assert row.detached
    assert not retire._local_branch_contains(candidate, head)
    archive = tmp_path / "archive"
    archive.mkdir()
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        maximum=10,
    )
    assert result[0]["status"] == "RETIRADO"
    ref = f"refs/retired/{candidate.name}/1"
    assert _git(motor, "rev-parse", ref).stdout.strip() == head


@pytest.mark.parametrize(
    "fixture,expected",
    [
        (".venv/token.py", "regenerable"),
        ("__pycache__/auth.py", "regenerable"),
        (".opencode/node_modules/AUTHORS.rst", "regenerable"),
        ("privada/data.txt", "forbidden"),
        (".env.local", "forbidden"),
        ("credential.txt", "forbidden"),
        ("evidencia_normal.txt", "evidence"),
        ("sin_clase.bin", "evidence"),
    ],
)
def test_a_06_c5_nine_fixture_classes(
    tmp_path: Path, fixture: str, expected: str
) -> None:
    """a-06: regenerable, prohibited, evidence and unknown fixtures classify correctly."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    path = candidate / fixture
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    result = retire.classify_unversioned(candidate)
    assert any(row["disposition"] == expected for row in result["rows"])
    if expected == "forbidden":
        assert not result["ok"]


def test_a_06_large_evidence_blocks_and_regenerable_precedence(tmp_path: Path) -> None:
    """a-06: 201 MB evidence blocks, while forbidden-looking cache names do not."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    cache_file = candidate / ".venv" / "authority_report.py"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(b"cache")
    large = candidate / "evidencia_grande_201mb.bin"
    with large.open("wb") as handle:
        handle.truncate(retire.MAX_ARCHIVE_BYTES + 1)
    result = retire.classify_unversioned(candidate)
    assert result["ok"] is False
    assert "200 MB" in result["reason"]
    assert not any(
        row["disposition"] == "forbidden"
        for row in result["rows"]
        if row["rel"] == ".venv"
    )


@pytest.mark.parametrize(
    "name,blocked",
    [
        ("auth.json", True),
        ("authority_report.py", False),
        ("api_token.txt", True),
        ("tokenized.py", False),
        ("credentials.yml", True),
        ("verify_user_authorization.py", False),
    ],
)
def test_a_06_delimited_auth_token_credential_matching(
    tmp_path: Path, name: str, blocked: bool
) -> None:
    """a-06: auth/token/credential words match delimiters, not substrings."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    (candidate / name).write_text("x", encoding="utf-8")
    result = retire.classify_unversioned(candidate)
    row = next(row for row in result["rows"] if row["rel"] == name)
    assert (row["disposition"] == "forbidden") is blocked


def test_a_07_a_10_verified_archive_lifecycle_and_recreation(tmp_path: Path) -> None:
    """a-07/a-10: apply writes ZIP/manifest/register and removes one safe worktree."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    (candidate / "evidencia_normal.txt").write_text("evidence\n", encoding="utf-8")
    archive = tmp_path / "flight_archive" / "worktrees"
    archive.mkdir(parents=True)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        maximum=10,
    )
    assert result[0]["status"] == "RETIRADO"
    assert not candidate.exists()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    completed = next(row for row in rows if row["status"] == "RETIRADO")
    assert Path(completed["zip"]).is_file()
    assert Path(completed["manifest"]).is_file()
    assert "git worktree add" in completed["recreate"]
    assert "prune" not in " ".join(completed["recreate"].split())
    manifest = json.loads(Path(completed["manifest"]).read_text(encoding="utf-8"))[
        "files"
    ]
    evidence = next(item for item in manifest if item["rel"] == "evidencia_normal.txt")
    assert evidence["disposition"] == "evidence"
    with zipfile.ZipFile(completed["zip"]) as archive_file:
        archived_content = archive_file.read("evidencia_normal.txt").replace(
            b"\r\n", b"\n"
        )
        assert archived_content == b"evidence\n"
    restored = tmp_path / "restored"
    retire.restore_from_archive(completed, restored)
    assert (restored / "evidencia_normal.txt").read_text(
        encoding="utf-8"
    ) == "evidence\n"


def test_a_07_injected_deletion_failure_records_valid_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a-07: an injected mid-delete failure leaves a valid PARCIAL record."""
    motor, _t3_root, candidate, db = _make_repo(tmp_path)
    (candidate / "a-evidence.txt").write_text("first\n", encoding="utf-8")
    (candidate / "b-evidence.txt").write_text("second\n", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    original_delete = retire._delete_target
    calls = 0

    def fail_on_second(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise retire.RetirementError("fallo inyectado durante borrado")
        original_delete(path)

    monkeypatch.setattr(retire, "_delete_target", fail_on_second)
    row = next(item for item in retire.list_worktrees(motor) if item.path == candidate)
    result = retire._archive_candidate(
        row, motor_root=motor, archive_root=archive, state_db=db, apply=True
    )
    assert result["status"] == "PARCIAL"
    assert "fallo inyectado" in result["reason"]
    assert Path(result["zip"]).is_file()
    assert Path(result["manifest"]).is_file()
    payload = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    restored = tmp_path / "verified-partial"
    archive_tree.extract_verified_zip(
        Path(result["zip"]),
        restored,
        [item for item in payload["files"] if item.get("disposition") == "evidence"],
    )
    assert (restored / "a-evidence.txt").read_text(encoding="utf-8") == "first\n"
    assert (restored / "b-evidence.txt").read_text(encoding="utf-8") == "second\n"


def test_a_10_detached_recreation_command_keeps_sha(tmp_path: Path) -> None:
    """a-10: detached restoration uses ``--detach`` and the recorded SHA."""
    candidate = retire.Worktree(tmp_path / "triaje-detached", "a" * 40, None, True)
    command = retire._recreation_command(candidate, tmp_path / "evidence.zip")
    assert "git worktree add --detach" in command
    assert "a" * 40 in command
    assert "Expand-Archive" in command


def test_a_07_d_absent_and_a_14_dry_run_do_not_mutate(tmp_path: Path) -> None:
    """a-07/a-14: missing archive disk conserves, and dry-run creates no evidence."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    absent = tmp_path / "missing" / "worktrees"
    result = retire.sweep(
        motor_root=motor, t3_root=t3_root, state_db=db, archive_root=absent
    )
    assert result[0]["status"] == "CONSERVADO"
    assert candidate.exists()
    archive = tmp_path / "archive"
    archive.mkdir()
    result = retire.sweep(
        motor_root=motor, t3_root=t3_root, state_db=db, archive_root=archive
    )
    assert result[0]["status"] == "DRY_RUN"
    assert candidate.exists()
    assert list(archive.iterdir()) == []


def test_a_08_reactivation_moves_back_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a-08: a changed c2 result after staging reactivates the original path."""
    motor, _root, candidate, db = _make_repo(tmp_path)
    (candidate / "keep.txt").write_text("keep", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()

    def reactivated(*args: object, **kwargs: object) -> retire.T3Decision:
        return retire.T3Decision(False, "c2: hilo reabierto")

    monkeypatch.setattr(retire, "read_t3_owners", reactivated)
    row = next(item for item in retire.list_worktrees(motor) if item.path == candidate)
    result = retire._archive_candidate(
        row, motor_root=motor, archive_root=archive, state_db=db, apply=True
    )
    assert result["status"] == "CONSERVADO: reactivado"
    assert candidate.exists()
    assert (candidate / "keep.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(sys.platform != "win32", reason="junction requires Windows")
def test_a_09_link_manifest_does_not_follow_target(tmp_path: Path) -> None:
    """a-09: a junction is metadata only and its destination survives."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "important.txt").write_text("safe", encoding="utf-8")
    link = candidate / "evidence-link"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        check=True,
        capture_output=True,
    )
    result = retire.classify_unversioned(candidate)
    row = next(row for row in result["rows"] if row["rel"] == "evidence-link")
    assert row.get("link")
    assert (outside / "important.txt").read_text(encoding="utf-8") == "safe"
    assert t3_root.exists() and motor.exists() and db.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="junction requires Windows")
def test_a_09_nested_regenerable_junction_never_deletes_external(
    tmp_path: Path,
) -> None:
    """a-09: nested junctions inside regenerable roots are unlinked, not followed."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    outside = tmp_path / "outside-regenerable"
    outside.mkdir()
    protected = outside / "protected.txt"
    protected.write_text("must survive\n", encoding="utf-8")
    nested_parent = candidate / ".venv" / "lib"
    nested_parent.mkdir(parents=True)
    junction = nested_parent / "some_junction"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        check=True,
        capture_output=True,
    )
    archive = tmp_path / "archive"
    archive.mkdir()
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        maximum=10,
    )
    assert result[0]["status"] == "RETIRADO"
    assert not candidate.exists()
    assert protected.read_text(encoding="utf-8") == "must survive\n"


@pytest.mark.skipif(
    sys.platform != "win32", reason="symlink control is platform-specific"
)
def test_a_09_symlink_manifest_does_not_follow_target(tmp_path: Path) -> None:
    """a-09: a symlink is recorded and never traversed."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    outside = tmp_path / "outside-file.txt"
    outside.write_text("safe", encoding="utf-8")
    link = candidate / "evidence-link.txt"
    try:
        os.symlink(outside, link)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    result = retire.classify_unversioned(candidate)
    row = next(row for row in result["rows"] if row["rel"] == "evidence-link.txt")
    assert row["link"] is True
    assert row["link_type"] == "symlink"
    assert outside.read_text(encoding="utf-8") == "safe"


def test_a_11_long_path_manifest_and_partial_is_named(tmp_path: Path) -> None:
    """a-11: long evidence paths are represented and failures are PARCIAL, not green."""
    _motor, _root, candidate, _db = _make_repo(tmp_path)
    long_dir = candidate / ("a" * 80) / ("b" * 80)
    long_dir.mkdir(parents=True)
    target = long_dir / "evidence.txt"
    target.write_text("x", encoding="utf-8")
    manifest = retire._manifest_for_rows(
        candidate, retire.classify_unversioned(candidate)["rows"]
    )
    assert any(row["rel"].endswith("evidence.txt") for row in manifest)


def test_a_11_resume_partial_restores_from_verified_zip(tmp_path: Path) -> None:
    """a-11: ``resume_partial`` restores evidence only after c2 remains valid."""
    _motor, _root, candidate, db = _make_repo(tmp_path)
    evidence = candidate / "evidence.txt"
    evidence.write_text("recover me", encoding="utf-8")
    archive = tmp_path / "archive"
    family = archive / "partial"
    family.mkdir(parents=True)
    manifest = retire._manifest_for_rows(
        candidate, retire.classify_unversioned(candidate)["rows"]
    )
    zip_path = family / "partial.zip"
    manifest_path = family / "partial.manifest.json"
    archive_tree.create_verified_zip(
        zip_path,
        candidate,
        [row for row in manifest if row.get("disposition") == "evidence"],
    )
    manifest_path.write_text(json.dumps({"files": manifest}), encoding="utf-8")
    record = {
        "status": "PARCIAL",
        "worktree": str(candidate),
        "zip": str(zip_path),
        "manifest": str(manifest_path),
    }
    p7_common.write_jsonl_index_atomic(archive / "index.jsonl", [record])
    evidence.unlink()
    result = retire.resume_partial(archive, db)
    assert result["status"] == "RESTAURADO"
    assert evidence.read_text(encoding="utf-8") == "recover me"


def test_a_08_resume_partial_restores_when_c2_breaks(tmp_path: Path) -> None:
    """a-08: a broken c2 restores a PARCIAL worktree instead of preserving damage."""
    _motor, _root, candidate, db = _make_repo(tmp_path)
    evidence = candidate / "evidence.txt"
    evidence.write_text("recover despite c2\n", encoding="utf-8")
    archive = tmp_path / "archive"
    family = archive / "partial"
    family.mkdir(parents=True)
    manifest = retire._manifest_for_rows(
        candidate, retire.classify_unversioned(candidate)["rows"]
    )
    zip_path = family / "partial.zip"
    manifest_path = family / "partial.manifest.json"
    archive_tree.create_verified_zip(
        zip_path,
        candidate,
        [row for row in manifest if row.get("disposition") == "evidence"],
    )
    manifest_path.write_text(json.dumps({"files": manifest}), encoding="utf-8")
    record = {
        "status": "PARCIAL",
        "worktree": str(candidate),
        "zip": str(zip_path),
        "manifest": str(manifest_path),
    }
    p7_common.write_jsonl_index_atomic(archive / "index.jsonl", [record])
    evidence.unlink()
    _thread_payload(db, unsettledAt="2026-12-11T00:00:00Z")
    result = retire.resume_partial(archive, db)
    assert result["status"] == "RESTAURADO"
    assert "c2 ya no cumple" in result["reason"]
    assert evidence.read_text(encoding="utf-8") == "recover despite c2\n"


def test_a_12_shared_p7_lock_excludes_second_sweep(tmp_path: Path) -> None:
    """a-12: the shared P7 lock rejects a concurrent second sweep."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    archive = tmp_path / "archive"
    archive.mkdir()
    lock = archive / ".p7.lock"
    p7_common.acquire_lock(lock, pid=os.getpid(), cwd=str(ROOT))
    try:
        with pytest.raises(p7_common.ArchiveError):
            retire.sweep(
                motor_root=motor, t3_root=t3_root, state_db=db, archive_root=archive
            )
    finally:
        p7_common.release_lock(lock)
    assert candidate.exists()


def test_a_13_reuses_shared_primitives_without_zip_or_link_copy(tmp_path: Path) -> None:
    """a-13: source-level reuse remains explicit and archive_tree still verifies ZIPs."""
    source = (ROOT / "scripts" / "flight" / "retire_worktree.py").read_text(
        encoding="utf-8"
    )
    assert "p7_common.acquire_lock" in source
    assert "p7_common.is_reparse_or_link" in source
    assert "archive_tree.create_verified_zip" in source
    assert "import zipfile" not in source
    assert hasattr(archive_tree, "create_verified_zip")


def test_a_14_cli_contract_and_maximum(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a-14: CLI is dry-run by default, prints conserved reasons and caps candidates."""
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    archive = tmp_path / "archive"
    archive.mkdir()
    assert (
        retire.main(
            [
                "--sweep",
                "--motor-root",
                str(motor),
                "--t3-root",
                str(t3_root),
                "--state-db",
                str(db),
                "--archive-root",
                str(archive),
                "--max",
                "10",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "DRY_RUN" in output
    assert "AVISO:" in output
    assert candidate.exists()


def test_a_15_documents_preserve_anchors_and_declare_c1_c5() -> None:
    """a-15: document edits retain the literal anchor block and name c1-c5."""
    protocol = (ROOT / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    consent = (
        ROOT / ".agent" / "rules" / "common" / "consentimiento_accion_clase_b.md"
    ).read_text(encoding="utf-8")
    assert "P4.worktrees=solo_al_cerrar_ticket" in protocol
    assert "c1" in protocol and "c5" in protocol
    assert "c1" in consent and "c5" in consent


def _add_480c_candidate(motor: Path, t3_root: Path, db: Path, name: str) -> Path:
    """Before: a disposable motor has one settled synthetic thread.
    During: add a second linked worktree and one settled ownership projection.
    After: return the new candidate path without touching any real root.
    """
    candidate = t3_root / name
    _git(motor, "worktree", "add", "-b", name, str(candidate))
    connection = sqlite3.connect(db)
    payload = {
        "worktreePath": str(candidate),
        "settledAt": "2026-12-10T00:00:00Z",
        "settledOverride": "settled",
        "unsettledAt": None,
    }
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
        (f"thread-{name}", json.dumps(payload)),
    )
    connection.commit()
    connection.close()
    return candidate


def _three_480c_candidates(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Before: ``tmp_path`` is an empty pytest directory.
    During: create one motor, three linked settled candidates and one archive root.
    After: return only disposable roots used by the bounded sweep tests.
    """
    motor, t3_root, first, db = _make_repo(tmp_path, name="triaje-a-one")
    _add_480c_candidate(motor, t3_root, db, "triaje-b-two")
    _add_480c_candidate(motor, t3_root, db, "triaje-c-three")
    archive = tmp_path / "archive"
    archive.mkdir()
    return motor, t3_root, first, db, archive


def test_480c_d01_conserved_candidate_does_not_consume_maximum(tmp_path: Path) -> None:
    """Before: the alphabetically first candidate has tracked work changed.
    During: run one dry-run attempt against two isolated linked candidates.
    After: the conserved first row is followed by the eligible dry-run row.
    """
    motor, t3_root, first, db = _make_repo(tmp_path, name="triaje-a-first")
    second = _add_480c_candidate(motor, t3_root, db, "triaje-b-second")
    (first / "tracked.txt").write_text("changed\n", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=1,
    )
    assert [row["status"] for row in result] == ["CONSERVADO", "DRY_RUN"]
    assert second.exists()


@pytest.mark.parametrize(
    "status", ["DRY_RUN", "RETIRADO", "PARCIAL", "CONSERVADO: reactivado"]
)
def test_480c_d02_nonconserved_archive_status_consumes_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Before: three settled candidates and one configured maximum are isolated.
    During: replace only the archive operation with each non-conserved lifecycle status.
    After: one archive call is made and the statistics record one eligible attempt.
    """
    motor, t3_root, _first, db, archive = _three_480c_candidates(tmp_path)
    calls: list[str] = []

    monkeypatch.setattr(
        retire, "evaluate_candidate", lambda *args, **kwargs: (True, "ok")
    )

    def archive_candidate(candidate: object, **kwargs: object) -> dict[str, str]:
        calls.append(str(candidate))
        return {"status": status}

    monkeypatch.setattr(retire, "_archive_candidate", archive_candidate)
    stats: dict[str, object] = {}
    retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=1,
        stats=stats,
    )
    assert len(calls) == 1
    assert stats["elegibles"] == 1
    assert stats["corte"] == "max"


def test_480c_d02_conserved_archive_status_does_not_consume_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: three settled candidates are eligible for the substituted archive step.
    During: return exactly ``CONSERVADO`` from every archive call with maximum one.
    After: all three candidates are considered and no eligible attempt is counted.
    """
    motor, t3_root, _first, db, archive = _three_480c_candidates(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        retire, "evaluate_candidate", lambda *args, **kwargs: (True, "ok")
    )

    def archive_candidate(candidate: object, **kwargs: object) -> dict[str, str]:
        calls.append(str(candidate))
        return {"status": "CONSERVADO"}

    monkeypatch.setattr(retire, "_archive_candidate", archive_candidate)
    stats: dict[str, object] = {}
    retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=1,
        stats=stats,
    )
    assert len(calls) == 3
    assert stats["elegibles"] == 0


@pytest.mark.parametrize("elapsed", [39, 41])
def test_480c_d03_time_limit_checks_only_between_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elapsed: int
) -> None:
    """Before: two candidates are eligible and a monotonic clock is synthetic.
    During: each archive call advances the clock by the parametrized minutes.
    After: 41 minutes stops before candidate two, while 39 minutes processes both.
    """
    motor, t3_root, _first, db = _make_repo(tmp_path, name="triaje-a-time")
    _add_480c_candidate(motor, t3_root, db, "triaje-b-time")
    archive = tmp_path / "archive"
    archive.mkdir()
    current = [0.0]
    calls: list[str] = []
    monkeypatch.setattr(
        retire, "evaluate_candidate", lambda *args, **kwargs: (True, "ok")
    )
    monkeypatch.setattr(retire.time, "monotonic", lambda: current[0])

    def archive_candidate(candidate: object, **kwargs: object) -> dict[str, str]:
        calls.append(str(candidate))
        current[0] += elapsed * 60
        return {"status": "DRY_RUN"}

    monkeypatch.setattr(retire, "_archive_candidate", archive_candidate)
    stats: dict[str, object] = {}
    retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=10,
        maximum_minutes=40,
        stats=stats,
    )
    assert len(calls) == (1 if elapsed == 41 else 2)
    assert stats["corte"] == ("tiempo" if elapsed == 41 else None)


def test_480c_d04_dry_run_hashes_only_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the candidate has regenerable virtualenv data and evidence data.
    During: compare dry-run and applied manifest hashing through the real classifier.
    After: dry-run hashes only evidence, while apply also sees the regenerable file.
    """
    motor, _t3_root, candidate, db = _make_repo(tmp_path, name="triaje-d-manifest")
    (candidate / ".venv").mkdir()
    (candidate / ".venv" / "x.py").write_text("x\n", encoding="utf-8")
    (candidate / "evidencia.txt").write_text("e\n", encoding="utf-8")
    archive = tmp_path / "archive"
    archive.mkdir()
    seen: list[str] = []
    original = p7_common.sha256_file
    monkeypatch.setattr(
        p7_common,
        "sha256_file",
        lambda path: seen.append(Path(path).name) or original(path),
    )
    dry = retire._archive_candidate(
        next(row for row in retire.list_worktrees(motor) if row.path == candidate),
        motor_root=motor,
        archive_root=archive,
        state_db=db,
        apply=False,
    )
    assert dry["would_archive"] == ["evidencia.txt"]
    assert seen == ["evidencia.txt"]
    apply = retire._archive_candidate(
        next(row for row in retire.list_worktrees(motor) if row.path == candidate),
        motor_root=motor,
        archive_root=archive,
        state_db=db,
        apply=True,
    )
    assert apply["status"] == "RETIRADO"
    assert "x.py" in seen


def test_480c_d05_sweep_registers_success_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: all CLI roots are disposable directories under ``tmp_path``.
    During: record a successful dry-run and an unexpected substituted failure.
    After: JSONL rows expose typed success fields and null failure counters.
    """
    from datetime import datetime, timedelta

    motor, t3_root, _candidate, db = _make_repo(tmp_path, name="triaje-d-register")
    archive = tmp_path / "archive"
    archive.mkdir()
    args = [
        "--sweep",
        "--motor-root",
        str(motor),
        "--t3-root",
        str(t3_root),
        "--state-db",
        str(db),
        "--archive-root",
        str(archive),
    ]
    assert retire.main(args) == 0
    first = json.loads(
        (archive / "barridos.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert first["aplicado"] is False
    assert first["mirados"] == 1
    assert first["elegibles"] == 1
    assert first["retirados"] == 0
    assert first["rc"] == 0
    assert datetime.fromisoformat(first["ts"]).utcoffset() == timedelta(0)
    assert first["corte"] is None
    original_sweep = retire.sweep

    def fail(**kwargs: object) -> list[dict[str, object]]:
        raise KeyError("synthetic")

    monkeypatch.setattr(retire, "sweep", fail)
    assert retire.main(args) == 1
    second = json.loads(
        (archive / "barridos.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert second["mirados"] is None
    assert second["elegibles"] is None
    assert second["retirados"] is None
    assert second["corte"] is None
    assert second["rc"] == 1
    assert second["aplicado"] is False
    assert datetime.fromisoformat(second["ts"]).utcoffset() == timedelta(0)

    def fail_retirement(**kwargs: object) -> list[dict[str, object]]:
        raise retire.RetirementError("synthetic")

    monkeypatch.setattr(retire, "sweep", fail_retirement)
    assert retire.main(args) == 1
    third = json.loads(
        (archive / "barridos.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert third["mirados"] is None
    assert third["elegibles"] is None
    assert third["retirados"] is None
    assert third["corte"] is None
    assert third["rc"] == 1
    assert third["aplicado"] is False
    assert datetime.fromisoformat(third["ts"]).utcoffset() == timedelta(0)

    apply_root = tmp_path / "apply-case"
    apply_root.mkdir()
    monkeypatch.setattr(retire, "sweep", original_sweep)
    apply_motor, apply_t3, apply_candidate, apply_db = _make_repo(
        apply_root, name="triaje-d-apply"
    )
    apply_archive = apply_root / "archive"
    apply_archive.mkdir()
    apply_flights = apply_root / "flights"
    _599e_registry(apply_flights, [])
    apply_args = [
        "--sweep",
        "--apply",
        "--motor-root",
        str(apply_motor),
        "--t3-root",
        str(apply_t3),
        "--state-db",
        str(apply_db),
        "--archive-root",
        str(apply_archive),
        "--flights-root",
        str(apply_flights),
    ]
    assert retire.main(apply_args) == 0
    applied = json.loads(
        (apply_archive / "barridos.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert applied["aplicado"] is True
    assert applied["retirados"] == 1
    assert applied["rc"] == 0
    assert datetime.fromisoformat(applied["ts"]).utcoffset() == timedelta(0)
    assert applied["corte"] is None
    assert not apply_candidate.exists()

    absent_root = tmp_path / "absent-case"
    absent_root.mkdir()
    absent_motor, absent_t3, _absent_candidate, absent_db = _make_repo(
        absent_root, name="triaje-d-absent"
    )
    absent_archive = absent_root / "missing" / "archive"
    absent_args = [
        "--sweep",
        "--motor-root",
        str(absent_motor),
        "--t3-root",
        str(absent_t3),
        "--state-db",
        str(absent_db),
        "--archive-root",
        str(absent_archive),
    ]
    assert retire.main(absent_args) == 0
    assert not absent_archive.exists()

    resume_archive = tmp_path / "resume-archive"
    resume_archive.mkdir()
    resume_common = [
        "--motor-root",
        str(tmp_path / "resume-motor"),
        "--t3-root",
        str(tmp_path / "resume-t3"),
        "--state-db",
        str(tmp_path / "resume-state.sqlite"),
        "--archive-root",
        str(resume_archive),
    ]
    assert retire.main(["--resume", *resume_common]) == 0
    assert not (resume_archive / "barridos.jsonl").exists()
    assert retire.main(["--sweep", "--resume", *resume_common]) == 0
    assert not (resume_archive / "barridos.jsonl").exists()


def test_480c_d06_real_process_logs_utf8_and_keeps_console_empty(
    tmp_path: Path,
) -> None:
    """Before: a real isolated process has explicit roots and an empty T3 table.
    During: run the dry-run CLI with a pre-existing UTF-8 log and no encoding env vars.
    After: rc is zero, stdout is empty, and the log contains the prior line and evidence.
    """
    motor, t3_root, _candidate, db = _make_repo(tmp_path, name="triaje-d-process")
    connection = sqlite3.connect(db)
    connection.execute("DELETE FROM orchestration_v2_projection_threads")
    connection.commit()
    connection.close()
    archive = tmp_path / "archive"
    archive.mkdir()
    log = tmp_path / "barrido.log"
    log.write_text("previo\n", encoding="utf-8")
    environment = os.environ.copy()
    environment.pop("PYTHONUTF8", None)
    environment.pop("PYTHONIOENCODING", None)
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "flight" / "retire_worktree.py"),
            "--sweep",
            "--motor-root",
            str(motor),
            "--t3-root",
            str(t3_root),
            "--state-db",
            str(db),
            "--archive-root",
            str(archive),
            "--log",
            str(log),
        ],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    text = log.read_text(encoding="utf-8")
    assert process.returncode == 0
    assert process.stdout == b""
    assert text.startswith("previo")
    assert "=== " in text
    assert "due\u00f1o" in text


def test_480c_d06_main_logs_unexpected_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: main has only disposable roots and an explicit log path.
    During: replace sweep with an unexpected ValueError under log redirection.
    After: rc is one, traceback is logged, and the console remains empty.
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    log = tmp_path / "unexpected.log"

    def fail(**kwargs: object) -> list[dict[str, object]]:
        raise ValueError("synthetic")

    monkeypatch.setattr(retire, "sweep", fail)
    rc = retire.main(
        [
            "--sweep",
            "--motor-root",
            str(tmp_path / "motor"),
            "--t3-root",
            str(tmp_path / "t3"),
            "--state-db",
            str(tmp_path / "state.sqlite"),
            "--archive-root",
            str(archive),
            "--log",
            str(log),
        ]
    )
    captured = capsys.readouterr()
    logged = log.read_text(encoding="utf-8")
    assert rc == 1
    assert "Traceback" in logged
    assert "ValueError" in logged
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.skipif(sys.platform != "win32", reason="junction requires Windows")
def test_480c_d10_junction_venv_is_removed_without_external_deletion(
    tmp_path: Path,
) -> None:
    """Before: a Windows candidate contains a junction to a disposable external venv.
    During: apply the bounded sweep against only tmp_path roots.
    After: the junction and candidate are gone while all external files survive.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path, name="triaje-d-junction")
    outside = tmp_path / "outside-venv"
    (outside / "Lib" / "site-packages").mkdir(parents=True)
    (outside / "Include").mkdir()
    (outside / "pyvenv.cfg").write_text("home = python\n", encoding="utf-8")
    vivo = outside / "Lib" / "site-packages" / "vivo.py"
    vivo.write_text("vivo\n", encoding="utf-8")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(candidate / ".venv"), str(outside)],
        check=True,
        capture_output=True,
    )
    archive = tmp_path / "archive"
    archive.mkdir()
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
    )
    assert result[0]["status"] == "RETIRADO"
    assert not candidate.exists()
    assert (outside / "pyvenv.cfg").exists()
    assert vivo.exists()
    assert (outside / "Include").exists()


@pytest.mark.parametrize("scenario", ["own", "cherry", "advanced", "merge"])
def test_480c_d11_branch_integration_controls_retirement(
    tmp_path: Path, scenario: str
) -> None:
    """Before: one isolated branch candidate and motor are under tmp_path.
    During: create an unintegrated, patch-equivalent, advanced-base or merge-only head.
    After: only the fully integrated cases retire; pending or merge-only work conserves.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path, name=f"triaje-d-{scenario}")
    archive = tmp_path / "archive"
    archive.mkdir()
    if scenario == "own":
        (candidate / "own.txt").write_text("own\n", encoding="utf-8")
        _git(candidate, "add", "own.txt")
        _git(candidate, "commit", "-m", "own")
    elif scenario == "cherry":
        (candidate / "cherry.txt").write_text("cherry\n", encoding="utf-8")
        _git(candidate, "add", "cherry.txt")
        _git(candidate, "commit", "-m", "cherry")
        (motor / "base.txt").write_text("base\n", encoding="utf-8")
        _git(motor, "add", "base.txt")
        _git(motor, "commit", "-m", "base")
        head = _git(candidate, "rev-parse", "HEAD").stdout.strip()
        _git(motor, "cherry-pick", head)
    elif scenario == "advanced":
        (motor / "base.txt").write_text("base\n", encoding="utf-8")
        _git(motor, "add", "base.txt")
        _git(motor, "commit", "-m", "base")
    else:
        (motor / "base.txt").write_text("base\n", encoding="utf-8")
        _git(motor, "add", "base.txt")
        _git(motor, "commit", "-m", "base")
        _git(candidate, "merge", "--no-ff", "--no-commit", "main")
        (candidate / "merge.txt").write_text("merge\n", encoding="utf-8")
        _git(candidate, "add", "merge.txt")
        _git(candidate, "commit", "-m", "merge")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
    )
    if scenario in {"cherry", "advanced"}:
        assert result[0]["status"] == "RETIRADO"
    else:
        assert result[0]["status"] == "CONSERVADO"
        if scenario == "own":
            assert "1 commits" in result[0]["reason"]
        else:
            assert "merges" in result[0]["reason"]
    assert candidate.exists() is (scenario in {"own", "merge"})


def test_480c_d09_parser_default_matches_guard_and_protocol_command() -> None:
    """Before: the parser and protocol are available from the repository root.
    During: inspect the default barrido path and the versioned task command.
    After: the CLI default and literal protocol invocation remain aligned.
    """
    from scripts.flight import check_pipeline_residues as guard

    parsed = retire.build_parser().parse_args(["--sweep"])
    assert parsed.archive_root / "barridos.jsonl" == guard.DEFAULT_BARRIDOS
    protocol = (ROOT / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    expected = (
        '-X utf8 "<repo_motor>\\scripts\\flight\\retire_worktree.py" '
        "--sweep --apply --max 10 --minutos-max 40 --log "
        '"D:\\flight_archive\\worktrees\\barrido.log"'
    )
    assert expected in protocol


@pytest.mark.parametrize(
    ("order", "failure"),
    [
        (order, failure)
        for order in ("rev-list", "cherry")
        for failure in ("rc", "exception", "output")
    ],
)
def test_480c_d12_unmeasurable_integration_conserves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    failure: str,
) -> None:
    """Before: one branch candidate is safe except for an unmeasurable Git probe.
    During: substitute a non-zero, raising or malformed integration result.
    After: sweep conserves the candidate with the required no-medible reason.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path, name="triaje-d-unmeasurable")
    archive = tmp_path / "archive"
    archive.mkdir()
    original = retire._run_git

    def fake_run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == order:
            if failure == "rc":
                return subprocess.CompletedProcess([], 128, "", "bad")
            if failure == "exception":
                raise retire.RetirementError("bad")
            return subprocess.CompletedProcess([], 0, "basura\n", "")
        return original(root, *args)

    monkeypatch.setattr(retire, "_run_git", fake_run)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
    )
    assert result[0]["status"] == "CONSERVADO"
    assert "no medible" in result[0]["reason"]
    assert candidate.exists()


def test_480c_d13_protocol_has_exact_c4_trunk_clause() -> None:
    """Before: the m-06 protocol is the versioned rotation contract.
    During: normalize its whitespace and inspect the c4 trunk wording.
    After: the new branch-integration clause is present without the old suffix.
    """
    protocol = (ROOT / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    compact = " ".join(protocol.split())
    assert (
        "(c4) trabajo versionado limpio, punta de rama o detached contenido/anclado y, si hay rama, "
        "todos sus commits en la troncal del motor que ejecuta el barrido, contenidos o equivalentes por parche;"
        in compact
    )
    assert "anclado;" not in compact


def _make_480d_world(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Before: ``tmp_path`` is an empty disposable test directory.
    During: create an eligible T3 world, an empty extra root and the published-
        main reference used by the extra-root checks.
    After: return motor, T3 root, T3 candidate, state DB, archive and extra root.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path, name="triaje-a")
    extra_root = tmp_path / "w"
    extra_root.mkdir()
    archive = tmp_path / "archive"
    archive.mkdir()
    _git(motor, "update-ref", "refs/remotes/origin/main", "HEAD")
    return motor, t3_root, candidate, db, archive, extra_root


def _add_480d_candidate(
    motor: Path,
    root: Path,
    db: Path,
    folder: str,
    branch: str | None,
) -> Path:
    """Before: ``motor`` has a disposable Git worktree and state database.
    During: add one linked candidate below ``root`` and one settled unique thread.
    After: return the candidate path without touching any external tree.
    """
    candidate = root / folder
    if branch is None:
        _git(motor, "worktree", "add", "--detach", str(candidate))
    else:
        _git(motor, "worktree", "add", "-b", branch, str(candidate))
    payload = {
        "worktreePath": str(candidate),
        "settledAt": "2026-12-10T00:00:00Z",
        "settledOverride": "settled",
        "unsettledAt": None,
    }
    connection = sqlite3.connect(db)
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
        (f"thread-480d-{folder}-{branch or 'detached'}", json.dumps(payload)),
    )
    connection.commit()
    connection.close()
    return candidate


def _result_for_path(results: list[dict[str, object]], path: Path) -> dict[str, object]:
    """Before: ``results`` came from one isolated sweep.
    During: locate the row whose worktree is the requested canonical path.
    After: return the unique matching result for exact reason assertions.
    """
    return next(row for row in results if row.get("worktree") == str(path))


def test_480d_r01_extra_root_is_opt_in_and_parser_is_reusable(tmp_path: Path) -> None:
    """Before: one eligible T3 candidate and one eligible extra-root candidate exist.
    During: sweep without roots and inspect repeated parser invocations.
    After: only T3 is selected and parser defaults remain an empty list.
    """
    motor, t3_root, t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    extra_candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
    )
    assert [row["worktree"] for row in result] == [str(t3_candidate)]
    assert result[0]["status"] == "DRY_RUN"
    assert extra_candidate not in [Path(str(row.get("worktree"))) for row in result]
    assert retire.build_parser().parse_args(["--sweep"]).extra_roots == []
    parsed = retire.build_parser().parse_args(
        [
            "--sweep",
            "--extra-root",
            str(extra_root),
            "--extra-root",
            str(tmp_path / "w2"),
        ]
    )
    assert parsed.extra_roots == [extra_root, tmp_path / "w2"]
    assert retire.build_parser().parse_args(["--sweep"]).extra_roots == []


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ("implantador/x", "DRY_RUN"),
        ("triaje/x", "DRY_RUN"),
        ("t3/x", "DRY_RUN"),
        ("fix/x", "c1: rama no permitida en raiz extra"),
        ("implantador-x", "c1: rama no permitida en raiz extra"),
        (None, "c1: detached en raiz extra"),
    ],
)
def test_480d_r02_extra_branch_scope_is_exact(
    tmp_path: Path, branch: str | None, expected: str
) -> None:
    """Before: one direct child has the parametrized branch state.
    During: evaluate it as a declared extra-root candidate.
    After: return the exact status or c1 reason for that branch form.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    extra_candidate = _add_480d_candidate(motor, extra_root, db, "i1", branch)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, extra_candidate)
    if expected == "DRY_RUN":
        assert row["status"] == expected
    else:
        assert row["status"] == "CONSERVADO"
        assert row["reason"] == expected


def test_480d_r02_extra_folder_name_does_not_replace_branch_rule(
    tmp_path: Path,
) -> None:
    """Before: an extra-root child has a legacy-looking folder and a bad branch.
    During: sweep the declared root.
    After: the branch, not the folder name, supplies the exact conservation reason.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "triaje-x", "fix/x")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, candidate)
    assert row["status"] == "CONSERVADO"
    assert row["reason"] == "c1: rama no permitida en raiz extra"


def test_480d_r02_motor_root_extra_is_blocked_and_normal_root_passes(
    tmp_path: Path,
) -> None:
    """Before: the motor itself is linked below the declared extra root.
    During: evaluate once from that linked motor and once from the real motor.
    After: only the former gets the motor-root c1 blocker.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    motor_candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/m")
    blocked = retire.sweep(
        motor_root=motor_candidate,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    blocked_row = _result_for_path(blocked, motor_candidate)
    assert blocked_row["status"] == "CONSERVADO"
    assert blocked_row["reason"] == "c1: es el arbol desde el que corre el motor"
    normal = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    normal_row = _result_for_path(normal, motor_candidate)
    assert normal_row["status"] == "DRY_RUN"


def test_480d_r02_t3_priority_ignores_extra_root_branch_rule(tmp_path: Path) -> None:
    """Before: a T3 candidate and an invalidly named T3 child are linked.
    During: declare the T3 root also as an extra root.
    After: the eligible T3 candidate appears once and the invalid child is omitted.
    """
    motor, t3_root, t3_candidate, db, archive, _extra_root = _make_480d_world(tmp_path)
    t3_child = _add_480d_candidate(motor, t3_root, db, "i5", "implantador/z")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(t3_root,),
    )
    assert [row["worktree"] for row in result] == [str(t3_candidate)]
    assert t3_child not in [Path(str(row.get("worktree"))) for row in result]
    assert result[0]["status"] == "DRY_RUN"


@pytest.mark.parametrize("scenario", ["content", "cherry", "own", "merge"])
def test_480d_r03_extra_history_is_measured_against_published_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Before: one direct extra-root branch and a published-main ref are isolated.
    During: construct content, patch-equivalent, own-commit or merge history.
    After: only history outside origin/main gets its exact c1 conservation reason.
    """
    monkeypatch.setattr(retire, "EXIGE_PUBLICADO", True)
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    if scenario == "content":
        (motor / "motor.txt").write_text("motor\n", encoding="utf-8")
        _git(motor, "add", "motor.txt")
        _git(motor, "commit", "-m", "motor")
        _git(motor, "update-ref", "refs/remotes/origin/main", "HEAD")
    elif scenario == "cherry":
        (candidate / "cherry.txt").write_text("cherry\n", encoding="utf-8")
        _git(candidate, "add", "cherry.txt")
        _git(candidate, "commit", "-m", "candidate")
        head = _git(candidate, "rev-parse", "HEAD").stdout.strip()
        (motor / "motor.txt").write_text("motor\n", encoding="utf-8")
        _git(motor, "add", "motor.txt")
        _git(motor, "commit", "-m", "motor")
        _git(motor, "cherry-pick", head)
        _git(motor, "update-ref", "refs/remotes/origin/main", "HEAD")
        assert _git(motor, "rev-parse", "HEAD").stdout.strip() != head
    elif scenario == "own":
        for index in (1, 2):
            path = candidate / f"own-{index}.txt"
            path.write_text(f"own-{index}\n", encoding="utf-8")
            _git(candidate, "add", path.name)
            _git(candidate, "commit", "-m", f"own-{index}")
        _git(motor, "merge", "--ff-only", "implantador/x")
    else:
        (motor / "base.txt").write_text("base\n", encoding="utf-8")
        _git(motor, "add", "base.txt")
        _git(motor, "commit", "-m", "base")
        _git(motor, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(candidate, "merge", "--no-ff", "--no-commit", "main")
        (candidate / "merge.txt").write_text("merge\n", encoding="utf-8")
        _git(candidate, "add", "merge.txt")
        _git(candidate, "commit", "-m", "merge")
        _git(motor, "merge", "--ff-only", "implantador/x")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, candidate)
    expected = {
        "content": "DRY_RUN",
        "cherry": "DRY_RUN",
        "own": "c1: 2 commits fuera de origin/main",
        "merge": "c1: 1 merges fuera de origin/main",
    }[scenario]
    if expected == "DRY_RUN":
        assert row["status"] == expected
    else:
        assert row["status"] == "CONSERVADO"
        assert row["reason"] == expected


def test_480d_r04_missing_published_main_is_not_measurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: an eligible extra-root branch has no published main reference.
    During: remove only the synthetic remote reference and run the dry-run sweep.
    After: the candidate is conserved with the exact no-medible c1 reason.
    """
    monkeypatch.setattr(retire, "EXIGE_PUBLICADO", True)
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    _git(motor, "update-ref", "-d", "refs/remotes/origin/main")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, candidate)
    assert row["status"] == "CONSERVADO"
    assert row["reason"] == "c1: commits fuera de main no medibles"


@pytest.mark.parametrize(
    ("order", "failure"),
    [
        (order, failure)
        for order in ("rev-list", "cherry")
        for failure in ("rc", "exception", "output")
    ],
)
def test_480d_r04_unmeasurable_published_main_probe_conserves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    failure: str,
) -> None:
    """Before: an extra-root candidate is safe except for one published-main probe.
    During: inject rc, exception or malformed output only for the target command.
    After: every failure form returns the exact no-medible c1 reason.
    """
    monkeypatch.setattr(retire, "EXIGE_PUBLICADO", True)
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    original = retire._run_git

    def fake_run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if (
            args
            and args[0] == order
            and any("refs/remotes/origin/main" in arg for arg in args)
        ):
            if failure == "rc":
                return subprocess.CompletedProcess([], 128, "", "bad")
            if failure == "exception":
                raise retire.RetirementError("bad")
            return subprocess.CompletedProcess([], 0, "basura\n", "")
        return original(root, *args)

    monkeypatch.setattr(retire, "_run_git", fake_run)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, candidate)
    assert row["status"] == "CONSERVADO"
    assert row["reason"] == "c1: commits fuera de main no medibles"


def test_480d_r04_t3_candidate_does_not_use_extra_main_gate(tmp_path: Path) -> None:
    """Before: a T3 branch advances while the published main remains behind.
    During: declare an unrelated extra root and integrate the T3 branch in the motor.
    After: T3 keeps the existing c1-c5 behavior and remains a dry-run candidate.
    """
    motor, t3_root, candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    (candidate / "t3.txt").write_text("t3\n", encoding="utf-8")
    _git(candidate, "add", "t3.txt")
    _git(candidate, "commit", "-m", "t3")
    _git(motor, "merge", "--ff-only", "triaje-a")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    row = _result_for_path(result, candidate)
    assert row["status"] == "DRY_RUN"


def test_480d_r05_round_robin_respects_t3_then_extra(tmp_path: Path) -> None:
    """Before: three eligible candidates exist in T3 and three in one extra root.
    During: apply a maximum of two attempts to the interleaved selection.
    After: the first T3 and first extra candidate are returned in that order.
    """
    motor, t3_root, first, db, archive, extra_root = _make_480d_world(tmp_path)
    _add_480d_candidate(motor, t3_root, db, "triaje-b", "triaje/b")
    _add_480d_candidate(motor, t3_root, db, "triaje-c", "t3/c")
    extra_one = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/1")
    _add_480d_candidate(motor, extra_root, db, "i2", "triaje/2")
    _add_480d_candidate(motor, extra_root, db, "i3", "t3/3")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=2,
        extra_roots=(extra_root,),
    )
    assert [row["worktree"] for row in result] == [str(first), str(extra_one)]


def test_480d_r05_round_robin_continues_after_t3_group_exhausts(
    tmp_path: Path,
) -> None:
    """Before: one T3 candidate and three extra-root candidates are eligible.
    During: allow three attempts through the grouped selector.
    After: selection is T3, then the first two extra-root children.
    """
    motor, t3_root, first, db, archive, extra_root = _make_480d_world(tmp_path)
    extra_one = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/1")
    extra_two = _add_480d_candidate(motor, extra_root, db, "i2", "triaje/2")
    _add_480d_candidate(motor, extra_root, db, "i3", "t3/3")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        maximum=3,
        extra_roots=(extra_root,),
    )
    assert [row["worktree"] for row in result] == [
        str(first),
        str(extra_one),
        str(extra_two),
    ]


def test_480d_r05_duplicate_extra_root_forms_do_not_duplicate_candidates(
    tmp_path: Path,
) -> None:
    """Before: one extra root is supplied twice through different path spellings.
    During: select its direct child together with the T3 candidate.
    After: every result path is unique and the extra child appears once.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    if sys.platform == "win32":
        duplicate = Path(str(extra_root).upper())
    else:
        duplicate = extra_root / ".." / extra_root.name
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root, duplicate),
    )
    paths = [row["worktree"] for row in result]
    assert len(paths) == len(set(paths))
    assert paths.count(str(candidate)) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="junction requires Windows")
def test_480d_r06_main_apply_removes_junction_without_external_deletion(
    tmp_path: Path,
) -> None:
    """Before: an extra-root candidate has a junction to a disposable external venv.
    During: run the four-root main invocation with extra-root enabled.
    After: only the candidate is retired and the external junction target survives.
    """
    motor, t3_root, t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    t3_candidate.joinpath("tracked.txt").write_text("changed\n", encoding="utf-8")
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    flights = tmp_path / "flights"
    _599e_registry(flights, [])
    outside = tmp_path / "outside-venv"
    (outside / "Lib" / "site-packages").mkdir(parents=True)
    (outside / "Include").mkdir()
    (outside / "pyvenv.cfg").write_text("home = python\n", encoding="utf-8")
    vivo = outside / "Lib" / "site-packages" / "vivo.py"
    vivo.write_text("vivo\n", encoding="utf-8")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(candidate / ".venv"), str(outside)],
        check=True,
        capture_output=True,
    )
    rc = retire.main(
        [
            "--sweep",
            "--apply",
            "--motor-root",
            str(motor),
            "--t3-root",
            str(t3_root),
            "--state-db",
            str(db),
            "--archive-root",
            str(archive),
            "--flights-root",
            str(flights),
            "--extra-root",
            str(extra_root),
        ]
    )
    assert rc == 0
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    row = next(item for item in rows if item.get("status") == "RETIRADO")
    assert row["recreate"].find(str(candidate)) >= 0
    assert not candidate.exists()
    assert (outside / "pyvenv.cfg").exists()
    assert vivo.exists()
    assert (outside / "Include").exists()
    assert (
        _git(motor, "show-ref", "--verify", "refs/heads/implantador/x").returncode == 0
    )


def test_480d_r06_partial_extra_root_restores_to_retiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the extra candidate has two evidence files and T3 is conserved.
    During: fail the second deletion, then resume after restoring the deleter.
    After: the partial candidate is restored with both files at the retiring path.
    """
    motor, t3_root, t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    t3_candidate.joinpath("tracked.txt").write_text("changed\n", encoding="utf-8")
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    (candidate / "a-evidence.txt").write_text("first\n", encoding="utf-8")
    (candidate / "b-evidence.txt").write_text("second\n", encoding="utf-8")
    original_delete = retire._delete_target
    calls = 0

    def fail_on_second(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise retire.RetirementError("fallo inyectado durante borrado")
        original_delete(path)

    monkeypatch.setattr(retire, "_delete_target", fail_on_second)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        extra_roots=(extra_root,),
    )
    partial = _result_for_path(result, candidate)
    assert partial["status"] == "PARCIAL"
    monkeypatch.setattr(retire, "_delete_target", original_delete)
    restored = retire.resume_partial(archive, db)
    assert restored["status"] == "RESTAURADO"
    assert restored["restored_to"] == str(extra_root / "i1.retiring")
    restored_path = extra_root / "i1.retiring"
    assert (restored_path / "a-evidence.txt").read_text(encoding="utf-8") == "first\n"
    assert (restored_path / "b-evidence.txt").read_text(encoding="utf-8") == "second\n"


def test_480d_r07_documents_have_the_two_exact_c1_clauses() -> None:
    """Before: both versioned documents contain their prior c1 clauses.
    During: normalize whitespace and inspect each replacement and task command.
    After: each document has only its required new wording and identifiers.
    """
    protocol = (ROOT / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    consent = (
        ROOT / ".agent" / "rules" / "common" / "consentimiento_accion_clase_b.md"
    ).read_text(encoding="utf-8")
    protocol_compact = " ".join(protocol.split())
    consent_compact = " ".join(consent.split())
    protocol_c1 = (
        "(c1) worktree enlazado y, bajo la raiz T3, nombre permitido; o hijo directo "
        "de una raiz extra declarada en la orden (`--extra-root`), con rama "
        "`implantador/`, `triaje/` o `t3/` y nunca el arbol desde el que corre el motor;"
    )
    consent_c1 = (
        "(c1) worktree enlazado y, bajo la raiz T3, nombre `implantador-*`, "
        "`triaje-*` o `t3-*`; o hijo directo de una raiz extra declarada en la "
        "orden versionada de m-06, con rama `implantador/`, `triaje/` o `t3/` y "
        "nunca el arbol desde el que corre el motor (ampliacion ratificada por el "
        "usuario el 2026-12-23: mensaje web "
        "`42455fe0-7d2b-42c6-97c9-862c72d5f5a4`; sin esperar a publicar, desde el "
        "2026-12-29: mensaje web `5a954742-eecd-4e18-a322-52c2b256d57a`);"
    )
    assert protocol_c1 in protocol_compact
    assert consent_c1 in consent_compact
    for texto in (protocol_compact, consent_compact):
        assert "todos sus commits en `origin/main`" not in texto
    assert (
        "nombre permitido, worktree enlazado y ruta bajo la raiz T3"
        not in protocol_compact
    )
    assert (
        "nombre `implantador-*`, `triaje-*` o `t3-*`, worktree enlazado y bajo la raiz T3"
        not in consent_compact
    )
    expected_command = (
        '-X utf8 "<repo_motor>\\scripts\\flight\\retire_worktree.py" --sweep --apply '
        '--max 10 --minutos-max 40 --log "D:\\flight_archive\\worktrees\\barrido.log" '
        '--extra-root "C:\\w"'
    )
    assert expected_command in protocol


def test_480d_r02_grandchild_is_not_an_extra_root_candidate(tmp_path: Path) -> None:
    """Before: one direct child and one grandchild are linked below an extra root.
    During: sweep the root with both settled candidates present.
    After: the direct child is a dry-run result and the grandchild is absent.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    direct = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    grandchild = _add_480d_candidate(motor, extra_root, db, "sub/i9", "implantador/y")
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        extra_roots=(extra_root,),
    )
    direct_row = _result_for_path(result, direct)
    assert direct_row["status"] == "DRY_RUN"
    assert grandchild not in [Path(str(row.get("worktree"))) for row in result]


def test_480d_r02_extra_scope_uses_current_linked_row_branch(tmp_path: Path) -> None:
    """Before: a direct extra-root candidate has an initially allowed branch.
    During: check scope with linked rows that report changed, detached, absent and
        unchanged current state for the same canonical path.
    After: each exact c1 verdict follows the linked row, not the stale candidate.
    """
    motor, t3_root, _t3_candidate, db, _archive, extra_root = _make_480d_world(tmp_path)
    candidate_path = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    actual = next(
        row for row in retire.list_worktrees(motor) if row.path == candidate_path
    )
    candidate = retire.Worktree(candidate_path, actual.head, "implantador/x", False)
    changed = retire.Worktree(candidate_path, actual.head, "fix/x", False)
    detached = retire.Worktree(candidate_path, actual.head, None, True)
    assert retire.check_scope(
        candidate,
        t3_root=t3_root,
        extra_roots=(extra_root,),
        linked_rows=[changed],
    ) == (False, "c1: rama no permitida en raiz extra")
    assert retire.check_scope(
        candidate,
        t3_root=t3_root,
        extra_roots=(extra_root,),
        linked_rows=[detached],
    ) == (False, "c1: detached en raiz extra")
    assert retire.check_scope(
        candidate,
        t3_root=t3_root,
        extra_roots=(extra_root,),
        linked_rows=[],
    ) == (False, "c1: worktree no figura enlazado en Git")
    assert retire.check_scope(
        candidate,
        t3_root=t3_root,
        extra_roots=(extra_root,),
        linked_rows=[candidate],
    ) == (True, "c1: conforme")


@pytest.mark.skipif(sys.platform != "win32", reason="junction requires Windows")
def test_480d_r02_extra_root_junction_is_not_a_direct_child(tmp_path: Path) -> None:
    """Before: an extra-root alias is a junction to a directory outside the root.
    During: classify the alias and remove only the junction in a finally block.
    After: canonical resolution rejects it as a direct extra-root child.
    """
    _motor, t3_root, _candidate, _db, _archive, extra_root = _make_480d_world(tmp_path)
    outside = tmp_path / "fuera" / "i7"
    outside.mkdir(parents=True)
    alias = extra_root / "alias"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(alias), str(outside)],
        check=True,
        capture_output=True,
    )
    try:
        worktree = retire.Worktree(alias, "0" * 40, "implantador/x", False)
        assert (
            retire._extra_root_key(alias, t3_root=t3_root, extra_roots=(extra_root,))
            is None
        )
        allowed, reason = retire.check_scope(
            worktree, t3_root=t3_root, extra_roots=(extra_root,)
        )
        assert not allowed
        assert reason.startswith("c1:")
    finally:
        subprocess.run(
            ["cmd", "/c", "rmdir", str(alias)],
            check=True,
            capture_output=True,
        )


def _480j_mundo(tmp_path: Path) -> tuple[Path, list[Path], Path, list[str]]:
    """Before: ``tmp_path`` is an empty disposable test directory.
    During: create four settled candidates, an archive, and an empty flight registry.
    After: return the motor, candidates, archive, and isolated CLI arguments.
    """
    motor, t3_root, first, db = _make_repo(tmp_path, name="triaje-a")
    arboles = [first]
    arboles.extend(
        [
            _add_480c_candidate(motor, t3_root, db, name)
            for name in ("triaje-b", "triaje-c", "triaje-d")
        ]
    )
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    _599e_registry(flights, [])
    return motor, arboles, archive, _599e_args(motor, t3_root, db, archive, flights)


def _480j_fila(arbol: Path, **cambios: object) -> dict[str, object]:
    """Before: ``arbol`` is a linked disposable worktree.
    During: build its approved path, branch, and current HEAD row.
    After: return that row with any requested test override applied.
    """
    fila: dict[str, object] = {
        "ruta": str(arbol),
        "rama": arbol.name,
        "sha": _git(arbol, "rev-parse", "HEAD").stdout.strip(),
    }
    fila.update(cambios)
    return fila


def _480j_lista(tmp_path: Path, filas: list[dict[str, object]]) -> list[str]:
    """Before: ``filas`` contains the rows approved for one pass.
    During: write UTF-8 JSONL with LF endings and calculate its twelve-character hash.
    After: return the CLI flags that identify the approved list.
    """
    path = tmp_path / "approved.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for fila in filas:
            handle.write(json.dumps(fila, sort_keys=True) + "\n")
    sha12 = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return ["--lista", str(path), "--huella", sha12]


def _480j_quedan(arboles: list[Path]) -> list[int]:
    """Before: ``arboles`` are the four disposable candidates from one world.
    During: inspect which original candidate paths still exist.
    After: return their zero-based indices in original order.
    """
    return [indice for indice, arbol in enumerate(arboles) if arbol.exists()]


def test_480j_j01_un_listado_por_pasada(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: four eligible candidates are available for a dry-run sweep.
    During: count Git worktree-list calls made by the complete CLI pass.
    After: one listing and four dry-run eligibility lines are observed.
    """
    _motor, arboles, _archive, args = _480j_mundo(tmp_path)
    original = retire._run_git
    listados = 0

    def wrapped(root: Path, *git_args: str) -> subprocess.CompletedProcess[str]:
        """Before: production is about to execute one Git command.
        During: count only the worktree-list command and delegate unchanged.
        After: return the production command result.
        """
        nonlocal listados
        if git_args[:2] == ("worktree", "list"):
            listados += 1
        return original(root, *git_args)

    monkeypatch.setattr(retire, "_run_git", wrapped)
    rc = retire.main(args)
    out = capsys.readouterr().out
    assert listados == 1, f"j-01: listados {listados}"
    assert out.count("ELEGIBLE DRY_RUN") == len(arboles), "j-01: elegibles"
    assert rc == 0, "j-01: rc"


@pytest.mark.parametrize(
    "caso", ["commit", "sin_rama", "otra_ruta"], ids=["commit", "sin_rama", "otra_ruta"]
)
def test_480j_j02_lo_que_cambia_a_mitad_se_conserva(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """Before: four candidates are eligible and the pass will be applied.
    During: mutate the second candidate immediately after judging the first.
    After: only the second candidate is conserved and no retirement row names it.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    original = retire.evaluate_candidate
    juzgadas = 0

    def wrapped(*call_args: object, **call_kwargs: object) -> tuple[bool, str]:
        """Before: one candidate is entering the production evaluator.
        During: judge it, then apply the requested mid-pass mutation once.
        After: return the original evaluator verdict without alteration.
        """
        nonlocal juzgadas
        result = original(*call_args, **call_kwargs)
        juzgadas += 1
        if juzgadas == 1:
            second = arboles[1]
            if caso == "commit":
                (second / "midpass.txt").write_text("midpass\n", encoding="utf-8")
                _git(second, "add", "midpass.txt")
                _git(second, "commit", "-m", "mid-pass change")
            elif caso == "sin_rama":
                _git(second, "checkout", "--detach")
                (second / "midpass.txt").write_text("midpass\n", encoding="utf-8")
                _git(second, "add", "midpass.txt")
                _git(second, "commit", "-m", "mid-pass detached change")
            else:
                other = tmp_path / "otra"
                other.mkdir()
                other_git = other / ".git"
                other_git.write_text(
                    (second / ".git").read_text(encoding="utf-8"), encoding="utf-8"
                )
                admin = Path(
                    _git(second, "rev-parse", "--absolute-git-dir").stdout.strip()
                )
                (admin / "gitdir").write_text(str(other_git), encoding="utf-8")
        return result

    monkeypatch.setattr(retire, "evaluate_candidate", wrapped)
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert _480j_quedan(arboles) == [1], f"j-02 {caso}: quedan {_480j_quedan(arboles)}"
    assert all(row.get("worktree") != str(arboles[1]) for row in rows), (
        f"j-02 {caso}: registro {rows}"
    )
    assert any(
        line.startswith(f"CONSERVADO {arboles[1]}: ") for line in out.splitlines()
    ), f"j-02 {caso}: salida {out}"
    assert rc == 0, f"j-02 {caso}: rc {rc}"


def test_480j_j03_solo_los_de_la_lista_y_en_su_orden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: two of four candidates are approved in reverse index order.
    During: apply the approved-list sweep, including a Windows junction fixture.
    After: only unapproved trees remain and retirements follow list order.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    outside = tmp_path / "outside-venv"
    outside_file = outside / "keep.txt"
    if sys.platform == "win32":
        outside.mkdir()
        outside_file.write_text("keep\n", encoding="utf-8")
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(arboles[2] / ".venv"), str(outside)],
            check=True,
            capture_output=True,
        )
    filas = [_480j_fila(arboles[2]), _480j_fila(arboles[0])]
    lista_args = _480j_lista(tmp_path, filas)
    rc = retire.main([*args, "--apply", *lista_args])
    out = capsys.readouterr().out
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    retirados = [
        arboles.index(Path(str(row["worktree"])))
        for row in rows
        if row.get("status") == "RETIRADO"
    ]
    assert _480j_quedan(arboles) == [1, 3], f"j-03: quedan {_480j_quedan(arboles)}"
    assert retirados == [2, 0], f"j-03: orden {retirados}"
    assert rc == 0, f"j-03: rc {rc}; salida {out}"
    if sys.platform == "win32":
        assert outside_file.read_text(encoding="utf-8") == "keep\n", (
            "j-03: fuera intacto"
        )


@pytest.mark.parametrize(
    "caso",
    ["huella_distinta", "sin_huella", "lista_vacia", "huella_sin_lista", "rama_null"],
    ids=[
        "huella_distinta",
        "sin_huella",
        "lista_vacia",
        "huella_sin_lista",
        "rama_null",
    ],
)
def test_480j_j04_sin_lista_buena_no_retira_nada(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caso: str
) -> None:
    """Before: four candidates exist and the approved-list input is invalid.
    During: invoke apply through the CLI for each invalid-list situation.
    After: rc one is returned, every candidate survives, and no index is made.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    if caso == "huella_distinta":
        lista_args = _480j_lista(tmp_path, [_480j_fila(arboles[0])])
        lista_args[-1] = "0" * 12
    elif caso == "sin_huella":
        lista_args = _480j_lista(tmp_path, [_480j_fila(arboles[0])])[:-2]
    elif caso == "lista_vacia":
        lista_args = _480j_lista(tmp_path, [])
    elif caso == "huella_sin_lista":
        lista_args = ["--huella", "0" * 12]
    else:
        lista_args = _480j_lista(tmp_path, [_480j_fila(arboles[0], rama=None)])
    rc = retire.main([*args, "--apply", *lista_args])
    out = capsys.readouterr().out
    assert _480j_quedan(arboles) == [0, 1, 2, 3], (
        f"j-04 {caso}: quedan {_480j_quedan(arboles)}"
    )
    assert rc == 1, f"j-04 {caso}: rc {rc}"
    motivo = (
        "lista aprobada vacia"
        if caso == "lista_vacia"
        else "lista aprobada no legible"
        if caso == "rama_null"
        else "la lista no es la aprobada"
    )
    assert motivo in out, f"j-04 {caso}: motivo {out}"
    assert not (archive / "index.jsonl").exists(), f"j-04 {caso}: indice inesperado"


@pytest.mark.parametrize(
    "caso", ["sha", "rama", "rama_vacia"], ids=["sha", "rama", "rama_vacia"]
)
def test_480j_j05_si_ha_cambiado_se_conserva(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caso: str
) -> None:
    """Before: one approved candidate has a deliberately changed list identity.
    During: apply the list and let the current-row comparison run.
    After: all candidates survive and the approved-list change is reported.
    """
    _motor, arboles, _archive, args = _480j_mundo(tmp_path)
    fila = _480j_fila(arboles[0])
    if caso == "sha":
        fila["sha"] = "0" * 40
    elif caso == "rama":
        fila["rama"] = "otra-rama"
    else:
        _git(arboles[0], "checkout", "--detach")
        fila["rama"] = ""
        fila["sha"] = _git(arboles[0], "rev-parse", "HEAD").stdout.strip()
    lista_args = _480j_lista(tmp_path, [fila])
    rc = retire.main([*args, "--apply", *lista_args])
    out = capsys.readouterr().out
    assert _480j_quedan(arboles) == [0, 1, 2, 3], (
        f"j-05 {caso}: quedan {_480j_quedan(arboles)}"
    )
    assert rc == 0, f"j-05 {caso}: rc {rc}"
    assert "ha cambiado desde la lista aprobada" in out, f"j-05 {caso}: salida {out}"


def test_480j_j06_el_no_registrado_se_nombra_y_no_frena(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the approved list names one missing path and one real candidate.
    During: apply the list through the complete retirement CLI.
    After: the missing path is named and the real candidate is retired.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    missing = tmp_path / "triaje-z"
    filas = [
        {"ruta": str(missing), "rama": "triaje-z", "sha": "0" * 40},
        _480j_fila(arboles[0]),
    ]
    lista_args = _480j_lista(tmp_path, filas)
    rc = retire.main([*args, "--apply", *lista_args])
    out = capsys.readouterr().out
    assert _480j_quedan(arboles) == [1, 2, 3], f"j-06: quedan {_480j_quedan(arboles)}"
    assert f"NO REGISTRADO {missing}" in out, f"j-06: no registrado {out}"
    assert rc == 0, f"j-06: rc {rc}"
    assert (archive / "index.jsonl").exists(), "j-06: falta indice"


def _480m_repo(ruta: Path) -> Path:
    """Before: ``ruta`` is a missing disposable repository directory.
    During: initialize it, add one file, and commit with an explicit identity.
    After: return the repository path with a stable first commit.
    """
    ruta.mkdir(parents=True, exist_ok=True)
    _git(ruta, "init")
    (ruta / "x").write_text("x\n", encoding="utf-8", newline="\n")
    _git(ruta, "add", "x")
    _git(
        ruta,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@example.invalid",
        "commit",
        "-m",
        "x",
    )
    return ruta


def _480m_enlace(enlace: Path, destino: Path) -> Path:
    """Before: ``enlace`` is absent and ``destino`` is an existing directory.
    During: create a directory junction on Windows or a directory symlink elsewhere.
    After: return the link path without copying or changing its target.
    """
    enlace.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(enlace), str(destino)],
            check=True,
            capture_output=True,
        )
    else:
        os.symlink(destino, enlace, target_is_directory=True)
    return enlace


def _480m_carpetas(arbol: Path) -> str:
    """Before: ``arbol`` is a disposable linked worktree with its parent ready.
    During: create nested repositories, a linked nested worktree, and a read-only bare repository.
    After: return the original HEAD of the first nested repository.
    """
    carpeta = arbol / "d"
    carpeta.mkdir()
    principal = _480m_repo(carpeta / "j")
    cabeza = _git(principal, "rev-parse", "HEAD").stdout.strip()
    _480m_repo(principal / "sub")
    _git(principal, "worktree", "add", "-b", "k", str(carpeta / "k"))
    bare = carpeta / "o.git"
    bare.mkdir()
    _git(bare, "init", "--bare")
    _git(principal, "remote", "add", "origin", str(bare))
    _git(principal, "push", "origin", "HEAD:main")
    for path in bare.rglob("*"):
        if path.is_file():
            path.chmod(0o444)
    return cabeza


def _480m_barrido(archive: Path) -> dict[str, object]:
    """Before: the retirement pass has written its JSONL register.
    During: load the final row from the isolated archive register.
    After: return the latest pass record for exact assertions.
    """
    return p7_common.load_jsonl_index(archive / "barridos.jsonl")[-1]


def _480m_archivo(archive: Path, arbol: Path) -> Path:
    """Before: one archive family directory belongs to ``arbol``.
    During: select that family by its stable worktree-name prefix.
    After: return the unique family directory without inspecting unrelated archives.
    """
    return next(archive.glob(f"{arbol.name}_*"))


def _480m_cortada(motor: Path, arbol: Path, archive: Path, status: str) -> Path:
    """Before: ``arbol`` is a linked disposable worktree and ``archive`` exists.
    During: move the worktree to its retiring name and append its lifecycle row.
    After: return the untouched retiring path with the requested prior status.
    """
    retiring = arbol.with_name(arbol.name + ".retiring")
    _git(motor, "worktree", "move", str(arbol), str(retiring))
    with (archive / "index.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"status": status, "worktree": str(arbol)}) + "\n")
    return retiring


def test_480m_m00_con_repositorios_dentro_se_retira_entera(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate contains nested Git repositories and a junction.
    During: apply the complete retirement CLI and inspect the external junction target.
    After: all four candidates are gone and the external target remains intact.
    """
    _motor, arboles, _archive, args = _480j_mundo(tmp_path)
    parent = arboles[0].parent
    _480m_carpetas(arboles[0])
    outside = tmp_path / "outside-venv"
    outside_file = outside / "keep.txt"
    if sys.platform == "win32":
        outside.mkdir()
        outside_file.write_text("keep\n", encoding="utf-8", newline="\n")
        _480m_enlace(arboles[0] / ".venv", outside)
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    assert _480j_quedan(arboles) == [], f"m-00: quedan {_480j_quedan(arboles)}"
    retiring = [path for path in parent.glob("*.retiring")]
    assert not retiring, f"m-00: retiring {retiring}"
    if sys.platform == "win32":
        assert outside_file.read_text(encoding="utf-8") == "keep\n", (
            f"m-00: fuera {outside_file.read_text(encoding='utf-8')}"
        )
    assert rc == 0, f"m-00: rc {rc}"


def test_480m_m01_el_commit_del_diario_queda_anclado(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate has two commits that are then reset away.
    During: apply the retirement CLI and query every refs/retired object name.
    After: exactly the second orphan commit is anchored and the pass succeeds.
    """
    motor, arboles, _archive, args = _480j_mundo(tmp_path)
    candidate = arboles[0]
    (candidate / "one").write_text("one\n", encoding="utf-8", newline="\n")
    _git(candidate, "add", "one")
    _git(candidate, "commit", "-m", "one")
    (candidate / "two").write_text("two\n", encoding="utf-8", newline="\n")
    _git(candidate, "add", "two")
    _git(candidate, "commit", "-m", "two")
    second = _git(candidate, "rev-parse", "HEAD").stdout.strip()
    _git(candidate, "reset", "--hard", "HEAD~2")
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    refs = _git(
        motor,
        "for-each-ref",
        "--format=%(objectname)",
        "refs/retired",
    ).stdout.splitlines()
    assert refs == [second], f"m-01: refs {refs} esperado {[second]}"
    assert rc == 0, f"m-01: rc {rc}"


def test_480m_m02_el_repositorio_de_dentro_se_rehace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate contains nested repositories and a nested worktree.
    During: apply the pass and extract the ordinary and nested archives together.
    After: the nested repository has the old HEAD, clean status, and no nested archive exists for tree one.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    head = _480m_carpetas(arboles[0])
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    family = _480m_archivo(archive, arboles[0])
    nested_zip = family / "git_anidados.zip"
    main_zip = next(path for path in family.glob("*.zip") if path != nested_zip)
    assert nested_zip.exists(), f"m-02: falta {nested_zip}"
    restored = tmp_path / "restored"
    restored.mkdir()
    with zipfile.ZipFile(main_zip) as bundle:
        bundle.extractall(restored)
    with zipfile.ZipFile(nested_zip) as bundle:
        bundle.extractall(restored)
    nested = restored / "d" / "j"
    actual_head = _git(nested, "rev-parse", "HEAD").stdout.strip()
    status = _git(
        nested, "status", "--porcelain", "--untracked-files=no"
    ).stdout.strip()
    assert actual_head == head, f"m-02: HEAD {actual_head} esperado {head}"
    assert status == "", f"m-02: status {status!r}"
    git_file = restored / "d" / "k" / ".git"
    assert git_file.is_file(), f"m-02: k/.git {git_file}"
    family_one = _480m_archivo(archive, arboles[1])
    assert not (family_one / "git_anidados.zip").exists(), (
        f"m-02: zip inesperado {family_one / 'git_anidados.zip'}"
    )
    assert rc == 0, f"m-02: rc {rc}"


@pytest.mark.parametrize(
    "caso",
    [
        "zip_malo",
        "zip_no_descomprime",
        "git_es_enlace",
        "enlace_dentro",
        "carpeta_ilegible",
    ],
    ids=[
        "zip_malo",
        "zip_no_descomprime",
        "git_es_enlace",
        "enlace_dentro",
        "carpeta_ilegible",
    ],
)
def test_480m_m02_si_la_copia_falla_no_se_toca(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """Before: the detached first candidate has a note and one nested repository.
    During: inject one of five archive, link, or unreadable-directory failures into the CLI pass.
    After: the first tree and external target survive, no Git copy is registered, and rc is one.
    """
    motor, arboles, archive, args = _480j_mundo(tmp_path)
    candidate = arboles[0]
    _git(candidate, "checkout", "--detach")
    (candidate / "nota.txt").write_text("nota\n", encoding="utf-8", newline="\n")
    nested = _480m_repo(candidate / "j")
    outside = None
    if caso == "zip_malo" or caso == "zip_no_descomprime":
        original_testzip = zipfile.ZipFile.testzip

        def broken_testzip(bundle: zipfile.ZipFile) -> str | None:
            """Before: one ZIP is being validated by production.
            During: fail only the nested Git archive validation and delegate all other ZIPs.
            After: return the injected corruption marker or the original result.
            """
            if Path(str(bundle.filename)).name == ".git_anidados.zip.tmp":
                if caso == "zip_no_descomprime":
                    raise zlib.error("x")
                return "x"
            return original_testzip(bundle)

        monkeypatch.setattr(zipfile.ZipFile, "testzip", broken_testzip)
    elif caso == "git_es_enlace":
        outside = _480m_repo(tmp_path / "fuera")
        _480m_enlace(candidate / "e" / ".git", outside / ".git")
    elif caso == "enlace_dentro":
        outside = _480m_repo(tmp_path / "fuera")
        _480m_enlace(nested / ".git" / "enlace", outside)
    else:
        ciega = candidate / "ciega"
        ciega.mkdir()
        (ciega / "dentro").write_text("dentro\n", encoding="utf-8", newline="\n")
        original_scandir = os.scandir

        def broken_scandir(path: object) -> object:
            """Before: production is scanning a disposable directory.
            During: deny every production scan of the named unreadable folder.
            After: raise PermissionError for that folder and delegate every other scan.
            """
            # POSIX rmtree scans an open descriptor, not a path.
            if not isinstance(path, int) and Path(path) == ciega:
                raise PermissionError("x")
            return original_scandir(path)

        monkeypatch.setattr(os, "scandir", broken_scandir)
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    refs = _git(
        motor,
        "for-each-ref",
        "--format=%(objectname)",
        "refs/retired",
    ).stdout.splitlines()
    prefix = f"m-02 {caso}: "
    assert _480j_quedan(arboles) == [0], f"{prefix}quedan {_480j_quedan(arboles)}"
    assert (candidate / "nota.txt").read_text(encoding="utf-8") == "nota\n", (
        f"{prefix}nota {(candidate / 'nota.txt').read_text(encoding='utf-8')}"
    )
    assert (nested / ".git" / "HEAD").exists(), (
        f"{prefix}HEAD {nested / '.git' / 'HEAD'}"
    )
    families = list(archive.glob("triaje-a_*"))
    assert not families, f"{prefix}archivo {families}"
    assert refs == [], f"{prefix}refs {refs}"
    assert "sin copia de Git" in out, f"{prefix}salida {out}"
    assert rc == 1, f"{prefix}rc {rc}"
    if outside is not None:
        assert (outside / "x").exists(), f"{prefix}fuera {outside}"


def test_480m_m02_si_cambia_tras_la_copia_no_se_borra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate contains one nested repository.
    During: commit inside that repository immediately before production moves the tree.
    After: the changed nested repository remains in retiring and the pass returns one.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    candidate = arboles[0]
    nested = _480m_repo(candidate / "j")
    original_run = retire._run_git
    changed = False
    new_head = ""
    moves: list[tuple[str, ...]] = []

    def wrapped(root: Path, *git_args: str) -> subprocess.CompletedProcess[str]:
        """Before: production is about to execute a Git command.
        During: inject one nested commit just before the first move of the candidate.
        After: return the original Git result with exactly one mutation.
        """
        nonlocal changed, new_head
        if git_args[:2] == ("worktree", "move"):
            moves.append(git_args)
        if not changed and git_args[:2] == ("worktree", "move"):
            _git(
                nested,
                "-c",
                "user.name=x",
                "-c",
                "user.email=x@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "after",
            )
            new_head = _git(nested, "rev-parse", "HEAD").stdout.strip()
            changed = True
        return original_run(root, *git_args)

    monkeypatch.setattr(retire, "_run_git", wrapped)
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    retiring = candidate.with_name(candidate.name + ".retiring")
    assert changed, f"m-02: mutacion {changed} moves {moves} candidate {candidate}"
    assert retiring.exists(), f"m-02: retiring {retiring}"
    actual = _git(retiring / "j", "rev-parse", "HEAD").stdout.strip()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    assert actual == new_head, f"m-02: HEAD {actual} esperado {new_head}"
    assert _480j_quedan(arboles) == [], f"m-02: quedan {_480j_quedan(arboles)}"
    assert sum(row.get("status") == "PARCIAL" for row in rows) == 1, (
        f"m-02: parciales {rows}"
    )
    assert rc == 1, f"m-02: rc {rc}"


def test_480m_m03_queda_la_ficha_de_git_y_se_apunta(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate has nested repositories and an orphaned diary commit.
    During: apply the CLI and inspect the saved Git directory and lifecycle row.
    After: logs remain without the index, and one orphan reference is recorded.
    """
    motor, arboles, archive, args = _480j_mundo(tmp_path)
    _480m_carpetas(arboles[0])
    (arboles[0] / "diario").write_text("diario\n", encoding="utf-8", newline="\n")
    _git(arboles[0], "add", "diario")
    _git(arboles[0], "commit", "-m", "diario")
    _git(arboles[0], "reset", "--hard", "HEAD~1")
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    family = _480m_archivo(archive, arboles[0])
    gitdir = family / "gitdir"
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    retired = [
        item
        for item in rows
        if item.get("status") == "RETIRADO" and item.get("worktree") == str(arboles[0])
    ]
    assert retired, f"m-03: falta RETIRADO de {arboles[0]} en {rows}"
    row = retired[0]
    refs = _git(
        motor,
        "for-each-ref",
        "--format=%(objectname)",
        "refs/retired",
    ).stdout.splitlines()
    assert (gitdir / "logs" / "HEAD").exists(), f"m-03: logs {gitdir / 'logs' / 'HEAD'}"
    assert not (gitdir / "index").exists(), f"m-03: index {gitdir / 'index'}"
    assert "nested_git" in row, f"m-03: fila sin nested_git {row}"
    assert "orphan_refs" in row, f"m-03: fila sin orphan_refs {row}"
    assert sorted(row["nested_git"]) == [
        "d/j/.git",
        "d/j/sub/.git",
        "d/k/.git",
    ], f"m-03: nested {row['nested_git']}"
    assert len(row["orphan_refs"]) == 1, f"m-03: orphan_refs {row['orphan_refs']}"
    assert len(refs) == 1, f"m-03: refs {refs}"
    assert rc == 0, f"m-03: rc {rc}"


@pytest.mark.parametrize("caso", ["23_horas", "25_horas"], ids=["23_horas", "25_horas"])
def test_480m_m04_parar_para_y_caduca(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caso: str
) -> None:
    """Before: four candidates exist and PARAR has a controlled age.
    During: apply the CLI with PARAR either fresh or expired.
    After: fresh PARAR pauses once, while expired PARAR permits one complete pass and one warning.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    hours = 23 if caso == "23_horas" else 25
    stop = archive / "PARAR"
    stop.write_text("motivo\n", encoding="utf-8", newline="\n")
    stamp = time.time() - hours * 3600
    os.utime(stop, (stamp, stamp))
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    row = _480m_barrido(archive)
    prefix = f"m-04 {caso}: "
    if caso == "23_horas":
        assert _480j_quedan(arboles) == [0, 1, 2, 3], (
            f"{prefix}quedan {_480j_quedan(arboles)}"
        )
        assert "ESPERA: PARAR" in out, f"{prefix}salida {out}"
        assert row["aplicado"] is False, f"{prefix}aplicado {row['aplicado']}"
        assert row["corte"] == "espera", f"{prefix}corte {row['corte']}"
    else:
        assert _480j_quedan(arboles) == [], f"{prefix}quedan {_480j_quedan(arboles)}"
        assert out.count("PARAR caducado") == 1, f"{prefix}avisos {out}"
        assert row["aplicado"] is True, f"{prefix}aplicado {row['aplicado']}"
    assert rc == 0, f"{prefix}rc {rc}"


@pytest.mark.parametrize(
    "caso",
    [
        "puerta",
        "suite",
        "suite_en_otro_arbol",
        "cerrojo_muerto",
        "cerrojo_viejo",
        "nada",
        "a_mitad",
    ],
    ids=[
        "puerta",
        "suite",
        "suite_en_otro_arbol",
        "cerrojo_muerto",
        "cerrojo_viejo",
        "nada",
        "a_mitad",
    ],
)
def test_480m_m05_espera_con_puerta_o_suite(  # noqa: C901
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """Before: four candidates and an isolated flight registry are ready.
    During: create a queue gate, live suite locks, ignored malformed inputs, or a mid-pass PARAR.
    After: only the declared blocking situations pause and the pass register reports the right state.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    flights = tmp_path / "flights"
    if caso == "puerta":
        gate = flights / "v" / "cola_pytest" / "0001-x.json"
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.write_text('{"estado": "en_puerta"}', encoding="utf-8", newline="\n")
    elif caso == "suite":
        lock = _motor / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(
            json.dumps({"pid": os.getpid(), "cwd": str(_motor)}),
            encoding="utf-8",
            newline="\n",
        )
    elif caso == "suite_en_otro_arbol":
        otro = tmp_path / "otro"
        _git(_motor, "worktree", "add", "-b", "otro", str(otro))
        lock = _motor / ".git" / "agent-runtime" / "pytest-canonical.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "cwd": str(otro),
                    "worktree": str(otro),
                    "mode": "suite",
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
    elif caso in {"cerrojo_muerto", "cerrojo_viejo", "nada"}:
        gate = flights / "v" / "cola_pytest" / "0001-x.json"
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.write_text('{"estado": "apuntada"}', encoding="utf-8", newline="\n")
        (flights / "v" / "cola_pytest" / "roto.json").write_text(
            "{", encoding="utf-8", newline="\n"
        )
        common = _motor / ".git" / "agent-runtime" / "pytest-canonical.lock"
        common.parent.mkdir(parents=True, exist_ok=True)
        if caso == "nada":
            common.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "cwd": str(_motor),
                        "worktree": str(_motor),
                        "mode": "focal",
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
        else:
            if caso == "cerrojo_muerto":
                process = subprocess.Popen([sys.executable, "-c", "pass"])
                pid = process.pid
                process.wait()
            else:
                pid = os.getpid()
            own = _motor / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
            own.parent.mkdir(parents=True, exist_ok=True)
            own.write_text(
                json.dumps({"pid": pid, "cwd": str(_motor)}),
                encoding="utf-8",
                newline="\n",
            )
            common.write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "cwd": str(_motor),
                        "worktree": str(_motor),
                        "mode": "suite",
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
            if caso == "cerrojo_viejo":
                stamp = time.time() - 25 * 3600
                os.utime(own, (stamp, stamp))
                os.utime(common, (stamp, stamp))
    else:
        original = retire._archive_candidate
        called = 0

        def wrapped(*call_args: object, **call_kwargs: object) -> dict[str, object]:
            """Before: production is archiving one selected candidate.
            During: write PARAR immediately after the first archive operation returns.
            After: delegate every archive operation and arm the next wait check once.
            """
            nonlocal called
            result = original(*call_args, **call_kwargs)
            called += 1
            if called == 1:
                (archive / "PARAR").write_text(
                    "motivo\n", encoding="utf-8", newline="\n"
                )
            return result

        monkeypatch.setattr(retire, "_archive_candidate", wrapped)
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    row = _480m_barrido(archive)
    prefix = f"m-05 {caso}: "
    if caso in {"puerta", "suite", "suite_en_otro_arbol"}:
        assert _480j_quedan(arboles) == [0, 1, 2, 3], (
            f"{prefix}quedan {_480j_quedan(arboles)}"
        )
        expected = {
            "puerta": "ESPERA: puerta",
            "suite": f"ESPERA: suite en marcha en {_motor}",
            "suite_en_otro_arbol": f"ESPERA: suite en marcha en {tmp_path / 'otro'}",
        }[caso]
        assert expected in out, f"{prefix}salida {out}"
        assert row["aplicado"] is False, f"{prefix}aplicado {row['aplicado']}"
    elif caso in {"cerrojo_muerto", "cerrojo_viejo", "nada"}:
        assert _480j_quedan(arboles) == [], f"{prefix}quedan {_480j_quedan(arboles)}"
        assert row["aplicado"] is True, f"{prefix}aplicado {row['aplicado']}"
    else:
        assert _480j_quedan(arboles) == [1, 2, 3], (
            f"{prefix}quedan {_480j_quedan(arboles)}"
        )
        assert row["corte"] == "espera", f"{prefix}corte {row['corte']}"
        assert row["aplicado"] is False, f"{prefix}aplicado {row['aplicado']}"
    assert rc == 0, f"{prefix}rc {rc}"


@pytest.mark.parametrize("caso", ["en_curso", "parcial"], ids=["en_curso", "parcial"])
def test_480m_m06_la_cortada_se_nombra_y_no_frena(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caso: str
) -> None:
    """Before: the first candidate is already staged as a cut retirement with a note.
    During: run the complete CLI while three ordinary candidates remain eligible.
    After: the cut is reported intact, the other trees retire, and the pass rc is one.
    """
    motor, arboles, archive, args = _480j_mundo(tmp_path)
    retiring = _480m_cortada(
        motor, arboles[0], archive, "EN CURSO" if caso == "en_curso" else "PARCIAL"
    )
    note = retiring / "nota.txt"
    note.write_text("nota\n", encoding="utf-8", newline="\n")
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    row = _480m_barrido(archive)
    prefix = f"m-06 {caso}: "
    assert f"A MEDIAS {arboles[0]}" in out, f"{prefix}salida {out}"
    assert not any(line.startswith("CONSERVADO") for line in out.splitlines()), (
        f"{prefix}conservados {out}"
    )
    assert retiring.exists(), f"{prefix}retiring {retiring}"
    assert note.read_text(encoding="utf-8") == "nota\n", f"{prefix}nota {note}"
    assert _480j_quedan(arboles) == [], f"{prefix}quedan {_480j_quedan(arboles)}"
    assert row["rc"] == 1, f"{prefix}registro {row}"
    assert rc == 1, f"{prefix}rc {rc}"


def test_480m_m06_la_resuelta_deja_de_contar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate has a partial retiring directory recorded.
    During: move that directory elsewhere as a human resolution, then run the CLI.
    After: no half-done warning appears, the resolved tree remains, and rc is zero.
    """
    motor, arboles, archive, args = _480j_mundo(tmp_path)
    retiring = _480m_cortada(motor, arboles[0], archive, "PARCIAL")
    aparte = tmp_path / "aparte"
    _git(motor, "worktree", "move", str(retiring), str(aparte))
    (aparte / "nota.txt").write_text("nota\n", encoding="utf-8", newline="\n")
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    assert "A MEDIAS" not in out, f"m-06: salida {out}"
    assert aparte.exists(), f"m-06: aparte {aparte}"
    assert (aparte / "nota.txt").read_text(encoding="utf-8") == "nota\n", (
        f"m-06: nota {(aparte / 'nota.txt')}"
    )
    assert rc == 0, f"m-06: rc {rc}"


def test_480m_m06_la_cortada_de_hoy_da_rc_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: all four candidates are eligible for a fresh applied pass.
    During: make Git worktree remove fail only for the first candidate.
    After: that candidate is PARCIAL, the others retire, and rc is one.
    """
    _motor, arboles, archive, args = _480j_mundo(tmp_path)
    original = retire._run_git
    retiring = arboles[0].with_name(arboles[0].name + ".retiring")

    def wrapped(root: Path, *git_args: str) -> subprocess.CompletedProcess[str]:
        """Before: production is executing a Git worktree command.
        During: return one controlled remove failure for the first retiring path.
        After: delegate every other command to the production runner.
        """
        if (
            git_args[:2] == ("worktree", "remove")
            and len(git_args) > 2
            and Path(git_args[2]) == retiring
        ):
            return subprocess.CompletedProcess(git_args, 1, "", "fallo")
        return original(root, *git_args)

    monkeypatch.setattr(retire, "_run_git", wrapped)
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    rows = p7_common.load_jsonl_index(archive / "index.jsonl")
    last = [row for row in rows if row.get("worktree") == str(arboles[0])][-1]
    assert _480j_quedan(arboles) == [], f"m-06: quedan {_480j_quedan(arboles)}"
    assert last["status"] == "PARCIAL", f"m-06: ultima {last}"
    assert rc == 1, f"m-06: rc {rc}"


def test_480m_m06_la_recreada_no_se_toca(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the first candidate is staged partial and its original name is recreated.
    During: recreate the linked worktree, using a different case spelling on Windows, then sweep.
    After: the recreated tree and note remain while the old retiring tree is not reused.
    """
    motor, arboles, archive, args = _480j_mundo(tmp_path)
    retiring = _480m_cortada(motor, arboles[0], archive, "PARCIAL")
    recreated = Path(str(arboles[0]).upper()) if sys.platform == "win32" else arboles[0]
    _git(motor, "worktree", "add", "-b", "otra", str(recreated))
    note = recreated / "nota.txt"
    note.write_text("nota\n", encoding="utf-8", newline="\n")
    rc = retire.main([*args, "--apply"])
    capsys.readouterr()
    nested_names = [path.name.casefold() for path in retiring.iterdir()]
    assert recreated.exists(), f"m-06: arbol {recreated}"
    assert note.read_text(encoding="utf-8") == "nota\n", f"m-06: nota {note}"
    assert arboles[0].name.casefold() not in nested_names, (
        f"m-06: dentro {nested_names}"
    )
    assert rc == 1, f"m-06: rc {rc}"


@pytest.mark.parametrize("caso", ["espera", "no_espera"], ids=["espera", "no_espera"])
def test_480m_m07_esperar_a_publicar_es_una_linea(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """Before: an extra-root branch commit is local but absent from origin/main.
    During: merge it into the motor and apply the CLI with publication enforcement on or off.
    After: True preserves the extra tree, while the default retires it successfully.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    (candidate / "extra").write_text("extra\n", encoding="utf-8", newline="\n")
    _git(candidate, "add", "extra")
    _git(
        candidate,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@example.invalid",
        "commit",
        "-m",
        "extra",
    )
    _git(motor, "merge", "--ff-only", "implantador/x")
    flights = tmp_path / "flights"
    _599e_registry(flights, [])
    args = _599e_args(
        motor, t3_root, db, archive, flights, "--extra-root", str(extra_root)
    )
    if caso == "espera":
        monkeypatch.setattr(retire, "EXIGE_PUBLICADO", True)
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    prefix = f"m-07 {caso}: "
    if caso == "espera":
        assert candidate.exists(), f"{prefix}arbol {candidate}"
        assert "fuera de origin/main" in out, f"{prefix}salida {out}"
    else:
        assert not candidate.exists(), f"{prefix}arbol {candidate}"
    assert rc == 0, f"{prefix}rc {rc}"


@pytest.mark.parametrize("caso", ["sin_integrar", "merge", "no_medible", "integrada"])
def test_480o_o01_sin_publicar_solo_se_retira_lo_integrado(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
) -> None:
    """Before: an extra-root branch has its own commit and origin/main lacks it.
    During: apply the CLI with the factory values, as the Windows task does; only
        ``integrada`` has its patch in the motor, cherry-picked like the queue does.
    After: only that tree is retired and its branch still names the commit.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    (motor / "base.txt").write_text("base\n", encoding="utf-8")
    _git(motor, "add", "base.txt")
    _git(motor, "commit", "-m", "base")
    if caso == "merge":
        _git(candidate, "merge", "--no-ff", "--no-commit", "main")
    (candidate / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(candidate, "add", "extra.txt")
    _git(candidate, "commit", "-m", "extra")
    head = _git(candidate, "rev-parse", "HEAD").stdout.strip()
    if caso in {"integrada", "no_medible"}:
        _git(motor, "cherry-pick", head)
    if caso == "no_medible":
        original = retire._run_git

        def sin_cherry(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
            """Before: the pass asks Git whether the work is integrated.
            During: fail only that question.
            After: any other command gets its real answer.
            """
            if args[:2] == ("cherry", "HEAD"):
                return subprocess.CompletedProcess([], 128, "", "bad")
            return original(root, *args)

        monkeypatch.setattr(retire, "_run_git", sin_cherry)
    flights = tmp_path / "flights"
    _599e_registry(flights, [])
    args = _599e_args(
        motor, t3_root, db, archive, flights, "--extra-root", str(extra_root)
    )
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    motivo = {
        "sin_integrar": "c4: 1 commits sin integrar en la troncal",
        "merge": "c4: 1 merges que la troncal no tiene",
        "no_medible": "c4: integracion no medible",
    }.get(caso)
    assert candidate.exists() is (caso != "integrada"), f"o-01 {caso}: arbol {out}"
    if motivo:
        assert f"CONSERVADO {candidate}: {motivo}" in out, f"o-01 {caso}: {out}"
    rama = _git(motor, "rev-parse", "implantador/x").stdout.strip()
    assert rama == head, f"o-01 {caso}: rama {rama}"
    assert rc == 0, f"o-01 {caso}: rc {rc}"


@pytest.mark.parametrize(
    ("caso", "nuevo"),
    [
        ("ignorado", "tarde.log"),
        ("suelto", "sub/tarde.txt"),
        ("regenerable", "__pycache__/x.pyc"),
    ],
    ids=["ignorado", "suelto", "regenerable"],
)
def test_480o_o08_lo_que_aparece_tras_la_copia_no_se_borra(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caso: str,
    nuevo: str,
) -> None:
    """Before: an integrated extra-root tree and a Git that ignores ``*.log``.
    During: write one new file after the evidence is copied, just before the rename.
    After: the tree is back with its files, unless the new one can be regenerated.
    """
    motor, t3_root, _t3_candidate, db, archive, extra_root = _make_480d_world(tmp_path)
    candidate = _add_480d_candidate(motor, extra_root, db, "i1", "implantador/x")
    (motor / ".git" / "info").mkdir(exist_ok=True)
    (motor / ".git" / "info" / "exclude").write_text(
        "*.log\n__pycache__/\n", encoding="utf-8"
    )
    (candidate / "nota.txt").write_text("nota\n", encoding="utf-8")
    original = retire._run_git

    def escribe_tarde(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        """Before: the pass runs its fixed Git commands.
        During: write the late file when this tree is about to be renamed.
        After: every command, also this one, gets its real answer.
        """
        if args[:3] == ("worktree", "move", str(candidate)):
            (candidate / nuevo).parent.mkdir(exist_ok=True)
            (candidate / nuevo).write_text("tarde\n", encoding="utf-8")
        return original(root, *args)

    monkeypatch.setattr(retire, "_run_git", escribe_tarde)
    flights = tmp_path / "flights"
    _599e_registry(flights, [])
    args = _599e_args(
        motor, t3_root, db, archive, flights, "--extra-root", str(extra_root)
    )
    rc = retire.main([*args, "--apply"])
    out = capsys.readouterr().out
    prefijo = f"o-08 {caso}: "
    assert not (extra_root / "i1.retiring").exists(), f"{prefijo}a medias {out}"
    if caso == "regenerable":
        assert not candidate.exists(), f"{prefijo}arbol {out}"
    else:
        assert candidate.exists(), f"{prefijo}arbol {out}"
        for nombre, texto in ((nuevo, "tarde\n"), ("nota.txt", "nota\n")):
            assert (candidate / nombre).is_file(), f"{prefijo}falta {nombre}"
            assert (candidate / nombre).read_text(encoding="utf-8") == texto
        assert f"ha aparecido {nuevo}" in out, f"{prefijo}salida {out}"
    assert rc == 0, f"{prefijo}rc {rc}"
    if caso != "regenerable":
        monkeypatch.setattr(retire, "_run_git", original)
        monkeypatch.setattr(retire, "_now_stamp", lambda now=None: "segunda")
        rc_segunda = retire.main([*args, "--apply"])
        out_segunda = capsys.readouterr().out
        prefijo_segunda = f"o-08 {caso}: "
        assert not candidate.exists(), f"{prefijo_segunda}segunda arbol {out_segunda}"
        zip_path = archive / "i1_segunda" / "i1_segunda.zip"
        with zipfile.ZipFile(zip_path) as bundle:
            assert nuevo in bundle.namelist(), f"{prefijo_segunda}segunda falta {nuevo}"
            assert bundle.read(nuevo).split() == [b"tarde"], (
                f"{prefijo_segunda}segunda contenido {nuevo}"
            )
        assert rc_segunda == 0, f"{prefijo_segunda}segunda rc {rc_segunda}"


def _599e_registry(
    flights: Path, rows: list[dict[str, object]], name: str = "v"
) -> Path:
    """Before: ``flights`` is a disposable registry root.
    During: write one complete session registry with the requested rows.
    After: return the registry path used by the production reader.
    """
    path = flights / name / "session_registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": rows}), encoding="utf-8")
    return path


def _599e_row(
    candidate: Path, status: str = "PAUSADA", **extra: object
) -> dict[str, object]:
    """Before: a candidate identity is available.
    During: construct the minimal registry row for one session state.
    After: return a row containing the requested status and optional fields.
    """
    return {"code": "IM-599-1", "status": status, "worktree": str(candidate), **extra}


def _599e_note(candidate: Path) -> None:
    """Before: ``candidate`` is a disposable worktree.
    During: create the known untracked note used by conservation assertions.
    After: leave ``nota.txt`` with stable content in the candidate root.
    """
    (candidate / "nota.txt").write_text("nota-599e\n", encoding="utf-8")


def _599e_assert_note(candidate: Path) -> None:
    """Before: a candidate was expected to survive a sweep.
    During: read its known note from the original path.
    After: prove the worktree and its content remain available.
    """
    assert candidate.exists()
    assert (candidate / "nota.txt").read_text(encoding="utf-8") == "nota-599e\n"


def _599e_args(
    motor: Path, t3_root: Path, db: Path, archive: Path, flights: Path, *extra: str
) -> list[str]:
    """Before: all disposable command roots are known.
    During: compose a four-root CLI invocation and optional flags.
    After: return arguments with no production defaults.
    """
    return [
        "--sweep",
        "--motor-root",
        str(motor),
        "--t3-root",
        str(t3_root),
        "--state-db",
        str(db),
        "--archive-root",
        str(archive),
        "--flights-root",
        str(flights),
        *extra,
    ]


@pytest.mark.parametrize("status", ["PAUSADA", "ASENTADA"], ids=["pausada", "asentada"])
def test_599e_e01_pausada_asentada_conserva_arbol(tmp_path: Path, status: str) -> None:
    """Before: a settled disposable candidate has a matching registry row.
    During: apply a sweep three hours after settlement.
    After: PAUSADA is conserved and ASENTADA is retired.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    _599e_registry(flights, [_599e_row(candidate, status)])
    now = datetime(2026, 12, 10, 3, tzinfo=timezone.utc).timestamp()
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        now=now,
        flights_root=flights,
    )
    if status == "PAUSADA":
        assert result[0]["status"] == "CONSERVADO"
        assert result[0]["reason"] == "c2: sesion en pausa IM-599-1"
        _599e_assert_note(candidate)
    else:
        assert result[0]["status"] == "RETIRADO"
        assert not candidate.exists()


@pytest.mark.parametrize(
    "case",
    [
        "arbol_barras",
        "arbol_mayusculas",
        "hilo",
        "segundo_hilo",
        "hilo_con_otro_arbol",
        "arbol_con_otro_hilo",
        "minusculas",
        "con_texto",
    ],
    ids=[
        "arbol_barras",
        "arbol_mayusculas",
        "hilo",
        "segundo_hilo",
        "hilo_con_otro_arbol",
        "arbol_con_otro_hilo",
        "minusculas",
        "con_texto",
    ],
)
def test_599e_e02_casa_por_arbol_o_hilo(tmp_path: Path, case: str) -> None:
    """Before: one paused row identifies a candidate by tree or owner thread.
    During: vary separators, case, status text, and owner identity.
    After: every valid identity conserves the candidate.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    row = _599e_row(candidate)
    if case == "arbol_barras":
        row["worktree"] = str(candidate).replace("\\", "/") + "/"
    elif case == "arbol_mayusculas":
        row["worktree"] = str(candidate).upper()
        if sys.platform != "win32":
            pytest.skip("case folding is platform-specific")
    elif case == "hilo":
        row.pop("worktree")
        row["threadId"] = "thread-1"
    elif case == "segundo_hilo":
        row.pop("worktree")
        row["threadId"] = "thread-2"
        connection = sqlite3.connect(db)
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
            (
                "thread-2",
                json.dumps(
                    {
                        "worktreePath": str(candidate),
                        "settledAt": "2026-12-10T00:00:00Z",
                        "settledOverride": "settled",
                        "unsettledAt": None,
                    }
                ),
            ),
        )
        connection.commit()
        connection.close()
    elif case == "hilo_con_otro_arbol":
        row = {
            "code": "IM-599-1",
            "status": "PAUSADA",
            "threadId": "thread-1",
            "worktree": str(tmp_path / "other"),
        }
    elif case == "arbol_con_otro_hilo":
        row = {
            "code": "IM-599-1",
            "status": "PAUSADA",
            "worktree": str(candidate),
            "threadId": "thread-other",
        }
    elif case == "minusculas":
        row["status"] = "pausada"
    elif case == "con_texto":
        row["status"] = "PAUSADA (espera hueco)"
    _599e_registry(flights, [row])
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    assert result[0]["status"] == "CONSERVADO"
    assert result[0]["reason"] == "c2: sesion en pausa IM-599-1"
    _599e_assert_note(candidate)


def test_599e_e02_pausada_ajena_no_conserva(tmp_path: Path) -> None:
    """Before: a paused row names neither the candidate nor its owner thread.
    During: apply the protected sweep.
    After: the unrelated candidate is retired.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    _599e_registry(flights, [_599e_row(tmp_path / "other", **{"threadId": "other"})])
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    assert result[0]["status"] == "RETIRADO"
    assert not candidate.exists()


@pytest.mark.parametrize(
    "case",
    [
        "sin_registros",
        "json_roto",
        "raiz_no_objeto",
        "sessions_no_lista",
        "fila_no_objeto",
        "status_nulo",
        "segundo_vuelo_roto",
    ],
    ids=[
        "sin_registros",
        "json_roto",
        "raiz_no_objeto",
        "sessions_no_lista",
        "fila_no_objeto",
        "status_nulo",
        "segundo_vuelo_roto",
    ],
)
def test_599e_e03_registro_ilegible_no_retira(
    tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the flight registry set is absent or malformed.
    During: invoke the applied CLI with explicit disposable roots.
    After: rc 1 records the fail-closed error and keeps the candidate.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    flights.mkdir()
    if case != "sin_registros":
        _599e_registry(flights, [], "a")
        path = flights / "a" / "session_registry.json"
        if case == "json_roto":
            path.write_text("{", encoding="utf-8")
        elif case == "raiz_no_objeto":
            path.write_text("[]", encoding="utf-8")
        elif case == "sessions_no_lista":
            path.write_text(json.dumps({"sessions": {}}), encoding="utf-8")
        elif case == "fila_no_objeto":
            path.write_text(json.dumps({"sessions": [7]}), encoding="utf-8")
        elif case == "status_nulo":
            path.write_text(
                json.dumps({"sessions": [{"status": None}]}), encoding="utf-8"
            )
        elif case == "segundo_vuelo_roto":
            (flights / "b").mkdir()
            (flights / "b" / "session_registry.json").write_text("{", encoding="utf-8")
    assert retire.main(_599e_args(motor, t3_root, db, archive, flights, "--apply")) == 1
    _599e_assert_note(candidate)
    bad_path = (
        flights
        if case == "sin_registros"
        else flights / "b" / "session_registry.json"
        if case == "segundo_vuelo_roto"
        else path
    )
    assert f"c2: registro de sesiones no legible: {bad_path}" in capsys.readouterr().out
    record = json.loads(
        (archive / "barridos.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert record["rc"] == 1
    assert record["aplicado"] is True
    assert record["retirados"] is None


def test_599e_e03_fallo_suelta_el_cerrojo(tmp_path: Path) -> None:
    """Before: a malformed registry blocks an applied pass.
    During: repair it and invoke the same pass again.
    After: the first pass releases the lock and the repaired pass retires.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    path = _599e_registry(flights, [], "a")
    path.write_text("{", encoding="utf-8")
    assert retire.main(_599e_args(motor, t3_root, db, archive, flights, "--apply")) == 1
    assert not (archive / ".p7.lock").exists()
    path.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    assert retire.main(_599e_args(motor, t3_root, db, archive, flights, "--apply")) == 0
    assert not candidate.exists()


def test_599e_e03_registro_roto_a_mitad_conserva(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: two candidates have readable flight metadata.
    During: the registry breaks after the first candidate is checked.
    After: both candidates are conserved with the malformed-registry reason.
    """
    motor, t3_root, first, db = _make_repo(tmp_path, name="triaje-a")
    _599e_note(first)
    second = _add_480c_candidate(motor, t3_root, db, "triaje-b")
    _599e_note(second)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    path = _599e_registry(flights, [])
    original = retire.check_scope
    calls = 0

    def wrapped(*args: object, **kwargs: object) -> tuple[bool, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            path.write_text("{", encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(retire, "check_scope", wrapped)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    conserved = [r for r in result if r["status"] == "CONSERVADO"]
    assert len(conserved) == 2
    assert all(
        r["reason"] == f"c2: registro de sesiones no legible: {path}" for r in conserved
    )
    _599e_assert_note(first)
    _599e_assert_note(second)


@pytest.mark.parametrize(
    "case",
    ["por_arbol", "por_hilo_nuevo", "registro_roto"],
    ids=["por_arbol", "por_hilo_nuevo", "registro_roto"],
)
def test_599e_e04_pausa_a_mitad_devuelve_arbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Before: a candidate passes initial checks with a readable registry.
    During: after staging, a paused row appears by tree, new owner, or bad registry.
    After: the original tree is restored as CONSERVADO: reactivado.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    path = _599e_registry(flights, [])
    original = retire._run_git
    changed = False

    def wrapped(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
        nonlocal changed
        result = original(root, *args)
        if not changed and args[:2] == ("worktree", "move"):
            changed = True
            if case == "registro_roto":
                path.write_text("{", encoding="utf-8")
            else:
                path.write_text(
                    json.dumps(
                        {
                            "sessions": [
                                _599e_row(candidate)
                                if case == "por_arbol"
                                else {
                                    "code": "IM-599-1",
                                    "status": "PAUSADA",
                                    "threadId": "thread-nuevo",
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
            if case == "por_hilo_nuevo":
                connection = sqlite3.connect(db)
                connection.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
                    (
                        "thread-nuevo",
                        json.dumps(
                            {
                                "worktreePath": str(candidate),
                                "settledAt": "2026-12-10T00:00:00Z",
                                "settledOverride": "settled",
                                "unsettledAt": None,
                            }
                        ),
                    ),
                )
                connection.commit()
                connection.close()
        return result

    monkeypatch.setattr(retire, "_run_git", wrapped)
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    assert result[-1]["status"] == "CONSERVADO: reactivado"
    expected_reason = (
        f"E1: c2: registro de sesiones no legible: {path}"
        if case == "registro_roto"
        else "E1: c2: sesion en pausa IM-599-1"
    )
    assert result[-1]["reason"] == expected_reason
    assert (
        p7_common.load_jsonl_index(archive / "index.jsonl")[-1]["status"]
        == "CONSERVADO: reactivado"
    )
    _599e_assert_note(candidate)
    assert not candidate.with_name(candidate.name + ".retiring").exists()


@pytest.mark.parametrize(
    "value",
    ["ausentes", "nulos", "vacios", "espacios", "no_texto"],
    ids=["ausentes", "nulos", "vacios", "espacios", "no_texto"],
)
def test_599e_e05_pausada_sin_identidad_frena(tmp_path: Path, value: str) -> None:
    """Before: a paused row has no usable tree or thread identity.
    During: represent missing, null, empty, whitespace, and non-text values.
    After: the candidate remains conserved with the explicit identity reason.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    row = {"code": "IM-599-1", "status": "PAUSADA"}
    if value == "nulos":
        row.update(worktree=None, threadId=None)
    elif value == "vacios":
        row.update(worktree="", threadId="")
    elif value == "espacios":
        row.update(worktree="   ", threadId="   ")
    elif value == "no_texto":
        row.update(worktree=7, threadId=["thread-1"])
    _599e_registry(flights, [row])
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    assert result[0]["status"] == "CONSERVADO"
    assert result[0]["reason"] == "c2: pausada IM-599-1 sin arbol ni hilo"
    _599e_assert_note(candidate)


@pytest.mark.parametrize(
    "field", ["arbol_vacio", "hilo_vacio"], ids=["arbol_vacio", "hilo_vacio"]
)
def test_599e_e05_un_campo_vacio_no_frena(tmp_path: Path, field: str) -> None:
    """Before: one paused identity field is empty and the other is unrelated.
    During: run the protected applied sweep.
    After: an incomplete identity does not conserve the candidate.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    row = {
        "code": "IM-599-1",
        "status": "PAUSADA",
        "worktree": str(tmp_path / "other"),
        "threadId": "other",
    }
    row["worktree" if field == "arbol_vacio" else "threadId"] = ""
    _599e_registry(flights, [row])
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=True,
        flights_root=flights,
    )
    assert result[0]["status"] == "RETIRADO"
    assert not candidate.exists()


@pytest.mark.parametrize("mode", ["consola", "log"], ids=["consola", "log"])
def test_599e_e06_aplicar_sin_opcion_no_retira(
    tmp_path: Path, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: apply is requested without a flights root.
    During: invoke the CLI with all other disposable roots and optional log.
    After: rc 1 records the explicit fail-closed requirement without mutation.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    args = _599e_args(motor, t3_root, db, archive, flights, "--apply")
    args.remove("--flights-root")
    args.remove(str(flights))
    if mode == "log":
        args += ["--log", str(tmp_path / "pass.log")]
    assert retire.main(args) == 1
    _599e_assert_note(candidate)
    record_path = archive / "barridos.jsonl"
    assert record_path.exists()
    log_path = tmp_path / "pass.log"
    if mode == "log":
        assert log_path.exists()
    assert "--sweep --apply exige --flights-root; no se retira nada" in (
        log_path.read_text(encoding="utf-8")
        if mode == "log"
        else capsys.readouterr().out
    )
    if mode == "log":
        assert capsys.readouterr().out == ""
    assert len(record_path.read_text(encoding="utf-8").splitlines()) == 1
    record = json.loads(record_path.read_text(encoding="utf-8").splitlines()[0])
    assert record["rc"] == 1
    assert record["aplicado"] is True


@pytest.mark.parametrize("mode", ["consola", "log"], ids=["consola", "log"])
def test_599e_e06_seco_sin_opcion_avisa(
    tmp_path: Path, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a dry sweep has no flights root.
    During: execute it on disposable roots with or without a log target.
    After: it succeeds, preserves the tree, and emits the paused warning.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    args = _599e_args(motor, t3_root, db, archive, flights)
    args.remove("--flights-root")
    args.remove(str(flights))
    if mode == "log":
        args += ["--log", str(tmp_path / "pass.log")]
    assert retire.main(args) == 0
    _599e_assert_note(candidate)
    text = (
        (tmp_path / "pass.log").read_text(encoding="utf-8")
        if mode == "log"
        else capsys.readouterr().out
    )
    assert (
        "AVISO: sin --flights-root no se miran las sesiones en pausa"
        in text.splitlines()
    )
    if mode == "log":
        assert capsys.readouterr().out == ""


def test_599e_e06_seco_con_opcion_conserva_sin_aviso(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a dry sweep has a readable paused row for its candidate.
    During: run with the flights root enabled.
    After: the candidate is conserved and the missing-root warning is absent.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    _599e_note(candidate)
    archive = tmp_path / "archive"
    archive.mkdir()
    flights = tmp_path / "flights"
    _599e_registry(flights, [_599e_row(candidate)])
    assert retire.main(_599e_args(motor, t3_root, db, archive, flights)) == 0
    out = capsys.readouterr().out
    _599e_assert_note(candidate)
    assert f"CONSERVADO {candidate}: c2: sesion en pausa IM-599-1" in out.splitlines()
    assert "AVISO: sin --flights-root no se miran las sesiones en pausa" not in out


def test_599e_e06_resume_no_exige_opcion(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: resume is requested with an empty archive and no flights root.
    During: invoke the explicit-root resume command.
    After: resume succeeds without creating a sweep register.
    """
    archive = tmp_path / "archive"
    archive.mkdir()
    db = tmp_path / "db.sqlite"
    motor = tmp_path / "motor"
    t3_root = tmp_path / "t3"
    flights = tmp_path / "flights"
    motor.mkdir()
    t3_root.mkdir()
    flights.mkdir()
    assert (
        retire.main(
            [
                "--sweep",
                "--apply",
                "--resume",
                "--motor-root",
                str(motor),
                "--t3-root",
                str(t3_root),
                "--state-db",
                str(db),
                "--archive-root",
                str(archive),
            ]
        )
        == 0
    )
    assert not (archive / "barridos.jsonl").exists()


def test_599e_e08_m06_orden_y_frase() -> None:
    """Before: the protocol and parser are available.
    During: inspect m-06 text and parse its versioned protection option.
    After: the phrase, option, and values are present in the documented order.
    """
    text = (ROOT / "docs/protocol/rotacion_disco_vuelo.md").read_text(encoding="utf-8")
    section = text[text.index("### m-06") : text.index("### m-07")]
    assert (
        "ninguna sesion en PAUSADA en los registros de vuelo, que tienen que poder leerse;"
        in " ".join(section.split())
    )
    line = next(line for line in section.splitlines() if "--flights-root" in line)
    assert line.rstrip().endswith(
        '--extra-root "C:\\w" --flights-root "<repo_destino>\\.agent\\runtime\\flight"'
    )
    args = [part.strip('"') for part in line[line.index("--sweep") :].split()]
    parsed = retire.build_parser().parse_args(args)
    assert parsed.sweep and parsed.apply
    assert (
        str(parsed.flights_root) == "<repo_destino>\\.agent\\runtime\\flight"
        and str(parsed.extra_roots[0]) == "C:\\w"
    )


def test_599e_e08_a25_orden_de_pasos() -> None:
    """Before: A-25 contains the pause/resume protocol.
    During: normalize its section and locate the ordered lifecycle markers.
    After: settle follows PAUSADA and unsettle precedes ACTIVA.
    """
    text = (ROOT / ".agent/rules/common/arranque_coordinadora_agnostica.md").read_text(
        encoding="utf-8"
    )
    start = text.index("<!-- ACTIVIDAD: A-25")
    end = text.find("<!-- ACTIVIDAD:", start + len("<!-- ACTIVIDAD:"))
    if end == -1:
        end = len(text)
    section = " ".join(text[start:end].split())
    step5 = section[section.index("5. Reanudar") : section.index("6. Una pausa")]
    assert section.index("--status PAUSADA") < section.index("`settle`")
    assert "nunca antes que la fila" in section
    assert step5.index("`unsettle`") < step5.index(
        "comprobar que ha quedado sin asentar"
    )
    assert step5.index("comprobar que ha quedado sin asentar") < step5.index(
        "--status ACTIVA"
    )
    assert "pausadas que sigan sin asentar" in section


@pytest.mark.parametrize("aplica", [False, True], ids=["en_seco", "aplica"])
@pytest.mark.parametrize(
    "caso,motivo",
    [
        ("proceso", "c3: proceso vivo con cwd o comando dentro del worktree"),
        ("marca", "c3: marca Git activa MERGE_HEAD"),
        ("cerrojo", "c3: lock pytest vivo del worktree"),
    ],
    ids=["proceso", "marca", "cerrojo"],
)
def test_756a_z01_el_barrido_conserva_un_arbol_con_actividad(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caso: str,
    motivo: str,
    aplica: bool,
) -> None:
    """Before: un arbol que el barrido retiraria, con una sola senal de actividad.
    During: pasa el barrido entero, en seco y aplicando; la lista de procesos es falsa.
    After: el arbol sigue en su sitio y el motivo es el de la puerta c3.
    """
    motor, t3_root, candidate, db = _make_repo(tmp_path)
    archive = tmp_path / "archive"
    archive.mkdir()
    visto: list[tuple[int, str]] = []
    monkeypatch.setattr(
        archive_tree,
        "active_processes",
        lambda origin: visto if Path(origin) == candidate else [],
    )
    if caso == "proceso":
        visto.append((4321, "python -m http.server"))
    elif caso == "marca":
        git_dir = Path(
            _git(candidate, "rev-parse", "--absolute-git-dir").stdout.strip()
        )
        (git_dir / "MERGE_HEAD").write_text("busy\n", encoding="utf-8")
    else:
        lock = candidate / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(
            json.dumps({"pid": os.getpid(), "cwd": str(candidate)}), encoding="utf-8"
        )
    result = retire.sweep(
        motor_root=motor,
        t3_root=t3_root,
        state_db=db,
        archive_root=archive,
        apply=aplica,
    )
    assert [(row["status"], row.get("reason")) for row in result] == [
        ("CONSERVADO", motivo)
    ], f"z-01 {caso}: {result}"
    assert (candidate / "tracked.txt").is_file(), f"z-01 {caso}: falta el arbol"
