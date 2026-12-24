"""Tests para check_process_decision_search.py (WOT-2026-104b y WOT-2026-231a).

Cablea la norma AGENTS.md "Decision de proceso sin instruccion exacta =>
BUSCA protocolo documentado antes de suponer uno" como barrera de FORMA.

WOT-2026-231a extiende con:
- Recibo PRIMARY_SOURCE_CHECK estructurado (TIPIFICADA-FORMA y NO TIPIFICADA)
- Resolucion y medicion viva de universo versionado
- Verificacion de citas (ruta, linea, subcadena literal)
- Modo obligatorio (--mandatory)
- Integracion con hook pre-commit y prueba de mutacion
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


MOTOR_ROOT = Path(__file__).resolve().parents[2]
GUARD = MOTOR_ROOT / "scripts" / "check_process_decision_search.py"

sys.path.insert(0, str(MOTOR_ROOT / "scripts"))
import check_process_decision_search as guard  # noqa: E402


_SIN_BUSQUEDA = "DECISION DE PROCESO: adoptamos X sin revisar nada antes.\n"


def _run(tmp_path: Path, text: str) -> subprocess.CompletedProcess:
    artefacto = tmp_path / "artefacto.md"
    artefacto.write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GUARD), str(artefacto)],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_motor(tmp_path: Path) -> tuple[Path, str]:
    motor = tmp_path / "motor"
    motor.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=motor, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=motor, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=motor, check=True)
    source = motor / "motor_src" / "evidencia.md"
    source.parent.mkdir()
    source.write_text("linea uno\n", encoding="utf-8")
    subprocess.run(["git", "add", "motor_src/evidencia.md"], cwd=motor, check=True)
    subprocess.run(
        ["git", "commit", "-m", "evidencia"], cwd=motor, check=True, capture_output=True
    )
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=motor, text=True
    ).strip()
    return motor, revision


def _motor_receipt(ticket: str) -> str:
    return (
        f"delivery_authority: repo_motor\n"
        "PRIMARY_SOURCE_CHECK:\n"
        "  estado: TIPIFICADA-FORMA\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-tree\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-12-06\n"
        "  rc: 0\n"
        f"  candidato_id: {ticket}\n"
        "  universo:\n"
        "    motor_src: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: motor_src/evidencia.md\n"
        "      linea: 1\n"
        '      texto: "linea uno"\n'
    )


def _run_scoped(tmp_path: Path, text: str, *args: str) -> subprocess.CompletedProcess:
    artefacto = tmp_path / "artefacto.md"
    artefacto.write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GUARD), "--mandatory", *args, str(artefacto)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_sin_marcador_no_aplica(tmp_path):
    r = _run(tmp_path, "Texto normal sin ningun marcador de proceso.\n")
    assert r.returncode == 0
    assert "no aplica" in r.stdout


def test_marcador_sin_busqueda_previa_bloquea(tmp_path):
    r = _run(tmp_path, _SIN_BUSQUEDA)
    assert r.returncode == 1
    assert "falta la seccion 'BUSQUEDA-PREVIA:'" in r.stderr


def test_marcador_con_no_encontre_protocolo_pasa(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: adoptamos X.\n"
        "BUSQUEDA-PREVIA: NO ENCONTRE PROTOCOLO tras grep en AGENTS.md.\n",
    )
    assert r.returncode == 0


def test_marcador_con_protocolo_encontrado_pasa(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: adoptamos X.\n"
        "BUSQUEDA-PREVIA: PROTOCOLO ENCONTRADO: prompts/ensemble_loop.md\n",
    )
    assert r.returncode == 0


def test_protocolo_encontrado_sin_ruta_bloquea(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: adoptamos X.\nBUSQUEDA-PREVIA: PROTOCOLO ENCONTRADO:\n",
    )
    assert r.returncode == 1
    assert "sin ruta" in r.stderr


def test_excepcion_trivial_con_texto_pasa(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: corrijo un typo en un comentario.\n"
        "BUSQUEDA-PREVIA: EXCEPCION: trivial -- typo sin ambiguedad de proceso.\n",
    )
    assert r.returncode == 0


def test_excepcion_trivial_sin_texto_bloquea(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: adoptamos X.\nBUSQUEDA-PREVIA: EXCEPCION: trivial\n",
    )
    assert r.returncode == 1
    assert "sin texto de justificacion" in r.stderr


def test_busqueda_previa_sin_forma_valida_bloquea(tmp_path):
    r = _run(
        tmp_path,
        "DECISION DE PROCESO: adoptamos X.\n"
        "BUSQUEDA-PREVIA: lo pense un rato y decidi que esta bien.\n",
    )
    assert r.returncode == 1
    assert "ninguna de las 3 formas validas" in r.stderr


def test_marcador_dentro_de_fence_no_dispara(tmp_path):
    r = _run(
        tmp_path,
        "Documentacion de ejemplo:\n"
        "```\n"
        "DECISION DE PROCESO: <texto>\n"
        "```\n"
        "Resto del documento sin BUSQUEDA-PREVIA.\n",
    )
    assert r.returncode == 0
    assert "no aplica" in r.stdout


def test_artefacto_inexistente_devuelve_2(tmp_path):
    r = subprocess.run(
        [sys.executable, str(GUARD), str(tmp_path / "no_existe.md")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2


def test_mutacion_quitar_chequeo_busqueda_previa_invierte_el_veredicto(monkeypatch):
    """MUTACION (WOT-2026-104b, correccion de ambos lentes del bucle DBL-2):
    sin mutar, un documento con el marcador y sin BUSQUEDA-PREVIA: BLOQUEA
    (check_artifact devuelve un defecto, no None). Si se revierte el
    chequeo de busqueda_previa_defect() a 'siempre None' (equivalente a
    quitar la exigencia), el MISMO documento deja de bloquear. El test
    CLI bloqueante de arriba (test_marcador_sin_busqueda_previa_bloquea)
    fallaria contra esa version mutada -- esta prueba demuestra que la
    mutacion invierte el veredicto, confirmando que el test real depende
    del chequeo real y no es un falso verde."""
    veredicto_real = guard.check_artifact(_SIN_BUSQUEDA)
    assert veredicto_real is not None  # sin mutar: bloquea

    monkeypatch.setattr(guard, "busqueda_previa_defect", lambda text: None)
    veredicto_mutado = guard.check_artifact(_SIN_BUSQUEDA)
    assert veredicto_mutado is None  # mutado: deja de bloquear (veredicto invertido)


# =============================================================================
# WOT-2026-231a: PRIMARY_SOURCE_CHECK receipt, mandatory mode, and hook tests
# =============================================================================

_VALID_RECEIPT_TIPIFICADA = """
# Evidencia de admision
PRIMARY_SOURCE_CHECK:
  estado: TIPIFICADA-FORMA
  semantica_certificada: false
  comando: git ls-files
  cwd: .
  root: .
  fecha: 2026-11-24T13:00:00Z
  rc: 0
  universo:
    AGENTS.md: 1
  conteo_total: 1
  citas:
    - ruta: AGENTS.md
      linea: 1
      texto: "AGENTS.md - Instrucciones transversales"
