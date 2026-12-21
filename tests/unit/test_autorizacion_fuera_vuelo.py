"""Pruebas hermeticas del registro y consulta de autorizaciones fuera de vuelo."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.flight import autorizacion_fuera_vuelo as aff


MESSAGE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
MESSAGE_ID_2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
MESSAGE_ID_3 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
THREAD_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
BACKEND = "codex"
MODEL = "gpt-6.2-sol"
OTHER_MODEL = "gpt-6.1-sol"
CREATED_AT = "2026-12-21T10:00:00.000Z"
NOW = datetime(2026, 12, 21, 10, 5, tzinfo=timezone.utc)

MESSAGES_DDL = """
CREATE TABLE orchestration_v2_projection_messages (
      message_id TEXT PRIMARY KEY,
      thread_id TEXT NOT NULL,
      run_id TEXT,
      node_id TEXT,
      role TEXT NOT NULL,
      streaming INTEGER NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      payload_json TEXT NOT NULL
    );
"""

THREADS_DDL = """
CREATE TABLE orchestration_v2_projection_threads (
      thread_id TEXT PRIMARY KEY,
      project_id TEXT NOT NULL,
      title TEXT NOT NULL,
      default_provider TEXT NOT NULL,
      runtime_mode TEXT NOT NULL,
      interaction_mode TEXT NOT NULL,
      active_provider_thread_id TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      archived_at TEXT,
      deleted_at TEXT,
      payload_json TEXT NOT NULL
    , provider_instance_id TEXT);
"""

INDEXES_DDL = """
CREATE INDEX orchestration_v2_projection_messages_thread_created_idx
    ON orchestration_v2_projection_messages(thread_id, created_at, message_id);
CREATE INDEX orchestration_v2_projection_messages_run_idx
    ON orchestration_v2_projection_messages(run_id);
CREATE INDEX orchestration_v2_projection_threads_project_updated_idx
    ON orchestration_v2_projection_threads(project_id, updated_at);
"""


def _literal(model: str = MODEL, hours: int = 2) -> str:
    """Construye la frase canónica usada por el fixture."""
    return f"AUTORIZO {BACKEND}/{model} por {hours}h"


def _build_store(tmp_path: Path) -> Path:
    """Crea una copia SQLite hermética con el DDL real del store T3."""
    path = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(MESSAGES_DDL + THREADS_DDL + INDEXES_DDL)
    connection.execute(
        """
        INSERT INTO orchestration_v2_projection_threads
        (thread_id, project_id, title, default_provider, runtime_mode,
         interaction_mode, active_provider_thread_id, created_at, updated_at,
         archived_at, deleted_at, payload_json, provider_instance_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            THREAD_ID,
            "project-test",
            "Synthetic thread",
            "synthetic",
            "auto",
            "default",
            None,
            CREATED_AT,
            CREATED_AT,
            None,
            None,
            "{}",
            None,
        ),
    )
    connection.commit()
    connection.close()
    return path


def _insert_message(
    store: Path,
    *,
    message_id: str = MESSAGE_ID,
    thread_id: str = THREAD_ID,
    created_at: str = CREATED_AT,
    text: str | None = None,
    created_by: str = "user",
    source: str = "web",
    streaming: int = 0,
    sender_thread_id: str | None = None,
) -> None:
    """Inserta una fila de mensaje controlada en el store fixture."""
    payload = {
        "createdBy": created_by,
        "creationSource": source,
        "text": _literal() if text is None else text,
    }
    if sender_thread_id is not None:
        payload["senderThreadId"] = sender_thread_id
    connection = sqlite3.connect(store)
    connection.execute(
        """
        INSERT INTO orchestration_v2_projection_messages
        (message_id, thread_id, run_id, node_id, role, streaming, created_at,
         updated_at, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            message_id,
            thread_id,
            "run:test",
            "node:test",
            "user",
            streaming,
            created_at,
            created_at,
            json.dumps(payload),
        ),
    )
    connection.commit()
    connection.close()


def _replace_message_payload(store: Path, message_id: str, **changes: object) -> None:
    """Modifica solo el payload del mensaje para ejercitar la revalidación."""
    connection = sqlite3.connect(store)
    row = connection.execute(
        "SELECT payload_json FROM orchestration_v2_projection_messages "
        "WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    assert row is not None
    payload = json.loads(row[0])
    payload.update(changes)
    connection.execute(
        "UPDATE orchestration_v2_projection_messages SET payload_json = ? "
        "WHERE message_id = ?",
        (json.dumps(payload), message_id),
    )
    connection.commit()
    connection.close()


def _write_record(
    destination: Path, message_id: str, record: dict[str, object]
) -> Path:
    """Escribe un registro sintético para probar la lectura estricta."""
    directory = destination / ".agent" / "runtime" / "authorizations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{message_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _make_directory_link(link: Path, target: Path) -> str:
    """Crea symlink de directorio o junction fallback en Windows."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except OSError:
        result = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip("el entorno no permite symlink ni junction")
        return "junction"


def _emit(destination: Path, store: Path, *, message_id: str = MESSAGE_ID) -> Path:
    """Emite la autorización canónica del mensaje fixture."""
    return aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=message_id,
        backend=BACKEND,
        modelo=MODEL,
        horas=2,
        store_path=store,
    )


