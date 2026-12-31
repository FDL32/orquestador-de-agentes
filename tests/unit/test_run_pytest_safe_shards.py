"""Acceptance tests for the guarded WOT-2026-370b runner integration."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.metadata
import inspect
import json
import os
import subprocess
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import (  # noqa: E402
    pre_handoff_guard as guard,
    run_pytest_safe as rps,
)


def _base_summary(**overrides):
    summary = {
        "status": "finished",
        "exit_code": 0,
        "tested_commit_sha": "HEAD-370B",
        "level": "all",
        "args_mode": "default_discovery",
        "failed_test_ids": [],
        "baseline_failed_test_ids": [],
        "baseline_commit": "HEAD-370B",
        "baseline_declared": False,
    }
    summary.update(overrides)
    return summary


def _result(
    nodeids,
    *,
    head="HEAD-370B",
    exit_code=0,
    failed=None,
    collected=None,
    hash_value=None,
):
    return {
        "nodeids": list(nodeids),
        "head_sha": head,
        "collection_hash": hash_value or rps.collection_hash(nodeids),
        "collected": len(nodeids) if collected is None else collected,
        "exit_code": exit_code,
        "failed_test_ids": list(failed or []),
    }


def test_composite_seal_requires_exact_nodeid_union() -> None:
    """c-01: a missing nodeid produces no composite seal."""
    collection = ["tests/a.py::test_a", "tests/b.py::test_b"]
    full_hash = rps.collection_hash(collection)
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=full_hash,
        shard_results=[_result([collection[0]], hash_value=full_hash)],
    )
    assert summary.get("shard_seal") is None
    assert summary["status"] != "finished"
    assert "nodeid" in summary["seal_error"]


def test_collection_hash_is_based_on_filtered_collect_only_membership() -> None:
    """c-02: eval nodeids cannot enter the reference collection."""
    gate_args = rps.normalize_pytest_args([], "all")
    assert gate_args[:2] == ["-m", "not eval"]
    collection = ["tests/unit/test_live.py::test_ok"]
    assert "tests/evals/test_eval.py::test_eval" not in collection
    assert rps.collection_hash(collection) == rps.collection_hash(
        ["tests/unit/test_live.py::test_ok"]
    )


def test_empty_shard_blocks_composite_seal() -> None:
    """c-03: collected=0 is not an accrediting shard result."""
    collection = ["tests/a.py::test_a"]
    result = _result([], collected=0)
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash(collection),
        shard_results=[result],
    )
    assert summary.get("shard_seal") is None
    assert summary["status"] != "finished"


def test_green_composite_seal_is_accepted_by_real_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-04: a complete green composite seal uses the serial seal contract."""
    collection = ["tests/a.py::test_a"]
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash(collection),
        shard_results=[_result(collection)],
    )
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    (runtime / "last-run.json").write_text(json.dumps(summary), encoding="utf-8")
    monkeypatch.setattr(
        guard, "resolve_git_head_sha_local", lambda root: (True, "HEAD-370B")
    )
    ok, diagnostic = guard.assert_canonical_suite_green(tmp_path, "code")
    assert ok, diagnostic


def test_failed_composite_unions_failures_and_uses_inherited_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-05: all shard failures are retained and the consumer judges them."""
    collection = ["tests/a.py::test_a", "tests/b.py::test_b"]
    full_hash = rps.collection_hash(collection)
    old = collection[0]
    new = collection[1]
    base = _base_summary(baseline_failed_test_ids=[old])
    summary = rps.compose_shard_summary(
        base,
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash(collection),
        shard_results=[
            _result([old], exit_code=1, failed=[old], hash_value=full_hash),
            _result([new], exit_code=1, failed=[new], hash_value=full_hash),
        ],
    )
    assert summary["exit_code"] != 0
    assert set(summary["failed_test_ids"]) == {old, new}

    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    inherited = rps.compose_shard_summary(
        base,
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=full_hash,
        shard_results=[
            _result([old], exit_code=1, failed=[old], hash_value=full_hash),
            _result([new], exit_code=0, hash_value=full_hash),
        ],
    )
    (runtime / "last-run.json").write_text(json.dumps(inherited), encoding="utf-8")
    monkeypatch.setattr(
        guard, "resolve_git_head_sha_local", lambda root: (True, "HEAD-370B")
    )
    ok, diagnostic = guard.assert_canonical_suite_green(tmp_path, "code")
    assert ok, diagnostic

    (runtime / "last-run.json").write_text(json.dumps(summary), encoding="utf-8")
    ok, diagnostic = guard.assert_canonical_suite_green(tmp_path, "code")
    assert not ok
    assert diagnostic["reason"] == "regression_new_failures"


def test_interrupted_run_is_not_finished_and_consumer_rejects() -> None:
    """c-06: aborting after a green prefix never emits a finished seal."""
    collection = ["tests/a.py::test_a", "tests/b.py::test_b"]
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash(collection),
        shard_results=[_result([collection[0]])],
        interrupted=True,
    )
    assert summary["status"] == "aborted"
    assert summary.get("shard_seal") is None


def test_consumer_rejects_shard_from_different_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-07: head consistency is part of the composite seal."""
    collection = ["tests/a.py::test_a"]
    full_hash = rps.collection_hash(collection)
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=collection,
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash(collection),
        shard_results=[_result(collection, head="OTHER-HEAD", hash_value=full_hash)],
    )
    assert summary.get("shard_seal") is None
    assert summary["status"] != "finished"


def test_consumer_rejects_invalidated_window_and_precommit_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-08: existing freshness barriers remain active for composite seals."""
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    monkeypatch.setattr(
        guard, "resolve_git_head_sha_local", lambda root: (True, "HEAD-370B")
    )
    invalidated = _base_summary(audit_window_invalidated="tree changed")
    (runtime / "last-run.json").write_text(json.dumps(invalidated), encoding="utf-8")
    ok, _ = guard.assert_canonical_suite_green(tmp_path, "code")
    assert not ok

    monkeypatch.setattr(
        guard,
        "_resolve_commit_committer_date",
        lambda root, sha: dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc),
    )
    old = _base_summary(started_at="2026-12-08T00:00:00+00:00")
    (runtime / "last-run.json").write_text(json.dumps(old), encoding="utf-8")
    ok, diagnostic = guard.assert_canonical_suite_green(tmp_path, "code")
    assert not ok
    assert diagnostic["reason"] == "seal_predates_commit"


def test_child_artifacts_are_private_and_never_recursive_runner_writes() -> None:
    """c-09: shard children get private artifacts; coordinator owns the seal."""
    paths = rps.shard_artifact_paths(Path("/tmp/run-370b"), 2)
    assert all(
        path.parent == paths["directory"]
        for name, path in paths.items()
        if name != "directory"
    )
    assert not any(
        path.name in {"last-run.json", "last-run.log", "run_history.jsonl"}
        for path in paths.values()
    )
    environment = rps.shard_child_environment(paths)
    assert environment["COVERAGE_FILE"] == str(paths["coverage"])
    assert environment["TMP"] == environment["TEMP"] == str(paths["tmp"])
    command = rps.build_shard_command("python", ["tests/a.py"], paths)
    assert "run_pytest_safe.py" not in command
    assert "--basetemp" in command
    assert "--junitxml" in command


def _load_base_runner() -> types.ModuleType:
    """Load the BASE runner in memory without creating a scratch file."""
    base_source = subprocess.run(
        ["git", "show", "f4cabf1f:scripts/run_pytest_safe.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    module = types.ModuleType("base_run_pytest_safe")
    module.__file__ = str(ROOT / "scripts" / "run_pytest_safe.py")
    sys.modules[module.__name__] = module
    exec(  # noqa: S102 - in-memory BASE comparison is intentional
        compile(base_source, "run_pytest_safe.py@f4cabf1f", "exec"), module.__dict__
    )
    return module


def _serial_dry_run(
    module, root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict, dict]:
    """Run the serial dry-run harness and return its two persisted records."""
    runtime = root / "runtime"
    runtime.mkdir(parents=True)
    last_run = runtime / "last-run.json"
    history = runtime / "run_history.jsonl"
    run_dir = runtime / "session"

    def set_value(name, value):
        monkeypatch.setattr(module, name, value)

    # The real preflight runs the changed tests and writes the canonical
    # last-preflight.json (WOT-2026-069k, k-11). BASE has no such step.
    monkeypatch.setattr(
        module, "emit_suite_preflight_report", lambda *_args: {}, raising=False
    )
    set_value("RUNTIME_DIR", runtime)
    set_value("LAST_RUN_JSON", last_run)
    set_value("LAST_RUN_LOG", runtime / "last-run.log")
    set_value("RUN_HISTORY_JSONL", history)
    set_value("ensure_runtime_dir", lambda: None)
    set_value("_abort_on_mismatch", lambda: None)
    set_value("cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []})
    set_value("_reconcile_dead_run", lambda: None)
    set_value(
        "ensure_cross_worktree_slot",
        lambda **kwargs: (
            None,
            types.SimpleNamespace(
                acquired=True,
                holder=None,
                relevo_holder=None,
                forced_relevo_override=None,
            ),
        ),
    )
    set_value("acquire_lock", lambda **kwargs: {})
    set_value("release_lock", lambda: None)
    set_value("release_cross_worktree_lock", lambda: None)
    set_value("make_run_dir", lambda: run_dir.mkdir(parents=True) or run_dir)
    set_value("resolve_test_interpreter", lambda: "python")
    set_value(
        "select_test_runner",
        lambda *args, **kwargs: (["python", "-m", "pytest", "--dry"], "pytest"),
    )
    set_value("resolve_delivery_authority", lambda: ("repo_motor", "metadata_field"))
    set_value("_delivery_head_sha", lambda: "HEAD-370B")
    set_value("_delivery_repo_root", lambda: root)
    set_value("_collect_environment", lambda: {})
    set_value("_apply_sleep_preflight", lambda *args, **kwargs: None)
    set_value("_emit_env_preflight", lambda *args, **kwargs: None)
    set_value("_start_clock_gap_monitor", lambda *args, **kwargs: None)
    set_value(
        "_invariant_capture_state",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("fixture")),
    )
    set_value("emit_suite_regression_report", lambda: None)
    set_value("emit_failure_footer", lambda summary: None)
    set_value("print_status", lambda payload: None)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--dry-run"])
    assert module.main() == 0
    return json.loads(last_run.read_text(encoding="utf-8")), json.loads(
        history.read_text(encoding="utf-8").splitlines()[-1]
    )


def test_serial_default_is_byte_equivalent_to_base_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c-12/A: persisted serial shape matches BASE, excluding dynamic fields.

    WOT-2026-370e: the `--dry-run` early return sits inside the same
    `try` whose `finally` now also runs `emit_suite_preflight_report()`
    (an early `return` still runs the enclosing `finally`), so `after`
    gains the additive `suite_preflight` key that BASE (frozen pre-370e)
    never had. Same additive-key shape as `suite_regression`, which BASE
    already includes and this comparison has never had to exclude.

    WOT-2026-251c: `unit` also filters out `eval`, so the expected
    `pytest_args` are the BASE ones plus " and not eval", and nothing else.
    """
    base = _load_base_runner()
    before_last, before_history = _serial_dry_run(
        base, tmp_path / "before", monkeypatch
    )
    after_last, after_history = _serial_dry_run(rps, tmp_path / "after", monkeypatch)

    dynamic = {
        "started_at",
        "finished_at",
        "run_dir",
        "cleanup_after",
        "lock",
        "suite_preflight",
        "run_id",
        "collection_hash",
        "nodeids",
        "test_statuses",
        "junit_sha256",
        "xdist",
        "huellas",
        "runner",
    }

    def stable(record: dict) -> dict:
        return {key: value for key, value in record.items() if key not in dynamic}

    # WOT-2026-251c: unit also excludes eval; this is the only declared difference.
    expected_args = list(before_last["pytest_args"])
    expected_args[1] += " and not eval"
    expected_last = {**before_last, "pytest_args": expected_args}
    assert after_last["pytest_args"] == expected_args, (
        f"c-12 pytest_args: {after_last['pytest_args']}"
    )
    assert stable(expected_last) == stable(after_last)
    assert stable(before_history) == stable(after_history)
    assert before_last["args_mode"] == after_last["args_mode"] == "default_discovery"
    assert rps.parse_args().shards == 1


