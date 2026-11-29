"""Tests for the PS/PP command boundary."""

from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.flight import check_presuite


ROOT = Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path.parent, "init", "--initial-branch=main", str(path))
    (path / "file.txt").write_text("fixture\n", encoding="utf-8")
    _git(path, "add", "file.txt")
    _git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return path


def _green_state(sha: str, repo: str = "motor") -> dict:
    return {
        "pipeline_id": "p1",
        "phases": {
            "K": {"verdict": "GREEN", "rc": 0},
            "L1": {"verdict": "GREEN", "rc": 0},
            "S": {
                "verdict": "GREEN",
                "rc": 0,
                "started_at": "state-suite-start",
                "finished_at": "state-suite-finish",
                "tested_sha": sha,
            },
        },
        "ps": {
            repo: {
                sha: {
                    "verdict": "GREEN",
                    "rc": 0,
                    "sha": sha,
                }
            }
        },
    }


def _write_last_run(root: Path) -> None:
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "started_at": "last-run-suite-start",
                "finished_at": "last-run-suite-finish",
            }
        ),
        encoding="utf-8",
    )


def test_run_ps_measures_all_steps_after_failures(tmp_path, monkeypatch, capsys):
    """Before: one early step fails and later steps remain measurable.
    During: run the production PS formatter with deterministic observations.
    After: all fifteen step records exist and the aggregate is fail-closed.
    """
    observations = {
        name: (1 if name == "PS1" else 0, f"output-{name}\n", 0.01)
        for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(check_presuite, "_step_commands", lambda *args: observations)

    rc = check_presuite.run_ps(
        "motor", tmp_path, tmp_path, "a" * 40, tmp_path / "evidence"
    )

    assert rc == 1
    output = capsys.readouterr().out
    assert output.count("STEP ") == 15
    assert "STEP PS10:" in output
    assert "VERDICT: FAIL" in output
    assert len(list((tmp_path / "evidence").glob("*.log"))) == 15


def test_run_pp_writes_repo_derived_receipt_without_state_mutation(
    tmp_path, monkeypatch, capsys
):
    """Before: a real-shaped state document and repository observations exist.
    During: compose PP using the remote-derived repository key.
    After: the receipt is discoverable and state.json bytes are unchanged.
    """
    state_path = tmp_path / "state.json"
    state = _green_state("a" * 40)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    before = state_path.read_bytes()
    _write_last_run(tmp_path)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)

    def fake_git(root, *args):
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args == ("ls-remote", "origin", "HEAD"):
            return 0, "b" * 40 + "\tHEAD\n", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return 0, "c" * 40 + "\trefs/heads/main\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, "a" * 40 + "\n", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:00:00+00:00")
    rc = check_presuite.run_pp("motor", tmp_path, tmp_path, "a" * 40, state_path)

    assert rc == 0
    assert state_path.read_bytes() == before
    receipt = (
        tmp_path
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_actual_{'a' * 40}.json"
    )
    assert json.loads(receipt.read_text(encoding="utf-8"))["repo"] == "actual"
    assert "VERDICT: GREEN" in capsys.readouterr().out


def test_receipt_uses_main_ref_instead_of_remote_symbolic_head(tmp_path, monkeypatch):
    """Before: remote HEAD names another branch than main.
    During: compose the receipt against the explicit refs/heads/main ref.
    After: remote_sha is main's SHA, so reverting to HEAD makes this test red.
    """
    state_path = tmp_path / "state.json"
    sha = "a" * 40
    state_path.write_text(json.dumps(_green_state(sha)), encoding="utf-8")
    _write_last_run(tmp_path)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)

    def fake_git(root, *args):
        del root
        if args == ("remote", "get-url", "--push", "origin"):
            return 0, "https://example.invalid/actual.git\n", 0.0
        if args == ("ls-remote", "origin", "HEAD"):
            return 0, "b" * 40 + "\tother-branch\n", 0.0
        if args == ("ls-remote", "origin", "refs/heads/main"):
            return 0, "c" * 40 + "\trefs/heads/main\n", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    payload, rc = check_presuite._receipt(
        "motor", tmp_path, tmp_path, sha, json.loads(state_path.read_text())
    )

    assert rc == 0
    assert payload["remote_sha"] == "c" * 40


