"""Registro del vuelo con las ordenes del usuario que siguen en pie y las retiradas.

Before: el almacen de T3 guarda los mensajes; nadie lleva la lista de los que mandan.
During: cada linea de ``ordenes_usuario.jsonl`` copia el texto del almacen. El
    resumen es la lectura de quien anota: ni autoriza nada ni sustituye al texto.
After: rc 0 hecho, 1 rechazado sin escribir, 2 no se pudo leer o escribir.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.flight import registrar_od, user_msgs


FILE_NAME = "ordenes_usuario.jsonl"
LIST_LIMIT = 20
APPLIED = {"orden", "parte", "evidencia", "anotada_por"}


class OrderError(ValueError):
    """La peticion no se puede admitir; el registro queda igual."""


def one_line(text: str) -> str:
    """Before: ``text`` viene de la linea de ordenes o del registro.
    During: junta los espacios, para que una parte copiada del relevo sea la misma.
    After: devuelve el texto en una linea, sin espacios en los extremos.
    """
    return " ".join(text.split())


def printable(text: str) -> str:
    """Before: ``text`` puede llevar flechas o emojis y la salida ser cp1252.
    During: escapa solo lo que esa salida no admite.
    After: devuelve un texto que ``print`` escribe sin lanzar.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, "backslashreplace").decode(encoding)


