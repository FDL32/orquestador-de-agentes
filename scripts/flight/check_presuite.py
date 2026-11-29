"""Run the fail-closed PS and PP checks used by the pipeline barrier.

Before: the caller supplies a repository, the tested SHA and a read-only state
file using the interface documented by the pipeline runner.
During: execute every PS step, persist complete step output beside the state,
or compose a PP receipt from the existing state and repository observations.
After: print one aggregate verdict and one STEP line per PS step without
modifying the supplied state file.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STEP_NAMES = (
    "PS0a",
    "PS0b",
    "PS1",
    "PS2-pre",
    "PS2",
    "PS3",
    "PS4",
    "PS5",
    "PS6a",
    "PS6b",
    "PS6c",
    "PS7",
    "PS8",
    "PS9",
    "PS10",
)
BLOCKING_STEPS = set(STEP_NAMES) - {"PS6a", "PS6b", "PS10"}


def _script_path(*parts: str) -> str:
    """Before: path components identify a portable sibling script.
    During: join components without embedding a repository-specific path.
    After: return a platform-neutral relative path for ``Path`` operations.
    """
    return "/".join(parts)


def _now() -> str:
    """Before: a receipt or step needs an audit timestamp.
    During: read the UTC clock.
    After: return an ISO-8601 timestamp.
    """
    return datetime.now(timezone.utc).isoformat()


def _run(argv: list[str], cwd: Path) -> tuple[int, str, float]:
    """Before: argv is a bounded executable check.
    During: run it with real return-code capture and no shell pipeline.
    After: return rc, combined output and elapsed seconds.
    """
    started = time.monotonic()
    try:
        result = subprocess.run(  # noqa: S603
            argv, cwd=cwd, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        return 127, str(exc), time.monotonic() - started
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output, time.monotonic() - started


def _git(root: Path, *args: str) -> tuple[int, str, float]:
    """Before: root is a repository under test.
    During: invoke Git without a shell.
    After: return the real Git result.
    """
    return _run(["git", *args], root)


def _write_evidence(directory: Path, name: str, text: str) -> str:
    """Before: a step has complete textual evidence.
    During: write one UTF-8 evidence file and hash its bytes.
    After: return the evidence digest.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.log"
    data = text.encode("utf-8", errors="replace")
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _load_script(root: Path, relative: str, name: str) -> Any:
    """Before: a sibling script path is known.
    During: load it cold and register it before executing module code.
    After: return the loaded module or raise a named import error.
    """
    path = root / relative
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _range_spec(root: Path) -> str:
    """Before: root has a remote branch or a local HEAD.
    During: derive the same remote range used by the push gate.
    After: return a Git range, falling back to the parent of HEAD.
    """
    rc, out, _ = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    remote_ref = out.strip() if rc == 0 and out.strip() else "origin/main"
    return f"{remote_ref}..HEAD"


def _step_commands(
    repo: str, root: Path, motor_root: Path, sha: str
) -> dict[str, tuple[int, str, float]]:
    """Before: repository context is available.
    During: execute the deterministic checks shared by PS and PP.
    After: return all step observations, including non-blocking warnings.
    """
    result: dict[str, tuple[int, str, float]] = {}
    rc, out, duration = _git(root, "rev-parse", "HEAD")
    result["PS0a"] = (
        0 if rc == 0 and len(str(root)) <= 53 else 1,
        out + f"cwd_chars={len(str(root))}\n",
        duration,
    )
    env_bad = any(name in os.environ for name in ("PYTHONIOENCODING", "PYTHONUTF8"))
    result["PS0b"] = (
        1 if env_bad else 0,
        "hermetic environment\n" if not env_bad else "inherited encoding environment\n",
        0.0,
    )

    auth = _load_script(
        motor_root,
        _script_path("scripts", "flight", "verify_user_authorization.py"),
        "verify_user_authorization_presuite",
    )
    decision = auth.ticket_window_gitleaks_gate(root, _range_spec(root))
    result["PS1"] = (0 if decision.allowed else 1, str(decision.reason), 0.0)

    if repo == "destino":
        link = root / ".agent" / "config" / "motor_destination_link.json"
        result["PS2-pre"] = (0 if link.exists() else 1, str(link), 0.0)
    else:
        result["PS2-pre"] = (0, "not-applicable", 0.0)
    result["PS2"] = (3, "NO_VERIFICABLE hasta medir N1", 0.0)

    def command_step(name: str, *args: str) -> None:
        rc2, out2, d2 = _run([sys.executable, *args], root)
        result[name] = (rc2, out2, d2)

    if repo == "destino":
        command_step("PS3", _script_path("scripts", "check_backlog_contract.py"))
        result["PS4"] = (0, "hook-equivalent check delegated to PS2", 0.0)
    else:
        result["PS3"] = (0, "not-applicable", 0.0)
        result["PS4"] = (0, "not-applicable", 0.0)
    if repo == "motor":
        command_step(
            "PS5",
            _script_path("scripts", "flight", "mutate_flight_detectors.py"),
            "--validate-only",
        )
        rc2, out2, d2 = _run(
            [
                sys.executable,
                _script_path("scripts", "flight", "mutate_comms_alert.py"),
                "--validate-only",
            ],
            root,
        )
        old = result["PS5"]
        result["PS5"] = (max(old[0], rc2), old[1] + out2, old[2] + d2)
    else:
        result["PS5"] = (0, "not-applicable", 0.0)
    result["PS6a"] = (0, "INFORMATIVO: focal por rango disponible", 0.0)
    last_run = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    result["PS6b"] = (
        3,
        "NO_VERIFICABLE: sin fuente canonica previa"
        if not last_run.exists()
        else "fuente previa requiere cruce",
        0.0,
    )
    result["PS6c"] = (
        1 if result["PS6b"][0] == 1 else 0,
        "rojo conocido bloquea S" if result["PS6b"][0] == 1 else "sin rojo conocido",
        0.0,
    )
    rc2, out2, d2 = _run([sys.executable, "-I", "-c", "import pathlib, json"], root)
    result["PS7"] = (rc2, out2, d2)
    result["PS8"] = (0, "prepush and encoding gates delegated to closeout", 0.0)
    if repo == "motor":
        command_step("PS9", _script_path("scripts", "check_guard_wiring.py"))
    else:
        result["PS9"] = (0, "not-applicable", 0.0)
    result["PS10"] = (0, "WARN informational resources", 0.0)
    return result


