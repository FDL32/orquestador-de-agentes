"""Acceptance tests for WOT-2026-370a preflight candidate discovery."""

from __future__ import annotations

import ast
import builtins
import contextlib
import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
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


def _write_producer_registry(repo: Path, content: str) -> None:
    """Create the producer-registry fixture consumed by preflight tests."""
    registry = repo / ".agent" / "config" / "producer_registry.yaml"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(content, encoding="utf-8")


def _write_registry_guard_test(repo: Path) -> str:
    """Create the node-id selected by producer-registry citations."""
    test_file = repo / "tests" / "unit" / "test_check_producer_registry.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(
        "def test_registry_guard():\n    assert True\n", encoding="utf-8"
    )
    return "tests/unit/test_check_producer_registry.py::test_registry_guard"


def _init_fixture_git(repo: Path, *paths: str) -> None:
    """Initialize Git so production test census sees the fixture tests."""
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    if paths:
        _git(repo, "add", *paths)
        _git(repo, "commit", "-q", "-m", "initial")


def _green_row(sha: str, *, finished_at: str = "2026-12-12T10:00:00+00:00") -> dict:
    """Build the canonical full-suite green row used by fixture tests.

    Before: ``sha`` identifies the commit tested by a successful full suite.
    During: populate the exact fields consumed by the preflight green predicate.
    After: return a serializable row suitable for ``last-run.json`` or JSONL.
    """
    return {
        "status": "finished",
        "exit_code": 0,
        "level": "all",
        "args_mode": "default_discovery",
        "tested_commit_sha": sha,
        "finished_at": finished_at,
    }


def test_b01_tests_since_green_includes_changed_and_added_test_files(
    tmp_path: Path,
) -> None:
    """Discover changed and added test files from the last green commit.

    Before: a fixture repository has a green base commit and two later test-file changes.
    During: run preflight with the ordinary diff source empty to isolate the new source.
    After: both file paths and their node-ids are included from ``tests_since_green``.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    existing = repo / "tests" / "test_existing.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("def test_existing():\n    assert True\n", encoding="utf-8")
    _init_fixture_git(repo, "tests/test_existing.py")
    green_sha = _git(repo, "rev-parse", "HEAD")

    existing.write_text(
        "def test_existing():\n    assert True\n\n\ndef test_changed():\n    assert True\n",
        encoding="utf-8",
    )
    added = repo / "tests" / "test_added.py"
    added.write_text("def test_added():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "tests/test_existing.py", "tests/test_added.py")
    _git(repo, "commit", "-q", "-m", "change tests")

    last_run = tmp_path / "last-run.json"
    last_run.write_text(json.dumps(_green_row(green_sha)) + "\n", encoding="utf-8")
    report = sp.run_preflight(
        repo,
        base=green_sha,
        history_path=tmp_path / "run_history.jsonl",
        last_run_path=last_run,
        output_path=tmp_path / "last-preflight.json",
        changed_files=[],
        execute=False,
    )

    source = report["sources"]["tests_since_green"]
    assert source["status"] == "included"
    assert source["sha"] == green_sha
    assert source["files"] == ["tests/test_added.py", "tests/test_existing.py"]
    assert "tests/test_existing.py::test_changed" in report["candidates"]
    assert "tests/test_added.py::test_added" in report["candidates"]


def test_b01b_tests_since_green_is_empty_when_green_equals_head_or_has_no_test_diff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep valid empty green-baseline evidence from forcing a partial verdict.

    Before: one fixture has ``verde == HEAD`` and another has only a non-test
        commit after the green baseline.
    During: isolate the new source by making the other five sources included
        with no tests, then run preflight for both repository states.
    After: both reports preserve the green SHA, expose an empty source, and
        remain ``VERDE`` rather than treating the empty diff as an evidence gap.
    """
    included = {
        "status": "included",
        "tests": [],
        "files": [],
        "cause": "stub",
    }
    monkeypatch.setattr(
        sp,
        "_latest_failure_source",
        lambda *args, **kwargs: included.copy(),
    )
    monkeypatch.setattr(sp, "_source_diff", lambda *args, **kwargs: included.copy())
    monkeypatch.setattr(
        sp, "_source_importers", lambda *args, **kwargs: included.copy()
    )
    monkeypatch.setattr(
        sp, "_source_non_py_consumers", lambda *args, **kwargs: included.copy()
    )
    monkeypatch.setattr(
        sp, "_source_producer_citations", lambda *args, **kwargs: included.copy()
    )

    same_head_repo = tmp_path / "same-head"
    same_head_repo.mkdir()
    (same_head_repo / "source.txt").write_text("base\n", encoding="utf-8")
    _init_fixture_git(same_head_repo, "source.txt")
    same_head_green_sha = _git(same_head_repo, "rev-parse", "HEAD")
    same_head_last_run = tmp_path / "same-head-last-run.json"
    same_head_last_run.write_text(
        json.dumps(_green_row(same_head_green_sha)) + "\n", encoding="utf-8"
    )
    same_head_report = sp.run_preflight(
        same_head_repo,
        history_path=tmp_path / "same-head-history.jsonl",
        last_run_path=same_head_last_run,
        output_path=tmp_path / "same-head-preflight.json",
        changed_files=[],
        execute=False,
    )

    same_head_source = same_head_report["sources"]["tests_since_green"]
    assert same_head_source["status"] == "empty"
    assert "sha" in same_head_source
    assert same_head_source["sha"] == same_head_green_sha
    assert same_head_source["tests"] == []
    assert same_head_source["files"] == []
    assert same_head_report["verdict"] == "VERDE"

    non_test_repo = tmp_path / "non-test-diff"
    non_test_repo.mkdir()
    (non_test_repo / "source.txt").write_text("base\n", encoding="utf-8")
    _init_fixture_git(non_test_repo, "source.txt")
    non_test_green_sha = _git(non_test_repo, "rev-parse", "HEAD")
    (non_test_repo / "source.txt").write_text("changed\n", encoding="utf-8")
    _git(non_test_repo, "add", "source.txt")
    _git(non_test_repo, "commit", "-q", "-m", "change non-test file")
    non_test_last_run = tmp_path / "non-test-last-run.json"
    non_test_last_run.write_text(
        json.dumps(_green_row(non_test_green_sha)) + "\n", encoding="utf-8"
    )
    non_test_report = sp.run_preflight(
        non_test_repo,
        history_path=tmp_path / "non-test-history.jsonl",
        last_run_path=non_test_last_run,
        output_path=tmp_path / "non-test-preflight.json",
        changed_files=[],
        execute=False,
    )

    non_test_source = non_test_report["sources"]["tests_since_green"]
    assert non_test_source["status"] == "empty"
    assert "sha" in non_test_source
    assert non_test_source["sha"] == non_test_green_sha
    assert non_test_source["tests"] == []
    assert non_test_source["files"] == []
    assert non_test_report["verdict"] == "VERDE"


def test_b02_tests_since_green_is_partial_without_any_green_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Treat absent or non-green history as an explicit evidence gap.

    Before: no last-run artifact exists and history contains no qualifying green row.
    During: build a discovery-only report with no changed-file override.
    After: the new source is partial, contributes no tests, and makes the verdict partial.
    """
    history = tmp_path / "run_history.jsonl"
    _write_history(history, [{"status": "started", "level": "all"}])
    report = sp.run_preflight(
        tmp_path,
        history_path=history,
        last_run_path=tmp_path / "missing-last-run.json",
        output_path=tmp_path / "last-preflight.json",
        changed_files=[],
        execute=False,
    )

    source = report["sources"]["tests_since_green"]
    assert source["status"] == "partial"
    assert source["tests"] == []
    assert source["sha"] is None
    assert report["verdict"] == "PARCIAL"
    assert "sin verde" in source["cause"]

    included = {
        "status": "included",
        "tests": [],
        "files": [],
        "cause": "stub",
    }
    monkeypatch.setattr(
        sp,
        "_latest_failure_source",
        lambda *args, **kwargs: included.copy(),
    )
    monkeypatch.setattr(sp, "_source_diff", lambda *args, **kwargs: included.copy())
    monkeypatch.setattr(
        sp, "_source_importers", lambda *args, **kwargs: included.copy()
    )
    monkeypatch.setattr(
        sp, "_source_non_py_consumers", lambda *args, **kwargs: included.copy()
    )
    monkeypatch.setattr(
        sp,
        "_source_producer_citations",
        lambda *args, **kwargs: included.copy(),
    )
    isolated_report = sp.run_preflight(
        tmp_path,
        history_path=history,
        last_run_path=tmp_path / "missing-last-run-isolated.json",
        output_path=tmp_path / "last-preflight-isolated.json",
        changed_files=[],
        execute=False,
    )

    assert isolated_report["sources"]["tests_since_green"]["status"] == "partial"
    assert isolated_report["verdict"] == "PARCIAL"


def test_b03_only_default_discovery_full_suite_rows_are_green(tmp_path: Path) -> None:
    """Apply every field of the canonical green-row predicate.

    Before: history has focal, explicit-args, and fully qualifying rows.
    During: resolve the newest acceptable row through the fallback history reader.
    After: the two non-green rows are rejected and the qualifying row is selected.
    """
    history = tmp_path / "run_history.jsonl"
    rows = [
        _green_row("focal-sha", finished_at="2026-12-12T08:00:00+00:00")
        | {"level": "focal"},
        _green_row("explicit-sha", finished_at="2026-12-12T09:00:00+00:00")
        | {"args_mode": "explicit_args"},
        _green_row("failed-sha", finished_at="2026-12-12T11:00:00+00:00")
        | {"exit_code": 5},
        _green_row("default-sha", finished_at="2026-12-12T07:00:00+00:00"),
    ]
    _write_history(history, rows)

    sha, cause = sp._latest_green_commit(tmp_path / "missing-last-run.json", history)

    assert sha == "default-sha"
    assert "fallback de run_history" in cause


def test_b04_unresolvable_and_non_ancestor_green_commits_are_partial(
    tmp_path: Path,
) -> None:
    """Report unresolved and valid-but-unrelated green SHAs without raising.

    Before: one last-run row names a missing SHA and another names a commit on a sibling branch.
    During: evaluate both rows against the fixture repository HEAD.
    After: each result is partial and clears ``sha`` because ancestry is unproven.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "source.txt"
    source.write_text("base\n", encoding="utf-8")
    _init_fixture_git(repo, "source.txt")
    main_branch = _git(repo, "branch", "--show-current")
    _git(repo, "checkout", "-q", "-b", "sibling")
    sibling = repo / "sibling.txt"
    sibling.write_text("sibling\n", encoding="utf-8")
    _git(repo, "add", "sibling.txt")
    _git(repo, "commit", "-q", "-m", "sibling commit")
    sibling_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", main_branch)

    history = tmp_path / "run_history.jsonl"
    missing_last_run = tmp_path / "missing-sha.json"
    missing_last_run.write_text(
        json.dumps(_green_row("does-not-exist")) + "\n", encoding="utf-8"
    )
    missing = sp._source_tests_since_green(repo, "HEAD", history, missing_last_run)
    assert missing["status"] == "partial"
    assert missing["sha"] is None

    non_ancestor_last_run = tmp_path / "non-ancestor.json"
    non_ancestor_last_run.write_text(
        json.dumps(_green_row(sibling_sha)) + "\n", encoding="utf-8"
    )
    non_ancestor = sp._source_tests_since_green(
        repo, "HEAD", history, non_ancestor_last_run
    )
    assert non_ancestor["status"] == "partial"
    assert non_ancestor["sha"] is None


def test_b05_candidates_are_exactly_the_other_five_sources_without_green(
    tmp_path: Path,
) -> None:
    """Keep the candidate set exact when the new source has no green baseline.

    Before: a source module and its importing test are committed, with no green artifact.
    During: compare candidates against the union of the five pre-existing sources.
    After: tests_since_green contributes only partial status and no node-ids. This is the
        set-exact control that ``test_a05_real_ancestor_cases_are_included_or_explicitly_partial``
        does not cover because that test checks membership only.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from src import calc\n\n\ndef test_add():\n    assert calc.add(1, 1) == 2\n",
        encoding="utf-8",
    )
    _init_fixture_git(repo, "src/calc.py", "tests/test_calc.py")

    report = sp.run_preflight(
        repo,
        history_path=tmp_path / "run_history.jsonl",
        last_run_path=tmp_path / "missing-last-run.json",
        output_path=tmp_path / "last-preflight.json",
        changed_files=["src/calc.py"],
        execute=False,
    )
    other_sources = (
        "previous_failures",
        "diff",
        "importers",
        "non_py_consumers",
        "producer_citations",
    )
    expected = {
        test for name in other_sources for test in report["sources"][name]["tests"]
    }
    assert set(report["candidates"]) == expected
    assert report["sources"]["tests_since_green"]["tests"] == []


def test_b06_execute_false_does_not_invoke_candidate_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Preserve discovery-only execution semantics with the new source present.

    Before: a changed test file would produce a candidate and the green baseline is absent.
    During: replace the candidate runner and call preflight with ``execute=False``.
    After: no candidate runner invocation occurs, so pytest cannot be launched.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    test_file = repo / "tests" / "test_candidate.py"
    test_file.parent.mkdir()
    test_file.write_text("def test_candidate():\n    assert True\n", encoding="utf-8")
    calls: list[object] = []

    def _unexpected_runner(*args: object, **kwargs: object) -> dict:
        calls.append((args, kwargs))
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _unexpected_runner)
    sp.run_preflight(
        repo,
        history_path=tmp_path / "run_history.jsonl",
        last_run_path=tmp_path / "missing-last-run.json",
        output_path=tmp_path / "last-preflight.json",
        changed_files=["tests/test_candidate.py"],
        execute=False,
    )

    assert calls == []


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


@contextlib.contextmanager
def _shared_ast_analysis():
    """Analyze each text once while the block runs (WOT-2026-069q).

    Before: ``sp.ast`` and ``sp._ast_imports`` are the production objects.
    During: replace only those two names: ``parse`` is cached by its arguments
        (the whole text and ``filename``) and ``_ast_imports`` by tree identity,
        returning a ``frozenset``. Of the five ``ast.parse`` calls of the
        program, the A05 test reaches two: ``_nodeids_for_file`` and
        ``find_static_importers``. No automatic barrier stops production from
        mutating a shared tree; today none of them does.
    After: yield ``parse``; empty both caches and restore both names, also on
        error.
    """
    with pytest.MonkeyPatch.context() as patch:
        shared_ast = types.ModuleType("ast")
        shared_ast.__dict__.update(ast.__dict__)
        parse = functools.lru_cache(maxsize=None)(ast.parse)
        shared_ast.parse = parse
        real_imports = sp._ast_imports
        imports = functools.lru_cache(maxsize=None)(
            lambda tree: frozenset(real_imports(tree))
        )
        patch.setattr(sp, "ast", shared_ast)
        patch.setattr(sp, "_ast_imports", imports)
        try:
            yield parse
        finally:
            parse.cache_clear()
            imports.cache_clear()


A05_CASES = (
    # Included since WOT-2026-370d's non-py basename source: this diff
    # changes .agent/config/agents.json, and test_guard_paths.py's own
    # fixture helper (_make_agents_json) writes a throwaway local file with
    # that same generic basename, which the textual scan cannot distinguish
    # from a real reference (declared over-inclusion limit, see
    # find_runtime_text_consumers docstring). Not a static import of
    # encoding_guard either way.
    (
        "e0cd26a2",
        "tests/test_guard_paths.py::TestWot2026052c::test_versioned_tree_has_no_protected_path_matches",
        "included",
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
    # Included since WOT-2026-370d's non-py basename source: this diff
    # changes .agent/rules/common/flight_push_policy.md, and this node-id's
    # OWN FILE (test_doc_arranque_frio_consistencia.py) contains a genuine
    # literal reference to "flight_push_policy.md" in two sibling tests
    # (test_bootstrap_ciclo_sin_push_por_ticket:93 and
    # test_quickstart_push_policy_remission:118) -- a real textual
    # dependency the AST importer source cannot see (path built by joining
    # string components, never a single ".py"-importable module name). File
    # granularity sweeps in every node-id of that file, same as the
    # pre-existing AST importer source; this node-id has no static import of
    # the changed flight scripts either way.
    (
        "9a467d51",
        "tests/unit/test_doc_arranque_frio_consistencia.py::test_flight_supervision_unique_threshold_block",
        "included",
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
    with _shared_ast_analysis():
        for sha, nodeid, expected in A05_CASES:
            assert _git(root, "cat-file", "-t", sha) == "commit"
            report = sp.run_preflight(
                root,
                base=sha,
                history_path=tmp_path / f"{sha}.jsonl",
                last_run_path=tmp_path / "no-green-last-run.json",
                output_path=tmp_path / f"{sha}.last-preflight.json",
                execute=False,
            )
            # A case is covered by its own node-id or by its whole file (WOT-2026-428f returns the file when it may hide tests).
            listed = {nodeid, nodeid.split("::", 1)[0]} & set(report["candidates"])
            if expected == "included":
                assert listed, (sha, report)
            else:
                assert not listed, (sha, report)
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


def test_d01_history_missing_and_history_present_without_ids_are_distinguishable(
    tmp_path: Path,
) -> None:
    """A pure call distinguishes an absent history from one without failed ids.

    WOT-2026-370d d-01: a consumer must be able to branch on a structured
    ``reason`` field without parsing the free-text ``cause`` string.
    """
    missing = sp._latest_failure_source(tmp_path / "does-not-exist.jsonl")
    assert missing["status"] == "partial"
    assert missing["reason"] == "history_missing"

    present_without_ids = tmp_path / "present.jsonl"
    _write_history(
        present_without_ids,
        [
            {
                "status": "finished",
                "level": "all",
                "finished_at": "2026-12-08T10:00:00+00:00",
                "failed_test_ids": [],
            }
        ],
    )
    without_ids = sp._latest_failure_source(present_without_ids)
    assert without_ids["status"] == "partial"
    assert without_ids["reason"] == "history_present_without_ids"

    assert missing["reason"] != without_ids["reason"]


def test_d02_run_candidates_invokes_one_process_per_unique_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M unique files cap the pytest invocations at M, never at N node-ids."""
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    candidates = [
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two",
        "tests/test_a.py::test_three",
        "tests/test_b.py::test_four",
        "tests/test_b.py::test_five",
        "tests/test_b.py::test_six",
    ]
    execution = sp._run_candidates(tmp_path, candidates)
    assert execution["status"] == "green"
    assert len(calls) == 2


