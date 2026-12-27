#!/usr/bin/env python3
"""Detect coordinator inactivity after a measured rotation.

Before: the heartbeat supplies explicit flight, operations, and backlog paths.
During: read the roster and registry, evaluate the seven-minute post-ACK
    window, and use the shared alert ledger for one post-relevo key.
After: return 0 when clean or unevaluated, 1 when a condition is active, and
    2 when an input or alert operation cannot be measured safely.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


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


ACK_RE = re.compile(r"ACTIVA\s*\(ACK medido\s+(?P<ts>[^)]+)\)")
STATE_NAME = "post_relevo_state.json"
_CO_CURRENT_STATUS_PREFIXES = ("ACTIVA", "SUPERVISORA", "FALLIDA", "ENTREGADO")
_CO_SETTLED_STATUS_MARKERS = (
    "ASENTADA",
    "SETTLED",
    "CASCADA ASENTADA",
)
_SUPERVISORA_ORDER_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_LATIDO_DATE_RE = re.compile(r"_(\d{8})\.md$")
_LATIDO_VERSION_RE = re.compile(r"_v(\d+(?:\.\d+)*)(?:_|\.md$)")


def _supervisora_identity(sessions):
    """Index sessions by code and thread identity.

    Before: ``sessions`` is the decoded registry session list.
    During: retain dictionary rows addressable by ``code`` or ``threadId``.
    After: return the identity map used for supervisor ownership resolution.
    """
    identity = {}
    for session in sessions:
        if not isinstance(session, dict):
            continue
        for key in ("code", "threadId"):
            value = session.get(key)
            if isinstance(value, str) and value:
                identity[value] = session
    return identity


def _has_supervisora_order(session):
    """Return whether a session carries its own valid supervisor order UUID.

    Before: ``session`` may contain cell assignment data.
    During: read exactly ``celda_asignacion.orden.messageId`` and validate its shape.
    After: return a boolean without accepting inherited or alternate order fields.
    """
    try:
        message_id = session["celda_asignacion"]["orden"]["messageId"]
    except (KeyError, TypeError):
        return False
    return isinstance(message_id, str) and bool(
        _SUPERVISORA_ORDER_UUID_RE.fullmatch(message_id)
    )


def _has_supervisora_marker(session):
    """Return whether a row carries its exact supervisor-post note marker.

    Before: ``session`` may have any JSON-compatible value in ``nota`` or
        ``reporta_a``.
    During: split a textual note into trimmed pipe-delimited segments and
        compare one segment with the row's literal ``reporta_a`` value.
    After: return false for malformed or non-textual marker data.
    """
    reporta_a = session.get("reporta_a")
    nota = session.get("nota")
    if not isinstance(reporta_a, str) or not reporta_a:
        return False
    if not isinstance(nota, str):
        return False
    marker = f"puesto_supervisora:{reporta_a}"
    return any(segment.strip() == marker for segment in nota.split("|"))


def _is_supervisora_puesto(session, identity):
    """Return whether an IM/TR row belongs to the ordered supervisor post.

    Before: ``session`` is an IM/TR registry row and ``identity`` resolves ids.
    During: require a supervisor parent, the row's own valid order marker, and
        its exact written supervisor-post note marker.
    After: return true only for an explicitly marked, ordered supervisor-owned row.
    """
    if session.get("role") not in ("implantacion", "triaje"):
        return False
    parent = identity.get(session.get("reporta_a"))
    return (
        isinstance(parent, dict)
        and parent.get("role") == "supervisora"
        and _has_supervisora_order(session)
        and _has_supervisora_marker(session)
    )


def _puesto_sin_trasladar(rows, identity, roster, is_activa):
    """Return live supervisor-post rows whose parent is not current.

    Before: ``rows`` are registry rows, ``identity`` resolves codes and threads,
        ``roster`` contains the active supervisor, and ``is_activa`` is the
        canonical activity predicate.
    During: select marked IM/TR rows and compare their resolved parent code with
        ``active_roles.supervisor.session_code``; a missing supervisor claims all.
    After: return the selected row codes in deterministic order without mutation.
    """
    active_roles = roster.get("active_roles") if isinstance(roster, dict) else None
    supervisor = (
        active_roles.get("supervisor") if isinstance(active_roles, dict) else None
    )
    supervisor_code = (
        supervisor.get("session_code") if isinstance(supervisor, dict) else None
    )
    if not isinstance(supervisor_code, str) or not supervisor_code.strip():
        supervisor_code = None
    result = []
    for row in rows:
        if not isinstance(row, dict) or not (
            is_activa(row.get("status")) or row.get("status") == "PAUSADA"
        ):
            continue
        if not _is_supervisora_puesto(row, identity):
            continue
        code = row.get("code")
        if not isinstance(code, str) or not code:
            continue
        parent = identity.get(row.get("reporta_a"))
        if supervisor_code is None or (
            not isinstance(parent, dict) or parent.get("code") != supervisor_code
        ):
            result.append(code)
    return sorted(result)


@dataclass(frozen=True)
class CheckResult:
    """The observable result of one detector tick."""

    rc: int
    message: str
    reasons: tuple[str, ...] = ()


def _load_json(path: Path) -> dict:
    """Read one JSON object from an explicit flight path.

    Before: path identifies a required roster or registry file.
    During: decode UTF-8 JSON and validate the top-level object.
    After: return the object or raise a measurement error.
    """
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON object required: {path.name}")
    return value


def _parse_ts(value: object) -> datetime | None:
    """Parse an ISO timestamp while accepting a trailing Z.

    Before: value is a registry timestamp candidate.
    During: normalize UTC notation and parse an aware datetime.
    After: return a datetime or None for a missing or invalid marker.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _session(registry: dict, code: str) -> dict | None:
    """Find one registry session by its stable code."""
    for item in registry.get("sessions", []):
        if isinstance(item, dict) and item.get("code") == code:
            return item
    return None


