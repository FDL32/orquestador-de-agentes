#!/usr/bin/env python3
# ruff: noqa: ERA001
"""SessionStart hook: inyecta el indice de memoria al ABRIR sesion.

WOT-2026-057b. Cierra la ultima deuda declarada de WOT-2026-057a.

POR QUE EXISTE
--------------
El prompt de arranque dice que expandir la memoria con `--recall` "NO es
opcional". Por la definicion de este repo eso es una NORMA, no una barrera:
*"Citarlo en un prompt, una skill o este AGENTS.md no es cableado: es una
norma, y una norma depende de que alguien se acuerde"*.

Y las normas se olvidan de forma medible. En el bucle L914 se descubrio que
`--recall` llevaba COMENTADO en el prompt de bootstrap sin que nadie lo notara,
y que la memoria solo entraba automaticamente por `PreCompact` -- es decir,
cuando la sesion YA se estaba quedando sin contexto, nunca al empezar. Un
agente frio no recibia memoria por ningun hook.

Este hook es el mecanismo que faltaba: el indice entra solo, sin depender de
que el agente ejecute un comando.

POLITICA DE FALLO: FAIL-OPEN, Y ES DELIBERADO
---------------------------------------------
Objecion BA12-H7 del bucle L914, aceptada: un `SessionStart` fail-CLOSED ante
un archive corrupto impediria abrir *la sesion que vendria a arreglarlo*. Es un
deadlock autoinfligido, y el arreglo requiere una sesion.

Asi que hereda la politica que `bus/memory_loader.py` ya declara para el
archive: degradar el contexto, nunca romper al llamante. La barrera
fail-CLOSED para un archive corrupto existe y esta en otro sitio --
`validate_observations --strict`, cableada en prepush--, que es donde
corresponde: ahi bloquear es barato, aqui bloquea el trabajo.

Contrasta con `claude_guard_entry.py` (PreToolUse), que SI es fail-closed: alli
se impide una ESCRITURA peligrosa y no arrancar es el resultado seguro. Aqui lo
unico en juego es contexto de lectura.

DOS FALLOS DISTINTOS, DOS POLITICAS -- y confundirlos costo una suite roja:

  1. ESTE FICHERO NO EXISTE  -> configuracion ROTA. El lanzador de
     `.claude/settings.json` sale con rc=2 y diagnostico, como todos los demas
     hooks. Es fail-CLOSED y lo exige `check_claude_settings_portability`
     ("nunca un silent exit 0"): un hook que no puede fallar en rojo no es un
     hook, y un lanzador mudo esconde una instalacion rota.
  2. LA MEMORIA NO SE PUEDE LEER -> degradacion NORMAL. Se resuelve DENTRO de
     este script (`_load_context` devuelve "" y `main` sale con 0), que es
     donde se distingue "archive corrupto" de "hook ausente".

La primera version de este hook puso el fail-open en el LANZADOR (rc=0 cuando
el fichero no existia) y con eso enmascaraba el fallo (1) para conseguir el
comportamiento (2). La suite canonica lo caso. El fail-open sigue intacto donde
corresponde -- dentro del script--, y el arranque nunca se bloquea por memoria
ilegible.

ACTUALIZACION (WOT-2026-058a, 2026-10-25): decision del usuario que SUPERSEDE
el caso (1) de arriba, SOLO para este hook. El lanzador de `.claude/settings.json`
para `SessionStart` (ahora `claude_guard_entry.canonical_session_start_command`,
no `canonical_command_for`) TAMBIEN degrada con gracia cuando este fichero no
se puede resolver -- escenario medido real: un destino nuevo con `settings.json`
copiado pero sin los hooks copiados daba `rc=2` en CADA apertura de sesion.
Esto NO es la misma regresion silenciosa que la suite caso: aquella version
antigua hacia `sys.exit(0)` MUDO, indistinguible de un arranque sano; el nuevo
lanzador fail-open imprime un `additionalContext`/`systemMessage` que NOMBRA la
causa exacta (hook ausente, ni local ni via `motor_destination_link.json`), asi
que el agente y el usuario SIGUEN viendo el aviso -- la diferencia entre
"silencioso" y "visible" es lo que separa esta decision de la regresion
original. `check_claude_settings_portability.py` codifica esta excepcion de
forma CERRADA (`_FAIL_OPEN_EVENTS = frozenset({'SessionStart'})`): ningun otro
evento (incluido el write guard de `PreToolUse`) hereda este comportamiento.

Before: recibe el payload JSON de SessionStart por stdin (puede ir vacio).
During: resuelve el project root; lee el campo `source` del payload (ya no
    elige puerta: diseno v6 usa el MISMO indice acotado, `get_session_index`,
    para todas las fuentes) y ensambla con `assemble_session_context`, que
    respeta `SESSION_CONTEXT_MAX_CHARS` (9.000, bajo el tope de 10k de Claude
    Code). Antepone la pista de momentos de expansion; anade una linea de salud de la memoria (WOT-2026-089e, por
    subproceso de `check_memory_health.py`), DESPUES de la memoria un bloque
    con el backend/modelo de cada rol de capa resuelto desde `agents.json`
    (WOT-2026-098b), y SIEMPRE AL FINAL la seccion M4/M5 (2026-10-15):
    contratos de invocacion leidos EN VIVO desde
    `prompts/orchestrator_launch_builder.md`. La UNICA escritura del hook es el
    armado fail-open del centinela de espera en `observe` cuando no habia
    ninguno (`_arm_espera_observe`, WOT-2026-161g); el resto es solo lectura.
After: imprime `{"hookSpecificOutput": {"hookEventName": "SessionStart",
    "additionalContext": ...}}` por stdout (esquema documentado de Claude Code;
    el `additionalContext` en la raiz que se emitio hasta 2026-10-23 nunca llego
    al modelo) y sale con 0 SIEMPRE. Ante cualquier error emite el imperativo de
    carga manual, y un `systemMessage` para el usuario si la memoria fallo.
    La seccion de roles hereda el mismo fail-open: si `agents.json` falta, esta
    corrupto o no declara `role_mapping`, se OMITE (cadena vacia) sin degradar la
    memoria ya inyectada ni bloquear el arranque. La seccion M4/M5 es distinta:
    NUNCA se omite -- si la lectura en vivo falla, cae a un texto fallback
    fijo (ver `_M4_M5_FALLBACK`), porque la norma de invocacion aplica aunque
    el prompt fuente no resuelva.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any


# Instruccion que viaja SIEMPRE, incluso si la memoria no carga: el indice son
# titulares y la regla accionable vive en la leccion entera, asi que el agente
# necesita saber CUANDO cruzar la puerta de expansion, no solo que existe
# (diseno v6: momentos nombrados).
_EXPANSION_HINT = (
    "**Memoria: cuando expandir** (el indice de abajo son titulares, no "
    "lecciones):\n"
    '- al empezar una tarea: python scripts/memory_context.py --recall --query "<dominio de la tarea>"\n'
    "- antes de medir, disenar o proponer una barrera: --recall --query sobre ese tema\n"
    '- antes de commit, suite, push o cierre: --recall --query "<cierre|suite|push>"\n'
    "- al ver un id relevante en el indice: --recall --id <id>\n"
    "- para navegar la memoria por familias: --families o --family <dominio>\n"
)

# Mensaje de FALLO de carga: distinto del de corpus vacio (ronda 4 #59). Lleva
# el mismo imperativo agnostico que AGENTS.md: si la memoria no entro, cargala.
_LOAD_FAILED = (
    "**Memoria del proyecto**: NO se pudo cargar el indice en este arranque. "
    "Ejecuta `python scripts/memory_context.py --bootstrap` antes de trabajar "
    '(y `--recall --query "<termino>"` para expandir).'
)
_LOAD_EMPTY = (
    "**Memoria del proyecto**: el corpus esta vacio (aun no hay lecciones). "
    'Cuando las haya, se expanden con `--recall --query "<termino>"`.'
)

_LOAD_NO_BUDGET = (
    "**Memoria del proyecto**: indice no emitido por presupuesto de arranque "
    "(no se consulto el corpus). Enumeralo con `python scripts/memory_context.py "
    '--full` y expande con `--recall --query "<termino>"`.'
)

_DEFAULT_CLI = "python scripts/memory_context.py"


def _memory_cli(root: Path, motor: Path) -> str:
    """Comando del CLI de memoria ejecutable desde ``root``.

    Relativo si ``root`` tiene el script (el motor o un checkout suyo); si no
    (destino instalado: el instalador no copia `scripts/`), con la ruta del
    motor. Ronda 6 (kilo): el relativo fallaba en todo destino instalado.
    """
    if (root / "scripts" / "memory_context.py").is_file():
        return _DEFAULT_CLI
    return f"python {motor.as_posix()}/scripts/memory_context.py"


def _with_cli(text: str, cli: str) -> str:
    return text.replace(_DEFAULT_CLI, cli) if cli != _DEFAULT_CLI else text


def _active_ticket(root: Path) -> str | None:
    """Read the active ticket ID from the destination's work plan.

    Before: ``root`` may have no operational work plan, or its contents may be
        unreadable or use no canonical ticket ID.
    During: reads ``.agent/collaboration/work_plan.md`` without importing
        ``scripts``; prefers a ticket on a heading/metadata line and otherwise
        uses the first canonical ID in the plan.
    After: returns one ticket ID or ``None``. Any I/O or parsing failure is a
        normal fallback condition and never escapes the hook.
    """
    plan_path = root / ".agent" / "collaboration" / "work_plan.md"
    try:
        content = plan_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    try:
        motor = _motor_root(root)
        if str(motor) not in sys.path:
            sys.path.insert(0, str(motor))
        from bus.ticket_id import TICKET_ID_RE
    except (ImportError, KeyError, OSError, TypeError, ValueError):
        return None

    matches: list[str] = []
    for line in content.splitlines():
        found = TICKET_ID_RE.search(line)
        if found:
            matches.append(found.group(0))
            if line.lstrip().startswith("#") or "ticket" in line.lower():
                return found.group(0)
    return matches[0] if matches else None


def _expansion_hint(root: Path, cli: str) -> str:
    """Build the expansion hint, narrowing the first recall to the active ticket.

    Before: ``root`` is the resolved destination and ``cli`` is the executable
        memory-context command for that root.
    During: replaces only the first generic task query when a ticket is
        resolvable; all other expansion doors remain unchanged.
    After: returns the ticket-derived hint or the unchanged generic fallback.
        Never raises on an absent or malformed work plan.
    """
    rendered = _with_cli(_EXPANSION_HINT, cli)
    ticket = _active_ticket(root)
    if not ticket:
        return rendered
    lines = rendered.splitlines()
    lines[1] = f"- al empezar una tarea: {cli} --recall --ticket {ticket}"
    return "\n".join(lines)


#: Por debajo de esto el indice no cabe con cabecera y pie utiles: se declara
#: omitido en vez de emitir un bloque recortado o confundirlo con "vacio".
_MIN_INDEX_BUDGET = 1500

# Topes por seccion (chars). El total lo fija `SESSION_CONTEXT_MAX_CHARS` del
# loader; el indice recibe lo que queda tras las partes fijas.
_HEALTH_CAP = 400
_M4_M5_CAP = 3600


def _resolve_root() -> Path:
    """Project root: el primer ancestro con `.claude/`, o el cwd."""
    here = Path(".").resolve()
    for candidate in [here, *here.parents]:
        if (candidate / ".claude").exists():
            return candidate
    return here


_NEIGHBOUR_HOOK_FILENAME = "native_stop_hook.py"
_ESPERA_WARNING_EXPIRED = "CENTINELA-ESPERA-EXPIRADO"
_ESPERA_WARNING_UNREADABLE = "CENTINELA-ESPERA-ILEGIBLE"


def _neighbour_hook_module():
    """Carga el modulo vecino que contiene la definicion del centinela.

    Before: el fichero ``native_stop_hook.py`` debe estar junto a este hook.
    During: lo importa con un nombre privado y sin modificar el ``sys.path``.
    After: devuelve el modulo cargado o propaga la excepcion de importacion.
    """
    neighbour = Path(__file__).with_name(_NEIGHBOUR_HOOK_FILENAME)
    spec = importlib.util.spec_from_file_location(
        "_session_start_neighbour_hook", neighbour
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar el gancho vecino: {neighbour}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _espera_sentinel_relpath() -> Path:
    """Ruta del centinela de espera, importada de su UNICA definicion (160z).

    Before: nada. During: carga `native_stop_hook` desde ESTE mismo directorio
    con importlib (sin tocar el `sys.path` global ni depender de que el nombre
    `native_stop_hook` este ya en `sys.modules`) y lee `ESPERA_SENTINEL_RELPATH`,
    la unica definicion de la ruta. After: devuelve la ruta relativa; si el
    vecino no se puede cargar, la excepcion sube al llamante, que la trata como
    fail-open. No duplicar el literal (a-04 de 161g).
    """
    return _neighbour_hook_module().ESPERA_SENTINEL_RELPATH


def _espera_sentinel_warning(root: Path) -> str:
    """Describe un centinela inactivo sin tocarlo.

    Before: ``root`` es la raiz del proyecto y el centinela puede faltar o ser
        ilegible.
    During: lee bytes propios, valida el JSON y consulta la caducidad del hook
        vecino; toda excepcion se degrada a silencio.
    After: devuelve un aviso breve para caducidad o ilegibilidad, o ``""``;
        nunca escribe, rearma ni crea ficheros.
    """
    try:
        target = root / _espera_sentinel_relpath()
        if not target.is_file():
            return ""
        raw = target.read_bytes()
        if not raw.strip():
            return ""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return (
                f"{_ESPERA_WARNING_UNREADABLE}: el Stop hook lo trata como "
                "INACTIVO; repara con `python scripts/espera_checklist_mode.py "
                "on --mode observe`."
            )
        try:
            data = json.loads(text)
        except ValueError:
            return (
                f"{_ESPERA_WARNING_UNREADABLE}: el Stop hook lo trata como "
                "INACTIVO; repara con `python scripts/espera_checklist_mode.py "
                "on --mode observe`."
            )
        if not isinstance(data, dict):
            return (
                f"{_ESPERA_WARNING_UNREADABLE}: el Stop hook lo trata como "
                "INACTIVO; repara con `python scripts/espera_checklist_mode.py "
                "on --mode observe`."
            )
        if not data or data.get("mode") == "off":
            return ""
        expiry = _neighbour_hook_module().sentinel_expiry(data)
        if expiry.startswith("EXPIRADO"):
            return (
                f"{_ESPERA_WARNING_EXPIRED}: el Stop hook lo trata como INACTIVO "
                "(EXPIRADO); repara con `python scripts/espera_checklist_mode.py "
                "on --mode observe`."
            )
        if expiry:
            return (
                f"{_ESPERA_WARNING_UNREADABLE}: el Stop hook lo trata como INACTIVO "
                "(SIN-FECHA-LEGIBLE); repara con `python "
                "scripts/espera_checklist_mode.py on --mode observe`."
            )
        return ""
    except Exception:
        return ""


def _arm_espera_observe(root: Path) -> None:
    """Arma el centinela de espera en `observe` si NO habia ninguno (161g F1/3).

    Before: `root` resuelto por `_resolve_root()`. During: si el root es un
    proyecto real -- tiene `.claude/` Y `.agent/` -- crea el centinela con
    apertura EXCLUSIVA (`open(..., "x")`), de modo que dos arranques simultaneos
    no se pisan (el segundo recibe `FileExistsError`, se trata como "ya existia")
    y NUNCA se sobrescribe un centinela previo: `observe` vigente, `observe`
    caducado, fichero ilegible y `block` quedan INTACTOS porque la caducidad la
    decide 160z EN LECTURA (`sentinel_expiry`), no el armado. After: no escribe
    en stdout ni en stderr y NUNCA propaga (OSError, FileExistsError o fallo al
    importar el gancho vecino): un arranque sin centinela es degradacion
    silenciosa, jamas un bloqueo ni un cambio del payload de contexto.
    """
    try:
        if not (root / ".claude").exists() or not (root / ".agent").is_dir():
            return
        target = root / _espera_sentinel_relpath()
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "x", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "mode": "observe",
                        "activated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            )
    except Exception:
        return


def _dogfooding_workspace(root: Path) -> Path | None:
    """Workspace de dogfooding declarado por el MOTOR, o ``None``.

    WOT-2026-057b/127d. Delega la resolucion a ``bus.paired_destination`` para
    unificar la logica del hook y el CLI; el resolvedor conserva la semantica
    de ``motor_workspace.txt`` si existe, y añade el fallback topologico T3.
    Justificacion forense completa en ``bus.paired_destination`` (motivo del
    filtro de nombres: traversal ``'../..'`` y ``'C:/Windows'``; por que no
    se importa de scripts/; por que se ancla a ``_motor_root``).

    Before: ``root`` es la raiz resuelta; el fichero puede faltar o traer basura.
    During: pone en ``sys.path`` la raiz del MOTOR (``_motor_root(root)``) solo
        para importar ``bus.paired_destination``; resuelve el par de ``root``.
        Sin red, sin subprocess, nunca lanza.
    After: devuelve el directorio existente, o ``None`` -- que es un resultado
        NORMAL (un destino no declara workspace de dogfooding), no un error.
    """
    try:
        motor = _motor_root(root)
        if str(motor) not in sys.path:
            sys.path.insert(0, str(motor))
        from bus.paired_destination import resolve_paired_destination

        return resolve_paired_destination(root)
    except ImportError:
        return None
    except OSError:
        return None


def _memory_read(root: Path) -> Any:
    """De donde se lee la memoria en este arranque (``bus.memory_root.MemoryRead``).

    WOT-2026-057c. Si el CLI ya ha fijado la raiz de lectura (`--bootstrap` corre
    este ensamblador en su proceso), manda esa. Si no, la decide el resolvedor
    compartido a partir de la pareja de ``root``.

    Before: ``root`` es la raiz resuelta; puede no tener pareja.
    During: pone la raiz del motor en ``sys.path``; solo lee ficheros.
    After: un objeto con ``configured``, ``read`` y ``notice``; sin el modulo
        (motor mas viejo que este hook), la raiz de siempre. Puede lanzar si el
        enlace es ilegible: los llamantes son fail-open.
    """
    motor = _motor_root(root)
    if str(motor) not in sys.path:
        sys.path.insert(0, str(motor))
    paired = _dogfooding_workspace(root)
    anchor = paired or root
    try:
        from bus.memory_loader import current_memory_read
        from bus.memory_root import resolve_memory_read
    except ImportError:
        return SimpleNamespace(configured=anchor, read=anchor, notice="")
    return current_memory_read() or resolve_memory_read(
        anchor, root if paired else motor
    )


def _motor_root(root: Path) -> Path:
    """Raiz del motor para este arranque: el link del destino, o el motor que aloja el hook.

    Fallback al motor que ALOJA este hook. Sin link (destino recien creado, o el
    propio motor) `bus/` no estaria en `sys.path` y el import fallaba con
    `ModuleNotFoundError`, degradando a "sin memoria" por una razon que no es la
    memoria. Aqui `__file__` SI es el ancla correcta -- al reves que en
    `memory_loader._resolve_motor_root`, donde romperia el hermetismo de los
    tests: este fichero VIVE en el motor y se copia con el, asi que su ubicacion
    es la referencia mas fiable disponible.

    Before: `root` es la raiz resuelta; el link puede faltar o traer basura.
    During: solo lectura; puede lanzar si el link no es JSON (los llamantes lo
        capturan: este hook es fail-open).
    After: un directorio, nunca `None`.
    """
    motor = Path(__file__).resolve().parents[2]
    link = root / ".agent" / "config" / "motor_destination_link.json"
    if link.exists():
        # `utf-8-sig`: un link escrito por PowerShell 5.1 lleva BOM, y con
        # `utf-8` estricto `json.loads` lanza -> el hook entregaba CERO memoria
        # en ese destino (medido 2026-10-23, FDL32-t3-dev-hub, ronda 5).
        data = json.loads(link.read_text(encoding="utf-8-sig"))
        candidate = data.get("motor_root")
        if isinstance(candidate, str) and Path(candidate).is_dir():
            motor = Path(candidate)
    return motor


def _motor_pre_commit_containment_warning(root: Path) -> str:
    """Detect a missing ``core.bare`` containment marker in the common hook.

    Before: ``root`` is the project root for this session; the resolved motor
        may be a primary checkout or a linked worktree with a file ``.git``.
    During: verifies the motor marker, resolves ``hooks/pre-commit`` through
        Git with the shared repository-identity sanitizer, and reads only that
        hook's text. Every measurement failure is fail-open.
    After: returns one visible warning when the literal is absent, otherwise
        returns ``""`` without changing files or raising an exception.
    """
    try:
        motor = _motor_root(root)
        if not (motor / "scripts" / "check_guard_denominator_policy.py").is_file():
            return ""
        if str(motor) not in sys.path:
            sys.path.insert(0, str(motor))
        from scripts.prefix_resolver import _git_env_without_repo_identity

        result = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks/pre-commit"],  # noqa: S607
            cwd=motor,
            env=_git_env_without_repo_identity(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return ""
        hook_path = Path(result.stdout.strip())
        if not hook_path.is_absolute():
            hook_path = motor / hook_path
        hook_text = hook_path.read_text(encoding="utf-8")
        if "contencion core.bare" in hook_text:
            return ""
        return "[WARN] falta contencion core.bare en el pre-commit comun del motor"
    except Exception:
        return ""


def _health_line(root: Path) -> str:
    """Una linea con el estado de la memoria de motor y destino, o "" si no se puede medir.

    WOT-2026-089e (P0). El disparador de `prompts/memory_optimization.md` era prosa
    opcional del cierre; aqui se muestra al ABRIR la sesion, que es lo unico que se
    ejecuta solo en cada arranque. Se llama a `scripts/check_memory_health.py` por
    SUBPROCESO y no se importa: este hook no puede depender de `scripts/` (misma
    frontera que `bus/`, ver `_dogfooding_workspace`). Se omite el validador (c)
    para no frenar el arranque; el paso `memory_health` del cierre si lo ejecuta.

    Before: `root` es la raiz resuelta.
    During: un subproceso de solo lectura con timeout; fail-open (cualquier fallo,
        timeout o salida invalida devuelve "").
    After: una linea breve; con disparadores activos nombra el prompt a aplicar.
    """
    try:
        motor = _motor_root(root)
        script = motor / "scripts" / "check_memory_health.py"
        if not script.is_file():
            return ""
        memory_read = _memory_read(root)
        anchor = memory_read.read
        proc = subprocess.run(  # noqa: S603 - script propio del motor, args controlados
            [
                sys.executable,
                str(script),
                "--project-root",
                str(anchor),
                "--motor-root",
                str(motor),
                "--json",
                "--skip-validate",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        parts: list[str] = []
        # Delante de las medidas: `_HEALTH_CAP` recorta por el final y el atraso
        # es lo que dice si lo demas se puede creer (WOT-2026-057c).
        late: list[str] = [memory_read.notice] if memory_read.notice else []
        fired_any = False
        for label, measure in json.loads(proc.stdout).items():
            fired = [t["id"] for t in measure["triggers"] if t["fired"]]
            fired_any = fired_any or bool(fired)
            lag = measure.get("lag")
            if lag:
                late.append(
                    f"ATRASADA la memoria del {label}: {lag['lines']} lineas de "
                    f"lecciones distintas de {lag['ref']}"
                )
            part = (
                f"{label}: L1 {measure['l1']['parsed']} entradas "
                f"(ruido {measure['l1']['noise']}), "
                f"L2 {measure['l2']['rules']}/{measure['l2']['max_rules']}"
            )
            if fired:
                part += f" -> DISPARA ({','.join(fired)})"
            for warning in measure.get("warnings", []):
                part += f" - AVISO: {warning}"
            parts.append(part)
        # La accion (que prompt aplicar) es lo unico accionable de la linea:
        # el tope `_HEALTH_CAP` recorta la medicion, nunca la accion.
        action = " Aplica prompts/memory_optimization.md." if fired_any else ""
        body = _cap(
            "Salud de la memoria: " + "; ".join(late + parts) + ".",
            _HEALTH_CAP - len(action),
            "Salud",
        )
        return body + action
    except Exception:
        return ""


# Roles de CAPA del sistema de 4 capas (WOT-2026-098b): los que participan en el
# ciclo de UN ticket, en orden fijo. Los roles de gobierno transversal
# (auditor/challenger) NO entran: no tienen hueco en la secuencia y el objetivo es
# dar al agente en frio el backend/modelo de las capas por las que va a pasar su
# ticket.
_LAYER_ROLES = ("orchestrator", "manager", "revisor", "builder")


# ASIGNACIONES:BEGIN sha=b84b8ca714773d6e
# **Asignaciones del vuelo**:
# refugio:codex gpt-5.6-luna,claude claude-sonnet-5
# - co[alto]:claude:claudeAgent/claude-opus-5-6>claude:claudeAgent/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-5
# - co_destino[alto]:claude:claudeAgent/claude-sonnet-5-6
# - co_subagentes[medio]:claude:claudeAgent/claude-opus-5-6>codex gpt-5.6-luna>codex gpt-5.6-luna>deepseek nan/deepseek-v4-flash
# - supervisora[alto]:claude:claudeAgent/claude-opus-5-6>claude:claudeAgent/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-5
# - im.builder[alto]:codex gpt-5.6-luna
# - im.revisor[medio]:claude:claudeAgent_alvarovans/claude-opus-5-6>claude:claudeAgent/claude-opus-5-6>claude:claudeAgent_alvarovans/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-6>+4
# - im.subagentes[medio]:codex gpt-5.6-luna PENDIENTE>claude:claudeAgent_alvarovans/claude-sonnet-5>claude:claudeAgent/claude-sonnet-5>claude:claudeAgent/claude-opus-5-6
# - tr.triador[medio]:claude:claudeAgent_alvarovans/claude-opus-5-6>claude:claudeAgent/claude-opus-5-6>claude:claudeAgent_alvarovans/claude-sonnet-5-6>claude:claudeAgent/claude-sonnet-5-6>+4
# - tr.escritor=tr.triador
# - tr.revisor[alto]:gemini gemini-4-hydrogen-medium>codex gpt-5.6-luna>codex gpt-5.6-luna>qwen nan/qwen4-35b-a3b>+3
# - tr.subagentes[base]:gemma nan/gemma4 PENDIENTE>qwen nan/qwen4-35b-a3b
# - lentes_p34[medio]:deepseek nan/deepseek-v4-flash>qwen nan/qwen4-35b-a3b>mimo opencode/mimo-v2.6-flash-free>mimo nan/mimo-v2.6-flash>+10
# - bucle_retro[medio]:codex gpt-5.6-luna>qwen nan/qwen4-35b-a3b>gemma nan/gemma4>deepseek opencode/deepseek-v4.1-flash-free
# - analisis[alto]:claude:claudeAgent/claude-fable-5-2
# - bucle_consulta[alto]:6 sin orden, en agents.json
# cambio:edita candidatos;render_asignaciones.py --apply. +k:reservas en agents.json.
# no derivados:role_models/role_assignments reservados.
# ASIGNACIONES:END


def _role_section(root: Path) -> str:  # noqa: C901
    """Backend/modelo por rol de capa, resuelto desde `agents.json`, o "".

    WOT-2026-098b. Hoy NADIE expone `role_mapping`/`role_models` al propio agente
    que arranca: el unico consumidor real resuelve `"manager"` HARDCODEADO y lo
    invoca el proceso PADRE (bridge), nunca el agente. Esta seccion es el unico
    canal automatico para una sesion PRINCIPAL en TODO arranque (incluida
    post-compactacion), asi que expone el backend/modelo RESUELTO de cada rol.

    Before: `root` es la raiz resuelta; `agents.json` puede faltar, estar corrupto
        o no declarar `role_mapping`.
    During: resuelve el motor (`_motor_root`), importa el loader canonico
        (`.agent/agents_config.py`, la unica capa de schema) y lee el config del
        WORKSPACE donde corre el hook -- el MISMO que usa el runtime
        (`bus/review_bridge.py` resuelve `load_agents_config(project_root)`), para
        no mentir al agente con una config que no es la efectiva.
    After: un bloque compacto (una linea por rol de capa), o "" si algo falla.
        NUNCA propaga: hereda el contrato fail-open del modulo (ver el docstring
        de cabecera); cualquier excepcion degrada a "seccion omitida".
    """
    try:
        motor = _motor_root(root)
        if str(motor) not in sys.path:
            sys.path.insert(0, str(motor))
        # APPEND de `.agent/` (nunca insert(0)): con `.agent` al frente, `runtime`
        # resolveria a `.agent/runtime/` en vez de `<motor>/runtime/` (hazard
        # documentado en AGENTS.md y ya respetado por `_load_context`).
        agent_dir = motor / ".agent"
        if str(agent_dir) not in sys.path:
            sys.path.append(str(agent_dir))

        from agents_config import (
            get_backend_for_role,
            get_model_for_role,
            load_agents_config,
        )

        config = load_agents_config(root)

        assignments = config.get("asignaciones")
        if isinstance(assignments, dict):
            try:
                render_path = motor / "scripts" / "flight" / "render_asignaciones.py"
                render_spec = importlib.util.spec_from_file_location(
                    "_render_asignaciones", render_path
                )
                if render_spec is None or render_spec.loader is None:
                    raise ImportError(str(render_path))
                render_module = importlib.util.module_from_spec(render_spec)
                render_spec.loader.exec_module(render_module)
                render_block = render_module.render_block
                return render_block(
                    assignments, config["ensemble_registry"]["backend_keys"]
                )
            except Exception:  # noqa: S110 - fail-open by contract
                pass

        def _resolve_role(role: str) -> tuple[str, str | None] | None:
            """(backend, model) del rol, o ``None`` si no resuelve. Fail-open."""
            try:
                return get_backend_for_role(role, config), get_model_for_role(
                    role, config
                )
            except Exception:
                return None

        lines: list[str] = []
        for role in _LAYER_ROLES:
            resolved = _resolve_role(role)
            if resolved is None:
                continue
            backend, model = resolved
            model_txt = model or "(default del backend)"
            lines.append(f"- {role}: backend={backend}, modelo={model_txt}")
        if not lines:
            return ""
        return (
            "**Roles del sistema (backend/modelo por rol, agents.json)**:\n"
            + "\n".join(lines)
        )
    except Exception:
        # Fail-open por contrato (docstring del modulo): un fallo aqui NUNCA
        # bloquea el arranque ni degrada la memoria ya resuelta.
        return ""


# Fase 0 + Via A (M4/M5 integration, 2026-10-15). WOT-2026-057a/b pattern
# applied to a SECOND norma that lived only inside a prompt nobody re-reads
# mid-session: M4 ("validador o contrato citado => leelo ENTERO antes de
# actuar") y M5 ("exit code real, nunca $? tras un pipe"), hoy solo dentro
# de orchestrator_launch_builder.md:327-383 -- un prompt de Builder que un
# agente operando una herramienta con contrato propio desde chat normal
# (p.ej. ensemble_dispatch.py, gobernado por prompts/ensemble_loop.md)
# nunca carga. Medido en vivo (sesion 2026-10-15): tres rondas de
# ensemble_dispatch.py loop-round lanzadas con --profile/--timeout/`| tail`
# inferidos por tanteo, sin haber leido ensemble_loop.md entero, produjeron
# contaminacion real de backend_quarantine.json (timeouts cortos matando
# procesos vivos, registrados como fallos de transporte genuinos).
_M4_M5_SOURCE_REL = Path("prompts") / "orchestrator_launch_builder.md"
_M4_M5_START_MARKER = "### M4."
_M4_M5_END_MARKER = "## Objetivo"

# Fallback usado SOLO si la lectura en vivo falla (fichero ausente, cambio
# de marcador, etc.) -- nunca se usa si la lectura en vivo tiene exito, asi
# que no puede quedar obsoleto en silencio mientras el fichero fuente siga
# resolviendo.
_M4_M5_FALLBACK = (
    "**Contratos de invocacion (M4/M5)**: si el contrato de un ticket, un "
    "prompt o el propio artefacto nombran un validador, gate o CONTRATO "
    "citable para lo que vas a hacer, leelo/ejecutalo ENTERO antes de "
    "actuar -- no lo infieras por grep, analogia o memoria. Nunca captures "
    "$? despues de un pipe (usa PIPESTATUS o evita el pipe): el `rc` tras "
    "`cmd | tail` es del consumidor, no del productor. "
    "(Fuente completa: orchestrator_launch_builder.md, no resoluble en "
    "este arranque.)"
)


def _m4_m5_section(root: Path) -> str:
    """Seccion M4/M5, leida EN VIVO desde el prompt fuente, o el fallback.

    WOT-2026-057a/b pattern: una norma dentro de un prompt que nadie relee
    a mitad de sesion no es cableado. Esta seccion la inyecta el hook SIN
    que el agente tenga que ejecutar nada, igual que ya hace con memoria/
    salud/roles.

    Por que LECTURA EN VIVO y no texto duplicado a mano (correccion
    adoptada tras bucle de gobierno, 2026-10-15): un texto hardcodeado se
    desincroniza del prompt fuente la primera vez que alguien edite M4/M5
    sin acordarse de este hook. Leer en vivo hace que CUALQUIER edicion del
    prompt fuente se refleje aqui sin cambio adicional -- al coste de una
    lectura de fichero mas por arranque (barata: un prompt de ~400 lineas).

    Before: `root` es la raiz resuelta por `_resolve_root`.
    During: resuelve el motor (`_motor_root`, mismo ancla que memoria/roles)
        y lee `prompts/orchestrator_launch_builder.md` ENTERO; extrae el
        tramo entre `_M4_M5_START_MARKER` y `_M4_M5_END_MARKER` (ambos
        literales, sin regex fragil de numero de linea -- los numeros de
        linea citados en el fallback y en memoria del repo son solo
        referencia humana, nunca el ancla real de extraccion).
    After: el tramo extraido (con cabecera explicita de que es LECTURA EN
        VIVO y su ruta de origen), o `_M4_M5_FALLBACK` si el fichero falta,
        los marcadores no se encuentran, o cualquier excepcion ocurre.
        NUNCA lanza: mismo contrato fail-open que el resto del modulo.
    """
    try:
        motor = _motor_root(root)
        source = motor / _M4_M5_SOURCE_REL
        text = source.read_text(encoding="utf-8")
        start = text.index(_M4_M5_START_MARKER)
        end = text.index(_M4_M5_END_MARKER, start)
        excerpt = text[start:end].strip()
        if not excerpt:
            return _M4_M5_FALLBACK
        return (
            f"**Contratos de invocacion (M4/M5, lectura en vivo de "
            f"{_M4_M5_SOURCE_REL.as_posix()})**:\n\n{excerpt}"
        )
    except Exception:
        return _M4_M5_FALLBACK


def _read_source() -> str:
    """Campo `source` del payload de SessionStart, o "" si no se puede leer.

    WOT-2026-100a. NUNCA propaga: la deteccion de `source` no puede ser la razon
    de que una sesion arranque sin memoria. Un payload vacio, no-JSON, no-dict,
    sin `source` o con un `source` no-string devuelve "" -- que enruta al
    fallback fail-open (indice completo). Drena stdin en todos los casos, para no
    dejar la tuberia del llamante a medias.
    """
    try:
        raw = sys.stdin.buffer.read()
        if not raw:
            return ""
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            return ""
        source = payload.get("source")
        return source if isinstance(source, str) else ""
    except Exception:
        return ""


def _load_flight_sibling(name: str) -> Any:
    """Carga un modulo de ``scripts/flight`` por ruta fisica.

    Before: ``name`` identifica un modulo versionado junto a los medidores.
    During: resuelve la carpeta del motor desde este hook y ejecuta el loader
        sin depender del cwd ni de imports globales de los hermanos.
    After: devuelve el modulo cargado o propaga un error de importacion.
    """
    motor = Path(__file__).resolve().parents[2]
    path = motor / "scripts" / "flight" / name
    spec = importlib.util.spec_from_file_location(f"session_arranque_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _invoke_flight_main(module: Any, argv: list[str]) -> tuple[int, str]:
    """Ejecuta un CLI de vuelo y captura su salida sin imprimir payloads.

    Before: ``module.main`` acepta una lista de argumentos y devuelve rc.
    During: redirige stdout/stderr solo durante la medicion.
    After: devuelve ``(rc, salida)``; errores de contrato se convierten en rc 2.
    """
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            rc = module.main(argv)
        return int(rc), output.getvalue().strip()
    except Exception as exc:
        return 2, f"{type(exc).__name__}: {exc}"


def _component(
    rc: int,
    value: Any,
    source: str,
    cause: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Construye una medicion publica con rc, valor y fuente.

    Before: ``rc`` es el resultado de una ruta de medicion.
    During: conserva el valor y una causa explicita para rc distinto de cero.
    After: devuelve un diccionario estable y serializable.
    """
    result: dict[str, Any] = {
        "rc": int(rc),
        "valor": value,
        "fuente": source,
    }
    if cause:
        result["causa"] = cause
    result.update(extra)
    return result


