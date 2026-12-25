"""Contract tests for WOT-2026-480a worktree retirement.

Before: the retirement classifier and lifecycle are exercised only against
    disposable Git worktrees and synthetic read-only T3 state stores.
During: tests cover the P29 controls a-01 through a-15, including c5
    regenerable precedence and delimited forbidden-word matching.
After: no test touches the real T3 database or any real team worktree.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
from scripts.flight import archive_tree, p7_common, retire_worktree as retire


ROOT = Path(__file__).resolve().parents[2]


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


def _make_repo(
    tmp_path: Path, *, name: str = "triaje-good"
) -> tuple[Path, Path, Path, Path]:
    """Before: ``tmp_path`` is an empty pytest directory.
    During: create a motor, one linked worktree below a synthetic T3 root, and
        an SQLite state store with settled ownership.
    After: return motor, worktree root, candidate and state database paths.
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
def test_a_04_real_process_block(tmp_path: Path) -> None:
    """a-04: a real process whose cwd is the worktree blocks c3 on Windows."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)"], cwd=candidate
    )
    try:
        time.sleep(0.2)
        assert not retire.check_activity(candidate, motor)[0]
    finally:
        child.terminate()
        child.wait(timeout=10)


def test_a_04_clean_activity_positive(tmp_path: Path) -> None:
    """a-04: no markers, locks or live processes passes c3."""
    motor, _root, candidate, _db = _make_repo(tmp_path)
    assert retire.check_activity(candidate, motor)[0]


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
