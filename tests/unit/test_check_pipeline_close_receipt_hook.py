from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from scripts import check_guard_wiring as wiring, check_push_authority as authority
from scripts.flight import check_pipeline_close_receipt as receipt, check_presuite


MOTOR_ROOT = Path(__file__).resolve().parents[2]


def _git(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env=env, check=False
    )


def _real_push_sandbox(tmp_path: Path) -> tuple[Path, Path, str]:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    assert _git(tmp_path, "init", "--bare", str(remote)).returncode == 0
    assert _git(remote, "config", "receive.denyDeleteCurrent", "ignore").returncode == 0
    assert _git(tmp_path, "init", "-b", "main", str(work)).returncode == 0
    assert _git(work, "config", "user.name", "239d-test").returncode == 0
    assert _git(work, "config", "user.email", "239d@example.invalid").returncode == 0
    (work / "README").write_text("initial\n", encoding="utf-8")
    assert _git(work, "add", "README").returncode == 0
    assert _git(work, "commit", "-m", "initial").returncode == 0
    assert _git(work, "remote", "add", "origin", str(remote)).returncode == 0
    session = work / ".agent" / "runtime" / "session"
    session.mkdir(parents=True)
    (session / "session_type.json").write_text(
        json.dumps({"tipo": "desarrollo", "declared_at": "2026-12-03T00:00:00+00:00"}),
        encoding="utf-8",
    )
    hook = work / ".git" / "hooks" / "pre-push"
    hook.write_text(
        f'#!/bin/sh\nexec python "{MOTOR_ROOT / "scripts" / "check_push_authority.py"}" --native "$1" "$2"\n',
        encoding="utf-8",
        newline="\n",
    )
    with contextlib.suppress(OSError):
        hook.chmod(hook.stat().st_mode | 0o111)
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    return remote, work, sha


def _write_real_receipt(work: Path, sha: str) -> None:
    phases = {
        "K": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:01:00+00:00",
            "sha256": "k",
        },
        "L1": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:01:01+00:00",
            "finished_at": "2026-01-01T00:02:00+00:00",
            "sha256": "l",
        },
        "PS": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:02:01+00:00",
            "finished_at": "2026-01-01T00:03:00+00:00",
            "sha256": "p",
            "sha": sha,
        },
        "S": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:03:01+00:00",
            "finished_at": "2026-01-01T00:04:00+00:00",
            "sha256": "s",
            "tested_sha": sha,
        },
        "PP": {
            "verdict": "GREEN",
            "rc": 0,
            "started_at": "2026-01-01T00:04:01+00:00",
            "finished_at": "2026-01-01T00:05:00+00:00",
            "sha256": "q",
            "tested_sha": sha,
        },
    }
    path = work / ".agent" / "runtime" / "pipeline_close"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"receipt_{work.name}_{sha}.json").write_text(
        json.dumps(
            {"sha40": sha, "remote_sha": "b" * 40, "verdict": "PASS", "phases": phases}
        ),
        encoding="utf-8",
    )


def _push(work: Path, *args: str, enforce: bool = False) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if enforce:
        env["PIPELINE_CLOSE_RECEIPT_ENFORCE"] = "1"
    else:
        env.pop("PIPELINE_CLOSE_RECEIPT_ENFORCE", None)
    refspec = args or ("main",)
    return _git(work, "push", "origin", *refspec, env=env)


def test_native_receipt_warning_is_fail_open(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        authority, "write_manifest", lambda *args: tmp_path / "manifest"
    )
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    rc = authority.native_gate(
        tmp_path,
        "origin",
        "url",
        f"refs/heads/main {'a' * 40} refs/heads/main {'0' * 40}\n",
        env={},
    )
    assert rc == 0
    assert "recibo" in capsys.readouterr().err.lower()


