#!/usr/bin/env python3
"""Guard: every commit the backlog gives as CLOSED actually landed in origin/main.

WOT-2026-021o. Motivated by CTL-2026-012i (2026-07-10): commit 6cee757 was marked
published in the backlog but lived only in a detached HEAD, never pushed -- it was
almost lost when the primary checkout was synced. This guard audits, for every
``commit:<sha>`` the backlog records in the ``completed`` rows of
``_archive/backlog_done.md``, whether that work reached ``origin/main`` -- by THREE
detection layers, exact to lax:

    CAPA 1  <sha> is an ancestor of origin/main            -> OK (direct).
    CAPA 2  git patch-id --stable of <sha> is among the    -> OK (catches REBASE:
            patch-ids reachable from origin/main               a rebase changes the
                                                               SHA, keeps the patch).
    CAPA 3  the ticket-ID appears in the subject of a      -> OK_BY_SUBJECT (the
            commit reachable from origin/main (anchored,       weakest -- landing by
            EXACT ID match, Revert excluded)                   CONVENTION, catches
                                                               SQUASH / cherry-pick).

Verdict if NO layer hits:
    - <sha> has NO git object at all               -> WARN (obsolete cite / typo, or
                                                       a history-rewrite that dropped
                                                       the ID convention). Never ERROR
                                                       -- fail-closed would block
                                                       every pre-republication ticket.
    - <sha> HAS an object, is REACHABLE from the   -> PENDING_GROUPED_PUSH (WOT-2026-022x)
      current local branch, but is not in                the close is committed and on the
      origin/main                                        branch; it simply has not been
                                                         pushed YET. The code-only policy
                                                         is a GROUPED push at the end of
                                                         the session, so this is the NORMAL
                                                         state between commit and push --
                                                         not a lost close. Not an ERROR.
    - <sha> HAS an object but is NOT reachable     -> ERROR fail-closed (lost close): the
      from the local branch either                       object survives only in the reflog
                                                         / an orphan (a reset or rebase
                                                         dropped it). THIS is the case the
                                                         guard exists to catch, and the one
                                                         distinction that must never be
                                                         relaxed into a WARN.

WOT-2026-022x: before this distinction, ANY object that had not landed was ERROR, so
every row archived between its commit and the grouped push reported a false LOST CLOSE
(audit_pipeline_codeonly.md treats that ERROR as blocking APROBADO -> every code-only
chain was formally blocked in its pre-push window). Fixing it by pushing early to make
the guard green would have inverted the very policy WOT-2026-022u installed. The fix is
SEMANTIC, and it must NOT become fail-open: an object unreachable from the branch is
still ERROR.

PREMISA REFUTADA, declarada explicitamente (022x): el prompt de arranque de la cadena
pedia "SHA inexistente -> ERROR". Se implemento WARN, que es el contrato PREEXISTENTE
de 021o y el correcto. Razon, verificada contra datos vivos: el repo sufrio un
history-rewrite legitimo (filter-repo, 020u) que dejo SHAs archivados sin objeto pero
cuyo ticket SI aterrizo bajo un SHA nuevo -- hoy son 7 filas OK_BY_SUBJECT. Poner en
ERROR el caso "sin objeto" convertiria en fallo el trabajo legitimamente republicado y
bloquearia el guard entero. El discriminante que importa NO es "existe el objeto" sino
"es alcanzable desde la rama": un SHA sin objeto no puede ser un cierre perdido porque
no hay nada que perder; un objeto huerfano SI. El delta con el arranque es deliberado y
se registra aqui para que no pase en silencio (CEM: un cambio de contrato no declarado
es indistinguible de un descuido).

Why the anchoring/exclusion matters (each VERIFIED against live git 2026-07-10):
    - CAPA 3 is anchored to origin/main, NEVER ``--all``: ``--all`` would count a
      commit that lives only on a local branch (e.g. ctl-012i-wip) as landed = false
      OK. The whole point is to catch exactly that.
    - EXACT ID match (``\\bID\\b``, not substring): a longer id (021c2, 021ci) must
      not satisfy a 021c audit (the WOT-2026-021l lesson).
    - Revert excluded: a ``Revert "...<ID>..."`` mentions the ID but UNDOES the work.
    - CAPA 2 never admits an empty patch-id into the set: a blank/absent patch-id
      would false-OK any commit whose own patch-id is empty. (``git log -p`` already
      emits no diff -- hence no patch-id line -- for a merge, so ``--no-merges`` is a
      clarity/perf trim, not the empty-guard; the empty-guard is the parse filter.)

Topology (mirrors backlog_reconcile.py): the guard lives in ``<motor>/scripts`` but
audits the backlog of the DESTINO/workspace, resolved via ``--project-root`` verbatim
or the workspace's ``motor_destination_link.json``. Each pair is routed per origin
(WOT-2026-054e/062d:the DESTINO root and ``--git-repo`` (default:the motor root;
neither assumed to be any particular worktree)are the two candidate homes, motor
first,and the audit runs against whichever one holds the commit object.

The archive reader accepts clean ``commit:sha1+sha2`` cells exactly as before. In
cells containing prose it additionally extracts bounded hexadecimal sequences of
7--40 characters that contain a digit; when no such sequence exists, the old
``+`` splitting fallback is retained so the row still produces its WARN. The
``--only-ids`` mode filters the logical archive rows before counting or auditing,
disables subject/trailer certification, and returns exit 4 for a lost object,
exit 5 for an unproven requested ticket, and exit 6 for malformed evidence. A
pending grouped push is reported but is not a failure.

Exit codes:
    0 = all audited SHAs OK / OK_BY_SUBJECT / PENDING_GROUPED_PUSH / WARN (no lost
        close) AND the denominator is clean (skipped_required == 0).
    1 = collector self-failure (backlog unparseable, git missing, etc.).
    2 = argument / topology error (bad --motor-root / --git-repo).
    3 = degraded topology (backlog link unresolved).
    4 = VERDICT: at least one SHA is ERROR (a recorded close did not land).
    5 = DENOMINATOR: at least one REQUIRED row (terminal + code/mixed) carries NO
        commit evidence -- skipped_required > 0 (WOT-2026-024c), or a requested
        ticket has no positive landing proof. ERROR=0 is only a legitimate exit 0
        when the guard actually audited its whole denominator; a row it silently
        skipped is exposed here, never invented into evidence.
    6 = MALFORMED_EVIDENCE: a row carries commit evidence but no terminal state.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path


# WOT-2026-062d: the CLI loads under TWO sys.path shapes (test: 'scripts' package;
# production: file-by-path with scripts/ at sys.path[0]); a single import shape
# breaks one of them. Dual fallback, the same shape prepush_check.py:1915-1919 uses
# with this same CLI.
try:
    from scripts.landed_commit_surface import _pair_home_root
except ImportError:
    from landed_commit_surface import _pair_home_root  # type: ignore[no-redef]

# WOT-2026-068k: resolvedor canonico del ticket_prefix (mismo dual-shape).
try:
    from scripts.prefix_resolver import resolve_ticket_alternation
except ImportError:
    from prefix_resolver import resolve_ticket_alternation  # type: ignore[no-redef]

# WOT-2026-152b-1: the link is read through the BOM-tolerant helper that
# prefix_resolver loads by path. If the ``_read_link`` name cannot be imported
# (absent, renamed or raising on access) the link counts as unreadable
# (fail-closed), never a traceback and never a pass.
# Limit L: ``resolve_ticket_alternation`` is imported from prefix_resolver above,
# unguarded (pre-existing, unchanged); if prefix_resolver fails while it
# initialises, that earlier import still raises before this block runs.
try:
    try:
        from scripts.prefix_resolver import _read_link
    except ImportError:
        from prefix_resolver import _read_link  # type: ignore[no-redef]
except Exception as _import_exc:  # fail-closed: nothing may escape
    _READ_LINK_IMPORT_FAILURE = f"import: {_import_exc}"

    def _read_link(link_path: Path) -> tuple[dict | None, str | None]:
        return None, _READ_LINK_IMPORT_FAILURE


SCHEMA_VERSION = "backlog-commits-landed-guard/v1"

# Exit codes (0/1/2/3 mirror backlog_reconcile.py; 4 is the dedicated verdict-ERROR).
EXIT_OK = 0
EXIT_SELF_FAIL = 1
EXIT_ARG = 2
EXIT_DEGRADED = 3
EXIT_VERDICT_ERROR = 4
# WOT-2026-024c DoD-2: a required row with no commit evidence was silently skipped.
# ERROR=0 is not enough for exit 0 -- the denominator must be clean too.
EXIT_SKIPPED_REQUIRED = 5
# WOT-2026-043t: a row carries commit evidence but no terminal state, so it is
# invisible to the census. Same family as EXIT_SKIPPED_REQUIRED (evidence the guard
# cannot see), distinct code so the caller can tell the two shapes apart.
#
# WIRED (WOT-2026-043t, second half): the detector is no longer CLI-only. It was
# a NORM while ``census_archived`` was called by this file's CLI alone -- a path
# nothing runs by itself. ``prepush_check.run_landed_evidence_shape_check`` now
# calls the census on the closeout path and BLOCKS on a malformed row; the
# mutation is pinned by ``tests/test_prepush_landed_evidence_shape.py``, which
# also asserts the call-site itself is registered (a check nobody invokes is a
# norm, not a barrier). The older static-import wiring recorded in
# ``guard_wiring_policy.yaml`` reaches ``audit``/``parse_archived_commits`` via
# agent_controller and remains unchanged; this is a SECOND, distinct call-site.
EXIT_MALFORMED_EVIDENCE = 6

# Verdicts (per-SHA).
OK = "OK"
OK_BY_SUBJECT = "OK_BY_SUBJECT"
# Committed and on the local branch, but not yet pushed (grouped-push policy, 022u).
# Non-blocking: it is the expected state between a ticket's commit and the session's
# grouped push. NOT a lost close.
PENDING_GROUPED_PUSH = "PENDING_GROUPED_PUSH"
ERROR = "ERROR"
WARN = "WARN"

# Only closed rows carrying a commit token are auditED, but the DENOMINATOR (which
# rows OUGHT to carry one) keys on the full set of terminal states, not just
# "completed". WOT-2026-024c: anchoring requiredness to == "completed" alone is
# FAIL-OPEN -- a `done`/`completed-partial` row of type code/mixed without a commit
# cell would be invisible. The set is FIXED (a frozenset membership check), NOT a
# state-machine parser: the whole fix is this closed enumeration.
_COMPLETED_STATE = "completed"
_TERMINAL_STATES = frozenset(
    {
        "completed",
        "done",
        "completed-partial",
        "completed-via-010n",
        # WOT-2026-070g: `absorbed` es terminal en el vocabulario CANONICO
        # (`check_backlog_contract.py:1164`, y el contrato de cierre 8.ter lo
        # lista junto a completed/done/closed/superseded). Faltaba aqui, asi que
        # una fila correctamente archivada -- estado en su celda, SHA en la suya --
        # se contaba como `malformed_evidence` y BLOQUEABA el cierre. Medido
        # 2026-09-19 sobre WOT-2026-020p; el archive real tiene 12 filas
        # `absorbed`. Dos guards que leen la MISMA superficie no pueden discrepar
        # sobre que es un estado terminal.
        "absorbed",
        # WOT-2026-059v: `closed`, `superseded`, `blocked-final`, `not-pursued`
        # completan el set con `ARCHIVE_TERMINAL_STATES` (check_backlog_contract.py:1286).
        # DIVERGENCIA DECLARADA EN AMBAS DIRECCIONES: `completed-partial` y
        # `completed-via-010n` estan en landed pero NO en la lista blanca
        # de check_backlog_contract.py (origen propio de landed, no un estado
        # de la autoridad deliberada). Ninguno de los dos se retira de landed
        # porque ya son parte del vocabulario operativo del guard y su presencia
        # no rompe ningun cierre ni genera falso verde -- son el termino
        # intermedio donde el guard opera sobre una enumeracion fija cerrada,
        # no sobre un parser de estado. La lista blanca (contract) es el
        # vocabulario canonico del cierre; landed lo adopta completo (DoD-a)
        # y documenta aqui la asimetria: un estado de la lista blanca que no
        # pertenece a landed seria un fallo de precision (falso positivo), pero
        # un estado propio de landed que falta de la lista blanca no es
        # incorrecto: landed tiene un vocabulario mas amplio.
        "closed",
        "superseded",
        "blocked-final",
        "not-pursued",
    }
)
# Evidence cell: singular `commit:` OR plural `commits:`. WOT-2026-024c P3: a
# `commits:sha1+sha2` cell fails `.startswith("commit:")` (position 6 is 's', not
# ':'), so the plural rows -- SHAs VALID -- were silently skipped. Both prefixes are
# recognized here; the SHA-group split on `+` is unchanged.
_COMMIT_PREFIX = "commit:"
_COMMITS_PREFIX = "commits:"
_COMMIT_CELL_PREFIXES = (_COMMIT_PREFIX, _COMMITS_PREFIX)
# Ticket-ID shape: WOT-2026-021o / WT-2026-250c / WP-2026-... (prefix-YYYY-suffix).
# WOT-2026-068k: el shape se construye desde el ticket_prefix del destino
# (link + triada legacy), nunca con la lista cableada WOT|WP|WT|CTL -- en un
# destino RDS sus propias filas no se extraian del archive (census/audit
# ciegos). Se compila en `bind_ticket_prefix`; `main()` lo enlaza desde el link
# y FALLA EXPLICITO (EXIT_DEGRADED) si el link no declara ticket_prefix. El
# camino LIBRARY (parse_archived_commits / census_archived sin main) lo enlaza
# perezosamente desde AGENT_PROJECT_ROOT (lo exporta agent_controller) o lanza
# RuntimeError -- nunca escanea con politica inventada.
_TICKET_ID_RE: re.Pattern[str] | None = None


def bind_ticket_prefix(alternation: str) -> re.Pattern[str]:
    """Compila y enlaza ``_TICKET_ID_RE`` desde la alternancia por-destino.

    Before: ``alternation`` sale de ``prefix_resolver.resolve_ticket_alternation``
        (re.escape ya aplicado).
    During: muta el global del modulo (una sola fuente para
        ``_split_fused``/``parse_archived_commits``/``census_archived``).
    After: el patron compilado, dejado en ``_TICKET_ID_RE``. Nunca lanza.
    """
    global _TICKET_ID_RE
    _TICKET_ID_RE = re.compile(rf"^(?:{alternation})-\d{{4}}-[0-9a-z]+$", re.IGNORECASE)
    return _TICKET_ID_RE


def _require_ticket_re() -> re.Pattern[str]:
    """Patron de ids enlazado, con auto-enlace perezoso por entorno.

    Cadena: (1) ya enlazado (main() o un llamador explicito); (2)
    ``AGENT_PROJECT_ROOT`` via el resolvedor canonico (agent_controller la
    exporta en modo destino); (3) RuntimeError -- falla explicita, nunca un
    escaneo con un prefijo por defecto inventado.
    """
    global _TICKET_ID_RE
    if _TICKET_ID_RE is not None:
        return _TICKET_ID_RE
    alternation, err = resolve_ticket_alternation(None)
    if alternation is not None:
        return bind_ticket_prefix(alternation)
    raise RuntimeError(
        f"ticket_prefix no resuelto para el patron de ids: {err} "
        "(bind_ticket_prefix explicito o AGENT_PROJECT_ROOT con link declarado)"
    )


# deliverable_type lives as a SUBSTRING inside the row's prose Titulo/comment cell
# (e.g. `... deliverable_type: code | ...`), NOT as a discrete column. A positional
# cell read returns 0 (wrong); the substring returns the real set. WOT-2026-024c.
_DELIVERABLE_TYPE_RE = re.compile(
    r"deliverable_type[:\s]+\**\s*(code|mixed|documentation|research|analysis)"
)
# The deliverable types whose rows REQUIRE landing evidence (a commit/commits cell).
_LANDING_REQUIRED_TYPES = frozenset({"code", "mixed"})
# Revert subjects to exclude from CAPA 3 (git's `Revert "..."` and manual revert:).
_REVERT_RE = re.compile(r"^\s*revert\b", re.IGNORECASE)
# WOT-2026-044b: file extensions considered code (diff-validated CAPA 3 SHA).
_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".html",
        ".css",
        ".scss",
        ".sh",
        ".bash",
        ".ps1",
        ".bat",
        ".cmd",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cc",
        ".cxx",
        ".hh",
        ".java",
        ".kt",
        ".kts",
        ".groovy",
        ".scala",
        ".clj",
        ".go",
        ".rs",
        ".rb",
        ".php",
        ".pl",
        ".pm",
        ".lua",
        ".zig",
        ".dart",
        ".yml",
        ".yaml",
        ".toml",
        ".json",
        ".ini",
        ".cfg",
        ".conf",
        ".proto",
        ".sql",
        ".graphql",
        ".md",
        ".rst",
        ".txt",
    }
)


def _is_code_commit(sha: str, repo: Path) -> bool:
    """True if the commit's diff touches at least one file with a code extension.

    WOT-2026-044b. Before crediting a CAPA 3 subject hit, verify that the commit
    actually modifies code files (not only ``.agent/runtime/memory/`` or other
    non-code paths). A SHA that exists in git but is memory-only must NOT credit
    a ``deliverable_type: code`` row.

    WOT-2026-044b/DoD-b extension (2026-10-22): any path under
    ``.agent/runtime/memory/`` is excluded BEFORE checking the extension.
    Files like ``.json`` or ``.md`` inside that directory are memory artifacts,
    not code, and must NOT credit a ``deliverable_type: code`` row.

    Returns False (no credit) when:
      - the SHA has no git object (diff command fails), or
      - the diff is empty, or
      - no changed file has a recognised code extension.
    """
    show = _run(["git", "show", "--raw", "--no-color", sha], repo)
    if show["exit_code"] != 0:
        return False
    for line in show["stdout"].splitlines():
        parts = line.split("\t", 1)
        if len(parts) < 2:
            parts = line.split(None, 5)
            if len(parts) >= 6 and parts[5]:
                filename = parts[5]
            else:
                continue
        else:
            filename = parts[1]
        # WOT-2026-044b/DoD-b: exclude memory paths BEFORE checking extension.
        # .json/.md/.txt inside .agent/runtime/memory/ are memory artifacts,
        # not code -- they must never credit a deliverable_type: code row.
        if ".agent/runtime/memory/" in filename:
            continue
        ext = Path(filename).suffix.lower()
        if ext in _CODE_EXTENSIONS:
            return True
    return False


def _run(cmd: list[str], cwd: Path, timeout: int = 300) -> dict:
    """Run a command read-only, capturing stdout/stderr/exit. Never raises."""
    try:
        proc = subprocess.run(  # noqa: S603
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "cmd": cmd,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "ok": proc.returncode == 0,
        }
    except FileNotFoundError as exc:
        return {
            "cmd": cmd,
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "ok": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "cmd": cmd,
            "exit_code": None,
            "stdout": "",
            "stderr": f"timeout: {exc}",
            "ok": False,
        }
    except OSError as exc:
        return {
            "cmd": cmd,
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "ok": False,
        }


def _relativize(text: str, roots: dict[str, Path]) -> str:
    """Replace absolute personal roots with stable placeholders (PII scrub)."""
    if not text:
        return text
    out = text
    for label, root in roots.items():
        if root is None:
            continue
        root_text = str(root)
        for variant in {
            root_text,
            root_text.replace("\\", "/"),
            root_text.replace("/", "\\"),
        }:
            out = out.replace(variant, f"<{label}>")
    return out


def _resolve_destino_root(
    project_root: str | None, workspace_root: str | None
) -> tuple[Path | None, str | None]:
    """Resolve the repo_destino/workspace whose backlog is audited.

    Precedence: (1) --project-root verbatim; else (2) the workspace's
    ``motor_destination_link.json`` ``destination_root``. The link is
    machine-specific/gitignored, so resolve it at runtime; absence returns
    (None, reason) so the caller degrades (exit 3), never crashes. Mirror of
    backlog_reconcile._resolve_destino_root.
    """
    if project_root:
        return Path(project_root).resolve(), None
    if not workspace_root:
        return None, "no --project-root and no --workspace-root to resolve the link"
    link = (
        Path(workspace_root).resolve()
        / ".agent"
        / "config"
        / "motor_destination_link.json"
    )
    data, reason = _read_link(link)
    if data is None:
        if reason == "missing":
            return (
                None,
                f"motor_destination_link.json not found under {workspace_root}",
            )
        return None, f"motor_destination_link.json unreadable: {reason}"
    dest = data.get("destination_root")
    if not dest:
        return None, "motor_destination_link.json has no destination_root"
    return Path(dest).resolve(), None


def _row_cells(line: str) -> list[str] | None:
    """Split a markdown table ROW into stripped cells, or None if it is not a row."""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    return [c.strip() for c in stripped.strip("|").split("|")]


def _logical_rows(content: str) -> list[list[str]]:
    """Yield the cells of every LOGICAL row, splitting fused physical lines.

    WOT-2026-040s. A physical line can carry SEVERAL logical rows glued together
    (``...commit:aaa || WOT-2026-222B | completed |...``) -- markdown degrades that
    way when rows are edited or merged. The old readers iterated ``splitlines()``
    and took the FIRST ticket-ID per physical line, discarding the rest in silence:
    the second ticket never reached ``audit()``, so it could never raise ERROR. That
    is fail-open in the DENOMINATOR -- the worst failure class for a guard whose job
    is to block.

    The split key is the ``|`` that CLOSES a row abutting the ``|`` that OPENS the
    next one. Splitting on the cell boundary (not on a cell count) is what keeps the
    ``system|infra`` row working: a literal pipe inside a Titulo yields 9 cells, and
    this function never assumes a width. Consumers keep locating the ticket-ID by
    REGEX and the evidence cell by PREFIX -- never by index (STOP of the contract).

    Before: ``content`` is the archive text; may be empty.
    During: pure string work -- no I/O, no git.
    After: returns one cell-list per logical row, in document order. A physical line
    holding N fused rows yields N entries, so ``len()`` is a faithful denominator.
    Never raises.
    """
    rows: list[list[str]] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        # A ``||`` is AMBIGUOUS: it can be row-close + row-open (a fused line), or a
        # single EMPTY CELL inside one legitimate row (``| a || b |``). Splitting on
        # it blindly destroys the empty-cell row -- trading one fail-open for another
        # (measured: the naive split returned [] for such a row, losing the ticket
        # entirely). So we split ONLY when the right-hand side actually starts a new
        # row: it must carry its own ticket-ID cell. Anything else stays as one row
        # and reaches _row_cells untouched.
        for chunk in _split_fused(stripped):
            cells = _row_cells(chunk)
            if cells:
                rows.append(cells)
    return rows


def _split_fused(stripped: str) -> list[str]:
    """Split a physical line into row-shaped chunks, conservatively (WOT-2026-040s).

    Before: ``stripped`` is a line already known to start with ``|``.
    During: scans each ``||`` boundary and cuts ONLY if the remainder parses as a row
        that owns a ticket-ID -- the signature of a genuinely fused row. A ``||`` that
        is merely an empty cell leaves the line intact.
    After: returns >=1 chunks, each starting with ``|``. Never raises. When in doubt it
        does NOT split: a missed split keeps today's behavior, while a wrong split would
        silently drop a real row.
    """
    # Collect the cut offsets in ONE forward pass, then slice. An earlier version
    # looped with a mutable ``rest`` and rebuilt it as ``"|" + rest[...]``, which
    # re-created the very ``||`` it had just consumed -> the string never shrank and
    # the loop spun forever (caught by a 124-timeout, not by review). A single pass
    # over fixed offsets cannot fail to terminate.
    cuts: list[tuple[int, int]] = []
    for m in re.finditer(r"\|\s*\|", stripped):
        candidate = "|" + stripped[m.end() - 1 :]
        cells = _row_cells(candidate)
        if cells and any(_require_ticket_re().match(c) for c in cells):
            cuts.append((m.start(), m.end()))
    if not cuts:
        return [stripped]
    chunks: list[str] = []
    prev_end = 0
    for start, end in cuts:
        piece = stripped[prev_end:start] + "|"
        chunks.append(piece if piece.startswith("|") else "|" + piece)
        prev_end = end - 1
    tail = stripped[prev_end:]
    chunks.append(tail if tail.startswith("|") else "|" + tail)
    return chunks


def _commit_cell(cells: list[str]) -> str | None:
    """The evidence cell of a row: the first cell starting with ``commit:``/``commits:``.

    WOT-2026-024c P3: BOTH the singular and the plural prefix count as evidence. The
    old ``.startswith("commit:")`` silently rejected ``commits:...`` (its 7th char is
    's', not ':'), skipping valid-SHA plural rows.
    """
    return next(
        (c for c in cells if c.startswith(_COMMIT_CELL_PREFIXES)),
        None,
    )


def _shas_from_commit_cell(commit_cell: str) -> list[str]:
    """Split a ``commit:``/``commits:`` cell into its individual SHAs (grouped by ``+``).

    Strips whichever prefix is present. Clean cells split the LITERAL ``+`` group
    exactly as before. Non-clean cells additionally extract bounded hexadecimal
    sequences, while preserving the old split fallback when no sequence is readable.
    """
    token, parts, clean = _commit_cell_parts(commit_cell)
    if clean:
        return parts
    readable = _readable_sha_matches(token)
    if readable:
        return readable
    return parts


def _commit_cell_parts(commit_cell: str) -> tuple[str, list[str], bool]:
    """Remove the evidence prefix and classify the cell using one shared rule.

    Before: ``commit_cell`` is a singular or plural commit evidence cell.
    During: strips the known prefix, splits on ``+`` and checks whether every
        non-empty part is hexadecimal and at least one part exists.
    After: returns ``(token, parts, clean)`` for reuse by SHA reading and cited-group
        validation. It performs no I/O and never raises.
    """
    for prefix in _COMMIT_CELL_PREFIXES:
        if commit_cell.startswith(prefix):
            token = commit_cell[len(prefix) :].strip()
            break
    else:
        token = commit_cell.strip()
    parts = [part.strip() for part in token.split("+") if part.strip()]
    clean = bool(parts) and all(re.fullmatch(r"[0-9A-Fa-f]+", part) for part in parts)
    return token, parts, clean


_READABLE_SHA_RE = re.compile(
    r"(?<![^\W_])(?=[0-9A-Fa-f]{7,40}(?![^\W_]))"
    r"(?=[0-9A-Fa-f]*[0-9])[0-9A-Fa-f]{7,40}(?![^\W_])"
)


def _readable_sha_matches(token: str) -> list[str]:
    """Return bounded hexadecimal SHA-like sequences from a non-clean cell.

    Before: ``token`` is the commit cell text after its prefix was removed.
    During: keeps only 7--40 hexadecimal sequences containing at least one decimal
        digit.
    After: returns matches in source order. Underscore and punctuation delimit a
        sequence; any adjacent letter or digit, including an accented letter,
        invalidates that sequence.
    """
    return [match.group(0) for match in _READABLE_SHA_RE.finditer(token)]


def _cited_group(commit_cell: str) -> list[str]:
    """Return the SHA group whose members are cited together by a cell.

    Before: ``commit_cell`` is a singular/plural commit evidence cell.
    During: clean cells use every ``+``-separated hexadecimal part; non-clean cells
        start at the first readable SHA and continue only across whitespace-plus
        delimiters.
    After: returns every clean-cell part in source order, including short parts, or
        an empty list when no SHA-like sequence is readable. It never treats a token
        such as ``HEAD`` as a cited SHA.
    """
    token, parts, clean = _commit_cell_parts(commit_cell)
    if clean:
        return parts
    matches = list(_READABLE_SHA_RE.finditer(token))
    if not matches:
        return []
    group = [matches[0].group(0)]
    previous = matches[0]
    for match in matches[1:]:
        between = token[previous.end() : match.start()]
        if not re.fullmatch(r"\s*\+\s*", between):
            break
        group.append(match.group(0))
        previous = match
    return group


def parse_archived_commits(content: str) -> list[tuple[str, str]]:
    """Extract (ticket_id, sha) pairs from terminal rows carrying a commit token.

    Robust to a literal ``|`` inside the Titulo cell (e.g. the live WOT-2026-021i row
    embeds ``system|infra`` -> 9 cells, not 8): the ticket-ID is the first cell whose
    text matches _TICKET_ID_RE, and the commit token is the cell that starts with
    ``commit:`` OR ``commits:`` (WOT-2026-024c P3: the plural prefix is now recognized
    so its valid SHAs are audited, not skipped). The token groups several SHAs with a
    LITERAL ``+`` (``commit:sha1+sha2+sha3``); EVERY SHA is emitted as its own pair so
    each is audited (never collapse a group to its first member). A row is audited only
    if it has both a terminal-state cell and a commit(s) cell.
    """
    ticket_re = _require_ticket_re()
    pairs: list[tuple[str, str]] = []
    for cells in _logical_rows(content):
        if not any(c in _TERMINAL_STATES for c in cells):
            continue
        ticket_id = next((c for c in cells if ticket_re.match(c)), None)
        commit_cell = _commit_cell(cells)
        if not ticket_id or not commit_cell:
            continue
        pairs.extend((ticket_id, sha) for sha in _shas_from_commit_cell(commit_cell))
    return pairs


def census_archived(content: str) -> dict:
    """Compute the guard's DENOMINATOR over the archive (WOT-2026-024c, DoD-1/5).

    Before this, the guard reported ``audited = len(results)`` and never asked how many
    rows it OUGHT to have audited: ``ERROR=0`` meant "of what I looked at, nothing
    failed", not "everything landed". This walks every markdown ROW once and classifies
    the TERMINAL rows (state in ``_TERMINAL_STATES``, DoD-4: NOT just "completed") that
    carry a ticket-ID:

      - ``required``         : deliverable_type in {code, mixed} (landing REQUIRED).
      - ``audited``          : rows that DO carry a commit(s) cell -- required rows AND
                               legacy rows without deliverable_type (WOT-2026-055u):
                               legacy evidence is auditable, so it is not skipped.
      - ``skipped_required`` : required rows with NO commit(s) cell -> the silent skip
                               this ticket exists to expose (their tickets are listed).
      - ``skipped_legacy_no_commit`` : legacy rows (NO deliverable_type) with NO commit
                               evidence -- declared legacy debt under a NAMED counter
                               (WOT-2026-055u), never mixed into ``skipped_legacy`` and
                               never turned into ERROR; ``skipped_legacy`` is kept as a
                               BACKWARD-COMPAT alias for its value.

    A row that carries commit evidence but NO terminal state is NOT terminal, so it
    matches none of the four classes above and would vanish silently (WOT-2026-043t,
    measured 2026-08-03). Its ticket-ids are reported separately in
    ``malformed_evidence_tickets``: the evidence exists, the row shape is wrong.

    deliverable_type is read as a SUBSTRING of the whole row text (DoD-1 surface fix),
    never as a positional column. Duplicate ticket-ids across terminal rows are counted
    (DoD-5): a ticket appearing twice is reported, never silently double-counted.

    Returns a dict with the four counts, the sorted list of skipped-required ticket-ids
    (``skipped_required_tickets``), and the map of duplicate ticket-ids
    (``duplicate_tickets``: id -> count). Pure string parsing; touches no git and no disk.
    """
    ticket_re = _require_ticket_re()
    required = audited = skipped_required = skipped_legacy = 0
    skipped_required_tickets: list[str] = []
    malformed_evidence_tickets: list[str] = []
    terminal_ids: list[str] = []
    for cells in _logical_rows(content):
        if not any(c in _TERMINAL_STATES for c in cells):
            # WOT-2026-043t: a row carrying commit evidence but NO terminal state
            # falls through every counter -- it is neither required, nor audited,
            # nor skipped. Measured 2026-08-03: writing the SHA into the STATE cell
            # (`| ... | commit:abc1234 | - |`) instead of its own cell made the row
            # VANISH from the census while the guard still exited ERROR=0. Surface
            # it as its own class: the evidence is there, the shape is wrong.
            #
            # ``superseded`` is EXCLUDED, and that exclusion is measured, not assumed:
            # the archive holds 6 superseded rows, 3 of them carrying a commit(s) cell
            # (e.g. WOT-2026-027b, WOT-2026-040j). A superseded row is a legitimate
            # non-landing close -- the work moved to another ticket -- so it is not
            # malformed. Flagging it would make this detector cry wolf on its first
            # real run, which is how a new barrier gets switched off.
            if any(c == "superseded" for c in cells):
                continue
            ticket_id = next((c for c in cells if ticket_re.match(c)), None)
            if ticket_id and _commit_cell(cells) is not None:
                malformed_evidence_tickets.append(ticket_id)
            continue
        ticket_id = next((c for c in cells if ticket_re.match(c)), None)
        if not ticket_id:
            continue
        terminal_ids.append(ticket_id)
        # WOT-2026-040s: search THIS logical row, not the whole physical line.
        # On a fused line the old ``search(line)`` could read the neighbour's
        # ``deliverable_type`` and classify a row by someone else's evidence.
        match = _DELIVERABLE_TYPE_RE.search(" | ".join(cells))
        dtype = match.group(1) if match else None
        has_commit = _commit_cell(cells) is not None
        if dtype in _LANDING_REQUIRED_TYPES:
            required += 1
            if has_commit:
                audited += 1
            else:
                skipped_required += 1
                skipped_required_tickets.append(ticket_id)
        elif dtype is None:
            # WOT-2026-055u: a legacy row (no deliverable_type) that CARRIES a
            # commit cell IS auditable -- the evidence exists, so it belongs in
            # `audited`, not in a skip bucket. A legacy row WITHOUT a commit cell
            # is declared legacy debt under `skipped_legacy` (never turned into
            # ERROR). Measured 2026-08-16: 188 archive rows lacked
            # deliverable_type; 150 of them had valid commit: evidence the census
            # was not auditing (`audited` did not move: 134 -> 134).
            if has_commit:
                audited += 1
            else:
                skipped_legacy += 1
    duplicate_tickets = {tid: n for tid, n in Counter(terminal_ids).items() if n > 1}
    return {
        "required": required,
        "audited": audited,
        "skipped_required": skipped_required,
        "skipped_legacy": skipped_legacy,
        "skipped_legacy_no_commit": skipped_legacy,
        "skipped_required_tickets": sorted(skipped_required_tickets),
        "malformed_evidence_tickets": sorted(malformed_evidence_tickets),
        "duplicate_tickets": duplicate_tickets,
    }


def _has_object(sha: str, repo: Path) -> bool:
    """True if <sha> resolves to a commit object in this repo."""
    return _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], repo)["exit_code"] == 0


def _is_ancestor(sha: str, ref: str, repo: Path) -> bool:
    """CAPA 1: <sha> is an ancestor of ref (exit 0 = yes, 1 = no)."""
    return (
        _run(["git", "merge-base", "--is-ancestor", sha, ref], repo)["exit_code"] == 0
    )


def _patch_id(sha: str, repo: Path) -> str:
    """Stable patch-id of a single commit, or '' if none (merge / empty / missing)."""
    show = _run(["git", "show", sha], repo)
    if show["exit_code"] != 0 or not show["stdout"]:
        return ""
    try:
        proc = subprocess.run(
            ["git", "patch-id", "--stable"],  # noqa: S607
            cwd=str(repo),
            input=show["stdout"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    out = proc.stdout.strip()
    return out.split()[0] if out else ""


def _parse_patch_id_lines(stdout: str) -> set[str]:
    """Collect the patch-id column (first token) of each ``git patch-id`` line.

    Blank / whitespace-only / malformed lines contribute NOTHING: an empty patch-id
    must never enter the set, or a commit whose own patch-id is empty (merge / empty
    diff) would false-OK against it. This is the load-bearing empty-guard for CAPA 2.
    """
    ids: set[str] = set()
    for line in stdout.splitlines():
        parts = line.split()
        if parts and parts[0]:
            ids.add(parts[0])
    return ids


def build_patch_id_set(ref: str, repo: Path) -> set[str]:
    """CAPA 2 support: patch-ids of every commit reachable from ref.

    Built ONCE per run (O(history); ~8s for ~940 commits) then reused as an O(1)
    membership test. ``--no-merges`` trims merge commits for clarity/perf (``git log
    -p`` emits no diff for a merge anyway, so they carry no patch-id); the actual
    empty-patch-id guard lives in _parse_patch_id_lines.
    """
    res = _run(["git", "log", "--no-merges", "-p", "--format=%H", ref], repo)
    if res["exit_code"] != 0 or not res["stdout"]:
        return set()
    try:
        proc = subprocess.run(
            ["git", "patch-id", "--stable"],  # noqa: S607
            cwd=str(repo),
            input=res["stdout"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return _parse_patch_id_lines(proc.stdout)


def _find_first_subject_sha(ticket_id: str, ref: str, repo: Path) -> str | None:
    """First exact-ID, non-Revert subject SHA reachable from ref that mentions ID.

    Companion of ``_landed_by_subject``: that function now delegates to this helper.
    The matching predicate is the SAME (substring ``--grep`` prefilter, exact
    ``\\bID\\b`` word-boundary, ``Revert`` excluded, anchored to ref) so that the
    two callers share a single predicate (no drift).

    Before: ``ticket_id``/``ref``/``repo`` as in ``_landed_by_subject``.
    During: one read-only ``git log`` with ``--format=%H%x09%s``; the exact-ID
        regex and Revert exclusion are applied locally.
    After: the SHA of the first matching commit, or ``None`` when nothing matches.
        Never raises.
    """
    res = _run(
        [
            "git",
            "log",
            ref,
            f"--grep={ticket_id}",
            "--fixed-strings",
            "--format=%H%x09%s",
        ],
        repo,
    )
    if res["exit_code"] != 0 or not res["stdout"]:
        return None
    exact = re.compile(rf"(?<![\w-]){re.escape(ticket_id)}(?![\w-])", re.IGNORECASE)
    for line in res["stdout"].splitlines():
        sha_raw, _, subject = line.partition("\t")
        subject = subject.strip()
        if _REVERT_RE.match(subject):
            continue
        if exact.search(subject):
            return sha_raw.strip()
    return None


def _find_first_capa3_match(
    ticket_id: str, ref: str, repo: Path
) -> tuple[str, str] | None:
    """Return the oldest CAPA 3 subject/trailer match for ``ticket_id``.

    Before: ``ref`` must resolve in ``repo`` and ``ticket_id`` is an exact ID.
    During: one ``git log`` scans commits reachable from ``ref`` oldest-first and
        asks Git to parse final ``Delivers-Ticket`` trailers. A subject hit and a
        case-insensitive trailer-name hit are tested per record; the first matching
        commit wins. Last-delimiter field extraction preserves subjects containing tabs;
        trailer values remain case-sensitive. Quoted body text is excluded by Git's
        final-trailer parser. Classification below applies the existing cited-object
        and code-commit checks.
        This is deliberately forward-only: it does not retro-accredit the historic
        ``c344854`` case, and trailer emission/adoption remains the unresolved
        WOT-2026-069b responsibility.
    After: return ``(sha, "subject"|"Delivers-Ticket")`` or ``None``. Reverts and
        longer IDs never match; command and parsing failures return ``None``.
    """
    res = _run(
        [
            "git",
            "log",
            ref,
            "--reverse",
            "--format=%H%x09%s%x09%(trailers:key=Delivers-Ticket,valueonly,separator=%x1f)",
        ],
        repo,
    )
    if res["exit_code"] != 0 or not res["stdout"]:
        return None
    subject_exact = re.compile(
        rf"(?<![\w-]){re.escape(ticket_id)}(?![\w-])", re.IGNORECASE
    )
    trailer_exact = re.compile(rf"(?<![\w-]){re.escape(ticket_id)}(?![\w-])")
    for line in res["stdout"].splitlines():
        first_tab = line.find("\t")
        last_tab = line.rfind("\t")
        if first_tab <= 0 or last_tab <= first_tab:
            continue
        sha = line[:first_tab].strip()
        subject = line[first_tab + 1 : last_tab].strip()
        trailer_values = line[last_tab + 1 :].split("\x1f")
        if _REVERT_RE.match(subject):
            continue
        if subject_exact.search(subject):
            return sha, "subject"
        if any(trailer_exact.fullmatch(value.strip()) for value in trailer_values):
            return sha, "Delivers-Ticket"
    return None


def _landed_by_subject(ticket_id: str, ref: str, repo: Path) -> bool:
    """CAPA 3: an EXACT-ID, non-Revert commit subject reachable from ref mentions ID.

    ``git log <ref> --grep`` is a substring pre-filter (anchored to ref, NEVER
    ``--all``); the exact ``\\bID\\b`` word-boundary match and the Revert exclusion are
    applied in Python so a longer id (021c2) or a revert can't false-OK.

    WOT-2026-044b/DoD-b (2026-10-22): now delegates to ``_find_first_subject_sha``
    (SHA-returning), re-uses the sha only for its truthiness to preserve the bool
    return type. The SHA path is what ``classify`` keys on (see CAPA 3 below).
    ``_find_first_subject_sha`` is the single source of the matching predicate;
    this function is NOT modified separately -- any predicate change must go
    through ``_find_first_subject_sha`` first.
    """
    return _find_first_subject_sha(ticket_id, ref, repo) is not None


def _first_landed_subject(ticket_id: str, ref: str, repo: Path) -> str:
    """The first EXACT-ID, non-Revert subject reachable from ref that mentions ID.

    WOT-2026-078b. Companion of ``_landed_by_subject``: that function returns a bool,
    but the live-queue census must REPORT which commit landed a row. The matching
    predicate is the SAME (substring ``--grep`` prefilter, exact ``\\bID\\b``
    word-boundary, ``Revert`` excluded, anchored to ref) so that a row
    ``_landed_by_subject`` calls landed ALWAYS yields a non-empty subject here.

    Before: ``ticket_id``/``ref``/``repo`` as in ``_landed_by_subject``.
    During: delegates to ``_find_first_subject_sha`` (SHA path) and reads the
        subject from ``git show <sha> --format=%s -s`` (one call). Same predicate,
        no drift.
    After: the first matching subject, or ``""`` when nothing matches. Never raises.
    """
    sha = _find_first_subject_sha(ticket_id, ref, repo)
    if sha is None:
        return ""
    # Read the subject from the matching commit
    res = _run(["git", "show", sha, "--format=%s", "-s"], repo)
    if res["exit_code"] == 0 and res["stdout"]:
        return res["stdout"].strip()
    return ""


def census_live_landed(content: str, ref: str, repo: Path) -> list[dict]:
    """Candidates to reconcile: LIVE backlog rows whose closing commit landed (WOT-2026-078b).

    The COMPLEMENTARY direction of ``census_archived``. That census only sees rows
    already in ``_TERMINAL_STATES`` of ``_archive/backlog_done.md``; ``census_live_landed``
    scans the LIVE queue (``backlog.md``) and flags rows still ``pending``/``blocked``/
    ``deferred`` whose work ALREADY reached ``ref``. Real cases that motivated it:
    WOT-2026-037a (commit 94e1f62 of 2026-07-19/20, row ``pending`` for ~2 months) and
    6 more measured on 2026-10-09.

    This is a RECOLLECTOR, never a reconciler: it reports candidates and writes nothing.
    Reuses WITHOUT CHANGES ``_logical_rows`` (row parsing), ``_require_ticket_re``/
    ``bind_ticket_prefix`` (per-destino ids), ``_DELIVERABLE_TYPE_RE`` (deliverable_type
    substring) and ``_landed_by_subject`` (CAPA 3). The live-state universe is the
    canonical ``check_backlog_contract.LIVE_STATES`` (never a parallel list),
    intersected with the 3 states the contract scopes to: ``pending``/``blocked``/
    ``deferred``. Rows with ``deliverable_type`` outside {code, mixed} -- including rows
    with NO deliverable_type -- are OUT of the universe (they never require landing).

    Before: ``content`` is the ``backlog.md`` text (may be empty); ``ref`` a reference
        resolvable in ``repo``; the ticket-id pattern must be bound (as elsewhere).
    During: pure string parsing + one ``git log`` grep per candidate row (read-only).
    After: list of ``{"ticket_id", "state", "landed_subject"}`` for the rows that
        landed; rows with no real commit are ABSENT (the list IS the report). Never
        raises on a well-formed row. The live-state vocabulary is imported LAZILY:
        ``check_backlog_contract`` imports ``_DELIVERABLE_TYPE_RE`` from THIS module at
        its top, so a module-level import here would be a circular import (whichever
        module loads first would see the other only half-initialized). By call time both
        are fully loaded.
    """
    try:
        from scripts.check_backlog_contract import LIVE_STATES
    except ImportError:
        from check_backlog_contract import LIVE_STATES  # type: ignore[no-redef]

    # Decision 2: only the 3 actionable live states, anchored to the canonical tuple.
    live_landed_states = frozenset({"pending", "blocked", "deferred"}) & frozenset(
        LIVE_STATES
    )
    ticket_re = _require_ticket_re()
    candidates: list[dict] = []
    for cells in _logical_rows(content):
        state = next((c for c in cells if c in live_landed_states), None)
        if state is None:
            continue
        match = _DELIVERABLE_TYPE_RE.search(" | ".join(cells))
        if match is None or match.group(1) not in _LANDING_REQUIRED_TYPES:
            continue
        ticket_id = next((c for c in cells if ticket_re.match(c)), None)
        if not ticket_id:
            continue
        if _landed_by_subject(ticket_id, ref, repo):
            candidates.append(
                {
                    "ticket_id": ticket_id,
                    "state": state,
                    "landed_subject": _first_landed_subject(ticket_id, ref, repo),
                }
            )
    return candidates


def classify(
    ticket_id: str,
    sha: str,
    ref: str,
    repo: Path,
    patch_ids: set[str],
    other_repo: Path | None = None,
    subject_certifies: bool = True,
) -> tuple[str, str]:
    """Return (verdict, detail) for one (ticket_id, sha), layers exact -> lax.

    ``subject_certifies=True`` preserves the historical CAPA 3 subject/trailer
    certification. With ``False``, CAPA 1, CAPA 2 and grouped-push pending remain
    active, but a subject/trailer can only explain an ERROR and never certify it.

    Precedence is load-bearing, and WOT-2026-023q corrected it. A FACT about the SHA
    recorded in the row always beats a CONVENTION about the ticket's ID:

      CAPA 1/2  the SHA itself landed (ancestor / patch-id)          -> OK
      PENDING   the SHA still EXISTS and is reachable from the local
                branch -> it is committed and simply NOT PUSHED YET  -> PENDING
      CAPA 3    the SHA is GONE (or was superseded) but the ID shows
                up in an origin/main subject                          -> OK_BY_SUBJECT

    CAPA 3 used to run BEFORE the PENDING check, and that was a false-green: a commit
    that had never left the machine got blessed because a SIBLING commit of the same
    ticket (a contract edit, say) had landed and carried the ID in its subject. The
    grouped-push policy GUARANTEES such rows exist in every session, so the guard was
    reporting ERROR=0 over work that only existed locally. Reproduced deterministically
    (scripts/probe_landed_guard_unpushed.py).

    CAPA 3 still runs BEFORE the no-object WARN and before the ERROR: it exists for
    SHAs whose OBJECT IS GONE (the 016e/016h history-rewrite case) or that were
    superseded on another branch (squash-merge) -- neither is reachable from HEAD, so
    hoisting PENDING above it does not touch them.
    """
    # WOT-2026-040c DoD(b): name the ref actually checked. These labels used to say
    # ``origin/main`` HARDCODED while the check ran against ``ref`` -- so under
    # ``--ref HEAD`` the guard claimed a commit was in origin/main having never
    # looked there. A guard that reports a ref it did not measure hands the operator
    # false evidence, and the operator closes on it.
    if _is_ancestor(sha, ref, repo):
        return OK, f"ancestor of {ref} (CAPA 1)"
    pid = _patch_id(sha, repo)
    if pid and pid in patch_ids:
        return OK, f"patch-id present in {ref} (CAPA 2, rebase)"
    # WOT-2026-023q: this MUST precede CAPA 3. The object existing AND being reachable
    # from the local branch is a fact about THIS repo; the ID appearing in some subject
    # is a convention about SOME commit. The fact wins.
    if _has_object(sha, repo) and _is_ancestor(sha, "HEAD", repo):  # noqa: SIM102
        # WOT-2026-022x. Committed but not pushed YET (grouped-push policy, 022u).
        # Never fail-open: the UNREACHABLE case below stays ERROR (a lost close).
        # WOT-2026-044b: a memory-only commit must NOT credit a
        # ``deliverable_type: code`` row.
        if _is_code_commit(sha, repo):
            return (
                PENDING_GROUPED_PUSH,
                "committed and reachable from the local branch, but not in "
                f"{ref} -- pending the session's grouped push (not a lost close)",
            )
    # WOT-2026-044b/DoD-b: the subject/trailer ID must land in a CODE commit
    # reachable from ref, not just any commit. CAPA 3 chooses the oldest matching
    # subject or Delivers-Ticket trailer deterministically; CAPA 1/2/PENDING above
    # retain precedence.
    capa3_match = _find_first_capa3_match(ticket_id, ref, repo)
    if capa3_match is not None:
        landed_sha, match_kind = capa3_match
        # WOT-2026-044b: before crediting a CAPA 3 subject hit, verify that
        # the SHA of the LANDED commit (not the cited SHA) is a real git object
        # (ghost SHAs are NOT creditable) AND is a code commit.  For non-HEAD-
        # ancestor SHAs (squash merges), only check existence.
        if (
            subject_certifies
            and _has_object(sha, repo)
            and _is_code_commit(landed_sha, repo)
        ):
            return (
                OK_BY_SUBJECT,
                (
                    "ticket-ID in a Delivers-Ticket trailer "
                    "(CAPA 3, squash/cherry-pick)"
                    if match_kind == "Delivers-Ticket"
                    else "ticket-ID in an origin/main subject "
                    "(CAPA 3, squash/cherry-pick)"
                )
                + f"; landed commit {landed_sha}",
            )
        if not subject_certifies and _has_object(sha, repo):
            return (
                ERROR,
                f"object exists but landed by no layer -- LOST CLOSE (fail-closed); "
                f"commit {landed_sha} names the ticket but does not prove it; cite "
                "in the cell the SHA that landed",
            )
        # SHA is a ghost (no git object): do not credit, fall through.
    if _has_object(sha, repo):
        return (
            ERROR,
            "object exists but landed by no layer -- LOST CLOSE (fail-closed); "
            "CAPA 3 requires a subject hit or Delivers-Ticket trailer",
        )
    # WOT-2026-048u: check the other repo before emitting the WARN. If the sha
    # exists in the other repo of the topology, the commit landed there -- not a
    # typo or history-rewrite.
    if other_repo is not None and _has_object(sha, other_repo):
        return (
            WARN,
            f"commit landed in {other_repo.name} (other repo of topology), "
            "outside this audit's scope -- not a typo or history-rewrite",
        )
    return (
        WARN,
        "no git object and no ID in origin/main subjects -- obsolete cite / typo or "
        "a history-rewrite that dropped the ID convention; verify manually",
    )


def audit(
    pairs: list[tuple[str, str]],
    ref: str,
    repo: Path,
    other_repo: Path | None = None,
    subject_certifies: bool = True,
) -> list[dict]:
    """Classify every pair and build the CAPA-2 set once.

    ``subject_certifies=True`` keeps the historical CAPA 3 behavior; ``False``
    leaves CAPA 1, CAPA 2 and pending unchanged while preventing a subject/trailer
    from certifying a cited SHA.
    """
    patch_ids = build_patch_id_set(ref, repo)
    results: list[dict] = []
    for ticket_id, sha in pairs:
        verdict, detail = classify(
            ticket_id,
            sha,
            ref,
            repo,
            patch_ids,
            other_repo=other_repo,
            subject_certifies=subject_certifies,
        )
        results.append(
            {"ticket_id": ticket_id, "sha": sha, "verdict": verdict, "detail": detail}
        )
    return results


def _filtered_archive_content(content: str, only_ids: set[str]) -> str:
    """Rebuild archive text with only logical rows whose first ticket ID is wanted.

    Before: ``content`` is the complete archive and ``only_ids`` is non-empty.
    During: parses logical rows without touching disk and reconstructs selected rows
        as ordinary markdown table lines so existing census/parser functions remain
        the single source of row semantics.
    After: returns selected rows in document order, or an empty string. Never raises.
    """
    ticket_re = _require_ticket_re()
    selected: list[str] = []
    for cells in _logical_rows(content):
        ticket_id = next((cell for cell in cells if ticket_re.match(cell)), None)
        if ticket_id in only_ids:
            selected.append("| " + " | ".join(cells) + " |")
    return "\n".join(selected) + ("\n" if selected else "")


def _unproven_only_ids(  # noqa: C901
    content: str,
    only_ids: list[str],
    census: dict,
    results: list[dict],
) -> list[tuple[str, str]]:
    """List requested ticket IDs whose terminal evidence does not prove landing.

    Before: ``content`` is the filtered archive, ``only_ids`` preserves request order,
        ``census`` is its census, and ``results`` are its audited SHA verdicts.
    During: requires a terminal row, a non-empty cited group, SHA lengths from 7 to
        40, and a verdict in ``OK``, ``PENDING_GROUPED_PUSH`` or ``ERROR`` for every
        SHA in that group.
    After: returns ordered ``(ticket_id, reason)`` pairs; positive evidence is never
        added to the result. It does not inspect SHAs outside cited groups.
    """
    ticket_re = _require_ticket_re()
    requested = set(only_ids)
    terminal_rows: dict[str, list[list[str]]] = {
        ticket_id: [] for ticket_id in only_ids
    }
    for cells in _logical_rows(content):
        if not any(cell in _TERMINAL_STATES for cell in cells):
            continue
        ticket_id = next((cell for cell in cells if ticket_re.match(cell)), None)
        if ticket_id in requested:
            terminal_rows[ticket_id].append(cells)

    malformed = set(census.get("malformed_evidence_tickets", []))
    verdicts = {(result["ticket_id"], result["sha"]): result for result in results}
    unproven: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(ticket_id: str, reason: str) -> None:
        item = (ticket_id, reason)
        if item not in seen:
            seen.add(item)
            unproven.append(item)

    for ticket_id in only_ids:
        rows = terminal_rows[ticket_id]
        if not rows:
            if ticket_id not in malformed:
                add(ticket_id, "no terminal archived row")
            continue
        for cells in rows:
            commit_cell = _commit_cell(cells)
            if commit_cell is None:
                add(ticket_id, "terminal row has no commit evidence")
                continue
            group = _cited_group(commit_cell)
            if not group:
                add(ticket_id, f"commit cell has no readable cited SHA: {commit_cell}")
                continue
            for sha in group:
                if not 7 <= len(sha) <= 40:
                    add(ticket_id, f"cited SHA {sha} has no proof (invalid length)")
                    continue
                result = verdicts.get((ticket_id, sha))
                if result is None or result["verdict"] not in {
                    OK,
                    PENDING_GROUPED_PUSH,
                    ERROR,
                }:
                    verdict = result["verdict"] if result else "missing"
                    add(ticket_id, f"cited SHA {sha} has no proof (verdict {verdict})")
    return unproven


def _print_text_report(
    results: list[dict], counts: dict, census: dict, ref: str
) -> None:
    """Human-readable report: the audit counts, the PUBLISHED denominator (DoD-1), the
    per-SHA non-OK verdicts, the required-without-evidence tickets (DoD-2), and the
    duplicate ticket-ids (DoD-5). Pure stdout; the exit decision stays in main()."""
    print(f"[landed] audited {len(results)} commit(s) against {ref}")
    # DoD-1: the denominator is now PUBLISHED, not implicit.
    print(
        f"[landed] required={census['required']} audited={census['audited']} "
        f"skipped_required={census['skipped_required']} "
        f"skipped_legacy_no_commit={census['skipped_legacy_no_commit']}"
    )
    print(
        f"[landed] OK={counts[OK]} OK_BY_SUBJECT={counts[OK_BY_SUBJECT]} "
        f"PENDING_GROUPED_PUSH={counts[PENDING_GROUPED_PUSH]} "
        f"WARN={counts[WARN]} ERROR={counts[ERROR]}"
    )
    for r in results:
        if r["verdict"] == OK_BY_SUBJECT:
            print(
                f"[landed]   OK_BY_SUBJECT: {r['ticket_id']} cited {r['sha']} -- "
                f"only supported by subject/trailer: {r['detail']}"
            )
            continue
        if r["verdict"] in (ERROR, WARN, PENDING_GROUPED_PUSH):
            print(
                f"[landed]   {r['verdict']}: {r['ticket_id']} {r['sha']} -- {r['detail']}"
            )
    # DoD-2: list the required tickets that carry NO landing evidence.
    for tid in census["skipped_required_tickets"]:
        print(
            f"[landed]   SKIPPED_REQUIRED: {tid} -- terminal code/mixed row with no "
            "commit(s) evidence (landing UNVERIFIED; needs human decision)"
        )
    # WOT-2026-043t: a row with commit evidence but no terminal state falls through
    # every counter above. Name it, or it stays invisible behind a green ERROR=0.
    for tid in census.get("malformed_evidence_tickets", []):
        print(
            f"[landed]   MALFORMED_EVIDENCE: {tid} -- row carries a commit(s) cell but "
            "NO terminal state, so it is invisible to the census. Put the terminal "
            f"state ({'/'.join(sorted(_TERMINAL_STATES))}) in its own cell and keep "
            "the SHA in the commit(s) cell"
        )
    # DoD-5: report ticket-ids that appear in more than one terminal row.
    for tid, n in sorted(census["duplicate_tickets"].items()):
        print(f"[landed]   DUPLICATE: {tid} appears in {n} terminal rows")


def main(argv: list[str] | None = None) -> int:  # noqa: C901 - CLI dispatch with flag handling
    parser = argparse.ArgumentParser(
        description="Audit that backlog-closed commits landed in origin/main (3 layers)."
    )
    parser.add_argument(
        "--motor-root", required=True, help="repo_motor path (MANIFEST.distribute)"
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="repo_destino/workspace (backlog owner), verbatim",
    )
    parser.add_argument(
        "--workspace-root",
        default=None,
        help="workspace holding motor_destination_link.json",
    )
    parser.add_argument(
        "--git-repo",
        default=None,
        help="tree where commits were integrated; if distinct from --motor-root, "
        "--motor-root is not searched (checks --git-repo and destino)",
    )
    parser.add_argument(
        "--ref", default="origin/main", help="reference to check landing against"
    )
    parser.add_argument(
        "--only-ids",
        nargs="*",
        action="extend",
        default=None,
        help="audit only exact ticket IDs; values may be comma-separated",
    )
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    args = parser.parse_args(argv)
    only_ids: list[str] | None = None
    if args.only_ids is not None:
        only_ids = []
        seen_ids: set[str] = set()
        for value in args.only_ids:
            for ticket_id in value.split(","):
                ticket_id = ticket_id.strip()
                if ticket_id and ticket_id not in seen_ids:
                    seen_ids.add(ticket_id)
                    only_ids.append(ticket_id)
        if not only_ids:
            print(
                "[landed] ERROR: --only-ids requires at least one non-empty ticket ID",
                file=sys.stderr,
            )
            return EXIT_ARG

    motor_root = Path(args.motor_root).resolve()
    if not (motor_root / "MANIFEST.distribute").exists():
        print(
            f"[landed] ERROR: motor-root has no MANIFEST.distribute: {motor_root}",
            file=sys.stderr,
        )
        return EXIT_ARG

    git_repo = Path(args.git_repo).resolve() if args.git_repo else motor_root
    if git_repo != motor_root:
        print(
            "[landed] NOTICE: --motor-root is not consulted to search commits; "
            "using --git-repo and the destino tree",
            file=sys.stderr,
        )
    # Pin the ref repo explicitly: the ref must resolve here, else topology is wrong.
    if (
        _run(["git", "rev-parse", "--verify", "--quiet", args.ref], git_repo)[
            "exit_code"
        ]
        != 0
    ):
        print(
            f"[landed] ERROR: ref '{args.ref}' does not resolve in {git_repo} "
            "(wrong --git-repo, or run `git fetch` first)",
            file=sys.stderr,
        )
        return EXIT_ARG

    dest_root, dest_err = _resolve_destino_root(args.project_root, args.workspace_root)
    if dest_root is None:
        print(
            f"[landed] NOTICE: backlog root unresolved ({dest_err}); degraded.",
            file=sys.stderr,
        )
        return EXIT_DEGRADED

    archive = dest_root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    try:
        content = archive.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"[landed] ERROR: cannot read archive {archive}: {exc}", file=sys.stderr)
        return EXIT_SELF_FAIL

    # WOT-2026-068k: patron de ids por-destino, fail-closed. Sin ticket_prefix
    # declarado el guard no decide politica de ids -- EXIT_DEGRADED (clase
    # link/topologia), nunca escanear con la lista cableada (invisible en
    # destinos no-WOT).
    alternation, prefix_err = resolve_ticket_alternation(dest_root)
    if alternation is None:
        print(f"[landed] ERROR: {prefix_err}", file=sys.stderr)
        return EXIT_DEGRADED
    bind_ticket_prefix(alternation)

    # WOT-2026-024c: compute the DENOMINATOR before auditing. `census` answers "how
    # many rows OUGHT to carry landing evidence", so ERROR=0 can be told apart from
    # "I skipped the rows that would have failed".
    audit_content = (
        _filtered_archive_content(content, set(only_ids))
        if only_ids is not None
        else content
    )
    census = census_archived(audit_content)
    pairs = parse_archived_commits(audit_content)
    # WOT-2026-062d: audit each pair against the root that holds its object (motor
    # first, destino second), like the other 3 call-sites (agent_controller.py:4421-4429).
    # Under the old fixed-root audit a destino-citing row answered WARN forever.
    by_home: dict[Path, list[tuple[str, str]]] = {}
    for ticket_id, sha in pairs:
        home = _pair_home_root(sha, dest_root, git_repo)
        by_home.setdefault(home, []).append((ticket_id, sha))

    results: list[dict] = []
    for home, home_pairs in by_home.items():
        siblings = [r for r in (git_repo, dest_root) if r != home]
        other = siblings[0] if siblings else None
        results.extend(
            audit(
                home_pairs,
                args.ref,
                home,
                other_repo=other,
                subject_certifies=only_ids is None,
            )
        )

    roots = {"MOTOR_ROOT": motor_root, "DESTINO_ROOT": dest_root, "GIT_REPO": git_repo}
    counts = {
        v: sum(1 for r in results if r["verdict"] == v)
        for v in (OK, OK_BY_SUBJECT, PENDING_GROUPED_PUSH, ERROR, WARN)
    }
    # Only ERROR blocks. PENDING_GROUPED_PUSH is the expected pre-push state (022x).
    errors = [r for r in results if r["verdict"] == ERROR]
    unproven = (
        _unproven_only_ids(audit_content, only_ids, census, results)
        if only_ids is not None
        else []
    )

    if args.json:
        payload = {
            "schema": SCHEMA_VERSION,
            "ref": args.ref,
            "audited": len(results),
            "census": census,
            "counts": counts,
            "results": results,
        }
        if only_ids is not None:
            payload["only_ids"] = only_ids
            payload["unproven"] = [
                {"ticket_id": ticket_id, "reason": reason}
                for ticket_id, reason in unproven
            ]
        print(_relativize(json.dumps(payload, indent=2, ensure_ascii=False), roots))
    else:
        _print_text_report(results, counts, census, args.ref)

    for ticket_id, reason in unproven:
        print(
            f"[landed] UNPROVEN: {ticket_id} -- {reason}",
            file=sys.stderr,
        )

    if errors:
        print(
            f"[landed] FAIL: {len(errors)} recorded close(s) did NOT land in {args.ref}",
            file=sys.stderr,
        )
        return EXIT_VERDICT_ERROR
    if unproven:
        print(
            f"[landed] FAIL: {len(unproven)} requested ticket(s) have no landing proof",
            file=sys.stderr,
        )
        return EXIT_SKIPPED_REQUIRED
    # DoD-2: ERROR=0 is a legitimate exit 0 ONLY if the denominator is clean. A row the
    # guard silently skipped (required, no evidence) makes exit 0 a false green.
    if census["skipped_required"] > 0:
        print(
            f"[landed] FAIL: {census['skipped_required']} required row(s) "
            f"(terminal + code/mixed) carry NO commit evidence -- the guard cannot "
            f"confirm they landed. Tickets: {', '.join(census['skipped_required_tickets'])}",
            file=sys.stderr,
        )
        return EXIT_SKIPPED_REQUIRED
    # WOT-2026-043t: same family -- evidence exists but the guard cannot see it, so
    # exit 0 would be a false green. Measured 2026-08-03: the malformed row vanished
    # from all four counters while the guard still printed ERROR=0.
    malformed = census.get("malformed_evidence_tickets", [])
    if malformed:
        print(
            f"[landed] FAIL: {len(malformed)} row(s) carry commit evidence but NO "
            f"terminal state -- invisible to the census, so exit 0 would be a false "
            f"green. Tickets: {', '.join(malformed)}",
            file=sys.stderr,
        )
        return EXIT_MALFORMED_EVIDENCE
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
