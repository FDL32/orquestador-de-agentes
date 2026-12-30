"""Pytest configuration and fixtures."""

from __future__ import annotations

import base64
import contextlib
import faulthandler
import hashlib
import importlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest
from scripts.prefix_resolver import _GIT_REPO_SUBSTITUTING_ENV


# WOT-2026-201b c-02: pytest itself must not inherit another repository's Git
# identity before fixtures or test modules are imported. Keep the numbered
# config and ceiling variables intact; they do not substitute a repository.
for _git_environment_name in _GIT_REPO_SUBSTITUTING_ENV:
    os.environ.pop(_git_environment_name, None)


@pytest.fixture(autouse=True)
def _manager_mark_for_runner_harnesses(monkeypatch):
    """Keep runner harnesses focused on their own behavior.

    Before: a test invoking ``run_pytest_safe.main`` may inherit no manager
        mark from the host environment.
    During: install the declared mark for the duration of each test function.
    After: pytest restores the prior environment through ``monkeypatch``.
    """
    monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "test harness")


# WOT-2026-070o: Python-thread hang watchdog with a long native safety ceiling.
# The Python thread writes the per-test stack at N seconds; the native
# dump_traceback_later timer remains armed at 10 x N for GIL/lock deadlocks.
# The watchdog is cancelled and re-armed at test boundaries and after failures.
# Controlled by FAULTHANDLER_WATCHDOG_SECONDS; disabled by default to avoid
# spurious dumps in the real suite (DoD-6 STOP condition).


def _parallel_isolation_active() -> bool:
    """Return whether this process belongs to a rehearsal or is an xdist worker.

    WOT-2026-069k. Before: the environment is the one inherited at launch.
    During: a declared but blank ``PYTEST_SAFE_REHEARSAL_ROOT`` is rejected; it
        would otherwise run the serial route while claiming to be a rehearsal.
    After: ``False`` selects the historical serial behaviour everywhere below.
    """
    declared = os.environ.get("PYTEST_SAFE_REHEARSAL_ROOT")
    if declared is not None and not declared.strip():
        raise RuntimeError("PYTEST_SAFE_REHEARSAL_ROOT is declared but empty")
    return bool(declared or os.environ.get("PYTEST_XDIST_WORKER", "").strip())


# Decided once, at import: a test that patches the environment cannot flip the
# isolation regime of the process that is running it.
_PARALLEL_ISOLATION = _parallel_isolation_active()


def _parallel_env(name: str) -> str:
    """Return a rehearsal override, or ``""`` when the route is serial."""
    return os.environ.get(name, "").strip() if _PARALLEL_ISOLATION else ""


_SHARD_PROCESS_ROLE = (
    "worker"
    if os.environ.get("PYTEST_XDIST_WORKER")
    else _parallel_env("PYTEST_SAFE_PROCESS_ROLE") or "process"
)
# True for the controller and the workers of a parallel run, false for a pytest
# that one of their tests launches. That child keeps the historical heartbeat
# FILE NAME and state report, the contracts of tests/unit/test_heartbeat.py and
# of the --shards reader; its directory is never the canonical one.
_PARALLEL_RUN_MEMBER = _PARALLEL_ISOLATION and _SHARD_PROCESS_ROLE != "process"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# WOT-2026-021b: captured at import-time, BEFORE _project_temp_environment
# (session-scoped autouse fixture below) hijacks os.environ["TEMP"/"TMP"] to
# SESSION_RUNTIME_ROOT. pytest imports this module fully before collecting or
# running any fixture, so this is the real system temp, not the sandboxed one.
# WOT-2026-069k: a --shards child starts with TEMP already redirected to its
# private directory; its coordinator hands over the real one by name.
REAL_SYSTEM_TEMP = Path(
    os.environ.get("PYTEST_SAFE_SYSTEM_TEMP", "").strip()
    or os.environ.get("TEMP", os.environ.get("TMP", tempfile.gettempdir()))
).resolve()
_PROJECT_KEY = hashlib.sha256(str(PROJECT_ROOT).encode("utf-8")).hexdigest()[:10]


def _parallel_runtime_base() -> Path:
    """Return the directory that owns every runtime file of a parallel process.

    Before: ``_PARALLEL_ISOLATION`` is true. During: use the declared rehearsal
    root, or derive one from the real system temp for a plain xdist worker.
    After: return an absolute path, or raise if the declared one is relative.
    """
    declared = _parallel_env("PYTEST_SAFE_REHEARSAL_ROOT")
    if not declared:
        return REAL_SYSTEM_TEMP / f"orquestador-test-runtime-{_PROJECT_KEY}"
    if not Path(declared).is_absolute():
        raise RuntimeError("PYTEST_SAFE_REHEARSAL_ROOT must be an absolute path")
    return Path(declared).resolve()


def _runtime_output_dir(override: str, leaf: str, serial: Path) -> Path:
    """Resolve one runtime directory without ever leaking to the canonical one.

    WOT-2026-069k. Before: the regime is fixed. During: serial keeps ``serial``;
    a parallel process uses its override and, if a launcher dropped that
    variable, a directory under its own runtime base.
    After: no parallel process can resolve the canonical directory by omission.
    """
    if not _PARALLEL_ISOLATION:
        return serial
    declared = _parallel_env(override)
    return Path(declared).resolve() if declared else _parallel_runtime_base() / leaf


# Where the hang dump lands. Same directory and per-PID convention as the
# heartbeat, so a dead run leaves its position AND its stack side by side.
HEARTBEAT_RUNTIME_DIR = _runtime_output_dir(
    "PYTEST_SAFE_HEARTBEAT_DIR",
    "heartbeats",
    PROJECT_ROOT / ".agent" / "runtime" / "pytest-safe",
)
_watchdog_file = None

_watchdog_seconds: int | None = None
try:
    _watchdog_seconds = (
        int(os.environ.get("FAULTHANDLER_WATCHDOG_SECONDS", "0")) or None
    )
except (ValueError, TypeError):
    _watchdog_seconds = None
_watchdog_enabled = _watchdog_seconds is not None and hasattr(
    faulthandler, "dump_traceback_later"
)
_WATCHDOG_CEILING_FACTOR = 10
_WATCHDOG_THREAD_NAME = "pytest-hang-watchdog"
_watchdog_clock = time.monotonic
_watchdog_sleep = time.sleep
_watchdog_lock = threading.Lock()
_watchdog_thread: threading.Thread | None = None
_watchdog_armed_seconds: int | None = None
_watchdog_deadline: float | None = None
_watchdog_nodeid: str | None = None


def _arm_watchdog_ceiling_locked(seconds: int) -> None:
    """Arm the native watchdog ceiling while ``_watchdog_lock`` is held.

    Before: ``seconds`` is the per-test watchdog interval and the dump target
    is already available. During: arm one non-repeating native timer at the
    configured ceiling. After: the only call to ``dump_traceback_later`` has
    been made while the watchdog lock was held.
    """
    faulthandler.dump_traceback_later(
        seconds * _WATCHDOG_CEILING_FACTOR,
        repeat=False,
        file=_watchdog_file,
    )


def _cancel_watchdog() -> None:
    """Cancel the active watchdog and clear its current test state.

    Before: a test may have armed the Python watchdog and native ceiling.
    During: clear the deadline and nodeid under the shared lock, then cancel
    the native timer under that same lock. After: no test is considered armed.
    """
    if not _watchdog_enabled:
        return
    global _watchdog_armed_seconds, _watchdog_deadline, _watchdog_nodeid
    with _watchdog_lock:
        _watchdog_armed_seconds = None
        _watchdog_deadline = None
        _watchdog_nodeid = None
        with contextlib.suppress(Exception):
            faulthandler.cancel_dump_traceback_later()


def _watchdog_dump_target():
    """Return a durable file object for the hang dump, or ``None``.

    WOT-2026-070i: ``sys.stderr`` is NOT a valid target. ``faulthandler`` binds
    the file DESCRIPTOR when the timer is armed, and both pytest's capture and
    the canonical runner replace it, so the dump lands on a descriptor nobody
    reads. Measured A/B on the same child, same timing, only the target
    changing: ``sys.stderr`` -> 0 dumps, real file -> 1 dump. A hang dump that
    goes nowhere is worse than none: it reads as "no hang".

    The dump therefore goes next to the heartbeat, under the same per-PID
    naming, and is opened ONCE at import time so the descriptor is already
    valid when a timer fires.
    """
    global _watchdog_file
    if _watchdog_file is not None:
        return _watchdog_file
    try:
        filename = (
            f"hang-{_SHARD_PROCESS_ROLE}-{os.getpid()}.txt"
            if _PARALLEL_RUN_MEMBER
            else f"hang-{os.getpid()}.txt"
        )
        target = HEARTBEAT_RUNTIME_DIR / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        _watchdog_file = open(target, "w", encoding="utf-8", errors="backslashreplace")
    except Exception:
        _watchdog_file = None
    return _watchdog_file


def _format_watchdog_dump(nodeid: str | None, seconds: int) -> str:
    """Format the current Python thread stacks without reading source files.

    Before: ``nodeid`` identifies the test whose deadline expired and
    ``seconds`` is its configured interval. During: walk the current frames,
    excluding this watchdog thread, and render each frame from its code object.
    After: return the faulthandler-compatible text and release frame-related
    references before returning.
    """
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, whole_seconds = divmod(remainder, 60)
    lines = [
        f"Timeout ({hours}:{minutes:02d}:{whole_seconds:02d})!",
        f"Test: {nodeid}",
    ]
    current_ident = threading.get_ident()
    frames = sys._current_frames()
    frame = None
    code = None
    try:
        for ident, frame in frames.items():
            if ident == current_ident:
                continue
            lines.append(f"Thread 0x{ident:016x} (most recent call first):")
            while frame is not None:
                code = frame.f_code
                lines.append(
                    f'  File "{code.co_filename}", line {frame.f_lineno} '
                    f"in {code.co_name}"
                )
                frame = frame.f_back
    finally:
        frames.clear()
        del frames
        del frame
        del code
    return "\n".join(lines) + "\n"


