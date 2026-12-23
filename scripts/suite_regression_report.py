#!/usr/bin/env python3
"""WOT-2026-022q: read-only suite performance regression REPORT over run_history.

Named a *report*, not a *check_*: it NEVER blocks (exit 0 always, pattern
WOT-2026-022e), so a ``check_``/``validate_``/``guard_`` prefix would be a false
promise of a barrier -- the guard-wiring contract (WOT-2026-024u) reserves those
prefixes for wired barriers. This is an informative reporter, invoked on demand;
its post-suite wiring is a declared follow-up (see WOT-2026-022q contract).

Before: ``scripts/run_pytest_safe.py`` (WOT-2026-021w) appends per-run telemetry
to ``.agent/runtime/pytest-safe/run_history.jsonl`` (counts, ``duration_s``,
``top_slowest``, sha). Nobody compares consecutive runs, so a wall-clock
regression (a new slow test, a fixture that got pricier) stays invisible until
the suite "feels" slow. WOT-2026-021x designed the pilot comparison method.

During: parse the jsonl READ-ONLY, keep only COMPLETE (``args_mode=
default_discovery``, WOT-2026-044o) + ``level=all`` + ``status=finished``
+ NOT-failed records that carry a real ``duration_s``, compare the CURRENT (last
COMPLETE ``level=all``) run against the MEDIAN of the previous K comparable runs,
and emit
a classified WARN if the total duration or a ``top_slowest`` nodeid grew beyond a
configurable threshold. Corrupt lines, missing fields, ``dry-run`` rows and
failed runs are SKIPPED, never crash. No write, no mkdir: pure reader.

After: prints a report to stdout and ALWAYS exits 0 (informative, pattern
WOT-2026-022e): this NEVER blocks the suite. A ``dry-run`` or FAILED current run
suppresses the perf comparison (a red suite's wall-clock is not a valid
baseline) with an informative line, not a WARN. Raises nothing on bad input.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any


# WOT-2026-022q [PATH]: resolve independently from __file__ (scripts/ hangs off
# the project root) so this stays stdlib-only and never imports run_pytest_safe
# (which drags `from runtime.project_root import ...`, fragile via sys.path).
_HISTORY_RELATIVE_PATH = (
    Path(".agent") / "runtime" / "pytest-safe" / "run_history.jsonl"
)


def _resolve_project_root() -> Path:
    """Resolve the reporter root from the environment, then its own location.

    Before: the reporter needs a project root without importing the runner.
    During: ``AGENT_PROJECT_ROOT`` wins when non-empty; otherwise the motor root
        is derived from this file.
    After: returns an absolute path even when the configured root is absent or
        not yet created.
    """
    configured = os.environ.get("AGENT_PROJECT_ROOT", "").strip()
    if configured:
        try:
            return Path(configured).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            pass
    return Path(__file__).resolve().parent.parent


def _history_for_root(root: Path) -> Path:
    """Return the canonical history path for an already resolved root."""
    return root / _HISTORY_RELATIVE_PATH


_DEFAULT_HISTORY = _history_for_root(_resolve_project_root())


def _default_history() -> Path:
    """Resolve the default history at call time so environment overrides work."""
    return _history_for_root(_resolve_project_root())


def _declared_root_for_history(path: Path) -> Path:
    """Declare the root represented by a history path without filesystem I/O."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        resolved = Path(path).absolute()
    if resolved.parts[-4:] == (".agent", "runtime", "pytest-safe", "run_history.jsonl"):
        return resolved.parents[3]
    return resolved.parent


DEFAULT_WINDOW = 5
DEFAULT_THRESHOLD_PCT = 20.0
# Need at least this many comparable historic runs to form a stable median.
MIN_HISTORY = 3
# Per-nodeid comparison needs at least this many historic samples of that nodeid.
MIN_NODEID_SAMPLES = 3