def test_receipt_records_and_enforces_tested_sha_invariant(tmp_path, monkeypatch):
    """Before: all phases report the pushed SHA, then S reports another one.
    During: build two receipts and enforce the four-way tested-SHA equality.
    After: equal SHAs pass; the deliberate mismatch fails with its reason.
    """
    state_path = tmp_path / "state.json"
    sha = "a" * 40
    state = _green_state(sha)
    state["phases"]["K"]["tested_sha"] = sha
    state["phases"]["L1"]["tested_sha"] = sha
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(tmp_path)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "c" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    payload, rc = check_presuite._receipt("motor", tmp_path, tmp_path, sha, state)
    assert rc == 0
    assert payload["verdict"] == "PASS"
    assert all(
        payload["phases"][phase]["tested_sha"] == sha
        for phase in ("K", "L1", "PS", "S", "PP")
    )

    state["phases"]["S"]["tested_sha"] = "d" * 40
    payload, rc = check_presuite._receipt("motor", tmp_path, tmp_path, sha, state)
    assert rc == 1
    assert payload["verdict"] == "FAIL"
    assert "tested-sha-mismatch" in payload["reason"]
    assert "S=" in payload["reason"]


def test_receipt_uses_last_run_window_for_suite_phase(tmp_path, monkeypatch):
    """Before: phases.S contains seal-verification timestamps.
    During: provide a distinct pytest-safe last-run suite window.
    After: receipt S timestamps come only from last-run.json.
    """
    state_path = tmp_path / "state.json"
    sha = "a" * 40
    state = _green_state(sha)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _write_last_run(tmp_path)

    class Auth:
        @staticmethod
        def _repo_from_url(url):
            return "actual"

    monkeypatch.setattr(check_presuite, "_load_script", lambda *args: Auth)
    monkeypatch.setattr(
        check_presuite,
        "_git",
        lambda root, *args: (
            (0, "https://example.invalid/actual.git\n", 0.0)
            if args == ("remote", "get-url", "--push", "origin")
            else (0, "c" * 40 + "\trefs/heads/main\n", 0.0)
            if args == ("ls-remote", "origin", "refs/heads/main")
            else (0, "", 0.0)
        ),
    )

    payload, rc = check_presuite._receipt("motor", tmp_path, tmp_path, sha, state)
    assert rc == 0
    assert payload["phases"]["S"]["started_at"] == "last-run-suite-start"
    assert payload["phases"]["S"]["finished_at"] == "last-run-suite-finish"
    assert payload["phases"]["S"]["started_at"] != state["phases"]["S"]["started_at"]


def test_run_pp_loads_authorizer_from_motor_when_destination_has_no_script(
    tmp_path, monkeypatch
):
    """Before: destination and motor are separate Git sandboxes.
    During: run the destination PP path with the real motor authorizer.
    After: no FileNotFoundError is raised and the derived receipt is written.
    """
    destino = _init_repo(tmp_path / "destino")
    motor = ROOT
    sha = "a" * 40
    state_path = destino / "state.json"
    state_path.write_text(json.dumps(_green_state(sha, "destino")), encoding="utf-8")
    _write_last_run(destino)

    def fake_git(root, *args):
        del root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/destino.git\n", 0.0
        if args[:2] == ("ls-remote", "origin"):
            return 0, "b" * 40 + "\tHEAD\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, sha + "\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    assert check_presuite.run_pp("destino", destino, motor, sha, state_path) == 0
    receipt = (
        destino
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_destino_{sha}.json"
    )
    assert json.loads(receipt.read_text(encoding="utf-8"))["repo"] == "destino"


@pytest.mark.parametrize(
    "condition", ["environment", "role", "lock", "foreign", "disk"]
)
def test_ps0b_each_condition_fails_independently(tmp_path, monkeypatch, condition):
    """Before: exactly one of PS0b's five conditions is violated.
    During: measure the complete PS0b observation set.
    After: the violated condition is the only FAIL and the aggregate is FAIL.
    """
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.setattr(check_presuite, "_ps0b_role_gate", lambda *_: (0, "role ok"))
    monkeypatch.setattr(check_presuite, "_ps0b_lock_check", lambda *_: (0, "lock ok"))
    monkeypatch.setattr(
        check_presuite, "_ps0b_foreign_pytest", lambda *_: (0, "foreign ok")
    )
    if condition == "environment":
        monkeypatch.setenv("PYTHONUTF8", "1")
    elif condition == "role":
        monkeypatch.setattr(
            check_presuite, "_ps0b_role_gate", lambda *_: (1, "role fail")
        )
    elif condition == "lock":
        monkeypatch.setattr(
            check_presuite, "_ps0b_lock_check", lambda *_: (1, "lock stale")
        )
    elif condition == "foreign":
        monkeypatch.setattr(
            check_presuite, "_ps0b_foreign_pytest", lambda *_: (1, "foreign fail")
        )
    else:
        monkeypatch.setattr(
            check_presuite.shutil,
            "disk_usage",
            lambda *_: type("Usage", (), {"free": 1})(),
        )

    rc, output = check_presuite._ps0b_observations(tmp_path, ROOT)

    assert rc == 1
    failed = [line for line in output.splitlines() if "rc=1" in line]
    assert len(failed) == 1
    assert condition in failed[0]