def _watchdog_loop() -> None:
    """Persistently monitor the armed test and write its Python stack dump.

    Before: the daemon thread has been started by the first armed test.
    During: under the lock, rearm the native ceiling and capture any due dump;
    outside it, write and flush the captured text, then sleep until the next
    deadline or for at most the test interval. After: never return, and never
    let an exception escape the thread. The text is captured under the lock
    from the test armed at that instant, but slow I/O happens without the lock;
    therefore a late ``Test:`` line still identifies the test that timed out.
    """
    global _watchdog_deadline
    while True:
        wait_seconds = float(_watchdog_seconds or 1)
        with contextlib.suppress(Exception):
            dump_text = None
            with _watchdog_lock:
                seconds = _watchdog_armed_seconds
                if seconds is not None and _watchdog_file is not None:
                    _arm_watchdog_ceiling_locked(seconds)
                    wait_seconds = seconds
                    if _watchdog_deadline is not None:
                        remaining = _watchdog_deadline - _watchdog_clock()
                        if remaining <= 0:
                            _watchdog_deadline = None
                            dump_text = _format_watchdog_dump(_watchdog_nodeid, seconds)
                        else:
                            wait_seconds = max(0.01, min(seconds, remaining))
            if dump_text is not None:
                _watchdog_file.write(dump_text)
                _watchdog_file.flush()
        with contextlib.suppress(Exception):
            _watchdog_sleep(wait_seconds)


def _arm_watchdog(seconds: int) -> None:
    """Arm the Python watchdog and its long native ceiling for one test.

    Before: ``seconds`` is the configured interval and the test nodeid has
    already been set by the log-start hook. During: under the shared lock,
    record the deadline, arm the native ceiling, and lazily start one daemon
    watchdog thread. After: the test is armed, or the function has returned
    unchanged because the feature or destination is unavailable.
    """
    if not _watchdog_enabled:
        return
    target = _watchdog_dump_target()
    if target is None:
        return
    global _watchdog_armed_seconds, _watchdog_deadline, _watchdog_nodeid
    global _watchdog_thread
    with _watchdog_lock:
        _watchdog_armed_seconds = seconds
        _watchdog_deadline = _watchdog_clock() + seconds
        _watchdog_nodeid = _LIVE_STATE_CURRENT_NODEID
        _arm_watchdog_ceiling_locked(seconds)
        if _watchdog_thread is None or not _watchdog_thread.is_alive():
            thread = threading.Thread(
                target=_watchdog_loop,
                name=_WATCHDOG_THREAD_NAME,
                daemon=True,
            )
            with contextlib.suppress(Exception):
                thread.start()
                _watchdog_thread = thread


AGENT_DIR = PROJECT_ROOT / ".agent"
MAX_PATH_BUDGET = 240


def _resolve_test_runtime_root() -> Path:
    """Return the directory that holds every ``session_<pid>`` sandbox.

    WOT-2026-069k. Before: ``_PARALLEL_ISOLATION`` has fixed the regime.
    During: serial keeps the historical in-repository path. A rehearsal uses
        the root it was given; a plain xdist worker derives one from the real
        system temp. Both must be outside the repository, so that no sibling
        walking ``tests/`` can read a live sandbox, and within the path budget.
    After: return the root, or raise. There is no fallback to the serial path.
    """
    if not _PARALLEL_ISOLATION:
        return PROJECT_ROOT / "tests" / "sandbox" / "test_runtime"
    root = _parallel_runtime_base() / "sandbox" / "test_runtime"
    if PROJECT_ROOT in root.parents:
        raise RuntimeError(f"parallel test runtime must be outside the repo: {root}")
    used = len(str(root / f"session_{os.getpid()}" / "factory"))
    if used > MAX_PATH_BUDGET:
        raise RuntimeError(
            f"parallel test runtime exceeds its path budget: {used} > {MAX_PATH_BUDGET}"
        )
    return root


TEST_RUNTIME_ROOT = _resolve_test_runtime_root()
SESSION_RUNTIME_ROOT = TEST_RUNTIME_ROOT / f"session_{os.getpid()}"


# WOT-2026-370g: direct shard children opt into a per-worker state detector.
# The ordinary test process does not set this variable, so these hooks are
# inert for the serial suite and for existing xdist invocations.
_SHARD_STATE_REPORT = os.environ.get("PYTEST_SAFE_STATE_REPORT")


def _state_report_path(
    base: str | Path | None,
    *,
    process_role: str,
    worker_id: str | None,
    pid: int,
) -> str | None:
    """Return a collision-free state report path for one process."""
    if not base:
        return None
    if worker_id or process_role == "controller":
        path = Path(base)
        suffix = worker_id or process_role
        return str(path.with_name(f"{path.stem}-{suffix}-{pid}{path.suffix}"))
    return str(base)


_SHARD_STATE_REPORT = _state_report_path(
    _SHARD_STATE_REPORT,
    process_role=_SHARD_PROCESS_ROLE,
    worker_id=os.environ.get("PYTEST_XDIST_WORKER"),
    pid=os.getpid(),
)
_SHARD_STATE_ENV_NAMES = ("TMP", "TEMP", "TMPDIR", "PYTHONPATH", "COVERAGE_FILE")
_SHARD_STATE_BASELINES: dict[str, dict[str, object]] = {}
_SHARD_STATE_RECORDS: list[dict[str, object]] = []
# WOT-2026-069k: every subprocess of this session that would have inherited the
# xdist worker identity, with its nodeid. Travels in the state report.
_PYTEST_XDIST_INHERIT_ATTEMPTS: list[dict[str, object]] = []
# WOT-2026-069k: tests that left ``sys.path`` changed. ``loadfile`` deals whole
# files, so the change is undone before the next file: evidence, not a leak.
_SYS_PATH_RESTORED: list[dict[str, object]] = []
_SESSION_SYS_PATH: list[str] = []
_SYS_PATH_FILE = ""
# WOT-2026-370s: the directory of the session, contrasted when each file ends.
_SESSION_CWD = ""


def _isolate_sys_path_between_files(nodeid: str) -> None:
    """Start each file of a parallel run with the ``sys.path`` of the session.

    Before: ``nodeid`` is about to start; a previous file may have left entries.
    During: act only on a change of file. Within a file the path is shared, as
        in a serial run, because its own fixtures may depend on that.
    After: what a file adds never reaches another one. Serial runs are inert.
    """
    global _SESSION_CWD, _SYS_PATH_FILE
    file_name = nodeid.split("::", 1)[0]
    if not _PARALLEL_RUN_MEMBER or file_name == _SYS_PATH_FILE:
        return
    if _SYS_PATH_FILE:
        _restore_session_sys_path()
    else:
        _SESSION_SYS_PATH[:] = sys.path
        _SESSION_CWD = os.getcwd()
    if sys.path != _SESSION_SYS_PATH:
        # Checked, not assumed: what does reach another file is a leak.
        leak = {
            "kind": "sys.path",
            "from_file": _SYS_PATH_FILE,
            "before": list(_SESSION_SYS_PATH),
            "after": list(sys.path),
        }
        _SHARD_STATE_RECORDS.append({"nodeid": nodeid, "leaks": [leak]})
    _SYS_PATH_FILE = file_name


def _restore_session_sys_path() -> None:
    sys.path[:] = _SESSION_SYS_PATH


def _shard_state_snapshot() -> dict[str, object]:
    """Capture cwd, sys.path, and selected environment presence states.

    Before: the worker has been isolated by the shard coordinator.
    During: read only process-local state; environment evidence stores names
        and ``set``/``unset`` states, never variable values. ``sys.path`` is
        copied as it is: resolving its entries costs one disk access each, and
        only a difference needs it (``_resolved_sys_path``).
    After: return a serializable baseline or observation snapshot.
    """
    return {
        "cwd": str(Path.cwd().resolve()),
        "sys_path": [value for value in sys.path if value],
        "environment": {
            name: "set" if name in os.environ else "unset"
            for name in _SHARD_STATE_ENV_NAMES
        },
    }


def _resolved_sys_path(snapshot: dict[str, object]) -> list[str]:
    """Resolve the entries of a snapshot against the directory it was taken in.

    Before: ``snapshot`` comes from ``_shard_state_snapshot``. During: a relative
        entry is read from the directory of THAT moment, not from the current one.
    After: return absolute paths in the same order.
    """
    cwd = str(snapshot.get("cwd"))
    return [str(Path(cwd, value).resolve()) for value in snapshot.get("sys_path", [])]


def _shard_state_diff(
    before: dict[str, object], after: dict[str, object]
) -> list[dict[str, object]]:
    """Return leak records without exposing selected environment values."""
    leaks: list[dict[str, object]] = []
    if before.get("cwd") != after.get("cwd"):
        leaks.append(
            {"kind": "cwd", "before": before.get("cwd"), "after": after.get("cwd")}
        )
    if (before.get("cwd"), before.get("sys_path")) != (
        after.get("cwd"),
        after.get("sys_path"),
    ):
        old, new = _resolved_sys_path(before), _resolved_sys_path(after)
        if old != new:
            leaks.append({"kind": "sys.path", "before": old, "after": new})
    before_env = before.get("environment", {})
    after_env = after.get("environment", {})
    if isinstance(before_env, dict) and isinstance(after_env, dict):
        leaks.extend(
            {
                "kind": "environment",
                "name": name,
                "before": before_env.get(name),
                "after": after_env.get(name),
            }
            for name in _SHARD_STATE_ENV_NAMES
            if before_env.get(name) != after_env.get(name)
        )
    return leaks


