"""Derive the next flight heartbeat from a predecessor and a reduced roster.

Before: ``predecessor`` must be a UTF-8 heartbeat file with the documented
anchors, ``roster`` must contain exactly the three consumed roster objects.

During: the renderer validates and applies the closed R1, R2/R2b-fin, and R4-R7 rules. R1
substitutes identities and thread identifiers; R2 preserves the context
   cascade start with at most seven entries and R2b-fin preserves its unique
   ending; R4 forces ``ESTADO:
VIGENTE``; R5 detects explicit judgement holes and reports rc 3; R6 keeps the
single postcompaction anchor; and R7 corrects the ``X -> X`` handoff jump.
Protected cascade, postcompaction, and judgement spans are preserved while
the three judgement values are replaced. The derived cascade is bounded to
  the prepended context plus six predecessor entries, the live salto citations
  are bounded to two, and postcompaction history collapses to the own protocol
  plus a literal series reference. It can also calculate the
predecessor path's SHA-256 prefix with :func:`predecessor_sha12` for a
judgement supplied by a caller.

The input ``roster`` is the reduced three-object form: ``active_roles.orquestador``,
``active_roles.supervisor``, and ``cadena_contexto[0]`` with ``threadId`` and
``session_code``.  A real ``flight_roster.json`` (with ``since``, ``set_by``,
``estado``, ``version``, and other fields) must be reduced before calling this
function; passing it as-is returns rc 2.  The trigger is declared for the
saliente coordinator in its paquete de relevo; the lifecycle of scheduled tasks
(creating its own and deleting the predecessor's) is not part of this
specification.

After rendering, the post-derivacion check emits lines inside the DIFERENCIAS
block with the literal ``CHECK POST-DERIVACION: ``. Its ``rc 4`` means that the
check failed and ``--out`` was not written. Rule (a) runs in both modes, while
rule (b) runs only in ``--out`` mode. This is distinct from the ``rc 4`` of
``CERRAR_Y_SALTAR`` in ``ctx_acumulado`` (another CLI that prints ESTADO): the
literal ``CHECK POST-DERIVACION: `` identifies this command's source.

R7: the ``para el salto {own_new} -> {own_new}`` correction is applied only to
unprotected source pieces, never to protected cascade, postcompaction, or
judgement spans.

The versioned tick-block migration uses the strict predecessor marker
``<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->``. A predecessor that already contains
the three required command signatures is accepted; one without them is
rejected unless that exact marker is present, in which case the block is
injected from the versioned LATIDO template in the repository.

Limitation: predecessor-dated filenames (for example
``LATIDO_CO-xx_v7.1_20261108.md``) are copied as-is without correcting their
date. A handoff on another day must correct that date manually; this is out
of scope for this card, whose DoD lists identities only, and remains debt for
whoever measures the three real handoffs (CO-57 or its successor).

After: ``render_latido`` returns ``(0, text)`` for a complete derivation,
``(2, text)`` for a rule mismatch, foreign id, or unconsumed roster field, and
``(3, text)`` when a judgement is not supplied.  Every non-zero result carries
one ``DIFERENCIAS:`` line per problem.  The command-line interface writes the
same plain text to stdout and exits with that return code.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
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


_thread_id_load_error: Exception | None = None
try:
    _thread_id_path = Path(__file__).resolve().with_name("thread_id.py").resolve()
    _thread_id_name = "_flt_thread_id_" + str(_thread_id_path).replace(
        "\\", "_"
    ).replace(":", "_")
    _thread_id_spec = importlib.util.spec_from_file_location(
        _thread_id_name, _thread_id_path
    )
    if _thread_id_spec is None or _thread_id_spec.loader is None:
        raise ImportError("no se pudo cargar thread_id.py")
    _thread_id_module = importlib.util.module_from_spec(_thread_id_spec)
    try:
        _thread_id_spec.loader.exec_module(_thread_id_module)
        THREAD_ID_PATTERN = _thread_id_module.THREAD_ID_PATTERN
        THREAD_ID_TOKEN_PATTERN = _thread_id_module.THREAD_ID_TOKEN_PATTERN
    except Exception:
        raise
except Exception as _thread_id_exc:
    _thread_id_load_error = _thread_id_exc


_CASCADE_START = "la cascada es "
_CASCADE_END = " LATIDO DE PROGRESO"
# Before: a predecessor cascade may contain an unbounded historical chain.
# During: retain the new context entry and at most six predecessor entries.
# After: every derived cascade contains no more than seven entries.
_CASCADE_MAX_ENTRIES = 7
# Before: step 9 may repeat the same salto citation across predecessors.
# During: retain the first two matching citations in document order.
# After: the result has at most two live salto citations.
_MAX_SALTO_CITATIONS = 2
_TICK_VERSION_MARKER = "<!-- LATIDO_TICK_BLOCK_VERSION: 2 -->"
_TICK_BLOCK_END = "<!-- END LATIDO_TICK_BLOCK_VERSION: 2 -->"
_TICK_REQUIRED_SIGNATURES = (
    "check_roster_matches_acting_thread.py",
    "flight_stall_check.py",
    "tick_trace.py",
    "ctx_tick.py",
)
_TICK_SUPERVISORA_MARKER = "<!-- LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->"
_TICK_SUPERVISORA_END = "<!-- END LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1 -->"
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


def predecessor_sha12(predecessor: str | Path) -> str:
    """Return the first 12 hexadecimal SHA-256 characters of a predecessor.

    Before: ``predecessor`` must identify a readable file.
    During: the file is read as bytes and hashed without normalizing it.
    After: the exact path bytes produce a deterministic 12-character prefix;
    filesystem errors propagate unchanged to the caller.
    """

    return hashlib.sha256(Path(predecessor).read_bytes()).hexdigest()[:12]


def _read_predecessor(predecessor: str | Path) -> str:
    with Path(predecessor).open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _tick_block_present(text: str) -> bool:
    """Return whether text contains the complete tick command block.

    Before: ``text`` is the predecessor heartbeat text decoded without
    newline normalization.
    During: require each command signature that makes the guard executable;
    incidental prose mentioning only one command does not satisfy the check.
    After: return ``True`` only when all three required signatures are present.
    """

    return all(signature in text for signature in _TICK_REQUIRED_SIGNATURES)


def _template_tick_block(role: str = "coordinadora") -> str:
    """Read and extract the versioned tick block from the canonical template.

    Before: the repository template exists and contains paired version markers.
    During: read UTF-8 text and extract only the marked block, then verify its
    three command signatures before returning it.
    After: return the canonical LF-delimited block or raise ``ValueError`` with
    an explicit migration diagnostic.
    """

    try:
        template = _TICK_TEMPLATE_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(
            f"no se pudo leer la plantilla del bloque de tick: {exc}"
        ) from exc
    if role == "supervisora":
        marker, block_end = _TICK_SUPERVISORA_MARKER, _TICK_SUPERVISORA_END
    else:
        marker, block_end = _TICK_VERSION_MARKER, _TICK_BLOCK_END
    start = template.find(marker)
    end = template.find(block_end, start + len(marker))
    if start < 0 or end < 0:
        raise ValueError(
            "la plantilla no contiene el bloque de tick versionado completo"
        )
    block = template[start : end + len(block_end)]
    if "ctx_tick.py" not in block:
        raise ValueError(
            "la plantilla del bloque de tick no contiene sus tres comandos"
        )
    return block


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


def _ensure_tick_block(text: str) -> str:
    """Validate or explicitly migrate the predecessor tick command block.

    Before: ``text`` is a predecessor whose basic header has already passed
    validation; its line endings must be preserved.
    During: accept a complete block unchanged, or inject the canonical block
    only when the exact version marker occurs once. Without that marker, fail
    closed with a named ``DIFERENCIAS`` diagnostic at the caller.
    After: return text with a present block, preserving CRLF predecessors.
    """

    legacy_signatures = (
        "check_roster_matches_acting_thread.py",
        "flight_stall_check.py",
        "tick_trace.py",
    )
    if not any(
        marker in text for marker in (_TICK_VERSION_MARKER, _TICK_SUPERVISORA_MARKER)
    ) and all(signature in text for signature in legacy_signatures):
        return text
    coord_pair = (text.count(_TICK_VERSION_MARKER), text.count(_TICK_BLOCK_END))
    sup_pair = (text.count(_TICK_SUPERVISORA_MARKER), text.count(_TICK_SUPERVISORA_END))
    if coord_pair == (1, 1) and sup_pair == (1, 1):
        line_ending = "\r\n" if "\r\n" in text else "\n"
        for marker, block_end, role in (
            (_TICK_VERSION_MARKER, _TICK_BLOCK_END, "coordinadora"),
            (_TICK_SUPERVISORA_MARKER, _TICK_SUPERVISORA_END, "supervisora"),
        ):
            start = text.index(marker)
            end = text.index(block_end, start) + len(block_end)
            block = text[start:end]
            if "ctx_tick.py" not in block:
                canonical = (
                    _template_tick_block(role)
                    .replace("\r\n", "\n")
                    .replace("\n", line_ending)
                )
                text = text[:start] + canonical + text[end:]
        return text
    if _tick_block_present(text):
        return text
    if text.count(_TICK_VERSION_MARKER) != 1:
        raise ValueError(
            "bloque de tick ausente: falta el bloque versionado y la marca "
            f"{_TICK_VERSION_MARKER}"
        )
    block = _template_tick_block()
    line_ending = "\r\n" if "\r\n" in text else "\n"
    block = block.replace("\r\n", "\n").replace("\n", line_ending)
    anchor = f"{line_ending}13."
    position = text.find(anchor)
    if position < 0:
        separator = "" if text.endswith(("\n", "\r")) else line_ending
        return f"{text}{separator}{block}{line_ending}"
    return f"{text[:position]}{line_ending}{block}{text[position:]}"


def _judgement_spans(text: str) -> dict[str, tuple[int, int]]:
    lines = text.splitlines(keepends=True)
    if len(lines) < 2:
        raise ValueError("el predecesor no tiene linea de cabecera JUICIO")
    header_end = len(lines[0]) + len(lines[1])
    note_start = len(lines[0])
    note_end = text.find("\n", note_start)
    note_end = text.rfind("]", note_start, note_end) + 1
    if note_start < 0 or note_end <= note_start:
        raise ValueError("no se encontro ancla de JUICIO nota_derivacion")
    objective_match = re.search(
        r"\(ARRANQUE_[A-Z]+-\d+_\d{8}\.md s\.2: ", text[header_end:]
    )
    if objective_match is None:
        raise ValueError("no se encontro ancla de JUICIO objetivo_en_curso")
    objective_start = header_end + objective_match.start()
    depth = 0
    objective_end = None
    for position in range(objective_start, len(text)):
        character = text[position]
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                objective_end = position + 1
                break
    if objective_end is None:
        raise ValueError("no se encontro cierre de JUICIO objetivo_en_curso")
    return {
        "nota_derivacion": (note_start, note_end),
        "objetivo_en_curso": (objective_start, objective_end),
    }


def _derive_predecessor(
    text: str, cascade_start: int, cascade_end: int
) -> dict[str, Any]:
    own_match = re.search(
        r"Eres (CO-\d+), sesion coordinadora ACTIVA.*?tu hilo es ("
        + THREAD_ID_TOKEN_PATTERN
        + r"),",
        text,
        re.DOTALL,
    )
    supervisor_match = re.search(
        r"Tu supervisora es (CO-\d+) \((" + THREAD_ID_TOKEN_PATTERN + r")", text
    )
    step9_match = re.search(r"(?m)^9\. Contexto propio:.*$", text)
    if own_match is None or supervisor_match is None or step9_match is None:
        raise ValueError("identidades o paso 9 no derivables del predecesor")
    cascade_match = re.match(
        r"(CO-\d+) \((" + THREAD_ID_TOKEN_PATTERN + r")\)",
        text[cascade_start:cascade_end],
    )
    if cascade_match is None:
        raise ValueError("primer elemento de cascada no derivable")
    own_anchor = f"ARRANQUE_{own_match.group(1)} s.1"
    own_anchor_end = text.find(own_anchor)
    if own_anchor_end < 0:
        raise ValueError("ancla R2b de ARRANQUE no encontrada")
    post_start = own_anchor_end + len(own_anchor)
    if text[post_start : post_start + 3] == " y ":
        post_start += 1
    if text[post_start : post_start + 2] != "y ":
        raise ValueError("ancla R2b 'y ' no encontrada")
    post_end = text.find(" (procedimiento de ticket", post_start)
    if post_end < 0:
        raise ValueError("ancla final R2b no encontrada")
    return {
        "own_code": own_match.group(1),
        "own_id": own_match.group(2),
        "supervisor_code": supervisor_match.group(1),
        "supervisor_id": supervisor_match.group(2),
        "cascade_code": cascade_match.group(1),
        "cascade_id": cascade_match.group(2),
        "post_span": (post_start, post_end),
    }


def _roster_values(  # noqa: C901
    roster: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[str]]:
    errors: list[str] = []
    if _thread_id_load_error is not None:
        errors.append(f"thread_id.py no disponible: {_thread_id_load_error}")
    if not isinstance(roster, dict):
        return {}, {}, {}, ["campo de roster no consumido: roster debe ser dict"]
    if set(roster) != {"active_roles", "cadena_contexto"}:
        errors.append(
            "campo de roster no consumido: raiz debe contener exactamente "
            "active_roles y cadena_contexto"
        )
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, dict):
        errors.append("campo de roster no consumido: active_roles debe ser dict")
        active_roles = {}
    elif set(active_roles) != {"orquestador", "supervisor"}:
        errors.append(
            "campo de roster no consumido: active_roles debe contener exactamente "
            "orquestador y supervisor"
        )
    cadena_contexto = roster.get("cadena_contexto")
    if not isinstance(cadena_contexto, list):
        errors.append("campo de roster no consumido: cadena_contexto debe ser list")
        cadena_contexto = []
    elif len(cadena_contexto) != 1:
        errors.append(
            "campo de roster no consumido: cadena_contexto debe tener longitud 1"
        )
    locations = (
        ("active_roles.orquestador", active_roles.get("orquestador")),
        ("active_roles.supervisor", active_roles.get("supervisor")),
        ("cadena_contexto[0]", cadena_contexto[0] if cadena_contexto else None),
    )
    values: list[dict[str, str]] = []
    for location, value in locations:
        if not isinstance(value, dict):
            errors.append(f"campo de roster no consumido: objeto ausente en {location}")
            values.append({})
            continue
        extra = sorted(set(value) - {"threadId", "session_code"})
        missing = sorted({"threadId", "session_code"} - set(value))
        errors.extend(
            f"campo de roster no consumido: {key} en {location}" for key in extra
        )
        errors.extend(
            f"campo de roster ausente: {key} en {location}" for key in missing
        )
        errors.extend(
            f"campo de roster no consumido: {key} en {location} debe ser str no vacío"
            for key in ("threadId", "session_code")
            if key in value
            and (not isinstance(value[key], str) or not value[key].strip())
        )
        if isinstance(value.get("session_code"), str) and not re.fullmatch(
            r"[A-Z]+-[0-9]+", value["session_code"]
        ):
            errors.append(
                f"campo de roster no consumido: session_code en {location} "
                "no tiene la forma esperada"
            )
        if isinstance(value.get("threadId"), str) and not re.fullmatch(
            THREAD_ID_PATTERN, value["threadId"]
        ):
            errors.append(
                f"campo de roster no consumido: threadId en {location} "
                "no tiene la forma esperada"
            )
        values.append(value)
    return values[0], values[1], values[2], errors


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


def _replace_identity_tokens(
    text: str,
    protected: list[tuple[int, int, str]],
    replacements: dict[str, str],
    extra_transform: Callable[[str], str] | None = None,
) -> str:
    """Replace identity tokens in gaps and emit protected values.

    Before: ``text`` and non-overlapping protected spans use offsets into the
    same source string; ``replacements`` maps complete identity tokens.
    During: token replacement and the optional extra transform are applied to
    every unprotected piece, while protected values are emitted unchanged.
    After: returns the concatenated rendering and never transforms protected
    values.
    """
    alternatives = "|".join(
        re.escape(old) for old in sorted(replacements, key=len, reverse=True)
    )
    token_pattern = re.compile(rf"(?<![A-Za-z0-9-])({alternatives})(?![A-Za-z0-9-])")

    def replace_match(match: re.Match[str]) -> str:
        return replacements[match.group(1)]

    pieces: list[str] = []
    cursor = 0
    for start, end, value in sorted(protected):
        piece = token_pattern.sub(replace_match, text[cursor:start])
        pieces.append(extra_transform(piece) if extra_transform else piece)
        pieces.append(value)
        cursor = end
    piece = token_pattern.sub(replace_match, text[cursor:])
    pieces.append(extra_transform(piece) if extra_transform else piece)
    return "".join(pieces)


def _bound_cascade_text(cascade_text: str) -> str:
    """Bound the predecessor portion of a derived cascade.

    Before: ``cascade_text`` contains the predecessor's ordered cascade entries.
    During: keep only the first six entries, which become the six entries after
    the new context entry; remove the dangling separator at the cut.
    After: return an unchanged short cascade or a cleanly bounded cascade.
    """
    entries = list(re.finditer(r"CO-\d+ \(" + THREAD_ID_TOKEN_PATTERN, cascade_text))
    predecessor_limit = _CASCADE_MAX_ENTRIES - 1
    if len(entries) <= predecessor_limit:
        return cascade_text
    bounded = cascade_text[: entries[predecessor_limit].start()]
    bounded = re.sub(r"(?:\s*,\s*luego|\s*,|\s+y)\s*$", "", bounded)
    return bounded.rstrip()


_SALTO_CITATION_START_PATTERN = re.compile(
    r"El salto CO-\d+ -> CO-\d+ us(?:a)?(?:o)? la linea"
)
# Compatibility alias for focused tests that inspect the citation token.
_SALTO_CITATION_PATTERN = _SALTO_CITATION_START_PATTERN


def _bound_step9_citations(step9: str) -> str:
    """Bound salto citations and add the single live-source remission.

    Before: ``step9`` is the transformed step-9 line.
    During: retain the first two citation sentences, remove later sentences,
    normalize their separators, and insert one sentence naming both live source
    families immediately before the non-expiring-lot sentence when present.
    After: return step 9 with at most two citations and exactly one
    ``cadena_contexto`` remission sentence.
    """
    line_ending = "\r" if step9.endswith("\r") else ""
    content = step9[:-1] if line_ending else step9
    matches = list(_SALTO_CITATION_START_PATTERN.finditer(content))
    bounded = content
    if len(matches) > _MAX_SALTO_CITATIONS:
        removal_start = matches[_MAX_SALTO_CITATIONS].start()
        removal_end = content.find(" El lote NO CADUCA", removal_start)
        if removal_end < 0:
            removal_end = len(content)
        bounded = content[:removal_start] + content[removal_end:]
    remission = (
        "(historico de saltos y de la cascada: "
        "la cadena_contexto del roster en session_registry.json)."
    )
    bounded = bounded.replace(remission, "")
    bounded = re.sub(r" {2,}", " ", bounded).strip()
    bounded = re.sub(r"\s+El lote NO CADUCA", " El lote NO CADUCA", bounded)
    if " El lote NO CADUCA" in bounded:
        return (
            bounded.replace(" El lote NO CADUCA", f" {remission} El lote NO CADUCA", 1)
            + line_ending
        )
    if matches:
        last_kept = list(_SALTO_CITATION_START_PATTERN.finditer(bounded))[-1]
        return (
            bounded[: last_kept.end()]
            + f" {remission}"
            + bounded[last_kept.end() :]
            + line_ending
        )
    return f"{bounded} {remission}".strip() + line_ending


def render_latido(  # noqa: C901
    predecessor: str | Path,
    roster: dict[str, Any],
    juicios: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Render the successor heartbeat according to the closed derivation rules.

    Before: see the module contract; the input mapping is not modified.
    During: validates roster shape and ids, measures R2 anchors, applies
    R1-R4 outside protected spans, and fills or marks the three judgement values.
    R7 applies the salto correction only in unprotected source pieces.
    After: returns the rendered UTF-8 text and rc 0, 2, or 3 as documented;
    malformed input is reported as a plain ``DIFERENCIAS:`` diagnostic.
    """

    problems: list[str] = []
    try:
        text = _read_predecessor(predecessor)
        own, supervisor, context, roster_errors = _roster_values(roster)
        problems.extend(roster_errors)
        if problems:
            return 2, _failure(text, problems)
        # Preserve the predecessor-header error before checking/injecting the tick block.
        judgement_spans = _judgement_spans(text)
        text = _ensure_tick_block(text)
        judgement_spans = _judgement_spans(text)
        judgement_inputs = {
            name: (juicios or {}).get(name)
            for name in (
                "nota_derivacion",
                "objetivo_en_curso",
                "secciones_postcompactacion_nueva",
            )
        }
        invalid_judgements = [
            name
            for name, value in judgement_inputs.items()
            if value is not None and not isinstance(value, str)
        ]
        if invalid_judgements:
            return 2, _failure(
                "",
                [f"juicio no es texto: {name}" for name in invalid_judgements],
            )
        multiline_judgements = [
            name
            for name, value in judgement_inputs.items()
            if isinstance(value, str) and ("\r" in value or "\n" in value)
        ]
        if multiline_judgements:
            return 2, _failure(
                "",
                [f"juicio multilinea: {name}" for name in multiline_judgements],
            )

        cascade_anchor_count = text.count(_CASCADE_START)
        if cascade_anchor_count != 1:
            problems.append(f"regla R2: esperado 1, encontrado {cascade_anchor_count}")
        cascade_end_count = text.count(_CASCADE_END)
        if cascade_end_count != 1:
            problems.append(
                f"regla R2b-fin: esperado 1, encontrado {cascade_end_count}"
            )
        cascade_start = text.find(_CASCADE_START) + len(_CASCADE_START)
        cascade_end = text.find(_CASCADE_END, cascade_start)
        if cascade_start < len(_CASCADE_START) or cascade_end < 0:
            problems.append("regla R2: anclas de cascada incompletas")
            cascade_start = cascade_end = 0
        derived = _derive_predecessor(text, cascade_start, cascade_end)
        r6_anchor = f"ARRANQUE_{derived['own_code']} s.1"
        r6_count = text.count(r6_anchor)
        if r6_count != 1:
            problems.append(f"regla R6: esperado 1, encontrado {r6_count}")
        if (
            derived["supervisor_code"] != context["session_code"]
            or derived["supervisor_id"] != context["threadId"]
        ):
            problems.append(
                "roster.cadena_contexto[0] no coincide con la identidad de supervisora "
                "citada en el predecesor"
            )
        judgement_text = text
        for start, end in sorted(judgement_spans.values(), reverse=True):
            judgement_text = judgement_text[:start] + judgement_text[end:]
        all_ids = set(re.findall(THREAD_ID_TOKEN_PATTERN, judgement_text))
        frozen_ids = set(
            re.findall(THREAD_ID_TOKEN_PATTERN, text[cascade_start:cascade_end])
        )
        predecessor_identity_ids = {derived["own_id"], derived["supervisor_id"]}
        roster_ids = {own["threadId"], supervisor["threadId"], context["threadId"]}
        problems.extend(
            f"id mcp ajeno al roster: {item}"
            for item in sorted(
                all_ids - roster_ids - frozen_ids - predecessor_identity_ids
            )
        )

        if problems:
            return 2, _failure(text, problems)

        missing: list[str] = []
        judgement_values: dict[str, str] = {}
        for name in ("nota_derivacion", "objetivo_en_curso"):
            value = (juicios or {}).get(name)
            if value is None or value.strip() == "" or "[[JUICIO:" in value:
                missing.append(name)
                value = f"[[JUICIO:{name}]]"
            judgement_values[name] = value
        section_value = (juicios or {}).get("secciones_postcompactacion_nueva")
        if (
            section_value is None
            or section_value.strip() == ""
            or "[[JUICIO:" in section_value
        ):
            missing.append("secciones_postcompactacion_nueva")
            section_value = "[[JUICIO:secciones_postcompactacion_nueva]]"

        cascade_text = text[cascade_start:cascade_end]
        cascade_value = (
            f"{context['session_code']} ({context['threadId']}), luego "
            f"{_bound_cascade_text(cascade_text)}"
        )
        post_value = (
            f"y PROTOCOLO_POSTCOMPACTACION_{own['session_code']}.md "
            f"{section_value} (serie PROTOCOLO_POSTCOMPACTACION_CO-N.md del vuelo; "
            "historico consultable)"
        )
        protected = [
            (cascade_start, cascade_end, cascade_value),
            (derived["post_span"][0], derived["post_span"][1], post_value),
            (
                judgement_spans["nota_derivacion"][0],
                judgement_spans["nota_derivacion"][1],
                judgement_values["nota_derivacion"],
            ),
            (
                judgement_spans["objetivo_en_curso"][0],
                judgement_spans["objetivo_en_curso"][1],
                judgement_values["objetivo_en_curso"],
            ),
        ]
        replacements = {
            derived["own_code"]: own["session_code"],
            derived["supervisor_code"]: supervisor["session_code"],
            derived["own_id"]: own["threadId"],
            derived["supervisor_id"]: supervisor["threadId"],
            derived["cascade_code"]: context["session_code"],
            derived["cascade_id"]: context["threadId"],
        }

        def extra_transform(piece: str) -> str:
            transformed = piece.replace(
                f"para el salto {own['session_code']} -> {own['session_code']}",
                f"para el salto {own['session_code']} -> {_next_session_code(own['session_code'])}",
            )

            return transformed

        rendered = _replace_identity_tokens(
            text, protected, replacements, extra_transform=extra_transform
        )
        line9 = re.search(r"(?m)^9\. Contexto propio:.*$", rendered)
        if line9 is None:
            return 2, _failure(
                rendered, ["regla R3: parrafo del paso 9 ausente tras derivacion"]
            )
        bounded_step9 = _bound_step9_citations(line9.group(0))
        rendered = rendered[: line9.start()] + bounded_step9 + rendered[line9.end() :]

        first_newline = rendered.find("\n")
        line_ending = (
            "\r\n"
            if first_newline > 0 and rendered[first_newline - 1] == "\r"
            else "\n"
        )
        rendered = "ESTADO: VIGENTE" + line_ending + rendered.split("\n", 1)[1]
        if missing:
            return 3, _failure(
                rendered, [f"hueco de JUICIO no rellenado: {name}" for name in missing]
            )
        foreign_rendered_ids = sorted(
            set(re.findall(THREAD_ID_TOKEN_PATTERN, rendered)) - roster_ids - frozen_ids
        )
        if foreign_rendered_ids:
            return 2, _failure(
                rendered,
                [
                    f"id mcp ajeno al roster introducido por JUICIO: {item}"
                    for item in foreign_rendered_ids
                ],
            )
        markers = [
            match.group(1).strip()
            for match in re.finditer(
                r"\[\[JUICIO:([^\]\r\n]*)",
                rendered,
                re.MULTILINE,
            )
        ]
        known = {
            "nota_derivacion",
            "objetivo_en_curso",
            "secciones_postcompactacion_nueva",
        }
        unknown_markers = sorted(set(markers) - known)
        if unknown_markers:
            return 2, _failure(
                rendered,
                [f"marcador de JUICIO desconocido: {name}" for name in unknown_markers],
            )
        known_markers = sorted(set(markers) & known)
        if known_markers:
            return 3, _failure(
                rendered,
                [f"hueco de JUICIO no rellenado: {name}" for name in known_markers],
            )
        return 0, rendered
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        return 2, _failure("", [*problems, str(exc)])


