"""Run the fail-closed PS and PP checks used by the pipeline barrier.

Before: the caller supplies a repository, the tested SHA and a read-only state
file using the interface documented by the pipeline runner.
During: execute every PS step, including the motor-only PS13 rehearsal check,
    persist complete step output beside the state, or compose a PP receipt from
    the existing state and repository observations.
After: print one aggregate verdict and one STEP line per PS step without
modifying the supplied state file.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


try:
    from . import declared_phase
except ImportError:
    _declared_path = Path(__file__).resolve().with_name("declared_phase.py")
    _declared_spec = importlib.util.spec_from_file_location(
        "_presuite_declared_phase", _declared_path
    )
    if _declared_spec is None or _declared_spec.loader is None:
        raise ImportError("no se pudo cargar declared_phase.py") from None
    declared_phase = importlib.util.module_from_spec(_declared_spec)
    sys.modules[_declared_spec.name] = declared_phase
    _declared_spec.loader.exec_module(declared_phase)


STEP_NAMES = (
    "PS0a",
    "PS0b",
    "PS1",
    "PS2-pre",
    "PS2-clean",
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
    "PS11",
    "PS12",
    "PS13",
)
BLOCKING_STEPS = set(STEP_NAMES) - {"PS6a", "PS6b", "PS10"}
BINARY_VERDICT_STEPS = frozenset({"PS2"})
COLD_IMPORT_MODULES = (
    "scripts.flight.check_presuite",
    "scripts.run_pytest_safe",
    "scripts.flight.verify_user_authorization",
)
MIN_FREE_DISK_BYTES = 100 * 1024 * 1024
# 3600 s is 2.2x the longest measured PS step (1615 s) in the 2026-12-22
# snapshot; it leaves margin without turning a slow but valid step into FAIL.
STEP_TIMEOUT_S = 3600
# Keep registry probing short so an unavailable runner cannot consume the PS step timeout.
PS13_REGISTRY_TIMEOUT_S = 60
PS6B_NO_SOURCE_MESSAGE = (
    "NO_VERIFICABLE WARN: no hay fuente PS6b anterior; K-delta no verificable"
)
PS6B_PARALLEL_RED_PREFIX = "rojo en paralelo del mismo SHA"
_PS11_LIVE_STATES = frozenset(
    {
        "pending",
        "blocked",
        "deferred",
        "ready-for-review",
        "awaiting-manager",
        "completed-partial",
    }
)
_PS11_MARKER_OPEN_RE = re.compile(r"\[RIESGO_ROJO_SUITE")
_PS11_MARKER_RE = re.compile(
    r"\[RIESGO_ROJO_SUITE:\s*"
    r"ticket=(?P<ticket>[^;]+);\s*"
    r"superficie=(?P<surface>[^;]+);\s*"
    r"caduca=(?P<expiry>\d{4}-\d{2}-\d{2})\]"
)
_PS11_OVERRIDE_OPEN_RE = re.compile(r"OVERRIDE_RIESGO_ROJO_SUITE")
_PS11_OVERRIDE_RE = re.compile(
    r"OVERRIDE_RIESGO_ROJO_SUITE:\s*"
    r"usuario=(?P<user>[^;]+);\s*"
    r"fecha=(?P<date>\d{4}-\d{2}-\d{2});\s*"
    r"vigente_hasta=(?P<valid_until>\d{4}-\d{2}-\d{2})"
)

# The loader must come from the sealing tree because it compares that tree's fingerprints.
_PS13_REGISTRY_PROBE = """import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
import scripts.run_pytest_safe as runner

registry, reason, path = runner._load_shard_acceptance_registry()
print(json.dumps({
    "mode": getattr(registry, "mode", None),
    "processes": getattr(registry, "processes", None),
    "reason": reason,
    "path": str(path),
    "runner": str(Path(runner.__file__).resolve()),
}, ensure_ascii=True))
"""


def _script_path(*parts: str) -> str:
    """Before: path components identify a portable sibling script.
    During: join components without embedding a repository-specific path.
    After: return a platform-neutral relative path for ``Path`` operations.
    """
    return "/".join(parts)


def _receipt_verify(repo: Path, sha: str, motor_root: Path, *, ensayo: bool) -> Any:
    """Load the sibling receipt guard when this script runs from a copied tree."""
    path = Path(__file__).with_name("check_pipeline_close_receipt.py")
    spec = importlib.util.spec_from_file_location(
        "check_pipeline_close_receipt_ps", path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.verify(repo, sha, motor_root, ensayo=ensayo)


def _now() -> str:
    """Before: a receipt or step needs an audit timestamp.
    During: read the UTC clock.
    After: return an ISO-8601 timestamp.
    """
    return datetime.now(timezone.utc).isoformat()


def _kill_process_tree(process: subprocess.Popen[bytes]) -> bool:
    """Before: ``process`` is the direct child of a timed-out bounded run.
    During: request termination of that child and every descendant, using the
        platform tree primitive and never an unbounded wait.
    After: return whether the tree termination request was accepted.
    """
    if os.name == "nt":
        try:
            taskkill = (
                Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
                / "System32"
                / "taskkill.exe"
            )
            result = subprocess.run(  # noqa: S603
                [str(taskkill), "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        try:
            process.kill()
        except OSError:
            return False
        return False
    return True


def _decode_bounded_output(data: bytes, encoding: str, errors: str) -> str:
    """Before: ``data`` is one captured child stream.
    During: decode with the caller contract and normalize all common line
        endings to the same form as ``subprocess`` text mode.
    After: return deterministic textual output, including replacement chars
        when the caller requested ``errors='replace'``.
    """
    return (
        data.decode(encoding, errors=errors).replace("\r\n", "\n").replace("\r", "\n")
    )


def run_bounded(
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    encoding: str,
    errors: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Before: ``argv`` identifies a child process with a finite timeout.
    During: capture both streams in temporary files, wait only for the direct
        child, and terminate its process tree when the bound expires.
    After: return a CompletedProcess-compatible result with decoded output;
        timeout returns rc 124, marks ``timed_out`` and retains every byte
        written before the cut; a child that exits with rc 124 is not marked.
    """
    with (
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
        popen_kwargs: dict[str, object] = {
            "cwd": cwd,
            "env": env,
            "stdout": stdout_file,
            "stderr": stderr_file,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(argv, **popen_kwargs)  # noqa: S603
        timed_out = False
        tree_requested = True
        child_confirmed_dead = True
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            tree_requested = _kill_process_tree(process)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child_confirmed_dead = False
        except BaseException:
            with suppress(BaseException):
                _kill_process_tree(process)
            with suppress(BaseException):
                process.wait(timeout=10)
            raise
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = _decode_bounded_output(stdout_file.read(), encoding, errors)
        stderr = _decode_bounded_output(stderr_file.read(), encoding, errors)
        if not timed_out:
            completed = subprocess.CompletedProcess(
                argv, process.returncode, stdout, stderr
            )
            completed.timed_out = False
            return completed

        details = []
        if not tree_requested:
            details.append("muerte del arbol no confirmada")
        if not child_confirmed_dead:
            details.append("muerte del hijo no confirmada")
        if not stdout and not stderr:
            details.append("sin salida parcial")
        else:
            details.append("salida parcial conservada")
        command = " ".join(str(part) for part in argv)
        message = f"TIMEOUT tras {timeout_s:g} s: {command} ({'; '.join(details)})"
        prefix = "" if (stdout + stderr).endswith("\n") else "\n"
        stderr = f"{stderr}{prefix}{message}\n"
        completed = subprocess.CompletedProcess(argv, 124, stdout, stderr)
        completed.timed_out = True
        return completed


def _run(
    argv: list[str], cwd: Path, env: dict[str, str] | None = None
) -> tuple[int, str, float]:
    """Before: argv is a bounded executable check.
    During: run it with real return-code capture, an optional explicit
        environment, and no shell pipeline.
    After: return rc, combined output and elapsed seconds.
    """
    started = time.monotonic()
    try:
        result = run_bounded(
            argv,
            cwd=cwd,
            env=env,
            timeout_s=STEP_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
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


def _write_ps_sidecar(path: Path, payload: dict[str, Any]) -> None:
    """Before: ``payload`` is the complete PS result and evidence index.
    During: publish it through a sibling temporary file, flush, fsync, and replace.
    After: readers see either a complete previous sidecar or the complete new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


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


def _ps0b_role_gate(
    root: Path,
    motor_root: Path,
    repo: str = "motor",
    state: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Measure the active role marker without inventing a process identity.

    Before: ``root`` is the checkout under test and ``motor_root`` contains the
        canonical role-gate implementation.
    During: read the controller-owned TURN projection and reuse its evaluator.
    After: return GREEN for an explicit Manager/exemption, DECLARADO for the
        closed destination role exception, FAIL for an explicit non-Manager
        role, or NO_VERIFICABLE when no role marker is readable.
    """
    try:
        gate = _load_script(
            motor_root,
            _script_path("scripts", "check_manager_role_for_suite.py"),
            "check_manager_role_for_suite_presuite",
        )
        turn_path = root / ".agent" / "collaboration" / "TURN.md"
        exemption = getattr(gate, "SELFCHECK_EXEMPT_ENV", "")
        if exemption and os.environ.get(exemption, "").strip():
            allowed, reason = gate.evaluate_role_gate(root, env=dict(os.environ))
            return (0 if allowed else 1), f"role-gate: {reason}"
        if not turn_path.is_file():
            return 3, f"role-gate: NO_VERIFICABLE marker absent: {turn_path}"
        role = gate.read_turn_role(turn_path)
        if role is None:
            return 3, f"role-gate: NO_VERIFICABLE marker unreadable: {turn_path}"
        allowed, reason = gate.evaluate_role_gate(root, env=dict(os.environ))
        if not allowed and repo == "destino" and role.upper() == "BUILDER":
            pipeline_id = state.get("pipeline_id") if isinstance(state, dict) else None
            sha_by_repo = state.get("sha_by_repo") if isinstance(state, dict) else None
            motor_sha = (
                sha_by_repo.get("motor") if isinstance(sha_by_repo, dict) else None
            )
            if (
                isinstance(pipeline_id, str)
                and pipeline_id
                and isinstance(motor_sha, str)
            ):
                declaration = declared_phase.load_and_validate(
                    root,
                    pipeline_id,
                    declared_phase.PS0B_ROLE_PHASE,
                    motor_sha,
                )
                if declaration.ok:
                    return (
                        0,
                        "role-gate: DECLARADO repo=destino scope=PS0b-role",
                    )
        return (0 if allowed else 1), f"role-gate: {reason}"
    except (OSError, ImportError, AttributeError) as exc:
        return 3, f"role-gate: NO_VERIFICABLE ({type(exc).__name__}: {exc})"


def _ps0b_lock_check(root: Path, motor_root: Path) -> tuple[int, str]:
    """Reuse pytest-safe liveness semantics to reject a present lock."""
    lock_path = root / ".agent" / "runtime" / "pytest-safe" / "pytest.lock"
    if not lock_path.exists():
        return 0, "pytest-lock: absent"
    try:
        runner = _load_script(
            motor_root,
            _script_path("scripts", "run_pytest_safe.py"),
            "run_pytest_safe_presuite_lock",
        )
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0) or 0)
        if pid and runner.is_pid_running(pid):
            return 1, f"pytest-lock: active pid={pid}"
        return 1, f"pytest-lock: stale or malformed pid={pid}"
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
        AttributeError,
    ) as exc:
        return 1, f"pytest-lock: unreadable ({type(exc).__name__}: {exc})"


def _ps0b_foreign_pytest(root: Path, motor_root: Path) -> tuple[int, str]:
    """Reuse pytest-safe process census and fail on another pytest session."""
    del root
    try:
        runner = _load_script(
            motor_root,
            _script_path("scripts", "run_pytest_safe.py"),
            "run_pytest_safe_presuite_foreign",
        )
        counts, errors = runner._probe_foreign_pytest()
        if counts is None:
            return 3, f"foreign-pytest: NO_VERIFICABLE {'; '.join(errors)}"
        if counts.get("sessions", 0):
            return 1, f"foreign-pytest: {counts}"
        return 0, f"foreign-pytest: {counts}"
    except (OSError, ImportError, AttributeError) as exc:
        return 3, f"foreign-pytest: NO_VERIFICABLE ({type(exc).__name__}: {exc})"