def test_native_receipt_enforcement_rejects(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PIPELINE_CLOSE_RECEIPT_ENFORCE", "1")
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        authority, "write_manifest", lambda *args: tmp_path / "manifest"
    )
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    assert (
        authority.native_gate(
            tmp_path,
            "origin",
            "url",
            f"x {'a' * 40} refs/heads/main {'0' * 40}\n",
            env={"PIPELINE_CLOSE_RECEIPT_ENFORCE": "1"},
        )
        == 1
    )


def test_main_deletion_warns_even_when_old_sha_has_a_valid_receipt(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        authority, "write_manifest", lambda *args: tmp_path / "manifest"
    )
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    old_sha = "a" * 40
    monkeypatch.setattr(
        authority.check_pipeline_close_receipt,
        "verify",
        lambda *args, **kwargs: authority.check_pipeline_close_receipt.VerifyResult(
            True, "recibo conforme"
        ),
    )
    raw = f"(delete) {'0' * 40} refs/heads/main {old_sha}\n"
    assert authority.native_gate(tmp_path, "origin", "url", raw, env={}) == 0
    assert "borrado" in capsys.readouterr().err.lower()


def test_main_deletion_rejects_in_enforcement_even_with_valid_old_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(authority, "git_common_dir", lambda _root: tmp_path / ".git")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(authority, "evaluate", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        authority.check_pipeline_close_receipt,
        "verify",
        lambda *args, **kwargs: authority.check_pipeline_close_receipt.VerifyResult(
            True, "recibo conforme"
        ),
    )
    raw = f"(delete) {'0' * 40} refs/heads/main {'a' * 40}\n"
    assert (
        authority.native_gate(
            tmp_path,
            "origin",
            "url",
            raw,
            env={"PIPELINE_CLOSE_RECEIPT_ENFORCE": "1"},
        )
        == 1
    )


def test_guard_wiring_requires_dotted_module_import_form() -> None:
    good = wiring._python_invocations(
        "import scripts.flight.check_pipeline_close_receipt as check_pipeline_close_receipt\n"
        "check_pipeline_close_receipt.verify(root, sha, root)\n"
    )
    bad = wiring._python_invocations(
        "from scripts.flight import check_pipeline_close_receipt\n"
        "check_pipeline_close_receipt.verify(root, sha, root)\n"
    )
    assert ("check_pipeline_close_receipt.py", 1) in good
    assert not any(name == "check_pipeline_close_receipt.py" for name, _ in bad)


def test_real_bare_push_without_receipt_warns_but_enforce_rejects(
    tmp_path: Path,
) -> None:
    _remote, work, _sha = _real_push_sandbox(tmp_path)
    warning = _push(work)
    assert warning.returncode == 0, warning.stderr
    (work / "README").write_text("second\n", encoding="utf-8")
    assert _git(work, "add", "README").returncode == 0
    assert _git(work, "commit", "-m", "second").returncode == 0
    rejected = _push(work, enforce=True)
    assert rejected.returncode != 0
    assert "recibo" in rejected.stderr.lower()


def test_real_bare_push_with_receipt_passes_in_both_modes(tmp_path: Path) -> None:
    _remote, work, sha = _real_push_sandbox(tmp_path)
    _write_real_receipt(work, sha)
    assert _push(work).returncode == 0
    (work / "README").write_text("second\n", encoding="utf-8")
    assert _git(work, "add", "README").returncode == 0
    assert _git(work, "commit", "-m", "second").returncode == 0
    new_sha = _git(work, "rev-parse", "HEAD").stdout.strip()
    _write_real_receipt(work, new_sha)
    assert _push(work, enforce=True).returncode == 0


def test_real_precommit_push_warns_visibly_without_native_manifest(
    tmp_path: Path,
) -> None:
    """B2(d): pre-commit's real pre-push hook warns visibly and stays fail-open."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    assert _git(tmp_path, "init", "--bare", str(remote)).returncode == 0
    assert _git(tmp_path, "init", "-b", "main", str(work)).returncode == 0
    assert _git(work, "config", "user.name", "239d-test").returncode == 0
    assert _git(work, "config", "user.email", "239d@example.invalid").returncode == 0
    (work / "README").write_text("initial\n", encoding="utf-8")
    session = work / ".agent" / "runtime" / "session"
    session.mkdir(parents=True)
    (session / "session_type.json").write_text(
        json.dumps({"tipo": "desarrollo"}), encoding="utf-8"
    )
    config = work / ".pre-commit-config.yaml"
    config.write_text(
        """repos:
  - repo: local
    hooks:
      - id: check-push-authority
        name: check push authority
        entry: python {}
        language: system
        pass_filenames: false
        always_run: true
        stages: [pre-push]
        verbose: true
