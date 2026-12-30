"""Rotacion GENERAL de coordinadora SALIENTE -> ENTRANTE (staging, no versionado; el escritor no cubre active_roles.orquestador, H91).

Generaliza rotate_coordinator.py (CO-9 -> CO-10). El saliente y el supervisor vigente se LEEN del roster (no se asumen):
  fase A: 1) write_role_estado(orquestador, PENDIENTE_ACK) sobre el saliente (linea canonica; arranca el plazo de 15 min del check (b));
          2) identidad del roster al entrante (PENDIENTE_ACK, predecessor = saliente) y del registro, seguidos, con copia previa y CAS por version;
          3) write_supervisor(saliente) por el escritor (el supervisor vigente pasa a cadena_contexto, cabeza).
  fase B: (tras el ACK medido del entrante, dentro de 900 s de la fase A) write_role_estado(orquestador, ACTIVO) y estado del registro.
Modos: --rehearsal opera SOLO sobre copias en un directorio temporal (ejecuta el guard y un control negativo); --apply-phase A|B opera sobre los reales.
No toca el bloque `autoridad` del registro (la autoridad es de la coordinadora por posicion de rol, no por persona; el usuario retiene push y backends).
"""

import argparse
import contextlib
import copy
import datetime
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
_render_latido = importlib.import_module("scripts.flight.render_latido")
render_handoff_template = _render_latido.render_handoff_template
_resolve_handoff_dynamic_markers = _render_latido._resolve_handoff_dynamic_markers
_post_relevo_check = importlib.import_module("scripts.flight.post_relevo_check")
_is_supervisora_puesto = _post_relevo_check._is_supervisora_puesto
_supervisora_identity = _post_relevo_check._supervisora_identity
_has_supervisora_marker = _post_relevo_check._has_supervisora_marker
_check_cell_conformance = importlib.import_module(
    "scripts.flight.check_cell_conformance"
)
is_activa = _check_cell_conformance.is_activa


_role_key_load_error: Exception | None = None
try:
    _role_key_path = (
        Path(__file__).resolve().with_name("roster_role_key.py")
    ).resolve()
    _role_key_name = "_flt_roster_role_key_" + str(_role_key_path).replace(
        "\\", "_"
    ).replace(":", "_")
    _role_key_spec = importlib.util.spec_from_file_location(
        _role_key_name, _role_key_path
    )
    if _role_key_spec is None or _role_key_spec.loader is None:
        raise ImportError("no se pudo cargar roster_role_key.py")
    _role_key_module = importlib.util.module_from_spec(_role_key_spec)
    _role_key_spec.loader.exec_module(_role_key_module)
    RosterRoleKeyError = _role_key_module.RosterRoleKeyError
    orchestrator_entry = _role_key_module.orchestrator_entry
    resolve_orchestrator_role = _role_key_module.resolve_orchestrator_role
    set_orchestrator_entry = _role_key_module.set_orchestrator_entry
