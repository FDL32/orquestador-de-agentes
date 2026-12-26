#!/usr/bin/env python3
"""WOT-2026-012b / WOT-2026-023o: fail-closed gate for the collaboration
backlog + bus-projection contract.

Turns the parseable live-queue contract that WOT-2026-012a fixed into an
executable barrier. Validates the active "Vista rapida" table of
repo_destino/.agent/collaboration/backlog.md (structure + closed Status /
Reactivation vocabulary) AND (WOT-2026-023o) the bus projection: STATE.md's
ACTIVE_TICKET must not be a ghost (no row in backlog.md nor the archive) nor an
archived ticket still declared active by a non-terminal STATUS.

Before: project_root MUST be given via --project-root or AGENT_PROJECT_ROOT.
    Unlike runtime.project_root.resolve_project_root(), this gate does NOT fall
    back to __file__ derivation: a backlog read relative to the motor cwd would
    be the wrong file (the motor seed, not the destino queue). Missing root is a
    fail-closed error, not a pass-open.
During: parse the markdown table under the "## Vista rapida" header (never HTML
    comments or free prose). For each live row validate: 8 columns, Status in the
    closed vocabulary, and a Reactivation value consistent with the Status.
    Validate that every "### <PREF>-..." ficha header is well formed, for PREF in
    the destination's declared ticket_prefix plus the legacy triad (WOT-2026-068l:
    the header census reads the bound patterns, never a closed list).
After: exit 0 when the contract holds; exit non-zero with a diagnostic per
    violation otherwise. No mutation, ever.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple


# ruff: noqa: S603,S607 - subprocess calls use trusted git binary with hardcoded commands


# WOT-2026-023o: terminality authority. STATE.md's STATUS uses the BUS vocabulary
# (TicketState.value, UPPERCASE) -- distinct from the backlog row vocabulary
# (LIVE_STATES, lowercase). NON_TERMINAL_STATES is the single source of truth
# (bus.state_machine; _is_state_terminal delegates to it). Terminal, by complement,
# is {COMPLETED, BLOCKED_FINAL, SUPERSEDED, UNKNOWN}. We import it rather than
# hardcode a list so this gate never drifts from the machine it audits.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_STATE_VALIDATION_PATH = (
    Path(__file__).resolve().parent.parent / ".agent" / "state_validation.py"
)
if not _STATE_VALIDATION_PATH.is_file():
    raise ImportError(
        f"no se pudo cargar state_validation desde {_STATE_VALIDATION_PATH}"
    )
_state_validation_spec = importlib.util.spec_from_file_location(
    "_state_validation_for_backlog_contract", _STATE_VALIDATION_PATH
)
if _state_validation_spec is None or _state_validation_spec.loader is None:
    raise ImportError(
        f"no se pudo cargar state_validation desde {_STATE_VALIDATION_PATH}"
    )
state_validation = importlib.util.module_from_spec(_state_validation_spec)
sys.modules["_state_validation_for_backlog_contract"] = state_validation
_state_validation_spec.loader.exec_module(state_validation)
from bus.state_dialect import parse_state_projection  # noqa: E402
from bus.state_machine import NON_TERMINAL_STATES, TicketState  # noqa: E402

# WOT-2026-048g: import the deliverable_type regex from the landing guard to
# avoid reimplementing the WOT-2026-040s correction (logical-row search).
from scripts.check_backlog_commits_landed import _DELIVERABLE_TYPE_RE  # noqa: E402
from scripts.prefix_resolver import resolve_ticket_alternation  # noqa: E402


# WOT-2026-012a closed vocabulary for the LIVE queue. Terminal states
# (completed/done/closed/absorbed) must NOT appear here: they belong in history.
LIVE_STATES = (
    "pending",
    "blocked",
    "deferred",
    "ready-for-review",
    "awaiting-manager",
    "completed-partial",
)

# States that REQUIRE a structured Reactivation trigger (not "-").
REACTIVATION_REQUIRED = ("blocked", "deferred", "completed-partial")

# Structured Reactivation trigger prefixes (012a contract). "-" means "no
# trigger" and is only valid for active states without one.
REACTIVATION_PREFIXES = ("condition:", "commit:", "external:")
# A bare ticket id (WOT-YYYY-NNNx / WT-...) is also a valid trigger.
# WOT-2026-068k: las 5 regexes de ids dejan de cablear la lista cerrada
# (WOT|WP|WT|CTL) y se compilan desde el ticket_prefix del destino (link +
# triada legacy) via `bind_ticket_prefix`. `main()` y las entradas con
# path/root las enlazan solas (ensure_bound/resolve_and_bind); sin link que
# declare el prefijo, el gate FALLA EXPLICITO -- nunca inventa politica.
_TICKET_TRIGGER_RE: re.Pattern[str] | None = None

# Vocabulary that is NEVER a valid structured trigger (vague prose).
_VAGUE_REACTIVATION = {"n/a", "na", "pendiente", "pending", "tbd", "todo", "?"}

_VISTA_RAPIDA_HEADER = "## Vista rapida"
LEGACY_PROSE_CUTOFF_DATE = "2026-12-19"
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CONTRACT_PROSE_REF_RE = re.compile(
    r"Contrato:\s*ticket_contracts\.md#\S+(?:\s*\(draft\))?", re.IGNORECASE
)
_HISTORY_PROSE_REF_RE = re.compile(r"Historial:\s*ticket_history/\S+", re.IGNORECASE)
_TABLE_HEADER_COLS = (
    "Prioridad",
    "Ticket",
    "Titulo",
    "Scope",
    "Estado",
    "Depende de",
    "Origen",
    "Reactivation",
)
_FICHA_RE: re.Pattern[str] | None = None

# WOT-2026-027t: a live-queue ticket row is a Prioridad-led markdown table row
# whose Ticket cell (RAW split index 2: empty token, Prioridad, Ticket) is a bare
# ticket id. The live table fragmented once (35 rows drifted under '## Fichas
# detalladas', invisible
# to _extract_active_table): the guard now fails closed if any such row appears
# OUTSIDE the Vista rapida table body, so the fragmentation cannot silently
# reappear. Cell-based (idx 2), never substring: a prose cell can cite a ticket
# id (e.g. 'Depende de'), which must NOT match.
_TICKET_ROW_CELL_RE: re.Pattern[str] | None = None

# WOT-2026-068l: detection hint for "this '### ' header claims to be a ticket
# ficha". The 5 bound regexes above all require a FULL canonical id
# (PREFIX-\d{4}-\w+), so they CANNOT detect a malformed header like
# '### WOT-bad ficha sin id valido' -- the legacy census used to detect those
# with a hardcoded substring list (WOT|WT|WP|CTL), which stayed closed even
# when the destination declared a different prefix (RDS/EXF/...): a malformed
# '### RDS-bad...' header passed invisible, the same false green 068k killed
# for rows. This 6th pattern keeps the substring semantics of the old census
# ('PREFIX-' anywhere, so '-bad' headers stay visible) but compiles from the
# SAME bound alternation: the declared prefix of the destination + legacy triad.
# Consequence: a '### CTL-...' header in a WOT-prefixed destino is no longer
# claimed by this gate at all -- the destino that DECLARES CTL audits it (the
# policy of the link, applied to fichas; WOT-2026-068k for rows).
_FICHA_HEADER_HINT_RE: re.Pattern[str] | None = None

# WOT-2026-052a: Prioridad words that identify a live-queue / archived-snapshot
# table row. The Prioridad cell sits at RAW split index 1 (empty token,
# Prioridad, Ticket, ...). Only these values mark a row as a scheduling-surface
# row -- a compact closure-log row (`| Ticket | Estado | Nota |`) fails this
# test and stays out of the census.
_PRIORIDAD_WORDS = frozenset({"Alta", "Media", "Baja"})

# WOT-2026-056b: DISTINGUE la PRESENCIA de un token `deliverable_type:` de su
# VALIDEZ. Este regex detecta el token por si MISMO (cualquier valor) para poder
# decir "presente pero invalido" frente a "ausente".
_DELIVERABLE_TYPE_RAW_RE = re.compile(r"deliverable_type\s*[:=]\s*\S*")

# Extrae ids de la celda `Depende de`, que admite PROSA junto al id (caso real:
# `WOT-2026-026j [026h SATISFECHA ...]`), asi que un match anclado los perderia.
#
# NOMBRE PROPIO a proposito: existe ya `_TICKET_ID_IN_TEXT_RE` (WOT-2026-043t,
# mas abajo) con OTROS consumidores. Reutilizarlo habria cambiado en silencio el
# comportamiento de codigo ajeno para arreglar el mio.
#
# Las dos diferencias con aquel son deliberadas y cada una cierra un caso vivo:
#   `(?<![\w-])`  frontera IZQUIERDA. Con `\b`, `DEC-WOT-2026-047b` -- una
#                 DECISION, no un ticket -- se trocea y se extrae el
#                 `WOT-2026-047b` de dentro, inventando una dependencia que la
#                 celda no declara (fila viva de `WOT-2026-047c`).
#   `[a-z0-9]+`   sufijo en minuscula, no `\w+`. Con `\w+`,
#                 `WOT-2026-STATE-RECON-A` produce el id fantasma
#                 `WOT-2026-STATE` (fila viva de `WOT-2026-030b`).
# Ambos los cazo la lente codex del bucle; ninguna de las cinco anteriores.
_DEPENDS_ON_ID_RE: re.Pattern[str] | None = None

# WOT-2026-013j: a detailed ficha must NOT re-declare Files Likely Touched. The
# canonical FLT lives ONLY in the frozen contract (ticket_contracts.md) and then
# work_plan.md; a ficha that re-declares it drifts and forces manual packet
# reconcile (recurring in 013h/013i). We block a DECLARATIVE FLT bullet -- a list
# key like ``- **Files Likely Touched...:**`` -- not a prose mention of the term
# inside another bullet (e.g. ``- **Problema:** ... `Files Likely Touched` ...``),
# which only references the concept and is allowed. The ficha may summarize or
# point to the contract; it may not own the FLT.
_FLT_DECLARATION_RE = re.compile(r"^\s*[-*]\s*\*\*Files Likely Touched", re.IGNORECASE)
# WOT-2026-043t: ticket id SEARCHED inside a line (the constants above are anchored
# with ^...$ for whole-cell matches and cannot find an id embedded in prose).
_TICKET_ID_IN_TEXT_RE: re.Pattern[str] | None = None


# ---------------------------------------------------------------------------
# WOT-2026-068k: patron de ids por-destino (ticket_prefix del link + triada
# legacy WOT/WP/WT). Las 5 regex de arriba se compilan AQUI, nunca con una
# lista fija en el propio modulo (el gate salia rc=0 sin inspeccionar las filas
# de un destino cuyo prefijo no fuera de los cableados).
# ---------------------------------------------------------------------------

# Alternancia actualmente enlazada (None = sin enlazar). Fuente de verdad del
# estado de enlace que ensure_bound consulta antes de resolver de nuevo.
_BOUND_ALTERNATION: str | None = None


def bind_ticket_prefix(alternation: str) -> None:
    """Compila y enlaza los 6 patrones de ids/header del modulo desde ``alternation``.

    Before: ``alternation`` sale de ``prefix_resolver.resolve_ticket_alternation``
        (re.escape ya aplicado, p.ej. ``"RDS|WOT|WP|WT"``).
    During: muta los 6 globals del modulo en UN solo acto; sin I/O.
    After: los 6 globals quedan listos para los puntos de uso y
        ``_BOUND_ALTERNATION`` refleja la alternancia enlazada; cualquier acceso
        posterior via ``_require(...)`` pasa a funcionar. Si el alternation no
        compila, re.Error propaga (el resolvedor ya escapa, seria bug del
        llamador, no politica).
    """
    global _TICKET_TRIGGER_RE, _FICHA_RE, _TICKET_ROW_CELL_RE
    global _DEPENDS_ON_ID_RE, _TICKET_ID_IN_TEXT_RE, _BOUND_ALTERNATION
    global _FICHA_HEADER_HINT_RE
    _TICKET_TRIGGER_RE = re.compile(rf"^(?:{alternation})-\d{{4}}-\w+$")
    _FICHA_RE = re.compile(rf"^### ({alternation})-\d{{4}}-\w+(?:\s+-\s+.+)?$")
    _TICKET_ROW_CELL_RE = re.compile(rf"^(?:{alternation})-\d{{4}}-\w+$")
    _DEPENDS_ON_ID_RE = re.compile(
        rf"(?<![\w-])(?:{alternation})-\d{{4}}-[a-z0-9]+(?![\w-])"
    )
    _TICKET_ID_IN_TEXT_RE = re.compile(rf"\b((?:{alternation})-\d{{4}}-\w+)\b")
    # WOT-2026-068l: deteccion de cabecera de ficha (substring 'PREFIX-', no id
    # completo): una ficha MALFORMADA ('### RDS-bad...') debe seguir siendo
    # visible, y solo lo es si la lista de prefijos la incluye.
    _FICHA_HEADER_HINT_RE = re.compile(rf"(?:{alternation})-")
    _BOUND_ALTERNATION = alternation


def unbind_ticket_patterns() -> None:
    """Restablece los 6 patrones a None (para tests y re-enlace limpio)."""
    global _TICKET_TRIGGER_RE, _FICHA_RE, _TICKET_ROW_CELL_RE
    global _DEPENDS_ON_ID_RE, _TICKET_ID_IN_TEXT_RE, _BOUND_ALTERNATION
    global _FICHA_HEADER_HINT_RE
    _TICKET_TRIGGER_RE = None
    _FICHA_RE = None
    _TICKET_ROW_CELL_RE = None
    _DEPENDS_ON_ID_RE = None
    _TICKET_ID_IN_TEXT_RE = None
    _FICHA_HEADER_HINT_RE = None
    _BOUND_ALTERNATION = None


def resolve_and_bind(start: Path) -> tuple[bool, str | None]:
    """Resuelve el ``ticket_prefix`` del destino que empieza en ``start`` y enlaza.

    Before: ``start`` es un camino dentro del destino (backlog, root, collab).
    During: I/O de lectura del link (ascenso + AGENT_PROJECT_ROOT, ver
        ``prefix_resolver.resolve_ticket_alternation``).
    After: ``(True, None)`` y patrones enlazados; ``(False, motivo)`` cuando el
        link no declara ``ticket_prefix`` -- el llamador DEBE fallar explicito
        con ese motivo (nunca asumir un prefijo por defecto).
    """
    alternation, err = resolve_ticket_alternation(start)
    if alternation is None:
        return False, err
    bind_ticket_prefix(alternation)
    return True, None


def ensure_bound(start: Path) -> tuple[bool, str | None]:
    """Enlaza si nadie enlazo aun; si ya hay patrones, los reutiliza.

    Rationale (por que NO re-resuelve siempre): las entradas de camino
    (validate_backlog, validate_*(root), _partition...) se encadenan en el
    mismo proceso (CLI main, prepush_check, --validate del controller): la
    PRIMERA entrada resuelve desde su path y el resto hereda, evitando una
    re-lectura por validador y manteniendo UN solo prefijo por corrida.
    ``main()`` siempre llama a ``resolve_and_bind`` (resolucion fresca) antes de
    cualquier cadena, de modo que el GATE nunca hereda un enlace stale.

    After: ``(True, None)`` si hay patrones (ya enlazados o recien enlazados
        desde ``start``); ``(False, motivo)`` si no los hay y el link no
        declara el prefijo.
    """
    if _BOUND_ALTERNATION is not None:
        return True, None
    return resolve_and_bind(start)


def _require(pat: re.Pattern[str] | None) -> re.Pattern[str]:
    """Patron de ids enlazado; RuntimeError explicito si nadie enlazo el prefijo."""
    if pat is None:
        raise RuntimeError(
            "ticket_prefix no resuelto: las regex de ids del gate estan sin "
            "enlazar (bind_ticket_prefix/resolve_and_bind/ensure_bound desde el "
            "motor_destination_link.json del destino) -- sin link declarado el "
            "gate DEBE fallar explicito, no inventar politica"
        )
    return pat


def resolve_destino_root(cli_value: str | None) -> tuple[Path | None, str | None]:
    """Resolve the destino root strictly. Returns (root, error).

    Precedence: --project-root, then AGENT_PROJECT_ROOT. NO __file__ fallback:
    a missing root is fail-closed (WOT-2026-012b binary criterion).
    """
    raw = (cli_value or "").strip() or os.environ.get("AGENT_PROJECT_ROOT", "").strip()
    if not raw:
        return None, (
            "fail-closed: no project root. Pass --project-root <repo_destino> or "
            "set AGENT_PROJECT_ROOT. This gate never reads backlog relative to cwd."
        )
    root = Path(raw).resolve()
    if not root.exists():
        return None, f"project root does not exist: {root}"
    return root, None


def _extract_active_table(content: str) -> tuple[list[str], str | None]:
    """Return the data rows of the table under '## Vista rapida'.

    Reads ONLY that table; stops at the next blank line after the table or the
    next header. Never consults HTML comments or prose.

    BOM handling: the caller reads with ``utf-8-sig`` which strips a leading
    BOM transparently.  If a BOM somehow reaches this function (e.g. the file
    was read with ``utf-8`` instead), the BOM would appear inside the first
    cell and the header-column check would reject it -- fail-closed, never
    silent pass.  Encoding-level BOM detection is delegated to
    ``check_encoding_guard`` (see module docstring).
    """
    lines = content.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines) if line.strip() == _VISTA_RAPIDA_HEADER
        )
    except StopIteration:
        return [], f"missing '{_VISTA_RAPIDA_HEADER}' section"

    # Find the table header row (starts with '| Prioridad').
    header_idx = None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith("## "):  # next section before any table
            break
        if stripped.startswith("| Prioridad"):
            header_idx = i
            break
    if header_idx is None:
        return [], "no table header found under 'Vista rapida'"

    # Validate header columns.
    header_cells = [c.strip() for c in lines[header_idx].strip().strip("|").split("|")]
    if header_cells != list(_TABLE_HEADER_COLS):
        return [], (
            f"table header columns mismatch: expected {list(_TABLE_HEADER_COLS)}, "
            f"got {header_cells}"
        )

    # Data rows start two lines after the header (skip the |---|---| separator).
    rows: list[str] = []
    for i in range(header_idx + 2, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("## "):
            break
        if stripped.startswith("|"):
            rows.append(stripped)
    return rows, None


def validate_legacy_format(rows: list[str]) -> list[str]:
    """Return WARN-only messages for new rows with unextracted long prose.

    Before: ``rows`` are raw rows from the live Vista rapida table.
    During: the greatest ISO date in Origen gates the check, then Contract and
        Historial references are removed from the Titulo before counting prose.
    After: one ``legacy-format`` warning is returned for each row whose free
        prose is strictly longer than 500 characters; no hard violation exists.
    """
    warnings: list[str] = []
    for row in rows:
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        if len(cells) != len(_TABLE_HEADER_COLS):
            continue
        dates = _ISO_DATE_RE.findall(cells[6])
        if not dates or max(dates) <= LEGACY_PROSE_CUTOFF_DATE:
            continue
        prose = _CONTRACT_PROSE_REF_RE.sub("", cells[2])
        prose = _HISTORY_PROSE_REF_RE.sub("", prose)
        if len(prose) > 500:
            warnings.append(
                f"WARN: {cells[1]}: legacy-format Titulo has {len(prose)} "
                f"characters of free prose (> 500); use the extracted "
                "Contrato/Historial convention."
            )
    return warnings


def _orphan_fragments_in_table(content: str) -> list[str]:
    """WOT-2026-054b: detect orphan fragments inside the Vista rapida table region.

    An orphan fragment is a line that does NOT start with ``|`` but contains a
    ``|`` character, located between the table header and the table terminator
    (blank line or next ``## `` header).  These are typically the tail of a
    row that was split across two lines during an editing accident -- the
    decapitated row still parses as 8 cells (its visible portion), so the
    arity check does not catch it; the orphan fragment is invisible to every
    existing guard.

    Before: ``content`` is the whole backlog text.
    During: pure string parsing over the Vista rapida table body span.
    After: one error string per orphan fragment found (empty list == clean).
    """
    lines = content.splitlines()
    body = _vista_rapida_body_span(lines)
    if not body:
        return []
    errors: list[str] = []
    for i in body:
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("|"):
            continue
        if "|" in stripped:
            errors.append(
                f"orphan fragment at line {i + 1} (inside Vista rapida table "
                f"region): does not start with '|' but contains '|' -- likely "
                f"a decapitated row or split line: {stripped!r}"
            )
    return errors


def _is_ticket_row(stripped: str) -> bool:
    """True iff ``stripped`` is a Prioridad-led table row whose id cell is a bare id.

    The id lives at RAW split index 2: ``"| Alta | WOT-... |".split("|")`` yields
    ``['', ' Alta ', ' WOT-... ', ...]`` -- index 0 is the empty token before the
    first pipe, index 1 is the Prioridad column, index 2 is the Ticket column.
    Cell-based, never substring (the trap this guard exists for): a later cell
    such as 'Depende de' can hold another ticket's id as a dependency, and prose
    cells cite ids in running text; only a row whose Ticket cell IS a ticket id
    counts as a live-queue ticket row.
    """
    if not stripped.startswith("|"):
        return False
    cells = stripped.split("|")
    if len(cells) <= 3:
        return False
    return bool(_require(_TICKET_ROW_CELL_RE).match(cells[2].strip()))


def _vista_rapida_body_span(lines: list[str]) -> range:
    """Return the line-index range of the Vista rapida table BODY (data rows).

    The span starts two lines after the '| Prioridad' header (skipping the
    |---| separator) and ends at the terminating blank line or next '## ' header
    -- exactly _extract_active_table's stop rule. Returns an empty range when the
    section or header is absent (those are reported by _extract_active_table).
    """
    try:
        start = next(
            i for i, line in enumerate(lines) if line.strip() == _VISTA_RAPIDA_HEADER
        )
    except StopIteration:
        return range(0)

    header_idx = None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith("## "):
            break
        if stripped.startswith("| Prioridad"):
            header_idx = i
            break
    if header_idx is None:
        return range(0)

    body_start = header_idx + 2
    body_end = len(lines)
    for i in range(body_start, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("## "):
            body_end = i
            break
    return range(body_start, body_end)


def _ticket_rows_outside_table(content: str) -> list[str]:
    """WOT-2026-027t: fail closed on any ticket row OUTSIDE the Vista rapida table.

    The live table fragmented once: 35 ticket rows drifted under a later section
    ('## Fichas detalladas'), where _extract_active_table never sees them, so the
    contract 'held' (exit 0) over an invisible half of the queue. This guard uses
    the Vista rapida table body's line span and reports every ticket row that
    lives elsewhere in the file. It does NOT re-parse those rows (that is
    _extract_active_table's job for the rows it legitimately owns); it only proves
    the queue is not fragmented, so the canonical table stays the single
    parseable source.
    """
    lines = content.splitlines()
    in_table = _vista_rapida_body_span(lines)
    errors: list[str] = []
    for i, line in enumerate(lines):
        if i in in_table:
            continue
        stripped = line.strip()
        if _is_ticket_row(stripped):
            ticket = stripped.split("|")[2].strip()
            errors.append(
                f"{ticket}: ticket row at line {i + 1} is OUTSIDE the "
                f"'{_VISTA_RAPIDA_HEADER}' table. The live queue must live in that "
                f"single table (fragmentation trap, WOT-2026-027t). Move the row "
                f"into the Vista rapida table."
            )
    return errors


def _vista_rapida_header_index(lines: list[str]) -> int | None:
    """WOT-2026-068m: indice de la cabecera '| Prioridad' dentro de 'Vista rapida'.

    Before: ``lines`` son las lineas del backlog.
    During: recorrido puro; corta en el proximo '## ' (mismo criterio que
        ``_extract_active_table``/``_vista_rapida_body_span``).
    After: indice de cabecera, o None si falta la seccion o la cabecera (el
        caller lo traduce a "denominador no aplicable").
    """
    try:
        start = next(
            i for i, line in enumerate(lines) if line.strip() == _VISTA_RAPIDA_HEADER
        )
    except StopIteration:
        return None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith("## "):
            return None
        if stripped.startswith("| Prioridad"):
            return i
    return None


def _outside_table_denominator(content: str) -> tuple[int, int] | None:
    """WOT-2026-068m: denominador de la red anti-fragmentacion 027t, (N, M).

    La red (`_ticket_rows_outside_table`) solo DENUNCIA una fila fuera de la
    tabla cuando su celda Ticket encaja en `_TICKET_ROW_CELL_RE`; una fila
    Prioridad-led cuyo id NO encaja queda fuera de su alcance sin que nada diga
    EN QUE LUGAR esta rota (el WARN de saltadas de WOT-2026-052a es file-wide:
    nombra la fila, no su fragmentation). Pre-068k esa ceguera alcanzaba al
    prefijo entero del destino (matriz 2x2 del sobre FP-20260912: RDS+linea en
    blanco -> rc=0); con el patron enlazado desde el link (WOT-2026-068k) la
    clase del prefijo quedo cerrada, pero la clase residual id-no-canonico sigue
    sin localizarse. Este denominador la hace VISIBLE sin tocar rc: N cuenta las
    filas Prioridad-led FUERA del span de la tabla Vista rapida; M cuenta las
    que la red puede auditar (celda Ticket contra el patron enlazado); N - M es
    la clase ciega. Es la "alternativa barata" del sobre, ofrecida alli como
    1 linea que no arregla la ceguera pero impide que sea silenciosa.

    Before: ``content`` es el backlog ya leido (utf-8-sig aplicado por el caller).
    During: parseo de lineas puro, sin I/O; exige patron de ids enlazado
        (``_require`` lanza RuntimeError si nadie enlazo el prefijo).
    After: ``(N, M)`` cuando existen la seccion '## Vista rapida' y su cabecera
        '| Prioridad'; None cuando faltan -- esa ausencia ya la reporta
        ``_extract_active_table`` como ``table_error``, y un denominador sobre un
        fichero sin tabla solo inventaria ruido (un vacio no es fragmentacion).
    """
    lines = content.splitlines()
    if _vista_rapida_header_index(lines) is None:
        return None
    in_table = _vista_rapida_body_span(lines)
    total = 0
    auditable = 0
    for i, line in enumerate(lines):
        if i in in_table:
            continue
        stripped = line.strip()
        if not stripped.startswith("| "):
            continue
        raw = stripped.split("|")
        if len(raw) <= 3 or raw[1].strip() not in _PRIORIDAD_WORDS:
            continue
        total += 1
        if _require(_TICKET_ROW_CELL_RE).match(raw[2].strip()):
            auditable += 1
    return total, auditable


def _validate_reactivation(status: str, reactivation: str) -> str | None:
    """Return an error string for an invalid (status, reactivation) pair."""
    react = reactivation.strip()
    if status in REACTIVATION_REQUIRED:
        if react == "-" or not react:
            return f"status '{status}' requires a structured Reactivation, got '-'"
        if react.lower() in _VAGUE_REACTIVATION:
            return f"vague Reactivation '{react}' for status '{status}'"
        if react.startswith(REACTIVATION_PREFIXES) or _require(
            _TICKET_TRIGGER_RE
        ).match(react):
            return None
        return (
            f"Reactivation '{react}' for status '{status}' is not structured "
            f"(expected one of {REACTIVATION_PREFIXES} or a ticket id)"
        )
    # Active states without a required trigger: '-' is fine; a structured
    # trigger is also allowed, but vague prose is not.
    if react and react != "-" and react.lower() in _VAGUE_REACTIVATION:
        return f"vague Reactivation '{react}' for status '{status}'"
    return None


def _deliverable_type_errors(ticket: str, row: str) -> list[str]:
    """Return deliverable_type contract violations for one live-queue row.

    WOT-2026-048g + WOT-2026-056b + WOT-2026-054h. Every live-queue row must
    declare a valid `deliverable_type`; a present but invalid value is reported
    separately from a missing field.

    Before: ``ticket`` is the row's id; ``row`` the raw backlog line.
    During: pure string matching -- no I/O, no git.
    After: at most one error per row.
    """
    dtype_match = _DELIVERABLE_TYPE_RE.search(row)
    if dtype_match:
        return []
    if _DELIVERABLE_TYPE_RAW_RE.search(row):
        return [
            f"{ticket}: INVALID 'deliverable_type' value. Use one of "
            f"(code|mixed|documentation|research|analysis)."
        ]
    return [
        f"{ticket}: live-queue row missing 'deliverable_type' "
        f"(code|mixed|documentation|research|analysis)."
    ]


def validate_backlog(backlog_path: Path) -> list[str]:
    """Return a list of contract violations (empty == valid)."""
    if not backlog_path.exists():
        return [f"backlog not found: {backlog_path}"]
    # WOT-2026-068k: fail-closed sobre el ticket_prefix del destino que posee
    # este backlog. Sin link que lo declare, NO se audita con una politica
    # inventada -- se devuelve la violacion explicita (el controller la filtra
    # fuera de su subset activo; prepush_check la reporta como bloqueo).
    bound, prefix_err = ensure_bound(backlog_path)
    if not bound:
        return [
            f"[fail-closed] ticket_prefix no resoluble para {backlog_path}: "
            f"{prefix_err}"
        ]
    content = backlog_path.read_text(encoding="utf-8-sig")

    errors: list[str] = []
    rows, table_error = _extract_active_table(content)
    if table_error:
        return [table_error]
    # Una tabla SIN filas es el estado terminal legitimo de un proyecto que
    # acabo su cola, no una violacion: `--session-close` la deja asi a
    # proposito. Lo que si es defecto -- seccion ausente o ilegible -- ya lo
    # devuelve `_extract_active_table` como `table_error` mas arriba, asi que
    # exigir >=1 fila solo prohibia terminar (medido en el cierre real del
    # destino LEA, 2026-08-02: rc=1 por haber cumplido el objetivo).

    for row in rows:
        # WOT-2026-041m: live readers split on raw pipes, so an escaped pipe
        # is invalid input even when the row happens to retain valid arity.
        if r"\|" in row:
            ticket_match = _require(_TICKET_ID_IN_TEXT_RE).search(row)
            prefix = f"{ticket_match.group(0)}: " if ticket_match else "row: "
            errors.append(
                f"{prefix}escaped pipe: readers split on the pipe as-is; "
                "remove the pipe or write it in words. If a cell ends in a "
                "backslash, add a space before the separator. raw row: "
                f"{row}"
            )
            continue
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        if len(cells) != len(_TABLE_HEADER_COLS):
            errors.append(f"row has {len(cells)} columns, expected 8: {row}")
            continue
        # WOT-2026-055f: the header (Prioridad) cell is part of the row's
        # structural contract. A full-width row whose Prioridad is not a
        # canonical word is a decapitated or corrupted row (the body shifted
        # a column, or the cell was edited to a non-vocabulary value); the
        # arity check alone cannot see it. Fail closed NAMING the row so the
        # operator can repair the exact line.
        if cells[0] not in _PRIORIDAD_WORDS:
            errors.append(
                f"{cells[1]}: non-canonical Prioridad cell {cells[0]!r} "
                f"(expected one of {sorted(_PRIORIDAD_WORDS)}): {row}"
            )
        ticket, status, reactivation = cells[1], cells[4], cells[7]
        if status not in LIVE_STATES:
            errors.append(
                f"{ticket}: status '{status}' not in live vocabulary {LIVE_STATES}"
            )
        react_err = _validate_reactivation(status, reactivation)
        if react_err:
            errors.append(f"{ticket}: {react_err}")
        errors.extend(_deliverable_type_errors(ticket, row))

    errors.extend(_orphan_fragments_in_table(content))
    errors.extend(_ticket_rows_outside_table(content))
    errors.extend(_check_ficha_bodies(content))
    errors.extend(_check_ficha_pointers(content, rows))
    return errors


def _check_ficha_pointers(content: str, rows: list[str]) -> list[str]:
    """A row that DELEGATES its detail to a ficha must have that ficha reachable.

    WOT-2026-043t/fase-3. Compressing a fat row to "pointer + invariant criterion"
    turns the pointer into part of the CONTRACT, not a convenience: if the ficha is
    deleted, renamed or never created, the row keeps a criterion it can no longer
    justify and NOTHING notices -- the row still parses, so every other check here
    stays green. Both adversarial lenses of loop L4500 raised this independently,
    and it is the same family as WOT-2026-044p: a guard that reports OK about a
    surface it never looked at.

    Detects the delegation by the literal the compression emits (``ver ficha`` +
    the row's own ticket id), so a row that merely MENTIONS another ticket's ficha
    is not dragged in.

    Before: ``content`` is the whole backlog; ``rows`` the live-table rows.
    During: pure string parsing -- collects ``### <TICKET>`` headers, then checks
        every delegating row against them. No disk, no git.
    After: one error per row whose ficha is missing or duplicated.
    """
    errors: list[str] = []
    headers: dict[str, int] = {}
    for line in content.splitlines():
        if not line.startswith("### "):
            continue
        m = _require(_TICKET_ID_IN_TEXT_RE).search(line)
        if m:
            headers[m.group(1)] = headers.get(m.group(1), 0) + 1

    for row in rows:
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        if len(cells) != len(_TABLE_HEADER_COLS):
            continue
        ticket_cell, desc = cells[1], cells[2]
        m = _require(_TICKET_ID_IN_TEXT_RE).search(ticket_cell)
        if not m:
            continue
        ticket = m.group(1)
        # Only a row delegating ITS OWN detail counts; a row citing someone
        # else's ficha is not making a claim about its own completeness.
        if "ver ficha" not in desc or ticket not in desc:
            continue
        n = headers.get(ticket, 0)
        if n == 0:
            errors.append(
                f"{ticket}: the row delegates its detail to ficha '### {ticket}' "
                "but no such ficha exists -- the pointer is dangling, so the "
                "criterion it defers to is unreachable"
            )
        elif n > 1:
            errors.append(
                f"{ticket}: {n} fichas '### {ticket}' exist -- an ambiguous "
                "pointer cannot say which one carries the evidence"
            )
    return errors


def _check_ficha_bodies(content: str) -> list[str]:
    """Validate ficha headers and that no ficha body re-declares FLT.

    WOT-2026-012b checked only that ``### WOT-...`` headers are well formed.
    WOT-2026-013j adds: a detailed ficha must not re-declare Files Likely Touched
    (owned by the frozen contract, never the backlog body). Tracks the current
    ficha so a violation names its owner ticket.

    WOT-2026-068l: which headers count as ticket fichas is decided by the BOUND
    ``_FICHA_HEADER_HINT_RE`` (declared ticket_prefix + legacy triad), not by the
    old hardcoded substring census (WOT|WT|WP|CTL). Under that census a destino
    declaring RDS was blind to its own malformed ``### RDS-...`` headers: the
    gate printed OK without ever looking at them -- the ficha-level form of the
    same false green WOT-2026-068k closed for table rows.
    """
    errors: list[str] = []
    current_ficha = "<before any ficha>"
    for line in content.splitlines():
        is_ticket_ficha = line.startswith("### ") and bool(
            _require(_FICHA_HEADER_HINT_RE).search(line)
        )
        if is_ticket_ficha:
            current_ficha = line.rstrip().lstrip("# ").strip()
            if not _require(_FICHA_RE).match(line.rstrip()):
                errors.append(f"malformed ficha header: {line.rstrip()!r}")
            continue
        if _FLT_DECLARATION_RE.match(line):
            errors.append(
                f"{current_ficha}: ficha re-declares 'Files Likely Touched' "
                f"({line.strip()!r}). The FLT is owned by the frozen contract "
                "(ticket_contracts.md/work_plan.md), not the backlog. Replace the "
                "declarative bullet with a reference to the contract."
            )
    return errors


# ---------------------------------------------------------------------------
# WOT-2026-023o: the bus projection must not declare an ACTIVE_TICKET that is a
# ghost (no row anywhere) or that is ARCHIVED while its STATUS is still active.
# The motivating incident: STATE.md said ACTIVE_TICKET WOT-2026-022i /
# READY_FOR_REVIEW over a ticket already archived as completed, and no gate saw
# it. A COMPLETED/terminal STATUS pointing only to the archive is the normal
# post-close residual and passes.
# ---------------------------------------------------------------------------

# Valores que STATE.md usa para decir "no hay ticket activo". El motor escribe
# `-` al cerrar sesion; los demas son formas equivalentes que puede dejar una
# proyeccion o una plantilla. Ninguno es un identificador de ticket.
_NO_ACTIVE_TICKET_SENTINELS = state_validation.INVALID_PLAN_IDS


def _read_active_ticket(root: Path) -> tuple[str | None, str | None]:
    """Return (active_ticket, status) from STATE.md, or (None, None) if absent.

    STATE.md is the bus projection (written by bus/supervisor.py). Missing file
    or missing ACTIVE_TICKET means the check does not apply -- it never invents a
    violation from an absent projection.
    """
    state_path = root / ".agent" / "collaboration" / "STATE.md"
    if not state_path.exists():
        return None, None
    content = state_path.read_text(encoding="utf-8-sig")
    projection = parse_state_projection(content)
    if projection.ticket is None:
        return None, None
    ticket = projection.ticket.strip()
    # `-` es el CENTINELA de "ninguno" que escribe el propio motor al cerrar
    # sesion (`.agent/agent_controller.py`, "tras cerrar la sesion ya no hay
    # ticket activo"). El regex captura `\S+`, asi que sin esta excepcion se
    # leia como un ticket llamado "-" y se denunciaba como fantasma: un
    # cierre correcto producia rc=1 por su propia escritura (medido en el
    # destino LEA, 2026-08-02). Tratarlo como ausencia devuelve el par
    # (None, None), que es justo el contrato de "el check no aplica".
    if ticket.strip().lower() in _NO_ACTIVE_TICKET_SENTINELS:
        return None, None
    return (ticket or None), projection.status


def _status_is_non_terminal(status: str | None) -> bool:
    """True only for a KNOWN active (non-terminal) bus state.

    Terminality authority = bus.state_machine.NON_TERMINAL_STATES. An unknown or
    unparseable STATUS is NOT treated as non-terminal: this gate does not flag a
    malformed STATUS (a different concern); the ghost check still covers a missing
    row regardless of STATUS.
    """
    if not status:
        return False
    try:
        return TicketState(status) in NON_TERMINAL_STATES
    except ValueError:
        return False


def _ticket_has_row(ticket_id: str, path: Path) -> bool:
    """True if a markdown table row in ``path`` carries ``ticket_id`` as its ID.

    LAYOUT-ROBUST (WOT-2026-023o, the trap this ticket exists for): the ID lives
    in DIFFERENT columns across surfaces -- cell[1] in backlog.md (after the
    Prioridad column) and cell[0] in _archive/backlog_done.md (no Prioridad), plus
    the archive has a later ``| Ticket | Estado | Nota |`` section. In every known
    layout the ID is the FIRST or SECOND cell, so we match those two by EXACT token
    equality. We deliberately do NOT scan every cell: a later cell (e.g. 'Depende
    de') can hold another ticket's id as a dependency, which would false-match.
    """
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        head = cells[:2]  # ID is cell[0] (archive) or cell[1] (live backlog)
        if ticket_id in head:
            return True
    return False


def validate_active_ticket_state(root: Path) -> list[str]:
    """Return violations for STATE.md's ACTIVE_TICKET vs the scheduling surfaces."""
    ticket, status = _read_active_ticket(root)
    if not ticket:
        return []  # no projection to audit

    collab = root / ".agent" / "collaboration"
    in_live = _ticket_has_row(ticket, collab / "backlog.md")
    in_archive = _ticket_has_row(ticket, collab / "_archive" / "backlog_done.md")

    if not in_live and not in_archive:
        return [
            f"STATE.md ACTIVE_TICKET '{ticket}' (STATUS {status}) has NO row in "
            f"backlog.md nor _archive/backlog_done.md -- a ghost the bus projection "
            f"declares active that no scheduling surface knows."
        ]
    if not in_live and in_archive and _status_is_non_terminal(status):
        return [
            f"STATE.md ACTIVE_TICKET '{ticket}' has a NON-terminal STATUS "
            f"('{status}') but only exists in the archive (terminal history) -- the "
            f"bus projection declares active/in-progress a ticket already archived "
            f"(the WOT-2026-022i drift). Reconcile STATE.md or archive the row's real "
            f"live state."
        ]
    return []


# ---------------------------------------------------------------------------
# WOT-2026-027i: an id that appears BOTH as a live-queue row and an archived row
# (or TWICE inside the archive) lies in both directions -- the reader of the queue
# thinks it is pending, the reader of the archive thinks it is closed. Cell-based
# (the id is the FIRST or SECOND cell across every known layout, same convention
# as _ticket_has_row), never substring: a 'Depende de' cell cites other ids.
# ---------------------------------------------------------------------------


def _row_ticket_id(stripped: str) -> str | None:
    """Return the ticket id of a Prioridad-led queue row, or None otherwise.

    SCOPE (WOT-2026-027i, matched to its authoritative premise probe): a
    scheduling-surface ticket row is Prioridad-led -- ``| Prioridad | Ticket |
    ...`` -- so the id is at RAW split index 2 (index 0 is the empty token before
    the first pipe, index 1 is Prioridad). This is the SAME position 027t's
    _is_ticket_row uses, and it deliberately does NOT match:
      - the archive's compact ``| Ticket | Estado | Nota |`` closure-log rows (id
        at raw index 1) -- those are terminal notes, not queue rows, and a ticket
        legitimately appears in BOTH a closure-log and an archived queue-snapshot;
      - CREDITS / skills reference rows that merely start with a ticket id;
      - a later 'Depende de' cell citing another id (never at index 2).
    Cell-based, never substring.
    """
    if not stripped.startswith("| "):
        return None
    cells = stripped.split("|")
    if len(cells) <= 3:
        return None
    candidate = cells[2].strip()
    return candidate if _require(_TICKET_ROW_CELL_RE).match(candidate) else None


def _ticket_row_ids(path: Path) -> list[str]:
    """Every ticket id that has a table row in ``path`` (WITH multiplicity)."""
    if not path.exists():
        return []
    ids: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        tid = _row_ticket_id(line.strip())
        if tid:
            ids.append(tid)
    return ids


# WOT-2026-052a: the directory of a scheduling surface row. "Prioridad-led"
# means the SAME definition _row_ticket_id uses -- a row that starts with `| `,
# has a Prioridad cell at RAW split index 1 in the known vocabulary, and a
# Ticket cell at index 2. Rows that fail any predicate (header, separator,
# compact `| Ticket | Estado | Nota |` closure-log rows, prose) are NOT part of
# the census universe, so the skip counter never counts things that were never
# eligible to be audited.
def _prio_ticket_cells(path: Path) -> list[str]:
    """Ticket cells (raw index 2) of every Prioridad-led row in ``path``.

    WOT-2026-052a universe census. Unlike ``_row_ticket_id`` / ``_ticket_row_ids``
    this returns the cell REGARDLESS of whether it is a canonical id, so the
    caller can partition the surface into ``validadas`` (regex matches, the rows
    the gate actually audits) and ``saltadas`` (rows that fail the id pattern and
    are silently invisible to every validate_* check). Duplicates are NOT
    collapsed: each row occurrence counts once, with multiplicity, mirroring
    ``_ticket_row_ids``.

    Before: ``path`` exists or does not (a fresh destino has no archive row).
    During: pure line parsing, no I/O beyond the read, no mutation.
    After: a list of cell strings; empty when the file is absent or has no
        Prioridad-led rows.
    """
    if not path.exists():
        return []
    cells: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("| "):
            continue
        raw = stripped.split("|")
        if len(raw) <= 3:
            continue
        if raw[1].strip() not in _PRIORIDAD_WORDS:
            continue
        cells.append(raw[2].strip())
    return cells


def _partition_prioridad_rows(path: Path) -> tuple[list[str], list[str]]:
    """Partition a scheduling surface into (validadas, saltadas) ticket cells.

    WOT-2026-052a: ``validadas`` are the Prioridad-led rows whose Ticket cell is a
    canonical id -- the rows every validate_* check actually sees. ``saltadas``
    are the Prioridad-led rows whose id does not match ``_TICKET_ROW_CELL_RE``
    (e.g. ``DEC-WOT-2026-047b``, ``WOT-2026-STATE-RECON-A``): previously the gate
    returned ``exit 0`` over them without counting or naming them. They remain
    unaudited -- this partition only makes the coverage partial, it does not
    accept the rows.
    """
    canonical: list[str] = []
    skipped: list[str] = []
    for cell in _prio_ticket_cells(path):
        (canonical if _require(_TICKET_ROW_CELL_RE).match(cell) else skipped).append(
            cell
        )
    return canonical, skipped


def _compact_closure_log_cells(path: Path) -> list[str]:
    """Ticket cells of the archive's COMPACT closure-log rows (raw index 1).

    WOT-2026-058w. These rows are excluded from the census DELIBERATELY -- see
    ``_row_ticket_id``'s SCOPE note (WOT-2026-027i): a ticket legitimately
    appears in BOTH a closure-log note and an archived queue snapshot, so
    counting them would double-count and yield a false positive. This helper
    does NOT change that exclusion; it only makes the excluded class COUNTABLE
    so the receipt can NAME it instead of leaving it invisible.

    Before: ``path`` exists or not (a fresh destino has no archive).
    During: pure line parsing, no mutation, no I/O beyond the read.
    After: cell strings of compact rows whose id is canonical; empty when the
        file is absent. Prioridad-led rows are never returned (they belong to
        the census proper).
    """
    if not path.exists():
        return []
    cells: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("| "):
            continue
        raw = stripped.split("|")
        if len(raw) <= 3:
            continue
        if raw[1].strip() in _PRIORIDAD_WORDS:
            continue  # Prioridad-led: already inside the census universe.
        candidate = raw[1].strip()
        if _require(_TICKET_ROW_CELL_RE).match(candidate):
            cells.append(candidate)
    return cells


def _compact_terminal_closure_ids(path: Path) -> dict[str, set[str]]:
    """WOT-2026-058h: compact archive rows carrying a TERMINAL state cell.

    Shape: ``| <ticket-id> | <terminal-state> | ...`` -- the id at RAW index 1,
    the state at RAW index 2, the state in _STATES_REQUIRING_LANDING. Only this
    subclass of the compact layout is closure EVIDENCE for the live-cross check.

    The census this fix was required to run FIRST (ficha DoD d, measured
    2026-08-29 against the real archive: 169 compact rows / 167 unique) found
    the compact class is HETEROGENEOUS: 1 id appears in BOTH internal layouts
    via a CREDITS/skills reference row (WOT-2026-010t), and 2 ids carry
    legitimate double compact entries (WOT-2026-040n completed->superseded;
    WOT-2026-010s closure + credits row). Widening _row_ticket_id to secas
    would have turned both into false positives -- the exact trap the
    deliberate exclusion of WOT-2026-027i avoids. This reader therefore
    DISTINGUISHES the surfaces instead of merging them: terminal-state compact
    rows feed ONLY the live-cross check in validate_live_archive_integrity,
    never the internal duplicate checks, and non-terminal compact rows
    (credits, prose) stay out entirely.

    Before: ``path`` exists or not.
    During: pure line parsing; a row counts only when BOTH cells parse
        (canonical id + terminal state).
    After: map id -> set of terminal states seen; empty when the file is
        absent or carries no terminal compact row.
    """
    if not path.exists():
        return {}
    found: dict[str, set[str]] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("| "):
            continue
        raw = stripped.split("|")
        if len(raw) <= 3:
            continue
        if raw[1].strip() in _PRIORIDAD_WORDS:
            continue  # Prioridad-led: belongs to the snapshot census, not here.
        tid = raw[1].strip()
        state = raw[2].strip()
        if not _require(_TICKET_ROW_CELL_RE).match(tid):
            continue
        if state not in _STATES_REQUIRING_LANDING:
            continue
        found.setdefault(tid, set()).add(state)
    return found


def validate_live_archive_integrity(root: Path) -> list[str]:
    """Return violations for duplicate ids across / within the scheduling surfaces.

    (a) An id present as a LIVE row AND an ARCHIVE row: it lies in both directions.
    (b) An id present TWICE inside the archive: the archive contradicts itself
        (measured: WOT-2026-011b with `pending` and `completed` rows at once).

    DECLARED SCOPE (027i governance loop): both checks count only Prioridad-led
    rows (id at raw index 2), never the archive's compact `| Ticket | Estado |`
    closure-log rows (id at index 1). This is deliberate: a ticket MUST appear in
    a closure-log to be closed, and it legitimately also appears in an archived
    Prioridad-led snapshot -- counting the compact row would turn that normal
    layering into a false positive. Consequence (verified against the real
    archive: 0 compact-only internal dups today): a contradiction that existed
    ONLY between two compact rows would be out of scope. The motivating bug
    (011b) and every real contradiction are Prioridad-led, which this covers.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    live_ids = set(_ticket_row_ids(collab / "backlog.md"))
    archive_all = _ticket_row_ids(collab / "_archive" / "backlog_done.md")
    archive_ids = set(archive_all)

    errors: list[str] = [
        f"{tid}: appears BOTH as a live-queue row in backlog.md AND an archived "
        f"row in _archive/backlog_done.md -- it lies in both directions "
        f"(WOT-2026-027i). Keep exactly one: remove the archived row if the "
        f"ticket is still live, or the live row if it is closed."
        for tid in sorted(live_ids & archive_ids)
    ]
    errors.extend(
        f"{tid}: appears {n} times inside _archive/backlog_done.md -- the "
        f"archive contradicts itself (WOT-2026-027i). Keep exactly one "
        f"archived row for the ticket."
        for tid, n in sorted(Counter(archive_all).items())
        if n > 1
    )
    # WOT-2026-058h: the COMPACT closure-log layout (id at raw index 1) was
    # invisible to the live-cross check above, the exact blind spot where
    # 054p/054r/054s/054t/054u landed (done in compact + pending in the
    # live queue, rc=0). Cross the live queue against terminal-state
    # compact rows only; credits rows and legitimate double closures stay
    # out (census in _compact_terminal_closure_ids's docstring).
    compact_terminal = _compact_terminal_closure_ids(
        collab / "_archive" / "backlog_done.md"
    )
    errors.extend(
        f"{tid}: appears as a live-queue row in backlog.md AND a COMPACT "
        f"archived closure row ('| {tid} | {state} | ...') in "
        f"_archive/backlog_done.md -- it lies in both directions "
        f"(WOT-2026-058h). Keep exactly one: remove the live row if the "
        f"ticket is closed, or the closure row if it is live."
        for tid, states in sorted(compact_terminal.items())
        if tid in live_ids
        for state in sorted(states)
    )
    return errors


# ---------------------------------------------------------------------------
# WOT-2026-026z: a Prioridad-led row in _archive/backlog_done.md must have the
# canonical 8-cell arity. A row broken by an UNESCAPED pipe in its text gains
# extra cells and its terminal commit: cell drifts OUT of the table -- the row is
# archived WITHOUT its landing evidence, the exact datum the archive exists to
# keep. The archive legitimately mixes arities (compact | Ticket | Estado | Nota |
# sections and other schemas), so the guard scopes ONLY to Prioridad-led rows
# (id at raw index 2, same position as _row_ticket_id). It does NOT demand arity
# of the historical debt: the 17 known-broken rows measured 2026-07-21 are a
# DECLARED baseline; a NEW Prioridad-led row with arity != 8 fails naming it.
# The fix for a break is to REMOVE the pipe from the cell text, never to escape
# it: the real consumer (check_backlog_commits_landed) splits on the RAW pipe.
# ---------------------------------------------------------------------------

# Declared legacy baseline (CENSUS anchored 2026-07-21/23, WOT-2026-026z): every
# Prioridad-led archive row that does NOT have the canonical 8-cell arity TODAY.
# The archive census measured: 255 rows at 8 cells (the norm), 3 at 7 cells (an
# older pre-Reactivation 7-column section: 250c/008e/008j), and 17 broken by an
# unescaped pipe (15 at 9 cells, 2 at 10). All 20 non-8 rows are anchored here as
# declared debt -- evidence, not criterion (WOT-2026-024t) -- so the guard NEVER
# demands arity of history. Any ticket id NOT in this mapping must archive as a
# clean 8-cell row. A future cleanup may repair a row and remove its entry;
# nothing may ADD an entry to silence a FRESH break (pinned by
# test_archive_arity_baseline_is_pinned).
#
# The exemption is anchored to the PAIR (id, measured arity), NOT to the id alone
# (governance loop 2026-07-23). An id-only frozenset exempted a baseline ticket
# FOREVER: replacing a legacy row with a brand-new broken one under the same id
# passed the guard silently (measured: a fresh 9-cell row for WOT-2026-014a
# returned 0 violations). Keyed by arity, a baseline id is exempt ONLY at the
# arity actually censused; any OTHER arity for that same id is a fresh break and
# fails like any other row.
_ARCHIVE_ARITY_LEGACY_BASELINE: dict[str, int] = {
    # 17 pipe-break rows: 15 at 9 cells, 2 at 10.
    "WOT-2026-004b": 10,
    "WOT-2026-010h": 10,
    "WOT-2026-013b": 9,
    "WOT-2026-011i": 9,
    "WOT-2026-011h": 9,
    "WOT-2026-013c": 9,
    "WOT-2026-014c": 9,
    "WOT-2026-014a": 9,
    "WOT-2026-014b": 9,
    "WOT-2026-014d": 9,
    "WOT-2026-014e": 9,
    "WOT-2026-014f": 9,
    "WOT-2026-014g": 9,
    "WOT-2026-014h": 9,
    "WOT-2026-014i": 9,
    "WOT-2026-015n": 9,
    "WOT-2026-021i": 9,
    # 3 rows of the older 7-column (pre-Reactivation) archive section.
    "WT-2026-250c": 7,
    "WOT-2026-008e": 7,
    "WOT-2026-008j": 7,
}


def _closure_ticket_id(stripped: str) -> str | None:
    """Return the ticket id of a compact closure-log row, or None otherwise.

    WOT-2026-054i: the archive's CURRENT closure format is a 4-cell row
    ``| TICKET | Estado | Nota | commit:sha |`` where the id sits at RAW split
    index 1 (no Prioridad column). ``_row_ticket_id`` only matches Prioridad-led
    rows (id at raw index 2), so every real closure row -- including a MALFORMED
    one whose unescaped pipe pushed the terminal ``commit:`` cell out of the
    table -- was invisible to ``validate_archive_row_arity`` (measured: the 7
    closures 046g/046i/048u/044r/044p/054b/048g all return None, and an injected
    5-cell broken closure row passes silently).

    This recognizer is deliberately NARROW so it never conflates the two layouts:
    the row must (1) start with ``| `` (like ``_row_ticket_id``), (2) carry a bare
    ticket id at raw index 1, and (3) carry a ``commit:``/``commits:`` evidence
    cell somewhere after the id. The 3-cell historical compact rows
    (``| Ticket | Estado | Nota |``, id at index 1, NO commit cell) are closure
    NOTES without landing evidence and stay out of the arity census -- they are
    the ``_compact_closure_log_states`` surface. Cell-based, never substring.
    """
    if not stripped.startswith("| "):
        return None
    cells = stripped.split("|")
    if len(cells) < 3:
        return None
    candidate = cells[1].strip()
    if not _require(_TICKET_ROW_CELL_RE).match(candidate):
        return None
    if not any(c.strip().startswith(("commit:", "commits:")) for c in cells[2:]):
        return None
    return candidate


# WOT-2026-054i: legacy baseline of ARCHIVED closure-log rows (id at raw index 1)
# that carry a commit: cell but are NOT the current 4-cell format. CENSUSED
# 2026-08-25 from the real workspace archive: 52 rows are the canonical 4-cell
# closure (not listed), and 25 are historical rows of other layouts -- the old
# "Cerrados" 8-column sections of FP-20260723c (``| Ticket | Estado | Titulo |
# Scope | Estado | Depende de | Origen | Commit |``, id at raw index 1) and a few
# 6/7-cell variants. They are DECLARED debt (evidence, not criterion) so the
# guard NEVER demands the current arity of history; a NEW closure row -- any id
# not in this mapping -- must have exactly 4 cells.
#
# ANCHORED BY PAIR (id, censused arity) -- the same form as
# _ARCHIVE_ARITY_LEGACY_BASELINE, for the same reason: a bare id would exempt
# that ticket FOREVER, so replacing a legacy row with a brand-new broken one
# under the same id would pass silently.
_CLOSURE_ARITY_LEGACY_BASELINE: dict[str, int] = {
    # Historical "Cerrados" 8-column section rows (FP-20260723c vuelo), id@1.
    "WOT-2026-022c": 8,
    "WOT-2026-022i": 8,
    "WOT-2026-026q": 8,
    "WOT-2026-027g": 8,
    "WOT-2026-041a": 8,
    "WOT-2026-041b": 8,
    "WOT-2026-026j": 8,
    "WOT-2026-040b": 8,
    "WOT-2026-040t": 8,
    "WOT-2026-040x": 8,
    "WOT-2026-040y": 8,
    "WOT-2026-040q": 8,
    "WOT-2026-040s": 8,
    "WOT-2026-040c": 8,
    "WOT-2026-040j": 8,
    "WOT-2026-040r": 8,
    "WOT-2026-040n": 8,
    "WOT-2026-054j": 8,
    "WOT-2026-048x": 8,
    "WOT-2026-042v": 8,
    "WOT-2026-042q": 8,
    "WOT-2026-043o": 8,
    # Historical 6/7-cell closure variants (id@1, with commit cell).
    "WOT-2026-042w": 6,
    "WOT-2026-040w": 7,
    "WOT-2026-048b": 7,
}


def validate_archive_row_arity(root: Path) -> list[str]:
    """Return violations for NEW broken rows in the archive (026z / 054i).

    The archive mixes TWO live layouts, and this guard audits BOTH (054i): a
    Prioridad-led 8-column row (id at raw index 2, the historical schema) and a
    compact 4-cell closure row ``| TICKET | Estado | Nota | commit:sha |`` (id at
    raw index 1, the CURRENT close format). A NEW row of either layout must have
    exactly its canonical arity (8 / 4); a mismatch is a fresh break, almost always
    an unescaped pipe pushing the terminal commit: cell out of the table. The fix
    is always to REMOVE the pipe (the real consumer splits on the raw pipe), never
    to escape it.

    The baselines exempt the PAIR (id, censused arity), never by id alone: a
    baseline ticket whose row appears at ANY other arity is a fresh break and
    fails.

    DECLARED SCOPE, now closed (054i): a pipe break located BEFORE the Ticket cell
    used to shift the id out of raw index 2, so ``_row_ticket_id`` returned None
    and the row fell outside this guard entirely -- and the 4-cell closure format
    put the id at raw index 1 BY DESIGN, making every real closure row invisible.
    ``_closure_ticket_id`` now audits that format; the 3-cell compact rows without
    a commit: cell are NOT an arity surface (they are the state-vocabulary surface
    of ``_compact_closure_log_states``), and the historical 6/7/8-cell id@1 rows
    are anchored in ``_CLOSURE_ARITY_LEGACY_BASELINE``.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    archive = root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []
    # DECLARED COUPLING (027i/026z governance loop): the archive's Prioridad-led
    # 8-column sections carry the SAME columns as the live Vista rapida table, so
    # the canonical arity reuses _TABLE_HEADER_COLS. Verified identical today. If
    # the archive schema ever diverges from the live table, derive `want` from the
    # archive's own header instead -- this reuse assumes they stay in lockstep.
    want = len(_TABLE_HEADER_COLS)
    errors: list[str] = []
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        tid = _row_ticket_id(stripped)
        layout = "prioridad"
        if tid is None:
            tid = _closure_ticket_id(stripped)
            layout = "closure"
        if tid is None:
            continue
        n = len(stripped.strip("|").split("|"))
        want_n = 4 if layout == "closure" else want
        # CTL-2026-026a cierre (2026-09-02): el archive del destino CTL usa un
        # schema de closure PROPIO de 5 celdas (`| Ticket | Estado | commit: |
        # deliverable_type: | Nota |`), censado en el archive real: 26 de 26
        # filas a arity 5. Aplicar el canonico de 4 del motor a esas filas
        # declararia ROTAS filas legitimas (falso positivo, medido al extender el
        # gate a CTL). El canonico del closure DEL DESTINO manda: 5 para CTL,
        # 4 para WOT/legacy (el motor/workspace). Una fila NUEVA de cualquier
        # otro arity sigue fallando igual (la baseline del motor para WOT se mantiene).
        if layout == "closure" and tid.startswith("CTL-"):
            want_n = 5
        # Exempt by the PAIR (id, censused arity), never by id alone: a baseline
        # ticket is forgiven ONLY at the arity actually measured, so a fresh break
        # under a baseline id still fails.
        baseline = (
            _CLOSURE_ARITY_LEGACY_BASELINE
            if layout == "closure"
            else _ARCHIVE_ARITY_LEGACY_BASELINE
        )
        if baseline.get(tid) == n:
            continue
        if n != want_n:
            errors.append(
                f"{tid}: archived {layout} row has {n} cells, expected {want_n} "
                f"(WOT-2026-026z/054i). Almost certainly an unescaped '|' in the "
                f"row text pushed its terminal 'commit:' cell out of the table. "
                f"REMOVE the pipe from the cell text (do NOT escape it: the real "
                f"consumer splits on the raw pipe)."
            )
    return errors


# ---------------------------------------------------------------------------
# WOT-2026-026t (fase estado): una fila ARCHIVADA con estado NO-TERMINAL es
# trabajo pendiente que desaparecio de la cola viva. Nadie la ve: este gate
# validaba la cola viva y no el archivo, asi que la transicion
# `pending -> archivado` no tenia barrera.
#
# MEDIDO 2026-08-04 sobre el archivo real: 18 filas con estado NO-TERMINAL
# archivadas y AUSENTES de la cola viva. Ninguna era trabajo perdido -- 17 tenian
# commit ancestro de HEAD que las cerraba y `015i` habia hecho su trabajo sin citar
# el id -- pero durante semanas fueron INVISIBLES en las dos superficies: la cola no
# las lista y el archivo las declara pendientes. La fuga es de ETIQUETADO, y esta
# barrera la cierra por construccion.
#
# Las 18 salieron en DOS tandas, y la segunda solo aparecio tras una pasada
# adversarial externa: las 9 primeras eran filas de 8 celdas; las otras 9 estan
# ROTAS por un pipe sin escapar (arity 9) o pertenecen a la seccion historica de 7
# columnas, y la primera version de este guard las SALTABA por heredar el scope de
# `validate_archive_row_arity`. Reportaba OK sobre una superficie que no miraba --
# el mismo falso verde que viene a cerrar. De ahi que la lectura del estado sea
# ARITY-INDEPENDIENTE (ver `_archive_row_state`).
#
# VOCABULARIO TERMINAL: lista blanca, NO complemento de LIVE_STATES.
#
# La primera version derivaba "terminal" por COMPLEMENTO ("todo lo que no sea
# LIVE_STATES") con el argumento de que enumerar caducaria. Un probe propio la
# REFUTO antes de commitear: inyectada la errata `competed` (typo de `completed`)
# en una fila Prioridad-led, el gate devolvia exit 0 -- una errata tipografica
# pasaba como estado terminal valido, que es justo el falso verde que este guard
# viene a cerrar.
#
# El censo del archivo real desmonta el argumento del complemento: hay SEIS
# etiquetas terminales distintas y cuatro concentran 269 de 271 filas
# (`completed` 250, `done` 15, `absorbed` 2, `superseded` 2, mas dos formas de un
# solo uso). El vocabulario ES enumerable, asi que la lista blanca no caduca en la
# practica; y si algun dia hace falta una etiqueta nueva, anadirla aqui es una
# linea con dueno -- muy preferible a que cualquier cadena arbitraria valga.
#
# Las dos formas de un solo uso quedan como BASELINE DECLARADO (evidencia fechada,
# no criterio -- WOT-2026-024t), no como vocabulario recomendado: se aceptan porque
# existen en la historia, no porque debieran repetirse.
# ---------------------------------------------------------------------------

# Etiquetas de cierre canonicas para una fila archivada.
ARCHIVE_TERMINAL_STATES = frozenset(
    {
        "completed",
        "done",
        "closed",
        "absorbed",
        "superseded",
        # Cierres NEGATIVOS: el ticket termina sin entregarse, y eso es un final
        # legitimo, no un pendiente. `blocked-final` es ademas terminal en el
        # vocabulario del bus (bus.state_machine, por complemento de
        # NON_TERMINAL_STATES); `not-pursued` es la decision explicita de no
        # hacerlo. Ambos censados en el archivo real 2026-08-04.
        "blocked-final",
        "not-pursued",
    }
)

# Formas historicas de un solo uso, censadas 2026-08-04. Se toleran porque ya
# estan escritas; NO son vocabulario a imitar. Nada debe ANADIR entradas aqui para
# silenciar un cierre nuevo: usa ARCHIVE_TERMINAL_STATES.
_ARCHIVE_TERMINAL_LEGACY = frozenset({"completed-via-010n", "resuelto-por-workflow"})


def _archive_row_state(cells: list[str]) -> str:
    """Locate the Estado cell of an archived row, tolerating pipe-shifted rows.

    Position alone is NOT enough (measured 2026-08-04): the canonical index is 4,
    but an unescaped pipe INSIDE the Titulo cell splits it in two and shifts every
    later column one slot right -- `WOT-2026-015n` and `WOT-2026-021i` keep their
    real `completed` at index 5, while index 4 holds the Scope (`motor/...`).
    Reading index 4 blindly reported those as UNKNOWN states, i.e. accused two
    correctly-closed rows.

    The canonical index 4 has PRIORITY and the fallback is NARROW, because the two
    failure modes must not be conflated (regression caught by mutation while
    building this): a SHIFTED column and a TYPO look alike at index 4 -- both hold
    something that is not a state. If the fallback simply scanned for any known
    state, the typo `competed` would be silently skipped in favour of the real
    `completed` sitting one slot right, and the guard would stop catching exactly
    the misspelling it exists for.

    The discriminator is what index 4 CONTAINS. A shifted row leaves the Scope
    there, and Scope has a recognisable shape (`motor/...`, `ci/...`: a slug with a
    slash, never a state word). So: read index 4; if it is a known state, done. If
    it looks like a Scope slug, the row is shifted -- look one slot right. Anything
    else at index 4 is reported as-is, which is how a typo stays visible.
    """
    known = ARCHIVE_TERMINAL_STATES | _ARCHIVE_TERMINAL_LEGACY | set(LIVE_STATES)
    candidate = cells[4].lower()
    if candidate in known:
        return candidate
    # Scope-shaped cell at the Estado slot => the row is pipe-shifted, not mistyped.
    if "/" in candidate and len(cells) > 5:
        shifted = cells[5].lower()
        if shifted in known:
            return shifted
    return candidate


def _compact_closure_log_states(archive: Path) -> list[str]:
    """Audit the archive's COMPACT closure-log rows (``| Ticket | Estado | Nota |``).

    The Prioridad-led check above deliberately ignores these rows: the id sits at a
    different index and they are closure NOTES, not queue snapshots -- counting them
    in the duplicate-id checks would turn normal layering into false positives.

    But "not a queue row" does not mean "may declare pending work". A compact row
    saying `| WOT-... | pending | ...` claims live work inside history exactly like
    a Prioridad-led one, and the Prioridad-led guard would never see it. An
    adversarial pass raised this as an open hole; measured 2026-08-04 there are 124
    compact rows and ZERO carry a live state, so this closes the door BEFORE anyone
    walks through it rather than after (the 18 rows the sibling check found were
    only visible once someone looked).

    Scope note: only the state VOCABULARY is audited here. Unknown labels are NOT
    reported for compact rows -- their Nota column is free prose and a two-cell
    layout gives no reliable way to tell a typo from an abbreviation.
    """
    live = set(LIVE_STATES)
    errors: list[str] = []
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("| "):
            continue
        raw = stripped.split("|")
        # Compact layout: id at raw index 1 (no Prioridad column). A Prioridad-led
        # row has its id at index 2 and is handled by the caller.
        if len(raw) <= 2 or not _require(_TICKET_ROW_CELL_RE).match(raw[1].strip()):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) <= 1:
            continue
        state = cells[1].lower()
        if state in live:
            errors.append(
                f"{raw[1].strip()}: compact closure-log row declares the "
                f"NON-terminal state '{state}'. The closure log records how a "
                f"ticket ENDED; a live state there hides pending work inside "
                f"history just like an archived queue row does."
            )
    return errors


def validate_archive_states(root: Path) -> list[str]:
    """Return violations for archived rows still carrying a LIVE (non-terminal) state.

    Before: ``root`` is the destino root; the archive may or may not exist.
    During: reads only Prioridad-led rows (id at raw index 2, same convention as
        _row_ticket_id) -- the archive's compact ``| Ticket | Estado | Nota |``
        closure-log rows use a different layout and are not queue snapshots.
        Cross-references the live queue so the diagnostic can say whether the
        ticket is merely mislabeled or has vanished from both surfaces.
    After: one error per archived row whose state belongs to LIVE_STATES. No
        mutation.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    archive = collab / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []

    live_ids = set(_ticket_row_ids(collab / "backlog.md"))
    errors: list[str] = []
    errors.extend(_compact_closure_log_states(archive))
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        tid = _row_ticket_id(stripped)
        if tid is None:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        # ARITY-INDEPENDIENTE (hallazgo del bucle L800, Codex): la primera version
        # hacia `continue` cuando la arity no era 8, heredando el scope de
        # validate_archive_row_arity. Eso dejaba INVISIBLES 9 filas MAS -- las
        # rotas por un pipe sin escapar (`014a/b/d/e/f/g/h/i`, arity 9) y una de
        # la seccion historica de 7 columnas (`WT-2026-250c`) -- todas con estado
        # LIVE. El guard daba OK sobre una superficie que nunca miraba, que es
        # justo el falso verde que viene a cerrar.
        # La arity es competencia de validate_archive_row_arity; AQUI solo importa
        # que la celda de Estado exista y se pueda leer. En las tres layouts
        # censadas (7, 8 y 9+ celdas) el Estado sigue en el indice 4, porque el
        # pipe que rompe la fila aparece DESPUES, en el texto del titulo.
        if len(cells) <= 4:
            continue  # sin celda de Estado que auditar
        state = _archive_row_state(cells)
        if state in ARCHIVE_TERMINAL_STATES or state in _ARCHIVE_TERMINAL_LEGACY:
            continue
        if state in LIVE_STATES:
            where = (
                "it also has a live row (so the archived copy is the stale one)"
                if tid in live_ids
                else "and it has NO live row -- the ticket is invisible in BOTH surfaces"
            )
            errors.append(
                f"{tid}: archived row still declares the NON-terminal state "
                f"'{state}' {where}. A row in _archive/backlog_done.md is HISTORY: "
                f"it must carry a terminal state "
                f"({'/'.join(sorted(ARCHIVE_TERMINAL_STATES))}). Close it with its "
                f"landing evidence (commit:<sha>) or move it back to the live queue "
                f"-- do not leave pending work filed as history."
            )
        else:
            # Ni terminal ni live: casi siempre una ERRATA (`competed`) que el
            # complemento de LIVE_STATES habria aceptado como terminal.
            errors.append(
                f"{tid}: archived row has the UNKNOWN state '{state}' -- it is "
                f"neither a terminal state "
                f"({'/'.join(sorted(ARCHIVE_TERMINAL_STATES))}) nor a live one. "
                f"Almost certainly a typo: an unrecognised label must NOT pass as "
                f"'closed' just because it is not a live state."
            )
    return errors


# WOT-2026-053d: terminal states that REQUIRE landing evidence (commit:<sha>).
# States like "absorbed" or "not-pursued" legitimately have "-" (no landing).
_STATES_REQUIRING_LANDING = frozenset(
    {
        "completed",
        "done",
        "closed",
        "superseded",
        "blocked-final",
    }
)

# WOT-2026-054b: legacy baseline of ARCHIVED rows that lack landing evidence.
# CENSUSED 2026-08-14 from the real workspace archive (86 rows out of 302 that
# require evidence; the other 216 comply).
#
# ANCHORED BY PAIR (id, censused cell) -- deliberately the dict form of
# _ARCHIVE_ARITY_LEGACY_BASELINE, NOT a frozenset-of-ids form. The reason is the one already measured and
# documented at _ARCHIVE_ARITY_LEGACY_BASELINE: a bare id would exempt that
# ticket FOREVER, so replacing a legacy row with a brand-new broken one under
# the same id would pass silently. Here that risk is live, not theoretical: a
# `completed` row with `-` can be rewritten in any closeout. Keying on the exact
# cell means ANY change to it -- including "fixing" it to a different absence --
# expels the row from the baseline and the guard bites.
#
# WHY FROZEN RATHER THAN BACKFILLED (measured 2026-08-14, 4-lens governance loop):
#   - 66 rows carry '-'; 14 carry DISTILLED PROSE (a lesson learned, e.g.
#     "un guard que aprueba lo que no puede verificar..."); 6 carry an HTML
#     comment. The 20 non-'-' rows hold information that exists in NO other
#     surface: overwriting them with a sha would DESTROY canonical memory to
#     satisfy a regex.
#   - Of the 86, only 38 have a single attributable commit. 35 have 2-3
#     candidates (choosing = judgement, not extraction), 6 are merely mentioned
#     by other tickets' commits, and 7 have no commit at all. A backfilled sha
#     chosen by eye is INDISTINGUISHABLE from the 216 rows where the sha was
#     written in the act -- it would degrade the evidentiary value of the whole
#     column. An honest '-' is strictly better than a plausible guess.
#   - A retroactive fix is also not inert: check_backlog_commits_landed.py
#     CONSUMES `commit:<sha>` from this archive and verifies the object reaches
#     origin/main. Backfilling invented shas would turn 86 silences into hard
#     failures there.
#
# The invariant is "every archived terminal row NOT in this census carries
# landing evidence" -- that does not expire. The number 86 is dated evidence,
# never the acceptance criterion (AGENTS.md: "criterio invariante, evidencia
# fechada"). The census can only SHRINK: repairing a row removes its entry.
_LANDING_EVIDENCE_LEGACY_BASELINE: dict[str, str] = {
    "WOT-2026-004b": "<!-- verificado: motor 9c7c91d. guard .git anclado a segmento (^",
    "WOT-2026-008e": "-",
    "WOT-2026-008j": "-",
    "WOT-2026-011a": (
        "<!-- follow-up estrechado y congelado: 010u ya bloquea el rename sin "
        "commit en pre-handoff/validate, pero 011d demostro que --session-close "
        "aun puede dejar el limbo y trasladar la contaminacion al ticket "
        "siguiente. V1: post-condicion fail-closed en closeout_steps/archival o "
        "session_closeout que nombre origen/destino + comando exacto de "
        "reconcile. NO auto-commit del archivador en este ticket. -->"
    ),
    "WOT-2026-011c": (
        "<!-- recurre 008f/008k/008j/010w. 010v detecta control chars <32 "
        "(defensa-en-profundidad) pero la FUENTE que inyecta BOM+CR-stray en "
        ".md NO esta verificada (sospechas: PowerShell heredoc, launcher, "
        "pre-commit). SPIKE primero: identificar la fuente con evidencia antes "
        "de proponer cualquier fix; nace abierto si se salta el spike. Decidir "
        "despues si hay fix de fuente o si 010v ya es suficiente. -->"
    ),
    "WOT-2026-011h": "-",
    "WOT-2026-012a": "-",
    "WOT-2026-013c": "-",
    "WOT-2026-014e": "-",
    "WOT-2026-014i": "-",
    "WOT-2026-014s": "-",
    "WOT-2026-014u": "-",
    "WOT-2026-015a": "-",
    "WOT-2026-015b": "-",
    "WOT-2026-015d": "-",
    "WOT-2026-015f": "-",
    "WOT-2026-015l": "-",
    "WOT-2026-015n": "-",
    "WOT-2026-015o": "-",
    "WOT-2026-015p": "-",
    "WOT-2026-016b": "-",
    "WOT-2026-016c": "-",
    "WOT-2026-016d": "-",
    "WOT-2026-016g": "-",
    "WOT-2026-016j": "-",
    "WOT-2026-016m": "-",
    "WOT-2026-016o": "-",
    "WOT-2026-016p": "-",
    "WOT-2026-016s": "-",
    "WOT-2026-016t": "-",
    "WOT-2026-016u": "-",
    "WOT-2026-016w": "-",
    "WOT-2026-018a": "-",
    "WOT-2026-018b": "-",
    "WOT-2026-019a": "-",
    "WOT-2026-019b": "-",
    "WOT-2026-019c": "-",
    "WOT-2026-019d": "-",
    "WOT-2026-019i": "-",
    "WOT-2026-021k": (
        "el guard aprobaba lo que no podia verificar; DOS barreras separadas, "
        "cada una con su mutacion"
    ),
    "WOT-2026-023i": (
        "3 agentes no hallaron el estado operativo: la causa era un campo null"
    ),
    "WOT-2026-023r": (
        "el test llamaba bug a una reentrada legitima Y ocultaba un TOCTOU "
        "real: era ambiguo, no falso"
    ),
    "WOT-2026-023s": (
        "Review 2 cazo que la mitad cross-process del fix no tenia barrera"
    ),
    "WOT-2026-024d": (
        "un fix que cubre UN vector de dos es un falso-verde con los tests en "
        "verde: los tests median copy_tree mientras el dano vivia en "
        "prune_residues. Lo caza el PLAN-AUDIT, antes de construir; y la "
        "AUDITORIA HERMANA caza lo que el autor se auto-certifica despues."
    ),
    "WOT-2026-024z": (
        "una norma no es un mecanismo: la regla estaba escrita en el prompt de "
        "cierre 3.5 y nadie la imponia. El guard BLOQUEO su propio commit hasta "
        "que 025e limpio la fuga -> guard con dientes reales. checkout_princ NO "
        "es aguja: el nombre del repo es identidad, no fuga (47 falsos rojos "
        "evitados)."
    ),
    "WOT-2026-025e": (
        "024z declaro el motor agnostico midiendo UNA aguja (verde que no "
        "gano); 025e amplio a 4 agujas + denominador cerrado. El denominador "
        "roto (35% auditado) era el defecto de 024c en el propio probe: un "
        "guard sin denominador salta en silencio."
    ),
    "WOT-2026-039m": (
        "<!-- verificado: commit:816f4dc; mutation x2 (cruce-superficies + IDF) "
        "0->1->0; dogfooding corpus real 583 entradas, 4/4 casos listan su "
        "duplicado; DEFAULT_TOP=5 = borde N=3 de meseta medida, cota superior "
        "abierta; CONTRACT_AUDIT CHANGESx3 aplicados -> MANAGER_REVIEW "
        "APPROVEx3; suite 4819 passed/47 skipped @816f4dc==HEAD -->"
    ),
    "WOT-2026-044o": "-",
    "WOT-2026-044q": "-",
    "WOT-2026-045b": "-",
    "WOT-2026-047h": "-",
}

# WOT-2026-059s: validate_archive_prose_preservation ONLY protects prose for
# ids that REMAIN in _LANDING_EVIDENCE_LEGACY_BASELINE. The moment an id is
# retired from that dict (because someone "repairs" its row), that function
# stops looking at it FOREVER -- regardless of whether the repair actually
# preserved the distilled lesson text or silently destroyed it while adding
# unrelated landing evidence. That is the exact blind spot measured by
# WOT-2026-056e: commit 9a0db6a added real `commit:<sha>` cells to 35 rows
# while destroying 2 of their distilled prose comments, and f953519 retired
# those same 35 ids from the baseline in the SAME act, so no validator ever
# saw the destruction (baseline census 86 -> 0 errors after retirement vs.
# 5 errors measured against the OLD census over the SAME archive state).
#
# This dict is NOT about landing evidence (validate_archive_landing_evidence
# already re-enforces that unconditionally the instant an id leaves the
# baseline -- its exemption simply disappears, no new code needed for that).
# This dict is about PROSE: it captures the exact baseline prose value being
# retired, so prose preservation keeps being checked forever even after the
# id leaves the shrinking baseline.
#
# PROTOCOL: retiring an id from _LANDING_EVIDENCE_LEGACY_BASELINE without
# adding it here, in the SAME commit, with the EXACT prose value it carried
# in the baseline, reproduces the bug this ticket closes. Append-only: a
# retired entry is never removed from this dict. Ids whose baseline value
# was "-" or an HTML comment (not prose per `_is_prose_baseline`) carry no
# preservation obligation and do not need an entry here.
_LANDING_EVIDENCE_LEGACY_RETIRED: dict[str, str] = {}


def _archive_row_reactivation(cells: list[str]) -> str:
    """Locate the Reactivation cell of an archived row, tolerating pipe-shifted rows.

    Uses the same shift detection as ``_archive_row_state``: if cells[4]
    contains a Scope-shaped slug (``/``), the row is pipe-shifted and
    Reactivation moves one slot right.

    Normal layout (after strip+split): ``[Priority, Ticket, Title, Scope,
    State, Depende, Origen, Reactivation]`` -- Reactivation at index 7.
    Shifted layout: ``[Priority, Ticket, Title1, Title2, Scope, State,
    Depende, Origen, Reactivation]`` -- Reactivation at index 8.
    """
    idx = 8 if len(cells) > 4 and "/" in cells[4].lower() else 7
    if len(cells) > idx:
        return cells[idx].strip()
    return "-"


def validate_archive_landing_evidence(root: Path) -> list[str]:
    """Return violations for terminal rows lacking landing evidence.

    Before: ``root`` is the destino root; the archive may or may not exist.
    During: reads Prioridad-led rows from ``_archive/backlog_done.md``. For
        each row whose state is in ``_STATES_REQUIRING_LANDING``, checks
        that SOME cell of the row starts with ``commit:``/``commits:`` --
        i.e. evidence of where the work landed -- or that the Reactivation
        column starts with ``external:``/``condition:``.
        Rows with state ``absorbed``/``not-pursued`` legitimately carry
        ``-`` (no landing) and are not flagged.
        Column-agnostic landing evidence (ticket 027a, D1): the evidence
        cell is ANY cell of the row, same criterion as the sibling guard
        ``check_backlog_commits_landed._commit_cell`` (WOT-2026-024c). The
        criterion is EXACTLY ``cell.startswith(("commit:", "commits:"))``,
        never substring: 2026-09-02 the destino archive has 22 PROSE cells
        containing ``commit:`` mid-sentence (e.g. 018f) that must NOT count
        (measured: substring would credit 18 rows by narrative prose).
        CONFLACION DOCUMENTADA, no retirada (ticket 027a, D3):
        ``condition:`` as landing evidence is a semantic conflation -- the
        prefix comes from ``REACTIVATION_PREFIXES`` (:66), vocabulary of
        the LIVE queue where it means "condition to reactivate", not
        landing evidence. Retiring it would raise the violations 3 -> 10
        (measured: 7 of the 15 exempted rows -- 014n, 014o, 014p, 014q,
        014r, 015b, 013y -- carry no ``commit:`` cell at all), so it is
        documented here and its follow-up is census'd, not retired.
    After: one error per terminal row without landing evidence. No mutation.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    archive = collab / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []

    errors: list[str] = []
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        tid = _row_ticket_id(stripped)
        if tid is None:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) <= 4:
            continue  # sin celda de Estado que auditar
        state = _archive_row_state(cells)
        if state not in _STATES_REQUIRING_LANDING:
            continue
        reactivation = _archive_row_reactivation(cells)
        # Column-agnostic (ticket 027a D1): commit:/commits: se leen en
        # CUALQUIER celda (el hermano _commit_cell:363 ya es asi);
        # external:/condition: siguen siendo vocabulario de la celda
        # Reactivation. `startswith`, nunca `in`: una celda de prosa que
        # MENCIONA 'commit:' (22 medidas en el archive del destino) no
        # acredita.
        has_landing = any(
            c.startswith(("commit:", "commits:")) for c in cells
        ) or reactivation.startswith(("external:", "condition:"))
        if not has_landing:
            # WOT-2026-054b: exempt ONLY the censused legacy pair (id, cell).
            # Keyed on the exact cell, so any rewrite of the row -- including
            # swapping one absence for another -- falls through and fails.
            if _LANDING_EVIDENCE_LEGACY_BASELINE.get(tid) == reactivation:
                continue
            errors.append(
                f"{tid}: archived row with terminal state '{state}' has no landing "
                f"evidence in Reactivation column ('{reactivation}'). Expected "
                f"'commit:<sha>' or 'external:<ref>' -- a terminal row without "
                f"landing evidence violates the transfer contract (WOT-2026-026t)."
            )
    return errors


def validate_archive_retired_prose_preservation(root: Path) -> list[str]:
    """Return violations for RETIRED ids whose distilled prose was destroyed.

    Before: ``root`` is the destino root; the archive may or may not exist.
    During: for every tid in ``_LANDING_EVIDENCE_LEGACY_RETIRED`` (ids that
        USED to be prose-censused in ``_LANDING_EVIDENCE_LEGACY_BASELINE``
        and were retired from it), checks that the preserved prose value
        recorded at retirement time STILL appears as a substring in that
        tid's CURRENT Reactivation cell in ``_archive/backlog_done.md`` --
        the exact same criterion ``validate_archive_prose_preservation``
        applies to entries still in the baseline. A row missing entirely
        from the archive is also an error (the retirement claimed the row
        was repaired; it must still exist).
    After: one error per retired tid whose prose was destroyed or whose row
        vanished. No mutation.

    WOT-2026-059s: unlike landing evidence (which
        ``validate_archive_landing_evidence`` already re-enforces the
        instant an id leaves the baseline -- its exemption simply
        disappears), PROSE preservation has no such automatic fallback:
        once an id leaves ``_LANDING_EVIDENCE_LEGACY_BASELINE``,
        ``validate_archive_prose_preservation`` stops looking at it
        forever, with no other validator picking up the slack. That is the
        blind spot measured by WOT-2026-056e (commit 9a0db6a destroyed 2 of
        35 retired rows' distilled prose while adding real `commit:<sha>`
        cells; f953519 retired those same 35 ids from the baseline in the
        SAME act, so nothing ever flagged the destruction). This function
        is the fallback: it keeps checking prose preservation for ids after
        they leave the shrinking baseline, forever (append-only dict).
    """
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    archive = collab / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []

    archive_reactivations = _read_archive_reactivations(archive)

    # WOT-2026-058k (same guard as validate_archive_prose_preservation,
    # Codex review WOT-2026-059s objection 3): _LANDING_EVIDENCE_LEGACY_RETIRED
    # censes debt of ONE workspace (the motor). A foreign destino's archive
    # never had these WOT rows -- without this guard, every entry here would
    # become a permanent, irresolvable "row missing from archive" error for
    # any OTHER destino the moment the dict gains a real entry.
    if not any(
        tid in archive_reactivations for tid in _LANDING_EVIDENCE_LEGACY_RETIRED
    ):
        return []

    errors: list[str] = []
    for tid, preserved_prose in _LANDING_EVIDENCE_LEGACY_RETIRED.items():
        if not _is_prose_baseline(preserved_prose):
            continue  # "-" or an HTML comment: no preservation obligation.
        if tid not in archive_reactivations:
            errors.append(
                f"{tid}: retirado de _LANDING_EVIDENCE_LEGACY_BASELINE pero su "
                f"fila ya no existe en el archive -- retirada incoherente "
                f"(WOT-2026-059s)."
            )
            continue
        actual = archive_reactivations[tid]
        if preserved_prose not in actual:
            errors.append(
                f"{tid}: prosa destilada destruida tras la retirada del censo "
                f"(WOT-2026-059s/WOT-2026-056e); esperada substring "
                f"'{preserved_prose[:80]}...' pero la celda actual es "
                f"'{actual[:80]}...'."
            )
    return errors


def _read_archive_reactivations(archive: Path) -> dict[str, str]:
    """Map ticket id -> Reactivation cell for every Prioridad-led archived row."""
    result: dict[str, str] = {}
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        tid = _row_ticket_id(stripped)
        if tid is None:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) <= 4:
            continue
        result[tid] = _archive_row_reactivation(cells)
    return result


def _is_prose_baseline(val: str) -> bool:
    """True if the baseline value is prose (not dash, not HTML comment)."""
    return val != "-" and not val.startswith("<!--")


def validate_archive_prose_preservation(root: Path) -> list[str]:
    """Return violations for censused rows whose distilled prose was destroyed.

    Before: ``root`` is the destino root; the archive may or may not exist.
    During: for every entry in ``_LANDING_EVIDENCE_LEGACY_BASELINE`` whose
        value is prose (not ``-`` and not an HTML comment ``<!-- ... -->``),
        checks that the corresponding Prioridad-led row in
        ``_archive/backlog_done.md`` still contains that prose as a substring
        in its Reactivation column.  A censused row whose Reactivation was
        overwritten to bare ``commit:<sha>`` (destroying the prose) is an
        ERROR, as is a censused row missing from the archive entirely.
    After: one error per destroyed prose entry.  No mutation.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    archive = collab / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []

    archive_reactivations = _read_archive_reactivations(archive)

    # WOT-2026-058k: el baseline censa deuda de UN workspace concreto (el del
    # motor, 51 entradas, todas de prefijo WOT). Aplicarlo a CUALQUIER destino
    # exige filas que ese destino NUNCA tuvo -> 7 errores permanentes e
    # IRRESOLUBLES desde el destino (no puede crear filas WOT ajenas, y borrar
    # el baseline no es suyo). Medido 2026-08-21 sobre un destino de prefijo
    # CTL: 7 errores, todos "censused row missing from archive".
    # El baseline solo gobierna al archive que lo censo: si NINGUNA de sus
    # entradas aparece aqui, este no es ese workspace y no hay prosa que
    # preservar. Un archive que SI las tiene sigue gobernado por completo, asi
    # que la barrera no se relaja donde nacio (control positivo en los tests).
    if not any(
        tid in archive_reactivations for tid in _LANDING_EVIDENCE_LEGACY_BASELINE
    ):
        return []

    errors: list[str] = []
    for tid, censused_prose in _LANDING_EVIDENCE_LEGACY_BASELINE.items():
        if not _is_prose_baseline(censused_prose):
            continue
        if tid not in archive_reactivations:
            errors.append(
                f"{tid}: censused row with prose content missing from archive; "
                f"prosa destilada perdida (WOT-2026-054u)."
            )
        elif censused_prose not in archive_reactivations[tid]:
            actual = archive_reactivations[tid]
            errors.append(
                f"{tid}: distilled prose destroyed in Reactivation column; "
                f"expected substring '{censused_prose[:80]}...' but got "
                f"'{actual[:80]}...' (WOT-2026-054u)."
            )
    return errors


def _terminal_ticket_states(archive: Path) -> dict[str, str]:
    """Map ticket id -> terminal state for every archived Prioridad-led row.

    Before: ``archive`` exists and is readable.
    During: reads BOTH layouts del archive, que es justo donde la primera version
        de esta funcion fallaba. (1) Filas Prioridad-led (id en indice 2, Estado
        en 4), via ``_row_ticket_id``. (2) El closure-log COMPACTO
        (``| Ticket | Estado | Nota |``, id en indice 1), el mismo layout que
        ``_compact_closure_log_states`` audita. Arity-INDEPENDIENTE a proposito
        (ver validate_archive_states): gatear por arity==8 escondio 9 filas.
    After: returns the mapping; no mutation. Rows in a live state are omitted,
        so a lookup miss means "not closed" (or "not archived").

    POR QUE MIRA LOS DOS LAYOUTS (bucle de gobierno, lentes BA11 y BA13):
    la primera version solo censaba Prioridad-led y por eso reproducia EL MISMO
    defecto que su propio guard denuncia -- un censo incompleto que sale verde
    sobre un universo que excluye el objeto. SNAPSHOT FECHADO 2026-08-06 (es
    EVIDENCIA, no criterio: caduca sola y no debe releerse como invariante):
    censo 299 -> 408 ids terminales al mirar los dos layouts, con 109 cerrados
    SOLO en el compacto, y 13 falsos negativos REALES que antes no se veian
    (entre ellos `020l`->`020k`, `020v`->`020u`, `038e`->`020a`,
    `042g`->`042f`, todos `completed`). El
    hermano `validate_archive_states` ya habia tenido que anadir
    `_compact_closure_log_states` por esta misma razon: la leccion estaba
    escrita y esta funcion no la aplicaba.
    """
    terminal: dict[str, str] = {}
    for line in archive.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        raw = stripped.split("|")
        tid = _row_ticket_id(stripped)
        if tid is not None:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) <= 4:
                continue
            state = _archive_row_state(cells)
        elif len(raw) > 2 and _require(_TICKET_ROW_CELL_RE).match(raw[1].strip()):
            # Layout compacto: | Ticket | Estado | Nota |
            tid = raw[1].strip()
            state = raw[2].strip().lower()
        else:
            continue
        if state in ARCHIVE_TERMINAL_STATES or state in _ARCHIVE_TERMINAL_LEGACY:
            terminal[tid] = state
    return terminal


def validate_live_dependencies(root: Path) -> list[str]:
    """Return violations for LIVE rows whose ``Depende de`` cites a TERMINAL ticket.

    Before: ``root`` is the destino root; ``backlog.md`` may or may not exist and
        the archive may be absent (a fresh destino has no closures yet).
    During: reads the ``Depende de`` cell (raw index 5) of every Prioridad-led row
        in the LIVE queue and resolves each cited id against the archive's
        terminal states. A cell may cite SEVERAL ids separated by commas
        (precedent: ``WOT-2026-013b`` -> ``WOT-2026-011e, WOT-2026-010m``), so
        each is resolved independently. ``-`` and empty mean "no dependency".
        Arity-INDEPENDIENTE by deliberate design: the sibling
        validate_archive_states documents that gating on arity==8 hid 9 rows
        broken by an unescaped pipe. The dependency cell keeps index 5 across the
        censused layouts because the extra pipe appears LATER, inside the title.
    After: one error per live row blocked by an already-closed ticket. No mutation.

    WOT-2026-049c (barrera del bucle de gobierno): `049g` quedo `pending` con
    `Depende de: WOT-2026-049c` DESPUES de que `049c` se cerrara con
    `commit:4199f17`. El contrato salia rc=0 porque la celda `Depende de` solo se
    nombraba para EXCLUIRLA del matching de ids (`:76`, `:89`, `:469-470`,
    `:517`) -- se conocia la celda y se evitaba a proposito, pero NADA validaba
    el ESTADO del ticket citado. Es el patron del denominador: el guard corre,
    sale verde, y el objeto no esta en su universo. Un bloqueo que apunta a un
    difunto es indistinguible de un bloqueo real, y congela al heredero.
    """
    # WOT-2026-068k: patron por-destino; sin ticket_prefix declarado -> violacion
    # explicita fail-closed, nunca escanear con lista cableada.
    bound, prefix_err = ensure_bound(root)
    if not bound:
        return [f"[fail-closed] ticket_prefix no resoluble para {root}: {prefix_err}"]
    collab = root / ".agent" / "collaboration"
    backlog = collab / "backlog.md"
    archive = collab / "_archive" / "backlog_done.md"
    if not backlog.exists() or not archive.exists():
        return []

    terminal = _terminal_ticket_states(archive)
    live_ids = set(_ticket_row_ids(backlog))
    errors: list[str] = []
    for line in backlog.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        tid = _row_ticket_id(stripped)
        if tid is None:
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) <= 5:
            continue
        raw = cells[5]
        # El CENTINELA `-` declara "sin dependencia", y la prosa que le sigue es
        # traza HISTORICA de un bloqueo ya satisfecho, conservada a proposito
        # (caso vivo: `- [028a SATISFECHA 2026-07-21: archivada ...]`). Se honra
        # el centinela por si mismo: si la celda EMPIEZA por `-`, no hay
        # dependencia, aunque el texto de la traza cite ids con prefijo completo.
        # Sin esto, `- [WOT-2026-028a SATISFECHA]` seria un FALSO POSITIVO --
        # hueco que levanto la lente codex sobre el test anti-falso-positivo
        # anterior, que solo cubria la variante sin prefijo (`- [0D2B ...]`).
        if raw in {"", "-"} or raw.startswith("-"):
            continue
        # EXTRAE ids, no los separa por comas (bucle de gobierno, lente lector-FS):
        # la celda puede llevar PROSA pegada al id -- casos reales medidos,
        # `WOT-2026-026j [026h SATISFECHA ...]` y `- [028a SATISFECHA ...]`. Un
        # `split(",")` + lookup EXACTO convierte eso en un token que NUNCA resuelve
        # y se descarta EN SILENCIO: dos violaciones vivas (`029e`->`026j` y
        # `026u`->`028a`, ambos `completed`) quedaban invisibles. Es el MISMO patron
        # del denominador que este guard existe para cerrar, en su tercera forma.
        # `findall` sobre el patron de ticket captura el id venga como venga.
        for dep in dict.fromkeys(_require(_DEPENDS_ON_ID_RE).findall(raw)):
            if dep not in terminal and dep not in live_ids:
                # COLGANTE: el id no existe en NINGUNA superficie. `terminal.get`
                # daria None y se leeria como "no cerrado" -- silencio sobre una
                # fila igualmente congelada. Casos vivos: `044u/044y/044x` ->
                # `WOT-2026-044t`, inexistente. Es el mismo falso verde por
                # denominador, y por eso NO se aplaza (la lente codex senalo que
                # dejarlo fuera era el mismo aplazamiento por el que ya me
                # tumbaron una ronda antes).
                errors.append(
                    f"{tid}: 'Depende de' cita {dep}, que NO EXISTE ni en la cola "
                    f"viva ni en _archive/backlog_done.md. Un bloqueo hacia un id "
                    f"fantasma congela la fila igual que uno hacia un difunto: "
                    f"corrige el id o pon '-'."
                )
                continue
            state = terminal.get(dep)
            if state is not None:
                errors.append(
                    f"{tid}: 'Depende de' cita {dep}, que ya esta CERRADO "
                    f"(estado '{state}' en _archive/backlog_done.md). Un bloqueo "
                    f"que apunta a un ticket terminal congela la fila sin motivo: "
                    f"pon '-' si la dependencia ya no aplica."
                )
    return errors


# ---------------------------------------------------------------------------
# WOT-2026-059p: detail-section stale states after closure transfer.
#
# When a ticket row is archived (traspaso de cierre), the backlog's Ficha
# detallada section may still declare a LIVE state (e.g. "Estado: pending")
# that contradicts the terminal archive row. No validate_* crosses the
# live-section x archive boundary; the gate returns rc=0 silently.
#
# This function detects that mismatch: a ficha declares a LIVE state for a
# ticket whose archive row is TERMINAL. Severity: WARN (prints, does not
# block the tree).
# ---------------------------------------------------------------------------

# LIVE states as they appear in ficha "Estado:" declarations (lowercase,
# matching the backlog's LIVE_STATES vocabulary).
_DETAIL_LIVE_STATES = frozenset(LIVE_STATES)


def _extract_ficha_sections(content: str) -> list[tuple[str, list[str]]]:
    """Return list of (ticket_id, lines) for each ficha detail section.

    Before: ``content`` is the whole backlog.md text.
    During: pure string parsing -- walks lines, detects ficha headers,
        collects body lines until next ficha header or EOF.
    After: one ``(id, [lines])`` tuple per ficha section found.
    """
    fichas: list[tuple[str, list[str]]] = []
    current_id: str | None = None
    current_lines: list[str] = []

    for line in content.splitlines():
        # Detect ficha header: "### WOT-YYYY-NNNx ..." or "### WT-...", etc.
        if line.startswith("### ") and any(
            kw in line for kw in ("WOT-", "WT-", "WP-", "CTL-", "RDS-")
        ):
            # Save previous ficha
            if current_id is not None:
                fichas.append((current_id, current_lines))
            # Extract the ticket ID from the header line
            m = _require(_TICKET_ID_IN_TEXT_RE).search(line)
            current_id = m.group(1) if m else line.strip()
            current_lines = []
        elif current_id is not None:
            current_lines.append(line)

    # Don't forget the last ficha
    if current_id is not None:
        fichas.append((current_id, current_lines))

    return fichas


def _read_archive_terminal_states(path: Path) -> dict[str, str]:
    """Return {ticket_id: state} for every terminal row in the archive.

    Only returns rows with TERMINAL states (complement of LIVE_STATES).
    Uses the same cell-scan convention as ``_ticket_has_row``: the ID is the
    FIRST or SECOND cell across all known archive layouts.
    """
    if not path.exists():
        return {}
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        tid = _find_ticket_cell(cells)
        if tid is None:
            continue
        state = _find_state_cell(cells)
        if state is None:
            continue
        if state.lower() not in _DETAIL_LIVE_STATES:
            found[tid] = state
    return found


def _find_ticket_cell(cells: list[str]) -> str | None:
    """Return the ticket id at index 1 (Prioridad-led) or 0 (compact), or None."""
    for idx in (1, 0):
        if idx < len(cells) and _require(_TICKET_ROW_CELL_RE).match(cells[idx]):
            return cells[idx]
    return None


def _find_state_cell(cells: list[str]) -> str | None:
    """Return the state cell: index 4 for 8-col (Prioridad-led), index 1 for compact."""
    if len(cells) >= 8:
        return cells[4]
    if len(cells) >= 3:
        return cells[1]
    return None


def validate_detail_section_states(root: Path) -> list[str]:
    """Return detail-section stale-state WARNs (empty == clean).

    Checks that no ficha detail section declares a LIVE state for a ticket
    that has a TERMINAL row in the archive.

    Before: ``root`` is the project root (for backlog + archive paths).
    During: parses backlog.md fichas, cross-references archive terminal states.
    After: one WARN string per stale ficha state found.

    Severity: WARN only -- these are visible stale markers, not tree-breaking
    errors. The caller prints them but does not block the workflow.
    """
    bound, _prefix_err = ensure_bound(root)
    if not bound:
        return []  # already reported by other validate_* checks

    collab = root / ".agent" / "collaboration"
    backlog_path = collab / "backlog.md"
    if not backlog_path.exists():
        return []

    content = backlog_path.read_text(encoding="utf-8-sig")
    fichas = _extract_ficha_sections(content)

    archive_terminal = _read_archive_terminal_states(
        collab / "_archive" / "backlog_done.md"
    )

    errors: list[str] = []
    for tid, lines in fichas:
        for line in lines:
            stripped = line.strip()
            # Match "Estado: <state>" or "- **Estado:** <state>"
            state_match = None
            if stripped.startswith("Estado:"):
                state_match = stripped[len("Estado:") :].strip()
            elif stripped.startswith("- **Estado:**"):
                # Extract state after "- **Estado:** "
                remainder = stripped[len("- **Estado:**") :].strip()
                state_match = remainder.split()[0] if remainder else None

            if (
                state_match
                and state_match.lower() in _DETAIL_LIVE_STATES
                and tid in archive_terminal
            ):
                errors.append(
                    f"WARN: {tid}: ficha declares LIVE state "
                    f"'{state_match}' but ticket has a TERMINAL row "
                    f"in _archive/backlog_done.md (stale detail section)"
                )

    return errors


# WOT-2026-103c: barrera de coherencia entre el origen del hallazgo (peticion
# de usuario vs. hallazgo auto-generado) y el deliverable_type del ticket.
# Solo code/mixed exigen la confirmacion: son los unicos tipos que aterrizan
# codigo, y el incidente que origina este ticket fue precisamente un ticket
# de CODIGO abierto para un hallazgo de housekeeping de memoria.
_LANDING_REQUIRED_TYPES_FOR_ORIGIN = frozenset({"code", "mixed"})
_ORIGIN_CONFIRMED_RE = re.compile(r"origen[\s_-]?confirmado", re.IGNORECASE)


def validate_origin_confirmed(root: Path) -> list[str]:
    """Return WARN strings for code/mixed live rows whose ficha omits Origen-confirmado.

    WOT-2026-103c. ``check_backlog_contract`` already validates
    ``deliverable_type``'s presence and value (``_deliverable_type_errors``)
    but never whether the finding's ORIGIN (user request vs. an
    auto-generated finding) was confirmed before a code/mixed row landed --
    the gap that let a housekeeping/memory finding from the destino
    Crear_Texto_LLM get opened as a development ticket (CTL-2026-055a,
    retired after operator correction once noticed).

    Severity: WARN only, by the ficha's own declared trade-off -- a hard
    requirement adds friction to every new row, and without mechanical
    evidence of the chat confirmation itself a BLOCKING field would be an
    assisted norm dressed as a real barrier, not an actual one. A WARN
    nudges the operator without manufacturing false confidence.

    Before: ``root`` is the project root (backlog.md resolved from it).
    During: parses the live table for code/mixed rows, cross-references
        their ficha detail sections (if any) for an ``Origen-confirmado``
        marker. A row with NO ficha section is skipped -- a compressed row
        carries no detail section at all, not just a missing origin field,
        so there is nothing to check.
    After: one WARN string per code/mixed row whose ficha omits the marker.
    """
    bound, _prefix_err = ensure_bound(root)
    if not bound:
        return []  # already reported by other validate_* checks

    collab = root / ".agent" / "collaboration"
    backlog_path = collab / "backlog.md"
    if not backlog_path.exists():
        return []

    content = backlog_path.read_text(encoding="utf-8-sig")
    rows, table_error = _extract_active_table(content)
    if table_error:
        return []  # already reported by validate_backlog

    fichas = dict(_extract_ficha_sections(content))

    warnings: list[str] = []
    for row in rows:
        cells = [c.strip() for c in row.strip().strip("|").split("|")]
        if len(cells) != len(_TABLE_HEADER_COLS):
            continue  # already reported by validate_backlog
        ticket = cells[1]
        dtype_match = _DELIVERABLE_TYPE_RE.search(row)
        if (
            not dtype_match
            or dtype_match.group(1) not in _LANDING_REQUIRED_TYPES_FOR_ORIGIN
        ):
            continue
        lines = fichas.get(ticket)
        if lines is None:
            continue  # no detail section to check -- compressed row
        if not any(_ORIGIN_CONFIRMED_RE.search(line) for line in lines):
            warnings.append(
                f"WARN: {ticket}: deliverable_type={dtype_match.group(1)} row "
                f"has a ficha but it does not declare 'Origen-confirmado' "
                f"(usuario|hallazgo) -- confirm the finding's origin before "
                f"landing code (WOT-2026-103c)."
            )
    return warnings


# ---------------------------------------------------------------------------
# WOT-2026-073a: archive volume collapse detection.
#
# The guard validates the FORM of backlog rows but was BLIND to VOLUME: a
# collapsed archive (4372 -> 4 lines) passed silently with rc=0. This adds
# a WARNING (non-blocking) that compares the current archive line count
# against a git baseline and names the collapse when it exceeds a calibrated
# threshold.
#
# Metrica: numero de lineas (len(text.splitlines())). Unit of the incident
# (072c: 4372 -> 4 LINES), not row count or id count.
# ---------------------------------------------------------------------------

# Threshold for collapse detection: actual < baseline * (1 - threshold).
# Calibrated against 60 commits of real archive history: max |delta| = 55
# lines (~1.2% on ~4600). Threshold 0.10 (~8x observed max) flags only
# genuine collapse, not normal fluctuation (archive legitimately fluctuates
# +-50 lines per commit).
_ARCHIVE_VOLUME_COLLAPSE_THRESHOLD = 0.10


def _git_show_ref(ref: str, relpath: str, cwd: Path) -> str | None:
    """Run `git show <ref>:<relpath>` read-only, returning content or None."""
    try:
        proc = subprocess.run(
            ["git", "show", f"{ref}:{relpath}"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------------------
# WOT-2026-090r: detect lost backlog rows between a base revision and HEAD.
#
# A row that disappears from BOTH surfaces (backlog.md + _archive/backlog_done.md)
# is irreversible state loss -- the queue no longer lists it and the archive
# no longer holds it. This guard compares the CENSUS OF ROW IDs (Prioridad-led
# rows, using _ticket_row_ids) between a base revision and the working tree.
#
# Base revision defaults to merge-base(origin/main, HEAD) so that history
# already in origin/main is NOT re-audited (only the non-pushed delta is
# checked). If the merge-base cannot be resolved -> SKIP (return [], never
# fabricate a failure).
#
# FAIL, not WARN: state loss is irreversible. rc=1 (blocking).
# ---------------------------------------------------------------------------


def _resolve_merge_base(base_ref: str, head_ref: str, cwd: Path) -> str | None:
    """Resolve `merge-base <base_ref> <head_ref>` read-only, returning SHA or None."""
    try:
        proc = subprocess.run(
            ["git", "merge-base", base_ref, head_ref],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        return None


def _resolve_parent(head_ref: str, cwd: Path) -> str | None:
    """Resolve the first parent of head_ref read-only, returning SHA or None."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", f"{head_ref}^"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        return None


