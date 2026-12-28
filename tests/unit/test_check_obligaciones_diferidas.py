"""Pruebas del validador y medidor de obligaciones diferidas."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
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


def _276d_state_fixture(
    tmp_path: Path,
    live: tuple[str, ...] = (),
    archived: tuple[tuple[str, str], ...] = (),
    extra_archive: tuple[str, ...] = (),
) -> Path:
    """Before: tmp_path es una carpeta temporal vacia.
    During: escribe backlog y archivo con filas tabulares y texto adicional.
    After: devuelve el destino que contiene ambos ficheros.
    """
    collaboration = tmp_path / ".agent" / "collaboration"
    archive = collaboration / "_archive"
    archive.mkdir(parents=True)
    (collaboration / "backlog.md").write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n"
        + "".join(
            f"| Alta | {ticket} | vivo | scope | pending | - | test | - |\n"
            for ticket in live
        ),
        encoding="utf-8",
    )
    (archive / "backlog_done.md").write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n"
        + "".join(
            f"| Alta | {ticket} | archivado | scope | {state} | - | test | - |\n"
            for ticket, state in archived
        )
        + "".join(extra_archive),
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("vivo", "vivo"),
        ("vivo_y_archivado", "vivo"),
        ("completed", "completed"),
        ("superseded", "otro"),
        ("mezcla", "otro"),
        ("primera_celda", "otro"),
        ("ausente", "ausente"),
    ],
    ids=[
        "vivo",
        "vivo_y_archivado",
        "completed",
        "superseded",
        "mezcla",
        "primera_celda",
        "ausente",
    ],
)
def test_276d_d05_estado(tmp_path: Path, case: str, expected: str) -> None:
    """Before: el ticket aparece en una combinacion controlada de celdas y estados.
    During: calcula ticket_state contra backlog.md y backlog_done.md reales.
    After: devuelve exactamente el estado canonico esperado para el caso.
    """
    ticket = "WOT-2026-100a"
    live = ()
    archived = ()
    extra = ()
    if case == "vivo":
        live = (ticket,)
    elif case == "vivo_y_archivado":
        live = (ticket,)
        archived = ((ticket, "completed"),)
    elif case == "completed":
        archived = ((ticket, "completed"),)
    elif case == "superseded":
        archived = ((ticket, "superseded"),)
    elif case == "mezcla":
        archived = ((ticket, "completed"), (ticket, "superseded"))
    elif case == "primera_celda":
        extra = (f"| {ticket} | completed | nota |\n",)
    else:
        extra = (
            f"| Alta | otro-id | titulo {ticket} | scope | completed | - | test | - |\n",
            f"prosa {ticket} suelta\n",
        )
    destination = _276d_state_fixture(tmp_path, live, archived, extra)
    result = od.ticket_state(ticket, destination)
    assert result == expected, f"d-05 estado: {case} -> {result}"


@pytest.mark.parametrize(
    "case",
    ["sin_backlog", "sin_archivo", "no_utf8"],
    ids=["sin_backlog", "sin_archivo", "no_utf8"],
)
def test_276d_d05_ilegible(tmp_path: Path, case: str) -> None:
    """Before: falta uno de los ficheros de backlog o contiene bytes invalidos.
    During: elimina o corrompe el fichero y consulta ticket_state.
    After: devuelve None para distinguir lectura ilegible de ticket ausente.
    """
    destination = _276d_state_fixture(tmp_path, ("WOT-2026-100a",))
    collaboration = destination / ".agent" / "collaboration"
    if case == "sin_backlog":
        (collaboration / "_archive" / "backlog_done.md").write_text(
            "| Alta | WOT-2026-100a | archivado | scope | completed | - | test | - |\n",
            encoding="utf-8",
        )
        (collaboration / "backlog.md").unlink()
    elif case == "sin_archivo":
        (collaboration / "_archive" / "backlog_done.md").unlink()
    else:
        (collaboration / "backlog.md").write_bytes(b"\xff")
    result = od.ticket_state("WOT-2026-100a", destination)
    assert result is None, f"d-05 ilegible: {case} -> {result}"


def test_measure_conditions_ignora_en_curso(tmp_path: Path):
    archive = tmp_path / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True)
    (archive / "backlog_done.md").write_text("WOT-1 cerrado\n", encoding="utf-8")
    done, unmeasured = od.measure_conditions(
        [_new(estado="EN_CURSO")], tmp_path, tmp_path, {}
    )
    assert done == set() and unmeasured == set()


def _582b_git(repo: Path, *args: str) -> str:
    """Before: repo es un repositorio git de juguete ya inicializado.
    During: ejecuta git con identidad explicita, -C <repo>, check y captura.
    After: devuelve stdout tras ejecutar correctamente el comando (DoD b-06).
    """
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _582b_ob_context(tmp_path: Path):
    """Before: tmp_path esta vacio.
    During: crea destino y motor git con upstream y un commit local no publicado.
    After: devuelve el contexto OB, el registro y backlog.md reales (DoD b-03..b-06).
    """
    from scripts.flight import close_pipeline as cp

    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    for repo in (motor, destino):
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _582b_git(repo, "commit", "--allow-empty", "-m", "base")
        bare = Path(str(repo) + ".git")
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        _582b_git(repo, "remote", "add", "origin", str(bare))
        _582b_git(repo, "push", "-q", "-u", "origin", "main")
        _582b_git(repo, "commit", "--allow-empty", "-m", "local")
    collaboration = destino / ".agent" / "collaboration"
    archive = collaboration / "_archive"
    archive.mkdir(parents=True)
    backlog = collaboration / "backlog.md"
    backlog.write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| Alta | WOT-2026-1a | vivo | x | pending | WOT-2026-3c | x | - |\n",
        encoding="utf-8",
    )
    (archive / "backlog_done.md").write_text(
        "| Alta | WOT-2026-2b | hecho; cita a WOT-2026-1a |\n", encoding="utf-8"
    )
    flight = destino / ".agent" / "runtime" / "flight" / "ob"
    flight.mkdir(parents=True)
    record = flight / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    record.write_text("", encoding="utf-8")
    context = cp.PhaseContext(
        project_root=destino,
        motor_root=motor,
        pipeline_id="ob",
        state_path=destino / "state.json",
        repo_roots={"motor": motor, "destino": destino},
    )
    assert not (
        motor / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    ).exists()
    return context, record, backlog, motor, destino


def _582b_ob_verdict(context, record: Path, condition: str) -> str:
    """Before: context y record pertenecen a un fixture OB real.
    During: escribe una obligacion y ejecuta la barrera de cierre.
    After: devuelve el veredicto emitido por la barrera (DoD b-03..b-06).
    """
    from scripts.flight import close_pipeline as cp

    row = _new(condicion_medible=condition, backlog_ref="WOT-2026-1a")
    record.write_text(json.dumps(row) + "\n", encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()):
        return cp._run_obligations_barrier(context, {"cierre_vuelo": True})["verdict"]


def test_582b_b03_ticket_vivo_citado_en_el_archivo(tmp_path: Path) -> None:
    """Before: backlog.md contiene una fila viva y el archivo cita el mismo ticket.
    During: ejecuta la barrera OB con ticket:WOT-2026-1a.
    After: la fila viva prevalece y el veredicto es GREEN (DoD b-03).
    """
    context, record, _backlog, _motor, _destino = _582b_ob_context(tmp_path)
    assert "WOT-2026-1a" in (
        context.project_root / ".agent/collaboration/_archive/backlog_done.md"
    ).read_text(encoding="utf-8")
    assert _582b_ob_verdict(context, record, "ticket:WOT-2026-1a") == "GREEN"


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("ticket:WOT-2026-2b", "FAIL"),
        ("ticket:WOT-2026-3c", "NO_VERIFICABLE"),
        ("ticket:WOT-2026-9z", "NO_VERIFICABLE"),
    ],
    ids=["archivado", "depende_de", "desconocido"],
)
def test_582b_b04_lo_demas_como_hoy(
    tmp_path: Path, condition: str, expected: str
) -> None:
    """Before: el ticket no tiene una fila viva en la segunda celda.
    During: mide la condicion mediante la barrera OB.
    After: conserva FAIL o NO_VERIFICABLE segun el archivo y la legibilidad (DoD b-04).
    """
    context, record, _backlog, _motor, _destino = _582b_ob_context(tmp_path)
    assert _582b_ob_verdict(context, record, condition) == expected


@pytest.mark.parametrize(
    ("ticket", "payload", "expected"),
    [
        ("WOT-2026-2b", None, "FAIL"),
        ("WOT-2026-9z", None, "NO_VERIFICABLE"),
        ("WOT-2026-2b", b"\xff\xfe\xff", "FAIL"),
        ("WOT-2026-9z", b"\xff\xfe\xff", "NO_VERIFICABLE"),
    ],
    ids=[
        "ausente_archivado",
        "ausente_desconocido",
        "ilegible_archivado",
        "ilegible_desconocido",
    ],
)
def test_582b_b05_backlog_ausente_o_ilegible(
    tmp_path: Path, ticket: str, payload: bytes | None, expected: str
) -> None:
    """Before: backlog.md falta o no es UTF-8 y el archivo contiene o no el ticket.
    During: ejecuta la barrera OB con el fixture de cierre.
    After: un archivo ilegible conserva el resultado fail-closed (DoD b-05).
    """
    context, record, backlog, _motor, _destino = _582b_ob_context(tmp_path)
    if payload is None:
        backlog.unlink()
    else:
        backlog.write_bytes(payload)
    assert _582b_ob_verdict(context, record, "ticket:" + ticket) == expected


@pytest.mark.parametrize(
    "condition",
    ["usuario", "fecha:2027-01-15", "ticket:WOT-2026-1a", "push:motor", "push:destino"],
    ids=["usuario", "fecha", "ticket", "push_motor", "push_destino"],
)
def test_582b_b06_lo_que_el_alta_acepta_el_cierre_lo_mide(
    tmp_path: Path, condition: str
) -> None:
    """Before: destino y motor tienen upstream y un commit local pendiente.
    During: crea la fila mediante registrar_od.main y ejecuta la barrera OB.
    After: toda forma aceptada por el alta produce GREEN (DoD b-06).
    """
    from scripts.flight import close_pipeline as cp, registrar_od

    context, record, _backlog, motor, destino = _582b_ob_context(tmp_path)
    for repo in (motor, destino):
        count = _582b_git(repo, "rev-list", "--count", "@{upstream}..HEAD").strip()
        assert count == "1"
    values = {
        "que": "hacer",
        "dueno": "CO",
        "condicion_disparo": "ahora",
        "artefacto_esperado": "evidencia",
        "origen": "ticket",
        "estado": "PENDIENTE",
        "registrada_por": "test",
        "condicion_medible": condition,
    }
    argv = ["add", "--registro", str(record), "--backlog-ref", "WOT-2026-1a"]
    for key, value in values.items():
        argv.extend(["--" + key.replace("_", "-"), value])
    assert registrar_od.main(argv) == 0
    with contextlib.redirect_stdout(io.StringIO()):
        verdict = cp._run_obligations_barrier(context, {"cierre_vuelo": True})[
            "verdict"
        ]
    assert verdict == "GREEN"