except Exception as _role_key_exc:
    _role_key_load_error = _role_key_exc

    class RosterRoleKeyError(ValueError):
        """Fallback resolver error for an isolated FLT copy."""

    def orchestrator_entry(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def resolve_orchestrator_role(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def set_orchestrator_entry(_roles, _entry, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error


class RotationRejectedError(ValueError):
    """Raised when phase_a cannot compute a valid previous-supervisor identity."""


ACTOR_ROLE_SUPERVISOR = "supervisor"
REHEARSAL_IN_THREAD = "mcp:00000000-0000-0000-0000-00000000c011"
_UUID36_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ORDER_APPROVAL_RE = re.compile(
    r"^order:(?P<source>[A-Za-z0-9][A-Za-z0-9_.-]{2,127})#"
    r"(?P<anchor>[A-Za-z0-9][A-Za-z0-9_.-]{0,63})$"
)


def _require_actor_thread(args, phase: str) -> str:
    """Require a non-empty actor thread before a phase can acquire a marker.

    Before: ``args`` may be a CLI namespace or a programmatic lightweight object.
    During: read actor_thread with ``getattr`` and reject missing/blank values.
    After: return the explicit thread identity or raise RotationRejectedError
        without touching any rotation artifact.
    """
    value = getattr(args, "actor_thread", None)
    if not isinstance(value, str) or not value.strip():
        raise RotationRejectedError(
            f"identidad actor incompleta: actor_thread ausente en fase {phase}"
        )
    return value


def _validate_journal_actor(journal: dict, args, actor: str) -> None:
    """Cross the executing actor against the identity recorded by phase A.

    Before: ``journal`` is the durable A/B record and args/actor identify the
        caller attempting B or rollback.
    During: compare both actor_thread and actor_code without consulting POST-A
        roster identity as a substitute.
    After: return only for an exact match; otherwise reject before writes.
    """
    recorded_thread = journal.get("actor_thread")
    recorded_code = journal.get("actor_code")
    requested_thread = _require_actor_thread(args, "B/RB")
    if (
        not isinstance(recorded_thread, str)
        or not recorded_thread
        or recorded_thread != requested_thread
        or not isinstance(recorded_code, str)
        or not recorded_code
        or recorded_code != actor
    ):
        raise RotationRejectedError("actor de fase A no coincide con el ejecutor")


def _append_actor_identity_record(
    path: Path, *, actor: str, actor_thread: str, relevo_id: str
) -> None:
    """Append the structured A actor identity to roster_changes.jsonl.

    Before: the phase-A actor identity and its relevo identifier are available.
    During: append the identity record, including the optional package-step id.
    After: the record contains ``paso_id`` as a non-blank string or ``null``.
    """
    payload = {
        "ts": now(),
        "by": actor,
        "change": "actor_identity",
        "detail": f"relevo_id={relevo_id}; ejecutor de fase A",
        "reason": "identidad explicita de actor de relevo",
        "relevo_id": relevo_id,
        "actor_thread": actor_thread,
        "actor_code": actor,
        "paso_id": os.environ.get("RELEVO_PASO_ID", "").strip() or None,
    }
    try:
        with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        raise RotationRejectedError(
            "no se pudo registrar la identidad de fase A"
        ) from exc


def _load_user_msgs_module():
    """Load the FLT read-only message validator without a package-cycle import."""
    try:
        return importlib.import_module("scripts.flight.user_msgs")
    except (ImportError, ModuleNotFoundError):
        path = Path(__file__).resolve().with_name("user_msgs.py")
        spec = importlib.util.spec_from_file_location("flight_user_msgs", path)
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar user_msgs.py") from None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


def _validate_user_msg_value(value: str, flag: str) -> str:
    """Validate ``user-msg:<UUID36>`` and return the raw UUID36 messageId."""
    prefix = "user-msg:"
    if not isinstance(value, str) or not value.startswith(prefix):
        raise RotationRejectedError(f"{flag} debe tener forma user-msg:<messageId>")
    message_id = value[len(prefix) :]
    if _UUID36_RE.fullmatch(message_id) is None:
        raise RotationRejectedError(f"{flag} tiene messageId con formato invalido")
    decision = _load_user_msgs_module().validate_user_message_id(message_id)
    if not decision.valid:
        raise RotationRejectedError(f"{flag} rechazado: {decision.code}")
    return message_id


def _validate_approved_by(value: str, flight_dir: Path) -> str:
    """Validate the two auditable approved-by forms against flight evidence."""
    if not isinstance(value, str) or not value:
        raise RotationRejectedError("--approved-by es obligatorio")
    if value.startswith("user-msg:"):
        _validate_user_msg_value(value, "--approved-by")
        return value
    match = _ORDER_APPROVAL_RE.fullmatch(value)
    if match is None:
        raise RotationRejectedError(
            "--approved-by solo acepta user-msg:<messageId> u order:<source-id>#<anchor>"
        )
    source = match.group("source")
    order_file = flight_dir / "diseno" / f"{source}.md"
    if not order_file.is_file():
        raise RotationRejectedError("--approved-by order source inexistente")
    return value


def _require_supervisor_actor(flight_dir: Path, actor: str) -> None:
    """Require the executing actor to match the flight roster supervisor.

    Before: ``flight_dir`` identifies a flight directory and ``actor`` names
        the session attempting a rehearsal or phase A rotation.
    During: read the roster and compare the supervisor session code exactly.
    After: return only when the roster supervisor matches ``actor``; otherwise
        raise RotationRejectedError before any rotation artifact is written.
    """
    try:
        roster = W._read_roster(flight_dir / "flight_roster.json")
    except W.RosterMalformed as exc:
        raise RotationRejectedError(
            f"--actor no verificable, supervisora ilegible en el roster: {exc}"
        ) from exc
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, dict):
        raise RotationRejectedError(
            "--actor no verificable, supervisora ilegible en el roster: "
            "active_roles ausente o no es un mapping"
        )
    supervisor = active_roles.get(ACTOR_ROLE_SUPERVISOR)
    if not isinstance(supervisor, dict):
        raise RotationRejectedError(
            "--actor no verificable, supervisora ilegible en el roster: "
            "active_roles.supervisor ausente o no es un mapping"
        )
    code = supervisor.get("session_code")
    if not isinstance(code, str) or not code:
        raise RotationRejectedError(
            "--actor no verificable, supervisora ilegible en el roster: "
            "active_roles.supervisor.session_code ausente o vacio"
        )
    if code != actor:
        raise RotationRejectedError(
            f"--actor '{actor}' no coincide con la supervisora del roster "
            f"'{code}' (active_roles.supervisor.session_code)"
        )


_JOURNAL_STATES = frozenset({"A_DONE", "B_INTENT", "B_DONE", "RB_INTENT", "RB_DONE"})


def _journal_path(fl):
    """Return the runtime journal at the root of the flight directory.

    Before: ``fl`` identifies an isolated flight directory.
    During: resolve the journal path without reading or writing any other
        flight artifact.
    After: return the append-free journal location beside the roster files.
    """
    return Path(fl) / "relevo_journal.json"


def _write_journal(path, data):
    """Persist a validated journal object with same-directory replacement.

    Before: ``data`` is a mapping with one of the five canonical states.
    During: serialize UTF-8 JSON to a sibling temporary file and replace the
        target atomically.
    After: the target contains the exact serialized object or the old target
        remains untouched when serialization or replacement fails.
    """
    target = Path(path)
    if not isinstance(data, dict) or data.get("state") not in _JOURNAL_STATES:
        raise RotationRejectedError("estado de journal invalido")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_bytes(_journal_bytes(data))
        os.replace(tmp, target)
    except (OSError, TypeError, ValueError):
        tmp.unlink(missing_ok=True)
        raise


def _registry_bytes(data):
    """Return the canonical bytes emitted by ``save_registry``.

    Before: ``data`` is the validated registry mapping to persist.
    During: serialize it with the same indentation and UTF-8 policy as the
        production registry writer.
    After: return the exact bytes that ``save_registry`` would replace.
    """
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def _journal_bytes(data):
    """Return the canonical bytes emitted by ``_write_journal``.

    Before: ``data`` is a journal mapping accepted by the journal writer.
    During: serialize it with the journal's canonical formatting.
    After: return the exact UTF-8 bytes written to the journal temporary file.
    """
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def _read_journal(fl):
    """Read the durable journal and reject absent or malformed state."""
    path = _journal_path(fl)
    if not path.exists():
        raise RotationRejectedError("journal de relevo ausente")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise RotationRejectedError("journal de relevo ilegible") from exc
    if not isinstance(data, dict) or data.get("state") not in _JOURNAL_STATES:
        raise RotationRejectedError("estado de journal invalido")
    return data


def _parse_ts(value):
    """Parse an ISO timestamp into an aware datetime or reject it."""
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise RotationRejectedError("timestamp de relevo invalido") from exc
    if parsed.tzinfo is None:
        raise RotationRejectedError("timestamp de relevo sin zona horaria")
    return parsed


def _snapshot_for_rollback(roster, registry):
    """Capture only the reversible roster and registry surfaces."""
    roles = roster.get("active_roles", {})
    return {
        "roster_orquestador": copy.deepcopy(orchestrator_entry(roles)),
        "roster_supervisor": copy.deepcopy(roles.get("supervisor")),
        "roster_ancestro_directo": copy.deepcopy(roles.get("ancestro_directo")),
        "roster_ancestro_present": "ancestro_directo" in roles,
        "roster_cadena_contexto": copy.deepcopy(roster.get("cadena_contexto")),
        "registry_sessions": copy.deepcopy(registry.get("sessions", [])),
        "registry_orquestador_activo": registry.get("orquestador_activo"),
        "registry_cadena_consulta": copy.deepcopy(registry.get("cadena_consulta")),
        "registry_actualizado": registry.get("actualizado"),
    }


def _identity_matches(roster, registry, args):
    """Return whether roster and registry identify the requested entrant."""
    entry = orchestrator_entry(roster["active_roles"])
    if (
        entry.get("threadId") != args.in_thread
        or entry.get("session_code") != args.in_code
        or entry.get("predecessor_threadId") != args.out_thread
    ):
        return False
    row = next(
        (
            item
            for item in registry.get("sessions", [])
            if item.get("code") == args.in_code
        ),
        None,
    )
    return bool(
        row
        and row.get("threadId") == args.in_thread
        and registry.get("orquestador_activo") == args.in_code
    )


def _validate_ack(fl, args, journal, now_value):  # noqa: C901
    """Validate the supervisor-produced ACK receipt without creating it."""
    receipt_path = Path(
        getattr(args, "ack_receipt", None)
        or Path(fl) / "diseno" / f"RECIBO_ACK_{args.in_code}.json"
    )
    if not receipt_path.is_file():
        raise RotationRejectedError("recibo ACK ausente")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise RotationRejectedError("recibo ACK ilegible") from exc
    required = (
        "relevo_id",
        "out_code",
        "out_thread",
        "in_code",
        "in_thread",
        "ack_ts",
        "nonce",
        "by",
    )
    if not isinstance(receipt, dict) or any(
        not isinstance(receipt.get(key), str) or not receipt[key].strip()
        for key in required
    ):
        raise RotationRejectedError("recibo ACK incompleto")
    for key in ("out_code", "out_thread", "in_code", "in_thread"):
        if receipt[key] != getattr(args, key):
            raise RotationRejectedError("identidad del recibo ACK no coincide")
    if any(
        not isinstance(receipt.get(key), str) or not receipt[key].strip()
        for key in ("actor_thread", "actor_code")
    ):
        raise RotationRejectedError("ACK sin identidad de actor")
    if receipt["actor_thread"] != journal.get("actor_thread") or receipt[
        "actor_code"
    ] != journal.get("actor_code"):
        raise RotationRejectedError("actor del recibo ACK no coincide con fase A")
    if receipt["relevo_id"] != journal.get("relevo_id"):
        raise RotationRejectedError("relevo_id del ACK no coincide")
    phase_ts = _parse_ts(journal.get("phase_a_ts"))
    ack_ts = _parse_ts(receipt["ack_ts"])
    current = _parse_ts(now_value)
    if ack_ts < phase_ts or ack_ts > phase_ts + datetime.timedelta(seconds=900):
        raise RotationRejectedError("ACK fuera de la ventana de 900 s")
    if current < phase_ts or ack_ts > current:
        raise RotationRejectedError("ACK fuera de la ventana de 900 s")
    consumed = journal.get("consumed_nonces", {})
    if isinstance(consumed, list):
        consumed = {nonce: "legacy" for nonce in consumed}
    history = journal.get("nonce_history", {})
    if isinstance(history, list):
        history = {nonce: "legacy" for nonce in history}
    if not isinstance(consumed, dict) or not isinstance(history, dict):
        raise RotationRejectedError("registro de nonces ilegible")
    prior_relevo = history.get(receipt["nonce"], consumed.get(receipt["nonce"]))
    if prior_relevo is not None and prior_relevo != receipt["relevo_id"]:
        raise RotationRejectedError("nonce ACK reutilizado en otro relevo")
    return receipt


def _find_t3_ack_message_id(args, inicio, fin) -> str | None:
    """Find the entrant's post-A message in T3 without changing the store.

    Before: ``args`` identifies the entrant and ``inicio``/``fin`` delimit the
        phase-A window as aware datetimes.
    During: load the canonical read-only verifier, execute one parameterized
        query over recently updated threads, and discard unreadable rows.
    After: return the earliest qualifying message id, or ``None`` when no row
        satisfies the sender, author, thread, time, and whole-code checks.
    """
    user_msgs = _load_user_msgs_module()
    verifier = user_msgs._load_verifier()
    database = user_msgs._database_path(None)
    connection = None
    try:
        connection = verifier.open_store_ro(database, timeout=5.0)
        verifier.check_schema(connection)
        lower_bound = inicio.astimezone(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        sql = (
            f"SELECT {verifier._MESSAGE_SELECT} "  # noqa: S608
            f"FROM {verifier.SCHEMA_MESSAGES} "
            "WHERE thread_id IN ("
            f"SELECT thread_id FROM {verifier.SCHEMA_THREADS} WHERE updated_at >= ?"
            ") AND created_at >= ? AND instr(payload_json, ?) > 0"
        )
        rows = verifier._fetch_all(
            connection, sql, (lower_bound, lower_bound, args.in_thread)
        )
    finally:
        if connection is not None:
            connection.close()

    code_pattern = re.compile(rf"(?<![\w-]){re.escape(args.in_code)}(?![\w-])")
    matches = []
    for row in rows:
        try:
            record = verifier._row_to_record(row)
        except verifier.RowUnreadableError:
            continue
        if (
            record.sender_thread_id == args.in_thread
            and record.created_by == "agent"
            and record.thread_id != args.in_thread
            and inicio <= record.created_dt <= fin
            and code_pattern.search(record.text) is not None
        ):
            matches.append((record.created_dt, record.message_id))
    if not matches:
        return None
    return min(matches)[1]


def _t3_ack_note(fl, args) -> dict | None:
    """Build the T3 acknowledgement note required before live phase B.

    Before: ``fl`` contains a durable A/B journal and ``args`` identifies the
        entrant; only A_DONE or recoverable B_INTENT may require a T3 read.
    During: validate the journal identity, inspect the bounded UTC T3 window,
        and either record the message id or prepare an explicit override note.
    After: return the durable note, return ``None`` for already-checked or
        unusable journal states, or raise without writing when the ACK is absent.
    """
    try:
        journal = _read_journal(fl)
    except RotationRejectedError:
        return None
    state = journal.get("state")
    if state == "B_INTENT" and journal.get("active_ts") is not None:
        return None
    if state not in {"A_DONE", "B_INTENT"}:
        return None
    if journal.get("in_thread") != getattr(args, "in_thread", None):
        raise RotationRejectedError("--in-thread no es la entrante del diario")

    inicio = _parse_ts(journal.get("phase_a_ts"))
    fin = min(
        inicio + datetime.timedelta(seconds=900),
        datetime.datetime.now(datetime.timezone.utc),
    )
    try:
        message_id = _find_t3_ack_message_id(args, inicio, fin)
    except (
        AttributeError,
        ImportError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        sqlite3.Error,
    ) as exc:
        cause = f"T3 ilegible: {exc}"
        message_id = None
    else:
        cause = (
            f"no consta en T3: no se encontro envio de {args.in_code} "
            f"desde {args.in_thread}"
        )
    if message_id is not None:
        return {"ack_message_id": message_id}
    motive = getattr(args, "ack_sin_t3", None)
    if motive is not None:
        return {"ack_sin_t3": {"causa": cause, "motivo": motive}}
    raise RotationRejectedError(
        f"{cause}; no se ha escrito nada; repite la fase B cuando la entrante "
        f"haya enviado, antes de ack_deadline={journal.get('ack_deadline')}, "
        "o usa --ack-sin-t3 MOTIVO"
    )


def _log_has_change(path, change, relevo_id):
    """Check the append-only ledger for one already-recorded event."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        detail = item.get("detail", "")
        if item.get("change") == change and (
            item.get("relevo_id") == relevo_id or f"relevo_id={relevo_id}" in detail
        ):
            return True
    return False


def _activate_roster_entry(roster_path, log_path, actor, args, reason):
    """Apply B's roster transition while retaining extension fields."""
    _write_role_state_preserving_extras(
        roster_path, log_path, actor, "ACTIVO", reason, "orquestador_activation"
    )


def _write_role_state_preserving_extras(
    roster_path, log_path, actor, state, reason, change
):
    """Write a role state through the resolver without dropping extensions."""
    roster = W._read_roster(roster_path)
    entry = orchestrator_entry(roster["active_roles"])
    allowed = getattr(W, "_ACTIVE_ROLE_KEYS", frozenset())
    if set(entry).issubset(allowed):
        W.write_role_estado(
            roster_path,
            "orquestador",
            state,
            changes_log_path=log_path,
            actor=actor,
            reason=reason,
        )
        return
    updated = copy.deepcopy(roster)
    next_entry = copy.deepcopy(orchestrator_entry(updated["active_roles"]))
    next_entry.update(
        {
            "estado": state,
            "status": "active",
            "version": int(next_entry["version"]) + 1,
        }
    )
    set_orchestrator_entry(updated["active_roles"], next_entry)
    W._atomic_write_json(roster_path, updated)
    W._append_change_line(
        log_path,
        by=actor,
        change=change,
        detail=(
            f"orquestador {next_entry.get('threadId')} -> {state}; "
            f"version {next_entry['version'] - 1} -> {next_entry['version']}"
        ),
        reason=reason,
    )


MOTOR = Path()
W = None
FILES = ("flight_roster.json", "session_registry.json", "roster_changes.jsonl")


def _load_coordination_module():
    """Load the runner's shared coordination primitives without a package cycle."""
    try:
        from scripts import run_pytest_safe

        return run_pytest_safe
    except (ImportError, ModuleNotFoundError):
        path = Path(__file__).resolve().parents[1] / "run_pytest_safe.py"
        spec = importlib.util.spec_from_file_location(
            "_rotate_coordination_run_pytest_safe", path
        )
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar run_pytest_safe.py") from None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


_coordination = _load_coordination_module()


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def reset_rebind_recipe(
    motor_root: Path,
    *,
    scheduled_task_id: str,
    thread_id: str,
    account: str,
    cache: str,
) -> str:
    """Render the T3 rebind recipe without invoking a T3 tool.

    Before: the incoming coordinator identity and the reset measurement inputs
    are available as explicit values.
    During: compose the literal producer command and state that ``runAt`` must
    come from its ``runAt_utc`` JSON key, followed by the binding checks.
    After: return a human-executable activation recipe; Python performs no
    scheduling or rebinding side effect.
    """
    # Se ensambla en dos partes porque el script solo imprime la herramienta T3;
    # nunca debe parecer una llamada ejecutable desde Python.
    scheduler_name = "schedule" + "_task"
    producer = (
        f"{sys.executable} {motor_root / 'scripts/flight/next_reset_runat.py'} "
        f"--account {account} --cache {cache}"
    )
    return "\n".join(
        (
            "RECETA RESET REBIND (T3, ejecutar fuera de Python):",
            f"1. next_reset_runat.py: {producer}",
            "2. Consume el JSON de ocho claves y usa runAt_utc como runAt; "
            "no derives un reloj alternativo.",
            f"3. {scheduler_name}(scheduledTaskId={scheduled_task_id}, "
            f"bindToCurrentThread={thread_id}, runAt=<runAt_utc> )",
            f"4. Verifica boundThreadId={thread_id}, enabled=true, "
            "nextRunAt=<runAt_utc>.",
        )
    )


def _non_empty_motive(value):
    """Argparse converter enforcing the mandatory override motive."""
    if not value.strip():
        raise argparse.ArgumentTypeError("el motivo no puede estar vacio")
    return value


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()[:12]


def guard(fl, acting, *, role: str | None = None):
    """Run the real roster checker for an acting thread and optional role.

    Before: ``fl`` contains a synthetic or live flight roster and ``acting`` is
        an explicit thread identity.
    During: invoke the checker with controlled paths and append ``--role`` when
        the caller needs a role-specific identity check.
    After: return the real checker return code and compact output.
    """
    cmd = [
        sys.executable,
        str(
            (MOTOR if Path() != MOTOR else Path(__file__).resolve().parents[2])
            / "scripts/check_roster_matches_acting_thread.py"
        ),
        "--roster-path",
        str(fl / "flight_roster.json"),
        "--acting-thread",
        acting,
    ]
    if role is not None:
        cmd.extend(["--role", role])
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")  # noqa: S603 - command uses controlled paths
    return r.returncode, (r.stdout + r.stderr).strip()


def load_registry(path):
    raw = Path(path).read_bytes()
    if b"\r\n" in raw:
        raise AssertionError("el registro contiene finales de linea CRLF")
    data = json.loads(raw.decode("utf-8"))
    if json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n" != raw:
        raise AssertionError("formato del registro no reproducible: no escribo")
    return data


def save_registry(path, data):
    out = _registry_bytes(data)
    tmp = Path(str(path) + ".tmp")
    tmp.write_bytes(out)
    os.replace(tmp, path)


class _PhaseAState:
    """Track and restore the three phase-A durable surfaces.

    Before: the flight directory contains the pre-rotation roster, registry,
        and journal (the journal may be absent).
    During: record every byte sequence that phase A itself is allowed to leave
        and detect an intervening writer before another write or restoration.
    After: ``restore`` either restores all three surfaces or reports why it
        refused to overwrite an external or unreadable change.
    """

    _NAMES = ("flight_roster.json", "session_registry.json", "relevo_journal.json")
    _UNREADABLE = object()

    def __init__(self, fl):
        self.fl = Path(fl)
        self.paths = {name: self.fl / name for name in self._NAMES}
        self.previous = {}
        for name, path in self.paths.items():
            try:
                self.previous[name] = path.read_bytes()
            except FileNotFoundError:  # noqa: PERF203
                self.previous[name] = None
        self.known = {name: [value] for name, value in self.previous.items()}
        self._issues: list[tuple[str, str]] = []

    def _read(self, name):
        path = self.paths[name]
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._issues.append((name, f"ilegible: {exc}"))
            return self._UNREADABLE

    def check(self):
        """Compare all tracked surfaces with bytes recognized by phase A.

        Before: phase A is about to perform a write or restore.
        During: read each durable surface once and retain every mismatch or
            non-ENOENT read failure permanently.
        After: return the accumulated ``(filename, reason)`` issues.
        """
        for name in self._NAMES:
            current = self._read(name)
            if current is self._UNREADABLE:
                continue
            if current not in self.known[name]:
                self._issues.append((name, "bytes ajenos a la fase A"))
        return list(dict.fromkeys(self._issues))

    def note(self, name, data):
        """Register bytes that a phase-A writer is about to install.

        Before: ``data`` is the exact serialized payload for ``name``.
        During: append it while preserving the previous recognized payload.
        After: the caller may collapse recognition to this payload after a
            successful write.
        """
        self.known[name].append(data)

    def successful(self, name, data):
        """Mark a completed phase-A write as the sole recognized payload."""
        self.known[name] = [data]

    def write(self, name, payload, action):
        """Track one phase-A write without replacing the production callable.

        Before: ``name`` identifies one of the three tracked durable files and
            ``payload`` is the exact byte sequence the action will install.
        During: check the recognized state, record the attempted payload, and
            run ``action`` under the caller's original function.
        After: retain only ``payload`` when the action returns; retain both
            byte sequences when it raises after replacing the file.
        """
        self.check()
        self.note(name, payload)
        result = action()
        self.successful(name, payload)
        return result

    def install(self):
        """Wrap the roster writer for phase-A tracking.

        Before: the production roster writer is available on ``W``.
        During: the wrapper checks before writing and records exact bytes;
            registry and journal callers use ``write`` by their module names.
        After: restore the original functions even when phase A raises.
        """
        state = self
        original_atomic = W._atomic_write_json

        def atomic(path, data):
            path = Path(path)
            if path.name != "flight_roster.json":
                return original_atomic(path, data)
            payload = (
                json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
            )
            return state.write(
                "flight_roster.json",
                payload,
                lambda: original_atomic(path, data),
            )

        @contextlib.contextmanager
        def context():
            W._atomic_write_json = atomic
            try:
                yield
            finally:
                W._atomic_write_json = original_atomic

        return context()

    def restore(self):
        """Restore all recognized surfaces unless an external write is seen.

        Before: phase A failed after at least one tracked write.
        During: refuse the entire restore on any mismatch; otherwise replace
            differing files independently and clean sibling temporaries.
        After: return every obstruction, including final byte verification.
        """
        issues = self.check()
        if issues:
            return issues
        failures = []
        for name in self._NAMES:
            path = self.paths[name]
            expected = self.previous[name]
            current = self._read(name)
            if current is self._UNREADABLE or current == expected:
                continue
            tmp = path.with_name(path.name + ".restore.tmp")
            try:
                if expected is None:
                    path.unlink(missing_ok=True)
                else:
                    tmp.write_bytes(expected)
                    os.replace(tmp, path)
            except OSError as exc:
                failures.append((name, str(exc)))
                with contextlib.suppress(OSError):
                    tmp.unlink()
        for name in self._NAMES:
            current = self._read(name)
            if current is self._UNREADABLE or current != self.previous[name]:
                failures.append((name, "no coincide con los bytes previos"))
        return list(dict.fromkeys(failures))


def _check_phase_a_inputs(fl, a):  # noqa: C901
    """Validate every phase-A input before the first durable write.

    Before: ``fl`` contains the initial roster, registry, and optional journal.
    During: validate roster identity, journal readability, and registry shape in
        the contract order.
    After: return the previous journal and the previous supervisor identity.
    """
    roster = W._read_roster(Path(fl) / "flight_roster.json")
    orq = orchestrator_entry(roster["active_roles"])
    sup = roster["active_roles"].get("supervisor")
    if (
        not isinstance(sup, dict)
        or not isinstance(sup.get("threadId"), str)
        or not sup.get("threadId")
        or not isinstance(sup.get("session_code"), str)
        or not sup.get("session_code")
    ):
        raise RotationRejectedError("phase-a-ancestro-supervisor-not-computable")
    if not (
        orq["threadId"] == a.out_thread and orq.get("estado", "ACTIVO") == "ACTIVO"
    ):
        raise AssertionError(
            "el roster no esta en el estado inicial esperado (saliente ACTIVO)"
        )
    if orq.get("session_code") != a.out_code:
        raise AssertionError("session_code del saliente no coincide")
    old_sup_thread, old_sup_code = sup["threadId"], sup["session_code"]
    if not (a.in_thread != a.out_thread and a.in_thread != old_sup_thread):
        raise AssertionError(
            "la identidad entrante coincide con una identidad existente"
        )
    journal_path = _journal_path(fl)
    previous = _read_journal(fl) if journal_path.exists() else {}
    reg = load_registry(Path(fl) / "session_registry.json")
    sessions = reg.get("sessions")
    if not isinstance(sessions, list):
        raise RotationRejectedError("registro sin filas sessions")
    by_code = {}
    for row in sessions:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("code"), str)
            or not row.get("code")
        ):
            raise RotationRejectedError("registro contiene una fila sin code")
        by_code[row["code"]] = row
    for code in (a.out_code, old_sup_code):
        if code not in by_code:
            raise RotationRejectedError(f"registro sin fila {code}")
    if not isinstance(reg.get("cadena_consulta"), dict):
        raise RotationRejectedError("registro sin cadena_consulta")
    incoming = by_code.get(a.in_code)
    if incoming is not None and not (
        incoming.get("threadId") == a.in_thread
        and str(incoming.get("status", "")).startswith("PENDIENTE")
    ):
        raise AssertionError(
            "el entrante figura en el registro pero NO como PENDIENTE de este hilo"
        )
    return previous, old_sup_thread, old_sup_code


def _rewrite_supervisora_marker(note, old_parent, new_parent):
    """Change every exact supervisor-post marker in a pipe-delimited note.

    Before: ``note`` contains the original marker and both parent values are
        explicit strings.
    During: split on pipes and replace only a segment whose trimmed value is
        the exact old parent marker, preserving its surrounding whitespace.
    After: return the note with all unrelated bytes and separators unchanged.
    """
    if not isinstance(note, str):
        return note
    old_marker = f"puesto_supervisora:{old_parent}"
    new_marker = f"puesto_supervisora:{new_parent}"
    segments = []
    for segment in note.split("|"):
        if segment.strip() == old_marker:
            left = segment[: len(segment) - len(segment.lstrip())]
            right = segment[len(segment.rstrip()) :]
            segment = left + new_marker + right
        segments.append(segment)
    return "|".join(segments)


def _supervisora_post_rows(sessions, old_sup_code):
    """Select live IM/TR rows owned by one supervisor post.

    Before: ``sessions`` is one registry snapshot and ``old_sup_code`` is the
        supervisor code to match in that same snapshot.
    During: build identity from the snapshot, then require canonical liveness,
        supervisor-post conformance, and a parent row whose code matches.
    After: return matching rows in registry order without copying or mutating.
    """
    identity = _supervisora_identity(sessions)
    selected = []
    for row in sessions:
        if not isinstance(row, dict):
            continue
        if not (is_activa(row.get("status")) or row.get("status") == "PAUSADA"):
            continue
        if not _is_supervisora_puesto(row, identity):
            continue
        parent = identity.get(row.get("reporta_a"))
        if isinstance(parent, dict) and parent.get("code") == old_sup_code:
            selected.append(row)
    return selected


def _move_supervisora_post_rows(sessions, old_sup_code, new_sup_code):
    """Move selected supervisor-post rows to the outgoing coordinator.

    Before: ``sessions`` is the pre-role-change registry list.
    During: select rows from that list and change only ``reporta_a`` and its
        exact note marker.
    After: return ``(code, messageId)`` pairs in registry order.
    """
    moved = []
    for row in _supervisora_post_rows(sessions, old_sup_code):
        old_parent = row["reporta_a"]
        row["reporta_a"] = new_sup_code
        row["nota"] = _rewrite_supervisora_marker(
            row.get("nota"), old_parent, new_sup_code
        )
        moved.append((row["code"], row["celda_asignacion"]["orden"]["messageId"]))
    return moved


def _return_supervisora_post_rows(sessions, snapshot, out_code):
    """Return eligible supervisor-post rows and classify the rest.

    Before: ``sessions`` is the current registry and ``snapshot`` contains the
        pre-rotation registry and previous supervisor roster identity.
    During: select rows from the snapshot, update only current rows still under
        ``out_code`` with their marker, and preserve all other current fields.
    After: return ``(returned_codes, not_returned_codes)`` in snapshot order.
    """
    snapshot_supervisor = snapshot.get("roster_supervisor") or {}
    old_sup_code = snapshot_supervisor.get("session_code")
    snapshot_rows = _supervisora_post_rows(
        snapshot.get("registry_sessions", []), old_sup_code
    )
    current_by_code = {
        row.get("code"): row for row in sessions if isinstance(row, dict)
    }
    returned_codes = []
    not_returned_codes = []
    for snapshot_row in snapshot_rows:
        code = snapshot_row.get("code")
        current_row = current_by_code.get(code)
        old_parent = snapshot_row.get("reporta_a")
        if (
            isinstance(current_row, dict)
            and current_row.get("reporta_a") == out_code
            and _has_supervisora_marker(current_row)
        ):
            current_row["reporta_a"] = old_parent
            current_row["nota"] = _rewrite_supervisora_marker(
                current_row.get("nota"), out_code, old_parent
            )
        if (
            isinstance(current_row, dict)
            and current_row.get("reporta_a") == old_parent
            and _has_supervisora_marker(current_row)
        ):
            returned_codes.append(code)
        else:
            not_returned_codes.append(code)
    return returned_codes, not_returned_codes


def _phase_a_impl(fl, a, backups, actor, state, old_sup_thread, old_sup_code):
    """Apply phase A and move the previous supervisor post in one registry write.

    Before: phase-A inputs are validated and ``old_sup_code`` identifies the
        supervisor whose post must be transferred.
    During: copy the rollback surfaces, update roster and registry, and persist
        the post transfer in the existing atomic registry write.
    After: return moved ``(code, messageId)`` pairs in registry order.
    """
    roster_p, reg_p, log_p = (
        fl / "flight_roster.json",
        fl / "session_registry.json",
        fl / "roster_changes.jsonl",
    )
    for p in (roster_p, reg_p, log_p):
        shutil.copy2(
            p,
            backups / (p.name + f".pre_rotacion_{a.in_code.lower().replace('-', '')}"),
        )
    reason = a.reason
    # 1) el saliente congela su ranura
    _write_role_state_preserving_extras(
        roster_p,
        log_p,
        actor,
        "PENDIENTE_ACK",
        f"relevo planificado {a.out_code} -> {a.in_code}; {reason}",
        "orquestador_rotation_state",
    )
    # 2) identidad: roster y registro seguidos
    r1 = W._read_roster(roster_p)
    v = orchestrator_entry(r1["active_roles"])["version"]
    new = copy.deepcopy(r1)
    incoming_entry = copy.deepcopy(orchestrator_entry(r1["active_roles"]))
    incoming_entry.update(
        {
            "threadId": a.in_thread,
            "session_code": a.in_code,
            "since": now(),
            "set_by": f"{actor} (relevo planificado {a.out_code} -> {a.in_code}; {reason})",
            "predecessor_threadId": a.out_thread,
            "version": v + 1,
            "status": "active",
            "approved_by": a.approved_by,
            "nota": f"{a.in_code} es codigo/etiqueta; la clave `orquestador` del roster es el nombre del campo de la coordinadora y su renombre es un ticket aparte. Cadena en session_registry.json -> cadena_consulta.",
            "estado": "PENDIENTE_ACK",
        }
    )
    set_orchestrator_entry(
        new["active_roles"],
        incoming_entry,
    )
    fresh = W._read_roster(roster_p)
    if orchestrator_entry(fresh["active_roles"])["version"] != v:
        raise AssertionError("CAS: el roster cambio")
    W._atomic_write_json(roster_p, new)
    W._append_change_line(
        log_p,
        by=actor,
        change="orquestador_rotation",
        detail=f"orquestador {a.out_thread} -> {a.in_thread} ({a.in_code}); estado PENDIENTE_ACK; version {v} -> {v + 1}",
        reason="el escritor no cubre active_roles.orquestador (H91): cambio de identidad por protocolo (copia + hash + linea); "
        + reason,
    )
    reg = load_registry(reg_p)
    ts = now()
    sess = {s["code"]: s for s in reg["sessions"]}
    pre = sess.get(a.in_code)
    moved = _move_supervisora_post_rows(reg["sessions"], old_sup_code, a.out_code)
    sess[a.out_code]["role"] = "supervisora"
    sess[a.out_code]["status"] = (
        f"SUPERVISORA directa de {a.in_code} (desde {ts}; vigila con su latido, sin autoridad)"
    )
    sess[old_sup_code]["status"] = (
        f"CASCADA DE CONTEXTO (consultable, sin autoridad ni vigilancia; ex-supervisora, desde {ts}; relevo {a.out_code} -> {a.in_code})"
    )
    if pre is not None:
        pre.update(
            {
                "started": ts,
                "status": "ACTIVA (PENDIENTE_ACK hasta el ACK medido; no actua hasta ACTIVO)",
                "reporta_a": a.out_code,
                "nota": f"Sucesora de {a.out_code}; coordinadora lanzada por {a.out_code} con relevo planificado acordado con la supervisora {old_sup_code} (alta previa de {a.out_code} a las {ts}, actualizada en sitio por la fase A). Paquete: {a.package}.",
            }
        )
    else:
        reg["sessions"].append(
            {
                "code": a.in_code,
                "role": "orquestadora",
                "slot": a.slot,
                "threadId": a.in_thread,
                "started": ts,
                "status": "ACTIVA (PENDIENTE_ACK hasta el ACK medido; no actua hasta ACTIVO)",
                "supersedes": a.out_code,
                "launched_by": a.out_code,
                "nota": f"Coordinadora lanzada por {a.out_code} con relevo planificado acordado con la supervisora {old_sup_code}. Paquete: {a.package}.",
            }
        )
    reg["orquestador_activo"] = a.in_code
    cc = reg["cadena_consulta"]
    prev = [
        e
        for e in cc.get("desde_orquestador", [])
        if e["code"] not in (a.out_code, old_sup_code)
    ]
    cc["desde_orquestador"] = [
        {
            "pos": 1,
            "code": a.out_code,
            "threadId": a.out_thread,
            "rol": "supervisora directa",
            "desde": ts,
        },
        {
            "pos": 2,
            "code": old_sup_code,
            "threadId": old_sup_thread,
            "rol": "cascada de contexto (ex-supervisora; consultable, sin autoridad)",
            "desde": ts,
        },
    ] + [dict(e, pos=i + 3) for i, e in enumerate(prev)]
    cc["latidos_en_cascada"] = (
        f"{a.out_code} -> {a.in_code}; {a.in_code} -> implantadores vivos. El supervisor no tiene vigilante propio: el latido de {a.in_code} comprueba que {a.out_code} sigue viva y avisa al usuario si cae."
    )
    cc["nota_relevo"] = (
        f"{a.in_code} releva a {a.out_code} el {ts}; {a.out_code} pasa a supervisora; {old_sup_code} pasa a la cascada de contexto; {reason}"
    )
    cc["registrado_por"], cc["registrado"] = actor, ts
    reg["actualizado"] = ts
    state.write(
        "session_registry.json",
        _registry_bytes(reg),
        lambda: save_registry(reg_p, reg),
    )
    W._append_change_line(
        log_p,
        by=actor,
        change="registry_rotation",
        detail=f"session_registry.json: alta {a.in_code}, {a.out_code} supervisora, {old_sup_code} a cascada, orquestador_activo={a.in_code}, cadena_consulta; bloque autoridad INTACTO; copia previa {backups.as_posix()}",
        reason=reason,
    )
    W.write_ancestro_directo(
        roster_p,
        thread_id=old_sup_thread,
        session_code=old_sup_code,
        changes_log_path=log_p,
        actor=actor,
        reason=f"relevo planificado {a.out_code} -> {a.in_code}; ancestro_directo = supervisora previa; {reason}",
    )
    # 3) supervisor por el escritor (el vigente pasa a cadena_contexto, cabeza)
    W.write_supervisor(
        roster_p,
        a.out_thread,
        a.out_code,
        changes_log_path=log_p,
        actor=actor,
        reason=f"relevo planificado {a.out_code} -> {a.in_code}; el supervisor es la coordinadora anterior (regla estructural); {reason}",
    )
    return moved


def _phase_b_impl(fl, a, actor, t3_note=None):  # noqa: C901
    """Complete B from an A journal using durable, replayable effects.

    Before: phase B has a validated actor and may carry a note from the live
        T3 check performed by the CLI.
    During: apply the transition and persist that note with ``active_ts`` when
        B first becomes intent, without consulting T3.
    After: return the durable B_DONE journal or raise before an invalid write.
    """
    try:
        if not a.in_thread or not a.out_thread:
            raise RotationRejectedError("identidad de fase B incompleta: faltan hilos")
    except AttributeError as exc:
        raise RotationRejectedError(
            "identidad de fase B incompleta: faltan hilos"
        ) from exc
    journal = _read_journal(fl)
    if journal.get("state") == "B_DONE":
        if (
            journal.get("in_thread") == a.in_thread
            and journal.get("out_thread") == a.out_thread
        ):
            return journal
        raise RotationRejectedError("B_DONE de otro relevo; no hay ventana A/B")
    if journal.get("state") == "RB_DONE":
        raise RotationRejectedError("no hay ventana A/B tras rollback")
    if journal.get("state") not in ("A_DONE", "B_INTENT"):
        raise RotationRejectedError("no hay ventana A/B en el journal")
    _validate_journal_actor(journal, a, actor)

    roster_path = Path(fl) / "flight_roster.json"
    registry_path = Path(fl) / "session_registry.json"
    log_path = Path(fl) / "roster_changes.jsonl"
    roster = W._read_roster(roster_path)
    registry = load_registry(registry_path)
    entry = orchestrator_entry(roster["active_roles"])
    if not _identity_matches(roster, registry, a):
        raise RotationRejectedError("no hay ventana A/B para la identidad entrante")
    journal_state = journal.get("state")
    if journal_state == "A_DONE" and entry.get("estado") != "PENDIENTE_ACK":
        raise RotationRejectedError("no hay ventana A/B: estado no es PENDIENTE_ACK")
    if journal_state == "B_INTENT" and entry.get("estado") not in {
        "PENDIENTE_ACK",
        "ACTIVO",
    }:
        raise RotationRejectedError("no hay ventana A/B: estado invalido")
    if (
        journal_state == "B_INTENT"
        and entry.get("estado") == "ACTIVO"
        and not journal.get("active_ts")
    ):
        raise RotationRejectedError("B_INTENT sin activo_ts recuperable")

    current_ts = now()
    phase_ts = _parse_ts(journal.get("phase_a_ts"))
    current = _parse_ts(current_ts)
    if journal.get("active_ts") is None and (
        current < phase_ts or current > phase_ts + datetime.timedelta(seconds=900)
    ):
        raise RotationRejectedError("plazo de fase B vencido (900 s)")
    receipt = _validate_ack(fl, a, journal, current_ts)

    active_ts = journal.get("active_ts")
    if active_ts is None:
        active_ts = current_ts
        consumed = journal.get("consumed_nonces", {})
        if isinstance(consumed, list):
            consumed = {nonce: "legacy" for nonce in consumed}
        next_journal = copy.deepcopy(journal)
        next_journal.update(
            {
                "state": "B_INTENT",
                "active_ts": active_ts,
                "ack_ts": receipt["ack_ts"],
                "ack_nonce": receipt["nonce"],
                "ack_by": receipt["by"],
                "consumed_nonces": {
                    **consumed,
                    receipt["nonce"]: receipt["relevo_id"],
                },
                "nonce_history": {
                    **journal.get("nonce_history", {}),
                    receipt["nonce"]: receipt["relevo_id"],
                },
            }
        )
        if t3_note:
            next_journal.update(t3_note)
        _write_journal(_journal_path(fl), next_journal)
        journal = next_journal
    else:
        _parse_ts(active_ts)
        if journal.get("ack_nonce") not in (None, receipt["nonce"]):
            raise RotationRejectedError("ACK distinto al de B_INTENT")

    deadline = (_parse_ts(active_ts) + datetime.timedelta(minutes=7)).isoformat(
        timespec="seconds"
    )
    if entry.get("estado") == "PENDIENTE_ACK":
        _activate_roster_entry(
            roster_path,
            log_path,
            actor,
            a,
            f"ACK medido de {a.in_code}; relevo completado; {a.reason}",
        )
    elif entry.get("estado") != "ACTIVO":
        raise RotationRejectedError("estado de fase B no es PENDIENTE_ACK")

    registry = load_registry(registry_path)
    row = next(
        (item for item in registry["sessions"] if item.get("code") == a.in_code),
        None,
    )
    if row is None:
        raise RotationRejectedError("registro de la entrante ausente")
    row.update(
        {
            "status": f"ACTIVA (ACK medido {active_ts})",
            "activo_ts": active_ts,
            "post_relevo_plazo": deadline,
            "ack_ts": receipt["ack_ts"],
            "ack_nonce": receipt["nonce"],
            "ack_by": receipt["by"],
        }
    )
    registry["actualizado"] = active_ts
    save_registry(registry_path, registry)

    if not _log_has_change(
        log_path, "orquestador_activation_ack", journal["relevo_id"]
    ):
        W._append_change_line(
            log_path,
            by=actor,
            change="orquestador_activation_ack",
            detail=(
                f"relevo_id={journal['relevo_id']}; entrante={a.in_code}; "
                f"ack_nonce={receipt['nonce']}; activo_ts={active_ts}"
            ),
            reason=f"ACK recibido por {receipt['by']}; {a.reason}",
        )

    ack_override = journal.get("ack_sin_t3")
    if isinstance(ack_override, dict) and not _log_has_change(
        log_path, "ack_sin_t3", journal["relevo_id"]
    ):
        W._append_change_line(
            log_path,
            by=actor,
            change="ack_sin_t3",
            detail=(
                f"relevo_id={journal['relevo_id']}; entrante={a.in_code}; "
                f"causa={ack_override.get('causa', '')}"
            ),
            reason=ack_override.get("motivo", ""),
        )

    done = copy.deepcopy(journal)
    done.update(
        {
            "state": "B_DONE",
            "ack_ts": receipt["ack_ts"],
            "ack_nonce": receipt["nonce"],
            "ack_by": receipt["by"],
        }
    )
    _write_journal(_journal_path(fl), done)
    return done


def _rollback_impl(fl, a, actor):  # noqa: C901
    """Revert an expired A window with durable inverse steps.

    Before: an expired A journal, its snapshot, and the current registry are
        available and pass the existing rollback CAS checks.
    During: restore the three role rows, then restore only supervisor-post
        ownership markers selected from the snapshot while preserving later
        status and note changes.
    After: persist the rollback and report every eligible post row by its final
        state, including rows already repaired by an earlier interrupted pass.
    """
    journal = _read_journal(fl)
    _validate_journal_actor(journal, a, actor)
    if journal.get("state") == "RB_DONE":
        return journal
    if journal.get("state") not in {"A_DONE", "RB_INTENT"}:
        raise RotationRejectedError("rollback no disponible tras fase B")
    current = _parse_ts(now())
    deadline = _parse_ts(
        journal.get("ack_deadline")
        or (
            _parse_ts(journal.get("phase_a_ts")) + datetime.timedelta(seconds=900)
        ).isoformat(timespec="seconds")
    )
    if current <= deadline:
        raise RotationRejectedError("ACK aun dentro del plazo")

    roster_path = Path(fl) / "flight_roster.json"
    registry_path = Path(fl) / "session_registry.json"
    log_path = Path(fl) / "roster_changes.jsonl"
    roster = W._read_roster(roster_path)
    registry = load_registry(registry_path)
    entry = orchestrator_entry(roster["active_roles"])
    snapshot = journal.get("snapshot")
    if not isinstance(snapshot, dict):
        raise RotationRejectedError("snapshot de rollback ausente")

    for name, expected in journal.get("backup_hashes", {}).items():
        backup = Path(journal.get("backup_paths", {}).get(name, ""))
        if not backup.is_file() or sha(backup) != expected:
            raise RotationRejectedError("copia previa o hash de rollback no coincide")

    roster_restored = (
        entry.get("threadId") == a.out_thread
        and entry.get("session_code") == a.out_code
    )
    if journal.get("state") == "A_DONE":
        if (
            entry.get("estado") != "PENDIENTE_ACK"
            or entry.get("version") != journal.get("version_after_a")
            or not _identity_matches(roster, registry, a)
        ):
            raise RotationRejectedError("CAS de rollback no coincide")
    elif not roster_restored and not _identity_matches(roster, registry, a):
        raise RotationRejectedError("CAS de rollback no coincide")

    rollback_ts = journal.get("rollback_ts")
    rollback_version = journal.get("rollback_version")
    if journal.get("state") == "A_DONE":
        rollback_ts = now()
        rollback_version = (
            max(
                int(entry.get("version", 0)),
                int(snapshot["roster_orquestador"].get("version", 0)),
            )
            + 1
        )
        intent = copy.deepcopy(journal)
        intent.update(
            {
                "state": "RB_INTENT",
                "rollback_ts": rollback_ts,
                "rollback_version": rollback_version,
            }
        )
        _write_journal(_journal_path(fl), intent)
        journal = intent

    if not roster_restored:
        restored = copy.deepcopy(roster)
        restored_entry = copy.deepcopy(snapshot["roster_orquestador"])
        restored_entry["version"] = int(rollback_version)
        set_orchestrator_entry(restored["active_roles"], restored_entry)
        for key in ("supervisor", "ancestro_directo"):
            value = snapshot[f"roster_{key}"]
            if (
                value is None
                and key == "ancestro_directo"
                and not snapshot.get("roster_ancestro_present")
            ):
                restored["active_roles"].pop(key, None)
            elif value is not None:
                restored["active_roles"][key] = copy.deepcopy(value)
        restored["cadena_contexto"] = copy.deepcopy(snapshot["roster_cadena_contexto"])
        W._atomic_write_json(roster_path, restored)

    registry = load_registry(registry_path)
    touched = {
        code
        for code in (
            a.out_code,
            a.in_code,
            (snapshot.get("roster_supervisor") or {}).get("session_code"),
        )
        if code is not None
    }
    snapshot_by_code = {row["code"]: row for row in snapshot["registry_sessions"]}
    restored_codes = set()
    restored_sessions = []
    for row in registry.get("sessions", []):
        code = row.get("code")
        if code not in touched:
            restored_sessions.append(row)
        elif code in snapshot_by_code and code not in restored_codes:
            restored_sessions.append(copy.deepcopy(snapshot_by_code[code]))
            restored_codes.add(code)
    for code in touched - restored_codes:
        if code in snapshot_by_code:
            restored_sessions.extend([copy.deepcopy(snapshot_by_code[code])])
    registry["sessions"] = restored_sessions
    registry["orquestador_activo"] = snapshot["registry_orquestador_activo"]
    registry["cadena_consulta"] = copy.deepcopy(snapshot["registry_cadena_consulta"])
    registry["actualizado"] = rollback_ts
    returned_codes, not_returned_codes = _return_supervisora_post_rows(
        registry.get("sessions", []), snapshot, a.out_code
    )
    save_registry(registry_path, registry)

    if not _log_has_change(log_path, "relevo_rollback", journal["relevo_id"]):
        W._append_change_line(
            log_path,
            by=actor,
            change="relevo_rollback",
            detail=(
                f"relevo_id={journal['relevo_id']}; rollback {a.in_code} -> "
                f"{a.out_code}; version {rollback_version}"
                + (
                    f"; puesto_devuelto={','.join(returned_codes)}"
                    if returned_codes
                    else ""
                )
                + (
                    f"; puesto_no_devuelto={','.join(not_returned_codes)}"
                    if not_returned_codes
                    else ""
                )
            ),
            reason=a.reason,
        )

    done = copy.deepcopy(journal)
    done["state"] = "RB_DONE"
    _write_journal(_journal_path(fl), done)
    return done


def _suite_override(args, actor: str) -> str | None:
    """Return the validated rotation override motive, if any."""
    motive = getattr(args, "force_rotacion_con_suite_viva", None)
    if motive is None:
        return None
    if not motive.strip():
        raise RotationRejectedError("force-rotacion-con-suite-viva-requiere-motivo")
    return motive.strip()


def _start_relevo(fl, phase: str, actor: str, args):
    """Atomically check suite state and write the handoff marker."""
    try:
        paths = _coordination.resolve_flight_coordination_paths(fl)
    except _coordination.CoordinationUnresolvedError as exc:
        raise RotationRejectedError(str(exc)) from exc
    if not _coordination.acquire_relevo_suite_mutex(paths.relevo_suite_mutex):
        raise RotationRejectedError("mutex de coordinacion no disponible")
    try:
        holder = _coordination.read_live_cross_worktree_holder(
            paths.cross_worktree_lock
        )
        override = None
        if (
            holder is not None
            and holder.worktree != str(paths.worktree_root)
            and _coordination.is_suite_lock_blocking(holder)
        ):
            motive = _suite_override(args, actor)
            if motive is None:
                raise RotationRejectedError(
                    f"suite canonica viva: pid={holder.pid}, worktree={holder.worktree}"
                )
            override = _coordination.build_override(motive, actor)
        existing = _coordination.read_live_relevo_holder(paths.relevo_lock)
        if existing is not None and existing.pid != os.getpid():
            raise RotationRejectedError(
                f"relevo ya en curso: pid={existing.pid}, fase={existing.phase}"
            )
        paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
        paths.relevo_lock.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_at": now(),
                    "phase": phase,
                    "relevo_id": f"{getattr(args, 'out_code', '')}->{getattr(args, 'in_code', '')}",
                    "worktree": str(paths.worktree_root),
                    "actor": actor,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return paths, override
    finally:
        _coordination.release_relevo_suite_mutex(paths.relevo_suite_mutex)


def _finish_relevo(paths) -> None:
    """Remove only this process's handoff marker under the short mutex.

    Before: ``paths`` are the ones ``_start_relevo`` returned.
    During: take the mutex, reread the marker, and delete it only if it is ours.
    After: a busy mutex leaves the marker and says so on stderr; an ``OSError``
        reaches the caller.
    """
    if not _coordination.acquire_relevo_suite_mutex(paths.relevo_suite_mutex):
        print(
            "no se pudo liberar el marcador de relevo: mutex ocupado; "
            f"queda {paths.relevo_lock}",
            file=sys.stderr,
        )
        return
    try:
        holder = _coordination.read_live_relevo_holder(paths.relevo_lock)
        if holder is not None and holder.pid == os.getpid():
            paths.relevo_lock.unlink(missing_ok=True)
    finally:
        _coordination.release_relevo_suite_mutex(paths.relevo_suite_mutex)


def _append_override(log_path: Path, override: dict) -> None:
    """Append the structured suite override to the existing rotation ledger."""
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(
            json.dumps(
                {
                    "ts": override["ts"],
                    "by": override["actor"],
                    "change": "relevo_override",
                    "detail": "suite canonica viva aceptada por override",
                    "reason": override["motivo"],
                    "forced_suite_override": override,
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def phase_a(fl, a, backups, actor):  # noqa: C901
    """Run phase A behind the suite barrier and release its marker at the end.

    Before: ``fl`` has a roster, registry, and optional journal; ``a`` carries
        the requested handoff and ``actor`` is the current supervisor code.
    During: validate every input before copying, then track and atomically
        restore the three phase-A durable surfaces around all writes.
    After: leave an ``A_DONE`` journal for phase B and no marker, or re-raise the
        original failure after best-effort restoration and marker release. A
        marker that cannot be released is reported on stderr and undoes nothing.
    """
    actor_thread = _require_actor_thread(a, "A")
    pre_rc, pre_out = guard(fl, actor_thread, role=ACTOR_ROLE_SUPERVISOR)
    if pre_rc != 0:
        raise RotationRejectedError(
            f"PRE-A actor supervisor rechazado rc={pre_rc}: {pre_out}"
        )
    paths, override = _start_relevo(fl, "A", actor, a)
    try:
        state = _PhaseAState(fl)
        previous, old_sup_thread, old_sup_code = _check_phase_a_inputs(fl, a)
        roster_before = W._read_roster(Path(fl) / "flight_roster.json")
        registry_before = load_registry(Path(fl) / "session_registry.json")
    except Exception:
        try:
            _finish_relevo(paths)
        except OSError as exc:
            print(f"no se pudo liberar el marcador de relevo: {exc}", file=sys.stderr)
        raise
    try:
        with state.install():
            moved = (
                _phase_a_impl(
                    fl,
                    a,
                    backups,
                    actor,
                    state,
                    old_sup_thread,
                    old_sup_code,
                )
                or []
            )
        roster_path = Path(fl) / "flight_roster.json"
        registry_path = Path(fl) / "session_registry.json"
        log_path = Path(fl) / "roster_changes.jsonl"
        phase_a_ts = now()
        phase_a_dt = _parse_ts(phase_a_ts)
        backup_paths = {
            path.name: str(
                Path(backups)
                / (path.name + f".pre_rotacion_{a.in_code.lower().replace('-', '')}")
            )
            for path in (roster_path, registry_path, log_path)
        }
        same_identity = bool(previous) and (
            previous.get("out_thread") == a.out_thread
            and previous.get("in_thread") == a.in_thread
        )
        reusable = same_identity and previous.get("state") not in {
            "B_DONE",
            "RB_DONE",
        }
        # A reuses an open same-identity relay; a closed or different relay is new.
        # B_DONE matches its identity as a no-op, otherwise it rejects as foreign.
        consumed_nonces = previous.get("consumed_nonces", {}) if reusable else {}
        nonce_history = previous.get("nonce_history", {})
        if not isinstance(nonce_history, dict):
            nonce_history = {}
        prior_consumed = previous.get("consumed_nonces", {})
        if isinstance(prior_consumed, list):
            prior_consumed = {nonce: "legacy" for nonce in prior_consumed}
        if isinstance(prior_consumed, dict):
            nonce_history = {**nonce_history, **prior_consumed}
        relevo_id = (
            previous.get("relevo_id")
            if reusable
            else f"{a.out_code}->{a.in_code}:{a.in_thread}:{phase_a_ts}"
        )
        journal_data = {
            "relevo_id": relevo_id,
            "out_code": a.out_code,
            "out_thread": a.out_thread,
            "in_code": a.in_code,
            "in_thread": a.in_thread,
            "phase_a_ts": phase_a_ts,
            "ack_deadline": (phase_a_dt + datetime.timedelta(seconds=900)).isoformat(
                timespec="seconds"
            ),
            "version_after_a": orchestrator_entry(
                W._read_roster(roster_path)["active_roles"]
            )["version"],
            "backup_hashes": {name: sha(path) for name, path in backup_paths.items()},
            "backup_paths": backup_paths,
            "snapshot": _snapshot_for_rollback(roster_before, registry_before),
            "consumed_nonces": consumed_nonces,
            "nonce_history": nonce_history,
            "actor_thread": actor_thread,
            "actor_code": actor,
            "state": "A_DONE",
        }
        state.write(
            "relevo_journal.json",
            _journal_bytes(journal_data),
            lambda: _write_journal(_journal_path(fl), journal_data),
        )
        _append_actor_identity_record(
            Path(fl) / "roster_changes.jsonl",
            actor=actor,
            actor_thread=actor_thread,
            relevo_id=relevo_id,
        )
        if moved:
            codes = ",".join(code for code, _ in moved)
            message_ids = ",".join(message_id for _, message_id in moved)
            W._append_change_line(
                Path(fl) / "roster_changes.jsonl",
                by=actor,
                change="traspaso_puesto_supervisora",
                detail=(
                    f"relevo_id={relevo_id}; old_supervisora={old_sup_code}; "
                    f"new_supervisora={a.out_code}; incoming_coordinator={a.in_code}; "
                    f"codes={codes}; message_ids={message_ids}"
                ),
                reason=a.reason,
            )
        if override is not None:
            _append_override(Path(fl) / "roster_changes.jsonl", override)
    except Exception as exc:
        restore_errors = state.restore()
        restored = not restore_errors
        if restored:
            print(
                "FASE A FALLIDA Y RESTAURADA: roster, registro y diario estan como antes",
                file=sys.stderr,
            )
        else:
            details = "; ".join(f"{name}: {reason}" for name, reason in restore_errors)
            print(
                "FASE A FALLIDA SIN RESTAURAR: "
                f"{details}; copias previas: "
                f"{Path(backups) / ('flight_roster.json.pre_rotacion_' + a.in_code.lower().replace('-', ''))}, "
                f"{Path(backups) / ('session_registry.json.pre_rotacion_' + a.in_code.lower().replace('-', ''))}",
                file=sys.stderr,
            )
        try:
            W._append_change_line(
                Path(fl) / "roster_changes.jsonl",
                by=actor,
                change="phase_a_failed",
                detail=(
                    f"relevo {a.out_code} -> {a.in_code}; restaurado={'si' if restored else 'no'}; "
                    f"causa={type(exc).__name__}: {exc}"
                ),
                reason=a.reason,
            )
        except Exception as log_exc:
            print(f"no se pudo anotar phase_a_failed: {log_exc}", file=sys.stderr)
        try:
            _finish_relevo(paths)
        except OSError as finish_exc:
            print(
                f"no se pudo liberar el marcador de relevo: {finish_exc}",
                file=sys.stderr,
            )
        raise
    try:
        _finish_relevo(paths)
    except OSError as exc:
        print(
            f"FASE A HECHA; no se pudo liberar el marcador de relevo: {exc}",
            file=sys.stderr,
        )


def phase_b(fl, a, actor, t3_note=None):
    """Run phase B behind the suite barrier and complete the handoff marker.

    Before: ``fl`` has an A journal and ``actor`` is the executing supervisor;
        ``t3_note`` is optional and is supplied only by the live CLI path.
    During: acquire the shared marker and delegate the durable transition.
    After: return the implementation result while always releasing the marker.
    """
    _require_actor_thread(a, "B")
    paths, override = _start_relevo(fl, "B", actor, a)
    try:
        _phase_b_impl(fl, a, actor, t3_note=t3_note)
        if override is not None:
            _append_override(Path(fl) / "roster_changes.jsonl", override)
    finally:
        _finish_relevo(paths)


def rollback(fl, a, actor):
    """Run the explicit expired-window rollback behind the shared marker."""
    _require_actor_thread(a, "RB")
    paths, override = _start_relevo(fl, "RB", actor, a)
    try:
        result = _rollback_impl(fl, a, actor)
        if override is not None:
            _append_override(Path(fl) / "roster_changes.jsonl", override)
        return result
    finally:
        _finish_relevo(paths)


def _format_handoff_command(parts):
    """Render a copy-pasteable command that runs in PowerShell AND Bash.

    Before: ``parts`` is the argv list for the HANDOFF regeneration command.
    During: switch every backslash to a forward slash (Windows accepts both,
        neither shell treats it specially) and double-quote every part after
        the executable; PowerShell only invokes a quoted first token with the
        call operator ``&``, which Bash in turn rejects as a leading token,
        so the executable stays unquoted.
    After: return one line that `& `-free and shlex-free, verified to run
        unmodified in both shells (WOT-2026-232p, measured 2026-12-17).

    Known limitation (declared, not fixed, P34 round-2 MENOR finding): an
    embedded double quote in a part (reachable only through ``--in-code``,
    never through a Windows path, which cannot contain ``"``) is not
    escaped. ``\\"`` breaks PowerShell's own parser (measured: it reads as a
    terminator, not an escape) and there is no quoting scheme both shells
    share for this case, so the line is only guaranteed correct for the
    values this script itself produces (paths and short operator codes).
    The real rejection already happened fail-closed before this line prints;
    only the convenience regeneration hint would be malformed.
    """
    forward = [str(part).replace("\\", "/") for part in parts]
    quoted = [forward[0]] + [f'"{part}"' for part in forward[1:]]
    return " ".join(quoted)


def _causa_valores_arranque(package, fl_dir) -> str:  # noqa: C901
    """Compare the ARRANQUE dynamic values with the live flight values.

    Before: ``package`` identifies an ARRANQUE rendered from the canonical
        template and ``fl_dir`` identifies the isolated or live flight.
    During: resolve the current dynamic markers, extract their declarations
        from the template-derived package lines, and compare the three values.
    After: return ``"ok"`` for an exact match or one single-line cause that
        names every missing, duplicated, or differing value.
    """
    package_path = Path(package)
    if not package_path.is_absolute():
        package_path = Path(fl_dir) / package_path
    marker_names = ("CONSULT_MODE", "MANIFEST_PATH", "MANIFEST_SHA256")

    try:
        current, problems = _resolve_handoff_dynamic_markers(
            Path(fl_dir), sys.executable
        )
    except (OSError, ValueError) as exc:
        return f"no se pudieron resolver los valores vigentes: {exc}".replace(
            "\r", " "
        ).replace("\n", " ")
    if problems:
        return " ".join(
            str(problem).replace("\r", " ").replace("\n", " ") for problem in problems
        )

    template_path = (
        Path(MOTOR) / "prompts" / "vuelo_pilares_templates" / "ARRANQUE_PLANTILLA.md"
    )
    try:
        template_text = template_path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        return f"no se pudo leer la plantilla de ARRANQUE: {exc}".replace(
            "\r", " "
        ).replace("\n", " ")
    try:
        package_text = package_path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        return f"no se pudo leer el ARRANQUE: {exc}".replace("\r", " ").replace(
            "\n", " "
        )

    marker_re = re.compile(r"\{\{([^{}]+)\}\}")
    declared = {}
    package_lines = package_text.splitlines()
    for marker in marker_names:
        template_lines = [
            line
            for line in template_text.splitlines()
            if marker_re.findall(line) == [marker]
        ]
        if len(template_lines) != 1:
            return (
                f"plantilla de ARRANQUE ambigua para {marker}: "
                f"{len(template_lines)} lineas"
            )
        literal = template_lines[0]
        prefix, suffix = literal.split(f"{{{{{marker}}}}}", 1)
        value_re = re.compile(re.escape(prefix) + r"(.+?)" + re.escape(suffix))
        values = {
            match.group(1)
            for line in package_lines
            if (match := re.fullmatch(value_re, line)) is not None
        }
        if len(values) != 1:
            values_text = ", ".join(repr(value) for value in sorted(values))
            return (
                f"{marker}: se requiere exactamente un valor distinto; "
                f"encontrados {len(values)} ({values_text})"
            )
        declared[marker] = values.pop()

    if any(marker not in current for marker in marker_names):
        missing = ", ".join(marker for marker in marker_names if marker not in current)
        return f"valores vigentes incompletos: {missing}"

    differences = []
    if declared["CONSULT_MODE"] != current["CONSULT_MODE"]:
        differences.append(
            "modo declarado "
            f"{declared['CONSULT_MODE']!r}, vigente {current['CONSULT_MODE']!r}"
        )
    declared_path = declared["MANIFEST_PATH"].replace("\\", "/")
    current_path = current["MANIFEST_PATH"].replace("\\", "/")
    if declared_path != current_path:
        differences.append(
            "ruta del MANIFIESTO declarada "
            f"{declared['MANIFEST_PATH']!r}, vigente {current['MANIFEST_PATH']!r}"
        )
    if declared["MANIFEST_SHA256"] != current["MANIFEST_SHA256"]:
        differences.append(
            "sha256 declarado "
            f"{declared['MANIFEST_SHA256']!r}, vigente "
            f"{current['MANIFEST_SHA256']!r}"
        )
    return "; ".join(differences) or "ok"


def _validar_paquete_relevo(fl_dir, args, *, abortar_si_falla):  # noqa: C901
    """Validate the handoff package before a CLI phase-A rotation.

    Before: ``fl_dir`` points to the live flight directory and ``args`` contains
        the package and optional handoff paths supplied by the CLI.
    During: read the handoff, run the real startup-parity checker, and verify the
        real signed-state file with a filtered subprocess environment.
    After: print the four ordered results and return ``True`` only when every
        check passes; rehearsal callers never abort on a failed check.
    """
    package = Path(args.package)
    if not package.is_absolute():
        package = Path(fl_dir) / package
    state_path = Path(fl_dir) / "diseno" / "ESTADO_RELEVO_VIGENTE.json"
    environment = os.environ.copy()
    environment.pop("FLIGHT_ROSTER_PATH", None)

    parity_command = [
        sys.executable,
        str(MOTOR / "scripts" / "flight" / "check_latido_alert_wiring.py"),
        "--arranque-file",
        str(package),
    ]
    try:
        parity_result = subprocess.run(  # noqa: S603 - command uses controlled paths
            parity_command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            check=False,
        )
        parity_rc = parity_result.returncode
    except (OSError, ValueError):
        parity_rc = 2

    verify_command = [
        sys.executable,
        str(MOTOR / "scripts" / "flight" / "sign_relevo_state.py"),
        "--verify",
        str(state_path),
    ]
    try:
        verify_result = subprocess.run(  # noqa: S603 - command uses controlled paths
            verify_command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            check=False,
        )
        verify_rc = verify_result.returncode
    except (OSError, ValueError):
        verify_rc = 2

    handoff = getattr(args, "handoff", None)
    handoff_command = [
        sys.executable,
        str(MOTOR / "scripts" / "flight" / "render_latido.py"),
        "--handoff",
        "--fl-dir",
        str(Path(fl_dir).resolve()),
        "--in-code",
        str(args.in_code),
        "--motor-root",
        str(MOTOR),
        "--out",
        str(Path(handoff).resolve())
        if handoff is not None
        else str(Path(fl_dir) / "diseno" / f"HANDOFF_{args.in_code}.md"),
    ]
    if handoff is None:
        handoff_cause = "handoff no declarado"
    else:
        try:
            handoff_path = Path(handoff)
            handoff_bytes = handoff_path.read_bytes()
        except (OSError, UnicodeError):
            handoff_bytes = b""
        expected_rc, expected_text = render_handoff_template(
            Path(fl_dir),
            str(args.in_code),
            MOTOR,
            sys.executable,
        )
        if expected_rc != 0 or handoff_bytes != expected_text.encode("utf-8"):
            if b"diseno/ESTADO_RELEVO_VIGENTE.json" not in handoff_bytes:
                handoff_cause = "no cita diseno/ESTADO_RELEVO_VIGENTE.json"
            else:
                handoff_cause = "no es el render canonico de HANDOFF_PLANTILLA.md"
        elif not state_path.is_file():
            handoff_cause = "no cita diseno/ESTADO_RELEVO_VIGENTE.json"
        else:
            handoff_cause = "ok"

    print(f"PARIDAD ARRANQUE: rc {parity_rc}")
    print(f"ESTADO FIRMADO: rc {verify_rc}")
    print(f"HANDOFF: {handoff_cause}")
    arranque_cause = _causa_valores_arranque(package, fl_dir)
    print(f"ARRANQUE VALORES: {arranque_cause}")

    causes = []
    if parity_rc != 0:
        causes.append(f"PARIDAD ARRANQUE rc {parity_rc}")
    if verify_rc != 0:
        causes.append(f"ESTADO FIRMADO rc {verify_rc}")
    if handoff_cause != "ok":
        causes.append(f"HANDOFF: {handoff_cause}")
    if arranque_cause != "ok":
        causes.append(f"ARRANQUE VALORES: {arranque_cause}")
    if abortar_si_falla and causes:
        for cause in causes:
            print(f"RECHAZO: {cause}")
        if any(cause.startswith("HANDOFF:") for cause in causes):
            print(
                "COMANDO HANDOFF CORRECTO: " + _format_handoff_command(handoff_command)
            )
        return False
    return True


def main():  # noqa: C901
    ap = argparse.ArgumentParser()
    ap.add_argument("--motor-root", default=Path(__file__).resolve().parents[2])
    ap.add_argument("--fl-dir", required=True)
    ap.add_argument("--backups-dir", required=True)
    ap.add_argument("--out-code", required=True, help="codigo del saliente")
    ap.add_argument("--out-thread", required=True, help="hilo del saliente")
    ap.add_argument("--in-code", required=True, help="codigo de la entrante")
    ap.add_argument("--in-thread", required=True, help="hilo de la entrante")
    ap.add_argument("--slot", required=True, help="slot de la entrante")
    ap.add_argument(
        "--package",
        required=True,
        help="ARRANQUE de la entrante (absoluto o relativo a --fl-dir)",
    )
    ap.add_argument("--handoff", default=None)
    ap.add_argument("--scheduled-task-id", default="reset-coordinadora")
    ap.add_argument("--reset-account", default="<cuenta-coordinadora>")
    ap.add_argument("--reset-cache", default="<cache-uso>")
    ap.add_argument(
        "--actor",
        required=True,
        help="quien ejecuta el script: la supervisora del roster de --fl-dir",
    )
    ap.add_argument(
        "--actor-thread",
        required=True,
        help="hilo explicito de la supervisora que ejecuta la rotacion",
    )
    ap.add_argument(
        "--approved-by",
        required=True,
        help="user-msg:<messageId> o order:<source-id>#<anchor>",
    )
    ap.add_argument(
        "--reason",
        default="relevo planificado de la coordinadora por contexto agotado, acordado con la supervisora",
    )
    ap.add_argument(
        "--force-rotacion-con-suite-viva",
        type=_non_empty_motive,
        metavar="MOTIVO",
        default=None,
        help="Permite rotar con suite viva registrando el motivo.",
    )
    ap.add_argument(
        "--ack-sin-t3",
        type=_non_empty_motive,
        metavar="MOTIVO",
        default=None,
        help="solo fase B, completa sin envio T3 y anota causa y motivo.",
    )
    ap.add_argument("--ack-receipt", default=None)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--rehearsal", action="store_true")
    g.add_argument("--apply-phase", choices=["A", "B"])
    g.add_argument("--rollback", action="store_true")
    a = ap.parse_args()
    global MOTOR, W
    MOTOR = Path(a.motor_root).resolve()
    if not MOTOR.is_dir():
        print(f"--motor-root no es un directorio: {MOTOR}")
        return 3
    sys.path.insert(0, str(MOTOR / "scripts"))
    W = importlib.import_module("flight_roster_writer")
    backups_dir = Path(a.backups_dir).resolve()
    real = Path(a.fl_dir)
    try:
        a.approved_by = _validate_approved_by(a.approved_by, real)
        if a.rehearsal or a.apply_phase == "A":
            _require_supervisor_actor(real, a.actor)
    except RotationRejectedError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    backups_dir.mkdir(parents=True, exist_ok=True)
    if a.rehearsal:
        before = {p: sha(real / p) for p in FILES}
        tmp = Path(tempfile.mkdtemp(prefix="rot_v2_"))
        fl = tmp / "fl"
        fl.mkdir()
        for p in FILES:
            shutil.copy2(real / p, fl / p)
        if _journal_path(real).exists():
            shutil.copy2(_journal_path(real), _journal_path(fl))
        bk = backups_dir
        rc, out = guard(fl, a.out_thread)
        print(
            f"ESTADO INICIAL guard acting={a.out_code}: rc",
            rc,
            out[-200:].replace("\n", " | "),
        )
        _validar_paquete_relevo(real, a, abortar_si_falla=False)
        phase_a(fl, a, bk, a.actor)
        rehearsal_journal = _read_journal(fl)
        rehearsal_ack = fl / "diseno" / f"RECIBO_ACK_{a.in_code}.json"
        rehearsal_ack.parent.mkdir(parents=True, exist_ok=True)
        rehearsal_ack.write_text(
            json.dumps(
                {
                    "relevo_id": rehearsal_journal["relevo_id"],
                    "out_code": a.out_code,
                    "out_thread": a.out_thread,
                    "in_code": a.in_code,
                    "in_thread": a.in_thread,
                    "ack_ts": rehearsal_journal["phase_a_ts"],
                    "nonce": f"rehearsal-{a.in_code}",
                    "by": a.actor,
                    "actor_thread": rehearsal_journal["actor_thread"],
                    "actor_code": rehearsal_journal["actor_code"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
            newline="\n",
        )
        print(
            reset_rebind_recipe(
                MOTOR,
                scheduled_task_id=a.scheduled_task_id,
                thread_id=a.in_thread,
                account=a.reset_account,
                cache=a.reset_cache,
            )
        )
        rc, out = guard(fl, a.in_thread)
        print(
            f"TRAS FASE A guard acting={a.in_code}: rc",
            rc,
            out[-300:].replace("\n", " | "),
        )
        rc_old, _ = guard(fl, a.out_thread)
        print(
            f"TRAS FASE A guard acting={a.out_code} (control: debe FALLAR, ya no es la coordinadora): rc",
            rc_old,
        )
        phase_b(fl, a, a.actor)
        rc, out = guard(fl, a.in_thread)
        print(
            f"TRAS FASE B guard acting={a.in_code}: rc",
            rc,
            out[-300:].replace("\n", " | "),
        )
        r = json.loads((fl / "flight_roster.json").read_text(encoding="utf-8"))
        print(
            "roster final: orquestador",
            orchestrator_entry(r["active_roles"])["session_code"],
            orchestrator_entry(r["active_roles"])["estado"],
            "| supervisor",
            r["active_roles"]["supervisor"]["session_code"],
            "| cascada",
            [e["session_code"] for e in r["cadena_contexto"]],
        )
        g2 = load_registry(fl / "session_registry.json")
        print(
            "registro final: orquestador_activo",
            g2["orquestador_activo"],
            "| autoridad intacta:",
            g2["autoridad"]
            == load_registry(real / "session_registry.json")["autoridad"],
            "| cadena_consulta",
            [(e["pos"], e["code"]) for e in g2["cadena_consulta"]["desde_orquestador"]],
        )
        # control negativo: roster rotado pero registro SIN rotar -> el guard debe fallar
        fl2 = tmp / "fl2"
        fl2.mkdir()
        for p in FILES:
            shutil.copy2(real / p, fl2 / p)
        W.write_role_estado(
            fl2 / "flight_roster.json",
            "orquestador",
            "PENDIENTE_ACK",
            changes_log_path=fl2 / "roster_changes.jsonl",
            actor=a.actor,
            reason="control",
        )
        r1 = W._read_roster(fl2 / "flight_roster.json")
        n2 = copy.deepcopy(r1)
        orchestrator_entry(n2["active_roles"]).update(
            {
                "threadId": a.in_thread,
                "session_code": a.in_code,
                "predecessor_threadId": a.out_thread,
                "version": orchestrator_entry(r1["active_roles"])["version"] + 1,
            }
        )
        W._atomic_write_json(fl2 / "flight_roster.json", n2)
        rc2, out2 = guard(fl2, a.in_thread)
        print(
            "CONTROL NEGATIVO (roster rotado, registro NO): rc",
            rc2,
            "(debe ser 1)",
            out2[-300:].replace("\n", " | "),
        )
        after = {p: sha(real / p) for p in FILES}
        print("FICHEROS REALES INTACTOS:", before == after, after)
        print("tmp", tmp)
        return
    if a.in_thread == REHEARSAL_IN_THREAD:
        sys.exit(
            "--in-thread es el marcador de ensayo: pasa el threadId real de la entrante"
        )
    if a.apply_phase == "A":
        if not _validar_paquete_relevo(real, a, abortar_si_falla=True):
            return 1
        phase_a(real, a, backups_dir, a.actor)
        print(f"FASE A aplicada; guard acting={a.in_code}:", guard(real, a.in_thread))
        print(
            reset_rebind_recipe(
                MOTOR,
                scheduled_task_id=a.scheduled_task_id,
                thread_id=a.in_thread,
                account=a.reset_account,
                cache=a.reset_cache,
            )
        )
    elif a.apply_phase == "B":
        try:
            t3_note = _t3_ack_note(real, a)
        except RotationRejectedError as exc:
            print(str(exc), file=sys.stderr)
            return 3
        phase_b(real, a, a.actor, t3_note=t3_note)
        print(f"FASE B aplicada; guard acting={a.in_code}:", guard(real, a.in_thread))
        print(
            reset_rebind_recipe(
                MOTOR,
                scheduled_task_id=a.scheduled_task_id,
                thread_id=a.in_thread,
                account=a.reset_account,
                cache=a.reset_cache,
            )
        )
    else:
        rollback(real, a, a.actor)
        print(
            f"ROLLBACK aplicado; guard acting={a.out_code}:", guard(real, a.out_thread)
        )


if __name__ == "__main__":
    raise SystemExit(main())