def test_d03_grouped_red_stops_before_the_next_file(tmp_path: Path) -> None:
    """A red result in the first file's grouped run prevents the next file."""
    repo = tmp_path
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    sentinel = repo / "file2_ran.txt"
    (tests_dir / "test_file1.py").write_text(
        "def test_red():\n    assert False\n\n\ndef test_green():\n    assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_file2.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_marks_execution():\n"
        f"    Path({sentinel.as_posix()!r}).write_text('ran')\n"
        "    assert True\n",
        encoding="utf-8",
    )
    candidates = [
        "tests/test_file1.py::test_red",
        "tests/test_file1.py::test_green",
        "tests/test_file2.py::test_marks_execution",
    ]
    execution = sp._run_candidates(repo, candidates)
    assert execution["status"] == "red"
    assert execution["first_red"]["candidate"] == "tests/test_file1.py"
    assert not sentinel.exists()


def test_d07_run_candidates_timeout_is_fail_open_and_reports_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An expired candidate process returns a distinct non-raising timeout."""
    calls: list[dict] = []

    def _timeout_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess:
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(sp.subprocess, "run", _timeout_run)

    execution = sp._run_candidates(
        tmp_path,
        ["tests/test_timeout.py::test_candidate"],
        budget_seconds=0.001,
    )

    assert execution == {
        "status": "timeout",
        "first_red": None,
        "budget_exceeded_after": ["tests/test_timeout.py"],
    }
    assert len(calls) == 1


def test_run_candidates_chunks_contiguously_within_cmdline_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Large candidate files become contiguous greedy argv-sized chunks."""
    calls: list[list[str]] = []

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    long_ids = [
        f"tests/test_long.py::test_{index:03d}_{'x' * 90}" for index in range(500)
    ]
    candidates = [*long_ids, "tests/test_small.py::test_one"]

    execution = sp._run_candidates(tmp_path, candidates)

    assert execution["status"] == "green"
    assert len(calls) > 1
    node_chunks = [command[command.index("--maxfail=1") + 1 :] for command in calls]
    assert node_chunks[-1] == ["tests/test_small.py::test_one"]
    assert [nodeid for chunk in node_chunks for nodeid in chunk] == candidates
    for command in calls:
        assert len(subprocess.list2cmdline(command)) <= sp.CMDLINE_BUDGET
    for index in range(len(node_chunks) - 1):
        current = node_chunks[index]
        following = node_chunks[index + 1]
        if current[0].split("::", 1)[0] == following[0].split("::", 1)[0]:
            proposed = [*current, following[0]]
            assert (
                len(
                    subprocess.list2cmdline(
                        [
                            sys.executable,
                            "-m",
                            "pytest",
                            "-q",
                            "-p",
                            "no:cacheprovider",
                            "--maxfail=1",
                            *proposed,
                        ]
                    )
                )
                > sp.CMDLINE_BUDGET
            )


def test_run_candidates_preserves_special_nodeids_in_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Spaces, brackets and Unicode remain literal argv node-id elements."""
    calls: list[list[str]] = []

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    candidates = [
        "tests/test special [x].py::test spaced",
        "tests/test special [x].py::test[uno]",
        "tests/test special [x].py::test_áé",
    ]

    execution = sp._run_candidates(tmp_path, candidates)

    assert execution["status"] == "green"
    assert len(calls) == 1
    command = calls[0]
    nodeids = command[command.index("--maxfail=1") + 1 :]
    assert nodeids == candidates
    assert all(not nodeid.startswith("@") for nodeid in command)
    assert len(subprocess.list2cmdline(command)) <= sp.CMDLINE_BUDGET


def test_run_candidates_red_chunk_stops_all_later_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A red second chunk prevents its third chunk and later files."""
    calls: list[list[str]] = []

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(
            command,
            3 if len(calls) == 2 else 0,
            stdout="green output\n",
            stderr="red output\n",
        )

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    first_file = [
        f"tests/test_red.py::test_{index:03d}_{'x' * 90}" for index in range(500)
    ]
    candidates = [*first_file, "tests/test_later.py::test_never_called"]

    execution = sp._run_candidates(tmp_path, candidates)

    assert execution["status"] == "red"
    assert execution["first_red"]["candidate"] == "tests/test_red.py"
    assert execution["first_red"]["exit_code"] == 3
    assert len(calls) == 2


def test_run_candidates_command_too_long_is_structured_without_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An individually oversized node-id fails closed before invocation."""
    calls: list[list[str]] = []

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    nodeid = "tests/test_giant.py::test_" + ("x" * sp.CMDLINE_BUDGET)

    execution = sp._run_candidates(tmp_path, [nodeid])

    assert execution["status"] == "command_too_long"
    assert execution["first_red"] is None
    assert execution["candidate"] == "tests/test_giant.py"
    assert execution["nodeid"] == nodeid
    assert isinstance(execution["length"], int)
    assert execution["budget"] == sp.CMDLINE_BUDGET
    assert execution["length"] > sp.CMDLINE_BUDGET
    assert calls == []


def test_run_candidates_oserror_is_red_and_stops_later_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An OS-level process launch failure is reported and does not escape."""
    calls: list[list[str]] = []

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        raise OSError(206, "The filename or extension is too long")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    candidates = [
        *[
            f"tests/test_oserror.py::test_{index:03d}_{'x' * 90}"
            for index in range(500)
        ],
        "tests/test_later.py::test_never_called",
    ]

    execution = sp._run_candidates(tmp_path, candidates)

    assert execution["status"] == "red"
    assert execution["first_red"]["candidate"] == "tests/test_oserror.py"
    assert execution["first_red"]["exit_code"] == 206
    assert (
        "The filename or extension is too long"
        in execution["first_red"]["output_tail"][0]
    )
    assert len(execution["first_red"]["output_tail"]) <= 10
    assert len(calls) == 1


def test_run_candidates_recalculates_timeout_per_chunk_and_tracks_files_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each chunk gets a fresh remaining budget and each file is listed once."""
    calls: list[tuple[list[str], dict[str, object]]] = []
    clock_values = iter(range(30))
    observed_clock: list[int] = []

    def _monotonic() -> int:
        value = next(clock_values)
        observed_clock.append(value)
        return value

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append((command, kwargs))
        if "tests/test_clock_b.py::test_only" in command:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.time, "monotonic", _monotonic)
    monkeypatch.setattr(sp.subprocess, "run", _fake_run)
    candidates = [
        *[
            f"tests/test_clock_a.py::test_{index:03d}_{'x' * 90}"
            for index in range(500)
        ],
        "tests/test_clock_b.py::test_only",
    ]

    execution = sp._run_candidates(tmp_path, candidates, budget_seconds=10)

    assert execution["status"] == "timeout"
    assert execution["budget_exceeded_after"] == [
        "tests/test_clock_a.py",
        "tests/test_clock_b.py",
    ]
    assert len(execution["budget_exceeded_after"]) == len(
        set(execution["budget_exceeded_after"])
    )
    timeouts = [kwargs["timeout"] for _command, kwargs in calls]
    assert timeouts == [
        10 - (value - observed_clock[0]) for value in observed_clock[1:]
    ]


def test_run_candidates_budget_expiry_before_chunk_does_not_invoke_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An exhausted remaining budget returns timeout before subprocess.run."""
    calls: list[list[str]] = []
    clock_values = iter([0.0, 1.0])
    monkeypatch.setattr(sp.time, "monotonic", lambda: next(clock_values))

    def _fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", _fake_run)

    execution = sp._run_candidates(
        tmp_path, ["tests/test_expired.py::test_candidate"], budget_seconds=1
    )

    assert execution == {
        "status": "timeout",
        "first_red": None,
        "budget_exceeded_after": [],
    }
    assert calls == []


def test_run_candidates_timeout_names_remaining_chunks_in_same_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A timeout reports later chunks of the current file, not just its chunk."""
    monkeypatch.setattr(sp, "CMDLINE_BUDGET", 180)
    monkeypatch.setattr(
        sp.sys, "executable", "python"
    )  # el tamaño no depende del intérprete
    candidates = [
        f"tests/test_chunks.py::test_{index}_{'x' * 40}" for index in range(3)
    ]
    commands = []

    def _timeout(command: object, *_args: object, **_kwargs: object) -> object:
        commands.append(command)
        raise subprocess.TimeoutExpired(["pytest"], 1)

    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", _timeout)
    execution = sp._run_candidates(
        tmp_path,
        candidates,
        budget_seconds=10,
        kill_process_tree=True,
    )

    assert execution["status"] == "timeout"
    assert execution["unfinished_candidates"] == candidates
    assert [arg for arg in commands[0] if arg in candidates] == candidates[:1]


def test_run_candidate_with_tree_timeout_kills_on_base_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected communicate exceptions still clean the process tree."""
    killed: list[object] = []

    class _FakeProcess:
        pid = 12345

        def communicate(self, *, timeout: float) -> tuple[str, str]:
            raise KeyboardInterrupt

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            raise AssertionError("the tree helper should own cleanup")

    monkeypatch.setattr(sp.subprocess, "Popen", lambda *_a, **_k: _FakeProcess())
    monkeypatch.setattr(
        sp, "_kill_process_tree", lambda process: killed.append(process)
    )

    with pytest.raises(KeyboardInterrupt):
        sp._run_candidate_with_tree_timeout(
            ["pytest"],
            {"cwd": Path("."), "capture_output": True, "text": True},
            1.0,
        )
    assert len(killed) == 1


def test_d04_find_runtime_text_consumers_detects_non_py_literal_reference(
    tmp_path: Path,
) -> None:
    """A changed .agent/ yaml with no .py diff still surfaces its reader test."""
    repo = tmp_path
    (repo / ".agent" / "config").mkdir(parents=True)
    yaml_path = repo / ".agent" / "config" / "guard_wiring_policy.yaml"
    yaml_path.write_text("rules: []\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_reads_yaml.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_reads_yaml():\n"
        "    content = Path('.agent/config/guard_wiring_policy.yaml').read_text()\n"
        "    assert content\n",
        encoding="utf-8",
    )
    (tests_dir / "test_unrelated.py").write_text(
        "def test_unrelated():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(
        repo,
        "add",
        ".agent/config/guard_wiring_policy.yaml",
        "tests/test_reads_yaml.py",
        "tests/test_unrelated.py",
    )
    _git(repo, "commit", "-q", "-m", "initial")

    consumers = sp.find_runtime_text_consumers(
        repo, [".agent/config/guard_wiring_policy.yaml"]
    )
    assert consumers == ["tests/test_reads_yaml.py"]


