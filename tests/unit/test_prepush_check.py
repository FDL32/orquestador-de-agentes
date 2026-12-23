"""WOT-2026-047i: `run_ruff_format_check` no materializa .venv/uv.lock en el arbol auditado.

WOT-2026-070m: `run_agent_controller_validate` anade `--no-heal` a la
invocacion de `agent_controller --validate` para que el preflight sea
READ-ONLY (evita que --validate sane el STATE.md del workspace auditado).

Cobertura del DoD BINARIO del ticket (047i):
  (a) MUTACION: sin --isolated -> .venv/ y uv.lock SI se crean (test de regresion)
  (b) con --isolated -> .venv/ y uv.lock NO se crean (test de regresion positivo)
  (c) CONTROL NEGATIVO: codigo mal formateado sigue dando passed=False
  (d) OPT-OUT: [tool.motor] format-check = false sigue funcionando

Cobertura del DoD BINARIO del ticket (070m):
  (a) REAL PATH: --no-heal -> STATE.md NO se reescribe bajo drift real (prepush)
  (b) CONTROL NEGATIVO: sin --no-heal, STATE.md SI se reescribe (anti-vacuidad)
  (c) CMD: el cmd de run_agent_controller_validate lleva --no-heal (mutacion muerde)

Nota (Manager review WOT-2026-047i, 2026-09-19): (a) y (c) se reescribieron
para ejecutar `uv run`/`ruff` REAL en vez de mockear el resultado -- las
versiones originales fabricaban el efecto esperado con un mock en vez de
demostrarlo, y (a) en particular pasaba igual con o sin el fix real
(mutation-verify del Manager: worktree en el commit pre-fix, mismo test,
exit_code=0 -- falso verde). Verificado tras la correccion: mutation-verify
sin_fix exit_code=1, con_fix exit_code=0.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import prepush_check as pc_module  # noqa: E402
from prepush_check import (  # noqa: E402
    CheckResult,
    run_agent_controller_validate,
    run_arranque_budget_check,
    run_ruff_check,
    run_ruff_format_check,
)


# ------------------------------------------------------------------ helpers
def _make_minimal_project(root: Path) -> Path:
    """Crea un proyecto minimo con pyproject.toml y un fichero Python."""
    (root / "pyproject.toml").write_text(
        '[project]\nname = "test"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    return root


def _make_unformatted_project(root: Path) -> Path:
    """Crea un proyecto con codigo NO formateado (x=1 sin espacios)."""
    _make_minimal_project(root)
    (root / "main.py").write_text("x=1\n", encoding="utf-8")
    return root


def _make_formatted_project(root: Path) -> Path:
    """Crea un proyecto con codigo YA formateado (x = 1 con espacios)."""
    _make_minimal_project(root)
    (root / "main.py").write_text("x = 1\n", encoding="utf-8")
    return root


def _make_optout_project(root: Path) -> Path:
    """Crea un proyecto con [tool.motor] format-check = false."""
    (root / "pyproject.toml").write_text(
        '[project]\nname = "test"\nversion = "0.1.0"\n'
        "\n[tool.motor]\nformat-check = false\n",
        encoding="utf-8",
    )
    (root / "main.py").write_text("x=1\n", encoding="utf-8")
    return root


# ---------------------------------------------------------- (b) REGRESION POS
def test_no_venv_or_lock_with_isolation(tmp_path):
    """(b) DoD-1: con --isolated, NO se crean .venv/ ni uv.lock en tmp_path.

    Este es el criterio principal del ticket: el preflight NO materializa
    .venv/ ni uv.lock en el project_root auditado tras ejecutar
    run_ruff_format_check.

    MUTACION QUE LO MATA: retirar --isolated del cmd -> el test cae porque
    aparecen .venv/ y uv.lock en tmp_path.
    """
    _make_minimal_project(tmp_path)

    result = run_ruff_format_check(tmp_path)

    assert ".venv" not in result.output or result.passed is True
    files = set(f for f in tmp_path.iterdir() if f.is_dir() or f.is_file())
    file_names = {f.name for f in files}
    assert ".venv" not in file_names, (
        f".venv fue creado en el arbol auditado: {file_names}"
    )
    assert "uv.lock" not in file_names, (
        f"uv.lock fue creado en el arbol auditado: {file_names}"
    )


# ---------------------------------------------------------- (a) REGRESION MUTATION
def test_venv_and_lock_created_without_isolation(tmp_path):
    """(a) DoD-2 (mutation): sin --isolated -> .venv/ y uv.lock SI se crean.

    Ejecuta `uv run` REAL (sin mock de subprocess) reproduciendo literalmente
    el cmd PRE-fix (`uv run ruff format --check .`, sin `--isolated`), para
    demostrar la premisa del ticket con evidencia real, no fabricada.

    MUTACION QUE LO VERIFICA (Manager review WOT-2026-047i, revision del test
    original que mockeaba run_subprocess_check y pasaba con o sin el fix):
    corrido contra el codigo pre-fix (worktree en 6684d1d) -> este test PASA
    (los artefactos SI aparecen, confirmando la premisa); corrido contra el
    codigo con fix -> vease test_no_venv_or_lock_with_isolation, que es el que
    prueba la AUSENCIA con el cmd real ya parcheado.
    """
    _make_minimal_project(tmp_path)

    # cmd PRE-fix literal (antes de anadir --isolated), ejecutado tal cual
    # ejecutaria uv en la maquina real: sin mocks.
    subprocess.run(
        ["uv", "run", "ruff", "format", "--check", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    file_names = {f.name for f in tmp_path.iterdir()}
    assert ".venv" in file_names, (
        f"sin --isolated, uv run DEBE materializar .venv en el arbol auditado: {file_names}"
    )
    assert "uv.lock" in file_names, (
        f"sin --isolated, uv run DEBE materializar uv.lock en el arbol auditado: {file_names}"
    )


# ---------------------------------------------------------- (c) CONTROL NEGATIVO
def test_unformatted_code_still_blocks(tmp_path):
    """(c) DoD-3 (control negativo): codigo mal formateado sigue dando passed=False.

    El check sigue siendo BLOQUEANTE: un project_root con codigo no formateado
    devuelve passed=False, incluso con --isolated (de uv).

    CAUSA RAIZ REAL investigada (Manager review WOT-2026-047i, 2026-09-19; el
    test original mockeaba subprocess.run completo alegando que "ruff no
    encuentra archivos en tmp_path" sin diagnosticar por que): el `tmp_path`
    de ESTA suite vive bajo `tests/sandbox/test_runtime/...`
    (ProjectTmpPathFactory, ver tests/conftest.py), y `pyproject.toml:35`
    excluye `tests/sandbox/` de ruff. Cuando `ruff` corre SIN su propio
    `--isolated` (config), hereda esa exclusion ascendente del
    `pyproject.toml` REAL del motor por mas que `cwd` sea el tmp_path
    sintetico, y no ve ningun fichero -- artefacto del ENTORNO DE TEST, no
    del comportamiento de produccion (donde `project_root` nunca vive bajo
    `tests/sandbox/`). Verificado con `uv run --isolated ... --verbose`: uv
    SI resuelve tmp_path como proyecto correcto; el hueco es la herencia de
    config de ruff.

    Mock LEGITIMO (envuelve la funcion real, no fabrica el resultado): se
    intercepta `run_subprocess_check` solo para inyectar el `--isolated` de
    RUFF (neutraliza el artefacto de entorno) y delega en la implementacion
    REAL, que ejecuta `subprocess.run` de verdad. El resultado que llega al
    assert es la salida genuina de ruff sobre codigo sin formatear, no un
    valor inventado.
    """
    _make_unformatted_project(tmp_path)

    real_run_subprocess_check = pc_module.run_subprocess_check

    def _inject_ruff_isolated(cmd, name, project_root, capture_output=True):
        patched_cmd = list(cmd)
        if "ruff" in patched_cmd:
            idx = patched_cmd.index("ruff")
            patched_cmd.insert(idx + 1, "--isolated")
        return real_run_subprocess_check(
            patched_cmd, name, project_root, capture_output
        )

    with patch.object(
        pc_module, "run_subprocess_check", side_effect=_inject_ruff_isolated
    ):
        result = run_ruff_format_check(tmp_path)

    assert result.passed is False, (
        f"codigo sin formatear debe fallar el check, no pasar: {result.output}"
    )
    assert result.is_blocking is True, "el check de formato debe ser bloqueante"
    assert "Ruff Format Check" in result.name


def test_formatted_code_passes(tmp_path):
    """(c-bis) Control negativo inverso: codigo YA formateado pasa (rc=0).

    Verifica que el aislamiento no rompe la deteccion de codigo correcto.
    """
    _make_formatted_project(tmp_path)

    result = run_ruff_format_check(tmp_path)

    assert result.passed is True, (
        f"codigo formateado debe pasar el check: {result.output}"
    )
    assert result.is_blocking is True


# ---------------------------------------------------------- (d) OPT-OUT
def test_optout_skips_format_check(tmp_path):
    """(d) [tool.motor] format-check = false -> SKIP, no ejecuta ruff.

    Verifica que el mecanismo de opt-out sigue funcionando tras el fix.
    """
    _make_optout_project(tmp_path)

    result = run_ruff_format_check(tmp_path)

    assert result.passed is True, f"opt-out debe dar SKIP, no fallo: {result.output}"
    assert result.skipped is True, (
        "opt-out debe marcar skipped=True para distinguirlo de un gate cumplido"
    )
    assert "SKIP" in result.output
    assert "format-check" in result.output.lower()
    # Con opt-out, NO se invoca uv run -> no se crean artefactos
    file_names = {f.name for f in tmp_path.iterdir()}
    assert ".venv" not in file_names
    assert "uv.lock" not in file_names


# ---------------------------------------------------------- (e) CMD VERIFICATION
def test_cmd_contains_isolated_flag(tmp_path):
    """(e) Verificar que el cmd pasado a run_subprocess_check incluye --isolated.

    Mock LEGITIMO: solo intercepta run_subprocess_check para CAPTURAR el cmd
    que run_ruff_format_check construye, sin fabricar ningun resultado ni
    artefacto -- no ejecuta el subproceso real (por velocidad), pero tampoco
    simula su efecto. La verificacion es sobre el ARGUMENTO construido, no
    sobre el comportamiento del proceso.

    Mutation: si se retira --isolated del cmd, este test cae.
    """
    from prepush_check import CheckResult

    _make_minimal_project(tmp_path)

    captured_cmd: list[str] = []

    def _capture_run(cmd, name, project_root, capture_output=True):  # type: ignore[no-untyped-def]
        captured_cmd.extend(cmd)
        return CheckResult(name=name, passed=True, output="", is_blocking=True)

    with patch.object(pc_module, "run_subprocess_check", side_effect=_capture_run):
        run_ruff_format_check(tmp_path)

    assert "--isolated" in captured_cmd, (
        f"--isolated debe estar en el cmd, salio: {captured_cmd}"
    )
    assert "uv" in captured_cmd
    assert "ruff" in captured_cmd
    assert "format" in captured_cmd
    assert "--check" in captured_cmd


# ============================================================================
# WOT-2026-047i: mismo aislamiento para `run_ruff_check` (residuo del preflight).
#
# `run_ruff_format_check` ya fue aislado (bloque de arriba). `run_ruff_check`
# seguia invocando `uv run ruff check .` con cwd=project_root, materializando
# .venv/ y uv.lock en el arbol que el preflight audita justo antes de que
# `run_pytest_safe` prefiera ese venv vacio -> falsos rojos de import. Ademas se
# demuestra (D3) que el gate de higiene sigue siendo valido frente a los dos
# gates `uv run` del preflight, por igualdad de snapshot sobre los gates 1-3.
# ============================================================================


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Snapshot determinista del arbol, EXCLUYENDO `.git/`.

    Se excluye `.git/` a proposito: `run_delivery_hygiene_check` ejecuta
    `git status --porcelain`, que puede tocar el index del repo del fixture y
    volveria `A != B` de forma flaky sin que ningun gate haya escrito en el
    arbol auditado (WOT-2026-047i, correccion MI2). Para cada ruta relativa se
    guarda `<dir>` si es directorio o el sha256 de sus bytes si es fichero.
    """
    snapshot: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts:
            continue
        key = rel.as_posix()
        if path.is_dir():
            snapshot[key] = "<dir>"
        elif path.is_file():
            snapshot[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Ejecuta git en `root` con identidad INLINE (nunca la global/del motor)."""
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def _make_d3_fixture(root: Path) -> Path:
    """Fixture de D3: proyecto minimo + `.git` propio + config de pre-commit.

    `.pre-commit-config.yaml` MINIMO PERO PARSEABLE: `repos: []` haria que
    `load_pre_commit_config` devuelva None y la higiene retornase 1 SIN medir
    nada (falso verde). `smoke` queda FUERA de `MUTATING_HOOKS` y de
    `formatting_hooks`, asi que la higiene mide de verdad y pasa.
    """
    _make_formatted_project(root)
    (root / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n      - id: smoke\n",
        encoding="utf-8",
    )
    _git(root, "init")
    _git(
        root,
        "-c",
        "user.email=fixture@test",
        "-c",
        "user.name=fixture",
        "add",
        "-A",
    )
    _git(
        root,
        "-c",
        "user.email=fixture@test",
        "-c",
        "user.name=fixture",
        "commit",
        "-m",
        "fixture",
    )
    return root


# ------------------------------------------------- D2a REGRESION POSITIVA ruff check
def test_ruff_check_no_venv_or_lock_with_isolation(tmp_path):
    """(D2a) Con `--isolated`, `run_ruff_check` NO crea .venv/ ni uv.lock.

    Criterio principal del ticket: el preflight no materializa esos artefactos
    en el project_root que audita. MUTACION que lo mata: retirar `--isolated`
    del cmd de `run_ruff_check` -> aparecen .venv/ y uv.lock en tmp_path.
    """
    _make_formatted_project(tmp_path)

    run_ruff_check(tmp_path)

    file_names = {f.name for f in tmp_path.iterdir()}
    assert ".venv" not in file_names, (
        f".venv fue creado en el arbol auditado: {file_names}"
    )
    assert "uv.lock" not in file_names, (
        f"uv.lock fue creado en el arbol auditado: {file_names}"
    )


# --------------------------------------------- D2b MUTATION (cmd PRE-fix real)
def test_ruff_check_creates_venv_and_lock_without_isolation(tmp_path):
    """(D2b, MUTACION real) sin `--isolated` -> .venv/ y uv.lock SI se crean.

    Ejecuta `uv run ruff check .` REAL (sin mocks), reproduciendo literalmente
    el cmd PRE-fix, para demostrar la premisa del ticket con evidencia real:
    el cmd sin `--isolated` materializa los artefactos en el arbol auditado.
    """
    _make_formatted_project(tmp_path)

    subprocess.run(
        ["uv", "run", "ruff", "check", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    file_names = {f.name for f in tmp_path.iterdir()}
    assert ".venv" in file_names, (
        f"sin --isolated, uv run DEBE materializar .venv en el arbol auditado: {file_names}"
    )
    assert "uv.lock" in file_names, (
        f"sin --isolated, uv run DEBE materializar uv.lock en el arbol auditado: {file_names}"
    )


# ------------------------------------------------------- D2c CMD VERIFICATION
def test_ruff_check_cmd_contains_isolated_after_run(tmp_path):
    """(D2c) El cmd de `run_ruff_check` lleva `--isolated` justo tras `run`.

    Mock LEGITIMO: solo intercepta `run_subprocess_check` para CAPTURAR el cmd
    construido, sin fabricar resultado ni artefacto. Asevera la posicion exacta
    del flag (inmediatamente despues de `run`) y que se conservan el target `.`
    y `_ruff_exclude_args()`. MUTACION: retirar `--isolated` -> cae.
    """
    from prepush_check import CheckResult

    _make_formatted_project(tmp_path)

    captured_cmd: list[str] = []

    def _capture_run(cmd, name, project_root, capture_output=True):  # type: ignore[no-untyped-def]
        captured_cmd.extend(cmd)
        return CheckResult(name=name, passed=True, output="", is_blocking=True)

    with patch.object(pc_module, "run_subprocess_check", side_effect=_capture_run):
        run_ruff_check(tmp_path)

    assert "--isolated" in captured_cmd, (
        f"--isolated debe estar en el cmd, salio: {captured_cmd}"
    )
    assert captured_cmd.index("--isolated") == captured_cmd.index("run") + 1, (
        f"--isolated debe ir inmediatamente tras 'run', salio: {captured_cmd}"
    )
    assert "." in captured_cmd, f"el target '.' debe conservarse: {captured_cmd}"
    assert "--extend-exclude" in captured_cmd, (
        f"_ruff_exclude_args() debe conservarse: {captured_cmd}"
    )


# ------------------------------------------------------ D2d CONTROL NEGATIVO
def test_ruff_check_behavior_preserved(tmp_path):
    """(D2d) Control negativo: un rc!=0 sigue dando passed=False y bloqueante.

    El aislamiento no cambia el comportamiento observable del check. Se usa el
    mismo patron de mock que `TestRuffCheck` (Read/inspect only).
    """
    _make_formatted_project(tmp_path)

    mock_result = subprocess.CompletedProcess(
        args=["ruff", "check", "."],
        returncode=1,
        stdout="E501 Line too long\n",
        stderr="",
    )

    with patch("subprocess.run", return_value=mock_result):
        result = run_ruff_check(tmp_path)

    assert result.name == "Ruff Check"
    assert result.passed is False
    assert result.is_blocking is True
    assert "E501" in result.output


# ------------------------------------------ D3 HIGIENE VALIDA PARA EL ARBOL FINAL
def test_delivery_hygiene_holds_for_final_tree_after_ruff_checks(tmp_path):
    """(D3, alcance acotado a gates 1-3) La higiene sigue valida tras los `uv run`.

    `Delivery Hygiene Check` corre en posicion 1; con el fix, los DOS unicos
    invocadores de `uv` del preflight (gates 2-3) pasan a ser read-only, asi que
    el arbol que la higiene midio no cambia. Se demuestra por IGUALDAD DE
    SNAPSHOT (excluyendo `.git/`) antes y despues de invocar ambos gates.

    NO se extiende al gate 4 (`run_agent_controller_validate`), escritor
    condicional CONOCIDO fuera de alcance (TT-4).

    Artefacto de entorno NEUTRALIZADO (hallazgo 2026-10-08): el fixture cuelga
    de `tests/sandbox/` (bajo el arbol del motor), asi que `uv` DESCUBRE el
    `uv.toml` del motor por walk-up del parent, cuyo `cache-dir` es RELATIVO
    (`cache-dir = '.agent/runtime/uv-cache'`). uv lo resuelve contra `cwd`, de
    modo que AMBOS gates `uv run` (incluso el ya aislado `run_ruff_format_check`)
    escriben `.agent/runtime/uv-cache/` DENTRO del fixture con o sin el fix --
    una cache gitignored y fuera del alcance operativo (ver
    `prepush_check._ruff_exclude_args` y `encoding_guard.py`), no la
    contaminacion productiva (`.venv`/`uv.lock`) que el ticket persigue. Se
    redirige `UV_CACHE_DIR` a un directorio FUERA del snapshot durante las dos
    invocaciones (misma clase de neutralizacion de entorno que
    `test_unformatted_code_still_blocks`), para que el snapshot pueda seguir
    excluyendo EXACTAMENTE `.git/` como fija el contrato. Lo mismo con
    `RUFF_CACHE_DIR` (WOT-2026-069k): en el ensayo paralelo el fixture cuelga
    fuera del motor, ruff no hereda su raiz y crearia `.ruff_cache` dentro.

    MUTACION: retirar `--isolated` del cmd de `run_ruff_check` -> .venv/uv.lock
    aparecen DESPUES de que la higiene midio -> snapshot_b != snapshot_a -> cae.
    """
    _make_d3_fixture(tmp_path)

    assert pc_module.run_delivery_hygiene_check(tmp_path).passed is True, (
        "la higiene debe MEDIR y pasar; sin este assert el test podria quedar "
        "verde sin que la higiene hubiera medido nada (falso verde)"
    )

    ultima_cache = tmp_path.parent / f"{tmp_path.name}-uvcache"

    snapshot_a = _snapshot_tree(tmp_path)
    caches = {
        "UV_CACHE_DIR": str(ultima_cache),
        "RUFF_CACHE_DIR": str(tmp_path.parent / f"{tmp_path.name}-ruffcache"),
    }
    with patch.dict(os.environ, caches):
        pc_module.run_ruff_check(tmp_path)
        pc_module.run_ruff_format_check(tmp_path)
    snapshot_b = _snapshot_tree(tmp_path)

    assert snapshot_a == snapshot_b, (
        "los gates 2-3 (uv run) no deben mutar el arbol que la higiene (gate 1) "
        f"midio. Diff: {sorted(set(snapshot_b) ^ set(snapshot_a))}"
    )


# ============================================================================
# WOT-2026-056d: paridad de commits hermanos (par atomico motor+destino).
#
# DoD binario cubierto:
#   (a) declaracion legible por maquina -> `Sibling-Commit: <sha> [motor|destino]`
#   (b) closeout verifica paridad y FALLA si falta el hermano -> FAIL bloqueante
#   (c) MUTATION: publicar solo la mitad del motor -> ROJO citando el hermano
#   (d) CONTROL NEGATIVO: ticket de un repo NO dispara el check -> SKIP nombrado
# ============================================================================


def _make_repo_with_origin(root: Path) -> str:
    """Repo git propio con su origin BARE local y el commit base YA publicado.

    Hermetico: el remote es un bare dentro de tmp_path (nada de red). Devuelve
    el full sha de HEAD publicado. La barrera de vector git (CEM): el fixture
    tiene SU PROPIO `.git`, asi que `git -C root` jamas hace walk-up al repo
    real de la maquina.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "-c", "user.email=fixture@test", "-c", "user.name=fixture", "add", "-A")
    _git(
        root,
        "-c",
        "user.email=fixture@test",
        "-c",
        "user.name=fixture",
        "commit",
        "-m",
        "base",
    )
    remote = root.parent / f"{root.name}-origin.git"
    _git(root, "clone", "--bare", str(root), str(remote))
    _git(root, "remote", "add", "origin", str(remote))
    _git(
        root,
        "-c",
        "user.email=fixture@test",
        "-c",
        "user.name=fixture",
        "push",
        "-u",
        "origin",
        "main",
    )
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _commit_sibling(
    root: Path, subject: str, trailer: str | None = None, push: bool = False
) -> str:
    """Commit nuevo en `root`; con `trailer` literal como parrafo del mensaje."""
    n = len(list(root.glob("work*.txt")))
    (root / f"work{n}.txt").write_text(f"{subject}\n", encoding="utf-8")
    _git(root, "-c", "user.email=fixture@test", "-c", "user.name=fixture", "add", "-A")
    msgs = ["-m", subject]
    if trailer:
        msgs += ["-m", trailer]
    _git(
        root,
        "-c",
        "user.email=fixture@test",
        "-c",
        "user.name=fixture",
        "commit",
        *msgs,
    )
    sha = _git(root, "rev-parse", "HEAD").stdout.strip()
    if push:
        _git(root, "push", "origin", "main")
    return sha


# ------------------------------------------------- (c) MUTATION: mitad publicada
def test_sibling_parity_half_published_fails(tmp_path):
    """(c) Publicar solo la mitad del motor -> el gate FALLA citando el hermano.

    El par: commit M en motor (PUBLISHED, base empujado) y commit D en destino
    que declara `Sibling-Commit: <M> motor` sin empujar (UNPUBLISHED). Es la
    simulacion exacta del fallo medido en WOT-2026-054p (f953519/9a0db6a),
    declarado ahora por contenido.

    MUTACION que lo mata: retirar la rama `pub_decl != pub_sib` del check ->
    el veredicto pasa a verde y este test cae.
    """
    motor_sha = _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    dest_sha = _commit_sibling(
        tmp_path / "destino",
        "WOT-2026-001x: parte DESTINO",
        trailer=f"Sibling-Commit: {motor_sha[:9]} motor",
    )

    result = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )

    assert result.passed is False, f"par medio publicado debe FALLAR: {result.output}"
    assert result.is_blocking is True, "la paridad de hermanos es BLOQUEANTE"
    assert motor_sha[:9] in result.output, "debe citar la mitad publicada"
    assert dest_sha[:9] in result.output, "debe citar el hermano AUSENTE (DoD c)"
    assert "PUBLISHED" in result.output and "UNPUBLISHED" in result.output


