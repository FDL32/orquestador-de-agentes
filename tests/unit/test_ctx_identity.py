"""Pruebas de resolución de identidad T3 para ctx_tick."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import uuid
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "scripts" / "flight" / "ctx_identity.py"
SPEC = importlib.util.spec_from_file_location("ctx_identity", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("no se pudo cargar ctx_identity.py")
ctx_identity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ctx_identity)


THREAD_ID = "thread-1"
PROVIDER_ID = "provider-1"
NATIVE_ID = str(uuid.uuid4())


def _db(tmp_path: Path, *, driver: str = "claudeAgent", payload: dict | None = None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            active_provider_thread_id TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            provider_thread_id TEXT PRIMARY KEY,
            driver TEXT,
            payload_json TEXT
        );
        """
    )
    value = payload or {
        "nativeThreadRef": {
            "driver": driver,
            "nativeId": NATIVE_ID,
            "strength": "strong",
        }
    }
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
        (THREAD_ID, PROVIDER_ID),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?)",
        (PROVIDER_ID, driver, json.dumps(value)),
    )
    connection.commit()
    connection.close()
    return path


def _home(tmp_path: Path, native_id: str = NATIVE_ID, count: int = 1) -> Path:
    home = tmp_path / "claude"
    for index in range(count):
        project = home / "projects" / f"project-{index}"
        project.mkdir(parents=True, exist_ok=True)
        (project / f"{native_id}.jsonl").write_text(
            '{"type":"user","message":{"content":"RELEVO APLICADO"}}\n',
            encoding="utf-8",
        )
    return home


def test_resolve_validates_schema_and_returns_one_transcript(tmp_path: Path) -> None:
    database = _db(tmp_path)
    home = _home(tmp_path)

    result = ctx_identity.resolve(THREAD_ID, database, home)

    assert result["motivo"] is None
    assert result["fuente"] == "t3_store"
    assert result["native_id"] == NATIVE_ID
    assert Path(result["transcript_path"]).is_file()
    assert result["project_dir"] == str(Path(result["transcript_path"]).parent)


def test_resolve_reports_ambiguous_and_unknown_schema(tmp_path: Path) -> None:
    database = _db(tmp_path)
    home = _home(tmp_path, count=2)
    assert ctx_identity.resolve(THREAD_ID, database, home)["motivo"] == (
        "transcript_ambiguo"
    )

    broken = tmp_path / "broken.sqlite"
    sqlite3.connect(broken).close()
    assert ctx_identity.resolve(THREAD_ID, broken, home)["motivo"] == (
        "esquema_desconocido"
    )


def test_resolve_reports_store_thread_and_transcript_absence(tmp_path: Path) -> None:
    assert (
        ctx_identity.resolve(THREAD_ID, tmp_path / "missing.sqlite", tmp_path)["motivo"]
        == "sin_store"
    )

    database = _db(tmp_path / "unknown-thread")
    home = _home(tmp_path / "unknown-thread-home")
    assert ctx_identity.resolve("missing-thread", database, home)["motivo"] == (
        "hilo_desconocido"
    )

    empty_home = tmp_path / "empty-home" / "claude"
    (empty_home / "projects").mkdir(parents=True)
    database = _db(tmp_path / "no-transcript")
    assert ctx_identity.resolve(THREAD_ID, database, empty_home)["motivo"] == (
        "sin_transcript"
    )


def test_resolve_rejects_weak_uuid_driver_and_unknown_home(tmp_path: Path) -> None:
    cases = (
        (
            {"nativeThreadRef": {"nativeId": "not-a-uuid", "strength": "strong"}},
            "identidad_debil",
        ),
        (
            {"nativeThreadRef": {"nativeId": NATIVE_ID, "strength": "weak"}},
            "identidad_debil",
        ),
        (None, "driver_no_soportado"),
    )
    for index, (payload, expected) in enumerate(cases):
        database = _db(
            tmp_path / f"case-{index}",
            driver="other" if payload is None else "claudeAgent",
            payload=payload,
        )
        home = _home(tmp_path / f"home-{index}")
        assert ctx_identity.resolve(THREAD_ID, database, home)["motivo"] == expected

    database = _db(tmp_path / "home-missing")
    assert ctx_identity.resolve(THREAD_ID, database, tmp_path / "absent")["motivo"] == (
        "home_desconocido"
    )


def test_resolve_detects_shared_native_id(tmp_path: Path) -> None:
    database = _db(tmp_path)
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?)",
        (
            "provider-2",
            "claudeAgent",
            json.dumps(
                {
                    "nativeThreadRef": {
                        "driver": "claudeAgent",
                        "nativeId": NATIVE_ID,
                        "strength": "strong",
                    }
                }
            ),
        ),
    )
    connection.commit()
    connection.close()

    result = ctx_identity.resolve(THREAD_ID, database, _home(tmp_path))

    assert result["motivo"] == "identidad_compartida"