def test_d04_and_d05_preflight_includes_non_py_consumer_without_any_python_diff(
    tmp_path: Path,
) -> None:
    """Mirrors the f898f512 case: a non-.py diff still surfaces its reader test.

    Also covers d-05 on the mechanism that just fired: the report stays
    ``is_gate=False`` and writes no canonical runner seal.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".agent" / "rules" / "common").mkdir(parents=True)
    policy = repo / ".agent" / "rules" / "common" / "vuelo_pilares.md"
    policy.write_text("# pilares\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_pilares_fresh.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_pilares_fresh():\n"
        "    Path('.agent/rules/common/vuelo_pilares.md').read_text()\n"
        "    assert True\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(
        repo,
        "add",
        ".agent/rules/common/vuelo_pilares.md",
        "tests/test_pilares_fresh.py",
    )
    _git(repo, "commit", "-q", "-m", "initial")
    base = _git(repo, "rev-parse", "HEAD")
    policy.write_text("# pilares actualizado\n", encoding="utf-8")
    _git(repo, "add", ".agent/rules/common/vuelo_pilares.md")
    _git(repo, "commit", "-q", "-m", "update policy")

    seals_dir = repo / ".agent" / "runtime" / "pytest-safe"
    report = sp.run_preflight(
        repo,
        base=base,
        history_path=seals_dir / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        execute=False,
    )
    assert "tests/test_pilares_fresh.py::test_pilares_fresh" in report["candidates"]
    assert report["is_gate"] is False
    assert not (seals_dir / "last-run.json").exists()
    assert not (seals_dir / "last-run.log").exists()
    assert not (seals_dir / "run_history.jsonl").exists()


def test_d04_removing_the_new_source_drops_the_non_py_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control positivo: without the new source, the non-.py candidate is gone."""
    repo = tmp_path
    (repo / ".agent" / "config").mkdir(parents=True)
    (repo / ".agent" / "config" / "guard_wiring_policy.yaml").write_text(
        "rules: []\n", encoding="utf-8"
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_reads_yaml.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_reads_yaml():\n"
        "    content = Path('.agent/config/guard_wiring_policy.yaml').read_text()\n"
        "    assert content\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sp, "find_runtime_text_consumers", lambda *a, **k: [])
    report = sp.run_preflight(
        repo,
        history_path=tmp_path / "run_history.jsonl",
        output_path=tmp_path / "last-preflight.json",
        changed_files=[".agent/config/guard_wiring_policy.yaml"],
        execute=False,
    )
    assert "tests/test_reads_yaml.py::test_reads_yaml" not in report["candidates"]


def test_a05_9a467d51_included_case_depends_on_the_new_non_py_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control positivo (CO-288 2026-12-09): 9a467d51 es un hallazgo REAL, no un floor assertion.

    Sin ``find_runtime_text_consumers``, este SHA real ya NO debe incluir el
    node-id: eso demuestra que el cambio de A05_CASES de ``partial`` a
    ``included`` depende GENUINAMENTE de la fuente nueva de WOT-2026-370d, no
    de un comportamiento que el AST importer ya daba antes de este ticket.
    """
    root = Path(__file__).resolve().parents[2]
    sha = "9a467d51"
    nodeid = (
        "tests/unit/test_doc_arranque_frio_consistencia.py::"
        "test_flight_supervision_unique_threshold_block"
    )
    assert _git(root, "cat-file", "-t", sha) == "commit"

    # El control mide solo la fuente no-.py: el propio fichero de test del
    # node-id se excluye del diff, porque cualquier commit posterior que lo toque
    # (p. ej. 45f185777, WOT-2026-387f) lo meteria por la fuente `diff` y
    # volveria rojo el control sin relacion con `find_runtime_text_consumers`.
    test_file = nodeid.split("::", 1)[0]
    changed = [
        path
        for path in _git(root, "diff", "--name-only", f"{sha}..HEAD").splitlines()
        if path and path != test_file
    ]
    monkeypatch.setattr(sp, "find_runtime_text_consumers", lambda *a, **k: [])
    report = sp.run_preflight(
        root,
        base=sha,
        history_path=tmp_path / f"{sha}.jsonl",
        last_run_path=tmp_path / "no-green-last-run.json",
        output_path=tmp_path / f"{sha}.last-preflight.json",
        changed_files=changed,
        execute=False,
    )
    assert nodeid not in report["candidates"]


def test_a05_e0cd26a2_included_case_depends_on_the_new_non_py_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control positivo (CO-288 2026-12-09): e0cd26a2 tambien depende de la fuente nueva.

    Sobre-inclusion declarada (colision con el fixture generico ``agents.json``
    de ``test_guard_paths.py``), pero igualmente depende del mecanismo nuevo,
    no de comportamiento preexistente: sin la fuente nueva, el node-id
    desaparece.
    """
    root = Path(__file__).resolve().parents[2]
    sha = "e0cd26a2"
    nodeid = (
        "tests/test_guard_paths.py::TestWot2026052c::"
        "test_versioned_tree_has_no_protected_path_matches"
    )
    assert _git(root, "cat-file", "-t", sha) == "commit"

    # The control measures only the non-Python source.  This test file may
    # itself be part of the diff after WOT-2026-531 added tests/test_guard_paths.py;
    # exclude it and .agent Python sources so ordinary diff/importer sources
    # cannot mask the control.
    test_file = nodeid.split("::", 1)[0]
    changed = [
        path
        for path in _git(root, "diff", "--name-only", f"{sha}..HEAD").splitlines()
        if path
        and path != test_file
        and not (path.startswith(".agent/") and path.endswith(".py"))
    ]
    monkeypatch.setattr(sp, "find_runtime_text_consumers", lambda *a, **k: [])
    report = sp.run_preflight(
        root,
        base=sha,
        history_path=tmp_path / f"{sha}.jsonl",
        last_run_path=tmp_path / "no-green-last-run.json",
        output_path=tmp_path / f"{sha}.last-preflight.json",
        changed_files=changed,
        execute=False,
    )
    assert nodeid not in report["candidates"]


def test_d06_execute_true_detects_a_seeded_mutant_before_any_canonical_suite_invocation(
    tmp_path: Path,
) -> None:
    """A mutant committed to an imported module is caught by execution alone.

    WOT-2026-370d d-06 (HERMETIC per CO-288 2026-12-09 decision, NOT wired to
    any automated path -- see module docstring / Non-goals: real wiring into
    ``run_pytest_safe.py`` is deferred debt for WOT-2026-370e). This exercises
    the preflight mechanism end-to-end as a plain function call: a mutant
    seeded in a disposable fixture repo's imported module is detected by
    ``run_preflight(execute=True)`` with zero invocation of the canonical
    ``--level all`` suite anywhere in this test.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from src import calc\n\n\ndef test_add():\n    assert calc.add(2, 2) == 4\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(repo, "add", "src/calc.py", "tests/test_calc.py")
    _git(repo, "commit", "-q", "-m", "initial")
    base = _git(repo, "rev-parse", "HEAD")

    # Siembra el mutante en el modulo importado (copia desechable de tmp_path).
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    _git(repo, "add", "src/calc.py")
    _git(repo, "commit", "-q", "-m", "mutante: resta en vez de suma")

    discovery_only = sp.run_preflight(
        repo,
        base=base,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight-discovery.json",
        execute=False,
    )
    assert "tests/test_calc.py::test_add" in discovery_only["candidates"]
    assert discovery_only["execution"]["status"] == "not_run"

    executed = sp.run_preflight(
        repo,
        base=base,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight-executed.json",
        execute=True,
    )
    assert "tests/test_calc.py::test_add" in executed["candidates"]
    assert executed["execution"]["status"] == "red"
    assert executed["execution"]["first_red"]["candidate"] == "tests/test_calc.py"


def test_t3_a_literal_producer_citation_includes_registry_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A changed cited producer selects the registry guard, and only the new source does."""
    repo = tmp_path / "repo"
    repo.mkdir()
    nodeid = _write_registry_guard_test(repo)
    _write_producer_registry(
        repo,
        "productores:\n"
        "  - ruta_o_patron: scripts/flight/ctx_tick.py\n"
        "    script_linea: 'scripts/flight/ctx_tick.py:235'\n",
    )
    _init_fixture_git(
        repo,
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_check_producer_registry.py",
    )

    report = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        changed_files=["scripts/flight/ctx_tick.py"],
        execute=False,
    )
    assert nodeid in report["candidates"]
    assert report["sources"]["producer_citations"]["status"] == "included"

    monkeypatch.setattr(
        sp,
        "_source_producer_citations",
        lambda *args, **kwargs: {
            "status": "empty",
            "tests": [],
            "files": [],
            "cause": "x",
        },
    )
    mutant = sp.run_preflight(
        repo,
        history_path=repo / "run_history-mutant.jsonl",
        output_path=repo / "last-preflight-mutant.json",
        changed_files=["scripts/flight/ctx_tick.py"],
        execute=False,
    )
    assert nodeid not in mutant["candidates"]


def test_t3_b_deleted_cited_producer_is_discovered_with_explicit_deleted_filter(
    tmp_path: Path,
) -> None:
    """A deleted cited producer selects the guard even though ACMR omits deletions."""
    repo = tmp_path / "repo"
    repo.mkdir()
    nodeid = _write_registry_guard_test(repo)
    producer = repo / "scripts" / "flight" / "ctx_tick.py"
    producer.parent.mkdir(parents=True, exist_ok=True)
    producer.write_text("def tick():\n    return True\n", encoding="utf-8")
    _write_producer_registry(
        repo,
        "productores:\n"
        "  - ruta_o_patron: scripts/flight/ctx_tick.py\n"
        "    script_linea: 'scripts/flight/ctx_tick.py:1'\n",
    )
    _init_fixture_git(
        repo,
        "scripts/flight/ctx_tick.py",
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_check_producer_registry.py",
    )
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "scripts/flight/ctx_tick.py")
    _git(repo, "commit", "-q", "-m", "delete cited producer")

    assert "scripts/flight/ctx_tick.py" not in sp._diff_files(repo, base, "HEAD")
    assert sp._diff_files(repo, base, "HEAD", diff_filter="D") == [
        "scripts/flight/ctx_tick.py"
    ]
    report = sp.run_preflight(
        repo,
        base=base,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        execute=False,
    )
    assert nodeid in report["candidates"]
    assert report["sources"]["producer_citations"]["status"] == "included"


def test_t3_c_registry_yaml_text_consumer_remains_selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The existing textual source still selects a test that reads changed YAML."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_producer_registry(
        repo,
        "productores:\n"
        "  - ruta_o_patron: scripts/flight/other.py\n"
        "    script_linea: 'scripts/flight/other.py:1'\n",
    )
    test_file = repo / "tests" / "test_reads_producer_registry.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(
        "from pathlib import Path\n\n\n"
        "def test_reads_producer_registry():\n"
        "    assert Path('.agent/config/producer_registry.yaml').read_text()\n",
        encoding="utf-8",
    )
    nodeid = "tests/test_reads_producer_registry.py::test_reads_producer_registry"
    _init_fixture_git(
        repo,
        ".agent/config/producer_registry.yaml",
        "tests/test_reads_producer_registry.py",
    )

    report = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        changed_files=[".agent/config/producer_registry.yaml"],
        execute=False,
    )
    assert nodeid in report["candidates"]

    monkeypatch.setattr(sp, "find_runtime_text_consumers", lambda *a, **k: [])
    mutant = sp.run_preflight(
        repo,
        history_path=repo / "run_history-mutant.jsonl",
        output_path=repo / "last-preflight-mutant.json",
        changed_files=[".agent/config/producer_registry.yaml"],
        execute=False,
    )
    assert nodeid not in mutant["candidates"]


def test_t3_d_unreadable_producer_registry_is_partial_not_green(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An invalid registry is an evidence gap, never a valid empty registry."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_producer_registry(repo, "productores: [\n")
    _init_fixture_git(repo, ".agent/config/producer_registry.yaml")

    report = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        changed_files=["scripts/flight/ctx_tick.py"],
        execute=False,
    )
    source = report["sources"]["producer_citations"]
    assert source["status"] == "partial"
    assert set(source) == {"status", "tests", "files", "cause"}

    included = {"status": "included", "tests": [], "files": [], "cause": "stub"}
    monkeypatch.setattr(
        sp,
        "_latest_failure_source",
        lambda *args, **kwargs: {"status": "included", "tests": [], "cause": "stub"},
    )
    monkeypatch.setattr(sp, "_source_diff", lambda *args, **kwargs: included)
    monkeypatch.setattr(sp, "_source_importers", lambda *args, **kwargs: included)
    monkeypatch.setattr(
        sp, "_source_non_py_consumers", lambda *args, **kwargs: included
    )
    isolated = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight-isolated.json",
        changed_files=["scripts/flight/ctx_tick.py"],
        execute=False,
    )
    assert isolated["verdict"] == "PARCIAL"

    monkeypatch.setattr(sp, "_load_producer_registry", lambda path: ([], None))
    monkeypatch.setattr(sp, "_source_tests_since_green", lambda *a, **k: included)
    mutant = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight-mutant.json",
        changed_files=["scripts/flight/ctx_tick.py"],
        execute=False,
    )
    assert mutant["verdict"] == "VERDE"


def test_t3_e_pipe_glob_in_ruta_o_patron_selects_registry_guard(tmp_path: Path) -> None:
    """Pipe-separated fnmatch alternatives select a matching runtime path."""
    repo = tmp_path / "repo"
    repo.mkdir()
    nodeid = _write_registry_guard_test(repo)
    pattern = ".agent/runtime/flight/**/LATIDO*|.agent/runtime/flight/**/ARRANQUE*"
    _write_producer_registry(
        repo,
        "productores:\n"
        f"  - ruta_o_patron: '{pattern}'\n"
        "    script_linea: 'scripts/flight/other.py:1'\n",
    )
    changed = ".agent/runtime/flight/vuelo-x/LATIDO_FOO.md"
    assert changed != pattern.split("|")[0]
    _init_fixture_git(
        repo,
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_check_producer_registry.py",
    )

    report = sp.run_preflight(
        repo,
        history_path=repo / "run_history.jsonl",
        output_path=repo / "last-preflight.json",
        changed_files=[changed],
        execute=False,
    )
    assert nodeid in report["candidates"]
    assert report["sources"]["producer_citations"]["status"] == "included"


def test_diff_files_three_positional_args_preserve_acmr_compatibility(
    tmp_path: Path,
) -> None:
    """The legacy three-positional call keeps ACMR and excludes deletions."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "WOT test")
    _git(repo, "add", "old.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "added.txt").write_text("added\n", encoding="utf-8")
    _git(repo, "rm", "-q", "old.txt")
    _git(repo, "add", "added.txt")
    _git(repo, "commit", "-q", "-m", "replace old")

    assert sp._diff_files(repo, base, "HEAD") == ["added.txt"]
    assert sp._diff_files(repo, base, "HEAD", diff_filter="D") == ["old.txt"]


def test_preflight_always_reports_producer_citations_with_stable_shape(
    tmp_path: Path,
) -> None:
    """Every report exposes the producer-citation source contract."""
    report = sp.run_preflight(
        tmp_path,
        history_path=tmp_path / "run_history.jsonl",
        output_path=tmp_path / "last-preflight.json",
        changed_files=[],
        execute=False,
    )
    source = report["sources"]["producer_citations"]
    assert set(source) == {"status", "tests", "files", "cause"}
    assert source["status"] in {"partial", "empty", "included"}


def _gate_included(*tests: str) -> dict:
    """Return a source fixture with the legacy and gate fields separated."""
    return {
        "status": "included",
        "tests": list(tests),
        "files": [test.split("::", 1)[0] for test in tests],
        "cause": "fixture incluido",
    }


def test_gate_agents_json_selects_record_t3_lens_text_consumer() -> None:
    """A literal agents.json reader remains in the mandatory consumer census."""
    root = Path(__file__).resolve().parents[2]
    consumers = sp.find_runtime_text_consumers(root, [".agent/config/agents.json"])
    assert "tests/unit/test_record_t3_lens.py" in consumers


def test_gate_partial_optional_and_mandatory_partial_continue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Partial evidence remains visible but does not block the canonical suite."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_fixture_git(repo, "source.py")
    base = _git(repo, "rev-parse", "HEAD")
    included = _gate_included()
    optional_partial = {
        "status": "partial",
        "tests": [],
        "files": [],
        "cause": "opcional incompleto",
    }
    mandatory_partial = {
        "status": "partial",
        "tests": [],
        "files": [],
        "cause": "obligatorio incompleto",
    }
    calls: list[str] = []
    monkeypatch.setattr(sp, "_latest_failure_source", lambda *a, **k: included)
    monkeypatch.setattr(sp, "_source_diff", lambda *a, **k: included)
    monkeypatch.setattr(sp, "_source_importers", lambda *a, **k: optional_partial)
    monkeypatch.setattr(
        sp,
        "_source_non_py_consumers",
        lambda *a, **k: calls.append("consumers") or included,
    )
    monkeypatch.setattr(
        sp,
        "_source_producer_citations",
        lambda *a, **k: calls.append("producers") or included,
    )
    monkeypatch.setattr(
        sp,
        "_source_tests_since_green",
        lambda *a, **k: calls.append("green") or mandatory_partial,
    )
    report = sp.run_preflight(
        repo,
        base=base,
        changed_files=["source.py"],
        history_path=tmp_path / "history.jsonl",
        last_run_path=tmp_path / "last-run.json",
        output_path=tmp_path / "last-preflight.json",
        execute=False,
        gate=True,
    )
    assert calls == ["consumers", "producers", "green"]
    assert report["sources"]["importers"]["applicability"] == "partial"
    assert report["sources"]["importers"]["mandatory"] is False
    assert report["sources"]["tests_since_green"]["mandatory"] is True
    assert report["blocked"] is False
    assert report["blocking_reasons"] == []


def test_gate_red_consumer_blocks_and_persists_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A consumer failure blocks independently of the canonical suite."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_fixture_git(repo, "source.py")
    base = _git(repo, "rev-parse", "HEAD")
    included = _gate_included("tests/test_consumer.py::test_consumer")
    monkeypatch.setattr(sp, "_latest_failure_source", lambda *a, **k: included)
    for name in (
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_producer_citations",
        "_source_tests_since_green",
    ):
        monkeypatch.setattr(sp, name, lambda *a, **k: included)
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *a, **k: {
            "status": "red",
            "first_red": {
                "candidate": "tests/test_consumer.py",
                "exit_code": 1,
                "output_tail": ["assertion failed"],
            },
        },
    )
    report = sp.run_preflight(
        repo,
        base=base,
        changed_files=["source.py"],
        history_path=tmp_path / "history.jsonl",
        last_run_path=tmp_path / "last-run.json",
        output_path=tmp_path / "last-preflight.json",
        execute=True,
        gate=True,
    )
    assert report["execution"]["status"] == "red"
    assert report["blocked"] is True
    assert "tests/test_consumer.py" in " ".join(report["blocking_reasons"])
    persisted = json.loads((tmp_path / "last-preflight.json").read_text())
    assert persisted["execution"]["first_red"]["output_tail"] == ["assertion failed"]


def test_gate_command_too_long_is_partial_and_blocking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An oversized node-id blocks a gate instead of being reported green."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_fixture_git(repo, "source.py")
    base = _git(repo, "rev-parse", "HEAD")
    included = _gate_included("tests/test_giant.py::test_giant")
    for name in (
        "_latest_failure_source",
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_producer_citations",
        "_source_tests_since_green",
    ):
        monkeypatch.setattr(sp, name, lambda *a, **k: included)
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *a, **k: {
            "status": "command_too_long",
            "first_red": None,
            "candidate": "tests/test_giant.py",
            "nodeid": "tests/test_giant.py::test_giant",
            "length": sp.CMDLINE_BUDGET + 1,
            "budget": sp.CMDLINE_BUDGET,
        },
    )

    report = sp.run_preflight(
        repo,
        base=base,
        changed_files=["source.py"],
        history_path=tmp_path / "history.jsonl",
        last_run_path=tmp_path / "last-run.json",
        output_path=tmp_path / "last-preflight.json",
        execute=True,
        gate=True,
    )

    assert report["execution"]["status"] == "command_too_long"
    assert report["verdict"] == "PARCIAL"
    assert report["blocked"] is True
    assert "command_too_long" in " ".join(report["blocking_reasons"])
    assert "tests/test_giant.py" in " ".join(report["blocking_reasons"])


def test_gate_budget_starts_before_selection_and_times_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An exhausted selection budget is partial but does not block the suite."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_fixture_git(repo, "source.py")
    base = _git(repo, "rev-parse", "HEAD")
    included = _gate_included()
    for name in (
        "_latest_failure_source",
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_producer_citations",
        "_source_tests_since_green",
    ):
        monkeypatch.setattr(sp, name, lambda *a, **k: included)
    run_calls: list[object] = []
    monkeypatch.setattr(sp, "_run_candidates", lambda *a, **k: run_calls.append(True))
    report = sp.run_preflight(
        repo,
        base=base,
        changed_files=["source.py"],
        history_path=tmp_path / "history.jsonl",
        last_run_path=tmp_path / "last-run.json",
        output_path=tmp_path / "last-preflight.json",
        execute=True,
        budget_seconds=0,
        gate=True,
    )
    assert report["execution"]["status"] == "selection_timeout"
    assert report["blocked"] is False
    assert report["blocking_reasons"] == []
    assert report["verdict"] == "PARCIAL"
    assert run_calls == []


def test_gate_fingerprint_invalidates_new_untracked_file(tmp_path: Path) -> None:
    """Adding an untracked file invalidates otherwise complete gate evidence."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    _init_fixture_git(repo, "source.py")
    base = _git(repo, "rev-parse", "HEAD")
    included = _gate_included()
    original = {
        name: getattr(sp, name)
        for name in (
            "_latest_failure_source",
            "_source_diff",
            "_source_importers",
            "_source_non_py_consumers",
            "_source_producer_citations",
            "_source_tests_since_green",
        )
    }
    try:
        for name in original:
            setattr(sp, name, lambda *a, **k: included)
        report = sp.run_preflight(
            repo,
            base=base,
            changed_files=[],
            history_path=tmp_path / "history.jsonl",
            last_run_path=tmp_path / "last-run.json",
            output_path=tmp_path / "last-preflight.json",
            execute=False,
            gate=True,
        )
    finally:
        for name, value in original.items():
            setattr(sp, name, value)
    assert report["blocked"] is False
    (repo / "new.txt").write_text("new\n", encoding="utf-8")
    current, reason = sp.evidence_is_current(repo, report)
    assert current is False
    assert "huella" in reason


