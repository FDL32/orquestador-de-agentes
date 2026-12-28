"""Acceptance tests for the guarded WOT-2026-370b runner integration."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.metadata
import inspect
import json
import subprocess
import sys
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
            "scripts/run_pytest_safe.py": "b" * 64,
            "lista_serie": "c" * 64,
            "pytest_xdist_version": "3.8.0",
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
        for name in ("tests/conftest.py", "scripts/run_pytest_safe.py"):
            (self.repo / name).parent.mkdir(parents=True)
            (self.repo / name).write_bytes(name.encode())
        self.pin(f"=={_XDIST_VERSION}")
        self.payload = _acceptance_registry(
            modo="loadfile",
            procesos=4,
            lista_serie=[],
            huellas={
                "tests/conftest.py": _sha256(b"tests/conftest.py"),
                "scripts/run_pytest_safe.py": _sha256(b"scripts/run_pytest_safe.py"),
                "lista_serie": _sha256(b"[]"),
                "pytest_xdist_version": _XDIST_VERSION,
            },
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
    return acceptance


def test_consistent_extended_registry_is_accepted(
    extended: _ExtendedAcceptance,
) -> None:
    """Positive control: without it every mutant below could fail for free."""
    assert extended.verdict() == "ok"


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda x: (x.repo / "tests/conftest.py").write_bytes(b"changed"),
            "huella divergente: tests/conftest.py",
        ),
        (
            lambda x: (x.repo / "scripts/run_pytest_safe.py").write_bytes(b"changed"),
            "huella divergente: scripts/run_pytest_safe.py",
        ),
        (
            lambda x: (x.repo / "tests/conftest.py").unlink(),
            "fichero huellado ilegible: tests/conftest.py",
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
    monkeypatch.setattr(rps.importlib.metadata, "version", lambda _name: "0.0.1")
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
