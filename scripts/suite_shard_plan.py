"""Capture a live pytest census and build a deterministic shard plan.

The capture boundary is intentionally separate from :func:`plan_shards`.
Capture is allowed to inspect Git and pytest; planning is a pure operation over
already captured nodeids and the advisory 370a duration manifest.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path


SERIAL_HERMETICITY = "desconocido"
KNOWN_HERMETICITY = frozenset({"declarado", "medido"})


class CaptureError(RuntimeError):
    """Raised when the live collect-only census cannot be trusted."""


def _normalise_nodeid(nodeid: str) -> str:
    """Return the stable pytest spelling used in the collection hash.

    Before: ``nodeid`` is one non-empty line emitted by pytest collection.
    During: whitespace is trimmed and Windows separators are normalised in the
        path only. The bars of a parameter are part of its name: changing them
        made one test of ``reports\\`` and ``reports//`` (WOT-2026-370t).
    After: the same logical nodeid has one portable representation.
    """
    path, separator, name = nodeid.strip().partition("::")
    return path.replace("\\", "/") + separator + name


def collection_hash(nodeids: Sequence[str]) -> str:
    """Hash the sorted nodeid set used by the composite seal.

    Before: ``nodeids`` is the live collection or a shard subset.
    During: duplicate identities are removed and the remaining identities are
        encoded canonically as UTF-8 JSON.
    After: a deterministic SHA-256 hexadecimal digest is returned.
    """
    values = sorted({_normalise_nodeid(value) for value in nodeids if value})
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_collect_only(stdout: str) -> list[str]:
    """Extract nodeids from pytest's quiet collect-only output."""
    nodeids: list[str] = []
    for raw_line in stdout.splitlines():
        line = _normalise_nodeid(raw_line)
        if (
            not line
            or line.startswith("=")
            or line.startswith("WARNING")
            or line.endswith(" collected")
            or line.endswith(" tests collected")
            or " warnings in " in line
        ):
            continue
        if "::" in line:
            nodeids.append(line)
    repeated = sorted(name for name, times in Counter(nodeids).items() if times > 1)
    if repeated:
        raise CaptureError(
            f"collect-only returned duplicate nodeids: {len(repeated)}, "
            f"starting with {', '.join(repeated[:3])}"
        )
    return sorted(nodeids)


def capture(
    project_root: Path,
    pytest_args: Sequence[str],
    *,
    interpreter: str | None = None,
) -> dict[str, object]:
    """Capture HEAD and one live collect-only census with exact gate arguments.

    Before: ``project_root`` is the delivery repository and ``pytest_args`` are
        the already-normalised arguments used by the gate, including its
        marker expression.
    During: resolve HEAD once, then invoke ``pytest --collect-only`` once with
        those arguments unchanged.
    After: return the captured HEAD, nodeids, arguments, command and collection
        hash; any incomplete capture raises :class:`CaptureError`.
    """
    root = Path(project_root).resolve()
    args = list(pytest_args)
    head_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607 - fixed Git command
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    head = head_result.stdout.strip()
    if head_result.returncode != 0 or not head:
        raise CaptureError("unable to capture HEAD before collect-only")

    # ``-q`` is a collector-output modifier, not a gate argument. Without it
    # pytest 9 emits the hierarchical collection tree rather than one nodeid
    # per line, which makes the capture parser fail closed with an empty census.
    command = [
        interpreter or sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        *args,
    ]
    result = subprocess.run(  # noqa: S603 - interpreter and args are explicit
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        suffix = f": {detail[-1]}" if detail else ""
        raise CaptureError(f"collect-only failed with exit {result.returncode}{suffix}")
    nodeids = _parse_collect_only(result.stdout)
    if not nodeids:
        output = result.stdout.strip().splitlines()
        # Exit 0 with output is a format we cannot read, not an empty suite.
        suffix = (
            f": unreadable output, {len(output)} lines, starts with "
            f"{' | '.join(output[:3])[:300]!r}"
            if output
            else ""
        )
        raise CaptureError(f"collect-only returned no nodeids{suffix}")
    return {
        "head_sha": head,
        "nodeids": nodeids,
        "pytest_args": args,
        "command": command,
        "collection_hash": collection_hash(nodeids),
    }


def _manifest_entries(durations: object) -> dict[str, dict[str, object]]:
    """Normalise supported duration-manifest shapes without performing I/O."""
    if isinstance(durations, Mapping) and isinstance(durations.get("ficheros"), list):
        raw_entries = durations["ficheros"]
    elif isinstance(durations, Mapping):
        raw_entries = [
            {
                "file": name,
                **(value if isinstance(value, Mapping) else {"duration_s": value}),
            }
            for name, value in durations.items()
        ]
    elif isinstance(durations, Sequence) and not isinstance(durations, (str, bytes)):
        raw_entries = durations
    else:
        raise TypeError("durations must be a mapping or a sequence of manifest entries")

    entries: dict[str, dict[str, object]] = {}
    for raw in raw_entries:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("file"), str):
            continue
        path = raw["file"].replace("\\", "/")
        entries[path] = dict(raw)
    return entries