def test_working_tree_parsing_preserves_unstaged_path_and_rename_tokens(
    tmp_path: Path,
) -> None:
    """Preserve the first unstaged path and consume rename origins correctly.

    Before: a tracked file is modified only in the working tree and a second
        tracked file is renamed in a real Git fixture.
    During: read the changed paths and fingerprints through the production
        porcelain-status parser.
    After: the full unstaged path is selected, its content changes the
        fingerprint, and the rename origin does not become a truncated path.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a_file.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "old_file.py").write_text("VALUE = 2\n", encoding="utf-8")
    _init_fixture_git(repo, "a_file.py", "old_file.py")

    before = sp.capture_tree_fingerprint(repo)
    (repo / "a_file.py").write_text("VALUE = 3\n", encoding="utf-8")
    assert "a_file.py" in sp._working_tree_files(repo)
    assert "_file.py" not in sp._working_tree_files(repo)
    assert sp.capture_tree_fingerprint(repo) != before

    _git(repo, "restore", "a_file.py")
    _git(repo, "mv", "old_file.py", "new_file.py")
    _git(repo, "add", "-A")
    rename_paths = sp._working_tree_files(repo)
    assert "new_file.py" in rename_paths
    assert "_file.py" not in rename_paths


def _stub_428a_sources(monkeypatch, *, producer_status="green", tests=None):
    """Install deterministic six-source fixtures for the 428a turn tests."""
    selected = (
        tests if tests is not None else ["tests/unit/test_turn_428a.py::test_turn"]
    )
    payload = {"status": "green", "tests": selected}
    for name in (
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_path_consumers",
    ):
        monkeypatch.setattr(sp, name, lambda *_args, _payload=payload: _payload)
    producer = {"status": producer_status, "tests": selected}
    if producer_status == "partial":
        producer["cause"] = "fuente ilegible"
    monkeypatch.setattr(sp, "_source_producer_citations", lambda *_args: producer)
    monkeypatch.setattr(
        sp,
        "_source_repo_walkers",
        lambda *_args: {"status": "empty", "tests": [], "files": [], "cause": "stub"},
    )


def test_428a_turn_not_requested_without_candidates(tmp_path, monkeypatch):
    """i-07 no solicita turno con union vacia ni fuente obligatoria ilegible."""
    _stub_428a_sources(monkeypatch, tests=[])
    calls = []
    result = sp.derive_and_run_ticket_focales(
        tmp_path, [], [], turn=lambda: calls.append(True)
    )
    assert result["status"] == "empty"
    assert calls == []

    _stub_428a_sources(monkeypatch, producer_status="partial")
    result = sp.derive_and_run_ticket_focales(
        tmp_path, [], [], turn=lambda: calls.append(True)
    )
    assert result["status"] == "unverifiable"
    assert calls == []


def test_428a_turn_refusal_runs_nothing(tmp_path, monkeypatch):
    """i-12 una negativa del turno bloquea antes de ejecutar candidatos."""
    _stub_428a_sources(monkeypatch)
    executions = []
    monkeypatch.setattr(
        sp, "_run_candidates", lambda *_a, **_k: executions.append(True)
    )

    class Turn:
        def __enter__(self):
            return "causa"

        def __exit__(self, *_args):
            return False

    result = sp.derive_and_run_ticket_focales(tmp_path, [], [], turn=lambda: Turn())
    assert result["status"] == "no_turn"
    assert result["cause"] == "causa"
    assert executions == []


def test_428a_turn_wraps_execution(tmp_path, monkeypatch):
    """i-14 ejecuta dentro del turno y respeta el orden de entrada y salida."""
    _stub_428a_sources(monkeypatch)
    events = []
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *_a, **_k: (
            events.append("ejecuta") or {"status": "green", "first_red": None}
        ),
    )

    class Turn:
        def __enter__(self):
            events.append("entra")
            return None

        def __exit__(self, *_args):
            events.append("sale")
            return False

    result = sp.derive_and_run_ticket_focales(tmp_path, [], [], turn=lambda: Turn())
    assert events == ["entra", "ejecuta", "sale"]
    assert result["status"] == "green"


@pytest.mark.parametrize(
    "import_line", ["import toy_mod", "from runtime_x import toy_mod"]
)
def test_428c_agent_module_importers_are_derived(
    tmp_path: Path, import_line: str
) -> None:
    """Derive tests importing an ``.agent`` module through either alias.

    Before: a toy Git repository tracks one module under ``.agent`` and one
        test containing the parametrized absolute import form.
    During: run the production static-importer selector against that module.
    After: return exactly the tracked test path for both supported aliases.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    module = repo / ".agent" / "runtime_x" / "toy_mod.py"
    test_file = repo / "tests" / "unit" / "test_x.py"
    module.parent.mkdir(parents=True)
    test_file.parent.mkdir(parents=True)
    module.write_text("VALUE = 1\n", encoding="ascii")
    test_file.write_text(
        f"{import_line}\n\ndef test_x():\n    assert True\n", encoding="ascii"
    )
    _init_fixture_git(repo, ".agent/runtime_x/toy_mod.py", "tests/unit/test_x.py")

    assert sp.find_static_importers(repo, [".agent/runtime_x/toy_mod.py"]) == [
        "tests/unit/test_x.py"
    ]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("scripts/flight/x.py", {"scripts.flight.x", "flight.x", "x"}),
        ("bus/supervisor.py", {"bus.supervisor"}),
        ("lib/calc.py", {"lib.calc"}),
        (".agent/a/b.py", {".agent.a.b", "a.b", "b"}),
    ],
)
def test_428c_variants_outside_agent_are_unchanged(
    path: str, expected: set[str]
) -> None:
    """Keep existing module variants and add only the ``.agent`` aliases.

    Before: ``path`` is one of the source paths covered by the selector.
    During: derive variants with the production helper.
    After: the exact expected set is returned, including no extra aliases.
    """
    assert sp._module_variants(path) == expected


@pytest.mark.parametrize(
    "name",
    [
        "AGENT_PROJECT_ROOT",
        "PYTHONUTF8",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ],
)
def test_428c_focal_gate_env_removes_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Remove each project or pytest selection variable from the gate env.

    Before: one forbidden variable is present in the process environment.
    During: build the focal-gate environment for a temporary resultant tree.
    After: the selected variable is absent from the returned child mapping.
    """
    monkeypatch.setenv(name, "contaminante")

    assert name not in sp.focal_gate_env(tmp_path)


def test_428c_focal_gate_env_removes_repository_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove Git repository identity redirection from the gate environment.

    Before: ``GIT_DIR`` points at an unrelated repository.
    During: build the sanitized focal-gate environment.
    After: the returned environment cannot redirect Git through ``GIT_DIR``.
    """
    monkeypatch.setenv("GIT_DIR", "unrelated.git")

    assert "GIT_DIR" not in sp.focal_gate_env(tmp_path)


def test_428c_focal_gate_env_keeps_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve unrelated variables and the prior Python path segment.

    Before: an unrelated variable and a prior ``PYTHONPATH`` are present.
    During: build the focal-gate environment for the temporary tree.
    After: both values remain available and the source process environment is
        unchanged.
    """
    previous = "prior/python"
    monkeypatch.setenv("WOT428C_KEEP", "yes")
    monkeypatch.setenv("PYTHONPATH", previous)

    result = sp.focal_gate_env(tmp_path)

    assert result["WOT428C_KEEP"] == "yes"
    assert previous in result["PYTHONPATH"].split(os.pathsep)
    assert os.environ["PYTHONPATH"] == previous


@pytest.mark.parametrize("previous", [None, "prior/python"])
def test_428c_focal_gate_env_puts_tree_agent_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: str | None
) -> None:
    """Prepend the tested tree's ``.agent`` directory to ``PYTHONPATH``.

    Before: the process has either no prior Python path or one prior segment.
    During: build the gate environment for a tree distinct from the process
        working directory.
    After: the first segment is exactly ``tree/.agent`` and an absent prior
        path produces no trailing separator.
    """
    tree = tmp_path / "resultant-tree"
    if previous is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", previous)

    result = sp.focal_gate_env(tree)

    assert result["PYTHONPATH"].split(os.pathsep)[0] == str(tree / ".agent")
    if previous is None:
        assert result["PYTHONPATH"] == str(tree / ".agent")


def test_428c_direct_cli_still_starts(tmp_path: Path) -> None:
    """Keep the direct suite-preflight script invocation operational.

    Before: a disposable Git repository contains one committed fixture file.
    During: invoke the production script directly with ``--no-run`` and no
        inherited ``PYTHONPATH``.
    After: the command exits successfully and writes the requested report.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("fixture\n", encoding="ascii")
    _init_fixture_git(repo, "README.md")
    output = tmp_path / "salida.json"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(PROJECT_ROOT / "scripts" / "flight" / "suite_preflight.py"),
            "--preflight",
            "--no-run",
            "--project-root",
            str(repo),
            "--output",
            str(output),
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert output.exists()


def _set_428d_sources(
    monkeypatch: pytest.MonkeyPatch, source_tests: dict[str, list[str]]
) -> None:
    """Install stable included six-source payloads for WOT-2026-428d.

    Before: source names map to candidate node-ids.
    During: replace all six ticket source readers with those payloads.
    After: each reader returns an included payload without filesystem access.
    """
    for name in (
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_path_consumers",
        "_source_producer_citations",
        "_source_repo_walkers",
    ):
        payload = {"status": "included", "tests": source_tests.get(name, [])}
        monkeypatch.setattr(sp, name, lambda *_args, _payload=payload: _payload)


def test_428h_real_tree_selects_section_one_tests() -> None:
    """The real tree derives both repository-walking regressions.

    Before: use the real repository tree and all six production source readers.
    During: derive one focal set from the motor checkout.
    After: both exact section-one node-ids are present in candidates.
    """
    result = sp.derive_ticket_focales(PROJECT_ROOT, ["README.md"], [])
    assert result["status"] == "derived"
    assert (
        "tests/unit/test_resolver_asignacion.py::test_200b_g19_la_tabla_de_lineas_tiene_un_unico_dueno"
        in result["candidates"]
    )
    assert (
        "tests/unit/test_check_producer_registry.py::test_h4_cold_subprocess_from_foreign_cwd_without_pythonpath_resolves_import"
        in result["candidates"]
    )


def test_428h_order_keeps_walker_after_three_groups_and_deduplicates() -> None:
    """Repository walkers are last, unique, and file-aware.

    Before: provide candidates in all three existing groups and walker variants.
    During: order the union with changed and module-named paths.
    After: assert exact ordering, duplicate suppression, whole-file suppression,
        and same-file node-id preservation.
    """
    changed = "tests/unit/test_changed.py::test_changed"
    named = "tests/unit/test_calc.py::test_calc"
    ordinary = "tests/unit/test_zeta.py::test_zeta"
    walker = "tests/unit/test_aaa.py::test_walk"
    assert sp._order_focal_candidates(
        {changed, named, ordinary},
        ["tests/unit/test_changed.py", "lib/calc.py"],
        [],
        {walker},
    ) == [changed, named, ordinary, walker]
    assert sp._order_focal_candidates(
        {changed, named, ordinary, walker},
        ["tests/unit/test_changed.py", "lib/calc.py"],
        [],
        {walker},
    ) == [changed, named, walker, ordinary]
    assert sp._order_focal_candidates(
        {changed, named, ordinary, "tests/unit/test_aaa.py"},
        ["tests/unit/test_changed.py", "lib/calc.py"],
        [],
        {walker},
    ) == [changed, named, "tests/unit/test_aaa.py", ordinary]
    assert sp._order_focal_candidates(
        {changed, named, ordinary, "tests/unit/test_aaa.py::test_other"},
        ["tests/unit/test_changed.py", "lib/calc.py"],
        [],
        {walker},
    ) == [changed, named, "tests/unit/test_aaa.py::test_other", ordinary, walker]
    assert sp._order_focal_candidates(
        {changed, named, ordinary, "tests/unit/test_aaa.py::test_other"},
        ["tests/unit/test_changed.py", "lib/calc.py"],
        [],
        {"tests/unit/test_aaa.py"},
    ) == [changed, named, ordinary, "tests/unit/test_aaa.py"]


