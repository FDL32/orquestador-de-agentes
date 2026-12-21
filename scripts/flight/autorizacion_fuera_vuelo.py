"""Registro y consulta fail-closed de autorizaciones fuera de vuelo.

Before: el emisor recibe un destino, un ``message_id`` y un ámbito solicitado;
    la autoridad se comprueba contra una proyección SQLite T3 en solo lectura.
During: el registro JSON se valida con claves cerradas, se revalida el mensaje
    original en cada consulta y los permisos consumidos se anotan bajo lock.
After: solo una autorización vigente, del destino y ámbito exactos, devuelve
    ``DecisionFueraVuelo(allowed=True, reason="authorized")``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


try:
    from scripts.flight.verify_user_authorization import (
        ACCEPTED_CREATED_BY,
        ACCEPTED_SOURCES,
        CHAIN_HARD_MAX_DURATION_HOURS,
        FORBIDDEN_MESSAGE_ID_PREFIXES,
        _UUID36_RE,
        _row_to_record,
        check_schema,
        open_store_ro,
        sha256_text,
    )
except ModuleNotFoundError:  # cold-script checker imports outside package root
    from verify_user_authorization import (
        ACCEPTED_CREATED_BY,
        ACCEPTED_SOURCES,
        CHAIN_HARD_MAX_DURATION_HOURS,
        FORBIDDEN_MESSAGE_ID_PREFIXES,
        _UUID36_RE,
        _row_to_record,
        check_schema,
        open_store_ro,
        sha256_text,
    )


_AUTHORIZATION_KEYS = frozenset(
    {
        "version",
        "message_id",
        "thread_id",
        "created_at",
        "literal_text",
        "text_sha256",
        "ambito",
        "duration_hours",
        "expires_at",
        "destino",
    }
)
_SCOPE_KEYS = frozenset({"backend", "modelo"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SURFACES = frozenset({"ensemble_dispatch", "guard_model_level", "test"})
_MESSAGE_BY_ID_SQL = (
    "SELECT message_id, thread_id, created_at, updated_at, streaming, payload_json "
    "FROM orchestration_v2_projection_messages WHERE message_id = ?"
)


@dataclass(frozen=True)
class DecisionFueraVuelo:
    """Resultado de una consulta de autorización fuera de vuelo.

    Before: la consulta ha recibido un destino, ámbito y superficie.
    During: ``allowed`` permanece falso ante cualquier fallo de validación,
        lectura, revalidación o auditoría.
    After: una decisión permitida identifica el registro y su caducidad.
    """

    allowed: bool
    reason: str
    message_id: str | None = None
    expires_at: str | None = None


def _is_message_id(value: object) -> bool:
    """Comprueba la forma UUID36 y excluye prefijos de productores internos.

    Before: ``value`` procede de una API o del nombre de un fichero.
    During: aplica exactamente los predicados de identidad importados del
        verificador de mensajes.
    After: devuelve ``True`` solo para un UUID36 no reservado.
    """
    return (
        isinstance(value, str)
        and not value.startswith(FORBIDDEN_MESSAGE_ID_PREFIXES)
        and _UUID36_RE.fullmatch(value) is not None
    )


def _parse_timestamp(value: object) -> datetime:
    """Parsea un timestamp ISO-8601 con zona horaria explícita.

    Before: ``value`` es un campo de registro o del reloj de consulta.
    During: acepta ``Z`` y offsets explícitos, pero nunca timestamps ingenuos.
    After: devuelve un ``datetime`` aware o eleva ``ValueError``.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp-form")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp-form") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp-timezone-required")
    return parsed


def _raise_if_in_flight(path: Path) -> None:
    """Rechaza un path cuyo destino resuelto cae dentro de ``FLIGHT_DIR``.

    Before: ``path`` puede no existir todavía, pero sus ancestros sí pueden
        contener un symlink o junction hacia ``.agent/runtime/flight``.
    During: resuelve sin exigir que exista el fichero final y camina todos sus
        ancestros con el patrón canónico de ``FLIGHT_DIR``.
    After: retorna para un path seguro o eleva ``ValueError`` estable.
    """
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("destination-invalid") from exc
    current = resolved
    while True:
        if (
            current.name == "flight"
            and current.parent.name == "runtime"
            and current.parent.parent.name == ".agent"
        ):
            raise ValueError("destination-in-flight")
        if current.parent == current:
            return
        current = current.parent


