"""Pruebas del validador y medidor de obligaciones diferidas."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.flight import check_obligaciones_diferidas as od


def _new(**overrides):
    row = {
        "id": "OD-01",
        "que": "hacer algo",
        "dueno": "CO",
        "condicion_disparo": "ahora",
        "artefacto_esperado": "informe",
        "origen": "ticket",
        "estado": "PENDIENTE",
        "registrada_por": "test",
        "fecha": "2026-12-06",
        "condicion_medible": "ticket:WOT-1",
        "esquema": 2,
    }
    row.update(overrides)
    return row


def test_esquema_2_exige_todos_los_campos():
    row = _new(condicion_medible="")
    findings = od.validate_rows([row])
    assert any(
        item["level"] == "error" and "condicion_medible" in item["msg"]
        for item in findings
    )


def test_cli_rechaza_posicional_inesperado():
    with pytest.raises(SystemExit):
        od.main(["registro-inesperado.jsonl"])


def test_condicion_medible_blanca_es_faltante_en_nuevo_y_legacy():
    new_findings = od.validate_rows([_new(condicion_medible="   ")])
    legacy_findings = od.validate_rows([{"id": "OD-01", "condicion_medible": "   "}])
    assert any(
        item["level"] == "error" and "condicion_medible" in item["msg"]
        for item in new_findings
    )
    assert any(
        item["level"] == "aviso" and "condicion_medible" in item["msg"]
        for item in legacy_findings
    )


def test_legacy_es_tolerante_y_abierta_se_lee_como_pendiente():
    findings = od.validate_rows([{"id": "OD-1", "estado": "ABIERTA"}])
    assert findings and all(item["level"] == "aviso" for item in findings)
    assert od.normalized_state({"estado": "ABIERTA"}) == "PENDIENTE"


def test_duplicado_legacy_es_aviso_y_cli_rc_cero(tmp_path: Path):
    record = tmp_path / "REAL_COPY.jsonl"
    rows = [{"id": "OD-63", "estado": "ABIERTA"}, {"id": "OD-63", "estado": "HECHA"}]
    record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    findings = od.validate_rows(rows)
    assert findings and all(item["level"] == "aviso" for item in findings)
    assert od.main(["--registro", str(record), "--json"]) == 0


def test_duplicado_esquema_2_es_error_y_cli_rc_uno(tmp_path: Path):
    record = tmp_path / "new.jsonl"
    rows = [_new(), _new(que="distinto")]
    record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    findings = od.validate_rows(rows)
    assert any(
        item["level"] == "error" and item["msg"] == "id duplicado" for item in findings
    )
    assert od.main(["--registro", str(record), "--json"]) == 1


def test_descartada_legacy_sin_motivo_es_aviso_y_cli_rc_cero(tmp_path: Path):
    record = tmp_path / "legacy.jsonl"
    record.write_text(json.dumps({"id": "OD-01", "estado": "DESCARTADA"}) + "\n")
    findings = od.validate_rows([{"id": "OD-01", "estado": "DESCARTADA"}])
    assert findings and all(item["level"] == "aviso" for item in findings)
    assert od.main(["--registro", str(record), "--json"]) == 0


def test_descartada_esquema_2_sin_motivo_es_error_y_cli_rc_uno(tmp_path: Path):
    record = tmp_path / "new.jsonl"
    row = _new(estado="DESCARTADA")
    record.write_text(json.dumps(row) + "\n")
    findings = od.validate_rows([row])
    assert any(item["level"] == "error" for item in findings)
    assert od.main(["--registro", str(record), "--json"]) == 1


def test_read_rows_falla_cerrado_y_resolve_registro(tmp_path: Path):
    with pytest.raises(od.ODReadError):
        od.read_rows(tmp_path / "missing.jsonl")
    record = tmp_path / "OBLIGACIONES_DIFERIDAS_x.jsonl"
    record.write_text(json.dumps(_new()) + "\n", encoding="utf-8")
    assert od.read_rows(record)[0]["id"] == "OD-01"
    with pytest.raises(od.ODResolveError):
        od.resolve_registro(tmp_path)


def test_measure_conditions_ticket_and_usuario(tmp_path: Path):
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text("WOT-1 cerrado\n", encoding="utf-8")
    rows = [_new(), _new(id="OD-02", condicion_medible="usuario")]
    done, unmeasured = od.measure_conditions(rows, tmp_path, tmp_path, {})
    assert done == {"OD-01"}
    assert unmeasured == {"OD-02"}


def test_measure_conditions_ignora_en_curso(tmp_path: Path):
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text("WOT-1 cerrado\n", encoding="utf-8")
    done, unmeasured = od.measure_conditions(
        [_new(estado="EN_CURSO")], tmp_path, tmp_path, {}
    )
    assert done == set() and unmeasured == set()
