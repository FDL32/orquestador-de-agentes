"""Pruebas de la barrera de cierre de pipeline.

Before: el motor no contiene aun el modulo de cierre.
During: las pruebas fijan la maquina de estados, sus controles positivos y
        las interfaces fail-closed de cada fase.
After: el modulo debe poder satisfacer la matriz sin modificar consumidores.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from scripts.flight import (
    autorizacion_fuera_vuelo as afv,
    close_pipeline as cp,
    verify_user_authorization as vua,
)

from tests._repo_templates import RepoTemplates


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import check_loop_execution as cle  # noqa: E402
import ensemble_dispatch as ed  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_push_dependencies(tmp_path, monkeypatch):
    """Aisla path y almacen T3 para cada prueba de cierre.

    Before: una prueba puede haber alterado ``sys.path`` o el entorno del
        almacen durante un bootstrap diferido.
    During: conserva una copia del path y fija un SQLite inexistente temporal.
    After: pytest restaura ambos valores sin tocar el almacen real.
    """

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing-statev2.sqlite"))
    _ = afv, vua


def _write_phase_declaration(
    project_root: Path,
    pipeline_id: str,
    phase: str,
    target_sha: str,
    *,
    user_message_id: str = "4d00825b-04bb-41b1-a450-50f428d579e2",
    expires_at: str | None = None,
) -> Path:
    expires_at = (
        expires_at or (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    )
    payload = {
        "schema": "pipeline-phase-declaration-v1",
        "pipeline_id": pipeline_id,
        "phase": phase,
        "verdict": "DECLARADO",
        "target_guard": {
            "K": "check_retro_p13.py",
            "L2": "check_pipeline_residues.py",
        }[phase],
        "target_sha": target_sha,
        "reason": "decision humana trazable",
        "user_message_id": user_message_id,
        "expires_at": expires_at,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload["sha256"] = hashlib.sha256(canonical).hexdigest()
    path = (
        project_root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline_id
        / "declarations"
        / f"{phase}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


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
    if phase in {"PS", "PP", "P"}:
        result["repos"] = {
            repo: {
                "verdict": "GREEN",
                "rc": 0,
                "sha": state.get("sha_by_repo", {}).get(repo),
                "output": f"{repo}: GREEN\n",
            }
            for repo in ("motor", "destino")
        }
    return result


_TEMPLATES = RepoTemplates("w601c-")


def _build_context(tmp_path: Path) -> tuple[Path, Path]:
    """Before: ``tmp_path`` holds neither repository.
    During: create motor and destino with one commit each and the flight folder.
    After: return both; tests get copies of them through ``_context``.
    """
    motor = _repo(tmp_path, "motor")
    destino = _repo(tmp_path, "destino")
    _commit(motor, "motor")
    _commit(destino, "destino")
    flight = destino / ".agent" / "runtime" / "flight" / "vuelo-test"
    flight.mkdir(parents=True, exist_ok=True)
    (flight / "OBLIGACIONES_DIFERIDAS_test.jsonl").write_text("", encoding="utf-8")
    return motor, destino


def _context(tmp_path: Path) -> tuple[Path, Path]:
    """Before: ``tmp_path`` holds neither repository.
    During: copy the pair built once for this process.
    After: return a motor and a destino that belong to this test alone.
    """
    _TEMPLATES.copy("context", _build_context, tmp_path)
    return tmp_path / "motor", tmp_path / "destino"


def _real_retro_guard_output(tmp_path: Path) -> str:
    """Produce bridge evidence from the real P13 subprocess, not a hand stub."""

    _unused_motor, destino = _context(tmp_path)
    motor_sha = _git(ROOT, "rev-parse", "HEAD")
    nonce, _ = ed.emit_nonce(
        destino,
        commit_sha=motor_sha,
        loop_id="M12-BRIDGE",
        issuer_role="orchestrator",
        issuer_backend_key="BA01",
    )
    for backend in ("BA10", "BA11"):
        ed.append_scorecard(
            destino,
            {
                "event": "ronda",
                "commit_sha": motor_sha,
                "backend_key": backend,
                "challenge_nonce": nonce,
                "ts": "2099-01-01T00:00:00+00:00",
                "nivel_gate_version": cle.LEVEL_GATE_VERSION,
                "uso": "U4",
                "nivel_max_uso": "medio",
                "nivel_clave": "medio",
                "peticion": None,
                "techo": 7000,
                "ticket": "RETRO-P13-bridge",
            },
        )
    emit = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "scripts" / "flight" / "check_retro_p13.py"),
            "--emit-template",
            "--project-root",
            str(destino),
            "--motor-root",
            str(ROOT),
            "--co",
            "CO-382",
            "--date",
            "2026-12-21",
            "--nonce",
            nonce,
            "--pipeline",
            "bridge",
        ],
        cwd=ROOT.parent,
        text=True,
        capture_output=True,
        check=False,
    )
    assert emit.returncode == 0, emit.stderr
    bitacora = (
        destino
        / ".agent"
        / "runtime"
        / "flight"
        / "bridge"
        / "diseno"
        / "BITACORA_KAIZEN_vuelo24h.md"
    )
    bitacora.parent.mkdir(parents=True, exist_ok=True)
    bitacora.write_text(emit.stdout, encoding="utf-8")
    guard = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "scripts" / "flight" / "check_retro_p13.py"),
            "--project-root",
            str(destino),
            "--motor-root",
            str(ROOT),
            "--pipeline",
            "bridge",
            "--bitacora",
            str(bitacora),
        ],
        cwd=ROOT.parent,
        text=True,
        capture_output=True,
        check=False,
    )
    assert guard.returncode == 0, guard.stdout + guard.stderr
    return guard.stdout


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
    assert [item[0] for item in seen] == ["K", "L1", "PS", "S", "PP", "P", "OB", "L2"]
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


def test_declared_phase_validates_canonical_artifact_and_rejects_each_boundary(
    tmp_path,
):
    from scripts.flight import declared_phase

    sha = "a" * 40
    path = _write_phase_declaration(tmp_path, "p398b", "K", sha)
    valid = declared_phase.load_and_validate(tmp_path, "p398b", "K", sha)
    assert valid.ok
    assert valid.path == path.resolve()

    mutations = {
        "hash": lambda data: data.__setitem__("sha256", "b" * 64),
        "phase": lambda data: data.__setitem__("phase", "L2"),
        "guard": lambda data: data.__setitem__("target_guard", "wrong.py"),
        "sha": lambda data: data.__setitem__("target_sha", "c" * 40),
        "uuid": lambda data: data.__setitem__("user_message_id", "TBD"),
        "expiry": lambda data: data.__setitem__(
            "expires_at", "2000-01-01T00:00:00+00:00"
        ),
    }
    for label, mutate in mutations.items():
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")
        result = declared_phase.load_and_validate(tmp_path, "p398b", "K", sha)
        assert not result.ok, label
        assert label in result.reason
        _write_phase_declaration(tmp_path, "p398b", "K", sha)


def test_default_phase_uses_declared_only_for_absent_guard_and_keeps_resume_order(
    tmp_path,
):
    motor, destino = _context(tmp_path)
    state_path = (
        destino / ".agent" / "runtime" / "pipeline_close" / "p398b" / "state.json"
    )
    state = cp._new_state(destino, motor, "p398b", state_path)
    sha = state["sha_by_repo"]["motor"]
    _write_phase_declaration(destino, "p398b", "K", sha)
    context = cp._make_context(destino, motor, "p398b", state_path)

    result = cp._default_phase("K", context, state)

    assert result["verdict"] == "DECLARADO"
    assert result["rc"] == 0
    assert result["declaration"]["artifact_path"] == str(
        destino
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / "p398b"
        / "declarations"
        / "K.json"
    )

    declaration_path = (
        destino
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / "p398b"
        / "declarations"
        / "K.json"
    )
    declaration_path.unlink()
    blocked = cp._default_phase("K", context, state)
    assert blocked["verdict"] == "NO_VERIFICABLE"
    assert blocked["rc"] != 0
    assert "declaration" in blocked["reason"]


def test_is_satisfied_rejects_incomplete_declared_results():
    """Before: DECLARADO results omit one required satisfaction invariant.
    During: evaluate the predicate directly for invalid rc and declaration cases.
    After: DECLARADO is not satisfied unless rc is zero and metadata is present.
    """
    assert not cp._is_satisfied(
        {"verdict": "DECLARADO", "rc": 1, "declaration": {}}, "K"
    )
    assert not cp._is_satisfied({"verdict": "DECLARADO", "rc": 0}, "L2")


def test_resume_pipeline_builds_l1_ps_s_plan_with_valid_declared_boundaries(
    tmp_path, monkeypatch
):
    """Before: K and L2 have valid declarations in an interrupted pipeline.
    During: invoke the production resume planner and intercept execution.
    After: the real resume plan starts L1, then PS and S, without rerunning K.
    """
    motor, destino = _context(tmp_path)
    pipeline_id = "resume-declared-order"
    state_path = _state(destino, pipeline_id)
    state = cp._new_state(destino, motor, pipeline_id, state_path)
    context = cp._make_context(destino, motor, pipeline_id, state_path)
    motor_sha = state["sha_by_repo"]["motor"]
    _write_phase_declaration(destino, pipeline_id, "K", motor_sha)
    _write_phase_declaration(destino, pipeline_id, "L2", motor_sha)
    state["phases"]["K"] = cp._default_phase("K", context, state)
    state["phases"]["L2"] = cp._default_phase("L2", context, state)
    state["status"] = "BLOCKED"
    state["current_phase"] = "L1"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    captured = {}

    def capture_plan(current_state, current_context, plan, phase_runner):
        del current_context, phase_runner
        captured["plan"] = list(plan)
        return cp.PipelineResult(1, state_path, current_state)

    monkeypatch.setattr(cp, "_execute_plan", capture_plan)
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline_id,
        phase_runner=_green_runner,
    )

    assert resumed.rc == 1
    assert captured["plan"][:3] == ["L1", "PS", "S"]
    assert "K" not in captured["plan"]


def test_declared_finalization_writes_destination_only_and_keeps_motor_clean(tmp_path):
    motor, destino, _ = _remote_repositories(tmp_path)
    auth_path = motor / "scripts" / "flight" / "verify_user_authorization.py"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "flight" / auth_path.name, auth_path)
    (motor / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(motor, "add", str(auth_path.relative_to(motor)))
    _git(motor, "add", ".gitignore")
    _git(
        motor,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture authorization",
    )
    pipeline_id = "declared-receipt"
    state_path = _state(destino, pipeline_id)
    seed = cp._new_state(destino, motor, pipeline_id, state_path)
    motor_sha = seed["sha_by_repo"]["motor"]
    _write_phase_declaration(destino, pipeline_id, "K", motor_sha)
    _write_phase_declaration(destino, pipeline_id, "L2", motor_sha)
    stamp = destino / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(
        json.dumps(
            {
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:01:00+00:00",
                "duration_s": 60.0,
            }
        ),
        encoding="utf-8",
    )

    def runner(phase, context, state):
        if phase in {"K", "L2"}:
            return cp._default_phase(phase, context, state)
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline_id,
        phase_runner=runner,
    )
    assert result.rc == 0
    receipts = list(
        (destino / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    assert receipts
    assert not list(
        (motor / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    assert _git(motor, "status", "--porcelain") == ""


def test_green_l2_finalization_writes_destination_receipt_with_l2(tmp_path):
    motor, destino, _ = _remote_repositories(tmp_path)
    auth_path = motor / "scripts" / "flight" / "verify_user_authorization.py"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "flight" / auth_path.name, auth_path)
    (motor / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(motor, "add", str(auth_path.relative_to(motor)))
    _git(motor, "add", ".gitignore")
    _git(
        motor,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture authorization",
    )
    stamp = destino / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(
        json.dumps(
            {
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:01:00+00:00",
                "duration_s": 60.0,
            }
        ),
        encoding="utf-8",
    )
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="green-receipt",
        phase_runner=_green_runner,
    )
    assert result.rc == 0
    receipts = list(
        (destino / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    assert receipts
    receipt_data = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt_data["phases"]["L2"]["verdict"] == "GREEN"


def test_resume_revalidates_declared_artifact_before_satisfying_phase(tmp_path):
    motor, destino = _context(tmp_path)
    pipeline_id = "resume-declared"
    state_path = _state(destino, pipeline_id)
    seed = cp._new_state(destino, motor, pipeline_id, state_path)
    motor_sha = seed["sha_by_repo"]["motor"]
    _write_phase_declaration(destino, pipeline_id, "K", motor_sha)
    _write_phase_declaration(destino, pipeline_id, "L2", motor_sha)

    def runner(phase, context, state):
        if phase in {"K", "L2"}:
            return cp._default_phase(phase, context, state)
        return _green_runner(phase, context, state)

    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline_id,
        phase_runner=runner,
    )
    assert initial.rc == 0
    (
        destino
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / pipeline_id
        / "declarations"
        / "K.json"
    ).unlink()
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline_id,
        phase_runner=runner,
    )
    assert resumed.rc == 1
    assert resumed.state["status"] == "BLOCKED"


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
    assert calls[:6] == ["PS", "S", "PP", "P", "OB", "L2"]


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
    assert calls[:6] == ["PS", "S", "PP", "P", "OB", "L2"]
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


def _build_remote_repositories(tmp_path: Path) -> None:
    """Before: ``tmp_path`` holds no repository.
    During: create the pair and publish each one to its own bare remote.
    After: ``origin`` of each repository is an absolute path below ``tmp_path``.
    """
    for root in _build_context(tmp_path):
        remote = tmp_path / f"{root.name}.bare"
        _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
        _git(root, "remote", "add", "origin", str(remote))
        _git(root, "push", "-u", "origin", "main")


def _remote_repositories(tmp_path):
    """Before: ``tmp_path`` holds no repository.
    During: copy the published pair and point each ``origin`` at its own copy.
    After: return both repositories and their remotes, all below ``tmp_path``.
    """
    _TEMPLATES.copy("remotes", _build_remote_repositories, tmp_path)
    motor, destino = tmp_path / "motor", tmp_path / "destino"
    remotes = {root.name: tmp_path / f"{root.name}.bare" for root in (motor, destino)}
    for root in (motor, destino):
        _git(root, "remote", "set-url", "origin", str(remotes[root.name]))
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
    assert calls == ["PS", "S", "PP", "P", "OB", "L2"]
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
    assert calls == ["PS", "S", "PP", "P", "OB", "L2"]
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert data["resume_plan"][:3] == ["PS", "S", "PP"]


@pytest.mark.parametrize("status", ["INTENTO", "P_CONFLICTO"])
def test_wot582a_p21_legacy_push_status_does_not_change_plan(status):
    """El estado legado no altera un plan ya derivado de fases verdes."""

    green = {"verdict": "GREEN", "rc": 0}
    sha_by_repo = {"motor": "a" * 40, "destino": "b" * 40}
    phases = {phase: dict(green) for phase in cp.PHASE_ORDER}
    for phase in ("PS", "PP"):
        phases[phase] = {repo: dict(green) for repo in cp.REPOS}
    phases["P"] = {repo: {**green, "sha": sha_by_repo[repo]} for repo in cp.REPOS}
    state = {
        "current_phase": "L2",
        "rollback_count": 0,
        "sha_by_repo": sha_by_repo,
        "phases": phases,
        "p": {"motor": {"status": status}},
    }
    clean = json.loads(json.dumps(state))
    clean.pop("p")

    assert cp._resume_plan(state, set()) == ["L2"]
    assert cp._resume_plan(clean, set()) == ["L2"]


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


def _bounded_context(motor: Path, destino: Path, pipeline: str) -> cp.PhaseContext:
    """Before: tests have two roots and a pipeline identifier.
    During: construct the same immutable context used by close phases.
    After: return the minimum context for the three bounded call sites.
    """
    return cp.PhaseContext(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline,
        state_path=_state(destino, pipeline),
        repo_roots={"motor": motor, "destino": destino},
    )


def _completed_process(
    argv: list[str],
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    *,
    timed_out: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Before: a close caller needs a subprocess-shaped seam result.
    During: attach the explicit timeout marker independently of the rc.
    After: return a result suitable for testing real caller branching.
    """
    result = subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    result.timed_out = timed_out
    return result


