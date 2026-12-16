"""Acceptance tests for WOT-2026-370a suite classification."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import suite_classify as sc  # noqa: E402


def _write_history(path: Path, rows: list[dict]) -> None:
    """Write a deterministic JSONL fixture for the classifier."""
    path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_manifest_is_deterministic_and_duration_changes_are_visible(
    tmp_path: Path,
) -> None:
    """Permuting input order cannot change output, but changing duration can.

    Before: unordered input or a changed duration could produce unstable output.
    During: build and serialize equivalent manifests from opposite file orders,
        then change one history duration and serialize a third manifest.
    After: equivalent manifests are byte-identical and changed data is visible.
    """
    history = tmp_path / "run_history.jsonl"
    files = [
        "tests/unit/test_b.py",
        "tests/test_root.py",
        "tests/unit/test_a.py",
    ]
    _write_history(
        history,
        [
            {
                "status": "finished",
                "level": "all",
                "finished_at": "2026-12-08T10:00:00+00:00",
                "tested_commit_sha": "abc123",
                "top_files": [
                    {"file": files[0], "seconds": 2.0, "rows": 1},
                    {"file": files[1], "seconds": 1.0, "rows": 1},
                ],
            }
        ],
    )

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    sc.write_manifest(
        sc.build_manifest(tmp_path, history_path=history, test_files=files), first
    )
    sc.write_manifest(
        sc.build_manifest(
            tmp_path, history_path=history, test_files=list(reversed(files))
        ),
        second,
    )
    assert first.read_bytes() == second.read_bytes()

    child_code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import scripts.suite_classify as sc
files = ["tests/unit/test_b.py", "tests/test_root.py", "tests/unit/test_a.py"]
manifest = sc.build_manifest(
    Path(sys.argv[2]), history_path=Path(sys.argv[3]), test_files=files
)
sc.write_manifest(manifest, Path(sys.argv[4]))
"""
    project_root = Path(__file__).resolve().parents[2]
    seeded = []
    for seed in ("0", "42"):
        output = tmp_path / f"seed-{seed}.json"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                child_code,
                str(project_root),
                str(tmp_path),
                str(history),
                str(output),
            ],
            cwd=project_root,
            env={"PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        seeded.append(output.read_bytes())
    assert seeded[0] == seeded[1]

    _write_history(
        history,
        [
            {
                "status": "finished",
                "level": "all",
                "finished_at": "2026-12-08T10:00:00+00:00",
                "tested_commit_sha": "abc123",
                "top_files": [
                    {"file": files[0], "seconds": 9.0, "rows": 1},
                    {"file": files[1], "seconds": 1.0, "rows": 1},
                ],
            }
        ],
    )
    changed = tmp_path / "changed.json"
    sc.write_manifest(
        sc.build_manifest(tmp_path, history_path=history, test_files=files), changed
    )
    assert changed.read_bytes() != first.read_bytes()


def test_manifest_covers_live_test_census_once_with_explicit_area_rules() -> None:
    """Every live test file is represented exactly once and has one area."""
    root = Path(__file__).resolve().parents[2]
    live_files = sc.collect_test_files(root)
    manifest = sc.build_manifest(root)
    entries = manifest["ficheros"]
    entry_files = [entry["file"] for entry in entries]

    assert set(entry_files) == set(live_files)
    assert len(entry_files) == len(set(entry_files))
    assert all(entry["area"] == sc.area_for_path(entry["file"]) for entry in entries)
    with pytest.raises(ValueError):
        sc.area_for_path("tests/unknown/test_new.py")


def test_file_without_history_is_marked_without_duration(tmp_path: Path) -> None:
    """A file absent from the last K runs is explicitly marked as unknown."""
    history = tmp_path / "run_history.jsonl"
    seen = "tests/unit/test_seen.py"
    missing = "tests/unit/test_missing.py"
    _write_history(
        history,
        [
            {
                "status": "finished",
                "level": "all",
                "finished_at": "2026-12-08T10:00:00+00:00",
                "top_files": [{"file": seen, "seconds": 3.5, "rows": 2}],
            }
        ],
    )

    manifest = sc.build_manifest(
        tmp_path, history_path=history, test_files=[seen, missing]
    )
    entry = next(item for item in manifest["ficheros"] if item["file"] == missing)
    assert entry["sin_historia"] is True
    assert entry["duration_s"] is None
    assert entry["hermetico"] == "desconocido"


def test_manifest_reader_rejects_missing_entry_schema_key(tmp_path: Path) -> None:
    """The reader rejects a manifest entry that omits a required key."""
    manifest = sc.build_manifest(
        tmp_path,
        history_path=tmp_path / "missing-history.jsonl",
        test_files=["tests/test_one.py"],
    )
    mutilated = copy.deepcopy(manifest)
    mutilated["ficheros"][0].pop("duration_s")

    with pytest.raises(ValueError):
        sc.validate_manifest(mutilated)