# ------------------------------------------------------ (b) par simetrico verde
def test_sibling_parity_both_published_passes(tmp_path):
    """(b) Ambas mitades publicadas -> PASS EJECUTADO (no SKIP).

    `skipped` debe ser False: la barrera corrio y verdicto paridad. Un verde
    por saltarse el check seria el `exit 0 = no hice nada` que CEM prohibe.
    """
    motor_sha = _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    _commit_sibling(
        tmp_path / "destino",
        "WOT-2026-001x: parte DESTINO",
        trailer=f"Sibling-Commit: {motor_sha} motor",
        push=True,
    )

    result = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )

    assert result.passed is True, f"par completo publicado debe pasar: {result.output}"
    assert result.skipped is False, "debe ser un PASS ejecutado, no un SKIP"
    assert "1 par" in result.output


def test_sibling_parity_neither_published_passes(tmp_path):
    """Ni mitad publicada (el cierre corre ANTES de empujar) -> paridad OK.

    Ambos sin publicar es simetrico: el gate castiga la PUBLICACION PARCIAL,
    no el trabajo aun sin publicar. Sin este caso el cierre de cualquier
    ticket de dos repos seria perpetuamente rojo antes de su propio push.
    """
    _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    motor_sha = _commit_sibling(tmp_path / "motor", "WOT-2026-001x: parte MOTOR")
    _commit_sibling(
        tmp_path / "destino",
        "WOT-2026-001x: parte DESTINO",
        trailer=f"Sibling-Commit: {motor_sha[:9]}",
    )

    result = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )

    assert result.passed is True, (
        f"ninguna mitad publicada es simetrico: {result.output}"
    )
    assert result.skipped is False