def test_p29_e01_close_callers_use_their_approved_bounds_and_locale(
    tmp_path, monkeypatch
):
    """Before: close invokes Git, guards and the pre-suite separately.
    During: replace the module seam and inspect each bounded invocation.
    After: each caller supplies its approved timeout and locale replacement.
    """
    motor, destino = _context(tmp_path / "e01")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e01")
    calls = []
    monkeypatch.setattr(
        cp.locale, "getpreferredencoding", lambda _do_setlocale: "cp1252"
    )

    def fake_run_bounded(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "VERDICT: GREEN\n", "")

    monkeypatch.setattr(cp, "run_bounded", fake_run_bounded)
    cp._git(motor, "rev-parse", "HEAD")
    cp._run_guard(name="check_retro_p13.py", phase="K", context=context, state={})
    cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=motor,
        motor_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )

    assert [call[1]["timeout_s"] for call in calls] == [
        cp.GIT_TIMEOUT_S,
        cp.GUARD_TIMEOUT_S,
        cp.PRESUITE_TIMEOUT_S,
    ]
    assert all(call[1]["errors"] == "replace" for call in calls)
    assert all(call[1]["encoding"] == "cp1252" for call in calls)


def test_p29_e05_close_callers_real_bounded_normalize_cr_and_use_locale(
    tmp_path, monkeypatch
):
    """Before: each close caller launches a short real child through its seam.
    During: force cp1252 and compare CRLF with lone-CR plus invalid bytes.
    After: all three callers preserve rc and produce identical normalized text.
    """
    monkeypatch.setattr(
        cp.locale, "getpreferredencoding", lambda _do_setlocale: "cp1252"
    )
    motor, destino = _context(tmp_path / "e05")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e05")
    real_run_bounded = cp.run_bounded

    def invoke_child(argv, **kwargs):
        return real_run_bounded(child_argv, **kwargs)

    def run_caller(caller, child_argv):
        monkeypatch.setattr(cp, "run_bounded", invoke_child)
        if caller == "git":
            result = cp._git(motor, "status")
            return result[0], result[1] + result[2]
        if caller == "guard":
            result = cp._run_guard(
                name="check_retro_p13.py", phase="K", context=context, state={}
            )
        else:
            result = cp._invoke_presuite(
                phase="ps",
                repo="motor",
                repo_root=motor,
                motor_root=motor,
                sha="a" * 40,
                state_path=context.state_path,
            )
        return result["rc"], result["output"]

    results = {}
    for caller in ("git", "guard", "presuite"):
        caller_results = []
        for payload in (r"uno\r\ndos\rfin\xe9\x81", r"uno\rdos\rfin\xe9\x81"):
            code = f"import sys; sys.stdout.buffer.write(b'{payload}'); sys.exit(7)"
            child_argv = [sys.executable, "-c", code]
            caller_results.append(run_caller(caller, child_argv))
        results[caller] = caller_results

    expected = "uno\ndos\nfin\u00e9\ufffd"
    assert results == {
        caller: [(7, expected), (7, expected)]
        for caller in ("git", "guard", "presuite")
    }


def test_p29_e06_timeout_is_no_verificable_for_guard_and_presuite(
    tmp_path, monkeypatch
):
    """Before: a guard or PS may exceed its external bound.
    During: return the bounded executor's timeout result through both callers.
    After: neither path opens the declaration escape hatch.
    """
    motor, destino = _context(tmp_path / "e06")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e06")

    def timeout_result(argv, **_kwargs):
        return _completed_process(
            argv, 124, "partial\n", "TIMEOUT tras 1 s\n", timed_out=True
        )

    monkeypatch.setattr(cp, "run_bounded", timeout_result)
    guard = cp._run_guard(
        name="check_retro_p13.py", phase="K", context=context, state={}
    )
    presuite = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        motor_root=motor,
        repo_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )

    for result in (guard, presuite):
        assert result["verdict"] == "NO_VERIFICABLE"
        assert result["rc"] == 124
        assert result["reason"] == "timeout"
    assert presuite["steps"] == []
    assert presuite["state_json"] == str(context.state_path)
    assert "started_at" in presuite and "finished_at" in presuite


def test_p29_e06_declared_k_does_not_open_on_timeout(tmp_path, monkeypatch):
    """Before: K has a valid human declaration but its guard is present.
    During: make the present guard return an explicit bounded timeout.
    After: the phase remains NO_VERIFICABLE and never becomes DECLARADO.
    """
    motor, destino = _context(tmp_path / "e06-declared")
    _write_green_guard(motor, "check_retro_p13.py")
    context = _bounded_context(motor, destino, "e06-declared")
    state = {"sha_by_repo": {"motor": "a" * 40}}
    _write_phase_declaration(destino, context.pipeline_id, "K", "a" * 40)

    def timeout_result(argv, **_kwargs):
        return _completed_process(argv, 124, "partial\n", "TIMEOUT\n", timed_out=True)

    monkeypatch.setattr(cp, "run_bounded", timeout_result)
    result = cp._default_phase("K", context, state)

    assert result["verdict"] == "NO_VERIFICABLE"
    assert result["reason"] == "timeout"
    assert result["verdict"] != "DECLARADO"


def test_p29_e06_rc_124_from_completed_child_is_not_timeout(tmp_path, monkeypatch):
    """Before: a child may exit on time with the reserved rc 124.
    During: return rc 124 while explicitly marking the run as not timed out.
    After: guard and presuite parse it as an ordinary non-green result.
    """
    motor, destino = _context(tmp_path / "e06-rc124")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e06-rc124")

    def completed_124(argv, **_kwargs):
        return _completed_process(argv, 124, "", "", timed_out=False)

    monkeypatch.setattr(cp, "run_bounded", completed_124)
    guard = cp._run_guard(
        name="check_retro_p13.py", phase="K", context=context, state={}
    )
    presuite = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=motor,
        motor_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )

    assert guard["rc"] == 124 and guard.get("reason") != "timeout"
    assert presuite["rc"] == 124 and presuite.get("reason") != "timeout"
    assert guard["verdict"] == "FAIL"
    assert presuite["verdict"] == "FAIL"


def test_p29_e07_close_timeout_constants_match_measured_table():
    """Before: close timeout values are fixed by the measured snapshot.
    During: inspect the four production constants.
    After: all values and the PS lower bound match the approved table.
    """
    assert cp.PRESUITE_TIMEOUT_S == 5400
    assert cp.GUARD_TIMEOUT_S == 600
    assert cp.GIT_TIMEOUT_S == 120
    assert cp.PRESUITE_TIMEOUT_S >= 2763


def test_p29_e09_oserror_remains_fail_closed_at_each_call_site(tmp_path, monkeypatch):
    """Before: process creation can fail with OSError at each bounded seam.
    During: raise that error from the module substitution point.
    After: callers retain rc 127 and diagnostic text without treating it green.
    """
    motor, destino = _context(tmp_path / "e09")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e09")

    def unavailable(*_args, **_kwargs):
        raise OSError("subprocess unavailable")

    monkeypatch.setattr(cp, "run_bounded", unavailable)
    git_result = cp._git(motor, "rev-parse", "HEAD")
    guard = cp._run_guard(
        name="check_retro_p13.py", phase="K", context=context, state={}
    )
    presuite = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=motor,
        motor_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )

    assert git_result[0] == 127 and "subprocess unavailable" in git_result[2]
    assert guard["verdict"] == "NO_VERIFICABLE" and guard["rc"] == 127
    assert "subprocess unavailable" in guard["output"]
    assert presuite["verdict"] == "NO_VERIFICABLE" and presuite["rc"] == 127
    assert "subprocess unavailable" in presuite["output"]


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


def _ob_context(tmp_path: Path):
    motor, destino = _context(tmp_path)
    record = next(
        (destino / ".agent" / "runtime" / "flight").glob(
            "*/OBLIGACIONES_DIFERIDAS_*.jsonl"
        )
    )
    return (
        motor,
        destino,
        record,
        cp.PhaseContext(
            project_root=destino,
            motor_root=motor,
            pipeline_id="ob",
            state_path=destino / "state.json",
            repo_roots={"motor": motor, "destino": destino},
        ),
    )


def test_cierre_vuelo_m01_falta_backlog_ref_falla_nombrado(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-01", "estado": "PENDIENTE"}) + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "FAIL"
    assert "OD-276C-01" in result["output"]


def test_cierre_vuelo_m01_en_curso_sin_backlog_ref_falla_nombrado(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-01B", "estado": "EN_CURSO"}) + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "FAIL"
    assert "OD-276C-01B" in result["output"]


def test_cierre_vuelo_m01_resuelta_legacy_sin_backlog_ref_pasa(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-01R", "estado": "RESUELTA"}) + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "GREEN"


def test_cierre_vuelo_m01_backlog_ref_valido_pasa(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {
                "id": "OD-276C-02",
                "estado": "PENDIENTE",
                "backlog_ref": "WOT-2026-999a",
                "condicion_medible": "usuario",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "GREEN"


@pytest.mark.parametrize(
    ("motivo", "verdict"), [("descartada por alcance", "GREEN"), ("", "FAIL")]
)
def test_cierre_vuelo_m01_descartada(tmp_path, motivo, verdict):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-03", "estado": "DESCARTADA", "motivo": motivo})
        + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == verdict
    if verdict == "FAIL":
        assert "OD-276C-03" in result["output"]


def test_cierre_vuelo_m02_filas_ocho_columnas_stdout(tmp_path, capsys):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {
                "id": "OD-276C-04",
                "estado": "PENDIENTE",
                "backlog_ref": "WOT-2026-999a",
                "que": "preparar cierre",
                "condicion_disparo": "aprobacion",
                "origen": "ticket",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    lines = capsys.readouterr().out.splitlines()
    assert (
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |"
        in lines
    )
    header = "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |"
    separator = "|---|---|---|---|---|---|---|---|"
    data_lines = [
        line.strip()
        for line in lines
        if line.strip().startswith("|") and line.strip() not in {header, separator}
    ]
    assert data_lines
    assert all(len(line.split("|")) - 2 == 8 for line in data_lines)


def test_cierre_vuelo_m02_no_escribe_backlog(tmp_path):
    _motor, destino, record, context = _ob_context(tmp_path)
    backlog = destino / "backlog.md"
    original = "contenido previo\n"
    backlog.write_text(original, encoding="utf-8")
    record.write_text(
        json.dumps(
            {
                "id": "OD-276C-05",
                "estado": "PENDIENTE",
                "backlog_ref": "WOT-2026-999a",
                "condicion_medible": "usuario",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert backlog.read_text(encoding="utf-8") == original

    missing = destino / "missing-backlog.md"
    assert not missing.exists()


def test_cierre_vuelo_m03_opt_in_identico(tmp_path, capsys):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-06", "estado": "PENDIENTE"}) + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    assert result["verdict"] == "GREEN"
    assert "Prioridad" not in capsys.readouterr().out


def test_cierre_vuelo_m04_registro_ausente_no_medido(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.unlink()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "NO_VERIFICABLE"
    assert result["reason"] == "NO_MEDIDO"


def test_cierre_vuelo_m04_malformado_fail_nombrado(tmp_path):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-276C-07", "esquema": 2}) + "\n", encoding="utf-8"
    )
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": True})
    assert result["verdict"] == "FAIL"
    assert "OD-276C-07" in result["output"]


def test_cierre_vuelo_cli_flag(tmp_path):
    args = cp._parser().parse_args(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "cli",
            "--cierre-vuelo",
            "run",
        ]
    )
    assert args.cierre_vuelo is True
    result = cp.run_pipeline(
        project_root=tmp_path / "destino",
        motor_root=tmp_path / "motor",
        pipeline_id="cli",
        phase_runner=_green_runner,
        cierre_vuelo=True,
    )
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert state["cierre_vuelo"] is True


def test_ob_fase_falla_por_ticket_cumplido_sin_aplazamiento(tmp_path):
    """Una condicion ticket cumplida convierte la obligacion pendiente en FAIL."""
    _motor, destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {"id": "OD-17", "estado": "PENDIENTE", "condicion_medible": "ticket:CO-1"}
        )
        + "\n",
        encoding="utf-8",
    )
    done = destino / ".agent" / "collaboration" / "_archive"
    done.mkdir(parents=True, exist_ok=True)
    (done / "backlog_done.md").write_text("CO-1 cerrado\n", encoding="utf-8")
    result = cp._run_obligations_barrier(context)
    assert result["verdict"] == "FAIL" and result["rc"] != 0


def test_ob_fase_falla_por_ticket_cumplido_sin_id(tmp_path):
    _motor, destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"estado": "PENDIENTE", "condicion_medible": "ticket:CO-1"}) + "\n",
        encoding="utf-8",
    )
    archive = destino / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text("CO-1 cerrado\n", encoding="utf-8")
    assert cp._run_obligations_barrier(context)["verdict"] == "FAIL"


def test_ob_fase_ignora_en_curso_con_ticket_cumplido(tmp_path):
    _motor, destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {"id": "OD-19", "estado": "EN_CURSO", "condicion_medible": "ticket:CO-1"}
        )
        + "\n",
        encoding="utf-8",
    )
    archive = destino / ".agent" / "collaboration" / "_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "backlog_done.md").write_text("CO-1 cerrado\n", encoding="utf-8")
    assert cp._run_obligations_barrier(context)["verdict"] == "GREEN"


def test_ob_fase_invoca_validador_de_esquema(tmp_path, monkeypatch):
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps({"id": "OD-90", "esquema": 2}) + "\n", encoding="utf-8"
    )
    calls = []
    original = cp.od.validate_rows
    monkeypatch.setattr(
        cp.od, "validate_rows", lambda rows: calls.append(rows) or original(rows)
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "FAIL"
    assert calls


def test_ob_fase_ticket_sin_backlog_legible_es_no_verificable(tmp_path):
    """Una fuente backlog ausente no puede producir un verde ni un FAIL."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {"id": "OD-18", "estado": "PENDIENTE", "condicion_medible": "ticket:CO-2"}
        )
        + "\n",
        encoding="utf-8",
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"


def test_ob_fase_ticket_vacio_es_no_verificable(tmp_path):
    """Una condicion ticket sin identificador no se considera medida."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {"id": "OD-21", "estado": "PENDIENTE", "condicion_medible": "ticket:  "}
        )
        + "\n",
        encoding="utf-8",
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"