def _read_record(path: Path) -> dict[str, object]:
    """Lee el JSON de autorización para mutaciones controladas."""
    return json.loads(path.read_text(encoding="utf-8"))


def _valid_record(
    destination: Path, *, message_id: str = MESSAGE_ID
) -> dict[str, object]:
    """Devuelve un registro equivalente al que escribe el emisor."""
    created = datetime.fromisoformat(CREATED_AT.replace("Z", "+00:00"))
    expires = (
        (created + timedelta(hours=2))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    literal = _literal()
    return {
        "version": 1,
        "message_id": message_id,
        "thread_id": THREAD_ID,
        "created_at": CREATED_AT,
        "literal_text": literal,
        "text_sha256": aff.sha256_text(literal),
        "ambito": {"backend": BACKEND, "modelo": MODEL},
        "duration_hours": 2,
        "expires_at": expires,
        "destino": str(destination.resolve()),
    }


def test_d01_valid_emission_and_exact_scope_authorizes(tmp_path):
    """d-01: un mensaje real produce un registro exacto y permite su ámbito."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)

    path = _emit(destination, store)
    record = _read_record(path)
    assert set(record) == {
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
    assert record["destino"] == str(destination.resolve())
    decision = aff.consultar_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
    )
    assert decision.allowed is True
    assert decision.reason == "authorized"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda record: record.update({"extra": 1}),
        lambda record: record.pop("destino"),
        lambda record: record.update({"version": 1.0}),
        lambda record: record.update({"duration_hours": True}),
        lambda record: record.update({"duration_hours": 13}),
        lambda record: record.update({"duration_hours": 0}),
        lambda record: record.update({"ambito": {"backend": "*", "modelo": MODEL}}),
    ],
)
def test_d02_malformed_records_are_denied(tmp_path, mutation):
    """d-02: ausencia, JSON ilegible y registros inválidos deniegan cerrado."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    path = _emit(destination, store)
    record = _read_record(path)
    mutation(record)
    path.write_text(json.dumps(record), encoding="utf-8")
    decision = aff.consultar_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
    )
    assert decision.allowed is False
    assert decision.reason == "authorization-invalid"