def _get_head_ids_from_git(root: Path, base_ref: str) -> tuple[set[str], int, int]:
    """Get row IDs from backlog + archive at a git revision via _git_show_ref.

    Returns (ids_set, backlog_lines, archive_lines) for the receipt denominator.
    """
    backlog_lines = 0
    archive_lines = 0
    ids: set[str] = set()

    # Read backlog at base revision.
    backlog_text = _git_show_ref(base_ref, ".agent/collaboration/backlog.md", root)
    if backlog_text is not None:
        backlog_lines = len(backlog_text.splitlines())
        for line in backlog_text.splitlines():
            tid = _row_ticket_id(line.strip())
            if tid:
                ids.add(tid)

    # Read archive at base revision.
    archive_text = _git_show_ref(
        base_ref, ".agent/collaboration/_archive/backlog_done.md", root
    )
    if archive_text is not None:
        archive_lines = len(archive_text.splitlines())
        for line in archive_text.splitlines():
            tid = _row_ticket_id(line.strip())
            if tid:
                ids.add(tid)

    return ids, backlog_lines, archive_lines


def _get_head_ids_from_disk(root: Path) -> tuple[set[str], int, int]:
    """Get row IDs from backlog + archive on disk (current working tree).

    Returns (ids_set, backlog_lines, archive_lines) for the receipt denominator.
    """
    collab = root / ".agent" / "collaboration"
    backlog = collab / "backlog.md"
    archive = collab / "_archive" / "backlog_done.md"

    backlog_lines = 0
    archive_lines = 0
    ids: set[str] = set()

    if backlog.exists():
        text = backlog.read_text(encoding="utf-8-sig")
        backlog_lines = len(text.splitlines())
        for line in text.splitlines():
            tid = _row_ticket_id(line.strip())
            if tid:
                ids.add(tid)

    if archive.exists():
        text = archive.read_text(encoding="utf-8-sig")
        archive_lines = len(text.splitlines())
        for line in text.splitlines():
            tid = _row_ticket_id(line.strip())
            if tid:
                ids.add(tid)

    return ids, backlog_lines, archive_lines