def test_ob_fase_dos_registros_son_no_verificables(tmp_path):
    """Dos registros concurrentes no se mezclan silenciosamente."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.with_name("OBLIGACIONES_DIFERIDAS_second.jsonl").write_text(
        "", encoding="utf-8"
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"


def test_ob_fase_registro_invalido_es_no_verificable(tmp_path):
    """JSONL invalido mantiene OB en NO_VERIFICABLE."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text("{ invalido\n", encoding="utf-8")
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"


def test_ob_fase_push_igual_upstream_falla(tmp_path):
    """Un push aun no realizado deja la obligacion pendiente y falla OB."""
    motor, _destino, _remotes = _remote_repositories(tmp_path)
    destino = tmp_path / "destino"
    record = next(
        (destino / ".agent" / "runtime" / "flight").glob(
            "*/OBLIGACIONES_DIFERIDAS_*.jsonl"
        )
    )
    record.write_text(
        json.dumps(
            {"id": "OD-22", "estado": "PENDIENTE", "condicion_medible": "push:motor"}
        )
        + "\n",
        encoding="utf-8",
    )
    context = cp.PhaseContext(
        destino,
        motor,
        "ob",
        destino / "state.json",
        {"motor": motor, "destino": destino},
    )
    result = cp._run_obligations_barrier(context)
    assert result["verdict"] == "FAIL" and result["rc"] != 0


def test_ob_fase_push_con_commit_local_es_green(tmp_path):
    """Un commit local por delante del upstream satisface la condicion push."""
    motor, _destino, _remotes = _remote_repositories(tmp_path)
    destino = tmp_path / "destino"
    _commit(motor, "local ahead")
    record = next(
        (destino / ".agent" / "runtime" / "flight").glob(
            "*/OBLIGACIONES_DIFERIDAS_*.jsonl"
        )
    )
    record.write_text(
        json.dumps(
            {"id": "OD-23", "estado": "PENDIENTE", "condicion_medible": "push:motor"}
        )
        + "\n",
        encoding="utf-8",
    )
    context = cp.PhaseContext(
        destino,
        motor,
        "ob",
        destino / "state.json",
        {"motor": motor, "destino": destino},
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "GREEN"


@pytest.mark.parametrize(
    "row, verdict",
    [
        (
            {
                "id": "OD-1",
                "estado": "PENDIENTE",
                "condicion_medible": "ticket:CO-1",
                "aplazada_a": "CO-2",
            },
            "GREEN",
        ),
        (
            {"id": "OD-2", "estado": "HECHA", "condicion_medible": "ticket:CO-1"},
            "GREEN",
        ),
        ({"id": "OD-3", "estado": "ABIERTA"}, "GREEN"),
    ],
)
def test_ob_fase_es_tolerante_con_aplazada_estado_y_esquema(tmp_path, row, verdict):
    """El esquema parcial no bloquea cuando no hay condicion auto-medible."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert cp._run_obligations_barrier(context)["verdict"] == verdict


@pytest.mark.parametrize("condition", ["usuario", "fecha:2030-01-01"])
def test_ob_fase_usuario_y_fecha_son_green_no_auto_cumplidas(tmp_path, condition):
    """Usuario y fecha no se auto-cumplen y no bloquean la fase OB."""
    _motor, _destino, record, context = _ob_context(tmp_path)
    record.write_text(
        json.dumps(
            {"id": "OD-19", "estado": "PENDIENTE", "condicion_medible": condition}
        )
        + "\n",
        encoding="utf-8",
    )
    result = cp._run_obligations_barrier(context)
    assert result["verdict"] == "GREEN" and result["rc"] == 0


def test_ob_fase_sin_registro_o_push_sin_upstream_no_es_verificable(tmp_path):
    """La ausencia de registro y de upstream nunca se interpreta como verde."""
    _motor, _destino, record, context = _ob_context(tmp_path / "missing")
    record.unlink()
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"
    _motor, _destino, record, context = _ob_context(tmp_path / "push")
    record.write_text(
        json.dumps(
            {"id": "OD-4", "estado": "PENDIENTE", "condicion_medible": "push:motor"}
        )
        + "\n",
        encoding="utf-8",
    )
    assert cp._run_obligations_barrier(context)["verdict"] == "NO_VERIFICABLE"


def test_m56_only_two_new_paths_are_in_scope():
    close_path = Path(cp.__file__).resolve()
    test_path = Path(__file__).resolve()
    assert close_path == ROOT / "scripts" / "flight" / "close_pipeline.py"
    assert test_path == ROOT / "tests" / "unit" / "test_close_pipeline.py"
    assert close_path.is_file()
    assert test_path.is_file()
    # El alcance Git del IM/CO es evidencia ticket-scoped del LISTO_PARA_INTEGRAR;
    # no se congela aquí contra una base fija porque la suite vive tras integrar.


def test_d10_constants_have_measured_derivation_comments():
    source = Path(cp.__file__).read_text(encoding="utf-8")
    assert "584476" in source and "540062" in source
    assert "103740" in source and "16719" in source
    assert cp.PIPELINE_WRITE_BUDGET_BYTES > 0
    assert cp.ROTATION_MAX_BYTES > cp.PIPELINE_WRITE_BUDGET_BYTES
    assert cp.ROTATION_TTL_SECONDS > 0


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    return parsed


def _phase_window(result: dict, phase: str) -> tuple[datetime, datetime]:
    data = result["phases"][phase]
    return _parse_timestamp(data["started_at"]), _parse_timestamp(data["finished_at"])


def _install_production_fixtures(motor: Path) -> None:
    for name in (
        "check_retro_p13.py",
        "check_producer_registry.py",
        "check_pipeline_residues.py",
    ):
        _write_green_guard(motor, name)
    _write_green_presuite(motor)


def _production_runner(phase, context, state):
    if phase in {"S", "P"}:
        return _green_runner(phase, context, state)
    return cp._default_phase(phase, context, state)


def _production_run(tmp_path: Path, pipeline: str, monkeypatch):
    motor, destino = _context(tmp_path)
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline,
        phase_runner=_production_runner,
    )
    assert result.rc == 0
    return motor, destino, result


def _resume_production(motor: Path, destino: Path, pipeline: str):
    return cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline,
        phase_runner=_production_runner,
    )


def test_m60_phase_windows_cover_green_and_fail_results(tmp_path):
    motor, destino = _context(tmp_path / "green")
    green = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m60-green",
        phase_runner=_green_runner,
    )
    green_data = json.loads(green.state_path.read_text(encoding="utf-8"))
    assert all(
        _phase_window(green_data, phase)[0] <= _phase_window(green_data, phase)[1]
        for phase in cp.PHASE_ORDER
    )

    def failing_runner(phase, context, state):
        if phase == "PP":
            return {"verdict": "FAIL", "rc": 1, "output": "failed"}
        return _green_runner(phase, context, state)

    motor, destino = _context(tmp_path / "fail")
    failed = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m60-fail",
        phase_runner=failing_runner,
    )
    failed_data = json.loads(failed.state_path.read_text(encoding="utf-8"))
    assert failed_data["phases"]["PP"]["verdict"] == "FAIL"
    _phase_window(failed_data, "PP")


def test_m61_phase_window_covers_runner(tmp_path):
    motor, destino = _context(tmp_path)

    def slow_runner(phase, context, state):
        if phase == "K":
            time.sleep(0.05)
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m61",
        phase_runner=slow_runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    started, finished = _phase_window(data, "K")
    assert (finished - started).total_seconds() >= 0.05


def test_m62_consecutive_phase_windows_are_ordered(tmp_path):
    motor, destino = _context(tmp_path)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m62",
        phase_runner=_green_runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    windows = {phase: _phase_window(data, phase) for phase in cp.PHASE_ORDER}
    assert all(
        windows[left][1] <= windows[right][0]
        for left, right in zip(cp.PHASE_ORDER, cp.PHASE_ORDER[1:], strict=False)
    )


def test_m63_presuite_windows_cover_complete_absent_and_oserror_paths(
    tmp_path, monkeypatch
):
    motor, destino = _context(tmp_path / "complete")
    _write_green_presuite(motor)
    state_path = tmp_path / "complete-state.json"
    complete = {
        (phase, repo): cp._invoke_presuite(
            phase=phase,
            repo=repo,
            repo_root=destino if repo == "destino" else motor,
            motor_root=motor,
            sha="a" * 40,
            state_path=state_path,
        )
        for phase in ("ps", "pp")
        for repo in ("motor", "destino")
    }
    assert all(
        _parse_timestamp(item["started_at"]) <= _parse_timestamp(item["finished_at"])
        for item in complete.values()
    )
    state = cp._new_state(destino, motor, "m63", state_path)
    state["sha_by_repo"] = {"motor": "a" * 40, "destino": "b" * 40}
    for phase in ("PS", "PP"):
        cp._apply_result(
            state,
            state_path,
            phase,
            {
                "verdict": "GREEN",
                "rc": 0,
                "output": "",
                "repos": {
                    repo: complete[(phase.lower(), repo)]
                    for repo in ("motor", "destino")
                },
            },
        )
        for repo in ("motor", "destino"):
            assert "started_at" in state["phases"][phase][repo]
            assert "finished_at" in state["phases"][phase][repo]
            assert any(key.startswith(f"{phase.lower()}.{repo}.") for key in state)

    absent = [
        cp._invoke_presuite(
            phase="ps",
            repo=repo,
            repo_root=tmp_path,
            motor_root=tmp_path / "absent-motor",
            sha="a" * 40,
            state_path=tmp_path / "absent-state.json",
        )
        for repo in ("motor", "destino")
    ]
    assert all(item["verdict"] == "NO_VERIFICABLE" for item in absent)
    assert all(
        _parse_timestamp(item["started_at"]) <= _parse_timestamp(item["finished_at"])
        for item in absent
    )

    def raise_oserror(*args, **kwargs):
        raise OSError("subprocess unavailable")

    monkeypatch.setattr(cp, "run_bounded", raise_oserror)
    failed = [
        cp._invoke_presuite(
            phase="ps",
            repo=repo,
            repo_root=tmp_path,
            motor_root=motor,
            sha="a" * 40,
            state_path=tmp_path / "oserror-state.json",
        )
        for repo in ("motor", "destino")
    ]
    assert all(item["verdict"] == "NO_VERIFICABLE" for item in failed)
    assert all(
        _parse_timestamp(item["started_at"]) <= _parse_timestamp(item["finished_at"])
        for item in failed
    )


def test_wot239e_m12_k_result_fixes_cuts_only_on_green_and_only_once(tmp_path):
    motor, destino = _context(tmp_path / "m12")
    state_path = _state(destino, "m12")
    state = cp._new_state(destino, motor, "m12", state_path)
    first = {"motor": "a" * 40, "destino": "b" * 40}
    output = (
        f"HEAD_AT_RETRO motor={first['motor']} destino={first['destino']}\n"
        f"K_CUT motor={first['motor']} destino={first['destino']}\n"
    )

    result = cp._apply_result(
        state,
        state_path,
        "K",
        {"verdict": "GREEN", "rc": 0, "output": output},
    )
    assert result["verdict"] == "GREEN"
    assert state["head_at_retro"] == first
    assert state["k_cut"] == first

    state["head_at_retro"]["motor"] = "c" * 40
    state["k_cut"]["motor"] = "c" * 40
    state["head_at_retro"]["destino"] = None
    state["k_cut"]["destino"] = None
    second = {"motor": "d" * 40, "destino": "e" * 40}
    second_output = (
        f"HEAD_AT_RETRO motor={second['motor']} destino={second['destino']}\n"
        f"K_CUT motor={second['motor']} destino={second['destino']}\n"
    )
    cp._apply_result(
        state,
        state_path,
        "K",
        {"verdict": "GREEN", "rc": 0, "output": second_output},
    )
    assert state["head_at_retro"] == {"motor": "c" * 40, "destino": "e" * 40}
    assert state["k_cut"] == {"motor": "c" * 40, "destino": "e" * 40}

    snapshot = json.loads(json.dumps(state))
    for verdict in ("FAIL", "DECLARADO"):
        cp._apply_result(
            state,
            state_path,
            "K",
            {"verdict": verdict, "rc": 1 if verdict == "FAIL" else 0, "output": output},
        )
        assert state["head_at_retro"] == snapshot["head_at_retro"]
        assert state["k_cut"] == snapshot["k_cut"]

    for verdict in ("FAIL", "DECLARADO"):
        fresh_path = _state(destino, f"m12-fresh-{verdict.lower()}")
        fresh = cp._new_state(
            destino, motor, f"m12-fresh-{verdict.lower()}", fresh_path
        )
        cp._apply_result(
            fresh,
            fresh_path,
            "K",
            {"verdict": verdict, "rc": 1 if verdict == "FAIL" else 0, "output": output},
        )
        assert fresh["head_at_retro"] == {"motor": None, "destino": None}
        assert fresh["k_cut"] == {"motor": None, "destino": None}

    mismatch_path = _state(destino, "m12-mismatch")
    mismatch = cp._new_state(destino, motor, "m12-mismatch", mismatch_path)
    mismatch_output = (
        f"HEAD_AT_RETRO motor={'a' * 40} destino={'b' * 40}\n"
        f"K_CUT motor={'c' * 40} destino={'b' * 40}\n"
    )
    assert cp._parse_k_cuts(mismatch_output) is None
    cp._apply_result(
        mismatch,
        mismatch_path,
        "K",
        {"verdict": "GREEN", "rc": 0, "output": mismatch_output},
    )
    assert mismatch["head_at_retro"] == {"motor": None, "destino": None}
    assert mismatch["k_cut"] == {"motor": None, "destino": None}

    invalid = json.loads(json.dumps(state))
    cp._apply_result(
        state,
        state_path,
        "K",
        {
            "verdict": "GREEN",
            "rc": 0,
            "output": f"HEAD_AT_RETRO motor={'f' * 40} destino={'1' * 40}\n",
        },
    )
    assert state["head_at_retro"] == invalid["head_at_retro"]
    assert state["k_cut"] == invalid["k_cut"]

    bridge_state_path = _state(destino, "m12-bridge")
    bridge_state = cp._new_state(destino, motor, "m12-bridge", bridge_state_path)
    real_output = _real_retro_guard_output(tmp_path / "real-guard")
    cp._apply_result(
        bridge_state,
        bridge_state_path,
        "K",
        {"verdict": "GREEN", "rc": 0, "output": real_output},
    )
    parsed = cp._parse_k_cuts(real_output)
    assert parsed is not None
    assert bridge_state["head_at_retro"] == parsed
    assert bridge_state["k_cut"] == parsed


def test_wot239e_m18_revert_routes_k_to_validated_declaration(tmp_path):
    motor, destino = _context(tmp_path / "m18")
    missing_motor = tmp_path / "m18" / "missing-motor"
    missing_motor.mkdir()
    state_path = _state(destino, "m18")
    state = cp._new_state(destino, missing_motor, "m18", state_path)
    state["sha_by_repo"]["motor"] = _git(motor, "rev-parse", "HEAD")
    context = cp._make_context(destino, missing_motor, "m18", state_path)

    absent = cp._declared_phase_result("K", context, state)
    assert absent["verdict"] == "NO_VERIFICABLE"

    _write_phase_declaration(
        destino,
        "m18",
        "K",
        state["sha_by_repo"]["motor"],
    )
    declared = cp._declared_phase_result("K", context, state)
    assert declared["verdict"] == "DECLARADO"
    assert cp._is_satisfied(declared, "K") is True


def test_m64_state_windows_prove_k_ps_pp_order_per_repo(tmp_path, monkeypatch):
    _motor, _destino, result = _production_run(tmp_path, "m64", monkeypatch)
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    k_finished = _phase_window(data, "K")[1]
    for repo in ("motor", "destino"):
        ps_finished = _parse_timestamp(data["phases"]["PS"][repo]["finished_at"])
        pp_finished = _parse_timestamp(data["phases"]["PP"][repo]["finished_at"])
        assert k_finished < ps_finished < pp_finished


def test_m65_destination_commit_preserves_motor_presuite_and_phase_windows(
    tmp_path, monkeypatch
):
    motor, destino, result = _production_run(tmp_path, "m65", monkeypatch)
    before = json.loads(result.state_path.read_text(encoding="utf-8"))
    _commit(destino, "destination change")
    resumed = _resume_production(motor, destino, "m65")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))

    for phase in ("K", "L1"):
        assert after["phases"][phase] == before["phases"][phase]
    assert after["phases"]["P"] != before["phases"]["P"]
    assert after["phases"]["S"] != before["phases"]["S"]
    assert after["phases"]["PS"]["motor"] == before["phases"]["PS"]["motor"]
    assert after["phases"]["PP"]["motor"] == before["phases"]["PP"]["motor"]
    for phase in ("PS", "PP"):
        old_finished = _parse_timestamp(
            before["phases"][phase]["destino"]["finished_at"]
        )
        new_started = _parse_timestamp(after["phases"][phase]["destino"]["started_at"])
        assert new_started > old_finished
    motor_ps_finished = _parse_timestamp(after["phases"]["PS"]["motor"]["finished_at"])
    suite_started = _phase_window(after, "S")[0]
    assert motor_ps_finished < suite_started


def test_m66_timestamps_have_timezone_and_docstring_declares_contract(
    tmp_path, monkeypatch
):
    _motor, _destino, result = _production_run(tmp_path, "m66", monkeypatch)
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    values = []
    for phase in cp.PHASE_ORDER:
        values.extend(
            [data["phases"][phase]["started_at"], data["phases"][phase]["finished_at"]]
        )
    for repo in ("motor", "destino"):
        values.extend(
            [
                data["phases"]["PS"][repo]["started_at"],
                data["phases"]["PS"][repo]["finished_at"],
            ]
        )
    assert len(values) == 20
    assert all(_parse_timestamp(value).tzinfo is not None for value in values)
    assert "started_at" in cp.__doc__
    assert "finished_at" in cp.__doc__
    assert "last-run.json" in cp.__doc__


def test_m68_motor_commit_invalidates_both_presuite_repos(tmp_path, monkeypatch):
    motor, destino, result = _production_run(tmp_path, "m68-motor", monkeypatch)
    before = json.loads(result.state_path.read_text(encoding="utf-8"))
    _commit(motor, "motor change")
    resumed = _resume_production(motor, destino, "m68-motor")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    for repo in ("motor", "destino"):
        assert _parse_timestamp(
            after["phases"]["PS"][repo]["started_at"]
        ) > _parse_timestamp(before["phases"]["PS"][repo]["finished_at"])


def test_m68_destination_remote_only_invalidates_destination(tmp_path, monkeypatch):
    motor, destino, remotes = _remote_repositories(tmp_path)
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m68-remote-destino",
        phase_runner=_production_runner,
    )
    before = json.loads(result.state_path.read_text(encoding="utf-8"))
    _advance_remote(tmp_path, remotes["destino"], "m68-destino")
    resumed = _resume_production(motor, destino, "m68-remote-destino")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    assert after["phases"]["PS"]["motor"] == before["phases"]["PS"]["motor"]
    assert _parse_timestamp(
        after["phases"]["PS"]["destino"]["started_at"]
    ) > _parse_timestamp(before["phases"]["PS"]["destino"]["finished_at"])


def test_m68_motor_remote_same_sha_invalidates_motor_only(tmp_path, monkeypatch):
    motor, destino, remotes = _remote_repositories(tmp_path)
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m68-remote-motor",
        phase_runner=_production_runner,
    )
    before = json.loads(result.state_path.read_text(encoding="utf-8"))
    _advance_remote(tmp_path, remotes["motor"], "m68-motor")
    resumed = _resume_production(motor, destino, "m68-remote-motor")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    assert _parse_timestamp(
        after["phases"]["PS"]["motor"]["started_at"]
    ) > _parse_timestamp(before["phases"]["PS"]["motor"]["finished_at"])
    assert after["phases"]["PS"]["destino"] == before["phases"]["PS"]["destino"]


def test_d60_real_state_has_all_phase_and_repo_windows(tmp_path, monkeypatch):
    _motor, _destino, result = _production_run(tmp_path, "d60", monkeypatch)
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert (
        sum(
            "started_at" in data["phases"][phase]
            and "finished_at" in data["phases"][phase]
            for phase in cp.PHASE_ORDER
        )
        == 8
    )
    assert (
        sum(
            "started_at" in data["phases"][phase][repo]
            and "finished_at" in data["phases"][phase][repo]
            for phase in ("PS", "PP")
            for repo in ("motor", "destino")
        )
        == 4
    )
    assert all(
        _phase_window(data, left)[1] <= _phase_window(data, right)[0]
        for left, right in zip(cp.PHASE_ORDER, cp.PHASE_ORDER[1:], strict=False)
    )


def _write_recording_presuite(motor: Path, *, marker: Path | None = None) -> None:
    path = motor / "scripts" / "flight" / "check_presuite.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    marker_literal = repr(str(marker)) if marker is not None else "None"
    path.write_text(
        textwrap.dedent(
            f"""
            import json
            import subprocess
            import sys
            from pathlib import Path

            args = sys.argv[1:]
            def value(name):
                return args[args.index(name) + 1]

            state_path = Path(value('--state-json'))
            repo_root = Path(value('--repo-root'))
            head = subprocess.run(
                ['git', 'rev-parse', 'HEAD'],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            call = {{
                'phase': value('--phase'),
                'repo': value('--repo'),
                'sha': value('--sha'),
                'head': head,
            }}
            with (state_path.parent / 'presuite-calls.jsonl').open(
                'a', encoding='utf-8'
            ) as handle:
                handle.write(json.dumps(call) + '\\n')
            marker = {marker_literal}
            if marker is not None and Path(marker).exists():
                print('VERDICT: FAIL')
                raise SystemExit(1)
            print('VERDICT: GREEN')
            """
        ),
        encoding="utf-8",
    )


def _recorded_calls(state_path: Path) -> list[dict[str, str]]:
    return [
        json.loads(line)
        for line in (state_path.parent / "presuite-calls.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]


def test_wot_555_t1_empty_invalidated_repos_preserves_green_presuite(
    tmp_path, monkeypatch
):
    motor, destino, result = _production_run(tmp_path, "wot-555-t1", monkeypatch)
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    calls_path.write_text("", encoding="utf-8")
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    state["invalidated_repos"] = []
    context = cp._make_context(destino, motor, "wot-555-t1", result.state_path)
    previous = {
        phase: {repo: state["phases"][phase][repo] for repo in ("motor", "destino")}
        for phase in ("PS", "PP")
    }

    for phase in ("PS", "PP"):
        phase_result = cp._default_phase(phase, context, state)
        assert phase_result["repos"] == previous[phase]

    assert _recorded_calls(result.state_path) == []


@pytest.mark.parametrize(
    "invalidated_repos",
    [pytest.param("absent", id="key-absent"), pytest.param(None, id="none")],
)
def test_wot_555_t2_absent_or_none_reexecutes_both_repos(
    tmp_path, monkeypatch, invalidated_repos
):
    motor, destino, result = _production_run(
        tmp_path, f"wot-555-t2-{invalidated_repos}", monkeypatch
    )
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    if invalidated_repos == "absent":
        state.pop("invalidated_repos", None)
    else:
        state["invalidated_repos"] = invalidated_repos
    context = cp._make_context(
        destino, motor, f"wot-555-t2-{invalidated_repos}", result.state_path
    )

    for phase in ("PS", "PP"):
        calls_path.write_text("", encoding="utf-8")
        cp._default_phase(phase, context, state)
        calls = _recorded_calls(result.state_path)
        assert len(calls) == 2
        assert {call["repo"] for call in calls} == {"motor", "destino"}


def test_wot_555_t3_invalidated_destination_reexecutes_only_destination(
    tmp_path, monkeypatch
):
    motor, destino, result = _production_run(tmp_path, "wot-555-t3", monkeypatch)
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    state["invalidated_repos"] = ["destino"]
    context = cp._make_context(destino, motor, "wot-555-t3", result.state_path)

    for phase in ("PS", "PP"):
        preserved_motor = state["phases"][phase]["motor"]
        calls_path.write_text("", encoding="utf-8")
        phase_result = cp._default_phase(phase, context, state)
        calls = _recorded_calls(result.state_path)
        assert len(calls) == 1
        assert calls[0]["repo"] == "destino"
        assert phase_result["repos"]["motor"] == preserved_motor


def test_wot_555_t3b_non_green_motor_reexecutes_even_when_not_invalidated(
    tmp_path, monkeypatch
):
    motor, destino, result = _production_run(tmp_path, "wot-555-t3b", monkeypatch)
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    state["invalidated_repos"] = ["destino"]
    for phase in ("PS", "PP"):
        state["phases"][phase]["motor"]["verdict"] = "FAIL"
        state["phases"][phase]["motor"]["rc"] = 1
    context = cp._make_context(destino, motor, "wot-555-t3b", result.state_path)

    for phase in ("PS", "PP"):
        calls_path.write_text("", encoding="utf-8")
        cp._default_phase(phase, context, state)
        calls = _recorded_calls(result.state_path)
        assert len(calls) == 2
        assert {call["repo"] for call in calls} == {"motor", "destino"}


def test_wot_555_t4_preserves_without_changes_and_tracks_remote(tmp_path, monkeypatch):
    motor, destino, result = _production_run(tmp_path, "wot-555-t4", monkeypatch)
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    before = {
        phase: {repo: state["phases"][phase][repo] for repo in ("motor", "destino")}
        for phase in ("PS", "PP")
    }
    cp._atomic_write_json(result.state_path, state)
    calls_path.write_text("", encoding="utf-8")

    resumed = _resume_production(motor, destino, "wot-555-t4")

    assert _recorded_calls(resumed.state_path) == []
    resumed_state = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    assert resumed_state["resume_plan"] == []
    assert {
        repo: resumed_state["phases"]["PS"][repo] for repo in ("motor", "destino")
    } == before["PS"]
    assert {
        repo: resumed_state["phases"]["PP"][repo] for repo in ("motor", "destino")
    } == before["PP"]

    remote_root = tmp_path.parent / "r"
    motor, destino, remotes = _remote_repositories(remote_root)
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="wot-555-t4-remote",
        phase_runner=_production_runner,
    )
    _write_recording_presuite(motor)
    calls_path = result.state_path.parent / "presuite-calls.jsonl"
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    remote_before = {
        phase: {repo: state["phases"][phase][repo] for repo in ("motor", "destino")}
        for phase in ("PS", "PP")
    }
    cp._atomic_write_json(result.state_path, state)
    _advance_remote(remote_root, remotes["destino"], "wot-555-destino")
    calls_path.write_text("", encoding="utf-8")
    state = json.loads(result.state_path.read_text(encoding="utf-8"))
    context = cp._make_context(destino, motor, "wot-555-t4-remote", result.state_path)
    changed_remotes = cp._changed_remotes(state, context)
    state["invalidated_repos"] = sorted(changed_remotes)

    for phase in ("PS", "PP"):
        calls_path.write_text("", encoding="utf-8")
        phase_result = cp._default_phase(phase, context, state)
        calls = _recorded_calls(result.state_path)
        assert len(calls) == 1
        assert calls[0]["repo"] == "destino"
        assert phase_result["repos"]["motor"] == remote_before[phase]["motor"]


@pytest.mark.parametrize("broken_phase", ["K", "L1", "PS", "S", "PP"])
def test_m70_resume_completes_every_missing_phase_after_destination_commit(
    tmp_path, monkeypatch, broken_phase
):
    motor, destino = _context(tmp_path / broken_phase)
    marker = tmp_path / f"{broken_phase}.fail"
    marker.touch()
    _install_production_fixtures(motor)
    _write_recording_presuite(motor, marker=marker)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)

    def runner(phase, context, state):
        if phase == broken_phase and marker.exists():
            return {"verdict": "FAIL", "rc": 1, "output": "marked failure"}
        if phase in {"PS", "PP"}:
            return cp._default_phase(phase, context, state)
        return _green_runner(phase, context, state)

    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=f"m70-{broken_phase}",
        phase_runner=runner,
    )
    assert initial.rc != 0
    assert initial.state["status"] == "BLOCKED"

    marker.unlink()
    _commit(destino, "destination correction")
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=f"m70-{broken_phase}",
        phase_runner=runner,
    )
    data = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    assert resumed.rc == 0
    assert data["status"] == "CERRADO"
    assert all(cp._phase_green(data, phase) for phase in cp.PHASE_ORDER)
    for phase in ("PS", "PP"):
        assert {repo for repo in data["phases"][phase] if repo in cp.REPOS} == set(
            cp.REPOS
        )
        assert all(
            cp._is_green(data["phases"][phase][repo]) for repo in ("motor", "destino")
        )


def test_m70_nested_non_green_repo_blocks_even_with_green_aggregate(tmp_path):
    motor, destino = _context(tmp_path)

    def runner(phase, context, state):
        if phase == "PS":
            return {
                "verdict": "GREEN",
                "rc": 0,
                "output": "aggregate green",
                "repos": {
                    "motor": {"verdict": "GREEN", "rc": 0, "output": "green"},
                    "destino": {"verdict": "FAIL", "rc": 1, "output": "fail"},
                },
            }
        return _green_runner(phase, context, state)

    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m70-nested-fail",
        phase_runner=runner,
    )
    assert result.rc != 0
    assert result.state["status"] == "BLOCKED"
    assert result.state["phases"]["PS"]["verdict"] == "GREEN"
    assert result.state["phases"]["PS"]["destino"]["verdict"] == "FAIL"


def test_m71_destination_sha_refresh_preserves_history_and_stops_second_resume(
    tmp_path, monkeypatch
):
    motor, destino = _context(tmp_path)
    _install_production_fixtures(motor)
    _write_recording_presuite(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m71",
        phase_runner=_production_runner,
    )
    before = json.loads(initial.state_path.read_text(encoding="utf-8"))
    old_ps = before["ps.destino." + before["sha_by_repo"]["destino"]].copy()
    old_pp = before["pp.destino." + before["sha_by_repo"]["destino"]].copy()
    new_sha = _commit(destino, "destination change")

    resumed = _resume_production(motor, destino, "m71")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    calls = [
        item
        for item in _recorded_calls(resumed.state_path)
        if item["repo"] == "destino"
    ]
    assert after["sha_by_repo"]["destino"] == new_sha
    assert [item["sha"] for item in calls[-2:]] == [new_sha, new_sha]
    assert [item["head"] for item in calls[-2:]] == [new_sha, new_sha]
    assert after[f"ps.destino.{new_sha}"]["sha"] == new_sha
    assert after[f"pp.destino.{new_sha}"]["sha"] == new_sha
    assert after[f"ps.destino.{before['sha_by_repo']['destino']}"] == old_ps
    assert after[f"pp.destino.{before['sha_by_repo']['destino']}"] == old_pp

    rollback_count = after["rollback_count"]
    second = _resume_production(motor, destino, "m71")
    assert second.state["resume_plan"] == []
    assert second.state["rollback_count"] == rollback_count


def test_m72_motor_sha_refresh_reaches_ps_s_pp_and_preserves_old_sections(
    tmp_path, monkeypatch
):
    motor, destino = _context(tmp_path)
    _install_production_fixtures(motor)
    _write_recording_presuite(motor)
    verified = []
    monkeypatch.setattr(
        cp, "verify_suite", lambda root, sha, hint: verified.append(sha) or True
    )

    def runner(phase, context, state):
        if phase == "S":
            return cp._default_phase(phase, context, state)
        if phase == "P":
            return _green_runner(phase, context, state)
        return cp._default_phase(phase, context, state)

    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m72",
        phase_runner=runner,
    )
    before = json.loads(initial.state_path.read_text(encoding="utf-8"))
    old_sha = before["sha_by_repo"]["motor"]
    old_ps = before[f"ps.motor.{old_sha}"].copy()
    old_pp = before[f"pp.motor.{old_sha}"].copy()
    new_sha = _commit(motor, "motor change")

    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m72",
        phase_runner=runner,
    )
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    calls = [
        item for item in _recorded_calls(resumed.state_path) if item["repo"] == "motor"
    ]
    assert after["sha_by_repo"]["motor"] == new_sha
    assert [item["sha"] for item in calls[-2:]] == [new_sha, new_sha]
    assert [item["head"] for item in calls[-2:]] == [new_sha, new_sha]
    assert after[f"ps.motor.{new_sha}"]["sha"] == new_sha
    assert after[f"pp.motor.{new_sha}"]["sha"] == new_sha
    assert after[f"ps.motor.{old_sha}"] == old_ps
    assert after[f"pp.motor.{old_sha}"] == old_pp
    assert verified[-1] == new_sha
    assert after["phases"]["S"]["tested_sha"] == new_sha
    assert old_sha not in [item["sha"] for item in calls[-2:]]


@pytest.mark.parametrize("remote_repo", ["motor", "destino"])
def test_m73_remote_refresh_prevents_second_rollback(
    tmp_path, monkeypatch, remote_repo
):
    motor, destino, remotes = _remote_repositories(tmp_path)
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    pipeline = f"m73-{remote_repo}"
    cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=pipeline,
        phase_runner=_production_runner,
    )
    _advance_remote(tmp_path, remotes[remote_repo], remote_repo)
    remote_new = _git(remotes[remote_repo], "rev-parse", "refs/heads/main")
    resumed = _resume_production(motor, destino, pipeline)
    expected = ["PS", "S", "PP", "P", "OB", "L2"]
    assert resumed.state["resume_plan"] == expected
    assert resumed.state["remote_sha_by_repo"][remote_repo] == remote_new
    assert resumed.state["rollback_count"] == 1

    second = _resume_production(motor, destino, pipeline)
    assert second.state["resume_plan"] == []
    assert second.state["rollback_count"] == 1


def test_m74_destination_refresh_preserves_green_motor_sections(tmp_path, monkeypatch):
    motor, destino = _context(tmp_path)
    _install_production_fixtures(motor)
    _write_recording_presuite(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m74",
        phase_runner=_production_runner,
    )
    before = json.loads(initial.state_path.read_text(encoding="utf-8"))
    motor_sha = before["sha_by_repo"]["motor"]
    old_motor_ps = before[f"ps.motor.{motor_sha}"].copy()
    old_motor_pp = before[f"pp.motor.{motor_sha}"].copy()
    destination_sha = _commit(destino, "destination change")

    resumed = _resume_production(motor, destino, "m74")
    after = json.loads(resumed.state_path.read_text(encoding="utf-8"))
    assert after[f"ps.motor.{motor_sha}"] == old_motor_ps
    assert after[f"pp.motor.{motor_sha}"] == old_motor_pp
    assert {repo for repo in after["phases"]["PS"] if repo in cp.REPOS} == set(cp.REPOS)
    assert {repo for repo in after["phases"]["PP"] if repo in cp.REPOS} == set(cp.REPOS)
    assert after["phases"]["PS"]["destino"] == after[f"ps.destino.{destination_sha}"]
    assert after["phases"]["PP"]["destino"] == after[f"pp.destino.{destination_sha}"]
    assert after["reexecuted_repos"]["PS"] == ["destino"]
    assert after["reexecuted_repos"]["PP"] == ["destino"]


def test_m75_completed_green_resume_plan_remains_empty_and_docstring_declares_refresh(
    tmp_path,
):
    motor, destino = _context(tmp_path)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m75",
        phase_runner=_green_runner,
    )
    assert result.state["current_phase"] == "CERRADO"
    assert cp._resume_plan(result.state, set()) == []
    docstring = ast.get_docstring(
        ast.parse(Path(cp.__file__).read_text(encoding="utf-8"))
    )
    assert all(
        marker in docstring
        for marker in (
            "CERRADO",
            "sha_by_repo",
            "remote_sha_by_repo",
            "preserving the other sections",
        )
    )


@pytest.mark.parametrize("label", ["OK", "AVISO", "ACCION", "CIEGO", "NO-APLICA"])
def test_wot252a_indexer_diagnostic_is_additive_to_closed_verdict(
    tmp_path, monkeypatch, label
):
    motor, destino = _context(tmp_path / label)
    calls = []

    def fake_probe():
        calls.append("read")
        return {"label": label, "findings": []}

    monkeypatch.setattr(cp, "read_indexer_registry", fake_probe, raising=False)
    result = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id=f"wot252a-{label}",
        phase_runner=_green_runner,
    )

    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    assert result.rc == 0
    assert data["status"] == "CERRADO"
    assert data["current_phase"] == "CERRADO"
    assert data["diagnostico"]["indexador"] == label
    assert calls == ["read"]


def test_wot252a_close_and_heartbeat_name_same_read_helper():
    close_source = Path(cp.__file__).read_text(encoding="utf-8")
    heartbeat_source = (
        ROOT / "scripts" / "flight" / "flight_stall_check.py"
    ).read_text(encoding="utf-8")
    assert "read_indexer_registry" in close_source
    assert "read_indexer_registry" in heartbeat_source
    assert "diagnostico" in close_source
    assert "indexador" in close_source


# ---------------------------------------------------------------------------
# Infraestructura real de los casos WOT-2026-582a de la fase P.

_P_ANCHOR = "message:p-anchor-582a"
_P_THREAD = "11111111-1111-4111-8111-111111111111"
_P_MESSAGE = "33333333-3333-4333-8333-333333333333"
_P_MESSAGE_2 = "44444444-4444-4444-8444-444444444444"
_P_CREATED = "2026-01-01T00:00:01.000Z"


def _p_build_db(path: Path, rows: list[dict[str, str]]) -> Path:
    """Construye el SQLite minimo que exige ``check_schema`` y ``revalidate``.

    Before: ``path`` es un directorio temporal y ``rows`` son mensajes user.
    During: crea las dos tablas de proyeccion y anade ancla, hilo y candidatos.
    After: devuelve un SQLite autocontenido, sin tocar el almacen real.
    """

    path.mkdir(parents=True, exist_ok=True)
    db = path / "state_synthetic.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
            node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
            default_provider TEXT NOT NULL, runtime_mode TEXT NOT NULL,
            interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
            deleted_at TEXT, payload_json TEXT NOT NULL, provider_instance_id TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads "
        "(thread_id,project_id,title,default_provider,runtime_mode,interaction_mode,"
        "created_at,updated_at,deleted_at,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            _P_THREAD,
            "project-582a",
            "Synthetic thread",
            "synthetic",
            "default",
            "default",
            "2026-01-01T00:00:00.000Z",
            "2026-01-01T00:00:00.000Z",
            None,
            "{}",
        ),
    )

    def insert(
        message_id: str, text: str, *, created_by: str, role: str, created_at: str
    ):
        payload = json.dumps(
            {
                "createdBy": created_by,
                "creationSource": "web",
                "id": message_id,
                "threadId": _P_THREAD,
                "runId": "run:582a",
                "nodeId": "node:582a",
                "role": role,
                "text": text,
                "streaming": False,
                "createdAt": created_at,
                "updatedAt": created_at,
            }
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages "
            "(message_id,thread_id,run_id,node_id,role,streaming,created_at,"
            "updated_at,payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                _P_THREAD,
                "run:582a",
                "node:582a",
                role,
                0,
                created_at,
                created_at,
                payload,
            ),
        )

    insert(
        _P_ANCHOR,
        "peticion sintetica",
        created_by="agent",
        role="assistant",
        created_at="2026-01-01T00:00:00.000Z",
    )
    for row in rows:
        insert(
            row["message_id"],
            row["text"],
            created_by="user",
            role="user",
            created_at=row.get("created_at", _P_CREATED),
        )
    connection.commit()
    connection.close()
    return db


def _p_repositories(tmp_path: Path) -> tuple[Path, Path, dict[str, Path]]:
    """Prepara dos repositorios con bare remoto y un commit local nuevo.

    Before: ``tmp_path`` es un directorio de prueba vacio.
    During: reutiliza la topologia bare existente y anade configuracion Gitleaks
        seguida de un commit que deja HEAD por delante del remoto.
    After: devuelve motor, destino y sus remotos bare reales temporales.
    """

    motor, destino, remotes = _remote_repositories(tmp_path)
    for root in (motor, destino):
        (root / ".gitleaks.toml").write_text(
            'title = "test"\n\n[[rules]]\nid = "synthetic"\n'
            'regex = "SYNTHETIC-[A-Z0-9]+"\nkeywords = ["synthetic"]\n',
            encoding="utf-8",
        )
        _git(root, "add", ".gitleaks.toml")
        _git(
            root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "gitleaks config",
        )
        _commit(root, "local change")
    return motor, destino, remotes


def _p_clean_gitleaks_runner(calls: list[list[str]]):
    """Devuelve un doble limpio y observable para el gate Gitleaks."""

    def runner(args):
        calls.append(list(args))
        if list(args) == ["version"]:
            return 0, "8.30.1\n", ""
        return 0, "", ""

    return runner


def _p_authorize_push(
    root: Path, db_root: Path, message_id: str = _P_MESSAGE
) -> tuple[Path, dict, Path]:
    """Hace un push autorizado real y devuelve DB, contexto y ledger.

    Before: ``root`` tiene HEAD nuevo, remoto bare y configuracion Gitleaks.
    During: reconstruye la frase desde Git, la inserta como mensaje user y
        ejecuta el wrapper con el doble limpio.
    After: exige ``pushed is True`` y devuelve artefactos temporales del caso.
    """

    head = _git(root, "rev-parse", "HEAD")
    context, reason = vua.collect_push_context(root, tested_commit_sha=head)
    assert reason is None and context is not None
    db = _p_build_db(
        db_root, [{"message_id": message_id, "text": context.expected.phrase}]
    )
    calls: list[list[str]] = []
    ledger = vua.PushAuthorityLedger.default(root)
    result = vua.execute_authorized_push(
        context,
        anchor_message_id=_P_ANCHOR,
        db_path=db,
        ledger=ledger,
        gitleaks_runner=_p_clean_gitleaks_runner(calls),
    )
    assert result.pushed is True
    return db, context, ledger.path


def _p_authorize_pair(tmp_path: Path):
    """Autoriza y publica ambos repos con un unico SQLite temporal."""

    motor, destino, remotes = _p_repositories(tmp_path / "repos")
    roots = (("motor", motor, _P_MESSAGE), ("destino", destino, _P_MESSAGE_2))
    contexts = {}
    rows = []
    for name, root, message_id in roots:
        head = _git(root, "rev-parse", "HEAD")
        context, reason = vua.collect_push_context(root, tested_commit_sha=head)
        assert reason is None and context is not None
        contexts[name] = context
        rows.append({"message_id": message_id, "text": context.expected.phrase})
    db = _p_build_db(tmp_path / "db", rows)
    for name, root, _message_id in roots:
        calls: list[list[str]] = []
        result = vua.execute_authorized_push(
            contexts[name],
            anchor_message_id=_P_ANCHOR,
            db_path=db,
            ledger=vua.PushAuthorityLedger.default(root),
            gitleaks_runner=_p_clean_gitleaks_runner(calls),
        )
        assert result.pushed is True
    return motor, destino, remotes, db, contexts


def _p_authorize_existing_pair(
    motor: Path, destino: Path, db_root: Path
) -> tuple[Path, dict[str, vua.PushContext]]:
    """Autoriza los dos repositorios ya creados y conserva sus contextos.

    Before: ``motor`` y ``destino`` tienen HEAD local por delante de sus bare.
    During: inserta las dos frases en un SQLite temporal y ejecuta ambos
        wrappers de push contra sus ledgers temporales.
    After: devuelve el SQLite y los contextos que describen los pushes reales.
    """

    contexts: dict[str, vua.PushContext] = {}
    rows = []
    for name, root, message_id in (
        ("motor", motor, _P_MESSAGE),
        ("destino", destino, _P_MESSAGE_2),
    ):
        head = _git(root, "rev-parse", "HEAD")
        context, reason = vua.collect_push_context(root, tested_commit_sha=head)
        assert reason is None and context is not None
        contexts[name] = context
        rows.append({"message_id": message_id, "text": context.expected.phrase})
    db = _p_build_db(db_root, rows)
    for name, root in (("motor", motor), ("destino", destino)):
        calls: list[list[str]] = []
        result = vua.execute_authorized_push(
            contexts[name],
            anchor_message_id=_P_ANCHOR,
            db_path=db,
            ledger=vua.PushAuthorityLedger.default(root),
            gitleaks_runner=_p_clean_gitleaks_runner(calls),
        )
        assert result.pushed is True
    return db, contexts


def _p_context(motor: Path, destino: Path, state_path: Path) -> cp.PhaseContext:
    """Crea un contexto P con las dos raices temporales."""

    return cp.PhaseContext(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-582a",
        state_path=state_path,
        repo_roots={"motor": motor, "destino": destino},
    )


def _p_state(motor: Path, destino: Path) -> dict:
    """Construye el estado minimo con SHA HEAD, remoto y rama canonicos."""

    return {
        "sha_by_repo": {
            "motor": _git(motor, "rev-parse", "HEAD"),
            "destino": _git(destino, "rev-parse", "HEAD"),
        },
        "remote": "origin",
        "branch": "main",
    }


def _p_records(path: Path) -> list[dict]:
    """Lee el ledger temporal sin consultar ninguna superficie real."""

    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _p_write_records(path: Path, records: list[dict]) -> None:
    """Reemplaza solo el ledger temporal de un caso P."""

    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize("with_record", [False, True])
def test_wot582a_p01_remote_descendant_never_green(tmp_path, monkeypatch, with_record):
    """Un remoto descendiente queda pendiente con o sin CONSUMIDO."""

    motor, destino, remotes = _p_repositories(tmp_path / "p01")
    if with_record:
        db, _context_value, _ledger = _p_authorize_push(
            motor, tmp_path / "p01" / "authorized-db"
        )
        monkeypatch.setenv("T3_STATE_DB", str(db))
    else:
        _git(motor, "push", "origin", "main")
    state = _p_state(motor, destino)
    _advance_remote(tmp_path, remotes["motor"], "p01")
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, state)

    assert result["verdict"] == "NO_VERIFICABLE"
    assert result["repos"]["motor"]["reason"] == "push-pendiente"


@pytest.mark.parametrize("altered", ["none", "repo", "ref", "fullSha"])
def test_wot582a_p05_raw_push_requires_matching_record(tmp_path, monkeypatch, altered):
    """Un registro anterior no casa con un HEAD publicado en crudo."""

    motor, destino, _remotes = _p_repositories(tmp_path / altered)
    if altered == "none":
        db = _p_build_db(tmp_path / altered / "db", [])
        _git(motor, "push", "origin", "main")
    else:
        db, _context_value, ledger_path = _p_authorize_push(
            motor, tmp_path / altered / "authorized-db"
        )
        record = _p_records(ledger_path)[0]
        if altered == "repo":
            record["repo"] = "other"
            _p_write_records(ledger_path, [record])
        elif altered == "ref":
            record["ref"] = "refs/heads/other"
            _p_write_records(ledger_path, [record])
        else:
            _commit(motor, "raw push after authorization")
            _git(motor, "push", "origin", "main")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, _p_state(motor, destino))

    assert result["repos"]["motor"]["reason"] == "push-sin-registro"


def test_wot582a_p06_synthetic_consumed_without_store_message(tmp_path, monkeypatch):
    """Un CONSUMIDO escrito a mano no sustituye al mensaje del almacen."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p06")
    old_remote = _git(motor, "rev-parse", "refs/remotes/origin/main")
    head = _git(motor, "rev-parse", "HEAD")
    _git(motor, "push", "origin", "main")
    db = _p_build_db(tmp_path / "p06-db", [])
    monkeypatch.setenv("T3_STATE_DB", str(db))
    ledger = vua.PushAuthorityLedger.default(motor)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    _p_write_records(
        ledger.path,
        [
            {
                "messageId": _P_MESSAGE,
                "threadId": _P_THREAD,
                "createdAt": _P_CREATED,
                "textSha256": "0" * 64,
                "anchorMessageId": _P_ANCHOR,
                "remoteSha": old_remote,
                "fullSha": head,
                "repo": "motor.bare",
                "ref": "refs/heads/main",
                "state": "CONSUMIDO",
            }
        ],
    )
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, _p_state(motor, destino))

    assert result["repos"]["motor"]["reason"] == "push-autorizacion-no-verificada"
    assert "revalidation-missing" in result["repos"]["motor"]["output"]


@pytest.mark.parametrize(
    "altered, expected",
    [
        ("textSha256", "revalidation-edited"),
        ("threadId", "revalidation-thread"),
        ("createdAt", "revalidation-edited"),
        ("anchorMessageId", "revalidation-anchor-missing"),
        ("messageId", "revalidation-missing"),
        ("N", "revalidation-text"),
        ("remoteSha", "rango-no-ancestro"),
        ("store", "almacen-ilegible"),
    ],
)
def test_wot582a_p07_each_record_mutation_has_named_reason(
    tmp_path, monkeypatch, altered, expected
):
    """Cada mutacion aislada de un CONSUMIDO nombra su rechazo concreto."""

    motor, destino, _remotes, db, contexts = _p_authorize_pair(tmp_path / altered)
    ledger = vua.PushAuthorityLedger.default(motor)
    record = _p_records(ledger.path)[0]
    if altered == "textSha256":
        record["textSha256"] = "0" * 64
    elif altered == "threadId":
        record["threadId"] = "22222222-2222-4222-8222-222222222222"
    elif altered == "createdAt":
        record["createdAt"] = "2026-01-01T00:00:02.000Z"
    elif altered == "anchorMessageId":
        record["anchorMessageId"] = "message:missing"
    elif altered == "messageId":
        record["messageId"] = "55555555-5555-4555-8555-555555555555"
    elif altered == "N":
        record["remoteSha"] = _git(motor, "rev-parse", "HEAD^")
    elif altered == "remoteSha":
        remote_sha = record["remoteSha"]
        tree = _git(motor, "rev-parse", f"{remote_sha}^{{tree}}")
        brother = _git(
            motor,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit-tree",
            tree,
            "-p",
            remote_sha,
            "-m",
            "sibling",
        )
        count = _git(motor, "rev-list", "--count", f"{brother}..{record['fullSha']}")
        assert count == str(contexts["motor"].commit_count)
        record["remoteSha"] = brother
    elif altered == "store":
        monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))
    _p_write_records(ledger.path, [record])
    if altered != "store":
        monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, _p_state(motor, destino))

    assert result["repos"]["motor"]["reason"] == "push-autorizacion-no-verificada"
    assert expected in result["repos"]["motor"]["output"]


