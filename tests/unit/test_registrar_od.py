"""Pruebas de alta, estados y migración del registro OD."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.flight import registrar_od


def _record(tmp_path: Path) -> Path:
    path = tmp_path / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    path.write_text("", encoding="utf-8")
    return path


def _args(**changes):
    values = {
        "que": "hacer",
        "dueno": "CO",
        "condicion_disparo": "ahora",
        "artefacto_esperado": "evidencia",
        "origen": "ticket",
        "estado": "PENDIENTE",
        "registrada_por": "test",
        "condicion_medible": "usuario",
    }
    values.update(changes)
    return values


def test_add_rechaza_incompleta_sin_escribir(tmp_path: Path):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args(que="")) != 0
    assert record.read_text(encoding="utf-8") == ""


def test_add_asigna_id_y_set_state_es_atomico(tmp_path: Path):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args()) == 0
    assert registrar_od.add(record, _args()) == 0
    rows = [
        json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["id"] for row in rows] == ["OD-01", "OD-02"]
    assert registrar_od.set_state(record, "OD-01", "DESCARTADA", "decision") == 0
    assert (
        json.loads(record.read_text(encoding="utf-8").splitlines()[0])["motivo"]
        == "decision"
    )


def test_migrate_hace_backup_promueve_completas_y_es_idempotente(tmp_path: Path):
    record = _record(tmp_path)
    legacy = {"id": "OD-01", "fecha": "2026-12-06", **_args()}
    record.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) == 0
    first = record.read_text(encoding="utf-8")
    assert json.loads(first)["esquema"] == 2
    assert list(tmp_path.glob(record.name + ".bak.*"))
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) == 0
    assert record.read_text(encoding="utf-8") == first
