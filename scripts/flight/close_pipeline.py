"""Fail-closed pipeline close barrier with resumable state.

Before: ``--project-root`` names the destination repository and
``--motor-root`` names the motor checkout.  The pipeline state lives at
``<project-root>/.agent/runtime/pipeline_close/<pipeline>/state.json``.

During: ``run`` and ``resume`` execute the fixed order K -> L1 -> PS -> S ->
PP -> P -> OB -> L2.  K, L1 and L2 are subprocess guards rooted at ``motor-root``.
PS and PP invoke the single ``check_presuite.py`` call site below with the interface
``python <guard> --phase {ps|pp} --repo {motor|destino} --repo-root PATH
--sha SHA40 --state-json STATE``.  The guard prints one explicit
``VERDICT: GREEN|FAIL|NO_VERIFICABLE`` line and optional ``STEP name: ...``
lines.  Only ``VERDICT: GREEN`` with return code 0 is green; the state stores
the verdict, real return code, duration, steps and evidence digest.
Every executed phase records ``started_at`` and ``finished_at`` from the UTC
clock in ``phases.<phase>``.  Each PS/PP repository invocation records the same
pair in ``ps.<repo>.<sha40>``/``pp.<repo>.<sha40>`` and in its copy under
``phases.PS``/``phases.PP``; these are the timestamps read by
``check_presuite.py --phase pp``.  ``phases.S`` measures seal verification,
not the suite itself: the suite window is supplied by ``last-run.json``.
On resume, ``invalidated_repos`` records the union of repository invalidations
and PS/PP execute only those repositories, preserving the other sections only
when their preserved entries are green; non-green entries are re-executed and
recorded in ``reexecuted_repos``.  ``CERRADO`` requires every phase in
``PHASE_ORDER`` to be recursively GREEN with rc zero.  ``sha_by_repo`` and
``remote_sha_by_repo`` are refreshed in place before resume planning, while
historical per-SHA sections remain preserved; the aggregate still evaluates
every executed and preserved repository.
S consumes the suite seal; only --lanzar-suite makes it launch the suite. P verifies,
never executes the push (remote, ledger and user message). No external import at load.

After: every state write is sibling-temporary + flush + fsync + os.replace;
partial or unverifiable phases remain non-green.  ``status`` prints a named
error and non-zero status for an unknown pipeline.  Rotation only proposes
old/oversized pipelines to L2 and never deletes them.
"""

from __future__ import annotations  # noqa: I001 - dynamic sibling import follows

import argparse
import hashlib
import importlib.util
import json
import locale
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import check_obligaciones_diferidas as od
except ImportError:
    _od_path = Path(__file__).resolve().with_name("check_obligaciones_diferidas.py")
    _od_spec = importlib.util.spec_from_file_location(
        "_close_obligaciones_validator", _od_path
    )
    if _od_spec is None or _od_spec.loader is None:
        raise ImportError("no se pudo cargar check_obligaciones_diferidas.py") from None
    od = importlib.util.module_from_spec(_od_spec)
    _od_spec.loader.exec_module(od)

# Measurement d-10 (2026-11-28 snapshot): two complete suite logs measured
# 584476 B and 540062 B, approximately 60 B per passed test.  16719 tests
# therefore derive 16719*60 = 1003140 B; adding the measured 103740 B of
# pre-suite evidence gives 1106880 B, rounded to 1200000 B for the budget.
PIPELINE_WRITE_BUDGET_BYTES = 1_200_000
# Rotation cap = design N (10) * the measured-derived per-pipeline budget.
ROTATION_KEEP_COUNT = 10
ROTATION_MAX_BYTES = ROTATION_KEEP_COUNT * PIPELINE_WRITE_BUDGET_BYTES
# The two dated complete logs span 317940 seconds; ceiling to four days and
# retaining two such windows derives 2*4*86400 = 691200 seconds.
ROTATION_TTL_SECONDS = 691_200
# 5400 s is 1.9x the longest complete pre-suite (2763 s) in the 2026-12-22
# snapshot; it preserves margin for a valid destination suite.
PRESUITE_TIMEOUT_S = 5400
# Guards measured below one second; 600 s keeps a stuck guard diagnosable
# without changing the existing fail-closed verdict semantics.
GUARD_TIMEOUT_S = 600
# Local rev-parse and network ls-remote are normally seconds; 120 s bounds a
# network stall while preserving the previous rc/None handling.
GIT_TIMEOUT_S = 120

PHASE_ORDER = ("K", "L1", "PS", "S", "PP", "P", "OB", "L2")
REPOS = ("motor", "destino")
_ATOMIC_TEST_HOOK: Callable[[], None] | None = None
_INDEXER_PROBE = None


def _load_indexer_probe():
    """Carga el lector del indexador por ruta, tambien en un import frio."""
    global _INDEXER_PROBE
    if _INDEXER_PROBE is None:
        path = Path(__file__).resolve().with_name("indexer_registry_probe.py")
        spec = importlib.util.spec_from_file_location(
            "indexer_registry_probe_close", path
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"no se pudo cargar {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _INDEXER_PROBE = module
    return _INDEXER_PROBE


def read_indexer_registry():
    """Reutiliza el lector unico de WorkingSetRules para el diagnostico de cierre."""
    return _load_indexer_probe().read_indexer_registry()


class ClosePipelineError(RuntimeError):
    """Named fail-closed error raised by the barrier."""


class BudgetExceededError(ClosePipelineError):
    """A complete output cannot fit in the remaining write budget."""


class SimulatedProcessCutError(RuntimeError):
    """Deterministic test seam for a process cut before an atomic replace."""


@dataclass(frozen=True)
class PhaseContext:
    """Before: a phase has a pipeline and two checked-out roots.
    During: expose the immutable invocation context to a phase runner.
    After: callers can inspect the exact state path and repository roots.
    """

    project_root: Path
    motor_root: Path
    pipeline_id: str
    state_path: Path
    repo_roots: dict[str, Path]


@dataclass(frozen=True)
class PipelineResult:
    """Before: a pipeline invocation has completed or stopped closed.
    During: retain rc, state path and the final decoded state.
    After: callers can report a named non-zero result without parsing stdout.
    """

    rc: int
    state_path: Path
    state: dict[str, Any]


def _utc_now() -> str:
    """Before: the barrier needs an audit timestamp.
    During: read the current UTC clock.
    After: return an ISO-8601 timestamp with timezone information.
    """

    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    """Before: ``data`` is an evidence payload.
    During: hash the exact bytes.
    After: return a stable lowercase SHA-256 digest.
    """

    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: str | Path, data: dict[str, Any]) -> None:
    """Before: ``data`` is the complete next state document.
    During: write a sibling temporary file, fsync it, then replace atomically.
    After: readers see either the previous complete document or the new one.
    """

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if _ATOMIC_TEST_HOOK is not None:
            _ATOMIC_TEST_HOOK()
        os.replace(temporary, target)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    """Before: ``path`` names a state or evidence document.
    During: decode it and require an object.
    After: return the object or raise a named close error.
    """

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ClosePipelineError(f"STATE_UNREADABLE: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ClosePipelineError(f"STATE_INVALID: {path}")
    return value


def run_bounded(
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    encoding: str,
    errors: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Before: a close-phase child needs the bounded PS executor.
    During: load the sibling checker through the canonical split literal and
        delegate without duplicating process-control logic.
    After: return the sibling's CompletedProcess-compatible result unchanged.
    """
    path = Path(__file__).with_name("check_" + "presuite.py")
    spec = importlib.util.spec_from_file_location("close_pipeline_presuite", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.run_bounded(
        argv,
        cwd=cwd,
        timeout_s=timeout_s,
        encoding=encoding,
        errors=errors,
        env=env,
    )


def _git(root: Path, *args: str) -> tuple[int, str, str]:
    """Before: ``root`` is a repository and ``args`` is a git argv tail.
    During: execute git without a shell and capture the real rc and streams.
    After: return ``(rc, stdout, stderr)`` without raising.
    """

    try:
        result = run_bounded(
            ["git", *args],
            cwd=root,
            timeout_s=GIT_TIMEOUT_S,
            encoding=locale.getpreferredencoding(False),
            errors="replace",
        )
    except OSError as exc:
        return 127, "", str(exc)
    return result.returncode, result.stdout, result.stderr


def _head(root: Path) -> str | None:
    """Before: ``root`` may be a disposable git repository.
    During: read its full HEAD without inventing a SHA on failure.
    After: return a lowercase SHA or ``None``.
    """

    rc, out, _ = _git(root, "rev-parse", "HEAD")
    value = out.strip().lower()
    return value if rc == 0 and len(value) == 40 else None


def _remote_sha(root: Path, remote: str, branch: str) -> str | None:
    """Before: a repository and remote ref are configured.
    During: query the local or configured remote without changing it.
    After: return the observed SHA, or ``None`` when unavailable.
    """

    rc, out, _ = _git(root, "ls-remote", remote, f"refs/heads/{branch}")
    fields = out.split()
    return fields[0].lower() if rc == 0 and fields else None


def _new_state(
    project_root: Path, motor_root: Path, pipeline_id: str, state_path: Path
) -> dict[str, Any]:
    """Before: roots and a pipeline identifier are validated by the caller.
    During: construct the complete p8 state shape before any phase runs.
    After: return a resumable state with every required section present.
    """

    sha_by_repo = {"motor": _head(motor_root), "destino": _head(project_root)}
    now = _utc_now()
    return {
        "schema": "pipeline-close-v3",
        "pipeline_id": pipeline_id,
        "status": "RUNNING",
        "current_phase": "K",
        "created_at": now,
        "updated_at": now,
        "project_root": str(project_root),
        "motor_root": str(motor_root),
        "state_path": str(state_path),
        "sha_by_repo": sha_by_repo,
        "head_at_retro": {"motor": None, "destino": None},
        "k_cut": {"motor": None, "destino": None},
        "ps6b_sources": _collect_ps6b_sources(project_root, pipeline_id),
        "l2_approval": None,
        "delivery_tree": {"motor": str(motor_root), "destino": str(project_root)},
        "s_pid": None,
        "phases": {},
        "evidence": {},
        "rollback_count": 0,
        "pending_k_failures": [],
        "inherited_pending_residues": [],
        "p": {"motor": {}, "destino": {}},
        "remote_sha_by_repo": {
            "motor": _remote_sha(motor_root, "origin", "main"),
            "destino": _remote_sha(project_root, "origin", "main"),
        },
        "remote": "origin",
        "branch": "main",
        "write_budget_bytes": PIPELINE_WRITE_BUDGET_BYTES,
        "write_budget_used": 0,
    }


def _state_dir(project_root: Path, pipeline_id: str) -> Path:
    """Before: ``project_root`` and ``pipeline_id`` are caller inputs.
    During: resolve the destination-owned runtime directory.
    After: return the pipeline directory without writing it.
    """

    return project_root / ".agent" / "runtime" / "pipeline_close" / pipeline_id


def _write_state(state_path: Path, state: dict[str, Any]) -> None:
    """Before: state has been updated in memory.
    During: stamp it and publish through the atomic writer.
    After: ``state.json`` is complete and readable.
    """

    state["updated_at"] = _utc_now()
    _atomic_write_json(state_path, state)


def _normalize_result(
    result: dict[str, Any] | None, *, default_rc: int = 1
) -> dict[str, Any]:
    """Before: a phase runner may omit or contradict verdict metadata.
    During: normalize verdict, rc, duration and output fields fail-closed.
    After: return a state-safe result where only explicit green can pass.
    """

    raw = dict(result or {})
    verdict = raw.get("verdict")
    rc = raw.get("rc", default_rc)
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        rc = default_rc
    if verdict not in {"GREEN", "DECLARADO", "FAIL", "NO_VERIFICABLE"}:
        verdict = "NO_VERIFICABLE" if rc == 0 else "FAIL"
    if rc != 0 and verdict in {"GREEN", "DECLARADO"}:
        verdict = "FAIL" if verdict == "GREEN" else "NO_VERIFICABLE"
    if rc == 0 and verdict == "GREEN":
        pass
    elif verdict == "GREEN":
        verdict = "FAIL"
    raw["verdict"] = verdict
    raw["rc"] = rc
    raw["duration_s"] = float(raw.get("duration_s", 0.0) or 0.0)
    raw["output"] = str(raw.get("output", ""))
    raw.setdefault("steps", [])
    return raw


def _write_full_output(path: str | Path, output: str, *, remaining: int) -> int:
    """Before: ``output`` is a complete subprocess stream and ``remaining`` is budget.
    During: reject before opening the file when the complete bytes do not fit.
    After: write untruncated UTF-8 output and return its byte count.
    """

    data = output.encode("utf-8")
    if remaining <= 0 or len(data) > remaining:
        raise BudgetExceededError(
            f"WRITE_BUDGET_EXCEEDED: need={len(data)} remaining={remaining}"
        )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return len(data)


def _record_phase(
    state: dict[str, Any],
    phase: str,
    result: dict[str, Any],
    *,
    repo: str | None = None,
) -> None:
    """Before: a normalized phase result is available.
    During: place it in state.json under the phase or per-repo section.
    After: later phases can consume the result without a sidecar JSON.
    """

    if repo is not None:
        state.setdefault("phases", {}).setdefault(phase, {})[repo] = result
    else:
        state.setdefault("phases", {})[phase] = result
    state["current_phase"] = phase


def _record_failure(
    state: dict[str, Any],
    phase: str,
    reason: str,
    *,
    cls: str,
    repo: str | None = None,
    sha: str | None = None,
) -> None:
    """Before: a rollback-worthy phase failure was observed.
    During: append a compact K-delta draft with fact, cost and phase.
    After: the pending failure is durable in state.json.
    """

    failure = {
        "id": f"k-delta-{len(state['pending_k_failures']) + 1}",
        "fact": reason,
        "cost": "repeat affected phases",
        "phase": phase,
        "class": cls,
        "created_at": _utc_now(),
    }
    if repo:
        failure["repo"] = repo
    if sha:
        failure["sha"] = sha
    state["pending_k_failures"].append(failure)


def _guard_path(motor_root: Path, name: str) -> Path:
    """Before: ``name`` is one of the fixed guard basenames.
    During: resolve it below the parametrizable motor root.
    After: return the path to invoke without using a machine path.
    """

    return motor_root / "scripts" / "flight" / name


def _run_guard(
    *,
    name: str,
    phase: str,
    context: PhaseContext,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Before: a fixed guard name and pipeline context are available.
    During: invoke the guard as a subprocess and parse its explicit verdict.
    After: return a real rc and fail closed when the guard is absent or silent.
    """

    path = _guard_path(context.motor_root, name)
    if not path.is_file():
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 127,
            "output": "guard absent",
            "reason": "guard-absent",
            "duration_s": 0.0,
        }
    started = time.monotonic()
    try:
        completed = run_bounded(
            [
                sys.executable,
                str(path),
                "--project-root",
                str(context.project_root),
                "--motor-root",
                str(context.motor_root),
                "--pipeline",
                context.pipeline_id,
            ],
            cwd=context.motor_root,
            timeout_s=GUARD_TIMEOUT_S,
            encoding=locale.getpreferredencoding(False),
            errors="replace",
        )
    except OSError as exc:
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 127,
            "output": str(exc),
            "duration_s": time.monotonic() - started,
        }
    output = completed.stdout + completed.stderr
    if getattr(completed, "timed_out", False):
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 124,
            "output": output,
            "reason": "timeout",
            "duration_s": time.monotonic() - started,
            "steps": [],
        }
    verdict = _parse_verdict(output, completed.returncode)
    return {
        "verdict": verdict,
        "rc": completed.returncode,
        "output": output,
        "duration_s": time.monotonic() - started,
        "steps": _parse_steps(output),
    }


