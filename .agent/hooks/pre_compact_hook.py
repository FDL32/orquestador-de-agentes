#!/usr/bin/env python3
"""Keep the PreCompact stdout contract minimal and deterministic."""

from __future__ import annotations

import json
import sys
from contextlib import suppress


def main() -> None:
    """Drain the event payload and allow compaction to continue.

    Before (Pre-conditions):
        - stdin may be empty, malformed, undecodable, or unavailable.

    During (Process and Resources):
        - Drains stdin without parsing or otherwise depending on its content.
        - Emits the single canonical continuation field using ASCII JSON.

    After (Post-conditions and Errors):
        - Writes exactly ``{"continue": true}`` to stdout and exits with code 0.
        - Input and memory projection are never included in the output.
    """
    with suppress(Exception):
        sys.stdin.read()

    print(json.dumps({"continue": True}, ensure_ascii=True))
    sys.exit(0)


if __name__ == "__main__":
    main()
