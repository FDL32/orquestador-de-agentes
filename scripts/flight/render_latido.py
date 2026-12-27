"""Render LATIDO and HANDOFF documents from their declared templates.

Before: the selected template, roster and role values are available.
During: validate declared markers, reduce the roster when requested, and
substitute the values without deriving content from an earlier document.
After: return the rendered document or diagnostics, using one shared writer
for LATIDO and HANDOFF output files.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_role_key_load_error: Exception | None = None
try:
    _role_key_path = (
        Path(__file__).resolve().with_name("roster_role_key.py")
    ).resolve()
    _role_key_name = "_flt_roster_role_key_" + str(_role_key_path).replace(
        "\\", "_"
    ).replace(":", "_")
    _role_key_spec = importlib.util.spec_from_file_location(
        _role_key_name, _role_key_path
    )
    if _role_key_spec is None or _role_key_spec.loader is None:
        raise ImportError("no se pudo cargar roster_role_key.py")
    _role_key_module = importlib.util.module_from_spec(_role_key_spec)
    try:
        _role_key_spec.loader.exec_module(_role_key_module)
        RosterRoleKeyError = _role_key_module.RosterRoleKeyError
        orchestrator_entry = _role_key_module.orchestrator_entry
        resolve_orchestrator_role = _role_key_module.resolve_orchestrator_role
        set_orchestrator_entry = _role_key_module.set_orchestrator_entry
    except Exception:
        raise
except Exception as _role_key_exc:
    _role_key_load_error = _role_key_exc

    class RosterRoleKeyError(ValueError):
        """Fallback resolver error for an isolated FLT copy."""

    def orchestrator_entry(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def resolve_orchestrator_role(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def set_orchestrator_entry(_roles, _entry, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error


_RESET_VERSION_MARKER = "<!-- LATIDO_RESET_BLOCK_VERSION: 1 -->"
_RESET_VERSION_END = "<!-- END LATIDO_RESET_BLOCK_VERSION: 1 -->"
_RESET_SUPERVISORA_MARKER = "<!-- LATIDO_RESET_BLOCK_SUPERVISORA_VERSION: 1 -->"
_RESET_SUPERVISORA_END = "<!-- END LATIDO_RESET_BLOCK_SUPERVISORA_VERSION: 1 -->"
_RESET_REQUIRED_KEYS = (
    "medida",
    "reloj_ventana",
    "runAt_utc",
    "elegible_retorno",
    "causa",
    "checked_at",
    "reset_fuente",
    "proxima_comprobacion",
)
_TICK_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2]
    / "prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md"
)


def _template_reset_block(role: str) -> str:
    """Read and validate the role-specific versioned reset recipe.

    Before: the canonical template contains one reset block for each role.
    During: select the role marker, require exactly one complete pair, and
    require two executable calls to ``next_reset_runat.py`` plus all contract
    keys in the block.
    After: return the complete marked block or raise ``ValueError``.
    """
    try:
        template = _TICK_TEMPLATE_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(
            f"no se pudo leer la plantilla del bloque de reset: {exc}"
        ) from exc
    if role == "supervisora":
        marker, block_end = _RESET_SUPERVISORA_MARKER, _RESET_SUPERVISORA_END
    elif role == "coordinadora":
        marker, block_end = _RESET_VERSION_MARKER, _RESET_VERSION_END
    else:
        raise ValueError(f"rol sin bloque de reset: {role}")
    if template.count(marker) != 1 or template.count(block_end) != 1:
        raise ValueError(f"bloque de reset ausente o duplicado para {role}")
    start = template.index(marker)
    end = template.index(block_end, start) + len(block_end)
    block = template[start:end]
    if block.count("next_reset_runat.py") != 2:
        raise ValueError(f"bloque de reset incompleto para {role}")
    missing = [key for key in _RESET_REQUIRED_KEYS if key not in block]
    if missing:
        raise ValueError(f"bloque de reset sin claves JSON: {', '.join(missing)}")
    return block


def _validate_reset_blocks(template: str) -> list[str]:
    """Validate both reset recipes before a template is rendered.

    Before: ``template`` is the source selected by ``--template``.
    During: require both role markers and executable reset calls in code fences.
    After: return plain diagnostics; an empty list means the recipes are sound.
    """
    problems: list[str] = []
    for role, marker, closing in (
        ("coordinadora", _RESET_VERSION_MARKER, _RESET_VERSION_END),
        ("supervisora", _RESET_SUPERVISORA_MARKER, _RESET_SUPERVISORA_END),
    ):
        if template.count(marker) != 1 or template.count(closing) != 1:
            problems.append(f"bloque de reset ausente o duplicado para {role}")
            continue
        start = template.index(marker)
        end = template.index(closing, start)
        block = template[start:end]
        orders, order_problems = _extract_code_orders(block)
        problems.extend(f"reset {role}: {item}" for item in order_problems)
        reset_orders = [order for order in orders if "next_reset_runat.py" in order]
        if len(reset_orders) != 2:
            problems.append(
                f"bloque de reset de {role} debe contener exactamente dos ordenes"
            )
        missing = [key for key in _RESET_REQUIRED_KEYS if key not in block]
        if missing:
            problems.append(f"reset {role} sin claves JSON: {', '.join(missing)}")
    return problems


def _extract_code_orders(text: str) -> tuple[list[str], list[str]]:
    """Extract non-comment lines from fenced code for template validation."""
    orders: list[str] = []
    problems: list[str] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            inside = not inside
        elif inside and stripped and not stripped.startswith("#"):
            orders.append(stripped)
    if inside:
        problems.append("bloque de codigo sin cerrar")
    return orders, problems


def reduce_roster(real: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Reduce a real flight roster to the three identities consumed here.

    Before: ``real`` must be a JSON-like mapping containing ``active_roles`` and
    ``cadena_contexto``.
    During: root and location metadata are checked against the closed lists of
    known non-consumed fields; the first context entry is projected to identity.
    After: returns the exact reduced roster and no errors, or ``None`` and plain
    diagnostics for missing or unknown schema fields.  The input is not mutated.
    """

    errors: list[str] = []
    if not isinstance(real, dict):
        return None, ["campo de roster no consumido: roster debe ser dict"]
    known_root = {
        "schema_version",
        "flight_id",
        "updated_at",
        "updated_by",
        "rules",
        "session_types",
        "sessions",
        "capacity",
        "excluded_lenses",
        "quota",
        "quarantine",
        "roster_fixes",
        "cadena_contexto",
        "active_roles",
        "ctx_umbrales",
    }
    errors.extend(
        f"campo de roster no consumido: {key} en raiz"
        for key in sorted(set(real) - known_root)
    )
    active_roles = real.get("active_roles")
    if not isinstance(active_roles, dict):
        errors.append("campo de roster no consumido: active_roles debe ser dict")
        active_roles = {}
    errors.extend(
        f"campo de roster no consumido: {key} en active_roles"
        for key in sorted(
            set(active_roles)
            - {
                "orquestador",
                "coordinadora",
                "supervisor",
                "_schema_note",
                "ancestro_directo",
            }
        )
    )
    known_role_metadata = {
        "since",
        "set_by",
        "predecessor_threadId",
        "version",
        "status",
        "approved_by",
        "nota",
        "estado",
    }
    reduced_roles: dict[str, dict[str, Any]] = {}
    resolution_failed = False
    try:
        orchestrator_key = resolve_orchestrator_role(active_roles)
    except RosterRoleKeyError as exc:
        errors.append(f"campo de roster no consumido: {exc}")
        orchestrator_key = None
        resolution_failed = True
    if orchestrator_key is None and not resolution_failed:
        errors.append(
            "campo de roster ausente: active_roles debe contener orquestador o coordinadora"
        )
    names = ((orchestrator_key,) if orchestrator_key else ()) + ("supervisor",)
    for name in names:
        value = active_roles.get(name)
        location = f"active_roles.{name}"
        if not isinstance(value, dict):
            errors.append(f"campo de roster no consumido: objeto ausente en {location}")
            continue
        errors.extend(
            f"campo de roster no consumido: {key} en {location}"
            for key in sorted(
                set(value) - {"threadId", "session_code"} - known_role_metadata
            )
        )
        reduced_roles[name] = {
            key: value[key] for key in ("threadId", "session_code") if key in value
        }
    context = real.get("cadena_contexto")
    if not isinstance(context, list) or not context:
        errors.append(
            "campo de roster no consumido: cadena_contexto debe tener al menos un elemento"
        )
        context_value: Any = None
    else:
        context_value = context[0]
    if not isinstance(context_value, dict):
        errors.append(
            "campo de roster no consumido: objeto ausente en cadena_contexto[0]"
        )
        reduced_context: dict[str, Any] = {}
    else:
        known_context_metadata = {"hasta", "cerrado_por"}
        errors.extend(
            f"campo de roster no consumido: {key} en cadena_contexto[0]"
            for key in sorted(
                set(context_value)
                - {"threadId", "session_code"}
                - known_context_metadata
            )
        )
        reduced_context = {
            key: context_value[key]
            for key in ("threadId", "session_code")
            if key in context_value
        }
    reduced = {
        "active_roles": reduced_roles,
        "cadena_contexto": [reduced_context],
    }
    if errors:
        return None, errors
    return reduced, []


