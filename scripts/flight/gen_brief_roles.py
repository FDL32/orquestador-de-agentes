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
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.flight.render_latido import (  # noqa: E402
    _failure,
    _read_template_source,
    _substitute_declared_markers,
    _template_roster_values,
    write_document,
)
from scripts.flight.resolver_asignacion import (  # noqa: E402
    load_declaration,
    resolve,
    resolve_panel_lentes_p34,
)
from scripts.flight.thread_id import THREAD_ID_PATTERN  # noqa: E402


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

ENTRADAS = {
    "brief-im": ("ficha", "manifiesto", "plantilla", "asignaciones"),
    "brief-tr": ("ficha", "manifiesto", "plantilla"),
    "encargo-builder": ("ficha", "manifiesto", "asignaciones"),
    "encargo-revisor": ("ficha", "manifiesto", "asignaciones"),
    "encargo-lentes": ("ficha", "manifiesto", "asignaciones"),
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
    VALORES[_name] = _value_schema(**_schema)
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
    tipo: str, manifest: Path, text: str, ficha: Path, motor: Path, flight: Path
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
        "Si una opcion falla, la chuleta es vieja: pide `--help` y avisa a la coordinadora.",
        "",
    ]
    entries: dict[str, dict[str, str]] = {}
    for script, subcommand in PROGRAMAS[tipo]:
        usage, digest = _help((script, subcommand))
        key = f"programa:{script}" + (f" {subcommand}" if subcommand else "")
        entries[key] = {"ruta": script, "sha12": digest}
        label = f"{script} {subcommand}" if subcommand else script
        lines.append(f"- {label} sha12 {digest}: `{usage}`")
    return "\n".join(lines), entries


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
    return {
        name: {"ruta": _slash(path.resolve()), "sha12": _sha12(path)}
        for name, path in routes.items()
        if name in names
    }


def _assignment_roles(path: Path) -> dict[str, Any]:
    """Resolve the IM author, reviewer and P34 panel once.

    Before: ``path`` names a valid agents declaration.
    During: load the declaration and resolve the two IM roles and their panel.
    After: return shared assignment data for all composers.
    """
    document, assignments = load_declaration(path)
    backends = document.get("ensemble_registry", {}).get("backend_keys", {})
    author = resolve(assignments, "im.builder", backends)["info"]
    reviewer = resolve(assignments, "im.revisor", backends)["info"]
    panel = resolve_panel_lentes_p34(
        assignments,
        backends,
        author["familia"],
        reviewer["familia"],
        celda="im",
        autor_modelo=author["model"],
        revisor_modelo=reviewer["model"],
    )
    return {
        "author": author,
        "reviewer": reviewer,
        "panel": panel,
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
    roles = _assignment_roles(rutas["asignaciones"])
    marker_values = {
        "TICKET": valores["ticket"],
        "BASE_MOTOR": valores["base"],
        "FLT": "\n".join(f"- {item}" for item in valores["flt"]),
        "FICHA_SHA12": f"{_slash(rutas['ficha'].resolve())} sha12 {_sha12(rutas['ficha'])}",
        "CO": f"{valores['ID_COORDINADORA']} ({valores['HILO_COORDINADORA']})",
        "LENTES": "; ".join(
            f"{item['info']['familia']} {item['info']['model']} ({item['info'].get('backend_key')})"
            for item in roles["panel"].values()
        ),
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
    program, program_entries = _programs("brief-im")
    entries.update(program_entries)
    parts = [reading, body.rstrip()]
    if program:
        parts.append(program)
    return "\n\n".join(parts).rstrip() + "\n", warnings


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
    reading, warnings = _reading(
        "brief-tr",
        rutas["manifiesto"],
        manifest,
        rutas["ficha"],
        Path(valores["motor_root"]),
        Path(valores["flight_dir"]),
    )
    program, program_entries = _programs("brief-tr")
    entries.update(program_entries)
    _manifest_block(manifest, "## Medicion por componente del arranque")
    parts = [
        reading,
        body.rstrip(),
        _manifest_block(
            manifest, "## B. Comunes", "## Medicion por componente del arranque"
        ),
    ]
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
    lines += [
        f"- Coordinadora: {valores['ID_COORDINADORA']} ({valores['HILO_COORDINADORA']})",
        f"- Entrega: `{valores['entrega']}`",
        "",
        "## FICHA",
        "",
        f"- `{_slash(rutas['ficha'].resolve())}` sha12 {_sha12(rutas['ficha'])}. Fija el QUE: leela entera; aqui no se copia.",
        "",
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
    if set(values) != set(schema):
        raise BriefError([f"valores invalidos en {tipo}"])
    for key, (kind, pattern, nonempty) in schema.items():
        value = values[key]
        if kind == "list":
            valid = isinstance(value, list) and (bool(value) or not nonempty)
            if valid:
                valid = all(
                    isinstance(item, str) and pattern.fullmatch(item) for item in value
                )
        elif kind == "nullable":
            valid = value is None or (
                isinstance(value, str) and pattern.fullmatch(value) is not None
            )
        else:
            valid = (
                isinstance(value, str) and bool(value)
                if nonempty
                else isinstance(value, str)
            )
            if valid:
                valid = pattern.fullmatch(value) is not None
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


def _prepare(  # noqa: C901
    args: argparse.Namespace, tipo: str
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Validate CLI options and build exact route and value dictionaries."""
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