def _parse_steps(output: str) -> list[dict[str, str]]:
    """Before: guard output may contain step verdict lines.
    During: parse only the declared ``STEP name: verdict`` form.
    After: return structured step evidence without treating it as green alone.
    """

    steps = []
    for line in output.splitlines():
        if not line.startswith("STEP ") or ":" not in line:
            continue
        name, verdict = line[5:].split(":", 1)
        steps.append({"name": name.strip(), "verdict": verdict.strip()})
    return steps


def _parse_verdict(output: str, rc: int) -> str:
    """Before: subprocess output and its real rc are available.
    During: require one explicit aggregate verdict and reconcile it with rc.
    After: return GREEN only for the exact rc-zero contract.
    """

    explicit = None
    for line in output.splitlines():
        if line.startswith("VERDICT:"):
            explicit = line.split(":", 1)[1].strip().upper()
            break
    if explicit not in {"GREEN", "FAIL", "NO_VERIFICABLE"}:
        return "NO_VERIFICABLE" if rc == 0 else "FAIL"
    if explicit == "GREEN" and rc != 0:
        return "FAIL"
    return explicit


def _invoke_presuite(
    *,
    phase: str,
    repo: str,
    repo_root: Path,
    motor_root: Path,
    sha: str | None,
    state_path: Path,
) -> dict[str, Any]:
    """Before: PS or PP has a repo root, SHA and state path.
    During: invoke the unique pre-suite call site with explicit argv, capture
        complete output, and parse the declared aggregate and step verdicts.
    After: return verdict, real rc, duration and the state path received by
        the guard; absent/silent/contradictory output is non-green.
    """

    # Keep the canonical dynamic call-site stable for the wiring guard.
    script_name = "check_presuite.py"
    path = motor_root / "scripts" / "flight" / script_name
    started_at = _utc_now()
    if not path.is_file():
        finished_at = _utc_now()
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 127,
            "output": "pre-suite guard absent",
            "reason": "guard-absent",
            "duration_s": 0.0,
            "steps": [],
            "started_at": started_at,
            "finished_at": finished_at,
        }
    argv = [
        sys.executable,
        str(path),
        "--phase",
        phase.lower(),
        "--repo",
        repo,
        "--repo-root",
        str(repo_root),
        "--sha",
        sha or "",
        "--state-json",
        str(state_path),
    ]
    started = time.monotonic()
    try:
        completed = run_bounded(
            argv,
            cwd=motor_root,
            timeout_s=PRESUITE_TIMEOUT_S,
            encoding=locale.getpreferredencoding(False),
            errors="replace",
        )
    except OSError as exc:
        finished_at = _utc_now()
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 127,
            "output": str(exc),
            "duration_s": time.monotonic() - started,
            "steps": [],
            "started_at": started_at,
            "finished_at": finished_at,
        }
    finished_at = _utc_now()
    output = completed.stdout + completed.stderr
    if getattr(completed, "timed_out", False):
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 124,
            "output": output,
            "reason": "timeout",
            "duration_s": time.monotonic() - started,
            "steps": [],
            "state_json": str(state_path),
            "started_at": started_at,
            "finished_at": finished_at,
        }
    return {
        "verdict": _parse_verdict(output, completed.returncode),
        "rc": completed.returncode,
        "output": output,
        "duration_s": time.monotonic() - started,
        "steps": _parse_steps(output),
        "state_json": str(state_path),
        "started_at": started_at,
        "finished_at": finished_at,
    }


def _declared_phase_result(
    phase: str, context: PhaseContext, state: dict[str, Any]
) -> dict[str, Any]:
    """Use a validated declaration only after the automatic guard is absent."""

    module = _load_declared_phase()
    if module is None:
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 1,
            "output": "declaracion invalida: helper ausente",
            "reason": "declaration-helper-absent",
            "duration_s": 0.0,
        }
    target_sha = state.get("sha_by_repo", {}).get("motor")
    result = module.load_and_validate(
        context.project_root,
        context.pipeline_id,
        phase,
        target_sha or "",
    )
    if not result.ok:
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 1,
            "output": f"declaracion invalida: {result.reason}",
            "reason": f"declaration-invalid:{result.reason}",
            "duration_s": 0.0,
        }
    return {
        "verdict": "DECLARADO",
        "rc": 0,
        "output": f"{phase}: DECLARADO",
        "reason": "guard-absent-declared",
        "duration_s": 0.0,
        "declaration": result.metadata,
    }