_TEMPLATE_MARKER_HEADER = re.compile(
    r"^\s*<!--\s*Marcadores declarados:\s*(.*?)\s*-->\s*$"
)


def _failure(text: str, problems: list[str]) -> str:
    return text.rstrip("\n") + "\n\nDIFERENCIAS:\n" + "\n".join(problems) + "\n"


_TEMPLATE_MARKER = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_TEMPLATE_ROLES = ("coordinadora", "supervisora")
_ROLE_MARKER_RE = re.compile(r"^[ \t]*<!-- (SOLO|FIN SOLO) ([^ \t\r\n]+) -->[ \t]*$")
_ROLE_MARKER_LIKE_RE = re.compile(r"<!--[ \t]*(?:SOLO|FIN[ \t]*SOLO)", re.IGNORECASE)
_TEMPLATE_FLAG_MARKERS = {
    "VUELO_ID": "vuelo_id",
    "MOTOR_ROOT": "motor_root",
    "FLIGHT_DIR": "flight_dir",
    "OPS_DIR": "ops_dir",
    "BACKLOG": "backlog",
    "PYTHON": "python",
    "POWERSHELL": "powershell",
    "LATIDO_COORDINADORA": "latido_coordinadora",
    "LATIDO_SUPERVISORA": "latido_supervisora",
    "CADENCIA_MIN": "cadencia_min",
    "COMANDO_CUPO_OPCIONAL": "comando_cupo_opcional",
}
_TICK_ORDER_REQUIRED_FLAGS = {
    "flight_stall_check.py": ("--ops-dir", "--flight-dir"),
    "quota_tick.py": ("--flight-dir",),
    "tick_trace.py": ("--ops-dir", "--coordinator"),
    "check_latido_alert_wiring.py": (
        "--alert",
        "--ops-dir",
        "--latido-file",
        "--roster-path",
    ),
    "ctx_tick.py": (
        "--project-dir",
        "--session-code",
        "--role",
        "--roster-path",
        "--session-registry",
        "--ops-dir",
        "--marker",
        "--thread-id",
    ),
    "check_roster_matches_acting_thread.py": (
        "--roster-path",
        "--acting-thread",
        "--role",
    ),
    "post_relevo_check.py": ("--flight-dir", "--ops-dir", "--backlog"),
}
_QUOTA_NAME = "quota_last.txt"


