#!/usr/bin/env python3
"""Pre-push Check - canonical delivery preflight wrapper.

Before (Pre-condiciones):
    - El repositorio Git debe existir en el directorio actual o especificado.
    - El usuario invoca este script antes de `git push` como verificacion unica.
    - Los archivos de configuracion (.pre-commit-config.yaml) deben existir.

During (Proceso y Recursos):
    - Ejecuta en secuencia fija:
      (1) delivery_hygiene_check.run_delivery_hygiene_check()
      (2) uv run ruff check .
      (3) uv run ruff format --check .
      (4) agent_controller --validate --json --force --no-heal
      (5) git status --short
      (6) checks adicionales bloqueantes solo en closeout_mode (backlog contract,
          reconcile, handoff SHA, destination PII, closeout reconciliation,
          motor<->destino integration, sibling-commit parity WOT-2026-056d,
          last-run untracked guard WOT-2026-073c)
      (7) check_portable_memory_archive_schema.py --motor-root <root>
          (WOT-2026-035b; siempre, no solo en closeout_mode)
    - Ejecuta skills/validate_all.py de forma informacional (no bloqueante).
    - Cada check imprime estado OK/FAIL con diagnostico legible.
    - No modifica archivos; solo verifica y reporta.

After (Post-condiciones y Errores):
    - Retorna exit code 0 si todos los checks bloqueantes pasan.
    - Retorna exit code 1 si algun check bloqueante falla.
    - git status --short no debe mostrar cambios tras la ejecucion.
    - skills/validate_all.py se ejecuta pero no afecta el exit code.
    - Excepciones: subprocess.CalledProcessError si algun comando falla,
      FileNotFoundError si falta algun archivo requerido.

CONTRATO DE SALIDA ESTABLE (stdout):
    - Las filas usan las etiquetas `[OK]`, `[FAIL]` y `[WARN]`.
    - Cada fila de check empieza en columna 0 con `<etiqueta> <nombre-del-check>`;
      los checks no bloqueantes llevan el sufijo literal ` (informacional)`.
    - El diagnostico se imprime indentado con seis espacios, con un maximo de
      10 lineas; si hay mas, se emite la linea `      ... y N lineas mas`.
    - Con fallos bloqueantes y `--skip-gates`, se emite el banner literal
      `PREFLIGHT CON FALLOS pero --skip-gates activo`, en la linea completa
      `PREFLIGHT CON FALLOS pero --skip-gates activo: cierre NO bloqueado`.
    - Con `--skip-gates` el exit code es 0 aunque haya fallos bloqueantes, por
      lo que los anclajes (b) de la fila y (d) del banner son el UNICO
      discriminador entre cierre degradado y cierre limpio. El unico consumidor
      maquina es `scripts/closeout_steps/gates.py` (WOT-2026-081c), que consume
      `_PREFLIGHT_FAIL_PREFIX`, `_DEGRADED_PREFLIGHT_BANNER`,
      `_extract_degraded_prepush_failures` y `step_prepush_check`; cambiar un
      anclaje sin cambiar el consumidor rompe la discriminacion.

BY-DESIGN (WOT-2026-049c): esto es un gate de CIERRE DE SESION, no de push.
    El nombre ENGANA. Pese a llamarse `prepush_check`, este script NO esta
    cableado al hook `pre-push` y **eso es deliberado**: el `git push` directo
    que lo esquiva existe A PROPOSITO. La decision se tomo con estas medidas
    (2026-08-06), no por olvido:

    - **Coste:** 37 checks en `--closeout-mode` (recuento re-derivado del
      codigo 2026-10-11, tras WOT-2026-056d; +1 por WOT-2026-040o). Los
      SEGUNDOS son dato
      EMPIRICO, no propiedad deducible del codigo: medidos 2026-08-06 en esta
      maquina con 25 checks dieron 25.0 s (closeout, 3 en FAIL informacional)
      y 12.0 s (base). Trata la magnitud como orientativa y re-mide si la
      necesitas; lo que NO depende de la maquina es el reparto de checks de
      abajo, que sale del propio codigo. Un `pre-push` cobraria ese coste en
      CADA push, no solo al cerrar.
    - **Alcance equivocado:** la MAYORIA de esos 37 checks son
      closeout-especificos (backlog contract, handoff committed, closeout
      reconciliation, flight plan collision, DEC receipt...). Son preguntas
      que NO tienen sentido ante un `git push` cualquiera: interrogan el
      cierre de un ticket, no la sanidad de unos commits. El reparto se lee
      EN ESTE FICHERO y se re-deriva SIN ejecutar nada: cuenta los
      `results.append` de `run_preflight_check`. Dentro del bloque
      `if closeout_mode:` hay 30; fuera hay 7 (los 5 base mas
      portable-memory y validate_all). 30 + 7 = 37 (re-derivado 2026-10-11;
      el texto de 2026-08-06 decia 18 + 7 = 25 y quedo obsoleto con los
      gates posteriores; WOT-2026-040o sumo el de auditoria-hermana). Es
      decir, 30 de 37 -- la mayoria -- solo existen
      al cerrar. Cablear esto a `pre-push` pagaria esas 30 preguntas de
      cierre en cada push.
    - **Solapamiento:** `ruff-check` ya corre entre los 9 hooks de la etapa
      `pre-push`. Cablear este script lo duplicaria. Re-verificable parseando
      el YAML (no por grep): un hook entra en `pre-push` si `stages` lo
      incluye o si es `None` (hereda todas las etapas) -- 2026-08-06 daba 9,
      con `prepush_check` AUSENTE de `.pre-commit-config.yaml`.
    - **Blast radius:** los hooks son COMPARTIDOS por worktree. Es un hecho
      de la topologia del checkout, no del codigo, asi que va con su comando
      de re-verificacion en vez de pedir fe:
          test -f .git && cat .git          # es un FICHERO, no un directorio
          git rev-parse --git-common-dir    # resuelve FUERA de este arbol
          ls "$(git rev-parse --git-common-dir)/hooks/"
      Medido 2026-08-06: `.git` es un fichero (`gitdir: .../
      orquestador_de_agentes/.git/worktrees/orquestador_de_agentes_dev`), el
      common-dir es `orquestador_de_agentes/.git`, y alli viven `pre-commit`
      y `pre-push`. Cablearlo afectaria a DOS arboles, no solo al activo.
      (Si algun dia este repo deja de ser un worktree, los tres comandos lo
      dicen solos y esta razon decae -- por eso van aqui.)

    Si estas aqui preguntandote "por que esto no bloquea el push": no es un
    hueco que tapar. Cablearlo a `pre-push` es un cambio de politica que
    revierte una decision medida, no un fix.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple


try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10 usa el backport
    import tomli as tomllib  # type: ignore[no-redef]


# Bootstrap: motor root must be on sys.path so `runtime.*` imports resolve
# even when this script runs with cwd inside a destination workspace.
_MOTOR_ROOT = Path(__file__).resolve().parent.parent
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))


# WOT-2026-062d (resolucion por origen): dual import shape -- the same fallback
# the CLI of check_backlog_commits_landed.py:109-112 uses; `_pair_home_root`
# picks the git root (motor first, destino second) that actually holds a sha.
try:
    from scripts.landed_commit_surface import _pair_home_root
except ImportError:
    from landed_commit_surface import _pair_home_root  # type: ignore[no-redef]


# Global noqa for S603 - all subprocess calls use hardcoded command lists
# ruff: noqa: S603


class CheckResult(NamedTuple):
    """Resultado de un check individual.

    `skipped` distingue "paso porque se ejecuto y valido" de "paso porque no
    habia nada que validar". Los dos llevan `passed=True` y el informe de
    cierre los mostraba identicos (`[OK] <nombre>`), asi que un gate saltado
    era indistinguible de uno cumplido -- incluido en gates BLOQUEANTES.

    `skip_cause` declara por que un gate saltado no pudo medir: `NO_MEDIDO` si
    la medicion no fue posible, o `SIN_MATERIA` si no habia superficie que
    medir.

    Es un campo y no una convencion de texto a proposito: detectarlo con
    `output.startswith("SKIP")` dejaba fuera los saltos redactados de otra
    forma ("No backlog.md at ... (skipped)") y dependia de mayusculas y del
    idioma del mensaje (bucle L700, lentes Codex y GLM-5.2, 2026-08-02).
    """

    name: str
    passed: bool
    output: str
    is_blocking: bool = True
    skipped: bool = False
    skip_cause: str | None = None


def _configure_stdio() -> None:
    """Configura stdout/stderr para no fallar por encoding en Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")