def test_428h_real_source_failure_is_unverifiable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real source wrapper preserves a recognizer failure and blocks candidates.

    Before: make the public recognizer fail while all other source payloads are empty.
    During: derive through the production repository-walker source wrapper.
    After: return unverifiable with no candidates and the exact cause.
    """
    empty = {"status": "empty", "tests": [], "files": [], "cause": "stub"}
    for name in (
        "_source_diff",
        "_source_importers",
        "_source_non_py_consumers",
        "_source_path_consumers",
        "_source_producer_citations",
    ):
        monkeypatch.setattr(sp, name, lambda *_args, _payload=empty: _payload)
    monkeypatch.setattr(sp, "_test_files", lambda _root: [])

    def fail(_root: Path, _test_files: list[str]) -> list[str]:
        raise RuntimeError("git ls-files fallo en repo_walk_tests")

    monkeypatch.setattr(sp, "find_repo_walking_tests", fail)
    result = sp.derive_ticket_focales(tmp_path, ["README.md"], [])
    assert result["status"] == "unverifiable"
    assert result["candidates"] == []
    assert (
        result["cause"]
        == "no se pudo reconocer pruebas que recorren el repo: git ls-files fallo en repo_walk_tests"
    )


def test_428h_real_toy_sources_send_walker_and_named_tests_to_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walker and a path-naming test both reach the candidate runner.

    Before: create one tracked toy test file with a walker and a path literal.
    During: derive and run without replacing any source reader, capturing runs.
    After: the first and second runner calls contain the exact two node-ids.
    """
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / ".agent" / "config").mkdir(parents=True)
    (repo / "scripts" / "changed_428h.py").write_text(
        'VALUE = "old"\n', encoding="utf-8"
    )
    (repo / ".agent" / "config" / "producer_registry.yaml").write_text(
        "productores: []\n", encoding="utf-8"
    )
    (repo / "tests" / "unit" / "test_toy_428h.py").write_text(
        "from pathlib import Path\n\n"
        "def test_walk():\n"
        "    root = Path(__file__).resolve().parents[2]\n"
        "    assert list((root / 'scripts').rglob('*.py'))\n\n"
        "def test_names_changed_path():\n"
        "    assert 'scripts/changed_428h.py'\n",
        encoding="utf-8",
    )
    _init_fixture_git(
        repo,
        "scripts/changed_428h.py",
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_toy_428h.py",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda _root, candidates, **_kwargs: (
            calls.append(list(candidates)) or {"status": "green", "first_red": None}
        ),
    )
    result = sp.derive_and_run_ticket_focales(repo, ["scripts/changed_428h.py"], [])
    assert result["status"] == "green"
    assert calls == [
        ["tests/unit/test_toy_428h.py::test_walk"],
        [
            "tests/unit/test_toy_428h.py::test_names_changed_path",
            "tests/unit/test_toy_428h.py::test_walk",
        ],
    ]


def test_428h_without_walker_is_identical_with_or_without_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ordinary path consumer is unchanged when the empty source is present.

    Before: create the same toy repository without any repository walker test.
    During: derive once with the real empty source and once with that source stubbed.
    After: status, candidates, and the second tranche are exactly equal.
    """
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / ".agent" / "config").mkdir(parents=True)
    (repo / "scripts" / "changed_428h.py").write_text(
        'VALUE = "old"\n', encoding="utf-8"
    )
    (repo / ".agent" / "config" / "producer_registry.yaml").write_text(
        "productores: []\n", encoding="utf-8"
    )
    (repo / "tests" / "unit" / "test_toy_428h.py").write_text(
        "def test_names_changed_path():\n    assert 'scripts/changed_428h.py'\n",
        encoding="utf-8",
    )
    _init_fixture_git(
        repo,
        "scripts/changed_428h.py",
        ".agent/config/producer_registry.yaml",
        "tests/unit/test_toy_428h.py",
    )
    real = sp.derive_ticket_focales(repo, ["scripts/changed_428h.py"], [])
    monkeypatch.setattr(
        sp,
        "_source_repo_walkers",
        lambda *_args: {"status": "empty", "tests": [], "files": [], "cause": "stub"},
    )
    stubbed = sp.derive_ticket_focales(repo, ["scripts/changed_428h.py"], [])
    assert real["status"] == "derived"
    assert real["candidates"] == []
    assert real["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_toy_428h.py"
    ]
    assert stubbed["status"] == "derived"
    assert stubbed["candidates"] == []
    assert stubbed["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_toy_428h.py"
    ]


def _stub_428d_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace focal execution with a green result for ordering-only tests.

    Before: a derivation would otherwise invoke the real candidate runner.
    During: install a no-op runner accepting all production keyword arguments.
    After: callers can assert only the derived candidate order.
    """
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *_args, **_kwargs: {"status": "green", "first_red": None},
    )


def test_428d_diff_tests_run_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: an importer path sorts before a changed diff test.
    During: derive candidates with a captured runner.
    After: the changed diff test is first.
    """
    _set_428d_sources(
        monkeypatch,
        {
            "_source_diff": ["tests/unit/test_zzz_diff.py::test_diff"],
            "_source_importers": ["tests/unit/test_aaa_importer.py::test_import"],
        },
    )
    captured: list[str] = []
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda _root, candidates, **_kwargs: (
            captured.extend(candidates) or {"status": "green", "first_red": None}
        ),
    )
    result = sp.derive_and_run_ticket_focales(
        tmp_path, ["tests/unit/test_zzz_diff.py"], []
    )
    assert result["candidates"] == [
        "tests/unit/test_zzz_diff.py::test_diff",
        "tests/unit/test_aaa_importer.py::test_import",
    ]
    assert captured == result["candidates"]


def test_428d_module_named_tests_follow_the_diff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: calc has matching, near-matching, and unrelated test names.
    During: derive candidates from mixed source order.
    After: diff, calc matches, then the remaining paths are ordered.
    """
    _set_428d_sources(
        monkeypatch,
        {
            "_source_diff": ["tests/unit/test_zzz_diff.py::test_diff"],
            "_source_importers": [
                "tests/unit/test_calcx.py::test_x",
                "tests/unit/test_aaa_ajena.py::test_a",
            ],
            "_source_non_py_consumers": [
                "tests/unit/test_calc_extra.py::test_extra",
                "tests/unit/test_calc.py::test_calc",
            ],
        },
    )
    _stub_428d_runner(monkeypatch)
    result = sp.derive_and_run_ticket_focales(
        tmp_path, ["lib/calc.py", "tests/unit/test_zzz_diff.py"], []
    )
    assert result["candidates"] == [
        "tests/unit/test_zzz_diff.py::test_diff",
        "tests/unit/test_calc.py::test_calc",
        "tests/unit/test_calc_extra.py::test_extra",
        "tests/unit/test_aaa_ajena.py::test_a",
        "tests/unit/test_calcx.py::test_x",
    ]


def test_428d_deleted_module_names_its_tests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: only a deleted Python module names the test family.
    During: derive a deleted-module test and an unrelated test.
    After: the deleted module test is first.
    """
    _set_428d_sources(
        monkeypatch,
        {
            "_source_importers": [
                "tests/unit/test_aaa_unrelated.py::test_a",
                "tests/unit/test_old.py::test_old",
            ]
        },
    )
    _stub_428d_runner(monkeypatch)
    result = sp.derive_and_run_ticket_focales(tmp_path, [], ["lib/old.py"])
    assert result["candidates"] == [
        "tests/unit/test_old.py::test_old",
        "tests/unit/test_aaa_unrelated.py::test_a",
    ]


def test_428d_order_is_total_whatever_the_source_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: source lists have two different orders.
    During: derive twice after reversing and redistributing those lists.
    After: both results equal the same hand-written order.
    """
    first = {
        "_source_diff": ["tests/unit/test_changed.py::test_b"],
        "_source_importers": ["tests/unit/test_calc_extra.py::test_a"],
        "_source_non_py_consumers": ["tests/unit/test_else.py::test_a"],
        "_source_producer_citations": ["tests/unit/test_calc.py::test_a"],
    }
    _set_428d_sources(monkeypatch, first)
    _stub_428d_runner(monkeypatch)
    one = sp.derive_and_run_ticket_focales(
        tmp_path, ["lib/calc.py", "tests/unit/test_changed.py"], []
    )
    second = {name: list(reversed(values)) for name, values in first.items()}
    second["_source_diff"], second["_source_importers"] = (
        second["_source_importers"],
        second["_source_diff"],
    )
    _set_428d_sources(monkeypatch, second)
    two = sp.derive_and_run_ticket_focales(
        tmp_path, ["lib/calc.py", "tests/unit/test_changed.py"], []
    )
    expected = [
        "tests/unit/test_changed.py::test_b",
        "tests/unit/test_calc.py::test_a",
        "tests/unit/test_calc_extra.py::test_a",
        "tests/unit/test_else.py::test_a",
    ]
    assert one["candidates"] == expected
    assert two["candidates"] == expected


def test_428d_union_is_complete_without_repeats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: one changed test candidate is repeated across sources.
    During: derive two ids from that file plus unrelated candidates.
    After: the exact union contains each candidate once.
    """
    repeated = "tests/unit/test_calc.py::test_a"
    _set_428d_sources(
        monkeypatch,
        {
            "_source_diff": [repeated, "tests/unit/test_z.py::test_z"],
            "_source_importers": [repeated, "tests/unit/test_calc.py::test_b"],
            "_source_non_py_consumers": ["tests/unit/test_other.py::test_other"],
            "_source_producer_citations": [repeated],
        },
    )
    _stub_428d_runner(monkeypatch)
    result = sp.derive_and_run_ticket_focales(
        tmp_path, ["lib/calc.py", "tests/unit/test_calc.py"], []
    )
    assert result["candidates"] == [
        "tests/unit/test_calc.py::test_a",
        "tests/unit/test_calc.py::test_b",
        "tests/unit/test_other.py::test_other",
        "tests/unit/test_z.py::test_z",
    ]
    assert len(result["candidates"]) == len(set(result["candidates"]))


def test_428d_reports_each_executed_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: two files execute and the second returns red.
    During: advance a fake monotonic clock per launcher call.
    After: stderr has exact per-file lines and stdout has no status line.
    """
    _set_428d_sources(
        monkeypatch,
        {"_source_diff": ["tests/test_b.py::test_b", "tests/test_a.py::test_a"]},
    )
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])
    durations = iter([0.4, 1.26])

    def _run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        now[0] += next(durations)
        code = 1 if any("tests/test_b.py" in arg for arg in command) else 0
        return subprocess.CompletedProcess(command, code, "", "")

    monkeypatch.setattr(sp.subprocess, "run", _run)
    result = sp.derive_and_run_ticket_focales(tmp_path, [], [])
    captured = capsys.readouterr()
    assert result["status"] == "red"
    assert captured.err.splitlines() == [
        "[suite-preflight] tests/test_a.py 0.4s verde",
        "[suite-preflight] tests/test_b.py 1.3s rojo",
    ]
    assert not any(
        line.endswith((" verde", " rojo", " sin terminar"))
        for line in captured.out.splitlines()
    )


def test_428d_oserror_reports_red(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: the first launch raises OSError.
    During: execute the derived gate with a doubled subprocess launcher.
    After: the launched file gets one red stderr line.
    """
    _set_428d_sources(monkeypatch, {"_source_diff": ["tests/test_a.py::test_a"]})
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])

    def _run(_command: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        now[0] += 0.7
        raise OSError(1, "launcher failed")

    monkeypatch.setattr(sp.subprocess, "run", _run)
    sp.derive_and_run_ticket_focales(tmp_path, [], [])
    assert capsys.readouterr().err.splitlines() == [
        "[suite-preflight] tests/test_a.py 0.7s rojo"
    ]


def test_428d_chunked_file_reports_once_with_the_sum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: one file is split into two timeout chunks.
    During: advance the fake clock once per doubled chunk.
    After: one green line contains the sum of both durations.
    """
    monkeypatch.setattr(sp, "CMDLINE_BUDGET", 180)
    monkeypatch.setattr(sp.sys, "executable", "python")
    candidates = [
        f"tests/test_chunks.py::test_{index}_{'x' * 40}" for index in range(2)
    ]
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])
    durations = iter([0.4, 0.7])

    def _run(
        command: list[str], _kwargs: dict[str, object], _timeout: float
    ) -> subprocess.CompletedProcess:
        now[0] += next(durations)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", _run)
    sp._run_candidates(
        tmp_path,
        candidates,
        budget_seconds=10,
        kill_process_tree=True,
        report_files=True,
    )
    assert capsys.readouterr().err.splitlines() == [
        "[suite-preflight] tests/test_chunks.py 1.1s verde"
    ]


@pytest.mark.parametrize("cut_mode", ["exception", "budget"])
def test_428d_cut_file_reports_unfinished(
    cut_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: a file is cut by timeout or budget expiry.
    During: execute two chunks with a controllable monotonic clock.
    After: the launched file has one exact unfinished line.
    """
    monkeypatch.setattr(sp, "CMDLINE_BUDGET", 180)
    monkeypatch.setattr(sp.sys, "executable", "python")
    candidates = [f"tests/test_cut.py::test_{index}_{'x' * 40}" for index in range(2)]
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])
    calls = [0]

    def _run(
        command: list[str], _kwargs: dict[str, object], _timeout: float
    ) -> subprocess.CompletedProcess:
        calls[0] += 1
        now[0] += 0.6 if cut_mode == "exception" else 1.1
        if cut_mode == "exception":
            raise subprocess.TimeoutExpired(command, _timeout)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", _run)
    sp._run_candidates(
        tmp_path,
        candidates,
        budget_seconds=1 if cut_mode == "budget" else 10,
        kill_process_tree=True,
        report_files=True,
    )
    expected = "0.6s" if cut_mode == "exception" else "1.1s"
    assert calls[0] == 1
    assert capsys.readouterr().err.splitlines() == [
        f"[suite-preflight] tests/test_cut.py {expected} sin terminar"
    ]


@pytest.mark.parametrize("stop_mode", ["red", "too_long", "budget"])
def test_428d_unexecuted_files_have_no_line(
    stop_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: the second file is blocked by red, size, or prior budget use.
    During: run both paths through the real grouping loop with fakes.
    After: stderr contains exactly the report for the first file only.
    """
    first = "tests/test_first.py::test_first"
    second = (
        "tests/test_second.py::test_" + "x" * sp.CMDLINE_BUDGET
        if stop_mode == "too_long"
        else "tests/test_second.py::test_second"
    )
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])

    def _run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        now[0] += 2.0
        return subprocess.CompletedProcess(
            command, 1 if stop_mode == "red" else 0, "", ""
        )

    monkeypatch.setattr(sp.subprocess, "run", _run)
    sp._run_candidates(
        tmp_path,
        [first, second],
        budget_seconds=1 if stop_mode == "budget" else None,
        report_files=True,
    )
    expected_lines = {
        "red": ["[suite-preflight] tests/test_first.py 2.0s rojo"],
        "too_long": ["[suite-preflight] tests/test_first.py 2.0s verde"],
        "budget": ["[suite-preflight] tests/test_first.py 2.0s verde"],
    }
    assert capsys.readouterr().err.splitlines() == expected_lines[stop_mode]