def _load_order_tokenizer():
    """Load and return the sibling shell-order tokenizer lazily.

    Before: the renderer module is imported without requiring sibling modules.
    During: load ``check_latido_alert_wiring.py`` from this directory.
    After: return its ``tokenize`` function or raise the loading error.
    """
    module_path = Path(__file__).resolve().with_name("check_latido_alert_wiring.py")
    module_name = "_flt_check_latido_alert_wiring_for_quota"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError("no se pudo cargar check_latido_alert_wiring.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.tokenize


def _compose_quota_command(
    valor: str | None, ops_dir: str | None
) -> tuple[str | None, list[str]]:
    """Compose and validate the quota command's canonical output redirection.

    Before: ``valor`` is the optional quota command and ``ops_dir`` is the
        operation directory supplied to the template render.
    During: lazily load the sibling tokenizer, identify a quota command, and
        accept only one final redirection to ``quota_last.txt``.
    After: return the unchanged or composed command and diagnostics; invalid
        redirections return the original command with a prefixed problem.
    """
    if valor is None or "quota_tick.py" not in valor.lower():
        return valor, []

    expected = f"{ops_dir}/{_QUOTA_NAME}" if ops_dir else None
    try:
        tokenize = _load_order_tokenizer()
    except Exception as exc:
        suffix = f"; ruta esperada: {expected}" if expected else ""
        return valor, [
            f"--comando-cupo-opcional: no se pudo cargar tokenize: {exc}{suffix}"
        ]
    try:
        tokens = tokenize(valor)
    except ValueError as exc:
        suffix = f"; ruta esperada: {expected}" if expected else ""
        return valor, [f"--comando-cupo-opcional: {exc}{suffix}"]
    words = [value for kind, value in tokens if kind == "word"]
    if not any(
        Path(word.replace("\\", "/")).name.lower() == "quota_tick.py" for word in words
    ):
        return valor, []
    if not ops_dir:
        return valor, ["--comando-cupo-opcional: falta ops_dir"]
    stripped = valor.strip()
    if len([line for line in stripped.splitlines() if line.strip()]) > 1:
        return valor, [
            f"--comando-cupo-opcional: hay mas de una linea; ruta esperada: {expected}"
        ]
    try:
        expected_tokens = tokenize(expected)
    except ValueError:
        route = f'"{expected}"'
        expected_tokens = []
    route = expected if expected_tokens == [("word", expected)] else f'"{expected}"'
    operators = [
        (index, value) for index, (kind, value) in enumerate(tokens) if kind == "op"
    ]
    if not operators:
        return f"{stripped} > {route}", []
    if (
        len(operators) == 1
        and operators[0][1] == ">"
        and operators[0][0] == len(tokens) - 2
        and tokens[-1][0] == "word"
        and Path(tokens[-1][1]) == Path(expected)
    ):
        return stripped, []
    found = ", ".join(value for _, value in operators)
    return valor, [
        f"--comando-cupo-opcional: operador o redireccion no admitidos ({found}); solo vale una redireccion final a {expected}"
    ]


def _template_roster_values(  # noqa: C901
    roster: object, role: str
) -> tuple[dict[str, str], list[str]]:
    """Extract template identities from the full flight roster.

    Before: ``roster`` is decoded JSON and ``role`` is one of the two
    heartbeat roles.
    During: resolve the coordinator compatibility key through the shared
    resolver, validate all three required identity objects, and derive only
    roster-owned marker values.
    After: return marker values and plain diagnostics; no cwd or other file is
    consulted to fill a missing roster value.
    """

    errors: list[str] = []
    if role not in _TEMPLATE_ROLES:
        return {}, [f"rol no valido: {role}"]
    if not isinstance(roster, dict):
        return {}, ["roster ilegible: la raiz debe ser un objeto JSON"]
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, dict):
        return {}, ["roster ilegible: active_roles debe ser un objeto"]
    try:
        coordinator_key = resolve_orchestrator_role(active_roles)
    except (RosterRoleKeyError, TypeError) as exc:
        return {}, [f"roster invalido: {exc}"]
    if coordinator_key is None:
        errors.append(
            "roster invalido: falta active_roles.orquestador o "
            "active_roles.coordinadora"
        )
    coordinator = active_roles.get(coordinator_key) if coordinator_key else None
    supervisor = active_roles.get("supervisor")
    context_items = roster.get("cadena_contexto")
    context = (
        context_items[0] if isinstance(context_items, list) and context_items else None
    )

    entries = {
        "coordinadora": (
            coordinator,
            "active_roles." + (coordinator_key or "coordinadora"),
        ),
        "supervisora": (supervisor, "active_roles.supervisor"),
        "contexto": (context, "cadena_contexto[0]"),
    }
    normalized: dict[str, dict[str, str]] = {}
    for name, (entry, location) in entries.items():
        if not isinstance(entry, dict):
            errors.append(f"roster invalido: objeto ausente en {location}")
            continue
        values: dict[str, str] = {}
        for field in ("threadId", "session_code"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"roster invalido: {field} ausente o vacio en {location}")
            else:
                values[field] = value
        normalized[name] = values
    if errors:
        return {}, errors

    own = normalized[role]
    values = {
        "ID_PROPIO": own["session_code"],
        "HILO_PROPIO": own["threadId"],
        "ID_SUPERVISORA": normalized["supervisora"]["session_code"],
        "HILO_SUPERVISORA": normalized["supervisora"]["threadId"],
        "ID_COORDINADORA": normalized["coordinadora"]["session_code"],
        "HILO_COORDINADORA": normalized["coordinadora"]["threadId"],
        "CASCADA_CONTEXTO": (
            f"{normalized['contexto']['session_code']} "
            f"({normalized['contexto']['threadId']})"
        ),
        "ROL_ROSTER": (coordinator_key if role == "coordinadora" else "supervisor"),
    }
    return values, []


