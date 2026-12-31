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
import re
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
from types import SimpleNamespace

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
_TEMPLATES_239C = RepoTemplates("w239c-")
_LS_REMOTE_239C_CACHE: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}
_INITIAL_RUN_WORK_ROOT_239C: Path | None = None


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


def _copy_completed_process_239c(
    result: subprocess.CompletedProcess[str],
) -> subprocess.CompletedProcess[str]:
    """Before: ``result`` is the cached bounded-process response.
    During: construct a new response with the same observable fields.
    After: return an independent CompletedProcess object.
    """

    return subprocess.CompletedProcess(
        result.args, result.returncode, result.stdout, result.stderr
    )


def _has_remote_239c(root: Path) -> bool:
    """Before: ``root`` may have a Git repository with or without remotes.
    During: inspect its config for a ``[remote ...]`` section.
    After: return true for configured or unreadable remote state.
    """

    config = root / ".git" / "config"
    if not config.is_file():
        return False
    try:
        text = config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return re.search(r"(?im)^\s*\[remote(?:\s|])", text) is not None


def _head_from_files_239c(root: Path) -> str | None:
    """Before: ``root`` is a Git checkout whose HEAD may be symbolic.
    During: read ``.git/HEAD`` and the referenced ref without invoking Git.
    After: return the recorded SHA or ``None`` when the files are unreadable.
    """

    git = root / ".git"
    head_path = git / "HEAD"
    try:
        value = head_path.read_text(encoding="ascii").strip()
        if value.startswith("ref: "):
            value = (git / value[5:]).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None


def _cached_run_bounded_239c(real_run, argv, **kwargs):
    """Before: a scene is about to execute a bounded subprocess.
    During: cache only no-remote ``git ls-remote`` responses by full argv.
    After: return a fresh cached response or the real subprocess result.
    """

    if (
        len(argv) < 2
        or argv[0] != "git"
        or argv[1] != "ls-remote"
        or not Path(kwargs["cwd"]).joinpath(".git").is_dir()
        or _has_remote_239c(Path(kwargs["cwd"]))
    ):
        return real_run(argv, **kwargs)
    key = tuple(str(item) for item in argv)
    if key not in _LS_REMOTE_239C_CACHE:
        _LS_REMOTE_239C_CACHE[key] = _copy_completed_process_239c(
            real_run(argv, **kwargs)
        )
    return _copy_completed_process_239c(_LS_REMOTE_239C_CACHE[key])


def _rewrite_paths_239c(root: Path, template_root: Path, case_root: Path) -> None:
    """Before: copied files may contain absolute template-root paths.
    During: replace raw, slash, and JSON-escaped path spellings in every file.
    After: no copied file contains any spelling of the template root.
    """

    template = str(template_root.resolve())
    case = str(case_root.resolve())
    replacements = {
        template.encode(): case.encode(),
        template.replace("\\", "/").encode(): case.replace("\\", "/").encode(),
        json.dumps(template, ensure_ascii=True)[1:-1].encode(): json.dumps(
            case, ensure_ascii=True
        )[1:-1].encode(),
    }
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise AssertionError(f"c-01 no se pudo leer {path}: {exc}") from exc
        updated = data
        for old, new in replacements.items():
            updated = updated.replace(old, new)
        if updated != data:
            try:
                path.write_bytes(updated)
            except OSError as exc:
                raise AssertionError(f"c-01 no se pudo escribir {path}: {exc}") from exc
        for old in replacements:
            assert old not in updated, f"c-01 ruta de plantilla restante en {path}"


def _build_remote_scene_239c(root: Path) -> None:
    """Before: ``root`` is an empty remote-scene template directory.
    During: create both repositories and their final-named bare origins.
    After: leave motor, destino, and both remotes ready to copy.
    """

    motor, destino = _context(root)
    for repository in (motor, destino):
        remote = root / f"{repository.name}-239c.bare"
        _git(root, "init", "--bare", "--initial-branch=main", str(remote))
        _git(repository, "remote", "add", "origin", str(remote))
        _git(repository, "push", "-u", "origin", "main")


def _scene_239c(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    """Before: a temporary sandbox is available for a detached motor.
    During: copy one conforming motor template and add the inert suite runner.
    After: return sandbox, checkout, project root, and the tested SHA.
    """

    short_base = Path(Path.cwd().anchor) / "w"
    try:
        short_base.mkdir(parents=True, exist_ok=True)
        sandbox = Path(tempfile.mkdtemp(prefix="p422b-", dir=short_base))
    except OSError as exc:
        pytest.skip(f"no se pudo crear base corta para 422b: {exc}")
    _TEMPLATES_239C.copy("scene-422b", _build_scene_422b_239c, sandbox)
    motor = sandbox / "m"
    project = tmp_path / "destino-239c"
    state_dir = project / ".agent" / "runtime" / "pipeline_close" / "p-239c"
    state_dir.mkdir(parents=True)
    sha = _head_from_files_239c(motor)
    assert sha is not None, f"c-02 SHA del motor no legible: {motor}"
    (state_dir / "state.json").write_text(
        json.dumps({"delivery_tree": {"motor": str(motor)}}, ensure_ascii=True),
        encoding="ascii",
    )
    (state_dir / "presuite" / "motor").mkdir(parents=True)
    (state_dir / "presuite" / "motor" / "PS0b.log").write_text(
        "fixture\n", encoding="ascii"
    )
    return sandbox, motor, project, sha


def _build_scene_422b_239c(root: Path) -> None:
    """Before: ``root`` is an empty reusable 422b template directory.
    During: build the conforming motor once and remove its construction box.
    After: leave the committed motor under ``root/motor``.
    """

    construction, motor = _make_422b_conforming_motor(root / "m")
    try:
        ignore = motor / ".gitignore"
        ignore.write_text(".agent/\n__pycache__/\n", encoding="ascii")
        runner = motor / "scripts" / "run_pytest_safe.py"
        runner.write_text(
            textwrap.dedent(
                """
                import json
                import os
                import sys
                from pathlib import Path

                def is_pid_running(pid):
                    return pid == 4242

                def _probe_foreign_pytest():
                    path = Path(__file__).parent.parent.parent / "ajeno.json"
                    if not path.exists():
                        return {"sessions": 0}, []
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if value is None:
                        return None, ["no medido"]
                    return value, []

                if __name__ == "__main__":
                    record = Path(__file__).parent.parent.parent / "corridas.jsonl"
                    record.write_text(
                        (record.read_text(encoding="utf-8") if record.exists() else "")
                        + json.dumps({"args": sys.argv[1:], "cwd": os.getcwd(), "project": "AGENT_PROJECT_ROOT" in os.environ})
                        + "\\n",
                        encoding="utf-8",
                    )
                    print("salida \\u00f1", flush=True)
                    code = Path(__file__).parent.parent.parent / "codigo.txt"
                    raise SystemExit(int(code.read_text()) if code.exists() else 0)
                """
            ).strip()
            + "\n",
            encoding="ascii",
        )
        subprocess.run(
            ["git", "add", ".gitignore", "scripts/run_pytest_safe.py"],
            cwd=motor,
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
                "239c runner",
            ],
            cwd=motor,
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        _cleanup_422b(construction)


def _prepare_239c_presuite(monkeypatch, *, ps0b=None):
    """Before: the real presuite module can be loaded by path.
    During: disable only the physical disk threshold for this test family.
    After: return the module used by ``s-entrada``.
    """

    module = cp._load_sibling_presuite()
    module.MIN_FREE_DISK_BYTES = 0
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    if ps0b is not None:
        monkeypatch.setattr(module, "_ps0b_observations", ps0b)
    monkeypatch.setattr(cp, "_load_sibling_presuite", lambda: module)
    return module


def _run_239c_entry(project, motor, sha, *, monkeypatch, env_project=True):
    """Before: the scene has a valid state and checked motor.
    During: invoke the production ``s-entrada`` command and capture streams.
    After: return its code, output, and runner records.
    """

    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    if env_project:
        monkeypatch.setenv("AGENT_PROJECT_ROOT", str(project))
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        code = cp.main(
            [
                "--project-root",
                str(project),
                "--motor-root",
                str(motor),
                "--pipeline",
                "p-239c",
                "s-entrada",
                "--sha",
                sha,
                "--intento",
                "1",
            ]
        )
    records = motor.parent / "corridas.jsonl"
    return (
        code,
        output.getvalue(),
        records.read_text(encoding="utf-8") if records.exists() else "",
    )


@pytest.mark.parametrize("code_239c", [0, 1], ids=["0", "1"])
def test_239c_c02_codigo_del_runner(
    tmp_path: Path, monkeypatch, code_239c: int
) -> None:
    """Before: the inert runner is configured with one exact result.
    During: pass through ``s-entrada`` after both presuite observations.
    After: preserve the runner code, arguments, cwd, and stripped environment.
    """

    sandbox, motor, project, sha = _scene_239c(tmp_path)
    try:
        (motor.parent / "codigo.txt").write_text(str(code_239c), encoding="ascii")
        _prepare_239c_presuite(monkeypatch)
        rc, output, records = _run_239c_entry(
            project, motor, sha, monkeypatch=monkeypatch
        )
        assert records.strip(), f"c-02 runner output={output!r} rc={rc}"
        row = json.loads(records.strip())
        assert rc == code_239c, f"c-02 runner rc visto={rc}"
        assert row["args"] == ["--level", "all"], f"c-02 args vistos={row['args']}"
        assert row["cwd"] == str(motor), f"c-02 cwd visto={row['cwd']}"
        assert row["project"] is False, f"c-02 entorno visto={row['project']}"
        assert "salida" in output, f"c-02 salida vista={output!r}"
    finally:
        _cleanup_422b(sandbox)


def test_239c_c02_candado_muerto_corre(tmp_path: Path, monkeypatch) -> None:
    """Before: PS0b has only a stale positive pytest lock.
    During: enter the suite with the explicit dead-lock exception.
    After: the runner runs once and the lock bytes remain unchanged.
    """

    sandbox, motor, project, sha = _scene_239c(tmp_path)
    try:
        lock = motor / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text('{"pid": 5151}', encoding="ascii")
        before = lock.read_bytes()
        _prepare_239c_presuite(monkeypatch)
        rc, _output, records = _run_239c_entry(
            project, motor, sha, monkeypatch=monkeypatch
        )
        assert rc == 0, f"c-02 rc visto={rc}"
        assert len(records.splitlines()) == 1, f"c-02 corridas vistas={records!r}"
        assert lock.read_bytes() == before, f"c-02 candado visto={lock.read_bytes()!r}"
    finally:
        _cleanup_422b(sandbox)


def _reject_239c_case(
    tmp_path, monkeypatch, *, mutate=None, ps0b=None, message="", encoding_bad=False
):
    """Before: a valid 239c scene exists.
    During: apply one named pre-suite failure and invoke the real entry route.
    After: return the rejection code, output, and immutable evidence bytes.
    """

    sandbox, motor, project, sha = _scene_239c(tmp_path)
    try:
        if mutate is not None:
            mutate(motor, sha)
        _prepare_239c_presuite(monkeypatch, ps0b=ps0b)
        if encoding_bad:
            monkeypatch.setenv("PYTHONUTF8", "1")
        state_dir = project / ".agent" / "runtime" / "pipeline_close" / "p-239c"
        before = {
            path.relative_to(state_dir): path.read_bytes()
            for path in state_dir.rglob("*")
            if path.is_file()
        }
        rc, output, records = _run_239c_entry(
            project, motor, sha, monkeypatch=monkeypatch
        )
        after = {
            path.relative_to(state_dir): path.read_bytes()
            for path in state_dir.rglob("*")
            if path.is_file()
        }
        assert rc == 80, f"c-02 rc visto={rc}"
        assert "REPETIR LA COMPROBACION PREVIA (PS)" in output, (
            f"c-02 salida vista={output!r}"
        )
        assert records == "", f"c-02 corridas vistas={records!r}"
        assert after == before, f"c-02 evidencia vista={after}"
        if message:
            assert message in output, f"c-02 causa vista={output!r}"
        return rc, output, records
    finally:
        _cleanup_422b(sandbox)


def test_239c_c02_head_distinto(tmp_path, monkeypatch):
    """Before: the requested SHA is not the motor HEAD.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """

    def mutate_239c(motor, sha):
        """Before: the motor is at the tested SHA. During: create a later commit. After: HEAD differs from the requested SHA."""
        marker = motor / "later-239c.txt"
        marker.write_text("later", encoding="ascii")
        subprocess.run(
            ["git", "add", "later-239c.txt"],
            cwd=motor,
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
                "later 239c",
            ],
            cwd=motor,
            check=True,
            capture_output=True,
            text=True,
        )

    result_239c = _reject_239c_case(
        tmp_path, monkeypatch, mutate=mutate_239c, message="PS0a"
    )
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_arbol_sucio(tmp_path, monkeypatch):
    """Before: the motor has an uncommitted file.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _reject_239c_case(
        tmp_path,
        monkeypatch,
        mutate=lambda motor, sha: (motor / "dirty.txt").write_text(
            "dirty", encoding="ascii"
        ),
        message="PS0a",
    )
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_pythonutf8(tmp_path, monkeypatch):
    """Before: an encoding variable is inherited.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _reject_239c_case(tmp_path, monkeypatch, encoding_bad=True)
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def _case_239c_lock_rejected(tmp_path, monkeypatch, pid_239c):
    """Before: the pytest lock is active or malformed.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """

    def mutate(motor, sha):
        """Before: the motor is clean. During: install one selected lock pid. After: PS0b reads that lock."""
        lock = motor / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": pid_239c}), encoding="ascii")

    return _reject_239c_case(tmp_path, monkeypatch, mutate=mutate)


