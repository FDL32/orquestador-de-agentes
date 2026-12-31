import errno
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._espera import TOPE_COLGADO_S, hasta
from tests.unit.test_resolver_asignacion import panel_con_sonnet_200b


_REAL_OS_FSYNC = os.fsync
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "registry_ops.py"

_REGISTRY_OPS_SPEC = importlib.util.spec_from_file_location("registry_ops", SCRIPT)
_REGISTRY_OPS_MODULE = importlib.util.module_from_spec(_REGISTRY_OPS_SPEC)
_REGISTRY_OPS_SPEC.loader.exec_module(_REGISTRY_OPS_MODULE)
RECONCILE_FIELDS = _REGISTRY_OPS_MODULE.RECONCILE_FIELDS
T3_OVERLAY_FIELDS = _REGISTRY_OPS_MODULE.T3_OVERLAY_FIELDS


def test_registry_ops_docstring_describes_durability_limits():
    docstring = _REGISTRY_OPS_MODULE.__doc__
    assert "registry via temporal con fsync del fichero antes del replace" in docstring
    assert "ledger con flush pero sin fsync" in docstring
    assert "Ningun fsync cubre el directorio contenedor" in docstring
    assert (
        "mutacion aplicada pero fallo un paso posterior al commit "
        "(cierre del ledger o liberacion del lock)" in docstring
    )


def run_cli(
    registry,
    *args,
    ledger=None,
    comms_ledger=None,
    roster=None,
    snapshot=None,
    auto_roster=True,
    cwd=None,
):
    if "--apply" in args and roster is None and auto_roster:
        roster = registry.parent / "roster.json"
        write_roster(roster)
    command = [sys.executable, str(SCRIPT), *args, "--registry", str(registry)]
    if ledger is not None:
        command += ["--ledger", str(ledger)]
    if comms_ledger is not None:
        command += ["--comms-ledger", str(comms_ledger)]
    if roster is not None:
        command += ["--roster", str(roster)]
    if snapshot is not None:
        command += ["--snapshot", str(snapshot)]
    return subprocess.run(command, capture_output=True, text=True, check=False, cwd=cwd)


def write_registry(path, sessions=None):
    data = {"sessions": [] if sessions is None else sessions}
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def write_roster(path, state="ACTIVO", entry=None):
    active_entry = {"estado": state} if entry is None else entry
    path.write_text(
        json.dumps({"active_roles": {"orquestador": active_entry}}) + "\n",
        encoding="utf-8",
    )


def session(code="IM-1"):
    return {
        "code": code,
        "role": "builder",
        "slot": "builder-1",
        "threadId": "thread-1",
        "started": "2026-11-08T10:00:00+01:00",
        "status": "ACTIVE",
        "brief": "preserve me",
        "worktree": "tree-1",
    }


@pytest.fixture(autouse=True)
def synthetic_t3_store(tmp_path, monkeypatch):
    """Provide a deterministic read-only T3 fixture for ASENTADA tests.

    Before: registry operations must not consult the user's live state store.
    During: create only the projection tables consumed by ``_t3_settled`` and
        settle the default synthetic ``thread-1`` row.
    After: subprocess and direct-module tests resolve the same isolated store.
    """
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        (
            "thread-1",
            None,
            json.dumps({"settledAt": "2026-11-11T10:00:00+00:00"}),
            "t3",
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db))


def snapshot_entry(thread_id="thread-1", **overrides):
    entry = {
        "threadId": thread_id,
        "settled": True,
        "status": "SETTLED",
        "updatedAt": "2026-11-08T11:00:00+01:00",
        "modelo": "codex",
        "cuenta": "plana",
    }
    entry.update(overrides)
    return entry


def _collision_command(command, apply=False):
    args = [command]
    if command == "alta":
        args += [
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "slot-2",
            "--thread-id",
            "thread-2",
            "--started",
            "now",
            "--status",
            "ACTIVE",
        ]
    elif command == "asiento":
        args += ["--code", "IM-1", "--status", "SETTLED"]
    elif command == "nota":
        args += ["--code", "IM-1", "--nota", "note"]
    else:
        args += ["--snapshot", "SNAPSHOT_PLACEHOLDER"]
    if command == "reconcile" or command in {"alta", "asiento", "nota"}:
        args += ["--by", "collision-test", "--reason", "collision-test"]
    if apply:
        args += ["--apply"]
    return args


@pytest.mark.parametrize("apply", [False, True])
def test_dod_a_registry_ledger_collision_rejected_without_write(tmp_path, apply):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_collision_command("alta", apply),
        ledger=registry,
        auto_roster=apply,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert "--registry=" in result.stderr and "--ledger=" in result.stderr