# ------------------------------------------------ (d) CONTROL NEGATIVO (SKIP)
def test_sibling_parity_single_repo_ticket_skips(tmp_path):
    """(d) Ticket de UN solo repo (ningun trailer) -> SKIP nombrado, no dispara.

    El DoD exige que el control negativo NO fabrique un verde silencioso:
    `skipped=True` y el motivo impreso (contrato de `CheckResult`).
    """
    _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    _commit_sibling(tmp_path / "motor", "ticket de un solo repo", push=True)

    result = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )

    assert result.passed is True
    assert result.skipped is True, "sin declaraciones el gate no corrio: SKIP"
    assert "SKIP" in result.output
    assert result.is_blocking is False


# ----------------------------------------------------- fail-closed: colgante
def test_sibling_parity_dangling_declaration_fails_with_two_roots(tmp_path):
    """Declaracion cuyo sha no resuelve en NINGUNA raiz (2 visibles) -> ROJO.

    Fail-closed, mismo precedente de `run_loop_execution_check`: una
    declaracion rota no puede verificar paridad. Y con UNA sola raiz visible
    la misma declaracion es no-comprobable -> SKIP nombrado (doctrina "None
    es desconocido, no invalido"; jamas falso-rojo por falta de topologia).
    """
    _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    _commit_sibling(
        tmp_path / "motor",
        "parte MOTOR con hermano roto",
        trailer="Sibling-Commit: deadbeefdeadbeefdeadbeefdeadbeefdeadbeef motor",
    )

    two_roots = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )
    assert two_roots.passed is False, (
        f"colgante con 2 raices debe FALLAR: {two_roots.output}"
    )
    assert two_roots.is_blocking is True
    assert "COLGANTE" in two_roots.output

    one_root = pc_module.run_sibling_commit_parity_check(
        tmp_path / "motor", motor_root=tmp_path / "motor"
    )
    assert one_root.passed is True, (
        f"con 1 sola raiz es no-comprobable, no invalido: {one_root.output}"
    )
    assert one_root.skipped is True


def test_sibling_parity_malformed_trailer_fails(tmp_path):
    """Trailer malformado -> ROJO citando la linea: la convencion se audita.

    `Sibling-Commit: nope motor` viola `_SIBLING_SHA_RE`. Un trailer que no
    se puede parsear NO es "sin declaracion": es una declaracion rota, y
    dejarla pasar reabriria justo el hoyo de legibilidad por maquina que el
    ticket cierra.
    """
    _make_repo_with_origin(tmp_path / "motor")
    _make_repo_with_origin(tmp_path / "destino")
    _commit_sibling(
        tmp_path / "motor",
        "parte MOTOR",
        trailer="Sibling-Commit: nope motor",
    )

    result = pc_module.run_sibling_commit_parity_check(
        tmp_path / "destino", motor_root=tmp_path / "motor"
    )

    assert result.passed is False, f"trailer malformado debe FALLAR: {result.output}"
    assert result.is_blocking is True
    assert "MALFORMADO" in result.output


# ----------------------------------------------------------- parser puro (a)
def test_parse_sibling_trailers_forma_de_la_convencion():
    """(a) La convencion `Sibling-Commit: <sha> [motor|destino]` parseada exacto.

    Acepta: sha solo; sha + etiqueta (case-insensitive); indentacion. Rechaza:
    linea sin token, token no-hex, etiqueta desconocida, 3+ tokens. Y una
    mencion en mitad de frase NO es trailer (no empieza la linea).
    """
    ok, bad = pc_module._parse_sibling_trailers(
        "subject\n\nSibling-Commit: abc1234 motor\nSibling-Commit: DEF5678\n"
        "  Sibling-Commit: 1234567 destino\n"
    )
    assert ok == ["abc1234", "DEF5678", "1234567"]
    assert bad == []

    ok, bad = pc_module._parse_sibling_trailers("Sibling-Commit: nope motor\n")
    assert ok == [] and bad == ["Sibling-Commit: nope motor"]

    ok, bad = pc_module._parse_sibling_trailers("Sibling-Commit:\n")
    assert ok == [] and len(bad) == 1

    ok, bad = pc_module._parse_sibling_trailers("Sibling-Commit: abc1234 luna\n")
    assert ok == [] and len(bad) == 1

    ok, bad = pc_module._parse_sibling_trailers("Sibling-Commit: abc1234 motor x\n")
    assert ok == [] and len(bad) == 1

    ok, bad = pc_module._parse_sibling_trailers(
        "ver Sibling-Commit: abc1234 dentro de una frase\n"
    )
    assert ok == [] and bad == []


