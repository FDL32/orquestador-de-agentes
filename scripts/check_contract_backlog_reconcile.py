#!/usr/bin/env python3
"""WOT-2026-024e: fail-closed gate for ORPHAN FROZEN contracts.

A frozen contract in ticket_contracts.md with no row in the live backlog NOR the
archive is a formal (often DEC-accepted) decision that the batch -- which reads
only backlog.md -- can never execute. This gate lists such orphans and exits
non-zero. It is the vector that left WOT-2026-021a / WOT-2026-016a invisible to
scheduling.

Scope (WOT-2026-024e, CF-audit precise): a block is FROZEN iff its body carries a
``**status:** frozen`` marker (matched by word, some use a suffix). Blocks marked
only ``**Frozen at HEAD:**`` -- operational flight registrations that DO carry a
live row -- are OUT of scope by design; they are not DEC-frozen decisions pending
scheduling.

Identity: ``ticket_id:`` is the PRIMARY authority for a block's ticket; the
``## ... WOT-YYYY-NNNx`` header is a FALLBACK only when ticket_id is absent. The
body is never enumerated for WOT ids (that would match dependencies/citations).

Row resolution reuses check_backlog_contract._ticket_has_row -- the single source
of the two-layout (cell[0] archive / cell[1] live) exact-token scan.

Before: project root via --project-root or AGENT_PROJECT_ROOT (no cwd fallback).
During: parse ticket_contracts.md, cross-reference frozen ids vs backlog+archive.
After: exit 0 when zero orphans; exit 1 listing every orphan otherwise. Read-only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bus.state_machine import terminal_state_strings
from scripts.check_backlog_contract import _ticket_has_row, resolve_destino_root


# A block is frozen if its body declares `**status:** frozen` (value may carry a
# suffix, e.g. "frozen (adopted 020s)"), so match the word, not the whole cell.
_STATUS_FROZEN_RE = re.compile(r"\*\*status:\*\*\s*frozen", re.IGNORECASE)
_GENERIC_TICKET_ID_RE = re.compile(
    r"ticket_id:\s*\**\s*([A-Z]{2,5}-\d{4}-\w+)", re.IGNORECASE
)
_GENERIC_TICKET_RE = re.compile(r"[A-Z]{2,5}-\d{4}-\w+")
_STATUS_RE = re.compile(r"\*\*status:?\*\*:?\s*([A-Za-z_-]+)", re.IGNORECASE)


# WOT-2026-058p: AGENTS.md declara `WP-`/`WT-` como `legacy-compat` y dice que
# los consumidores DEBEN aceptarlos. Un destino que declara `ticket_prefix: WOT`
# tiene filas historicas con esos prefijos, asi que el patron por-destino los
# incluye SIEMPRE ademas del declarado. Medido 2026-08-22: sin esto, un contrato
# `frozen` con prefijo `WT-` era INVISIBLE para `find_frozen_ids` -- no se
# cruzaba contra el backlog y el gate salia VERDE sin haberlo mirado (falso
# cierre, no rechazo). NO se degrada al patron generico: un prefijo AJENO y
# no-legacy (p.ej. `CTL-`, de otro destino) sigue sin aparecer.
_LEGACY_COMPAT_PREFIXES = ("WP", "WT")


def _prefix_alternation(prefix: str) -> str:
    """Alternancia regex del prefijo declarado + los legacy-compat de AGENTS.md.

    Before: `prefix` es el `ticket_prefix` del destino (p.ej. "WOT").
    During: puro; deduplica conservando el orden y escapa cada alternativa.
    After: devuelve p.ej. `WOT|WP|WT`. Nunca lanza.
    """
    seen: list[str] = []
    for candidate in (prefix, *_LEGACY_COMPAT_PREFIXES):
        if candidate and candidate not in seen:
            seen.append(candidate)
    return "|".join(re.escape(c) for c in seen)


def _build_ticket_id_re(prefix: str) -> re.Pattern[str]:
    return re.compile(
        rf"ticket_id:\s*\**\s*((?:{_prefix_alternation(prefix)})-\d{{4}}-\w+)",
        re.IGNORECASE,
    )


def _build_ticket_re(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"(?:{_prefix_alternation(prefix)})-\d{{4}}-\w+")


def _extract_ticket_id(
    block: str,
    ticket_id_re: re.Pattern[str],
    ticket_re: re.Pattern[str],
) -> str | None:
    """Primary: the block's ``ticket_id:`` field. Fallback: the ticket id in the
    block's header line only. NEVER the body (dependencies would false-match)."""
    m = ticket_id_re.search(block)
    if m:
        return m.group(1)
    first_line = block.splitlines()[0] if block.splitlines() else ""
    hm = ticket_re.search(first_line)
    return hm.group(0) if hm else None


