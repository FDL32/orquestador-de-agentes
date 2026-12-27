"""Main-path tests for WOT-2026-120c suite-floor behavior."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


RUNNER_PATH = Path(__file__).parents[2] / "scripts" / "run_pytest_safe.py"


def _load_runner(name: str = "run_pytest_safe_120c"):
    spec = importlib.util.spec_from_file_location(name, RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_floor(root: Path, value: object) -> None:
    config = root / ".agent" / "config"
    config.mkdir(parents=True, exist_ok=True)
    if isinstance(value, bytes):
        (config / "suite_floor.json").write_bytes(value)
    elif type(value) is int:
        (config / "suite_floor.json").write_text(
            json.dumps({"min_collected_all": value}), encoding="utf-8"
        )
    elif isinstance(value, str):
        (config / "suite_floor.json").write_text(value, encoding="utf-8")
    else:
        (config / "suite_floor.json").write_text(json.dumps(value), encoding="utf-8")


def _git_repo(root: Path) -> str:
    """Create a dated empty Git repository and return its HEAD."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
    }
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        cwd=root,
        check=True,
        env=env,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _write_plan(root: Path, authority: str = "repo_motor") -> None:
    plan = root / ".agent" / "collaboration" / "work_plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"# Work Plan\n\n## Metadata\n- **delivery_authority:** {authority}\n",
        encoding="utf-8",
    )