def _read_template_source(template: Path) -> tuple[str, str, list[str]]:
    """Read and validate the declared marker header of a template.

    Before: ``template`` identifies a UTF-8 markdown template.
    During: read bytes for the digest, decode UTF-8, and require a first-line
    marker declaration containing only named ``{{...}}`` markers.
    After: return text, SHA-256 prefix, and marker names or diagnostics.
    """

    try:
        raw = template.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        return "", "", [f"no se pudo leer --template: {exc}"]
    first_line = text.splitlines()[0] if text.splitlines() else ""
    header = _TEMPLATE_MARKER_HEADER.fullmatch(first_line)
    if header is None:
        return "", "", ["plantilla sin cabecera de marcadores declarados"]
    markers = _TEMPLATE_MARKER.findall(header.group(1))
    if not markers:
        return "", "", ["plantilla sin marcadores declarados"]
    return text, hashlib.sha256(raw).hexdigest()[:12], markers


def _substitute_declared_markers(
    text: str, declared_markers: list[str], values: Mapping[str, object]
) -> tuple[str, list[str]]:
    """Substitute declared markers and reject incomplete renders.

    Before: ``text`` has the marker names declared by its header and ``values``
        contains the available replacement data.
    During: replace declared markers and inspect the complete result for
        residual double-brace markers.
    After: return rendered text and diagnostics; incomplete output is empty.
    """
    missing = sorted(
        marker
        for marker in declared_markers
        if marker not in values or values[marker] is None
    )
    if missing:
        return "", [f"marcador sin valor: {marker}" for marker in missing]
    rendered = text
    for marker in declared_markers:
        rendered = rendered.replace("{{" + marker + "}}", str(values[marker]))
    if "{{" in rendered or "}}" in rendered:
        return "", ["quedan marcadores sin sustituir en la plantilla"]
    return rendered, []


