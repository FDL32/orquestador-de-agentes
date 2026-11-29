#!/usr/bin/env python3
"""Measure outgoing coordinator drainage without mutating flight state.

Before: the caller supplies copies or explicit paths for the send ledger, T3
    state store, and session registry, plus an optional measurement timestamp.
During: read the ledger append-only, open T3 with the canonical read-only
    ``mode=ro``/``query_only`` pattern, and query user messages by registry
    thread IDs and ``senderThreadId`` rather than thread titles.
After: return rc 0 only for ``DRENADA``, rc 1 with explicit blocking reasons
    for ``NO_DRENADA``, and rc 2 whenever a source cannot be measured safely.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


RC_DRENADA = 0
RC_NO_DRENADA = 1
RC_ERROR = 2
MINIMUM_QUIET = timedelta(minutes=30)
_STORE_READER = None


class DrainageError(Exception):
    """A source or measurement cannot support a safe drainage verdict."""


@dataclass(frozen=True)
class DrainageResult:
    """Stable result of one read-only drainage measurement."""

    rc: int
    message: str


def _load_store_reader():
    """Load the canonical T3 read-only store opener from its sibling module.

    Before: ``verify_user_authorization.py`` exists beside this script and
        exposes ``open_store_ro``.
    During: import the sibling once by path without adding a package import
        dependency to this cold-start flight script.
    After: return the module whose opener enforces ``mode=ro`` and
        ``PRAGMA query_only=ON``.
    """
    global _STORE_READER
    if _STORE_READER is not None:
        return _STORE_READER
    path = Path(__file__).with_name("verify_user_authorization.py")
    spec = importlib.util.spec_from_file_location("drenaje_store_reader", path)
    if spec is None or spec.loader is None:
        raise DrainageError(f"no se pudo cargar el lector T3: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _STORE_READER = module
    return module


def _parse_ts(value: object, *, label: str) -> datetime:
    """Parse an aware ISO timestamp used by the ledger or T3 projection.

    Before: ``value`` is a textual timestamp from an explicit fixture/source.
    During: accept ISO-8601 and the common trailing ``Z`` UTC notation.
    After: return an aware datetime or raise ``DrainageError`` without I/O.
    """
    if not isinstance(value, str) or not value.strip():
        raise DrainageError(f"timestamp {label} ausente o invalido")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise DrainageError(f"timestamp {label} invalido: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _read_registry(path: Path) -> dict:
    """Read the registry rows that define trusted IM/TR thread identities.

    Before: ``path`` names the flight session registry.
    During: decode UTF-8 JSON and validate the sessions list and role/thread
        shape needed for the sender filter.
    After: return the validated object or raise ``DrainageError`` fail-closed.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DrainageError(f"registry ausente o ilegible: {path}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("sessions"), list):
        raise DrainageError(f"registry ausente o ilegible: {path}")
    if any(not isinstance(item, dict) for item in value["sessions"]):
        raise DrainageError(f"registry ausente o ilegible: {path}")
    return value


def _worker_threads(registry: dict) -> dict[str, str]:
    """Map trusted IM/TR thread IDs to stable registry codes.

    Before: ``registry`` has passed ``_read_registry``.
    During: include only non-empty ``threadId`` values from the two worker
        roles; coordinator titles and arbitrary payload fields are ignored.
    After: return a deterministic thread-to-code map, rejecting duplicates.
    """
    result = {}
    for item in registry["sessions"]:
        if item.get("role") not in ("implantacion", "triaje"):
            continue
        thread_id = item.get("threadId")
        code = item.get("code")
        if not isinstance(thread_id, str) or not thread_id.strip():
            continue
        if not isinstance(code, str) or not code.strip():
            raise DrainageError("registry IM/TR sin code valido")
        if thread_id in result and result[thread_id] != code:
            raise DrainageError(f"registry IM/TR con threadId duplicado: {thread_id}")
        result[thread_id] = code
    return result


def _read_ledger(path: Path) -> list[dict]:
    """Read the send ledger and reject absent, malformed, or non-object rows.

    Before: ``path`` points to the append-only communications ledger.
    During: read every non-empty UTF-8 line and decode it as a JSON object.
    After: return rows in file order; any unreadable source raises
        ``DrainageError`` so the caller cannot default to drained.
    """
    if not path.is_file():
        raise DrainageError(f"ledger ausente o ilegible: {path}")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise DrainageError(f"ledger ausente o ilegible: {path}") from exc
    rows = []
    for line_number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DrainageError(f"ledger ilegible en linea {line_number}") from exc
        if not isinstance(row, dict):
            raise DrainageError(f"ledger ilegible en linea {line_number}")
        rows.append(row)
    return rows


def _pending_resends(rows: list[dict], outgoing: str) -> list[str]:
    """Find outgoing messages whose final ledger result is not ``enviado``.

    Before: ``rows`` are decoded ledger objects and ``outgoing`` is a CO code.
    During: retain the last row for each message ID, then inspect IDs that had
        at least one attempt authored by the outgoing coordinator.
    After: return sorted pending message IDs without modifying the ledger.
    """
    latest = {}
    outgoing_ids = set()
    for row in rows:
        message_id = row.get("mensaje_id")
        if not isinstance(message_id, str) or not message_id.strip():
            continue
        latest[message_id] = row
        if row.get("by") == outgoing:
            outgoing_ids.add(message_id)
    return sorted(
        message_id
        for message_id in outgoing_ids
        if latest[message_id].get("resultado") != "enviado"
    )


def _last_worker_message(
    store: Path, coordinator_thread: str, worker_threads: dict[str, str]
) -> tuple[str, datetime] | None:
    """Read the newest qualifying IM/TR user message toward the coordinator.

    Before: ``store`` is readable, ``coordinator_thread`` identifies CO-A,
        and ``worker_threads`` came from the registry.
    During: use the canonical read-only opener and a parameterized query whose
        sender is ``json_extract(payload_json,'$.senderThreadId')``.
    After: return ``(worker_code, created_at)`` for the newest row, or ``None``
        when no trusted worker sent a message; all SQLite failures are safe
        measurement errors.
    """
    if not coordinator_thread:
        raise DrainageError("CO saliente sin threadId en registry")
    if not worker_threads:
        return None
    reader = _load_store_reader()
    connection = None
    try:
        connection = reader.open_store_ro(store)
        query = (
            "SELECT created_at, json_extract(payload_json, "
            "'$.senderThreadId') AS sender_thread_id "
            "FROM orchestration_v2_projection_messages "
            "WHERE thread_id = ? AND role = 'user' "
            "AND json_extract(payload_json, '$.senderThreadId') IS NOT NULL"
        )
        rows = connection.execute(query, (coordinator_thread,)).fetchall()
    except Exception as exc:
        raise DrainageError(f"store T3 ausente o ilegible: {exc}") from exc
    finally:
        if connection is not None:
            connection.close()
    newest = None
    for row in rows:
        sender = row["sender_thread_id"]
        if sender not in worker_threads:
            continue
        timestamp = _parse_ts(row["created_at"], label="mensaje IM/TR")
        candidate = (worker_threads[sender], timestamp)
        if newest is None or candidate[1] > newest[1]:
            newest = candidate
    return newest


def evaluate(
    saliente: str,
    ledger: Path,
    store: Path,
    registry: Path | None = None,
    *,
    now: str | None = None,
) -> DrainageResult:
    """Evaluate the two independent drainage predicates read-only.

    Before: ``saliente`` is a CO code and all paths identify copies or
        explicitly authorized read-only sources.
    During: require no pending outgoing resend and at least 30 quiet minutes
        since the latest registry-identified IM/TR message to the CO thread.
    After: return rc 0/1/2 with a Spanish diagnostic and never write any input.
    """
    try:
        registry_path = registry or ledger.parent / "session_registry.json"
        registry_data = _read_registry(registry_path)
        rows = _read_ledger(ledger)
        workers = _worker_threads(registry_data)
        coordinator = next(
            (
                item
                for item in registry_data["sessions"]
                if item.get("code") == saliente
                and isinstance(item.get("threadId"), str)
                and item.get("threadId").strip()
            ),
            None,
        )
        if coordinator is None:
            raise DrainageError(f"CO saliente ausente o sin threadId: {saliente}")
        observed = (
            _parse_ts(now, label="--now")
            if now is not None
            else datetime.now(timezone.utc)
        )
        pending = _pending_resends(rows, saliente)
        newest = _last_worker_message(store, coordinator["threadId"], workers)
        reasons = []
        if pending:
            reasons.append("reenvio pendiente: " + ", ".join(pending))
        if newest is not None:
            code, created_at = newest
            age = observed - created_at
            if age < MINIMUM_QUIET:
                reasons.append(
                    f"trafico IM/TR a menos de 30 minutos: {code} "
                    f"({created_at.isoformat()})"
                )
        if reasons:
            return DrainageResult(RC_NO_DRENADA, "NO_DRENADA: " + "; ".join(reasons))
        return DrainageResult(
            RC_DRENADA, "DRENADA: sin reenvios pendientes y sin trafico IM/TR reciente"
        )
    except Exception as exc:
        return DrainageResult(RC_ERROR, f"ERROR: drenaje no medible: {exc}")


def main(argv=None) -> int:
    """Run the explicit drainage CLI and print its stable result.

    Before: argparse receives the outgoing code and required ledger/store
        paths, with an optional registry and test clock.
    During: delegate one read-only evaluation to ``evaluate``.
    After: print the diagnostic and return its rc without creating files.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--saliente", required=True)
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--store", required=True)
    parser.add_argument("--registry")
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    result = evaluate(
        args.saliente,
        Path(args.ledger),
        Path(args.store),
        Path(args.registry) if args.registry else None,
        now=args.now,
    )
    print(result.message)
    return result.rc


if __name__ == "__main__":
    raise SystemExit(main())