def test_dod_a_registry_roster_collision_rejected_without_write(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_collision_command("alta", True),
        ledger=tmp_path / "ledger.jsonl",
        roster=registry,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert "--registry=" in result.stderr and "--roster=" in result.stderr


def test_dod_a_ledger_roster_collision_rejected_before_corruption(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "shared.jsonl"
    write_registry(registry)
    ledger.write_bytes(b"roster-before\n")
    registry_before = registry.read_bytes()
    before = ledger.read_bytes()
    result = run_cli(
        registry,
        *_collision_command("alta", True),
        ledger=ledger,
        roster=ledger,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert ledger.read_bytes() == before
    assert registry.read_bytes() == registry_before
    assert "--ledger=" in result.stderr and "--roster=" in result.stderr


@pytest.mark.parametrize("apply", [False, True])
def test_dod_a_registry_snapshot_collision_rejected(tmp_path, apply):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    before = registry.read_bytes()
    args = _collision_command("reconcile", apply)
    args[args.index("SNAPSHOT_PLACEHOLDER")] = str(registry)
    result = run_cli(
        registry,
        *args,
        ledger=tmp_path / "ledger.jsonl",
        snapshot=registry,
        auto_roster=apply,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert "--registry=" in result.stderr and "--snapshot=" in result.stderr


def test_dod_a_ledger_snapshot_collision_rejected_before_corruption(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "shared.jsonl"
    snapshot = ledger
    write_registry(registry)
    snapshot.write_bytes(b"snapshot-before\n")
    registry_before = registry.read_bytes()
    before = snapshot.read_bytes()
    result = run_cli(
        registry,
        *_collision_command("reconcile", True),
        ledger=ledger,
        roster=tmp_path / "roster.json",
        snapshot=snapshot,
    )
    assert result.returncode == 2
    assert snapshot.read_bytes() == before
    assert registry.read_bytes() == registry_before
    assert "--ledger=" in result.stderr and "--snapshot=" in result.stderr


def test_dod_a_roster_snapshot_collision_rejected(tmp_path):
    registry = tmp_path / "registry.json"
    shared = tmp_path / "shared.json"
    write_registry(registry)
    shared.write_bytes(b"shared-before\n")
    registry_before = registry.read_bytes()
    shared_before = shared.read_bytes()
    result = run_cli(
        registry,
        *_collision_command("reconcile", True),
        ledger=tmp_path / "ledger.jsonl",
        roster=shared,
        snapshot=shared,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert "--roster=" in result.stderr and "--snapshot=" in result.stderr
    assert registry.read_bytes() == registry_before
    assert shared.read_bytes() == shared_before


@pytest.mark.parametrize(
    "path_style",
    [
        pytest.param(
            lambda path: str(path).upper(),
            marks=pytest.mark.skipif(
                os.name != "nt",
                reason="equivalencia case-insensitive de rutas es de Windows",
            ),
            id="<lambda>0",
        ),
        lambda path: str(path).replace("\\", "/"),
        lambda path: str(path.parent / "nested" / ".." / path.name),
        lambda path: path.name,
    ],
)
def test_dod_a_equivalent_ledger_roster_paths_rejected(tmp_path, path_style):
    registry = tmp_path / "registry.json"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    ledger = path_style(roster)
    result = run_cli(
        registry,
        *_collision_command("alta", True),
        ledger=ledger,
        roster=roster,
        auto_roster=False,
        cwd=tmp_path,
    )
    assert result.returncode == 2
    assert "--ledger=" in result.stderr and "--roster=" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="casefold de rutas es semantica de Windows")
def test_dod_a_nonexistent_case_variant_ledger_roster_rejected(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "shared.jsonl"
    roster = tmp_path / "SHARED.JSONL"
    write_registry(registry)
    assert not ledger.exists()
    assert not roster.exists()
    result = run_cli(
        registry,
        *_collision_command("alta", True),
        ledger=ledger,
        roster=roster,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert "--ledger=" in result.stderr and "--roster=" in result.stderr


def test_dod_a_registry_hardlink_ledger_collision_rejected(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger-hardlink.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    try:
        os.link(registry, ledger)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks no soportados en este filesystem")
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "hardlink-test",
        "--reason",
        "hardlink-registry",
        "--apply",
        ledger=ledger,
        roster=roster,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert "--registry=" in result.stderr and "--ledger=" in result.stderr
    assert registry.read_bytes() == before


def test_dod_a_roster_hardlink_ledger_collision_rejected(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger-hardlink.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    try:
        os.link(roster, ledger)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks no soportados en este filesystem")
    before = roster.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "hardlink-test",
        "--reason",
        "hardlink-roster",
        "--apply",
        ledger=ledger,
        roster=roster,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert "--ledger=" in result.stderr and "--roster=" in result.stderr
    assert roster.read_bytes() == before


def test_dod_a_distinct_paths_remain_valid(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_collision_command("alta", False),
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0


@pytest.mark.parametrize(
    "extra,kwargs",
    [
        (["--ledger", ""], {}),
        ([], {"roster": Path(".")}),
        (["--ledger", r"\\localhost\missing\ledger.jsonl"], {}),
    ],
)
def test_dod_a_pathological_inputs_have_controlled_result(tmp_path, extra, kwargs):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_collision_command("alta", True),
        *extra,
        ledger=tmp_path / "ledger.jsonl",
        auto_roster=not kwargs,
        **kwargs,
    )
    assert result.returncode in {0, 2, 3, 4, 5, 6}
    assert "Traceback" not in result.stderr


def test_dod_a_path_with_spaces_has_controlled_result(tmp_path):
    registry = tmp_path / "mi registro.json"
    write_registry(registry)
    result = run_cli(
        registry, *_collision_command("alta", False), ledger=tmp_path / "ledger.jsonl"
    )
    assert result.returncode == 0
    assert "Traceback" not in result.stderr


def write_driver(tmp_path, mode):
    body = {
        "slow": """
import os
original_apply = mod._apply_change
def slow_apply(*args, **kwargs):
    real_mutate = args[-1]
    def delayed(data):
        witness_path = os.environ.get("REGISTRY_OPS_TEST_WITNESS")
        if witness_path:
            Path(witness_path).write_text("ready", encoding="utf-8")
        real_mutate(data)
        attempt_path = os.environ.get("REGISTRY_OPS_TEST_SECOND_ATTEMPTED")
        if attempt_path:
            timeout = float(
                os.environ.get("REGISTRY_OPS_TEST_ATTEMPT_TIMEOUT", "60")
            )
            deadline = time.monotonic() + timeout
            while not Path(attempt_path).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            if not Path(attempt_path).exists():
                raise RuntimeError(
                    "el segundo escritor nunca intento el lock (_lock_try) "
                    f"en {timeout}s"
                )
        release_path = os.environ.get("REGISTRY_OPS_TEST_RELEASE")
        if release_path:
            release_timeout = float(
                os.environ.get("REGISTRY_OPS_TEST_RELEASE_TIMEOUT", "60")
            )
            release_deadline = time.monotonic() + release_timeout
            while (
                not Path(release_path).exists()
                and time.monotonic() < release_deadline
            ):
                time.sleep(0.02)
            if not Path(release_path).exists():
                raise RuntimeError(
                    "el test no libero el escritor lento (_RELEASE) "
                    f"en {release_timeout}s"
                )
        time.sleep(0.05)
    return original_apply(*args[:-1], delayed, **kwargs)
mod._apply_change = slow_apply
""",
        "signal_lock_attempt": """
import os
attempt_path = os.environ.get("REGISTRY_OPS_TEST_SECOND_ATTEMPTED")
acquired_path = os.environ.get("REGISTRY_OPS_TEST_SECOND_ACQUIRED")
acquire_delay = float(os.environ.get("REGISTRY_OPS_TEST_ACQUIRE_DELAY", "0") or "0")
real_lock_try = mod._lock_try
attempts = {"n": 0}
def spy_lock_try(handle):
    attempts["n"] += 1
    if attempts["n"] == 1 and attempt_path:
        Path(attempt_path).write_text("attempted", encoding="utf-8")
    if acquire_delay and attempts["n"] > 1:
        time.sleep(acquire_delay)
    real_lock_try(handle)
    if acquired_path:
        Path(acquired_path).write_text("acquired", encoding="utf-8")
mod._lock_try = spy_lock_try
""",
        "ledger_close_fail": """
real_open_ledger = mod._open_ledger
class _CloseFailLedger:
    def __init__(self, real):
        self._real = real
    def __getattr__(self, name):
        return getattr(self._real, name)
    def close(self):
        self._real.close()
        raise OSError("simulado: fallo al cerrar el ledger tras el commit")
mod._open_ledger = lambda path: _CloseFailLedger(real_open_ledger(path))
""",
        "ledger_close_raise": """
import os
real_open_ledger = mod._open_ledger
exc_name = os.environ.get("REGISTRY_OPS_TEST_CLOSE_EXC", "RuntimeError")
message = os.environ.get(
    "REGISTRY_OPS_TEST_CLOSE_MSG", "simulado: cierre del ledger tras el commit"
)
exc_type = {
    "ValueError": ValueError,
    "TypeError": TypeError,
    "RuntimeError": RuntimeError,
}[exc_name]
class _RaiseFailLedger:
    def __init__(self, real):
        self._real = real
    def __getattr__(self, name):
        return getattr(self._real, name)
    def close(self):
        self._real.close()
        if message:
            raise exc_type(message)
        raise exc_type()
mod._open_ledger = lambda path: _RaiseFailLedger(real_open_ledger(path))
""",
        "write_and_ledger_close_fail": """
real_open_ledger = mod._open_ledger
def fail_write(*args, **kwargs):
    raise OSError("simulado: fallo de escritura del registry")
mod._write_registry = fail_write
class _CloseFailLedger:
    def __init__(self, real):
        self._real = real
    def __getattr__(self, name):
        return getattr(self._real, name)
    def close(self):
        self._real.close()
        raise OSError("simulado: fallo al cerrar el ledger pre-commit")
mod._open_ledger = lambda path: _CloseFailLedger(real_open_ledger(path))
""",
        "count_current_value": """
import os
count_path = os.environ.get("REGISTRY_OPS_TEST_CURRENT_VALUE_COUNT")
counter = {"n": 0}
def _trace_call(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "current_value":
        counter["n"] += 1
    return None
real_main = mod.main
def counted_main(argv):
    sys.settrace(_trace_call)
    try:
        return real_main(argv)
    finally:
        sys.settrace(None)
        if count_path:
            Path(count_path).write_text(str(counter["n"]), encoding="utf-8")
mod.main = counted_main
""",
        "ledger_fail": 'mod._append_ledger_handle = lambda *args, **kwargs: (_ for _ in ()).throw(OSError("ledger failure"))',
        "registry_fail": 'mod._write_registry = lambda *args, **kwargs: (_ for _ in ()).throw(OSError("registry failure"))',
        "rotate_fail": 'mod._rotate_backups = lambda *args, **kwargs: (_ for _ in ()).throw(OSError("rotate failure"))',
        "lock_open_fail": """
real_open = Path.open
def spy_open(self, *args, **kwargs):
    if str(self).endswith(".lock"):
        raise OSError(13, "simulado: permiso denegado al abrir el lock")
    return real_open(self, *args, **kwargs)
Path.open = spy_open
""",
        "lock_release_fail": """
import msvcrt
import os
exc_name = os.environ.get("REGISTRY_OPS_TEST_RELEASE_EXC", "OSError")
message = os.environ.get(
    "REGISTRY_OPS_TEST_RELEASE_MSG", "simulado: fallo al liberar el lock"
)
exc_type = {
    "OSError": OSError,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "RuntimeError": RuntimeError,
}[exc_name]
real_locking = msvcrt.locking
def spy_locking(fd, mode, nbytes):
    if mode == msvcrt.LK_UNLCK:
        if not message:
            raise exc_type()
        if exc_name == "OSError":
            raise exc_type(0, message)
        raise exc_type(message)
    return real_locking(fd, mode, nbytes)
msvcrt.locking = spy_locking
""",
        "write_and_lock_release_fail": """
import msvcrt
def fail_write(*args, **kwargs):
    raise OSError("simulado: fallo de escritura del registry")
mod._write_registry = fail_write
real_locking = msvcrt.locking
def spy_locking(fd, mode, nbytes):
    if mode == msvcrt.LK_UNLCK:
        raise OSError(0, "simulado: fallo al liberar el lock")
    return real_locking(fd, mode, nbytes)
msvcrt.locking = spy_locking
""",
    }[mode]
    driver = tmp_path / f"driver_{mode}.py"
    driver.write_text(
        f"""import importlib.util
import sys
import time
from pathlib import Path

source = Path({str(SCRIPT)!r})
spec = importlib.util.spec_from_file_location("registry_ops_driver", source)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
{body}
raise SystemExit(mod.main(sys.argv[1:]))
""",
        encoding="utf-8",
    )
    return driver


def test_alta_dry_run_prints_session_without_writing(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-2",
        "--role",
        "orquestadora",
        "--slot",
        "slot-2",
        "--thread-id",
        "thread-2",
        "--started",
        "now",
        "--status",
        "ACTIVA",
        "--nota",
        "hello",
        "--by",
        "tester",
        "--reason",
        "test",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["code"] == "IM-2"
    assert json.loads(registry.read_text(encoding="utf-8"))["sessions"] == []


def test_alta_apply_writes_optional_fields_backup_and_ledger(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-2",
        "--role",
        "orquestadora",
        "--slot",
        "slot-2",
        "--thread-id",
        "thread-2",
        "--started",
        "now",
        "--status",
        "ACTIVE",
        "--generation",
        "2",
        "--by",
        "tester",
        "--reason",
        "test",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    data = json.loads(registry.read_text(encoding="utf-8"))
    assert data["sessions"][0]["generation"] == "2"
    assert "nota" not in data["sessions"][0]
    assert (
        json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])["detail"]
        == "code=IM-2"
    )
    assert json.loads(
        registry.with_name("registry.json.bak1").read_text(encoding="utf-8")
    ) == {"sessions": []}


def test_alta_rejects_duplicate_code(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-1",
        "--role",
        "orquestadora",
        "--slot",
        "s",
        "--thread-id",
        "t",
        "--started",
        "s",
        "--status",
        "ACTIVE",
        "--by",
        "b",
        "--reason",
        "r",
    )
    assert result.returncode == 4
    assert "sesion duplicada" in result.stderr


def test_alta_claim_persists_identity_and_repeated_consumption_is_explicit(
    tmp_path,
):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry)
    args = [
        "alta",
        "--code",
        "IM-CLAIM-1",
        "--role",
        "orquestadora",
        "--slot",
        "slot-claim",
        "--thread-id",
        "thread-claim-1",
        "--started",
        "2026-12-16T10:00:00+00:00",
        "--status",
        "ACTIVA",
        "--ticket",
        "WOT-2026-387c",
        "--generation",
        "7",
        "--by",
        "test",
        "--reason",
        "claim",
        "--apply",
    ]

    first = run_cli(registry, *args, ledger=ledger)
    second = run_cli(registry, *args, ledger=ledger)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 4
    assert "claim ya consumido" in second.stderr
    sessions = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    assert len(sessions) == 1
    assert {
        key: sessions[0][key] for key in ("ticket", "role", "threadId", "generation")
    } == {
        "ticket": "WOT-2026-387c",
        "role": "orquestadora",
        "threadId": "thread-claim-1",
        "generation": "7",
    }


def test_alta_rejects_repeated_thread_id_with_distinct_claim_identity(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry)
    common = [
        "alta",
        "--role",
        "orquestadora",
        "--slot",
        "slot-thread-claim",
        "--thread-id",
        "thread-reused-claim",
        "--started",
        "2026-12-16T10:00:00+00:00",
        "--status",
        "ACTIVA",
        "--generation",
        "1",
        "--by",
        "test",
        "--reason",
        "thread-claim",
        "--apply",
    ]

    first = run_cli(
        registry,
        *common,
        "--code",
        "IM-THREAD-CLAIM-A",
        "--ticket",
        "WOT-2026-387c",
        ledger=ledger,
    )
    second = run_cli(
        registry,
        *common,
        "--code",
        "IM-THREAD-CLAIM-B",
        "--ticket",
        "WOT-2026-388c",
        ledger=ledger,
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 4
    assert "claim ya consumido" in second.stderr
    assert "threadId=thread-reused-claim" in second.stderr


def test_alta_rejects_incompatible_active_ticket_role_claim(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session("IM-CLAIM-OLD"),
                "role": "orquestadora",
                "ticket": "WOT-2026-387c",
                "generation": "1",
                "status": "ACTIVA",
            }
        ],
    )
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-CLAIM-NEW",
        "--role",
        "orquestadora",
        "--slot",
        "slot-claim-new",
        "--thread-id",
        "thread-claim-new",
        "--started",
        "2026-12-16T10:00:00+00:00",
        "--status",
        "ACTIVA",
        "--ticket",
        "WOT-2026-387c",
        "--generation",
        "2",
        "--by",
        "test",
        "--reason",
        "claim-conflict",
    )

    assert result.returncode == 4
    assert "claim activo incompatible" in result.stderr
    assert len(json.loads(registry.read_text(encoding="utf-8"))["sessions"]) == 1


def test_alta_expired_claim_releases_at_exact_clock_boundary_without_erasing_evidence(
    tmp_path, monkeypatch
):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(
        registry,
        [
            {
                **session("IM-CLAIM-EXPIRED"),
                "role": "orquestadora",
                "ticket": "WOT-2026-387c",
                "generation": "1",
                "claim_expires_at": "2026-12-16T10:00:00+00:00",
                "status": "ACTIVA",
            }
        ],
    )
    roster = tmp_path / "roster.json"
    write_roster(roster)
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE,
        "_now",
        lambda: "2026-12-16T10:00:00+00:00",
    )
    result = _REGISTRY_OPS_MODULE.main(
        [
            "alta",
            "--code",
            "IM-CLAIM-NEW",
            "--role",
            "orquestadora",
            "--slot",
            "slot-claim-new",
            "--thread-id",
            "thread-claim-new",
            "--started",
            "2026-12-16T10:00:00+00:00",
            "--status",
            "ACTIVA",
            "--ticket",
            "WOT-2026-387c",
            "--generation",
            "2",
            "--by",
            "test",
            "--reason",
            "claim-expired",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ]
    )

    assert result == 0
    sessions = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    assert [item["code"] for item in sessions] == [
        "IM-CLAIM-EXPIRED",
        "IM-CLAIM-NEW",
    ]
    assert sessions[0]["claim_expires_at"] == "2026-12-16T10:00:00+00:00"


def test_registry_rejects_duplicate_active_ticket_role_claim_clearly(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session("IM-CLAIM-1"),
                "role": "orquestadora",
                "ticket": "WOT-2026-387c",
                "generation": "1",
                "status": "ACTIVA",
            },
            {
                **session("IM-CLAIM-2"),
                "role": "orquestadora",
                "threadId": "thread-claim-2",
                "ticket": "WOT-2026-387c",
                "generation": "2",
                "status": "ACTIVA",
            },
        ],
    )
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-CLAIM-1",
        "--nota",
        "no debe escribir",
        "--by",
        "test",
        "--reason",
        "duplicate-claim",
    )

    assert result.returncode == 2
    assert "ticket/rol duplicado" in result.stderr


def test_alta_roster_gate_runs_inside_registry_lock(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    events = []

    class TrackingLock:
        def __init__(self, path):
            self.path = path
            self.committed = False

        def __enter__(self):
            events.append("lock-enter")
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            events.append("lock-exit")
            return None

    def gate(_roster):
        assert events == ["lock-enter"]
        events.append("gate")

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_RegistryLock", TrackingLock)
    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_check_roster_gate", gate)
    result = _REGISTRY_OPS_MODULE.main(
        [
            "alta",
            "--code",
            "IM-CLAIM-LOCK",
            "--role",
            "orquestadora",
            "--slot",
            "slot-claim-lock",
            "--thread-id",
            "thread-claim-lock",
            "--started",
            "2026-12-16T10:00:00+00:00",
            "--status",
            "ACTIVA",
            "--ticket",
            "WOT-2026-387c",
            "--generation",
            "1",
            "--by",
            "test",
            "--reason",
            "lock-order",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ]
    )

    assert result == 0
    assert events == ["lock-enter", "gate", "lock-exit"]


def test_asiento_dry_run_changes_only_transition_fields(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["cambios"] == {"status": ["ACTIVE", "SETTLED"]}


def test_asiento_apply_preserves_brief_and_updates_fields(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--worktree",
        "tree-2",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
    )
    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert updated["status"] == "SETTLED"
    assert updated["worktree"] == "tree-2"
    assert updated["brief"] == "preserve me"


_EVIDENCIA_OCIOSO_FIELDS = (
    "listo_at",
    "p28_closed_at",
    "j5_drained_at",
    "disparador_integracion",
    "disparador_cumplido_at",
)


@pytest.mark.parametrize("field", _EVIDENCIA_OCIOSO_FIELDS)
def test_asiento_evidencia_fecha_no_iso_rechaza_sin_mutar_registry(tmp_path, field):
    """h-01: una fecha no ISO se rechaza antes de escribir el registry."""
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    payload = json.dumps({"date": "ayer", "fuente": "builder"})

    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--" + field.replace("_", "-"),
        payload,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        cwd=ROOT,
    )

    assert result.returncode == _REGISTRY_OPS_MODULE.RC_INVALID
    assert ".date" in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize("field", _EVIDENCIA_OCIOSO_FIELDS)
def test_asiento_evidencia_fecha_offset_no_utc_rechaza_sin_mutar_registry(
    tmp_path, field
):
    """O1 (lentes BA256/BA273): el consumidor (_hueco_ocioso_clock) solo
    acepta offset UTC; el escritor debe rechazar cualquier otro offset en
    vez de persistir una evidencia que el detector descartaria en silencio.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    payload = json.dumps({"date": "2026-12-15T10:00:00+02:00", "fuente": "builder"})

    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--" + field.replace("_", "-"),
        payload,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        cwd=ROOT,
    )

    assert result.returncode == _REGISTRY_OPS_MODULE.RC_INVALID
    assert ".date" in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize("field", _EVIDENCIA_OCIOSO_FIELDS)
def test_asiento_evidencia_fuente_faltante_rc2_sin_mutar_registry(tmp_path, field):
    """h-09: una fuente ausente se rechaza con rc 2 sin escribir el registry."""
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    payload = json.dumps({"date": "2026-12-15T10:00:00+00:00"})

    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--" + field.replace("_", "-"),
        payload,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        cwd=ROOT,
    )

    assert result.returncode == _REGISTRY_OPS_MODULE.RC_INVALID
    assert registry.read_bytes() == before


def test_asiento_j5_drained_at_es_independiente(tmp_path):
    """h-06 parcial: j5_drained_at puede asentarse sin las otras evidencias."""
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    payload = {
        "date": "2026-12-15T10:00:00+00:00",
        "fuente": "builder",
    }

    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--j5-drained-at",
        json.dumps(payload),
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        cwd=ROOT,
    )

    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert updated["j5_drained_at"] == payload
    assert "listo_at" not in updated
    assert "p28_closed_at" not in updated


@pytest.mark.parametrize("command", ["asiento", "nota"])
def test_existing_code_is_required(command, tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = [command, "--code", "MISSING", "--by", "b", "--reason", "r"]
    if command == "asiento":
        args += ["--status", "ACTIVE"]
    else:
        args += ["--nota", "x"]
    result = run_cli(registry, *args)
    assert result.returncode == 4
    assert "sesion no encontrada" in result.stderr


def test_asiento_requires_a_mutable_field(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry, "asiento", "--code", "IM-1", "--by", "b", "--reason", "r"
    )
    assert result.returncode == 2
    assert "sin campos" in result.stderr


@pytest.mark.parametrize(
    "nota_args", [("--nota", "new"), ("--started-nota", "started")]
)
def test_nota_replace_and_append_preserve_unrelated_fields(tmp_path, nota_args):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        *nota_args,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
    )
    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert updated["brief"] == "preserve me"
    assert (
        updated["nota" if nota_args[0] == "--nota" else "started_nota"] == nota_args[1]
    )


def test_nota_append_uses_literal_separator(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item["nota"] = "old"
    write_registry(registry, [item])
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "new",
        "--append",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
    )
    assert result.returncode == 0
    assert (
        json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]["nota"]
        == "old | new"
    )


def test_started_nota_append_uses_literal_separator(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item["started_nota"] = "old"
    write_registry(registry, [item])
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--started-nota",
        "new",
        "--append",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
    )
    assert result.returncode == 0
    assert (
        json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]["started_nota"]
        == "old | new"
    )


def test_nota_dry_run_existing_code_prints_plan_without_writing(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item["nota"] = "old"
    write_registry(registry, [item])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "new",
        "--by",
        "b",
        "--reason",
        "r",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "code": "IM-1",
        "campo": "nota",
        "valor_viejo": "old",
        "valor_nuevo": "new",
    }
    assert registry.read_bytes() == before


@pytest.mark.parametrize(
    "extra",
    [[], ["--nota", "x", "--started-nota", "y"]],
)
def test_nota_requires_exactly_one_note_field(tmp_path, extra):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry, "nota", "--code", "IM-1", *extra, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 2


@pytest.mark.parametrize(
    "contents",
    [
        {},
        {"sessions": {}},
        {"sessions": [{"role": "builder"}]},
        {"sessions": [123]},
        b"{truncated",
    ],
)
def test_invalid_registry_forms_return_schema_error(tmp_path, contents):
    registry = tmp_path / "registry.json"
    if isinstance(contents, bytes):
        registry.write_bytes(contents)
    else:
        registry.write_text(json.dumps(contents), encoding="utf-8")
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-2",
        "--role",
        "orquestadora",
        "--slot",
        "s",
        "--thread-id",
        "t",
        "--started",
        "s",
        "--status",
        "ACTIVE",
        "--by",
        "b",
        "--reason",
        "r",
    )
    assert result.returncode == 2


def test_backup_rotation_and_ledger_newline_guard(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry, [session()])
    ledger.write_text('{"prior": true}', encoding="utf-8")
    for status in ("ONE", "TWO", "THREE"):
        result = run_cli(
            registry,
            "asiento",
            "--code",
            "IM-1",
            "--status",
            status,
            "--by",
            "b",
            "--reason",
            "r",
            "--apply",
            ledger=ledger,
        )
        assert result.returncode == 0
    assert (
        json.loads(registry.with_name("registry.json.bak1").read_text())["sessions"][0][
            "status"
        ]
        == "TWO"
    )
    assert (
        json.loads(registry.with_name("registry.json.bak2").read_text())["sessions"][0][
            "status"
        ]
        == "ONE"
    )
    assert (
        json.loads(registry.with_name("registry.json.bak3").read_text())["sessions"][0][
            "status"
        ]
        == "ACTIVE"
    )
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert all(json.loads(line) for line in lines)


def test_apply_returns_lock_error_when_lock_is_held(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    module = __import__("importlib.util").util.spec_from_file_location(
        "registry_ops", SCRIPT
    )
    loaded = __import__("importlib.util").util.module_from_spec(module)
    module.loader.exec_module(loaded)
    lock = loaded._RegistryLock(registry.with_name("registry.json.lock"))
    with lock:
        result = run_cli(
            registry,
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "b",
            "--reason",
            "r",
            "--apply",
        )
    assert result.returncode == 5
    assert "bloqueo" in result.stderr


def test_dod_c_two_real_registry_ops_writers_keep_both_updates(tmp_path):
    for iteration in range(5):
        work = tmp_path / f"concurrent_{iteration}"
        work.mkdir()
        registry = work / "registry.json"
        ledger = work / "ledger.jsonl"
        roster = work / "roster.json"
        first = session("IM-1")
        second = session("IM-2")
        second["threadId"] = "thread-2"
        write_registry(registry, [first, second])
        write_roster(roster)
        slow = write_driver(work, "slow")
        normal = write_driver(work, "signal_lock_attempt")
        witness = work / "slow.ready"
        attempted = work / "second.attempted"
        acquired = work / "second.acquired"
        common = [
            "asiento",
            "--status",
            "SETTLED",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ]
        slow_env = os.environ.copy()
        slow_env["REGISTRY_OPS_TEST_WITNESS"] = str(witness)
        slow_env["REGISTRY_OPS_TEST_SECOND_ATTEMPTED"] = str(attempted)
        slow_process = subprocess.Popen(
            [
                sys.executable,
                str(slow),
                *common[:1],
                "--code",
                "IM-1",
                *common[1:],
                "--by",
                "slow",
                "--reason",
                f"slow-{iteration}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=slow_env,
        )
        try:
            hasta(witness.exists, vivo=slow_process)
        except AssertionError:
            slow_process.terminate()
            slow_result = slow_process.communicate()
            pytest.fail(
                f"slow writer did not create witness within {TOPE_COLGADO_S:g}s: {slow_result}"
            )
        normal_process = subprocess.Popen(
            [
                sys.executable,
                str(normal),
                *common[:1],
                "--code",
                "IM-2",
                *common[1:],
                "--by",
                "normal",
                "--reason",
                f"normal-{iteration}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **os.environ,
                "REGISTRY_OPS_TEST_SECOND_ATTEMPTED": str(attempted),
                "REGISTRY_OPS_TEST_SECOND_ACQUIRED": str(acquired),
            },
        )
        try:
            slow_result = slow_process.communicate(timeout=TOPE_COLGADO_S)
            normal_result = normal_process.communicate(timeout=TOPE_COLGADO_S)
        except subprocess.TimeoutExpired as exc:
            slow_process.terminate()
            normal_process.terminate()
            slow_process.communicate()
            normal_process.communicate()
            pytest.fail(
                f"escritores concurrentes excedieron {TOPE_COLGADO_S:g}s: {exc}"
            )
        assert slow_process.returncode == 0, slow_result
        assert normal_process.returncode == 0, normal_result
        assert attempted.exists()
        assert acquired.exists()
        final = json.loads(registry.read_text(encoding="utf-8"))
        assert {item["status"] for item in final["sessions"]} == {"SETTLED"}, (
            f"e-06 dod_c: {final['sessions']!r}"
        )
        rows = [
            json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
        ]
        assert len(rows) == 2
        assert {
            (row["change"], row["by"], row["reason"], row["detail"]) for row in rows
        } == {
            ("asiento", "slow", f"slow-{iteration}", "code=IM-1 campos=['status']"),
            ("asiento", "normal", f"normal-{iteration}", "code=IM-2 campos=['status']"),
        }


def test_write_ahead_ledger_failure_leaves_registry_unchanged(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    write_roster(roster)
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "ledger_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "nota",
            "--code",
            "IM-1",
            "--nota",
            "fail",
            "--by",
            "write-ahead",
            "--reason",
            "ledger-error",
            "--registry",
            str(registry),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not registry.with_name("registry.json.bak1").exists()


def test_write_registry_fsync_precedes_replace(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    spec = importlib.util.spec_from_file_location("registry_ops_fsync", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    captured = []
    real_fsync = module.os.fsync

    def spy_fsync(fd):
        captured.append(registry.read_bytes())
        return real_fsync(fd)

    monkeypatch.setattr(module.os, "fsync", spy_fsync)
    result = module.main(
        [
            "alta",
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "slot-2",
            "--thread-id",
            "thread-2",
            "--started",
            "now",
            "--status",
            "ACTIVE",
            "--by",
            "fsync-test",
            "--reason",
            "fsync-test",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ]
    )
    assert result == 0
    assert captured == [before]
    assert registry.read_bytes() != before


def test_write_registry_fsync_failure_cleans_tmp(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    spec = importlib.util.spec_from_file_location("registry_ops_fsync_failure", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def failing_fsync(fd):
        raise OSError("fsync simulado: fallo tras escribir el tmp")

    monkeypatch.setattr(module.os, "fsync", failing_fsync)
    result = module.main(
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "fsync-failure-test",
            "--reason",
            "fsync-failure-test",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ]
    )
    assert result == 2
    assert registry.read_bytes() == before
    assert not registry.with_name("registry.json.tmp").exists()


def test_os_fsync_is_restored_after_fsync_tests():
    assert os.fsync is _REAL_OS_FSYNC


def test_write_ahead_registry_failure_leaves_audit_row(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    roster = tmp_path / "roster.json"
    write_roster(roster)
    driver = write_driver(tmp_path, "registry_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "nota",
            "--code",
            "IM-1",
            "--nota",
            "fail",
            "--by",
            "write-ahead",
            "--reason",
            "registry-error",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert row["change"] == "nota"
    assert row["by"] == "write-ahead"
    assert row["reason"] == "registry-error"
    assert row["detail"] == "code=IM-1 campo=nota modo=replace"
    assert registry.with_name("registry.json.bak1").read_bytes() == before


def test_rotate_failure_leaves_write_ahead_row_and_old_registry(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    roster_before = roster.read_bytes()
    ledger.write_bytes(b"")
    backup = registry.with_name("registry.json.bak1")
    backup.write_bytes(b"previous-backup")
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "rotate_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "rotate-test",
            "--reason",
            "rotate-error",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "rotate failure" in result.stderr
    assert registry.read_bytes() == before
    assert roster.read_bytes() == roster_before
    assert backup.read_bytes() == b"previous-backup"
    assert sorted(p.name for p in tmp_path.glob("registry.json.bak*")) == [
        "registry.json.bak1"
    ]
    rows = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["reason"] == "rotate-error"
    assert row["detail"] == "code=IM-1 campos=['status']"
    datetime.fromisoformat(row["ts"])
    assert row["change"] == "asiento"
    assert row["by"] == "rotate-test"


def test_lock_open_failure_leaves_inputs_untouched(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    ledger.write_bytes(b"ledger-before\n")
    paths = (registry, ledger, roster)
    before = {path: path.read_bytes() for path in paths}
    driver = write_driver(tmp_path, "lock_open_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "lock-test",
            "--reason",
            "lock-open-error",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 5
    assert "bloqueo no disponible" in result.stderr
    assert {path: path.read_bytes() for path in paths} == before
    assert list(tmp_path.glob("registry.json.bak*")) == []


@pytest.mark.skipif(os.name != "nt", reason="driver lock_release_fail importa msvcrt")
def test_lock_release_failure_reports_error_after_successful_mutation(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    roster_before = roster.read_bytes()
    ledger.write_bytes(b"")
    before = registry.read_bytes()
    backup = registry.with_name("registry.json.bak1")
    driver = write_driver(tmp_path, "lock_release_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "lock-test",
            "--reason",
            "lock-release-error",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 6
    assert "simulado: fallo al liberar el lock" in result.stderr
    assert "SE APLICO" in result.stderr
    assert "fallo la liberacion del lock" in result.stderr
    assert registry.read_bytes() != before
    assert roster.read_bytes() == roster_before
    expected = json.loads(before)
    expected["sessions"][0]["status"] = "SETTLED"
    final = json.loads(registry.read_text(encoding="utf-8"))
    actualizado = final.pop("actualizado")
    datetime.fromisoformat(actualizado)
    assert final == expected
    assert backup.read_bytes() == before
    assert sorted(p.name for p in tmp_path.glob("registry.json.bak*")) == [
        "registry.json.bak1"
    ]
    rows = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["reason"] == "lock-release-error"
    assert row["detail"] == "code=IM-1 campos=['status']"
    datetime.fromisoformat(row["ts"])
    assert row["change"] == "asiento"
    assert row["by"] == "lock-test"


@pytest.mark.skipif(os.name != "nt", reason="driver lock_release_fail importa msvcrt")
def test_release_failure_before_mutation_keeps_current_rc(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    roster_before = roster.read_bytes()
    ledger.write_bytes(b"")
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "write_and_lock_release_fail")
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "lock-test",
            "--reason",
            "write-then-release-fail",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "simulado: fallo de escritura del registry" in result.stderr
    assert "simulado: fallo al liberar el lock" not in result.stderr
    assert "SE APLICO" not in result.stderr
    assert registry.read_bytes() == before
    assert roster.read_bytes() == roster_before


@pytest.mark.parametrize(
    "command_args",
    [
        [
            "alta",
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "slot-2",
            "--thread-id",
            "thread-2",
            "--started",
            "now",
            "--status",
            "ACTIVE",
        ],
        ["asiento", "--code", "IM-1", "--status", "SETTLED"],
        ["nota", "--code", "IM-1", "--nota", "blocked"],
        ["reconcile", "--snapshot", "snapshot.json"],
    ],
)
def test_apply_gate_blocks_all_subcommands(tmp_path, command_args):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    write_roster(roster, "PENDIENTE_ACK")
    if "snapshot.json" in command_args:
        snapshot = tmp_path / "snapshot.json"
        snapshot.write_text("[]", encoding="utf-8")
        command_args = [
            str(snapshot) if value == "snapshot.json" else value
            for value in command_args
        ]
    result = run_cli(
        registry,
        *command_args,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 3
    assert "PENDIENTE_ACK" in result.stderr


def test_gate_blocks_saliente_muerto_and_roster_invalid(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    write_roster(roster, "SALIENTE_MUERTO")
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 3
    roster.write_text("{truncated", encoding="utf-8")
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 2
    assert "roster ilegible" in result.stderr


def test_roster_missing_estado_uses_activo_fallback(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    write_roster(roster, entry={"status": "PENDIENTE_ACK"})
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 0


@pytest.mark.parametrize(
    "entry, expected",
    [
        ({"estado": "ACTIVO", "status": "PENDIENTE_ACK"}, 0),
        ({"estado": "PENDIENTE_ACK", "status": "ACTIVO"}, 3),
    ],
)
def test_gate_reads_estado_not_legacy_status(tmp_path, entry, expected):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    write_roster(roster, entry=entry)
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        roster=roster,
    )
    assert result.returncode == expected


def test_gate_failure_leaves_registry_backups_and_ledger_untouched(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    bak1 = registry.with_name("registry.json.bak1")
    bak1.write_bytes(b"old backup")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(b"old ledger\n")
    before_registry = registry.read_bytes()
    before_bak = bak1.read_bytes()
    before_ledger = ledger.read_bytes()
    roster = tmp_path / "roster.json"
    write_roster(roster, "PENDIENTE_ACK")
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "blocked",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        ledger=ledger,
        roster=roster,
    )
    assert result.returncode == 3
    assert registry.read_bytes() == before_registry
    assert bak1.read_bytes() == before_bak
    assert ledger.read_bytes() == before_ledger


def test_apply_requires_roster(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "x",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        auto_roster=False,
    )
    assert result.returncode == 2
    assert result.stderr.strip() == "registry_ops: --apply requiere --roster"


def test_ledger_directory_fails_before_registry_or_backup(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    ledger_dir = tmp_path / "ledger-dir"
    ledger_dir.mkdir()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
        ledger=ledger_dir,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not registry.with_name("registry.json.bak1").exists()


def test_reconcile_empty_snapshot_has_no_changes(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("[]", encoding="utf-8")
    result = run_cli(
        registry, "reconcile", "--snapshot", snapshot, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "actualizaciones": [],
        "snapshot_sin_match": [],
        "registry_sin_actualizar": ["IM-1"],
    }


@pytest.mark.parametrize(
    "snapshot_data",
    [
        [{"threadId": "thread-1"}],
        {"threadId": "thread-1"},
        {},
        [snapshot_entry(), snapshot_entry()],
        b"{truncated",
    ],
)
def test_reconcile_rejects_invalid_snapshot_forms(tmp_path, snapshot_data):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    if isinstance(snapshot_data, bytes):
        snapshot.write_bytes(snapshot_data)
    else:
        snapshot.write_text(json.dumps(snapshot_data), encoding="utf-8")
    result = run_cli(
        registry, "reconcile", "--snapshot", snapshot, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 2


@pytest.mark.parametrize(
    "missing_field", ("threadId", "settled", "status", "updatedAt", "modelo", "cuenta")
)
def test_reconcile_rejects_each_missing_required_snapshot_field(
    tmp_path, missing_field
):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    entry = snapshot_entry()
    del entry[missing_field]
    snapshot.write_text(json.dumps([entry]), encoding="utf-8")
    result = run_cli(
        registry, "reconcile", "--snapshot", snapshot, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 2


def test_reconcile_lists_unmatched_entries_without_creating_sessions(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry("unknown")]), encoding="utf-8")
    result = run_cli(
        registry, "reconcile", "--snapshot", snapshot, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 0
    plan = json.loads(result.stdout)
    assert plan["snapshot_sin_match"] == ["unknown"]
    assert plan["registry_sin_actualizar"] == ["IM-1"]
    assert json.loads(registry.read_text(encoding="utf-8"))["sessions"] == [session()]


def test_reconcile_apply_preserves_status_and_writes_t3_overlay(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item.update(
        {
            "slot": "slot-real",
            "nota": "nota-real",
            "started_nota": "started-nota-real",
            "supersedes": "IM-0",
            "reporta_a": "OR-1",
            "brief": "brief-real",
            "generation": 7,
            "launched_by": "launcher-real",
            "worktree": "worktree-real",
            "campo_no_documentado": "keep",
        }
    )
    original_keys = set(item)
    registry.write_text(
        json.dumps(
            {
                "cadena_consulta": "cadena-real",
                "protocolo": "protocolo-real",
                "autoridad": "autoridad-real",
                "sessions": [item],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry(extra="ignored")]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "b",
        "--reason",
        "r",
        "--apply",
    )
    assert result.returncode == 0
    updated_data = json.loads(registry.read_text(encoding="utf-8"))
    updated = updated_data["sessions"][0]
    assert updated["status"] == "ACTIVE"
    assert {field: updated[T3_OVERLAY_FIELDS[field]] for field in RECONCILE_FIELDS} == {
        "settled": True,
        "status": "SETTLED",
        "updatedAt": "2026-11-08T11:00:00+01:00",
        "modelo": "codex",
        "cuenta": "plana",
    }
    assert updated["campo_no_documentado"] == "keep"
    assert {
        field: updated[field]
        for field in (
            "slot",
            "nota",
            "started_nota",
            "supersedes",
            "reporta_a",
            "brief",
            "generation",
            "launched_by",
            "worktree",
        )
    } == {
        "slot": "slot-real",
        "nota": "nota-real",
        "started_nota": "started-nota-real",
        "supersedes": "IM-0",
        "reporta_a": "OR-1",
        "brief": "brief-real",
        "generation": 7,
        "launched_by": "launcher-real",
        "worktree": "worktree-real",
    }
    assert updated_data["cadena_consulta"] == "cadena-real"
    assert updated_data["protocolo"] == "protocolo-real"
    assert updated_data["autoridad"] == "autoridad-real"
    assert "extra" not in updated
    assert not {"settled", "updatedAt", "modelo", "cuenta"} & set(updated)
    assert set(updated) == original_keys | {
        T3_OVERLAY_FIELDS[field] for field in RECONCILE_FIELDS
    }


def test_reconcile_apply_preserves_exact_annotated_status_and_writes_overlay(tmp_path):
    registry = tmp_path / "registry.json"
    literal_status = (
        "SETTLED (hilo completed y asentado 2026-10-27T08:43:42Z, "
        "medido con t3_thread_list el 2026-10-29; antes: ACTIVA)"
    )
    item = session()
    item["status"] = literal_status
    original_keys = set(item)
    write_registry(registry, [item])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t1",
        "--reason",
        "overlay",
        "--apply",
    )
    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert updated["status"] == literal_status
    assert updated[T3_OVERLAY_FIELDS["status"]] == "SETTLED"
    assert updated[T3_OVERLAY_FIELDS["settled"]] is True
    assert updated[T3_OVERLAY_FIELDS["updatedAt"]] == "2026-11-08T11:00:00+01:00"
    assert updated[T3_OVERLAY_FIELDS["modelo"]] == "codex"
    assert updated[T3_OVERLAY_FIELDS["cuenta"]] == "plana"
    assert not {"settled", "updatedAt", "modelo", "cuenta"} & set(updated)
    assert set(updated) == original_keys | {
        T3_OVERLAY_FIELDS[field] for field in RECONCILE_FIELDS
    }


def test_reconcile_status_discrepancy_is_reported_and_status_same_is_zero(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item["status"] = (
        "SETTLED (hilo completed y asentado 2026-10-27T08:43:42Z, "
        "medido con t3_thread_list el 2026-10-29; antes: ACTIVA)"
    )
    write_registry(registry, [item])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t2",
        "--reason",
        "status",
    )
    assert result.returncode == 0
    plan = json.loads(result.stdout)
    assert plan["actualizaciones"][0]["cambios"]["status"] == [
        item["status"],
        "SETTLED",
    ]
    ledger = tmp_path / "ledger.jsonl"
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t2",
        "--reason",
        "status",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    assert (
        "status_discrepancias=1"
        in json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["detail"]
    )

    same_registry = tmp_path / "same-registry.json"
    same_item = session()
    same_item["status"] = "completed"
    write_registry(same_registry, [same_item])
    same_snapshot = tmp_path / "same-snapshot.json"
    same_snapshot.write_text(
        json.dumps([snapshot_entry(status="completed", modelo="other")]),
        encoding="utf-8",
    )
    same_ledger = tmp_path / "same-ledger.jsonl"
    result = run_cli(
        same_registry,
        "reconcile",
        "--snapshot",
        same_snapshot,
        "--by",
        "t2",
        "--reason",
        "same-status",
        "--apply",
        ledger=same_ledger,
    )
    assert result.returncode == 0
    assert (
        "status_discrepancias=0"
        in json.loads(same_ledger.read_text(encoding="utf-8").splitlines()[-1])[
            "detail"
        ]
    )


def test_reconcile_apply_preserves_rotator_activa_status(tmp_path):
    roster_module_spec = importlib.util.spec_from_file_location(
        "roster_matches_acting_thread_registry_ops_test",
        ROOT / "scripts" / "check_roster_matches_acting_thread.py",
    )
    roster_module = importlib.util.module_from_spec(roster_module_spec)
    roster_module_spec.loader.exec_module(roster_module)
    registry = tmp_path / "registry.json"
    item = session()
    item["status"] = "ACTIVA (PENDIENTE_ACK)"
    write_registry(registry, [item])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps([snapshot_entry(status="running")]), encoding="utf-8"
    )
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t4",
        "--reason",
        "rotator",
        "--apply",
    )
    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert roster_module._RE_ACTIVA_PREFIX.match(updated["status"])
    assert updated["t3_status"] == "running"


def test_reconcile_plan_converges_after_apply(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t5",
        "--reason",
        "converge",
        "--apply",
    )
    assert result.returncode == 0

    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t5",
        "--reason",
        "converge",
    )
    assert result.returncode == 0
    plan = json.loads(result.stdout)
    assert len(plan["actualizaciones"]) == 1
    assert set(plan["actualizaciones"][0]["cambios"]) == {"status"}
    assert plan["actualizaciones"][0]["cambios"]["status"] == [
        "ACTIVE",
        "SETTLED",
    ]

    ledger = tmp_path / "ledger.jsonl"
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t5",
        "--reason",
        "converge",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert "status_discrepancias=1" in row["detail"]


def test_reconcile_plan_shows_only_the_changed_overlay_field(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item["status"] = "SETTLED"
    write_registry(registry, [item])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps([snapshot_entry(status="SETTLED")]), encoding="utf-8"
    )
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "t6",
        "--reason",
        "overlay",
        "--apply",
    )
    assert result.returncode == 0

    changed_snapshot = tmp_path / "changed-snapshot.json"
    changed_snapshot.write_text(
        json.dumps([snapshot_entry(status="SETTLED", modelo="sol")]),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        changed_snapshot,
        "--by",
        "t6",
        "--reason",
        "overlay",
    )
    assert result.returncode == 0
    plan = json.loads(result.stdout)
    assert set(plan["actualizaciones"][0]["cambios"]) == {"modelo"}
    assert plan["actualizaciones"][0]["cambios"]["modelo"] == ["codex", "sol"]


def test_g4_roster_private_string_is_ignored_on_apply(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    roster.write_text(
        json.dumps(
            {
                "active_roles": {
                    "_schema_note": "texto",
                    "orquestador": {"estado": "ACTIVO"},
                }
            }
        ),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "g4",
        "--reason",
        "private-active",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 0


def test_g4_roster_private_string_does_not_bypass_gate(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    roster.write_text(
        json.dumps(
            {
                "active_roles": {
                    "_algo": "texto",
                    "orquestador": {"estado": "PENDIENTE_ACK"},
                }
            }
        ),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "g4",
        "--reason",
        "private-pending",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 3


def test_l3_ledger_alta_contains_exact_audit_fields(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-2",
        "--role",
        "orquestadora",
        "--slot",
        "slot-2",
        "--thread-id",
        "thread-2",
        "--started",
        "now",
        "--status",
        "ACTIVE",
        "--by",
        "ledger-alta",
        "--reason",
        "audit-alta",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["change"] == "alta"
    assert row["by"] == "ledger-alta"
    assert row["reason"] == "audit-alta"
    assert row["detail"] == "code=IM-2"


def test_l3_ledger_asiento_contains_exact_audit_fields(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "ledger-asiento",
        "--reason",
        "audit-asiento",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["change"] == "asiento"
    assert row["by"] == "ledger-asiento"
    assert row["reason"] == "audit-asiento"
    assert row["detail"] == "code=IM-1 campos=['status']"


def test_l3_ledger_nota_contains_exact_audit_fields(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "note",
        "--by",
        "ledger-nota",
        "--reason",
        "audit-nota",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["change"] == "nota"
    assert row["by"] == "ledger-nota"
    assert row["reason"] == "audit-nota"
    assert row["detail"] == "code=IM-1 campo=nota modo=replace"


def test_l3_ledger_reconcile_contains_exact_audit_fields(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    snapshot = tmp_path / "snapshot.json"
    write_registry(registry, [session()])
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "ledger-reconcile",
        "--reason",
        "audit-reconcile",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert set(row) == {"ts", "by", "change", "detail", "reason"}
    assert row["change"] == "reconcile"
    assert row["by"] == "ledger-reconcile"
    assert row["reason"] == "audit-reconcile"
    assert row["detail"] == (
        f"actualizadas=1 snapshot={snapshot} sin_match=0 sin_actualizar=0 "
        "status_discrepancias=1"
    )


def test_r1_r2_d1_d6_reconcile_preserves_unmatched_sessions_and_detail(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    snapshot = tmp_path / "snapshot.json"
    first = session("IM-1")
    second = session("IM-2")
    second["threadId"] = "thread-2"
    second["campo_no_documentado"] = "unchanged"
    write_registry(registry, [first, second])
    before_second = dict(second)
    snapshot.write_text(
        json.dumps([snapshot_entry("thread-1"), snapshot_entry("thread-huerfano")]),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "r1r2",
        "--reason",
        "d1d6",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0
    updated = json.loads(registry.read_text(encoding="utf-8"))
    assert len(updated["sessions"]) == 2
    assert all(
        item.get("threadId") != "thread-huerfano" for item in updated["sessions"]
    )
    assert (
        next(item for item in updated["sessions"] if item["code"] == "IM-2")
        == before_second
    )
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert (
        row["detail"]
        == f"actualizadas=1 snapshot={snapshot} sin_match=1 sin_actualizar=1 "
        "status_discrepancias=1"
    )


def test_e2_default_ledger_is_next_to_registry(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    cwd_ledger = ROOT / "registry_changes.jsonl"
    before_cwd_ledger = cwd_ledger.read_bytes() if cwd_ledger.exists() else None
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "default-ledger",
        "--by",
        "e2",
        "--reason",
        "default",
        "--apply",
    )
    assert result.returncode == 0
    ledger = registry.parent / "registry_changes.jsonl"
    assert ledger.exists()
    assert (
        json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["change"]
        == "nota"
    )
    if cwd_ledger != ledger:
        assert (
            cwd_ledger.read_bytes() if cwd_ledger.exists() else None
        ) == before_cwd_ledger


def test_a1_apply_updates_actualizado(tmp_path):
    registry = tmp_path / "registry.json"
    before_dt = datetime.now(timezone.utc) - timedelta(minutes=1)
    registry.write_text(
        json.dumps({"actualizado": before_dt.isoformat(), "sessions": [session()]})
        + "\n",
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "a1",
        "--reason",
        "timestamp",
        "--apply",
    )
    assert result.returncode == 0
    after = json.loads(registry.read_text(encoding="utf-8"))["actualizado"]
    after_dt = datetime.fromisoformat(after)
    assert after_dt > before_dt


def test_d4_reconcile_dry_run_lists_only_changed_overlay_fields(tmp_path):
    registry = tmp_path / "registry.json"
    item = session()
    item.update(
        {
            "t3_settled": True,
            "t3_modelo": "codex",
            "t3_cuenta": "plana",
            "status": "ACTIVE",
            "t3_updatedAt": "old",
        }
    )
    write_registry(registry, [item])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "d4",
        "--reason",
        "partial",
    )
    assert result.returncode == 0
    plan = json.loads(result.stdout)
    assert set(plan["actualizaciones"][0]["cambios"]) == {"status", "updatedAt"}


def test_4a_missing_snapshot_file_returns_schema_error(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        tmp_path / "does-not-exist.json",
        "--by",
        "4a",
        "--reason",
        "missing",
    )
    assert result.returncode == 2


def test_4b_missing_registry_file_apply_returns_schema_error(tmp_path):
    registry = tmp_path / "does-not-exist.json"
    roster = tmp_path / "roster.json"
    write_roster(roster)
    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "x",
        "--by",
        "4b",
        "--reason",
        "missing",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 2
    ledger = registry.parent / "registry_changes.jsonl"
    assert ledger.exists()
    assert ledger.read_bytes() == b""


def test_4c_non_private_non_dict_role_returns_schema_error(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": ["not-a-dict"]}}),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "4c",
        "--reason",
        "invalid-role",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 2


def test_4d_invalid_snapshot_precedes_blocked_roster(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{invalid", encoding="utf-8")
    roster = tmp_path / "roster.json"
    write_roster(roster, "PENDIENTE_ACK")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "4d",
        "--reason",
        "precedence",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 2


def test_4e_asiento_missing_code_and_fields_returns_rc2(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "MISSING",
        "--by",
        "4e",
        "--reason",
        "precedence",
    )
    assert result.returncode == 2
    assert "asiento sin campos a cambiar" in result.stderr


def test_4f_reconcile_rejects_duplicate_registry_thread_ids(tmp_path):
    registry = tmp_path / "registry.json"
    first = session("IM-1")
    second = session("IM-2")
    second["brief"] = "second"
    write_registry(registry, [first, second])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    for extra in ([], ["--apply"]):
        result = run_cli(
            registry,
            "reconcile",
            "--snapshot",
            snapshot,
            "--by",
            "4f",
            "--reason",
            "duplicate",
            *extra,
        )
        assert result.returncode == 2
        assert "threadId duplicado=thread-1" in result.stderr


def test_4h_actualizado_is_strictly_later_iso8601(tmp_path):
    registry = tmp_path / "registry.json"
    before_dt = datetime.now(timezone.utc) - timedelta(minutes=1)
    registry.write_text(
        json.dumps({"actualizado": before_dt.isoformat(), "sessions": [session()]})
        + "\n",
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "4h",
        "--reason",
        "timestamp",
        "--apply",
    )
    assert result.returncode == 0
    after_value = json.loads(registry.read_text(encoding="utf-8"))["actualizado"]
    after_dt = datetime.fromisoformat(after_value)
    assert datetime.fromisoformat(before_dt.isoformat()) < after_dt


def test_reconcile_rejects_duplicate_codes_dry_run_and_apply(tmp_path):
    registry = tmp_path / "registry.json"
    first = session("IM-1")
    first["threadId"] = "t1"
    second = session("IM-1")
    second["threadId"] = "t2"
    write_registry(registry, [first, second])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps([snapshot_entry("t1"), snapshot_entry("t2")]), encoding="utf-8"
    )
    before = registry.read_bytes()
    for extra in ([], ["--apply"]):
        result = run_cli(
            registry,
            "reconcile",
            "--snapshot",
            snapshot,
            "--by",
            "duplicate-code",
            "--reason",
            "closed",
            *extra,
        )
        assert result.returncode == 2
        assert "code duplicado=IM-1" in result.stderr
        assert registry.read_bytes() == before


@pytest.mark.parametrize("command", ["alta", "asiento", "nota", "reconcile"])
def test_all_subcommands_reject_duplicate_registry_codes(tmp_path, command):
    registry = tmp_path / "registry.json"
    first = session("IM-1")
    second = session("IM-1")
    second["threadId"] = "thread-2"
    write_registry(registry, [first, second])
    args = [command, "--by", "universal-code", "--reason", "duplicate"]
    if command == "alta":
        args += [
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "slot-2",
            "--thread-id",
            "thread-3",
            "--started",
            "now",
            "--status",
            "ACTIVE",
        ]
    elif command == "asiento":
        args += ["--code", "IM-1", "--status", "SETTLED"]
    elif command == "nota":
        args += ["--code", "IM-1", "--nota", "note"]
    else:
        snapshot = tmp_path / "snapshot.json"
        snapshot.write_text("[]", encoding="utf-8")
        args += ["--snapshot", str(snapshot)]
    result = run_cli(registry, *args)
    assert result.returncode == 2
    assert "code duplicado=IM-1" in result.stderr


@pytest.mark.parametrize("thread_id", [None, ""])
def test_reconcile_rejects_null_or_empty_snapshot_thread_id(tmp_path, thread_id):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps([snapshot_entry(thread_id)]), encoding="utf-8")
    result = run_cli(
        registry, "reconcile", "--snapshot", snapshot, "--by", "b", "--reason", "r"
    )
    assert result.returncode == 2
    assert "threadId nulo o vacio" in result.stderr


@pytest.mark.parametrize("command", ["alta", "asiento", "nota", "reconcile"])
def test_4i_missing_registry_dry_run_returns_schema_error(tmp_path, command):
    registry = tmp_path / "missing-registry.json"
    args = [command, "--by", "4i", "--reason", "missing"]
    if command == "alta":
        args += [
            "--code",
            "IM-1",
            "--role",
            "orquestadora",
            "--slot",
            "s",
            "--thread-id",
            "t",
            "--started",
            "now",
            "--status",
            "ACTIVE",
        ]
    elif command == "asiento":
        args += ["--code", "IM-1", "--status", "SETTLED"]
    elif command == "nota":
        args += ["--code", "IM-1", "--nota", "x"]
    else:
        snapshot = tmp_path / "snapshot.json"
        snapshot.write_text("[]", encoding="utf-8")
        args += ["--snapshot", str(snapshot)]
    result = run_cli(registry, *args)
    assert result.returncode == 2


def test_4ii_alta_duplicate_apply_returns_conflict_without_change(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-1",
        "--role",
        "orquestadora",
        "--slot",
        "s",
        "--thread-id",
        "t",
        "--started",
        "now",
        "--status",
        "ACTIVE",
        "--by",
        "4ii",
        "--reason",
        "duplicate",
        "--apply",
    )
    assert result.returncode == 4
    assert registry.read_bytes() == before
    assert len(json.loads(registry.read_text(encoding="utf-8"))["sessions"]) == 1


def test_4iii_reconcile_default_ledger_is_next_to_registry(tmp_path):
    registry = tmp_path / "registry.json"
    snapshot = tmp_path / "snapshot.json"
    write_registry(registry, [session()])
    snapshot.write_text(json.dumps([snapshot_entry()]), encoding="utf-8")
    result = run_cli(
        registry,
        "reconcile",
        "--snapshot",
        snapshot,
        "--by",
        "4iii",
        "--reason",
        "default",
        "--apply",
    )
    assert result.returncode == 0
    ledger = registry.parent / "registry_changes.jsonl"
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert row["change"] == "reconcile"
    assert row["by"] == "4iii"
    assert row["reason"] == "default"


def test_real_rotator_roster_shape_blocks_pending_ack(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    roster = tmp_path / "roster.json"
    roster.write_text(
        json.dumps(
            {
                "active_roles": {
                    "orquestador": {
                        "threadId": "thread-orquestador",
                        "session_code": "OR-1",
                        "since": "2026-11-08T10:00:00+01:00",
                        "set_by": "SUPERVISOR-1",
                        "predecessor_threadId": None,
                        "version": 3,
                        "status": "active",
                        "approved_by": "SUPERVISOR-1",
                        "nota": "pending",
                        "estado": "PENDIENTE_ACK",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "rotator-shape",
        "--reason",
        "pending",
        "--apply",
        roster=roster,
    )
    assert result.returncode == 3


# --- WOT-2026-160y: residual registry_ops (y-01..y-06) ---
#
# y-01: todo fallo posterior al commit devuelve rc 6 (no rc 2).
# y-02: ningun paso posterior devuelve rc 2; el fallo pre-commit conserva su rc.
# y-03: el negativo compara registry, roster, ledger y .bak* (ausencia != vacio).
# y-04: --roster colisiona tambien sin --apply (y no crashea si no se da).
# y-05: current_value se llama UNA vez por campo (contador real).
# y-06: el handshake senala adquisicion REAL y no da falso rojo en maquina lenta.

_POST_COMMIT_STEPS = (
    "ledger_close",
    pytest.param(
        "lock_release",
        marks=pytest.mark.skipif(
            os.name != "nt", reason="driver lock_release_fail importa msvcrt"
        ),
    ),
)
_COMMANDS = ("alta", "asiento", "nota", "reconcile")
_BAK_SENTINEL = object()


def _write_reconcile_fixtures(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    snapshot = tmp_path / "snapshot.json"
    write_registry(registry, [session()])
    write_roster(roster)
    ledger.write_bytes(b"")
    snapshot.write_text(json.dumps([snapshot_entry()]) + "\n", encoding="utf-8")
    return registry, ledger, roster, snapshot


def _post_commit_command(command, snapshot):
    common = ["--by", "post-commit", "--reason", "post-commit", "--apply"]
    if command == "alta":
        return [
            "alta",
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "slot-2",
            "--thread-id",
            "thread-2",
            "--started",
            "now",
            "--status",
            "ACTIVE",
            *common,
        ]
    if command == "asiento":
        return ["asiento", "--code", "IM-1", "--status", "SETTLED", *common]
    if command == "nota":
        return ["nota", "--code", "IM-1", "--nota", "post-commit", *common]
    return ["reconcile", "--snapshot", str(snapshot), *common]


def _run_driver(driver, args, env=None):
    return subprocess.run(
        [sys.executable, str(driver), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _snapshot_surfaces(registry, roster, ledger):
    parent = registry.parent

    def read(path):
        return path.read_bytes() if path.exists() else None

    baks = {}
    for index in (1, 2, 3):
        name = f"{registry.name}.bak{index}"
        candidate = parent / name
        baks[name] = candidate.read_bytes() if candidate.exists() else _BAK_SENTINEL
    return {
        "registry": read(registry),
        "roster": read(roster),
        "ledger": read(ledger),
        "bak": baks,
    }


def _surface_diff(before, after):
    return {key for key in before if before[key] != after[key]}


def _copy_surfaces(surfaces):
    return {
        key: (dict(value) if isinstance(value, dict) else value)
        for key, value in surfaces.items()
    }


@pytest.mark.parametrize("step", _POST_COMMIT_STEPS)
@pytest.mark.parametrize("command", _COMMANDS)
def test_y01_y02_post_commit_failure_returns_rc6_never_rc2(tmp_path, step, command):
    registry, ledger, roster, snapshot = _write_reconcile_fixtures(tmp_path)
    before = registry.read_bytes()
    mode = "ledger_close_fail" if step == "ledger_close" else "lock_release_fail"
    driver = write_driver(tmp_path, mode)
    result = _run_driver(
        driver,
        [
            *_post_commit_command(command, snapshot),
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
    )
    assert result.returncode == 6, result.stderr
    assert result.returncode != 2
    assert "SE APLICO" in result.stderr
    assert "registry_ops: I/O:" not in result.stderr
    if step == "ledger_close":
        assert "cierre del ledger" in result.stderr
        assert "simulado: fallo al cerrar el ledger tras el commit" in result.stderr
    else:
        assert "fallo la liberacion del lock" in result.stderr
    # la mutacion SI se aplico: registry cambiado, fila write-ahead y bak1
    assert registry.read_bytes() != before
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert registry.with_name("registry.json.bak1").read_bytes() == before


def test_y02_control_precommit_failure_keeps_rc2(tmp_path):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "registry_fail")
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "pre-commit",
            "--reason",
            "pre-commit",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
    )
    assert result.returncode == 2
    assert "registry_ops: I/O:" in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize("exc_name", ["ValueError", "TypeError", "RuntimeError"])
def test_m1_post_commit_ledger_close_non_oserror_returns_rc6(tmp_path, exc_name):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "ledger_close_raise")
    env = {**os.environ, "REGISTRY_OPS_TEST_CLOSE_EXC": exc_name}
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "m1",
            "--reason",
            "m1",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
        env=env,
    )
    assert result.returncode == 6, result.stderr
    assert result.returncode not in {1, 2}
    assert "SE APLICO" in result.stderr
    assert "cierre del ledger" in result.stderr
    assert "simulado: cierre del ledger tras el commit" in result.stderr
    assert registry.read_bytes() != before
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert registry.with_name("registry.json.bak1").read_bytes() == before


@pytest.mark.parametrize("exc_name", ["ValueError", "TypeError", "RuntimeError"])
@pytest.mark.skipif(os.name != "nt", reason="driver lock_release_fail importa msvcrt")
def test_m3_post_commit_lock_release_non_oserror_returns_rc6(tmp_path, exc_name):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "lock_release_fail")
    env = {**os.environ, "REGISTRY_OPS_TEST_RELEASE_EXC": exc_name}
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "m3",
            "--reason",
            "m3",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
        env=env,
    )
    assert result.returncode == 6, result.stderr
    assert result.returncode not in {1, 2}
    assert "SE APLICO" in result.stderr
    assert "fallo la liberacion del lock" in result.stderr
    assert "simulado: fallo al liberar el lock" in result.stderr
    assert registry.read_bytes() != before


def test_m1_guard_precommit_double_failure_keeps_original_rc2(tmp_path):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    before = registry.read_bytes()
    driver = write_driver(tmp_path, "write_and_ledger_close_fail")
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "guard",
            "--reason",
            "guard",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
    )
    assert result.returncode == 2, result.stderr
    assert "SE APLICO" not in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.skipif(os.name != "nt", reason="driver lock_release_fail importa msvcrt")
def test_m2_lock_release_error_names_type_when_message_empty(tmp_path):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    driver = write_driver(tmp_path, "lock_release_fail")
    env = {
        **os.environ,
        "REGISTRY_OPS_TEST_RELEASE_EXC": "ValueError",
        "REGISTRY_OPS_TEST_RELEASE_MSG": "",
    }
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "m2",
            "--reason",
            "m2",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
        env=env,
    )
    assert result.returncode == 6, result.stderr
    assert "(ValueError:" in result.stderr
    assert "()" not in result.stderr


def test_m2_commit_finalize_error_names_type_when_message_empty(tmp_path):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    driver = write_driver(tmp_path, "ledger_close_raise")
    env = {
        **os.environ,
        "REGISTRY_OPS_TEST_CLOSE_EXC": "ValueError",
        "REGISTRY_OPS_TEST_CLOSE_MSG": "",
    }
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "m2",
            "--reason",
            "m2",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
        env=env,
    )
    assert result.returncode == 6, result.stderr
    assert "(ValueError:" in result.stderr
    assert "()" not in result.stderr


def test_y03_negative_compares_four_surfaces_and_detects_each(tmp_path):
    registry, ledger, roster, _snapshot = _write_reconcile_fixtures(tmp_path)
    ledger.write_bytes(b"ledger-before\n")
    before = _snapshot_surfaces(registry, roster, ledger)
    assert sorted(before) == ["bak", "ledger", "registry", "roster"]
    assert len(before["bak"]) == 3
    driver = write_driver(tmp_path, "registry_fail")
    result = _run_driver(
        driver,
        [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "SETTLED",
            "--by",
            "y03",
            "--reason",
            "y03",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
    )
    assert result.returncode == 2
    after = _snapshot_surfaces(registry, roster, ledger)
    # estado exacto por superficie tras la escritura fallida
    assert after["registry"] == before["registry"]
    assert after["roster"] == before["roster"]
    assert after["ledger"] != before["ledger"]
    assert after["bak"] != before["bak"]
    assert _surface_diff(before, after) == {"ledger", "bak"}
    assert after["bak"]["registry.json.bak1"] == before["registry"]
    assert after["bak"]["registry.json.bak2"] is _BAK_SENTINEL
    assert after["bak"]["registry.json.bak3"] is _BAK_SENTINEL
    rows = after["ledger"].decode("utf-8").splitlines()
    assert after["ledger"].startswith(b"ledger-before\n")
    assert len(rows) == 2
    assert json.loads(rows[-1])["reason"] == "y03"
    # control positivo: una diferencia inyectada en CADA superficie se detecta
    for surface in ("registry", "roster", "ledger"):
        tampered = _copy_surfaces(before)
        tampered[surface] = b"injected\n"
        assert surface in _surface_diff(before, tampered), surface
    for bak_name in (
        "registry.json.bak1",
        "registry.json.bak2",
        "registry.json.bak3",
    ):
        tampered = _copy_surfaces(before)
        tampered["bak"][bak_name] = b"injected\n"
        assert "bak" in _surface_diff(before, tampered), bak_name
    # ausencia de un .bak es distinta de un .bak vacio (None != b"")
    assert before["bak"]["registry.json.bak2"] is _BAK_SENTINEL
    assert before["bak"]["registry.json.bak2"] != b""


@pytest.mark.parametrize("apply", [False, True])
def test_y04_roster_collision_detected_with_and_without_apply(tmp_path, apply):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    extra = ["--apply"] if apply else []
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "y04",
        "--reason",
        "y04",
        *extra,
        roster=registry,
        auto_roster=False,
    )
    assert result.returncode == 2
    assert "--registry=" in result.stderr and "--roster=" in result.stderr
    assert registry.read_bytes() == before


def test_y04_roster_absent_does_not_crash(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "SETTLED",
        "--by",
        "y04",
        "--reason",
        "y04",
    )
    assert result.returncode == 0


def test_y05_current_value_called_once_per_field(tmp_path):
    registry, ledger, roster, snapshot = _write_reconcile_fixtures(tmp_path)
    count_path = tmp_path / "current_value_calls.txt"
    driver = write_driver(tmp_path, "count_current_value")
    env = {
        **os.environ,
        "REGISTRY_OPS_TEST_CURRENT_VALUE_COUNT": str(count_path),
    }
    result = _run_driver(
        driver,
        [
            "reconcile",
            "--snapshot",
            str(snapshot),
            "--by",
            "y05",
            "--reason",
            "y05",
            "--apply",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
        ],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert int(count_path.read_text(encoding="utf-8")) == len(RECONCILE_FIELDS)
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert "status_discrepancias=1" in row["detail"]


def test_y06_handshake_signals_real_acquisition_slow_acquisition_no_false_red(
    tmp_path,
):
    work = tmp_path / "slow_acquisition"
    work.mkdir()
    registry = work / "registry.json"
    ledger = work / "ledger.jsonl"
    roster = work / "roster.json"
    first = session("IM-1")
    second = session("IM-2")
    second["threadId"] = "thread-2"
    write_registry(registry, [first, second])
    write_roster(roster)
    slow = write_driver(work, "slow")
    normal = write_driver(work, "signal_lock_attempt")
    witness = work / "slow.ready"
    attempted = work / "second.attempted"
    acquired = work / "second.acquired"
    release = work / "slow.release"
    common = [
        "asiento",
        "--status",
        "SETTLED",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]
    slow_env = {
        **os.environ,
        "REGISTRY_OPS_TEST_WITNESS": str(witness),
        "REGISTRY_OPS_TEST_SECOND_ATTEMPTED": str(attempted),
        "REGISTRY_OPS_TEST_ATTEMPT_TIMEOUT": "60",
        "REGISTRY_OPS_TEST_RELEASE": str(release),
        "REGISTRY_OPS_TEST_RELEASE_TIMEOUT": "60",
    }
    slow_process = subprocess.Popen(
        [
            sys.executable,
            str(slow),
            common[0],
            "--code",
            "IM-1",
            *common[1:],
            "--by",
            "slow",
            "--reason",
            "slow",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=slow_env,
    )
    deadline = time.monotonic() + 60
    while not witness.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not witness.exists():
        slow_process.terminate()
        slow_result = slow_process.communicate()
        pytest.fail(
            f"slow writer did not create witness within 60 seconds: {slow_result}"
        )
    normal_env = {
        **os.environ,
        "REGISTRY_OPS_TEST_SECOND_ATTEMPTED": str(attempted),
        "REGISTRY_OPS_TEST_SECOND_ACQUIRED": str(acquired),
        "REGISTRY_OPS_TEST_ACQUIRE_DELAY": "0.5",
    }
    normal_process = subprocess.Popen(
        [
            sys.executable,
            str(normal),
            common[0],
            "--code",
            "IM-2",
            *common[1:],
            "--by",
            "normal",
            "--reason",
            "normal",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=normal_env,
    )
    deadline = time.monotonic() + 60
    while not attempted.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not attempted.exists():
        slow_process.terminate()
        normal_process.terminate()
        slow_process.communicate()
        normal_process.communicate()
        pytest.fail("el normal no intento el lock en 60s")
    # el lento mantiene el lock: el normal intento pero NO puede haber adquirido
    assert not acquired.exists()
    release.write_text("go", encoding="utf-8")
    deadline = time.monotonic() + 60
    while not acquired.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        slow_result = slow_process.communicate(timeout=60)
        normal_result = normal_process.communicate(timeout=60)
    except subprocess.TimeoutExpired as exc:
        slow_process.terminate()
        normal_process.terminate()
        slow_process.communicate()
        normal_process.communicate()
        pytest.fail(f"handshake excedio 60s: {exc}")
    assert slow_process.returncode == 0, slow_result
    assert normal_process.returncode == 0, normal_result
    assert attempted.exists()
    assert acquired.exists()
    final = json.loads(registry.read_text(encoding="utf-8"))
    assert {item["status"] for item in final["sessions"]} == {"SETTLED"}
    rows = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 2


def test_alta_implantacion_sin_celda_rc2_dry_run(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-111",
        "--role",
        "implantacion",
        "--slot",
        "celda",
        "--thread-id",
        "mcp:im111",
        "--started",
        "2026-11-10T10:00:00+01:00",
        "--status",
        "ACTIVA",
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 2


def test_alta_implantacion_sin_celda_rc2_apply(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    apply = True
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-111",
        "--role",
        "implantacion",
        "--slot",
        "celda",
        "--thread-id",
        "mcp:im111",
        "--started",
        "2026-11-10T10:00:00+01:00",
        "--status",
        "ACTIVA",
        "--by",
        "test",
        "--reason",
        "test",
        *(["--apply"] if apply else []),
        ledger=str(ledger),
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_alta_implantacion_con_celda_rc0(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-111",
        "--role",
        "implantacion",
        "--slot",
        "celda",
        "--thread-id",
        "mcp:im111",
        "--started",
        "2026-11-10T10:00:00+01:00",
        "--status",
        "ACTIVA",
        "--ticket",
        "WOT-2026-111a",
        "--celda",
        '{"revisor":"nan","builder":"codex luna"}',
        "--lentes-previstas",
        _wot_183c_lenses_json(),
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 0


def test_dod_m02_alta_supervisora_sin_celda_rc0(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "SUP-146D",
        "--role",
        "supervisora",
        "--slot",
        "supervisora-1",
        "--thread-id",
        "mcp:sup146d",
        "--started",
        "2026-11-12T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test",
        "--reason",
        "x",
    )
    assert result.returncode == 0


def test_dod_m02_alta_triaje_sin_celda_rechaza_por_celda(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        "alta",
        "--code",
        "TR-146D",
        "--role",
        "triaje",
        "--slot",
        "triaje-1",
        "--thread-id",
        "mcp:tr146d",
        "--started",
        "2026-11-12T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test",
        "--reason",
        "x",
    )
    assert result.returncode == 2
    assert "celda" in result.stderr.casefold()
    assert "role invalido" not in result.stderr.casefold()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("role", ["implantador", "rol-inventado"])
def test_dod_m01_alta_rechaza_role_no_canonico_sin_escritura(tmp_path, role, apply):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-146D",
        "--role",
        role,
        "--slot",
        "slot-1",
        "--thread-id",
        "thread-146d",
        "--started",
        "2026-11-12T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test",
        "--reason",
        "role contract",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert role in result.stderr
    for admitted in ("implantacion", "triaje", "orquestadora", "supervisora"):
        assert admitted in result.stderr
    if role == "implantador":
        assert "sugiere implantacion" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()
    assert not registry.with_name("registry.json.bak1").exists()


def test_dod_m03_asiento_role_valida_solo_si_se_cambia(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [{**session(), "role": "implantador"}])
    invalid = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--role",
        "implantador",
        "--by",
        "test",
        "--reason",
        "role contract",
    )
    assert invalid.returncode == 2
    assert "implantador" in invalid.stderr
    valid = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--role",
        "implantacion",
        "--by",
        "test",
        "--reason",
        "role contract",
    )
    assert valid.returncode == 0


@pytest.mark.parametrize(
    "field_args", [["--status", "SETTLED"], ["--reporta-a", "CO-1"]]
)
@pytest.mark.parametrize(
    "historical_role", ["implantador", "cascada de contexto", "medicion"]
)
def test_dod_m04_asiento_sin_role_no_valida_role_historico(
    tmp_path, field_args, historical_role
):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session(), "role": historical_role, "status": "SETTLED"}],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        *field_args,
        "--by",
        "test",
        "--reason",
        "historical role",
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    "status", ["SETTLED", "settled (detalle)", "COMPLETED (integrado)", "COMPLETADA"]
)
def test_dod_m09_asiento_cierre_no_canonico_rechaza_sin_escritura(
    tmp_path, role, status, apply
):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    code = "IM-1" if role == "implantacion" else "TR-1"
    write_registry(
        registry,
        [
            {
                **session(code),
                "role": role,
                "started": "2026-11-12T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        "--status",
        status,
        "--by",
        "test",
        "--reason",
        "status contract",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert status in result.stderr
    assert "ASENTADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_dod_m09_settled_con_dos_veredictos_rechaza_sin_escritura(tmp_path, apply):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(
        registry,
        [
            {
                **session("IM-SETTLED-LENSES"),
                "role": "implantacion",
                "started": "2026-11-12T10:00:00+01:00",
                "status": "ACTIVE",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-SETTLED-LENSES",
        "--status",
        "SETTLED",
        "--lentes",
        json.dumps(
            [
                {"backend": "x", "veredicto": "APPROVE"},
                {"backend": "y", "veredicto": "APPROVE"},
            ]
        ),
        "--by",
        "test",
        "--reason",
        "settled status contract",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert "SETTLED" in result.stderr
    assert "ASENTADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_dod_m10_alta_cierre_no_canonico_rechaza_sin_escritura(tmp_path, apply):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "alta",
        "--code",
        "IM-146D-SETTLED",
        "--role",
        "implantacion",
        "--slot",
        "slot-1",
        "--thread-id",
        "thread-settled",
        "--started",
        "2026-11-12T10:00:00+01:00",
        "--status",
        "SETTLED",
        "--by",
        "test",
        "--reason",
        "status contract",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert "SETTLED" in result.stderr
    assert "ASENTADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_dod_m11_cierre_no_canonico_permite_roles_no_im_tr_y_pasado(tmp_path):
    for index, (role, started) in enumerate(
        [
            ("supervisora", "2026-11-12T10:00:00+01:00"),
            ("orquestadora", "2026-11-12T10:00:00+01:00"),
            ("implantacion", "2026-11-09T23:59:00+01:00"),
        ],
        start=1,
    ):
        registry = tmp_path / f"registry-{index}.json"
        write_registry(
            registry,
            [{**session(f"IM-{index}"), "role": role, "started": started}],
        )
        result = run_cli(
            registry,
            "asiento",
            "--code",
            f"IM-{index}",
            "--status",
            "SETTLED",
            "--by",
            "test",
            "--reason",
            "status contract",
        )
        assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("historical_status", ["SETTLED", "COMPLETED"])
def test_dod_m11_reporta_a_sobre_cierre_historico_sin_tocar_status(
    tmp_path, historical_status, apply
):
    registry = tmp_path / f"registry-{historical_status}-{apply}.json"
    ledger = tmp_path / f"registry-{historical_status}-{apply}.jsonl"
    write_registry(
        registry,
        [
            {
                **session("IM-HISTORICO"),
                "role": "implantacion",
                "started": "2026-11-12T10:00:00+01:00",
                "status": historical_status,
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-HISTORICO",
        "--reporta-a",
        "CO-1",
        "--by",
        "test",
        "--reason",
        "historical reporta-a",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0


def test_dod_m11_fallida_post_corte_sin_lentes(tmp_path):
    registry = tmp_path / "registry-fallida.json"
    ledger = tmp_path / "registry-fallida.jsonl"
    write_registry(
        registry,
        [
            {
                **session("IM-FALLIDA"),
                "role": "implantacion",
                "started": "2026-11-12T10:00:00+01:00",
                "status": "ACTIVE",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-FALLIDA",
        "--status",
        "FALLIDA",
        "--by",
        "test",
        "--reason",
        "failed post cutoff",
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize("status", ["TERMINADA", "terminada (detalle)", "Terminada: x"])
def test_227d_asiento_terminada_post_corte_rechaza_sin_escritura(
    tmp_path, role, status, apply
):
    """Before: IM/TR post-corte tienen una fila activa.

    During: intenta asentar ``status`` en ensayo o apply.
    After: rechaza el cierre y conserva registry y ledger byte a byte.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    code = "IM-227D" if role == "implantacion" else "TR-227D"
    write_registry(
        registry,
        [
            {
                **session(code),
                "role": role,
                "started": "2026-11-12T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        "--status",
        status,
        "--by",
        "test-227d",
        "--reason",
        "cierre no canonico",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert status in result.stderr
    assert "ASENTADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_227d_alta_terminada_rechaza_y_activa_pasa(tmp_path, role, apply):
    """Before: prepara altas IM/TR completas con lentes previstas.

    During: contrasta ACTIVA en un registry y TERMINADA en otro.
    After: ACTIVA pasa y TERMINADA devuelve rc 2 sin escribir sus artefactos.
    """
    active_registry = tmp_path / "active-registry.json"
    active_ledger = tmp_path / "active-ledger.jsonl"
    write_registry(active_registry)
    active_args = _wot_183c_alta_args(role=role)
    active_args += ["--lentes-previstas", _wot_183c_lenses_json(role)]
    active_result = run_cli(
        active_registry,
        *active_args,
        *(["--apply"] if apply else []),
        ledger=active_ledger,
    )
    assert active_result.returncode == 0

    rejected_registry = tmp_path / "terminated-registry.json"
    rejected_ledger = tmp_path / "terminated-ledger.jsonl"
    write_registry(rejected_registry)
    rejected_args = list(active_args)
    rejected_args[rejected_args.index("--status") + 1] = "TERMINADA"
    before = rejected_registry.read_bytes()
    rejected_result = run_cli(
        rejected_registry,
        *rejected_args,
        *(["--apply"] if apply else []),
        ledger=rejected_ledger,
    )
    assert rejected_result.returncode == 2
    assert "cierre no canonico" in rejected_result.stderr
    assert rejected_registry.read_bytes() == before
    assert not rejected_ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_227d_asiento_terminada_con_lentes_sigue_rechazado(tmp_path, role, apply):
    """Before: una fila IM/TR post-corte recibe dos veredictos válidos.

    During: intenta cambiar su status a TERMINADA con ``--lentes``.
    After: las lentes no eximen el cierre no canónico ni producen escrituras.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    code = "IM-227D-L" if role == "implantacion" else "TR-227D-L"
    write_registry(
        registry,
        [
            {
                **session(code),
                "role": role,
                "started": "2026-11-12T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        "--status",
        "TERMINADA",
        "--lentes",
        json.dumps(_canonical_lenses()),
        "--by",
        "test-227d",
        "--reason",
        "cierre con lentes",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert "TERMINADA" in result.stderr
    assert "ASENTADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("role", "started"),
    [
        ("orquestadora", "2026-11-12T10:00:00+01:00"),
        ("supervisora", "2026-11-12T10:00:00+01:00"),
        ("implantacion", "2026-11-09T23:59:00+01:00"),
        ("triaje", "2026-11-09T23:59:00+01:00"),
    ],
    ids=["orquestadora", "supervisora", "im-pre-corte", "tr-pre-corte"],
)
def test_227d_terminada_no_cambia_exenciones_de_rol_y_fecha(
    tmp_path, role, started, apply
):
    """Before: crea una fila fuera del alcance nuevo o anterior al corte.

    During: intenta cambiar su status a TERMINADA en ensayo o apply.
    After: la excepción existente sigue devolviendo rc 0.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    code = {
        "orquestadora": "CO-227D",
        "supervisora": "SU-227D",
        "implantacion": "IM-227D-PRE",
        "triaje": "TR-227D-PRE",
    }[role]
    write_registry(
        registry,
        [{**session(code), "role": role, "started": started}],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        "--status",
        "TERMINADA",
        "--by",
        "test-227d",
        "--reason",
        "exencion de rol o fecha",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
def test_227d_entregada_post_corte_sigue_admitida(tmp_path, apply):
    """Before: una IM post-corte permanece en ACTIVA.

    During: cambia el status a ENTREGADA en ensayo o apply.
    After: ENTREGADA no se confunde con un cierre no canónico y pasa.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(
        registry,
        [
            {
                **session("IM-227D-E"),
                "role": "implantacion",
                "started": "2026-11-12T10:00:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-227D-E",
        "--status",
        "ENTREGADA",
        "--by",
        "test-227d",
        "--reason",
        "entrega post corte",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    ("role", "field_args", "field"),
    [
        ("implantacion", ("--reporta-a", "CO-1"), "reporta_a"),
        ("triaje", ("--worktree", "tree-2"), "worktree"),
    ],
    ids=["im-reporta-a", "tr-worktree"],
)
def test_227d_fila_terminada_admite_asiento_sin_status(
    tmp_path, role, field_args, field, apply
):
    """Before: una fila IM/TR post-corte ya tiene status TERMINADA.

    During: cambia otro campo sin enviar ``--status``.
    After: el asiento pasa en ensayo y apply, sin revalidar el cierre.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    code = "IM-227D-SIN-STATUS" if role == "implantacion" else "TR-227D-SIN-STATUS"
    write_registry(
        registry,
        [
            {
                **session(code),
                "role": role,
                "started": "2026-11-12T10:00:00+01:00",
                "status": "TERMINADA",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        *field_args,
        "--by",
        "test-227d",
        "--reason",
        "asiento sobre fila historica",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0
    if apply:
        rows = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
        assert rows[0][field] == field_args[1]
        assert ledger.exists()
    else:
        assert not ledger.exists()


def test_dod_m12_asentada_predicado_sigue_literal_y_prefijos_fuente_unica():
    assert (
        "ASENTADA exige dos veredictos de lentes"
        in _REGISTRY_OPS_MODULE.__dict__[
            "_validate_cell_requirements"
        ].__code__.co_consts
    )
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.count("NON_CANONICAL_CLOSURE_PREFIXES =") == 1
    assert "NON_CANONICAL_CLOSURE_PREFIXES" in source


@pytest.mark.parametrize("apply", [False, True])
def test_dod_m17_triaje_settled_rechaza_y_asentada_canonica_pasa(tmp_path, apply):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(
        registry,
        [{**session("TR-1"), "role": "triaje", "started": "2026-11-12T10:00:00+01:00"}],
    )
    before = registry.read_bytes()
    rejected = run_cli(
        registry,
        "asiento",
        "--code",
        "TR-1",
        "--status",
        "SETTLED (EXCEPCION DECLARADA: brief sin lentes; LISTO verificado por CO-195)",
        "--by",
        "test",
        "--reason",
        "triaje closure",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert rejected.returncode == 2
    assert "ASENTADA" in rejected.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()
    accepted = run_cli(
        registry,
        "asiento",
        "--code",
        "TR-1",
        "--status",
        "ASENTADA",
        "--lentes",
        json.dumps(_canonical_lenses()),
        "--by",
        "test",
        "--reason",
        "triaje closure",
    )
    assert accepted.returncode == 0


def _settle_args(lenses, apply=False):
    return [
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "ASENTADA",
        "--lentes",
        json.dumps(lenses),
        "--by",
        "test",
        "--reason",
        "test",
    ] + (["--apply"] if apply else [])


def _canonical_lenses():
    return [
        {
            "lente": "codex|gpt-5.6-luna",
            "veredicto": "APPROVE",
            "fuente": "reports/codex.md",
        },
        {
            "lente": "opencode|nan/qwen3.6",
            "veredicto": "APPROVE",
            "fuente": "reports/qwen.md",
        },
    ]


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "lenses",
    [
        [
            {"modelo": "old-a", "veredicto": "APPROVE", "fuente": "a.md"},
            {"modelo": "old-b", "veredicto": "APPROVE", "fuente": "b.md"},
        ],
        [
            {
                "lente": "codex|gpt-5.6-luna",
                "veredicto": "APPROVE",
                "fuente": "a.md",
            },
            {
                "lente": "codex|gpt-5.6-luna",
                "veredicto": "APPROVE",
                "fuente": "b.md",
            },
        ],
        [
            {
                "lente": "codex|gpt-5.6-luna",
                "veredicto": "APPROVE",
                "fuente": "a.md",
            },
            {
                "lente": "CODEX|GPT-5.6-LUNA",
                "veredicto": "APPROVE",
                "fuente": "b.md",
            },
        ],
        [
            {"lente": "codex", "veredicto": "APPROVE", "fuente": "a.md"},
            {"lente": "opencode|qwen", "veredicto": "APPROVE", "fuente": "b.md"},
        ],
    ],
    ids=[
        "sin-lente",
        "misma-lente-exacta",
        "misma-tras-casefold-sin-espacios",
        "forma-invalida",
    ],
)
def test_asiento_asentada_identidad_canonica_rechaza_forma_invalida(
    tmp_path, apply, lenses
):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    before = registry.read_bytes()
    result = run_cli(registry, *_settle_args(lenses, apply), ledger=ledger)
    assert result.returncode == 2
    assert "ASENTADA exige identidad canonica de lentes" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "lenses",
    [
        [
            {"lente": "codex|gpt", "veredicto": "APPROVE", "fuente": "a.md"},
            {"lente": " CODEX|GPT ", "veredicto": "APPROVE", "fuente": "b.md"},
        ],
        [
            {"lente": "codex|gpt", "veredicto": "APPROVE", "fuente": "a.md"},
            {"lente": "opencode|qwen", "veredicto": "APPROVE"},
        ],
        [
            {
                "lente": "codex|gpt",
                "veredicto": "APPROVE",
                "fuente": "a.md",
                "modelo": "rival",
            },
            {"lente": "opencode|qwen", "veredicto": "APPROVE", "fuente": "b.md"},
        ],
    ],
    ids=["same-after-casefold-strip", "missing-source", "rival-key"],
)
def test_asiento_asentada_identidad_canonica_rechaza_defectos(tmp_path, apply, lenses):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    result = run_cli(registry, *_settle_args(lenses, apply), ledger=ledger)
    assert result.returncode == 2
    assert "ASENTADA exige identidad canonica de lentes" in result.stderr
    assert not ledger.exists()


def test_asiento_asentada_identidad_permite_lente_repetida_con_dos_distintas(tmp_path):
    registry = tmp_path / "registry.json"
    lenses = _canonical_lenses()
    lenses.insert(1, {**lenses[0], "ronda": 2})
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    result = run_cli(registry, *_settle_args(lenses))
    assert result.returncode == 0


@pytest.mark.parametrize(
    "field_args", [["--worktree", "new-tree"], ["--status", "ASENTADA: nota"]]
)
def test_asiento_asentada_identidad_no_es_retroactiva_para_otro_campo(
    tmp_path, field_args
):
    registry = tmp_path / "registry.json"
    old_lenses = [
        {"modelo": "old-a", "veredicto": "APPROVE"},
        {"modelo": "old-b", "veredicto": "APPROVE"},
    ]
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-11T10:00:00+01:00",
                "status": "ASENTADA",
                "lentes": old_lenses,
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        *field_args,
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 0


@pytest.mark.parametrize(
    ("initial_status", "initial_role", "args", "expected"),
    [
        ("ACTIVE", "implantacion", ["--status", "ASENTADA"], 2),
        ("ASENTADA", "implantacion", ["--lentes", "OLD"], 2),
        ("ASENTADA", "orquestadora", ["--role", "implantacion"], 2),
        ("ACTIVE", "implantacion", ["--lentes", "OLD"], 0),
    ],
    ids=[
        "settle-active",
        "rewrite-settled-lenses",
        "role-change",
        "active-lenses-only",
    ],
)
def test_asiento_asentada_identidad_respects_transition(
    tmp_path, initial_status, initial_role, args, expected
):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": initial_role,
                "started": "2026-11-11T10:00:00+01:00",
                "status": initial_status,
                "lentes": [
                    {"modelo": "old-a", "veredicto": "APPROVE"},
                    {"modelo": "old-b", "veredicto": "APPROVE"},
                ],
            }
        ],
    )
    if args == ["--lentes", "OLD"]:
        args = [
            "--lentes",
            json.dumps(
                [
                    {"modelo": "old-a", "veredicto": "APPROVE"},
                    {"modelo": "old-b", "veredicto": "APPROVE"},
                ]
            ),
        ]
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        *args,
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == expected


def test_asiento_asentada_mensaje_incluye_ejemplo_ejecutable(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    result = run_cli(
        registry,
        *_settle_args(
            [
                {"modelo": "old-a", "veredicto": "APPROVE"},
                {"modelo": "old-b", "veredicto": "APPROVE"},
            ]
        ),
    )
    assert result.returncode == 2
    match = re.search(r"--lentes (\[[^\n]+\])", result.stderr)
    assert match
    retry = run_cli(registry, *_settle_args(json.loads(match.group(1))))
    assert retry.returncode == 0


def test_asiento_asentada_sin_dos_veredictos_rc2_dry_run(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(registry, *_settle_args([{"veredicto": "APPROVE"}]), ledger=ledger)
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_asiento_asentada_sin_dos_veredictos_rc2_apply(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_settle_args([{"veredicto": "APPROVE"}], apply=True),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_asiento_implantacion_sin_celda_no_asentada_rc0(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "status": "ACTIVA",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--worktree",
        "wt-1",
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 0


def test_asiento_asentada_con_dos_veredictos_rc0(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        *_settle_args(_canonical_lenses()),
    )
    assert result.returncode == 0


def test_asiento_asentada_exige_prueba_t3_por_thread_id(tmp_path, monkeypatch):
    """m-01: two lenses are insufficient when T3 cannot prove settlement."""
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    missing = tmp_path / "missing.sqlite"
    monkeypatch.setenv("T3_STATE_DB", str(missing))

    result = run_cli(
        registry,
        *_settle_args(_canonical_lenses()),
    )

    assert result.returncode == 2
    assert "T3 ilegible" in result.stderr


def test_asiento_t3_no_medido_sin_motivo_sigue_fail_closed(tmp_path, monkeypatch):
    """m-02 rojo: el escape de T3 exige un motivo no vacio y no es implícito."""
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))

    result = run_cli(
        registry,
        *_settle_args(_canonical_lenses()),
    )

    assert result.returncode != 0
    assert "settle-no-medido-motivo" in result.stderr


def test_asiento_t3_no_medido_con_motivo_registra_escape_identificable(
    tmp_path, monkeypatch
):
    """m-02: el escape acotado permite aplicar y deja una fila auditable nueva."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "ASENTADA",
        "--lentes",
        json.dumps(_canonical_lenses()),
        "--settle-no-medido-motivo",
        "store T3 ausente en fixture",
        "--by",
        "test",
        "--reason",
        "test",
        "--apply",
        ledger=str(ledger),
    )

    assert result.returncode == 0
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert "settle-no-medido-motivo:store T3 ausente en fixture" in row["detail"]


def test_asiento_t3_medible_rechaza_motivo_de_escape(tmp_path):
    """m-02 negativo: el motivo no sustituye una medicion T3 disponible."""
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": "2026-11-11T10:00:00+01:00"}],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "ASENTADA",
        "--lentes",
        json.dumps(_canonical_lenses()),
        "--settle-no-medido-motivo",
        "no corresponde",
        "--by",
        "test",
        "--reason",
        "test",
    )

    assert result.returncode != 0
    assert "solo aplica" in result.stderr


def test_registry_rejects_duplicate_thread_id_before_any_mutation(tmp_path):
    """m-02: one session key cannot identify two registry rows."""
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [{**session("IM-1")}, {**session("IM-2")}],
    )
    before = registry.read_bytes()

    result = run_cli(
        registry,
        "nota",
        "--code",
        "IM-1",
        "--nota",
        "no debe escribir",
        "--by",
        "test",
        "--reason",
        "test",
    )

    assert result.returncode == 2
    assert "threadId duplicado" in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize("status", ["ASENTADA: done", "ASENTADA (x)", "ASENTADA"])
@pytest.mark.parametrize("apply", [False, True])
def test_asiento_asentada_prefijo_sin_lentes_rc2(tmp_path, status, apply):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    before = registry.read_bytes()
    args = [
        "asiento",
        "--code",
        "IM-1",
        "--status",
        status,
        "--by",
        "test",
        "--reason",
        "test",
    ]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger)
    assert result.returncode == 2
    assert registry.read_bytes() == before


@pytest.mark.parametrize("apply", [False, True])
def test_asiento_asentada_prefijo_con_dos_lentes_rc0(tmp_path, apply):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        *_settle_args(_canonical_lenses(), apply),
    )
    assert result.returncode == 0


@pytest.mark.parametrize(
    "veredicto",
    [None, 1, {"a": 1}, "   "],
    ids=["null", "numero", "dict", "espacios"],
)
@pytest.mark.parametrize("apply", [False, True])
def test_asiento_asentada_veredicto_no_textual_rc2(tmp_path, veredicto, apply):
    """c-06 (CO-69 ronda 7): ``str(None)`` daba "None" y contaba veredicto.

    Un veredicto solo vale si es ``str`` con contenido tras ``strip``; null,
    numeros, objetos y solo-espacios no son dos veredictos validos, ni en
    dry-run ni con ``--apply``.
    """
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-10T10:00:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        *_settle_args([{"veredicto": veredicto}, {"veredicto": veredicto}], apply),
    )
    assert result.returncode == 2


@pytest.mark.parametrize("apply", [False, True])
def test_asiento_asentada_fecha_no_textual_rc2(tmp_path, apply):
    """CO-69 ronda 8: un ``started`` no textual NO concede la exencion de fecha.

    ``str(20261109)`` da "20261109", que ``fromisoformat`` acepta como ISO
    basico desde Python 3.11 y quedaba antes del corte, de modo que ASENTADA sin
    lentes pasaba omitiendo los dos veredictos, en dry-run y con ``--apply``.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(
        registry,
        [{**session(), "role": "implantacion", "started": 20261109}],
    )
    before = registry.read_bytes()
    args = [
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "ASENTADA",
        "--by",
        "test",
        "--reason",
        "test",
    ]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger)
    assert result.returncode == 2
    assert registry.read_bytes() == before


def test_asiento_fecha_no_textual_objeto_date_rc2():
    """CO-69 ronda 8: misma clase con un no-texto cuyo ``str`` es ISO en 3.10.

    El entero 20261109 solo discrimina en 3.11+ (ISO basico); un ``date``
    produce "2026-11-09" en cualquier version y antes concedia la exencion.
    """
    item = {
        **session(),
        "role": "implantacion",
        "status": "ASENTADA",
        "started": date(2026, 11, 9),
    }
    with pytest.raises(_REGISTRY_OPS_MODULE.RegistryError) as caught:
        _REGISTRY_OPS_MODULE._validate_cell_requirements(item)
    assert caught.value.code == _REGISTRY_OPS_MODULE.RC_INVALID


def test_asiento_asentada_coordinadora_sin_lentes_rc0(tmp_path):
    """El rol NO gobernado no exige lentes aunque la sesion sea post-corte.

    c-06 (CO-69 ronda 5): la version anterior usaba ``session()`` (role
    ``builder``, ``started`` pre-corte) y pasaba por la exencion de fecha, no
    por el rol: el mutante ``role_requires_lenses = True`` sobrevivia. Aqui el
    rol ``orquestadora`` y un ``started`` POSTERIOR al corte aislan la regla de
    rol; ``--role`` no es campo mutable, asi que el rol del registro es el que
    manda.
    """
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "orquestadora",
                "started": "2026-11-11T10:00:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--role",
        "orquestadora",
        "--status",
        "ASENTADA: CO-64 ...",
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 0


def test_asiento_asentada_sesion_pre_corte_sin_lentes_rc0(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(
        registry,
        [
            {
                **session(),
                "role": "implantacion",
                "started": "2026-11-09T23:59:00+01:00",
            }
        ],
    )
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-1",
        "--status",
        "ASENTADA: old",
        "--by",
        "test",
        "--reason",
        "test",
    )
    assert result.returncode == 0


def test_registry_ops_cutoff_matches_checker():
    from scripts.flight import check_cell_conformance

    assert _REGISTRY_OPS_MODULE.CUTOFF_DATE == check_cell_conformance.CUTOFF_DATE


@pytest.mark.parametrize(
    ("command", "apply"),
    [("alta", False), ("alta", True), ("asiento", False), ("asiento", True)],
    ids=["alta-dry-run", "alta-apply", "asiento-dry-run", "asiento-apply"],
)
def test_alta_asiento_status_activa_rechaza(tmp_path, command, apply):
    registry = tmp_path / "registry.json"
    ledger = registry.parent / "registry_changes.jsonl"
    if command == "alta":
        write_registry(registry)
        args = [
            "alta",
            "--code",
            "IM-2",
            "--role",
            "implantacion",
            "--slot",
            "implantacion-1",
            "--thread-id",
            "thread-2",
            "--started",
            "2026-11-12T10:00:00+01:00",
            "--status",
            "ACTIVA: lanzado a las 10 (IM-129)",
            "--ticket",
            "WOT-2026-129a",
            "--by",
            "test",
            "--reason",
            "test",
            "--lentes-previstas",
            _WOT_183C_LENSES_JSON,
        ]
    else:
        write_registry(registry, [session()])
        args = [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            "ACTIVA: lanzado a las 10 (IM-129)",
            "--by",
            "test",
            "--reason",
            "test",
        ]
    before = registry.read_bytes()
    if apply:
        args.append("--apply")

    result = run_cli(registry, *args, ledger=ledger)

    assert result.returncode == 2
    assert "^ACTIVA(\\s|$)" in result.stderr
    assert "is_activa" in result.stderr
    assert "check_cell_conformance" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_alta_asiento_status_activa_fuente_unica():
    assert _REGISTRY_OPS_MODULE._IS_ACTIVA.__module__ == "check_cell_conformance"
    assert callable(_REGISTRY_OPS_MODULE._IS_ACTIVA)
    assert not hasattr(_REGISTRY_OPS_MODULE, "RE_ACTIVA_PREFIX")
    assert _REGISTRY_OPS_MODULE._IS_ACTIVA("ACTIVA") is True
    assert _REGISTRY_OPS_MODULE._IS_ACTIVA("ACTIVA (ACK medido ... )") is True
    assert _REGISTRY_OPS_MODULE._IS_ACTIVA("ACTIVA: lanzado") is False


@pytest.mark.parametrize(
    ("command", "status"),
    [
        ("alta", "ACTIVA"),
        ("alta", "ACTIVA (ACK medido ... )"),
        ("asiento", "ACTIVA"),
        ("asiento", "ACTIVA (ACK medido ... )"),
    ],
    ids=[
        "alta-activa",
        "alta-activa-detalle",
        "asiento-activa",
        "asiento-activa-detalle",
    ],
)
def test_alta_asiento_status_activa_acepta_predicado(tmp_path, command, status):
    registry = tmp_path / "registry.json"
    ledger = registry.parent / "registry_changes.jsonl"
    if command == "alta":
        write_registry(registry)
        args = [
            "alta",
            "--code",
            "IM-2",
            "--role",
            "orquestadora",
            "--slot",
            "builder-2",
            "--thread-id",
            "thread-2",
            "--started",
            "2026-11-12T10:00:00+01:00",
            "--status",
            status,
            "--by",
            "test",
            "--reason",
            "test",
            "--apply",
        ]
        expected_code = "IM-2"
    else:
        write_registry(registry, [session()])
        args = [
            "asiento",
            "--code",
            "IM-1",
            "--status",
            status,
            "--by",
            "test",
            "--reason",
            "test",
            "--apply",
        ]
        expected_code = "IM-1"

    result = run_cli(registry, *args, ledger=ledger)

    assert result.returncode == 0
    data = json.loads(registry.read_text(encoding="utf-8"))
    stored = next(item for item in data["sessions"] if item["code"] == expected_code)
    assert stored["status"] == status
    assert ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_triaje_alta_requires_canonical_cell_in_dry_run_and_apply(tmp_path, apply):
    """Validate the canonical TR cell shape in both registry write modes.

    Before: a TR alta accepted any non-empty cell dictionary, including the
        legacy triador dictionary plus supervisor alias.
    During: post-cutoff TR altas using the legacy cell option are rejected by b-05.
    After: both cell-shaped inputs return rc 2 without writing in either mode.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry)
    common = [
        "alta",
        "--code",
        "TR-PROBE",
        "--role",
        "triaje",
        "--slot",
        "triaje-1",
        "--thread-id",
        "thread-probe",
        "--started",
        "2026-11-14T10:00:00+01:00",
        "--status",
        "ACTIVA",
        "--by",
        "test",
        "--reason",
        "test",
        "--lentes-previstas",
        _wot_183c_lenses_json("triaje"),
    ]
    legacy = json.dumps(
        {
            "triador": {"name": "opencode nan/gemma4 hijo"},
            "supervisor": "opencode nan/mimo-v2.6-flash",
        }
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *(common + ["--celda", legacy] + (["--apply"] if apply else [])),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()

    canonical = json.dumps(
        {
            "triador": "opencode nan/gemma4",
            "revisor": "opencode nan/mimo-v2.6-flash",
            "extra": "preserved",
        }
    )
    result = run_cli(
        registry,
        *(common + ["--celda", canonical] + (["--apply"] if apply else [])),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert "alta de triaje exige --celda-de tr" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_triaje_cell_requirements_reuse_checker_regexes_and_keep_cell_immutable(
    monkeypatch,
):
    """Keep cell outside mutable fields and source its models from checker.

    Before: registry_ops validated only that the cell was a non-empty dict.
    During: the requirement reuses the dynamically loaded checker constants
        and checks canonical textual model values.
    After: the cell remains an alta-only optional field and the IM path keeps
        its pre-existing non-empty-dict behavior.
    """
    assert "celda" not in _REGISTRY_OPS_MODULE.MUTABLE_FIELDS
    checker = _REGISTRY_OPS_MODULE._load_cell_checker()
    monkeypatch.setattr(checker, "RE_TRIADOR", re.compile(r"only-triador"))
    monkeypatch.setattr(checker, "RE_REVISOR_TR", re.compile(r"only-revisor"))
    item = {
        "role": "triaje",
        "status": "ACTIVA",
        "celda": {"triador": "only-triador", "revisor": "only-revisor"},
    }
    _REGISTRY_OPS_MODULE._validate_cell_requirements(item, require_cell=True)
    _REGISTRY_OPS_MODULE._validate_cell_requirements(
        {"role": "implantacion", "status": "ACTIVA", "celda": {"legacy": True}},
        require_cell=True,
    )


_WOT_183C_LENSES = [
    "opencode|nan/deepseek-v4-flash",
    "opencode|nan/mimo-v2.6-flash",
]
_WOT_183C_LENSES_JSON = json.dumps(_WOT_183C_LENSES)
_WOT_183C_EXAMPLE = (
    '--lentes-previstas \'["<backend>|<modelo-1>","<backend>|<modelo-2>"]\''
)


def _expected_lens_pair(document, author_family):
    """Before: ``document`` contiene la declaracion viva de la escalera.

    During: reproduce localmente el filtro ordenado de ``lentes_p34`` sin
        importar el resolver ni ninguna otra funcion productiva.
    After: devuelve las dos primeras etiquetas de familias elegibles distintas.
    """
    staircase = document["asignaciones"]["lentes_p34"]
    levels = {"base": 0, "medio": 1, "alto": 2}
    allowed = levels[staircase["nivel"]]
    excluded = set(
        document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
            "excluded_backend_keys"
        ]
    )
    backend_keys = document["ensemble_registry"]["backend_keys"]
    author_key = (author_family or "").casefold()
    seen_keys = set()
    seen_families = set()
    selected = []
    for candidate in staircase["candidatos"]:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        if not key or key in seen_keys or key in excluded:
            continue
        seen_keys.add(key)
        marker = candidate.get("cuenta_como_lente")
        explicit_coverage = isinstance(marker, dict) and bool(marker.get("messageId"))
        if candidate.get("auto_select") is False and not explicit_coverage:
            continue
        entry = backend_keys[key]
        family = entry["family"]
        family_key = family.casefold()
        if family_key == author_key or family_key in seen_families:
            continue
        entry_levels = entry.get("niveles") or [entry.get("nivel")]
        if not explicit_coverage and not any(
            levels[level] <= allowed for level in entry_levels
        ):
            continue
        selected.append(f"{entry['backend']}|{entry['model']}")
        seen_families.add(family_key)
        if len(selected) == 2:
            return selected
    raise AssertionError("la escalera no tiene dos familias elegibles")


def _wot_183c_lenses_json(role="implantacion"):
    """Derive the current planned lens pair for the role under test.

    Before: the real repository config declares the author and the lens
        staircase for this alta.
    During: resolve the author's family from the first candidate, accepting
        session candidates that expose ``familia`` without ``backend_key``.
    After: return the current first-two-family pair as CLI JSON.
    """
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    if role == "triaje":
        author_family = None
    else:
        author_candidate = document["asignaciones"]["im.builder"]["candidatos"][0]
        author_family = author_candidate.get("familia")
        if not author_family:
            author_key = author_candidate["backend_key"]
            author_family = document["ensemble_registry"]["backend_keys"][author_key][
                "family"
            ]
    return json.dumps(_expected_lens_pair(document, author_family))


def _wot_183c_later_lenses_json():
    """Derive a later valid pair for the explicit skip-reason test.

    Before: the live staircase has a current first pair and later eligible
        families whose order can be skipped only with a declared reason.
    During: remove the families selected by the current pair and reuse the
        local staircase helper for the next two distinct families.
    After: return a config-derived later pair as CLI JSON.
    """
    config_path = ROOT / ".agent" / "config" / "agents.json"
    document = json.loads(config_path.read_text(encoding="utf-8"))
    current_pair = set(json.loads(_wot_183c_lenses_json()))
    backend_keys = document["ensemble_registry"]["backend_keys"]
    current_families = set()
    for candidate in document["asignaciones"]["lentes_p34"]["candidatos"]:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        entry = backend_keys.get(key) if key else None
        if entry and f"{entry['backend']}|{entry['model']}" in current_pair:
            current_families.add(entry["family"].casefold())
    later_document = json.loads(json.dumps(document))
    later_document["asignaciones"]["lentes_p34"]["candidatos"] = [
        candidate
        for candidate in document["asignaciones"]["lentes_p34"]["candidatos"]
        if (
            backend_keys.get(
                candidate.get("backend_key") or candidate.get("registro_backend_key"),
                {},
            )
            .get("family", "")
            .casefold()
            not in current_families
        )
    ]
    return json.dumps(_expected_lens_pair(later_document, None))


def _wot_183c_alta_args(
    *, role="implantacion", started="2026-11-12T10:00:00+01:00", with_cell=True
):
    """Build a valid WOT-2026-183c alta command, optionally without its cell.

    Before: the registry is empty and the caller chooses the role, date, and
        whether the existing cell requirement is satisfied.
    During: assemble only CLI arguments; this helper never touches a file.
    After: return a command accepted by the pre-183c implementation whenever
        the new lenses declaration is not part of the scenario.
    """
    args = [
        "alta",
        "--code",
        f"{role}-183c",
        "--role",
        role,
        "--slot",
        f"{role}-slot",
        "--thread-id",
        f"thread-{role}-183c",
        "--started",
        started,
        "--status",
        "ACTIVA",
        "--by",
        "test-183c",
        "--reason",
        "lentes previstas",
    ]
    if role == "implantacion":
        args.extend(["--ticket", "WOT-2026-183c"])
    if with_cell and role == "implantacion":
        args.extend(["--celda", json.dumps({"builder": "codex"})])
    elif with_cell and role == "triaje":
        args.extend(
            [
                "--celda-de",
                "tr",
                "--orden-message-id",
                "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
                "--motivo",
                "celda TR canonica",
            ]
        )
    return args


def _assert_wot_183c_rejected_without_writes(result, registry, ledger, before):
    """Check the fail-closed write boundary shared by m-01 and m-02.

    Before: a CLI invocation was expected to reject before the mutation gate.
    During: compare registry bytes and all first backup candidates.
    After: prove rc 2 and absence of registry, backup, and ledger writes.
    """
    assert result.returncode == 2
    assert registry.read_bytes() == before
    assert not ledger.exists()
    assert not registry.with_name(registry.name + ".bak1").exists()
    assert not registry.with_name(registry.name + ".bak2").exists()


@pytest.mark.parametrize("role", ["implantacion"])
@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m01_alta_sin_lentes_rechaza_sin_escritura(tmp_path, role, apply):
    """Reject post-cutoff IM/TR altas that omit the planned lenses declaration."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(role=role),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    _assert_wot_183c_rejected_without_writes(result, registry, ledger, before)
    assert "--lentes-previstas" in result.stderr
    assert "delegate_task" in result.stderr
    assert _WOT_183C_EXAMPLE in result.stderr


@pytest.mark.parametrize(
    "raw_lenses",
    [
        [],
        ["una lente"],
        ["  Lente X ", "lente x"],
        ["lente valida", "   "],
        ["lente valida", 17],
        {"lente": "no es una lista"},
    ],
    ids=["empty", "one", "duplicates-casefold", "empty-item", "non-text", "not-list"],
)
@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m02_lista_de_lentes_invalida_rechaza_sin_escritura(
    tmp_path, raw_lenses, apply
):
    """Reject every insufficient or malformed planned-lenses JSON shape."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        json.dumps(raw_lenses),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    _assert_wot_183c_rejected_without_writes(result, registry, ledger, before)
    assert "--lentes-previstas" in result.stderr


@pytest.mark.parametrize("role", ["implantacion", "triaje"])
@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m03_alta_conforme_guarda_lentes_previstas(tmp_path, role, apply):
    """Accept two distinct planned lenses and persist the exact list on apply."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    expected_lenses = json.loads(_wot_183c_lenses_json(role))
    result = run_cli(
        registry,
        *_wot_183c_alta_args(role=role),
        "--lentes-previstas",
        json.dumps(expected_lenses),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0
    if apply:
        rows = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
        assert rows[0]["lentes_previstas"] == expected_lenses
    else:
        assert json.loads(registry.read_text(encoding="utf-8"))["sessions"] == []
        assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m04_pre_cutoff_exempts_but_unparseable_does_not(tmp_path, apply):
    """Use the shared cutoff predicate for valid and invalid started values."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    pre_cutoff = run_cli(
        registry,
        *_wot_183c_alta_args(started="2026-11-09T10:00:00+01:00"),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert pre_cutoff.returncode == 0

    if apply:
        write_registry(registry)
        if ledger.exists():
            ledger.unlink()
    unparseable = run_cli(
        registry,
        *_wot_183c_alta_args(started="no-fecha"),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert unparseable.returncode == 2
    assert "--lentes-previstas" in unparseable.stderr


@pytest.mark.parametrize("role", ["orquestadora", "supervisora"])
@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m05_roles_no_gobernados_no_exigen_lentes(tmp_path, role, apply):
    """Keep historical and governing roles exempt from the alta declaration."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(role=role),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 0


@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_183c_m06_celda_rechaza_antes_que_lentes(tmp_path, apply):
    """The existing cell rejection must win over a missing lenses declaration."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(with_cell=False),
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    _assert_wot_183c_rejected_without_writes(result, registry, ledger, before)
    assert "alta de IM/TR exige celda" in result.stderr
    assert "--lentes-previstas" not in result.stderr


def test_wot_2026_183j_rechaza_lentes_de_escalera_no_primeras(tmp_path):
    """Reject copied lenses that are eligible but not the first two."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        json.dumps(
            [
                "opencode|nan/qwen4-35b-a3b",
                "opencode|nan/deepseek-v4-flash",
            ]
        ),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert "dos primeras elegibles" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_wot_2026_183j_m102_mutated_staircase_accepts_new_rejects_old(tmp_path):
    """Before: the real agents.json defines the current lens staircase.

    During: clone the real fixture, move two eligible backend keys to the
        front of ``asignaciones.lentes_p34.candidatos``, and run four altas
        with that mutated file: one accepted, one stale rejection, and two
        inverted-front controls (without and with a motive).
    After: the dynamic assignment accepts the new pair (rc 0) and rejects the
        stale pair (rc 2, ``dos primeras elegibles``); a hardcoded staircase
        would fail this mutant-control test.
    """
    registry = tmp_path / "registry.json"
    agents = tmp_path / "agents-mutated.json"
    write_registry(registry)
    source = Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    mutated_front = ("BA273", "BA267")
    inverted_front = ("BA267", "BA273")

    def with_front(front):
        mutated = json.loads(json.dumps(document))
        candidates = mutated["asignaciones"]["lentes_p34"]["candidatos"]
        by_key = {candidate["backend_key"]: candidate for candidate in candidates}
        mutated["asignaciones"]["lentes_p34"]["candidatos"] = [
            *(by_key[key] for key in front),
            *[
                candidate
                for candidate in candidates
                if candidate["backend_key"] not in front
            ],
        ]
        return mutated

    document_mutated = with_front(mutated_front)
    assert [
        candidate["backend_key"]
        for candidate in document_mutated["asignaciones"]["lentes_p34"]["candidatos"][
            :2
        ]
    ] == list(mutated_front)
    agents.write_text(json.dumps(document_mutated), encoding="utf-8")
    common = [
        *_wot_183c_alta_args(),
        "--agents-json",
        str(agents),
    ]
    new_pair = _expected_lens_pair(document_mutated, None)
    accepted = run_cli(
        registry,
        *common,
        "--lentes-previstas",
        json.dumps(new_pair),
        ledger=tmp_path / "accepted.jsonl",
    )
    assert accepted.returncode == 0

    before_rejected = registry.read_bytes()
    rejected_ledger = tmp_path / "rejected.jsonl"
    rejected = run_cli(
        registry,
        *common,
        "--lentes-previstas",
        _WOT_183C_LENSES_JSON,
        ledger=rejected_ledger,
    )
    assert rejected.returncode == 2
    assert "dos primeras elegibles" in rejected.stderr
    assert registry.read_bytes() == before_rejected
    assert not rejected_ledger.exists()

    document_inverted = with_front(inverted_front)
    assert [
        candidate["backend_key"]
        for candidate in document_inverted["asignaciones"]["lentes_p34"]["candidatos"][
            :2
        ]
    ] == list(inverted_front)
    agents.write_text(json.dumps(document_inverted), encoding="utf-8")
    before_inverted = registry.read_bytes()
    inverted_ledger = tmp_path / "inverted.jsonl"
    inverted = run_cli(
        registry,
        *common,
        "--lentes-previstas",
        json.dumps(new_pair),
        ledger=inverted_ledger,
    )
    assert inverted.returncode == 2
    assert "dos primeras elegibles" in inverted.stderr
    assert registry.read_bytes() == before_inverted
    assert not inverted_ledger.exists()

    inverted_with_reason_ledger = tmp_path / "inverted-with-reason.jsonl"
    inverted_with_reason = run_cli(
        registry,
        *common,
        "--lentes-previstas",
        json.dumps(new_pair),
        "--lentes-previstas-motivo",
        "gate",
        ledger=inverted_with_reason_ledger,
    )
    assert inverted_with_reason.returncode == 2
    assert "debe conservar el orden de la escalera" in inverted_with_reason.stderr
    assert registry.read_bytes() == before_inverted
    assert not inverted_with_reason_ledger.exists()


def test_wot_2026_183j_m102_skips_repeated_family_from_mutated_fixture(tmp_path):
    """Before: the staircase must count at most one candidate per family.

    During: clone the real agents fixture, add a second GLM backend key after
        BA267, and move that family plus Qwen to the front of the staircase.
    After: the expected GLM/Qwen pair is accepted because the duplicate GLM
        is skipped; removing the family de-duplication makes this test fail.
    """
    registry = tmp_path / "registry.json"
    agents = tmp_path / "agents-repeated-family.json"
    write_registry(registry)
    source = Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    backend_keys = document["ensemble_registry"]["backend_keys"]
    candidates = document["asignaciones"]["lentes_p34"]["candidatos"]
    original = next(
        candidate for candidate in candidates if candidate["backend_key"] == "BA267"
    )
    duplicate_key = "BA267_DUPLICATE"
    duplicate_backend = json.loads(json.dumps(backend_keys["BA267"]))
    backend_keys[duplicate_key] = duplicate_backend
    duplicate_profile = json.loads(
        json.dumps(
            next(
                profile
                for profile in document["ensemble_profiles"].values()
                if profile.get("backend_key") == "BA267"
            )
        )
    )
    duplicate_profile["backend_key"] = duplicate_key
    document["ensemble_profiles"]["challenger_opencode_glm_flash_nan_duplicate"] = (
        duplicate_profile
    )
    duplicate_candidate = json.loads(json.dumps(original))
    duplicate_candidate["backend_key"] = duplicate_key
    ba267 = next(
        candidate for candidate in candidates if candidate["backend_key"] == "BA267"
    )
    ba273 = next(
        candidate for candidate in candidates if candidate["backend_key"] == "BA273"
    )
    document["asignaciones"]["lentes_p34"]["candidatos"] = [
        ba267,
        duplicate_candidate,
        ba273,
        *[
            candidate
            for candidate in candidates
            if candidate["backend_key"] not in {"BA267", "BA273"}
        ],
    ]
    agents.write_text(json.dumps(document), encoding="utf-8")
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--agents-json",
        str(agents),
        "--lentes-previstas",
        json.dumps(
            [
                "opencode|nan/glm5.3-flash",
                "opencode|nan/qwen4-35b-a3b",
            ]
        ),
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0


def test_wot_2026_183j_rechaza_lente_de_la_familia_autor(tmp_path):
    """Before: a TR author resolves to DeepSeek in the frozen assignment.

    During: create the hashed TR cell and request DeepSeek/MiMo as the two
        planned lenses.
    After: rc 2 rejects the author family directly because DeepSeek is not an
        eligible reviewer lens for that cell.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = _wot_183c_alta_args(role="triaje", with_cell=False)
    args.extend(
        [
            "--celda-de",
            "tr",
            "--orden-message-id",
            "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
            "--motivo",
            "celda TR canonica",
            "--lentes-previstas",
            _WOT_183C_LENSES_JSON,
        ]
    )
    result = run_cli(registry, *args, ledger=tmp_path / "ledger.jsonl")
    assert result.returncode == 2
    assert "dos primeras elegibles" in result.stderr


def test_wot_2026_183j_rechaza_motivo_de_salto_fuera_del_enum(tmp_path):
    """Before: skip reasons are a closed contract.

    During: pass a non-enumerated reason to the alta parser.
    After: rc 2 rejects the value before accepting the planned lenses.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        _WOT_183C_LENSES_JSON,
        "--lentes-previstas-motivo",
        "orden_usuario",
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 2
    assert "invalid choice" in result.stderr


def test_wot_2026_183j_rechaza_salto_ordenado_sin_motivo(tmp_path):
    """Before: a later pair can be in staircase order yet still need a reason.

    During: request MiMo/GLM in their real staircase order without a skip
        reason.
    After: rc 2 reports ``dos primeras elegibles`` rather than an order error.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        json.dumps(
            [
                "opencode|nan/mimo-v2.6-flash",
                "opencode|nan/glm5.3-flash",
            ]
        ),
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 2
    assert "dos primeras elegibles" in result.stderr


@pytest.mark.parametrize("apply", [False, True])
def test_alta_excepcion_por_orden_m8(tmp_path, apply):
    """Reject any order message used as a ladder exception until M8 exists."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry)
    before = registry.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--orden-message-id",
        "cualquier-message-id",
        "--lentes-previstas",
        json.dumps(
            [
                "opencode|nan/mimo-v2.6-flash",
                "opencode|nan/glm5.3-flash",
            ]
        ),
        "--lentes-previstas-motivo",
        "gate",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    assert result.returncode == 2
    assert (
        "excepcion M8 no disponible: el registro de ordenes del usuario no declara "
        "alcance; para otras lentes, cambia su fila del panel de asignaciones"
    ) in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_wot_2026_183j_acepta_salto_con_motivo_valido(tmp_path):
    """Accept an eligible later pair when the declared skip reason is valid."""
    registry = tmp_path / "registry.json"
    write_registry(registry)
    expected_lenses = json.loads(_wot_183c_later_lenses_json())
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        _wot_183c_later_lenses_json(),
        "--lentes-previstas-motivo",
        "gate",
        "--apply",
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0
    stored = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert stored["lentes_previstas"] == expected_lenses


def test_wot_2026_183j_legacy_cell_records_author_family_unverifiable(tmp_path):
    """A deprecated cell warns and records unknown author family, still enforcing order."""
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        _wot_183c_later_lenses_json(),
        "--lentes-previstas-motivo",
        "gate",
        "--apply",
    )
    assert result.returncode == 0
    assert "familia_autor NO VERIFICABLE" in result.stderr
    stored = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert stored["familia_autor"] == "NO VERIFICABLE"


def test_wot_2026_183j_hashed_cell_excludes_author_family(tmp_path):
    """The author family comes from the frozen assignment, never the reviewer."""
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = _wot_183c_alta_args()
    cell_index = args.index("--celda")
    del args[cell_index : cell_index + 2]
    args.extend(
        [
            "--celda-de",
            "im",
            "--orden-message-id",
            "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
            "--motivo",
            "celda canonica",
        ]
    )
    result = run_cli(registry, *args, "--apply", ledger=tmp_path / "ledger.jsonl")
    assert result.returncode == 0, result.stderr
    assert "familia_autor NO VERIFICABLE" not in result.stderr
    stored = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    config = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    author = stored["celda_asignacion"]["resolucion"]["puestos"]["im.builder"][
        "familia"
    ]
    families = {
        f"{entry['backend']}|{entry['model']}": entry["family"]
        for entry in config["ensemble_registry"]["backend_keys"].values()
        if entry.get("family")
    }
    planned = [families[lens] for lens in stored["lentes_previstas"]]
    assert len(planned) == 2
    assert author not in planned


@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_241a_alta_account_warning_never_changes_rc(
    tmp_path, monkeypatch, apply
):
    """Before: alta no observa la cuenta real del hilo.

    During: usa un almacen de prueba con cuenta preferente, refugio o ilegible,
        y una copia del panel que fija ella misma quien es titular y refugio.
    After: los tres diagnosticos se emiten y todos conservan rc 0.
    """
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    post = _REGISTRY_OPS_MODULE._load_cell_checker().ALTA_ACCOUNT_POSTS["implantacion"]
    document["asignaciones"][post]["candidatos"] = [
        {
            "tipo": "t3_session",
            "familia": "claude",
            "instanceId": instance_id,
            "cuenta": document["cuentas_claude"][instance_id],
        }
        for instance_id in ("claudeAgent_alvarovans", "claudeAgent")
    ]
    agents = tmp_path / "agents-refugio.json"
    agents.write_text(json.dumps(document), encoding="utf-8")
    store = tmp_path / "account-state.sqlite"
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        ("thread-implantacion-183c", None, "{}", "claudeAgent_alvarovans"),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(store))

    scenarios = (
        ("claudeAgent_desconocida", "cuenta-no-coincide"),
        ("claudeAgent", "cuenta-refugio"),
    )
    for index, (provider, marker) in enumerate(scenarios):
        connection = sqlite3.connect(store)
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET provider_instance_id = ? "
            "WHERE thread_id = ?",
            (provider, "thread-implantacion-183c"),
        )
        connection.commit()
        connection.close()
        registry = tmp_path / f"registry-{index}.json"
        ledger = tmp_path / f"ledger-{index}.jsonl"
        write_registry(registry)
        result = run_cli(
            registry,
            *_wot_183c_alta_args(),
            "--agents-json",
            str(agents),
            "--lentes-previstas",
            _wot_183c_lenses_json(),
            *(["--apply"] if apply else []),
            ledger=ledger,
        )
        assert result.returncode == 0
        assert marker in result.stdout or marker in result.stderr

    missing = tmp_path / "registry-missing.json"
    write_registry(missing)
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))
    result = run_cli(
        missing,
        *_wot_183c_alta_args(),
        "--lentes-previstas",
        _wot_183c_lenses_json(),
        *(["--apply"] if apply else []),
        ledger=tmp_path / "ledger-missing.jsonl",
    )
    assert result.returncode == 0
    assert "cuenta-no-medida" in result.stderr


@pytest.mark.parametrize("apply", [False, True])
def test_wot_2026_241a_alta_account_check_is_wired(tmp_path, monkeypatch, apply):
    """Before: quitar el cableado no produce la comprobacion de cuenta.

    During: espia la funcion del checker al ejecutar alta en ambos modos.
    After: cada camino de alta la invoca exactamente una vez.
    """
    calls = []
    checker = _REGISTRY_OPS_MODULE._load_cell_checker()
    monkeypatch.setattr(
        checker,
        "check_alta_cuenta",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = _wot_183c_alta_args()
    args.extend(
        [
            "--lentes-previstas",
            _wot_183c_lenses_json(),
            "--registry",
            str(registry),
            "--ledger",
            str(tmp_path / "ledger.jsonl"),
        ]
    )
    if apply:
        args.extend(["--apply", "--roster", str(tmp_path / "roster.json")])
        write_roster(tmp_path / "roster.json")
    assert _REGISTRY_OPS_MODULE.main(args) == 0
    assert len(calls) == 1


def _transfer_fixture_sessions():
    """Build live, settled, and foreign coordinator rows for traspaso tests.

    Before: no registry rows exist and the transfer contract needs both live
        IM/TR rows and protected control rows.
    During: return independent dictionaries with canonical active statuses and
        stable thread identifiers.
    After: callers can serialize the fixture without sharing mutable objects.
    """
    return [
        {
            "code": "IM-LIVE",
            "role": "implantacion",
            "threadId": "thread-im-live",
            "started": "2026-11-20T10:00:00+00:00",
            "status": "ACTIVA (trabajando)",
            "reporta_a": "CO-A",
        },
        {
            "code": "TR-LIVE",
            "role": "triaje",
            "threadId": "thread-tr-live",
            "started": "2026-11-20T10:01:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
        {
            "code": "IM-SETTLED",
            "role": "implantacion",
            "threadId": "thread-im-settled",
            "started": "2026-11-20T10:02:00+00:00",
            "status": "ASENTADA",
            "reporta_a": "CO-A",
        },
        {
            "code": "IM-OTHER",
            "role": "implantacion",
            "threadId": "thread-im-other",
            "started": "2026-11-20T10:03:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-X",
        },
    ]


def _write_transfer_comms_ledger(path, sessions, incoming="CO-B", **overrides):
    rows = []
    for item in sessions:
        if item.get("role") not in ("implantacion", "triaje"):
            continue
        if item.get("reporta_a") != "CO-A" or item.get("status") not in {
            "ACTIVA",
            "ACTIVA (trabajando)",
        }:
            continue
        row = {
            "resultado": "enviado",
            "mensaje_id": f"traspaso-{item['code']}-{incoming}",
            "a": item["threadId"],
        }
        row.update(overrides.get(item["code"], {}))
        rows.append(row)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_traspaso_dry_run_inventories_live_rows_without_writing(tmp_path):
    """D-02/H1/H2/H3: dry-run lists only live rows and preserves bytes."""
    registry = tmp_path / "registry.json"
    write_registry(registry, _transfer_fixture_sessions())
    before = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
    )

    assert result.returncode == 0, result.stderr
    assert "codigo" in result.stdout and "threadId" in result.stdout
    assert "IM-LIVE" in result.stdout and "thread-im-live" in result.stdout
    assert "TR-LIVE" in result.stdout and "thread-tr-live" in result.stdout
    assert "traspaso-IM-LIVE-CO-B" in result.stdout
    assert "traspaso-TR-LIVE-CO-B" in result.stdout
    assert "IM-SETTLED" not in result.stdout
    assert "IM-OTHER" not in result.stdout
    assert registry.read_bytes() == before
    assert not (tmp_path / "registry_changes.jsonl").exists()


def test_traspaso_apply_changes_only_live_rows_and_logs_each(tmp_path):
    """D-02/H2/H3: apply uses CO codes and one audit row per live session."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    rows = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    by_code = {item["code"]: item for item in rows}
    assert by_code["IM-LIVE"]["reporta_a"] == "CO-B"
    assert by_code["TR-LIVE"]["reporta_a"] == "CO-B"
    assert by_code["IM-LIVE"]["reporta_a"] != by_code["IM-LIVE"]["threadId"]
    assert by_code["IM-SETTLED"]["reporta_a"] == "CO-A"
    assert by_code["IM-OTHER"]["reporta_a"] == "CO-X"
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(changes) == 2
    assert all(row["change"] == "traspaso" for row in changes)
    assert {row["detail"] for row in changes} == {
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B aviso=EXENTO",
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B aviso=EXENTO",
    }


def test_530a_t01_exempt_session_is_written_in_the_log(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert {row["detail"] for row in changes} == {
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B aviso=EXENTO",
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B aviso=EXENTO",
    }


def test_530a_t02_notified_session_keeps_todays_detail(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    sessions = _transfer_fixture_sessions()
    write_registry(registry, sessions)
    write_roster(roster)
    _write_transfer_comms_ledger(comms, sessions)

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert {row["detail"] for row in changes} == {
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B",
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B",
    }


def test_530a_t03_mixed_each_session_gets_its_own(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    sessions = _transfer_fixture_sessions()
    write_registry(registry, sessions)
    write_roster(roster)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-TR-LIVE-CO-B",
                "a": "thread-tr-live",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert {row["detail"] for row in changes} == {
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B aviso=EXENTO",
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B",
    }


def test_530a_t04_session_appearing_inside_the_lock_has_no_mark(tmp_path, monkeypatch):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-TR-LIVE-CO-B",
                "a": "thread-tr-live",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    real_states = _REGISTRY_OPS_MODULE._traspaso_aviso_states

    def wrapped_states(*args, **kwargs):
        states = real_states(*args, **kwargs)
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["sessions"].append(
            {
                "code": "IM-LATE",
                "role": "implantacion",
                "threadId": "thread-im-late",
                "started": "2026-11-20T10:05:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-A",
            }
        )
        write_registry(registry, data["sessions"])
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped_states)
    result = _REGISTRY_OPS_MODULE.main(
        [
            "traspaso",
            "--de",
            "CO-A",
            "--a",
            "CO-B",
            "--by",
            "tester",
            "--reason",
            "handoff",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--comms-ledger",
            str(comms),
            "--roster",
            str(roster),
            "--apply",
            "--sin-aviso",
            "IM-LIVE",
        ]
    )

    assert result == 0
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    details = {row["detail"] for row in changes}
    assert (
        "code=IM-LATE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LATE-CO-B"
        in details
    )
    assert (
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B aviso=EXENTO"
        in details
    )
    assert (
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B"
        in details
    )


def test_530a_t05_dry_run_is_unchanged(tmp_path):
    registry = tmp_path / "registry.json"
    changes = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    write_registry(registry, _transfer_fixture_sessions())
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-LIVE-CO-B",
                "a": "thread-im-live",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    before = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--sin-aviso",
        "TR-LIVE",
        ledger=changes,
        comms_ledger=comms,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "codigo\tthreadId\treporta_a\tstatus\tmensaje_id\taviso\n"
        "IM-LIVE\tthread-im-live\tCO-A\tACTIVA (trabajando)\t"
        "traspaso-IM-LIVE-CO-B\tok\n"
        "TR-LIVE\tthread-tr-live\tCO-A\tACTIVA\t"
        "traspaso-TR-LIVE-CO-B\tEXENTO\n"
    )
    assert registry.read_bytes() == before

    assert not changes.exists()


def test_traspaso_apply_blocks_live_canonical_suite(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    paths = _REGISTRY_OPS_MODULE._coordination.resolve_coordination_paths(tmp_path)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(tmp_path / "other"),
                "worktree": str(tmp_path / "other"),
                "level": "all",
            }
        ),
        encoding="utf-8",
    )
    before = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode != 0
    assert "suite canonica" in result.stderr.casefold()
    assert registry.read_bytes() == before
    assert not ledger.exists()


def test_traspaso_apply_records_forced_suite_override(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    paths = _REGISTRY_OPS_MODULE._coordination.resolve_coordination_paths(tmp_path)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(tmp_path / "other"),
                "worktree": str(tmp_path / "other"),
                "level": "all",
            }
        ),
        encoding="utf-8",
    )

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--force-rotacion-con-suite-viva",
        "motivo fixture",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    changes = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert all(
        row["forced_suite_override"]["motivo"] == "motivo fixture" for row in changes
    )
    assert all(row["forced_suite_override"]["actor"] == "tester" for row in changes)
    assert all(row["forced_suite_override"]["ts"] for row in changes)


def test_traspaso_apply_allows_unit_suite(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    paths = _REGISTRY_OPS_MODULE._coordination.resolve_coordination_paths(tmp_path)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(tmp_path / "other"),
                "worktree": str(tmp_path / "other"),
                "level": "unit",
            }
        ),
        encoding="utf-8",
    )

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    rows = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    assert {
        row["reporta_a"] for row in rows if row["code"] in {"IM-LIVE", "TR-LIVE"}
    } == {"CO-B"}


def test_traspaso_apply_missing_level_blocks_fail_closed(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    paths = _REGISTRY_OPS_MODULE._coordination.resolve_coordination_paths(tmp_path)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(tmp_path / "other"),
                "worktree": str(tmp_path / "other"),
            }
        ),
        encoding="utf-8",
    )

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode != 0
    assert "suite canonica" in result.stderr.casefold()
    assert not ledger.exists()


def test_traspaso_apply_requires_and_accepts_valid_comms_ledger(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    sessions = _transfer_fixture_sessions()
    write_registry(registry, sessions)
    write_roster(roster)
    _write_transfer_comms_ledger(comms, sessions)
    before_comms = comms.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 0, result.stderr
    assert {
        row["reporta_a"]
        for row in json.loads(registry.read_text(encoding="utf-8"))["sessions"]
        if row["code"] in {"IM-LIVE", "TR-LIVE"}
    } == {"CO-B"}
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2
    assert comms.read_bytes() == before_comms


@pytest.mark.parametrize(
    "ledger_rows",
    [
        [
            {
                "resultado": "pendiente",
                "mensaje_id": "traspaso-IM-LIVE-CO-B",
                "a": "thread-im-live",
            }
        ],
        [{"resultado": "enviado", "mensaje_id": "otro", "a": "thread-im-live"}],
        [{"resultado": "enviado", "mensaje_id": "traspaso-IM-LIVE-CO-B", "a": "otro"}],
    ],
)
def test_traspaso_apply_rejects_invalid_notice_without_writing(tmp_path, ledger_rows):
    registry = tmp_path / "registry.json"
    changes = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms_ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text(
        "".join(json.dumps(row) + "\n" for row in ledger_rows), encoding="utf-8"
    )
    before_registry = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        ledger=changes,
        comms_ledger=comms,
        roster=roster,
    )

    assert result.returncode == 2
    assert "IM-LIVE" in result.stderr and "traspaso-IM-LIVE-CO-B" in result.stderr
    assert registry.read_bytes() == before_registry
    assert not changes.exists()


def test_traspaso_apply_without_comms_ledger_fails_closed(tmp_path):
    registry = tmp_path / "registry.json"
    changes = tmp_path / "registry_changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    before_registry = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        ledger=changes,
        roster=roster,
    )

    assert result.returncode == 2
    assert "--comms-ledger" in result.stderr
    assert registry.read_bytes() == before_registry
    assert not changes.exists()


def test_traspaso_apply_rejects_missing_or_unreadable_comms_ledger(tmp_path):
    """m-02/(b)/(vi): ledger ausente o con lineas no-JSON falla cerrado."""
    registry = tmp_path / "registry.json"
    changes = tmp_path / "registry_changes.jsonl"
    roster = tmp_path / "roster.json"
    missing_comms = tmp_path / "missing_comms_ledger.jsonl"
    unreadable_comms = tmp_path / "unreadable_comms_ledger.jsonl"
    unreadable_comms.write_text("not-json\n", encoding="utf-8")
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    before_registry = registry.read_bytes()

    for comms in (missing_comms, unreadable_comms):
        result = run_cli(
            registry,
            "traspaso",
            "--de",
            "CO-A",
            "--a",
            "CO-B",
            "--by",
            "tester",
            "--reason",
            "handoff",
            "--apply",
            ledger=changes,
            comms_ledger=comms,
            roster=roster,
        )
        assert result.returncode == 2, result.stderr
        assert "ilegible" in result.stderr
        assert registry.read_bytes() == before_registry
        assert not changes.exists()


def test_traspaso_sin_aviso_rejects_unknown_and_duplicate_codes(tmp_path):
    for exemptions in (("IM-UNKNOWN",), ("IM-LIVE", "IM-LIVE")):
        registry = tmp_path / ("registry-" + str(len(exemptions)) + ".json")
        changes = registry.with_name(registry.stem + "-changes.jsonl")
        roster = registry.with_name(registry.stem + "-roster.json")
        write_registry(registry, _transfer_fixture_sessions())
        write_roster(roster)
        args = [
            "traspaso",
            "--de",
            "CO-A",
            "--a",
            "CO-B",
            "--by",
            "tester",
            "--reason",
            "handoff",
            "--apply",
            "--sin-aviso",
            exemptions[0],
        ]
        if len(exemptions) == 2:
            args.extend(["--sin-aviso", exemptions[1]])
        result = run_cli(registry, *args, ledger=changes, roster=roster)
        assert result.returncode == 2
        assert not changes.exists()


def test_traspaso_dry_run_reports_notice_states_without_writing(tmp_path):
    registry = tmp_path / "registry.json"
    comms = tmp_path / "comms_ledger.jsonl"
    sessions = _transfer_fixture_sessions()
    sessions.append(
        {
            "code": "TR-MISSING",
            "role": "triaje",
            "threadId": "thread-tr-missing",
            "started": "2026-11-20T10:04:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        }
    )
    write_registry(registry, sessions)
    _write_transfer_comms_ledger(comms, sessions)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-LIVE-CO-B",
                "a": "thread-im-live",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    before = registry.read_bytes()

    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--sin-aviso",
        "TR-LIVE",
        "--comms-ledger",
        str(comms),
    )

    assert result.returncode == 0, result.stderr
    assert "codigo\tthreadId\treporta_a\tstatus\tmensaje_id\taviso" in result.stdout
    assert (
        "IM-LIVE\tthread-im-live\tCO-A\tACTIVA (trabajando)\ttraspaso-IM-LIVE-CO-B\tok"
        in result.stdout
    )
    assert (
        "TR-LIVE\tthread-tr-live\tCO-A\tACTIVA\ttraspaso-TR-LIVE-CO-B\tEXENTO"
        in result.stdout
    )
    assert (
        "TR-MISSING\tthread-tr-missing\tCO-A\tACTIVA\ttraspaso-TR-MISSING-CO-B\tFALTA"
        in result.stdout
    )
    assert registry.read_bytes() == before


@pytest.mark.parametrize("apply", [False, True])
def test_asiento_reporta_a_rejects_live_im_or_triaje(apply, tmp_path):
    """D-02/H4: live IM/TR reassignment must use traspaso."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry, _transfer_fixture_sessions())
    kwargs = {"ledger": ledger}
    if apply:
        roster = tmp_path / "roster.json"
        write_roster(roster)
        kwargs["roster"] = roster

    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-LIVE",
        "--reporta-a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "wrong route",
        *(["--apply"] if apply else []),
        **kwargs,
    )

    assert result.returncode != 0
    assert "traspaso" in result.stderr.casefold()
    assert (
        json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]["reporta_a"]
        == "CO-A"
    )


def test_wot146n_b5_alta_im_exige_ticket_sin_escribir_y_tr_no(tmp_path):
    """B5/D4: IM exige ticket antes de cualquier escritura; TR conserva compatibilidad."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    write_registry(registry)
    common = [
        "alta",
        "--code",
        "IM-146N",
        "--role",
        "implantacion",
        "--slot",
        "im-146n",
        "--thread-id",
        "thread-im-146n",
        "--started",
        "2026-11-09T10:00:00+00:00",
        "--status",
        "ACTIVA",
        "--celda",
        '{"builder":"codex"}',
        "--by",
        "test",
        "--reason",
        "wot146n",
    ]
    before = registry.read_bytes()
    rejected = run_cli(
        registry, *common, ledger=ledger, roster=tmp_path / "roster.json"
    )
    assert rejected.returncode != 0
    assert registry.read_bytes() == before and not ledger.exists()

    accepted = run_cli(
        registry,
        *common,
        "--ticket",
        "WOT-2026-146n",
        "--apply",
        ledger=ledger,
    )
    assert accepted.returncode == 0
    assert (
        json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]["ticket"]
        == "WOT-2026-146n"
    )

    tr_registry = tmp_path / "tr-registry.json"
    write_registry(tr_registry)
    tr = run_cli(
        tr_registry,
        "alta",
        "--code",
        "TR-146N",
        "--role",
        "triaje",
        "--slot",
        "tr-146n",
        "--thread-id",
        "thread-tr-146n",
        "--started",
        "2026-11-09T10:00:00+00:00",
        "--status",
        "ACTIVA",
        "--celda",
        '{"triador":"opencode nan/gemma4","revisor":"opencode nan/mimo-v2.6-flash"}',
        "--by",
        "test",
        "--reason",
        "wot146n",
    )
    assert tr.returncode == 0


def test_wot146n_alta_rechaza_ticket_distinto_del_brief_real(tmp_path):
    """D4: el nombre real BRIEF_IM<n>_<NNNx>_ contradice a --ticket y no se escribe."""
    registry = tmp_path / "registry.json"
    write_registry(registry)
    before = registry.read_bytes()
    args = _wot_183c_alta_args(role="implantacion", with_cell=True)
    args += ["--lentes-previstas", _WOT_183C_LENSES_JSON]
    args += ["--brief", "diseno/im1/BRIEF_IM1_200a_revision_v1.md", "--apply"]
    result = run_cli(
        registry, *args, ledger=tmp_path / "l.jsonl", roster=tmp_path / "r.json"
    )
    assert result.returncode != 0
    assert "no coincide" in result.stdout + result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize("brief_ticket, rc_ok", [("256", True), ("257", False)])
def test_wot146n_alta_acepta_ticket_sin_letra(tmp_path, brief_ticket, rc_ok):
    """D4: WOT-2026-256 es un id real; el brief debe seguir siendo coherente."""
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = _wot_183c_alta_args(role="implantacion", with_cell=True)
    args[args.index("--ticket") + 1] = "WOT-2026-256"
    args += ["--lentes-previstas", _wot_183c_lenses_json()]
    args += ["--brief", f"diseno/im/BRIEF_IM417_{brief_ticket}_v1.md"]  # dry-run
    result = run_cli(
        registry, *args, ledger=tmp_path / "l.jsonl", roster=tmp_path / "r.json"
    )
    assert (result.returncode == 0) is rc_ok, result.stdout + result.stderr
    if not rc_ok:
        assert "no coincide" in result.stdout + result.stderr


def _183n_load_module(name):
    """Carga una copia aislada de registry_ops para una prueba.

    Before: ``SCRIPT`` apunta al modulo de produccion sin ejecutarlo como orden.
    During: importa el fichero con ``importlib`` en el proceso de pytest.
    After: devuelve el modulo cargado para aplicar monkeypatches locales.
    """
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _183n_alta_args(registry, ledger, roster):
    """Construye los argumentos canonicos de la alta de IM-2.

    Before: las tres rutas temporales existen o se crearan por la fixture.
    During: compone la misma alta solicitada por el encargo.
    After: devuelve una lista lista para ``module.main``.
    """
    return [
        "alta",
        "--code",
        "IM-2",
        "--role",
        "orquestadora",
        "--slot",
        "slot-2",
        "--thread-id",
        "thread-2",
        "--started",
        "now",
        "--status",
        "ACTIVE",
        "--by",
        "b",
        "--reason",
        "r",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]


def _183n_patch_replace(monkeypatch, module, registry, failures, error, calls) -> None:
    """Configura un replace controlado para una prueba aislada.

    Before: ``registry`` existe y ``module.Path.replace`` es el metodo real.
    During: falla solo el destino del registro el numero solicitado de veces y
        registra cada llamada, dejando pasar la rotacion de copias.
    After: el monkeypatch queda instalado hasta que pytest lo revierta.
    """
    real_replace = module.Path.replace
    remaining = [failures]

    def replace(self, target):
        if str(target) == str(registry):
            calls.append(1)
            if len(calls) > 100:
                raise AssertionError("reintento sin tope")
            if remaining[0] == -1 or remaining[0] > 0:
                if remaining[0] > 0:
                    remaining[0] -= 1
                raise error
        return real_replace(self, target)

    monkeypatch.setattr(module.Path, "replace", replace)


def test_183n_transient_replace_failure_does_not_fail_alta(
    tmp_path, monkeypatch
) -> None:
    """Reintenta un replace ocupado y completa una alta.

    Before: el registry contiene IM-1 y el replace del registro fallara una vez.
    During: ejecuta ``alta`` con ``--apply`` en rutas temporales y captura las
        esperas sin dormir.
    After: retorna rc 0, conserva ambas sesiones, una fila y ningun temporal.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    module = _183n_load_module("registry_ops_183n_transient_alta")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch, module, registry, 1, PermissionError("registro ocupado"), calls
    )
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(_183n_alta_args(registry, ledger, roster))

    assert result == 0
    assert {row["code"] for row in json.loads(registry.read_text())["sessions"]} == {
        "IM-1",
        "IM-2",
    }
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert waits == [module.REPLACE_DELAY_S]
    assert not registry.with_name("registry.json.tmp").exists()


