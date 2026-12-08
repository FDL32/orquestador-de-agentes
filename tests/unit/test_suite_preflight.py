"""Acceptance tests for WOT-2026-370a preflight candidate discovery."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import scripts.flight.suite_preflight as sp  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    """Run a deterministic Git fixture command and return stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _write_history(path: Path, rows: list[dict]) -> None:
    """Write JSONL history rows exactly as the production reader consumes them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("label", "rows", "expected_status", "cause_fragment"),
    [
        (
            "unordered_finished",
            [
                {
                    "status": "finished",
                    "level": "all",
                    "finished_at": "2026-12-08T10:00:00+00:00",
                    "failed_test_ids": ["tests/new.py::test_new"],
                },
                {
                    "status": "finished",
                    "level": "all",
                    "finished_at": "2026-12-08T09:00:00+00:00",
                    "failed_test_ids": ["tests/old.py::test_old"],
                },
            ],
            "included",
            "",
        ),
        (
            "aborted",
            [
                {
                    "status": "aborted",
                    "level": "all",
                    "finished_at": "2026-12-08T10:00:00+00:00",
                    "failed_test_ids": ["tests/old.py::test_old"],
                }
            ],
            "partial",
            "aborted",
        ),
        ("absent", None, "partial", "ausente"),
        (
            "without_failures",
            [
                {
                    "status": "finished",
                    "level": "all",
                    "finished_at": "2026-12-08T10:00:00+00:00",
                    "failed_test_ids": [],
                }
            ],
            "partial",
            "fallos registrados",
        ),
    ],
)
def test_previous_failures_are_latest_by_finished_at_or_partial(
    tmp_path: Path,
    label: str,
    rows: list[dict] | None,
    expected_status: str,
    cause_fragment: str,
) -> None:
    """Select the newest full-suite history row and never infer green from gaps."""
    history = tmp_path / label / "run_history.jsonl"
    if rows is not None:
        _write_history(history, rows)

    report = sp.run_preflight(
        tmp_path,
        history_path=history,
        output_path=tmp_path / label / "last-preflight.json",
        changed_files=[],
        execute=False,
    )
    source = report["sources"]["previous_failures"]
    assert source["status"] == expected_status
    if label == "unordered_finished":
        assert source["tests"] == ["tests/new.py::test_new"]
        assert "tests/old.py::test_old" not in report["candidates"]
    else:
        assert cause_fragment in source["cause"]
        assert report["verdict"] == "PARCIAL"


def test_preflight_unions_failures_diff_tests_and_ast_importers(tmp_path: Path) -> None:
    """The final list contains previous failures, changed tests and importers."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "changed.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_changed.py").write_text(
        "from src import changed\n\ndef test_changed():\n    assert changed.VALUE == 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_importer.py").write_text(
        "from src import changed\n\ndef test_importer():\n    assert changed.VALUE == 1\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(
        repo, "add", "src/changed.py", "tests/test_changed.py", "tests/test_importer.py"
    )
    _git(repo, "commit", "-q", "-m", "initial")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "changed.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "src/changed.py")
    _git(repo, "commit", "-q", "-m", "change")

    last_run = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    last_run.parent.mkdir(parents=True)
    last_run.write_text(
        json.dumps({"status": "finished", "exit_code": 0}), encoding="utf-8"
    )
    history = repo / "run_history.jsonl"
    _write_history(
        history,
        [
            {
                "status": "finished",
                "level": "all",
                "finished_at": "2026-12-08T10:00:00+00:00",
                "failed_test_ids": ["tests/test_previous.py::test_old"],
            }
        ],
    )
    report = sp.run_preflight(
        repo,
        base=base,
        history_path=history,
        output_path=repo / "last-preflight.json",
        execute=False,
    )
    assert "tests/test_previous.py::test_old" in report["candidates"]
    assert "tests/test_changed.py::test_changed" in report["candidates"]
    assert "tests/test_importer.py::test_importer" in report["candidates"]
    assert report["sources"]["importers"]["status"] == "included"


A05_CASES = (
    # Partial: changed encoding_guard is not imported statically by this test.
    (
        "e0cd26a2",
        "tests/test_guard_paths.py::TestWot2026052c::test_versioned_tree_has_no_protected_path_matches",
        "partial",
    ),
    # Included: this test file is in the current diff from the causal ancestor.
    (
        "83deebe6",
        "tests/unit/test_152b2_link_readers_bom.py::test_no_strict_utf8_read_of_the_link_remains_in_scripts",
        "included",
    ),
    # Included: AST imports scripts.backlog_db_compare/check_backlog_admission.
    (
        "dccf4d3a",
        "tests/unit/test_backlog_db_compare_emit_recibo.py::test_m04_out_falla_cerrado_sin_tocar_corpus_ni_ficha",
        "included",
    ),
    # Partial: this target has no static import of the changed flight scripts.
    (
        "9a467d51",
        "tests/unit/test_doc_arranque_frio_consistencia.py::test_flight_supervision_unique_threshold_block",
        "partial",
    ),
    # Included: this test file is in the current diff from the causal ancestor.
    (
        "8cf82977",
        "tests/unit/test_ensemble_dispatch.py::test_058y_ratio_is_the_adjudicated_option_b",
        "included",
    ),
    # Included: this test file is in the current diff from the causal ancestor.
    (
        "5c3e678d",
        "tests/unit/test_flight_stall_check.py::test_nan_m08_ritmo_24h_separado_del_periodo",
        "included",
    ),
    # Included: this test file is in the current diff from the causal ancestor.
    (
        "48cc4660",
        "tests/unit/test_memory_pyramid_reachability.py::test_d10_docs_name_both_family_commands_without_always_loaded_growth",
        "included",
    ),
    # Included: AST imports run_pytest_safe through its test module path.
    (
        "76c44587",
        "tests/unit/test_run_pytest_safe_251a.py::test_dry_run_writes_explanation_to_seal_and_history",
        "included",
    ),
    # Included: this test file is in the current diff from the causal ancestor.
    (
        "9a467d51",
        "tests/unit/test_session_close_roster_adoption.py::test_hermetic_close_passes_roster_and_latido_gates",
        "included",
    ),
)