def _failure(text: str, problems: list[str]) -> str:
    return text.rstrip("\n") + "\n\nDIFERENCIAS:\n" + "\n".join(problems) + "\n"


def _post_derivacion_paragraph_problems(text: str) -> list[str]:
    fragments = [
        re.sub(r"\s+", " ", fragment).strip()
        for fragment in re.split(r"(?<=\.)\s+|\r?\n", text)
    ]
    sentences = [fragment for fragment in fragments if fragment]
    problems: list[str] = []
    run_start: int | None = None
    run_count = 0

    def emit_run() -> None:
        nonlocal run_start, run_count
        if run_start is not None and run_count >= 2:
            prefix = sentences[run_start][:40]
            problems.append(
                f"parrafo repetido: {run_count} apariciones consecutivas de la frase '{prefix}'"
            )
        run_start = None
        run_count = 0

    for index in range(len(sentences) - 1):
        first = sentences[index]
        second = sentences[index + 1]
        matching = (
            len(first) >= 20
            and len(second) >= 20
            and (first == second or first.endswith(second))
        )
        if matching:
            if run_start is None:
                run_start = index
                run_count = 2
            else:
                run_count += 1
        else:
            emit_run()
    emit_run()
    return problems


def _post_derivacion_citation_token(text: str, start: int, end: int) -> str:
    delimiters = set(" \t\n,;()[]{}\"'=|")
    token_start = start
    while token_start > 0 and text[token_start - 1] not in delimiters:
        token_start -= 1
    return text[token_start:end]


