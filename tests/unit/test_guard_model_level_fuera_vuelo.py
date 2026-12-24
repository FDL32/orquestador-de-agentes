from __future__ import annotations

import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
AUTHORIZATION = ROOT / "scripts" / "flight" / "autorizacion_fuera_vuelo.py"
VERIFY = ROOT / "scripts" / "flight" / "verify_user_authorization.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
DELEGATE = "mcp__t3-code__delegate_task"
LAUNCH = "mcp__t3-code__t3_thread_launch"
CONFIGURE = "mcp__t3-code__t3_thread_configure"
UUID36 = "12345678-1234-4234-8234-123456789012"
THREAD_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"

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


def _shim_command(tool_name: str) -> str:
    """Find the real settings shim for one hook matcher."""
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == tool_name:
            return group["hooks"][0]["command"]
    raise AssertionError(f"missing matcher: {tool_name}")


def _tree(tmp_path: Path, entries: list[dict], assignments: dict | None = None) -> Path:
    """Create a minimal hermetic destination with a copied hook and settings."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": {
                f"BA_{index}": entry for index, entry in enumerate(entries)
            },
        },
        "asignaciones": assignments or {},
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tmp_path


def _payload(tool_name: str, model: str | None, instance: str = "codex_x") -> dict:
    """Build a real tool payload or a no-model query payload."""
    if tool_name == DELEGATE:
        tool_input = {} if model is None else {"target": {"model": model}}
        if model is not None:
            tool_input["target"]["providerInstanceId"] = instance
    elif model is None:
        tool_input = {}
    else:
        tool_input = {"modelSelection": {"instanceId": instance, "model": model}}
    return {"tool_name": tool_name, "tool_input": tool_input}


def _run(
    payload: dict,
    cwd: Path,
    *,
    motor_root: Path | None = None,
    flight: Path | None = None,
    state_db: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the copied settings shim with the explicitly sanitized environment."""
    env = dict(os.environ)
    for name in ("FLIGHT_DIR", "AGENT_MOTOR_ROOT", "AGENT_PROJECT_ROOT", "PYTHONPATH"):
        env.pop(name, None)
    env["T3_STATE_DB"] = str(state_db or (cwd / "statev2.sqlite"))
    if motor_root is not None:
        env["AGENT_MOTOR_ROOT"] = str(motor_root)
    if flight is not None:
        env["FLIGHT_DIR"] = str(flight)
    command = _shim_command(payload["tool_name"])
    return subprocess.run(  # noqa: S602
        command,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        shell=True,
    )


def _flight(tree: Path) -> Path:
    """Create a synthetic flight without an alta registration."""
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    return flight


def _build_store(path: Path, message_id: str, created_at: str, literal: str) -> None:
    """Create the minimal T3 projection store accepted by the emitter."""
    connection = sqlite3.connect(path)
    connection.executescript(MESSAGES_DDL + THREADS_DDL + INDEXES_DDL)
    connection.execute(
        """
        INSERT INTO orchestration_v2_projection_threads
        (thread_id, project_id, title, default_provider, runtime_mode,
         interaction_mode, active_provider_thread_id, created_at, updated_at,
         archived_at, deleted_at, payload_json, provider_instance_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            THREAD_ID,
            "project-test",
            "Synthetic thread",
            "synthetic",
            "auto",
            "default",
            None,
            created_at,
            created_at,
            None,
            None,
            "{}",
            None,
        ),
    )
    payload = {
        "createdBy": "user",
        "creationSource": "web",
        "text": literal,
    }
    connection.execute(
        """
        INSERT INTO orchestration_v2_projection_messages
        (message_id, thread_id, run_id, node_id, role, streaming, created_at,
         updated_at, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            message_id,
            THREAD_ID,
            "run:test",
            "node:test",
            "user",
            0,
            created_at,
            created_at,
            json.dumps(payload),
        ),
    )
    connection.commit()
    connection.close()


