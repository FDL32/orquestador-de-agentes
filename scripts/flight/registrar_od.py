"""Alta, cambio de estado y migración atómica de obligaciones diferidas."""

# ruff: noqa: PERF203, SIM105

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


try:
    from . import check_obligaciones_diferidas as od
except ImportError:
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "_registrar_od_validator",
        Path(__file__).with_name("check_obligaciones_diferidas.py"),
    )
    if _spec is None or _spec.loader is None:
        raise ImportError("no se pudo cargar el validador") from None
    od = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(od)

NEW_FIELDS = tuple(
    field for field in od.REQUIRED_NEW_FIELDS if field not in {"id", "fecha"}
)
STATES = od.CANONICAL_ESTADOS
STALE_LOCK_SECONDS = 60
BACKLOG_REF_RE = re.compile(r"[A-Z][A-Za-z0-9]*(?:-[0-9]{4})?-[0-9]+[a-z]{0,2}")
BACKLOG_REF_FORMAT = BACKLOG_REF_RE.pattern


def _is_valid_backlog_ref(value: Any) -> bool:
    """Before: ``value`` puede ser una referencia ausente o arbitraria.
    During: normaliza espacios exteriores y aplica el formato del gate OB.
    After: devuelve si ``value`` cumple exactamente el contrato de ``backlog_ref``.
    """
    return bool(BACKLOG_REF_RE.fullmatch(str(value or "").strip()))


def _atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    """Before: rows son el contenido deseado.
    During: escribe temporal y reemplaza en el mismo directorio.
    After: path contiene JSONL completo o permanece intacto ante error.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except Exception:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _atomic_append(path: Path, existing: bytes, row: dict[str, Any]) -> None:
    """Before: ``existing`` es el contenido validado actual del registro.
    During: añade una única fila en un temporal y reemplaza el registro atómicamente.
    After: conserva byte a byte ``existing`` y deja la fila nueva al final.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    separator = b"" if not existing or existing.endswith(b"\n") else b"\n"
    serialized = json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(existing)
            handle.write(separator)
            handle.write(serialized)
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except Exception:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _locked(path: Path):
    lock = path.with_name(path.name + ".lock")
    for _ in range(40):
        try:
            return lock, os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > STALE_LOCK_SECONDS:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            time.sleep(0.025)
    raise TimeoutError("lock ocupado")


def add(path: Path, values: dict[str, Any]) -> int:
    """Before: values contiene campos de alta.
    During: valida la condicion medible antes del cerrojo; reserva lock, asigna el
        siguiente OD-NN y reemplaza atómicamente.
    After: añade una entrada esquema 2 o devuelve rc no cero sin escribir.
    """
    state = str(values.get("estado", "")).upper()
    backlog_ref = str(values.get("backlog_ref") or "").strip()
    invalid_backlog_ref = bool(backlog_ref) and not _is_valid_backlog_ref(backlog_ref)
    missing_open_backlog_ref = state in {
        "PENDIENTE",
        "EN_CURSO",
    } and not _is_valid_backlog_ref(backlog_ref)
    if (
        any(
            values.get(field) is None or not str(values.get(field)).strip()
            for field in NEW_FIELDS
        )
        or state not in STATES
        or (state == "DESCARTADA" and not str(values.get("motivo", "")).strip())
        or invalid_backlog_ref
        or missing_open_backlog_ref
    ):
        if invalid_backlog_ref or missing_open_backlog_ref:
            print(
                "backlog_ref ausente o invalido; formato esperado: "
                f"{BACKLOG_REF_FORMAT}",
                file=sys.stderr,
            )
        return 1
    if not od.condicion_valida(values["condicion_medible"]):
        print(
            "condicion_medible no medible; usa usuario, fecha:AAAA-MM-DD, "
            "ticket:<id>, push:motor o push:destino, y pon la prosa en --que",
            file=sys.stderr,
        )
        return 1
    lock = None
    try:
        lock, fd = _locked(path)
        os.close(fd)
        existing = path.read_bytes() if path.exists() else b""
        rows = od.read_rows(path) if path.exists() else []
        used = {str(row.get("id")) for row in rows}
        number = 1
        while f"OD-{number:02d}" in used:
            number += 1
        row = dict(values)
        row.update(
            {
                "id": f"OD-{number:02d}",
                "esquema": 2,
                "fecha": str(values.get("fecha") or "").strip()
                or dt.date.today().isoformat(),
            }
        )
        if backlog_ref:
            row["backlog_ref"] = backlog_ref
        else:
            row.pop("backlog_ref", None)
        _atomic_append(path, existing, row)
        return 0
    except (OSError, od.ODReadError, TimeoutError):
        return 2
    finally:
        if lock is not None:
            try:
                lock.unlink()
            except OSError:
                pass


