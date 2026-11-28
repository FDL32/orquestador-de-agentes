"""Pruebas de la barrera de cierre de pipeline.

Before: el motor no contiene aun el modulo de cierre.
During: las pruebas fijan la maquina de estados, sus controles positivos y
        las interfaces fail-closed de cada fase.
After: el modulo debe poder satisfacer la matriz sin modificar consumidores.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from scripts.flight import close_pipeline as cp


ROOT = Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def _repo(root: Path, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.mkdir()
    _git(root, "init", "--initial-branch=main", str(path))
    return path


def _commit(root: Path, text: str = "x") -> str:
    (root / "file.txt").write_text(text, encoding="utf-8")
    _git(root, "add", "file.txt")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return _git(root, "rev-parse", "HEAD")


def _state(root: Path, pipeline: str = "p1") -> Path:
    return root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"


def _green_runner(phase, context, state):
    result = {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN\n"}
    if phase in {"PS", "PP"}:
        result["repos"] = {
            repo: {"verdict": "GREEN", "rc": 0, "output": f"{repo}: GREEN\n"}
            for repo in ("motor", "destino")
        }
    return result


def _context(tmp_path: Path):
    motor = _repo(tmp_path, "motor")
    destino = _repo(tmp_path, "destino")
    _commit(motor, "motor")
    _commit(destino, "destino")
    return motor, destino


def test_m01_fixed_order_and_state_is_written_between_phases(tmp_path):
    motor, destino = _context(tmp_path)
    seen = []

    def runner(phase, context, state):
        seen.append((phase, json.loads(context.state_path.read_text(encoding="utf-8"))))
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m01",
        phase_runner=runner,
    )
    assert result.rc == 0
    assert [item[0] for item in seen] == ["K", "L1", "PS", "S", "PP", "P", "L2"]
    assert all(item[1]["phases"] or item[0] == "K" for item in seen)


def test_m02_atomic_write_and_required_p8_fields(tmp_path):
    state_path = tmp_path / "state.json"
    cp._atomic_write_json(state_path, {"complete": True})
    assert json.loads(state_path.read_text(encoding="utf-8"))["complete"] is True
    assert not list(tmp_path.glob("*.tmp"))

    child = textwrap.dedent(
        f"""
        import importlib.util, os
        spec = importlib.util.spec_from_file_location('close_pipeline', r'{cp.__file__}')
        mod = importlib.util.module_from_spec(spec)
        import sys
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        mod._ATOMIC_TEST_HOOK = lambda: os._exit(77)
        mod._atomic_write_json(r'{state_path}', {{'partial': True}})
        """
    )
    killed = subprocess.run([sys.executable, "-c", child], check=False)
    assert killed.returncode == 77
    assert json.loads(state_path.read_text(encoding="utf-8"))["complete"] is True

    motor, destino = _context(tmp_path / "fields")
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="fields",
        phase_runner=_green_runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    for key in {
        "current_phase",
        "sha_by_repo",
        "head_at_retro",
        "k_cut",
        "ps6b_sources",
        "l2_approval",
        "delivery_tree",
        "s_pid",
        "phases",
        "evidence",
        "rollback_count",
        "pending_k_failures",
        "inherited_pending_residues",
    }:
        assert key in data


def test_m03_no_phase_json_satellites(tmp_path):
    motor, destino = _context(tmp_path)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m03",
        phase_runner=_green_runner,
    )
    assert result.rc == 0
    files = list(result.state_path.parent.iterdir())
    assert [path.name for path in files if path.suffix == ".json"] == ["state.json"]
    assert any(path.suffix == ".log" for path in files)


@pytest.mark.parametrize(
    "outcome",
    [
        {"verdict": "FAIL", "rc": 1, "output": "VERDICT: FAIL\n"},
        {"verdict": "NO_VERIFICABLE", "rc": 0, "output": ""},
        {"verdict": None, "rc": 0, "output": ""},
    ],
)
def test_m04_unverifiable_phase_is_never_green(tmp_path, outcome):
    motor, destino = _context(tmp_path)

    def runner(phase, context, state):
        return outcome

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m04",
        phase_runner=runner,
    )
    assert result.rc != 0
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["status"] != "CERRADO"


def test_m05_destination_commit_returns_only_destination_to_ps(tmp_path):
    motor, destino = _context(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m05",
        phase_runner=_green_runner,
    )
    _commit(destino, "new destination")
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m05",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls[:3] == ["PS", "PP", "L2"]
    assert "S" not in calls


def test_m06_motor_commit_invalidates_both_presuites_but_keeps_k_l1(tmp_path):
    motor, destino = _context(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m06",
        phase_runner=_green_runner,
    )
    _commit(motor, "new motor")
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m06",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls[:4] == ["PS", "S", "PP", "L2"]
    assert calls.count("PS") == 1
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["rollback_count"] == 1
    assert {"motor", "destino"} <= set(data["phases"]["PS"])
    assert {"motor", "destino"} <= set(data["phases"]["PP"])


def test_m07_resume_after_deterministic_process_cut_reuses_valid_prefix(tmp_path):
    motor, destino = _context(tmp_path)
    calls = []

    def cut_runner(phase, context, state):
        calls.append(phase)
        if phase == "PS":
            raise cp.SimulatedProcessCutError("instrumented cut")
        return _green_runner(phase, context, state)

    with pytest.raises(cp.SimulatedProcessCutError):
        cp.run_pipeline(
            project_root=destino,
            motor_root=motor,
            pipeline_id="m07",
            phase_runner=cut_runner,
        )
    calls.clear()
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m07",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls[0] == "PS"
    assert "K" not in calls and "L1" not in calls


def test_m08_resume_revalidates_changed_head(tmp_path):
    motor, destino = _context(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m08",
        phase_runner=_green_runner,
    )
    _commit(destino, "changed")
    calls = []
    cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m08",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert calls[0] == "PS"


def _remote_repositories(tmp_path):
    motor, destino = _context(tmp_path)
    remotes = {}
    for root in (motor, destino):
        remote = tmp_path / f"{root.name}.bare"
        remotes[root.name] = remote
        _git(tmp_path, "init", "--bare", str(remote))
        _git(root, "remote", "add", "origin", str(remote))
        _git(root, "push", "-u", "origin", "main")
    return motor, destino, remotes


def _advance_remote(tmp_path, remote: Path, name: str) -> None:
    clone = tmp_path / f"advance-{name}"
    _git(tmp_path, "clone", str(remote), str(clone))
    _commit(clone, "remote advance")
    _git(clone, "push", "origin", "main")


def test_m09_motor_remote_advance_rechecks_motor_suite(tmp_path):
    motor, destino, remotes = _remote_repositories(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m09",
        phase_runner=_green_runner,
    )
    state_before = json.loads(_state(destino, "m09").read_text(encoding="utf-8"))
    tested_sha = state_before["sha_by_repo"]["motor"]
    _advance_remote(tmp_path, remotes["motor"], "motor")
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m09",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls == ["PS", "S", "PP", "L2"]
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["phases"]["S"]["tested_sha"] == tested_sha


def test_m09_destination_remote_advance_skips_suite(tmp_path):
    motor, destino, remotes = _remote_repositories(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m09-destino",
        phase_runner=_green_runner,
    )
    _advance_remote(tmp_path, remotes["destino"], "destino")
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m09-destino",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls == ["PS", "PP", "L2"]
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert "S" not in data["resume_plan"]


def test_m10_p_conflicto_keeps_attempt_and_orders_motor_before_destination(tmp_path):
    motor, destino = _context(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m10",
        phase_runner=_green_runner,
    )
    path = _state(destino, "m10")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["p"]["motor"] = {"status": "P_CONFLICTO", "attempt": "kept"}
    cp._atomic_write_json(path, data)
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m10",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls[:5] == ["PS", "S", "PP", "PS", "PP"]
    assert (
        json.loads(path.read_text(encoding="utf-8"))["p"]["motor"]["attempt"] == "kept"
    )


def test_m11_push_failed_same_remote_retries_only_p(tmp_path):
    motor, destino = _context(tmp_path)
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m11",
        phase_runner=_green_runner,
    )
    path = _state(destino, "m11")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["p"]["motor"] = {"status": "INTENTO", "remote_sha": "same"}
    cp._atomic_write_json(path, data)
    calls = []
    result = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m11",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert result.rc == 0
    assert calls == ["P", "L2"]


@pytest.mark.parametrize(
    "history, expected",
    [
        ({"reason": "inherited_failures_subset"}, False),
        (None, False),
    ],
)
def test_m12_m13_suite_seal_is_deferred_and_fail_closed(
    tmp_path, monkeypatch, history, expected
):
    monkeypatch.setattr(cp, "_verify_suite_seal", lambda *_: (False, "bad-seal"))
    assert cp.verify_suite(tmp_path, "a" * 40, history) == expected


@pytest.mark.parametrize("history_text", [None, "not-json\n"])
def test_m13_suite_history_missing_or_invalid_after_accepted_seal(
    tmp_path, monkeypatch, history_text
):
    monkeypatch.setattr(cp, "_verify_suite_seal", lambda *_: (True, None))
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    seal = {
        "tested_commit_sha": "a" * 40,
        "started_at": "s",
        "finished_at": "f",
        "passed": 10,
    }
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    history = runtime / "run_history.jsonl"
    if history_text is None:
        assert not history.exists()
    else:
        history.write_text(history_text, encoding="utf-8")
    assert not cp.verify_suite(tmp_path, "a" * 40, None)


def test_m14_suite_history_requires_sealed_sha_and_times(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "_verify_suite_seal", lambda *_: (True, None))
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    seal = {
        "tested_commit_sha": "a" * 40,
        "started_at": "s",
        "finished_at": "f",
        "passed": 10,
    }
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    (runtime / "run_history.jsonl").write_text(
        json.dumps({"tested_commit_sha": "b" * 40}) + "\n", encoding="utf-8"
    )
    assert not cp.verify_suite(tmp_path, "a" * 40, None)
    mismatched_times = {**seal, "started_at": "other-s", "finished_at": "other-f"}
    (runtime / "run_history.jsonl").write_text(
        json.dumps(mismatched_times) + "\n", encoding="utf-8"
    )
    assert not cp.verify_suite(tmp_path, "a" * 40, None)
    (runtime / "run_history.jsonl").write_text(
        json.dumps(seal) + "\n", encoding="utf-8"
    )
    assert cp.verify_suite(tmp_path, "a" * 40, None)


def test_m15_lower_passed_requires_explanation(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "_verify_suite_seal", lambda *_: (True, None))
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True)
    seal = {
        "tested_commit_sha": "a" * 40,
        "started_at": "s",
        "finished_at": "f",
        "passed": 9,
    }
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    (runtime / "run_history.jsonl").write_text(
        json.dumps(
            {
                **seal,
                "passed": 10,
                "started_at": "old-s",
                "finished_at": "old-f",
            }
        )
        + "\n"
        + json.dumps(seal)
        + "\n",
        encoding="utf-8",
    )
    assert not cp.verify_suite(tmp_path, "a" * 40, None)
    seal["explanation"] = "known baseline"
    (runtime / "last-run.json").write_text(json.dumps(seal), encoding="utf-8")
    assert cp.verify_suite(tmp_path, "a" * 40, None)


def test_m16_red_s_writes_k_delta_and_pending_ps(tmp_path):
    motor, destino = _context(tmp_path)

    def runner(phase, context, state):
        if phase == "S":
            return {"verdict": "FAIL", "rc": 1, "output": "suite failed"}
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m16",
        phase_runner=runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["current_phase"] == "PS_PENDIENTE"
    assert data["pending_k_failures"]


def test_m17_rollback_records_fact_cost_and_phase(tmp_path):
    motor, destino = _context(tmp_path)

    def runner(phase, context, state):
        if phase == "PP":
            return {"verdict": "FAIL", "rc": 1, "output": "pp failed"}
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m17",
        phase_runner=runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["pending_k_failures"][0]["fact"]
    assert data["pending_k_failures"][0]["cost"]
    assert data["pending_k_failures"][0]["phase"] == "PP"
    assert data["pending_k_failures"][0]["repo"]
    assert len(data["pending_k_failures"][0]["sha"]) == 40


def test_m18_budget_rejects_saturation_before_writing(tmp_path):
    path = tmp_path / "out.log"
    with pytest.raises(cp.BudgetExceededError):
        cp._write_full_output(path, "12345", remaining=4)
    assert not path.exists()
    with pytest.raises(cp.BudgetExceededError):
        cp._write_full_output(path, "", remaining=0)


def test_m19_rotation_proposes_without_deleting(tmp_path):
    base = tmp_path / ".agent" / "runtime" / "pipeline_close"
    for index in range(cp.ROTATION_KEEP_COUNT + 1):
        item = base / f"p{index}"
        item.mkdir(parents=True)
        (item / "state.json").write_text(
            json.dumps({"status": "CERRADO", "pipeline_id": f"p{index}"}),
            encoding="utf-8",
        )
    before = sorted(path.name for path in base.iterdir())
    proposal = cp.propose_rotation(base, now=10**12)
    after = sorted(path.name for path in base.iterdir())
    assert before == after
    assert proposal["proposed"]


def test_m20_missing_k_l1_l2_guards_are_not_verde(tmp_path):
    motor, destino = _context(tmp_path)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m20",
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert result.rc != 0
    assert data["phases"]["K"]["verdict"] == "NO_VERIFICABLE"
    assert "S" not in data["phases"]


def _write_green_guard(motor: Path, name: str) -> None:
    path = motor / "scripts" / "flight" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("print('VERDICT: GREEN')\n", encoding="utf-8")


def _write_green_presuite(motor: Path) -> None:
    path = motor / "scripts" / "flight" / "check_presuite.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("print('VERDICT: GREEN')\n", encoding="utf-8")


def test_m20_missing_l2_after_green_k_through_p_is_not_verde(tmp_path, monkeypatch):
    motor, destino = _context(tmp_path)
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_guard(motor, "check_producer_registry.py")
    _write_green_presuite(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)

    def runner(phase, context, state):
        if phase == "P":
            return _green_runner(phase, context, state)
        return cp._default_phase(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m20-l2",
        phase_runner=runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert result.rc != 0
    assert data["phases"]["L2"]["verdict"] == "NO_VERIFICABLE"
    assert all(
        data["phases"][phase]["verdict"] == "GREEN"
        for phase in ("K", "L1", "PS", "S", "PP", "P")
    )


def test_m20_missing_l1_stops_before_presuite(tmp_path):
    motor, destino = _context(tmp_path)
    _write_green_guard(motor, "check_retro_p13.py")
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m20-l1",
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert result.rc != 0
    assert data["phases"]["K"]["verdict"] == "GREEN"
    assert data["phases"]["L1"]["verdict"] == "NO_VERIFICABLE"
    assert "PS" not in data["phases"]


def test_m41_pp_failure_after_green_ps_is_hueco_ps(tmp_path):
    motor, destino = _context(tmp_path)

    def runner(phase, context, state):
        if phase == "PP":
            return {"verdict": "FAIL", "rc": 1, "output": "pp failed"}
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m41",
        phase_runner=runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["pending_k_failures"][0]["class"] == "hueco-PS"
    assert data["pending_k_failures"][0]["repo"]
    assert len(data["pending_k_failures"][0]["sha"]) == 40


def test_m50_missing_presuite_stops_before_s_and_p(tmp_path):
    motor, destino = _context(tmp_path)
    for name in (
        "check_retro_p13.py",
        "check_producer_registry.py",
        "check_pipeline_residues.py",
    ):
        path = motor / "scripts" / "flight" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("print('VERDICT: GREEN')\n", encoding="utf-8")
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m50",
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert result.rc != 0
    assert data["phases"]["PS"]["motor"]["verdict"] == "NO_VERIFICABLE"
    assert "S" not in data["phases"]
    assert "P" not in data["phases"]


def test_m51_single_call_site_is_one_function_and_one_literal():
    tree = ast.parse(Path(cp.__file__).read_text(encoding="utf-8"))
    hits = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value == "check_presuite.py"
    ]
    assert len(hits) == 1
    owner = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(child is hits[0] for child in ast.walk(node))
    )
    assert owner.name == "_invoke_presuite"


@pytest.mark.parametrize(
    "verdict_line, exit_code, expected",
    [
        ("VERDICT: GREEN", 0, "GREEN"),
        ("VERDICT: FAIL", 1, "FAIL"),
        ("VERDICT: NO_VERIFICABLE", 0, "NO_VERIFICABLE"),
        ("", 0, "NO_VERIFICABLE"),
        ("VERDICT: GREEN", 1, "FAIL"),
    ],
)
def test_m52_presuite_interface_is_fail_closed_and_records_state(
    tmp_path, verdict_line, exit_code, expected
):
    script = tmp_path / "scripts" / "flight" / "check_presuite.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        textwrap.dedent(
            f"""
            import sys
            from pathlib import Path
            args = sys.argv[1:]
            Path(args[args.index('--state-json') + 1] + '.argv').write_text(
                '\\n'.join(args), encoding='utf-8')
            print('STEP one: GREEN')
            {f"print('{verdict_line}')" if verdict_line else "pass"}
            raise SystemExit({exit_code})
            """
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state.json"
    result = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=tmp_path,
        motor_root=tmp_path,
        sha="a" * 40,
        state_path=state,
    )
    assert result["verdict"] == expected
    assert result["rc"] == exit_code
    assert str(state) in (state.with_name("state.json.argv")).read_text(
        encoding="utf-8"
    )
    assert "verdict" in result and "duration_s" in result
    state_data = cp._new_state(tmp_path, tmp_path, "m52", state)
    state_data["sha_by_repo"]["motor"] = "a" * 40
    cp._apply_result(
        state_data,
        state,
        "PS",
        {
            "verdict": result["verdict"],
            "rc": result["rc"],
            "output": result["output"],
            "repos": {"motor": result},
        },
    )
    assert f"ps.motor.{'a' * 40}" in state_data


def test_m53_policy_is_untouched_and_guard_wiring_still_passes():
    policy = ROOT / "scripts" / "guard_wiring_policy.yaml"
    before = policy.read_bytes()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_guard_wiring.py")],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert policy.read_bytes() == before
    diff = subprocess.run(
        [
            "git",
            "diff",
            "--stat",
            "a9eb2b30986e1b0205e6ad236499629f7e6caa91..HEAD",
            "--",
            "scripts/guard_wiring_policy.yaml",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert diff.returncode == 0
    assert diff.stdout.strip() == ""


def test_m54_cold_import_from_outside_repo_has_named_status_error(tmp_path):
    probe = textwrap.dedent(
        f"""
        import importlib.util
        import sys
        path = r'{cp.__file__}'
        spec = importlib.util.spec_from_file_location('cold_close', path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        raise SystemExit(mod.main(['--project-root', r'{tmp_path}', '--pipeline', 'missing', 'status']))
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "STATUS" in result.stdout + result.stderr
    assert "ImportError" not in result.stderr


def test_m55_s_calls_deferred_seal_helper_and_p_calls_deferred_reconciler(
    tmp_path, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        cp,
        "_verify_suite_seal",
        lambda root, sha: calls.append(("seal", root, sha)) or (False, "reject"),
    )
    assert not cp.verify_suite(tmp_path, "a" * 40, None)
    monkeypatch.setattr(
        cp,
        "_reconcile_push_attempt",
        lambda record, observed: calls.append(("reconcile", record, observed)) or True,
    )
    assert cp.reconcile_push({}, "b" * 40)
    assert [item[0] for item in calls] == ["seal", "reconcile"]


def test_m56_only_two_new_paths_are_in_scope():
    result = subprocess.run(
        [
            "git",
            "diff",
            "--name-only",
            "a9eb2b30986e1b0205e6ad236499629f7e6caa91",
            "HEAD",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "scripts/flight/close_pipeline.py",
        "tests/unit/test_close_pipeline.py",
    ]


def test_d10_constants_have_measured_derivation_comments():
    source = Path(cp.__file__).read_text(encoding="utf-8")
    assert "584476" in source and "540062" in source
    assert "103740" in source and "16719" in source
    assert cp.PIPELINE_WRITE_BUDGET_BYTES > 0
    assert cp.ROTATION_MAX_BYTES > cp.PIPELINE_WRITE_BUDGET_BYTES
    assert cp.ROTATION_TTL_SECONDS > 0