def _post_derivacion_exempt_names(
    self_name: str | None, predecessor_name: str | None
) -> set[str]:
    pattern = r"LATIDO_CO-(\d+)_.*_(\d{8})\.md"
    if self_name is None or predecessor_name is None:
        return set()
    self_match = re.fullmatch(pattern, self_name)
    predecessor_match = re.fullmatch(pattern, predecessor_name)
    if self_match is None or predecessor_match is None:
        return set()
    pair_name = (
        f"LATIDO_SUPERVISORA_CO-{predecessor_match.group(1)}_sobre_"
        f"CO-{self_match.group(1)}_{self_match.group(2)}.md"
    )
    return {self_name, pair_name}


def _post_derivacion_citation_problems(
    text: str,
    resolve_dir: Path,
    self_name: str | None,
    predecessor_name: str | None,
) -> list[str]:
    exempt_names = _post_derivacion_exempt_names(self_name, predecessor_name)
    problems: list[str] = []
    for match in re.finditer(r"LATIDO_[A-Za-z0-9_.-]*\.md", text):
        token = _post_derivacion_citation_token(text, match.start(), match.end())
        basename = re.split(r"[\\/]", token)[-1]
        if basename in exempt_names:
            continue
        absolute = bool(
            re.match(r"^[A-Za-z]:[\\/]", token) or token.startswith(("\\\\", "//"))
        )
        candidate = Path(token) if absolute else Path(resolve_dir) / basename
        if not candidate.is_file():
            problems.append(f"cita LATIDO inexistente: {token}")
    return problems