def latido_para_rol(texto: str, rol: str) -> str:  # noqa: C901 - validates all marker states
    """Recorta las secciones exclusivas del puesto solicitado.

    Before: ``texto`` contiene cero o mas marcas de puesto y ``rol`` debe ser
        uno de los puestos declarados por la plantilla.
    During: valida todas las marcas, aunque la salida solicitada sea de otro
        puesto, y conserva cada linea no marcada con sus finales originales.
    After: devuelve el texto sin marcas y sin las secciones del otro puesto;
        una estructura invalida levanta ``ValueError`` con linea y causa.
    """
    if rol not in _TEMPLATE_ROLES:
        raise ValueError(f"puesto desconocido: {rol}")

    output: list[str] = []
    open_role: str | None = None
    opening_line: int | None = None
    for number, line in enumerate(texto.splitlines(keepends=True), 1):
        content = line.rstrip("\r\n")
        match = _ROLE_MARKER_RE.fullmatch(content)
        if match is None:
            if _ROLE_MARKER_LIKE_RE.search(content):
                raise ValueError(f"linea {number}: marca de puesto mal escrita")
            if open_role is None or open_role == rol:
                output.append(line)
            continue

        action, marked_role = match.groups()
        if marked_role not in _TEMPLATE_ROLES:
            raise ValueError(f"linea {number}: puesto desconocido: {marked_role}")
        if action == "SOLO":
            if open_role is not None:
                raise ValueError(f"linea {number}: marca de puesto anidada")
            open_role = marked_role
            opening_line = number
            continue
        if open_role is None:
            raise ValueError(f"linea {number}: cierre de puesto sin apertura")
        if open_role != marked_role:
            raise ValueError(f"linea {number}: cierre de otro puesto")
        open_role = None
        opening_line = None

    if open_role is not None:
        raise ValueError(f"linea {opening_line}: marca de puesto sin cerrar")
    return "".join(output)