def test_d02_missing_and_unreadable_records_are_denied(tmp_path):
    """d-02: un registro ausente o roto no se convierte en permiso."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=NOW,
            store_path=store,
        ).reason
        == "authorization-missing"
    )
    path = _write_record(destination, MESSAGE_ID, {})
    path.write_text("{", encoding="utf-8")
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=NOW,
            store_path=store,
        ).reason
        == "authorization-unreadable"
    )


def test_d03_explicit_window_and_exclusive_expiry(tmp_path):
    """d-03: los límites 1/12 son válidos y la caducidad es exclusiva."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store, message_id=MESSAGE_ID, text=_literal(hours=1))
    _insert_message(store, message_id=MESSAGE_ID_2, text=_literal(hours=12))
    assert aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        horas=1,
        store_path=store,
    )
    assert aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID_2,
        backend=BACKEND,
        modelo=MODEL,
        horas=12,
        store_path=store,
    )
    for hours in (0, 13):
        with pytest.raises(ValueError, match="duration-hours"):
            aff.emitir_autorizacion_fuera_vuelo(
                destino=destination,
                message_id=MESSAGE_ID,
                backend=BACKEND,
                modelo=MODEL,
                horas=hours,
                store_path=store,
            )
    path = destination / ".agent" / "runtime" / "authorizations" / f"{MESSAGE_ID}.json"
    record = _read_record(path)
    expiry = datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00"))
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=expiry,
            store_path=store,
            registrar_uso=False,
        ).reason
        == "authorization-expired"
    )
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=expiry + timedelta(seconds=1),
            store_path=store,
            registrar_uso=False,
        ).reason
        == "authorization-expired"
    )
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=datetime(2026, 12, 21, 10, 5),
            store_path=store,
            registrar_uso=False,
        ).reason
        == "authorization-timezone-required"
    )


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"created_by": "assistant"}, "source-not-accepted"),
        ({"source": "provider"}, "source-not-accepted"),
        ({"message_id": "mcp:bad-message"}, "message-id-prefix"),
        ({"streaming": 1}, "not-final"),
        ({"sender_thread_id": "sender"}, "sender-thread"),
        (
            {"text": "AUTORIZO codex/gpt-6.2-sol por 99h"},
            "authorization-literal-mismatch",
        ),
        ({"text": "texto libre del agente"}, "authorization-literal-mismatch"),
        ({"message_id": "not-a-uuid"}, "message-id-form"),
    ],
)
def test_d04_emitter_requires_real_user_message(tmp_path, kwargs, expected):
    """d-04: el emisor no acepta procedencia sintética ni texto libre."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    message_id = kwargs.pop("message_id", MESSAGE_ID)
    _insert_message(store, message_id=message_id, **kwargs)
    with pytest.raises(ValueError, match=expected):
        aff.emitir_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=message_id,
            backend=BACKEND,
            modelo=MODEL,
            horas=2,
            store_path=store,
        )
    assert not (destination / ".agent" / "runtime" / "authorizations").exists()


@pytest.mark.parametrize(
    "kind", ["missing", "corrupt", "schema", "created", "thread", "text"]
)
def test_d05_every_consumption_revalidates_store(tmp_path, kind):
    """d-05: modificar o perder el store revoca una autorización ya emitida."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    path = _emit(destination, store)
    if kind == "missing":
        store.unlink()
    elif kind == "corrupt":
        store.write_bytes(b"not sqlite")
    elif kind == "schema":
        store.unlink()
        sqlite3.connect(store).close()
    elif kind == "created":
        connection = sqlite3.connect(store)
        connection.execute(
            "UPDATE orchestration_v2_projection_messages SET created_at = ?",
            ("2026-12-21T10:00:01.000Z",),
        )
        connection.commit()
        connection.close()
    elif kind == "thread":
        connection = sqlite3.connect(store)
        connection.execute(
            "UPDATE orchestration_v2_projection_messages SET thread_id = ?",
            ("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",),
        )
        connection.commit()
        connection.close()
    else:
        _replace_message_payload(store, MESSAGE_ID, text="mensaje editado")
    decision = aff.consultar_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
        registrar_uso=False,
    )
    assert decision.allowed is False
    assert decision.reason.startswith(("authorization-store", "authorization-"))
    assert path.exists()


def test_d06_destination_is_canonical_and_outside_flight(tmp_path):
    """d-06: el root ata el registro y ningún destino dentro de flight es válido."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    path = _emit(destination, store)
    other = tmp_path / "other"
    other.mkdir()
    other_auth = other / ".agent" / "runtime" / "authorizations"
    other_auth.mkdir(parents=True)
    (other_auth / path.name).write_bytes(path.read_bytes())
    assert (
        aff.consultar_autorizacion_fuera_vuelo(
            destino=other,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=NOW,
            store_path=store,
            registrar_uso=False,
        ).reason
        == "authorization-destination-mismatch"
    )
    inside_flight = destination / ".agent" / "runtime" / "flight" / "nested"
    with pytest.raises(ValueError, match="destination-in-flight"):
        aff.emitir_autorizacion_fuera_vuelo(
            destino=inside_flight,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            horas=2,
            store_path=store,
        )
    assert not (inside_flight / ".agent" / "runtime" / "authorizations").exists()


def test_d06_registry_symlink_into_flight_is_rejected(tmp_path):
    """d-06: symlink/junction del registro hacia flight se rechaza en ambas APIs."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    flight_target = destination / ".agent" / "runtime" / "flight" / "redirected"
    flight_target.mkdir(parents=True)
    authorization_dir = destination / ".agent" / "runtime" / "authorizations"
    authorization_dir.parent.mkdir(parents=True, exist_ok=True)
    link_kind = _make_directory_link(authorization_dir, flight_target)
    assert link_kind in {"symlink", "junction"}
    with pytest.raises(ValueError, match="destination-in-flight"):
        aff.emitir_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            horas=2,
            store_path=store,
        )
    decision = aff.consultar_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
        registrar_uso=False,
    )
    assert decision.allowed is False
    assert decision.reason == "destination-in-flight"
    assert not list(flight_target.iterdir())


