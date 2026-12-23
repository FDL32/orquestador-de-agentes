#!/usr/bin/env python3
"""Compare two pytest-safe measurements without accepting silent drift."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Mapping
from pathlib import Path


# Support the production invocation ``python /path/to/this/script.py`` from a
# foreign cwd, which does not put the repository root on ``sys.path``.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_RUNNER = importlib.import_module("scripts.run_pytest_safe")
_validate_shard_results = _RUNNER._validate_shard_results
collection_hash = _RUNNER.collection_hash


def _load_measurement(source: Mapping[str, object] | str | Path) -> dict[str, object]:
    """Load a summary or persisted telemetry JSON object.

    Before: *source* is a JSON path, telemetry directory, or already decoded
        mapping.
    During: resolves ``telemetry.json`` for directories and merges the nested
        telemetry projection when a last-run summary contains one.
    After: returns one dictionary or raises a descriptive input exception.
    """
    if isinstance(source, Mapping):
        payload = dict(source)
    else:
        path = Path(source)
        if path.is_dir():
            path = path / "telemetry.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"measurement must be a JSON object: {path}")
    nested = payload.get("telemetry")
    if isinstance(nested, Mapping):
        merged = dict(payload)
        merged.update(nested)
        payload = merged
    return payload


def _nodeids(payload: Mapping[str, object]) -> list[str] | None:
    """Return unique node-ids from the supported telemetry spellings."""
    values = payload.get("nodeids", payload.get("node_ids"))
    if not isinstance(values, list) or not all(
        isinstance(value, str) for value in values
    ):
        return None
    result = sorted(values)
    return result if len(result) == len(set(result)) and result else None


def _statuses(payload: Mapping[str, object]) -> dict[str, str] | None:
    """Return the complete per-test result map, if present."""
    values = payload.get("test_statuses", payload.get("statuses"))
    if not isinstance(values, Mapping):
        return None
    result = dict(values)
    if not all(
        isinstance(key, str) and isinstance(value, str) for key, value in result.items()
    ):
        return None
    return result


def _xdist_regime(payload: Mapping[str, object]) -> tuple[object, ...] | None:
    """Return requested/effective xdist configuration without file paths."""
    value = payload.get("xdist")
    if not isinstance(value, Mapping):
        return None
    requested = value.get("requested")
    requested_value = value.get("requested_value")
    enabled = value.get("enabled")
    workers = value.get("workers")
    dist = value.get("dist")
    if not isinstance(requested, bool) or not isinstance(enabled, bool):
        return None
    if requested_value is not None and not isinstance(requested_value, str):
        return None
    if workers is not None and (
        not isinstance(workers, int) or isinstance(workers, bool)
    ):
        return None
    if dist not in {"serial", "loadfile"}:
        return None
    return requested, requested_value, enabled, workers, dist


def _compare_result_fields(
    baseline: Mapping[str, object], candidate: Mapping[str, object]
) -> list[str]:
    """Compare scalar result outcome fields."""
    fields = ("status", "exit_code", "passed", "skipped", "failed_count", "errors")
    return [
        f"result differs: {field}"
        for field in fields
        if baseline.get(field) != candidate.get(field)
    ]


def _compare_identity(
    baseline: Mapping[str, object], candidate: Mapping[str, object]
) -> list[str]:
    """Compare HEAD, collection hash, and exact node-id membership."""
    reasons: list[str] = []
    left_nodes = _nodeids(baseline)
    right_nodes = _nodeids(candidate)
    left_hash = baseline.get("collection_hash")
    right_hash = candidate.get("collection_hash")
    if left_nodes is None or right_nodes is None:
        return ["collection/nodeids missing or invalid"]
    if not isinstance(left_hash, str):
        left_hash = collection_hash(left_nodes)
    if not isinstance(right_hash, str):
        right_hash = collection_hash(right_nodes)
    left_head = baseline.get("tested_commit_sha")
    right_exit = candidate.get("exit_code", 1)
    try:
        right_exit = int(right_exit)
    except (TypeError, ValueError):
        right_exit = 1
    validation_reason, _, _, _ = _validate_shard_results(
        set(left_nodes),
        str(left_head),
        left_hash,
        [
            {
                "head_sha": candidate.get("tested_commit_sha"),
                "collection_hash": right_hash,
                "nodeids": right_nodes,
                "collected": len(right_nodes),
                "failed_test_ids": [],
                "exit_code": right_exit,
            }
        ],
    )
    if validation_reason is not None:
        reasons.append(f"collection identity differs: {validation_reason}")
    if left_hash != right_hash:
        reasons.append("collection hash differs")
    return reasons


def compare_measurements(
    left: Mapping[str, object] | str | Path,
    right: Mapping[str, object] | str | Path,
    *,
    declared_parallel: tuple[int, str] | None = None,
) -> list[str]:
    """Return rejection reasons for any result, identity, status, or xdist drift.

    Before: *left* and *right* describe two runs of the same suite contract.
    During: reuses ``run_pytest_safe._validate_shard_results`` for HEAD,
        collection hash and exact node-id membership before comparing states.
    After: returns an empty list only when every required dimension agrees and,
        when declared, the right-hand measurement has the requested parallel
        regime while the left-hand measurement is serial.
    """
    baseline = _load_measurement(left)
    candidate = _load_measurement(right)
    reasons = _compare_result_fields(baseline, candidate)
    reasons.extend(_compare_identity(baseline, candidate))

    left_statuses = _statuses(baseline)
    right_statuses = _statuses(candidate)
    if left_statuses is None or right_statuses is None:
        reasons.append("per-test status missing or invalid")
    elif left_statuses != right_statuses:
        reasons.append("per-test status differs")

    left_xdist = _xdist_regime(baseline)
    right_xdist = _xdist_regime(candidate)
    if left_xdist is None or right_xdist is None:
        reasons.append("xdist requested/effective regime missing or invalid")
    elif left_xdist != right_xdist and declared_parallel is None:
        reasons.append("xdist requested/effective regime differs")

    if declared_parallel is not None:
        workers, dist = declared_parallel
        if left_xdist != (False, None, False, None, "serial"):
            reasons.append("declared comparison requires a serial left measurement")
        expected_right = (True, str(workers), True, workers, dist)
        if right_xdist != expected_right:
            reasons.append(
                f"declared parallel regime differs: expected {workers}:{dist}"
            )
        left_interpreter = baseline.get("interpreter_kind")
        right_interpreter = candidate.get("interpreter_kind")
        if not isinstance(left_interpreter, str) or not isinstance(
            right_interpreter, str
        ):
            reasons.append("interpreter_kind missing for declared comparison")
        elif left_interpreter != right_interpreter:
            reasons.append("interpreter_kind differs")

    return reasons


def main(argv: list[str] | None = None) -> int:
    """Compare two JSON paths and return 0 only for an exact match."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", help="baseline summary or telemetry directory")
    parser.add_argument("right", help="candidate summary or telemetry directory")
    parser.add_argument(
        "--expect-parallel",
        metavar="PROCESSES:DIST",
        default=None,
        help="Declare a serial-left/parallel-right comparison, e.g. 4:loadfile.",
    )
    args = parser.parse_args(argv)
    declared_parallel = None
    if args.expect_parallel is not None:
        try:
            raw_workers, dist = args.expect_parallel.split(":", 1)
            workers = int(raw_workers)
        except (TypeError, ValueError):
            print(
                "RECHAZADO: --expect-parallel debe tener la forma N:loadfile",
                file=sys.stderr,
            )
            return 2
        if workers < 2 or dist != "loadfile":
            print(
                "RECHAZADO: --expect-parallel solo admite N>=2:loadfile",
                file=sys.stderr,
            )
            return 2
        declared_parallel = (workers, dist)
    try:
        reasons = compare_measurements(
            args.left, args.right, declared_parallel=declared_parallel
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        print(f"RECHAZADO: medicion ilegible: {exc}", file=sys.stderr)
        return 2
    if reasons:
        print("RECHAZADO: divergencias detectadas")
        for reason in reasons:
            print(f"- {reason}")
        return 1
    print("OK: mediciones equivalentes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