def check_post_derivacion(
    text: str,
    resolve_dir: Path,
    self_name: str | None = None,
    predecessor_name: str | None = None,
) -> list[str]:
    """Check repeated paragraphs and staged heartbeat citations.

    Before: ``text`` is the rendered heartbeat and ``resolve_dir`` is the
    directory used to resolve non-absolute citations.

    During: the always-on repeated-paragraph rule runs first; citation checks
    run only when ``self_name`` is supplied, using the validated pair exemption.

    After: return problem messages without presentation prefixes, in rule order.
    """
    problems = _post_derivacion_paragraph_problems(text)
    if self_name is not None:
        problems.extend(
            _post_derivacion_citation_problems(
                text, resolve_dir, self_name, predecessor_name
            )
        )
    return problems


def _next_session_code(code: str) -> str:
    match = re.fullmatch(r"(.*?)(\d+)", code)
    if match is None:
        raise ValueError(f"session_code no numerico: {code}")
    return f"{match.group(1)}{int(match.group(2)) + 1}"


_TEMPLATE_MARKER_HEADER = re.compile(
    r"^\s*<!--\s*Marcadores declarados:\s*(.*?)\s*-->\s*$"
)
_TEMPLATE_MARKER = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_TEMPLATE_ROLES = ("coordinadora", "supervisora")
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

    Before: ``text`` is a fully interpolated heartbeat containing the two
    versioned tick blocks.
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
    During: validate template/roster/digest/value completeness, compose the
        quota command once, substitute only declared markers, and prepend the
        D4 source header.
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
        f"plantilla={template} sha12={template_sha12}; "
        f"roster={args.roster} sha12={roster_sha12}; rol={args.rol} -->"
    )
    return 0, f"ESTADO: VIGENTE\n{source}\n{rendered}"