def find_frozen_ids(contracts_text: str, prefix: str | None = None) -> list[str]:
    """Return the ticket ids of every FROZEN contract block (deduped, ordered).

    The prefix determines which ticket ids are relevant (e.g. "WOT" for the
    motor's own workspace, "CTL" for a CTL destination).  When *prefix* is
    ``None`` (no destination link found), a generic pattern matching any valid
    ticket prefix is used -- fail-closed: we never silently skip contracts we
    cannot classify.
    """
    if prefix is not None:
        ticket_id_re = _build_ticket_id_re(prefix)
        ticket_re = _build_ticket_re(prefix)
    else:
        ticket_id_re = _GENERIC_TICKET_ID_RE
        ticket_re = _GENERIC_TICKET_RE
    ids: list[str] = []
    seen: set[str] = set()
    for block in re.split(r"(?m)^## ", contracts_text):
        if not _STATUS_FROZEN_RE.search(block):
            continue
        tid = _extract_ticket_id(block, ticket_id_re, ticket_re)
        if tid and tid not in seen:
            seen.add(tid)
            ids.append(tid)
    return ids


_CONTRACT_FILE_PATTERN = "TICKET_CONTRACT_*.md"


def _loose_contract_files(root: Path) -> list[Path]:
    """Loose contract files in ``.agent/planning/`` (outside the aggregate).

    Before: ``root`` is the destino root; the loose-files dir may not exist.
    During: pure glob, sorted for determinism. No I/O beyond the listing.
    After: returns the matching Paths; never raises.
    """
    d = root / ".agent" / "planning"
    if not d.exists():
        return []
    return sorted(d.glob(_CONTRACT_FILE_PATTERN))


def _loose_contract_ids(text: str, prefix: str | None) -> list[str]:
    """Ticket ids of every ``## `` block in a loose contract file.

    Same extraction discipline as the aggregate (``_extract_ticket_id``):
    ``ticket_id:`` is primary, the header line only as fallback, NEVER the
    body (dependencies/citations would false-match).
    """
    if prefix is not None:
        ticket_id_re = _build_ticket_id_re(prefix)
        ticket_re = _build_ticket_re(prefix)
    else:
        ticket_id_re = _GENERIC_TICKET_ID_RE
        ticket_re = _GENERIC_TICKET_RE
    ids: list[str] = []
    for block in re.split(r"(?m)^## ", text):
        tid = _extract_ticket_id(block, ticket_id_re, ticket_re)
        if tid and tid not in ids:
            ids.append(tid)
    return ids


def find_orphans(root: Path) -> list[str]:
    """Frozen contract ids that have no row in backlog.md nor the archive."""
    contracts = root / ".agent" / "planning" / "ticket_contracts.md"
    from scripts.prefix_resolver import resolve_prefix_for_destination

    prefix = resolve_prefix_for_destination(root)
    frozen: list[str] = []
    if contracts.exists():
        frozen = find_frozen_ids(contracts.read_text(encoding="utf-8-sig"), prefix)
    collab = root / ".agent" / "collaboration"
    backlog = collab / "backlog.md"
    archive = collab / "_archive" / "backlog_done.md"
    orphans = [
        tid
        for tid in frozen
        if not _ticket_has_row(tid, backlog) and not _ticket_has_row(tid, archive)
    ]
    for cfile in _loose_contract_files(root):
        for tid in _loose_contract_ids(cfile.read_text(encoding="utf-8-sig"), prefix):
            if (
                tid not in orphans
                and not _ticket_has_row(tid, backlog)
                and not _ticket_has_row(tid, archive)
            ):
                orphans.append(tid)
    return orphans

    """Frozen contract ids that have no row in backlog.md nor the archive."""
    contracts = root / ".agent" / "planning" / "ticket_contracts.md"
    if not contracts.exists():
        return []
    from scripts.prefix_resolver import resolve_prefix_for_destination

    prefix = resolve_prefix_for_destination(root)
    frozen = find_frozen_ids(contracts.read_text(encoding="utf-8-sig"), prefix)
    collab = root / ".agent" / "collaboration"
    backlog = collab / "backlog.md"
    archive = collab / "_archive" / "backlog_done.md"
    return [
        tid
        for tid in frozen
        if not _ticket_has_row(tid, backlog) and not _ticket_has_row(tid, archive)
    ]