@pytest.mark.parametrize("case", ["consumed", "unchanged"])
def test_wot582a_p10_attempt_reconciliation_is_fail_closed(tmp_path, monkeypatch, case):
    """INTENTO se consume solo cuando remoto confirma el HEAD probado."""

    if case == "consumed":
        motor, destino, _remotes, db, _contexts = _p_authorize_pair(tmp_path / case)
        ledger = vua.PushAuthorityLedger.default(motor)
        record = _p_records(ledger.path)[0]
        record["state"] = "INTENTO"
        _p_write_records(ledger.path, [record])
        monkeypatch.setenv("T3_STATE_DB", str(db))
        context = _p_context(motor, destino, tmp_path / "state.json")
        result = cp._default_phase("P", context, _p_state(motor, destino))
        assert result["repos"]["motor"]["verdict"] == "GREEN"
        assert _p_records(ledger.path)[0]["state"] == "CONSUMIDO"
    else:
        motor, destino, _remotes = _p_repositories(tmp_path / case)
        state = _p_state(motor, destino)
        old_remote = _git(motor, "rev-parse", "refs/remotes/origin/main")
        ledger = vua.PushAuthorityLedger.default(motor)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "messageId": _P_MESSAGE,
            "threadId": _P_THREAD,
            "createdAt": _P_CREATED,
            "textSha256": "0" * 64,
            "anchorMessageId": _P_ANCHOR,
            "remoteSha": old_remote,
            "fullSha": state["sha_by_repo"]["motor"],
            "repo": "motor.bare",
            "ref": "refs/heads/main",
            "state": "INTENTO",
        }
        _p_write_records(ledger.path, [record])
        before = ledger.path.read_bytes()
        db = _p_build_db(tmp_path / "db", [{"message_id": _P_MESSAGE, "text": "x"}])
        monkeypatch.setenv("T3_STATE_DB", str(db))
        context = _p_context(motor, destino, tmp_path / "state.json")
        result = cp._default_phase("P", context, state)
        assert result["repos"]["motor"]["reason"] == "push-pendiente"
        assert ledger.path.read_bytes() == before


