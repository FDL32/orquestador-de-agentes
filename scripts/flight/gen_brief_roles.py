"""Generate and verify role briefs and closed role assignments.

Before: inputs and scalar values are supplied by the closed CLI contract.
During: declared inputs are reread, assignments are resolved, and one document is composed in memory.
After: the document is written by the shared writer or reported as a mismatch.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.flight.render_latido import (  # noqa: E402
    _TEMPLATE_MARKER_HEADER,
    _failure,
    _read_template_source,
    _resolve_handoff_dynamic_markers,
    _substitute_declared_markers,
    _template_roster_values,
    write_document,
)
from scripts.flight.resolver_asignacion import (  # noqa: E402
    load_declaration,
    resolve,
    resolve_panel_lentes_p34,
)
from scripts.flight.roster_role_key import resolve_orchestrator_role  # noqa: E402
from scripts.flight.thread_id import THREAD_ID_PATTERN  # noqa: E402
from scripts.prefix_resolver import _git_env_without_repo_identity  # noqa: E402


class BriefError(ValueError):
    """Carry ordered validation problems from one generation attempt."""


HELP_TIMEOUT_SECONDS = 30
TICKET_RE = re.compile(r"[A-Z]{2,5}-\d{4}-\d{3}[a-z]?")
SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")
HEX12_RE = re.compile(r"[0-9a-fA-F]{12}")
CODE_RE = re.compile(r"\d+(?:-\d+)?")
BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")
SESSION_RE = re.compile(r"[A-Za-z0-9._-]+")
ABS_RE = re.compile(r"(?:[A-Za-z]:/|/)")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f{}<>`|]")
ARRANQUE_MARKER_RE = re.compile(r"<([A-Z][A-Z0-9_]*)>")
P21_RE = re.compile(r"latido de la coordinadora cada ([1-9]\d*) minutos")
ARRANQUE_MANIFEST_RE = re.compile(r"MANIFIESTO_ARRANQUE_ROLES_(\d{8})\.md$")
ARRANQUE_CASCADE_LIMIT = 7
PROGRAM_NOTICE = (
    "Si una opcion falla, la chuleta es vieja: pide `--help` y avisa a la coordinadora."
)
OBJETIVO_PATTERN = re.compile(rf"ninguno|{TICKET_RE.pattern}(?:,{TICKET_RE.pattern})*")


def _entry(required: bool) -> dict[str, Any]:
    """Build one option declaration.

    Before: ``required`` states whether the option is mandatory for a type.
    During: store the declaration in the shared type table.
    After: return the normalized option metadata.
    """
    return {"required": required}


_COMMON_BRIEF = {
    "ficha": _entry(True),
    "flight_dir": _entry(True),
    "roster": _entry(False),
    "manifiesto": _entry(False),
    "plantilla": _entry(False),
    "template_sha12": _entry(False),
}
TIPOS = {
    "brief-im": {
        "options": {
            **_COMMON_BRIEF,
            "motor_root": _entry(True),
            "asignaciones": _entry(False),
            "ticket": _entry(True),
            "base": _entry(True),
            "flt": _entry(True),
        }
    },
    "brief-tr": {
        "options": {
            **_COMMON_BRIEF,
            "motor_root": _entry(True),
            "base": _entry(True),
            "codigo": _entry(True),
            "titulo": _entry(False),
            "destino_root": _entry(True),
            "python": _entry(True),
            "rama": _entry(True),
            "corte": _entry(True),
            "id_libre": _entry(True),
            "ids_ocupados": _entry(True),
            "dato": _entry(True),
            "entrega": _entry(True),
            "auditoria": _entry(False),
        }
    },
}
for _name in ("builder", "revisor", "lentes"):
    TIPOS[f"encargo-{_name}"] = {
        "options": {
            "ficha": _entry(True),
            "flight_dir": _entry(True),
            "roster": _entry(False),
            "manifiesto": _entry(False),
            "asignaciones": _entry(False),
            "ticket": _entry(True),
            "base": _entry(True),
            "flt": _entry(True),
            "entrega": _entry(True),
            "celda": _entry(True),
            "arbol": _entry(True),
            "commit": _entry(False),
        }
    }
TIPOS["encargo-builder"]["options"].pop("commit")
TIPOS["encargo-builder"]["options"]["parte"] = _entry(False)
TIPOS["encargo-lentes"]["options"]["lente"] = _entry(True)
TIPOS["arranque"] = {
    "options": {
        "in_code": _entry(True),
        "in_thread": _entry(True),
        "motor_root": _entry(True),
        "flight_dir": _entry(True),
        "ops_dir": _entry(True),
        "python": _entry(True),
        "monitor": _entry(True),
        "probe": _entry(True),
        "codex_home": _entry(True),
        "objetivo": _entry(False),
        "plantilla": _entry(False),
    }
}

ENTRADAS = {
    "brief-im": ("ficha", "manifiesto", "plantilla", "asignaciones"),
    "brief-tr": ("ficha", "manifiesto", "plantilla"),
    "encargo-builder": ("ficha", "manifiesto", "asignaciones"),
    "encargo-revisor": ("ficha", "manifiesto", "asignaciones"),
    "encargo-lentes": ("ficha", "manifiesto", "asignaciones"),
    "arranque": ("plantilla", "fila_p21"),
}

_ROUTE_VALUE = re.compile(r"(?:[A-Za-z]:/|/)[^\x00-\x1f{}<>`|]*")
_ROSTER_VALUE = re.compile(r"(?:[A-Za-z]:/|/).+ [0-9a-fA-F]{12}")
_FLT_VALUE = re.compile(
    r"(?![A-Za-z]:/|/)(?!.*(?:^|/)\.\.(?:/|$))[^\x00-\x1f{}<>`| ]+(?:/[^\x00-\x1f{}<>`| ]+)*"
)
_DATO_VALUE = re.compile(r"(?:[A-Za-z]:/|/)[^\x00-\x1f{}<>`|]* [0-9a-fA-F]{12}")
_DATE_VALUE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _value_schema(
    **fields: tuple[str, re.Pattern[str], bool],
) -> dict[str, tuple[str, re.Pattern[str], bool]]:
    """Build one typed value schema.

    Before: each field declares its scalar/list kind, text form and non-empty rule.
    During: preserve the declaration for the common header validator.
    After: return the immutable-by-convention schema mapping.
    """
    return fields


_COMMON_VALUES = {
    "base": ("str", SHA_RE, True),
    "ID_COORDINADORA": ("str", SESSION_RE, True),
    "HILO_COORDINADORA": ("str", re.compile(THREAD_ID_PATTERN), True),
    "roster": ("str", _ROSTER_VALUE, True),
}
VALORES = {
    "brief-im": _value_schema(
        **{
            **_COMMON_VALUES,
            "ticket": ("str", TICKET_RE, True),
            "flt": ("list", _FLT_VALUE, True),
            "flight_dir": ("str", _ROUTE_VALUE, True),
            "motor_root": ("str", _ROUTE_VALUE, True),
        }
    ),
    "brief-tr": _value_schema(
        **{
            **_COMMON_VALUES,
            "codigo": ("str", CODE_RE, True),
            "destino_root": ("str", _ROUTE_VALUE, True),
            "python": ("str", _ROUTE_VALUE, True),
            "rama": ("str", BRANCH_RE, True),
            "corte": ("str", re.compile(r"[1-9]\d*"), True),
            "id_libre": ("str", TICKET_RE, True),
            "ids_ocupados": ("list", TICKET_RE, False),
            "dato": ("list", _DATO_VALUE, True),
            "entrega": (
                "str",
                re.compile(r"(?:[A-Za-z]:/|/)[^\x00-\x1f{}<>`| ]*"),
                True,
            ),
            "flight_dir": ("str", _ROUTE_VALUE, True),
            "motor_root": ("str", _ROUTE_VALUE, True),
            "fecha": ("str", _DATE_VALUE, True),
            "auditoria": (
                "optional",
                re.compile(rf"ninguna|{_ROUTE_VALUE.pattern}"),
                True,
            ),
        }
    ),
}
for _name in ("encargo-builder", "encargo-revisor", "encargo-lentes"):
    _schema = {
        **_COMMON_VALUES,
        "ticket": ("str", TICKET_RE, True),
        "flt": ("list", _FLT_VALUE, True),
        "celda": ("str", re.compile(r"im|tr"), True),
        "arbol": ("str", _ROUTE_VALUE, True),
        "entrega": ("str", re.compile(r"(?:[A-Za-z]:/|/)[^\x00-\x1f{}<>`| ]*"), True),
    }
    if _name != "encargo-builder":
        _schema["commit"] = ("nullable", SHA_RE, False)
    if _name == "encargo-builder":
        _schema["parte"] = ("optional", re.compile(r"[1-9]\d?"), True)
    if _name == "encargo-lentes":
        _schema["lente"] = ("str", re.compile(r"[1-9]"), True)
    VALORES[_name] = _value_schema(**_schema)
VALORES["arranque"] = _value_schema(
    ID_COORDINADORA=("str", SESSION_RE, True),
    HILO_COORDINADORA=("str", re.compile(THREAD_ID_PATTERN), True),
    ID_SUPERVISORA=("str", SESSION_RE, True),
    HILO_SUPERVISORA=("str", re.compile(THREAD_ID_PATTERN), True),
    cascada=(
        "list",
        re.compile(rf"{SESSION_RE.pattern} \({THREAD_ID_PATTERN}\)"),
        True,
    ),
    roster=("str", _ROSTER_VALUE, True),
    motor_root=("str", _ROUTE_VALUE, True),
    flight_dir=("str", _ROUTE_VALUE, True),
    ops_dir=("str", _ROUTE_VALUE, True),
    python=("str", _ROUTE_VALUE, True),
    monitor=("str", _ROUTE_VALUE, True),
    probe=("str", _ROUTE_VALUE, True),
    codex_home=("str", _ROUTE_VALUE, True),
    objetivo=("str", OBJETIVO_PATTERN, True),
    HEAD_SHA=("str", HEX12_RE, True),
    RAMA_VUELO=("str", BRANCH_RE, True),
    CONSULT_MODE=("str", re.compile(r"off|observe|canary|block"), True),
    MANIFEST_PATH=(
        "str",
        re.compile(r"(?:[A-Za-z]:/|/).*/MANIFIESTO_ARRANQUE_ROLES_\d{8}\.md"),
        True,
    ),
    MANIFEST_SHA256=("str", re.compile(r"[0-9a-f]{64}"), True),
)
PROGRAMAS = {
    "brief-im": (
        ("scripts/ensemble_dispatch.py", "emit-nonce"),
        ("scripts/ensemble_dispatch.py", "loop-round"),
        ("scripts/flight/record_t3_lens.py", "record"),
        ("scripts/check_loop_execution.py", None),
    ),
    "brief-tr": (
        ("scripts/ensemble_dispatch.py", "emit-nonce"),
        ("scripts/flight/record_t3_lens.py", "record"),
    ),
    "encargo-builder": (),
    "encargo-revisor": (),
    "encargo-lentes": (),
    "arranque": (
        ("scripts/flight/drenaje_saliente.py", None),
        ("scripts/flight/registry_ops.py", "alta"),
        ("scripts/flight/registry_ops.py", "asiento"),
        ("scripts/flight/registry_ops.py", "traspaso"),
        ("scripts/flight/integrate_ticket.py", None),
        ("scripts/flight/rotate_coordinator_real.py", None),
        ("scripts/flight/ctx_tick.py", None),
        ("scripts/flight/render_latido.py", None),
        ("scripts/flight/user_msgs.py", None),
        ("scripts/flight/send_with_ledger.py", "record"),
    ),
}
LECTURA_POR_RUTA = {
    "brief-im": {
        "<motor>/prompts/orchestrator_launch_builder.md": {
            "cuando": "si vas a cambiar o discutir el contrato del Builder: su encargo ya sale hecho"
        },
        "<motor>/prompts/t3_role_session_relief.md": {"cuando": "al relevar tu sesion"},
        "<motor>/.agent/rules/common/memory_hierarchy.md": {
            "cuando": "si tocas la memoria"
        },
        "<motor>/prompts/vuelo_pilares_views/vista_IM.md": {
            "cuando": "al aplicar un pilar que citen el brief o la ficha"
        },
    },
    "brief-tr": {
        "<motor>/prompts/backlog_triage.md": {
            "cuando": "si el encargo es ordenar la cola"
        },
        "<motor>/prompts/backlog_admit.md": {"cuando": "si propones un alta"},
        "<motor>/prompts/_shared/finding_triage_protocol.md": {
            "cuando": "si propones un alta"
        },
        "<motor>/prompts/vuelo_pilares_views/vista_TR.md": {
            "cuando": "al fijar el carril o aplicar un pilar citado"
        },
        "<flight>/../../../collaboration/backlog.md": {
            "cuando": "cuando el encargo los nombre"
        },
        "<flight>/backlog_admission_recibos_fixed/": {
            "cuando": "cuando el encargo los nombre"
        },
    },
}

AUDITORIA_FUENTES = {
    "proceso": {
        "ruta": "prompts/repo_audit_multiagent.md",
        "lectura": "entero",
        "motivo": "Es el proceso que vas a seguir.",
    },
    "ensemble": {
        "ruta": "prompts/ensemble_loop.md",
        "lectura_36": "solo el apartado 3.6",
        "lectura_5": "y el apartado 5",
        "motivo": "Fijan el minimo de lentes y que se comprueba en cada ronda.",
        "apartados": {
            "auditoria_apartado_3_6": ("### 3.6 ", 3),
            "auditoria_apartado_5": ("## 5. ", 2),
        },
    },
    "p13": {
        "ruta": ".agent/rules/common/vuelo_pilares.md",
        "lectura": "solo la fila P13",
        "motivo": "Es la regla de las retrospectivas.",
    },
    "anterior": {
        "lectura": "sus recomendaciones, que buscas tu y no el generador; lo demas de la carpeta es CONSULTA",
        "motivo": "Lo ya dicho no se presenta como nuevo.",
    },
}
AUDITORIA_ENTRADAS = (
    "auditoria_proceso",
    "auditoria_apartado_3_6",
    "auditoria_apartado_5",
    "auditoria_p13",
)


def _today() -> str:
    """Return the current UTC date in ISO form."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _sha12(path: Path) -> str:
    """Return the first twelve characters of the exact byte hash."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _slash(value: Path | str) -> str:
    """Normalize path separators for portable document text."""
    return str(value).replace("\\", "/")


def _read(path: Path, label: str) -> str:
    """Read UTF-8 input while retaining its diagnostic label."""
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise BriefError([f"{label}: {exc}"]) from exc


def _failure_from(exc: Exception) -> list[str]:
    """Convert expected exceptions to ordered CLI diagnostics."""
    if isinstance(exc, BriefError) and exc.args and isinstance(exc.args[0], list):
        return exc.args[0]
    return [str(exc)]


def _path(
    value: str, option: str, *, file: bool = False, directory: bool = False
) -> Path:
    """Validate an absolute path and its requested filesystem kind."""
    normalized = _slash(value)
    if (
        CONTROL_RE.search(normalized)
        or "-->" in normalized
        or not ABS_RE.match(normalized)
    ):
        raise BriefError([f"--{option} tiene una forma invalida"])
    result = Path(normalized)
    if file and not result.is_file():
        raise BriefError([f"--{option} no existe: {value}"])
    if directory and not result.is_dir():
        raise BriefError([f"--{option} no existe: {value}"])
    return result


def _header(
    tipo: str, entradas: dict[str, dict[str, str]], valores: dict[str, Any]
) -> str:
    """Compose the exact generated header."""
    payload = json.dumps(
        {"tipo": tipo, "entradas": entradas, "valores": valores},
        ensure_ascii=True,
        sort_keys=True,
    )
    return f"ESTADO: VIGENTE\n<!-- GENERADO por gen_brief_roles.py; Fuente: {payload} -->\n\n"


def _manifest_block(text: str, title: str, stop: str = "## ") -> str:
    """Extract one unique manifest block by literal title."""
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if line.startswith(title)]
    if len(starts) != 1:
        raise BriefError([f"titulo ausente o repetido: {title}"])
    end = len(lines)
    for index in range(starts[0] + 1, len(lines)):
        if lines[index].startswith(stop):
            end = index
            break
    return "\n".join(lines[starts[0] : end])


def _route(value: str, motor: Path, flight: Path) -> str:
    """Expand manifest roots and normalize parent segments."""
    expanded = value.replace("<motor>", _slash(motor)).replace(
        "<flight>", _slash(flight)
    )
    return _slash(Path(expanded).resolve())


def _packages(text: str, tipo: str) -> list[str]:
    """Read the selected package table and retain its first route occurrence."""
    heading = "### IM" if tipo == "brief-im" else "### TR"
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if line == heading]
    if len(starts) != 1:
        raise BriefError([f"titulo ausente o repetido: {heading}"])
    routes: list[str] = []
    table = False
    for line in lines[starts[0] + 1 :]:
        if line.startswith("### ") or line.startswith("## "):
            break
        if line.startswith("| artefacto"):
            table = True
            continue
        if not table or not line.startswith("|"):
            continue
        cells = [item.strip() for item in line.strip("|").split("|")]
        if len(cells) != 3:
            raise BriefError([f"fila invalida en {heading}"])
        route, note = cells[1].replace("`", ""), cells[2]
        if (
            not route.strip("-")
            or "NO EXISTE" in note
            or route.startswith("<flight>/diseno/BRIEF_IM_<")
            or route.startswith("<flight>/diseno/BRIEF_TR_<")
            or route.endswith("BRIEF_IM_PLANTILLA.md")
            or route.endswith("BRIEF_TR_PLANTILLA.md")
            or route in routes
        ):
            continue
        routes.append(route)
    return routes


def _reading(
    tipo: str,
    manifest: Path,
    text: str,
    ficha: Path,
    motor: Path,
    flight: Path,
    audit_entries: dict[str, dict[str, str]] | None = None,
    audit_previous: str | None = None,
) -> tuple[str, list[str]]:
    """Compose the LECTURA section and collect unclassified-row warnings."""
    warnings: list[str] = []
    mandatory: list[tuple[str, str]] = []
    consultation: list[tuple[str, str]] = []
    for raw in _packages(text, tipo):
        policy = LECTURA_POR_RUTA[tipo].get(raw)
        resolved = _route(raw, motor, flight)
        if policy is None:
            warnings.append(f"fila sin clasificar: {resolved}")
            consultation.append((resolved, "sin clasificar"))
        elif policy.get("obligatoria"):
            if not str(policy.get("motivo", "")).strip():
                raise BriefError([f"fila obligatoria sin motivo: {raw}"])
            mandatory.append((resolved, policy["motivo"]))
        else:
            consultation.append((resolved, policy["cuando"]))
    lines = [
        "## LECTURA",
        "",
        f"Paquete del puesto: manifiesto `{_slash(manifest.resolve())}` sha12 {_sha12(manifest)}.",
        "",
        "OBLIGATORIA, entera y antes de hacer nada:",
        "- Este brief.",
        f"- `{_slash(ficha.resolve())}` sha12 {_sha12(ficha)}: fija el que.",
    ]
    lines.extend(f"- `{path}`: {reason}" for path, reason in mandatory)
    if audit_entries is not None:
        process = audit_entries["auditoria_proceso"]
        process_config = AUDITORIA_FUENTES["proceso"]
        lines.append(
            f"- `{process['ruta']}` sha12 {process['sha12']}: {process_config['lectura']}. Motivo: {process_config['motivo']}"
        )
        section_36 = audit_entries["auditoria_apartado_3_6"]
        section_5 = audit_entries["auditoria_apartado_5"]
        ensemble_config = AUDITORIA_FUENTES["ensemble"]
        lines.append(
            f"- `{section_36['ruta']}`: {ensemble_config['lectura_36']} (sha12 {section_36['sha12']}) "
            f"{ensemble_config['lectura_5']} (sha12 {section_5['sha12']}). Motivo: {ensemble_config['motivo']}"
        )
        p13 = audit_entries["auditoria_p13"]
        p13_config = AUDITORIA_FUENTES["p13"]
        lines.append(
            f"- `{p13['ruta']}`: {p13_config['lectura']} (sha12 {p13['sha12']}). Motivo: {p13_config['motivo']}"
        )
        previous = audit_previous or "ninguna"
        if previous == "ninguna":
            lines.append(
                "- Auditoria anterior: ninguna. La coordinadora declara que no hay auditoria anterior; "
                "di en tu entrega con que busqueda lo has comprobado. Motivo: "
                f"{AUDITORIA_FUENTES['anterior']['motivo']}"
            )
        else:
            lines.append(
                f"- `{previous}` (sin sha12: es una carpeta): {AUDITORIA_FUENTES['anterior']['lectura']}. "
                f"Motivo: {AUDITORIA_FUENTES['anterior']['motivo']}"
            )
    lines.extend(["", "CONSULTA:"])
    lines.extend(f"- `{path}`; cuando: {when}" for path, when in consultation)
    measure = (
        "IM: de 167 sesiones leyeron los cuatro documentos fijos del paquete 36, 0, 0 y 26"
        if tipo == "brief-im"
        else "TR: de 38 sesiones leyeron los cinco suyos 0, 1, 1, 4 y 1"
    )
    lines.append(
        "\nDECLARACION DE NO LECTURA: AGENTS.md manda leer entero lo que enlaza un prompt salvo declararlo antes; los documentos de CONSULTA, y los que la plantilla solo nombra, no se leen al empezar; Motivo: medido el 2026-12-23, "
        + measure
        + "; Riesgo: trabajar sin una clausula de esos documentos; cada uno se abre ENTERO antes de producir algo que se mida contra el."
    )
    if audit_entries is not None:
        lines[-1] += (
            " En `prompts/ensemble_loop.md` solo se leen al empezar los apartados 3.6 y 5, "
            "y en `.agent/rules/common/vuelo_pilares.md` solo la fila P13; el motivo, el riesgo "
            "y la obligacion de abrirlos ENTEROS antes de producir algo que se mida contra ellos valen igual para estos dos."
        )
    return "\n".join(lines), warnings


def _help(program: tuple[str, str | None]) -> tuple[str, str]:
    """Run one declared program help command and capture its usage."""
    script, subcommand = program
    label = f"{script} {subcommand or ''}".strip()
    path = ROOT / script
    if not path.is_file():
        raise BriefError([f"guion {label} ausente"])
    command = (
        [sys.executable, str(path)] + ([subcommand] if subcommand else []) + ["--help"]
    )
    env = os.environ.copy()
    env.update({"COLUMNS": "120", "NO_COLOR": "1", "PYTHONUTF8": "1"})
    try:
        result = subprocess.run(  # noqa: S603
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=HELP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BriefError([f"guion {label}: {exc}"]) from exc
    if result.returncode != 0:
        raise BriefError([f"guion {label} rc {result.returncode}"])
    usage: list[str] = []
    found = False
    for line in (result.stdout + result.stderr).splitlines():
        if line.startswith("usage:"):
            found = True
        if found:
            if not line.strip():
                break
            usage.append(line.strip())
    if not usage:
        raise BriefError([f"guion {label} sin usage:"])
    return " ".join(" ".join(usage).split()), _sha12(path)


def _programs(tipo: str) -> tuple[str, dict[str, dict[str, str]]]:
    """Compose current program help and program input entries."""
    if not PROGRAMAS[tipo]:
        return "", {}
    lines = [
        "## PROGRAMAS",
        "",
        PROGRAM_NOTICE,
        "",
    ]
    entries: dict[str, dict[str, str]] = {}
    for script, subcommand, usage, digest in _program_details(tipo):
        key = f"programa:{script}" + (f" {subcommand}" if subcommand else "")
        entries[key] = {"ruta": script, "sha12": digest}
        label = f"{script} {subcommand}" if subcommand else script
        lines.append(f"- {label} sha12 {digest}: `{usage}`")
    return "\n".join(lines), entries


def _program_details(tipo: str) -> list[tuple[str, str, str, str]]:
    """Collect the live help, digest and labels for a program table.

    Before: ``tipo`` names a declared program inventory.
    During: invoke the existing help reader once per program and normalize its label.
    After: return script, subcommand, usage and digest tuples in declaration order.
    """
    details = []
    for script, subcommand in PROGRAMAS[tipo]:
        usage, digest = _help((script, subcommand))
        details.append((script, subcommand or "", usage, digest))
    return details


def _sha12_line(line: str) -> str:
    """Hash one UTF-8 line without its line ending."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:12]