@pytest.mark.parametrize("budget_seconds,expected_reads", [(None, 1), (10.0, 3)])
def test_428d_no_extra_clock_reads_when_off(
    budget_seconds: float | None,
    expected_reads: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Before: reporting is disabled with and without a budget.
    During: count monotonic reads while two files launch.
    After: only pre-existing reads occur, without report timing reads.
    """
    reads = [0]

    def _clock() -> float:
        reads[0] += 1
        return 0.0

    monkeypatch.setattr(sp.time, "monotonic", _clock)
    monkeypatch.setattr(
        sp.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    sp._run_candidates(
        tmp_path,
        ["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
        budget_seconds=budget_seconds,
    )
    assert reads[0] == expected_reads


def test_428d_run_preflight_keeps_alphabetical_order_and_silence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: run_preflight receives candidates from all sources.
    During: double every source and capture the ordinary runner call.
    After: alphabetical order and silent output remain unchanged.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    payloads = {
        "_latest_failure_source": {
            "status": "included",
            "tests": ["tests/test_z.py::test_z"],
        },
        "_source_diff": {
            "status": "included",
            "tests": ["tests/test_diff.py::test_diff"],
        },
        "_source_importers": {
            "status": "included",
            "tests": ["tests/test_calc.py::test_calc"],
        },
        "_source_non_py_consumers": {
            "status": "included",
            "tests": ["tests/test_a.py::test_a"],
        },
        "_source_producer_citations": {
            "status": "included",
            "tests": ["tests/test_p.py::test_p"],
        },
        "_source_tests_since_green": {
            "status": "included",
            "tests": ["tests/test_s.py::test_s"],
        },
    }
    for name, payload in payloads.items():
        monkeypatch.setattr(sp, name, lambda *_args, _payload=payload: _payload)
    launched: list[list[str]] = []
    real_run = sp.subprocess.run

    def _run(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess:
        if "pytest" in command:
            launched.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(
        sp.subprocess,
        "run",
        _run,
    )
    report = sp.run_preflight(
        repo,
        changed_files=["lib/calc.py", "tests/test_diff.py"],
        history_path=tmp_path / "history.jsonl",
        last_run_path=tmp_path / "last-run.json",
        output_path=tmp_path / "last-preflight.json",
        execute=True,
    )
    captured = capsys.readouterr()
    expected_files = [
        "tests/test_a.py",
        "tests/test_calc.py",
        "tests/test_diff.py",
        "tests/test_p.py",
        "tests/test_s.py",
        "tests/test_z.py",
    ]
    expected_candidates = [
        "tests/test_a.py::test_a",
        "tests/test_calc.py::test_calc",
        "tests/test_diff.py::test_diff",
        "tests/test_p.py::test_p",
        "tests/test_s.py::test_s",
        "tests/test_z.py::test_z",
    ]
    launched_files = [
        argument.split("::", 1)[0]
        for command in launched
        for argument in command
        if "::" in argument
    ]
    assert launched_files == expected_files
    assert report["candidates"] == expected_candidates
    assert "[suite-preflight] " not in captured.err
    assert "[suite-preflight] " not in captured.out


def test_428d_unfinished_follow_the_new_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: the changed file has priority over an alphabetically earlier file.
    During: timeout the first candidate in the new order.
    After: unfinished candidates preserve that order exactly.
    """
    _set_428d_sources(
        monkeypatch,
        {
            "_source_diff": ["tests/test_zzz_changed.py::test_z"],
            "_source_importers": ["tests/test_aaa_other.py::test_a"],
        },
    )
    monkeypatch.setattr(
        sp,
        "_run_candidate_with_tree_timeout",
        lambda command, _kwargs, _timeout: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(command, _timeout)
        ),
    )
    result = sp.derive_and_run_ticket_focales(
        tmp_path, ["tests/test_zzz_changed.py"], [], budget_seconds=10
    )
    assert result["candidates"] == [
        "tests/test_zzz_changed.py::test_z",
        "tests/test_aaa_other.py::test_a",
    ]
    assert result["execution"]["unfinished_candidates"] == result["candidates"]


def test_428d_turn_path_reports_too(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: execution enters a shared turn yielding no cause.
    During: use the doubled launcher and clock.
    After: the turn path reports every launched file.
    """
    _set_428d_sources(
        monkeypatch,
        {"_source_diff": ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]},
    )
    now = [0.0]
    monkeypatch.setattr(sp.time, "monotonic", lambda: now[0])

    def _run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        now[0] += 0.2
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sp.subprocess, "run", _run)

    class _Turn:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> bool:
            return False

    sp.derive_and_run_ticket_focales(tmp_path, [], [], turn=lambda: _Turn())
    assert capsys.readouterr().err.splitlines() == [
        "[suite-preflight] tests/test_a.py 0.2s verde",
        "[suite-preflight] tests/test_b.py 0.2s verde",
    ]


def _428f_nodeids(tmp_path: Path, source: str) -> list[str]:
    """Before: write one toy test file; During: enumerate it; After: return ids."""
    path = tmp_path / "tests" / "unit" / "test_toy_428f.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="ascii")
    return sp._nodeids_for_file(tmp_path, "tests/unit/test_toy_428f.py")


_428F_HEADER = "def test_ok():\n    assert True\n"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(body, id=case)
        for case, body in [
            (
                "f1-heredada",
                "class Base:\n    def test_a(self): pass\n\nclass TestHija(Base): pass\n",
            ),
            ("f1-atributo", "import mod\nclass TestX(mod.Base): pass\n"),
            ("f1-llamada", "class TestX(fabrica()): pass\n"),
            (
                "f1-testcase-propia",
                "class TestCase:\n    def test_a(self): pass\n\nclass Hija(TestCase): pass\n",
            ),
            (
                "f1-nieta-sin-test",
                "import unittest\nclass Caso(unittest.TestCase):\n    def test_a(self): pass\n\nclass Hija(Caso): pass\n",
            ),
            (
                "f1-falso-unittest",
                "import otro as unittest\nclass Caso(unittest.TestCase):\n    def test_a(self): pass\n",
            ),
            ("f2-asigna", "test_x = fabrica()\n"),
            ("f2-anotada", "test_x: object = fabrica()\n"),
            ("f2-clase", "TestX = fabrica()\n"),
            ("f2-en-clase", "class TestA:\n    test_x = fabrica()\n"),
            ("f2-tupla", "test_x, otro = fabrica()\n"),
            ("f3-from", "from otro import test_x\n"),
            ("f3-relativo-renombrado", "from .otro import algo as test_x\n"),
            ("f3-import-as", "import algo as test_x\n"),
            ("f3-clase", "from otro import TestX\n"),
            ("f3-estrella", "from otro import *\n"),
            ("f3-en-clase", "class TestA:\n    from otro import test_x\n"),
            ("f4-if-def", "if COND:\n    def test_x(): pass\n"),
            ("f4-else-asigna", "if COND:\n    pass\nelse:\n    test_x = fabrica()\n"),
            ("f4-if-import", "if COND:\n    from otro import test_x\n"),
            ("f4-if-clase-cualquiera", "if COND:\n    class Aux: pass\n"),
            (
                "f4-except",
                "try:\n    pass\nexcept ImportError:\n    def test_x(): pass\n",
            ),
            ("f4-finally", "try:\n    pass\nfinally:\n    def test_x(): pass\n"),
            ("f4-with", "with ctx():\n    def test_x(): pass\n"),
            ("f4-for", "for i in range(2):\n    def test_x(): pass\n"),
            ("f4-while", "while COND:\n    def test_x(): pass\n"),
            ("f4-match", "match VALOR:\n    case 1:\n        def test_x(): pass\n"),
            ("f4-anidado", "if COND:\n    if OTRA:\n        def test_x(): pass\n"),
            (
                "f4-bloque-en-clase",
                "class TestA:\n    if COND:\n        def test_x(self): pass\n",
            ),
            (
                "f4-clase-en-clase",
                "class TestA:\n    class TestB:\n        def test_x(self): pass\n",
            ),
            ("f4-hija-en-clase", "class TestA:\n    class Dentro(dict): pass\n"),
            ("f5-def", "def testx(): pass\n"),
            ("f5-async", "async def testx(): pass\n"),
            ("f5-metodo", "class TestA:\n    def testx(self): pass\n"),
        ]
    ],
)
def test_428f_hidden_collectables_return_the_whole_file(
    tmp_path: Path, body: str
) -> None:
    """Before: one hidden pytest shape is present; During: enumerate; After: whole file."""
    assert _428f_nodeids(tmp_path, _428F_HEADER + body) == [
        "tests/unit/test_toy_428f.py"
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            "import unittest\nclass Caso(unittest.TestCase):\n    def test_a(self): pass\n",
            [
                "tests/unit/test_toy_428f.py::Caso::test_a",
                "tests/unit/test_toy_428f.py::test_ok",
            ],
            id="unittest-atributo",
        ),
        pytest.param(
            "from unittest import IsolatedAsyncioTestCase\nclass Caso(IsolatedAsyncioTestCase):\n    async def test_a(self): pass\n",
            [
                "tests/unit/test_toy_428f.py::Caso::test_a",
                "tests/unit/test_toy_428f.py::test_ok",
            ],
            id="unittest-from",
        ),
        pytest.param(
            "import mod\nclass Fallo(mod.Exception): pass\n",
            ["tests/unit/test_toy_428f.py::test_ok"],
            id="atributo-builtin",
        ),
        pytest.param(
            "class Fallo(Exception): pass\n",
            ["tests/unit/test_toy_428f.py::test_ok"],
            id="excepcion",
        ),
        pytest.param(
            "class Lista(list[int]): pass\n",
            ["tests/unit/test_toy_428f.py::test_ok"],
            id="subindice",
        ),
        pytest.param(
            "def ayuda():\n    from otro import test_x\n    test_y = 1\n    class TestZ(Rara): pass\n",
            ["tests/unit/test_toy_428f.py::test_ok"],
            id="dentro-de-funcion",
        ),
        pytest.param(
            'if __name__ == "__main__":\n    print("x")\n',
            ["tests/unit/test_toy_428f.py::test_ok"],
            id="main",
        ),
    ],
)
def test_428f_ordinary_files_keep_their_exact_list(
    tmp_path: Path, body: str, expected: list[str]
) -> None:
    """Before: only safe collection exists; During: enumerate; After: old ids remain exact."""
    assert _428f_nodeids(tmp_path, _428F_HEADER + body) == expected


def test_428f_real_tests_enumeration_only_changes_where_the_rule_says() -> None:  # noqa: C901
    """Before: inspect tracked tests; During: compare old and guarded enumeration; After: no unexpected change."""

    def flattened(  # noqa: C901
        tree: ast.Module,
    ) -> list[tuple[ast.stmt, bool, bool]]:
        rows: list[tuple[ast.stmt, bool, bool]] = []

        def visit(statements: list[ast.stmt], in_class: bool, in_block: bool) -> None:
            for node in statements:
                rows.append((node, in_class, in_block))
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
                ):
                    continue
                if isinstance(node, ast.ClassDef):
                    visit(node.body, True, False)
                elif isinstance(node, (ast.If, ast.For, ast.While)):
                    visit(node.body, in_class, True)
                    visit(node.orelse, in_class, True)
                elif isinstance(node, ast.With):
                    visit(node.body, in_class, True)
                elif isinstance(node, ast.Match):
                    for case in node.cases:
                        visit(case.body, in_class, True)
                elif isinstance(node, ast.Try) or (
                    hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)
                ):
                    visit(node.body, in_class, True)
                    visit(node.orelse, in_class, True)
                    visit(node.finalbody, in_class, True)
                    for handler in node.handlers:
                        visit(handler.body, in_class, True)

        visit(tree.body, False, False)
        return rows

    def names(target: ast.AST) -> list[str]:
        if isinstance(target, ast.Name):
            return [target.id]
        if isinstance(target, (ast.Tuple, ast.List)):
            return [name for child in target.elts for name in names(child)]
        if isinstance(target, ast.Starred):
            return names(target.value)
        return []

    def whole(tree: ast.Module) -> bool:  # noqa: C901
        rows = flattened(tree)
        classes = {node.name for node, _, _ in rows if isinstance(node, ast.ClassDef)}
        unittest_modules = {
            alias.asname or "unittest"
            for node, _, _ in rows
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "unittest"
        }
        unittest_names = {
            alias.name
            for node, _, _ in rows
            if isinstance(node, ast.ImportFrom) and node.module == "unittest"
            for alias in node.names
            if alias.name in {"TestCase", "IsolatedAsyncioTestCase"}
            and not alias.asname
        }

        def dubious(base: ast.expr) -> bool:
            while isinstance(base, ast.Subscript):
                base = base.value
            if isinstance(base, ast.Name):
                return base.id in classes or (
                    base.id not in dir(builtins) and base.id not in unittest_names
                )
            if isinstance(base, ast.Attribute):
                return not (
                    base.attr in dir(builtins)
                    or (
                        isinstance(base.value, ast.Name)
                        and base.value.id in unittest_modules
                        and base.attr in {"TestCase", "IsolatedAsyncioTestCase"}
                    )
                )
            return True

        for node, in_class, in_block in rows:
            if isinstance(node, ast.ClassDef):
                if any(dubious(base) for base in node.bases):
                    return True
                if in_block or (
                    in_class and (node.name.startswith("Test") or node.bases)
                ):
                    return True
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test") and (
                    in_block or not node.name.startswith("test_")
                ):
                    return True
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if any(
                    name.startswith(("test", "Test"))
                    for target in targets
                    for name in names(target)
                ):
                    return True
            elif isinstance(node, ast.Import):
                if any(
                    (alias.asname or alias.name.split(".", 1)[0]).startswith(
                        ("test", "Test")
                    )
                    for alias in node.names
                ):
                    return True
            elif isinstance(node, ast.ImportFrom):
                if any(
                    alias.name == "*"
                    or (alias.asname or alias.name).startswith(("test", "Test"))
                    for alias in node.names
                ):
                    return True
            elif isinstance(node, ast.For):
                if any(
                    name.startswith(("test", "Test")) for name in names(node.target)
                ):
                    return True
            elif isinstance(node, ast.With):
                if any(
                    item.optional_vars is not None
                    and any(
                        name.startswith(("test", "Test"))
                        for name in names(item.optional_vars)
                    )
                    for item in node.items
                ):
                    return True
        return False

    differences: list[str] = []
    for relative in sp._test_files(PROJECT_ROOT):
        path = PROJECT_ROOT / relative
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        old = []
        for node in tree.body:
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name.startswith("test_"):
                old.append(f"{relative}::{node.name}")
            elif isinstance(node, ast.ClassDef):
                old.extend(
                    f"{relative}::{node.name}::{child.name}"
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name.startswith("test_")
                )
        old = sorted(old) or [relative]
        expected = [relative] if whole(tree) else old
        actual = sp._nodeids_for_file(PROJECT_ROOT, relative)
        if actual != expected:
            differences.append(relative)
    assert differences == []
    for relative in (
        "tests/test_pre_handoff_guard.py",
        "tests/unit/test_quality_gates_workflow.py",
        "tests/unit/test_validate_contract_formation.py",
        "tests/unit/test_measure_startup_context.py",
    ):
        assert sp._nodeids_for_file(PROJECT_ROOT, relative) == [relative]
    assert any(
        "::" in node
        for relative in sp._test_files(PROJECT_ROOT)
        for node in sp._nodeids_for_file(PROJECT_ROOT, relative)
    )


def test_428f_aliases_are_whole_and_named() -> None:
    """Before: the real module has aliases; During: derive names; After: text and whole-file rules agree."""
    relative = "tests/unit/test_measure_startup_context.py"
    text = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
    matches = re.findall(r"^(test_\w+) = (test_\w+)$", text, re.MULTILINE)
    assert matches
    assert sp._repeated_test_aliases(PROJECT_ROOT, relative) == [
        f"{b} = {a}" for b, a in matches
    ]
    assert sp._nodeids_for_file(PROJECT_ROOT, relative) == [relative]


def test_428f_annotated_and_chained_aliases_are_named(tmp_path: Path) -> None:
    """Before: aliases use chaining and annotation; During: derive names; After: source order is exact."""
    relative = "tests/unit/test_toy_428f.py"
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "def test_a(): pass\ntest_c = test_b = test_a\ntest_d: object = test_a\n",
        encoding="ascii",
    )
    assert sp._repeated_test_aliases(tmp_path, relative) == [
        "test_c = test_a",
        "test_b = test_a",
        "test_d = test_a",
    ]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("def test_a(): pass\ntest_b = fabrica(test_a)\n", id="llamada"),
        pytest.param(
            "def test_a(): pass\ndef test_a(): pass\ntest_b = test_a\n",
            id="definida-dos-veces",
        ),
        pytest.param(
            "def test_a(): pass\ntest_a = marca(test_a)\ntest_b = test_a\n",
            id="reasignada",
        ),
        pytest.param(
            "def test_a(): pass\ntest_a: object = marca(test_a)\ntest_b = test_a\n",
            id="reasignada-anotada",
        ),
    ],
)
def test_428f_ambiguous_assignments_are_whole_but_not_named(
    tmp_path: Path, body: str
) -> None:
    """Before: an alias is ambiguous; During: inspect it; After: whole file and no alias name."""
    assert _428f_nodeids(tmp_path, _428F_HEADER + body) == [
        "tests/unit/test_toy_428f.py"
    ]
    assert sp._repeated_test_aliases(tmp_path, "tests/unit/test_toy_428f.py") == []


def test_428f_derive_ticket_focales_reports_without_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before: sources are stubbed; During: derive and run paths; After: derivation is separate."""
    _set_428d_sources(
        monkeypatch, {"_source_diff": ["tests/unit/test_428f.py::test_x"]}
    )
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("no run")),
    )
    result = sp.derive_ticket_focales(tmp_path, ["tests/unit/test_428f.py"], [])
    assert result["status"] == "derived"
    assert result["candidates"] == ["tests/unit/test_428f.py::test_x"]
    assert set(result) == {"status", "candidates", "sources"}

    _stub_428a_sources(monkeypatch, tests=[])
    assert sp.derive_ticket_focales(tmp_path, [], [])["status"] == "empty"

    _stub_428a_sources(monkeypatch, producer_status="partial")
    result = sp.derive_ticket_focales(tmp_path, [], [])
    assert result["status"] == "unverifiable"
    assert result["cause"] == "fuente ilegible"

    _set_428d_sources(
        monkeypatch, {"_source_diff": ["tests/unit/test_428f.py::test_x"]}
    )
    _stub_428d_runner(monkeypatch)
    result = sp.derive_and_run_ticket_focales(tmp_path, [], [])
    assert result["status"] == "green"
    assert result["status"] != "derived"