def _append(path: Path, existing: bytes, row: dict[str, Any]) -> None:
    """Before: el cerrojo esta puesto y ``existing`` ya se ha validado.
    During: anade la fecha y una sola linea, con el escritor de las obligaciones.
    After: el fichero gana esa linea o queda igual.
    """
    row["anotada_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    registrar_od._atomic_append(path, existing, row)


@contextlib.contextmanager
def _lock(path: Path):
    """Before: ``path`` es el registro que se va a leer o modificar.
    During: conserva el cerrojo canonico mientras el bloque usa el registro.
    After: cierra el descriptor y suelta el cerrojo aunque el bloque falle.
    """
    lock, handle = registrar_od._locked(path)
    try:
        os.close(handle)
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink(missing_ok=True)


def read_rows(path: Path) -> list[dict[str, Any]]:
    """Before: ``path`` es el registro del vuelo.
    During: exige que cada linea sea una orden, retirada o aplicada con sus campos.
    After: devuelve filas validas; ausente, vacio u otra forma lanza ``OSError`` o
        ``ValueError``.
    """
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not line:
            continue
        row = json.loads(line)
        fields = {"tipo", "messageId", "fecha", "texto", "resumen", "anotada_por"}
        if (
            not isinstance(row, dict)
            or row.get("tipo") not in ("orden", "retirada", "aplicada")
            or (row["tipo"] != "orden" and not isinstance(row.get("orden"), str))
            or not all(
                isinstance(row.get(name), str)
                for name in (APPLIED if row["tipo"] == "aplicada" else fields)
            )
            or not isinstance(row.get("pendientes", []), list)
            or not all(isinstance(x, str) and x for x in row.get("pendientes", []))
        ):
            raise ValueError(f"linea {number} no valida")
        rows.append(row)
    if not rows:
        raise ValueError("sin lineas")
    return rows


def split_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Before: ``rows`` son filas validas en orden de escritura.
    During: enlaza cada retirada con el ``messageId`` de su orden.
    After: devuelve (vigentes, retiradas), de la mas nueva a la mas vieja.
    """
    gone = {row["orden"] for row in rows if row["tipo"] == "retirada"}
    first = {row["messageId"]: row for row in reversed(rows) if row["tipo"] == "orden"}
    orders = sorted(
        first.values(),
        key=lambda row: row["fecha"],
        reverse=True,
    )
    return (
        [row for row in orders if row["messageId"] not in gone],
        [row for row in orders if row["messageId"] in gone],
    )


def pending(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Before: ``rows`` son filas validas.
    During: junta las partes de cada orden vigente y quita las aplicadas.
    After: devuelve (orden, parte), de la orden mas vieja a la mas nueva.
    """
    done = {(r["orden"], r["parte"]) for r in rows if r["tipo"] == "aplicada"}
    result = []
    for order in reversed(split_rows(rows)[0]):
        parts = [
            part
            for row in rows
            if row["tipo"] == "orden" and row["messageId"] == order["messageId"]
            for part in row.get("pendientes", [])
        ]
        result += [
            (order, part)
            for part in dict.fromkeys(parts)
            if (order["messageId"], part) not in done
        ]
    return result


def apply_part(path: Path, order: str, part: str, evidence: str, by: str) -> int:
    """Before: ``part`` es, letra a letra, una parte sin aplicar de una orden vigente.
    During: con el cerrojo puesto, anade una linea; no toca la orden.
    After: devuelve 0; si no esta pendiente o falta un dato, lanza sin escribir.
    """
    if not evidence.strip() or not by.strip():
        raise OrderError("faltan --evidencia o --por")
    part = one_line(part)
    with _lock(path):
        existing = path.read_bytes()
        if (order, part) not in [
            (row["messageId"], text) for row, text in pending(read_rows(path))
        ]:
            raise OrderError(f"{order}: esa parte no esta pendiente")
        row = {
            "tipo": "aplicada",
            "orden": order,
            "parte": part,
            "evidencia": evidence.strip(),
            "anotada_por": by.strip(),
        }
        _append(path, existing, row)
        return 0


def user_message(message_id: str, database: Path | None) -> Any:
    """Before: ``message_id`` no es de fiar.
    During: valida la autoria con ``user_msgs`` y lee la fila en solo lectura.
    After: devuelve el mensaje; ``OrderError`` si no lo escribio el usuario y
        ``OSError`` si el almacen no se puede leer.
    """
    decision = user_msgs.validate_user_message_id(message_id, database)
    if decision.code == "store-error":
        raise OSError("almacen de mensajes ilegible")
    if not decision.valid:
        raise OrderError(f"mensaje rechazado: {decision.code}")
    verifier = user_msgs._load_verifier()
    connection = verifier.open_store_ro(user_msgs._database_path(database))
    try:
        record = verifier._row_to_record(
            verifier._fetch_one(connection, verifier._SQL_BY_MESSAGE_ID, (message_id,))
        )
    except Exception as exc:
        raise OSError(f"segunda lectura del almacen: {type(exc).__name__}") from exc
    finally:
        connection.close()
    if (
        record.creation_source not in verifier.ACCEPTED_SOURCES
        or record.sender_thread_present
    ):
        raise OrderError("mensaje rechazado: no lo escribio el usuario a mano")
    if not record.text.strip():
        raise OrderError("mensaje rechazado: sin texto")
    return record


def add(
    path: Path,
    message_id: str,
    summary: str,
    by: str,
    *,
    retires: str | None = None,
    parts: list[str] | None = None,
    database: Path | None = None,
) -> int:
    """Before: ``message_id`` es un mensaje del usuario y ``retires``, una orden vigente.
    During: con el cerrojo puesto, comprueba el registro existente y anade una sola linea.
    After: devuelve 0, tambien si la misma linea ya estaba; si no, lanza sin escribir.
    """
    if not summary.strip() or not by.strip():
        raise OrderError("faltan --resumen o --por")
    record = user_message(message_id, database)
    with _lock(path):
        existing = path.read_bytes() if path.exists() else b""
        rows = read_rows(path) if path.exists() else []
        kind = "retirada" if retires is not None else "orden"
        known = {
            part
            for row in rows
            if row["tipo"] == "orden" and row["messageId"] == message_id
            for part in row.get("pendientes", [])
        }
        new = [
            x for x in dict.fromkeys(one_line(p) for p in parts or []) if x not in known
        ]
        if not all(new):
            raise OrderError("--pendiente vacio")
        if not new and any(
            (row["tipo"], row.get("messageId"), row.get("orden"))
            == (kind, message_id, retires)
            for row in rows
        ):
            return 0
        if new and any(
            row["tipo"] == "retirada" and row["orden"] == message_id for row in rows
        ):
            raise OrderError("la orden esta retirada")
        if retires is not None:
            target = next(
                (r for r in split_rows(rows)[0] if r["messageId"] == retires), None
            )
            if target is None:
                raise OrderError(f"{retires} no es una orden vigente")
            if record.created_at <= target["fecha"]:
                raise OrderError("la retirada tiene que ser posterior a la orden")
        row = {
            "tipo": kind,
            "messageId": message_id,
            "fecha": record.created_at,
            "hilo": record.thread_id,
            "texto": record.text,
            "resumen": summary.strip(),
            "anotada_por": by.strip(),
        }
        if retires is not None:
            row["orden"] = retires
        elif new:
            row["pendientes"] = new
        _append(path, existing, row)
        return 0


def summary_lines(path: Path) -> list[str]:
    """Before: ``path`` puede faltar o estar roto.
    During: resume las vigentes, una por linea, y cuenta las retiradas.
    After: nunca lanza por el fichero: dice NO MEDIDO y la causa.
    """
    try:
        rows = read_rows(path)
        live, gone = split_rows(rows)
        todo = pending(rows)
    except Exception as exc:
        return [f"ORDENES DEL USUARIO: NO MEDIDO ({type(exc).__name__}: {path.name})"]
    lines = [
        f"ORDENES DEL USUARIO: {len(todo)} partes SIN APLICAR, "
        f"{len(live)} vigentes, {len(gone)} retiradas"
    ]
    lines += [
        f"- SIN APLICAR {row['fecha'][:10]} {row['messageId']} {one_line(part)}"
        for row, part in todo
    ]
    lines += [
        f"- {row['fecha'][:10]} {row['messageId']} {one_line(row['resumen'])}"
        for row in live[:LIST_LIMIT]
    ]
    if len(live) > LIST_LIMIT:
        lines.append(f"- y {len(live) - LIST_LIMIT} mas antiguas: usa listar")
    return lines


def print_list(path: Path) -> None:
    """Before: ``path`` es el registro del vuelo.
    During: lo lee entero antes de imprimir nada.
    After: imprime partes sin aplicar, vigentes y retiradas, con el texto completo.
    """
    rows = read_rows(path)
    live, gone = split_rows(rows)
    lines = [
        f"SIN APLICAR {order['fecha'][:10]} {order['messageId']} {part}"
        for order, part in pending(rows)
    ]
    for title, group in (("VIGENTES", live), ("RETIRADAS", gone)):
        lines.append(f"{title}: {len(group)}")
        for row in group:
            lines += [
                f"- {row['fecha']} {row['messageId']}",
                f"  resumen de {row['anotada_por']}: {one_line(row['resumen'])}",
                f"  manda el texto: {json.dumps(row['texto'], ensure_ascii=False)}",
            ]
    for line in lines:
        print(printable(line))


def _parser() -> argparse.ArgumentParser:
    """Before: no necesita estado.
    During: declara anotar, aplicar, retirar y listar.
    After: devuelve el parser; anotar exige decir que falta o que no falta nada.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    wanted = {
        "anotar": ("message-id", "resumen", "por"),
        "aplicar": ("orden", "parte", "evidencia", "por"),
        "retirar": ("message-id", "orden", "resumen", "por"),
        "listar": (),
    }
    for name, options in wanted.items():
        command = sub.add_parser(name)
        command.add_argument("--flight-dir", type=Path, required=True)
        for option in options:
            command.add_argument(f"--{option}", required=True)
        if "message-id" in options:
            command.add_argument("--db", type=Path)
        if name == "anotar":
            choice = command.add_mutually_exclusive_group(required=True)
            choice.add_argument("--pendiente", action="append")
            choice.add_argument("--sin-pendientes", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Before: CLI con anotar, aplicar, retirar o listar.
    During: delega y traduce los fallos a stderr.
    After: propaga el rc del modulo.
    """
    args = _parser().parse_args(argv)
    path = args.flight_dir / FILE_NAME
    try:
        if args.command == "listar":
            print_list(path)
            return 0
        if args.command == "aplicar":
            return apply_part(path, args.orden, args.parte, args.evidencia, args.por)
        return add(
            path,
            args.message_id,
            args.resumen,
            args.por,
            retires=getattr(args, "orden", None),
            parts=getattr(args, "pendiente", None),
            database=args.db,
        )
    except OrderError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"NO MEDIDO: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