def test_183n_exhausted_replace_returns_rc7_and_says_what_happened(
    tmp_path, monkeypatch, capsys
) -> None:
    """Expone rc 7 cuando el registro permanece ocupado.

    Before: el registry contiene IM-1 y todos los reemplazos fallaran.
    During: ejecuta ``alta`` con ``--apply`` sobre temporales y deja que main
        convierta RegistryReplaceError en su codigo y diagnostico.
    After: retorna rc 7, conserva el registro, la fila y el mensaje de reintento
        seguro, sin dejar el temporal.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    module = _183n_load_module("registry_ops_183n_exhausted_alta")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch, module, registry, -1, PermissionError("registro ocupado"), calls
    )
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(_183n_alta_args(registry, ledger, roster))

    stderr = capsys.readouterr().err
    assert result == 7
    assert registry.read_bytes() == before
    assert not registry.with_name("registry.json.tmp").exists()
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert "la fila quedo en el libro" in stderr
    assert "el registro no cambio" in stderr
    assert "repetir es seguro" in stderr
    assert "segunda fila" in stderr
    assert len(calls) == module.REPLACE_ATTEMPTS
    assert waits == [module.REPLACE_DELAY_S] * (module.REPLACE_ATTEMPTS - 1)


def test_183n_replace_retry_is_bounded(tmp_path, monkeypatch) -> None:
    """Limita el replace a los intentos contratados.

    Before: el registro existe y el destino rechaza cada replace.
    During: llama directamente a ``_write_registry`` con un payload nuevo y
        captura RegistryReplaceError sin ejecutar una orden del modulo.
    After: rc 7, exactamente diez llamadas, nueve esperas y ningun temporal.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry, [session()])
    before = registry.read_bytes()
    module = _183n_load_module("registry_ops_183n_bounded")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch, module, registry, -1, PermissionError("registro ocupado"), calls
    )
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    with pytest.raises(module.RegistryReplaceError) as caught:
        module._write_registry(registry, {"sessions": [session("IM-2")]})

    assert caught.value.code == 7
    assert len(calls) == module.REPLACE_ATTEMPTS
    assert waits == [module.REPLACE_DELAY_S] * (module.REPLACE_ATTEMPTS - 1)
    assert not registry.with_name("registry.json.tmp").exists()
    assert registry.read_bytes() == before