def set_state(
    path: Path, identifier: str, state: str, motivo: str | None = None
) -> int:
    """Before: path contiene el registro y state es un estado solicitado.
    During: valida transición de datos y reemplaza el JSONL atómicamente.
    After: actualiza exactamente el id pedido o devuelve rc no cero.
    """
    state = state.upper()
    if state not in STATES or (state == "DESCARTADA" and not str(motivo or "").strip()):
        return 1
    lock = None
    try:
        lock, fd = _locked(path)
        os.close(fd)
        rows = od.read_rows(path)
        matches = [row for row in rows if row.get("id") == identifier]
        if len(matches) != 1:
            return 1
        matches[0]["estado"] = state
        if motivo is not None:
            matches[0]["motivo"] = motivo
        _atomic(path, rows)
        return 0
    except (OSError, od.ODReadError):
        return 2
    finally:
        if lock is not None:
            try:
                lock.unlink()
            except OSError:
                pass


OPEN_STATES = {"PENDIENTE", "EN_CURSO"}
LINK_FIELDS = ("backlog_ref", "cierra_con_ticket")


def _utc_now() -> str:
    """Before: no se necesita una hora local para el registro.
    During: obtiene la hora actual en UTC y la formatea con sufijo Z.
    After: devuelve una marca ISO de segundos que representa UTC.
    """
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rewrite(path: Path, change: Any) -> int:
    """Before: ``change`` recibe numero de linea y fila, y devuelve una fila o None.
    During: mantiene el cerrojo y reemplaza solo las lineas que cambian.
    After: devuelve el numero cambiado y conserva intactas las demas lineas.
    """
    lock, fd = _locked(path)
    os.close(fd)
    try:
        od.read_rows(path)
        lines = path.read_bytes().split(b"\n")
        changed = 0
        for index, raw in enumerate(lines):
            if not raw.strip():
                continue
            row = change(index + 1, json.loads(raw))
            if row is None:
                continue
            text = json.dumps(row, ensure_ascii=False, sort_keys=True)
            if len(text.splitlines()) != 1:
                raise ValueError("el registro quedaria ilegible")
            lines[index] = text.encode("utf-8") + (
                b"\r" if raw.endswith(b"\r") else b""
            )
            changed += 1
        if changed:
            handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(b"\n".join(lines))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, path)
            except Exception:
                Path(name).unlink(missing_ok=True)
                raise
        return changed
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def link_ticket(
    path: Path,
    project_root: Path,
    identifier: str,
    ticket: str,
    author: str,
    *,
    resolves: bool = False,
    line: int | None = None,
) -> int:
    """Before: ``identifier`` es una obligacion abierta y ``ticket`` una fila viva.
    During: valida ambos registros y anade el enlace y su historial.
    After: devuelve rc 0 si enlaza, 1 si rechaza o 2 si no puede leer o escribir.
    """
    try:
        od.read_rows(path)
        rows = [
            (number, json.loads(raw))
            for number, raw in enumerate(path.read_bytes().split(b"\n"), 1)
            if raw.strip()
        ]
        found = [
            number
            for number, row in rows
            if row.get("id") == identifier
            and od.normalized_state(row) in OPEN_STATES
            and line in (None, number)
        ]
        if len(found) != 1:
            if not found:
                print(
                    f"{identifier}: no hay ninguna abierta con ese id y linea",
                    file=sys.stderr,
                )
            else:
                print(
                    f"{identifier}: hay varias abiertas en las lineas {found}; "
                    "usa --linea",
                    file=sys.stderr,
                )
            return 1
        if (
            not author.strip()
            or not _is_valid_backlog_ref(ticket)
            or od.ticket_state(ticket, project_root) != "vivo"
        ):
            print(
                f"{ticket}: no es un ticket con fila viva, o falta --por",
                file=sys.stderr,
            )
            return 1

        def change(number: int, row: dict[str, Any]) -> dict[str, Any] | None:
            """Before: ``number`` y ``row`` proceden de la linea bajo cerrojo.
            During: aplica el enlace solicitado solo a la linea elegida.
            After: devuelve la fila actualizada o None para las demas lineas.
            """
            if number != found[0]:
                return None
            if (
                row.get("id") != identifier
                or od.normalized_state(row) not in OPEN_STATES
            ):
                raise ValueError("el registro ha cambiado")
            before = {key: row.get(key) for key in LINK_FIELDS}
            after = {
                "backlog_ref": ticket,
                "cierra_con_ticket": ticket if resolves else None,
            }
            if before == after:
                return None
            row.update(after)
            if not resolves:
                del row["cierra_con_ticket"]
            row["enlaces"] = [
                *(row.get("enlaces") or []),
                {"antes": before, "por": author, "cuando": _utc_now()},
            ]
            return row

        _rewrite(path, change)
        return 0
    except (OSError, ValueError) as exc:
        print(f"no se ha escrito: {exc}", file=sys.stderr)
        return 2