def test_d07_ledger_has_exactly_two_lines_and_uses_uso_locks(tmp_path):
    """d-07: dos consumos registran dos líneas y el dry-run no registra."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    _emit(destination, store)
    for registrar in (True, True, False):
        decision = aff.consultar_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            superficie="test",
            ahora=NOW,
            store_path=store,
            registrar_uso=registrar,
        )
        assert decision.allowed is True
    auth_dir = destination / ".agent" / "runtime" / "authorizations"
    ledger = auth_dir / "uso.jsonl"
    lines = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert len(lines) == 2
    assert all(
        set(line)
        == {"hora", "message_id", "superficie", "backend", "modelo", "resultado"}
        for line in lines
    )
    assert all("thread_id" not in line for line in lines)
    assert (auth_dir / "uso.locks").is_dir()
    (auth_dir / "uso.locks").rmdir()
    (auth_dir / "uso.locks").write_text("not a directory", encoding="utf-8")
    denied = aff.consultar_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
    )
    assert denied.reason == "authorization-ledger-unwritable"


@pytest.mark.parametrize(
    "text, hours",
    [
        ("AUTORIZO codex/gpt-6.2-sol durante 2h", 2),
        ("AUTORIZO codex por 2h", 2),
        ("AUTORIZO codex/gpt-6.2-sol", 2),
        (_literal(hours=13), 13),
        ("autorizo codex/gpt-6.2-sol por 2h", 2),
        ("AUTORIZO codex/gpt-6.2-sol por 2h texto extra", 2),
    ],
)
def test_d08_only_exact_canonical_phrase_is_emitted(tmp_path, text, hours):
    """d-08: ninguna variante de redacción crea un registro."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store, text=text)
    with pytest.raises(ValueError):
        aff.emitir_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            horas=hours,
            store_path=store,
        )
    assert not (destination / ".agent" / "runtime" / "authorizations").exists()


def test_d09_focal_surface_is_hermetic_and_imports_shared_predicates():
    """d-09: la prueba solo usa el fixture y el proveedor común de predicados."""
    assert aff.CHAIN_HARD_MAX_DURATION_HOURS == 12
    assert callable(aff.open_store_ro)
    assert callable(aff.check_schema)
    assert callable(aff.sha256_text)


def test_d10_scope_selection_revalidates_and_uses_only_valid_record(tmp_path):
    """d-10: una mezcla de registros permite exactamente uno y audita su ID."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    _insert_message(store)
    _insert_message(
        store,
        message_id=MESSAGE_ID_2,
        text=_literal(model=OTHER_MODEL, hours=12),
    )
    _insert_message(
        store,
        message_id=MESSAGE_ID_3,
        created_at="2026-12-21T08:00:00.000Z",
        text=_literal(hours=1),
    )
    _emit(destination, store, message_id=MESSAGE_ID)
    aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID_2,
        backend=BACKEND,
        modelo=OTHER_MODEL,
        horas=12,
        store_path=store,
    )
    aff.emitir_autorizacion_fuera_vuelo(
        destino=destination,
        message_id=MESSAGE_ID_3,
        backend=BACKEND,
        modelo=MODEL,
        horas=1,
        store_path=store,
    )
    decision = aff.consultar_autorizacion_por_ambito(
        destino=destination,
        backend=BACKEND,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
    )
    assert decision.allowed is True
    assert decision.message_id == MESSAGE_ID
    lines = (
        (destination / ".agent" / "runtime" / "authorizations" / "uso.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    assert len(lines) == 1
    assert json.loads(lines[0])["message_id"] == MESSAGE_ID


@pytest.mark.parametrize("case", ["expired", "other", "backend", "empty"])
def test_d10_scope_selection_denies_without_valid_candidate(tmp_path, case):
    """d-10: sin candidato válido se conserva el motivo estable correspondiente."""
    destination = tmp_path / "destination"
    destination.mkdir()
    store = _build_store(tmp_path)
    if case == "expired":
        _insert_message(
            store,
            created_at="2026-12-21T08:00:00.000Z",
            text=_literal(hours=1),
        )
        aff.emitir_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=MODEL,
            horas=1,
            store_path=store,
        )
    elif case == "other":
        _insert_message(store)
        _replace_message_payload(store, MESSAGE_ID, text=_literal(model=OTHER_MODEL))
        aff.emitir_autorizacion_fuera_vuelo(
            destino=destination,
            message_id=MESSAGE_ID,
            backend=BACKEND,
            modelo=OTHER_MODEL,
            horas=2,
            store_path=store,
        )
    elif case == "backend":
        _insert_message(store)
        _emit(destination, store)
    expected = {
        "expired": "authorization-expired",
        "other": "authorization-scope-mismatch",
        "backend": "authorization-scope-mismatch",
        "empty": "authorization-missing",
    }[case]
    requested_backend = "otro-backend" if case == "backend" else BACKEND
    decision = aff.consultar_autorizacion_por_ambito(
        destino=destination,
        backend=requested_backend,
        modelo=MODEL,
        superficie="test",
        ahora=NOW,
        store_path=store,
        registrar_uso=False,
    )
    assert decision.allowed is False
    assert decision.reason == expected
