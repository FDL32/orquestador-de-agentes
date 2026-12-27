"""Tests for the bounded process visibility helper.

Before: process visibility checks need deterministic timing and child state.
During: fake children and probes exercise success, failure, and diagnostics.
After: the helper contract is verified without processes, waits, or real clocks.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

import pytest

from tests import _process_probe


def test_251f_f07_only_tasklist_gets_more_time(monkeypatch) -> None:
    """Before: subprocess.run receives tasklist and unrelated commands.
    During: install the helper and record each delegated invocation.
    After: only tasklist's existing timeout is widened and responses are preserved.
    """
    calls = []
    response = object()

    def fake_run(*args, **kwargs):
        """Before: a subprocess call is delegated by the helper.
        During: record its command and options without executing a process.
        After: return the sentinel response for identity verification.
        """
        calls.append((args, kwargs))
        return response

    monkeypatch.setattr(subprocess, "run", fake_run)
    _process_probe.consulta_de_pid_sin_prisa(monkeypatch)

    subprocess.run(["git", "status"], timeout=5, capture_output=True)
    assert calls[-1][1]["timeout"] == 5, f"f-07 otra orden: {calls[-1]}"
    subprocess.run(
        [r"C:\Windows\System32\tasklist.exe", "/NH"],
        timeout=5,
        capture_output=True,
    )
    assert calls[-1][1]["timeout"] == 300, f"f-07 tasklist: {calls[-1]}"
    subprocess.run(["tasklist"])
    assert "timeout" not in calls[-1][1], f"f-07 sin tope: {calls[-1]}"
    subprocess.run(["git", "status"])
    assert "timeout" not in calls[-1][1], f"f-07 otra sin tope: {calls[-1]}"
    assert calls[1][0][0] == [r"C:\Windows\System32\tasklist.exe", "/NH"], (
        f"f-07 orden: {calls[1]}"
    )
    result = subprocess.run(["tasklist"], capture_output=True)
    assert result is response and calls[-1][1]["capture_output"] is True, (
        f"f-07 respuesta: {calls[-1]}"
    )


class _FakeChild:
    """Before: a child has a stable PID and configurable return code.
    During: poll reports the configured process state.
    After: callers can change the return code to simulate termination.
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.rc: int | None = None

    def poll(self) -> int | None:
        """Before: the fake child has a configured return code.
        During: report that state without waiting.
        After: return the current fake process status.
        """
        return self.rc


def _rows(child: _FakeChild) -> list[tuple[int, str, str]]:
    """Before: a fake child needs one diagnostic process row.
    During: provide a distinctive PID, order, and working directory.
    After: return the row consumed by failure diagnostics.
    """
    return [(child.pid, "order-252d", "cwd-252d")]


def _advancing_clock() -> Callable[[], float]:
    """Before: a test needs a deterministic synthetic clock.
    During: each read advances by one hour without consulting the real clock.
    After: return a clock callable suitable for one helper invocation.
    """
    current = 0.0

    def read() -> float:
        nonlocal current
        current += 3600.0
        return current

    return read


def _bounded_never_visible_probe() -> Callable[[], list[tuple[int, str]]]:
    """Before: a test needs a probe that never sees its child.
    During: return no rows through the allowed probes and fail on the next call.
    After: expose accidental probing beyond MAX_PROBES as a test-owned error.
    """
    calls = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal calls
        calls += 1
        if calls == _process_probe.MAX_PROBES + 1:
            raise RuntimeError("probe exceeded cap")
        return []

    return probe


def test_252d_late_sighting_is_green_despite_elapsed_time() -> None:
    """Before: a child is absent from two probes.
    During: the third probe sees it while the fake clock advances by hours.
    After: the helper returns after exactly three probes and two pauses.
    """
    child = _FakeChild(25201)
    probes = 0
    pauses = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        return [(child.pid, "seen")] if probes == 3 else []

    def pause() -> None:
        nonlocal pauses
        pauses += 1

    _process_probe.wait_until_processes_visible(
        probe=probe,
        read_rows=lambda: pytest.fail("diagnostic rows must not be read"),
        children=[child],
        clock=_advancing_clock(),
        pause=pause,
    )

    assert probes == 3
    assert pauses == 2


def test_252d_never_visible_fails_after_bounded_probes() -> None:
    """Before: a live child never appears in a process probe.
    During: the helper reaches its fixed probe cap despite elapsed fake hours.
    After: failure diagnostics identify timing, liveness, PID, and cwd.
    """
    assert _process_probe.MAX_PROBES >= 3
    child = _FakeChild(25202)
    probes = 0
    pauses = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        if probes == _process_probe.MAX_PROBES + 1:
            raise RuntimeError("probe exceeded cap")
        return []

    def pause() -> None:
        nonlocal pauses
        pauses += 1

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: _rows(child),
            children=[child],
            clock=_advancing_clock(),
            pause=pause,
        )

    message = str(failure.value)
    assert f"probes={_process_probe.MAX_PROBES}/{_process_probe.MAX_PROBES}" in message
    assert "took 3600s" in message
    assert "alive" in message
    assert "pid=25202" in message
    assert "cwd='cwd-252d'" in message
    assert "command='order-252d'" in message
    assert "seen_in_last_probe=False" in message
    assert probes == _process_probe.MAX_PROBES
    assert pauses == _process_probe.MAX_PROBES - 1