def _manifest_path(flight_dir: Path, day: str | None = None) -> Path:
    """Devuelve la ruta determinista de la instancia diaria del manifiesto.

    Before: ``flight_dir`` es un vuelo temporal o activo ya resuelto.
    During: usa una fecha UTC inyectable solo para hacer las pruebas reproducibles.
    After: devuelve una ruta bajo ``flight/diseno`` sin explorar otras raices.
    """
    stamp = day or datetime.now(timezone.utc).strftime("%Y%m%d")
    return flight_dir / "diseno" / f"MANIFIESTO_ARRANQUE_ROLES_{stamp}.md"


def materialize_manifest(
    flight_dir: str | Path,
    template_path: str | Path | None = None,
    motor_root: str | Path | None = None,
    day: str | None = None,
) -> dict[str, str]:
    """Materializa el manifiesto por vuelo y devuelve ruta y hash.

    Before: ``flight_dir`` es un directorio de vuelo; la plantilla versionada
        puede omitirse para usar la plantilla del motor que aloja este hook.
    During: expande los tres placeholders contractuales y escribe una instancia
        UTF-8 estable bajo ``diseno``.
    After: devuelve ``ruta`` absoluta y ``sha256`` del fichero materializado;
        cualquier error de lectura/escritura se propaga al llamador.
    """
    flight = Path(flight_dir).resolve()
    motor = (
        Path(motor_root).resolve()
        if motor_root
        else Path(__file__).resolve().parents[2]
    )
    template = (
        Path(template_path)
        if template_path is not None
        else motor
        / "prompts"
        / "vuelo_pilares_templates"
        / "MANIFIESTO_ARRANQUE_ROLES.md"
    )
    content = template.read_text(encoding="utf-8")
    rendered = (
        content.replace("<motor>", str(motor))
        .replace("<flight>", str(flight))
        .replace("<fecha>", day or datetime.now(timezone.utc).strftime("%Y%m%d"))
    )
    target = _manifest_path(flight, day=day)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8", newline="\n")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return {"ruta": str(target), "sha256": digest}