def test_wot582a_p11_single_published_repo_is_not_aggregate_green(
    tmp_path, monkeypatch
):
    """Un solo repo publicado no abre el agregado P."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p11")
    db, _context_value, _ledger = _p_authorize_push(motor, tmp_path / "db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, _p_state(motor, destino))

    assert result["verdict"] == "NO_VERIFICABLE"
    assert result["repos"]["motor"]["verdict"] == "GREEN"
    assert result["repos"]["destino"]["reason"] == "push-pendiente"


def test_wot582a_p12_first_consumed_failure_does_not_hide_second(tmp_path, monkeypatch):
    """P recorre todos los CONSUMIDO y conserva el primero que revalida."""

    motor, destino, _remotes, db, _contexts = _p_authorize_pair(tmp_path / "p12")
    ledger = vua.PushAuthorityLedger.default(motor)
    valid = _p_records(ledger.path)[0]
    _p_write_records(
        ledger.path, [{**valid, "anchorMessageId": "message:missing"}, valid]
    )
    monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, _p_state(motor, destino))

    assert result["repos"]["motor"]["verdict"] == "GREEN"
    assert result["repos"]["motor"]["message_id"] == valid["messageId"]


@pytest.mark.parametrize("case", ["remote", "ledger", "conflict"])
def test_wot582a_p15_infrastructure_and_conflict_reasons(tmp_path, monkeypatch, case):
    """P nombra remoto/ledger ilegible y marca P_CONFLICTO como FAIL."""

    motor, destino, _remotes = _p_repositories(tmp_path / case)
    state = _p_state(motor, destino)
    if case == "remote":
        _git(
            motor,
            "remote",
            "set-url",
            "origin",
            str(tmp_path / case / "missing-origin.git"),
        )
    else:
        ledger = vua.PushAuthorityLedger.default(motor)
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        if case == "ledger":
            ledger.path.write_text("not-json\n", encoding="utf-8")
        else:
            _p_write_records(
                ledger.path,
                [
                    {
                        "repo": "motor.bare",
                        "ref": "refs/heads/main",
                        "fullSha": state["sha_by_repo"]["motor"],
                        "state": "P_CONFLICTO",
                    }
                ],
            )
    db = _p_build_db(tmp_path / "db", [{"message_id": _P_MESSAGE, "text": "x"}])
    monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, state)

    if case == "remote":
        assert result["repos"]["motor"]["reason"] == "push-remoto-ilegible"
    elif case == "ledger":
        assert result["repos"]["motor"]["reason"] == "push-ledger-ilegible"
    else:
        assert result["verdict"] == "FAIL"
        assert result["repos"]["motor"]["verdict"] == "FAIL"
        assert result["repos"]["motor"]["reason"] == "push-conflicto"


def test_wot582a_p15_incomplete_attempt_is_ignored_without_exception(
    tmp_path, monkeypatch
):
    """Un INTENTO sin messageId no reconcilia ni tumba P."""

    motor, destino, _remotes = _p_repositories(tmp_path / "incomplete")
    _git(motor, "push", "origin", "main")
    state = _p_state(motor, destino)
    ledger = vua.PushAuthorityLedger.default(motor)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    _p_write_records(
        ledger.path,
        [
            {
                "threadId": _P_THREAD,
                "createdAt": _P_CREATED,
                "textSha256": "0" * 64,
                "anchorMessageId": _P_ANCHOR,
                "remoteSha": state["sha_by_repo"]["motor"],
                "fullSha": state["sha_by_repo"]["motor"],
                "repo": "motor.bare",
                "ref": "refs/heads/main",
                "state": "INTENTO",
            }
        ],
    )
    db = _p_build_db(tmp_path / "db", [{"message_id": _P_MESSAGE, "text": "x"}])
    monkeypatch.setenv("T3_STATE_DB", str(db))
    context = _p_context(motor, destino, tmp_path / "state.json")
    result = cp._default_phase("P", context, state)

    assert result["repos"]["motor"]["reason"] == "push-sin-registro"


@pytest.mark.parametrize("bad_repo", ["motor", "destino"])
def test_wot582a_p03_phase_green_requires_both_current_repos(bad_repo):
    """P agregado exige dos repositorios GREEN y sus SHA actuales."""

    shas = {"motor": "a" * 40, "destino": "b" * 40}
    state = {"sha_by_repo": shas, "phases": {}}
    state["phases"]["P"] = {
        "verdict": "GREEN",
        "rc": 0,
        **{
            repo: {"verdict": "GREEN", "rc": 0, "sha": sha}
            for repo, sha in shas.items()
        },
    }
    state["phases"]["P"][bad_repo]["verdict"] = "NO_VERIFICABLE"
    assert cp._phase_green(state, "P") is False

    state["phases"]["P"][bad_repo] = {
        "verdict": "GREEN",
        "rc": 0,
        "sha": "c" * 40,
    }
    assert cp._phase_green(state, "P") is False


def test_wot582a_p02_resume_after_new_motor_commit_blocks_and_drops_p_ob(
    tmp_path, monkeypatch
):
    """Un commit posterior a P invalida P/OB y bloquea la reanudacion."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p02")
    _install_production_fixtures(motor)
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "p02-db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-02",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc == 0
    _commit(motor, "commit after P")
    calls = []

    def resume_runner(phase, context, state):
        calls.append(phase)
        if phase == "PS":
            assert "P" not in state["phases"]
            assert "OB" not in state["phases"]
        if phase == "P":
            return cp._default_phase(phase, context, state)
        return _green_runner(phase, context, state)

    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-02",
        phase_runner=resume_runner,
    )
    assert resumed.rc != 0
    assert resumed.state["status"] == "BLOCKED"
    assert resumed.state["current_phase"] == "P"
    assert calls[:3] == ["PS", "S", "PP"]