def _canonical_root(destination: Path) -> Path:
    """Resuelve el root del destino y lo mantiene fuera de ``FLIGHT_DIR``.

    Before: ``destination`` es el root solicitado por el consumidor.
    During: resuelve symlinks y comprueba que el root no esté bajo
        ``.agent/runtime/flight``.
    After: devuelve el root canónico o eleva ``ValueError`` estable.
    """
    try:
        root = Path(destination).resolve()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("destination-invalid") from exc
    _raise_if_in_flight(root)
    return root


def _authorization_dir(destination: Path) -> Path:
    """Calcula la ubicación canónica de los registros runtime.

    Before: ``destination`` ya es un root canónico y validado.
    During: construye el sibling de ``FLIGHT_DIR`` sin consultar el entorno.
    After: devuelve ``<destino>/.agent/runtime/authorizations``.
    """
    return destination / ".agent" / "runtime" / "authorizations"


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Rechaza claves JSON duplicadas en cualquier objeto.

    Before: ``json.loads`` entrega los pares de un objeto JSON.
    During: conserva la primera aparición y falla ante cualquier repetición.
    After: devuelve un diccionario con claves únicas.
    """
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    """Rechaza NaN e infinitos no representables en JSON estricto."""
    raise ValueError(f"non-finite-number:{value}")


def _read_json_record(path: Path) -> dict[str, Any]:
    """Lee un registro UTF-8 sin BOM, duplicados ni números no finitos.

    Before: ``path`` apunta al JSON runtime elegido por ``message_id``.
    During: lee bytes para distinguir BOM, decodifica de forma estricta y
        aplica el parser JSON con claves cerradas.
    After: devuelve el objeto JSON o eleva ``ValueError``.
    """
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("bom-forbidden")
        decoded = raw.decode("utf-8")
        result = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
        )
    except (OSError, UnicodeDecodeError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) in {
            "duplicate-key",
            "bom-forbidden",
        }:
            raise
        raise ValueError("json-unreadable") from exc
    if not isinstance(result, dict):
        raise ValueError("record-not-object")
    return result


def _validate_scope(scope: object) -> tuple[str, str]:
    """Valida el ámbito exacto sin comodines ni tipos compuestos.

    Before: ``scope`` es el valor JSON de ``ambito``.
    During: exige exactamente ``backend`` y ``modelo``, ambos no vacíos y sin
        comodines que conviertan el alcance en una familia abierta.
    After: devuelve ``(backend, modelo)`` o eleva ``ValueError``.
    """
    if not isinstance(scope, dict) or set(scope) != _SCOPE_KEYS:
        raise ValueError("scope-form")
    backend = scope["backend"]
    modelo = scope["modelo"]
    if (
        not isinstance(backend, str)
        or not isinstance(modelo, str)
        or not backend
        or not modelo
        or any(char in backend + modelo for char in "*?")
    ):
        raise ValueError("scope-form")
    return backend, modelo


def _validate_record(
    record: object, destination: Path, expected_message_id: str | None = None
) -> tuple[dict[str, Any], datetime, datetime, str, str]:
    """Valida la forma, integridad, ventana y destino de un registro.

    Before: ``record`` procede del JSON estricto y ``destination`` es canónico.
    During: valida claves cerradas, UUID, frase, digest, tipos, duración,
        timestamps derivados y ámbito exacto.
    After: devuelve el registro, fechas parsed y ámbito, o eleva
        ``ValueError("authorization-invalid")``.
    """
    if not isinstance(record, dict) or set(record) != _AUTHORIZATION_KEYS:
        raise ValueError("authorization-invalid")
    message_id = record["message_id"]
    if (
        not isinstance(record["version"], int)
        or record["version"] != 1
        or isinstance(record["version"], bool)
        or not _is_message_id(message_id)
        or (expected_message_id is not None and message_id != expected_message_id)
        or not isinstance(record["thread_id"], str)
        or not record["thread_id"]
    ):
        raise ValueError("authorization-invalid")
    try:
        created_at = _parse_timestamp(record["created_at"])
        expires_at = _parse_timestamp(record["expires_at"])
        backend, modelo = _validate_scope(record["ambito"])
    except ValueError as exc:
        raise ValueError("authorization-invalid") from exc
    duration = record["duration_hours"]
    literal = record["literal_text"]
    digest = record["text_sha256"]
    if (
        not isinstance(duration, int)
        or isinstance(duration, bool)
        or not 1 <= duration <= CHAIN_HARD_MAX_DURATION_HOURS
        or not isinstance(literal, str)
        or not isinstance(digest, str)
    ):
        raise ValueError("authorization-invalid")
    expected_literal = f"AUTORIZO {backend}/{modelo} por {duration}h"
    if (
        literal != expected_literal
        or not _SHA256_RE.fullmatch(digest)
        or sha256_text(literal) != digest
        or expires_at != created_at + timedelta(hours=duration)
    ):
        raise ValueError("authorization-invalid")
    if not isinstance(record["destino"], str) or record["destino"] != str(destination):
        raise ValueError("authorization-destination-mismatch")
    return record, created_at, expires_at, backend, modelo


def _resolve_store_path(store_path: Path | None) -> Path:
    """Resuelve el store explícito, el entorno permitido o el default T3.

    Before: ``store_path`` puede ser ``None`` cuando el consumidor usa el
        store de la instalación actual.
    During: prioriza argumento, luego ``T3_STATE_DB`` y finalmente el path
        convencional bajo ``Path.home()``.
    After: devuelve un ``Path`` sin abrir ni modificar el store.
    """
    if store_path is not None:
        return Path(store_path)
    configured = os.environ.get("T3_STATE_DB")
    if configured:
        return Path(configured)
    return Path.home() / ".t3" / "userdata" / "statev2.sqlite"


def _message_failure(
    record: Any,
    message_id: str,
    literal: str,
    digest: str,
    thread_id: str,
    created_at: str,
) -> str | None:
    """Aplica al mensaje la procedencia y la identidad exigidas por el contrato.

    Before: ``record`` es el resultado de ``_row_to_record`` del store validado.
    During: comprueba usuario, fuente, UUID, sender, streaming, hilo, fecha,
        texto y digest contra el registro de autorización.
    After: devuelve un motivo machine-readable o ``None`` si todo coincide.
    """
    failure = _message_provenance_failure(
        record, message_id=message_id, thread_id=thread_id, created_at=created_at
    )
    if failure is not None:
        return failure
    if record.text != literal:
        return "authorization-literal-mismatch"
    if sha256_text(record.text) != digest:
        return "authorization-literal-mismatch"
    return None


def _message_provenance_failure(
    record: Any, *, message_id: str, thread_id: str, created_at: str
) -> str | None:
    """Valida la identidad y procedencia estructural de un mensaje T3."""
    if record.message_id != message_id:
        return "authorization-message-mismatch"
    if (
        record.created_by != ACCEPTED_CREATED_BY
        or record.creation_source not in ACCEPTED_SOURCES
    ):
        return "source-not-accepted"
    if record.created_at != created_at:
        return "authorization-created-at-mismatch"
    if not _is_message_id(record.message_id):
        return "message-id-form"
    if record.message_id.startswith(FORBIDDEN_MESSAGE_ID_PREFIXES):
        return "message-id-prefix"
    if record.sender_thread_present:
        return "sender-thread"
    if record.streaming:
        return "not-final"
    if record.thread_id != thread_id:
        return "authorization-thread-mismatch"
    return None


def _load_and_revalidate_message(
    store_path: Path, *, message_id: str, record: dict[str, Any]
) -> str | None:
    """Reabre el store T3 y verifica identidad, hilo, procedencia y digest.

    Before: el registro JSON ya pasó validación estructural.
    During: abre el store en ``mode=ro``, comprueba esquema, relee la fila y
        verifica que el hilo siga existiendo y sin ``deleted_at``.
    After: devuelve ``None`` si el mensaje sigue siendo autoridad; en otro caso
        devuelve un motivo estable sin escribir en SQLite.
    """
    connection = None
    try:
        connection = open_store_ro(store_path)
        check_schema(connection)
        row = connection.execute(
            _MESSAGE_BY_ID_SQL,
            (record["message_id"],),
        ).fetchone()
        if row is None:
            return "authorization-message-missing"
        message = _row_to_record(row)
        thread = connection.execute(
            "SELECT deleted_at FROM orchestration_v2_projection_threads "
            "WHERE thread_id = ?",
            (message.thread_id,),
        ).fetchone()
        if thread is None or thread["deleted_at"] is not None:
            return "authorization-thread-mismatch"
        return _message_failure(
            message,
            message_id,
            record["literal_text"],
            record["text_sha256"],
            record["thread_id"],
            record["created_at"],
        )
    except Exception:
        return "authorization-store-unavailable"
    finally:
        if connection is not None:
            connection.close()


def _format_utc(moment: datetime) -> str:
    """Serializa un instante de auditoría en UTC con milisegundos."""
    return (
        moment.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _append_ledger(
    authorization_dir: Path,
    *,
    moment: datetime,
    message_id: str,
    surface: str,
    backend: str,
    modelo: str,
) -> bool:
    """Anexa una línea de uso bajo exclusión exclusiva en ``uso.locks/``.

    Before: la autorización ya superó todas las comprobaciones y el consumo
        debe quedar auditado.
    During: crea ``uso.locks/``, adquiere ``uso.lock`` con creación exclusiva y
        anexa una línea JSON sin ``thread_id``.
    After: devuelve ``True`` solo si la línea quedó persistida y libera el lock.
    """
    lock_dir = authorization_dir / "uso.locks"
    lock_path = lock_dir / "uso.lock"
    ledger_path = authorization_dir / "uso.jsonl"
    descriptor: int | None = None
    try:
        lock_dir.mkdir(parents=False, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        line = {
            "hora": _format_utc(moment),
            "message_id": message_id,
            "superficie": surface,
            "backend": backend,
            "modelo": modelo,
            "resultado": "permitido",
        }
        with ledger_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if descriptor is not None:
            os.close(descriptor)
            with suppress(OSError):
                lock_path.unlink()
    return True


def _denied(reason: str, message_id: str | None = None) -> DecisionFueraVuelo:
    """Construye una decisión negativa sin filtrar datos del registro."""
    return DecisionFueraVuelo(False, reason, message_id=message_id)


def _validate_query_inputs(
    destination: Path,
    message_id: str,
    backend: str,
    modelo: str,
    surface: str,
) -> tuple[Path, str | None]:
    """Valida formas básicas comunes a las dos consultas públicas."""
    try:
        root = _canonical_root(destination)
    except ValueError as exc:
        return Path(destination), str(exc)
    if isinstance(message_id, str) and message_id.startswith(
        FORBIDDEN_MESSAGE_ID_PREFIXES
    ):
        return root, "message-id-prefix"
    if not _is_message_id(message_id):
        return root, "message-id-form"
    if (
        not isinstance(backend, str)
        or not isinstance(modelo, str)
        or not backend
        or not modelo
    ):
        return root, "authorization-scope-mismatch"
    if surface not in _SURFACES:
        return root, "authorization-surface-invalid"
    return root, None


def consultar_autorizacion_fuera_vuelo(  # noqa: C901
    *,
    destino: Path,
    message_id: str,
    backend: str,
    modelo: str,
    superficie: str,
    ahora: datetime | None = None,
    store_path: Path | None = None,
    registrar_uso: bool = True,
) -> DecisionFueraVuelo:
    """Consulta un registro concreto y revalida su mensaje de origen.

    Before: ``message_id`` identifica un registro del destino y el store T3 es
        la fuente de verdad de la procedencia del mensaje.
    During: valida el JSON, el ámbito, la ventana exclusiva, el store y el
        ledger de uso cuando ``registrar_uso`` está activo.
    After: devuelve una decisión permitida solo tras completar todas las
        barreras; cualquier fallo devuelve ``allowed=False``.
    """
    root, input_error = _validate_query_inputs(
        destino, message_id, backend, modelo, superficie
    )
    if input_error is not None:
        return _denied(input_error, message_id)
    if ahora is None:
        query_time = datetime.now(timezone.utc)
    else:
        try:
            query_time = _parse_timestamp(ahora.isoformat())
        except (AttributeError, ValueError) as exc:
            reason = (
                "authorization-timezone-required"
                if "timezone" in str(exc)
                else "authorization-time-form"
            )
            return _denied(reason, message_id)
    authorization_dir = _authorization_dir(root)
    path = authorization_dir / f"{message_id}.json"
    try:
        _raise_if_in_flight(path)
    except ValueError as exc:
        return _denied(str(exc), message_id)
    if not path.is_file():
        return _denied("authorization-missing", message_id)
    try:
        raw_record = _read_json_record(path)
        record, created_at, expires_at, record_backend, record_model = _validate_record(
            raw_record, root, message_id
        )
    except ValueError as exc:
        reason = str(exc)
        if reason == "json-unreadable":
            return _denied("authorization-unreadable", message_id)
        return _denied(
            reason if reason.startswith("authorization-") else "authorization-invalid",
            message_id,
        )
    if record_backend != backend or record_model != modelo:
        return _denied("authorization-scope-mismatch", message_id)
    if query_time < created_at:
        return _denied("authorization-future-created-at", message_id)
    if query_time >= expires_at:
        return _denied("authorization-expired", message_id)
    store = _resolve_store_path(store_path)
    failure = _load_and_revalidate_message(store, message_id=message_id, record=record)
    if failure is not None:
        return _denied(failure, message_id)
    if registrar_uso and not _append_ledger(
        authorization_dir,
        moment=query_time,
        message_id=message_id,
        surface=superficie,
        backend=backend,
        modelo=modelo,
    ):
        return _denied("authorization-ledger-unwritable", message_id)
    return DecisionFueraVuelo(True, "authorized", message_id, record["expires_at"])


def consultar_autorizacion_por_ambito(  # noqa: C901
    *,
    destino: Path,
    backend: str,
    modelo: str,
    superficie: str,
    ahora: datetime | None = None,
    store_path: Path | None = None,
    registrar_uso: bool = True,
) -> DecisionFueraVuelo:
    """Selecciona y consulta registros del destino para un ámbito exacto.

    Before: el guard no dispone de ``message_id`` y entrega solo backend/modelo.
    During: ordena candidatos por caducidad descendente y desempate estable,
        delega cada validación en ``consultar_autorizacion_fuera_vuelo`` y no
        combina permisos de varios registros.
    After: devuelve el primer permiso completo o el último motivo de rechazo.
    """
    try:
        root = _canonical_root(destino)
    except ValueError as exc:
        return _denied(str(exc))
    if (
        not isinstance(backend, str)
        or not isinstance(modelo, str)
        or not backend
        or not modelo
    ):
        return _denied("authorization-scope-mismatch")
    if superficie not in _SURFACES:
        return _denied("authorization-surface-invalid")
    directory = _authorization_dir(root)
    if not directory.is_dir():
        return _denied("authorization-missing")
    candidates: list[tuple[datetime, str, Path]] = []
    paths = sorted(path for path in directory.glob("*.json") if path.is_file())
    if not paths:
        return _denied("authorization-missing")
    for path in paths:
        try:
            raw = _read_json_record(path)
            message_id = raw.get("message_id") if isinstance(raw, dict) else path.stem
            expiry = _parse_timestamp(raw.get("expires_at"))
            sort_id = message_id if isinstance(message_id, str) else path.stem
        except ValueError:
            expiry = datetime.min.replace(tzinfo=timezone.utc)
            sort_id = path.stem
        candidates.append((expiry, sort_id, path))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    last = _denied("authorization-missing")
    for _, message_id, _ in candidates:
        decision = consultar_autorizacion_fuera_vuelo(
            destino=root,
            message_id=message_id,
            backend=backend,
            modelo=modelo,
            superficie=superficie,
            ahora=ahora,
            store_path=store_path,
            registrar_uso=registrar_uso,
        )
        if decision.allowed:
            return decision
        last = decision
        if decision.reason == "authorization-ledger-unwritable":
            return decision
    return last


def emitir_autorizacion_fuera_vuelo(  # noqa: C901
    *,
    destino: Path,
    message_id: str,
    backend: str,
    modelo: str,
    horas: int,
    store_path: Path | None = None,
) -> Path:
    """Emite atómicamente un registro desde un mensaje T3 verificado.

    Before: ``message_id`` debe existir como mensaje final del usuario en el
        store y su texto debe ser la frase canónica del ámbito solicitado.
    During: abre el store en solo lectura, revalida procedencia y calcula la
        expiración desde ``created_at`` del servidor; después hace temp+replace.
    After: devuelve el path del registro completo o eleva ``ValueError`` sin
        dejar un fichero parcial.
    """
    if isinstance(message_id, str) and message_id.startswith(
        FORBIDDEN_MESSAGE_ID_PREFIXES
    ):
        raise ValueError("message-id-prefix")
    if not _is_message_id(message_id):
        raise ValueError("message-id-form")
    if (
        not isinstance(backend, str)
        or not isinstance(modelo, str)
        or not backend
        or not modelo
        or any(char in backend + modelo for char in "*?")
    ):
        raise ValueError("scope-form")
    if (
        not isinstance(horas, int)
        or isinstance(horas, bool)
        or not 1 <= horas <= CHAIN_HARD_MAX_DURATION_HOURS
    ):
        raise ValueError("duration-hours")
    root = _canonical_root(destino)
    literal = f"AUTORIZO {backend}/{modelo} por {horas}h"
    connection = None
    try:
        connection = open_store_ro(_resolve_store_path(store_path))
        check_schema(connection)
        row = connection.execute(
            _MESSAGE_BY_ID_SQL,
            (message_id,),
        ).fetchone()
        if row is None:
            raise ValueError("message-missing")
        message = _row_to_record(row)
        thread = connection.execute(
            "SELECT deleted_at FROM orchestration_v2_projection_threads "
            "WHERE thread_id = ?",
            (message.thread_id,),
        ).fetchone()
        if thread is None or thread["deleted_at"] is not None:
            raise ValueError("thread-missing")
        failure = _message_failure(
            message,
            message_id,
            literal,
            sha256_text(literal),
            message.thread_id,
            message.created_at,
        )
        if failure is not None:
            raise ValueError(failure)
        created_at = _parse_timestamp(message.created_at)
        expires_at = created_at + timedelta(hours=horas)
        record = {
            "version": 1,
            "message_id": message_id,
            "thread_id": message.thread_id,
            "created_at": message.created_at,
            "literal_text": literal,
            "text_sha256": sha256_text(literal),
            "ambito": {"backend": backend, "modelo": modelo},
            "duration_hours": horas,
            "expires_at": _format_utc(expires_at),
            "destino": str(root),
        }
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("authorization-store-unavailable") from exc
    finally:
        if connection is not None:
            connection.close()
    directory = _authorization_dir(root)
    path = directory / f"{message_id}.json"
    _raise_if_in_flight(path)
    temporary: str | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{message_id}.", suffix=".tmp", dir=str(directory)
        )
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(record, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("authorization-write-failed") from exc
    finally:
        if temporary is not None:
            with suppress(OSError):
                Path(temporary).unlink()
    return path


def _build_parser() -> argparse.ArgumentParser:
    """Construye el parser mínimo del subcomando ``emitir``."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    emit = subparsers.add_parser("emitir")
    emit.add_argument("--destino", type=Path, required=True)
    emit.add_argument("--message-id", required=True)
    emit.add_argument("--backend", required=True)
    emit.add_argument("--modelo", required=True)
    emit.add_argument("--horas", type=int, required=True)
    emit.add_argument("--store", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Ejecuta el CLI ``emitir`` con errores machine-readable.

    Before: ``argv`` contiene el subcomando y sus argumentos.
    During: delega toda autorización al emisor común y no captura secretos.
    After: imprime el path emitido y devuelve 0, o informa el motivo y devuelve
        2 ante un rechazo de contrato.
    """
    args = _build_parser().parse_args(argv)
    try:
        path = emitir_autorizacion_fuera_vuelo(
            destino=args.destino,
            message_id=args.message_id,
            backend=args.backend,
            modelo=args.modelo,
            horas=args.horas,
            store_path=args.store,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