def test_ps2_runs_a_red_precommit_hook(tmp_path):
    """Before: a sandbox has a real pre-push hook that exits red.
    During: invoke the same pre-commit stage as the production hook.
    After: PS2 preserves the hook's non-zero return code and output.
    """
    root = _init_repo(tmp_path / "red-hook")
    (root / ".pre-commit-config.yaml").write_text(
        """repos:
  - repo: local
    hooks:
      - id: red-hook
        name: red-hook
        entry: python -c 'import sys; sys.exit(1)'
        language: system
        stages: [pre-push]
        always_run: true
""",
        encoding="utf-8",
    )
    rc, output, _ = check_presuite._run_precommit_prepush(root)
    assert rc != 0
    assert "red-hook" in output


def test_ps2_runs_a_green_precommit_hook(tmp_path):
    """Before: a sandbox has a real pre-push hook that exits green.
    During: invoke the production pre-push stage.
    After: PS2 reports the real zero return code.
    """
    root = _init_repo(tmp_path / "green-hook")
    (root / ".pre-commit-config.yaml").write_text(
        """repos:
  - repo: local
    hooks:
      - id: green-hook
        name: green-hook
        entry: python -c 'import sys; sys.exit(0)'
        language: system
        stages: [pre-push]
        always_run: true
""",
        encoding="utf-8",
    )
    rc, output, _ = check_presuite._run_precommit_prepush(root)
    assert rc == 0
    assert "green-hook" in output


def test_ps4_and_ps8_use_the_push_wrapper_rc(tmp_path, monkeypatch):
    """Before: the push wrapper has a real red subprocess result.
    During: build PS observations for a destination.
    After: both PS4 and PS8 expose that result instead of a fixed GREEN.
    """
    monkeypatch.setattr(check_presuite, "_ps0b_observations", lambda *_: (0, "ok"))
    monkeypatch.setattr(
        check_presuite, "_run_precommit_prepush", lambda *_: (0, "ok", 0.0)
    )
    monkeypatch.setattr(check_presuite, "_cold_imports", lambda *_: (0, "ok", 0.0))
    monkeypatch.setattr(
        check_presuite,
        "_run_prepush_6p",
        lambda *_: (1, "ruff check synthetic failure", 0.1),
    )
    monkeypatch.setattr(
        check_presuite,
        "_load_script",
        lambda *args: type(
            "Auth",
            (),
            {
                "ticket_window_gitleaks_gate": staticmethod(
                    lambda *_: type("D", (), {"allowed": True, "reason": "ok"})()
                ),
            },
        ),
    )
    monkeypatch.setattr(check_presuite, "_git", lambda *_: (0, "", 0.0))
    monkeypatch.setattr(check_presuite, "_run", lambda *_: (0, "ok", 0.0))

    observations = check_presuite._step_commands("destino", tmp_path, ROOT, "a" * 40)
    assert observations["PS4"][0] == 1
    assert observations["PS8"][0] == 1


def test_ps7_detects_a_cold_import_failure(tmp_path):
    """Before: a touched script raises during an isolated import.
    During: run the PS7 cold-import helper with Python isolated mode.
    After: the real import failure is returned as non-zero evidence.
    """
    script = tmp_path / "scripts" / "flight" / "broken_script.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise RuntimeError('cold import broken')\n", encoding="utf-8")
    rc, output, _ = check_presuite._cold_imports(
        tmp_path, ("scripts.flight.broken_script",)
    )
    assert rc != 0
    assert "cold import broken" in output