def _main(argv: list[str] | None = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-template", action="store_true")
    parser.add_argument("--predecessor", type=Path)
    parser.add_argument("--roster", required=False, type=Path)
    parser.add_argument("--juicio", action="append", default=[])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--resolve-dir", type=Path, default=None)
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
            try:
                args.out.write_text(output, encoding="utf-8", newline="")
            except (OSError, UnicodeError) as exc:
                sys.stdout.write(_failure("", [f"no se pudo escribir --out: {exc}"]))
                return 2
        elif rc != 0 or args.out is None:
            sys.stdout.write(output)
        return rc
    if args.from_template:
        mode_problems = []
        if args.predecessor is not None:
            mode_problems.append("--from-template es excluyente con --predecessor")
        if args.juicio:
            mode_problems.append("--from-template es excluyente con --juicio")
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
            try:
                args.out.write_text(output, encoding="utf-8", newline="")
            except (OSError, UnicodeError) as exc:
                sys.stdout.write(_failure("", [f"no se pudo escribir --out: {exc}"]))
                return 2
        else:
            sys.stdout.write(output)
        return rc
    if args.predecessor is None:
        parser.error("--predecessor es obligatorio fuera de --from-template")
    try:
        roster = json.loads(args.roster.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        sys.stdout.write(_failure("", [f"no se pudo leer --roster: {exc}"]))
        return 2
    roster, reduce_errors = reduce_roster(roster)
    if reduce_errors:
        sys.stdout.write(_failure("", reduce_errors))
        return 2
    juicios: dict[str, str] = {}
    for item in args.juicio:
        name, separator, path = item.partition("=@")
        if not separator:
            parser.error("--juicio debe tener la forma nombre=@fichero")
        try:
            value = Path(path).read_text(encoding="utf-8")
            if value.endswith("\r\n"):
                value = value[:-2]
            elif value.endswith("\n"):
                value = value[:-1]
            juicios[name] = value
        except (OSError, UnicodeError) as exc:
            sys.stdout.write(_failure("", [f"no se pudo leer --juicio: {exc}"]))
            return 2
    known_juicios = {
        "nota_derivacion",
        "objetivo_en_curso",
        "secciones_postcompactacion_nueva",
    }
    unknown_juicios = sorted(set(juicios) - known_juicios)
    if unknown_juicios:
        sys.stdout.write(
            _failure(
                "",
                [
                    f"--juicio con nombre desconocido: {name}"
                    for name in unknown_juicios
                ],
            )
        )
        return 2
    rc, output = render_latido(args.predecessor, roster, juicios)
    if rc == 0:
        resolve_dir = (
            args.resolve_dir
            if args.resolve_dir is not None
            else (args.out.parent if args.out is not None else Path.cwd())
        )
        problems = check_post_derivacion(
            output,
            resolve_dir,
            self_name=args.out.name if args.out is not None else None,
            predecessor_name=args.predecessor.name,
        )
        if problems:
            sys.stdout.write(
                _failure(
                    output,
                    [f"CHECK POST-DERIVACION: {problem}" for problem in problems],
                )
            )
            return 4
    if args.out is None:
        sys.stdout.buffer.write(output.encode("utf-8"))
    else:
        try:
            args.out.write_text(output, encoding="utf-8", newline="")
        except (OSError, UnicodeError) as exc:
            sys.stdout.write(_failure("", [f"no se pudo escribir --out: {exc}"]))
            return 2
    return rc


if __name__ == "__main__":
    raise SystemExit(_main())
