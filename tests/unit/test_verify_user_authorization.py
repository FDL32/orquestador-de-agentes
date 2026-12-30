"""Tests de WOT-2026-153v: verificador de procedencia del mensaje del usuario.

Privacidad: NINGUN texto, messageId ni threadId reales aparecen aqui. El
esquema es el DDL REAL medido en el PASO 0 contra una copia de statev2.sqlite
(solo `sqlite_master`, sin datos); las filas son SINTETICAS con las mismas
formas que el productor imprime.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.flight import verify_user_authorization as vua  # noqa: E402


def test_module_loads_by_path_without_repo_on_sys_path(tmp_path):
    """Ensure route-based flight loaders can import the verifier in isolation.

    Before: the verifier is loaded by file path from outside the repository
        with isolated interpreter imports, as the flight guards do.
    During: register the module before executing its spec in a subprocess.
    After: the module loads without a ``scripts`` package on ``sys.path``.
    """
    source = """
import importlib.util
import sys
from pathlib import Path

path = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("verify_user_authorization", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            source,
            str(REPO_ROOT / "scripts" / "flight" / "verify_user_authorization.py"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _clean_subprocess_env():
    env = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTHONHOME"):
        env.pop(name, None)
    return env


def test_suite_seal_deferred_import_works_without_pythonpath(tmp_path):
    source = """
import importlib.util
import sys
from pathlib import Path

path = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("verify_user_authorization", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
print(module._verify_suite_seal(Path(sys.argv[2]), "0" * 40))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            source,
            str(REPO_ROOT / "scripts" / "flight" / "verify_user_authorization.py"),
            str(tmp_path / "empty"),
        ],
        cwd=tmp_path,
        env=_clean_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "(False, 'suite-seal-missing')"


def test_suite_seal_injected_checker_does_not_modify_sys_path(tmp_path):
    source = """
import importlib.util
import sys
from pathlib import Path

motor_root = Path(sys.argv[1]).resolve()
path = motor_root / "scripts" / "flight" / "verify_user_authorization.py"
before = sys.path.count(str(motor_root))
spec = importlib.util.spec_from_file_location("verify_user_authorization", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
after_load = sys.path.count(str(motor_root))
module.assert_canonical_suite_green = lambda *_args: (
    False,
    {"reason": "not_fresh_injected"},
)
module._verify_suite_seal(Path(sys.argv[2]), "0" * 40)
after_call = sys.path.count(str(motor_root))
print(before, after_load, after_call)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            source,
            str(REPO_ROOT),
            str(tmp_path / "empty"),
        ],
        cwd=tmp_path,
        env=_clean_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0 0 0"


def test_suite_seal_deferred_import_is_idempotent(tmp_path):
    source = """
import importlib.util
import sys
from pathlib import Path

motor_root = Path(sys.argv[1]).resolve()
path = motor_root / "scripts" / "flight" / "verify_user_authorization.py"
spec = importlib.util.spec_from_file_location("verify_user_authorization", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module._verify_suite_seal(Path(sys.argv[2]), "0" * 40)
module._verify_suite_seal(Path(sys.argv[2]), "0" * 40)
print(sys.path.count(str(motor_root)))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            source,
            str(REPO_ROOT),
            str(tmp_path / "empty"),
        ],
        cwd=tmp_path,
        env=_clean_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1"


def test_cli_motor_fixture_reaches_suite_seal_without_pythonpath(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    fixture_wrapper = root / "scripts" / "flight" / "verify_user_authorization.py"
    fixture_wrapper.parent.mkdir(parents=True)
    fixture_wrapper.write_text("# synthetic motor wrapper fixture\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add wrapper")
    head = advance(root, "three")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    db = build_db(
        tmp_path / "db",
        rows=[
            {
                "message_id": "33333333-3333-4333-8333-333333333333",
                "text": context.expected.phrase,
            }
        ],
    )
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "flight" / "verify_user_authorization.py"),
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ],
        cwd=tmp_path,
        env=_clean_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == vua.EXIT_REJECTED
    assert "suite-seal-missing" in result.stdout
    assert "ModuleNotFoundError" not in result.stderr


# DDL REAL copiado de sqlite_master de la copia de statev2.sqlite (solo esquema).
MESSAGES_DDL = """
CREATE TABLE orchestration_v2_projection_messages (
      message_id TEXT PRIMARY KEY,
      thread_id TEXT NOT NULL,
      run_id TEXT,
      node_id TEXT,
      role TEXT NOT NULL,
      streaming INTEGER NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      payload_json TEXT NOT NULL
    );
"""

THREADS_DDL = """
CREATE TABLE orchestration_v2_projection_threads (
      thread_id TEXT PRIMARY KEY,
      project_id TEXT NOT NULL,
      title TEXT NOT NULL,
      default_provider TEXT NOT NULL,
      runtime_mode TEXT NOT NULL,
      interaction_mode TEXT NOT NULL,
      active_provider_thread_id TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      archived_at TEXT,
      deleted_at TEXT,
      payload_json TEXT NOT NULL
    , provider_instance_id TEXT);
"""

INDEXES_DDL = """
CREATE INDEX orchestration_v2_projection_messages_thread_created_idx
    ON orchestration_v2_projection_messages(thread_id, created_at, message_id);
CREATE INDEX orchestration_v2_projection_messages_run_idx
    ON orchestration_v2_projection_messages(run_id);
CREATE INDEX orchestration_v2_projection_threads_project_updated_idx
    ON orchestration_v2_projection_threads(project_id, updated_at);
"""

SYNTH_THREAD = "11111111-1111-4111-8111-111111111111"
SYNTH_THREAD_MCP = "mcp:22222222-2222-4222-8222-222222222222"
SYNTH_THREAD_BARE = "22222222-2222-4222-8222-222222222222"
ANCHOR_ID = "message:synthetic-anchor-0001"
ANCHOR_CREATED = "2026-01-01T00:00:00.000Z"
CANDIDATE_CREATED = "2026-01-01T00:00:01.000Z"
SHA12 = "0123456789ab"
COMMITS = 3
EXPECTED = vua.ExpectedAuthorization.from_git_parts(
    repo="demo_repo",
    remote="origin",
    branch="feature/x",
    sha12=SHA12,
    commit_count=COMMITS,
)
PHRASE = EXPECTED.phrase
_MISSING = object()


def _payload(
    *,
    message_id: str,
    thread_id: str,
    text: str,
    created_at: str,
    updated_at: str,
    created_by: str = "user",
    creation_source: str = "web",
    sender: object = _MISSING,
    streaming: bool = False,
    role: str = "user",
) -> str:
    payload = {
        "createdBy": created_by,
        "creationSource": creation_source,
        "id": message_id,
        "threadId": thread_id,
        "runId": "run:synthetic",
        "nodeId": "node:synthetic",
        "role": role,
        "text": text,
        "attachments": [],
        "streaming": streaming,
        "createdAt": created_at,
        "updatedAt": updated_at,
    }
    if sender is not _MISSING:
        payload["senderThreadId"] = sender
    return json.dumps(payload, ensure_ascii=False)


def _insert_message(
    connection: sqlite3.Connection,
    *,
    message_id: str,
    thread_id: str = SYNTH_THREAD,
    text: str = PHRASE,
    created_at: str = CANDIDATE_CREATED,
    updated_at: str | None = None,
    created_by: str = "user",
    creation_source: str = "web",
    sender: object = _MISSING,
    streaming: bool = False,
    role: str = "user",
    raw_payload: str | None = None,
) -> None:
    payload = (
        raw_payload
        if raw_payload is not None
        else _payload(
            message_id=message_id,
            thread_id=thread_id,
            text=text,
            created_at=created_at,
            updated_at=updated_at or created_at,
            created_by=created_by,
            creation_source=creation_source,
            sender=sender,
            streaming=streaming,
            role=role,
        )
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages "
        "(message_id, thread_id, run_id, node_id, role, streaming, "
        " created_at, updated_at, payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            message_id,
            thread_id,
            "run:synthetic",
            "node:synthetic",
            role,
            int(streaming),
            created_at,
            updated_at or created_at,
            payload,
        ),
    )


def _insert_thread(
    connection: sqlite3.Connection,
    *,
    thread_id: str = SYNTH_THREAD,
    deleted_at: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads "
        "(thread_id, project_id, title, default_provider, runtime_mode, "
        " interaction_mode, created_at, updated_at, deleted_at, payload_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            thread_id,
            "project-synthetic",
            "Synthetic thread",
            "synthetic-provider",
            "default",
            "default",
            ANCHOR_CREATED,
            ANCHOR_CREATED,
            deleted_at,
            "{}",
        ),
    )


def build_db(
    tmp_path: Path,
    *,
    rows: list[dict] | None = None,
    anchor: dict | None = None,
    thread_deleted: str | None = None,
    insert_threads: bool = True,
    connection_hook=None,
) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "state_synthetic.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(MESSAGES_DDL + THREADS_DDL + INDEXES_DDL)
    if insert_threads:
        _insert_thread(connection, deleted_at=thread_deleted)
    anchor_values = {
        "message_id": ANCHOR_ID,
        "text": "peticion sintetica del agente",
        "created_at": ANCHOR_CREATED,
        "created_by": "agent",
        "creation_source": "provider",
        "role": "assistant",
    }
    if anchor:
        anchor_values.update(anchor)
    _insert_message(connection, **anchor_values)
    for row in rows or []:
        _insert_message(connection, **row)
    if connection_hook is not None:
        connection_hook(connection)
    connection.commit()
    connection.close()
    return path


def run(
    db_path: Path,
    *,
    anchor_id: str = ANCHOR_ID,
    consumed: set[str] | None = None,
    expected: vua.ExpectedAuthorization = EXPECTED,
) -> vua.Decision:
    connection = vua.open_store_ro(db_path)
    try:
        predicate = (lambda mid: mid in consumed) if consumed is not None else None
        return vua.find_authorization(
            connection,
            anchor_message_id=anchor_id,
            expected=expected,
            is_consumed=predicate,
        )
    finally:
        connection.close()


# --------------------------------------------------------------------------
# Esquema real y fallos de infraestructura (fail-closed con causa nombrada)
# --------------------------------------------------------------------------


def test_schema_real_ddl_passes(tmp_path):
    connection = vua.open_store_ro(build_db(tmp_path))
    try:
        assert vua.check_schema(connection) is None
    finally:
        connection.close()


def test_missing_table_is_named_infra(tmp_path):
    path = tmp_path / "empty.sqlite"
    sqlite3.connect(path).close()
    connection = vua.open_store_ro(path)
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            vua.check_schema(connection)
        assert excinfo.value.cause == "schema-missing-table"
    finally:
        connection.close()


def test_missing_column_is_named_infra(tmp_path):
    path = tmp_path / "old_schema.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE orchestration_v2_projection_messages ("
        "message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);" + THREADS_DDL
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            vua.check_schema(ro)
        assert excinfo.value.cause == "schema-missing-column"
    finally:
        ro.close()


def test_missing_store_is_named_infra(tmp_path):
    with pytest.raises(vua.InfraError) as excinfo:
        vua.open_store_ro(tmp_path / "does_not_exist.sqlite")
    assert excinfo.value.cause == "store-missing"


def test_corrupt_store_is_named_infra(tmp_path):
    path = tmp_path / "corrupt.sqlite"
    path.write_bytes(b"this is not a sqlite database")
    with pytest.raises(vua.InfraError) as excinfo:
        vua.open_store_ro(path)
    assert excinfo.value.cause == "store-corrupt"


def test_store_is_opened_read_only(tmp_path):
    connection = vua.open_store_ro(build_db(tmp_path))
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO orchestration_v2_projection_threads (thread_id) "
                "VALUES ('x')"
            )
    finally:
        connection.close()


def test_store_sets_query_only(tmp_path):
    connection = vua.open_store_ro(build_db(tmp_path))
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
    finally:
        connection.close()


def test_open_store_ro_rejects_non_numeric_timeout(tmp_path):
    with pytest.raises(ValueError, match="timeout debe ser un numero > 0"):
        vua.open_store_ro(tmp_path / "unused.sqlite", timeout="abc")


def test_open_store_ro_rejects_non_positive_timeout(tmp_path):
    with pytest.raises(ValueError, match="timeout debe ser un numero > 0"):
        vua.open_store_ro(tmp_path / "unused.sqlite", timeout=0)


def test_gitleaks_gate_uses_context_remote_and_branch_not_origin_literal(tmp_path):
    _root, context = _gitleaks_context(tmp_path)
    context = replace(context, remote="upstream", branch="feature")
    git_calls = []
    gitleaks_calls = []

    def git_runner(args):
        git_calls.append(list(args))
        return 0, "1\n", ""

    def gitleaks_runner(args):
        gitleaks_calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 0, "", ""

    decision = vua.run_gitleaks_gate(
        context, git_runner=git_runner, gitleaks_runner=gitleaks_runner
    )

    assert decision.allowed is True
    assert git_calls == [["rev-list", "--count", "upstream/feature..HEAD"]]
    assert gitleaks_calls[1][-1] == "--log-opts=upstream/feature..HEAD"


def test_gitleaks_ticket_range_ignores_inert_remote_and_branch_fields(tmp_path):
    """La ventana explícita guía el gate aunque el contexto tenga campos absurdos."""
    _root, context = _gitleaks_context(tmp_path)
    context = replace(context, remote="not a remote", branch="[broken branch]")
    range_spec = "HEAD~1..HEAD"
    git_calls = []
    gitleaks_calls = []

    def git_runner(args):
        git_calls.append(list(args))
        return 0, "1\n", ""

    def gitleaks_runner(args):
        gitleaks_calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 0, "", ""

    decision = vua.run_gitleaks_gate(
        context,
        git_runner=git_runner,
        gitleaks_runner=gitleaks_runner,
        range_spec=range_spec,
    )

    assert decision.allowed is True
    assert git_calls == [["rev-list", "--count", range_spec]]
    assert gitleaks_calls[1][-1] == f"--log-opts={range_spec}"


def test_ticket_window_gitleaks_gate_delegates_to_version_check(tmp_path):
    """La ventana de ticket debe pasar por el chequeo de versión del gate común."""
    root, _context = _gitleaks_context(tmp_path)
    range_spec = "HEAD~1..HEAD"
    git_calls = []
    gitleaks_calls = []

    def git_runner(args):
        git_calls.append(list(args))
        return 0, "1\n", ""

    def gitleaks_runner(args):
        gitleaks_calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.0\n", ""
        return 0, "", ""

    decision = vua.ticket_window_gitleaks_gate(
        root,
        range_spec,
        git_runner=git_runner,
        gitleaks_runner=gitleaks_runner,
    )

    assert decision == vua.Decision(False, "gitleaks-version-mismatch")
    assert git_calls == [
        ["rev-list", "--count", range_spec],
        ["rev-list", "--count", range_spec],
    ]
    assert gitleaks_calls == [["version"]]


def test_gitleaks_detect_args_only_change_range_between_push_and_ticket(tmp_path):
    """M06: las opciones efectivas son idénticas salvo --log-opts."""
    _root, context = _gitleaks_context(tmp_path)
    config_path = context.project_root / ".gitleaks.toml"
    push_args = vua._gitleaks_detect_args(context, config_path)
    ticket_args = vua._gitleaks_detect_args(
        context, config_path, range_spec="HEAD~1..HEAD"
    )

    assert [arg for arg in push_args if not arg.startswith("--log-opts=")] == [
        arg for arg in ticket_args if not arg.startswith("--log-opts=")
    ]
    assert push_args[-1] == f"--log-opts={context.remote}/{context.branch}..HEAD"
    assert ticket_args[-1] == "--log-opts=HEAD~1..HEAD"


@pytest.mark.parametrize(
    "timeout",
    [float("nan"), float("inf"), float("-inf"), -0.2, -1],
)
def test_open_store_ro_rejects_non_finite_or_negative_timeout(tmp_path, timeout):
    with pytest.raises(ValueError, match="timeout debe ser un numero > 0"):
        vua.open_store_ro(tmp_path / "unused.sqlite", timeout=timeout)


@pytest.mark.parametrize("timeout", [10**400, 10**1000, -(10**400)])
def test_open_store_ro_rejects_overflowing_timeout(tmp_path, timeout):
    with pytest.raises(ValueError, match="timeout debe ser un numero > 0"):
        vua.open_store_ro(tmp_path / "unused.sqlite", timeout=timeout)


def test_open_store_ro_rejects_bool_timeout(tmp_path):
    with pytest.raises(ValueError, match="True"):
        vua.open_store_ro(tmp_path / "unused.sqlite", timeout=True)


def test_open_store_ro_passes_timeout_to_sqlite_connect(tmp_path, monkeypatch):
    path = build_db(tmp_path)
    real_connect = vua.sqlite3.connect
    calls: list[dict] = []

    def spy_connect(*args, **kwargs):
        calls.append(kwargs)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(vua.sqlite3, "connect", spy_connect)

    connection = vua.open_store_ro(path, timeout=0.37)
    try:
        assert calls[-1]["timeout"] == 0.37
    finally:
        connection.close()

    connection = vua.open_store_ro(path)
    try:
        assert calls[-1]["timeout"] == 5.0
    finally:
        connection.close()


def test_locked_store_is_named_infra(tmp_path):
    path = tmp_path / "locked.sqlite"
    holder = sqlite3.connect(path)
    holder.execute("CREATE TABLE t(x)")
    holder.commit()
    holder.execute("PRAGMA journal_mode=DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            vua.open_store_ro(path, timeout=0.2)
        assert excinfo.value.cause == "store-locked"
    finally:
        holder.rollback()
        holder.close()


@pytest.mark.skipif(
    os.name != "nt",
    reason="sqlite sobre directorio: store-permission es de Windows (POSIX da store-unavailable)",
)
def test_existing_unopenable_path_is_store_permission(tmp_path):
    path = tmp_path / "directory.sqlite"
    path.mkdir()
    with pytest.raises(vua.InfraError) as excinfo:
        vua.open_store_ro(path)
    assert excinfo.value.cause == "store-permission"


def test_locked_after_open_check_schema_is_infra(tmp_path):
    path = build_db(tmp_path)
    ro = vua.open_store_ro(path, timeout=0.2)
    holder = sqlite3.connect(path)
    holder.execute("PRAGMA journal_mode=DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            vua.check_schema(ro)
        assert excinfo.value.cause == "store-read-error"
    finally:
        holder.rollback()
        holder.close()
        ro.close()


def test_locked_during_revalidate_is_infra(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    ro = vua.open_store_ro(path, timeout=0.2)
    holder = sqlite3.connect(path)
    holder.execute("PRAGMA journal_mode=DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            vua.revalidate(
                ro,
                message_id=decision.message_id,
                thread_id=decision.thread_id,
                created_at=decision.created_at,
                text_sha256=decision.text_sha256,
                anchor_message_id=ANCHOR_ID,
                expected=EXPECTED,
            )
        assert excinfo.value.cause == "store-read-error"
    finally:
        holder.rollback()
        holder.close()
        ro.close()


def test_locked_during_pagination_is_infra(tmp_path):
    path = build_db(tmp_path)
    ro = vua.open_store_ro(path, timeout=0.2)
    holder = sqlite3.connect(path)
    holder.execute("PRAGMA journal_mode=DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(vua.InfraError) as excinfo:
            list(
                vua._iter_thread_messages(
                    ro, SYNTH_THREAD, "0000-00-00T00:00:00.000Z", ""
                )
            )
        assert excinfo.value.cause == "store-read-error"
    finally:
        holder.rollback()
        holder.close()
        ro.close()


def test_wal_reader_works_with_concurrent_writer(tmp_path):
    path = build_db(tmp_path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        _insert_thread(writer, thread_id="55555555-5555-4555-8555-555555555555")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        reader = vua.open_store_ro(path)
        try:
            count = reader.execute(
                "SELECT count(*) FROM orchestration_v2_projection_threads"
            ).fetchone()[0]
            assert count == 2
            assert vua.check_schema(reader) is None
        finally:
            reader.close()
    finally:
        writer.rollback()
        writer.close()


# --------------------------------------------------------------------------
# Positivos (el predicado DEBE permitir el caso legitimo)
# --------------------------------------------------------------------------


def test_user_web_authorizes(tmp_path):
    decision = run(build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}]))
    assert decision.allowed is True
    assert decision.reason == "authorized"
    assert decision.message_id == SYNTH_THREAD
    assert decision.text_sha256 == vua.sha256_text(PHRASE)


def test_user_mobile_authorizes(tmp_path):
    decision = run(
        build_db(
            tmp_path,
            rows=[{"message_id": SYNTH_THREAD, "creation_source": "mobile"}],
        )
    )
    assert decision.allowed is True


def test_verb_case_insensitive(tmp_path):
    lowered = PHRASE.replace("PUSH", "push", 1)
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": lowered}])
    )
    assert decision.allowed is True


def test_extra_spaces_and_tabs_collapsed(tmp_path):
    spaced = "  " + PHRASE.replace(" ", "  \t ", 2) + "  "
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": spaced}])
    )
    assert decision.allowed is True


def test_nbsp_collapsed(tmp_path):
    text = PHRASE.replace(" ", "\u00a0", 3)
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is True


def test_single_code_fence_unwrapped(tmp_path):
    text = "```\n" + PHRASE + "\n```"
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is True


@pytest.mark.parametrize("mark", ['"', "'", "`"])
def test_each_quote_wrapper_unwrapped(tmp_path, mark):
    decision = run(
        build_db(
            tmp_path,
            rows=[{"message_id": SYNTH_THREAD, "text": f"{mark}{PHRASE}{mark}"}],
        )
    )
    assert decision.allowed is True


def test_sender_thread_id_null_is_absent(tmp_path):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "sender": None}])
    )
    assert decision.allowed is True


def test_uppercase_uuid_form_accepted(tmp_path):
    upper = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    decision = run(build_db(tmp_path, rows=[{"message_id": upper}]))
    assert decision.allowed is True


def test_two_valid_messages_consumes_earliest(tmp_path):
    rows = [
        {"message_id": SYNTH_THREAD, "created_at": CANDIDATE_CREATED},
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
    ]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is True
    assert decision.message_id == SYNTH_THREAD


def test_consumed_earliest_falls_through_to_next(tmp_path):
    rows = [
        {"message_id": SYNTH_THREAD, "created_at": CANDIDATE_CREATED},
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
    ]
    decision = run(build_db(tmp_path, rows=rows), consumed={SYNTH_THREAD})
    assert decision.allowed is True
    assert decision.message_id == "33333333-3333-4333-8333-333333333333"


def test_legacy_orphan_attempt_lock_skips_to_next_candidate(tmp_path):
    """A legacy INTENTO lock without projectRoot cannot hide a valid reply."""
    second = "33333333-3333-4333-8333-333333333333"
    db = build_db(
        tmp_path / "db",
        rows=[
            {"message_id": SYNTH_THREAD, "created_at": CANDIDATE_CREATED},
            {"message_id": second, "created_at": "2026-01-01T00:00:02.000Z"},
        ],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    legacy = _attempt_record(messageId=SYNTH_THREAD)
    ledger.lock_dir.mkdir(parents=True, exist_ok=True)
    ledger._attempt_lock_path(SYNTH_THREAD).write_text(
        json.dumps({**legacy, "state": "INTENTO"}), encoding="utf-8"
    )

    connection = vua.open_store_ro(db)
    try:
        decision = vua.find_authorization(
            connection,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
            is_consumed=ledger.is_consumed,
        )
    finally:
        connection.close()

    assert decision.allowed is True
    assert decision.message_id == second


# --------------------------------------------------------------------------
# Negativos: procedencia, messageId, sender, hilo y orden
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix",
    [
        "scheduled-task-message:",
        "async-answer:",
        "limit-resume:",
        "import:",
        "message:",
        "mcp:",
    ],
)
def test_each_forbidden_prefix_is_rejected(tmp_path, prefix):
    mid = prefix + "synthetic-0001"
    decision = run(build_db(tmp_path, rows=[{"message_id": mid}]))
    assert decision.allowed is False
    assert decision.reason == "message-id-prefix"


def test_forbidden_prefix_wins_even_on_uuid_shaped_id(tmp_path):
    mid = "mcp:" + SYNTH_THREAD
    decision = run(build_db(tmp_path, rows=[{"message_id": mid}]))
    assert decision.allowed is False
    assert decision.reason == "message-id-prefix"


def test_non_uuid_without_prefix_is_message_id_form(tmp_path):
    decision = run(build_db(tmp_path, rows=[{"message_id": "not-a-uuid"}]))
    assert decision.allowed is False
    assert decision.reason == "message-id-form"


@pytest.mark.parametrize(
    "created_by, source",
    [
        ("agent", "web"),
        ("agent", "mcp"),
        ("agent", "provider"),
        ("user", "server"),
        ("agent", "server"),
        ("", "web"),
    ],
)
def test_source_not_accepted_is_rejected(tmp_path, created_by, source):
    decision = run(
        build_db(
            tmp_path,
            rows=[
                {
                    "message_id": SYNTH_THREAD,
                    "created_by": created_by,
                    "creation_source": source,
                }
            ],
        )
    )
    assert decision.allowed is False
    assert decision.reason == "source-not-accepted"


def test_sender_thread_id_present_is_rejected(tmp_path):
    decision = run(
        build_db(
            tmp_path,
            rows=[{"message_id": SYNTH_THREAD, "sender": SYNTH_THREAD_MCP}],
        )
    )
    assert decision.allowed is False
    assert decision.reason == "sender-thread"


def test_sender_thread_id_empty_string_is_rejected(tmp_path):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "sender": ""}])
    )
    assert decision.allowed is False
    assert decision.reason == "sender-thread"


@pytest.mark.parametrize("sender", [123, {"x": 1}, ["mcp:y"], True])
def test_sender_thread_id_non_string_is_rejected(tmp_path, sender):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "sender": sender}])
    )
    assert decision.allowed is False
    assert decision.reason == "sender-thread"


def test_message_from_another_thread_is_not_read(tmp_path):
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "thread_id": SYNTH_THREAD_MCP,
        }
    ]
    path = build_db(tmp_path, rows=rows)
    connection = sqlite3.connect(path)
    _insert_thread(connection, thread_id=SYNTH_THREAD_MCP)
    connection.commit()
    connection.close()
    decision = run(path)
    assert decision.allowed is False
    assert decision.reason == "no-message-after-anchor"


def test_thread_forms_are_not_normalized_anchor_mcp_message_bare(tmp_path):
    anchor = {"thread_id": SYNTH_THREAD_MCP}

    def add_other_thread(connection):
        _insert_thread(connection, thread_id=SYNTH_THREAD_MCP)

    path = build_db(
        tmp_path,
        rows=[{"message_id": SYNTH_THREAD, "thread_id": SYNTH_THREAD_BARE}],
        anchor=anchor,
        connection_hook=add_other_thread,
    )
    decision = run(path)
    assert decision.allowed is False
    assert decision.reason == "no-message-after-anchor"


def test_two_valid_same_timestamp_picks_lower_message_id(tmp_path):
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "created_at": CANDIDATE_CREATED,
        },
        {
            "message_id": "11111111-1111-4111-8111-111111111111",
            "created_at": CANDIDATE_CREATED,
        },
    ]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is True
    assert decision.message_id == "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize(
    "bad",
    [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00.1Z",
        "2026-01-01T00:00:00.000000Z",
        "2026-01-01 00:00:00.000Z",
        " 2026-01-01T00:00:00.000Z",
        "2026-01-01T00:00:00.000+01:00",
    ],
)
def test_anchor_bad_timestamp_form_is_rejected(tmp_path, bad):
    decision = run(build_db(tmp_path, anchor={"created_at": bad}))
    assert decision.allowed is False
    assert decision.reason == "timestamp-form"


@pytest.mark.parametrize(
    "bad",
    [
        "2026-01-01T00:00:30Z",
        "2026-01-01T00:00:30.1Z",
        "2026-01-01T00:00:30.000000Z",
        "2026-01-02 00:00:00.000Z",
        "2026-01-01T00:00:30.000+01:00",
    ],
)
def test_candidate_bad_timestamp_form_is_rejected(tmp_path, bad):
    rows = [{"message_id": SYNTH_THREAD, "created_at": bad}]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is False
    assert decision.reason == "timestamp-form"


@pytest.mark.parametrize(
    "text",
    [
        "PUSH <repo> origin/feature/x 0123456789ab 3",
        "PUSH demo_repo origin/<branch> 0123456789ab 3",
        "PUSH demo_repo origin/feature/x <sha12> 3",
        "PUSH demo_repo origin/feature/x 0123456789ab <N>",
        "PUSH demo_repo origin/feature/x ... 3",
    ],
)
def test_placeholder_template_is_rejected(tmp_path, text):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


def test_message_before_anchor_is_rejected(tmp_path):
    decision = run(
        build_db(
            tmp_path,
            rows=[
                {"message_id": SYNTH_THREAD, "created_at": "2025-12-31T23:59:59.000Z"}
            ],
        )
    )
    assert decision.allowed is False
    assert decision.reason == "no-message-after-anchor"


def test_scan_limit_never_authorizes_after_truncation(tmp_path, monkeypatch):
    monkeypatch.setattr(vua, "PAGE_SIZE", 1)
    monkeypatch.setattr(vua, "MAX_PAGES", 1)
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "created_at": CANDIDATE_CREATED,
        },
        {
            "message_id": "44444444-4444-4444-8444-444444444444",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
    ]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is False
    assert decision.reason == "scan-limit"


def _scan_rows(count: int) -> list[dict]:
    ids = [
        "33333333-3333-4333-8333-333333333333",
        "44444444-4444-4444-8444-444444444444",
        "55555555-5555-4555-8555-555555555555",
        "66666666-6666-4666-8666-666666666666",
        "77777777-7777-4777-8777-777777777777",
    ]
    rows = [
        {
            "message_id": ids[index],
            "text": "no",
            "created_at": f"2026-01-01T00:00:{index + 1:02d}.000Z",
        }
        for index in range(count)
    ]
    rows[-1]["text"] = PHRASE
    return rows


def test_scan_limit_exactly_max_does_not_truncate(tmp_path, monkeypatch):
    monkeypatch.setattr(vua, "PAGE_SIZE", 2)
    monkeypatch.setattr(vua, "MAX_PAGES", 2)
    decision = run(build_db(tmp_path, rows=_scan_rows(4)))
    assert decision.allowed is True


def test_scan_limit_above_max_rejects(tmp_path, monkeypatch):
    monkeypatch.setattr(vua, "PAGE_SIZE", 2)
    monkeypatch.setattr(vua, "MAX_PAGES", 2)
    decision = run(build_db(tmp_path, rows=_scan_rows(5)))
    assert decision.allowed is False
    assert decision.reason == "scan-limit"


def test_scan_limit_new_anchor_authorizes(tmp_path, monkeypatch):
    monkeypatch.setattr(vua, "PAGE_SIZE", 1)
    monkeypatch.setattr(vua, "MAX_PAGES", 1)
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "text": "no",
            "created_at": "2026-01-01T00:00:01.000Z",
        },
        {
            "message_id": "44444444-4444-4444-8444-444444444444",
            "text": "no",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
        {
            "message_id": "55555555-5555-4555-8555-555555555555",
            "text": PHRASE,
            "created_at": "2026-01-01T00:00:03.000Z",
        },
    ]
    path = build_db(tmp_path, rows=rows)
    old = run(path)
    assert old.allowed is False
    assert old.reason == "scan-limit"
    new = run(path, anchor_id="44444444-4444-4444-8444-444444444444")
    assert new.allowed is True


def test_scan_limit_self_service_asks_new_anchor():
    text = vua.format_decision(vua.Decision(False, "scan-limit"), EXPECTED)
    assert "NUEVA peticion" in text
    assert "--anchor-message-id" in text
    assert "NO lo resuelve" in text


def test_scan_starts_after_anchor_in_long_thread(tmp_path):
    path = build_db(tmp_path)
    connection = sqlite3.connect(path)
    old_created = "2025-12-01T00:00:00.000Z"
    batch = []
    for index in range(10050):
        mid = f"00000000-0000-4000-8000-{index:012d}"
        payload = _payload(
            message_id=mid,
            thread_id=SYNTH_THREAD,
            text="mensaje antiguo",
            created_at=old_created,
            updated_at=old_created,
            created_by="agent",
            creation_source="mcp",
        )
        batch.append(
            (
                mid,
                SYNTH_THREAD,
                "run:synthetic",
                "node:synthetic",
                "user",
                0,
                old_created,
                old_created,
                payload,
            )
        )
    connection.executemany(
        "INSERT INTO orchestration_v2_projection_messages "
        "(message_id, thread_id, run_id, node_id, role, streaming, "
        " created_at, updated_at, payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
        batch,
    )
    _insert_message(connection, message_id=SYNTH_THREAD, created_at=CANDIDATE_CREATED)
    connection.commit()
    connection.close()
    decision = run(path)
    assert decision.allowed is True


def test_same_timestamp_higher_message_id_is_after(tmp_path):
    anchor = {
        "message_id": "00000000-0000-4000-8000-000000000000",
        "created_at": ANCHOR_CREATED,
        "created_by": "agent",
        "creation_source": "provider",
    }
    rows = [{"message_id": SYNTH_THREAD, "created_at": ANCHOR_CREATED}]
    decision = run(
        build_db(tmp_path, rows=rows, anchor=anchor), anchor_id=anchor["message_id"]
    )
    assert decision.allowed is True


def test_same_timestamp_lower_message_id_is_before(tmp_path):
    anchor = {
        "message_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
        "created_at": ANCHOR_CREATED,
        "created_by": "agent",
        "creation_source": "provider",
    }
    rows = [{"message_id": SYNTH_THREAD, "created_at": ANCHOR_CREATED}]
    decision = run(
        build_db(tmp_path, rows=rows, anchor=anchor), anchor_id=anchor["message_id"]
    )
    assert decision.allowed is False
    assert decision.reason == "no-message-after-anchor"


def test_evaluate_record_rejects_before_anchor():
    anchor = vua.MessageRecord(
        message_id="message:anchor",
        thread_id=SYNTH_THREAD,
        created_at=ANCHOR_CREATED,
        updated_at=ANCHOR_CREATED,
        streaming=False,
        created_by="agent",
        creation_source="provider",
        sender_thread_id=None,
        sender_thread_present=False,
        text="x",
        normalized_text="x",
        created_dt=vua._parse_iso(ANCHOR_CREATED),
    )
    before = replace(
        anchor,
        message_id="11111111-1111-4111-8111-111111111111",
        created_at="2025-12-31T23:59:59.000Z",
        updated_at="2025-12-31T23:59:59.000Z",
        created_by="user",
        creation_source="web",
        text=PHRASE,
        normalized_text=PHRASE,
        created_dt=vua._parse_iso("2025-12-31T23:59:59.000Z"),
    )
    decision, failure = vua._evaluate_record(
        before, anchor=anchor, expected=EXPECTED, is_consumed=None
    )
    assert decision is None
    assert failure is None


def test_anchor_missing_is_rejected(tmp_path):
    decision = run(build_db(tmp_path), anchor_id="message:no-such-anchor")
    assert decision.allowed is False
    assert decision.reason == "anchor-missing"


def test_anchor_thread_missing_is_rejected(tmp_path):
    anchor = {"thread_id": "99999999-9999-4999-8999-999999999999"}
    decision = run(build_db(tmp_path, anchor=anchor, insert_threads=False))
    assert decision.allowed is False
    assert decision.reason == "anchor-thread-missing"


def test_deleted_thread_is_rejected(tmp_path):
    decision = run(
        build_db(
            tmp_path,
            rows=[{"message_id": SYNTH_THREAD}],
            thread_deleted="2026-01-02T00:00:00.000Z",
        )
    )
    assert decision.allowed is False
    assert decision.reason == "thread-deleted"


def test_streaming_message_is_not_final(tmp_path):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "streaming": True}])
    )
    assert decision.allowed is False
    assert decision.reason == "not-final"


def test_unreadable_payload_is_reported(tmp_path):
    decision = run(
        build_db(
            tmp_path,
            rows=[{"message_id": SYNTH_THREAD, "raw_payload": "{not json"}],
        )
    )
    assert decision.allowed is False
    assert decision.reason == "payload-unreadable"


def test_best_failure_source_then_text_prefers_text(tmp_path):
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "created_by": "agent",
            "creation_source": "mcp",
            "created_at": CANDIDATE_CREATED,
        },
        {
            "message_id": "44444444-4444-4444-8444-444444444444",
            "text": "no",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
    ]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


def test_best_failure_text_then_source_prefers_text(tmp_path):
    rows = [
        {
            "message_id": "33333333-3333-4333-8333-333333333333",
            "text": "no",
            "created_at": CANDIDATE_CREATED,
        },
        {
            "message_id": "44444444-4444-4444-8444-444444444444",
            "created_by": "agent",
            "creation_source": "mcp",
            "created_at": "2026-01-01T00:00:02.000Z",
        },
    ]
    decision = run(build_db(tmp_path, rows=rows))
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


# --------------------------------------------------------------------------
# Negativos: texto ENTERO (subcadena, plantilla, multilinea, confusables)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "¿escribo " + PHRASE + "?",
        PHRASE + " por favor",
        "PUSH demo_repo origin/feature/x 0123456789ab ",  # 4 tokens
        PHRASE.replace("PUSH", "PUSH PUSH"),
        "```\n```\n" + PHRASE + "\n```",  # doble envoltura
        PHRASE.replace(" ", "-"),
    ],
)
def test_text_not_exactly_the_phrase_is_rejected(tmp_path, text):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


@pytest.mark.parametrize(
    "text",
    [
        PHRASE.replace(" ", "\n", 1),
        PHRASE.replace(" ", "\r\n", 1),
    ],
)
def test_multiline_text_is_rejected(tmp_path, text):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


@pytest.mark.parametrize(
    "text",
    [
        "PUSH demo_repo origin/feature/x 0123456789AB 3",  # SHA mayusculas
        "PUSH demo_repo origin/feature/x 0123456 3",  # SHA abreviado
        "PUSH demo_repo origin/feature/x 0123456789ab 03",  # N con cero
        "PUSH demo_repo origin/feature/x 0123456789ab 0",  # N cero
        "ＰＵＳＨ demo_repo origin/feature/x 0123456789ab 3",  # noqa: RUF001 full-width
        "PU\u017fH demo_repo origin/feature/x 0123456789ab 3",  # long s
        "pu\u017fH demo_repo origin/feature/x 0123456789ab 3",  # long s minuscula
        "PUSH\u2003demo_repo origin/feature/x 0123456789ab 3",  # em space
        "PUSH DEMO_REPO origin/feature/x 0123456789ab 3",  # repo con caja
    ],
)
def test_ambiguous_or_confusable_tokens_are_rejected(tmp_path, text):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"


def test_matches_phrase_rejects_unicode_confusables_in_tokens():
    expected = vua.ExpectedAuthorization.from_git_parts(
        repo="demo_Krepo",
        remote="origin",
        branch="feature/ix",
        sha12="0123456789ab",
        commit_count=3,
    )
    typed_repo = "PUSH demo_\u212arepo origin/feature/ix 0123456789ab 3"
    typed_branch = "PUSH demo_Krepo origin/feature/\u0131x 0123456789ab 3"
    assert vua.matches_phrase(vua.normalize_text(typed_repo), expected.phrase) is False
    assert (
        vua.matches_phrase(vua.normalize_text(typed_branch), expected.phrase) is False
    )


def test_ascii_upper_does_not_fold_long_s():
    assert vua._ascii_upper("pu\u017fh") == "PU\u017fH"
    assert vua._ascii_upper("pu\u017fh") != "PUSH"


@pytest.mark.parametrize("wrong_sha", ["fedcba987654", "01234567ffff"])
def test_different_valid_sha_is_text_mismatch_with_correct_phrase(tmp_path, wrong_sha):
    text = f"PUSH demo_repo origin/feature/x {wrong_sha} 3"
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD, "text": text}])
    )
    assert decision.allowed is False
    assert decision.reason == "text-mismatch"
    message = vua.format_decision(decision, EXPECTED)
    assert EXPECTED.phrase in message
    assert wrong_sha not in message


# --------------------------------------------------------------------------
# Consumo y no-vacuidad (las DOS direcciones de la decision)
# --------------------------------------------------------------------------


def test_every_valid_message_consumed_is_rejected(tmp_path):
    decision = run(
        build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}]), consumed={SYNTH_THREAD}
    )
    assert decision.allowed is False
    assert decision.reason == "consumed"


@pytest.mark.parametrize(
    "mutation",
    [
        {"creation_source": "server"},
        {"created_by": "agent"},
        {"sender": "mcp:synthetic"},
        {"text": PHRASE + "!"},
        {"created_at": "2025-12-31T23:59:59.000Z"},
    ],
)
def test_one_field_flip_turns_allow_into_reject(tmp_path, mutation):
    base = {"message_id": SYNTH_THREAD}
    allowed = run(build_db(tmp_path / "a", rows=[dict(base)]))
    assert allowed.allowed is True
    flipped = run(build_db(tmp_path / "b", rows=[{**base, **mutation}]))
    assert flipped.allowed is False


def test_allow_and_reject_are_not_constant(tmp_path):
    allowed = run(build_db(tmp_path / "ok", rows=[{"message_id": SYNTH_THREAD}]))
    rejected = run(build_db(tmp_path / "no", rows=[]))
    assert allowed.allowed is True
    assert rejected.allowed is False


# --------------------------------------------------------------------------
# Unidades de normalizacion, frase y self-service
# --------------------------------------------------------------------------


def test_expected_phrase_exact_format():
    assert PHRASE == "PUSH demo_repo origin/feature/x 0123456789ab 3"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sha12": "0123456789AB", "commit_count": 3},
        {"sha12": "0123456", "commit_count": 3},
        {"sha12": "0123456789ab", "commit_count": 0},
        {"sha12": "0123456789ab", "commit_count": 3, "repo": "demo repo"},
        {"sha12": "0123456789ab", "commit_count": 3, "branch": "feat`x"},
    ],
)
def test_expected_rejects_bad_parts(kwargs):
    base = {
        "repo": "demo_repo",
        "remote": "origin",
        "branch": "feature/x",
        "sha12": SHA12,
        "commit_count": COMMITS,
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        vua.ExpectedAuthorization.from_git_parts(**base)


@pytest.mark.parametrize(
    "bad_sha",
    [
        "0123456789a",
        "0123456789abc",
        "0123456789ab0",
        "0123456789AB",
        "0123456789ag",
        "",
    ],
)
def test_expected_rejects_sha_not_12_lower_hex(bad_sha):
    with pytest.raises(ValueError):
        vua.ExpectedAuthorization.from_git_parts(
            repo="demo_repo",
            remote="origin",
            branch="feature/x",
            sha12=bad_sha,
            commit_count=3,
        )


def test_normalize_non_string_returns_none():
    assert vua.normalize_text(None) is None
    assert vua.normalize_text(42) is None


def test_normalize_keeps_newlines():
    assert "\n" in vua.normalize_text("PUSH a\nb")


def test_matches_phrase_is_whole_text():
    assert vua.matches_phrase(PHRASE, PHRASE) is True
    assert vua.matches_phrase("x " + PHRASE, PHRASE) is False
    assert vua.matches_phrase(None, PHRASE) is False


def test_self_service_message_has_reason_and_phrase():
    decision = vua.Decision(False, "text-mismatch")
    text = vua.format_decision(decision, EXPECTED)
    assert "NO AUTORIZADO" in text
    assert PHRASE in text
    assert "Como repetir" in text


def test_self_service_push_failed_does_not_claim_consumed_without_ledger_state():
    decision = vua.Decision(False, "push-failed")
    text = vua.format_decision(decision, EXPECTED)
    assert "CONSUMIDA" not in text
    assert "REINTENTABLE" not in text
    assert PHRASE in text


@pytest.mark.parametrize(
    "reason",
    [
        "revalidation-edited",
        "revalidation-missing",
        "revalidation-unreadable",
        "revalidation-provenance",
        "revalidation-text",
    ],
)
def test_revalidation_reason_text_is_self_service(reason):
    text = vua.format_decision(vua.Decision(False, reason), EXPECTED)
    assert "motivo no autorizado" not in text
    assert "CONSUMIDA" in text


def test_authorized_message_is_short():
    decision = vua.Decision(True, "authorized", message_id=SYNTH_THREAD)
    assert "AUTORIZADO" in vua.format_decision(decision, EXPECTED)


# --------------------------------------------------------------------------
# Revalidacion justo antes del push
# --------------------------------------------------------------------------


def test_revalidate_accepts_unchanged_message(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            connection,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        connection.close()
    assert again.allowed is True


def test_revalidate_detects_edition(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET payload_json = ? "
        "WHERE message_id = ?",
        (
            _payload(
                message_id=SYNTH_THREAD,
                thread_id=SYNTH_THREAD,
                text=PHRASE + " (editado)",
                created_at=CANDIDATE_CREATED,
                updated_at="2026-01-01T00:00:09.000Z",
            ),
            SYNTH_THREAD,
        ),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-edited"


def test_revalidate_detects_deletion(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id = ?",
        (SYNTH_THREAD,),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-missing"


def test_revalidate_detects_thread_change(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET thread_id = ? "
        "WHERE message_id = ?",
        (SYNTH_THREAD_MCP, SYNTH_THREAD),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-thread"


def test_revalidate_detects_deleted_thread(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_threads SET deleted_at = ? "
        "WHERE thread_id = ?",
        ("2026-01-02T00:00:00.000Z", SYNTH_THREAD),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-thread-state"


def test_revalidate_detects_anchor_moved_after_candidate(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET created_at = ? "
        "WHERE message_id = ?",
        ("2026-01-01T00:00:05.000Z", ANCHOR_ID),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-after-anchor"


def test_revalidate_detects_anchor_deleted(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "DELETE FROM orchestration_v2_projection_messages WHERE message_id = ?",
        (ANCHOR_ID,),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-anchor-missing"


def test_revalidate_detects_created_at_change(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET created_at = ? "
        "WHERE message_id = ?",
        ("2026-01-01T00:00:09.000Z", SYNTH_THREAD),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-edited"


def test_revalidate_candidate_offset_is_revalidation_timestamp_form(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET created_at = ? "
        "WHERE message_id = ?",
        ("2026-01-01T00:00:09.000+01:00", SYNTH_THREAD),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-timestamp-form"


def test_revalidate_detects_anchor_thread_change(tmp_path):
    path = build_db(tmp_path, rows=[{"message_id": SYNTH_THREAD}])
    decision = run(path)
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET thread_id = ? "
        "WHERE message_id = ?",
        (SYNTH_THREAD_MCP, ANCHOR_ID),
    )
    connection.commit()
    connection.close()
    ro = vua.open_store_ro(path)
    try:
        again = vua.revalidate(
            ro,
            message_id=decision.message_id,
            thread_id=decision.thread_id,
            created_at=decision.created_at,
            text_sha256=decision.text_sha256,
            anchor_message_id=ANCHOR_ID,
            expected=EXPECTED,
        )
    finally:
        ro.close()
    assert again.allowed is False
    assert again.reason == "revalidation-thread"


def test_revalidate_blocks_message_edited_between_find_and_push(tmp_path, monkeypatch):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    real_find = vua.find_authorization

    def find_then_edit(connection, **kwargs):
        decision = real_find(connection, **kwargs)
        writer = sqlite3.connect(db, timeout=10)
        writer.execute(
            "UPDATE orchestration_v2_projection_messages SET payload_json = ? "
            "WHERE message_id = ?",
            (
                _payload(
                    message_id=SYNTH_THREAD,
                    thread_id=SYNTH_THREAD,
                    text=context.expected.phrase + " (editado)",
                    created_at=CANDIDATE_CREATED,
                    updated_at="2026-01-01T00:00:09.000Z",
                ),
                SYNTH_THREAD,
            ),
        )
        writer.commit()
        writer.close()
        return decision

    monkeypatch.setattr(vua, "find_authorization", find_then_edit)
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == "revalidation-edited"
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == base
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    text = vua.format_decision(result.decision, context.expected)
    assert "CONSUMIDA" in text
    assert "mensaje NUEVO" in text


def test_revalidate_blocks_message_deleted_between_find_and_push(tmp_path, monkeypatch):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    real_find = vua.find_authorization

    def find_then_delete(connection, **kwargs):
        decision = real_find(connection, **kwargs)
        writer = sqlite3.connect(db, timeout=10)
        writer.execute(
            "DELETE FROM orchestration_v2_projection_messages WHERE message_id = ?",
            (SYNTH_THREAD,),
        )
        writer.commit()
        writer.close()
        return decision

    monkeypatch.setattr(vua, "find_authorization", find_then_delete)
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == "revalidation-missing"
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == base
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1


# --------------------------------------------------------------------------
# CAJA 2: ledger O_EXCL, contexto desde git y push a remoto bare TEMPORAL
# --------------------------------------------------------------------------


def _ledger_record(**overrides):
    record = {
        "messageId": "33333333-3333-4333-8333-333333333333",
        "createdAt": CANDIDATE_CREATED,
        "textSha256": vua.sha256_text(PHRASE),
        "fullSha": "a" * 40,
        "anchorMessageId": ANCHOR_ID,
    }
    record.update(overrides)
    return record


def test_ledger_default_path_is_the_contract_path(tmp_path):
    ledger = vua.PushAuthorityLedger.default(tmp_path)
    assert ledger.path == (
        tmp_path.resolve()
        / ".agent"
        / "runtime"
        / "session"
        / "push_authority_ledger.jsonl"
    )


def test_wot582a_p18_attempts_for_filters_in_order_and_fails_closed(tmp_path):
    """La lectura publica filtra por ref/SHA, conserva orden y falla cerrado.

    Before: el ledger temporal contiene filas validas, una fila no coincidente
        y, despues, una linea JSON invalida.
    During: consulta el metodo nuevo para un SHA con caja distinta y para un
        fichero ausente.
    After: devuelve solo las filas coincidentes en orden, devuelve ``[]`` para
        ausencia y eleva ``InfraError`` para contenido ilegible.
    """

    path = tmp_path / "ledger.jsonl"
    rows = [
        {"repo": "motor", "ref": "refs/heads/Main", "fullSha": "A" * 40, "n": 1},
        {"repo": "destino", "ref": "refs/heads/main", "fullSha": "B" * 40, "n": 2},
        {"repo": "motor", "ref": "refs/heads/main", "fullSha": "a" * 40, "n": 3},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    ledger = vua.PushAuthorityLedger(path)

    assert [row["n"] for row in ledger.attempts_for("refs/heads/main", "a" * 40)] == [3]
    missing = tmp_path / "missing" / "ledger.jsonl"
    assert (
        vua.PushAuthorityLedger(missing).attempts_for("refs/heads/main", "a" * 40) == []
    )
    assert not missing.parent.exists()

    path.write_text("{}\nnot-json\n", encoding="utf-8")
    with pytest.raises(vua.InfraError, match="ledger-unreadable"):
        ledger.attempts_for("refs/heads/main", "a" * 40)


def test_ledger_consumes_only_once(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    assert ledger.consume(_ledger_record()) is True
    assert ledger.consume(_ledger_record()) is False
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1


def test_ledger_line_is_authoritative_without_lock(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    assert ledger.consume(_ledger_record()) is True
    shutil.rmtree(ledger.lock_dir)
    assert ledger.is_consumed("33333333-3333-4333-8333-333333333333") is True


def test_orphan_lock_counts_as_consumed(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    ledger.lock_dir.mkdir(parents=True)
    ledger._lock_path("33333333-3333-4333-8333-333333333333").write_text(
        "orphan", encoding="utf-8"
    )
    assert ledger.is_consumed("33333333-3333-4333-8333-333333333333") is True
    assert ledger.consume(_ledger_record()) is False
    assert "lock" in vua.describe_reason("consumed").lower()


@pytest.mark.parametrize(
    ("observed", "expected_consumed", "expected_state", "lock_kept"),
    [
        ("b" * 40, False, "INTENTO", False),
        ("a" * 40, True, "CONSUMIDO", True),
        ("c" * 40, True, "P_CONFLICTO", True),
    ],
)
def test_orphan_attempt_lock_reconciles_against_current_remote(
    tmp_path, observed, expected_consumed, expected_state, lock_kept
):
    """Before: an INTENTO ledger row still has its orphaned attempt lock.
    During: read the current remote observation and reconcile the reservation.
    After: original remote is retryable, full SHA is consumed, third SHA conflicts.
    """
    record = _attempt_record(projectRoot=str(tmp_path), remote="origin")
    ledger = vua.PushAuthorityLedger(
        tmp_path / "ledger.jsonl", remote_observer=lambda _record: observed
    )
    assert ledger.consume(record) is True

    assert ledger.is_consumed(record["messageId"]) is expected_consumed
    rows = [
        json.loads(line)
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows[-1]["state"] == expected_state
    assert ledger._attempt_lock_path(record["messageId"]).exists() is lock_kept


def test_orphan_attempt_lock_without_ledger_line_is_reconciled(tmp_path):
    """An attempt lock with no ledger row must not become a permanent consume."""
    record = _attempt_record(projectRoot=str(tmp_path), remote="origin")
    ledger = vua.PushAuthorityLedger(
        tmp_path / "ledger.jsonl", remote_observer=lambda _record: record["remoteSha"]
    )
    ledger.lock_dir.mkdir(parents=True)
    lock_path = ledger._attempt_lock_path(record["messageId"])
    lock_path.write_text(
        json.dumps(
            {**record, "state": "INTENTO", "attemptKey": ledger._attempt_key(record)}
        ),
        encoding="utf-8",
    )

    assert ledger.is_consumed(record["messageId"]) is False
    assert not lock_path.exists()
    assert (
        json.loads(ledger.path.read_text(encoding="utf-8").splitlines()[0])["state"]
        == "INTENTO"
    )


def test_ledger_rejects_incomplete_record(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    with pytest.raises(ValueError):
        ledger.consume({"messageId": "x"})


def test_ledger_consume_loses_lock_race_returns_false(tmp_path, monkeypatch):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    ledger.lock_dir.mkdir(parents=True)
    ledger._lock_path("33333333-3333-4333-8333-333333333333").write_text(
        "winner", encoding="utf-8"
    )
    monkeypatch.setattr(ledger, "is_consumed", lambda message_id: False)
    assert ledger.consume(_ledger_record()) is False


def test_ledger_two_processes_race_is_exclusive(tmp_path):
    ledger_path = tmp_path / "ledger.jsonl"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.flight.verify_user_authorization import PushAuthorityLedger\n"
        "record = {\n"
        "    'messageId': '33333333-3333-4333-8333-333333333333',\n"
        "    'createdAt': '2026-01-01T00:00:01.000Z',\n"
        "    'textSha256': '0' * 64,\n"
        "    'fullSha': 'a' * 40,\n"
        "    'anchorMessageId': 'message:synthetic-anchor-0001',\n"
        "}\n"
        "ledger = PushAuthorityLedger(Path(sys.argv[1]))\n"
        "print('CONSUMED' if ledger.consume(record) else 'ALREADY')\n"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(ledger_path)],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for _ in range(2)
    ]
    outputs = [process.communicate(timeout=120)[0].strip() for process in processes]
    assert sorted(outputs) == ["ALREADY", "CONSUMED"]
    lines = [
        line
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} rc={completed.returncode}: {completed.stderr}"
        )
    return completed


def make_git_repo(tmp_path: Path, name: str = "work") -> tuple[Path, Path]:
    root = tmp_path / name
    root.mkdir()
    bare = tmp_path / f"{name}_remote.git"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(root, "init")
    _git(root, "config", "user.name", "synthetic")
    _git(root, "config", "user.email", "synthetic@example.invalid")
    (root / ".gitleaks.toml").write_text(
        'title = "test"\n\n[[rules]]\nid = "synthetic"\n'
        'description = "synthetic"\nregex = "SYNTHETIC-[A-Z0-9]+"\n'
        'keywords = ["synthetic"]\n',
        encoding="utf-8",
    )
    (root / "file.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "one")
    _git(root, "branch", "-M", "main")
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "push", "origin", "HEAD:refs/heads/main")
    _git(root, "fetch", "origin")
    return root, bare


def advance(root: Path, text: str = "two") -> str:
    (root / "file.txt").write_text(text + "\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", text)
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def test_collect_context_builds_phrase_from_git(tmp_path):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    assert context.full_sha == head
    assert context.sha12 == head[:12]
    assert context.commit_count == 1
    assert context.expected.phrase == f"PUSH {bare.stem} origin/main {head[:12]} 1"


def test_collect_context_refuses_tested_sha_mismatch(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    context, reason = vua.collect_push_context(root, tested_commit_sha="0" * 40)
    assert context is None
    assert reason == "tested-sha-mismatch"


def test_collect_context_refuses_nothing_to_push(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    context, reason = vua.collect_push_context(root, tested_commit_sha=None)
    assert context is None
    assert reason == "nothing-to-push"


def test_collect_context_refuses_when_remote_not_ancestor(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    advance(root, "two")
    _git(root, "push", "origin", "HEAD:refs/heads/main")
    _git(root, "fetch", "origin")
    _git(root, "reset", "--hard", "HEAD~1")
    (root / "file.txt").write_text("three\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "three")
    context, reason = vua.collect_push_context(root, tested_commit_sha=None)
    assert context is None
    assert reason == "not-ancestor"


def test_collect_refuses_pushurl_mismatch(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    advance(root)
    other = tmp_path / "other.git"
    _git(tmp_path, "init", "--bare", str(other))
    _git(root, "config", "remote.origin.pushurl", str(other))
    context, reason = vua.collect_push_context(root, tested_commit_sha=None)
    assert context is None
    assert reason == "pushurl-mismatch"


def test_collect_refuses_multiple_pushurls(tmp_path):
    root, bare = make_git_repo(tmp_path)
    advance(root)
    _git(root, "config", "remote.origin.pushurl", str(bare))
    _git(root, "config", "--add", "remote.origin.pushurl", str(tmp_path / "other.git"))
    context, reason = vua.collect_push_context(root, tested_commit_sha=None)
    assert context is None
    assert reason == "pushurl-count"


def test_ambiguous_sha12_is_refused_with_fake_runner(tmp_path):
    def fake(args):
        if list(args[:2]) == ["rev-parse", "--verify"]:
            return 128, "", "ambiguous argument"
        raise AssertionError(f"inesperado: {args}")

    assert vua._resolve_unique_commit(fake, "0123456789ab", "a" * 40) == (
        "ambiguous-sha12"
    )


def test_resolve_unique_commit_requires_exact_full_sha(tmp_path):
    def fake(args):
        return 0, "b" * 40 + "\n", ""

    assert vua._resolve_unique_commit(fake, "0123456789ab", "a" * 40) == (
        "ambiguous-sha12"
    )


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/example/demo_repo.git", "demo_repo"),
        ("git@github.com:example/demo_repo.git", "demo_repo"),
        ("/tmp/bare/remote.git", "remote"),
        ("C:/tmp/bare/remote.git", "remote"),
        ("C:\\tmp\\bare\\remote.git", "remote"),
        ("file:///C:/tmp/bare/remote.git", "remote"),
    ],
)
def test_repo_from_url(url, expected):
    assert vua._repo_from_url(url) == expected


def test_prompt_link_keeps_mcp_prefix_and_encodes_phrase():
    link = vua.build_prompt_link(
        environment_id="env-synthetic",
        thread_id="mcp:22222222-2222-4222-8222-222222222222",
        phrase=PHRASE,
    )
    assert link.startswith(
        "t3code://threads/env-synthetic/mcp:22222222-2222-4222-8222-222222222222?prompt="
    )
    assert " " not in link
    assert "%20" in link


def test_wrapper_executes_push_to_temporary_bare_remote(tmp_path):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_ALLOWED
    assert result.pushed is True
    remote_sha = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    assert remote_sha == head
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    second = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert second.exit_code == vua.EXIT_REJECTED
    assert second.decision.reason == "consumed"


def test_push_does_not_follow_tags(tmp_path):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    _git(root, "tag", "-a", "synthetic-tag", "-m", "tag", head)
    _git(root, "config", "push.followTags", "true")
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_ALLOWED
    assert _git(tmp_path, "ls-remote", "--tags", str(bare)).stdout.strip() == ""


def test_wrapper_dry_run_does_not_push_or_consume(tmp_path):
    root, bare = make_git_repo(tmp_path)
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        dry_run=True,
    )
    assert result.exit_code == vua.EXIT_ALLOWED
    assert result.pushed is False
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == base
    assert not ledger.path.exists()


def test_push_argv_dry_run_adds_only_the_flag(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    dry_run_argv = vua._push_argv(context, dry_run=True)
    normal_argv = vua._push_argv(context, dry_run=False)
    without_flag = dry_run_argv.copy()
    without_flag.remove("--dry-run")

    assert without_flag == normal_argv
    assert dry_run_argv.count("--dry-run") == 1
    assert context.remote in dry_run_argv
    assert f"{context.full_sha}:refs/heads/{context.branch}" in dry_run_argv
    assert (
        f"--force-with-lease=refs/heads/{context.branch}:{context.remote_sha}"
        in dry_run_argv
    )


def test_push_argv_uses_non_default_remote_and_branch(tmp_path):
    root, bare = make_git_repo(tmp_path)
    _git(root, "remote", "add", "upstream", str(bare))
    _git(root, "checkout", "-b", "release")
    _git(root, "push", "upstream", "HEAD:refs/heads/release")
    _git(root, "fetch", "upstream")
    head = advance(root, "release")
    context, reason = vua.collect_push_context(
        root,
        tested_commit_sha=head,
        remote="upstream",
        branch="release",
    )
    assert reason is None
    assert context is not None

    dry_run_argv = vua._push_argv(context, dry_run=True)
    normal_argv = vua._push_argv(context, dry_run=False)
    expected_refspec = f"{context.full_sha}:refs/heads/release"
    expected_lease = f"--force-with-lease=refs/heads/release:{context.remote_sha}"

    for argv in (dry_run_argv, normal_argv):
        assert "origin" not in argv
        assert "upstream" in argv
        assert "refs/heads/main" not in argv
        assert expected_refspec in argv
        assert expected_lease in argv


def test_cli_print_phrase_blocks_when_pre_push_hook_rejects(tmp_path, capsys):
    root, _bare = make_git_repo(tmp_path)
    advance(root)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text(
        "#!/bin/sh\nprintf '%s\\n' 'HOOK-MARCADOR-ROJO' >&2\nexit 1\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)  # noqa: S103 - Git hook must be executable
    db = build_db(tmp_path / "db")
    ledger_path = tmp_path / "ledger.jsonl"

    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--sin-cierre",
            "push manual",
            "--ledger",
            str(ledger_path),
        ]
    )
    captured = capsys.readouterr()

    assert rc == vua.EXIT_REJECTED
    assert "Frase canonica" not in captured.out
    assert "push-dry-run-failed" in captured.out
    assert "git -c push.followTags=false push --dry-run" in captured.out
    assert "HOOK-MARCADOR-ROJO" in captured.out
    assert not ledger_path.exists()


def test_cli_print_phrase_allows_when_pre_push_hook_is_green(tmp_path, capsys):
    root, _bare = make_git_repo(tmp_path)
    advance(root)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(hook, 0o755)  # noqa: S103 - Git hook must be executable
    db = build_db(tmp_path / "db")
    ledger_path = tmp_path / "ledger.jsonl"

    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--sin-cierre",
            "push manual",
            "--ledger",
            str(ledger_path),
        ]
    )
    captured = capsys.readouterr()

    assert rc == vua.EXIT_ALLOWED
    assert "Frase canonica" in captured.out
    assert "--no-verify" not in captured.out
    assert not ledger_path.exists()


def test_run_push_dry_run_not_verifiable_on_ls_remote_failure(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    def runner(args):
        if list(args) == ["rev-parse", "HEAD"]:
            return 0, f"{context.full_sha}\n", ""
        if list(args) == ["ls-remote", context.remote, "refs/heads/main"]:
            return 1, "", "remote unavailable"
        raise AssertionError(f"inesperado: {args}")

    result = vua.run_push_dry_run(context, git_runner=runner)

    assert result.ok is False
    assert result.reason.startswith("push-dry-run-not-verifiable")


def test_run_push_dry_run_not_verifiable_on_head_moved(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    def runner(args):
        if list(args) == ["rev-parse", "HEAD"]:
            return 0, f"{'0' * 40}\n", ""
        raise AssertionError(f"inesperado: {args}")

    result = vua.run_push_dry_run(context, git_runner=runner)

    assert result.ok is False
    assert result.reason.startswith("push-dry-run-not-verifiable")


def test_run_push_dry_run_ok_with_real_git_and_clean_state(tmp_path):
    root, bare = make_git_repo(tmp_path)
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    head = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    result = vua.run_push_dry_run(context)

    assert result.ok is True
    assert result.reason is None
    assert result.rc == 0
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == base


def test_wrapper_execute_authorized_push_dry_run_still_skips_hooks(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text(
        "#!/bin/sh\nprintf '%s\\n' fired > hook_fired.txt\nexit 1\n",
        encoding="utf-8",
    )
    os.chmod(hook, 0o755)  # noqa: S103 - Git hook must be executable
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        dry_run=True,
    )

    assert result.exit_code == vua.EXIT_ALLOWED
    assert not (root / "hook_fired.txt").exists()


def _gitleaks_context(
    tmp_path: Path,
    *,
    config: str | None = (
        'title = "test"\n\n[[rules]]\nid = "synthetic"\n'
        'description = "synthetic"\nregex = "SYNTHETIC-[A-Z0-9]+"\n'
        'keywords = ["synthetic"]\n'
    ),
):
    root, _bare = make_git_repo(tmp_path, name="g")
    if config is not None:
        (root / ".gitleaks.toml").write_text(config, encoding="utf-8")
    head = advance(root, "gitleaks-context")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    return root, context


def _successful_gitleaks_runner(calls: list[list[str]]):
    def runner(args):
        calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 0, "", ""

    return runner


@pytest.fixture(autouse=True)
def _stub_gitleaks_for_unit_tests(request, monkeypatch):
    """Aísla las pruebas unitarias del binario; integración usa el real."""
    if request.node.get_closest_marker("integration") is not None:
        return

    def runner(_args):
        if list(_args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 0, "", ""

    monkeypatch.setattr(vua, "_default_gitleaks_runner", lambda _root: runner)


@pytest.mark.parametrize("layout", ["motor", "destination", "missing"])
def test_gitleaks_gate_resolves_topology_config_with_motor_precedence(tmp_path, layout):
    root, context = _gitleaks_context(tmp_path)
    motor_config = root / "agent_system" / "templates" / "gitleaks.config.toml"
    destination_config = root / ".gitleaks.toml"
    if layout == "motor":
        motor_config.parent.mkdir(parents=True)
        motor_config.write_text(
            'title = "motor"\n\n[[rules]]\nid = "motor"\n'
            'regex = "MOTOR-[A-Z0-9]+"\nkeywords = ["motor"]\n',
            encoding="utf-8",
        )
    elif layout == "destination":
        destination_config.write_text(
            'title = "destination"\n\n[[rules]]\nid = "destination"\n'
            'regex = "DESTINATION-[A-Z0-9]+"\nkeywords = ["destination"]\n',
            encoding="utf-8",
        )
    else:
        destination_config.unlink()
    calls = []

    decision = vua.run_gitleaks_gate(
        context, gitleaks_runner=_successful_gitleaks_runner(calls)
    )

    if layout == "missing":
        assert decision.reason == "gitleaks-config-missing"
        assert calls == []
    else:
        assert decision.allowed is True
        detect = calls[1]
        expected_config = motor_config if layout == "motor" else destination_config
        assert detect[detect.index("--config") + 1] == str(expected_config)


def test_gitleaks_gate_uses_exact_version_and_reproducible_range(tmp_path):
    _root, context = _gitleaks_context(tmp_path)
    calls = []

    decision = vua.run_gitleaks_gate(
        context, gitleaks_runner=_successful_gitleaks_runner(calls)
    )

    assert decision.allowed is True
    assert calls[0] == ["version"]
    assert calls[1] == [
        "detect",
        "--redact",
        "--source",
        ".",
        "--config",
        str(context.project_root / ".gitleaks.toml"),
        "--exit-code",
        "1",
        f"--log-opts={context.remote}/{context.branch}..HEAD",
    ]


@pytest.mark.parametrize(
    ("version_output", "detect_result", "reason"),
    [
        ("8.30.0\n", (0, "", ""), "gitleaks-version-mismatch"),
        ("8.30.1\n", (1, "leak-value-must-not-escape", ""), "gitleaks-findings"),
        ("8.30.1\n", (2, "", "invalid toml"), "gitleaks-failed"),
    ],
)
def test_gitleaks_gate_rejects_unsafe_runner_results(
    tmp_path, version_output, detect_result, reason
):
    _root, context = _gitleaks_context(tmp_path)
    calls = []

    def runner(args):
        calls.append(list(args))
        return (0, version_output, "") if list(args) == ["version"] else detect_result

    decision = vua.run_gitleaks_gate(context, gitleaks_runner=runner)

    assert decision.allowed is False
    assert decision.reason == reason
    assert "leak-value-must-not-escape" not in decision.reason


def test_gitleaks_gate_rejects_invalid_toml_before_runner(tmp_path):
    root, context = _gitleaks_context(tmp_path, config="title = [\n")
    called = False

    def runner(_args):
        nonlocal called
        called = True
        raise AssertionError("invalid config must stop before Gitleaks")

    decision = vua.run_gitleaks_gate(context, gitleaks_runner=runner)

    assert decision.reason == "gitleaks-config-invalid"
    assert called is False
    assert root.exists()


def test_gitleaks_gate_rejects_missing_binary(tmp_path):
    _root, context = _gitleaks_context(tmp_path)

    def runner(_args):
        raise FileNotFoundError("gitleaks")

    decision = vua.run_gitleaks_gate(context, gitleaks_runner=runner)

    assert decision.reason == "gitleaks-unavailable"


def test_gitleaks_gate_rejects_empty_commit_range(tmp_path):
    _root, context = _gitleaks_context(tmp_path)
    empty_context = replace(context, commit_count=0)

    decision = vua.run_gitleaks_gate(empty_context)

    assert decision.reason == "gitleaks-empty-range"


def test_gitleaks_dry_run_order(tmp_path):
    root, _bare = make_git_repo(tmp_path, name="g")
    (root / ".gitleaks.toml").write_text(
        'title = "test"\n\n[[rules]]\nid = "synthetic"\n'
        'description = "synthetic"\nregex = "SYNTHETIC-[A-Z0-9]+"\n'
        'keywords = ["synthetic"]\n',
        encoding="utf-8",
    )
    head = advance(root, "gitleaks-dry-run-context")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    db = build_db(
        tmp_path / "dry-db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "dry-ledger.jsonl")
    calls = []

    def runner(args):
        calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 1, "synthetic finding", ""

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        dry_run=True,
        gitleaks_runner=runner,
    )

    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == "gitleaks-findings"
    formatted = vua.format_decision(result.decision, context.expected)
    assert "comando reproducible: gitleaks detect" in formatted
    assert "--redact" in formatted
    assert "synthetic finding" not in formatted
    assert calls
    assert not ledger.path.exists()


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        ("invalid-config", "gitleaks-config-invalid"),
        ("unavailable", "gitleaks-unavailable"),
        ("version", "gitleaks-version-mismatch"),
        ("findings", "gitleaks-findings"),
    ],
)
def test_gitleaks_rejections_happen_before_consume(tmp_path, failure, expected_reason):
    root, _bare = make_git_repo(tmp_path, name="g")
    if failure == "invalid-config":
        (root / ".gitleaks.toml").write_text("title = [\n", encoding="utf-8")
    head = advance(root, f"gitleaks {failure} rejection")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    db = build_db(
        tmp_path / f"db-{failure}",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / f"ledger-{failure}.jsonl")

    def runner(args):
        if failure == "unavailable":
            raise FileNotFoundError("gitleaks")
        if list(args) == ["version"]:
            version = "8.30.0\n" if failure == "version" else "8.30.1\n"
            return 0, version, ""
        if failure == "findings":
            return 1, "synthetic finding", ""
        raise AssertionError("unexpected detect invocation")

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        gitleaks_runner=runner,
    )

    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == expected_reason
    assert not ledger.path.exists()


def test_gitleaks_detect_oserror_rejects_before_consume(tmp_path):
    root, _bare = make_git_repo(tmp_path, name="g")
    head = advance(root, "gitleaks detect unavailable")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None
    db = build_db(
        tmp_path / "db-detect-unavailable",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger-detect-unavailable.jsonl")

    def runner(args):
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        raise OSError("gitleaks detect unavailable")

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        gitleaks_runner=runner,
    )

    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == "gitleaks-unavailable"
    assert not ledger.path.exists()


def test_gitleaks_valid_toml_without_effective_rules_rejects(tmp_path):
    _root, context = _gitleaks_context(tmp_path, config='title = "empty"\n')

    def runner(_args):
        raise AssertionError("empty config must stop before Gitleaks")

    decision = vua.run_gitleaks_gate(context, gitleaks_runner=runner)

    assert decision.allowed is False
    assert decision.reason == "gitleaks-config-invalid"


def test_gitleaks_invalid_git_range_rejects_before_runner(tmp_path):
    _root, context = _gitleaks_context(tmp_path)
    git_calls = []

    def git_runner(args):
        git_calls.append(list(args))
        return 1, "", "unknown revision"

    def runner(_args):
        raise AssertionError("invalid range must stop before Gitleaks")

    decision = vua.run_gitleaks_gate(
        context, git_runner=git_runner, gitleaks_runner=runner
    )

    assert decision.allowed is False
    assert decision.reason == "gitleaks-range-invalid"
    assert git_calls == [["rev-list", "--count", "origin/main..HEAD"]]


@pytest.mark.integration
def test_gitleaks_real_binary(tmp_path):
    root, _bare = make_git_repo(tmp_path, name="g")
    template = REPO_ROOT / "agent_system" / "templates" / "gitleaks.config.toml"
    (root / ".gitleaks.toml").write_bytes(template.read_bytes())
    pem_body = "\n".join(
        "MIIEowIBAAKCAQEA" + ("Zm9vYmFyMTIzNDU2Nzg5" * 3) for _ in range(4)
    )
    synthetic_secret = (
        "-----BEGIN "
        + "RSA PRIVATE KEY-----\n"
        + pem_body
        + "\n-----END RSA PRIVATE KEY-----\n"
    )
    (root / "runtime-only.txt").write_text(synthetic_secret + "\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "runtime-only synthetic finding")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    decision = vua.run_gitleaks_gate(context)

    assert decision.allowed is False
    assert decision.reason == "gitleaks-findings"
    assert synthetic_secret not in decision.reason


@pytest.mark.integration
def test_gitleaks_real_binary_clean_control_passes(tmp_path):
    root, _bare = make_git_repo(tmp_path, name="clean")
    template = REPO_ROOT / "agent_system" / "templates" / "gitleaks.config.toml"
    (root / ".gitleaks.toml").write_bytes(template.read_bytes())
    head = advance(root, "clean gitleaks control")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    decision = vua.run_gitleaks_gate(context)

    assert decision.allowed is True
    assert decision.reason == "gitleaks-clean"


@pytest.mark.integration
def test_gitleaks_real_binary_ignore_control_passes(tmp_path):
    root, _bare = make_git_repo(tmp_path, name="ignored")
    template = REPO_ROOT / "agent_system" / "templates" / "gitleaks.config.toml"
    (root / ".gitleaks.toml").write_bytes(template.read_bytes())
    pem_body = "\n".join(
        "MIIEowIBAAKCAQEA" + ("Zm9vYmFyMTIzNDU2Nzg5" * 3) for _ in range(4)
    )
    synthetic_secret = (
        "-----BEGIN "
        + "RSA PRIVATE KEY-----\n"
        + pem_body
        + "\n-----END RSA PRIVATE KEY-----\n"
    )
    (root / "runtime-only.txt").write_text(synthetic_secret, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "ignored gitleaks control")
    report = root / "gitleaks-report.json"
    scan = subprocess.run(
        [
            "gitleaks",
            "detect",
            "--source",
            ".",
            "--config",
            str(root / ".gitleaks.toml"),
            "--report-format",
            "json",
            "--report-path",
            str(report),
            "--exit-code",
            "1",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert scan.returncode == 1
    fingerprint = json.loads(report.read_text(encoding="utf-8"))[0]["Fingerprint"]
    report.unlink()
    (root / ".gitleaksignore").write_text(fingerprint + "\n", encoding="utf-8")
    _git(root, "add", ".gitleaksignore")
    _git(root, "commit", "-m", "ignore synthetic gitleaks finding")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None
    assert context is not None

    decision = vua.run_gitleaks_gate(context)

    assert decision.allowed is True
    assert decision.reason == "gitleaks-clean"


def test_wrapper_rejects_message_in_another_thread(tmp_path):
    root, bare = make_git_repo(tmp_path)
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[
            {
                "message_id": SYNTH_THREAD,
                "thread_id": SYNTH_THREAD_MCP,
                "text": context.expected.phrase,
            }
        ],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_REJECTED
    assert result.decision.reason == "no-message-after-anchor"
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == base
    assert not ledger.path.exists()


def test_push_command_uses_explicit_refspec(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    real = vua._default_git_runner(root)
    calls: list[list[str]] = []

    def recording(args):
        calls.append(list(args))
        return real(args)

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        git_runner=recording,
    )
    assert result.exit_code == vua.EXIT_ALLOWED
    pushes = [call for call in calls if "push" in call]
    assert len(pushes) == 1
    assert "-c" in pushes[0]
    assert "push.followTags=false" in pushes[0]
    assert f"{head}:refs/heads/main" in pushes[0]
    assert f"--force-with-lease=refs/heads/main:{context.remote_sha}" in pushes[0]
    for forbidden in (
        "HEAD:refs/heads/main",
        "--all",
        "--force",
        "-f",
        "--tags",
        "--mirror",
    ):
        assert forbidden not in pushes[0]


def test_wrapper_pushes_tested_sha_when_head_advances(tmp_path):
    root, bare = make_git_repo(tmp_path)
    base = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    tested = advance(root)
    context, reason = vua.collect_push_context(root, tested_commit_sha=tested)
    assert reason is None
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    advanced = advance(root, "three")
    assert advanced != tested
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
    )
    assert result.exit_code == vua.EXIT_PUSH_FAILED
    assert result.decision.reason == "head-moved"
    remote_sha = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    assert remote_sha == base
    assert remote_sha != advanced
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1


def test_ls_remote_mismatch_fails_closed(tmp_path):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    real = vua._default_git_runner(root)
    ls_remote_calls = {"count": 0}

    def mismatching(args):
        if args and args[0] == "ls-remote":
            ls_remote_calls["count"] += 1
            if ls_remote_calls["count"] == 1:
                return 0, context.remote_sha + "\trefs/heads/main\n", ""
            return 0, "b" * 40 + "\trefs/heads/main\n", ""
        return real(args)

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        git_runner=mismatching,
    )
    assert result.exit_code == vua.EXIT_PUSH_FAILED
    assert result.decision.reason == "ls-remote-mismatch"


def test_push_rejects_when_remote_moves_after_verification(tmp_path):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init")
    _git(other, "config", "user.name", "synthetic")
    _git(other, "config", "user.email", "synthetic@example.invalid")
    (other / "other.txt").write_text("other\n", encoding="utf-8")
    _git(other, "add", ".")
    _git(other, "commit", "-m", "other")
    other_sha = _git(other, "rev-parse", "HEAD").stdout.strip()
    _git(other, "remote", "add", "origin", str(bare))
    _git(other, "push", "--force", "origin", "HEAD:refs/heads/main")
    real = vua._default_git_runner(root)
    calls: list[list[str]] = []

    def recording(args):
        calls.append(list(args))
        return real(args)

    result = vua.execute_authorized_push(
        context,
        anchor_message_id=ANCHOR_ID,
        db_path=db,
        ledger=ledger,
        git_runner=recording,
    )
    assert result.exit_code == vua.EXIT_PUSH_FAILED
    assert result.decision.reason == "remote-moved"
    assert not [call for call in calls if "push" in call]
    remote_sha = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    assert remote_sha == other_sha
    assert remote_sha != head
    lines = [
        line
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1


def test_collect_refuses_ambiguous_sha12_via_seam(tmp_path, monkeypatch):
    root, _bare = make_git_repo(tmp_path)
    advance(root)
    monkeypatch.setattr(
        vua,
        "_resolve_unique_commit",
        lambda run, sha12, full_sha: "ambiguous-sha12",
    )
    context, reason = vua.collect_push_context(root, tested_commit_sha=None)
    assert context is None
    assert reason == "ambiguous-sha12"


# --------------------------------------------------------------------------
# CLI: rc 10/11/12/20 y frase ya rellenada
# --------------------------------------------------------------------------


def test_cli_returns_10_when_not_authorized(tmp_path, capsys):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    db = build_db(tmp_path / "db")
    rc = vua.main(
        [
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert "NO AUTORIZADO" in captured.out


def test_cli_returns_11_on_infra(tmp_path, capsys):
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    rc = vua.main(
        [
            "--project-root",
            str(root),
            "--db",
            str(tmp_path / "missing.sqlite"),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_INFRA
    assert "INFRAESTRUCTURA" in captured.err


def test_cli_returns_12_on_usage(tmp_path, capsys):
    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(tmp_path),
            "--db",
            str(tmp_path / "unused.sqlite"),
            "--anchor-message-id",
            ANCHOR_ID,
            "--sin-cierre",
            "push manual",
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_USAGE
    assert "USO" in captured.err
    assert "--environment-id" in captured.err


def test_cli_returns_20_on_push_failure(tmp_path, capsys):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    context, _reason = vua.collect_push_context(root, tested_commit_sha=head)
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    lock = bare / "refs" / "heads" / "main.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("locked", encoding="utf-8")
    ledger_path = tmp_path / "ledger.jsonl"
    rc = vua.main(
        [
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(ledger_path),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_PUSH_FAILED
    assert "push-failed" in captured.out
    assert "REINTENTABLE" in captured.out
    assert "CONSUMIDA" not in captured.out
    assert ledger_path.exists()


def _fake_cli_git_runner(context, reconciliation_state):
    """Return a lower-level Git runner with a controlled post-push view."""
    ls_remote_calls = 0
    static = {
        ("rev-parse", "--is-inside-work-tree"): (0, "true\n", ""),
        ("rev-parse", "HEAD"): (0, f"{context.full_sha}\n", ""),
        ("pack-refs", "--all", "--exclude", "refs/heads/*", "--auto"): (0, "", ""),
        ("-c", "maintenance.auto=false", "fetch", "--prune", context.remote): (
            0,
            "",
            "",
        ),
        ("rev-parse", "--verify", "origin/main^{commit}"): (
            0,
            f"{context.remote_sha}\n",
            "",
        ),
        ("merge-base", "--is-ancestor", "origin/main", "HEAD"): (0, "", ""),
        ("rev-list", "--count", "origin/main..HEAD"): (0, "1\n", ""),
        ("rev-parse", "--verify", f"{context.sha12}^{{commit}}"): (
            0,
            f"{context.full_sha}\n",
            "",
        ),
        ("remote", "get-url", context.remote): (
            0,
            "https://example.invalid/demo_repo.git\n",
            "",
        ),
        ("remote", "get-url", "--push", "--all", context.remote): (
            0,
            "https://example.invalid/demo_repo.git\n",
            "",
        ),
    }

    def git_runner(args):
        nonlocal ls_remote_calls
        argv = tuple(args)
        ls_remote = ("ls-remote", context.remote, "refs/heads/main")
        if argv == ls_remote:
            ls_remote_calls += 1
            if ls_remote_calls == 1:
                return 0, f"{context.remote_sha}\trefs/heads/main\n", ""
            if reconciliation_state == "NO_RECONCILIADO":
                return 1, "", "remote unavailable"
            observed = {
                "REINTENTABLE": context.remote_sha,
                "CONSUMIDA": context.full_sha,
                "P_CONFLICTO": "c" * 40,
            }[reconciliation_state]
            return 0, f"{observed}\trefs/heads/main\n", ""
        if "push" in argv:
            return 1, "", "push rejected"
        try:
            return static[argv]
        except KeyError as exc:
            raise AssertionError(f"inesperado: {argv}") from exc

    return git_runner


def _run_cli_push_failure_case(tmp_path, monkeypatch, capsys, reconciliation_state):
    """Run the CLI through the real executor and only fake the Git layer.

    Before: a real authorization row and a production-shaped Git context exist.
    During: fake only the lower Git subprocess calls, making the push fail and
        controlling the post-failure remote observation.
    After: return the real CLI exit code and rendered output.
    """
    context = _attempt_context(tmp_path)
    head = context.full_sha
    db = build_db(
        tmp_path / "db",
        rows=[{"message_id": SYNTH_THREAD, "text": context.expected.phrase}],
    )
    (tmp_path / ".gitleaks.toml").write_text(
        'title = "test"\n\n[[rules]]\nid = "synthetic"\n'
        'description = "synthetic"\nregex = "SYNTHETIC-[A-Z0-9]+"\n'
        'keywords = ["synthetic"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        vua,
        "_default_git_runner",
        lambda _root: _fake_cli_git_runner(context, reconciliation_state),
    )

    rc = vua.main(
        [
            "--project-root",
            str(tmp_path),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    return rc, capsys.readouterr().out


@pytest.mark.parametrize(
    ("ledger_state", "expected_text"),
    [
        ("REINTENTABLE", "La confirmacion queda REINTENTABLE"),
        ("CONSUMIDA", "La confirmacion quedo CONSUMIDA"),
        ("P_CONFLICTO", "La confirmacion queda BLOQUEADA por P_CONFLICTO"),
    ],
)
def test_cli_push_failed_formats_reconciliation_state(
    tmp_path, monkeypatch, capsys, ledger_state, expected_text
):
    rc, output = _run_cli_push_failure_case(tmp_path, monkeypatch, capsys, ledger_state)

    assert rc == vua.EXIT_PUSH_FAILED
    assert expected_text in output
    assert f"estado-ledger={ledger_state}" in output


def test_cli_push_failed_default_text_is_neutral_when_unreconciled(
    tmp_path, monkeypatch, capsys
):
    rc, output = _run_cli_push_failure_case(
        tmp_path, monkeypatch, capsys, "NO_RECONCILIADO"
    )

    assert rc == vua.EXIT_PUSH_FAILED
    assert "queda indicado en el detalle" in output
    assert "se reconcilio con el remoto observado" not in output


def test_cli_print_phrase_is_already_filled(tmp_path, capsys):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    db = build_db(tmp_path / "db")
    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--sin-cierre",
            "push manual",
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_ALLOWED
    expected_phrase = f"PUSH {bare.stem} origin/main {head[:12]} 1"
    assert expected_phrase in captured.out
    assert "<repo>" not in captured.out
    assert "<sha12>" not in captured.out
    assert f"t3code://threads/env-synthetic/{SYNTH_THREAD}?prompt=" in captured.out
    assert not (tmp_path / "ledger.jsonl").exists()


def test_cli_collect_rejection_prints_phrase_and_repeat(tmp_path, capsys):
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    other = tmp_path / "other.git"
    _git(tmp_path, "init", "--bare", str(other))
    _git(root, "config", "remote.origin.pushurl", str(other))
    rc = vua.main(
        [
            "--project-root",
            str(root),
            "--db",
            str(tmp_path / "unused.sqlite"),
            "--anchor-message-id",
            ANCHOR_ID,
            "--tested-commit-sha",
            head,
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert "Como repetir" in captured.out
    assert "Frase canonica" in captured.out
    expected_phrase = f"PUSH {bare.stem} origin/main {head[:12]} 1"
    assert expected_phrase in captured.out


# --------------------------------------------------------------------------
# Barrera OPT-IN contra el almacen REAL de T3 (no cuenta como evidencia de
# cierre). No imprime ni guarda textos, messageId ni threadId reales.
# --------------------------------------------------------------------------

REAL_STORE_OPT_IN = "IM55_REAL_STORE"
REAL_STORE_THREAD_ENV = "IM55_REAL_THREAD"
REAL_STORE_PATH_ENV = "T3_STATEV2_DB"


def _real_store_path():
    if os.environ.get(REAL_STORE_OPT_IN) != "1":
        return None
    if not os.environ.get(REAL_STORE_THREAD_ENV):
        return None
    raw = os.environ.get(REAL_STORE_PATH_ENV)
    path = Path(raw) if raw else Path(r"C:\Users\fdl\.t3\userdata\statev2.sqlite")
    return path if path.is_file() else None


REAL_STORE = _real_store_path()
REAL_THREAD = os.environ.get(REAL_STORE_THREAD_ENV)


@pytest.mark.skipif(
    REAL_STORE is None,
    reason=(
        "opt-in: define IM55_REAL_STORE=1 e IM55_REAL_THREAD=<threadId> con el "
        "almacen real de T3 disponible"
    ),
)
def test_real_store_given_thread_positive_and_negative(monkeypatch, tmp_path):
    connection = vua.open_store_ro(REAL_STORE)
    try:
        assert vua.check_schema(connection) is None
        rows = list(
            vua._iter_thread_messages(
                connection, REAL_THREAD, "0000-00-00T00:00:00.000Z", ""
            )
        )
        records = [vua._row_to_record(row) for row in rows]
        assert records
        monkeypatch.setattr(vua, "matches_phrase", lambda a, b: a == b)
        agents = 0
        for index, record in enumerate(records[1:], start=1):
            if record.created_by == "user":
                continue
            agents += 1
            expected = vua.ExpectedAuthorization(
                phrase=record.normalized_text or "x",
                sha12="0" * 12,
                commit_count=1,
            )
            decision = vua.find_authorization(
                connection,
                anchor_message_id=records[index - 1].message_id,
                expected=expected,
                is_consumed=lambda _message_id: False,
            )
            assert decision.allowed is False
        assert agents > 0
        positives = 0
        chosen = None
        chosen_expected = None
        chosen_anchor = None
        for index, record in enumerate(records[1:], start=1):
            if record.created_by != "user":
                continue
            if record.creation_source not in ("web", "mobile"):
                continue
            expected = vua.ExpectedAuthorization(
                phrase=record.normalized_text or "x",
                sha12="0" * 12,
                commit_count=1,
            )
            decision = vua.find_authorization(
                connection,
                anchor_message_id=records[index - 1].message_id,
                expected=expected,
                is_consumed=lambda _message_id: False,
            )
            if decision.allowed:
                positives += 1
                chosen = decision
                chosen_expected = expected
                chosen_anchor = records[index - 1]
        assert positives > 0
        assert chosen is not None
        assert chosen_anchor is not None
        assert chosen_expected is not None
        again = vua.revalidate(
            connection,
            message_id=str(chosen.message_id),
            thread_id=str(chosen.thread_id),
            created_at=str(chosen.created_at),
            text_sha256=str(chosen.text_sha256),
            anchor_message_id=chosen_anchor.message_id,
            expected=chosen_expected,
        )
        assert again.allowed is True
    finally:
        connection.close()
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = {
        "messageId": "synthetic-real-chain",
        "createdAt": "2026-01-01T00:00:00.000Z",
        "textSha256": "0" * 64,
        "fullSha": "a" * 40,
        "anchorMessageId": "synthetic-anchor",
    }
    assert ledger.consume(record) is True
    assert ledger.is_consumed("synthetic-real-chain") is True


# --------------------------------------------------------------------------
# WOT-2026-153z: autorizacion de relevos encadenados (CAJA 4A).
# --------------------------------------------------------------------------

CHAIN_MESSAGE_ID = "77777777-7777-4777-8777-777777777777"
CHAIN_ANCHOR_ID = "88888888-8888-4888-8888-888888888888"
CHAIN_TEXT = (
    "AUTORIZO relevos CO-33 -> CO-34 -> CO-35 -> CO-36, "
    "un salto cada vez cuando el saliente llegue a 330k de contexto, "
    "hasta las 2026-11-05T08:00:00+01:00"
)


def _chain_record(**overrides):
    record = {
        "successors": ["CO-33", "CO-34", "CO-35", "CO-36"],
        "trigger_context_tokens": 330_000,
        "expires_at": "2026-11-05T08:00:00+01:00",
        "literal_text": CHAIN_TEXT,
        "message_id": CHAIN_MESSAGE_ID,
        "created_at": "2026-11-04T23:22:31.965Z",
        "text_sha256": vua.sha256_text(CHAIN_TEXT),
        "max_duration_hours": 12,
    }
    record.update(overrides)
    return record


def _chain_record_for_window(
    *,
    created_at=CANDIDATE_CREATED,
    expires_at="2026-01-01T01:00:00+00:00",
    **overrides,
):
    literal_text = CHAIN_TEXT.replace("2026-11-05T08:00:00+01:00", expires_at)
    return _chain_record(
        created_at=created_at,
        expires_at=expires_at,
        literal_text=literal_text,
        text_sha256=vua.sha256_text(literal_text),
        **overrides,
    )


def test_chain_record_accepts_structured_fields_and_literal_evidence():
    record = vua.ChainAuthorizationRecord.from_mapping(_chain_record())

    assert record.successors == ("CO-33", "CO-34", "CO-35", "CO-36")
    assert record.trigger_context_tokens == 330_000
    assert record.expires_at.isoformat() == "2026-11-05T08:00:00+01:00"
    assert record.validate_literal(CHAIN_TEXT) is None


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("successors", ["CO-33", "CO-35", "CO-34", "CO-36"], "successors-not-literal"),
        ("trigger_context_tokens", 320_000, "trigger-not-literal"),
        ("expires_at", "2026-11-05T07:00:00+01:00", "expiry-not-literal"),
    ],
)
def test_chain_record_rejects_each_structured_literal_mutation(field, value, reason):
    record = vua.ChainAuthorizationRecord.from_mapping(_chain_record(**{field: value}))

    assert record.validate_literal(CHAIN_TEXT) == reason


@pytest.mark.parametrize(
    ("trigger_text", "expected_reason"),
    [
        ("1330k de", "trigger-not-literal"),
        ("330kk de", "trigger-not-literal"),
        ("2330k de", "trigger-not-literal"),
        ("330k, de", None),
        ("330k. de", None),
        ("(330k) de", None),
        ("330k de", None),
    ],
)
def test_chain_record_requires_delimited_trigger_literal(trigger_text, expected_reason):
    literal_text = CHAIN_TEXT.replace("330k de", trigger_text)
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == expected_reason


@pytest.mark.parametrize(
    "unicode_prefix_or_suffix",
    ["\u0661", "é", "β", "\uff13"],
)
def test_chain_record_rejects_unicode_adjacent_trigger(unicode_prefix_or_suffix):
    if unicode_prefix_or_suffix == "\uff13":
        trigger_text = f"330k{unicode_prefix_or_suffix} de"
    else:
        trigger_text = f"{unicode_prefix_or_suffix}330k de"
    literal_text = CHAIN_TEXT.replace("330k de", trigger_text)
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "trigger-not-literal"


@pytest.mark.parametrize("trigger_text", ["330k-5 de", "330k.5 de"])
def test_chain_record_rejects_trigger_interior_punctuation(trigger_text):
    literal_text = CHAIN_TEXT.replace("330k de", trigger_text)
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "trigger-not-literal"


def test_chain_record_rejects_successor_prefix_collision():
    literal_text = (
        "CO-33 -> CO-340, salto al llegar a 330k de contexto, "
        "hasta las 2026-11-05T08:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            successors=["CO-33", "CO-34"],
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "successors-not-literal"


@pytest.mark.parametrize("successor_text", ["CO-33 -> CO-34-5", "CO-33 -> CO-34.5"])
def test_chain_record_rejects_successor_interior_punctuation(successor_text):
    literal_text = (
        f"{successor_text}, salto al llegar a 330k de contexto, "
        "hasta las 2026-11-05T08:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            successors=["CO-33", "CO-34"],
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "successors-not-literal"


def test_chain_record_rejects_successor_left_prefix_punctuation():
    literal_text = (
        "-CO-33 -> CO-34, salto al llegar a 330k de contexto, "
        "hasta las 2026-11-05T08:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            successors=["CO-33", "CO-34"],
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "successors-not-literal"


def test_chain_record_rejects_embedded_expiry_literal():
    expiry = "2026-11-05T08:00:00+01:00"
    literal_text = CHAIN_TEXT.replace(expiry, f"x{expiry}0")
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "expiry-not-literal"


@pytest.mark.parametrize(
    "expiry_text",
    [
        "2026-11-05T08:00:00+01:00:30",
        "2026-11-05T08:00:00+01:00.5",
        "2026-11-05T08:00:00+01:00-05",
        "-2026-11-05T08:00:00+01:00",
    ],
)
def test_chain_record_rejects_expiry_interior_or_left_punctuation(expiry_text):
    literal_text = CHAIN_TEXT.replace("2026-11-05T08:00:00+01:00", expiry_text)
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "expiry-not-literal"


@pytest.mark.parametrize(
    ("successors", "successor_text"),
    [
        (["CO-33", "CO-34"], "CO-33 -> CO-34,"),
        (["CO-33", "CO-34"], "CO-33 -> CO-34 "),
        (["CO-35", "CO-36"], "CO-35 -> CO-36."),
        (["CO-33", "CO-34", "CO-35"], "CO-33 -> CO-34 -> CO-35."),
    ],
)
def test_chain_record_accepts_unicode_delimited_successor_boundaries(
    successors, successor_text
):
    literal_text = (
        f"{successor_text} salto al llegar a 330k de contexto, "
        "hasta las 2026-11-05T08:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            successors=successors,
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) is None


@pytest.mark.parametrize(
    "successor_text",
    [
        "CO-34 -> CO-35; CO-33 -> CO-34;",
        "CO-34 -> CO-35; CO-35 -> CO-36; CO-33 -> CO-34;",
    ],
)
def test_chain_record_rejects_successor_pairs_out_of_order(successor_text):
    literal_text = (
        "AUTORIZO relevos "
        f"{successor_text} cuando llegue a 330k de contexto, "
        "hasta las 2026-11-05T08:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            successors=["CO-33", "CO-34", "CO-35"],
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_literal(literal_text) == "successors-not-literal"


def test_chain_record_rejects_digest_mismatch_at_ingress():
    with pytest.raises(ValueError, match="text-digest-mismatch"):
        vua.ChainAuthorizationRecord.from_mapping(_chain_record(text_sha256="0" * 64))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("message_id", "not-a-uuid"),
        ("created_at", "not-a-timestamp"),
        ("expires_at", "2026-11-05T08:00:00"),
        ("max_duration_hours", 0),
        ("successors", []),
        ("successors", ["CO-33"]),
        ("trigger_context_tokens", 330_999),
        ("trigger_context_tokens", True),
        ("max_duration_hours", True),
    ],
)
def test_chain_record_rejects_invalid_shape(field, value):
    with pytest.raises(ValueError):
        vua.ChainAuthorizationRecord.from_mapping(_chain_record(**{field: value}))


def test_chain_record_enforces_max_duration_at_ingress():
    with pytest.raises(ValueError, match="duration-limit-invalid"):
        vua.ChainAuthorizationRecord.from_mapping(_chain_record(max_duration_hours=13))

    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(max_duration_hours=12)
    )
    assert record.max_duration_hours == 12


def test_chain_record_rejects_non_whole_k_trigger_with_stable_reason():
    with pytest.raises(ValueError, match="trigger-not-whole-k"):
        vua.ChainAuthorizationRecord.from_mapping(
            _chain_record(trigger_context_tokens=330_999)
        )


def test_chain_record_rejects_expiry_after_server_created_at_limit():
    literal_text = CHAIN_TEXT.replace(
        "2026-11-05T08:00:00+01:00", "2026-11-05T13:00:00+01:00"
    )
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record(
            expires_at="2026-11-05T13:00:00+01:00",
            literal_text=literal_text,
            text_sha256=vua.sha256_text(literal_text),
        )
    )

    assert record.validate_server_window() == "expiry-over-hard-limit"


def test_chain_revalidate_uses_real_message_identity_and_anchor(tmp_path):
    text = CHAIN_TEXT
    path = build_db(
        tmp_path,
        anchor={"message_id": CHAIN_ANCHOR_ID},
        rows=[
            {
                "message_id": CHAIN_MESSAGE_ID,
                "text": text,
                "created_at": "2026-11-05T00:00:00.000Z",
            }
        ],
    )
    connection = vua.open_store_ro(path)
    try:
        record = vua.ChainAuthorizationRecord.from_mapping(
            _chain_record(
                message_id=CHAIN_MESSAGE_ID,
                created_at="2026-11-05T00:00:00.000Z",
                literal_text=text,
                text_sha256=vua.sha256_text(text),
            )
        )
        decision = vua.revalidate_chain_authorization(
            connection,
            record=record,
            anchor_message_id=CHAIN_ANCHOR_ID,
            now=datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc),
        )
    finally:
        connection.close()

    assert decision.allowed is True


def test_chain_revalidate_rejects_real_text_digest_mismatch(tmp_path):
    path = build_db(
        tmp_path,
        anchor={"message_id": CHAIN_ANCHOR_ID},
        rows=[
            {
                "message_id": CHAIN_MESSAGE_ID,
                "text": CHAIN_TEXT + " alterado",
                "created_at": "2026-11-05T00:00:00.000Z",
            }
        ],
    )
    connection = vua.open_store_ro(path)
    try:
        record = vua.ChainAuthorizationRecord.from_mapping(
            _chain_record(
                message_id=CHAIN_MESSAGE_ID,
                created_at="2026-11-05T00:00:00.000Z",
            )
        )
        decision = vua.revalidate_chain_authorization(
            connection,
            record=record,
            anchor_message_id=CHAIN_ANCHOR_ID,
            now=datetime(2026, 11, 5, 1, 0, tzinfo=timezone.utc),
        )
    finally:
        connection.close()

    assert decision.reason == "chain-text-digest-mismatch"


def _run_chain_decision(
    tmp_path, *, row=None, record=None, anchor_id=CHAIN_ANCHOR_ID, now=None
):
    path = build_db(
        tmp_path,
        anchor={"message_id": CHAIN_ANCHOR_ID},
        rows=[row or {"message_id": CHAIN_MESSAGE_ID, "text": CHAIN_TEXT}],
    )
    connection = vua.open_store_ro(path)
    try:
        chain_record = vua.ChainAuthorizationRecord.from_mapping(
            record or _chain_record()
        )
        return vua.revalidate_chain_authorization(
            connection, record=chain_record, anchor_message_id=anchor_id, now=now
        )
    finally:
        connection.close()


def test_chain_revalidate_rejects_missing_anchor_with_exact_reason(tmp_path):
    decision = _run_chain_decision(
        tmp_path,
        row={
            "message_id": CHAIN_MESSAGE_ID,
            "text": CHAIN_TEXT,
            "created_at": CANDIDATE_CREATED,
        },
        record=_chain_record_for_window(),
        anchor_id="99999999-9999-4999-8999-999999999999",
        now=datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc),
    )

    assert decision.reason == "revalidation-anchor-missing"


@pytest.mark.parametrize(
    ("row_update", "reason"),
    [
        ({"created_by": "assistant"}, "source-not-accepted"),
        ({"creation_source": "provider"}, "source-not-accepted"),
        ({"sender": SYNTH_THREAD_MCP}, "sender-thread"),
        ({"streaming": True}, "not-final"),
    ],
)
def test_chain_revalidate_rejects_each_provenance_branch(tmp_path, row_update, reason):
    row = {
        "message_id": CHAIN_MESSAGE_ID,
        "text": CHAIN_TEXT.replace(
            "2026-11-05T08:00:00+01:00", "2026-01-01T01:00:00+00:00"
        ),
        "created_at": CANDIDATE_CREATED,
        **row_update,
    }
    decision = _run_chain_decision(
        tmp_path,
        row=row,
        record=_chain_record_for_window(),
        now=datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc),
    )

    assert decision.reason == reason


def test_chain_revalidate_rejects_server_created_at_mismatch(tmp_path):
    decision = _run_chain_decision(
        tmp_path,
        row={
            "message_id": CHAIN_MESSAGE_ID,
            "text": CHAIN_TEXT,
            "created_at": CANDIDATE_CREATED,
        },
        record=_chain_record_for_window(created_at="2026-01-01T00:00:02.000Z"),
        now=datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc),
    )

    assert decision.reason == "revalidation-edited"


@pytest.mark.parametrize(
    ("now", "reason"),
    [
        (datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc), "chain-expired"),
        (datetime(2026, 1, 1, 1, 0, 1, tzinfo=timezone.utc), "chain-expired"),
    ],
)
def test_chain_revalidate_rejects_expired_at_and_after_deadline(tmp_path, now, reason):
    decision = _run_chain_decision(
        tmp_path,
        row={
            "message_id": CHAIN_MESSAGE_ID,
            "text": CHAIN_TEXT.replace(
                "2026-11-05T08:00:00+01:00", "2026-01-01T01:00:00+00:00"
            ),
            "created_at": CANDIDATE_CREATED,
        },
        record=_chain_record_for_window(),
        now=now,
    )

    assert decision.reason == reason


def test_chain_revalidate_accepts_inside_window_with_injected_clock(tmp_path):
    decision = _run_chain_decision(
        tmp_path,
        row={
            "message_id": CHAIN_MESSAGE_ID,
            "text": CHAIN_TEXT.replace(
                "2026-11-05T08:00:00+01:00", "2026-01-01T01:00:00+00:00"
            ),
            "created_at": CANDIDATE_CREATED,
        },
        record=_chain_record_for_window(),
        now=datetime(2026, 1, 1, 0, 59, 59, tzinfo=timezone.utc),
    )

    assert decision.allowed is True


def test_chain_revalidate_default_clock_rejects_old_expiry(tmp_path):
    decision = _run_chain_decision(
        tmp_path,
        row={
            "message_id": CHAIN_MESSAGE_ID,
            "text": CHAIN_TEXT.replace(
                "2026-11-05T08:00:00+01:00", "2026-01-01T01:00:00+00:00"
            ),
            "created_at": CANDIDATE_CREATED,
        },
        record=_chain_record_for_window(),
    )

    assert decision.reason == "chain-expired"


def test_chain_revalidate_rejects_naive_injected_clock(tmp_path):
    with pytest.raises(ValueError, match="now-zone-required"):
        _run_chain_decision(
            tmp_path,
            row={
                "message_id": CHAIN_MESSAGE_ID,
                "text": CHAIN_TEXT.replace(
                    "2026-11-05T08:00:00+01:00", "2026-01-01T01:00:00+00:00"
                ),
                "created_at": CANDIDATE_CREATED,
            },
            record=_chain_record_for_window(),
            now=datetime(2026, 1, 1, 0, 30),
        )


@pytest.mark.parametrize(
    ("expires_at", "reason"),
    [
        ("2025-12-31T23:59:59+00:00", "expiry-not-after-created-at"),
        ("2026-01-01T12:00:00+00:00", None),
        ("2026-01-01T12:00:02+00:00", "expiry-over-hard-limit"),
    ],
)
def test_chain_record_server_window_boundaries(expires_at, reason):
    record = vua.ChainAuthorizationRecord.from_mapping(
        _chain_record_for_window(expires_at=expires_at)
    )

    assert record.validate_server_window() == reason


def test_chain_ledger_consumes_each_step_once(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")

    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is True
    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is False
    assert ledger.consume(CHAIN_MESSAGE_ID, 2, "CO-34", "CO-35") is True
    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 1) is True
    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 3) is False


def test_level_authorization_consumes_one_message_and_step(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    assert (
        vua.consume_chain_authorization(
            ledger, CHAIN_MESSAGE_ID, 7, "CO-33", "CO-34", verified=True
        )
        is True
    )
    assert (
        vua.consume_chain_authorization(
            ledger, CHAIN_MESSAGE_ID, 7, "CO-33", "CO-34", verified=True
        )
        is False
    )


def test_level_authorization_rejects_reuse_expiry_and_text_mutation(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    assert (
        vua.consume_chain_authorization(
            ledger, CHAIN_MESSAGE_ID, 8, "CO-33", "CO-34", verified=True
        )
        is True
    )
    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 8)
    assert vua.validate_chain_request_id("not-a-uuid") is False
    assert vua.validate_chain_request_id(CHAIN_MESSAGE_ID) is True


def _real_level_record():
    expires = "2026-11-23T20:00:00+00:00"
    text = CHAIN_TEXT.replace("2026-11-05T08:00:00+01:00", expires)
    return _chain_record(
        created_at="2026-11-23T08:00:00.000Z",
        expires_at=expires,
        literal_text=text,
        text_sha256=vua.sha256_text(text),
    )


def _consume_real_level(tmp_path, *, now, text=None, record=None, step=1):
    record_mapping = record or _real_level_record()
    record_obj = vua.ChainAuthorizationRecord.from_mapping(record_mapping)
    store = build_db(
        tmp_path,
        anchor={"message_id": CHAIN_ANCHOR_ID},
        rows=[
            {
                "message_id": CHAIN_MESSAGE_ID,
                "text": text or record_obj.literal_text,
                "created_at": record_obj.created_at,
            }
        ],
    )
    connection = vua.open_store_ro(store)
    try:
        ledger = vua.ChainAuthorityLedger(
            tmp_path / "flight" / "autorizacion_cadena.ledger.jsonl"
        )
        return vua.consume_chain_authorization(
            ledger,
            CHAIN_MESSAGE_ID,
            step,
            "CO-33",
            "CO-34",
            connection=connection,
            record=record_obj,
            anchor_message_id=CHAIN_ANCHOR_ID,
            now=now,
        )
    finally:
        connection.close()


def test_level_authorization_real_revalidation_consumes_once(tmp_path):
    now = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
    record = vua.ChainAuthorizationRecord.from_mapping(_real_level_record())
    store = build_db(
        tmp_path,
        anchor={"message_id": CHAIN_ANCHOR_ID},
        rows=[
            {
                "message_id": CHAIN_MESSAGE_ID,
                "text": record.literal_text,
                "created_at": record.created_at,
            }
        ],
    )
    connection = vua.open_store_ro(store)
    try:
        ledger = vua.ChainAuthorityLedger(tmp_path / "flight" / "ledger.jsonl")
        kwargs = {
            "connection": connection,
            "record": record,
            "anchor_message_id": CHAIN_ANCHOR_ID,
            "now": now,
        }
        assert (
            vua.consume_chain_authorization(
                ledger, CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34", **kwargs
            )
            is True
        )
        assert (
            vua.consume_chain_authorization(
                ledger, CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34", **kwargs
            )
            is False
        )
    finally:
        connection.close()


def test_level_authorization_real_revalidation_rejects_expiry(tmp_path):
    now = datetime(2026, 11, 23, 21, 0, tzinfo=timezone.utc)
    assert _consume_real_level(tmp_path, now=now) is False


def test_level_authorization_real_revalidation_rejects_mutated_text(tmp_path):
    now = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
    assert _consume_real_level(tmp_path, now=now, text="texto mutado") is False


def test_chain_ledger_rejects_invalid_step_and_preserves_append_only_log(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")

    with pytest.raises(ValueError):
        ledger.consume(CHAIN_MESSAGE_ID, 0, "CO-33", "CO-34")
    with pytest.raises(ValueError):
        ledger.consume(CHAIN_MESSAGE_ID, True, "CO-33", "CO-34")
    with pytest.raises(ValueError):
        ledger.is_consumed(CHAIN_MESSAGE_ID, True)
    assert not (tmp_path / "chain.jsonl").exists()


def test_chain_ledger_treats_orphan_lock_as_consumed(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    lock_path = ledger._lock_path(CHAIN_MESSAGE_ID, 1)
    lock_path.parent.mkdir(parents=True)
    lock_path.write_bytes(b"partial-lock")

    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 1) is True
    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is False


def test_chain_ledger_replay_is_rejected_from_append_only_log_without_lock(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")

    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is True
    ledger._lock_path(CHAIN_MESSAGE_ID, 1).unlink()

    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is False
    assert len((tmp_path / "chain.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_chain_ledger_write_error_is_infra_and_retryable(tmp_path, monkeypatch):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")

    def fail_write(*_args, **_kwargs):
        raise OSError(28, "no space")

    monkeypatch.setattr(vua.os, "write", fail_write)
    with pytest.raises(vua.InfraError, match="chain-ledger-lock-write-failed"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()
    assert not ledger.path.exists()

    monkeypatch.undo()
    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is True


def test_chain_ledger_close_error_is_infra_and_retryable(tmp_path, monkeypatch):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")

    def fail_close(*_args, **_kwargs):
        raise OSError(5, "close failed")

    monkeypatch.setattr(vua.os, "close", fail_close)
    with pytest.raises(vua.InfraError, match="chain-ledger-lock-close-failed"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()
    assert not ledger.path.exists()

    monkeypatch.undo()
    assert ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34") is True


@pytest.mark.parametrize("line", ['{"messageId":', "null", "[]"])
def test_chain_ledger_corrupt_nonempty_line_is_infra(tmp_path, line):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    ledger.path.write_text(line + "\n", encoding="utf-8")

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.is_consumed(CHAIN_MESSAGE_ID, 1)
    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")


@pytest.mark.parametrize(
    "line",
    [
        '{"messageId":"77777777-7777-4777-8777-777777777777","step":1,"step":2}',
        '{"messageId":"77777777-7777-4777-8777-777777777777",'
        '"messageId":"other","step":1}',
        '{"messageId":"77777777-7777-4777-8777-777777777777",'
        '"step":1,"extra":{"name":1,"name":2}}',
        '{"messageId":"77777777-7777-4777-8777-777777777777","step":1,"extra":NaN}',
    ],
)
def test_chain_ledger_strict_json_rejects_ambiguous_line_without_state_change(
    tmp_path, line
):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    ledger.path.write_text(line + "\n", encoding="utf-8")
    before = ledger.path.read_bytes()

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.is_consumed(CHAIN_MESSAGE_ID, 1)
    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")

    assert ledger.path.read_bytes() == before
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()


def test_chain_ledger_strict_json_accepts_distinct_extra_fields(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    ledger.path.write_text(
        '{"messageId":"77777777-7777-4777-8777-777777777777",'
        '"step":1,"outCode":"CO-33","inCode":"CO-34",'
        '"extra":{"a":1,"b":2}}\n',
        encoding="utf-8",
    )

    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 1) is True


def test_chain_ledger_integral_log_is_valid_without_lock(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    ledger.path.write_text(
        '{"messageId":"77777777-7777-4777-8777-777777777777",'
        '"step":1,"outCode":"CO-33","inCode":"CO-34"}\n',
        encoding="utf-8",
    )

    assert ledger.is_consumed(CHAIN_MESSAGE_ID, 1) is True


def test_chain_ledger_non_utf8_line_is_infra_without_touching_state(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    raw = b"\xff\xfe\n"
    ledger.path.write_bytes(raw)

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.is_consumed(CHAIN_MESSAGE_ID, 1)
    assert ledger.path.read_bytes() == raw
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()


def test_chain_ledger_recursive_json_line_is_infra_without_touching_state(tmp_path):
    ledger = vua.ChainAuthorityLedger(tmp_path / "chain.jsonl")
    raw = (b"[" * 200_000) + b"\n"
    ledger.path.write_bytes(raw)

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.is_consumed(CHAIN_MESSAGE_ID, 1)
    assert ledger.path.read_bytes() == raw
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")
    assert ledger.path.read_bytes() == raw
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()

    with pytest.raises(vua.InfraError, match="chain-ledger-corrupt-line"):
        ledger.consume(CHAIN_MESSAGE_ID, 1, "CO-33", "CO-34")
    assert ledger.path.read_bytes() == raw
    assert not ledger._lock_path(CHAIN_MESSAGE_ID, 1).exists()


# --------------------------------------------------------------------------
# WOT-2026-239a: preflight, gate CLI y ledger de intentos.
# --------------------------------------------------------------------------


def _attempt_record(**overrides):
    record = _ledger_record(
        repo="demo_repo",
        ref="refs/heads/main",
        fullSha="a" * 40,
        remoteSha="b" * 40,
    )
    record.update(overrides)
    return record


def _seal_files(
    root: Path,
    sha: str,
    *,
    history_row: dict | None = None,
    changes: dict | None = None,
) -> None:
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True, exist_ok=True)
    seal = {
        "status": "finished",
        "exit_code": 0,
        "tested_commit_sha": sha,
        "level": "all",
        "args_mode": "default_discovery",
        "started_at": "2026-11-27T10:00:00+00:00",
        "finished_at": "2026-11-27T10:10:00+00:00",
        "stamp_scope": "revalidated_at_window_close",
        "stamp_tree_dirty": False,
        **(changes or {}),
    }
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    row = history_row or seal
    (runtime / "run_history.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")


def _pp_receipt(root: Path, repo: str, sha: str, remote_sha: str, verdict="GREEN"):
    path = root / ".agent" / "runtime" / "pytest-safe" / f"receipt_{repo}_{sha}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"sha40": sha, "remote_sha": remote_sha, "verdict": verdict}),
        encoding="utf-8",
    )
    return path


def test_m01_check_gates_has_real_usage_rc_and_never_opens_ledger(
    tmp_path, monkeypatch
):
    calls = []

    def fake_collect(*args, **kwargs):
        root = Path(kwargs.get("project_root", args[0]))
        context = replace(
            expected_context,
            project_root=root,
            remote="origin",
            branch="main",
        )
        return context, None

    expected_context = vua.PushContext(
        project_root=tmp_path,
        remote="origin",
        branch="main",
        repo="demo_repo",
        full_sha="a" * 40,
        sha12="a" * 12,
        commit_count=1,
        remote_sha="b" * 40,
        expected=vua.ExpectedAuthorization.from_git_parts(
            repo="demo_repo",
            remote="origin",
            branch="main",
            sha12="a" * 12,
            commit_count=1,
        ),
    )

    class ExplodingLedger:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("--check-gates must not open the ledger")

    monkeypatch.setattr(vua, "collect_push_context", fake_collect)
    monkeypatch.setattr(
        vua,
        "run_gitleaks_gate",
        lambda context: vua.Decision(False, "gitleaks-findings"),
    )
    monkeypatch.setattr(vua, "PushAuthorityLedger", ExplodingLedger)
    rc = vua.main(["--check-gates", "--project-root", str(tmp_path)])
    assert rc == vua.EXIT_REJECTED
    assert calls == []


def test_m02_preflight_rejects_before_find_and_consumption(tmp_path, monkeypatch):
    args = SimpleNamespace(
        tested_commit_sha="a" * 40,
        project_root=tmp_path,
        remote="origin",
        branch="main",
        anchor_message_id=ANCHOR_ID,
        db=tmp_path / "db",
        dry_run=False,
    )
    context = replace(_attempt_context(tmp_path), full_sha="a" * 40)
    called = {"find": 0, "consume": 0}
    monkeypatch.setattr(vua, "collect_push_context", lambda *a, **k: (context, None))
    monkeypatch.setattr(
        vua,
        "_verify_push_preflight",
        lambda _context: vua.Decision(False, "suite-seal-missing"),
    )
    monkeypatch.setattr(
        vua,
        "find_authorization",
        lambda *a, **k: called.__setitem__("find", called["find"] + 1),
    )
    ledger = SimpleNamespace(
        consume=lambda _record: called.__setitem__("consume", called["consume"] + 1)
    )
    assert vua._run_verify(args, ledger) == vua.EXIT_REJECTED
    assert called == {"find": 0, "consume": 0}


@pytest.mark.parametrize("history_kind", ["missing", "invalid"])
def test_m03_suite_seal_rejects_missing_or_unreadable_run_history(
    tmp_path, monkeypatch, history_kind
):
    sha = "a" * 40
    _seal_files(tmp_path, sha)
    history = tmp_path / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
    if history_kind == "missing":
        history.unlink()
    else:
        history.write_text("not-json\n", encoding="utf-8")
    monkeypatch.setattr(
        vua,
        "assert_canonical_suite_green",
        lambda *_: (True, {"reason": "fresh_green"}),
    )
    ok, reason = vua._verify_suite_seal(tmp_path, sha)
    assert ok is False
    assert reason == "run-history-unreadable"


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({}, True),
        ({"stamp_tree_dirty": True}, False),
        ({"stamp_tree_dirty": None}, False),
        ({"stamp_scope": "window_open_only"}, False),
    ],
    ids=["limpio", "sucio", "sin_leer", "sin_revalidar"],
)
def test_370r_suite_seal_requires_the_clean_tree_of_its_commit(
    tmp_path, monkeypatch, changes, accepted
):
    """A green suite of a dirty tree is not a green suite of the commit it names."""
    sha = "a" * 40
    _seal_files(tmp_path, sha, changes=changes)
    monkeypatch.setattr(
        vua,
        "assert_canonical_suite_green",
        lambda *_: (True, {"reason": "fresh_green"}),
    )
    ok, reason = vua._verify_suite_seal(tmp_path, sha)
    assert ok is accepted, reason
    if not accepted:
        assert reason == "suite-not-fresh-green"


def test_m04_suite_seal_requires_fresh_green_reason(tmp_path, monkeypatch):
    sha = "a" * 40
    _seal_files(tmp_path, sha)
    monkeypatch.setattr(
        vua,
        "assert_canonical_suite_green",
        lambda *_: (True, {"reason": "inherited_failures_subset"}),
    )
    ok, reason = vua._verify_suite_seal(tmp_path, sha)
    assert ok is False
    assert reason == "suite-not-fresh-green"


def test_m05_suite_seal_matches_history_sha_and_both_times(tmp_path, monkeypatch):
    sha = "a" * 40
    _seal_files(
        tmp_path,
        sha,
        history_row={
            "tested_commit_sha": sha,
            "started_at": "2026-11-27T10:00:00+00:00",
            "finished_at": "2026-11-27T10:09:00+00:00",
        },
    )
    monkeypatch.setattr(
        vua,
        "assert_canonical_suite_green",
        lambda *_: (True, {"reason": "fresh_green"}),
    )
    ok, reason = vua._verify_suite_seal(tmp_path, sha)
    assert ok is False
    assert reason == "run-history-seal-row-missing"
    _seal_files(tmp_path, sha)
    ok, reason = vua._verify_suite_seal(tmp_path, sha)
    assert (ok, reason) == (True, None)


def test_m06_pp_receipt_missing_or_other_sha_rejects_without_consuming(
    tmp_path, monkeypatch
):
    context = _attempt_context(tmp_path)
    (tmp_path / "scripts" / "flight").mkdir(parents=True)
    (tmp_path / "scripts" / "flight" / "verify_user_authorization.py").write_text(
        "", encoding="utf-8"
    )
    monkeypatch.setattr(vua, "_verify_suite_seal", lambda *_: (True, None))
    ok = vua._verify_push_preflight(context)
    assert (ok.allowed, ok.reason) == (False, "pp-receipt-missing")
    wrong = _pp_receipt(tmp_path, context.repo, context.full_sha, context.remote_sha)
    wrong.write_text(
        json.dumps(
            {"sha40": "c" * 40, "remote_sha": context.remote_sha, "verdict": "GREEN"}
        ),
        encoding="utf-8",
    )
    decision = vua._verify_push_preflight(context)
    assert decision.allowed is False
    assert decision.reason == "pp-receipt-sha-mismatch"


def test_m07_pp_receipt_remote_sha_must_match_observation(tmp_path, monkeypatch):
    context = _attempt_context(tmp_path)
    (tmp_path / "scripts" / "flight").mkdir(parents=True)
    (tmp_path / "scripts" / "flight" / "verify_user_authorization.py").write_text(
        "", encoding="utf-8"
    )
    monkeypatch.setattr(vua, "_verify_suite_seal", lambda *_: (True, None))
    _pp_receipt(tmp_path, context.repo, context.full_sha, "c" * 40)
    decision = vua._verify_push_preflight(context)
    assert decision.reason == "pp-receipt-remote-mismatch"


def test_m08_suite_seal_is_motor_only(tmp_path, monkeypatch):
    context = _attempt_context(tmp_path)
    _pp_receipt(tmp_path, context.repo, context.full_sha, context.remote_sha)
    monkeypatch.setattr(
        vua, "_verify_suite_seal", lambda *_: (False, "suite-seal-missing")
    )
    assert vua._verify_push_preflight(context).allowed is True
    motor = tmp_path / "motor"
    (motor / "scripts" / "flight").mkdir(parents=True)
    (motor / "scripts" / "flight" / "verify_user_authorization.py").write_text(
        "", encoding="utf-8"
    )
    motor_context = replace(context, project_root=motor)
    assert vua._verify_push_preflight(motor_context).reason == "suite-seal-missing"


def test_m09_attempt_is_consumed_only_after_remote_verification(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record()
    assert ledger.consume(record) is True
    assert (
        json.loads(ledger.path.read_text(encoding="utf-8").splitlines()[0])["state"]
        == "INTENTO"
    )
    assert vua.reconcile_push_attempt(ledger, record, "a" * 40) is True
    assert ledger.is_consumed(record["messageId"]) is True


def test_m10_push_failure_with_original_remote_keeps_attempt_retryable(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record()
    assert ledger.consume(record) is True
    assert vua.reconcile_push_attempt(ledger, record, record["remoteSha"]) is True
    assert ledger.is_consumed(record["messageId"]) is False
    assert ledger.consume(record) is True


def test_m11_reconciliation_function_marks_consumed(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record()
    ledger.consume(record)
    assert vua.reconcile_push_attempt(ledger, record, record["fullSha"]) is True
    rows = [
        json.loads(line)
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["state"] == "CONSUMIDO"


def test_m12_attempt_reservation_is_exclusive_for_same_message(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record()
    assert ledger.consume(record) is True
    assert ledger.consume(record) is False


def test_m13_remote_unreadable_is_fail_closed_without_consumption(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record(projectRoot=str(tmp_path), remote="origin")
    ledger.consume(record)
    assert vua.reconcile_push_attempt(ledger, record, None) is False
    # The reconciliation remains unresolved, but the orphan reservation is
    # consumed for candidate scanning so it cannot hide a later candidate.
    assert ledger.is_consumed(record["messageId"]) is True


def test_m14_third_remote_sha_is_conflict_and_attempt_is_retained(tmp_path):
    ledger = vua.PushAuthorityLedger(tmp_path / "ledger.jsonl")
    record = _attempt_record()
    ledger.consume(record)
    assert vua.reconcile_push_attempt(ledger, record, "c" * 40) is False
    rows = [
        json.loads(line)
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["state"] == "P_CONFLICTO"
    assert ledger.consume(record) is False


def _attempt_context(tmp_path: Path):
    return vua.PushContext(
        project_root=tmp_path,
        remote="origin",
        branch="main",
        repo="demo_repo",
        full_sha="a" * 40,
        sha12="a" * 12,
        commit_count=1,
        remote_sha="b" * 40,
        expected=vua.ExpectedAuthorization.from_git_parts(
            repo="demo_repo",
            remote="origin",
            branch="main",
            sha12="a" * 12,
            commit_count=1,
        ),
    )


def test_pp_receipt_candidates_include_pipeline_close(tmp_path):
    """Before: a receipt is stored in the pipeline-close runtime directory.
    During: enumerate the bounded reader candidates.
    After: the production reader can discover that location.
    """
    import importlib.util

    path = (
        Path(__file__).parents[2]
        / "scripts"
        / "flight"
        / "verify_user_authorization.py"
    )
    spec = importlib.util.spec_from_file_location(
        "verify_user_authorization_candidate_test", path
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    candidates = module._pp_receipt_candidates(tmp_path, "actual", "a" * 40)

    assert (
        candidates[-2]
        == tmp_path
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_actual_{'a' * 40}.json"
    )


def test_582d_p01_loose_refs_end_up_packed(tmp_path) -> None:
    """DoD p-01: las referencias sueltas se empaquetan sin cambiar sus valores."""
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    probe = subprocess.run(
        ["git", "pack-refs", "--all", "--exclude", "refs/heads/*", "--auto"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if probe.returncode == 129:
        pytest.skip("git no acepta pack-refs --exclude --auto")
    assert probe.returncode == 0, probe.stderr
    commands = "".join(
        f"create refs/sueltas/{index:03d} {head}\n" for index in range(200)
    )
    created = subprocess.run(
        ["git", "update-ref", "--stdin"],
        cwd=str(root),
        input=commands.encode("ascii"),
        capture_output=True,
    )
    assert created.returncode == 0, created.stderr.decode("utf-8", "replace")
    loose = list((root / ".git" / "refs" / "sueltas").iterdir())
    assert len(loose) == 200
    before = _git(
        root,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        "refs/sueltas",
    ).stdout

    context, reason = vua.collect_push_context(root, tested_commit_sha=head)

    assert reason is None
    assert context is not None
    loose_after = root / ".git" / "refs" / "sueltas"
    remaining = [path for path in loose_after.rglob("*") if path.is_file()]
    assert len(remaining) == 0
    after = _git(
        root,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        "refs/sueltas",
    ).stdout
    assert before == after
    assert len(after.splitlines()) == 200


def test_582d_p02_failed_packing_stops_nothing(tmp_path, capsys) -> None:
    """DoD p-02: un fallo de pack-refs solo avisa y conserva el contexto."""
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    expected, expected_reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert expected_reason is None
    assert expected is not None
    default_runner = vua._default_git_runner(root)

    def failing_runner(args):
        if tuple(args) == ("pack-refs", "--all", "--exclude", "refs/heads/*", "--auto"):
            return 1, "", "fatal: cerrojo\nocupado\n\nmas detalle\n"
        return default_runner(args)

    context, reason = vua.collect_push_context(
        root, tested_commit_sha=head, git_runner=failing_runner
    )
    captured = capsys.readouterr()

    assert context == expected
    assert reason is None
    assert captured.out == ""
    stderr_lines = [line for line in captured.err.splitlines() if line]
    assert len(stderr_lines) == 1
    assert "pack-refs" in stderr_lines[0]
    assert "rc=1" in stderr_lines[0]
    assert "cerrojo ocupado" in stderr_lines[0]


def test_582d_p03_packing_runs_right_before_fetch(tmp_path) -> None:
    """DoD p-03: pack-refs se ejecuta justo antes de fetch --prune."""
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    default_runner = vua._default_git_runner(root)
    calls = []

    def recording_runner(args):
        calls.append(list(args))
        return default_runner(args)

    context, reason = vua.collect_push_context(
        root, tested_commit_sha=head, git_runner=recording_runner
    )

    assert context is not None
    assert reason is None
    pack = ["pack-refs", "--all", "--exclude", "refs/heads/*", "--auto"]
    fetch = ["-c", "maintenance.auto=false", "fetch", "--prune", "origin"]
    assert calls.count(pack) == 1
    assert calls.count(fetch) == 1
    assert calls[calls.index(pack) + 1] == fetch


def _geometric_maintenance(root: Path) -> None:
    """Before: ``root`` is a repository. During: ask for the maintenance that
    git 2.54 and later run by default, in the foreground. After: a fetch that
    allows auto maintenance packs every loose ref, on any git that knows it.
    """
    _git(root, "config", "maintenance.strategy", "geometric")
    _git(root, "config", "maintenance.autoDetach", "false")


def test_480k_branches_stay_loose_while_the_rest_is_packed(tmp_path) -> None:
    """DoD k-01: con sueltas de sobra se empaqueta todo menos las ramas."""
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    _geometric_maintenance(root)
    probe = subprocess.run(
        ["git", "pack-refs", "--all", "--exclude", "refs/heads/*", "--auto"],
        cwd=str(root),
        capture_output=True,
    )
    if probe.returncode == 129:
        pytest.skip("git no acepta pack-refs --exclude --auto")
    names = [f"refs/heads/flight/r{index:03d}" for index in range(200)]
    names += [f"refs/t3/x/{index:03d}" for index in range(200)]
    commands = "".join(f"create {name} {head}\n" for name in names)
    subprocess.run(
        ["git", "update-ref", "--stdin"],
        cwd=str(root),
        input=commands.encode("ascii"),
        check=True,
    )
    before = _git(root, "for-each-ref").stdout

    context, reason = vua.collect_push_context(root, tested_commit_sha=head)

    assert reason is None
    assert context is not None
    git_dir = root / ".git"
    assert [name for name in names if (git_dir / name).is_file()] == names[:200]
    packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
    assert "refs/heads/" not in packed
    assert packed.count(" refs/t3/x/") == 200
    assert _git(root, "for-each-ref").stdout == before


def test_480k_loose_branches_alone_do_not_trigger_packing(tmp_path) -> None:
    """DoD k-02: las ramas sueltas no cuentan para el umbral de --auto."""
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    _geometric_maintenance(root)
    commands = "".join(
        f"create refs/heads/flight/r{index:03d} {head}\n" for index in range(200)
    )
    subprocess.run(
        ["git", "update-ref", "--stdin"],
        cwd=str(root),
        input=commands.encode("ascii"),
        check=True,
    )

    context, reason = vua.collect_push_context(root, tested_commit_sha=head)

    assert reason is None
    assert context is not None
    assert (root / ".git" / "refs" / "remotes" / "origin" / "main").is_file()


def _write_582e_close(
    root: Path,
    pipeline_id: str,
    head: str,
    sheet: bytes | None = None,
    *,
    folder_name: str | None = None,
) -> Path:
    close = (
        root / ".agent" / "runtime" / "pipeline_close" / (folder_name or pipeline_id)
    )
    close.mkdir(parents=True)
    state = close / "state.json"
    state.write_bytes(
        json.dumps({"pipeline_id": pipeline_id, "sha_by_repo": {"repo": head}}).encode(
            "utf-8"
        )
    )
    if sheet is not None:
        (close / "HOJA_MEMORIA.md").write_bytes(sheet)
    return state


def _run_582e_cli(root: Path, state: Path, db: Path) -> int:
    return vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(db),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--cierre",
            str(state),
        ]
    )


def test_582e_v01_missing_sheet_blocks_before_push_dry_run(
    tmp_path, monkeypatch, capsys
) -> None:
    """Before: v-01 has a real pending push without its memory sheet.
    During: invoke --print-phrase with the matching close state.
    After: rc 10 has no phrase and neither push helper was called.
    """
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    state = _write_582e_close(root, "pipe-v01", head)
    calls = {"dry": 0, "context": 0}
    real_dry = vua.run_push_dry_run
    real_context = vua.collect_push_context

    def spy_dry(*args, **kwargs):
        calls["dry"] += 1
        return real_dry(*args, **kwargs)

    def spy_context(*args, **kwargs):
        calls["context"] += 1
        return real_context(*args, **kwargs)

    monkeypatch.setattr(vua, "run_push_dry_run", spy_dry)
    monkeypatch.setattr(vua, "collect_push_context", spy_context)
    rc = _run_582e_cli(root, state, build_db(tmp_path / "db"))
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert "Frase canonica" not in captured.out
    assert "PUSH " not in captured.out
    assert "Frase canonica" not in captured.err
    assert "PUSH " not in captured.err
    assert str(state.parent / "HOJA_MEMORIA.md") in captured.out
    assert "pipeline:" in captured.out
    assert "lecciones:" in captured.out
    assert calls == {"dry": 0, "context": 0}


@pytest.mark.parametrize(
    "sheet",
    [
        b"pipeline: pipe-v02\nlecciones: 2\ntexto\n",
        b"pipeline: pipe-v02\r\nlecciones: 2\r\ntexto\r\n",
        b"pipeline: pipe-v02\nsin lecciones: nada\n",
        b"pipeline: pipe-v02\r\nsin lecciones: nada\r\n",
    ],
    ids=["lecciones_lf", "lecciones_crlf", "sin_lecciones_lf", "sin_lecciones_crlf"],
)
def test_582e_v02_valid_sheet_prints_phrase_and_digest(tmp_path, capsys, sheet) -> None:
    """Before: v-02 supplies each accepted memory-sheet form.
    During: run --print-phrase against the matching close and pending push.
    After: rc 0 prints the exact phrase, sheet path and byte digest after link.
    """
    root, bare = make_git_repo(tmp_path)
    head = advance(root)
    state = _write_582e_close(root, "pipe-v02", head, sheet)
    sheet_path = state.parent / "HOJA_MEMORIA.md"
    digest = vua.hashlib.sha256(sheet_path.read_bytes()).hexdigest()[:12]
    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(build_db(tmp_path / "db")),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--cierre",
            str(state),
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_ALLOWED
    phrase = f"PUSH {bare.stem} origin/main {head[:12]} 1"
    assert captured.out.splitlines().count(phrase) == 1
    assert str(sheet_path) in captured.out
    assert digest in captured.out
    assert captured.out.index(digest) > captured.out.index("Enlace:")


@pytest.mark.parametrize(
    "case,folder_name,sheet_id,pipeline_id",
    [
        ("hoja_de_otro", "pipe-v03", "other-v03", "pipe-v03"),
        ("carpeta_distinta", "other-folder-v03", "pipe-v03", "pipe-v03"),
    ],
    ids=["hoja_de_otro", "carpeta_distinta"],
)
def test_582e_v03_sheet_and_folder_ids_must_match(
    tmp_path, capsys, case, folder_name, sheet_id, pipeline_id
) -> None:
    """Before: v-03 supplies a mismatching sheet or folder identity.
    During: validate the pending push through main for each case.
    After: rc 10 emits both ids and no phrase.
    """
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    state = _write_582e_close(
        root,
        pipeline_id,
        head,
        f"pipeline: {sheet_id}\nlecciones: 1\ntexto\n".encode(),
        folder_name=folder_name,
    )
    rc = _run_582e_cli(root, state, build_db(tmp_path / f"db-{case}"))
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert "Frase canonica" not in captured.out
    assert sheet_id in captured.out
    assert folder_name in captured.out or pipeline_id in captured.out


@pytest.mark.parametrize(
    "sheet,expected",
    [
        (b"lecciones: 1\ntexto\n", "memory-sheet-pipeline-missing"),
        (
            b"pipeline: p\npipeline: p\nlecciones: 1\ntexto\n",
            "memory-sheet-pipeline-duplicate",
        ),
        (b"pipeline: p\nlecciones: 0\ntexto\n", "memory-sheet-lecciones-invalid"),
        (b"pipeline: p\nlecciones: 2\n", "memory-sheet-lecciones-text-missing"),
        (
            b"pipeline: p\nsin lecciones: \n",
            "memory-sheet-sin-lecciones-reason-missing",
        ),
        (
            b"pipeline: p\nlecciones: 1\nsin lecciones: x\ntexto\n",
            "memory-sheet-forms-conflict",
        ),
        (b"pipeline: p\nlecciones: 1\n\xff\xfe\n", "memory-sheet-invalid-utf8"),
    ],
    ids=[
        "missing-pipeline",
        "duplicate-pipeline",
        "zero-lessons",
        "lessons-no-text",
        "empty-no-lessons",
        "both-forms",
        "no_utf8",
    ],
)
def test_582e_v04_invalid_sheet_reasons_are_specific(
    tmp_path, capsys, sheet, expected
) -> None:
    """Before: v-04 supplies one malformed memory sheet.
    During: invoke the pending push through main.
    After: rc 10 has the exact reason, no phrase and no traceback.
    """
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    state = _write_582e_close(root, "p", head, sheet)
    rc = _run_582e_cli(root, state, build_db(tmp_path / "db"))
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert expected in captured.out
    assert "Frase canonica" not in captured.out
    assert "PUSH " not in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_582e_v04_all_reasons_are_distinct(tmp_path) -> None:
    """Before: v-04 defines all seven malformed-sheet reasons.
    During: collect each reason from the direct validator.
    After: the seven reasons are pairwise distinct.
    """
    cases = (
        b"lecciones: 1\ntexto\n",
        b"pipeline: p\npipeline: p\nlecciones: 1\ntexto\n",
        b"pipeline: p\nlecciones: 0\ntexto\n",
        b"pipeline: p\nlecciones: 2\n",
        b"pipeline: p\nsin lecciones: \n",
        b"pipeline: p\nlecciones: 1\nsin lecciones: x\ntexto\n",
        b"pipeline: p\nlecciones: 1\n\xff\xfe\n",
    )
    reasons = []
    for index, sheet in enumerate(cases):
        close = tmp_path / str(index) / "p"
        close.mkdir(parents=True)
        state = close / "state.json"
        (close / "HOJA_MEMORIA.md").write_bytes(sheet)
        reasons.append(vua.check_memory_sheet(state, "p").reason)
    assert len(set(reasons)) == 7


@pytest.mark.parametrize(
    "variant",
    ["ninguna", "ambas", "vacio", "espacios"],
    ids=["ninguna", "ambas", "vacio", "espacios"],
)
def test_582e_v06_usage_and_visible_manual_reason(
    tmp_path, monkeypatch, capsys, variant
) -> None:
    """Before: v-06 supplies one invalid close-option combination.
    During: count calls while invoking the CLI variant.
    After: rc 12 has no phrase, no context call and names --sin-cierre.
    """
    calls = {"context": 0}
    real_context = vua.collect_push_context

    def spy_context(*args, **kwargs):
        calls["context"] += 1
        return real_context(*args, **kwargs)

    monkeypatch.setattr(vua, "collect_push_context", spy_context)
    base = [
        "--print-phrase",
        "--project-root",
        str(tmp_path),
        "--db",
        str(tmp_path / "db"),
        "--anchor-message-id",
        ANCHOR_ID,
        "--environment-id",
        "env",
    ]
    options = {
        "ninguna": [],
        "ambas": ["--cierre", str(tmp_path / "state"), "--sin-cierre", "manual"],
        "vacio": ["--sin-cierre", ""],
        "espacios": ["--sin-cierre", "   "],
    }
    rc = vua.main([*base, *options[variant]])
    captured = capsys.readouterr()
    assert rc == vua.EXIT_USAGE
    assert "Frase canonica" not in captured.out
    assert "PUSH " not in captured.out
    assert "--sin-cierre" in captured.err
    assert calls["context"] == 0


def test_582e_v06_manual_reason_precedes_phrase(tmp_path, capsys) -> None:
    """Before: v-06 has a pending push outside a close.
    During: invoke --print-phrase with a non-empty --sin-cierre reason.
    After: rc 0 prints that reason before the canonical phrase.
    """
    root, _bare = make_git_repo(tmp_path)
    advance(root)
    rc = vua.main(
        [
            "--print-phrase",
            "--project-root",
            str(root),
            "--db",
            str(build_db(tmp_path / "db")),
            "--anchor-message-id",
            ANCHOR_ID,
            "--environment-id",
            "env-synthetic",
            "--sin-cierre",
            "manual fuera de cierre",
        ]
    )
    captured = capsys.readouterr()
    assert rc == vua.EXIT_ALLOWED
    assert captured.out.index(
        "Sin cierre: manual fuera de cierre"
    ) < captured.out.index("Frase canonica")


@pytest.mark.parametrize(
    "case,expected",
    [
        ("head_ausente", "state-head-not-listed"),
        ("estado_ausente", "state-json-missing"),
        ("json_roto", "state-json-invalid"),
        ("estado_no_utf8", "state-json-invalid-utf8"),
        ("sha_by_repo_lista", "state-sha-by-repo-not-object"),
        ("entero_enorme", "state-json-invalid"),
    ],
    ids=[
        "head_ausente",
        "estado_ausente",
        "json_roto",
        "estado_no_utf8",
        "sha_by_repo_lista",
        "entero_enorme",
    ],
)
def test_582e_v05_state_rejections(tmp_path, capsys, case, expected) -> None:
    """Before: v-05 provides a valid sheet but a state without the current HEAD.
    During: invoke the closure phrase command.
    After: rc 10 names the missing HEAD and emits no phrase.
    """
    root, _bare = make_git_repo(tmp_path)
    head = advance(root)
    state = _write_582e_close(
        root, "pipe-v05", head, b"pipeline: pipe-v05\nlecciones: 1\ntexto\n"
    )
    if case == "head_ausente":
        state.write_bytes(
            json.dumps(
                {"pipeline_id": "pipe-v05", "sha_by_repo": {"repo": "0" * 40}}
            ).encode()
        )
    elif case == "estado_ausente":
        state.unlink()
    elif case == "json_roto":
        state.write_bytes(b"{")
    elif case == "estado_no_utf8":
        state.write_bytes(b"\xff\xfe")
    elif case == "sha_by_repo_lista":
        state.write_bytes(
            json.dumps({"pipeline_id": "pipe-v05", "sha_by_repo": []}).encode()
        )
    else:
        state.write_bytes(b'{"pipeline_id":' + b"9" * 5000 + b"}")
    rc = _run_582e_cli(root, state, build_db(tmp_path / "db"))
    captured = capsys.readouterr()
    assert rc == vua.EXIT_REJECTED
    assert expected in captured.out
    assert "Frase canonica" not in captured.out
    assert "PUSH " not in captured.out


@pytest.mark.parametrize(
    "case,expected",
    [
        ("sheet-folder", "memory-sheet-not-file"),
        ("pipeline-none", "pipeline-id-invalid"),
        ("nul-path", "memory-sheet-path-invalid"),
    ],
    ids=["sheet-folder", "pipeline-none", "nul-path"],
)
def test_582e_v04_direct_invalid_inputs_never_raise(tmp_path, case, expected) -> None:
    """Before: v-04 passes one direct invalid input to the validator.
    During: call the direct check for the parametrized case.
    After: the named rejection is returned without raising.
    """
    close = tmp_path / ".agent" / "runtime" / "pipeline_close" / "p"
    close.mkdir(parents=True)
    state = close / "state.json"
    if case == "sheet-folder":
        (close / "HOJA_MEMORIA.md").mkdir()
        result = vua.check_memory_sheet(state, "p")
    elif case == "pipeline-none":
        (close / "HOJA_MEMORIA.md").write_bytes(b"pipeline: p\nlecciones: 1\ntext\n")
        result = vua.check_memory_sheet(state, None)
    else:
        result = vua.check_memory_sheet(Path(str(state) + "\x00"), "p")
    assert result.ok is False
    assert expected in result.reason