def _active_marker(session: dict) -> tuple[datetime | None, datetime | None]:
    """Read the explicit deadline or derive it from the measured ACK marker.

    Before: session is the incoming coordinator registry row.
    During: prefer phase-B fields and fall back to ``ACK medido`` history.
    After: return ``(active_ts, deadline)``; both are None when unmeasurable.
    """
    deadline = _parse_ts(session.get("post_relevo_plazo"))
    active = _parse_ts(session.get("activo_ts"))
    if deadline is not None:
        return active or deadline - timedelta(minutes=7), deadline
    match = ACK_RE.search(str(session.get("status", "")))
    ack = _parse_ts(match.group("ts")) if match else None
    return (ack, ack + timedelta(minutes=7)) if ack else (None, None)


def _load_sibling(name: str):
    """Load a read-only sibling flight module by path."""
    path = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(name[:-3], path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _post_relevo_latido_check(  # noqa: C901 - selector and rc mapping are one contract
    flight_dir: Path, incoming: str
) -> tuple[str, str] | None:
    """Check the active coordinator heartbeat against the canonical template.

    Before: ``flight_dir`` identifies one flight and ``incoming`` is the active
        coordinator code.
    During: select one unambiguous coordinator heartbeat from ``diseno/`` and
        invoke the real parity checker without flight-selection environment
        overrides.
    After: return no result for a conforming heartbeat or an urgent suffix and
        bounded detail for missing, non-conforming, or unreadable input.
    """
    try:
        design_dir = flight_dir / "diseno"
        if not design_dir.is_dir():
            return None
        prefix = f"LATIDO_{incoming}_v"
        candidates = sorted(
            path
            for path in design_dir.iterdir()
            if path.is_file()
            and path.name.startswith(prefix)
            and "_sup_" not in path.name
            and "_supervisora_" not in path.name
        )
        if not candidates:
            return (
                "latido-sin-fichero",
                f"no existe un latido de coordinadora con prefijo {prefix} en {design_dir}",
            )

        parsed: list[tuple[Path, str | None, tuple[int, ...]]] = []
        for candidate in candidates:
            version_match = _LATIDO_VERSION_RE.search(candidate.name)
            if version_match is None:
                return (
                    "latido-paridad-ilegible",
                    f"version no parseable en candidatos: {candidate.name}",
                )
            date_match = _LATIDO_DATE_RE.search(candidate.name)
            parsed.append(
                (
                    candidate,
                    date_match.group(1) if date_match else None,
                    tuple(int(part) for part in version_match.group(1).split(".")),
                )
            )
        if len(parsed) > 1 and any(date is None for _, date, _ in parsed):
            names = ", ".join(path.name for path, _, _ in parsed)
            return (
                "latido-paridad-ilegible",
                f"candidatos indistinguibles por fecha: {names}",
            )
        ordered = sorted(
            parsed,
            key=lambda item: (item[1] or "", item[2]),
            reverse=True,
        )
        if len(ordered) > 1 and (
            ordered[0][1] == ordered[1][1] and ordered[0][2] == ordered[1][2]
        ):
            names = ", ".join(path.name for path, _, _ in ordered)
            return (
                "latido-paridad-ilegible",
                f"candidatos ambiguos con misma fecha y version: {names}",
            )
        winner = ordered[0][0].resolve()
        checker_path = (
            Path(__file__).with_name("check_latido_alert_wiring.py").resolve()
        )
        env = os.environ.copy()
        env.pop("FLIGHT_ROSTER_PATH", None)
        env.pop("FLIGHT_LATIDO_FILES", None)
        result = subprocess.run(  # noqa: S603 - executable and checker path are fixed
            [
                sys.executable,
                str(checker_path),
                "--parity",
                "--latido-file",
                f"coordinadora={winner}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
        detail = (result.stdout or "") + (result.stderr or "")
        detail = detail.strip() or "checker de paridad sin salida"
        if len(detail) > 4000:
            detail = detail[:4000] + "..."
        if result.returncode == 0:
            return None
        if result.returncode == 1:
            return "latido-sin-paridad", detail
        if result.returncode == 2:
            return "latido-paridad-ilegible", detail
        return (
            "latido-paridad-ilegible",
            f"checker devolvio rc {result.returncode}: {detail}",
        )
    except Exception as exc:
        return (
            "latido-paridad-ilegible",
            f"fallo del checker de paridad: {type(exc).__name__}: {exc}",
        )


def _alert(
    key: str,
    message: str,
    ops_dir: Path,
    session_code: str,
    *,
    level: str = "URGENTE",
    dry: bool = False,
) -> int:
    """Emit one alert through comms_alert and preserve its ledger contract.

    Before: ops_dir is the explicit heartbeat operations directory and ``dry``
        selects whether the shared event may display a toast.
    During: configure the shared alert module and emit an URGENTE event with
        the requested dry-run mode.
    After: return the shared rc, translating unexpected errors to rc 2.
    """
    try:
        alerts = _load_sibling("comms_alert.py")
        alerts.configure(str(ops_dir))
        return alerts.event(
            key,
            level,
            "Post-relevo",
            message,
            False,
            dry,
            owner="post_relevo",
            session_code=session_code,
        )
    except (OSError, ValueError, ImportError, AttributeError) as exc:
        print(f"post-relevo alerta rota: {exc}")
        return 2


def _resolve(key: str, ops_dir: Path) -> int:
    """Resolve one shared alert key and record the resolution in the ledger.

    Before: the shared comms alert state contains the detector key.
    During: call only public comms_alert APIs and append a nine-field resolution row.
    After: return the shared resolution rc; no private comms implementation is used.
    """
    try:
        alerts = _load_sibling("comms_alert.py")
        alerts.configure(str(ops_dir))
        rc = alerts.resolve(key)
        if rc == 0:
            alerts.ledger_append(
                {
                    "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "by": "post_relevo",
                    "a": key,
                    "modo": "heartbeat",
                    "resultado": "RESOLVED",
                    "error": "",
                    "providerInstanceId": "",
                    "mensaje_id": f"post_relevo:{uuid.uuid4()}",
                    "nota": "post-relevo condition resolved",
                }
            )
        return rc
    except (OSError, ValueError, ImportError, AttributeError) as exc:
        print(f"post-relevo resolucion rota: {exc}")
        return 2


def _traspaso_level(key: str, ops_dir: Path, now: float | None = None) -> str:
    """Calcula AVISO/URGENTE para una alerta compuesta de traspaso.

    Before: ``key`` es una clave ``*-traspaso-pendiente``,
        ``*-traspaso-sin-aviso`` o ``*-puesto-sin-trasladar``.
    During: consulta el estado compartido; ACK conserva AVISO y una alerta no ACKED
        escala exactamente al cumplir 900 segundos.
    After: devuelve ``AVISO`` para nacimiento, ACK o edad menor de 900; ``URGENTE``
        para edad igual o superior a 900.
    """
    try:
        alerts = _load_sibling("comms_alert.py")
        alerts.configure(str(ops_dir))
        status = alerts.traspaso_estado(key, now=now)
    except (OSError, ValueError, ImportError, AttributeError):
        return "AVISO"
    if status["acked"] or status["age"] is None or status["age"] < 900:
        return "AVISO"
    return "URGENTE"


def _read_state(path: Path) -> dict:
    """Read or initialize the detector-owned state file."""
    if not path.exists():
        return {"active": []}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("active", []), list):
        raise ValueError("post_relevo_state.json invalido")
    return value


def _write_state(path: Path, state: dict) -> None:
    """Persist detector state safely inside the explicit operations path."""
    data = (json.dumps(state, indent=2) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(
        prefix=f"{path.stem}-", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _relevo_outside_package(flight_dir: Path, ops_dir: Path) -> tuple[str, bool] | None:
    """Measure whether the current relevo has a package-step identity.

    Before: ``ops_dir`` may contain the package step journal and ``flight_dir``
        may contain the rotation journal and change ledger.
    During: only when ``relevo_pasos.jsonl`` exists, read the current journal
        and the matching ``actor_identity`` change record.
    After: return ``(relevo_id, True)`` when the identity is absent or blank,
        ``(relevo_id, False)`` when it has a value, or ``None`` when the package
        step ledger does not exist; malformed required files raise ``ValueError``.
    """
    if not (ops_dir / "relevo_pasos.jsonl").exists():
        return None
    journal_path = flight_dir / "relevo_journal.json"
    try:
        journal = _load_json(journal_path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"relevo_journal.json ilegible: {journal_path}") from exc
    relevo_id = journal.get("relevo_id")
    if not isinstance(relevo_id, str) or not relevo_id.strip():
        raise ValueError("relevo_journal.json sin relevo_id")
    changes_path = flight_dir / "roster_changes.jsonl"
    try:
        lines = changes_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"registro de cambios ilegible: {changes_path}") from exc
    matching = None
    for line_number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"registro de cambios ilegible en linea {line_number}"
            ) from exc
        if not isinstance(row, dict):
            raise ValueError(f"registro de cambios ilegible en linea {line_number}")
        if row.get("change") == "actor_identity" and row.get("relevo_id") == relevo_id:
            matching = row
    paso_id = matching.get("paso_id") if matching is not None else None
    return relevo_id, not (isinstance(paso_id, str) and paso_id.strip())


def _created_after(
    sessions: list[dict],
    active: datetime,
    incoming: str,
    changes_path: Path | None = None,
) -> int:
    """Count IM/TR capacity created or transferred after the active marker.

    Before: ``sessions`` contains registry rows, ``active`` is the measured
        incoming activation time, and ``incoming`` is its CO code.
    During: count post-active starts and rows whose transfer audit appears in
        the flight registry-change ledger, always requiring ``reporta_a`` to be
        the incoming coordinator.
    After: return a count without mutating any input; inherited transferred
        rows count as capacity even when their ``started`` timestamp is older.
    """
    transferred = _transferred_codes_from_registry_changes(
        changes_path or Path(__file__).with_name("registry_changes.jsonl")
    )
    identity = _supervisora_identity(sessions)
    count = 0
    for item in sessions:
        if item.get("role") not in ("implantacion", "triaje"):
            continue
        if _is_supervisora_puesto(item, identity):
            continue
        if item.get("reporta_a") != incoming:
            continue
        started = _parse_ts(item.get("started"))
        if (started is not None and started > active) or (
            item.get("code") in transferred
        ):
            count += 1
    return count


def _transferred_codes_from_registry_changes(path: Path) -> set[str]:
    """Read transferred codes from the flight registry-change ledger.

    Before: ``path`` is the explicit ``registry_changes.jsonl`` route for a
        flight, which may be absent on a pre-transfer heartbeat.
    During: decode ``traspaso`` rows and extract the stable ``code=...`` token
        written by ``registry_ops.py``; malformed rows fail closed.
    After: return the set of transferred session codes without writing.
    """
    return {code for code, _detail in _traspaso_rows_from_registry_changes(path)}


def _traspaso_rows_from_registry_changes(path: Path) -> list[tuple[str, str]]:
    """Read valid transfer rows from the flight registry-change ledger.

    Before: ``path`` is the explicit ``registry_changes.jsonl`` route for a
        flight, which may be absent on a pre-transfer heartbeat.
    During: decode ``traspaso`` rows and extract the stable ``code=...`` token
        written by ``registry_ops.py``; malformed rows fail closed.
    After: return code/detail pairs in file order without writing.
    """
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"registry_changes ilegible: {path}") from exc
    result = []
    for line_number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"registry_changes ilegible en linea {line_number}"
            ) from exc
        if not isinstance(row, dict):
            raise ValueError(f"registry_changes ilegible en linea {line_number}")
        if row.get("change") != "traspaso":
            continue
        code = row.get("code")
        detail = str(row.get("detail", ""))
        match = re.search(r"(?:^|\s)code=([^\s]+)", detail)
        code = code or (match.group(1) if match else None)
        if isinstance(code, str) and code.strip():
            result.append((code.strip(), detail))
    return result