""".format(str(MOTOR_ROOT / "scripts" / "check_push_authority.py").replace("\\", "/")),
        encoding="utf-8",
    )
    assert (
        _git(work, "add", "README", ".agent", ".pre-commit-config.yaml").returncode == 0
    )
    assert _git(work, "commit", "-m", "initial").returncode == 0
    assert _git(work, "remote", "add", "origin", str(remote)).returncode == 0
    env = os.environ.copy()
    env["PRE_COMMIT_HOME"] = str(tmp_path / "pre-commit-home")
    installed = subprocess.run(
        [sys.executable, "-m", "pre_commit", "install", "-t", "pre-push"],
        cwd=work,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr
    assert not (work / ".git" / "hooks" / "pre-push.legacy").exists()
    result = _git(work, "push", "-u", "origin", "main", env=env)
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "recibo de cierre NO VERIFICADO" in combined


@pytest.mark.parametrize("enforce", [False, True])
def test_real_main_deletion_without_receipt_is_warn_or_rejected(
    tmp_path: Path, enforce: bool
) -> None:
    _remote, work, sha = _real_push_sandbox(tmp_path)
    _write_real_receipt(work, sha)
    assert _push(work, enforce=True).returncode == 0
    result = _push(work, "--delete", "main", enforce=enforce)
    assert (result.returncode != 0) is enforce
    assert "borrado" in result.stderr.lower()


@pytest.mark.parametrize("enforce", [False, True])
def test_real_main_creation_without_receipt_is_warn_or_rejected(
    tmp_path: Path, enforce: bool
) -> None:
    _remote, work, _sha = _real_push_sandbox(tmp_path)
    # The first push is the creation of remote main; no receipt is present.
    result = _push(work, enforce=enforce)
    assert (result.returncode != 0) is enforce
    assert "recibo" in result.stderr.lower()


def test_real_end_to_end_ensayo_receipt_then_blocking_push(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PS ensayo precedes PP receipt creation and the enforced push accepts.

    Before: a real Git push sandbox has no close receipt.
    During: run the production PS and PP entry points, then perform the native
        enforced push.  PS executes all named checks and can take tens of
        seconds on a real machine; that cost is intentional for this path test.
    After: ensayo tolerates the absent receipt, PP writes the real receipt, and
        the enforced push returns zero.  A forced non-ensayo PS verifier fails
        before receipt creation, proving that the ensayo branch is exercised.
    """
    _remote, work, sha = _real_push_sandbox(tmp_path)
    assert _push(work).returncode == 0
    (work / "README").write_text("candidate\n", encoding="utf-8")
    assert _git(work, "add", "README").returncode == 0
    assert _git(work, "commit", "-m", "candidate").returncode == 0
    remote_sha = sha
    sha = _git(work, "rev-parse", "HEAD").stdout.strip()

    state = {
        "pipeline_id": "WOT-2026-239d-test",
        "state_path": str(tmp_path / "state.json"),
        "sha_by_repo": {"motor": sha},
        "remote_sha_by_repo": {"motor": remote_sha},
        "phases": {
            phase: {
                "verdict": "GREEN",
                "rc": 0,
                "started_at": f"2026-01-01T00:0{index}:00+00:00",
                "finished_at": f"2026-01-01T00:0{index}:30+00:00",
                "duration_s": 30.0,
                "sha256": phase.lower(),
                "tested_sha": sha if phase == "S" else None,
            }
            for index, phase in enumerate(("K", "L1", "S"), start=1)
        },
        "evidence": {phase: {"sha256": phase.lower()} for phase in ("K", "L1", "S")},
    }
    state["ps.motor." + sha] = {
        "verdict": "GREEN",
        "rc": 0,
        "started_at": "2026-01-01T00:02:00+00:00",
        "finished_at": "2026-01-01T00:02:30+00:00",
        "output": "PS: GREEN\n",
        "sha": sha,
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(
        check_presuite,
        "_run_precommit_prepush",
        lambda _root: (0, "pre-push checks green", 0.0),
    )

    ps_rc = check_presuite.run_ps(
        "motor",
        work,
        MOTOR_ROOT,
        sha,
        state_path.parent / "presuite" / "motor",
        state=state,
    )
    ps_output = capsys.readouterr().out
    assert ps_rc != 0  # Other sandbox-only PS checks are intentionally visible.
    assert "STEP PS2: GREEN" in ps_output
    assert "recibo-ensayo" not in ps_output
    assert not list(
        (work / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )

    original_receipt_verify = check_presuite._receipt_verify

    def force_real_receipt(*args, **kwargs):
        del kwargs
        return receipt.verify(*args, ensayo=False)

    monkeypatch.setattr(check_presuite, "_receipt_verify", force_real_receipt)
    mutant_rc = check_presuite.run_ps(
        "motor",
        work,
        MOTOR_ROOT,
        sha,
        tmp_path / "mutant-evidence",
        state=state,
    )
    assert mutant_rc != 0
    mutant_output = capsys.readouterr().out
    assert "STEP PS2: FAIL" in mutant_output
    assert "recibo" in (tmp_path / "mutant-evidence" / "PS2.log").read_text(
        encoding="utf-8"
    )
    monkeypatch.setattr(check_presuite, "_receipt_verify", original_receipt_verify)

    # The ensayo run above intentionally leaves a noisy PS sidecar.  PP is
    # exercised as a successful production path, so publish a fresh, complete
    # GREEN sidecar before asking it to build the receipt; the legacy state
    # summary must not be used to mask the noisy run.
    green_observations = {
        name: (0, f"output-{name}\n", 0.01) for name in check_presuite.STEP_NAMES
    }
    monkeypatch.setattr(
        check_presuite, "_step_commands", lambda *args: green_observations
    )
    original_now = check_presuite._now
    monkeypatch.setattr(check_presuite, "_now", lambda: "2026-01-01T00:02:00+00:00")
    assert (
        check_presuite.run_ps(
            "motor",
            work,
            MOTOR_ROOT,
            sha,
            state_path.parent / "presuite" / "motor",
            state=state,
        )
        == 0
    )
    monkeypatch.setattr(check_presuite, "_now", original_now)

    suite_record = work / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    suite_record.parent.mkdir(parents=True, exist_ok=True)
    suite_record.write_text(
        json.dumps(
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": sha,
                "level": "all",
                "args_mode": "default_discovery",
                "started_at": "2026-01-01T00:03:00+00:00",
                "finished_at": "2026-01-01T00:04:00+00:00",
                "duration_s": 60.0,
            }
        ),
        encoding="utf-8",
    )
    (suite_record.parent / "run_history.jsonl").write_text(
        json.dumps(
            {
                "status": "finished",
                "exit_code": 0,
                "tested_commit_sha": sha,
                "level": "all",
                "args_mode": "default_discovery",
                "started_at": "2026-01-01T00:03:00+00:00",
                "finished_at": "2026-01-01T00:04:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    pp_rc = check_presuite.run_pp("motor", work, MOTOR_ROOT, sha, state_path)
    receipt_files = list(
        (work / ".agent" / "runtime" / "pipeline_close").glob("receipt_*.json")
    )
    assert pp_rc == 0, json.dumps(
        json.loads(receipt_files[0].read_text(encoding="utf-8"))
        if receipt_files
        else {"receipt": "missing"}
    )
    assert receipt.verify(work, sha, work).ok
    pushed = _push(work, enforce=True)
    assert pushed.returncode == 0, pushed.stderr