def validate_lost_ids(root: Path, base_ref: str | None = None) -> list[str]:
    """Return violations for ticket IDs lost between baselines and HEAD.

    Compares the census of row IDs (Prioridad-led, using _ticket_row_ids) of the
    UNION of backlog.md + _archive/backlog_done.md between the merge-base and
    first parent revisions and the working tree HEAD. Any ID present at either
    baseline but absent from BOTH surfaces at HEAD is a violation.

    If base_ref is None, resolve it as merge-base(origin/main, HEAD).
    Independently resolve the first parent of HEAD. If either revision cannot
    be resolved, only that comparison is skipped; if neither can be resolved,
    return [] without fabricating a failure.

    FAIL, not WARN: state loss is irreversible (WOT-2026-090r).
    """
    base_ids: set[str] = set()
    base_bl = base_ar = 0
    base_resolved = base_ref is not None
    if base_ref is None:
        base_ref = _resolve_merge_base("origin/main", "HEAD", root)
        base_resolved = base_ref is not None
    if base_resolved:
        base_ids, base_bl, base_ar = _get_head_ids_from_git(root, base_ref)

    parent_ref = _resolve_parent("HEAD", root)
    parent_ids: set[str] = set()
    parent_bl = parent_ar = 0
    if parent_ref is not None:
        parent_ids, parent_bl, parent_ar = _get_head_ids_from_git(root, parent_ref)

    # Get IDs from current working tree.
    head_ids, head_bl, head_ar = _get_head_ids_from_disk(root)

    lost_from_base = base_ids - head_ids if base_resolved else set()
    lost_from_parent = parent_ids - head_ids if parent_ref is not None else set()
    all_lost = sorted(lost_from_base | lost_from_parent)

    # Publish denominator for transparency (prevents the "comodo census" trap).
    print(
        f"[backlog-contract] lost-id census (WOT-2026-090r): "
        f"base={base_ref[:12] if base_resolved else 'SKIP'} "
        f"backlog={base_bl} archive={base_ar} ids={len(base_ids)} | "
        f"padre={parent_ref[:12] if parent_ref else 'SKIP'} "
        f"backlog={parent_bl} archive={parent_ar} ids={len(parent_ids)} | "
        f"head=backlog={head_bl} archive={head_ar} ids={len(head_ids)}"
    )

    if not all_lost:
        return []

    violations = []
    for tid in all_lost:
        origins = []
        if tid in lost_from_base:
            origins.append(f"base={base_ref[:12]}")
        if tid in lost_from_parent:
            origins.append(f"padre={parent_ref[:12]}")
        violations.append(
            f"[backlog-contract] id PERDIDO: {tid} presente en "
            f"{' y '.join(origins)} y ausente de AMBAS superficies en HEAD "
            f"(WOT-2026-090r)"
        )
    return violations


