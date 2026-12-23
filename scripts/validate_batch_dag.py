#!/usr/bin/env python3
"""
Validador de batch_dag.json (WOT-2026-022r)

Verifica que un DAG de grupos producido por /backlog-triage (esquema
"autonomous-batch-dag/v1" o "autonomous-batch-dag/v2") sea
estructuralmente valido antes de que un ejecutor (p.ej.
/orchestrate-pipeline) lo consuma.

Reglas de rechazo (exit 1):
1. Ciclo en el grafo de grupos (siguiendo depends_on_groups).
2. Inconsistencia entre depends_on_groups y blocks_groups: si G1 declara
   G2 en blocks_groups, G2 debe declarar G1 en depends_on_groups (y
   viceversa).
3. Grupo sin common_gate (falta la clave, es null, o es cadena vacia /
   solo espacios).
4. Solapamiento de shared_surfaces entre DOS GRUPOS INDEPENDIENTES (sin
   camino de dependencia entre ellos en ninguna direccion). Grupos
   conectados por un camino de dependencia (directo o transitivo) pueden
   compartir superficies: se ejecutan en serie, es seguro.
5. Basicos de esquema: "schema" en {autonomous-batch-dag/v1,
   autonomous-batch-dag/v2}; claves de grupo obligatorias presentes;
   "class" en {S, M, L}; id de grupo desconocido referenciado en
   depends_on_groups/blocks_groups; un mismo ticket apareciendo en dos
   grupos.
6. WOT-2026-055x (solo /v2): todo grupo con depends_on_groups == [] (raiz)
   debe declarar el campo surface_scan con sus tres claves de tipo correcto
   (executed: bool, coverage: str, method: str). Lo que se bloquea es el
   SILENCIO, no la ausencia de dato: `{executed: false, ...}` pasa. Los /v1
   validan exactamente como antes (rollout por bump de schema, D4).
7. WOT-2026-041v: las shared_surfaces inexistentes deben declararse como
   surfaces_to_create antes de ejecutar el plan, y las marcas no pueden
   apuntar a superficies ya existentes.

La regla 4 (solapamiento de superficies) es un camino de codigo
INDEPENDIENTE de las reglas 1 y 2 (ciclo / common_gate): debe poder
disparar sobre un DAG aciclico y con todos los grupos gateados (de lo
contrario la regla no tiene dientes). "Independiente" se calcula por
alcanzabilidad/ancestria en el DAG (camino transitivo), no solo por
aristas directas.

Uso:
    python scripts/validate_batch_dag.py <path-a-dag.json> [--json]
        [--tree-root <motor-root>] [--tree-root <destino>]

Salida:
- Exit 0: el DAG es valido.
- Exit 1: al menos un error encontrado (se listan todos, no solo el primero).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from typing import Any


# WOT-2026-023t: a cell that IS exactly a ticket id (fullmatch on the trimmed
# cell). Cell-based on purpose: the description cell of a backlog row cites
# OTHER ticket ids inside prose, and the word "pending" can appear inside
# prose too -- substring matching would count both (layout/cell trap measured
# in WOT-2026-024c). Prefix legacy-compat: WP-/WT- rows still resolve.
_TICKET_CELL_RE = re.compile(r"[A-Z]{2,4}-\d{4}-\d{3}[a-z]{0,2}")


REQUIRED_SCHEMA = "autonomous-batch-dag/v1"
SCHEMA_V2 = "autonomous-batch-dag/v2"
# WOT-2026-055x (D4): el validador admite AMBAS versiones. /v1 valida como
# siempre (sin exigencia de surface_scan); /v2 anade el gate del campo en
# grupos raiz. El rollout es por BUMP DE SCHEMA, no por fecha (generated_at
# ni se lee aqui y lo escribe el propio productor del DAG: un artefacto no
# elige su propia ancla).
SUPPORTED_SCHEMAS = (REQUIRED_SCHEMA, SCHEMA_V2)
VALID_CLASSES = {"S", "M", "L"}
REQUIRED_GROUP_KEYS = {
    "id",
    "tickets",
    "depends_on_groups",
    "blocks_groups",
    "shared_surfaces",
    "class",
    "autonomy_mode",
    "common_gate",
}


# ---------------------------------------------------------------------------
# WOT-2026-029a: CHECKPOINT MID-FLIGHT -- continuidad, no freno.
# Una compactacion o un cambio de sesion mata el contexto sin dejar handoff
# util. El schema admite ahora, de forma ADITIVA y OPCIONAL, que un grupo
# declare donde conviene cortar: `checkpoints: [{after_ticket, note}]`, y que
# el DAG declare `checkpoint_policy: soft|hard` (default soft).
#
# ALCANCE DELIBERADO: este validador valida la FORMA (tipo, no-vacio,
# after_ticket que pertenece al grupo) y emite la senal CHECKPOINT en su
# salida para que el runner la imprima al cerrar el ticket marcado. NO
# implementa la semantica de pausa: `hard` queda declarado para los planes que
# lo pidan, y quien lo consuma decide. Validar forma sin prometer semantica es
# lo que evita que este campo se convierta en un contrato que nadie cumple.
#
# ROJO MEDIDO 2026-08-27: `checkpoints: "no-soy-lista"`, `checkpoint_policy:
# 12345` y `after_ticket: -5` se aceptaban los tres con 0 errores.
# ---------------------------------------------------------------------------

VALID_CHECKPOINT_POLICIES = ("soft", "hard")
DEFAULT_CHECKPOINT_POLICY = "soft"


def _errors_checkpoint_after_ticket(
    after: Any, tickets: list[str], where: str
) -> list[str]:
    """Validate one checkpoint's `after_ticket` (id in the group, or index)."""
    if after is None:
        return [f"{where}: falta 'after_ticket'"]
    # bool is an int subclass: True would silently pass as index 1.
    if isinstance(after, bool) or not isinstance(after, (str, int)):
        return [
            f"{where}: 'after_ticket' debe ser id de ticket o indice, "
            f"no {type(after).__name__}"
        ]
    if isinstance(after, int):
        if after < 0:
            return [f"{where}: 'after_ticket' negativo ({after})"]
        if tickets and after >= len(tickets):
            return [
                f"{where}: 'after_ticket' {after} fuera de rango "
                f"(el grupo tiene {len(tickets)} ticket(s))"
            ]
        return []
    if tickets and after not in tickets:
        # Un checkpoint anclado a un ticket que no esta en el grupo no se
        # ejecutaria nunca: es una instruccion muerta, no un aviso.
        return [f"{where}: 'after_ticket' '{after}' no pertenece a este grupo"]
    return []


def _errors_single_checkpoint(cp: Any, tickets: list[str], where: str) -> list[str]:
    """Validate ONE checkpoint entry (form only)."""
    if not isinstance(cp, dict):
        return [f"{where}: debe ser un objeto, no {type(cp).__name__}"]

    errors = _errors_checkpoint_after_ticket(cp.get("after_ticket"), tickets, where)

    note = cp.get("note")
    if note is None:
        errors.append(f"{where}: falta 'note'")
    elif not isinstance(note, str) or not note.strip():
        errors.append(f"{where}: 'note' debe ser texto no vacio")
    return errors


def _errors_group_checkpoints(group: dict[str, Any]) -> list[str]:
    """Validate the OPTIONAL `checkpoints` list of one group (form only)."""
    gid = group.get("id")
    raw = group.get("checkpoints")
    if raw is None:
        return []

    if not isinstance(raw, list):
        return [
            f"grupo '{gid}': 'checkpoints' debe ser una lista, no {type(raw).__name__}"
        ]

    tickets = [t for t in (group.get("tickets") or []) if isinstance(t, str)]
    errors: list[str] = []
    for idx, cp in enumerate(raw):
        errors.extend(
            _errors_single_checkpoint(cp, tickets, f"grupo '{gid}': checkpoints[{idx}]")
        )
    return errors