def _ps0b_observations(
    root: Path,
    motor_root: Path,
    repo: str = "motor",
    state: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Measure all five PS0b conditions and preserve each individual result."""
    checks: list[tuple[str, int, str]] = []
    env_bad = [
        name for name in ("PYTHONIOENCODING", "PYTHONUTF8") if name in os.environ
    ]
    checks.append(
        (
            "hermetic-environment",
            1 if env_bad else 0,
            "FAIL inherited: " + ", ".join(env_bad)
            if env_bad
            else "GREEN absent encoding variables",
        )
    )
    role_rc, role_text = _ps0b_role_gate(root, motor_root, repo, state)
    checks.append(("role-gate", role_rc, role_text))
    lock_rc, lock_text = _ps0b_lock_check(root, motor_root)
    checks.append(("pytest-lock", lock_rc, lock_text))
    foreign_rc, foreign_text = _ps0b_foreign_pytest(root, motor_root)
    checks.append(("foreign-pytest", foreign_rc, foreign_text))
    try:
        free = shutil.disk_usage(root).free
        disk_rc = 0 if free >= MIN_FREE_DISK_BYTES else 1
        disk_text = f"disk-free: {free} bytes (minimum {MIN_FREE_DISK_BYTES})"
    except OSError as exc:
        disk_rc = 3
        disk_text = f"disk-free: NO_VERIFICABLE ({type(exc).__name__}: {exc})"
    checks.append(("disk-free", disk_rc, disk_text))
    rc = (
        1
        if any(item[1] == 1 for item in checks)
        else (3 if any(item[1] == 3 for item in checks) else 0)
    )
    return rc, "\n".join(
        f"{name}: rc={check_rc} {text}" for name, check_rc, text in checks
    ) + "\n"


def _run_precommit_prepush(
    root: Path, env: dict[str, str] | None = None
) -> tuple[int, str, float]:
    """Before: root has the remote range used by the push under test.
    During: run pre-commit's pre-push hooks over remote-to-HEAD changes using
        the supplied environment when one is provided.
    After: return the hook executor's unmodified rc, output, and duration.
    """
    range_spec = _range_spec(root)
    from_ref, to_ref = range_spec.split("..", maxsplit=1)
    argv = [
        sys.executable,
        "-m",
        "pre_commit",
        "run",
        "--hook-stage",
        "pre-push",
        "--from-ref",
        from_ref,
        "--to-ref",
        to_ref,
    ]
    if env is None:
        return _run(argv, root)
    return _run(argv, root, env)


def _run_prepush_6p(root: Path, motor_root: Path) -> tuple[int, str, float]:
    """Run the push wrapper and encoding guard with the push repository root."""
    started = time.monotonic()
    prepush = motor_root / "scripts" / "prepush_check.py"
    encoding = motor_root / "scripts" / "check_encoding_guard.py"
    rc_pre, out_pre, _ = _run(
        [sys.executable, str(prepush), "--project-root", str(root)], motor_root
    )
    rc_encoding, out_encoding, _ = _run([sys.executable, str(encoding)], root)
    output = (
        f"[prepush_check] rc={rc_pre}\n{out_pre}"
        f"[encoding_guard] rc={rc_encoding}\n{out_encoding}"
    )
    return max(rc_pre, rc_encoding), output, time.monotonic() - started


def _cold_imports(
    motor_root: Path, modules: tuple[str, ...] = COLD_IMPORT_MODULES
) -> tuple[int, str, float]:
    """Import each touched script in an isolated ``python -I`` subprocess."""
    started = time.monotonic()
    outputs: list[str] = []
    rc = 0
    for module in modules:
        code = f"import sys; sys.path.insert(0, {str(motor_root)!r}); import {module}"
        item_rc, output, _ = _run([sys.executable, "-I", "-c", code], motor_root)
        rc = max(rc, item_rc)
        outputs.append(f"{module}: rc={item_rc}\n{output}")
    return rc, "\n".join(outputs), time.monotonic() - started


def _delivery_worktree_record(
    root: Path, delivery: Path
) -> tuple[dict[str, str] | None, str | None, float]:
    """Before: root owns the candidate delivery worktree.
    During: inspect Git's porcelain worktree registry and select the exact path.
    After: return the matching detached record, or a typed validation reason.
    """
    rc_list, worktrees, duration = _git(root, "worktree", "list", "--porcelain")
    if rc_list != 0:
        return None, "delivery-tree-invalid: worktree-list-failed", duration
    records: list[dict[str, str]] = []
    record: dict[str, str] = {}
    for line in [*worktrees.splitlines(), ""]:
        if not line:
            if record:
                records.append(record)
                record = {}
            continue
        key, _, value = line.partition(" ")
        record[key] = value
    target = delivery.resolve()
    matching = [
        item
        for item in records
        if item.get("worktree") and Path(item["worktree"]).resolve() == target
    ]
    if not matching:
        return None, "delivery-tree-invalid: not-git-worktree", duration
    if "detached" not in matching[0]:
        return None, "delivery-tree-invalid: not-detached-worktree", duration
    return matching[0], None, duration


def _delivery_tree_status(
    root: Path, delivery: Path, sha: str, duration: float
) -> tuple[int, str, float]:
    """Before: delivery is a registered detached worktree candidate.
    During: check its HEAD and porcelain through read-only Git commands.
    After: return a typed failure or the cumulative validation duration.
    """
    rc_head, head, head_duration = _run(
        ["git", "-C", str(delivery), "rev-parse", "HEAD"], root
    )
    if rc_head != 0 or head.strip() != sha:
        return 1, "delivery-tree-invalid: sha-mismatch", duration + head_duration
    rc_status, status, status_duration = _run(
        ["git", "-C", str(delivery), "status", "--porcelain"], root
    )
    if rc_status != 0:
        return (
            1,
            "delivery-tree-invalid: status-unreadable",
            duration + head_duration + status_duration,
        )
    if status.strip():
        return (
            1,
            "delivery-tree-invalid: dirty",
            duration + head_duration + status_duration,
        )
    return (
        0,
        f"GREEN: delivery-tree {delivery} detached at {sha}",
        duration + head_duration + status_duration,
    )


def _destino_clean_preflight(root: Path) -> tuple[int, str, float]:
    """Before: ``root`` identifies the destination delivery repository.
    During: read its complete Git porcelain, including untracked paths, without
        changing the repository or any pipeline state.
    After: return GREEN only for empty porcelain; unreadable or dirty status is
        an actionable fail-closed result for the destination PS.
    """
    rc, status, duration = _run(["git", "-C", str(root), "status", "--porcelain"], root)
    if rc != 0:
        return (
            1,
            f"NO_VERIFICABLE: no se pudo leer el estado de delivery destino {root}: "
            f"{status.strip()}",
            duration,
        )
    if status.strip():
        status_lines = [line for line in status.splitlines() if line.strip()]
        paths = [line[3:] if len(line) > 3 else line for line in status_lines]
        rendered_paths = ", ".join(paths)
        return (
            1,
            "FAIL: delivery destino "
            f"{root} sucio; porcelain observado:\n{status.rstrip()}\n"
            f"limpia o revierte {rendered_paths} y repite la PS; "
            "si reaparece, identifica al escritor, que puede ser un hook como "
            "pre_compact_hook.py de 002e",
            duration,
        )
    return 0, f"GREEN: delivery destino {root} limpio", duration


def _ps0a_observation(
    repo: str, root: Path, sha: str, state: dict[str, Any] | None
) -> tuple[int, str, float]:
    """Before: a repository may have a registered delivery worktree in state.
    During: verify registration, short path, detached HEAD, tested SHA, and clean
        porcelain without creating or mutating the worktree.
    After: return GREEN only for a complete delivery-tree contract, otherwise a
        typed fail-closed reason.
    """
    if repo != "motor":
        return 0, "not-applicable", 0.0
    trees = state.get("delivery_tree") if isinstance(state, dict) else None
    raw_path = trees.get(repo) if isinstance(trees, dict) else None
    if not isinstance(raw_path, str) or not raw_path.strip():
        return 1, "delivery-tree-not-registered", 0.0
    delivery = Path(raw_path).expanduser()
    if not delivery.is_absolute():
        delivery = root / delivery
    if len(str(delivery)) > 53:
        return 1, "delivery-tree-invalid: path-too-long", 0.0
    if not delivery.is_dir():
        return 1, "delivery-tree-invalid: path-missing", 0.0
    _record, reason, duration = _delivery_worktree_record(root, delivery)
    if reason:
        return 1, reason, duration
    return _delivery_tree_status(root, delivery, sha, duration)


def _ps2_pre_observation(
    root: Path, state: dict[str, Any] | None
) -> tuple[int, str, float]:
    """Before: a destination link and read-only state may identify the motor.
    During: read the link with BOM tolerance and compare its checkout HEAD to
        ``sha_by_repo.motor`` without synchronizing the checkout.
    After: return GREEN only for an exact SHA match, preserving missing-link rc1.
    """
    link = root / ".agent" / "config" / "motor_destination_link.json"
    if not link.exists():
        return 1, str(link), 0.0
    try:
        payload = json.loads(link.read_text(encoding="utf-8-sig"))
        checkout = payload.get("motor_checkout")
        expected = (state or {}).get("sha_by_repo", {}).get("motor")
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        return 1, "motor-checkout-sha-mismatch: link-unreadable", 0.0
    if not isinstance(checkout, str) or not checkout or not isinstance(expected, str):
        return (
            1,
            "motor-checkout-sha-mismatch: checkout-or-state-sha-missing; "
            "regenera el link con install_agent_system.py --sync",
            0.0,
        )
    rc, output, duration = _run(["git", "-C", checkout, "rev-parse", "HEAD"], root)
    observed = output.strip()
    if rc != 0 or observed != expected:
        return (
            1,
            f"motor-checkout-sha-mismatch: expected={expected!r} observed={observed!r}",
            duration,
        )
    return 0, f"GREEN: motor-checkout HEAD {observed}", duration


def _ps10_observation(root: Path) -> tuple[int, str, float]:
    """Before: the destination or motor root is available for disk inspection.
    During: measure free disk space and report unavailable resource sources
        explicitly without making PS10 blocking.
    After: return rc0 with a warning for low disk or unreadable measurements.
    """
    started = time.monotonic()
    resources = "RAM no medido; cupo no medido; serie no medido"
    try:
        free = shutil.disk_usage(root).free
    except OSError as exc:
        return (
            0,
            f"WARN informational resources: {resources}; disk no medido: {exc}",
            time.monotonic() - started,
        )
    warning = " WARN disk-free-below-minimum" if free < MIN_FREE_DISK_BYTES else ""
    return (
        0,
        f"WARN informational resources: {resources}; "
        f"disk-free={free} bytes minimum={MIN_FREE_DISK_BYTES}.{warning}",
        time.monotonic() - started,
    )


def _ps11_read_rows(
    root: Path, motor_root: Path
) -> tuple[list[str] | None, str | None]:
    """Before: destination and motor roots identify the two read-only inputs.
    During: read only the destination backlog and reuse its canonical extractor.
    After: return extracted rows, or a typed no-verifiable message.
    """
    backlog_path = root / ".agent" / "collaboration" / "backlog.md"
    try:
        content = backlog_path.read_text(encoding="utf-8-sig")
        backlog_contract = _load_script(
            motor_root,
            _script_path("scripts", "check_backlog_contract.py"),
            "check_backlog_contract_presuite",
        )
        rows, table_error = backlog_contract._extract_active_table(content)
    except (OSError, UnicodeError, ImportError, AttributeError) as exc:
        return (
            None,
            f"NO_VERIFICABLE: backlog PS11 no legible ({type(exc).__name__}: {exc})",
        )
    if table_error:
        return None, f"NO_VERIFICABLE: tabla Vista rapida no verificable: {table_error}"
    return rows, None


def _ps11_override_violation(origin: str, marker_expiry: date) -> str | None:
    """Before: a marked row requires an override and has a parsed expiry date.
    During: parse the Origin override and compare its strictest cutoff with UTC.
    After: return the typed violation reason, or None for a current override.
    """
    if not _PS11_OVERRIDE_OPEN_RE.search(origin):
        return "sin-override"
    override = _PS11_OVERRIDE_RE.search(origin)
    if override is None:
        return "override-mal-formado"
    try:
        date.fromisoformat(override.group("date"))
        override_valid_until = date.fromisoformat(override.group("valid_until"))
    except ValueError:
        return "override-mal-formado"
    if min(marker_expiry, override_valid_until) < datetime.now(timezone.utc).date():
        return "override-caducado"
    return None


def _ps11_row_violation(row: str) -> str | None:
    """Before: ``row`` is one raw row returned by the canonical extractor.
    During: validate live-state marker syntax, ownership, and override policy.
    After: return one reason without a ticket prefix, or None for a green row.
    """
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
    if len(cells) != 8:
        return None
    priority, ticket, title, _scope, status, _depends_on, origin, _reactivation = cells
    if status not in _PS11_LIVE_STATES:
        return None
    if not _PS11_MARKER_OPEN_RE.search(title):
        return None
    marker = _PS11_MARKER_RE.search(title)
    if marker is None:
        return f"{ticket}: marcador-mal-formado"
    if marker.group("ticket").strip() != ticket:
        return f"{ticket}: marcador-ticket-no-coincide"
    try:
        marker_expiry = date.fromisoformat(marker.group("expiry"))
    except ValueError:
        return f"{ticket}: marcador-mal-formado"
    if priority != "Baja" and status not in {"blocked", "deferred"}:
        return None
    reason = _ps11_override_violation(origin, marker_expiry)
    return f"{ticket}: {reason}" if reason else None


def _ps11_observation(root: Path, motor_root: Path) -> tuple[int, str, float]:
    """Before: ``root`` is a destination checkout with its live backlog.
    During: read only ``backlog.md``, reuse its canonical table extractor, and
        validate marked live rows against their durable override annotations.
    After: return GREEN, a typed FAIL listing every violating ticket, or
        NO_VERIFICABLE when the backlog or canonical extractor is unreadable.
    """
    started = time.monotonic()
    rows, read_error = _ps11_read_rows(root, motor_root)
    if read_error:
        return 3, read_error, time.monotonic() - started

    violations: list[str] = []
    for row in rows or []:
        violation = _ps11_row_violation(row)
        if violation:
            violations.append(violation)

    duration = time.monotonic() - started
    if violations:
        return 1, "FAIL: " + "; ".join(violations), duration
    return 0, "GREEN: PS11 riesgo rojo de suite sin violaciones", duration


_PS12_TICKET_RE = re.compile(r"\b[A-Z]{2,}-\d{4}-\d+[a-z]*\b")
_PS12_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_PS12_EXCEPTION_RE = re.compile(
    r"^([0-9a-fA-F]{40}) "
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}) (.+)$"
)
_PS12_DATA_PREFIX = ".agent/runtime/memory/archive/"
_PS12_DATA_EXACT = frozenset({"CHANGELOG.md", "PROJECT.md"})
_PS12_EXCEPTION_PATH = ".agent/collaboration/publicacion_sin_recibo.txt"


def _ps12_git_stdout(root: Path, *args: str) -> str:
    """Before: ``root`` is the repository for one PS12 Git observation.
    During: run Git with an explicit ``-C`` root, bounded UTF-8 replacement
        decoding, and separate stdout/stderr capture.
    After: return only stdout, or raise with the command and shortened stderr.
    """
    argv = ["git", "-C", str(root), *args]
    result = run_bounded(
        argv,
        cwd=root,
        timeout_s=STEP_TIMEOUT_S,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip().replace("\n", " ")[:300]
        detail = stderr or f"rc={result.returncode}"
        raise RuntimeError(f"{' '.join(argv)}: {detail}")
    return result.stdout or ""


def _ps12_commits(root: Path, range_spec: str) -> list[tuple[str, list[str], str]]:
    """Before: ``range_spec`` is the PS12 publication range.
    During: read NUL-delimited commit SHA, parents, and subject triples.
    After: return every commit in log order, or raise on malformed output.
    """
    output = _ps12_git_stdout(
        root,
        "log",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%P%x00%s",
        range_spec,
    )
    fields = output.split("\x00")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 3:
        raise ValueError("salida de git log no cuadra en triples NUL")
    commits: list[tuple[str, list[str], str]] = []
    for index in range(0, len(fields), 3):
        sha, parents, subject = fields[index : index + 3]
        if not _PS12_SHA_RE.fullmatch(sha):
            raise ValueError(f"SHA invalido en git log: {sha!r}")
        commits.append((sha, parents.split() if parents else [], subject))
    return commits


def _ps12_ancestors(sha: str, parents_by_sha: dict[str, list[str]]) -> set[str]:
    """Before: ``parents_by_sha`` contains the parsed range ancestry.
    During: walk parent links from ``sha`` without relying on order or dates.
    After: return the reachable range commits below the tip, excluding it.
    """
    seen: set[str] = set()
    pending = list(parents_by_sha.get(sha, []))
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(parents_by_sha.get(current, []))
    return seen


def _ps12_ticket(subject: str) -> str | None:
    """Before: ``subject`` is a commit subject.
    During: find the complete PS12 ticket identifier in that subject.
    After: return the identifier or ``None`` when the subject has no ticket.
    """
    match = _PS12_TICKET_RE.search(subject)
    return match.group(0) if match else None


def _ps12_receipt_coverage(
    root: Path,
    project_root: Path,
    ledger: Any,
    commits: list[tuple[str, list[str], str]],
    folder: Path,
) -> tuple[set[str], list[str]]:
    """Before: commits and the receipt folder are readable.
    During: validate each candidate receipt and add same-ticket ancestry plus
        valid non-attest windows to the covered set.
    After: return covered SHAs and invalid/window diagnostic lines.
    """
    parents_by_sha = {sha: parents for sha, parents, _ in commits}
    subjects = {sha: subject for sha, _, subject in commits}
    tickets = {sha: _ps12_ticket(subject) for sha, subject in subjects.items()}
    covered: set[str] = set()
    lines: list[str] = []
    for sha in parents_by_sha:
        path = folder / f"{sha}.json"
        if not path.is_file():
            continue
        problem = ledger.receipt_problem(project_root, sha)
        if problem is not None:
            lines.append(f"RECIBO NO VALIDO {sha}: {problem}")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"recibo {sha} no es un objeto JSON")
        covered.add(sha)
        receipt_ticket = data.get("ticket")
        if isinstance(receipt_ticket, str):
            covered.update(
                candidate
                for candidate in _ps12_ancestors(sha, parents_by_sha)
                if tickets.get(candidate) == receipt_ticket
            )
        if data.get("mode") == "attest":
            continue
        base_head = data.get("base_head")
        if not isinstance(base_head, str) or not _PS12_SHA_RE.fullmatch(base_head):
            lines.append(f"SIN VENTANA {sha}: base_head ausente o invalido")
            continue
        try:
            _ps12_git_stdout(root, "cat-file", "-e", f"{base_head}^{{commit}}")
        except Exception as exc:
            lines.append(f"SIN VENTANA {sha}: {exc}")
            continue
        window = _ps12_git_stdout(root, "rev-list", f"{base_head}..{sha}")
        covered.update(
            candidate
            for candidate in window.splitlines()
            if candidate in parents_by_sha
        )
    return covered, lines


def _ps12_declared_exceptions(
    project_root: Path, commits: set[str]
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Before: ``project_root`` is the destination checkout and ``commits``
        is the current motor range.
    During: read the declaration file from destination ``HEAD`` and compare any
        working-tree copy after normalizing line endings.
    After: return matching exceptions and a possible uncommitted-file note.
    """
    tree = _ps12_git_stdout(
        project_root, "ls-tree", "-z", "--full-tree", "HEAD", "--", _PS12_EXCEPTION_PATH
    )
    working = project_root / _PS12_EXCEPTION_PATH
    notes: list[str] = []
    head_text: str | None = None
    if tree:
        head_text = _ps12_git_stdout(
            project_root, "show", f"HEAD:{_PS12_EXCEPTION_PATH}"
        )
    if working.exists():
        working_text = working.read_text(encoding="utf-8", errors="replace")
        if head_text is None or working_text.replace("\r\n", "\n").replace(
            "\r", "\n"
        ) != head_text.replace("\r\n", "\n").replace("\r", "\n"):
            notes.append(
                f"NOTA: {_PS12_EXCEPTION_PATH} tiene lineas sin commitear en el destino: no cuentan"
            )
    if head_text is None:
        return {}, notes
    exceptions: dict[str, tuple[str, str]] = {}
    for number, line in enumerate(head_text.split("\n"), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        match = _PS12_EXCEPTION_RE.fullmatch(line)
        if match is None or not match.group(3).strip():
            raise ValueError(f"excepcion mal formada en linea {number}")
        sha, message_id, reason = match.groups()
        sha = sha.lower()
        if sha in commits:
            exceptions[sha] = (message_id, reason)
    return exceptions, notes


def _ps12_paths(root: Path, sha: str) -> list[str]:
    """Before: ``sha`` identifies a commit in the PS12 range.
    During: read its complete NUL-delimited name-only diff-tree.
    After: return paths without stripping or collapsing rename entries.
    """
    output = _ps12_git_stdout(
        root,
        "diff-tree",
        "-r",
        "--no-commit-id",
        "--name-only",
        "--no-renames",
        "-z",
        sha,
    )
    return [path for path in output.split("\x00") if path]


def _ps12_is_data_only(paths: list[str]) -> bool:
    """Before: ``paths`` are every changed path of one commit.
    During: compare them with the closed user-approved data allowlist.
    After: return true only for a non-empty all-data path set.
    """
    return bool(paths) and all(
        path.startswith(_PS12_DATA_PREFIX) or path in _PS12_DATA_EXACT for path in paths
    )


def _ps12_red_lines(
    sha: str, subject: str, ticket: str | None, project_root: Path
) -> list[str]:
    """Before: one uncovered commit has been classified as a red result.
    During: render the exact ficha remedy for ticketed or unticketed commits.
    After: return the required one or two PS12 log lines.
    """
    destination = str(project_root)
    if ticket:
        return [
            f"ROJO {sha} {subject} (ticket {ticket})",
            f"  normal: registra las lentes sobre {sha} y, desde el arbol del motor, python scripts/flight/integrate_ticket.py --ticket {ticket} --attest --candidate {sha} --project-root {destination} ; repite con resume",
            f"  emergencia, solo con el si del usuario: la linea {sha} <messageId> <motivo> en {destination}/{_PS12_EXCEPTION_PATH}, commit en el destino y resume",
        ]
    return [
        f"ROJO {sha} {subject} (sin ticket en el asunto)",
        f"  emergencia, solo con el si del usuario: la linea {sha} <messageId> <motivo> en {destination}/{_PS12_EXCEPTION_PATH}, commit en el destino y resume",
    ]


def _ps12_observation(
    root: Path, motor_root: Path, state: dict[str, Any] | None
) -> tuple[int, str, float]:
    """Before: PS12 receives the motor root and the read-only pipeline state.
    During: inspect the publication range, integration receipts, declarations,
        and commit classifications without writing to either repository.
    After: return rc 0/1/3, complete PS12 text, and elapsed seconds.
    """
    started = time.monotonic()
    project_value = state.get("project_root") if isinstance(state, dict) else None
    if not isinstance(project_value, str) or not project_value.strip():
        return (
            3,
            "PS12 NO_VERIFICABLE: state sin project_root",
            time.monotonic() - started,
        )
    try:
        range_spec = _range_spec(root)
        commits = _ps12_commits(root, range_spec)
        if not commits:
            return 0, "PS12: sin commits por publicar", time.monotonic() - started
        project_root = Path(project_value)
        ledger = _load_script(
            motor_root,
            _script_path("scripts", "flight", "integrate_ticket.py"),
            "integrate_ticket_ps12",
        )
        folder = project_root / ledger.RECEIPTS_REL
        if not folder.is_dir():
            raise ValueError(f"sin carpeta de recibos {folder}")
        covered, lines = _ps12_receipt_coverage(
            root, project_root, ledger, commits, folder
        )
        commit_shas = {sha for sha, _, _ in commits}
        exceptions, notes = _ps12_declared_exceptions(project_root, commit_shas)
        lines.extend(notes)
        warning_count = exception_count = red_count = 0
        for sha, _, subject in commits:
            if sha in covered:
                continue
            ticket = _ps12_ticket(subject)
            paths = _ps12_paths(root, sha)
            if _ps12_is_data_only(paths):
                warning_count += 1
                lines.append(f"WARN {sha} {subject} (solo datos: sin recibo)")
            elif sha in exceptions:
                exception_count += 1
                message_id, reason = exceptions[sha]
                lines.append(
                    f"EXCEPCION {sha} {subject} (messageId {message_id}): {reason}"
                )
            else:
                red_count += 1
                lines.extend(_ps12_red_lines(sha, subject, ticket, project_root))
        summary = (
            f"PS12: {len(commits)} commits; {len(covered)} cubiertos; "
            f"{warning_count} solo datos; {exception_count} con excepcion; "
            f"{red_count} rojos"
        )
        lines.append(summary)
        return (1 if red_count else 0), "\n".join(lines), time.monotonic() - started
    except Exception as exc:
        return (
            3,
            f"PS12 NO_VERIFICABLE: {type(exc).__name__}: {exc}",
            time.monotonic() - started,
        )


def _ps13_command_help(root: Path) -> str:
    """Before: PS13 has a repository root and needs a reproducible recovery hint.
    During: render the exact rehearsal command and its environment constraints.
    After: return the same self-service instructions for every relevant failure.
    """
    return (
        f"cd {root}\n"
        f"{sys.executable} scripts/run_pytest_safe.py --level all --parallel-rehearsal\n"
        "sin AGENT_PROJECT_ROOT, PYTHONIOENCODING ni PYTHONUTF8 en el entorno\n"
        "resume del cierre\n"
        "un ensayo del mismo commit hecho en otro clon vale copiando su carpeta "
        "run-* entera a la carpeta mirada"
    )


def _ps13_failure(root: Path, reason: str) -> str:
    """Before: PS13 has a fail-closed reason.
    During: append the exact operator recovery instructions.
    After: return a Spanish evidence string suitable for PS13.log.
    """
    return f"{reason}\n{_ps13_command_help(root)}"


def _ps13_tail(output: object, limit: int = 20) -> str:
    """Before: a collector produced arbitrary combined output.
    During: keep only a bounded suffix for evidence and diagnostics.
    After: return a non-empty, bounded textual tail without raising.
    """
    text = output if isinstance(output, str) else str(output)
    lines = text.splitlines()
    tail = " | ".join(lines[-limit:])
    return tail[-3000:] or "sin salida"


def _ps13_find_measurement(  # noqa: C901
    root: Path, sha: str
) -> tuple[int, str, Path | None, dict[str, Any] | None]:
    """Before: root and the candidate SHA identify the rehearsal evidence area.
    During: inspect run directories newest-first and stop at the first matching
        readable measurement, ignoring older runs after that match.
    After: return the selected measurement or a typed absence/corruption reason.
    """
    rehearsal_root = root / ".agent" / "runtime" / "pytest-rehearsal"
    if not sha:
        return 3, "NO_VERIFICABLE: sha vacio", None, None
    try:
        runs = sorted(
            (path for path in rehearsal_root.glob("run-*") if path.is_dir()),
            key=lambda path: path.name,
            reverse=True,
        )
    except OSError as exc:
        return (
            3,
            f"NO_VERIFICABLE: no se pudo mirar {rehearsal_root}: {exc}",
            None,
            None,
        )
    if not runs:
        return (
            1,
            f"no hay carpetas de ensayo en {rehearsal_root} para sha {sha}",
            None,
            None,
        )

    measurements: list[tuple[Path, Path, object]] = []
    other_shas: list[str] = []
    for run_dir in runs:
        measurement_path = run_dir / "measurement.json"
        if not measurement_path.exists():
            continue
        try:
            raw = json.loads(measurement_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            return (
                3,
                f"NO_VERIFICABLE: measurement ilegible {measurement_path}: "
                f"{type(exc).__name__}: {exc}",
                None,
                None,
            )
        if not isinstance(raw, dict):
            return (
                3,
                f"NO_VERIFICABLE: measurement invalido {measurement_path}: "
                "la raiz no es un objeto",
                None,
                None,
            )
        measurements.append((run_dir, measurement_path, raw))
        tested_sha = raw.get("tested_commit_sha")
        if tested_sha == sha:
            return 0, "", run_dir, raw
        other_shas.append(f"{run_dir.name}={tested_sha!r}")

    if not measurements:
        reason = f"no hay measurement.json legibles en {rehearsal_root} para sha {sha}"
    elif other_shas:
        reason = "solo hay ensayos de otro sha: " + ", ".join(other_shas)
    else:
        reason = f"no hay medicion para sha {sha} en {rehearsal_root}"
    return 1, f"{reason}; carpeta mirada={rehearsal_root}; sha={sha}", None, None


def _ps13_measurement_errors(measurement: dict[str, Any]) -> list[str]:  # noqa: C901
    """Before: measurement is a decoded JSON object.
    During: evaluate every PS13 structural condition without trusting types.
    After: return all invalid conditions as Spanish evidence labels.
    """
    errors: list[str] = []
    if measurement.get("status") != "finished":
        errors.append(f"status no es finished: {measurement.get('status')!r}")
    exit_code = measurement.get("exit_code")
    if type(exit_code) is not int or exit_code not in (0, 1):
        errors.append(f"exit_code invalido: {exit_code!r}")
    leaks = measurement.get("leaks")
    if not isinstance(leaks, list):
        errors.append("leaks no es una lista")
    elif leaks:
        errors.append(f"leaks no vacias: {leaks!r}")
    if measurement.get("stamp_tree_dirty") is not False:
        errors.append("el ensayo no dice que el arbol estuviera limpio")
    census, xdist = measurement.get("workers_observed"), measurement.get("xdist")
    asked = xdist.get("workers") if isinstance(xdist, dict) else None
    if not isinstance(census, dict) or not census or len(census) != asked:
        errors.append(f"procesos contados={census!r}, pedidos={asked!r}")
    for field in ("failed_test_ids", "error_test_ids"):
        value = measurement.get(field)
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            errors.append(f"{field} no es una lista de cadenas")
    nodeids = measurement.get("nodeids")
    if (
        not isinstance(nodeids, list)
        or not nodeids
        or any(not isinstance(nodeid, str) for nodeid in nodeids)
    ):
        errors.append("nodeids no es una lista no vacia de cadenas")
    statuses = measurement.get("statuses")
    if not isinstance(statuses, dict):
        errors.append("statuses no es un objeto")
    elif isinstance(nodeids, list) and all(
        isinstance(nodeid, str) for nodeid in nodeids
    ):
        invalid = [
            nodeid
            for nodeid in nodeids
            if statuses.get(nodeid) not in ("passed", "skipped", "failed", "error")
        ]
        if invalid:
            errors.append(
                f"nodeids sin estado valido: {len(invalid)}; ejemplo={invalid[0]}"
            )
    return errors


def _ps13_reds(measurement: dict[str, Any]) -> list[str]:
    """Before: PS13 structural validation has already succeeded.
    During: merge explicit and status-derived failures in stable order.
    After: return each red nodeid once.
    """
    reds: list[str] = []
    seen: set[str] = set()
    for field in ("failed_test_ids", "error_test_ids"):
        for nodeid in measurement[field]:
            if nodeid not in seen:
                reds.append(nodeid)
                seen.add(nodeid)
    for nodeid, status in measurement["statuses"].items():
        if status in ("failed", "error") and nodeid not in seen:
            reds.append(nodeid)
            seen.add(nodeid)
    return reds


def _ps13_state_context(
    state: dict[str, Any] | None, reds: list[str]
) -> tuple[Path | None, str | None, str | None]:
    """Before: red rehearsal results may require a human declaration.
    During: validate the state-carried absolute project root and pipeline id.
    After: return trusted declaration inputs or a fail-closed reason.
    """
    if not isinstance(state, dict):
        return (
            None,
            None,
            f"state no es un objeto; faltan project_root y pipeline_id; rojas={reds}",
        )
    project_root = state.get("project_root")
    pipeline_id = state.get("pipeline_id")
    if not isinstance(project_root, str) or not project_root.strip():
        return None, None, f"project_root falta o no es una ruta absoluta; rojas={reds}"
    try:
        project_path = Path(project_root)
        absolute = project_path.is_absolute()
    except (OSError, ValueError) as exc:
        return (
            None,
            None,
            f"project_root no es una ruta valida: {type(exc).__name__}: {exc}; "
            f"rojas={reds}",
        )
    if not absolute:
        return None, None, f"project_root falta o no es una ruta absoluta; rojas={reds}"
    if not isinstance(pipeline_id, str) or not pipeline_id.strip():
        return None, None, f"pipeline_id falta o esta vacio; rojas={reds}"
    return project_path, pipeline_id, None


def _ps13_declaration_detail(
    reds: list[str],
    declaration: Any,
    reason: str,
    pipeline_id: str,
    sha: str,
) -> str:
    """Before: a declaration result and rehearsal reds need an auditable reason.
    During: render the exact artifact path, canonical fields, hash recipe, and
        user authority without accepting the declaration.
    After: return a complete explanation for a red PS13 result.
    """
    values = {
        "schema": declared_phase.SCHEMA,
        "pipeline_id": pipeline_id,
        "phase": declared_phase.PS_ENSAYO_PHASE,
        "verdict": "DECLARADO",
        "target_guard": declared_phase.PHASE_GUARDS[declared_phase.PS_ENSAYO_PHASE],
        "target_sha": sha,
        "reason": "texto no vacio",
        "user_message_id": "UUID autorizado por usuario",
        "expires_at": "ISO-8601 en UTC y futura",
        "sha256": "SHA-256 canonico del JSON sin sha256",
        "failed_test_ids": reds,
    }
    path = getattr(declaration, "path", "<ruta no disponible>")
    return (
        f"{reason}; rojas={reds}; json={path}; campos="
        f"{json.dumps(values, ensure_ascii=False, sort_keys=True)}; "
        "sha256=SHA-256 del JSON sin el campo sha256, UTF-8, claves ordenadas, "
        "separadores , y : sin espacios, ensure_ascii=False; "
        "debe autorizarlo el usuario con su messageId"
    )


def _ps13_collect(root: Path, motor_root: Path) -> tuple[int, str, list[str]]:
    """Before: all prior PS13 checks passed and collection may be measured.
    During: load the canonical runner and parser, collect in a temporary safe
        environment, and never inherit destination routing or pytest options.
    After: return collection status, bounded evidence, and collected nodeids.
    """
    try:
        runner = _load_script(
            motor_root,
            _script_path("scripts", "run_pytest_safe.py"),
            "run_pytest_safe_ps13",
        )
        shard_plan = _load_script(
            motor_root,
            _script_path("scripts", "suite_shard_plan.py"),
            "suite_shard_plan_ps13",
        )
        pytest_args = runner._without_verbosity(runner.normalize_pytest_args([], "all"))
        candidate = runner._venv_python(root)
        interpreter = (
            str(candidate)
            if candidate is not None and runner.probe_pytest(str(candidate))
            else sys.executable
        )
        argv = [
            interpreter,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            *pytest_args,
        ]
        env = runner._child_test_env()
        for name in list(env):
            if name == "AGENT_PROJECT_ROOT" or name.startswith("PYTEST_"):
                env.pop(name, None)
        with tempfile.TemporaryDirectory(
            prefix="ps13-", ignore_cleanup_errors=True
        ) as temporary:
            sandbox_root = Path(temporary).resolve()
            env.update(
                {
                    "PYTEST_SAFE_REHEARSAL_ROOT": str(sandbox_root),
                    "PYTEST_SAFE_HEARTBEAT_DIR": str(
                        (sandbox_root / "heartbeats").resolve()
                    ),
                    "PYTEST_SAFE_LIVE_STATE_GUARD_DIR": str(
                        (sandbox_root / "live-state-guard").resolve()
                    ),
                    "PYTEST_SAFE_PROCESS_ROLE": "controller",
                }
            )
            rc, output, _ = _run(argv, root, env)
        if rc != 0:
            return rc, f"recoleccion fallo rc={rc}: {_ps13_tail(output)}", []
        try:
            nodeids = shard_plan._parse_collect_only(output)
        except (Exception, SystemExit) as exc:
            return (
                3,
                f"parser de recoleccion rechazo la salida: {type(exc).__name__}: "
                f"{exc}; cola={_ps13_tail(output)}",
                [],
            )
        if not nodeids:
            return 3, f"recoleccion sin nodeids; cola={_ps13_tail(output)}", []
        return 0, "", nodeids
    except (Exception, SystemExit) as exc:
        return (
            3,
            f"NO_VERIFICABLE: no se puede medir: {type(exc).__name__}: {exc}",
            [],
        )


def _ps13_rehearsal_observation(  # noqa: C901
    root: Path,
    motor_root: Path,
    sha: str,
    state: dict[str, Any] | None,
) -> tuple[int, str, float]:
    """Before: root is the motor checkout and sha identifies the candidate.
    During: validate the newest same-SHA parallel rehearsal, its declarations,
        and a fresh collect-only census in a temporary isolated environment.
    After: return GREEN, DECLARADO, FAIL, or NO_VERIFICABLE without writing root.
    """
    started = time.monotonic()
    find_rc, find_text, run_dir, measurement = _ps13_find_measurement(root, sha)
    if find_rc != 0 or measurement is None or run_dir is None:
        text = _ps13_failure(root, find_text)
        return find_rc, text, time.monotonic() - started

    errors = _ps13_measurement_errors(measurement)
    if errors:
        text = _ps13_failure(
            root,
            f"FAIL: measurement invalida en {run_dir}: " + "; ".join(errors),
        )
        return 1, text, time.monotonic() - started

    reds = _ps13_reds(measurement)
    exit_code = measurement["exit_code"]
    if not reds and exit_code == 1:
        text = _ps13_failure(root, f"corrida={run_dir}; FAIL: exit_code 1 sin rojas")
        return 1, text, time.monotonic() - started
    if reds and exit_code == 0:
        text = _ps13_failure(
            root, f"corrida={run_dir}; FAIL: exit_code 0 con rojas: {reds}"
        )
        return 1, text, time.monotonic() - started

    declaration = None
    if reds:
        project_root, pipeline_id, state_error = _ps13_state_context(state, reds)
        if state_error:
            return (
                3,
                f"corrida={run_dir}; {state_error}",
                time.monotonic() - started,
            )
        try:
            declaration = declared_phase.load_and_validate(
                project_root,
                pipeline_id,
                declared_phase.PS_ENSAYO_PHASE,
                sha,
            )
        except (OSError, ValueError) as exc:
            return (
                3,
                f"corrida={run_dir}; no se puede validar declaracion: "
                f"{type(exc).__name__}: {exc}",
                time.monotonic() - started,
            )
        if not declaration.ok:
            text = _ps13_failure(
                root,
                _ps13_declaration_detail(
                    reds,
                    declaration,
                    f"corrida={run_dir}; declaracion invalida: {declaration.reason}",
                    pipeline_id,
                    sha,
                ),
            )
            return 1, text, time.monotonic() - started
        declared_reds = declaration.data["failed_test_ids"]
        declared_red_set = set(declared_reds)
        uncovered = [nodeid for nodeid in reds if nodeid not in declared_red_set]
        if uncovered:
            text = _ps13_failure(
                root,
                _ps13_declaration_detail(
                    reds,
                    declaration,
                    f"corrida={run_dir}; rojas no cubiertas: {uncovered}",
                    pipeline_id,
                    sha,
                ),
            )
            return 1, text, time.monotonic() - started

    collect_rc, collect_text, collected = _ps13_collect(root, motor_root)
    if collect_rc != 0:
        text = _ps13_failure(root, f"corrida={run_dir}; {collect_text}")
        return 3, text, time.monotonic() - started
    measured_nodeids = set(measurement["nodeids"])
    missing = [nodeid for nodeid in collected if nodeid not in measured_nodeids]
    if missing:
        text = _ps13_failure(
            root,
            f"corrida={run_dir}; FAIL: faltan {len(missing)} nodeids en measurement; "
            f"ejemplo={missing[0]}",
        )
        return 1, text, time.monotonic() - started

    if declaration is None:
        text = f"GREEN: ensayo {run_dir.name}; pruebas={len(measurement['nodeids'])}"
    else:
        reason = declaration.data["reason"]
        message_id = declaration.data["user_message_id"]
        text = (
            f"DECLARADO: ensayo {run_dir.name}; rojas={reds}; "
            f"motivo={reason}; user_message_id={message_id}"
        )
    return 0, text, time.monotonic() - started


def _ps13_interpreter(root: Path, motor_root: Path) -> tuple[str | None, str]:
    """Before: root and motor_root identify the sealing tree and its runner.
    During: load the runner from motor_root and select root's venv interpreter.
    After: return the interpreter path or a fail-closed reason without raising.
    """
    try:
        runner = _load_script(
            motor_root,
            _script_path("scripts", "run_pytest_safe.py"),
            "run_pytest_safe_ps13_registry",
        )
        candidate = runner._venv_python(root)
        return (str(candidate) if candidate is not None else sys.executable), "ok"
    except (Exception, SystemExit) as exc:
        return None, f"no se pudo cargar el corredor: {type(exc).__name__}: {exc}"


def _ps13_registry_answer(
    root: Path, output: str
) -> tuple[tuple[int, str] | None, str]:
    """Before: output is the JSON answer from the real runner subprocess.
    During: validate its runner identity, reason, mode, worker count, and path.
    After: return the accepted process/path pair or a precise invalidity reason.
    """
    answer = json.loads(output)
    if not isinstance(answer, dict):
        return None, f"respuesta no es un objeto; ruta={answer!r}"
    runner_path = (root / _script_path("scripts", "run_pytest_safe.py")).resolve()
    if Path(str(answer.get("runner"))) != runner_path:
        return None, f"corredor no es el del arbol: {answer.get('runner')!r}"
    if answer.get("reason") != "ok":
        return None, f"{answer.get('reason')}; ruta={answer.get('path')}"
    if answer.get("mode") != "loadfile":
        return (
            None,
            f"modo {answer.get('mode')!r} no es loadfile; ruta={answer.get('path')}",
        )
    processes = answer.get("processes")
    if not isinstance(processes, int) or isinstance(processes, bool):
        return (
            None,
            f"procesos no es un entero: {processes!r}; ruta={answer.get('path')}",
        )
    path = answer.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        return None, f"ruta no es absoluta: {path!r}; ruta={path}"
    return (processes, path), "ok"


def _ps13_current_registry(
    root: Path, interpreter: str
) -> tuple[tuple[int, str] | None, str]:
    """Before: interpreter is the executable selected for the sealing tree.
    During: ask the real runner in a bounded child with only AGENT_PROJECT_ROOT removed.
    After: return a validated registry pair or a bounded diagnostic, never raising.
    """
    env = os.environ.copy()
    env.pop("AGENT_PROJECT_ROOT", None)
    try:
        result = run_bounded(
            [interpreter, "-B", "-c", _PS13_REGISTRY_PROBE],
            cwd=root,
            env=env,
            timeout_s=PS13_REGISTRY_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            return (
                None,
                f"cargador del registro rc={result.returncode}: {_ps13_tail(result.stderr)}",
            )
        return _ps13_registry_answer(root, result.stdout)
    except Exception as exc:
        return (
            None,
            f"cargador del registro no verificable: {type(exc).__name__}: {exc}",
        )


def _ps13_seal_order(root: Path, interpreter: str, processes: int, path: str) -> str:
    """Before: a valid registry supplies its worker count and absolute path.
    During: render the sealing command with safe quoting for spaces.
    After: return exactly the directory change and literal runner command lines.
    """

    def quoted(value: object) -> str:
        text = str(value)
        return f'"{text}"' if " " in text else text

    return (
        f"cd {quoted(str(root))}\n"
        f"{quoted(interpreter)} scripts/run_pytest_safe.py --level all "
        f"--xdist-workers {processes} --shard-acceptance-registry {quoted(path)}"
    )


def _ps13_observation(
    root: Path,
    motor_root: Path,
    sha: str,
    state: dict[str, Any] | None,
) -> tuple[int, str, float]:
    """Before: root is the motor checkout and sha identifies the candidate.
    During: consult the real registry before falling back to the rehearsal check.
    After: return the registry seal result or the unchanged rehearsal observation.
    """
    started = time.monotonic()
    interpreter, interpreter_reason = _ps13_interpreter(root, motor_root)
    seal = None
    registry_reason = interpreter_reason
    if interpreter is not None:
        seal, registry_reason = _ps13_current_registry(root, interpreter)
    if seal is not None:
        processes, path = seal
        text = (
            f"GREEN: registro de aceptacion vigente {path}; no se exige el ensayo\n"
            "se sella sin AGENT_PROJECT_ROOT, PYTHONIOENCODING ni PYTHONUTF8 en el entorno\n"
            f"{_ps13_seal_order(root, interpreter, processes, path)}"
        )
        return 0, text, time.monotonic() - started
    rc, text, _duration = _ps13_rehearsal_observation(root, motor_root, sha, state)
    return (
        rc,
        f"{text}\nregistro de aceptacion no vigente: {registry_reason}",
        time.monotonic() - started,
    )


def _ps3_observation(root: Path, motor_root: Path) -> tuple[int, str, float]:
    """Before: PS3 must validate the destination backlog from a linked motor.
    During: invoke the motor-owned checker as a real subprocess with the
        destination root explicit, so neither cwd nor AGENT_PROJECT_ROOT can
        redirect the observation.
    After: return the checker's subprocess observation for the destination.
    """
    script = motor_root / _script_path("scripts", "check_backlog_contract.py")
    return _run(
        [sys.executable, str(script), "--project-root", str(root)],
        root,
    )


def _ps6a_ticket_observation(root: Path) -> tuple[int, str, float]:
    """Before: ``root`` is the motor checkout checked by PS.
    During: read commit hashes and exact ``Ticket`` trailers from PS's range.
    After: return a non-blocking summary, warnings, or ``NO_VERIFICABLE``.
    """
    started = time.monotonic()
    try:
        range_spec = _range_spec(root)
        rc, output, _ = _git(
            root,
            "log",
            "--format=%H%x00%(trailers:key=Ticket,only,unfold)%x00",
            range_spec,
        )
        if rc != 0:
            detail = output.strip() or f"rc={rc}"
            return (
                0,
                f"PS6a NO_VERIFICABLE: lectura de Git fallida: {detail}",
                time.monotonic() - started,
            )

        commits: list[tuple[str, str]] = []
        for record in output.split("\x00\n"):
            fields = record.split("\x00", 1)
            commit = fields[0].strip()
            if not commit:
                continue
            trailer = fields[1].strip() if len(fields) == 2 else ""
            commits.append((commit, trailer))

        missing = [commit for commit, trailer in commits if not trailer]
        warnings = [
            f"WARN PS6a: commit {commit} sin trailer exacto Ticket:"
            for commit in missing
        ]
        summary = (
            f"PS6a: {len(commits)} commits inspeccionados; "
            f"{len(missing)} commits sin trailer Ticket"
        )
        return 0, "\n".join([*warnings, summary]), time.monotonic() - started
    except Exception as exc:  # PS6a is strictly fail-open by contract.
        return (
            0,
            f"PS6a NO_VERIFICABLE: lectura o parseo de Git: {exc}",
            time.monotonic() - started,
        )


def _ps6a_observation(repo: str, root: Path) -> tuple[int, str, float]:
    """Before: PS has identified the repository under inspection.
    During: select the motor-only trailer audit.
    After: return the audit or an explicit destination no-op.
    """
    if repo == "motor":
        return _ps6a_ticket_observation(root)
    return 0, "INFORMATIVO: no aplica al repo destino", 0.0


def _step_commands(  # noqa: C901
    repo: str,
    root: Path,
    motor_root: Path,
    sha: str,
    state: dict[str, Any] | None = None,
) -> dict[str, tuple[int, str, float]]:
    """Before: repository context is available.
    During: execute the deterministic checks shared by PS and PP. PS2 runs the
        measured pre-push hook over the remote-to-HEAD range. PS0a reads the
        registered delivery worktree, PS2-pre compares the linked motor SHA,
        PS2-clean gates destination execution on complete porcelain, and PS4
        invokes the destination hook wrapper. PS8 remains the push-wrapper
        measurement, and PS12 checks motor commits for integration receipts.
    After: return all step observations, including the motor-only PS13 rehearsal
        observation and non-blocking warnings.
    """
    result: dict[str, tuple[int, str, float]] = {}
    result["PS0a"] = _ps0a_observation(repo, root, sha, state)
    ps0b_rc, ps0b_text = _ps0b_observations(root, motor_root, repo, state)
    result["PS0b"] = (ps0b_rc, ps0b_text, 0.0)

    auth = _load_script(
        motor_root,
        _script_path("scripts", "flight", "verify_user_authorization.py"),
        "verify_user_authorization_presuite",
    )
    decision = auth.ticket_window_gitleaks_gate(root, _range_spec(root))
    result["PS1"] = (0 if decision.allowed else 1, str(decision.reason), 0.0)

    if repo == "destino":
        result["PS2-pre"] = _ps2_pre_observation(root, state)
        result["PS2-clean"] = _destino_clean_preflight(root)
        hook = root / "scripts" / "check_backlog_admission_hook.py"
        result["PS4"] = _run([sys.executable, str(hook)], root)
        ps4_green = result["PS4"][0] == 0
        clean_green = result["PS2-clean"][0] == 0
    else:
        result["PS2-pre"] = (0, "not-applicable", 0.0)
        result["PS2-clean"] = (0, "not-applicable", 0.0)
        result["PS4"] = (0, "not-applicable", 0.0)
        ps4_green = True
        clean_green = True

    if not ps4_green:
        ps4_rc = result["PS4"][0]
        omitted = f"OMITIDO: fail-fast PS4 rc={ps4_rc}"
        result["PS2"] = (3, omitted, 0.0)
    elif not clean_green:
        clean_rc = result["PS2-clean"][0]
        omitted = f"OMITIDO: fail-fast PS2-clean rc={clean_rc}"
        result["PS2"] = (3, omitted, 0.0)
    else:
        precommit_env = None
        if repo == "destino":
            precommit_env = os.environ.copy()
            precommit_env["SKIP"] = "check-backlog-admission"
        if precommit_env is None:
            ps2_rc, ps2_text, ps2_duration = _run_precommit_prepush(root)
        else:
            ps2_rc, ps2_text, ps2_duration = _run_precommit_prepush(root, precommit_env)
        receipt_ensayo = _receipt_verify(root, sha, motor_root, ensayo=True)
        if not receipt_ensayo.ok:
            ps2_rc = max(ps2_rc, 1)
            ps2_text = f"{ps2_text}\nrecibo-ensayo: {receipt_ensayo.reason}"
        if ps2_rc == 3:
            ps2_text = f"pre-commit-internal-error: {ps2_text}"
        result["PS2"] = (ps2_rc, ps2_text, ps2_duration)

    def command_step(name: str, *args: str) -> None:
        rc2, out2, d2 = _run([sys.executable, *args], root)
        result[name] = (rc2, out2, d2)

    if repo == "destino":
        result["PS3"] = _ps3_observation(root, motor_root)
    else:
        result["PS3"] = (0, "not-applicable", 0.0)
    if repo == "motor":
        command_step(
            "PS5",
            _script_path("scripts", "flight", "mutate_flight_detectors.py"),
            "--repo",
            str(root),
            "--validate-only",
        )
        rc2, out2, d2 = _run(
            [
                sys.executable,
                _script_path("scripts", "flight", "mutate_comms_alert.py"),
                "--repo",
                str(root),
                "--validate-only",
            ],
            root,
        )
        old = result["PS5"]
        result["PS5"] = (max(old[0], rc2), old[1] + out2, old[2] + d2)
    else:
        result["PS5"] = (0, "not-applicable", 0.0)
    result["PS6a"] = _ps6a_observation(repo, root)
    state_sha = (
        state.get("sha_by_repo", {}).get("motor") if isinstance(state, dict) else None
    )
    current_motor_sha = state_sha if isinstance(state_sha, str) else sha
    result["PS6b"] = _ps6b_observation(
        state,
        repo=repo,
        current_sha=current_motor_sha,
        ancestry_root=motor_root,
    )
    result["PS6c"] = _ps6c_observation(result["PS6b"])
    result["PS7"] = _cold_imports(motor_root)
    if not ps4_green:
        result["PS8"] = (3, f"OMITIDO: fail-fast PS4 rc={result['PS4'][0]}", 0.0)
    elif not clean_green:
        result["PS8"] = (
            3,
            f"OMITIDO: fail-fast PS2-clean rc={result['PS2-clean'][0]}",
            0.0,
        )
    else:
        result["PS8"] = _run_prepush_6p(root, motor_root)
    if repo == "motor":
        command_step("PS9", _script_path("scripts", "check_guard_wiring.py"))
    else:
        result["PS9"] = (0, "not-applicable", 0.0)
    result["PS10"] = _ps10_observation(root)
    if repo == "destino":
        result["PS11"] = _ps11_observation(root, motor_root)
    else:
        result["PS11"] = (0, "not-applicable", 0.0)
    if repo == "motor":
        result["PS12"] = _ps12_observation(root, motor_root, state)
        result["PS13"] = _ps13_observation(root, motor_root, sha, state)
    else:
        result["PS12"] = (0, "not-applicable", 0.0)
        result["PS13"] = (0, "not-applicable", 0.0)
    return result


def run_ps(
    repo: str,
    root: Path,
    motor_root: Path,
    sha: str,
    evidence_dir: Path,
    state: dict[str, Any] | None = None,
) -> int:
    """Before: PS arguments identify a repository and tested SHA.
    During: measure every named step and write complete evidence files.
    After: print exactly one aggregate verdict and all STEP_NAMES lines.
    """
    started_at = _now()
    started_monotonic = time.monotonic()
    observations = _step_commands(repo, root, motor_root, sha, state)
    failures = []
    steps: list[dict[str, Any]] = []
    evidence_sha256: dict[str, str] = {}
    for name in STEP_NAMES:
        rc, text, duration = observations.get(name, (127, "missing step", 0.0))
        digest = _write_evidence(evidence_dir, name, text)
        if name in BINARY_VERDICT_STEPS:
            verdict = "GREEN" if rc == 0 else "FAIL"
        else:
            verdict = "GREEN" if rc == 0 else ("NO_VERIFICABLE" if rc == 3 else "FAIL")
        if name in BLOCKING_STEPS and verdict != "GREEN":
            failures.append(name)
        steps.append(
            {
                "name": name,
                "verdict": verdict,
                "duration_s": duration,
                "evidence_sha256": digest,
            }
        )
        evidence_sha256[name] = digest
        print(
            f"STEP {name}: {verdict} duration_s={duration:.2f} evidence_sha256={digest}"
        )
    aggregate = "GREEN" if not failures else "FAIL"
    finished_at = _now()
    sidecar = {
        "pipeline_id": state.get("pipeline_id") if isinstance(state, dict) else None,
        "repo": repo,
        "tested_sha": sha,
        "verdict": aggregate,
        "rc": 0 if aggregate == "GREEN" else 1,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_s": time.monotonic() - started_monotonic,
        "steps": steps,
        "evidence_sha256": evidence_sha256,
    }
    _write_ps_sidecar(evidence_dir / "ps-result-v1.json", sidecar)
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
        return state.get(f"ps.{repo}.{sha}", {})
    return state.get("phases", {}).get(phase, {})


def _read_ps_sidecar(  # noqa: C901
    state: dict[str, Any], repo: str, sha: str
) -> tuple[dict[str, Any] | None, list[str]]:
    """Before: a PS receipt identity and its pipeline state are available.
    During: read the canonical sidecar and verify its structure, identity, and log hashes.
    After: return the trusted sidecar or explicit fail-closed reasons.
    """
    state_path_value = state.get("state_path")
    pipeline_id = state.get("pipeline_id")
    if not isinstance(state_path_value, str) or not state_path_value:
        return None, ["ps-sidecar-path-unreadable"]
    path = (
        Path(state_path_value).resolve().parent
        / "presuite"
        / repo
        / "ps-result-v1.json"
    )
    try:
        sidecar = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, ["ps-sidecar-missing-or-corrupt"]
    if not isinstance(sidecar, dict):
        return None, ["ps-sidecar-corrupt"]
    reasons: list[str] = []
    if sidecar.get("repo") != repo:
        reasons.append("ps-sidecar-repo-mismatch")
    if sidecar.get("pipeline_id") != pipeline_id:
        reasons.append("ps-sidecar-pipeline-mismatch")
    if sidecar.get("tested_sha") != sha:
        reasons.append("ps-sidecar-sha-mismatch")
    verdict = sidecar.get("verdict")
    if "verdict" not in sidecar:
        reasons.append("ps-sidecar-verdict-missing")
    elif not isinstance(verdict, str) or not verdict:
        reasons.append("ps-sidecar-verdict-invalid")
    rc = sidecar.get("rc")
    if "rc" not in sidecar:
        reasons.append("ps-sidecar-rc-missing")
    elif isinstance(rc, bool) or not isinstance(rc, int):
        reasons.append("ps-sidecar-rc-invalid")
    if (
        isinstance(verdict, str)
        and bool(verdict)
        and isinstance(rc, int)
        and not isinstance(rc, bool)
        and ((rc == 0) != (verdict == "GREEN"))
    ):
        reasons.append("ps-sidecar-verdict-rc-incoherent")
    duration_s = sidecar.get("duration_s")
    if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
        reasons.append("ps-sidecar-duration-invalid")
    if not isinstance(sidecar.get("started_at"), str) or not isinstance(
        sidecar.get("finished_at"), str
    ):
        reasons.append("ps-sidecar-timestamps-invalid")
    steps = sidecar.get("steps")
    evidence = sidecar.get("evidence_sha256")
    if not isinstance(steps, list) or not isinstance(evidence, dict):
        reasons.append("ps-sidecar-steps-invalid")
    else:
        expected_names = list(STEP_NAMES)
        actual_names = [step.get("name") for step in steps if isinstance(step, dict)]
        if actual_names != expected_names:
            reasons.append("ps-sidecar-step-list-invalid")
        evidence_dir = path.parent
        for step in steps:
            if not isinstance(step, dict):
                continue
            name = step.get("name")
            digest = step.get("evidence_sha256")
            if name not in evidence or evidence.get(name) != digest:
                reasons.append(f"ps-sidecar-evidence-index-mismatch:{name}")
                continue
            log_path = evidence_dir / f"{name}.log"
            try:
                actual_digest = hashlib.sha256(log_path.read_bytes()).hexdigest()
            except OSError:
                reasons.append(f"ps-sidecar-evidence-missing:{name}")
                continue
            if actual_digest != digest:
                reasons.append(f"ps-sidecar-evidence-hash-mismatch:{name}")
    return (sidecar if not reasons else None), reasons


def _ps6b_is_canonical(record: dict[str, Any]) -> bool:
    """Return whether a stamp or history row is a canonical suite record.

    Before: ``record`` is a decoded JSON object from suite evidence.
    During: check the finished, complete, default-discovery contract.
    After: return ``True`` only for the one canonical record shape.
    """
    return (
        record.get("status") == "finished"
        and record.get("level") == "all"
        and _ps6b_is_default_discovery(record)
    )


def _ps6b_is_loadfile(record: dict[str, Any]) -> bool:
    """Before: record may contain xdist metadata.
    During: require the exact loadfile shape.
    After: return a safe boolean.
    """
    try:
        xdist = record.get("xdist")
        return (
            isinstance(xdist, dict)
            and xdist.get("enabled") is True
            and xdist.get("dist") == "loadfile"
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _ps6b_same_clone(
    state: dict[str, Any], delivery: Path, ancestry_root: Path | None
) -> bool:
    """Before: state and roots identify a PS6b source.
    During: resolve clone paths and compare Path objects.
    After: return whether they are the same clone, or False on bad data.
    """
    try:
        if (
            not isinstance(state, dict)
            or not isinstance(delivery, Path)
            or not isinstance(ancestry_root, Path)
        ):
            return False
        tree = state.get("delivery_tree")
        motor = tree.get("motor") if isinstance(tree, dict) else None
        if not isinstance(motor, str) or not Path(motor).is_absolute():
            return False
        return Path(motor).resolve() == delivery.resolve() == ancestry_root.resolve()
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def _ps6b_is_parallel_stamp(stamp: dict[str, Any], current_sha: str | None) -> bool:
    """Before: stamp is decoded suite evidence.
    During: validate canonical parallel red metadata and typed test lists.
    After: return a safe boolean.
    """
    try:
        return (
            isinstance(stamp, dict)
            and _ps6b_is_canonical(stamp)
            and _ps6b_sha_equal(stamp.get("tested_commit_sha"), current_sha)
            and isinstance(stamp.get("exit_code"), int)
            and not isinstance(stamp.get("exit_code"), bool)
            and stamp.get("exit_code") != 0
            and isinstance(stamp.get("failed_test_ids"), list)
            and all(isinstance(item, str) for item in stamp["failed_test_ids"])
            and isinstance(stamp.get("error_test_ids"), list)
            and all(isinstance(item, str) for item in stamp["error_test_ids"])
            and _ps6b_is_loadfile(stamp)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _ps6b_window_is_valid(stamp: dict[str, Any]) -> bool:
    """Before: stamp is decoded suite evidence.
    During: validate the closed revalidation window and nullable audit fields.
    After: return a safe boolean.
    """
    try:
        return (
            isinstance(stamp, dict)
            and stamp.get("stamp_scope") == "revalidated_at_window_close"
            and stamp.get("stamp_tree_dirty") is False
            and stamp.get("audit_window_invalidated") is None
            and stamp.get("audit_window_check_error") is None
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _ps6b_has_only_parallel_reds(
    stamp: dict[str, Any], rows: list[dict[str, Any]]
) -> bool:
    """Before: stamp and readable history rows are available.
    During: require one matching loadfile row with a typed equal exit code and no serial red.
    After: return a safe boolean.
    """
    try:
        if not isinstance(stamp, dict) or not isinstance(rows, list):
            return False
        if not _ps6b_is_parallel_stamp(stamp, stamp.get("tested_commit_sha")):
            return False
        matching = _ps6b_matching_row(stamp, rows)
        if len(matching) != 1:
            return False
        row = matching[0]
        if (
            not isinstance(row.get("exit_code"), int)
            or isinstance(row.get("exit_code"), bool)
            or row.get("exit_code") != stamp.get("exit_code")
            or not _ps6b_is_loadfile(row)
        ):
            return False
        for candidate in rows:
            if (
                _ps6b_is_canonical(candidate)
                and _ps6b_sha_equal(
                    candidate.get("tested_commit_sha"), stamp.get("tested_commit_sha")
                )
                and not _ps6b_is_loadfile(candidate)
                and _ps6b_is_red(candidate)
            ):
                return False
        return True
    except (AttributeError, TypeError, ValueError):
        return False


def _ps6b_is_excusable_parallel_red(
    state: dict[str, Any],
    stamp: dict[str, Any],
    delivery: Path,
    current_sha: str | None,
    ancestry_root: Path | None,
    cache: dict[Path, tuple[str, str | None]],
) -> bool:
    """Before: a candidate PS6b stamp and source are available.
    During: validate conditions a-e: same clone, parallel current red, valid window,
        matching history without serial red, and clean current delivery tree.
    After: return whether the red is excusable for a serial rerun.
    """
    try:
        if not _ps6b_same_clone(state, delivery, ancestry_root):
            return False
        if not _ps6b_is_parallel_stamp(stamp, current_sha) or not _ps6b_window_is_valid(
            stamp
        ):
            return False
        history_path = (
            delivery / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
        )
        status, rows = _ps6b_read_history(history_path, cache)
        if (
            status != "ok"
            or rows is None
            or not _ps6b_has_only_parallel_reds(stamp, rows)
        ):
            return False
        return _delivery_tree_status(delivery, delivery, current_sha, 0.0)[0] == 0
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _ps6b_parallel_red_text(stamp: dict[str, Any]) -> str:
    """Before: stamp is a parallel red stamp.
    During: render its stable exception text with failed and error counts.
    After: return the serial-run instruction.
    """
    count = _ps6b_record_count(stamp)
    sha = stamp.get("tested_commit_sha")
    return f"{PS6B_PARALLEL_RED_PREFIX} sha={sha} tests={count}: sellar en serie"


def _ps6b_final_verdict(
    identity: str,
    current_red: tuple[str, int] | None,
    first_unreadable: tuple[str, str] | None,
    excusable: str | None,
    first_verdict: tuple[int, str] | None,
    skipped: int,
    first_cause: str | None,
) -> tuple[int, str, float]:
    """Before: PS6b traversal collected outcomes.
    During: apply non-excusable red, unreadable, excusable, and legacy precedence.
    After: return the final observation.
    """
    if current_red is not None:
        return 1, f"rojo conocido no resuelto ({identity}): {current_red[1]} tests", 0.0
    if first_unreadable is not None:
        display, filename = first_unreadable
        return (
            1,
            f"PS6b FAIL ({identity}): fuente ilegible: {display} ({filename})",
            0.0,
        )
    if excusable is not None:
        suffix = f" fuentes no evaluables={skipped}" if skipped else ""
        return 1, excusable + suffix, 0.0
    if first_verdict is not None:
        suffix = f" fuentes no evaluables={skipped}" if skipped else ""
        return first_verdict[0], first_verdict[1] + suffix, 0.0
    if first_cause is not None:
        return 1, first_cause, 0.0
    return 3, f"{PS6B_NO_SOURCE_MESSAGE} ({identity})", 0.0


def _ps6c_observation(ps6b: tuple[int, str, float]) -> tuple[int, str, float]:
    """Before: PS6b returned its typed observation.
    During: preserve green and ancestor behavior, or pass through an excusable red.
    After: return PS6c.
    """
    if ps6b[0] == 0:
        return 0, "sin rojo conocido", 0.0
    if ps6b[1].startswith(PS6B_PARALLEL_RED_PREFIX):
        return 0, ps6b[1], 0.0
    if ps6b[1].startswith("rojo conocido anterior"):
        return 0, "rojo canonico anterior no bloquea S: " + ps6b[1], 0.0
    return 1, "rojo conocido bloquea S", 0.0


def _ps6b_sha_equal(left: Any, right: Any) -> bool:
    """Compare two SHA values case-insensitively and fail closed on types.

    Before: either value may be absent or a non-string JSON value.
    During: compare only strings after lower-casing them.
    After: return ``True`` exactly for equal string SHAs.
    """
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.lower() == right.lower()
    )


def _ps6b_is_red(record: dict[str, Any]) -> bool:
    """Classify a suite record as red unless it carries an integer zero.

    Before: ``record`` is a decoded stamp or history row.
    During: reject missing, boolean, floating-point, and non-zero exit codes.
    After: return ``True`` for every exit code that is not the integer ``0``.
    """
    exit_code = record.get("exit_code")
    return not (
        isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
        and exit_code == 0
    )


def _ps6b_record_count(record: dict[str, Any]) -> int:
    """Count failed and error ids available in a canonical stamp.

    Before: a stamp may omit either id list or use a non-list JSON value.
    During: count each list independently and ignore malformed count fields.
    After: return the diagnostic number of tests represented by the stamp.
    """
    failed = record.get("failed_test_ids")
    errors = record.get("error_test_ids")
    return (len(failed) if isinstance(failed, list) else 0) + (
        len(errors) if isinstance(errors, list) else 0
    )


def _ps6b_history_count(row: dict[str, Any]) -> int:
    """Count failures in a history row using its measured count when valid.

    Before: a canonical history row may have an integer ``failed_count`` or ids.
    During: prefer a non-boolean integer and otherwise use the id-list length.
    After: return a non-negative diagnostic count.
    """
    failed_count = row.get("failed_count")
    if isinstance(failed_count, int) and not isinstance(failed_count, bool):
        return failed_count
    failed = row.get("failed_test_ids")
    return len(failed) if isinstance(failed, list) else 0


def _ps6b_read_cached(
    path: Path, cache: dict[Path, tuple[str, str | None]]
) -> tuple[str, str | None]:
    """Read one evidence file once and classify missing versus unreadable.

    Before: ``path`` is one of the three PS6b evidence files.
    During: read UTF-8 once, cache the result, and distinguish absence from
        every other operating-system or decoding failure.
    After: return ``(ok|falta|ilegible, text)`` without repeating the read.
    """
    if path in cache:
        return cache[path]
    try:
        result = ("ok", path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        result = ("falta", None)
    except (OSError, UnicodeError, ValueError):
        result = ("ilegible", None)
    cache[path] = result
    return result


def _ps6b_read_stamp(
    path: Path, cache: dict[Path, tuple[str, str | None]]
) -> tuple[str, dict[str, Any] | None]:
    """Decode and validate one cached ``last-run.json`` object.

    Before: the stamp may be absent, malformed JSON, or a non-object.
    During: reuse the file cache and decode only readable text.
    After: return a typed status and a dictionary only for a valid object.
    """
    status, text = _ps6b_read_cached(path, cache)
    if status != "ok" or text is None:
        return status, None
    try:
        value = json.loads(text)
    except ValueError:
        return "ilegible", None
    return ("ok", value) if isinstance(value, dict) else ("ilegible", None)


def _ps6b_read_history(
    path: Path, cache: dict[Path, tuple[str, str | None]]
) -> tuple[str, list[dict[str, Any]] | None]:
    """Decode and validate all non-empty rows in one cached history file.

    Before: the history may be absent, corrupt, or contain non-object rows.
    During: parse each non-empty line after the one permitted file read.
    After: return a list of objects for readable history or ``ilegible``.
    """
    status, text = _ps6b_read_cached(path, cache)
    if status != "ok" or text is None:
        return status, None
    rows: list[dict[str, Any]] = []
    try:
        for line in text.splitlines():
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    return "ilegible", None
                rows.append(value)
    except ValueError:
        return "ilegible", None
    return "ok", rows


def _ps6b_matching_row(
    stamp: dict[str, Any], rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Find history rows that exactly match a canonical stamp.

    Before: ``stamp`` and ``rows`` have already passed JSON object validation.
    During: require canonical status and exact SHA/timestamp equality.
    After: return all matching rows in their original order.
    """
    return [
        row
        for row in rows
        if _ps6b_is_canonical(row)
        and row.get("tested_commit_sha") == stamp.get("tested_commit_sha")
        and row.get("started_at") == stamp.get("started_at")
        and row.get("finished_at") == stamp.get("finished_at")
    ]


def _ps6b_current_history_row(
    rows: list[dict[str, Any]], current_sha: str | None
) -> dict[str, Any] | None:
    """Return the last canonical current-SHA result row.

    Before: history rows are readable objects and ``current_sha`` is the target.
    During: scan in file order, ignoring focal and live/non-result rows.
    After: return the last canonical row whose SHA equals the target.
    """
    result = None
    for row in rows:
        if _ps6b_is_canonical(row) and _ps6b_sha_equal(
            row.get("tested_commit_sha"), current_sha
        ):
            result = row
    return result


def _ps6b_observation(  # noqa: C901
    state: dict[str, Any] | None,
    *,
    repo: str = "motor",
    current_sha: str | None = None,
    ancestry_root: Path | None = None,
) -> tuple[int, str, float]:
    """Evaluate registered PS6b sources and sweep for current-SHA reds.

    Before: ``state`` contains registered delivery-tree sources whose evidence
        may be absent, stale, canonical, or unreadable.
    During: deduplicate resolved paths, stop at the first evaluable source, and
        perform one cached whole-list sweep when required by its verdict.
    After: return rc 1 for an excusable same-SHA parallel red; it takes
        precedence over green and ancestor evidence, but not over another red
        or unreadable evidence, plus the count of non-evaluable sources.
    """
    identity = f"repo={repo}"
    if not isinstance(state, dict):
        return 3, f"{PS6B_NO_SOURCE_MESSAGE} ({identity})", 0.0
    raw_sources = state.get("ps6b_sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        return 3, f"{PS6B_NO_SOURCE_MESSAGE} ({identity})", 0.0

    source_map: dict[Path, tuple[Path, str]] = {}
    for source in raw_sources:
        if isinstance(source, str) and source.strip():
            raw_path = Path(source)
            display = str(raw_path)
        else:
            if not isinstance(source, dict):
                return 1, f"PS6b FAIL ({identity}): fuente anterior ilegible", 0.0
            tree = source.get("delivery_tree", source)
            if isinstance(tree, dict):
                tree = tree.get("motor")
            if not isinstance(tree, str) or not tree.strip():
                return (
                    1,
                    f"PS6b FAIL ({identity}): delivery_tree.motor de fuente ilegible",
                    0.0,
                )
            raw_path = Path(tree)
            display = str(raw_path)
        resolved = raw_path.resolve()
        source_map.setdefault(resolved, (resolved, display))
    sources = list(source_map.values())
    if not sources:
        return 1, f"PS6b FAIL ({identity}): fuentes PS6b ilegibles", 0.0

    cache: dict[Path, tuple[str, str | None]] = {}
    non_evaluable: set[Path] = set()
    first_cause: str | None = None
    first_unreadable: tuple[str, str] | None = None
    first_verdict: tuple[int, str] | None = None

    def note_unreadable(display: str, filename: str) -> None:
        """Remember the first unreadable file in traversal or sweep order."""
        nonlocal first_unreadable
        if first_unreadable is None:
            first_unreadable = (display, filename)

    def note_cause(display: str, text: str | None = None) -> None:
        """Remember the first skipped-source cause without replacing it."""
        nonlocal first_cause
        if first_cause is None:
            first_cause = text or (
                f"PS6b FAIL ({identity}): fuente ilegible: {display}"
            )

    for delivery, display in sources:
        runtime = delivery / ".agent" / "runtime" / "pytest-safe"
        stamp_path = runtime / "last-run.json"
        history_path = runtime / "run_history.jsonl"
        log_path = runtime / "last-run.log"
        stamp_status, stamp = _ps6b_read_stamp(stamp_path, cache)
        if stamp_status == "ilegible":
            note_unreadable(display, "last-run.json")
            note_cause(display)
            continue
        if stamp_status == "falta":
            note_cause(display)
            history_status, _ = _ps6b_read_history(history_path, cache)
            if history_status == "ilegible":
                note_unreadable(display, "run_history.jsonl")
            non_evaluable.add(delivery)
            continue
        if stamp is None:
            note_unreadable(display, "last-run.json")
            note_cause(display)
            continue
        if not _ps6b_is_canonical(stamp):
            history_status, _ = _ps6b_read_history(history_path, cache)
            if history_status == "ilegible":
                note_unreadable(display, "run_history.jsonl")
            elif history_status == "falta":
                note_cause(display)
            else:
                log_status, _ = _ps6b_read_cached(log_path, cache)
                if log_status in {"ilegible", "falta"}:
                    note_cause(display)
                else:
                    note_cause(
                        display,
                        f"PS6b FAIL ({identity}): last-run no es corrida canónica",
                    )
            non_evaluable.add(delivery)
            continue

        history_status, rows = _ps6b_read_history(history_path, cache)
        if history_status == "ilegible":
            note_unreadable(display, "run_history.jsonl")
            note_cause(display)
            continue
        if history_status == "falta":
            log_status, _ = _ps6b_read_cached(log_path, cache)
            if log_status == "ilegible":
                note_unreadable(display, "last-run.log")
            else:
                note_cause(display)
            non_evaluable.add(delivery)
            continue
        log_status, log_text = _ps6b_read_cached(log_path, cache)
        if log_status == "ilegible":
            note_unreadable(display, "last-run.log")
            note_cause(display)
            continue
        if log_status == "falta":
            note_cause(display)
            non_evaluable.add(delivery)
            continue
        if rows is None or log_text is None:
            note_unreadable(display, "run_history.jsonl")
            note_cause(display)
            continue
        matching = _ps6b_matching_row(stamp, rows)
        if len(matching) != 1:
            first_verdict = (
                1,
                f"PS6b FAIL ({identity}): fila canónica no casa con last-run",
            )
            break
        row = matching[0]
        row_failed = row.get("failed_test_ids") or []
        if not isinstance(row_failed, list) or any(
            not isinstance(node_id, str) for node_id in row_failed
        ):
            first_verdict = (
                1,
                f"PS6b FAIL ({identity}): failed_test_ids ilegible",
            )
            break
        tested_sha = stamp.get("tested_commit_sha")
        row_failed_red = row.get("exit_code") == 1 and bool(row_failed)
        if _ps6b_is_excusable_parallel_red(
            state, stamp, delivery, current_sha, ancestry_root, cache
        ):
            first_verdict = (1, _ps6b_parallel_red_text(stamp))
            break
        if row_failed_red and _ps6b_is_prior_ancestor_red(
            tested_sha, current_sha, ancestry_root
        ):
            first_verdict = (
                1,
                f"rojo conocido anterior sha={tested_sha} tests={len(row_failed)}",
            )
            break
        log_failed = []
        for line in log_text.splitlines():
            if line.startswith("FAILED "):
                fields = line.split()
                if len(fields) >= 2:
                    log_failed.append(fields[1])
        if log_failed and log_failed != row_failed:
            first_verdict = (
                1,
                f"PS6b FAIL ({identity}): last-run.log no casa con la fila canónica",
            )
            break
        if row_failed_red:
            first_verdict = (
                1,
                f"rojo conocido no resuelto ({identity}): "
                f"{len(row_failed) + (len(stamp.get('error_test_ids')) if isinstance(stamp.get('error_test_ids'), list) else 0)} tests",
            )
            break
        if row.get("exit_code") != 0:
            first_verdict = (
                1,
                f"PS6b FAIL ({identity}): fila canónica no verde",
            )
            break
        first_verdict = (
            0,
            f"GREEN: {identity}; fila canónica y last-run.log coinciden",
        )
        break

    should_sweep = (
        first_verdict is None
        or first_verdict[0] == 0
        or first_verdict[1].startswith("rojo conocido anterior")
        or first_verdict[1].startswith(PS6B_PARALLEL_RED_PREFIX)
    )
    if not should_sweep:
        if first_verdict is None:
            return 3, f"{PS6B_NO_SOURCE_MESSAGE} ({identity})", 0.0
        return first_verdict[0], first_verdict[1], 0.0

    current_red: tuple[str, int] | None = None
    excusable: str | None = None
    for delivery, display in sources:
        runtime = delivery / ".agent" / "runtime" / "pytest-safe"
        stamp_path = runtime / "last-run.json"
        history_path = runtime / "run_history.jsonl"
        stamp_status, stamp = _ps6b_read_stamp(stamp_path, cache)
        if stamp_status == "ilegible":
            note_unreadable(display, "last-run.json")
        if stamp_status == "ok" and stamp is not None:
            stamp_current_canonical = _ps6b_is_canonical(stamp) and _ps6b_sha_equal(
                stamp.get("tested_commit_sha"), current_sha
            )
            if stamp_current_canonical:
                if _ps6b_is_red(stamp):
                    if first_verdict is not None and _ps6b_is_excusable_parallel_red(
                        state, stamp, delivery, current_sha, ancestry_root, cache
                    ):
                        excusable = _ps6b_parallel_red_text(stamp)
                    elif current_red is None:
                        current_red = (display, _ps6b_record_count(stamp))
                continue
        history_status, rows = _ps6b_read_history(history_path, cache)
        if history_status == "ilegible":
            note_unreadable(display, "run_history.jsonl")
            continue
        if history_status == "falta":
            note_cause(display)
            non_evaluable.add(delivery)
            continue
        if rows is None:
            note_unreadable(display, "run_history.jsonl")
            continue
        if stamp_status != "ok" or stamp is None or not _ps6b_is_canonical(stamp):
            non_evaluable.add(delivery)
        row = _ps6b_current_history_row(rows, current_sha)
        if row is not None and _ps6b_is_red(row) and current_red is None:
            current_red = (display, _ps6b_history_count(row))

    return _ps6b_final_verdict(
        identity,
        current_red,
        first_unreadable,
        excusable,
        first_verdict,
        len(non_evaluable),
        first_cause,
    )


def _ps6b_is_prior_ancestor_red(
    tested_sha: Any, current_sha: str | None, ancestry_root: Path | None
) -> bool:
    """Check the narrow PS6c exception without weakening canonical-suite gates.

    Before: the canonical row declares a failed run and the current motor SHA
        is available.
    During: require two distinct 40-hex SHAs and ask Git whether the tested
        SHA is an ancestor of the current SHA.
    After: return true only for a verifiable prior ancestor; malformed, equal,
        unreadable, or non-ancestor values remain fail-closed.
    """
    if not isinstance(tested_sha, str) or not isinstance(current_sha, str):
        return False
    if len(tested_sha) != 40 or len(current_sha) != 40:
        return False
    if any(char not in "0123456789abcdefABCDEF" for char in tested_sha + current_sha):
        return False
    if tested_sha.lower() == current_sha.lower() or ancestry_root is None:
        return False
    rc, _, _ = _git(
        ancestry_root,
        "merge-base",
        "--is-ancestor",
        tested_sha,
        current_sha,
    )
    return rc == 0


def _ps6b_is_default_discovery(record: dict[str, Any]) -> bool:
    """Return whether a suite record declares the canonical discovery mode."""
    return record.get("args_mode") == "default_discovery" or record.get(
        "default_discovery"
    ) in (True, "default_discovery")


def _suite_window(root: Path) -> tuple[Any, Any]:
    """Before: *root* identifies the repository whose suite was tested.
    During: read the canonical pytest-safe run stamp without inventing values.
    After: return its suite timestamps, or ``(None, None)`` when unreadable.
    """
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data.get("started_at"), data.get("finished_at")


def _suite_record(root: Path) -> dict[str, Any]:
    """Before: ``root`` may contain the canonical pytest-safe run stamp.
    During: read that stamp without manufacturing a partial record.
    After: return the decoded mapping, or an empty mapping when unreadable.
    """
    path = root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _suite_history_error(root: Path, record: dict[str, Any]) -> str | None:
    """Validate the one canonical run-history row belonging to a suite seal.

    Before: ``record`` is the motor's decoded ``last-run.json`` stamp.
    During: compare its identity fields with the canonical finished rows.
    After: return a named failure, or ``None`` when the seal is coherent.
    A readable seal without ``tested_commit_sha`` is rejected rather than
    being mistaken for production evidence.
    """
    tested_sha = record.get("tested_commit_sha")
    if not isinstance(tested_sha, str) or not tested_sha:
        return "suite-tested-sha-missing"
    history = root / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
    try:
        rows = [
            json.loads(line)
            for line in history.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "run-history-unreadable"
    compatible = [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("status") == "finished"
        and row.get("level") == "all"
        and row.get("args_mode") == "default_discovery"
        and row.get("tested_commit_sha") == tested_sha
        and row.get("started_at") == record.get("started_at")
        and row.get("finished_at") == record.get("finished_at")
        and row.get("exit_code") == 0
    ]
    return None if len(compatible) == 1 else "run-history-seal-row-missing"


def _receipt_state_with_l2(
    state: dict[str, Any], project_root: Path, motor_sha: str | None
) -> tuple[dict[str, Any], str | None]:
    """Add a validated L2 declaration to a receipt-only state copy when P waits.

    Before: K is declared, P is pending/unverifiable, and L2 may be absent.
    During: load the canonical L2 artifact without writing ``state.json``.
    After: return a receipt-local state containing L2 and an explicit error if
        the declaration is missing or invalid.
    """
    phases = state.get("phases")
    if not isinstance(phases, dict):
        return state, None
    k_item = phases.get("K")
    p_item = phases.get("P")
    p_verdict = p_item.get("verdict") if isinstance(p_item, dict) else None
    needs_l2 = (
        isinstance(k_item, dict)
        and k_item.get("verdict") == "DECLARADO"
        and p_verdict in {None, "PENDIENTE", "NO_VERIFICABLE"}
        and not isinstance(phases.get("L2"), dict)
    )
    if not needs_l2:
        return state, None
    if not isinstance(motor_sha, str) or not motor_sha:
        return state, "declaration L2: motor SHA ausente"
    result = declared_phase.load_and_validate(
        project_root,
        state.get("pipeline_id", ""),
        "L2",
        motor_sha,
    )
    receipt_state = dict(state)
    receipt_state["phases"] = dict(phases)
    now = _now()
    if not result.ok or result.metadata is None:
        receipt_state["phases"]["L2"] = {
            "verdict": "NO_VERIFICABLE",
            "rc": 1,
            "started_at": now,
            "finished_at": now,
            "sha256": hashlib.sha256(result.reason.encode("utf-8")).hexdigest(),
            "tested_sha": motor_sha,
        }
        return receipt_state, f"declaration L2: {result.reason}"
    metadata = result.metadata
    receipt_state["phases"]["L2"] = {
        "verdict": "DECLARADO",
        "rc": 0,
        "started_at": now,
        "finished_at": now,
        "sha256": metadata["sha256"],
        "tested_sha": motor_sha,
        "declaration": metadata,
    }
    return receipt_state, None


def _receipt_phase(  # noqa: C901
    state: dict[str, Any],
    phase: str,
    repo: str,
    sha: str,
    suite_started: Any,
    suite_finished: Any,
    suite_duration: Any,
    pp_duration: Any = None,
) -> dict[str, Any]:
    """Before: one phase and its production-shaped state are available.
    During: project verdict, evidence digest, timestamps, and tested SHA into
        the receipt schema without inventing evidence.
    After: return one receipt phase entry.
    """
    item = _phase_entry(state, phase, repo, sha)
    entry: dict[str, Any] = {}
    missing: dict[str, str] = {}

    def copy_state_field(key: str) -> None:
        if key in item:
            entry[key] = item[key]
        else:
            entry[key] = None
            missing[key] = "no-registrado-en-state.json"

    for key in ("verdict", "rc", "started_at", "finished_at"):
        if phase != "PS":
            copy_state_field(key)
    if phase in {"K", "L1"}:
        copy_state_field("duration_s")
    elif phase == "S":
        entry["duration_s"] = suite_duration
        if suite_duration is None:
            missing["duration_s"] = "no-registrado-en-last-run.json"
    elif phase == "PP":
        entry["duration_s"] = pp_duration
        if pp_duration is None:
            missing["duration_s"] = "no-medido-en-PP"
    if phase in {"K", "L1", "S"}:
        evidence = state.get("evidence", {}).get(phase, {})
        if isinstance(evidence, dict) and "sha256" in evidence:
            entry["sha256"] = evidence["sha256"]
        else:
            entry["sha256"] = None
            missing["sha256"] = "no-registrado-en-state.json"
    elif phase == "PS":
        sidecar, sidecar_reasons = _read_ps_sidecar(state, repo, sha)
        if sidecar is None:
            entry["sha256"] = None
            missing["sidecar"] = ",".join(sidecar_reasons)
        else:
            entry["sha256"] = hashlib.sha256(
                json.dumps(sidecar, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            entry["verdict"] = sidecar["verdict"]
            entry["rc"] = sidecar["rc"]
            entry["started_at"] = sidecar["started_at"]
            entry["finished_at"] = sidecar["finished_at"]
            entry["duration_s"] = sidecar["duration_s"]
    else:
        entry["sha256"] = item.get("sha256")
    if phase in {"K", "L1"}:
        entry["tested_sha"] = sha
    elif phase == "PS":
        sidecar, _ = _read_ps_sidecar(state, repo, sha)
        entry["tested_sha"] = sidecar.get("tested_sha") if sidecar else None
    elif phase == "S":
        entry["tested_sha"] = item.get("tested_sha")
        entry["started_at"] = suite_started
        entry["finished_at"] = suite_finished
    else:
        entry["tested_sha"] = sha
    if missing:
        entry["missing_reasons"] = missing
    if phase in {"K", "L2"} and item.get("verdict") == "DECLARADO":
        entry["declaration"] = item.get("declaration")
    return entry


def _state_declaration_error(
    state: dict[str, Any], project_root: Path, phase: str
) -> str | None:
    """Validate state-carried declaration metadata through the shared helper."""

    item = state.get("phases", {}).get(phase)
    if not isinstance(item, dict) or item.get("verdict") != "DECLARADO":
        return None
    declaration = item.get("declaration")
    target_sha = state.get("sha_by_repo", {}).get("motor")
    if not isinstance(declaration, dict) or not isinstance(target_sha, str):
        return f"declaration {phase} incompleta"
    result = declared_phase.load_and_validate(
        project_root,
        state.get("pipeline_id", ""),
        phase,
        target_sha,
        artifact_path=declaration.get("artifact_path"),
    )
    if not result.ok:
        return f"declaration {phase}: {result.reason}"
    expected = result.metadata or {}
    for field in ("artifact_path", "sha256", "user_message_id", "expires_at"):
        if declaration.get(field) != expected.get(field):
            return f"declaration {phase}.{field} no coincide con artefacto"
    return None


def _remote_verdict(
    root: Path, sha: str, baseline: str | None
) -> tuple[str, list[str]]:
    """Before: root has an origin and sha is the candidate being received.
    During: fetch main, read its explicit ref, and verify remote ancestry.
    After: return the remote SHA and fail-closed reasons for unreadable or
        advanced remote state.
    """
    reasons: list[str] = []
    rc_fetch, _, _ = _git(root, "fetch", "origin", "main")
    if rc_fetch != 0:
        reasons.append("remote-fetch-failed")
    rc_remote, remote, _ = _git(root, "ls-remote", "origin", "refs/heads/main")
    remote_sha = remote.split()[0] if rc_remote == 0 and remote.split() else ""
    if rc_remote != 0 or not remote_sha:
        reasons.append("remote-unreadable-for-verdict")
    if rc_fetch == 0 and rc_remote == 0 and remote_sha:
        if not baseline:
            reasons.append("remote-baseline-missing")
        elif remote_sha != baseline:
            reasons.append("remote-advanced-since-baseline")
        rc_ancestry, _, _ = _git(root, "merge-base", "--is-ancestor", remote_sha, sha)
        if rc_ancestry == 1:
            reasons.append("remote-advanced-not-ancestor")
        elif rc_ancestry != 0:
            reasons.append("remote-ancestry-unreadable")
    return remote_sha, reasons


def _backup_receipt(path: Path) -> None:
    """Before: path may contain a receipt that will be replaced.
    During: copy its bytes to a timestamped sibling without decoding them.
    After: preserve the previous receipt, or raise its I/O failure.
    """
    if not path.exists():
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.stem}.prev-{stamp}{path.suffix}")
    suffix = 1
    while backup.exists():
        backup = path.with_name(f"{path.stem}.prev-{stamp}-{suffix}{path.suffix}")
        suffix += 1
    backup.write_bytes(path.read_bytes())


def _receipt(  # noqa: C901
    repo: str,
    root: Path,
    motor_root: Path,
    sha: str,
    state: dict[str, Any],
    pp_ok: bool,
    pp_started: float | None = None,
    state_path: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Before: state contains the completed phase observations.
    During: fetch the remote main ref, verify its ancestry, and compose the
        operational PP receipt without treating an unreadable remote as safe;
        print the phrase only when the memory sheet is valid.
    After: write one receipt in pipeline_close and return its verdict/rc;
        an absent `state_path` suppresses the phrase, and the sheet never
        changes the receipt or its rc.
    """
    auth = _load_script(
        motor_root,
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
    receipt_path = (
        root
        / ".agent"
        / "runtime"
        / "pipeline_close"
        / f"receipt_{derived_repo}_{sha}.json"
    )
    reasons: list[str] = []
    baselines = state.get("remote_sha_by_repo")
    baseline = baselines.get(repo) if isinstance(baselines, dict) else None
    remote_sha, remote_reasons = _remote_verdict(root, sha, baseline)
    reasons.extend(remote_reasons)
    suite_root = root if repo == "motor" else motor_root
    suite_record = _suite_record(suite_root)
    suite_started = suite_record.get("started_at")
    suite_finished = suite_record.get("finished_at")
    suite_duration = suite_record.get("duration_s")
    suite_tested_sha = suite_record.get("tested_commit_sha")
    if suite_tested_sha and suite_tested_sha != state.get("sha_by_repo", {}).get(
        "motor"
    ):
        reasons.append("suite-tested-sha-mismatch")
    history_error = _suite_history_error(suite_root, suite_record)
    if history_error:
        reasons.append(history_error)
    project_root = Path(state.get("project_root", root)).resolve()
    motor_sha = state.get("sha_by_repo", {}).get("motor")
    receipt_state, l2_error = _receipt_state_with_l2(state, project_root, motor_sha)
    if l2_error:
        reasons.append(l2_error)
    phases_state = receipt_state.get("phases")
    if isinstance(phases_state, dict) and suite_tested_sha:
        phases_state = dict(phases_state)
        suite_phase = phases_state.get("S")
        suite_phase = dict(suite_phase) if isinstance(suite_phase, dict) else {}
        suite_phase["tested_sha"] = suite_tested_sha
        phases_state["S"] = suite_phase
        receipt_state["phases"] = phases_state
    phase_names = ["K", "L1", "PS", "S", "PP"]
    if isinstance(receipt_state.get("phases", {}).get("L2"), dict):
        phase_names.append("L2")
    phases = {
        phase: _receipt_phase(
            receipt_state,
            phase,
            repo,
            sha,
            suite_started,
            suite_finished,
            suite_duration,
            time.monotonic() - pp_started if pp_started is not None else None,
        )
        for phase in phase_names
    }
    phases["PP"] = {
        "verdict": "PASS" if pp_ok else "FAIL",
        "rc": 0 if pp_ok else 1,
        "started_at": _now(),
        "finished_at": _now(),
        "duration_s": time.monotonic() - pp_started if pp_started is not None else None,
        "sha256": hashlib.sha256(
            json.dumps(
                {"remote_sha": remote_sha, "reasons": sorted(reasons), "pp_ok": pp_ok},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),
        "tested_sha": sha,
    }
    previous: dict[str, Any] = {}
    try:
        previous = json.loads(receipt_path.read_text(encoding="utf-8"))
        previous_pp = previous.get("phases", {}).get("PP")
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        previous_pp = None
    if (
        isinstance(previous_pp, dict)
        and previous.get("sha40") == sha
        and previous_pp.get("verdict") == ("PASS" if pp_ok else "FAIL")
        and previous_pp.get("rc") == (0 if pp_ok else 1)
        and previous.get("phases", {}).get("S") == phases.get("S")
    ):
        phases["PP"] = previous_pp
    phrase_collector = getattr(auth, "collect_push_context", None)
    if callable(phrase_collector):
        try:
            context, _ = phrase_collector(root, tested_commit_sha=sha)
        except (OSError, ValueError, AttributeError):
            context = None
        if context is not None:
            checker = getattr(auth, "check_memory_sheet", None)
            if state_path is None:
                print("hoja-memoria: memory-sheet-state-missing")
            elif not callable(checker):
                print("hoja-memoria: memory-sheet-check-missing")
                print(state_path.parent / "HOJA_MEMORIA.md")
            else:
                memory = checker(state_path, state.get("pipeline_id"))
                if memory.ok:
                    print(context.expected.phrase)
                else:
                    print(f"hoja-memoria: {memory.reason}")
                    print(memory.path)
    motor_sha = state.get("sha_by_repo", {}).get("motor")
    expected_tested_sha = {"PS": sha, "S": motor_sha, "PP": sha}
    mismatches = {
        name: phases[name].get("tested_sha")
        for name, expected in expected_tested_sha.items()
        if not expected or phases[name].get("tested_sha") != expected
    }
    if mismatches:
        details = ", ".join(f"{name}={value!r}" for name, value in mismatches.items())
        reasons.append(
            f"tested-sha-mismatch: {details}; expected={expected_tested_sha!r}"
        )
    if not motor_sha:
        reasons.append("motor-sha-unreadable")
    if suite_started is None or suite_finished is None:
        reasons.append("suite-window-unreadable")
    for phase in ("K", "L2"):
        declaration_error = _state_declaration_error(receipt_state, project_root, phase)
        if declaration_error:
            reasons.append(declaration_error)
    if not all(
        (item.get("verdict") in {"GREEN", "PASS"} and item.get("rc", 0) == 0)
        or (
            item.get("verdict") == "DECLARADO"
            and item.get("rc", 0) == 0
            and "declaration" in item
        )
        for item in phases.values()
    ):
        reasons.append("phase-failed")
    verdict = "PASS" if not reasons else "FAIL"
    payload = {
        "pipeline_id": state.get("pipeline_id"),
        "repo": derived_repo,
        "sha40": sha,
        "remote_sha": remote_sha,
        "motor_sha": motor_sha,
        "project_root": str(project_root),
        "pipeline_complete": state.get("status") == "CERRADO" and "L2" in phases,
        "verdict": verdict,
        "phases": phases,
    }
    if reasons:
        payload["reason"] = "; ".join(reasons)
    path = receipt_path
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _backup_receipt(path)
    except OSError:
        reasons.append("receipt-backup-failed")
        payload["verdict"] = "FAIL"
        payload["reason"] = "; ".join(reasons)
        return payload, 1
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload, 0 if verdict == "PASS" else 1


def run_pp(repo: str, root: Path, motor_root: Path, sha: str, state_path: Path) -> int:
    """Before: PP receives the same read-only state path as PS.
    During: validate repository identity, then compose the receipt.
    After: print PP steps and never write state.json.
    """
    started = time.monotonic()
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"VERDICT: FAIL\nSTEP PP: FAIL {exc}")
        return 1
    observations = {
        "PP": _git(root, "rev-parse", "HEAD"),
        # This is a late PP measurement: --untracked-files=no excludes
        # untracked paths and does not replace the initial PS2-clean barrier.
        "PP-clean": _git(root, "status", "--porcelain", "--untracked-files=no"),
    }
    receipt_ensayo = _receipt_verify(root, sha, motor_root, ensayo=True)
    if not receipt_ensayo.ok:
        print(f"STEP PP: WARN recibo-ensayo: {receipt_ensayo.reason}")
    ok = (
        observations["PP"][0] == 0
        and observations["PP"][1].strip() == sha
        and observations["PP-clean"][0] == 0
        and not observations["PP-clean"][1].strip()
    )
    _payload, receipt_rc = _receipt(
        repo,
        root,
        motor_root,
        sha,
        state,
        ok,
        pp_started=started,
        state_path=state_path,
    )
    duration = time.monotonic() - started
    print(
        f"STEP PP: {'GREEN' if ok and receipt_rc == 0 else 'FAIL'} duration_s={duration:.2f}"
    )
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
        try:
            loaded_state = json.loads(args.state_json.read_text(encoding="utf-8-sig"))
            state = loaded_state if isinstance(loaded_state, dict) else None
        except (OSError, UnicodeError, json.JSONDecodeError):
            state = None
        return run_ps(
            args.repo,
            root,
            motor_root,
            args.sha,
            args.state_json.parent / "presuite" / args.repo,
            state,
        )
    return run_pp(args.repo, root, motor_root, args.sha, args.state_json)


if __name__ == "__main__":
    raise SystemExit(main())
