"""Parse the supported STATE.md projection dialects.

Before: callers provide the raw text of a ticket STATE.md projection.
During: the parser recognizes the measured machine, bold Markdown, plain
legacy, and heading dialects with independent field precedence.
After: callers receive an immutable ``StateProjection`` without filesystem
I/O, project-specific imports, or normalization of sentinel values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StateProjection:
    """Immutable ticket and status projection extracted from STATE.md.

    Before: a caller has parsed or unparsed STATE.md content.
    During: this value carries the independently resolved ticket and status.
    After: ``ticket`` and ``status`` are stable strings or ``None``.
    """

    ticket: str | None
    status: str | None


_ACTIVE_TICKET_RE = re.compile(r"^[ \t]*ACTIVE_TICKET:[ \t]*(\S+)")
_STATUS_RE = re.compile(r"^[ \t]*STATUS:[ \t]*(\S+)")
_PLAN_ACTIVE_RE = re.compile(r"^[ \t]*(?:-[ \t]*)?\*\*Plan Activo:\*\*(.*)$")
_ID_RE = re.compile(r"^[ \t]*(?:-[ \t]*)?\*\*ID:\*\*(.*)$")
_BOLD_STATUS_RE = re.compile(r"^[ \t]*(?:-[ \t]*)?\*\*Estado actual:\*\*(.*)$")
_PLAIN_STATUS_RE = re.compile(r"^[ \t]*(?:-[ \t]*)?Estado actual:(.*)$")
_STATE_HEADING_RE = re.compile(r"^[ \t]*#\s+State\s+-\s+(\S+)\s*$")


def _first_value(lines: list[str], pattern: re.Pattern[str], cleaner) -> str | None:
    """Return the first non-empty cleaned capture for a pattern.

    Before: ``lines`` contains normalized STATE.md lines and ``pattern`` has
    one capture group.
    During: each matching capture is cleaned and empty values are skipped.
    After: returns the first non-empty value or ``None``.
    """
    for line in lines:
        match = pattern.match(line)
        if match is None:
            continue
        value = cleaner(match.group(1))
        if value:
            return value
    return None


def _clean_markdown_value(value: str) -> str:
    """Remove Markdown emphasis markers from a captured value.

    Before: ``value`` is the raw capture from a bold STATE.md marker.
    During: all asterisks are removed and surrounding whitespace is stripped.
    After: returns the consumer-ready value, possibly empty.
    """
    return value.replace("*", "").strip()


def parse_state_projection(content: str) -> StateProjection:
    """Parse ticket and status fields from a STATE.md projection.

    Before: ``content`` is raw STATE.md text and may use LF, CRLF, or a BOM.
    During: machine fields take precedence over bold fields, plain fields, and
    the legacy heading independently for ticket and status.
    After: returns a ``StateProjection``; empty or absent fields are ``None``
    while non-empty sentinel values are returned unchanged.
    """
    normalized = content.removeprefix("\ufeff")
    lines = normalized.splitlines()

    ticket = _first_value(lines, _ACTIVE_TICKET_RE, str.strip)
    if ticket is None:
        ticket = _first_value(lines, _PLAN_ACTIVE_RE, _clean_markdown_value)
    if ticket is None:
        ticket = _first_value(lines, _ID_RE, _clean_markdown_value)
    if ticket is None:
        ticket = _first_value(lines, _STATE_HEADING_RE, str.strip)

    status = _first_value(lines, _STATUS_RE, str.strip)
    if status is None:
        status = _first_value(lines, _BOLD_STATUS_RE, _clean_markdown_value)
    if status is None:
        status = _first_value(lines, _PLAIN_STATUS_RE, str.strip)

    return StateProjection(ticket=ticket, status=status)