def _errors_group_surfaces_to_create(group: dict[str, Any]) -> list[str]:
    """Validate the optional ``surfaces_to_create`` marker of one group.

    Before: ``group`` is a parsed DAG group, possibly without the optional
        marker.
    During: validates the marker's list shape and compares its text entries
        with this group's ``shared_surfaces`` using canonical comparison.
    After: returns one form error per invalid marker or entry, or an empty list.
    """
    if "surfaces_to_create" not in group:
        return []

    gid = group.get("id")
    raw = group.get("surfaces_to_create")
    if not isinstance(raw, list):
        return [
            f"grupo '{gid}': 'surfaces_to_create' debe ser una lista, "
            f"no {type(raw).__name__}"
        ]

    raw_shared = group.get("shared_surfaces")
    shared = raw_shared if isinstance(raw_shared, list) else []
    shared_norm = {
        _normalize_surface(surface) for surface in shared if isinstance(surface, str)
    }
    errors: list[str] = []
    for idx, surface in enumerate(raw):
        where = f"grupo '{gid}': surfaces_to_create[{idx}]"
        if not isinstance(surface, str) or not surface.strip():
            errors.append(
                f"{where} debe ser texto no vacio, no {type(surface).__name__}"
            )
        elif _normalize_surface(surface) not in shared_norm:
            errors.append(
                f"{where} '{surface}' tambien debe aparecer en shared_surfaces"
            )
    return errors


def _errors_checkpoint_policy(data: dict[str, Any]) -> list[str]:
    """Validate the OPTIONAL top-level `checkpoint_policy` (form only)."""
    policy = data.get("checkpoint_policy")
    if policy is None:
        return []
    if policy not in VALID_CHECKPOINT_POLICIES:
        return [
            f"'checkpoint_policy' invalida: {policy!r}; debe ser una de "
            f"{list(VALID_CHECKPOINT_POLICIES)} (default "
            f"'{DEFAULT_CHECKPOINT_POLICY}')"
        ]
    return []


def checkpoint_signals(data: dict[str, Any]) -> list[str]:
    """CHECKPOINT lines for the runner to print when it closes a marked ticket.

    Before: `data` is a schema-valid DAG. During: pure read. After: one line
    per declared checkpoint, carrying the policy in effect so the runner does
    not have to re-derive the default.
    """
    policy = data.get("checkpoint_policy") or DEFAULT_CHECKPOINT_POLICY
    out: list[str] = []
    groups = data.get("groups")
    if not isinstance(groups, list):
        return out
    for group in groups:
        if not isinstance(group, dict):
            continue
        for cp in group.get("checkpoints") or []:
            if not isinstance(cp, dict):
                continue
            out.append(
                f"CHECKPOINT [{policy}] grupo '{group.get('id')}' "
                f"after_ticket={cp.get('after_ticket')!r}: {cp.get('note')}"
            )
    return out


def _errors_group_surface_scan(group: dict[str, Any]) -> list[str]:
    """WOT-2026-055x (D3): valida la FORMA de `surface_scan` de un grupo raiz /v2.

    El triage declara el CROSS-TICKET SURFACE SCAN obligatorio sobre el FLT, y
    el DoD fija que lo que se bloquea es el SILENCIO, no la ausencia de dato:
    un grupo con `depends_on_groups: []` que no declara el campo no distingue
    "medido, sin solape" de "no pude medir" (contrato T-055X-001, DoD b).

    ALCANCE DECLARADO (no ampliar): se valida que las 3 claves existan y sean
    del tipo correcto (executed: bool, coverage: str, method: str). NO se
    valida que los valores sean CIERTOS: juzgar la verdad de la medicion exige
    un oraculo que este guard no tiene, y un guard que prometiera verificarlo
    aplicaria una vara mas floja que la que predica (WOT-2026-024u).
    `{executed: false, ...}` es una declaracion honesta de "no pude medir" y
    pasa: exigir cobertura real convertiria la falta de dato en bloqueo, que
    el NON-GOAL de T-055X-001 prohibe.

    Before: `group` es el grupo del DAG (dict), con `id` legible.
    During: puro, sin I/O; solo lee claves del dict.
    After: lista de errores de forma (vacia == forma correcta).
    """
    errors: list[str] = []
    gid = group.get("id")

    raw = group.get("surface_scan")
    if raw is None:
        return [
            f"grupo '{gid}': falta 'surface_scan' -- grupo raiz de un DAG /v2 "
            "debe declarar su escaneo de superficie cruzada: el SILENCIO se "
            "bloquea, la ausencia de dato no (WOT-2026-055x)"
        ]
    if not isinstance(raw, dict):
        return [
            f"grupo '{gid}': 'surface_scan' debe ser un objeto con "
            f"{{executed, coverage, method}}, no {type(raw).__name__} "
            "(WOT-2026-055x)"
        ]

    checks = {
        "executed": bool,
        "coverage": str,
        "method": str,
    }
    for key, expected in checks.items():
        value = raw.get(key)
        if value is None:
            errors.append(
                f"grupo '{gid}': 'surface_scan' no declara '{key}' "
                f"({expected.__name__}) (WOT-2026-055x)"
            )
        elif not isinstance(value, expected):
            errors.append(
                f"grupo '{gid}': 'surface_scan.{key}' debe ser "
                f"{expected.__name__}, no {type(value).__name__} "
                "(WOT-2026-055x)"
            )
    return errors


def _errors_single_group(
    group: dict[str, Any],
    group_ids: set[str],
    ticket_owner: dict[str, str],
    requires_surface_scan: bool = False,
) -> list[str]:
    """Validate one group's required keys, id, class, common_gate, tickets."""
    errors: list[str] = []
    gid = group.get("id")

    missing = REQUIRED_GROUP_KEYS - group.keys()
    if missing:
        errors.append(f"grupo '{gid}': faltan claves obligatorias: {sorted(missing)}")

    if isinstance(gid, str) and gid:
        if gid in group_ids:
            errors.append(f"id de grupo duplicado: '{gid}'")
        group_ids.add(gid)
    else:
        errors.append(f"grupo con 'id' invalido: {gid!r}")

    cls = group.get("class")
    if cls not in VALID_CLASSES:
        errors.append(
            f"grupo '{gid}': class '{cls}' invalida, debe ser uno de "
            f"{sorted(VALID_CLASSES)}"
        )

    gate = group.get("common_gate")
    if not isinstance(gate, str) or not gate.strip():
        errors.append(f"grupo '{gid}': common_gate ausente o vacio")

    for ticket in group.get("tickets") or []:
        if ticket in ticket_owner:
            errors.append(
                f"ticket '{ticket}' aparece en dos grupos: "
                f"'{ticket_owner[ticket]}' y '{gid}'"
            )
        else:
            ticket_owner[ticket] = gid

    # WOT-2026-029a: checkpoints opcionales, validados por FORMA.
    errors.extend(_errors_group_checkpoints(group))
    # WOT-2026-041v: creation markers are optional but form-checked always.
    errors.extend(_errors_group_surfaces_to_create(group))

    # WOT-2026-055x (D3 + D4): /v2 exige surface_scan SOLO en grupos raiz.
    # Un grupo con dependencias se ejecuta en serie tras ellas: el scan que
    # protege la ejecucion PARALELA no aplica a su silencio de superficie.
    if requires_surface_scan and not (group.get("depends_on_groups") or []):
        errors.extend(_errors_group_surface_scan(group))

    return errors


def _errors_unknown_refs(group: dict[str, Any], group_ids: set[str]) -> list[str]:
    """Validate depends_on_groups/blocks_groups reference known group ids."""
    errors: list[str] = []
    gid = group.get("id")
    for ref_field in ("depends_on_groups", "blocks_groups"):
        errors.extend(
            f"grupo '{gid}': '{ref_field}' referencia id desconocido '{ref}'"
            for ref in (group.get(ref_field) or [])
            if ref not in group_ids
        )
    return errors


def _errors_schema_basics(data: dict[str, Any]) -> list[str]:
    """Validate top-level schema tag and per-group required keys/enums."""
    errors: list[str] = []

    schema = data.get("schema")
    if schema not in SUPPORTED_SCHEMAS:
        errors.append(
            f"schema '{schema}' invalido: se esperaba uno de {list(SUPPORTED_SCHEMAS)}"
        )

    # WOT-2026-029a: politica de checkpoint opcional, validada por FORMA.
    errors.extend(_errors_checkpoint_policy(data))

    groups = data.get("groups")
    if not isinstance(groups, list):
        errors.append("falta 'groups' (debe ser una lista)")
        return errors

    group_ids: set[str] = set()
    ticket_owner: dict[str, str] = {}
    requires_surface_scan = schema == SCHEMA_V2

    for group in groups:
        if not isinstance(group, dict):
            errors.append(f"grupo invalido (no es objeto): {group!r}")
            continue
        errors.extend(
            _errors_single_group(group, group_ids, ticket_owner, requires_surface_scan)
        )

    for group in groups:
        if not isinstance(group, dict):
            continue
        errors.extend(_errors_unknown_refs(group, group_ids))

    return errors