class _AbsorptionRow(NamedTuple):
    """Normalized row data used by the absorption contract."""

    ticket: str
    state: str
    priority: str | None
    trace: str
    text: str


def _absorption_row(line: str) -> _AbsorptionRow | None:
    """Parse one live or archived row for the absorption contract.

    Before: ``line`` is a markdown row from a backlog surface.
    During: split the cells and recognize the full or compact layout.
    After: return a normalized row with its complete source text, or ``None``.
    """
    stripped = line.strip()
    if not stripped.startswith("| "):
        return None
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    if cells and _require(_TICKET_ROW_CELL_RE).match(cells[0]):
        if len(cells) <= 4:
            trace = cells[2] if len(cells) >= 3 else ""
            return _AbsorptionRow(cells[0], cells[1].casefold(), None, trace, stripped)
        return _AbsorptionRow(cells[0], "", None, "", stripped)
    ticket = _row_ticket_id(stripped)
    if ticket:
        if len(cells) >= 8:
            return _AbsorptionRow(
                ticket,
                _archive_row_state(cells),
                cells[0],
                _archive_row_reactivation(cells),
                stripped,
            )
        return _AbsorptionRow(ticket, "", cells[0], "", stripped)
    return None


def _absorption_rows(text: str, live_only: bool = False) -> list[_AbsorptionRow]:
    """Return recognized rows, optionally limiting them to complete live rows."""
    rows = []
    for line in text.splitlines():
        row = _absorption_row(line)
        if row is not None and (not live_only or row.priority is not None):
            rows.append(row)
    return rows