def test_239c_c02_candado_vivo(tmp_path, monkeypatch):
    """Before: the pytest lock belongs to a live pid.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _case_239c_lock_rejected(tmp_path, monkeypatch, 4242)
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_candado_malformado(tmp_path, monkeypatch):
    """Before: the pytest lock has pid zero.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _case_239c_lock_rejected(tmp_path, monkeypatch, 0)
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_muerto_y_otro_rojo(tmp_path, monkeypatch):
    """Before: stale lock coexists with an encoding failure.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _reject_239c_case(
        tmp_path,
        monkeypatch,
        mutate=lambda motor, sha: _write_239c_lock(motor, 5151),
        encoding_bad=True,
    )
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_muerto_y_otro_no_medido(tmp_path, monkeypatch):
    """Before: stale lock coexists with an unmeasured foreign census.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """

    def mutate(motor, sha):
        """Before: the scene is valid. During: add stale lock and no-measurement marker. After: PS0b sees both."""
        _write_239c_lock(motor, 5151)
        (motor.parent / "ajeno.json").write_text("null", encoding="ascii")

    result_239c = _reject_239c_case(tmp_path, monkeypatch, mutate=mutate)
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def _write_239c_lock(motor: Path, pid: int) -> None:
    """Before: a conforming motor is available.
    During: write one lock record at the runner's canonical path.
    After: the lock is present for PS0b.
    """
    lock = motor / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": pid}), encoding="ascii")


def test_239c_c02_excepcion(tmp_path, monkeypatch):
    """Before: PS0b raises a runtime error.
    During: enter S through the production entry route.
    After: reject with the probe cause.
    """

    def broken_239c(*args, **kwargs):
        """Before: PS0b is called. During: raise the probe failure. After: expose its cause."""
        raise RuntimeError("sonda rota")

    result_239c = _reject_239c_case(
        tmp_path, monkeypatch, ps0b=broken_239c, message="sonda rota"
    )
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


def test_239c_c02_estado_ilegible(tmp_path, monkeypatch):
    """Before: state.json is malformed.
    During: enter S through the production entry route.
    After: reject without running the child.
    """
    sandbox, motor, project, _sha = _scene_239c(tmp_path)
    try:
        state = (
            project / ".agent" / "runtime" / "pipeline_close" / "p-239c" / "state.json"
        )
        state.write_text("{", encoding="ascii")
        _prepare_239c_presuite(monkeypatch)
        state_before_239c = state.read_bytes()
        presuite_root_239c = state.parent / "presuite"
        presuite_before_239c = {
            path.relative_to(state.parent): path.read_bytes()
            for path in presuite_root_239c.rglob("*")
            if path.is_file()
        }
        rc, output, records = _run_239c_entry(
            project, motor, "a" * 40, monkeypatch=monkeypatch
        )
        assert rc == 80, f"c-02 rc visto={rc}"
        assert "REPETIR LA COMPROBACION PREVIA (PS)" in output, (
            f"c-02 salida vista={output!r}"
        )
        assert records == "", f"c-02 corridas vistas={records!r}"
        assert state.read_bytes() == state_before_239c, "c-02 state.json cambio"
        presuite_after_239c = {
            path.relative_to(state.parent): path.read_bytes()
            for path in presuite_root_239c.rglob("*")
            if path.is_file()
        }
        assert presuite_after_239c == presuite_before_239c, "c-02 presuite cambio"
    finally:
        _cleanup_422b(sandbox)


def test_239c_c02_rc_desconocido(tmp_path, monkeypatch):
    """Before: PS0b returns an unknown nonzero result.
    During: enter S through the production entry route.
    After: reject before invoking the runner.
    """
    result_239c = _reject_239c_case(
        tmp_path, monkeypatch, ps0b=lambda *args: (7, "raro")
    )
    assert result_239c[0] == 80, f"c-02 rc visto={result_239c[0]}"


@pytest.mark.parametrize(
    "runtime_239c, expected_239c, ids_239c",
    [
        (None, 14400.0, "sin_variable"),
        ("20000", 20000.0, "veinte_mil"),
        ("mucho", 14400.0, "ilegible"),
    ],
    ids=["sin_variable", "veinte_mil", "ilegible"],
)
def test_239c_c12_tope(tmp_path, monkeypatch, runtime_239c, expected_239c, ids_239c):
    """Before: runner timeout input is absent, numeric, or malformed.
    During: capture the timeout passed to the bounded runner.
    After: include the presuite margin.
    """
    del ids_239c
    sandbox, motor, project, sha = _scene_239c(tmp_path)
    try:
        if runtime_239c is None:
            monkeypatch.delenv("MAX_RUNTIME_SECONDS", raising=False)
        else:
            monkeypatch.setenv("MAX_RUNTIME_SECONDS", runtime_239c)
        _prepare_239c_presuite(monkeypatch)
        if runtime_239c is None:
            monkeypatch.delenv("MAX_RUNTIME_SECONDS", raising=False)
        else:
            monkeypatch.setenv("MAX_RUNTIME_SECONDS", runtime_239c)
        observed_239c = {}

        def bounded_239c(argv, *, cwd, timeout_s, encoding, errors, env):
            """Before: s-entrada is about to invoke the runner. During: record timeout. After: return green child result."""
            observed_239c["timeout_s"] = timeout_s
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(cp, "run_bounded", bounded_239c)
        _run_239c_entry(project, motor, sha, monkeypatch=monkeypatch)
        assert observed_239c["timeout_s"] > expected_239c, (
            f"c-12 timeout visto={observed_239c}"
        )
    finally:
        _cleanup_422b(sandbox)


_WIN_239C = pytest.mark.skipif(os.name != "nt", reason="requiere el candado Win32")


def _escena_239c(tmp_path, monkeypatch, *, remotos=False):
    """Before: a temporary motor and destination can run the close pipeline.
    During: copy a reusable scene and install the per-case launcher seam.
    After: return the fixed 239c scene paths and monkeypatched production seams.
    """

    if remotos:
        template_root_239c = _TEMPLATES_239C.copy(
            "scene-remotes", _build_remote_scene_239c, tmp_path
        )
        motor = tmp_path / "motor"
        destino = tmp_path / "destino"
        remotes_239c = {
            root.name: tmp_path / f"{root.name}-239c.bare" for root in (motor, destino)
        }
        for root in (motor, destino):
            _git(root, "remote", "set-url", "origin", str(remotes_239c[root.name]))
            config_239c = (root / ".git" / "config").read_text(encoding="utf-8")
            assert str(template_root_239c) not in config_239c, (
                f"c-08 config nombra plantilla: {config_239c}"
            )
            assert template_root_239c.as_posix() not in config_239c, (
                f"c-08 config nombra plantilla: {config_239c}"
            )
    else:
        motor, destino = _context(tmp_path)
    marcador = tmp_path / "fallar-ps-239c.marker"
    _install_production_fixtures(motor)
    _write_recording_presuite(motor, marker=marcador)
    ops = tmp_path / "ops-239c"
    ops.mkdir()
    estado = _state(destino, "p1")
    base = estado.parent / "suite" / "s"
    lanzador = motor.parent / "lanzador.json"
    lanzador.write_text(json.dumps({"check": 20, "launch": 0}), encoding="ascii")
    (motor.parent / "lanzador.jsonl").write_text("", encoding="ascii")
    launcher_path = motor / "scripts" / "flight" / "launch_suite_detached.py"
    launcher_path.parent.mkdir(parents=True, exist_ok=True)
    launcher_path.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys
            from datetime import datetime, timezone
            from pathlib import Path

            if os.name == 'nt':
                import msvcrt

            root = Path(__file__).resolve().parents[2]
            parent = root.parent
            args = sys.argv[1:]
            log = parent / 'lanzador.jsonl'
            with log.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'argv': args}) + '\\n')
            config = json.loads((parent / 'lanzador.json').read_text(encoding='ascii'))
            command = args[0] if args else ''
            rc = int(config.get(command, 1))
            if command == 'launch' and rc in (0, 1):
                out_base = Path(args[args.index('--out-base') + 1])
                payload = {
                    'run_id': 'run-239c',
                    'cmd': args[args.index('--') + 1:],
                    'launched_at': datetime.now(timezone.utc).isoformat(),
                }
                out_base.parent.mkdir(parents=True, exist_ok=True)
                Path(str(out_base) + '.launch.json').write_text(
                    json.dumps(payload), encoding='ascii'
                )
                state_path = Path(str(out_base) + '.state.json')
                if state_path.exists():
                    state_path.unlink()
                lock_path = out_base.parent / 'cierre.lock'
                lock_taken = False
                if os.name == 'nt' and lock_path.exists():
                    with lock_path.open('r+b') as handle:
                        handle.seek(0)
                        try:
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        except OSError:
                            lock_taken = True
                        else:
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                with log.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'lock_taken': lock_taken}) + '\\n')
            print(f'LANZADOR 239C {command} rc={rc}')
            raise SystemExit(rc)
            """
        ).strip()
        + "\n",
        encoding="ascii",
    )

    def preflight_239c(_motor):
        """Keep the scene focused on the close route after fixture installation."""

    def indexer_239c():
        """Return the production indexer label required by K."""

        return {"label": "OK"}

    monkeypatch.setattr(cp, "_preflight_run", preflight_239c)
    monkeypatch.setattr(cp, "read_indexer_registry", indexer_239c)
    real_run_bounded_239c = cp.run_bounded

    def run_bounded_239c(argv, **kwargs):
        """Forward bounded calls through the no-remote cache."""

        return _cached_run_bounded_239c(real_run_bounded_239c, argv, **kwargs)

    monkeypatch.setattr(cp, "run_bounded", run_bounded_239c)
    return SimpleNamespace(
        motor=motor,
        destino=destino,
        ops=ops,
        estado=estado,
        base=base,
        marcador=marcador,
        lanzador=lanzador,
        remotos=remotos,
    )


def _orden_239c(escena, orden, *, bandera=False, motor=None):
    """Before: a 239c scene and close command are ready.
    During: call the production CLI while capturing both public streams.
    After: return rc, stdout, and stderr without invoking a test runner.
    """

    argv = [
        "--project-root",
        str(escena.destino),
        "--motor-root",
        str(motor or escena.motor),
        "--pipeline",
        "p1",
    ]
    if bandera:
        argv.extend(("--lanzar-suite", str(escena.ops)))
    argv.append(orden)
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cp.main(argv)
    return SimpleNamespace(rc=rc, out=out.getvalue(), err=err.getvalue())


def _inicio_real_239c(escena):
    """Before: the scene has no pipeline state.
    During: run once through the real CLI without suite-launch permission.
    After: return the persisted state and clear observational recordings.
    """

    _orden_239c(escena, "run")
    escena.lanzador.write_text(json.dumps({"check": 20, "launch": 0}), encoding="ascii")
    (escena.lanzador.parent / "lanzador.jsonl").write_text("", encoding="ascii")
    calls = escena.estado.parent / "presuite-calls.jsonl"
    calls.write_text("", encoding="ascii")
    return json.loads(escena.estado.read_text(encoding="utf-8"))


def _build_inicio_239c(root: Path) -> None:
    """Before: ``root`` is an empty reusable initial-state template.
    During: run one fresh scene in a separate work directory and retain p1.
    After: leave only the pipeline state folder in the template.
    """

    global _INITIAL_RUN_WORK_ROOT_239C
    work_root_239c = Path(tempfile.mkdtemp(prefix="i239c-work-", dir=root.parent))
    try:
        with pytest.MonkeyPatch.context() as monkeypatch_239c:
            escena_239c = _escena_239c(work_root_239c, monkeypatch_239c)
            _inicio_real_239c(escena_239c)
        _INITIAL_RUN_WORK_ROOT_239C = work_root_239c
        shutil.copytree(escena_239c.estado.parent, root / "p1")
    finally:
        _cleanup_422b(work_root_239c)