def _write_junit(
    run_dir: Path, nodeids: list[str], states: list[str] | None = None
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    states = states or ["passed"] * len(nodeids)
    cases = []
    for index, (nodeid, state) in enumerate(zip(nodeids, states, strict=True)):
        child = f"<{state}/>" if state in {"failure", "error", "skipped"} else ""
        cases.append(
            f'<testcase classname="{nodeid.rsplit("::", 1)[0]}" '
            f'name="{nodeid.rsplit("::", 1)[-1] or index}">{child}</testcase>'
        )
    (run_dir / "junit.xml").write_text(
        f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>",
        encoding="utf-8",
    )


def _prepare(
    module,
    monkeypatch,
    tmp_path: Path,
    *,
    motor: Path | None = None,
    active: Path | None = None,
    head: str = "sha120c",
) -> dict[str, object]:
    """Install only the permitted main-path seams for one isolated run."""
    motor = motor or tmp_path / "motor"
    active = active or tmp_path / "active"
    runtime = active / ".agent" / "runtime" / "pytest-safe"
    run_dir = tmp_path / "run"
    runtime.mkdir(parents=True, exist_ok=True)
    _write_plan(active)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(module, "_PROJECT_ROOT_BOOTSTRAP", motor)
    monkeypatch.setattr(module, "PROJECT_ROOT", active)
    monkeypatch.setattr(module, "_PROJECT_ROOT", active)
    monkeypatch.setattr(module, "_AGENT_DIR", active / ".agent")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(active))
    monkeypatch.setattr(module, "LAST_RUN_JSON", runtime / "last-run.json")
    monkeypatch.setattr(module, "LAST_RUN_LOG", runtime / "last-run.log")
    monkeypatch.setattr(module, "RUN_HISTORY_JSONL", runtime / "run_history.jsonl")
    monkeypatch.setattr(module, "make_run_dir", lambda: run_dir)
    monkeypatch.setattr(module, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(module, "_delivery_head_sha", lambda: head)
    monkeypatch.setattr(
        module, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(module, "_evaluate_role_gate", lambda root: (True, "test"))
    monkeypatch.setattr(
        module,
        "run_suite_preflight_gate",
        lambda: {"blocked": False, "verdict": "GREEN"},
    )
    monkeypatch.setattr(
        module, "suite_preflight_evidence_current", lambda report: (True, "")
    )
    monkeypatch.setattr(module, "emit_suite_preflight_report", lambda report=None: {})
    monkeypatch.setattr(module, "emit_suite_regression_report", lambda: {})
    monkeypatch.setattr(
        module,
        "_invariant_capture_state",
        lambda *a, **k: SimpleNamespace(head=head, status="", head_reflog_len=0),
    )
    monkeypatch.setattr(module, "_invariant_verify_unchanged", lambda *a, **k: None)
    monkeypatch.setattr(module, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(module, "check_canonical_state_leak", lambda snapshot: [])
    monkeypatch.setattr(module, "_collect_environment", lambda: {})
    monkeypatch.setattr(module, "_apply_sleep_preflight", lambda *a: None)
    monkeypatch.setattr(module, "_emit_env_preflight", lambda *a: None)
    monkeypatch.setattr(
        module,
        "_start_clock_gap_monitor",
        lambda level: SimpleNamespace(stop=lambda: None),
    )
    monkeypatch.setattr(module, "_read_cpu_counters", lambda: None)
    monkeypatch.setattr(module, "_probe_foreign_pytest", lambda: (0, None))
    monkeypatch.setattr(module, "_espera_disarm", lambda root: None)
    monkeypatch.setattr(
        module, "select_test_runner", lambda *a, **k: (["pytest"], "pytest")
    )
    monkeypatch.setattr(
        module,
        "ensure_cross_worktree_slot",
        lambda **kwargs: (
            None,
            SimpleNamespace(
                acquired=True,
                holder=None,
                relevo_holder=None,
                forced_relevo_override=None,
            ),
        ),
    )
    lock_calls: list[str] = []
    monkeypatch.setattr(
        module,
        "acquire_lock",
        lambda **kwargs: lock_calls.append("acquire") or {"pid": 0},
    )
    monkeypatch.setattr(module, "release_lock", lambda: None)
    monkeypatch.setattr(module, "release_cross_worktree_lock", lambda: None)
    return {
        "runtime": runtime,
        "run_dir": run_dir,
        "lock_calls": lock_calls,
        "stream_calls": [],
    }


def _run(
    module,
    monkeypatch,
    context,
    argv: list[str],
    *,
    rc: int = 0,
    nodeids: list[str] | None = None,
    states: list[str] | None = None,
    timed_out: bool = False,
    junit: str = "normal",
) -> tuple[int, dict | None, list[dict], int, int]:
    """Run the real main and return its seal, history and seam counters."""
    nodeids = nodeids or []
    run_dir = context["run_dir"]
    stream_calls = context["stream_calls"]

    def stream(command):
        stream_calls.append(command)
        if junit == "broken":
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "junit.xml").write_text("<broken", encoding="utf-8")
        elif junit != "missing":
            _write_junit(run_dir, nodeids, states)
        effective_states = states or ["passed"] * len(nodeids)
        counts = {
            "passed": effective_states.count("passed"),
            "failed": effective_states.count("failure"),
            "skipped": effective_states.count("skipped"),
            "error": effective_states.count("error"),
        }
        if not nodeids:
            summary = "1 passed in 1.00s"
        else:
            parts = [
                f"{counts[label]} {label}"
                for label in ("passed", "failed", "skipped", "error")
                if counts[label]
            ]
            summary = ", ".join(parts) + " in 1.00s"
        if rc == 1 and not any(counts.values()):
            summary = "1 failed in 1.00s"
        (context["runtime"] / "last-run.log").write_text(
            summary + "\n", encoding="utf-8"
        )
        return rc, [], [], timed_out

    monkeypatch.setattr(module, "stream_pytest", stream)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    result = module.main()
    last_run = context["runtime"] / "last-run.json"
    seal = (
        json.loads(last_run.read_text(encoding="utf-8")) if last_run.exists() else None
    )
    history_path = context["runtime"] / "run_history.jsonl"
    rows = (
        [
            json.loads(line)
            for line in history_path.read_text(encoding="utf-8").splitlines()
        ]
        if history_path.exists()
        else []
    )
    return result, seal, rows, len(stream_calls), len(context["lock_calls"])


def test_120c_s01_s02_short_run_is_red_in_seal_history_and_rc(
    tmp_path, monkeypatch, capsys
) -> None:
    """A short successful collection is red in all canonical evidence."""
    module = _load_runner()
    context = _prepare(module, monkeypatch, tmp_path)
    _write_floor(tmp_path / "motor", 5)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, rows, streams, locks = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert (rc, streams, locks) == (1, 1, 1)
    assert seal["status"] == "below-minimum-collected" and seal["exit_code"] == 1
    assert seal["collection_floor"] == {
        "declared": 5,
        "collected": 4,
        "source": ".agent/config/suite_floor.json",
        "met": False,
    }
    assert (
        len(rows) == 1
        and rows[0]["status"] == seal["status"]
        and rows[0]["exit_code"] == 1
    )
    error = capsys.readouterr().err
    assert "recogio 4 pruebas" in error
    assert "minimo declarado 5" in error
    assert f"Arbol medido: {tmp_path / 'active'}" in error
    assert f"arbol de entrega: {tmp_path / 'motor'}" in error
    assert "AGENT_PROJECT_ROOT" in error and "delivery_authority" in error


def test_120c_s03_exact_floor_stays_finished(tmp_path, monkeypatch) -> None:
    """The exact declared collection floor remains green."""
    module = _load_runner()
    context = _prepare(module, monkeypatch, tmp_path)
    _write_floor(tmp_path / "motor", 5)
    ids = [f"tests/test_x.py::test_{n}" for n in range(5)]
    rc, seal, rows, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 0 and seal["status"] == "finished"
    assert seal["collection_floor"]["collected"] == 5
    assert seal["collection_floor"]["met"]
    assert (
        len(rows) == 1 and rows[0]["status"] == "finished" and rows[0]["exit_code"] == 0
    )


def test_120c_s04_counts_every_outcome(tmp_path, monkeypatch) -> None:
    """Passed, failed, error and skipped cases all count toward collection."""
    module = _load_runner()
    context = _prepare(module, monkeypatch, tmp_path)
    _write_floor(tmp_path / "motor", 5)
    ids = [f"tests/test_x.py::test_{n}" for n in range(5)]
    rc, seal, _, _, _ = _run(
        module,
        monkeypatch,
        context,
        ["--level", "all"],
        rc=1,
        nodeids=ids,
        states=["passed", "passed", "failure", "error", "skipped"],
    )
    assert rc == 1 and seal["status"] == "finished"
    assert seal["collection_floor"]["collected"] == 5
    assert seal["collection_floor"]["met"] is True


def test_120c_s04_counts_distinct_node_ids(tmp_path, monkeypatch) -> None:
    """Duplicate JUnit node-ids count once."""
    module = _load_runner()
    context = _prepare(module, monkeypatch, tmp_path)
    _write_floor(tmp_path / "motor", 5)
    ids = ["tests/test_x.py::test_0"] * 2 + [
        f"tests/test_x.py::test_{n}" for n in range(1, 4)
    ]
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 1 and seal["status"] == "below-minimum-collected"
    assert seal["collection_floor"]["collected"] == 4
    assert seal["collection_floor"]["met"] is False


@pytest.mark.parametrize("junit", ["missing", "broken"], ids=["missing", "xml-broken"])
def test_120c_s05_unknown_collection_does_not_pass(
    tmp_path, monkeypatch, junit
) -> None:
    """Missing and malformed JUnit are unknown, not sufficient."""
    module = _load_runner(f"run_pytest_safe_120c_s05_{junit}")
    case = tmp_path / junit
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", 5)
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], junit=junit
    )
    assert rc == 1 and seal["status"] == "below-minimum-collected"
    assert seal["collection_floor"]["collected"] is None
    assert seal["collection_floor"]["met"] is False