# ------------------------------------------------------------ barrera cableada
def test_sibling_parity_is_wired_into_closeout(tmp_path, monkeypatch):
    """CABLEADO: `run_preflight_check` invoca el check SOLO en closeout_mode.

    Es la asercion que separa barrera de norma (mismo patron que
    `test_check_is_wired_into_closeout` de WOT-2026-048l). Mutation: retirar
    el `results.append(run_sibling_commit_parity_check(...))` deja el spy sin
    llamar. Tambien fija que el preflight BASE (sin closeout) NO lo paga.
    """
    from prepush_check import CheckResult

    called = {"closeout": 0, "base": 0}

    def _spy(root, *args, **kwargs):
        called["closeout"] += 1
        return CheckResult(name="spy", passed=True, output="", is_blocking=False)

    ok = CheckResult(name="stub", passed=True, output="", is_blocking=True)
    for fn in (
        "run_unblock_trace_check",
        "run_delivery_hygiene_check",
        "run_portable_memory_archive_check",
        "run_ruff_check",
        "run_ruff_format_check",
        "run_agent_controller_validate",
        "run_git_status_check",
        "run_validate_all",
        "run_backlog_contract_check",
        "run_ghost_ticket_ids_check",
        "run_contract_reconcile_check",
        "run_handoff_state_sha_check",
        "run_handoff_committed_check",
        "run_destination_pii_check",
        "run_closeout_reconciliation_check",
        "run_landed_evidence_shape_check",
        "run_backlog_live_landed_check",
        "run_motor_destination_integration_check",
        "run_contract_formation_check",
        "run_workspace_contract_formation_check",
        "run_batch_run_accounting_check",
        "run_seal_staleness_check",
        "run_distributable_planning_check",
        "run_guard_wiring_orphan_check",
        "run_backlog_debt_ownership_check",
        "run_prompt_wired_invocations_check",
        "run_loop_execution_check",
        "run_principal_freshness_check",
        "run_agent_write_enforced_check",
        "run_flight_plan_collision_check",
        "run_flight_plans_index_check",
        "run_launch_prompt_paths_check",
        "run_builder_prompt_obligations_check",
        "run_arranques_index_check",
        "run_dec_receipt_check",
        "run_dec_receipt_ticket_contracts_check",
        "run_escalation_receipt_resolution_check",
        "run_inbox_drainage_check",
        "run_backlog_admission_check",
        "run_sibling_commit_parity_check",
    ):
        monkeypatch.setattr(pc_module, fn, lambda *a, **k: ok)
    monkeypatch.setattr(pc_module, "run_sibling_commit_parity_check", _spy)

    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert called["closeout"] == 1, (
        "el check existe pero el closeout no lo invoca -> es una NORMA, no "
        "una barrera (WOT-2026-056d)"
    )

    monkeypatch.setattr(
        pc_module,
        "run_sibling_commit_parity_check",
        lambda *a, **k: (
            called.__setitem__("base", called["base"] + 1)
            or CheckResult(name="spy", passed=True, output="", is_blocking=False)
        ),
    )
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert called["base"] == 0, "el preflight base no paga el gate de closeout"


