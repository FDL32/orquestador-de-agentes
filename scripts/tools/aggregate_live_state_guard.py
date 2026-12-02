"""Aggregate per-worker WOT-2026-176h live-state census files."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def aggregate_live_state_guard(input_dir: Path, output: Path) -> dict[str, Any]:
    """Merge worker JSON files into one deterministic census.

    Before: ``input_dir`` contains zero or more ``worker-*.json`` files.
    During: read valid worker payloads, merge entries, and deduplicate by
    ``(attribution, path)`` while retaining the first worker's evidence.
    After: write and return one aggregate JSON object.
    """
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    workers: list[str] = []
    for source in sorted(input_dir.glob("worker-*.json")):
        if source == output:
            continue
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
            worker_id = str(payload.get("worker_id", source.stem))
            raw_entries = payload.get("entries", [])
            if not isinstance(raw_entries, list):
                continue
            workers.append(worker_id)
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                attribution = str(entry.get("attribution", ""))
                path = str(entry.get("path", ""))
                if attribution and path:
                    entries.setdefault((attribution, path), dict(entry))
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
            continue

    result: dict[str, Any] = {
        "workers": sorted(set(workers)),
        "entries": list(entries.values()),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return result


def _parse_args() -> argparse.Namespace:
    """Parse the standalone aggregator command line."""
    default_dir = (
        Path(__file__).resolve().parents[2]
        / ".agent"
        / "runtime"
        / "pytest-safe"
        / "live_state_guard"
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=default_dir)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output is None:
        args.output = args.input_dir / "aggregate.json"
    return args


def main() -> int:
    """Aggregate worker files and return a process status.

    Before: command-line paths have been parsed by ``_parse_args``.
    During: execute the deterministic merge.
    After: return zero after writing the aggregate artifact.
    """
    args = _parse_args()
    aggregate_live_state_guard(args.input_dir, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