@pytest.mark.parametrize("active_floor", [None, 1], ids=["active-absent", "active-one"])
def test_120c_s06_floor_comes_from_delivery_root(
    tmp_path, monkeypatch, active_floor
) -> None:
    """Repo-motor authority reads the motor, regardless of active root."""
    module = _load_runner(f"run_pytest_safe_120c_s06_{active_floor}")
    case = tmp_path / str(active_floor)
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", 5)
    if active_floor is not None:
        _write_floor(case / "active", active_floor)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 1 and seal["status"] == "below-minimum-collected"
    assert seal["collection_floor"]["declared"] == 5
    assert seal["collection_floor"]["collected"] == 4


def test_120c_s07_destination_without_floor_keeps_behavior(
    tmp_path, monkeypatch
) -> None:
    """Destination authority has no floor when its declaration is absent."""
    module = _load_runner()
    case = tmp_path / "destination-no-floor"
    context = _prepare(module, monkeypatch, case)
    _write_plan(case / "active", "repo_destino")
    _write_floor(case / "motor", 1000)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 0 and seal["status"] == "finished" and "collection_floor" not in seal


def test_120c_s07_destination_floor_rules(tmp_path, monkeypatch) -> None:
    """Destination authority uses its own declared floor."""
    module = _load_runner()
    case = tmp_path / "destination-floor"
    context = _prepare(module, monkeypatch, case)
    _write_plan(case / "active", "repo_destino")
    _write_floor(case / "motor", 1000)
    _write_floor(case / "active", 5)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 1 and seal["collection_floor"]["declared"] == 5