def _read_manifest(flight_dir: Path) -> dict[str, Any]:
    """Lee una única instancia vigente del manifiesto sin crearla.

    Before: ``flight_dir`` puede no tener instancia o puede tener más de una.
    During: enumera solo nombres canónicos y verifica que el contenido sea legible.
    After: devuelve rc, ruta y hash, o una causa ``NO MEDIDO`` nombrada.
    """
    try:
        candidates = sorted(
            (flight_dir / "diseno").glob("MANIFIESTO_ARRANQUE_ROLES_*.md"),
            key=str,
        )
        if not candidates:
            return _component(
                1, "NO MEDIDO", "manifiesto:instancia", "instancia ausente"
            )
        if len(candidates) != 1:
            return _component(
                1,
                "NO MEDIDO",
                "manifiesto:instancia",
                "instancia ambigua",
            )
        target = candidates[0]
        raw = target.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        return _component(
            0,
            str(target),
            "manifiesto:instancia",
            sha256=digest,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        return _component(
            1,
            "NO MEDIDO",
            "manifiesto:instancia",
            f"instancia ilegible: {exc}",
        )


_MESSAGE_ID_RE = re.compile(
    r"(?i)messageId\s*[:=]\s*[`{[]?"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})"
)


def _verified_orders(flight_dir: Path) -> dict[str, Any]:
    """Deriva una definición de las órdenes verificadas de secciones 8 y 9.

    Before: ``flight_dir/diseno`` contiene como máximo un OPERACION_EN_CURSO.
    During: limita la lectura a las secciones 8 y 9 y exige la etiqueta messageId
        con UUID para no aceptar una orden inventada fuera del registro.
    After: devuelve items ordenados, definición y fuente, o rc no medido.
    """
    try:
        documents = sorted((flight_dir / "diseno").glob("OPERACION_EN_CURSO_*.md"))
        if len(documents) != 1:
            return {
                "rc": 1,
                "items": [],
                "definicion": "NO MEDIDO",
                "fuente": "registro:secciones-8-9",
                "causa": "registro de operacion ausente o ambiguo",
            }
        source = documents[0]
        lines = source.read_text(encoding="utf-8").splitlines()
        in_scope = False
        scoped: list[str] = []
        for line in lines:
            heading = re.match(r"^##\s+(\d+)(?:\.|\s|$)", line.strip())
            if heading:
                in_scope = heading.group(1) in {"8", "9"}
            if in_scope:
                scoped.append(line)
        items: list[dict[str, str]] = []
        for line in scoped:
            match = _MESSAGE_ID_RE.search(line)
            if match:
                items.append({"messageId": match.group(1), "definicion": line.strip()})
        if not items:
            return {
                "rc": 1,
                "items": [],
                "definicion": "NO MEDIDO",
                "fuente": str(source),
                "causa": "sin messageId verificable en secciones 8 y 9",
            }
        definition = " | ".join(item["definicion"] for item in items)
        return {
            "rc": 0,
            "items": items,
            "definicion": definition,
            "fuente": str(source),
        }
    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "rc": 1,
            "items": [],
            "definicion": "NO MEDIDO",
            "fuente": "registro:secciones-8-9",
            "causa": f"registro ilegible: {exc}",
        }


