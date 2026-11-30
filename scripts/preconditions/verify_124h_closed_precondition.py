#!/usr/bin/env python3
"""Verify that WOT-2026-124h is present in a destination backlog archive.

Before: The caller provides the destination root containing the collaboration
archive.
During: The check reads ``.agent/collaboration/_archive/backlog_done.md``
without modifying the destination and searches for the exact ticket id.
After: Returns exit code 0 when the archived ticket is present; otherwise
returns exit code 1 and writes an explicit fail-closed diagnostic to stderr.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


TICKET_ID = "WOT-2026-124h"
ARCHIVE_RELATIVE_PATH = Path(".agent", "collaboration", "_archive", "backlog_done.md")


def check_archive(destination: Path) -> int:
    """Check the destination archive for the required closed ticket.

    Before: ``destination`` identifies the root of a destination workspace.
    During: Reads the archive as UTF-8 text and checks ticket-id presence.
    After: Returns 0 only for an archived ticket; all missing or unreadable
    archive states return 1 with a diagnostic on stderr.
    """
    archive_path = destination / ARCHIVE_RELATIVE_PATH
    try:
        archive_text = archive_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(
            f"FAIL CLOSED: cannot verify {TICKET_ID} in {archive_path}: {exc}",
            file=sys.stderr,
        )
        return 1

    if TICKET_ID not in archive_text:
        print(
            f"FAIL CLOSED: {TICKET_ID} is absent from {archive_path}",
            file=sys.stderr,
        )
        return 1

    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the destination archive check.

    Before: No external state is required.
    During: Defines one positional destination-root argument.
    After: Returns a parser whose invocation contract is explicit and stable.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "destination",
        type=Path,
        help="destination root containing .agent/collaboration/_archive/",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the fail-closed WOT-2026-124h archive precondition.

    Before: ``argv`` is either omitted for normal CLI use or supplied by a
    caller using the same parser contract.
    During: Parses arguments and delegates the read-only archive check.
    After: Returns the check's process exit code.
    """
    args = build_parser().parse_args(argv)
    return check_archive(args.destination)


if __name__ == "__main__":
    raise SystemExit(main())