def test_wot582a_p04_authorized_wrapper_updates_remote_baselines(tmp_path, monkeypatch):
    """El wrapper propio permite reanudar P y actualiza ambos remotos."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p04")
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-04",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc != 0 and initial.state["current_phase"] == "P"
    state = json.loads(initial.state_path.read_text(encoding="utf-8"))
    state["remote_sha_by_repo"] = {"motor": None, "destino": None}
    cp._atomic_write_json(initial.state_path, state)
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "p04-db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-04",
        phase_runner=cp._default_phase,
    )
    assert resumed.rc == 0
    assert resumed.state["remote_sha_by_repo"] == {
        repo: resumed.state["sha_by_repo"][repo] for repo in cp.REPOS
    }
    assert resumed.state["invalidated_repos"] == []


def test_wot582a_p08_authorized_resume_skips_ps_s_pp(tmp_path, monkeypatch):
    """P autorizado reanuda solo P, OB y L2 sin rehacer fases previas."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p08")
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-08",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc != 0
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "p08-db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    calls = []

    def runner(phase, context, state):
        calls.append(phase)
        return cp._default_phase(phase, context, state)

    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-08",
        phase_runner=runner,
    )
    assert resumed.rc == 0
    assert calls == ["P", "OB", "L2"]
    assert resumed.state["reexecuted_repos"] == {}


def test_wot582a_p09_foreign_remote_change_invalidates_only_destination(
    tmp_path, monkeypatch
):
    """Un avance remoto ajeno registra exactamente el repo afectado."""

    motor, destino, remotes = _remote_repositories(tmp_path / "p09")
    _install_production_fixtures(motor)
    _commit(destino, "own unpublished destination head")
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-09",
        phase_runner=_production_runner,
    )
    assert initial.rc == 0
    _advance_remote(tmp_path / "p09", remotes["destino"], "p09-destino")
    calls = []
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-09",
        phase_runner=lambda phase, context, state: (
            calls.append(phase) or _green_runner(phase, context, state)
        ),
    )
    assert resumed.rc == 0
    assert resumed.state["invalidated_repos"] == ["destino"]
    assert calls[:3] == ["PS", "S", "PP"]


def test_wot582a_p13_templates_use_both_roots_and_main_reports_blocked(
    tmp_path, monkeypatch
):
    """P emite plantillas para ambos repos y main conserva su diagnostico."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p13")
    state_path = tmp_path / "p-582a" / "state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_bytes(b"{}")
    (state_path.parent / "HOJA_MEMORIA.md").write_bytes(
        b"pipeline: p-582a\nlecciones: 1\ntexto\n"
    )
    context = _p_context(motor, destino, state_path)
    result = cp._default_phase("P", context, _p_state(motor, destino))
    assert str(motor) in result["output"]
    assert str(destino) in result["output"]
    assert result["output"].count("--tested-commit-sha") == 2

    source = cp.subprocess.Popen
    seen = []

    class SpyPopen(source):
        """Registra argv sin sustituir el proceso real de Git."""

        def __init__(self, *args, **kwargs):
            seen.append(list(args[0]))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cp.subprocess, "Popen", SpyPopen)
    cp._default_phase("P", context, _p_state(motor, destino))
    assert any("ls-remote" in argv for argv in seen)
    forbidden = {"push", "--print-phrase", "--check-gates", "--dry-run", "pre-commit"}
    assert all(not any(item in forbidden for item in argv) for argv in seen)
    assert all(
        not any(item.endswith("verify_user_authorization.py") for item in argv)
        for argv in seen
    )
    state = _p_state(motor, destino)
    for repo, root in (("motor", motor), ("destino", destino)):
        assert f'--project-root "{root}"' in result["output"]
        assert f"--tested-commit-sha {state['sha_by_repo'][repo]}" in result["output"]
    assert result["output"].count('"<db>"') == 4
    assert result["output"].count('"<anchor-message-id>"') == 4
    assert result["output"].count('"<environment-id>"') == 4
    assert result["output"].count("--print-phrase") == 2

    state_path = tmp_path / "main-state.json"
    state_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        cp,
        "run_pipeline",
        lambda **kwargs: cp.PipelineResult(
            1,
            state_path,
            {"current_phase": "P", "phases": {"P": {"output": "template-p13"}}},
        ),
    )
    monkeypatch.setattr(cp, "_preflight_run", lambda *_args: None)
    output = io.StringIO()
    with contextlib.redirect_stderr(output):
        rc = cp.main(
            [
                "--project-root",
                str(destino),
                "--motor-root",
                str(motor),
                "--pipeline",
                "p-13-main",
                "run",
            ]
        )
    assert rc != 0
    assert "template-p13" in output.getvalue()


def test_wot582a_p14_real_p_ob_route_closes_after_authorized_push(
    tmp_path, monkeypatch
):
    """La ruta completa bloquea P y luego cierra con P y OB reales."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p14")
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-14",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc != 0
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "p14-db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-14",
        phase_runner=cp._default_phase,
    )
    assert resumed.rc == 0
    assert resumed.state["current_phase"] == "CERRADO"
    assert resumed.state["phases"]["P"]["verdict"] == "GREEN"
    assert resumed.state["phases"]["OB"]["verdict"] == "GREEN"


def test_wot582a_p16_l2_commit_blocks_with_current_motor_reason(tmp_path, monkeypatch):
    """Un commit durante L2 no deja un bloqueo heredado de otra fase."""

    motor, destino, initial = _production_run(tmp_path / "p16", "p-16", monkeypatch)
    state = json.loads(initial.state_path.read_text(encoding="utf-8"))
    state["status"] = "BLOCKED"
    state["current_phase"] = "L2"
    cp._atomic_write_json(initial.state_path, state)
    commit_number = 0

    def committing_runner(phase, context, current):
        nonlocal commit_number
        if phase == "L2":
            commit_number += 1
            _commit(context.motor_root, f"commit during L2 {commit_number}")
        return _green_runner(phase, context, current)

    first = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-16",
        phase_runner=committing_runner,
    )
    assert first.rc != 0
    assert first.state["current_phase"] == "P"
    assert "motor" in first.state["blocked_reason"]

    def second_runner(phase, context, current):
        if phase == "P":
            return cp._default_phase(phase, context, current)
        return _green_runner(phase, context, current)

    second = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-16",
        phase_runner=second_runner,
    )
    assert second.rc != 0
    assert second.state["status"] == "BLOCKED"
    assert second.state["current_phase"] == "P"
    assert second.state["phases"]["P"]["motor"]["verdict"] != "GREEN"
    assert "blocked_reason" not in second.state


def test_wot582a_p17_import_by_path_uses_motor_root_only_for_import(
    tmp_path, monkeypatch
):
    """El subprocess aislado importa el motor y consume INTENTO confirmado."""

    motor, destino, _remotes = _p_repositories(tmp_path / "p17")
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "p17-db")
    ledger = vua.PushAuthorityLedger.default(motor)
    record = _p_records(ledger.path)[0]
    record["state"] = "INTENTO"
    _p_write_records(ledger.path, [record])
    source = textwrap.dedent(
        """
        import importlib.util
        import json
        import sys
        from pathlib import Path
        root = Path(sys.argv[1])
        motor = Path(sys.argv[2])
        destino = Path(sys.argv[3])
        spec = importlib.util.spec_from_file_location("close_by_path", root / "scripts" / "flight" / "close_pipeline.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        state = {"sha_by_repo": {"motor": module._head(motor), "destino": module._head(destino)}, "remote": "origin", "branch": "main"}
        context = module.PhaseContext(destino, root, "p-17", destino / "state.json", {"motor": motor, "destino": destino})
        result = module._default_phase("P", context, state)
        print(json.dumps(result, sort_keys=True))
        """
    )
    away = tmp_path / "away"
    away.mkdir()
    completed = subprocess.run(
        [sys.executable, "-I", "-c", source, str(ROOT), str(motor), str(destino)],
        cwd=away,
        env={**os.environ, "T3_STATE_DB": str(db), "PYTHONIOENCODING": "utf-8"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["repos"]["motor"]["verdict"] == "GREEN"
    assert _p_records(ledger.path)[0]["state"] == "CONSUMIDO"


@pytest.mark.parametrize("case", ["blocked", "head", "foreign", "own", "none"])
def test_wot582a_p20_resume_invalidation_matrix(tmp_path, monkeypatch, case):
    """La reanudacion distingue bloqueo, HEAD, remoto ajeno, push propio y nada."""

    if case == "blocked":
        motor, destino, initial = _production_run(
            tmp_path / case, "p-20-blocked", monkeypatch
        )
        state = json.loads(initial.state_path.read_text(encoding="utf-8"))
        state["status"] = "BLOCKED"
        state["current_phase"] = "L2"
        cp._atomic_write_json(initial.state_path, state)
        calls = []
        resumed = cp.resume_pipeline(
            project_root=destino,
            motor_root=motor,
            pipeline_id="p-20-blocked",
            phase_runner=lambda phase, context, current: (
                calls.append(phase) or _green_runner(phase, context, current)
            ),
        )
        assert resumed.rc == 0
        assert calls[:2] == ["P", "OB"]
        return

    if case in {"head", "foreign", "none"}:
        motor, destino, remotes = _remote_repositories(tmp_path / case)
        _install_production_fixtures(motor)
        monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
        initial = cp.run_pipeline(
            project_root=destino,
            motor_root=motor,
            pipeline_id=f"p-20-{case}",
            phase_runner=_production_runner,
        )
        assert initial.rc == 0
        if case == "head":
            _commit(motor, "new motor head")
        elif case == "foreign":
            _advance_remote(tmp_path / case, remotes["destino"], "p20-foreign")
        calls = []

        def runner(phase, context, current):
            calls.append(phase)
            if phase == "PS":
                assert "P" not in current["phases"]
                assert "OB" not in current["phases"]
            return _green_runner(phase, context, current)

        resumed = cp.resume_pipeline(
            project_root=destino,
            motor_root=motor,
            pipeline_id=f"p-20-{case}",
            phase_runner=runner,
        )
        assert resumed.rc == 0
        if case == "head":
            assert resumed.state["invalidated_repos"] == ["destino", "motor"]
            assert calls == ["PS", "S", "PP", "P", "OB", "L2"]
        elif case == "foreign":
            assert resumed.state["invalidated_repos"] == ["destino"]
            assert calls == ["PS", "S", "PP", "P", "OB", "L2"]
        else:
            assert calls == []
            assert resumed.state["resume_plan"] == []
        return

    motor, destino, _remotes = _p_repositories(tmp_path / "own")
    _install_production_fixtures(motor)
    db, _contexts = _p_authorize_existing_pair(motor, destino, tmp_path / "own-db")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-20-own",
        phase_runner=_production_runner,
    )
    assert initial.rc == 0
    state = json.loads(initial.state_path.read_text(encoding="utf-8"))
    state["remote_sha_by_repo"]["motor"] = "0" * 40
    cp._atomic_write_json(initial.state_path, state)
    calls = []
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-20-own",
        phase_runner=lambda phase, context, current: (
            calls.append(phase) or _green_runner(phase, context, current)
        ),
    )
    assert resumed.rc == 0
    assert calls == []
    assert resumed.state["resume_plan"] == []