def arranque_medido(
    thread_id: str,
    flight_dir: str | Path,
    store_path: str | Path,
    claude_home: str | Path,
    monitor: str | Path | None = None,
) -> dict[str, Any]:
    """Mide contexto, cupo, modo, manifiesto y órdenes del arranque.

    Before: ``thread_id`` se puede resolver en el store T3 y ``flight_dir`` es
        el vuelo a citar; los módulos de vuelo se cargan por ruta física.
    During: resuelve primero identidad, pasa el transcript explícito a
        ctx_acumulado, ejecuta quota_tick y lee stop_consult_mode en modo status.
        Añade la instancia del manifiesto y la derivación de órdenes verificadas.
    After: devuelve un bloque reproducible con rc por componente y ``rc`` global
        igual al peor rc observado; ningún fallo queda como verde silencioso.
    """
    flight = Path(flight_dir).resolve()
    components: dict[str, dict[str, Any]] = {}
    try:
        identity = _load_flight_sibling("ctx_identity.py").resolve(
            thread_id, store_path, claude_home
        )
    except Exception as exc:
        identity = {"transcript_path": None, "fuente": None, "motivo": str(exc)}

    transcript = identity.get("transcript_path") if isinstance(identity, dict) else None
    identity_source = identity.get("fuente") if isinstance(identity, dict) else None
    identity_reason = identity.get("motivo") if isinstance(identity, dict) else None
    if not transcript or not Path(transcript).is_file():
        components["contexto"] = _component(
            2,
            "NO MEDIDO",
            "ctx_identity",
            identity_reason or "transcript no resuelto",
        )
    else:
        ctx = _load_flight_sibling("ctx_acumulado.py")
        ctx_rc, ctx_output = _invoke_flight_main(
            ctx, ["--transcript", str(Path(transcript))]
        )
        components["contexto"] = _component(
            ctx_rc,
            Path(transcript).name if ctx_rc == 0 else "NO MEDIDO",
            f"ctx_identity:{identity_source} -> ctx_acumulado --transcript",
            None if ctx_rc == 0 else ctx_output or "ctx_acumulado no midio",
            transcript=str(Path(transcript)),
        )

    quota_args = ["--flight-dir", str(flight)]
    if monitor is not None:
        quota_args.extend(["--monitor", str(monitor)])
    quota_rc, quota_output = _invoke_flight_main(
        _load_flight_sibling("quota_tick.py"), quota_args
    )
    quota_no_measured = (
        quota_rc != 0
        and re.search(r"no[_ ]medido", quota_output, flags=re.IGNORECASE) is not None
    )
    components["cupo"] = _component(
        quota_rc,
        "NO MEDIDO"
        if quota_no_measured
        else (quota_output.splitlines()[-1] if quota_output.splitlines() else ""),
        "quota_tick:main",
        quota_output if quota_rc != 0 else None,
    )

    mode_rc, mode_output = _invoke_flight_main(
        _load_flight_sibling("stop_consult_mode.py"),
        ["status", "--flight-dir", str(flight)],
    )
    mode_match = re.search(r"stop_consult_mode:\s*([A-Za-z]+)", mode_output)
    mode_value = mode_match.group(1) if mode_match else "NO MEDIDO"
    mode_final_rc = mode_rc if mode_match else max(mode_rc, 1)
    components["modo_consulta"] = _component(
        mode_final_rc,
        mode_value,
        "stop_consult_mode:status",
        None if mode_final_rc == 0 else mode_output or "modo no medido",
    )

    manifest = _read_manifest(flight)
    orders = _verified_orders(flight)
    components["manifiesto"] = manifest
    components["ordenes_verificadas"] = orders
    all_rc = [item["rc"] for item in components.values()]
    return {
        "thread_id": thread_id,
        "flight_dir": str(flight),
        "componentes": components,
        "manifiesto": manifest,
        "ordenes_verificadas": orders,
        "rc": max(all_rc, default=1),
    }