def _write_shard_state_report() -> None:
    """Persist the complete worker detector report when a child opted in."""
    if not _SHARD_STATE_REPORT:
        return
    try:
        target = Path(_SHARD_STATE_REPORT)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "worker_id": os.environ.get("PYTEST_XDIST_WORKER", "master"),
            "pid": os.getpid(),
            "tests": _SHARD_STATE_RECORDS,
        }
        if _PARALLEL_ISOLATION:
            payload["worker_id"] = os.environ.get(
                "PYTEST_XDIST_WORKER", _SHARD_PROCESS_ROLE
            )
            payload["process_role"] = _SHARD_PROCESS_ROLE
            payload["runtime_root"] = str(TEST_RUNTIME_ROOT)
            payload["xdist_inherit_attempts"] = _PYTEST_XDIST_INHERIT_ATTEMPTS
            payload["sys_path_restored"] = _SYS_PATH_RESTORED
        target.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
    except (OSError, TypeError, ValueError):
        # The coordinator treats a missing/invalid report as a hard failure.
        return


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    """Check state before pytest restores fixtures and append worker evidence.

    A member of a parallel run looks again AFTER the fixtures were torn down and
    keeps only what survived: a ``monkeypatch.chdir`` is undone there and cannot
    reach the next test, so counting it would make every rehearsal fail. A
    surviving ``sys.path`` is published apart: it ends with the file
    (``_isolate_sys_path_between_files``). The record is filed after the
    fixtures: a test that replaces the list must not take its own evidence away.
    Serial records keep the resolved paths they always saved. A changed spelling
    of the session directory is restored without being reported as a leak.
    When a file ends, the directory must be the one of the session, whatever
    fixture moved it: ``loadfile`` gives the next file to this same process.
    """
    if not _SHARD_STATE_REPORT:
        yield
        return
    before = _SHARD_STATE_BASELINES.pop(item.nodeid, None)
    if before is None:
        before = _shard_state_snapshot()
    after = _shard_state_snapshot()
    leaks = _shard_state_diff(before, after)
    record = {
        "nodeid": item.nodeid,
        "baseline": before,
        "observed": after,
        "leaks": leaks,
    }
    if not _PARALLEL_RUN_MEMBER:
        # A serial run saves what it always saved: resolved paths.
        for name, photo in (("baseline", before), ("observed", after)):
            record[name] = {**photo, "sys_path": _resolved_sys_path(photo)}
        _SHARD_STATE_RECORDS.append(record)
        _write_shard_state_report()
        yield
        return
    yield
    _SHARD_STATE_RECORDS.append(record)
    if leaks:
        survived = _shard_state_diff(before, _shard_state_snapshot())
        leaks = [leak for leak in leaks if leak in survived]
        record["leaks"] = [leak for leak in leaks if leak["kind"] != "sys.path"]
        if len(record["leaks"]) != len(leaks):
            old = _resolved_sys_path(before)
            new = _resolved_sys_path(_shard_state_snapshot())
            _SYS_PATH_RESTORED.append(
                {
                    "nodeid": item.nodeid,
                    "added": sorted(set(new) - set(old)),
                    "entries_before": len(old),
                    "entries_after": len(new),
                }
            )
    file_name = item.nodeid.split("::", 1)[0]
    file_ends = nextitem is None or nextitem.nodeid.split("::", 1)[0] != file_name
    if file_ends and _SESSION_CWD and os.getcwd() != _SESSION_CWD:
        if Path.cwd().resolve() != Path(_SESSION_CWD).resolve():
            record["leaks"].append(
                {
                    "kind": "cwd_at_file_end",
                    "before": _SESSION_CWD,
                    "after": os.getcwd(),
                }
            )
        os.chdir(_SESSION_CWD)
    if record["leaks"]:
        _write_shard_state_report()
    else:
        # The report is rewritten whole on every call. Over thousands of tests
        # per worker that is quadratic, so a clean test keeps a minimal record
        # and is flushed by pytest_sessionfinish.
        del record["baseline"], record["observed"]


class LiveStateGuardError(RuntimeError):
    """Represent an unallowlisted live-state open in ``block`` mode.

    Before: block mode has classified one non-exempt live path.
    During: carry the path and attribution in the exception message.
    After: pytest reports the deliberate block without hiding internal errors.
    """


_LIVE_STATE_GUARD_OUTPUT_DIR = _runtime_output_dir(
    "PYTEST_SAFE_LIVE_STATE_GUARD_DIR",
    "live-state-guard",
    PROJECT_ROOT / ".agent" / "runtime" / "pytest-safe" / "live_state_guard",
)
_LIVE_STATE_GUARD_ALLOWLIST_PATH = (
    PROJECT_ROOT / "tests" / "live_state_guard_allowlist.txt"
)
_LIVE_STATE_GUARD_SYS_INSTALLED = "_codex_live_state_guard_installed"
_LIVE_STATE_GUARD_SYS_CLASSIFIER = "_codex_live_state_guard_classifier"
_LIVE_STATE_GUARD_SYS_OWNER = "_codex_live_state_guard_owner"
_LIVE_STATE_GUARD_MODE = "record"
_LIVE_STATE_CURRENT_NODEID: str | None = None
_LIVE_STATE_CURRENT_PHASE = "import"
_LIVE_STATE_CURRENT_EVAL = False
_LIVE_STATE_GUARD_REENTRANT = False
_LIVE_STATE_GUARD_SEEN: set[tuple[str, str]] = set()
_LIVE_STATE_GUARD_ENTRIES: dict[tuple[str, str], dict[str, object]] = {}


def _live_state_guard_normalize_path(value: object) -> str | None:
    """Normalize a path without filesystem queries.

    Before: ``value`` is the first argument of an ``open`` audit event.
    During: accept text and path-like values, then normalize their absolute
    spelling without resolving symlinks or calling ``stat``.
    After: return a case-normalized path string, or ``None`` for an fd or bad
    value.
    """
    if not isinstance(value, (str, os.PathLike)):
        return None
    try:
        raw = os.fspath(value)
        if not isinstance(raw, str):
            return None
        return os.path.normcase(os.path.abspath(raw)).rstrip(os.sep)
    except (OSError, TypeError, ValueError):
        return None


def _live_state_guard_prefix_match(path: str, root: str) -> bool:
    """Return whether ``path`` is ``root`` or a descendant without I/O.

    Before: both arguments are normalized absolute paths.
    During: compare their lexical common path only.
    After: return a deterministic prefix verdict; no filesystem call occurs.
    """
    try:
        return os.path.commonpath((path, root)) == root
    except (OSError, ValueError):
        return False


def _live_state_guard_find_agent_root() -> Path:
    """Find the active repository by walking upward for a ``.agent`` marker.

    Before: the process current directory is the pytest launch directory.
    During: inspect parent directory entries until the first ``.agent`` marker.
    After: return that repository root, falling back to ``PROJECT_ROOT``.
    """
    try:
        start = Path.cwd()
        for candidate in (start, *start.parents):
            if (candidate / ".agent").is_dir():
                return candidate
    except (OSError, RuntimeError):
        pass
    return PROJECT_ROOT


def _live_state_guard_read_allowlist() -> frozenset[str]:
    """Read allowlisted nodeids, ignoring comments and malformed lines.

    Before: the versioned allowlist may be absent during an isolated import.
    During: parse the nodeid before ``#`` from each non-comment line.
    After: return the nodeids usable by the block decision.
    """
    try:
        lines = _LIVE_STATE_GUARD_ALLOWLIST_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return frozenset()
    values = set()
    for line in lines.splitlines():
        content = line.split("#", 1)[0].strip()
        if content:
            values.add(content)
    return frozenset(values)


_LIVE_STATE_GUARD_AGENT_ROOT = _live_state_guard_find_agent_root()
_LIVE_STATE_GUARD_INCLUDED_ROOTS = tuple(
    root
    for root in (
        _live_state_guard_normalize_path(
            _LIVE_STATE_GUARD_AGENT_ROOT / ".agent" / "runtime" / "flight"
        ),
        _live_state_guard_normalize_path(Path.home() / ".t3" / "userdata" / "logs"),
        _live_state_guard_normalize_path(Path.home() / ".codex"),
    )
    if root is not None
)
_LIVE_STATE_GUARD_EXCLUDED_ROOTS = tuple(
    root
    for root in (
        _live_state_guard_normalize_path(PROJECT_ROOT),
        _live_state_guard_normalize_path(REAL_SYSTEM_TEMP),
        _live_state_guard_normalize_path(Path.home() / ".t3" / "worktrees"),
    )
    if root is not None
)
_LIVE_STATE_GUARD_ALLOWLIST = _live_state_guard_read_allowlist()


def _is_live_state_path(value: object) -> bool:
    """Classify a path against narrow live roots with exclusions first.

    Before: ``value`` is an audit-event path candidate.
    During: reject project/TEMP/worktree exclusions before included roots.
    After: return ``True`` only for the three declared state-root families.
    """
    path = _live_state_guard_normalize_path(value)
    if path is None:
        return False
    if any(
        _live_state_guard_prefix_match(path, root)
        for root in _LIVE_STATE_GUARD_EXCLUDED_ROOTS
    ):
        return False
    return any(
        _live_state_guard_prefix_match(path, root)
        for root in _LIVE_STATE_GUARD_INCLUDED_ROOTS
    )


def _live_state_guard_worker_id() -> str:
    """Return the xdist worker identity, or a stable single-process label."""
    return os.environ.get("PYTEST_XDIST_WORKER", "master") or "master"


def _live_state_guard_output_path(
    worker_id: str | None = None, output_dir: Path | None = None
) -> Path:
    """Return a unique ignored census path for one worker process.

    Before: ``worker_id`` is optional and ``output_dir`` is the runtime root.
    During: sanitize the worker label and add the process id.
    After: return one path that no other worker process should share.
    """
    worker = worker_id or _live_state_guard_worker_id()
    safe_worker = re.sub(r"[^A-Za-z0-9_.-]+", "_", worker) or "master"
    directory = output_dir or _LIVE_STATE_GUARD_OUTPUT_DIR
    return directory / f"worker-{safe_worker}-{os.getpid()}.json"


def _live_state_guard_attribution() -> str:
    """Return the current nodeid or an explicit lifecycle phase label."""
    return _LIVE_STATE_CURRENT_NODEID or _LIVE_STATE_CURRENT_PHASE or "session-setup"