def _build_depends_map(groups: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Map group id -> set of group ids it depends_on (raw, unvalidated refs kept)."""
    depends: dict[str, set[str]] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        gid = group.get("id")
        if not isinstance(gid, str):
            continue
        depends[gid] = set(group.get("depends_on_groups") or [])
    return depends


def _errors_cycle(groups: list[dict[str, Any]]) -> list[str]:
    """Detect cycles in the depends_on_groups graph via DFS coloring."""
    depends = _build_depends_map(groups)
    errors: list[str] = []

    white, gray, black = 0, 1, 2
    color: dict[str, int] = dict.fromkeys(depends, white)

    def visit(node: str, stack: list[str]) -> bool:
        color[node] = gray
        stack.append(node)
        for dep in depends.get(node, set()):
            if dep not in color:
                continue
            if color[dep] == gray:
                cycle = [*stack[stack.index(dep) :], dep]
                errors.append(
                    "ciclo detectado en depends_on_groups: " + " -> ".join(cycle)
                )
                return True
            if color[dep] == white and visit(dep, stack):
                return True
        stack.pop()
        color[node] = black
        return False

    for node in list(depends.keys()):
        if color[node] == white and visit(node, []):
            break

    return errors


def _errors_blocks_consistency(groups: list[dict[str, Any]]) -> list[str]:
    """If G1 blocks G2, then G2 must depend_on G1 (and vice versa)."""
    errors: list[str] = []
    depends = _build_depends_map(groups)

    for group in groups:
        if not isinstance(group, dict):
            continue
        gid = group.get("id")
        if not isinstance(gid, str):
            continue
        errors.extend(
            f"inconsistencia: grupo '{gid}' declara blocks_groups "
            f"'{blocked}', pero '{blocked}' no declara '{gid}' en "
            "depends_on_groups"
            for blocked in (group.get("blocks_groups") or [])
            if gid not in depends.get(blocked, set())
        )

    return errors


def _reachable(start: str, depends: dict[str, set[str]]) -> set[str]:
    """All groups reachable from start by following depends_on_groups edges."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        for dep in depends.get(node, set()):
            if dep not in seen:
                seen.add(dep)
                stack.append(dep)
    return seen


def _normalize_surface(surface: str) -> str:
    """Canonical form of a `shared_surfaces` path, for comparison ONLY.

    WOT-2026-022w: the scan used to compare RAW strings, so two groups declared
    INDEPENDENT could name the SAME file and pass. Verified false-negatives:
        'Scripts/A.py' vs 'scripts/a.py'   (case)
        'scripts/a.py' vs 'scripts\\a.py'   (separator)
        './scripts/a.py' vs 'scripts/a.py' (redundant prefix)
    On Windows all three are one file: the two groups would run in parallel and race
    on writes -- precisely what this scan exists to prevent.

    Normalizes: separator -> '/', collapses '.' segments, case-folds.

    Case-folding ALWAYS (not only on Windows) is deliberate and conservative: the
    failure modes are asymmetric. Over-matching serializes two groups that could have
    run in parallel (a small cost in wall-clock). Under-matching lets two groups write
    the same file concurrently (a corrupted run). When the DAG is portable and the
    executing platform is unknown, pay the cheap error.
    """
    text = surface.replace("\\", "/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    return "/".join(parts).casefold()


def _surface_exists(surface: str, tree_roots: list[Path]) -> bool:
    """Return whether a safe relative surface exists below any tree root.

    Before: ``surface`` is the raw path text from a DAG and ``tree_roots`` are
        candidate repository roots.
    During: rejects absolute, drive-qualified, parent-traversing, and blank
        paths, then probes the raw path spelling below each root.
    After: returns ``True`` only when one probe exists; filesystem errors count
        as non-existence and never escape this helper.
    """
    parts = _surface_relative_parts(surface)
    if parts is None:
        return False

    return any(_surface_exists_under_root(root, parts) for root in tree_roots)


def _surface_relative_parts(surface: str) -> tuple[str, ...] | None:
    """Return safe relative path parts, or ``None`` for an unsafe surface.

    Before: ``surface`` is the raw path text from a DAG.
    During: parses both slash styles and rejects blank, absolute, drive-based,
        parent-traversing, and empty paths.
    After: returns the original parsed parts only when the path is safe.
    """
    if not surface.strip():
        return None
    parsed = PureWindowsPath(surface)
    if parsed.drive or parsed.root or ".." in parsed.parts or not parsed.parts:
        return None
    return parsed.parts


def _surface_exists_under_root(root: Path, parts: tuple[str, ...]) -> bool:
    """Probe one raw surface path under one root, treating OSError as absent."""
    try:
        return root.joinpath(*parts).exists()
    except OSError:
        return False


def _surface_root_is_dir(root: Path) -> bool:
    """Return whether a tree root is a directory without leaking OSError."""
    try:
        return root.is_dir()
    except OSError:
        return False


def _surface_error_missing(group_id: Any, surface: str) -> str:
    """Build the WOT-2026-041v error for an unmarked missing surface."""
    return (
        f"grupo '{group_id}': shared_surfaces '{surface}' no existe en las "
        "raices indicadas; corregir la ruta o marcarla en "
        "surfaces_to_create (WOT-2026-041v)"
    )


def _surface_error_existing_mark(group_id: Any, surface: str) -> str:
    """Build the WOT-2026-041v error for a stale creation marker."""
    return (
        f"grupo '{group_id}': surfaces_to_create '{surface}' ya existe; "
        "corregir la ruta o quitar la marca de surfaces_to_create "
        "(WOT-2026-041v)"
    )


def _surface_group_records(
    groups: list[Any],
) -> tuple[list[tuple[Any, list[str], list[str]]], list[str]]:
    """Collect valid surface fields and malformed-field errors from groups."""
    errors: list[str] = []
    records: list[tuple[Any, list[str], list[str]]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        gid = group.get("id")
        raw_shared = group.get("shared_surfaces")
        if raw_shared is None:
            continue
        if not isinstance(raw_shared, list):
            errors.append(
                f"grupo '{gid}': 'shared_surfaces' debe ser una lista, "
                f"no {type(raw_shared).__name__}"
            )
            continue

        shared = [surface for surface in raw_shared if isinstance(surface, str)]
        for idx, surface in enumerate(raw_shared):
            if not isinstance(surface, str):
                errors.append(
                    f"grupo '{gid}': shared_surfaces[{idx}] debe ser texto, "
                    f"no {type(surface).__name__}"
                )
        raw_create = group.get("surfaces_to_create")
        markers = (
            raw_create
            if isinstance(raw_create, list)
            and all(isinstance(surface, str) for surface in raw_create)
            else []
        )
        records.append((gid, shared, markers))
    return records, errors


def _surface_existence_errors(
    records: list[tuple[Any, list[str], list[str]]],
    tree_roots: list[Path],
) -> list[str]:
    """Build missing-surface and stale-creation-marker errors."""
    existing_shared = {
        _normalize_surface(surface)
        for _, shared, _ in records
        for surface in shared
        if _surface_exists(surface, tree_roots)
    }
    marked = {
        _normalize_surface(surface) for _, _, markers in records for surface in markers
    }
    errors: list[str] = []
    for gid, shared, _ in records:
        for surface in shared:
            normalized = _normalize_surface(surface)
            if not _surface_exists(surface, tree_roots) and normalized not in marked:
                errors.append(_surface_error_missing(gid, surface))
    for gid, _, markers in records:
        for surface in markers:
            normalized = _normalize_surface(surface)
            if _surface_relative_parts(surface) is None:
                errors.append(
                    f"grupo '{gid}': surfaces_to_create '{surface}' debe ser "
                    "relativa a la raiz, sin '..' (WOT-2026-041v)"
                )
            elif _surface_exists(surface, tree_roots) or normalized in existing_shared:
                errors.append(_surface_error_existing_mark(gid, surface))
    return errors


def errors_surface_existence(data: dict[str, Any], tree_roots: list[Path]) -> list[str]:
    """Validate DAG surfaces against one or more repository roots.

    Before: ``data`` is a parsed DAG and ``tree_roots`` are the motor and
        destino roots supplied by the caller.
    During: checks root directories, collects valid shared surfaces and
        creation markers, then compares them by normalized form while probing
        the raw spelling on disk.
    After: returns all blocking existence/marker errors without raising for
        malformed group surface fields.
    """
    root_errors = [
        f"--tree-root no es una carpeta: {root}"
        for root in tree_roots
        if not _surface_root_is_dir(root)
    ]
    if root_errors:
        return root_errors

    groups = data.get("groups")
    if not isinstance(groups, list):
        return []

    records, errors = _surface_group_records(groups)
    errors.extend(_surface_existence_errors(records, tree_roots))
    return errors


def _errors_surface_overlap(groups: list[dict[str, Any]]) -> list[str]:
    """
    Independent code path: reject shared_surfaces overlap between two
    groups with NO dependency path connecting them in either direction
    (ancestor/descendant via depends_on_groups, transitive).
    """
    errors: list[str] = []
    depends = _build_depends_map(groups)

    valid_groups = [
        g for g in groups if isinstance(g, dict) and isinstance(g.get("id"), str)
    ]

    ancestors_or_descendants: dict[str, set[str]] = {}
    for group in valid_groups:
        gid = group["id"]
        ancestors_or_descendants[gid] = _reachable(gid, depends)

    # Add reverse direction (descendants): if A reaches B, B is connected to A too.
    for gid, reached in list(ancestors_or_descendants.items()):
        for other in reached:
            ancestors_or_descendants.setdefault(other, set()).add(gid)

    n = len(valid_groups)
    for i in range(n):
        for j in range(i + 1, n):
            g1 = valid_groups[i]
            g2 = valid_groups[j]
            id1, id2 = g1["id"], g2["id"]

            connected = id2 in ancestors_or_descendants.get(
                id1, set()
            ) or id1 in ancestors_or_descendants.get(id2, set())
            if connected:
                continue

            # WOT-2026-022w: comparar por la ruta NORMALIZADA, no por la cadena cruda.
            # Se conserva la ruta ORIGINAL para el mensaje (el usuario debe ver lo que
            # escribio, no una forma canonica que no reconoce).
            norm1 = {_normalize_surface(s): s for s in g1.get("shared_surfaces") or []}
            norm2 = {_normalize_surface(s): s for s in g2.get("shared_surfaces") or []}
            overlap = set(norm1) & set(norm2)
            if overlap:
                shown = sorted(
                    {norm1[k] for k in overlap} | {norm2[k] for k in overlap}
                )
                errors.append(
                    f"solapamiento de shared_surfaces entre grupos "
                    f"independientes '{id1}' y '{id2}': {shown}"
                )

    return errors


# ---------------------------------------------------------------------------
# WOT-2026-043w: HECHO-Y-NO-ARCHIVADO. `_errors_live_backlog` asks only whether
# a ticket is still a `pending` row. A row can be pending AND already carry a
# STRUCTURED TERMINAL SIGNAL written by a human closing it in place -- the work
# is done, the archiving never happened -- and the DAG citing it passes every
# mechanical gate at exit 0. Measured 2026-08-27 on a fixture carrying the three
# real shapes: 0 errors. The plan flies a ticket that no longer exists as work.
#
# The patterns are OWN CONSTANTS on purpose: importing the triage extractor
# (a private helper of another module) would create a circular dependency and
# couple this gate to an internal it does not own.
# ---------------------------------------------------------------------------
_TERMINAL_SIGNAL_RES = (
    # "RESUELTO 2026-08-01: ..." -- closed in place, with the date IN the row.
    re.compile(r"(?<![\w-])RESUELTO\s+\d{4}-\d{2}-\d{2}", re.IGNORECASE),
    # "SUPERSEDED por WOT-2026-800z" -- superseded BY A LIVE ID.
    re.compile(r"(?<![\w-])SUPERSEDED\s+por\s+[A-Z]{2,4}-\d{4}-\w+", re.IGNORECASE),
    # "ABSORBIDA por WOT-2026-800y" -- absorbed BY A LIVE ID.
    re.compile(r"(?<![\w-])ABSORBIDA\s+por\s+[A-Z]{2,4}-\d{4}-\w+", re.IGNORECASE),
)


def _terminal_signal_rows(text: str) -> dict[str, str]:
    """Map ticket id -> the terminal signal found in ITS OWN live row.

    Before: text is the raw markdown of the live backlog queue.
    During: scans table rows only; a row must be `pending` (same cell rule as
            `_pending_tickets_in_backlog`) AND carry one of the terminal
            signals. The id is read from a CELL, never from prose -- a ficha
            that MENTIONS another id would otherwise be credited as that
            ticket's own row.

            The signal is credited to the row's OWNER ONLY: the FIRST
            ticket-shaped cell, which is the `Ticket` column. A live row cites
            OTHER ids in other cells (`Depende de` is the common one), and
            those cells are NOT that ticket's row.
    After: returns {ticket_id: matched signal text}; no I/O, no mutation.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        if "pending" not in cells:
            continue
        # WOT-2026-043w (correccion, bucle L2601 H1): el DUENO de la fila es la
        # PRIMERA celda con forma de ticket (columna `Ticket`). Acreditar la
        # senal a TODOS los ids de la fila era un falso positivo MEDIDO: una
        # fila cuyo `Depende de` cita otro ticket le acreditaba el `RESUELTO`
        # del dueno, y ese DONE_NOT_ARCHIVED espurio bloquea un plan sano.
        # Medido en el corpus vivo: 13 filas pending con >1 id (0 con senal
        # HOY, luego el defecto estaba LATENTE, no disparando).
        owner = next((c for c in cells if _TICKET_CELL_RE.fullmatch(c)), None)
        if owner is None:
            continue
        for pattern in _TERMINAL_SIGNAL_RES:
            match = pattern.search(line)
            if match:
                found.setdefault(owner, match.group(0))
                break
    return found


def _pending_tickets_in_backlog(text: str) -> set[str]:
    """Ticket ids that appear in a LIVE `pending` row of the backlog.

    Before: text is the raw markdown of the live backlog queue.
    During: scans table rows only (lines starting with '|'); a ticket counts
            as pending iff the SAME row has one cell that IS the ticket id
            (fullmatch, trimmed) and another cell exactly equal to 'pending'.
            Cell-based, never substring: prose cells cite other ticket ids and
            may contain the word 'pending' (trap measured in WOT-2026-024c).
    After: returns the set of pending ticket ids; no I/O, no mutation.
    """
    pending: set[str] = set()
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        if "pending" not in cells:
            continue
        pending.update(c for c in cells if _TICKET_CELL_RE.fullmatch(c))
    return pending


def _errors_live_backlog(data: dict[str, Any], backlog_text: str) -> list[str]:
    """WOT-2026-023t: freshness is SEMANTIC, not `motor == HEAD`.

    A schema-valid DAG can be DEAD: the inaugural run consumed a DAG whose
    recommended_start ticket was already closed and archived, and only a human
    caught it. The correct gate, run when the batch STARTS: every ticket of
    `groups` must still be a `pending` row in the live backlog queue. A DAG
    citing a ticket that is archived/completed/absent is a dead DAG -> the
    executor returns it to the triage (re-triage), never patches around it.
    (`state_at_triage.motor != HEAD` is deliberately NOT an error: the motor
    HEAD advances with every close of the batch itself, so an equality gate
    would self-block after the first ticket; it is only a WARN via --head-sha.)
    """
    errors: list[str] = []
    groups = data.get("groups")
    if not isinstance(groups, list):
        return errors
    pending = _pending_tickets_in_backlog(backlog_text)
    # WOT-2026-043w: a row can be pending AND already done-in-place.
    terminal = _terminal_signal_rows(backlog_text)
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_id = group.get("id", "<sin id>")
        tickets = group.get("tickets")
        if not isinstance(tickets, list):
            continue
        errors.extend(
            f"frescura (WOT-2026-023t): el ticket '{ticket}' del grupo "
            f"'{group_id}' no esta 'pending' en la cola viva del backlog -- "
            f"DAG muerto, devolver al triage (re-triage), no ejecutarlo"
            for ticket in tickets
            if isinstance(ticket, str) and ticket not in pending
        )
        errors.extend(
            f"DONE_NOT_ARCHIVED (WOT-2026-043w): el ticket '{ticket}' del "
            f"grupo '{group_id}' sigue 'pending' pero su propia fila lleva "
            f"senal terminal ({terminal[ticket]!r}) -- el trabajo esta HECHO y "
            f"sin archivar; archivar la fila, no volarla"
            for ticket in tickets
            if isinstance(ticket, str) and ticket in terminal
        )
    return errors


# ---------------------------------------------------------------------------
# WOT-2026-046h: condition 3 (`contabilidad_completa`) had NO teeth.
# `prompts/orchestrator_autonomous_ticket_batch.md, seccion del bloque PREDICATE` fixes the accounting
# universe as the tickets listed in `groups[]` (WOT-2026-025q), and requires
# that a `tickets[]` entry belonging to NO group be ENUMERATED as excluded,
# "never silently omitted". The validator checked NEITHER half: measured on
# the real DAG `backlog_triage_20260820-024142.json`, `WOT-2026-055h` sits in
# a group while being ABSENT from `tickets[]` entirely -- untriaged, with no
# `classification` and no `evidence_label` -- and the validator returned
# `exit 0`. The barrier existed and did not bite where the failure happens.
# ---------------------------------------------------------------------------

# Keys whose entries enumerate a ticket as DELIBERATELY excluded from the
# accounting universe. The contract says "in the DAG or in the batch_run
# accounting note"; this CLI only sees the DAG, so it accepts any of these.
_EXCLUSION_KEYS = (
    "requires_human",
    "premise_verify",
    "excluded",
    "excluded_tickets",
    # Measured on a REAL closed-flight DAG (backlog_triage_output_044_CERRADO):
    # the enumeration of deliberate exclusions lives under this name. Omitting
    # it made this check report 3 false positives on a historically correct DAG.
    "excluded_from_flight",
)


# De las claves de arriba, solo estas EXCLUYEN del vuelo. `premise_verify` NO:
# significa "re-mide la premisa antes de volar", y un ticket puede estar
# legitimamente AGENDADO y marcado para re-verificar a la vez. Medido 2026-08-23:
# tratarla como exclusion produjo 22 falsos positivos sobre 42 DAGs reales del
# destino (p.ej. `backlog_triage_20260814-165708.json`, donde `WOT-2026-054p` y
# `054u` estan agendados Y en `premise_verify` con su razon -- que es correcto).
_BLOCKING_EXCLUSION_KEYS = (
    "requires_human",
    "excluded",
    "excluded_tickets",
    "excluded_from_flight",
)


def _ticket_ids(entries: Any) -> set[str]:
    """Ticket ids from a list whose items are either bare strings or objects.

    `tickets[]` carries objects (`{"id": ..., "classification": ...}`) while
    `groups[].tickets` carries bare id strings; the exclusion lists use both
    shapes across real DAGs. Accepting both is deliberate, not laxity: this
    helper answers "which ids are named here", nothing else.

    Before: `entries` is whatever the JSON held (may be any type).
    During: pure; no I/O, no mutation.
    After: returns the set of ids found. Never raises on malformed input.
    """
    ids: set[str] = set()
    if not isinstance(entries, list):
        return ids
    for entry in entries:
        if isinstance(entry, str):
            ids.add(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("id"), str):
            ids.add(entry["id"])
    return ids


def _errors_accounting(data: dict[str, Any]) -> list[str]:
    """WOT-2026-046h: enforce condition 3 (`contabilidad_completa`).

    Two failures, deliberately kept DISTINCT because they mean opposite things:

    (a) A ticket scheduled in `groups[]` but ABSENT from `tickets[]`: it is in
        the accounting universe yet was never triaged, so it carries no
        classification and no evidence. This is the defect measured on the real
        DAG and it is the more dangerous of the two -- the executor would fly a
        ticket the triage never assessed.
    (b) A `tickets[]` entry in NO group and NOT enumerated as excluded: the F3
        ambiguity the contract names verbatim ("never silently omitted").

    A DAG with no root `tickets[]` key at all is NOT an error: this CLI also
    validates generic/handwritten DAGs that carry only `groups[]`, and the
    accounting universe is well defined without the triage roster.

    Before: `data` is the parsed DAG root object.
    During: pure set arithmetic; no I/O, no mutation of `data`.
    After: returns a list of error strings (empty == accounting is complete).
    """
    errors: list[str] = []
    if "tickets" not in data:
        return errors

    rostered = _ticket_ids(data.get("tickets"))
    # Not every DAG's `tickets[]` is a full triage ROSTER. Measured on a real
    # closed flight (backlog_triage_output_044_CERRADO.json): there `tickets[]`
    # enumerates ONLY the excluded entries (`{id, note}`), while the flown
    # tickets live solely in `groups[]`. Reading that as "untriaged" produced 4
    # false positives on a DAG that was correct for its own schema variant.
    # The discriminator is SHAPE, not count: a roster labels its entries
    # (`classification` / `evidence_label`); an exclusion list only annotates.
    is_roster = any(
        isinstance(e, dict) and ("classification" in e or "evidence_label" in e)
        for e in (data.get("tickets") or [])
    )
    grouped: set[str] = set()
    groups = data.get("groups")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                grouped.update(
                    tk for tk in (group.get("tickets") or []) if isinstance(tk, str)
                )

    if is_roster:
        errors.extend(
            f"contabilidad (WOT-2026-046h): el ticket '{ticket}' esta en un grupo "
            f"pero NO figura en 'tickets[]': entra en el universo de contabilidad "
            f"sin haber pasado por el triaje (sin classification ni evidence_label)"
            for ticket in sorted(grouped - rostered)
        )

    if is_roster:
        excluded: set[str] = set()
        for key in _EXCLUSION_KEYS:
            excluded |= _ticket_ids(data.get(key))

        # LIMITE DECLARADO (adjudicado por BA12 en el bucle L700): un `note`
        # meramente informativo ("pendiente de revision") contaria como
        # exclusion sin serlo. Es real y se asume: en los DAG medidos el `note`
        # SIEMPRE es una razon de exclusion ("Excluido", "NO ejecutable",
        # "fuera del foco"), y exigir mas estricto resucitaria los 4 falsos
        # positivos medidos sobre un DAG historicamente correcto. Se prefiere
        # rechazar lo hipotetico a romper lo real; si algun dia un DAG usa
        # `note` como campo libre, el discriminante debe pasar a una clave
        # explicita (`excluded_reason`) en vez de endurecerse aqui.
        #
        # An entry that ANNOTATES itself (`note`) is a self-evident exclusion:
        # the contract asks for the exclusion to be enumerated with a reason,
        # and the note IS the reason. Refuted by the adversarial loop (L700,
        # BA11) and reproduced: a MIXED `tickets[]` -- mostly `{id, note}`
        # exclusions plus a single labelled entry -- flipped `is_roster` on and
        # then flagged those annotated exclusions as silent omissions. Reading
        # the shape PER ENTRY instead of per LIST removes that false positive
        # without weakening the check: an entry with neither a group, a note,
        # nor an enumeration is still an error.
        excluded |= {
            e["id"]
            for e in (data.get("tickets") or [])
            if isinstance(e, dict)
            and isinstance(e.get("id"), str)
            and str(e.get("note") or "").strip()
        }

        errors.extend(
            f"contabilidad (WOT-2026-046h): el ticket '{ticket}' de 'tickets[]' no "
            f"pertenece a ningun grupo y NO esta enumerado como excluido en "
            f"{list(_EXCLUSION_KEYS)}: omision silenciosa (condicion 3, F3)"
            for ticket in sorted((rostered - grouped) - excluded)
        )

    return errors


# WOT-2026-046h (F-4, same surface, fused per the ticket): a DAG could stamp
# `evidence_label: VERIFICADO` with no probe and pass `exit 0` (measured H-7 in
# the same session). This CLI cannot verify a probe ran -- that is not knowable
# from the JSON -- so it enforces the part that IS checkable: the label must be
# PRESENT and one of the contract's values. An absent label is the silent case.
# La FUENTE del enum es el prompt que PRODUCE el artefacto:
# `prompts/backlog_triage.md, Fase 1 y Salida obligatoria (evidence_label)` declara "VERIFICADO|INFERIDO|REQUIERE_HUMANO".
# Medido 2026-08-22, primer uso real de esta barrera: se habia escrito
# `NO_VERIFICADO` (que no aparece en NINGUN prompt ni skill del motor) y se
# habia OMITIDO `REQUIERE_HUMANO` (presente en multiples DAGs reales del
# destino). Resultado: falso ROJO que bloqueaba un triaje legitimo. Leccion
# cableada aqui: el enum de un validador se copia del contrato productor, no
# se reconstruye de memoria.
_VALID_EVIDENCE_LABELS = {"VERIFICADO", "INFERIDO", "REQUIERE_HUMANO"}


def _errors_scheduled_and_excluded(data: dict[str, Any]) -> list[str]:
    """Un ticket NO puede estar AGENDADO y EXCLUIDO a la vez.

    Medido 2026-08-23: un plan de vuelo reintrodujo `WOT-2026-055f` en `groups[]`
    mientras seguia enumerado en `requires_human` -- su premisa estaba refutada y
    un triaje previo ya lo habia clasificado REQUIERE_HUMANO. El validador daba
    `rc=0` porque ese DAG usa la variante SIN `tickets[]` raiz, y toda la
    contabilidad vive detras de esa guarda.

    Esta comprobacion va APARTE a proposito: la contradiccion es INTERNA al DAG
    (dos de sus propias listas se contradicen) y por tanto es visible en las DOS
    variantes de esquema. El contrato del ejecutor es literal: "Do NOT execute
    REQUIERE_HUMANO or DISENO_PRIMERO tickets. Ever."

    Before: `data` es el objeto raiz del DAG.
    During: aritmetica de conjuntos pura; sin I/O.
    After: un error por ticket en la interseccion. Nunca lanza.
    """
    grouped: set[str] = set()
    groups = data.get("groups")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                grouped.update(
                    tk for tk in (group.get("tickets") or []) if isinstance(tk, str)
                )

    excluded: set[str] = set()
    for key in _BLOCKING_EXCLUSION_KEYS:
        excluded |= _ticket_ids(data.get(key))

    return [
        f"contabilidad (WOT-2026-046h): el ticket '{ticket}' esta AGENDADO en un "
        f"grupo y a la vez ENUMERADO como excluido en "
        f"{list(_BLOCKING_EXCLUSION_KEYS)}: contradiccion interna del DAG -- "
        f"o se vuela o se excluye, no ambas"
        for ticket in sorted(grouped & excluded)
    ]


def _errors_evidence_label(data: dict[str, Any]) -> list[str]:
    """WOT-2026-046h (F-4): every ROSTERED ticket declares a valid evidence_label.

    Scoped to entries of `tickets[]` that are objects: a DAG whose roster is a
    plain list of id strings predates the labelled schema and is left alone
    (backward compatible on purpose -- this check adds teeth, it does not
    retroactively invalidate older artifacts).

    Before: `data` is the parsed DAG root object.
    During: pure; no I/O.
    After: returns error strings for missing/invalid labels.
    """
    errors: list[str] = []
    entries = data.get("tickets")
    if not isinstance(entries, list):
        return errors
    # Same shape guard as _errors_accounting: in the exclusion-list variant the
    # entries are `{id, note}` and never promised a label. Demanding one there
    # would flag a historically correct DAG (measured: 4 false positives).
    if not any(
        isinstance(e, dict) and ("classification" in e or "evidence_label" in e)
        for e in entries
    ):
        return errors
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        # Same per-entry rule as the accounting check: an annotated exclusion
        # is not a roster row and never promised an evidence label.
        if str(entry.get("note") or "").strip():
            continue
        ticket = entry.get("id", "<sin id>")
        if "evidence_label" not in entry:
            errors.append(
                f"evidencia (WOT-2026-046h): el ticket '{ticket}' de 'tickets[]' "
                f"no declara 'evidence_label' (VERIFICADO/INFERIDO sin marcar)"
            )
            continue
        label = entry.get("evidence_label")
        if label not in _VALID_EVIDENCE_LABELS:
            errors.append(
                f"evidencia (WOT-2026-046h): el ticket '{ticket}' declara "
                f"evidence_label {label!r} invalido, debe ser uno de "
                f"{sorted(_VALID_EVIDENCE_LABELS)}"
            )
    return errors


def _errors_emission_order(
    data: dict[str, Any], groups: list[dict[str, Any]]
) -> list[str]:
    """WOT-2026-059i: validate the EMITTED SEQUENCE, not only the graph.

    Cycle detection proves the depends_on_groups GRAPH is acyclic; it says
    nothing about the order in which groups[] LISTS them. A DAG whose
    dependent group is listed BEFORE its dependency validates clean, and a
    sequential executor reaches the blocked group with no classified cause
    (it is neither a hard_stop nor a recoverable cause). Measured live by
    bucle L1600 on the corrected WOT-2026-059g DAG; the barrier was missing.

    Two checks, matching the ficha's DoD:
    (a) no group may appear in groups[] BEFORE a group it depends on;
    (b) if the DAG declares `recommended_start`, it must be the FIRST element
        of groups[].
    (b) is conditional BY DESIGN: a DAG without `recommended_start` (e.g. the
    WOT-2026-023u independent-pairs fixture) has nothing to pin, and demanding
    the field would break the pinned invariant that list order is not the DAG
    for independent groups.

    Before: ``data`` is the parsed DAG; ``groups`` its (already-typed) list.
    During: pure index arithmetic over group ids; unknown refs are ignored
        (they are `_errors_unknown_refs`'s business).
    After: one error per out-of-order edge / misplaced recommended_start.
    """
    errors: list[str] = []
    ids = [
        g.get("id")
        for g in groups
        if isinstance(g, dict) and isinstance(g.get("id"), str)
    ]
    position = {gid: i for i, gid in enumerate(ids)}
    depends = _build_depends_map(groups)
    for gid in ids:
        i = position[gid]
        for dep in sorted(depends.get(gid, set())):
            j = position.get(dep)
            if j is not None and j > i:
                errors.append(
                    f"orden de emision: el grupo '{gid}' (posicion {i}) aparece "
                    f"en groups[] ANTES que su dependencia '{dep}' (posicion "
                    f"{j}) -- un ejecutor secuencial llega a '{gid}' con "
                    f"'{dep}' sin hacer y sin causa clasificada "
                    f"(WOT-2026-059i). Reordena groups[] en orden topologico."
                )
    start = data.get("recommended_start")
    if isinstance(start, str) and ids and start in position and position[start] != 0:
        errors.append(
            f"orden de emision: recommended_start '{start}' no es el primer "
            f"elemento de groups[] (el primero es '{ids[0]}') "
            f"(WOT-2026-059i)."
        )
    return errors


def _extract_scripts_from_command(command: str) -> list[str]:
    """Extract script paths from a common_gate command string.

    Handles common patterns:
    - `python path/to/script.py [args]`
    - `python -m module.path [args]`
    - Direct executable invocations like `ruff check ...`

    Before: command is the common_gate string value.
    During: pure string parsing; no I/O.
    After: list of script module paths (e.g., "scripts/run_pytest_safe.py").
    """
    scripts: list[str] = []
    parts = command.split()
    i = 0
    while i < len(parts):
        # Pattern: python -m module (skip -m and the module name)
        if parts[i] == "python" and i + 2 < len(parts) and parts[i + 1] == "-m":
            i += 2  # skip -m and the module name (not a file path)
            continue
        # Pattern: python path/to/script.py (strip surrounding quotes)
        if parts[i] == "python" and i + 1 < len(parts):
            p = parts[i + 1]
            if len(p) >= 2 and p[0] in ('"', "'") and p[-1] == p[0]:
                p = p[1:-1]
            scripts.append(p)
            i += 2
            continue
        i += 1
    return scripts


def _errors_common_gate_root(data: dict[str, Any], motor_root: Path) -> list[str]:
    """WOT-2026-062c: every common_gate script must resolve from motor_root.

    A common_gate that references a script via a path belonging to a different
    checkout (e.g. an absolute or detached-checkout path like
    `C:/Users/.../principal/...`) is a portability bug: obeying it literally
    produces `tested_sha != HEAD` and violates batch condition 5.

    Before: `data` is the parsed DAG; `motor_root` is the resolved motor root.
    During: reads files on disk under motor_root; never mutates.
    After: one error per group/command with an unresolvable script path.
    """
    errors: list[str] = []
    groups = data.get("groups")
    if not isinstance(groups, list):
        return errors

    for group in groups:
        if not isinstance(group, dict):
            continue
        gid = group.get("id", "<sin id>")
        gate = group.get("common_gate")
        if not isinstance(gate, str):
            continue

        scripts = _extract_scripts_from_command(gate)
        for script_path in scripts:
            # Absolute path -> wrong root (references a specific checkout).
            # PureWindowsPath also flags "C:/..." on POSIX runners, where
            # Path("C:/...").is_absolute() is False (CI parity).
            if (
                Path(script_path).is_absolute()
                or PureWindowsPath(script_path).is_absolute()
            ):
                errors.append(
                    f"common_gate root (WOT-2026-062c): grupo '{gid}' invoca "
                    f"'{script_path}' desde un path absoluto -- debe ser relativo "
                    f"al motor resuelto, no a un checkout concreto "
                    f"(comando: {gate!r})"
                )
                continue
            # Relative path: verify it exists under motor_root
            resolved = (motor_root / script_path).resolve()
            if not resolved.exists():
                errors.append(
                    f"common_gate root (WOT-2026-062c): grupo '{gid}' referencia "
                    f"'{script_path}' que no existe bajo {motor_root} "
                    f"(comando: {gate!r})"
                )

    return errors


def validate_dag(data: dict[str, Any], motor_root: Path | None = None) -> list[str]:
    """Run all validation rules and return the combined list of errors."""
    errors: list[str] = []
    errors.extend(_errors_schema_basics(data))

    groups = data.get("groups")
    if not isinstance(groups, list):
        return errors

    if motor_root is not None:
        errors.extend(_errors_common_gate_root(data, motor_root))

    errors.extend(_errors_cycle(groups))
    errors.extend(_errors_emission_order(data, groups))
    errors.extend(_errors_blocks_consistency(groups))
    errors.extend(_errors_surface_overlap(groups))
    errors.extend(_errors_scheduled_and_excluded(data))
    errors.extend(_errors_accounting(data))
    errors.extend(_errors_evidence_label(data))

    return errors


def _backlog_text_as_of(
    live_backlog: Path, as_of: str
) -> tuple[str | None, str | None]:
    """Read the backlog as it stood at commit `as_of`. Returns (text, error).

    WOT-2026-055r: `--live-backlog` run AFTER a flight gives a FALSE RED -- the
    tickets it closed have migrated to the archive, so the gate reports "DAG
    muerto" about a DAG that was perfectly fresh when it was consumed. The only
    workaround was reconstructing the state by hand
    (`git show <sha>:backlog.md`), which no auditor does unless they know.

    Resolution is done in the repo that CONTAINS the backlog (the destino), not
    the motor: the backlog is destino state and `as_of` is a destino sha.

    Before: `live_backlog` exists; `as_of` is a non-empty revision string.
    During: one read-only `git show <as_of>:<relpath>` subprocess.
    After: returns (text, None) on success or (None, error) on failure. The
           error is fail-CLOSED on purpose: an unresolvable `--as-of` must not
           silently degrade into the live read it was meant to replace.
    """
    repo_dir = live_backlog.parent
    try:
        top = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if top.returncode != 0:
            return None, (
                f"frescura (WOT-2026-055r): --as-of={as_of} pero {repo_dir} no "
                f"esta en un repo git: no se puede reconstruir el backlog"
            )
        rel = live_backlog.resolve().relative_to(Path(top.stdout.strip()).resolve())
        shown = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_dir), "show", f"{as_of}:{rel.as_posix()}"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return None, (
            f"frescura (WOT-2026-055r): no se pudo reconstruir el backlog en "
            f"--as-of={as_of}: {e}"
        )
    if shown.returncode != 0:
        return None, (
            f"frescura (WOT-2026-055r): --as-of={as_of} no resuelve, o el "
            f"backlog no existia en ese commit: {shown.stderr.strip()}"
        )
    return shown.stdout, None


def _freshness_errors(
    live_backlog: Path | None, data: dict[str, Any], as_of: str | None = None
) -> list[str]:
    """Resolve --live-backlog into freshness errors (fail-closed on I/O).

    With `as_of` (WOT-2026-055r) the queue is reconstructed at that commit, so a
    CLOSED flight can be re-validated for the freshness it had when consumed.
    Without it the check reads the LIVE queue and is therefore PRE-EXECUTION
    only -- stated in the output rather than left as folklore.
    """
    if live_backlog is None:
        return []
    if not live_backlog.exists():
        return [f"frescura (WOT-2026-023t): backlog vivo no existe: {live_backlog}"]
    if as_of:
        backlog_text, error = _backlog_text_as_of(live_backlog, as_of)
        if error:
            return [error]
        return _errors_live_backlog(data, backlog_text or "")
    try:
        backlog_text = live_backlog.read_text(encoding="utf-8")
    except OSError as e:
        return [f"frescura (WOT-2026-023t): no se pudo leer el backlog vivo: {e}"]
    return _errors_live_backlog(data, backlog_text)


def _sha_resolves_in_motor(head_sha: str, motor_root: Path) -> bool | None:
    """True/False if `head_sha` names a commit of the MOTOR repo; None if unknown.

    WOT-2026-051f: `--head-sha` used to compare CADENAS and nothing else, so a
    sha that exists in NO repo (`deadbeef...`) produced `rc=0` plus the ordinary
    staleness WARN -- indistinguishable from a genuinely stale motor.

    Returns None (not False) when the question cannot be answered: git missing,
    `motor_root` not a repo, git erroring for any reason other than "no such
    object". Unknown is NOT "invalid": this CLI must stay usable off-repo, and
    turning an unanswerable question into a warning would cry wolf.

    Before: `head_sha` is a non-empty string; `motor_root` a candidate repo dir.
    During: one read-only `git cat-file -e <sha>^{commit}` subprocess, no writes.
    After: returns bool | None. Never raises.
    """
    try:
        inside = subprocess.run(  # noqa: S603
            ["git", "-C", str(motor_root), "rev-parse", "--is-inside-work-tree"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        probe = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(motor_root),
                "cat-file",
                "-e",
                f"{head_sha}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return probe.returncode == 0


def _head_sha_warnings(
    head_sha: str | None, data: dict[str, Any], motor_root: Path | None = None
) -> list[str]:
    """--head-sha vs state_at_triage.motor: WARN on mismatch, never an error
    (the motor HEAD advances with every close of the batch itself). Prefix
    tolerant so short and long SHAs compare equal.

    WOT-2026-051f: the sha is FIRST resolved against the motor repo. A sha that
    does not resolve gets its OWN warning and SHORT-CIRCUITS -- the staleness
    WARN is deliberately NOT also emitted, because the whole defect was that the
    two cases produced the same message and could not be told apart. Resolution
    failure means "you passed a sha of another repo, or a typo"; staleness means
    "the motor really moved". NON-GOAL (declared in the ticket): the staleness
    semantics are unchanged, and nothing here becomes blocking.
    """
    if not head_sha:
        return []

    root = (
        motor_root if motor_root is not None else Path(__file__).resolve().parent.parent
    )
    resolves = _sha_resolves_in_motor(head_sha, root)
    if resolves is False:
        return [
            f"--head-sha={head_sha} NO resuelve a ningun commit del motor "
            f"({root}): sha de otro repo, truncado o inexistente. El WARN de "
            "staleness NO se emite porque no hay nada con que compararlo "
            "(WARN, no bloquea; WOT-2026-051f)"
        ]

    state = data.get("state_at_triage")
    triage_motor = str(state.get("motor", "")) if isinstance(state, dict) else ""
    if triage_motor and not (
        head_sha.startswith(triage_motor) or triage_motor.startswith(head_sha)
    ):
        return [
            f"state_at_triage.motor={triage_motor} != HEAD={head_sha}: re-verificar "
            "premisas antes de ejecutar (WARN, no bloquea: el HEAD avanza con "
            "cada cierre del propio batch, WOT-2026-023t)"
        ]
    return []


_TRIAGE_NAME_RE = re.compile(r"^backlog_triage_\d{8}-\d{4,6}\.json$")


def _is_triage_artifact_name(name: str) -> bool:
    """True only for a canonical triage artifact: ``backlog_triage_<ts>.json``.

    WOT-2026-051a (d), DECIDED in the ticket, not by the implementer: a JSON
    whose suffix is not a timestamp is IGNORED by the pair check rather than
    rejected. This CLI validates GENERIC DAGs, so demanding an ``.md`` sibling
    from every file merely *starting* with ``backlog_triage_`` would break
    legitimate consumers -- and would resurrect the legacy
    ``backlog_triage_output.json`` name that 049a retired from the contract.

    The second group accepts 4-6 digits because the destination's own history
    holds both widths (``20260711-0239`` alongside ``20260808-010534``).

    Before: `name` is a bare filename, never a path.
    During: pure regex match; no I/O.
    After: returns a bool. Never raises.
    """
    return bool(_TRIAGE_NAME_RE.match(name))


def _pair_completeness_errors(dag_path: Path) -> list[str]:
    """Check that the DAG JSON has a corresponding .md narrative file.

    WOT-2026-049a: the triage produces a pair (JSON + .md). An incomplete pair
    (JSON without .md) indicates an interrupted triage run. This check is
    PROSA-LEVEL: it verifies file existence, not runtime behavior.
    """
    errors: list[str] = []
    if not _is_triage_artifact_name(dag_path.name):
        return errors
    md_path = dag_path.with_suffix(".md")
    if not md_path.exists():
        errors.append(
            f"par incompleto: {dag_path.name} existe pero {md_path.name} no "
            f"(corrida de triaje interrumpida o par corrupto)"
        )
        return errors
    # WOT-2026-051a (e): existence is not completeness. A run that creates the
    # narrative and dies before writing it leaves an EMPTY .md -- exactly the
    # interrupted-run failure this check exists to catch.
    try:
        if not md_path.read_text(encoding="utf-8-sig").strip():
            errors.append(
                f"par incompleto: {md_path.name} existe pero esta vacio "
                f"(corrida de triaje interrumpida o par corrupto)"
            )
    except OSError as e:
        errors.append(f"par incompleto: no se pudo leer {md_path.name}: {e}")
    return errors


def _load_dag_or_error(dag_path: Path, json_output: bool) -> dict[str, Any] | int:
    """Read and parse dag_path; return the dict or an error exit code."""
    if not dag_path.exists():
        message = f"archivo no existe: {dag_path}"
        if json_output:
            print(json.dumps({"valid": False, "errors": [message]}))
        else:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1

    try:
        # WOT-2026-051a: utf-8-sig, not utf-8. A BOM made `json.loads` abort
        # with "Unexpected UTF-8 BOM" BEFORE validate_dag() and before the
        # 049a pair check -- so a single stray BOM disabled every validation
        # this CLI performs. utf-8-sig is a strict superset: it reads files
        # with and without a BOM, so no bomless input changes behavior.
        content = dag_path.read_text(encoding="utf-8-sig")
        data = json.loads(content)
    except (OSError, json.JSONDecodeError) as e:
        message = f"no se pudo leer/parsear el archivo: {e}"
        if json_output:
            print(json.dumps({"valid": False, "errors": [message]}))
        else:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1

    if not isinstance(data, dict):
        message = "el contenido raiz debe ser un objeto JSON"
        if json_output:
            print(json.dumps({"valid": False, "errors": [message]}))
        else:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1

    return data


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description=(
            "Validar un batch_dag.json contra el esquema autonomous-batch-dag/v1 o /v2"
        )
    )
    parser.add_argument("dag_path", type=Path, help="Ruta al archivo dag.json")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emitir el resultado en formato JSON (machine-readable)",
    )
    parser.add_argument(
        "--live-backlog",
        type=Path,
        default=None,
        help=(
            "Ruta al backlog.md VIVO del destino. Activa el gate de frescura "
            "WOT-2026-023t: todo ticket de groups debe seguir 'pending' en la "
            "cola viva; un DAG valido-pero-MUERTO falla en vez de pasar."
        ),
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help=(
            "Commit del DESTINO contra el que reconstruir el backlog para el "
            "gate de frescura (WOT-2026-055r). Sin este flag, --live-backlog "
            "lee la cola VIVA y por tanto solo es valido PRE-ejecucion: tras un "
            "vuelo, los tickets cerrados ya migraron al archive y darian un "
            "FALSO ROJO. Usar el sha del triaje para re-validar un vuelo cerrado."
        ),
    )
    parser.add_argument(
        "--head-sha",
        default=None,
        help=(
            "SHA actual del motor. Si difiere de state_at_triage.motor emite "
            "WARN (re-verificar premisas), NUNCA bloquea: el HEAD avanza con "
            "cada cierre del propio batch (WOT-2026-023t)."
        ),
    )
    parser.add_argument(
        "--flight-plans-dir",
        type=Path,
        default=None,
        help=(
            "Directorio de flight plans (DAGs JSON) a censo. Activa el gate "
            "WOT-2026-062c: cada common_gate debe invocar scripts desde la raiz "
            "del motor resuelto, no desde un checkout concreto. Recorre "
            "todos los .json del directorio y valida cada uno (opcional "
            "--motor-root para definir el raiz correcto)."
        ),
    )
    parser.add_argument(
        "--motor-root",
        type=Path,
        default=None,
        help=(
            "Raiz del motor usada para verificar que los scripts de "
            "common_gate existen bajo este directorio (WOT-2026-062c). "
            "Si no se provee, se asume scripts/. (Se ignora si no se "
            "usa --flight-plans-dir)."
        ),
    )
    parser.add_argument(
        "--tree-root",
        action="append",
        type=Path,
        default=None,
        help=(
            "Raiz de arbol a comprobar para shared_surfaces; se repite para "
            "pasar el motor y el destino. Se usa antes de ejecutar el plan: "
            "al cerrar, lo marcado ya existe. Se ignora con --flight-plans-dir."
        ),
    )

    # WOT-2026-062c: when --flight-plans-dir is used, dag_path is not required.
    # Provide a dummy value so argparse doesn't reject the call.
    _argv = list(argv) if argv else sys.argv[1:]
    if "--flight-plans-dir" in _argv:
        _argv.append("._dummy_dag_")
    args = parser.parse_args(_argv)
    # Clean up the dummy value.
    if args.flight_plans_dir and args.dag_path == Path("._dummy_dag_"):
        args.dag_path = None

    if args.flight_plans_dir:
        return _run_flight_plans_census(args)

    if not args.dag_path:
        parser.error("the following arguments are required: dag_path")

    data = _load_dag_or_error(args.dag_path, args.json)
    if isinstance(data, int):
        return data

    errors = validate_dag(data)
    if args.tree_root is not None:
        errors.extend(errors_surface_existence(data, args.tree_root))
    errors.extend(_freshness_errors(args.live_backlog, data, args.as_of))
    errors.extend(_pair_completeness_errors(args.dag_path))
    warnings = _head_sha_warnings(args.head_sha, data)
    # WOT-2026-055r (b): make the scope of the check explicit in its own output.
    # Without --as-of the queue read is the LIVE one, so a green here means
    # "fresh NOW", never "was fresh when this DAG was consumed".
    if args.live_backlog is not None and not args.as_of:
        warnings.append(
            "frescura evaluada contra la cola VIVA: valido PRE-ejecucion. Para "
            "re-validar un vuelo YA CERRADO usa --as-of <sha-del-triaje>, o los "
            "tickets cerrados daran un falso rojo (WOT-2026-055r)"
        )
    return _emit_result(args.json, args.dag_path, errors, warnings)


def _run_flight_plans_census(args: argparse.Namespace) -> int:
    """WOT-2026-062c: census of ALL DAGs in a flight plans directory.

    Scans every .json in --flight-plans-dir, validates each one (including the
    common_gate root check), and prints a per-DAG report. Returns 0 if all DAGs
    pass, 1 if any DAG has errors.
    """
    if not args.flight_plans_dir.is_dir():
        print(
            f"ERROR: --flight-plans-dir no es un directorio: {args.flight_plans_dir}",
            file=sys.stderr,
        )
        return 1

    motor_root = args.motor_root or Path(__file__).resolve().parent.parent
    # Resolve the motor root from the current directory context (where scripts/
    # lives as a sibling of the motor root). The caller should pass an explicit
    # --motor-root if the directory tree differs.
    motor_root = motor_root.resolve()

    json_files = sorted(
        p for p in args.flight_plans_dir.iterdir() if p.suffix == ".json"
    )
    if not json_files:
        print(f"CENSO: {args.flight_plans_dir} no contiene archivos .json")
        return 0

    total_errors = 0
    total_dags = len(json_files)

    for dag_file in json_files:
        try:
            content = dag_file.read_text(encoding="utf-8-sig")
            data = json.loads(content)
        except (OSError, json.JSONDecodeError) as e:
            print(f"ERROR: {dag_file.name}: no se pudo leer/parsear: {e}")
            total_errors += 1
            continue

        if not isinstance(data, dict):
            print(f"ERROR: {dag_file.name}: el contenido raiz no es un objeto JSON")
            total_errors += 1
            continue

        errors = _errors_common_gate_root(data, motor_root)
        if errors:
            total_errors += len(errors)
            for error in errors:
                print(f"ERROR [{dag_file.name}]: {error}")
        else:
            print(f"OK: {dag_file.name} -- common_gate raices correctas")

    if total_errors:
        print(
            f"\nCENSO: {total_errors} error(es) en {total_errors}/{total_dags} DAG(s)",
            file=sys.stderr,
        )
        return 1

    print(
        f"\nCENSO: todos los {total_dags} DAG(s) validos -- common_gate raices correctas"
    )
    return 0


def _emit_result(
    json_mode: bool, dag_path: Path, errors: list[str], warnings: list[str]
) -> int:
    """Print the verdict (JSON or human) and return the exit code."""
    if json_mode:
        print(
            json.dumps(
                {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}
            )
        )
        return 0 if not errors else 1

    for warning in warnings:
        print(f"WARN: {warning}", file=sys.stderr)

    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print(
            f"\nValidacion FALLIDA: {len(errors)} error(es) encontrado(s)",
            file=sys.stderr,
        )
        return 1

    print(f"Validacion EXITOSA: {dag_path} es valido")
    return 0


if __name__ == "__main__":
    sys.exit(main())