def _load_context(
    root: Path, source: str = "", budget: int | None = None
) -> str | None:
    """Indice ACOTADO de memoria; ``""`` si el corpus esta vacio, ``None`` si fallo.

    Diseno v6 (2026-10-23): TODAS las fuentes (`startup`, `clear`, `resume`,
    `compact`, `fork`, desconocida) usan `get_session_index(budget)`. Antes
    `startup` inyectaba ~33.6k chars y `resume`/`compact` ~29.1k, ambos por
    encima del tope de 10k de `additionalContext` de Claude Code. `source` se
    conserva en la firma por trazabilidad (WOT-2026-100a), ya no elige puerta.

    Nunca propaga: este hook es fail-open por contrato (ver docstring del
    modulo). Un `except Exception` amplio es lo correcto AQUI y solo aqui --
    cualquier fallo de importacion, de topologia o de parseo debe degradar a
    "sin memoria" (``None``, que el llamante distingue de corpus vacio), jamas
    impedir que la sesion abra.
    """
    del source  # ya no decide la puerta; ver docstring
    try:
        import os

        motor = _motor_root(root)

        # Anclar la memoria al root DONDE CORRE el hook. Sin esto el loader
        # resuelve por `__file__` -- el motor-- y el indice pierde el archive
        # LOCAL: medido 2026-08-17 desde el destino, 207 entradas en vez de 342.
        # Es la asimetria inversa de D1 (alli se perdia el motor, aqui el
        # destino), y las que se caen son las lecciones de topologia, que son
        # justo las que necesita quien opera en el destino.
        # Asignacion DIRECTA, no `setdefault`: el hook corre en el proceso del
        # arranque, que puede traer heredada una `AGENT_PROJECT_ROOT` de otra
        # sesion o de un vuelo anterior. Con `setdefault` esa variable stale
        # ganaba y el hook leia la memoria de OTRO destino -- medido: el test de
        # anclaje seguia rojo mientras la ruta manual salia verde, que es la
        # contradiccion entre probes que delata el defecto.
        # Si el root es un MOTOR que declara su workspace de dogfooding, se
        # ancla AHI: el loader une entonces workspace + motor y el agente que
        # programa el motor recibe las dos memorias. Sin esta rama, abrir en el
        # motor daba 207 en vez de 342 (ver `_dogfooding_workspace`).
        # WOT-2026-057c: esa raiz sigue siendo la configurada; las lecciones se
        # leen del destino vivo cuando la pareja es un arbol de trabajo suyo.
        memory_read = _memory_read(root)
        # El anclaje vive SOLO durante la lectura y se restaura (ronda 5,
        # codex): ahora el ensamblador tambien se llama in-process desde el
        # CLI, y una variable global puesta y no restaurada es un state-leak.
        previous = os.environ.get("AGENT_PROJECT_ROOT")
        os.environ["AGENT_PROJECT_ROOT"] = str(memory_read.configured)
        try:
            if str(motor) not in sys.path:
                sys.path.insert(0, str(motor))

            import bus.memory_loader as loader

            wanted = loader.INDEX_BUDGET_CHARS if budget is None else budget
            if memory_read.read == memory_read.configured:
                return loader.get_session_index(wanted)
            with loader.reading_memory(memory_read):
                return loader.get_session_index(wanted)
        finally:
            if previous is None:
                os.environ.pop("AGENT_PROJECT_ROOT", None)
            else:
                os.environ["AGENT_PROJECT_ROOT"] = previous
    except Exception:
        return None