_HANDOFF_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[2]
    / "prompts"
    / "vuelo_pilares_templates"
    / "HANDOFF_PLANTILLA.md"
)
_STOP_CONSULT_MODE_PATH = Path(__file__).resolve().with_name("stop_consult_mode.py")
_HANDOFF_MARKERS = (
    "VUELO_ID",
    "RECEPTOR",
    "FLIGHT_DIR",
    "PYTHON",
    "MOTOR_ROOT",
    "CONSULT_MODE",
    "MANIFEST_PATH",
    "MANIFEST_SHA256",
)


def _resolve_handoff_dynamic_markers(
    flight_dir: Path, python_executable: str
) -> tuple[dict[str, str], list[str]]:
    """Resolve the live handoff mode and the unique daily startup manifest.

    Before: ``flight_dir`` identifies an existing flight and the supplied
    Python executable can invoke the flight control script.
    During: query ``stop_consult_mode.py status`` for that flight, require the
    single UTC-dated manifest instance, and hash its materialized bytes.
    After: return the three verifiable marker values or fail-closed problems.
    """
    resolved_flight_dir = Path(flight_dir).resolve()
    python_path = str(Path(python_executable).resolve())
    command = [
        python_path,
        str(_STOP_CONSULT_MODE_PATH),
        "status",
        "--flight-dir",
        str(resolved_flight_dir),
    ]
    try:
        status = subprocess.run(  # noqa: S603 - executable is the supplied flight Python
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {}, [f"HANDOFF: no se pudo consultar stop_consult_mode.py status: {exc}"]
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip()
        suffix = f": {detail}" if detail else ""
        return {}, [
            "HANDOFF: stop_consult_mode.py status fallo "
            f"con rc {status.returncode}{suffix}"
        ]
    mode_match = re.fullmatch(
        r"stop_consult_mode:\s*(off|observe|canary|block)", status.stdout.strip()
    )
    if mode_match is None:
        return {}, [
            "HANDOFF: salida no verificable de stop_consult_mode.py status: "
            + status.stdout.strip()
        ]

    design_dir = resolved_flight_dir / "diseno"
    expected_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    expected_manifest = design_dir / f"MANIFIESTO_ARRANQUE_ROLES_{expected_date}.md"
    try:
        manifest_candidates = sorted(design_dir.glob("MANIFIESTO_ARRANQUE_ROLES_*.md"))
    except OSError as exc:
        return {}, [f"HANDOFF: no se pudo inspeccionar el MANIFIESTO: {exc}"]
    if len(manifest_candidates) != 1:
        return {}, [
            "HANDOFF: se requiere exactamente una instancia de "
            "MANIFIESTO_ARRANQUE_ROLES_*.md; encontradas "
            f"{len(manifest_candidates)}"
        ]
    manifest_path = manifest_candidates[0]
    if manifest_path != expected_manifest:
        return {}, [
            f"HANDOFF: falta la instancia determinista UTC: {expected_manifest}"
        ]
    try:
        manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    except (OSError, UnicodeError) as exc:
        return {}, [
            "HANDOFF: no se pudo recomputar MANIFEST_SHA256 desde el fichero "
            f"materializado: {exc}"
        ]
    return {
        "CONSULT_MODE": mode_match.group(1),
        "MANIFEST_PATH": str(manifest_path).replace("\\", "/"),
        "MANIFEST_SHA256": manifest_sha256,
    }, []


def render_handoff_template(
    flight_dir: Path,
    receptor: str,
    motor_root: Path,
    python_executable: str,
    *,
    template: Path | None = None,
) -> tuple[int, str]:
    """Render the canonical handoff document for one flight.

    Before: roots and the existing ``--in-code`` receptor are supplied.
    During: read the handoff template and use the shared strict substitution.
    After: return rc 0 with canonical UTF-8 text, or rc 2 with diagnostics.
    """
    source_path = template or _HANDOFF_TEMPLATE_PATH
    text, _template_sha12, declared_markers = _read_template_source(source_path)
    if not text:
        return 2, _failure("", declared_markers)
    if tuple(declared_markers) != _HANDOFF_MARKERS:
        return 2, _failure(
            "",
            [
                "HANDOFF: marcadores declarados no coinciden con el contrato: "
                + " ".join(declared_markers)
            ],
        )
    dynamic_values, dynamic_problems = _resolve_handoff_dynamic_markers(
        flight_dir, python_executable
    )
    if dynamic_problems:
        return 2, _failure("", dynamic_problems)
    rendered, problems = _substitute_declared_markers(
        text,
        declared_markers,
        {
            "VUELO_ID": Path(flight_dir).resolve().name,
            "RECEPTOR": receptor,
            "FLIGHT_DIR": str(Path(flight_dir).resolve()).replace("\\", "/"),
            "PYTHON": str(Path(python_executable).resolve()).replace("\\", "/"),
            "MOTOR_ROOT": str(Path(motor_root).resolve()).replace("\\", "/"),
            **dynamic_values,
        },
    )
    if problems:
        return 2, _failure("", problems)
    return 0, rendered


def _validate_rendered_tick_orders(text: str) -> str:
    """Mark tick commands that cannot be copied and executed safely.

    Before: ``text`` is a fully interpolated heartbeat containing the selected
        versioned tick block.
    During: inspect each executable line for required flags and mark orders
    whose mandatory flags are absent.
    After: return the same document with invalid order lines replaced by an
    explicit diagnostic, leaving narrative text and valid orders unchanged.
    """

    order_pattern = re.compile(r"(?<!\S)--[a-z0-9-]+(?:=|\s|$)")
    lines = text.splitlines(keepends=True)
    in_tick = False
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_tick = not in_tick
            output.append(line)
            continue
        if not in_tick or not stripped or stripped.startswith("#"):
            output.append(line)
            continue
        problems: list[str] = []
        for script, required_flags in _TICK_ORDER_REQUIRED_FLAGS.items():
            if script not in stripped:
                continue
            present_flags = {
                match.group(0).strip("= ") for match in order_pattern.finditer(stripped)
            }
            if script == "flight_stall_check.py" and "--self-check" in present_flags:
                required_flags = ("--flight-dir",)
            missing = [flag for flag in required_flags if flag not in present_flags]
            if missing:
                problems.append(f"falta {missing[0]}")
            break
        if problems:
            ending = (
                "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            )
            diagnostic = f"ORDEN NO VALIDADA: {'; '.join(problems)} | {stripped}"
            output.append(f"{diagnostic}{ending}")
        else:
            output.append(line)
    return "".join(output)


def _render_from_template(args: argparse.Namespace) -> tuple[int, str]:
    """Render a heartbeat by substituting the canonical template markers.

    Before: ``args`` contains the new mode's template, full roster, role, and
    explicit D2 flag values; historical mode arguments are already excluded.
    During: validate template/roster/digest/value completeness, trim the other
        role's sections, compose the quota command once, substitute only
        declared markers, and prepend the D4 source header.
    After: return rc 0 and a marker-free document, or rc 2 with DIFERENCIAS
    diagnostics and no write side effect.
    """

    template = args.template if args.template is not None else _TICK_TEMPLATE_PATH
    text, template_sha12, declared_markers = _read_template_source(template)
    problems: list[str] = []
    if not text:
        problems.extend(declared_markers)
        return 2, _failure("", problems)
    problems.extend(_validate_reset_blocks(text))
    try:
        text = latido_para_rol(text, args.rol)
    except ValueError as exc:
        problems.append(f"marcas de puesto: {exc}")
    if args.template_sha12 is not None and args.template_sha12 != template_sha12:
        problems.append(
            "--template-sha12 no coincide: "
            f"esperado {args.template_sha12}, real {template_sha12}"
        )
    try:
        roster = json.loads(args.roster.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        problems.append(f"roster ilegible: {exc}")
        roster = None
    roster_values, roster_errors = _template_roster_values(roster, args.rol)
    problems.extend(roster_errors)

    values = {
        **roster_values,
        "ROL": args.rol,
        **{
            marker: getattr(args, attribute)
            for marker, attribute in _TEMPLATE_FLAG_MARKERS.items()
        },
    }
    quota_command, quota_problems = _compose_quota_command(
        values["COMANDO_CUPO_OPCIONAL"], args.ops_dir
    )
    values["COMANDO_CUPO_OPCIONAL"] = quota_command
    problems.extend(quota_problems)
    missing = sorted(
        marker
        for marker in declared_markers
        if marker not in values or values[marker] is None
    )
    problems.extend(f"marcador sin valor: {marker}" for marker in missing)
    if problems:
        return 2, _failure("", problems)

    rendered, substitution_problems = _substitute_declared_markers(
        text, declared_markers, values
    )
    if substitution_problems:
        problems.extend(substitution_problems)
        return 2, _failure("", problems)
    rendered = _validate_rendered_tick_orders(rendered)
    roster_sha12 = hashlib.sha256(args.roster.read_bytes()).hexdigest()[:12]
    source = (
        "<!-- GENERADO por render_latido.py --from-template; "
        f"Fuente: plantilla={template} sha12={template_sha12}; "
        f"roster={args.roster} sha12={roster_sha12}; rol={args.rol} -->"
    )
    return 0, f"ESTADO: VIGENTE\n{source}\n{rendered}"


def write_document(args: Any, output: str) -> int:
    """Write one rendered document to the requested output path.

    Before: ``args.out`` is a writable path and ``output`` is complete.
    During: write UTF-8 text without newline translation and report failures.
    After: return zero on success or two after printing a diagnostic.
    """
    try:
        args.out.write_text(output, encoding="utf-8", newline="")
    except (OSError, UnicodeError) as exc:
        sys.stdout.write(_failure("", [f"no se pudo escribir --out: {exc}"]))
        return 2
    return 0


def _main(argv: list[str] | None = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--from-template", action="store_true")
    parser.add_argument(
        "--predecessor", nargs="?", const="", default=None, help=argparse.SUPPRESS
    )
    parser.add_argument("--roster", required=False, type=Path)
    parser.add_argument(
        "--juicio", nargs="?", const="", default=None, help=argparse.SUPPRESS
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--template", type=Path, default=None)
    parser.add_argument("--template-sha12", default=None)
    parser.add_argument("--rol", choices=_TEMPLATE_ROLES, default=None)
    parser.add_argument("--handoff", action="store_true")
    parser.add_argument("--in-code", default=None)
    for attribute in _TEMPLATE_FLAG_MARKERS.values():
        option = "--" + attribute.replace("_", "-")
        options = [option, "--fl-dir"] if attribute == "flight_dir" else [option]
        parser.add_argument(*options, dest=attribute, default=None)
    args = parser.parse_args(argv)
    retired = []
    if args.predecessor is not None:
        retired.append("--predecessor")
    if args.juicio is not None:
        retired.append("--juicio")
    if retired:
        sys.stdout.write(
            _failure(
                "", [f"{name} fue retirada; use --from-template" for name in retired]
            )
        )
        return 2
    if args.handoff:
        if args.flight_dir is None or args.in_code is None or args.motor_root is None:
            output = _failure(
                "",
                ["--handoff requiere --fl-dir, --in-code y --motor-root"],
            )
            sys.stdout.write(output)
            return 2
        rc, output = render_handoff_template(
            args.flight_dir,
            args.in_code,
            args.motor_root,
            args.python or sys.executable,
            template=args.template,
        )
        if rc == 0 and args.out is not None:
            return write_document(args, output)
        elif rc != 0 or args.out is None:
            sys.stdout.write(output)
        return rc
    if args.from_template:
        mode_problems = []
        if args.rol is None:
            mode_problems.append("--rol es obligatorio con --from-template")
        if mode_problems:
            output = _failure("", mode_problems)
            sys.stdout.write(output)
            return 2
        if args.roster is None:
            output = _failure("", ["--roster es obligatorio con --from-template"])
            sys.stdout.write(output)
            return 2
        rc, output = _render_from_template(args)
        if args.out is None:
            sys.stdout.buffer.write(output.encode("utf-8"))
        elif rc == 0:
            return write_document(args, output)
        else:
            sys.stdout.write(output)
        return rc
    sys.stdout.write(_failure("", ["falta --from-template o --handoff"]))
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