def _428e_repo(
    tmp_path: Path,
    test_files: dict[str, bytes],
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    """Create a tiny tracked repository for path-consumer derivation tests.

    Before: ``tmp_path`` is an empty temporary directory and ``test_files``
        contains the complete test corpus for one case.
    During: write the source, registry, and test files, then commit them.
    After: return a Git repository whose test census is deterministic.
    """
    repo = tmp_path / "repo-428e"
    repo.mkdir()
    source = repo / "docs" / "y.md"
    source.parent.mkdir(parents=True)
    source.write_text("old\n", encoding="utf-8")
    registry = repo / ".agent" / "config" / "producer_registry.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text("productores: []\n", encoding="utf-8")
    for relative, content in test_files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for relative, content in (extra_files or {}).items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _init_fixture_git(
        repo,
        *[
            "docs/y.md",
            ".agent/config/producer_registry.yaml",
            *test_files,
            *(extra_files or {}),
        ],
    )
    return repo


def test_428e_d_10b_invalid_utf8_falls_back_to_text(tmp_path: Path) -> None:
    """A non-UTF-8 test remains visible through the byte-text fallback."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_bad_428e.py": b"\xff docs/y.md\n",
            "tests/unit/test_clean_428e.py": b"VALUE = 'other.md'\n",
        },
    )
    result = sp.derive_ticket_focales(repo, ["docs/y.md"], [])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_bad_428e.py"
    ]


def _428e_path_case(tmp_path: Path, source: str, body: bytes, control: bytes):
    """Build a duplicate-basename path-consumer fixture and derive it."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_route_428e.py": body,
            "tests/unit/test_control_428e.py": control,
        },
        {source: b"old\n", "other/x.py": b"old\n", "other/x4.py": b"old\n"},
    )
    return sp.derive_ticket_focales(repo, [source], [])


def test_428e_d_04a_full_route_and_ambiguous_control(tmp_path: Path) -> None:
    """The full route beats an ambiguous bare basename."""
    result = _428e_path_case(
        tmp_path,
        "herramienta/sub/x.py",
        b'VALUE="herramienta/sub/x.py"',
        b'VALUE="x.py"',
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_route_428e.py"
    ]


def test_428e_d_04b_folder_suffix_and_ambiguous_control(tmp_path: Path) -> None:
    """A folder-qualified route matches while a bare duplicate does not."""
    result = _428e_path_case(
        tmp_path, "herramienta/sub/x.py", b'VALUE="sub/x.py"', b'VALUE="x.py"'
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_route_428e.py"
    ]


def test_428e_d_04c_split_route_and_ambiguous_control(tmp_path: Path) -> None:
    """Split route literals match without reconstructing a path."""
    result = _428e_path_case(
        tmp_path, "herramienta/sub/x.py", b'VALUE="sub" / "x.py"', b'VALUE="x.py"'
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_route_428e.py"
    ]


def test_428e_d_04d_dotted_module_and_bare_control(tmp_path: Path) -> None:
    """A dotted module variant matches while its bare control does not."""
    result = _428e_path_case(
        tmp_path, "scripts/x4.py", b'VALUE=import_module("scripts.x4")', b'VALUE="x4"'
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_route_428e.py"
    ]


def test_428e_d_04e_f_string_suffix_and_ambiguous_control(tmp_path: Path) -> None:
    """An f-string literal suffix matches after leading-slash normalization."""
    result = _428e_path_case(
        tmp_path,
        "herramienta/sub/x.py",
        b'ROOT="r"; VALUE=f"{ROOT}/sub/x.py"',
        b'VALUE="x.py"',
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_route_428e.py"
    ]


def test_428e_d_05a_repeated_skill_name_uses_folder_component(tmp_path: Path) -> None:
    """A repeated skill basename requires the changed folder component."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_skill_a_428e.py": b'VALUE = "skills/a"\n"SKILL.md"',
            "tests/unit/test_skill_b_428e.py": b'VALUE = "skills/b"\n"SKILL.md"',
            "tests/unit/test_skill_plain_428e.py": b'VALUE = "SKILL.md"',
        },
        {"skills/a/SKILL.md": b"a\n", "skills/b/SKILL.md": b"b\n"},
    )
    result = sp.derive_ticket_focales(repo, ["skills/a/SKILL.md"], [])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_skill_a_428e.py"
    ]


def test_428e_d_05b_docstrings_and_comments_do_not_consume(tmp_path: Path) -> None:
    """Only the ordinary string among docstrings and comments consumes."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_module_doc_428e.py": b'"docs/y.md"',
            "tests/unit/test_function_doc_428e.py": b'def f():\n    "docs/y.md"',
            "tests/unit/test_class_doc_428e.py": b'class C:\n    "docs/y.md"',
            "tests/unit/test_comment_only_428e.py": b"# docs/y.md",
            "tests/unit/test_normal_428e.py": b'VALUE = 1\n"docs/y.md"',
        },
    )
    result = sp.derive_ticket_focales(repo, ["docs/y.md"], [])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_normal_428e.py"
    ]


def test_428e_d_06b_deleted_unique_name_consumes(tmp_path: Path) -> None:
    """A deleted uniquely named file remains a second-tranche consumer."""
    repo = _428e_repo(
        tmp_path,
        {"tests/unit/test_deleted_name_428e.py": b'VALUE="x.md"'},
        {"docs/x.md": b"x\n"},
    )
    _git(repo, "rm", "docs/x.md")
    _git(repo, "commit", "-q", "-m", "delete")
    result = sp.derive_ticket_focales(repo, [], ["docs/x.md"])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_deleted_name_428e.py"
    ]


def test_428e_d_09c_uncovered_deleted_is_reported(tmp_path: Path) -> None:
    """An uncovered deletion is reported without deriving a focal."""
    repo = _428e_repo(tmp_path, {}, {"docs/z.md": b"z\n"})
    _git(repo, "rm", "docs/z.md")
    _git(repo, "commit", "-q", "-m", "delete")
    result = sp.derive_ticket_focales(repo, [], ["docs/z.md"])
    assert result["status"] == "empty"
    assert result["sources"]["path_consumers"]["uncovered"] == ["docs/z.md"]


def test_428e_d_02_real_tree_derives_two_stall_tests() -> None:
    """The real tree derives both stall-related focal tests."""
    result = sp.derive_ticket_focales(
        PROJECT_ROOT, ["scripts/flight/flight_stall_check.py"], []
    )
    files = {candidate.split("::", 1)[0] for candidate in result["candidates"]}
    assert "tests/unit/test_flight_stall_check.py" in files
    assert "tests/unit/test_check_backlog_admission.py" in files


def test_428e_e_01_excludes_evals(tmp_path: Path) -> None:
    """Tests under evals are excluded from path-consumer discovery."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/evals/test_eval_428e.py": b'VALUE="docs/y.md"',
            "tests/unit/test_unit_428e.py": b'VALUE="docs/y.md"',
        },
    )
    result = sp.derive_ticket_focales(repo, ["docs/y.md"], [])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_unit_428e.py"
    ]


def test_428e_e_02_name_first_then_importer(tmp_path: Path) -> None:
    """Name-derived and importer-derived candidates both remain in order."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_calc_extra.py": b"def test_extra():\n    assert True\n",
            "tests/unit/test_importer_428e.py": b'from lib.calc import value\nPATH = "lib/calc.py"\n\ndef test_importer():\n    assert value() == 1\n',
        },
        {"lib/calc.py": b"def value():\n    return 1\n"},
    )
    result = sp.derive_ticket_focales(repo, ["lib/calc.py"], [])
    assert result["candidates"] == [
        "tests/unit/test_calc_extra.py::test_extra",
        "tests/unit/test_importer_428e.py::test_importer",
    ]
    assert result["sources"]["path_consumers"]["second"] == []


def test_428e_e_03_changed_test_is_excluded_but_reader_enters(tmp_path: Path) -> None:
    """A changed test is excluded while an independent reader enters."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_changed_428e.py": b"def test_changed():\n    assert True\n",
            "tests/unit/test_reader_428e.py": b'VALUE="docs/y.md"',
        },
    )
    result = sp.derive_ticket_focales(
        repo, ["tests/unit/test_changed_428e.py", "docs/y.md"], []
    )
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_reader_428e.py"
    ]
    assert result["sources"]["path_consumers"]["uncovered"] == []


def test_428e_e_04_one_test_reads_two_sources(tmp_path: Path) -> None:
    """One reader covers two changed paths exactly once."""
    repo = _428e_repo(
        tmp_path,
        {"tests/unit/test_two_428e.py": b'VALUE="docs/y.md"\nOTHER="docs/w.md"'},
        {"docs/w.md": b"w\n"},
    )
    result = sp.derive_ticket_focales(repo, ["docs/y.md", "docs/w.md"], [])
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_two_428e.py"
    ]
    assert result["sources"]["path_consumers"]["uncovered"] == []


def test_428e_d_08b_conftest_has_only_path_second_tranche(tmp_path: Path) -> None:
    """A changed conftest is never selected by the production-name rule."""
    repo = _428e_repo(
        tmp_path,
        {
            "tests/unit/test_conftest_extra.py": b"def test_extra():\n    assert True\n",
            "tests/unit/test_conftest_reader.py": b'VALUE = "tests/conftest.py"',
        },
        {"tests/conftest.py": b"VALUE = 1\n"},
    )
    result = sp.derive_ticket_focales(repo, ["tests/conftest.py"], [])
    assert result["candidates"] == []
    assert result["sources"]["path_consumers"]["second"] == [
        "tests/unit/test_conftest_reader.py"
    ]


_428J_PRELUDE = """from pathlib import Path
import sys
import time

signals = Path(sys.argv[1])
name = sys.argv[2]
pasada = sys.argv[3]
(signals / f"{name}.{pasada}.inicio").write_text("", encoding="ascii")


def espera(nombre, tope=10.0):
    limite = time.monotonic() + tope
    while time.monotonic() < limite:
        if (signals / nombre).exists():
            return True
        time.sleep(0.02)
    return False


def acaba(codigo):
    (signals / f"{name}.{pasada}.fin").write_text("", encoding="ascii")
    raise SystemExit(codigo)