def _audit_lines(text: str) -> list[tuple[str, bool]]:
    """Return all Markdown lines with their fence state.

    Before: ``text`` is one audit source read as UTF-8.
    During: toggle fence state once while retaining every source line.
    After: return ``(line, inside_fence)`` pairs for structural matching and hashing.
    """
    lines: list[tuple[str, bool]] = []
    fenced = False
    for line in text.splitlines():
        inside = fenced
        lines.append((line, inside))
        if line.startswith(("```", "~~~")):
            fenced = not fenced
    return lines


def _audit_section(
    lines: list[tuple[str, bool]], title: str, stop_levels: int, source: Path
) -> str:
    """Extract one unique section while hashing its fenced lines too."""
    starts = [
        index
        for index, (line, inside) in enumerate(lines)
        if not inside and line.startswith(title)
    ]
    if len(starts) != 1:
        raise BriefError([f"{_slash(source)}: titulo ausente o repetido: {title}"])
    end = len(lines)
    for index in range(starts[0] + 1, len(lines)):
        line, inside = lines[index]
        match = re.match(r"^(#+)\s", line)
        if not inside and match and len(match.group(1)) <= stop_levels:
            end = index
            break
    return "\n".join(line for line, _ in lines[starts[0] : end])


def _audit_row(lines: list[tuple[str, bool]], prefix: str, source: Path) -> str:
    """Extract one unique table row from unfenced Markdown lines."""
    matches = [line for line, inside in lines if not inside and line.startswith(prefix)]
    if len(matches) != 1:
        raise BriefError([f"{_slash(source)}: fila ausente o repetida: {prefix}"])
    return matches[0]