def _collect_contract_blocks(
    blocks_by_id: dict[str, str],
    contracts_text: str,
    allowed_ids: set[str] | None = None,
) -> None:
    """Collect aggregate or loose contract blocks without overwriting existing ids.

    Before: ``blocks_by_id`` contains higher-precedence blocks and ``contracts_text``
    is one contract surface; ``allowed_ids`` optionally scopes loose ids.
    During: split ``## `` blocks and resolve ``ticket_id:`` before header fallback.
    After: mutate only the supplied map, preserving its existing entries.
    """
    for block in re.split(r"(?m)^## ", contracts_text):
        ticket_id = _extract_ticket_id(block, _GENERIC_TICKET_ID_RE, _GENERIC_TICKET_RE)
        if (
            ticket_id
            and ticket_id not in blocks_by_id
            and (allowed_ids is None or ticket_id in allowed_ids)
        ):
            blocks_by_id[ticket_id] = block


def find_required_terminal_errors(root: Path, ticket_ids: list[str]) -> list[str]:
    """Return named failures for requested contract blocks lacking terminal closure.

    Before: ``root`` identifies a destination and ``ticket_ids`` are explicitly
    archived ticket ids; missing contract files are treated as failures.
    During: read aggregate ``## `` blocks, resolve ``ticket_id:`` before header
    fallback, and require a canonical terminal status plus closure evidence.
    After: return deterministic per-ticket errors without writing any file.
    """
    contracts = root / ".agent" / "planning" / "ticket_contracts.md"
    blocks_by_id: dict[str, str] = {}
    if contracts.exists():
        _collect_contract_blocks(
            blocks_by_id, contracts.read_text(encoding="utf-8-sig")
        )
    for loose_contract in _loose_contract_files(root):
        loose_text = loose_contract.read_text(encoding="utf-8-sig")
        _collect_contract_blocks(
            blocks_by_id, loose_text, set(_loose_contract_ids(loose_text, None))
        )

    terminal_values = {
        normalized
        for value in terminal_state_strings(include_legacy=True)
        for normalized in (value.lower(), value.lower().replace("_", "-"))
    }
    errors: list[str] = []
    for ticket_id in ticket_ids:
        block = blocks_by_id.get(ticket_id)
        if block is None:
            errors.append(f"{ticket_id}: sin bloque de contrato")
            continue
        status_match = _STATUS_RE.search(block)
        status = status_match.group(1).lower() if status_match else None
        reasons: list[str] = []
        if status not in terminal_values:
            reasons.append(f"estado no-terminal ({status or 'ausente'})")
        if "closed:" not in block.lower() and "evidence:" not in block.lower():
            reasons.append("sin traza closed:/Evidence:")
        if reasons:
            errors.append(f"{ticket_id}: " + "; ".join(reasons))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed gate for orphan frozen contracts (WOT-2026-024e)."
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="repo_destino root (or set AGENT_PROJECT_ROOT). No cwd fallback.",
    )
    parser.add_argument(
        "--require-terminal-for",
        action="append",
        default=None,
        metavar="ID",
        help="require a terminal contract block and closed:/Evidence: trace for ID (repeatable)",
    )
    args = parser.parse_args(argv)

    root, root_error = resolve_destino_root(args.project_root)
    if root_error:
        print(f"[contract-reconcile] {root_error}", file=sys.stderr)
        return 2

    orphans = find_orphans(root)
    if orphans:
        print(
            f"[contract-reconcile] {len(orphans)} contract(s) (frozen aggregate or "
            f"loose fichero) with NO scheduling row (batch can never execute them):",
            file=sys.stderr,
        )
        for tid in orphans:
            print(f"  - {tid}", file=sys.stderr)
        print(
            "  Materialize a backlog.md row for each (human action; this gate never "
            "auto-writes the backlog).",
            file=sys.stderr,
        )
        orphan_failed = True
    else:
        orphan_failed = False

    required_errors = find_required_terminal_errors(
        root, args.require_terminal_for or []
    )
    if required_errors:
        print(
            "[contract-reconcile] required terminal contract check failed:",
            file=sys.stderr,
        )
        for error in required_errors:
            print(f"  - {error}", file=sys.stderr)

    if orphan_failed or required_errors:
        return 1

    print(
        "[contract-reconcile] OK: every contract (frozen aggregate or loose fichero) has a scheduling row"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
