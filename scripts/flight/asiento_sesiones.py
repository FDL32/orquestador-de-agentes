#!/usr/bin/env python3
"""Clasifica sesiones de vuelo y decide cuales pueden asentarse.

Before: ``flight_dir`` contiene el registro y ``store`` es el almacen T3.
During: mide T3, ejecuciones, trabajo pendiente y el arbol git sin escribirlos.
After: devuelve estados fail-closed y solo ``--custodia`` crea una copia verificada.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


FIN = {"completed", "failed", "interrupted", "cancelled", "canceled", "rolled_back"}
SOSIEGO = 600.0
COPIA = re.compile(r"^VP-\d+(?:-\d+)?\b")
TICKET = re.compile(r"(?<!\d)(\d{3}[a-z]{1,2})(?![a-z0-9])")
_CELL_CHECKER = None
GIT_ENV_KEYS = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
}


class MeasurementError(Exception):
    """Indica que una medicion no puede sostener un veredicto."""


class RegistryError(MeasurementError):
    """Indica que el registro global no se puede leer."""


class StoreError(MeasurementError):
    """Indica que el almacen global no se puede abrir."""


@dataclasses.dataclass(frozen=True)
class Resultado:
    """Resultado de una sesion.

    Before: los campos describen una sesion ya clasificada.
    During: no muta ningun recurso.
    After: ``pendiente`` resume el impacto del tick.
    """

    estado: str
    codigo: str
    hilo: str
    clase: str
    motivo: str
    minutos: float | None
    pendiente: bool


def _load_cell_checker():
    """Carga el comprobador de asentamiento hermano.

    Before: ``check_cell_conformance.py`` existe junto a este modulo.
    During: importa por ruta y no depende del cwd.
    After: devuelve el modulo cargado.
    """
    global _CELL_CHECKER
    if _CELL_CHECKER is not None:
        return _CELL_CHECKER
    path = Path(__file__).resolve().with_name("check_cell_conformance.py")
    spec = importlib.util.spec_from_file_location("asiento_check_cell", path)
    if spec is None or spec.loader is None:
        raise MeasurementError("comprobador no cargable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _CELL_CHECKER = module
    return _CELL_CHECKER


def _default_store():
    """Resuelve el almacen por defecto mediante el helper canonico.

    Before: ``user_msgs.py`` existe junto a este modulo y no se ha importado.
    During: carga el helper por ruta dentro de la funcion y consulta su ruta de base.
    After: devuelve la ruta por defecto como texto o eleva ``MeasurementError``.
    """
    path = Path(__file__).resolve().with_name("user_msgs.py")
    spec = importlib.util.spec_from_file_location("asiento_user_msgs", path)
    if spec is None or spec.loader is None:
        raise MeasurementError("user_msgs no cargable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return str(module._database_path(None))


def _parse_json(raw, label):
    """Parsea un objeto JSON.

    Before: ``raw`` contiene JSON de T3.
    During: parsea y valida que el resultado sea un objeto.
    After: devuelve un diccionario o eleva ``MeasurementError``.
    """
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
        raise MeasurementError(label) from exc
    if not isinstance(value, dict):
        raise MeasurementError(label)
    return value


def _iso_seconds(value):
    """Convierte una fecha ISO en epoch.

    Before: ``value`` procede de una columna de T3.
    During: valida texto y zona horaria.
    After: devuelve segundos epoch o eleva ``MeasurementError``.
    """
    if not isinstance(value, str) or not value.strip():
        raise MeasurementError("fecha no textual")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise MeasurementError("fecha ilegible") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _store_lookup(store):
    """Abre el almacen con la regla canonica de asentamiento.

    Before: ``store`` apunta al almacen de T3.
    During: delega en ``check_cell_conformance._store_lookup`` y empieza una transaccion.
    After: devuelve conexion, lookup de fila y lookup de asentamiento.
    """
    connection = None
    try:
        checker = _load_cell_checker()
        connection, row, settled = checker._store_lookup(store)
        connection.execute("BEGIN")
        return connection, row, settled
    except Exception as exc:
        if connection is not None:
            connection.close()
        checker = _CELL_CHECKER
        raise StoreError("almacen no medido") from exc


def _table_columns(connection, table):
    """Obtiene las columnas de una tabla.

    Before: ``connection`` esta dentro de la transaccion de lectura.
    During: consulta el esquema SQLite.
    After: devuelve un conjunto de nombres o eleva medicion.
    """
    try:
        return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.Error as exc:
        raise MeasurementError("esquema ilegible") from exc


def _require_table(connection, table, columns):
    """Exige tabla y columnas.

    Before: ``table`` forma parte del contrato T3.
    During: comprueba la tabla sin recorrerla.
    After: no devuelve nada o eleva ``MeasurementError``.
    """
    actual = _table_columns(connection, table)
    if not actual or not set(columns) <= actual:
        raise MeasurementError("esquema incompleto")


def _status(value):
    """Normaliza un estado textual.

    Before: ``value`` procede de una fila de proyeccion.
    During: valida que no sea bool ni otro tipo.
    After: devuelve el estado casefold o eleva medicion.
    """
    if not isinstance(value, str):
        raise MeasurementError("estado no textual")
    return value.casefold()


def _git_env():
    """Construye el entorno git aislado.

    Before: el proceso hereda un entorno arbitrario.
    During: elimina variables que puedan redirigir el repositorio.
    After: devuelve una copia segura con locks opcionales desactivados.
    """
    env = {key: value for key, value in os.environ.items() if key not in GIT_ENV_KEYS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _larga(path):
    """Normaliza una ruta para acceso largo en Windows.

    Before: ``path`` es una ruta del arbol o de la custodia.
    During: resuelve la ruta y anade el prefijo Windows cuando aplica.
    After: devuelve texto apto para operaciones de ficheros.
    """
    value = os.path.abspath(os.fsdecode(path))
    if os.name == "nt" and not value.startswith("\\\\?\\"):
        return "\\\\?\\" + value
    return value


def _git(path, *args):
    """Ejecuta git con limite de tiempo.

    Before: ``path`` es un candidato a arbol.
    During: ejecuta git sin heredar redirecciones de repositorio.
    After: devuelve stdout en bytes o eleva medicion.
    """
    output, _rc = _git_rc(path, *args)
    return output


def _git_rc(path, *args, accepted=(0,)):
    """Ejecuta git y acepta codigos de salida declarados.

    Before: ``path`` y ``args`` forman una orden git de solo lectura.
    During: conserva stdout en bytes y valida el codigo permitido.
    After: devuelve ``(stdout, rc)`` o eleva medicion.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", os.fsdecode(path), *args],  # noqa: S607
            capture_output=True,
            timeout=30,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MeasurementError("git no medido") from exc
    if result.returncode not in accepted:
        raise MeasurementError("git no medido")
    return result.stdout, result.returncode