# ============================================================================
# WOT-2026-040o: recibo de auditoria-hermana ANTES del push (barrera, no norma).
#
# DoD binario cubierto:
#   (a) MUTATION 040b: vuelo TERMINADO sin recibo hermana -> FAIL bloqueante
#       (el escape de SECUENCIA: se pusheo/archivo antes de auditarse).
#   (b) MUTATION 040c: recibo verde/fresh-context pero medido contra FIXTURE
#       (topologia que no resuelve) -> FAIL (la autocertificacion).
#   (c) CONTROL NEGATIVO: recibo verde + fresh-context + datos REALES -> PASS.
#   (d) SKIP nombrado cuando no hay vuelo TERMINADO del cierre.
# ============================================================================


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _real_repo_with_head(root: Path) -> tuple[str, str]:
    """Repo git propio y HERMETICO con su HEAD: `(path, full_sha)`.

    Vector git (CEM): tiene su propio `.git`, asi que `git -C root` jamas hace
    walk-up al repo real de la maquina.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    _git(root, "-c", "user.email=f@t", "-c", "user.name=f", "add", "-A")
    _git(root, "-c", "user.email=f@t", "-c", "user.name=f", "commit", "-m", "base")
    return str(root), _git(root, "rev-parse", "HEAD").stdout.strip()


def _write_done_batch_run(reports: Path, name: str, report_json: str | None) -> Path:
    payload: dict = {
        "schema": "batch_run/v1",
        "generated_at": "2026-07-24T00:00:00Z",
        "verdict": "DONE",
    }
    if report_json is not None:
        payload["sibling_audit"] = {"report_json": report_json, "verdict": "APROBADO"}
    path = reports / name
    _write_json(path, payload)
    return path


def _write_audit_receipt(
    reports: Path, name: str, *, verdict: str, topology: dict
) -> Path:
    path = reports / name
    _write_json(
        path,
        {
            "verdict": verdict,
            "isolation": {"b1": "b:fresh-context", "b3_read_only": True},
            "topology": topology,
        },
    )
    return path


def test_sibling_audit_missing_receipt_blocks(tmp_path):
    """(a) 040b: vuelo DONE sin `sibling_audit` -> FAIL bloqueante.

    MUTATION que lo mata: retirar la rama que exige `sibling_audit` -> el
    vuelo atraviesa el cierre sin auditoria (el escape de secuencia medido).
    """
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True)
    _write_done_batch_run(reports, "batch_run_20260724-0000.json", report_json=None)

    result = pc_module.run_sibling_audit_check(tmp_path)

    assert result.passed is False, f"debe FALLAR sin recibo: {result.output}"
    assert result.is_blocking is True, "el gate de auditoria-hermana es BLOQUEANTE"
    assert "sibling_audit" in result.output


def test_sibling_audit_fixture_topology_blocks(tmp_path):
    """(b) 040c: recibo verde/fresh-context pero medido contra FIXTURE -> FAIL.

    El recibo declara fresh-context y APROBADO, pero su `topology` cita un sha
    que NO resuelve en el repo real (un fixture): midio otra cosa. MUTATION que
    lo mata: retirar la verificacion de `topology.repos` -> el fixture pasa.
    """
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True)
    receipt_rel = (
        "orchestrator_pipeline/reports/audit_autonomous_batch_20260724-0100.json"
    )
    _write_done_batch_run(
        reports, "batch_run_20260724-0000.json", report_json=receipt_rel
    )
    # Sha con forma valida (40 hex) pero INEXISTENTE en cualquier repo real.
    _write_audit_receipt(
        reports,
        "audit_autonomous_batch_20260724-0100.json",
        verdict="APROBADO",
        topology={
            "repos": [
                {
                    "role": "motor",
                    "path": str(tmp_path / "repo_inexistente"),
                    "sha": "deadbeef" * 5,
                }
            ]
        },
    )

    result = pc_module.run_sibling_audit_check(tmp_path)

    assert result.passed is False, f"fixture debe FALLAR: {result.output}"
    assert result.is_blocking is True
    assert "REALES" in result.output or "resuelve" in result.output


def test_sibling_audit_valid_receipt_passes(tmp_path):
    """(c) CONTROL NEGATIVO: recibo verde + fresh-context + datos REALES -> PASS.

    `skipped` debe ser False: la barrera corrio y verdicto, no se salto.
    """
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True)
    repo_path, sha = _real_repo_with_head(tmp_path / "realrepo")
    receipt_rel = (
        "orchestrator_pipeline/reports/audit_autonomous_batch_20260724-0100.json"
    )
    _write_done_batch_run(
        reports, "batch_run_20260724-0000.json", report_json=receipt_rel
    )
    _write_audit_receipt(
        reports,
        "audit_autonomous_batch_20260724-0100.json",
        verdict="APROBADO_CON_NITS",
        topology={"repos": [{"role": "motor", "path": repo_path, "sha": sha}]},
    )

    result = pc_module.run_sibling_audit_check(tmp_path)

    assert result.passed is True, f"recibo valido debe PASAR: {result.output}"
    assert result.skipped is False, "debe ser un PASS ejecutado, no un SKIP"


def test_sibling_audit_non_authorizing_verdict_blocks(tmp_path):
    """Un veredicto rojo (`CAMBIOS NECESARIOS`) NO autoriza el push."""
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True)
    repo_path, sha = _real_repo_with_head(tmp_path / "realrepo")
    receipt_rel = (
        "orchestrator_pipeline/reports/audit_autonomous_batch_20260724-0100.json"
    )
    _write_done_batch_run(
        reports, "batch_run_20260724-0000.json", report_json=receipt_rel
    )
    _write_audit_receipt(
        reports,
        "audit_autonomous_batch_20260724-0100.json",
        verdict="CAMBIOS_NECESARIOS",
        topology={"repos": [{"role": "motor", "path": repo_path, "sha": sha}]},
    )

    result = pc_module.run_sibling_audit_check(tmp_path)

    assert result.passed is False
    assert "NO autorizador" in result.output


def test_sibling_audit_no_done_flight_skips(tmp_path):
    """(d) Sin reports dir y sin vuelo TERMINADO -> SKIP nombrado, no dispara."""
    result = pc_module.run_sibling_audit_check(tmp_path)
    assert result.passed is True
    assert result.skipped is True
    assert "SKIP" in result.output

    reports = tmp_path / "orchestrator_pipeline" / "reports"
    reports.mkdir(parents=True)
    _write_json(reports / "batch_run_20260724-0000.json", {"verdict": "RUNNING"})
    result = pc_module.run_sibling_audit_check(tmp_path)
    assert result.passed is True
    assert result.skipped is True


def test_sibling_audit_is_wired_into_closeout(tmp_path, monkeypatch):
    """CABLEADO: `run_preflight_check` invoca el gate SOLO en closeout_mode.

    Mutation: retirar el `results.append(run_sibling_audit_check(...))` deja el
    spy sin llamar (norma, no barrera). Fija ademas que el preflight BASE no lo
    paga.
    """
    from prepush_check import CheckResult

    called = {"closeout": 0, "base": 0}

    def _spy(root, *args, **kwargs):
        called["closeout"] += 1
        return CheckResult(name="spy", passed=True, output="", is_blocking=False)

    ok = CheckResult(name="stub", passed=True, output="", is_blocking=True)
    for fn in (
        "run_unblock_trace_check",
        "run_delivery_hygiene_check",
        "run_portable_memory_archive_check",
        "run_ruff_check",
        "run_ruff_format_check",
        "run_agent_controller_validate",
        "run_git_status_check",
        "run_validate_all",
        "run_backlog_contract_check",
        "run_ghost_ticket_ids_check",
        "run_contract_reconcile_check",
        "run_handoff_state_sha_check",
        "run_handoff_committed_check",
        "run_destination_pii_check",
        "run_closeout_reconciliation_check",
        "run_landed_evidence_shape_check",
        "run_backlog_live_landed_check",
        "run_motor_destination_integration_check",
        "run_contract_formation_check",
        "run_workspace_contract_formation_check",
        "run_batch_run_accounting_check",
        "run_seal_staleness_check",
        "run_distributable_planning_check",
        "run_guard_wiring_orphan_check",
        "run_backlog_debt_ownership_check",
        "run_prompt_wired_invocations_check",
        "run_loop_execution_check",
        "run_principal_freshness_check",
        "run_agent_write_enforced_check",
        "run_flight_plan_collision_check",
        "run_flight_plans_index_check",
        "run_launch_prompt_paths_check",
        "run_builder_prompt_obligations_check",
        "run_arranques_index_check",
        "run_dec_receipt_check",
        "run_dec_receipt_ticket_contracts_check",
        "run_escalation_receipt_resolution_check",
        "run_inbox_drainage_check",
        "run_backlog_admission_check",
        "run_sibling_commit_parity_check",
    ):
        monkeypatch.setattr(pc_module, fn, lambda *a, **k: ok)
    monkeypatch.setattr(pc_module, "run_sibling_audit_check", _spy)

    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert called["closeout"] == 1, (
        "el check existe pero el closeout no lo invoca -> es una NORMA, no "
        "una barrera (WOT-2026-040o)"
    )

    monkeypatch.setattr(
        pc_module,
        "run_sibling_audit_check",
        lambda *a, **k: (
            called.__setitem__("base", called["base"] + 1)
            or CheckResult(name="spy", passed=True, output="", is_blocking=False)
        ),
    )
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert called["base"] == 0, "el preflight base no paga el gate de closeout"


def test_escalation_receipt_resolution_is_wired_into_closeout(tmp_path, monkeypatch):
    """CABLEADO: `run_preflight_check` invoca el gate SOLO en closeout_mode.

    Mutation: retirar el `results.append(run_escalation_receipt_resolution_check(...))`
    deja el spy sin llamar (norma, no barrera, WOT-2026-054d DoD (d)). Fija
    ademas que el preflight BASE no lo paga.
    """
    from prepush_check import CheckResult

    called = {"closeout": 0, "base": 0}

    def _spy(root, *args, **kwargs):
        called["closeout"] += 1
        return CheckResult(name="spy", passed=True, output="", is_blocking=False)

    ok = CheckResult(name="stub", passed=True, output="", is_blocking=True)
    for fn in (
        "run_unblock_trace_check",
        "run_delivery_hygiene_check",
        "run_portable_memory_archive_check",
        "run_ruff_check",
        "run_ruff_format_check",
        "run_agent_controller_validate",
        "run_git_status_check",
        "run_validate_all",
        "run_backlog_contract_check",
        "run_ghost_ticket_ids_check",
        "run_contract_reconcile_check",
        "run_handoff_state_sha_check",
        "run_handoff_committed_check",
        "run_destination_pii_check",
        "run_closeout_reconciliation_check",
        "run_landed_evidence_shape_check",
        "run_backlog_live_landed_check",
        "run_motor_destination_integration_check",
        "run_contract_formation_check",
        "run_workspace_contract_formation_check",
        "run_batch_run_accounting_check",
        "run_seal_staleness_check",
        "run_distributable_planning_check",
        "run_guard_wiring_orphan_check",
        "run_backlog_debt_ownership_check",
        "run_prompt_wired_invocations_check",
        "run_loop_execution_check",
        "run_principal_freshness_check",
        "run_agent_write_enforced_check",
        "run_flight_plan_collision_check",
        "run_flight_plans_index_check",
        "run_launch_prompt_paths_check",
        "run_builder_prompt_obligations_check",
        "run_arranques_index_check",
        "run_dec_receipt_check",
        "run_dec_receipt_ticket_contracts_check",
        "run_inbox_drainage_check",
        "run_backlog_admission_check",
        "run_sibling_commit_parity_check",
        "run_sibling_audit_check",
    ):
        monkeypatch.setattr(pc_module, fn, lambda *a, **k: ok)
    monkeypatch.setattr(pc_module, "run_escalation_receipt_resolution_check", _spy)

    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert called["closeout"] == 1, (
        "el check existe pero el closeout no lo invoca -> es una NORMA, no "
        "una barrera (WOT-2026-054d)"
    )

    monkeypatch.setattr(
        pc_module,
        "run_escalation_receipt_resolution_check",
        lambda *a, **k: (
            called.__setitem__("base", called["base"] + 1)
            or CheckResult(name="spy", passed=True, output="", is_blocking=False)
        ),
    )
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert called["base"] == 0, "el preflight base no paga el gate de closeout"


# ============================================================================
# WOT-2026-070m: --validate --no-heal keeps the preflight read-only --------
#
# The Manager review mutated the premise: the root cause is the OMISION of
# --no-heal in run_agent_controller_validate (prepush_check.py:420-422),
# NOT --force. --force is inert (--no-heal alone controls the heal branch).
#
# DoD binario cubierto:
#   (a) REAL PATH: --no-heal -> STATE.md NOT healed under real bus drift.
#   (b) CONTROL NEGATIVO: sin --no-heal -> STATE.md SI se reescribe (el
#       fixture gunita drift real).
#   (c) CMD: el cmd de run_agent_controller_validate lleva --no-heal.
# ============================================================================


def _make_validate_fixture(root: Path) -> Path:
    """Crea un fixture de proyecto con bus drift para testear --validate.

    States: STATE.md says IN_PROGRESS, events say READY_FOR_REVIEW -> DRIFT.
    """
    collab = root / ".agent" / "collaboration"
    events = root / ".agent" / "runtime" / "events"
    collab.mkdir(parents=True)
    events.mkdir(parents=True)
    (collab / "work_plan.md").write_text(
        "# Plan\n\n- **ID:** WOT-TEST-001\n- **Estado:** IN_PROGRESS\n",
        encoding="utf-8",
    )
    (collab / "execution_log.md").write_text(
        "# Log\n\n- **Estado:** IN_PROGRESS\n", encoding="utf-8"
    )
    state = collab / "STATE.md"
    state.write_text(
        "ACTIVE_TICKET: WOT-TEST-001\nSTATUS: IN_PROGRESS\n",
        encoding="utf-8",
    )
    (events / "events.jsonl").write_text(
        '{"event_type": "STATE_CHANGED", "ticket_id": "WOT-TEST-001", '
        '"payload": {"to_state": "READY_FOR_REVIEW"}}\n',
        encoding="utf-8",
    )
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=f@t", "-c", "user.name=f", "add", "-A")
    _git(root, "-c", "user.email=f@t", "-c", "user.name=f", "commit", "-m", "fixture")
    return root


def test_prepush_validate_passes_no_heal(tmp_path):
    """(a) DoD-1: `run_agent_controller_validate` pasa --no-heal -> STATE.md NO se reescribe.

    REAL PATH: subprocess real al controller (no mock de _run), ejercuta el path
    de sync_state_projection que los tests mockeados de collect_system_health no
    alcanzan -- un mock de _run pasaba VERDE con el defecto vivo.

    MUTACION QUE LO MATA: la mutacion real es (c) - quitar --no-heal del cmd
    en run_agent_controller_validate -> el test_cmd cae (AssertionError:
    --no-heal no esta en captured_cmd). El test (a) declara su propia cmd
    de subproceso y no muerde bajo esa mutacion (permitido por el plan 2.2:
    "la cmd de run_agent_controller_validate, o el subproceso equivalente
    que el test declare").
    """
    import subprocess

    controller = Path(__file__).resolve().parents[2] / ".agent" / "agent_controller.py"
    fx = tmp_path / "fx"
    _make_validate_fixture(fx)

    original_state = (fx / ".agent" / "collaboration" / "STATE.md").read_text(
        encoding="utf-8"
    )

    subprocess.run(
        [
            sys.executable,
            str(controller),
            "--validate",
            "--json",
            "--force",
            "--no-heal",
            "--project-root",
            str(fx),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )

    assert (fx / ".agent" / "collaboration" / "STATE.md").read_text(
        encoding="utf-8"
    ) == original_state, (
        "STATE.md fue reescrito bajo --no-heal (contrato read-only violado)"
    )


def test_prepush_validate_does_not_rewrite_terminal_state_md(tmp_path):
    """(b) CONTROL NEGATIVO: sin --no-heal, el fixture drift -> STATE.md SI se reescribe.

    Sanity: demuestra que el fixture gunita drift real y el path de heal se
    dispara sin el flag - la asercion de arriba es significativa, no vacua.
    """
    import subprocess

    controller = Path(__file__).resolve().parents[2] / ".agent" / "agent_controller.py"
    fx = tmp_path / "fx"
    _make_validate_fixture(fx)

    original_state = (fx / ".agent" / "collaboration" / "STATE.md").read_text(
        encoding="utf-8"
    )

    subprocess.run(
        [
            sys.executable,
            str(controller),
            "--validate",
            "--json",
            "--force",
            "--project-root",
            str(fx),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )

    healed = (fx / ".agent" / "collaboration" / "STATE.md").read_text(encoding="utf-8")
    assert healed != original_state and "READY_FOR_REVIEW" in healed, (
        "fixture no drift/heal sin --no-heal; la prueba de --no-heal seria vacua"
    )


def test_prepush_validate_cmd_contains_no_heal(tmp_path, monkeypatch):
    """(c) CMD: el cmd de run_agent_controller_validate lleva --no-heal.

    MUTACION: quitar --no-heal del cmd -> este test cae (AssertionError).
    Este es el unico test que muerde la mutacion de retirar --no-heal del
    codigo real (el test (a) declara su propia cmd de subproceso).
    """
    from prepush_check import CheckResult

    captured_cmd: list[str] = []

    def _spy(cmd, name, project_root, capture_output=True):  # type: ignore[no-untyped-def]
        captured_cmd.extend(cmd)
        return CheckResult(name=name, passed=True, output="", is_blocking=True)

    monkeypatch.setattr(pc_module, "run_subprocess_check", _spy)
    run_agent_controller_validate(tmp_path)

    assert "--no-heal" in captured_cmd, (
        f"--no-heal debe estar en el cmd, salio: {captured_cmd}"
    )
    assert "--validate" in captured_cmd
    assert "--force" in captured_cmd


# ---------------------------------------------------- WOT-2026-103b: arranque budget
def test_103b_skip_when_script_absent(tmp_path):
    """(b) SKIP sin coste: destino sin scripts/check_arranque_budget.py.

    MUTACION: si el early-return se quita, el subprocess intentaria ejecutar
    un script inexistente y rompería con FileNotFoundError en vez de skip.
    """
    result = run_arranque_budget_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is False
    assert "skip" in result.output


def test_103b_warn_surfaces_non_blocking(tmp_path):
    """(c) un destino con WARN lo ve en la salida del prepush sin bloquear.

    MUTACION: si "WARN:" in stdout se reemplaza por una comprobacion que
    siempre es False, este test cae (passed quedaria True indebidamente).
    """
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "check_arranque_budget.py").write_text(
        "import sys\nprint('WARN: arranque budget 25.0% exceeds threshold')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    result = run_arranque_budget_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "WARN" in result.output


def test_103b_clean_script_passes_silently(tmp_path):
    """Camino feliz: script existe, no imprime WARN: -> passed=True silencioso."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "check_arranque_budget.py").write_text(
        "import sys\nprint('OK: within budget')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    result = run_arranque_budget_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is False


def test_103b_rc2_is_no_verificable_not_silent_pass(tmp_path):
    """rc=2 (cadena de resolucion ausente) -> NO VERIFICABLE, nunca passed=True.

    MUTACION: si `result.returncode == 2` se borra, un rc=2 caeria al camino
    feliz (passed=True) porque stdout no necesariamente contiene "WARN:".
    """
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "check_arranque_budget.py").write_text(
        "import sys\nprint('cadena de resolucion ausente')\nsys.exit(2)\n",
        encoding="utf-8",
    )
    result = run_arranque_budget_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "NO VERIFICABLE" in result.output