def _inicio_239c(escena):
    """Before: the scene may be a clean local first-run case.
    During: copy the one-process initial-state template when it is reusable.
    After: return the persisted state and reset launcher observations as today.
    """

    reusable_239c = (
        not escena.remotos
        and not _has_remote_239c(escena.motor)
        and not _has_remote_239c(escena.destino)
        and not escena.marcador.exists()
        and not escena.estado.parent.exists()
    )
    if not reusable_239c:
        return _inicio_real_239c(escena)

    if "initial-run" in _TEMPLATES_239C.built:
        template_root_239c = _TEMPLATES_239C.built["initial-run"][0]
        try:
            template_state_239c = json.loads(
                (template_root_239c / "p1" / "state.json").read_text(encoding="utf-8")
            )
            expected_239c = template_state_239c["sha_by_repo"]
        except (KeyError, OSError, TypeError, json.JSONDecodeError):
            return _inicio_real_239c(escena)
        if any(
            _head_from_files_239c(root) != expected_239c.get(name)
            for name, root in (("motor", escena.motor), ("destino", escena.destino))
        ):
            return _inicio_real_239c(escena)

    destino_239c = escena.estado.parent.parent
    destino_239c.mkdir(parents=True, exist_ok=True)
    _TEMPLATES_239C.copy("initial-run", _build_inicio_239c, destino_239c)
    assert _INITIAL_RUN_WORK_ROOT_239C is not None, "c-01 falta raiz de trabajo"
    _rewrite_paths_239c(
        escena.estado.parent,
        _INITIAL_RUN_WORK_ROOT_239C,
        escena.motor.parent,
    )
    escena.lanzador.write_text(json.dumps({"check": 20, "launch": 0}), encoding="ascii")
    (escena.lanzador.parent / "lanzador.jsonl").write_text("", encoding="ascii")
    calls_239c = escena.estado.parent / "presuite-calls.jsonl"
    calls_239c.write_text("", encoding="ascii")
    return json.loads(escena.estado.read_text(encoding="utf-8"))