def test_183n_other_oserror_is_not_retried(tmp_path, monkeypatch) -> None:
    """No reintenta errores OSError distintos de PermissionError.

    Before: el registro existe y replace lanzara ENOSPC.
    During: ejecuta una alta aplicada con la ruta de reemplazo controlada.
    After: retorna rc 2 con una sola llamada, sin espera ni temporal.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    module = _183n_load_module("registry_ops_183n_other_oserror")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch,
        module,
        registry,
        -1,
        OSError(errno.ENOSPC, "sin espacio"),
        calls,
    )
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(_183n_alta_args(registry, ledger, roster))

    assert result == 2
    assert len(calls) == 1
    assert waits == []
    assert not registry.with_name("registry.json.tmp").exists()
    assert registry.read_bytes() == before


def test_183n_permission_error_before_replace_is_not_retried(
    tmp_path, monkeypatch
) -> None:
    """No reintenta un PermissionError ocurrido en fsync.

    Before: el temporal se podra abrir pero fsync lanzara PermissionError.
    During: ejecuta una alta aplicada con fsync interceptado y replace contado.
    After: retorna rc 2, no llama a replace, no espera y limpia el temporal.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    module = _183n_load_module("registry_ops_183n_fsync_permission")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch, module, registry, 0, PermissionError("no reemplazar"), calls
    )

    def failing_fsync(fd):
        raise PermissionError("temporal bloqueado")

    monkeypatch.setattr(module.os, "fsync", failing_fsync)
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(_183n_alta_args(registry, ledger, roster))

    assert result == 2
    assert calls == []
    assert waits == []
    assert not registry.with_name("registry.json.tmp").exists()
    assert registry.read_bytes() == before