def test_120c_no_floor_anywhere_keeps_behavior(tmp_path, monkeypatch) -> None:
    """Without a declaration in either tree, no additive field is written."""
    module = _load_runner()
    context = _prepare(module, monkeypatch, tmp_path)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, _, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    assert rc == 0 and seal["status"] == "finished" and "collection_floor" not in seal


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("json-broken", "{"),
        ("list", []),
        ("missing-key", {"other": 1}),
        ("zero", {"min_collected_all": 0}),
        ("negative", {"min_collected_all": -1}),
        ("bool", {"min_collected_all": True}),
        ("float", {"min_collected_all": 5.0}),
        ("string", {"min_collected_all": "20"}),
        ("utf8", b"\xff"),
        ("folder", None),
    ],
    ids=[
        "json-broken",
        "list",
        "missing-key",
        "zero",
        "negative",
        "bool",
        "float",
        "string",
        "utf8",
        "folder",
    ],
)
def test_120c_s08_invalid_floor_never_launches_pytest(
    tmp_path, monkeypatch, label, value
) -> None:
    """Every invalid declaration blocks before stream and lock acquisition."""
    module = _load_runner(f"run_pytest_safe_120c_s08_{label}")
    case = tmp_path / label
    context = _prepare(module, monkeypatch, case)
    floor = case / "motor" / ".agent" / "config" / "suite_floor.json"
    if label == "folder":
        floor.mkdir(parents=True)
    else:
        _write_floor(case / "motor", value)
    rc, seal, rows, streams, locks = _run(
        module, monkeypatch, context, ["--level", "all"]
    )
    assert rc == 78 and seal["exit_code"] == 78
    assert streams == 0 and locks == 0 and rows == []
    assert not (context["runtime"] / "run_history.jsonl").exists()
    assert (
        seal["status"] == "pre_suite_blocked"
        and seal["pre_suite"]["reason"] == "suite_floor_invalid"
    )