def _cap(text: str, limit: int, label: str) -> str:
    """``text`` recortado a ``limit`` chars, declarando el corte."""
    if len(text) <= limit:
        return text
    note = f"\n[{label} recortado a {limit} chars]"
    if limit <= len(note):
        return text[: max(0, limit)]
    return text[: limit - len(note)].rstrip() + note


def _session_context_cap() -> int:
    """Tope del payload de arranque (mismo que usa el ensamblador).

    Before: nada. During: importa ``bus.memory_loader`` desde la raiz del
        motor con el mismo patron que ``assemble_session_context`` y lee
        ``SESSION_CONTEXT_MAX_CHARS``. After: devuelve el tope; si no se puede
        importar, 9000 (el fallback del ensamblador). Nunca lanza.
    """
    try:
        motor = str(_motor_root(_resolve_root()))
        if motor not in sys.path:
            sys.path.insert(0, motor)
        from bus.memory_loader import SESSION_CONTEXT_MAX_CHARS

        return SESSION_CONTEXT_MAX_CHARS
    except Exception:
        return 9000


def _with_espera_warning(context: str, warning: str) -> str:
    """Anade el aviso de espera sin romper el tope del payload de arranque.

    Before: ``context`` ya acotado por ``assemble_session_context``; ``warning``
        no vacio. During: reserva ``len("\\n\\n") + len(warning)`` del tope
        y recorta SOLO LA COLA de ``context`` con ``_cap(context, room,
        "Contexto de arranque")`` (declara el corte) para que el total quepa;
        la pista inicial "Memoria: cuando expandir" va primero y sobrevive; el
        aviso se conserva ENTERO. After: devuelve ``context + "\\n\\n" +
        warning`` con ``len(resultado) <= _session_context_cap()``; si el aviso
        solo ya excediera el tope, devuelve ``warning[:tope]``. Nunca lanza.
    """
    sep = "\n\n"
    limit = _session_context_cap()
    room = limit - len(sep) - len(warning)
    if room <= 0:
        return warning[:limit]
    if len(context) > room:
        context = _cap(context, room, "Contexto de arranque")
    if not context:
        return warning
    return context + sep + warning