def _write_live_state_guard_census(entry: dict[str, object]) -> None:
    """Persist this worker's deduplicated census entry, fail-open.

    Before: ``entry`` is a newly discovered live-state access.
    During: write the complete per-worker JSON while the reentry flag is set.
    After: the runtime census is updated when possible; write errors are inert.
    """
    global _LIVE_STATE_GUARD_REENTRANT
    if _LIVE_STATE_GUARD_REENTRANT:
        return
    _LIVE_STATE_GUARD_REENTRANT = True
    try:
        target = _live_state_guard_output_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "worker_id": _live_state_guard_worker_id(),
            "pid": os.getpid(),
            "entries": list(_LIVE_STATE_GUARD_ENTRIES.values()),
        }
        with target.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
    except Exception:
        return
    finally:
        _LIVE_STATE_GUARD_REENTRANT = False


def _live_state_guard_classify(event: str, args: tuple[object, ...]) -> None:
    """Classify one ``open`` event and optionally enforce block mode.

    Before: ``event`` and audit ``args`` come from CPython's audit machinery.
    During: classify only effective opens, deduplicate by attribution/path, and
    persist the entry; ``record`` never raises, while ``block`` raises for an
    unallowlisted non-eval access.
    After: the censo contains at most one entry per pair. This hook does not
    observe opens in subprocesses and does not observe ``os.stat`` or
    ``Path.is_file()`` because those operations do not emit ``open`` events.
    """
    if event != "open" or not args:
        return
    path = _live_state_guard_normalize_path(args[0])
    if path is None or not _is_live_state_path(path):
        return
    attribution = _live_state_guard_attribution()
    key = (attribution, path)
    if key in _LIVE_STATE_GUARD_SEEN:
        return
    _LIVE_STATE_GUARD_SEEN.add(key)
    eval_exempt = _LIVE_STATE_CURRENT_EVAL
    violation = _LIVE_STATE_GUARD_MODE == "block" and not eval_exempt
    entry = {
        "attribution": attribution,
        "nodeid": _LIVE_STATE_CURRENT_NODEID,
        "phase": _LIVE_STATE_CURRENT_PHASE,
        "path": path,
        "eval_exempt": eval_exempt,
        "violation": violation,
    }
    _LIVE_STATE_GUARD_ENTRIES[key] = entry
    _write_live_state_guard_census(entry)
    if violation and attribution not in _LIVE_STATE_GUARD_ALLOWLIST:
        raise LiveStateGuardError(
            f"live_state_guard blocked path={path!r} nodeid={attribution!r}"
        )


def _live_state_guard_callback(event: str, args: tuple[object, ...]) -> None:
    """Fail-open bridge target for the process-global audit callback.

    Before: CPython supplies an event and tuple of event arguments.
    During: skip reentrant census writes and swallow unexpected classifier
    failures; deliberate block violations are preserved for the caller.
    After: the original open remains unaffected in record mode and on internal
    guard errors. ``subprocess`` opens and ``os.stat``/``Path.is_file()`` are
    intentional coverage limits because they emit no parent ``open`` event.
    """
    if _LIVE_STATE_GUARD_REENTRANT:
        return
    try:
        _live_state_guard_classify(event, args)
    except LiveStateGuardError:
        raise
    except Exception:
        return


def _live_state_guard_bridge(event: str, args: tuple[object, ...]) -> None:
    """Keep one process-global hook while forwarding to the current classifier.

    Before: this stable bridge is installed at most once in ``sys``.
    During: look up the classifier stored in ``sys`` on every event.
    After: a conftest reload updates behavior without stacking audit hooks.
    """
    classifier = getattr(sys, _LIVE_STATE_GUARD_SYS_CLASSIFIER, None)
    if classifier is None:
        return
    try:
        classifier(event, args)
    except LiveStateGuardError:
        raise
    except Exception:
        return


_LIVE_STATE_GUARD_NAMESPACE = globals()
_LIVE_STATE_GUARD_OWNER_NAMESPACE = getattr(sys, _LIVE_STATE_GUARD_SYS_OWNER, None)
if _LIVE_STATE_GUARD_OWNER_NAMESPACE is None:
    setattr(sys, _LIVE_STATE_GUARD_SYS_OWNER, _LIVE_STATE_GUARD_NAMESPACE)
    setattr(sys, _LIVE_STATE_GUARD_SYS_CLASSIFIER, _live_state_guard_callback)
    if not getattr(sys, _LIVE_STATE_GUARD_SYS_INSTALLED, False):
        setattr(sys, _LIVE_STATE_GUARD_SYS_INSTALLED, True)
        sys.addaudithook(_live_state_guard_bridge)
elif _LIVE_STATE_GUARD_OWNER_NAMESPACE is _LIVE_STATE_GUARD_NAMESPACE:
    setattr(sys, _LIVE_STATE_GUARD_SYS_CLASSIFIER, _live_state_guard_callback)