def _corrida_239c(escena, sha, intento, *, check, exit_code=None, finished_at=None):
    """Before: the detached launcher artifacts are absent or stale.
    During: write launch and state evidence exactly as the launcher does.
    After: configure the fake check result for the next production resume.
    """

    escena.base.parent.mkdir(parents=True, exist_ok=True)
    command = ["fake-python", "s-entrada", "--sha", sha, "--intento", str(intento)]
    Path(str(escena.base) + ".launch.json").write_text(
        json.dumps(
            {
                "run_id": "run-239c",
                "cmd": command,
                "launched_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="ascii",
    )
    state = {"run_id": "run-239c"}
    if exit_code is not None:
        state["exit_code"] = exit_code
    if finished_at is not None:
        state["finished_at"] = finished_at
    Path(str(escena.base) + ".state.json").write_text(
        json.dumps(state), encoding="ascii"
    )
    escena.lanzador.write_text(
        json.dumps({"check": check, "launch": 0}), encoding="ascii"
    )


def _llamadas_239c(escena):
    """Before: the fake launcher may have recorded subprocess arguments.
    During: decode every launcher observation in order.
    After: return the complete public call list, including checks and launches.
    """

    path = escena.lanzador.parent / "lanzador.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _lanzamientos_239c(escena):
    """Before: launcher observations include checks and launch attempts.
    During: retain only calls whose first argument is ``launch``.
    After: return the ordered launch argv records.
    """

    return [
        item["argv"]
        for item in _llamadas_239c(escena)
        if item.get("argv", [None])[0] == "launch"
    ]


def _ps_239c(escena):
    """Before: the recording presuite wrote one JSON row per invocation.
    During: decode those rows from the pipeline-owned recording file.
    After: return only rows for the ``ps`` phase.
    """

    path = escena.estado.parent / "presuite-calls.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("phase") == "ps"
    ]


def _bloqueada_239c(escena, salida, antes, ident):
    """Before: a close command stopped at S with an expected pending list.
    During: verify the public rc and the durable blocked state.
    After: confirm S remains blocked without changing pending failures.
    """

    state = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida.rc == 1, f"{ident} rc visto={salida.rc}"
    assert state["status"] == "BLOCKED", f"{ident} status visto={state['status']}"
    assert state["current_phase"] == "S", f"{ident} fase vista={state['current_phase']}"
    assert state["pending_k_failures"] == antes, (
        f"{ident} pendientes vistos={state['pending_k_failures']}"
    )


def _sha_map_239c(state):
    """Before: state contains the current and historical repository identities.
    During: map only the current motor, destination, and one prior motor SHA.
    After: return explicit markers so an unexpected SHA remains visible.
    """

    found = set(re.findall(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", json.dumps(state)))
    motor = state["sha_by_repo"].get("motor")
    destino = state["sha_by_repo"].get("destino")
    previous = sorted(found - {motor, destino})
    result = {}
    if isinstance(motor, str):
        result[motor] = "<SHA_M>"
    if isinstance(destino, str):
        result[destino] = "<SHA_D>"
    if previous:
        result[previous[0]] = "<SHA_M_VIEJO>"
    return result


def _marca_escalar_239c(value, key, replacements, sha_map):
    """Before: one leaf value may contain dynamic pipeline data.
    During: replace declared time, size, path, and SHA values at the leaf.
    After: return one normalized scalar while preserving unknown values.
    """

    if key.endswith("_at") or key == "finished_at":
        return "<TIME>"
    if key == "duration_s":
        return "<DURATION>"
    if key == "bytes":
        return "<BYTES>"
    if key == "write_budget_used":
        return "<WRITE_BUDGET>"
    if key == "sha256":
        return "<SHA256>"
    if isinstance(value, str):
        result = value
        for old, new in replacements:
            result = result.replace(old, new)
        for old, new in sha_map.items():
            result = result.replace(old, new)
        return result.replace("\\", "/")
    return value


def _marca_valor_239c(value, key, replacements, sha_map):
    """Before: one state value may contain an approved dynamic marker.
    During: recurse through containers and normalize paths and declared values.
    After: return a deterministic value while leaving unknown SHAs unchanged.
    """

    if isinstance(value, dict):
        return {
            _marca_valor_239c(name, "", replacements, sha_map): _marca_valor_239c(
                item, name, replacements, sha_map
            )
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_marca_valor_239c(item, key, replacements, sha_map) for item in value]
    return _marca_escalar_239c(value, key, replacements, sha_map)


def _normaliza_estado_239c(escena, state):
    """Before: state is the canonical JSON produced by close_pipeline.
    During: apply explicit path, time, size, evidence, and SHA markers.
    After: return the complete normalized state for datum-by-datum comparison.
    """

    replacements = (
        (str(escena.motor), "<MOTOR>"),
        (str(escena.destino), "<DESTINO>"),
        (str(Path(sys.executable)), "<PYTHON>"),
    )
    return _marca_valor_239c(state, "", replacements, _sha_map_239c(state))


_MUESTRA_239C = json.loads(
    r"""{
  "run_sin_sello": {
    "rc": 1,
    "stdout": "",
    "stderr": "AVISO hoja-memoria: memory-sheet-missing (<DESTINO>/.agent/runtime/pipeline_close/p1/HOJA_MEMORIA.md)\nRUN BLOCKED PS_PENDIENTE\n",
    "files": {
      "k_1.log": "VERDICT: GREEN\n",
      "l1_2.log": "VERDICT: GREEN\n",
      "presuite-calls.jsonl": "{\"phase\": \"ps\", \"repo\": \"motor\", \"sha\": \"<SHA_M>\", \"head\": \"<SHA_M>\"}\n{\"phase\": \"ps\", \"repo\": \"destino\", \"sha\": \"<SHA_D>\", \"head\": \"<SHA_D>\"}\n",
      "ps_3.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "s_4.log": "suite seal rejected"
    },
    "state": {
      "branch": "main",
      "cierre_vuelo": false,
      "created_at": "<TIME>",
      "current_phase": "PS_PENDIENTE",
      "delivery_tree": {
        "destino": "<DESTINO>",
        "motor": "<MOTOR>"
      },
      "diagnostico": {
        "indexador": "OK"
      },
      "evidence": {
        "K": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/k_1.log",
          "sha256": "<SHA256>"
        },
        "L1": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/l1_2.log",
          "sha256": "<SHA256>"
        },
        "PS": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/ps_3.log",
          "sha256": "<SHA256>"
        },
        "S": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/s_4.log",
          "sha256": "<SHA256>"
        }
      },
      "head_at_retro": {
        "destino": null,
        "motor": null
      },
      "inherited_pending_residues": [],
      "k_cut": {
        "destino": null,
        "motor": null
      },
      "l2_approval": null,
      "motor_root": "<MOTOR>",
      "p": {
        "destino": {},
        "motor": {}
      },
      "pending_k_failures": [
        {
          "class": "suite",
          "cost": "repeat affected phases",
          "created_at": "<TIME>",
          "fact": "suite-failed",
          "id": "k-delta-1",
          "phase": "S",
          "repo": "motor",
          "sha": "<SHA_M>"
        }
      ],
      "phases": {
        "K": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "L1": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "PS": {
          "destino": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_D>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_M>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "output": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "S": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "suite seal rejected",
          "rc": 1,
          "started_at": "<TIME>",
          "steps": [],
          "tested_sha": "<SHA_M>",
          "verdict": "FAIL"
        }
      },
      "pipeline_id": "p1",
      "project_root": "<DESTINO>",
      "ps.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_D>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps6b_sources": [],
      "reexecuted_repos": {
        "PS": [
          "motor",
          "destino"
        ]
      },
      "remote": "origin",
      "remote_sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "rollback_count": 0,
      "s_pid": null,
      "schema": "pipeline-close-v3",
      "sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "state_path": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
      "status": "BLOCKED",
      "updated_at": "<TIME>",
      "write_budget_bytes": 1200000,
      "write_budget_used": "<WRITE_BUDGET>"
    }
  },
  "resume_sin_sello": {
    "rc": 1,
    "stdout": "",
    "stderr": "AVISO hoja-memoria: memory-sheet-missing (<DESTINO>/.agent/runtime/pipeline_close/p1/HOJA_MEMORIA.md)\nRESUME BLOCKED PS_PENDIENTE\n",
    "files": {
      "k_1.log": "VERDICT: GREEN\n",
      "l1_2.log": "VERDICT: GREEN\n",
      "presuite-calls.jsonl": "",
      "ps_3.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "ps_5.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "s_4.log": "suite seal rejected",
      "s_5.log": "suite seal rejected"
    },
    "state": {
      "branch": "main",
      "cierre_vuelo": false,
      "created_at": "<TIME>",
      "current_phase": "PS_PENDIENTE",
      "delivery_tree": {
        "destino": "<DESTINO>",
        "motor": "<MOTOR>"
      },
      "diagnostico": {
        "indexador": "OK"
      },
      "evidence": {
        "K": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/k_1.log",
          "sha256": "<SHA256>"
        },
        "L1": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/l1_2.log",
          "sha256": "<SHA256>"
        },
        "PS": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/ps_5.log",
          "sha256": "<SHA256>"
        },
        "S": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/s_5.log",
          "sha256": "<SHA256>"
        }
      },
      "head_at_retro": {
        "destino": null,
        "motor": null
      },
      "inherited_pending_residues": [],
      "invalidated_repos": [],
      "k_cut": {
        "destino": null,
        "motor": null
      },
      "l2_approval": null,
      "motor_root": "<MOTOR>",
      "p": {
        "destino": {},
        "motor": {}
      },
      "pending_k_failures": [
        {
          "class": "suite",
          "cost": "repeat affected phases",
          "created_at": "<TIME>",
          "fact": "suite-failed",
          "id": "k-delta-1",
          "phase": "S",
          "repo": "motor",
          "sha": "<SHA_M>"
        },
        {
          "class": "suite",
          "cost": "repeat affected phases",
          "created_at": "<TIME>",
          "fact": "suite-failed",
          "id": "k-delta-2",
          "phase": "S",
          "repo": "motor",
          "sha": "<SHA_M>"
        }
      ],
      "phases": {
        "K": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "L1": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "PS": {
          "destino": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_D>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_M>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "output": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "S": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "suite seal rejected",
          "rc": 1,
          "started_at": "<TIME>",
          "steps": [],
          "tested_sha": "<SHA_M>",
          "verdict": "FAIL"
        }
      },
      "pipeline_id": "p1",
      "project_root": "<DESTINO>",
      "ps.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_D>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps6b_sources": [],
      "reexecuted_repos": {},
      "remote": "origin",
      "remote_sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "resume_plan": [
        "PS",
        "S",
        "PP",
        "P",
        "OB",
        "L2"
      ],
      "rollback_count": 0,
      "s_pid": null,
      "schema": "pipeline-close-v3",
      "sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "state_path": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
      "status": "BLOCKED",
      "updated_at": "<TIME>",
      "write_budget_bytes": 1200000,
      "write_budget_used": "<WRITE_BUDGET>"
    }
  },
  "resume_head_nuevo": {
    "rc": 1,
    "stdout": "",
    "stderr": "AVISO hoja-memoria: memory-sheet-missing (<DESTINO>/.agent/runtime/pipeline_close/p1/HOJA_MEMORIA.md)\nRESUME BLOCKED PS_PENDIENTE\n",
    "files": {
      "k_1.log": "VERDICT: GREEN\n",
      "l1_2.log": "VERDICT: GREEN\n",
      "presuite-calls.jsonl": "{\"phase\": \"ps\", \"repo\": \"motor\", \"sha\": \"<SHA_M>\", \"head\": \"<SHA_M>\"}\n{\"phase\": \"ps\", \"repo\": \"destino\", \"sha\": \"<SHA_D>\", \"head\": \"<SHA_D>\"}\n",
      "ps_3.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "ps_5.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "s_4.log": "suite seal rejected",
      "s_5.log": "suite seal rejected"
    },
    "state": {
      "branch": "main",
      "cierre_vuelo": false,
      "created_at": "<TIME>",
      "current_phase": "PS_PENDIENTE",
      "delivery_tree": {
        "destino": "<DESTINO>",
        "motor": "<MOTOR>"
      },
      "diagnostico": {
        "indexador": "OK"
      },
      "evidence": {
        "K": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/k_1.log",
          "sha256": "<SHA256>"
        },
        "L1": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/l1_2.log",
          "sha256": "<SHA256>"
        },
        "PS": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/ps_5.log",
          "sha256": "<SHA256>"
        },
        "S": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/s_5.log",
          "sha256": "<SHA256>"
        }
      },
      "head_at_retro": {
        "destino": null,
        "motor": null
      },
      "inherited_pending_residues": [],
      "invalidated_repos": [
        "destino",
        "motor"
      ],
      "k_cut": {
        "destino": null,
        "motor": null
      },
      "l2_approval": null,
      "motor_root": "<MOTOR>",
      "p": {
        "destino": {},
        "motor": {}
      },
      "pending_k_failures": [
        {
          "class": "suite",
          "cost": "repeat affected phases",
          "created_at": "<TIME>",
          "fact": "suite-failed",
          "id": "k-delta-1",
          "phase": "S",
          "repo": "motor",
          "sha": "<SHA_M_VIEJO>"
        },
        {
          "class": "suite",
          "cost": "repeat affected phases",
          "created_at": "<TIME>",
          "fact": "suite-failed",
          "id": "k-delta-2",
          "phase": "S",
          "repo": "motor",
          "sha": "<SHA_M>"
        }
      ],
      "phases": {
        "K": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "L1": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "PS": {
          "destino": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_D>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_M>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "output": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "S": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "suite seal rejected",
          "rc": 1,
          "started_at": "<TIME>",
          "steps": [],
          "tested_sha": "<SHA_M>",
          "verdict": "FAIL"
        }
      },
      "pipeline_id": "p1",
      "project_root": "<DESTINO>",
      "ps.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_D>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps.motor.<SHA_M_VIEJO>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M_VIEJO>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps6b_sources": [],
      "reexecuted_repos": {
        "PS": [
          "motor",
          "destino"
        ]
      },
      "remote": "origin",
      "remote_sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M_VIEJO>"
      },
      "resume_plan": [
        "PS",
        "S",
        "PP",
        "P",
        "OB",
        "L2"
      ],
      "rollback_count": 1,
      "s_pid": null,
      "schema": "pipeline-close-v3",
      "sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "state_path": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
      "status": "BLOCKED",
      "updated_at": "<TIME>",
      "write_budget_bytes": 1200000,
      "write_budget_used": "<WRITE_BUDGET>"
    }
  },
  "run_con_sello": {
    "rc": 1,
    "stdout": "",
    "stderr": "AVISO hoja-memoria: memory-sheet-missing (<DESTINO>/.agent/runtime/pipeline_close/p1/HOJA_MEMORIA.md)\nRUN BLOCKED P\nmotor NO_VERIFICABLE push-sin-registro\ndestino NO_VERIFICABLE push-sin-registro\nresume: \"<PYTHON>\" \"<MOTOR>/scripts/flight/close_pipeline.py\" --project-root \"<DESTINO>\" --motor-root \"<MOTOR>\" --pipeline \"p1\" --cierre-vuelo resume\n",
    "files": {
      "k_1.log": "VERDICT: GREEN\n",
      "l1_2.log": "VERDICT: GREEN\n",
      "p_6.log": "motor NO_VERIFICABLE push-sin-registro\ndestino NO_VERIFICABLE push-sin-registro\nresume: \"<PYTHON>\" \"<MOTOR>/scripts/flight/close_pipeline.py\" --project-root \"<DESTINO>\" --motor-root \"<MOTOR>\" --pipeline \"p1\" --cierre-vuelo resume",
      "pp_5.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "presuite-calls.jsonl": "{\"phase\": \"ps\", \"repo\": \"motor\", \"sha\": \"<SHA_M>\", \"head\": \"<SHA_M>\"}\n{\"phase\": \"ps\", \"repo\": \"destino\", \"sha\": \"<SHA_D>\", \"head\": \"<SHA_D>\"}\n{\"phase\": \"pp\", \"repo\": \"motor\", \"sha\": \"<SHA_M>\", \"head\": \"<SHA_M>\"}\n{\"phase\": \"pp\", \"repo\": \"destino\", \"sha\": \"<SHA_D>\", \"head\": \"<SHA_D>\"}\n",
      "ps_3.log": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
      "s_4.log": "suite seal verified"
    },
    "state": {
      "branch": "main",
      "cierre_vuelo": false,
      "created_at": "<TIME>",
      "current_phase": "P",
      "delivery_tree": {
        "destino": "<DESTINO>",
        "motor": "<MOTOR>"
      },
      "diagnostico": {
        "indexador": "OK"
      },
      "evidence": {
        "K": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/k_1.log",
          "sha256": "<SHA256>"
        },
        "L1": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/l1_2.log",
          "sha256": "<SHA256>"
        },
        "P": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/p_6.log",
          "sha256": "<SHA256>"
        },
        "PP": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/pp_5.log",
          "sha256": "<SHA256>"
        },
        "PS": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/ps_3.log",
          "sha256": "<SHA256>"
        },
        "S": {
          "bytes": "<BYTES>",
          "path": "<DESTINO>/.agent/runtime/pipeline_close/p1/s_4.log",
          "sha256": "<SHA256>"
        }
      },
      "head_at_retro": {
        "destino": null,
        "motor": null
      },
      "inherited_pending_residues": [],
      "k_cut": {
        "destino": null,
        "motor": null
      },
      "l2_approval": null,
      "motor_root": "<MOTOR>",
      "p": {
        "destino": {},
        "motor": {}
      },
      "p.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "output": "destino NO_VERIFICABLE push-sin-registro",
        "rc": 1,
        "reason": "push-sin-registro",
        "remote_sha": "<SHA_D>",
        "sha": "<SHA_D>",
        "steps": [],
        "verdict": "NO_VERIFICABLE"
      },
      "p.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "output": "motor NO_VERIFICABLE push-sin-registro",
        "rc": 1,
        "reason": "push-sin-registro",
        "remote_sha": "<SHA_M>",
        "sha": "<SHA_M>",
        "steps": [],
        "verdict": "NO_VERIFICABLE"
      },
      "pending_k_failures": [],
      "phases": {
        "K": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "L1": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "VERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "P": {
          "destino": {
            "duration_s": "<DURATION>",
            "output": "destino NO_VERIFICABLE push-sin-registro",
            "rc": 1,
            "reason": "push-sin-registro",
            "remote_sha": "<SHA_D>",
            "sha": "<SHA_D>",
            "steps": [],
            "verdict": "NO_VERIFICABLE"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "output": "motor NO_VERIFICABLE push-sin-registro",
            "rc": 1,
            "reason": "push-sin-registro",
            "remote_sha": "<SHA_M>",
            "sha": "<SHA_M>",
            "steps": [],
            "verdict": "NO_VERIFICABLE"
          },
          "output": "motor NO_VERIFICABLE push-sin-registro\ndestino NO_VERIFICABLE push-sin-registro\nresume: \"<PYTHON>\" \"<MOTOR>/scripts/flight/close_pipeline.py\" --project-root \"<DESTINO>\" --motor-root \"<MOTOR>\" --pipeline \"p1\" --cierre-vuelo resume",
          "rc": 1,
          "reason": "push-sin-registro",
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "NO_VERIFICABLE"
        },
        "PP": {
          "destino": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_D>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_M>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "output": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "PS": {
          "destino": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_D>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "motor": {
            "duration_s": "<DURATION>",
            "finished_at": "<TIME>",
            "output": "VERDICT: GREEN\n",
            "rc": 0,
            "sha": "<SHA_M>",
            "started_at": "<TIME>",
            "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
            "steps": [],
            "verdict": "GREEN"
          },
          "output": "VERDICT: GREEN\n\nVERDICT: GREEN\n",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "verdict": "GREEN"
        },
        "S": {
          "duration_s": "<DURATION>",
          "finished_at": "<TIME>",
          "output": "suite seal verified",
          "rc": 0,
          "started_at": "<TIME>",
          "steps": [],
          "tested_sha": "<SHA_M>",
          "verdict": "GREEN"
        }
      },
      "pipeline_id": "p1",
      "pp.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_D>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "pp.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "project_root": "<DESTINO>",
      "ps.destino.<SHA_D>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_D>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps.motor.<SHA_M>": {
        "duration_s": "<DURATION>",
        "finished_at": "<TIME>",
        "output": "VERDICT: GREEN\n",
        "rc": 0,
        "sha": "<SHA_M>",
        "started_at": "<TIME>",
        "state_json": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
        "steps": [],
        "verdict": "GREEN"
      },
      "ps6b_sources": [],
      "reexecuted_repos": {
        "PP": [
          "motor",
          "destino"
        ],
        "PS": [
          "motor",
          "destino"
        ]
      },
      "remote": "origin",
      "remote_sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "rollback_count": 0,
      "s_pid": null,
      "schema": "pipeline-close-v3",
      "sha_by_repo": {
        "destino": "<SHA_D>",
        "motor": "<SHA_M>"
      },
      "state_path": "<DESTINO>/.agent/runtime/pipeline_close/p1/state.json",
      "status": "BLOCKED",
      "updated_at": "<TIME>",
      "write_budget_bytes": 1200000,
      "write_budget_used": "<WRITE_BUDGET>"
    }
  }
}"""
)


def _normaliza_texto_239c(escena, text, state):
    """Before: public output or a pipeline log contains temporary identities.
    During: replace only declared paths, slashes, and repository SHA markers.
    After: return text suitable for exact line-by-line comparison.
    """

    replacements = (
        (str(escena.motor), "<MOTOR>"),
        (str(escena.destino), "<DESTINO>"),
        (str(Path(sys.executable)), "<PYTHON>"),
    )
    result = text
    for old, new in replacements:
        result = result.replace(old, new)
    for old, new in _sha_map_239c(state).items():
        result = result.replace(old, new)
    return result.replace("\\", "/")


def _comparar_lineas_239c(ident, route, seen, expected):
    """Before: two text artifacts represent one production route.
    During: locate the first differing line with its observed and expected value.
    After: raise one actionable assertion or return for identical text.
    """

    seen_lines = seen.splitlines(keepends=True)
    expected_lines = expected.splitlines(keepends=True)
    for index in range(max(len(seen_lines), len(expected_lines))):
        observed = seen_lines[index] if index < len(seen_lines) else "<FALTA>"
        wanted = (
            expected_lines[index] if index < len(expected_lines) else "<FIN ESPERADO>"
        )
        if observed != wanted:
            assert observed == wanted, (
                f"{ident} {route} linea={index + 1} visto={observed!r} esperado={wanted!r}"
            )


def _comparar_valor_239c(ident, route, seen, expected):
    """Before: normalized state or file data is available as structured values.
    During: walk keys, list positions, and scalar values in deterministic order.
    After: report the first datum that differs, including seen and expected values.
    """

    if isinstance(expected, dict):
        assert isinstance(seen, dict), (
            f"{ident} {route} visto={seen!r} esperado={expected!r}"
        )
        assert set(seen) == set(expected), (
            f"{ident} {route}.keys visto={set(seen)!r} esperado={set(expected)!r}"
        )
        for key in expected:
            _comparar_valor_239c(ident, f"{route}.{key}", seen[key], expected[key])
        return
    if isinstance(expected, list):
        assert isinstance(seen, list) and len(seen) == len(expected), (
            f"{ident} {route} visto={seen!r} esperado={expected!r}"
        )
        for index, (observed, wanted) in enumerate(zip(seen, expected, strict=True)):
            _comparar_valor_239c(ident, f"{route}[{index}]", observed, wanted)
        return
    assert seen == expected, f"{ident} {route} visto={seen!r} esperado={expected!r}"


def _muestra_239c(escena, salida, caso, ident):
    """Before: a c-08 command has completed against the production route.
    During: compare output, every non-state file, and every normalized state datum.
    After: prove the route matches the static base sample without a digest wildcard.
    """

    expected = _MUESTRA_239C[caso]
    state_path = escena.estado
    pipeline_root = state_path.parent
    state_text = state_path.read_text(encoding="utf-8")
    state = json.loads(state_text)
    assert (
        state_text
        == json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ), f"{ident} state no canonico"

    _comparar_lineas_239c(
        ident,
        "stdout",
        _normaliza_texto_239c(escena, salida.out, state),
        expected["stdout"],
    )
    _comparar_lineas_239c(
        ident,
        "stderr",
        _normaliza_texto_239c(escena, salida.err, state),
        expected["stderr"],
    )
    assert salida.rc == expected["rc"], (
        f"{ident} rc visto={salida.rc} esperado={expected['rc']}"
    )

    actual_files = {}
    actual_paths = {}
    for path in sorted(pipeline_root.rglob("*")):
        if path.is_file() and path != state_path:
            relative = path.relative_to(pipeline_root).as_posix()
            actual_files[relative] = _normaliza_texto_239c(
                escena, path.read_text(encoding="utf-8"), state
            )
            actual_paths[relative] = path
    assert sorted(actual_files) == sorted(expected["files"]), (
        f"{ident} ficheros vistos={sorted(actual_files)} "
        f"esperado={sorted(expected['files'])}"
    )

    for phase, evidence in state["evidence"].items():
        evidence_path = Path(evidence["path"])
        evidence_bytes = evidence_path.read_bytes()
        assert evidence["bytes"] == len(evidence_bytes), (
            f"{ident} bytes vistos={evidence['bytes']} fichero={len(evidence_bytes)}"
        )
        assert evidence["sha256"] == hashlib.sha256(evidence_bytes).hexdigest(), (
            f"{ident} sha256 visto={evidence['sha256']} fase={phase}"
        )
    log_bytes = sum(
        path.stat().st_size for path in actual_paths.values() if path.suffix == ".log"
    )
    assert state["write_budget_used"] == log_bytes, (
        f"{ident} write_budget visto={state['write_budget_used']} logs={log_bytes}"
    )

    _comparar_valor_239c(
        ident, "state", _normaliza_estado_239c(escena, state), expected["state"]
    )
    for relative, expected_text in expected["files"].items():
        _comparar_lineas_239c(
            ident, f"file:{relative}", actual_files[relative], expected_text
        )


@pytest.mark.parametrize(
    "caso_239c",
    ["run_sin_sello", "resume_sin_sello", "resume_head_nuevo", "run_con_sello"],
    ids=["run_sin_sello", "resume_sin_sello", "resume_head_nuevo", "run_con_sello"],
)
def test_239c_c08_sin_bandera_igual(tmp_path, monkeypatch, caso_239c):
    """Before: the c-08 base sample runs with production fixtures and remotes.
    During: exercise run or resume through cp.main without suite-launch permission.
    After: compare the complete normalized output and state sample byte-for-byte.
    """

    escena = _escena_239c(tmp_path, monkeypatch, remotos=True)
    if caso_239c == "run_con_sello":

        def verify_239c(*args):
            """Return the controlled valid seal for the c-08 positive branch."""

            del args
            return True

        monkeypatch.setattr(cp, "verify_suite", verify_239c)
    if caso_239c in {"resume_sin_sello", "resume_head_nuevo"}:
        _inicio_239c(escena)
    if caso_239c == "run_sin_sello":
        salida_239c = _orden_239c(escena, "run")
    elif caso_239c == "resume_sin_sello":
        salida_239c = _orden_239c(escena, "resume")
    elif caso_239c == "resume_head_nuevo":
        _commit(escena.motor, "new head 239c")
        salida_239c = _orden_239c(escena, "resume")
    else:
        salida_239c = _orden_239c(escena, "run")
    _muestra_239c(escena, salida_239c, caso_239c, "c-08")
    assert _llamadas_239c(escena) == [], "c-08 llamadas no esperadas"


def test_239c_c08_muerta_sin_bandera(tmp_path, monkeypatch):
    """Before: a prior suite run is dead and no launch flag is supplied.
    During: resume through cp.main and inspect the durable S block.
    After: preserve pending failures and expose the retry command only as text.
    """

    escena = _escena_239c(tmp_path, monkeypatch, remotos=True)
    antes = _inicio_239c(escena)["pending_k_failures"]
    sha = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"]["motor"]
    _corrida_239c(
        escena,
        sha,
        1,
        check=20,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume")
    _bloqueada_239c(escena, salida_239c, antes, "c-08")
    assert "REANUDAR:" in salida_239c.err, f"c-08 stderr visto={salida_239c.err!r}"
    assert '--lanzar-suite "<dir_vuelo>"' in salida_239c.err, (
        f"c-08 orden vista={salida_239c.err!r}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-08 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


def test_239c_c08_terminada_con_sello_rechazado(tmp_path, monkeypatch):
    """Before: a completed suite has a rejected seal and no launch flag.
    During: resume through cp.main after the real S route observes the run.
    After: record a suite FAIL and leave the pipeline at PS_PENDIENTE.
    """

    escena = _escena_239c(tmp_path, monkeypatch, remotos=True)
    antes = _inicio_239c(escena)["pending_k_failures"]
    sha = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"]["motor"]
    _corrida_239c(
        escena,
        sha,
        1,
        check=10,
        exit_code=0,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume")
    state = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_239c.rc == 1, f"c-08 rc visto={salida_239c.rc}"
    assert state["phases"]["S"]["verdict"] == "FAIL", (
        f"c-08 S vista={state['phases']['S']}"
    )
    assert len(state["pending_k_failures"]) == len(antes) + 1, (
        f"c-08 pendientes vistos={state['pending_k_failures']}"
    )
    assert state["current_phase"] == "PS_PENDIENTE", (
        f"c-08 fase vista={state['current_phase']}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-08 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


@_WIN_239C
def test_239c_c01_con_bandera(tmp_path, monkeypatch):
    """Before: a fresh production scene has no detached suite artifacts.
    During: run with the explicit launch flag and inspect launcher argv.
    After: one launch is accepted with the delivery-tree interpreter and rc 3.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    salida_239c = _orden_239c(escena, "run", bandera=True)
    lanzamientos = _lanzamientos_239c(escena)
    assert len(lanzamientos) == 1, f"c-01 lanzamientos vistos={lanzamientos}"
    argv = lanzamientos[0]
    assert argv[:8] == [
        "launch",
        "--clone",
        str(escena.motor),
        "--out-base",
        str(escena.base),
        "--ops-dir",
        str(escena.ops),
        "--",
    ], f"c-01 argv visto={argv}"
    assert argv[8:] == [
        str(escena.motor / ".venv" / "Scripts" / "python.exe"),
        str(escena.motor / "scripts" / "flight" / "close_pipeline.py"),
        "--project-root",
        str(escena.destino),
        "--motor-root",
        str(escena.motor),
        "--pipeline",
        "p1",
        "s-entrada",
        "--sha",
        json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"]["motor"],
        "--intento",
        "1",
    ], f"c-01 cmd visto={argv[8:]}"
    assert salida_239c.rc == 3, f"c-01 rc visto={salida_239c.rc}"


@_WIN_239C
def test_239c_c01_launch_real(tmp_path, monkeypatch):
    """Before: the real launcher can be reached with a missing suite directory.
    During: pass launcher subprocesses through its real main and replace only creation.
    After: one detached creation is attempted and S is blocked fail-closed.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    antes = json.loads(escena.estado.read_text(encoding="utf-8"))["pending_k_failures"]
    launcher = cp._load_suite_launcher()
    calls_239c = []
    original_239c = cp.run_bounded

    def bounded_239c(argv, **kwargs):
        """Before: close_pipeline is invoking its sibling launcher.
        During: dispatch launcher argv through its real parser and main function.
        After: return the real launcher result to the production caller.
        """

        if len(argv) > 1 and Path(argv[1]).name == "launch_suite_detached.py":
            calls_239c.append(list(argv))
            return subprocess.CompletedProcess(argv, launcher.main(argv[2:]), "", "")
        return original_239c(argv, **kwargs)

    def create_239c(*args, **kwargs):
        """Before: the launcher reached detached creation.
        During: record the creation attempt and fail at the OS boundary.
        After: return the launcher-specific detached error to its caller.
        """

        del args, kwargs
        calls_239c.append(["_create_detached"])
        raise launcher.DetachedError("fake detached error")

    monkeypatch.setattr(cp, "run_bounded", bounded_239c)
    monkeypatch.setattr(launcher, "_create_detached", create_239c)
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    _bloqueada_239c(escena, salida_239c, antes, "c-01")
    assert len(calls_239c) == 2, "c-01 llamadas incompletas"
    assert calls_239c[-1] == ["_create_detached"], "c-01 no intento de creacion"


def test_239c_c01_sin_bandera_run(tmp_path, monkeypatch):
    """Before: a production scene starts without suite-launch permission.
    During: execute run through cp.main and inspect the fake launcher log.
    After: S blocks without creating suite artifacts or invoking launch.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    salida_239c = _orden_239c(escena, "run")
    assert salida_239c.rc == 1, f"c-01 rc visto={salida_239c.rc}"
    assert _llamadas_239c(escena) == [], (
        f"c-01 llamadas vistas={_llamadas_239c(escena)}"
    )
    assert not escena.base.parent.exists(), f"c-01 suite vista={escena.base.parent}"


def test_239c_c01_sin_bandera_resume(tmp_path, monkeypatch):
    """Before: a no-flag run has left a blocked pipeline state.
    During: resume through cp.main without launch permission.
    After: the launcher remains unused and suite output is absent.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    salida_239c = _orden_239c(escena, "resume")
    assert salida_239c.rc == 1, f"c-01 rc visto={salida_239c.rc}"
    assert _llamadas_239c(escena) == [], (
        f"c-01 llamadas vistas={_llamadas_239c(escena)}"
    )
    assert not escena.base.parent.exists(), f"c-01 suite vista={escena.base.parent}"


@_WIN_239C
def test_239c_c03_lanzado(tmp_path, monkeypatch):
    """Before: the launcher accepts a detached suite attempt.
    During: run through cp.main with the explicit launch flag.
    After: state is S_RUNNING with five s_run fields and operator commands.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes = _inicio_239c(escena)["pending_k_failures"]
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    state = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_239c.rc == 3, f"c-03 rc visto={salida_239c.rc}"
    assert state["status"] == "S_RUNNING", f"c-03 status visto={state['status']}"
    assert state["current_phase"] == "S", f"c-03 fase vista={state['current_phase']}"
    lanzamiento = json.loads(
        Path(str(escena.base) + ".launch.json").read_text(encoding="utf-8")
    )
    assert state["s_run"] == {
        "run_id": "run-239c",
        "sha": _git(escena.motor, "rev-parse", "HEAD"),
        "intento": 1,
        "out_base": str(escena.base),
        "inicio": lanzamiento["launched_at"],
    }, f"c-03 s_run visto={state['s_run']}"
    assert state["pending_k_failures"] == antes, (
        f"c-03 pendientes vistos={state['pending_k_failures']}"
    )
    assert "BLOCKED" not in salida_239c.err, f"c-03 stderr visto={salida_239c.err!r}"
    assert "VIGILAR:" in salida_239c.err, f"c-03 stderr visto={salida_239c.err!r}"
    assert "REANUDAR:" in salida_239c.err, f"c-03 stderr visto={salida_239c.err!r}"


@pytest.mark.parametrize("launch_rc_239c", [1, 2], ids=["1", "2"])
@_WIN_239C
def test_239c_c03_launch_falla(tmp_path, monkeypatch, launch_rc_239c):
    """Before: the fake launcher rejects a requested detached attempt.
    During: run with the launch flag and the selected launcher return code.
    After: S is BLOCKED and never records S_RUNNING or a suite failure.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes = _inicio_239c(escena)["pending_k_failures"]
    escena.lanzador.write_text(
        json.dumps({"check": 20, "launch": launch_rc_239c}), encoding="ascii"
    )
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    _bloqueada_239c(escena, salida_239c, antes, "c-03")
    assert "lanzador rechazo" in salida_239c.err, (
        f"c-03 stderr visto={salida_239c.err!r}"
    )
    assert f"LANZADOR 239C launch rc={launch_rc_239c}" in salida_239c.err, (
        f"c-03 stderr visto={salida_239c.err!r}"
    )


def _archivos_239c(root: Path) -> dict[Path, bytes]:
    """Before: a pipeline directory contains the durable close artifacts.
    During: read every regular file below that exact directory as bytes.
    After: return a path-relative snapshot suitable for an immutability check.
    """

    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _envejecer_ps_239c(escena) -> None:
    """Before: the initial PS evidence predates a detached suite finish.
    During: move both recorded PS start and finish timestamps to a fixed past.
    After: a resume must rerun PS before considering the suite attempt.
    """

    state = json.loads(escena.estado.read_text(encoding="utf-8"))
    for repo_239c in ("motor", "destino"):
        state["phases"]["PS"][repo_239c]["started_at"] = "2026-01-01T00:00:00+00:00"
        state["phases"]["PS"][repo_239c]["finished_at"] = "2026-01-01T00:00:01+00:00"
    escena.estado.write_text(json.dumps(state), encoding="ascii")


@pytest.mark.parametrize(
    "caso_239c",
    ["head_igual", "head_motor", "head_destino"],
    ids=["head_igual", "head_motor", "head_destino"],
)
def test_239c_c04_viva(tmp_path, monkeypatch, caso_239c):
    """Before: a fabricated detached suite is live for the current pipeline.
    During: resume through cp.main with each allowed HEAD variation.
    After: only live-state fields change and no phase or launch is repeated.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    estado_inicial_239c = _inicio_239c(escena)
    sha_239c = estado_inicial_239c["sha_by_repo"]["motor"]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=0,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    estado_preparado_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    estado_preparado_239c["blocked_reason"] = "bloqueo previo 239c"
    estado_preparado_239c["phases"]["P"] = {"marca": "P-239c"}
    estado_preparado_239c["phases"]["OB"] = {"marca": "OB-239c"}
    estado_preparado_239c["cierre_vuelo"] = True
    estado_preparado_239c["s_run"] = {
        "run_id": "run-239c",
        "sha": sha_239c,
        "intento": 1,
        "out_base": str(escena.base),
        "inicio": "2026-01-01T00:00:00+00:00",
    }
    escena.estado.write_text(json.dumps(estado_preparado_239c), encoding="ascii")
    if caso_239c == "head_motor":
        _commit(escena.motor, "head motor 239c")
    elif caso_239c == "head_destino":
        _commit(escena.destino, "head destino 239c")
    estado_antes_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    archivos_antes_239c = set(_archivos_239c(escena.estado.parent))
    contenido_antes_239c = {
        ruta: contenido
        for ruta, contenido in _archivos_239c(escena.estado.parent).items()
        if ruta != Path("state.json")
    }
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    estado_despues_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    archivos_despues_239c = set(_archivos_239c(escena.estado.parent))
    contenido_despues_239c = {
        ruta: contenido
        for ruta, contenido in _archivos_239c(escena.estado.parent).items()
        if ruta != Path("state.json")
    }
    esperado_239c = dict(estado_antes_239c)
    esperado_239c.update(
        {
            "status": "S_RUNNING",
            "current_phase": "S",
            "s_run": estado_antes_239c["s_run"],
        }
    )
    actual_239c = dict(estado_despues_239c)
    esperado_239c.pop("updated_at", None)
    actual_239c.pop("updated_at", None)
    assert salida_239c.rc == 3, f"c-04 rc visto={salida_239c.rc}"
    assert actual_239c == esperado_239c, f"c-04 estado visto={estado_despues_239c}"
    assert archivos_despues_239c == archivos_antes_239c, (
        f"c-04 ficheros vistos={archivos_despues_239c}"
    )
    assert contenido_despues_239c == contenido_antes_239c, (
        f"c-04 contenido visto={contenido_despues_239c}"
    )
    assert _ps_239c(escena) == [], f"c-04 PS vistas={_ps_239c(escena)}"
    assert _lanzamientos_239c(escena) == [], (
        f"c-04 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )
    if caso_239c == "head_motor":
        head_239c = _git(escena.motor, "rev-parse", "HEAD")
        assert (
            f"AVISO: la suite en curso es de {sha_239c}, no del HEAD actual {head_239c}"
            in salida_239c.err
        ), f"c-04 aviso visto={salida_239c.err!r}"
    else:
        assert "AVISO: la suite en curso es de" not in salida_239c.err, (
            f"c-04 aviso inesperado={salida_239c.err!r}"
        )


def test_239c_c04_viva_sin_s_run(tmp_path, monkeypatch):
    """Before: live launcher artifacts exist but pipeline state lost s_run.
    During: resume through cp.main while the launcher reports rc zero.
    After: reconstruct s_run and leave every other durable field untouched.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    estado_inicial_239c = _inicio_239c(escena)
    sha_239c = estado_inicial_239c["sha_by_repo"]["motor"]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=0,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    estado_sin_run_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    estado_sin_run_239c.pop("s_run", None)
    estado_sin_run_239c["blocked_reason"] = "bloqueo previo 239c"
    estado_sin_run_239c["phases"]["P"] = {"marca": "P-239c"}
    estado_sin_run_239c["phases"]["OB"] = {"marca": "OB-239c"}
    estado_sin_run_239c["cierre_vuelo"] = True
    escena.estado.write_text(json.dumps(estado_sin_run_239c), encoding="ascii")
    estado_antes_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    archivos_antes_239c = set(_archivos_239c(escena.estado.parent))
    contenido_antes_239c = {
        ruta: contenido
        for ruta, contenido in _archivos_239c(escena.estado.parent).items()
        if ruta != Path("state.json")
    }
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    estado_despues_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    archivos_despues_239c = set(_archivos_239c(escena.estado.parent))
    contenido_despues_239c = {
        ruta: contenido
        for ruta, contenido in _archivos_239c(escena.estado.parent).items()
        if ruta != Path("state.json")
    }
    esperado_239c = dict(estado_antes_239c)
    esperado_239c.update(
        {
            "status": "S_RUNNING",
            "current_phase": "S",
            "s_run": {
                "run_id": "run-239c",
                "sha": sha_239c,
                "intento": 1,
                "out_base": str(escena.base),
                "inicio": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    actual_239c = dict(estado_despues_239c)
    esperado_239c.pop("updated_at", None)
    actual_239c.pop("updated_at", None)
    assert salida_239c.rc == 3, f"c-04 rc visto={salida_239c.rc}"
    assert actual_239c == esperado_239c, f"c-04 estado visto={estado_despues_239c}"
    assert archivos_despues_239c == archivos_antes_239c, (
        f"c-04 ficheros vistos={archivos_despues_239c}"
    )
    assert contenido_despues_239c == contenido_antes_239c, (
        f"c-04 contenido visto={contenido_despues_239c}"
    )
    assert _ps_239c(escena) == [], f"c-04 PS vistas={_ps_239c(escena)}"
    assert _lanzamientos_239c(escena) == [], (
        f"c-04 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


def test_239c_c04_muerta_sigue_el_plan(tmp_path, monkeypatch):
    """Before: a prior detached suite is dead and no launch flag is supplied.
    During: resume through cp.main and let the existing S plan execute.
    After: S records its blocked evidence without invoking a new launch.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena)["pending_k_failures"]
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=20,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    estado_con_run_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    estado_con_run_239c["s_run"] = {
        "run_id": "run-239c",
        "sha": sha_239c,
        "intento": 1,
        "out_base": str(escena.base),
        "inicio": "2026-01-01T00:00:00+00:00",
    }
    escena.estado.write_text(json.dumps(estado_con_run_239c), encoding="ascii")
    logs_antes_239c = {path.name for path in escena.estado.parent.glob("s_*.log")}
    salida_239c = _orden_239c(escena, "resume")
    logs_despues_239c = {path.name for path in escena.estado.parent.glob("s_*.log")}
    _bloqueada_239c(escena, salida_239c, antes_239c, "c-04")
    assert logs_despues_239c - logs_antes_239c, f"c-04 logs vistos={logs_despues_239c}"
    assert _lanzamientos_239c(escena) == [], (
        f"c-04 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


@pytest.mark.parametrize("exit_code_239c", [78, 80], ids=["78", "80"])
@_WIN_239C
def test_239c_c05_repite_ps_y_lanza(tmp_path, monkeypatch, exit_code_239c):
    """Before: a suite stopped with a code that requires fresh PS evidence.
    During: resume with launch permission after aging the previous PS record.
    After: both PS repos run before one launch keeps the same attempt number.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    _envejecer_ps_239c(escena)
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=exit_code_239c,
        finished_at="2026-02-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    ps_239c = _ps_239c(escena)
    lanzamientos_239c = _lanzamientos_239c(escena)
    assert salida_239c.rc == 3, f"c-05 rc visto={salida_239c.rc}"
    assert [row["repo"] for row in ps_239c] == ["motor", "destino"], (
        f"c-05 PS vistas={ps_239c}"
    )
    assert len(lanzamientos_239c) == 1, f"c-05 lanzamientos vistos={lanzamientos_239c}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--intento") + 1] == "1", (
        f"c-05 intento visto={lanzamientos_239c[0]}"
    )
    assert (escena.estado.parent / "presuite-calls.jsonl").stat().st_mtime_ns < (
        escena.lanzador.parent / "lanzador.jsonl"
    ).stat().st_mtime_ns, f"c-05 orden temporal visto={ps_239c} {lanzamientos_239c}"


def test_239c_c05_ps_vuelve_a_fallar(tmp_path, monkeypatch):
    """Before: a repeat-PS suite attempt is followed by a failing PS marker.
    During: resume with the launch flag through the real PS phase.
    After: both PS calls are observed, no launch occurs, and phase PS blocks.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    _envejecer_ps_239c(escena)
    escena.marcador.touch()
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=80,
        finished_at="2026-02-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    state_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_239c.rc == 1, f"c-05 rc visto={salida_239c.rc}"
    assert state_239c["status"] == "BLOCKED", (
        f"c-05 status visto={state_239c['status']}"
    )
    assert state_239c["current_phase"] == "PS", (
        f"c-05 fase vista={state_239c['current_phase']}"
    )
    assert [row["repo"] for row in _ps_239c(escena)] == ["motor", "destino"], (
        f"c-05 PS vistas={_ps_239c(escena)}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-05 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


def test_239c_c05_ps_falla_por_candado_muerto(tmp_path, monkeypatch):
    """Before: PS0b records all five steps with one stale positive lock.
    During: run a flagged resume, then repeat it without launch permission.
    After: only the flagged failure prints the bounded lock-recovery command.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    _envejecer_ps_239c(escena)
    escena.marcador.touch()
    log_239c = escena.estado.parent / "presuite" / "motor" / "PS0b.log"
    log_239c.parent.mkdir(parents=True, exist_ok=True)
    log_239c.write_text(
        "\n".join(
            [
                "hermetic-environment: rc=0 OK",
                "role-gate: rc=0 OK",
                "pytest-lock: rc=1 pytest-lock: stale or malformed pid=5151",
                "foreign-pytest: rc=0 OK",
                "disk-free: rc=0 OK",
            ]
        )
        + "\n",
        encoding="ascii",
    )
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=80,
        finished_at="2026-02-01T00:01:00+00:00",
    )
    assert len(log_239c.read_text(encoding="ascii").splitlines()) == 5, (
        f"c-05 PS0b visto={log_239c.read_text(encoding='ascii')!r}"
    )
    salida_con_239c = _orden_239c(escena, "resume", bandera=True)
    state_con_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_con_239c.rc == 1, f"c-05 rc con bandera visto={salida_con_239c.rc}"
    assert state_con_239c["current_phase"] == "PS", (
        f"c-05 fase con bandera vista={state_con_239c['current_phase']}"
    )
    assert "--level unit -- <un fichero de test>" in salida_con_239c.err, (
        f"c-05 salida con bandera vista={salida_con_239c.err!r}"
    )
    assert "SOLTAR EL CANDADO:" in salida_con_239c.err, (
        f"c-05 soltar visto={salida_con_239c.err!r}"
    )
    assert (
        str(escena.motor / ".venv" / "Scripts" / "python.exe") in salida_con_239c.err
    ), f"c-05 runner visto={salida_con_239c.err!r}"
    salida_sin_239c = _orden_239c(escena, "resume")
    state_sin_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_sin_239c.rc == 1, f"c-05 rc sin bandera visto={salida_sin_239c.rc}"
    assert state_sin_239c["current_phase"] == "PS", (
        f"c-05 fase sin bandera vista={state_sin_239c['current_phase']}"
    )
    assert "--level unit -- <un fichero de test>" not in salida_sin_239c.err, (
        f"c-05 salida sin bandera vista={salida_sin_239c.err!r}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-05 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


def test_239c_c05_sin_bandera(tmp_path, monkeypatch):
    """Before: a repeat-PS suite run needs fresh evidence but no flag is given.
    During: resume through cp.main without suite-launch permission.
    After: PS repeats, S blocks, and the launcher records no launch.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena)["pending_k_failures"]
    _envejecer_ps_239c(escena)
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=78,
        finished_at="2026-02-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume")
    _bloqueada_239c(escena, salida_239c, antes_239c, "c-05")
    assert [row["repo"] for row in _ps_239c(escena)] == ["motor", "destino"], (
        f"c-05 PS vistas={_ps_239c(escena)}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-05 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


@_WIN_239C
def test_239c_c05_segundo_resume_no_repite(tmp_path, monkeypatch):
    """Before: a code-78 suite attempt is waiting for a fresh PS check.
    During: resume once without the flag, then resume with it without refabrication.
    After: the second resume launches attempt one without invoking PS again.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    _envejecer_ps_239c(escena)
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=78,
        finished_at="2026-02-01T00:01:00+00:00",
    )
    primera_239c = _orden_239c(escena, "resume")
    state_primera_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert primera_239c.rc == 1, f"c-05 primer rc visto={primera_239c.rc}"
    assert state_primera_239c["current_phase"] == "S", (
        f"c-05 primera fase vista={state_primera_239c['current_phase']}"
    )
    assert [row["repo"] for row in _ps_239c(escena)] == ["motor", "destino"], (
        f"c-05 primera PS vista={_ps_239c(escena)}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-05 primeros lanzamientos vistos={_lanzamientos_239c(escena)}"
    )
    (escena.lanzador.parent / "lanzador.jsonl").write_text("", encoding="ascii")
    (escena.estado.parent / "presuite-calls.jsonl").write_text("", encoding="ascii")
    segunda_239c = _orden_239c(escena, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena)
    assert segunda_239c.rc == 3, f"c-05 segundo rc visto={segunda_239c.rc}"
    assert _ps_239c(escena) == [], f"c-05 PS repetidas={_ps_239c(escena)}"
    assert len(lanzamientos_239c) == 1, f"c-05 lanzamientos vistos={lanzamientos_239c}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--intento") + 1] == "1", (
        f"c-05 intento visto={lanzamientos_239c[0]}"
    )


@_WIN_239C
def test_239c_c05_sin_hora_de_fin(tmp_path, monkeypatch):
    """Before: a code-78 suite attempt has no finished timestamp.
    During: resume with launch permission through the real close route.
    After: rerun PS, block in S, and expose the retry command without launching.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    sha_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))[
        "sha_by_repo"
    ]["motor"]
    _corrida_239c(escena_239c, sha_239c, 1, check=11, exit_code=78)
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-05")
    assert [row["repo"] for row in _ps_239c(escena_239c)] == ["motor", "destino"], (
        f"c-05 PS vistas={_ps_239c(escena_239c)}"
    )
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-05 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )
    assert "falta repetir PS" in salida_239c.err, (
        f"c-05 causa vista={salida_239c.err!r}"
    )
    assert "REANUDAR:" in salida_239c.err, f"c-05 reanudar ausente={salida_239c.err!r}"


@_WIN_239C
def test_239c_c06_roja_no_se_relanza(tmp_path, monkeypatch):
    """Before: the same SHA has a completed suite with a red runner result.
    During: resume with launch permission through the real S state machine.
    After: S records FAIL and one pending failure without relaunching.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena)["pending_k_failures"]
    sha_239c = json.loads(escena.estado.read_text(encoding="utf-8"))["sha_by_repo"][
        "motor"
    ]
    _corrida_239c(
        escena,
        sha_239c,
        1,
        check=11,
        exit_code=1,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    state_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    assert salida_239c.rc == 1, f"c-06 rc visto={salida_239c.rc}"
    assert state_239c["status"] == "BLOCKED", (
        f"c-06 status visto={state_239c['status']}"
    )
    assert state_239c["phases"]["S"]["verdict"] == "FAIL", (
        f"c-06 S vista={state_239c['phases']['S']}"
    )
    assert state_239c["current_phase"] == "PS_PENDIENTE", (
        f"c-06 fase vista={state_239c['current_phase']}"
    )
    assert len(state_239c["pending_k_failures"]) == len(antes_239c) + 1, (
        f"c-06 pendientes vistos={state_239c['pending_k_failures']}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-06 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


@_WIN_239C
def test_239c_c06_commit_nuevo_lanza(tmp_path, monkeypatch):
    """Before: a red suite belongs to an older motor SHA.
    During: commit a new motor HEAD and resume with launch permission.
    After: PS reruns and one launch targets the new SHA at attempt one.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    sha_viejo_239c = json.loads(escena.estado.read_text(encoding="utf-8"))[
        "sha_by_repo"
    ]["motor"]
    _corrida_239c(
        escena,
        sha_viejo_239c,
        1,
        check=11,
        exit_code=1,
        finished_at="2026-01-01T00:01:00+00:00",
    )
    sha_nuevo_239c = _commit(escena.motor, "new motor head 239c")
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena)
    assert sha_nuevo_239c != sha_viejo_239c, (
        f"c-06 SHAs vistos={sha_viejo_239c} {sha_nuevo_239c}"
    )
    assert salida_239c.rc == 3, f"c-06 rc visto={salida_239c.rc}"
    assert [row["repo"] for row in _ps_239c(escena)] == ["motor", "destino"], (
        f"c-06 PS vistas={_ps_239c(escena)}"
    )
    assert len(lanzamientos_239c) == 1, f"c-06 lanzamientos vistos={lanzamientos_239c}"
    assert (
        lanzamientos_239c[0][lanzamientos_239c[0].index("--sha") + 1] == sha_nuevo_239c
    ), f"c-06 SHA de lanzamiento visto={lanzamientos_239c[0]}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--intento") + 1] == "1", (
        f"c-06 intento visto={lanzamientos_239c[0]}"
    )


@_WIN_239C
def test_239c_c07_otro_arbol(tmp_path, monkeypatch):
    """Before: a real clone has the same HEAD but did not pass delivery PS.
    During: resume with the clone as motor-root and launch permission.
    After: S blocks before launch because delivery-tree identity differs.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena)["pending_k_failures"]
    clon_239c = tmp_path / "motor-clone-239c"
    _git(tmp_path, "clone", str(escena.motor), str(clon_239c))
    _install_production_fixtures(clon_239c)
    for relativo_239c in (
        "scripts/flight/check_presuite.py",
        "scripts/flight/launch_suite_detached.py",
    ):
        destino_239c = clon_239c / relativo_239c
        destino_239c.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(escena.motor / relativo_239c, destino_239c)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "close_pipeline.py",
        clon_239c / "scripts" / "flight" / "close_pipeline.py",
    )
    salida_239c = _orden_239c(escena, "resume", bandera=True, motor=clon_239c)
    _bloqueada_239c(escena, salida_239c, antes_239c, "c-07")
    assert "motor-root no es el arbol de entrega registrado" in salida_239c.err, (
        f"c-07 causa vista={salida_239c.err!r}"
    )
    assert _lanzamientos_239c(escena) == [], (
        f"c-07 lanzamientos vistos={_lanzamientos_239c(escena)}"
    )


@_WIN_239C
def test_239c_c07_arbol_registrado(tmp_path, monkeypatch):
    """Before: the registered delivery motor has passed the initial run.
    During: resume with that same motor and explicit launch permission.
    After: exactly one detached launch uses the registered clone path.
    """

    escena = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena)
    salida_239c = _orden_239c(escena, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena)
    assert salida_239c.rc == 3, f"c-07 rc visto={salida_239c.rc}"
    assert len(lanzamientos_239c) == 1, f"c-07 lanzamientos vistos={lanzamientos_239c}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--clone") + 1] == str(
        escena.motor
    ), f"c-07 arbol visto={lanzamientos_239c[0]}"


def _estado_con_corrida_239c(escena, sha_239c, intento_239c):
    """Before: launcher artifacts describe one detached suite attempt.
    During: persist the same five run fields in the pipeline state.
    After: leave state.json coherent with s.launch.json for resume.
    """

    state_239c = json.loads(escena.estado.read_text(encoding="utf-8"))
    state_239c["s_run"] = {
        "run_id": "run-239c",
        "sha": sha_239c,
        "intento": intento_239c,
        "out_base": str(escena.base),
        "inicio": "2026-01-01T00:00:00+00:00",
    }
    escena.estado.write_text(json.dumps(state_239c), encoding="ascii")


def _preparar_muerte_239c(escena, sha_239c, intento_239c, codigo_239c):
    """Before: a 239c scene has completed its initial close phases.
    During: fabricate one launcher outcome and matching pipeline run state.
    After: configure a dead or unmeasured suite attempt for resume.
    """

    if codigo_239c == "20":
        check_239c = 20
        exit_code_239c = None
        sin_estado_239c = False
    elif codigo_239c == "40":
        check_239c = 40
        exit_code_239c = None
        sin_estado_239c = True
    else:
        check_239c = 11
        exit_code_239c = int(codigo_239c)
        sin_estado_239c = False
    _corrida_239c(
        escena,
        sha_239c,
        intento_239c,
        check=check_239c,
        exit_code=exit_code_239c,
    )
    _estado_con_corrida_239c(escena, sha_239c, intento_239c)
    if sin_estado_239c:
        Path(str(escena.base) + ".state.json").unlink()


@_WIN_239C
def test_239c_c09_orden_aceptada(tmp_path, monkeypatch):
    """Before: the real close route can produce a detached launch command.
    During: parse the recorded launcher argv and the separated suite command.
    After: both real parsers accept the complete production ordering.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena_239c)
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    argv_239c = _llamadas_239c(escena_239c)[0]["argv"]
    launcher_239c = cp._load_suite_launcher()
    command_239c, launch_args_239c = launcher_239c._parse_main(argv_239c)
    cmd_239c = launch_args_239c.command
    parsed_239c = cp._parser().parse_args(cmd_239c[2:])
    assert salida_239c.rc == 3, f"c-09 rc visto={salida_239c.rc}"
    assert command_239c == "launch", f"c-09 subcomando visto={command_239c}"
    assert cmd_239c[:2] == [
        str(escena_239c.motor / ".venv" / "Scripts" / "python.exe"),
        str(escena_239c.motor / "scripts" / "flight" / "close_pipeline.py"),
    ], f"c-09 cmd visto={cmd_239c}"
    assert parsed_239c.command == "s-entrada", (
        f"c-09 comando separado visto={parsed_239c.command}"
    )
    assert parsed_239c.sha == cmd_239c[cmd_239c.index("--sha") + 1], (
        f"c-09 sha visto={parsed_239c.sha} cmd={cmd_239c}"
    )
    assert parsed_239c.intento == 1, f"c-09 intento visto={parsed_239c.intento}"


@_WIN_239C
def test_239c_c09_check_real(tmp_path, monkeypatch):
    """Before: real launcher artifacts are fabricated for five check outcomes.
    During: compare production _read_suite_run with the launcher's real check.
    After: S reads the same rc and text that the launcher emits.
    """

    del monkeypatch
    launcher_239c = cp._load_suite_launcher()
    cases_239c = (("0", None), ("20", None), ("10", 0), ("11", 1), ("40", None))
    for codigo_239c, exit_code_239c in cases_239c:
        project_239c = tmp_path / f"destino-{codigo_239c}-239c"
        state_dir_239c = (
            project_239c / ".agent" / "runtime" / "pipeline_close" / "p-239c"
        )
        state_dir_239c.mkdir(parents=True)
        state_path_239c = state_dir_239c / "state.json"
        context_239c = cp._make_context(project_239c, ROOT, "p-239c", state_path_239c)
        base_239c = state_dir_239c / "suite" / "s"
        base_239c.parent.mkdir(parents=True)
        sha_239c = "a" * 40
        launch_239c = {
            "run_id": f"run-{codigo_239c}-239c",
            "cmd": ["python", "close_pipeline.py", "--sha", sha_239c, "--intento", "1"],
            "launched_at": "2026-01-01T00:00:00+00:00",
        }
        Path(f"{base_239c}.launch.json").write_text(
            json.dumps(launch_239c), encoding="ascii"
        )
        state_239c = {"run_id": launch_239c["run_id"]}
        if codigo_239c in {"0", "20"}:
            creation_239c = launcher_239c._creation_filetime(os.getpid())
            assert isinstance(creation_239c, int), (
                f"c-09 creation visto={creation_239c} codigo={codigo_239c}"
            )
            state_239c.update(
                pid=os.getpid(),
                creation_filetime=creation_239c + (1 if codigo_239c == "20" else 0),
            )
        elif exit_code_239c is not None:
            state_239c["exit_code"] = exit_code_239c
        if codigo_239c != "40":
            Path(f"{base_239c}.state.json").write_text(
                json.dumps(state_239c), encoding="ascii"
            )
        observed_239c = cp._read_suite_run(context_239c)
        output_239c = io.StringIO()
        with contextlib.redirect_stdout(output_239c):
            real_rc_239c = launcher_239c.main(["check", "--out-base", str(base_239c)])
        assert observed_239c.rc == real_rc_239c, (
            f"c-09 rc codigo={codigo_239c} visto={observed_239c.rc} real={real_rc_239c}"
        )
        assert observed_239c.detail == output_239c.getvalue().strip(), (
            f"c-09 texto codigo={codigo_239c} visto={observed_239c.detail!r} "
            f"real={output_239c.getvalue()!r}"
        )
        if codigo_239c == "11":
            assert observed_239c.exit_code == 1, (
                f"c-09 exit_code visto={observed_239c.exit_code}"
            )


def _constantes_runner_239c():
    """Before: the production runner defines named sysexit constants.
    During: parse those assignments without importing or executing the runner.
    After: return the literal values used by the close contract tests.
    """

    tree_239c = ast.parse(
        (ROOT / "scripts" / "run_pytest_safe.py").read_text(encoding="utf-8")
    )
    result_239c = {}
    wanted_239c = {
        "EX_TEMPFAIL",
        "EX_RELEVO_IN_PROGRESS",
        "EX_ROLE_NOT_PERMITTED",
        "EX_PRE_SUITE_BLOCKED",
    }
    for node_239c in tree_239c.body:
        if isinstance(node_239c, ast.Assign):
            for target_239c in node_239c.targets:
                if isinstance(target_239c, ast.Name) and target_239c.id in wanted_239c:
                    result_239c[target_239c.id] = ast.literal_eval(node_239c.value)
    return result_239c


def test_239c_c09_codigos_que_gastan_intento(tmp_path, monkeypatch):
    """Before: runner constants are available in the production source.
    During: read their AST values and compare them to the close classification.
    After: every releasable runner failure spends a suite attempt.
    """

    del tmp_path, monkeypatch
    constants_239c = _constantes_runner_239c()
    for name_239c in (
        "EX_TEMPFAIL",
        "EX_RELEVO_IN_PROGRESS",
        "EX_ROLE_NOT_PERMITTED",
    ):
        value_239c = constants_239c[name_239c]
        assert value_239c in cp.SUITE_SPENT_CODES, (
            f"c-09 codigo gastado {name_239c} visto={value_239c} "
            f"conjunto={cp.SUITE_SPENT_CODES}"
        )


def test_239c_c09_codigo_que_repite_ps(tmp_path, monkeypatch):
    """Before: the runner and close entry expose their pre-suite codes.
    During: compare AST constants with the two close repeat-PS values.
    After: both entry rejection codes require another presuite pass.
    """

    del tmp_path, monkeypatch
    constants_239c = _constantes_runner_239c()
    entry_239c = constants_239c["EX_PRE_SUITE_BLOCKED"]
    assert entry_239c in cp.SUITE_REPEAT_PS_CODES, (
        f"c-09 codigo PS visto={entry_239c} conjunto={cp.SUITE_REPEAT_PS_CODES}"
    )
    assert cp.SUITE_ENTRY_REJECTED_RC in cp.SUITE_REPEAT_PS_CODES, (
        f"c-09 rechazo entrada visto={cp.SUITE_ENTRY_REJECTED_RC} "
        f"conjunto={cp.SUITE_REPEAT_PS_CODES}"
    )


@_WIN_239C
@pytest.mark.parametrize(
    "codigo_239c",
    ["20", "75", "76", "77", "124", "127", "40"],
    ids=["20", "75", "76", "77", "124", "127", "40"],
)
def test_239c_c10_primera_muerte(tmp_path, monkeypatch, codigo_239c):
    """Before: attempt one is dead or unmeasured and matches pipeline state.
    During: resume the real close route with suite launching enabled.
    After: launch exactly attempt two without invoking presuite again.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, codigo_239c)
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    state_after_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    assert salida_239c.rc == 3, f"c-10 rc visto={salida_239c.rc}"
    assert state_after_239c["pending_k_failures"] == antes_239c, (
        f"c-10 pendientes vistos={state_after_239c['pending_k_failures']}"
    )
    assert state_after_239c["current_phase"] == "S", (
        f"c-10 fase vista={state_after_239c['current_phase']}"
    )
    assert state_after_239c["status"] == "S_RUNNING", (
        f"c-10 status visto={state_after_239c['status']}"
    )
    assert _ps_239c(escena_239c) == [], f"c-10 PS vistas={_ps_239c(escena_239c)}"
    lanzamientos_239c = _lanzamientos_239c(escena_239c)
    assert len(lanzamientos_239c) == 1, f"c-10 lanzamientos vistos={lanzamientos_239c}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--intento") + 1] == "2", (
        f"c-10 intento visto={lanzamientos_239c[0]}"
    )