def _exempt_codes_from_registry_changes(path: Path, incoming: str) -> set[str]:
    """Read transfer sessions exempted for the current incoming coordinator.

    Before: ``path`` is the flight registry-change ledger and ``incoming`` is
        the active coordinator code.
    During: keep the last transfer detail for each code, then require whole
        ``mensaje_id`` and ``aviso=EXENTO`` words for that incoming coordinator.
    After: return the exempt session codes without mutating any input.
    """
    latest = {
        code: detail for code, detail in _traspaso_rows_from_registry_changes(path)
    }
    return {
        code
        for code, detail in latest.items()
        if f"mensaje_id=traspaso-{code}-{incoming}" in detail.split()
        and "aviso=EXENTO" in detail.split()
    }


def _outgoing_code(registry: dict, incoming: dict, roster: dict) -> str | None:
    """Resolve the outgoing coordinator by incoming supersession identity.

    Before: the registry has the incoming row and the roster has active roles.
    During: prefer the rotator's ``supersedes`` CO code, then resolve the
        outgoing code through ``predecessor_threadId`` and registry identities.
    After: return a CO code or ``None`` when the handoff relation is not
        measurable; never infer it from a title.
    """
    supersedes = incoming.get("supersedes")
    if isinstance(supersedes, str) and supersedes.startswith("CO-"):
        return supersedes
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, dict):
        return None
    try:
        orchestrator = orchestrator_entry(active_roles)
    except RosterRoleKeyError:
        return None
    predecessor = orchestrator.get("predecessor_threadId")
    if not isinstance(predecessor, str) or not predecessor.strip():
        return None
    for item in registry.get("sessions", []):
        if item.get("threadId") == predecessor and str(item.get("code", "")).startswith(
            "CO-"
        ):
            return item["code"]
    return None