"""

_VALID_RECEIPT_NO_TIPIFICADA = """
# Evidencia de admision conflictiva
PRIMARY_SOURCE_CHECK:
  estado: NO TIPIFICADA
  semantica_certificada: false
  comando: git ls-files
  cwd: .
  root: .
  fecha: 2026-11-24T13:00:00Z
  rc: 0
  conflicto: "Discrepancia detectada entre contrato y ejecucion local"
  siguiente_peldano: supervisora
  universo:
    AGENTS.md: 1
  conteo_total: 1
  control_positivo:
    universo:
      AGENTS.md: 1
    cita:
      ruta: AGENTS.md
      linea: 1
      texto: "AGENTS.md - Instrucciones transversales"
"""


def _run_mandatory(tmp_path: Path, text: str) -> subprocess.CompletedProcess:
    artefacto = tmp_path / "artefacto.md"
    artefacto.write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GUARD), "--mandatory", str(artefacto)],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(MOTOR_ROOT),
    )


def test_mandatory_sin_recibo_falla(tmp_path):
    """m-06: --mandatory exige recibo PRIMARY_SOURCE_CHECK incluso sin marcador."""
    r = _run_mandatory(tmp_path, "Texto plano sin ningun marcador ni recibo.\n")
    assert r.returncode == 1
    assert (
        "modo obligatorio activado pero falta el recibo 'PRIMARY_SOURCE_CHECK:'"
        in r.stderr
    )


def test_mandatory_con_recibo_valido_pasa(tmp_path):
    """m-06: --mandatory pasa con recibo PRIMARY_SOURCE_CHECK valido."""
    r = _run_mandatory(tmp_path, _VALID_RECEIPT_TIPIFICADA)
    assert r.returncode == 0
    assert "declara recibo valido" in r.stdout
    assert (
        "la forma verificable ha sido contrastada; la semantica de la cita queda fuera del checker"
        in r.stdout
    )


def test_recibo_tipificada_citas_validacion(tmp_path):
    """m-04: valida resolucion de citas: ruta en universo, linea en rango, texto literal."""
    # Linea fuera de rango
    recibo_linea_invalida = _VALID_RECEIPT_TIPIFICADA.replace(
        "linea: 1", "linea: 999999"
    )
    r1 = _run_mandatory(tmp_path, recibo_linea_invalida)
    assert r1.returncode == 1
    assert "no existe en 'AGENTS.md'" in r1.stderr

    # Texto que no coincide
    recibo_texto_invalido = _VALID_RECEIPT_TIPIFICADA.replace(
        'texto: "AGENTS.md - Instrucciones transversales"',
        'texto: "Texto inexistente que no esta en linea 1"',
    )
    r2 = _run_mandatory(tmp_path, recibo_texto_invalido)
    assert r2.returncode == 1
    assert "no contiene el texto citado" in r2.stderr


def test_recibo_universo_conteo_y_raices(tmp_path):
    """m-03: checker mide conteo vivo, rechaza suma discordante o raiz vacia."""
    # Suma declarada no coincide con conteo_total
    recibo_suma_erronea = _VALID_RECEIPT_TIPIFICADA.replace(
        "conteo_total: 1", "conteo_total: 999"
    )
    r1 = _run_mandatory(tmp_path, recibo_suma_erronea)
    assert r1.returncode == 1
    assert "conteo_total (999) no coincide con la suma del universo (1)" in r1.stderr

    # Raiz declarada inexistente o vacia
    recibo_raiz_vacia = """
