"""Regression tests for the pytest motor-bus isolation barrier."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


def _write_and_enforce_synthetic_bus(
    events_file: Path,
    motor_bus_isolation_guard: Callable[[Path, bytes | None, str], None],
    nodeid: str,
) -> None:
    """Write a temporary events.jsonl and run the real isolation barrier."""
    before = events_file.read_bytes() if events_file.exists() else None
    events_file.parent.mkdir(parents=True, exist_ok=True)
    events_file.write_bytes(b'{"event_type":"SYNTHETIC_LEAK"}\n')
    motor_bus_isolation_guard(events_file, before, nodeid)


def test_motor_bus_barrier_restores_existing_file(
    tmp_path: Path,
    motor_bus_isolation_guard: Callable[[Path, bytes | None, str], None],
) -> None:
    """A changed existing bus is restored and reported as contamination."""
    events_file = tmp_path / "events.jsonl"
    original = b'{"event_type":"ORIGINAL"}\n'
    events_file.write_bytes(original)

    before = events_file.read_bytes()
    events_file.write_bytes(b'{"event_type":"LEAK"}\n')

    with pytest.raises(pytest.fail.Exception, match=r"test_existing_bus"):
        motor_bus_isolation_guard(events_file, before, "test_existing_bus")
    assert events_file.read_bytes() == original


def test_motor_bus_barrier_removes_new_file(
    tmp_path: Path,
    motor_bus_isolation_guard: Callable[[Path, bytes | None, str], None],
) -> None:
    """A bus created by a test is removed and reported as contamination."""
    events_file = tmp_path / "events.jsonl"
    events_file.write_bytes(b'{"event_type":"LEAK"}\n')

    with pytest.raises(pytest.fail.Exception, match=r"test_new_bus"):
        motor_bus_isolation_guard(events_file, None, "test_new_bus")
    assert not events_file.exists()


def test_motor_bus_barrier_allows_unchanged_file(
    tmp_path: Path,
    motor_bus_isolation_guard: Callable[[Path, bytes | None, str], None],
) -> None:
    """An unchanged bus does not trigger the barrier."""
    events_file = tmp_path / "events.jsonl"
    original = b'{"event_type":"ORIGINAL"}\n'
    events_file.write_bytes(original)

    motor_bus_isolation_guard(events_file, original, "test_unchanged_bus")
    assert events_file.read_bytes() == original


def test_motor_bus_barrier_rejects_synthetic_writer_serial_and_concurrent(
    tmp_path: Path,
    motor_bus_isolation_guard: Callable[[Path, bytes | None, str], None],
) -> None:
    """h-03: the real barrier rejects the same synthetic leak in both modes."""
    serial_file = tmp_path / "serial" / "events.jsonl"
    concurrent_root = tmp_path / "concurrent"
    concurrent_files = [
        concurrent_root / "worker-a" / "events.jsonl",
        concurrent_root / "worker-b" / "events.jsonl",
    ]

    with pytest.raises(pytest.fail.Exception, match="synthetic_serial"):
        _write_and_enforce_synthetic_bus(
            serial_file, motor_bus_isolation_guard, "synthetic_serial"
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                _write_and_enforce_synthetic_bus,
                events_file,
                motor_bus_isolation_guard,
                f"synthetic_concurrent_{index}",
            )
            for index, events_file in enumerate(concurrent_files)
        ]
        for index, future in enumerate(futures):
            with pytest.raises(
                pytest.fail.Exception, match=f"synthetic_concurrent_{index}"
            ):
                future.result()

    assert not serial_file.exists()
    assert all(not events_file.exists() for events_file in concurrent_files)