def _duration_value(entry: Mapping[str, object]) -> float | None:
    value = entry.get("duration_s")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def _make_tasks(
    nodeids: list[str], entries: dict[str, dict[str, object]]
) -> tuple[list[tuple[str, list[str], float, str]], float]:
    """Group nodeids by file and resolve missing history to the median."""
    known_durations = [
        value
        for entry in entries.values()
        if (value := _duration_value(entry)) is not None
    ]
    median_duration = statistics.median(known_durations) if known_durations else 1.0
    by_file: dict[str, list[str]] = {}
    for nodeid in nodeids:
        file_name = nodeid.split("::", 1)[0].replace("\\", "/")
        by_file.setdefault(file_name, []).append(nodeid)

    tasks: list[tuple[str, list[str], float, str]] = []
    for file_name, file_nodeids in sorted(by_file.items()):
        entry = entries.get(file_name, {})
        duration = _duration_value(entry)
        hermeticity = entry.get("hermetico", SERIAL_HERMETICITY)
        if hermeticity not in KNOWN_HERMETICITY:
            hermeticity = SERIAL_HERMETICITY
        tasks.append(
            (
                file_name,
                file_nodeids,
                float(median_duration if duration is None else duration),
                str(hermeticity),
            )
        )
    return tasks, float(median_duration)


def _new_shard(index: int, mode: str) -> dict[str, object]:
    """Create an empty serialisable shard accumulator."""
    return {
        "index": index,
        "mode": mode,
        "files": [],
        "nodeids": [],
        "estimated_duration_s": 0.0,
    }


def _add_task(shard: dict[str, object], task) -> None:
    """Add one whole-file task to a shard accumulator."""
    file_name, file_nodeids, weight, _ = task
    shard["files"].append(file_name)
    shard["nodeids"].extend(file_nodeids)
    shard["estimated_duration_s"] += weight


def _assign_parallel_tasks(
    tasks: list[tuple[str, list[str], float, str]], shard_count: int, start_index: int
) -> list[dict[str, object]]:
    """Assign known-hermetic files to non-empty LPT bins."""
    target_count = min(max(shard_count - start_index, 1), len(tasks))
    mode = "serie" if shard_count == 1 else "paralelo"
    targets = [_new_shard(start_index + index, mode) for index in range(target_count)]
    for task in sorted(tasks, key=lambda item: (-item[2], item[0])):
        target = min(
            targets,
            key=lambda shard: (
                float(shard["estimated_duration_s"]),
                len(shard["files"]),
                int(shard["index"]),
            ),
        )
        _add_task(target, task)
    return targets


def _finalise_shards(shards: list[dict[str, object]]) -> list[dict[str, object]]:
    """Sort every shard's visible membership and normalise its estimate."""
    for shard in shards:
        shard["files"] = sorted(shard["files"])
        shard["nodeids"] = sorted(shard["nodeids"])
        shard["estimated_duration_s"] = float(shard["estimated_duration_s"])
    return shards


def plan_shards(
    collection: Sequence[str], durations: object, shard_count: int
) -> list[dict[str, object]]:
    """Assign collected tests with LPT while isolating unknown files in series.

    Before: ``collection`` is the complete collect-only nodeid set; ``durations``
        is an in-memory 370a manifest or path mapping; ``shard_count`` is
        positive.
    During: group nodeids by file, use the median known duration for missing
        history, place all unknown-hermetic files in one serial shard, and use
        longest-processing-time assignment for known-hermetic files.
    After: return non-empty deterministic shard dictionaries. No subprocess or
        filesystem access occurs in this function.
    """
    if isinstance(shard_count, bool) or shard_count < 1:
        raise ValueError("shard_count must be a positive integer")
    nodeids = sorted({_normalise_nodeid(value) for value in collection if value})
    if len(nodeids) != len(collection):
        raise ValueError("collection must contain unique non-empty nodeids")
    entries = _manifest_entries(durations)
    tasks, _median_duration = _make_tasks(nodeids, entries)
    serial_tasks = [task for task in tasks if task[3] == SERIAL_HERMETICITY]
    parallel_tasks = [task for task in tasks if task[3] != SERIAL_HERMETICITY]
    shards: list[dict[str, object]] = []
    if serial_tasks:
        serial = _new_shard(0, "serie")
        for task in serial_tasks:
            _add_task(serial, task)
        shards.append(serial)

    if parallel_tasks:
        shards.extend(_assign_parallel_tasks(parallel_tasks, shard_count, len(shards)))

    return _finalise_shards(shards)