def test_wired_via_has_the_only_code_literal_at_its_call_site():
    """Before: close_pipeline declares one dynamic check_presuite call site.
    During: inspect executable AST literals and the wiring policy citation.
    After: the only non-docstring literal is the cited call-site line.
    """
    path = ROOT / "scripts" / "flight" / "close_pipeline.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    literals = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or node.value != "check_presuite.py":
            continue
        parent = parents.get(node)
        if isinstance(parent, ast.Expr) and parent.value is node:
            continue
        literals.append(node)
    assert len(literals) == 1
    line = literals[0].lineno
    policy = (ROOT / "scripts" / "guard_wiring_policy.yaml").read_text(encoding="utf-8")
    assert f"close_pipeline.py:{line}" in policy


def test_run_pipeline_records_fifteen_real_presuite_steps(tmp_path, monkeypatch):
    """Before: K/L1/S/P/L2 are simulated green while PS/PP use _default_phase.
    During: load close_pipeline by file location and exercise its subprocess seam.
    After: each PS repository state has all fifteen parsed step records.
    """
    spec = importlib.util.spec_from_file_location(
        "close_pipeline_m47", ROOT / "scripts" / "flight" / "close_pipeline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    motor = _init_repo(tmp_path / "motor")
    destino = _init_repo(tmp_path / "destino")
    guard_path = motor / "scripts" / "flight" / "check_presuite.py"
    guard_path.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "flight" / "check_presuite.py", guard_path)
    output = "".join(f"STEP PS{i}: GREEN\n" for i in range(15)) + "VERDICT: GREEN\n"
    original_run = module.subprocess.run

    class Completed:
        returncode = 0
        stdout = output
        stderr = ""

    def fake_run(argv, *args, **kwargs):
        if any("check_presuite.py" in str(item) for item in argv):
            return Completed()
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    def phase_runner(phase, context, state):
        if phase in {"PS", "PP"}:
            return module._default_phase(phase, context, state)
        return {"verdict": "GREEN", "rc": 0, "output": f"{phase}: GREEN\n"}

    result = module.run_pipeline(
        project_root=destino,
        motor_root=motor,
        pipeline_id="m47",
        phase_runner=phase_runner,
    )
    data = json.loads(result.state_path.read_text(encoding="utf-8"))
    for repo in ("motor", "destino"):
        sha = data["sha_by_repo"][repo]
        assert len(data[f"ps.{repo}.{sha}"]["steps"]) == 15
        assert all(
            set(step) == {"name", "verdict"}
            for step in data[f"ps.{repo}.{sha}"]["steps"]
        )


def test_real_pp_receipt_is_accepted_and_three_rejections_are_typed(
    tmp_path, monkeypatch
):
    """Before: run_pp writes a receipt at the production-derived repo key.
    During: feed that real receipt through the production reader and mutate one
        rejection at a time.
    After: accepted, invalid, SHA-mismatch and missing-location outcomes differ.
    """
    from scripts.flight import verify_user_authorization as auth

    root = _init_repo(tmp_path / "motor")
    sha = "a" * 40
    state_path = root / "state.json"
    state_path.write_text(json.dumps(_green_state(sha)), encoding="utf-8")
    _write_last_run(root)

    def fake_git(repo_root, *args):
        del repo_root
        if args[:3] == ("remote", "get-url", "--push"):
            return 0, "https://example.invalid/production-repo.git\n", 0.0
        if args[:2] == ("ls-remote", "origin"):
            return 0, "b" * 40 + "\tHEAD\n", 0.0
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, sha + "\n", 0.0
        if args[:2] == ("status", "--porcelain"):
            return 0, "", 0.0
        return 0, "", 0.0

    monkeypatch.setattr(check_presuite, "_git", fake_git)
    assert check_presuite.run_pp("motor", root, ROOT, sha, state_path) == 0
    repo_key = auth._repo_from_url("https://example.invalid/production-repo.git")
    receipt = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{repo_key}_{sha}.json"
    )
    assert auth._read_pp_receipt(root, repo_key, sha)[1] is None

    invalid = json.loads(receipt.read_text(encoding="utf-8"))
    invalid.pop("verdict")
    receipt.write_text(json.dumps(invalid), encoding="utf-8")
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-invalid"

    invalid["verdict"] = "PASS"
    invalid["sha40"] = "c" * 40
    receipt.write_text(json.dumps(invalid), encoding="utf-8")
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-sha-mismatch"

    receipt.unlink()
    non_candidate = root / "not-a-receipt-location"
    non_candidate.mkdir()
    (non_candidate / f"receipt_{repo_key}_{sha}.json").write_text(
        json.dumps(invalid), encoding="utf-8"
    )
    assert auth._read_pp_receipt(root, repo_key, sha)[1] == "pp-receipt-missing"