def test_183n_retries_do_not_repeat_row_or_rotation(tmp_path, monkeypatch) -> None:
    """No duplica ledger ni rotacion al reintentar el replace.

    Before: el registry tiene un backup previo y el replace fallara dos veces.
    During: ejecuta una alta aplicada y cuenta las llamadas a la rotacion.
    After: hay una fila, una rotacion, bak1 contiene el registry previo y bak2
        conserva el backup anterior, sin bak3.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    before = registry.read_bytes()
    bak1 = registry.with_name("registry.json.bak1")
    bak2 = registry.with_name("registry.json.bak2")
    bak3 = registry.with_name("registry.json.bak3")
    bak1.write_bytes(b"previous-backup")
    module = _183n_load_module("registry_ops_183n_no_duplicates")
    calls = []
    waits = []
    rotations = []
    _183n_patch_replace(
        monkeypatch, module, registry, 2, PermissionError("registro ocupado"), calls
    )
    real_rotate = module._rotate_backups

    def rotate(path, current):
        rotations.append(1)
        return real_rotate(path, current)

    monkeypatch.setattr(module, "_rotate_backups", rotate)
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(_183n_alta_args(registry, ledger, roster))

    assert result == 0
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert rotations == [1]
    assert bak1.read_bytes() == before
    assert bak2.read_bytes() == b"previous-backup"
    assert not bak3.exists()
    assert waits == [module.REPLACE_DELAY_S, module.REPLACE_DELAY_S]


def test_183n_replace_wait_is_shorter_than_lock_wait() -> None:
    """Mantiene el backoff de replace por debajo del backoff del lock.

    Before: el modulo define ambos pares de constantes.
    During: compara las esperas maximas contratadas sin ejecutar I/O.
    After: la espera total de replace es estrictamente menor.
    """
    module = _183n_load_module("registry_ops_183n_waits")

    assert (module.REPLACE_ATTEMPTS - 1) * module.REPLACE_DELAY_S < (
        module.LOCK_ATTEMPTS - 1
    ) * module.LOCK_DELAY_S


def test_183n_transient_replace_failure_does_not_fail_nota(
    tmp_path, monkeypatch
) -> None:
    """Reintenta un replace ocupado y completa una nota.

    Before: el registry contiene IM-1 y el replace fallara una vez.
    During: ejecuta ``nota`` con ``--apply`` en rutas temporales y captura la
        espera sin dormir.
    After: retorna rc 0, conserva una fila y deja la nota escrita.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [session()])
    write_roster(roster)
    module = _183n_load_module("registry_ops_183n_transient_nota")
    calls = []
    waits = []
    _183n_patch_replace(
        monkeypatch, module, registry, 1, PermissionError("registro ocupado"), calls
    )
    monkeypatch.setattr(module.time, "sleep", lambda delay: waits.append(delay))

    result = module.main(
        [
            "nota",
            "--code",
            "IM-1",
            "--nota",
            "x",
            "--by",
            "b",
            "--reason",
            "r",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--apply",
        ]
    )

    data = json.loads(registry.read_text(encoding="utf-8"))
    assert result == 0
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    assert data["sessions"][0]["nota"] == "x"
    assert waits == [module.REPLACE_DELAY_S]


def test_183n_both_exit_code_lists_name_rc7() -> None:
    """Documenta rc 7 en el modulo y en main.

    Before: el modulo contiene la documentacion de codigos de salida.
    During: carga el modulo y normaliza el docstring de main.
    After: hay dos menciones de siete codigos, ninguna de seis y la frase rc 7.
    """
    module = _183n_load_module("registry_ops_183n_docstrings")

    assert "7 = " in module.__doc__
    main_doc = " ".join(module.main.__doc__.split())
    assert main_doc.count("siete codigos") == 2
    assert "seis codigos" not in main_doc
    assert "El codigo 7 indica" in main_doc


def test_200b_g08_alta_usa_modelos_congelados_en_panel_y_opciones(tmp_path):
    """Before: la celda congela autor y revisor con modelos concretos.
    During: se calcula el panel y sus opciones desde un agents.json aislado.
    After: Opus permite Sonnet, Sonnet fuerza DeepSeek y una celda sin modelos
        conserva el rechazo por familia.
    """
    module = _183n_load_module("registry_ops_200b_g08")
    real = json.loads(
        module._load_assignment_resolver().DEFAULT_AGENTS_JSON.read_text(
            encoding="utf-8"
        )
    )
    document = panel_con_sonnet_200b(real)
    agents_path = tmp_path / "agents.json"
    agents_path.write_text(json.dumps(document), encoding="utf-8")

    def item(reviewer_model):
        posts = {
            "im.builder": {"familia": "codex", "model": "gpt-5.6-luna"},
            "im.revisor": {"familia": "claude", "model": reviewer_model},
        }
        return {"celda_asignacion": {"resolucion": {"puestos": posts}}}

    expected_opus = module._validate_lentes_previstas(
        "implantacion",
        "2026-12-20",
        None,
        item=item("claude-opus-5-6"),
        agents_json=agents_path,
    )
    assert expected_opus == ["opencode|nan/qwen4-35b-a3b", "claude|claude-sonnet-5-6"]
    _document, _assignments, _panel, options = module._resolve_lens_panel(
        agents_path, item("claude-opus-5-6"), "implantacion"
    )
    assert any(
        option["model"] == "claude-sonnet-5-6" for option in options["verificador"]
    )
    accepted = module._validate_lentes_previstas(
        "implantacion",
        "2026-12-20",
        json.dumps(expected_opus),
        item=item("claude-opus-5-6"),
        agents_json=agents_path,
        skip_reason="gate",
    )
    assert accepted == expected_opus

    expected_sonnet = module._validate_lentes_previstas(
        "implantacion",
        "2026-12-20",
        None,
        item=item("claude-sonnet-5-6"),
        agents_json=agents_path,
    )
    assert expected_sonnet == [
        "opencode|nan/qwen4-35b-a3b",
        "opencode|nan/deepseek-v4-flash",
    ]
    _document, _assignments, _panel, options = module._resolve_lens_panel(
        agents_path, item("claude-sonnet-5-6"), "implantacion"
    )
    assert all(
        option["model"] != "claude-sonnet-5-6" for option in options["verificador"]
    )
    with pytest.raises(module.RegistryError):
        module._validate_lentes_previstas(
            "implantacion",
            "2026-12-20",
            json.dumps(["opencode|nan/qwen4-35b-a3b", "claude|claude-sonnet-5-6"]),
            item=item("claude-sonnet-5-6"),
            agents_json=agents_path,
            skip_reason="gate",
        )

    old_row = item(None)
    _document, _assignments, _panel, old_options = module._resolve_lens_panel(
        agents_path, old_row, "implantacion"
    )
    assert all(
        option["model"] != "claude-sonnet-5-6" for option in old_options["verificador"]
    )
    with pytest.raises(module.RegistryError):
        module._validate_lentes_previstas(
            "implantacion",
            "2026-12-20",
            json.dumps(["opencode|nan/qwen4-35b-a3b", "claude|claude-sonnet-5-6"]),
            item=old_row,
            agents_json=agents_path,
            skip_reason="gate",
        )


def _transfer_snapshot(registry, ledger):
    """Toma una foto byte a byte del registry y del ledger."""
    return (
        registry.read_bytes(),
        ledger.exists(),
        ledger.read_bytes() if ledger.exists() else None,
    )


def _transfer_rows_with_extra():
    """Construye las filas base con una IM y una TR vivas adicionales."""
    rows = _transfer_fixture_sessions()
    return [
        rows[0],
        {
            "code": "IM-EXTRA",
            "role": "implantacion",
            "threadId": "thread-im-extra",
            "started": "2026-11-20T10:04:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
        rows[1],
        {
            "code": "TR-EXTRA",
            "role": "triaje",
            "threadId": "thread-tr-extra",
            "started": "2026-11-20T10:05:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
        rows[2],
        rows[3],
    ]


def _transfer_cli_args():
    """Devuelve los argumentos comunes de una prueba de traspaso."""
    return (
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
    )


def _transfer_apply_details(ledger):
    """Extrae el detalle ordenado de un ledger de cambios."""
    return [json.loads(line)["detail"] for line in ledger.read_text().splitlines()]


def test_226j_c02_puesto_im_moves_only_im(tmp_path):
    """C02: el puesto IM limita la mutacion a IM."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, [rows[0], rows[1]])
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--puesto",
        "IM",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 0, result.stderr
    assert _transfer_apply_details(ledger) == [
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B",
        "code=IM-EXTRA reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-EXTRA-CO-B",
    ]
    current = json.loads(registry.read_text())["sessions"]
    assert [row.get("reporta_a") for row in current] == [
        "CO-B",
        "CO-B",
        "CO-A",
        "CO-A",
        "CO-A",
        "CO-X",
    ]


def test_226j_c03_puesto_tr_moves_only_tr(tmp_path):
    """C03: el puesto TR limita la mutacion a TR."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, [rows[2], rows[3]])
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--puesto",
        "TR",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 0, result.stderr
    assert _transfer_apply_details(ledger) == [
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B",
        "code=TR-EXTRA reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-EXTRA-CO-B",
    ]
    current = json.loads(registry.read_text())["sessions"]
    assert [row.get("reporta_a") for row in current] == [
        "CO-A",
        "CO-A",
        "CO-B",
        "CO-B",
        "CO-A",
        "CO-X",
    ]


def test_226j_c04_both_puestos_equal_no_selector(tmp_path):
    """C04: ambos puestos reproducen exactamente el modo historico."""
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    rows = _transfer_rows_with_extra()
    outputs = []
    sessions = []
    for folder, args in ((left, ("--puesto", "IM", "--puesto", "TR")), (right, ())):
        registry = folder / "registry.json"
        ledger = folder / "changes.jsonl"
        comms = folder / "comms.jsonl"
        write_registry(registry, rows)
        _write_transfer_comms_ledger(comms, rows)
        result = run_cli(
            registry,
            *_transfer_cli_args(),
            *args,
            "--apply",
            ledger=ledger,
            comms_ledger=comms,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(_transfer_apply_details(ledger))
        sessions.append(json.loads(registry.read_text())["sessions"])
    assert outputs[0] == outputs[1]
    assert sessions[0] == sessions[1]
    rows_no_live = [
        row
        for row in rows
        if row["code"] not in {"IM-LIVE", "TR-LIVE", "IM-EXTRA", "TR-EXTRA"}
    ]
    for folder, args in ((left, ("--puesto", "IM", "--puesto", "TR")), (right, ())):
        registry = folder / "empty.json"
        write_registry(registry, rows_no_live)
        result = run_cli(registry, *_transfer_cli_args(), *args, "--apply")
        assert result.returncode == 0
        assert result.stdout == "traspaso: no hay IM/TR vivas que reporten a CO-A\n"


def test_226j_c05_puesto_filters_by_role_not_code_prefix(tmp_path):
    """C05: el filtro usa role y no el prefijo del codigo."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = [
        {
            "code": "TR-RARA",
            "role": "implantacion",
            "threadId": "t1",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
        {
            "code": "IM-RARA",
            "role": "triaje",
            "threadId": "t2",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
    ]
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--puesto",
        "IM",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 0, result.stderr
    assert _transfer_apply_details(ledger) == [
        "code=TR-RARA reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-RARA-CO-B"
    ]
    assert [
        row["reporta_a"] for row in json.loads(registry.read_text())["sessions"]
    ] == ["CO-B", "CO-A"]


@pytest.mark.parametrize(
    "selector", [("--puesto", "IM"), ("--codigo", "TR-EXTRA", "--codigo", "IM-EXTRA")]
)
def test_226j_c06_dry_run_lists_only_selection(tmp_path, selector):
    """C06: el ensayo lista solo la seleccion en orden del registry."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    before = _transfer_snapshot(registry, ledger)
    result = run_cli(registry, *_transfer_cli_args(), *selector)
    assert result.returncode == 0, result.stderr
    expected = "codigo\tthreadId\treporta_a\tstatus\tmensaje_id\n"
    if selector[0] == "--puesto":
        expected += "IM-LIVE\tthread-im-live\tCO-A\tACTIVA (trabajando)\ttraspaso-IM-LIVE-CO-B\nIM-EXTRA\tthread-im-extra\tCO-A\tACTIVA\ttraspaso-IM-EXTRA-CO-B\n"
    else:
        expected += "IM-EXTRA\tthread-im-extra\tCO-A\tACTIVA\ttraspaso-IM-EXTRA-CO-B\nTR-EXTRA\tthread-tr-extra\tCO-A\tACTIVA\ttraspaso-TR-EXTRA-CO-B\n"
    assert result.stdout == expected
    assert _transfer_snapshot(registry, ledger) == before


def test_226j_c07_codigo_moves_only_requested(tmp_path):
    """C07: codigo mueve solo los codigos pedidos."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, [rows[0], rows[3]])
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--codigo",
        "TR-EXTRA",
        "--codigo",
        "IM-LIVE",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 0, result.stderr
    assert _transfer_apply_details(ledger) == [
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B",
        "code=TR-EXTRA reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-EXTRA-CO-B",
    ]
    assert [
        row["reporta_a"] for row in json.loads(registry.read_text())["sessions"]
    ] == ["CO-B", "CO-A", "CO-A", "CO-B", "CO-A", "CO-X"]


@pytest.mark.parametrize(
    "bad_kind", ["missing", "role", "settled", "other", "already", "missing_reporta"]
)
@pytest.mark.parametrize("apply", [False, True])
def test_226j_c08_each_bad_code_is_rejected_with_reason(tmp_path, bad_kind, apply):
    """C08: cada razon de codigo invalido bloquea el traspaso."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    codes = {
        "missing": "NO-EXISTE",
        "role": "CO-ROLE",
        "settled": "IM-SETTLED",
        "other": "IM-OTHER",
        "already": "IM-ALREADY",
        "missing_reporta": "IM-NO-REPORTA",
    }
    reasons = {
        "missing": "no existe",
        "role": "role=orquestadora",
        "settled": "status=ASENTADA",
        "other": "reporta a CO-X",
        "already": "ya esta traspasada a CO-B",
        "missing_reporta": "no tiene reporta_a",
    }
    if bad_kind == "role":
        rows.append(
            {
                "code": codes[bad_kind],
                "role": "orquestadora",
                "threadId": "t-role",
                "status": "ACTIVA",
                "reporta_a": "CO-A",
            }
        )
    elif bad_kind == "already":
        rows.append(
            {
                "code": codes[bad_kind],
                "role": "implantacion",
                "threadId": "t-already",
                "status": "ACTIVA",
                "reporta_a": "CO-B",
            }
        )
    elif bad_kind == "missing_reporta":
        rows.append(
            {
                "code": codes[bad_kind],
                "role": "implantacion",
                "threadId": "t-no-reporta",
                "status": "ACTIVA",
            }
        )
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    args = [*_transfer_cli_args(), "--codigo", codes[bad_kind]]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger, comms_ledger=comms)
    assert result.returncode == 2
    assert codes[bad_kind] in result.stderr and reasons[bad_kind] in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


@pytest.mark.parametrize("apply", [False, True])
def test_226j_c09_error_names_every_bad_code(tmp_path, apply):
    """C09: un solo error enumera todos los codigos malos."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    args = [*_transfer_cli_args(), "--codigo", "IM-SETTLED", "--codigo", "NO-EXISTE"]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger, comms_ledger=comms)
    assert result.returncode == 2
    assert "IM-SETTLED" in result.stderr and "status=ASENTADA" in result.stderr
    assert "NO-EXISTE" in result.stderr and "no existe" in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


def test_226j_c10_one_bad_code_blocks_the_good_one(tmp_path):
    """C10: un codigo malo impide mover el bueno."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--codigo",
        "IM-LIVE",
        "--codigo",
        "NO-EXISTE",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 2 and "NO-EXISTE" in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("repeat_count", [2, 3])
def test_226j_c11_repeated_code_is_rejected(tmp_path, apply, repeat_count):
    """C11: repetir un codigo es un error explicito."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    args = [*_transfer_cli_args()]
    for _ in range(repeat_count):
        args.extend(("--codigo", "IM-LIVE"))
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger, comms_ledger=comms)
    assert (
        result.returncode == 2
        and "IM-LIVE" in result.stderr
        and result.stderr.count("repetido") == 1
    )
    assert _transfer_snapshot(registry, ledger) == before


def test_226j_c12_codigo_and_puesto_are_exclusive(tmp_path):
    """C12: codigo y puesto no pueden combinarse."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--codigo",
        "IM-LIVE",
        "--puesto",
        "IM",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 2 and "not allowed with argument" in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


@pytest.mark.parametrize("puesto", ["CO", "im"])
def test_226j_c13_puesto_rejects_other_values(tmp_path, puesto):
    """C13: puesto solo admite IM y TR."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--puesto",
        puesto,
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 2 and "invalid choice" in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


def test_226j_c14_new_row_is_not_moved_with_codigo(tmp_path, monkeypatch):
    """C14: una fila aparecida tarde no entra en codigo."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    _write_transfer_comms_ledger(comms, _transfer_fixture_sessions())
    real_states = _REGISTRY_OPS_MODULE._traspaso_aviso_states
    added = {"done": False}

    def wrapped_states(*args, **kwargs):
        states = real_states(*args, **kwargs)
        if not added["done"]:
            data = json.loads(registry.read_text())
            data["sessions"] += [
                {
                    "code": "IM-LATE",
                    "role": "implantacion",
                    "threadId": "thread-im-late",
                    "status": "ACTIVA",
                    "reporta_a": "CO-A",
                },
                {
                    "code": "TR-LATE",
                    "role": "triaje",
                    "threadId": "thread-tr-late",
                    "status": "ACTIVA",
                    "reporta_a": "CO-A",
                },
            ]
            write_registry(registry, data["sessions"])
            added["done"] = True
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped_states)
    result = _REGISTRY_OPS_MODULE.main(
        [
            *_transfer_cli_args(),
            "--codigo",
            "IM-LIVE",
            "--codigo",
            "TR-LIVE",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--comms-ledger",
            str(comms),
            "--roster",
            str(roster),
            "--apply",
        ]
    )
    assert result == 0
    current = {
        row["code"]: row["reporta_a"]
        for row in json.loads(registry.read_text())["sessions"]
    }
    assert current["IM-LIVE"] == "CO-B" and current["TR-LIVE"] == "CO-B"
    assert current["IM-LATE"] == "CO-A" and current["TR-LATE"] == "CO-A"
    assert _transfer_apply_details(ledger) == [
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B",
        "code=TR-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-LIVE-CO-B",
    ]


def test_226j_c15_code_that_stops_qualifying_moves_none(tmp_path, monkeypatch):
    """C15: una perdida de elegibilidad bloquea toda la mutacion."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    roster = tmp_path / "roster.json"
    rows = _transfer_fixture_sessions()
    write_registry(registry, rows)
    write_roster(roster)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    ledger_before = ledger.read_bytes()
    real_states = _REGISTRY_OPS_MODULE._traspaso_aviso_states
    before = {"value": None}

    def wrapped_states(*args, **kwargs):
        states = real_states(*args, **kwargs)
        data = json.loads(registry.read_text())
        if before["value"] is None:
            data["sessions"][1]["status"] = "ASENTADA"
            write_registry(registry, data["sessions"])
            before["value"] = registry.read_bytes()
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped_states)
    result = _REGISTRY_OPS_MODULE.main(
        [
            *_transfer_cli_args(),
            "--codigo",
            "IM-LIVE",
            "--codigo",
            "TR-LIVE",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--comms-ledger",
            str(comms),
            "--roster",
            str(roster),
            "--apply",
        ]
    )
    assert result == 2
    assert registry.read_bytes() == before["value"]
    assert ledger.read_bytes() == ledger_before


def test_226j_c16_new_row_of_the_puesto_moves_and_the_other_does_not(
    tmp_path, monkeypatch
):
    """C16: puesto incluye una fila nueva de su rol y excluye la otra."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    roster = tmp_path / "roster.json"
    rows = _transfer_fixture_sessions()
    write_registry(registry, rows)
    write_roster(roster)
    _write_transfer_comms_ledger(comms, rows)
    real_states = _REGISTRY_OPS_MODULE._traspaso_aviso_states
    added = {"done": False}

    def wrapped_states(*args, **kwargs):
        states = real_states(*args, **kwargs)
        if not added["done"]:
            data = json.loads(registry.read_text())
            data["sessions"] += [
                {
                    "code": "IM-LATE",
                    "role": "implantacion",
                    "threadId": "thread-im-late",
                    "status": "ACTIVA",
                    "reporta_a": "CO-A",
                },
                {
                    "code": "TR-LATE",
                    "role": "triaje",
                    "threadId": "thread-tr-late",
                    "status": "ACTIVA",
                    "reporta_a": "CO-A",
                },
            ]
            write_registry(registry, data["sessions"])
            added["done"] = True
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped_states)
    result = _REGISTRY_OPS_MODULE.main(
        [
            *_transfer_cli_args(),
            "--puesto",
            "IM",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--comms-ledger",
            str(comms),
            "--roster",
            str(roster),
            "--apply",
        ]
    )
    assert result == 0
    current = {
        row["code"]: row["reporta_a"]
        for row in json.loads(registry.read_text())["sessions"]
    }
    assert current["IM-LATE"] == "CO-B" and current["TR-LATE"] == "CO-A"
    assert _transfer_apply_details(ledger) == [
        "code=IM-LIVE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LIVE-CO-B",
        "code=IM-LATE reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-LATE-CO-B",
    ]


@pytest.mark.parametrize(
    "puesto,other,duplicate",
    [("IM", "TR", False), ("TR", "IM", False), ("IM", "TR", True)],
)
def test_226j_c17_empty_puesto_names_it(tmp_path, puesto, other, duplicate):
    """C17: un puesto vacio tiene un mensaje especifico."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    roles = {"IM": "implantacion", "TR": "triaje"}
    rows = [
        {
            "code": f"{other}-ONLY",
            "role": roles[other],
            "threadId": "thread-only",
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        }
    ]
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    selector = (
        ("--puesto", puesto, "--puesto", puesto) if duplicate else ("--puesto", puesto)
    )
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        *selector,
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 0
    assert result.stdout == f"traspaso: no hay {puesto} vivas que reporten a CO-A\n"
    assert _transfer_snapshot(registry, ledger) == before
    dry = run_cli(registry, *_transfer_cli_args(), *selector)
    assert dry.returncode == 0
    assert dry.stdout == "codigo\tthreadId\treporta_a\tstatus\tmensaje_id\n"


@pytest.mark.parametrize(
    "selector", [("--puesto", "IM", "TR-LIVE"), ("--codigo", "IM-LIVE", "TR-LIVE")]
)
@pytest.mark.parametrize("apply", [False, True])
def test_226j_c18_sin_aviso_outside_the_selection_is_rejected(
    tmp_path, selector, apply
):
    """C18: una exencion fuera de la seleccion se rechaza."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    _write_transfer_comms_ledger(comms, rows)
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    args = [*_transfer_cli_args(), *selector[:2], "--sin-aviso", selector[2]]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger, comms_ledger=comms)
    assert result.returncode == 2
    assert (
        "--sin-aviso no es candidato" in result.stderr and selector[2] in result.stderr
    )
    assert _transfer_snapshot(registry, ledger) == before


