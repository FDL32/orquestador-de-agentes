"""Resuelve la identidad T3 de un transcript de Claude Code.

Before: se reciben un ``thread_id``, el almacen SQLite de T3 y ``claude_home``.
During: se abre el almacen con el lector canónico de solo lectura, se valida el
    esquema, se une el hilo al provider thread y se localiza el transcript por
    ``nativeId`` sin imprimir payloads ni contenido privado.
After: se devuelve siempre un diccionario estable con una razón tipada cuando la
    identidad no puede resolverse; el lector nunca modifica el almacen.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any


THREADS_TABLE = "orchestration_v2_projection_threads"
PROVIDER_THREADS_TABLE = "orchestration_v2_projection_provider_threads"
EXPECTED_COLUMNS = {
    THREADS_TABLE: {"thread_id", "active_provider_thread_id"},
    PROVIDER_THREADS_TABLE: {"provider_thread_id", "driver", "payload_json"},
}


def _load_sibling(name: str) -> Any:
    """Carga un módulo de ``scripts/flight`` sin importar hermanos globalmente.

    Before: ``name`` identifica un módulo vecino de este archivo.
    During: crea una especificación desde la ruta física del sibling y ejecuta su
        loader, igual que el patrón de ``ctx_tick.py``.
    After: devuelve el módulo cargado o propaga un error de importación.
    """
    path = Path(__file__).resolve().with_name(name)
    spec = importlib.util.spec_from_file_location(f"ctx_identity_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _empty_result() -> dict[str, Any]:
    """Construye la forma pública estable de un resultado no resuelto."""
    return {
        "native_id": None,
        "driver": None,
        "strength": None,
        "thread_status": None,
        "transcript_path": None,
        "project_dir": None,
        "fuente": None,
        "motivo": None,
    }


def _fail(result: dict[str, Any], reason: str) -> dict[str, Any]:
    """Asigna una razón fail-closed sin alterar datos ya derivados."""
    result["motivo"] = reason
    return result


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str] | None:
    """Lee columnas mediante ``PRAGMA table_info`` y traduce errores a ``None``."""
    try:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return None
    return {str(row[1]) for row in rows}


def _payload_identity(payload_json: object) -> tuple[dict[str, Any] | None, str | None]:
    """Extrae ``nativeThreadRef`` sin devolver el payload al llamador."""
    if not isinstance(payload_json, str):
        return None, "identidad_debil"
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, "identidad_debil"
    reference = payload.get("nativeThreadRef") if isinstance(payload, dict) else None
    if not isinstance(reference, dict):
        return None, "identidad_debil"
    return reference, None


def _native_uuid(native_id: object) -> bool:
    """Valida un UUID mediante ``uuid.UUID(str(...))`` sin aceptar valores nulos."""
    if native_id is None:
        return False
    try:
        uuid.UUID(str(native_id))
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def _shared_native_id(connection: sqlite3.Connection, native_id: str) -> bool:
    """Detecta el mismo nativeId en más de un provider thread Claude."""
    try:
        rows = connection.execute(
            "SELECT provider_thread_id, payload_json "
            "FROM orchestration_v2_projection_provider_threads WHERE driver = ?",
            ("claudeAgent",),
        ).fetchall()
    except sqlite3.Error:
        return True
    provider_ids: set[object] = set()
    for row in rows:
        reference, reason = _payload_identity(row[1])
        if reason is not None or reference is None:
            continue
        candidate = reference.get("nativeId")
        if str(candidate) == native_id:
            provider_ids.add(row[0])
    return len(provider_ids) > 1


def resolve(  # noqa: C901
    thread_id: str, store_path: str | Path, claude_home: str | Path
) -> dict:
    """Resuelve un hilo T3 a exactamente un transcript Claude.

    Before: ``thread_id`` identifica el hilo solicitado y las rutas apuntan al
        almacen T3 y al home de Claude suministrados por el invocador.
    During: aplica validación de esquema, join, driver/strength/UUID, detección de
        identidad compartida y búsqueda de transcript bajo ``projects``.
    After: devuelve las nueve claves del contrato, con ``motivo`` tipado en todo
        fallo; no deja conexiones abiertas ni expone payloads.
    """
    result = _empty_result()
    if not isinstance(thread_id, str) or not thread_id:
        return _fail(result, "hilo_desconocido")
    if claude_home is None or (
        isinstance(claude_home, str) and not claude_home.strip()
    ):
        return _fail(result, "home_desconocido")
    if store_path is None or (isinstance(store_path, str) and not store_path.strip()):
        return _fail(result, "sin_store")
    try:
        database = Path(store_path)
        home = Path(claude_home)
    except (TypeError, ValueError):
        return _fail(result, "home_desconocido")
    if database is None or not database.is_file():
        return _fail(result, "sin_store")

    try:
        reader = _load_sibling("verify_user_authorization.py")
        connection = reader.open_store_ro(database)
    except Exception:
        return _fail(result, "sin_store")

    try:
        columns: dict[str, set[str] | None] = {
            table: _table_columns(connection, table) for table in EXPECTED_COLUMNS
        }
        if any(
            columns[table] is None
            or not EXPECTED_COLUMNS[table].issubset(columns[table] or set())
            for table in EXPECTED_COLUMNS
        ):
            return _fail(result, "esquema_desconocido")

        query = (
            "SELECT t.thread_id, t.active_provider_thread_id, p.driver, "
            "p.payload_json "
            "FROM orchestration_v2_projection_threads t "
            "JOIN orchestration_v2_projection_provider_threads p ON "
            "t.active_provider_thread_id = p.provider_thread_id "
            "WHERE t.thread_id = ?"
        )
        try:
            row = connection.execute(query, (thread_id,)).fetchone()
        except sqlite3.Error:
            return _fail(result, "esquema_desconocido")
        if row is None:
            return _fail(result, "hilo_desconocido")

        result["driver"] = row[2]
        if "status" in (columns[PROVIDER_THREADS_TABLE] or set()):
            status_row = connection.execute(
                "SELECT status FROM orchestration_v2_projection_provider_threads "
                "WHERE provider_thread_id = ?",
                (row[1],),
            ).fetchone()
            result["thread_status"] = status_row[0] if status_row else None
        elif "status" in (columns[THREADS_TABLE] or set()):
            status_row = connection.execute(
                "SELECT status FROM orchestration_v2_projection_threads "
                "WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            result["thread_status"] = status_row[0] if status_row else None
        if result["driver"] != "claudeAgent":
            return _fail(result, "driver_no_soportado")

        reference, reason = _payload_identity(row[3])
        if reason is not None or reference is None:
            return _fail(result, "identidad_debil")
        result["native_id"] = reference.get("nativeId")
        result["strength"] = reference.get("strength")
        if result["strength"] != "strong" or not _native_uuid(result["native_id"]):
            return _fail(result, "identidad_debil")
        native_id = str(result["native_id"])
        if _shared_native_id(connection, native_id):
            return _fail(result, "identidad_compartida")
    except (KeyError, IndexError, TypeError, ValueError, sqlite3.Error):
        return _fail(result, "esquema_desconocido")
    finally:
        with suppress(AttributeError, sqlite3.Error):
            connection.close()

    if home is None or not home.is_dir():
        return _fail(result, "home_desconocido")
    projects = home / "projects"
    try:
        matches = sorted(
            {
                path.resolve()
                for path in projects.rglob(f"{native_id}.jsonl")
                if path.is_file()
            },
            key=str,
        )
    except OSError:
        return _fail(result, "home_desconocido")
    if not matches:
        return _fail(result, "sin_transcript")
    if len(matches) > 1:
        return _fail(result, "transcript_ambiguo")
    result["transcript_path"] = str(matches[0])
    result["project_dir"] = str(matches[0].parent)
    result["fuente"] = "t3_store"
    result["motivo"] = None
    return result


__all__ = ["resolve"]