def _absorption_priority(value: str | None) -> int | None:
    """Map a readable priority to its ordering, or return ``None``."""
    return {"alta": 3, "media": 2, "baja": 1}.get((value or "").casefold())


def _absorption_normalize(value: str) -> str:
    """Normalize a condition for whitespace-insensitive comparison."""
    return "".join(value.casefold().split())


def validate_absorptions(root: Path) -> tuple[list[str], list[str]]:  # noqa: C901
    """Validate priority and Reactivation preservation for new absorptions.

    Before: root is the destino root and ticket patterns may be unbound.
    During: compare newly absorbed archive rows with the merge-base backlog and
        archive, checking the absorbent's priority and copied condition.
    After: return violations and warnings; unavailable baselines skip safely.
    """
    bound, error = ensure_bound(root)
    if not bound:
        return [
            f"[fail-closed] ticket_prefix no resoluble para {root}: {error} "
            f"(WOT-2026-587a)"
        ], []

    collab = root / ".agent" / "collaboration"
    archive = collab / "_archive" / "backlog_done.md"
    if not archive.exists():
        return [], []

    base_ref = _resolve_merge_base("origin/main", "HEAD", root)
    base_archive = (
        _git_show_ref(base_ref, ".agent/collaboration/_archive/backlog_done.md", root)
        if base_ref
        else None
    )
    base_backlog = (
        _git_show_ref(base_ref, ".agent/collaboration/backlog.md", root)
        if base_ref
        else None
    )
    if base_ref is None:
        return [], [
            "[backlog-contract] SKIP absorciones (WOT-2026-587a): "
            "no se pudo resolver merge-base(origin/main, HEAD)"
        ]
    missing = []
    if base_backlog is None:
        missing.append("backlog.md")
    if base_archive is None:
        missing.append("_archive/backlog_done.md")
    if missing:
        return [], [
            "[backlog-contract] SKIP absorciones (WOT-2026-587a): "
            f"falta(n) {', '.join(missing)} en la base"
        ]

    archive_text = archive.read_text(encoding="utf-8-sig")
    backlog_path = collab / "backlog.md"
    backlog_text = (
        backlog_path.read_text(encoding="utf-8-sig") if backlog_path.exists() else ""
    )

    today_archive = _absorption_rows(archive_text)
    base_archive_rows = _absorption_rows(base_archive)
    base_backlog_rows = _absorption_rows(base_backlog, live_only=True)
    today_live = _absorption_rows(backlog_text, live_only=True)
    today_absorbed = {row.ticket for row in today_archive if row.state == "absorbed"}
    base_absorbed = {row.ticket for row in base_archive_rows if row.state == "absorbed"}
    new_ids = sorted(today_absorbed - base_absorbed)
    print(
        f"[backlog-contract] absorciones (WOT-2026-587a): "
        f"base={base_ref[:12]} en_base={len(base_absorbed)} "
        f"hoy={len(today_absorbed)} nuevas={len(new_ids)}"
    )

    archive_by_id: dict[str, list[_AbsorptionRow]] = {}
    for row in today_archive:
        archive_by_id.setdefault(row.ticket, []).append(row)
    live_by_id: dict[str, list[_AbsorptionRow]] = {}
    for row in today_live:
        live_by_id.setdefault(row.ticket, []).append(row)

    violations: list[str] = []
    warnings: list[str] = []
    for absorbed_id in new_ids:
        absorbed_rows = [
            row for row in archive_by_id[absorbed_id] if row.state == "absorbed"
        ]
        absorbent = None
        for row in absorbed_rows:
            for match in _require(_DEPENDS_ON_ID_RE).finditer(row.trace):
                if match.group(0) != absorbed_id:
                    absorbent = match.group(0)
                    break
            if absorbent is not None:
                break

        absorbent_rows = live_by_id.get(absorbent, []) if absorbent is not None else []
        if absorbent is not None and not absorbent_rows:
            absorbent_rows = [row for row in today_archive if row.ticket == absorbent]
        if absorbent is None or not absorbent_rows:
            if absorbent is None:
                detail = "su Reactivation/Nota no nombra otra ficha"
            else:
                detail = (
                    f"la ficha {absorbent} no tiene fila ni en la cola ni en el archivo"
                )
            violations.append(
                f"[backlog-contract] ABSORPTION_LOST_TRACE: {absorbed_id}; {detail}; "
                "escribir en Reactivation el id de la absorbente "
                "(WOT-2026-587a)"
            )
            continue

        absorbed_live = [row for row in base_backlog_rows if row.ticket == absorbed_id]
        absorbed_source = absorbed_live or [
            row for row in today_archive if row.ticket == absorbed_id
        ]
        absorbed_priority = next(
            (
                row.priority
                for row in absorbed_source
                if _absorption_priority(row.priority) is not None
            ),
            None,
        )
        absorbent_priority = next(
            (
                row.priority
                for row in absorbent_rows
                if _absorption_priority(row.priority) is not None
            ),
            None,
        )
        absorbed_rank = _absorption_priority(absorbed_priority)
        absorbent_rank = _absorption_priority(absorbent_priority)
        if absorbed_rank is None or absorbent_rank is None:
            unreadable = []
            if absorbed_rank is None:
                unreadable.append(absorbed_id)
            if absorbent_rank is None:
                unreadable.append(absorbent)
            warnings.append(
                "[backlog-contract] WARN absorcion (WOT-2026-587a): "
                f"{absorbed_id} y {absorbent}; prioridad ilegible en "
                f"{' y '.join(unreadable)} (WOT-2026-587a)"
            )
        elif absorbent_rank < absorbed_rank:
            violations.append(
                f"[backlog-contract] ABSORPTION_PRIORITY_DEGRADES: {absorbed_id} "
                f"absorbente {absorbent}; prioridades {absorbed_priority} -> "
                f"{absorbent_priority}; subir la prioridad de la absorbente "
                f"(WOT-2026-587a)"
            )

        if absorbed_live:
            condition = absorbed_live[0].trace
            if (
                condition
                and condition != "-"
                and condition.casefold() not in _VAGUE_REACTIVATION
            ):
                needle = _absorption_normalize(condition)
                if not any(
                    needle in _absorption_normalize(row.text) for row in absorbent_rows
                ):
                    violations.append(
                        f"[backlog-contract] ABSORPTION_REACTIVATION_LOST: {absorbed_id} "
                        f"absorbente {absorbent}; condicion perdida: {condition}; "
                        "copiarla en la fila de la absorbente "
                        f"(WOT-2026-587a)"
                    )
    return violations, warnings