def _audit_source_entries(motor: Path) -> dict[str, dict[str, str]]:
    """Reread and hash the four configured audit sources.

    Before: ``motor`` is the selected motor root.
    During: read only the declared full file, section, row, and directory values.
    After: return the four header entries in their stable order.
    """
    result: dict[str, dict[str, str]] = {}
    process = motor / AUDITORIA_FUENTES["proceso"]["ruta"]
    result["auditoria_proceso"] = {
        "ruta": _slash(process.resolve()),
        "sha12": _sha12(process),
    }
    ensemble = motor / AUDITORIA_FUENTES["ensemble"]["ruta"]
    ensemble_text = _read(ensemble, "auditoria")
    ensemble_lines = _audit_lines(ensemble_text)
    apartados = AUDITORIA_FUENTES["ensemble"]["apartados"]
    title_36, level_36 = apartados["auditoria_apartado_3_6"]
    title_5, level_5 = apartados["auditoria_apartado_5"]
    section_36 = _audit_section(ensemble_lines, title_36, level_36, ensemble)
    section_5 = _audit_section(ensemble_lines, title_5, level_5, ensemble)
    result["auditoria_apartado_3_6"] = {
        "ruta": _slash(ensemble.resolve()),
        "sha12": hashlib.sha256(section_36.encode("utf-8")).hexdigest()[:12],
    }
    result["auditoria_apartado_5"] = {
        "ruta": _slash(ensemble.resolve()),
        "sha12": hashlib.sha256(section_5.encode("utf-8")).hexdigest()[:12],
    }
    pillars = motor / AUDITORIA_FUENTES["p13"]["ruta"]
    pillar_lines = _audit_lines(_read(pillars, "auditoria"))
    result["auditoria_p13"] = {
        "ruta": _slash(pillars.resolve()),
        "sha12": _sha12_line(_audit_row(pillar_lines, "| P13 |", pillars)),
    }
    return result


def _read_p21(path: Path) -> tuple[int, str]:
    """Read the unique P21 row and return its cadence and exact text."""
    lines = _read(path, "P21").splitlines()
    matches = [line for line in lines if line.startswith("| P21 |")]
    if len(matches) != 1:
        raise BriefError([f"P21: se requiere exactamente una fila, hay {len(matches)}"])
    phrase_matches = list(P21_RE.finditer(matches[0]))
    if len(phrase_matches) != 1:
        raise BriefError(
            [
                "P21: la frase latido de la coordinadora cada N minutos debe aparecer una vez"
            ]
        )
    return int(phrase_matches[0].group(1)), matches[0]