def _iter_records(path: Path) -> list[dict[str, Any]]:
    """Read the jsonl READ-ONLY, skipping corrupt lines (never raises).

    Before: ``path`` may be absent, empty, or contain a half-written line (the
    collector appends concurrently). During: read text, parse line by line,
    dropping any line that is not a JSON object. After: returns the list of
    dict records (possibly empty); never raises on I/O or parse error.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue  # half-written / corrupt line -> skip, do not crash
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _is_failed(rec: dict[str, Any]) -> bool:
    """True if the run recorded failures or errors (unreliable wall-clock)."""
    return bool(rec.get("failed_count") or rec.get("errors"))


def _duration(rec: dict[str, Any]) -> float | None:
    """Return ``duration_s`` as a float, or None if absent/non-numeric."""
    val = rec.get("duration_s")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def _is_full_run(rec: dict[str, Any]) -> bool:
    """True if the record is a COMPLETE suite run, not a filtered one (044o).

    A run launched with a filter (``-k something``) executes a SUBSET of the suite
    but is recorded with ``level=all`` exactly like a complete one, so ``level``
    alone cannot tell them apart. ``args_mode`` can: the runner writes
    ``default_discovery`` when invoked with no explicit test arguments and
    ``explicit_args`` otherwise.

    Measured on the real history (498 records, 2026-07-31): over ``level=all`` +
    ``finished``, ``default_discovery`` n=304 with a passed median of 4618, versus
    ``explicit_args`` n=25 with a passed median of 1 -- effectively disjoint
    populations.

    DECLARED LIMIT, measured rather than assumed: this is an IMPERFECT PROXY.
    ``args_mode`` means "invoked without explicit arguments", which is not
    literally "complete": 1 of those 25 ``explicit_args`` rows WAS a complete run
    (passed=4396, 303.58s) launched explicitly, and this predicate discards it.
    The bias is SAFE BY CONSTRUCTION -- it drops complete runs, never admits
    filtered ones -- so it can only make the trigger stricter and can never
    manufacture a false green. A ``passed > N`` threshold would classify that row
    correctly but would expire on its own as the suite grows, which this repo
    forbids; a structural field does not.

    Single source of truth on purpose: BOTH ends of the comparison (the current
    run and the baseline history) route through this predicate, so they cannot
    drift apart and re-open the defect through the half nobody filtered.
    """
    return rec.get("args_mode") == "default_discovery"


def _is_comparable(rec: dict[str, Any]) -> bool:
    """A record usable as a green baseline with a measured duration."""
    return (
        _is_full_run(rec)
        and rec.get("level") == "all"
        and rec.get("status") == "finished"
        and not _is_failed(rec)
        and rec.get("exit_code", 0) == 0
        and _duration(rec) is not None
    )


def _xdist_signature(value: object) -> tuple[bool, str, int | None, str | None]:
    """Return the stable xdist identity used by the runner's history schema."""
    if not isinstance(value, dict):
        return False, "serial", None, None
    requested = bool(value.get("requested"))
    enabled = bool(value.get("enabled"))
    workers = value.get("workers") if isinstance(value.get("workers"), int) else None
    if isinstance(workers, bool):
        workers = None
    dist = value.get("dist") if isinstance(value.get("dist"), str) else None
    if dist not in {"serial", "loadfile"}:
        dist = "loadfile" if enabled else "serial"
    requested_value = value.get("requested_value")
    if not isinstance(requested_value, (str, type(None))):
        requested_value = None
    return requested, dist, workers, requested_value