def test_226j_c19_missing_notice_of_a_selected_row_is_rejected(tmp_path):
    """C19: falta el aviso de una fila pedida."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    rows = _transfer_rows_with_extra()
    write_registry(registry, rows)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-LIVE-CO-B",
                "a": "thread-im-live",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ledger.write_text('{"detail":"previous"}\n', encoding="utf-8")
    before = _transfer_snapshot(registry, ledger)
    result = run_cli(
        registry,
        *_transfer_cli_args(),
        "--codigo",
        "IM-LIVE",
        "--codigo",
        "TR-LIVE",
        "--apply",
        ledger=ledger,
        comms_ledger=comms,
    )
    assert result.returncode == 2
    assert "TR-LIVE" in result.stderr and "IM-LIVE" not in result.stderr
    assert _transfer_snapshot(registry, ledger) == before


def _transfer_586c(tmp_path, *, state="ACTIVO", sessions=None):
    """Build the in-process transfer command and its isolated fixture files."""
    sessions = _transfer_fixture_sessions() if sessions is None else sessions
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "registry_changes.jsonl"
    comms = tmp_path / "comms.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, sessions)
    write_roster(roster, state)
    comms.write_text("", encoding="utf-8")
    paths = _REGISTRY_OPS_MODULE._coordination.resolve_coordination_paths(tmp_path)
    candidates = [row for row in sessions if row.get("reporta_a") == "CO-A"]
    argv = [
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--comms-ledger",
        str(comms),
        "--roster",
        str(roster),
    ]
    if candidates:
        argv.extend(["--sin-aviso", "IM-LIVE", "--sin-aviso", "TR-LIVE"])
    return argv, registry, paths


def _second_call_586c(monkeypatch, name, effect):
    """Run the real coordination function once, then inject on its second call."""
    coordination = _REGISTRY_OPS_MODULE._coordination
    real = getattr(coordination, name)
    calls = []

    def wrapped(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 2:
            return effect(real, *args)
        return real(*args, **kwargs)

    monkeypatch.setattr(coordination, name, wrapped)
    return calls


def _unlink_fails_586c(monkeypatch, marker, error):
    """Inject one marker unlink failure and record the attempted marker path."""
    real = Path.unlink
    calls = []

    def wrapped(path, *args, **kwargs):
        if path.name == marker.name:
            assert path.exists()
            calls.append(path)
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", wrapped)
    return calls


def _moved_586c(registry):
    """Return whether only the two live IM/TR rows changed owner."""
    rows = {row["code"]: row for row in json.loads(registry.read_text())["sessions"]}
    return (
        rows["IM-LIVE"]["reporta_a"] == "CO-B"
        and rows["TR-LIVE"]["reporta_a"] == "CO-B"
        and rows["IM-SETTLED"]["reporta_a"] == "CO-A"
        and rows["IM-OTHER"]["reporta_a"] == "CO-X"
    )


def test_586c_c18_healthy_transfer(tmp_path, capsys):
    """Complete a healthy transfer and release both coordination files."""
    argv, registry, paths = _transfer_586c(tmp_path)
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 0
    assert _moved_586c(registry)
    assert err == ""
    assert not paths.relevo_lock.exists()
    assert not paths.relevo_suite_mutex.exists()


def test_586c_c18b_final_acquire_fails(tmp_path, monkeypatch, capsys):
    """Report a final mutex acquisition failure after the transfer."""
    argv, registry, paths = _transfer_586c(tmp_path)
    error = PermissionError("c18b acquire final")
    calls = _second_call_586c(
        monkeypatch,
        "acquire_relevo_suite_mutex",
        lambda _real, *_: (_ for _ in ()).throw(error),
    )
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 6 and len(calls) == 2 and _moved_586c(registry)
    assert "ESTA ESCRITO" in err and "no lo repitas" in err
    assert str(registry) in err and str(paths.relevo_suite_mutex) in err
    assert str(error) in err


def test_586c_c19_marker_unlink_fails(tmp_path, monkeypatch, capsys):
    """Report a marker deletion failure after the transfer."""
    argv, registry, paths = _transfer_586c(tmp_path)
    error = PermissionError("c19 unlink marker")
    calls = _unlink_fails_586c(monkeypatch, paths.relevo_lock, error)
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 6 and len(calls) == 1 and _moved_586c(registry)
    assert "ESTA ESCRITO" in err and "no lo repitas" in err
    assert str(registry) in err and str(paths.relevo_lock) in err
    assert str(error) in err
    assert not paths.relevo_suite_mutex.exists()


def test_586c_c20_final_release_fails(tmp_path, monkeypatch, capsys):
    """Report a final mutex release failure after the transfer."""
    argv, registry, paths = _transfer_586c(tmp_path)
    error = PermissionError("c20 release final")

    def fail_after_real(real, path):
        real(path)
        raise error

    calls = _second_call_586c(
        monkeypatch, "release_relevo_suite_mutex", fail_after_real
    )
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 6 and len(calls) == 2 and _moved_586c(registry)
    assert "ESTA ESCRITO" in err and "no lo repitas" in err
    assert str(registry) in err and str(paths.relevo_suite_mutex) in err
    assert str(error) in err


def test_586c_c20b_unlink_and_release_fail(tmp_path, monkeypatch, capsys):
    """Report both independent finalization failures."""
    argv, registry, paths = _transfer_586c(tmp_path)
    unlink_error = PermissionError("c20b unlink marker")
    release_error = PermissionError("c20b release final")
    unlink_calls = _unlink_fails_586c(monkeypatch, paths.relevo_lock, unlink_error)

    def fail_after_real(real, path):
        real(path)
        raise release_error

    release_calls = _second_call_586c(
        monkeypatch, "release_relevo_suite_mutex", fail_after_real
    )
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 6 and _moved_586c(registry)
    assert len(unlink_calls) == 1 and len(release_calls) == 2
    assert "ESTA ESCRITO" in err and "no lo repitas" in err
    assert str(registry) in err
    assert str(paths.relevo_lock) in err and str(paths.relevo_suite_mutex) in err
    assert str(unlink_error) in err and str(release_error) in err


@pytest.mark.parametrize("failure", ["acquire", "unlink", "none"])
def test_586c_c21_transfer_error_wins(tmp_path, monkeypatch, capsys, failure):
    """Keep the pre-transfer gate error when finalization also has a fault."""
    argv, registry, paths = _transfer_586c(tmp_path, state="PENDIENTE_ACK")
    before = registry.read_bytes()
    injected = PermissionError(f"c21 {failure} final")
    if failure == "acquire":
        _second_call_586c(
            monkeypatch,
            "acquire_relevo_suite_mutex",
            lambda _real, *_: (_ for _ in ()).throw(injected),
        )
    elif failure == "unlink":
        _unlink_fails_586c(monkeypatch, paths.relevo_lock, injected)
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 3 and "PENDIENTE_ACK" in err
    assert registry.read_bytes() == before
    if failure == "none":
        assert "ESTA ESCRITO" not in err
    else:
        assert str(injected) in err


def test_586c_c22_final_acquire_returns_false(tmp_path, monkeypatch, capsys):
    """Leave the marker and warn once when the final mutex is unavailable."""
    argv, registry, paths = _transfer_586c(tmp_path)
    calls = _second_call_586c(
        monkeypatch, "acquire_relevo_suite_mutex", lambda _real, *_: False
    )
    rc = _REGISTRY_OPS_MODULE.main(argv)
    err = capsys.readouterr().err
    assert rc == 0 and len(calls) == 2 and _moved_586c(registry)
    assert len(err.splitlines()) == 1 and str(paths.relevo_lock) in err
    assert paths.relevo_lock.exists()


@pytest.mark.parametrize("failure", ["unlink_fails", "healthy"])
def test_586c_c23_no_candidates(tmp_path, monkeypatch, capsys, failure):
    """Keep an empty transfer at rc zero without a durable-write claim."""
    sessions = _transfer_fixture_sessions()
    for row in sessions:
        row["reporta_a"] = "CO-X"
    argv, registry, paths = _transfer_586c(tmp_path, sessions=sessions)
    before = registry.read_bytes()
    injected = PermissionError("c23 unlink marker")
    calls = []
    if failure == "unlink_fails":
        calls = _unlink_fails_586c(monkeypatch, paths.relevo_lock, injected)
    rc = _REGISTRY_OPS_MODULE.main(argv)
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    assert rc == 0 and registry.read_bytes() == before
    assert "escrito" not in (out + err).lower()
    if failure == "unlink_fails":
        assert len(calls) == 1 and str(injected) in err
    else:
        assert err == ""


def test_586c_c24_keyboard_interrupt_frees_marker(tmp_path, monkeypatch):
    """Free both coordination files when the transfer is interrupted."""
    argv, _registry, paths = _transfer_586c(tmp_path)

    def interrupted(*_args, **_kwargs):
        assert paths.relevo_lock.exists()
        raise KeyboardInterrupt()

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_handle_traspaso", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _REGISTRY_OPS_MODULE.main(argv)
    assert not paths.relevo_lock.exists()
    assert not paths.relevo_suite_mutex.exists()


def _599c_row(
    code="IM-599-1", status="ACTIVA", role="implantacion", reporta_a=None, **extra
):
    row = {
        "code": code,
        "role": role,
        "slot": "slot-599c",
        "threadId": f"thread-{code}",
        "started": "2026-12-20T10:00:00+01:00",
        "status": status,
    }
    if reporta_a is not None:
        row["reporta_a"] = reporta_a
    row.update(extra)
    return row


def _599c_asiento_args(registry, ledger, roster, *extra):
    return [
        "asiento",
        "--code",
        "IM-599-1",
        *extra,
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--by",
        "builder-599c",
        "--reason",
        "pause test",
    ]


def _599c_rechaza(result, before, registry, ledger, fragment):
    """Check the complete rejection contract at the real CLI boundary.

    Before: a command has captured the registry bytes and optional ledger bytes.
    During: compare return code, case-specific diagnostic, and persistence.
    After: the helper proves that rejection did not mutate either artifact.
    """
    assert result.returncode == 2
    assert fragment in (result.stderr + result.stdout)
    assert registry.read_bytes() == before[0]
    if ledger.exists():
        assert ledger.read_bytes() == before[1]
    else:
        assert before[1] is None


@pytest.mark.parametrize(
    ("initial", "wait", "apply"),
    [
        ("active", None, False),
        ("active", None, True),
        ("active", "", False),
        ("active", "   ", False),
        ("active", "", True),
        ("active", "   ", True),
        ("paused", None, False),
        ("paused", None, True),
    ],
    ids=[
        "active-missing-dry",
        "active-missing-apply",
        "active-empty-dry",
        "active-blanks-dry",
        "active-empty-apply",
        "active-blanks-apply",
        "paused-dry",
        "paused-apply",
    ],
)
def test_599c_c01a_requires_wait_text(tmp_path, initial, wait, apply):
    """Reject pause without non-blank wait text through the CLI.

    Before: the registry contains either an active row or an already paused row.
    During: request PAUSADA with missing, blank, or omitted wait text in both modes.
    After: rc 2, the pause diagnostic, and byte-identical artifacts are observed.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    row = _599c_row()
    if initial == "paused":
        row["status"] = "PAUSADA"
        row["pausa"] = {
            "espera": "old",
            "tickets": [],
            "desde": "2026-12-20T10:00:00+01:00",
        }
    write_registry(registry, [row])
    write_roster(roster)
    before_registry = registry.read_bytes()
    before_ledger = ledger.read_bytes() if ledger.exists() else None
    extra = ["--status", "PAUSADA"]
    if wait is not None:
        extra += ["--espera", wait]
    if apply:
        extra.append("--apply")
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        *extra,
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
        roster=roster,
        auto_roster=False,
    )
    _599c_rechaza(result, (before_registry, before_ledger), registry, ledger, "espera")


def test_599c_c01b_apply_writes_pause_and_ledger(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry, [_599c_row()])
    write_roster(roster)
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "PAUSADA",
        "--espera",
        "espera 599c",
        "--espera-ticket",
        "WOT-2026-599a",
        "--espera-ticket",
        "WOT-2026-226j",
        "--reason",
        "x",
        "--by",
        "x",
        "--apply",
        ledger=ledger,
        roster=roster,
    )
    row = json.loads(registry.read_text())["sessions"][0]
    assert result.returncode == 0 and row["status"] == "PAUSADA", result.stderr
    assert row["pausa"]["espera"] == "espera 599c"
    assert row["pausa"]["tickets"] == ["WOT-2026-599a", "WOT-2026-226j"]
    assert datetime.fromisoformat(row["pausa"]["desde"]).utcoffset() is not None
    assert (
        'espera=\\"espera 599c\\" tickets=WOT-2026-599a,WOT-2026-226j'
        in ledger.read_text()
    )


def test_599c_c01c_dry_run_shows_pause_plan(tmp_path):
    """Show a complete dry-run pause plan without mutating the registry.

    Before: an active row is serialized and its bytes are captured.
    During: request PAUSADA with wait text and two wait tickets without --apply.
    After: rc 0 prints a pause pair containing null and the new object, while bytes stay equal.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry, [_599c_row()])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "PAUSADA",
        "--espera",
        "x",
        "--espera-ticket",
        "WOT-2026-599a",
        "--espera-ticket",
        "WOT-2026-226j",
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
    )
    plan = json.loads(result.stdout)
    assert result.returncode == 0
    assert registry.read_bytes() == before
    assert plan["cambios"]["pausa"][0] is None
    assert plan["cambios"]["pausa"][1]["espera"] == "x"
    assert plan["cambios"]["pausa"][1]["tickets"] == [
        "WOT-2026-599a",
        "WOT-2026-226j",
    ]
    assert not ledger.exists()


@pytest.mark.parametrize("before_status,new_status", [("ACTIVA", "ASENTADA")])
def test_599c_c01d_lock_recheck_rejects_stale_pause(
    tmp_path, monkeypatch, capsys, before_status, new_status
):
    """Reject a pause when the locked reread observes a changed source row.

    Before: the command starts from an eligible active or paused row.
    During: the apply hook changes the row before the real mutation path runs.
    After: rc 2 names the pause transition and leaves the already-changed bytes intact.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(
        registry,
        [
            _599c_row(
                status=before_status,
                **(
                    {
                        "pausa": {
                            "espera": "old",
                            "tickets": [],
                            "desde": "2026-12-20T10:00:00+01:00",
                        }
                    }
                    if before_status == "PAUSADA"
                    else {}
                ),
            )
        ],
    )
    write_roster(roster)
    ledger.write_bytes(b"")
    real = _REGISTRY_OPS_MODULE._apply_change
    stale = None

    def wrapped(path, *args, **kwargs):
        nonlocal stale
        data = json.loads(registry.read_text())
        data["sessions"][0]["status"] = new_status
        write_registry(registry, data["sessions"])
        stale = registry.read_bytes()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_apply_change", wrapped)
    transition = (
        ("--status", "PAUSADA", "--espera", "x")
        if before_status == "ACTIVA"
        else ("--espera", "x")
    )
    result = _REGISTRY_OPS_MODULE.main(
        _599c_asiento_args(registry, ledger, roster, *transition, "--apply")
    )
    assert result == 2
    assert stale is not None
    assert registry.read_bytes() == stale
    assert "PAUSADA" in capsys.readouterr().err
    assert ledger.read_bytes() == b""


@pytest.mark.parametrize("status", ["pausada", "PAUSADA (x)"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02a_exact_pause_state(tmp_path, status, apply):
    """Reject non-exact PAUSADA spellings through both CLI modes.

    Before: an implantacion row is active and its artifacts are captured.
    During: request a lowercase or decorated pause state.
    After: rc 2, the state-specific diagnostic, and unchanged artifacts are checked.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry, [_599c_row()])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        status,
        "--espera",
        "x",
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
        ledger=ledger,
    )
    _599c_rechaza(
        result,
        (before, None),
        registry,
        ledger,
        "PAUSADA",
    )


@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02b_role_and_origins_rejected(tmp_path, apply):
    """Reject a pause on an active row owned by the wrong role.

    Before: an orquestadora row is active with empty persistence artifacts.
    During: request PAUSADA with a valid wait in ensayo or apply mode.
    After: rc 2 names the role/origin rule and leaves registry and ledger unchanged.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry, [_599c_row(role="orquestadora")])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "PAUSADA",
        "--espera",
        "x",
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
        ledger=ledger,
    )
    _599c_rechaza(
        result,
        (before, None),
        registry,
        ledger,
        "role",
    )


@pytest.mark.parametrize("status", ["ASENTADA", "CANCELADA"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02c_settled_and_cancelled_origins_rejected(tmp_path, status, apply):
    """Reject settled and cancelled origins through both CLI modes.

    Before: a terminal row and its exact registry bytes are prepared.
    During: request PAUSADA with a valid wait, optionally applying it.
    After: rc 2, an origin diagnostic, and no registry or ledger mutation are observed.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry, [_599c_row(status=status)])
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "PAUSADA",
        "--espera",
        "x",
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
        ledger=ledger,
    )
    _599c_rechaza(
        result,
        (before, None),
        registry,
        ledger,
        "PAUSADA",
    )


@pytest.mark.parametrize(
    ("code", "status", "role"),
    [
        ("IM-599-1", "ACTIVA", "implantacion"),
        ("IM-599-1", "PARADA", "implantacion"),
        ("TR-599-1", "ACTIVA", "triaje"),
    ],
)
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02d_valid_origins_pause(tmp_path, code, status, role, apply):
    """Pause each eligible origin and verify the resulting row at the CLI boundary.

    Before: an eligible implantacion or triaje row is prepared in ACTIVA or PARADA.
    During: request PAUSADA with a wait in ensayo and apply modes.
    After: rc 0 and a PAUSADA row with the requested pause payload are observed.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry, [_599c_row(code, status, role)])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        code,
        "--status",
        "PAUSADA",
        "--espera",
        "x",
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
    )
    assert result.returncode == 0, result.stderr
    if apply:
        row = json.loads(registry.read_text())["sessions"][0]
        assert row["status"] == "PAUSADA"
        assert row["pausa"]["espera"] == "x"


@pytest.mark.parametrize("status", ["PAUSADA", "pausada (x)"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02e_alta_rejects_pause_first(tmp_path, status, apply):
    """Reject every non-ACTIVA alta status and preserve both artifacts.

    Before: an empty registry and a valid implantacion alta command are prepared.
    During: replace only the value following --status and run ensayo or --apply.
    After: rc 2 names PAUSADA, registry bytes are unchanged, and no ledger exists.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    args = _wot_183c_alta_args(role="implantacion")
    args[args.index("--status") + 1] = status
    args += ["--lentes-previstas", _wot_183c_lenses_json("implantacion")]
    if apply:
        args.append("--apply")
    before = registry.read_bytes()
    result = run_cli(registry, *args, ledger=ledger, roster=roster, auto_roster=False)
    assert result.returncode == 2
    assert "PAUSADA" in result.stderr
    assert registry.read_bytes() == before
    assert not ledger.exists()


@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c02e_alta_accepts_activa_control(tmp_path, apply):
    """Keep the valid ACTIVA alta control green in both execution modes.

    Before: an empty registry and the canonical implantacion alta arguments exist.
    During: run those arguments with ACTIVA in ensayo or --apply.
    After: rc 0 confirms the control path still accepts the same declaration.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    args = _wot_183c_alta_args(role="implantacion")
    args += ["--lentes-previstas", _wot_183c_lenses_json("implantacion")]
    if apply:
        args.append("--apply")
    result = run_cli(registry, *args, ledger=ledger, roster=roster, auto_roster=False)
    assert result.returncode == 0, result.stderr


def test_599c_c05a_transfer_pause_and_filters(tmp_path):
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    rows = [
        _599c_row("IM-599-1", reporta_a="CO-A"),
        _599c_row("TR-599-1", status="PAUSADA", role="triaje", reporta_a="CO-A"),
    ]
    write_registry(registry, rows)
    write_roster(roster)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-599-1-CO-B",
                "a": "thread-IM-599-1",
            }
        )
        + "\n"
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )
    assert result.returncode == 0
    assert registry.read_bytes() == before
    lines = result.stdout.splitlines()
    assert lines[0].endswith("aviso")
    assert any(
        line.startswith("IM-599-1\t") and line.endswith("ok") for line in lines[1:]
    )
    assert any(
        line.startswith("TR-599-1\t") and line.endswith("EXENTO") for line in lines[1:]
    )
    assert not ledger.exists()


def test_599c_c05b_apply_marks_only_paused_exempt(tmp_path):
    """Apply a transfer to both rows and record the paused exemption exactly.

    Before: an active IM and paused TR report to CO-A; only the IM has its aviso.
    During: apply the CO-A to CO-B transfer with the production CLI.
    After: both rows report CO-B, TR remains PAUSADA, and both detail lines match.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    rows = [
        _599c_row(reporta_a="CO-A"),
        _599c_row("TR-599-1", "PAUSADA", "triaje", "CO-A"),
    ]
    write_registry(registry, rows)
    write_roster(roster)
    comms.write_text(
        "\n".join(
            json.dumps(
                {
                    "resultado": "enviado",
                    "mensaje_id": f"traspaso-{row['code']}-CO-B",
                    "a": row["threadId"],
                }
            )
            for row in rows[:1]
        )
        + "\n"
    )
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--apply",
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
        comms_ledger=comms,
        roster=roster,
    )
    assert result.returncode == 0
    current = json.loads(registry.read_text())["sessions"]
    assert [row["reporta_a"] for row in current] == ["CO-B", "CO-B"]
    assert current[1]["status"] == "PAUSADA"
    assert _transfer_apply_details(ledger) == [
        "code=IM-599-1 reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-599-1-CO-B",
        "code=TR-599-1 reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-599-1-CO-B aviso=EXENTO",
    ]


def test_599c_c05c_pause_loss_inside_lock_rejects_all(tmp_path, monkeypatch, capsys):
    """Reject a transfer when a paused row loses its pause inside the lock.

    Before: active IM and paused TR rows are captured with CO-A ownership.
    During: the state hook changes TR to ACTIVA and records the post-change bytes.
    After: the error names TR, registry equals those bytes, both owners stay CO-A, and ledger has no rows.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    rows = [
        _599c_row(reporta_a="CO-A"),
        _599c_row("TR-599-1", "PAUSADA", "triaje", "CO-A"),
    ]
    write_registry(registry, rows)
    write_roster(roster)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-599-1-CO-B",
                "a": "thread-IM-599-1",
            }
        )
        + "\n"
    )
    ledger.write_bytes(b"")
    real = _REGISTRY_OPS_MODULE._traspaso_aviso_states
    wrapped_bytes = None

    def wrapped(*args, **kwargs):
        nonlocal wrapped_bytes
        states = real(*args, **kwargs)
        data = json.loads(registry.read_text())
        data["sessions"][1]["status"] = "ACTIVA"
        write_registry(registry, data["sessions"])
        wrapped_bytes = registry.read_bytes()
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped)
    result = _REGISTRY_OPS_MODULE.main(
        [
            "traspaso",
            "--de",
            "CO-A",
            "--a",
            "CO-B",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--comms-ledger",
            str(comms),
            "--by",
            "x",
            "--reason",
            "x",
            "--apply",
        ]
    )
    assert result == 2
    assert "TR-599-1" in capsys.readouterr().err
    assert wrapped_bytes is not None
    assert registry.read_bytes() == wrapped_bytes
    current = json.loads(registry.read_text())["sessions"]
    assert [row["reporta_a"] for row in current] == ["CO-A", "CO-A"]
    assert ledger.read_text() == ""


def test_599c_c01e_paused_renewal_loss_inside_lock_rejects(
    tmp_path, monkeypatch, capsys
):
    """Reject renewal when a paused row becomes active inside the lock.

    Before: the row is paused and has an existing pause payload.
    During: the apply hook changes its status before the locked mutation.
    After: rc 2 names the pause transition and preserves the changed registry bytes.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(
        registry,
        [
            _599c_row(
                status="PAUSADA", pausa={"espera": "old", "tickets": [], "desde": "now"}
            )
        ],
    )
    write_roster(roster)
    ledger.write_bytes(b"")
    real = _REGISTRY_OPS_MODULE._apply_change
    stale = None

    def wrapped(path, *args, **kwargs):
        nonlocal stale
        data = json.loads(registry.read_text())
        data["sessions"][0]["status"] = "ACTIVA"
        write_registry(registry, data["sessions"])
        stale = registry.read_bytes()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_apply_change", wrapped)
    result = _REGISTRY_OPS_MODULE.main(
        _599c_asiento_args(registry, ledger, roster, "--espera", "new", "--apply")
    )
    assert result == 2
    assert stale is not None
    assert registry.read_bytes() == stale
    assert "PAUSADA" in capsys.readouterr().err
    assert ledger.read_bytes() == b""


def test_599c_c05h_pause_appearing_inside_lock_is_exempt(tmp_path, monkeypatch):
    """Record a paused row that appears during the locked transfer recheck.

    Before: only an active IM exists and its comms confirmation is available.
    During: the state hook appends a paused TR before the transfer applies.
    After: both rows move to CO-B, TR stays paused, and the exact exemption detail is written.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    rows = [_599c_row(reporta_a="CO-A")]
    write_registry(registry, rows)
    write_roster(roster)
    comms.write_text(
        json.dumps(
            {
                "resultado": "enviado",
                "mensaje_id": "traspaso-IM-599-1-CO-B",
                "a": "thread-IM-599-1",
            }
        )
        + "\n"
    )
    real = _REGISTRY_OPS_MODULE._traspaso_aviso_states

    def wrapped(*args, **kwargs):
        states = real(*args, **kwargs)
        data = json.loads(registry.read_text())
        data["sessions"].append(
            _599c_row("TR-599-1", status="PAUSADA", role="triaje", reporta_a="CO-A")
        )
        write_registry(registry, data["sessions"])
        return states

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_traspaso_aviso_states", wrapped)
    result = _REGISTRY_OPS_MODULE.main(
        [
            "traspaso",
            "--de",
            "CO-A",
            "--a",
            "CO-B",
            "--registry",
            str(registry),
            "--ledger",
            str(ledger),
            "--roster",
            str(roster),
            "--comms-ledger",
            str(comms),
            "--by",
            "x",
            "--reason",
            "x",
            "--apply",
        ]
    )
    assert result == 0
    current = json.loads(registry.read_text())["sessions"]
    assert [row["reporta_a"] for row in current] == ["CO-B", "CO-B"]
    assert current[1]["status"] == "PAUSADA"
    assert _transfer_apply_details(ledger) == [
        "code=IM-599-1 reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-599-1-CO-B",
        "code=TR-599-1 reporta_a CO-A -> CO-B mensaje_id=traspaso-TR-599-1-CO-B aviso=EXENTO",
    ]


def test_599c_c12_document_has_pause_and_resume_orders(tmp_path):
    """Execute both documented pause and resume orders against one toy registry.

    Before: the A-25 document section is normalized and its two asiento commands are parsed.
    During: substitute placeholders, execute both documented --apply commands, and inspect order text.
    After: pause then resume mutate the row as documented and all ordering invariants are present.
    """
    import shlex

    document = (
        ROOT / ".agent" / "rules" / "common" / "arranque_coordinadora_agnostica.md"
    ).read_text(encoding="utf-8")
    section = document.split("<!-- ACTIVIDAD: A-25", 1)[1].split("<!-- ACTIVIDAD:", 1)[
        0
    ]
    plano = " ".join(section.split())
    steps = re.split(r" (?=[1-6]\. )", plano)
    step_5 = next(step for step in steps if step.startswith("5. "))
    step_6 = next(step for step in steps if step.startswith("6. "))
    orders = re.findall(r"`([^`]+)`", plano)
    orders = [
        order
        for order in orders
        if "registry_ops.py asiento" in order and " --status " in order
    ]
    assert len(orders) == 2
    assert orders[0].startswith("registry_ops.py asiento")
    assert orders[1].startswith("registry_ops.py asiento")

    filled = []
    for order in orders:
        command = re.sub(r"\[[^\]]*\]", "", order)
        command = command.replace("<codigo>", "IM-599-1")
        command = command.replace("<que espera>", "un hueco")
        command = command.replace("<motivo>", "motivo")
        parts = shlex.split(command)
        assert parts[0] == "registry_ops.py"
        filled.append([sys.executable, str(SCRIPT), *parts[1:]])

    registry = tmp_path / "toy_registry.json"
    ledger = tmp_path / "toy_ledger.jsonl"
    roster = tmp_path / "toy_roster.json"
    try:
        write_registry(registry, [_599c_row()])
        write_roster(roster)
        for command, expected_status, expected_pause in zip(
            filled, ("PAUSADA", "ACTIVA"), (True, False), strict=True
        ):
            command += [
                "--registry",
                str(registry),
                "--ledger",
                str(ledger),
                "--roster",
                str(roster),
                "--by",
                "c12",
            ]
            result = subprocess.run(
                command, capture_output=True, text=True, check=False
            )
            assert result.returncode == 0, result.stderr
            row = json.loads(registry.read_text())["sessions"][0]
            assert row["status"] == expected_status
            if expected_pause:
                assert row["pausa"]["espera"] == "un hueco"
            else:
                assert "pausa" not in row
        assert step_5.index("solo con hueco libre") < step_5.index("P10")
        asiento_index = step_5.index("registry_ops.py asiento")
        assert step_5.index("solo con hueco libre") < asiento_index
        assert step_5.index("P10") < asiento_index
        assert "Asentar una IM, TR o VP terminada" in step_6
        assert "## Asentar una IM, TR o VP terminada" in document.splitlines()
    finally:
        for path in (registry, ledger, roster):
            if path.exists():
                path.unlink()


def test_599c_c02f_closure_message_names_pause_wait(tmp_path):
    """Use asiento to verify the post-cutoff closure diagnostic at the CLI boundary.

    Before: a recent active implantacion row is stored in the temporary registry.
    During: request TERMINADA through run_cli without applying a mutation.
    After: rc 2 names PAUSADA and --espera in the real diagnostic.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry, [_599c_row(started="2026-12-20T10:00:00+01:00")])
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "TERMINADA",
        "--reason",
        "x",
        "--by",
        "x",
    )
    assert result.returncode == 2
    assert "PAUSADA" in result.stderr
    assert "--espera" in result.stderr


def test_599c_c03a_reopen_removes_pause(tmp_path):
    """Reopen a paused row through the asiento CLI and remove its pause payload.

    Before: an applied registry row is PAUSADA with a complete pause object.
    During: request ACTIVA with --apply through the production command boundary.
    After: rc 0, ACTIVA status, and no pausa key remain in the written row.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(
        registry,
        [
            _599c_row(
                status="PAUSADA", pausa={"espera": "x", "tickets": [], "desde": "now"}
            )
        ],
    )
    write_roster(roster)
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--status",
        "ACTIVA",
        "--apply",
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
        roster=roster,
    )
    row = json.loads(registry.read_text())["sessions"][0]
    assert result.returncode == 0
    assert row["status"] == "ACTIVA"
    assert "pausa" not in row


def test_599c_c03b_renew_restarts_pause(tmp_path):
    """Renew a pause through the CLI and replace its wait metadata.

    Before: a paused row has an old wait, ticket, and timestamp.
    During: apply a new wait without supplying new tickets.
    After: the new text and empty ticket list are stored with a later timestamp.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    old = "2026-12-20T10:00:00+01:00"
    write_registry(
        registry,
        [
            _599c_row(
                status="PAUSADA",
                pausa={"espera": "old", "tickets": ["WOT-2026-599a"], "desde": old},
            )
        ],
    )
    write_roster(roster)
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--espera",
        "new",
        "--apply",
        "--reason",
        "x",
        "--by",
        "x",
        ledger=ledger,
        roster=roster,
    )
    pause = json.loads(registry.read_text())["sessions"][0]["pausa"]
    assert result.returncode == 0
    assert pause["espera"] == "new"
    assert pause["tickets"] == []
    assert datetime.fromisoformat(pause["desde"]) > datetime.fromisoformat(old)


def test_599c_c03c_other_field_preserves_pause(tmp_path):
    """Keep pausa as it was, present or missing, when another field changes.

    Before: one paused row has a known pause object and IM-599-2 is paused without one.
    During: apply a worktree change to each row through asiento.
    After: both rows change worktree; the first keeps its pause, the second has none.
    """
    pause = {"espera": "x", "tickets": [], "desde": "now"}
    registry = tmp_path / "registry.json"
    roster = tmp_path / "roster.json"
    ledger = tmp_path / "changes.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(
        registry,
        [
            _599c_row(status="PAUSADA", pausa=pause),
            _599c_row("IM-599-2", status="PAUSADA"),
        ],
    )
    write_roster(roster)
    for code in ("IM-599-1", "IM-599-2"):
        result = run_cli(
            registry,
            "asiento",
            "--code",
            code,
            "--worktree",
            "z",
            "--apply",
            "--reason",
            "x",
            "--by",
            "x",
            ledger=ledger,
            roster=roster,
        )
        assert result.returncode == 0, result.stderr
    rows = json.loads(registry.read_text())["sessions"]
    assert [row["worktree"] for row in rows] == ["z", "z"]
    assert rows[0]["pausa"] == pause
    assert "pausa" not in rows[1]


@pytest.mark.parametrize(
    ("initial_status", "transition"),
    [
        ("ACTIVA", ("--espera", "x")),
        (
            "PAUSADA",
            ("--status", "ACTIVA", "--espera", "x"),
        ),
    ],
    ids=["active-wait", "paused-reopen-wait"],
)
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c03d_wait_transition_rejected(
    tmp_path, initial_status, transition, apply
):
    """Reject --espera from active and paused origins in both modes.

    Before: the selected origin row and both artifact fingerprints are captured.
    During: request --espera directly or while reopening a paused row.
    After: rc 2 names PAUSADA and the registry and ledger fingerprints are unchanged.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    row = _599c_row(status=initial_status)
    if initial_status == "PAUSADA":
        row["pausa"] = {"espera": "old", "tickets": [], "desde": "now"}
    write_registry(registry, [row])
    before_registry = registry.read_bytes()
    before_ledger = ledger.read_bytes() if ledger.exists() else None
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        *transition,
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
        ledger=ledger,
    )
    _599c_rechaza(
        result,
        (before_registry, before_ledger),
        registry,
        ledger,
        "PAUSADA",
    )


@pytest.mark.parametrize(
    "bad", ["WT-2026-599a", "WOT-2026-599aa", "WOT-2026-599A", "599a"]
)
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c03e_wait_ticket_grammar_rejected(tmp_path, bad, apply):
    """Reject every malformed wait-ticket spelling at the CLI boundary.

    Before: a paused row is ready for renewal and its bytes are captured.
    During: renew with one malformed ticket, in ensayo or apply mode.
    After: rc 2 names the ticket syntax and leaves both artifacts unchanged.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(
        registry,
        [
            _599c_row(
                status="PAUSADA", pausa={"espera": "old", "tickets": [], "desde": "now"}
            )
        ],
    )
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--espera",
        "x",
        "--espera-ticket",
        bad,
        "--reason",
        "x",
        "--by",
        "x",
        *("--apply",) if apply else (),
        ledger=ledger,
    )
    _599c_rechaza(result, (before, None), registry, ledger, "ticket")


@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_599c_c03e_wait_ticket_requires_wait(tmp_path, apply):
    """Reject a valid wait-ticket when --espera is absent.

    Before: a paused row and its registry fingerprint are prepared.
    During: submit the correctly spelled ticket in ensayo or --apply without --espera.
    After: rc 2 names the missing --espera requirement and preserves both artifacts.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(
        registry,
        [
            _599c_row(
                status="PAUSADA", pausa={"espera": "old", "tickets": [], "desde": "now"}
            )
        ],
    )
    before_registry = registry.read_bytes()
    before_ledger = ledger.read_bytes() if ledger.exists() else None
    result = run_cli(
        registry,
        "asiento",
        "--code",
        "IM-599-1",
        "--espera-ticket",
        "WOT-2026-599a",
        "--reason",
        "x",
        "--by",
        "x",
        *(["--apply"] if apply else []),
        ledger=ledger,
    )
    _599c_rechaza(
        result,
        (before_registry, before_ledger),
        registry,
        ledger,
        "--espera-ticket exige --espera",
    )


def test_599c_c05d_only_paused_transfer_needs_no_ledger(tmp_path):
    """Transfer a paused row without a comms ledger and keep its status.

    Before: one paused TR reports to CO-A and no comms ledger is supplied.
    During: apply the transfer through the production command boundary.
    After: rc 0, ownership changes to CO-B, status remains PAUSADA, and detail is exact.
    """
    registry = tmp_path / "registry.json"
    roster = tmp_path / "roster.json"
    ledger = tmp_path / "changes.jsonl"
    write_registry(registry, [_599c_row(status="PAUSADA", reporta_a="CO-A")])
    write_roster(roster)
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--apply",
        "--by",
        "x",
        "--reason",
        "x",
        ledger=ledger,
        roster=roster,
    )
    assert result.returncode == 0
    row = json.loads(registry.read_text())["sessions"][0]
    assert row["reporta_a"] == "CO-B"
    assert row["status"] == "PAUSADA"
    assert _transfer_apply_details(ledger) == [
        "code=IM-599-1 reporta_a CO-A -> CO-B mensaje_id=traspaso-IM-599-1-CO-B aviso=EXENTO"
    ]


@pytest.mark.parametrize("empty_comms", [False, True], ids=["missing", "empty"])
def test_599c_c05e_active_transfer_still_needs_ledger(tmp_path, empty_comms):
    """Require comms evidence for active rows while exempting paused rows.

    Before: IM is active and TR is paused; registry bytes are captured with missing or empty comms.
    During: apply an unfiltered transfer without usable comms evidence.
    After: rc 2 names IM but not TR and leaves registry bytes unchanged.
    """
    registry = tmp_path / "registry.json"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    write_registry(registry, [_599c_row(reporta_a="CO-A")])
    write_registry(
        registry,
        [
            _599c_row("IM-599-1", reporta_a="CO-A"),
            _599c_row("TR-599-1", "PAUSADA", "triaje", "CO-A"),
        ],
    )
    write_roster(roster)
    if empty_comms:
        comms.write_text("")
    before = registry.read_bytes()
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--apply",
        "--by",
        "x",
        "--reason",
        "x",
        ledger=tmp_path / "changes.jsonl",
        comms_ledger=comms if empty_comms else None,
        roster=roster,
    )
    assert result.returncode == 2
    assert "IM-599-1" in result.stderr
    assert "TR-599-1" not in result.stderr
    assert registry.read_bytes() == before


@pytest.mark.parametrize(
    ("selector", "requested"),
    [
        (("--puesto", "IM"), "IM-599-1"),
        (("--puesto", "TR"), "TR-599-1"),
        (("--codigo", "IM-599-1"), "IM-599-1"),
        (("--codigo", "TR-599-1"), "TR-599-1"),
    ],
    ids=["puesto-im", "puesto-tr", "codigo-im", "codigo-tr"],
)
def test_599c_c05f_transfer_filters_paused(tmp_path, selector, requested):
    """Apply each selector to paused rows without comms evidence.

    Before: paused IM and TR rows both report to CO-A and no comms ledger exists.
    During: apply one puesto or codigo selector through the CLI.
    After: rc 0 moves only the requested row to CO-B; the other remains CO-A.
    """
    registry = tmp_path / "registry.json"
    roster = tmp_path / "roster.json"
    write_registry(
        registry,
        [
            _599c_row(status="PAUSADA", reporta_a="CO-A"),
            _599c_row("TR-599-1", "PAUSADA", "triaje", "CO-A"),
        ],
    )
    write_roster(roster)
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        *selector,
        "--apply",
        "--by",
        "x",
        "--reason",
        "x",
        roster=roster,
    )
    assert result.returncode == 0
    current = json.loads(registry.read_text())["sessions"]
    owners = {row["code"]: row["reporta_a"] for row in current}
    assert owners[requested] == "CO-B"
    other = "TR-599-1" if requested == "IM-599-1" else "IM-599-1"
    assert owners[other] == "CO-A"


def test_599c_c05g_parada_is_not_transferable(tmp_path):
    registry = tmp_path / "registry.json"
    write_registry(registry, [_599c_row(status="PARADA", reporta_a="CO-A")])
    result = run_cli(
        registry,
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--codigo",
        "IM-599-1",
        "--by",
        "x",
        "--reason",
        "x",
    )
    assert result.returncode == 2 and "no esta viva" in result.stderr


# WOT-2026-232r: tests for the preflight receipt at the alta boundary.
def _232r_fecha(dias=0, hora="10:00:00+01:00"):
    """Build a timestamp relative to the live receipt cutoff.

    Before: the registry module exposes the authoritative cutoff date.
    During: add the requested day delta without hard-coding a calendar date.
    After: return an ISO timestamp suitable for an alta argument.
    """
    fecha = date.fromisoformat(_REGISTRY_OPS_MODULE.RECIBO_CUTOFF) + timedelta(
        days=dias
    )
    return f"{fecha.isoformat()}T{hora}"