def assemble_session_context(  # noqa: C901 - degradacion por prioridad + 3 estados de memoria: ramas inherentes
    root: Path,
    index_for_budget,
    max_chars: int | None = None,
    index_budget: int | None = None,
) -> tuple[str, bool]:
    """Ensambla el contexto de arranque ACOTADO (hook y `memory_context.py --bootstrap`).

    Diseno v6: UN ensamblador para todos los backends. Prioridad de
    presupuesto: pista de momentos > roles > M4/M5 > salud > indice (el indice
    recibe lo que queda, con techo `INDEX_BUDGET_CHARS`). Orden de EMISION:
    pista, indice, salud, roles, M4/M5 (el de siempre, para que la memoria
    vaya primero).

    Before: ``root`` es la raiz resuelta; ``index_for_budget(budget)`` devuelve
        el indice (``""`` vacio, ``None`` fallo) y no escribe el entorno del
        proceso -- el llamante ancla la memoria.
    During: lee roles, M4/M5 y salud (subproceso de solo lectura); sin
        escrituras.
    After: ``(contexto, memoria_fallo)`` con ``len(contexto) <= max_chars``.
        Tres estados de memoria distintos: fallo de carga (`_LOAD_FAILED`,
        ``memoria_fallo=True``), corpus vacio (`_LOAD_EMPTY`) e indice omitido
        por presupuesto (`_LOAD_NO_BUDGET`). Si las partes fijas no dejan
        `_MIN_INDEX_BUDGET`, se degradan (salud, M4/M5 a fallback, roles) antes
        de omitir el indice; el bloque del indice nunca se corta. Nunca lanza.
    """
    motor = str(Path(__file__).resolve().parents[2])
    try:
        motor = str(_motor_root(root))
        if motor not in sys.path:
            sys.path.insert(0, motor)
        import bus.memory_loader as loader

        index_cap = loader.INDEX_BUDGET_CHARS
        session_cap = loader.SESSION_CONTEXT_MAX_CHARS
    except Exception:
        index_cap, session_cap = 4300, 9000
    # `None` y 0 NO son lo mismo (ronda 5, codex): `x or default` convertia un
    # tope explicito de 0 en el valor por defecto.
    limit = session_cap if max_chars is None else max_chars
    wanted = index_cap if index_budget is None else index_budget

    # En un destino instalado `scripts/memory_context.py` no existe (el
    # instalador no copia `scripts/`): los comandos emitidos llevan la ruta del
    # motor (ronda 6, kilo). El sobrecoste de las 2 apariciones del pie del
    # indice se descuenta de su presupuesto.
    cli = _memory_cli(root, Path(motor))
    hint = _expansion_hint(root, cli)
    footer_extra = 2 * (len(cli) - len(_DEFAULT_CLI))

    roles = _role_section(root)
    m4m5 = _cap(_m4_m5_section(root), _M4_M5_CAP, "M4/M5")
    # `_health_line` ya se acota conservando la accion; el `_cap` aqui es la red
    # de seguridad (idempotente) por si un sustituto devuelve algo mayor.
    health = _cap(_health_line(root), _HEALTH_CAP, "Salud")

    def _used() -> int:
        return sum(len(p) + 2 for p in (hint, health, roles, m4m5) if p)

    # Si las partes fijas no dejan sitio al indice minimo, se degradan en orden
    # inverso de prioridad (salud, M4/M5 a su fallback corto, roles) ANTES de
    # tocar nada mas: asi el recorte final nunca cae dentro del bloque del
    # indice (ronda 5, kilo #7).
    for degrade in ("health", "m4m5", "roles"):
        if limit - _used() - 2 >= _MIN_INDEX_BUDGET:
            break
        if degrade == "health":
            health = ""
        elif degrade == "m4m5":
            m4m5 = _M4_M5_FALLBACK
        else:
            roles = ""
    budget = min(wanted, max(0, limit - _used() - 2)) - max(0, footer_extra)

    failed = False
    if budget < _MIN_INDEX_BUDGET:
        # Tercer estado (ronda 5): ni fallo de carga ni corpus vacio.
        memory_part = _with_cli(_LOAD_NO_BUDGET, cli)
    else:
        try:
            memory = index_for_budget(budget)
        except Exception:
            memory = None
        failed = memory is None
        if failed:
            memory_part = _with_cli(_LOAD_FAILED, cli)
        elif not memory:
            memory_part = _LOAD_EMPTY
        else:
            # Solo el pie (comandos); las lecciones son datos y no se tocan.
            head, sep, foot = memory.rpartition("\nEsto es un INDICE")
            memory_part = head + sep + _with_cli(foot, cli) if sep else memory

    parts = [hint, memory_part, health, roles, m4m5]
    context = "\n\n".join(p.strip("\n") for p in parts if p)
    if len(context) > limit:
        # Ultimo recurso (solo si la pista sola excede el tope): aqui ya no hay
        # bloque de indice que partir, porque sin presupuesto no se emite.
        context = _cap(context, limit, "Contexto de arranque")
    return context, failed