def _emit_record(
    destination: Path,
    backend: str,
    model: str,
    *,
    age_hours: float = 1 / 12,
) -> tuple[Path, Path]:
    """Emit one real authorization record and return its record and store paths."""
    from scripts.flight import autorizacion_fuera_vuelo as aff

    message_id = str(uuid.uuid4())
    created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=age_hours
    )
    created_at = created.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    literal = f"AUTORIZO {backend}/{model} por 2h"
    store = destination / f"store-{message_id}.sqlite"
    _build_store(store, message_id, created_at, literal)
    record = aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=message_id,
        backend=backend,
        modelo=model,
        horas=2,
        store_path=store,
    )
    shutil.copy2(store, destination / "statev2.sqlite")
    return record, store


def _assert_rejected(result: subprocess.CompletedProcess[str], reason: str) -> None:
    """Assert a clean hook rejection with the requested reason."""
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert reason in output, output
    assert "Traceback" not in result.stderr


def _strict_entries() -> list[dict]:
    """Return the synthetic active and inactive registry entries."""
    return [
        {
            "backend": "nan",
            "model": "nan/high-model",
            "status": "active",
            "niveles": ["alto"],
            "acceso": "cuenta_propia",
        },
        {
            "backend": "nan",
            "model": "nan/medio-model",
            "status": "active",
            "niveles": ["medio"],
            "acceso": "cuenta_propia",
        },
        {
            "backend": "opencode-go",
            "model": "opencode-go/high-model",
            "status": "active",
            "niveles": ["alto"],
            "acceso": "cuenta_propia",
        },
        {
            "backend": "opencode",
            "model": "opencode-go/paid-high",
            "status": "active",
            "niveles": ["alto"],
            "acceso": "externo_pago",
        },
        {
            "backend": "opencode-go",
            "model": "paid-model",
            "status": "active",
            "niveles": ["medio"],
            "acceso": "externo_pago",
        },
        {
            "backend": "codex",
            "model": "gpt-synthetic",
            "status": "active",
            "niveles": ["alto"],
            "acceso": "cuenta_propia",
        },
        {
            "backend": "nan",
            "model": "inactive/model",
            "status": "inactive",
            "niveles": ["alto"],
            "acceso": "cuenta_propia",
        },
    ]


def test_d01_model_roster_is_fail_closed_without_flight(tmp_path: Path) -> None:
    """Before: use unknown and inactive models; During: run the real shim; After: only active models pass."""
    tree = tmp_path / "main"
    tree.mkdir()
    _tree(tree, _strict_entries())
    for model in ("desconocido/x-inexistente", "nan/desconocido", "inactive/model"):
        result = _run(_payload(DELEGATE, model, "nan_x"), tree)
        _assert_rejected(result, "modelo-no-registrado")
    accepted = _run(_payload(DELEGATE, "nan/medio-model", "nan_x"), tree)
    assert accepted.returncode == 0, accepted.stderr


def test_d02_missing_destination_is_rejected_except_configure_query(
    tmp_path: Path,
) -> None:
    """Before: send malformed dispatch metadata; During: exercise all three shims; After: only configure queries remain allowed."""
    tree = tmp_path / "main"
    tree.mkdir()
    _tree(tree, _strict_entries())
    cases = [
        (DELEGATE, {}),
        (DELEGATE, {"target": []}),
        (DELEGATE, {"target": {"model": 7}}),
        (LAUNCH, {}),
        (LAUNCH, {"target": {"model": "nan/high-model"}}),
        (LAUNCH, {"modelSelection": []}),
        (LAUNCH, {"modelSelection": {"model": 7}}),
        (CONFIGURE, {"modelSelection": "bad"}),
        (CONFIGURE, {"modelSelection": {"model": ""}}),
    ]
    for tool_name, tool_input in cases:
        result = _run({"tool_name": tool_name, "tool_input": tool_input}, tree)
        _assert_rejected(result, "modelo explicito ausente")
    for tool_input in ({}, {"threadId": "t"}, {"modelSelection": None}):
        result = _run({"tool_name": CONFIGURE, "tool_input": tool_input}, tree)
        assert result.returncode == 0, result.stderr
        assert "NO VERIFICADO" in result.stdout
    flight = _flight(tree)
    for tool_input in ({}, {"threadId": "t"}):
        result = _run(
            {"tool_name": CONFIGURE, "tool_input": tool_input},
            tree,
            flight=flight,
        )
        assert result.returncode == 0, result.stderr
        assert "NO VERIFICADO" in result.stdout