def test_252d_child_dead_from_start_fails_without_probing() -> None:
    """Before: the child already exited with return code seven.
    During: polling detects death before the first production probe.
    After: failure diagnostics report the return code and zero probes.
    """
    child = _FakeChild(25203)
    child.rc = 7
    probes = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        if probes == _process_probe.MAX_PROBES + 1:
            raise RuntimeError("probe exceeded cap")
        return []

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: _rows(child),
            children=[child],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    assert probes == 0
    assert "rc=7" in str(failure.value)


def test_252d_child_dying_during_second_probe_fails_at_once() -> None:
    """Before: the child is alive for the first probe.
    During: the second probe changes its return code to nine.
    After: the next pre-probe poll fails before another production probe.
    """
    child = _FakeChild(25204)
    probes = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        if probes == 2:
            child.rc = 9
        return []

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: _rows(child),
            children=[child],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    assert probes == 2
    assert "rc=9" in str(failure.value)


def test_252d_green_requires_every_child_in_the_same_probe() -> None:
    """Before: two live children appear in different probes initially.
    During: the third probe is the first one containing both PIDs.
    After: success occurs exactly on that shared sighting.
    """
    first = _FakeChild(25205)
    second = _FakeChild(25206)
    probes = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        if probes == 1:
            return [(first.pid, "seen")]
        if probes == 2:
            return [(second.pid, "seen")]
        return [(first.pid, "seen"), (second.pid, "seen")]

    _process_probe.wait_until_processes_visible(
        probe=probe,
        read_rows=lambda: pytest.fail("diagnostic rows must not be read"),
        children=[first, second],
        clock=_advancing_clock(),
        pause=lambda: None,
    )

    assert probes == 3


def test_252d_second_child_death_is_detected() -> None:
    """Before: the first child is visible and alive while the second is dead.
    During: pre-probe polling checks both children.
    After: failure names the second PID and its return code without probing.
    """
    first = _FakeChild(25207)
    second = _FakeChild(25208)
    second.rc = 11
    probes = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        if probes == _process_probe.MAX_PROBES + 1:
            raise RuntimeError("probe exceeded cap")
        return [(first.pid, "seen")]

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: _rows(second),
            children=[first, second],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    message = str(failure.value)
    assert probes == 0
    assert "pid=25208" in message
    assert "rc=11" in message


def test_252d_diagnostic_error_does_not_hide_the_failure() -> None:
    """Before: a live child never becomes visible and diagnostics also fail.
    During: read_rows raises while building the bounded-probe failure message.
    After: pytest failure remains visible with the diagnostic exception text.
    """
    child = _FakeChild(25209)

    def read_rows() -> Any:
        raise RuntimeError("diagnostico roto")

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=_bounded_never_visible_probe(),
            read_rows=read_rows,
            children=[child],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    message = str(failure.value)
    assert "pid=25209" in message
    assert "RuntimeError: diagnostico roto" in message
    assert "rows=unknown" in message
    assert "not present" not in message


def test_252d_missing_row_is_reported_as_not_present() -> None:
    """Before: a live child never becomes visible and rows omit its PID.
    During: diagnostics read successfully but contain another process only.
    After: the failure reports that this child is not present in the rows.
    """
    child = _FakeChild(25212)

    with pytest.raises(pytest.fail.Exception) as failure:
        _process_probe.wait_until_processes_visible(
            probe=_bounded_never_visible_probe(),
            read_rows=lambda: [(99999, "other-command", "other-cwd")],
            children=[child],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    assert "rows=not present" in str(failure.value)


def test_252d_probe_error_propagates() -> None:
    """Before: the process probe itself raises a test-owned exception.
    During: the helper invokes it once without catching the error.
    After: the identical exception instance and one call reach the test.
    """
    child = _FakeChild(25210)
    expected = RuntimeError("sonda rota")
    calls = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal calls
        calls += 1
        raise expected

    with pytest.raises(RuntimeError) as failure:
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: pytest.fail("rows must not be read"),
            children=[child],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    assert failure.value is expected
    assert calls == 1


def test_252d_empty_children_is_rejected() -> None:
    """Before: no child was provided to the visibility helper.
    During: validation rejects the empty input before any probe call.
    After: ValueError is raised and the probe count remains zero.
    """
    probes = 0

    def probe() -> list[tuple[int, str]]:
        nonlocal probes
        probes += 1
        return []

    with pytest.raises(ValueError):
        _process_probe.wait_until_processes_visible(
            probe=probe,
            read_rows=lambda: [],
            children=[],
            clock=_advancing_clock(),
            pause=lambda: None,
        )

    assert probes == 0