def _write_suite_regression_stamp(root: Path, *, present: bool) -> None:
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "last-run.json").write_text(
        json.dumps(
            {
                "status": "finished",
                "suite_regression": {
                    "present": present,
                    "info": "regression detail",
                    "warnings": ["WARN [total] detail"] if present else [],
                    "verdict": "WARN" if present else "OK",
                },
            }
        ),
        encoding="utf-8",
    )


def test_062f_m03_suite_regression_check_warns_only_when_present(tmp_path):
    """m-03: present=true is a visible non-blocking WARN; false is silent."""
    _write_suite_regression_stamp(tmp_path, present=True)
    result = pc_module.run_suite_regression_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "WARN" in result.output

    _write_suite_regression_stamp(tmp_path, present=False)
    result = pc_module.run_suite_regression_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is False
    assert result.output == ""


def test_062f_m04_suite_regression_warn_never_changes_preflight_exit(
    tmp_path, monkeypatch, capsys
):
    """m-04: the informational signal never changes the preflight rc."""
    _stub_all_checks_except(
        monkeypatch, {"run_preflight_check", "run_suite_regression_check"}
    )
    _write_suite_regression_stamp(tmp_path, present=True)
    assert pc_module.run_preflight_check(tmp_path, closeout_mode=False) == 0
    assert "[WARN] Suite Regression Check" in capsys.readouterr().out

    _write_suite_regression_stamp(tmp_path, present=False)
    assert pc_module.run_preflight_check(tmp_path, closeout_mode=False) == 0
    assert "[WARN] Suite Regression Check" not in capsys.readouterr().out


# ----------------------------------- WOT-2026-059r: DOD Metric Freshness (WARN)
# El autouse de tests/conftest.py enlaza el prefijo de ids antes de CADA test, y
# eso enmascaro que en cierre (proceso fresco, nadie enlazo) el helper lanzaba
# RuntimeError y se saltaba entero. Estos tests des-enlazan el prefijo a
# proposito para medir la ruta que corre en produccion.
_DOD_HEADER = (
    "## Vista rapida\n\n"
    "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
    "|---|---|---|---|---|---|---|---|\n"
)


def _dod_row(ticket: str, origen: str) -> str:
    return f"| Alta | {ticket} | titulo | motor | pending | - | {origen} | none |\n"


def _dod_destino(
    root: Path, *rows: str, prefix: str | None = "WOT", backlog: bool = True
) -> Path:
    """Destino minimo: link con ticket_prefix y backlog.md con tabla viva."""
    if prefix is not None:
        cfg = root / ".agent" / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "motor_destination_link.json").write_text(
            json.dumps({"ticket_prefix": prefix}), encoding="utf-8"
        )
    if backlog:
        collab = root / ".agent" / "collaboration"
        collab.mkdir(parents=True, exist_ok=True)
        (collab / "backlog.md").write_text(
            _DOD_HEADER + "".join(rows), encoding="utf-8"
        )
    return root


def _unbind_dod_prefix(monkeypatch):
    """Estado de un proceso de cierre fresco: ningun prefijo enlazado.

    Quita tambien AGENT_PROJECT_ROOT: el resolvedor lo usa de respaldo y un
    entorno con esa variable haria que un test resolviera el prefijo de OTRA
    raiz (el de discriminacion RDS es el sensible).
    """
    import scripts.check_dod_metric_freshness as dod

    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(dod, "_TICKET_ID_SPAN_RE", None)
    return dod


_DOD_VIOLATING = (
    _dod_row("WOT-2026-900a", "quedan 177 filas por drenar"),
    _dod_row("WOT-2026-900b", "hay 5 entradas sin ancla"),
    _dod_row("WOT-2026-900c", "quedan 9 filas MEDIDO 2026-11-02"),
)


def test_059r_dod_helper_warns_with_violations_on_production_path(
    tmp_path, monkeypatch
):
    """Con prefijo SIN enlazar (cierre real) las violaciones se REPORTAN.

    ROJO previo al fix: el helper llamaba find_violations sin enlazar, este
    lanzaba RuntimeError y el `except` lo convertia en skipped=True -- el
    cierre jamas veia una violacion. WARN = passed False + is_blocking False
    (como 103b): `_print_preflight_report` solo imprime el output si
    `not passed`, asi que passed=True escondia el recuento aun enlazado.
    MUTACIONES: quitar el bind -> skipped; is_blocking=True -> bloquea el
    cierre; passed=True -> el informe calla el recuento.
    """
    _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is False, result.output
    assert result.is_blocking is False
    assert result.passed is False
    assert "violaciones=2" in result.output
    assert "WOT-2026-900a" in result.output
    assert "WOT-2026-900b" in result.output
    assert "WOT-2026-900c" not in result.output, "la fila anclada no es violacion"


def test_059r_dod_helper_uses_the_destino_prefix_not_a_hardwired_one(
    tmp_path, monkeypatch
):
    """El prefijo sale del link del DESTINO auditado (RDS), no de WOT cableado."""
    _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(
        tmp_path, _dod_row("RDS-2026-900a", "quedan 177 filas"), prefix="RDS"
    )
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is False, result.output
    assert "violaciones=1" in result.output
    assert "RDS-2026-900a" in result.output


def test_059r_dod_helper_clean_queue_is_silent_ok(tmp_path, monkeypatch):
    """Cola sin cifras sin ancla: passed True, ejecutado, sin alarma."""
    _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(tmp_path, _DOD_VIOLATING[2])
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.passed is True
    assert result.is_blocking is False
    assert result.skipped is False
    assert "violaciones=0" in result.output
    assert "sin ancla" not in result.output


def test_059r_dod_helper_skips_without_backlog(tmp_path, monkeypatch):
    """Sin backlog.md no hay cola viva: skipped=True nombrado, no bloquea."""
    _unbind_dod_prefix(monkeypatch)
    result = pc_module.run_dod_metric_freshness_check(tmp_path)
    assert result.skipped is True
    assert result.passed is True
    assert result.is_blocking is False
    assert "No backlog.md" in result.output


def test_059r_dod_helper_selffail_is_skipped_never_raises(tmp_path, monkeypatch):
    """Si el guard lanza, el cierre no cae: skipped=True con el tipo visible."""
    dod = _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)

    def _boom(rows):
        raise ValueError("fallo simulado del guard")

    monkeypatch.setattr(dod, "find_violations", _boom)
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is True
    assert result.passed is True
    assert result.is_blocking is False
    assert "ValueError" in result.output
    assert "violaciones=" not in result.output


def test_059r_dod_helper_unresolvable_prefix_is_skipped_with_reason(
    tmp_path, monkeypatch
):
    """Sin ticket_prefix resoluble: skipped=True con el motivo del resolvedor.

    Nunca un `passed` mudo ni un bloqueo, y nunca un prefijo inventado.
    """
    _unbind_dod_prefix(monkeypatch)
    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING, prefix=None)
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is True
    assert result.passed is True
    assert result.is_blocking is False
    assert "ticket_prefix" in result.output
    assert "violaciones=" not in result.output


def _stub_other_checks(monkeypatch):
    """Deja solo el helper de 059r real: el resto de checks de cierre -> OK."""
    ok = pc_module.CheckResult(name="stub", passed=True, output="", is_blocking=True)
    keep = {
        "run_preflight_check",
        "run_dod_metric_freshness_check",
        "run_subprocess_check",
    }
    for name in dir(pc_module):
        if name.startswith("run_") and name not in keep:
            monkeypatch.setattr(pc_module, name, lambda *a, **k: ok)


def test_059r_dod_warn_is_reported_in_closeout_and_does_not_block(
    tmp_path, monkeypatch, capsys
):
    """Extremo a extremo por la ruta de cierre: aparece como [WARN], rc 0.

    MUTACION: quitar el `results.append(run_dod_metric_freshness_check(...))`
    del closeout deja el informe sin la linea y este test cae.
    """
    _unbind_dod_prefix(monkeypatch)
    _stub_other_checks(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)
    rc = pc_module.run_preflight_check(root, closeout_mode=True)
    out = capsys.readouterr().out
    assert rc == 0, "un WARN informativo no puede bloquear el cierre"
    assert "[WARN] DOD Metric Freshness (closeout, WARN) (informacional)" in out
    assert "violaciones=2" in out


