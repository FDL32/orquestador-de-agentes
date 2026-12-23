"""WOT-2026-370i: telemetry, effective xdist regime, and measurement comparison."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import scripts.run_pytest_safe as rps
import scripts.suite_regression_report as srr
from scripts.compare_suite_measurements import compare_measurements


def test_run_history_keeps_only_sanitized_effective_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The history row keeps configuration identity but never command/path data."""
    history = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    rps.append_run_history(
        {
            "tested_commit_sha": "abc123",
            "run_id": "run-1",
            "args_mode": "default_discovery",
            "runner": "pytest",
            "xdist": {
                "requested": True,
                "requested_value": "4",
                "enabled": True,
                "workers": 4,
                "dist": "loadfile",
                "parallel_files": ["C:/private/tests/test_secret.py"],
            },
            "command": ["C:/private/python.exe", "-m", "pytest"],
            "pytest_args": ["C:/private/tests"],
            "run_dir": "C:/private/run",
        }
    )

    row = json.loads(history.read_text(encoding="utf-8"))
    assert row["xdist"] == {
        "requested": True,
        "requested_value": "4",
        "enabled": True,
        "workers": 4,
        "dist": "loadfile",
    }
    assert row["args_mode"] == "default_discovery"
    assert row["runner"] == "pytest"
    assert "command" not in row
    assert "pytest_args" not in row
    assert "run_dir" not in row
    assert "private" not in history.read_text(encoding="utf-8")


def test_unit_parallel_effective_regime_is_loadfile() -> None:
    """Unit xdist must request loadfile, not merely record it for all-level runs."""
    workers, meta = rps.resolve_xdist("2", "unit", rps.DEFAULT_ARGS_MODE)

    assert workers == 2
    assert meta["enabled"] is True
    assert meta["dist"] == "loadfile"


def test_declared_parallel_comparison_requires_serial_left_and_four_workers() -> None:
    serial = _measurement(parallel=False)
    parallel = _measurement(parallel=True)
    assert (
        compare_measurements(serial, parallel, declared_parallel=(4, "loadfile")) == []
    )

    wrong_workers = _measurement(parallel=True)
    wrong_workers["xdist"] = {**wrong_workers["xdist"], "workers": 2}
    reasons = compare_measurements(
        serial, wrong_workers, declared_parallel=(4, "loadfile")
    )
    assert any("declared parallel regime" in reason for reason in reasons)


def test_unit_clock_gap_monitor_is_active_and_non_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A unit run starts the monitor and can publish a synthetic gap."""

    class FakeMonitor:
        def start(self) -> FakeMonitor:
            return self

        def stop(self) -> dict[str, object]:
            return {"detected": True, "max_gap_s": 31.0, "threshold_s": 30.0}

    monkeypatch.setattr(rps, "_ClockGapMonitor", lambda **_: FakeMonitor())
    monitor = rps._start_clock_gap_monitor("unit")

    assert monitor is not None
    assert monitor.stop()["detected"] is True


def test_eta_uses_the_matching_effective_xdist_regime(
    tmp_path: Path,
) -> None:
    """Parallel and serial measurements must not share an ETA window."""
    history = tmp_path / "run_history.jsonl"
    rows = [
        {
            "status": "finished",
            "level": "unit",
            "args_mode": "default_discovery",
            "duration_s": 5.0,
            "xdist": {
                "requested": False,
                "requested_value": None,
                "enabled": False,
                "workers": None,
                "dist": "serial",
            },
        },
        {
            "status": "finished",
            "level": "unit",
            "args_mode": "default_discovery",
            "duration_s": 99.0,
            "xdist": {
                "requested": True,
                "requested_value": "2",
                "enabled": True,
                "workers": 2,
                "dist": "loadfile",
            },
        },
    ]
    history.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    parallel = rps.suite_eta_note(
        history,
        "unit",
        "default_discovery",
        {
            "requested": True,
            "requested_value": "2",
            "enabled": True,
            "workers": 2,
            "dist": "loadfile",
        },
    )
    serial = rps.suite_eta_note(
        history,
        "unit",
        "default_discovery",
        {
            "requested": False,
            "requested_value": None,
            "enabled": False,
            "workers": None,
            "dist": "serial",
        },
    )

    assert "ETA estimada ~1.6 min" in parallel
    assert "ETA estimada ~0.1 min" in serial


def test_persisted_telemetry_is_sanitized_and_sha_bound(tmp_path: Path) -> None:
    """JUnit, collection and per-test states survive cleanup without PII."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "junit.xml").write_text(
        """<testsuites><testsuite name="private" tests="3" hostname="secret-host">
        <properties><property name="HOME" value="C:/private/user" /></properties>
        <testcase classname="tests.test_sample" name="test_pass" />
        <testcase classname="tests.test_sample" name="test_skip"><skipped /></testcase>
        <testcase classname="tests.test_sample" name="test_fail"><failure message="C:/private/x">trace</failure></testcase>
        </testsuite></testsuites>""",
        encoding="utf-8",
    )
    summary = {
        "run_id": "run-1",
        "tested_commit_sha": "abc123",
        "runner": "pytest",
    }

    telemetry = rps.persist_run_telemetry(summary, run_dir, tmp_path / "telemetry")

    assert telemetry["tested_commit_sha"] == "abc123"
    assert telemetry["nodeids"] == [
        "tests/test_sample.py::test_fail",
        "tests/test_sample.py::test_pass",
        "tests/test_sample.py::test_skip",
    ]
    assert telemetry["test_statuses"]["tests/test_sample.py::test_fail"] == "failed"
    junit = Path(telemetry["artifact_dir"]) / "junit.xml"
    assert junit.is_file()
    assert "private" not in junit.read_text(encoding="utf-8")
    assert (Path(telemetry["artifact_dir"]) / "telemetry.json").is_file()