def validate_archive_volume(root: Path) -> list[str]:
    """Return volume collapse WARNs (empty == clean or skip).

    Compares the current archive line count against a git baseline at HEAD.
    Emits a nominal WARNING when the
    current volume drops below the baseline by more than
    ``_ARCHIVE_VOLUME_COLLAPSE_THRESHOLD``, NEVER an ERROR (rc unchanged).

    Before: ``root`` is the destino root; the archive may or may not exist.
    During: reads archive file, runs read-only ``git show`` against the same
        destination's git repo to get the baseline line count.
    After: one WARN string per detected collapse (never more than one), or an
        empty list if the archive is intact, absent, or git baseline is
        unavailable (named SKIP, never a fabricated failure).
    """
    archive = root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    if not archive.exists():
        return []  # SKIP: archive absent, no volume to check

    # Read actual line count from working tree.
    try:
        actual_text = archive.read_text(encoding="utf-8-sig")
    except OSError:
        return []  # SKIP: unreadable, never fabricate a failure

    actual = len(actual_text.splitlines())

    # Resolve git baseline against the destination's git repo.
    relpath = ".agent/collaboration/_archive/backlog_done.md"
    baseline_text = _git_show_ref("HEAD", relpath, root)
    if baseline_text is None:
        return []  # SKIP: git baseline unavailable, never fabricate a failure

    baseline = len(baseline_text.splitlines())

    # Collapse detected: actual is significantly below baseline.
    if baseline > 0 and actual < baseline * (1 - _ARCHIVE_VOLUME_COLLAPSE_THRESHOLD):
        pct = round((1 - actual / baseline) * 100, 1) if baseline > 0 else 0
        return [
            f"[backlog-contract] WARN volumen archive: "
            f"HEAD={baseline} -> actual={actual} (-{pct}%), "
            f"colapso > {_ARCHIVE_VOLUME_COLLAPSE_THRESHOLD * 100:.0f}% "
            f"(WOT-2026-073a)"
        ]

    return []


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser(
        description="Fail-closed gate for the live backlog contract (WOT-2026-012b)."
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="repo_destino root (or set AGENT_PROJECT_ROOT). No cwd fallback.",
    )
    args = parser.parse_args(argv)

    root, root_error = resolve_destino_root(args.project_root)
    if root_error:
        print(f"[backlog-contract] {root_error}", file=sys.stderr)
        return 2

    # WOT-2026-068k: resolucion FRESCA del ticket_prefix del destino auditado
    # (el gate nunca hereda un enlace stale de otro destino). Sin link que lo
    # declare -> ERROR explicito + exit 2 (clase topologia/argumento), nunca
    # escanear con la lista cableada ni inventar un prefijo por defecto.
    bound, prefix_err = resolve_and_bind(root)
    if not bound:
        print(f"[backlog-contract] ERROR: {prefix_err}", file=sys.stderr)
        return 2

    backlog = root / ".agent" / "collaboration" / "backlog.md"
    violations = validate_backlog(backlog)
    try:
        backlog_content = backlog.read_text(encoding="utf-8-sig")
        backlog_rows, _table_error = _extract_active_table(backlog_content)
    except (OSError, UnicodeDecodeError):
        backlog_rows = []
    for warning in validate_legacy_format(backlog_rows):
        print(warning, file=sys.stderr)
    # WOT-2026-023o: also audit the bus projection (STATE.md ACTIVE_TICKET).
    violations = violations + validate_active_ticket_state(root)
    # WOT-2026-027i: duplicate ids across / within the scheduling surfaces.
    violations = violations + validate_live_archive_integrity(root)
    # WOT-2026-026z: arity of NEW Prioridad-led rows in the archive.
    violations = violations + validate_archive_row_arity(root)
    # WOT-2026-026t: archived rows must not keep a non-terminal (live) state.
    violations = violations + validate_archive_states(root)
    # WOT-2026-053d: terminal rows must have landing evidence.
    violations = violations + validate_archive_landing_evidence(root)
    # WOT-2026-054u: distilled prose in censused rows must be preserved.
    violations = violations + validate_archive_prose_preservation(root)
    # WOT-2026-059s: same obligation keeps biting after an id is RETIRED
    # from the shrinking baseline (054u stops looking the instant it leaves).
    violations = violations + validate_archive_retired_prose_preservation(root)
    # WOT-2026-049c: una fila VIVA no puede depender de un ticket ya cerrado.
    violations = violations + validate_live_dependencies(root)
    # WOT-2026-059p: detail-section stale states after closure transfer (WARN).
    detail_warnings = validate_detail_section_states(root)
    for w in detail_warnings:
        print(w, file=sys.stderr)
    # WOT-2026-103c: code/mixed row lacking Origen-confirmado in its ficha (WARN).
    origin_warnings = validate_origin_confirmed(root)
    for w in origin_warnings:
        print(w, file=sys.stderr)
    # WOT-2026-073a: archive volume collapse detection (WARN, non-blocking).
    archive_volume_warnings = validate_archive_volume(root)
    for w in archive_volume_warnings:
        print(w, file=sys.stderr)
    # WOT-2026-090r: detect lost backlog rows between base revision and HEAD.
    lost_id_violations = validate_lost_ids(root)
    violations = violations + lost_id_violations
    # WOT-2026-587a: absorptions preserve the absorbent priority and condition.
    absorption_violations, absorption_warnings = validate_absorptions(root)
    violations = violations + absorption_violations
    for warning in absorption_warnings:
        print(warning, file=sys.stderr)

    # WOT-2026-052a: the gate must not be silent about rows its own universe
    # excludes. Every Prioridad-led row whose Ticket cell fails the id pattern
    # (DEC-WOT-*, WOT-2026-STATE-RECON-*) is invisible to EVERY validate_*
    # check above -- their status, arity, live/archive duplication and
    # dependencies are never audited, yet the gate's `exit 0` says "validated".
    # This receipt declares the real coverage; M>0 is a WARN, never an ERROR
    # (the live rows are legitimate pending work: blocking would break the tree).
    collab_dir = root / ".agent" / "collaboration"
    validadas_live, saltadas_live = _partition_prioridad_rows(collab_dir / "backlog.md")
    validadas_arch, saltadas_arch = _partition_prioridad_rows(
        collab_dir / "_archive" / "backlog_done.md"
    )
    validadas = len(validadas_live) + len(validadas_arch)
    saltadas = len(saltadas_live) + len(saltadas_arch)
    # WOT-2026-058w: el denominador se CUALIFICA. Sin cualificar, el sustantivo
    # "universo" invita a leer N+M como el total del fichero, cuando en realidad
    # (i) suma DOS superficies -- cola viva + archive -- y (ii) excluye las filas
    # de closure-log COMPACTAS del archive. Esa exclusion es DELIBERADA
    # (_row_ticket_id, WOT-2026-027i: un ticket aparece legitimamente en un
    # closure-log Y en un snapshot archivado, y contarlo dos veces daria falso
    # positivo), pero hasta ahora era INVISIBLE. INVARIANTE: ninguna fila con id
    # de ticket cae fuera del denominador en silencio -- o entra en validadas, o
    # en saltadas, o su clase queda NOMBRADA aqui como excluida por diseno.
    compact_arch = _compact_closure_log_cells(
        collab_dir / "_archive" / "backlog_done.md"
    )
    print(
        f"[backlog-contract] universo Prioridad-led "
        f"(cola viva + archive): validadas={validadas} saltadas={saltadas} "
        f"[viva {len(validadas_live)}/{len(saltadas_live)}, "
        f"archive {len(validadas_arch)}/{len(saltadas_arch)}]"
    )
    print(
        f"[backlog-contract] fuera del denominador POR DISENO: "
        f"{len(compact_arch)} fila(s) de closure-log compacto del archive "
        f"(id en celda 1, layout '| Ticket | Estado | Nota |'); excluidas desde "
        f"WOT-2026-027i para no doble-contar un ticket que aparece a la vez en "
        f"un closure-log y en un snapshot archivado."
    )
    # WOT-2026-054h: publica el censo de filas con aridad comprobable.
    deliverable_type_checked = sum(
        len(row.strip().strip("|").split("|")) == len(_TABLE_HEADER_COLS)
        for row in backlog_rows
    )
    print(
        f"[backlog-contract] deliverable_type: comprobadas={deliverable_type_checked} "
        f"sin_comprobar={len(backlog_rows) - deliverable_type_checked}"
    )
    # WOT-2026-068m: la red anti-fragmentacion (027t) publica SU denominador,
    # siempre (un recibo que solo aparece cuando hay daño vuelve a ser silencio:
    # "N=0, M=0" certifica que la red MIRÓ). La violacion OUTSIDE solo nombra las
    # filas que el patron enlazado RECONOCE; una fila Prioridad-led fuera de la
    # tabla con id no canonico no es violacion y no aparece localizada en ninguna
    # otra parte. (N, M) deja la clase ciega N-M visible sin tocar rc.
    try:
        backlog_content = backlog.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        backlog_content = None
    if backlog_content is not None:
        denominator = _outside_table_denominator(backlog_content)
        if denominator is not None:
            outside_n, outside_m = denominator
            print(
                f"[backlog-contract] red 027t: filas fuera de la tabla: "
                f"{outside_n}, auditables: {outside_m}"
            )
    if saltadas:
        for cell in sorted(set(saltadas_live + saltadas_arch)):
            print(
                f"[backlog-contract] WARN: fila Prioridad-led con Ticket cell "
                f"'{cell}' no auditable (id no canonico). Validadas no la ve: "
                f"ni estado, ni aridad, ni duplicado, ni dependencias.",
            )
    if violations:
        print(
            f"[backlog-contract] {len(violations)} violation(s) in {backlog}:",
            file=sys.stderr,
        )
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1

    print(f"[backlog-contract] OK: live queue contract holds in {backlog}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
