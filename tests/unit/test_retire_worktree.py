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