def test_059r_dod_check_is_not_invoked_outside_closeout(tmp_path, monkeypatch):
    """CONTROL NEGATIVO: el preflight base (cada push) no INVOCA el informe.

    Espia sobre el helper (no sobre el stdout): invocarlo y descartar el
    resultado tambien seria pagarlo en cada push. Que el closeout SI lo
    invoca lo prueba UNICAMENTE el e2e de closeout (contract-test del
    cableado), para que desconectar la invocacion tumbe solo ese.
    MUTACION: llamar al helper tambien fuera de closeout_mode.
    """
    _stub_other_checks(monkeypatch)
    calls = []

    def _spy(root, *args, **kwargs):
        calls.append(root)
        return pc_module.CheckResult(
            name="spy", passed=True, output="", is_blocking=False
        )

    monkeypatch.setattr(pc_module, "run_dod_metric_freshness_check", _spy)
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert calls == [], "el preflight base no debe invocar el informe de cierre"


def test_059r_dod_warn_composes_with_blocking_failures(tmp_path, monkeypatch):
    """DoD(c): el WARN del helper solo informa; un fallo bloqueante sigue ganando.

    (a) solo el WARN (passed False, is_blocking False) -> no bloquea, rc 0.
    (b) WARN + un check bloqueante fallido -> bloquea, rc 1.
    MUTACION: tratar todo passed=False como bloqueante -> cae (a).
    """
    warn = pc_module.CheckResult(
        name="warn", passed=False, output="x", is_blocking=False
    )
    fail = pc_module.CheckResult(
        name="fail", passed=False, output="y", is_blocking=True
    )
    assert pc_module._print_preflight_report([warn]) is False
    assert pc_module._print_preflight_report([warn, fail]) is True

    _unbind_dod_prefix(monkeypatch)
    _stub_other_checks(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)
    assert pc_module.run_preflight_check(root, closeout_mode=True) == 0
    monkeypatch.setattr(pc_module, "run_backlog_contract_check", lambda *a, **k: fail)
    assert pc_module.run_preflight_check(root, closeout_mode=True) == 1


def _make_resolver_raise(monkeypatch, exc: Exception) -> None:
    """Hace que el resolvedor que importa el helper LANCE ``exc`` (sin mock del helper).

    El helper importa ``resolve_ticket_alternation`` dentro de la funcion, con
    fallback ``scripts.prefix_resolver`` -> ``prefix_resolver``: se parchean los dos
    simbolos para que gane el que gane el import, el resolvedor lance.
    """

    def _raises(project_root):
        raise exc

    for modname in ("scripts.prefix_resolver", "prefix_resolver"):
        try:
            module = __import__(modname, fromlist=["resolve_ticket_alternation"])
        except ImportError:
            continue
        monkeypatch.setattr(module, "resolve_ticket_alternation", _raises)


@pytest.mark.parametrize(
    "exc",
    [
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ValueError("fallo simulado del resolvedor"),
    ],
    ids=["UnicodeDecodeError", "ValueError"],
)
def test_059r_dod_helper_resolver_raising_is_skipped_never_raises(
    tmp_path, monkeypatch, exc
):
    """Un resolvedor que LANZA (de verdad) no rompe el cierre: skipped con el tipo.

    WOT-2026-152b-2: desde 152a el resolvedor REAL ya no lanza con un link no UTF-8
    (O2: degrada a ilegible, ver el test hermano), asi que este test dejo de poder
    fabricar la excepcion con bytes. Conserva su intencion forzando el lanzamiento:
    el helper salta con el tipo visible, nunca propaga.
    MUTACION: sacar la llamada al resolvedor del try -> cae este test.
    """
    _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)
    _make_resolver_raise(monkeypatch, exc)
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is True
    assert result.passed is True
    assert result.is_blocking is False
    assert type(exc).__name__ in result.output
    assert "violaciones=" not in result.output


def test_059r_dod_helper_non_utf8_link_is_unreadable_fail_closed_without_mock(
    tmp_path, monkeypatch
):
    """O2 (152a, WOT-2026-152b-2): un link REAL con bytes no UTF-8 ya no lanza.

    El resolvedor lo lee por ``read_motor_link`` y devuelve ilegible: el helper salta
    (skipped, passed, no bloqueante) con el motivo fail-closed del resolvedor, sin
    prefijo inventado y sin mock.
    """
    _unbind_dod_prefix(monkeypatch)
    root = _dod_destino(tmp_path, *_DOD_VIOLATING)
    link = root / ".agent" / "config" / "motor_destination_link.json"
    link.write_bytes(b"\xff\xfe\x00 no es utf-8")
    result = pc_module.run_dod_metric_freshness_check(root)
    assert result.skipped is True
    assert result.passed is True
    assert result.is_blocking is False
    assert "link ilegible" in result.output
    assert "fail-closed" in result.output
    assert "violaciones=" not in result.output


# ============================================================================
# WOT-2026-222a v5, codex H-01 y gamsgo H-02: visibilidad del WARN de
# catalogo y cableado operativo de run_ensemble_profile_catalog_check dentro
# de run_preflight_check (no solo censo estatico AST).
# ============================================================================


def test_222a_catalog_check_absent_snapshot_is_passed_false_warn(tmp_path, monkeypatch):
    """codex H-01: ausencia de snapshot debe ser WARN VISIBLE, no SKIP mudo.

    `_print_preflight_report` solo imprime `result.output` cuando
    `not result.passed`: `passed=True` para "no hay snapshot todavia" dejaba
    la deuda fuera de cada informe de push. MUTACION: volver a `passed=True`
    en la rama de ausencia hace caer este assert.
    """
    monkeypatch.setattr(pc_module, "_MOTOR_ROOT", tmp_path)
    result = pc_module.run_ensemble_profile_catalog_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "WARN" in result.output
    assert "no existe" in result.output


def test_222a_catalog_check_import_error_is_passed_false_warn(tmp_path, monkeypatch):
    """codex H-01: checker no importable tambien debe ser WARN VISIBLE."""
    snapshot_dir = tmp_path / ".agent" / "runtime" / "ensemble"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model_catalog_snapshot.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pc_module, "_MOTOR_ROOT", tmp_path)
    monkeypatch.setitem(sys.modules, "scripts.check_ensemble_profile_catalog", None)
    result = pc_module.run_ensemble_profile_catalog_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "no importable" in result.output


def test_222a_catalog_check_invalid_snapshot_is_passed_false_warn(
    tmp_path, monkeypatch
):
    """gamsgo H-02: snapshot presente pero INVALIDO (sin metadata) es WARN
    VISIBLE con el motivo, distinto del SKIP/ausente y del divergente."""
    snapshot_dir = tmp_path / ".agent" / "runtime" / "ensemble"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model_catalog_snapshot.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pc_module, "_MOTOR_ROOT", tmp_path)
    result = pc_module.run_ensemble_profile_catalog_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "no utilizable" in result.output


def test_222a_catalog_check_valid_snapshot_is_passed_true(tmp_path, monkeypatch):
    """Control positivo: con el snapshot real/coherente, SI debe ser passed=True."""
    real_fixture = (
        Path(pc_module.__file__).resolve().parent.parent
        / "tests"
        / "fixtures"
        / "ensemble_model_catalog_snapshot.json"
    )
    snapshot_dir = tmp_path / ".agent" / "runtime" / "ensemble"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model_catalog_snapshot.json").write_text(
        real_fixture.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(pc_module, "_MOTOR_ROOT", tmp_path)
    result = pc_module.run_ensemble_profile_catalog_check(tmp_path)
    assert result.passed is True
    assert result.is_blocking is False


def test_222a_catalog_check_divergent_snapshot_is_passed_false_warn(
    tmp_path, monkeypatch
):
    """Control negativo: snapshot vigente pero con un par divergente -> WARN."""
    now_catalog = {
        "captured_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "sources": [
            {
                "command": "opencode models",
                "backend": "opencode",
                "captured_at": "2026-01-01T00:00:00+00:00",
                "sha256": "a" * 64,
                "generator_version": "1",
            }
        ],
        "entries": [{"backend": "opencode", "model": "nan/no-existe-en-agents-json"}],
    }
    snapshot_dir = tmp_path / ".agent" / "runtime" / "ensemble"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model_catalog_snapshot.json").write_text(
        json.dumps(now_catalog), encoding="utf-8"
    )
    monkeypatch.setattr(pc_module, "_MOTOR_ROOT", tmp_path)
    result = pc_module.run_ensemble_profile_catalog_check(tmp_path)
    assert result.passed is False
    assert result.is_blocking is False
    assert "WARN" in result.output


def _stub_all_checks_except(monkeypatch, keep):
    ok = pc_module.CheckResult(name="stub", passed=True, output="", is_blocking=False)
    for attr_name in dir(pc_module):
        if attr_name.startswith("run_") and attr_name not in keep:
            monkeypatch.setattr(pc_module, attr_name, lambda *a, **k: ok)


def test_222a_catalog_check_is_wired_into_closeout_not_base(tmp_path, monkeypatch):
    """CABLEADO (gamsgo H-02): `run_preflight_check` invoca
    `run_ensemble_profile_catalog_check` SOLO en closeout_mode. Distinto del
    censo estatico AST de `test_check_guard_wiring.py` (que solo prueba
    presencia del import/llamada en el fichero, nunca que este DENTRO de la
    secuencia que corre sola). MUTACION: retirar la linea
    `results.append(run_ensemble_profile_catalog_check(project_root))` de
    `run_preflight_check` deja el spy sin llamar y este test cae; el censo
    AST de guard_wiring NO lo detecta (sigue viendo el import y la
    definicion de la funcion, intactos).
    """
    _stub_all_checks_except(
        monkeypatch, {"run_preflight_check", "run_ensemble_profile_catalog_check"}
    )
    calls = {"closeout": 0, "base": 0}

    def _spy_closeout(*a, **k):
        calls["closeout"] += 1
        return pc_module.CheckResult(
            name="spy", passed=True, output="", is_blocking=False
        )

    monkeypatch.setattr(pc_module, "run_ensemble_profile_catalog_check", _spy_closeout)
    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert calls["closeout"] == 1, (
        "el check existe pero el closeout no lo invoca -> es una NORMA, no una barrera"
    )

    def _spy_base(*a, **k):
        calls["base"] += 1
        return pc_module.CheckResult(
            name="spy", passed=True, output="", is_blocking=False
        )

    monkeypatch.setattr(pc_module, "run_ensemble_profile_catalog_check", _spy_base)
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert calls["base"] == 0, "el preflight base no debe pagar este WARN"