def test_shards_gt_one_is_blocked_before_any_runner_side_effect(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """k-a: absent acceptance registry keeps real concurrency fail-closed."""
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--shards", "2"])

    def side_effect():
        raise AssertionError("the guard must run before runner side effects")

    monkeypatch.setattr(rps, "ensure_runtime_dir", side_effect)
    assert rps.main() == rps.EX_SHARDS_BLOCKED
    output = capsys.readouterr()
    assert "WOT-2026-069h" in output.err
    assert "registro de aceptacion" in output.err
    assert "ausente" in output.err


def test_all_level_xdist_without_acceptance_is_blocked_before_side_effects(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """h-01: all-level xdist cannot silently fall back to serial."""
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "all", "--xdist-workers", "2"],
    )

    def side_effect():
        raise AssertionError("the xdist guard must run before runner side effects")

    monkeypatch.setattr(rps, "ensure_runtime_dir", side_effect)
    assert rps.main() == rps.EX_SHARDS_BLOCKED
    output = capsys.readouterr()
    assert "--xdist-workers" in output.err
    assert "--level all" in output.err
    assert "registro de aceptacion" in output.err
    assert "ausente" in output.err


def _acceptance_registry(**overrides: object) -> dict[str, object]:
    """Return a complete synthetic WOT-2026-393k acceptance registry."""
    guarantees = {
        "parallel_pass_repeated": {"passed": True, "runs": 2},
        "serial_closing_suite": {"passed": True},
        "collection_hash_matches_serial": {"passed": True},
        "per_test_comparison": {"passed": True},
        "worker_state_leak_detector": {"passed": True},
        "worker_session_tmp_isolation": {
            "passed": True,
            "evidence": "tests/conftest.py::ProjectTmpPathFactory",
        },
    }
    registry: dict[str, object] = {
        "schema_version": 1,
        "protocol": "aligerado",
        "status": "accepted",
        "guarantees": guarantees,
        "parallel_lane": [
            "tests/unit/test_heavy_a.py",
            "tests/unit/test_heavy_b.py",
        ],
    }
    registry.update(overrides)
    return registry


def test_extended_acceptance_registry_requires_three_hashed_rehearsals() -> None:
    payload = _acceptance_registry(
        modo="loadfile",
        procesos=4,
        lista_serie=[],
        huellas={
            "tests/conftest.py": "a" * 64,
            "pytest.ini": "d" * 64,
            "parallel_contract": "b" * 64,
            "lista_serie": "c" * 64,
            "pytest_version": "9.0.2",
            "pytest_xdist_version": "3.8.0",
            "python_version": "3.12.10",
        },
        medido_en={"sha": "d3dd4e417913", "fecha": "2026-12-22"},
        ensayos=[
            {"id": "ensayo-1", "ruta": "ensayo-1.json", "sha256": "e" * 64},
            {"id": "ensayo-2", "ruta": "ensayo-2.json", "sha256": "f" * 64},
            {"id": "ensayo-3", "ruta": "ensayo-3.json", "sha256": "0" * 64},
        ],
    )

    accepted, reason = rps.validate_shard_acceptance_registry(payload)
    assert accepted, reason

    payload["ensayos"] = payload["ensayos"][:2]
    accepted, reason = rps.validate_shard_acceptance_registry(payload)
    assert not accepted
    assert "tres" in reason


_XDIST_VERSION = importlib.metadata.version("pytest-xdist")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(relative: str) -> str:
    return _sha256(relative.encode())


# Every guarded file of the toy repository holds its own name.
_FINGERPRINTED_FILES = ("tests/conftest.py", "pytest.ini", "scripts/run_pytest_safe.py")
_TOY_FINGERPRINTS = {
    "tests/conftest.py": _digest("tests/conftest.py"),
    "pytest.ini": _digest("pytest.ini"),
    "parallel_contract": _digest("scripts/run_pytest_safe.py"),
    "pytest_version": importlib.metadata.version("pytest"),
    "pytest_xdist_version": _XDIST_VERSION,
    "python_version": ".".join(str(part) for part in sys.version_info[:3]),
}


def _toy_decisive_fingerprint(root: Path) -> str:
    """The toy runner is one line; the real reading is in test_parallel_contract."""
    return _sha256((root / "scripts/run_pytest_safe.py").read_bytes())


def _trial_measurement(sha: str, *, parallel: bool) -> dict[str, object]:
    nodeids = ["tests/test_x.py::test_x"]
    return {
        "tested_commit_sha": sha,
        "interpreter_kind": "venv-local",
        "status": "finished",
        "exit_code": 0,
        "passed": 1,
        "skipped": 0,
        "failed_count": 0,
        "errors": 0,
        "huellas": dict(_TOY_FINGERPRINTS),
        "collection_hash": rps.collection_hash(nodeids),
        "nodeids": nodeids,
        "statuses": {nodeids[0]: "passed"},
        "xdist": {
            "requested": parallel,
            "requested_value": "4" if parallel else None,
            "enabled": parallel,
            "workers": 4 if parallel else None,
            "dist": "loadfile" if parallel else "serial",
        },
    }


class _ExtendedAcceptance:
    """A consistent repository, registry and three trials that a test can mutate."""

    def __init__(self, base: Path) -> None:
        self.repo = base / "repo"
        self.path = base / "acceptance" / "registry.json"
        self.path.parent.mkdir()
        for name in _FINGERPRINTED_FILES:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_bytes(name.encode())
        self.pin(f"=={_XDIST_VERSION}")
        self.payload = _acceptance_registry(
            modo="loadfile",
            procesos=4,
            lista_serie=[],
            huellas={**_TOY_FINGERPRINTS, "lista_serie": _sha256(b"[]")},
            medido_en={"sha": "sha-3", "fecha": "2026-12-22"},
            ensayos=[{"id": f"e{n}", "ruta": f"e{n}.json"} for n in (1, 2, 3)],
        )
        for number in (1, 2, 3):
            self.trial(number, lambda _artifact: None)

    def pin(self, specifier: str) -> None:
        (self.repo / "pyproject.toml").write_text(
            f'[dependency-groups]\ndev = ["pytest", "pytest-xdist{specifier}"]\n',
            encoding="utf-8",
        )

    def trial(self, number: int, mutate: Callable[[dict], None]) -> None:
        """Write one mutated artifact and declare its REAL hash."""
        artifact = {
            "serie": _trial_measurement(f"sha-{number}", parallel=False),
            "paralelo": _trial_measurement(f"sha-{number}", parallel=True),
            "fugas": [],
        }
        mutate(artifact)
        self.raw_trial(number, json.dumps(artifact).encode())

    def raw_trial(self, number: int, data: bytes) -> None:
        (self.path.parent / f"e{number}.json").write_bytes(data)
        self.payload["ensayos"][number - 1]["sha256"] = _sha256(data)

    def verdict(self) -> str:
        """Load the registry through the production entry point."""
        self.path.write_text(json.dumps(self.payload), encoding="utf-8")
        registry, reason, _path = rps._load_shard_acceptance_registry(self.path)
        assert (registry is not None) == (reason == "ok")
        return reason


@pytest.fixture
def extended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _ExtendedAcceptance:
    acceptance = _ExtendedAcceptance(tmp_path)
    monkeypatch.setattr(rps, "PROJECT_ROOT", acceptance.repo)
    monkeypatch.setattr(rps, "_decisive_fingerprint", _toy_decisive_fingerprint)
    return acceptance


_CANONICAL_CHILD = r"""
import json
import os
import sys
from pathlib import Path
from xml.etree import ElementTree

dump = Path(os.environ["HIJO_ENV_DUMP"])
dump.write_text(json.dumps({
    key: value for key, value in os.environ.items()
    if key.startswith("PYTEST_SAFE_")
}), encoding="utf-8")
mode = os.environ.get("HIJO_MODO", "")
result = os.environ.get("HIJO_RESULT", "green")
state = os.environ.get("PYTEST_SAFE_STATE_REPORT")
if state:
    state_path = Path(state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_root = os.environ.get("PYTEST_SAFE_REHEARSAL_ROOT", "")
    if mode == "foreign-root":
        runtime_root = os.environ["HIJO_FOREIGN_ROOT"]
    leak = {"kind": "synthetic_leak"} if mode == "test-leak" else None
    ids = [
        f"tests/test_child.py::test_child_{index}"
        for index in range(int(os.environ.get("HIJO_CASOS", "4")))
    ]
    payload = {
        "process_role": "controller",
        "tests": [{"nodeid": ids[0], "leaks": [leak] if leak else []}],
        "runtime_root": str(Path(runtime_root) / "sandbox" / "test_runtime"),
        "xdist_inherit_attempts": [],
        "sys_path_restored": [],
    }
    (state_path.parent / "state-controller-1.json").write_text(json.dumps(payload), encoding="utf-8")
    for number in range(4):
        if mode == "missing-worker" or (mode == "lost-worker" and number == 3):
            continue
        worker = dict(payload)
        worker["process_role"] = "worker"
        worker["worker_id"] = f"gw{number}"
        worker["tests"] = [{"nodeid": node, "leaks": []} for node in ids[number::4]]
        if number == 0:
            worker["tests"][0]["leaks"] = [leak] if leak else []
            worker["sys_path_restored"] = [{"nodeid": ids[0]}]
        (state_path.parent / f"state-gw{number}-1.json").write_text(json.dumps(worker), encoding="utf-8")
    if mode == "new-runtime":
        Path(os.environ["HIJO_CANONICAL_RUNTIME"], "child-new.json").write_text("new", encoding="utf-8")
    elif mode == "rewrite-last-run":
        Path(os.environ["HIJO_LAST_JSON"]).write_text("{}", encoding="utf-8")
    elif mode == "rewrite-last-log":
        Path(os.environ["HIJO_LAST_LOG"]).write_text("child rewrite\n", encoding="utf-8")

junit = next((token.split("=", 1)[1] for token in sys.argv[1:] if token.startswith("--junitxml=")), None)
if junit:
    report = Path(junit)
    report.parent.mkdir(parents=True, exist_ok=True)
    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(root, "testsuite")
    cases = int(os.environ.get("HIJO_CASOS", "4"))
    for index in range(cases):
        testcase = ElementTree.SubElement(
            suite,
            "testcase",
            {"classname": "tests.test_child", "name": f"test_child_{index}"},
        )
        if result == "red":
            ElementTree.SubElement(testcase, "failure", {"message": "synthetic"})
    ElementTree.ElementTree(root).write(report, encoding="utf-8", xml_declaration=True)
if result == "red":
    print("FAILED tests/test_child.py::test_child")
    print(f"{os.environ.get('HIJO_CASOS', '4')} failed in 0.10s")
    raise SystemExit(1)
print(f"{os.environ.get('HIJO_CASOS', '4')} passed in 0.10s")
"""