def _load_declared_phase():
    """Load the shared declaration validator for runtime and resume checks."""

    path = Path(__file__).with_name("declared_phase.py")
    spec = importlib.util.spec_from_file_location("close_declared_phase_runtime", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _finalize_declared_receipts(state: dict[str, Any], context: PhaseContext) -> None:
    """Regenerate declared receipts after L2 through the existing sole writer."""

    phases = state.get("phases", {})
    if not isinstance(phases.get("L2"), dict):
        return
    path = Path(__file__).with_name("check_" + "presuite.py")
    spec = importlib.util.spec_from_file_location("close_pipeline_receipt_writer", path)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    sha = state.get("sha_by_repo", {}).get("destino")
    if not isinstance(sha, str):
        return
    try:
        module._receipt(
            "destino", context.project_root, context.motor_root, sha, state, True
        )
    except (OSError, ValueError, TypeError, KeyError, ImportError, AttributeError):
        return


def _collect_ps6b_sources(project_root: Path, pipeline_id: str) -> list[dict[str, Any]]:
    """Collect prior pipeline delivery trees once for the new PS6b state.

    Before: ``project_root`` owns zero or more prior pipeline state directories.
    During: read only each prior ``state.json`` and retain its registered
        ``delivery_tree`` together with the source pipeline identifier.
    After: return deterministic, readable sources and never include the current
        pipeline or malformed historical state.
    """
    root = project_root / ".agent" / "runtime" / "pipeline_close"
    if not root.is_dir():
        return []
    sources: list[dict[str, Any]] = []
    for directory in sorted(root.iterdir(), key=lambda item: item.name):
        if not directory.is_dir() or directory.name == pipeline_id:
            continue
        state_path = directory / "state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        delivery_tree = state.get("delivery_tree") if isinstance(state, dict) else None
        if isinstance(delivery_tree, dict) and delivery_tree:
            sources.append(
                {"pipeline_id": directory.name, "delivery_tree": delivery_tree}
            )
    return sources


def _bootstrap_helper_path(motor_root: Path) -> None:
    """Before: a deferred helper needs the motor package root.
    During: add only that resolved root to ``sys.path`` if absent.
    After: the helper can be imported without a module-level dependency.
    """

    root = str(motor_root.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)


def _verify_suite_seal(
    project_root: str | Path, expected_sha: str, *, motor_root: str | Path | None = None
) -> tuple[bool, str | None]:
    """Before: S needs the canonical seal for ``expected_sha``.
    During: defer-import the existing verifier after bootstrapping the motor path.
    After: return exactly the consumed helper's fail-closed result.
    """

    root = Path(motor_root or project_root).resolve()
    _bootstrap_helper_path(root)
    from scripts.flight.verify_user_authorization import _verify_suite_seal as helper

    return helper(Path(project_root).resolve(), expected_sha)


def _reconcile_push_attempt(
    record: dict[str, Any],
    observed_remote_sha: str | None,
    *,
    ledger: Any | None = None,
    motor_root: str | Path | None = None,
) -> bool:
    """Before: P has an attempt record and observed remote SHA.
    During: defer-import the existing ledger reconciler with its own bootstrap.
    After: return the helper's boolean result, or false without a ledger.
    """

    if ledger is None:
        return False
    root = Path(motor_root or Path.cwd()).resolve()
    _bootstrap_helper_path(root)
    from scripts.flight.verify_user_authorization import reconcile_push_attempt

    return bool(reconcile_push_attempt(ledger, record, observed_remote_sha))


def reconcile_push(
    record: dict[str, Any], observed_remote_sha: str | None, **deferred: Any
) -> bool:
    """Before: a P attempt is ready for reconciliation.
    During: route through the deferred helper seam; ``deferred`` carries the
        ledger and ``motor_root`` used by the production caller.
        This keeps the public seam independent from deferred import details.
    After: return its fail-closed boolean result.
    """

    return _reconcile_push_attempt(record, observed_remote_sha, **deferred)


def verify_suite(  # noqa: C901
    project_root: str | Path,
    expected_sha: str,
    history_hint: dict[str, Any] | None,
) -> bool:
    """Before: S has a project root, expected SHA and optional test hint.
    During: consume the deferred seal, then require readable last-run/history,
        the sealed SHA and timestamps, and a non-regressed passed count unless
        an explicit explanation is present.
    After: return true only for a complete fresh-green evidence chain.
    """

    if history_hint and history_hint.get("reason") not in {None, "fresh_green"}:
        return False
    ok, _reason = _verify_suite_seal(project_root, expected_sha)
    if not ok:
        return False
    runtime = Path(project_root) / ".agent" / "runtime" / "pytest-safe"
    last_run = runtime / "last-run.json"
    history = runtime / "run_history.jsonl"
    try:
        seal = json.loads(last_run.read_text(encoding="utf-8"))
        rows = []
        for line in history.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    return False
                rows.append(row)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return False
    if not isinstance(seal, dict):
        return False
    started = seal.get("started_at")
    finished = seal.get("finished_at")
    if seal.get("tested_commit_sha") != expected_sha or not started or not finished:
        return False
    if not any(
        row.get("tested_commit_sha") == expected_sha
        and row.get("started_at") == started
        and row.get("finished_at") == finished
        for row in rows
    ):
        return False
    passed = seal.get("passed")
    comparable = [
        int(row["passed"])
        for row in rows
        if isinstance(row.get("passed"), int)
        and not (
            row.get("started_at") == started and row.get("finished_at") == finished
        )
    ]
    if comparable and isinstance(passed, int) and passed < max(comparable):
        return bool(seal.get("explanation") or seal.get("passed_explanation"))
    return True


def _can_preserve_repo(repo: str, preserved: Any, invalidated_repos: set[str]) -> bool:
    """Before: a PS/PP repository entry may be preserved during resume.
    During: require that it is not invalidated and recursively green.
    After: return whether copying the entry preserves a verified invariant.
    """

    return (
        repo not in invalidated_repos
        and isinstance(preserved, dict)
        and _is_green(preserved)
    )


def _mark_reexecuted_repo(state: dict[str, Any], phase: str, repo: str) -> None:
    """Before: a PS/PP repository is about to be invoked.
    During: add it once to the per-phase re-execution record.
    After: ``reexecuted_repos`` contains the effective repositories for resume.
    """

    phase_reexecuted = state.setdefault("reexecuted_repos", {}).setdefault(phase, [])
    if repo not in phase_reexecuted:
        phase_reexecuted.append(repo)


def _default_phase(  # noqa: C901 - dispatcher explicito
    phase: str, context: PhaseContext, state: dict[str, Any]
) -> dict[str, Any]:
    """Before: a production phase is selected.
    During: dispatch to its fixed guard/helper implementation.
    After: return one aggregate result with no fail-open fallback.
    """

    if phase == "K":
        result = _run_guard(
            name="check_retro_p13.py", phase=phase, context=context, state=state
        )
        return (
            _declared_phase_result(phase, context, state)
            if result.get("reason") == "guard-absent"
            else result
        )
    if phase == "L1":
        return _run_guard(
            name="check_producer_registry.py", phase=phase, context=context, state=state
        )
    if phase == "L2":
        result = _run_guard(
            name="check_pipeline_residues.py", phase=phase, context=context, state=state
        )
        return (
            _declared_phase_result(phase, context, state)
            if result.get("reason") == "guard-absent"
            else result
        )
    if phase == "OB":
        return _run_obligations_barrier(context, state)
    if phase in {"PS", "PP"}:
        entries = {}
        invalidated = state.get("invalidated_repos")
        invalidated_repos = set(invalidated) if invalidated is not None else set(REPOS)
        previous = state.get("phases", {}).get(phase, {})
        for repo, root in context.repo_roots.items():
            preserved = previous.get(repo) if isinstance(previous, dict) else None
            if _can_preserve_repo(repo, preserved, invalidated_repos):
                entries[repo] = dict(preserved)
            else:
                _mark_reexecuted_repo(state, phase, repo)
                entries[repo] = _invoke_presuite(
                    phase=phase,
                    repo=repo,
                    repo_root=root,
                    motor_root=context.motor_root,
                    sha=state["sha_by_repo"].get(repo),
                    state_path=context.state_path,
                )
        green = all(_is_green(item) for item in entries.values())
        return {
            "verdict": "GREEN" if green else "NO_VERIFICABLE",
            "rc": 0 if green else 1,
            "repos": entries,
            "output": "\n".join(item["output"] for item in entries.values()),
        }
    if phase == "S":
        sha = state["sha_by_repo"].get("motor")
        if not sha:
            return {"verdict": "NO_VERIFICABLE", "rc": 1, "output": "motor sha absent"}
        return _suite_phase(context, state, sha)
    if phase == "P":
        return _run_push_verification(context, state)
    return {"verdict": "NO_VERIFICABLE", "rc": 1, "output": "unknown phase"}


SUITE_ENTRY_REJECTED_RC = 80
SUITE_MAX_RUNTIME_S = 14400.0
PS0B_STEP_NAMES = (
    "hermetic-environment",
    "role-gate",
    "pytest-lock",
    "foreign-pytest",
    "disk-free",
)


def _load_sibling_presuite() -> Any:
    """Before: the sibling presuite module is available beside this script.
    During: load it by path under a private module name.
    After: return the loaded presuite module or raise ``ImportError``.
    """

    path = Path(__file__).with_name("check_" + "presuite.py")
    spec = importlib.util.spec_from_file_location("close_pipeline_suite_presuite", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _only_dead_lock(text: str) -> bool:
    """Before: PS0b observations contain one formatted line per step.
    During: validate the complete step set and isolate a stale positive lock.
    After: return true only for the permitted dead-lock exception.
    """

    steps: dict[str, tuple[int, str]] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([a-z0-9-]+): rc=(-?\d+) (.*)", line)
        if match is None or match.group(1) not in PS0B_STEP_NAMES:
            continue
        name = match.group(1)
        if name in steps:
            return False
        steps[name] = (int(match.group(2)), match.group(3))
    if set(steps) != set(PS0B_STEP_NAMES):
        return False
    lock_rc, lock_text = steps.pop("pytest-lock")
    dead = re.fullmatch(r"pytest-lock: stale or malformed pid=[1-9]\d*", lock_text)
    others_green = all(rc == 0 for rc, _text in steps.values())
    return lock_rc == 1 and dead is not None and others_green


def _suite_timeout_s() -> float:
    """Before: the runner timeout may be absent or malformed in the environment.
    During: parse its configured limit with the runner's default fallback.
    After: return the runner limit plus the presuite margin.
    """

    try:
        limit = float(os.environ.get("MAX_RUNTIME_SECONDS", "14400"))
    except (TypeError, ValueError):
        limit = SUITE_MAX_RUNTIME_S
    return limit + PRESUITE_TIMEOUT_S


def _run_suite_entry(args) -> tuple[int, str, str]:
    """Before: ``args`` identifies a checked pipeline and delivery motor.
    During: rerun PS0a/PS0b and invoke the bounded suite runner fail-closed.
    After: return the runner's exact code and captured streams.
    """

    state_path = (
        _state_dir(Path(args.project_root).resolve(), args.pipeline_id) / "state.json"
    )
    state = _read_json(state_path)
    sha = args.sha
    tree = Path(state["delivery_tree"]["motor"])
    presuite = _load_sibling_presuite()
    ps0a_rc, reason, _duration = presuite._ps0a_observation("motor", tree, sha, state)
    if ps0a_rc != 0:
        raise ClosePipelineError(f"PS0a: {reason}")
    ps0b_rc, text = presuite._ps0b_observations(tree, tree)
    if ps0b_rc != 0 and not (ps0b_rc == 1 and _only_dead_lock(text)):
        raise ClosePipelineError(f"PS0b: {text}")
    env = os.environ.copy()
    env.pop("AGENT_PROJECT_ROOT", None)
    result = run_bounded(
        [
            sys.executable,
            str(tree / "scripts" / "run_pytest_safe.py"),
            "--level",
            "all",
        ],
        cwd=tree,
        timeout_s=_suite_timeout_s(),
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return result.returncode, result.stdout, result.stderr


def _emit_suite_output(text: str, stream: Any) -> None:
    """Before: suite output may contain characters unsupported by a stream.
    During: write bytes or escaped text while suppressing stream failures.
    After: output emission never changes the suite result or raises.
    """

    if not text or stream is None:
        return
    with suppress(Exception):
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(text.encode("utf-8", errors="replace"))
            buffer.flush()
        else:
            stream.write(
                text.encode("ascii", errors="backslashreplace").decode("ascii")
            )
            stream.flush()


def _suite_entry(args) -> int:
    """Before: the detached suite process has parsed its entry arguments.
    During: run the guarded suite and emit both child streams safely.
    After: return the child code or 80 when entry validation failed.
    """

    try:
        rc, stdout, stderr = _run_suite_entry(args)
    except Exception as exc:
        _emit_suite_output(
            f"REPETIR LA COMPROBACION PREVIA (PS): {type(exc).__name__}: {exc}\n",
            sys.stdout,
        )
        return SUITE_ENTRY_REJECTED_RC
    _emit_suite_output(stdout, sys.stdout)
    _emit_suite_output(stderr, sys.stderr)
    return rc


SUITE_RUNNING_RC = 3
SUITE_MAX_ATTEMPTS = 2
SUITE_SPENT_CODES = (75, 76, 77, 124, 127)
SUITE_REPEAT_PS_CODES = (78, 80)
SUITE_HELD_REASONS = ("suite-en-curso", "suite-bloqueada")
SUITE_REJECTED = {"verdict": "FAIL", "rc": 1, "output": "suite seal rejected"}
_SUITE_LAUNCHER = None


@dataclass(frozen=True)
class _LaunchContext(PhaseContext):
    """Before: a close context may carry the optional suite operations directory.
    During: preserve the normal context and expose the resolved launch directory.
    After: suite phases can distinguish launch-enabled and legacy execution.
    """

    ops_dir: Path | None = None


@dataclass(frozen=True)
class _SuiteRun:
    """Before: launcher artifacts describe one detached suite attempt.
    During: retain its check result and matching launch metadata.
    After: callers can classify the attempt without rereading artifacts.
    """

    rc: int
    detail: str
    run_id: str | None
    sha: str | None
    intento: int | None
    inicio: str | None
    exit_code: int | None
    finished_at: str | None


def _with_ops_dir(context: PhaseContext, lanzar_suite: str | Path | None):
    """Before: ``context`` is the immutable close context.
    During: add a resolved operations directory only when the flag was supplied.
    After: return the original context or a launch-capable context.
    """

    if lanzar_suite is None:
        return context
    return _LaunchContext(**context.__dict__, ops_dir=Path(lanzar_suite).resolve())


def _suite_base(context: PhaseContext) -> Path:
    """Before: the pipeline state path identifies the owning pipeline.
    During: derive the fixed detached-suite output base below that pipeline.
    After: return the base whose suffix files hold the suite run artifacts.
    """

    return context.state_path.parent / "suite" / "s"


def _load_suite_launcher():
    """Before: the sibling launcher is the only lock and launch implementation.
    During: load it once by filesystem path without importing it globally.
    After: return the cached launcher module.
    """

    global _SUITE_LAUNCHER
    if _SUITE_LAUNCHER is None:
        path = Path(__file__).with_name("launch_suite_detached.py")
        spec = importlib.util.spec_from_file_location(
            "close_pipeline_suite_launcher", path
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"no se pudo cargar {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _SUITE_LAUNCHER = module
    return _SUITE_LAUNCHER


def _run_launcher(context: PhaseContext, *args) -> tuple[int, str]:
    """Before: launcher arguments and the delivery motor are available.
    During: invoke the sibling launcher through the bounded subprocess seam.
    After: return its code and trimmed combined output, or 127 on OS failure.
    """

    try:
        completed = run_bounded(
            [
                sys.executable,
                str(_guard_path(context.motor_root, "launch_suite_detached.py")),
                *args,
            ],
            cwd=context.motor_root,
            timeout_s=GUARD_TIMEOUT_S,
            encoding=locale.getpreferredencoding(False),
            errors="replace",
        )
        return completed.returncode, (completed.stdout + completed.stderr).strip()
    except OSError as exc:
        return 127, str(exc)


def _suite_file(path: Path) -> dict[str, Any]:
    """Before: ``path`` names a launcher JSON artifact.
    During: reuse the canonical JSON reader and convert unreadable artifacts to empty data.
    After: return an object or an empty object for malformed evidence.
    """

    try:
        return _read_json(path)
    except ClosePipelineError:
        return {}


def _suite_run_fields(context: PhaseContext) -> dict[str, Any]:
    """Before: a launch artifact may contain a command and timing metadata.
    During: extract the five durable fields needed by pipeline state.
    After: invalid or missing values are represented by ``None``.
    """

    launch = _suite_file(Path(f"{_suite_base(context)}.launch.json"))
    command = launch.get("cmd")
    sha = None
    intento = None
    if isinstance(command, list):
        for index, value in enumerate(command[:-1]):
            if value == "--sha" and re.fullmatch(
                r"[0-9a-f]{40}", str(command[index + 1])
            ):
                sha = str(command[index + 1])
            if value == "--intento":
                try:
                    candidate = int(command[index + 1])
                except (IndexError, TypeError, ValueError):
                    continue
                if candidate > 0:
                    intento = candidate
    return {
        "run_id": launch.get("run_id")
        if isinstance(launch.get("run_id"), str)
        else None,
        "sha": sha,
        "intento": intento,
        "out_base": str(_suite_base(context)),
        "inicio": launch.get("launched_at")
        if isinstance(launch.get("launched_at"), str)
        else None,
    }


def _read_suite_run(context: PhaseContext) -> _SuiteRun | None:
    """Before: the suite base may or may not have a launch artifact.
    During: check only an existing launch and join matching state metadata.
    After: return one classified artifact record or ``None`` when unlaunched.
    """

    launch_path = Path(f"{_suite_base(context)}.launch.json")
    if not launch_path.exists():
        return None
    fields = _suite_run_fields(context)
    rc, detail = _run_launcher(
        context, "check", "--out-base", str(_suite_base(context))
    )
    state = _suite_file(Path(f"{_suite_base(context)}.state.json"))
    matching = state.get("run_id") == fields.get("run_id")
    exit_code = state.get("exit_code") if matching else None
    finished_at = state.get("finished_at") if matching else None
    return _SuiteRun(
        rc=rc,
        detail=detail,
        run_id=fields.get("run_id"),
        sha=fields.get("sha"),
        intento=fields.get("intento"),
        inicio=fields.get("inicio"),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        finished_at=finished_at if isinstance(finished_at, str) else None,
    )


def _suite_kind(run: _SuiteRun | None, sha: str) -> str:
    """Before: a suite record and current motor SHA may be absent or valid.
    During: classify live, settled, repeated-PS, dead, and red attempts in order.
    After: return the stable suite state-machine kind.
    """

    if run is None:
        return "ninguna"
    if run.rc == 0:
        return "viva"
    if run.sha is None or run.intento is None:
        return "ilegible"
    if run.sha != sha:
        return "ninguna"
    if run.rc == 10:
        return "bien"
    if run.rc != 11 or run.exit_code in SUITE_SPENT_CODES:
        return "muerta"
    if run.exit_code in SUITE_REPEAT_PS_CODES:
        return "repetir"
    return "roja"


def _presuite_after(state: dict[str, Any], finished_at: str | None) -> bool:
    """Before: a suite finish timestamp and persisted PS phase may be present.
    During: parse timezone-aware timestamps and compare both repository starts.
    After: return true only when both PS observations began after the suite.
    """

    if not isinstance(finished_at, str):
        return False
    try:
        finished = datetime.fromisoformat(finished_at)
        if finished.tzinfo is None:
            return False
    except (TypeError, ValueError):
        return False
    phases = state.get("phases", {})
    ps = phases.get("PS", {}) if isinstance(phases, dict) else {}
    return all(
        isinstance(ps.get(repo), dict)
        and isinstance(ps[repo].get("started_at"), str)
        and _after_timestamp(ps[repo]["started_at"], finished)
        for repo in REPOS
    )


def _after_timestamp(value: str, finished: datetime) -> bool:
    """Before: ``value`` is an ISO timestamp from a PS phase.
    During: parse it and compare it with the suite finish instant.
    After: return false for malformed or naive timestamps and true otherwise.
    """

    try:
        current = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return current.tzinfo is not None and current > finished


def _suite_resume_command(
    context: PhaseContext, state: dict[str, Any], *, launch: bool
) -> str:
    """Before: state and context identify a resumable close operation.
    During: append the flight and optional suite-launch arguments in CLI order.
    After: return a quoted command suitable for an operator message.
    """

    script = context.motor_root / "scripts" / "flight" / "close_pipeline.py"
    command = f'"{sys.executable}" "{script}" --project-root "{context.project_root}" --motor-root "{context.motor_root}" --pipeline "{context.pipeline_id}"'
    if state.get("cierre_vuelo"):
        command += " --cierre-vuelo"
    if launch:
        ops = getattr(context, "ops_dir", None)
        command += f' --lanzar-suite "{ops if ops is not None else "<dir_vuelo>"}"'
    return command + " resume"


def _suite_blocked(
    context: PhaseContext, state: dict[str, Any], cause: str, *, retry: bool = False
) -> dict[str, Any]:
    """Before: suite progress cannot be accepted as green.
    During: form a non-green S result and optionally expose its retry command.
    After: the caller can block S without recording a suite failure residue.
    """

    output = f"S BLOQUEADA: {cause}"
    if retry:
        output += f"\nREANUDAR: {_suite_resume_command(context, state, launch=True)}"
    return {
        "verdict": "NO_VERIFICABLE",
        "rc": 1,
        "reason": "suite-bloqueada",
        "output": output,
    }


def _suite_in_progress(state: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Before: a launcher accepted a detached suite attempt.
    During: persist its five identifying fields and expose the live state.
    After: S is non-green but explicitly marked as running with rc 3.
    """

    state["s_run"] = fields
    return {
        "verdict": "NO_VERIFICABLE",
        "rc": SUITE_RUNNING_RC,
        "reason": "suite-en-curso",
        "output": f"suite en curso run_id={fields.get('run_id')} intento={fields.get('intento')} sha={fields.get('sha')}",
    }


def _settled_suite_result(
    context: PhaseContext, state: dict[str, Any], run: _SuiteRun | None, sha: str
) -> dict[str, Any] | None:
    """Before: a checked suite attempt may have settled between observations.
    During: classify live, red, and sealed outcomes without launching again.
    After: return a terminal result or ``None`` when a launch is permitted.
    """

    kind = _suite_kind(run, sha)
    if kind == "viva" and run is not None:
        return _suite_in_progress(state, _suite_run_fields(context))
    if kind == "roja":
        return dict(SUITE_REJECTED)
    if kind == "bien":
        sealed = verify_suite(context.motor_root, sha, None)
        return (
            {"verdict": "GREEN", "rc": 0, "output": "suite seal verified"}
            if sealed
            else dict(SUITE_REJECTED)
        )
    return None


def _suite_unlaunched_cause(run: _SuiteRun | None, sha: str) -> str:
    """Before: a prior attempt is not eligible for automatic launch.
    During: describe malformed, repeated-PS, or dead evidence with its detail.
    After: return a fail-closed operator-facing cause string.
    """

    kind = _suite_kind(run, sha)
    if kind == "ilegible":
        return "s.launch.json ilegible o incompleto; compruebe que no hay suite viva y borre suite/s.*"
    if kind == "repetir":
        return "la suite no llego a correr; falta repetir PS"
    if kind == "muerta":
        if run is not None and run.intento < SUITE_MAX_ATTEMPTS:
            return f"la suite murio o no llego a acabar (rc={run.rc}, exit_code={run.exit_code}, {run.detail or 'sin detalle'}); queda un intento"
        return "la suite murio o no llego a acabar; intentos agotados: queda lanzar la suite a mano o un commit nuevo, soltando antes el candado"
    if run is None:
        return "suite sin lanzamiento"
    return f"corrida {run.run_id or '<sin-run-id>'} no relanzable (rc={run.rc}, exit_code={run.exit_code}, {run.detail or 'sin detalle'})"


def _next_suite_attempt(
    state: dict[str, Any], run: _SuiteRun | None, sha: str
) -> tuple[int | None, str]:
    """Before: the current suite attempt has been classified.
    During: choose the first attempt, a same-attempt PS retry, or one relaunch.
    After: return an attempt number or an explanatory blocking cause.
    """

    kind = _suite_kind(run, sha)
    if kind == "ninguna":
        return 1, ""
    if kind == "ilegible":
        return (
            None,
            _suite_unlaunched_cause(run, sha),
        )
    if kind == "repetir":
        return (
            (run.intento, "")
            if run is not None and _presuite_after(state, run.finished_at)
            else (None, _suite_unlaunched_cause(run, sha))
        )
    if kind == "muerta" and run is not None:
        if run.intento >= SUITE_MAX_ATTEMPTS:
            return (
                None,
                _suite_unlaunched_cause(run, sha),
            )
        return run.intento + 1, ""
    return None, _suite_unlaunched_cause(run, sha)


def _is_delivery_tree(state: dict[str, Any], context: PhaseContext) -> bool:
    """Before: state records the motor that passed delivery preflight.
    During: resolve that path and compare it with the active context motor.
    After: return whether detached execution targets the registered tree.
    """

    value = (
        state.get("delivery_tree", {}).get("motor")
        if isinstance(state.get("delivery_tree"), dict)
        else None
    )
    try:
        return Path(value).resolve() == context.motor_root.resolve()
    except (TypeError, OSError, RuntimeError):
        return False


def _suite_entry_command(context: PhaseContext, sha: str, intento: int) -> list[str]:
    """Before: context identifies the project, motor, and pipeline.
    During: build the detached internal close command with fixed interpreter path.
    After: return the complete command following the launch separator.
    """

    return [
        str(context.motor_root / ".venv" / "Scripts" / "python.exe"),
        str(context.motor_root / "scripts" / "flight" / "close_pipeline.py"),
        "--project-root",
        str(context.project_root),
        "--motor-root",
        str(context.motor_root),
        "--pipeline",
        context.pipeline_id,
        "s-entrada",
        "--sha",
        sha,
        "--intento",
        str(intento),
    ]


def _launch_suite(
    context: PhaseContext, state: dict[str, Any], sha: str, ops_dir: Path, intento: int
) -> dict[str, Any]:
    """Before: S has a valid delivery tree and an available suite attempt.
    During: invoke the detached launcher while holding the caller's suite lock.
    After: return running state on acceptance or a retryable blocked result.
    """

    if not _is_delivery_tree(state, context):
        return _suite_blocked(
            context, state, "motor-root no es el arbol de entrega registrado"
        )
    base = _suite_base(context)
    cmd = _suite_entry_command(context, sha, intento)
    rc, text = _run_launcher(
        context,
        "launch",
        "--clone",
        str(context.motor_root),
        "--out-base",
        str(base),
        "--ops-dir",
        str(ops_dir),
        "--",
        *cmd,
    )
    if rc != 0:
        return _suite_blocked(
            context,
            state,
            f"lanzador rechazo (rc={rc}): {text}",
            retry=rc == 2 or intento < SUITE_MAX_ATTEMPTS,
        )
    return _suite_in_progress(state, _suite_run_fields(context))


def _suite_phase_with_launch(
    context: PhaseContext, state: dict[str, Any], sha: str, ops_dir: Path
) -> dict[str, Any]:
    """Before: S is launch-enabled and the suite directory may be absent.
    During: serialize reading and launching through the dedicated close lock.
    After: return a running, settled, or blocked suite result.
    """

    base = _suite_base(context)
    base.parent.mkdir(parents=True, exist_ok=True)
    launcher = _load_suite_launcher()
    lock = launcher._open_lock(base.parent / "cierre.lock")
    if lock is None:
        return _suite_blocked(
            context, state, "otro cierre tiene suite/cierre.lock", retry=True
        )
    try:
        run = _read_suite_run(context)
        settled = _settled_suite_result(context, state, run, sha)
        if settled is not None:
            return settled
        intento, cause = _next_suite_attempt(state, run, sha)
        if intento is None:
            return _suite_blocked(
                context, state, cause, retry=_suite_kind(run, sha) == "repetir"
            )
        return _launch_suite(context, state, sha, ops_dir, intento)
    finally:
        launcher._close_lock(lock)


def _suite_phase(
    context: PhaseContext, state: dict[str, Any], sha: str
) -> dict[str, Any]:
    """Before: S has a current motor SHA and optional launch context.
    During: honor a valid seal, then classify or launch the detached suite.
    After: return the same green seal result or a fail-closed suite result.
    """

    if verify_suite(context.motor_root, sha, None):
        return {"verdict": "GREEN", "rc": 0, "output": "suite seal verified"}
    ops_dir = getattr(context, "ops_dir", None)
    if ops_dir is not None:
        return _suite_phase_with_launch(context, state, sha, ops_dir)
    run = _read_suite_run(context)
    settled = _settled_suite_result(context, state, run, sha)
    if settled is not None:
        return settled
    kind = _suite_kind(run, sha)
    if kind == "ninguna":
        return dict(SUITE_REJECTED)
    return _suite_unlaunched(context, state, run, sha)


def _suite_unlaunched(
    context: PhaseContext, state: dict[str, Any], run: _SuiteRun | None, sha: str
) -> dict[str, Any]:
    """Before: a legacy no-flag S phase has a non-live suite attempt.
    During: describe it and expose a launch retry only while an attempt remains.
    After: return the fail-closed blocked result required by the legacy path.
    """

    kind = _suite_kind(run, sha)
    retry = kind == "repetir" or (
        kind == "muerta" and run is not None and run.intento < SUITE_MAX_ATTEMPTS
    )
    return _suite_blocked(
        context, state, _suite_unlaunched_cause(run, sha), retry=retry
    )


def _suite_running_result(
    state: dict[str, Any], context: PhaseContext, run: _SuiteRun
) -> PipelineResult:
    """Before: a launcher's check reports a live suite before resume planning.
    During: copy its current fields and mark S as running without other changes.
    After: return rc 3 with a durable S_RUNNING state.
    """

    state["s_run"] = _suite_run_fields(context)
    state["status"] = "S_RUNNING"
    state["current_phase"] = "S"
    _write_state(context.state_path, state)
    return PipelineResult(SUITE_RUNNING_RC, context.state_path, state)


def _suite_needs_presuite(
    state: dict[str, Any], context: PhaseContext, run: _SuiteRun | None
) -> bool:
    """Before: resume has observed a prior suite requiring possible PS retry.
    During: require same current SHA, non-green S, and PS older than the run.
    After: return whether both repositories must be invalidated for PS.
    """

    sha = state.get("sha_by_repo", {}).get("motor")
    if run is None or _suite_kind(run, sha) != "repetir":
        return False
    if _phase_green(state, "S") or verify_suite(context.motor_root, sha, None):
        return False
    return not _presuite_after(state, run.finished_at)


def _load_push_authority(motor_root: Path) -> tuple[Any, Any]:
    """Carga los dos modulos de P usando siempre la raiz del motor.

    Before: P necesita el verificador y el resolvedor del almacen sin importar
        dependencias externas al cargar ``close_pipeline``.
    During: anade ``motor_root`` al path y difiere ambos imports.
    After: devuelve ``(authority, store)`` o propaga ``ImportError``.
    """

    _bootstrap_helper_path(motor_root)
    from scripts.flight import (
        autorizacion_fuera_vuelo as store,
        verify_user_authorization as authority,
    )

    return authority, store


def _head_moved_after_push(state: dict[str, Any], context: PhaseContext) -> list[str]:
    """Detecta cambios de HEAD despues de P.

    Before: cada repo tiene una entrada P persistida.
    During: relee HEAD sin modificar ningun repo.
    After: devuelve los repos ausentes o distintos de su SHA P.
    """

    result = state.get("phases", {}).get("P", {})
    moved: list[str] = []
    for repo, root in context.repo_roots.items():
        entry = result.get(repo) if isinstance(result, dict) else None
        expected = entry.get("sha") if isinstance(entry, dict) else None
        live = _head(root)
        if live is None or live != expected:
            moved.append(repo)
    return moved


def _push_phase_matches_state(result: dict[str, Any], state: dict[str, Any]) -> bool:
    """Comprueba la vigencia del agregado P.

    Before: ``result`` es la fase P normalizada y ``state`` conserva sus SHA.
    During: exige GREEN, rc cero y una entrada valida para cada repo.
    After: devuelve true solo si ambos SHA coinciden con el estado actual.
    """

    expected_shas = state.get("sha_by_repo", {})
    return all(
        isinstance(result.get(repo), dict)
        and _is_green(result[repo])
        and isinstance(result[repo].get("sha"), str)
        and result[repo]["sha"] == expected_shas.get(repo)
        for repo in REPOS
    )


def _block_failed_phase(
    state: dict[str, Any], context: PhaseContext, phase: str, result: dict[str, Any]
) -> None:
    """Registra el delta legacy y bloquea una fase no satisfecha.

    Before: ``result`` no satisface la fase que se estaba ejecutando.
    During: conserva la retrocompatibilidad de S y PP y escribe el estado.
    After: el estado queda BLOCKED con la fase de reanudacion adecuada.
    """

    if phase == "S" and result.get("reason") in SUITE_HELD_REASONS:
        state["current_phase"] = "S"
        state["status"] = (
            "S_RUNNING" if result.get("reason") == "suite-en-curso" else "BLOCKED"
        )
        _write_state(context.state_path, state)
        return
    if phase == "S":
        _record_failure(
            state,
            phase,
            result.get("reason", "suite-failed"),
            cls="suite",
            repo="motor",
            sha=state.get("sha_by_repo", {}).get("motor"),
        )
        state["current_phase"] = "PS_PENDIENTE"
    elif phase == "PP" and _phase_green(state, "PS"):
        failed_repo = "motor"
        failed_sha = state.get("sha_by_repo", {}).get(failed_repo)
        for candidate, candidate_result in result.get("repos", {}).items():
            if not _is_green(candidate_result):
                failed_repo = candidate
                failed_sha = state.get("sha_by_repo", {}).get(candidate)
                break
        _record_failure(
            state,
            phase,
            result.get("reason", "pp-failed"),
            cls="hueco-PS",
            repo=failed_repo,
            sha=failed_sha,
        )
        state["current_phase"] = "PS_PENDIENTE"
    state["status"] = "BLOCKED"
    _write_state(context.state_path, state)


@dataclass(frozen=True)
class _PushVerificationTarget:
    """Objetivo de P con el remoto observado sin efectos secundarios.

    Before: Git ya hizo legibles HEAD, la URL push y la ref remota.
    During: conserva los datos inmutables usados por ledger y revalidacion.
    After: los consumidores pueden evaluar un repo sin volver a derivar su
        identidad.
    """

    repo: str
    root: Path
    repository: str
    remote: str
    branch: str
    sha: str
    observed: str


def _push_repository(root: Path, remote: str, authority: Any) -> str | None:
    """Deriva el nombre de repositorio solo de una URL push unica.

    Before: ``root`` es una raiz git y ``remote`` el remoto configurado.
    During: consulta las URLs push sin shell y elimina lineas vacias.
    After: devuelve el nombre derivado o ``None`` si la URL no es unica.
    """

    rc, output, _error = _git(root, "remote", "get-url", "--push", "--all", remote)
    urls = [line.strip() for line in output.splitlines() if line.strip()]
    if rc != 0 or len(urls) != 1:
        return None
    repository = authority._repo_from_url(urls[0])
    return repository or None


def _push_target(
    repo: str, root: Path, state: dict[str, Any], authority: Any
) -> tuple[_PushVerificationTarget | None, str, str]:
    """Construye el objetivo o el motivo de no poder observarlo.

    Before: ``state`` contiene la rama, remoto y SHA esperado del repositorio.
    During: lee HEAD remoto y la URL push actual, sin escribir estado.
    After: devuelve un objetivo completo o ``push-head-ilegible``,
        ``push-remoto-ilegible`` o ``push-url-ilegible``.
    """

    sha = state.get("sha_by_repo", {}).get(repo)
    if not isinstance(sha, str) or not sha:
        return None, "push-head-ilegible", ""
    remote = str(state.get("remote", "origin"))
    branch = str(state.get("branch", "main"))
    observed = _remote_sha(root, remote, branch)
    if observed is None:
        return None, "push-remoto-ilegible", ""
    repository = _push_repository(root, remote, authority)
    if repository is None:
        return None, "push-url-ilegible", ""
    return (
        _PushVerificationTarget(
            repo, root, repository, remote, branch, sha.lower(), observed.lower()
        ),
        "",
        "",
    )


def _push_entry(
    repo: str,
    verdict: str,
    reason: str,
    sha: str | None,
    observed: str | None,
    detail: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Forma una entrada de P con rc y una linea de diagnostico estable.

    Before: la evaluacion de un repositorio ya tiene veredicto y motivo.
    During: conserva SHA, remoto y metadatos opcionales en la entrada.
    After: devuelve una entrada compatible con ``_is_green`` y el estado.
    """

    text = " ".join(part for part in (repo, verdict, reason, detail) if part)
    entry = {
        "verdict": verdict,
        "rc": 0 if verdict == "GREEN" else 1,
        "sha": sha,
        "remote_sha": observed,
        "reason": reason,
        "output": text,
    }
    entry.update(extra)
    return entry


def _green_push_entry(
    target: _PushVerificationTarget, message_id: str
) -> dict[str, Any]:
    """Forma la unica entrada GREEN de P tras una revalidacion positiva.

    Before: el registro CONSUMIDO ya revalido contra Git y el almacen.
    During: conserva el SHA, remoto y messageId de la autorizacion.
    After: devuelve una entrada GREEN compatible con el agregado de P.
    """

    return _push_entry(
        target.repo,
        "GREEN",
        "push-verificado",
        target.sha,
        target.observed,
        message_id=message_id,
    )


def _revalidate_push_record(
    target: _PushVerificationTarget, record: dict[str, Any], authority: Any, store: Any
) -> tuple[bool, str, str | None]:
    """Revalida un registro CONSUMIDO contra git y el almacen T3.

    Before: ``record`` casa con repo, ref y fullSha del objetivo.
    During: reconstruye la frase desde el rango git y pasa al almacen solo los
        cinco campos de identidad del registro.
    After: devuelve ``(ok, motivo, message_id)`` y cierra siempre SQLite.
    """

    if not _push_record_is_complete(record):
        return False, "registro-incompleto", None
    remote_sha = record["remoteSha"].lower()
    full_sha = record["fullSha"].lower()
    ancestor_rc, _out, _err = _git(
        target.root, "merge-base", "--is-ancestor", remote_sha, full_sha
    )
    if ancestor_rc != 0:
        return False, "rango-no-ancestro", None
    count_rc, count_out, _err = _git(
        target.root, "rev-list", "--count", f"{remote_sha}..{full_sha}"
    )
    try:
        commit_count = int(count_out.strip())
    except (TypeError, ValueError):
        commit_count = 0
    if count_rc != 0 or commit_count < 1:
        return False, "rango-ilegible", None
    try:
        expected = authority.ExpectedAuthorization.from_git_parts(
            repo=target.repository,
            remote=target.remote,
            branch=target.branch,
            sha12=full_sha[:12],
            commit_count=commit_count,
            full_sha=full_sha,
        )
    except ValueError:
        return False, "frase-no-reconstruible", None
    connection = None
    try:
        connection = authority.open_store_ro(store._resolve_store_path(None))
        decision = authority.revalidate(
            connection,
            message_id=record["messageId"],
            thread_id=record["threadId"],
            created_at=record["createdAt"],
            text_sha256=record["textSha256"],
            anchor_message_id=record["anchorMessageId"],
            expected=expected,
        )
    except authority.InfraError as exc:
        return False, f"almacen-ilegible:{exc.cause}", None
    finally:
        if connection is not None:
            connection.close()
    if not decision.allowed:
        return False, decision.reason, None
    return True, "push-verificado", record["messageId"]


def _push_record_is_complete(record: dict[str, Any]) -> bool:
    """Valida los campos imprescindibles antes de revalidar o reconciliar.

    Before: ``record`` procede del JSONL local y puede estar escrito a mano.
    During: exige texto no vacio para identidad y SHA hex de 40 caracteres.
    After: devuelve false para un registro que no puede consumir el reconciliador.
    """

    required = (
        "messageId",
        "threadId",
        "createdAt",
        "textSha256",
        "anchorMessageId",
        "remoteSha",
        "fullSha",
    )
    if any(
        not isinstance(record.get(field), str) or not record[field]
        for field in required
    ):
        return False
    return all(
        re.fullmatch(r"[0-9a-fA-F]{40}", record[field]) is not None
        for field in ("remoteSha", "fullSha")
    )


def _matching_push_records(ledger: Any, target: _PushVerificationTarget) -> list[dict]:
    """Lee y filtra registros del ref, SHA y repositorio del objetivo.

    Before: ``target`` identifica una ref y un SHA exactos.
    During: delega la lectura fail-closed al ledger y filtra el repo derivado.
    After: devuelve las filas coincidentes en orden de aparicion.
    """

    records = ledger.attempts_for(f"refs/heads/{target.branch}", target.sha)
    return [record for record in records if record.get("repo") == target.repository]


def _first_valid_consumed(
    records: list[dict], target: _PushVerificationTarget, authority: Any, store: Any
) -> tuple[str | None, list[str]]:
    """Encuentra el primer CONSUMIDO que revalida en orden del ledger.

    Before: ``records`` ya esta filtrado por el objetivo.
    During: revalida todos los CONSUMIDO hasta hallar el primero autorizado.
    After: devuelve su messageId o los motivos de los consumidos rechazados.
    """

    reasons: list[str] = []
    for record in records:
        if record.get("state") != "CONSUMIDO":
            continue
        valid, reason, message_id = _revalidate_push_record(
            target, record, authority, store
        )
        if valid:
            return message_id, reasons
        reasons.append(reason)
    return None, reasons


def _push_pending_template(
    context: PhaseContext, target: _PushVerificationTarget
) -> str:
    """Genera las lineas copiables para obtener y ejecutar el push.

    Before: P no puede dar verde porque el remoto aun no es el HEAD.
    During: rellena raices, SHA, remoto y rama, dejando tres huecos literales.
    After: devuelve la plantilla de frase, con `--cierre` en la linea 1,
        push y sus opciones de entorno.
    """

    script = context.motor_root / "scripts" / "flight" / "verify_user_authorization.py"
    command = f'"{sys.executable}" "{script}"'
    common = (
        f'--project-root "{target.root}" --db "<db>" '
        f'--anchor-message-id "<anchor-message-id>" --environment-id "<environment-id>" '
        f'--remote "{target.remote}" --branch "{target.branch}"'
    )
    return "\n".join(
        (
            f'1) {command} {common} --print-phrase --cierre "{context.state_path}"',
            "tras la frase del usuario",
            f"2) {command} {common} --tested-commit-sha {target.sha}",
        )
    )


def _evaluate_push_target(
    context: PhaseContext,
    target: _PushVerificationTarget,
    authority: Any,
    store: Any,
) -> tuple[dict[str, Any], bool]:
    """Evalua ledger, remoto y revalidacion de un objetivo P.

    Before: remoto, URL y SHA del objetivo ya son legibles.
    During: empareja registros, reconcilia solo con remoto igual a HEAD y
        vuelve a leer antes de aceptar un CONSUMIDO.
    After: devuelve la entrada y si debe adjuntar plantilla de comandos.
    """

    ledger = authority.PushAuthorityLedger.default(target.root)
    records = _matching_push_records(ledger, target)
    if target.observed != target.sha:
        conflicts = [
            record for record in records if record.get("state") == "P_CONFLICTO"
        ]
        if conflicts:
            return (
                _push_entry(
                    target.repo,
                    "FAIL",
                    "push-conflicto",
                    target.sha,
                    target.observed,
                    f"remoto={target.observed}",
                ),
                False,
            )
        return (
            _push_entry(
                target.repo,
                "NO_VERIFICABLE",
                "push-pendiente",
                target.sha,
                target.observed,
                f"remoto={target.observed}",
            ),
            True,
        )
    message_id, reasons = _first_valid_consumed(records, target, authority, store)
    if message_id is not None:
        return _green_push_entry(target, message_id), False
    for record in records:
        if record.get("state") != "INTENTO" or not _push_record_is_complete(record):
            continue
        reconcile_push(
            record,
            target.observed,
            ledger=ledger,
            motor_root=context.motor_root,
        )
        records = _matching_push_records(ledger, target)
        message_id, reasons = _first_valid_consumed(records, target, authority, store)
        if message_id is not None:
            return _green_push_entry(target, message_id), False
    if any(record.get("state") == "CONSUMIDO" for record in records):
        detail = ",".join(reasons) or "sin-motivo"
        return (
            _push_entry(
                target.repo,
                "NO_VERIFICABLE",
                "push-autorizacion-no-verificada",
                target.sha,
                target.observed,
                detail,
            ),
            False,
        )
    return (
        _push_entry(
            target.repo,
            "NO_VERIFICABLE",
            "push-sin-registro",
            target.sha,
            target.observed,
        ),
        False,
    )


def _resume_command(context: PhaseContext) -> str:
    """Forma el comando final de reanudacion.

    Before: ``context`` contiene las mismas raices del cierre bloqueado.
    During: ordena ``--cierre-vuelo`` antes del subcomando ``resume``.
    After: devuelve un comando autocontenido para continuar el vuelo.
    """

    script = context.motor_root / "scripts" / "flight" / "close_pipeline.py"
    return (
        f'"{sys.executable}" "{script}" --project-root "{context.project_root}" '
        f'--motor-root "{context.motor_root}" --pipeline "{context.pipeline_id}" '
        "--cierre-vuelo resume"
    )


def _run_push_verification(  # noqa: C901
    context: PhaseContext, state: dict[str, Any]
) -> dict[str, Any]:
    """Comprueba P para motor y destino sin ejecutar ningun push.

    Before: ``context`` apunta a las mismas raices y estado que el cierre.
    During: carga autoridad, evalua ambos objetivos y, si hay algun push
        pendiente, comprueba la hoja de memoria antes de formar plantillas.
    After: devuelve P GREEN solo cuando ambos repos son GREEN; sin hoja valida
        escribe `hoja-memoria:` y la ruta en vez de plantillas, conservando el
        mismo veredicto, reason y una linea de resume al final.
    """

    entries: dict[str, dict[str, Any]] = {}
    pending: list[_PushVerificationTarget] = []
    pending_output = None
    try:
        authority, store = _load_push_authority(context.motor_root)
    except ImportError:
        for repo in REPOS:
            entries[repo] = _push_entry(
                repo,
                "NO_VERIFICABLE",
                "push-verificador-ausente",
                state.get("sha_by_repo", {}).get(repo),
                None,
            )
    else:
        for repo, root in context.repo_roots.items():
            target, reason, detail = _push_target(repo, root, state, authority)
            if target is None:
                entries[repo] = _push_entry(
                    repo,
                    "NO_VERIFICABLE",
                    reason,
                    state.get("sha_by_repo", {}).get(repo),
                    None,
                    detail,
                )
                continue
            try:
                entries[repo], wants_template = _evaluate_push_target(
                    context, target, authority, store
                )
            except authority.InfraError as exc:
                entries[repo] = _push_entry(
                    repo,
                    "NO_VERIFICABLE",
                    "push-ledger-ilegible",
                    target.sha,
                    target.observed,
                    exc.cause,
                )
                wants_template = False
            if wants_template:
                pending.append(target)
        if pending:
            checker = getattr(authority, "check_memory_sheet", None)
            if not callable(checker):
                memory = None
                memory_reason = "memory-sheet-check-missing"
                memory_path = context.state_path.parent / "HOJA_MEMORIA.md"
            else:
                memory = checker(context.state_path, context.pipeline_id)
                memory_reason = memory.reason
                memory_path = memory.path
            if memory is None or not memory.ok:
                pending_output = (
                    f"hoja-memoria: {memory_reason}\nhoja esperada: {memory_path}"
                )
            else:
                pending_output = "\n".join(
                    _push_pending_template(context, target) for target in pending
                )
    green = all(_is_green(entry) for entry in entries.values())
    first_non_green = next(
        (entry for entry in entries.values() if not _is_green(entry)), None
    )
    aggregate_verdict = (
        "GREEN"
        if green
        else "FAIL"
        if any(entry.get("verdict") == "FAIL" for entry in entries.values())
        else "NO_VERIFICABLE"
    )
    output = "\n".join(entry["output"] for entry in entries.values())
    if pending_output:
        output = "\n".join(part for part in (output, pending_output) if part)
    if not green:
        output = "\n".join(
            part for part in (output, f"resume: {_resume_command(context)}") if part
        )
    return {
        "verdict": aggregate_verdict,
        "rc": 0 if green else 1,
        "repos": entries,
        "output": output,
        "reason": "push-verificado" if green else first_non_green["reason"],
    }


def _close_linked_obligations(
    record: Path, rows: list[dict[str, Any]], project_root: Path
) -> tuple[list[dict[str, Any]], list[str]]:
    """Before: ``rows`` son las filas ya leidas de ``record``.
    During: cierra las marcadas cuyo ticket consta completado y revisa las abiertas.
    After: devuelve las filas vigentes y los avisos; nunca bloquea el cierre.
    """
    notices: list[str] = []
    is_open = [
        row for row in rows if od.normalized_state(row) in {"PENDIENTE", "EN_CURSO"}
    ]
    if any(row.get("cierra_con_ticket") for row in is_open):
        try:
            path = Path(__file__).resolve().with_name("registrar_od.py")
            spec = importlib.util.spec_from_file_location("_close_registrar_od", path)
            if spec is None or spec.loader is None:
                raise ImportError("no se pudo cargar registrar_od.py")
            registrar_od = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(registrar_od)
            closed = registrar_od.close_resolved(record, project_root)
            notices += [
                f"AVISO OB: {item} HECHA, su ticket se completo" for item in closed
            ]
            rows = od.read_rows(record)
        except (ImportError, OSError, ValueError) as exc:
            notices.append(f"AVISO OB: no se cerro ninguna obligacion enlazada: {exc}")
    unread = False
    states: dict[str, str | None] = {}
    for row in rows:
        ticket = str(row.get("backlog_ref") or "")
        if not ticket or od.normalized_state(row) not in {"PENDIENTE", "EN_CURSO"}:
            continue
        if ticket not in states:
            states[ticket] = od.ticket_state(ticket, project_root)
        status = states[ticket]
        unread = unread or status is None
        if status not in {None, "vivo"}:
            notices.append(
                f"AVISO OB: {row.get('id', '<sin-id>')} sigue abierta y {ticket} esta "
                f"{status}: cierrala con registrar_od.py set-state o enlazala con link-ticket"
            )
    if unread:
        notices.append(
            "AVISO OB: backlog.md o su archivo ilegible; enlaces no comprobados"
        )
    return rows, notices


def _run_obligations_barrier(  # noqa: C901 - gate legacy + opt-in explicito
    context: PhaseContext, state: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Before: context contiene las raices del cierre.
    During: resuelve el registro unico, valida esquema y mide condiciones compartidas.
    After: devuelve GREEN, FAIL o NO_VERIFICABLE con rc coherente; solo una entrada
        esquema:2 invalida produce FAIL.
    """
    import re

    try:
        record = od.resolve_registro(context.project_root)
        rows = od.read_rows(record)
    except (od.ODResolveError, od.ODReadError):
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 1,
            "output": "OB NO MEDIDO: registro ausente, duplicado o ilegible",
            "reason": "NO_MEDIDO",
        }
    rows, notices = _close_linked_obligations(record, rows, context.project_root)
    for notice in notices:
        print(notice, file=sys.stderr)
    cierre_vuelo = state is not None and state.get("cierre_vuelo")
    if cierre_vuelo:
        proposed_states = {"PENDIENTE", "EN_CURSO"}
        print(
            "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |"
        )
        print("|---|---|---|---|---|---|---|---|")
        for row in rows:
            if od.normalized_state(row) not in proposed_states:
                continue
            print(
                "| "
                + " | ".join(
                    (
                        "Media",
                        str(row.get("backlog_ref") or row.get("id", "<sin-id>")),
                        str(row.get("que", "-")),
                        "obligaciones-diferidas",
                        "pending",
                        str(row.get("condicion_disparo") or "-"),
                        str(row.get("origen") or "-"),
                        "-",
                    )
                )
                + " |"
            )
    findings = od.validate_rows(rows)
    if any(item["new"] and item["level"] == "error" for item in findings):
        identifiers = ", ".join(
            str(item["id"]) for item in findings if item["level"] == "error"
        )
        return {
            "verdict": "FAIL",
            "rc": 1,
            "output": f"OB FAIL: esquema invalido ({identifiers})",
        }
    if cierre_vuelo:
        # RESUELTA es el estado legacy cerrado; exigir backlog_ref allí produciría
        # falsos FAIL sobre obligaciones ya resueltas.
        for row in rows:
            identifier = str(row.get("id", "<sin-id>"))
            normalized = od.normalized_state(row)
            if normalized == "DESCARTADA" and not str(row.get("motivo", "")).strip():
                return {
                    "verdict": "FAIL",
                    "rc": 1,
                    "output": f"OB CIERRE FAIL: {identifier} DESCARTADA sin motivo",
                }
            if normalized in {"PENDIENTE", "EN_CURSO"}:
                reference = str(row.get("backlog_ref", "")).strip()
                if not re.fullmatch(
                    r"[A-Z][A-Za-z0-9]*(?:-[0-9]{4})?-[0-9]+[a-z]{0,2}",
                    reference,
                ):
                    return {
                        "verdict": "FAIL",
                        "rc": 1,
                        "output": f"OB CIERRE FAIL: {identifier} backlog_ref ausente o invalido",
                    }
    done, unmeasured = od.measure_conditions(
        rows, context.project_root, context.motor_root, context.repo_roots
    )
    for row in rows:
        identifier = str(row.get("id", "<sin-id>"))
        if (
            identifier not in unmeasured
            or od.normalized_state(row) != "PENDIENTE"
            or row.get("aplazada_a")
        ):
            continue
        condition = row.get("condicion_medible")
        if not isinstance(condition, str):
            continue
        if condition == "usuario" or (
            isinstance(condition, str) and condition.startswith("fecha:")
        ):
            continue
        return {
            "verdict": "NO_VERIFICABLE",
            "rc": 1,
            "output": f"OB NO MEDIDO: {identifier} ({condition})",
            "reason": "NO_MEDIDO",
        }
    failures = [
        str(row.get("id", "<sin-id>"))
        for row in rows
        if str(row.get("id", "<sin-id>")) in done
    ]
    if failures:
        return {"verdict": "FAIL", "rc": 1, "output": "OB FAIL: " + ", ".join(failures)}
    return {
        "verdict": "GREEN",
        "rc": 0,
        "output": "\n".join(["OB GREEN: sin obligaciones incumplidas", *notices]),
    }


def _is_green(result: dict[str, Any]) -> bool:
    """Before: a normalized or nested phase result is available.
    During: require explicit GREEN and rc zero, recursively for repo results.
    After: return the sole green predicate used by the state machine.
    """

    if result.get("verdict") != "GREEN" or result.get("rc") != 0:
        return False
    repos = result.get("repos")
    return not repos or all(_is_green(item) for item in repos.values())


def _is_satisfied(result: dict[str, Any], phase: str) -> bool:
    """Accept GREEN generally and DECLARADO only for validated K/L2 state."""

    if _is_green(result):
        return True
    return (
        phase in {"K", "L2"}
        and result.get("verdict") == "DECLARADO"
        and result.get("rc") == 0
        and isinstance(result.get("declaration"), dict)
    )


def _save_output(
    state: dict[str, Any], state_path: Path, phase: str, result: dict[str, Any]
) -> None:
    """Before: a phase result contains complete output and the state budget.
    During: write the full output before advancing and hash the evidence.
    After: budget saturation is an explicit phase failure, never truncation.
    """

    output = result.get("output", "")
    if not output:
        return
    output_path = (
        state_path.parent / f"{phase.lower()}_{len(state['evidence']) + 1}.log"
    )
    remaining = int(state["write_budget_bytes"]) - int(state["write_budget_used"])
    written = _write_full_output(output_path, output, remaining=remaining)
    state["write_budget_used"] += written
    state["evidence"][phase] = {
        "path": str(output_path),
        "sha256": _sha256_bytes(output.encode("utf-8")),
        "bytes": written,
    }


def _parse_k_cuts(output: str) -> dict[str, str] | None:
    """Parse a complete, internally consistent K guard cut from stdout.

    Before: K output may contain exactly one ``HEAD_AT_RETRO`` and one
            ``K_CUT`` line for both repositories.
    During: accept the pair only when every SHA is a valid SHA40 and the two
            lines agree repository by repository.
    After: return the two repository values, or ``None`` without side effects.
    """

    pattern = r"^(HEAD_AT_RETRO|K_CUT) motor=([0-9a-f]{40}) destino=([0-9a-f]{40})$"
    parsed: dict[str, tuple[str, str]] = {}
    for line in output.splitlines():
        match = re.fullmatch(pattern, line)
        if match is not None:
            parsed[match.group(1)] = (match.group(2), match.group(3))
    if set(parsed) != {"HEAD_AT_RETRO", "K_CUT"}:
        return None
    if parsed["HEAD_AT_RETRO"] != parsed["K_CUT"]:
        return None
    return {
        "motor": parsed["HEAD_AT_RETRO"][0],
        "destino": parsed["HEAD_AT_RETRO"][1],
    }


def _apply_result(  # noqa: C901 - K cut projection is an additive branch
    state: dict[str, Any], state_path: Path, phase: str, result: dict[str, Any]
) -> dict[str, Any]:
    """Before: a raw phase result is returned by a runner.
    During: normalize, persist complete output and place it in state.
    After: return the normalized result used for the pass/fail decision.
    """

    normalized = _normalize_result(result)
    if phase == "S":
        normalized.setdefault("tested_sha", state.get("sha_by_repo", {}).get("motor"))
    try:
        _save_output(state, state_path, phase, normalized)
    except BudgetExceededError as exc:
        budget_result = {
            "verdict": "FAIL",
            "rc": 1,
            "output": str(exc),
            "reason": "write-budget-exceeded",
        }
        for key in ("started_at", "finished_at"):
            if key in normalized:
                budget_result[key] = normalized[key]
        normalized = _normalize_result(budget_result)
    if phase == "K" and normalized["verdict"] == "GREEN":
        cuts = _parse_k_cuts(normalized.get("output", ""))
        if cuts is not None:
            for repo in REPOS:
                head_at_retro = state.setdefault("head_at_retro", {}).get(repo)
                k_cut = state.setdefault("k_cut", {}).get(repo)
                if head_at_retro is None:
                    state["head_at_retro"][repo] = cuts[repo]
                if k_cut is None:
                    state["k_cut"][repo] = cuts[repo]
    if "repos" in normalized:
        phase_state = {
            key: value for key, value in normalized.items() if key != "repos"
        }
        for repo, item in normalized["repos"].items():
            repo_result = _normalize_result(item)
            sha = state.get("sha_by_repo", {}).get(repo)
            if sha:
                repo_result.setdefault("sha", sha)
                state[f"{phase.lower()}.{repo}.{sha}"] = repo_result
            phase_state[repo] = repo_result
        state.setdefault("phases", {})[phase] = phase_state
    else:
        _record_phase(state, phase, normalized)
    return normalized


def _make_context(
    project_root: Path, motor_root: Path, pipeline_id: str, state_path: Path
) -> PhaseContext:
    """Before: roots and pipeline identity are known.
    During: create the immutable phase context.
    After: return a context with motor and destination roots.
    """

    return PhaseContext(
        project_root=project_root,
        motor_root=motor_root,
        pipeline_id=pipeline_id,
        state_path=state_path,
        repo_roots={"motor": motor_root, "destino": project_root},
    )


def _execute_plan(
    state: dict[str, Any],
    context: PhaseContext,
    plan: list[str],
    phase_runner: Callable[[str, PhaseContext, dict[str, Any]], dict[str, Any]] | None,
) -> PipelineResult:
    """Before: state and a concrete phase plan are durable.
    During: execute each phase, save its result before advancing, and stop on
        any non-green result with a K-delta where the design requires one.
    After: return a result whose state can be resumed without discarding valid work.
    """

    for phase in plan:
        state["current_phase"] = phase
        _write_state(context.state_path, state)
        started_at = _utc_now()
        runner_result = (
            phase_runner(phase, context, state)
            if phase_runner is not None
            else _default_phase(phase, context, state)
        )
        finished_at = _utc_now()
        runner_result = dict(runner_result)
        runner_result["started_at"] = started_at
        runner_result["finished_at"] = finished_at
        result = _apply_result(state, context.state_path, phase, runner_result)
        if phase == "K":
            try:
                indexer_report = read_indexer_registry()
                indexer_label = indexer_report["label"]
            except Exception:
                indexer_label = "CIEGO"
            state.setdefault("diagnostico", {})["indexador"] = indexer_label
        _write_state(context.state_path, state)
        if not _is_satisfied(result, phase):
            _block_failed_phase(state, context, phase, result)
            rc = (
                SUITE_RUNNING_RC
                if phase == "S" and result.get("reason") == "suite-en-curso"
                else 1
            )
            return PipelineResult(rc, context.state_path, state)
    missing = [phase for phase in PHASE_ORDER if not _phase_green(state, phase)]
    if missing:
        state["status"] = "BLOCKED"
        state["current_phase"] = missing[0]
        _write_state(context.state_path, state)
        return PipelineResult(1, context.state_path, state)
    moved_after_push = _head_moved_after_push(state, context)
    if moved_after_push:
        state["status"] = "BLOCKED"
        state["current_phase"] = "P"
        state["blocked_reason"] = "head-moved-after-P: " + ", ".join(moved_after_push)
        _write_state(context.state_path, state)
        return PipelineResult(1, context.state_path, state)
    state.pop("blocked_reason", None)
    state["status"] = "CERRADO"
    state["current_phase"] = "CERRADO"
    _finalize_declared_receipts(state, context)
    _write_state(context.state_path, state)
    return PipelineResult(0, context.state_path, state)


def _phase_green(state: dict[str, Any], phase: str) -> bool:
    """Before: state contains a phase section.
    During: evaluate its aggregate or all per-repo results.
    After: return false for absent or non-explicit results.
    """

    result = state.get("phases", {}).get(phase)
    if not isinstance(result, dict):
        return False
    if phase in {"PS", "PP"} and not all(
        isinstance(result.get(repo), dict) and _is_green(result[repo]) for repo in REPOS
    ):
        return False
    if phase == "P" and not _push_phase_matches_state(result, state):
        return False
    if "verdict" in result:
        if phase in {"K", "L2"} and result.get("verdict") == "DECLARADO":
            declaration = result.get("declaration")
            target_sha = state.get("sha_by_repo", {}).get("motor")
            project_root = state.get("project_root")
            pipeline_id = state.get("pipeline_id")
            if (
                not isinstance(declaration, dict)
                or not isinstance(target_sha, str)
                or not isinstance(project_root, str)
                or not isinstance(pipeline_id, str)
            ):
                return False
            module = _load_declared_phase()
            if module is None:
                return False
            current = module.load_and_validate(
                project_root,
                pipeline_id,
                phase,
                target_sha,
                artifact_path=declaration.get("artifact_path"),
            )
            if not current.ok:
                return False
            expected = current.metadata or {}
            if any(
                declaration.get(field) != expected.get(field)
                for field in (
                    "artifact_path",
                    "sha256",
                    "user_message_id",
                    "expires_at",
                )
            ):
                return False
        return _is_satisfied(result, phase)
    return bool(result) and all(_is_green(item) for item in result.values())


def run_pipeline(
    *,
    project_root: str | Path,
    motor_root: str | Path,
    pipeline_id: str,
    phase_runner: Callable[[str, PhaseContext, dict[str, Any]], dict[str, Any]]
    | None = None,
    cierre_vuelo: bool = False,
    lanzar_suite: str | Path | None = None,
) -> PipelineResult:
    """Before: no state exists or the caller intentionally starts a pipeline.
    During: initialize state and execute the fixed K/L1/PS/S/PP/P/OB/L2 plan.
    After: return a durable closed or blocked result.
    """

    project = Path(project_root).resolve()
    motor = Path(motor_root).resolve()
    directory = _state_dir(project, pipeline_id)
    state_path = directory / "state.json"
    state = _new_state(project, motor, pipeline_id, state_path)
    state["cierre_vuelo"] = bool(cierre_vuelo)
    directory.mkdir(parents=True, exist_ok=True)
    _write_state(state_path, state)
    context = _with_ops_dir(
        _make_context(project, motor, pipeline_id, state_path), lanzar_suite
    )
    return _execute_plan(state, context, list(PHASE_ORDER), phase_runner)


def _changed_repos(state: dict[str, Any], context: PhaseContext) -> set[str]:
    """Before: a prior state and current repositories are available.
    During: compare each recorded HEAD with the live HEAD.
    After: return the repos whose tested invariant is stale.
    """

    changed = set()
    for repo, root in context.repo_roots.items():
        current = _head(root)
        if current and current != state.get("sha_by_repo", {}).get(repo):
            changed.add(repo)
    return changed


def _changed_remotes(state: dict[str, Any], context: PhaseContext) -> set[str]:
    """Before: state contains the remote SHA observed at pipeline start.
    During: compare each configured origin/main ref with that observation.
    After: return repo names whose remote advanced and must be fail-closed.
    """

    remote = str(state.get("remote", "origin"))
    branch = str(state.get("branch", "main"))
    changed = set()
    for repo, root in context.repo_roots.items():
        previous = state.get("remote_sha_by_repo", {}).get(repo)
        current = _remote_sha(root, remote, branch)
        if previous and current and current != previous:
            changed.add(repo)
    return changed


def _absorb_own_pushes(state: dict[str, Any], context: PhaseContext) -> None:
    """Absorbe solo remotos movidos por un push propio ya consumido.

    Before: el estado conserva una linea base remota y los dos HEAD esperados.
    During: observa HEAD/remoto y consulta el ledger unicamente cuando la
        linea base difiere; nunca revalida ni ejecuta un push.
    After: actualiza ``remote_sha_by_repo`` solo para registros CONSUMIDO que
        casan con repo, ref y SHA.
    """

    candidates: list[tuple[str, Path, str, str, str]] = []
    remote = str(state.get("remote", "origin"))
    branch = str(state.get("branch", "main"))
    baselines = state.get("remote_sha_by_repo", {})
    expected_shas = state.get("sha_by_repo", {})
    for repo, root in context.repo_roots.items():
        expected = expected_shas.get(repo)
        baseline = baselines.get(repo) if isinstance(baselines, dict) else None
        head = _head(root)
        observed = _remote_sha(root, remote, branch)
        if (
            not isinstance(expected, str)
            or head != expected
            or observed != expected
            or baseline == observed
        ):
            continue
        candidates.append((repo, root, expected, remote, branch))
    if not candidates:
        return
    try:
        authority, _store = _load_push_authority(context.motor_root)
    except ImportError:
        return
    for repo, root, sha, remote, branch in candidates:
        repository = _push_repository(root, remote, authority)
        if repository is None:
            continue
        try:
            ledger = authority.PushAuthorityLedger.default(root)
            records = ledger.attempts_for(f"refs/heads/{branch}", sha)
        except authority.InfraError:
            continue
        if any(
            record.get("repo") == repository and record.get("state") == "CONSUMIDO"
            for record in records
        ):
            state.setdefault("remote_sha_by_repo", {})[repo] = sha


def _union_missing_phases(state: dict[str, Any], plan: list[str]) -> list[str]:
    """Before: a rollback plan and the durable phase state are available.
    During: add every currently non-green phase and order the union by the fixed
        phase order.
    After: return a deterministic plan that cannot skip an unverified phase.
    """

    selected = set(plan)
    return [
        phase
        for phase in PHASE_ORDER
        if phase in selected or not _phase_green(state, phase)
    ]


def _resume_plan(state: dict[str, Any], changed: set[str]) -> list[str]:
    """Before: state may be interrupted or stale.
    During: derive the smallest fail-closed plan permitted by v3 rollbacks.
    After: return a deterministic ordered recovery plan.
    """

    if {"remote_motor", "remote_destino", "motor", "destino"} & changed:
        state["rollback_count"] += 1
        plan = ["PS", "S", "PP", "P", "OB", "L2"]
    else:
        current = state.get("current_phase")
        if current in {"PS_PENDIENTE", "PS"}:
            plan = ["PS", "S", "PP", "P", "OB", "L2"]
        elif current == "CERRADO":
            plan = []
        elif current in PHASE_ORDER:
            index = PHASE_ORDER.index(current)
            plan = list(PHASE_ORDER[index:])
        else:
            plan = ["PS"]
    return _union_missing_phases(state, plan)


def resume_pipeline(  # noqa: C901
    *,
    project_root: str | Path,
    motor_root: str | Path,
    pipeline_id: str,
    phase_runner: Callable[[str, PhaseContext, dict[str, Any]], dict[str, Any]]
    | None = None,
    cierre_vuelo: bool = False,
    lanzar_suite: str | Path | None = None,
) -> PipelineResult:
    """Before: a prior state.json exists and may contain valid phase results.
    During: revalidate HEAD invariants, derive the v3 rollback plan, and resume.
    After: return a durable result without repeating valid K/L1 work.
    """

    project = Path(project_root).resolve()
    motor = Path(motor_root).resolve()
    state_path = _state_dir(project, pipeline_id) / "state.json"
    if not state_path.exists():
        raise ClosePipelineError(f"RESUME_NOT_FOUND: {pipeline_id}")
    state = _read_json(state_path)
    context = _with_ops_dir(
        _make_context(project, motor, pipeline_id, state_path), lanzar_suite
    )
    live = _read_suite_run(context)
    if live is not None and live.rc == 0:
        return _suite_running_result(state, context, live)
    state.pop("blocked_reason", None)
    state["cierre_vuelo"] = bool(cierre_vuelo)
    cerrado = (
        state.get("status") == "CERRADO" and state.get("current_phase") == "CERRADO"
    )
    changed_repos = _changed_repos(state, context)
    _absorb_own_pushes(state, context)
    changed_remotes = _changed_remotes(state, context)
    for repo in changed_repos:
        current_sha = _head(context.repo_roots[repo])
        if current_sha:
            state["sha_by_repo"][repo] = current_sha
    for repo in changed_remotes:
        current_remote_sha = _remote_sha(
            context.repo_roots[repo], state["remote"], state["branch"]
        )
        if current_remote_sha:
            state["remote_sha_by_repo"][repo] = current_remote_sha
    state["reexecuted_repos"] = {}
    changed = set(changed_repos)
    changed |= {f"remote_{repo}" for repo in changed_remotes}
    invalidated_repos = set()
    if "motor" in changed_repos:
        invalidated_repos.update(REPOS)
    if "destino" in changed_repos:
        invalidated_repos.add("destino")
    invalidated_repos.update(changed_remotes)
    if _suite_needs_presuite(state, context, live):
        changed.add("motor")
        invalidated_repos.update(REPOS)
    state["invalidated_repos"] = sorted(invalidated_repos)
    if not cerrado or changed_repos or changed_remotes:
        state.setdefault("phases", {}).pop("P", None)
        state.setdefault("phases", {}).pop("OB", None)
    plan = _resume_plan(state, changed)
    state["resume_plan"] = list(plan)
    _write_state(state_path, state)
    if not plan:
        return PipelineResult(0, state_path, state)
    return _execute_plan(state, context, plan, phase_runner)


def status_pipeline(project_root: str | Path, pipeline_id: str) -> PipelineResult:
    """Before: an operator requests one pipeline status.
    During: read only the destination-owned state document.
    After: return it or raise a named status-not-found error.
    """

    path = _state_dir(Path(project_root).resolve(), pipeline_id) / "state.json"
    if not path.exists():
        raise ClosePipelineError(f"STATUS_NOT_FOUND: {pipeline_id}")
    state = _read_json(path)
    return PipelineResult(0, path, state)


def _memory_sheet_warning(result: PipelineResult, args: Any) -> str | None:
    """Construye el aviso temprano si P no esta verde y la hoja no vale.

    Before: `result` procede de `run` o `resume` y conserva su state path.
    During: carga el autorizador diferido y valida la hoja sin cambiar el rc;
        el aviso se presenta antes del detalle BLOCKED.
    After: devuelve una linea de aviso o None cuando P esta verde o el cierre
        termino correctamente.
    """
    if result.rc == 0:
        return None
    phases = result.state.get("phases")
    phase_p = phases.get("P") if isinstance(phases, dict) else None
    if isinstance(phase_p, dict) and _is_green(phase_p):
        return None
    expected_path = result.state_path.parent / "HOJA_MEMORIA.md"
    try:
        authority, _store = _load_push_authority(Path(args.motor_root).resolve())
    except ImportError:
        reason = "memory-sheet-check-missing"
        path = expected_path
    else:
        checker = getattr(authority, "check_memory_sheet", None)
        if not callable(checker):
            reason = "memory-sheet-check-missing"
            path = expected_path
        else:
            checked = checker(result.state_path, args.pipeline_id)
            if checked.ok:
                return None
            reason = checked.reason
            path = checked.path
    return f"AVISO hoja-memoria: {reason} ({path})"


def propose_rotation(base: str | Path, *, now: float | None = None) -> dict[str, Any]:
    """Before: ``base`` contains destination-owned pipeline directories.
    During: calculate count, byte and TTL excess without deleting anything.
    After: return a deterministic proposal list suitable for L2 approval.
    """

    root = Path(base)
    now_value = time.time() if now is None else now
    candidates = []
    if root.is_dir():
        for directory in root.iterdir():
            state_path = directory / "state.json"
            if not directory.is_dir() or not state_path.exists():
                continue
            try:
                state = _read_json(state_path)
            except ClosePipelineError:
                continue
            if state.get("status") != "CERRADO":
                continue
            files = [path for path in directory.rglob("*") if path.is_file()]
            size = sum(path.stat().st_size for path in files)
            mtime = directory.stat().st_mtime
            candidates.append((mtime, directory, size))
    candidates.sort(key=lambda item: item[0], reverse=True)
    proposed: list[str] = []
    total = sum(item[2] for item in candidates)
    for index, (mtime, directory, size) in enumerate(candidates):
        too_many = index >= ROTATION_KEEP_COUNT
        too_old = now_value - mtime > ROTATION_TTL_SECONDS
        too_large = total > ROTATION_MAX_BYTES
        if too_many or too_old or too_large:
            proposed.append(str(directory))
            total -= size
    return {
        "keep_count": ROTATION_KEEP_COUNT,
        "max_bytes": ROTATION_MAX_BYTES,
        "ttl_seconds": ROTATION_TTL_SECONDS,
        "proposed": proposed,
        "deleted": [],
    }


def _parser() -> argparse.ArgumentParser:
    """Before: the CLI must expose the canonical close subcommands.
    During: build an argparse parser with close and detached-suite arguments.
    After: return a parser reusable by tests and main.
    """

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--motor-root", type=Path, default=Path.cwd())
    parser.add_argument("--pipeline", dest="pipeline_id", required=True)
    parser.add_argument("--cierre-vuelo", action="store_true")
    parser.add_argument("--lanzar-suite", type=Path, metavar="DIR_VUELO")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run")
    commands.add_parser("resume")
    commands.add_parser("status")
    suite_entry = commands.add_parser("s-entrada")
    suite_entry.add_argument("--sha", required=True)
    suite_entry.add_argument("--intento", type=int, required=True)
    return parser


def _preflight_run(motor: Path) -> None:
    """Validate the delivery motor before creating a run pipeline.

    Before: ``motor`` is the resolved checkout supplied to the ``run`` command.
    During: read its HEAD and reuse the sibling presuite's PS0a and Manager
        role gate without copying either rule into this module.
    After: return only when both preflight observations are green; otherwise
        raise a named error before any pipeline state is created.
    """
    head = _head(motor)
    if head is None:
        raise ClosePipelineError("PREFLIGHT: motor-head-unreadable")
    path = Path(__file__).with_name("check_" + "presuite.py")
    spec = importlib.util.spec_from_file_location(
        "close_pipeline_preflight_presuite", path
    )
    if spec is None or spec.loader is None:
        raise ClosePipelineError(f"PREFLIGHT: presuite-unreadable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    rc, reason, _ = module._ps0a_observation(
        "motor", motor, head, {"delivery_tree": {"motor": str(motor)}}
    )
    if rc != 0:
        raise ClosePipelineError(f"PREFLIGHT: {reason}")
    rc, reason = module._ps0b_role_gate(motor, motor, "motor", None)
    if rc != 0:
        raise ClosePipelineError(f"PREFLIGHT: {reason}")


def _suite_running_lines(
    command: str, result: PipelineResult, context: PhaseContext
) -> list[str]:
    """Before: a close result marks a detached suite as running.
    During: render its identity, stale-HEAD warning, watch command, and resume command.
    After: return robust operator lines even when state fields are absent.
    """

    state = result.state if isinstance(result.state, dict) else {}
    run = state.get("s_run") if isinstance(state.get("s_run"), dict) else {}
    lines = [
        f"{command.upper()} S_RUNNING: la suite esta en curso (run_id={run.get('run_id')}, intento={run.get('intento')}, sha={run.get('sha')})"
    ]
    head = _head(context.motor_root)
    if isinstance(run.get("sha"), str) and head and run["sha"] != head:
        lines.append(
            f"AVISO: la suite en curso es de {run['sha']}, no del HEAD actual {head}"
        )
    base = _suite_base(context)
    lines.append(
        f'VIGILAR: "{sys.executable}" "{context.motor_root / "scripts" / "flight" / "launch_suite_detached.py"}" watch --out-base "{base}"'
    )
    lines.append(
        f"REANUDAR: {_suite_resume_command(context, state, launch=getattr(context, 'ops_dir', None) is not None)}"
    )
    return lines


def _dead_lock_lines(state: dict[str, Any], context: PhaseContext) -> list[str]:
    """Before: PS may have stopped because a dead suite lock blocked its gate.
    During: read PS0b evidence and render one bounded unit-test recovery command.
    After: return recovery lines only for a complete stale positive lock record.
    """

    if state.get("current_phase") != "PS":
        return []
    ops_dir = getattr(
        context,
        "ops_dir",
        None,
    )
    if ops_dir is None:
        return []
    log = context.state_path.parent / "presuite" / "motor" / "PS0b.log"
    try:
        text = log.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    if (
        re.search(
            r"^pytest-lock: rc=1 pytest-lock: stale or malformed pid=[1-9]\d*\r?$",
            text,
            re.MULTILINE,
        )
        is None
    ):
        return []
    runner = context.motor_root / ".venv" / "Scripts" / "python.exe"
    return [
        "PS se paro por el candado de una suite muerta",
        f'SOLTAR EL CANDADO: "{runner}" "{context.motor_root / "scripts" / "run_pytest_safe.py"}" --level unit -- <un fichero de test>',
        f"REANUDAR: {_suite_resume_command(context, state, launch=True)}",
    ]


def _suite_stopped_lines(result: PipelineResult, context: PhaseContext) -> list[str]:
    """Before: a close result stopped before or at S.
    During: render only suite-blocked detail and the stale-lock limits guidance.
    After: return no unrelated new output and tolerate malformed state.
    """

    state = result.state if isinstance(result.state, dict) else {}
    lines: list[str] = []
    phases = state.get("phases")
    phase = phases.get("S", {}) if isinstance(phases, dict) else {}
    if isinstance(phase, dict) and phase.get("reason") == "suite-bloqueada":
        detail = phase.get("output")
        if isinstance(detail, str) and detail:
            lines.append(detail)
    if state.get("current_phase") == "PS":
        lines.extend(_dead_lock_lines(state, context))
    return lines


def _paused_heartbeats(args: argparse.Namespace) -> list[str]:
    """Before: a flight closeout has just reached CERRADO.
    During: load the P43 module of this motor and list the paused heartbeats.
    After: return warning lines; any failure becomes one line, never an rc.
    """

    try:
        path = Path(__file__).with_name("ventana_latidos.py")
        spec = importlib.util.spec_from_file_location("close_ventana_latidos", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.tras_cierre(Path(args.project_root), args.pipeline_id)
    except Exception as exc:
        return [f"NO_MEDIDO latido-en-pausa: {type(exc).__name__}: {exc}"]


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: argv follows the documented close or suite-entry interface.
    During: dispatch detached suite entry before close preflight, or preflight
        the motor for ``run`` and dispatch one command, surface L2
        sweep warnings, and emit the hoja-memoria warning before BLOCKED
        without changing the operation rc.
    After: print JSON for status or a concise named result for other commands.
    """

    args = _parser().parse_args(argv)
    if args.command == "s-entrada":
        return _suite_entry(args)
    try:
        if args.command == "run":
            _preflight_run(Path(args.motor_root).resolve())
            result = run_pipeline(
                project_root=args.project_root,
                motor_root=args.motor_root,
                pipeline_id=args.pipeline_id,
                cierre_vuelo=args.cierre_vuelo,
                lanzar_suite=args.lanzar_suite,
            )
        elif args.command == "resume":
            result = resume_pipeline(
                project_root=args.project_root,
                motor_root=args.motor_root,
                pipeline_id=args.pipeline_id,
                cierre_vuelo=args.cierre_vuelo,
                lanzar_suite=args.lanzar_suite,
            )
        else:
            result = status_pipeline(args.project_root, args.pipeline_id)
            print(json.dumps(result.state, ensure_ascii=False, sort_keys=True))
            return result.rc
    except (ClosePipelineError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    phases = result.state.get("phases") if isinstance(result.state, dict) else None
    l2 = phases.get("L2") if isinstance(phases, dict) else None
    output = l2.get("output") if isinstance(l2, dict) else None
    if isinstance(output, str):
        for line in output.splitlines():
            if line.startswith("AVISO"):
                print(line, file=sys.stderr)
    warning = _memory_sheet_warning(result, args)
    if warning:
        print(warning, file=sys.stderr)
    context = _with_ops_dir(
        _make_context(
            Path(args.project_root).resolve(),
            Path(args.motor_root).resolve(),
            args.pipeline_id,
            result.state_path,
        ),
        args.lanzar_suite,
    )
    if result.rc == SUITE_RUNNING_RC:
        for line in _suite_running_lines(args.command, result, context):
            print(line, file=sys.stderr)
    elif result.rc == 0:
        if args.cierre_vuelo:
            for line in _paused_heartbeats(args):
                print(line, file=sys.stderr)
        print(f"{args.command.upper()} GREEN {result.state_path}")
    else:
        print(
            f"{args.command.upper()} BLOCKED {result.state.get('current_phase', 'UNKNOWN')}",
            file=sys.stderr,
        )
        if result.state.get("current_phase") == "P":
            blocked_detail = result.state.get("blocked_reason")
            if not blocked_detail:
                blocked_detail = (
                    result.state.get("phases", {}).get("P", {}).get("output", "")
                )
            if blocked_detail:
                print(blocked_detail, file=sys.stderr)
        for line in _suite_stopped_lines(result, context):
            print(line, file=sys.stderr)
    return result.rc


if __name__ == "__main__":
    raise SystemExit(main())