def _read_comms_ledger(path: Path) -> list[dict]:
    """Read the send ledger used to verify transfer notices.

    Before: ``path`` is a flight or operations-directory communications ledger.
    During: parse every non-empty JSON line and reject malformed content.
    After: return rows in append order or raise a measurement error; no file
        is created when the ledger is absent.
    """
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"comms ledger ilegible: {path}") from exc
    rows = []
    for line_number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"comms ledger ilegible en linea {line_number}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"comms ledger ilegible en linea {line_number}")
        rows.append(row)
    return rows


def _apta_unclaimed(backlog: Path, registry_path: Path) -> bool:
    """Return whether cola_apta exposes an eligible unbriefed ticket."""
    checker = _load_sibling("cola_apta.py")
    decisions = checker.cola_apta(backlog, registry_path, backlog.parent)
    return any(item.get("apta") and not item.get("tiene_brief") for item in decisions)


def _co_outside_triad(  # noqa: C901 - triad/status classification mirrors contract clauses
    sessions: list[dict],
    roles: object,
    cadena_contexto: object = None,
    settled=None,
) -> list[str]:
    """Return current coordinator rows whose identity is outside the active triad.

    Before: ``sessions`` is the validated registry list and ``roles`` is the roster
        active-role mapping.
    During: collect session-code and thread-id identities from all active roles,
        add the readable context head when no explicit ancestor exists, then
        select current CO rows whose T3 thread is not settled.
    After: return deterministic coordinator codes without mutating either input.
    """

    def is_current_status(value: object) -> bool:
        """Classify only explicitly current CO status vocabulary."""
        status = str(value or "").strip().upper()
        if not status or any(marker in status for marker in _CO_SETTLED_STATUS_MARKERS):
            return False
        return status.startswith(_CO_CURRENT_STATUS_PREFIXES) or (
            "CASCADA DE CONTEXTO" in status
        )

    triad = set()
    if isinstance(roles, dict):
        for role in roles.values():
            if isinstance(role, dict):
                for field in ("session_code", "threadId"):
                    value = role.get(field)
                    if isinstance(value, str) and value.strip():
                        triad.add(value)
        if "ancestro_directo" in roles:
            ancestor = roles["ancestro_directo"]
            if (
                not isinstance(ancestor, dict)
                or not isinstance(ancestor.get("threadId"), str)
                or not ancestor["threadId"].strip()
                or not isinstance(ancestor.get("session_code"), str)
                or not ancestor["session_code"].strip()
            ):
                raise ValueError("roster no medido")
        elif cadena_contexto not in (None, []):
            if not isinstance(cadena_contexto, list) or not cadena_contexto:
                raise ValueError("roster no medido")
            ancestor = cadena_contexto[0]
            if (
                not isinstance(ancestor, dict)
                or not isinstance(ancestor.get("threadId"), str)
                or not ancestor["threadId"].strip()
                or not isinstance(ancestor.get("session_code"), str)
                or not ancestor["session_code"].strip()
            ):
                raise ValueError("roster no medido")
            triad.update(
                {
                    ancestor["threadId"].strip(),
                    ancestor["session_code"].strip(),
                }
            )
    if settled is None:
        raise ValueError("store T3 no medido")
    candidates = []
    for session in sessions:
        code = session.get("code")
        if not isinstance(code, str) or not code.startswith("CO-"):
            continue
        if not is_current_status(session.get("status")):
            continue
        if code in triad or session.get("threadId") in triad:
            continue
        if settled(session.get("threadId")):
            continue
        candidates.append(code)
    return sorted(set(candidates))