PRIMARY_SOURCE_CHECK:
  estado: TIPIFICADA-FORMA
  semantica_certificada: false
  comando: git ls-files
  cwd: .
  root: .
  fecha: 2026-11-24T13:00:00Z
  rc: 0
  universo:
    directorio_inexistente_xyz: 5
  conteo_total: 5
  citas:
    - ruta: directorio_inexistente_xyz/foo.md
      linea: 1
      texto: "algo"
"""
    r2 = _run_mandatory(tmp_path, recibo_raiz_vacia)
    assert r2.returncode == 1
    assert "esta vacia (0 ficheros encontrados)" in r2.stderr


def test_recibo_fuente_omitida_fuera_de_universo(tmp_path):
    """m-04 / limite mecanico: cita valida pero raiz no declarada en el universo del recibo."""
    recibo_omision = """
PRIMARY_SOURCE_CHECK:
  estado: TIPIFICADA-FORMA
  semantica_certificada: false
  comando: git ls-files
  cwd: .
  root: .
  fecha: 2026-11-24T13:00:00Z
  rc: 0
  universo:
    AGENTS.md: 1
  conteo_total: 1
  citas:
    - ruta: scripts/check_process_decision_search.py
      linea: 1
      texto: "def _measure_root_count"
"""
    r = _run_mandatory(tmp_path, recibo_omision)
    assert r.returncode == 1
    assert "esta fuera del universo declarado o es una fuente omitida" in r.stderr


def test_recibo_no_tipificada_valido_y_defectos(tmp_path):
    """m-05: NO TIPIFICADA exige conflicto, siguiente_peldano tipificado y control_positivo."""
    # Valido
    r_ok = _run_mandatory(tmp_path, _VALID_RECEIPT_NO_TIPIFICADA)
    assert r_ok.returncode == 0
    assert "declara recibo valido" in r_ok.stdout

    # Falta conflicto
    recibo_sin_conflicto = _VALID_RECEIPT_NO_TIPIFICADA.replace(
        'conflicto: "Discrepancia detectada entre contrato y ejecucion local"',
        'conflicto: ""',
    )
    r1 = _run_mandatory(tmp_path, recibo_sin_conflicto)
    assert r1.returncode == 1
    assert "falta el campo obligatorio 'conflicto'" in r1.stderr

    # Siguiente peldano no tipificado
    recibo_peldano_invalido = _VALID_RECEIPT_NO_TIPIFICADA.replace(
        "siguiente_peldano: supervisora",
        "siguiente_peldano: inventado",
    )
    r2 = _run_mandatory(tmp_path, recibo_peldano_invalido)
    assert r2.returncode == 1
    assert "el campo 'siguiente_peldano' ('inventado') debe ser uno de:" in r2.stderr

    # control_positivo con universo discordante
    recibo_cp_universo_mismatch = _VALID_RECEIPT_NO_TIPIFICADA.replace(
        "      AGENTS.md: 1\n    cita:",
        "    cita:",
    )
    r3 = _run_mandatory(tmp_path, recibo_cp_universo_mismatch)
    assert r3.returncode == 1
    assert (
        "el universo del control_positivo no coincide con las raices declaradas"
        in r3.stderr
    )


def test_recibo_rechaza_conteo_de_raiz_distinto_del_medido(tmp_path):
    """m-07: el conteo declarado por raiz debe coincidir con el conteo vivo."""
    receipt = _VALID_RECEIPT_TIPIFICADA.replace(
        "    AGENTS.md: 1", "    AGENTS.md: 2"
    ).replace("conteo_total: 1", "conteo_total: 2")
    result = _run_mandatory(tmp_path, receipt)
    assert result.returncode == 1
    assert "raiz 'AGENTS.md'" in result.stderr
    assert (
        "declarado para la raiz 'AGENTS.md' (2) no coincide con el medido (1)"
        in result.stderr
    )


def test_control_positivo_rechaza_mismos_nombres_conteos_distintos(tmp_path):
    """m-08: el control positivo compara nombres y conteos del universo."""
    receipt = _VALID_RECEIPT_NO_TIPIFICADA.replace(
        "      AGENTS.md: 1\n    cita:",
        "      AGENTS.md: 2\n    cita:",
    )
    result = _run_mandatory(tmp_path, receipt)
    assert result.returncode == 1
    assert "claves y conteos" in result.stderr


def test_recibo_no_cuenta_fichero_no_versionado_en_raiz(tmp_path):
    """m-07: el universo no puede inflarse con un fichero no trackeado."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    sources = repo / "sources"
    sources.mkdir()
    (sources / "AGENTS.md").write_text(
        "AGENTS.md - Instrucciones transversales\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "sources/AGENTS.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=test",
            "commit",
            "-m",
            "base",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (sources / "ignored.md").write_text("no es fuente versionada\n", encoding="utf-8")
    receipt = (
        _VALID_RECEIPT_TIPIFICADA.replace("    AGENTS.md: 1", "    sources: 2")
        .replace("conteo_total: 1", "conteo_total: 2")
        .replace("ruta: AGENTS.md", "ruta: sources/AGENTS.md")
    )
    defect, _ = guard.validate_primary_source_receipt(
        guard.extract_receipt_data(receipt), repo
    )
    assert defect is not None
    assert "raiz 'sources' (2) no coincide con el medido (1)" in defect


def test_recibo_rechaza_certificacion_de_semantica(tmp_path):
    """Rechazo tajante: el recibo no puede pretender certificar semantica."""
    recibo_semantica = _VALID_RECEIPT_TIPIFICADA.replace(
        "semantica_certificada: false",
        "semantica_certificada: true",
    )
    r = _run_mandatory(tmp_path, recibo_semantica)
    assert r.returncode == 1
    assert "la semantica de la cita no puede declararse como certificada" in r.stderr


def test_hook_entry_mandatory_execution_from_yaml(tmp_path):
    """m-06/m-07: ejecuta el entry real leido de .pre-commit-config.yaml con PyYAML.

    PyYAML ya se importa en tests/unit (p. ej. test_hook_ci_alignment.py,
    test_check_guard_denominator_policy.py, test_precommit_py_staged.py).
    """
    config_file = MOTOR_ROOT / ".pre-commit-config.yaml"
    with open(config_file, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    entry_cmd = None
    for repo in cfg.get("repos", []):
        for hook in repo.get("hooks", []):
            if hook.get("id") == "check-primary-source-mandatory":
                entry_cmd = hook.get("entry")
                break

    assert entry_cmd is not None
    assert "--mandatory" in entry_cmd

    cmd_parts = entry_cmd.split()
    script_idx = -1
    for i, p in enumerate(cmd_parts):
        if p.endswith("check_process_decision_search.py"):
            script_idx = i
            break
    assert script_idx != -1
    base_args = [
        sys.executable,
        str(MOTOR_ROOT / cmd_parts[script_idx]),
        *cmd_parts[script_idx + 1 :],
    ]

    # 1) Fixture sin marcador y sin recibo -> falla con rc 1
    fixture_sin_recibo = tmp_path / "sin_recibo.md"
    fixture_sin_recibo.write_text(
        "Texto plano sin marcador ni recibo.\n", encoding="utf-8"
    )
    r1 = subprocess.run(
        [*base_args, str(fixture_sin_recibo)],
        capture_output=True,
        text=True,
        cwd=str(MOTOR_ROOT),
    )
    assert r1.returncode == 1
    assert (
        "modo obligatorio activado pero falta el recibo 'PRIMARY_SOURCE_CHECK:'"
        in r1.stderr
    )

    # 2) Fixture con recibo valido -> pasa con rc 0
    fixture_valido = tmp_path / "valido.md"
    fixture_valido.write_text(_VALID_RECEIPT_TIPIFICADA, encoding="utf-8")
    r2 = subprocess.run(
        [*base_args, str(fixture_valido)],
        capture_output=True,
        text=True,
        cwd=str(MOTOR_ROOT),
    )
    assert r2.returncode == 0
    assert "declara recibo valido" in r2.stdout


def test_hook_entry_mutation_test_removes_mandatory(tmp_path):
    """MUTANTE (m-06/m-07): quita --mandatory de una COPIA del YAML.

    El test real exige rc 1 contra un fichero sin marcador ni recibo.
    Al ejecutar el entry del YAML mutado (sin --mandatory), el checker devuelve rc 0 (no aplica),
    demostrando que el mutante pone rojo el test que exige rc 1.
    """
    yaml_copy = tmp_path / ".pre-commit-config.yaml"

    config_file = MOTOR_ROOT / ".pre-commit-config.yaml"
    content = config_file.read_text(encoding="utf-8")

    mutated_content = content.replace(
        "entry: uv run python scripts/check_process_decision_search.py --mandatory",
        "entry: uv run python scripts/check_process_decision_search.py",
    )
    assert mutated_content != content, "La mutacion debe modificar el entry"
    yaml_copy.write_text(mutated_content, encoding="utf-8")

    with open(yaml_copy, encoding="utf-8") as f:
        mutated_cfg = yaml.safe_load(f)

    mutated_entry = None
    for repo in mutated_cfg.get("repos", []):
        for hook in repo.get("hooks", []):
            if hook.get("id") == "check-primary-source-mandatory":
                mutated_entry = hook.get("entry")
                break

    assert mutated_entry is not None
    assert "--mandatory" not in mutated_entry

    cmd_parts = mutated_entry.split()
    script_idx = -1
    for i, p in enumerate(cmd_parts):
        if p.endswith("check_process_decision_search.py"):
            script_idx = i
            break
    mutated_args = [
        sys.executable,
        str(MOTOR_ROOT / cmd_parts[script_idx]),
        *cmd_parts[script_idx + 1 :],
    ]

    fixture = tmp_path / "sin_recibo.md"
    fixture.write_text("Texto plano sin marcador ni recibo.\n", encoding="utf-8")

    r_mutated = subprocess.run(
        [*mutated_args, str(fixture)],
        capture_output=True,
        text=True,
        cwd=str(MOTOR_ROOT),
    )

    # Con el entry mutado (sin --mandatory), devuelve 0 (no aplica) en lugar de 1
    # Esto confirma que el test que asume r.returncode == 1 quedaria en ROJO
    assert r_mutated.returncode == 0
    assert "no declara DECISION DE PROCESO: (no aplica)" in r_mutated.stdout


def test_motor_scope_resolves_link_and_explicit_motor_dir(tmp_path):
    motor, _revision = _init_motor(tmp_path)
    destination = tmp_path / "destination"
    (destination / ".agent" / "config").mkdir(parents=True)
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"motor_root": "' + str(motor).replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    text = _motor_receipt("WOT-2026-231t")

    linked = _run_scoped(tmp_path, text, "--base-dir", str(destination))
    direct = _run_scoped(tmp_path, text, "--base-dir", str(motor))
    wrong = _run_scoped(
        tmp_path, text, "--base-dir", str(destination), "--motor-dir", str(destination)
    )
    forced_ok = _run_scoped(
        tmp_path, text, "--base-dir", str(destination), "--motor-dir", str(motor)
    )

    assert linked.returncode == 0
    assert direct.returncode == 0
    assert wrong.returncode == 1
    # Direccion positiva de la rama motor_dir (revision 2): rc 0 midiendo el motor.
    assert forced_ok.returncode == 0
    assert "declara recibo valido" in forced_ok.stdout
    assert (
        "esta vacia (0 ficheros encontrados)" in wrong.stderr
        or "no existe" in wrong.stderr
    )


def _231u_move_line(motor: Path) -> str:
    """Create motor commit B with the cited line moved down.

    Before: ``motor`` is the repository returned by ``_init_motor`` at A.
    During: rewrites the evidence file and commits the changed content.
    After: returns the full SHA of commit B.
    """
    source = motor / "motor_src" / "evidencia.md"
    source.write_text("linea nueva\nlinea uno\n", encoding="utf-8")
    subprocess.run(["git", "add", "motor_src/evidencia.md"], cwd=motor, check=True)
    subprocess.run(
        ["git", "commit", "-m", "mover evidencia"],
        cwd=motor,
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=motor, text=True
    ).strip()


def _231u_pending_commit(motor: Path, base_sha: str) -> str:
    """Create a motor commit on a branch that is not integrated into main.

    Before: ``motor`` has branch ``main`` and ``base_sha`` is an existing commit.
    During: commits ``otro.md`` on branch ``pendiente`` and returns to main.
    After: returns the full SHA of the unintegrated commit.
    """
    subprocess.run(
        ["git", "switch", "-c", "pendiente", base_sha],
        cwd=motor,
        check=True,
        capture_output=True,
    )
    (motor / "otro.md").write_text("pendiente\n", encoding="utf-8")
    subprocess.run(["git", "add", "otro.md"], cwd=motor, check=True)
    subprocess.run(
        ["git", "commit", "-m", "commit pendiente"],
        cwd=motor,
        check=True,
        capture_output=True,
    )
    pending = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=motor, text=True
    ).strip()
    subprocess.run(
        ["git", "switch", "main"], cwd=motor, check=True, capture_output=True
    )
    return pending


def _231u_with_revision(text: str, sha: str) -> str:
    """Insert a quoted motor revision immediately after the receipt marker.

    Before: ``text`` contains one ``PRIMARY_SOURCE_CHECK:`` marker.
    During: inserts the complete SHA as the first indented receipt field.
    After: returns the receipt text with ``revision_motor`` present.
    """
    return text.replace(
        "PRIMARY_SOURCE_CHECK:\n",
        f"PRIMARY_SOURCE_CHECK:\n  revision_motor: '{sha}'\n",
        1,
    )


def _231u_linked_destination(tmp_path: Path, motor: Path) -> Path:
    """Create a destination whose motor link points to ``motor``.

    Before: ``motor`` is an initialized temporary Git repository.
    During: writes the destination link using JSON serialization.
    After: returns the destination path.
    """
    destination = tmp_path / "destino"
    config = destination / ".agent" / "config"
    config.mkdir(parents=True)
    payload = json.dumps({"motor_root": str(motor)})
    (config / "motor_destination_link.json").write_text(
        payload + "\n", encoding="utf-8"
    )
    return destination


def test_231u_u01_moved_line_with_revision_is_conforming(tmp_path: Path) -> None:
    """Before A is measured; during B moves the cited line; after A remains valid."""
    motor, revision_a = _init_motor(tmp_path)
    _231u_move_line(motor)
    destination = _231u_linked_destination(tmp_path, motor)
    text = _motor_receipt("WOT-2026-231u")

    assert guard.check_artifact(text, base_dir=destination) is not None
    assert (
        guard.check_artifact(
            _231u_with_revision(text, revision_a), base_dir=destination
        )
        is None
    )


def test_231u_u02_grown_root_with_revision_is_conforming(tmp_path: Path) -> None:
    """Before A has one file; during B grows the root; after A still measures one."""
    motor, revision_a = _init_motor(tmp_path)
    _231u_move_line(motor)
    (motor / "motor_src" / "otro.md").write_text("otro\n", encoding="utf-8")
    subprocess.run(["git", "add", "motor_src/otro.md"], cwd=motor, check=True)
    subprocess.run(
        ["git", "commit", "-m", "crecer raiz"],
        cwd=motor,
        check=True,
        capture_output=True,
    )
    destination = _231u_linked_destination(tmp_path, motor)
    text = _motor_receipt("WOT-2026-231u")

    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert "no coincide con el medido" in defect
    assert (
        guard.check_artifact(
            _231u_with_revision(text, revision_a), base_dir=destination
        )
        is None
    )


def test_231u_u03_false_citation_at_revision_is_red(tmp_path: Path) -> None:
    """Before A is fixed; during the cited text is false; after validation is red."""
    motor, revision_a = _init_motor(tmp_path)
    destination = _231u_linked_destination(tmp_path, motor)
    text = _motor_receipt("WOT-2026-231u").replace(
        'texto: "linea uno"', 'texto: "no esta en ningun sitio"'
    )

    defect = guard.check_artifact(
        _231u_with_revision(text, revision_a), base_dir=destination
    )
    assert defect is not None
    assert "no contiene el texto citado" in defect


def test_231u_u04_false_count_at_revision_is_red(tmp_path: Path) -> None:
    """Before A has one file; during B adds one; after A rejects the false count."""
    motor, revision_a = _init_motor(tmp_path)
    _231u_move_line(motor)
    (motor / "motor_src" / "otro.md").write_text("otro\n", encoding="utf-8")
    subprocess.run(["git", "add", "motor_src/otro.md"], cwd=motor, check=True)
    subprocess.run(
        ["git", "commit", "-m", "crecer raiz"],
        cwd=motor,
        check=True,
        capture_output=True,
    )
    destination = _231u_linked_destination(tmp_path, motor)
    text = (
        _motor_receipt("WOT-2026-231u")
        .replace("motor_src: 1", "motor_src: 2")
        .replace("conteo_total: 1", "conteo_total: 2")
    )

    defect = guard.check_artifact(
        _231u_with_revision(text, revision_a), base_dir=destination
    )
    assert defect is not None
    assert "no coincide con el medido" in defect


def test_231u_u05_unintegrated_sha_is_red(tmp_path: Path) -> None:
    """Before A is main; during a pending branch is made; after ancestry is red."""
    motor, revision_a = _init_motor(tmp_path)
    pending = _231u_pending_commit(motor, revision_a)
    destination = _231u_linked_destination(tmp_path, motor)
    text = _231u_with_revision(_motor_receipt("WOT-2026-231u"), pending)

    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert "no es ancestro" in defect
    assert str(motor.resolve()) in defect


def test_231u_u06_unknown_sha_is_red(tmp_path: Path) -> None:
    """Before the motor exists; during an unknown SHA is declared; after it is red."""
    motor, _revision_a = _init_motor(tmp_path)
    destination = _231u_linked_destination(tmp_path, motor)
    unknown = "0" * 39 + "1"
    text = _231u_with_revision(_motor_receipt("WOT-2026-231u"), unknown)

    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert "no existe en el motor" in defect
    assert str(motor.resolve()) in defect


@pytest.mark.parametrize(
    "revision_field", ["'{short}'", "1234567890123456789012345678901234567890"]
)
def test_231u_u07_malformed_revision_is_red(
    tmp_path: Path, revision_field: str
) -> None:
    """Before the receipt is valid; during its revision form is bad; after it is red."""
    motor, revision_a = _init_motor(tmp_path)
    destination = _231u_linked_destination(tmp_path, motor)
    field = revision_field.format(short=revision_a[:12])
    text = _motor_receipt("WOT-2026-231u").replace(
        "PRIMARY_SOURCE_CHECK:\n",
        f"PRIMARY_SOURCE_CHECK:\n  revision_motor: {field}\n",
        1,
    )

    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert "sha completo de 40 caracteres" in defect


@pytest.mark.parametrize("case", ["moved", "absent"])
def test_231u_u14_red_says_where_the_text_is(tmp_path: Path, case: str) -> None:
    """Before the receipt is checked; during its text is moved or absent; after the red explains why."""
    motor, _revision_a = _init_motor(tmp_path)
    destination = _231u_linked_destination(tmp_path, motor)
    if case == "moved":
        source = motor / "motor_src" / "evidencia.md"
        source.write_text(
            "linea nueva\nlinea uno\nlinea uno\nlinea uno\nlinea uno\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "motor_src/evidencia.md"], cwd=motor, check=True)
        subprocess.run(
            ["git", "commit", "-m", "repetir linea"],
            cwd=motor,
            check=True,
            capture_output=True,
        )
        text = _motor_receipt("WOT-2026-231u")
        expected = "el texto esta en la linea 2, 3, 4"
    else:
        text = _motor_receipt("WOT-2026-231u").replace(
            'texto: "linea uno"', 'texto: "no esta en ningun sitio"'
        )
        expected = "el texto no aparece en el fichero"

    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert defect.endswith(expected)


@pytest.mark.parametrize("route", ["link", "motor_dir", "base_dir"])
def test_231u_u19_three_cli_paths_honor_revision(tmp_path: Path, route: str) -> None:
    """Before B is current; during each CLI route is selected; after A passes and pending fails."""
    motor, revision_a = _init_motor(tmp_path)
    _231u_move_line(motor)
    pending = _231u_pending_commit(motor, revision_a)
    destination = _231u_linked_destination(tmp_path, motor)
    empty = tmp_path / "empty"
    empty.mkdir()
    if route == "link":
        args = ("--base-dir", str(destination))
    elif route == "motor_dir":
        args = ("--base-dir", str(empty), "--motor-dir", str(motor))
    else:
        args = ("--base-dir", str(motor))

    good = _run_scoped(
        tmp_path,
        _231u_with_revision(_motor_receipt("WOT-2026-231u"), revision_a),
        *args,
    )
    bad = _run_scoped(
        tmp_path,
        _231u_with_revision(_motor_receipt("WOT-2026-231u"), pending),
        *args,
    )

    assert good.returncode == 0
    assert bad.returncode == 1
    assert "no es ancestro" in bad.stderr


def test_motor_scope_without_link_fails_closed(tmp_path):
    destination = tmp_path / "destination"
    destination.mkdir()
    result = _run_scoped(
        tmp_path, _motor_receipt("WOT-2026-231t"), "--base-dir", str(destination)
    )

    assert result.returncode == 1
    assert "no se pudo resolver el motor" in result.stderr
    assert "delivery_authority=repo_motor" in result.stderr


def _init_destino_agents(tmp_path: Path, name: str) -> Path:
    """Destino git cuyo AGENTS.md contiene la linea que citan los recibos."""
    destino = tmp_path / name
    destino.mkdir()
    (destino / "AGENTS.md").write_text(
        "# AGENTS.md - Instrucciones transversales\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=destino, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=destino, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=destino, check=True)
    subprocess.run(["git", "add", "AGENTS.md"], cwd=destino, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base"],
        cwd=destino,
        check=True,
        capture_output=True,
    )
    return destino


def test_motor_scope_cli_destination_with_link_and_roots_fails_closed(tmp_path):
    """m-02 (superficie CLI): --base-dir explicito sobre un destino que DECLARA
    link (aunque roto) con las raices presentes NO mide el destino.

    Hueco de "invariante condicional" cazado por la revision 2: el fallback
    antiguo media el destino y devolvia rc 0 con un recibo repo_motor cuyas
    raices (AGENTS.md) existian en ambos repos.
    """
    destination = _init_destino_agents(tmp_path, "destination")
    # Destino DECLARA link pero esta roto (sin motor_root): resolve -> None.
    (destination / ".agent" / "config").mkdir(parents=True)
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"ticket_prefix": "WOT"}\n', encoding="utf-8"
    )
    text = (
        _motor_receipt("WOT-2026-231t")
        .replace("motor_src: 1", "AGENTS.md: 1")
        .replace("motor_src/evidencia.md", "AGENTS.md")
        .replace(
            'texto: "linea uno"',
            'texto: "# AGENTS.md - Instrucciones transversales"',
        )
    )

    result = _run_scoped(tmp_path, text, "--base-dir", str(destination))

    assert result.returncode == 1
    assert "no se pudo resolver el motor" in result.stderr


def test_legacy_receipt_works_if_scope_gate_missing(tmp_path, monkeypatch):
    """m-03: sin scope_gate y sin delivery_authority el recibo legacy sigue
    midiendose en base_dir (default repo_destino); no se degrada a fail-closed.

    Cubre la otra rama de _read_delivery_authority cuando el resolvedor no
    importa (la rama con mencion de la clave ya la cubre el test de fail-closed).
    """
    destination = _init_destino_agents(tmp_path, "destination")
    legacy = (
        "PRIMARY_SOURCE_CHECK:\n"
        "  estado: TIPIFICADA-FORMA\n"
        "  semantica_certificada: false\n"
        "  comando: git ls-tree\n"
        "  cwd: .\n"
        "  root: .\n"
        "  fecha: 2026-12-06\n"
        "  rc: 0\n"
        "  universo:\n"
        "    AGENTS.md: 1\n"
        "  conteo_total: 1\n"
        "  citas:\n"
        "    - ruta: AGENTS.md\n"
        "      linea: 1\n"
        '      texto: "# AGENTS.md - Instrucciones transversales"\n'
    )
    assert guard.check_artifact(legacy, base_dir=destination) is None

    monkeypatch.setitem(sys.modules, "scope_gate", None)
    assert guard.check_artifact(legacy, base_dir=destination) is None


def test_repo_destino_ignores_motor_link(tmp_path):
    destination = tmp_path / "destination"
    (destination / ".agent" / "config").mkdir(parents=True)
    source = destination / "src" / "a.md"
    source.parent.mkdir()
    source.write_text("hola\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=destination, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=destination, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=destination, check=True)
    subprocess.run(["git", "add", "src/a.md"], cwd=destination, check=True)
    subprocess.run(
        ["git", "commit", "-m", "source"],
        cwd=destination,
        check=True,
        capture_output=True,
    )
    motor = tmp_path / "empty-motor"
    motor.mkdir()
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"motor_root": "' + str(motor).replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    text = (
        _motor_receipt("WOT-2026-231t")
        .replace("delivery_authority: repo_motor", "delivery_authority: repo_destino")
        .replace("motor_src: 1", "src: 1")
        .replace("motor_src/evidencia.md", "src/a.md")
        .replace('texto: "linea uno"', 'texto: "hola"')
    )

    result = _run_scoped(tmp_path, text, "--base-dir", str(destination))

    assert result.returncode == 0


def test_motor_scope_mutation_detects_both_revision_directions(tmp_path, monkeypatch):
    motor, _revision = _init_motor(tmp_path)
    destination = tmp_path / "destination"
    (destination / ".agent" / "config").mkdir(parents=True)
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"motor_root": "' + str(motor).replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    text = _motor_receipt("WOT-2026-231t")

    assert guard.check_artifact(text, base_dir=destination) is None
    assert (
        guard.check_artifact(
            text, base_dir=destination, revision="destination-revision"
        )
        is None
    )
    monkeypatch.setattr(guard, "_read_delivery_authority", lambda _text: "repo_destino")
    assert guard.check_artifact(text, base_dir=destination) is not None
    assert (
        guard.check_artifact(
            text, base_dir=destination, revision="destination-revision"
        )
        is not None
    )
    # Verde tras restaurar: deshacer el mutante devuelve el control positivo.
    monkeypatch.undo()
    assert guard.check_artifact(text, base_dir=destination) is None
    assert (
        guard.check_artifact(
            text, base_dir=destination, revision="destination-revision"
        )
        is None
    )


def test_motor_scope_mutation_forces_measurement_root_literal(tmp_path, monkeypatch):
    """m-05 (literal): forzar measurement_root=base_dir DENTRO de la rama
    repo_motor invierte el control positivo de m-01; restaurar vuelve a verde.

    A diferencia del mutante de autoridad (que desvia a la rama legacy), este
    parchea el resolvedor de alcance, que es el punto exacto donde
    measurement_root se decide en la rama repo_motor.
    """
    motor, _revision = _init_motor(tmp_path)
    destination = tmp_path / "destination"
    (destination / ".agent" / "config").mkdir(parents=True)
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"motor_root": "' + str(motor).replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    text = _motor_receipt("WOT-2026-231t")

    assert guard.check_artifact(text, base_dir=destination) is None

    monkeypatch.setattr(
        guard,
        "_resolve_measurement_scope",
        lambda text_, receipt_, base_dir_, motor_dir_, revision_, **kw: (
            base_dir_,
            revision_,
            None,
        ),
    )
    assert guard.check_artifact(text, base_dir=destination) is not None

    monkeypatch.undo()
    assert guard.check_artifact(text, base_dir=destination) is None


def test_authority_unknown_fails_closed_if_scope_gate_missing(tmp_path, monkeypatch):
    """Fail-closed: si scope_gate no es importable y el texto menciona
    delivery_authority, no se determina la autoridad y NO se mide el destino."""
    motor, _revision = _init_motor(tmp_path)
    destination = tmp_path / "destination"
    (destination / ".agent" / "config").mkdir(parents=True)
    (destination / ".agent" / "config" / "motor_destination_link.json").write_text(
        '{"motor_root": "' + str(motor).replace("\\", "\\\\") + '"}\n',
        encoding="utf-8",
    )
    text = _motor_receipt("WOT-2026-231t")

    assert guard.check_artifact(text, base_dir=destination) is None

    monkeypatch.setitem(sys.modules, "scope_gate", None)
    defect = guard.check_artifact(text, base_dir=destination)
    assert defect is not None
    assert "scope_gate no importable" in defect