def test_d03_out_of_flight_authorization_and_resolution(tmp_path: Path) -> None:
    """Before: prepare valid, expired, mismatched, and linked authorizations; During: query every dispatch path; After: scope and usage stay exact."""
    tree = tmp_path / "main"
    tree.mkdir()
    _tree(tree, _strict_entries())
    _emit_record(tree, "nan", "nan/high-model")
    accepted = _run(
        _payload(DELEGATE, "nan/high-model", "nan_x"), tree, motor_root=ROOT
    )
    assert accepted.returncode == 0, accepted.stderr
    ledger = tree / ".agent" / "runtime" / "authorizations" / "uso.jsonl"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    missing = tmp_path / "missing"
    missing.mkdir()
    _tree(missing, _strict_entries())
    missing_result = _run(
        _payload(DELEGATE, "nan/high-model", "nan_x"), missing, motor_root=ROOT
    )
    _assert_rejected(missing_result, "fuera de vuelo: authorization-missing")
    expired = tmp_path / "expired"
    expired.mkdir()
    _tree(expired, _strict_entries())
    _emit_record(expired, "nan", "nan/high-model", age_hours=3)
    expired_result = _run(
        _payload(DELEGATE, "nan/high-model", "nan_x"), expired, motor_root=ROOT
    )
    _assert_rejected(expired_result, "fuera de vuelo: authorization-expired")
    mismatch = tmp_path / "mismatch"
    mismatch.mkdir()
    _tree(mismatch, _strict_entries())
    source = mismatch / "source"
    source.mkdir()
    source_record, _ = _emit_record(source, "nan", "nan/high-model")
    target_dir = mismatch / ".agent" / "runtime" / "authorizations"
    target_dir.mkdir(parents=True)
    shutil.copy2(source_record, target_dir / source_record.name)
    shutil.copy2(source / "statev2.sqlite", mismatch / "statev2.sqlite")
    mismatch_result = _run(
        _payload(DELEGATE, "nan/high-model", "nan_x"), mismatch, motor_root=ROOT
    )
    _assert_rejected(
        mismatch_result, "fuera de vuelo: authorization-destination-mismatch"
    )
    for with_record in (False, True):
        medium = tmp_path / ("medium-record" if with_record else "medium-missing")
        medium.mkdir()
        _tree(medium, _strict_entries())
        if with_record:
            _emit_record(medium, "nan", "nan/medio-model")
        result = _run(
            _payload(DELEGATE, "nan/medio-model", "nan_x"), medium, motor_root=ROOT
        )
        assert result.returncode == 0, result.stderr
        assert not (
            medium / ".agent" / "runtime" / "authorizations" / "uso.jsonl"
        ).exists()
    multi_entries = [
        {
            "backend": "kilo",
            "model": "nan/high-model",
            "status": "active",
            "niveles": ["alto"],
        },
        {
            "backend": "opencode",
            "model": "nan/high-model",
            "status": "active",
            "niveles": ["alto"],
        },
    ]
    multi = tmp_path / "multi"
    multi.mkdir()
    _tree(multi, multi_entries)
    _emit_record(multi, "opencode", "nan/high-model")
    accepted = _run(
        _payload(DELEGATE, "nan/high-model", "t3custom"), multi, motor_root=ROOT
    )
    assert accepted.returncode == 0, accepted.stderr
    assert (
        len(
            (multi / ".agent" / "runtime" / "authorizations" / "uso.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        == 1
    )
    _assert_rejected(
        _run(_payload(DELEGATE, "nan/high-model", "kilo"), multi, motor_root=ROOT),
        "nivel-no-autorizado",
    )
    for tool_name in (LAUNCH, CONFIGURE):
        dispatch = tmp_path / f"dispatch-{tool_name.rsplit('_', 1)[-1]}"
        dispatch.mkdir()
        _tree(dispatch, _strict_entries())
        _emit_record(dispatch, "nan", "nan/high-model")
        result = _run(
            _payload(tool_name, "nan/high-model", "nan_x"), dispatch, motor_root=ROOT
        )
        assert result.returncode == 0, result.stderr
    link_tree = tmp_path / "link"
    link_tree.mkdir()
    _tree(link_tree, _strict_entries())
    linked_motor = link_tree / "motor"
    (linked_motor / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        AUTHORIZATION, linked_motor / "scripts" / "flight" / AUTHORIZATION.name
    )
    shutil.copy2(VERIFY, linked_motor / "scripts" / "flight" / VERIFY.name)
    (link_tree / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps({"motor_root": str(linked_motor)}), encoding="utf-8"
    )
    _emit_record(link_tree, "nan", "nan/high-model")
    result = _run(_payload(DELEGATE, "nan/high-model", "nan_x"), link_tree)
    assert result.returncode == 0, result.stderr
    local_tree = tmp_path / "local"
    local_tree.mkdir()
    _tree(local_tree, _strict_entries())
    (local_tree / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(AUTHORIZATION, local_tree / "scripts" / "flight" / AUTHORIZATION.name)
    shutil.copy2(VERIFY, local_tree / "scripts" / "flight" / VERIFY.name)
    _emit_record(local_tree, "nan", "nan/high-model")
    result = _run(_payload(DELEGATE, "nan/high-model", "nan_x"), local_tree)
    assert result.returncode == 0, result.stderr


def test_d04_paid_access_stays_separate_from_user_authorization(tmp_path: Path) -> None:
    """Before: use paid entries with and without a table order; During: run real dispatches; After: only the UUID36 order bypasses paid rejection."""
    entries = _strict_entries()
    for model in ("opencode-go/paid-high", "paid-model"):
        tree = tmp_path / f"paid-{uuid.uuid4()}"
        tree.mkdir()
        _tree(tree, entries)
        instance = "opencode" if model == "opencode-go/paid-high" else "opencode-go"
        _emit_record(tree, instance, model)
        _assert_rejected(
            _run(_payload(DELEGATE, model, instance), tree, motor_root=ROOT),
            "acceso-externo-pago",
        )
    ordered = tmp_path / f"ordered-{uuid.uuid4()}"
    ordered.mkdir()
    assignment = {
        "paid": {
            "candidatos": [{"backend_key": "BA_3", "orden": {"messageId": UUID36}}]
        }
    }
    _tree(ordered, entries, assignment)
    result = _run(
        _payload(DELEGATE, "opencode-go/paid-high", "opencode"),
        ordered,
        motor_root=ROOT,
    )
    assert result.returncode == 0, result.stderr


def test_d05_flight_behavior_remains_legacy(tmp_path: Path) -> None:
    """Before: provide a synthetic flight and a valid record; During: exercise cell, non-cell, and unknown paths; After: flight never consults out-of-flight authorization."""
    tree = tmp_path / "main"
    tree.mkdir()
    _tree(tree, _strict_entries())
    flight = _flight(tree)
    _emit_record(tree, "nan", "nan/high-model")
    _assert_rejected(
        _run(
            _payload(LAUNCH, "nan/high-model", "nan_x"),
            tree,
            flight=flight,
            motor_root=ROOT,
        ),
        "cabecera CELDA ausente",
    )
    strict_result = _run(
        _payload(DELEGATE, "nan/high-model", "nan_x"),
        tree,
        flight=flight,
        motor_root=ROOT,
    )
    _assert_rejected(strict_result, "nivel no autorizado")
    assert "fuera de vuelo" not in strict_result.stdout + strict_result.stderr
    assert not (tree / ".agent" / "runtime" / "authorizations" / "uso.jsonl").exists()
    cell_entries = [
        {
            "backend": "opencode",
            "model": "opencode/cell-model",
            "status": "active",
            "niveles": ["base"],
            "acceso": "cuenta_propia",
            "familia": "opencode",
        }
    ]
    cell = tmp_path / "cell"
    cell.mkdir()
    assignment = {"im.revisor": {"candidatos": [{"backend_key": "BA_0"}]}}
    _tree(cell, cell_entries, assignment)
    cell_flight = _flight(cell)
    payload = _payload(LAUNCH, "opencode/cell-model", "opencode_x")
    payload["tool_input"]["title"] = "CELDA puesto=im.revisor familia_autor=claude"
    result = _run(payload, cell, flight=cell_flight, motor_root=ROOT)
    assert result.returncode == 0, result.stderr
    paid = tmp_path / "paid-flight"
    paid.mkdir()
    _tree(
        paid,
        [
            {
                "backend": "opencode-go",
                "model": "paid-model",
                "status": "active",
                "niveles": ["medio"],
                "acceso": "externo_pago",
            }
        ],
    )
    paid_flight = _flight(paid)
    _emit_record(paid, "opencode-go", "paid-model")
    _assert_rejected(
        _run(
            _payload(DELEGATE, "paid-model", "opencode-go"),
            paid,
            flight=paid_flight,
            motor_root=ROOT,
        ),
        "acceso-externo-pago",
    )
    _assert_rejected(
        _run(
            _payload(LAUNCH, None, "opencode_x"),
            tree,
            flight=flight,
            motor_root=ROOT,
        ),
        "modelo explicito ausente",
    )
    query = _run(_payload(DELEGATE, None), tree, flight=flight, motor_root=ROOT)
    assert query.returncode == 0 and "NO VERIFICADO" in query.stdout
    unknown = _payload(DELEGATE, "unknown/non-strict", "codex_x")
    result = _run(unknown, tree, flight=flight, motor_root=ROOT)
    assert result.returncode == 0, result.stderr


def test_d06_unavailable_authorization_module_and_store_fail_closed(
    tmp_path: Path,
) -> None:
    """Before: remove or corrupt authorization dependencies; During: invoke strict high dispatches; After: every failure is clean and explicit."""
    entries = [_strict_entries()[0]]
    missing = tmp_path / "main"
    missing.mkdir()
    _tree(missing, entries)
    _assert_rejected(
        _run(_payload(DELEGATE, "nan/high-model", "nan_x"), missing),
        "autorizacion-fuera-vuelo-no-cargable",
    )
    broken = tmp_path / "broken"
    broken.mkdir()
    _tree(broken, entries)
    (broken / "scripts" / "flight").mkdir(parents=True)
    (broken / "scripts" / "flight" / AUTHORIZATION.name).write_text(
        "def broken(:\n", encoding="utf-8"
    )
    _assert_rejected(
        _run(_payload(DELEGATE, "nan/high-model", "nan_x"), broken),
        "autorizacion-fuera-vuelo-no-cargable",
    )
    for corrupt in (False, True):
        case = tmp_path / ("store-corrupt" if corrupt else "store-absent")
        case.mkdir()
        _tree(case, entries)
        _, store = _emit_record(case, "nan", "nan/high-model")
        state_db = case / ("corrupt.sqlite" if corrupt else "absent.sqlite")
        if corrupt:
            state_db.write_bytes(b"not a sqlite database")
        else:
            store.unlink()
        _assert_rejected(
            _run(
                _payload(DELEGATE, "nan/high-model", "nan_x"),
                case,
                motor_root=ROOT,
                state_db=state_db,
            ),
            "fuera de vuelo: authorization-store-unavailable",
        )
