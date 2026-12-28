"""Pruebas TDD del registrador de lentes T3 WOT-2026-143e."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import (
    check_loop_execution as cle,
    ensemble_dispatch as ed,
    filter_lens_output as flo,
)
from scripts.filter_lens_output import has_substantive_remainder
from scripts.flight import record_t3_lens as rtl, resolver_asignacion


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "record_t3_lens.py"
COMMIT = "a" * 40
LOOP_ID = "UNI-2"
INTEGRATE = ROOT / "scripts" / "flight" / "integrate_ticket.py"


def _distinct_registered_lens_key(config: dict, anchor_key: str = "BA273") -> str:
    """Before: el panel declara candidatos y el registro sus familias.
    During: deriva las claves elegibles y escoge la primera de familia distinta.
    After: devuelve una identidad determinista o falla ruidosamente.
    """
    registry = config["ensemble_registry"]["backend_keys"]
    anchor = registry.get(anchor_key)
    assert isinstance(anchor, dict), f"falta la clave ancla del registro: {anchor_key}"
    eligible = resolver_asignacion.derive_eligible(config["asignaciones"], config)
    matches = [
        key
        for key in eligible
        if key != anchor_key
        and isinstance(registry.get(key), dict)
        and registry[key].get("family") != anchor.get("family")
    ]
    assert matches, (
        "no existe una lente elegible de familia distinta a "
        f"{anchor_key} ({anchor.get('family')!r})"
    )
    return matches[0]


def _reject_duplicate_json_keys(pairs):
    """Before: ``pairs`` conserva el texto antes de construir el dict.
    During: rechaza la segunda aparicion de cada clave JSON.
    After: devuelve un dict solo cuando todas las claves son unicas.
    """
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"clave JSON duplicada: {key}")
        result[key] = value
    return result


def _record_command(
    project_root: Path,
    output: Path,
    *,
    commit: str = COMMIT,
    ticket: str = "WOT-2026-143e",
    nonce: str = "nonce-143e",
    candidato: str = "BA273",
    veredicto: str = "APPROVE",
    extra: tuple[str, ...] = (),
) -> list[str]:
    """Before: recibe el mundo temporal y la identidad declarada.
    During: construye la invocación productiva del CLI.
    After: devuelve argumentos sin añadir flags de identidad libres.
    """
    return [
        sys.executable,
        str(SCRIPT),
        "record",
        "--project-root",
        str(project_root),
        "--ticket",
        ticket,
        "--commit-sha",
        commit,
        "--loop-id",
        LOOP_ID,
        "--nonce",
        nonce,
        "--candidato",
        candidato,
        "--veredicto",
        veredicto,
        "--salida",
        str(output),
        "--thread-id",
        "mcp:launch:test-143e",
        *extra,
    ]


def _emit(
    project_root: Path, *, commit: str = COMMIT, nonce: str = "nonce-143e"
) -> str:
    """Before: project_root es un destino temporal.
    During: emite un nonce real mediante la API canónica.
    After: devuelve el nonce persistido para la prueba.
    """
    emitted, _path = ed.emit_nonce(
        project_root,
        commit_sha=commit,
        loop_id=LOOP_ID,
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
        nonce=nonce,
    )
    return emitted


def _run(
    project_root: Path,
    output: Path,
    *,
    commit: str = COMMIT,
    ticket: str = "WOT-2026-143e",
    nonce: str = "nonce-143e",
    candidato: str = "BA273",
    veredicto: str = "APPROVE",
    extra: tuple[str, ...] = (),
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Before: el registrador y sus argumentos están preparados.
    During: ejecuta el mismo subprocess que usaría la IM.
    After: devuelve stdout, stderr y rc observables.
    """
    return subprocess.run(
        _record_command(
            project_root,
            output,
            commit=commit,
            ticket=ticket,
            nonce=nonce,
            candidato=candidato,
            veredicto=veredicto,
            extra=extra,
        ),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _scorecard_bytes(project_root: Path) -> bytes | None:
    """Before: puede no existir scorecard.
    During: lee solo el artefacto de escritura del registrador.
    After: devuelve bytes o None como sentinela de ausencia.
    """
    path = project_root / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    return path.read_bytes() if path.exists() else None


def _substantive_output(nonce: str) -> str:
    """Construye una salida mínima que aporta prosa y conserva el nonce."""
    return f"Incorrecto: hallazgo sustantivo para {nonce}.\nVEREDICTO: APPROVE"


def _matrix_output(
    nonce: str, declaration: str | None = None, *, first_line_bare: bool = False
) -> str:
    """Construye la fixture base comun de la matriz 580a."""
    prose = f"Fixture base: analisis sustantivo y verificable para {nonce}."
    if first_line_bare:
        return f"{declaration}\n{prose}"
    return prose if declaration is None else f"{prose}\n{declaration}"


_M03_FORMS = (
    ("VEREDICTO: APPROVE", False),
    ("DECISION: APPROVE", False),
    ("veredicto: approve", False),
    ("  VEREDICTO: APPROVE", False),
    ("## VEREDICTO: APPROVE", False),
    ("> VEREDICTO: APPROVE", False),
    ("- VEREDICTO: APPROVE", False),
    ("- **VEREDICTO:** APPROVE", False),
    ("> ## VEREDICTO: APPROVE", False),
    ("* _VEREDICTO_: APPROVE", False),
    ("## **Veredicto**: approve", False),
    ("**VEREDICTO:** APPROVE", False),
    ("VEREDICTO : APPROVE", False),
    ("VEREDICTO #: APPROVE", False),
    ("VEREDICTO**: APPROVE", False),
    ("VEREDICTO>: APPROVE", False),
    ("VEREDICTO__: APPROVE", False),
    ("__VEREDICTO__: APPROVE", False),
    ("`VEREDICTO`: APPROVE", False),
    ("\ufeffVEREDICTO: APPROVE", True),
    ("VEREDICTO: **APPROVE**", False),
    ("APPROVE", True),
    ("VEREDICTO: _APPROVE_", False),
    ("\n\napprove", True),
    ("VEREDICTO: APPROVE\r\n", False),
    ("approve", True),
    ("**APPROVE**", True),
)
_M03_FORM_IDS = (
    "veredicto",
    "decision",
    "minusculas",
    "espacios-delante",
    "hash",
    "mayor",
    "guion",
    "guion-decorado",
    "mayor-hash",
    "asterisco-guion-bajo",
    "hash-asteriscos",
    "decorado",
    "espacio-entre",
    "hash-entre",
    "asteriscos-entre",
    "mayor-entre",
    "guion-bajo-entre",
    "guion-bajo-delante",
    "grave",
    "bom",
    "valor-decorado",
    "desnudo-primera-linea",
    "guion-bajo-no-letra",
    "blancos-antes-del-desnudo",
    "crlf",
    "desnudo-minusculas",
    "desnudo-decorado",
)


def _m03_content(nonce: str, line: str, first_line_bare: bool) -> str:
    """Construye una salida m-03, colocando BOM solo al inicio del fichero."""
    if line.startswith("\ufeff"):
        return "\ufeff" + _matrix_output(nonce, line[1:], first_line_bare=True)
    return _matrix_output(nonce, line, first_line_bare=first_line_bare)


def test_580a_m01_rechaza_approve_si_declara_changes(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m01")
    output = tmp_path / "m01.txt"
    output.write_text(_matrix_output(nonce, "VEREDICTO: CHANGES"), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")

    assert result.returncode == 1
    assert _scorecard_bytes(tmp_path) == before
    assert "veredicto declarado: CHANGES; veredicto pedido: APPROVE;" in result.stderr
    assert "veredicto declarado" in result.stderr
    assert "VEREDICTO: <APPROVE|CHANGES|BLOQUEA>" in result.stderr


def test_580a_m01_control_accepts_matching_changes(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m01-control")
    output = tmp_path / "m01-control.txt"
    output.write_text(_matrix_output(nonce, "VEREDICTO: CHANGES"), encoding="utf-8")

    assert _run(tmp_path, output, nonce=nonce, veredicto="CHANGES").returncode == 0


@pytest.mark.parametrize(
    "declaration",
    [
        None,
        "VEREDICTO: desconocido",
        "VEREDICTO: APPROVE\nVEREDICTO: BLOQUEA",
        "VEREDICTO: APPROVE CHANGES BLOQUEA",
        "DECISION: CHANGES",
        "VEREDICTO: APPROVE\nVeredicto: favorable",
    ],
    ids=[
        "sin-linea",
        "valor-desconocido",
        "dos-lineas",
        "plantilla",
        "decision",
        "otro",
    ],
)
def test_580a_m02_approve_exige_declaracion_exacta(tmp_path, declaration):
    nonce = _emit(tmp_path, nonce=f"nonce-580a-m02-{declaration is None}")
    output = tmp_path / "m02.txt"
    output.write_text(_matrix_output(nonce, declaration), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")

    assert result.returncode == 1
    assert _scorecard_bytes(tmp_path) == before
    assert "veredicto declarado" in result.stderr


def test_580a_m02_control_accepts_only_approve(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m02-control")
    output = tmp_path / "m02-control.txt"
    output.write_text(_matrix_output(nonce, "VEREDICTO: APPROVE"), encoding="utf-8")

    assert _run(tmp_path, output, nonce=nonce, veredicto="APPROVE").returncode == 0


def test_580a_m02_non_initial_changes_also_declares_otro(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m02-otro-changes")
    output = tmp_path / "m02-otro-changes.txt"
    output.write_text(
        _matrix_output(nonce, "VEREDICTO: no hay CHANGES"), encoding="utf-8"
    )
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")

    assert result.returncode == 1
    assert _scorecard_bytes(tmp_path) == before
    assert (
        "veredicto declarado: CHANGES, OTRO; veredicto pedido: APPROVE;"
        in result.stderr
    )


@pytest.mark.parametrize("line, first_line_bare", _M03_FORMS, ids=_M03_FORM_IDS)
def test_580a_m03_lee_todas_las_formas_declaradas(tmp_path, line, first_line_bare):
    nonce = _emit(tmp_path, nonce=f"nonce-580a-m03-{len(line)}")
    output = tmp_path / "m03.txt"
    output.write_text(_m03_content(nonce, line, first_line_bare), encoding="utf-8")

    assert _run(tmp_path, output, nonce=nonce, veredicto="APPROVE").returncode == 0


@pytest.mark.parametrize("line, first_line_bare", _M03_FORMS, ids=_M03_FORM_IDS)
def test_580a_m03_control_rechaza_forms_que_no_son_approve(
    tmp_path, line, first_line_bare
):
    nonce = _emit(tmp_path, nonce=f"nonce-580a-m03-control-{len(line)}")
    output = tmp_path / "m03-control.txt"
    changes_line = line.replace("APPROVE", "CHANGES").replace("approve", "changes")
    output.write_text(
        _m03_content(nonce, changes_line, first_line_bare), encoding="utf-8"
    )
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")

    assert result.returncode == 1
    assert _scorecard_bytes(tmp_path) == before
    assert "veredicto declarado" in result.stderr


@pytest.mark.parametrize(
    ("label", "declaration", "expected_success"),
    [
        (
            "propio",
            "VEREDICTO: APPROVE\nla ronda anterior dio VEREDICTO: CHANGES",
            True,
        ),
        (
            "mitad",
            "la salida menciona VEREDICTO: APPROVE en mitad de linea",
            False,
        ),
        (
            "separador-no-linea",
            "la salida menciona\x0bVEREDICTO: APPROVE en mitad de linea",
            False,
        ),
        ("desnudo-posterior", "APPROVE", False),
    ],
    ids=["propio", "mitad", "separador-no-linea", "desnudo-posterior"],
)
def test_580a_m04_ignora_mencion_a_mitad_y_desnudo_posterior(
    tmp_path, label, declaration, expected_success
):
    nonce = f"nonce-580a-m04-{label}"
    _emit(tmp_path, nonce=nonce)
    output = tmp_path / f"m04-{label}.txt"
    output.write_text(_matrix_output(nonce, declaration), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)
    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")
    assert (result.returncode == 0) is expected_success
    if expected_success:
        assert _scorecard_bytes(tmp_path) != before
    else:
        assert _scorecard_bytes(tmp_path) == before
        assert "veredicto declarado" in result.stderr


def test_580a_m04_control_accepts_bare_only_on_first_nonempty_line(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m04-control")
    output = tmp_path / "m04-control.txt"
    output.write_text(
        _matrix_output(nonce, "APPROVE", first_line_bare=True), encoding="utf-8"
    )

    assert _run(tmp_path, output, nonce=nonce, veredicto="APPROVE").returncode == 0


@pytest.mark.parametrize(
    "declaration, requested, expected_success",
    [
        (None, "CHANGES", True),
        ("Veredicto: favorable", "BLOQUEA", True),
        ("VEREDICTO: APPROVE", "CHANGES", False),
        ("VEREDICTO: CHANGES", "BLOQUEA", False),
    ],
    ids=["sin-linea", "otro", "approve-vs-changes", "changes-vs-bloquea"],
)
def test_580a_m05_changes_y_bloquea_respetan_la_matriz(
    tmp_path, declaration, requested, expected_success
):
    nonce = _emit(tmp_path, nonce=f"nonce-580a-m05-{requested}")
    output = tmp_path / "m05.txt"
    output.write_text(_matrix_output(nonce, declaration), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto=requested)

    assert (result.returncode == 0) is expected_success
    if expected_success:
        assert _scorecard_bytes(tmp_path) != before
    else:
        assert _scorecard_bytes(tmp_path) == before
        assert "veredicto declarado" in result.stderr


def test_580a_m05_control_accepts_matching_changes_and_bloquea(tmp_path):
    for requested in ("CHANGES", "BLOQUEA"):
        nonce = _emit(tmp_path, nonce=f"nonce-580a-m05-control-{requested}")
        output = tmp_path / f"m05-control-{requested}.txt"
        output.write_text(
            _matrix_output(nonce, f"VEREDICTO: {requested}"), encoding="utf-8"
        )

        assert _run(tmp_path, output, nonce=nonce, veredicto=requested).returncode == 0


def test_580a_m06_level_rejection_keeps_its_original_cause(
    tmp_path, monkeypatch, capsys
):
    config = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    ba268 = next(
        item
        for item in config["asignaciones"]["lentes_p34"]["candidatos"]
        if item.get("backend_key") == "BA268"
    )
    ba268.pop("orden")
    monkeypatch.setattr(rtl, "_load_config", lambda: config)
    nonce = _emit(tmp_path, nonce="nonce-580a-m06")
    output = tmp_path / "m06.txt"
    output.write_text(_matrix_output(nonce), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    assert rtl.record(_record_args(tmp_path, output, nonce, "BA268")) == 1
    assert "nivel" in capsys.readouterr().err
    assert _scorecard_bytes(tmp_path) == before


def test_580a_m06_control_reaches_verdict_after_authorized_level(tmp_path, capsys):
    nonce = _emit(tmp_path, nonce="nonce-580a-m06-control")
    output = tmp_path / "m06-control.txt"
    output.write_text(_matrix_output(nonce), encoding="utf-8")

    assert rtl.record(_record_args(tmp_path, output, nonce, "BA273")) == 1
    assert "veredicto declarado" in capsys.readouterr().err


@pytest.mark.parametrize(
    "declaration",
    [
        "DECISION: cannot APPROVE",
        "VEREDICTO: NO APPROVE",
        "VEREDICTO: APPROVED",
        "VEREDICTO: DISAPPROVE",
        "VEREDICTO: APPROVED, no APPROVE",
        "VEREDICTO: APPROVE2",
        "VEREDICTO APPROVE",
        "VEREDICTO-: APPROVE",
        "VEREDICTO: - APPROVE",
    ],
    ids=[
        "negado",
        "no-approve",
        "approved",
        "disapprove",
        "approved-no-approve",
        "cifra-pegada",
        "sin-dos-puntos",
        "guion-entre",
        "guion-valor",
    ],
)
def test_580a_m09_no_acepta_approve_negado_o_embebido(tmp_path, declaration):
    nonce = _emit(tmp_path, nonce=f"nonce-580a-m09-{len(declaration)}")
    output = tmp_path / "m09.txt"
    output.write_text(_matrix_output(nonce, declaration), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce, veredicto="APPROVE")

    assert result.returncode == 1
    assert _scorecard_bytes(tmp_path) == before
    assert "veredicto declarado" in result.stderr


def test_580a_m09_control_accepts_plain_approve(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-580a-m09-control")
    output = tmp_path / "m09-control.txt"
    output.write_text(_matrix_output(nonce, "VEREDICTO: APPROVE"), encoding="utf-8")

    assert _run(tmp_path, output, nonce=nonce, veredicto="APPROVE").returncode == 0


def _read_rows(project_root: Path) -> list[dict]:
    """Before: scorecard contiene JSONL válido.
    During: decodifica todas sus filas.
    After: devuelve las filas persistidas en orden.
    """
    path = project_root / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _git_destination(root: Path, subject: str) -> str:
    """Before: `root` es una carpeta temporal vacia y `subject` el asunto deseado.
    During: crea un repositorio y un commit con identidad local por comando.
    After: devuelve el SHA40 del commit sin tocar la configuracion global de Git.
    """
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "payload.txt").write_text("contenido\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "payload.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=580c",
            "-c",
            "user.email=580c@example.invalid",
            "commit",
            "-qm",
            subject,
        ],
        check=True,
    )
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _audit_record(project_root: Path, commit_sha: str) -> dict:
    """Before: el destino contiene rondas y nonces persistidos para `commit_sha`.
    During: ejecuta la auditoria canonica con fase y autoridad del registrador.
    After: devuelve el veredicto de ese commit.
    """
    return cle.audit(
        project_root,
        commit_shas=[commit_sha],
        phase="MANAGER_REVIEW",
        delivery_authority="repo_motor",
        git_root=project_root,
    )[0]


def _record_round(
    project_root: Path,
    commit_sha: str,
    ticket: str,
    candidatos: tuple[str, ...],
    nonce: str,
) -> list[subprocess.CompletedProcess[str]]:
    """Before: el destino tiene un commit y candidatos del panel.
    During: emite un nonce y registra con el mismo nonce todas las lentes de la ronda.
    After: devuelve los resultados observables de cada registro APPROVE.
    """
    _emit(project_root, commit=commit_sha, nonce=nonce)
    results = []
    for index, candidato in enumerate(candidatos, start=1):
        output = project_root / f"{nonce}-{index}.txt"
        output.write_text(_substantive_output(nonce), encoding="utf-8")
        results.append(
            _run(
                project_root,
                output,
                commit=commit_sha,
                ticket=ticket,
                nonce=nonce,
                candidato=candidato,
            )
        )
    return results


def test_580c_c01_ficha_ajena_no_acredita(tmp_path: Path) -> None:
    """Before: el asunto del commit pertenece a una ficha distinta.
    During: registra dos lentes APPROVE con el ticket ajeno y observa sus avisos.
    After: las filas son de ficha y la auditoria no acredita ninguna lente.
    """
    destination = tmp_path / "destination"
    subject = "WOT-2026-701a: codigo"
    commit_sha = _git_destination(destination, subject)
    second_key = _distinct_registered_lens_key(rtl._load_config())
    results = _record_round(
        destination,
        commit_sha,
        "WOT-2026-702a",
        ("BA273", second_key),
        "nonce-580c-c01",
    )

    expected = (
        f"AVISO: ronda de FICHA: WOT-2026-702a no esta en el asunto de "
        f"{commit_sha[:12]} ({subject}); no acredita el codigo de ese commit"
    )
    for result in results:
        assert result.returncode == 0
        assert expected in result.stdout
        assert result.stdout.index(expected) < result.stdout.index("ronda registrada")
    rows = _read_rows(destination)
    assert [row["objeto"] for row in rows] == ["ficha", "ficha"]
    assert [row["task_type"] for row in rows] == ["contract-audit", "contract-audit"]
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is False
    assert verdict["distinct_backends"] == []
    assert verdict["orphan_nonces"] == []


@pytest.mark.parametrize(
    "subject,ticket,is_ficha",
    [
        ("WOT-2026-703a: codigo", "WOT-2026-703a", False),
        ("WOT-2026-704a: codigo", "WOT-2026-704aR1", False),
        ("WOT-2026-712: codigo", "WOT-2026-712R1", False),
        ("WOT-2026-705a: codigo", "WOT-2026-705aa", True),
        ("cambio sin identificador", "WOT-2026-706a", True),
    ],
)
def test_580c_c02_clasifica_por_ticket_y_asunto(
    tmp_path: Path, subject: str, ticket: str, is_ficha: bool
) -> None:
    """Before: el caso parametrizado combina asunto y forma del ticket.
    During: registra dos lentes y comprueba la clasificacion persistida y visible.
    After: los tickets de codigo acreditan dos lentes; los ajenos quedan como ficha.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, subject)
    second_key = _distinct_registered_lens_key(rtl._load_config())
    results = _record_round(
        destination,
        commit_sha,
        ticket,
        ("BA273", second_key),
        "nonce-580c-c02",
    )
    rows = _read_rows(destination)
    assert len(rows) == 2
    if is_ficha:
        assert all(row["objeto"] == "ficha" for row in rows)
        assert all(row["task_type"] == "contract-audit" for row in rows)
        assert all("AVISO: ronda de FICHA:" in result.stdout for result in results)
        verdict = _audit_record(destination, commit_sha)
        assert verdict["ok"] is False
        assert verdict["distinct_backends"] == []
    else:
        assert all(row["objeto"] is None for row in rows)
        assert all(row["task_type"] == "code-review" for row in rows)
        assert all("AVISO:" not in result.stdout for result in results)
        verdict = _audit_record(destination, commit_sha)
        assert verdict["ok"] is True
        assert len(verdict["distinct_backends"]) == 2


def test_580c_c03_no_clasificable_queda_como_hoy(tmp_path: Path) -> None:
    """Before: hay una retro real y otro commit que no se puede resolver.
    During: registra ambas rondas con dos lentes y observa sus clasificaciones.
    After: WOT-2026-580e marca ambas como no acreditables.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-707a: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    real_results = _record_round(
        destination,
        commit_sha,
        "RETRO-P13-CO-303",
        ("BA273", second_key),
        "nonce-580c-c03-real",
    )
    assert all(result.returncode == 0 for result in real_results)
    assert all(
        "AVISO: ronda de RETRO: RETRO-P13-CO-303 solo cuenta para la fase K; "
        f"no acredita el codigo de {commit_sha[:12]}" in result.stdout
        for result in real_results
    )
    real_rows = _read_rows(destination)
    assert all(row["objeto"] == "retro" for row in real_rows)
    assert all(row["task_type"] == "code-review" for row in real_rows)
    assert _audit_record(destination, commit_sha)["ok"] is False

    missing_sha = "a" * 40
    missing_results = _record_round(
        destination,
        missing_sha,
        "WOT-2026-707a",
        ("BA273", second_key),
        "nonce-580c-c03-missing",
    )
    assert all(result.returncode == 0 for result in missing_results)
    assert all(
        f"AVISO: ronda SIN COMMIT: {missing_sha[:12]} no se encuentra en el motor ni "
        "en el destino; no acredita. Registrala otra vez, con el mismo nonce, desde "
        "un arbol que tenga el commit" in result.stdout
        for result in missing_results
    )
    assert _read_rows(destination)[-1]["objeto"] == "sin_commit"
    assert _read_rows(destination)[-1]["task_type"] == "code-review"
    assert _audit_record(destination, missing_sha)["ok"] is False


def test_580e_c01_sin_ticket_no_acredita(tmp_path: Path) -> None:
    """Before: el commit real tiene un ticket no canonico.
    During: registra dos lentes con TR-875-1 mediante la CLI real.
    After: las filas son sin_ticket y la auditoria no acredita.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    results = _record_round(
        destination, commit_sha, "TR-875-1", ("BA273", second_key), "nonce-580e-c01"
    )
    aviso = (
        f"AVISO: ronda SIN TICKET: TR-875-1 no es un id de ticket; no acredita "
        f"el codigo de {commit_sha[:12]}. Registrala otra vez con el id del ticket "
        "del commit y el mismo nonce"
    )
    assert all(result.returncode == 0 for result in results)
    assert all(aviso in result.stdout for result in results)
    assert all(
        result.stdout.index(aviso) < result.stdout.index("ronda registrada")
        for result in results
    )
    rows = _read_rows(destination)
    assert [row["objeto"] for row in rows] == ["sin_ticket", "sin_ticket"]
    assert [row["task_type"] for row in rows] == ["code-review", "code-review"]
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is False
    assert verdict["distinct_backends"] == []
    assert verdict["orphan_nonces"] == []


def test_580e_c02_sin_commit_no_acredita(tmp_path: Path) -> None:
    """Before: el ticket es canonico pero el commit no existe.
    During: registra dos lentes sobre el SHA inexistente.
    After: las filas son sin_commit y la auditoria no acredita.
    """
    destination = tmp_path / "destination"
    _git_destination(destination, "WOT-2026-580e: codigo")
    missing_sha = "a" * 40
    second_key = _distinct_registered_lens_key(rtl._load_config())
    results = _record_round(
        destination,
        missing_sha,
        "WOT-2026-580e",
        ("BA273", second_key),
        "nonce-580e-c02",
    )
    aviso = (
        f"AVISO: ronda SIN COMMIT: {missing_sha[:12]} no se encuentra en el motor ni "
        "en el destino; no acredita. Registrala otra vez, con el mismo nonce, desde "
        "un arbol que tenga el commit"
    )
    assert all(result.returncode == 0 for result in results)
    assert all(aviso in result.stdout for result in results)
    assert all(
        result.stdout.index(aviso) < result.stdout.index("ronda registrada")
        for result in results
    )
    rows = _read_rows(destination)
    assert [row["objeto"] for row in rows] == ["sin_commit", "sin_commit"]
    assert [row["task_type"] for row in rows] == ["code-review", "code-review"]
    verdict = _audit_record(destination, missing_sha)
    assert verdict["ok"] is False
    assert verdict["distinct_backends"] == []
    assert verdict["orphan_nonces"] == []


def test_580e_c03_retro_no_acredita_codigo(tmp_path: Path) -> None:
    """Before: el commit real tiene una ronda de retro.
    During: registra dos lentes con el ticket RETRO-P13.
    After: las filas son retro y no acreditan el codigo.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    results = _record_round(
        destination,
        commit_sha,
        "RETRO-P13-x",
        ("BA273", second_key),
        "nonce-580e-c03",
    )
    aviso = (
        f"AVISO: ronda de RETRO: RETRO-P13-x solo cuenta para la fase K; no acredita "
        f"el codigo de {commit_sha[:12]}"
    )
    assert all(result.returncode == 0 for result in results)
    assert all(aviso in result.stdout for result in results)
    assert all(
        result.stdout.index(aviso) < result.stdout.index("ronda registrada")
        for result in results
    )
    rows = _read_rows(destination)
    assert [row["objeto"] for row in rows] == ["retro", "retro"]
    assert [row["task_type"] for row in rows] == ["code-review", "code-review"]
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is False
    assert verdict["distinct_backends"] == []
    assert verdict["orphan_nonces"] == []


@pytest.mark.parametrize(
    "ticket,expected",
    [("TR-875-1", "sin_ticket"), ("RETRO-P13-x", "retro")],
    ids=["no_canonico_sin_commit", "retro_sin_commit"],
)
def test_580e_c04_orden_sin_leer_git(
    tmp_path: Path, monkeypatch, ticket: str, expected: str
) -> None:
    """Before: ticket y commit no permiten resolver la ronda.
    During: espia las lecturas de Git y llama a la funcion de clasificacion.
    After: el orden devuelve el objeto esperado sin ninguna lectura.
    """
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return {}

    monkeypatch.setattr(rtl, "_read_commits", spy)
    sha = "b" * 40
    aviso = (
        f"AVISO: ronda SIN TICKET: {ticket} no es un id de ticket; no acredita el "
        f"codigo de {sha[:12]}. Registrala otra vez con el id del ticket del commit "
        "y el mismo nonce"
        if expected == "sin_ticket"
        else f"AVISO: ronda de RETRO: {ticket} solo cuenta para la fase K; no acredita "
        f"el codigo de {sha[:12]}"
    )
    assert rtl._objeto_ronda(tmp_path, ticket, sha) == (expected, aviso)
    assert calls == []


def test_580e_c07_counted_lenses_no_cuenta_excluidas(tmp_path: Path) -> None:
    """Before: un destino contiene rondas sin ticket, sin commit y de retro.
    During: registra las tres por la CLI y consulta el camino de integrar.
    After: ninguna acredita, pero el ticket propio conserva sus dos lentes.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    cases = (
        ("TR-875-1", commit_sha, "nonce-580e-c07-ticket"),
        ("WOT-2026-580e", "c" * 40, "nonce-580e-c07-commit"),
        ("RETRO-P13-x", commit_sha, "nonce-580e-c07-retro"),
    )
    for ticket, sha, nonce in cases:
        results = _record_round(destination, sha, ticket, ("BA273", second_key), nonce)
        assert all(result.returncode == 0 for result in results)
    rows = _read_rows(destination)
    assert len(rows) == 6
    assert [row["objeto"] for row in rows] == [
        "sin_ticket",
        "sin_ticket",
        "sin_commit",
        "sin_commit",
        "retro",
        "retro",
    ]
    assert (
        cle.counted_lenses_for_commit(
            destination, commit_sha, LOOP_ID, git_root=destination
        )
        == []
    )
    assert (
        cle.counted_lenses_for_commit(
            destination, "c" * 40, LOOP_ID, git_root=destination
        )
        == []
    )
    _record_round(
        destination,
        commit_sha,
        "WOT-2026-580e",
        ("BA273", second_key),
        "nonce-580e-c07-own",
    )
    counted = cle.counted_lenses_for_commit(
        destination, commit_sha, LOOP_ID, git_root=destination
    )
    assert sorted(row["backend_key"] for row in counted) == sorted(
        ["BA273", second_key]
    )


def test_580c_c04_ficha_y_codigo_conviven(tmp_path: Path) -> None:
    """Before: dos lentes responden al mismo commit, una ajena y otra propia.
    During: persiste primero la ronda de ficha y despues la ronda de codigo.
    After: solo las dos lentes de codigo acreditan y ningun nonce queda huerfano.
    """
    destination = tmp_path / "destination"
    subject = "WOT-2026-708a: codigo"
    commit_sha = _git_destination(destination, subject)
    second_key = _distinct_registered_lens_key(rtl._load_config())
    ficha = _record_round(
        destination,
        commit_sha,
        "WOT-2026-709a",
        ("BA273", second_key),
        "nonce-580c-c04-ficha",
    )
    codigo = _record_round(
        destination,
        commit_sha,
        "WOT-2026-708a",
        ("BA273", second_key),
        "nonce-580c-c04-codigo",
    )
    assert all(result.returncode == 0 for result in ficha)
    assert all(result.returncode == 0 for result in codigo)
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is True
    assert len(verdict["distinct_backends"]) == 2
    assert verdict["orphan_nonces"] == []


def test_580c_c02_motor_root_y_ids_raros(tmp_path: Path, monkeypatch) -> None:
    """Before: el commit puede vivir en el motor o solo en el destino.
    During: cambia el MOTOR_ROOT y prueba ambos lugares junto al ID corto raro.
    After: resuelve cada commit sin reventar y clasifica el ID segun su asunto.
    """
    motor = tmp_path / "motor"
    motor_sha = _git_destination(motor, "WOT-2026-710a: motor")
    destination = tmp_path / "destination"
    destination_sha = _git_destination(destination, "WOT-2026-711a: destino")
    non_repo = tmp_path / "non-repo"
    non_repo.mkdir()
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)

    assert rtl._objeto_ronda(non_repo, "WOT-2026-710a", motor_sha) == (None, "")
    assert rtl._objeto_ronda(destination, "WOT-2026-711a", destination_sha) == (
        None,
        "",
    )
    ficha, aviso = rtl._objeto_ronda(destination, "WOT-2026-a123", destination_sha)
    assert ficha == "ficha"
    assert "AVISO: ronda de FICHA: WOT-2026-a123" in aviso
    rare_root = tmp_path / "rare"
    rare_sha = _git_destination(rare_root, "WOT-2026-a123: raro")
    assert rtl._objeto_ronda(rare_root, "WOT-2026-a123", rare_sha) == (
        None,
        "",
    )


def _record_args(project_root: Path, output: Path, nonce: str, candidato: str):
    """Before: el destino temporal tiene nonce y salida preparados.
    During: construye el Namespace con el parser productivo.
    After: devuelve argumentos idénticos a los del CLI real.
    """
    return rtl._parser().parse_args(
        [
            "record",
            "--project-root",
            str(project_root),
            "--ticket",
            "WOT-2026-143e",
            "--commit-sha",
            COMMIT,
            "--loop-id",
            LOOP_ID,
            "--nonce",
            nonce,
            "--candidato",
            candidato,
            "--veredicto",
            "APPROVE",
            "--salida",
            str(output),
            "--thread-id",
            "mcp:launch:test-143e",
        ]
    )


def _git(repo: Path, *args: str) -> str:
    """Before: repo es un git temporal.
    During: ejecuta una operación Git sin shell.
    After: devuelve stdout limpio y falla el test si Git no coopera.
    """
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _family_world(tmp_path: Path) -> tuple[Path, Path, str]:
    """Before: se necesita un motor y un destino efímeros.
    During: crea un repo motor limpio con P33 y una ficha de familia.
    After: devuelve motor, destino y SHA candidato para el wrapper.
    """
    motor = tmp_path / "motor"
    motor.mkdir()
    _git(motor, "init", "-q")
    _git(motor, "config", "user.email", "t3@example.invalid")
    _git(motor, "config", "user.name", "T3 test")
    canon = motor / ".agent" / "rules" / "common" / "vuelo_pilares.md"
    canon.parent.mkdir(parents=True)
    canon.write_text(
        "| Pilar | Frase | Estado | messageId |\n"
        "|---|---|---|---|\n"
        "| P33 | familias | RATIFICADA | c38d20f3-796a-4f56-ae3d-50c09952ce25 |\n",
        encoding="utf-8",
    )
    (motor / "README.md").write_text("# motor temporal\n", encoding="utf-8")
    _git(motor, "add", "-A")
    _git(motor, "commit", "-q", "-m", "WOT-2026-143e: fixture")
    tip = _git(motor, "rev-parse", "HEAD")

    destination = tmp_path / "destino"
    ficha = destination / ".agent" / "collaboration" / "FICHA_WOT-2026-143e.md"
    ficha.parent.mkdir(parents=True)
    (destination / ".agent" / "collaboration" / "work_plan.md").write_text(
        "# Work Plan\n\n"
        "- **ID:** WOT-2026-143e\n"
        "- **delivery_authority:** repo_motor\n",
        encoding="utf-8",
    )
    (destination / ".agent" / "collaboration" / "backlog.md").write_text(
        "| WOT-2026-143e | deliverable_type: research |\n",
        encoding="utf-8",
    )
    ficha.write_text(
        "autor_modelo: codex|gpt-5.6-luna\nrevisor_modelo: claude|claude-sonnet-5\n",
        encoding="utf-8",
    )
    return motor, destination, tip


def _check_family(motor: Path, destination: Path, tip: str):
    """Before: el fixture tiene candidato y ficha.
    During: ejecuta integrate_ticket.py en subprocess real.
    After: devuelve el CompletedProcess para inspeccionar rc y contrato.
    """
    return subprocess.run(
        [
            sys.executable,
            str(INTEGRATE),
            "--ticket",
            "WOT-2026-143e",
            "--candidate",
            tip,
            "--project-root",
            str(destination),
            "--motor-root",
            str(motor),
            "--check-family",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_record_registers_panel_identity_and_level_receipt(tmp_path):
    """m-01/m-13: una ronda conforme deja una fila auditable y autorizada."""
    nonce = _emit(tmp_path)
    output = tmp_path / "lente.txt"
    content = (
        f"Incorrecto: la salida aporta una objecion sustantiva para {nonce}.\n\n"
        "VEREDICTO: APPROVE\n\n"
        "```cite\npath: scripts/real_module.py\nline: 1\nquote: import os\n```"
    )
    output.write_text(content, encoding="utf-8")

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 0, result.stderr
    rows = _read_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "ronda"
    assert row["phase"] == "MANAGER_REVIEW"
    assert row["task_type"] == "code-review"
    assert row["rol"] == "challenger"
    assert row["backend_key"] == "BA273"
    assert row["backend"] == "opencode"
    assert row["model"] == "nan/qwen4-35b-a3b"
    assert row["commit_sha"] == COMMIT
    assert row["challenge_nonce"] == nonce
    assert row["output_chars"] == len(content)
    assert (
        row["evidencia"]["sha256"]
        == hashlib.sha256(content.encode("utf-8")).hexdigest()
    )
    assert row["evidencia"]["salida"] == str(output)
    assert row["evidencia"]["thread_id"] == "mcp:launch:test-143e"
    assert cle.validate_level_receipt(row) == {"ok": True, "reason": "nivel-gate"}


def test_record_rejects_non_backend_key_with_explicit_message(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-invalid-backend-key")
    output = tmp_path / "lente.txt"
    output.write_text(f"Incorrecto: hallazgo para {nonce}.", encoding="utf-8")

    result = _run(tmp_path, output, nonce=nonce, candidato="nan/qwen4-35b-a3b")

    assert result.returncode == 1
    assert "backend_key" in result.stderr
    assert "lentes_p34" in result.stderr


def test_record_rejects_mojibake_before_scorecard_append(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-mojibake")
    output = tmp_path / "lente.txt"
    output.write_text(
        f"Incorrecto: texto corrupto {chr(0x00C3)}{chr(0x00A9)} para {nonce}.",
        encoding="utf-8",
    )
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 1
    assert "mojibake" in result.stderr
    assert _scorecard_bytes(tmp_path) == before


def test_record_rejects_nonce_and_cite_without_substantive_prose(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-neutral")
    output = tmp_path / "lente.txt"
    output.write_text(
        f"{nonce}\n\n```cite\npath: scripts/real_module.py\nline: 1\nquote: import os\n```",
        encoding="utf-8",
    )

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 1
    assert "no_contribution" in result.stderr


def test_record_accepts_approve_with_real_reasoning_and_no_objection_marker(tmp_path):
    """WOT-2026-372a ronda 3: un APPROVE real (caso de produccion) no debe
    clasificarse como no_contribution solo porque su prosa no dispara ningun
    marcador de objecion en castellano (`pero`, `bug`, `riesgo`, ...) ni abre
    con una confirmacion reconocida (`confirmado`, `de acuerdo`, ...). El
    vocabulario de veredicto (APPROVE/CHANGES/BLOQUEA) es el que este propio
    CLI exige via --veredicto; `classify_verdict` solo lo clasificaria como
    'neutral' sin el fix de `has_substantive_remainder`."""
    nonce = _emit(tmp_path, nonce="nonce-approve-sin-gatillo")
    output = tmp_path / "lente.txt"
    output.write_text(
        "APPROVE\n\n"
        f"git show confirma un unico cambio de 1 linea en el docstring de "
        f"_find_candidate; el mutante revertido pone la suite en rojo y "
        f"restaurado vuelve a verde. Nonce: {nonce}.",
        encoding="utf-8",
    )

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 0
    assert "ronda registrada" in result.stdout


def test_record_still_rejects_bare_approve_with_only_nonce_and_cite(tmp_path):
    """El invariante que la ronda 3 NO relaja: un veredicto desnudo
    (APPROVE/CHANGES/BLOQUEA) seguido solo de nonce y bloque cite -- sin
    ninguna frase de razonamiento -- sigue siendo no_contribution. Si el fix
    de la ronda 3 se relajara a "basta con que la lente diga APPROVE", este
    caso base pasaria indebidamente (floor assertion)."""
    nonce = _emit(tmp_path, nonce="nonce-approve-desnudo")
    output = tmp_path / "lente.txt"
    output.write_text(
        f"APPROVE\n\n{nonce}\n\n"
        "```cite\npath: scripts/real_module.py\nline: 1\nquote: import os\n```",
        encoding="utf-8",
    )

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 1
    assert "no_contribution" in result.stderr


@pytest.mark.parametrize(
    ("padding_len", "expected"),
    [(19, False), (21, True)],
)
def test_has_substantive_remainder_threshold_boundary(padding_len, expected):
    """WOT-2026-372a ronda 3: test de LIMITE del umbral `_MIN_SUBSTANTIVE_CHARS`
    (20). Un remanente de 19 caracteres tras quitar veredicto desnudo, nonce
    y cite NO debe aportar; uno de 21 SI. Si el umbral estuviera mal puesto
    (p.ej. en 0, o en un valor que el caso base ya satisface), este test lo
    delata en cualquiera de las dos direcciones."""
    nonce = "nonce-threshold-boundary"
    padding = "x" * padding_len
    content = f"APPROVE\n\n{nonce}\n\n{padding}"

    assert has_substantive_remainder(content, nonce) is expected


def test_record_warns_on_self_declared_utc_but_registers(tmp_path):
    nonce = _emit(tmp_path, nonce="nonce-utc-warning")
    output = tmp_path / "lente.txt"
    output.write_text(
        f"Inicio UTC: 2026-12-09T10:00Z\nIncorrecto: hallazgo sustantivo para {nonce}.\n\n"
        "VEREDICTO: APPROVE\n\n"
        "```cite\npath: scripts/real_module.py\nline: 1\nquote: import os\n```",
        encoding="utf-8",
    )

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 0, result.stderr
    assert "UTC autodeclarado" in result.stdout


def test_ba268_orden_explicita_registra_premium_con_peticion(tmp_path):
    """Before: BA268 es premium y supera el techo medio del MANAGER_REVIEW.
    During: registra el candidato explícito cuya orden aporta autoridad UUID.
    After: la fila conserva premium y pasa el validador de recibos.
    """
    nonce = _emit(tmp_path, nonce="nonce-ba268")
    output = tmp_path / "ba268.txt"
    output.write_text(_substantive_output(nonce), encoding="utf-8")
    result = rtl.record(_record_args(tmp_path, output, nonce, "BA268"))

    assert result == 0
    row = _read_rows(tmp_path)[0]
    assert row["nivel_clave"] == "premium"
    assert row["peticion"] == "dfb52e0e-a467-438e-a5ce-800a07e358ed"
    assert cle.validate_level_receipt(row) == {"ok": True, "reason": "nivel-gate"}


def test_ba268_sin_orden_rechaza_sin_escribir(tmp_path, monkeypatch):
    """Before: BA268 no tiene orden efectiva en una configuración alterada.
    During: ejecuta el registro contra esa configuración en memoria.
    After: rechaza el premium fuera de techo y deja intacto el scorecard.
    """
    config = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    ba268 = next(
        item
        for item in config["asignaciones"]["lentes_p34"]["candidatos"]
        if item.get("backend_key") == "BA268"
    )
    ba268.pop("orden")
    monkeypatch.setattr(rtl, "_load_config", lambda: config)
    nonce = _emit(tmp_path, nonce="nonce-ba268-sin-orden")
    output = tmp_path / "ba268-sin-orden.txt"
    output.write_text(nonce, encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    assert rtl.record(_record_args(tmp_path, output, nonce, "BA268")) == 1
    assert _scorecard_bytes(tmp_path) == before


def test_candidato_alto_sin_orden_rechaza_sin_escribir(tmp_path, monkeypatch):
    """Before: un candidato alto del panel carece de orden explícita.
    During: lo añade solo a la configuración en memoria y usa la ruta productiva.
    After: rechaza el nivel fuera de techo y no añade fila.
    """
    config = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    config["asignaciones"]["lentes_p34"]["candidatos"].append({"backend_key": "BA267"})
    monkeypatch.setattr(rtl, "_load_config", lambda: config)
    nonce = _emit(tmp_path, nonce="nonce-ba150-sin-orden")
    output = tmp_path / "ba150-sin-orden.txt"
    output.write_text(nonce, encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    assert rtl.record(_record_args(tmp_path, output, nonce, "BA267")) == 1
    assert _scorecard_bytes(tmp_path) == before


def test_cli_bootstraps_from_cold_start_outside_repo(tmp_path):
    """m-14: el CLI funciona sin PYTHONPATH y con cwd fuera del motor."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONSAFEPATH", None)

    help_result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_result.returncode == 0, help_result.stderr

    nonce = _emit(tmp_path, nonce="nonce-cold-start")
    output = tmp_path / "cold-start.txt"
    output.write_text(_substantive_output(nonce), encoding="utf-8")
    record_result = _run(
        tmp_path,
        output,
        nonce=nonce,
        cwd=tmp_path,
        env=env,
    )

    assert record_result.returncode == 0, record_result.stderr
    assert len(_read_rows(tmp_path)) == 1


@pytest.mark.parametrize(
    ("case", "kwargs"),
    [
        ("nonce no emitido", {"nonce": "never-emitted"}),
        ("nonce de otro commit", {"commit": "b" * 40}),
        ("salida sin nonce", {"content": "texto sin challenge"}),
        ("salida vacía", {"content": ""}),
        ("candidato fuera del panel", {"candidato": "BA05"}),
        ("veredicto fuera del conjunto", {"veredicto": "MAYBE"}),
    ],
)
def test_rejections_leave_scorecard_unchanged(tmp_path, case, kwargs):
    """m-02: las seis causas de rechazo no escriben bytes del scorecard."""
    emitted_nonce = _emit(tmp_path)
    output = tmp_path / "lente.txt"
    output.write_text(kwargs.get("content", emitted_nonce), encoding="utf-8")
    before = _scorecard_bytes(tmp_path)
    result = _run(
        tmp_path,
        output,
        commit=kwargs.get("commit", COMMIT),
        nonce=kwargs.get("nonce", emitted_nonce),
        candidato=kwargs.get("candidato", "BA273"),
        veredicto=kwargs.get("veredicto", "APPROVE"),
    )
    after = _scorecard_bytes(tmp_path)

    assert result.returncode == 1, (case, result.stdout, result.stderr)
    assert after == before, case
    assert result.stderr or result.stdout


def test_unreadable_output_is_rc2_without_scorecard_write(tmp_path):
    """m-02: una salida ilegible es no medible y no deja fila."""
    nonce = _emit(tmp_path)
    output = tmp_path / "missing.txt"
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 2
    assert _scorecard_bytes(tmp_path) == before


@pytest.mark.parametrize("artifact", ["scorecard", "nonces"])
def test_unreadable_runtime_ledger_is_rc2_without_append(tmp_path, artifact):
    """m-02: scorecard y nonces ilegibles son no medibles y no se anexan."""
    nonce = _emit(tmp_path)
    output = tmp_path / "lente.txt"
    output.write_text(_substantive_output(nonce), encoding="utf-8")
    if artifact == "scorecard":
        ledger = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{no-json\n", encoding="utf-8")
    else:
        ledger = tmp_path / ".agent" / "runtime" / "ensemble" / "emitted_nonces.jsonl"
        ledger.write_bytes(b"\xff\n")
    before = _scorecard_bytes(tmp_path)

    result = _run(tmp_path, output, nonce=nonce)

    assert result.returncode == 2
    assert _scorecard_bytes(tmp_path) == before


def test_identity_flags_are_rejected_by_argparse_without_write(tmp_path):
    """m-03: backend/model/backend-key no son flags del registrador."""
    nonce = _emit(tmp_path)
    output = tmp_path / "lente.txt"
    output.write_text(nonce, encoding="utf-8")
    before = _scorecard_bytes(tmp_path)

    result = _run(
        tmp_path,
        output,
        nonce=nonce,
        extra=("--backend", "codex", "--model", "fake", "--backend-key", "BA05"),
    )

    assert result.returncode == 2
    assert _scorecard_bytes(tmp_path) == before


def test_m02_duplicate_backend_key_in_json_copy_is_detected():
    """m-02: el control positivo conserva una clave repetida antes del parseo."""
    source = (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    parsed = json.loads(source, object_pairs_hook=_reject_duplicate_json_keys)
    registry = parsed["ensemble_registry"]["backend_keys"]
    key = next(iter(registry))
    entry = json.dumps(registry[key], separators=(",", ":"))
    duplicate = (
        '{"ensemble_registry":{"backend_keys":{'
        f"{json.dumps(key)}:{entry},{json.dumps(key)}:{entry}"
        "}}}"
    )

    with pytest.raises(ValueError, match="clave JSON duplicada"):
        json.loads(duplicate, object_pairs_hook=_reject_duplicate_json_keys)


def test_backend_identity_comes_from_registry(tmp_path):
    """m-03: el candidato del panel usa identidad del registro v2."""
    config = ed.load_motor_config()
    key = _distinct_registered_lens_key(config)
    nonce = _emit(tmp_path, nonce="nonce-gemini")
    output = tmp_path / "gemini.txt"
    output.write_text(_substantive_output(nonce), encoding="utf-8")

    result = _run(tmp_path, output, nonce=nonce, candidato=key)

    assert result.returncode == 0, result.stderr
    row = _read_rows(tmp_path)[0]
    registry = config["ensemble_registry"]["backend_keys"][key]
    assert row["backend_key"] == key
    assert row["backend"] == registry["backend"]
    assert row["model"] == registry["model"]


def test_issuer_backend_key_is_not_counted_but_other_candidate_is(tmp_path):
    """m-06: el emisor no cuenta; la misma ronda con otra clave sí."""
    destination = tmp_path / "destination"
    commit = _git_destination(destination, "WOT-2026-143e: codigo")
    nonce, _path = ed.emit_nonce(
        destination,
        commit_sha=commit,
        loop_id=LOOP_ID,
        issuer_role="orchestrator",
        issuer_backend_key="BA273",
        nonce="nonce-issuer",
    )
    issuer_output = destination / "issuer.txt"
    issuer_output.write_text(_substantive_output(nonce), encoding="utf-8")
    assert (
        _run(
            destination, issuer_output, commit=commit, nonce=nonce, candidato="BA273"
        ).returncode
        == 0
    )

    gemini_key = _distinct_registered_lens_key(ed.load_motor_config())
    other_output = destination / "other.txt"
    other_output.write_text(_substantive_output(nonce), encoding="utf-8")
    assert (
        _run(
            destination,
            other_output,
            commit=commit,
            nonce=nonce,
            candidato=gemini_key,
        ).returncode
        == 0
    )

    counted = cle.counted_lenses_for_commit(destination, commit, LOOP_ID)
    assert [row["backend_key"] for row in counted] == [gemini_key]


def test_two_registered_lenses_pass_audit_commit_and_missing_receipt_fails(tmp_path):
    """m-13: dos filas válidas acreditan; quitar el recibo bloquea el audit."""
    destination = tmp_path / "destination"
    commit = _git_destination(destination, "WOT-2026-143e: codigo")
    nonce = _emit(destination, commit=commit, nonce="nonce-audit")
    gemini_key = _distinct_registered_lens_key(ed.load_motor_config())
    for name, key in (("qwen", "BA273"), ("gemini", gemini_key)):
        output = destination / f"{name}.txt"
        output.write_text(_substantive_output(nonce), encoding="utf-8")
        result = _run(destination, output, commit=commit, nonce=nonce, candidato=key)
        assert result.returncode == 0, result.stderr

    rows = _read_rows(destination)
    emitted = ed.read_emitted_nonces(destination)
    verdict = cle.audit_commit(
        rows, emitted, commit_sha=commit, min_distinct=2, loop_id=LOOP_ID
    )
    assert verdict["ok"] is True
    assert not verdict.get("level_failures")

    broken = dict(rows[0])
    for field in (
        "nivel_gate_version",
        "uso",
        "nivel_max_uso",
        "nivel_clave",
        "peticion",
        "techo",
    ):
        broken.pop(field, None)
    failed = cle.audit_commit(
        [broken, rows[1]],
        emitted,
        commit_sha=commit,
        min_distinct=2,
        loop_id=LOOP_ID,
    )
    assert failed["ok"] is False
    assert cle.validate_level_receipt(broken)["reason"] == "nivel-no-autorizado"


@pytest.mark.integration
def test_m07_check_family_subprocess_counts_registered_t3_lenses(tmp_path):
    """m-07: el wrapper ve cero, dos y una lente de familia prohibida."""
    motor, destination, tip = _family_world(tmp_path)
    subprocess.run(["git", "init", "-q", str(destination)], check=True)
    subprocess.run(
        ["git", "-C", str(destination), "fetch", "-q", str(motor), tip],
        check=True,
    )
    empty = _check_family(motor, destination, tip)
    assert empty.returncode == 2
    assert "cero lentes contadas" in empty.stdout

    nonce = _emit(destination, commit=tip, nonce="nonce-m07")
    gemini_key = _distinct_registered_lens_key(ed.load_motor_config())
    for name, key in (("qwen", "BA273"), ("gemini", gemini_key)):
        output = destination / f"{name}.txt"
        output.write_text(_substantive_output(nonce), encoding="utf-8")
        result = _run(destination, output, commit=tip, nonce=nonce, candidato=key)
        assert result.returncode == 0, result.stderr

    accepted = _check_family(motor, destination, tip)
    assert accepted.returncode == 0
    assert "2 lentes contadas" in accepted.stdout

    control = tmp_path / "control"
    shutil.copytree(destination, control)
    row = dict(_read_rows(control)[0])
    row.update({"backend": "codex", "model": "gpt-5.6-luna", "backend_key": "BA05"})
    ed.append_scorecard(control, row)
    rejected = _check_family(motor, control, tip)
    assert rejected.returncode == 1
    assert "familia" in rejected.stdout

    audited = subprocess.run(
        [
            sys.executable,
            str(INTEGRATE),
            "--ticket",
            "WOT-2026-143e",
            "--candidate",
            tip,
            "--project-root",
            str(destination),
            "--motor-root",
            str(motor),
            "--attest",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert audited.returncode == 0, audited.stdout + audited.stderr
    assert audited.stdout.startswith("OK attest")


def test_check_eligible_reports_not_eligible_for_ba271(capsys):
    """Before: BA271 está registrado pero no acredita MANAGER_REVIEW del motor.
    During: consulta el subcomando de elegibilidad con la autoridad explícita.
    After: informa NO_ELEGIBLE y conserva rc 0.
    """
    result = rtl.main(
        [
            "check-eligible",
            "--candidato",
            "BA271",
            "--loop-id",
            "UNI-2",
            "--delivery-authority",
            "repo_motor",
        ]
    )

    assert result == 0
    output = capsys.readouterr().out
    assert "NO_ELEGIBLE" in output
    assert "backend_key=BA271" in output


def test_check_eligible_reports_eligible_for_ba273(capsys):
    """Before: BA273 figura en la cobertura declarada del motor.
    During: ejecuta check-eligible contra UNI-2.
    After: informa ELEGIBLE con rc 0.
    """
    result = rtl.main(
        [
            "check-eligible",
            "--candidato",
            "BA273",
            "--loop-id",
            "UNI-2",
            "--delivery-authority",
            "repo_motor",
        ]
    )

    assert result == 0
    output = capsys.readouterr().out
    assert output.split()[0] == "ELEGIBLE"


def test_check_eligible_reports_no_coverage_declared(monkeypatch, capsys):
    """Before: la configuración de prueba no tiene entrada para repo_destino.
    During: consulta la autoridad alternativa sin modificar la configuración real.
    After: informa ausencia declarada y devuelve rc 0.
    """
    config = copy.deepcopy(rtl._load_config())
    config["ensemble_registry"]["eligible_coverage"].pop(
        "MANAGER_REVIEW:repo_destino", None
    )
    monkeypatch.setattr(rtl, "_load_config", lambda: config)
    result = rtl.main(
        [
            "check-eligible",
            "--candidato",
            "BA273",
            "--loop-id",
            "UNI-2",
            "--delivery-authority",
            "repo_destino",
        ]
    )

    assert result == 0
    assert "SIN_COBERTURA_DECLARADA" in capsys.readouterr().out


def test_143n_check_eligible_del_destino_mira_la_lista(capsys):
    """La consulta de destino usa la lista declarada de cobertura.

    Before: agents.json real declara MANAGER_REVIEW para repo_destino.
    During: consulta BA273 por la ruta check-eligible del registrador.
    After: devuelve ELEGIBLE y nombra la entrada de repo_destino.
    """
    result = rtl.main(
        [
            "check-eligible",
            "--candidato",
            "BA273",
            "--loop-id",
            "UNI-2",
            "--delivery-authority",
            "repo_destino",
        ]
    )
    output = capsys.readouterr().out

    assert result == 0
    assert output.split()[0] == "ELEGIBLE"
    assert "clave=MANAGER_REVIEW:repo_destino" in output


def test_check_eligible_default_delivery_authority_is_repo_motor(capsys):
    """Before: la autoridad omitida debe ser repo_motor.
    During: ejecuta la misma consulta sin el flag opcional.
    After: BA273 conserva el veredicto ELEGIBLE.
    """
    result = rtl.main(["check-eligible", "--candidato", "BA273", "--loop-id", "UNI-2"])

    assert result == 0
    output = capsys.readouterr().out
    assert output.split()[0] == "ELEGIBLE"


def test_check_eligible_does_not_write_scorecard(monkeypatch, capsys):
    """Before: el scorecard es un artefacto append-only potencialmente existente.
    During: bloquea cualquier append y ejecuta la ruta de solo lectura.
    After: no se llama append_scorecard y el artefacto permanece idéntico.
    """
    scorecard = ROOT / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    before = scorecard.read_bytes() if scorecard.exists() else None
    calls = []

    def fail_append(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("check-eligible no debe escribir el scorecard")

    monkeypatch.setattr(rtl, "append_scorecard", fail_append)
    assert (
        rtl.main(["check-eligible", "--candidato", "BA273", "--loop-id", "UNI-2"]) == 0
    )
    capsys.readouterr()

    after = scorecard.read_bytes() if scorecard.exists() else None
    assert calls == []
    assert after == before


def test_check_eligible_imports_not_reimplements():
    """Before: la lógica de cobertura es compartida por el guard canónico.
    During: inspecciona el módulo productivo con AST.
    After: exige importación y ausencia de reimplementación local.
    """
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    function_names = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.endswith("check_loop_execution")
    ]

    assert not {"load_eligible_coverage", "effective_eligible"} & function_names
    imported_names = {alias.name for node in imports for alias in node.names}
    assert {"load_eligible_coverage", "effective_eligible"} <= imported_names


def test_check_eligible_rc_matrix(capsys):
    """Before: la CLI debe distinguir veredictos válidos de errores de entrada.
    During: recorre candidatos y loop_id válidos e inválidos.
    After: devuelve 0 para ambos veredictos y 1 para cada rechazo.
    """
    cases = [
        (["BA273", "UNI-2"], 0),
        (["BA267", "UNI-2"], 0),
        (["NOPE", "UNI-2"], 1),
        (["BA273", "NOPE-LOOP"], 1),
    ]

    for (candidate, loop_id), expected in cases:
        result = rtl.main(
            [
                "check-eligible",
                "--candidato",
                candidate,
                "--loop-id",
                loop_id,
            ]
        )
        assert result == expected
        capsys.readouterr()


def test_check_eligible_mutant_inverts_verdict(tmp_path, monkeypatch, capsys):
    """Before: BA273 es elegible según el agents.json versionado.
    During: muta solo una copia temporal de la configuración y repite la consulta.
    After: el veredicto se invierte y el fichero original queda intacto.
    """
    source = ROOT / ".agent" / "config" / "agents.json"
    original = source.read_bytes()
    copied = tmp_path / "agents.json"
    shutil.copy2(source, copied)
    config_mutated = json.loads(copied.read_text(encoding="utf-8"))
    eligible = config_mutated["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["backend_keys"]
    eligible.remove("BA273")

    baseline = rtl.main(
        ["check-eligible", "--candidato", "BA273", "--loop-id", "UNI-2"]
    )
    baseline_output = capsys.readouterr().out
    monkeypatch.setattr(rtl, "_load_config", lambda: config_mutated)
    mutated = rtl.main(["check-eligible", "--candidato", "BA273", "--loop-id", "UNI-2"])
    mutated_output = capsys.readouterr().out

    assert baseline == 0
    assert baseline_output.split()[0] == "ELEGIBLE"
    assert mutated == 0
    assert mutated_output.split()[0] == "NO_ELEGIBLE"
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "case",
    ["propio", "ajeno"],
    ids=["propio", "ajeno"],
)
def test_580e_c08_ticket_propio_cuenta_y_ajeno_ficha(tmp_path: Path, case: str) -> None:
    """Before: el commit tiene un asunto canonico.
    During: registra dos lentes con el ticket propio o con uno ajeno.
    After: propio acredita sin aviso y ajeno queda como ficha.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    ticket = "WOT-2026-580e" if case == "propio" else "WOT-2026-999a"
    results = _record_round(
        destination, commit_sha, ticket, ("BA273", second_key), f"nonce-580e-c08-{case}"
    )
    rows = _read_rows(destination)
    assert all(result.returncode == 0 for result in results)
    if case == "propio":
        assert all(row["objeto"] is None and "objeto" in row for row in rows)
        assert all(row["task_type"] == "code-review" for row in rows)
        assert all("AVISO" not in result.stdout for result in results)
        assert _audit_record(destination, commit_sha)["ok"] is True
    else:
        assert all(row["objeto"] == "ficha" for row in rows)
        assert all(row["task_type"] == "contract-audit" for row in rows)
        assert all("AVISO: ronda de FICHA:" in result.stdout for result in results)
        assert _audit_record(destination, commit_sha)["ok"] is False


@pytest.mark.parametrize(
    "variant",
    ["sin_clave", "nulo"],
    ids=["sin_clave", "nulo"],
)
def test_580e_c09_filas_antiguas_sin_objeto_cuentan(
    tmp_path: Path, variant: str
) -> None:
    """Before: dos lentes se registran con el ticket del asunto.
    During: se reescriben solo las filas temporales con ticket antiguo y objeto ausente o nulo.
    After: ambas formas historicas siguen acreditando las dos lentes.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    _record_round(
        destination,
        commit_sha,
        "WOT-2026-580e",
        ("BA273", second_key),
        f"nonce-580e-c09-{variant}",
    )
    path = destination / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    rows = _read_rows(destination)
    for row in rows:
        row["ticket"] = "TR-875-1"
        if variant == "sin_clave":
            row.pop("objeto", None)
        else:
            row["objeto"] = None
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in rows),
        encoding="ascii",
    )
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is True
    assert verdict["distinct_backends"] == sorted(["BA273", second_key])


def test_580e_c10_re_registro_con_id_arregla_sin_emitir(tmp_path: Path) -> None:
    """Before: dos lentes fueron registradas con ticket no canonico y nonce N.
    During: reutiliza exactamente las salidas y N con el id del asunto.
    After: las filas nuevas acreditan y las antiguas permanecen al inicio del scorecard.
    """
    destination = tmp_path / "destination"
    commit_sha = _git_destination(destination, "WOT-2026-580e: codigo")
    second_key = _distinct_registered_lens_key(rtl._load_config())
    nonce = "nonce-580e-c10"
    first = _record_round(
        destination, commit_sha, "TR-875-1", ("BA273", second_key), nonce
    )
    assert _audit_record(destination, commit_sha)["ok"] is False
    path = destination / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    before = path.read_bytes()
    outputs = [destination / f"{nonce}-{index}.txt" for index in (1, 2)]
    assert all(result.returncode == 0 for result in first)
    second = [
        _run(
            destination,
            output,
            commit=commit_sha,
            ticket="WOT-2026-580e",
            nonce=nonce,
            candidato=candidato,
        )
        for output, candidato in zip(outputs, ("BA273", second_key), strict=True)
    ]
    assert all(result.returncode == 0 for result in second)
    verdict = _audit_record(destination, commit_sha)
    assert verdict["ok"] is True
    assert verdict["distinct_backends"] == sorted(["BA273", second_key])
    assert verdict["orphan_nonces"] == []
    assert path.read_bytes().startswith(before)


def _088a_git_repo(root: Path, subject: str) -> tuple[str, str]:
    """Before: `root` es una carpeta temporal vacia.
    During: crea un repositorio con dos ficheros, comitea uno y lo borra del arbol.
    After: devuelve el SHA y el texto largo que queda solo en el blob.
    """
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "src").mkdir()
    blob_text = "Juzgado: linea con tilde \u00e1\n"
    (root / "src" / "juzgado.txt").write_text(blob_text, encoding="utf-8")
    (root / "src" / "vivo.txt").write_text(
        "Vivo: contenido verificable\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(root), "add", "src"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=088a",
            "-c",
            "user.email=088a@example.invalid",
            "commit",
            "-qm",
            subject,
        ],
        check=True,
    )
    sha = _git(root, "rev-parse", "HEAD")
    (root / "src" / "juzgado.txt").unlink()
    return sha, blob_text.rstrip("\n")


def _088a_world(
    tmp_path: Path, *, destination_commit: bool = False
) -> tuple[Path, Path, str, str]:
    """Before: `tmp_path` es el sandbox de una prueba de record.
    During: prepara motor y destino Git con el commit en la raiz solicitada.
    After: devuelve motor, destino, SHA y quote del blob comiteado.
    """
    motor = tmp_path / "motor"
    destination = tmp_path / "destino"
    if destination_commit:
        sha, quote = _088a_git_repo(destination, "WOT-2026-143e: codigo")
        _088a_git_repo(motor, "WOT-2026-999z: motor")
    else:
        sha, quote = _088a_git_repo(motor, "WOT-2026-143e: codigo")
        destination.mkdir()
    return motor, destination, sha, quote


def _088a_cite(path: str, line: int, quote: str | None) -> str:
    """Before: recibe los tres valores de una cita de prueba.
    During: los serializa en el fence `cite` del formato lens-answer/v1.
    After: devuelve un bloque de cita listo para la salida de record.
    """
    body = f"path: {path}\nline: {line}\n"
    if quote is not None:
        body += f"quote: {quote}\n"
    return f"```cite\n{body}```"


def _088a_record(
    destination: Path,
    output: Path,
    *,
    commit: str,
    nonce: str,
    content: str,
    candidato: str = "BA273",
) -> tuple[int, list[dict]]:
    """Before: destino, salida y nonce describen una ronda emitida.
    During: ejecuta `rtl.main` con los mismos flags del CLI productivo.
    After: devuelve rc y las filas persistidas.
    """
    _emit(destination, commit=commit, nonce=nonce)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding="utf-8")
    rc = rtl.main(
        [
            "record",
            "--project-root",
            str(destination),
            "--ticket",
            "WOT-2026-143e",
            "--commit-sha",
            commit,
            "--loop-id",
            LOOP_ID,
            "--nonce",
            nonce,
            "--candidato",
            candidato,
            "--veredicto",
            "APPROVE",
            "--salida",
            str(output),
            "--thread-id",
            "mcp:088a",
        ]
    )
    return rc, _read_rows(destination)


@pytest.mark.parametrize(
    "case",
    ["ok", "sin_bloque", "no_verifica", "no_medible"],
    ids=["ok", "sin_bloque", "no_verifica", "no_medible"],
)
def test_088a_a05_record_escribe_cita_y_nada_mas(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: una salida de record representa uno de cuatro estados de cita.
    During: registra la ronda y compara sus campos estables con los cuatro casos.
    After: rc, outcome, failure_mode y stdout conservan el contrato de hoy.
    """
    motor, destination, sha, quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = f"nonce-088a-a05-{case}"
    blocks = {
        "ok": _088a_cite("src/juzgado.txt", 1, quote),
        "sin_bloque": "",
        "no_verifica": _088a_cite("src/ausente.txt", 1, "cita inventada larga"),
        "no_medible": _088a_cite("src/ausente.txt", 1, "cita inventada larga"),
    }
    commit = "a" * 40 if case == "no_medible" else sha
    content = f"Incorrecto: hallazgo para {nonce}.\nVEREDICTO: APPROVE\n{blocks[case]}"
    rc, rows = _088a_record(
        destination,
        destination / "informes" / "lente.md",
        commit=commit,
        nonce=nonce,
        content=content,
    )
    captured = capsys.readouterr()
    assert rc == 0, f"a-05 rc visto: {rc}"
    assert len(rows) == 1, f"a-05 filas vistas: {len(rows)}"
    row = rows[0]
    assert row["cita"] == case, f"a-05 cita vista: {row['cita']}"
    assert row["outcome"] == "APPROVE", f"a-05 outcome visto: {row['outcome']}"
    assert row["failure_mode"] is None, (
        f"a-05 failure_mode visto: {row['failure_mode']}"
    )
    expected_stdout = "ronda registrada\n"
    if case == "no_medible":
        expected_stdout = "AVISO: ronda SIN COMMIT: aaaaaaaaaaaa no se encuentra en el motor ni en el destino; no acredita. Registrala otra vez, con el mismo nonce, desde un arbol que tenga el commit\nronda registrada\n"
    assert captured.out == expected_stdout, f"a-05 stdout visto: {captured.out!r}"
    candidate, info = rtl._find_candidate(rtl._load_config(), "BA273")
    expected = {
        "event": "ronda",
        "ticket": "WOT-2026-143e",
        "rol": "challenger",
        "task_type": "code-review",
        "backend": info["backend"],
        "model": info["model"],
        "backend_version": None,
        "ronda": None,
        "outcome": "APPROVE",
        "finding_confirmed_by": None,
        "adjudication_evidence": None,
        "input_bytes": None,
        "context_kind": None,
        "failure_mode": None,
        "session_id": None,
        "latency_ms": None,
        "adjudicator_backend": None,
        "adjudicator_model": None,
        "phase": "MANAGER_REVIEW",
        "loop_id": LOOP_ID,
        "backend_key": "BA273",
        "model_reported": None,
        "lens_scope": None,
        "channel": None,
        "bundle_sha256": None,
        "procedencia_stall": None,
        "requested_profile": None,
        "requested_backend_key": None,
    }
    expected.update(rtl._level_receipt(rtl._load_config(), "BA273", candidate))
    excluded = {
        "ts",
        "evidencia",
        "output_chars",
        "commit_sha",
        "objeto",
        "challenge_nonce",
        "cita",
    }
    stable = {key: row[key] for key in row if key not in excluded}
    assert stable == expected, f"a-05 fila vista: {stable}"


def test_088a_a07_sin_bloque_sigue_contando(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: dos lentes distintas reciben una salida sin bloque.
    During: registra ambas rondas con el mismo commit y nonce emitido.
    After: el recuento conserva las dos lentes aunque cita sea `sin_bloque`.
    """
    motor, destination, sha, _quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = "nonce-088a-a07"
    _emit(destination, commit=sha, nonce=nonce)
    keys = ("BA273", _distinct_registered_lens_key(rtl._load_config()))
    for index, key in enumerate(keys):
        output = destination / f"a07-{index}.md"
        output.write_text(
            f"Incorrecto: salida {nonce}.\nVEREDICTO: APPROVE", encoding="utf-8"
        )
        rc = rtl.main(
            [
                "record",
                "--project-root",
                str(destination),
                "--ticket",
                "WOT-2026-143e",
                "--commit-sha",
                sha,
                "--loop-id",
                LOOP_ID,
                "--nonce",
                nonce,
                "--candidato",
                key,
                "--veredicto",
                "APPROVE",
                "--salida",
                str(output),
                "--thread-id",
                "mcp:088a",
            ]
        )
        assert rc == 0, f"a-07 rc visto: {rc}"
    rows = _read_rows(destination)
    assert len(rows) == 2, f"a-07 filas vistas: {len(rows)}"
    counted = cle.counted_lenses_for_commit(destination, sha, LOOP_ID, git_root=motor)
    assert {row["backend_key"] for row in counted} == set(keys), (
        f"a-07 claves: {counted}"
    )
    assert all(row["cita"] == "sin_bloque" for row in rows), f"a-07 citas: {rows}"


@pytest.mark.parametrize(
    "case",
    ["medir", "sumar", "ilegible", "incompleta"],
    ids=["medir", "sumar", "ilegible", "incompleta"],
)
def test_088a_a08_record_registra_aunque_falle(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: medir, sumar, commit o forma pueden fallar en una ronda.
    During: fuerza cada fallo aislado y ejecuta el registro productivo.
    After: siempre queda una fila rc 0 con el estado contractual de cita.
    """
    motor, destination, sha, quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = f"nonce-088a-a08-{case}"
    if case == "medir":
        monkeypatch.setattr(
            ed.lens_cites,
            "medir_cita",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("medir")),
        )
    if case == "sumar":
        monkeypatch.setattr(
            ed,
            "read_scorecard_unified",
            lambda _root: (_ for _ in ()).throw(RuntimeError("sumar")),
        )
    commit = "b" * 40 if case in {"ilegible", "incompleta"} else sha
    cite = (
        _088a_cite("src/juzgado.txt", 1, quote)
        if case in {"medir", "sumar"}
        else (
            _088a_cite("src/ausente.txt", 1, "ausente largo")
            if case == "ilegible"
            else _088a_cite("src/ausente.txt", 1, None)
        )
    )
    rc, rows = _088a_record(
        destination,
        destination / "a08.md",
        commit=commit,
        nonce=nonce,
        content=f"Incorrecto: caso {nonce}.\nVEREDICTO: APPROVE\n{cite}",
    )
    captured = capsys.readouterr()
    assert rc == 0, f"a-08 rc visto: {rc}"
    assert len(rows) == 1, f"a-08 filas vistas: {len(rows)}"
    expected = {
        "medir": "no_medible",
        "sumar": "ok",
        "ilegible": "no_medible",
        "incompleta": "no_verifica",
    }[case]
    assert rows[0]["cita"] == expected, f"a-08 cita vista: {rows[0]['cita']}"
    expected_stdout = "ronda registrada\n"
    if case in {"ilegible", "incompleta"}:
        expected_stdout = f"AVISO: ronda SIN COMMIT: {commit[:12]} no se encuentra en el motor ni en el destino; no acredita. Registrala otra vez, con el mismo nonce, desde un arbol que tenga el commit\nronda registrada\n"
    assert captured.out == expected_stdout, f"a-08 stdout visto: {captured.out!r}"
    if case == "sumar":
        assert "AVISO CITAS: no se pudo sumar (RuntimeError)" in captured.err, (
            f"a-08 stderr visto: {captured.err}"
        )


@pytest.mark.parametrize("case", ["motor", "destino"], ids=["motor", "destino"])
def test_088a_a09_record_lee_el_blob(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: juzgado.txt existe solo en el blob del motor o destino.
    During: registra una cita con tilde contra la raiz que contiene el commit.
    After: la cita es `ok` aunque el fichero no exista en el arbol.
    """
    motor, destination, sha, quote = _088a_world(
        tmp_path, destination_commit=case == "destino"
    )
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = f"nonce-088a-a09-{case}"
    rc, rows = _088a_record(
        destination,
        destination / "a09.md",
        commit=sha,
        nonce=nonce,
        content=f"Incorrecto: blob {case} para {nonce}.\nVEREDICTO: APPROVE\n{_088a_cite('src/juzgado.txt', 1, quote)}",
    )
    capsys.readouterr()
    assert rc == 0, f"a-09 rc visto: {rc}"
    assert len(rows) == 1, f"a-09 filas vistas: {len(rows)}"
    assert rows[0]["cita"] == "ok", f"a-09 cita vista: {rows[0]['cita']}"


@pytest.mark.parametrize(
    "case",
    ["inventada", "ausente", "absoluta", "fuera", "salida_carpeta", "salida_destino"],
    ids=[
        "inventada",
        "ausente",
        "absoluta",
        "fuera",
        "salida_carpeta",
        "salida_destino",
    ],
)
def test_088a_a10_record_no_da_por_buena(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: cada caso apunta a una cita que no debe acreditar la ronda.
    During: ejecuta record con rutas inventadas, externas o del propio informe.
    After: toda ruta no admisible queda como `no_verifica`.
    """
    motor, destination, sha, _quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    output = destination / "informes" / "lente.md"
    external = tmp_path / "fuera.txt"
    external.write_text("Externo: contenido real\n", encoding="utf-8")
    values = {
        "inventada": ("src/vivo.txt", 1, "texto que no existe"),
        "ausente": ("src/ausente.txt", 1, "ausente real largo"),
        "absoluta": (str(external), 1, "Externo: contenido real"),
        "fuera": ("../fuera.txt", 1, "Externo: contenido real"),
        "salida_carpeta": ("lente.md", 1, "Informe propio: esta linea"),
        "salida_destino": ("informes/lente.md", 1, "Informe propio: esta linea"),
    }
    path, line, quote = values[case]
    nonce = f"nonce-088a-a10-{case}"
    content = f"Informe propio: esta linea\nIncorrecto: caso {case} para {nonce}.\nVEREDICTO: APPROVE\n{_088a_cite(path, line, quote)}"
    validation = None
    if case in {"salida_carpeta", "salida_destino"}:
        validation_root = output.parent if case == "salida_carpeta" else destination
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(content, encoding="utf-8")
        validation = flo.validate_lens_cites(
            _088a_cite(path, line, quote), validation_root
        )
    rc, rows = _088a_record(
        destination, output, commit=sha, nonce=nonce, content=content
    )
    capsys.readouterr()
    assert rc == 0, f"a-10 rc visto: {rc}"
    assert len(rows) == 1, f"a-10 filas vistas: {len(rows)}"
    if validation is not None:
        assert validation[0] is True, f"a-10 regla de hoy vista: {validation}"
    assert rows[0]["cita"] == "no_verifica", f"a-10 cita vista: {rows[0]['cita']}"


@pytest.mark.parametrize("case", ["arbol", "blob"], ids=["arbol", "blob"])
def test_088a_a10_puntos_dentro_de_la_raiz(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: la ruta contiene `..` pero permanece dentro de una raiz.
    During: contrasta el arbol actual con el blob del commit y registra la ronda.
    After: el arbol verifica la ruta y el blob la rechaza como ruta no POSIX segura.
    """
    motor, destination, sha, quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = f"nonce-088a-a10-puntos-{case}"
    path = "src/../src/vivo.txt" if case == "arbol" else "src/../src/juzgado.txt"
    cited_quote = "Vivo: contenido verificable" if case == "arbol" else quote
    commit = sha
    text = _088a_cite(path, 1, cited_quote)
    content = f"Incorrecto: puntos para {nonce}.\nVEREDICTO: APPROVE\n{text}"
    rc, rows = _088a_record(
        destination,
        destination / "a10-puntos.md",
        commit=commit,
        nonce=nonce,
        content=content,
    )
    capsys.readouterr()
    assert rc == 0, f"a-10 puntos rc visto: {rc}"
    assert len(rows) == 1, f"a-10 puntos filas vistas: {len(rows)}"
    expected = "ok" if case == "arbol" else "no_verifica"
    assert rows[0]["cita"] == expected, f"a-10 puntos cita vista: {rows[0]['cita']}"


def test_088a_a11_approve_sin_objecion_es_ok(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: APPROVE puede llevar prosa sustantiva sin marcador de objecion.
    During: registra una cita valida contra el blob del commit.
    After: la forma no es `objection` y la cita sigue siendo `ok`.
    """
    motor, destination, sha, quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = "nonce-088a-a11"
    content = f"Fixture base: analisis sustantivo para {nonce}.\nVEREDICTO: APPROVE\n{_088a_cite('src/juzgado.txt', 1, quote)}"
    rc, rows = _088a_record(
        destination, destination / "a11.md", commit=sha, nonce=nonce, content=content
    )
    capsys.readouterr()
    assert rc == 0, f"a-11 rc visto: {rc}"
    assert len(rows) == 1, f"a-11 filas vistas: {len(rows)}"
    assert rtl.classify_verdict(content) != "objection", (
        f"a-11 forma: {rtl.classify_verdict(content)}"
    )
    assert rows[0]["cita"] == "ok", f"a-11 cita vista: {rows[0]['cita']}"


@pytest.mark.parametrize("case", ["malo", "ok"], ids=["malo", "ok"])
def test_088a_a14_record_avisa_por_stderr(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """Before: record tiene una cita mala o valida.
    During: captura stdout y stderr del aviso despues de persistir la fila.
    After: el formato del aviso solo aparece en stderr y el acumulado es exacto.
    """
    motor, destination, sha, quote = _088a_world(tmp_path)
    monkeypatch.setattr(rtl, "MOTOR_ROOT", motor)
    nonce = f"nonce-088a-a14-{case}"
    cite = "" if case == "malo" else _088a_cite("src/juzgado.txt", 1, quote)
    content = f"Incorrecto: aviso {nonce}.\nVEREDICTO: APPROVE\n{cite}"
    rc, rows = _088a_record(
        destination, destination / "a14.md", commit=sha, nonce=nonce, content=content
    )
    captured = capsys.readouterr()
    assert rc == 0, f"a-14 rc visto: {rc}"
    assert len(rows) == 1, f"a-14 filas vistas: {len(rows)}"
    if case == "malo":
        expected = f"AVISO CITA: sin_bloque\n{ed.lens_cites.FORMATO_CITA}\nCITAS total: vistas=1 con_bloque=0 sin_bloque=1 no_verifica=0 no_medible=0\nCITAS BA273: vistas=1 con_bloque=0 sin_bloque=1 no_verifica=0 no_medible=0\n"
    else:
        expected = "CITAS total: vistas=1 con_bloque=1 sin_bloque=0 no_verifica=0 no_medible=0\nCITAS BA273: vistas=1 con_bloque=1 sin_bloque=0 no_verifica=0 no_medible=0\n"
    assert captured.err == expected, f"a-14 stderr visto: {captured.err!r}"
    assert "CITA" not in captured.out, f"a-14 stdout visto: {captured.out!r}"


def test_088a_a15_acumulado_suma_activo_y_rotado(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: el scorecard contiene estados en activo y archivos rotados.
    During: fuerza rotacion y emite el acumulado de avisos de citas.
    After: el resumen incluye ambas fuentes y sus cifras exactas.
    """
    monkeypatch.setattr(ed, "SCORECARD_ROTATION_THRESHOLD_BYTES", 1)
    rows = [
        {"backend_key": "BA273", "cita": "ok"},
        {"backend_key": "BA273", "cita": "sin_bloque"},
        {"backend_key": "BA273", "cita": "no_verifica"},
        {"backend_key": "BA273", "cita": "no_medible"},
        {"backend_key": "BA273", "cita": None},
        {"backend_key": "ZZ999", "cita": "ok"},
    ]
    for row in rows:
        ed.append_scorecard(tmp_path, row)
    active = list(
        ed._read_scorecard_source_bytes(tmp_path / ed.SCORECARD_REL).splitlines()
    )
    all_rows = list(ed.read_scorecard_unified(tmp_path))
    assert len(all_rows) == 6, f"a-15 filas totales: {len(all_rows)}"
    assert len(active) < len(all_rows), (
        f"a-15 activo/total: {len(active)}/{len(all_rows)}"
    )
    ed.avisar_cita(tmp_path, "ok")
    captured = capsys.readouterr()
    expected = "CITAS total: vistas=5 con_bloque=3 sin_bloque=1 no_verifica=1 no_medible=1\nCITAS BA273: vistas=4 con_bloque=2 sin_bloque=1 no_verifica=1 no_medible=1\nCITAS ZZ999: vistas=1 con_bloque=1 sin_bloque=0 no_verifica=0 no_medible=0\n"
    assert captured.err == expected, f"a-15 stderr visto: {captured.err!r}"