def run_subprocess_check(
    cmd: list[str],
    name: str,
    project_root: Path,
    capture_output: bool = True,
    *,
    skip_exit_codes: Collection[int] = (),
) -> CheckResult:
    """Ejecuta un comando de verificacion y retorna su resultado.

    Args:
        cmd: Lista de argumentos del comando a ejecutar.
        name: Nombre descriptivo del check para el reporte.
        project_root: Raiz del proyecto donde ejecutar el comando.
        capture_output: Si True, captura stdout/stderr para diagnostico.
        skip_exit_codes: Codigos de salida que significan "no habia materia
            que validar" (WOT-2026-067x). Un rc de esta coleccion sale con
            `passed=True` y `skipped=True` (el informe lo marca como SKIP, no
            como un PASS ejecutado). El default vacio preserva el
            comportamiento historico (`passed = returncode == 0`) de los otros
            call-sites.

    Returns:
        CheckResult con nombre, estado, salida y si es bloqueante.
    """
    try:
        result = subprocess.run(
            cmd,
            cwd=project_root,
            capture_output=capture_output,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        output = (result.stdout or "") + (result.stderr or "") if capture_output else ""
        if result.returncode in skip_exit_codes:
            return CheckResult(
                name=name,
                passed=True,
                output=output,
                is_blocking=True,
                skipped=True,
                skip_cause="SIN_MATERIA",
            )
        passed = result.returncode == 0
    except FileNotFoundError as e:
        passed = False
        output = f"Comando no encontrado: {e}"
    except Exception as e:
        passed = False
        output = f"Error ejecutando comando: {e}"

    return CheckResult(name=name, passed=passed, output=output, is_blocking=True)


def run_delivery_hygiene_check(
    project_root: Path,
    expected_artifacts: list[str] | None = None,
) -> CheckResult:
    """Ejecuta el check de higiene de entrega.

    WOT-2026-014a: the optional expected_artifacts param is forwarded to
    delivery_hygiene_check.run_delivery_hygiene_check so the closeout pre-push
    gate can forgive known runtime artifacts. Default None preserves current
    behavior (no forgiveness) for all non-closeout callers.

    Args:
        project_root: Raiz del proyecto donde ejecutar el check.
        expected_artifacts: Optional allowlist forwarded to check_git_tree_clean.
            Default None preserves current behavior (any dirty file fails).

    Returns:
        CheckResult con el estado de la higiene de entrega.
    """
    try:
        import io
        from contextlib import redirect_stdout

        # Destination-local scripts must not shadow the canonical motor gate.
        from scripts.delivery_hygiene_check import run_delivery_hygiene_check

        f = io.StringIO()
        with redirect_stdout(f):
            exit_code = run_delivery_hygiene_check(
                project_root=project_root,
                expected_artifacts=expected_artifacts,
            )

        output = f.getvalue()
        passed = exit_code == 0

        return CheckResult(
            name="Delivery Hygiene Check",
            passed=passed,
            output=output,
            is_blocking=True,
        )
    except ImportError as e:
        return CheckResult(
            name="Delivery Hygiene Check",
            passed=False,
            output=f"Error importando delivery_hygiene_check: {e}",
            is_blocking=True,
        )
    except Exception as e:
        return CheckResult(
            name="Delivery Hygiene Check",
            passed=False,
            output=f"Error ejecutando delivery_hygiene_check: {e}",
            is_blocking=True,
        )


def _ruff_exclude_args() -> list[str]:
    """Return --extend-exclude arguments for directories outside operational scope.

    _backups/ and uv-cache/ are outside the operational scope of the motor
    and should not be linted or formatted by ruff.
    """
    return [
        "--extend-exclude",
        "_backups/*,uv-cache/*,.agent/runtime/uv-cache/*",
    ]


def run_ruff_check(project_root: Path) -> CheckResult:
    """Ejecuta ruff check en el proyecto.

    Args:
        project_root: Raiz del proyecto donde ejecutar ruff.

    Returns:
        CheckResult con el estado del check de ruff.
    """
    return run_subprocess_check(
        cmd=["uv", "run", "--isolated", "ruff", "check", ".", *_ruff_exclude_args()],
        name="Ruff Check",
        project_root=project_root,
    )


def _format_check_optout(project_root: Path) -> str | None:
    """Devuelve el fichero donde el proyecto DECLINA `ruff format`, o None.

    Un destino puede decidir por diseno no adoptar el formateador. Para que
    el motor lo reconozca sin adivinar, la declaracion es EXPLICITA:

        [tool.motor]
        format-check = false

    Sitio soportado: UNICAMENTE `pyproject.toml`.

    Por que NO se lee del fichero de config de ruff, aunque fuese el sitio
    natural de la decision: ese fichero es config PLANA con esquema CERRADO
    -- ruff valida el fichero entero y `[tool.motor]` (convenio de pyproject)
    le da `unknown field`, igual que una clave suelta en la raiz. Ruff aborta
    y `ruff check` sube de rc=0 a rc=2. Medido 2026-08-02 sobre ruff real.

    La trampa era doble, y por eso ese offering se retiro: declararlo ahi
    romperia el gate de lint que el destino SI adopta y ademas NO concederia
    el opt-out (el TOML deja de parsear, se cae al fail-closed de abajo y se
    devuelve None). Se rompe el lint y se sigue bloqueado. Un destino sin
    `pyproject.toml` debe crearlo solo con esta declaracion.

    Por que explicita y no inferida de `[format]`: la presencia de una
    seccion `[format]` significa lo CONTRARIO con la misma frecuencia -- un
    proyecto que deja el formateador preconfigurado para activarlo mas
    adelante (`quote-style = "preserve"` "por si alguien lo activa algun
    dia"). Inferir el opt-out de ahi apagaria el gate en destinos que nunca
    lo pidieron, que es justo el fallo que este cambio evita.

    Fail-closed: si el TOML no parsea, se devuelve None y el gate muerde. Un
    fichero de config roto no puede ser un permiso.
    """
    for name in ("pyproject.toml",):
        candidate = project_root / name
        if not candidate.is_file():
            continue
        try:
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            continue
        section = data.get("tool", {})
        if not isinstance(section, dict):
            continue
        motor = section.get("motor", {})
        if isinstance(motor, dict) and motor.get("format-check") is False:
            return name
    return None


def run_ruff_format_check(project_root: Path) -> CheckResult:
    """Ejecuta ruff format --check en el proyecto, salvo opt-out declarado.

    Before:
        `project_root` es la raiz del proyecto a verificar. Puede declarar
        `[tool.motor] format-check = false` para declinar el formateador.

    During:
        Si existe la declaracion, NO se invoca ruff: se devuelve un SKIP que
        CITA el fichero que lo autoriza. Si no, se ejecuta
        `ruff format --check .` como siempre.

    After:
        Devuelve un CheckResult siempre bloqueante. Un SKIP sale con
        `passed=True` y procedencia en `output`; un skip sin procedencia
        seria indistinguible de un gate roto.

    Contexto (LEA-2026-002k): un destino con `ruff format` declinado por
    decision anclada en su propia suite quedaba con el cierre bloqueado por
    un rojo CORRECTO que el motor no sabia interpretar.
    """
    optout = _format_check_optout(project_root)
    if optout is not None:
        return CheckResult(
            name="Ruff Format Check",
            passed=True,
            output=(
                f"SKIP: el proyecto declina `ruff format` en {optout} "
                "([tool.motor] format-check = false). El gate NO se ha "
                "ejecutado; la decision es del destino y su fichero la "
                "justifica."
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    return run_subprocess_check(
        cmd=["uv", "run", "--isolated", "ruff", "format", "--check", "."],
        name="Ruff Format Check",
        project_root=project_root,
    )


def run_agent_controller_validate(project_root: Path) -> CheckResult:
    """Ejecuta agent_controller --validate --json --force --no-heal.

    WOT-2026-024a: --no-heal stops --validate from healing bus drift into
    the tracked STATE.md (same read-only guard used in
    collect_system_health.py motor and destino --validate calls).

    Resuelve el controller via motor_link (topologia repo_motor + repo_destino).
    Si no hay motor link,
    usa .agent/agent_controller.py local como fallback.

    Args:
        project_root: Raiz del proyecto donde ejecutar el controller.

    Returns:
        CheckResult con el estado de la validacion del controller.
    """
    controller_path = None
    try:
        from runtime.motor_link import resolve_motor_controller

        resolved = resolve_motor_controller(project_root)
        if resolved:
            controller_path = str(resolved)
    except ImportError:
        pass

    if controller_path is None:
        controller_path = ".agent/agent_controller.py"

    return run_subprocess_check(
        cmd=[
            sys.executable,
            controller_path,
            "--validate",
            "--json",
            "--force",
            # WOT-2026-024a: prepush_check is READ-ONLY; --no-heal prevents
            # --validate from healing bus drift into the tracked STATE.md.
            "--no-heal",
            "--project-root",
            str(project_root),
        ],
        name="Agent Controller Validate",
        project_root=project_root,
    )


def run_git_status_check(project_root: Path) -> CheckResult:
    """Ejecuta git status --short y verifica que el arbol del DESTINO este limpio.

    WOT-2026-058l: corrige WT-2026-215, que hacia este check auditar
    ``motor_root`` (el repo del motor, compartido y activo por TODAS las
    sesiones en vuelo) en vez de ``project_root`` (el repo_destino que
    realmente se esta cerrando). Esa semantica anterior hacia el cierre de
    un destino estructuralmente imposible mientras CUALQUIER otra sesion
    dejara el motor sucio, sin relacion alguna con el estado real del
    destino (medido en vivo: ficha WOT-2026-058l, caso ``Crear_Texto_LLM``
    2026-08-21). El check ahora audita exclusivamente ``project_root``.

    Args:
        project_root: Raiz del repo_destino que se esta cerrando/empujando.

    Returns:
        CheckResult con passed=True si no hay cambios en el arbol de
        project_root.
    """
    try:
        result = subprocess.run(
            ["git", "status", "--short"],  # noqa: S607
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        # If git command itself fails, report as non-blocking WARN for
        # workspaces that are not git repos under external-motor topology.
        if result.returncode != 0:
            return CheckResult(
                name="Git Status Check",
                passed=True,
                output=f"Workspace no-repo (git exit {result.returncode}): {result.stderr.strip() or result.stdout.strip()}",
                is_blocking=False,
                skipped=True,
                skip_cause="NO_MEDIDO",
            )

        output = result.stdout.strip()
        passed = not output
        output = f"Arbol sucio detectado:\n{output}" if output else "Arbol Git limpio"

        return CheckResult(
            name="Git Status Check",
            passed=passed,
            output=output,
            is_blocking=True,
        )
    except FileNotFoundError:
        return CheckResult(
            name="Git Status Check",
            passed=True,
            output="Comando 'git' no encontrado en PATH (workspace no-repo tolerado)",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )


def run_validate_all(project_root: Path) -> CheckResult:
    """Ejecuta skills/validate_all.py de forma informacional.

    Args:
        project_root: Raiz del proyecto donde ejecutar la validacion.

    Returns:
        CheckResult con el estado (siempre no-bloqueante).
    """
    validate_all_path = _MOTOR_ROOT / "skills" / "validate_all.py"
    try:
        from runtime.motor_link import resolve_motor_root

        resolved_motor_root = resolve_motor_root(project_root)
        if resolved_motor_root is not None:
            candidate = resolved_motor_root / "skills" / "validate_all.py"
            if candidate.exists():
                validate_all_path = candidate
    except ImportError:
        pass

    result = run_subprocess_check(
        cmd=[sys.executable, str(validate_all_path)],
        name="Validate All (informacional)",
        project_root=project_root,
    )
    # Este check es informacional, no bloquea el exit code
    return CheckResult(
        name=result.name,
        passed=result.passed,
        output=result.output,
        is_blocking=False,
    )


def run_dod_metric_freshness_check(project_root: Path) -> CheckResult:
    """WOT-2026-070k: informe WARN de cifras sin ancla temporal (closeout).

    `check_dod_metric_freshness` nacio standalone (WOT-2026-034c declaro el
    cableado NON-GOAL de SU ticket) y murio huerfano: cero call-sites, owner
    archivado, y el SKIP sin root del orphan-check lo escondia en cada cierre.
    Se cablea AQUI en modo informe (no bloqueante): las violaciones vivas se
    reportan con nombre; bloquear con violaciones vivas romperia cada cierre
    y anclarlas es higiene con dueno propio, no de este gate. El modo
    fail-closed sigue disponible invocando el script standalone.

    WOT-2026-059r: hasta aqui el helper se saltaba SIEMPRE en un cierre real
    (el guard exige el prefijo de ids enlazado y solo su main() lo hacia) y,
    aun enlazado, devolvia passed=True, con lo que el informe no imprimia el
    recuento. Ahora enlaza el prefijo del link del destino y modela el WARN
    como passed=False con is_blocking=False.

    Before: project_root apunta al repo_destino con backlog.md y link con
        ticket_prefix.
    During: resuelve y enlaza el prefijo de ids del destino (mismo orden que
        el main() del guard), extrae la tabla viva con la MISMA funcion del
        contract (check_backlog_contract._extract_active_table, sin
        re-implementar el regex) y aplica find_violations real del guard.
        Enlaza un global del modulo del guard (idempotente).
    After: CheckResult passed=False + is_blocking=False (WARN) con el recuento
        y los ids cuando hay violaciones; passed=True sin ellas; skipped=True
        (passed=True) con el motivo si no hay backlog, prefijo resoluble o el
        guard falla. Ningun fallo de resolucion del prefijo, lectura o
        ejecucion del informe propaga ni bloquea; un fallo de import de los
        propios modulos (arriba del try) NO esta cubierto.
    """
    name = "DOD Metric Freshness (closeout, WARN)"
    backlog = project_root / ".agent" / "collaboration" / "backlog.md"
    if not backlog.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"No backlog.md at {backlog} (skipped)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        from scripts.check_backlog_contract import _extract_active_table
        from scripts.check_dod_metric_freshness import (
            bind_ticket_prefix,
            find_violations,
        )
        from scripts.prefix_resolver import resolve_ticket_alternation
    except ImportError:
        from check_backlog_contract import (
            _extract_active_table,  # type: ignore[no-redef]
        )
        from check_dod_metric_freshness import (  # type: ignore[no-redef]
            bind_ticket_prefix,
            find_violations,
        )
        from prefix_resolver import (  # type: ignore[no-redef]
            resolve_ticket_alternation,
        )
    # WOT-2026-059r: el guard exige el prefijo de ids ENLAZADO (fail-closed) y
    # solo su main() lo enlazaba; aqui, en un cierre real, nadie lo hacia y
    # find_violations lanzaba RuntimeError -> el informe de 070k se saltaba
    # siempre. Mismo orden y mismo origen que su main(): prefijo del link del
    # destino auditado, bind, y solo entonces find_violations. Sin prefijo
    # resoluble: skipped con el motivo del resolvedor (nunca un prefijo
    # inventado, nunca un pass mudo). El try cubre resolucion, bind, lectura y
    # guard; los imports de arriba (y su fallback) quedan fuera a proposito.
    try:
        # El resolvedor tambien va DENTRO del try: captura OSError y
        # JSONDecodeError pero un link con bytes no UTF-8 sube como
        # UnicodeDecodeError (subclase de ValueError) y, fuera del try,
        # romperia el cierre en vez de saltar el informe.
        alternation, prefix_err = resolve_ticket_alternation(project_root)
        if alternation is None:
            return CheckResult(
                name=name,
                passed=True,
                output=f"dod-metric informe no ejecutable: {prefix_err}",
                is_blocking=False,
                skipped=True,
                skip_cause="NO_MEDIDO",
            )
        bind_ticket_prefix(alternation)
        content = backlog.read_text(encoding="utf-8-sig")
        rows, _header = _extract_active_table(content)
        violations = find_violations(rows)
    except Exception as exc:
        return CheckResult(
            name=name,
            passed=True,
            output=f"dod-metric informe no ejecutable: {type(exc).__name__}: {exc}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    output = f"dod-metric violaciones={len(violations)}"
    if violations:
        output += (
            " -- cifras sin ancla temporal en la cola viva; "
            "ejecuta el script standalone para el detalle por fila: "
            + "; ".join(v.split(":")[0] for v in violations[:5])
        )
    # WARN = passed False + is_blocking False (patron 103b): el informe de
    # cierre solo imprime `output` cuando `not passed`, asi que con
    # passed=True el recuento quedaba invisible aunque el helper corriera.
    return CheckResult(
        name=name,
        passed=not violations,
        output=output,
        is_blocking=False,
        skipped=False,
    )


def run_backlog_contract_check(project_root: Path) -> CheckResult:
    """Gate bloqueante de cierre: la cola viva del backlog no tiene terminales.

    WOT-2026-015g: el contrato de cola viva (backlog.md) prohibe estados
    terminales (completed/done/closed/absorbed) en la tabla Vista rapida; deben
    archivarse a _archive/backlog_done.md. `validate_backlog` (en
    check_backlog_contract.py) YA detecta esto, pero hasta ahora ningun gate de
    --session-close lo invocaba: el archivado dependia de un paso manual que se
    omitio en 4 sesiones del 27-jun, dejando 10 completed en cola viva y el
    contract en rojo solo visible al ejecutarlo a mano.

    Este gate cierra ese hueco: se ejecuta SOLO en closeout-mode (la cola viva
    solo se valida al cerrar sesion, no en cada push). Si hay violaciones, el
    cierre se BLOQUEA (is_blocking=True) hasta archivar los terminales.

    Before: project_root apunta al repo_destino con .agent/collaboration/backlog.md.
    During: importa validate_backlog y lo aplica al backlog del destino.
    After: CheckResult passed=True si no hay violaciones; False (bloqueante) si las hay.
    """
    name = "Backlog Contract Check (closeout)"
    backlog = project_root / ".agent" / "collaboration" / "backlog.md"
    if not backlog.exists():
        # Sin backlog no hay cola viva que validar; no bloquea el cierre.
        return CheckResult(
            name=name,
            passed=True,
            output=f"No backlog.md at {backlog} (skipped)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        from scripts.check_backlog_contract import (
            _partition_prioridad_rows,
            validate_absorptions,
            validate_archive_landing_evidence,
            validate_archive_prose_preservation,
            validate_archive_row_arity,
            validate_archive_states,
            validate_archive_volume,
            validate_backlog,
            validate_live_archive_integrity,
            validate_lost_ids,
        )
        from scripts.check_backlog_dependency_graph import (
            run_backlog_dependency_graph_check,
        )
    except ImportError:
        from check_backlog_contract import (  # type: ignore[no-redef]
            _partition_prioridad_rows,
            validate_absorptions,
            validate_archive_landing_evidence,
            validate_archive_prose_preservation,
            validate_archive_row_arity,
            validate_archive_states,
            validate_archive_volume,
            validate_backlog,
            validate_live_archive_integrity,
            validate_lost_ids,
        )
    # WOT-2026-027i / WOT-2026-026z: the live<->archive duplicate check and the
    # archive arity check both need the destino root (they read the archive), so
    # they are wired here alongside validate_backlog rather than inside it.
    # WOT-2026-026t: `validate_archive_states` closes the MIRROR of the defect in
    # this function's own docstring. That text describes how terminal rows piled
    # up in the LIVE queue because no --session-close gate invoked the check; the
    # inverse leak -- a row archived while still `pending`, i.e. pending work
    # filed as history -- was measured at 18 rows on 2026-08-04 and was invisible
    # in BOTH surfaces. The check shipped wired only into the standalone CLI, so
    # the closeout path (the automated one, where it matters) did not run it: an
    # adversarial pass caught that omission here. Same lesson, third time:
    # a guard nobody invokes is a norm, not a barrier.
    # WOT-2026-054b: FOURTH time, same lesson, caught by a governance loop's
    # filesystem lens. `validate_archive_landing_evidence` shipped in the
    # standalone CLI only and was never wired here -- so the landing-evidence
    # contract was a norm, not a barrier, exactly like the docstring above says
    # was already learned three times. Wiring it required freezing the 86
    # censused legacy rows first (_LANDING_EVIDENCE_LEGACY_BASELINE): this check
    # is is_blocking=True, so wiring it without the baseline would have turned
    # every closeout red.
    violations = (
        validate_backlog(backlog)
        + validate_live_archive_integrity(project_root)
        + validate_archive_row_arity(project_root)
        + validate_archive_states(project_root)
        + validate_archive_landing_evidence(project_root)
        + validate_archive_prose_preservation(project_root)
        + validate_lost_ids(project_root)
    )
    # WOT-2026-587a: closeout must enforce absorption preservation.
    absorption_violations, absorption_warnings = validate_absorptions(project_root)
    violations += absorption_violations
    if violations:
        detail = "\n".join(f"  - {v}" for v in violations)
        output = (
            f"{len(violations)} violation(s) in {backlog}:\n{detail}\n"
            "Archive terminal tickets to _archive/backlog_done.md before closing "
            "(see WOT-2026-015i)."
        )
        return CheckResult(name=name, passed=False, output=output, is_blocking=True)
    # WOT-2026-058x: el recibo del censo (WOT-2026-052a) vivia SOLO en el
    # `main()` del CLI, asi que en ESTE camino -- el automatico, el que corre en
    # el closeout -- un `passed=True` volvia a significar "valide lo que se que
    # puedo validar" sin declarar cuanto quedo fuera. Se DECLARA la cobertura y,
    # si hay filas saltadas, se NOMBRAN. El caracter no-bloqueante NO cambia: el
    # DoD de 052a fijo WARN-nunca-ERROR y esta ficha no lo revisa.
    validadas_live, saltadas_live = _partition_prioridad_rows(backlog)
    validadas_arch, saltadas_arch = _partition_prioridad_rows(
        project_root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    )
    censo = (
        f"universo Prioridad-led (cola viva + archive): "
        f"validadas={len(validadas_live) + len(validadas_arch)} "
        f"saltadas={len(saltadas_live) + len(saltadas_arch)}"
    )
    saltadas_all = sorted(set(saltadas_live + saltadas_arch))
    if saltadas_all:
        censo += (
            "\n  WARN: fila(s) Prioridad-led no auditable(s) (id no canonico), "
            "invisibles a TODO validate_*: " + ", ".join(saltadas_all)
        )
    # WOT-2026-073a: archive volume collapse detection (WARN, non-blocking).
    # Append to output so the collapse is visible in the closeout path that
    # stayed silent during 072c; never add to violations (rc stays 0).
    archive_volume_warnings = validate_archive_volume(project_root)
    vol_lines = "\n".join(f"  {w}" for w in archive_volume_warnings)
    # WOT-2026-027e: dependency-graph check (phantom/hanging ids in the
    # "Depende de" cell). WARN, non-blocking: a stale dependency annotation is a
    # registration gap, not a reason to stop a closeout.
    dep_graph_result = run_backlog_dependency_graph_check(project_root)
    dep_graph_lines = (
        "\n".join(f"  WARN: {line}" for line in dep_graph_result.output.splitlines())
        if not dep_graph_result.passed
        else ""
    )
    output_parts = ["live queue contract holds", f"  {censo}"]
    if vol_lines:
        output_parts.append(vol_lines)
    if absorption_warnings:
        output_parts.extend(f"  {warning}" for warning in absorption_warnings)
    if dep_graph_lines:
        output_parts.append(dep_graph_lines)
    output = "\n".join(output_parts)
    return CheckResult(
        name=name,
        passed=True,
        output=output,
        is_blocking=True,
    )


def run_ghost_ticket_ids_check(project_root: Path) -> CheckResult:
    """WOT-2026-053i: un id CITADO en un commit publicado sin fila en el backlog.

    Cierra el hueco INVERSO al de `run_backlog_contract_check`. Aquel valida las
    FILAS que existen; este valida los ids que se CITARON en git y para los que
    nunca se escribio fila. Ninguna de las dos superficies lo ve: la cola no lo
    lista, el archive no lo tiene, y el contrato sale verde igual porque audita
    filas, no citas.

    MEDIDO 2026-08-09 (la fuga que lo origina): `WOT-2026-053f` se cito en un
    commit publicado con CI verde y no tenia fila. Esa MISMA fuga se habia
    corregido HORAS ANTES para `053e`, se documento su causa, y se repitio TRES
    commits despues con el ticket mas importante de la tanda. El censo posterior
    encontro 9 fantasmas historicos, no 1: no era descuido puntual sino un patron
    que ningun mecanismo miraba. Tercera vez de la misma leccion: lo que nadie
    invoca es una norma, no una barrera.

    NO BLOQUEANTE por decision declarada (`is_blocking=False`): la deuda historica
    esta anclada en `GHOST_BASELINE` y el guard solo avisa de fugas NUEVAS. Un
    fantasma es un fallo de REGISTRO, no de codigo -- se corrige anadiendo una
    fila, y frenar un cierre verde por eso convertiria una senal barata en un
    bloqueo caro. Si la fuga se repite pese al aviso, subirlo a bloqueante es
    trabajo de otro ticket, con su propia evidencia.

    Before: `project_root` es el repo_destino; el cwd es el repo git del motor.
    During: delega en `check_ghost_ticket_ids` (lee las dos superficies + git log).
    After: CheckResult passed=False (no bloqueante) nombrando cada fantasma.
    """
    name = "Ghost Ticket IDs (closeout)"
    try:
        from scripts.check_ghost_ticket_ids import (
            GHOST_BASELINE,
            collect_cited_ids,
            collect_row_ids,
        )
    except ImportError:
        from check_ghost_ticket_ids import (  # type: ignore[no-redef]
            GHOST_BASELINE,
            collect_cited_ids,
            collect_row_ids,
        )
    collab = project_root / ".agent" / "collaboration"
    if not collab.is_dir():
        return CheckResult(
            name=name,
            passed=True,
            output=f"No {collab} (skipped)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    cited = collect_cited_ids(Path.cwd(), 400)
    if cited is None:
        # SKIP explicito: un guard que no puede MEDIR no se inventa un verde.
        return CheckResult(
            name=name,
            passed=True,
            output="git unavailable; cannot measure (skipped)",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    rows = collect_row_ids(collab)
    ghosts = sorted(t for t in cited if t not in rows and t not in GHOST_BASELINE)
    if ghosts:
        detail = "\n".join(f"  - {t} (commit {cited[t]})" for t in ghosts)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(ghosts)} id(s) citados en git sin fila en ninguna "
                f"superficie:\n{detail}\nAnade su fila (terminal -> archive) "
                "antes de cerrar (WOT-2026-053i)."
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="ningun id publicado se quedo sin fila",
        is_blocking=False,
    )


def run_contract_formation_check(project_root: Path) -> CheckResult:
    """WOT-2026-023m(c): gate bloqueante de cierre sobre el CF triple del motor.

    ``validate_contract_formation`` ya validaba la ESTRUCTURA de charter +
    plan_graph + ticket_contracts, pero era un guard que NADIE invocaba (declarado
    en ``known_unwired``, owner 023m): un plan_graph mal formado no rompia ningun
    gate = verde de laboratorio. Este gate lo ENCHUFA (no es logica nueva) sobre
    los tres ficheros CANONICOS del motor (``repo_charter.md`` + ``plan_graph.md``
    en raiz + ``.agent/planning/ticket_contracts.md``). Se ejecuta SOLO en
    closeout-mode. El import es ESTATICO para que ``check_guard_wiring`` lo alcance
    (precedente: ``validate_observations``, 035b).

    Nota de ambito: valida el CF del MOTOR (donde viven los ficheros canonicos,
    sha 3fe1363), NO el plan_graph del workspace (esa es superficie de 025v).

    WOT-2026-024h: ``ticket_contracts.md`` ya NO se versiona en el motor
    (DEC-024H-001), asi que el "triple" pasa a ser un CONJUNTO VARIABLE: se valida
    lo que EXISTE. Exigir los tres habria convertido la retirada del seed en un
    SKIP SILENCIOSO que deja charter y plan_graph sin validar -- es decir, 024h
    habria apagado de rebote la barrera que 023m(c) acababa de encender. En
    dogfooding el motor puede seguir teniendo un ticket_contracts.md LOCAL
    (gitignored); si esta, tambien se valida.

    Before: motor_root resoluble. Ningun fichero CF es obligatorio.
    During: importa validate_contract_formation.main y lo corre sobre los ficheros
    CF del motor que existan (charter, plan_graph y -- si esta -- tickets).
    After: CheckResult passed=True si 0 errores; False (bloqueante) si el
    validador reporta errores de estructura. Si NO existe ninguno -> skip no
    bloqueante (un motor sin CF materializado no debe bloquear el push).
    """
    name = "Contract Formation Check (closeout)"
    charter = _MOTOR_ROOT / "repo_charter.md"
    plan_graph = _MOTOR_ROOT / "plan_graph.md"
    tickets = _MOTOR_ROOT / ".agent" / "planning" / "ticket_contracts.md"
    present: list[str] = []
    if charter.exists():
        present += ["--charter", str(charter)]
    if plan_graph.exists():
        present += ["--plan", str(plan_graph)]
    if tickets.exists():
        present += ["--tickets", str(tickets)]
    if not present:
        return CheckResult(
            name=name,
            passed=True,
            output="motor CF triple not materialized (skipped)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        from scripts.validate_contract_formation import main as validate_cf_main
    except ImportError:
        from validate_contract_formation import (
            main as validate_cf_main,  # type: ignore[no-redef]
        )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = validate_cf_main(present)
    if rc != 0:
        return CheckResult(
            name=name,
            passed=False,
            output=buf.getvalue().strip()
            or "validate_contract_formation reported errors",
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="motor CF triple valid (0 structure errors)",
        is_blocking=True,
    )


def run_workspace_contract_formation_check(project_root: Path) -> CheckResult:
    """WOT-2026-026l parte A: extiende el alcance del gate CF al repo_destino.

    ``run_contract_formation_check`` solo validaba el triple del MOTOR; el
    ``ticket_contracts.md`` del WORKSPACE (repo_destino) -- donde se acumularon
    72 contratos con 20 errores CF vivos -- NUNCA se miraba. Es el mismo defecto
    de alcance que ``check_encoding_guard`` tuvo cubriendo solo ``.py``
    ("barrera del alcance, no solo del mecanismo"). Este check hermano cubre la
    superficie del destino.

    FASE TRANSITORIA (WARN, no bloqueante): la deuda historica de esos 20 errores
    la limpia la parte B (sub-ticket WOT-2026-026m); bloquear ahora paralizaria
    todo cierre. Cuando B limpie la deuda, un ticket futuro sube este WARN a
    bloqueante para deuda CF NUEVA en el destino.

    Contrato del WARN en este runner (Codex contract-audit): ``run_preflight_check``
    imprime ``result.output`` SOLO si ``not result.passed``. Un WARN modelado como
    ``passed=True`` seria INVISIBLE -- justo la deuda-invisible que 026l combate.
    Por eso WARN == ``passed=False`` + ``is_blocking=False``, nunca ``passed=True``.

    Before: project_root resoluble. Si ``project_root.resolve() == _MOTOR_ROOT``
    (dogfooding del motor, sin destino separado) -> skip: ese ticket_contracts ya
    lo valida el triple del motor. Si el destino no tiene ticket_contracts -> skip.
    During: corre validate_contract_formation SOLO sobre el ticket_contracts del
    destino (no exige charter/plan_graph del destino: superficie de otro ticket).
    After: passed=True + skip si no aplica o esta limpio; passed=False +
    is_blocking=False (WARN visible con fichero+conteo+owner) si hay errores CF.
    """
    name = "Workspace Contract Formation Check (closeout, WARN)"
    # Skip: el motor como su propio project_root ya cubre su triple.
    if project_root.resolve() == _MOTOR_ROOT.resolve():
        return CheckResult(
            name=name,
            passed=True,
            output="project_root is the motor itself (covered by motor triple); skip",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    tickets = project_root / ".agent" / "planning" / "ticket_contracts.md"
    if not tickets.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"no workspace ticket_contracts.md at {tickets} (skip)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        from scripts.validate_contract_formation import main as validate_cf_main
    except ImportError:
        from validate_contract_formation import (
            main as validate_cf_main,  # type: ignore[no-redef]
        )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = validate_cf_main(["--tickets", str(tickets)])
    if rc != 0:
        out = buf.getvalue().strip()
        # Cuenta SOLO las lineas de error individuales (prefijo 'ERROR '), no la
        # linea-resumen 'ERRORS: N' del validador -- si no, el conteo sale +1.
        n_errors = sum(1 for ln in out.splitlines() if ln.startswith("ERROR "))
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"WARN: workspace ticket_contracts.md has {n_errors} CF structure "
                f"error(s) [owner: WOT-2026-026m]. WARN only until "
                f"WOT-2026-026m cleans the historical CF debt; then this becomes "
                f"blocking for NEW workspace CF debt.\n{out}"
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="workspace ticket_contracts.md CF-clean (0 structure errors)",
        is_blocking=False,
    )


def run_hook_delivery_check(project_root: Path) -> CheckResult:
    """Diseno v6: la memoria del hook SessionStart llega al modelo (WARN).

    Before: ``project_root`` resoluble; el guard vive en el motor.
    During: import estatico de `scripts.check_hook_delivery.evaluate` (solo
        lectura de transcripts de Claude Code; nunca lanza).
    After: `passed=True` para OK y SKIP (SKIP marcado `skipped=True`: "no habia
        nada que juzgar" no es "cumplido"); `passed=False` + `is_blocking=False`
        para WARN (patron WARN de `run_arranque_budget_check`).
    """
    from scripts.check_hook_delivery import evaluate

    name = "Hook Delivery Check (SessionStart -> modelo, Claude-only, WARN)"
    status, message = evaluate(project_root)
    if status == "WARN":
        return CheckResult(
            name=name, passed=False, output=f"WARN: {message}", is_blocking=False
        )
    return CheckResult(
        name=name,
        passed=True,
        output=f"{status}: {message}",
        is_blocking=False,
        skipped=status == "SKIP",
        skip_cause="NO_MEDIDO" if status == "SKIP" else None,
    )


def run_settings_canonical_drift_check(project_root: Path) -> CheckResult:
    """WOT-2026-166b: gate del proyecto y censo informativo de settings.

    Before: ``project_root`` es la raiz activa y ``_MOTOR_ROOT`` es el fallback
        del motor; el gate reutilizable vive en el motor.
    During: resuelve el motor enlazado, evalua el settings del proyecto y corre
        por separado el censo informativo contra esa raiz del motor.
    After: el veredicto del proyecto conserva su clasificacion y bloqueo; una
        incidencia del censo solo queda anotada en la salida.
    """
    name = "Settings Canonical Drift Check (WOT-2026-166b, project gate + fleet census)"

    motor_root = _MOTOR_ROOT
    try:
        from runtime.motor_link import resolve_motor_root
    except ImportError:
        resolve_motor_root = None  # type: ignore[assignment]
    if resolve_motor_root is not None:
        try:
            resolved_motor_root = resolve_motor_root(project_root)
        except Exception:
            resolved_motor_root = None
        if resolved_motor_root is not None:
            motor_root = resolved_motor_root

    try:
        from scripts.check_settings_canonical_drift import (
            ProjectSettingsEvaluation,
            evaluate_project_settings,
            main as drift_main,
        )

        try:
            evaluation = evaluate_project_settings(project_root, motor_root)
        except Exception as exc:
            evaluation = ProjectSettingsEvaluation(
                status="NO_VERIFICABLE",
                passed=False,
                is_blocking=True,
                skipped=False,
                output=f"NO_VERIFICABLE: error interno al evaluar settings: {exc}",
            )

        try:
            drift_main(["--project-root", str(motor_root)])
        except Exception as exc:
            print(f"WARN: censo de flota no ejecutable: {exc}")

        output = evaluation.output
        return CheckResult(
            name=name,
            passed=evaluation.passed,
            output=output,
            is_blocking=evaluation.is_blocking,
            skipped=evaluation.skipped,
            skip_cause="SIN_MATERIA" if evaluation.skipped else None,
        )
    except Exception as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"NO_VERIFICABLE: error interno del adaptador: {exc}",
            is_blocking=True,
        )


def run_arranque_budget_check(project_root: Path) -> CheckResult:
    """WOT-2026-103b: cablea el guard de presupuesto de arranque (CTL-2026-041a)
    en el prepush del motor, para que corra en TODO push de TODO destino que lo
    declare, en vez de quedar invocable solo a mano.

    Before: ``project_root`` resoluble. El guard vive en el DESTINO, no en el
    motor -- `<project_root>/scripts/check_arranque_budget.py`.
    During: si el script no existe en ese destino, SKIP sin coste (la mayoria
    de destinos no lo tienen todavia). Si existe, se invoca como subprocess
    (`sys.executable <script> --project-root <project_root>`); un `rc=2`
    (cadena de resolucion ausente) se trata como NO VERIFICABLE, nunca como
    passed=True silencioso. Un `WARN:` en stdout (presupuesto excedido) se
    propaga como WARN visible, nunca ocultado.
    After: `passed=True` + skip/limpio silencioso en el camino feliz;
    `passed=False` + `is_blocking=False` (patron WARN de
    `run_workspace_contract_formation_check`) si el script no es verificable o
    reporta WARN.
    """
    name = "Arranque Budget Check (CTL-2026-041a, WARN)"
    script = project_root / "scripts" / "check_arranque_budget.py"
    if not script.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"no {script} in this destino (skip)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--project-root", str(project_root)],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"WARN: arranque budget check NO VERIFICABLE (exec error: {exc})",
            is_blocking=False,
        )
    stdout = result.stdout or ""
    if result.returncode == 2:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                "WARN: arranque budget check NO VERIFICABLE (rc=2, cadena de "
                f"resolucion ausente). stdout: {stdout.strip()}"
            ),
            is_blocking=False,
        )
    if "WARN:" in stdout:
        return CheckResult(
            name=name,
            passed=False,
            output=f"WARN: arranque budget exceeded. {stdout.strip()}",
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="arranque budget within limits",
        is_blocking=False,
    )


def run_suite_regression_check(project_root: Path) -> CheckResult:
    """WOT-2026-062f: surface a persisted suite-regression WARN on every push.

    Before: ``project_root`` may or may not contain the runner's
        ``last-run.json`` artifact.
    During: read the additive ``suite_regression`` payload without checking
        freshness; only an explicit boolean ``present=true`` is a signal.
        Missing, malformed, or clean payloads pass silently.
    After: returns ``passed=False`` and ``is_blocking=False`` with the stored
        detail for a present regression, otherwise a quiet non-blocking pass.
        This signal never changes the preflight exit code.
    """
    name = "Suite Regression Check (WOT-2026-062f, WARN)"
    artifact = project_root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, TypeError, ValueError):
        return CheckResult(
            name=name,
            passed=True,
            output="",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    if not isinstance(payload, dict):
        return CheckResult(
            name=name,
            passed=True,
            output="",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    regression = payload.get("suite_regression")
    if not isinstance(regression, dict) or regression.get("present") is not True:
        return CheckResult(
            name=name,
            passed=True,
            output="",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    info = regression.get("info")
    warnings = regression.get("warnings")
    details = [str(info)] if isinstance(info, str) and info else []
    if isinstance(warnings, list):
        details.extend(str(item) for item in warnings if isinstance(item, str))
    return CheckResult(
        name=name,
        passed=False,
        output="WARN: " + ("\n".join(details) or "suite regression present"),
        is_blocking=False,
    )


def run_batch_run_accounting_check(project_root: Path) -> CheckResult:
    """WOT-2026-025k + WOT-2026-058t: accounting and predicate-input checks
    over autonomous batch_run reports.

    In a `batch_run_<ts>.json` from the autonomous ticket batch, `tickets{}`
    is the CANONICAL index of terminal states. `group_stop_reports` (GSR) must
    never reference a ticket ABSENT from `tickets{}`. Origin (F1 2026-07-16):
    PREDICATE #3 (`contabilidad_completa`) self-declared PASS with an
    incomplete `tickets{}`; an auditor re-deriving the universe SOLELY from
    `tickets{}` would silently lose GSR-only tickets -- a false green.

    WOT-2026-058t adds the flight-plan-input invariant to the same report:
    PREDICATE conditions 1/2 (`schema_valido`, `dag_aciclico`) claiming
    `exit_code: 0` for a `FP-` flight require a persisted DAG-JSON under the
    destination's `orchestrator_pipeline/flight_plans/`; a report claiming
    validation of a plan that does not exist is the same false-green family.

    WARN, not blocking: this reconciles HISTORICAL reports already on disk
    (`orchestrator_pipeline/reports/batch_run_*.json`); it is not a contract
    this ticket's own scope controls, so it never blocks a push/close. It
    exists to surface accounting gaps the moment a new report lands. The
    blocking leverage lives in the batch auditor, which cites
    `check_batch_run_accounting.py` directly (audit_autonomous_ticket_batch.md).

    Before: project_root resoluble; reports dir may or may not exist.
    During: imports check_batch_run_accounting.check_batch_run_accounting and
    check_flight_plan_persisted (static import so check_guard_wiring's AST
    walker reaches them) and runs them over every batch_run_*.json found.
    WOT-2026-066n adds the ABSENCE check: `check_batch_run_emitted` crosses the
    isolation receipts (proof a flight ran) against the batch_run reports. A
    RESOLVED receipt with no matching report is a flight that ran without its
    fail-closed output, which leaves the run unauditable.

    After: passed=True if no report has an orphan GSR ticket or a non-persisted
    claimed flight plan, AND no accredited flight lacks its batch_run (or none
    exist); passed=False + is_blocking=False
    (WARN, listing offending reports/findings) otherwise. Never raises:
    unreadable/malformed reports are skipped.
    """
    name = "Batch Run Accounting Check (GSR-subset + flight-plan, WARN)"
    from scripts.check_batch_run_accounting import (
        check_batch_run_accounting,
        check_batch_run_emitted,
        check_flight_plan_persisted,
    )

    reports_dir = project_root / "orchestrator_pipeline" / "reports"
    if not reports_dir.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"no {reports_dir} (skip)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    flight_plans_dir = project_root / "orchestrator_pipeline" / "flight_plans"

    findings: dict[str, list[str]] = {}
    # WOT-2026-066n: la AUSENCIA primero. El bucle de abajo solo ve los informes
    # que EXISTEN, asi que un vuelo que nunca emitio el suyo recorreria cero
    # elementos y pasaria en silencio -- el hueco que dejo WOT-2026-064a
    # entregado pero NO AUDITABLE.
    missing = check_batch_run_emitted(reports_dir)
    if missing:
        findings["<vuelos sin batch_run>"] = missing

    for report in sorted(reports_dir.glob("batch_run_*.json")):
        try:
            orphans = check_batch_run_accounting(report)
            plan_findings = check_flight_plan_persisted(report, flight_plans_dir)
        except (OSError, ValueError) as exc:
            findings[report.name] = [f"UNREADABLE: {exc}"]
            continue
        combined = list(orphans) + list(plan_findings)
        if combined:
            findings[report.name] = combined

    if findings:
        lines = [
            "WARN: batch_run accounting/flight-plan findings "
            "[owners: WOT-2026-025k, WOT-2026-058t]:"
        ]
        for report_name, items in findings.items():
            lines.append(f"  {report_name}: {', '.join(items)}")
        return CheckResult(
            name=name,
            passed=False,
            output="\n".join(lines),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            "every batch_run_*.json GSR ticket is present in tickets{} and "
            "every claimed flight plan is persisted"
        ),
        is_blocking=False,
    )


def _read_gov_scorecard(scorecard: Path) -> tuple[str, list[dict]]:
    """Lee el scorecard y clasifica su estado de legibilidad.

    Before: `scorecard` identifica el JSONL de rondas de gobierno.
    During: distingue ausencia, fichero vacio, lectura ilegible y contenido
    corrupto; omite lineas no JSON y conserva solo objetos dict.
    After: retorna `(estado, filas)`, donde `estado` es `missing`, `empty`,
    `unreadable`, `corrupt` o `ok`; nunca propaga errores de I/O o JSON.
    """
    try:
        scorecard_text = scorecard.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return "missing", []
    except (OSError, UnicodeError):
        return "unreadable", []

    rows: list[dict] = []
    saw_bad = False
    for line in scorecard_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            saw_bad = True
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            saw_bad = True
    if saw_bad:
        return "corrupt", rows
    if not scorecard_text.strip():
        return "empty", []
    return "ok", rows


def _gov_text_chars(value: object) -> int:
    """Normaliza `output_chars` para el filtro de texto de una ronda.

    Before: `value` procede de una fila JSONL y puede tener tipos mixtos.
    During: convierte enteros, floats y strings numericos; ignora booleanos y
    valores no numericos sin propagar excepciones.
    After: retorna un entero apto para comparar con cero.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return 0
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError, OverflowError):
            return 0
    return 0


def run_gov_rounds_adjudication_check(project_root: Path) -> CheckResult:
    """WOT-2026-048v: bloquea rondas de gobierno con texto sin adjudicar.

    Before: `project_root` puede no contener un scorecard legible y la sesion
    viva puede no estar resuelta desde scratch.
    During: lee el scorecard JSONL de la sesion viva, cruza rondas de
    `CONTRACT_AUDIT`/`MANAGER_REVIEW` con sus adjudicaciones y solo considera
    rondas que contienen texto. Una adjudicacion/supersede SOLO cuenta si su
    propio `session_id` coincide con la sesion EN CURSO (L10): adjudicar en
    OTRA sesion no satisface una ronda de esta sesion, para no mezclar
    gobierno historico con el cierre actual.
    After: retorna un check bloqueante verde cuando no hay rondas, la sesion no
    se puede resolver o todas las rondas estan adjudicadas (en la MISMA
    sesion); en caso contrario lista cada ronda de gobierno sin adjudicar.
    """
    from scripts.ensemble_dispatch import _adjudicated_cells
    from scripts.init_session_scratch import resolve_current_session_id

    name = "Government Rounds Adjudication Check (WOT-2026-048v, closeout)"
    sid = resolve_current_session_id(project_root)
    if sid is None:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP: sesion viva no resuelta (scratch); no se evalua "
                "adjudicacion de rondas de gobierno"
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )

    scorecard = project_root / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    scorecard_state, rows = _read_gov_scorecard(scorecard)
    if scorecard_state == "missing":
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"no hay scorecard en la sesion {sid}: no hubo rondas de gobierno "
                "(no ensembles)"
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    if scorecard_state == "unreadable":
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP: scorecard ilegible; no se puede evaluar adjudicacion "
                "(NO se afirma ausencia de rondas)"
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    if scorecard_state == "empty":
        return CheckResult(
            name=name,
            passed=True,
            output=f"no hubo rondas de gobierno en la sesion {sid} (no ensembles)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    if scorecard_state == "corrupt":
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP: scorecard corrupto/ilegible; no se puede evaluar "
                "adjudicacion (NO se afirma ausencia de rondas)"
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )

    # _adjudicated_cells auto-resuelve las filas ronda con outcome=="no-aportacion"
    # (la lente no aporto hallazgo), SALVO las non-sample
    # (transport_failed/quota/missing-nonce) que _is_non_sample_round descarta
    # de la auto-resolucion y por tanto SI cuentan como sin adjudicar. Declarado
    # en WOT-2026-048v.
    #
    # WOT-2026-048v (L10, CHANGES ronda 1 lente qwen4 BA273): la exencion
    # `event == "ronda"` reabria el falso VERDE que L10 prohibe. La clave de
    # `_adjudicated_cells` es (ticket, ronda, rol) SIN session_id, asi que una
    # ronda MUDA (no-aportacion) de OTRA sesion con la MISMA clave tapaba en
    # silencio una ronda CON TEXTO de la sesion en curso. El filtro correcto
    # exige session_id == sid para TODA celda retenida, sin excepcion: la
    # leniencia same-session de no-aportacion se conserva igual, porque esas
    # filas llevan su PROPIO session_id == sid (poblado por `_record_round`
    # via `resolve_default_session_id`), y la fuga cross-session cierra.
    all_adjudicated = _adjudicated_cells(rows)
    adjudicated = {
        key for key, row in all_adjudicated.items() if row.get("session_id") == sid
    }

    universe = [
        row
        for row in rows
        if row.get("event") == "ronda"
        and row.get("session_id") == sid
        and str(row.get("phase")).upper().replace("-", "_")
        in {"CONTRACT_AUDIT", "MANAGER_REVIEW"}
    ]
    if not universe:
        return CheckResult(
            name=name,
            passed=True,
            output=f"no hubo rondas de gobierno en la sesion {sid} (no ensembles)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    unadj = [
        row
        for row in universe
        if (
            row.get("ticket"),
            row.get("ronda"),
            row.get("rol"),
        )
        not in adjudicated
        and _gov_text_chars(row.get("output_chars")) > 0
    ]
    if unadj:
        lines = [
            "FAIL: rondas de gobierno con texto sin adjudicar en la sesion "
            f"{sid} (WOT-2026-048v):"
        ]
        lines.extend(
            f"{row.get('ticket')}/ronda {row.get('ronda')}/{row.get('rol')}"
            for row in unadj
        )
        return CheckResult(
            name=name,
            passed=False,
            output="\n".join(lines),
            is_blocking=True,
        )
    exigidas = [row for row in universe if _gov_text_chars(row.get("output_chars")) > 0]
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"todas las rondas de gobierno con texto de la sesion {sid} estan "
            f"adjudicadas ({len(exigidas)} con texto; "
            f"{len(universe) - len(exigidas)} mudas sin adjudicacion requerida)"
        ),
        is_blocking=True,
    )


def _batch_run_for_receipt(reports_dir: Path, receipt: Path) -> Path | None:
    """El `batch_run` contra el que anclar el recibo, o None si no hay ancla.

    WOT-2026-058s. **El ancla NO puede elegirla el propio recibo.** Un primer
    intento resolvia `batch_run_<receipt['flight']>.json`, y eso deja al recibo
    auto-eximirse: si miente en `flight`, el fichero no existe, el ancla sale
    `None` y la capa de pertenencia no opina -- exactamente el recibo ajeno que
    §4.bis punto 4 declara falso_verde. Medido 2026-08-23 sobre una copia del
    arbol real: con `flight` ajeno el ancla desaparecia y el hallazgo no salia.

    Se ancla por lo que hay EN DISCO: si el directorio contiene exactamente UN
    `batch_run_*.json`, ese es el vuelo de esta corrida y el recibo se contrasta
    contra el. Con cero (aun sin cerrar) o con varios (el ancla seria ambigua, y
    elegir mal es el falso positivo de 2026-08-13) se devuelve None: esta capa
    prefiere callar antes que acusar con el ancla equivocada.

    Before: `reports_dir` existe. During: solo un glob, sin leer el recibo.
    After: la ruta si hay exactamente uno; None en cualquier otro caso. No lanza.
    """
    candidates = sorted(reports_dir.glob("batch_run_*.json"))
    return candidates[0] if len(candidates) == 1 else None


def _glob_isolation_receipts(reports_dir: Path):
    """Yield every isolation receipt: flat layout and per-flight directory layout.

    WOT-2026-068j: the orchestrator prompt mandates a per-flight directory so
    that consecutive flights sharing the same `reports/` dir never collide.
    Consumers MUST read BOTH layouts; a reader that only scans the old pattern
    is blind to every per-flight receipt written after this change.

    Before: `reports_dir` is the reports directory (may not exist).
    After: a generator yielding receipt paths (both flat and per-flight).
    """
    if not reports_dir.is_dir():
        return
    for receipt in sorted(reports_dir.glob("start_context_isolation*.json")):
        yield receipt
    per_flight_root = reports_dir / "start_context_isolation"
    if per_flight_root.is_dir():
        for receipt in sorted(per_flight_root.rglob("receipt.json")):
            yield receipt


def run_seal_staleness_check(project_root: Path) -> CheckResult:
    """WOT-2026-055c: seal-staleness over start_context_isolation receipts.

    The start-context-isolation receipt of Paso 0-bis is a DUAL-CONTRACT gate
    that until today only a human audit verified. This check runs the
    seal-staleness guard (`check_seal_staleness.py`: integrity triple-via,
    temporal order, semantic-freshness heuristic) over every
    ``start_context_isolation*.json`` and
    ``start_context_isolation/<flight>/receipt.json`` (WOT-2026-068j) present
    in the destino's reports dir, so a stale/counterfeit receipt surfaces at
    closeout instead of riding along.

    WARN, not blocking, for the same reason as its sibling
    ``run_batch_run_accounting_check``: it reconciles receipts already on disk
    (legacy flights predate ``scope``/bytes/lines), so it never blocks a
    push/close by itself. It exists to surface the moment a bad seal lands.

    Before: project_root resoluble; reports dir may or may not exist.
    During: imports `check_seal_staleness.check_seal_staleness` (static import
    so check_guard_wiring's AST walker reaches it) and runs it over each
    receipt found; ``[WARN]`` findings never fail the result.
    After: passed=True if no receipt has a hard finding (or none exist);
    passed=False + is_blocking=False (WARN, listing offending receipts)
    otherwise. Never raises: unreadable/malformed receipts are listed.
    """
    name = "Seal-Staleness Check (start_context_isolation, WARN)"
    from scripts.check_seal_staleness import check_seal_staleness

    reports_dir = project_root / "orchestrator_pipeline" / "reports"
    if not reports_dir.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"no {reports_dir} (skip)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    findings: dict[str, list[str]] = {}
    for receipt in _glob_isolation_receipts(reports_dir):
        # WOT-2026-058s: pasar el ANCLA de pertenencia, o la capa queda INERTE.
        # Medido 2026-08-23 por dos auditorias independientes: sin
        # `batch_run_path` un recibo de OTRO vuelo pasaba SIN HALLAZGOS, asi que
        # el guard mordia en sus tests y no miraba donde ocurre el fallo
        # ("barrera del alcance"); §4.bis punto 4 lo declara falso_verde.
        #
        # El ancla se deriva del PROPIO recibo (su `flight`), nunca de un vuelo
        # externo: contrastar contra el ancla equivocada es el falso positivo
        # que ese mismo punto documenta (2026-08-13, estuvo a punto de destruir
        # una acreditacion legitima). Si el recibo no nombra su vuelo, o su
        # batch_run no esta en disco, se pasa `None` y esta capa simplemente no
        # opina -- nunca inventa un ancla.
        batch_run = _batch_run_for_receipt(reports_dir, receipt)
        # WOT-2026-066z / DEC-066Z-001: el ancla del prompt REALMENTE ejecutado
        # viaja DENTRO del recibo (campo `prompt_executed_path`, nivel 2 de la
        # cascada de `_prompt_integrity`): este camino automatico sigue SIN
        # pasar `prompt_path`; el arg es nivel 1, reservado al uso CLI/humano.
        # Un recibo sin el campo cae al nivel 3 legacy (`receipt["prompt_path"]`,
        # conservado por decision: deuda declarada en DEC-066Z-001 sec 4). Un
        # vuelo SIN `batch_run` y sin ancla derivable NO se convierte en rojo
        # garantizado: con un recibo conforme esta capa calla (DoD 4 del ticket).
        try:
            found = check_seal_staleness(
                receipt, batch_run_path=batch_run, project_root=project_root
            )
        except (OSError, ValueError) as exc:
            findings[receipt.name] = [f"UNREADABLE: {exc}"]
            continue
        hard = [f for f in found if not f.startswith("[WARN]")]
        if hard:
            findings[receipt.name] = hard

    if findings:
        lines = ["WARN: seal-staleness finding(s) [owner: WOT-2026-055c]:"]
        for receipt_name, found in findings.items():
            lines.append(f"  {receipt_name}:")
            lines.extend(f"      {f}" for f in found)
        return CheckResult(
            name=name,
            passed=False,
            output="\n".join(lines),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="every start_context_isolation* receipt is fresh and intact (WOT-2026-068j per-flight dir)",
        is_blocking=False,
    )


# --- WOT-2026-040o: recibo de auditoria-hermana antes del push ---------------

#: Veredictos del auditor hermana que AUTORIZAN el push (canonicos de
#: `prompts/audit_autonomous_ticket_batch.md` S.7). Los dos rojos y un
#: veredicto ausente/ilegible NO autorizan.
_SIBLING_AUDIT_GREEN = frozenset({"APROBADO", "APROBADO_CON_NITS"})

#: Claves donde el `batch_run` declara el desenlace del vuelo. Cualquiera que
#: contenga "DONE" marca el vuelo como TERMINADO y por tanto deudor de recibo.
_BATCH_DONE_KEYS = ("verdict", "batch_final_status", "state_at_end")

#: Claves donde el recibo registra el sha de cada repo auditado: el prompt fija
#: `topology.repos[].sha`, y los recibos reales usan tambien las variantes
#: `sha_live_at_audit_time`/`sha_at_batch_end` cuando HEAD se movio durante la
#: auditoria. Se prueban TODAS: basta que UNA resuelva en el repo real.
_TOPOLOGY_SHA_KEYS = ("sha", "sha_live_at_audit_time", "sha_at_batch_end")


def _batch_run_is_done(payload: dict) -> bool:
    """True si el `batch_run` declara el vuelo TERMINADO.

    Antes: `payload` es el `batch_run` parseado.
    Durante: inspecciona `_BATCH_DONE_KEYS` buscando "DONE" (case-insensitive)
        en cualquiera de los campos de desenlace.
    Despues: True si alguno lo declara; False si ninguno (o su forma es
        desconocida -- no se inventa un veredicto).
    """
    for key in _BATCH_DONE_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and "DONE" in value.upper():
            return True
    return False


def _is_tracked(project_root: Path, path: Path) -> bool:
    """True si `path` esta versionado en el repo de `project_root`.

    Antes: `project_root` con `.git`; `path` bajo su arbol.
    Durante: un `git ls-files --error-unmatch` read-only (via
        `_sibling_git_probe`).
    Despues: True si rc==0 (versionado); False en cualquier otro caso (incluido
        git ausente). Solo se invoca cuando `.git` existe.
    """
    try:
        rel = path.relative_to(project_root).as_posix()
    except ValueError:
        return False
    probe = _sibling_git_probe(
        ["-C", str(project_root), "ls-files", "--error-unmatch", "--", rel]
    )
    return probe is not None and probe.returncode == 0


def _sibling_audit_batch_runs(reports_dir: Path, project_root: Path) -> list[Path]:
    """Los `batch_run_*.json` del CIERRE QUE SE EMPUJA (nunca la historia).

    Un vuelo historico ya esta versionado: su `batch_run` vive en `origin/main`
    y NO lo introduce esta publicacion, asi que no se le exige recibo AHORA --
    seria un falso-rojo sobre deuda ajena. Un `batch_run` NUEVO (no versionado)
    solo puede venir del vuelo que este cierre empuja: es el mismo principio
    "no hay deuda heredada propia" de `run_landed_evidence_shape_check`.

    Antes: `reports_dir` existe; `project_root` puede o no ser repo git.
    Durante: glob + (si hay `.git`) un `ls-files` read-only por candidato.
    Despues: los candidatos de este cierre. Sin `.git` (fixture hermetica)
        devuelve TODOS: en un arbol no versionado no hay historia que excluir.
    """
    candidates = sorted(reports_dir.glob("batch_run_*.json"))
    if not (project_root / ".git").exists():
        return candidates
    return [c for c in candidates if not _is_tracked(project_root, c)]


def _resolve_audit_receipt_path(
    raw: str, project_root: Path, reports_dir: Path
) -> Path:
    """Resuelve la ruta del recibo declarada por `sibling_audit.report_json`.

    Admite ruta absoluta, relativa a `project_root` (la forma real:
    `orchestrator_pipeline/reports/audit_...json`) o relativa a `reports_dir`.
    Devuelve la primera que EXISTE; si ninguna, la resolucion relativa a
    `project_root` (para que el hallazgo nombre una ruta concreta y accionable).
    """
    p = Path(raw)
    if p.is_absolute():
        return p
    for base in (project_root, reports_dir):
        cand = base / raw
        if cand.exists():
            return cand
    return project_root / raw


def _ledger_verdict(
    receipt_path: Path, receipt: dict, reports_dir: Path
) -> tuple[object, list[str]]:
    """(veredicto VIGENTE, hallazgos) del recibo, via el ledger append-only.

    `WOT-2026-054c` dejo `resolve_audit_ledger` como resolvedor PURO sin
    consumidor; este es su call-site. Un evento posterior de adjudicacion puede
    ANULAR un veredicto verde (`resulting_status`), asi que el veredicto se lee
    de la cadena, no solo del JSON original.

    Antes: `receipt` parseado; `receipt_path` con nombre canonico.
    Durante: extrae el `subject_ts` del nombre y resuelve la cadena (read-only).
    Despues: el veredicto vigente y los hallazgos de cadena ([] si es ORIGINAL).
    """
    findings: list[str] = []
    verdict: object = receipt.get("verdict")
    try:
        from scripts.resolve_audit_ledger import (
            _extract_ts_from_filename,
            resolve_ledger,
        )
    except ImportError:  # pragma: no cover - motor en sys.path
        from resolve_audit_ledger import (  # type: ignore[no-redef]
            _extract_ts_from_filename,
            resolve_ledger,
        )
    subject_ts = _extract_ts_from_filename(receipt_path.name)
    if not subject_ts:
        return verdict, findings
    ledger = resolve_ledger(reports_dir, subject_ts)
    if ledger.status in {"NOT_FOUND", "PARSE_ERROR", "INDETERMINADO"}:
        findings.append(
            f"cadena del ledger irresoluble ({ledger.status}) para "
            f"{receipt_path.name}: {ledger.errors}"
        )
    elif ledger.status == "SUPERSEDED" and ledger.current_event_data:
        verdict = ledger.current_event_data.get("resulting_status", verdict)
    return verdict, findings


def _isolation_findings(receipt: dict) -> list[str]:
    """Hallazgos del bloque `isolation` (contexto FRESCO + read-only)."""
    isolation = receipt.get("isolation")
    if not isinstance(isolation, dict):
        return ["recibo sin bloque `isolation` (no prueba contexto fresco)"]
    findings: list[str] = []
    b1 = isolation.get("b1")
    if not isinstance(b1, str) or "fresh-context" not in b1.lower():
        findings.append(f"`isolation.b1` no declara fresh-context: {b1!r}")
    if isolation.get("b3_read_only") is not True:
        findings.append(
            "`isolation.b3_read_only` no es True (el auditor no fue read-only: "
            "pudo ser maker de lo que verifica)"
        )
    return findings


def _topology_repo_finding(entry: object) -> str | None:
    """Hallazgo de UN repo de `topology.repos`, o None si cita un sha REAL.

    Un sha de fixture (fabricado, de otro arbol) no resuelve en el repo real;
    ese es el discriminante de "datos REALES" frente a la autocertificacion.
    """
    if not isinstance(entry, dict):
        return f"topology.repos con entrada no-objeto: {entry!r}"
    repo_path = entry.get("path")
    shas = [
        entry[k]
        for k in _TOPOLOGY_SHA_KEYS
        if isinstance(entry.get(k), str) and entry.get(k)
    ]
    label = entry.get("role") or repo_path or "<repo>"
    if not shas:
        return f"topology repos {label!r} sin sha registrado"
    if isinstance(repo_path, str) and Path(repo_path).exists():
        for sha in shas:
            probe = _sibling_git_probe(
                [
                    "-C",
                    repo_path,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"{sha}^{{commit}}",
                ]
            )
            if probe is not None and probe.returncode == 0:
                return None
    return (
        f"topology repos {label!r}: ningun sha {shas} resuelve como commit en "
        "el repo real (recibo medido contra otra cosa: fixture, no datos REALES)"
    )


def _topology_findings(receipt: dict) -> list[str]:
    """Hallazgos de `topology.repos` (evidencia de haber medido datos REALES)."""
    topology = receipt.get("topology")
    repos = topology.get("repos") if isinstance(topology, dict) else None
    if not isinstance(repos, list) or not repos:
        return [
            "recibo sin `topology.repos`: no hay evidencia de haber medido "
            "contra repos REALES (no el fixture del vuelo)"
        ]
    findings: list[str] = []
    for entry in repos:
        finding = _topology_repo_finding(entry)
        if finding:
            findings.append(finding)
    return findings


def _audit_receipt_findings(
    payload: dict, project_root: Path, reports_dir: Path
) -> list[str]:
    """Hallazgos del recibo de auditoria-hermana de UN `batch_run` TERMINADO.

    Exige las TRES propiedades del DoD:
      1. VERDE -- veredicto canonico autorizador, resuelto via
         `resolve_audit_ledger` (que honra una anulacion posterior);
      2. CONTEXTO FRESCO -- `isolation.b1` fresh-context y `b3_read_only` True;
      3. DATOS REALES -- cada repo de `topology` cita un sha que RESUELVE en el
         repo real (un sha de fixture no resuelve: 040c).

    Antes: `payload` es el `batch_run` parseado; `project_root`/`reports_dir`
        resueltos.
    Durante: sin escrituras; lee el recibo (`utf-8-sig`) y delega la cadena, el
        aislamiento y la topologia en sus helpers.
    Despues: `[]` si el recibo satisface las tres; si no, la lista de motivos.
    """
    sibling = payload.get("sibling_audit")
    if not isinstance(sibling, dict):
        return [
            "sin bloque `sibling_audit`: la condicion 6 (`auditor_emitido`) no "
            "fue resuelta por una auditoria hermana (el ejecutor no puede "
            "auto-certificarla, WOT-2026-023v)"
        ]
    report_raw = sibling.get("report_json")
    if not isinstance(report_raw, str) or not report_raw.strip():
        return ["`sibling_audit` sin `report_json` (ruta del recibo)"]
    receipt_path = _resolve_audit_receipt_path(report_raw, project_root, reports_dir)
    if not receipt_path.exists():
        return [f"el recibo citado no existe en disco: {report_raw}"]
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return [f"recibo ilegible ({receipt_path.name}): {exc}"]
    if not isinstance(receipt, dict):
        return [f"recibo sin objeto JSON ({receipt_path.name})"]

    verdict, findings = _ledger_verdict(receipt_path, receipt, reports_dir)
    if verdict not in _SIBLING_AUDIT_GREEN:
        findings.append(
            f"veredicto NO autorizador: {verdict!r} (se exige uno de "
            f"{sorted(_SIBLING_AUDIT_GREEN)})"
        )
    findings.extend(_isolation_findings(receipt))
    findings.extend(_topology_findings(receipt))
    return findings


def run_sibling_audit_check(project_root: Path) -> CheckResult:
    """WOT-2026-040o: sin recibo de auditoria-hermana VERDE, fresh-context y
    contra datos REALES no hay push ni archive-done.

    La norma "auditoria hermana ANTES del push"
    (`prompts/audit_autonomous_ticket_batch.md` S.0/S.7) era una NORMA: `040b`
    se pusheo y archivo `done` ANTES de que su propia auditoria cazara un
    false-green, y `040c` se autocertifico VERDE contra su propio fixture. Este
    check la convierte en BARRERA: un `batch_run` TERMINADO del cierre que se
    empuja debe llevar su recibo hermana valido.

    CABLEADO: import ESTATICO de `scripts.resolve_audit_ledger` en el cuerpo (no
    solo el nombre) para que `check_guard_wiring` alcance el call-site. Es
    BLOQUEANTE: un veredicto no autorizador, un contexto no-fresco o una
    topologia que no resuelve ABORTAN el cierre.

    ALCANCE (frontera declarada): el gate juzga los `batch_run` NO versionados
    (los del cierre que se empuja); la historia versionada no se re-juzga. El
    ejecutor aun podria FORJAR un recibo que declare fresh-context: cerrar ese
    residuo exige un ancla EXTERNA al ejecutor (deuda de `WOT-2026-044r`/`055c`);
    aqui se exige la PROPIEDAD declarada + veredicto + topologia real, no la
    anti-falsificacion criptografica.

    Antes: `project_root` resoluble.
    Durante: lee los `batch_run_*.json` del reports dir del destino, filtra los
        del cierre (no versionados) y, por cada uno TERMINADO, resuelve su
        recibo hermana y verifica verde/fresh-context/datos-reales. Read-only.
    Despues: SKIP nombrado si no hay reports dir o ningun vuelo del cierre con
        `batch_run` terminado; PASS si todos tienen recibo valido; FAIL
        bloqueante listando los motivos por vuelo.
    """
    name = "Sibling Audit Receipt (WOT-2026-040o)"
    reports_dir = project_root / "orchestrator_pipeline" / "reports"
    if not reports_dir.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no {reports_dir} (sin vuelos auditables)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    done_runs: list[tuple[Path, dict]] = []
    for run in _sibling_audit_batch_runs(reports_dir, project_root):
        try:
            payload = json.loads(run.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and _batch_run_is_done(payload):
            done_runs.append((run, payload))
    if not done_runs:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP: ningun `batch_run` TERMINADO del cierre que se empuja "
                "(sin vuelo que exija recibo de auditoria-hermana)"
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )

    failures: dict[str, list[str]] = {}
    for run, payload in done_runs:
        reasons = _audit_receipt_findings(payload, project_root, reports_dir)
        if reasons:
            failures[run.name] = reasons

    if failures:
        lines = [
            "sin recibo de auditoria-hermana valido para el vuelo que se "
            "empuja (WOT-2026-040o):"
        ]
        for run_name, reasons in failures.items():
            lines.append(f"  {run_name}:")
            lines.extend(f"      - {r}" for r in reasons)
        lines.append(
            "El recibo debe ser VERDE (APROBADO/APROBADO_CON_NITS), de contexto "
            "FRESCO (isolation.b1 fresh-context, b3_read_only) y medido contra "
            "datos REALES (topologia que resuelve). Esto ABORTA el cierre."
        )
        return CheckResult(
            name=name,
            passed=False,
            output="\n".join(lines),
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"{len(done_runs)} vuelo(s) terminado(s) con recibo de "
            "auditoria-hermana verde, fresh-context y contra datos reales."
        ),
        is_blocking=False,
    )


def run_contract_reconcile_check(project_root: Path) -> CheckResult:
    """WOT-2026-024e: frozen contracts in ticket_contracts.md with no scheduling
    row (the batch reads only backlog.md, so it can never execute them).

    The SCRIPT is fail-closed (check_contract_backlog_reconcile.find_orphans lists
    them). The WARN/FAIL verdict lives HERE: WARN by default (is_blocking=False,
    reports but does not fail the close), FAIL when CONTRACT_RECONCILE_STRICT=1
    (is_blocking=True). The toggle is what keeps this a real barrier (it CAN block
    on demand) rather than a never-blocks reporter (WOT-2026-024e / M20).
    """
    name = "Contract-Backlog Reconcile (WOT-2026-024e)"
    strict = os.environ.get("CONTRACT_RECONCILE_STRICT", "").strip() == "1"
    try:
        from scripts.check_contract_backlog_reconcile import find_orphans
    except ImportError:
        from check_contract_backlog_reconcile import (
            find_orphans,  # type: ignore[no-redef]
        )
    orphans = find_orphans(project_root)
    if orphans:
        detail = "\n".join(f"  - {t}" for t in orphans)
        mode = (
            "BLOCKING (CONTRACT_RECONCILE_STRICT=1)."
            if strict
            else "WARN only; set CONTRACT_RECONCILE_STRICT=1 to block."
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(orphans)} frozen contract(s) with no scheduling row:\n{detail}\n"
                f"Materialize a backlog row for each (human action). {mode}"
            ),
            is_blocking=strict,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="every frozen contract has a scheduling row",
        is_blocking=strict,
    )


def run_distributable_planning_check(project_root: Path) -> CheckResult:
    """WOT-2026-024h (C4'): la superficie DISTRIBUIBLE no puede llevar contratos
    de planning REALES del motor.

    Barrera de la retirada decidida en DEC-024H-001 (opcion c): el motor dejo de
    versionar ``.agent/planning/ticket_contracts.md`` porque sus 3 contratos de
    dogfooding (021k/023r/023s) aterrizaban en CADA destino nuevo (medido: un
    ``--install`` real depositaba 3 cabeceras ``## WOT-``). Sin este gate, el seed
    puede volver por la puerta de atras y nadie se entera hasta el siguiente
    destino contaminado.

    Ambito: mide lo que VIAJA -- los paths de planning de ``MANIFEST.workspace``
    tal como estan EN EL ARBOL DE TRABAJO. Estar gitignored NO exime: el
    instalador copia del filesystem, asi que un contrato untracked bajo esa ruta
    llega igual al destino (medido en la ruta productiva; una version previa de
    este gate filtraba por git-tracked y daba FALSO VERDE sobre ese caso).
    Un gate sobre "hay planning" seria falso-rojo permanente; la propiedad
    correcta es "hay contratos REALES en lo que el instalador copiaria".

    BLOQUEANTE a proposito (no WARN opt-in): a diferencia de la deuda historica de
    un destino, esto es un invariante del motor que HOY ya se cumple, asi que no
    puede haber falso-rojo legacy que amnistiar. El import es ESTATICO para que
    ``check_guard_wiring`` lo alcance (precedente: ``validate_observations``, 035b).

    Before: project_root resoluble; el gate mide el MOTOR (_MOTOR_ROOT), no el destino.
    During: ejecuta find_contaminated sobre la superficie distribuible del motor.
    After:  passed=True si no hay contaminacion; False (bloqueante) con el listado
            de fichero->ids si la hay. Read-only.
    """
    name = "Distributable Planning Clean (WOT-2026-024h)"
    try:
        from scripts.check_distributable_planning_clean import find_contaminated
    except ImportError:
        from check_distributable_planning_clean import (
            find_contaminated,  # type: ignore[no-redef]
        )
    hits = find_contaminated(_MOTOR_ROOT)
    if hits:
        detail = "\n".join(
            f"  - {rel}: {', '.join(sorted(set(ids)))}"
            for rel, ids in sorted(hits.items())
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(hits)} distributable planning file(s) carry REAL motor "
                f"contracts (they would travel to every fresh destination):\n{detail}\n"
                "Migrate them to the WORKSPACE ticket_contracts.md (non-destructive "
                "append) and `git rm --cached` the file. Do NOT add a neutral seed: "
                "CG-WOT-2026-024h proved no form passes validate_contract_formation."
            ),
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="no distributable planning surface carries real motor contracts",
        is_blocking=True,
    )


def run_collaboration_state_clean_check(project_root: Path) -> CheckResult:
    """WOT-2026-026x (c): el motor no reintroduce estado operativo de collaboration.

    Barrera de la retirada de DEC-025B-001 (commit b4379a93): el motor dejo de
    trackear y de declarar distribuible las proyecciones de ``.agent/collaboration/``.
    Este gate cace la reintroduccion por las DOS puertas: (i) volver a trackearlas en
    el indice del motor, (ii) volver a declarlas en ``MANIFEST.distribute`` (lo que
    el instalador copiaria del filesystem -- 024h: la oracle de "viaja" es la
    declaracion, no el tracking).

    BLOQUEANTE a proposito: es un invariante del motor que HOY ya se cumple, no hay
    deuda legacy que amnistiar. El import es ESTATICO para que ``check_guard_wiring``
    lo alcance (precedente: ``run_distributable_planning_check``, 024h).

    Before: el gate mide el MOTOR (_MOTOR_ROOT), no el destino.
    During: ejecuta find_violations sobre la raiz del motor (git ls-files + MANIFEST).
    After:  passed=True si ambas superficies estan limpias; False (bloqueante) con el
            listado de ficheros trackeados / lineas declaradas si reintroducen estado.
    """
    name = "Collaboration State Clean (WOT-2026-026x c)"
    try:
        from scripts.check_collaboration_state_clean import find_violations
    except ImportError:
        from check_collaboration_state_clean import (
            find_violations,  # type: ignore[no-redef]
        )
    violations = find_violations(_MOTOR_ROOT)
    if violations:
        parts = [
            f"  - TRACKeado en el indice del motor: {rel}"
            for rel in violations.get("tracked", [])
        ]
        parts += [
            f"  - DECLARADO distribuible en MANIFEST.distribute: {line}"
            for line in violations.get("declared", [])
        ]
        detail = "\n".join(parts)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"operational collaboration state reintroduced in the motor (travel "
                f"risk / repo-hygiene break; DEC-025B-001 removed it on purpose):\n{detail}\n"
                "`git rm --cached` the tracked file (leave it in .gitignore) and remove "
                "any .agent/collaboration/ line from MANIFEST.distribute. Do NOT add an "
                "allowlist entry: exceptions require an explicit ADR."
            ),
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="motor neither tracks nor declares operational collaboration state",
        is_blocking=True,
    )


def run_guard_wiring_orphan_check(project_root: Path) -> CheckResult:
    """WOT-2026-026v: deuda declarada cuyo ticket dueno ya esta ARCHIVADO.

    Por que AQUI y no en el hook de pre-commit. `check_guard_wiring` ya corre en
    pre-commit, pero ALLI no hay destino que consultar: el hook corre sobre el motor
    y no puede llevar cableada una ruta de esta maquina sin dejar de ser portable
    (justo lo que prohibe check_distribution_agnostic). Sin destino, la deteccion de
    huerfanos SKIPEA -- y un SKIP permanente convierte la capacidad en una NORMA que
    depende de que alguien recuerde pasar la flag, no en una barrera. El cierre SI
    conoce el destino (`project_root`), asi que es la superficie que corre sola donde
    la comprobacion puede ser REAL. Hallazgo del review adversarial del propio ticket.

    WARN (is_blocking=False) a proposito: la deuda huerfana que existe HOY es
    historica (3 owners archivados, medidos), y bloquear el cierre con ella seria un
    falso-rojo heredado. El import es ESTATICO para que `check_guard_wiring` alcance
    este call-site (precedente: `run_distributable_planning_check`).

    Before: project_root resoluble; el guard lee el backlog VIVO del destino.
    During: cruza cada owner de known_unwired contra la cola viva; BY-DESIGN exento.
    After:  passed=True si no hay huerfanos o el destino no es resoluble (SKIP
            explicito, nunca un verde mudo); False (WARN) con el listado si los hay.
            Read-only.
    """
    name = "Guard Wiring Orphan Debt (WOT-2026-026v)"
    try:
        from scripts.check_guard_wiring import (
            _live_owner_tickets,
            _load_policy,
            _orphan_owners,
            audit,
        )
    except ImportError:
        from check_guard_wiring import (  # type: ignore[no-redef]
            _live_owner_tickets,
            _load_policy,
            _orphan_owners,
            audit,
        )
    live, err = _live_owner_tickets(project_root)
    if live is None:
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {err}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    policy = _load_policy()
    known = policy["known_unwired"]
    _wired, unwired = audit(_MOTOR_ROOT, policy)
    declared = [g for g in unwired if g in known and g not in policy["wired_via"]]
    orphans = _orphan_owners(known, declared, live)
    if orphans:
        detail = "\n".join(f"  - {o}" for o in orphans)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(orphans)} guard(s) of DECLARED debt whose owner is archived "
                f"while the guard is STILL unwired:\n{detail}\n"
                "Nobody is going to wire these: the declaration stopped bounding the "
                "debt and started hiding it. Reopen the ticket, wire the guard, or "
                "re-declare it with a LIVE owner in scripts/guard_wiring_policy.yaml."
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=f"no orphan debt ({len(declared)} declared, all owners live/BY-DESIGN)",
        is_blocking=False,
    )


def run_backlog_debt_ownership_check(project_root: Path) -> CheckResult:
    """WOT-2026-068y: deuda de backlog declarada en `backlog_debt_policy.yaml`
    cuyo dueno esta archivado, o cuya propia fila cerro, o que es deuda NUEVA
    (fuera del baseline congelado) sin ningun dueno.

    Mismo porque-aqui que `run_guard_wiring_orphan_check` (WOT-2026-026v): este
    es el unico punto del cierre que corre solo Y conoce el destino cuyo
    backlog decide si una fila/owner sigue viva -- el hook de pre-commit es
    portable y no puede llevar cableada la ruta de un destino sin dejar de
    serlo. El import es ESTATICO para que `check_guard_wiring` alcance este
    call-site (mismo precedente).

    BLOQUEANTE para deuda nueva sin dueno o para un grandfather expirado
    (owner o fila archivados): ahi esta la barrera real (WOT-2026-068y DoD-c).
    El baseline grandfathered sin owner sigue siendo solo WARN.

    Before: project_root resoluble; el guard lee el backlog VIVO del destino.
    During: cruza `declared_debt` contra el baseline congelado y los ids VIVOS
        (extractor estricto de celda propia, no el scraper laxo de citas).
    After: passed=True si no hay deuda registrada, el destino no es resoluble
        (SKIP explicito) o toda la deuda esta owned/grandfathered; False
        (BLOQUEANTE) con el listado si hay deuda nueva o grandfather expirado.
        Read-only.
    """
    try:
        from scripts.check_backlog_debt_ownership import (
            _load_debt_baseline,
            _load_debt_policy,
            _strict_live_ticket_ids,
            debt_findings,
        )
    except ImportError:
        from check_backlog_debt_ownership import (  # type: ignore[no-redef]
            _load_debt_baseline,
            _load_debt_policy,
            _strict_live_ticket_ids,
            debt_findings,
        )
    name = "Backlog Debt Ownership (WOT-2026-068y)"
    live, err = _strict_live_ticket_ids(project_root)
    if live is None:
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {err}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    policy = _load_debt_policy()
    if not policy:
        return CheckResult(
            name=name,
            passed=True,
            output="no declared debt registered",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    baseline = _load_debt_baseline()
    fails, warns = debt_findings(policy, baseline, live)
    if fails:
        detail = "\n".join(f"  - {f}" for f in fails)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(fails)} backlog-debt entr{'y' if len(fails) == 1 else 'ies'} "
                f"FAILED ownership:\n{detail}\n"
                "Give it a live owner (a ticket or a reasoned 'BY-DESIGN:' string) "
                "in scripts/backlog_debt_policy.yaml, or remove the entry if the "
                "row it names has already closed."
            ),
            is_blocking=True,
        )
    output = (
        f"{len(policy)} declared debt entr{'y' if len(policy) == 1 else 'ies'}, "
        "all owned or grandfathered"
    )
    if warns:
        output += ":\n" + "\n".join(f"  - {w}" for w in warns)
    return CheckResult(name=name, passed=True, output=output, is_blocking=False)


def run_prompt_wired_invocations_check(project_root: Path) -> CheckResult:
    """WOT-2026-042m: instruccion(es) sin invocador automatico en prompts/skills.

    Cablea `check_prompt_wired_invocations` en el cierre -- un camino que corre
    solo. El import es ESTATICO para que `check_guard_wiring` alcance este
    call-site y cuente el guard como CABLEADO (precedente:
    `run_guard_wiring_orphan_check`). Retirar esta invocacion deja el guard
    UNWIRED -> lo caza check_guard_wiring (mutation del DoD de des-cableado).

    Que verifica: por cada scripts/check_*.py citado en prompts/*.md o
    skills/*/SKILL.md, pregunta a check_guard_wiring si esta WIRED. Un script
    citado como si fuera barrera pero sin invocador automatico es una NORMA, no
    una barrera (WOT-2026-024u). Es un DETECTOR de la huella, NO un gate de
    cumplimiento (ficha): cruza dos objetos discretos (una cita de fichero y un
    veredicto que el motor ya calcula).

    Warning (no bloqueante): el detector nace WARN porque su superficie son los
    prompts del propio motor y en el estado actual todo lo citado esta WIRED o
    declarado; un hallazgo nuevo NO debe romper el cierre en caliente, pero si
    debe quedar VISIBLE en el reporte.
    """
    from scripts.check_prompt_wired_invocations import main as run_prompt_wired

    name = "Prompt-Wired Invocations (WOT-2026-042m)"
    rc = run_prompt_wired([])
    if rc == 0:
        return CheckResult(
            name=name,
            passed=True,
            output="todo script citado como barrera esta WIRED o es deuda declarada",
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=False,
        output=(
            "existe una instruccion sin invocador automatico en prompts/skills. "
            "Revisa un prompt/skill que cite scripts/check_*.py como si fuera "
            "barrera: cablea el guard o declara la deuda (known_unwired)."
        ),
        is_blocking=False,
    )


def run_agent_write_enforced_check(project_root: Path) -> CheckResult:
    """WOT-2026-048h: `write: false` sin enforcement posible es DECORATIVO; el closeout lo BLOQUEA.

    Cierra la laguna DECLARADA de WOT-2026-048k cableando
    `check_agent_write_enforced` en un camino que corre solo -- citarlo en un
    prompt seria una norma, no una barrera (punto (3) del DoD).

    La rama estatica nace BLOQUEANTE: un perfil `channel: agent` con
    `write: false` sin enforcement declarado conserva un vector de escritura
    sin barrera. El resultado nombra el perfil y backend para que el operador
    pueda corregir la declaracion en `agents.json`.

    Contrato del WARN en este runner: `run_preflight_check` imprime
    `result.output` SOLO si `not result.passed`. Un WARN modelado como
    `passed=True` seria INVISIBLE -- exactamente la deuda-invisible que estos
    gates combaten. Por eso WARN == `passed=False` + `is_blocking=False`.

    Before: `.agent/config/agents.json` del MOTOR (los perfiles del ensemble
        viven ahi, no en el destino).
    During: read-only; delega en `find_unenforced_pairs`, que es puro.
    After: `passed=True` si no hay pares huerfanos o la config no es legible
        (SKIP nombrado); `passed=False` + `is_blocking=True` nombrando CADA par
        (perfil, backend) estatico cuya restriccion no se puede enforcear. Las
        mediciones dinamicas fallidas conservan su WARN no bloqueante.
    """
    name = "Agent Write Enforced (WOT-2026-048h)"

    try:
        from scripts.check_agent_write_enforced import find_unenforced_pairs
    except ImportError:
        return CheckResult(
            name=name,
            passed=True,
            output="SKIP: check_agent_write_enforced no importable",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    cfg_path = _MOTOR_ROOT / ".agent" / "config" / "agents.json"
    try:
        config = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no se pudo leer {cfg_path}: {exc}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    pairs = find_unenforced_pairs(config)
    if pairs:
        detalle = "; ".join(f"{p['profile']} -> {p['backend']}" for p in pairs)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"BLOQUEA ({len(pairs)} par/es): declaran `write: false` sin poder "
                f"enforcearlo, la restriccion es DECORATIVA -- {detalle}. "
                "Remedio: "
                "declarar `readonly_agent` en esos backends; NO quitar `write: false` "
                "(silencia el gate sin quitar el vector)."
            ),
            is_blocking=True,
        )

    # WOT-2026-086 (DEC-086P10-001): la comprobacion estatica de arriba ya paso
    # (todo perfil con vector declara `readonly_agent`), pero eso no prueba que
    # ese agente EXISTA desde el cwd real. Incidente medido 2026-09-30:
    # `challenger_opencode_glm_5_2` declaraba `readonly_agent: auditor` +
    # `repo_scope: destino`, y `auditor.md` solo vivia en
    # `<motor>/.opencode/agents/` -- el estatico daba verde mientras la lente
    # corria con permisos de escritura reales. Mismo contrato de WARN que
    # la rama dinamica: el caso de MEDICION FALLIDA (CLI ausente, timeout, cwd invalido)
    # sigue siendo WARN no-bloqueante -- "no medi" no es lo mismo que "hay un
    # vector real" (CEM). El caso de AGENTE AUSENTE CONFIRMADO (rc=0, listado
    # leido, el nombre no aparece) si es bloqueante (corregido tras bucle
    # adversarial WOT-2026-086, 5/5 lentes, severidad ALTO/CRITICO): es un
    # vector de escritura CONFIRMADO hoy, no un simple aviso no bloqueante --
    # dejarlo como WARN permitiria push con la barrera
    # rota.
    #
    # CORRECCION 2026-09-30 (bucle adversarial sobre ESTE MISMO commit, 5/5
    # lentes convergieron en el mismo defecto, severidad ALTO/CRITICO en las 5):
    # `find_dynamic_unenforced_pairs` NUNCA lanza -- captura la excepcion de
    # `_list_agents` internamente y la devuelve como un elemento MAS de
    # `dyn_pairs` con clave `error`. El `try/except` de aqui abajo (version
    # anterior de este commit) era CODIGO MUERTO: nunca se disparaba, y TODO
    # `dyn_pairs` (agente ausente confirmado O medicion fallida) se mapeaba a
    # `is_blocking=True` por igual -- exactamente lo que la nota de arriba dice
    # que NO debe pasar. Se separan aqui los dos casos por la presencia de la
    # clave `error` en cada elemento de `dyn_pairs`, no por si la lista entera
    # esta vacia.
    from scripts.check_agent_write_enforced import find_dynamic_unenforced_pairs

    try:
        dyn_pairs = find_dynamic_unenforced_pairs(
            config, motor_root=str(_MOTOR_ROOT), project_root=str(project_root)
        )
    except Exception as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"WARN: no se pudo ejecutar la comprobacion dinamica de "
                f"readonly_agent: {type(exc).__name__}: {exc}"
            ),
            is_blocking=False,
        )
    if not dyn_pairs:
        return CheckResult(
            name=name,
            passed=True,
            output="OK: todo perfil con vector (channel: agent) y write:false enforcea.",
            is_blocking=False,
        )

    confirmed = [p for p in dyn_pairs if not p.get("error")]
    measurement_failed = [p for p in dyn_pairs if p.get("error")]

    # WOT-2026-059j: separar "agente permisivo" de "agente ausente".
    # Ambos son vectores confirmados, pero el permisivo tiene la forma
    # {permissive_agent, open_permissions} y el ausente {missing_agent, cwd}.
    permissive = [p for p in confirmed if p.get("permissive_agent") is not None]
    missing = [p for p in confirmed if p.get("permissive_agent") is None]

    if not confirmed:
        # Solo mediciones fallidas (CLI ausente, timeout, cwd invalido): WARN,
        # nunca bloquea. "No medi" no es "hay un vector real".
        detalle_err = "; ".join(
            f"{p['profile']} -> {p['backend']} (agente '{p['missing_agent']}': "
            f"{p['error']})"
            for p in measurement_failed
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"WARN ({len(measurement_failed)} par/es): no se pudo medir si "
                f"el readonly_agent existe desde el cwd real -- {detalle_err}. "
                "Medicion fallida, no vector confirmado."
            ),
            is_blocking=False,
        )

    # Hay al menos un agente CONFIRMADO (ausente o permisivo): vector de
    # escritura real, bloqueante. Las mediciones fallidas (si las hay ademas)
    # se reportan aparte, sin degradar el bloqueo.
    detalle_confirmed_parts: list[str] = []
    for p in permissive:
        open_perms = ", ".join(p.get("open_permissions", []))
        detalle_confirmed_parts.append(
            f"{p['profile']} -> {p['backend']} (agente '{p['permissive_agent']}' "
            f"resuelve a allow para: {open_perms})"
        )
    detalle_confirmed_parts.extend(
        f"{p['profile']} -> {p['backend']} (agente '{p['missing_agent']}' "
        f"ausente en cwd={p['cwd']})"
        for p in missing
    )
    detalle_confirmed = "; ".join(detalle_confirmed_parts)
    if measurement_failed:
        detalle_confirmed += "; ADEMAS " + "; ".join(
            f"{p['profile']} -> {p['backend']} sin medicion ({p['error']})"
            for p in measurement_failed
        )
    return CheckResult(
        name=name,
        passed=False,
        output=(
            f"BLOQUEA ({len(confirmed)} par/es confirmado/s): el readonly_agent "
            f"declarado NO existe desde el cwd real -- vector de escritura "
            f"CONFIRMADO, no deuda preexistente: {detalle_confirmed}. "
            "Ver DEC-086P10-001: crea el agente en el cwd real (p.ej. copia el "
            ".opencode/agents/<nombre>.md al destino) o corrige repo_scope."
        ),
        is_blocking=True,
    )


def _principal_sync_plan(project_root: Path) -> dict | None:
    """Plan READ-ONLY de sync del checkout PRINCIPAL, o None si no es resoluble.

    WOT-2026-048l. Aislado en su propio helper para que el check sea testable sin
    tocar git: los tests monkeypatchean ESTA funcion, no `subprocess`.

    Before: `project_root` es el destino-rol; el motor se resuelve por link.
    During: delega en `sync_principal.plan_sync`, que es el nucleo de decision
        PURO -- no muta nada (ni fetch: se pasa el target ya conocido).
    After: devuelve el dict del plan (`action` in {already_current, advance,
        rescue_then_advance, refuse_named_branch, error}) o None si no hay motor,
        no hay checkout principal, o git no responde.
    """
    try:
        from runtime.motor_link import resolve_motor_root
        from scripts.sync_principal import _detect_primary, plan_sync
    except ImportError:
        return None
    motor_root = resolve_motor_root(project_root)
    if motor_root is None:
        return None
    try:
        primary = _detect_primary(motor_root)
        if primary is None:
            return None
        return plan_sync(motor_root, primary, "origin/main", stamp="prepush")
    except Exception:
        # Un guard que revienta por git es peor que uno que declara SKIP: el
        # cierre no debe caerse por no poder mirar un checkout de consumo.
        return None


def run_principal_freshness_check(project_root: Path) -> CheckResult:
    """WOT-2026-048l: la frescura del PRINCIPAL se comprueba y se AVISA.

    `sync_principal.py` existia, funcionaba y NADIE lo invocaba: 0 hits en este
    fichero y en `agent_controller.py`; el prompt de cierre lo citaba solo para
    NORMALIZAR el estado stale, nunca para prescribirlo. Censo semantico: el
    otro mecanismo (`daily_sync_principal.ps1`) solo se cita a si mismo. Era una
    NORMA, no una barrera -- y su ausencia hizo divergir el propio prompt de
    cierre (297 vs 290 lineas) mientras el operador leia el checkout obsoleto.

    AVISA, NO EJECUTA (decision del DoD (b), no re-decidida aqui): aplicar el
    sync mutaria un checkout que el operador puede estar usando. Por eso
    `is_blocking=False` y por eso el output CITA EL COMANDO EXACTO en vez de
    correrlo -- un aviso que obliga a buscar el remedio no es accionable.

    Before: `project_root` es el destino-rol.
    During: lee el plan read-only via `_principal_sync_plan`. Sin mutacion.
    After: `passed=True` siempre (avisa, no bloquea). El VEREDICTO vive en el
        output: nombra el sha origen y destino cuando hay drift, y declara un
        SKIP EXPLICITO cuando el principal no es resoluble -- nunca un verde mudo.
    """
    name = "Principal Freshness (WOT-2026-048l)"
    plan = _principal_sync_plan(project_root)
    if plan is None:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP: no hay checkout principal resoluble (motor sin link, sin "
                "worktree principal, o git no responde). No es un fallo: es un "
                "SKIP nombrado para no dejar un verde mudo."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    action = plan.get("action")
    if action == "already_current":
        return CheckResult(
            name=name,
            passed=True,
            output=f"principal AL DIA con origin/main ({plan.get('primary_sha')}).",
            is_blocking=False,
        )
    if action == "refuse_named_branch":
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"AVISO: el principal esta en la rama '{plan.get('branch')}', no "
                "detached. Es consume-only por diseno (NON-GOAL de 048l: no se "
                "pone en una rama). Revisalo a mano."
            ),
            is_blocking=False,
        )
    if action == "error":
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {plan.get('reason', 'no se pudo resolver el plan')}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"AVISO: el checkout principal esta STALE -- {plan.get('primary_sha')} "
            f"-> {plan.get('target_sha')} (accion: {action}). Los destinos "
            "consumen de ahi, asi que un prompt leido en el principal puede estar "
            "obsoleto. Remedio: "
            "python scripts/sync_principal.py --apply --fetch"
        ),
        is_blocking=False,
    )


def _unresolvable_target_shas(project_root: Path, commit_shas: list[str]) -> list[str]:
    """Targets cuyo SHA no resuelve en NINGUNA raiz (fail-closed x repo).

    WOT-2026-059b resolvia contra una raiz FIJA (el motor) y un sha del DESTINO
    -- commit de vuelo con entrega en el destino -- abortaba el cierre como
    "acreditacion por herencia". La resolucion es ahora POR ORIGEN:
    `_pair_home_root` (landed_commit_surface.py, WOT-2026-062d) prueba por root
    candidato -- motor primero, orden historico -- y devuelve la raiz que tiene
    el objeto; si NINGUNA lo tiene, devuelve el motor para que este guard siga
    emitiendo su veredicto de diseno. Medido 2026-08-25: `3128e85` existia en
    el DESTINO (rc=0) y no en el MOTOR (rc=128); el corpus real es
    MIXTO-ORIGEN (2026-09-02: 7x solo-destino, `d0699ad2` solo-motor), y prueba
    las dos direcciones.

    El veredicto final se re-prueba contra el home devuelto con subprocess (no
    con `_root_has_commit_object`, que colapsa OSError en "no tiene el objeto"):
    un fallo de INFRAESTRUCTURA (git no ejecutable, timeout) NO es "el sha no
    existe", es un DESCONOCIDO -- doctrina L970 del bucle de 059b -- y no entra
    en la lista. Si el motor no es resoluble (link ausente), devuelve [] -> la
    validacion queda inaplicable y no fabrica un falso-rojo (patron "None es
    desconocido, no invalido", validate_batch_dag._sha_resolves_in_motor).

    Before: commit_shas no vacio; project_root resoluble.
    During: una lectura read-only git cat-file por sha contra las raices
        candidatas. Sin escrituras.
    After: lista (posiblemente vacia) de shas que no resuelven a un commit de
        NINGUNA raiz.
    """
    try:
        from runtime.motor_link import resolve_motor_root as _resolve_motor_root
    except ImportError:  # pragma: no cover - ruta de import alternativa
        from runtime.motor_link import (
            resolve_motor_root as _resolve_motor_root,  # type: ignore[no-redef]
        )
    motor_root = _resolve_motor_root(project_root)
    if motor_root is None:
        return []
    unresolvable: list[str] = []
    for sha in commit_shas:
        home = _pair_home_root(sha, project_root, motor_root)
        if home is None:
            # Sin root candidato: no se pudo comprobar, no es invalido.
            continue
        try:
            probe = subprocess.run(
                ["git", "-C", str(home), "cat-file", "-e", f"{sha}^{{commit}}"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            # WOT-2026-059b (follow-up L970): un fallo de INFRAESTRUCTURA (git no
            # ejecutable, timeout) NO es "el sha no existe": es un DESCONOCIDO.
            # Clasificarlo como no-resoluble bloquea un cierre legitimo con una
            # causa FALSA. Misma doctrina que el early-return de motor_root:
            # "None es desconocido, no invalido". Se degrada a no-comprobable.
            continue
        if probe.returncode != 0:
            unresolvable.append(sha)
    return unresolvable


def _target_shas_already_in_origin_main(
    project_root: Path, commit_shas: list[str]
) -> list[str]:
    """WOT-2026-058o: shas de targets YA publicados en origin/main de su raiz.

    Before: commit_shas ya parseados del fichero de targets; las raices
        (motor/destino) pueden existir o no.
    During: por cada sha, resuelve su raiz con el MISMO mecanismo por origen
        de `_unresolvable_target_shas` (`_pair_home_root`, motor primero) y
        corre `git merge-base --is-ancestor <sha> origin/main` (read-only)
        contra ESA raiz. rc=0 publica el sha; rc=1 lo deja fuera; cualquier
        otro desenlace (raiz sin origin/main, objeto ausente en esa raiz,
        OSError/timeout, motor_root irresoluble) es DESCONOCIDO, no
        publicado -- misma doctrina 059b ("None es desconocido, no
        invalido"): un fallo de infraestructura no fabrica un rechazo.
    After: lista (posiblemente vacia) de shas CONFIRMADOS en origin/main.
        Sin escrituras.
    """
    try:
        from runtime.motor_link import resolve_motor_root as _resolve_motor_root
    except ImportError:  # pragma: no cover - ruta de import alternativa
        from runtime.motor_link import (
            resolve_motor_root as _resolve_motor_root,  # type: ignore[no-redef]
        )
    motor_root = _resolve_motor_root(project_root)
    if motor_root is None:
        return []
    published: list[str] = []
    for sha in commit_shas:
        home = _pair_home_root(sha, project_root, motor_root)
        if home is None:
            # Sin root candidato: no se pudo comprobar, no es publicado.
            continue
        try:
            probe = subprocess.run(
                [  # noqa: S607
                    "git",
                    "-C",
                    str(home),
                    "merge-base",
                    "--is-ancestor",
                    sha,
                    "origin/main",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            # Fallo de INFRAESTRUCTURA != "ya publicado": se degrada a
            # desconocido (mismo criterio que `_unresolvable_target_shas`).
            continue
        if probe.returncode == 0:
            published.append(sha)
    return published


def _first_prefixed_value(tokens: list[str], prefix: str) -> str | None:
    """Primer valor `prefix=<v>` de los tokens (gana el primero), o None."""
    for token in tokens:
        if token.startswith(prefix):
            return token.split("=", 1)[1]
    return None


_KNOWN_TARGET_LINE_PREFIXES = (
    "loop=",
    "source=",
    "declared=",
    "phase=",
    "delivery_authority=",
)


def _unprefixed_token(tokens: list[str]) -> str | None:
    """Primer token SIN prefijo conocido (`loop=`/`source=`/`declared=`): el deliverable_type."""
    for token in tokens:
        if not token.startswith(_KNOWN_TARGET_LINE_PREFIXES):
            return token
    return None


def _parse_loop_execution_targets(
    text: str,
) -> tuple[
    list[str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
]:
    """S1B item 2: parsea el fichero de targets (reparto de ciclomatica).

    Before: `text` es el contenido crudo de `loop_execution_targets.txt`.
    During: una linea es
        `sha[ deliverable_type][ loop=<id>][ source=<v>][ declared=<v>]`
        `[ phase=<v>][ delivery_authority=<v>]`;
        `#` empieza comentario; lineas vacias se saltan. Los tokens
        OPCIONALES `loop=<id>`, `source=<v>`, `declared=<v>`, `phase=<v>` y
        `delivery_authority=<v>` se honran en
        cualquier posicion tras el sha; el PRIMER token sin prefijo conocido
        sigue siendo el deliverable_type (formato viejo `sha[ dtype]`
        intacto); un token repetido se ignora (gana el primero). WOT-2026-058o:
        `source=session-close` marca la procedencia del escritor legitimo
        (`_step_write_loop_execution_targets`); un token sin `source=`
        NUNCA es procedencia. WOT-2026-048w: `declared=false` marca que el
        deliverable_type es el fallback documentado (la fila del ticket no se
        encontro bajo este project_root), no un valor citado desde una fila
        real -- su AUSENCIA en la linea significa declarado (el caso comun no
        cambia de forma). Sin I/O.
    After: devuelve los datos por commit y, adicionalmente, phase y
        delivery_authority; su ausencia conserva el camino legacy.
    """
    commit_shas: list[str] = []
    per_commit_dtype: dict[str, str] = {}
    per_commit_loop: dict[str, str] = {}
    per_commit_source: dict[str, str] = {}
    per_commit_declared: dict[str, str] = {}
    per_commit_phase: dict[str, str] = {}
    per_commit_authority: dict[str, str] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        sha = parts[0]
        dtype = _unprefixed_token(parts[1:])
        loop_id = _first_prefixed_value(parts[1:], "loop=")
        source = _first_prefixed_value(parts[1:], "source=")
        declared = _first_prefixed_value(parts[1:], "declared=")
        phase = _first_prefixed_value(parts[1:], "phase=")
        authority = _first_prefixed_value(parts[1:], "delivery_authority=")
        commit_shas.append(sha)
        if dtype:
            per_commit_dtype[sha] = dtype
        if loop_id:
            per_commit_loop[sha] = loop_id
        if source:
            per_commit_source[sha] = source
        if declared:
            per_commit_declared[sha] = declared
        if phase:
            per_commit_phase[sha] = phase
        if authority:
            per_commit_authority[sha] = authority
    return (
        commit_shas,
        per_commit_dtype,
        per_commit_loop,
        per_commit_source,
        per_commit_declared,
        per_commit_phase,
        per_commit_authority,
    )


def _loop_accreditation_failures(
    project_root: Path,
    commit_shas: list[str],
    per_commit_dtype: dict[str, str],
    per_commit_loop: dict[str, str] | None = None,
    per_commit_phase: dict[str, str] | None = None,
    per_commit_authority: dict[str, str] | None = None,
    motor_root: Path | None = None,
    veredictos: list[dict] | None = None,
) -> list[dict]:
    """WOT-2026-059b: veredictos de acreditacion por commit (reparto de ciclomatica).

    Aisla el import estatico de `check_loop_execution.audit` (que mantiene el guard
    CABLEADO para `check_guard_wiring`) y el bucle por-commit, fuera de
    `run_loop_execution_check` para que este no se escape del tope de ciclomatica.

    Before: commit_shas no vacio; per_commit_dtype puede estar vacio;
        per_commit_loop (S1B item 2) puede ser None o vacio.
    During: por cada commit, una auditoria read-only del scorecard + emitted,
        con el `loop_id` declarado en targets (token `loop=<id>`) si lo hay.
    After: lista de veredictos con `ok=False`. Sin escrituras.
    """
    try:
        from scripts.check_loop_execution import audit as _loop_audit
    except ImportError:
        from check_loop_execution import audit as _loop_audit  # type: ignore[no-redef]
    from scripts.flight import integrate_ticket as it

    failures: list[dict] = []
    loop_map = per_commit_loop or {}
    phase_map = per_commit_phase or {}
    authority_map = per_commit_authority or {}
    for sha in commit_shas:
        audited_sha = it.audited_sha_for(project_root, sha)
        verdicts = _loop_audit(
            project_root,
            commit_shas=[audited_sha],
            deliverable_type=per_commit_dtype.get(sha),
            loop_id=loop_map.get(sha),
            phase=phase_map.get(sha),
            delivery_authority=authority_map.get(sha),
            git_root=motor_root,
        )
        if veredictos is not None:
            veredictos.extend(verdicts)
        failures.extend(v for v in verdicts if not v["ok"])
    return failures


def _loop_equivalence_output(veredictos: list[dict]) -> list[str]:
    """Formatea las lineas de equivalencia para el informe prepush.

    Before: ``veredictos`` son resultados de auditoria, verdes o rojos.
    During: delega el formato canonico y anade dos espacios de informe.
    After: devuelve solo lineas equivalentes, sin modificar los veredictos.
    """
    try:
        from scripts.check_loop_execution import equivalence_lines
    except ImportError:
        from check_loop_execution import (  # type: ignore[no-redef]
            equivalence_lines,
        )
    lines: list[str] = []
    for verdict in veredictos:
        lines.extend(
            f"  {line}"
            for line in equivalence_lines(
                verdict.get("commit_sha", ""), verdict.get("equivalentes", [])
            )
        )
    return lines


def run_loop_execution_check(project_root: Path) -> CheckResult:
    """WOT-2026-040b: el bucle de gobierno 1->9->2 corrio de verdad, no degradado.

    Cablea `check_loop_execution` en el cierre -- el punto que corre solo Y conoce
    el destino cuyo `.agent/runtime/ensemble/` guarda los receipts. El import es
    ESTATICO para que `check_guard_wiring` alcance este call-site y cuente el guard
    como CABLEADO (precedente: `run_guard_wiring_orphan_check`). Retirar esta
    invocacion deja el guard UNWIRED -> lo caza check_guard_wiring (mutation del DoD).

    Que verifica: por cada commit de ticket del vuelo, >=N rondas de EJECUCION con
    backend_key DISTINTO y un challenge_nonce emitido FUERA antes de la ronda. Los
    commits a verificar los declara el orquestador via
    `.agent/collaboration/loop_execution_targets.txt` (una linea
    `sha[ deliverable_type][ loop=<id>][ source=<v>]` por commit). SIN ese
    fichero, SKIPEA EXPLICITAMENTE -- un SKIP mudo convertiria la barrera en
    norma; se IMPRIME el motivo.

    WOT-2026-058o (procedencia): la UNICA escritora legitima del fichero es
    `_step_write_loop_execution_targets` (--session-close), que estampa
    `source=session-close` en cada linea. Un target SIN ese token cuyo commit
    YA esta en origin/main de su raiz (misma resolucion por origen de 059b,
    via `_target_shas_already_in_origin_main`) RECHAZA bloqueante: es
    inauditable por construccion. Un target manual de un vuelo EN CURSO (sin
    publicar) sigue al fan-out de gobierno de siempre; el formato viejo
    `sha[ dtype]` no cambia de veredicto por si solo.

    S1B item 2: el token `loop=<id>` OPCIONAL se honra como `--loop-id` del
    guard. Defecto medido 2026-09-07: dos bucles sobre DOCUMENTOS distintos
    anclados al MISMO sha (L730 y L731 comparten `c54b9deb...`) se FUNDIAN si
    el lector solo pasa shas. El formato viejo `sha[ deliverable_type]` SIGUE
    VALIENDO: sin token `loop=`, el comportamiento es identico al anterior
    (retrocompatibilidad obligatoria).

    WOT-2026-055q: la barrera NACIO en WARN (`is_blocking=False`) porque ningun
    vuelo emitia todavia receipts con nonce, y el docstring fijaba el criterio de
    endurecimiento: "va con el primer vuelo que emita". ESE VUELO YA EMITIO -- el
    20260812b dejo nonces, receipts y `loop_execution_targets.txt` con 3 commits --
    asi que la rama de FALLO pasa a BLOQUEANTE. Sin ese cambio el check era el
    patron CEM `exit 0 puede significar "no hice nada"`: un vuelo sin gobierno
    atravesaba el cierre sin friccion y solo lo cazaba un humano por escrito.

    Lo que NO cambia (backward-compat deliberada): las tres ramas de SKIP siguen
    `passed=True, is_blocking=False`, para que un vuelo de solo-docs que no declara
    targets no herede un falso-rojo. Ahora ademas llevan `skipped=True`: un SKIP
    que pasa como `[OK]` a secas es indistinguible de un gate cumplido, que es
    justo lo que documenta el docstring de `CheckResult`.

    WOT-2026-055p: declarar que VARIOS commits pertenecen al MISMO gobierno (un
    vuelo con N commits) NO necesita mecanismo nuevo -- el `loop=<id>` repetido
    YA agrupa, cada commit sigue exigiendo su PROPIA ronda real (nunca se
    comparte UNA ronda entre varios commits; eso se propuso y se RECHAZO en
    DESIGN_REVIEW, 2026-10-11, por permitir acreditar commits sin revision real).
    Ejemplo de `loop_execution_targets.txt` para un vuelo de 3 commits del mismo
    gobierno L800 (cada linea exige su propio fan-out, visto en el reporte como
    "grupo L800: 3 commit(s)"):
    ```
    abc1234 code loop=L800
    def5678 code loop=L800
    9876543 documentation loop=L800
    ```
    El reporte VERDE agrupa por `loop_id` via `summarize_loop_groups` (puro
    formateo, nunca decide ok/not-ok -- esa decision la toma
    `_loop_accreditation_failures` sin conocer esta funcion).

    Before: project_root resoluble.
    During: lee el fichero de targets (si existe) y corre el guard sobre el
        scorecard + emitted_nonces del destino. Read-only.
    After: passed=True si no hay targets (SKIP nombrado, no bloqueante) o todos
        pasan; passed=False e is_blocking=True -- el cierre ABORTA -- con el detalle
        de los commits sin fan-out ejecutado.
    """
    name = "Loop Execution Barrier (WOT-2026-040b)"
    targets_file = (
        project_root / ".agent" / "collaboration" / "loop_execution_targets.txt"
    )
    if not targets_file.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: no {targets_file.name} (el orquestador no declaro commits de "
                "vuelo a verificar). Emite receipts con emit-nonce y declara los "
                "commits para activar la barrera."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        (
            commit_shas,
            per_commit_dtype,
            per_commit_loop,
            per_commit_source,
            _per_commit_declared,
            per_commit_phase,
            per_commit_authority,
        ) = _parse_loop_execution_targets(targets_file.read_text(encoding="utf-8"))
    except OSError as exc:
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no se pudo leer {targets_file}: {exc}",
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    if not commit_shas:
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {targets_file.name} no declara ningun commit.",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    # La resolucion de raiz es POR ORIGEN (_unresolvable_target_shas via
    # _pair_home_root): un sha que existe en el DESTINO (o en el motor) ya no
    # es hallazgo; uno que no existe en NINGUNA raiz sigue siendo herencia ->
    # FALLA CERRADO, nombrando el sha (WOT-2026-059b no se relaja).
    unresolvable = _unresolvable_target_shas(project_root, commit_shas)
    if unresolvable:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                "target(s) cuyo SHA no resuelve a un commit de NINGUNA raiz "
                f"(ni motor ni destino; WOT-2026-059b): {', '.join(unresolvable)}\n"
                "La resolucion de raiz es por origen (_pair_home_root): un sha "
                "solo-existente en el destino es un commit de vuelo que entrego "
                "en el destino. Uno que no resuelve en ninguna raiz es herencia, "
                "no gobierno. Esto ABORTA el cierre (fail-closed)."
            ),
            is_blocking=True,
        )

    # WOT-2026-058o (procedencia): la UNICA escritora legitima del fichero es
    # `_step_write_loop_execution_targets` (--session-close), que estampa
    # `source=session-close` en cada linea. Un target SIN ese token cuyo
    # commit YA esta en origin/main de su raiz es INAUDITABLE por
    # construccion -- nadie puede distinguir una declaracion retrospectiva
    # de un ambito real una vez el commit es publico -- y RECHAZA bloqueante
    # (no SKIP, no falso rojo permanente: la barrera muere con causa
    # nombrada). Un target manual de un vuelo EN CURSO (sin publicar) NO se
    # rechaza por esta rama: sigue al fan-out de gobierno de siempre.
    unattributed = [
        sha for sha in commit_shas if per_commit_source.get(sha) != "session-close"
    ]
    published = _target_shas_already_in_origin_main(project_root, unattributed)
    if published:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                "target(s) sin procedencia session-close y ya publicado(s) en "
                f"origin/main (inauditable por construccion, WOT-2026-058o): "
                f"{', '.join(published)}\n"
                "Solo `_step_write_loop_execution_targets` (--session-close) es "
                "escritor legitimo del fichero; una linea a mano que cita un "
                "commit ya en origin/main no puede distinguirse de una "
                "reescritura retroactiva del ambito. Esto ABORTA el cierre "
                "(fail-closed), no SKIP."
            ),
            is_blocking=True,
        )

    veredictos: list[dict] = []
    motor_root: Path | None = None
    try:
        from runtime.motor_link import resolve_motor_root

        motor_root = resolve_motor_root(project_root)
    except Exception:
        motor_root = None
    failures = _loop_accreditation_failures(
        project_root,
        commit_shas,
        per_commit_dtype,
        per_commit_loop,
        per_commit_phase,
        per_commit_authority,
        motor_root,
        veredictos,
    )
    if failures:
        detail = "\n".join(
            f"  - {v['commit_sha']}: {len(v['distinct_backends'])}/{v['min_distinct']} "
            f"lentes distintas {v['distinct_backends']}"
            for v in failures
        )
        equivalence_detail = _loop_equivalence_output(veredictos)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(failures)} commit(s) sin el fan-out de gobierno 1->9->2 "
                f"ejecutado (o ejecutado DEGRADADO):\n{detail}\n"
                "Cada commit exige >=N rondas con backend_key DISTINTO y un "
                "challenge_nonce emitido FUERA antes de la ronda. El bucle es una "
                "barrera, no una norma (WOT-2026-040b/055q): esto ABORTA el cierre."
                + ("\n" + "\n".join(equivalence_detail) if equivalence_detail else "")
            ),
            is_blocking=True,
        )
    try:
        from scripts.check_loop_execution import summarize_loop_groups
    except ImportError:
        from check_loop_execution import (  # type: ignore[no-redef]
            summarize_loop_groups,
        )
    groups = summarize_loop_groups(commit_shas, per_commit_loop)
    group_lines = [
        f"  - grupo {loop_key or '(sin loop_id)'}: {len(shas)} commit(s) {shas}"
        for loop_key, shas in groups.items()
    ]
    equivalence_detail = _loop_equivalence_output(veredictos)
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"{len(commit_shas)} commit(s) con fan-out de gobierno ejecutado.\n"
            + "\n".join(group_lines)
            + ("\n" + "\n".join(equivalence_detail) if equivalence_detail else "")
        ),
        is_blocking=False,
    )


def run_ensemble_profile_catalog_check(project_root: Path) -> CheckResult:
    """WOT-2026-222a: catalogo de dos fuentes (agents.json + snapshot opencode/kilo).

    Cablea check_ensemble_profile_catalog en el camino que corre solo (prepush),
    cumpliendo el punto f1-d08 de la ficha: citarlo solo en un prompt seria una
    norma, no una barrera. Nace WARN porque no existe todavia una captura
    programada de 'opencode models' /
    'kilo models' (scripts/refresh_ensemble_model_catalog.py existe pero su
    cadencia de refresco es decision pendiente del Builder, ficha s.4); bloquear
    el push por la AUSENCIA de un snapshot que nadie genera aun seria el mismo
    atajo que 042x evito. Endurecer a bloqueante cuando exista una captura
    programada y un TTL decidido.

    Before: snapshot esperado en .agent/runtime/ensemble/model_catalog_snapshot.json
        (runtime del MOTOR, no del destino).
    During: read-only; delega en check_catalog, que es puro salvo la lectura de
        los dos ficheros.
    After: passed=True SOLO si las dos fuentes son coherentes; passed=False +
        is_blocking=False (WARN VISIBLE, nunca SKIP silencioso) en cualquier
        otro caso -- snapshot ausente, checker no importable, snapshot no
        utilizable o pares divergentes -- nombrando el motivo exacto. codex
        H-01 (ronda P34 posterior a esta misma ficha): la version anterior
        devolvia passed=True para snapshot ausente e ImportError, lo que el
        propio contrato de este runner (ver run_preflight_check, 'imprime
        result.output SOLO si not result.passed') hace INVISIBLE -- la deuda
        de catalogo sin capturar quedaba fuera del informe de cada push,
        exactamente la deuda-invisible que estos gates combaten.
    """
    name = "Ensemble Profile Catalog (WOT-2026-222a, WARN)"
    snapshot_path = (
        _MOTOR_ROOT / ".agent" / "runtime" / "ensemble" / "model_catalog_snapshot.json"
    )
    if not snapshot_path.exists():
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"WARN: no existe {snapshot_path} todavia -- deuda declarada "
                "(WOT-2026-222a s.4); genera uno con "
                "scripts/refresh_ensemble_model_catalog.py"
            ),
            is_blocking=False,
        )
    try:
        from scripts.check_ensemble_profile_catalog import (
            CatalogSnapshotError,
            check_catalog,
        )
    except ImportError:
        return CheckResult(
            name=name,
            passed=False,
            output="WARN: check_ensemble_profile_catalog no importable",
            is_blocking=False,
        )
    try:
        errors = check_catalog(None, snapshot_path)
    except CatalogSnapshotError as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"WARN: snapshot no utilizable: {exc}",
            is_blocking=False,
        )
    if errors:
        return CheckResult(
            name=name,
            passed=False,
            output="WARN ("
            + str(len(errors))
            + " par/es divergentes): "
            + "; ".join(errors),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="OK: agents.json y el snapshot de catalogo coinciden.",
        is_blocking=False,
    )


def run_asignaciones_check(project_root: Path) -> CheckResult:
    """WOT-2026-229a: comprueba la vista derivada y sus snapshots marcados.

    Before: el renderizador vive en el MOTOR y las superficies del motor pueden
        declarar deriva.
    During: ejecuta el CLI en modo pasivo, con cwd en `_MOTOR_ROOT`.
    After: devuelve el resultado como bloqueante en el motor y como WARN visible
        para un destino externo.
    """
    script = _MOTOR_ROOT / "scripts" / "flight" / "render_asignaciones.py"
    result = run_subprocess_check(
        [sys.executable, str(script), "--check"],
        "Asignaciones del vuelo (WOT-2026-229a)",
        _MOTOR_ROOT,
    )
    is_motor = project_root.resolve() == _MOTOR_ROOT.resolve()
    return result._replace(is_blocking=is_motor)


def run_flight_plan_collision_check(project_root: Path) -> CheckResult:
    """WOT-2026-027h: colision INTER-plan en queued/ (check HERMANO de validate_batch_dag).

    Por que AQUI. validate_batch_dag valida UN dag y es CIEGO al conjunto; el unico
    punto que corre solo Y conoce el destino cuyo queued/ contiene TODOS los planes es
    el cierre. El import es ESTATICO para que `check_guard_wiring` alcance este
    call-site y cuente el guard como CABLEADO (precedente: `run_guard_wiring_orphan_check`).
    Retirar esta invocacion deja el guard UNWIRED -> lo caza check_guard_wiring
    (mutation del DoD de des-cableado).

    WARN (is_blocking=False) a proposito, precedente run_guard_wiring_orphan_check: el
    queued/ real YA colisiona antes de introducir la barrera (deuda historica medida),
    y bloquear el cierre con ella seria un falso-rojo heredado. El CHECK en si (exit!=0)
    es fiel al contrato "colision SIEMPRE falla, sin allowlist"; es el CABLEADO el que
    nace no bloqueante. Criterio de salida a is_blocking=True: WOT-2026-040r (limpiar
    queued/ hasta exit 0 y endurecer con prueba que falle ante colision fixture).

    Before: project_root resoluble; queued/ puede existir o no.
    During: recorre orchestrator_pipeline/flight_plans/queued/*.json (read-only) y cruza
        ticket-ids y shared_surfaces entre planes.
    After: passed=True si no hay colisiones o queued/ no existe (SKIP nombrado, nunca un
        verde mudo); False (WARN) con el listado si las hay. Read-only.
    """
    name = "Flight Plan Collision (WOT-2026-027h)"
    try:
        from scripts.check_flight_plan_collision import find_collisions
    except ImportError:
        from check_flight_plan_collision import (  # type: ignore[no-redef]
            find_collisions,
        )

    queued_dir = project_root / "orchestrator_pipeline" / "flight_plans" / "queued"
    if not queued_dir.is_dir():
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no existe {queued_dir} (sin planes en cola).",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    collisions = find_collisions(queued_dir)
    if collisions:
        detail = "\n".join(f"  - {c.render()}" for c in collisions)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(collisions)} colision(es) inter-plan en queued/:\n{detail}\n"
                "Un ticket en 2 planes o una shared_surface compartida es una colision "
                "(SIN allowlist). El caso legitimo de coordinacion se resuelve sacando de "
                "queued/ el plan que espera, no relajando el check (WOT-2026-027h)."
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="queued/ sin colisiones inter-plan",
        is_blocking=False,
    )


def run_flight_plans_index_check(project_root: Path) -> CheckResult:
    """WOT-2026-042c: reconcile INDEX.md with queued/ and in_flight/.

    Before: ``project_root`` resolves to a destination that may contain
        ``orchestrator_pipeline/flight_plans``.
    During: import the read-only reconciler statically and compare the registry
        with its managed plan directories.
    After: return a non-blocking SKIP when there is no registry to reconcile,
        a non-blocking clean result when it is consistent, or a non-blocking
        warning listing every discrepancy.
    """
    name = "Flight Plans Index (WOT-2026-042c)"
    try:
        from scripts.check_flight_plans_index import find_discrepancies
    except ImportError:
        from check_flight_plans_index import (  # type: ignore[no-redef]
            find_discrepancies,
        )

    flight_plans_dir = project_root / "orchestrator_pipeline" / "flight_plans"
    index_path = flight_plans_dir / "INDEX.md"
    queued_dir = flight_plans_dir / "queued"
    queued_plans = (
        [
            path
            for path in queued_dir.iterdir()
            if path.is_file()
            and not path.name.startswith(".")
            and path.name.endswith((".json", ".md"))
        ]
        if queued_dir.is_dir()
        else []
    )
    if not index_path.is_file() and not queued_plans:
        return CheckResult(
            name=name,
            passed=True,
            output="SKIP: [OK] sin INDEX.md ni planes en queued/ (nada que reconciliar)",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    discrepancies = find_discrepancies(flight_plans_dir)
    if discrepancies:
        detail = "\n".join(f"  - {item.render()}" for item in discrepancies)
        return CheckResult(
            name=name,
            passed=False,
            output=f"{len(discrepancies)} discrepancia(s) en flight_plans/:\n{detail}",
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="INDEX.md y planes de vuelo reconciliados",
        is_blocking=False,
    )


def run_launch_prompt_paths_check(project_root: Path) -> CheckResult:
    """WOT-2026-067n: un prompt de arranque no puede mandar leer runtime SIN ruta.

    Por que AQUI. Los prompts de arranque viven en el `.agent/planning/` del DESTINO, y
    el cierre es el unico camino que corre solo Y conoce ese destino. El import es
    ESTATICO para que `check_guard_wiring` alcance este call-site y cuente el guard como
    CABLEADO (precedente: `run_flight_plan_collision_check`). Retirar esta invocacion
    deja el guard UNWIRED -> lo caza check_guard_wiring (mutation del DoD de
    des-cableado).

    EL FALLO QUE CIERRA, medido y con coste: el 2026-09-10 un prompt decia "Confirma que
    `work_plan.md` activo apunta a ..." sin prefijo de raiz. En esta topologia hay DOS
    `.agent/collaboration/` (el seed neutro del worktree y el operativo del destino); el
    Builder resolvio contra su cwd, leyo un ticket ajeno COMPLETED y reporto
    `RUNTIME_NOT_BOOTSTRAPPED`. Su razonamiento fue correcto: el prompt era ambiguo. La
    norma ya existia (`AGENTS.md:142`); faltaba el mecanismo.

    WARN (is_blocking=False) a proposito, mismo precedente: 2 de los 3 prompts vivos YA
    violan la regla antes de introducir la barrera (deuda medida: 6 hallazgos), y
    bloquear el cierre con ella seria un falso-rojo heredado. El CHECK en si (exit!=0) es
    fiel al contrato; es el CABLEADO el que nace no bloqueante. Criterio de salida a
    is_blocking=True: censo de R1 en 0 sobre los prompts vivos.

    LIMITE MEDIDO del des-cableado (2026-09-10, no heredado): retirar SOLO esta linea
    de `results.append(...)` NO lo caza `check_guard_wiring` -- la arista sobrevive
    porque el import estatico de esta misma funcion la sostiene. La mutacion que SI
    lo caza es retirar la funcion ENTERA (medido: rc=1, "esperaba cableado desde
    ['scripts/prepush_check.py'], ahora NADA"). Es la misma familia que el baseline
    documenta ("se sostenian TAMBIEN con prosa viva"), y se deja escrita aqui en vez
    de descubrirla la proxima vez.

    Before: project_root resoluble; `.agent/planning/` puede existir o no.
    During: lee `builder_prompt_*.md` (read-only) y aplica R1 (orden de lectura sin ruta
        absoluta) y R2 (placeholder sin expandir).
    After: passed=True sin hallazgos o si no hay directorio (SKIP nombrado, nunca un
        verde mudo); False (WARN) con el listado y el DENOMINADOR. Read-only.
    """
    name = "Launch Prompt Paths (WOT-2026-067n)"
    try:
        from scripts.check_launch_prompt_paths import audit
    except ImportError:
        from check_launch_prompt_paths import audit  # type: ignore[no-redef]

    planning = project_root / ".agent" / "planning"
    if not planning.is_dir():
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no existe {planning} (sin prompts de arranque).",
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    findings, prompts = audit(project_root)
    denom = f"{len(prompts)} prompt(s) auditado(s)"
    if findings:
        detail = "\n".join(f"  - {f.render()}" for f in findings)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{denom}, {len(findings)} hallazgo(s):\n{detail}\n"
                "Un prompt que ordena leer runtime SIN ruta absoluta deja al Builder "
                "resolver contra su cwd, y en esta topologia eso es el seed neutro del "
                "worktree (AGENTS.md:142). Escribe la ruta completa del destino."
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=f"{denom}, sin hallazgos",
        is_blocking=False,
    )


def run_builder_prompt_obligations_check(project_root: Path) -> CheckResult:
    """WOT-2026-067z: cada prompt que declara `cid-bui-implement-v1` transporta
    los verbos de cierre que su canonico declara obligatorios.

    La lista de verbos se DERIVA del canonico en cada corrida (frase de
    existencia del handoff + tabla de codigos de parada, filtrada por seccion
    "handoff"); si el canonico cambia, la lista sigue al texto y si un anclaje
    desaparece el guard FALLA CERRADO (exit 3), nunca audita con una lista
    vacia. El CONTROL CONTRARIO esta implementado: una mencion SOLO en contexto
    negativo o como dato (celda no-primeras de fila pipe) no transporta.

    WARN (is_blocking=False) a proposito, mismo precedente que el hermano de
    arriba: la deuda historica del corpus ya existe (medida 2026-10-11: 25
    prompts declaran el cid, ~20 omiten al menos un verbo; 4 omiten
    `--mark-ready` por completo) y bloquear el cierre con ella seria un
    falso-rojo heredado. El CHECK en si (exit!=0 del CLI) es fiel al contrato;
    es el CABLEADO el que nace no bloqueante. Criterio de endurecimiento a
    is_blocking=True: censo del universo vivo (prompts staged de vuelos
    activos) en 0 hallazgos.

    PUNTO DE ENGANCHE DECLARADO (WOT-2026-067z): no existe hook ejecutable
    entre la redaccion del prompt y el lanzamiento del Builder, por lo que el
    guard se degrada a detective en DOS puntos: (a) TEMPRANO, manual -- el
    redactor corre el CLI justo tras escribir el prompt y antes de lanzar;
    (b) CIERRE, este cableado. Ninguno de los dos corre solo en el tramo
    redaccion->lanzamiento; la degradacion esta declarada en el docstring del
    guard y en el BUILDER REPORT del ticket.

    Before: project_root resoluble; el canonico vive en el MOTOR (se resuelve
        relativo a este repo via el default del CLI).
    During: deriva los verbos del canonico y clasifica las menciones de cada
        prompt del universo (read-only).
    After: passed=True sin hallazgos o si no hay universo (SKIP nombrado,
        nunca un verde mudo); False (WARN) con el listado y el DENOMINADOR.
        Un fallo de derivacion del canonico (exit 3) se propaga como check
        fallido: no se audita con una lista parcial.
    """
    name = "Builder Prompt Obligations (WOT-2026-067z)"
    try:
        from scripts.check_builder_prompt_obligations import (
            audit_prompt_universe,
            derive_verbs_from_file,
        )
    except ImportError:
        from check_builder_prompt_obligations import (  # type: ignore[no-redef]
            audit_prompt_universe,
            derive_verbs_from_file,
        )

    canonical = (
        Path(__file__).resolve().parent.parent
        / "prompts"
        / "orchestrator_launch_builder.md"
    )
    try:
        commands, stop_codes = derive_verbs_from_file(canonical)
    except OSError as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"canonico ilegible ({canonical}): {exc}",
            is_blocking=False,
        )
    except Exception as exc:  # DerivationError: fail-closed, nunca lista parcial
        return CheckResult(
            name=name,
            passed=False,
            output=f"derivacion de verbos imposible (CONTRACT_GAP): {exc}",
            is_blocking=False,
        )
    verbs = commands + stop_codes
    findings, prompts = audit_prompt_universe(project_root, verbs)
    denom = f"{len(prompts)} prompt(s) auditado(s)"
    if not prompts:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: {denom} en {project_root / '.agent' / 'planning'} "
                "(sin prompts que declaren el contract_id)."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    if findings:
        detail = "\n".join(f"  - {f.render()}" for f in findings)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{denom}, {len(findings)} hallazgo(s), verbos derivados: "
                f"{', '.join(verbs)}\n{detail}"
            ),
            is_blocking=False,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=f"{denom}, sin hallazgos, verbos derivados: {', '.join(verbs)}",
        is_blocking=False,
    )


def run_prompt_line_budget_check(project_root: Path) -> CheckResult:
    """WOT-2026-090d: los prompts normativos respetan su `line_budget` declarado.

    Por que un guard y no solo la prosa del ticket: la norma ("declara un
    presupuesto en cabecera") no se auto-cumple -- sin un camino que corra solo
    sobre el commit, el presupuesto declarado se vuelve decorativo en cuanto el
    prompt vuelve a crecer (RIESGO explicito del ticket: "fail-open si el nuevo
    lint no se cablea -- el gate debe fallar cerrado"). Mismo precedente de
    cableado que `run_launch_prompt_paths_check`/`run_builder_prompt_obligations_check`:
    import ESTATICO del modulo para que `check_guard_wiring` cuente la arista.

    A diferencia de esos dos hermanos (WARN por deuda heredada), este guard
    nace BLOQUEANTE: los dos prompts canonicos ya cumplen su presupuesto en el
    mismo commit que introduce el campo (no hay deuda historica que heredar),
    asi que no existe el riesgo de falso-rojo heredado que motivo el WARN ahi.

    Before: `project_root` es la raiz del repo_motor (donde viven los dos
        prompts de `check_prompt_line_budget.NORMATIVE_PROMPTS`).
    During: invoca `check_prompt_line_budget.audit()` sobre cada prompt del
        universo cerrado. Read-only, sin red ni subprocess.
    After: passed=True si todos declaran `line_budget` y lo cumplen; False
        (BLOQUEANTE) si falta el campo o si algun fichero supera su propio
        presupuesto, con el detalle de cada hallazgo.
    """
    name = "Prompt Line Budget (WOT-2026-090d)"
    try:
        from scripts.check_prompt_line_budget import NORMATIVE_PROMPTS, audit
    except ImportError:
        from check_prompt_line_budget import (  # type: ignore[no-redef]
            NORMATIVE_PROMPTS,
            audit,
        )

    findings = []
    audited = []
    for rel in NORMATIVE_PROMPTS:
        path = project_root / rel
        if not path.is_file():
            continue
        result = audit(path)
        audited.append(rel)
        if not result.within_budget:
            findings.append(f"{rel}: {result.motivo}")

    denom = f"{len(audited)} prompt(s) auditado(s)"
    if findings:
        nl = chr(10)
        detail = nl.join(f"  - {f}" for f in findings)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{denom}, {len(findings)} hallazgo(s):{nl}{detail}{nl}"
                "Un prompt sin line_budget o que lo supera deja el presupuesto "
                "declarado en AGENTS.md/WOT-2026-090d como decorativo."
            ),
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=f"{denom}, todos dentro de presupuesto",
        is_blocking=True,
    )


def run_arranques_index_check(project_root: Path) -> CheckResult:
    """WOT-2026-067m: cuadre `arranques/_archive/` <-> `_archive/INDEX.md` (AMBAS direcciones).

    Por que AQUI. El indice que hace consultable el historico de `arranques/` es
    BARRERA y no norma (DEC-067L-002): solo lo es si un camino que corre solo lo
    INVOCA. Este es ese camino -- el cierre conoce el `project_root` del destino.
    El import es ESTATICO para que `check_guard_wiring` alcance este call-site y
    cuente `check_arranques_index` como CABLEADO (precedente literal:
    `run_flight_plan_collision_check`, `prepush_check.py:1733`). Retirar la funcion
    entera lo pone UNWIRED y `check_guard_wiring` lo caza.

    BLOQUEANTE (is_blocking=True), a diferencia de los WARN heredados: el
    `_archive/` nace CONSISTENTE (lo escribe `archive_arranques.py`, que valida el
    PLANO COMPLETO antes de mover un solo byte -- WOT-2026-067n -- e invoca ademas
    este mismo guard tras la mudanza), asi que no hay deuda historica que degradar
    a WARN. Un desajuste es un fallo de la barrera, no un residuo.

    Aviso de alcance: esa consistencia de origen vale para el archivador. Una mano
    humana que mueva ficheros a `_archive/` sin tocar el INDEX produce el mismo
    desajuste, y es precisamente lo que este guard existe para cazar.

    Before: `project_root` resoluble; `_archive/` puede existir o no.
    During: lee (read-only) los ficheros de `arranques/_archive/` y las filas de
        `_archive/INDEX.md`; cruza ambos conjuntos en las dos direcciones.
    After: passed=True con SKIP nombrado si `_archive/` no existe (nunca un verde
        mudo) o si cuadra; passed=False (BLOQUEANTE) con el listado si hay
        desajustes. Read-only.
    """
    name = "Arranques Index (WOT-2026-067m)"
    try:
        from scripts.check_arranques_index import (
            check_index_consistency,
            parse_index_filenames,
        )
    except ImportError:
        from check_arranques_index import (  # type: ignore[no-redef]
            check_index_consistency,
            parse_index_filenames,
        )

    arranques_dir = project_root / "orchestrator_pipeline" / "arranques"
    if not (arranques_dir / "_archive").is_dir():
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: no existe {arranques_dir / '_archive'} "
                "(sin historico archivado)."
            ),
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    findings = check_index_consistency(arranques_dir)
    if findings:
        detail = "\n".join(f"  - {finding}" for finding in findings)
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(findings)} desajuste(s) INDEX <-> _archive/:\n{detail}\n"
                "El historico de arranques/ se MUEVE con una fila por fichero "
                "(DEC-067L-002); un fichero sin fila o una fila sin fichero es un "
                "desajuste real, no deuda declarada."
            ),
            is_blocking=True,
        )
    # WOT-2026-067n: el verde PUBLICA su denominador. Sin el, un cuadre sobre
    # `_archive/` con 0 ficheros y 0 filas se lee igual que uno sustantivo -- la
    # familia "un exit 0 puede significar 'no hice nada'". El CLI del guard ya los
    # imprimia; el camino mas transitado (este) los perdia.
    archive_dir = arranques_dir / "_archive"
    n_files = sum(
        1 for p in archive_dir.iterdir() if p.is_file() and p.name != "INDEX.md"
    )
    n_rows = len(parse_index_filenames(archive_dir / "INDEX.md"))
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"INDEX.md cuadra con _archive/ en ambas direcciones "
            f"({n_files} fichero(s) en disco, {n_rows} fila(s) en el indice)."
        ),
        is_blocking=True,
    )


def run_operational_artifact_paths_check(project_root: Path) -> CheckResult:
    """WOT-2026-054g: un artefacto OPERATIVO del destino no puede llevar un rol
    <MOTOR_ROOT>/<DESTINO_ROOT> sin resolver.

    Por que AQUI. `orchestrator_pipeline/{reports,arranques,flight_plans}` viven en
    el destino, y el cierre es el unico camino que corre solo Y conoce ese destino.
    El import es ESTATICO para que `check_guard_wiring` alcance este call-site
    (precedente: `run_arranques_index_check`, `run_flight_plan_collision_check`).

    BLOQUEANTE a proposito, a diferencia de sus primos WARN de la misma familia
    (`run_launch_prompt_paths_check`): el guard mide CONTEO POR FICHERO contra un
    baseline (`scripts/operational_artifact_paths_baseline.json`) que ya absorbe la
    deuda historica medida (121 ficheros, 918 hits, re-medido 2026-10-11) -- no hay
    deuda heredada que degradar a WARN, igual que `run_arranques_index_check` nace
    consistente porque su archivador comparte guard. Solo FALLA lo NUEVO (un
    fichero fuera del baseline con el rol sin resolver) o lo EMPEORADO (un fichero
    ya baselineado que gana hits por encima de lo declarado).

    Before: project_root resoluble; las 3 rutas pueden existir o no.
    During: ejecuta `audit()` sobre las 3 rutas operativas del destino contra el
        baseline del motor. Read-only.
    After: passed=True si ningun fichero excede su baseline (WARN nombrado si las
        3 rutas estan ausentes, nunca ERROR: destino sin informes todavia no es un
        defecto); passed=False (BLOQUEANTE) con el listado si alguno lo excede.
    """
    name = "Operational Artifact Paths (WOT-2026-054g)"
    try:
        from scripts.check_operational_artifact_paths import audit
    except ImportError:
        from check_operational_artifact_paths import audit  # type: ignore[no-redef]

    code, lines = audit(project_root)
    output = "\n".join(lines)
    return CheckResult(name=name, passed=(code == 0), output=output, is_blocking=True)


def run_arranque_material_paths_check(project_root: Path) -> CheckResult:
    """WOT-2026-055s: material de arranque (ARRANQUE_/ENCARGO_/PROPUESTA_/INCIDENT_)
    fuera de la ruta declarada `orchestrator_pipeline/arranques/` en la RAIZ del
    destino.

    Por que AQUI. Antes de este guard, un `ARRANQUE_*` en la raiz y otro en la
    ruta declarada salian IGUAL por `git status` (`??` los dos): convencion, no
    barrera. El cierre es el unico camino que corre solo Y conoce el
    `project_root` del destino -- mismo argumento que `run_arranques_index_check`
    y `run_operational_artifact_paths_check`. El import es ESTATICO para que
    `check_guard_wiring` alcance este call-site y cuente
    `check_arranque_material_paths` como WIRED (precedente literal:
    `run_operational_artifact_paths_check`, WOT-2026-054g). Retirar la funcion
    entera lo pone UNWIRED y `check_guard_wiring` lo caza.

    BLOQUEANTE (is_blocking=True): el censo al nacer (re-medido 2026-10-11) es
    0 ficheros gobernados en la raiz del destino, asi que no hay deuda
    historica que amnistiar a WARN, igual que sus dos primos bloqueantes
    vecinos.

    Ambito: SOLO el nivel raiz del destino (no recursivo) -- la ruta declarada
    y `orchestrator_pipeline/reports/*` (Forbidden Surface con su propia
    allowlist) quedan FUERA por diseno; ver el docstring del modulo guard.

    Before: project_root resoluble a la raiz del destino.
    During: import ESTATICO de `audit` + lectura read-only del nivel raiz.
    After: passed=True con el denominador publicado si la raiz esta limpia;
        passed=False (BLOQUEANTE) listando los ficheros mal colocados. La raiz
        inexistente tambien falla (fail-closed del guard, sin verde mudo).
    """
    name = "Arranque Material Paths (WOT-2026-055s)"
    try:
        from scripts.check_arranque_material_paths import audit
    except ImportError:
        from check_arranque_material_paths import audit  # type: ignore[no-redef]

    code, lines = audit(project_root)
    output = "\n".join(lines)
    return CheckResult(name=name, passed=(code == 0), output=output, is_blocking=True)


def run_handoff_state_sha_check(project_root: Path) -> CheckResult:
    """WOT-2026-024t (superficie 2): a handoff's STATE section must not embed a SHA
    (it rots the instant HEAD moves). WARN by default (is_blocking=False), FAIL when
    HANDOFF_STATE_SHA_STRICT=1. The toggle keeps it a real barrier (it CAN block on
    demand) rather than a never-blocks reporter (M20). Reports every hit; the current
    reports dir may hold a consumed ARRANQUE with a stale SHA -- WARN default avoids a
    false red on that legacy handoff while still surfacing it.
    """
    name = "Handoff State SHA (WOT-2026-024t)"
    strict = os.environ.get("HANDOFF_STATE_SHA_STRICT", "").strip() == "1"
    try:
        from scripts.check_handoff_state_sha import scan_handoffs
    except ImportError:
        from check_handoff_state_sha import scan_handoffs  # type: ignore[no-redef]
    findings = scan_handoffs(project_root)
    if findings:
        detail = "\n".join(
            f"  - {f['file']}:{f['line']} under '{f['heading']}': {f['sha']}"
            for f in findings
        )
        mode = (
            "BLOCKING (HANDOFF_STATE_SHA_STRICT=1)."
            if strict
            else "WARN only; set HANDOFF_STATE_SHA_STRICT=1 to block."
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(findings)} SHA(s) embedded in a handoff STATE section:\n{detail}\n"
                f"Verify state against git instead of embedding a SHA. {mode}"
            ),
            is_blocking=strict,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="no SHA embedded in a handoff state section",
        is_blocking=strict,
    )


def run_handoff_committed_check(project_root: Path | None = None) -> CheckResult:
    """WOT-2026-040t (Pieza 1): reject a closeout whose work is not committed.

    Wires the rejector into a path that runs on its own. A commit is immutable;
    a working tree is not.

    SCOPE, stated honestly (corrected in review, WOT-2026-040t): closeout is NOT
    the moment the 2026-07-25 incident happened -- that race ran hours earlier,
    during the audit/suite window, and this check would have rejected the dirty
    tree only after three contradictory verdicts already existed. Two known gaps
    remain, both owned by follow-ups rather than silently implied away:
      * handoff time has no invocation: declaring "ready to audit @ sha" to a
        sister auditor triggers nothing.
      * ``--session-close --dry-run`` returns SKIP before prepush runs
        (scripts/closeout_steps/gates.py), which is the exact invocation
        WOT-2026-040j used.
    What this DOES buy: no closeout can certify a tree carrying uncommitted work
    or a repo-global stash.

    BLOCKING by design, unlike its WARN-default neighbours. Those tolerate known
    historical debt; this one has none -- an uncommitted tree or a pending stash
    at closeout time is always a live defect, never legacy. Making it WARN would
    reproduce the M20 never-blocks-reporter shape the policy rejects.

    SCOPE CORRECTED (WOT-2026-058l): this used to default unconditionally to
    the MOTOR repo, so a destination's closeout was blocked by a stash or
    dirty state left by ANY other flight working the shared motor -- a
    defect with no relation to the destination actually being closed
    (measured in vivo, ficha WOT-2026-058l, case Crear_Texto_LLM
    2026-08-21). Scope is now ``project_root`` (the repo_destino being
    closed): ``refs/stash`` is global to a SINGLE repository, so this still
    cannot miss a stash pushed by another worktree of that SAME
    destination -- it is simply no longer entangled with the motor's own
    stash/dirty state. Falls back to this script's own repo (the motor)
    only when no ``project_root`` is supplied.
    """
    name = "Handoff Committed (WOT-2026-040t)"
    try:
        from scripts.check_handoff_committed import EXIT_OK, evaluate
    except ImportError:
        from check_handoff_committed import (  # type: ignore[no-redef]
            EXIT_OK,
            evaluate,
        )
    root = (project_root or Path(__file__).resolve().parent.parent).resolve()
    code, lines = evaluate(root)
    return CheckResult(
        name=name,
        passed=code == EXIT_OK,
        output="\n".join(lines),
        is_blocking=True,
    )


def run_destination_pii_check(
    project_root: Path, motor_root: Path | None = None
) -> CheckResult:
    """WOT-2026-020t: destinations on this machine must not track the link file nor
    .agent/collaboration/ (they carry local absolute paths and leak PII on push).

    The SCRIPT is fail-closed (exit 1 on leaks, exit 2 when an included
    destination cannot be audited). The WARN/FAIL verdict lives HERE: WARN by
    default (the known dirty published destinations are live debt owned by
    WOT-2026-023b, human-gated -- failing every close until a human acts would
    be a false red), FAIL when DESTINATION_PII_STRICT=1. The toggle keeps this
    a real barrier (M20). motor_root defaults to THIS repo: the census is
    machine-wide and anchored at the motor, independent of the project being
    closed.
    """
    name = "Destination PII Leak (WOT-2026-020t)"
    strict = os.environ.get("DESTINATION_PII_STRICT", "").strip() == "1"
    try:
        from scripts.check_destination_pii_leak import run_audit
    except ImportError:
        from check_destination_pii_leak import run_audit  # type: ignore[no-redef]
    root = (
        motor_root if motor_root is not None else Path(__file__).resolve().parent.parent
    )
    audits, _discovery = run_audit(root)
    leaking = [a for a in audits if a.leaking]
    unauditable = [a for a in audits if a.error is not None]
    if leaking or unauditable:
        lines = [
            f"  - LEAK {a.root}: {len(a.tracked_files)} tracked file(s)"
            for a in leaking
        ] + [f"  - UNAUDITABLE {a.root}: {a.error}" for a in unauditable]
        mode = (
            "BLOCKING (DESTINATION_PII_STRICT=1)."
            if strict
            else "WARN only; set DESTINATION_PII_STRICT=1 to block."
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(leaking)} leaking / {len(unauditable)} unauditable "
                f"destination(s):\n" + "\n".join(lines) + "\n"
                f"Untrack is human-gated (WOT-2026-023b); the installer only "
                f"untracks under --untrack-existing. {mode}"
            ),
            is_blocking=strict,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="no destination tracks the managed PII surfaces",
        is_blocking=strict,
    )


def run_closeout_reconciliation_check(project_root: Path) -> CheckResult:
    """WOT-2026-024w: the live backlog must reconcile with the bus SUPERVISOR_CLOSED
    events (drift = a ticket closed on the bus but still live in the backlog, or
    declared-done without its bus event).

    The SCRIPT is fail-closed (run_gate report["all_pass"] False on drift). The
    WARN/FAIL verdict lives HERE: WARN by default, FAIL when
    CLOSEOUT_RECONCILE_STRICT=1. The toggle keeps it a real barrier (M20) that CAN
    block on demand, without failing every close today over pre-existing drift owned
    by older tickets (measured 2026-07-18: 5 drifts from 010s/010u/011f/013o/016a --
    a hard block would be a false red on debt this ticket does not own).
    """
    name = "Closeout Reconciliation (WOT-2026-024w)"
    strict = os.environ.get("CLOSEOUT_RECONCILE_STRICT", "").strip() == "1"
    try:
        from scripts.check_closeout_reconciliation import run_gate
    except ImportError:
        from check_closeout_reconciliation import run_gate  # type: ignore[no-redef]
    report = run_gate(project_root)
    if not report["all_pass"]:
        mode = (
            "BLOCKING (CLOSEOUT_RECONCILE_STRICT=1)."
            if strict
            else "WARN only; set CLOSEOUT_RECONCILE_STRICT=1 to block."
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"backlog<->bus drift detected (bus_closed={report.get('bus_closed')}, "
                f"live_backlog={report.get('live_backlog')}). {mode}"
            ),
            is_blocking=strict,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="live backlog reconciles with the bus SUPERVISOR_CLOSED events",
        is_blocking=strict,
    )


def run_state_integrity_check(project_root: Path) -> CheckResult:
    """WOT-2026-074x: the bus (live+archive union) and the .agent/collaboration/
    census must not shrink or disappear without a DECLARATION.

    The ticket's hermetic receipt: with the bus full (169 events) and with the
    bus emptied, ``--validate --json`` returns the SAME output -- losing the
    whole bus is indistinguishable from a healthy state. This check persists an
    anchor (``.agent/runtime/state_integrity.json``) and fails on an undeclared
    drop (union decrease, live below its high-water mark, collaboration census
    decrease, missing live surfaces, backlog_done losing lines).

    BLOCKING by design, with a declared escape: legitimate rotations
    (``scripts/archive_event_bus.py``, notifications/execution_log/review_queue
    rotations land in excluded paths and never trip the census) must declare
    their own shrinkage with ``python scripts/check_state_integrity.py
    --update --reason "<why>"``; the guard's own docstring lists the declared
    exclusions. No historical debt: the first run only creates a baseline, so
    a block can only come from a shrink the close being pushed observed.

    Before: ``project_root`` is the destino/motor whose collaboration and bus
        this close is about to publish.
    During: imports the guard (static import -> check_guard_wiring counts it
        WIRED) and runs it in check mode (read-only on the guarded surfaces;
        the anchor is updated upward on non-shrink).
    After: ``passed`` False (blocking) listing every undeclared shrink; a named
        SKIP when the root has no operational state at all (fresh context).
    """
    name = "State Integrity (WOT-2026-074x)"
    try:
        from scripts.check_state_integrity import run_check as _integrity_run_check
    except ImportError:
        from check_state_integrity import (  # type: ignore[no-redef]
            run_check as _integrity_run_check,
        )

    try:
        report = _integrity_run_check(project_root)
    except Exception as exc:  # fail-closed: a crashed guard is a finding
        return CheckResult(
            name=name,
            passed=False,
            output=f"state-integrity guard crashed: {exc!r}",
            is_blocking=True,
        )

    verdict = report["verdict"]
    if verdict == "skip":
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {report.get('skip_reason', 'sin estado operativo')}",
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    if verdict == "fail":
        findings = "; ".join(report["findings"])
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"mengua/desaparicion NO declarada: {findings}. Si es una "
                "rotacion legitima, declarala con: python "
                'scripts/check_state_integrity.py --update --reason "<motivo>"'
            ),
            is_blocking=True,
        )
    bus = report["current"]["bus"]
    collab = report["current"]["collab"]
    baseline_note = " (baseline creado)" if verdict == "baseline" else ""
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"bus union={bus['union_lines']} live={bus['live_lines']} | "
            f"collab files={collab['file_count']} | "
            f"backlog_done={collab['backlog_done_lines']}{baseline_note}"
        ),
    )


def run_audit_skips_check(project_root: Path) -> CheckResult:
    """WOT-2026-074x (DoD b): every canonical-suite SKIP must carry its motive
    in the seal set and be DECLARED for the close.

    G2 origin: with its audited surface missing, an audit test SKIPPED silently
    ("4 passed, 2 skipped") -- indistinguishable from an audit that inspected
    nothing. The seal now records the motive (``-rs`` in ``pytest.ini`` addopts
    feeds the skipped-summary into ``last-run.log``) and this check enforces
    the closeout obligation: skip count > 0 requires a
    ``skip-declarations.json`` for THAT sealed run classifying every skip
    (platform|surface-missing|other), with ``notes`` when a surface-missing
    skip exists.

    BLOCKING by design: unlike ``run_closeout_reconciliation_check`` there is
    no historical debt to amnesty -- a motive-less skip can only come from the
    run being closed. A missing seal is a named SKIP (fresh clone / no suite
    yet). NON-GOAL kept: ``pytest.skip`` itself is legitimate; only the
    unreported motive is the defect.

    Before: ``project_root`` holds ``.agent/runtime/pytest-safe/`` (maybe).
    During: imports the guard (static import -> WIRED) and runs it in check
        mode; the guard also rewrites the derived ``skip-report.json`` annex.
    After: ``passed`` False (blocking) naming the missing/undocumented skips;
        True otherwise.
    """
    name = "Audit Skip Motives (WOT-2026-074x)"
    try:
        from scripts.check_audit_skips import run_check as _audit_skips_run_check
    except ImportError:
        from check_audit_skips import (  # type: ignore[no-redef]
            run_check as _audit_skips_run_check,
        )

    try:
        report = _audit_skips_run_check(project_root)
    except Exception as exc:  # fail-closed: a crashed guard is a finding
        return CheckResult(
            name=name,
            passed=False,
            output=f"audit-skips guard crashed: {exc!r}",
            is_blocking=True,
        )

    verdict = report["verdict"]
    if verdict == "skip":
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: {report.get('skip_reason', 'sin sello')}",
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    if verdict == "fail":
        findings = "; ".join(report["findings"])
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{findings}. Declara los skips del run sellado en "
                ".agent/runtime/pytest-safe/skip-declarations.json (clases: "
                "platform|surface-missing|other)"
            ),
            is_blocking=True,
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"skips del sello={report['seal_skipped']} "
            f"(lotes del log={len(report['entries'])}); "
            f"declaracion={'presente' if report['declaration_present'] else 'no requerida'}"
        ),
    )


def run_landed_evidence_shape_check(project_root: Path) -> CheckResult:
    """Fail a close whose archived row carries commit evidence the guard cannot read.

    WOT-2026-043t. ``census_archived`` classifies TERMINAL rows; a row whose SHA was
    written into the STATE cell has no terminal state, so it matched none of
    required/audited/skipped_required/skipped_legacy and VANISHED -- while
    ``check_backlog_commits_landed`` still printed ``ERROR=0``. Measured 2026-08-03
    while archiving WOT-2026-040u: the row was real, the SHA was real, and no counter
    ever saw it.

    This is the WIRING half. The detector alone was a NORM: ``census_archived`` is
    called only by that script's CLI, and the CLI runs in no hook -- the static-import
    wiring recorded in ``guard_wiring_policy.yaml`` reaches ``audit``/
    ``parse_archived_commits`` via agent_controller, never the census. Here it runs on
    a path that runs by itself.

    BLOCKING by design, unlike its ``run_closeout_reconciliation_check`` sibling: that
    one defaults to WARN because it reports pre-existing drift owned by older tickets
    (a hard block would be a false red on debt the closing ticket does not own). This
    one has NO such debt -- the real archive measures 0 malformed rows today -- so a
    malformed row can only be introduced by the close being pushed. Blocking on your
    own defect is not a false red.

    Before: ``project_root`` is the destino whose ``_archive/backlog_done.md`` holds
        the closed rows. A missing archive is a PASS (nothing archived yet), never a
        fabricated failure.
    During: reads that one file and runs the pure-string census over it. No git, no
        network, no mutation.
    After: ``passed`` False (blocking) naming every offending ticket, or True.
    """
    name = "Landed Evidence Shape (WOT-2026-043t)"
    try:
        from scripts.check_backlog_commits_landed import census_archived
    except ImportError:
        from check_backlog_commits_landed import (
            census_archived,  # type: ignore[no-redef]
        )

    archive = project_root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    if not archive.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no {archive.name} in the destino (nothing archived yet)",
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        census = census_archived(archive.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        return CheckResult(
            name=name, passed=False, output=f"cannot read {archive}: {exc}"
        )
    malformed = census.get("malformed_evidence_tickets", [])
    if malformed:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(malformed)} archived row(s) carry a commit(s) cell but NO "
                f"terminal state, so the landing census cannot see them and its "
                f"ERROR=0 would be a false green. Put the terminal state in its own "
                f"cell and keep the SHA in the commit(s) cell. "
                f"Tickets: {', '.join(malformed)}"
            ),
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"every archived row with commit evidence is readable by the census "
            f"(required={census['required']} audited={census['audited']})"
        ),
    )


def run_backlog_live_landed_check(
    project_root: Path, motor_root: Path | None = None
) -> CheckResult:
    """WARN when a LIVE backlog row already has a landed closing commit (WOT-2026-078b).

    The complementary direction of ``run_landed_evidence_shape_check`` and of
    ``check_backlog_commits_landed``: those audit rows ALREADY archived as terminal,
    while a row still ``pending``/``blocked``/``deferred`` whose work landed stays
    invisible forever. Measured 2026-09-26 (WOT-2026-037a: commit 94e1f62 of
    2026-07-19/20, row ``pending`` for ~2 months) and again 2026-10-09 (6 live rows
    already committed).

    It is a RECOLLECTOR, never a reconciler: it names the candidate tickets and writes
    NOTHING -- no row is moved, edited or archived. WARN by design (``is_blocking``
    False), the DoD of the row: a "possible already-done" signal must never block a
    push, it is only declared. It is NOT a substitute for the archive guard; it is the
    third, orthogonal direction (live -> landed-but-unreconciled).

    Before: ``project_root`` is the destino whose ``backlog.md`` (live queue) is read.
        ``motor_root`` defaults to the resolved motor link (same pattern as
        ``run_dec_receipt_check``), falling back to ``_MOTOR_ROOT``. A destino with no
        ``backlog.md`` is a PASS (nothing to scan), never a fabricated failure.
    During: reads that one file and runs ``census_live_landed`` against ``origin/main``
        in ``motor_root`` (read-only git log; no network, no mutation).
    After: ``passed`` False and ``is_blocking`` False naming every candidate ticket and
        the subject that landed it, or ``passed`` True when the list is empty.
    """
    name = "Backlog Live Landed (WOT-2026-078b)"
    try:
        from scripts.check_backlog_commits_landed import census_live_landed
    except ImportError:
        from check_backlog_commits_landed import (  # type: ignore[no-redef]
            census_live_landed,
        )

    backlog = project_root / ".agent" / "collaboration" / "backlog.md"
    if not backlog.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"SKIP: no {backlog.name} in the destino (no live queue yet)",
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    if motor_root is None:
        motor_root = _MOTOR_ROOT
        try:
            from runtime.motor_link import resolve_motor_root

            resolved_motor_root = resolve_motor_root(project_root)
            if resolved_motor_root is not None:
                motor_root = resolved_motor_root
        except ImportError:
            pass

    try:
        content = backlog.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return CheckResult(
            name=name, passed=False, output=f"cannot read {backlog}: {exc}"
        )

    candidates = census_live_landed(content, "origin/main", motor_root)
    if candidates:
        listed = "; ".join(
            f"{c['ticket_id']} ({c['state']}): {c['landed_subject']}"
            for c in candidates
        )
        return CheckResult(
            name=name,
            passed=False,
            is_blocking=False,
            output=(
                f"{len(candidates)} live row(s) are still pending/blocked/deferred but "
                f"their closing commit already landed in origin/main -- candidates to "
                f"RECONCILE by hand (this check never archives anything). "
                f"Candidates: {listed}"
            ),
        )
    return CheckResult(
        name=name,
        passed=True,
        output="no live pending/blocked/deferred code/mixed row has a landed commit",
    )


def run_motor_destination_integration_check(
    project_root: Path, motor_root: Path | None = None
) -> CheckResult:
    """WOT-2026-024w: the motor<->destino integration gate (link coherence, single
    canonical authority, context resolution, publish-ready delegation).

    run_integration returns EXIT_OK (0) on a healthy integration; any non-zero is a
    real failure. A present invalid motor-destination link blocks by default; an
    absent link remains a visible WARN, and MOTOR_DEST_INTEGRATION_STRICT=1 keeps
    all failures blocking.

    Before: `project_root` is the evaluated destination root and the integration
        wrapper has not yet run.
    During: executes the wrapper and classifies a non-zero result as blocking when
        the link is present or strict mode is enabled.
    After: returns the wrapper result as passed, with an explicit visible WARN
        for an absent link and a blocking failure for a present invalid link.
    """
    name = "Motor<->Destino Integration (WOT-2026-024w)"
    strict = os.environ.get("MOTOR_DEST_INTEGRATION_STRICT", "").strip() == "1"
    link_present = (
        project_root / ".agent" / "config" / "motor_destination_link.json"
    ).is_file()
    try:
        from scripts.check_motor_destination_integration import run_integration
    except ImportError:
        from check_motor_destination_integration import (  # type: ignore[no-redef]
            run_integration,
        )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_integration(project_root, motor_root, audit_publication=False)
    if rc != 0:
        is_blocking = strict or link_present
        if strict:
            mode = "BLOCKING (MOTOR_DEST_INTEGRATION_STRICT=1)."
        elif link_present:
            mode = "BLOCKING: present motor-destination link is invalid."
        else:
            mode = "WARN only: no motor-destination link is present."
        return CheckResult(
            name=name,
            passed=False,
            output=f"integration gate rc={rc}:\n{buf.getvalue().strip()}\n{mode}",
            is_blocking=is_blocking,
        )
    return CheckResult(
        name=name,
        passed=True,
        output="motor<->destino integration gate passed",
        is_blocking=strict,
    )


def run_portable_memory_archive_check(project_root: Path) -> CheckResult:
    """Ejecuta el guard de schema del archive de memoria portable (WOT-2026-035b).

    Valida `.agent/runtime/memory/archive/observations.*.jsonl` (el UNICO
    vehiculo portable de la memoria del motor) contra el schema canonico.
    Blocking: el 2026-07-18 el archive trackeado llevo 2 entradas invalidas
    y ninguna barrera cableada lo detecto antes de este ticket.

    WOT-2026-038j: el guard vive SOLO en el motor, asi que su ruta y su
    `--motor-root` se resuelven contra el MOTOR, nunca contra `project_root`.
    Construirlos desde el destino hacia que el gate se autodestruyese en la
    topologia real (motor != destino) con un FALSO ROJO -- "can't open file
    <destino>/scripts/check_portable_memory_archive_schema.py" -- bloqueando el
    closeout por un fichero que nunca estuvo ahi. Se usa el mismo patron ya
    canonico en este modulo (`run_validate_all`): `_MOTOR_ROOT` como base y
    `resolve_motor_root` solo si resuelve un candidato existente.

    Args:
        project_root: Raiz del proyecto (destino) sobre la que corre el preflight.

    Returns:
        CheckResult con el estado del check de schema del archive.
    """
    motor_root = _MOTOR_ROOT
    try:
        from runtime.motor_link import resolve_motor_root

        resolved_motor_root = resolve_motor_root(project_root)
        if (
            resolved_motor_root is not None
            and (
                resolved_motor_root
                / "scripts"
                / "check_portable_memory_archive_schema.py"
            ).exists()
        ):
            motor_root = resolved_motor_root
    except ImportError:
        pass

    return run_subprocess_check(
        cmd=[
            sys.executable,
            str(motor_root / "scripts" / "check_portable_memory_archive_schema.py"),
            "--motor-root",
            str(motor_root),
        ],
        name="Portable Memory Archive Schema (WOT-2026-035b)",
        project_root=project_root,
    )


def run_dec_receipt_check(project_root: Path) -> CheckResult:
    """Ejecuta la barrera del recibo DEC sobre los buzones de fichas (WOT-2026-042x).

    `WOT-2026-042w` puso la NORMA en los dos prompts de sesion de DISENO: toda
    ficha deja un recibo estructurado (`DEC-<id> (motor)`, `DEC-<id> (destino)`
    o `DEC-no-aplica: <motivo>`). Este cableado es lo que la convierte en
    BARRERA: sin un camino que corra solo, la norma depende de que alguien se
    acuerde. Se cablea AQUI y no en el paso 8.bis del prompt de cierre porque
    `check_guard_wiring.py:11` no cuenta los prompts como superficie -- la cita
    en 8.bis documenta el criterio, nunca lo ejecuta.

    El guard vive SOLO en el motor: su ruta y su `--motor-root` se resuelven
    contra el MOTOR, nunca contra `project_root`, siguiendo el mismo patron que
    `run_portable_memory_archive_check` (WOT-2026-038j: construirlos desde el
    destino produce un FALSO ROJO por un fichero que nunca estuvo ahi).

    El registro del destino se pasa como ARGUMENTO. Resolver la topologia
    motor<->destino DENTRO del guard es una STOP condition del contrato: si el
    registro no existe, no se pasa el flag y todo recibo `(destino)` queda
    NO VERIFICABLE (ERROR), nunca "valido por defecto".

    WOT-2026-067x: si NO hay materia (cero fichas), el guard sale con
    `EXIT_EMPTY_UNIVERSE` y este consumidor lo mapea a `skipped=True` mediante
    `skip_exit_codes`, de modo que el informe lo marca como SKIP y no como un
    PASS ejecutado. Con materia valida el guard sigue `rc=0` (PASS genuino) y
    con un ERROR sigue `rc=1` (`passed=False`).

    Args:
        project_root: Raiz del destino sobre la que corre el preflight; de ella
            se derivan los buzones de fichas y el registro de decisiones.

    Returns:
        CheckResult con el estado de la barrera del recibo DEC.
    """
    motor_root = _MOTOR_ROOT
    try:
        from runtime.motor_link import resolve_motor_root

        resolved_motor_root = resolve_motor_root(project_root)
        if (
            resolved_motor_root is not None
            and (resolved_motor_root / "scripts" / "check_dec_receipt.py").exists()
        ):
            motor_root = resolved_motor_root
    except ImportError:
        pass

    cmd = [
        sys.executable,
        str(motor_root / "scripts" / "check_dec_receipt.py"),
        "--motor-root",
        str(motor_root),
        # WOT-2026-043a: el guard se auto-audita contra KNOWN_BACKLOG_INBOX_RELS
        # (su propia fuente de verdad) y falla si encuentra un `backlog_inbox`
        # en disco que ninguno de los `--inbox` de abajo cubre -- un buzon no
        # cubierto no puede dar verde, ni siquiera por rename o alta de un
        # tercero que este llamante no sepa todavia.
        "--project-root",
        str(project_root),
    ]

    destino_registry = project_root / ".agent" / "planning" / "decisions.md"
    if destino_registry.is_file():
        cmd += ["--destino-registry", str(destino_registry)]

    for inbox in (
        # Los DOS buzones reales, medidos sobre el destino el 2026-07-29 (6 + 8
        # = las 14 fichas del censo del contrato). El segundo vive bajo
        # `collaboration/`, no bajo `planning/`: pasar solo el primero habria
        # dejado 8 de 14 fichas SIN mirar, con el guard igualmente en verde.
        # MISMA tupla que `check_dec_receipt.KNOWN_BACKLOG_INBOX_RELS`: si
        # alguna vez diverge, el `--project-root` de arriba lo caza (WOT-2026-043a).
        project_root / "orchestrator_pipeline" / "backlog_inbox",
        project_root / ".agent" / "collaboration" / "backlog_inbox",
    ):
        if inbox.is_dir():
            cmd += ["--inbox", str(inbox)]

    # WOT-2026-043a DoD(a): la clausula D5 pide recibo para "una ficha O UN
    # PLAN" -- los planes de `flight_plans/queued/*.json` son la mitad del
    # universo que, antes de esta ficha, ningun guard miraba.
    queued_dir = project_root / "orchestrator_pipeline" / "flight_plans" / "queued"
    if queued_dir.is_dir():
        cmd += ["--flight-plans-queued", str(queued_dir)]

    from scripts.check_dec_receipt import EXIT_EMPTY_UNIVERSE

    return run_subprocess_check(
        cmd=cmd,
        name="DEC Receipt Barrier (WOT-2026-042x)",
        project_root=project_root,
        skip_exit_codes=(EXIT_EMPTY_UNIVERSE,),
    )


def run_dec_receipt_ticket_contracts_check(project_root: Path) -> CheckResult:
    """Barrera del recibo DEC sobre `ticket_contracts.md` (WOT-2026-088g).

    Hermana de `run_dec_receipt_check` (WOT-2026-042x), que solo cubre las
    fichas de los buzones (`*.tickets.md`). Un contrato `frozen` de
    `.agent/planning/ticket_contracts.md` puede citar una DEC inexistente y, sin
    esta verificacion, nadie lo detecta hasta que un Builder la busca y no la
    encuentra (`DEC-086H-001`/`DEC-086K-001`/`DEC-085A-001`, medidos el
    2026-09-30 y materializados a mano en el commit `74b5d57`).

    El cuerpo de `run_dec_receipt_check` NO se toca: esta es una funcion NUEVA,
    cableada INMEDIATAMENTE DESPUES de su `results.append(...)` en el closeout.

    El guard vive SOLO en el motor: su ruta y su `--motor-root` se resuelven
    contra el MOTOR, nunca contra `project_root` (mismo patron que
    `run_dec_receipt_check`, WOT-2026-038j). El registro del destino entra como
    ARGUMENTO (`--destino-registry`); resolver la topologia dentro del guard es
    una STOP condition heredada del contrato.

    Si `.agent/planning/ticket_contracts.md` no existe, SKIP explicito sin
    invocar el subprocess (patron de "fichero ausente" de otros `run_*_check`).

    Args:
        project_root: Raiz del destino; de ella se deriva `ticket_contracts.md`.

    Returns:
        CheckResult con el estado de la barrera sobre los contratos.
    """
    name = "DEC Receipt Barrier ticket_contracts (WOT-2026-088g)"
    contract_file = project_root / ".agent" / "planning" / "ticket_contracts.md"
    if not contract_file.is_file():
        return CheckResult(
            name=name,
            passed=True,
            output=f"No ticket_contracts.md at {contract_file} (skipped)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    motor_root = _MOTOR_ROOT
    try:
        from runtime.motor_link import resolve_motor_root

        resolved_motor_root = resolve_motor_root(project_root)
        if (
            resolved_motor_root is not None
            and (resolved_motor_root / "scripts" / "check_dec_receipt.py").exists()
        ):
            motor_root = resolved_motor_root
    except ImportError:
        pass

    cmd = [
        sys.executable,
        str(motor_root / "scripts" / "check_dec_receipt.py"),
        "--motor-root",
        str(motor_root),
        "--ticket-contracts",
        str(contract_file),
    ]

    destino_registry = project_root / ".agent" / "planning" / "decisions.md"
    if destino_registry.is_file():
        cmd += ["--destino-registry", str(destino_registry)]

    from scripts.check_dec_receipt import EXIT_EMPTY_UNIVERSE

    return run_subprocess_check(
        cmd=cmd,
        name=name,
        project_root=project_root,
        skip_exit_codes=(EXIT_EMPTY_UNIVERSE,),
    )


def run_escalation_receipt_resolution_check(project_root: Path) -> CheckResult:
    """Barrera: un RECIBO REEJECUTABLE con placeholder sin resolver es indeterminado (WOT-2026-054d).

    MEDIDO 2026-08-10: un comando citado con `<DESTINO_ROOT>` en el RECIBO
    REEJECUTABLE de una ficha de escalado se resolvio a dos ficheros DISTINTOS
    en dos sesiones distintas, cada una obteniendo un resultado opuesto sin
    equivocarse -- ninguna declaro a que resolvio el placeholder. Hermana de
    arquitectura de `run_dec_receipt_check` (mismos buzones, mismo patron de
    grandfathering declarado en el propio guard), cableada INMEDIATAMENTE
    DESPUES de la barrera del recibo DEC porque auditan la MISMA superficie de
    fichas (`*.tickets.md`).

    A diferencia de `run_dec_receipt_check`, este guard no cruza repos (no
    resuelve ningun registro de decisiones): solo lee el texto de las fichas
    ya presentes en el destino, asi que no necesita `--motor-root` ni
    `--destino-registry`.

    Args:
        project_root: Raiz del destino; de ella se derivan los dos buzones de
            fichas conocidos (mismos que `run_dec_receipt_check`).

    Returns:
        CheckResult con el estado de la barrera de resolucion de placeholders.
    """
    motor_root = _MOTOR_ROOT
    try:
        from runtime.motor_link import resolve_motor_root

        resolved_motor_root = resolve_motor_root(project_root)
        if (
            resolved_motor_root is not None
            and (
                resolved_motor_root
                / "scripts"
                / "check_escalation_receipt_resolution.py"
            ).exists()
        ):
            motor_root = resolved_motor_root
    except ImportError:
        pass

    cmd = [
        sys.executable,
        str(motor_root / "scripts" / "check_escalation_receipt_resolution.py"),
    ]

    for inbox in (
        # Los MISMOS dos buzones que `run_dec_receipt_check` (WOT-2026-025k
        # censo: dejar uno fuera deja fichas sin mirar con el guard en verde).
        project_root / "orchestrator_pipeline" / "backlog_inbox",
        project_root / ".agent" / "collaboration" / "backlog_inbox",
    ):
        if inbox.is_dir():
            cmd += ["--inbox", str(inbox)]

    from scripts.check_escalation_receipt_resolution import EXIT_EMPTY_UNIVERSE

    return run_subprocess_check(
        cmd=cmd,
        name="Escalation Receipt Resolution Barrier (WOT-2026-054d)",
        project_root=project_root,
        skip_exit_codes=(EXIT_EMPTY_UNIVERSE,),
    )


def run_inbox_drainage_check(project_root: Path) -> CheckResult:
    """WOT-2026-042u: unico backlog_inbox canonico + drenaje descubierto desde codigo.

    El fallo de la ficha: "hay DOS buzones y el drenaje no lee ninguno: una sesion
    que mire uno pierde el otro". El consumidor de la fusion (Bloque 8.bis) era
    100% prompt-level -- una NORMA. Este conector es la BARRERA: llama la tricotomia
    pending/drained/stray del guard por IMPORT ESTATICO (patron WOT-2026-042m: el
    AST de 1-hop de check_guard_wiring alcanza el call-site y lo cuenta WIRED; si
    el AST llegara a NO alcanzarlo, la alternativa es declaracion wired_via + Probe
    -- hoy medido WIRED, y dejar una entrada en guard_wiring_policy.yaml seria una
    declaracion STALE que el propio gate caza, formula medida en
    check_guard_wiring.py).

    Asimetria deliberada, en el orden del contrato del buzon (README: "registrar
    nunca debe bloquear el cierre que lo permite"):
      - STRAY (`*.tickets.md` fuera del canonico, no en zona terminal explicita)
        -> BLOQUEANTE con diagnostico self-service (que ficha, donde, como moverla).
        Hoy no hay deuda historica de esta clase (medido al arrancar el vuelo:
        canonico 16 pending / legacy 0 fichas / 0 estrays), asi que nace
        bloqueante sin grandfathering.
      - PENDING (fichas vivas del canonico esperando fusion) -> WARN census con n
        y edad de la mas antigua; jamas bloquea.
    Va en closeout (tras 6n) y no en pre-commit: su superficie son los buzones del
    DESTINO, y este es el unico camino auto-ejecutable que los conoce (mismo
    argumento que 6n: WOT-2026-042x).
    """
    from scripts.check_inbox_drainage import (  # import ESTATICO
        CANONICAL_INBOX_REL,
        classify_inbox,
    )

    name = "Inbox Drainage Barrier (WOT-2026-042u)"
    try:
        report = classify_inbox(project_root)
    except OSError as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"inbox-drainage no pudo leer el destino: {exc} (falla cerrado, no verde silencioso)",
            is_blocking=True,
        )

    strays = report.get("strays", [])
    if strays:
        canon_rel = CANONICAL_INBOX_REL
        detalle = "; ".join(
            f"{s['path']} -> debe vivir en {canon_rel / s['basename']}"
            for s in strays[:8]
        )
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(strays)} ficha(s) `*.tickets.md` FUERA del buzon canonico: {detalle}. "
                f"Reconciliar con: python scripts/check_inbox_drainage.py "
                f"--project-root '{project_root}' --move-strays (atomico, no pisa colisiones). "
                "Por que importa: una ficha fuera del canonico no la ve ningun drenaje "
                "(la clase de fallo que acumulo 16 sobres perdidos)."
            ),
            is_blocking=True,
        )

    # WOT-2026-042u (nit MANAGER_REVIEW L700): `dir_links` viajaba en el report y
    # el conector lo DESCARTABA -- la enmienda BA10 ("nombrar, no seguir": un
    # dir-symlink puede esconder una ficha que followlinks=False no recorre) solo
    # se cumplia en la CLI manual (`check_inbox_drainage.py:371-376`), y este
    # conector es el UNICO camino auto-ejecutable. Un escondite anunciado solo en
    # la via manual es la misma clase de fallo que el ticket cierra, un nivel mas
    # arriba: se nombra en AMBAS ramas no-bloqueantes o no se nombra en la que
    # corre sola. Sigue siendo WARN y NUNCA gate: no se sigue el enlace (ciclos), y
    # convertirlo en bloqueante castigaria una topologia legitima del destino.
    dir_links = report.get("dir_links", [])
    dl_nota = ""
    if dir_links:
        dl_detalle = "; ".join(
            f"{dl['path']} :: {dl['motivo']}" for dl in dir_links[:4]
        )
        dl_nota = (
            f" | WARN {len(dir_links)} dir-symlink(s) NO recorrido(s) "
            f"(posible escondite de fichas): {dl_detalle}. Reconcilia: sustituye el "
            "enlace por archivos reales (o mueve lo que esconda al canonico)."
        )

    # WOT-2026-068n: depositos con forma de ficha SIN sufijo `.tickets.md` en el
    # canonico. Misma doctrina que dir_links (BA10): se nombra en AMBAS ramas
    # no-bloqueantes o no se nombra en la que corre sola. WARN, jamas gate (D4:
    # deuda preexistente en destinos reales no secuestra el push).
    ficha_shaped = report.get("ficha_shaped_support", [])
    fs_nota = ""
    if ficha_shaped:
        fs_detalle = "; ".join(
            f"{fs['path']} -> renombrar a {fs['renombrar_a']}"
            for fs in ficha_shaped[:4]
        )
        fs_nota = (
            f" | WARN {len(ficha_shaped)} deposito(s) con forma de ficha SIN sufijo "
            f"`.tickets.md` en el canonico (el glob del Bloque 8.bis no los ve): "
            f"{fs_detalle}. Renombra, fusiona o declara nota con motivo (WOT-2026-068n)."
        )

    pending = report.get("pending_count", 0)
    if pending:
        oldest = report["pending"][0]
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"WARN census inbox: {pending} fichas pendientes de fusion "
                f"(mas antigua: {oldest['name']} -- {oldest['age_days']} dias). Fusion = "
                "Bloque 8.bis + `check_inbox_drainage.py --mark-drained` (mismo guard). "
                "No bloquea: registrar no puede bloquear el cierre que lo permite."
                + dl_nota
                + fs_nota
            ),
            is_blocking=False,
        )

    return CheckResult(
        name=name,
        passed=not dir_links and not ficha_shaped,
        output=(
            "inbox canonico sin fichas pendientes; sin estrays "
            "(SKIP nombrado si estaba vacio)" + dl_nota + fs_nota
        ),
        is_blocking=False,
    )


def run_unblock_trace_check(project_root: Path) -> CheckResult:
    """Run the Git-derived unblock-trace barrier during session closeout.

    Before: ``project_root`` identifies the active destination while the
    verifier itself belongs to the motor checkout.
    During: import the verifier statically for guard-wiring discovery and run
    its standalone CLI against the motor's closeout range.
    After: return the verifier's real exit code as a blocking CheckResult.

    WOT-2026-231q: before, a ``project_root`` that was neither the motor
    itself nor a destino with a resolvable motor link fell through to
    ``_MOTOR_ROOT`` silently, auditing the running process's own motor
    instead of failing explicitly. Now that case returns a named,
    non-blocking SKIP without ever touching ``_MOTOR_ROOT`` or invoking the
    verifier's subprocess. A broken link (``resolve_motor_root`` raising) is
    treated the same as an unresolved link (``None``).
    """
    name = "Unblock Trace (WOT-2026-231d)"
    try:
        from scripts import check_unblock_trace
    except ImportError:
        import check_unblock_trace  # type: ignore[no-redef]

    is_motor = project_root.resolve() == _MOTOR_ROOT.resolve()
    motor_root: Path | None = _MOTOR_ROOT if is_motor else None
    skip_reason: str | None = None
    if motor_root is None:
        try:
            from runtime.motor_link import resolve_motor_root
        except ImportError:
            resolve_motor_root = None  # type: ignore[assignment]
        if resolve_motor_root is not None:
            try:
                resolved = resolve_motor_root(project_root)
            except Exception as exc:
                resolved = None
                skip_reason = f"link a motor roto ({exc})"
            if (
                resolved is not None
                and (resolved / "scripts" / "check_unblock_trace.py").exists()
            ):
                motor_root = resolved

    if motor_root is None:
        if skip_reason is None:
            skip_reason = (
                "no es checkout del motor ni destino con link resoluble al motor"
            )
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: {project_root} {skip_reason}; no aplica Unblock Trace "
                "(WOT-2026-231q)"
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )

    return run_subprocess_check(
        cmd=[
            sys.executable,
            str(Path(check_unblock_trace.__file__).resolve()),
            "--motor-root",
            str(motor_root),
            "--range",
            "origin/main..HEAD",
        ],
        name=name,
        project_root=project_root,
    )


def run_last_run_untracked_check(project_root: Path) -> CheckResult:
    """WOT-2026-073c: reject tracked pytest-safe runtime state.

    Before: ``project_root`` identifies the repository whose index is being
    closed, including an external destination repository.
    During: invoke ``check_last_run_untracked.py`` and preserve its Git-based
    measurement without inspecting the runtime file on disk.
    After: return a blocking CheckResult so a tracked last-run stamp fails
    closeout and an untracked or absent stamp passes this specific guard.

    CO-247, WOT-2026-073c s.12 (L-233-04): a caller using a temporary non-Git
    root receives an explicit non-blocking SKIP. A real Git measurement error
    remains blocking; this compatibility path exists because prepush unit seams
    intentionally use non-repository temp paths.
    """
    try:
        from scripts import check_last_run_untracked
    except ImportError:
        import check_last_run_untracked  # type: ignore[no-redef]

    result = run_subprocess_check(
        cmd=[
            sys.executable,
            str(Path(check_last_run_untracked.__file__).resolve()),
            "--project-root",
            str(project_root),
        ],
        name="Last-run untracked guard (WOT-2026-073c)",
        project_root=project_root,
    )
    result_detail = result.output.lower()
    if not result.passed and (
        "not a git repository" in result_detail
        or "no es un repositorio git" in result_detail
    ):
        return CheckResult(
            name=result.name,
            passed=True,
            output=(
                f"SKIP: {project_root} no es un repositorio git, nada que auditar "
                "(last-run untracked guard WOT-2026-073c)"
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    return result


def run_backlog_admission_check(project_root: Path) -> CheckResult:
    """WOT-2026-054m: puerta de admision anti-duplicado (PASO 0 cableado).

    Por que AQUI. El PASO 0 de `finding_triage_protocol.md` exige recibo de
    barrido para cualquier alta de ficha o leccion, y su estatus declarado era
    "NORMA, no barrera... Cablearlo es WOT-2026-054m". El closeout es el camino
    que corre solo Y conoce el `project_root` cuyo repo trackea las superficies
    del backlog (medido: `backlog.md` y `_archive/backlog_done.md` tracked).
    El import es ESTATICO para que `check_guard_wiring` alcance este call-site
    y cuente el guard como CABLEADO (precedente: `run_flight_plan_collision_check`).
    Retirar esta invocacion deja el guard UNWIRED -> lo caza check_guard_wiring.

    Que verifica: altas de ids NUEVOS (filas anadidas en el diff del rango
    `merge-base(origin/main, HEAD)..HEAD` que no estaban en la UNION cola viva
    + archive de la revision PADRE) con recibo de barrido CONTRASTADO (N
    entradas, corpus_sha, algoritmo+umbral, vecinos, propuesta). Solo
    veredictos mecanicos: SIN_RECIBO / RECIBO_INCOHERENTE / ALTA_CONCURRENTE
    fallan; RECIBO_COHERENTE pasa. Las etiquetas semanticas son PROPUESTA del
    recibo; la resolucion es humana.

    NACE BLOQUEANTE y sin baseline: el rango no-pushado del destino media 0
    commits al cablear (sin deuda que amnistiar) y sin este gate ninguna alta
    fue JAMAS contrastada -- no hay falso-rojo heredado posible (mismo patron
    que `run_landed_evidence_shape_check`). SKIP NOMBRADO si no hay backlog o
    el rango no resuelve (nunca un verde mudo); una medicion rota en un rango
    resoluble bloquea nombrado (fail-closed, nunca verde).

    Before: `project_root` es el repo del backlog (destino en esta topologia).
    During: delega en `check_backlog_admission._audit_closeout` (read-only).
        WOT-2026-089q (hacia adelante, no retroactivo): lee opcionalmente
        `BACKLOG_ADMISSION_RECIBO_FILES` (rutas de recibo JSON externos,
        separadas por `;`) y las inyecta como `extra_recibos`. Antes de este
        cambio, el guard era fail-closed SIN via de escape alcanzable desde
        `--session-close` real -- las 2 vias documentadas en el CLI
        (`--recibo-file`, `--grandfather-cutoff-sha`) solo llegaban por
        invocacion manual con `--base`/`--head`, nunca por este call-site
        (medido 2 veces: sesion 2026-09-26 y 2026-10-02). Variable VACIA por
        defecto = comportamiento identico al de antes del cambio.

        MODELO DE AMENAZA DECLARADO (hallazgo convergente de bucle adversarial,
        3/3 lentes: Codex, nvidia_deepseek, tokenharbor_qwen, 2026-10-02): el
        recibo cargado desde `BACKLOG_ADMISSION_RECIBO_FILES` NO esta firmado
        ni autenticado -- `_load_recibo_file` solo valida FORMA (JSON valido,
        dict) y `_veredicto_con_recibo` valida COHERENCIA (el corpus_sha se
        re-deriva contra el estado REAL del backlog en la revision padre del
        commit auditado, y el candidato_contenido_sha contra la fila REAL
        anadida). Esto hace que un recibo fabricado SIN re-derivar esos dos
        hashes desde el arbol git real sea detectado como RECIBO_INCOHERENTE
        (probado: medido en esta misma sesion, ver tests de mutation-verify).
        Lo que NO protege: quien controle el entorno del proceso Y tenga
        acceso de escritura al arbol en el momento exacto de la auditoria
        podria, en teoria, fabricar un recibo que SI re-derive correctamente
        -- este guard es disciplina operativa para un operador de confianza
        (mismo nivel de confianza que ya tiene quien ejecuta `--session-close`
        localmente), NUNCA un control de seguridad contra un actor con
        capacidad de modificar el repo y el entorno a la vez. Si este guard
        necesita convertirse en control de seguridad real (recibo firmado,
        atado criptograficamente al commit), es cambio de alcance mayor,
        fuera de esta correccion -- fichar como ticket nuevo si se necesita.
    After: CheckResult passed=True si 0 altas o todas con recibo coherente;
        passed=False (bloqueante) con el veredicto por alta si no.
    """
    try:
        from scripts.check_backlog_admission import _audit_closeout, _load_recibo_file
    except ImportError:
        from check_backlog_admission import (  # type: ignore[no-redef]
            _audit_closeout,
            _load_recibo_file,
        )

    name = "Backlog Admission Guard (WOT-2026-054m)"
    backlog = project_root / ".agent" / "collaboration" / "backlog.md"
    if not backlog.exists():
        return CheckResult(
            name=name,
            passed=True,
            output=f"No backlog.md at {backlog} (skipped)",
            is_blocking=True,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )
    try:
        extra_recibos: list[dict] = []
        recibo_paths_env = os.environ.get("BACKLOG_ADMISSION_RECIBO_FILES", "").strip()
        if recibo_paths_env:
            for raw_path in recibo_paths_env.split(";"):
                raw_path = raw_path.strip()
                if not raw_path:
                    continue
                extra_recibos.extend(
                    r for r in _load_recibo_file(Path(raw_path)) if isinstance(r, dict)
                )
        code, lines, skipped, _findings = _audit_closeout(
            project_root, extra_recibos=extra_recibos or None
        )
    except Exception as exc:  # fail-closed: una medicion rota no es un verde
        return CheckResult(
            name=name,
            passed=False,
            output=f"medicion fallida ({exc}): fail-closed, no se inventa verde",
            is_blocking=True,
        )
    if skipped:
        return CheckResult(
            name=name,
            passed=True,
            output="\n".join(lines),
            is_blocking=True,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    return CheckResult(
        name=name,
        passed=code == 0,
        output="\n".join(lines),
        is_blocking=True,
    )


# --------------------------------------------------------------------------
# WOT-2026-056d: paridad de commits hermanos (mitad motor + mitad destino)
# --------------------------------------------------------------------------

# CONVENCION DECLARADA (prohibicion del contrato: "NO inventar trailer sin
# declarar su convencion"). La convencion vive AQUI, junto al unico
# consumidor:
#   * Un commit que es UNA MITAD de un par atomico motor+destino declara la
#     otra mitad con un trailer de mensaje, una linea por hermano:
#         Sibling-Commit: <sha> [motor|destino]
#     - `<sha>`: 7-40 hex, completo o abreviado (se resuelve a full sha).
#     - La etiqueta de repo es OPCIONAL e INFORMATIVA; la resolucion es por
#       contenido (_sibling_home: la raiz candidata que tiene el objeto).
#   * La arista es NO-DIRECTIVA: puede declararla cualquiera de las dos
#       mitades. En la practica la declara la que se comitea SEGUNDA, porque
#       solo entonces conoce el sha de la primera (prohibido `--amend`).
#   * Simetria obligatoria: ambas mitades del mismo par quedan ligadas por
#       UNA arista (no hace falta declarar en los dos sentidos).
_SIBLING_TRAILER_KEY = "Sibling-Commit:"
_SIBLING_REPO_LABELS = {"motor", "destino", "repo_motor", "repo_destino"}
_SIBLING_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
# Ventana de escaneo por raiz (commits recientes desde HEAD). LIMITE
# DECLARADO: una declaracion mas vieja que la ventana deja de auditarse;
# para entonces se asume el par resuelto (publicado o abandonado). Re-derive
# el numero leyendo esta constante, no desde un relato.
_SIBLING_SCAN_WINDOW = 500


def _sibling_candidate_roots(
    project_root: Path, motor_root: Path | None = None
) -> list[Path]:
    """Raices git auditables del par motor+destino (dedup, orden: project_root primero).

    Before: project_root cualquier Path; motor_root opcional (los tests lo pasan
        explicito; en produccion se resuelve por link).
    During: resuelve el motor via `runtime.motor_link.resolve_motor_root`
        (mismo patron que `run_backlog_live_landed_check`) con fallback
        `_MOTOR_ROOT`. Solo entran raices con `.git` (directorio O fichero de
        worktree). Sin escrituras.
    After: lista de 0..2 raices. 0 = nada que auditar; 1 = topologia
        mono-repo visible -> las aristas colgantes NO son hallazgo, son
        no-comprobables (doctrina "None es desconocido, no invalido").
    """
    candidates: list[Path] = [project_root]
    if motor_root is not None:
        candidates.append(motor_root)
    else:
        try:
            from runtime.motor_link import resolve_motor_root

            resolved = resolve_motor_root(project_root)
            if resolved is not None:
                candidates.append(resolved)
        except ImportError:
            pass
        candidates.append(_MOTOR_ROOT)
    roots: list[Path] = []
    for cand in candidates:
        try:
            p = Path(cand).resolve()
        except OSError:
            continue
        if (p / ".git").exists() and p not in roots:
            roots.append(p)
    return roots


def _parse_sibling_trailers(message: str) -> tuple[list[str], list[str]]:
    """Extrae los shas declarados en trailers `Sibling-Commit:` de un mensaje.

    Before: `message` es el cuerpo crudo (`%B`) de un commit.
    During: una trailer-line es una linea cuyo contenido tras strip() EMPIEZA
        por `Sibling-Commit:`; tras la clave va exactamente 1 token sha
        (7-40 hex) o 2 (sha + etiqueta en _SIBLING_REPO_LABELS, case-
        insensitive). Cualquier otra forma es MALFORMADA. Sin I/O.
    After: (shas_aceptados, lineas_malformadas). Un mensaje sin trailers
        devuelve ([], []) -- es el control negativo del DoD (ticket de un
        solo repo no dispara el check).
    """
    shas: list[str] = []
    malformed: list[str] = []
    for line in message.splitlines():
        stripped = line.strip()
        if not stripped.startswith(_SIBLING_TRAILER_KEY):
            continue
        tokens = stripped[len(_SIBLING_TRAILER_KEY) :].split()
        if not tokens or not _SIBLING_SHA_RE.match(tokens[0]):
            malformed.append(stripped)
            continue
        if len(tokens) == 2:
            if tokens[1].lower() not in _SIBLING_REPO_LABELS:
                malformed.append(stripped)
                continue
        elif len(tokens) > 2:
            malformed.append(stripped)
            continue
        shas.append(tokens[0])
    return shas, malformed


def _sibling_git_probe(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Sonda git read-only del bloque de paridad; None = fallo de infraestructura.

    Before: `args` son los argumentos posteriores a `git` (siempre subcomandos
        de lectura de este modulo).
    During: un subprocess.run sin shell, timeout unico, texto utf-8.
    After: el CompletedProcess, o None si git no arranco o peto (timeout). El
        llamante decide entre "no existe" y "desconocido" -- nunca se colapsan
        aqui (doctrina `_unresolvable_target_shas`).
    """
    try:
        return subprocess.run(
            ["git", *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _sibling_home(sha: str, roots: list[Path]) -> tuple[Path, str] | None:
    """(raiz, full_sha) del commit `sha` en la primera raiz que lo contiene.

    Before: sha token hexadecimal; roots las raices candidatas.
    During: un `git rev-parse --verify --quiet` read-only por raiz.
    After: None si NINGUNA raiz lo tiene (o git fallo: infraestructura,
        doctrina `_unresolvable_target_shas` -- aqui se colapsa a
        no-resoluble y el llamante decide hallazgo vs no-comprobable).
    """
    for root in roots:
        probe = _sibling_git_probe(
            ["-C", str(root), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"]
        )
        if probe is not None and probe.returncode == 0:
            full = probe.stdout.strip().lower()
            if full:
                return root, full
    return None


def _sibling_publication_state(root: Path, full_sha: str) -> str | None:
    """'PUBLISHED' | 'UNPUBLISHED' | None(desconocido) para un commit ya resuelto.

    Before: `full_sha` es un sha existente en `root` (resuelto por
        _sibling_home).
    During: un `git branch -r --contains` read-only: "publicado" = alcanzable
        desde ALGUN remote-tracking ref de su propia raiz (misma semantica de
        landing que `check_backlog_commits_landed`, que audita `origin/main`).
        Una raiz sin remotes da stdout vacio rc=0 -> UNPUBLISHED, correcto.
    After: None solo ante fallo de infraestructura (rc!=0 o sonda sin recibo):
        desconocido, nunca un veredicto inventado.
    """
    probe = _sibling_git_probe(
        ["-C", str(root), "branch", "-r", "--contains", full_sha]
    )
    if probe is None or probe.returncode != 0:
        return None
    return "PUBLISHED" if probe.stdout.strip() else "UNPUBLISHED"


def _sibling_declarations(
    roots: list[Path],
) -> tuple[list[tuple[Path, str, str]], list[tuple[Path, str, str]], bool]:
    """Escanea las raices y recoge (declaraciones, malformados, scan_incompleto).

    Aisla el bucle de escaneo fuera de `run_sibling_commit_parity_check` para
    que el gate no se escape del tope de ciclomatica (precedente:
    `_loop_accreditation_failures`).

    Before: roots las raices candidatas del par.
    During: por raiz, un `git log -n {_SIBLING_SCAN_WINDOW} --fixed-strings
        --grep` read-only y un `git log -1 --format=%B` por commit declarado.
        Sin escrituras.
    After: declaraciones (raiz, full-sha del declarante, token hermano) y
        malformados (raiz, sha, linea), ambos en orden de escaneo;
        scan_incomplete True si alguna sonda de historico fallo (desconocido,
        no invalido).
    """
    declarations: list[tuple[Path, str, str]] = []
    malformed: list[tuple[Path, str, str]] = []
    scan_incomplete = False
    for root in roots:
        listing = _sibling_git_probe(
            [
                "-C",
                str(root),
                "log",
                "-n",
                str(_SIBLING_SCAN_WINDOW),
                "--fixed-strings",
                f"--grep={_SIBLING_TRAILER_KEY}",
                "--format=%H",
            ]
        )
        if listing is None or listing.returncode != 0:
            scan_incomplete = True
            continue
        for sha in listing.stdout.split():
            body = _sibling_git_probe(
                ["-C", str(root), "log", "-1", "--format=%B", sha]
            )
            if body is None or body.returncode != 0:
                scan_incomplete = True
                continue
            shas, bad_lines = _parse_sibling_trailers(body.stdout)
            malformed.extend((root, sha, bad_line) for bad_line in bad_lines)
            declarations.extend((root, sha, sib_token) for sib_token in shas)
    return declarations, malformed, scan_incomplete


def _audit_sibling_pairs(
    roots: list[Path],
    declarations: list[tuple[Path, str, str]],
) -> tuple[list[str], list[str], set[tuple[str, str]]]:
    """Veredictos por arista: (failures, no-comprobables, pares auditados).

    Before: declarations tal como las devuelve `_sibling_declarations`.
    During: resolucion por contenido (`_sibling_home`), dedup por par (una
        arista declarada en ambas mitades se audita una vez) y comparacion de
        estados de publicacion (`_sibling_publication_state`). Read-only.
    After: `failures` contiene PAR MEDIO PUBLICADO con ambos shas citados, y
        declaracion COLGANTE solo cuando hay 2+ raices visibles (con una sola
        la arista es no-comprobable, no invalida). Sin escrituras.
    """
    failures: list[str] = []
    unverifiable: list[str] = []
    audited_pairs: set[tuple[str, str]] = set()
    for decl_root, decl_sha, sib_token in declarations:
        home = _sibling_home(sib_token, roots)
        if home is None:
            if len(roots) >= 2:
                failures.append(
                    f"declaracion COLGANTE: {decl_sha[:9]}@{decl_root.name} "
                    f"declara hermano '{sib_token}' que no resuelve a commit "
                    "de NINGUNA raiz del par (motor ni destino)"
                )
            else:
                unverifiable.append(
                    f"{decl_sha[:9]} declara hermano '{sib_token}' no visible: "
                    "solo 1 raiz resoluble, no hay topologia de dos repos que "
                    "auditar"
                )
            continue
        sib_root, sib_full = home
        if sib_full == decl_sha:
            failures.append(
                f"auto-declaracion: {decl_sha[:9]}@{decl_root.name} se declara "
                "a si mismo como hermano (el par exige DOS commits distintos)"
            )
            continue
        pair_key = tuple(sorted((decl_sha, sib_full)))
        if pair_key in audited_pairs:
            continue
        audited_pairs.add(pair_key)
        pub_decl = _sibling_publication_state(decl_root, decl_sha)
        pub_sib = _sibling_publication_state(sib_root, sib_full)
        if pub_decl is None or pub_sib is None:
            unverifiable.append(
                f"par {decl_sha[:9]} <-> {sib_full[:9]}: estado de publicacion "
                "desconocido (sonda git fallo); no se verdicta"
            )
            continue
        if pub_decl == pub_sib:
            continue
        if pub_decl == "PUBLISHED":
            pub_half = (decl_sha, decl_root)
            miss_half = (sib_full, sib_root)
        else:
            pub_half = (sib_full, sib_root)
            miss_half = (decl_sha, decl_root)
        failures.append(
            f"PAR MEDIO PUBLICADO: {pub_half[0][:9]}@{pub_half[1]} esta "
            f"PUBLISHED y su HERMANO {miss_half[0][:9]}@{miss_half[1]} esta "
            "UNPUBLISHED. El ticket del par atomico no cierra hasta "
            "publicar (o retirar) la otra mitad."
        )
    return failures, unverifiable, audited_pairs


def run_sibling_commit_parity_check(
    project_root: Path, motor_root: Path | None = None
) -> CheckResult:
    """WOT-2026-056d: si una mitad del par motor+destino esta publicada, la otra tambien.

    El fallo que cierra (medido en WOT-2026-054p, par f953519 motor + 9a0db6a
    destino): un ticket `mixed` produce DOS commits en DOS repos con remotos
    distintos y NADA declara el par de forma legible por maquina -- ni el
    mensaje, ni un gate. Publicar solo una mitad es trivial y dejaba
    `check_backlog_commits_landed` en ROJO (35 errores de landing). Este check
    no puede hacer un push atomico real entre remotos distintos (prohibicion
    del contrato); lo que hace es DETECTAR y FRENAR el cierre con la mitad
    ausente citada por su sha.

    La convencion de declaracion (`Sibling-Commit: <sha> [motor|destino]`,
    arista no-directiva, la declara la mitad comiteada segunda) esta fijada
    arriba, junto a las constantes. Un ticket de UN solo repo no declara nada
    y el check SKIPEA nombrado: control negativo del DoD.

    Before: project_root resoluble; motor_root opcional (en tests explicito;
        en produccion por link). Raices candidatas: las git visibles del par.
    During: escaneo delegando en `_sibling_declarations` (leer trailers) y el
        veredicto en `_audit_sibling_pairs` (estados de publicacion por par).
        Todo read-only, sin red.
    After:
        - FAIL BLOQUEANTE (is_blocking=True) si una mitad esta PUBLISHED y su
          hermano UNPUBLISHED, si una declaracion cuelga (el sha no resuelve
          en NINGUNA raiz habiendo 2 raices visibles) o si un trailer esta
          malformado. Cita siempre el sha del hermano.
        - SKIP nombrado (skipped=True) si no hay declaraciones, si el git es
          ilegible (desconocido != invalido) o si con UNA sola raiz visible
          quedan aristas no-comprobables.
        - PASS ejecutado si todos los pares declarados estan simetricos
          (ambos publicados o ambos sin publicar).
    """
    name = "Sibling-Commit Parity (WOT-2026-056d)"
    roots = _sibling_candidate_roots(project_root, motor_root)
    if not roots:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: ninguna raiz git resoluble desde {project_root} "
                "(ni project_root con .git ni motor enlazado)."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )

    declarations, malformed, scan_incomplete = _sibling_declarations(roots)
    if not declarations and not malformed:
        if scan_incomplete:
            return CheckResult(
                name=name,
                passed=True,
                output=(
                    "SKIP: git history no legible en alguna raiz candidata; "
                    "desconocido != valido (no se inventa un verde de paridad)."
                ),
                is_blocking=False,
                skipped=True,
                skip_cause="NO_MEDIDO",
            )
        return CheckResult(
            name=name,
            passed=True,
            output=(
                f"SKIP: ningun commit de la ventana ({_SIBLING_SCAN_WINDOW} por "
                f"raiz, {len(roots)} raiz(es)) declara "
                f"`{_SIBLING_TRAILER_KEY} <sha> [motor|destino]` "
                "(ticket de un solo repo, o par aun no declarado)."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="SIN_MATERIA",
        )

    failures, unverifiable, audited_pairs = _audit_sibling_pairs(roots, declarations)
    for m_root, m_sha, m_line in malformed:
        failures.append(
            f"trailer MALFORMADO en {m_sha[:9]}@{m_root.name}: "
            f"'{m_line}' -- la convencion es "
            f"`{_SIBLING_TRAILER_KEY} <sha 7-40 hex> [motor|destino]`"
        )

    if failures:
        return CheckResult(
            name=name,
            passed=False,
            output=(
                f"{len(failures)} hallazgo(s) de paridad de hermanos "
                f"({len(audited_pairs)} par(es) auditado(s)):\n"
                + "\n".join(f"  - {f}" for f in failures)
                + "\nEsto ABORTA el cierre (fail-closed, WOT-2026-056d): "
                "un push parcial motor/destino es exactamente el fallo que "
                "el par atomico debe impedir."
            ),
            is_blocking=True,
        )
    if unverifiable or scan_incomplete:
        return CheckResult(
            name=name,
            passed=True,
            output=(
                "SKIP parcial: "
                + "; ".join(unverifiable)
                + (
                    "; scan de historico incompleto (git no legible)"
                    if scan_incomplete
                    else ""
                )
                + " -- no-comprobable != paridad verificada."
            ),
            is_blocking=False,
            skipped=True,
            skip_cause="NO_MEDIDO",
        )
    return CheckResult(
        name=name,
        passed=True,
        output=(
            f"{len(audited_pairs)} par(es) hermano(s) con publicacion simetrica "
            "(ambas mitades publicadas o ambas sin publicar)."
        ),
    )


def run_pilares_views_fresh_check(project_root: Path) -> CheckResult:  # noqa: C901
    """WOT-2026-219b: comprueba frescura de vistas derivadas de vuelo_pilares.md.

    WOT-2026-231q: antes, un project_root sin vuelo_pilares.md propio caia
    silenciosamente a auditar _MOTOR_ROOT aunque no fuera ni el motor ni un
    destino con link resoluble al motor. Ahora, sin vuelo_pilares.md local,
    sin ser el motor y sin link resoluble (None o excepcion = link roto,
    mismo trato), el gate devuelve un SKIP nombrado (is_blocking=False) sin
    tocar _MOTOR_ROOT. Si el link SI resuelve un motor, se audita ESE motor
    y se deja que verify_views_fresh falle o pase con su propio criterio,
    aunque a ese motor resuelto le falte vuelo_pilares.md.
    """
    name = "Pilares Views Freshness Check"
    try:
        from scripts.flight.check_pilares_views_fresh import verify_views_fresh
    except ImportError:
        try:
            from flight.check_pilares_views_fresh import (
                verify_views_fresh,  # type: ignore[no-redef]
            )
        except ImportError as exc:
            return CheckResult(
                name=name,
                passed=False,
                output=f"Error importando check_pilares_views_fresh: {exc}",
                is_blocking=True,
            )

    try:
        is_motor = project_root.resolve() == _MOTOR_ROOT.resolve()
        has_local_pilares = (
            project_root / ".agent" / "rules" / "common" / "vuelo_pilares.md"
        ).exists()
        target_root: Path | None = None
        skip_reason: str | None = None
        if is_motor or has_local_pilares:
            target_root = project_root
        else:
            try:
                from runtime.motor_link import resolve_motor_root
            except ImportError:
                resolve_motor_root = None  # type: ignore[assignment]
            if resolve_motor_root is not None:
                try:
                    resolved_motor = resolve_motor_root(project_root)
                except Exception as exc:
                    resolved_motor = None
                    skip_reason = f"link a motor roto ({exc})"
                if resolved_motor is not None:
                    target_root = resolved_motor

        if target_root is None:
            if skip_reason is None:
                skip_reason = (
                    "sin vuelo_pilares.md propio, no es el motor y no "
                    "resuelve link a motor"
                )
            return CheckResult(
                name=name,
                passed=True,
                output=(
                    f"SKIP: {project_root} {skip_reason}; no aplica "
                    f"{name} (WOT-2026-231q)"
                ),
                is_blocking=False,
                skipped=True,
                skip_cause="NO_MEDIDO",
            )

        is_fresh = verify_views_fresh(project_root=target_root)
        if not is_fresh:
            return CheckResult(
                name=name,
                passed=False,
                output=(
                    "FAIL: vistas de pilares desactualizadas o ausentes respecto al canon. "
                    "Ejecuta `python scripts/flight/check_pilares_views_fresh.py --generate` para regenerarlas."
                ),
                is_blocking=True,
            )
        return CheckResult(
            name=name,
            passed=True,
            output="OK: vistas e indices de pilares estan frescos.",
            is_blocking=True,
        )
    except Exception as exc:
        return CheckResult(
            name=name,
            passed=False,
            output=f"Error ejecutando check_pilares_views_fresh: {exc}",
            is_blocking=True,
        )


def run_preflight_check(
    project_root: Path | None = None,
    expected_artifacts: list[str] | None = None,
    closeout_mode: bool = False,
    skip_gates: bool = False,
) -> int:
    """Ejecuta todos los checks de preflight de entrega.

    WOT-2026-014a: the optional expected_artifacts param is forwarded to
    run_delivery_hygiene_check so the closeout pre-push gate can forgive known
    runtime artifacts. Default None preserves current behavior (no forgiveness).

    WOT-2026-015g: closeout_mode=True adds run_backlog_contract_check as a
    blocking gate so --session-close fails if the live backlog still holds
    terminal tickets. Default False preserves the general pre-push behavior
    (the live-queue contract is only enforced at session close).

    Args:
        project_root: Raiz del proyecto. Si None, usa el directorio actual.
        expected_artifacts: Optional allowlist forwarded to check_git_tree_clean.
            Default None preserves current behavior (any dirty file fails).
        closeout_mode: When True, enforce the live backlog contract as a blocking
            gate (session-close only). Default False leaves it off.
        skip_gates: WOT-2026-020i. When True, the checks STILL RUN and their
            results are printed, but a blocking failure no longer forces exit 1:
            the operator explicitly chose to close over pre-existing debt
            (--session-close --skip-gates --force). Default False preserves the
            blocking behavior. Never silences the report -- only its verdict.

    Returns:
        Exit code: 0 si todos los checks bloqueantes pasan, 1 si alguno falla
        (o siempre 0 con skip_gates, que degrada el veredicto a no-bloqueante).
    """
    _configure_stdio()

    if project_root is None:
        project_root = Path.cwd()

    results: list[CheckResult] = []

    # Secuencia fija de checks bloqueantes
    # 1. Delivery Hygiene Check
    results.append(run_delivery_hygiene_check(project_root, expected_artifacts))

    # 2. Ruff Check
    results.append(run_ruff_check(project_root))

    # 3. Ruff Format Check
    results.append(run_ruff_format_check(project_root))

    # 4. Agent Controller Validate
    results.append(run_agent_controller_validate(project_root))

    # 5. Git Status Check
    results.append(run_git_status_check(project_root))

    # 5-bis. Arranque Budget Check (WOT-2026-103b; WARN, corre en TODO push,
    # no solo en cierre -- is_blocking=False siempre, skip sin coste en
    # destinos sin scripts/check_arranque_budget.py)
    results.append(run_arranque_budget_check(project_root))

    # 5-bis-b. Suite Regression Check (WOT-2026-062f; WARN, corre en TODO push,
    # no solo en cierre; ausente/ilegible/limpio es silencioso y nunca bloquea).
    results.append(run_suite_regression_check(project_root))

    # 5-ter. Hook Delivery Check (diseno v6, 2026-10-23; WARN, Claude-only):
    # la memoria del hook SessionStart LLEGA al modelo, medido en el lado del
    # consumidor (transcripts). SKIP sin coste si no hay transcripts.
    results.append(run_hook_delivery_check(project_root))

    # 5-cuatro. Settings Canonical Drift Check (WOT-2026-166b; gate del proyecto
    # y censo de flota informativo, corre en TODO push).
    results.append(run_settings_canonical_drift_check(project_root))
    # 5-quinquies. Asignaciones derivadas (WOT-2026-229a; bloqueante solo en
    # el motor, WARN visible cuando este preflight audita un destino externo).
    results.append(run_asignaciones_check(project_root))
    # 5-sexies. Pilares Views Freshness Check (WOT-2026-219b; bloqueante)
    results.append(run_pilares_views_fresh_check(project_root))

    # 6. Backlog Contract Check (solo en cierre de sesion; bloqueante)
    if closeout_mode:
        results.append(run_backlog_contract_check(project_root))
        # 6a-ter. DOD Metric Freshness (WOT-2026-070k; WARN, no bloqueante).
        # El guard quedo HUERFANO (owner 034c archivado, cero call-sites en
        # todo el repo) y el SKIP sin root del orphan-check lo mantuvo
        # invisible en cada cierre. Se cablea AQUI en modo informe: el cierre
        # VE las cifras sin ancla temporal; bloquear con 37 violaciones vivas
        # romperia cada cierre y anclarlas es trabajo de higiene con dueno
        # propio, no de este gate.
        results.append(run_dod_metric_freshness_check(project_root))
        # 6a-bis. Ghost Ticket IDs (WOT-2026-053i; no bloqueante). Hueco INVERSO
        # al de arriba: aquel valida las FILAS que existen, este los ids CITADOS
        # en git para los que nunca se escribio fila.
        results.append(run_ghost_ticket_ids_check(project_root))
        # 6b. Contract-Backlog Reconcile (WOT-2026-024e; WARN default, FAIL opt-in)
        results.append(run_contract_reconcile_check(project_root))
        # 6c. Handoff State SHA (WOT-2026-024t s2; WARN default, FAIL opt-in)
        results.append(run_handoff_state_sha_check(project_root))
        # 6c-bis. Handoff Committed (WOT-2026-040t Pieza 1; BLOQUEANTE: un arbol
        # sucio o un stash pendiente en el cierre es siempre defecto vivo)
        results.append(run_handoff_committed_check(project_root))
        # 6d. Destination PII Leak (WOT-2026-020t; WARN default, FAIL opt-in)
        results.append(run_destination_pii_check(project_root))
        # 6e. Closeout Reconciliation (WOT-2026-024w; WARN default, FAIL opt-in)
        results.append(run_closeout_reconciliation_check(project_root))
        # 6e-bis. Landed Evidence Shape (WOT-2026-043t; BLOQUEANTE: a diferencia de
        # 6e no arrastra deuda historica -- el archive real mide 0 filas malformadas,
        # asi que una solo puede entrar con el cierre que se esta empujando)
        results.append(run_landed_evidence_shape_check(project_root))
        # 6e-ter. Backlog Live Landed (WOT-2026-078b; WARN -- direccion
        # complementaria: una fila viva `pending` cuyo commit de cierre YA landeo es
        # un candidato a reconciliar, nunca se archiva sola; JAMAS bloquea el push).
        results.append(run_backlog_live_landed_check(project_root))
        # 6e-quater. State Integrity (WOT-2026-074x; BLOQUEANTE con escape
        # declarado). El recibo hermetico del ticket: con el bus lleno y con el
        # bus VACIADO, `--validate` devuelve lo mismo. Este check persiste un
        # ancla y falla ante mengua/desaparicion NO declarada; las rotaciones
        # legitimas declaran su mengua via `check_state_integrity.py --update
        # --reason`. Import ESTATICO en el run_ -> check_guard_wiring lo cuenta
        # WIRED (patron canonico del modulo). Posicion: DESPUES del par
        # shape->live-landed porque D4 de 078b exige adyacencia estricta entre
        # ambos (test_078b_d4_check_is_wired_immediately_after_landed_evidence_shape).
        results.append(run_state_integrity_check(project_root))
        # 6e-quinquies. Audit Skip Motives (WOT-2026-074x DoD b; BLOQUEANTE).
        # Un skip sin motivo registrado es el falso verde G2 (auditoria que no
        # inspecciono nada, indistinguible de una verde). El sello registra el
        # motivo con `-rs` en pytest.ini; el cierre OBLIGA a declararlos
        # (skip-declarations.json del run sellado). Import ESTATICO en el run_
        # -> check_guard_wiring lo cuenta WIRED.
        results.append(run_audit_skips_check(project_root))
        # 6f. Motor<->Destino Integration (WOT-2026-024w; WARN default, FAIL opt-in)
        results.append(run_motor_destination_integration_check(project_root))
        # 6g. Contract Formation Check (WOT-2026-023m(c); bloqueante en cierre)
        results.append(run_contract_formation_check(project_root))
        # 6h. Workspace Contract Formation Check (WOT-2026-026l parte A; WARN,
        # no bloqueante hasta que 026m limpie la deuda historica del destino)
        results.append(run_workspace_contract_formation_check(project_root))
        # 6i. Batch Run Accounting Check (WOT-2026-025k; GSR-subset, WARN)
        results.append(run_batch_run_accounting_check(project_root))
        # 6i-bis0. Government Rounds Adjudication (WOT-2026-048v; BLOQUEANTE solo en closeout)
        results.append(run_gov_rounds_adjudication_check(project_root))
        # 6i-bis. Seal-Staleness Check (WOT-2026-055c; WARN -- reconcilia
        # recibos start_context_isolation ya en disco, nunca bloquea por si
        # solo; cableado aqui porque este es el unico punto que corre solo Y
        # conoce el reports dir del destino).
        results.append(run_seal_staleness_check(project_root))
        # 6i-ter. Sibling Audit Receipt (WOT-2026-040o; BLOQUEANTE -- convierte
        # en barrera la norma "auditoria hermana ANTES del push": un vuelo
        # TERMINADO del cierre que se empuja sin recibo hermana VERDE, de
        # contexto fresco y contra datos REALES ABORTA el cierre. Import
        # ESTATICO de `resolve_audit_ledger` en el run_ -> check_guard_wiring
        # lo cuenta WIRED (patron canonico del modulo).
        results.append(run_sibling_audit_check(project_root))
        # 6j. Distributable Planning Clean (WOT-2026-024h C4'; bloqueante)
        results.append(run_distributable_planning_check(project_root))
        results.append(run_collaboration_state_clean_check(project_root))
        # 6k. Guard Wiring Orphan Debt (WOT-2026-026v; WARN -- la deuda huerfana
        # de hoy es historica. Va en el cierre y no en pre-commit porque es el
        # unico punto que corre solo Y conoce el destino cuyo backlog decide si
        # un owner sigue vivo.)
        results.append(run_guard_wiring_orphan_check(project_root))
        # 6k-bis2. Backlog Debt Ownership (WOT-2026-068y; BLOQUEANTE para deuda
        # nueva sin dueno o grandfather expirado. Mismo punto que 6k: conoce el
        # destino cuyo backlog decide si una fila/owner sigue viva.)
        results.append(run_backlog_debt_ownership_check(project_root))
        # 6k-bis. Prompt-Wired Invocations (WOT-2026-042m; WARN -- la huella de
        # una instruccion sin invocador automatico en prompts/skills. Es un
        # DETECTOR de la huella, no un gate de cumplimiento.)
        results.append(run_prompt_wired_invocations_check(project_root))
        # 6l. Loop Execution Barrier (WOT-2026-040b; WARN -- el bucle 1->9->2 debe
        # haber corrido de verdad, no degradado, por cada commit de ticket del
        # vuelo. SKIPEA nombrado si el orquestador no declaro commits/targets.)
        results.append(run_loop_execution_check(project_root))
        # 6l-bis. Principal Freshness (WOT-2026-048l; WARN -- AVISA, no ejecuta:
        # aplicar el sync mutaria un checkout que el operador puede estar usando.
        # Va en el cierre porque es el punto que corre solo y resuelve el motor.
        # El script existia y funcionaba desde hacia meses; lo que faltaba era
        # ESTA linea -- sin ella era una norma, no una barrera.)
        results.append(run_principal_freshness_check(project_root))
        # 6l-ter. Agent Write Enforced (WOT-2026-048h; BLOQUEANTE -- `write: false`
        # que no se puede enforcear es DECORATIVO. Cablearlo AQUI es el punto (3)
        # de su DoD:
        # citarlo en un prompt seria una norma, no una barrera.)
        results.append(run_agent_write_enforced_check(project_root))
        # 6m. Flight Plan Collision (WOT-2026-027h; WARN -- el queued/ real ya
        # colisiona antes de la barrera (deuda historica); endurecer a bloqueante
        # en WOT-2026-040r cuando queued/ este limpio. El CHECK en si (exit!=0) es
        # fiel a 'colision SIEMPRE falla, sin allowlist'; el CABLEADO nace WARN.)
        # 6l-quad. Ensemble Profile Catalog (WOT-2026-222a; WARN -- sin captura
        # programada de opencode/kilo models todavia, ver docstring.)
        results.append(run_ensemble_profile_catalog_check(project_root))
        results.append(run_flight_plan_collision_check(project_root))
        # 6m-index. Reconciliacion de INDEX.md contra planes en disco (WOT-2026-042c; WARN).
        results.append(run_flight_plans_index_check(project_root))
        # 6m-bis. Launch Prompt Paths (WOT-2026-067n; WARN -- 2 de 3 prompts vivos
        # ya violan la regla antes de la barrera (deuda medida: 6 hallazgos).
        # Endurecer a bloqueante cuando el censo de R1 llegue a 0.)
        results.append(run_launch_prompt_paths_check(project_root))
        # 6m-cuater. Builder Prompt Obligations (WOT-2026-067z; WARN -- la deuda
        # historica del corpus ya existe (medida 2026-10-11: ~20 de 25 prompts
        # que declaran el cid omiten al menos un verbo de cierre de su canonico)
        # y bloquear el cierre con ella seria falso-rojo heredado. Endurecer a
        # bloqueante cuando el censo del universo vivo llegue a 0. El punto de
        # enganche TEMPRANO (redaccion->lanzamiento) es MANUAL y esta declarado
        # en el docstring del guard: este cableado es el punto de CIERRE.)
        results.append(run_builder_prompt_obligations_check(project_root))
        # 6m-cuinquies. Prompt Line Budget (WOT-2026-090d; BLOQUEANTE --
        # nace sin deuda heredada: ambos prompts canonicos ya cumplen su
        # line_budget en el mismo commit que lo introduce.)
        results.append(run_prompt_line_budget_check(project_root))
        # 6m-ter. Arranques Index (WOT-2026-067m; BLOQUEANTE -- el `_archive/` nace
        # consistente porque `archive_arranques.py` invoca el mismo guard, asi que
        # no hay deuda heredada que degradar a WARN). El indice que hace
        # consultable el historico de arranques/ es BARRERA y no norma
        # (DEC-067L-002): este es el camino que corre solo que lo invoca. Import
        # ESTATICO en el run_ -> check_guard_wiring lo cuenta WIRED (precedente
        # run_flight_plan_collision_check).
        results.append(run_arranques_index_check(project_root))
        # 6m-quater. Operational Artifact Paths (WOT-2026-054g; BLOQUEANTE -- el
        # baseline absorbe la deuda historica medida, asi que no hay falso-rojo
        # heredado que amnistiar; solo falla un rol NUEVO sin resolver).
        results.append(run_operational_artifact_paths_check(project_root))
        # 6m-quinquies. Arranque Material Paths (WOT-2026-055s; BLOQUEANTE -- el
        # censo de la raiz al nacer es 0 ficheros gobernados, sin deuda historica
        # que amnistiar). Cierra el DoD (c): hasta aqui un ARRANQUE_* en la RAIZ
        # y otro en orchestrator_pipeline/arranques/ salian IGUAL por git status
        # (`??` los dos) -- convencion, no barrera. Ambito SOLO raiz (no
        # recursivo); reports/ es Forbidden Surface con su propia allowlist.
        # Import ESTATICO en el run_ -> check_guard_wiring lo cuenta WIRED
        # (precedente run_arranques_index_check / run_operational_artifact_paths_check).
        results.append(run_arranque_material_paths_check(project_root))
        # 6n. DEC Receipt Barrier (WOT-2026-042x; la norma de 042w cableada).
        # Va en closeout y no en pre-commit porque su superficie son los buzones
        # de fichas del DESTINO, que este es el unico camino auto-ejecutable que
        # conoce. Las fichas anteriores a GRANDFATHER_CUTOFF degradan a WARN
        # dentro del propio guard (censo medido: 14/14 sin recibo), asi que el
        # cableado no bloquea la deuda historica.
        results.append(run_dec_receipt_check(project_root))
        # 6n-bis. DEC Receipt Barrier sobre `ticket_contracts.md` (WOT-2026-088g).
        # Hermana NUEVA, insertada INMEDIATAMENTE DESPUES de 6n (nunca la
        # sustituye): un contrato `frozen` del registro de contratos puede citar
        # una DEC inexistente y hasta 088g nada lo detectaba. SKIP nombrado si no
        # hay `ticket_contracts.md`. Import ESTATICO en el run_ -> check_guard_wiring
        # lo cuenta WIRED (patron canonico del modulo).
        results.append(run_dec_receipt_ticket_contracts_check(project_root))
        # 6n-ter. Escalation Receipt Resolution Barrier (WOT-2026-054d). Misma
        # superficie de fichas que 6n, auditando un defecto DISTINTO: un
        # placeholder de raiz citado en el RECIBO REEJECUTABLE sin declarar a
        # que ruta resolvio (dos sesiones lo reprodujeron con veredictos
        # opuestos, ninguna se equivocaba). Fichas anteriores al cutoff del
        # propio guard degradan a WARN, igual que 6n.
        results.append(run_escalation_receipt_resolution_check(project_root))
        # 6o. Inbox Drainage Barrier (WOT-2026-042u). El DoD (b) de la ficha: el
        # drenaje procesa el canonico desde CODIGO y esta cableado a un camino que
        # corre solo. Import estatico en el run_ -> check_guard_wiring lo cuenta
        # WIRED. Las fichas previas en _drained/_archive/backlog_inbox_* son zona
        # terminal explicita; pending sale como WARN census (el contrato del
        # README: registrar nunca debe bloquear el cierre que lo permite).
        results.append(run_inbox_drainage_check(project_root))
        # 6p. Backlog Admission Guard (WOT-2026-054m; BLOQUEANTE). Cablea el
        # PASO 0 de `finding_triage_protocol.md` como barrera: ninguna alta de
        # id nuevo al backlog entra sin recibo de barrido CONTRASTADO (solo
        # veredictos mecanicos; la resolucion semantica sigue siendo humana).
        # Import ESTATICO en el run_ -> check_guard_wiring lo cuenta WIRED
        # (patron canonico del modulo). SKIP nombrado si el rango no resuelve.
        results.append(run_backlog_admission_check(project_root))
        # 6p-bis. Unblock Trace (WOT-2026-231d; BLOQUEANTE): commits that
        # touch guard and gate machinery must carry a Git-derived trace or
        # explicit non-preexisting classification before session closeout.
        results.append(run_unblock_trace_check(project_root))
        # 6q. Sibling-Commit Parity (WOT-2026-056d; BLOQUEANTE). Un ticket cuyo
        # delivery_authority abarca DOS repos produce un par atomico de commits;
        # publicar solo una mitad dejaba el landing en ROJO sin que nada lo
        # detectara. Va en closeout porque este script es gate de CIERRE, no de
        # push (BY-DESIGN WOT-2026-049c, docstring del modulo): el push de la
        # segunda mitad ocurre en el mismo cierre que ejecuta este gate.
        # SKIP nombrado si ningun commit de la ventana declara el trailer.
        results.append(run_sibling_commit_parity_check(project_root))
        # 6r. Last-run untracked guard (WOT-2026-073c; BLOQUEANTE): el sello
        # mutable de pytest-safe nunca debe mover HEAD en un closeout.
        results.append(run_last_run_untracked_check(project_root))

    # 7. Portable Memory Archive Schema (WOT-2026-035b; bloqueante siempre,
    # no solo en closeout_mode: el archive puede corromperse en cualquier push)
    results.append(run_portable_memory_archive_check(project_root))

    # Check informacional (no bloqueante)
    results.append(run_validate_all(project_root))

    # Imprimir reporte
    print("=" * 60)
    print("PREFLIGHT DE ENTREGA - Reporte")
    print("=" * 60)
    print()

    blocking_failed = _print_preflight_report(results)

    _print_preflight_verdict(blocking_failed, skip_gates)

    if skip_gates:
        return 0
    return 0 if not blocking_failed else 1


def _print_preflight_report(results: list[CheckResult]) -> bool:
    """Print one line per check and return whether a blocking check failed.

    Before: `results` es la secuencia de checks ya ejecutados.
    During: imprime una de TRES etiquetas por check, derivada de los CAMPOS
        `passed` e `is_blocking` (nunca de una lista de nombres de checks):
        `passed=True` -> `[OK]`; `passed=False and is_blocking=True` ->
        `[FAIL]`; `passed=False and is_blocking=False` -> `[WARN]`. El
        discriminante es el CAMPO `is_blocking` porque es DINAMICO en al menos
        un gate (`run_handoff_state_sha_check` lo fija con
        `is_blocking=strict`, controlado por `HANDOFF_STATE_SHA_STRICT`): una
        lista fija de nombres "no bloqueantes" daria `[WARN]` a un check que ya
        bloquea el dia que ese toggle se active. Imprime el `output` cuando el
        check FALLA (diagnostico) y tambien cuando PASO SIN EJECUTARSE
        (procedencia del SKIP).
    After: devuelve True si algun check bloqueante fallo. Un `[WARN]` NO
        cambia el veredicto: solo `passed=False and is_blocking=True` marca
        `blocking_failed`. No muta nada.

    Por que un SKIP tiene que imprimirse aunque `passed` sea True: un gate que
    no se ha ejecutado NO es un gate que corrio y paso, y el informe es lo
    unico que lee un humano al cerrar. La condicion original era
    `if not result.passed and result.output`, asi que el SKIP de
    `run_ruff_format_check` -- que sale con `passed=True` y lleva su
    procedencia en `output` -- se presentaba como `[OK] Ruff Format Check` a
    secas. El test de aquel SKIP verificaba el `CheckResult`, no el informe, y
    por eso no lo cazo (bucle L700, lente Codex, 2026-08-02).
    """
    blocking_failed = False

    for result in results:
        if result.passed:
            status = "[OK]"
        elif result.is_blocking:
            status = "[FAIL]"
        else:
            status = "[WARN]"
        blocking_marker = "" if result.is_blocking else " (informacional)"
        print(f"{status} {result.name}{blocking_marker}")

        # Un salto pasa pero NO se ejecuto: su motivo es tan necesario como el
        # diagnostico de un fallo. Se lee del CAMPO, no del texto: la version
        # anterior miraba `output.startswith("SKIP")` y ocultaba los saltos
        # redactados de otra forma, incluidos dos BLOQUEANTES.
        is_skip = result.passed and (
            result.skipped or result.output.strip().startswith("SKIP")
        )
        if is_skip:
            print("      (SKIP: este gate no se ha ejecutado)")
        if result.output and (not result.passed or is_skip):
            # Mostrar solo las primeras lineas del output si hay error
            lines = result.output.strip().split("\n")
            for line in lines[:10]:  # Mostrar max 10 lineas
                print(f"      {line}")
            if len(lines) > 10:
                print(f"      ... y {len(lines) - 10} lineas mas")

        if not result.passed and result.is_blocking:
            blocking_failed = True

        print()

    return blocking_failed


def _print_preflight_verdict(blocking_failed: bool, skip_gates: bool) -> None:
    """Print the closing verdict banner (WOT-2026-020i extracted this to keep
    run_preflight_check under the complexity cap)."""
    print("=" * 60)
    if blocking_failed and skip_gates:
        # The operator asked to skip the gate verdict. Show the failures (never
        # silent) but degrade to non-blocking.
        print("PREFLIGHT CON FALLOS pero --skip-gates activo: cierre NO bloqueado")
        print("  (los fallos de arriba se ignoran por decision explicita del operador)")
    elif blocking_failed:
        print("PREFLIGHT BLOQUEADO: corrija los problemas antes de push")
        print("Ejecute la pasada mutadora manualmente si hace falta:")
        print("  uv run pre-commit run --all-files --hook-stage pre-commit")
        print("Luego vuelva a ejecutar este preflight")
    else:
        print("PREFLIGHT EXITOSO: arbol listo para push")
    print("=" * 60)


def main() -> int:
    """Punto de entrada CLI."""
    _configure_stdio()

    parser = argparse.ArgumentParser(
        description="Pre-push Check - canonical delivery preflight wrapper",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ejemplos:
  python scripts/prepush_check.py
    Ejecuta todos los checks de preflight en el directorio actual

  python scripts/prepush_check.py --project-root /ruta/al/proyecto
    Ejecuta los checks en un directorio especifico

Secuencia de checks (todos bloqueantes excepto validate_all):
  1. Delivery Hygiene Check (hooks mutadores, artefactos, arbol limpio)
  2. Ruff Check via `uv run ruff` (linting de Python)
  3. Ruff Format Check via `uv run ruff` (formato de codigo)
  4. Agent Controller Validate (validacion de tickets)
  5. Git Status Check (arbol sin cambios)
  6. Validate All (skills, informacional)

Si el preflight falla:
  - Ejecute la pasada mutadora manualmente: pre-commit run --hook-stage pre-commit
  - Corrija los errores reportados
  - Vuelva a ejecutar este preflight hasta que todos los checks pasen
""",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Raiz del proyecto (default: directorio actual)",
    )
    parser.add_argument(
        "--closeout-mode",
        action="store_true",
        default=False,
        help=(
            "WOT-2026-014a: pass EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS allowlist to "
            "check_git_tree_clean. Only the closeout path should pass this flag; "
            "the general pre-push gate MUST NOT pass it (default behavior unchanged)."
        ),
    )
    parser.add_argument(
        "--skip-gates",
        action="store_true",
        default=False,
        help=(
            "WOT-2026-020i: run the checks and print the report, but degrade a "
            "blocking failure to non-blocking (exit 0). For an operator who "
            "explicitly chooses to close over pre-existing debt."
        ),
    )

    args = parser.parse_args()

    artifacts: list[str] | None = None
    if args.closeout_mode:
        from scripts.delivery_hygiene_check import EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS

        artifacts = EXPECTED_CLOSEOUT_RUNTIME_ARTIFACTS
    return run_preflight_check(
        project_root=args.project_root,
        expected_artifacts=artifacts,
        closeout_mode=args.closeout_mode,
        skip_gates=args.skip_gates,
    )


if __name__ == "__main__":
    sys.exit(main())