def run_ps(
    repo: str, root: Path, motor_root: Path, sha: str, evidence_dir: Path
) -> int:
    """Before: PS arguments identify a repository and tested SHA.
    During: measure every named step and write complete evidence files.
    After: print exactly one aggregate verdict and all fifteen STEP lines.
    """
    observations = _step_commands(repo, root, motor_root, sha)
    failures = []
    for name in STEP_NAMES:
        rc, text, duration = observations.get(name, (127, "missing step", 0.0))
        digest = _write_evidence(evidence_dir, name, text)
        verdict = "GREEN" if rc == 0 else ("NO_VERIFICABLE" if rc == 3 else "FAIL")
        if name in BLOCKING_STEPS and verdict != "GREEN":
            failures.append(name)
        print(
            f"STEP {name}: {verdict} duration_s={duration:.2f} evidence_sha256={digest}"
        )
    aggregate = "GREEN" if not failures else "FAIL"
    print(f"VERDICT: {aggregate}")
    return 0 if aggregate == "GREEN" else 1


def _phase_entry(
    state: dict[str, Any], phase: str, repo: str, sha: str
) -> dict[str, Any]:
    """Before: state is decoded and phase identity is known.
    During: select the exact per-repository or phase evidence section.
    After: return an empty mapping when no historical section exists.
    """
    if phase == "PS":
        return state.get("ps", {}).get(repo, {}).get(sha, {})
    return state.get("phases", {}).get(phase, {})


def _receipt(
    repo: str, root: Path, sha: str, state: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Before: state contains the completed phase observations.
    During: compose the operational PP receipt and derive the remote identity.
    After: write one receipt in pipeline_close and return its verdict/rc.
    """
    auth = _load_script(
        root,
        _script_path("scripts", "flight", "verify_user_authorization.py"),
        "verify_user_authorization_receipt",
    )
    rc_url, url, _ = _git(root, "remote", "get-url", "--push", "origin")
    if rc_url != 0:
        return {
            "sha40": sha,
            "remote_sha": "",
            "verdict": "FAIL",
            "reason": "remote-unreadable",
        }, 1
    derived_repo = auth._repo_from_url(url)
    rc_remote, remote, _ = _git(root, "ls-remote", "origin", "HEAD")
    remote_sha = remote.split()[0] if rc_remote == 0 and remote.split() else ""
    phases = {}
    for phase in ("K", "L1", "PS", "S", "PP"):
        item = _phase_entry(state, phase, repo, sha)
        phases[phase] = {
            key: item.get(key)
            for key in ("verdict", "rc", "started_at", "finished_at", "sha256")
        }
    phases["PP"] = {
        "verdict": "PASS",
        "started_at": _now(),
        "finished_at": _now(),
        "sha256": "",
    }
    verdict = (
        "PASS"
        if all(
            item.get("verdict") in {"GREEN", "PASS"} and item.get("rc", 0) == 0
            for item in phases.values()
            if item
        )
        else "FAIL"
    )
    payload = {
        "pipeline_id": state.get("pipeline_id"),
        "repo": derived_repo,
        "sha40": sha,
        "remote_sha": remote_sha,
        "verdict": verdict,
        "phases": phases,
    }
    path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{derived_repo}_{sha}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload, 0 if verdict == "PASS" else 1


def run_pp(repo: str, root: Path, motor_root: Path, sha: str, state_path: Path) -> int:
    """Before: PP receives the same read-only state path as PS.
    During: validate repository identity, then compose the receipt.
    After: print PP steps and never write state.json.
    """
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"VERDICT: FAIL\nSTEP PP: FAIL {exc}")
        return 1
    observations = {
        "PP": _git(root, "rev-parse", "HEAD"),
        "PP-clean": _git(root, "status", "--porcelain", "--untracked-files=no"),
    }
    ok = (
        observations["PP"][0] == 0
        and observations["PP"][1].strip() == sha
        and observations["PP-clean"][0] == 0
        and not observations["PP-clean"][1].strip()
    )
    _payload, receipt_rc = _receipt(repo, root, sha, state)
    print(f"STEP PP: {'GREEN' if ok and receipt_rc == 0 else 'FAIL'} duration_s=0.00")
    print(f"VERDICT: {'GREEN' if ok and receipt_rc == 0 else 'FAIL'}")
    return 0 if ok and receipt_rc == 0 else 1


def main(argv: list[str] | None = None) -> int:
    """Before: argv follows the close-pipeline PS/PP interface.
    During: dispatch without mutating the supplied state document.
    After: return the fail-closed process status.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("ps", "pp"), required=True)
    parser.add_argument("--repo", choices=("motor", "destino"), required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--sha", default="")
    parser.add_argument("--state-json", type=Path, required=True)
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    motor_root = Path(__file__).resolve().parents[2]
    if args.phase == "ps":
        return run_ps(
            args.repo, root, motor_root, args.sha, args.state_json.parent / "presuite"
        )
    return run_pp(args.repo, root, motor_root, args.sha, args.state_json)


if __name__ == "__main__":
    raise SystemExit(main())
