"""Emit stopped Claude workers from a flight registry and T3 projections.

Before: the caller declares a flight directory and a read-only T3 SQLite store
through CLI arguments or the documented environment variables.
During: this module validates its own registry and projection schema, selects
the latest run for active implantation/triage sessions, and emits one JSON
event without writing any operational state.
After: the CLI returns rc 0/1 for an empty/non-empty event, rc 2 for named
infrastructure or payload failures, and rc 3 when no flight is declared.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path


try:
    from scripts.flight.verify_user_authorization import InfraError, open_store_ro
except ModuleNotFoundError:  # Direct CLI execution has scripts/flight as sys.path[0].
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts.flight.verify_user_authorization import InfraError, open_store_ro


EVENT_NAME = "worker_parado"
REGISTRY_NAME = "session_registry.json"
RUNS_TABLE = "orchestration_v2_projection_runs"
ITEMS_TABLE = "orchestration_v2_projection_turn_items"
RUN_FAILURES = frozenset({"failed", "interrupted"})
RUN_COLUMNS = frozenset(
    {
        "run_id",
        "thread_id",
        "ordinal",
        "status",
        "provider_instance_id",
        "payload_json",
        "completed_at",
    }
)
ITEM_COLUMNS = frozenset(
    {"turn_item_id", "thread_id", "run_id", "type", "payload_json", "ordinal"}
)


def _registry_sessions(path: Path) -> list[dict]:
    """Load and validate the flight session registry.

    Before: ``path`` points to the declared flight registry.
    During: reads one UTF-8 JSON document and validates its sessions list and
    member mappings without applying worker-specific filtering.
    After: returns the session mappings or raises ``ValueError`` with a named
    registry cause.
    """
    if not path.is_file():
        raise ValueError("registry-missing")
    try:
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            raise ValueError("registry-empty")
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("registry-truncated") from exc
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"registry-unavailable: {type(exc).__name__}") from exc
    sessions = document.get("sessions") if isinstance(document, dict) else None
    if not isinstance(sessions, list):
        raise ValueError("registry-invalid-type")
    if any(not isinstance(session, dict) for session in sessions):
        raise ValueError("registry-invalid-session")
    return sessions


def _check_schema(connection: sqlite3.Connection) -> None:
    """Require the exact projection tables and columns consumed by the probe.

    Before: ``connection`` was opened by ``open_store_ro`` in read-only mode.
    During: checks table existence and column names through SQLite metadata.
    After: returns ``None`` or raises ``ValueError`` with a named schema cause.
    """
    required = {RUNS_TABLE: RUN_COLUMNS, ITEMS_TABLE: ITEM_COLUMNS}
    for table, columns in required.items():
        found = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if found is None:
            raise ValueError(f"store-schema-missing-table:{table}")
        actual = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        missing = columns - actual
        if missing:
            raise ValueError(f"store-schema-missing-column:{table}:{sorted(missing)}")


def _latest_runs(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Return the greatest-ordinal projection run for every thread.

    Before: ``connection`` is a validated read-only projection database.
    During: converts every ordinal to an integer and retains the greatest row
    for each thread, rejecting unreadable rows instead of silently skipping.
    After: returns a mapping from thread id to its latest run row.
    """
    latest: dict[str, tuple[int, sqlite3.Row]] = {}
    query = (
        "SELECT run_id, thread_id, ordinal, status, provider_instance_id, "
        "payload_json, completed_at "
        "FROM orchestration_v2_projection_runs"
    )
    for row in connection.execute(query):
        thread_id = row["thread_id"]
        status = row["status"]
        run_id = row["run_id"]
        provider = row["provider_instance_id"]
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("store-row-invalid:thread_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("store-row-invalid:run_id")
        if not isinstance(status, str) or not isinstance(provider, str):
            raise ValueError("store-row-invalid:run")
        try:
            ordinal = int(row["ordinal"])
        except (TypeError, ValueError) as exc:
            raise ValueError("store-ordinal-invalid") from exc
        if thread_id not in latest or ordinal > latest[thread_id][0]:
            latest[thread_id] = (ordinal, row)
    return {thread_id: row for thread_id, (_, row) in latest.items()}


def _parse_item_payload(row: sqlite3.Row) -> tuple[int, str, dict]:
    """Parse one candidate item and validate its common shape.

    Before: ``row`` is an error or system-notice item from a selected run.
    During: converts its ordinal and decodes ``payload_json`` as a JSON object.
    After: returns ``(ordinal, item_type, payload)`` or raises a named payload
    error so malformed rows cannot become false empty results.
    """
    item_type = row["type"]
    if item_type not in {"error", "system_notice"}:
        raise ValueError("store-item-invalid-type")
    try:
        ordinal = int(row["ordinal"])
    except (TypeError, ValueError) as exc:
        raise ValueError("store-item-ordinal-invalid") from exc
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("payload-json-invalid") from exc
    if not isinstance(payload, dict):
        raise ValueError("payload-json-invalid-type")
    return ordinal, item_type, payload


def _run_items(
    connection: sqlite3.Connection, run_id: str
) -> tuple[str | None, str | None]:
    """Extract the qualifying failure message and run-local quota window.

    Before: ``run_id`` identifies a latest failed/interrupted Claude run.
    During: parses every error and system-notice payload for that run, chooses
    the greatest-ordinal usage-limit error, and evaluates the greatest-ordinal
    notice only for an explicit five-hour or seven-day phrase.
    After: returns ``(failure_message, window)`` when usage_limit exists, or
    ``(None, None)`` when no exact usage-limit error is present.
    """
    query = (
        "SELECT ordinal, type, payload_json "
        "FROM orchestration_v2_projection_turn_items "
        "WHERE run_id=? AND type IN ('error', 'system_notice')"
    )
    contributions = [
        _item_contribution(row) for row in connection.execute(query, (run_id,))
    ]
    failures = [value for kind, value in contributions if kind == "failure"]
    notices = [value for kind, value in contributions if kind == "notice"]
    if not failures:
        return None, None
    failure_message = max(failures, key=lambda candidate: candidate[0])[1]
    window = None
    if notices:
        notice = max(notices, key=lambda candidate: candidate[0])[1]
        if "5-hour limit" in notice:
            window = "5h"
        elif "7-day limit" in notice:
            window = "semanal"
    return failure_message, window


def _item_contribution(row: sqlite3.Row) -> tuple[str, tuple[int, str] | None]:
    """Classify one parsed item as a usage failure, notice, or irrelevant item.

    Before: ``row`` is an error or system-notice row from a candidate run.
    During: validates fields needed by its type and preserves only exact
    usage-limit failures or valid notice messages.
    After: returns a kind tag plus either an ordinal/message pair or ``None``
    when the item is irrelevant.
    """
    ordinal, item_type, payload = _parse_item_payload(row)
    if item_type == "error":
        failure = payload.get("failure")
        if not isinstance(failure, dict) or failure.get("class") != "usage_limit":
            return "irrelevant", None
        message = failure.get("message")
        if not isinstance(message, str):
            raise ValueError("payload-failure-message-invalid")
        return "failure", (ordinal, message)
    message = payload.get("message")
    if not isinstance(message, str):
        raise ValueError("payload-notice-message-invalid")
    if not any(
        phrase in message for phrase in ("5-hour limit", "7-day limit", "the limit")
    ):
        return "irrelevant", None
    return "notice", (ordinal, message)


def _account(provider_instance_id: str) -> str:
    """Map the exact Claude provider identity to its account label.

    Before: ``provider_instance_id`` starts with the exact Claude prefix.
    During: applies the two named aliases and preserves every other literal.
    After: returns the account label used by the output and preference count.
    """
    if provider_instance_id == "claudeAgent_alvarovans":
        return "alvarovans"
    if provider_instance_id == "claudeAgent":
        return "brabander"
    return provider_instance_id


def _workers(
    sessions: list[dict],
    latest: dict[str, sqlite3.Row],
    connection: sqlite3.Connection,
) -> list[dict]:
    """Build stopped-worker records from registry sessions and latest runs.

    Before: ``sessions`` is registry data, ``latest`` is the validated latest
    run map, and ``connection`` is the same read-only T3 store.
    During: applies the exact role/status/thread/provider/failure predicates
    and constructs the nine-field worker record.
    After: returns deterministic code-sorted worker records.
    """
    workers = []
    for session in sessions:
        if session.get("role") not in {"implantacion", "triaje"}:
            continue
        status = session.get("status")
        if not isinstance(status, str) or not status.casefold().startswith("activa"):
            continue
        thread_id = session.get("threadId")
        code = session.get("code") or session.get("session_code")
        if not isinstance(thread_id, str) or not thread_id:
            continue
        if not isinstance(code, str) or not code:
            continue
        run = latest.get(thread_id)
        if run is None or run["status"].casefold() not in RUN_FAILURES:
            continue
        provider = run["provider_instance_id"]
        if not provider.startswith("claudeAgent"):
            continue
        failure_message, window = _run_items(connection, run["run_id"])
        if failure_message is None:
            continue
        workers.append(
            {
                "code": code,
                "threadId": thread_id,
                "providerInstanceId": provider,
                "cuenta": _account(provider),
                "runId": run["run_id"],
                "runStatus": run["status"],
                "ventana": window,
                "failureMessage": failure_message,
                "completedAt": run["completed_at"],
            }
        )
    return sorted(workers, key=lambda worker: worker["code"].casefold())


def detect(flight_dir: Path, store_path: Path) -> int:
    """Read the flight and emit one worker-stopped JSON event.

    Before: paths identify a registry and a T3 state database.
    During: opens the database only through ``open_store_ro`` and crosses its
    validated projections with active implantation/triage registry sessions.
    After: emits rc 0 for no workers, rc 1 for workers, or rc 2 for a named
    fail-closed infrastructure/payload cause without stdout event data.
    """
    try:
        sessions = _registry_sessions(flight_dir / REGISTRY_NAME)
        connection = open_store_ro(store_path)
        try:
            connection.execute("BEGIN")
            _check_schema(connection)
            latest = _latest_runs(connection)
            workers = _workers(sessions, latest, connection)
        finally:
            try:  # noqa: SIM105 - rollback may already be closed after an open failure
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()
    except (InfraError, OSError, ValueError, sqlite3.Error) as exc:
        cause = getattr(exc, "cause", str(exc))
        print(f"worker-parado probe fail-closed: {cause}", file=sys.stderr)
        return 2

    event = {
        "evento": EVENT_NAME,
        "workers": workers,
        "n": len(workers),
        "n_preferida": sum(worker["cuenta"] == "alvarovans" for worker in workers),
    }
    print(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
    return 1 if workers else 0


def main(argv: list[str] | None = None) -> int:
    """Parse the probe CLI and preserve its declaration and exit contract.

    Before: ``argv`` may declare flight and store paths explicitly or through
    ``FLIGHT_DIR`` and ``T3_STATE_DB``.
    During: resolves explicit arguments before environment defaults and invokes
    the read-only detector.
    After: returns rc 3 only when no flight is declared, otherwise ``detect``'s
    rc 0, 1, or 2.
    """
    parser = argparse.ArgumentParser(description="Probe stopped Claude workers")
    parser.add_argument("--flight-dir", type=Path, default=None)
    parser.add_argument("--store", type=Path, default=None)
    args = parser.parse_args(argv)
    raw_flight = args.flight_dir or os.environ.get("FLIGHT_DIR")
    if not raw_flight:
        print("worker-parado probe: flight-dir sin declarar", file=sys.stderr)
        return 3
    store = args.store or Path(
        os.environ.get(
            "T3_STATE_DB", Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        )
    )
    return detect(Path(raw_flight), store)


if __name__ == "__main__":
    raise SystemExit(main())