@pytest.mark.parametrize(
    ("argv", "expected_status", "expected_streams"),
    [
        (["--level", "unit", "--allow-full-unit", "motivo"], "finished", 1),
        (["--level", "integration"], "finished", 1),
        (["--level", "all", "--", "tests/unit/test_x.py"], "finished", 1),
        (["--level", "all", "--dry-run"], "dry-run", 0),
    ],
    ids=["unit", "integration", "explicit-all", "dry-run"],
)
def test_120c_s09_floor_is_not_applied_outside_full_suite(
    tmp_path, monkeypatch, argv, expected_status, expected_streams
) -> None:
    """Unit, integration, explicit and dry-run invocations ignore the floor."""
    module = _load_runner(f"run_pytest_safe_120c_s09_{expected_status}")
    case = tmp_path / expected_status
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", "{")
    rc, seal, _, streams, _ = _run(
        module,
        monkeypatch,
        context,
        argv,
        nodeids=[f"tests/test_x.py::test_{n}" for n in range(4)],
    )
    assert rc == 0 and seal["status"] == expected_status
    assert streams == expected_streams and "collection_floor" not in seal


@pytest.mark.parametrize(
    "argv",
    [["--level", "all", "--status"], ["--level", "all", "--cleanup-only"]],
    ids=["status", "cleanup-only"],
)
def test_120c_s09_status_and_cleanup_do_not_read_the_floor(
    tmp_path, monkeypatch, argv
) -> None:
    """Status and cleanup exit before reading an invalid declaration."""
    module = _load_runner(f"run_pytest_safe_120c_s09_control_{argv[-1]}")
    case = tmp_path / argv[-1]
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", "{")
    rc, seal, _, streams, locks = _run(module, monkeypatch, context, argv)
    assert rc == 0 and seal is None and streams == 0 and locks == 0


@pytest.mark.parametrize(
    ("focal_result", "expected_rc"),
    [
        ((["--", "tests/unit/test_x.py"], None), 0),
        (([], "fell open"), 1),
    ],
    ids=["selection-applied", "selection-fell-open"],
)
def test_120c_s09_effective_focal_selection_decides(
    tmp_path, monkeypatch, focal_result, expected_rc
) -> None:
    """Effective focal arguments, not raw arguments, decide applicability."""
    module = _load_runner(f"run_pytest_safe_120c_s09_focal_{expected_rc}")
    case = tmp_path / str(expected_rc)
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", 5)
    monkeypatch.setattr(module, "apply_focal_selection", lambda *a, **k: focal_result)
    ids = [f"tests/test_x.py::test_{n}" for n in range(4)]
    rc, seal, _, _, _ = _run(
        module,
        monkeypatch,
        context,
        ["--level", "all", "--select-from-diff"],
        nodeids=ids,
    )
    assert rc == expected_rc
    if expected_rc == 0:
        assert seal["status"] == "finished" and "collection_floor" not in seal
    else:
        assert seal["status"] == "below-minimum-collected"


@pytest.mark.parametrize(
    ("expected", "timed_out", "ids", "expected_status", "has_floor"),
    [
        (124, True, [f"tests/test_x.py::test_{n}" for n in range(4)], "timeout", False),
        (5, False, [], "no-tests-collected", False),
        (
            2,
            False,
            [f"tests/test_x.py::test_{n}" for n in range(4)],
            "below-minimum-collected",
            True,
        ),
    ],
    ids=["timeout", "no-tests", "red-below-floor"],
)
def test_120c_s10_timeout_no_tests_and_red_keep_their_result(
    tmp_path, monkeypatch, expected, timed_out, ids, expected_status, has_floor
) -> None:
    """Timeout, no-tests and a red pytest result keep their own status/rc."""
    module = _load_runner(f"run_pytest_safe_120c_s10_{expected_status}")
    case = tmp_path / expected_status
    context = _prepare(module, monkeypatch, case)
    _write_floor(case / "motor", 5)
    rc, seal, rows, _, _ = _run(
        module,
        monkeypatch,
        context,
        ["--level", "all"],
        rc=expected,
        nodeids=ids,
        timed_out=timed_out,
    )
    assert rc == expected and len(rows) == 1
    assert seal["status"] == expected_status and rows[0]["status"] == expected_status
    assert seal["exit_code"] == expected and rows[0]["exit_code"] == expected
    if has_floor:
        assert seal["collection_floor"] == {
            "declared": 5,
            "collected": 4,
            "source": ".agent/config/suite_floor.json",
            "met": False,
        }
    else:
        assert "collection_floor" not in seal


def test_120c_s11_gate_rejects_the_new_status_even_with_rc_zero(tmp_path) -> None:
    """The handoff gate accepts only finished, not below-minimum-collected."""
    root = tmp_path / "repo"
    (root / ".agent" / "runtime" / "pytest-safe").mkdir(parents=True)
    head = _git_repo(root)
    stamp = {
        "status": "below-minimum-collected",
        "exit_code": 0,
        "level": "all",
        "args_mode": "default_discovery",
        "runner": "pytest",
        "tested_commit_sha": head,
        "started_at": "2026-01-01T00:01:00+00:00",
    }
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    path.write_text(json.dumps(stamp), encoding="utf-8")
    from scripts.pre_handoff_guard import assert_canonical_suite_green

    ok, diag = assert_canonical_suite_green(root, "code")
    assert not ok and diag["reason"].startswith("status_not_finished")
    stamp["status"] = "finished"
    path.write_text(json.dumps(stamp), encoding="utf-8")
    ok, diag = assert_canonical_suite_green(root, "code")
    assert ok and diag["reason"] == "fresh_green"


@pytest.mark.parametrize("count", [4, 5], ids=["short", "complete"])
def test_120c_s12_other_readers_never_read_green(tmp_path, monkeypatch, count) -> None:
    """The four consumers reject short evidence and accept complete evidence."""
    from scripts.flight.check_presuite import _ps6b_observation
    from scripts.flight.suite_preflight import _latest_green_commit
    from scripts.flight.verify_user_authorization import _verify_suite_seal

    module = _load_runner(f"run_pytest_safe_120c_s12_{count}")
    case = tmp_path / str(count)
    head = _git_repo(case)
    context = _prepare(module, monkeypatch, case, motor=case, active=case, head=head)
    _write_floor(case, 5)
    ids = [f"tests/test_x.py::test_{n}" for n in range(count)]
    _rc, _seal, rows, _, _ = _run(
        module, monkeypatch, context, ["--level", "all"], nodeids=ids
    )
    last = case / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    history = case / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
    log = case / ".agent" / "runtime" / "pytest-safe" / "last-run.log"
    assert last.exists() and history.exists() and log.exists() and rows
    assert _verify_suite_seal(case, head)[0] is (count == 5)
    green, _ = _latest_green_commit(last, history)
    assert green == (head if count == 5 else None)
    ps6b = _ps6b_observation(
        {"ps6b_sources": [{"delivery_tree": {"motor": str(case)}}]}
    )
    assert (ps6b[0] == 0) is (count == 5)
    monkeypatch.syspath_prepend(str(RUNNER_PATH.parents[1] / ".agent"))
    import agent_controller

    monkeypatch.setattr(agent_controller, "PROJECT_ROOT", case)
    verdict = agent_controller._read_pytest_safe_verdict()
    assert (verdict["verdict"] == "green") is (count == 5)


def test_120c_s13_motor_declares_a_valid_floor_and_does_not_distribute(
    tmp_path,
) -> None:
    """The real motor floor has valid shape and stays outside MANIFEST.distribute."""
    module = _load_runner("run_pytest_safe_120c_s13")
    root = RUNNER_PATH.parents[1]
    value = module.load_suite_floor(root)
    assert type(value) is int and value > 0
    assert "suite_floor" not in (root / "MANIFEST.distribute").read_text(
        encoding="utf-8"
    )
