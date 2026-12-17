"""Pruebas de alta, estados y migración del registro OD."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from scripts.flight import registrar_od


def _record(tmp_path: Path) -> Path:
    path = tmp_path / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    path.write_text("", encoding="utf-8")
    return path


def _close_pipeline_backlog_ref_pattern() -> str:
    """Before: el gate OB declara su regex en ``close_pipeline.py``.
    During: lee la fuente y extrae el literal usado con ``reference``.
    After: devuelve el patrón productivo para una comparación exacta.
    """
    source_path = (
        Path(__file__).resolve().parents[2] / "scripts" / "flight" / "close_pipeline.py"
    )
    try:
        source = source_path.read_text(encoding="utf-8")
    except OSError as exc:
        pytest.fail(f"no se pudo leer el gate OB: {exc}")
    match = re.search(
        r"re\.fullmatch\(\s*r(?P<quote>['\"])(?P<pattern>.*?)(?P=quote)\s*,\s*reference",
        source,
    )
    assert match is not None, "no se encontró el patrón backlog_ref del gate OB"
    return match.group("pattern")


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
        "backlog_ref": "WOT-2026-427a",
    }
    values.update(changes)
    return values


def test_add_rechaza_incompleta_sin_escribir(tmp_path: Path):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args(que="")) != 0
    assert record.read_text(encoding="utf-8") == ""


def test_add_fecha_blanca_usa_hoy(tmp_path: Path):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args(fecha="   ")) == 0
    assert (
        json.loads(record.read_text(encoding="utf-8"))["fecha"]
        == dt.date.today().isoformat()
    )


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


def test_set_state_devuelve_error_si_atomic_replace_falla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args()) == 0
    before = record.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("replace failed")

    monkeypatch.setattr(registrar_od.os, "replace", fail_replace)
    assert registrar_od.set_state(record, "OD-01", "HECHA") == 2
    assert record.read_bytes() == before


def test_migrate_devuelve_error_si_atomic_replace_falla(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    record = _record(tmp_path)
    legacy = {"id": "OD-01", "fecha": "2026-12-06", **_args()}
    record.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    before = record.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("replace failed")

    monkeypatch.setattr(registrar_od.os, "replace", fail_replace)
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) == 2
    assert record.read_bytes() == before


def test_set_state_rechaza_id_duplicado_sin_escribir(tmp_path: Path):
    record = _record(tmp_path)
    rows = [
        {"id": "OD-63", "estado": "PENDIENTE"},
        {"id": "OD-63", "estado": "EN_CURSO"},
    ]
    record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    before = record.read_bytes()
    assert registrar_od.set_state(record, "OD-63", "HECHA") != 0
    assert record.read_bytes() == before


def test_migrate_no_promueve_condicion_medible_blanca(tmp_path: Path):
    record = _record(tmp_path)
    legacy = {"id": "OD-01", "fecha": "2026-12-06", **_args(condicion_medible="   ")}
    record.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    before = record.read_bytes()
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) == 0
    assert record.read_bytes() == before
    assert not list(tmp_path.glob(record.name + ".bak.*"))


def test_cli_add_escribe_solo_campos_de_usuario(tmp_path: Path):
    record = _record(tmp_path)
    argv = ["add", "--registro", str(record)]
    for key, value in _args().items():
        argv.extend(["--" + key.replace("_", "-"), value])
    assert registrar_od.main(argv) == 0
    row = json.loads(record.read_text(encoding="utf-8"))
    assert row["id"] == "OD-01" and row["esquema"] == 2
    assert row["backlog_ref"] == "WOT-2026-427a"
    assert "command" not in row and "registro" not in row


def test_cli_add_incompleto_no_cambia_registro(tmp_path: Path):
    record = _record(tmp_path)
    argv = ["add", "--registro", str(record)]
    values = _args()
    values.pop("que")
    for key, value in values.items():
        argv.extend(["--" + key.replace("_", "-"), value])
    assert registrar_od.main(argv) != 0
    assert record.read_text(encoding="utf-8") == ""


def test_add_concurrent_conserva_ids_distintos(tmp_path: Path):
    record = _record(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: registrar_od.add(record, _args()), range(2)))
    rows = [
        json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()
    ]
    assert results == [0, 0]
    assert {row["id"] for row in rows} == {"OD-01", "OD-02"}


def test_add_reclama_lock_obsoleto(tmp_path: Path):
    record = _record(tmp_path)
    lock = record.with_name(record.name + ".lock")
    lock.write_text("stale", encoding="utf-8")
    stale = time.time() - 120
    os.utime(lock, (stale, stale))
    assert registrar_od.add(record, _args()) == 0
    assert json.loads(record.read_text(encoding="utf-8"))["id"] == "OD-01"
    assert not lock.exists()


@pytest.mark.parametrize("estado", ["PENDIENTE", "EN_CURSO"])
def test_add_rechaza_abierta_sin_backlog_ref_sin_escribir(
    tmp_path: Path, estado: str, capsys: pytest.CaptureFixture[str]
):
    record = _record(tmp_path)
    values = _args(estado=estado)
    values.pop("backlog_ref")
    assert registrar_od.add(record, values) != 0
    assert record.read_bytes() == b""
    error = capsys.readouterr().err
    assert "backlog_ref" in error
    assert registrar_od.BACKLOG_REF_FORMAT in error


@pytest.mark.parametrize("backlog_ref", ["WOT-2026-427abc", "sin-id", ""])
def test_add_rechaza_backlog_ref_invalido_sin_escribir(
    tmp_path: Path, backlog_ref: str, capsys: pytest.CaptureFixture[str]
):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args(backlog_ref=backlog_ref)) != 0
    assert record.read_bytes() == b""
    assert "backlog_ref" in capsys.readouterr().err


def test_add_descartada_con_motivo_no_exige_backlog_ref(tmp_path: Path):
    record = _record(tmp_path)
    values = _args(estado="DESCARTADA", motivo="decision")
    values.pop("backlog_ref")
    assert registrar_od.add(record, values) == 0
    row = json.loads(record.read_text(encoding="utf-8"))
    assert row["estado"] == "DESCARTADA"
    assert row["motivo"] == "decision"
    assert "backlog_ref" not in row


def test_add_hecha_no_exige_backlog_ref_pero_valida_formato_si_se_da(
    tmp_path: Path,
):
    record = _record(tmp_path)
    values = _args(estado="HECHA")
    values.pop("backlog_ref")
    assert registrar_od.add(record, values) == 0
    assert json.loads(record.read_text(encoding="utf-8"))["estado"] == "HECHA"

    invalid_record = tmp_path / "OBLIGACIONES_DIFERIDAS_invalid.jsonl"
    invalid_record.write_text("", encoding="utf-8")
    assert (
        registrar_od.add(
            invalid_record,
            _args(estado="HECHA", backlog_ref="WOT-2026-427abc"),
        )
        != 0
    )
    assert invalid_record.read_bytes() == b""


def test_add_conserva_bytes_legacy_y_anade_alta_valida(tmp_path: Path):
    record = _record(tmp_path)
    legacy = b'{"id":"OD-legacy","estado":"PENDIENTE","que":"legacy"}\r\n'
    record.write_bytes(legacy)
    assert registrar_od.add(record, _args()) == 0
    updated = record.read_bytes()
    assert updated.startswith(legacy)
    assert json.loads(updated[len(legacy) :].decode("utf-8"))["backlog_ref"] == (
        "WOT-2026-427a"
    )


def test_cli_add_rechaza_backlog_ref_invalido_sin_escribir(tmp_path: Path):
    record = _record(tmp_path)
    argv = ["add", "--registro", str(record)]
    for key, value in _args(backlog_ref="WOT-2026-427abc").items():
        argv.extend(["--" + key.replace("_", "-"), value])
    assert registrar_od.main(argv) != 0
    assert record.read_bytes() == b""


def test_backlog_ref_parity_with_close_pipeline_gate():
    gate_pattern = _close_pipeline_backlog_ref_pattern()
    assert registrar_od.BACKLOG_REF_RE.pattern == gate_pattern
    gate_re = re.compile(gate_pattern)
    cases = {
        "WOT-2026-427a": True,
        "WOT-2026-025w": True,
        "WOT-2026-408": True,
        "WOT-2026-427ab": True,
        "WOT-2026-427abc": False,
        "sin-id": False,
        "": False,
    }
    assert all(
        registrar_od._is_valid_backlog_ref(value)
        == bool(gate_re.fullmatch(value))
        == expected
        for value, expected in cases.items()
    )


def test_add_rechaza_descartada_sin_motivo(tmp_path: Path):
    record = _record(tmp_path)
    assert registrar_od.add(record, _args(estado="DESCARTADA")) != 0
    assert record.read_text(encoding="utf-8") == ""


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


def test_migrate_niega_ticket_cumplido_sin_backup_ni_escritura(tmp_path: Path):
    record = _record(tmp_path)
    legacy = {
        "id": "OD-01",
        "fecha": "2026-12-06",
        **_args(condicion_medible="ticket:WOT-1"),
    }
    record.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text("WOT-1 cerrado\n", encoding="utf-8")
    before = record.read_bytes()
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) != 0
    assert record.read_bytes() == before
    assert not list(tmp_path.glob(record.name + ".bak.*"))


def test_migrate_niega_ticket_cumplido_sin_id(tmp_path: Path):
    record = _record(tmp_path)
    legacy = _args(condicion_medible="ticket:WOT-1")
    record.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text("WOT-1 cerrado\n", encoding="utf-8")
    before = record.read_bytes()
    assert registrar_od.migrate(record, tmp_path, tmp_path, {}) != 0
    assert record.read_bytes() == before
    assert not list(tmp_path.glob(record.name + ".bak.*"))


def test_cli_migrate_push_con_repo_root_se_niega(tmp_path: Path, monkeypatch):
    record = _record(tmp_path)
    record.write_text(
        json.dumps(
            {
                "id": "OD-01",
                "fecha": "2026-12-06",
                **_args(condicion_medible="push:motor"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    repo = tmp_path / "motor"
    repo.mkdir()
    monkeypatch.setattr(registrar_od.od, "_push_done", lambda path: path == repo)
    before = record.read_bytes()
    assert (
        registrar_od.main(
            [
                "migrate",
                "--registro",
                str(record),
                "--project-root",
                str(tmp_path),
                "--motor-root",
                str(tmp_path),
                "--repo-root",
                f"motor={repo}",
            ]
        )
        != 0
    )
    assert record.read_bytes() == before
    assert not list(tmp_path.glob(record.name + ".bak.*"))


def test_cli_migrate_push_sin_repo_root_se_niega(tmp_path: Path, monkeypatch):
    record = _record(tmp_path)
    record.write_text(
        json.dumps(
            {
                "id": "OD-01",
                "fecha": "2026-12-06",
                **_args(condicion_medible="push:motor"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(registrar_od.od, "_push_done", lambda path: True)
    before = record.read_bytes()
    assert (
        registrar_od.main(
            [
                "migrate",
                "--registro",
                str(record),
                "--project-root",
                str(tmp_path),
                "--motor-root",
                str(tmp_path),
            ]
        )
        != 0
    )
    assert record.read_bytes() == before
    assert not list(tmp_path.glob(record.name + ".bak.*"))