def _same_interpreter(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Accept legacy rows, but never mix two declared interpreter kinds."""
    if "interpreter_kind" not in left or "interpreter_kind" not in right:
        return True
    return left.get("interpreter_kind") == right.get("interpreter_kind")


def _is_pair_comparable(current: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Check baseline eligibility against the current run's regimes."""
    return (
        _is_comparable(candidate)
        and _same_interpreter(current, candidate)
        and _xdist_signature(current.get("xdist"))
        == _xdist_signature(candidate.get("xdist"))
    )


def _current_metrics(current: dict[str, Any], window: int) -> str:
    """Publish the current row's timing, throughput, interpreter and window."""
    duration = _duration(current)
    passed = current.get("passed")
    if isinstance(passed, bool) or not isinstance(passed, (int, float)):
        passed_text = "unknown"
        ms_per_test = "unknown"
    elif passed <= 0 or duration is None:
        passed_text = str(passed)
        ms_per_test = "unknown"
    else:
        passed_text = str(passed)
        ms_per_test = f"{duration * 1000 / passed:.3f}"
    interpreter = current.get("interpreter_kind", "unknown")
    return (
        f"duration_s={duration:.2f}, passed={passed_text}, ms/test={ms_per_test}, "
        f"interpreter_kind={interpreter}, ventana={window}"
    )


def _current_comparison_issue(current: dict[str, Any]) -> str | None:
    """Explain why the newest row cannot be used as a comparison current."""
    if current.get("status") == "dry-run":
        return (
            "la ultima corrida level=all es dry-run -> comparacion omitida; "
            "denominador=0 corridas comparadas"
        )
    if current.get("status") != "finished":
        return (
            f"la ultima corrida level=all tiene status={current.get('status')!r} "
            "-> comparacion omitida; denominador=0 corridas comparadas"
        )
    if _is_failed(current) or current.get("exit_code", 0) != 0:
        return (
            "la ultima corrida level=all FALLO (failed/errors o exit_code != 0) "
            "-> WARN de rendimiento SUPRIMIDO (un suite en rojo no es baseline valido); "
            "denominador=0 corridas comparadas"
        )
    if _duration(current) is None:
        return (
            "la ultima corrida level=all no tiene duration_s -> omitida; "
            "denominador=0 corridas comparadas"
        )
    return None


def _nodeid_seconds(rec: dict[str, Any]) -> dict[str, float]:
    """Map nodeid -> seconds from a record's ``top_slowest`` (robust to shape)."""
    out: dict[str, float] = {}
    top = rec.get("top_slowest")
    if not isinstance(top, list):
        return out
    for entry in top:
        if not isinstance(entry, dict):
            continue
        nodeid = entry.get("nodeid")
        secs = entry.get("seconds")
        if isinstance(nodeid, str) and isinstance(secs, (int, float)):
            # A nodeid can appear twice (setup+call+teardown rows); keep the max.
            out[nodeid] = max(out.get(nodeid, 0.0), float(secs))
    return out


def _file_seconds(rec: dict[str, Any]) -> dict[str, float]:
    """Map file -> seconds from a record's ``top_files`` (robust to shape).

    WOT-2026-393j: mirrors ``_nodeid_seconds`` but keys off ``top_files``
    (WOT-2026-109a, aggregated per test FILE) instead of ``top_slowest``.
    ``top_files`` is absent on pre-109a records -- that is the real shape of an
    old run, not a malformed one -- so a missing/non-list field returns {}
    rather than raising, letting the caller treat it as zero samples.
    """
    out: dict[str, float] = {}
    top = rec.get("top_files")
    if not isinstance(top, list):
        return out
    for entry in top:
        if not isinstance(entry, dict):
            continue
        file_ = entry.get("file")
        secs = entry.get("seconds")
        if isinstance(file_, str) and isinstance(secs, (int, float)):
            out[file_] = max(out.get(file_, 0.0), float(secs))
    return out


def _check_file_budgets(
    current: dict[str, Any], history: list[dict[str, Any]], threshold_pct: float
) -> list[str]:
    """WARN strings for each current ``top_files`` entry that regressed (393j).

    Per-FILE counterpart of ``_check_nodeids``, over the SAME comparable
    ``history`` window the caller already built for the total-duration check
    (ficha DoD b: same window). A file with fewer than ``MIN_NODEID_SAMPLES``
    historic samples -- including every file on a history with no ``top_files``
    at all (ficha risk: absent on old runs) -- is skipped, degrading silently
    instead of emitting a false WARN or raising.
    """
    warns: list[str] = []
    cur_map = _file_seconds(current)
    for file_, cur_secs in sorted(cur_map.items(), key=lambda kv: -kv[1]):
        samples = [s for r in history if (s := _file_seconds(r).get(file_)) is not None]
        if len(samples) < MIN_NODEID_SAMPLES:
            continue  # not enough history for this file to judge
        baseline = statistics.median(samples)
        delta = _pct_delta(cur_secs, baseline)
        if delta is not None and delta > threshold_pct:
            warns.append(
                f"WARN [file] {file_}: {cur_secs:.2f}s vs median "
                f"{baseline:.2f}s (+{delta:.1f}% > {threshold_pct:.0f}%)"
            )
    return warns


def _pct_delta(current: float, baseline: float) -> float | None:
    """Percentage growth of ``current`` over ``baseline`` (None if baseline<=0)."""
    if baseline <= 0:
        return None
    return (current - baseline) / baseline * 100.0


def _check_total_duration(
    current: dict[str, Any], history: list[dict[str, Any]], threshold_pct: float
) -> str | None:
    """WARN string if the current total duration regressed vs the median."""
    cur = _duration(current)
    if cur is None:
        return None
    baseline = statistics.median([_duration(r) for r in history])  # type: ignore[misc]
    delta = _pct_delta(cur, baseline)
    if delta is not None and delta > threshold_pct:
        return (
            f"WARN [total] duration {cur:.1f}s vs median {baseline:.1f}s "
            f"(+{delta:.1f}% > {threshold_pct:.0f}%)"
        )
    return None


def _check_nodeids(
    current: dict[str, Any], history: list[dict[str, Any]], threshold_pct: float
) -> list[str]:
    """WARN strings for each current top_slowest nodeid that regressed."""
    warns: list[str] = []
    cur_map = _nodeid_seconds(current)
    for nodeid, cur_secs in sorted(cur_map.items(), key=lambda kv: -kv[1]):
        samples = [
            s for r in history if (s := _nodeid_seconds(r).get(nodeid)) is not None
        ]
        if len(samples) < MIN_NODEID_SAMPLES:
            continue  # not enough history for this nodeid to judge
        baseline = statistics.median(samples)
        delta = _pct_delta(cur_secs, baseline)
        if delta is not None and delta > threshold_pct:
            warns.append(
                f"WARN [test] {nodeid}: {cur_secs:.2f}s vs median "
                f"{baseline:.2f}s (+{delta:.1f}% > {threshold_pct:.0f}%)"
            )
    return warns


def analyze(
    records: list[dict[str, Any]], window: int, threshold_pct: float
) -> tuple[list[str], str]:
    """Compare the current level=all run against the median of the prior K.

    Before: ``records`` is the parsed jsonl (any order preserved as on disk).
    During: locate the current run, gate on dry-run/failed/insufficient-history,
    then run the total-duration and per-nodeid comparisons. After: returns
    ``(warnings, info)`` -- ``warnings`` is a possibly-empty list of classified
    WARN lines; ``info`` is a single human line describing what happened. Never
    raises.
    """
    # WOT-2026-044o: BOTH ends of the comparison are restricted to COMPLETE runs.
    # Filtering only the baseline would leave the defect alive through the other
    # half: the CURRENT run could still be a filtered one whose 27s wall-clock
    # silently declares the suite within budget.
    all_level_all = [r for r in records if r.get("level") == "all"]
    level_all = [r for r in all_level_all if _is_full_run(r)]
    dropped = len(all_level_all) - len(level_all)
    if not all_level_all:
        return (
            [],
            "sin corridas level=all en run_history -> nada que comparar; "
            "denominador=0 corridas comparadas",
        )
    if not level_all:
        # NEVER fall back to the unfiltered list: that IS the bug this closes.
        return [], (
            f"sin corridas COMPLETAS en run_history ({dropped} filtrada(s) "
            f"descartada(s)) -> disparador NO VERIFICABLE; "
            "denominador=0 corridas comparadas"
        )

    current = level_all[-1]
    current_issue = _current_comparison_issue(current)
    if current_issue:
        return [], current_issue

    # Comparable history = prior green level=all runs, excluding the current one.
    history = [r for r in level_all[:-1] if _is_pair_comparable(current, r)][-window:]
    if len(history) < MIN_HISTORY:
        current_regime = _xdist_signature(current.get("xdist"))
        if current_regime[1] == "loadfile" and not history:
            return [], (
                "sin linea base paralela comparable para la ultima corrida "
                "loadfile; las corridas serie no se usan como baseline; "
                "denominador=0 corridas comparadas"
            )
        return [], (
            f"historico comparable insuficiente ({len(history)} < {MIN_HISTORY}) "
            f"-> se necesitan mas corridas verdes level=all; "
            f"denominador={len(history)} corridas comparadas"
        )

    warns: list[str] = []
    total = _check_total_duration(current, history, threshold_pct)
    if total:
        warns.append(total)
    warns.extend(_check_nodeids(current, history, threshold_pct))
    warns.extend(_check_file_budgets(current, history, threshold_pct))

    sha = str(current.get("tested_commit_sha") or "?")[:10]
    # WOT-2026-043l: publish the denominator. A report that does not say how many
    # rows it compared and how many it dropped is indistinguishable from one that
    # looked at nothing.
    denom = (
        f"{len(history)} corridas completas, "
        f"denominador={len(history)} corridas comparadas"
    )
    if dropped:
        denom += f", {dropped} filtrada(s) descartada(s)"
    if warns:
        info = (
            f"regresion(es) de rendimiento detectada(s) @ {sha} vs mediana de "
            f"{denom} (umbral {threshold_pct:.0f}%); "
            f"{_current_metrics(current, len(history))}"
        )
    else:
        info = (
            f"sin regresion @ {sha} vs mediana de {denom} (umbral {threshold_pct:.0f}%); "
            f"{_current_metrics(current, len(history))}"
        )
    return warns, info


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. ALWAYS returns 0 (informative, never blocks)."""
    parser = argparse.ArgumentParser(
        description=(
            "Check de regresion de rendimiento de la suite (read-only, "
            "informativo). NUNCA bloquea: exit 0 siempre (WOT-2026-022q)."
        )
    )
    parser.add_argument(
        "--history",
        type=Path,
        default=None,
        help="Ruta a run_history.jsonl (default: .agent/runtime/pytest-safe/).",
    )
    parser.add_argument(
        "--window",
        type=int,
        default=DEFAULT_WINDOW,
        help=f"K corridas para la mediana (default {DEFAULT_WINDOW}).",
    )
    parser.add_argument(
        "--threshold-pct",
        type=float,
        default=DEFAULT_THRESHOLD_PCT,
        help=f"Umbral de crecimiento en %% (default {DEFAULT_THRESHOLD_PCT}).",
    )
    args = parser.parse_args(argv)
    args.history = _default_history() if args.history is None else args.history
    declared_root = _declared_root_for_history(args.history)
    print(f"[suite-regression] RAIZ RESUELTA: {declared_root}")

    if not args.history.exists():
        print(
            f"[suite-regression] run_history ausente ({args.history}) -> nada que hacer"
        )
        print("[suite-regression] denominador: 0 corridas comparadas")
        return 0

    records = _iter_records(args.history)
    if not records:
        print("[suite-regression] run_history vacio o ilegible -> nada que hacer")
        print("[suite-regression] denominador: 0 corridas comparadas")
        return 0

    warns, info = analyze(records, args.window, args.threshold_pct)
    print(f"[suite-regression] {info}")
    for w in warns:
        print(f"[suite-regression] {w}")
    return 0  # never blocks


if __name__ == "__main__":
    sys.exit(main())