@_WIN_239C
@pytest.mark.parametrize(
    "codigo_239c",
    ["20", "75", "76", "77", "124", "127"],
    ids=["20", "75", "76", "77", "124", "127"],
)
def test_239c_c10_segunda_muerte(tmp_path, monkeypatch, codigo_239c):
    """Before: attempt two is already dead and matches pipeline state.
    During: resume the real close route with suite launching enabled.
    After: stop in S without a third launch or a resume instruction.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 2, codigo_239c)
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-10")
    assert "intentos agotados" in salida_239c.err, (
        f"c-10 causa vista={salida_239c.err!r}"
    )
    assert "REANUDAR:" not in salida_239c.err, (
        f"c-10 reanudar inesperado={salida_239c.err!r}"
    )
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-10 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )


@_WIN_239C
def test_239c_c10_segunda_sin_s_run(tmp_path, monkeypatch):
    """Before: attempt two is dead but pipeline state lacks s_run.
    During: resume through the real close command with launch permission.
    After: classify the durable launcher attempt and block without launching.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 2, "20")
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    state_239c.pop("s_run", None)
    escena_239c.estado.write_text(json.dumps(state_239c), encoding="utf-8")
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-10")
    assert "intentos agotados" in salida_239c.err, (
        f"c-10 causa vista={salida_239c.err!r}"
    )
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-10 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )


@_WIN_239C
def test_239c_c10_lanzador_rechaza(tmp_path, monkeypatch):
    """Before: attempt one is dead and the launcher will reject attempt two.
    During: resume twice while changing only the fake launch return code.
    After: the first launch is immutable and the second uses the same attempt.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, "20")
    launch_path_239c = Path(str(escena_239c.base) + ".launch.json")
    launch_before_239c = launch_path_239c.read_bytes()
    escena_239c.lanzador.write_text(
        json.dumps({"check": 20, "launch": 2}), encoding="ascii"
    )
    primera_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, primera_239c, antes_239c, "c-10")
    assert launch_path_239c.read_bytes() == launch_before_239c, (
        f"c-10 launch cambiado={launch_path_239c.read_bytes()!r}"
    )
    escena_239c.lanzador.write_text(
        json.dumps({"check": 20, "launch": 0}), encoding="ascii"
    )
    segunda_239c = _orden_239c(escena_239c, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena_239c)
    assert segunda_239c.rc == 3, f"c-10 segundo rc visto={segunda_239c.rc}"
    assert len(lanzamientos_239c) == 2, f"c-10 lanzamientos vistos={lanzamientos_239c}"
    assert [row[row.index("--intento") + 1] for row in lanzamientos_239c] == [
        "2",
        "2",
    ], f"c-10 intentos vistos={lanzamientos_239c}"


@_WIN_239C
@pytest.mark.parametrize(
    "caso_239c",
    ["ilegible", "sin_sha", "sin_intento"],
    ids=["ilegible", "sin_sha", "sin_intento"],
)
def test_239c_c10_corrida_incompleta(tmp_path, monkeypatch, caso_239c):
    """Before: launcher metadata is malformed or lacks one identity field.
    During: resume through the real close route with launch permission.
    After: preserve the launch artifact and block without a new launch.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _corrida_239c(escena_239c, sha_239c, 1, check=20)
    launch_path_239c = Path(str(escena_239c.base) + ".launch.json")
    if caso_239c == "ilegible":
        launch_path_239c.write_text("{", encoding="ascii")
    else:
        launch_239c = json.loads(launch_path_239c.read_text(encoding="ascii"))
        command_239c = launch_239c["cmd"]
        if caso_239c == "sin_sha":
            command_239c = [
                item_239c
                for item_239c in command_239c
                if item_239c not in {"--sha", sha_239c}
            ]
        else:
            command_239c = [
                item_239c
                for item_239c in command_239c
                if item_239c not in {"--intento", "1"}
            ]
        launch_239c["cmd"] = command_239c
        launch_path_239c.write_text(json.dumps(launch_239c), encoding="ascii")
    _estado_con_corrida_239c(escena_239c, sha_239c, 1)
    launch_before_239c = launch_path_239c.read_bytes()
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-10")
    assert "s.launch.json" in salida_239c.err, (
        f"c-10 artefacto citado={salida_239c.err!r}"
    )
    assert launch_path_239c.read_bytes() == launch_before_239c, (
        f"c-10 launch cambiado={launch_path_239c.read_bytes()!r}"
    )
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-10 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )


@_WIN_239C
def test_239c_c10_sha_nuevo(tmp_path, monkeypatch):
    """Before: a dead attempt belongs to an older motor SHA.
    During: create a new motor commit and resume through the real route.
    After: presuite reruns and the new SHA starts at attempt one.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    _inicio_239c(escena_239c)
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    old_sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, old_sha_239c, 1, "20")
    new_sha_239c = _commit(escena_239c.motor, "new motor head 239c")
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena_239c)
    assert new_sha_239c != old_sha_239c, (
        f"c-10 SHAs vistos={old_sha_239c} {new_sha_239c}"
    )
    assert salida_239c.rc == 3, f"c-10 rc visto={salida_239c.rc}"
    assert [row["repo"] for row in _ps_239c(escena_239c)] == ["motor", "destino"], (
        f"c-10 PS vistas={_ps_239c(escena_239c)}"
    )
    assert len(lanzamientos_239c) == 1, f"c-10 lanzamientos vistos={lanzamientos_239c}"
    assert (
        lanzamientos_239c[0][lanzamientos_239c[0].index("--sha") + 1] == new_sha_239c
    ), f"c-10 SHA de lanzamiento visto={lanzamientos_239c[0]}"
    assert lanzamientos_239c[0][lanzamientos_239c[0].index("--intento") + 1] == "1", (
        f"c-10 intento visto={lanzamientos_239c[0]}"
    )


@_WIN_239C
def test_239c_c10_sin_bandera(tmp_path, monkeypatch):
    """Before: a dead attempt is present and the launch flag is absent.
    During: resume through the real close command without launch permission.
    After: remain blocked in S without invoking the launcher.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, "20")
    salida_239c = _orden_239c(escena_239c, "resume")
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-10")
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-10 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )


@_WIN_239C
def test_239c_c11_candado_tomado(tmp_path, monkeypatch):
    """Before: the suite close lock is held by another closer.
    During: resume through the real launch-enabled close route.
    After: S blocks without spending an attempt or launching.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, "20")
    launcher_239c = cp._load_suite_launcher()
    lock_path_239c = escena_239c.base.parent / "cierre.lock"
    lock_239c = launcher_239c._open_lock(lock_path_239c)
    try:
        salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
        _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-11")
        assert lock_239c.fileno() >= 0, f"c-11 candado visto={lock_239c}"
        assert _lanzamientos_239c(escena_239c) == [], (
            f"c-11 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
        )
    finally:
        launcher_239c._close_lock(lock_239c)


@_WIN_239C
def test_239c_c11_candado_puesto_al_lanzar(tmp_path, monkeypatch):
    """Before: a first resume is blocked by the real close lock.
    During: release it and resume again through the real launcher path.
    After: one launch observes the lock held and the lock is free afterward.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, "20")
    launcher_239c = cp._load_suite_launcher()
    lock_path_239c = escena_239c.base.parent / "cierre.lock"
    lock_239c = launcher_239c._open_lock(lock_path_239c)
    try:
        primera_239c = _orden_239c(escena_239c, "resume", bandera=True)
        _bloqueada_239c(escena_239c, primera_239c, antes_239c, "c-11")
        assert _lanzamientos_239c(escena_239c) == [], (
            f"c-11 primeros lanzamientos={_lanzamientos_239c(escena_239c)}"
        )
    finally:
        launcher_239c._close_lock(lock_239c)
    segunda_239c = _orden_239c(escena_239c, "resume", bandera=True)
    lanzamientos_239c = _lanzamientos_239c(escena_239c)
    lock_records_239c = [
        item["lock_taken"]
        for item in _llamadas_239c(escena_239c)
        if "lock_taken" in item
    ]
    assert segunda_239c.rc == 3, f"c-11 segundo rc visto={segunda_239c.rc}"
    assert len(lanzamientos_239c) == 1, f"c-11 lanzamientos vistos={lanzamientos_239c}"
    assert lock_records_239c == [True], (
        f"c-11 candado del lanzador visto={lock_records_239c}"
    )
    lock_after_239c = launcher_239c._open_lock(lock_path_239c)
    try:
        assert lock_after_239c.fileno() >= 0, (
            f"c-11 candado final visto={lock_after_239c}"
        )
    finally:
        launcher_239c._close_lock(lock_after_239c)


@_WIN_239C
def test_239c_c11_corrida_leida_dentro(tmp_path, monkeypatch):
    """Before: attempt one is dead and the close lock is available.
    During: replace lock acquisition so it writes attempt two after locking.
    After: the locked read sees attempt two and performs no launch.
    """

    escena_239c = _escena_239c(tmp_path, monkeypatch)
    antes_239c = _inicio_239c(escena_239c)["pending_k_failures"]
    state_239c = json.loads(escena_239c.estado.read_text(encoding="utf-8"))
    sha_239c = state_239c["sha_by_repo"]["motor"]
    _preparar_muerte_239c(escena_239c, sha_239c, 1, "20")
    launcher_239c = cp._load_suite_launcher()
    original_239c = launcher_239c._open_lock

    def open_lock_239c(path_239c):
        """Before: the close lock is requested. During: replace artifacts after locking. After: return the held lock."""

        handle_239c = original_239c(path_239c)
        if handle_239c:
            _preparar_muerte_239c(escena_239c, sha_239c, 2, "20")
        return handle_239c

    monkeypatch.setattr(launcher_239c, "_open_lock", open_lock_239c)
    salida_239c = _orden_239c(escena_239c, "resume", bandera=True)
    _bloqueada_239c(escena_239c, salida_239c, antes_239c, "c-11")
    assert "intentos agotados" in salida_239c.err, (
        f"c-11 causa vista={salida_239c.err!r}"
    )
    assert _lanzamientos_239c(escena_239c) == [], (
        f"c-11 lanzamientos vistos={_lanzamientos_239c(escena_239c)}"
    )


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