# Add project root FIRST, then .agent directory to path so tests can import
# both runtime.* modules (from root) and bus modules (from .agent/).
# This fixes the import precedence issue for agents_config.py which imports
# runtime.project_root. Insert order matters: last insert wins at position 0.
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class ProjectTmpPathFactory:
    """Project-owned replacement for pytest tmp_path_factory."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._counter = 0

    def mktemp(self, name: str, numbered: bool = True) -> Path:
        safe_name = name.replace("/", "_").replace("\\", "_")
        safe_name = (
            safe_name[:8]
            + hashlib.sha1(
                safe_name.encode("utf-8"), usedforsecurity=False
            ).hexdigest()[:4]
        )
        if numbered:
            self._counter += 1
            path = self.base_dir / f"{safe_name}{self._counter:04d}"
        else:
            path = self.base_dir / safe_name
        path.mkdir(parents=True, exist_ok=True)
        return path


def _restore_env(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


@pytest.fixture(autouse=True)
def _isolate_agent_project_root(request: pytest.FixtureRequest) -> None:
    """Restore ``AGENT_PROJECT_ROOT`` after every test without failing it.

    Before: capture the variable's current value immediately before the test
    body runs.
    During: allow the test to execute, then log a value-preserving isolation
    warning if the variable changed, appeared, or disappeared.
    After: restore the exact captured value or absence through ``_restore_env``.
    """
    original_value = os.environ.get("AGENT_PROJECT_ROOT")
    try:
        yield
    finally:
        if os.environ.get("AGENT_PROJECT_ROOT") != original_value:
            logging.getLogger(__name__).warning(
                "AGENT_PROJECT_ROOT fuga detectada en %s", request.node.nodeid
            )
        _restore_env("AGENT_PROJECT_ROOT", original_value)


def _force_remove_readonly(func, path, _exc) -> None:
    """rmtree error handler: clear the read-only bit and retry the removal.

    WOT-2026-013i. On Windows ``shutil.rmtree`` raises ``PermissionError``
    (WinError 5) on read-only files -- notably the ``.git/objects/*`` entries that
    git itself marks read-only inside test-fixture repos. The 013d purge used
    ``ignore_errors=True``, which SWALLOWED these errors: it spent ~39s walking the
    tree and removed nothing, so orphan session dirs accumulated indefinitely (575
    observed) and inflated every later session's setup. This handler chmods the
    offending path writable and retries ``func`` (unlink/rmdir), so the purge
    actually deletes the tree instead of silently failing.
    """
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        # Truly undeletable (locked by a live process): leave it. The next
        # session retries; the purge remains best-effort and never raises.
        pass


def _rmtree_robust(target: Path) -> bool:
    """Remove a tree, clearing read-only bits on error. Returns True if gone.

    Replaces ``shutil.rmtree(target, ignore_errors=True)``: instead of silently
    swallowing every error (which left read-only ``.git`` trees undeleted), it
    routes failures through ``_force_remove_readonly`` to chmod+retry. Compatible
    with both the pre-3.12 ``onerror(func, path, exc_info)`` API and the 3.12+
    ``onexc(func, path, exc)`` API. Never raises; reports whether the path is gone.
    """
    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_force_remove_readonly)
    else:
        shutil.rmtree(
            target,
            onerror=lambda func, path, exc: _force_remove_readonly(func, path, exc),
        )
    return not target.exists()


def _pid_is_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` is currently running (portable).

    WOT-2026-020p: the orphan-purge must never delete the sandbox of a LIVING
    process -- under ``pytest -n N`` each xdist worker is a separate process with
    its own ``session_<pid>`` dir, and one worker's purge would otherwise wipe a
    sibling's live sandbox mid-run (cross-worker TOCTOU). POSIX uses ``os.kill(pid,
    0)``; Windows uses ``tasklist`` (no psutil dependency). Fail-safe: on any doubt
    it returns True (treat as alive -> do NOT purge), so we never delete a dir that
    might still be in use. Only unambiguously-dead pids get purged.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        tasklist = shutil.which("tasklist")
        if not tasklist:
            return True  # can't check -> assume alive, do not purge
        try:
            result = subprocess.run(
                [tasklist, "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return True  # can't check -> assume alive, do not purge
        return result.returncode == 0 and str(pid) in result.stdout
    # POSIX
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours -> alive
    except OSError:
        return True  # can't check -> assume alive, do not purge
    return True


def _purge_orphan_session_dirs(keep_pid: int) -> int:
    """WOT-2026-013d/013i: remove stale session_<PID> sandboxes from dead runs.

    The per-session sandbox lives under tests/sandbox/test_runtime/session_<PID>.
    When a run's finalizer does not execute (killed process, crash), its dir is
    orphaned and accumulates (566 observed at 013d baseline, 575 at 013i),
    inflating the latency and FS-race surface of any tree walk. This is the
    conftest-managed hygiene the 013d contract requires: deterministic cleanup of
    the sandbox noise, expressed as a fixture/harness -- never manual edits to the
    sandbox tree.

    WOT-2026-013i: removal goes through ``_rmtree_robust`` so read-only ``.git``
    fixture trees are actually deleted (the prior ``ignore_errors=True`` made the
    purge a no-op on Windows). Removes every session_* dir except the current
    pid's. Returns the count actually purged.

    WOT-2026-020p: skip session dirs whose pid is STILL ALIVE. Under ``pytest -n N``
    each xdist worker is a distinct process with its own ``session_<pid>``; without
    this guard the worker that runs the purge second would delete a live sibling's
    sandbox, and the victim's ``tempfile.TemporaryDirectory()`` (tempdir is
    redirected to SESSION_RUNTIME_ROOT) crashes with ``FileNotFoundError``
    (WinError 3). Only unambiguously-dead orphans are purged; the 013d/013i intent
    (clean up crashed-run leftovers) is preserved.
    """
    if not TEST_RUNTIME_ROOT.is_dir():
        return 0
    purged = 0
    keep = f"session_{keep_pid}"
    for entry in TEST_RUNTIME_ROOT.iterdir():
        if not entry.name.startswith("session_") or entry.name == keep:
            continue
        # WOT-2026-020p: never purge a living process's sandbox (xdist sibling).
        try:
            entry_pid = int(entry.name[len("session_") :])
        except ValueError:
            entry_pid = -1
        if entry_pid > 0 and _pid_is_alive(entry_pid):
            continue
        if _rmtree_robust(entry):
            purged += 1
    return purged


@pytest.fixture(scope="session", autouse=True)
def _project_temp_environment() -> None:
    """Keep pytest temp activity inside the project sandbox."""
    # WOT-2026-013d: purge orphan session dirs from dead runs before this session.
    _purge_orphan_session_dirs(os.getpid())
    original_tempdir = tempfile.tempdir
    original_env = {
        "TMPDIR": os.environ.get("TMPDIR"),
        "TEMP": os.environ.get("TEMP"),
        "TMP": os.environ.get("TMP"),
    }

    SESSION_RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(SESSION_RUNTIME_ROOT)
    os.environ["TMPDIR"] = str(SESSION_RUNTIME_ROOT)
    os.environ["TEMP"] = str(SESSION_RUNTIME_ROOT)
    os.environ["TMP"] = str(SESSION_RUNTIME_ROOT)

    try:
        yield
    finally:
        tempfile.tempdir = original_tempdir
        for key, value in original_env.items():
            _restore_env(key, value)
        # WOT-2026-013i: robust removal so this session's own read-only .git
        # fixtures are deleted, preventing it from becoming the next orphan.
        _rmtree_robust(SESSION_RUNTIME_ROOT)


@pytest.fixture(autouse=True)
def _restore_cwd() -> None:
    """Restore the working directory after each test."""
    original_cwd = Path.cwd()
    try:
        yield
    finally:
        os.chdir(original_cwd)


# Identity of THIS process in a rehearsal. A pytest launched by a test is not
# the controller and must not add its report to the evidence of the rehearsal.
# The heartbeat DIRECTORY is not identity: a child must keep it, or it would
# write in the canonical one.
_REHEARSAL_IDENTITY = {
    name: os.environ[name]
    for name in ("PYTEST_SAFE_PROCESS_ROLE", "PYTEST_SAFE_STATE_REPORT")
    if _PARALLEL_ISOLATION and name in os.environ
}


@pytest.fixture(autouse=True)
def _strip_xdist_from_test_subprocesses(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Keep nested subprocesses independent from the parent xdist worker.

    Before: a test process may inherit ``PYTEST_XDIST_*`` from its worker.
    During: replace ``subprocess.Popen`` by a subclass (``isinstance`` and
        subclassing keep working) that removes those variables, and the
        inherited rehearsal identity, from the child environment. Each
        inheritance attempt is recorded with the nodeid of its test.
    After: the original ``subprocess.Popen`` is restored. Serial runs are inert.
    """
    if not _PARALLEL_ISOLATION:
        yield
        return

    nodeid = request.node.nodeid

    class _PopenWithoutXdist(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            env = kwargs.get("env")
            source = os.environ if env is None else env
            inherited = sorted(n for n in source if str(n).startswith("PYTEST_XDIST_"))
            if inherited:
                _PYTEST_XDIST_INHERIT_ATTEMPTS.append(
                    {"nodeid": nodeid, "variables": inherited}
                )
            kwargs["env"] = {
                name: value
                for name, value in _without_pytest_xdist_environment(env).items()
                if name not in _REHEARSAL_IDENTITY or value != _REHEARSAL_IDENTITY[name]
            }
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _PopenWithoutXdist)
    yield


def _without_pytest_xdist_environment(
    environment: dict[str, str] | None = None,
) -> dict[str, str]:
    """Copy an environment while removing every pytest-xdist marker."""
    source = environment if environment is not None else os.environ
    return {
        name: value
        for name, value in source.items()
        if not str(name).startswith("PYTEST_XDIST_")
    }


@pytest.fixture(scope="session")
def tmp_path_factory() -> ProjectTmpPathFactory:
    """Project-local tmp_path factory."""
    return ProjectTmpPathFactory(SESSION_RUNTIME_ROOT / "factory")


@pytest.fixture
def tmp_path(
    tmp_path_factory: ProjectTmpPathFactory, request: pytest.FixtureRequest
) -> Path:
    """Project-local tmp_path fixture."""
    return tmp_path_factory.mktemp(request.node.name, numbered=True)


@pytest.fixture(autouse=True)
def _isolate_git_discovery_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-021k: cut git's ascent from the sandbox INTO THE REAL MOTOR.

    In a serial run ``tmp_path`` is re-rooted INSIDE this repo's tree
    (TEST_RUNTIME_ROOT above), so a test fixture whose ``.git`` is incomplete
    makes git's discovery walk ASCEND into the motor: ``check_worktree_topology``
    then answers exit 0 ("topology correct") for a topology that is not its own --
    a guard APPROVING what it cannot verify. Under parallel isolation the sandbox
    is outside the repo (WOT-2026-069k) and the same ceiling keeps the walk away
    from any unrelated ancestor. This fixture stops it for every test.

    THE REAL RULE (measured, git 2.53.0.windows.1): GIT_CEILING_DIRECTORIES only
    truncates the walk ABOVE the ceiling, so it must be a STRICT ancestor of the
    directory git starts from:
      - ceiling == the scanned directory   -> git IGNORES it and ASCENDS;
      - ceiling between scanned dir and the offending repo -> it CUTS.

    EXACT SCOPE -- do not describe it as more than it is (an optimistic docstring
    is the very defect this ticket exists to kill):
      COVERS     git invoked from tmp_path OR any descendant, INCLUDING cwd ==
                 tmp_path exactly -> it cannot see an ancestor repository. WOT-2026-023p:
                 the ceiling is tmp_path.PARENT (SESSION_RUNTIME_ROOT/factory, a
                 STRICT ancestor of every tmp_path, far below PROJECT_ROOT), so a
                 git invoked AT tmp_path is below the ceiling and the walk is cut.
                 This CLOSES the cwd == tmp_path residue that 021k scoped as a
                 follow-up (value tmp_path left scanned-dir == ceiling -> ignored;
                 tmp_path.parent is a strict ancestor -> it cuts).
      DOES NOT   fixtures built OUTSIDE tmp_path (a separate tempfile root,
                 fixed paths): the ceiling is not their ancestor.

    The ``_global`` suffix is deliberate: tests/unit/test_check_worktree_topology.py
    defines a MODULE-level autouse fixture named ``_isolate_git_discovery``. A
    same-named fixture here would be SHADOWED by it (measured: it would not run at
    all), leaving this barrier inert in the 16 tests closest to this ticket.
    """
    # git IGNORES a ceiling that is not a native absolute path (relative, empty,
    # MSYS-style "/c/...") SILENTLY -- it fails OPEN, with no warning. Measured.
    # WOT-2026-023p: ceiling = tmp_path.PARENT (a STRICT ancestor of tmp_path), so
    # even a git invoked with cwd == tmp_path exactly is cut (see EXACT SCOPE).
    assert tmp_path.parent.is_absolute(), tmp_path
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Remove the session runtime once pytest finishes."""
    _write_shard_state_report()
    # WOT-2026-070i: flush and close heartbeat file handle.
    if heartbeat is not None:  # type: ignore
        with contextlib.suppress(Exception):
            heartbeat.close()
    # WOT-2026-013i: robust removal (read-only .git fixtures) instead of the
    # silent ignore_errors no-op that let orphans accumulate.
    _rmtree_robust(SESSION_RUNTIME_ROOT)


# ── WOT-2026-070i: heartbeat hooks ──────────────────────────────────────────

# Import heartbeat module; all writes are fail-open so a missing module
# would only be caught by the test suite, not by the running suite.
try:
    from tests import heartbeat  # type: ignore
except Exception:
    heartbeat = None  # type: ignore
else:
    if _PARALLEL_ISOLATION:
        heartbeat.HEARTBEAT_DIR = HEARTBEAT_RUNTIME_DIR
    if _PARALLEL_RUN_MEMBER:
        heartbeat.HEARTBEAT_PATTERN = f"heartbeat-{_SHARD_PROCESS_ROLE}-{{pid}}.jsonl"
    # WOT-2026-070i DoD-2: marker emitted at IMPORT time. ``pytest_collection``
    # only fires once collection starts, so a death before that point would
    # leave no trace at all.
    with contextlib.suppress(Exception):
        heartbeat.process_start()


def pytest_collection() -> None:
    """Emit ``collection_start`` BEFORE collection begins."""
    global _LIVE_STATE_CURRENT_PHASE
    _LIVE_STATE_CURRENT_PHASE = "collection"
    if heartbeat is not None:  # type: ignore
        with contextlib.suppress(Exception):
            heartbeat.collection_start()


def pytest_collection_finish(session: pytest.Session) -> None:
    """Emit ``collection_finish`` after collection completes."""
    global _LIVE_STATE_CURRENT_PHASE
    _LIVE_STATE_CURRENT_PHASE = "session-setup"
    if heartbeat is not None:  # type: ignore
        with contextlib.suppress(Exception):
            heartbeat.collection_finish(len(session.items))


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the versioned live-state guard mode with record as default."""
    parser.addini(
        "live_state_guard",
        "Live-state audit mode: record or block.",
        default="record",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Load and validate the live-state guard mode before collection."""
    global _LIVE_STATE_GUARD_MODE
    mode = str(config.getini("live_state_guard") or "record").strip().lower()
    if mode not in {"record", "block"}:
        raise pytest.UsageError("live_state_guard must be 'record' or 'block'")
    _LIVE_STATE_GUARD_MODE = mode


def pytest_sessionstart(session: pytest.Session) -> None:
    """Mark session setup as the phase before collection begins."""
    global _LIVE_STATE_CURRENT_PHASE
    _LIVE_STATE_CURRENT_PHASE = "session-setup"


@pytest.hookimpl(trylast=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Track the current nodeid's eval exemption during test setup and call."""
    global _LIVE_STATE_CURRENT_EVAL
    _LIVE_STATE_CURRENT_EVAL = item.get_closest_marker("eval") is not None
    if _SHARD_STATE_REPORT:
        _SHARD_STATE_BASELINES[item.nodeid] = _shard_state_snapshot()


def pytest_runtest_logstart(
    nodeid: str,
    location: tuple[str, int | None, str],
) -> None:
    """Emit ``test_start`` when a test begins (before setup)."""
    global _LIVE_STATE_CURRENT_NODEID, _LIVE_STATE_CURRENT_PHASE
    _LIVE_STATE_CURRENT_NODEID = nodeid
    _LIVE_STATE_CURRENT_PHASE = "test"
    _isolate_sys_path_between_files(nodeid)
    if heartbeat is not None:  # type: ignore
        with contextlib.suppress(Exception):
            heartbeat.test_start(nodeid)
            # WOT-2026-070i DoD-6: re-arm watchdog at each test start.
            if _watchdog_enabled:
                _cancel_watchdog()
                _arm_watchdog(_watchdog_seconds)


@pytest.hookimpl(trylast=True)
def pytest_exception_interact() -> None:
    """Restore the native ceiling after pytest cancels it for a failure.

    Before: pytest has interacted with an exception and may have cancelled the
    native watchdog timer. During: under the shared lock, rearm the ceiling for
    the still-active test without exposing an exception through the hook.
    After: a failing test retains its long native safety timer until teardown.
    """
    if not _watchdog_enabled:
        return
    with contextlib.suppress(Exception), _watchdog_lock:
        if _watchdog_armed_seconds is not None and _watchdog_file is not None:
            _arm_watchdog_ceiling_locked(_watchdog_armed_seconds)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Emit a ``phase`` event after each test phase completes.

    ``report.when`` is ``setup``, ``call``, or ``teardown``.
    ``report.outcome`` is ``passed``, ``failed``, ``skipped``, or ``error``.
    """
    if heartbeat is not None:  # type: ignore
        with contextlib.suppress(Exception):
            heartbeat.phase_report(report.nodeid, report.when, report.outcome)

    # WOT-2026-070i DoD-6: cancel the watchdog only once the test is OVER.
    # ``pytest_runtest_logreport`` fires for ``setup`` BEFORE the test body runs,
    # so cancelling on every phase disarms the timer precisely during ``call`` --
    # the only phase where a hang matters. Measured on a clean tree with the real
    # hook logic (3 tests: 0.1s / 8s / 0.1s, watchdog N=3):
    #   cancel on every phase -> 0 dumps ; cancel on teardown only -> 1 dump
    # DoD-6 requires exactly 1.
    if _watchdog_enabled and report.when == "teardown":
        _cancel_watchdog()
    if report.when == "teardown":
        global _LIVE_STATE_CURRENT_NODEID, _LIVE_STATE_CURRENT_PHASE
        _LIVE_STATE_CURRENT_NODEID = None
        _LIVE_STATE_CURRENT_PHASE = "session-setup"


@pytest.fixture(autouse=True)
def _clear_runtime_project_root_cache() -> None:
    """Keep runtime.project_root cache isolated across tests."""
    try:
        pr = importlib.import_module("runtime.project_root")
    except Exception:
        yield
        return

    clear = getattr(pr, "clear_cache", None)
    if callable(clear):
        clear()
    try:
        yield
    finally:
        if callable(clear):
            clear()


# Real motor bus file: tests must never leave it mutated (WOT-2026-007f review).
_MOTOR_EVENTS_FILE = AGENT_DIR / "runtime" / "events" / "events.jsonl"


def _owned_real_motor_event_id(bus: object, record: object) -> str | None:
    """Return an event id only when ``bus`` writes the guarded motor file."""
    event_path = getattr(bus, "events_path", None)
    event_id = getattr(record, "event_id", None)
    if event_path is None or not isinstance(event_id, str):
        return None
    try:
        same_file = Path(event_path).resolve() == _MOTOR_EVENTS_FILE.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    return event_id if same_file else None


def _bus_event_id(line: bytes) -> str:
    """Return the ``event_id`` of one bus line, or ``""`` if it has none."""
    try:
        return str(json.loads(line.decode("utf-8")).get("event_id", ""))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        return ""


def _remove_owned_bus_events(events_file: Path, owned_event_ids: set[str]) -> None:
    """Remove only the given events, under the lock every bus writer takes.

    Before: the caller emitted ``owned_event_ids`` into ``events_file``.
    During: hold the EventBus process lock, so a sibling's append cannot land
        between the read and the write and be lost.
    After: every other line survives byte for byte, wherever it was.
    """
    from bus.event_bus import _EventBusLock

    with _EventBusLock(events_file.parent / "events.lock"):
        if not events_file.exists():
            return
        lines = events_file.read_bytes().splitlines(keepends=True)
        kept = [line for line in lines if _bus_event_id(line) not in owned_event_ids]
        if len(kept) != len(lines):
            events_file.write_bytes(b"".join(kept))


def _restore_motor_bus_if_changed(
    events_file: Path,
    before: bytes | None,
    owned_event_ids: set[str] | None = None,
) -> bool:
    """Restore a mutated motor bus and report whether THIS test mutated it.

    Before: ``before`` is the test's byte snapshot. ``owned_event_ids`` is
        ``None`` in a serial run; under parallel isolation it holds the ids the
        test emitted into the guarded file.
    During: serial restores the snapshot, since nobody else writes. Parallel
        removes only the owned events: the snapshot may already be stale.
    After: serial reports any change. Parallel reports only owned events; a
        change with no owner is left as evidence for the end-of-run barrier
        (``_enforce_parallel_run_isolation``), never blamed on this test.
    """
    after = events_file.read_bytes() if events_file.exists() else None
    if before == after:
        return False
    if owned_event_ids is not None:
        if owned_event_ids:
            _remove_owned_bus_events(events_file, owned_event_ids)
        return bool(owned_event_ids)
    if before is None:
        events_file.unlink(missing_ok=True)
    else:
        events_file.parent.mkdir(parents=True, exist_ok=True)
        events_file.write_bytes(before)
    return True


def _enforce_motor_bus_isolation(
    events_file: Path,
    before: bytes | None,
    nodeid: str,
    owned_event_ids: set[str] | None = None,
) -> None:
    """Restore a leaked motor bus and fail with the contaminating test id."""
    if _restore_motor_bus_if_changed(events_file, before, owned_event_ids):
        pytest.fail(
            "Test mutated the real motor event bus and was isolated: "
            f"{nodeid}. Patch agent_controller.event_bus or "
            "runtime.project_root to a temporary bus.",
            pytrace=False,
        )


@pytest.fixture
def motor_bus_isolation_guard():
    """Expose the exact isolation enforcement function for barrier tests."""
    return _enforce_motor_bus_isolation


def _read_motor_git_identity() -> tuple[str | None, str | None]:
    """Read the motor's local ``user.email``/``user.name`` (None if unset).

    Degrades to ``(None, None)`` instead of raising if ``git`` is not on
    ``PATH`` (e.g. a minimal CI image): a missing ``git`` binary must not break
    the whole suite via a fixture-collection error (WOT-2026-016z Review 2
    blocker 2).
    """

    def _read_one(key: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "config", "--local", key],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        except (FileNotFoundError, OSError):
            return None
        if result.returncode != 0:
            return None
        value = result.stdout.strip()
        return value if value else None

    return _read_one("user.email"), _read_one("user.name")


_GIT_IDENTITY_KEYS = frozenset({"user.email", "user.name"})
_GIT_OPTIONS_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
)
_GIT_CONFIG_READS = frozenset(
    {"get", "list", "-l", "--list", "--get", "--get-all", "--get-regexp"}
)
_GIT_CONFIG_OTHER_FILES = frozenset(
    {"--global", "--system", "--worktree", "--file", "-f", "--blob"}
)


def _belongs_to_motor_checkout(directory: Path) -> bool:
    """Return whether git, launched in ``directory``, would find the motor.

    A repository nested in the motor's tree has its own ``.git`` and is not the
    motor, so the nearest ``.git`` decides, not the path prefix.
    """
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate == PROJECT_ROOT
    return False


def _git_identity_write_keys(
    command: object,
    cwd: str | os.PathLike[str] | None = None,
) -> tuple[str, ...]:
    """Extract the motor identity keys that one subprocess command writes.

    Before: ``command`` is one ``Popen`` invocation and ``cwd`` its directory.
    During: skip git's global options (following ``-C``), require the ``config``
        subcommand on the local file, which is also git's default, and recognize
        set and unset in both the classic and the subcommand syntax.
    After: return the sorted keys written to the motor. Anything this parser
        cannot see (a compound shell line, a script) returns empty and is left
        to the end-of-run barrier.
    """
    if isinstance(command, str):
        try:
            tokens = shlex.split(command, posix=os.name != "nt")
        except ValueError:
            return ()
        tokens = [token.strip("\"'") for token in tokens]
    elif isinstance(command, (list, tuple)):
        tokens = [str(value) for value in command]
    else:
        return ()
    if not tokens or Path(tokens[0]).name.lower() not in {"git", "git.exe"}:
        return ()
    directory = Path(cwd or Path.cwd()).resolve()
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        if option == "-C" and index + 1 < len(tokens):
            directory = (directory / tokens[index + 1]).resolve()
        index += 2 if option in _GIT_OPTIONS_WITH_VALUE else 1
    if tokens[index : index + 1] != ["config"]:
        return ()
    args = tokens[index + 1 :]
    if any(
        arg in _GIT_CONFIG_OTHER_FILES or arg.startswith(("--file=", "--blob="))
        for arg in args
    ) or _GIT_CONFIG_READS.intersection(args):
        return ()
    unset = bool({"unset", "--unset", "--unset-all"}.intersection(args))
    keys = {
        arg.lower()
        for position, arg in enumerate(args)
        if arg.lower() in _GIT_IDENTITY_KEYS and (unset or position + 1 < len(args))
    }
    if not keys or not _belongs_to_motor_checkout(directory):
        return ()
    return tuple(sorted(keys))


def _write_motor_git_identity_key(key: str, value: str | None) -> None:
    """Set (or unset) a single motor-local git config key.

    Degrades silently if ``git`` is not on ``PATH`` (see
    ``_read_motor_git_identity``): there is nothing to restore if it was never
    possible to read the identity in the first place.
    """
    try:
        if value is None:
            subprocess.run(
                ["git", "config", "--local", "--unset", key],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            subprocess.run(
                ["git", "config", "--local", key, value],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
    except (FileNotFoundError, OSError):
        pass


def _restore_motor_git_identity_if_changed(
    before: tuple[str | None, str | None],
) -> bool:
    """Restore a mutated motor git identity and report whether it changed."""
    after = _read_motor_git_identity()
    if before == after:
        return False
    before_email, before_name = before
    _write_motor_git_identity_key("user.email", before_email)
    _write_motor_git_identity_key("user.name", before_name)
    return True


def _enforce_motor_git_identity_isolation(
    before: tuple[str | None, str | None],
    nodeid: str,
) -> None:
    """Restore a leaked motor git identity and fail naming the contaminating test.

    ``nodeid`` is the exact pytest node id when the caller can attribute the
    change to a single test (used by the barrier tests below). The
    session-scoped fixture that drives this in production cannot name an
    individual test (see ``_isolate_motor_git_identity_session``); it passes a
    session-level description instead.
    """
    if _restore_motor_git_identity_if_changed(before):
        pytest.fail(
            "Test mutated the real motor git identity (user.email/user.name) and "
            f"was isolated: {nodeid}. Use a git -c user.email=... inline override "
            "or cwd=tmp_path/cwd=repo (a temporary repo fixture); never a "
            "persistent git config --local change on the real motor.",
            pytrace=False,
        )


@pytest.fixture
def motor_git_identity_guard():
    """Expose the exact isolation enforcement function for barrier tests."""
    return _enforce_motor_git_identity_isolation


@pytest.fixture(scope="session", autouse=True)
def _isolate_motor_git_identity_session() -> None:
    """Barrier (WOT-2026-016z): isolate the motor's local git identity.

    Snapshots ``git config --local user.email``/``user.name`` for the real
    motor (``PROJECT_ROOT``) ONCE at the start of the pytest session and, in
    this fixture's teardown (which runs at session end, after every test),
    restores the original value and fails the session if it changed. No
    fixture is known to mutate this today (WOT-2026-016z Fase 0 verified all
    ``git config`` usages in tests/ operate on ``cwd=tmp_path``/``cwd=repo``
    fixtures, never on the real motor), but this closes the risk of future
    recontamination with the same restore-and-fail mechanism already approved
    for the event bus (see ``_isolate_controller_event_bus``), scoped to the
    session instead of per-test.

    SESSION-SCOPE TRADE-OFF (WOT-2026-016z Review 2, blocker 1): the original
    design cloned the bus fixture's PER-TEST scope, which costs 4 ``git
    config`` subprocesses per test (2 keys, snapshot + restore-check) --
    empirically ~186s of added wall time across ~3500 tests (measured: 355-378s
    with per-test vs ~165-190s with session-scope). Per-test scope is not
    needed for correctness: the resource under guard is a single global (the
    motor's local git identity), not a per-test resource, and this event has 0
    observed occurrences. Session-scope reduces the cost to ~4 subprocesses
    total for the whole suite (one snapshot, one comparison at teardown), at
    the cost of losing the ability to name the exact contaminating test: on
    failure, the message can only say "some test in this session" rather than
    a specific nodeid. If this ever fires, bisect manually (rerun subsets of
    the suite) to find the offending test -- an acceptable trade given the
    event has never fired in this repo's history. A per-test scoped variant
    remains available for that manual bisection via ``motor_git_identity_guard``
    plus a temporary local fixture, without paying its cost by default.

    ``pytest.fail`` inside a session-scoped fixture's teardown (this method,
    not ``pytest_sessionfinish``) is used deliberately: ``pytest_sessionfinish``
    runs after the session is already finalized and cannot fail it, whereas a
    fixture teardown failure is reported as a session error and yields a
    non-zero exit code.
    """
    if _PARALLEL_ISOLATION:
        # Several processes guard the same resource: only the last one to finish
        # may compare and restore (see _enforce_parallel_run_isolation).
        lock = _run_guard_lock()
        with lock:
            marker = _write_run_guard_marker("session")
            baseline = _run_guard_baseline()
        try:
            yield
        finally:
            # Withdraw, look and check are ONE step (WOT-2026-069y). Without the
            # lock, two processes finishing together both see nobody left and
            # collide while restoring the bus.
            with lock:
                marker.unlink(missing_ok=True)
                if not _live_run_guard_siblings("session"):
                    _enforce_parallel_run_isolation(baseline)
        return

    before = _read_motor_git_identity()
    try:
        yield
    finally:
        _enforce_motor_git_identity_isolation(
            before, "<session>: some test mutated the motor git identity"
        )


# WOT-2026-069k: state shared by the processes of ONE parallel run. The token is
# unique per run and never derived from a pid, which the OS reuses.
_RUN_GUARD_TOKEN = hashlib.sha256(
    (
        _parallel_env("PYTEST_SAFE_GIT_GUARD_RUN_ID")
        or _parallel_env("PYTEST_XDIST_TESTRUNUID")
        or uuid.uuid4().hex
    ).encode("utf-8")
).hexdigest()[:16]
_RUN_GUARD_ROOT = (
    Path(_parallel_env("PYTEST_SAFE_REHEARSAL_ROOT") or REAL_SYSTEM_TEMP).resolve()
    / f"orquestador-run-guard-{_PROJECT_KEY}-{_RUN_GUARD_TOKEN}"
)
_RUN_GUARD_BASELINE = _RUN_GUARD_ROOT / "baseline.json"


def _motor_git_config_bytes() -> bytes | None:
    """Return the motor's local git config, or ``None`` if it cannot be read.

    Reading the file replaces four ``git config`` processes per test. Handles a
    linked worktree, whose local config lives in the common git directory.
    """
    try:
        git_dir = PROJECT_ROOT / ".git"
        if git_dir.is_file():
            pointer = git_dir.read_text(encoding="utf-8").split("gitdir:", 1)[1]
            git_dir = (PROJECT_ROOT / pointer.strip()).resolve()
            common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
            git_dir = (git_dir / common).resolve()
        return (git_dir / "config").read_bytes()
    except (OSError, UnicodeError, IndexError):
        return None


def _write_run_guard_marker(kind: str, suffix: str = "") -> Path:
    """Announce this process to the other processes of the same run.

    The pid travels in the NAME: on Windows a marker cannot be deleted while a
    sibling holds it open, so nobody may need to open one.
    """
    _RUN_GUARD_ROOT.mkdir(parents=True, exist_ok=True)
    marker = _RUN_GUARD_ROOT / f"{kind}-{os.getpid()}{suffix}.marker"
    marker.touch()
    return marker


def _run_guard_lock():
    """Return the lock that orders how the processes of one run start and finish.

    Before: called once per process, at session start. During: reuse the bus lock
        class on a file of the run, never on the bus own lock, which the check
        may need. The system frees it if its holder dies.
    After: entering waits up to 60 s and then raises ``TimeoutError``: a run whose
        check could not be ordered fails, it is never waved through.
    """
    from bus.event_bus import _EventBusLock

    _RUN_GUARD_ROOT.mkdir(parents=True, exist_ok=True)
    return _EventBusLock(_RUN_GUARD_ROOT / "session.lock", timeout=60)


def _live_run_guard_siblings(kind: str) -> list[Path]:
    """Return the markers of other live processes and remove the dead ones."""
    siblings: list[Path] = []
    for path in _RUN_GUARD_ROOT.glob(f"{kind}-*.marker"):
        sibling_pid = int(path.stem.split("-")[1])
        if sibling_pid == os.getpid():
            continue
        if _pid_is_alive(sibling_pid):
            siblings.append(path)
        else:
            path.unlink(missing_ok=True)
    return siblings


def _run_guard_baseline() -> dict[str, object]:
    """Return the snapshot taken once, before any test of this run.

    Before: the session marker already announces this process.
    During: the first process publishes the motor identity and bus atomically
        (hard link of a complete file, which fails if one exists); the rest read
        it. A baseline with no live owner belongs to a dead run and is discarded.
    After: every process of the run holds the same snapshot.
    """
    if not _live_run_guard_siblings("session"):
        _RUN_GUARD_BASELINE.unlink(missing_ok=True)
    if not _RUN_GUARD_BASELINE.exists():
        bus = _MOTOR_EVENTS_FILE.read_bytes() if _MOTOR_EVENTS_FILE.exists() else None
        draft = _RUN_GUARD_ROOT / f"draft-{os.getpid()}.tmp"
        draft.write_text(
            json.dumps(
                {
                    "identity": _read_motor_git_identity(),
                    "bus": None if bus is None else base64.b64encode(bus).decode(),
                }
            ),
            encoding="utf-8",
        )
        with contextlib.suppress(FileExistsError):
            os.link(draft, _RUN_GUARD_BASELINE)
        draft.unlink()
    payload = json.loads(_RUN_GUARD_BASELINE.read_text(encoding="utf-8"))
    bus_text = payload["bus"]
    return {
        "identity": tuple(payload["identity"]),
        "bus": None if bus_text is None else base64.b64decode(bus_text),
    }


def _enforce_parallel_run_isolation(baseline: dict[str, object]) -> None:
    """Restore what no test owned up to, and fail the run for it.

    Before: this is the last live process of the run, it holds the run lock and
        ``baseline`` is the run's initial snapshot.
    During: identity keys already attributed to a failed test are restored
        without a second accusation. Per-test barriers only see what the test
        did in its own process; a write from a subprocess surfaces here.
    After: the motor is as it was at the start. An unattributed change fails,
        naming no test because none can be proven.
    """
    attributed: set[str] = set()
    for path in _RUN_GUARD_ROOT.glob("attributed-*.json"):
        attributed.update(json.loads(path.read_text(encoding="utf-8")))
        path.unlink(missing_ok=True)
    problems: list[str] = []

    identity = baseline["identity"]
    current = _read_motor_git_identity()
    changed = {
        key
        for key, old, new in zip(
            ("user.email", "user.name"), identity, current, strict=True
        )
        if old != new
    }
    if changed:
        _restore_motor_git_identity_if_changed(identity)
        if changed - attributed:
            problems.append(f"git identity {sorted(changed - attributed)}")

    bus_before = baseline["bus"]
    bus_after = _MOTOR_EVENTS_FILE.read_bytes() if _MOTOR_EVENTS_FILE.exists() else None
    if bus_after != bus_before:
        known = {_bus_event_id(line) for line in (bus_before or b"").splitlines()}
        foreign = [
            _bus_event_id(line) or "<no event_id>"
            for line in (bus_after or b"").splitlines()
            if _bus_event_id(line) not in known
        ]
        _restore_motor_bus_if_changed(_MOTOR_EVENTS_FILE, bus_before)
        # Owned events removed one by one may leave an empty file behind.
        if bus_after or bus_before:
            problems.append(f"event bus, new events {foreign}")

    _RUN_GUARD_BASELINE.unlink(missing_ok=True)
    if problems:
        pytest.fail(
            "<session>: the real motor was mutated in this parallel run and no "
            f"test can be proven responsible: {'; '.join(problems)}. It was "
            "restored. Look for a test whose SUBPROCESS writes to the motor.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _isolate_motor_git_identity_test(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attribute concurrent real-motor git identity writes to their tests.

    Inert in a serial run, where the session barrier has no competitors.

    Before: a marker announces this test to the other workers of the run.
    During: record the identity writes that this test launches.
    After: a writer fails with its own nodeid. It restores the run's baseline
        only when no sibling test is alive; otherwise the last process of the
        run does. A change this test did not launch is never blamed on it.
    """
    if not _PARALLEL_ISOLATION:
        yield
        return

    nodeid = request.node.nodeid
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:16]
    marker = _write_run_guard_marker("guard", f"-{digest}")
    config_before = _motor_git_config_bytes()
    own_writes: set[str] = set()

    class _PopenTrackingIdentity(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            command = args[0] if args else kwargs.get("args")
            own_writes.update(_git_identity_write_keys(command, kwargs.get("cwd")))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _PopenTrackingIdentity)
    try:
        yield
    finally:
        # Snapshot now: restoring below launches git.
        written = sorted(own_writes)
        # The test may still forbid Path.read_bytes or Path.unlink: the guard
        # must neither fail nor blame an innocent test for that.
        monkeypatch.undo()
        config_after = _motor_git_config_bytes()
        changed = config_after is None or config_after != config_before
        marker.unlink(missing_ok=True)
        if written and changed:
            (_RUN_GUARD_ROOT / f"attributed-{os.getpid()}-{digest}.json").write_text(
                json.dumps(written), encoding="utf-8"
            )
            if not _live_run_guard_siblings("guard"):
                payload = json.loads(_RUN_GUARD_BASELINE.read_text(encoding="utf-8"))
                _restore_motor_git_identity_if_changed(tuple(payload["identity"]))
            pytest.fail(
                "Test mutated the real motor git identity and was isolated: "
                f"{nodeid} ({', '.join(written)})",
                pytrace=False,
            )


def _track_real_bus_emissions(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Collect the ids that this process emits into the real motor bus."""
    owned: set[str] = set()
    try:
        from bus.event_bus import EventBus
    except Exception:
        return owned  # a write would surface in the end-of-run barrier
    original_emit = EventBus.emit

    def _tracked_emit(self, *args, **kwargs):
        record = original_emit(self, *args, **kwargs)
        event_id = _owned_real_motor_event_id(self, record)
        if event_id is not None:
            owned.add(event_id)
        return record

    monkeypatch.setattr(EventBus, "emit", _tracked_emit)
    return owned


@pytest.fixture(autouse=True)
def _isolate_controller_event_bus(request: pytest.FixtureRequest) -> None:
    """Barrier (WOT-2026-007f review): isolate the agent_controller event bus.

    Closes two leaks that share the same root cause (an unmanaged module-level
    singleton + a real-motor bus path):

      1. ``agent_controller.event_bus`` is a lazily-initialized module global
         that is never reset. A test that initializes it leaks the instance into
         later tests and changes their behavior (e.g. whether a blocked
         mark-ready emits a BUILDER_EXIT). Reset it to None around every test.
      2. The controller resolves its bus path from ``runtime.project_root``
         (the real motor) regardless of a test patching
         ``agent_controller.PROJECT_ROOT``. Controller tests can therefore write
         events into the REAL motor ``events.jsonl``. Snapshot that file,
         restore it after each test, and fail the contaminating test so the leak
         cannot hide behind a green suite.

    Verified barrier: with this fixture active, a full suite run leaves
    ``git status`` clean on ``.agent/runtime/events/events.jsonl``.
    """
    owned_event_ids: set[str] | None = None
    if _PARALLEL_ISOLATION:
        # WOT-2026-069k: siblings share the file, so record what THIS test emits.
        owned_event_ids = _track_real_bus_emissions(
            request.getfixturevalue("monkeypatch")
        )

    ac = sys.modules.get("agent_controller")
    if ac is not None:
        ac.event_bus = None

    before = _MOTOR_EVENTS_FILE.read_bytes() if _MOTOR_EVENTS_FILE.exists() else None
    try:
        yield
    finally:
        ac = sys.modules.get("agent_controller")
        if ac is not None:
            ac.event_bus = None
        _enforce_motor_bus_isolation(
            _MOTOR_EVENTS_FILE,
            before,
            request.node.nodeid,
            owned_event_ids,
        )


@pytest.fixture(autouse=True)
def _sandbox_controller_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WOT-2026-091a: sandbox agent_controller writer paths to tmp_path.

    The agent_controller module resolves its writer paths (CIRCUIT_BREAKER_PATH,
    _BUILDER_SESSION_PATH, BUILDER_LOCK_PATH) from ``runtime.project_root``
    which resolves to the REAL motor .agent/ even when tests patch
    ``agent_controller.PROJECT_ROOT``. This fixture intercepts ``get_agent_dir()``
    on the agent_controller module so ALL writer paths resolve to the test
    sandbox instead of the real motor.

    The redirect is installed via ``monkeypatch.setattr`` on the ``agent_controller``
    module object (loaded from sys.modules at fixture time), which covers all
    path constants that use ``get_agent_dir()``:

      - CIRCUIT_BREAKER_PATH (:306 in agent_controller.py)
      - _BUILDER_SESSION_PATH (:796)
      - BUILDER_LOCK_PATH (:309)

    Tests that already patch the path constants individually (e.g.
    ``tests/test_agent_controller.py:1602``, ``:5411``) keep their patches
    because they patch a DIFFERENT attribute on ``agent_controller`` from the
    test body; ``monkeypatch.setattr`` installs later than the autouse fixture
    and therefore overrides the default, regardless of fixture definition order.

    Reference pattern: ``_isolate_controller_event_bus`` (:648-684).
    """
    ac = sys.modules.get("agent_controller") or importlib.import_module(
        "agent_controller"
    )
    sandbox_agent_dir = tmp_path / ".agent"
    monkeypatch.setattr(ac, "get_agent_dir", lambda: sandbox_agent_dir)
    yield


@pytest.fixture(autouse=True)
def _bind_default_ticket_prefix() -> None:
    """WOT-2026-068k: enlace inicial de los gates de backlog por-destino.

    Los gates (check_backlog_contract, check_backlog_commits_landed,
    backlog_reconcile, check_dod_metric_freshness) construyen su patron de ids
    desde el ``ticket_prefix`` del link del destino (fail-closed: sin link que
    lo declare, FALLAN EXPLICITO -- ver prefix_resolver.resolve_ticket_alternation).
    En produccion siempre hay link y ``main()`` re-enlaza FRESCO desde el
    destino auditado; el caso que este fixture cubre es la capa LIBRARY en
    proceso (prepush_check, agent_controller, session_closeout llamando
    ``parse_archived_commits``/``validate_*`` sin pasar por ``main()`'): sin
    enlace previo esos consumidores fallarian por un contexto de destino que
    el fixture no reclamaba.

    Estado inicial DETERMINISTA por test: los 4 modulos paquete se enlazan al
    equivalente WOT construido con el MISMO resolvedor (no se copia la
    alternancia a mano). Los tests fail-closed del propio WOT-2026-068k se
    des-enlazan a proposito (``unbind_ticket_patterns``) o ejercen ``main()``,
    que ignora el enlace heredado y resuelve del link -- por lo que el verde
    de esos controles negativos no depende de este fixture.
    """
    from scripts.backlog_reconcile import bind_ticket_prefix as bind_br
    from scripts.check_backlog_commits_landed import bind_ticket_prefix as bind_gl
    from scripts.check_backlog_contract import bind_ticket_prefix as bind_cbc
    from scripts.check_dod_metric_freshness import bind_ticket_prefix as bind_dod
    from scripts.prefix_resolver import ticket_prefix_alternation

    alternation = ticket_prefix_alternation("WOT")
    assert alternation is not None
    bind_cbc(alternation)
    bind_gl(alternation)
    bind_br(alternation)
    bind_dod(alternation)