def close_resolved(path: Path, project_root: Path) -> list[str]:
    """Before: ``path`` es el registro y ``project_root`` el destino.
    During: pasa a HECHA las abiertas cuyo ticket marcado consta completado.
    After: devuelve los ids cerrados y propaga cualquier fallo sin escribir a medias.
    """
    closed: list[str] = []

    def change(_number: int, row: dict[str, Any]) -> dict[str, Any] | None:
        """Before: ``row`` es una fila del registro bajo cerrojo.
        During: comprueba la marca resolutoria y actualiza las filas completadas.
        After: devuelve la fila HECHA o None si no corresponde cerrarla.
        """
        ticket = row.get("cierra_con_ticket")
        if (
            not ticket
            or od.normalized_state(row) not in OPEN_STATES
            or od.ticket_state(ticket, project_root) != "completed"
        ):
            return None
        closed.append(str(row.get("id")))
        row["estado"] = "HECHA"
        row["motivo"] = f"HECHA: {ticket} completado; cierre automatico {_utc_now()}"
        return row

    _rewrite(path, change)
    return closed


def migrate(
    path: Path, project_root: Path, motor_root: Path, repo_roots: dict[str, Path]
) -> int:
    """Before: path contiene legacy y sus fuentes de medición son accesibles.
    During: niega decisiones implícitas, respalda y promueve filas completas.
    After: deja esquema 2 solo donde todos los campos son no vacíos e idempotentes.
    """
    try:
        rows = od.read_rows(path)
        for row in rows:
            condition = row.get("condicion_medible")
            if (
                od.normalized_state(row) == "PENDIENTE"
                and isinstance(condition, str)
                and condition.startswith("push:")
                and condition.split(":", 1)[1].strip() not in repo_roots
            ):
                return 1
        done, _ = od.measure_conditions(rows, project_root, motor_root, repo_roots)
        if any(
            od.normalized_state(row) == "PENDIENTE"
            and str(row.get("id", "<sin-id>")) in done
            for row in rows
        ):
            return 1
        changed = False
        promoted = []
        for row in rows:
            copy = dict(row)
            if not od.is_new(row) and all(
                str(row.get(field, "")).strip() for field in od.REQUIRED_NEW_FIELDS
            ):
                copy["esquema"] = 2
                changed = True
            promoted.append(copy)
        if changed:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path.with_name(path.name + ".bak." + stamp).write_bytes(path.read_bytes())
            _atomic(path, promoted)
        return 0
    except (OSError, od.ODReadError):
        return 2


def main(argv: list[str] | None = None) -> int:
    """Before: CLI selecciona add, set-state, migrate o link-ticket.
    During: delega en la operación atómica correspondiente.
    After: propaga su código de salida.
    """
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    add_parser = sub.add_parser("add")
    add_parser.add_argument("--registro", type=Path, required=True)
    for field in NEW_FIELDS:
        add_parser.add_argument("--" + field.replace("_", "-"), dest=field)
    add_parser.add_argument("--backlog-ref", dest="backlog_ref")
    add_parser.add_argument("--fecha")
    state_parser = sub.add_parser("set-state")
    state_parser.add_argument("--registro", type=Path, required=True)
    state_parser.add_argument("--id", required=True)
    state_parser.add_argument("--estado", required=True)
    state_parser.add_argument("--motivo")
    migrate_parser = sub.add_parser("migrate")
    migrate_parser.add_argument("--registro", type=Path, required=True)
    migrate_parser.add_argument("--project-root", type=Path, required=True)
    migrate_parser.add_argument("--motor-root", type=Path, required=True)
    migrate_parser.add_argument("--repo-root", action="append", default=[])
    link_parser = sub.add_parser("link-ticket")
    link_parser.add_argument("--registro", type=Path, required=True)
    link_parser.add_argument("--project-root", type=Path, required=True)
    link_parser.add_argument("--id", required=True)
    link_parser.add_argument("--linea", type=int)
    link_parser.add_argument("--ticket", required=True)
    link_parser.add_argument("--por", required=True)
    link_parser.add_argument("--resuelve", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "link-ticket":
        return link_ticket(
            args.registro,
            args.project_root,
            args.id,
            args.ticket,
            args.por,
            resolves=args.resuelve,
            line=args.linea,
        )
    if args.command == "add":
        values = {field: getattr(args, field) for field in NEW_FIELDS}
        values["backlog_ref"] = args.backlog_ref
        values["fecha"] = args.fecha
        return add(args.registro, values)
    if args.command == "set-state":
        return set_state(args.registro, args.id, args.estado, args.motivo)
    repo_roots = {}
    for spec in args.repo_root:
        name, separator, value = spec.partition("=")
        if not separator or not name or not value:
            return 2
        repo_roots[name] = Path(value)
    return migrate(args.registro, args.project_root, args.motor_root, repo_roots)


if __name__ == "__main__":
    sys.exit(main())