def test_wot582a_m10_p_conflicto_blocks_without_repeating_prior_phases(
    tmp_path, monkeypatch
):
    """P_CONFLICTO remoto bloquea P y no repite PS/S/PP."""

    motor, destino, _remotes = _p_repositories(tmp_path / "m10")
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m-10",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc != 0
    state = initial.state
    ledger = vua.PushAuthorityLedger.default(motor)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    _p_write_records(
        ledger.path,
        [
            {
                "messageId": _P_MESSAGE,
                "threadId": _P_THREAD,
                "createdAt": _P_CREATED,
                "textSha256": "0" * 64,
                "anchorMessageId": _P_ANCHOR,
                "remoteSha": _git(motor, "rev-parse", "refs/remotes/origin/main"),
                "fullSha": state["sha_by_repo"]["motor"],
                "repo": "motor.bare",
                "ref": "refs/heads/main",
                "state": "P_CONFLICTO",
            }
        ],
    )
    calls = []
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m-10",
        phase_runner=lambda phase, context, current: (
            calls.append(phase) or cp._default_phase(phase, context, current)
        ),
    )
    assert resumed.rc != 0
    assert calls == ["P"]
    assert resumed.state["phases"]["P"]["motor"]["reason"] == "push-conflicto"


def test_wot582a_m11_intento_unchanged_is_pending_and_ledger_stays_identical(
    tmp_path, monkeypatch
):
    """INTENTO con remoto sin cambios queda pendiente sin reescritura."""

    motor, destino, _remotes = _p_repositories(tmp_path / "m11")
    _install_production_fixtures(motor)
    monkeypatch.setattr(cp, "verify_suite", lambda *args: True)
    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m-11",
        phase_runner=lambda phase, context, state: (
            _green_runner(phase, context, state)
            if phase == "S"
            else cp._default_phase(phase, context, state)
        ),
    )
    assert initial.rc != 0
    state = initial.state
    ledger = vua.PushAuthorityLedger.default(motor)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    old_remote = _git(motor, "rev-parse", "refs/remotes/origin/main")
    _p_write_records(
        ledger.path,
        [
            {
                "messageId": _P_MESSAGE,
                "threadId": _P_THREAD,
                "createdAt": _P_CREATED,
                "textSha256": "0" * 64,
                "anchorMessageId": _P_ANCHOR,
                "remoteSha": old_remote,
                "fullSha": state["sha_by_repo"]["motor"],
                "repo": "motor.bare",
                "ref": "refs/heads/main",
                "state": "INTENTO",
            }
        ],
    )
    before = ledger.path.read_bytes()
    calls = []
    resumed = cp.resume_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m-11",
        phase_runner=lambda phase, context, current: (
            calls.append(phase) or cp._default_phase(phase, context, current)
        ),
    )
    assert resumed.rc != 0
    assert calls == ["P"]
    assert resumed.state["phases"]["P"]["motor"]["reason"] == "push-pendiente"
    assert ledger.path.read_bytes() == before


def _cleanup_422b(path: Path) -> None:
    """Remove a temporary Git repository, including read-only Git objects.

    Before: ``path`` is an exact temporary sandbox owned by one test.
    During: retry failed removals after restoring write permission on the
        object reported by ``shutil.rmtree``.
    After: return after the sandbox has been removed when it existed.
    """

    def onerror(function, name, _exc_info):
        """Restore permission and retry one failed removal."""
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if path.exists():
        shutil.rmtree(path, onerror=onerror)


def _make_422b_conforming_motor(motor: Path | None = None) -> tuple[Path, Path]:
    """Create one short detached motor repository with the Manager marker.

    Before: the preflight needs one real Git repository with its role helper
        committed and its TURN projection ignored by Git.
    During: initialize one repository, commit the ignore file and helper, detach
        HEAD, and only then write ``TURN.md``.
    After: return ``(sandbox, motor)``; the caller owns cleanup.
    """
    short_base = Path(Path.cwd().anchor) / "w"
    try:
        short_base.mkdir(parents=True, exist_ok=True)
        sandbox = Path(tempfile.mkdtemp(prefix="p422b-", dir=short_base))
    except OSError as exc:
        pytest.skip(f"no se pudo crear base corta para 422b: {exc}")
    checkout = sandbox / "m" if motor is None else motor
    checkout.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
    )
    (checkout / ".gitignore").write_text(
        ".agent/collaboration/\n__pycache__/\n", encoding="utf-8"
    )
    manager = checkout / "scripts" / "check_manager_role_for_suite.py"
    manager.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "check_manager_role_for_suite.py", manager)
    subprocess.run(
        ["git", "add", ".gitignore", "scripts"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "conforming motor",
        ],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "--detach"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
    )
    turn = checkout / ".agent" / "collaboration" / "TURN.md"
    turn.parent.mkdir(parents=True, exist_ok=True)
    turn.write_text("| **ROL** | **MANAGER** |\n", encoding="utf-8")
    return sandbox, checkout


def test_422b_f07_conforming_motor_creates_state(tmp_path: Path, monkeypatch) -> None:
    """Before: a detached clean Manager motor passes preflight. During: run. After: state exists."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    sandbox, motor = _make_422b_conforming_motor()
    project = tmp_path / "destino"
    try:
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            cp.main(
                [
                    "--project-root",
                    str(project),
                    "--motor-root",
                    str(motor),
                    "--pipeline",
                    "p-422b-green",
                    "run",
                ]
            )
        assert _state(project, "p-422b-green").is_file()
        assert "PREFLIGHT" not in output.getvalue()
    finally:
        if str(Path.cwd()).startswith(str(sandbox)):
            monkeypatch.chdir(tmp_path)
        _cleanup_422b(sandbox)
        assert not sandbox.exists()


@pytest.mark.parametrize(
    "failure,cause",
    [
        ("path-too-long", "path-too-long"),
        ("not-detached", "not-detached-worktree"),
        ("dirty", "delivery-tree-invalid: dirty"),
        ("marker-absent", "marker absent"),
        ("builder-role", "ROL='BUILDER'"),
        ("head-unreadable", "motor-head-unreadable"),
    ],
)
def test_422b_f07_preflight_failures_create_nothing(  # noqa: C901
    tmp_path: Path, monkeypatch, failure: str, cause: str
) -> None:
    """Before: one preflight invariant is broken. During: call run. After: rc2 and no state directory."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    sandbox: Path | None = None
    extra: Path | None = None
    if failure == "head-unreadable":
        short_base = Path(Path.cwd().anchor) / "w"
        try:
            short_base.mkdir(parents=True, exist_ok=True)
            sandbox = Path(tempfile.mkdtemp(prefix="p422b-", dir=short_base))
        except OSError as exc:
            pytest.skip(f"no se pudo crear base corta para 422b: {exc}")
        motor = sandbox / "m"
        motor.mkdir()
        subprocess.run(
            ["git", "init", "-q", "-b", "main"],
            cwd=motor,
            check=True,
            capture_output=True,
            text=True,
        )
    elif failure == "path-too-long":
        motor = tmp_path / ("m" + "x" * 60)
        sandbox, extra = _make_422b_conforming_motor(motor)
    else:
        sandbox, motor = _make_422b_conforming_motor()
        if failure == "not-detached":
            subprocess.run(
                ["git", "checkout", "main"],
                cwd=motor,
                check=True,
                capture_output=True,
                text=True,
            )
        elif failure == "dirty":
            (motor / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        elif failure == "marker-absent":
            (motor / ".agent" / "collaboration" / "TURN.md").unlink()
        else:
            (motor / ".agent" / "collaboration" / "TURN.md").write_text(
                "| **ROL** | **BUILDER** |\n", encoding="utf-8"
            )
    project = tmp_path / "destino"
    pipeline = f"p-422b-{failure}"
    try:
        if failure == "path-too-long":
            monkeypatch.chdir(motor)
            motor_arg = "."
        else:
            motor_arg = str(motor)
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            rc = cp.main(
                [
                    "--project-root",
                    str(project),
                    "--motor-root",
                    motor_arg,
                    "--pipeline",
                    pipeline,
                    "run",
                ]
            )
        assert rc == 2
        assert "PREFLIGHT: " in output.getvalue()
        assert cause in output.getvalue()
        assert not (
            project / ".agent" / "runtime" / "pipeline_close" / pipeline
        ).exists()
    finally:
        if str(Path.cwd()).startswith(str(motor)):
            monkeypatch.chdir(tmp_path)
        if extra is not None:
            _cleanup_422b(extra)
        if sandbox is not None:
            _cleanup_422b(sandbox)
            assert not sandbox.exists()


def test_422b_f08_preflight_uses_sibling_rules(tmp_path: Path, monkeypatch) -> None:
    """Before: a copied checker changes its path rule. During: load both modules. After: only the copy rejects."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    sandbox, motor = _make_422b_conforming_motor()
    copy_root = tmp_path / "copia"
    try:
        shutil.copytree(
            ROOT / "scripts" / "flight",
            copy_root / "scripts" / "flight",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        copied_check = copy_root / "scripts" / "flight" / "check_presuite.py"
        content = copied_check.read_text(encoding="utf-8")
        assert content.count("> 53:") == 1
        copied_check.write_text(content.replace("> 53:", "> 5:", 1), encoding="utf-8")
        copied_close = copy_root / "scripts" / "flight" / "close_pipeline.py"
        spec = importlib.util.spec_from_file_location(
            "close_pipeline_422b_copy", copied_close
        )
        assert spec is not None and spec.loader is not None
        copied = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = copied
        spec.loader.exec_module(copied)
        with pytest.raises(copied.ClosePipelineError, match="path-too-long"):
            copied._preflight_run(motor)
        cp._preflight_run(motor)
    finally:
        _cleanup_422b(sandbox)
        assert not sandbox.exists()


def test_422b_f08_resume_keeps_its_route(tmp_path: Path, monkeypatch) -> None:
    """Before: a pipeline is blocked at PS. During: resume without run preflight. After: PS reaches the real guard."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    motor, destino = _context(tmp_path)

    def phase_runner(phase, _context_value, _state_value):
        """Return an initial PS failure distinct from the resumed real guard."""
        if phase in {"K", "L1"}:
            return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN"}
        if phase == "PS":
            return {
                "verdict": "FAIL",
                "rc": 1,
                "output": "PS: FAIL",
                "repos": {
                    "motor": {"verdict": "FAIL", "rc": 1, "reason": "ensayo-inicial"}
                },
            }
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN"}

    initial = cp.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="p-422b-resume",
        phase_runner=phase_runner,
    )
    assert initial.rc != 0
    output = io.StringIO()
    with contextlib.redirect_stderr(output):
        cp.main(
            [
                "--project-root",
                str(destino),
                "--motor-root",
                str(motor),
                "--pipeline",
                "p-422b-resume",
                "resume",
            ]
        )
    state = json.loads(_state(destino, "p-422b-resume").read_text(encoding="utf-8"))
    assert state["phases"]["PS"]["motor"]["reason"] == "guard-absent"
    assert "PREFLIGHT" not in output.getvalue()


def test_422b_f15_real_oserror_returns_127_at_each_call_site(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: process starts fail with real OS errors. During: use wrappers. After: all return 127."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    motor, destino = _context(tmp_path / "e15")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e15")
    git_result = cp._git(motor / "no-existe", "rev-parse", "HEAD")
    monkeypatch.setattr(sys, "executable", str(motor / "no-python.exe"))
    guard = cp._run_guard(
        name="check_retro_p13.py", phase="K", context=context, state={}
    )
    presuite = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=motor,
        motor_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )
    assert git_result[0] == 127 and (
        "WinError" in git_result[2] or "Errno" in git_result[2]
    )
    assert guard["rc"] == 127 and guard["verdict"] == "NO_VERIFICABLE"
    assert "WinError" in guard["output"] or "Errno" in guard["output"]
    assert presuite["rc"] == 127 and presuite["verdict"] == "NO_VERIFICABLE"
    assert "WinError" in presuite["output"] or "Errno" in presuite["output"]


