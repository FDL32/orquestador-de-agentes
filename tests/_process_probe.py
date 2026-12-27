"""Bounded process visibility probing for Windows integration tests.

Before: process visibility may be delayed while the machine is loaded.
During: probe all requested children with a bounded number of full probes.
After: return only when one probe sees every child, or fail with diagnostics.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from pathlib import PureWindowsPath
from typing import Any

import pytest


# The old deadline was 10 s; at 0.1 s pauses and 0.6-0.7 s unloaded probes
# (measured 2026-12-25), it fit about 13 probes. Forty probes do not end before
# that deadline while a probe lasts at least 0.16 s, below PowerShell startup.
# Three probes would only be the lower floor.
MAX_PROBES = 40
TOPE_CONSULTA_PID_S = 300


def _es_tasklist(command: object) -> bool:
    """Before: a subprocess command may use varied Windows tasklist spellings.
    During: normalize its executable name from a sequence or command string.
    After: return whether the executable is tasklist, with or without .exe.
    """
    if isinstance(command, (list, tuple)):
        if not command:
            return False
        executable = command[0]
    elif isinstance(command, str):
        executable = command.split(maxsplit=1)[0] if command.split() else ""
    else:
        return False
    return PureWindowsPath(str(executable)).stem.lower() == "tasklist"


def consulta_de_pid_sin_prisa(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: a test will query Windows process visibility through subprocess.
    During: wrap the real runner and widen only an existing tasklist timeout.
    After: the patched runner preserves every command, response, and other option.
    """
    real_run = subprocess.run

    def run(*args: Any, **kwargs: Any) -> Any:
        """Before: subprocess.run receives its original positional and keyword args.
        During: change only tasklist's non-None timeout to the helper ceiling.
        After: delegate to the original subprocess.run and return its response.
        """
        command = kwargs.get("args", args[0] if args else None)
        if _es_tasklist(command) and kwargs.get("timeout") is not None:
            kwargs["timeout"] = max(kwargs["timeout"], TOPE_CONSULTA_PID_S)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


def _failure_message(
    reason: str,
    completed: int,
    durations: Sequence[float],
    children: Sequence[Any],
    last_visible: set[int],
    read_rows: Callable[[], Any],
    statuses: Sequence[object],
) -> str:
    """Before: a process visibility check has failed.
    During: read and format process rows once, preserving diagnostic errors.
    After: return one message with probe timing and per-child evidence.
    """
    try:
        rows = read_rows()
        rows_by_pid: dict[int, list[str]] = {}
        for row in rows:
            pid = row[0]
            command = row[1]
            cwd = row[2]
            rows_by_pid.setdefault(pid, []).append(f"cwd={cwd!r}, command={command!r}")
        row_text = rows_by_pid
        diagnostic_error = ""
    except Exception as exc:
        row_text = {}
        diagnostic_error = f" read_rows diagnostic error: {type(exc).__name__}: {exc}"

    timing = (
        ", ".join(
            f"probe {number} took {duration:g}s"
            for number, duration in enumerate(durations, start=1)
        )
        or "no probes completed"
    )
    details = []
    for child, status in zip(children, statuses, strict=True):
        state = "alive" if status is None else f"rc={status}"
        rows_for_child = (
            "unknown"
            if diagnostic_error
            else "; ".join(row_text.get(child.pid, [])) or "not present"
        )
        details.append(
            f"pid={child.pid}, {state}, seen_in_last_probe={child.pid in last_visible}, "
            f"rows={rows_for_child}"
        )
    return (
        f"{reason}; probes={completed}/{MAX_PROBES}; {timing}; "
        f"children: {' | '.join(details)}{diagnostic_error}"
    )


def wait_until_processes_visible(
    *,
    probe: Callable[[], Any],
    read_rows: Callable[[], Any],
    children: Sequence[Any],
    clock: Callable[[], float],
    pause: Callable[[], Any],
) -> None:
    """Before: child handles exist and production process probes are callable.
    During: poll every child before each full probe, with no clock deadline.
    After: return after one complete sighting or fail with process diagnostics.
    """
    if not children:
        raise ValueError("at least one child is required")

    durations: list[float] = []
    last_visible: set[int] = set()
    for probe_number in range(MAX_PROBES):
        statuses = [child.poll() for child in children]
        dead = [
            (child, status)
            for child, status in zip(children, statuses, strict=True)
            if status is not None
        ]
        if dead:
            child, status = dead[0]
            message = _failure_message(
                f"child {child.pid} died before probe with rc={status}",
                probe_number,
                durations,
                children,
                last_visible,
                read_rows,
                statuses,
            )
            pytest.fail(message)

        started = clock()
        visible = {pid for pid, _ in probe()}
        durations.append(clock() - started)
        last_visible = visible
        if all(child.pid in visible for child in children):
            return
        if probe_number < MAX_PROBES - 1:
            pause()

    statuses = [child.poll() for child in children]
    message = _failure_message(
        "maximum probe count exhausted",
        MAX_PROBES,
        durations,
        children,
        last_visible,
        read_rows,
        statuses,
    )
    pytest.fail(message)