def test_231d_unblock_trace_is_wired_into_closeout_not_base(tmp_path, monkeypatch):
    """El verificador de desbloqueo corre en cierre y no en preflight base."""
    _stub_all_checks_except(
        monkeypatch, {"run_preflight_check", "run_unblock_trace_check"}
    )
    calls = {"closeout": 0, "base": 0}

    def _spy(*args, **kwargs):
        calls["closeout"] += 1
        return pc_module.CheckResult(
            name="unblock-trace", passed=True, output="", is_blocking=True
        )

    monkeypatch.setattr(pc_module, "run_unblock_trace_check", _spy)
    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert calls["closeout"] == 1

    def _base_spy(*args, **kwargs):
        calls["base"] += 1
        return pc_module.CheckResult(
            name="unblock-trace", passed=True, output="", is_blocking=True
        )

    monkeypatch.setattr(pc_module, "run_unblock_trace_check", _base_spy)
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert calls["base"] == 0


def _v9_batch_accounting_payload() -> dict:
    return {
        "tickets": {},
        "group_stop_reports": [],
        "PREDICATE": {
            "schema_valido": {"command": "validate_schema.py", "exit_code": 0},
            "dag_aciclico": {"command": "validate_dag.py", "exit_code": 0},
            "contabilidad_completa": {"command": "account.py", "exit_code": 0},
            "cierres_auditables": {
                "command": "audit_closures.py",
                "exit_code": 0,
                "audited_before": 10,
                "audited_after": 10,
            },
            "suite_final_verde": {
                "command": "pytest",
                "exit_code": 0,
                "tested_commit_sha": "a" * 40,
            },
            "auditor_emitido": "PENDING",
            "repos_codigo_limpios": {"command": "git_status.py", "exit_code": 0},
            "estado_operativo_destino_atribuible": {
                "command": "check_destination.py",
                "exit_code": 0,
            },
            "estado_operativo_valido": {"command": "validate_state.py", "exit_code": 0},
        },
    }


def test_batch_run_accounting_check_surfaces_predicate_evidence(tmp_path):
    reports = tmp_path / "orchestrator_pipeline" / "reports"
    report = reports / "batch_run_20261207-0000.json"
    payload = _v9_batch_accounting_payload()
    payload["PREDICATE"]["contabilidad_completa"]["command"] = ""
    _write_json(report, payload)

    result = pc_module.run_batch_run_accounting_check(tmp_path)

    assert result.passed is False
    assert "[PREDICATE]" in result.output
    payload["PREDICATE"]["contabilidad_completa"]["command"] = "account.py"
    _write_json(report, payload)

    result = pc_module.run_batch_run_accounting_check(tmp_path)

    assert result.passed is True


def _write_gov_scorecard(root: Path, rows: list[dict]) -> None:
    scorecard = root / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard.parent.mkdir(parents=True, exist_ok=True)
    scorecard.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _gov_round_row() -> dict:
    return {
        "event": "ronda",
        "session_id": "S1",
        "phase": "MANAGER_REVIEW",
        "ticket": "WOT-X",
        "ronda": "1",
        "rol": "challenger",
        "output_chars": 120,
    }


def test_gov_rounds_unadjudicated_fails(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    _write_gov_scorecard(tmp_path, [_gov_round_row()])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is False
    assert "WOT-X" in res.output
    assert "sin adjudicar" in res.output


def test_gov_rounds_adjudicated_passes(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    adjudication = {
        "event": "adjudicacion",
        "session_id": "S1",
        "ticket": "WOT-X",
        "ronda": "1",
        "rol": "challenger",
        "outcome": "adoptada",
    }
    _write_gov_scorecard(tmp_path, [_gov_round_row(), adjudication])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True


def test_gov_rounds_no_ensembles_passes(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    _write_gov_scorecard(tmp_path, [])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "no hubo rondas" in res.output


def test_gov_rounds_unresolved_session_skips(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    _write_gov_scorecard(tmp_path, [_gov_round_row()])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: None
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "SKIP" in res.output


def test_gov_rounds_scorecard_unreadable_skips(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard.mkdir(parents=True)
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "SKIP" in res.output
    assert "no hubo" not in res.output


def test_gov_rounds_scorecard_missing_passes_no_ensembles(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "no hubo" in res.output


def test_gov_rounds_cross_session_adjudication_does_not_satisfy(tmp_path, monkeypatch):
    """WOT-2026-048v (L10): una adjudicacion de OTRA sesion (S2) no puede tapar
    en silencio una ronda sin adjudicar de la sesion EN CURSO (S1); esto
    reemplaza la deuda conocida declarada por la rama implantador/048v-20261206
    (`_adjudicated_cells` es session-agnostic por diseno, pero el filtro de
    `adjudicated` en este check ahora exige session_id == sid, salvo las
    celdas auto-resueltas por `ronda`/no-aportacion).
    """
    from scripts import init_session_scratch

    adjudication = {
        "event": "adjudicacion",
        "session_id": "S2",
        "ticket": "WOT-X",
        "ronda": "1",
        "rol": "challenger",
        "outcome": "adoptada",
    }
    _write_gov_scorecard(tmp_path, [_gov_round_row(), adjudication])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is False
    assert "WOT-X" in res.output


def test_gov_rounds_same_session_adjudication_satisfies(tmp_path, monkeypatch):
    """Contraparte positiva: una adjudicacion de la MISMA sesion (S1) SI
    satisface la ronda, confirmando que el filtro de L10 no sobre-bloquea.
    """
    from scripts import init_session_scratch

    adjudication = {
        "event": "adjudicacion",
        "session_id": "S1",
        "ticket": "WOT-X",
        "ronda": "1",
        "rol": "challenger",
        "outcome": "adoptada",
    }
    _write_gov_scorecard(tmp_path, [_gov_round_row(), adjudication])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True


def test_gov_rounds_cross_session_mute_round_does_not_mask_text_round(
    tmp_path, monkeypatch
):
    """WOT-2026-048v (L10, hallazgo lente qwen4 BA273 ronda 1): una ronda MUDA
    (no-aportacion) de OTRA sesion (S2) con la MISMA clave (ticket,ronda,rol)
    no puede tapar en silencio una ronda CON TEXTO sin adjudicar de la sesion
    EN CURSO (S1). Antes del fix, `_adjudicated_cells` auto-resolvia la celda
    via la fila muda de S2 y la exencion `event == "ronda"` la conservaba sin
    filtro de sesion -> falso VERDE confirmado por probe real del revisor.
    """
    from scripts import init_session_scratch

    s1_round_with_text = _gov_round_row()  # session_id S1, output_chars 120
    s2_mute_round = {
        "event": "ronda",
        "session_id": "S2",
        "phase": "MANAGER_REVIEW",
        "ticket": "WOT-X",
        "ronda": "1",
        "rol": "challenger",
        "output_chars": 0,
        "outcome": "no-aportacion",
    }
    _write_gov_scorecard(tmp_path, [s1_round_with_text, s2_mute_round])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is False
    assert "WOT-X" in res.output


def test_gov_rounds_partial_corruption_skips(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard.parent.mkdir(parents=True, exist_ok=True)
    scorecard.write_text(
        json.dumps(
            {
                "event": "adjudicacion",
                "ticket": "WOT-OTHER",
                "ronda": "1",
                "rol": "challenger",
                "outcome": "adoptada",
            }
        )
        + "\n{no json\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "SKIP" in res.output
    assert "no hubo" not in res.output


def test_gov_rounds_no_aportacion_is_self_resolved(tmp_path, monkeypatch):
    """Declara la leniencia canonica: una ronda no-aportacion no requiere adjudicacion."""
    from scripts import init_session_scratch

    row = _gov_round_row()
    row["outcome"] = "no-aportacion"
    _write_gov_scorecard(tmp_path, [row])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True


def test_gov_rounds_non_numeric_output_chars_no_crash(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    row = _gov_round_row()
    row["output_chars"] = "abc"
    _write_gov_scorecard(tmp_path, [row])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True


def test_gov_rounds_numeric_string_output_chars_counts(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    row = _gov_round_row()
    row["output_chars"] = "120"
    _write_gov_scorecard(tmp_path, [row])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is False


@pytest.mark.parametrize("nonfinite", [float("inf"), float("nan")], ids=["inf", "nan"])
def test_gov_rounds_nonfinite_output_chars_no_crash(tmp_path, monkeypatch, nonfinite):
    from scripts import init_session_scratch

    row = _gov_round_row()
    row["output_chars"] = nonfinite
    _write_gov_scorecard(tmp_path, [row])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True


def test_gov_rounds_pass_receipt_distinguishes_mudas(tmp_path, monkeypatch):
    from scripts import init_session_scratch

    row = _gov_round_row()
    row["output_chars"] = 0
    _write_gov_scorecard(tmp_path, [row])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )

    res = pc_module.run_gov_rounds_adjudication_check(tmp_path)

    assert res.passed is True
    assert "mudas" in res.output


def test_gov_rounds_closeout_end_to_end_red(tmp_path, monkeypatch, capsys):
    from scripts import init_session_scratch

    _write_gov_scorecard(tmp_path, [_gov_round_row()])
    monkeypatch.setattr(
        init_session_scratch, "resolve_current_session_id", lambda _: "S1"
    )
    _stub_all_checks_except(
        monkeypatch, {"run_preflight_check", "run_gov_rounds_adjudication_check"}
    )

    rc = pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    closeout_output = capsys.readouterr().out

    assert rc == 1
    assert "WOT-X" in closeout_output
    assert "sin adjudicar" in closeout_output

    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    base_output = capsys.readouterr().out
    assert "WOT-X" not in base_output


def test_gov_rounds_adjudication_is_wired_into_closeout_only(tmp_path, monkeypatch):
    _stub_all_checks_except(
        monkeypatch, {"run_preflight_check", "run_gov_rounds_adjudication_check"}
    )
    calls = {"closeout": 0, "base": 0}

    def _spy_closeout(*args, **kwargs):
        calls["closeout"] += 1
        return CheckResult(name="spy", passed=True, output="", is_blocking=True)

    monkeypatch.setattr(pc_module, "run_gov_rounds_adjudication_check", _spy_closeout)
    pc_module.run_preflight_check(tmp_path, closeout_mode=True)
    assert calls["closeout"] == 1

    def _spy_base(*args, **kwargs):
        calls["base"] += 1
        return CheckResult(name="spy", passed=True, output="", is_blocking=True)

    monkeypatch.setattr(pc_module, "run_gov_rounds_adjudication_check", _spy_base)
    pc_module.run_preflight_check(tmp_path, closeout_mode=False)
    assert calls["base"] == 0
