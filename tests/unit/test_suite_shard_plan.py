"""Acceptance tests for the WOT-2026-370b shard planner."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import suite_shard_plan as sp  # noqa: E402
from scripts import run_pytest_safe as rps  # noqa: E402


def test_parallel_lane_contains_only_declared_files() -> None:
    """k-e: undeclared files are deterministically assigned to serial."""
    nodeids = [
        "tests/unit/test_heavy_b.py::test_two",
        "tests/unit/test_serial.py::test_one",
        "tests/unit/test_heavy_a.py::test_three",
    ]
    parallel, serial = rps.select_parallel_lane(
        nodeids,
        ["tests/unit/test_heavy_a.py", "tests/unit/test_heavy_b.py"],
    )
    assert parallel == [
        "tests/unit/test_heavy_a.py::test_three",
        "tests/unit/test_heavy_b.py::test_two",
    ]
    assert serial == ["tests/unit/test_serial.py::test_one"]


def test_parallel_lane_rejects_an_undeclared_file_in_parallel_selection() -> None:
    """k-e mutant: an undeclared file cannot enter the parallel lane."""
    with pytest.raises(ValueError, match="no declarado"):
        rps.validate_parallel_lane(
            [
                "tests/unit/test_heavy.py::test_one",
                "tests/unit/test_serial.py::test_two",
            ],
            ["tests/unit/test_heavy.py"],
            parallel_nodeids=[
                "tests/unit/test_heavy.py::test_one",
                "tests/unit/test_serial.py::test_two",
            ],
        )


def test_unknown_files_are_kept_in_one_serial_shard() -> None:
    """c-10: unknown hermeticity is never sent to a parallel shard."""
    nodeids = [
        "tests/unit/test_unknown.py::test_a",
        "tests/unit/test_known.py::test_b",
        "tests/unit/test_known.py::test_c",
    ]
    manifest = {
        "tests/unit/test_known.py": {
            "duration_s": 10.0,
            "hermetico": "declarado",
        },
        "tests/unit/test_unknown.py": {
            "duration_s": 1.0,
            "hermetico": "desconocido",
        },
    }

    plan = sp.plan_shards(nodeids, manifest, 3)

    serial = [shard for shard in plan if shard["mode"] == "serie"]
    assert len(serial) == 1
    assert serial[0]["nodeids"] == ["tests/unit/test_unknown.py::test_a"]
    assert all(
        nodeid not in serial[0]["nodeids"]
        for shard in plan
        if shard["mode"] == "paralelo"
        for nodeid in shard["nodeids"]
    )


def test_lpt_is_deterministic_under_permuted_collection_and_uses_median() -> None:
    """c-11: planning is pure, deterministic, and uses the history median."""
    nodeids = [
        "tests/unit/test_a.py::test_a",
        "tests/unit/test_b.py::test_b",
        "tests/unit/test_c.py::test_c",
    ]
    durations = {
        "tests/unit/test_a.py": {"duration_s": 8.0, "hermetico": "declarado"},
        "tests/unit/test_b.py": {"duration_s": None, "hermetico": "declarado"},
        "tests/unit/test_c.py": {"duration_s": 2.0, "hermetico": "declarado"},
    }

    plan_a = sp.plan_shards(nodeids, durations, 2)
    plan_b = sp.plan_shards(list(reversed(nodeids)), durations, 2)

    assert plan_a == plan_b
    assert plan_a[0]["estimated_duration_s"] == 8.0
    assert plan_a[1]["estimated_duration_s"] == 7.0
    assert (
        sp.plan_shards(
            nodeids,
            {
                **durations,
                "tests/unit/test_c.py": {
                    "duration_s": 20.0,
                    "hermetico": "declarado",
                },
            },
            2,
        )
        != plan_a
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("plan_shards must not perform I/O")

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(sp.subprocess, "run", forbidden)
        monkeypatch.setattr(Path, "open", forbidden)
        assert sp.plan_shards(nodeids, durations, 2) == plan_a
    finally:
        monkeypatch.undo()


def test_capture_uses_exact_gate_arguments_and_seals_head_and_collection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Capture adds collect-only while preserving the gate's exact arguments."""
    calls: list[list[str]] = []

    class Result:
        def __init__(self, stdout: str, returncode: int = 0) -> None:
            self.stdout = stdout
            self.stderr = ""
            self.returncode = returncode

    def fake_run(command, **kwargs):
        calls.append(list(command))
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return Result("head-370b\n")
        return Result("tests/unit/test_one.py::test_one\n1 test collected\n")

    monkeypatch.setattr(sp.subprocess, "run", fake_run)
    captured = sp.capture(
        tmp_path,
        ["-m", "not eval", "tests", "-q", "-p", "no:cacheprovider"],
        interpreter="python",
    )

    assert captured["head_sha"] == "head-370b"
    assert captured["nodeids"] == ["tests/unit/test_one.py::test_one"]
    assert captured["pytest_args"] == [
        "-m",
        "not eval",
        "tests",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    assert calls[1][0:3] == ["python", "-m", "pytest"]
    assert calls[1][3:] == [
        "--collect-only",
        "-q",
        "-m",
        "not eval",
        "tests",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    assert captured["collection_hash"] == sp.collection_hash(captured["nodeids"])


def test_capture_rejects_collect_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """An incomplete live census cannot be used to create a shard plan."""

    class Result:
        stdout = ""
        stderr = "collection failed"
        returncode = 2

    monkeypatch.setattr(sp.subprocess, "run", lambda *args, **kwargs: Result())
    with pytest.raises(sp.CaptureError, match="collect-only"):
        sp.capture(tmp_path, ["-m", "not eval", "tests"])


@pytest.mark.parametrize(
    ("stdout", "message"),
    [
        ("", "collect-only returned no nodeids"),
        (
            "tests/test_x.py: 2\n",
            "collect-only returned no nodeids: unreadable output, 1 lines, "
            "starts with 'tests/test_x.py: 2'",
        ),
    ],
    # The shard tests run this file: its nodeids must survive a JUnit round trip.
    ids=["empty", "unreadable"],
)
def test_unreadable_collection_is_not_reported_as_an_empty_one(
    stdout: str, message: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exit 0 without nodeids must show what pytest printed."""

    def fake_run(command, **_kwargs):
        output = "abc123\n" if command[0] == "git" else stdout
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(sp.subprocess, "run", fake_run)

    with pytest.raises(sp.CaptureError) as error:
        sp.capture(tmp_path, ["tests"])

    assert str(error.value) == message


def test_370t_the_bars_of_a_parameter_are_part_of_its_name() -> None:
    """Before: two cases of one test differ only in their bars, as in 589a.
    During: read the collection as Windows prints it, and plan it.
    After: they are two tests; only the path has changed its bars.
    """
    names = sp._parse_collect_only(
        "tests\\a.py::t[reports\\\\]\ntests/a.py::t[reports//]\n"
    )
    assert names == ["tests/a.py::t[reports//]", "tests/a.py::t[reports\\\\]"]
    assert sp.collection_hash(names) != sp.collection_hash(names[:1])
    [shard] = sp.plan_shards(names, {}, 1)
    assert sorted(shard["nodeids"]) == names


def test_370t_a_name_that_is_really_repeated_is_still_rejected_and_named() -> None:
    """Before: two stacked parameters can give the same name twice. During: read
    them. After: the census is refused and says which test it is.
    """
    with pytest.raises(sp.CaptureError, match=r"duplicate nodeids: 1, .*t\[a-b-c\]"):
        sp._parse_collect_only("tests/a.py::t[a-b-c]\ntests\\a.py::t[a-b-c]\n")