"""


def _428j_mundo(
    monkeypatch, tmp_path: Path, plan: dict[str, str], original=None
) -> dict:
    """Build the real-process signal world used by the p-01 through p-07 cases.

    Before: ``plan`` maps complete test files to Python process bodies.
    During: replace the tree-timeout launcher with a locked wrapper that records
        live files and delegates every invocation to the original launcher.
    After: mark each process as returned after removing it from the live set,
        then return the signal directory, launch log and per-file pass counts.
    """
    if original is None:
        original = sp._run_candidate_with_tree_timeout
    signals = tmp_path / f"signals-{len(list(tmp_path.glob('signals-*')))}"
    signals.mkdir()
    lock = threading.Lock()
    passes: dict[str, int] = {}
    alive: set[str] = set()
    log: list[tuple[str, int, set[str], float | None]] = []

    def _run(command, run_kwargs, timeout):
        raw_path = next(
            (argument for argument in command if "tests/unit/test_" in argument),
            None,
        )
        if raw_path is None:
            raise AssertionError(f"unexpected command: {command!r}")
        file_path = raw_path[raw_path.index("tests/unit/test_") :].split("::", 1)[0]
        name = Path(file_path).stem.removeprefix("test_")
        with lock:
            pasada = passes.get(file_path, 0) + 1
            passes[file_path] = pasada
            alive.add(file_path)
            log.append((file_path, pasada, set(alive), timeout))
        synthetic = [
            sys.executable,
            "-c",
            _428J_PRELUDE + "\n" + plan[file_path],
            str(signals),
            name,
            str(pasada),
        ]
        try:
            return original(synthetic, run_kwargs, timeout)
        finally:
            with lock:
                alive.remove(file_path)
            (signals / f"{name}.{pasada}.vuelto").write_text("", encoding="ascii")

    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", _run)
    return {
        "signals": signals,
        "log": log,
        "passes": passes,
        "plan": plan,
    }


def _428j_corre(
    tmp_path: Path, plan: dict[str, str], processes: int, budget: float = 60
) -> dict:
    """Run the current signal world through the production candidate runner.

    Before: ``_428j_mundo`` has installed a real-process launcher for ``plan``.
    During: execute two node-ids per file with the requested whole-file limit.
    After: return only the production result; the caller retains the world
        returned by ``_428j_mundo`` for evidence assertions.
    """
    candidates = [
        f"{file_path}::test_{suffix}" for file_path in plan for suffix in ("a", "b")
    ]
    result = sp._run_candidates(
        tmp_path,
        candidates,
        budget_seconds=budget,
        kill_process_tree=True,
        report_files=True,
        processes=processes,
    )
    return result


def _428j_max_vivos(mundo: dict) -> int:
    """Return the largest live-file set recorded by a p-case.

    Before: ``mundo`` contains the locked real-process launch log.
    During: inspect each snapshot of files alive at launch.
    After: return the maximum observed live-file count.
    """
    return max((len(entry[2]) for entry in mundo["log"]), default=0)


def test_428j_p01_dos_a_la_vez_nunca_tres(tmp_path: Path, monkeypatch, capsys) -> None:
    """p-01 proves two whole files run together and never three.

    Before: six green files have mutual first-pair signals.
    During: compare whole-file execution with two processes against serial execution.
    After: both results match and the observed maxima are two and one.
    """
    plan = {
        f"tests/unit/test_f{i}.py": (
            f"acaba(0 if espera('f{1 - i}.1.inicio', 10.0) else 1)\n"
            if i < 2
            else "acaba(0)\n"
        )
        for i in range(6)
    }
    original = sp._run_candidate_with_tree_timeout
    mundo = _428j_mundo(monkeypatch, tmp_path, plan, original=original)
    result = _428j_corre(tmp_path, plan, 2)
    assert result == {"status": "green", "first_red": None}
    assert _428j_max_vivos(mundo) == 2
    assert mundo["passes"] == {f"tests/unit/test_f{i}.py": 1 for i in range(6)}
    assert (mundo["signals"] / "f0.1.fin").exists()
    assert (mundo["signals"] / "f1.1.fin").exists()
    assert not [
        line for line in capsys.readouterr().err.splitlines() if "AVISO" in line
    ]

    serial_plan = {file_path: "acaba(0)\n" for file_path in plan}
    serial_mundo = _428j_mundo(monkeypatch, tmp_path, serial_plan, original=original)
    serial_result = _428j_corre(tmp_path, serial_plan, 1)
    assert serial_result == result
    assert _428j_max_vivos(serial_mundo) == 1


def test_428j_p02_roja_solo_acompanada(tmp_path: Path, monkeypatch, capsys) -> None:
    """p-02 repeats an accompanied red alone and continues after green.

    Before: f1 fails only while f0 has not finished.
    During: run the five files with two whole-file processes.
    After: f1 turns green alone, emits one warning, and later files run.
    """
    plan = {
        "tests/unit/test_f0.py": "espera('f1.1.fin')\nacaba(0)\n",
        "tests/unit/test_f1.py": (
            "espera('f0.1.inicio')\n"
            "acaba(0 if (signals / 'f0.1.fin').exists() else 1)\n"
        ),
        **{f"tests/unit/test_f{i}.py": "acaba(0)\n" for i in range(2, 5)},
    }
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, 2)
    assert result == {"status": "green", "first_red": None}
    assert (
        capsys.readouterr()
        .err.splitlines()
        .count(
            "[suite-preflight] AVISO roja acompanada y verde sola: tests/unit/test_f1.py. "
            "Queda como ROJA CON CARGA: abre ahora la ficha que la arregla"
        )
        == 1
    )
    assert mundo["passes"]["tests/unit/test_f1.py"] == 2
    f1_log = [entry for entry in mundo["log"] if entry[0].endswith("test_f1.py")]
    assert mundo["log"][1][2] == {
        "tests/unit/test_f0.py",
        "tests/unit/test_f1.py",
    }
    assert f1_log[-1][2] == {"tests/unit/test_f1.py"}
    assert all(
        mundo["passes"][f"tests/unit/test_f{i}.py"] == 1 for i in range(5) if i != 1
    )


def test_428j_p03_roja_de_verdad_se_repite_sola(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """p-03 confirms a persistent red only after its isolated repetition.

    Before: f1 always exits red and f0 waits for the isolated launch signal.
    During: run the pair and inspect both f1 launch snapshots.
    After: the second isolated red is returned with its output.
    """
    plan = {
        "tests/unit/test_f0.py": (
            "espera('f1.1.vuelto', 30.0)\nespera('f1.2.inicio', 1.5)\nacaba(0)\n"
        ),
        "tests/unit/test_f1.py": "print(f'pasada {pasada}', flush=True)\nespera('f0.1.inicio')\nacaba(1)\n",
    }
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, 2)
    assert result["status"] == "red"
    assert result["first_red"]["candidate"] == "tests/unit/test_f1.py"
    assert result["first_red"]["exit_code"] == 1
    assert "pasada 2" in result["first_red"]["output_tail"]
    assert mundo["passes"]["tests/unit/test_f1.py"] == 2
    f1_log = [entry for entry in mundo["log"] if entry[0].endswith("test_f1.py")]
    assert mundo["log"][1][2] == {
        "tests/unit/test_f0.py",
        "tests/unit/test_f1.py",
    }
    assert f1_log[1][2] == {"tests/unit/test_f1.py"}
    assert "AVISO" not in capsys.readouterr().err


def test_428j_p04_nada_nuevo_tras_un_rojo(tmp_path: Path, monkeypatch) -> None:
    """p-04 proves files behind a persistent red are never launched.

    Before: f1 is persistently red and f2 through f5 are green.
    During: run the ordered tranche with two whole-file processes.
    After: only the initial pair and the isolated red repeat are launched.
    """
    plan = {
        "tests/unit/test_f0.py": "espera('f1.1.vuelto', 30.0)\nespera('f1.2.inicio', 1.5)\nacaba(0)\n",
        "tests/unit/test_f1.py": "espera('f0.1.inicio')\nacaba(1)\n",
        **{f"tests/unit/test_f{i}.py": "acaba(0)\n" for i in range(2, 6)},
    }
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, 2)
    assert result["status"] == "red"
    assert all(f"tests/unit/test_f{i}.py" not in mundo["passes"] for i in range(2, 6))


def test_428j_p05_plazo_agotado_nombra_lo_que_falta(
    tmp_path: Path, monkeypatch
) -> None:
    """p-05 names timed-out and never-started candidates in input order.

    Before: two long files and three short files share a ten-second budget.
    During: run with two whole-file processes and record launch evidence.
    After: unfinished and launched files match the original input order.
    """
    plan = {
        "tests/unit/test_f0.py": "acaba(0)\n",
        "tests/unit/test_f1.py": "time.sleep(60)\nacaba(0)\n",
        "tests/unit/test_f2.py": "acaba(0)\n",
        "tests/unit/test_f3.py": "time.sleep(60)\nacaba(0)\n",
        "tests/unit/test_f4.py": "acaba(0)\n",
    }
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, 2, budget=10)
    assert result["status"] == "timeout"
    assert result["first_red"] is None
    assert result["unfinished_candidates"] == [
        "tests/unit/test_f1.py::test_a",
        "tests/unit/test_f1.py::test_b",
        "tests/unit/test_f3.py::test_a",
        "tests/unit/test_f3.py::test_b",
        "tests/unit/test_f4.py::test_a",
        "tests/unit/test_f4.py::test_b",
    ]
    assert result["budget_exceeded_after"] == [
        "tests/unit/test_f0.py",
        "tests/unit/test_f1.py",
        "tests/unit/test_f2.py",
        "tests/unit/test_f3.py",
    ]
    assert "tests/unit/test_f4.py" not in mundo["passes"]


def test_428j_p06_el_plazo_es_uno(tmp_path: Path, monkeypatch) -> None:
    """p-06 proves later launches receive only the shared remaining budget.

    Before: six files each need 2.5 seconds and the tranche has four seconds.
    During: launch pairs and inspect the timeout passed to the later pair.
    After: later files are cut by the remaining shared budget and the run is short.
    """
    plan = {f"tests/unit/test_f{i}.py": "time.sleep(2.5)\nacaba(0)\n" for i in range(6)}
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    started = time.monotonic()
    result = _428j_corre(tmp_path, plan, 2, budget=4)
    assert result["status"] == "timeout"
    assert "tests/unit/test_f4.py" not in mundo["passes"]
    assert "tests/unit/test_f5.py" not in mundo["passes"]
    assert all(
        timeout is not None and timeout < 2
        for _file, _pass, _alive, timeout in mundo["log"][2:]
    )
    assert time.monotonic() - started < 30


@pytest.mark.parametrize(
    "variante",
    ["repeticion_larga", "vecino_largo"],
    ids=["repeticion_larga", "vecino_largo"],
)
def test_428j_p06_rojo_sin_aclarar_es_timeout(
    tmp_path: Path, monkeypatch, capsys, variante: str
) -> None:
    """p-06 keeps an unconfirmed red as timeout when its repeat cannot finish.

    Before: f1 is red initially and its repeat either sleeps or loses its slot.
    During: run each timing variant with the specified shared budget.
    After: timeout preserves the first red and leaves later files unstarted.
    """
    if variante == "repeticion_larga":
        plan = {
            "tests/unit/test_f0.py": "espera('f1.1.vuelto', 30.0)\nespera('f1.2.inicio', 1.5)\nacaba(0)\n",
            "tests/unit/test_f1.py": (
                "if pasada == '1':\n"
                "    espera('f0.1.inicio')\n"
                "    acaba(1)\n"
                "time.sleep(60)\nacaba(0)\n"
            ),
            "tests/unit/test_f2.py": "acaba(0)\n",
            "tests/unit/test_f3.py": "acaba(0)\n",
        }
        budget = 10
        expected_unfinished = [
            "tests/unit/test_f1.py::test_a",
            "tests/unit/test_f1.py::test_b",
            "tests/unit/test_f2.py::test_a",
            "tests/unit/test_f2.py::test_b",
            "tests/unit/test_f3.py::test_a",
            "tests/unit/test_f3.py::test_b",
        ]
        expected_after = ["tests/unit/test_f0.py", "tests/unit/test_f1.py"]
    else:
        plan = {
            "tests/unit/test_f0.py": "time.sleep(60)\nacaba(0)\n",
            "tests/unit/test_f1.py": "espera('f0.1.inicio')\nacaba(1)\n",
            "tests/unit/test_f2.py": "acaba(0)\n",
            "tests/unit/test_f3.py": "acaba(0)\n",
        }
        budget = 8
        expected_unfinished = [
            f"tests/unit/test_f{i}.py::{suffix}"
            for i in range(4)
            for suffix in ("test_a", "test_b")
        ]
        expected_after = ["tests/unit/test_f0.py", "tests/unit/test_f1.py"]
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, 2, budget=budget)
    assert result["status"] == "timeout"
    assert result["first_red"]["candidate"] == "tests/unit/test_f1.py"
    assert result["first_red"]["exit_code"] == 1
    assert result["unfinished_candidates"] == expected_unfinished
    assert result["budget_exceeded_after"] == expected_after
    assert mundo["passes"].get("tests/unit/test_f1.py") == (
        2 if variante == "repeticion_larga" else 1
    )
    assert "tests/unit/test_f2.py" not in mundo["passes"]
    assert "tests/unit/test_f3.py" not in mundo["passes"]
    assert "AVISO" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "modo", ["un_fichero", "un_proceso"], ids=["un_fichero", "un_proceso"]
)
def test_428j_p07_como_hoy_sin_repetir(
    tmp_path: Path, monkeypatch, capsys, modo: str
) -> None:
    """p-07 preserves serial and single-file behavior without repetition.

    Before: f0 is red, with f1 present only in the serial variant.
    During: run once with one file or one process.
    After: f0 launches exactly once and no red is repeated.
    """
    plan = {"tests/unit/test_f0.py": "acaba(1)\n"}
    if modo == "un_proceso":
        plan["tests/unit/test_f1.py"] = "acaba(0)\n"
        processes = 1
    else:
        processes = 2
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    result = _428j_corre(tmp_path, plan, processes)
    assert result["status"] == "red"
    assert result["first_red"]["candidate"] == "tests/unit/test_f0.py"
    assert mundo["passes"]["tests/unit/test_f0.py"] == 1
    assert "tests/unit/test_f1.py" not in mundo["passes"]
    assert "AVISO" not in capsys.readouterr().err


def test_428j_comando_largo_no_se_repite(tmp_path: Path, monkeypatch) -> None:
    """p-07 returns command-too-long without a repetition.

    Before: f0 is a real green process and f1 has an oversized node-id.
    During: compare parallel and serial candidate scheduling while spying calls.
    After: the long f1 call occurs once and f1 never launches.
    """
    plan = {
        "tests/unit/test_f0.py": "acaba(0)\n",
        "tests/unit/test_f1.py": "acaba(0)\n",
    }
    mundo = _428j_mundo(monkeypatch, tmp_path, plan)
    long_id = "tests/unit/test_f1.py::" + ("x" * (sp.CMDLINE_BUDGET + 100))
    calls: list[list[str]] = []
    original = sp._run_candidates

    def _spy(root, candidates, **kwargs):
        calls.append(list(candidates))
        return original(root, candidates, **kwargs)

    monkeypatch.setattr(sp, "_run_candidates", _spy)
    candidates = [
        "tests/unit/test_f0.py::test_a",
        "tests/unit/test_f0.py::test_b",
        long_id,
    ]
    result_parallel = sp._run_candidates(
        tmp_path,
        candidates,
        budget_seconds=60,
        kill_process_tree=True,
        report_files=True,
        processes=2,
    )
    result_serial = original(
        tmp_path,
        ["tests/unit/test_f0.py::test_a", "tests/unit/test_f0.py::test_b", long_id],
        budget_seconds=60,
        kill_process_tree=True,
        report_files=True,
        processes=1,
    )
    assert result_parallel == result_serial
    assert result_parallel["status"] == "command_too_long"
    assert [call for call in calls if call == [long_id]] == [[long_id]]
    assert "tests/unit/test_f1.py" not in mundo["passes"]


@pytest.mark.parametrize("con_rojo", [True, False], ids=["con_rojo", "sin_rojo"])
def test_428j_segundo_tramo_en_timeout(
    monkeypatch, tmp_path: Path, con_rojo: bool
) -> None:
    """p-06 keeps a second-tranche timeout blocked only with a pending red.

    Before: derivation supplies one first-tranche candidate and one reader.
    During: return green for the first tranche and timeout for the second.
    After: only the red-bearing timeout remains blocked; a clean timeout is green.
    """
    monkeypatch.setattr(
        sp,
        "derive_ticket_focales",
        lambda *_args: {
            "status": "derived",
            "candidates": ["tests/a.py::test_a"],
            "sources": {"path_consumers": {"second": ["tests/b.py"]}},
        },
    )
    monkeypatch.setattr(
        sp, "_nodeids_for_file", lambda _root, path: [f"{path}::test_b"]
    )
    calls = []

    def _run(_root, candidates, **_kwargs):
        calls.append(list(candidates))
        if len(calls) == 1:
            return {"status": "green", "first_red": None}
        return {
            "status": "timeout",
            "first_red": (
                {"candidate": "tests/b.py", "exit_code": 1} if con_rojo else None
            ),
            "unfinished_candidates": ["tests/b.py::test_b"],
        }

    monkeypatch.setattr(sp, "_run_candidates", _run)
    result = sp.derive_and_run_ticket_focales(tmp_path, [], [])
    assert result["status"] == ("timeout" if con_rojo else "green")
    assert result["execution"]["first_red"] == (
        {"candidate": "tests/b.py", "exit_code": 1} if con_rojo else None
    )
    assert result["unfinished_files"] == ["tests/b.py"]


def test_069q_q03_otro_texto_no_reutiliza_lo_guardado(tmp_path: Path) -> None:
    """Use fresh AST results when one test file changes its text.

    Before: the fixture contains a test importing ``scripts.alpha``.
    During: measure it, rewrite the same file, and measure the new content.
    After: node ids and static importers describe the matching version only.
    """
    repo = tmp_path / "repo"
    test_file = repo / "tests" / "test_texto.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "import scripts.alpha\n\n\ndef test_a():\n    pass\n", encoding="utf-8"
    )
    _git(repo, "init", "-q")
    _git(repo, "add", "tests/test_texto.py")

    with _shared_ast_analysis():
        assert sp._nodeids_for_file(repo, "tests/test_texto.py") == [
            "tests/test_texto.py::test_a"
        ]
        assert sp.find_static_importers(repo, ["scripts/alpha.py"]) == [
            "tests/test_texto.py"
        ]
        test_file.write_text(
            "import scripts.beta\n\n\ndef test_b():\n    pass\n", encoding="utf-8"
        )
        assert sp._nodeids_for_file(repo, "tests/test_texto.py") == [
            "tests/test_texto.py::test_b"
        ]
        assert sp.find_static_importers(repo, ["scripts/beta.py"]) == [
            "tests/test_texto.py"
        ]
        assert sp.find_static_importers(repo, ["scripts/alpha.py"]) == []


@pytest.mark.parametrize("salida", ["normal", "excepcion"])
def test_069q_q04_los_guardados_actuan_y_se_liberan(salida: str) -> None:
    """Verify cache hits, immutable imports, cleanup, and restoration.

    Before: retain the production AST module and importer function.
    During: exercise both cached calls and optionally fail inside the helper.
    After: both caches are empty and both production objects are restored.
    """
    original_ast = sp.ast
    original_imports = sp._ast_imports
    expected = (
        pytest.raises(RuntimeError, match="fallo dentro del ayudante")
        if salida == "excepcion"
        else contextlib.nullcontext()
    )
    with expected, _shared_ast_analysis() as parse:
        tree = sp.ast.parse("import os\n", filename="a.py")
        sp.ast.parse("import os\n", filename="a.py")
        assert parse.cache_info().hits == 1
        imports = sp._ast_imports
        first = imports(tree)
        imports(tree)
        assert imports.cache_info().hits == 1
        assert type(first) is frozenset
        assert first == {"os"}
        if salida == "excepcion":
            raise RuntimeError("fallo dentro del ayudante")

    assert parse.cache_info().currsize == 0
    assert imports.cache_info().currsize == 0
    assert sp.ast is original_ast
    assert sp._ast_imports is original_imports