def _arranque_template(template: Path) -> tuple[str, list[str]]:
    """Read ARRANQUE's angle-bracket declaration and preserve its source text."""
    text = _read(template, "plantilla")
    first = text.splitlines()[0] if text.splitlines() else ""
    marker_match = _TEMPLATE_MARKER_HEADER.fullmatch(first)
    if marker_match is None:
        raise BriefError(["plantilla sin cabecera de marcadores declarados"])
    declared = ARRANQUE_MARKER_RE.findall(marker_match.group(1))
    if not declared:
        raise BriefError(["plantilla sin marcadores declarados"])
    return text.replace("\r\n", "\n").replace("\r", "\n"), declared


def _registry_sessions(path: Path) -> list[dict[str, Any]]:
    """Load and validate the session registry's list-shaped contract."""
    try:
        data = json.loads(_read(path, "registro"))
    except json.JSONDecodeError as exc:
        raise BriefError([f"registro ilegible: {exc}"]) from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        raise BriefError(["registro invalido: sessions debe ser una lista"])
    result = []
    for index, item in enumerate(data["sessions"]):
        if not isinstance(item, dict):
            raise BriefError([f"registro invalido: sessions[{index}] no es un objeto"])
        result.append(item)
    return result


def _arranque_identity(  # noqa: C901
    data: dict[str, Any],
    sessions: list[dict[str, Any]],
    orchestrator_key: str,
    code: str,
    thread: str,
) -> tuple[bool, list[str]]:
    """Resolve identity state and detect collisions across roster and registry."""
    active = data["active_roles"]
    entries: list[tuple[str, dict[str, Any], str]] = []
    for key in (orchestrator_key, "supervisor", "ancestro_directo"):
        if key in active:
            if not isinstance(active[key], dict):
                raise BriefError([f"roster invalido: {key} no es un objeto"])
            entries.append(("roster", active[key], key))
    for index, item in enumerate(data["cadena_contexto"]):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("session_code"), str)
            or not isinstance(item.get("threadId"), str)
        ):
            raise BriefError(
                [
                    f"roster invalido: cadena_contexto[{index}] requiere session_code y threadId"
                ]
            )
        entries.append(("roster", item, f"cadena_contexto[{index}]"))
    entries.extend(("registro", item, "sessions") for item in sessions)
    for source, item, location in entries:
        item_code, item_thread = (
            item.get("session_code", item.get("code")),
            item.get("threadId"),
        )
        if source == "registro" and (
            not isinstance(item_code, str) or not isinstance(item_thread, str)
        ):
            continue
        if item_code == code and item_thread != thread:
            raise BriefError(
                [f"{source}: el codigo {code} tiene otro hilo en {location}"]
            )
        if item_thread == thread and item_code != code:
            raise BriefError(
                [f"{source}: el hilo {thread} tiene otro codigo en {location}"]
            )
    roster_match = next(
        (
            (item, key)
            for source, item, key in entries
            if source == "roster"
            and item.get("session_code") == code
            and item.get("threadId") == thread
        ),
        None,
    )
    if roster_match:
        if roster_match[1] != orchestrator_key:
            raise BriefError([f"roster: la sesion {code} ya fue relevada"])
        return True, []
    registry_match = next(
        (
            item
            for source, item, _ in entries
            if source == "registro"
            and item.get("code") == code
            and item.get("threadId") == thread
        ),
        None,
    )
    if registry_match:
        status = registry_match.get("status")
        if isinstance(status, str) and status.startswith("PENDIENTE"):
            return False, []
        raise BriefError([f"registro: status de {code}: {status}"])
    return False, [f"par no consta en roster ni registro: {code} ({thread})"]


def _arranque_predecessor(
    roster_data: dict[str, Any],
    roster_path: Path,
    sessions: list[dict[str, Any]],
    orchestrator_key: str,
    orchestrator: dict[str, Any],
    supervisor: dict[str, Any],
) -> None:
    """Require the orchestrator predecessor to be the supervisor in every phase."""
    predecessor = orchestrator.get("predecessor_threadId")
    predecessor_code = predecessor or "ausente"
    all_entries = (
        [
            item
            for item in roster_data["active_roles"].values()
            if isinstance(item, dict)
        ]
        + [
            item
            for item in roster_data.get("cadena_contexto", [])
            if isinstance(item, dict)
        ]
        + sessions
    )
    for item in all_entries:
        if predecessor is not None and item.get("threadId") == predecessor:
            predecessor_code = item.get("session_code", item.get("code", "ausente"))
            break
    if predecessor != supervisor.get("threadId"):
        raise BriefError(
            [
                f"predecessor_threadId no casa: {predecessor_code} y {supervisor.get('session_code', 'ausente')} en {_slash(roster_path)}"
            ]
        )