def _232r_caso(
    tmp_path,
    monkeypatch,
    role,
    *,
    celda_de=True,
    started=None,
    ticket="WOT-2026-232z",
):
    """Create an isolated generated brief, receipt, and alta command.

    Before: the test needs no live registry, ledger, roster, templates, or config.
    During: copy the inputs, stub only the generator emission check, and emit the receipt.
    After: return paths and a complete command whose mutable options can be replaced by name.
    """
    import scripts.flight.gen_brief_roles as gen

    tmp_path.mkdir(parents=True, exist_ok=True)
    role_code = "IM" if role == "implantacion" else "TR"
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    document = tmp_path / (
        f"FICHA_{ticket}.md" if role == "implantacion" else "encargo.md"
    )
    document.write_text("documento WOT-2026-232z\n", encoding="utf-8", newline="\n")
    agents = tmp_path / "agents.json"
    agents.write_bytes((ROOT / ".agent/config/agents.json").read_bytes())
    templates = tmp_path / "templates"
    templates.mkdir()
    for name in ("BRIEF_IM_PLANTILLA.md", "BRIEF_TR_PLANTILLA.md"):
        (templates / name).write_bytes(
            (ROOT / "prompts/vuelo_pilares_templates" / name).read_bytes()
        )
    brief = tmp_path / "brief.md"
    tipo = "brief-im" if role == "implantacion" else "brief-tr"
    payload = {
        "tipo": tipo,
        "entradas": {
            "ficha": {
                "ruta": str(document),
                "sha12": hashlib.sha256(document.read_bytes()).hexdigest()[:12],
            }
        },
        "valores": {},
    }
    brief.write_text(
        "# Encargo generado\n"
        + "<!-- GENERADO por gen_brief_roles.py; Fuente: "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + " -->\n"
        + "contenido generado\n",
        encoding="utf-8",
        newline="\n",
    )
    receipt = tmp_path / "recibo.json"
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE._load_preflight_brief(), "TEMPLATES_DIR", templates
    )
    monkeypatch.setattr(gen, "_main", lambda argv: 0)
    preflight = _REGISTRY_OPS_MODULE._load_preflight_brief()
    receipt_rc = preflight.main(
        [
            "--rol",
            role,
            "--brief",
            str(brief),
            "--documento",
            str(document),
            *(["--ticket", ticket] if ticket is not None else []),
            "--reporta-a",
            "CO-232R",
            "--agents-json",
            str(agents),
            "--thread-id",
            f"thread-{role_code.lower()}-232r",
            "--out",
            str(receipt),
        ]
    )
    assert receipt_rc == 0
    args = [
        "alta",
        "--code",
        f"{role_code}-232r",
        "--role",
        role,
        "--slot",
        f"{role}-slot",
        "--thread-id",
        f"thread-{role_code.lower()}-232r",
        "--started",
        started or _232r_fecha(),
        "--status",
        "ACTIVA",
        "--reporta-a",
        "CO-232R",
        "--brief",
        str(brief),
        "--documento",
        str(document),
        "--recibo-preflight",
        str(receipt),
        "--agents-json",
        str(agents),
        "--quota-gate-rc",
        "0",
    ]
    if ticket is not None:
        args += ["--ticket", ticket]
    if celda_de:
        args += [
            "--celda-de",
            "im" if role == "implantacion" else "tr",
            "--orden-message-id",
            "123e4567-e89b-12d3-a456-426614174000",
            "--motivo",
            "m232r",
        ]
    else:
        args += [
            "--celda",
            json.dumps(
                {"builder": "codex"}
                if role == "implantacion"
                else {
                    "triador": "opencode nan/gemma4",
                    "revisor": "opencode nan/mimo-v2.6-flash",
                }
            ),
            "--lentes-previstas",
            _wot_183c_lenses_json(role),
        ]
    args += [
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--by",
        "builder-232r",
        "--reason",
        "preflight",
        "--apply",
    ]
    return SimpleNamespace(
        role=role,
        registry=registry,
        ledger=ledger,
        roster=roster,
        document=document,
        agents=agents,
        templates=templates,
        brief=brief,
        receipt=receipt,
        args=args,
    )


def _232r_alta(caso, capsys, *cambios):
    """Run registry_ops.main in process after named option substitutions.

    Before: caso.args is a complete isolated alta command.
    During: replace only the requested option/value pairs and capture both streams.
    After: return rc, stdout, stderr, and leave all artifacts available to the caller.
    """
    args = list(caso.args)
    for cambio in cambios:
        nombre, valor = cambio
        if nombre not in args:
            if valor is not None:
                args.extend([nombre, str(valor)])
            continue
        indice = args.index(nombre)
        if valor is None:
            del args[indice : indice + 2]
        else:
            args[indice + 1] = str(valor)
    rc = _REGISTRY_OPS_MODULE.main(args)
    salida = capsys.readouterr()
    return rc, salida.out, salida.err


def _232r_rechaza(caso, capsys, causa, *cambios, allow_ledger=False, startswith=False):
    """Assert a fail-closed alta and all protected artifact bytes.

    Before: the temporary registry has no sessions and no ledger or backups.
    During: invoke one malformed or mismatched preflight alta.
    After: rc 2 names the requested field and no protected artifact changed.
    """
    before = caso.registry.read_bytes()
    rc, _out, err = _232r_alta(caso, capsys, *cambios)
    assert rc == 2
    lines = [line for line in err.splitlines() if line.startswith("registry_ops: ")]
    assert lines
    line = lines[-1]
    if "; ejecuta:" in line:
        actual = line.removeprefix("registry_ops: ").split("; ejecuta:", 1)[0]
    else:
        actual = line
    if startswith:
        assert actual.startswith(causa), actual
    else:
        assert actual == causa, actual
    assert caso.registry.read_bytes() == before
    if allow_ledger:
        assert not caso.ledger.exists() or caso.ledger.read_bytes() in (b"", b"\n")
    else:
        assert not caso.ledger.exists()
    assert not list(caso.registry.parent.glob(caso.registry.name + ".bak*"))