def test_422b_f15_real_interpreter_keeps_guards_green(
    tmp_path: Path, monkeypatch
) -> None:
    """Before: tiny real guard scripts are executable. During: invoke both. After: both stay green."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    motor, destino = _context(tmp_path / "e15-green")
    _write_green_guard(motor, "check_retro_p13.py")
    _write_green_presuite(motor)
    context = _bounded_context(motor, destino, "e15-green")
    guard = cp._run_guard(
        name="check_retro_p13.py", phase="K", context=context, state={}
    )
    presuite = cp._invoke_presuite(
        phase="ps",
        repo="motor",
        repo_root=motor,
        motor_root=motor,
        sha="a" * 40,
        state_path=context.state_path,
    )
    assert guard["rc"] == 0 and guard["verdict"] == "GREEN"
    assert presuite["rc"] == 0 and presuite["verdict"] == "GREEN"


def test_582e_v07_push_templates_require_memory_sheet(tmp_path) -> None:
    """Before: v-07 has two pending pushes and a correctly named close state.
    During: run P first without, then with, the memory sheet.
    After: only the valid run emits two line-1 closure templates; P is unchanged.
    """
    motor, destino, _remotes = _p_repositories(tmp_path / "v07")
    state_path = tmp_path / "v07" / "p-582a" / "state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_bytes(b"{}")
    context = _p_context(motor, destino, state_path)
    state = _p_state(motor, destino)
    state["pipeline_id"] = "p-582a"
    without = cp._default_phase("P", context, state)
    sheet_path = state_path.parent / "HOJA_MEMORIA.md"
    with_sheet = b"pipeline: p-582a\nlecciones: 1\ntexto\n"
    sheet_path.write_bytes(with_sheet)
    with_memory = cp._default_phase("P", context, state)
    assert without["verdict"] == with_memory["verdict"]
    assert without["rc"] == with_memory["rc"]
    assert without["reason"] == with_memory["reason"] == "push-pendiente"
    assert without["repos"] == with_memory["repos"]
    assert without["output"].count("--print-phrase") == 0
    assert without["output"].count("--tested-commit-sha") == 0
    assert without["output"].count("hoja-memoria:") == 1
    assert (
        sum(line.startswith("hoja-memoria:") for line in without["output"].splitlines())
        == 1
    )
    assert str(sheet_path) in without["output"]
    assert "resume:" in without["output"]
    assert with_memory["output"].count("--print-phrase") == 2
    assert (
        sum(line.startswith("1) ") for line in with_memory["output"].splitlines()) == 2
    )
    assert (
        sum(line.startswith("2) ") for line in with_memory["output"].splitlines()) == 2
    )
    assert all(
        f'--cierre "{state_path}"' in line
        for line in with_memory["output"].splitlines()
        if line.startswith("1) ")
    )
    assert all(
        f'--cierre "{state_path}"' not in line
        for line in with_memory["output"].splitlines()
        if line.startswith("2) ")
    )


def test_582e_v08_published_pair_is_green_without_sheet(tmp_path, monkeypatch) -> None:
    """Before: v-08 has two already published and authorized repositories.
    During: run the real P phase without a memory sheet.
    After: P is GREEN with rc 0 and no memory warning.
    """
    motor, destino, _remotes, db, _contexts = _p_authorize_pair(tmp_path / "v08")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    state_path = tmp_path / "v08" / "p-582a" / "state.json"
    state_path.parent.mkdir(parents=True)
    context = _p_context(motor, destino, state_path)
    state = _p_state(motor, destino)
    state["pipeline_id"] = "p-582a"
    result = cp._default_phase("P", context, state)
    assert result["verdict"] == "GREEN"
    assert result["rc"] == 0
    assert "hoja-memoria" not in result["output"]


def _582e_s_red_runner(phase, context, state):
    if phase == "S":
        return {"verdict": "FAIL", "rc": 1, "output": "S: FAIL"}
    return _green_runner(phase, context, state)


@pytest.mark.parametrize(
    "command,has_sheet",
    [("run", False), ("run", True), ("resume", False), ("resume", True)],
    ids=["run_sin-hoja", "run_con-hoja", "resume_sin-hoja", "resume_con-hoja"],
)
def test_582e_v09_s_failure_warns_only_without_sheet(
    tmp_path, monkeypatch, capsys, command, has_sheet
) -> None:
    """Before: v-09 has a real run or resume whose S phase is red.
    During: execute the real pipeline operation with an injected phase runner.
    After: rc is 1, S is blocked, and only the no-sheet case warns.
    """
    motor, destino, _remotes = _p_repositories(tmp_path / command)
    pipeline_id = "p-582e"
    state_path = (
        destino / ".agent" / "runtime" / "pipeline_close" / pipeline_id / "state.json"
    )
    state_path.parent.mkdir(parents=True)
    if has_sheet:
        (state_path.parent / "HOJA_MEMORIA.md").write_bytes(
            b"pipeline: p-582e\nlecciones: 1\ntexto\n"
        )
    real_run = cp.run_pipeline
    real_resume = cp.resume_pipeline

    def run_with_s(**kwargs):
        result = real_run(phase_runner=_582e_s_red_runner, **kwargs)
        result.state["current_phase"] = "S"
        return result

    def resume_with_s(**kwargs):
        result = real_resume(phase_runner=_582e_s_red_runner, **kwargs)
        result.state["current_phase"] = "S"
        return result

    if command == "run":
        monkeypatch.setattr(cp, "_preflight_run", lambda *_args: None)
        monkeypatch.setattr(cp, "run_pipeline", run_with_s)
    else:
        initial = real_run(
            project_root=destino,
            motor_root=motor,
            pipeline_id=pipeline_id,
            phase_runner=_582e_s_red_runner,
        )
        assert initial.rc == 1
        monkeypatch.setattr(
            cp,
            "resume_pipeline",
            resume_with_s,
        )
    rc = cp.main(
        [
            "--project-root",
            str(destino),
            "--motor-root",
            str(motor),
            "--pipeline",
            pipeline_id,
            command,
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert f"{command.upper()} BLOCKED S" in captured.err
    warning = [
        line
        for line in captured.err.splitlines()
        if line.startswith("AVISO hoja-memoria: ")
    ]
    assert len(warning) == (0 if has_sheet else 1)
    if not has_sheet:
        assert str(state_path.parent / "HOJA_MEMORIA.md") in warning[0]


@pytest.mark.parametrize("kind", ["p-green", "success"], ids=["p-green", "success"])
def test_582e_v09_no_warning_when_p_green_or_success(
    tmp_path, monkeypatch, capsys, kind
) -> None:
    """Before: v-09 has either green P or a successful pipeline result.
    During: run main with a deterministic result and no memory sheet.
    After: stderr contains no early memory warning.
    """
    state_path = tmp_path / "p-582e" / "state.json"
    state_path.parent.mkdir(parents=True)
    state = {
        "current_phase": "L2" if kind == "p-green" else "CERRADO",
        "phases": {"P": {"verdict": "GREEN", "rc": 0}} if kind == "p-green" else {},
    }
    result = cp.PipelineResult(1 if kind == "p-green" else 0, state_path, state)
    monkeypatch.setattr(cp, "run_pipeline", lambda **_kwargs: result)
    monkeypatch.setattr(cp, "_preflight_run", lambda *_args: None)
    rc = cp.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "p-582e",
            "run",
        ]
    )
    captured = capsys.readouterr()
    assert rc == result.rc
    assert "hoja-memoria" not in captured.err


def test_582e_v09_missing_authority_warns_without_changing_rc(
    tmp_path, monkeypatch, capsys
) -> None:
    """Before: v-09 cannot load the push authority for a blocked run.
    During: execute main with the real warning path and an ImportError loader.
    After: rc remains 1 and exactly one memory warning is emitted.
    """
    state_path = tmp_path / "p-582e" / "state.json"
    state_path.parent.mkdir(parents=True)
    result = cp.PipelineResult(
        1,
        state_path,
        {"current_phase": "P", "phases": {"P": {"verdict": "FAIL", "rc": 1}}},
    )
    monkeypatch.setattr(cp, "run_pipeline", lambda **_kwargs: result)
    monkeypatch.setattr(cp, "_preflight_run", lambda *_args: None)
    monkeypatch.setattr(
        cp,
        "_load_push_authority",
        lambda *_args: (_ for _ in ()).throw(ImportError("missing")),
    )
    rc = cp.main(
        [
            "--project-root",
            str(tmp_path),
            "--motor-root",
            str(tmp_path),
            "--pipeline",
            "p-582e",
            "run",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    warning = [
        line
        for line in captured.err.splitlines()
        if line.startswith("AVISO hoja-memoria: ")
    ]
    assert len(warning) == 1
    assert "memory-sheet-check-missing" in warning[0]
    assert str(state_path.parent / "HOJA_MEMORIA.md") in warning[0]


def _ob_276d_row(identifier: str = "OD-01", **values: object) -> dict[str, object]:
    """Before: se necesita una fila minima de obligacion diferida.
    During: combina los campos operativos con los valores del caso.
    After: devuelve una fila apta para la barrera OB.
    """
    row: dict[str, object] = {
        "id": identifier,
        "estado": "PENDIENTE",
        "que": "trabajo",
        "condicion_medible": "usuario",
        "backlog_ref": "WOT-2026-276d",
    }
    row.update(values)
    return row


def _write_ob_276d_files(
    destino: Path,
    rows: list[dict[str, object]],
    live: tuple[str, ...] = (),
    archived: tuple[tuple[str, str], ...] = (),
) -> Path:
    """Before: ``destino`` es un destino temporal y ``rows`` el registro deseado.
    During: escribe registro, backlog vivo y archivo con ocho columnas.
    After: devuelve la ruta del registro JSONL creado.
    """
    collaboration = destino / ".agent" / "collaboration"
    archive = collaboration / "_archive"
    records = list(
        (destino / ".agent" / "runtime" / "flight").glob(
            "*/OBLIGACIONES_DIFERIDAS_*.jsonl"
        )
    )
    record = records[0]
    archive.mkdir(parents=True, exist_ok=True)
    record.parent.mkdir(parents=True, exist_ok=True)
    (collaboration / "backlog.md").write_text(
        "\n".join(
            f"| Alta | {ticket} | titulo | scope | pending | - | origen | - |"
            for ticket in live
        )
        + "\n",
        encoding="utf-8",
    )
    (archive / "backlog_done.md").write_text(
        "\n".join(
            f"| Alta | {ticket} | titulo | scope | {status} | - | origen | - |"
            for ticket, status in archived
        )
        + "\n",
        encoding="utf-8",
    )
    record.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return record


def _read_ob_276d_rows(record: Path) -> list[dict[str, object]]:
    """Before: ``record`` contiene JSONL de obligaciones.
    During: lee cada linea no vacia como objeto JSON.
    After: devuelve las filas observables del registro.
    """
    return [
        json.loads(line)
        for line in record.read_text(encoding="utf-8").splitlines()
        if line
    ]


def test_276d_d06_el_ticket_completado_cierra_la_marcada(tmp_path, capsys):
    """Before: dos filas marcadas comparten un ticket archivado completed.
    During: la barrera cierra solo las filas marcadas y se repite.
    After: la primera pasada avisa y la segunda es idempotente y silenciosa.
    """
    _motor, destino, record, context = _ob_context(tmp_path)
    rows = [
        _ob_276d_row(
            "OD-01",
            backlog_ref="WOT-2026-700a",
            cierra_con_ticket="WOT-2026-700a",
            condicion_medible="ticket:WOT-2026-700a",
        ),
        _ob_276d_row("OD-02", backlog_ref="WOT-2026-276d"),
        _ob_276d_row(
            "OD-02",
            estado="EN_CURSO",
            backlog_ref="WOT-2026-700a",
            cierra_con_ticket="WOT-2026-700a",
        ),
    ]
    _write_ob_276d_files(
        destino, rows, ("WOT-2026-276d",), (("WOT-2026-700a", "completed"),)
    )
    before_lines = record.read_bytes().splitlines(keepends=True)
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (result["verdict"], result["rc"]) == ("GREEN", 0), (
        f"d-06 veredicto: {result}"
    )
    written = _read_ob_276d_rows(record)
    after_lines = record.read_bytes().splitlines(keepends=True)
    assert after_lines[1] == before_lines[1], (
        f"d-06 filas: {before_lines[1]!r} {after_lines[1]!r}"
    )
    assert [row["estado"] for row in written] == ["HECHA", "PENDIENTE", "HECHA"], (
        f"d-06 filas: {written}"
    )
    assert written[1] == rows[1], f"d-06 filas: {written}"
    assert all(
        "WOT-2026-700a" in str(row["motivo"]) for row in (written[0], written[2])
    ), f"d-06 filas: {written}"
    assert (
        "OD-01 HECHA" in captured.err
        and "OD-02 HECHA" in captured.err
        and "OD-01 HECHA" in result["output"]
        and "OD-02 HECHA" in result["output"]
    ), f"d-06 aviso: {captured.err} {result['output']}"
    snapshot = record.read_bytes()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (
        (result["verdict"], result["rc"]) == ("GREEN", 0)
        and record.read_bytes() == snapshot
        and captured.err == ""
    ), f"d-06 repetir: {result} {captured.err}"


def test_276d_d06_por_su_ruta(tmp_path):
    """Before: close_pipeline se carga fuera del paquete y sin PYTHONPATH.
    During: un subproceso monta el contexto y llama la barrera por ruta.
    After: la ruta real cierra la fila y emite un veredicto GREEN.
    """
    _motor, destino, record, _context_276d = _ob_context(tmp_path)
    ticket = "WOT-2026-700a"
    _write_ob_276d_files(
        destino,
        [
            _ob_276d_row(
                backlog_ref=ticket,
                cierra_con_ticket=ticket,
                condicion_medible=f"ticket:{ticket}",
            )
        ],
        (),
        ((ticket, "completed"),),
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    script = textwrap.dedent(
        """
        import importlib.util
        import sys
        from pathlib import Path
        root = Path(sys.argv[1])
        path = Path(sys.argv[2])
        sys.path[:] = [item for item in sys.path if not (Path(item or ".") / "scripts").is_dir()]
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location("close_276d", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        context = module.PhaseContext(root, root, "ob", root / "state.json", {})
        result = module._run_obligations_barrier(context, {"cierre_vuelo": False})
        print(result["verdict"])
        """
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(destino), str(cp.__file__)],
        cwd=outside,
        capture_output=True,
        text=True,
        check=False,
        env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
    )
    route_row = _read_ob_276d_rows(record)[0]
    assert (
        result.returncode == 0
        and result.stdout == "GREEN\n"
        and route_row["estado"] == "HECHA"
    ), f"d-06 ruta: stdout={result.stdout} stderr={result.stderr}"


@pytest.mark.parametrize(
    "status",
    ["superseded", "absorbed", "competed", "vivo_y_archivado"],
    ids=["superseded", "absorbed", "mal_escrito", "vivo_y_archivado"],
)
def test_276d_d07_archivado_no_es_hecho(tmp_path, capsys, status):
    """Before: una fila marcada apunta a un ticket archivado no completado.
    During: la barrera mide el estado archivado y conserva la fila.
    After: queda abierta y avisa, salvo si el ticket tambien esta vivo.
    """
    _motor, destino, record, context = _ob_context(tmp_path)
    live = ("WOT-2026-700a",) if status == "vivo_y_archivado" else ()
    _write_ob_276d_files(
        destino,
        [_ob_276d_row(backlog_ref="WOT-2026-700a", cierra_con_ticket="WOT-2026-700a")],
        live,
        (("WOT-2026-700a", "completed"),) if live else (("WOT-2026-700a", status),),
    )
    before = record.read_bytes()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (result["verdict"], result["rc"]) == ("GREEN", 0), (
        f"d-07 veredicto: {result}"
    )
    assert (
        record.read_bytes() == before
        and _read_ob_276d_rows(record)[0]["estado"] == "PENDIENTE"
    ), f"d-07 abierta: {record.read_bytes()}"
    if live:
        assert captured.err == "", f"d-07 aviso: {captured.err}"
    else:
        assert captured.err.count("OD-01 sigue abierta") == 1 and (
            "OD-01 sigue abierta" in result["output"]
        ), f"d-07 aviso: {captured.err}"


def test_276d_d08_sin_marca_no_cierra_y_avisa(tmp_path, capsys):
    """Before: referencias de backlog no llevan la marca de resolucion.
    During: la barrera solo comprueba sus estados y no invoca el escritor.
    After: conserva bytes y avisa de las referencias no vivas.
    """
    _motor, destino, record, context = _ob_context(tmp_path)
    _write_ob_276d_files(
        destino,
        [
            _ob_276d_row(backlog_ref="WOT-2026-700a"),
            _ob_276d_row("OD-02", backlog_ref="WOT-2026-700a"),
            _ob_276d_row("OD-03", backlog_ref="TR-784"),
            _ob_276d_row("OD-04", backlog_ref="WOT-2026-276d"),
        ],
        ("WOT-2026-276d",),
        (("WOT-2026-700a", "completed"),),
    )
    before = record.read_bytes()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (result["verdict"], result["rc"]) == ("GREEN", 0), (
        f"d-08 veredicto: {result}"
    )
    assert record.read_bytes() == before, f"d-08 escribe: {record.read_bytes()}"
    assert (
        len([line for line in captured.err.splitlines() if "sigue abierta" in line])
        == 3
        and all(
            any(
                identifier in line and "set-state" in line and "link-ticket" in line
                for line in captured.err.splitlines()
            )
            for identifier in ("OD-01", "OD-02", "OD-03")
        )
        and "TR-784 esta ausente" in captured.err
        and "OD-04" not in captured.err
        and all(
            line in result["output"]
            for line in captured.err.splitlines()
            if "sigue abierta" in line
        )
    ), f"d-08 avisos: {captured.err}"


def test_276d_d08_sin_marcas_no_coge_el_cerrojo(tmp_path, capsys):
    """Before: una fila sin marca tiene un cerrojo ajeno junto al registro.
    During: la barrera solo comprueba enlaces y evita cargar el escritor.
    After: el cerrojo y el registro permanecen exactamente iguales.
    """
    _motor, destino, record, context = _ob_context(tmp_path)
    _write_ob_276d_files(destino, [_ob_276d_row()], ("WOT-2026-276d",))
    lock = record.with_name(record.name + ".lock")
    lock.write_text("ajeno", encoding="utf-8")
    before = record.read_bytes()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (
        (result["verdict"], result["rc"]) == ("GREEN", 0)
        and captured.err == ""
        and lock.exists()
        and record.read_bytes() == before
    ), f"d-08 cerrojo: {result} {captured.err}"


@pytest.mark.parametrize(
    "failure",
    ["replace", "sin_backlog", "sin_archivo"],
    ids=["replace", "sin_backlog", "sin_archivo"],
)
def test_276d_d09_un_fallo_no_para_el_cierre(tmp_path, capsys, monkeypatch, failure):
    """Before: el cierre tiene dos filas marcadas o un backlog ilegible.
    During: se fuerza cada fallo de escritura o lectura en la barrera.
    After: el veredicto sigue GREEN, no hay escritura parcial y se avisa.
    """
    _motor, destino, record, context = _ob_context(tmp_path)
    _write_ob_276d_files(
        destino,
        [
            _ob_276d_row(
                backlog_ref="WOT-2026-700a", cierra_con_ticket="WOT-2026-700a"
            ),
            _ob_276d_row(
                "OD-02", backlog_ref="WOT-2026-700a", cierra_con_ticket="WOT-2026-700a"
            ),
        ],
        (),
        (("WOT-2026-700a", "completed"),),
    )
    before = record.read_bytes()
    if failure == "replace":
        monkeypatch.setattr(
            cp.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("disco"))
        )
    elif failure == "sin_backlog":
        (destino / ".agent" / "collaboration" / "backlog.md").unlink()
    else:
        (destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md").unlink()
    result = cp._run_obligations_barrier(context, {"cierre_vuelo": False})
    captured = capsys.readouterr()
    assert (result["verdict"], result["rc"]) == ("GREEN", 0), (
        f"d-09 veredicto: {result}"
    )
    cause_lines = [
        line
        for line in captured.err.splitlines()
        if (
            "no se cerro ninguna" in line
            if failure == "replace"
            else "ilegible" in line
        )
    ]
    assert (
        len(cause_lines) == 1
        and ("disco" in cause_lines[0] if failure == "replace" else True)
        and cause_lines[0] in result["output"]
    ), f"d-09 causa: {captured.err} {result['output']}"
    assert record.read_bytes() == before and all(
        row["estado"] == "PENDIENTE" for row in _read_ob_276d_rows(record)
    ), f"d-09 escribe: {record.read_bytes()}"
    assert [item.name for item in record.parent.iterdir()] == [record.name], (
        f"d-09 limpio: {list(record.parent.iterdir())}"
    )