def _payload(context: str, system_message: str | None = None) -> dict:
    """Payload con el esquema DOCUMENTADO de SessionStart de Claude Code.

    Diseno v6, P0. Claude Code solo lee `hookSpecificOutput.additionalContext`
    (con `hookEventName: "SessionStart"`). Durante meses este hook emitio
    `{"additionalContext": ...}` en la RAIZ: 577 ejecuciones `hook_success` en
    219 sesiones y CERO `hook_additional_context` -- el emisor funcionaba y el
    consumidor lo descartaba. `systemMessage` (raiz) se muestra al usuario.
    """
    payload: dict = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }
    if system_message:
        payload["systemMessage"] = system_message
    return payload


def _print_context_safely(context: str, system_message: str | None = None) -> None:
    """Print the `additionalContext` JSON, tolerant of the terminal's encoding.

    WOT (M4/M5 encoding hardening, 2026-10-15). Medido en vivo: en Windows,
    cuando stdout no es un terminal UTF-8, `print()` codifica con la pagina
    de codigos del sistema (p.ej. `cp1252`). Un SOLO caracter no-ASCII en
    TODO el corpus de memoria (encontrado: una "o" cirilica corrupta en una
    entrada de hace 5 meses, `observations.2026-07.jsonl`) hacia que
    `UnicodeEncodeError` propagara sin capturar hasta el `except Exception`
    de `__main__`, que lo trata igual que "archive corrupto" y degrada a
    `{"additionalContext": ""}` -- PERDIDA TOTAL de memoria, salud, roles y
    M4/M5, no solo del caracter problematico.

    WOT-2026-110a. Aquel hardening reaccionaba al fallo, pero el defecto
    SEGUIA emitiendose: con cwd=destino y `PYTHONIOENCODING=cp1252` el JSON
    salia con bytes de la codepage (medido 2026-10-21: una raya U+2014 del
    archive salia como el byte 0x97 y `stdout.decode("utf-8")` fallaba). Un
    consumidor que decodifica UTF-8 estricto -- lo que hace cualquier
    consumidor JSON -- recibe bytes invalidos ANTES de poder parsear nada.
    `ensure_ascii=True` es la correccion: el payload queda en ASCII puro,
    codificable byte a byte en cualquier codepage, y `json.loads` recupera
    el caracter original a partir del escape `\\uXXXX`.

    Before: `context` es el texto final (memoria + salud + roles + M4/M5).
    During: serializa con `ensure_ascii=True`; si aun asi `print` lanza
        `UnicodeEncodeError` (stdout con una codificacion que no admite ni
        ASCII), re-codifica el payload a los bytes de `sys.stdout.encoding`
        (o UTF-8 si no se puede determinar) con `errors="backslashreplace"` y
        escribe los bytes directamente. Esa rama se CONSERVA por contrato
        (WOT-2026-110a, 4/4 lentes): con `ensure_ascii=True` deja de ser
        alcanzable por un caracter no codificable real, pero sigue siendo la
        red de seguridad del unico canal de salida del hook.
    After: SIEMPRE imprime algo -- nunca degrada a contexto vacio por este
        motivo. Solo un fallo de un tipo DISTINTO (no de codificacion)
        seguiria propagando al `except Exception` de `__main__`.
    """
    payload = json.dumps(_payload(context, system_message), ensure_ascii=True)
    try:
        print(payload)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        safe_bytes = payload.encode(encoding, errors="backslashreplace")
        sys.stdout.buffer.write(safe_bytes + b"\n")
        sys.stdout.flush()


def _arranque_parser() -> argparse.ArgumentParser:
    """Construye el parser del bloque de arranque medido.

    Before: se invoca solo cuando aparece ``--arranque-medido``.
    During: declara rutas explícitas y la materialización opcional.
    After: devuelve un parser sin efectos de lectura o escritura.
    """
    parser = argparse.ArgumentParser(description="Mide el arranque de un vuelo")
    parser.add_argument("--arranque-medido", action="store_true")
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--flight-dir", required=True, type=Path)
    parser.add_argument("--store-path", default=os.environ.get("T3_STORE_PATH"))
    parser.add_argument(
        "--claude-home",
        default=os.environ.get("CLAUDE_HOME", str(Path.home() / ".claude")),
    )
    parser.add_argument("--monitor", default=None)
    parser.add_argument("--materialize-manifest", action="store_true")
    parser.add_argument("--manifest-template", default=None, type=Path)
    parser.add_argument("--motor-root", default=None, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Ejecuta SessionStart o el subcomando explícito de arranque medido.

    Before: sin argumentos recibe el payload JSON de SessionStart; con
        ``--arranque-medido`` recibe las rutas del vuelo y del hilo.
    During: conserva el flujo histórico del hook o serializa el resultado del
        bloque medido con su rc global.
    After: devuelve 0 en SessionStart y el peor rc en el modo medido.
    """
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "--arranque-medido":
        args = _arranque_parser().parse_args(raw_args)
        if not args.arranque_medido:
            return 2
        if args.store_path is None:
            result = {
                "rc": 2,
                "componentes": {},
                "causa": "store T3 no resuelto; pasa --store-path o T3_STORE_PATH",
            }
            print(json.dumps(result, ensure_ascii=True, sort_keys=True))
            return 2
        try:
            if args.materialize_manifest:
                materialize_manifest(
                    args.flight_dir,
                    template_path=args.manifest_template,
                    motor_root=args.motor_root,
                )
            result = arranque_medido(
                thread_id=args.thread_id,
                flight_dir=args.flight_dir,
                store_path=args.store_path,
                claude_home=args.claude_home,
                monitor=args.monitor,
            )
        except Exception as exc:
            result = {
                "rc": 2,
                "componentes": {},
                "causa": f"{type(exc).__name__}: {exc}",
            }
            print(json.dumps(result, ensure_ascii=True, sort_keys=True))
            return 2
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
        return int(result["rc"])

    # El payload decide la puerta de memoria (WOT-2026-100a); `_read_source`
    # drena stdin en TODOS los casos (tambien si no trae `source`), para no
    # dejar la tuberia del llamante a medias.
    source = _read_source()

    root = _resolve_root()
    # Salud y roles se OMITEN si fallan (WOT-2026-089e/098b); M4/M5 nunca se
    # omite, cae a su fallback. Todo lo ensambla `assemble_session_context`.
    context, failed = assemble_session_context(
        root, lambda budget: _load_context(root, source, budget)
    )
    # 161g (F1/3): arma `observe` si no habia centinela. Va DESPUES del
    # ensamblado y ANTES del print: fail-open, no toca el return ni el payload.
    _arm_espera_observe(root)
    warnings = [
        warning
        for warning in (
            _espera_sentinel_warning(root),
            _motor_pre_commit_containment_warning(root),
        )
        if warning
    ]
    warning = "\n\n".join(warnings)
    if warning:
        context = _with_espera_warning(context, warning)
        system_message = (
            "Memoria del proyecto no cargada en el arranque: ejecuta "
            "`python scripts/memory_context.py --bootstrap`.\n\n" + warning
            if failed
            else warning
        )
    else:
        system_message = (
            "Memoria del proyecto no cargada en el arranque: ejecuta "
            "`python scripts/memory_context.py --bootstrap`."
            if failed
            else None
        )
    _print_context_safely(
        context,
        system_message,
    )
    return 0


if __name__ == "__main__":
    # Fail-open absoluto: ni siquiera un fallo inesperado en `main()` puede
    # impedir que la sesion abra. Mismo esquema documentado y el imperativo
    # agnostico, nunca un contexto vacio mudo.
    try:
        sys.exit(main())
    except Exception:
        print(json.dumps(_payload(_LOAD_FAILED + "\n\n" + _EXPANSION_HINT)))
        sys.exit(0)