def _registry(path):
    """Carga el registro de sesiones.

    Before: ``path`` es session_registry.json.
    During: lee UTF-8 y valida una lista de objetos.
    After: devuelve las filas o eleva medicion.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (
        OSError,
        UnicodeError,
        ValueError,
        json.JSONDecodeError,
        RecursionError,
    ) as exc:
        raise RegistryError("registro no medido") from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        raise RegistryError("registro no medido")
    if not all(isinstance(item, dict) for item in data["sessions"]):
        raise RegistryError("registro no medido")
    return data["sessions"]


def _thread_id(session):
    """Extrae el identificador de hilo.

    Before: ``session`` es una fila del registro.
    During: prefiere la clave nueva y acepta la legacy.
    After: devuelve texto no vacio o ``None``.
    """
    for key in ("threadId", "thread_id"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _ticket(session):
    """Obtiene el ticket de una sesion IM.

    Before: ``session`` puede tener ``ticket`` o ``slot``.
    During: aplica la expresion acotada del contrato.
    After: devuelve el ticket normalizado o ``None``.
    """
    value = session.get("ticket")
    if isinstance(value, str) and value.strip():
        return value.strip()
    slot = session.get("slot")
    match = TICKET.search(slot) if isinstance(slot, str) else None
    return f"WOT-2026-{match.group(1)}" if match else None


def _code_class(code):
    """Obtiene la clase por prefijo.

    Before: ``code`` coincide con IM, TR o VP.
    During: toma el prefijo inicial.
    After: devuelve ``IM``, ``TR`` o ``VP``.
    """
    return code.split("-", 1)[0]


def _git_inventory(tree):
    """Mide commit, rama y rutas versionadas/no versionadas.

    Before: ``tree`` es un worktree existente.
    During: consulta HEAD, rama y status NUL sin modificar el indice.
    After: devuelve un inventario determinista.
    """
    root = Path(os.fsdecode(_git(tree, "rev-parse", "--show-toplevel").rstrip(b"\0\n")))
    if not os.path.samefile(root, tree):
        raise MeasurementError("raiz git distinta")
    commit = _git(tree, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    branch = (
        _git(tree, "rev-parse", "--abbrev-ref", "HEAD")
        .decode("utf-8", "replace")
        .strip()
    )
    status = _git(
        tree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
    )
    paths = []
    for item in status.split(b"\0"):
        if not item:
            continue
        if len(item) < 4:
            raise MeasurementError("status ilegible")
        xy = os.fsdecode(item[:2])
        name = os.fsdecode(item[3:])
        disk = Path(_larga(tree / name))
        deleted = not os.path.lexists(os.fsdecode(disk))
        if deleted and "D" not in xy:
            raise MeasurementError("ruta ausente no borrada")
        digest = None
        if not deleted:
            if not disk.is_file() or disk.is_symlink():
                raise MeasurementError("ruta no regular")
            digest = _sha256(disk)
        paths.append({"ruta": name, "XY": xy, "borrado": deleted, "sha256": digest})
    return {"commit": commit, "rama": branch, "rutas": paths}


def _sha256(path):
    """Calcula SHA-256 de un fichero.

    Before: ``path`` existe y es fichero regular.
    During: lee bytes por bloques.
    After: devuelve el digest hexadecimal.
    """
    digest = hashlib.sha256()
    try:
        with Path(_larga(path)).open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise MeasurementError("fichero ilegible") from exc
    return digest.hexdigest()


def _receipt_tickets(receipt_dirs):
    """Lee tickets de recibos legibles.

    Before: ``receipt_dirs`` contiene carpetas candidatas.
    During: ignora recibos ilegibles y solo conserva campos textuales.
    After: devuelve el conjunto de tickets.
    """
    found = set()
    for directory in receipt_dirs:
        try:
            paths = directory.glob("*.json")
        except OSError:
            continue
        for path in paths:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (
                OSError,
                UnicodeError,
                ValueError,
                json.JSONDecodeError,
                RecursionError,
            ):
                continue
            if isinstance(value, dict) and isinstance(value.get("ticket"), str):
                found.add(value["ticket"])
    return found


def _default_receipts(flight_dir):
    """Encuentra el primer ancestro con recibos.

    Before: ``flight_dir`` es una carpeta de vuelo.
    During: recorre ancestros y comprueba la carpeta canonica.
    After: devuelve una lista con cero o un directorio.
    """
    try:
        for ancestor in (flight_dir, *flight_dir.parents):
            candidate = ancestor / ".agent" / "runtime" / "integration_receipts"
            if candidate.is_dir():
                return [candidate]
    except OSError:
        return []
    return []


def _measure_run_row(status, ordinal):
    """Mide una fila de ejecucion y devuelve positivo o ceguera."""
    try:
        normalized = _status(status)
        if isinstance(ordinal, bool) or not isinstance(ordinal, (int, float)):
            raise MeasurementError("ordinal ilegible")
        return normalized not in FIN, False
    except MeasurementError:
        return False, True


def _measure_runs(connection, thread_id):
    """Mide la senal de ejecuciones.

    Before: ``connection`` esta en la transaccion de lectura.
    During: inspecciona todas las ejecuciones del hilo.
    After: devuelve ``(positiva, hay_filas)`` o eleva medicion.
    """
    _require_table(
        connection,
        "orchestration_v2_projection_runs",
        ("thread_id", "status", "ordinal", "completed_at"),
    )
    rows = connection.execute(
        "SELECT status, ordinal, completed_at FROM orchestration_v2_projection_runs WHERE thread_id = ?",
        (thread_id,),
    ).fetchall()
    blind = False
    positive = False
    for status, ordinal, _completed_at in rows:
        row_positive, row_blind = _measure_run_row(status, ordinal)
        positive = positive or row_positive
        blind = blind or row_blind
    if positive:
        return True, bool(rows)
    if blind:
        raise MeasurementError("ejecucion ilegible")
    return False, bool(rows)


def _measure_provider_row(raw):
    """Mide una fila provider y devuelve positivo o ceguera."""
    try:
        payload = _parse_json(raw, "provider ilegible")
        tasks = payload.get("pendingBackgroundTasks")
        if not isinstance(tasks, list):
            raise MeasurementError("tareas sin dato")
        return bool(tasks), False
    except MeasurementError:
        return False, True


def _measure_provider(connection, thread_id, has_runs):
    """Mide todas las filas provider del hilo.

    Before: ``has_runs`` indica si el hilo tiene ejecuciones.
    During: valida ``pendingBackgroundTasks`` en cada payload.
    After: devuelve si hay trabajo o eleva medicion.
    """
    _require_table(
        connection,
        "orchestration_v2_projection_provider_threads",
        ("thread_id", "payload_json"),
    )
    rows = connection.execute(
        "SELECT payload_json FROM orchestration_v2_projection_provider_threads WHERE thread_id = ?",
        (thread_id,),
    ).fetchall()
    if has_runs and not rows:
        raise MeasurementError("provider sin filas")
    blind = False
    positive = False
    for (raw,) in rows:
        row_positive, row_blind = _measure_provider_row(raw)
        positive = positive or row_positive
        blind = blind or row_blind
    if positive:
        return True
    if blind:
        raise MeasurementError("provider ilegible")
    return False


def _measure_subagents(connection, thread_id):
    """Mide hijos app-owned y sus ejecuciones.

    Before: ``thread_id`` identifica el padre.
    During: consulta hijos y la ultima ejecucion de cada uno.
    After: devuelve si algun hijo sigue trabajando o eleva medicion.
    """
    _require_table(
        connection,
        "orchestration_v2_projection_subagents",
        (
            "thread_id",
            "child_thread_id",
            "origin",
            "status",
            "completion_delivery_state",
        ),
    )
    rows = connection.execute(
        "SELECT child_thread_id, origin, status, completion_delivery_state FROM orchestration_v2_projection_subagents WHERE thread_id = ?",
        (thread_id,),
    ).fetchall()
    blind = False
    positive = False
    for child_id, origin, child_status, delivery in rows:
        try:
            if origin != "app_owned":
                continue
            state = _status(child_status)
            if delivery not in (
                None,
                "pending",
                "claimed",
                "delivered",
                "acknowledged",
                "disposed",
            ):
                raise MeasurementError("entrega ilegible")
            positive = (
                positive or state not in FIN or delivery in {"pending", "claimed"}
            )
            if isinstance(child_id, str) and child_id:
                child_rows = connection.execute(
                    "SELECT status FROM orchestration_v2_projection_runs WHERE thread_id = ? ORDER BY ordinal DESC",
                    (child_id,),
                ).fetchall()
                if child_rows and _status(child_rows[0][0]) not in FIN:
                    positive = True
        except (MeasurementError, sqlite3.Error, TypeError, ValueError):
            blind = True
    if positive:
        return True
    if blind:
        raise MeasurementError("subagente ilegible")
    return False


def _measure_runtime_requests(connection, thread_id):
    """Mide peticiones runtime sin resolver.

    Before: ``thread_id`` identifica el hilo.
    During: consulta peticiones con ``resolved_at IS NULL``.
    After: devuelve si existe una peticion abierta.
    """
    _require_table(
        connection,
        "orchestration_v2_projection_runtime_requests",
        ("thread_id", "resolved_at"),
    )
    return bool(
        connection.execute(
            "SELECT 1 FROM orchestration_v2_projection_runtime_requests WHERE thread_id = ? AND resolved_at IS NULL LIMIT 1",
            (thread_id,),
        ).fetchone()
    )


def _measure_scheduled(connection, thread_id):
    """Mide tareas programadas activas.

    Before: ``thread_id`` identifica el hilo.
    During: consulta ``enabled = 1``.
    After: devuelve si existe una tarea activa.
    """
    _require_table(connection, "scheduled_tasks", ("thread_id", "enabled"))
    return bool(
        connection.execute(
            "SELECT 1 FROM scheduled_tasks WHERE thread_id = ? AND enabled = 1 LIMIT 1",
            (thread_id,),
        ).fetchone()
    )


def _signal_state(connection, thread_id):
    """Mide todas las senales de trabajo vivo de un hilo.

    Before: ``connection`` esta en una transaccion y ``thread_id`` es valido.
    During: ejecuta cada senal aunque otra este ciega.
    After: una positiva domina las cegueras; sin positivas, una ceguera eleva medicion.
    """
    checks = (
        ("ejecucion activa", None),
        ("tarea en segundo plano", None),
        ("hijo trabajando", lambda: _measure_subagents(connection, thread_id)),
        ("peticion abierta", lambda: _measure_runtime_requests(connection, thread_id)),
        ("tarea programada", lambda: _measure_scheduled(connection, thread_id)),
    )
    blind = False
    positive_reason = None
    has_runs = None
    for index, (reason, check) in enumerate(checks):
        try:
            if index == 0:
                positive, has_runs = _measure_runs(connection, thread_id)
            elif index == 1:
                positive = _measure_provider(connection, thread_id, bool(has_runs))
            else:
                positive = check()
        except (
            MeasurementError,
            sqlite3.Error,
            OSError,
            TypeError,
            ValueError,
            AttributeError,
            KeyError,
        ):
            blind = True
            continue
        if positive:
            positive_reason = positive_reason or reason
    if positive_reason is not None:
        return True, positive_reason
    if blind:
        raise MeasurementError("senal no medida")
    return False, None


def esta_viva(store, thread_id):
    """Devuelve true solo ante una senal positiva medida.

    Before: ``store`` y ``thread_id`` identifican una sesion T3.
    During: ejecuta una medicion aislada y cierra siempre la conexion.
    After: devuelve ``True`` solo si alguna senal es positiva.
    """
    connection = None
    try:
        connection, _, _ = _store_lookup(store)
        value, _ = _signal_state(connection, thread_id)
        return value
    except Exception:
        return False
    finally:
        if connection is not None:
            connection.close()


def _session_class(code, role):
    """Deriva la clase por codigo y usa el puesto solo como respaldo."""
    if isinstance(code, str) and code.startswith(("IM-", "TR-")):
        return code[:2]
    return {"implantacion": "IM", "triaje": "TR"}.get(role, "TR")


def _session_rows(flight_dir, connection, settled):  # noqa: C901
    """Construye la lista de sesiones de primer nivel.

    Before: registro y T3 estan abiertos en una pasada.
    During: fusiona filas por hilo y agrega VP por titulo.
    After: devuelve sesiones unicas y datos de hilos no registrados.
    """
    sessions = _registry(flight_dir / "session_registry.json")
    selected = {}
    for item in sessions:
        code = item.get("code")
        role = item.get("role")
        if not (
            role in ("implantacion", "triaje")
            or (isinstance(code, str) and code.startswith(("IM-", "TR-")))
        ):
            continue
        if not isinstance(code, str) or not code:
            code = "IM-UNKNOWN" if role == "implantacion" else "TR-UNKNOWN"
        thread_id = _thread_id(item)
        if thread_id is None:
            if str(item.get("status", "")).startswith("ACTIVA"):
                selected[f"missing:{len(selected)}"] = {
                    "codigo": code,
                    "clase": _session_class(code, role),
                    "session": item,
                    "thread": "?",
                    "pre_error": "hilo activo ausente",
                }
            continue
        selected[thread_id] = {
            "codigo": code,
            "clase": _session_class(code, role),
            "session": item,
            "thread": thread_id,
        }
    _require_table(
        connection,
        "orchestration_v2_projection_threads",
        ("thread_id", "title", "payload_json", "archived_at", "deleted_at"),
    )
    vp_rows = connection.execute(
        "SELECT thread_id, title, payload_json, archived_at, deleted_at FROM orchestration_v2_projection_threads WHERE title LIKE 'VP-%' AND archived_at IS NULL AND deleted_at IS NULL"
    ).fetchall()
    for thread_id, title, raw, _archived, _deleted in vp_rows:
        if not isinstance(title, str) or not COPIA.match(title):
            continue
        try:
            payload = _parse_json(raw, "payload VP ilegible")
        except MeasurementError:
            selected[thread_id] = {
                "codigo": COPIA.match(title).group(0),
                "clase": "VP",
                "session": {},
                "thread": thread_id,
                "pre_error": "payload VP ilegible",
            }
            continue
        lineage = payload.get("lineage")
        if isinstance(lineage, dict) and lineage.get("parentThreadId") is not None:
            continue
        try:
            if settled(thread_id):
                continue
        except Exception:
            selected[thread_id] = {
                "codigo": COPIA.match(title).group(0),
                "clase": "VP",
                "session": {},
                "thread": thread_id,
                "pre_error": "asentamiento ilegible",
            }
            continue
        code = COPIA.match(title).group(0)
        selected[thread_id] = {
            "codigo": code,
            "clase": "VP",
            "session": {},
            "thread": thread_id,
            "payload": payload,
        }
    result = []
    for item in selected.values():
        row = connection.execute(
            "SELECT payload_json, archived_at, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (item["thread"],),
        ).fetchone()
        if row is None:
            if str(item["session"].get("status", "")).startswith("ACTIVA"):
                item["pre_error"] = "hilo activo no existe"
                result.append(item)
            continue
        try:
            payload = _parse_json(row[0], "payload hilo ilegible")
        except MeasurementError:
            item["pre_error"] = "payload hilo ilegible"
            result.append(item)
            continue
        lineage = payload.get("lineage")
        if (
            row[1] is not None
            or row[2] is not None
            or (isinstance(lineage, dict) and lineage.get("parentThreadId") is not None)
        ):
            continue
        try:
            if settled(item["thread"]):
                continue
        except Exception:
            item["pre_error"] = "asentamiento ilegible"
            result.append(item)
            continue
        item["payload"] = payload
        result.append(item)
    return result


def _classify_one(item, connection, motor_root, receipt_dirs, now, flight_dir):
    """Clasifica una sesion aislando errores de su propia fila.

    Before: ``item`` procede de una lista seleccionada.
    During: contiene la medicion en un limite de excepciones por sesion.
    After: devuelve ASENTAR, ESPERA, PAUSADA, VIVA o NO_MEDIDO sin cegar
        hermanas; PAUSADA sustituye solo ESPERA o ASENTAR, y una VP sin su
        fichero de cierre se queda en ESPERA.
    """
    if item.get("pre_error"):
        return Resultado(
            "NO_MEDIDO",
            item["codigo"],
            item["thread"],
            item["clase"],
            item["pre_error"],
            None,
            False,
        )
    try:
        result = _classify_one_impl(
            item, connection, motor_root, receipt_dirs, now, flight_dir
        )
        if item.get("session", {}).get("status") == "PAUSADA" and result.estado in {
            "ESPERA",
            "ASENTAR",
        }:
            return dataclasses.replace(
                result,
                estado="PAUSADA",
                motivo=_paused_motive(item.get("session", {}).get("pausa")),
                pendiente=False,
            )
        if result.clase == "VP" and result.estado == "ASENTAR":
            return _vp_sin_cierre(result, flight_dir)
        return result
    except (
        MeasurementError,
        sqlite3.Error,
        OSError,
        TypeError,
        ValueError,
        AttributeError,
        KeyError,
    ):
        return Resultado(
            "NO_MEDIDO",
            item["codigo"],
            item["thread"],
            item["clase"],
            "sesion no medida",
            None,
            False,
        )


def _vp_sin_cierre(result, flight_dir):
    """Deja en ESPERA una VP que nadie ha declarado cerrada.

    Before: ``result`` es una VP que por su arbol se podria asentar.
    During: busca ``diseno/vp<n>/CIERRE_VP<n>.md`` en la carpeta del vuelo; el
        arbol no dice si le queda una entrega en la cola o un ticket sin empezar.
    After: devuelve ``result`` si el fichero esta; si no, ESPERA no pendiente.
    """
    number = re.search(r"\d+", result.codigo).group(0)
    marker = flight_dir / "diseno" / f"vp{number}" / f"CIERRE_VP{number}.md"
    if marker.is_file():
        return result
    return dataclasses.replace(
        result,
        estado="ESPERA",
        motivo=f"{result.motivo}; sin {marker.name}",
        pendiente=False,
    )


def _paused_motive(pause):
    """Format pause metadata or return its fail-closed diagnostic.

    Before: ``pause`` is the untrusted pause field from a registry row.
    During: require non-empty wait text, a list of non-empty text tickets, and
        a non-empty textual start timestamp, collapsing whitespace in output.
    After: return one stable single-line motive without raising exceptions.
    """
    if not isinstance(pause, dict):
        return "sin dato de que espera"
    espera = pause.get("espera")
    tickets = pause.get("tickets")
    desde = pause.get("desde")
    if (
        not isinstance(espera, str)
        or not espera.strip()
        or not isinstance(tickets, list)
        or any(not isinstance(ticket, str) or not ticket.strip() for ticket in tickets)
        or not isinstance(desde, str)
        or not desde.strip()
    ):
        return "sin dato de que espera"
    details = [f"espera {' '.join(espera.split())}"]
    if tickets:
        details.append(
            f"tickets {', '.join(' '.join(ticket.split()) for ticket in tickets)}"
        )
    details.append(f"desde {' '.join(desde.split())}")
    return "; ".join(details)


def _sin_completar(item, completed_at, now, flight_dir):
    """Clasifica una sesion cuya ultima ejecucion no acabo completed.

    Before: ``item`` representa una sesion seleccionada y ``completed_at`` es
        la fecha de su ultima ejecucion terminal.
    During: mide la antiguedad, el arbol apuntado y la custodia vigente.
    After: devuelve ESPERA o NO_MEDIDO sin efectos laterales.
    """
    datos = (item["codigo"], item["thread"], item["clase"])
    motivo = "ultima ejecucion no completada"
    try:
        quiet = now - _iso_seconds(completed_at)
    except MeasurementError:
        return Resultado("ESPERA", *datos, motivo, None, False)
    minutes = quiet / 60.0
    path = item["payload"].get("worktreePath")
    if quiet < SOSIEGO or not isinstance(path, str) or not path:
        return Resultado("ESPERA", *datos, motivo, minutes, False)
    try:
        inventory = _git_inventory(Path(path))
    except (MeasurementError, OSError, ValueError):
        return Resultado("NO_MEDIDO", *datos, "arbol no medido", minutes, False)
    if not inventory["rutas"]:
        return Resultado("ESPERA", *datos, motivo, minutes, False)
    if _custody_valid(flight_dir, datos[0], datos[1], Path(path), inventory):
        return Resultado(
            "ESPERA", *datos, f"{motivo}; custodia vigente", minutes, False
        )
    texto = f"{len(inventory['rutas'])} rutas sin commit: guardar copia; {motivo}"
    return Resultado("ESPERA", *datos, texto, minutes, minutes >= 30)


def _classify_one_impl(item, connection, motor_root, receipt_dirs, now, flight_dir):  # noqa: C901
    """Clasifica una sesion ya seleccionada.

    Before: ``item`` representa un hilo existente y no asentado.
    During: mide actividad, espera y estado del arbol.
    After: devuelve ``Resultado`` en los estados VIVA, NO_MEDIDO, ESPERA o
        ASENTAR sin efectos laterales; una ejecucion no completada delega en
        ``_sin_completar`` y la sustitucion por PAUSADA se hace en
        ``_classify_one``.
    """
    thread_id = item["thread"]
    code = item["codigo"]
    cls = item["clase"]
    try:
        alive, signal = _signal_state(connection, thread_id)
    except (MeasurementError, sqlite3.Error, OSError, TypeError, ValueError):
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "senal no medida", None, False
        )
    if alive:
        return Resultado(
            "VIVA", code, thread_id, cls, signal or "trabajo activo", None, False
        )
    run_rows = connection.execute(
        "SELECT status, ordinal, completed_at FROM orchestration_v2_projection_runs WHERE thread_id = ? ORDER BY ordinal DESC",
        (thread_id,),
    ).fetchall()
    if not run_rows:
        return Resultado("ESPERA", code, thread_id, cls, "sin ejecuciones", None, False)
    status, _, completed_at = run_rows[0]
    try:
        status = _status(status)
    except MeasurementError:
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "ultima ejecucion no medida", None, False
        )
    if status != "completed":
        return _sin_completar(item, completed_at, now, flight_dir)
    try:
        quiet = now - _iso_seconds(completed_at)
    except MeasurementError:
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "ultima ejecucion no medida", None, False
        )
    minutes = quiet / 60.0
    if quiet < SOSIEGO:
        return Resultado(
            "ESPERA", code, thread_id, cls, "recien acabada", minutes, False
        )
    path = item["payload"].get("worktreePath")
    if not isinstance(path, str) or not path:
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "arbol no medido", minutes, False
        )
    try:
        inventory = _git_inventory(Path(path))
    except (MeasurementError, OSError, ValueError):
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "arbol no medido", minutes, False
        )
    if inventory["rutas"]:
        if _custody_valid(flight_dir, code, thread_id, Path(path), inventory):
            return Resultado(
                "ASENTAR", code, thread_id, cls, "custodia vigente", minutes, True
            )
        return Resultado(
            "ESPERA",
            code,
            thread_id,
            cls,
            f"{len(inventory['rutas'])} rutas sin commit: guardar copia",
            minutes,
            minutes >= 30,
        )
    if motor_root is None and cls in {"IM", "VP"}:
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "motor no medido", minutes, False
        )
    if cls == "IM":
        ticket = _ticket(item["session"])
        if ticket in _receipt_tickets(receipt_dirs):
            return Resultado(
                "ASENTAR", code, thread_id, cls, "recibo de integracion", minutes, True
            )
        try:
            head = (
                _git(Path(motor_root), "rev-parse", "HEAD")
                .decode("ascii", "strict")
                .strip()
            )
            cherry = _git(Path(motor_root), "cherry", head, inventory["commit"]).decode(
                "utf-8", "replace"
            )
        except (MeasurementError, UnicodeError):
            return Resultado(
                "NO_MEDIDO", code, thread_id, cls, "motor no medido", minutes, False
            )
        if any(line.startswith("+") for line in cherry.splitlines()):
            return Resultado(
                "ASENTAR", code, thread_id, cls, "commit propio", minutes, True
            )
        return Resultado(
            "ESPERA", code, thread_id, cls, "sin commit propio", minutes, False
        )
    if cls == "TR":
        number = re.search(r"\d+", code).group(0)
        marker = flight_dir / "diseno" / f"tr{number}" / f"LISTO_TR{number}.md"
        return (
            Resultado("ASENTAR", code, thread_id, cls, "LISTO", minutes, True)
            if marker.is_file()
            else Resultado("ESPERA", code, thread_id, cls, "sin LISTO", minutes, False)
        )
    try:
        head = (
            _git(Path(motor_root), "rev-parse", "HEAD")
            .decode("ascii", "strict")
            .strip()
        )
        _output, ancestor_rc = _git_rc(
            motor_root,
            "merge-base",
            "--is-ancestor",
            inventory["commit"],
            head,
            accepted=(0, 1),
        )
        if ancestor_rc == 0:
            return Resultado(
                "ASENTAR", code, thread_id, cls, "antepasada del motor", minutes, True
            )
        if ancestor_rc not in (1,):
            raise MeasurementError("ancestria no medida")
        cherry = _git(Path(motor_root), "cherry", head, inventory["commit"]).decode(
            "utf-8", "replace"
        )
        signs = [
            line[:1] for line in cherry.splitlines() if line.startswith(("+", "-"))
        ]
        if signs and all(sign == "-" for sign in signs):
            return Resultado(
                "ASENTAR", code, thread_id, cls, "todo integrado", minutes, True
            )
        return Resultado(
            "ESPERA",
            code,
            thread_id,
            cls,
            f"{len([line for line in cherry.splitlines() if line.startswith('+')])} commits sin integrar",
            minutes,
            False,
        )
    except (MeasurementError, subprocess.TimeoutExpired, OSError):
        return Resultado(
            "NO_MEDIDO", code, thread_id, cls, "motor no medido", minutes, False
        )


def linea(result):
    """Formatea un resultado ASCII.

    Before: ``result`` es una clasificacion.
    During: escapa caracteres no ASCII.
    After: devuelve una linea estable para CLI.
    """
    minutes = "?" if result.minutos is None else str(int(result.minutos))
    text = f"{result.estado} {result.codigo} hilo={result.hilo} parada={minutes}min motivo={result.motivo}"
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _custody_path(flight_dir, code, now):
    """Devuelve la carpeta de custodia.

    Before: ``flight_dir`` es la raiz del vuelo.
    During: usa una marca UTC compacta.
    After: devuelve temporal y destino.
    """
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = flight_dir / "diseno" / "custodia"
    return base, base / f".{code}_{stamp}.tmp", base / f"{code}_{stamp}"


def _copy_one(source, target):
    """Copia un fichero y verifica su digest.

    Before: ``source`` es fichero regular.
    During: copia bytes sin seguir enlaces.
    After: devuelve el digest de la copia.
    """
    source = Path(_larga(source))
    target = Path(_larga(target))
    if source.is_symlink() or not source.is_file():
        raise MeasurementError("ruta no regular")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target, follow_symlinks=False)
    return _sha256(target)


def _custody_valid(flight_dir, code, thread_id, tree, inventory):
    """Comprueba una custodia vigente.

    Before: ``inventory`` es el estado actual del arbol.
    During: valida manifiestos y copias byte a byte.
    After: devuelve true solo ante igualdad completa.
    """
    folder = flight_dir / "diseno" / "custodia"
    try:
        candidates = sorted(folder.glob(f"{code}_*/MANIFIESTO.json"))
    except OSError:
        return False
    for path in candidates:
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if (
                manifest.get("version") != 1
                or manifest.get("codigo") != code
                or manifest.get("hilo") != thread_id
                or Path(manifest.get("arbol", "")).resolve() != tree.resolve()
            ):
                continue
            if (
                manifest.get("commit") != inventory["commit"]
                or manifest.get("rama") != inventory["rama"]
                or manifest.get("rutas") != inventory["rutas"]
            ):
                continue
            root = path.parent / "arbol"
            for item in inventory["rutas"]:
                if (
                    not item["borrado"]
                    and _sha256(root / item["ruta"]) != item["sha256"]
                ):
                    raise OSError("copia cambiada")
            return True
        except (
            OSError,
            UnicodeError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
            MeasurementError,
        ):
            continue
    return False


def _make_custody(flight_dir, code, result, tree, inventory, now):
    """Crea una custodia atomica y revalidada.

    Before: la sesion no esta viva, el arbol tiene cambios y no existe destino.
    During: copia cada ruta, escribe manifiesto y repite inventario.
    After: devuelve true solo si la carpeta final es vigente.
    """
    base, temporary, destination = _custody_path(flight_dir, code, now)
    base.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return False
    try:
        temporary.mkdir(parents=False)
        copied = temporary / "arbol"
        for item in inventory["rutas"]:
            if item["borrado"]:
                continue
            source = tree / item["ruta"]
            target = copied / item["ruta"]
            digest = _copy_one(source, target)
            if digest != item["sha256"]:
                raise MeasurementError("copia no fiel")
        for item in inventory["rutas"]:
            if not item["borrado"] and _sha256(copied / item["ruta"]) != item["sha256"]:
                raise MeasurementError("copia no fiel")
        if _git_inventory(tree) != inventory:
            raise MeasurementError("inventario cambiante")
        manifest = {
            "version": 1,
            "codigo": code,
            "hilo": result.hilo,
            "arbol": os.fsdecode(tree),
            "commit": inventory["commit"],
            "rama": inventory["rama"],
            "fecha": now,
            "rutas": inventory["rutas"],
        }
        manifest_path = Path(_larga(temporary / "MANIFIESTO.json"))
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=True, sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )
        reread = json.loads(manifest_path.read_text(encoding="utf-8"))
        if reread != manifest:
            raise MeasurementError("manifiesto ilegible")
        temporary.rename(destination)
        return True
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        MeasurementError,
    ):
        shutil.rmtree(Path(_larga(temporary)), ignore_errors=True)
        return False


def _measure(flight_dir, store, motor_root, receipt_dirs, now):
    """Mide todas las sesiones en una conexion.

    Before: rutas y reloj ya estan resueltos.
    During: abre una sola conexion y clasifica cada sesion.
    After: devuelve resultados o un resultado global de almacen/registro.
    """
    connection = None
    try:
        connection, _, settled = _store_lookup(store)
        rows = _session_rows(flight_dir, connection, settled)
        return [
            _classify_one(item, connection, motor_root, receipt_dirs, now, flight_dir)
            for item in rows
        ]
    except RegistryError:
        code = "REGISTRO"
        return [
            Resultado(
                "NO_MEDIDO", code, "?", code, "medicion no disponible", None, False
            )
        ]
    except (MeasurementError, sqlite3.Error, OSError, TypeError, ValueError):
        code = "ALMACEN"
        return [
            Resultado(
                "NO_MEDIDO", code, "?", code, "medicion no disponible", None, False
            )
        ]
    finally:
        if connection is not None:
            connection.close()


def revisa(flight_dir, store, motor_root, receipts_dirs, puesto=None, ahora=None):
    """Clasifica las sesiones visibles para un puesto.

    Before: ``flight_dir`` y ``store`` son recursos del vuelo.
    During: mide con el reloj ``ahora`` y aplica el filtro de puesto.
    After: devuelve ``(resultados, rc)`` con rc 2, 1 o 0.
    """
    now = time.time() if ahora is None else ahora
    flight = Path(flight_dir)
    store_path = Path(store)
    motor = Path(motor_root) if motor_root is not None else None
    receipt_dirs = [Path(item) for item in receipts_dirs]
    results = _measure(flight, store_path, motor, receipt_dirs, now)
    visible = []
    for result in results:
        if puesto in ("coordinadora", "supervisora") and result.codigo not in {
            "REGISTRO",
            "ALMACEN",
        }:
            own = (puesto == "supervisora" and result.clase == "TR") or (
                puesto == "coordinadora" and result.clase in {"IM", "VP"}
            )
            if result.estado == "PAUSADA":
                if not own:
                    continue
                visible.append(result)
                continue
            old = result.minutos is None or result.minutos >= 30
            if not own and not old:
                continue
        visible.append(result)
    rc = (
        2
        if any(item.estado == "NO_MEDIDO" for item in visible)
        else 1
        if any(item.pendiente for item in visible)
        else 0
    )
    return visible, rc


def _select_code(results, code):
    """Selecciona un codigo de una medicion.

    Before: ``results`` es la salida completa de ``revisa``.
    During: busca coincidencias exactas.
    After: devuelve una fila o eleva medicion por desconocida/ambigua.
    """
    matches = [item for item in results if item.codigo == code]
    if len(matches) != 1:
        raise MeasurementError("codigo desconocido")
    return matches[0]


def _tras_custodia(item, connection, now, flight, creada):
    """Reclasifica una sesion despues de asegurar su custodia.

    Before: ``item`` identifica una sesion con custodia creada o vigente.
    During: clasifica por la ruta publica, incluyendo la sustitucion PAUSADA.
    After: devuelve ``(rc, linea)`` coherente con la clasificacion actual.
    """
    despues = _classify_one(item, connection, None, [], now, flight)
    if despues.estado == "ESPERA" and "guardar copia" in despues.motivo:
        return 1, linea(despues)
    if creada:
        despues = dataclasses.replace(
            despues, motivo=f"custodia creada; {despues.motivo}"
        )
    return 0, linea(despues)


def _custody_action(flight, store, code, now):
    """Ejecuta la ruta independiente de ``--custodia``.

    Before: ``code`` identifica una sesion registrada.
    During: mide vivacidad, inventario y copia sin exigir diez minutos de espera.
    After: devuelve ``(rc, linea)`` con rc 0, 1 o 2 y el estado reclasificado
        cuando la custodia queda creada o ya estaba vigente.
    """
    connection = None
    try:
        connection, _, settled = _store_lookup(store)
        items = _session_rows(flight, connection, settled)
        matches = [candidate for candidate in items if candidate["codigo"] == code]
        if len(matches) != 1:
            return 2, "NO_MEDIDO codigo desconocido"
        item = matches[0]
        alive, reason = _signal_state(connection, item["thread"])
        if alive:
            return 1, linea(
                Resultado(
                    "VIVA",
                    code,
                    item["thread"],
                    item["clase"],
                    reason or "trabajo activo",
                    None,
                    False,
                )
            )
        payload = item.get("payload", {})
        path = payload.get("worktreePath")
        if not isinstance(path, str) or not path:
            return 2, linea(
                Resultado(
                    "NO_MEDIDO",
                    code,
                    item["thread"],
                    item["clase"],
                    "arbol no medido",
                    None,
                    False,
                )
            )
        tree = Path(path)
        inventory = _git_inventory(tree)
        if not inventory["rutas"]:
            return 1, linea(
                Resultado(
                    "ESPERA",
                    code,
                    item["thread"],
                    item["clase"],
                    "arbol limpio",
                    None,
                    False,
                )
            )
        result = Resultado(
            "ESPERA", code, item["thread"], item["clase"], "guardar copia", None, False
        )
        if _custody_valid(flight, code, item["thread"], tree, inventory):
            return _tras_custodia(item, connection, now, flight, False)
        if _make_custody(flight, code, result, tree, inventory, now):
            return _tras_custodia(item, connection, now, flight, True)
        return 2, linea(
            Resultado(
                "NO_MEDIDO",
                code,
                item["thread"],
                item["clase"],
                "custodia no creada",
                None,
                False,
            )
        )
    except (
        MeasurementError,
        sqlite3.Error,
        OSError,
        TypeError,
        ValueError,
        AttributeError,
        KeyError,
    ):
        return 2, "NO_MEDIDO codigo no medido"
    finally:
        if connection is not None:
            connection.close()


def _settled_code(flight, store, code):
    """Busca un codigo que ya no aparece en la lista operativa.

    Before: ``code`` no fue seleccionado por ``revisa``.
    During: inspecciona el registro y usa el lookup canonico de T3.
    After: devuelve un resultado ``ASENTADA`` o ``None``.
    """
    connection = None
    try:
        sessions = _registry(flight / "session_registry.json")
        session = next((item for item in sessions if item.get("code") == code), None)
        connection, _, settled = _store_lookup(store)
        thread = _thread_id(session) if session is not None else None
        if thread is not None:
            row = connection.execute(
                "SELECT archived_at, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                (thread,),
            ).fetchone()
            if row is not None and (
                row[0] is not None or row[1] is not None or settled(thread)
            ):
                return Resultado(
                    "ASENTADA", code, thread, code[:2], "ya asentada", None, False
                )
        if code.startswith("VP-"):
            rows = connection.execute(
                "SELECT thread_id, title, payload_json, archived_at, deleted_at FROM orchestration_v2_projection_threads WHERE title LIKE 'VP-%'"
            ).fetchall()
            candidates = []
            for candidate_thread, title, raw, archived, deleted in rows:
                match = COPIA.match(title) if isinstance(title, str) else None
                if match is None or match.group(0) != code:
                    continue
                payload = _parse_json(raw, "payload VP ilegible")
                lineage = payload.get("lineage")
                if (
                    isinstance(lineage, dict)
                    and lineage.get("parentThreadId") is not None
                ):
                    continue
                candidates.append((candidate_thread, archived, deleted))
            if candidates and all(
                archived is not None or deleted is not None or settled(candidate_thread)
                for candidate_thread, archived, deleted in candidates
            ):
                return Resultado(
                    "ASENTADA", code, candidates[0][0], "VP", "ya asentada", None, False
                )
    except Exception:
        return None
    finally:
        if connection is not None:
            connection.close()
    return None


def _arg_parser():
    """Construye el parser del CLI.

    Before: no requiere estado externo.
    During: declara opciones mutuamente excluyentes.
    After: devuelve ``ArgumentParser``.
    """
    parser = argparse.ArgumentParser(description="Clasifica sesiones para asentamiento")
    parser.add_argument("--flight-dir", required=True)
    parser.add_argument("--motor-root", required=True)
    parser.add_argument(
        "--store",
        default=_default_store(),
    )
    parser.add_argument("--receipts-dir", action="append")
    parser.add_argument("--puesto", choices=("coordinadora", "supervisora"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--code")
    group.add_argument("--custodia")
    return parser


def main(argv=None):  # noqa: C901
    """Ejecuta el CLI de asentamiento.

    Before: ``argv`` contiene rutas y opcionalmente ``--code`` o ``--custodia``.
    During: mide fail-closed y crea custodia solo tras validacion completa.
    After: devuelve 0/1/2/3 segun el contrato del encargo.
    """
    try:
        args = _arg_parser().parse_args(argv)
        flight = Path(args.flight_dir)
        ahora = time.time()
        receipts = (
            [Path(item) for item in args.receipts_dir]
            if args.receipts_dir
            else _default_receipts(flight)
        )
        if args.custodia:
            custody_rc, custody_line = _custody_action(
                flight, Path(args.store), args.custodia, ahora
            )
            print(custody_line)
            return custody_rc
        results, rc = revisa(
            flight,
            Path(args.store),
            Path(args.motor_root),
            receipts,
            None if args.code else args.puesto,
        )
        if args.code:
            try:
                result = _select_code(results, args.code)
            except MeasurementError:
                result = _settled_code(flight, Path(args.store), args.code)
                if result is not None:
                    print(linea(result))
                    return 3
                print("NO_MEDIDO codigo desconocido")
                return 2
            if result.estado == "NO_MEDIDO":
                print(linea(result))
                return 2
            if result.estado == "VIVA":
                print(linea(result))
                return 1
            if result.estado == "ASENTAR":
                print(linea(result))
                return 0
            print(linea(result))
            return 1
        for item in results:
            print(linea(item))
        return rc
    except SystemExit:
        raise
    except Exception as exc:
        print(f"ASIENTO_ROTO: {type(exc).__name__}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
