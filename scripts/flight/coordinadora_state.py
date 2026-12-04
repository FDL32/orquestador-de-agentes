"""Digest compacto y de solo lectura del estado de la coordinadora (WOT-2026-259b).

Before: existe un statev2 de T3 (``--store``, la variable ``T3_STATE_DB`` o la ruta
    por defecto del usuario).
During: lo abre una sola vez con el abridor canonico en solo lectura y consulta
    hilos, metadatos de mensajes, rondas, peticiones y resultados delegados; no
    expande el contenido de los mensajes.
After: imprime un digest acotado (rc 0) o un diagnostico NO MEDIDO (rc 3). No
    escribe el almacen, no llama a herramientas de T3 y no decide por el usuario.

Reglas de clasificacion (todo lo que no es accionable es informativo):

* ``peticion-pendiente``: peticion sin resolver, en cualquier hilo no borrado.
* ``resultado-sin-leer``: hijo creado por T3, ya terminado (``completed``,
  ``failed``, ``interrupted`` o ``cancelled``), cuyo resultado no consta
  entregado al hilo padre activo (estado de entrega vacio o ``claimed``).
* ``ronda-fallida``: la ultima ronda de un hilo activo es ``failed`` o
  ``interrupted``.

Un hilo es activo si no esta borrado, archivado ni asentado.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from bus.ticket_id import TICKET_ID_RE  # noqa: E402
from scripts.flight.verify_user_authorization import (  # noqa: E402
    InfraError,
    open_store_ro,
)


STORE_ENV = "T3_STATE_DB"
RC_OK = 0
RC_NOT_MEASURED = 3
MAX_LINES = 60
MAX_BYTES = 6000
MIN_LINES = 3
MIN_BYTES = 300
TITLE_CHARS = 60
PREFIX = "orchestration_v2_projection_"
REQUIRED_COLUMNS = {
    "threads": {
        "thread_id",
        "project_id",
        "title",
        "archived_at",
        "deleted_at",
        "payload_json",
    },
    "messages": {"message_id", "thread_id", "payload_json"},
    "runs": {"thread_id", "ordinal", "status"},
    "runtime_requests": {"thread_id", "kind", "status", "resolved_at"},
    "subagents": {
        "thread_id",
        "child_thread_id",
        "origin",
        "status",
        "completion_delivery_state",
    },
}
FAILED_RUNS = ("failed", "interrupted")


class NotMeasuredError(Exception):
    """El almacen no permite medir; el texto nunca incluye su ruta."""


def _check_schema(connection: sqlite3.Connection) -> None:
    """Exige las tablas y columnas consultadas antes de leer filas."""
    for table, required in REQUIRED_COLUMNS.items():
        found = {
            row[1] for row in connection.execute(f"PRAGMA table_info({PREFIX}{table})")
        }
        missing = sorted(required - found)
        if missing:
            raise NotMeasuredError(f"esquema: tabla {table} sin columnas {missing}")


def _threads(connection: sqlite3.Connection, project_id: str | None) -> dict:
    """Devuelve los hilos no borrados con su marca de actividad."""
    threads = {}
    for thread_id, project, title, archived, deleted, payload in connection.execute(
        "SELECT thread_id, project_id, title, archived_at, deleted_at, payload_json "  # noqa: S608 - tabla interna fija
        f"FROM {PREFIX}threads"
    ):
        if deleted or (project_id and project != project_id):
            continue
        try:
            data = json.loads(payload)
            override = data.get("settledOverride")
            settled = override == "settled" or (
                override != "active" and data.get("settledAt") is not None
            )
        except (TypeError, ValueError, AttributeError) as exc:
            raise NotMeasuredError("esquema: payload de hilo ilegible") from exc
        text = " ".join(str(title or "").split())
        match = TICKET_ID_RE.search(text)
        threads[thread_id] = {
            "active": not archived and not settled,
            "ticket": match.group(0) if match else "-",
            "title": text[:TITLE_CHARS],
        }
    return threads


def collect(connection: sqlite3.Connection, project_id: str | None = None) -> dict:
    """Clasifica el estado en accionable, hilos activos y grupos informativos.

    Before: ``connection`` es de solo lectura y el esquema ya esta validado.
    During: consulta las cuatro proyecciones y cuenta mensajes sin leer su
        contenido.
    After: devuelve ``actionable``, ``active``, ``informative`` y ``messages``.
    """
    threads = _threads(connection, project_id)
    latest: dict[str, tuple[int, str]] = {}
    for thread_id, ordinal, status in connection.execute(
        f"SELECT thread_id, ordinal, status FROM {PREFIX}runs"  # noqa: S608 - tabla interna fija
    ):
        if thread_id in threads and (
            thread_id not in latest or ordinal > latest[thread_id][0]
        ):
            latest[thread_id] = (ordinal, status)

    actionable = []
    for thread_id, kind in connection.execute(
        f"SELECT thread_id, kind FROM {PREFIX}runtime_requests "  # noqa: S608 - tabla interna fija
        "WHERE resolved_at IS NULL AND status = 'pending'"
    ):
        if thread_id in threads:
            actionable.append(
                f"ACCION peticion-pendiente tipo={kind} thread={thread_id} "
                f"ticket={threads[thread_id]['ticket']}"
            )
    for parent, child, status in connection.execute(
        f"SELECT thread_id, child_thread_id, status FROM {PREFIX}subagents "  # noqa: S608 - tabla interna fija
        "WHERE origin = 'app_owned' "
        "AND status IN ('completed', 'failed', 'interrupted', 'cancelled') "
        "AND (completion_delivery_state IS NULL "
        "OR completion_delivery_state = 'claimed')"
    ):
        if parent in threads and threads[parent]["active"]:
            actionable.append(
                f"ACCION resultado-sin-leer estado={status} hijo={child} padre={parent}"
            )

    active = []
    groups: Counter = Counter()
    for thread_id, thread in threads.items():
        if not thread["active"]:
            continue
        status = latest.get(thread_id, (0, "sin-ronda"))[1]
        if status in FAILED_RUNS:
            actionable.append(
                f"ACCION ronda-fallida estado={status} thread={thread_id} "
                f"ticket={thread['ticket']}"
            )
        else:
            groups[status] += 1
        active.append(
            (
                thread["ticket"],
                thread_id,
                f"HILO ticket={thread['ticket']} ronda={status} "
                f"thread={thread_id} titulo={thread['title']}",
            )
        )
    message_count = connection.execute(
        f"SELECT COUNT(*) FROM {PREFIX}messages"  # noqa: S608 - tabla interna fija
    ).fetchone()[0]
    return {
        "actionable": sorted(actionable),
        "active": [line for _, _, line in sorted(active)],
        "informative": [
            f"INFO ronda={status} hilos={count}"
            for status, count in sorted(groups.items())
        ],
        "messages": message_count,
    }


def render(data: dict, max_lines: int | None, max_bytes: int | None) -> str:
    """Compone el digest; sin limites (``None``) lo imprime entero.

    El orden es la prioridad de recorte: cabecera, accionable, grupos
    informativos y, al final, un hilo activo por linea. Si algo no cabe, la
    ultima linea dice cuantas lineas se omitieron.
    """
    header = (
        f"ESTADO mensajes={data['messages']} accionables={len(data['actionable'])} "
        f"hilos_activos={len(data['active'])}"
    )
    lines = [header, *data["actionable"], *data["informative"], *data["active"]]
    full = "".join(f"{line}\n" for line in lines)
    if max_lines is None or max_bytes is None:
        return full
    if len(lines) <= max_lines and len(full.encode("utf-8")) <= max_bytes:
        return full

    def footer(kept: int) -> str:
        hidden_actions = max(0, len(data["actionable"]) - max(0, kept - 1))
        return (
            f"OMITIDAS lineas={len(lines) - kept} "
            f"accionables={hidden_actions}; usa --full"
        )

    kept = 0
    size = 0
    for line in lines:
        line_size = len(f"{line}\n".encode())
        reserve = len(f"{footer(kept + 1)}\n".encode())
        if kept + 2 > max_lines or size + line_size + reserve > max_bytes:
            break
        kept += 1
        size += line_size
    return "".join(f"{line}\n" for line in [*lines[:kept], footer(kept)])


def _at_least(minimum: int):
    def parse(value: str) -> int:
        number = int(value)
        if number < minimum:
            raise argparse.ArgumentTypeError(f"minimo {minimum}")
        return number

    return parse


def main(argv: list[str] | None = None) -> int:
    """CLI: imprime el digest y devuelve 0, o 3 si no puede medir."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", help="ruta de statev2")
    parser.add_argument("--project-id", help="limitar a un proyecto de T3")
    parser.add_argument("--full", action="store_true", help="sin limites de salida")
    parser.add_argument("--max-lines", type=_at_least(MIN_LINES), default=MAX_LINES)
    parser.add_argument("--max-bytes", type=_at_least(MIN_BYTES), default=MAX_BYTES)
    args = parser.parse_args(argv)

    if args.store:
        path, origin = args.store, "--store"
    elif os.environ.get(STORE_ENV):
        path, origin = os.environ[STORE_ENV], f"la variable {STORE_ENV}"
    else:
        path = str(Path.home() / ".t3" / "userdata" / "statev2.sqlite")
        origin = "la ruta por defecto"

    try:
        connection = open_store_ro(path)
        try:
            _check_schema(connection)
            data = collect(connection, args.project_id)
        finally:
            connection.close()
    except NotMeasuredError as exc:
        print(f"NO MEDIDO (almacen de {origin}): {exc}", file=sys.stderr)
        return RC_NOT_MEASURED
    except InfraError as exc:
        cause = exc.cause or "store-unavailable"
        print(f"NO MEDIDO (almacen de {origin}): {cause}", file=sys.stderr)
        return RC_NOT_MEASURED
    except (OSError, sqlite3.Error) as exc:
        print(f"NO MEDIDO (almacen de {origin}): {type(exc).__name__}", file=sys.stderr)
        return RC_NOT_MEASURED

    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(encoding="utf-8", errors="replace")
    limits = (None, None) if args.full else (args.max_lines, args.max_bytes)
    sys.stdout.write(render(data, *limits))
    return RC_OK


if __name__ == "__main__":
    raise SystemExit(main())