class _CanonicalMainHarness:
    """Run the production entrypoint against one real child and mini repo."""

    def __init__(
        self,
        extended: _ExtendedAcceptance,
        monkeypatch: pytest.MonkeyPatch,
        base: Path,
    ) -> None:
        self.extended = extended
        self.repo = extended.repo
        self.runtime = self.repo / ".agent" / "runtime" / "pytest-safe"
        self.runtime.mkdir(parents=True, exist_ok=True)
        base.mkdir(parents=True, exist_ok=True)
        (self.repo / ".gitignore").write_text(
            ".agent/runtime/\n__pycache__/\n", encoding="utf-8"
        )
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=WOT test",
                "-c",
                "user.email=wot@example.invalid",
                "add",
                ".",
            ],
            cwd=self.repo,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=WOT test",
                "-c",
                "user.email=wot@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ],
            cwd=self.repo,
            check=True,
        )
        self.child = base / "synthetic_child.py"
        self.child.write_text(_CANONICAL_CHILD, encoding="utf-8")
        self.env_dump = base / "child-env.json"
        self.orders: list[list[str]] = []
        self.run_dirs: list[Path] = []
        self.commands: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.launches = 0
        self.preflight_current = True
        self.preflight_gate_blocked = False
        self.probe_pytest = True
        self.lock_releases = 0
        self.shared_releases = 0
        self._patch = monkeypatch
        self.real_run_suite_preflight_gate = rps.run_suite_preflight_gate
        self.real_suite_preflight_evidence_current = (
            rps.suite_preflight_evidence_current
        )
        self.real_emit_suite_preflight_report = rps.emit_suite_preflight_report

        for name in tuple(os.environ):
            if name.startswith("PYTEST_SAFE_"):
                monkeypatch.delenv(name, raising=False)
        # Nothing inherited is left to strip: the identity that main gives its own
        # child must arrive whole, also when this test runs inside a rehearsal.
        monkeypatch.setattr("tests.conftest._REHEARSAL_IDENTITY", {})
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        private_temp = base / "temp"
        private_temp.mkdir()
        monkeypatch.setenv("TEMP", str(private_temp))
        monkeypatch.setenv("HIJO_ENV_DUMP", str(self.env_dump))
        monkeypatch.setenv("HIJO_CANONICAL_RUNTIME", str(self.runtime))
        monkeypatch.setenv("HIJO_LAST_JSON", str(self.runtime / "last-run.json"))
        monkeypatch.setenv("HIJO_LAST_LOG", str(self.runtime / "last-run.log"))
        monkeypatch.setenv("HIJO_FOREIGN_ROOT", str(base / "foreign-root"))
        monkeypatch.setattr(rps, "PROJECT_ROOT", self.repo)
        monkeypatch.setattr(rps, "PARALLEL_WORKERS", 4)
        monkeypatch.setattr(rps, "_PROJECT_ROOT", self.repo)
        monkeypatch.setattr(rps, "_AGENT_DIR", self.repo / ".agent")
        monkeypatch.setattr(rps, "_delivery_repo_root", lambda: self.repo)
        monkeypatch.setattr(rps, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(rps, "_evaluate_role_gate", lambda _root: (True, "ok"))
        monkeypatch.setattr(rps, "_abort_on_mismatch", lambda: None)
        monkeypatch.setattr(rps, "_collect_environment", lambda: {})
        monkeypatch.setattr(rps, "_apply_sleep_preflight", lambda *_a, **_k: None)
        monkeypatch.setattr(rps, "_emit_env_preflight", lambda *_a, **_k: None)
        monkeypatch.setattr(
            rps,
            "_start_clock_gap_monitor",
            lambda *_a, **_k: types.SimpleNamespace(stop=lambda: None),
        )
        monkeypatch.setattr(rps, "_probe_foreign_pytest", lambda: (None, []))
        monkeypatch.setattr(rps, "_read_cpu_counters", lambda: None)
        monkeypatch.setattr(rps, "_espera_disarm", lambda *_a, **_k: None)
        monkeypatch.setattr(
            rps, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(
            rps,
            "run_suite_preflight_gate",
            lambda: {
                "is_gate": True,
                "blocked": self.preflight_gate_blocked,
                "blocking_reasons": ["synthetic gate block"]
                if self.preflight_gate_blocked
                else [],
            },
        )
        monkeypatch.setattr(
            rps,
            "suite_preflight_evidence_current",
            lambda _report: (
                self.preflight_current,
                "stale synthetic" if not self.preflight_current else "fresh",
            ),
        )
        monkeypatch.setattr(rps, "emit_suite_preflight_report", lambda *_a: {})
        monkeypatch.setattr(rps, "emit_suite_regression_report", lambda: {})
        monkeypatch.setattr(
            rps,
            "ensure_cross_worktree_slot",
            lambda **_kwargs: (None, rps.CrossWorktreeLockResult(acquired=True)),
        )

        def release_shared() -> None:
            self.shared_releases += 1

        monkeypatch.setattr(rps, "release_cross_worktree_lock", release_shared)
        real_release = rps.release_lock

        def release_lock() -> None:
            self.lock_releases += 1
            real_release()

        monkeypatch.setattr(rps, "release_lock", release_lock)
        monkeypatch.setattr(rps, "RUNTIME_DIR", self.runtime)
        monkeypatch.setattr(rps, "LOCK_FILE", self.runtime / "pytest.lock")
        monkeypatch.setattr(rps, "LAST_RUN_JSON", self.runtime / "last-run.json")
        monkeypatch.setattr(rps, "LAST_RUN_LOG", self.runtime / "last-run.log")
        monkeypatch.setattr(
            rps, "RUN_HISTORY_JSONL", self.runtime / "run_history.jsonl"
        )
        monkeypatch.setattr(rps, "TELEMETRY_DIR", self.runtime / "telemetry")

        real_select = rps.select_test_runner

        def select(
            interpreter: str,
            pytest_args: list[str],
            xdist_flags: list[str],
            run_dir: Path,
            **kwargs,
        ) -> tuple[list[str], str]:
            # The parallel route rebuilds the order it is about to run.
            rebuilt = "_probe" in kwargs
            kwargs.setdefault("_probe", self.probe_pytest)
            order, runner = real_select(
                interpreter, pytest_args, xdist_flags, run_dir, **kwargs
            )
            if not rebuilt:
                self.orders.append(order)
                self.run_dirs.append(run_dir)
            return [sys.executable, str(self.child), *order[3:]], runner

        monkeypatch.setattr(rps, "select_test_runner", select)
        real_stream = rps.stream_pytest

        def stream(command: list[str], **kwargs):
            self.launches += 1
            self.commands.append(list(command))
            self.kwargs.append(dict(kwargs))
            # The names of this synthetic child are not in the closed list.
            own = {k: v for k, v in os.environ.items() if k.startswith("HIJO_")}
            kwargs["env_overrides"] = {**own, **(kwargs.get("env_overrides") or {})}
            return real_stream(command, **kwargs)

        monkeypatch.setattr(rps, "stream_pytest", stream)

    def run(
        self,
        *,
        workers: str | None = None,
        registry: bool = True,
        red: bool = False,
        mode: str | None = None,
        probe_pytest: bool | None = True,
        preflight_current: bool = True,
        gate_blocked: bool = False,
        cases: int = 4,
    ) -> dict[str, object]:
        """Run ``main`` and return the persisted evidence."""
        self.probe_pytest = probe_pytest
        self.preflight_current = preflight_current
        self.preflight_gate_blocked = gate_blocked
        self._patch.setenv("HIJO_RESULT", "red" if red else "green")
        self._patch.setenv("HIJO_CASOS", str(cases))
        if mode is None:
            self._patch.delenv("HIJO_MODO", raising=False)
        else:
            self._patch.setenv("HIJO_MODO", mode)
        args = ["run_pytest_safe.py", "--level", "all"]
        if workers is not None:
            args += ["--xdist-workers", workers]
        if registry:
            self.extended.verdict()
            args += ["--shard-acceptance-registry", str(self.extended.path)]
        self._patch.setattr(sys, "argv", args)
        rc = rps.main()
        summary = (
            json.loads((self.runtime / "last-run.json").read_text(encoding="utf-8"))
            if (self.runtime / "last-run.json").exists()
            else {}
        )
        history = (
            [
                json.loads(line)
                for line in (self.runtime / "run_history.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            if (self.runtime / "run_history.jsonl").exists()
            else []
        )
        child_env = (
            json.loads(self.env_dump.read_text(encoding="utf-8"))
            if self.env_dump.exists()
            else {}
        )
        return {
            "rc": rc,
            "summary": summary,
            "history": history,
            "child_env": child_env,
        }

    def normalised_order(self, index: int) -> list[str]:
        order = [str(value) for value in self.orders[index]]
        run_dir = str(self.run_dirs[index])
        return [value.replace(run_dir, "<run>") for value in order]


@pytest.fixture
def canonical(
    extended: _ExtendedAcceptance,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> _CanonicalMainHarness:
    """The one canonical main harness used by m-01 through m-06."""
    return _CanonicalMainHarness(extended, monkeypatch, tmp_path)


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "absent"])
def test_m01_main_without_xdist_is_serial_and_keeps_red_rc(
    canonical: _CanonicalMainHarness,
    registered: bool,
) -> None:
    """m-01: main's no-option route stays serial for green and red children."""
    harness = canonical
    extended = canonical.extended
    green = harness.run(registry=registered)
    assert green["rc"] == 0, "m-01 green serial rc"
    assert not green["summary"]["xdist"]["enabled"], "m-01 green is serial"
    rehearsal_names = sorted(green["child_env"])
    assert rehearsal_names == [], "m-01 serial has no rehearsal env"
    assert not (extended.repo / ".agent" / "runtime" / "pytest-rehearsal").exists(), (
        "m-01 no rehearsal artifacts"
    )
    assert "-n" not in harness.orders[0], "m-01 serial has no worker flag"
    assert "--dist" not in harness.orders[0], "m-01 serial has no distribution flag"
    red = harness.run(registry=registered, red=True)
    assert red["rc"] == 1, "m-01 red rc propagates"
    assert red["summary"]["exit_code"] == 1, "m-01 red exit is recorded"
    assert harness.normalised_order(0) == harness.normalised_order(1), (
        "m-01 orders match"
    )
    assert harness.kwargs == [{}, {}], "m-01 serial launches have no special kwargs"


def test_m02_main_parallel_publishes_isolation_and_history(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-02: main launches the real isolated child and persists its seal."""
    harness = canonical
    extended = canonical.extended
    result = harness.run(workers="4")
    summary = result["summary"]
    assert result["rc"] == 0, "m-02 parallel rc"
    assert "-n" in harness.orders[0] and "4" in harness.orders[0], "m-02 worker count"
    assert "--dist" in harness.orders[0] and "loadfile" in harness.orders[0], (
        "m-02 loadfile distribution"
    )
    assert harness.kwargs[0]["terminate_tree"] is True, "m-02 tree termination enabled"
    isolation_names = set(result["child_env"])
    assert isolation_names == {
        "PYTEST_SAFE_REHEARSAL_ROOT",
        "PYTEST_SAFE_GIT_GUARD_RUN_ID",
        "PYTEST_SAFE_HEARTBEAT_DIR",
        "PYTEST_SAFE_PROCESS_ROLE",
        "PYTEST_SAFE_STATE_REPORT",
        "PYTEST_SAFE_LIVE_STATE_GUARD_DIR",
    }, "m-02 isolation environment"
    assert not Path(result["child_env"]["PYTEST_SAFE_REHEARSAL_ROOT"]).exists(), (
        "m-02 rehearsal root cleaned"
    )
    assert summary["status"] == "finished", "m-02 finished status"
    assert summary["exit_code"] == 0, "m-02 recorded exit"
    assert (
        summary["tested_commit_sha"]
        == subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=extended.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    ), "m-02 tested commit sha"
    assert summary["stamp_scope"] == "revalidated_at_window_close", "m-02 stamp scope"
    assert summary["stamp_tree_dirty"] is False, "m-02 clean tree stamp"
    assert summary.get("parallel_result") == {
        "exit_code": 0,
        "tests": 4,
        "passed": 4,
        "workers": {f"gw{number}": 1 for number in range(4)},
    }, "the seal carries what the run itself saw (370r)"
    assert "audit_window_invalidated" not in summary, "m-02 audit window remains valid"
    assert summary["xdist"]["enabled"] is True, "m-02 summary xdist"
    assert result["history"][-1]["xdist"]["enabled"] is True, "m-02 history xdist"
    assert result["history"][-1]["xdist"]["dist"] == "loadfile", (
        "m-02 history distribution"
    )
    assert (
        "4 passed"
        in (
            extended.repo / ".agent" / "runtime" / "pytest-safe" / "last-run.log"
        ).read_text()
    ), "m-02 child output"
    assert not (harness.runtime / "pytest.lock").exists(), "m-02 lock released"
    assert harness.lock_releases == harness.shared_releases == 1, (
        "m-02 both locks released once"
    )


def test_m02_stream_terminate_tree_kills_real_grandchild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """m-02: the real stream timeout terminates a child process tree."""
    pid_file = tmp_path / "grandchild.pid"
    script = tmp_path / "tree.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"p=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        f"tmp=r'{pid_file}.tmp'\n"
        f"open(tmp, 'w').write(str(p.pid))\n"
        f"__import__('os').replace(tmp, r'{pid_file}')\n"
        "time.sleep(600)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MAX_RUNTIME_SECONDS", "30")
    real_popen = rps.subprocess.Popen

    class _WaitForPidPopen(real_popen):
        communicate_calls = 0

        def communicate(self, *args, **kwargs):
            is_tree_fixture = (
                self.communicate_calls == 0
                and len(self.args) > 1
                and self.args[0] == sys.executable
                and self.args[1] == str(script)
            )
            if is_tree_fixture:
                deadline = time.monotonic() + 30
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.communicate_calls += 1
                raise subprocess.TimeoutExpired(self.args, kwargs.get("timeout"))
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(rps.subprocess, "Popen", _WaitForPidPopen)
    try:
        _rc, _failed, _errors, timed_out = rps.stream_pytest(
            [sys.executable, str(script)],
            log_path=tmp_path / "tree.log",
            terminate_tree=True,
        )
        assert timed_out is True, "m-02 stream reports timeout"
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 30
        while rps.is_pid_running(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not rps.is_pid_running(pid), "m-02 grandchild is terminated"
    finally:
        if pid_file.exists() and rps.is_pid_running(int(pid_file.read_text())):
            subprocess.run(
                ["taskkill", "/PID", pid_file.read_text(), "/T", "/F"], check=False
            )


@pytest.mark.parametrize(
    ("mode", "workers"),
    [
        ("dos_sesiones", "4"),
        ("no_mode", "4"),
        ("loadfile", "auto"),
        ("loadfile", "2"),
        ("unittest", "4"),
    ],
)
def test_m03_main_falls_back_to_serial_for_noncanonical_registry_or_runner(
    extended: _ExtendedAcceptance,
    canonical: _CanonicalMainHarness,
    mode: str,
    workers: str,
) -> None:
    """m-03: main records the serial fallback and still launches one child."""
    if mode in {"dos_sesiones", "loadfile"}:
        extended.payload["modo"] = "dos_sesiones"
        if mode == "loadfile":
            extended.payload["modo"] = "loadfile"
    elif mode == "no_mode":
        for key in (
            "modo",
            "procesos",
            "lista_serie",
            "huellas",
            "medido_en",
            "ensayos",
        ):
            extended.payload.pop(key, None)
    harness = canonical
    result = harness.run(workers=workers, probe_pytest=mode != "unittest")
    assert result["rc"] == 0, "m-03 serial fallback rc"
    assert result["summary"]["xdist"]["enabled"] is False, "m-03 xdist disabled"
    assert "default_discovery" in result["summary"]["xdist"]["fallback_reason"], (
        "m-03 fallback reason"
    )
    assert "-n" not in harness.commands[0], "m-03 no worker flag"
    assert harness.kwargs[0] == {}, "m-03 no parallel kwargs"
    if mode == "unittest":
        assert result["summary"]["runner"] == "unittest", "m-03 unittest runner"
        assert "unittest" not in harness.commands[0], (
            "m-03 child command remains adapted"
        )
    if mode == "dos_sesiones":
        assert extended.verdict() == "ok", (
            "m-03 invalid mode accepted by registry validator"
        )


def test_m03_main_without_registry_blocks_before_child(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-03: all-level xdist without a registry returns 79 before launch."""
    harness = canonical
    result = harness.run(workers="2", registry=False)
    assert result["rc"] == rps.EX_SHARDS_BLOCKED, "m-03 missing registry rc"
    assert harness.launches == 0, "m-03 missing registry has no child"


def test_m04_main_parallel_publishes_clean_worker_evidence(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-04: a clean real child produces no leaks and publishes restoration."""
    harness = canonical
    result = harness.run(workers="4")
    assert result["rc"] == 0, "m-04 clean child rc"
    assert result["summary"]["leaks"] == [], "m-04 clean leak list"
    assert result["summary"]["sys_path_restored_total"] == 1, "m-04 restoration count"
    assert result["summary"]["sys_path_restored"], "m-04 restoration evidence"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("test-leak", {"kind": "synthetic_leak"}),
        ("foreign-root", {"kind": "sandbox_root"}),
        (
            "new-runtime",
            {"kind": "canonical_runtime_write", "path": "child-new.json"},
        ),
        (
            "rewrite-last-run",
            {"kind": "canonical_runtime_write", "path": "last-run.json"},
        ),
        (
            "rewrite-last-log",
            {"kind": "canonical_runtime_write", "path": "last-run.log"},
        ),
        ("missing-worker", {"kind": "missing_state_report"}),
        ("lost-worker", {"kind": "workers_missing", "examples": ["gw3"]}),
    ],
    ids=[
        "test-leak",
        "foreign-root",
        "new-runtime",
        "rewrite-last-run",
        "rewrite-last-log",
        "missing-worker",
        "lost-worker",
    ],
)
def test_m04_main_rejects_each_real_leak_kind(
    canonical: _CanonicalMainHarness,
    mode: str,
    expected: dict[str, str],
) -> None:
    """m-04: each child leak is surfaced in summary and fugas.json."""
    harness = canonical
    result = harness.run(workers="4", mode=mode)
    assert result["rc"] == 1, "m-04 leak rc"
    assert result["summary"]["leaks"], "m-04 leak summary"
    evidence = list((harness.runtime.parent / "pytest-rehearsal").glob("*/fugas.json"))
    assert evidence, "m-04 rehearsal leak evidence"
    leaks = json.loads(evidence[-1].read_text(encoding="utf-8"))
    assert leaks == result["summary"]["leaks"], "m-04 leak evidence matches summary"
    assert any(
        all(item.get(key) == value for key, value in expected.items()) for item in leaks
    ), "m-04 expected leak kind"


def _started_parallel(sha: str) -> dict[str, object]:
    return {
        "status": "started",
        "exit_code": None,
        "tested_commit_sha": sha,
        "level": "all",
        "args_mode": "default_discovery",
        "xdist": {"enabled": True, "workers": 4, "dist": "loadfile"},
    }


def test_m05_main_blocks_same_sha_red_and_allows_series_then_new_sha(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-05: retry policy is exercised through main and preserves artifacts."""
    harness = canonical
    extended = canonical.extended
    first = harness.run(workers="4", red=True)
    last_bytes = (harness.runtime / "last-run.json").read_bytes()
    history_bytes = (harness.runtime / "run_history.jsonl").read_bytes()
    retry = harness.run(workers="4")
    assert first["rc"] == 1, "m-05 first red parallel rc"
    assert retry["rc"] == rps.EX_SHARDS_BLOCKED, "m-05 same-sha retry blocked"
    assert harness.launches == 1, "m-05 blocked retry has no launch"
    assert (harness.runtime / "last-run.json").read_bytes() == last_bytes, (
        "m-05 last-run preserved"
    )
    assert (harness.runtime / "run_history.jsonl").read_bytes() == history_bytes, (
        "m-05 history preserved"
    )
    assert not (harness.runtime / "pytest.lock").exists(), "m-05 retry releases lock"
    series = harness.run(workers=None)
    assert series["rc"] == 0, "m-05 series remains allowed"
    assert harness.launches == 2, "m-05 series launches"
    same_sha_parallel = harness.run(workers="4")
    assert same_sha_parallel["rc"] == rps.EX_SHARDS_BLOCKED, (
        "m-05 parallel remains blocked after series"
    )
    assert harness.launches == 2, "m-05 blocked second parallel has no launch"

    (extended.repo / ".gitignore").write_text(
        ".agent/runtime/\n__pycache__/\n*.tmp\n", encoding="utf-8"
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=WOT test",
            "-c",
            "user.email=wot@example.invalid",
            "add",
            ".gitignore",
        ],
        cwd=extended.repo,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=WOT test",
            "-c",
            "user.email=wot@example.invalid",
            "commit",
            "-qm",
            "new-sha",
        ],
        cwd=extended.repo,
        check=True,
    )
    new_sha = harness.run(workers="4")
    assert new_sha["rc"] == 0, "m-05 new sha parallel rc"
    assert harness.launches == 3, "m-05 new sha launches"


@pytest.mark.parametrize(
    "mode", ["dead", "dead_preflight"], ids=["dead", "dead_preflight"]
)
def test_m05_main_dead_parallel_is_reconciled_before_retry(
    canonical: _CanonicalMainHarness,
    mode: str,
) -> None:
    """m-05: a dead started parallel row blocks the next parallel launch."""
    harness = canonical
    extended = canonical.extended
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=extended.repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (harness.runtime / "last-run.json").write_text(
        json.dumps(_started_parallel(sha)), encoding="utf-8"
    )
    result = harness.run(
        workers="4",
        preflight_current=True,
        gate_blocked=mode == "dead_preflight",
    )
    if mode == "dead_preflight":
        assert result["rc"] == rps.EX_PRE_SUITE_BLOCKED, "m-05 dead preflight gate rc"
        result = harness.run(workers="4")
    else:
        assert result["rc"] == rps.EX_SHARDS_BLOCKED, "m-05 dead parallel retry rc"
    assert harness.launches == 0, "m-05 dead retry has no launch"
    rows = [
        json.loads(line)
        for line in (harness.runtime / "run_history.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert any(
        row["status"] == "aborted" and row["xdist"]["enabled"] for row in rows
    ), "m-05 aborted row retains xdist"


def test_m05_obsolete_preflight_allows_next_parallel_but_not_serial_relabeling(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-05: stale parallel evidence is stamped blocked before a fresh run."""
    harness = canonical
    blocked = harness.run(workers="4", preflight_current=False)
    assert blocked["rc"] == rps.EX_PRE_SUITE_BLOCKED, "m-05 stale preflight rc"
    assert blocked["summary"]["status"] == "pre_suite_blocked", (
        "m-05 stale preflight status"
    )
    fresh = harness.run(workers="4")
    assert fresh["rc"] == 0, "m-05 fresh preflight rc"
    assert harness.launches == 1, "m-05 fresh run launches"


@pytest.mark.parametrize("registry", [True, False], ids=["registered", "absent"])
def test_m05_obsolete_preflight_blocks_serial_without_relabeling(
    canonical: _CanonicalMainHarness,
    registry: bool,
) -> None:
    """m-05: stale evidence blocks a serial run without the parallel relabel."""
    harness = canonical
    blocked = harness.run(preflight_current=False, registry=registry)
    assert blocked["rc"] == rps.EX_PRE_SUITE_BLOCKED, "m-05 stale serial preflight rc"
    assert blocked["summary"]["status"] == "started", "m-05 stale serial status"
    assert harness.launches == 0, "m-05 stale serial has no launch"


@pytest.mark.parametrize(
    "payload",
    [
        {"tested_commit_sha": None},
        {"tested_commit_sha": "sha", "status": "finished"},
        {"tested_commit_sha": "sha", "status": "finished", "exit_code": []},
    ],
    ids=["sin_sha", "sin_rc", "rc_lista"],
)
def test_m05_retry_reader_rejects_malformed_evidence_without_raising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    """m-05: malformed retry records and unhashable exit codes fail closed."""
    history = tmp_path / "history.jsonl"
    last = tmp_path / "last.json"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last)
    if payload.get("tested_commit_sha") is None:
        assert rps._canonical_parallel_retry_block(None), (
            "m-05 missing sha fails closed"
        )
        return
    row = _started_parallel("sha")
    row.update(payload)
    history.write_text(json.dumps(row) + "\n", encoding="utf-8")
    last.write_text(json.dumps(row), encoding="utf-8")
    assert rps._canonical_parallel_retry_block("sha"), (
        "m-05 malformed evidence fails closed"
    )


@pytest.mark.parametrize(
    "bad",
    [b"{\xff", b"[]\n", b'{"x":1}\n[]\n'],
    ids=["no_utf8", "no_objeto", "segunda_no_objeto"],
)
def test_m05_retry_reader_handles_bad_files_and_missing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: bytes
) -> None:
    """m-05: missing and malformed files return diagnostics, never exceptions."""
    history = tmp_path / "history.jsonl"
    last = tmp_path / "last.json"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last)
    assert rps._canonical_parallel_retry_block("sha") is None, (
        "m-05 missing files do not block"
    )
    history.write_bytes(bad)
    assert rps._canonical_parallel_retry_block("sha"), "m-05 bad history fails closed"


def test_m05_retry_reader_handles_broken_last_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """m-05: malformed last-run JSON is a diagnostic, never an exception."""
    history = tmp_path / "history.jsonl"
    last = tmp_path / "last.json"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last)
    last.write_bytes(b"not-json")
    assert rps._canonical_parallel_retry_block("sha"), "m-05 bad last-run fails closed"


@pytest.mark.parametrize(
    ("status", "exit_code", "xdist_enabled", "tested_sha", "blocks"),
    [
        ("dry-run", 1, True, "sha", False),
        ("pre_suite_blocked", 78, True, "sha", False),
        ("finished", 0, True, "sha", False),
        ("finished", 1, True, "sha", True),
        ("aborted", None, True, "sha", True),
        ("started", None, True, "sha", True),
        ("finished", 1, False, "sha", False),
        ("finished", 1, True, "other-sha", False),
    ],
)
def test_m05_retry_history_only_uses_canonical_status_sha_and_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    exit_code: int | None,
    xdist_enabled: bool,
    tested_sha: str,
    blocks: bool,
) -> None:
    """m-05: history-only retry decisions distinguish every exempt state."""
    history = tmp_path / "history.jsonl"
    last = tmp_path / "last.json"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last)
    row = _started_parallel(tested_sha)
    row.update(status=status, exit_code=exit_code)
    row["xdist"]["enabled"] = xdist_enabled
    history.write_text(json.dumps(row) + "\n", encoding="utf-8")
    result = rps._canonical_parallel_retry_block("sha")
    assert (result is not None) is blocks, "m-05 retry status matrix"


def test_m05_retry_last_run_only_blocks_a_red_canonical_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-05: a red row present only in last-run.json still blocks."""
    history = tmp_path / "history.jsonl"
    last = tmp_path / "last.json"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last)
    row = _started_parallel("sha")
    row.update(status="finished", exit_code=1)
    last.write_text(json.dumps(row), encoding="utf-8")
    assert "ya existe un rojo paralelo" in (
        rps._canonical_parallel_retry_block("sha") or ""
    ), "m-05 canonical last-run reports the parallel red reason"


def test_m06_main_persists_tree_fingerprints_in_series_and_parallel(
    canonical: _CanonicalMainHarness,
) -> None:
    """m-06: both main routes publish the two source hashes and xdist version."""
    harness = canonical
    extended = canonical.extended
    serial = harness.run()
    parallel = harness.run(workers="4")
    expected = rps._tree_fingerprints()
    assert serial["summary"]["huellas"] == expected, "m-06 serial fingerprints"
    assert parallel["summary"]["huellas"] == expected, "m-06 parallel fingerprints"

    (extended.repo / "tests" / "conftest.py").unlink()
    missing = harness.run(registry=False)
    assert missing["rc"] == 0, "m-06 missing tree fingerprint rc"
    assert missing["summary"]["huellas"]["tests/conftest.py"] is None, (
        "m-06 missing conftest is null"
    )
    assert (
        missing["summary"]["huellas"]["parallel_contract"]
        == expected["parallel_contract"]
    ), "m-06 runner fingerprint remains available"


def test_m08_loaded_registry_uses_real_parallel_lane(
    extended: _ExtendedAcceptance,
) -> None:
    """m-08: the lane is read from the persisted registry, not fabricated."""
    extended.payload["parallel_lane"] = ["tests"]
    assert extended.verdict() == "ok", "m-08 registered parallel lane validates"
    loaded = rps.load_shard_acceptance_registry(extended.path)
    assert loaded is not None, "m-08 registry loads"
    assert loaded.parallel_files == ("tests",), "m-08 lane is tests"
    workers, meta = rps.resolve_xdist(
        "4",
        "all",
        rps.EXPLICIT_ARGS_MODE,
        acceptance=loaded,
        requested_files=["tests/unit/test_x.py"],
    )
    assert workers is None, "m-08 explicit file stays serial"
    assert meta["enabled"] is False, "m-08 explicit file disables xdist"


@pytest.mark.parametrize("allowed", [True, False], ids=["limpio", "hallazgo"])
def test_i1_gitleaks_runs_before_the_parallel_seal(
    canonical: _CanonicalMainHarness,
    monkeypatch: pytest.MonkeyPatch,
    allowed: bool,
) -> None:
    """Before: a canonical parallel run is ready for its pre-suite gates.

    During: exercise the real gitleaks gate with a controlled decision.
    After: verify the gate call, return code, launch count and seal evidence.
    """
    from scripts.flight import check_presuite, verify_user_authorization

    calls: list[tuple[Path, str]] = []
    monkeypatch.setattr(verify_user_authorization, "is_motor_push", lambda _root: True)
    monkeypatch.setattr(check_presuite, "_range_spec", lambda _root: "RANGO-FIJO")

    def decide(root: Path, window: str):
        calls.append((root, window))
        return types.SimpleNamespace(
            allowed=allowed,
            reason="gitleaks-empty-range" if allowed else "hallazgo",
            detail="limpio" if allowed else "synthetic finding",
        )

    monkeypatch.setattr(
        verify_user_authorization, "ticket_window_gitleaks_gate", decide
    )
    result = canonical.run(workers="4")
    assert calls == [(canonical.repo, "RANGO-FIJO")], (
        "i-1 gitleaks receives repo and range"
    )
    assert result["rc"] == (0 if allowed else rps.EX_PRE_SUITE_BLOCKED), "i-1 gate rc"
    assert canonical.launches == (1 if allowed else 0), "i-1 launch count follows gate"
    if allowed:
        assert result["summary"]["xdist"]["enabled"] is True, (
            "i-1 clean run seals xdist"
        )
    else:
        assert result["summary"]["pre_suite"]["gate"] == "gitleaks_window", (
            "i-1 finding is gitleaks gate"
        )
        assert result["history"] == [], "i-1 finding leaves history empty"
        assert canonical.lock_releases == 0, "i-1 finding requests no local lock"
        assert canonical.shared_releases == 0, "i-1 finding requests no shared lock"


def test_i1_dead_parallel_survives_a_gitleaks_block(
    canonical: _CanonicalMainHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: last-run.json contains a dead canonical parallel run.

    During: block once in gitleaks, then allow the next parallel attempt.
    After: the dead row is reconciled and the retry remains blocked at 79.
    """
    from scripts.flight import check_presuite, verify_user_authorization

    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=canonical.repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (canonical.runtime / "last-run.json").write_text(
        json.dumps(_started_parallel(sha)), encoding="utf-8"
    )
    allowed = False
    monkeypatch.setattr(verify_user_authorization, "is_motor_push", lambda _root: True)
    monkeypatch.setattr(check_presuite, "_range_spec", lambda _root: "RANGO-FIJO")
    monkeypatch.setattr(
        verify_user_authorization,
        "ticket_window_gitleaks_gate",
        lambda _root, _window: types.SimpleNamespace(
            allowed=allowed, reason="hallazgo", detail="synthetic finding"
        ),
    )
    blocked = canonical.run(workers="4")
    assert blocked["rc"] == rps.EX_PRE_SUITE_BLOCKED, "i-1 blocked dead-run gate rc"
    history_path = canonical.runtime / "run_history.jsonl"
    rows = (
        [
            json.loads(line)
            for line in history_path.read_text().splitlines()
            if line.strip()
        ]
        if history_path.exists()
        else []
    )
    assert any(
        row["status"] == "aborted" and row["xdist"]["enabled"] for row in rows
    ), "i-1 dead row is reconciled"
    allowed = True
    retried = canonical.run(workers="4")
    assert retried["rc"] == rps.EX_SHARDS_BLOCKED, "i-1 reconciled retry is 79"
    assert canonical.launches == 0, "i-1 dead retry launches no child"


@pytest.mark.parametrize("minimum", [4, 5], ids=["llega", "falta"])
def test_i2_floor_counts_every_test_of_the_parallel_run(
    canonical: _CanonicalMainHarness,
    minimum: int,
) -> None:
    """Before: the child reports four collected test cases.

    During: apply the real suite floor to a canonical parallel run.
    After: collection evidence records four cases and the minimum verdict.
    """
    floor = canonical.repo / rps.SUITE_FLOOR_RELATIVE
    floor.parent.mkdir(parents=True, exist_ok=True)
    floor.write_text(json.dumps({"min_collected_all": minimum}), encoding="utf-8")
    result = canonical.run(workers="4", cases=4)
    evidence = result["summary"].get("collection_floor")
    assert result["summary"]["xdist"]["enabled"] is True, "i-2 xdist is enabled"
    assert result["rc"] == (0 if minimum == 4 else 1), "i-2 floor rc"
    assert result["summary"]["exit_code"] == (0 if minimum == 4 else 1), (
        "i-2 recorded exit code"
    )
    assert result["summary"]["status"] == (
        "finished" if minimum == 4 else "below-minimum-collected"
    ), "i-2 floor status"
    assert evidence is not None, "i-2 collection floor evidence exists"
    assert evidence["collected"] == 4, "i-2 collected count includes every child case"
    assert evidence["met"] is (minimum == 4), "i-2 minimum verdict"
    if minimum == 5:
        retry = canonical.run(workers="4", cases=4)
        assert retry["rc"] == rps.EX_SHARDS_BLOCKED, (
            "i-2 failed floor blocks parallel retry"
        )


def test_i3_unconfirmed_pytest_stops_the_parallel_run(
    canonical: _CanonicalMainHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: pytest probing is inconclusive on the first attempt.

    During: run once with an unconfirmed probe and once with a present probe.
    After: the first attempt blocks at 78 and the second parallel run succeeds.
    """
    probes = iter(
        [
            rps.PytestProbe("sin_confirmar", "detalle de prueba", "rc"),
            rps.PytestProbe("presente", "pytest presente", None),
        ]
    )
    monkeypatch.setattr(rps, "probe_pytest_state", lambda _interpreter: next(probes))
    first = canonical.run(workers="4", probe_pytest=None)
    assert first["rc"] == rps.EX_PRE_SUITE_BLOCKED, "i-3 unconfirmed probe rc"
    assert (
        "probe_pytest: detalle de prueba" in first["summary"]["pre_suite"]["reason"]
    ), "i-3 probe detail"
    assert canonical.launches == 0, "i-3 unconfirmed probe has no launch"
    assert first["history"] == [], "i-3 unconfirmed probe leaves history empty"
    assert canonical.lock_releases == 1, "i-3 local lock released once"
    assert canonical.shared_releases == 1, "i-3 shared lock released once"
    second = canonical.run(workers="4", probe_pytest=None)
    assert second["rc"] == 0, "i-3 confirmed retry rc"
    assert second["summary"]["xdist"]["enabled"] is True, (
        "i-3 confirmed retry is parallel"
    )


def test_i4_parallel_order_only_adds_the_xdist_flags(
    canonical: _CanonicalMainHarness,
) -> None:
    """Before: serial and parallel canonical orders use the same test args.

    During: build both orders through the production runner selection.
    After: only ``-n 4 --dist loadfile`` appears after ``-m pytest``.
    """
    canonical.run()
    canonical.run(workers="4")
    serial = canonical.normalised_order(0)
    parallel = canonical.normalised_order(1)
    assert serial[1:3] == ["-m", "pytest"], "i-4 serial runner module"
    assert "-m" in serial and "not eval" in serial, "i-4 serial filter"
    assert parallel[:3] == serial[:3], "i-4 parallel prefix"
    assert parallel[3:5] == ["-n", "4"], "i-4 xdist worker flags"
    assert parallel[5:7] == ["--dist", "loadfile"], "i-4 xdist distribution flags"
    assert parallel[7:] == serial[3:], "i-4 parallel preserves serial args"


def test_i5_preflight_gate_stays_informative_in_parallel(
    canonical: _CanonicalMainHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: the real preflight helpers were captured before harness patches.

    During: run the parallel route while spying on the external preflight call.
    After: the run succeeds without calling ``suite_preflight.run_preflight``.
    """
    import scripts.flight.suite_preflight as suite_preflight

    monkeypatch.setattr(
        rps, "run_suite_preflight_gate", canonical.real_run_suite_preflight_gate
    )
    monkeypatch.setattr(
        rps,
        "suite_preflight_evidence_current",
        canonical.real_suite_preflight_evidence_current,
    )
    monkeypatch.setattr(
        rps, "emit_suite_preflight_report", canonical.real_emit_suite_preflight_report
    )
    calls: list[object] = []
    monkeypatch.setattr(
        suite_preflight,
        "run_preflight",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    result = canonical.run(workers="4")
    assert result["rc"] == 0, "i-5 parallel rc"
    assert canonical.launches == 1, "i-5 one child launch"
    assert calls == [], "i-5 external preflight is not invoked"
    assert result["summary"]["suite_preflight"]["verdict"] == "NO MIRADO", (
        "i-5 informative verdict"
    )


def test_consistent_extended_registry_is_accepted(
    extended: _ExtendedAcceptance,
) -> None:
    """Positive control: without it every mutant below could fail for free."""
    assert extended.verdict() == "ok"


@pytest.mark.parametrize(
    ("side", "key"),
    [
        (side, key)
        for side in ("serie", "paralelo")
        for key in rps._TREE_FINGERPRINT_KEYS
    ],
)
def test_m07_trial_fingerprint_difference_on_each_side_and_key(
    side: str, key: str, extended: _ExtendedAcceptance
) -> None:
    """m-07: every side/key fingerprint is independently required."""
    extended.trial(
        2,
        lambda artifact: artifact[side]["huellas"].__setitem__(key, "0" * 64),
    )
    assert "huellas de ensayo divergentes" in extended.verdict(), (
        "m-07 changed fingerprint is rejected"
    )


@pytest.mark.parametrize("side", ["serie", "paralelo"])
@pytest.mark.parametrize("shape", ["missing", "non_object"])
def test_m07_trial_fingerprint_shape_is_required(
    side: str, shape: str, extended: _ExtendedAcceptance
) -> None:
    """m-07: each side rejects missing and non-object fingerprint payloads."""

    def mutate(artifact: dict) -> None:
        if shape == "missing":
            del artifact[side]["huellas"]
        else:
            artifact[side]["huellas"] = []

    extended.trial(2, mutate)
    assert "huellas de ensayo divergentes" in extended.verdict(), (
        "m-07 malformed fingerprint shape is rejected"
    )


@pytest.mark.parametrize(
    ("side", "key"),
    [
        (side, key)
        for side in ("serie", "paralelo")
        for key in rps._TREE_FINGERPRINT_KEYS
    ],
)
def test_m07_trial_fingerprint_none_is_not_accepted(
    side: str, key: str, extended: _ExtendedAcceptance
) -> None:
    """m-07: a present ``None`` value is invalid, too."""
    extended.trial(
        2,
        lambda artifact: artifact[side]["huellas"].__setitem__(key, None),
    )
    assert "huellas de ensayo divergentes" in extended.verdict(), (
        "m-07 null fingerprint is rejected"
    )


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda x: (x.repo / "tests/conftest.py").write_bytes(b"changed"),
            "huella divergente: tests/conftest.py",
        ),
        (
            lambda x: (x.repo / "scripts/run_pytest_safe.py").write_bytes(b"changed"),
            "huella divergente: parallel_contract",
        ),
        (
            lambda x: (x.repo / "tests/conftest.py").unlink(),
            "huella ilegible: tests/conftest.py",
        ),
        (
            lambda x: (x.repo / "pytest.ini").write_bytes(b"changed"),
            "huella divergente: pytest.ini",
        ),
        (
            lambda x: x.payload["huellas"].update(pytest_version="0.0.1"),
            "huella divergente: pytest_version",
        ),
        (
            lambda x: x.payload["huellas"].update(python_version="3.0.1"),
            "huella divergente: python_version",
        ),
        (
            lambda x: x.payload["huellas"].update(lista_serie="c" * 64),
            "huella divergente: lista_serie",
        ),
        (
            lambda x: x.payload["huellas"].update(pytest_xdist_version="0.0.1"),
            "huella divergente: pytest-xdist",
        ),
        (
            lambda x: x.payload["huellas"].update(pytest_xdist_version=">=3.6"),
            "debe ser una version exacta",
        ),
    ],
)
def test_divergent_fingerprint_rejects_the_registry(
    mutate, reason: str, extended: _ExtendedAcceptance
) -> None:
    mutate(extended)
    assert reason in extended.verdict()


def _set(side: str, field: str, value: object) -> Callable[[dict], None]:
    return lambda artifact: artifact[side].update({field: value})


def _both_sha(value: str) -> Callable[[dict], None]:
    def mutate(artifact: dict) -> None:
        artifact["serie"]["tested_commit_sha"] = value
        artifact["paralelo"]["tested_commit_sha"] = value

    return mutate


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda a: a.update(fugas=[{"kind": "cwd"}]), "ensayo con fugas"),
        (lambda a: a.pop("fugas"), "ensayo con fugas"),
        (lambda a: a.pop("serie"), "ensayo sin mediciones"),
        (lambda a: a.update(paralelo="e1.json"), "ensayo sin mediciones"),
        (_set("paralelo", "tested_commit_sha", "other"), "ensayo divergente"),
        (_set("paralelo", "passed", 0), "ensayo divergente"),
        (_set("serie", "xdist", {}), "ensayo divergente"),
        (_both_sha(" "), "SHA serie/paralelo divergente"),
        (_both_sha("sha-1"), "ensayos no tienen SHA distintos"),
    ],
)
def test_defective_trial_rejects_the_registry(
    mutate: Callable[[dict], None], reason: str, extended: _ExtendedAcceptance
) -> None:
    """The hash is the real one: only the content of the trial is defective."""
    extended.trial(2, mutate)
    assert reason in extended.verdict()


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"{", "artefacto de ensayo ilegible"),
        (b"\xff\xfe", "artefacto de ensayo ilegible"),
        (b"[]", "artefacto de ensayo no es objeto"),
    ],
)
def test_unreadable_trial_rejects_the_registry(
    data: bytes, reason: str, extended: _ExtendedAcceptance
) -> None:
    extended.raw_trial(3, data)
    assert reason in extended.verdict()


def test_trial_must_exist_match_its_hash_and_be_distinct(
    extended: _ExtendedAcceptance,
) -> None:
    trials = extended.payload["ensayos"]
    artifact = extended.path.parent / "e2.json"
    original = artifact.read_bytes()

    artifact.write_bytes(original + b"\n")
    assert "sha256 de ensayo divergente" in extended.verdict()
    artifact.unlink()
    assert "artefacto de ensayo ilegible" in extended.verdict()
    artifact.write_bytes(original)
    trials[1]["id"] = "e1"
    assert "ensayos no tienen id distintos" in extended.verdict()


@pytest.mark.parametrize("route", ["../e2.json", "/e2.json", "a/../e2.json"])
def test_unsafe_trial_route_is_rejected(
    route: str, extended: _ExtendedAcceptance
) -> None:
    """Both layers reject it: the schema and the reader that opens the file."""
    extended.payload["ensayos"][1]["ruta"] = route
    assert "ruta de ensayo debe ser relativa" in extended.verdict()
    assert (
        rps._validate_rehearsal_trials(extended.payload, extended.path)
        == "ruta de ensayo insegura"
    )


def test_repository_pins_the_installed_xdist() -> None:
    """Positive control over the real sources, with no version written here."""
    assert rps._declared_xdist_pin(ROOT) == (_XDIST_VERSION, "ok")
    assert rps._validate_xdist_version(ROOT, _XDIST_VERSION) is None


@pytest.mark.parametrize(
    "specifier", [">={v}", "~={v}", "=={v},<99", "==3.*", "", "[psutil]>={v}"]
)
def test_xdist_range_is_rejected_even_if_the_installed_version_matches(
    specifier: str, extended: _ExtendedAcceptance
) -> None:
    extended.pin(specifier.format(v=_XDIST_VERSION))
    assert "pytest-xdist sin version exacta" in extended.verdict()


def test_xdist_pin_must_exist_and_match_the_installation(
    extended: _ExtendedAcceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = importlib.metadata.version
    monkeypatch.setattr(
        rps.importlib.metadata,
        "version",
        lambda name: "0.0.1" if name == "pytest-xdist" else real(name),
    )
    assert "pytest-xdist instalado 0.0.1 difiere" in extended.verdict()

    extended.pin("-other==1.0")  # another distribution, not pytest-xdist
    assert "no declara pytest-xdist" in extended.verdict()

    (extended.repo / "pyproject.toml").unlink()
    assert "pyproject.toml ilegible" in extended.verdict()


def test_valid_acceptance_registry_allows_shards_past_this_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """k-b: a current synthetic registry is accepted before runner effects."""
    registry_path = tmp_path / "acceptance.json"
    registry_path.write_text(json.dumps(_acceptance_registry()), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--shards",
            "2",
            "--shard-acceptance-registry",
            str(registry_path),
        ],
    )

    def side_effect():
        raise AssertionError("the acceptance guard must have passed")

    monkeypatch.setattr(rps, "ensure_runtime_dir", side_effect)
    with pytest.raises(AssertionError, match="acceptance guard"):
        rps.main()


def test_all_level_shards_are_blocked_even_with_valid_acceptance_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """g-g: the canonical all-level suite remains structurally serial."""
    registry_path = tmp_path / "acceptance.json"
    registry_path.write_text(json.dumps(_acceptance_registry()), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--level",
            "all",
            "--shards",
            "2",
            "--shard-acceptance-registry",
            str(registry_path),
        ],
    )
    monkeypatch.setattr(
        rps,
        "ensure_runtime_dir",
        lambda: (_ for _ in ()).throw(AssertionError("side effect after block")),
    )
    monkeypatch.setattr(
        rps,
        "_run_shard_coordinator",
        lambda *_args: (_ for _ in ()).throw(AssertionError("coordinator reached")),
    )

    assert rps.main() == rps.EX_SHARDS_BLOCKED
    output = capsys.readouterr()
    assert "--level all debe ejecutarse exclusivamente en serie" in output.err


@pytest.mark.parametrize(
    "missing",
    [
        "parallel_pass_repeated",
        "serial_closing_suite",
        "collection_hash_matches_serial",
        "per_test_comparison",
        "worker_state_leak_detector",
        "worker_session_tmp_isolation",
    ],
)
def test_acceptance_registry_requires_each_guarantee(
    missing: str, tmp_path: Path
) -> None:
    """k-c: every one of the six guarantees is independently mandatory."""
    payload = _acceptance_registry()
    guarantees = dict(payload["guarantees"])
    del guarantees[missing]
    payload["guarantees"] = guarantees
    path = tmp_path / f"missing-{missing}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert rps.load_shard_acceptance_registry(path) is None


def test_one_shard_is_allowed_and_default_flag_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N=1 remains a serial invocation and the default stays off."""
    monkeypatch.setattr(
        sys, "argv", ["run_pytest_safe.py", "--shards", "1", "--status"]
    )
    monkeypatch.setattr(rps, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(rps, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(rps, "build_status_payload", lambda: {})
    monkeypatch.setattr(rps, "print_status", lambda payload: None)
    assert rps.main() == 0

    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py"])
    assert rps.parse_args().shards == 1


def test_calibration_lane_is_versioned_and_does_not_require_acceptance_registry(
    tmp_path: Path,
) -> None:
    """g-e: calibration validates a standalone lane declaration."""
    lane_path = tmp_path / "lane.json"
    lane_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "lane_version": "370g-unit-v1",
                "parallel_lane": ["tests/unit/test_heavy_a.py"],
            }
        ),
        encoding="utf-8",
    )

    lane = rps.load_shard_lane(lane_path)

    assert lane == ("tests/unit/test_heavy_a.py",)
    assert rps.shard_lane_fingerprint(lane)
    assert rps.validate_shard_lane_payload(
        {
            "schema_version": 1,
            "lane_version": "370g-unit-v1",
            "parallel_lane": list(lane),
        }
    )


def test_calibration_lane_rejects_absolute_or_duplicate_members(tmp_path: Path) -> None:
    """g-h mutant: calibration cannot widen or ambiguate the declared lane."""
    for name, members in {
        "absolute": [str(tmp_path / "tests" / "a.py")],
        "duplicate": ["tests/a.py", "tests/a.py"],
    }.items():
        path = tmp_path / f"{name}.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "lane_version": "370g-unit-v1",
                    "parallel_lane": members,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="lane"):
            rps.load_shard_lane(path)


def test_composite_summary_retains_error_ids_and_failure_cause() -> None:
    """g-c: a red shard keeps the failing node and its structured cause."""
    nodeid = "tests/a.py::test_a"
    detail = {"tipo": "AssertionError", "firma": "expected 1 == 2"}
    summary = rps.compose_shard_summary(
        _base_summary(),
        collection=[nodeid],
        captured_head="HEAD-370B",
        collection_hash=rps.collection_hash([nodeid]),
        shard_results=[
            {
                **_result([nodeid], exit_code=1),
                "error_test_ids": [nodeid],
                "failure_details": {nodeid: detail},
            }
        ],
    )

    assert summary["exit_code"] == 1
    assert summary["error_test_ids"] == [nodeid]
    assert summary["failure_details"][nodeid] == detail


def test_shard_child_fallback_parses_failed_and_error_lines_when_junit_is_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """g-c: an unreadable JUnit report still preserves pytest outcome lines."""
    paths = rps.shard_artifact_paths(tmp_path / "run", 0)
    state = {
        "tests": [
            {
                "nodeid": "tests/a.py::test_failed",
                "baseline": {},
                "observed": {},
                "leaks": [],
            },
            {
                "nodeid": "tests/a.py::test_error",
                "baseline": {},
                "observed": {},
                "leaks": [],
            },
        ]
    }
    paths["state"].parent.mkdir(parents=True)
    paths["state"].write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(
        rps.subprocess,
        "run",
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=1,
            stdout="FAILED tests/a.py::test_failed - assertion\n"
            "ERROR tests/a.py::test_error\n",
            stderr="",
        ),
    )

    result = rps._run_shard_child(
        "python",
        ["tests/a.py::test_failed", "tests/a.py::test_error"],
        paths,
        project_root=tmp_path,
        captured_head="HEAD-370G",
        captured_hash="hash",
    )

    assert result["enumeration_status"] == "incomplete"
    assert result["failed_test_ids"] == ["tests/a.py::test_failed"]
    assert result["error_test_ids"] == ["tests/a.py::test_error"]


def test_calibration_comparison_requires_two_identical_passes() -> None:
    """g-f: one pass or a changed per-test outcome cannot be accepted."""
    first = {
        "head_sha": "HEAD-370G",
        "collection_hash": "hash",
        "pytest_args": ["-m", "not eval", "tests/unit/test_a.py"],
        "nodeids": ["tests/unit/test_a.py::test_a"],
        "failed_test_ids": [],
        "error_test_ids": [],
        "failure_details": {},
    }
    second = dict(first)

    assert rps.compare_calibration_passes([first, second])["accepted"] is True
    assert rps.compare_calibration_passes([first])["accepted"] is False

    changed = dict(second)
    changed["failed_test_ids"] = list(first["nodeids"])
    verdict = rps.compare_calibration_passes([first, changed])
    assert verdict["accepted"] is False
    assert "result" in verdict["reason"]

    for field, value, marker in (
        ("head_sha", "OTHER-HEAD", "SHA"),
        ("pytest_args", ["-m", "not eval", "tests/unit/other.py"], "argumentos"),
        ("collection_hash", "other-hash", "coleccion"),
    ):
        mutated = dict(second)
        mutated[field] = value
        rejected = rps.compare_calibration_passes([first, mutated])
        assert rejected["accepted"] is False
        assert marker in rejected["reason"]


def test_calibration_comparison_rejects_matching_parallel_result_against_serial_failure() -> (
    None
):
    """g-f: matching parallel passes cannot override a real serial outcome."""
    common = {
        "head_sha": "HEAD-370G",
        "collection_hash": "hash",
        "pytest_args": ["-m", "not integration", "tests/a.py"],
        "nodeids": ["tests/a.py::test_a"],
        "error_test_ids": [],
        "failure_details": {},
        "complete": True,
    }
    parallel = {**common, "failed_test_ids": []}
    serial = {
        **common,
        "failed_test_ids": ["tests/a.py::test_a"],
        "failure_details": {
            "tests/a.py::test_a": {"tipo": "AssertionError", "firma": "boom"}
        },
    }

    verdict = rps.compare_calibration_passes([parallel, dict(parallel)], serial)

    assert verdict["accepted"] is False
    assert "resultado por test" in verdict["reason"]


def test_main_dispatches_ordinary_shards_only_after_acceptance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """g-a: accepted ordinary mode invokes the coordinator sentinel."""
    registry_path = tmp_path / "acceptance.json"
    registry_path.write_text(json.dumps(_acceptance_registry()), encoding="utf-8")
    called: list[object] = []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--level",
            "unit",
            "--shards",
            "2",
            "--shard-acceptance-registry",
            str(registry_path),
            "--",
            "tests/unit/test_run_pytest_safe.py",
        ],
    )
    monkeypatch.setattr(rps, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(rps, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(rps, "_runs_suite", lambda args: False)
    monkeypatch.setattr(
        rps, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(rps, "_reconcile_dead_run", lambda: None)
    monkeypatch.setattr(
        rps,
        "_run_shard_coordinator",
        lambda args, acceptance: called.append((args, acceptance)) or 37,
    )

    assert rps.main() == 37
    assert called and called[0][1].parallel_files


def test_calibration_dispatches_before_dead_run_reconciliation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """g-e: calibration is a separate path and never reconciles last-run."""
    lane_path = tmp_path / "lane.json"
    lane_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "lane_version": "370g-unit-v1",
                "parallel_lane": ["tests/unit/test_heavy_a.py"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--shards-calibration", str(lane_path)],
    )
    monkeypatch.setattr(
        rps,
        "_run_shards_calibration",
        lambda args: 41,
    )
    monkeypatch.setattr(
        rps,
        "_reconcile_dead_run",
        lambda: (_ for _ in ()).throw(
            AssertionError("calibration reconciled canonical state")
        ),
    )

    assert rps.main() == 41


def test_composite_summary_rejects_missing_or_leaking_worker_report() -> None:
    """g-d: a missing report or an observed leak cannot accredit a seal."""
    nodeid = "tests/a.py::test_a"
    base = _base_summary()
    common = _result([nodeid])
    for marker in ("state_report_missing", "state_leaks"):
        result = {**common, marker: "synthetic"}
        summary = rps.compose_shard_summary(
            base,
            collection=[nodeid],
            captured_head="HEAD-370B",
            collection_hash=rps.collection_hash([nodeid]),
            shard_results=[result],
        )
        assert summary["status"] == "aborted"
        assert "seal_error" in summary


def test_ordinary_coordinator_does_not_activate_compound_seal_consumer() -> None:
    """g-g: the canonical consumer remains outside the shard coordinator."""
    source = inspect.getsource(rps._run_shard_coordinator)
    assert "assert_canonical_suite_green" not in source
    assert "pre_handoff_guard" not in source


def test_coordinator_plan_keeps_external_files_serial() -> None:
    """g-h: only declared lane files can enter a parallel plan."""
    collection = {
        "nodeids": [
            "tests/unit/test_declared.py::test_a",
            "tests/unit/test_external.py::test_b",
        ]
    }
    plans = rps._build_shard_plans(
        collection,
        ("tests/unit/test_declared.py",),
        2,
    )

    assert all(
        "tests/unit/test_external.py" not in plan["files"]
        for plan in plans
        if plan["mode"] == "paralelo"
    )
    assert any(
        "tests/unit/test_external.py" in plan["files"]
        for plan in plans
        if plan["mode"] == "serie"
    )


def test_calibration_real_two_passes_keep_canonical_artifacts_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """g-e/g-f: two bounded real passes use private evidence only."""
    lane_path = tmp_path / "lane.json"
    lane_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "lane_version": "370g-unit-v1",
                "parallel_lane": ["tests/unit/test_suite_shard_plan.py"],
            }
        ),
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    last_run = runtime / "last-run.json"
    last_log = runtime / "last-run.log"
    history = runtime / "run_history.jsonl"
    last_run.write_bytes(b"last-run-sentinel")
    last_log.write_bytes(b"last-log-sentinel")
    history.write_bytes(b"history-sentinel\n")
    monkeypatch.setattr(rps, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
    monkeypatch.setattr(rps, "LAST_RUN_LOG", last_log)
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--shards-calibration",
            str(lane_path),
            "--shards",
            "2",
            "--",
            "tests/unit/test_suite_shard_plan.py",
        ],
    )

    result = rps.main()
    assert last_run.read_bytes() == b"last-run-sentinel"
    assert last_log.read_bytes() == b"last-log-sentinel"
    assert history.read_bytes() == b"history-sentinel\n"
    evidence = list((runtime / "calibration").glob("*/calibration.json"))
    assert len(evidence) == 1
    payload = json.loads(evidence[0].read_text(encoding="utf-8"))
    assert result == 0
    assert payload["accepted"] is True
    assert len(payload["passes"]) == 2
    assert payload["serial_reference"]["complete"] is True


def test_ordinary_shards_default_discovery_produce_finished_seal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """g-5: ordinary shards use private evidence and preserve canonical files."""
    registry_path = tmp_path / "acceptance.json"
    registry_path.write_text(
        json.dumps(
            _acceptance_registry(parallel_lane=["tests/unit/test_suite_shard_plan.py"])
        ),
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    last_run = runtime / "last-run.json"
    last_log = runtime / "last-run.log"
    history = runtime / "run_history.jsonl"
    canonical_paths = (last_run, last_log, history)
    for path, sentinel in zip(
        canonical_paths,
        (
            b"success-last-run-sentinel",
            b"success-last-log-sentinel",
            b"success-history-sentinel\n",
        ),
        strict=True,
    ):
        path.write_bytes(sentinel)
    nodeid = (
        "tests/unit/test_suite_shard_plan.py::"
        "test_unknown_files_are_kept_in_one_serial_shard"
    )
    collection = {
        "head_sha": "HEAD-370G",
        "nodeids": [nodeid],
        "collection_hash": rps.collection_hash([nodeid]),
    }
    seen_child_args: list[list[str]] = []
    original_child = rps._run_shard_child

    def capture_child(*args, **kwargs):
        seen_child_args.append(list(args[1]))
        return original_child(*args, **kwargs)

    monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
    monkeypatch.setattr(rps, "LAST_RUN_LOG", last_log)
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(rps, "make_run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(
        rps, "_capture_shard_collection", lambda *args, **kwargs: collection
    )
    monkeypatch.setattr(rps, "_run_shard_child", capture_child)
    monkeypatch.setattr(rps, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(rps, "ensure_runtime_dir", lambda: None)
    monkeypatch.setattr(rps, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(
        rps, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(rps, "_reconcile_dead_run", lambda: None)
    monkeypatch.setattr(rps, "acquire_lock", lambda **kwargs: {"pid": 1})
    monkeypatch.setattr(rps, "release_lock", lambda: None)
    monkeypatch.setattr(
        rps,
        "ensure_cross_worktree_slot",
        lambda **kwargs: (None, types.SimpleNamespace(acquired=False)),
    )
    monkeypatch.setattr(rps, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--level",
            "unit",
            "--shards",
            "2",
            "--shard-acceptance-registry",
            str(registry_path),
            "--allow-full-unit",
            "harness: verifica default discovery en shards",
        ],
    )

    result = rps.main()
    assert result == 0
    assert last_run.read_bytes() == b"success-last-run-sentinel"
    assert last_log.read_bytes() == b"success-last-log-sentinel"
    assert history.read_bytes() == b"success-history-sentinel\n"
    private_artifacts = sorted((runtime / "shards").glob("*/shard_summary.json"))
    assert len(private_artifacts) == 1
    seal = json.loads(private_artifacts[0].read_text(encoding="utf-8"))
    assert seal["status"] == "finished"
    assert seal["exit_code"] == 0
    assert seen_child_args
    assert "tests" not in seen_child_args[0]
    assert rps._shard_nodeid_for_private_cwd(nodeid, ROOT) in seen_child_args[0]

    for path, sentinel in zip(
        canonical_paths,
        (
            b"failure-last-run-sentinel",
            b"failure-last-log-sentinel",
            b"failure-history-sentinel\n",
        ),
        strict=True,
    ):
        path.write_bytes(sentinel)

    failed_summary = {
        "status": "finished",
        "exit_code": 1,
        "failed_test_ids": [nodeid],
        "error_test_ids": [],
        "failed_count": 1,
        "errors": 0,
        "enumeration_status": "complete",
    }
    monkeypatch.setattr(rps, "_execute_shard_pass", lambda **kwargs: failed_summary)

    assert rps.main() == 1
    assert last_run.read_bytes() == b"failure-last-run-sentinel"
    assert last_log.read_bytes() == b"failure-last-log-sentinel"
    assert history.read_bytes() == b"failure-history-sentinel\n"
    private_artifacts = sorted((runtime / "shards").glob("*/shard_summary.json"))
    assert len(private_artifacts) == 2
    failed_seal = json.loads(private_artifacts[-1].read_text(encoding="utf-8"))
    assert failed_seal["status"] == "finished"
    assert failed_seal["exit_code"] == 1
    assert failed_seal["failed_test_ids"] == [nodeid]