@pytest.mark.parametrize(
    ("role", "celda_de"),
    [("implantacion", False), ("implantacion", True), ("triaje", True)],
    ids=["im-celda", "im-celda-de", "tr-celda-de"],
)
def test_232r_m502_conforme_guarda_recibo_preflight(
    tmp_path, monkeypatch, capsys, role, celda_de
):
    """Accept both governed roles and both cell declaration forms.

    Before: an isolated generated brief has a current receipt and every alta input.
    During: apply the alta through the in-process production entry point.
    After: the row stores independently calculated receipt and brief hashes.
    """
    caso = _232r_caso(tmp_path, monkeypatch, role, celda_de=celda_de)
    rc, _out, err = _232r_alta(caso, capsys)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    receipt_bytes = caso.receipt.read_bytes()
    assert row["recibo_preflight"] == {
        "ruta": str(caso.receipt.resolve()).replace("\\", "/"),
        "sha256": hashlib.sha256(receipt_bytes).hexdigest(),
        "encargo_sha256": hashlib.sha256(caso.brief.read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize(
    ("role", "celda_de"),
    [("implantacion", False), ("implantacion", True), ("triaje", True)],
    ids=["im-celda", "im-celda-de", "tr-celda-de"],
)
@pytest.mark.parametrize(
    "option,causa",
    [
        ("--recibo-preflight", "falta --recibo-preflight"),
        ("--brief", "--brief es obligatorio con --recibo-preflight"),
        ("--documento", "--documento es obligatorio con --recibo-preflight"),
        ("--reporta-a", "--reporta-a es obligatorio con --recibo-preflight"),
    ],
    ids=["sin-recibo", "sin-brief", "sin-documento", "sin-reporta-a"],
)
def test_232r_m502_faltan_opciones_del_recibo(
    tmp_path, monkeypatch, capsys, role, celda_de, option, causa
):
    """Reject each mandatory alta input when a receipt is supplied.

    Before: the valid case is prepared with all four linked options.
    During: remove one option by its name and run the real parser and validator.
    After: rc 2 names exactly the missing option and preserves artifacts.
    """
    caso = _232r_caso(tmp_path, monkeypatch, role, celda_de=celda_de)
    _232r_rechaza(caso, capsys, causa, (option, None))


@pytest.mark.parametrize(
    ("role", "celda_de"),
    [("implantacion", False), ("implantacion", True), ("triaje", True)],
    ids=["im-celda", "im-celda-de", "tr-celda-de"],
)
def test_232r_m502_identidad_recibo_rechaza_cada_campo(
    tmp_path, monkeypatch, capsys, role, celda_de
):
    """Reject receipt identity mismatches for role, ticket, thread, and coordinator.

    Before: one receipt is issued for the exact alta identity.
    During: mutate one scalar in the receipt while retaining valid JSON structure.
    After: rc 2 names the mismatching identity field and performs no write.
    """
    for campo, valor in (
        ("rol", "triaje" if role == "implantacion" else "implantacion"),
        ("ticket", "WOT-2026-232y"),
        ("threadId", "thread-otro"),
        ("reporta_a", "CO-OTRA"),
    ):
        caso = _232r_caso(tmp_path / campo, monkeypatch, role, celda_de=celda_de)
        receipt = json.loads(caso.receipt.read_text(encoding="utf-8"))
        receipt[campo] = valor
        caso.receipt.write_text(
            json.dumps(receipt) + "\n", encoding="utf-8", newline="\n"
        )
        _232r_rechaza(caso, capsys, f"recibo-preflight: {campo}")


@pytest.mark.parametrize(
    ("role", "celda_de"),
    [("implantacion", False), ("implantacion", True), ("triaje", True)],
    ids=["im-celda", "im-celda-de", "tr-celda-de"],
)
def test_232r_m502_rutas_y_huellas_del_encargo_documento(
    tmp_path, monkeypatch, capsys, role, celda_de
):
    """Reject changed brief bytes and both route identity mismatches.

    Before: a valid receipt and two distinct temporary directories exist.
    During: alter one byte or use an equivalent file under another path.
    After: rc 2 names the precise route or digest field and nothing is written.
    """
    caso = _232r_caso(tmp_path / "bytes", monkeypatch, role, celda_de=celda_de)
    caso.brief.write_bytes(caso.brief.read_bytes() + b"x")
    _232r_rechaza(caso, capsys, "recibo-preflight: encargo.sha256")
    caso = _232r_caso(tmp_path / "brief-route", monkeypatch, role, celda_de=celda_de)
    other_dir = caso.brief.parent / "other-folder"
    other_dir.mkdir()
    other = other_dir / "brief-copy.md"
    other.write_bytes(caso.brief.read_bytes())
    _232r_rechaza(caso, capsys, "recibo-preflight: encargo.ruta", ("--brief", other))
    caso = _232r_caso(tmp_path / "document-route", monkeypatch, role, celda_de=celda_de)
    other_dir = caso.document.parent / "other-folder"
    other_dir.mkdir()
    other = other_dir / caso.document.name
    other.write_bytes(caso.document.read_bytes())
    _232r_rechaza(
        caso, capsys, "recibo-preflight: documento.ruta", ("--documento", other)
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    ("shape_field", "shape_value", "shape_cause"),
    [
        ("version", True, "recibo-preflight: version"),
        ("version", 2, "recibo-preflight: version"),
        ("threadId", "", "recibo-preflight: threadId"),
        ("encargo", "texto", "recibo-preflight: encargo"),
        (None, "[", "recibo-preflight invalido:"),
        (None, "[]", "recibo-preflight: claves"),
    ],
    ids=[
        "version-bool",
        "version-2",
        "thread-vacio",
        "encargo-texto",
        "json-roto",
        "lista",
    ],
)
def test_232r_m502_plantilla_nombre_y_forma(
    tmp_path, monkeypatch, capsys, role, shape_field, shape_value, shape_cause
):
    """Reject template identity and every closed receipt shape mutation.

    Before: one valid receipt is emitted in a temporary fixture.
    During: change template name, scalar types, container type, JSON bytes, or existence.
    After: each invocation returns rc 2 with a diagnostic naming the violated field.
    """
    caso = _232r_caso(tmp_path / "template", monkeypatch, role)
    receipt = json.loads(caso.receipt.read_text(encoding="utf-8"))
    receipt["plantilla"]["nombre"] = (
        "BRIEF_TR_PLANTILLA.md" if role == "implantacion" else "BRIEF_IM_PLANTILLA.md"
    )
    caso.receipt.write_text(json.dumps(receipt) + "\n", encoding="utf-8", newline="\n")
    _232r_rechaza(caso, capsys, "recibo-preflight: plantilla.nombre")
    caso = _232r_caso(tmp_path / "forma", monkeypatch, role)
    if shape_field is None:
        caso.receipt.write_text(shape_value, encoding="utf-8", newline="\n")
    else:
        receipt = json.loads(caso.receipt.read_text(encoding="utf-8"))
        receipt[shape_field] = shape_value
        caso.receipt.write_text(
            json.dumps(receipt) + "\n", encoding="utf-8", newline="\n"
        )
    _232r_rechaza(
        caso,
        capsys,
        shape_cause,
        startswith=shape_field is None and shape_value == "[",
    )
    caso = _232r_caso(tmp_path / "uppercase", monkeypatch, role)
    receipt = json.loads(caso.receipt.read_text(encoding="utf-8"))
    receipt["encargo"]["sha256"] = receipt["encargo"]["sha256"].upper()
    caso.receipt.write_text(json.dumps(receipt) + "\n", encoding="utf-8", newline="\n")
    _232r_rechaza(caso, capsys, "recibo-preflight: encargo.sha256")
    caso = _232r_caso(tmp_path / "missing", monkeypatch, role)
    caso.receipt.unlink()
    _232r_rechaza(
        caso,
        capsys,
        "--recibo-preflight no se puede leer:",
        startswith=True,
    )


@pytest.mark.parametrize(
    ("missing_key", "parent", "cause"),
    [
        ("version", None, "falta version"),
        ("rol", None, "falta rol"),
        ("ticket", None, "falta ticket"),
        ("threadId", None, "falta threadId"),
        ("reporta_a", None, "falta reporta_a"),
        ("encargo", None, "falta encargo"),
        ("documento", None, "falta documento"),
        ("plantilla", None, "falta plantilla"),
        ("asignaciones", None, "falta asignaciones"),
        ("ruta", "encargo", "falta recibo-preflight.encargo.ruta"),
        ("sha256", "encargo", "falta recibo-preflight.encargo.sha256"),
        ("ruta", "documento", "falta recibo-preflight.documento.ruta"),
        ("sha12", "documento", "falta recibo-preflight.documento.sha12"),
        ("nombre", "plantilla", "falta recibo-preflight.plantilla.nombre"),
        ("sha12", "plantilla", "falta recibo-preflight.plantilla.sha12"),
        ("sha12", "asignaciones", "falta recibo-preflight.asignaciones.sha12"),
        ("sobrante", "__extra__", "sobra sobrante"),
    ],
    ids=[
        "outer-version",
        "outer-rol",
        "outer-ticket",
        "outer-threadId",
        "outer-reporta_a",
        "outer-encargo",
        "outer-documento",
        "outer-plantilla",
        "outer-asignaciones",
        "encargo-ruta",
        "encargo-sha256",
        "documento-ruta",
        "documento-sha12",
        "plantilla-nombre",
        "plantilla-sha12",
        "asignaciones-sha12",
        "extra-outer",
    ],
)
def test_232r_m502_recibo_claves_externas_e_internas(
    tmp_path, monkeypatch, capsys, missing_key, parent, cause
):
    """Reject each missing receipt key and an unexpected key.

    Before: the receipt has the exact closed nine-key outer schema and four inner schemas.
    During: remove each key independently, then add one key to the outer object.
    After: every case is rc 2 and identifies the missing or extra path.
    """
    caso = _232r_caso(tmp_path, monkeypatch, "triaje", celda_de=True, ticket=None)
    receipt = json.loads(caso.receipt.read_text(encoding="utf-8"))
    outer = {
        "version",
        "rol",
        "ticket",
        "threadId",
        "reporta_a",
        "encargo",
        "documento",
        "plantilla",
        "asignaciones",
    }
    assert set(receipt) == outer
    assert set(receipt["encargo"]) == {"ruta", "sha256"}
    assert set(receipt["documento"]) == {"ruta", "sha12"}
    assert set(receipt["plantilla"]) == {"nombre", "sha12"}
    assert set(receipt["asignaciones"]) == {"sha12"}
    if parent == "__extra__":
        receipt[missing_key] = 1
    elif parent is None:
        del receipt[missing_key]
    else:
        del receipt[parent][missing_key]
    caso.receipt.write_text(json.dumps(receipt) + "\n", encoding="utf-8", newline="\n")
    _232r_rechaza(caso, capsys, cause)


def test_232r_m502_rutas_relativas_y_tr_sin_ticket(tmp_path, monkeypatch, capsys):
    """Accept relative CLI paths and a ticketless TR receipt.

    Before: all files live in one temporary directory and the TR receipt has null ticket.
    During: chdir to the directory and pass relative paths to the in-process alta.
    After: both valid boundary forms return rc 0 and the TR row keeps ticket null.
    """
    caso = _232r_caso(
        tmp_path / "relative", monkeypatch, "triaje", celda_de=True, ticket=None
    )
    with monkeypatch.context() as local:
        local.chdir(caso.registry.parent)
        relative = []
        for option in ("--brief", "--documento", "--recibo-preflight"):
            relative += [option, Path(caso.args[caso.args.index(option) + 1]).name]
        args = list(caso.args)
        for option, name in zip(relative[::2], relative[1::2], strict=True):
            args[args.index(option) + 1] = name
        args[args.index("--registry") + 1] = caso.registry.name
        args[args.index("--ledger") + 1] = caso.ledger.name
        args[args.index("--roster") + 1] = caso.roster.name
        assert _REGISTRY_OPS_MODULE.main(args) == 0
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    assert row.get("ticket") is None
    caso = _232r_caso(
        tmp_path / "ticket-in-receipt",
        monkeypatch,
        "triaje",
        celda_de=True,
        ticket="WOT-2026-232z",
    )
    _232r_rechaza(caso, capsys, "recibo-preflight: ticket", ("--ticket", None))


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m503_fotos_vivas_y_rol_no_afectado(tmp_path, monkeypatch, capsys, role):
    """Recompute document, selected template, and assignments fingerprints.

    Before: an issued receipt is used for a dry-run alta after each live-input mutation.
    During: change one current input or only the other role's template.
    After: the three selected mutations reject with their field; the other template passes.
    """
    for field, mutate in (
        (
            "documento.sha12",
            lambda c: c.document.write_bytes(c.document.read_bytes() + b"x"),
        ),
        (
            "plantilla.sha12",
            lambda c: (
                c.templates
                / (
                    "BRIEF_IM_PLANTILLA.md"
                    if c.role == "implantacion"
                    else "BRIEF_TR_PLANTILLA.md"
                )
            ).write_bytes(b"changed\n"),
        ),
        (
            "asignaciones.sha12",
            lambda c: c.agents.write_bytes(c.agents.read_bytes() + b"\n"),
        ),
    ):
        caso = _232r_caso(tmp_path / field.replace(".", "-"), monkeypatch, role)
        mutate(caso)
        _232r_rechaza(caso, capsys, f"recibo-preflight: {field}")
    caso = _232r_caso(tmp_path / "other-template", monkeypatch, role)
    other = (
        "BRIEF_TR_PLANTILLA.md" if role == "implantacion" else "BRIEF_IM_PLANTILLA.md"
    )
    (caso.templates / other).write_bytes(b"other\n")
    rc, _out, err = _232r_alta(caso, capsys)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"]
    assert row and "recibo_preflight" in row[0]


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m504_no_regenera_el_encargo(tmp_path, monkeypatch, capsys, role):
    """Accept a valid receipt when the generator disappears or raises.

    Before: the receipt is emitted once and remains current.
    During: remove the generator module or make its checker raise after emission.
    After: both altas return rc 0, proving alta validates the receipt without regenerating.
    """
    import scripts.flight as package
    import scripts.flight.gen_brief_roles as gen

    for broken in ("missing", "raises"):
        if broken == "raises":
            monkeypatch.setitem(sys.modules, "scripts.flight.gen_brief_roles", gen)
            monkeypatch.setattr(package, "gen_brief_roles", gen, raising=False)
        caso = _232r_caso(tmp_path / broken, monkeypatch, role)
        if broken == "missing":
            monkeypatch.setitem(sys.modules, "scripts.flight.gen_brief_roles", None)
            monkeypatch.delattr(package, "gen_brief_roles", raising=False)
        else:
            monkeypatch.setattr(
                gen,
                "_main",
                lambda argv: (_ for _ in ()).throw(AssertionError("no regenerar")),
            )
        rc, _out, err = _232r_alta(caso, capsys)
        assert rc == 0, err
        row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"]
        assert row and "recibo_preflight" in row[0]


def test_232r_m502_segunda_validacion_bajo_cerrojo(tmp_path, monkeypatch, capsys):
    """Reject a brief altered between preflight validations under the lock.

    Before: the first validation has a valid receipt and an empty registry.
    During: the roster gate changes one brief byte before the locked second validation.
    After: rc 2 names encargo.sha256 and no registry, backup, or ledger row exists.
    """
    caso = _232r_caso(tmp_path, monkeypatch, "triaje")
    real = _REGISTRY_OPS_MODULE._check_roster_gate

    def alter(path):
        caso.brief.write_bytes(caso.brief.read_bytes() + b"x")
        return real(path)

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_check_roster_gate", alter)
    _232r_rechaza(caso, capsys, "recibo-preflight: encargo.sha256", allow_ledger=True)


def _232r_sin_recibo(caso):
    """Remove the optional receipt from an isolated alta command.

    Before: caso contains the complete generated receipt-backed command.
    During: remove only the receipt option, preserving all ordinary alta inputs.
    After: return the command fixture for a cutoff or waiver test.
    """
    args = list(caso.args)
    indice = args.index("--recibo-preflight")
    del args[indice : indice + 2]
    return args


def _232r_main(caso, capsys, args):
    """Run an isolated registry command in process.

    Before: args points only to temporary registry artifacts.
    During: invoke registry_ops.main and capture both output streams.
    After: return rc, stdout and stderr for an explicit assertion.
    """
    rc = _REGISTRY_OPS_MODULE.main(args)
    salida = capsys.readouterr()
    return rc, salida.out, salida.err


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m506_vispera_sin_recibo_conserva_fila(
    tmp_path, monkeypatch, capsys, role
):
    """M5-06: the day before the cutoff keeps receipt-free IM/TR altas valid."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(-1))
    args = _232r_sin_recibo(caso)
    rc, _out, err = _232r_main(caso, capsys, args)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    assert "recibo_preflight" not in row


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    "started",
    ["cutoff-10", "cutoff-midnight", "cutoff-unreadable"],
    ids=["10h", "midnight", "unreadable"],
)
def test_232r_m506_corte_o_fecha_ilegible_exige_recibo(
    tmp_path, monkeypatch, capsys, role, started
):
    """M5-06: cutoff times and unreadable dates fail closed for both roles."""
    value = (
        _232r_fecha(0, "10:00:00+01:00")
        if started == "cutoff-10"
        else _232r_fecha(0, "00:00:00+01:00")
        if started == "cutoff-midnight"
        else "no-es-fecha"
    )
    caso = _232r_caso(tmp_path / f"{role}-{started}", monkeypatch, role, started=value)
    _232r_rechaza(
        caso,
        capsys,
        "falta --recibo-preflight",
        ("--recibo-preflight", None),
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m506_corte_00h30_zona_mas_dos_exige_recibo(
    tmp_path, monkeypatch, capsys, role
):
    """M5-06: cutoff instant at 00:30 +02:00 is exigible."""
    caso = _232r_caso(
        tmp_path, monkeypatch, role, started=_232r_fecha(0, "00:30:00+02:00")
    )
    _232r_rechaza(
        caso,
        capsys,
        "falta --recibo-preflight",
        ("--recibo-preflight", None),
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m506_vispera_23h30_zona_menos_cinco_no_exige_recibo(
    tmp_path, monkeypatch, capsys, role
):
    """M5-06: the prior written date at 23:30 -05:00 remains exempt."""
    caso = _232r_caso(
        tmp_path, monkeypatch, role, started=_232r_fecha(-1, "23:30:00-05:00")
    )
    rc, _out, err = _232r_main(caso, capsys, _232r_sin_recibo(caso))
    assert rc == 0, err


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    "previous_role,previous_receipt,previous_started,expected_rc",
    [
        ("implantacion", True, 0, 2),
        ("triaje", True, 0, 2),
        ("triaje", False, 0, 0),
        ("orquestadora", True, 0, 0),
        ("triaje", True, -1, 0),
    ],
    ids=[
        "im-con-recibo",
        "tr-con-recibo",
        "tr-sin-recibo",
        "orq-con-recibo",
        "tr-recibo-vispera",
    ],
)
def test_232r_m506_fila_previa_parametrizada_activa_regla_b(
    tmp_path,
    monkeypatch,
    capsys,
    role,
    previous_role,
    previous_receipt,
    previous_started,
    expected_rc,
):
    """M5-06: only a same-role IM/TR receipt from cutoff activates rule b."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(-1))
    previous = {
        "code": "PREVIO-232R",
        "role": previous_role,
        "slot": "triaje-slot",
        "threadId": "thread-previo",
        "started": _232r_fecha(previous_started),
        "status": "ACTIVA",
        "reporta_a": "CO-232R",
    }
    if previous_receipt:
        previous["recibo_preflight"] = {
            "ruta": str(caso.receipt.resolve()).replace("\\", "/"),
            "sha256": hashlib.sha256(caso.receipt.read_bytes()).hexdigest(),
            "encargo_sha256": hashlib.sha256(caso.brief.read_bytes()).hexdigest(),
        }
    write_registry(caso.registry, [previous])
    if expected_rc == 2:
        _232r_rechaza(
            caso,
            capsys,
            "falta --recibo-preflight",
            ("--recibo-preflight", None),
        )
    else:
        rc, _out, err = _232r_main(caso, capsys, _232r_sin_recibo(caso))
        assert rc == 0, err
        rows = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"]
        assert "recibo_preflight" not in rows[-1]


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m506_recibo_voluntario_vispera_y_huella_cambiada(
    tmp_path, monkeypatch, capsys, role
):
    """M5-06: a voluntary pre-cutoff receipt is stored and remains hash-bound."""
    caso = _232r_caso(tmp_path / "valid", monkeypatch, role, started=_232r_fecha(-1))
    rc, _out, err = _232r_main(caso, capsys, caso.args)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    assert (
        row["recibo_preflight"]["encargo_sha256"]
        == hashlib.sha256(caso.brief.read_bytes()).hexdigest()
    )
    bad = _232r_caso(tmp_path / "bad", monkeypatch, role, started=_232r_fecha(-1))
    bad.brief.write_bytes(bad.brief.read_bytes() + b"x")
    _232r_rechaza(bad, capsys, "recibo-preflight: encargo.sha256")


def _232r_rol_no_gobernado(tmp_path, role, started):
    """Build an isolated alta for a role outside IM/TR.

    Before: the test needs a role that never enters the preflight policy.
    During: compose only the common alta options and temporary paths.
    After: return the case and command for a direct main invocation.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    write_registry(registry)
    write_roster(roster)
    args = [
        "alta",
        "--code",
        role.upper() + "-232R",
        "--role",
        role,
        "--slot",
        role + "-slot",
        "--thread-id",
        "thread-" + role,
        "--started",
        started,
        "--status",
        "ACTIVA",
        "--reporta-a",
        "CO-232R",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--by",
        "builder-232r",
        "--reason",
        "role-no-preflight",
        "--apply",
    ]
    return SimpleNamespace(registry=registry, ledger=ledger, args=args)


@pytest.mark.parametrize("role", ["orquestadora", "supervisora"], ids=["orq", "sup"])
def test_232r_m508_roles_no_gobernados_no_piden_recibo(
    tmp_path, monkeypatch, capsys, role
):
    """M5-08: coordinator and supervisor altas remain receipt-free."""
    caso = _232r_rol_no_gobernado(tmp_path, role, _232r_fecha(0))
    rc, _out, err = _232r_main(caso, capsys, caso.args)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    assert row["role"] == role
    assert "recibo_preflight" not in row


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m508_operaciones_sobre_filas_sin_recibo_no_lo_exigen(
    tmp_path, monkeypatch, capsys, role
):
    """M5-08: every non-alta operation preserves a receipt-free IM/TR row."""
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    roster = tmp_path / "roster.json"
    comms = tmp_path / "comms.jsonl"
    code = role.upper() + "-232R-OPS"
    rows = [
        {
            "code": code,
            "role": role,
            "slot": role + "-slot",
            "threadId": "thread-1",
            "started": _232r_fecha(0),
            "status": "ACTIVA",
            "reporta_a": "CO-A",
        },
        {
            "code": "TR-RECIBO",
            "role": "triaje",
            "slot": "tr-slot",
            "threadId": "thread-receipt",
            "started": _232r_fecha(0),
            "status": "ACTIVA",
            "reporta_a": "CO-X",
            "recibo_preflight": {"waiver": "previo"},
        },
    ]
    write_registry(registry, rows)
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    nota = [
        "nota",
        "--code",
        code,
        "--nota",
        "nota-232r",
        "--by",
        "b",
        "--reason",
        "n",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]
    rc, _out, err = _232r_main(SimpleNamespace(), capsys, nota)
    assert rc == 0, err
    pause = [
        "asiento",
        "--code",
        code,
        "--status",
        "PAUSADA",
        "--espera",
        "espera",
        "--by",
        "b",
        "--reason",
        "p",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]
    rc, _out, err = _232r_main(SimpleNamespace(), capsys, pause)
    assert rc == 0, err
    paused = {
        row["code"]: row
        for row in json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    }[code]
    assert paused["status"] == "PAUSADA"
    assert paused["pausa"]["espera"] == "espera"
    resume = [
        "asiento",
        "--code",
        code,
        "--status",
        "ACTIVA",
        "--by",
        "b",
        "--reason",
        "r",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]
    rc, _out, err = _232r_main(SimpleNamespace(), capsys, resume)
    assert rc == 0, err
    transfer = [
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--sin-aviso",
        code,
        "--by",
        "b",
        "--reason",
        "t",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--comms-ledger",
        str(comms),
        "--apply",
    ]
    rc, _out, err = _232r_main(SimpleNamespace(), capsys, transfer)
    assert rc == 0, err
    settle = [
        "asiento",
        "--code",
        code,
        "--status",
        "ASENTADA",
        "--lentes",
        json.dumps(_canonical_lenses()),
        "--by",
        "b",
        "--reason",
        "s",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--roster",
        str(roster),
        "--apply",
    ]
    rc, _out, err = _232r_main(SimpleNamespace(), capsys, settle)
    assert rc == 0, err
    current = {
        row["code"]: row
        for row in json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    }
    expected = dict(rows[0])
    expected.update(
        {
            "nota": "nota-232r",
            "status": "ASENTADA",
            "reporta_a": "CO-B",
            "lentes": _canonical_lenses(),
        }
    )
    assert current[code] == expected
    assert "recibo_preflight" not in current[code]


def test_232r_m508_alta_carga_preflight_solo_con_recibo(tmp_path, monkeypatch, capsys):
    """M5-08: registry_ops lazy-loads preflight only when a receipt is supplied."""
    module = _183n_load_module("registry_ops_232r_lazy")
    seen = []
    real_spec = importlib.util.spec_from_file_location

    def spy(name, location, *args, **kwargs):
        seen.append((name, str(location)))
        return real_spec(name, location, *args, **kwargs)

    monkeypatch.setattr(module.importlib.util, "spec_from_file_location", spy)
    old = _232r_caso(tmp_path / "old", monkeypatch, "triaje", started=_232r_fecha(-1))
    old_args = _232r_sin_recibo(old)
    seen.clear()
    assert module.main(old_args) == 0
    assert not any("preflight_brief" in path for _name, path in seen)
    seen.clear()
    current = _232r_caso(
        tmp_path / "current", monkeypatch, "triaje", started=_232r_fecha(-1)
    )
    seen.clear()
    assert module.main(current.args) == 0
    assert any("preflight_brief" in path for _name, path in seen)
    capsys.readouterr()


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m509_renuncia_aplicada_guarda_fila_libro_y_aviso(
    tmp_path, monkeypatch, capsys, role
):
    """M5-09: an explicit waiver records its motive in every required surface."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(0))
    args = [
        *_232r_sin_recibo(caso),
        "--recibo-preflight-waiver",
        "  generador caido  ",
    ]
    rc, out, err = _232r_main(caso, capsys, args)
    assert rc == 0
    assert out == ""
    avisos = [
        line for line in err.splitlines() if "AVISO recibo-preflight-waiver" in line
    ]
    assert len(avisos) == 1
    assert "generador caido" in err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][0]
    expected_hash = hashlib.sha256(caso.brief.read_bytes()).hexdigest()
    assert row["recibo_preflight"] == {
        "waiver": "generador caido",
        "encargo_sha256": expected_hash,
    }
    ledger_row = json.loads(caso.ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert ledger_row["recibo_preflight_waiver"] == "generador caido"
    assert ledger_row["change"] == "alta"


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m509_renuncia_simulacion_no_escribe_y_no_carga_preflight(
    tmp_path, monkeypatch, capsys, role
):
    """M5-09: dry-run waiver returns the row and has no filesystem effects."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(0))
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE,
        "_load_preflight_brief",
        lambda: (_ for _ in ()).throw(AssertionError("no cargar preflight")),
    )
    args = [*_232r_sin_recibo(caso), "--recibo-preflight-waiver", "sin generador"]
    apply_index = args.index("--apply")
    del args[apply_index]
    before = caso.registry.read_bytes()
    rc, out, err = _232r_main(caso, capsys, args)
    assert rc == 0
    assert err.count("AVISO recibo-preflight-waiver") == 1
    item = json.loads(out)
    assert item["recibo_preflight"] == {
        "waiver": "sin generador",
        "encargo_sha256": hashlib.sha256(caso.brief.read_bytes()).hexdigest(),
    }
    assert caso.registry.read_bytes() == before
    assert not caso.ledger.exists()


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    "failure",
    [
        "empty",
        "spaces",
        "with-receipt",
        "pre-cutoff",
        "no-brief",
        "missing-brief",
        "no-reporta-a",
    ],
    ids=[
        "motivo-vacio",
        "motivo-espacios",
        "junto-recibo",
        "antes-corte",
        "sin-brief",
        "brief-inexistente",
        "sin-reporta-a",
    ],
)
def test_232r_m509_renuncia_rechaza_cada_causa(
    tmp_path, monkeypatch, capsys, role, failure
):
    """M5-09: each invalid waiver form rejects for both governed roles."""
    caso = _232r_caso(
        tmp_path,
        monkeypatch,
        role,
        started=_232r_fecha(-1) if failure == "pre-cutoff" else _232r_fecha(0),
    )
    if failure == "empty":
        cambios = (("--recibo-preflight", None), ("--recibo-preflight-waiver", ""))
        causa = "registry_ops: --recibo-preflight-waiver no puede estar vacio"
    elif failure == "spaces":
        cambios = (("--recibo-preflight", None), ("--recibo-preflight-waiver", "   "))
        causa = "registry_ops: --recibo-preflight-waiver no puede estar vacio"
    elif failure == "with-receipt":
        cambios = (("--recibo-preflight-waiver", "duplicado"),)
        causa = "registry_ops: --recibo-preflight-waiver no se puede combinar con --recibo-preflight"
    elif failure == "pre-cutoff":
        cambios = (
            ("--recibo-preflight", None),
            ("--recibo-preflight-waiver", "no procede"),
        )
        causa = "registry_ops: --recibo-preflight-waiver solo procede cuando el recibo es exigible"
    elif failure == "no-brief":
        cambios = (
            ("--recibo-preflight", None),
            ("--brief", None),
            ("--recibo-preflight-waiver", "falta encargo"),
        )
        causa = "registry_ops: --recibo-preflight-waiver exige --brief"
    elif failure == "missing-brief":
        cambios = (
            ("--recibo-preflight", None),
            ("--brief", caso.brief.parent / "no-existe.md"),
            ("--recibo-preflight-waiver", "brief roto"),
        )
        causa = "registry_ops: --brief no se puede leer para la renuncia:"
    else:
        cambios = (
            ("--recibo-preflight", None),
            ("--reporta-a", None),
            ("--recibo-preflight-waiver", "falta coordinadora"),
        )
        causa = "registry_ops: --recibo-preflight-waiver exige --reporta-a"
    _232r_rechaza(
        caso,
        capsys,
        causa,
        *cambios,
        startswith=failure == "missing-brief",
    )


def test_232r_m509_renuncia_rechaza_orquestadora(tmp_path, monkeypatch, capsys):
    """M5-09: an orchestrator cannot use a preflight waiver."""
    caso = _232r_rol_no_gobernado(tmp_path, "orquestadora", _232r_fecha(0))
    _232r_rechaza(
        caso,
        capsys,
        "registry_ops: --recibo-preflight-waiver solo procede cuando el recibo es exigible",
        ("--recibo-preflight-waiver", "no procede"),
    )


def test_232r_m509_renuncia_no_saltea_ticket_en_im(tmp_path, monkeypatch, capsys):
    """M5-09: an IM ticket mismatch remains independently enforced."""
    caso = _232r_caso(tmp_path, monkeypatch, "implantacion", started=_232r_fecha(0))
    mismatched_brief = caso.brief.parent / "BRIEF_IM232_WOT-2026-232x_v1.md"
    mismatched_brief.write_bytes(caso.brief.read_bytes())
    _232r_rechaza(
        caso,
        capsys,
        "registry_ops: --ticket no coincide con el ticket declarado en --brief",
        ("--brief", mismatched_brief),
        ("--recibo-preflight", None),
        ("--recibo-preflight-waiver", "motivo"),
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m509_renuncia_no_saltea_cupo(tmp_path, monkeypatch, capsys, role):
    """M5-09: a receipt waiver does not waive quota rc 4 for either role."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(0))
    _232r_rechaza(
        caso,
        capsys,
        "registry_ops: alta de IM/TR con quota-gate-rc=4 exige --quota-gate-waiver",
        ("--quota-gate-rc", "4"),
        ("--recibo-preflight", None),
        ("--recibo-preflight-waiver", "motivo"),
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
@pytest.mark.parametrize(
    "env_name",
    ["RECIBO_PREFLIGHT_WAIVER", "recibo_preflight_waiver"],
    ids=["uppercase", "lowercase"],
)
def test_232r_m509_entorno_no_activa_renuncia(
    tmp_path, monkeypatch, capsys, role, env_name
):
    """M5-09: environment variables cannot substitute the explicit option."""
    monkeypatch.setenv(env_name, "desde-entorno")
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(0))
    _232r_rechaza(
        caso,
        capsys,
        "falta --recibo-preflight",
        ("--recibo-preflight", None),
    )


@pytest.mark.parametrize("role", ["implantacion", "triaje"], ids=["im", "tr"])
def test_232r_m509_fila_renunciada_posterior_no_habilita_vuelve_a_renunciar(
    tmp_path, monkeypatch, capsys, role
):
    """M5-09: a later waived row still requires an explicit waiver before cutoff."""
    caso = _232r_caso(tmp_path, monkeypatch, role, started=_232r_fecha(-1))
    previous = {
        "code": role.upper() + "-RENUNCIADA",
        "role": role,
        "slot": "slot",
        "threadId": "thread-renunciada",
        "started": _232r_fecha(0),
        "status": "ACTIVA",
        "reporta_a": "CO-232R",
        "recibo_preflight": {
            "waiver": "motivo",
            "encargo_sha256": hashlib.sha256(caso.brief.read_bytes()).hexdigest(),
        },
    }
    write_registry(caso.registry, [previous])
    _232r_rechaza(
        caso, capsys, "falta --recibo-preflight", ("--recibo-preflight", None)
    )
    args = [*_232r_sin_recibo(caso), "--recibo-preflight-waiver", "nuevo motivo"]
    rc, _out, err = _232r_main(caso, capsys, args)
    assert rc == 0, err
    row = json.loads(caso.registry.read_text(encoding="utf-8"))["sessions"][-1]
    assert row["recibo_preflight"] == {
        "waiver": "nuevo motivo",
        "encargo_sha256": hashlib.sha256(caso.brief.read_bytes()).hexdigest(),
    }


def test_369g_o10_excepcion_m8_sigue_rechazada(tmp_path) -> None:
    """o-10 mantiene rechazada la excepcion M8 con el motivo vigente.

    Before: el registro y un ordenes_usuario.jsonl valido contienen la misma orden.
    During: se solicita alta con --apply y la excepcion por orden.
    After: rc 2, texto nuevo, bytes intactos y ningun ledger.
    """
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    orders = tmp_path / "ordenes_usuario.jsonl"
    write_registry(registry)
    order_id = "00000000-0000-4000-8000-000000000001"
    orders.write_text(
        json.dumps(
            {
                "tipo": "orden",
                "messageId": order_id,
                "fecha": "2026-12-01T10:00:00.000Z",
                "hilo": "h1",
                "texto": "texto",
                "resumen": "resumen",
                "anotada_por": "CO-1",
                "pendientes": [],
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    before_registry = registry.read_bytes()
    before_orders = orders.read_bytes()
    result = run_cli(
        registry,
        *_wot_183c_alta_args(),
        "--orden-message-id",
        order_id,
        "--lentes-previstas",
        json.dumps(
            [
                "opencode|nan/deepseek-v4-flash",
                "opencode|nan/qwen4-35b-a3b",
            ]
        ),
        "--apply",
        ledger=ledger,
    )
    assert result.returncode == 2, "o-10 rc"
    assert (
        "excepcion M8 no disponible: el registro de ordenes del usuario no declara "
        "alcance; para otras lentes, cambia su fila del panel de asignaciones"
    ) in result.stderr, f"o-10 texto {result.stderr!r}"
    assert "aun no existe" not in result.stderr, "o-10 viejo"
    assert registry.read_bytes() == before_registry, "o-10 bytes"
    assert orders.read_bytes() == before_orders, "o-10 bytes"
    assert not ledger.exists(), "o-10 bytes"


def _384b_exception_text(call):
    """Capture a production exception as text for an id-bearing assertion.

    Before: ``call`` is a zero-argument production invocation that may fail.
    During: execute it and prefix any exception with its class name.
    After: return the captured diagnostic or a visible no-error marker.
    """
    try:
        value = call()
    except Exception as exc:
        code = getattr(exc, "code", None)
        suffix = f"(code={code})" if code is not None else ""
        return f"{type(exc).__name__}{suffix}: {exc}"
    return f"sin error: {value!r}"


def _384b_document():
    """Load a private in-memory copy of the declared panel.

    Before: the repository contains the agents declaration used by production.
    During: parse it and isolate the mutable assignment tree by JSON copying.
    After: return the document and its assignment/backend-key views.
    """
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    return (
        document,
        document["asignaciones"],
        document["ensemble_registry"]["backend_keys"],
    )


@pytest.mark.parametrize(
    ("papel", "defecto"),
    [
        ("lector", "sin_candidato"),
        ("verificador.im", "sin_candidato"),
        ("verificador.tr", "sin_candidato"),
        ("riesgo", "sin_candidato"),
        ("lector", "sin_registro"),
        ("verificador.im", "sin_registro"),
        ("verificador.tr", "sin_registro"),
        ("riesgo", "sin_registro"),
    ],
    ids=[
        "lector-sin_candidato",
        "verificador_im-sin_candidato",
        "verificador_tr-sin_candidato",
        "riesgo-sin_candidato",
        "lector-sin_registro",
        "verificador_im-sin_registro",
        "verificador_tr-sin_registro",
        "riesgo-sin_registro",
    ],
)
def test_384b_b02_alta_clave_mala_se_rechaza(papel, defecto):
    """Reject a bad declared paper key before resolving the requested cell.

    Before: one declared paper contains the synthetic bad key.
    During: invoke the real panel option resolver for the other cell.
    After: the diagnostic names the key, list, and missing registry relation.
    """
    document, _assignments, _backend_keys = _384b_document()
    assignments = json.loads(json.dumps(document["asignaciones"]))
    backend_keys = document["ensemble_registry"]["backend_keys"]
    papers = assignments["lentes_p34"]["papeles"]
    if "riesgo" not in papers:
        papers["riesgo"] = list(papers["lector"][:2])
    if "." in papel:
        parent, cell = papel.split(".")
        target = papers[parent][cell]
    else:
        target = papers[papel]
    target.append("K_MALA")
    if defecto == "sin_candidato":
        backend_keys = dict(backend_keys)
        backend_keys["K_MALA"] = dict(next(iter(backend_keys.values())))
    else:
        assignments["lentes_p34"]["candidatos"].append({"backend_key": "K_MALA"})
    resolver = _REGISTRY_OPS_MODULE._load_assignment_resolver()
    cell = "tr" if papel == "verificador.im" else "im"
    text = _384b_exception_text(
        lambda: _REGISTRY_OPS_MODULE._panel_paper_options(
            resolver,
            document,
            assignments,
            backend_keys,
            "familia-autor",
            "modelo-autor",
            "familia-revisor",
            "modelo-revisor",
            cell,
        )
    )
    expected_list = f"asignaciones.lentes_p34.papeles.{papel}"
    expected_defect = (
        "asignaciones.lentes_p34.candidatos"
        if defecto == "sin_candidato"
        else "ensemble_registry.backend_keys"
    )
    assert "AsignacionError" in text, f"b-02 {papel} {defecto} clase {text!r}"
    assert "K_MALA" in text, f"b-02 {papel} {defecto} clave {text!r}"
    assert expected_list in text, f"b-02 {papel} {defecto} lista {text!r}"
    assert expected_defect in text, f"b-02 {papel} {defecto} defecto {text!r}"


@pytest.mark.parametrize(
    ("caso", "cell", "started", "celda_de_im"),
    [
        (
            "gemma4_mimo",
            {
                "triador": "opencode nan/gemma4",
                "revisor": "opencode nan/mimo-v2.6-flash",
            },
            "2026-12-27T10:00:00+01:00",
            False,
        ),
        (
            "otro_par",
            {"triador": "claude opus", "revisor": "antigravity gemini"},
            "2026-12-27T10:00:00+01:00",
            False,
        ),
        (
            "fecha_ilegible",
            {
                "triador": "opencode nan/gemma4",
                "revisor": "opencode nan/mimo-v2.6-flash",
            },
            "ayer",
            False,
        ),
        ("celda_de_im", None, "2026-12-27T10:00:00+01:00", True),
    ],
    ids=["gemma4_mimo", "otro_par", "fecha_ilegible", "celda_de_im"],
)
def test_384b_b05_tr_de_hoy_con_celda_se_rechaza(
    tmp_path, caso, cell, started, celda_de_im
):
    """Reject post-cutoff TR altas that use a non-TR cell declaration.

    Before: an isolated registry receives a post-cutoff TR alta.
    During: submit each legacy or wrong-role cell through the CLI.
    After: rc 2 preserves registry bytes and creates no ledger.
    """
    if celda_de_im:
        for suffix, has_lenses in (("con-lentes", True), ("sin-lentes", False)):
            registry = tmp_path / suffix / "registry.json"
            ledger = registry.with_name("ledger.jsonl")
            registry.parent.mkdir()
            write_registry(registry)
            args = _wot_183c_alta_args(role="triaje", started=started, with_cell=False)
            args += [
                "--celda-de",
                "im",
                "--orden-message-id",
                "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
                "--motivo",
                "celda TR canonica",
            ]
            if has_lenses:
                args += ["--lentes-previstas", _wot_183c_lenses_json("triaje")]
            before = registry.read_bytes()
            result = run_cli(registry, *args, "--apply", ledger=ledger)
            assert result.returncode == 2, (
                f"b-05 {caso} {suffix} rc {result.returncode}"
            )
            assert "alta de triaje exige --celda-de tr" in result.stderr, (
                f"b-05 {caso} {suffix} texto {result.stderr!r}"
            )
            assert registry.read_bytes() == before, f"b-05 {caso} {suffix} registro"
            assert not ledger.exists(), f"b-05 {caso} {suffix} ledger"
        return
    registry = tmp_path / "registry.json"
    ledger = tmp_path / "ledger.jsonl"
    write_registry(registry)
    args = _wot_183c_alta_args(role="triaje", started=started, with_cell=False)
    args += [
        "--celda",
        json.dumps(cell),
        "--lentes-previstas",
        _wot_183c_lenses_json("triaje"),
    ]
    before = registry.read_bytes()
    result = run_cli(registry, *args, "--apply", ledger=ledger)
    assert result.returncode == 2, f"b-05 {caso} rc {result.returncode}"
    assert "alta de triaje exige --celda-de tr" in result.stderr, (
        f"b-05 {caso} texto {result.stderr!r}"
    )
    assert registry.read_bytes() == before, f"b-05 {caso} registro"
    assert not ledger.exists(), f"b-05 {caso} ledger"


def test_384b_b05_tr_de_hoy_con_celda_de_entra(tmp_path):
    """Accept today's TR alta when the canonical TR cell is derived.

    Before: the isolated registry is empty.
    During: apply a TR alta using ``--celda-de tr``.
    After: the row contains the materialized cell and TR triador resolution.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(role="triaje", started="2026-12-27T10:00:00+01:00"),
        "--apply",
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0, f"b-05 entra rc {result.returncode}: {result.stderr}"
    row = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert isinstance(row.get("celda"), dict), f"b-05 entra celda {row!r}"
    assert isinstance(row.get("celda_asignacion"), dict), f"b-05 entra recibo {row!r}"
    assert "tr.triador" in row["celda_asignacion"]["resolucion"]["puestos"], (
        f"b-05 entra resolucion {row!r}"
    )


def test_384b_b05_tr_anterior_al_corte_con_celda_entra(tmp_path):
    """Keep the pre-cutoff legacy TR cell path and its deprecation warning.

    Before: the alta started before the cutoff and carries a legacy cell.
    During: apply it through the production CLI.
    After: the row persists and stderr emits the deprecation warning.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    args = _wot_183c_alta_args(
        role="triaje", started="2026-11-01T10:00:00+01:00", with_cell=False
    )
    args += [
        "--celda",
        json.dumps(
            {
                "triador": "opencode nan/gemma4",
                "revisor": "opencode nan/mimo-v2.6-flash",
            }
        ),
        "--lentes-previstas",
        _wot_183c_lenses_json("triaje"),
    ]
    result = run_cli(registry, *args, "--apply", ledger=tmp_path / "ledger.jsonl")
    assert result.returncode == 0, (
        f"b-05 anterior rc {result.returncode}: {result.stderr}"
    )
    assert "DEPRECADO --celda" in result.stderr, (
        f"b-05 anterior aviso {result.stderr!r}"
    )
    row = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert row["celda"]["triador"] == "opencode nan/gemma4", (
        f"b-05 anterior celda {row!r}"
    )


def test_384b_b05_im_con_celda_sigue_igual(tmp_path):
    """Preserve the IM legacy cell path after the TR-only restriction.

    Before: an IM alta has its ordinary builder cell and planned lenses.
    During: apply it at the post-cutoff date.
    After: rc 0 persists the same builder cell and warning.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(
            role="implantacion",
            started="2026-12-27T10:00:00+01:00",
            with_cell=True,
        ),
        "--lentes-previstas",
        _wot_183c_lenses_json(),
        "--apply",
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0, f"b-05 IM rc {result.returncode}: {result.stderr}"
    assert "DEPRECADO --celda" in result.stderr, f"b-05 IM aviso {result.stderr!r}"
    row = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    assert row["celda"] == {"builder": "codex"}, f"b-05 IM celda {row!r}"


def _384b_message_registry_hit(text, document):
    """Return the first live model or backend key embedded in a message.

    Before: ``document`` contains the live backend-key registry.
    During: scan model names and backend keys in ``text``.
    After: return the first match or ``None``.
    """
    values = [
        entry.get("model")
        for entry in document["ensemble_registry"]["backend_keys"].values()
        if isinstance(entry, dict)
    ]
    values += list(document["ensemble_registry"]["backend_keys"])
    return next(
        (value for value in values if isinstance(value, str) and value in text), None
    )


@pytest.mark.parametrize(
    "message_name",
    ["lentes_previstas", "ejemplo_lentes"],
    ids=["lentes_previstas", "ejemplo_lentes"],
)
def test_384b_b06_los_mensajes_no_nombran_modelos(message_name):
    """Keep help examples generic while still detecting a pasted live model.

    Before: select one of the two production help messages.
    During: scan it and then scan a copy with one live model injected.
    After: the original has no live identifier and the probe is detected.
    """
    document, _assignments, _backend_keys = _384b_document()
    text = (
        _REGISTRY_OPS_MODULE._LENTES_PREVISTAS_ERROR
        if message_name == "lentes_previstas"
        else _REGISTRY_OPS_MODULE._LENS_EXAMPLE
    )
    hit = _384b_message_registry_hit(text, document)
    assert hit is None, f"b-06 {message_name} modelo vivo {hit!r}"
    model = next(
        entry["model"]
        for entry in document["ensemble_registry"]["backend_keys"].values()
        if isinstance(entry, dict) and isinstance(entry.get("model"), str)
    )
    assert _384b_message_registry_hit(text + " " + model, document) == model, (
        f"b-06 {message_name} sonda {model!r}"
    )


def test_384b_b05_tr_sin_lentes_ni_celda_resuelta_se_rechaza():
    """Retain the explicit no-lenses contract for an unresolved TR alta.

    Before: TR is post-cutoff and has no lenses or resolved cell.
    During: call the production validation helper and capture its exception.
    After: rc 2 text retains the option, delegation, and generic example.
    """
    text = _384b_exception_text(
        lambda: _REGISTRY_OPS_MODULE._validate_lentes_previstas(
            "triaje", "2026-12-27T10:00:00+01:00", None
        )
    )
    assert "RegistryError" in text, f"b-05 sin lentes clase {text!r}"
    assert "code=2" in text, f"b-05 sin lentes rc {text!r}"
    assert "--lentes-previstas" in text, f"b-05 sin lentes opcion {text!r}"
    assert "delegate_task" in text, f"b-05 sin lentes delegate {text!r}"
    assert _WOT_183C_EXAMPLE in text, f"b-05 sin lentes ejemplo {text!r}"


def test_384b_b05_tr_sin_lentes_calcula_la_pareja(tmp_path):
    """Calculate TR's lens pair from the resolved panel when no list is given.

    Before: the isolated registry has no session.
    During: apply a canonical TR alta without ``--lentes-previstas``.
    After: the stored pair equals the pair resolved from the stored panel.
    """
    registry = tmp_path / "registry.json"
    write_registry(registry)
    result = run_cli(
        registry,
        *_wot_183c_alta_args(role="triaje", started="2026-12-27T10:00:00+01:00"),
        "--apply",
        ledger=tmp_path / "ledger.jsonl",
    )
    assert result.returncode == 0, (
        f"b-05 pareja rc {result.returncode}: {result.stderr}"
    )
    row = json.loads(registry.read_text(encoding="utf-8"))["sessions"][0]
    resolver = _REGISTRY_OPS_MODULE._load_assignment_resolver()
    document, assignments = resolver.load_declaration(resolver.DEFAULT_AGENTS_JSON)
    puestos = row["celda_asignacion"]["resolucion"]["puestos"]
    autor_data = puestos["tr.escritor"]
    revisor_data = puestos["tr.revisor"]
    panel = resolver.resolve_panel_lentes_p34(
        assignments,
        document["ensemble_registry"]["backend_keys"],
        autor_data["familia"],
        revisor_data["familia"],
        celda="tr",
        autor_modelo=autor_data["model"],
        revisor_modelo=revisor_data["model"],
    )
    expected = [
        f"{panel[name]['info']['backend']}|{panel[name]['info']['model']}"
        for name in ("revision_1", "revision_2")
    ]
    assert row.get("lentes_previstas") == expected, (
        f"b-05 pareja {row.get('lentes_previstas')!r} != {expected!r}"
    )


def _git_init_586d_registry(path: Path) -> None:
    """Initialize an isolated registry-test repository.

    Before: ``path`` is an empty temporary directory.
    During: run Git initialization with an explicit cwd and no global changes.
    After: the toy repository has a resolvable ``.git`` directory.
    """
    path.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "init", "-q"], cwd=path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def _world_586d_registry(tmp_path: Path):
    """Build a real-flight registry transfer world on two toy repositories.

    Before: ``tmp_path`` is an empty pytest temporary root.
    During: initialize motor/destination, create the flight link, and write the
        normal transfer registry, roster, ledger, and communications fixtures.
    After: return all paths needed by ``main(argv)`` and lock assertions.
    """
    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    _git_init_586d_registry(motor)
    _git_init_586d_registry(dest)
    flight = dest / ".agent" / "runtime" / "flight" / "v1"
    flight.mkdir(parents=True)
    link = dest / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text(
        json.dumps({"motor_checkout": str(motor), "motor_root": str(motor)}),
        encoding="utf-8",
    )
    registry = flight / "session_registry.json"
    ledger = flight / "registry_changes.jsonl"
    comms = flight / "comms_ledger.jsonl"
    roster = flight / "flight_roster.json"
    write_registry(registry, _transfer_fixture_sessions())
    write_roster(roster)
    comms.write_text("", encoding="utf-8")
    return motor, dest, flight, registry, ledger, comms, roster


def _write_suite_586d_registry(motor: Path, worktree: Path | str, level: str) -> Path:
    """Write a live synthetic suite lock under the toy motor.

    Before: ``motor`` is an isolated Git repository.
    During: serialize the current process and requested suite level.
    After: return the motor lock path used by registry transfer admission.
    """
    path = motor / ".git" / "agent-runtime" / "pytest-canonical.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-12-01T10:00:00+00:00",
                "cwd": str(worktree),
                "worktree": str(worktree),
                "level": level,
            }
        ),
        encoding="utf-8",
    )
    return path


def _transfer_argv_586d(
    registry: Path, ledger: Path, comms: Path, roster: Path
) -> list[str]:
    """Build the direct ``registry_ops.main`` transfer command.

    Before: all four operational paths belong to one temporary flight.
    During: compose the two live IM/TR selectors and apply flags.
    After: return an argv list that does not depend on process cwd.
    """
    return [
        "traspaso",
        "--de",
        "CO-A",
        "--a",
        "CO-B",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-LIVE",
        "--sin-aviso",
        "TR-LIVE",
        "--registry",
        str(registry),
        "--ledger",
        str(ledger),
        "--comms-ledger",
        str(comms),
        "--roster",
        str(roster),
    ]


def _moved_586c_586d(registry: Path) -> list[str]:
    """Return the live rows moved to CO-B by a transfer.

    Before: ``registry`` contains the four-row transfer fixture.
    During: read the real registry projection after the operation.
    After: return only the two expected live IM/TR codes in file order.
    """
    rows = json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    return [
        row["code"]
        for row in rows
        if row["code"] in {"IM-LIVE", "TR-LIVE"} and row.get("reporta_a") == "CO-B"
    ]


@pytest.mark.parametrize("where", ["otro", "enlace"])
def test_586d_the_transfer_sees_the_motor_suite(where, tmp_path, capsys) -> None:
    """A live canonical motor suite blocks registry transfer.

    Before: the transfer registry lives in a real destination flight and the
        motor has a live ``all`` suite in another or linked worktree.
    During: call ``registry_ops.main(argv)`` directly in apply mode.
    After: rc 5 names the suite, the registry is byte-identical, and no ledger or
        motor handoff marker is written.
    """
    motor, _dest, _flight, registry, ledger, comms, roster = _world_586d_registry(
        tmp_path
    )
    worktree = tmp_path / "otro" if where == "otro" else motor
    suite = _write_suite_586d_registry(motor, worktree, "all")
    before = registry.read_bytes()
    rc = _REGISTRY_OPS_MODULE.main(
        [
            *_transfer_argv_586d(registry, ledger, comms, roster),
        ]
    )
    assert rc == 5
    assert "suite canonica viva" in capsys.readouterr().err
    assert registry.read_bytes() == before
    assert suite.exists()
    assert not ledger.exists()
    assert not (motor / ".git" / "agent-runtime" / "relevo.lock").exists()


def test_586d_a_unit_run_does_not_stop_the_transfer(tmp_path, monkeypatch) -> None:
    """A unit suite does not block the real registry transfer.

    Before: the motor has a live focal suite and the destination has two live
        transfer candidates.
    During: point a wrapper at the handoff marker while the real handler runs.
    After: rc 0 moves both rows, the handler saw the motor marker, and cleanup
        removed it.
    """
    motor, _dest, _flight, registry, ledger, comms, roster = _world_586d_registry(
        tmp_path
    )
    suite = _write_suite_586d_registry(motor, tmp_path / "otro", "unit")
    marker = motor / ".git" / "agent-runtime" / "relevo.lock"
    seen = []
    real_handle = _REGISTRY_OPS_MODULE._handle_traspaso

    def pointed_handle(args, forced_suite_override=None, written=None):
        seen.append(marker.exists())
        return real_handle(args, forced_suite_override, written=written)

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_handle_traspaso", pointed_handle)
    rc = _REGISTRY_OPS_MODULE.main(_transfer_argv_586d(registry, ledger, comms, roster))
    assert rc == 0
    assert seen == [True]
    assert _moved_586c_586d(registry) == ["IM-LIVE", "TR-LIVE"]
    assert suite.exists()
    assert not marker.exists()


def test_586d_a_broken_link_stops_the_transfer(tmp_path, capsys) -> None:
    """A broken motor link rejects transfer before creating a ledger.

    Before: a valid real-flight transfer world has its motor link replaced by
        malformed JSON.
    During: call the transfer through ``main(argv)``.
    After: rc 5 reports unresolved motor locks, the registry is unchanged, and
        no ledger is created.
    """
    motor, dest, _flight, registry, ledger, comms, roster = _world_586d_registry(
        tmp_path
    )
    (dest / ".agent" / "config" / "motor_destination_link.json").write_bytes(b"{roto")
    before = registry.read_bytes()
    rc = _REGISTRY_OPS_MODULE.main(_transfer_argv_586d(registry, ledger, comms, roster))
    assert rc == 5
    assert "cerrojos del motor sin resolver" in capsys.readouterr().err
    assert registry.read_bytes() == before
    assert not ledger.exists()
    assert not (motor / ".git" / "agent-runtime" / "relevo.lock").exists()


from tests.unit.test_check_asiento_relevo import (  # noqa: E402
    _CHECK_ASIENTO_RELEVO_MODULE as _CHECK_227E_MODULE,
    _add_session as _add_227e_session,
    _iso as _iso_227e,
    _patch_judge as _patch_227e_judge,
    monta_vuelo,
)


def _alta_227e_args(
    world, *, code, role="implantacion", status="ACTIVA", apply=False, ticket=True
):
    """Construye una alta minima para las pruebas de WOT-2026-227e."""
    args = [
        "alta",
        "--registry",
        str(world["flight"] / "session_registry.json"),
        "--ledger",
        str(world["flight"] / "registry_changes.jsonl"),
        "--roster",
        str(world["flight"] / "flight_roster.json"),
        "--code",
        code,
        "--role",
        role,
        "--slot",
        f"{role}-slot",
        "--thread-id",
        f"thread-{code}",
        "--started",
        _iso_227e(world["now"] - 3600),
        "--status",
        status,
        "--by",
        "test-227e",
        "--reason",
        "test-227e",
        "--lentes-previstas",
        json.dumps(["opencode|nan/a", "opencode|nan/b"]),
    ]
    if role == "implantacion":
        args.extend(
            [
                "--ticket",
                ticket if isinstance(ticket, str) else "WOT-2026-227e",
                "--celda",
                '{"builder":"codex"}',
            ]
        )
    elif role == "triaje":
        args.extend(
            [
                "--celda-de",
                "tr",
                "--orden-message-id",
                "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
                "--motivo",
                "alta 227e",
            ]
        )
    if apply:
        args.append("--apply")
    return args


def _neutralize_227e_validators(monkeypatch):
    """Aisla el gate de relevo del resto de contratos de alta ya probados."""
    checker = _REGISTRY_OPS_MODULE._load_cell_checker()
    monkeypatch.setattr(checker, "check_alta_cuenta", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE,
        "_validate_cell_requirements",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_validate_lentes_previstas", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_validate_recibo_preflight", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_hashed_cell", lambda *args, **kwargs: ({}, {})
    )


def _run_227e_alta(
    world,
    monkeypatch,
    *,
    code,
    role="implantacion",
    status="ACTIVA",
    apply=False,
    ticket=True,
):
    """Ejecuta una alta 227e con los validadores no relacionados doblados."""
    monkeypatch.setenv("T3_STATE_DB", str(world["db"]))
    monkeypatch.delenv("FLIGHT_OPS_DIR", raising=False)
    _neutralize_227e_validators(monkeypatch)
    return _REGISTRY_OPS_MODULE.main(
        _alta_227e_args(
            world, code=code, role=role, status=status, apply=apply, ticket=ticket
        )
    )


@pytest.mark.parametrize("mode", ["im-simula", "im-aplica", "tr-simula", "tr-aplica"])
def test_227e_a09_el_alta_nueva_se_rechaza(tmp_path, monkeypatch, mode, capsys):
    """Una alta IM/TR nueva se rechaza si CO-9 sigue atrasada."""
    world = monta_vuelo(tmp_path)
    is_tr = mode.startswith("tr")
    apply = mode.endswith("aplica")
    ledger = world["flight"] / "registry_changes.jsonl"
    ledger.write_text('{"old":true}\n', encoding="utf-8")
    before_registry = (world["flight"] / "session_registry.json").read_bytes()
    before_ledger = ledger.read_bytes()
    rc = _run_227e_alta(
        world,
        monkeypatch,
        code="TR-1" if is_tr else "IM-1",
        role="triaje" if is_tr else "implantacion",
        apply=apply,
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "CO-9" in captured.err
    assert captured.out == ""
    assert (world["flight"] / "session_registry.json").read_bytes() == before_registry
    assert ledger.read_bytes() == before_ledger


@pytest.mark.parametrize("role", ["orquestadora", "supervisora"])
def test_227e_a10_el_alta_de_una_co_pasa(tmp_path, monkeypatch, role):
    """Las altas de coordinacion no pasan por el gate IM/TR."""
    world = monta_vuelo(tmp_path)
    rc = _run_227e_alta(
        world, monkeypatch, code="CO-13", role=role, apply=True, ticket=False
    )
    assert rc == 0
    data = json.loads(
        (world["flight"] / "session_registry.json").read_text(encoding="utf-8")
    )
    assert any(item.get("code") == "CO-13" for item in data["sessions"])


@pytest.mark.parametrize(
    "case",
    [
        "k2_activa_sin_ticket",
        "k3_relevada",
        "k2_pausada",
        "k2_parada",
        "k2_fallida",
        "tr_k2",
        "k2_asentada",
        "k2_otro_ticket",
        "k2_sin_predecesora",
        "k1",
    ],
    ids=[
        "k2_activa_sin_ticket",
        "k3_relevada",
        "k2_pausada",
        "k2_parada",
        "k2_fallida",
        "tr_k2",
        "k2_asentada",
        "k2_otro_ticket",
        "k2_sin_predecesora",
        "k1",
    ],
)
def test_227e_a11_el_alta_que_releva_pasa(tmp_path, monkeypatch, case):  # noqa: C901
    """La generacion siguiente pasa solo con una predecesora relevable."""
    world = monta_vuelo(tmp_path)
    ledger_path = world["flight"] / "registry_changes.jsonl"
    ledger_path.write_text('{"old":true}\n', encoding="utf-8")
    if case == "k2_activa_sin_ticket":
        previous, code, role, status, ticket = (
            "IM-2-1",
            "IM-2-2",
            "implantacion",
            "ACTIVA",
            "WOT-2026-227e",
        )
    elif case == "k3_relevada":
        previous, code, role, status, ticket = (
            "IM-2-2",
            "IM-2-3",
            "implantacion",
            "RELEVADA",
            "WOT-2026-227e",
        )
    elif case in {"k2_pausada", "k2_parada", "k2_fallida"}:
        previous, code, role, status, ticket = (
            "IM-2-1",
            "IM-2-2",
            "implantacion",
            case[3:].upper(),
            "WOT-2026-227e",
        )
    elif case == "tr_k2":
        previous, code, role, status, ticket = (
            "TR-2-1",
            "TR-2-2",
            "triaje",
            "ACTIVA",
            True,
        )
    elif case == "k2_asentada":
        previous, code, role, status, ticket = (
            "IM-2-1",
            "IM-2-2",
            "implantacion",
            "ASENTADA",
            "WOT-2026-227e",
        )
    elif case == "k2_otro_ticket":
        previous, code, role, status, ticket = (
            "IM-2-1",
            "IM-2-2",
            "implantacion",
            "PARADA",
            "WOT-2026-227e",
        )
    elif case == "k2_sin_predecesora":
        previous, code, role, status, ticket = (
            None,
            "IM-9-2",
            "implantacion",
            "ACTIVA",
            "WOT-2026-227e",
        )
    else:
        previous, code, role, status, ticket = (
            None,
            "IM-1-1",
            "implantacion",
            "ACTIVA",
            "WOT-2026-227e",
        )
    if previous is not None:
        previous_row = {
            "code": previous,
            "role": role,
            "threadId": f"{previous}-thread",
            "status": status,
        }
        if role == "implantacion":
            previous_row["ticket"] = "WOT-2026-227e"
        _add_227e_session(world, previous_row)
    if case == "k2_otro_ticket":
        data = json.loads(
            (world["flight"] / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"][-1]["ticket"] = "WOT-2026-other"
        (world["flight"] / "session_registry.json").write_text(
            json.dumps(data) + "\n", encoding="utf-8"
        )
    if case == "k2_activa_sin_ticket":
        data = json.loads(
            (world["flight"] / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"][-1].pop("ticket", None)
        (world["flight"] / "session_registry.json").write_text(
            json.dumps(data) + "\n", encoding="utf-8"
        )
    before_registry = (world["flight"] / "session_registry.json").read_bytes()
    before_ledger = (world["flight"] / "registry_changes.jsonl").read_bytes()
    rc = _run_227e_alta(
        world, monkeypatch, code=code, role=role, ticket=ticket, apply=True
    )
    passes = case in {
        "k2_activa_sin_ticket",
        "k3_relevada",
        "k2_pausada",
        "k2_parada",
        "k2_fallida",
        "tr_k2",
    }
    assert rc == (0 if passes else 2)
    after_registry = (world["flight"] / "session_registry.json").read_bytes()
    after_ledger = (world["flight"] / "registry_changes.jsonl").read_bytes()
    if passes:
        assert after_registry != before_registry
        data = json.loads(after_registry.decode("utf-8"))
        assert any(item.get("code") == code for item in data["sessions"])
    else:
        assert after_registry == before_registry
        assert after_ledger == before_ledger


@pytest.mark.parametrize(
    "case",
    [
        "almacen-simula",
        "almacen-aplica",
        "sin_marca-simula",
        "sin_marca-aplica",
        "error-simula",
        "error-aplica",
    ],
)
def test_227e_a12_sin_medir_se_avisa_y_se_sigue(tmp_path, monkeypatch, case, capsys):
    """Una medicion ciega avisa una sola vez y deja pasar el alta."""
    world = monta_vuelo(tmp_path)
    apply = case.endswith("aplica")
    if case.startswith("almacen"):
        world["db"].write_bytes(b"not sqlite")
    elif case.startswith("sin_marca"):
        path = world["flight"] / "session_registry.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sessions"][0].pop("activo_ts")
        data["sessions"][0].pop("post_relevo_plazo")
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        monkeypatch.setattr(
            _REGISTRY_OPS_MODULE,
            "_load_asiento_relevo",
            lambda: (_ for _ in ()).throw(RuntimeError("doble")),
        )
    rc = _run_227e_alta(world, monkeypatch, code="IM-1", apply=apply)
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err.count("NO MEDIDAS") == 1
    if apply:
        data = json.loads(
            (world["flight"] / "session_registry.json").read_text(encoding="utf-8")
        )
        assert any(item.get("code") == "IM-1" for item in data["sessions"])


def test_227e_a12_limpio_no_avisa(tmp_path, monkeypatch, capsys):
    """Una CO-9 ya asentada no produce aviso de medicion."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    rc = _run_227e_alta(world, monkeypatch, code="IM-1")
    captured = capsys.readouterr()
    assert rc == 0
    assert "NO MEDIDAS" not in captured.err


def test_227e_a19_se_repite_dentro_del_cerrojo(tmp_path, monkeypatch, capsys):
    """La medicion se repite bajo lock si aparece una fila nueva."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    connection = sqlite3.connect(world["db"])
    from tests.unit.test_check_asiento_relevo import _thread_row as _thread_row_227e

    _thread_row_227e(connection, "htr")
    connection.commit()
    connection.close()
    ledger = world["flight"] / "registry_changes.jsonl"
    ledger.write_text('{"old":true}\n', encoding="utf-8")
    before_ledger = ledger.read_bytes()
    checker = _REGISTRY_OPS_MODULE._load_cell_checker()
    monkeypatch.setattr(checker, "check_alta_cuenta", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE,
        "_validate_cell_requirements",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_validate_lentes_previstas", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_validate_recibo_preflight", lambda *args, **kwargs: None
    )
    _CHECK_227E_MODULE._HERMANOS.clear()
    _patch_227e_judge(monkeypatch)
    monkeypatch.setattr(
        _REGISTRY_OPS_MODULE, "_load_asiento_relevo", lambda: _CHECK_227E_MODULE
    )
    real_gate = _REGISTRY_OPS_MODULE._check_roster_gate
    injected = {"done": False}

    def gate(path):
        real_gate(path)
        if not injected["done"]:
            injected["done"] = True
            data = json.loads(
                path.with_name("session_registry.json").read_text(encoding="utf-8")
            )
            data["sessions"].append(
                {
                    "code": "TR-2",
                    "role": "triaje",
                    "threadId": "htr",
                    "status": "PARADA",
                    "started": _iso_227e(world["now"] - 7200),
                }
            )
            path.with_name("session_registry.json").write_text(
                json.dumps(data) + "\n", encoding="utf-8"
            )
            injected["bytes"] = path.with_name("session_registry.json").read_bytes()

    monkeypatch.setattr(_REGISTRY_OPS_MODULE, "_check_roster_gate", gate)
    rc = _run_227e_alta(world, monkeypatch, code="IM-1", apply=True)
    captured = capsys.readouterr()
    assert rc == 2
    assert "TR-2" in captured.err
    assert (world["flight"] / "session_registry.json").read_bytes() == injected["bytes"]
    assert ledger.read_bytes() == before_ledger