def test_a05_real_ancestor_cases_are_included_or_explicitly_partial(
    tmp_path: Path,
) -> None:
    """Exercise every causal commit case and document its static reachability."""
    root = Path(__file__).resolve().parents[2]
    for sha, nodeid, expected in A05_CASES:
        assert _git(root, "cat-file", "-t", sha) == "commit"
        report = sp.run_preflight(
            root,
            base=sha,
            history_path=tmp_path / f"{sha}.jsonl",
            output_path=tmp_path / f"{sha}.last-preflight.json",
            execute=False,
        )
        if expected == "included":
            assert nodeid in report["candidates"], (sha, report)
        else:
            assert nodeid not in report["candidates"], (sha, report)
            assert report["verdict"] == "PARCIAL"
            assert report["sources"]["previous_failures"]["status"] == "partial"


def test_preflight_only_writes_last_preflight_and_preserves_three_seals(
    tmp_path: Path,
) -> None:
    """A preflight report cannot mutate the canonical runner artifacts."""
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    last_run = runtime / "last-run.json"
    last_log = runtime / "last-run.log"
    history = runtime / "run_history.jsonl"
    last_run.write_text('{"status":"finished","exit_code":0}\n', encoding="utf-8")
    last_log.write_text("known log\n", encoding="utf-8")
    history.write_text('{"status":"finished","level":"all"}\n', encoding="utf-8")
    before = {path: path.read_bytes() for path in (last_run, last_log, history)}

    output = runtime / "last-preflight.json"
    report = sp.run_preflight(
        tmp_path,
        history_path=history,
        output_path=output,
        changed_files=[],
        execute=False,
    )
    assert report["is_gate"] is False
    assert output.exists()
    assert {path: path.read_bytes() for path in before} == before

    candidate = tmp_path / "tests" / "test_preflight_candidate.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(
        "def test_preflight_candidate():\n    assert True\n", encoding="utf-8"
    )
    execute_before = {path: path.read_bytes() for path in before}
    execute_output = runtime / "last-preflight-execute.json"
    executed = sp.run_preflight(
        tmp_path,
        history_path=history,
        output_path=execute_output,
        changed_files=["tests/test_preflight_candidate.py"],
        execute=True,
    )
    assert executed["execution"]["status"] == "green"
    assert executed["execution"]["first_red"] is None
    assert execute_output.exists()
    assert {path: path.read_bytes() for path in before} == execute_before


def test_preflight_default_output_preserves_three_seals(tmp_path: Path) -> None:
    """The default report path is separate from all canonical runner seals."""
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    last_run = runtime / "last-run.json"
    last_log = runtime / "last-run.log"
    history = runtime / "run_history.jsonl"
    last_run.write_text('{"status":"finished","exit_code":0}\n', encoding="utf-8")
    last_log.write_text("known log\n", encoding="utf-8")
    history.write_text('{"status":"finished","level":"all"}\n', encoding="utf-8")
    seals = (last_run, last_log, history)
    before = {path: path.read_bytes() for path in seals}

    report = sp.run_preflight(
        tmp_path,
        history_path=history,
        changed_files=[],
        execute=False,
    )

    default_output = runtime / "last-preflight.json"
    assert report["is_gate"] is False
    assert default_output.exists()
    assert {path: path.read_bytes() for path in seals} == before


def test_preflight_rejects_canonical_runner_output_path(tmp_path: Path) -> None:
    """A preflight report must never overwrite a canonical runner seal."""
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    last_run = runtime / "last-run.json"
    history = runtime / "run_history.jsonl"
    last_run.write_text('{"status":"finished","exit_code":0}\n', encoding="utf-8")
    history.write_text('{"status":"finished","level":"all"}\n', encoding="utf-8")
    before = last_run.read_bytes()

    with pytest.raises(ValueError, match=r"last-run\.json"):
        sp.run_preflight(
            tmp_path,
            history_path=history,
            output_path=last_run,
            changed_files=[],
            execute=False,
        )

    assert last_run.read_bytes() == before