def _measurement(*, parallel: bool = False, **overrides: object) -> dict[str, object]:
    """Build the smallest complete comparison measurement."""
    measurement: dict[str, object] = {
        "tested_commit_sha": "abc123",
        "interpreter_kind": "venv-local",
        "status": "finished",
        "exit_code": 0,
        "passed": 2,
        "skipped": 0,
        "failed_count": 0,
        "errors": 0,
        "collection_hash": rps.collection_hash(
            ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]
        ),
        "nodeids": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
        "test_statuses": {
            "tests/test_a.py::test_a": "passed",
            "tests/test_b.py::test_b": "passed",
        },
        "xdist": (
            {
                "requested": True,
                "requested_value": "4",
                "enabled": True,
                "workers": 4,
                "dist": "loadfile",
            }
            if parallel
            else {
                "requested": False,
                "requested_value": None,
                "enabled": False,
                "workers": None,
                "dist": "serial",
            }
        ),
    }
    measurement.update(overrides)
    return measurement


def test_comparator_accepts_equal_measurements_and_rejects_mutations() -> None:
    """Result, identity, per-test status and xdist mutations are all rejected."""
    base = _measurement()
    assert compare_measurements(base, dict(base)) == []

    for mutation in (
        {"exit_code": 1},
        {"nodeids": ["tests/test_other.py::test_other"]},
        {
            "test_statuses": {
                "tests/test_a.py::test_a": "failed",
                "tests/test_b.py::test_b": "passed",
            }
        },
        {
            "xdist": {
                "requested": True,
                "requested_value": "2",
                "enabled": True,
                "workers": 2,
                "dist": "loadfile",
            }
        },
    ):
        changed = dict(base)
        changed.update(mutation)
        assert compare_measurements(base, changed), mutation


def test_consumer_tolerates_missing_additive_schema_key_but_reads_it_when_present() -> (
    None
):
    """i-07: run_history grows ADDITIVELY -- a consumer reading a pre-370i row
    (missing a newer key such as ``top_files``) must not crash, and the same
    consumer must still read the key correctly on a current row that carries it.
    """
    pre_370i_row = {"tested_commit_sha": "abc123", "level": "all"}
    assert srr._file_seconds(pre_370i_row) == {}

    current_row = {
        "tested_commit_sha": "abc123",
        "top_files": [{"file": "tests/unit/test_a.py", "seconds": 1.5}],
    }
    assert srr._file_seconds(current_row) == {"tests/unit/test_a.py": 1.5}