def _reproduction_command(
    flight_dir: Path,
    ops_dir: Path,
    backlog: Path,
    observed: datetime,
    store: Path,
) -> str:
    """Build the literal command needed to reproduce an alerting tick."""
    return (
        "python scripts/flight/post_relevo_check.py"
        f" --flight-dir {flight_dir} --ops-dir {ops_dir} --backlog {backlog}"
        f" --store {store}"
        f" --now {observed.isoformat()}"
    )


def evaluate(  # noqa: C901 - detector branches mirror contract clauses
    flight_dir: Path,
    ops_dir: Path,
    backlog: Path,
    *,
    now: str | None = None,
    store: Path | None = None,
    alert_dry_run: bool = False,
) -> CheckResult:
    """Evaluate one post-rotation heartbeat using only explicit input routes.

    Before: all three paths are supplied by the heartbeat and are readable.
    During: evaluate the deadline, read T3 settlement state, and measure the
        live IM count, created/traspasado capacity, drainage, transfer notices,
        supervisor-post residue, APTA, and P24. ``alert_dry_run`` is forwarded
        to every event.
    After: update detector state and return a stable rc/message result.
    """
    try:
        roster = _load_json(flight_dir / "flight_roster.json")
        registry_path = flight_dir / "session_registry.json"
        registry = _load_json(registry_path)
        sessions = registry.get("sessions")
        if not isinstance(sessions, list) or not all(
            isinstance(item, dict) for item in sessions
        ):
            raise ValueError("registry sessions ilegible")
        identity = _supervisora_identity(sessions)
        incoming_entry = orchestrator_entry(roster["active_roles"])
        if (
            not isinstance(incoming_entry, dict)
            or not isinstance(incoming_entry.get("session_code"), str)
            or not incoming_entry["session_code"].strip()
        ):
            raise ValueError("coordinadora ausente en active_roles")
        incoming = incoming_entry["session_code"]
        session = _session(registry, incoming)
        if session is None:
            raise ValueError(f"entrante ausente: {incoming}")
        active, deadline = _active_marker(session)
        if active is None or deadline is None:
            return CheckResult(0, "NO EVALUADO: no hay activo_ts ni ACK medido")
        observed = _parse_ts(now) if now is not None else datetime.now().astimezone()
        if observed is None:
            raise ValueError("--now invalido")
        key = f"post-relevo-{incoming}"
        state_path = ops_dir / STATE_NAME
        state = _read_state(state_path)
        active_keys = set(state.get("active", []))
        if observed < deadline:
            return CheckResult(
                0, f"NO EVALUADO: plazo activo hasta {deadline.isoformat()}"
            )
        store_path = Path(
            store
            if store is not None
            else os.environ.get(
                "T3_STATE_DB", Path.home() / ".t3" / "userdata" / "statev2.sqlite"
            )
        )
        checker = _load_sibling("check_cell_conformance.py")
        connection = None
        try:
            connection, _, settled = checker._store_lookup(store_path)
        except Exception as exc:
            return CheckResult(2, f"ERROR: store T3 no medido: {exc}")
        latido_result = _post_relevo_latido_check(flight_dir, incoming)
        live_ims = sum(
            item.get("role") == "implantacion" and checker.is_activa(item.get("status"))
            for item in sessions
        )
        changes_path = flight_dir / "registry_changes.jsonl"
        created = _created_after(sessions, active, incoming, changes_path)
        reasons = []
        if live_ims < 2:
            reasons.append(f"menos de 2 IM vivos ({live_ims})")
        if created == 0:
            reasons.append("sin IM/TR creados tras el ACTIVO con reporta_a")
        outgoing = _outgoing_code(registry, session, roster)
        urgent_items = []
        relevo_fuera = _relevo_outside_package(flight_dir, ops_dir)
        relevo_fuera_id = None
        if relevo_fuera is not None:
            relevo_fuera_id, missing_paso_id = relevo_fuera
            relevo_fuera_key = f"{key}-relevo-fuera-de-guion"
            if (
                missing_paso_id
                and state.get("relevo_fuera_de_guion") != relevo_fuera_id
            ):
                urgent_items.append(
                    (
                        relevo_fuera_key,
                        "relevo-fuera-de-guion: "
                        f"relevo_id={relevo_fuera_id}; falta paso_id",
                    )
                )
        if latido_result is not None:
            suffix, detail = latido_result
            urgent_items.append((f"{key}-{suffix}", f"{suffix}: {detail}"))
        transferred_codes = _transferred_codes_from_registry_changes(changes_path)
        exempt_codes: list[str] = []
        exempt_code_set = _exempt_codes_from_registry_changes(changes_path, incoming)
        if outgoing is not None:
            outgoing_session = _session(registry, outgoing)
            outgoing_thread = (
                outgoing_session.get("threadId")
                if outgoing_session is not None
                else None
            )
            if isinstance(outgoing_thread, str) and settled(outgoing_thread):
                drainage = _load_sibling("drenaje_saliente.py").evaluate(
                    outgoing,
                    ops_dir / "comms_ledger.jsonl",
                    store_path,
                    registry_path,
                    now=active.isoformat(),
                )
                if drainage.rc == 1:
                    urgent_items.append(
                        (
                            f"{key}-asiento-sin-drenar",
                            "asiento-sin-drenar: " + drainage.message,
                        )
                    )
                elif drainage.rc == 2:
                    return CheckResult(2, "ERROR: drenaje saliente no medible")
            pending = [
                item.get("code")
                for item in sessions
                if item.get("role") in ("implantacion", "triaje")
                and checker.is_activa(item.get("status"))
                and item.get("reporta_a") == outgoing
                and not _is_supervisora_puesto(item, identity)
            ]
            if pending:
                urgent_items.append(
                    (
                        f"{key}-traspaso-pendiente",
                        "traspaso-pendiente: IM/TR vivos en la saliente "
                        + ", ".join(sorted(str(code) for code in pending))
                        + "; si alguna es del puesto de la supervisora, anota "
                        + f"puesto_supervisora:{outgoing} con registry_ops.py nota --append",
                    )
                )
            flight_ledger_path = flight_dir / "comms_ledger.jsonl"
            ops_ledger_path = ops_dir / "comms_ledger.jsonl"
            notice_rows = _read_comms_ledger(flight_ledger_path)
            if flight_ledger_path.resolve() != ops_ledger_path.resolve():
                notice_rows.extend(_read_comms_ledger(ops_ledger_path))
            missing_notices = []
            for item in sessions:
                code = item.get("code")
                if (
                    code not in transferred_codes
                    or item.get("role") not in ("implantacion", "triaje")
                    or item.get("reporta_a") != incoming
                ):
                    continue
                if code in exempt_code_set:
                    exempt_codes.append(str(code))
                    continue
                message_id = f"traspaso-{code}-{incoming}"
                if not any(
                    row.get("resultado") == "enviado"
                    and row.get("mensaje_id") == message_id
                    and row.get("a") == item.get("threadId")
                    for row in notice_rows
                ):
                    missing_notices.append(str(code))
            if missing_notices:
                urgent_items.append(
                    (
                        f"{key}-traspaso-sin-aviso",
                        "traspaso-sin-aviso: " + ", ".join(sorted(missing_notices)),
                    )
                )
        puesto_sin_trasladar = _puesto_sin_trasladar(
            sessions, identity, roster, checker.is_activa
        )
        if puesto_sin_trasladar:
            urgent_items.append(
                (
                    f"{key}-puesto-sin-trasladar",
                    "puesto-sin-trasladar: IM/TR vivos del puesto de la supervisora "
                    "cuyo padre no es la vigente " + ", ".join(puesto_sin_trasladar),
                )
            )
        if _apta_unclaimed(backlog, registry_path):
            reasons.append("ficha APTA sin brief")
        try:
            co_candidates = _co_outside_triad(
                sessions,
                roster.get("active_roles"),
                roster.get("cadena_contexto"),
                settled,
            )
        except ValueError:
            raise
        except Exception as exc:
            return CheckResult(2, f"ERROR: store T3 no medido: {exc}")
        finally:
            if connection is not None:
                connection.close()
        if co_candidates:
            reasons.append(
                "CO asentable fuera de la terna: " + ", ".join(co_candidates)
            )
        p24_key = f"{key}-p24"
        alert_items = []
        base_reasons = [
            reason
            for reason in reasons
            if not reason.startswith("CO asentable fuera de la terna:")
        ]
        reasons.extend(reason for _, reason in urgent_items)
        if base_reasons:
            alert_items.append((key, "; ".join(base_reasons)))
        alert_items.extend(
            [(p24_key, "CO asentable fuera de la terna: " + ", ".join(co_candidates))]
            if co_candidates
            else []
        )
        alert_items.extend(urgent_items)
        live_keys = {item_key for item_key, _ in alert_items}
        owned_urgent_keys = {
            f"{key}-asiento-sin-drenar",
            f"{key}-traspaso-pendiente",
            f"{key}-traspaso-sin-aviso",
            f"{key}-latido-sin-paridad",
            f"{key}-latido-sin-fichero",
            f"{key}-latido-paridad-ilegible",
            f"{key}-relevo-fuera-de-guion",
            f"{key}-puesto-sin-trasladar",
        }
        owned_keys = {
            item_key
            for item_key in active_keys
            if item_key in (key, p24_key)
            or item_key.startswith(f"{p24_key}-")
            or item_key in owned_urgent_keys
        }
        for stale_key in sorted(owned_keys - live_keys):
            rc = _resolve(stale_key, ops_dir)
            if rc not in (0, 10):
                return CheckResult(2, "ERROR: no se pudo resolver alerta")
            active_keys.discard(stale_key)
        if not alert_items:
            state["active"] = sorted(active_keys)
            if owned_keys:
                _write_state(state_path, state)
            exempt_suffix = (
                "; exentas de aviso: " + ", ".join(sorted(exempt_codes))
                if exempt_codes
                else ""
            )
            return CheckResult(0, "OK: relevo atendido" + exempt_suffix)
        command = _reproduction_command(
            flight_dir, ops_dir, backlog, observed, store_path
        )
        for alert_key, alert_reason in alert_items:
            message = f"{incoming}: {alert_reason}"
            # URGENTE interrumpe al usuario; la limpieza de CO (p24) no le pide nada.
            if alert_key in (key, p24_key):
                level = "AVISO"
            elif alert_key.endswith(
                ("-traspaso-pendiente", "-traspaso-sin-aviso", "-puesto-sin-trasladar")
            ):
                level = _traspaso_level(alert_key, ops_dir, observed.timestamp())
            else:
                level = "URGENTE"
            if alert_dry_run:
                rc = _alert(
                    alert_key,
                    message,
                    ops_dir,
                    incoming,
                    level=level,
                    dry=True,
                )
            else:
                rc = _alert(alert_key, message, ops_dir, incoming, level=level)
            if rc not in (0, 10):
                return CheckResult(
                    2,
                    f"ERROR: {alert_key}; {message}; comando: {command}",
                    tuple(reasons),
                )
            if (
                alert_key == f"{key}-relevo-fuera-de-guion"
                and rc == 0
                and not alert_dry_run
            ):
                state["relevo_fuera_de_guion"] = relevo_fuera_id
            active_keys.add(alert_key)
        state["active"] = sorted(active_keys)
        _write_state(state_path, state)
        messages = " | ".join(
            f"{incoming}: {alert_reason}" for _, alert_reason in alert_items
        )
        exempt_suffix = (
            "; exentas de aviso: " + ", ".join(sorted(exempt_codes))
            if exempt_codes
            else ""
        )
        return CheckResult(
            1,
            f"{key}; "
            + "; ".join(reasons)
            + f"; {messages}{exempt_suffix}; comando: {command}",
            tuple(reasons),
        )
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        ImportError,
        AttributeError,
    ) as exc:
        return CheckResult(2, f"ERROR: post-relevo no medible: {exc}")


def main(argv=None) -> int:
    """Run the explicit three-route command-line detector.

    Before: the heartbeat passes flight, operations, and backlog paths.
    During: evaluate once and print the stable result message.
    After: return the detector rc, resolving an optional ``--store`` first and
        otherwise using ``T3_STATE_DB`` or the default T3 statev2 path.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--flight-dir", required=True)
    parser.add_argument("--ops-dir", required=True)
    parser.add_argument("--backlog", required=True)
    parser.add_argument("--now", help="test clock hook; heartbeat omits it")
    parser.add_argument("--store", help="optional read-only T3 state store")
    parser.add_argument(
        "--alert-dry-run",
        action="store_true",
        help="forward dry=True to every comms_alert event",
    )
    args = parser.parse_args(argv)
    result = evaluate(
        Path(args.flight_dir),
        Path(args.ops_dir),
        Path(args.backlog),
        now=args.now,
        store=Path(args.store) if args.store else None,
        alert_dry_run=args.alert_dry_run,
    )
    print(result.message)
    return result.rc


if __name__ == "__main__":
    raise SystemExit(main())