def _load_arranque_roster(  # noqa: C901
    path: Path, flight: Path
) -> tuple[dict[str, Any], str, dict[str, Any], dict[str, Any]]:
    """Read and validate the ARRANQUE roster once.

    Before: ``path`` points to the roster and ``flight`` is its owning directory.
    During: validate the root, active roles, context entries and flight identity.
    After: return the roster, the resolved orchestrator key, and both live roles.
    """
    try:
        data = json.loads(_read(path, "roster"))
    except json.JSONDecodeError as exc:
        raise BriefError([f"roster ilegible: {exc}"]) from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("active_roles"), dict)
        or not isinstance(data.get("cadena_contexto"), list)
    ):
        raise BriefError(["roster invalido: raiz, active_roles o cadena_contexto"])
    try:
        orchestrator_key = resolve_orchestrator_role(data["active_roles"])
    except (TypeError, ValueError) as exc:
        raise BriefError([f"roster invalido: {exc}"]) from exc
    if not orchestrator_key or not isinstance(
        data["active_roles"].get("supervisor"), dict
    ):
        raise BriefError(["roster invalido: falta orquestador o supervisor"])
    role_items = [
        (
            f"active_roles.{orchestrator_key}",
            data["active_roles"].get(orchestrator_key),
        ),
        ("active_roles.supervisor", data["active_roles"].get("supervisor")),
    ]
    if "ancestro_directo" in data["active_roles"]:
        role_items.append(
            ("active_roles.ancestro_directo", data["active_roles"]["ancestro_directo"])
        )
    role_items.extend(
        [
            (f"cadena_contexto[{index}]", item)
            for index, item in enumerate(data["cadena_contexto"])
        ]
    )
    for location, item in role_items:
        if not isinstance(item, dict):
            raise BriefError([f"roster invalido: objeto ausente en {location}"])
        for field in ("session_code", "threadId"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise BriefError(
                    [f"roster invalido: {field} ausente o vacio en {location}"]
                )
    if data.get("flight_id") != flight.name:
        raise BriefError([f"flight_id no coincide con {flight.name}"])
    return (
        data,
        orchestrator_key,
        data["active_roles"][orchestrator_key],
        data["active_roles"]["supervisor"],
    )


def _quote_arranque(value: str) -> str:
    """Quote an ARRANQUE command argument only when it contains spaces."""
    return f'"{value}"' if " " in value else value


def _compose_arranque(
    rutas: dict[str, Path], valores: dict[str, Any], entries: dict[str, dict[str, str]]
) -> tuple[str, list[str]]:
    """Compose ARRANQUE from supplied values and reread-only sources."""
    source, declared = _arranque_template(rutas["plantilla"])
    marker_values = {
        "ROL": "coordinadora",
        "VUELO_ID": Path(valores["flight_dir"]).name,
        "ID_SUPERVISORA": valores["ID_SUPERVISORA"],
        "HILO_SUPERVISORA": valores["HILO_SUPERVISORA"],
        "ID_COORDINADORA": valores["ID_COORDINADORA"],
        "HILO_COORDINADORA": valores["HILO_COORDINADORA"],
        "ID_PROPIO": valores["ID_COORDINADORA"],
        "HILO_PROPIO": valores["HILO_COORDINADORA"],
        "CASCADA_CONTEXTO": ", ".join(valores["cascada"]),
        "MOTOR_ROOT": valores["motor_root"],
        "FLIGHT_DIR": valores["flight_dir"],
        "OPS_DIR": valores["ops_dir"],
        "PYTHON": valores["python"],
        "CADENCIA_MIN": str(_read_p21(rutas["fila_p21"])[0]),
        "COMANDO_CUPO_OPCIONAL": " ".join(
            _quote_arranque(value)
            for value in (
                valores["python"],
                f"{valores['motor_root']}/scripts/flight/quota_tick.py",
                "--flight-dir",
                valores["flight_dir"],
                "--monitor",
                valores["monitor"],
                "--probe",
                valores["probe"],
                "--codex-home",
                valores["codex_home"],
            )
        ),
        "HEAD_SHA": valores["HEAD_SHA"],
        "RAMA_VUELO": valores["RAMA_VUELO"],
        "OBJETIVO_TEXTO": valores["objetivo"],
        "CONSULT_MODE": valores["CONSULT_MODE"],
        "MANIFEST_PATH": valores["MANIFEST_PATH"],
        "MANIFEST_SHA256": valores["MANIFEST_SHA256"],
    }
    used = set(re.findall(r"\{\{([A-Z][A-Z0-9_]*)\}\}", source))
    missing_declared = sorted(name for name in declared if name not in marker_values)
    if missing_declared:
        raise BriefError([f"marcador sin valor: {missing_declared[0]}"])
    undeclared = sorted(used - set(declared))
    if undeclared:
        raise BriefError([f"marcador no declarado: {undeclared[0]}"])
    rendered, substitution_problems = _substitute_declared_markers(
        source, declared, marker_values
    )
    if substitution_problems:
        raise BriefError(substitution_problems)
    details = _program_details("arranque")
    date_match = ARRANQUE_MANIFEST_RE.search(valores["MANIFEST_PATH"])
    if date_match is None:
        raise BriefError(["MANIFEST_PATH: fecha invalida"])
    try:
        day = datetime.strptime(date_match.group(1), "%Y%m%d").date()
    except ValueError as exc:
        raise BriefError([f"MANIFEST_PATH: fecha invalida ({exc})"]) from exc
    expiry = (day + timedelta(days=1)).isoformat()
    addendum = [
        f"- fuente: {PROGRAM_NOTICE} scripts/flight/gen_brief_roles.py:1 | dueno: gen_brief_roles.py | fecha de alta: {day.isoformat()} | caducidad o ticket de promocion: {expiry}"
    ]
    for script, subcommand, usage, digest in details:
        label = f"{script} {subcommand}".strip()
        addendum.append(
            f"- fuente: {usage.replace('|', '/')} sha12 {digest} {script}:1 | dueno: gen_brief_roles.py | fecha de alta: {day.isoformat()} | caducidad o ticket de promocion: {expiry}"
        )
        entries[f"programa:{label}"] = {"ruta": script, "sha12": digest}
    body = rendered.rstrip() + "\n\n" + "\n".join(addendum) + "\n"
    return body, []


def _dato_line(value: str) -> str:
    """Format one stored partida as route plus its explicit digest label."""
    route, digest = value.rsplit(" ", 1)
    return f"{route} sha12 {digest}"


def _title(text: str) -> str:
    """Extract the first safe markdown title outside a code fence."""
    fenced = False
    for line in text.splitlines():
        if line.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and line.startswith("# "):
            title = line[2:].strip()
            if not title or any(token in title for token in ("{{", "}}", "-->")):
                raise BriefError(["--titulo: titulo invalido en la ficha"])
            return title
    raise BriefError(["--titulo: el documento que manda no tiene un titulo valido"])


def _input_entries(tipo: str, routes: dict[str, Path]) -> dict[str, dict[str, str]]:
    """Hash exactly the reread input routes required by one type."""
    names = ENTRADAS[tipo]
    digesters = {"fila_p21": lambda path: _sha12_line(_read_p21(path)[1])}
    return {
        name: {
            "ruta": _slash(path.resolve()),
            "sha12": digesters[name](path) if name in digesters else _sha12(path),
        }
        for name, path in routes.items()
        if name in names
    }


def _ficha_pairs(text: str) -> list[tuple[str, str]]:
    """Return the (family, model) pairs the ficha declares as author and reviewer.

    Before: ``text`` is the whole ficha.
    During: reuse the parser and the family table of ``check_family``.
    After: return both pairs, or raise ``ValueError`` if they cannot be read.
    """
    from scripts.check_loop_execution import model_family
    from scripts.ensemble_dispatch import MODEL_FAMILY_MAP
    from scripts.flight.integrate_ticket import parse_ficha_models

    declared = parse_ficha_models(text)
    return [
        (model_family(backend, model, MODEL_FAMILY_MAP), model)
        for backend, model in (declared["autor"], declared["revisor"])
    ]


def _assignment_roles(path: Path, ficha: str) -> dict[str, Any]:
    """Resolve the IM author, reviewer and P34 panel once.

    Before: ``path`` names a valid agents declaration; ``ficha`` is the text of the ficha.
    During: resolve the two IM roles and their panel; the models the ficha
        declares are excluded too, because ``check_family`` judges by them.
    After: return shared assignment data and ``notices`` for the coordinator.
    """
    document, assignments = load_declaration(path)
    backends = document.get("ensemble_registry", {}).get("backend_keys", {})
    author = resolve(assignments, "im.builder", backends)["info"]
    reviewer = resolve(assignments, "im.revisor", backends)["info"]

    def panel_for(others: list[tuple[str, str]]) -> dict[str, Any]:
        """Resolve the panel excluding the (family, model) pairs in ``others``."""
        return resolve_panel_lentes_p34(
            assignments,
            backends,
            author["familia"],
            reviewer["familia"],
            celda="im",
            autor_modelo=author["model"],
            revisor_modelo=reviewer["model"],
            otros_revisores=others,
        )

    panel = panel_for([])
    lens_notice = ""
    notices = []
    try:
        declared = _ficha_pairs(ficha)
    except ValueError as exc:
        notices.append(f"AVISO lentes: no comparadas con la ficha ({exc})")
    else:
        usual = [item["info"]["model"] for item in panel.values()]
        panel = panel_for(declared)
        chosen = [item["info"]["model"] for item in panel.values()]
        dropped = [model for model in usual if model not in chosen]
        if dropped:
            lens_notice = (
                f"AVISO lentes: {', '.join(dropped)} no vale para esta ficha, que "
                f"declara autor {declared[0][1]} y revisor {declared[1][1]}; "
                f"usa {', '.join(chosen)} (alta: --lentes-previstas-motivo "
                "familia_autor; lanzamiento: recibo de reserva)"
            )
            notices.append(lens_notice)
    return {
        "author": author,
        "reviewer": reviewer,
        "panel": panel,
        "lens_notice": lens_notice,
        "notices": notices,
    }


def _resolve_pair(
    path: Path, author_post: str, reviewer_post: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve only the writer and reviewer used by one assignment cell.

    Before: the cell declaration is available at ``path``.
    During: load its registry and resolve the two requested posts only.
    After: return writer and reviewer metadata without resolving a panel.
    """
    document, assignments = load_declaration(path)
    backends = document.get("ensemble_registry", {}).get("backend_keys", {})
    writer = resolve(assignments, author_post, backends)["info"]
    reviewer = resolve(assignments, reviewer_post, backends)["info"]
    return writer, reviewer


def _compose_brief_im(
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose the IM brief from its template and manifest package table."""
    manifest = _read(rutas["manifiesto"], "manifiesto ilegible")
    source, _digest, declared = _read_template_source(rutas["plantilla"])
    source = source.replace("\r\n", "\n")
    if not source:
        raise BriefError(declared)
    roles = _assignment_roles(
        rutas["asignaciones"], _read(rutas["ficha"], "ficha ilegible")
    )
    marker_values = {
        "TICKET": valores["ticket"],
        "BASE_MOTOR": valores["base"],
        "FLT": "\n".join(f"- {item}" for item in valores["flt"]),
        "FICHA_SHA12": f"{_slash(rutas['ficha'].resolve())} sha12 {_sha12(rutas['ficha'])}",
        "CO": f"{valores['ID_COORDINADORA']} ({valores['HILO_COORDINADORA']})",
        "LENTES": "; ".join(
            f"{item['info']['familia']} {item['info']['model']} ({item['info'].get('backend_key')})"
            for item in roles["panel"].values()
        )
        + (f". {roles['lens_notice']}" if roles["lens_notice"] else ""),
    }
    body, problems = _substitute_declared_markers(source, declared, marker_values)
    if problems:
        raise BriefError(problems)
    reading, warnings = _reading(
        "brief-im",
        rutas["manifiesto"],
        manifest,
        rutas["ficha"],
        Path(valores["motor_root"]),
        Path(valores["flight_dir"]),
    )
    warnings = [*roles["notices"], *warnings]
    program, program_entries = _programs("brief-im")
    entries.update(program_entries)
    parts = [reading, body.rstrip()]
    if program:
        parts.append(program)
    return "\n\n".join(parts).rstrip() + "\n", warnings


def _audit_block(entrega: str, codigo: str) -> str:
    """Compose the restricted audit handoff block for a TR brief.

    Before: ``entrega`` is an existing directory inside the flight and ``codigo``
    is the TR code accepted by the CLI.
    During: state the first action and the three exact template restrictions.
    After: return one self-contained ``## AUDITORIA`` Markdown section.
    """
    return "\n".join(
        [
            "## AUDITORIA",
            "",
            "PRIMERA ACCION: leido este brief y antes de leer nada mas, crea un fichero en la ruta de entrega CON LA HERRAMIENTA DE ESCRITURA (no con una orden de consola). Si la rechaza: parar y mandar BLOQUEO a la coordinadora con el error literal.",
            f"La ruta de entrega es `{_slash(entrega)}`. Solo para esa carpeta manda sobre: «Escribe SOLO bajo la ruta absoluta de tu worktree»; «UNICO sitio donde escribis» (`tests/sandbox/tr{codigo}/`, que queda para borradores); «D, V, M, backlog.md y memoria: SOLO LECTURA».",
            "Fuera de esa carpeta el destino sigue siendo SOLO LECTURA.",
        ]
    )


def _compose_brief_tr(
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose the TR brief and append the literal common protocol block."""
    manifest = _read(rutas["manifiesto"], "manifiesto ilegible")
    source, _digest, declared = _read_template_source(rutas["plantilla"])
    source = source.replace("\r\n", "\n")
    if not source:
        raise BriefError(declared)
    title = _title(_read(rutas["ficha"], "ficha ilegible"))
    marker_values = {
        "VUELO_ID": Path(valores["flight_dir"]).name,
        "TR_CODIGO": valores["codigo"],
        "TR_TITULO": title,
        "CO_CODIGO": valores["ID_COORDINADORA"],
        "CO_THREAD_ID": valores["HILO_COORDINADORA"],
        "MOTOR_ROOT": valores["motor_root"],
        "DESTINO_ROOT": valores["destino_root"],
        "FLIGHT_DIR": valores["flight_dir"],
        "PYTHON": valores["python"],
        "FECHA_EMISION": valores["fecha"],
        "RAMA_TR": valores["rama"],
        "BASE_MEDIDA": valores["base"],
        "CORTE_MINUTOS": valores["corte"],
        "ID_LIBRE": valores["id_libre"],
        "IDS_OCUPADOS": ", ".join(valores["ids_ocupados"]) or "ninguno",
        "DATOS_DE_PARTIDA": "\n".join(
            f"- {_dato_line(item)}" for item in valores["dato"]
        ),
        "INSTRUCCION_ENTREGA": f"Entrega en `{valores['entrega']}` y avisa a la coordinadora con la ruta y el sha12, nunca con el contenido.",
    }
    body, problems = _substitute_declared_markers(source, declared, marker_values)
    if problems:
        raise BriefError(problems)
    audit_entries = (
        _audit_source_entries(Path(valores["motor_root"]))
        if "auditoria" in valores
        else None
    )
    if audit_entries is not None:
        entries.update(audit_entries)
    reading, warnings = _reading(
        "brief-tr",
        rutas["manifiesto"],
        manifest,
        rutas["ficha"],
        Path(valores["motor_root"]),
        Path(valores["flight_dir"]),
        audit_entries,
        valores.get("auditoria"),
    )
    program, program_entries = _programs("brief-tr")
    entries.update(program_entries)
    _manifest_block(manifest, "## Medicion por componente del arranque")
    parts = [reading]
    if audit_entries is not None:
        parts.append(_audit_block(valores["entrega"], valores["codigo"]))
    parts.extend(
        [
            body.rstrip(),
            _manifest_block(
                manifest, "## B. Comunes", "## Medicion por componente del arranque"
            ),
        ]
    )
    if program:
        parts.append(program)
    return "\n\n".join(parts).rstrip() + "\n", warnings


ENCARGO_ROLES = {
    "encargo-builder": {
        "im": ("im.builder", "im.revisor", "## D. "),
        "tr": ("tr.escritor", "tr.revisor", "## D. "),
    },
    "encargo-revisor": {
        "im": ("im.revisor", "im.revisor", "## E. "),
        "tr": ("tr.revisor", "tr.revisor", "## E. "),
    },
    "encargo-lentes": {
        "im": ("lentes_p34", "im.revisor", "## F. "),
        "tr": ("lentes_p34", "tr.revisor", "## F. "),
    },
}


CRITERIOS_POR_ENCARGO = 12


def _criterios(text: str) -> list[str]:
    """List the criteria of a ficha in table order.

    Before: ``text`` is the ficha that the assignment delivers.
    During: read, outside fences, the whole first cell of every row of each table
        whose header starts with ``id``; the cell is never cut.
    After: return them without repetitions; a row without id raises BriefError.
    """
    found: dict[str, None] = {}
    table: bool | None = None
    for line, fenced in _audit_lines(text):
        if fenced or not line.startswith("|"):
            table = None
            continue
        cell = re.split(r"(?<!\\)\|", line)[1].strip(" \t`*")
        if table is None:
            table = cell.lower() == "id"
        elif table and re.fullmatch(r":?-+:?", cell) is None:
            if not cell:
                raise BriefError([f"criterio sin id en la ficha: {line[:60]}"])
            found[cell] = None
    return list(found)


def _tests_section(ficha: str, valores: dict[str, Any]) -> list[str]:
    """Compose the tests block of an IM builder assignment.

    Before: ``valores`` passed the schema and ``ficha`` is the ficha text.
    During: split the criteria in parts of at most ``CRITERIOS_POR_ENCARGO``.
    After: return the block for the change or for one part; a part that does not
        exist raises BriefError.
    """
    ids, size = _criterios(ficha), CRITERIOS_POR_ENCARGO
    parts = [ids[start : start + size] for start in range(0, len(ids), size)]
    chosen = valores.get("parte")
    if chosen is not None and (len(parts) < 2 or int(chosen) > len(parts)):
        raise BriefError(
            [
                f"--parte {chosen} no existe: la ficha tiene {len(ids)} criterios "
                f"y sale en {max(len(parts), 1)} encargo(s) de pruebas"
            ]
        )
    if chosen is not None:
        scope = (
            f"- Este encargo es SOLO de pruebas, parte {chosen} de {len(parts)}. "
            f"Tus criterios: {'; '.join(parts[int(chosen) - 1])}. Los demas no son tuyos."
        )
    elif len(parts) > 1:
        scope = (
            "- Este encargo es SOLO el cambio: no escribas pruebas nuevas. Las de los "
            f"{len(ids)} criterios van detras, en {len(parts)} encargos "
            f"(`--parte 1` a `--parte {len(parts)}`)."
        )
    elif ids:
        scope = f"- Criterios ({len(ids)}): {'; '.join(ids)}."
    else:
        scope = (
            "- La ficha no trae tabla de criterios con cabecera `id`: la IM reparte las "
            f"pruebas a mano, {size} criterios por encargo como mucho."
        )
    return [
        "## PRUEBAS",
        "",
        scope,
        "- Devuelve, con su motivo, cada linea que quites o cambies en una prueba que ya "
        "existia: las que empiezan por `-` en "
        f"`git -C {_quote_arranque(valores['arbol'])} diff --diff-filter=MD "
        f"{valores['base']} -- tests`. Si no hay ninguna, dilo.",
        "",
    ]


def _compose_encargo(
    tipo: str,
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose any closed assignment using the role and block table."""
    celda = valores["celda"]
    manifest = _read(rutas["manifiesto"], "manifiesto ilegible")
    puesto, reviewer_role, block_title = ENCARGO_ROLES[tipo][celda]
    author_role = "im.builder" if celda == "im" else "tr.escritor"
    selected, reviewer = _resolve_pair(
        rutas["asignaciones"], author_role, reviewer_role
    )
    cell_line = f"CELDA puesto={puesto} familia_autor={selected['familia']}"
    if tipo == "encargo-lentes":
        cell_line += f" celda={celda} revisor={reviewer['model']}"
    commit = valores.get("commit") or "ninguno todavia"
    lines = [
        "## DATOS",
        "",
        cell_line,
        "",
        f"- Ticket: {valores['ticket']}",
        f"- Arbol: `{valores['arbol']}`",
        f"- Base: `{valores['base']}`",
        f"- Commit: `{commit}`",
        "- FLT:",
    ]
    lines.extend(f"  - {item}" for item in valores["flt"])
    entrega = f"`{valores['entrega']}`"
    if tipo == "encargo-lentes":
        entrega = f"`{valores['entrega']}/lente_{valores['lente']}`, carpeta solo tuya"
    tests: list[str] = []
    if tipo == "encargo-builder" and celda == "im":
        tests = _tests_section(_read(rutas["ficha"], "ficha ilegible"), valores)
    elif valores.get("parte") is not None:
        raise BriefError(["--parte solo se usa con --celda im"])
    lines += [
        f"- Coordinadora: {valores['ID_COORDINADORA']} ({valores['HILO_COORDINADORA']})",
        f"- Entrega: {entrega}",
        "",
        "## FICHA",
        "",
        f"- `{_slash(rutas['ficha'].resolve())}` sha12 {_sha12(rutas['ficha'])}. Fija el QUE: leela entera; aqui no se copia.",
        "",
        *tests,
        _manifest_block(manifest, "## B. Comunes"),
        "",
        _manifest_block(manifest, block_title),
    ]
    return "\n".join(lines).rstrip() + "\n", []


def _compose_builder(
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose the builder assignment through the shared assignment composer."""
    return _compose_encargo("encargo-builder", rutas, valores, entries)


def _compose_reviewer(
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose the reviewer assignment through the shared assignment composer."""
    return _compose_encargo("encargo-revisor", rutas, valores, entries)


def _compose_lenses(
    rutas: dict[str, Path],
    valores: dict[str, Any],
    entries: dict[str, dict[str, str]],
) -> tuple[str, list[str]]:
    """Compose the lenses assignment through the shared assignment composer."""
    return _compose_encargo("encargo-lentes", rutas, valores, entries)


TIPOS["brief-im"]["compose"] = _compose_brief_im
TIPOS["brief-tr"]["compose"] = _compose_brief_tr
TIPOS["encargo-builder"]["compose"] = _compose_builder
TIPOS["encargo-revisor"]["compose"] = _compose_reviewer
TIPOS["encargo-lentes"]["compose"] = _compose_lenses
TIPOS["arranque"]["compose"] = _compose_arranque


def render_document(
    tipo: str, rutas: dict[str, Path], valores: dict[str, Any]
) -> tuple[str, list[str]]:
    """Dispatch the selected table composer and build one generated document.

    Before: ``rutas`` contains only reread input routes and values pass the schema.
    During: reread the manifest, dispatch the registered composer, and prepend the header.
    After: return complete text and warnings without consulting a clock or roster.
    """
    entries = _input_entries(tipo, rutas)
    body, warnings = TIPOS[tipo]["compose"](rutas, valores, entries)
    return _header(tipo, entries, valores) + body, warnings


def _blocks(text: str) -> list[tuple[str, str]]:
    """Split markdown into ordered level-two blocks outside fences."""
    result: list[tuple[str, str]] = []
    current: list[str] = []
    title = "cabecera"
    fenced = False
    for line in text.splitlines(keepends=True):
        plain = line.rstrip("\r\n")
        if plain.startswith(("```", "~~~")):
            fenced = not fenced
        if not fenced and plain.startswith("## "):
            if current:
                result.append((title, "".join(current)))
            title, current = plain, [line]
        else:
            current.append(line)
    if current:
        result.append((title, "".join(current)))
    return result


def _program_lines(block: str) -> dict[str, str]:
    """Index PROGRAMAS lines by their script and subcommand label."""
    result: dict[str, str] = {}
    for line in block.splitlines():
        if line.startswith("- "):
            label = line[2:].split(" sha12 ", 1)[0]
            result[label] = line
    return result


def _changed_programs(
    old: list[tuple[str, str]], new: list[tuple[str, str]]
) -> list[str]:
    """Return only program labels whose rendered lines differ."""
    old_blocks = [body for title, body in old if title == "## PROGRAMAS"]
    new_blocks = [body for title, body in new if title == "## PROGRAMAS"]
    old_lines = _program_lines(old_blocks[0]) if old_blocks else {}
    new_lines = _program_lines(new_blocks[0]) if new_blocks else {}
    return sorted(
        {
            label
            for label in set(old_lines) | set(new_lines)
            if old_lines.get(label) != new_lines.get(label)
        }
    )


def _valid_value(
    kind: str, value: object, pattern: re.Pattern[str], nonempty: bool
) -> bool:
    """Validate one typed header field.

    Before: ``kind``, ``value``, ``pattern`` and ``nonempty`` come from the
    selected value schema.
    During: apply the list, nullable or scalar contract without type-specific
    branching in the schema owner.
    After: return whether the field is valid.
    """
    if kind == "list":
        valid = isinstance(value, list) and (bool(value) or not nonempty)
        return valid and all(
            isinstance(item, str) and pattern.fullmatch(item) for item in value
        )
    if kind == "nullable":
        return value is None or (
            isinstance(value, str) and pattern.fullmatch(value) is not None
        )
    valid = (
        isinstance(value, str) and bool(value) if nonempty else isinstance(value, str)
    )
    return valid and pattern.fullmatch(value) is not None


def _check_values(tipo: str, values: object) -> None:
    """Validate exact header value keys, types and declared text forms.

    Before: ``values`` came from generation or untrusted JSON header data.
    During: enforce the selected schema, including list element forms and the
    rule that a null commit is allowed only for a TR cell.
    After: return nothing for valid values or raise a named BriefError.
    """
    schema = VALORES.get(tipo)
    if schema is None or not isinstance(values, dict):
        raise BriefError([f"valores invalidos en {tipo}"])
    required_keys = {
        key for key, (kind, _pattern, _nonempty) in schema.items() if kind != "optional"
    }
    if not required_keys.issubset(values) or set(values) - set(schema):
        raise BriefError([f"valores invalidos en {tipo}"])
    for key, (kind, pattern, nonempty) in schema.items():
        if kind == "optional" and key not in values:
            continue
        value = values[key]
        valid = _valid_value(kind, value, pattern, nonempty)
        if not valid:
            raise BriefError([f"--{key.replace('_', '-')} tiene una forma invalida"])
    if "commit" in values and values["commit"] is None and values["celda"] != "tr":
        raise BriefError(["--commit tiene una forma invalida"])


def _verify(document: Path) -> int:  # noqa: C901
    """Recreate a document from its header and report exact block changes."""
    try:
        text = document.read_bytes().decode("utf-8")
        lines = text.splitlines()
        if len(lines) < 2 or not lines[1].startswith(
            "<!-- GENERADO por gen_brief_roles.py; Fuente: "
        ):
            raise BriefError(["cabecera ausente o invalida"])
        payload = lines[1][
            len("<!-- GENERADO por gen_brief_roles.py; Fuente: ") :
        ].removesuffix(" -->")
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or set(data) != {"tipo", "entradas", "valores"}
            or not isinstance(data["tipo"], str)
            or data["tipo"] not in TIPOS
            or not isinstance(data["entradas"], dict)
            or not isinstance(data["valores"], dict)
        ):
            raise BriefError(["cabecera invalida"])
        tipo, entries, values = data["tipo"], data["entradas"], data["valores"]
        _check_values(tipo, values)
        expected_names = set(ENTRADAS[tipo])
        if tipo == "brief-tr" and "auditoria" in values:
            expected_names.update(AUDITORIA_ENTRADAS)
        if any(not isinstance(key, str) for key in entries):
            raise BriefError(["entradas invalidas"])
        if (
            set(key for key in entries if not key.startswith("programa:"))
            != expected_names
        ):
            raise BriefError(["entradas invalidas"])
        routes: dict[str, Path] = {}
        for name, item in entries.items():
            if (
                not isinstance(name, str)
                or not isinstance(item, dict)
                or set(item) != {"ruta", "sha12"}
                or not isinstance(item["ruta"], str)
                or not isinstance(item["sha12"], str)
                or HEX12_RE.fullmatch(item["sha12"]) is None
            ):
                raise BriefError([f"entrada invalida: {name}"])
            if name.startswith("programa:"):
                continue
            if _ROUTE_VALUE.fullmatch(item["ruta"]) is None:
                raise BriefError([f"entrada invalida: {name}"])
            path = Path(item["ruta"])
            if not path.is_file():
                raise BriefError([f"entrada ausente: {name}"])
            routes[name] = path
        expected, _warnings = render_document(tipo, routes, values)
    except (
        BriefError,
        KeyError,
        IndexError,
        json.JSONDecodeError,
        OSError,
        UnicodeError,
        ValueError,
    ) as exc:
        sys.stdout.write(_failure("", _failure_from(exc)))
        return 2
    if expected == text:
        sys.stdout.write("OK\n")
        return 0
    old, new = _blocks(text), _blocks(expected)
    problems: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=old, b=new, autojunk=False
    ).get_opcodes():
        if tag != "equal":
            names = ", ".join(name for name, _ in old[i1:i2] + new[j1:j2])
            problems.append(f"bloques {i1 + 1}-{max(i2, i1 + 1)}: {names}")
    problems.extend(f"programa: {label}" for label in _changed_programs(old, new))
    sys.stdout.write("\n".join(problems) + "\n")
    return 1


def _parser() -> argparse.ArgumentParser:
    """Create the closed CLI parser with all options defaulting to None."""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--tipo", choices=tuple(TIPOS))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--comprobar", type=Path)
    names = (
        "ficha",
        "flight-dir",
        "roster",
        "motor-root",
        "plantilla",
        "template-sha12",
        "manifiesto",
        "asignaciones",
        "ticket",
        "base",
        "flt",
        "codigo",
        "titulo",
        "destino-root",
        "python",
        "rama",
        "corte",
        "id-libre",
        "ids-ocupados",
        "dato",
        "entrega",
        "celda",
        "arbol",
        "commit",
        "parte",
        "lente",
        "in-code",
        "in-thread",
        "ops-dir",
        "monitor",
        "probe",
        "codex-home",
        "objetivo",
        "auditoria",
    )
    for name in names:
        parser.add_argument(
            "--" + name,
            dest=name.replace("-", "_"),
            action="append" if name in {"flt", "dato"} else "store",
            default=None,
        )
    return parser


def _coordinator(roster: Path) -> tuple[str, str]:
    """Read coordinator identity from the roster JSON."""
    try:
        value, errors = _template_roster_values(
            json.loads(_read(roster, "roster")), "coordinadora"
        )
    except json.JSONDecodeError as exc:
        raise BriefError([f"roster ilegible: {exc}"]) from exc
    if errors:
        raise BriefError(errors)
    return value["ID_COORDINADORA"], value["HILO_COORDINADORA"]


def _git_motor(motor: Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one read-only git probe against the selected motor repository.

    Before: ``motor`` identifies the repository and ``arguments`` is a git
    inspection command.
    During: execute git with inherited environment minus repository-substituting
        variables, preserving Git's search limits.
    After: return the completed process so callers can inspect its status.
    """
    git_executable = shutil.which("git")
    if git_executable is None:
        raise BriefError(["--motor-root: no se encontro git"])
    try:
        return subprocess.run(  # noqa: S603
            [git_executable, "-C", str(motor), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_git_env_without_repo_identity(),
            check=False,
        )
    except OSError as exc:
        raise BriefError([f"--motor-root: no se pudo ejecutar git ({exc})"]) from exc


def _prepare_arranque(
    args: argparse.Namespace,
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Validate ARRANQUE options and resolve its live flight inputs.

    Before: ``args`` contains only the closed ARRANQUE CLI options.
    During: validate paths, git, roster identity, P21 and dynamic manifest markers.
    After: return portable routes and the exact scalar/list values for composition.
    """
    if SESSION_RE.fullmatch(args.in_code) is None:
        raise BriefError(["--in-code tiene una forma invalida"])
    if re.fullmatch(THREAD_ID_PATTERN, args.in_thread) is None:
        raise BriefError(["--in-thread tiene una forma invalida"])
    flight = _path(args.flight_dir, "flight-dir", directory=True)
    motor = _path(args.motor_root, "motor-root", directory=True)
    ops = _path(args.ops_dir, "ops-dir", directory=True)
    python = _path(args.python, "python", file=True)
    monitor = _path(args.monitor, "monitor", file=True)
    probe = _path(args.probe, "probe", file=True)
    codex = _path(args.codex_home, "codex-home", directory=True)
    template = _path(
        args.plantilla
        if args.plantilla is not None
        else str(ROOT / "prompts/vuelo_pilares_templates/ARRANQUE_PLANTILLA.md"),
        "plantilla",
        file=True,
    )
    roster = _path(str(flight / "flight_roster.json"), "roster", file=True)
    registry = _path(str(flight / "session_registry.json"), "registro", file=True)
    roster_data, orchestrator_key, orchestrator, roster_supervisor = (
        _load_arranque_roster(roster, flight)
    )
    sessions = _registry_sessions(registry)
    _arranque_predecessor(
        roster_data,
        roster,
        sessions,
        orchestrator_key,
        orchestrator,
        roster_supervisor,
    )
    is_after, warnings = _arranque_identity(
        roster_data, sessions, orchestrator_key, args.in_code, args.in_thread
    )
    if is_after:
        supervisor = roster_supervisor
        cascade_items = roster_data["cadena_contexto"]
    else:
        supervisor = orchestrator
        cascade_items = [
            roster_data["active_roles"]["supervisor"],
            *roster_data["cadena_contexto"],
        ]
    cascade = [
        f"{item['session_code']} ({item['threadId']})"
        for item in cascade_items[:ARRANQUE_CASCADE_LIMIT]
    ]
    if not cascade:
        raise BriefError(["roster invalido: cascada vacia"])
    head_result = _git_motor(motor, ["rev-parse", "HEAD"])
    if head_result.returncode != 0:
        raise BriefError([f"--motor-root no es un repositorio git: {motor}"])
    branch_result = _git_motor(motor, ["symbolic-ref", "--short", "HEAD"])
    if branch_result.returncode != 0:
        raise BriefError(["rama: pon el arbol en su rama"])
    pilar = motor / ".agent/rules/common/vuelo_pilares.md"
    _read_p21(pilar)
    quota = motor / "scripts/flight/quota_tick.py"
    if not quota.is_file():
        raise BriefError([f"quota_tick.py ausente: {quota}"])
    objetivo = "ninguno" if args.objetivo is None else args.objetivo
    dynamic, dynamic_errors = _resolve_handoff_dynamic_markers(flight, _slash(python))
    if dynamic_errors:
        raise BriefError(dynamic_errors)
    values = {
        "ID_COORDINADORA": args.in_code,
        "HILO_COORDINADORA": args.in_thread,
        "ID_SUPERVISORA": supervisor["session_code"],
        "HILO_SUPERVISORA": supervisor["threadId"],
        "cascada": cascade,
        "roster": f"{_slash(roster)} {_sha12(roster)}",
        "motor_root": _slash(motor),
        "flight_dir": _slash(flight),
        "ops_dir": _slash(ops),
        "python": _slash(python),
        "monitor": _slash(monitor),
        "probe": _slash(probe),
        "codex_home": _slash(codex),
        "objetivo": objetivo,
        "HEAD_SHA": head_result.stdout.strip()[:12],
        "RAMA_VUELO": branch_result.stdout.strip(),
        **dynamic,
    }
    _check_values("arranque", values)
    for warning in warnings:
        print(warning, file=sys.stderr)
    return {"plantilla": template, "fila_p21": pilar}, values


def _validate_options(args: argparse.Namespace, tipo: str) -> None:
    """Validate the closed option table once before type-specific preparation."""
    spec = TIPOS[tipo]["options"]
    problems = []
    for key, value in vars(args).items():
        if key in {"tipo", "out", "comprobar"} or value is None:
            continue
        if key not in spec:
            problems.append(f"--{key.replace('_', '-')} no se usa en {tipo}")
    for key, item in spec.items():
        if item["required"] and getattr(args, key, None) is None:
            problems.append(f"falta --{key.replace('_', '-')}")
    if (
        tipo in {"encargo-revisor", "encargo-lentes"}
        and args.celda == "im"
        and args.commit is None
    ):
        problems.append("falta --commit")
    if problems:
        raise BriefError(problems)


def _prepare_auditoria(args: argparse.Namespace, flight: Path) -> str | None:
    """Validate the optional audit folder and its bounded delivery directory.

    Before: ``args`` has been checked against the type option table and ``flight``
    is an existing resolved flight directory.
    During: accept the closed ``ninguna`` value or resolve an existing folder;
    when enabled, require delivery to be a strict descendant of the flight.
    After: return the normalized audit value or ``None`` when the option is absent.
    """
    if args.auditoria is None:
        return None
    if args.auditoria == "ninguna":
        audit = "ninguna"
    else:
        audit = _slash(_path(args.auditoria, "auditoria", directory=True).resolve())
    entrega = _path(args.entrega, "entrega", directory=True).resolve()
    try:
        relative = entrega.relative_to(flight.resolve())
    except ValueError as exc:
        raise BriefError(["--entrega tiene que estar dentro de --flight-dir"]) from exc
    if not relative.parts:
        raise BriefError(["--entrega no puede ser la propia carpeta del vuelo"])
    return audit


def _prepare(  # noqa: C901
    args: argparse.Namespace, tipo: str
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Validate CLI options and build exact route and value dictionaries."""
    _validate_options(args, tipo)
    if tipo == "arranque":
        return _prepare_arranque(args)
    flight = _path(args.flight_dir, "flight-dir", directory=True)
    ficha = _path(args.ficha, "ficha", file=True)
    roster = _path(
        args.roster if args.roster is not None else str(flight / "flight_roster.json"),
        "roster",
        file=True,
    )
    manifest = _path(
        args.manifiesto
        if args.manifiesto is not None
        else str(ROOT / "prompts/vuelo_pilares_templates/MANIFIESTO_ARRANQUE_ROLES.md"),
        "manifiesto",
        file=True,
    )
    template = None
    if tipo.startswith("brief"):
        template = _path(
            args.plantilla
            if args.plantilla is not None
            else str(
                ROOT
                / "prompts/vuelo_pilares_templates"
                / (
                    "BRIEF_IM_PLANTILLA.md"
                    if tipo == "brief-im"
                    else "BRIEF_TR_PLANTILLA.md"
                )
            ),
            "plantilla",
            file=True,
        )
        if args.template_sha12 is not None and _sha12(template) != args.template_sha12:
            raise BriefError(["--template-sha12 no coincide"])
    motor = (
        _path(args.motor_root, "motor-root", directory=True)
        if args.motor_root is not None
        else None
    )
    destino = (
        _path(args.destino_root, "destino-root", directory=True)
        if args.destino_root is not None
        else None
    )
    if args.python is not None:
        _path(args.python, "python", file=True)
    flt = list(args.flt or [])
    if tipo != "brief-tr" and not flt:
        raise BriefError(["falta --flt"])
    ids = []
    if tipo == "brief-tr":
        ids = [] if args.ids_ocupados == "ninguno" else args.ids_ocupados.split(",")
    dato: list[str] = []
    if tipo == "brief-tr":
        for item in args.dato or []:
            fields = item.split()
            if (
                len(fields) != 2
                or " " in fields[0]
                or HEX12_RE.fullmatch(fields[1]) is None
            ):
                raise BriefError(["--dato tiene una forma invalida"])
            route = _path(fields[0], "dato")
            dato.append(f"{_slash(route)} {fields[1]}")
    values: dict[str, Any] = {
        "base": args.base,
        "ID_COORDINADORA": "",
        "HILO_COORDINADORA": "",
        "roster": f"{_slash(roster.resolve())} {_sha12(roster)}",
    }
    values["ID_COORDINADORA"], values["HILO_COORDINADORA"] = _coordinator(roster)
    if args.titulo is not None and args.titulo != _title(
        _read(ficha, "ficha ilegible")
    ):
        raise BriefError(["--titulo no coincide con el titulo de la ficha"])
    if tipo == "brief-im":
        values.update(
            {
                "ticket": args.ticket,
                "flt": flt,
                "flight_dir": _slash(flight.resolve()),
                "motor_root": _slash(motor.resolve()),
            }
        )
    elif tipo == "brief-tr":
        values.update(
            {
                "codigo": args.codigo,
                "destino_root": _slash(destino.resolve()),
                "python": _slash(args.python),
                "rama": args.rama,
                "corte": args.corte,
                "id_libre": args.id_libre,
                "ids_ocupados": ids,
                "dato": dato,
                "entrega": _slash(args.entrega),
                "flight_dir": _slash(flight.resolve()),
                "motor_root": _slash(motor.resolve()),
                "fecha": _today(),
            }
        )
        auditoria = _prepare_auditoria(args, flight.resolve())
        if auditoria is not None:
            values["auditoria"] = auditoria
    else:
        values.update(
            {
                "ticket": args.ticket,
                "flt": flt,
                "celda": args.celda,
                "arbol": _slash(_path(args.arbol, "arbol", directory=True).resolve()),
                "entrega": _slash(args.entrega),
            }
        )
        if tipo in {"encargo-revisor", "encargo-lentes"}:
            values["commit"] = args.commit
        if tipo == "encargo-lentes":
            values["lente"] = args.lente
        if args.parte is not None:
            values["parte"] = args.parte
    _check_values(tipo, values)
    routes: dict[str, Path] = {
        "ficha": ficha,
        "manifiesto": manifest,
    }
    if template is not None:
        routes["plantilla"] = template
    if "asignaciones" in ENTRADAS[tipo]:
        routes["asignaciones"] = _path(
            args.asignaciones
            if args.asignaciones is not None
            else str(ROOT / ".agent/config/agents.json"),
            "asignaciones",
            file=True,
        )
    return routes, values


def _main(argv: list[str] | None = None) -> int:
    """Run generation or checking and keep diagnostics on stdout."""
    args = _parser().parse_args(argv)
    if args.comprobar is not None:
        if (
            args.tipo is not None
            or args.out is not None
            or any(
                value is not None
                for key, value in vars(args).items()
                if key not in {"tipo", "out", "comprobar"}
            )
        ):
            sys.stdout.write(_failure("", ["--comprobar no admite otras opciones"]))
            return 2
        return _verify(args.comprobar)
    if args.tipo is None or args.out is None:
        sys.stdout.write(_failure("", ["faltan --tipo o --out"]))
        return 2
    try:
        routes, values = _prepare(args, args.tipo)
        output, warnings = render_document(args.tipo, routes, values)
    except (BriefError, OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        sys.stdout.write(_failure("", _failure_from(exc)))
        return 2
    for warning in warnings:
        print(warning, file=sys.stderr)
    return write_document(args, output)


if __name__ == "__main__":
    raise SystemExit(_main())
