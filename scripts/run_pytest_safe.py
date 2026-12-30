#!/usr/bin/env python3
"""Runner seguro para pytest en agent_system.

Objectives:
- inspeccionar el estado antes de tocar nada
- evitar ejecuciones concurrentes de pytest
- mantener los temporales fuera del proyecto (WOT-2026-020f: basetemp en tempfile)
- limpiar residuos conocidos antes y despues del run
- dejar log del ultimo run para diagnostico

By default this runner executes pytest discovery over ``tests/``.
Pass explicit pytest args (for example ``-- tests/unit``) to narrow the scope.

WP-2026-122: Uses runtime.project_root for dynamic project root resolution.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree


# Bootstrap: project root must be on sys.path before importing runtime.project_root.
_PROJECT_ROOT_BOOTSTRAP = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT_BOOTSTRAP) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT_BOOTSTRAP))

# WP-2026-122 / WP-2026-155: Centralized path resolution via runtime.project_root
from runtime.project_root import get_agent_dir, resolve_project_root  # noqa: E402

# WOT-2026-117a: gate de rol para --level all. Import estatico (no diferido
# dentro de main()) para que check_guard_wiring.py's AST walker alcance este
# call-site, igual que worktree_audit_invariant abajo.
from scripts.check_manager_role_for_suite import (  # noqa: E402
    evaluate_role_gate as _evaluate_role_gate,
)
from scripts.parallel_contract import (  # noqa: E402
    decisive_fingerprint as _decisive_fingerprint,
    noncanonical_command as _noncanonical_command,
    worker_census as _worker_census,
)

# WOT-2026-079c: reutiliza la fuente canonica de superficies vivas del guard
# para que el sello del runner comparta EL MISMO set que pre_handoff_guard.
from scripts.pre_handoff_guard import (  # noqa: E402
    LIVE_SURFACES_REL as _LIVE_SURFACES_REL,
)

# WOT-2026-201b: pytest children must not inherit another repository's Git
# identity; this helper intentionally does not alter locale or numbered config.
from scripts.prefix_resolver import (  # noqa: E402
    LINK_REL,
    _git_env_without_repo_identity,
    _read_link,
    child_test_env as _child_test_env,
)

# WOT-2026-370b: the planner is deliberately separate from this coordinator;
# this import exposes only the stable collection identity primitive here.
from scripts.suite_shard_plan import (  # noqa: E402
    CaptureError as _ShardCaptureError,
    capture as _capture_shard_collection,
    collection_hash as _shard_collection_hash,
    plan_shards as _plan_shards,
)

# WOT-2026-040t (Pieza 4): pre/post invariant over the audit window. Static
# import so check_guard_wiring's AST walker reaches this call-site.
from scripts.worktree_audit_invariant import (  # noqa: E402
    AuditInvariantViolationError as _AuditInvariantViolation,
    capture_state as _invariant_capture_state,
    verify_unchanged as _invariant_verify_unchanged,
)


_PROJECT_ROOT = resolve_project_root()
_AGENT_DIR = get_agent_dir()


def _project_root() -> Path:
    """Return the resolved project root (cached for performance)."""
    return _PROJECT_ROOT


class _LazyPath:
    def __init__(self, resolver):
        self._resolver = resolver

    def resolve(self) -> Path:
        return self._resolver()

    def __getattr__(self, name: str):
        return getattr(self.resolve(), name)

    def __truediv__(self, other):
        return self.resolve() / other

    def __fspath__(self) -> str:
        return str(self.resolve())

    def __str__(self) -> str:
        return str(self.resolve())


PROJECT_ROOT = _LazyPath(_project_root)
AGENT_DIR = _LazyPath(lambda: _AGENT_DIR)
RUNTIME_DIR = _LazyPath(lambda: AGENT_DIR.resolve() / "runtime" / "pytest-safe")
LOCK_FILE = _LazyPath(lambda: RUNTIME_DIR.resolve() / "pytest.lock")
LAST_RUN_LOG = _LazyPath(lambda: RUNTIME_DIR.resolve() / "last-run.log")
LAST_RUN_JSON = _LazyPath(lambda: RUNTIME_DIR.resolve() / "last-run.json")
TELEMETRY_DIR = _LazyPath(lambda: RUNTIME_DIR.resolve() / "telemetry")


@dataclasses.dataclass(frozen=True)
class ShardAcceptanceRegistry:
    """Validated WOT-2026-393k acceptance data.

    Before: a JSON object has been loaded from the configured registry path.
    During: the schema, all six guarantees, and the deterministic lane are
        validated before this value is created.
    After: callers can use ``parallel_files`` as the only accepted parallel
        lane; invalid or absent registries never produce this object.
    """

    path: Path
    schema_version: int
    protocol: str
    parallel_files: tuple[str, ...]
    guarantees: frozenset[str]
    mode: str | None = None
    processes: int | None = None


_FINGERPRINT_FILES = ("tests/conftest.py", "pytest.ini")
_FINGERPRINT_DISTRIBUTIONS = {
    "pytest_version": "pytest",
    "pytest_xdist_version": "pytest-xdist",
}
# WOT-2026-370r: "parallel_contract" replaces the digest of this whole file. A
# registry written before it lacks four of these keys and is rejected.
_TREE_FINGERPRINT_KEYS = (
    *_FINGERPRINT_FILES,
    "parallel_contract",
    *_FINGERPRINT_DISTRIBUTIONS,
    "python_version",
)


@dataclasses.dataclass(frozen=True)
class _ParallelIsolation:
    """Private paths and environment shared by parallel executions."""

    canonical_before: dict[str, tuple[int, int]]
    directory: Path
    sandbox_root: Path
    env_overrides: dict[str, str]


def shard_acceptance_registry_path(path: str | Path | None = None) -> Path:
    """Resolve the acceptance registry from CLI, environment, or default.

    Before: ``path`` is an optional explicit registry location.
    During: explicit path wins, then ``PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY``,
        then the absent-by-default project config path.
    After: returns an absolute path without performing I/O.
    """
    candidate = path
    if candidate is None:
        candidate = os.environ.get(SHARD_ACCEPTANCE_REGISTRY_ENV)
    if not candidate:
        candidate = Path(PROJECT_ROOT) / DEFAULT_SHARD_ACCEPTANCE_REGISTRY
    return Path(candidate).expanduser().resolve()


def _normalise_test_file(value: object) -> str | None:
    """Return a safe repository-relative test file path, or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw):
        return None
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return "/".join(parts)


def _validate_acceptance_guarantees(payload: dict) -> tuple[bool, str]:
    """Validate all six mandatory acceptance guarantees.

    Before: ``payload`` is a decoded registry object.
    During: checks each named guarantee and the required two parallel runs.
    After: returns a stable failure reason or ``(True, "ok")``.
    """
    guarantees = payload.get("guarantees")
    if not isinstance(guarantees, dict):
        return False, "falta guarantees"
    for key in SHARD_ACCEPTANCE_GUARANTEES:
        value = guarantees.get(key)
        if not isinstance(value, dict) or value.get("passed") is not True:
            return False, f"falta garantia {key}"
        if key == "parallel_pass_repeated" and value.get("runs") != 2:
            return False, "parallel_pass_repeated requiere runs=2"
    return True, "ok"


def _validate_acceptance_lane(payload: dict) -> tuple[bool, str]:
    """Validate the non-empty relative deterministic parallel lane.

    Before: ``payload`` is a decoded registry object.
    During: normalizes paths and rejects absolute, duplicate, or empty entries.
    After: returns a stable failure reason or ``(True, "ok")``.
    """
    lane = payload.get("parallel_lane")
    if not isinstance(lane, list) or not lane:
        return False, "parallel_lane vacio o ausente"
    normalised = [_normalise_test_file(item) for item in lane]
    if any(item is None for item in normalised):
        return False, "parallel_lane contiene una ruta no relativa"
    if len(set(normalised)) != len(normalised):
        return False, "parallel_lane contiene duplicados"
    return True, "ok"


_EXACT_VERSION = re.compile(r"\d+(?:\.\d+)+")


def _declared_xdist_pin(root: Path) -> tuple[str | None, str]:
    """Read the exact pytest-xdist version that ``pyproject.toml`` pins.

    Before: ``root`` is the repository whose dependencies are being accepted.
    During: look at every requirement list (project, extras, dependency groups)
        and accept only one ``==X.Y.Z``. A range is rejected even when the
        installed version satisfies it: the next sync could change it.
    After: return ``(version, "ok")`` or ``(None, reason)``.
    """
    try:
        try:  # stdlib on 3.11+; the motor supports 3.10 via the tomli dep.
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib  # type: ignore[no-redef]
        text = (Path(root) / "pyproject.toml").read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except (ImportError, OSError, ValueError):
        return None, "pyproject.toml ilegible"
    project = data.get("project", {})
    groups = [
        project.get("dependencies", []),
        *project.get("optional-dependencies", {}).values(),
        *data.get("dependency-groups", {}).values(),
    ]
    specifiers: set[str] = set()
    for requirement in (item for group in groups for item in group):
        match = re.match(r"(?i)pytest[-_.]xdist(?![\w.-])(.*)", str(requirement))
        if match:
            extras_free = re.sub(r"^\s*\[[^\]]*\]", "", match.group(1))
            specifiers.add(extras_free.split(";", 1)[0].strip())
    if not specifiers:
        return None, "pyproject.toml no declara pytest-xdist"
    pins = {
        value[2:].strip()
        for value in specifiers
        if value.startswith("==") and _EXACT_VERSION.fullmatch(value[2:].strip())
    }
    if len(specifiers) != 1 or len(pins) != 1:
        return None, (
            "pytest-xdist sin version exacta en pyproject.toml: "
            + ", ".join(sorted(value or "<sin especificador>" for value in specifiers))
        )
    return pins.pop(), "ok"


def _validate_extended_acceptance_registry(payload: dict) -> tuple[bool, str]:  # noqa: C901
    """Validate WOT-2026-069k rehearsal provenance fields."""
    if "modo" not in payload:
        return True, "ok"
    mode = payload.get("modo")
    if mode not in {"loadfile", "dos_sesiones"}:
        return False, "modo no soportado"
    processes = payload.get("procesos")
    if not isinstance(processes, int) or isinstance(processes, bool) or processes < 2:
        return False, "procesos debe ser un entero >= 2"
    serial_files = payload.get("lista_serie")
    if not isinstance(serial_files, list) or not all(
        isinstance(value, str) for value in serial_files
    ):
        return False, "lista_serie ausente o invalida"
    if mode == "loadfile" and serial_files:
        return False, "lista_serie debe estar vacia en modo loadfile"
    fingerprints = payload.get("huellas")
    if not isinstance(fingerprints, dict):
        return False, "huellas ausentes o invalidas"
    for key in (*_FINGERPRINT_FILES, "parallel_contract", "lista_serie"):
        value = fingerprints.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            return False, f"huella sha256 invalida: {key}"
    # Only the shape: the value is contrasted with pyproject.toml and with the
    # installed distribution by _validate_current_extended_fingerprints.
    for key in (*_FINGERPRINT_DISTRIBUTIONS, "python_version"):
        version = fingerprints.get(key)
        if not isinstance(version, str) or not _EXACT_VERSION.fullmatch(version):
            return False, f"huella {key} debe ser una version exacta"
    measured = payload.get("medido_en")
    if not isinstance(measured, dict) or not isinstance(measured.get("sha"), str):
        return False, "medido_en debe declarar sha"
    if not isinstance(measured.get("fecha"), str) or not measured["fecha"].strip():
        return False, "medido_en debe declarar fecha"
    trials = payload.get("ensayos")
    if not isinstance(trials, list) or len(trials) != 3:
        return False, "ensayos requiere tres cierres"
    for trial in trials:
        if not isinstance(trial, dict):
            return False, "ensayo invalido"
        if not isinstance(trial.get("id"), str) or not trial["id"].strip():
            return False, "ensayo sin id"
        route = trial.get("ruta")
        if not isinstance(route, str) or _normalise_test_file(route) is None:
            return False, "ruta de ensayo debe ser relativa"
        digest = trial.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False, "sha256 de ensayo invalido"
    return True, "ok"


def _validate_rehearsal_trials(payload: dict, registry_path: Path) -> str | None:  # noqa: C901
    """Verify three hashed serial/parallel trial artifacts."""
    if "modo" not in payload:
        return None
    try:
        from scripts.compare_suite_measurements import compare_measurements

        trial_ids: set[str] = set()
        trial_shas: set[str] = set()
        for trial in payload["ensayos"]:
            route = Path(str(trial["ruta"]))
            if route.is_absolute() or any(part == ".." for part in route.parts):
                return "ruta de ensayo insegura"
            base = registry_path.parent.resolve()
            artifact_path = (base / route).resolve()
            # Also catches drive-relative routes and links, which carry no "..".
            if base not in artifact_path.parents:
                return "ruta de ensayo insegura"
            artifact_bytes = artifact_path.read_bytes()
            if hashlib.sha256(artifact_bytes).hexdigest() != trial["sha256"]:
                return "sha256 de ensayo divergente"
            artifact = json.loads(artifact_bytes.decode("utf-8"))
            if not isinstance(artifact, dict):
                return "artefacto de ensayo no es objeto"
            if artifact.get("fugas") != []:
                return "ensayo con fugas"
            serial, parallel = artifact.get("serie"), artifact.get("paralelo")
            # A string would be loaded as a path: evidence outside the hash.
            if not isinstance(serial, dict) or not isinstance(parallel, dict):
                return "ensayo sin mediciones serie/paralelo"
            expected_fingerprints = payload.get("huellas")
            if not isinstance(expected_fingerprints, dict):
                return "huellas de ensayo divergentes"
            for measurement in (serial, parallel):
                trial_fingerprints = measurement.get("huellas")
                if not isinstance(trial_fingerprints, dict) or any(
                    not isinstance(trial_fingerprints.get(key), str)
                    or trial_fingerprints.get(key) != expected_fingerprints.get(key)
                    for key in _TREE_FINGERPRINT_KEYS
                ):
                    return "huellas de ensayo divergentes"
            reasons = compare_measurements(
                serial,
                parallel,
                declared_parallel=(int(payload["procesos"]), "loadfile"),
            )
            if reasons:
                return "ensayo divergente"
            serial_sha = serial.get("tested_commit_sha")
            parallel_sha = parallel.get("tested_commit_sha")
            if (
                not isinstance(serial_sha, str)
                or not serial_sha.strip()
                or not isinstance(parallel_sha, str)
                or not parallel_sha.strip()
                or serial_sha != parallel_sha
            ):
                return "SHA serie/paralelo divergente"
            trial_ids.add(str(trial["id"]))
            trial_shas.add(serial_sha)
        if len(trial_ids) != 3:
            return "ensayos no tienen id distintos"
        if len(trial_shas) != 3:
            return "ensayos no tienen SHA distintos"
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return "artefacto de ensayo ilegible"
    return None


def _validate_xdist_version(root: Path, declared: object) -> str | None:
    """Require one same version in the pin, the installation and the registry.

    Before: ``declared`` is the fingerprint of the acceptance registry.
    During: read the pin of ``root`` first, so a range fails on its own.
    After: return ``None`` or the first source that disagrees.
    """
    pin, pin_reason = _declared_xdist_pin(root)
    if pin is None:
        return pin_reason
    try:
        installed = importlib.metadata.version("pytest-xdist")
    except importlib.metadata.PackageNotFoundError:
        return "pytest-xdist no esta instalado"
    if installed != pin:
        return f"pytest-xdist instalado {installed} difiere del pin {pin}"
    if declared != pin:
        return "huella divergente: pytest-xdist"
    return None


def _validate_current_extended_fingerprints(payload: dict) -> str | None:
    """Require extended acceptance fingerprints to match this repository.

    Before: ``payload`` has passed the structural extended-registry checks.
    During: compares every tree fingerprint and the canonical serial lane, and
        requires one same pytest-xdist version in ``pyproject.toml`` (exact
        pin), in the installed distribution and in the registry.
    After: returns ``None`` only when every fingerprint matches the current
        tree and dependency version.
    """
    fingerprints = payload.get("huellas")
    if not isinstance(fingerprints, dict):
        return "huellas ausentes o invalidas"
    root = Path(PROJECT_ROOT).resolve()
    current = _tree_fingerprints()
    for key in _TREE_FINGERPRINT_KEYS:
        if key == "pytest_xdist_version":
            continue  # contrasted below with the pin as well
        if current[key] is None:
            return f"huella ilegible: {key}"
        if current[key] != fingerprints.get(key):
            return f"huella divergente: {key}"

    serial_files = payload.get("lista_serie")
    if not isinstance(serial_files, list) or not all(
        isinstance(value, str) for value in serial_files
    ):
        return "lista_serie ausente o invalida"
    serial_payload = json.dumps(
        sorted(serial_files), ensure_ascii=False, separators=(",", ":")
    )
    serial_digest = hashlib.sha256(serial_payload.encode("utf-8")).hexdigest()
    if serial_digest != fingerprints.get("lista_serie"):
        return "huella divergente: lista_serie"

    return _validate_xdist_version(root, fingerprints.get("pytest_xdist_version"))


def _tree_fingerprints(interpreter: str | None = None) -> dict[str, str | None]:
    """Return what the acceptance of a parallel run depends on.

    Before: the current project root and its dependency environment are
        available, but one or more files or distributions may be absent.
        ``interpreter`` is the one that will run pytest, when it is known.
    During: hash each guarded file and the decisive code, and read the versions
        of this process. They describe pytest only if it runs with this same
        interpreter; otherwise they stay unknown. Only the affected key is lost.
    After: return every canonical key and never raise an exception. ``None``
        never matches a registry nor lets a trial be saved.
    """
    fingerprints: dict[str, str | None] = {key: None for key in _TREE_FINGERPRINT_KEYS}
    root = Path(PROJECT_ROOT).resolve()
    for relative in _FINGERPRINT_FILES:
        with contextlib.suppress(Exception):
            fingerprints[relative] = hashlib.sha256(
                (root / relative).read_bytes()
            ).hexdigest()
    with contextlib.suppress(Exception):
        fingerprints["parallel_contract"] = _decisive_fingerprint(root)
    if interpreter is not None and _noncanonical_command(
        [interpreter], [sys.executable]
    ):
        return fingerprints
    fingerprints["python_version"] = ".".join(str(n) for n in sys.version_info[:3])
    for key, distribution in _FINGERPRINT_DISTRIBUTIONS.items():
        with contextlib.suppress(Exception):
            fingerprints[key] = importlib.metadata.version(distribution)
    return fingerprints


def validate_shard_acceptance_registry(payload: object) -> tuple[bool, str]:
    """Validate the versioned six-guarantee acceptance schema.

    Before: ``payload`` is decoded JSON, possibly malformed or incomplete.
    During: requires schema version 1, the aligerado protocol, accepted status,
        all six passed guarantees, and a non-empty relative parallel lane.
    After: returns ``(True, "ok")`` only for a registry safe to consume.
    """
    if not isinstance(payload, dict):
        return False, "el JSON no contiene un objeto"
    if payload.get("schema_version") != SHARD_ACCEPTANCE_SCHEMA_VERSION:
        return False, "schema_version no soportada"
    if payload.get("protocol") != "aligerado":
        return False, "protocol no es aligerado"
    if payload.get("status") not in {"accepted", "vigente"}:
        return False, "status no es accepted/vigente"

    valid, reason = _validate_acceptance_guarantees(payload)
    if not valid:
        return False, reason
    valid, reason = _validate_acceptance_lane(payload)
    if not valid:
        return False, reason

    return _validate_extended_acceptance_registry(payload)


def _load_shard_acceptance_registry(
    path: str | Path | None = None,
) -> tuple[ShardAcceptanceRegistry | None, str, Path]:
    """Load and validate the configured acceptance registry fail-closed."""
    registry_path = shard_acceptance_registry_path(path)
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "ausente", registry_path
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"ilegible ({exc})", registry_path

    valid, reason = validate_shard_acceptance_registry(raw)
    if not valid:
        return None, f"invalido ({reason})", registry_path
    if "modo" in raw:
        fingerprint_error = _validate_current_extended_fingerprints(raw)
        if fingerprint_error:
            return None, f"invalido ({fingerprint_error})", registry_path
    trial_error = _validate_rehearsal_trials(raw, registry_path)
    if trial_error:
        return None, f"invalido ({trial_error})", registry_path
    lane = tuple(_normalise_test_file(item) for item in raw["parallel_lane"])
    return (
        ShardAcceptanceRegistry(
            path=registry_path,
            schema_version=raw["schema_version"],
            protocol=raw["protocol"],
            parallel_files=lane,
            guarantees=frozenset(raw["guarantees"]),
            mode=raw.get("modo"),
            processes=raw.get("procesos"),
        ),
        "ok",
        registry_path,
    )


def load_shard_acceptance_registry(
    path: str | Path | None = None,
) -> ShardAcceptanceRegistry | None:
    """Return the validated acceptance registry, or ``None`` fail-closed."""
    registry, _, _ = _load_shard_acceptance_registry(path)
    return registry


def validate_shard_lane_payload(payload: object) -> tuple[bool, str]:
    """Validate the standalone versioned lane used by calibration.

    Before: ``payload`` is decoded JSON from a calibration lane declaration.
    During: require the lane schema/version and the same safe relative-path
        rules as the fail-closed acceptance registry, without requiring any
        acceptance guarantees.
    After: return ``(True, "ok")`` only for one non-empty deterministic lane.
    """
    if not isinstance(payload, dict):
        return False, "el JSON de lane no contiene un objeto"
    if payload.get("schema_version") != SHARD_LANE_SCHEMA_VERSION:
        return False, "schema_version de lane no soportada"
    lane_version = payload.get("lane_version")
    if not isinstance(lane_version, str) or not lane_version.strip():
        return False, "lane_version ausente"
    return _validate_acceptance_lane(payload)


def load_shard_lane(path: str | Path) -> tuple[str, ...]:
    """Load a versioned calibration lane without consulting acceptance state.

    Before: ``path`` names a JSON lane declaration.
    During: decode and validate the declaration using
        :func:`validate_shard_lane_payload`.
    After: return normalized relative test-file paths, or raise ``ValueError``
        with a fail-closed diagnostic; filesystem/JSON errors are explicit.
    """
    lane_path = Path(path).expanduser().resolve()
    try:
        payload = json.loads(lane_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"lane ausente: {lane_path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"lane ilegible: {lane_path}: {exc}") from exc
    valid, reason = validate_shard_lane_payload(payload)
    if not valid:
        raise ValueError(f"lane invalida: {reason}")
    return tuple(_normalise_test_file(item) for item in payload["parallel_lane"])


def shard_lane_fingerprint(lane: Iterable[str]) -> str:
    """Return a deterministic digest for one normalized calibration lane."""
    values = sorted({_normalise_test_file(item) for item in lane if item})
    if any(value is None for value in values):
        raise ValueError("lane contiene una ruta no relativa")
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def select_parallel_lane(
    nodeids: Iterable[str], declared_files: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Split nodeids deterministically into declared parallel and serial lanes.

    Before: ``nodeids`` is a collected test set and ``declared_files`` is the
        versioned heavy-file allowlist.
    During: compares normalized file portions and sorts both lanes by nodeid.
    After: no nodeid outside the allowlist can appear in the parallel lane.
    """
    declared = {_normalise_test_file(item) for item in declared_files}
    if None in declared:
        raise ValueError("parallel lane contiene una ruta no relativa")
    parallel: list[str] = []
    serial: list[str] = []
    for nodeid in nodeids:
        file_name = _normalise_test_file(str(nodeid).split("::", 1)[0])
        if file_name in declared:
            parallel.append(nodeid)
        else:
            serial.append(nodeid)
    return sorted(parallel), sorted(serial)


def validate_parallel_lane(
    nodeids: Iterable[str],
    declared_files: Iterable[str],
    *,
    parallel_nodeids: Iterable[str],
) -> None:
    """Reject any proposed parallel nodeid outside the declared file lane."""
    declared = {_normalise_test_file(item) for item in declared_files}
    known = set(nodeids)
    for nodeid in parallel_nodeids:
        if nodeid not in known:
            raise ValueError(f"nodeid no colectado: {nodeid}")
        file_name = _normalise_test_file(str(nodeid).split("::", 1)[0])
        if file_name not in declared:
            raise ValueError(f"fichero no declarado en carril paralelo: {file_name}")


@functools.lru_cache(maxsize=1)
def _resolve_git_common_dir() -> Path | None:
    """Resolve the ``.git`` common dir shared by every worktree of this repo.

    Before: PROJECT_ROOT is resolved.
    During: runs ``git rev-parse --path-format=absolute --git-common-dir``
    with cwd=PROJECT_ROOT. Never raises: any failure (not a git repo, git
    missing, timeout) is swallowed.
    After: returns the shared ``.git`` dir, or None when it cannot be
    resolved -- callers degrade to a per-checkout-only lock in that case,
    they never crash the runner over this.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(PROJECT_ROOT),
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    return Path(raw)


@dataclasses.dataclass(frozen=True)
class CoordinationPaths:
    """Shared paths and worktree identity used by suite/handoff coordination."""

    cross_worktree_lock: Path
    relevo_lock: Path
    relevo_suite_mutex: Path
    worktree_root: Path


def _resolve_coordination_git_root(project_root: Path) -> tuple[Path | None, Path]:
    """Resolve common git dir and repository root for an arbitrary fixture/root."""
    root = Path(project_root).resolve()
    try:
        result = subprocess.run(
            [  # noqa: S607
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                "--show-toplevel",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(root),
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None, root
    if result.returncode != 0:
        return None, root
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return None, root
    return Path(lines[0]), Path(lines[1]).resolve()


def resolve_coordination_paths(project_root: Path) -> CoordinationPaths:
    """Resolve the same git-common-dir based paths for runner and flight tools."""
    common_dir, worktree_root = _resolve_coordination_git_root(Path(project_root))
    lock_dir = (common_dir or Path(project_root).resolve()) / "agent-runtime"
    return CoordinationPaths(
        cross_worktree_lock=lock_dir / "pytest-canonical.lock",
        relevo_lock=lock_dir / "relevo.lock",
        relevo_suite_mutex=lock_dir / "relevo_suite.mutex",
        worktree_root=worktree_root,
    )


class CoordinationUnresolvedError(RuntimeError):
    """A real flight whose link does not lead to the motor's pytest locks."""


def resolve_flight_coordination_paths(flight_dir: Path) -> CoordinationPaths:
    """Resolve the locks a coordinator handoff shares with the motor's runner.

    Before: ``flight_dir`` is a real flight, ``<root>/.agent/runtime/flight/<id>``
        with a motor link in ``<root>``, or any other folder (a rehearsal, a copy).
    During: only for a real flight, read the link and ask Git for the common dir
        of ``motor_checkout`` or, failing that, of ``motor_root``. Writes nothing.
    After: return the motor's three locks with ``worktree_root`` still naming the
        flight's repository, so a suite in any motor tree stays visible. Another
        folder keeps its own locks. A link that leads to no Git repository raises
        ``CoordinationUnresolvedError``; it never falls back to the old place.
    """
    flight = Path(flight_dir).resolve()
    own = resolve_coordination_paths(flight)
    if flight.parts[-4:-1] != (".agent", "runtime", "flight"):
        return own
    root = flight.parents[3]
    link, reason = _read_link(root / LINK_REL)
    if link is None and reason == "missing":
        return own
    for key in ("motor_checkout", "motor_root"):
        value = (link or {}).get(key)
        if not isinstance(value, str) or not Path(value).is_dir():
            continue
        common_dir, _ = _resolve_coordination_git_root(Path(value))
        if common_dir is not None:
            lock_dir = common_dir / "agent-runtime"
            return CoordinationPaths(
                cross_worktree_lock=lock_dir / own.cross_worktree_lock.name,
                relevo_lock=lock_dir / own.relevo_lock.name,
                relevo_suite_mutex=lock_dir / own.relevo_suite_mutex.name,
                worktree_root=root,
            )
    raise CoordinationUnresolvedError(
        "cerrojos del motor sin resolver: "
        f"{root / LINK_REL} ({reason or 'no lleva a un repositorio git'})"
    )


# WOT-2026 (coordinacion cross-worktree): directorio PROPIO dentro del
# git-common-dir (nunca directamente en .git/, para no colisionar con locks
# internos de Git -- hallazgo convergente deepseek en la Fase C del bucle de
# `propuesta_coordinacion_suites_crossworktree.md`). Si no se puede resolver
# el git-common-dir, degrada a RUNTIME_DIR del checkout (coordinacion
# cross-worktree deshabilitada de facto, pero el lock intra-checkout ya
# existente sigue intacto).
CROSS_WORKTREE_LOCK_DIR = _LazyPath(
    lambda: (_resolve_git_common_dir() or RUNTIME_DIR.resolve()) / "agent-runtime"
)
CROSS_WORKTREE_LOCK_FILE = _LazyPath(
    lambda: CROSS_WORKTREE_LOCK_DIR.resolve() / "pytest-canonical.lock"
)
RELEVO_LOCK_FILE = _LazyPath(lambda: CROSS_WORKTREE_LOCK_DIR.resolve() / "relevo.lock")
RELEVO_SUITE_MUTEX = _LazyPath(
    lambda: CROSS_WORKTREE_LOCK_DIR.resolve() / "relevo_suite.mutex"
)

# sysexits(3) EX_TEMPFAIL: condicion temporal, reintentable -- distinguible de
# un fallo real de la suite (exit_code de pytest) o de un error de uso (2).
EX_TEMPFAIL = 75
# sysexits(3) EX_NOPERM: quien invoca no tiene el rol requerido (WOT-2026-117a,
# scripts/check_manager_role_for_suite.py). Distinguible de EX_TEMPFAIL (75,
# reintentable) porque bloquear por rol no se arregla reintentando: se arregla
# dejando que el Manager lo corra.
EX_ROLE_NOT_PERMITTED = 77
# sysexits(3) EX_CONFIG: configuration inherited from the parent blocks the
# canonical pre-suite stage (WOT-2026-191a).
EX_PRE_SUITE_BLOCKED = 78
SUITE_FLOOR_RELATIVE = ".agent/config/suite_floor.json"
SUITE_FLOOR_KEY = "min_collected_all"
SUITE_FLOOR_BLOCKED_STATUS = "pre_suite_blocked"
SUITE_FLOOR_INVALID_REASON = "suite_floor_invalid"
# Dedicated fail-closed signal for an in-progress coordinator handoff. 76 is
# unused by this runner and stays distinct from the existing suite conflict
# (75), role (77), and pre-suite configuration (78) exits.
EX_RELEVO_IN_PROGRESS = 76
# WOT-2026-370b: shard concurrency is intentionally fail-closed until the two
# WOT-2026-069h acceptance passes are complete.
EX_SHARDS_BLOCKED = 79
SHARD_ACCEPTANCE_REGISTRY_ENV = "PYTEST_SAFE_SHARD_ACCEPTANCE_REGISTRY"
DEFAULT_SHARD_ACCEPTANCE_REGISTRY = ".agent/config/shard_acceptance_registry.json"
SHARD_ACCEPTANCE_SCHEMA_VERSION = 1
SHARD_LANE_SCHEMA_VERSION = 1
SHARD_ACCEPTANCE_GUARANTEES = (
    "parallel_pass_repeated",
    "serial_closing_suite",
    "collection_hash_matches_serial",
    "per_test_comparison",
    "worker_state_leak_detector",
    "worker_session_tmp_isolation",
)
SHARDS_BLOCKED_MESSAGE = (
    "WOT-2026-069h: la concurrencia real de shards queda bloqueada hasta "
    "que exista un registro de aceptacion aligerada vigente."
)
# WOT-2026-021w: append-only run-history (one JSON line per run). Lives under the
# already-gitignored RUNTIME_DIR (.gitignore .agent/runtime/pytest-safe/), so it
# NEVER enters git (defense-in-depth). The record schema itself is deliberately
# PII-scrubbed: append_run_history whitelists only counts/duration/sha, relative
# nodeids, per-test states and the effective xdist regime. It OMITS lock
# (pid/cwd), run_dir, command, pytest_args and parallel file lists -- so even
# outside git the file carries no pid/cwd/absolute paths.
# Tail-capped to the last RUN_HISTORY_MAX lines to bound growth. This is the
# recolector (evidence) that WOT-2026-021x's optimizer reads; the writer is
# fail-open (a tracker failure never aborts a pytest run).
RUN_HISTORY_JSONL = _LazyPath(lambda: RUNTIME_DIR.resolve() / "run_history.jsonl")
RUN_HISTORY_MAX = 500
# WOT-2026-440a: admission attempts live in their own append-only runtime
# registry. It is intentionally separate from run_history.jsonl because the
# latter is rewritten and tail-capped after a completed pytest run.
CROSS_WORKTREE_ADMISSION_JSONL = _LazyPath(
    lambda: RUNTIME_DIR.resolve() / "cross_worktree_admission.jsonl"
)
SUITE_ETA_RECENT_RUNS = 3
SUITE_ETA_DEADLINE_MINUTES = 120.0
SUITE_ETA_DEADLINE_ENV = "PYTEST_SAFE_ETA_DEADLINE_MINUTES"

# Umbral medido como 30 s = 182x el sobrepaso maximo medido del tick (0.1643 s
# con la maquina cargada); el incidente fue 3641 s.
_CLOCK_GAP_TICK_S = 1.0
_CLOCK_GAP_THRESHOLD_S = 30.0


def _detect_mismatched_agent_dir() -> str | None:
    """Detectar si el cwd real tiene un .agent/ distinto al del project_root.

    WOT-2026-055t: cuando el runner se ejecuta desde un repo_destino que tiene
    su propio .agent/ pero AGENT_PROJECT_ROOT NO esta exportada, _PROJECT_ROOT
    resuelve al MOTOR por fallback silencioso y la suite mide el arbol equivocado
    con exit 0 (falso verde). Esta deteccion aborta explicitamente en ese caso.

    Antes: nada.
    Durante: camina hacia arriba desde Path.cwd() buscando el primer .agent/.
        Si se encuentra y su ruta resuelta difiere de _AGENT_DIR (el .agent/
        del project_root resuelto), se considera un mismatch.
        Si AGENT_PROJECT_ROOT ya esta exportada, se asume que la eleccion fue
        deliberada y no se aborta.
    After: devuelve None (sin mismatch) o una cadena con el mensaje de error.
        Nunca lanza.
    """
    if os.environ.get("AGENT_PROJECT_ROOT", "").strip():
        return None
    cwd = Path.cwd()
    for candidate in [cwd, *cwd.parents]:
        agent_candidate = candidate / ".agent"
        if agent_candidate.exists():
            if agent_candidate.resolve() != _AGENT_DIR.resolve():
                return (
                    f"[ERROR] El directorio actual ({cwd}) tiene su propio "
                    f".agent/ ({agent_candidate.resolve()}) que difiere del "
                    f".agent/ del project_root resuelto ({_AGENT_DIR.resolve()}).\n"
                    f"        El runner midio el arbol equivocado (falso verde).\n"
                    f"        Solucion: exporta AGENT_PROJECT_ROOT apuntando al "
                    f"repo_destino correcto antes de ejecutar este runner."
                )
            return None
    return None


def _abort_on_mismatch() -> None:
    """Abortar con exit 1 si hay mismatch de .agent/."""
    msg = _detect_mismatched_agent_dir()
    if msg:
        print(msg, file=sys.stderr)
        sys.exit(1)


def _mark_no_tests_collected(exit_code: int, summary: dict) -> dict:
    """WOT-2026-055j: marca un `exit_code: 5` como NO acreditante en last-run.json.

    `exit_code: 5` en pytest es "NINGUN TEST RECOLECTADO": el artefacto no describe
    una corrida de la suite, ni verde ni roja, y no puede quedar registrado como
    `status: finished` indistinguible de una corrida legitima. Medido 2026-08-12:
    un last-run.json del DESTINO con exit_code 5 y 1 segundo de duracion acreditaba
    "finished" para cualquier lector, y una lente con repo_root=destino emitio un
    BLOCKER falso. No toca el valor de `exit_code` (conserva el 5, que ningun gate
    verde acepta); solo deja el STATUS no verde y una marca explicita.

    Before: exit_code int; summary dict con "status"/"exit_code" ya asignados.
    During: muta `summary` en su sitio. Sin I/O.
    After: devuelve el mismo dict. exit_code != 5 -> sin cambios.
    """
    if exit_code == 5:
        summary["status"] = "no-tests-collected"
        summary["no_tests_collected"] = True
    return summary


DEFAULT_PYTEST_ARGS = [
    "tests",
    "-q",
    "-p",
    "no:cacheprovider",
]

LEVEL_CHOICES = {"unit", "integration", "all"}
DEFAULT_ARGS_MODE = "default_discovery"
EXPLICIT_ARGS_MODE = "explicit_args"


class SuiteFloorInvalidError(ValueError):
    """Indicate that the declared canonical-suite collection floor is invalid."""


def load_suite_floor(delivery_root: Path) -> int | None:
    """Load the positive integer collection floor from the delivery repository.

    Before: *delivery_root* identifies the repository whose configuration governs
        this run.
    During: read and validate ``.agent/config/suite_floor.json`` as UTF-8 JSON.
    After: return the declared positive integer, ``None`` when the file is absent,
        or raise ``SuiteFloorInvalidError`` with a short path-free reason.
    """
    path = Path(delivery_root) / SUITE_FLOOR_RELATIVE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeError as exc:
        raise SuiteFloorInvalidError("UTF-8 invalido") from exc
    except OSError as exc:
        raise SuiteFloorInvalidError("no se puede leer") from exc
    try:
        payload = json.loads(text)
    except (ValueError, UnicodeError) as exc:
        raise SuiteFloorInvalidError("JSON invalido") from exc
    if not isinstance(payload, dict):
        raise SuiteFloorInvalidError("el documento no es un objeto")
    if SUITE_FLOOR_KEY not in payload:
        raise SuiteFloorInvalidError("falta min_collected_all")
    value = payload[SUITE_FLOOR_KEY]
    if type(value) is not int or value <= 0:
        raise SuiteFloorInvalidError("min_collected_all debe ser un entero positivo")
    return value


def iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _runs_suite(args) -> bool:
    """Return whether the invocation executes the canonical all-level suite.

    Before: ``args`` contains the parsed runner flags.
    During: checks the level and the non-executing mode switches.
    After: returns True only for an active ``--level all`` execution.
    """
    return bool(
        args.level == "all"
        and not args.dry_run
        and not args.status
        and not args.cleanup_only
    )


def _espera_cli(argv: list[str]) -> tuple[int, str]:
    """Run the wait-sentinel CLI and return its exit code and stdout.

    Before: ``argv`` contains an action and its CLI options.
    During: resolves the bootstrap CLI and captures UTF-8 stdout.
    After: returns the real process result; startup errors are propagated.
    """
    cli = _PROJECT_ROOT_BOOTSTRAP / "scripts" / "espera_checklist_mode.py"
    if not cli.is_file():
        raise FileNotFoundError(str(cli))
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(cli), *argv], capture_output=True
    )
    return result.returncode, result.stdout.decode("utf-8", errors="replace")


def _espera_warn(motivo: str) -> None:
    """Print one fail-open warning for a sentinel problem.

    Before: ``motivo`` may contain arbitrary CLI output.
    During: folds all whitespace into one space and prints the fixed prefix.
    After: exactly one stdout line is emitted and no exception is raised.
    """
    clean = " ".join(str(motivo).split())
    print(
        f"[pytest-safe] AVISO: centinela de espera: {clean} "
        "(fail-open: la suite corre igual)."
    )


def _espera_mode_from_status(stdout: str) -> str | None:
    """Extract an active supported mode from real sentinel status output.

    Before: ``stdout`` is the captured output of the sentinel status command.
    During: examines only the canonical ON prefix and validates the mode.
    After: returns ``observe`` or ``block`` for an active sentinel, else None.
    """
    prefix = "espera_checklist_mode: ON (mode="
    for line in stdout.splitlines():
        if line.startswith(prefix):
            mode = line[len(prefix) :].split(",", 1)[0]
            return mode if mode in ("observe", "block") else None
    return None


def _espera_read_mode(root: Path) -> str | None:
    """Read the active sentinel mode, failing open on CLI errors.

    Before: ``root`` is the delivery root whose sentinel is being measured.
    During: invokes status and parses only a successful response.
    After: returns the active mode or None without warning for normal OFF state.
    """
    try:
        rc, stdout = _espera_cli(["status", "--root", str(root)])
    except (FileNotFoundError, OSError) as exc:
        _espera_warn(str(exc))
        return None
    if rc != 0:
        _espera_warn(f"status rc={rc}")
        return None
    return _espera_mode_from_status(stdout)


def _espera_disarm(root: Path) -> dict | None:
    """Disarm an active sentinel and retain its mode for restoration.

    Before: ``root`` points at the delivery root.
    During: reads status, then invokes off only for an active supported mode.
    After: returns restoration state on success, otherwise None.
    """
    mode = _espera_read_mode(root)
    if mode is None:
        return None
    try:
        rc, stdout = _espera_cli(["off", "--root", str(root)])
    except (FileNotFoundError, OSError) as exc:
        _espera_warn(str(exc))
        return None
    if rc != 0:
        _espera_warn(f"off rc={rc}: {stdout}")
        return None
    return {"mode": mode, "root": str(root)}


def _espera_restore(state: dict) -> None:
    """Restore a previously active sentinel without changing the suite rc.

    Before: ``state`` contains the original supported mode and root.
    During: invokes the real sentinel CLI on with that mode.
    After: reports any startup or non-zero CLI failure and never raises it.
    """
    try:
        rc, stdout = _espera_cli(
            ["on", "--mode", state["mode"], "--root", state["root"]]
        )
    except (FileNotFoundError, OSError) as exc:
        _espera_warn(str(exc))
        return
    if rc != 0:
        _espera_warn(f"on rc={rc}: {stdout}")


def _pre_suite_env_gate(args) -> int | None:
    """Block canonical suite execution when PYTHONIOENCODING is inherited.

    Before: parsed arguments and the inherited process environment are present.
    During: writes the exact blocked stamp when the gate applies.
    After: returns 78 for a blocked suite, otherwise None.
    """
    if "PYTHONIOENCODING" not in os.environ or args.allow_env:
        return None
    reason = "env_inherited:PYTHONIOENCODING"
    print(
        "[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): "
        "env_inherited:PYTHONIOENCODING. Remedio: desdefinirla "
        "(quitar PYTHONIOENCODING del entorno) o pasar --allow-env para "
        "ejecutar la suite."
    )
    stamp = {
        "status": "pre_suite_blocked",
        "exit_code": EX_PRE_SUITE_BLOCKED,
        "level": args.level,
        "started_at": iso_now(),
        "finished_at": iso_now(),
        "pre_suite": {"blocked": True, "reason": reason, "allow_env": False},
    }
    try:
        write_json(LAST_RUN_JSON, stamp, fsync=True)
    except OSError as exc:
        print(f"[pytest-safe] AVISO: no se pudo escribir el bloqueo: {exc}")
    return EX_PRE_SUITE_BLOCKED


def _import_work_plan_authority():
    """Carga el resolvedor compartido (WOT-2026-069e) desde el paquete scripts."""
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from scripts import work_plan_authority as _wpa

    return _wpa


def resolve_delivery_authority() -> tuple[str, str]:
    """(valor, motivo) del delivery_authority del plan activo bajo PROJECT_ROOT.

    WOT-2026-069e: antes este modulo tenia su propia copia del regex naive
    sobre TODO el contenido; ahora delega en ``scripts/work_plan_authority.py``
    (rebanada ``## Metadata`` + resolvedor canonico ``scope_gate``). El motivo
    permite nombrar el default (``work_plan_unreadable`` / ``no_field_in_metadata``
    / ``no_metadata_section``) en el sello, sin cambiar las firmas existentes.
    """
    work_plan = _PROJECT_ROOT / ".agent" / "collaboration" / "work_plan.md"
    try:
        content = work_plan.read_text(encoding="utf-8")
    except OSError:
        return "repo_motor", "work_plan_unreadable"
    return _import_work_plan_authority().resolve_delivery_authority_from_content(
        content
    )


def _delivery_authority() -> str:
    """Read delivery_authority from the active work_plan under PROJECT_ROOT.

    Default 'repo_motor' (legacy single-repo behavior) if missing/unreadable.
    """
    return resolve_delivery_authority()[0]


def _delivery_repo_root() -> Path:
    """Repo whose HEAD the suite is delivered against (LEA topology fix).

    A repo_destino code ticket keeps its productive commit in the destination
    (PROJECT_ROOT). Otherwise the delivery repo is the motor where the runner
    lives. The pre-handoff gate resolves the same root by delivery_authority, so
    the stamped tested_commit_sha matches what the gate compares against.
    """
    if _delivery_authority() == "repo_destino":
        return _PROJECT_ROOT
    return _PROJECT_ROOT_BOOTSTRAP


def _venv_python(root: Path) -> Path | None:
    """Return the venv interpreter under ``root`` if present, else None.

    Supports both layouts: ``.venv/Scripts/python.exe`` (Windows) and
    ``.venv/bin/python`` (POSIX).
    """
    candidates = (
        root / ".venv" / "Scripts" / "python.exe",
        root / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def incomplete_interpreter_diagnostic(interpreter: str) -> str:
    """Explain that *interpreter* lacks pytest, and how to fix it.

    WOT-2026-041h (RAMA 1): the fallback to ``unittest discover`` reported
    "Ran 0 tests / NO TESTS RAN", which names the SYMPTOM (nothing executed)
    and hides the CAUSE (this interpreter has no pytest). An operator reads it
    as "this repo has no tests" rather than "this environment is incomplete".

    AGENTS.md, "gates self-service": a gate preserves autonomy only if it says
    what failed, how to reproduce it and how to re-validate. Naming the
    interpreter matters because the whole failure mode is not knowing WHICH
    environment was picked.

    Before: `interpreter` is the resolved interpreter path.
    During: pure string building; no I/O, no probing.
    After: returns a multi-line diagnostic. Never raises.
    """
    return (
        f"[WARN] El interprete resuelto no tiene pytest: {interpreter}\n"
        f"       Causa: ese entorno esta INCOMPLETO (falta el paquete pytest),\n"
        f"       no que este repo carezca de tests.\n"
        f"       Remedio: instala pytest en ESE interprete, p.ej.\n"
        f"         uv add --dev pytest      (o)  {interpreter} -m pip install pytest\n"
        f"       Se cae a 'unittest discover' como fallback degradado."
    )


# WOT-2026-199a: explicita el motivo del fallback y evita acreditar como verde
# una corrida unittest que no encontro ningun test.
def unittest_fallback_reason(interpreter: str) -> str:
    """Construir el motivo canonico del fallback a unittest.

    Before: `interpreter` es la ruta del interprete seleccionado.
    During: concatena el literal canonico sin hacer I/O ni sondeos.
    After: devuelve exactamente el motivo que se muestra y persiste.
    """
    return f"pytest ausente en {interpreter}"


def unittest_declares_zero_tests(log_text: str) -> bool:
    """Detectar si el resumen de unittest declara cero tests.

    Before: `log_text` contiene el log de la corrida de unittest.
    During: busca una linea que empiece exactamente por `Ran 0 tests`.
    After: devuelve True solo para ese resumen, sin confundir otros conteos.
    """
    return re.search(r"^Ran 0 tests\b", log_text, re.MULTILINE) is not None


def _read_last_run_log_text() -> str:
    """Leer el log actual y degradar a texto vacio si falla la lectura.

    Before: LAST_RUN_LOG apunta al log de la corrida actual.
    During: lee el fichero con UTF-8 y captura errores de sistema.
    After: devuelve el texto leido o una cadena vacia ante OSError.
    """
    try:
        return LAST_RUN_LOG.read_text(encoding="utf-8")
    except OSError:
        return ""


def _warn_if_interpreter_is_not_root_venv(interpreter: str, root: Path) -> None:
    """WARN when running the motor suite outside its own ``.venv``.

    WOT-2026-041h (RAMA 2): ``resolve_test_interpreter`` prefers a venv only
    ``if active != motor``; the motor case falls to ``sys.executable``, which
    may be the SYSTEM python without the repo's deps. Measured cost: ~1h with
    ``--level all`` returning "(no output)" and dying by timeout, leaving
    ``last-run.json`` with ``exit_code: None`` + ``finished_at: None`` -- i.e.
    NEVER FINISHED, which is not the same as failed, and nothing said why.

    Deliberately a WARN and NOT fail-closed (DoD (e)): CI, tox, ``uv run`` and
    pipx all legitimately run from a different interpreter, and blocking them
    would be worse than the failure this diagnoses.

    Before: `interpreter` is the resolved path; `root` is the repo root.
    During: filesystem probe for ``root/.venv``; writes to stderr only.
    After: returns None. Never raises.
    """
    venv_py = _venv_python(root)
    if venv_py is None or Path(interpreter).resolve() == venv_py.resolve():
        return
    print(
        f"[WARN] La suite corre con un interprete que NO es el .venv del repo.\n"
        f"       en uso : {interpreter}\n"
        f"       .venv  : {venv_py}\n"
        f"       Si faltan deps, la corrida puede morir por timeout y dejar\n"
        f"       last-run.json con exit_code=None (no termino != fallo).\n"
        f"       Legitimo en CI/tox/uv run/pipx; por eso es WARN y no bloqueo.",
        file=sys.stderr,
    )


def classify_interpreter_kind(interpreter: str, root: Path) -> str:
    """WOT-2026-069g (I1): name WHERE the chosen interpreter lives.

    Before: `interpreter` is a resolved path string; `root` is the active
        workspace root.
    During: pure path comparison via ``resolve()``; no I/O beyond resolution.
    After: returns ``"venv-local"`` iff the interpreter sits under
        ``root/.venv``, else ``"other"``. Never raises on unresolvable paths
        (falls open to ``"other"``). A row without the key (pre-069g history)
        reads as "unknown", never as "venv-local".
    """
    try:
        venv_root = (root / ".venv").resolve()
        chosen = Path(interpreter).resolve()
        return "venv-local" if chosen.is_relative_to(venv_root) else "other"
    except (OSError, ValueError):
        return "other"


def resolve_test_interpreter() -> str:
    """Pick the interpreter that has the *delivery repo's* dependencies.

    CTL-2026-007b (Fase 2.4): the canonical-suite gate was non-deterministic
    because the suite ran under ``sys.executable`` (the motor's interpreter),
    whose site-packages may or may not contain the destination's deps (e.g.
    ``loguru``). When the destination has its own ``.venv``, running the suite
    with the motor interpreter produced a spurious collection failure (exit 2),
    leaving a misleading ``last-run.json``.

    Before: PROJECT_ROOT is the active workspace (the destination when running
        its suite); ``sys.executable`` is whatever launched this runner.
    During: if the active workspace differs from the motor AND has a ``.venv``,
        prefer that venv's python so the suite runs with the destination's
        installed dependencies.
    After: returns the interpreter path as a string. Falls back to
        ``sys.executable`` for the single-repo/motor case or when no destination
        venv exists (preserving legacy behavior).
    """
    active = _PROJECT_ROOT.resolve()
    motor = _PROJECT_ROOT_BOOTSTRAP.resolve()
    if active != motor:
        venv_py = _venv_python(active)
        if venv_py is not None:
            return str(venv_py)
    # WOT-2026-069g (I2): the motor case used to fall straight through to
    # sys.executable. If the repo's OWN .venv has pytest, prefer it -- the
    # ~110-min cost documented in the 069g dossier was measured under the
    # system python. NO speedup is promised here (that premise belongs to
    # the acceptance measurement, not to this branch): the probe decides.
    # A rejected candidate is never silent: if we fall through, the WARN
    # below still fires (candidato-existente-pero-rechazado == interprete-
    # que-no-es-el-venv), per WOT-2026-041h.
    motor_venv = _venv_python(motor)
    if motor_venv is not None:
        motor_probe = probe_pytest_state(str(motor_venv))
        if motor_probe.state == "presente" or (
            motor_probe.state == "sin_confirmar" and motor_probe.cause == "tope"
        ):
            return str(motor_venv)
    # WOT-2026-041h (RAMA 2): the motor case falls through to sys.executable,
    # which may be the system python without this repo's deps. Diagnose it
    # BEFORE the suite starts -- silence here is what cost ~1h of a session.
    _warn_if_interpreter_is_not_root_venv(sys.executable, active)
    return sys.executable


def _delivery_head_sha() -> str | None:
    """Return the delivery repo HEAD SHA, or None if git is unavailable.

    WOT-2026-010c: recorded in last-run.json so the handoff gate can verify the
    run tested the exact commit being delivered. The delivery repo is resolved
    by delivery_authority: the motor for motor-delivered tickets, the destination
    for repo_destino tickets (so the gate's delivery-HEAD comparison matches).

    Renamed from _motor_head_sha: it no longer always returns the motor HEAD.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            cwd=_delivery_repo_root(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    sha = proc.stdout.strip()
    return sha or None


def ensure_runtime_dir() -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)


def is_pid_running(pid: int) -> bool:
    """Return True if a process with ``pid`` is running (fail-safe conservative).

    WOT-2026-022i: on Windows ``os.kill(pid, 0)`` over a foreign live process
    (the real case when another session holds the lock) can raise ``SystemError``
    instead of ``OSError``. That escaped and crashed ``acquire_lock`` instead of
    reporting an active pytest. Windows now probes via ``tasklist`` (no psutil);
    when ``tasklist`` is unavailable it falls back to ``os.kill`` but still
    treats ``SystemError`` as alive. On any doubt the PID is treated as alive so
    an active lock is never broken or released. Only an unambiguously-dead PID
    (``ProcessLookupError``, or a ``tasklist`` miss) returns False.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        tasklist = shutil.which("tasklist")
        if tasklist:
            try:
                result = subprocess.run(  # noqa: S603
                    [tasklist, "/FI", f"PID eq {pid}", "/NH"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                return True  # can't check -> assume alive, do not break the lock
            return result.returncode == 0 and str(pid) in result.stdout
    # POSIX, or Windows without tasklist: probe via os.kill. SystemError is
    # captured explicitly (WOT-2026-022i): on Windows it can be raised over a
    # foreign live process; treat it as alive (conservative), never propagate.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (SystemError, OSError):
        return True
    return True


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


RELEVO_MUTEX_STREAK = 10


def _relevo_mutex_pid(text: str) -> int:
    """Parse a mutex marker and return only a positive integer PID.

    Before: ``text`` is decoded UTF-8 read from a mutex marker.
    During: parse JSON and validate an object with an integer PID.
    After: return the PID when valid, otherwise return zero.
    """
    try:
        owner = json.loads(text)
    except ValueError:
        return 0
    if not isinstance(owner, dict):
        return 0
    pid = owner.get("pid")
    if type(pid) is not int or pid <= 0:
        return 0
    return pid


def _read_relevo_suite_mutex(path: Path) -> tuple[bool, str | None, int]:
    """Read and validate the relevo mutex marker.

    Before: the mutex path may be absent, partially written, invalid, or unreadable.
    During: read UTF-8 text directly and accept only a JSON object with a positive integer PID.
    After: return presence, the exact readable text (or None), and the validated PID or zero.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None, 0
    except (OSError, UnicodeError):
        return True, None, 0
    return True, text, _relevo_mutex_pid(text)


# ---------------------------------------------------------------------------
# WOT-2026-062e (Pieza A): environment probes — stdlib-only, Windows-first
# ---------------------------------------------------------------------------


def _run_cmd(
    cmd: list[str], timeout: float = 10.0, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    """Run *cmd*, return CompletedProcess or None on any failure."""
    try:
        return subprocess.run(  # noqa: S603
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None


def _parse_sleep_ac_output(text: str) -> int | None:
    """Parse the AC sleep index from localized powercfg output.

    Before: *text* is the complete output of ``powercfg /query``.
    During: extracts every hexadecimal setting and selects the penultimate
        value, because the localized labels are not a stable interface.
    After: returns the AC index in seconds, or None when fewer than two
        hexadecimal values are present.
    """
    values = re.findall(r"0x([0-9a-fA-F]{1,8})", text)
    if len(values) < 2:
        return None
    return int(values[-2], 16)


def _probe_sleep_ac() -> tuple[int | None, list[str]]:
    """Read the AC inactivity timeout without changing power settings.

    Before: the process may run on Windows or another operating system.
    During: invokes only ``powercfg /query`` with a list of arguments and
        converts failures into an explicit probe error.
    After: returns seconds plus an empty error list on success, otherwise a
        fail-open None value and one ``sleep_ac:`` reason.
    """
    if os.name != "nt":
        return None, ["sleep_ac: no es Windows (sin powercfg)"]
    result = _run_cmd(
        ["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"],
        timeout=5.0,
    )
    if result is None:
        return None, ["sleep_ac: powercfg no encontrado"]
    if result.returncode != 0:
        return None, [f"sleep_ac: powercfg rc={result.returncode}"]
    seconds = _parse_sleep_ac_output(result.stdout)
    if seconds is None:
        return None, ["sleep_ac: salida no parseable"]
    return seconds, []


def _apply_sleep_preflight(level: str, env: dict, probe=None) -> None:
    """Probe and report the AC sleep timeout for the canonical suite level.

    Before: *env* is the startup environment snapshot and *level* is the
        requested runner level.
    During: resolves the probe at call time, records its value or reason, and
        emits only the required non-blocking WARN or explicit SKIP.
    After: mutates *env* with ``sleep_ac_seconds`` only for ``all``; probe
        failures never propagate or alter the runner exit code.
    """
    if level != "all":
        return
    if probe is None:
        probe = _probe_sleep_ac
    try:
        seconds, reasons = probe()
    except Exception as exc:
        seconds = None
        reasons = [f"sleep_ac: {type(exc).__name__}"]
    env["sleep_ac_seconds"] = seconds
    if reasons:
        env.setdefault("probe_errors", []).extend(reasons)
        print(
            "[pytest-safe] SKIP: no se pudo consultar la suspension por inactividad "
            f"en AC ({reasons[0]}). No se avisa ni se asume 0: el ajuste queda NO "
            "VERIFICADO en esta maquina."
        )
    elif seconds != 0:
        print(
            "[pytest-safe] WARN: suspension por inactividad en AC activa: indice "
            f"{seconds} s (distinto de 0). Si el PC se suspende durante la suite, "
            "un test de reloj puede dar un rojo falso (incidente 2026-11-14: "
            "3641.73 s). Remedio: powercfg /change standby-timeout-ac 0. WARN "
            "no bloqueante: no cambia exit codes."
        )


def _clock_gap_verdict(deltas_s, threshold_s: float) -> dict | None:
    """Summarize measured inter-tick gaps against a threshold.

    Before: *deltas_s* contains elapsed ``perf_counter`` intervals.
    During: computes the maximum once and rounds it for stable telemetry.
    After: returns None without samples, otherwise the detected/max/threshold
        dictionary.
    """
    if not deltas_s:
        return None
    max_gap_s = max(deltas_s)
    return {
        "detected": bool(max_gap_s > threshold_s),
        "max_gap_s": round(max_gap_s, 3),
        "threshold_s": threshold_s,
    }


class _ClockGapMonitor:
    """Daemon heartbeat that records unusually long perf-counter gaps.

    Before: a monotonic high-resolution clock and optional wait seam are
        available; no machine suspension is induced by this monitor.
    During: a daemon thread samples the injected clock once per tick and keeps
        inter-sample gaps; every exception is contained.
    After: ``stop`` returns a verdict or None and never raises.
    """

    def __init__(self, clock=None, wait=None, tick_s: float = _CLOCK_GAP_TICK_S):
        self._clock = clock if clock is not None else time.perf_counter
        self._stop_event = threading.Event()
        self._wait = wait if wait is not None else self._stop_event.wait
        self._tick_s = tick_s
        self._deltas_s: list[float] = []
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        try:
            previous = self._clock()
            while not self._wait(self._tick_s):
                current = self._clock()
                self._deltas_s.append(current - previous)
                previous = current
        except Exception:
            return

    def start(self):
        try:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        except Exception:
            self._thread = None
        return self

    def stop(self) -> dict | None:
        try:
            self._stop_event.set()
            if self._thread is not None:
                self._thread.join(timeout=self._tick_s + 1.0)
            return _clock_gap_verdict(self._deltas_s, _CLOCK_GAP_THRESHOLD_S)
        except Exception:
            return None


def _start_clock_gap_monitor(level: str):
    """Start the clock-gap monitor for every measured suite level.

    Before: *level* is the parsed runner level.
    During: constructs the monitor with the call-time ``perf_counter`` seam;
        ``level`` is retained in the signature for the stable caller contract.
    After: returns a started monitor for ``all``, ``unit`` or ``integration``;
        monitor construction remains fail-open for unknown levels.
    """
    if level not in {"all", "unit", "integration"}:
        return None
    try:
        return _ClockGapMonitor(clock=time.perf_counter).start()
    except Exception:
        return None


def _get_wmi_attribute(attribute: str) -> str | None:
    """Query a single WMI attribute via PowerShell Get-CimInstance."""
    ps = shutil.which("powershell")
    if not ps:
        return None
    cmd = [
        ps,
        "-NoProfile",
        "-Command",
        f"$o=Get-CimInstance Win32_OperatingSystem; Write-Output($o.{attribute})",
    ]
    result = _run_cmd(cmd, timeout=5.0)
    if result is None:
        return None
    val = result.stdout.strip()
    return val if val else None


def _probe_ram() -> tuple[float | None, float | None, float | None, list[str]]:
    """Probe RAM via CIM. Returns (ram_free_mb, ram_total_mb, ram_used_pct, errors)."""
    errors: list[str] = []
    ram_free_mb: float | None = None
    ram_total_mb: float | None = None
    raw_free = _get_wmi_attribute("FreePhysicalMemory")
    if raw_free is not None:
        try:
            ram_free_mb = float(raw_free) / 1024.0
        except (ValueError, TypeError):
            errors.append("ram_free: parse failed")
    raw_total = _get_wmi_attribute("TotalVisibleMemorySize")
    if raw_total is not None:
        try:
            ram_total_mb = float(raw_total) / 1024.0
        except (ValueError, TypeError):
            errors.append("ram_total: parse failed")
    ram_used_pct: float | None = None
    if ram_free_mb is not None and ram_total_mb is not None and ram_total_mb > 0:
        ram_used_pct = round(100.0 * (1.0 - ram_free_mb / ram_total_mb), 1)
    return ram_free_mb, ram_total_mb, ram_used_pct, errors


def _probe_process_count() -> tuple[int | None, list[str]]:
    """Probe process count via tasklist. Returns (count, errors)."""
    errors: list[str] = []
    tasklist = shutil.which("tasklist")
    if not tasklist:
        errors.append("tasklist: not found")
        return None, errors
    result = _run_cmd([tasklist, "/NH"], timeout=5.0)
    if result is None:
        errors.append("tasklist: command failed")
        return None, errors
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return max(0, len(lines) - 1), errors


def _parse_proc_stat(text: str) -> tuple[int, int] | None:
    """Parse the aggregate ``cpu`` line of /proc/stat into (idle, total) ticks.

    WOT-2026-109a. ``idle`` counts idle + iowait; ``total`` is the sum of every
    field of the line. Malformed or absent line -> None (never raises).
    """
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            try:
                fields = [int(p) for p in parts[1:]]
            except ValueError:
                return None
            if len(fields) < 5:
                return None
            return fields[3] + fields[4], sum(fields)
    return None


def _read_cpu_counters() -> tuple[int, int] | None:
    """Read cumulative (idle, total) CPU counters, stdlib-only.

    WOT-2026-109a. Before: nothing. During: Windows calls ``GetSystemTimes``
    through ctypes (``kernel`` already includes idle time, so total =
    kernel + user); POSIX reads /proc/stat. After: returns the pair of
    monotonically increasing counters, or None when the platform offers no
    source (macOS) or the call fails -- the caller declares the gap, a missing
    counter is never turned into a 0% load.
    """
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD),
                ]

            idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
            ok = ctypes.windll.kernel32.GetSystemTimes(  # type: ignore[attr-defined]
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
            if not ok:
                return None

            def _ticks(ft: _FileTime) -> int:
                return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

            return _ticks(idle), _ticks(kernel) + _ticks(user)
        return _parse_proc_stat(Path("/proc/stat").read_text(encoding="utf-8"))
    except (OSError, AttributeError, ValueError):
        return None


def _cpu_load_between(
    start: tuple[int, int] | None, end: tuple[int, int] | None
) -> float | None:
    """Mean CPU load percent between two ``_read_cpu_counters`` samples.

    WOT-2026-109a. Pure. None when either sample is missing or no tick elapsed
    (a zero window cannot tell 0% from "no data"); the result is clamped to
    0..100 and rounded to one decimal.
    """
    if start is None or end is None:
        return None
    d_idle = end[0] - start[0]
    d_total = end[1] - start[1]
    if d_total <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total))), 1)


def _probe_cpu_load(window_s: float = 0.3) -> tuple[float | None, list[str]]:
    """Probe the instantaneous CPU load over a short window. (load_pct, errors).

    WOT-2026-109a: the previous implementation asked CIM for
    ``Win32_OperatingSystem.LoadPercentage``, an attribute that class does not
    have, so ``cpu_load_pct`` was None in EVERY run_history row. The load is
    now measured from two real counter samples ``window_s`` apart.
    """
    errors: list[str] = []
    first = _read_cpu_counters()
    if first is None:
        errors.append("cpu_load: no counter source on this platform")
        return None, errors
    time.sleep(window_s)
    load = _cpu_load_between(first, _read_cpu_counters())
    if load is None:
        errors.append("cpu_load: counters did not advance")
    return load, errors


_PYTEST_PROC_RE = re.compile(r"-m\s+pytest\b|[\\/]pytest(?:\.exe)?[\"']?(?:\s|$)")
_RUNNER_PROC_RE = re.compile(r"run_pytest_safe\.py")


def _parse_process_table(text: str) -> list[tuple[int, int, str]]:
    """Parse ``<pid> <ppid> <command line>`` lines; skips anything malformed."""
    rows: list[tuple[int, int, str]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2:
            continue
        try:
            rows.append(
                (int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else "")
            )
        except ValueError:
            continue
    return rows


def _count_foreign_pytest(
    rows: list[tuple[int, int, str]], own_pid: int
) -> dict[str, int] | None:
    """Count pytest sessions that are NOT this runner. Pure.

    WOT-2026-109a. A process matches when its command line carries
    ``run_pytest_safe.py`` or ``-m pytest``. Excluded: this process, its
    ancestors and its descendants. A match whose parent matches too is the
    same session (the runner and the pytest it spawned; the Windows venv
    launcher and the interpreter it re-execs), so only session ROOTS are
    counted in ``sessions``; ``matched_procs`` keeps the raw count. Declared
    limit: a PID reused between two processes of the listing can re-parent a
    process in this snapshot; the effect is bounded to one session more or
    less and the figure is a contention signal, not an accounting. Returns
    None when ``own_pid`` is absent from the table: a table that cannot see
    ourselves is not evidence of "0 foreign".
    """
    parent = {pid: ppid for pid, ppid, _ in rows}
    if own_pid not in parent:
        return None

    def _chain(pid: int) -> set[int]:
        seen: set[int] = set()
        while pid in parent and pid not in seen:
            seen.add(pid)
            pid = parent[pid]
        return seen

    mine = _chain(own_pid)
    matched: dict[int, int] = {}
    matched_commands: dict[int, str] = {}
    for pid, ppid, cmd in rows:
        if pid in mine or own_pid in _chain(pid):
            continue
        if _RUNNER_PROC_RE.search(cmd) or _PYTEST_PROC_RE.search(cmd):
            matched[pid] = ppid
            matched_commands[pid] = cmd
    roots = sum(1 for pid in matched if not (_chain(parent[pid]) & matched.keys()))
    wrapper_waiting_lock = sum(
        1
        for pid, cmd in matched_commands.items()
        if _RUNNER_PROC_RE.search(cmd) and "--wait-lock" in cmd
    )
    pytest_child_active = sum(
        1 for cmd in matched_commands.values() if _PYTEST_PROC_RE.search(cmd)
    )
    cleanup_reconciliation = sum(
        1
        for cmd in matched_commands.values()
        if _RUNNER_PROC_RE.search(cmd)
        and any(token in cmd.casefold() for token in ("--cleanup-only", "reconcile"))
    )
    counts = {
        "sessions": roots,
        "matched_procs": len(matched),
    }
    # Keep the long-standing two-field shape for ordinary pytest children.
    # The state fields become explicit as soon as a wrapper is visibly waiting
    # or cleaning/reconciling, which is the ambiguity this telemetry closes.
    if matched:
        counts.update(
            {
                "wrapper_waiting_lock": wrapper_waiting_lock,
                "pytest_child_active": pytest_child_active,
                "cleanup_reconciliation": cleanup_reconciliation,
            }
        )
    return counts


def _list_processes() -> tuple[list[tuple[int, int, str]] | None, list[str]]:
    """List live processes as (pid, ppid, command line). (rows, errors).

    WOT-2026-109a. Windows reads Win32_Process through PowerShell (tasklist
    cannot show command lines); POSIX uses ``ps``. Any failure degrades to
    (None, [reason]); this is telemetry and never aborts a run.

    WOT-2026-109a (fix): GNU ``ps`` truncates the ``args=`` column to a
    default line width (measured on a real GitHub Actions runner: exactly 80
    chars) whenever it cannot see a real terminal AND ``COLUMNS`` is unset --
    the case of a ``subprocess.run`` from Python on a CI runner. A checkout
    path there is long enough that any real python/pytest cmdline overflows
    80 chars and loses the tail (where ``-m pytest`` lives), making every
    match silently fail. Forcing ``COLUMNS`` in the child's env is the
    documented, portable override (``man ps``: "The COLUMNS environment
    variable ... may be used to exactly determine the width"); 4096 is far
    below procps' own output-buffer cap, so it is honored rather than
    silently ignored. Harmless on Windows (the PowerShell branch never reads
    ``COLUMNS``).
    """
    ps_env = {**os.environ, "COLUMNS": "4096"}
    if os.name == "nt":
        ps = shutil.which("powershell")
        if not ps:
            return None, ["foreign_pytest: powershell not found"]
        cmd = [
            ps,
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name like 'python%' or Name like 'pytest%'\" | "
            "ForEach-Object { '{0} {1} {2}' -f $_.ProcessId, $_.ParentProcessId, "
            "$_.CommandLine }",
        ]
    else:
        ps_exe = shutil.which("ps")
        if not ps_exe:
            return None, ["foreign_pytest: ps not found"]
        cmd = [ps_exe, "-eo", "pid=,ppid=,args="]
    result = _run_cmd(cmd, timeout=15.0, env=ps_env)
    if result is None or result.returncode != 0:
        return None, ["foreign_pytest: process listing failed"]
    return _parse_process_table(result.stdout), []


def _probe_foreign_pytest() -> tuple[dict[str, int] | None, list[str]]:
    """Count concurrent pytest sessions of OTHER runners. (counts, errors).

    WOT-2026-109a. Before: nothing. During: one process listing
    (``_list_processes``) filtered by ``_count_foreign_pytest``. After: counts
    ``{"sessions", "matched_procs"}``, or (None, [reason]) when the listing
    failed or could not see this very process.
    """
    rows, errors = _list_processes()
    if rows is None:
        return None, errors
    counts = _count_foreign_pytest(rows, os.getpid())
    if counts is None:
        errors.append("foreign_pytest: own pid missing from process table")
    return counts, errors


def _probe_spawn_latency() -> tuple[float | None, list[str]]:
    """Probe spawn latency via 20 subprocess calls. Returns (mean_ms, errors)."""
    errors: list[str] = []
    try:
        python_exe = sys.executable
        times: list[float] = []
        for _ in range(20):
            t0 = datetime.now(timezone.utc)
            _run_cmd([python_exe, "-c", "pass"], timeout=5.0)
            t1 = datetime.now(timezone.utc)
            times.append((t1 - t0).total_seconds() * 1000.0)
        if times:
            return round(sum(times) / len(times), 2), errors
        return None, errors
    except Exception:
        errors.append("spawn_benchmark: exception")
        return None, errors


# WOT-2026-109a: variables measured to change the VERDICT of the canonical suite
# on Windows (PYTHONUTF8=1 turned 9 tests red with UnicodeDecodeError; the git
# longpaths setting decides the sandbox tests). Allowlist of names only: the
# values recorded are short flags, never paths or secrets.
_VERDICT_ENV_VARS = (
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    # Presence only (see _PRESENCE_ONLY_ENV_VARS): test_055t fails when it is
    # exported, and its value is a filesystem path.
    "AGENT_PROJECT_ROOT",
)
_PRESENCE_ONLY_ENV_VARS = frozenset({"AGENT_PROJECT_ROOT"})


def _probe_git_core_longpaths() -> bool | None:
    """Resolve the effective local Git ``core.longpaths`` boolean.

    Before: the runner has a resolved project root and Git may or may not
        declare ``core.longpaths`` for it.
    During: asks Git for its effective typed value using a read-only
        ``git -C <project> config --get`` query; non-zero results, malformed
        output, missing Git, and command failures degrade to ``None``.
    After: returns ``True`` or ``False`` for a Git boolean, otherwise ``None``;
        no path or secret is included in the returned value.
    """
    result = _run_cmd(
        [
            "git",
            "-C",
            str(PROJECT_ROOT),
            "config",
            "--get",
            "--type=bool",
            "core.longpaths",
        ],
        timeout=5.0,
    )
    if result is None or result.returncode != 0:
        return None
    value = result.stdout.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    return None


def _collect_verdict_env() -> dict[str, str | bool | None]:
    """Snapshot of verdict inputs, including effective Git longpaths. Pure read.

    Variables in ``_PRESENCE_ONLY_ENV_VARS`` record ``"<set>"`` instead of their
    value, so run_history never stores a filesystem path; GIT_CONFIG_VALUE_0
    is masked unless GIT_CONFIG_KEY_0 is ``core.longpaths`` (it may hold a
    credential). ``core_longpaths`` is resolved by Git and is ``None`` when
    Git cannot return a typed boolean.
    """
    snapshot: dict[str, str | bool | None] = {}
    for name in _VERDICT_ENV_VARS:
        value = os.environ.get(name)
        if value is not None and name in _PRESENCE_ONLY_ENV_VARS:
            value = "<set>"
        snapshot[name] = value
    # GIT_CONFIG_VALUE_0 can carry a credential (CI checkouts inject an
    # Authorization header through the KEY_0/VALUE_0 pair). Its value is kept
    # only when the key says it is the longpaths flag this snapshot exists for.
    if (
        snapshot.get("GIT_CONFIG_VALUE_0") is not None
        and snapshot.get("GIT_CONFIG_KEY_0") != "core.longpaths"
    ):
        snapshot["GIT_CONFIG_VALUE_0"] = "<set>"
    snapshot["core_longpaths"] = _probe_git_core_longpaths()
    return snapshot


def _external_test_runtime_root() -> Path:
    """Mirror the sandbox root that ``tests/conftest`` will use in the child.

    Before: the environment probe needs a path-length estimate for ``tmp_path``.
    During: apply the conftest rule without importing pytest fixtures here.
    After: return the root inside ``PYTEST_SAFE_REHEARSAL_ROOT`` for a
        rehearsal, or the historical in-repository path for a serial run.
    """
    rehearsal_root = os.environ.get("PYTEST_SAFE_REHEARSAL_ROOT", "").strip()
    if rehearsal_root:
        return Path(rehearsal_root).resolve() / "sandbox" / "test_runtime"
    return _PROJECT_ROOT / "tests" / "sandbox" / "test_runtime"


def _collect_environment() -> dict:
    """Collect a snapshot of the machine environment at startup.

    WOT-2026-062e (Pieza A): stdlib-only environment probes for Windows.
    Used as `environment_at_start` in the heartbeat (last-run.json).

    Before: nothing.
    During: queries CIM/WMI for RAM and CPU, counts processes via tasklist,
        and measures spawn latency via 20 subprocess calls.
    After: returns a dict with keys: ram_free_mb, ram_used_pct, process_count,
        cpu_load_pct, foreign_pytest, spawn_ms_mean, probe_cost_s, probe_errors,
        cwd_chars, tmp_base_chars. ``cpu_load_pct`` and ``foreign_pytest`` are real since
        WOT-2026-109a (the CIM query behind the former was always empty).

    Cost measured in L1010: ~1.9 s total; WOT-2026-109a adds ~0.3 s (CPU
    window) plus one process listing (~0.6 s measured on Windows).
    """
    all_errors: list[str] = []
    start = datetime.now(timezone.utc)

    ram_free_mb, _, ram_used_pct, ram_errors = _probe_ram()
    all_errors.extend(ram_errors)

    process_count, proc_errors = _probe_process_count()
    all_errors.extend(proc_errors)

    # WOT-2026-109a: both probes are telemetry; an unexpected exception from
    # either degrades to None + a declared error, never aborts the run.
    try:
        cpu_load_pct, cpu_errors = _probe_cpu_load()
    except Exception as exc:
        cpu_load_pct, cpu_errors = None, [f"cpu_load: {type(exc).__name__}"]
    all_errors.extend(cpu_errors)

    try:
        foreign_pytest, foreign_errors = _probe_foreign_pytest()
    except Exception as exc:
        foreign_pytest, foreign_errors = None, [f"foreign_pytest: {type(exc).__name__}"]
    all_errors.extend(foreign_errors)

    spawn_ms_mean, spawn_errors = _probe_spawn_latency()
    all_errors.extend(spawn_errors)

    elapsed = (datetime.now(timezone.utc) - start).total_seconds()

    return {
        "ram_free_mb": ram_free_mb,
        "ram_used_pct": ram_used_pct,
        "process_count": process_count,
        "cpu_load_pct": cpu_load_pct,
        # WOT-2026-109a: pytest sessions of OTHER runners alive at this moment.
        "foreign_pytest": foreign_pytest,
        "verdict_env": _collect_verdict_env(),
        "spawn_ms_mean": spawn_ms_mean,
        "probe_cost_s": round(elapsed, 3),
        "probe_errors": all_errors if all_errors else [],
        "cwd_chars": len(str(Path.cwd())),
        "tmp_base_chars": len(
            str(_external_test_runtime_root() / f"session_{os.getpid()}" / "factory")
        ),
    }


# ---------------------------------------------------------------------------
# WOT-2026-062e (Pieza B): reconcile dead runs
# ---------------------------------------------------------------------------


def _reconcile_dead_run() -> None:
    """Reconcile a dead run: if last-run.json has status=started with a dead PID,
    mark it aborted and append to run_history BEFORE the new run proceeds.

    WOT-2026-062e (Pieza B): the SO reuses PIDs, so we use a DOUBLE probe
    to confirm the PID is truly dead. If the second probe disagrees we
    label it `assumed_dead`.

    Before: last-run.json may exist with status="started" and exit_code=None.
    During: reads the lock file for the PID, runs is_pid_running twice.
    After: if dead, appends an aborted record to run_history.jsonl and
        overwrites last-run.json with status="aborted".
    """
    if not LAST_RUN_JSON.exists():
        return

    prev = read_json(LAST_RUN_JSON)
    if prev.get("status") != "started":
        return
    if prev.get("exit_code") is not None:
        return

    # The PID comes from the lock file (written by acquire_lock), not from
    # last-run.json. last-run.json may not have a PID field if the process
    # died before writing it.
    lock_pid: int | None = None
    if LOCK_FILE.exists():
        lock_data = read_json(LOCK_FILE)
        lock_pid = int(lock_data.get("pid", 0) or 0)

    if lock_pid and is_pid_running(lock_pid):
        return  # PID is alive -> not dead

    # Double probe: confirm the PID is dead with a second check.
    # The SO reuses PIDs, so we need two probes with a small delay.
    import time as _time

    _time.sleep(0.05)
    still_dead = not is_pid_running(lock_pid) if lock_pid else True

    assumed_dead = not still_dead  # second probe says alive -> recycled

    # Build the aborted record
    aborted_record = {
        "started_at": prev.get("started_at"),
        "finished_at": iso_now(),
        "level": prev.get("level"),
        "args_mode": prev.get("args_mode"),
        "status": "aborted",
        "exit_code": None,
        "passed": None,
        "skipped": None,
        "failed_count": None,
        "errors": None,
        "duration_s": None,
        "top_slowest": [],
        "tested_commit_sha": prev.get("tested_commit_sha"),
        "interpreter_kind": prev.get("interpreter_kind"),
        "reconciled_at": iso_now(),
        "reconciled_reason": "dead_pid" if not assumed_dead else "assumed_dead",
        "lock_pid": lock_pid,
        "assumed_dead": assumed_dead,
        "xdist": prev.get("xdist"),
    }

    # Append to run_history (fail-open)
    with contextlib.suppress(Exception):
        append_run_history(aborted_record)

    # Overwrite last-run.json with the aborted status
    prev["status"] = "aborted"
    prev["reconciled_at"] = iso_now()
    prev["reconciled_reason"] = "dead_pid" if not assumed_dead else "assumed_dead"
    prev["lock_pid"] = lock_pid
    prev["assumed_dead"] = assumed_dead
    write_json(LAST_RUN_JSON, prev)


# ---------------------------------------------------------------------------
# WOT-2026-062e (Pieza C): preflight environment warning (non-blocking)
# ---------------------------------------------------------------------------

# WOT-2026-100h: threshold for cwd prefix length warning.
# 53 is the longest green cwd measured (139/139); anything > 53 enters
# un-certified territory.  >= 94 chars hits the Windows MAX_PATH bug.
_CWD_MAXPATH_WARN_THRESHOLD = 53
TMP_BASE_BUDGET = 130


def _warn_cwd_maxpath(env: dict) -> None:
    """Emit a non-blocking warning when the cwd prefix risks Windows MAX_PATH.

    WOT-2026-100h: when the cwd prefix exceeds 53 characters, the Windows
    MAX_PATH limit (260) can silently break git sandboxes used by tests.
    This warning prints to stderr without changing exit codes or writing
    the last-run stamp.

    Before: *env* dict with an optional ``cwd_chars`` key (int or None).
    During: reads ``env["cwd_chars"]``; if > 53, prints one WARN line
        naming the cause (MAX_PATH), evidence, and remedy.
    After: at most one line on stderr; ``write_json`` is NOT called.
    """
    cwd_chars = env.get("cwd_chars")
    if cwd_chars is None:
        return
    if cwd_chars > _CWD_MAXPATH_WARN_THRESHOLD:
        sys.stderr.write(
            f"[pytest-safe] WARN: prefijo de cwd largo "
            f"({cwd_chars} chars > umbral 53): riesgo de MAX_PATH en los "
            "sandboxes git de los tests. Evidencia medida: <= 53 chars "
            "pasa (139/139), >= 94 chars falla (firma 'remote: error: "
            "unable to write file ... origin.git'); WOT-2026-109d anadio un "
            "segundo punto a 78 chars con OTRA firma ('git worktree add' -> "
            "'Filename too long' en tests/unit/test_check_worktree_topology.py, "
            "arreglado acortando el nombre sintetico del fixture, no el "
            "umbral). Remedio: corre la suite/sello desde un checkout de "
            "prefijo corto (patron Temp\\kilo\\<id>). WARN no bloqueante: no "
            "cambia exit codes.\n"
        )


def _warn_tmp_base_maxpath(env: dict) -> None:
    """Emit a non-blocking warning when the project tmp_path base is too long.

    Before: *env* dict with an optional ``tmp_base_chars`` key.
    During: compares the measured ``tmp_path`` prefix with ``TMP_BASE_BUDGET``
        and writes one warning to stderr when the budget is exceeded.
    After: no state files or exit codes are changed.
    """
    tmp_base_chars = env.get("tmp_base_chars")
    if tmp_base_chars is None or tmp_base_chars <= TMP_BASE_BUDGET:
        return
    sys.stderr.write(
        f"[pytest-safe] WARN: prefijo de tmp_path largo "
        f"({tmp_base_chars} chars > presupuesto {TMP_BASE_BUDGET}): riesgo "
        "de MAX_PATH en los fixtures de tests. WARN no bloqueante: no cambia "
        "exit codes."
        "\n"
    )


def _emit_env_preflight(env: dict) -> None:
    """Print non-blocking warnings for RAM and path prefix lengths.

    WOT-2026-062e (Pieza C): RAM threshold is NOT barrido (separate ticket).
    WOT-2026-100h: cwd prefix warning when its length exceeds the MAX_PATH
        heuristic threshold. WOT-2026-109f: tmp_path prefix warning when its
        measured length exceeds ``TMP_BASE_BUDGET``.

    Before: *env* dict with at least *ram_free_mb* and optionally *cwd_chars*.
    During: checks RAM below 2 GB, cwd prefix above 53 chars, and tmp_path
        prefix above 130 chars; prints WARNs to stderr (paths) or stdout (RAM).
    After: at most three lines emitted; neither changes exit codes or state files.
    """
    ram_free = env.get("ram_free_mb")
    if ram_free is not None and ram_free < 2048:
        print(
            f"[pytest-safe] WARN: RAM libre baja ({ram_free:.0f} MB). "
            "La suite puede ser mas lenta de lo normal."
        )
    _warn_cwd_maxpath(env)
    _warn_tmp_base_maxpath(env)


def write_json(path: Path, payload: dict, fsync: bool = False) -> None:
    """Write JSON to *path*.

    WOT-2026-062e (Pieza A): when *fsync* is True, an explicit fsync is issued
    after writing so that the data hits disk even if the process is killed
    immediately afterwards (e.g. OOM / TerminateProcess).  This is critical
    for the heartbeat that *must* persist because downstream consumers
    (reconciliation, stale-lock detection) depend on it.
    """
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    if fsync:
        fd = os.open(str(path), os.O_RDWR)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def acquire_lock(force_unlock: bool = False) -> dict:
    ensure_runtime_dir()

    if LOCK_FILE.exists():
        stale = True
        lock_data = read_json(LOCK_FILE)
        lock_pid = int(lock_data.get("pid", 0) or 0)
        if is_pid_running(lock_pid):
            stale = False
        if not stale and not force_unlock:
            raise RuntimeError(
                f"Ya hay un pytest activo (pid={lock_pid}). "
                f"Si estas seguro de que es stale, usa --force-unlock."
            )
        LOCK_FILE.unlink(missing_ok=True)

    payload = {
        "pid": os.getpid(),
        "started_at": iso_now(),
        "cwd": str(PROJECT_ROOT),
    }
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
    except Exception:
        LOCK_FILE.unlink(missing_ok=True)
        raise
    return payload


def release_lock() -> None:
    LOCK_FILE.unlink(missing_ok=True)


@dataclasses.dataclass(frozen=True)
class CrossWorktreeHolder:
    """Payload of a live (or just-written) cross-worktree lock."""

    pid: int
    started_at: str
    worktree: str
    cwd: str
    level: str | None = None
    mode: str | None = None


@dataclasses.dataclass(frozen=True)
class RelevoHolder:
    """Payload of a coordinator handoff marker."""

    pid: int
    started_at: str
    phase: str
    worktree: str = ""


@dataclasses.dataclass(frozen=True)
class CrossWorktreeLockResult:
    """Structured result of a cross-worktree lock attempt.

    WOT-2026 (coordinacion cross-worktree), punto 1 del contrato corregido
    tras el bucle DESIGN_REVIEW de `propuesta_coordinacion_suites_crossworktree.md`:
    el contrato de retorno debe ser un objeto estructurado, nunca un booleano
    ni una excepcion silenciosa, para que el caller pueda construir la
    decision de UX sin re-leer el lock file a mano.
    """

    acquired: bool
    holder: CrossWorktreeHolder | None = None
    relevo_holder: RelevoHolder | None = None
    forced_relevo_override: dict | None = None
    mode: str = "pendiente"


def _normalize_worktree(path: object) -> str:
    return str(Path(str(path)).resolve())


def _read_cross_worktree_holder(lock_file: Path) -> CrossWorktreeHolder:
    data = read_json(lock_file)
    return CrossWorktreeHolder(
        pid=int(data.get("pid", 0) or 0),
        started_at=str(data.get("started_at", "")),
        worktree=str(data.get("worktree", "")),
        cwd=str(data.get("cwd", "")),
        level=data.get("level"),
        mode=data.get("mode") if isinstance(data.get("mode"), str) else None,
    )


def is_suite_lock_blocking(holder: CrossWorktreeHolder) -> bool:
    """Return whether a cross-worktree payload must block coordinator work."""
    return holder.level is None or holder.level == "all"


def _read_relevo_holder(lock_file: Path) -> RelevoHolder:
    data = read_json(lock_file)
    return RelevoHolder(
        pid=int(data.get("pid", 0) or 0),
        started_at=str(data.get("started_at", data.get("ts", ""))),
        phase=str(data.get("phase", data.get("operation", ""))),
        worktree=str(data.get("worktree", "")),
    )


def read_live_cross_worktree_holder(lock_file: Path) -> CrossWorktreeHolder | None:
    """Read a shared suite lock and remove it only when its PID is stale."""
    path = Path(lock_file).resolve()
    if not path.exists():
        return None
    holder = _read_cross_worktree_holder(path)
    if is_pid_running(holder.pid):
        return holder
    path.unlink(missing_ok=True)
    return None


def read_live_relevo_holder(lock_file: Path) -> RelevoHolder | None:
    """Read a handoff marker and apply the suite lock's stale-PID policy."""
    path = Path(lock_file).resolve()
    if not path.exists():
        return None
    holder = _read_relevo_holder(path)
    if is_pid_running(holder.pid):
        return holder
    path.unlink(missing_ok=True)
    return None


def build_override(motivo: str, actor: str) -> dict:
    """Build the fixed, auditable override payload required by the ticket."""
    cleaned = motivo.strip()
    if not cleaned:
        raise ValueError("el motivo del override no puede estar vacio")
    return {"motivo": cleaned, "actor": actor, "ts": iso_now()}


def _lock_recovery_try(handle) -> None:
    """Try to take the non-blocking recovery lock.

    Before: ``handle`` is an open permanent recovery-marker file.
    During: lock byte zero with the platform advisory primitive without waiting.
    After: return with the lock held, or raise ``OSError`` when it is occupied.
    """
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _lock_recovery_release(handle) -> None:
    """Release the recovery lock held on an open marker file.

    Before: ``handle`` holds the recovery lock at byte zero.
    During: seek to byte zero and release the platform advisory lock.
    After: the recovery lock is released, or the platform error is propagated.
    """
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _reclaim_relevo_suite_mutex(
    path: Path, first_text: str | None, first_pid: int
) -> tuple[str, PermissionError | None]:
    """Reread and conditionally unlink a stale marker under recovery locking.

    Before: an acquisition attempt has observed a marker eligible for recovery.
    During: take the permanent sibling recovery lock, reread, and unlink only unchanged content.
    After: return removed, changed, busy, or denied without deleting a changed marker.
    """
    recovery_path = path.with_name(path.name + ".recover")
    try:
        handle = recovery_path.open("a+b")
    except PermissionError as exc:
        return "denied", exc
    try:
        try:
            _lock_recovery_try(handle)
        except OSError:
            return "busy", None
        try:
            present, second_text, second_pid = _read_relevo_suite_mutex(path)
            if not present or second_text != first_text or second_pid != first_pid:
                return "changed", None
            try:
                path.unlink(missing_ok=True)
            except PermissionError as exc:
                return "denied", exc
            return "removed", None
        finally:
            with contextlib.suppress(OSError):
                _lock_recovery_release(handle)
    finally:
        handle.close()


def _relevo_reclaim_outcome(
    action: str, error: PermissionError | None, blank: int, denied: int
) -> tuple[str, int, int, PermissionError | None]:
    """Translate a reclaim action into the next step and the two streaks.

    Before: ``_reclaim_relevo_suite_mutex`` returned its action and optional error.
    During: count only a denial; a busy lock keeps the blank streak.
    After: return the next action, both streaks, and the error only for a denial.
    """
    if action == "removed":
        return "retry", 0, 0, None
    if action == "denied":
        return "wait", blank, denied + 1, error
    if action == "busy":
        return "wait", blank, 0, None
    return "wait", 0, 0, None


def _existing_relevo_suite_attempt(
    path: Path,
    blank: int,
    denied: int,
) -> tuple[str, int, int, PermissionError | None]:
    """Process one existing relevo marker and update its two streaks.

    Before: the atomic create already reported that the marker exists.
    During: handle missing, valid, dead, and no-PID content with the required reread.
    After: return the next action, updated streaks, and an error only for denied deletion.
    """
    present, first_text, pid = _read_relevo_suite_mutex(path)
    if not present:
        return "wait", 0, 0, None
    if pid:
        blank = 0
        if is_pid_running(pid):
            return "wait", blank, 0, None
        time.sleep(0.05)
        if is_pid_running(pid):
            return "wait", blank, 0, None
        action, error = _reclaim_relevo_suite_mutex(path, first_text, pid)
        return _relevo_reclaim_outcome(action, error, blank, denied)
    blank += 1
    if blank < RELEVO_MUTEX_STREAK:
        return "wait", blank, 0, None
    action, error = _reclaim_relevo_suite_mutex(path, first_text, pid)
    return _relevo_reclaim_outcome(action, error, blank, denied)


def acquire_relevo_suite_mutex(mutex_file: Path) -> bool:
    """Acquire the short-lived atomic suite/handoff coordination mutex.

    Before: the mutex can be absent, permission-denied, or owned by a live, dead, or partial writer.
    During: track ten-attempt permission and unreadable-marker streaks, and reread before unlinking.
    After: return True on acquisition, False after ordinary contention, or raise the final PermissionError streak.
    """
    path = Path(mutex_file).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    denied = 0
    blank = 0
    last_denied: PermissionError | None = None
    for _attempt in range(20):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except PermissionError as exc:
            denied += 1
            last_denied = exc
            blank = 0
            time.sleep(0.05)
            continue
        except FileExistsError:
            action, blank, denied, error = _existing_relevo_suite_attempt(
                path, blank, denied
            )
            if error is not None:
                last_denied = error
            if action == "retry":
                continue
            time.sleep(0.05)
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "started_at": iso_now()}, handle)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return True
    if denied >= RELEVO_MUTEX_STREAK and last_denied is not None:
        raise last_denied
    return False


def release_relevo_suite_mutex(mutex_file: Path) -> None:
    """Release the mutex only when this process owns its PID marker.

    Before: the marker may disappear, be unreadable, or belong to another process.
    During: reread before every unlink and retry PermissionError for up to twenty attempts.
    After: remove only a marker that still names this process, or raise a persistent permission error.
    """
    path = Path(mutex_file).resolve()
    for attempt in range(20):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)
            continue
        except UnicodeError:
            return
        except OSError:
            raise
        pid = _relevo_mutex_pid(text)
        if pid != os.getpid():
            return
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)
            continue
        return


CROSS_WORKTREE_MODE_PENDING = "pendiente"
CROSS_WORKTREE_MODE_FOCAL = "focal"
CROSS_WORKTREE_MODE_SUITE = "suite"


def _effective_cross_worktree_mode(level: str) -> str:
    """Return the stable mode represented by an acquired level.

    Before: ``level`` is the caller's requested pytest lane.
    During: classify the canonical ``all`` lane separately from focal lanes.
    After: return ``suite`` for the canonical lane and ``focal`` otherwise.
    """
    return CROSS_WORKTREE_MODE_SUITE if level == "all" else CROSS_WORKTREE_MODE_FOCAL


def acquire_cross_worktree_lock(
    *, level: str = "unit", force_relevo: str | None = None
) -> CrossWorktreeLockResult:
    """Acquire the lock shared across ALL worktrees of this repo (via the
    common ``.git`` dir), coordinating the canonical suite across sessions
    that each operate their own `.agent/` checkout.

    Before: no assumption about lock state.
    During: reads any existing lock payload from CROSS_WORKTREE_LOCK_FILE and
    checks liveness via `is_pid_running()` -- the SAME fail-safe criterion as
    the existing intra-checkout lock (any doubt -> treated as alive, never
    broken). A live lock recorded by THIS SAME worktree is never reported as
    a cross-worktree conflict (punto 4 del contrato: esa colision la gobierna
    ya el lock intra-checkout existente, `acquire_lock()`).
    After: if no live lock from a DIFFERENT worktree exists, writes our own
    payload atomically (``O_CREAT|O_EXCL``) and returns ``acquired=True``.
    If a live lock from a different worktree exists, returns
    ``acquired=False`` with ``holder`` populated and writes nothing -- the
    caller (``ensure_cross_worktree_slot``) decides the UX (wait / force /
    fail-closed).
    """
    lock_dir = CROSS_WORKTREE_LOCK_DIR.resolve()
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = CROSS_WORKTREE_LOCK_FILE.resolve()
    own_worktree = _normalize_worktree(PROJECT_ROOT)
    mutex = RELEVO_SUITE_MUTEX.resolve()
    if not acquire_relevo_suite_mutex(mutex):
        return CrossWorktreeLockResult(
            acquired=False,
            relevo_holder=RelevoHolder(os.getpid(), "", "mutex"),
            mode=CROSS_WORKTREE_MODE_PENDING,
        )
    try:
        relevo_holder = read_live_relevo_holder(RELEVO_LOCK_FILE.resolve())
        forced_override = None
        if relevo_holder is not None:
            if force_relevo is None:
                return CrossWorktreeLockResult(
                    acquired=False,
                    relevo_holder=relevo_holder,
                    mode=CROSS_WORKTREE_MODE_PENDING,
                )
            forced_override = build_override(
                force_relevo,
                os.environ.get("USERNAME") or os.environ.get("USER") or "unknown",
            )

        if lock_file.exists():
            holder = _read_cross_worktree_holder(lock_file)
            if is_pid_running(holder.pid):
                if holder.worktree != own_worktree:
                    return CrossWorktreeLockResult(
                        acquired=False,
                        holder=holder,
                        relevo_holder=relevo_holder,
                        forced_relevo_override=forced_override,
                        mode=CROSS_WORKTREE_MODE_PENDING,
                    )
                # Same worktree holding it already (re-entrant call, or the
                # intra-checkout lock already governs this case): clear it and
                # fall through to re-write our own payload below.
                lock_file.unlink(missing_ok=True)
            else:
                # Unambiguously dead PID: same stale criterion as the existing
                # intra-checkout lock, never a weaker one.
                lock_file.unlink(missing_ok=True)

        payload = {
            "pid": os.getpid(),
            "started_at": iso_now(),
            "cwd": str(PROJECT_ROOT),
            "worktree": own_worktree,
            "level": level,
            "mode": _effective_cross_worktree_mode(level),
        }
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # The mutex should make this unreachable, but fail closed if an
            # external writer violates the protocol.
            return CrossWorktreeLockResult(
                acquired=False,
                holder=_read_cross_worktree_holder(lock_file),
                mode=CROSS_WORKTREE_MODE_PENDING,
            )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False)
        except Exception:
            lock_file.unlink(missing_ok=True)
            raise
        return CrossWorktreeLockResult(
            acquired=True,
            relevo_holder=relevo_holder,
            forced_relevo_override=forced_override,
            mode=_effective_cross_worktree_mode(level),
        )
    finally:
        release_relevo_suite_mutex(mutex)


def release_cross_worktree_lock() -> None:
    """Release the cross-worktree lock, but ONLY if this process owns it.

    WOT-2026 (coordinacion cross-worktree), punto 3 del contrato corregido
    (codex, Fase C del bucle): verifica ownership por pid ANTES de borrar,
    para que una ejecucion parcial, un --force-unlock o una carrera no borre
    el lock de OTRA sesion/worktree.

    Before: may or may not hold the lock (acquire_cross_worktree_lock() may
    have returned acquired=False, in which case we never held it).
    During: reads the recorded pid; if it does not match our own, this is a
    no-op.
    After: our own lock file is removed; a foreign lock is left untouched.
    """
    lock_file = CROSS_WORKTREE_LOCK_FILE.resolve()
    if not lock_file.exists():
        return
    data = read_json(lock_file)
    if int(data.get("pid", 0) or 0) != os.getpid():
        return
    lock_file.unlink(missing_ok=True)


def _describe_cross_worktree_conflict(holder: CrossWorktreeHolder) -> str:
    holder_level = holder.level or "desconocido"
    run_kind = f"corrida pytest de nivel {holder_level}"
    if holder.level == "all":
        run_kind += " (Suite canonica)"
    return (
        f"{run_kind} ya en vuelo en OTRO worktree: pid={holder.pid}, "
        f"worktree={holder.worktree}, desde={holder.started_at}. Usa "
        f"--wait-lock <segundos> para esperar, o --force-parallel para "
        f"ignorar el lock y continuar en paralelo (riesgo de colision de "
        f"CPU/RAM declarado, nunca borra el lock ajeno)."
    )


@contextlib.contextmanager
def _cross_worktree_admission_lock(lock_path: Path) -> Iterator[None]:
    """Serialize admission-registry writers with a portable OS file lock.

    Before: ``lock_path`` identifies the sibling lock file for the registry.
    During: hold one fixed byte with ``msvcrt`` on Windows or ``flock`` on
        POSIX, so concurrent processes cannot interleave or lose JSONL rows.
    After: release the advisory lock and close the descriptor.
    """
    handle = lock_path.open("a+b")
    try:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _append_cross_worktree_admission(
    *,
    level: str,
    mode: str,
    wait_s: float,
    outcome: str,
    force_parallel: bool,
    holder_level: str | None,
) -> None:
    """Append one P2 admission row without affecting the pytest result.

    Before: the slot attempt has a final outcome among acquired, override, or
        timeout, plus its conflict metadata.
    During: write only the PII-safe whitelist under the portable file lock.
    After: leave one JSONL row, or silently degrade if telemetry is unavailable.
    """
    try:
        path = Path(CROSS_WORKTREE_ADMISSION_JSONL).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "recorded_at": iso_now(),
            "level": level,
            "mode": mode or CROSS_WORKTREE_MODE_PENDING,
            "wait_s": round(max(0.0, float(wait_s)), 3),
            "outcome": outcome,
            "force_parallel": bool(force_parallel),
            "holder_level": holder_level,
        }
        lock_path = path.with_name(path.name + ".lock")
        with (
            _cross_worktree_admission_lock(lock_path),
            path.open("a", encoding="utf-8", newline="\n") as handle,
        ):
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:  # noqa: S110 - admission telemetry is fail-open
        pass


def ensure_cross_worktree_slot(
    force_parallel: bool,
    wait_lock: int | None,
    *,
    level: str = "unit",
    force_relevo: str | None = None,
) -> tuple[int | None, CrossWorktreeLockResult]:
    """Acquire (or explicitly bypass) the cross-worktree suite slot.

    WOT-2026 (coordinacion cross-worktree), punto 2 del contrato corregido
    (deepseek, Fase C del bucle): el comportamiento POR DEFECTO ante un lock
    vivo de OTRO worktree no puede ser "decide el caller" en abstracto -- si
    no se pasa ningun flag, esta funcion hace fallar la corrida (fail-closed)
    con EX_TEMPFAIL en vez de lanzar la suite silenciosamente en paralelo.

    Before: CLI flags ya resueltos (`--force-parallel`, `--wait-lock`).
    During: intenta `acquire_cross_worktree_lock()`. Si hay conflicto:
    - `--wait-lock N`: reintenta cada <=10s hasta agotar N segundos, tambien
      ante un relevo de coordinadora o el mutex breve que comparten.
    - `--force-parallel`: imprime el riesgo declarado y continua SIN
      sostener el lock (nunca escribe sobre el lock ajeno).
    - ninguno de los dos: imprime el diagnostico y falla cerrado.
    After: devuelve `(exit_code_or_None, lock_result)`. `exit_code` es None
    cuando el caller debe continuar; en ese caso `lock_result.acquired`
    distingue si de verdad sostenemos el lock (False cuando
    `--force-parallel` bypasseo un conflicto real sin adquirirlo).
    """
    started_wait = time.monotonic()
    deadline = started_wait + wait_lock if wait_lock else None
    while True:
        if level == "unit" and force_relevo is None:
            result = acquire_cross_worktree_lock()
        else:
            result = acquire_cross_worktree_lock(level=level, force_relevo=force_relevo)
        if result.relevo_holder is not None and result.forced_relevo_override is None:
            if deadline is not None and time.monotonic() < deadline:
                print(
                    "[run_pytest_safe] Esperando fin del relevo de coordinadora... "
                    f"pid={result.relevo_holder.pid}, "
                    f"fase={result.relevo_holder.phase}"
                )
                time.sleep(min(10.0, max(1.0, deadline - time.monotonic())))
                continue
            print(
                f"[run_pytest_safe] FALLO CERRADO (exit {EX_RELEVO_IN_PROGRESS}): "
                "relevo de coordinadora en curso: "
                f"pid={result.relevo_holder.pid}, fase={result.relevo_holder.phase}. "
                'Usa --force-relevo "<motivo>" solo con una razon operativa.',
                file=sys.stderr,
            )
            return EX_RELEVO_IN_PROGRESS, result
        if result.acquired or result.holder is None:
            _append_cross_worktree_admission(
                level=level,
                mode=result.mode,
                wait_s=time.monotonic() - started_wait,
                outcome="adquirido",
                force_parallel=force_parallel,
                holder_level=None,
            )
            return None, result
        if force_parallel:
            _append_cross_worktree_admission(
                level=level,
                mode=result.mode,
                wait_s=time.monotonic() - started_wait,
                outcome="override",
                force_parallel=force_parallel,
                holder_level=result.holder.level if result.holder else None,
            )
            print(
                "[run_pytest_safe] AVISO --force-parallel: "
                + _describe_cross_worktree_conflict(result.holder)
                + " Continuando en paralelo de todos modos."
            )
            return None, result
        if deadline is not None and time.monotonic() < deadline:
            print(
                "[run_pytest_safe] Esperando lock cross-worktree... "
                + _describe_cross_worktree_conflict(result.holder)
            )
            time.sleep(min(10.0, max(1.0, deadline - time.monotonic())))
            continue
        print(
            f"[run_pytest_safe] FALLO CERRADO (exit {EX_TEMPFAIL}): "
            + _describe_cross_worktree_conflict(result.holder),
            file=sys.stderr,
        )
        _append_cross_worktree_admission(
            level=level,
            mode=result.mode,
            wait_s=time.monotonic() - started_wait,
            outcome="timeout",
            force_parallel=force_parallel,
            holder_level=result.holder.level if result.holder else None,
        )
        return EX_TEMPFAIL, result


def iter_project_temp_dirs() -> Iterable[Path]:
    for entry in PROJECT_ROOT.iterdir():
        if not entry.is_dir():
            continue
        if entry.name in {".pytest_tmp", "_pytest_tmp"} or entry.name.startswith(
            "_pytest_tmp_"
        ):
            yield entry


def remove_tree(path: Path) -> tuple[bool, str]:
    try:
        shutil.rmtree(path)
        return True, ""
    except FileNotFoundError:
        return True, ""
    except Exception as exc:
        return False, str(exc)


def cleanup_known_temp_dirs() -> dict:
    removed: list[str] = []
    failed: list[dict[str, str]] = []

    for path in iter_project_temp_dirs():
        ok, error = remove_tree(path)
        if ok:
            removed.append(path.name)
        else:
            failed.append({"path": str(path), "error": error})

    return {"removed": removed, "failed": failed}


def path_is_accessible(path: Path) -> bool:
    try:
        with os.scandir(path) as iterator:
            for _ in iterator:
                break
        return True
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return False


_RECURSIVE_SCAN_OMISSIONS: list[dict[str, str]] = []


def _record_recursive_scan_omission(scan: str, path: Path, error: OSError) -> None:
    """Record one inaccessible path skipped by a tolerant recursive scan.

    Before: a recursive scan is about to cross an inaccessible path.
    During: store the scan name, POSIX-normalized path, and exception detail.
    After: the omission is available to the focused test and diagnostics.
    """
    _RECURSIVE_SCAN_OMISSIONS.append(
        {
            "scan": scan,
            "path": path.as_posix(),
            "reason": f"{type(error).__name__}: {error}",
        }
    )


def get_recursive_scan_omissions() -> tuple[dict[str, str], ...]:
    """Return the omissions recorded by the most recent tolerant scan.

    Before: a caller needs to audit whether a recursive scan skipped entries.
    During: copy the internal records so callers cannot mutate scan state.
    After: return an empty tuple for a clean scan or one record per omission.
    """
    return tuple(dict(record) for record in _RECURSIVE_SCAN_OMISSIONS)


def _iter_rglob_tolerant(root: Path, pattern: str, *, scan: str) -> Iterator[Path]:
    """Yield recursive matches while tolerating inaccessible directory links.

    Before: ``root`` is a readable directory and ``pattern`` is a pathlib glob.
    During: scan with ``os.scandir``, following readable directory links that
        ``Path.rglob`` traverses while recording and skipping paths whose
        metadata cannot be read.
    After: yield every readable matching path without propagating link errors.
    """
    pending = [root]
    visited: set[str] = set()
    try:
        root_stat = root.stat()
    except OSError as error:
        _record_recursive_scan_omission(scan, root, error)
        return
    del root_stat
    visited.add(os.path.normcase(str(root.resolve())))

    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        target_stat = entry.stat(follow_symlinks=True)
                        if path.match(pattern):
                            yield path
                        if not stat.S_ISDIR(target_stat.st_mode):
                            continue
                        if entry.is_symlink():
                            continue
                        del target_stat
                        identity = os.path.normcase(str(path.resolve()))
                        if identity not in visited:
                            visited.add(identity)
                            pending.append(path)
                    except OSError as error:
                        _record_recursive_scan_omission(scan, path, error)
        except OSError as error:
            _record_recursive_scan_omission(scan, directory, error)


def get_lock_status() -> dict:
    if not LOCK_FILE.exists():
        return {"present": False}

    lock_data = read_json(LOCK_FILE)
    lock_pid = int(lock_data.get("pid", 0) or 0)
    return {
        "present": True,
        "pid": lock_pid,
        "active": is_pid_running(lock_pid),
        "data": lock_data,
    }


def get_temp_dir_status() -> list[dict[str, object]]:
    return [
        {
            "path": str(path),
            "name": path.name,
            "accessible": path_is_accessible(path),
        }
        for path in sorted(iter_project_temp_dirs())
    ]


def build_status_payload() -> dict:
    return {
        "project_root": str(PROJECT_ROOT),
        "runtime_dir": str(RUNTIME_DIR),
        "lock": get_lock_status(),
        "temp_dirs": get_temp_dir_status(),
        "last_run": read_json(LAST_RUN_JSON),
    }


def print_status(payload: dict) -> None:
    print("Estado pytest-safe")
    print(f"Proyecto: {payload['project_root']}")
    print(f"Runtime: {payload['runtime_dir']}")

    lock = payload["lock"]
    if lock["present"]:
        state = "activo" if lock["active"] else "stale"
        print(f"Lock: {state} (pid={lock['pid']})")
    else:
        print("Lock: libre")

    temp_dirs = payload["temp_dirs"]
    if temp_dirs:
        print(f"Temporales detectados: {len(temp_dirs)}")
        for item in temp_dirs:
            state = "accesible" if item["accessible"] else "bloqueado"
            print(f"- {item['name']}: {state}")
    else:
        print("Temporales detectados: 0")

    last_run = payload["last_run"]
    if last_run:
        level_info = last_run.get("level", "n/a")
        print(
            "Ultimo run: "
            f"{last_run.get('started_at', 'desconocido')} | "
            f"level={level_info} | "
            f"status={last_run.get('status', 'desconocido')} | "
            f"exit={last_run.get('exit_code', 'n/a')}"
        )
    else:
        print("Ultimo run: sin registro")


def make_run_dir() -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = Path(tempfile.gettempdir()) / "pytest-safe"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"run-{stamp}-{os.getpid()}"


class PytestProbeError(RuntimeError):
    """Signal that pytest could not be confirmed for an interpreter.

    Before: the probe has returned a non-present state.
    During: stores the diagnostic detail as a RuntimeError message.
    After: callers can distinguish an unconfirmed probe from pytest absence.
    """


PYTEST_PROBE_TIMEOUTS_S = (5, 60)
PYTEST_PROBE_MISSING_RC = 86


@dataclasses.dataclass(frozen=True)
class PytestProbe:
    """Represent the three possible outcomes of the pytest probe.

    Before: a target interpreter is available for probing.
    During: stores the state, diagnostic detail and applicable cause.
    After: exposes an immutable probe result without raising.
    """

    state: str
    detail: str
    cause: str | None


def probe_pytest_state(interpreter: str) -> PytestProbe:
    """Probe whether *interpreter* can import pytest without raising.

    Before: `interpreter` is the target test-interpreter path.
    During: runs the import probe with the configured timeout and retries once
        only after a timeout.
    After: returns a classified immutable result; never raises.
    """

    probe_code = (
        "try:\n"
        "    import pytest\n"
        "except ModuleNotFoundError as exc:\n"
        "    if exc.name == 'pytest':\n"
        f"        raise SystemExit({PYTEST_PROBE_MISSING_RC})\n"
        "    raise\n"
    )
    for timeout in PYTEST_PROBE_TIMEOUTS_S:
        try:
            result = subprocess.run(  # noqa: S603
                [interpreter, "-c", probe_code],
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            continue
        except Exception as exc:
            return PytestProbe(
                "sin_confirmar",
                f"pytest no confirmado en {interpreter}: no se pudo arrancar: {exc}",
                "no_arranca",
            )

        if result.returncode == 0:
            return PytestProbe("presente", f"pytest presente en {interpreter}", None)
        if result.returncode == PYTEST_PROBE_MISSING_RC:
            return PytestProbe("ausente", f"pytest ausente en {interpreter}", None)
        stderr = result.stderr
        if isinstance(stderr, bytes):
            stderr_text = stderr.decode("utf-8", errors="replace")
        else:
            stderr_text = str(stderr or "")
        return PytestProbe(
            "sin_confirmar",
            f"pytest no confirmado en {interpreter}: rc={result.returncode}; "
            f"stderr final: {stderr_text[-500:]}",
            "rc",
        )

    return PytestProbe(
        "sin_confirmar",
        f"pytest no confirmado en {interpreter}: vencieron los topes "
        f"configurados de {PYTEST_PROBE_TIMEOUTS_S[0]} y "
        f"{PYTEST_PROBE_TIMEOUTS_S[1]} segundos",
        "tope",
    )


def probe_pytest(interpreter: str) -> bool:
    """Return True only when *interpreter* is confirmed to import pytest.

    WOT-2026-014b: runner-detection seam. Runs a fast subprocess against the
    TARGET test interpreter (not the current process), so a destination whose
    .venv has no pytest is detected independently of the motor environment.

    Before: interpreter is the resolved test-interpreter path (string).
    During: delegates to `probe_pytest_state` and keeps its boolean seam.
    After: returns True only for state ``presente``; returns False otherwise,
        without raising.
    """
    return probe_pytest_state(interpreter).state == "presente"


def select_test_runner(
    interpreter: str,
    pytest_args: list[str],
    xdist_flags: list[str],
    run_dir: Path,
    *,
    test_dir: str = "tests",
    _probe: bool | None = None,
) -> tuple[list[str], str]:
    """Build the subprocess command for the resolved *interpreter*.

    WOT-2026-014b: testable command-selection seam. Probes whether the target
    interpreter has pytest; falls back to python -m unittest discover only
    when the probe confirms pytest is absent.

    Before: interpreter is the resolved test-interpreter string; pytest_args
        and xdist_flags are the already-normalized pytest argument lists;
        run_dir is the per-run temp directory Path; test_dir is the directory
        to pass to unittest discover -s; _probe overrides the pytest
        probe result (test seam only -- do NOT use in production code).
    During: calls probe_pytest_state(interpreter) unless _probe is supplied.
        pytest branch: builds the command and injects --durations=0 so the
            per-run last-run.log always carries pytest's FULL durations table
            for timing telemetry (WOT-2026-021t; WOT-2026-109a widened it from
            the top 25 rows so run_history can aggregate time per FILE; the
            console echo stays capped at 25 rows, see
            ``_cap_durations_table_echo``). The table is advisory only -- it
            is emitted before the summary and never matches the ^FAILED/^ERROR
            parser in stream_pytest. Reliable under --level all (serial);
            approximate under the xdist unit-subset (durations are aggregated
            per worker).
        unittest branch: omits xdist_flags (incompatible) and basetemp;
            passes -s <test_dir> to unittest discover.
    After: returns (command, runner) where runner is "pytest" or "unittest";
        raises PytestProbeError when the real probe cannot confirm a state.
        last-run.json callers may record the runner field for
        observability without changing the gate-required fields.
    """
    if _probe is None:
        probe = probe_pytest_state(interpreter)
        if probe.state == "sin_confirmar":
            raise PytestProbeError(probe.detail)
        has_pytest = probe.state == "presente"
    else:
        has_pytest = _probe

    if has_pytest:
        # --durations=0 goes BEFORE *pytest_args so an explicit user
        # --durations (after `--`) wins via argparse last-wins.
        command = [
            interpreter,
            "-m",
            "pytest",
            *xdist_flags,
            "--durations=0",
            "--override-ini=junit_family=legacy",
            f"--junitxml={run_dir / 'junit.xml'}",
            *pytest_args,
            f"--basetemp={run_dir}",
        ]
        return command, "pytest"

    # WOT-2026-041h (RAMA 1): say WHY we are degrading. Without this the run
    # only ever printed "NO TESTS RAN", which reads as "this repo has no
    # tests" instead of "this interpreter is incomplete".
    print(incomplete_interpreter_diagnostic(interpreter), file=sys.stderr)

    # Fallback: unittest discover (ignores xdist_flags and basetemp --
    # neither is meaningful for unittest).
    command = [
        interpreter,
        "-m",
        "unittest",
        "discover",
        "-s",
        test_dir,
    ]
    return command, "unittest"


def _xdist_measurement_from_command(command: Iterable[object]) -> dict[str, object]:
    """Derive the xdist regime from the command actually handed to pytest.

    Before: ``command`` is the fully assembled child command from
        :func:`select_test_runner`.
    During: parse ``-n``/``--numprocesses`` and ``--dist`` in their split or
        equals forms without consulting a requested-options constant.
    After: return the regime that the measurement can prove from the launch
        line; a missing ``-n`` is therefore serial rather than claimed as
        parallel.
    """
    tokens = [str(value) for value in command]
    requested_value: str | None = None
    dist = "serial"
    for index, option in enumerate(tokens):
        if option in {"-n", "--numprocesses"} and index + 1 < len(tokens):
            requested_value = tokens[index + 1]
        elif option.startswith("--numprocesses="):
            requested_value = option.split("=", 1)[1]
        elif option == "--dist" and index + 1 < len(tokens):
            dist = tokens[index + 1]
        elif option.startswith("--dist="):
            dist = option.split("=", 1)[1]
    workers: int | None
    try:
        workers = int(requested_value) if requested_value is not None else None
    except (TypeError, ValueError):
        workers = None
    return {
        "requested": requested_value is not None,
        "requested_value": requested_value,
        "enabled": workers is not None and workers >= 2,
        "workers": workers,
        "dist": dist,
    }


def _print_console_safe(line: str) -> None:
    """Print one line; a console that cannot encode it gets an ASCII rendering."""
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"))


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Terminate a pytest process and all descendants without touching siblings.

    Before: ``process`` is the coordinator child launched for one runner
        invocation.
    During: use the platform process-tree primitive and then wait briefly for
        the coordinator to exit.
    After: no descendant of ``process.pid`` is intentionally left alive; all
        failures are contained so cancellation can still return its evidence.
    """
    try:
        if os.name == "nt":
            subprocess.run(  # noqa: S603
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],  # noqa: S607
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (OSError, ValueError):
        with contextlib.suppress(Exception):
            process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        process.wait(timeout=10)


_PYTEST_CONTROL_ENV = (
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
)
# Inherited pytest controls could make a shortened run look complete.


def stream_pytest(  # noqa: C901
    command: list[str],
    *,
    log_path: Path | None = None,
    env_overrides: dict[str, str] | None = None,
    cwd: Path | None = None,
    terminate_tree: bool = False,
) -> tuple[int, list[str], list[str], bool]:
    """Run pytest, stream output, and return (returncode, failed_test_ids,
    error_test_ids, timed_out).

    WOT-2026-017a: parses lines matching ^FAILED\\s+(\\S+) from the stream to
    capture the node-ids of failing tests (stdlib-only, no plugin required).
    WOT-2026-016k: also parses ^ERROR\\s+(\\S+) to capture teardown-crash
    node-ids in a separate list, keeping FAILED != ERROR semantics.
    WOT-2026-077a (Blocker 1): also returns `timed_out`, True iff the
    process was killed after exceeding MAX_RUNTIME_SECONDS (subprocess.
    TimeoutExpired), False on normal completion.
    The child environment excludes pytest control variables so inherited
    options cannot shorten a run.
    Returns the returncode, the list of failed test node-ids, the list of
    error test node-ids (both empty when returncode == 0 or when no matching
    lines appear in the output), and the timed_out flag.
    """
    import re

    lines: list[str] = []
    _failed_re = re.compile(r"^FAILED\s+(\S+)")
    _error_re = re.compile(r"^ERROR\s+(\S+)")

    # WOT-2026-370r: a closed list of names. No credential of the machine
    # reaches a test, and nothing nobody listed can alter a run.
    env = _child_test_env()
    if env_overrides:
        env.update(env_overrides)
    # The list already leaves them out; an override could still bring them back.
    removed_pytest_control = [
        name for name in _PYTEST_CONTROL_ENV if name in env or name in os.environ
    ]
    for name in removed_pytest_control:
        env.pop(name, None)
    if removed_pytest_control:
        print(
            "[pytest-safe] removed pytest control variables: "
            + ", ".join(removed_pytest_control)
            + "; pytest options go after --, where they are recorded."
        )
    # governance loop UNI-7 (2026-10-21): PYTHONUTF8=1 inherited from the
    # parent forces UTF-8 as the default text encoding for every subprocess
    # the pytest child spawns (e.g. a test decoding `tasklist`/PowerShell
    # OEM-codepage output without an explicit encoding), causing spurious
    # UnicodeDecodeError failures unrelated to the code under test (measured:
    # 9 failing -> 0 once PYTHONUTF8 is absent, same HEAD). Pop it
    # unconditionally for the pytest subprocess only. PYTHONIOENCODING is
    # deliberately left untouched here: two independent governance-loop
    # lenses flagged that blindly stripping it could mask a legitimately-set
    # UTF-8 declaration and produce mojibake instead, and that narrower claim
    # was never isolated by measurement.
    env.pop("PYTHONUTF8", None)
    agent_path = str(_PROJECT_ROOT_BOOTSTRAP / ".agent")
    if "PYTHONPATH" in env:
        env["PYTHONPATH"] = f"{agent_path}{os.pathsep}{env['PYTHONPATH']}"
    else:
        env["PYTHONPATH"] = agent_path
    # WOT-2026-T-A1 (VUELO6): activate pytest faulthandler watchdog so the
    # pytest child process dumps a full thread traceback when it hangs
    # internally.  Value kept well below MAX_RUNTIME_SECONDS to avoid
    # false-positives during long test suites but short enough to surface
    # hangs promptly.
    env.setdefault("FAULTHANDLER_WATCHDOG_SECONDS", "60")

    # WOT-2026-040v (Pieza 1): isolate the process tree so a termination of the
    # invoking process does not cascade-kill the runner and pytest together.
    popen_kwargs: dict = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    process = subprocess.Popen(  # noqa: S603
        command,
        cwd=cwd or PROJECT_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        **popen_kwargs,
    )
    try:
        if process.stdout is None:
            raise RuntimeError("pytest subprocess did not expose stdout")
        # WOT-2026-077a (Blocker 1): use process.communicate(timeout=...) to
        # cover the ENTIRE process lifetime (stdout reading + wait) in a single
        # call. The previous pattern (for line in process.stdout: ...;
        # process.wait(timeout=...)) blocked indefinitely on the for-loop when
        # pytest hung without producing new output -- the timeout never fired
        # because the process never reached wait(). communicate() reads ALL
        # output and waits for the process to terminate, both bounded by the
        # same timeout.
        _max_runtime: int | float | None = None
        try:
            _max_runtime = float(os.environ.get("MAX_RUNTIME_SECONDS", "14400"))
        except (ValueError, TypeError):
            _max_runtime = 14400  # 4h default
        timed_out = False
        try:
            stdout_output, _ = process.communicate(timeout=_max_runtime)
        except subprocess.TimeoutExpired:
            timed_out = True
            if terminate_tree:
                _terminate_process_tree(process)
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            returncode = process.returncode
            # Mark the run as "timeout" (not "aborted"): this distinguishes
            # an internal exceedance of the configured time limit from an
            # external process death.
            # WOT-2026-077a (Blocker 1 follow-up): TimeoutExpired.output/
            # .stdout come back None in practice (measured on Windows) even
            # when the child wrote data before hanging -- the exception does
            # not carry the buffered pipe content. Draining stdout with a
            # second, short communicate() AFTER terminate()/kill() retrieves
            # whatever was already buffered (the pipe is closing, so this
            # call returns promptly instead of blocking again). Losing this
            # is exactly the diagnostic (which test was running) this ticket
            # exists to preserve.
            try:
                stdout_output, _ = process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                stdout_output = ""
        else:
            # Normal completion (no TimeoutExpired): stdout contains ALL output.
            returncode = process.returncode

        # Stream output and build lines list for failed/error parsing. Runs
        # for BOTH branches: a timeout still has whatever the drain above
        # recovered, and it must not be discarded (WOT-2026-077a follow-up).
        stdout_output = stdout_output or ""
        all_lines = stdout_output.splitlines()
        lines.extend(all_lines)
        for line in _cap_durations_table_echo(all_lines):
            _print_console_safe(line)
    except KeyboardInterrupt:
        if terminate_tree:
            _terminate_process_tree(process)
        else:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        raise
    finally:
        (log_path or LAST_RUN_LOG).write_text("\n".join(lines), encoding="utf-8")

    failed_ids: list[str] = []
    for line in lines:
        m = _failed_re.match(line.rstrip())
        if m:
            failed_ids.append(m.group(1))

    error_ids: list[str] = []
    for line in lines:
        m = _error_re.match(line.rstrip())
        if m:
            error_ids.append(m.group(1))

    return returncode, failed_ids, error_ids, timed_out


def _junit_node_id(classname: str, name: str, project_root: Path) -> str:
    """Reconstruct a pytest node-id from a legacy JUnit testcase.

    Before: ``classname`` and ``name`` come from one ``<testcase>`` and
        ``project_root`` is the rootdir used by the runner.
    During: resolves the module boundary by checking candidate ``.py`` files
        from the most specific classname prefix to the least specific one.
        Parameter text in ``name`` is never normalized.
    After: returns the pytest node-id for a function, class method,
        parametrized test, or collection error.
    """
    if not classname:
        if name.endswith(".py"):
            return name.replace("\\", "/")
        module_name = name.replace(".", "/")
        return module_name if module_name.endswith(".py") else f"{module_name}.py"

    segments = classname.split(".")
    root = project_root.resolve()
    for prefix_length in range(len(segments), 0, -1):
        candidate = root.joinpath(*segments[:prefix_length]).with_suffix(".py")
        try:
            exists = candidate.is_file()
        except OSError:
            exists = False
        if exists:
            module_id = candidate.relative_to(root).as_posix()
            suffix = [*segments[prefix_length:], name]
            return "::".join([module_id, *suffix])

    module_id = "/".join(segments) + ".py"
    return "::".join([module_id, name]) if name else module_id


_JUNIT_EXCEPTION_RE = re.compile(
    r"^\s*E\s+(?P<tipo>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*:\s*(?P<firma>.*)$"
)
_JUNIT_MESSAGE_RE = re.compile(
    r"(?<![\w.])(?P<tipo>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*:\s*(?P<firma>.+)$"
)


def _junit_failure_detail(element: ElementTree.Element) -> dict[str, str]:
    """Extract the exception type and signature from a JUnit result node.

    Before: ``element`` is a ``failure`` or ``error`` element parsed by
        ``xml.etree.ElementTree``.
    During: examines decoded element text first, then the decoded ``message``
        attribute; collection errors therefore use the traceback body instead
        of pytest's generic ``collection failure`` attribute.
    After: returns a dictionary with string ``tipo`` and ``firma`` fields.
        Missing type information is represented explicitly, never by ``None``.
    """
    body = "".join(element.itertext()).strip()
    message = (element.get("message") or "").strip()
    for line in body.splitlines():
        match = _JUNIT_EXCEPTION_RE.match(line)
        if match:
            return {
                "tipo": match.group("tipo"),
                "firma": match.group("firma").strip() or match.group("tipo"),
            }

    match = _JUNIT_MESSAGE_RE.search(message)
    if match:
        return {
            "tipo": match.group("tipo"),
            "firma": match.group("firma").strip() or match.group("tipo"),
        }

    tipo = "AssertionError" if element.tag == "failure" else "UnknownError"
    return {"tipo": tipo, "firma": message or body or tipo}


def _empty_junit_result() -> dict[str, object]:
    """Return the fail-closed result shape used for an unreadable report.

    Before: no assumptions about the XML file are available.
    During: creates fresh list and dictionary values for one runner invocation.
    After: returns a complete result payload marked ``incomplete``.
    """
    return {
        "failed_test_ids": [],
        "error_test_ids": [],
        "failure_details": {},
        "enumeration_status": "incomplete",
    }


def _parse_junit_report(
    report_path: Path,
    *,
    project_root: Path,
    failed_count: int | None,
    errors: int | None,
) -> dict[str, object]:
    """Parse one ephemeral legacy-JUnit report into runner result fields.

    Before: pytest has finished, ``report_path`` points at its XML output, and
        ``failed_count``/``errors`` are the counts parsed from this run's
        pytest summary line.
    During: parses XML with ElementTree, reconstructs ids from each testcase,
        and compares the enumerated result count with ``failed_count + errors``.
    After: returns failed/error string lists, a parallel details dictionary,
        and ``enumeration_status``; any I/O, XML, or count mismatch is
        fail-closed as ``incomplete`` with empty ids.
    """
    result = _empty_junit_result()
    try:
        root = ElementTree.parse(report_path).getroot()  # noqa: S314 - stdlib XML contract
    except (ElementTree.ParseError, OSError, ValueError):
        return result

    failed_ids: list[str] = []
    error_ids: list[str] = []
    failure_details: dict[str, dict[str, str]] = {}
    for testcase in root.iter("testcase"):
        failure = testcase.find("failure")
        error = testcase.find("error")
        if failure is None and error is None:
            continue
        element = error if error is not None else failure
        if element is None:
            continue
        node_id = _junit_node_id(
            testcase.get("classname", ""),
            testcase.get("name", ""),
            project_root,
        )
        if error is not None:
            error_ids.append(node_id)
        else:
            failed_ids.append(node_id)
        failure_details[node_id] = _junit_failure_detail(element)

    expected = (
        failed_count + errors
        if failed_count is not None and errors is not None
        else None
    )
    if expected is None or expected != len(failed_ids) + len(error_ids):
        return result

    return {
        "failed_test_ids": failed_ids,
        "error_test_ids": error_ids,
        "failure_details": failure_details,
        "enumeration_status": "complete",
    }


_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|skipped|errors?)\b")
_DURATION_RE = re.compile(r"\bin\s+([\d.]+)s\b")
# nodeid captured to end-of-line (not \S+) so parametrized ids with spaces
# (e.g. "test_a[param with space]") are not truncated in top_slowest.
_SLOWEST_ROW_RE = re.compile(r"^([\d.]+)s\s+(setup|call|teardown)\s+(\S.*)$")


def _parse_pytest_summary_line(log_text: str) -> dict:
    """Extract counts + total duration from the pytest summary line.

    e.g. "3757 passed, 47 skipped in 219.73s (0:03:39)" or
    "1 failed, 2 passed, 3 errors in 4.20s". Scans each count token so field
    order does not matter; keeps the LAST matching summary line. Absent line ->
    all-None (never raises).
    """
    result: dict = {
        "passed": None,
        "skipped": None,
        "failed_count": None,
        "errors": None,
        "duration_s": None,
    }
    summary_line = None
    for line in log_text.splitlines():
        stripped = line.strip()
        if " in " in stripped and _COUNT_RE.search(stripped):
            summary_line = stripped
    if not summary_line:
        return result
    for value, label in _COUNT_RE.findall(summary_line):
        n = int(value)
        if label == "passed":
            result["passed"] = n
        elif label == "skipped":
            result["skipped"] = n
        elif label == "failed":
            result["failed_count"] = n
        elif label.startswith("error"):
            result["errors"] = n
    dm = _DURATION_RE.search(summary_line)
    if dm:
        result["duration_s"] = float(dm.group(1))
    return result


def _parse_durations_table(log_text: str) -> list[dict]:
    """Extract the "slowest N durations" table rows (from --durations=25, 021t).

    Rows look like "7.58s teardown tests/unit/test_x.py::test_y" under the
    header "===== slowest N durations =====". Absent table -> [] (never raises).
    """
    rows: list[dict] = []
    in_table = False
    for line in log_text.splitlines():
        stripped = line.strip()
        if "slowest" in stripped and "durations" in stripped:
            in_table = True
            continue
        if not in_table:
            continue
        rm = _SLOWEST_ROW_RE.match(stripped)
        if rm:
            rows.append(
                {
                    "seconds": float(rm.group(1)),
                    "phase": rm.group(2),
                    "nodeid": rm.group(3),
                }
            )
        elif stripped.startswith("="):
            in_table = False  # reached the summary separator; table done
    return rows


DURATIONS_TOP_N = 25
# pytest's own header: "==== slowest 25 durations ====" / "==== slowest durations ====".
_DURATIONS_HEADER_RE = re.compile(r"^=+\s*slowest(?:\s+\d+)?\s+durations\s*=+$")
_DURATIONS_HIDDEN_RE = re.compile(r"\((\d+)\s+durations?\s*<\s*[\d.]+s\s+hidden")


def _cap_durations_table_echo(
    lines: list[str], limit: int = DURATIONS_TOP_N
) -> list[str]:
    """Lines to PRINT: the durations table cut to ``limit`` rows.

    WOT-2026-109a. The log keeps every row (run_history aggregates them) but the
    console must look like the former ``--durations=25`` run, not dump
    thousands of lines into the operator's context. Pure; the caller still
    appends the ORIGINAL lines to the log. Only pytest's exact header shape
    (``=== slowest [N] durations ===``) opens the table, so test output that
    merely mentions "slowest durations" is never truncated.
    """
    out: list[str] = []
    in_table = False
    seen = 0
    omitted = 0
    note = (
        "[pytest-safe] {n} fila(s) de durations omitidas en consola; "
        "completas en last-run.log"
    )
    for line in lines:
        stripped = line.strip()
        if not in_table:
            out.append(line)
            if _DURATIONS_HEADER_RE.match(stripped):
                in_table = True
                seen = 0
                omitted = 0
            continue
        if _SLOWEST_ROW_RE.match(stripped):
            seen += 1
            if seen <= limit:
                out.append(line)
            else:
                omitted += 1
            continue
        if stripped.startswith("="):
            if omitted:
                out.append(note.format(n=omitted))
            in_table = False
        out.append(line)
    if in_table and omitted:
        out.append(note.format(n=omitted))
    return out


def _durations_hidden_count(log_text: str) -> int | None:
    """Rows pytest left out of the table (below its threshold); None if absent."""
    m = _DURATIONS_HIDDEN_RE.search(log_text)
    return int(m.group(1)) if m else None


def aggregate_durations_by_file(
    rows: list[dict], top_n: int | None = None
) -> list[dict]:
    """WOT-2026-109a: sum durations per test FILE.

    Pure. The key is the nodeid up to the first ``::`` (the whole nodeid when it
    has none). Every phase row counts (setup + call + teardown), so a file's
    figure is the time pytest attributed to it, fixtures included. Ties keep
    path order so the output is deterministic. ``top_n`` is an explicit,
    optional presentation limit; the default keeps every file from the
    durations table for complete run-history telemetry.
    """
    totals: dict[str, list] = {}
    for row in rows:
        key = str(row.get("nodeid", "")).split("::", 1)[0]
        acc = totals.setdefault(key, [0.0, 0])
        acc[0] += float(row.get("seconds", 0.0))
        acc[1] += 1
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1][0], kv[0]))
    result = [
        {"file": file, "seconds": round(acc[0], 2), "rows": acc[1]}
        for file, acc in ranked
    ]
    return result if top_n is None else result[:top_n]


def parse_run_metrics(log_text: str) -> dict:
    """WOT-2026-021w: pass/skip/fail counts + duration + top-slowest.

    Pure function over the captured pytest output text (last-run.log). pytest
    does NOT expose these counts programmatically to a stdlib wrapper, so they
    are only available textually. Parsing happens ONCE here (tested in
    isolation) rather than scattered across main(). Every field defaults to
    None / [] when its line is absent (dry-run, aborted collection), so a
    malformed/partial log never raises.

    WOT-2026-109a: ``top_slowest`` keeps the DURATIONS_TOP_N slowest rows even
    though the log now carries the whole table; ``top_files`` aggregates every
    row and file, and ``durations_rows`` / ``durations_covered_s`` /
    ``durations_hidden`` declare how much of the wall the table explains (rows
    under pytest's 5 ms threshold are hidden, so per-file sums are a lower
    bound, never a total).

    Returns a dict with keys: passed, skipped, failed_count, errors,
    duration_s, top_slowest (list of {"seconds", "phase", "nodeid"}), top_files
    (list of {"file", "seconds", "rows"}), durations_rows, durations_covered_s,
    durations_hidden.
    """
    metrics = _parse_pytest_summary_line(log_text or "")
    rows = _parse_durations_table(log_text or "")
    metrics["top_slowest"] = rows[:DURATIONS_TOP_N]
    metrics["top_files"] = aggregate_durations_by_file(rows)
    metrics["durations_rows"] = len(rows)
    metrics["durations_covered_s"] = round(sum(r["seconds"] for r in rows), 2)
    metrics["durations_hidden"] = _durations_hidden_count(log_text or "")
    return metrics


def _xdist_signature(value: object) -> tuple[bool, str, int | None, str | None]:
    """Return the PII-free requested/effective xdist identity.

    Before: *value* is an xdist metadata mapping or ``None``.
    During: keeps only booleans, the worker count, and the known distribution
        enum; file lists and fallback prose never enter the signature.
    After: returns ``(requested, dist, workers, requested_value)`` with serial
        as the conservative default for legacy history rows.
    """
    if not isinstance(value, dict):
        return False, "serial", None, None
    requested = bool(value.get("requested"))
    enabled = bool(value.get("enabled"))
    workers = value.get("workers") if isinstance(value.get("workers"), int) else None
    if isinstance(workers, bool):
        workers = None
    dist = value.get("dist") if isinstance(value.get("dist"), str) else None
    if dist not in {"serial", "loadfile"}:
        dist = "loadfile" if enabled else "serial"
    requested_value = value.get("requested_value")
    if not isinstance(requested_value, (str, type(None))):
        requested_value = None
    return requested, dist, workers, requested_value


def _sanitized_xdist(value: object) -> dict[str, object] | None:
    """Project xdist metadata to a stable, path-free history schema."""
    if not isinstance(value, dict):
        return None
    requested, dist, workers, requested_value = _xdist_signature(value)
    return {
        "requested": requested,
        "requested_value": requested_value,
        "enabled": bool(value.get("enabled")),
        "workers": workers,
        "dist": dist,
    }


def _eta_row_matches(
    row: object,
    level: str,
    args_mode: str,
    expected_xdist: tuple[bool, str, int | None, str | None] | None,
    interpreter_kind: str | None,
) -> bool:
    """Return whether one history row belongs to the ETA comparison window."""
    if not isinstance(row, dict):
        return False
    duration = row.get("duration_s")
    if (
        row.get("status") != "finished"
        or row.get("level") != level
        or row.get("args_mode") != args_mode
        or not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or row.get("failed_count")
        or row.get("errors")
        or row.get("exit_code", 0) != 0
    ):
        return False
    if interpreter_kind is not None and (
        "interpreter_kind" in row and row.get("interpreter_kind") != interpreter_kind
    ):
        return False
    return (
        expected_xdist is None or _xdist_signature(row.get("xdist")) == expected_xdist
    )


def _read_eta_durations(
    path: Path,
    level: str,
    args_mode: str,
    xdist: dict[str, object] | None,
    interpreter_kind: str | None,
) -> list[float]:
    """Read comparable ETA durations, degrading to an empty window on errors."""
    expected_xdist = _xdist_signature(xdist) if xdist is not None else None
    durations: list[float] = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if _eta_row_matches(row, level, args_mode, expected_xdist, interpreter_kind):
            durations.append(float(row["duration_s"]))
    return durations


def _safe_telemetry_component(value: object, fallback: str) -> str:
    """Convert a SHA or run identifier into one safe, non-traversing path part."""
    text = str(value or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", text).strip("._")
    return safe or fallback


def _telemetry_node_id(testcase: ElementTree.Element, project_root: Path) -> str:
    """Before: one result of this run. During: make its path relative, without any
    absolute part. After: the id of the collection, parameter untouched (370t)."""
    node_id, separator, name = _junit_node_id(
        testcase.get("classname", ""), testcase.get("name", ""), project_root
    ).partition("::")
    root_text = str(project_root.resolve()).replace("\\", "/").rstrip("/")
    node_id = node_id.replace("\\", "/").removeprefix(root_text + "/")
    if re.match(r"^[A-Za-z]:/", node_id) or node_id.startswith("/"):
        marker = node_id.find("tests/")
        node_id = node_id[marker:] if marker >= 0 else Path(node_id).name
    return node_id + separator + name


def _sanitized_junit_payload(
    report_path: Path, project_root: Path
) -> tuple[bytes | None, list[str], dict[str, str]]:
    """Extract safe JUnit state and emit a minimal sanitized XML document.

    Before: *report_path* is this run's JUnit file and *project_root* is the
        runner root.
    During: drops properties, hostnames, timestamps, failure messages and
        traceback text; retains only relative node-id and result state.
    After: returns ``(xml_bytes, nodeids, statuses)``; unreadable XML returns
        ``(None, [], {})`` without raising.
    """
    try:
        root = ElementTree.parse(report_path).getroot()  # noqa: S314 - sanitized XML input
    except (ElementTree.ParseError, OSError, ValueError):
        return None, [], {}

    statuses: dict[str, str] = {}
    for testcase in root.iter("testcase"):
        node_id = _telemetry_node_id(testcase, project_root)
        if testcase.find("error") is not None:
            state = "error"
        elif testcase.find("failure") is not None:
            state = "failed"
        elif testcase.find("skipped") is not None:
            state = "skipped"
        else:
            state = "passed"
        statuses[node_id] = state

    safe_root = ElementTree.Element("testsuites")
    safe_suite = ElementTree.SubElement(safe_root, "testsuite")
    for node_id in sorted(statuses):
        ElementTree.SubElement(
            safe_suite,
            "testcase",
            {"nodeid": node_id, "status": statuses[node_id]},
        )
    safe_xml = ElementTree.tostring(safe_root, encoding="utf-8", xml_declaration=True)
    return safe_xml, sorted(statuses), statuses


def persist_run_telemetry(
    summary: dict, run_dir: Path, telemetry_root: Path | None = None
) -> dict[str, object]:
    """Persist JUnit, collection and per-test states under SHA/run-id.

    Before: *summary* has a tested SHA and run id; *run_dir* may contain the
        ephemeral JUnit report.
    During: writes only sanitized XML and JSON metadata to the runtime telemetry
        tree, never the original command, environment or absolute run path.
    After: returns the persisted safe metadata plus its local artifact directory;
        any I/O failure is represented by an empty telemetry payload.
    """
    try:
        tested_sha = summary.get("tested_commit_sha")
        if not isinstance(tested_sha, str) or not tested_sha.strip():
            return {"telemetry_status": "unavailable"}
        run_id = _safe_telemetry_component(summary.get("run_id"), uuid.uuid4().hex)
        root = (
            Path(telemetry_root) if telemetry_root is not None else Path(TELEMETRY_DIR)
        )
        artifact_dir = (
            root / _safe_telemetry_component(tested_sha, "unknown-sha") / run_id
        )
        artifact_dir.mkdir(parents=True, exist_ok=True)
        safe_xml, nodeids, statuses = _sanitized_junit_payload(
            Path(run_dir) / "junit.xml", Path(PROJECT_ROOT)
        )
        junit_sha256 = None
        if safe_xml is not None:
            (artifact_dir / "junit.xml").write_bytes(safe_xml)
            junit_sha256 = hashlib.sha256(safe_xml).hexdigest()
        payload: dict[str, object] = {
            "schema_version": 1,
            "run_id": run_id,
            "tested_commit_sha": tested_sha,
            "collection_hash": collection_hash(nodeids),
            "nodeids": nodeids,
            "test_statuses": statuses,
            "junit_sha256": junit_sha256,
            # WOT-2026-370i: without these, compare_suite_measurements.py's
            # telemetry-directory mode (its documented second input form)
            # can never match on xdist/result fields: _xdist_regime() and
            # _compare_result_fields() read the same sanitized keys the
            # run_history row already carries (see append_run_history).
            "status": summary.get("status"),
            "exit_code": summary.get("exit_code"),
            "passed": summary.get("passed"),
            "skipped": summary.get("skipped"),
            "failed_count": summary.get("failed_count"),
            "errors": summary.get("errors"),
            "xdist": _sanitized_xdist(summary.get("xdist")),
        }
        (artifact_dir / "telemetry.json").write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        payload["artifact_dir"] = str(artifact_dir)
        return payload
    except (OSError, TypeError, ValueError):
        return {"telemetry_status": "unavailable"}


def suite_eta_note(
    path: Path,
    level: str,
    args_mode: str,
    xdist: dict[str, object] | None = None,
    interpreter_kind: str | None = None,
) -> str:
    """WOT-2026-069g (I1): ETA con techo de la ventana reciente comparable.

    Funcion PURA de lectura (sin subsistema): antes de lanzar la suite el
    operador ve cuantos minutos le esperan, derivados de DURACIONES YA
    MEDIDAS (``duration_s``) -- no de una pasada de coleccion (coste extra,
    descartado por el bucle de lentes).

    La ventana usa ``SUITE_ETA_RECENT_RUNS`` corridas terminadas porque limita
    la estimacion a la tendencia operativa actual sin dejar que un historico
    antiguo domine el resultado. Se usa el MAXIMO como techo reciente, en vez
    de un percentil, para que una serie creciente no subestime el plazo que el
    mecanismo de lanzamiento debe reservar.
    El valor exacto N=3 ancla la practica documentada en
    ``.agent/rules/common/comandos_tests_runner_detail.md:34`` (``max(ultimas
    3 corridas) x 1,25 como aviso``): N=2 seria ruidoso ante un outlier, y N=5/10
    volveria a arrastrar el historico antiguo que este ajuste evita.

    Before: `path` apunta a run_history.jsonl (puede no existir); `level`,
        `args_mode` and ``interpreter_kind`` definen comparabilidad. El plazo por defecto es
        ``SUITE_ETA_DEADLINE_MINUTES`` (120 minutos, tarea en segundo plano de
        2 horas) y puede configurarse con ``SUITE_ETA_DEADLINE_ENV``.
    During: lee lineas JSON, conserva las terminadas (status=="finished") verdes de
        mismo level+args_mode, ``interpreter_kind`` cuando existe en ambos lados,
        y regimen xdist efectivo con ``duration_s`` numerico; toma las ultimas N y su maximo. Un plazo invalido vuelve al
        valor por defecto. CUALQUIER
        error de lectura/count/parsing cae al mensaje sin-historico (fail-open:
        la ETA y su aviso son diagnostico, nunca gate).
    After: devuelve una nota legible con el techo reciente en minutos, n de
        corridas y, si corresponde, un aviso explicito para lanzar desprendido,
        o "sin historico comparable (primera corrida de este nivel)". No lanza
        nunca. No escribe ni modifica el exit_code de la corrida.
    """
    try:
        history_path = Path(path).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        history_path = Path.cwd()
    if history_path.parts[-4:] == (
        ".agent",
        "runtime",
        "pytest-safe",
        "run_history.jsonl",
    ):
        resolved_root = history_path.parents[3]
    else:
        resolved_root = history_path.parent
    root_prefix = f"RAIZ RESUELTA: {resolved_root}; "
    fallback = (
        root_prefix
        + "denominador=0 corridas comparadas; "
        + "sin historico comparable (primera corrida de este nivel)"
    )
    try:
        durations = _read_eta_durations(path, level, args_mode, xdist, interpreter_kind)
        if not durations:
            return fallback
        recent_durations = durations[-SUITE_ETA_RECENT_RUNS:]
        eta_seconds = max(recent_durations)
        deadline_raw = os.environ.get(SUITE_ETA_DEADLINE_ENV)
        try:
            deadline_minutes = (
                SUITE_ETA_DEADLINE_MINUTES
                if deadline_raw is None
                else float(deadline_raw)
            )
            if deadline_minutes < 0:
                deadline_minutes = SUITE_ETA_DEADLINE_MINUTES
        except (TypeError, ValueError):
            deadline_minutes = SUITE_ETA_DEADLINE_MINUTES
        note = (
            f"{root_prefix}ETA estimada ~{eta_seconds / 60:.1f} min "
            f"(techo duration_s, denominador={len(recent_durations)} corrida(s) "
            f"comparable(s) en ventana reciente)"
        )
        if eta_seconds > deadline_minutes * 60:
            note += (
                f" AVISO: ETA supera el plazo configurado de "
                f"{deadline_minutes:.1f} min; lanzar el proceso desprendido."
            )
        return note
    except Exception:
        return fallback


def append_run_history(summary: dict) -> None:
    """WOT-2026-021w: append one JSON line to run_history.jsonl (FAIL-OPEN).

    Records the evolutivo of runs (timestamp, level, counts, duration,
    top-slowest, tested_commit_sha) so WOT-2026-021x can classify slow tests
    over time. Tail-capped to RUN_HISTORY_MAX lines to bound growth.

    Fail-open by contract: ANY error here (disk full, permission, malformed
    prior file) is swallowed -- a telemetry-tracker failure must NEVER abort or
    fail a pytest run. The caller does not depend on the return value.
    """
    try:
        record = {
            # WOT-2026-069g (I1): `started_at` e `interpreter_kind` entran en la
            # whitelist deliberada. Sin `started_at` la fila era in-distinguible
            # entre "empezo y murio" y "ni empezo"; sin `interpreter_kind` el
            # WARN de WOT-2026-041h no dejaba rastro en el historico y la
            # telemetria de coste no podia atribuir duraciones al interprete.
            "started_at": summary.get("started_at"),
            "finished_at": summary.get("finished_at") or iso_now(),
            "level": summary.get("level"),
            "args_mode": summary.get("args_mode"),
            "status": summary.get("status"),
            "exit_code": summary.get("exit_code"),
            "passed": summary.get("passed"),
            "skipped": summary.get("skipped"),
            "failed_count": summary.get("failed_count"),
            "errors": summary.get("errors"),
            "duration_s": summary.get("duration_s"),
            "top_slowest": summary.get("top_slowest") or [],
            "failed_test_ids": summary.get("failed_test_ids") or [],
            "run_id": summary.get("run_id"),
            "xdist": _sanitized_xdist(summary.get("xdist")),
            "runner": summary.get("runner"),
            # WOT-2026-109a: time per FILE (relative paths only, PII-safe), how
            # much of the wall the durations table explains, and the machine
            # load / foreign pytest sessions AROUND the run. Without these a
            # before/after of any suite pilot cannot separate code from
            # contention.
            "top_files": summary.get("top_files") or [],
            "durations_rows": summary.get("durations_rows"),
            "durations_covered_s": summary.get("durations_covered_s"),
            "durations_hidden": summary.get("durations_hidden"),
            "cpu_load_run_avg_pct": summary.get("cpu_load_run_avg_pct"),
            "foreign_pytest_at_end": summary.get("foreign_pytest_at_end"),
            "tested_commit_sha": summary.get("tested_commit_sha"),
            "interpreter_kind": summary.get("interpreter_kind"),
            "collection_hash": summary.get("collection_hash"),
            "nodeids": summary.get("nodeids") or [],
            "test_statuses": summary.get("test_statuses") or {},
            "junit_sha256": summary.get("junit_sha256"),
            # WOT-2026-062e (Pieza A): environment snapshot at run start.
            # Included so run_history.jsonl entries are self-contained:
            # every row allows diagnosing slow runs without measuring the machine.
            "environment_at_start": summary.get("environment_at_start"),
            "clock_gap": summary.get("clock_gap"),
        }
        if summary.get("explanation"):
            record["explanation"] = summary["explanation"]
        line = json.dumps(record, ensure_ascii=False)

        path = RUN_HISTORY_JSONL
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: list[str] = []
        if path.exists():
            existing = [
                ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
        existing.append(line)
        # Tail-cap: keep only the most recent RUN_HISTORY_MAX records.
        if len(existing) > RUN_HISTORY_MAX:
            existing = existing[-RUN_HISTORY_MAX:]
        path.write_text("\n".join(existing) + "\n", encoding="utf-8")
    except Exception:  # noqa: S110 - fail-open telemetry, never abort the run
        pass


def emit_suite_regression_report() -> dict[str, object]:
    """WOT-2026-031a: invoke the suite performance regression REPORT (INFORMATIVE).

    Before: ``append_run_history`` has just written this run to
        ``RUN_HISTORY_JSONL``. The reporter (``scripts/suite_regression_report.py``,
        WOT-2026-022q) has existed and been tested but nobody invoked it -- useful
        dead code. It compares the current ``level=all`` run against the median of
        prior comparable runs and prints classified WARN lines.
    During: import the reporter lazily (stdlib-only, no import-time side effects)
        and call ``analyze`` over the SAME ``RUN_HISTORY_JSONL`` this runner
        appends to, so a test that isolates ``RUN_HISTORY_JSONL`` also isolates
        the report. Prints an ``[suite-regression]`` info line plus any WARN lines.
    After: returns the additive ``suite_regression`` payload for
        ``last-run.json``. This is STRICTLY INFORMATIVE and FAIL-OPEN: it
        NEVER touches ``exit_code`` and any error becomes an ``OK`` payload
        with an explanatory ``info`` string. A performance-report failure must
        NEVER break or fail a pytest run (pattern WOT-2026-022e /
        append_run_history). It is NOT a blocking gate.
    """

    def _payload(warnings: list[str], info: str) -> dict[str, object]:
        return {
            "present": bool(warnings),
            "info": info,
            "warnings": warnings,
            "verdict": "WARN" if warnings else "OK",
        }

    try:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import suite_regression_report as srr

        history = Path(RUN_HISTORY_JSONL)
        if not history.exists():
            return _payload([], "run_history ausente -> nada que comparar")
        records = srr._iter_records(history)
        if not records:
            return _payload([], "run_history vacio o ilegible -> nada que comparar")
        warns, info = srr.analyze(
            records, srr.DEFAULT_WINDOW, srr.DEFAULT_THRESHOLD_PCT
        )
        print(f"[suite-regression] {info}")
        for w in warns:
            print(f"[suite-regression] {w}")
        return _payload(warns, info)
    except Exception:  # fail-open reporter, never affect the run rc
        return _payload([], "suite regression no verificable -> reporte omitido")


def emit_failure_footer(summary: dict, *, artifact_path: Path | None = None) -> None:
    """Emit the final red-run footer without affecting execution.

    Before: ``summary`` contains the persisted metrics and result enumeration
        for the just-completed run; ``artifact_path`` optionally identifies a
        private non-canonical summary.
    During: read the failure counts and, when complete, the first ten real
        failure/error node-ids; print nothing for non-red runs.
    After: returns ``None`` in every circumstance, including malformed summary
        data or output failures.
    """
    try:
        if summary.get("status") != "finished":
            return
        failed_count = summary.get("failed_count") or 0
        errors = summary.get("errors") or 0
        if failed_count <= 0 and errors <= 0:
            return
        if summary.get("enumeration_status") == "complete":
            ids = [
                *list(summary.get("failed_test_ids") or []),
                *list(summary.get("error_test_ids") or []),
            ][:10]
            if ids:
                location = artifact_path or LAST_RUN_JSON
                print(
                    f"[pytest-safe] FALLO: {failed_count} fallidos, {errors} errores: "
                    f"{', '.join(ids)} (lista completa en {location})"
                )
                return
        location = artifact_path or LAST_RUN_JSON
        print(
            f"[pytest-safe] FALLO: {failed_count} fallidos, {errors} errores "
            f"(enumeracion incompleta) -> lista completa en {location}"
        )
    except Exception:  # noqa: S110 - fail-open footer, never abort the run
        pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Runner seguro para pytest en agent_system."
    )
    parser.add_argument(
        "--cleanup-only",
        action="store_true",
        help="Limpia temporales conocidos y termina sin ejecutar pytest.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Muestra lock, temporales detectados y el ultimo run sin modificar nada.",
    )
    parser.add_argument(
        "--force-unlock",
        action="store_true",
        help="Ignora un lock stale y continua.",
    )
    parser.add_argument(
        "--force-parallel",
        action="store_true",
        help=(
            "Ignora el lock cross-worktree de OTRO checkout y lanza la suite "
            "en paralelo igualmente. Declara el riesgo de colision de "
            "CPU/RAM en el output; nunca borra el lock ajeno."
        ),
    )
    parser.add_argument(
        "--force-relevo",
        metavar="MOTIVO",
        default=None,
        help="Permite continuar pese a un relevo vivo, registrando el motivo.",
    )
    parser.add_argument(
        "--wait-lock",
        type=int,
        default=None,
        metavar="SEGUNDOS",
        help=(
            "Si otro worktree tiene la suite canonica en vuelo, o hay un relevo "
            "de coordinadora, espera hasta SEGUNDOS reintentando antes de fallar "
            "cerrado (en vez de fallar de inmediato con exit 75 o 76)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Muestra el comando final de pytest sin ejecutarlo.",
    )
    parser.add_argument(
        "--allow-env",
        action="store_true",
        help="Permite PYTHONIOENCODING heredado para la suite canonica.",
    )
    parser.add_argument(
        "--level",
        choices=sorted(LEVEL_CHOICES),
        default="unit",
        help=(
            "Nivel de tests: unit (default, excluye integration y eval), integration "
            "(solo marcados), all (excluye eval). Un -m explicito manda."
        ),
    )
    parser.add_argument(
        "--allow-full-unit",
        default=None,
        metavar="MOTIVO",
        help=(
            "Permite ejecutar el nivel unit completo cuando MOTIVO no esta vacio; "
            "queda registrado en el resumen de la corrida."
        ),
    )
    parser.add_argument(
        "--select-from-diff",
        action="store_true",
        help=(
            "WOT-2026-010l: ergonomia local. Propone un subset focal de tests "
            "derivado del diff real del working tree. Si no puede resolver un "
            "subset seguro, replega a la suite canonica completa con razon "
            "auditable. NO satisface el handoff de 010q (produce args explicitos)."
        ),
    )
    parser.add_argument(
        "--focal-range",
        default=None,
        metavar="GIT_RANGE",
        help="Selecciona tests desde un rango Git explicito, sin leer el arbol de trabajo.",
    )
    parser.add_argument(
        "--xdist-workers",
        default=None,
        metavar="N|auto",
        help=(
            "WOT-2026-011e: opt-in local de paralelizacion con pytest-xdist. "
            "Con --level unit solo aplica al descubrimiento por defecto. Con "
            "--level all exige un registro de aceptacion valido (WOT-2026-069h; "
            "sin el, falla); en descubrimiento por defecto exige modo loadfile "
            "y N igual a procesos del registro. Fuera de ese contrato cae a "
            "serial con razon auditable."
        ),
    )
    parser.add_argument(
        "--parallel-rehearsal",
        action="store_true",
        help=(
            f"Ejecuta el ensayo paralelo aislado de la suite all con {PARALLEL_WORKERS} "
            "workers loadfile; no escribe artefactos canonicos."
        ),
    )
    parser.add_argument(
        "--shards",
        type=int,
        default=1,
        metavar="N",
        help=(
            "WOT-2026-370b: solicita N shards. El valor por defecto es 1; "
            "la concurrencia real N>1 requiere el registro de aceptacion "
            "aligerada de WOT-2026-393k."
        ),
    )
    parser.add_argument(
        "--shard-acceptance-registry",
        default=None,
        metavar="PATH",
        help=(
            "Ruta al registro versionado de aceptacion aligerada. Si se omite, "
            f"usa {SHARD_ACCEPTANCE_REGISTRY_ENV} o "
            f"{DEFAULT_SHARD_ACCEPTANCE_REGISTRY}."
        ),
    )
    parser.add_argument(
        "--shard-lane",
        default=None,
        metavar="PATH",
        help=(
            "Declaracion JSON versionada de lane para --shards-calibration; "
            "no es un registro de aceptacion."
        ),
    )
    parser.add_argument(
        "--shards-calibration",
        nargs="?",
        const=True,
        default=False,
        metavar="LANE_PATH",
        help=(
            "Ejecuta dos pasadas de calibracion acotada sin tocar los tres "
            "artefactos canonicos; puede recibir directamente la ruta de lane."
        ),
    )
    parser.add_argument(
        "--passed-explanation",
        default=None,
        metavar="TEXT",
        help="Explica una reduccion de tests pasados en el sello y el historial.",
    )
    parser.add_argument(
        "--baseline-base",
        default=None,
        metavar="SHA",
        help="Declara explicitamente el commit base del ticket para el baseline.",
    )
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Argumentos extra para pytest. Usa -- para separarlos.",
    )
    args = parser.parse_args()
    if args.force_relevo is not None and not args.force_relevo.strip():
        parser.error("--force-relevo requiere un motivo no vacio")
    if args.shards < 1:
        parser.error("--shards requiere un entero positivo")
    return args


SUITE_PREFLIGHT_BUDGET_SECONDS = 5.0


def _canonical_suite_gate_applies(args) -> bool:
    """Return whether the mandatory consumer gate applies to this invocation."""
    return bool(
        args.level == "all"
        and pytest_args_mode(list(args.pytest_args)) == DEFAULT_ARGS_MODE
        and not args.dry_run
        and not args.status
        and not args.cleanup_only
    )


def _write_suite_floor_invalid_block(args, args_mode: str, detail: str) -> int:
    """Persist the fail-closed seal for an invalid suite-floor declaration.

    Before: the effective invocation is known to be canonical and its delivery
        configuration failed validation before locks or pytest were started.
    During: write the same no-execution sentinel shape as the pre-suite gate,
        tolerating an unavailable runtime filesystem.
    After: return ``EX_PRE_SUITE_BLOCKED`` without creating run-history data.
    """
    stamp = {
        "status": SUITE_FLOOR_BLOCKED_STATUS,
        "exit_code": EX_PRE_SUITE_BLOCKED,
        "level": args.level,
        "args_mode": args_mode,
        "started_at": iso_now(),
        "finished_at": iso_now(),
        "pre_suite": {
            "blocked": True,
            "reason": SUITE_FLOOR_INVALID_REASON,
            "detail": detail,
            "allow_env": bool(args.allow_env),
        },
    }
    try:
        write_json(LAST_RUN_JSON, stamp, fsync=True)
    except OSError as exc:
        print(f"[pytest-safe] AVISO: no se pudo escribir el bloqueo: {exc}")
    return EX_PRE_SUITE_BLOCKED


def _block_unconfirmed_pytest(args, args_mode: str, detail: str) -> int:
    """Persist a fail-closed block when the pytest probe is inconclusive.

    Before: both suite locks are held and no test runner has started.
    During: report the probe cause, write the blocking seal, and release both
        locks even if releasing the local lock raises an exception.
    After: return ``EX_PRE_SUITE_BLOCKED`` without creating run-history data.
    """
    reason = f"probe_pytest: {detail}"
    stamp = {
        "status": "pre_suite_blocked",
        "exit_code": EX_PRE_SUITE_BLOCKED,
        "level": args.level,
        "args_mode": args_mode,
        "started_at": iso_now(),
        "finished_at": iso_now(),
        "pre_suite": {
            "blocked": True,
            "reason": reason,
            "allow_env": bool(args.allow_env),
        },
    }
    print(f"[pytest-safe] {reason}", file=sys.stderr)
    print(
        "[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): repite la corrida",
        file=sys.stderr,
    )
    try:
        try:
            write_json(LAST_RUN_JSON, stamp, fsync=True)
        except OSError as exc:
            print(f"[pytest-safe] AVISO: no se pudo escribir el bloqueo: {exc}")
        return EX_PRE_SUITE_BLOCKED
    finally:
        try:
            release_lock()
        finally:
            release_cross_worktree_lock()


def _apply_suite_floor(
    suite_floor: int | None,
    run_dir: Path,
    summary: dict,
    exit_code: int,
    delivery_root: Path | None,
) -> int:
    """Apply the declared collection floor to a completed canonical run.

    Before: the runner has marked no-tests and parsed telemetry, and *summary*
        describes the current run.
    During: count distinct sanitized JUnit node-ids and downgrade only a
        finished run below the declared floor.
    After: return the possibly adjusted exit code and add collection evidence
        only when a floor was active.
    """
    if suite_floor is None or summary.get("status") != "finished":
        return exit_code
    payload, nodeids, _statuses = _sanitized_junit_payload(
        run_dir / "junit.xml", Path(PROJECT_ROOT)
    )
    collected = len(set(nodeids)) if payload is not None else None
    met = collected is not None and collected >= suite_floor
    summary["collection_floor"] = {
        "declared": suite_floor,
        "collected": collected,
        "source": SUITE_FLOOR_RELATIVE,
        "met": met,
    }
    if met:
        return exit_code
    summary["status"] = "below-minimum-collected"
    if exit_code == 0:
        exit_code = 1
    summary["exit_code"] = exit_code
    collected_text = str(collected) if collected is not None else "desconocidas"
    print(
        "[pytest-safe] AVISO: la suite recogio "
        f"{collected_text} pruebas; minimo declarado {suite_floor}. "
        f"Arbol medido: {PROJECT_ROOT}; arbol de entrega: {delivery_root}. "
        "Remedio: quitar AGENT_PROJECT_ROOT o declarar "
        "delivery_authority: repo_destino si la entrega es de ese repo.",
        file=sys.stderr,
    )
    return exit_code


def _write_pre_suite_consumer_block(args, report: dict) -> int:
    """Persist a no-execution sentinel for a blocked consumer gate."""
    stamp = {
        "status": "pre_suite_blocked",
        "exit_code": EX_PRE_SUITE_BLOCKED,
        "level": args.level,
        "started_at": iso_now(),
        "finished_at": iso_now(),
        "pre_suite": {
            "blocked": True,
            "reason": "suite_preflight: "
            + "; ".join(report.get("blocking_reasons") or ["no verificable"]),
            "allow_env": True,
        },
        "suite_preflight": report,
    }
    try:
        write_json(LAST_RUN_JSON, stamp, fsync=True)
    except OSError as exc:
        print(f"[pytest-safe] AVISO: no se pudo escribir el bloqueo: {exc}")
    return EX_PRE_SUITE_BLOCKED


def _pre_suite_gitleaks_gate(args) -> int | None:
    """Escanea la ventana del push antes de gastar la suite (WOT-2026-424a).

    Before: la invocacion es canonica y no se ha tomado ningun cerrojo.
    During: reutiliza el rango y el gate del push sobre el repo de entrega.
    After: None si la ventana esta limpia, vacia o no es del motor; si no, 78 y sello.
    """
    detail = ""
    try:
        from scripts.flight import check_presuite, verify_user_authorization

        root = _delivery_repo_root()
        if not verify_user_authorization.is_motor_push(root):
            print("[pytest-safe] gitleaks de la ventana: no aplica (no es motor)")
            return None
        decision = verify_user_authorization.ticket_window_gitleaks_gate(
            root, check_presuite._range_spec(root)
        )
        reason = decision.reason
        detail = decision.detail
        if decision.allowed or reason == "gitleaks-empty-range":
            print(f"[pytest-safe] gitleaks de la ventana: {reason}")
            return None
    except Exception as exc:
        reason, detail = "exception", f"{type(exc).__name__}: {exc}"
    remedio = (
        "Ejecuta git fetch origin y relanza."
        if reason == "gitleaks-range-invalid"
        else "Corrige la causa o exceptua el hallazgo, haz commit y relanza."
    )
    partes = [f"gitleaks-window: {reason}.", detail, remedio]
    mensaje = " ".join(parte for parte in partes if parte)
    print(
        f"[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): {mensaje}",
        file=sys.stderr,
    )
    stamp = {
        "status": "pre_suite_blocked",
        "exit_code": EX_PRE_SUITE_BLOCKED,
        "level": args.level,
        "started_at": iso_now(),
        "finished_at": iso_now(),
        "pre_suite": {
            "blocked": True,
            "gate": "gitleaks_window",
            "reason": f"gitleaks-window: {reason}",
            "allow_env": False,
        },
        "gitleaks_window": {"reason": reason, "detail": detail},
    }
    try:
        write_json(LAST_RUN_JSON, stamp, fsync=True)
    except OSError as exc:
        print(f"[pytest-safe] AVISO: no se pudo escribir el bloqueo: {exc}")
    return EX_PRE_SUITE_BLOCKED


def run_suite_preflight_gate() -> dict[str, object]:
    """Return the informational sentinel for the canonical suite gate.

    Before: the canonical default-discovery lane has been selected and no
        pytest process has started.
    During: report that this gate does not launch tests and point to the
        integrations and manual candidate-inspection command that cover it.
    After: return exactly five fields with a non-blocking ``NO MIRADO`` verdict.
    """
    return {
        "verdict": "NO MIRADO",
        "blocked": False,
        "present": True,
        "reason": "la puerta no lanza pruebas; los consumidores del cambio los cubren WOT-2026-428a en cada integracion y el ensayo en paralelo del cierre; para ver candidatos: python scripts/flight/suite_preflight.py --preflight --no-run",
        "info": "suite preflight gate informativo; la suite canonica continua",
    }


def suite_preflight_evidence_current(report: dict[str, object]) -> tuple[bool, str]:
    """Re-check gate evidence at suite entry.

    Before: a gate report is available immediately before suite execution.
    During: reject blocked reports, accept the informational sentinel, and
        otherwise verify the report's SHA and working-tree fingerprint.
    After: return whether the report is current and the reason for that result.
    """
    if report.get("blocked"):
        return False, "; ".join(report.get("blocking_reasons") or ["puerta bloqueada"])
    if report.get("verdict") == "NO MIRADO":
        return True, "puerta informativa sin evidencia de ejecucion"
    try:
        from scripts.flight import suite_preflight

        return suite_preflight.evidence_is_current(Path(PROJECT_ROOT), report)
    except Exception as exc:
        return False, f"evidencia de puerta no evaluable: {exc}"


def emit_suite_preflight_report(
    gate_report: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return suite preflight evidence only when the canonical gate ran.

    Before: the caller has completed the run and provides canonical gate
        evidence when the default full-suite lane was used.
    During: preserve the report's ``info`` value and set the fixed informative
        value only when it is missing, or return the fixed sentinel without
        importing or executing the preflight module.
    After: return a summary suitable for ``last-run.json``.
    """
    if gate_report is not None:
        payload = dict(gate_report)
        payload["present"] = True
        payload.setdefault(
            "info", "suite preflight gate informativo; la suite canonica continua"
        )
        return payload
    return {
        "present": False,
        "info": "suite preflight no ejecutado: solo corre como puerta de la suite canonica; candidatos: python scripts/flight/suite_preflight.py --preflight --no-run",
    }


def resolve_focal_args(raw_args: list[str]) -> tuple[list[str], str | None]:
    """Resolve focal pytest args from the working-tree diff (WOT-2026-010l).

    Before: ``raw_args`` are the user's REMAINDER args (already stripped of the
    leading ``--`` by the caller via :func:`strip_pytest_separator` when needed).
    During: delegates to ``scripts/test_selection.select_focal_tests`` using the
    canonical ``scope_gate`` diff seam (no parallel git parser). After: returns
    ``(extra_args, None)`` with the selected test paths to append when a safe
    subset exists, or ``([], reason)`` when it falls open to the canonical suite.
    The reason is always auditable; selection never pass-opens silently.
    """
    import importlib.util

    selection_path = _PROJECT_ROOT_BOOTSTRAP / "scripts" / "test_selection.py"
    spec = importlib.util.spec_from_file_location("test_selection", selection_path)
    if spec is None or spec.loader is None:
        return (
            [],
            "selector_unavailable: could not load test_selection module; running the canonical full suite.",
        )
    module = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass can resolve cls.__module__.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    result = module.select_focal_tests(
        project_root=_PROJECT_ROOT_BOOTSTRAP,
        motor_root=_PROJECT_ROOT_BOOTSTRAP,
    )
    if result.is_subset:
        return list(result.tests), None
    return [], result.reason


def resolve_focal_args_from_range(
    range_spec: str, *, project_root: Path | None = None
) -> tuple[list[str], str | None]:
    """Resolve a focal subset from an explicit Git range.

    Before: ``range_spec`` identifies the commits to inspect and ``project_root``
        is the repository whose tests may be selected.
    During: ask Git for changed paths in that range and map implementation stems
        to concrete test files without consulting the working-tree diff. This is
        deliberately INFORMATIVE/best-effort by filename; it is not a complete
        import-consumer graph and must never be presented as one.
    After: return explicit test paths or an auditable fallback reason.
    """
    _RECURSIVE_SCAN_OMISSIONS.clear()
    root = (project_root or _PROJECT_ROOT_BOOTSTRAP).resolve()
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "diff", "--name-only", range_spec],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        return [], f"range_unavailable: {exc}"
    if result.returncode != 0:
        return [], f"range_invalid: {result.stderr.strip()}"
    changed = [
        line.strip().replace("\\", "/")
        for line in result.stdout.splitlines()
        if line.strip()
    ]
    if not changed:
        return [], "range_empty: no changed paths"
    stems = {
        Path(path).stem.removeprefix("test_")
        for path in changed
        if path.startswith("scripts/") and path.endswith(".py")
    }
    selected = sorted(
        str(path.relative_to(root)).replace("\\", "/")
        for path in _iter_rglob_tolerant(
            root / "tests", "test_*.py", scan="resolve_focal_args_from_range"
        )
        if any(stem in path.stem for stem in stems)
    )
    if not selected:
        return [], "range_no_safe_mapping: no consumer test resolved"
    return selected, None


def apply_focal_selection(
    raw_pytest_args: list[str], *, select_from_diff: bool
) -> tuple[list[str], str | None]:
    """Apply opt-in focal selection (WOT-2026-010l) to the raw pytest args.

    Before: ``raw_pytest_args`` are the user's REMAINDER args. When
    ``select_from_diff`` is false this is a no-op (returns the args unchanged,
    reason ``None``) — full additive backward-compat. During: when true, asks
    :func:`resolve_focal_args` for a safe subset. After: a resolved subset is
    appended as explicit pytest args (so ``args_mode`` becomes ``explicit_args``
    and the 010q handoff gate keeps blocking the run); an unsafe/empty
    resolution falls open to the canonical full suite, returning the original
    args plus the auditable ``reason``.
    """
    if not select_from_diff:
        return raw_pytest_args, None

    focal_extra, focal_reason = resolve_focal_args(raw_pytest_args)
    if focal_extra:
        base = strip_pytest_separator(raw_pytest_args)
        print(
            "[pytest-safe] Focal selection (WOT-2026-010l): "
            f"{len(focal_extra)} test file(s) from diff. This run is focal "
            "and does NOT satisfy the 010q handoff gate."
        )
        return ["--", *base, *focal_extra], None

    print(f"[pytest-safe] Focal selection fell open to full suite: {focal_reason}")
    return raw_pytest_args, focal_reason


def resolve_effective_focal_args(
    raw_pytest_args: list[str], *, select_from_diff: bool, focal_range: str | None
) -> tuple[list[str], str | None]:
    """Resolve every opt-in focal selector before any shared lock operation.

    Before: ``raw_pytest_args`` are the user REMAINDER arguments and the two
        optional focal mechanisms have not been evaluated.
    During: apply diff selection first, then replace the arguments with the
        files resolved from ``focal_range`` when that resolution is non-empty.
    After: return the effective pytest arguments and an auditable fallback
        reason; a fallback never fabricates a selector.
    """
    effective_args, focal_reason = apply_focal_selection(
        list(raw_pytest_args), select_from_diff=select_from_diff
    )
    if focal_range:
        focal_extra, focal_reason = resolve_focal_args_from_range(focal_range)
        if focal_extra:
            effective_args = [
                "--",
                *strip_pytest_separator(effective_args),
                *focal_extra,
            ]
            print(
                f"[pytest-safe] Focal selection from explicit range: {len(focal_extra)} test file(s)."
            )
    return effective_args, focal_reason


def has_marker_arg(args: list[str]) -> bool:
    return any(
        a == "-m" or a.startswith("-m") or a.startswith("--markers") for a in args
    )


def strip_pytest_separator(raw_args: list[str]) -> list[str]:
    args = list(raw_args)
    if args and args[0] == "--":
        args = args[1:]
    return args


def _has_concrete_test_file(raw_args: list[str]) -> bool:
    """Return whether pytest arguments contain a concrete ``test_*.py`` file.

    Before: ``raw_args`` are the positional remainder passed to pytest, with
        an optional leading separator and option values mixed in.
    During: ignore values belonging to ``-k``, ``--ignore``,
        ``--ignore-glob`` and ``--deselect``; normalize nodeids and Windows
        separators, and reject any positional directory.
    After: return ``True`` only when at least one positional target has a
        ``test_*.py`` basename and no positional target is a directory.
    """
    args = strip_pytest_separator(raw_args)
    ignored_with_value = {"-k", "--ignore", "--ignore-glob", "--deselect"}
    found_file = False
    skip_next = False
    project_root = Path(PROJECT_ROOT).resolve()
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in ignored_with_value:
            skip_next = True
            continue
        if any(token.startswith(f"{option}=") for option in ignored_with_value):
            continue
        if not token or token.startswith("-"):
            continue

        normalized = token.split("::", 1)[0].replace("\\", "/")
        if normalized.endswith("/"):
            return False
        candidate = Path(normalized)
        if not candidate.is_absolute():
            candidate = project_root / candidate
        try:
            if candidate.resolve().is_dir():
                return False
        except OSError:
            pass
        name = Path(normalized).name
        found_file = found_file or (name.startswith("test_") and name.endswith(".py"))
    return found_file


def _role_gate_exit(args) -> int | None:
    """Apply the role gate before any operation that can execute or simulate tests.

    Before: parsed runner arguments exist and no lock, preflight, rehearsal or
        calibration work has started.
    During: leave status/cleanup-only free, resolve focal selectors once for
        all other paths (except rehearsal, which intentionally inspects only
        raw arguments), and require a concrete test file or an allowed mark.
    After: return ``EX_ROLE_NOT_PERMITTED`` on a blocked invocation, otherwise
        ``None``; the effective focal tuple is cached on ``args`` for reuse.
    """
    status = bool(getattr(args, "status", False))
    cleanup_only = bool(getattr(args, "cleanup_only", False))
    shards_calibration = bool(getattr(args, "shards_calibration", False))
    parallel_rehearsal = bool(getattr(args, "parallel_rehearsal", False))
    if (status or cleanup_only) and not (shards_calibration or parallel_rehearsal):
        return None

    raw_args = list(getattr(args, "pytest_args", []))
    if parallel_rehearsal:
        effective_args = raw_args
    else:
        effective_focal = resolve_effective_focal_args(
            raw_args,
            select_from_diff=bool(getattr(args, "select_from_diff", False)),
            focal_range=getattr(args, "focal_range", None),
        )
        args.effective_focal = effective_focal
        effective_args = effective_focal[0]

    if _has_concrete_test_file(effective_args):
        return None

    role_allowed, role_reason = _evaluate_role_gate(Path(PROJECT_ROOT.resolve()))
    print(f"[role-gate] {role_reason}")
    if not role_allowed:
        return EX_ROLE_NOT_PERMITTED
    return None


def pytest_args_mode(raw_args: list[str]) -> str:
    return EXPLICIT_ARGS_MODE if strip_pytest_separator(raw_args) else DEFAULT_ARGS_MODE


def _is_valid_test_target(argument: str) -> bool:
    """Return whether an argument is a test file/nodeid or strict tests subdir.

    Before: ``argument`` is one token from pytest's REMAINDER arguments.
    During: normalize nodeids and paths, then compare directories against the
        active project's ``tests`` root without requiring the target to exist.
    After: return True only for a ``.py`` target or a non-root subdirectory of
        ``tests``; pytest options and the tests root return False.
    """
    if not argument or argument.startswith("-"):
        return False
    target = argument.split("::", 1)[0].replace("\\", "/")
    if target.endswith(".py"):
        return True
    try:
        project_root = Path(PROJECT_ROOT).resolve()
        tests_root = (project_root / "tests").resolve()
        candidate = Path(target)
        candidate_path = (
            candidate if candidate.is_absolute() else project_root / candidate
        ).resolve()
        relative = candidate_path.relative_to(tests_root)
    except (OSError, ValueError):
        return False
    return bool(relative.parts)


def explicit_test_files(raw_args: list[str]) -> list[str] | None:
    """Extract explicit test-file/nodeid/subdirectory targets.

    Before: ``raw_args`` contains the user's pytest arguments, optionally after
        the ``--`` separator.
    During: keeps valid file/nodeid/subdirectory targets and ignores pytest
        option values.
    After: returns normalized targets, or ``None`` for discovery/options.
    """
    targets: list[str] = []
    for argument in strip_pytest_separator(raw_args):
        file_name = argument.split("::", 1)[0].replace("\\", "/")
        if _is_valid_test_target(argument):
            targets.append(file_name)
    return targets or None


def has_valid_test_selector(raw_args: list[str]) -> bool:
    """Return whether effective pytest arguments contain a valid focal selector.

    Before: ``raw_args`` are the arguments after focal resolution.
    During: accept test targets from :func:`explicit_test_files` and non-empty
        ``-k`` expressions, while ignoring every other pytest option.
    After: return True only for a file/nodeid, strict ``tests`` subdirectory,
        or a non-empty ``-k`` expression.
    """
    args = strip_pytest_separator(raw_args)
    for index, argument in enumerate(args):
        if argument == "-k":
            if index + 1 < len(args) and args[index + 1].strip():
                return True
            continue
        if argument.startswith("-k") and argument[2:].strip():
            return True
        if _is_valid_test_target(argument):
            return True
    return False


def default_test_target() -> str:
    return "tests/"


def print_default_discovery_notice(args_mode: str) -> None:
    if args_mode != DEFAULT_ARGS_MODE:
        return
    print(
        "[pytest-safe] Mode: default discovery "
        f"({default_test_target()}, excluding deprecated/debug/sandbox via pytest.ini). "
        "Pass explicit args after -- to narrow scope, e.g. -- tests/unit."
    )


def canonical_suite_warning(level: str, args_mode: str) -> str | None:
    """Build the manual-suite warning only for canonical default discovery.

    Before: ``level`` and ``args_mode`` describe the already-resolved runner
        selection.
    During: returns one informative line for the canonical all-level lane.
    After: returns ``None`` for unit, focal, or explicit-argument lanes and
        performs no I/O or state mutation.
    """
    if level != "all" or args_mode != DEFAULT_ARGS_MODE:
        return None
    return (
        "[pytest-safe] AVISO: la invocación manual no acredita por sí sola "
        "el orden K -> L1 -> PS -> S; consulta scripts/flight/close_pipeline.py "
        "para el cierre canónico. Si un test pasa aislado y falla en suite, "
        "biseca la fuga de estado con la pareja sospechoso-previo + afectado "
        "antes de relanzar."
    )


def _canonical_parallel_rejection(
    requested: str, acceptance: ShardAcceptanceRegistry | None
) -> str | None:
    """Explain why a default all-level request is not canonically parallel.

    Before: ``requested`` is the raw worker option and ``acceptance`` is the
        validated registry, or ``None`` when no registry was admitted.
    During: compare only the loadfile mode and the declared process count.
    After: return ``None`` only for the exact accepted worker request.
    """
    if not isinstance(requested, str):
        return "workers solicitados no verificables"
    if acceptance is None:
        return "sin registro de aceptacion vigente"
    if acceptance.mode != "loadfile":
        return f"modo de registro no loadfile ({acceptance.mode!r})"
    if requested.strip().lower() == "auto":
        return "auto no coincide con procesos declarados"
    if requested.strip() != str(acceptance.processes):
        return (
            f"workers solicitados {requested.strip()!r} no coinciden con "
            f"procesos={acceptance.processes}"
        )
    return None


def _resolve_all_level_lane(
    args_mode: str,
    registry_lane: tuple[str, ...],
    requested_files: Iterable[str] | None,
    meta: dict,
    *,
    requested: str,
    acceptance: ShardAcceptanceRegistry | None,
) -> list[str] | None:
    """Validate and select the explicit all-level lane before enabling xdist.

    Before: the acceptance lane, pytest argument mode, and explicit targets
        have been resolved by the caller.
    During: invokes both lane guards and records a serial fallback reason for
        discovery, missing targets, or mixed/out-of-lane selections.
    After: returns the selected parallel files; an empty list when the whole suite by default discovery runs in parallel; ``None`` for serial.
    """
    if args_mode == DEFAULT_ARGS_MODE:
        rejection = _canonical_parallel_rejection(requested, acceptance)
        if rejection is None:
            return []
        meta["fallback_reason"] = (
            "level=all default_discovery remains serial: "
            + rejection
            + (
                "; xdist only for level=unit unless level=all has a current "
                "acceptance lane"
                if acceptance is None
                else ""
            )
        )
        return None
    if not registry_lane:
        meta["fallback_reason"] = (
            "xdist only for level=unit unless level=all has a current acceptance lane"
        )
        return None
    candidates = list(requested_files or [])
    if not candidates:
        meta["fallback_reason"] = (
            "level=all requires explicit test files in the declared parallel lane"
        )
        return None
    selected_lane, serial_lane = select_parallel_lane(candidates, registry_lane)
    try:
        validate_parallel_lane(
            candidates,
            registry_lane,
            parallel_nodeids=selected_lane,
        )
    except ValueError as exc:
        meta["fallback_reason"] = str(exc)
        return None
    if serial_lane:
        meta["fallback_reason"] = (
            "level=all explicit targets include files outside the declared "
            f"parallel lane: {serial_lane}"
        )
        return None
    return selected_lane


def _parse_xdist_workers(requested: str, meta: dict) -> int | None:
    """Parse a requested worker count and record invalid values."""
    raw = requested.strip().lower()
    if raw == "auto":
        cpu = os.cpu_count() or 2
        return min(8, max(2, cpu // 2))
    try:
        workers = int(raw)
    except ValueError:
        meta["fallback_reason"] = f"invalid --xdist-workers value {requested!r}"
        return None
    if workers < 2:
        meta["fallback_reason"] = f"xdist needs >=2 workers (got {workers})"
        return None
    return workers


def resolve_xdist(
    requested: str | None,
    level: str,
    args_mode: str,
    *,
    acceptance: ShardAcceptanceRegistry | None = None,
    requested_files: Iterable[str] | None = None,
) -> tuple[int | None, dict]:
    """Decide whether xdist runs, with an auditable fallback (WOT-2026-011e).

    Before: ``requested`` is the raw --xdist-workers value (None == not asked).
    During: xdist is enabled for the historic unit/default-discovery contract, or
        for level=all only when a validated loadfile registry matches the
        requested process count. Explicit all-level files retain lane validation;
        default discovery distributes the whole collection, not parallel files.
    After: returns (workers or None, metadata dict). workers is None == serial.
        Never silently pass-opens: the metadata always carries why.
    """
    meta = {
        "requested": requested is not None,
        "requested_value": requested,
        "enabled": False,
        "workers": None,
        "dist": "serial",
        "fallback_reason": None,
    }
    if requested is None:
        meta["fallback_reason"] = "not_requested"
        return None, meta
    registry_lane: tuple[str, ...] = ()
    if acceptance is not None:
        registry_lane = acceptance.parallel_files
    selected_lane: list[str] | None = None
    if level == "all":
        selected_lane = _resolve_all_level_lane(
            args_mode,
            registry_lane,
            requested_files,
            meta,
            requested=requested,
            acceptance=acceptance,
        )
        if selected_lane is None:
            return None, meta
    elif level != "unit":
        meta["fallback_reason"] = (
            "xdist only for level=unit unless level=all has a current "
            f"acceptance lane (got level={level!r})"
        )
        return None, meta
    if level == "unit" and args_mode != DEFAULT_ARGS_MODE:
        meta["fallback_reason"] = (
            f"xdist only for default-discovery subset (got args_mode={args_mode!r})"
        )
        return None, meta

    workers = _parse_xdist_workers(requested, meta)
    if workers is None:
        return None, meta

    meta["enabled"] = True
    meta["workers"] = workers
    if level in {"unit", "all"}:
        meta["dist"] = "loadfile"
        meta["parallel_files"] = selected_lane or []
    return workers, meta


def _is_canonical_parallel(record: object) -> bool:
    """Return whether one summary or history row is canonical parallel.

    Before: ``record`` may be a summary, history row, or arbitrary object.
    During: require all-level default discovery and enabled xdist metadata.
    After: return a boolean without I/O or mutation.
    """
    if not isinstance(record, dict):
        return False
    xdist = record.get("xdist")
    return bool(
        record.get("level") == "all"
        and record.get("args_mode") == DEFAULT_ARGS_MODE
        and isinstance(xdist, dict)
        and xdist.get("enabled") is True
    )


def _previous_run_leaks(previous: dict) -> str | None:
    """Return why the previous run's failures cannot become a baseline.

    Before: ``previous`` is the last-run.json that this run will overwrite.
    During: read ``leaks``; only a canonical parallel run must carry it.
    After: return None when its failures are usable, otherwise the reason. A
        test may have failed, or passed, because of what another left behind.
    """
    if "leaks" not in previous and not _is_canonical_parallel(previous):
        return None
    leaks = previous.get("leaks")
    if not isinstance(leaks, list):
        return "la corrida previa, en paralelo, no dice si hubo fugas"
    return f"la corrida previa tuvo {len(leaks)} fugas" if leaks else None


def _read_retry_records(path: Path, *, history: bool) -> tuple[list[dict], str | None]:
    """Read retry evidence and reject malformed existing files.

    Before: ``path`` names one local retry artifact and ``history`` selects
        JSON-lines versus one JSON object.
    During: read UTF-8 and validate every non-empty decoded value as an object.
    After: return records or a diagnostic; missing files are valid empty input.
    """
    try:
        if not path.exists():
            return [], None
        text = path.read_text(encoding="utf-8")
        if history:
            records = []
            for line in text.splitlines():
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    return [], f"historial ilegible: registro no es objeto en {path}"
                records.append(value)
            return records, None
        value = json.loads(text)
        if not isinstance(value, dict):
            return [], f"last-run ilegible: el registro no es objeto en {path}"
        return [value], None
    except Exception as exc:
        return [], f"evidencia de reintento ilegible en {path}: {exc}"


def _canonical_parallel_retry_block(sha: str | None) -> str | None:
    """Reject a parallel retry after an executed red run on the same SHA.

    Before: ``sha`` identifies the delivery tree selected for the new run.
    During: read the local history and last-run seal fail-closed, then inspect
        only canonical parallel rows that were not dry-run or preflight-only.
    After: return a diagnostic reason or ``None`` when the retry is allowed;
        never raise on malformed evidence.
    """
    if not isinstance(sha, str) or not sha.strip():
        return "reintento paralelo rechazado: SHA no verificable"
    records: list[dict] = []
    for path, is_history in (
        (Path(RUN_HISTORY_JSONL), True),
        (Path(LAST_RUN_JSON), False),
    ):
        loaded, error = _read_retry_records(path, history=is_history)
        if error:
            return f"reintento paralelo rechazado: {error}"
        records.extend(loaded)
    for record in records:
        if not _is_canonical_parallel(record):
            continue
        if record.get("tested_commit_sha") != sha:
            continue
        status = record.get("status")
        if status == "dry-run" or status == "pre_suite_blocked":
            continue
        exit_code = record.get("exit_code")
        if not isinstance(exit_code, bool) and exit_code == 0:
            continue
        return (
            "reintento paralelo rechazado: ya existe un rojo paralelo ejecutado "
            f"para {sha}; relanza en serie, sin --xdist-workers"
        )
    return None


def normalize_pytest_args(raw_args: list[str], level: str) -> list[str]:
    args = strip_pytest_separator(raw_args)
    args = args or list(DEFAULT_PYTEST_ARGS)

    if not has_marker_arg(args):
        if level == "unit":
            args = ["-m", "not integration and not eval", *args]
        elif level == "integration":
            args = ["-m", "integration", *args]
        elif level == "all":
            args = ["-m", "not eval", *args]

    return args


def _without_verbosity(pytest_args: list[str]) -> list[str]:
    """Drop the inherited verbosity flags of a pytest command line.

    Before: ``pytest_args`` are normalized gate arguments.
    During: remove ``-q``/``-v`` in any repetition and their long forms; every
        other argument, including option values, keeps its place.
    After: return a new list; the caller's arguments are untouched.
    """
    kept: list[str] = []
    skip_value = False
    for arg in pytest_args:
        if skip_value:
            skip_value = False
        elif arg == "--verbosity":
            skip_value = True
        elif not re.fullmatch(r"-[qv]+|--quiet|--verbose|--verbosity=.*", arg):
            kept.append(arg)
    return kept


def _capture_collection(
    project_root: Path, pytest_args: list[str], *, interpreter: str
) -> dict[str, object]:
    """Capture the live collection of the gate, whatever its verbosity.

    WOT-2026-069k. Before: ``pytest_args`` are the arguments of the real run,
        whose defaults already carry ``-q``.
    During: the planner adds its own ``-q``. Two of them make pytest print
        ``file: count`` instead of nodeids, so the inherited ones are dropped.
    After: return the planner's capture, or let its ``CaptureError`` through.
    """
    return _capture_shard_collection(
        project_root, _without_verbosity(pytest_args), interpreter=interpreter
    )


def collection_hash(nodeids: Iterable[str]) -> str:
    """Return the canonical collection identity used by shard seals.

    Before: ``nodeids`` is a collect-only census or a shard result identity.
    During: delegate to the planner's pure canonical hash helper.
    After: return one deterministic hexadecimal digest without I/O.
    """
    return _shard_collection_hash(list(nodeids))


def shard_artifact_paths(run_dir: Path, shard_index: int) -> dict[str, Path]:
    """Return private child-artifact paths for one shard.

    Before: ``run_dir`` is the coordinator-owned session directory and
        ``shard_index`` identifies a positive child slot.
    During: derive a private directory and all child-only artifacts.
    After: return paths that never overlap the coordinator's last-run or
        run-history files; no directories are created.
    """
    if shard_index < 0:
        raise ValueError("shard_index must be non-negative")
    directory = Path(run_dir) / f"shard-{shard_index}"
    return {
        "directory": directory,
        "coverage": directory / ".coverage",
        "tmp": directory / "tmp",
        "basetemp": directory / "basetemp",
        "junit": directory / "junit.xml",
        "log": directory / "pytest.log",
        "state": directory / "worker-state.json",
        "session": directory / "session.json",
    }


def shard_child_environment(
    paths: dict[str, Path], project_root: Path | None = None
) -> dict[str, str]:
    """Build the isolated environment variables assigned to one child.

    Before: ``paths`` is one private worker artifact mapping.
    During: assign private temporary, coverage, detector-report, and import
        roots without inheriting repository identity variables.
    After: return only child overrides; the caller merges them over a scrubbed
        parent environment.
    """
    environment = {
        "COVERAGE_FILE": str(paths["coverage"]),
        "TMP": str(paths["tmp"]),
        "TEMP": str(paths["tmp"]),
        "TMPDIR": str(paths["tmp"]),
        "PYTEST_SAFE_STATE_REPORT": str(paths["state"]),
    }
    if project_root is not None:
        environment["PYTEST_SAFE_PROJECT_ROOT"] = str(Path(project_root).resolve())
        environment["PYTHONPATH"] = str(Path(project_root).resolve())
    return environment


def build_shard_command(
    interpreter: str,
    pytest_args: list[str],
    paths: dict[str, Path],
    project_root: Path | None = None,
) -> list[str]:
    """Build a direct pytest child command, never a recursive runner command.

    ``project_root`` is optional for compatibility with the WOT-2026-370b
    helper contract. Coordinator children pass it so their cwd can be private
    while pytest still resolves the repository root deterministically.
    """
    command = [
        interpreter,
        "-m",
        "pytest",
        "--basetemp",
        str(paths["basetemp"]),
        "--junitxml",
        str(paths["junit"]),
        *pytest_args,
    ]
    if project_root is not None:
        command[3:3] = ["--rootdir", str(Path(project_root).resolve())]
    return command


def _validate_shard_results(  # noqa: C901
    expected: set[str],
    captured_head: str,
    collection_hash_value: str,
    results: list[dict],
) -> tuple[str | None, set[str], set[str], list[int]]:
    """Validate child identities and collect their failures for the coordinator."""
    if not results:
        return "no shard results available", set(), set(), []
    seen: set[str] = set()
    failed: set[str] = set()
    exit_codes: list[int] = []
    for result in results:
        if result.get("state_report_missing"):
            return (
                "worker state report ausente o ilegible",
                seen,
                failed,
                exit_codes,
            )
        if result.get("state_leaks"):
            return (
                "worker state leak detectado",
                seen,
                failed,
                exit_codes,
            )
        nodeids = {
            value for value in result.get("nodeids", []) if isinstance(value, str)
        }
        collected = result.get("collected")
        if not nodeids or not isinstance(collected, int) or collected <= 0:
            return (
                "a shard collected zero tests and cannot accredit a seal",
                seen,
                failed,
                exit_codes,
            )
        if collected != len(nodeids) or seen.intersection(nodeids):
            return (
                "shard nodeids are duplicated or count does not match",
                seen,
                failed,
                exit_codes,
            )
        if result.get("head_sha") != captured_head:
            return "a shard reported a different HEAD", seen, failed, exit_codes
        if result.get("collection_hash") != collection_hash_value:
            return (
                "a shard reported a different collection hash",
                seen,
                failed,
                exit_codes,
            )
        reported_outcomes = {
            value
            for value in [
                *result.get("failed_test_ids", []),
                *result.get("error_test_ids", []),
            ]
            if isinstance(value, str)
        }
        if not reported_outcomes.issubset(nodeids):
            return (
                "shard reported a failure outside its collected nodeids",
                seen,
                failed,
                exit_codes,
            )
        seen.update(nodeids)
        failed.update(
            value
            for value in result.get("failed_test_ids", [])
            if isinstance(value, str)
        )
        try:
            exit_codes.append(int(result.get("exit_code", 1)))
        except (TypeError, ValueError):
            return "a shard reported an invalid exit code", seen, failed, exit_codes
    if seen != expected:
        return (
            "union of shard nodeids differs from collect-only collection",
            seen,
            failed,
            exit_codes,
        )
    return None, seen, failed, exit_codes


def compose_shard_summary(
    base_summary: dict,
    *,
    collection: Iterable[str],
    captured_head: str,
    collection_hash: str,
    shard_results: Iterable[dict],
    interrupted: bool = False,
) -> dict:
    """Compose a coordinator-owned seal from complete child results.

    Before: ``base_summary`` carries the serial runner's normal seal fields;
        ``collection`` and ``collection_hash`` come from one collect-only
        capture; each child result reports its nodeids, count, HEAD, hash,
        exit code and failed ids.
    During: require exact membership, non-empty children, and matching HEAD /
        collection hash. A failure is still a valid red seal; an incomplete or
        interrupted run is explicitly not finished.
    After: return a serial-format summary with the composite metadata, or an
        aborted summary with ``shard_seal`` absent and an actionable error.
    """
    expected = {_value for _value in collection if _value}
    results = [dict(result) for result in shard_results]
    summary = dict(base_summary)
    summary["tested_commit_sha"] = captured_head
    summary["collection"] = sorted(expected)
    summary["collection_hash"] = collection_hash
    summary["shard_results"] = results

    def abort(reason: str) -> dict:
        summary["status"] = "aborted"
        summary["exit_code"] = 1
        summary["seal_error"] = reason
        summary.pop("shard_seal", None)
        return summary

    if interrupted:
        return abort("shard run interrupted before all shards completed")
    if not expected:
        return abort("collect-only returned no nodeids")
    if collection_hash != _shard_collection_hash(sorted(expected)):
        return abort("collection hash does not match collect-only nodeids")
    reason, _, failed, exit_codes = _validate_shard_results(
        expected, captured_head, collection_hash, results
    )
    if reason is not None:
        return abort(reason)

    summary["status"] = "finished"
    summary["exit_code"] = next((code for code in exit_codes if code != 0), 0)
    summary["failed_test_ids"] = sorted(failed)
    error_ids = sorted(
        {
            value
            for result in results
            for value in result.get("error_test_ids", [])
            if isinstance(value, str)
        }
    )
    failure_details: dict[str, object] = {}
    for result in results:
        details = result.get("failure_details", {})
        if isinstance(details, dict):
            failure_details.update(
                {key: value for key, value in details.items() if isinstance(key, str)}
            )
    summary["error_test_ids"] = error_ids
    summary["failure_details"] = failure_details
    summary["errors"] = len(error_ids)
    summary["shard_seal"] = {
        "head_sha": captured_head,
        "collection_hash": collection_hash,
        "collected": len(expected),
        "shard_count": len(results),
    }
    return summary


def _calibration_result_signature(result: dict) -> dict[str, object]:
    """Normalize one calibration pass for per-test comparison."""
    raw_nodeids = result.get("nodeids", [])
    if not isinstance(raw_nodeids, (list, tuple, set)):
        raw_nodeids = []
    nodeids = sorted(str(value) for value in raw_nodeids if value)
    failed = sorted(str(value) for value in result.get("failed_test_ids", []) if value)
    errors = sorted(str(value) for value in result.get("error_test_ids", []) if value)
    return {
        "complete": result.get("complete", True) is True,
        "head_sha": result.get("head_sha"),
        "collection_hash": result.get("collection_hash"),
        "pytest_args": list(result.get("pytest_args", [])),
        "nodeids": nodeids,
        "failed_test_ids": failed,
        "error_test_ids": errors,
        "failure_details": result.get("failure_details", {}),
    }


def compare_calibration_passes(  # noqa: C901
    passes: Iterable[dict], reference: dict | None = None
) -> dict[str, object]:
    """Compare exactly two calibration passes against one serial contract.

    Before: ``passes`` contains child/coordinator evidence for the same lane.
    During: require two records and compare HEAD, arguments, collection and
        every per-test failure/error/detail outcome. When ``reference`` is
        supplied, each pass must also match its serial collection identity.
    After: return an auditable accepted/rejected verdict; no file is written.
    """
    records = [dict(item) for item in passes]
    if len(records) != 2:
        return {"accepted": False, "reason": "se requieren exactamente dos pasadas"}
    first = _calibration_result_signature(records[0])
    second = _calibration_result_signature(records[1])
    if not first["complete"] or not second["complete"]:
        return {"accepted": False, "reason": "una pasada no produjo sello completo"}
    if first["head_sha"] != second["head_sha"]:
        return {"accepted": False, "reason": "SHA divergente entre pasadas"}
    if first["pytest_args"] != second["pytest_args"]:
        return {"accepted": False, "reason": "argumentos divergentes entre pasadas"}
    if reference is not None:
        reference_signature = _calibration_result_signature(reference)
        if not reference_signature["complete"]:
            return {
                "accepted": False,
                "reason": "la referencia serial no produjo sello completo",
            }
        if (
            first["head_sha"] != reference_signature["head_sha"]
            or first["pytest_args"] != reference_signature["pytest_args"]
            or first["collection_hash"] != reference_signature["collection_hash"]
            or first["nodeids"] != reference_signature["nodeids"]
        ):
            return {
                "accepted": False,
                "reason": "divergencia frente a referencia serial",
            }
        if (
            first["failed_test_ids"] != reference_signature["failed_test_ids"]
            or first["error_test_ids"] != reference_signature["error_test_ids"]
            or first["failure_details"] != reference_signature["failure_details"]
        ):
            return {
                "accepted": False,
                "reason": "resultado por test divergente frente a referencia serial",
            }
    if (
        first["collection_hash"] != second["collection_hash"]
        or first["nodeids"] != second["nodeids"]
    ):
        return {"accepted": False, "reason": "coleccion divergente entre pasadas"}
    if (
        first["failed_test_ids"] != second["failed_test_ids"]
        or first["error_test_ids"] != second["error_test_ids"]
        or first["failure_details"] != second["failure_details"]
    ):
        return {"accepted": False, "reason": "resultado por test divergente"}
    return {
        "accepted": True,
        "reason": "dos pasadas identicas frente al contrato serial",
        "head_sha": first["head_sha"],
        "collection_hash": first["collection_hash"],
        "nodeids": first["nodeids"],
    }


def _shard_nodeid_for_private_cwd(nodeid: str, project_root: Path) -> str:
    """Make a collected nodeid executable from a private worker cwd."""
    file_name, separator, suffix = str(nodeid).partition("::")
    absolute = (Path(project_root) / file_name).resolve()
    return f"{absolute}{separator}{suffix}" if separator else str(absolute)


def _normalise_child_nodeid(nodeid: str, project_root: Path) -> str:
    """Normalize a child report nodeid back to the collect-only spelling."""
    file_name, separator, suffix = str(nodeid).partition("::")
    candidate = Path(file_name)
    try:
        if candidate.is_absolute():
            file_name = (
                candidate.resolve().relative_to(project_root.resolve()).as_posix()
            )
    except (OSError, ValueError):
        file_name = candidate.as_posix()
    else:
        file_name = file_name.replace("\\", "/")
    return f"{file_name}{separator}{suffix}" if separator else file_name


def _pytest_args_for_shard(
    pytest_args: list[str], nodeids: Iterable[str], project_root: Path
) -> list[str]:
    """Replace collection targets with one exact private shard membership."""
    targets = set(explicit_test_files(pytest_args) or [])
    default_option_values = {
        DEFAULT_PYTEST_ARGS[index + 1]
        for index, argument in enumerate(DEFAULT_PYTEST_ARGS[:-1])
        if argument in {"-p"}
    }
    default_targets = {
        argument.replace("\\", "/")
        for argument in DEFAULT_PYTEST_ARGS
        if not argument.startswith("-") and argument not in default_option_values
    }
    retained: list[str] = []
    for argument in strip_pytest_separator(pytest_args):
        normalized = argument.replace("\\", "/").split("::", 1)[0]
        if normalized in default_targets or (
            normalized in targets and normalized.endswith(".py")
        ):
            continue
        retained.append(argument)
    retained.extend(
        _shard_nodeid_for_private_cwd(nodeid, project_root)
        for nodeid in sorted(nodeids)
    )
    return retained


def _worker_state_report(path: Path) -> tuple[list[str], list[dict], str | None]:
    """Read and validate the child detector report, fail-closed."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        return [], [], f"worker state report ausente o ilegible: {exc}"
    if not isinstance(payload, dict) or not isinstance(payload.get("tests"), list):
        return [], [], "worker state report sin lista tests"
    nodeids: list[str] = []
    leaks: list[dict] = []
    for record in payload["tests"]:
        if not isinstance(record, dict) or not isinstance(record.get("nodeid"), str):
            return [], [], "worker state report contiene un registro invalido"
        if (
            not isinstance(record.get("baseline"), dict)
            or not isinstance(record.get("observed"), dict)
            or not isinstance(record.get("leaks"), list)
        ):
            return [], [], "worker state report sin baseline/observed/leaks"
        nodeids.append(record["nodeid"])
        leaks.extend(item for item in record["leaks"] if isinstance(item, dict))
    if len(nodeids) != len(set(nodeids)):
        return [], [], "worker state report contiene nodeids duplicados"
    return nodeids, leaks, None


def _run_shard_child(
    interpreter: str,
    pytest_args: list[str],
    paths: dict[str, Path],
    *,
    project_root: Path,
    captured_head: str,
    captured_hash: str,
) -> dict[str, object]:
    """Execute one direct pytest child and collect private evidence."""
    directory = paths["directory"]
    directory.mkdir(parents=True, exist_ok=True)
    paths["tmp"].mkdir(parents=True, exist_ok=True)
    paths["basetemp"].mkdir(parents=True, exist_ok=True)
    command = build_shard_command(
        interpreter,
        pytest_args,
        paths,
        project_root=project_root,
    )
    environment = _git_env_without_repo_identity()
    system_temp = Path(
        os.environ.get("TEMP", os.environ.get("TMP", tempfile.gettempdir()))
    ).resolve()
    environment.update(shard_child_environment(paths, project_root))
    environment["PYTEST_SAFE_SYSTEM_TEMP"] = str(system_temp)
    inherited_pythonpath = os.environ.get("PYTHONPATH")
    if inherited_pythonpath:
        environment["PYTHONPATH"] = (
            str(project_root) + os.pathsep + inherited_pythonpath
        )
    timeout: float | None
    try:
        timeout = float(os.environ.get("MAX_RUNTIME_SECONDS", "14400"))
    except (TypeError, ValueError):
        timeout = 14400.0
    output = ""
    try:
        completed = subprocess.run(  # noqa: S603 - command is coordinator-built
            command,
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        exit_code = int(completed.returncode)
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        output = (exc.stdout or "") + (exc.stderr or "")
    except OSError as exc:
        exit_code = 1
        output = f"worker launch failed: {exc}\n"
    with contextlib.suppress(OSError):
        paths["log"].write_text(output, encoding="utf-8")

    nodeids, leaks, report_error = _worker_state_report(paths["state"])
    nodeids = [_normalise_child_nodeid(nodeid, project_root) for nodeid in nodeids]
    result: dict[str, object] = {
        "nodeids": nodeids,
        "head_sha": captured_head,
        "collection_hash": captured_hash,
        "collected": len(nodeids),
        "exit_code": exit_code,
        "failed_test_ids": [],
        "error_test_ids": [],
        "failure_details": {},
        "command": command,
        "worker_cwd": str(directory),
        "worker_tmp": str(paths["tmp"]),
    }
    if report_error:
        result["state_report_missing"] = report_error
    if leaks:
        result["state_leaks"] = leaks
    metrics = parse_run_metrics(output)
    junit = _parse_junit_report(
        paths["junit"],
        project_root=project_root,
        failed_count=metrics.get("failed_count"),
        errors=metrics.get("errors"),
    )
    result.update(junit)
    if junit.get("enumeration_status") != "complete" and output:
        result["failed_test_ids"] = sorted(
            re.findall(r"^FAILED\s+(\S+)", output, flags=re.MULTILINE)
        )
        result["error_test_ids"] = sorted(
            re.findall(r"^ERROR\s+(\S+)", output, flags=re.MULTILINE)
        )
    return result


def _shard_lane_manifest(lane: Iterable[str]) -> dict[str, dict[str, object]]:
    """Mark only the declared lane as measured/hermetic for the planner."""
    return {
        file_name: {"duration_s": 1.0, "hermetico": "declarado"}
        for file_name in sorted(lane)
    }


def _prepare_shard_inputs(args) -> tuple[list[str], str | None, str, str]:
    """Resolve the same normalized pytest arguments used by capture/children."""
    effective_focal = getattr(args, "effective_focal", None)
    if effective_focal is None:
        raw_args, focal_reason = resolve_effective_focal_args(
            list(getattr(args, "pytest_args", [])),
            select_from_diff=bool(getattr(args, "select_from_diff", False)),
            focal_range=getattr(args, "focal_range", None),
        )
    else:
        raw_args, focal_reason = effective_focal
    normalized = normalize_pytest_args(raw_args, args.level)
    return normalized, focal_reason, pytest_args_mode(raw_args), str(PROJECT_ROOT)


def _build_shard_plans(
    collection: dict[str, object], lane: tuple[str, ...], shard_count: int
) -> list[dict[str, object]]:
    """Build and validate a deterministic plan whose parallel files are allowlisted."""
    nodeids = list(collection.get("nodeids", []))
    parallel, _serial = select_parallel_lane(nodeids, lane)
    validate_parallel_lane(nodeids, lane, parallel_nodeids=parallel)
    plans = _plan_shards(nodeids, _shard_lane_manifest(lane), shard_count)
    declared = set(lane)
    for plan in plans:
        if plan.get("mode") != "paralelo":
            continue
        for file_name in plan.get("files", []):
            if file_name not in declared:
                raise ValueError(
                    f"fichero no declarado en carril paralelo: {file_name}"
                )
    return plans


def _execute_shard_pass(
    *,
    interpreter: str,
    pytest_args: list[str],
    collection: dict[str, object],
    plans: list[dict[str, object]],
    run_dir: Path,
) -> dict[str, object]:
    """Execute every planned shard and reduce its private evidence."""
    project_root = Path(PROJECT_ROOT).resolve()
    captured_head = str(collection["head_sha"])
    captured_hash = str(collection["collection_hash"])
    results: list[dict[str, object]] = []
    for plan in plans:
        index = int(plan["index"])
        paths = shard_artifact_paths(run_dir, index)
        child_args = _pytest_args_for_shard(
            pytest_args, plan.get("nodeids", []), project_root
        )
        results.append(
            _run_shard_child(
                interpreter,
                child_args,
                paths,
                project_root=project_root,
                captured_head=captured_head,
                captured_hash=captured_hash,
            )
        )
    base = {
        "status": "started",
        "exit_code": 1,
        "level": "unit",
        "args_mode": pytest_args_mode(pytest_args),
        "pytest_args": list(pytest_args),
    }
    return compose_shard_summary(
        base,
        collection=collection["nodeids"],
        captured_head=captured_head,
        collection_hash=captured_hash,
        shard_results=results,
    )


def _calibration_lane_path(args) -> Path | None:
    """Resolve an explicit calibration lane, never defaulting to acceptance."""
    value = (
        getattr(args, "shards_calibration", False)
        if isinstance(getattr(args, "shards_calibration", False), str)
        else None
    )
    value = value or args.shard_lane
    return Path(value).expanduser().resolve() if value else None


def _calibration_artifact_dir() -> Path:
    """Return a durable ignored directory outside canonical last-run artifacts."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    directory = Path(RUNTIME_DIR) / "calibration" / f"run-{stamp}-{os.getpid()}"
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def _shard_artifact_dir() -> Path:
    """Create the durable private directory for one ordinary shard run.

    Before: the ordinary coordinator is about to execute one accepted shard
        plan and has not reserved a private summary directory.
    During: create a unique directory below ``RUNTIME_DIR / "shards"`` using
        the UTC timestamp and process id, without touching canonical seals.
    After: return an existing directory reserved exclusively for this run.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    directory = Path(RUNTIME_DIR) / "shards" / f"run-{stamp}-{os.getpid()}"
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def _run_shards_calibration(args) -> int:
    """Run two bounded shard passes without canonical runner reconciliation."""
    if args.level == "all" or args.xdist_workers is not None:
        print(
            "[pytest-safe] BLOQUEADO: --shards-calibration solo admite "
            "--level unit y no se combina con --xdist-workers.",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED
    lane_path = _calibration_lane_path(args)
    if lane_path is None:
        print(
            "[pytest-safe] BLOQUEADO: calibracion requiere --shard-lane "
            "(lane JSON versionada).",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED
    try:
        lane = load_shard_lane(lane_path)
        pytest_args, focal_reason, args_mode, project_root = _prepare_shard_inputs(args)
        interpreter = resolve_test_interpreter()
        collection = _capture_collection(
            Path(project_root), pytest_args, interpreter=interpreter
        )
        plans = _build_shard_plans(collection, lane, max(args.shards, 2))
        if not any(
            file_name in set(lane)
            for plan in plans
            for file_name in plan.get("files", [])
            if plan.get("mode") == "paralelo"
        ):
            raise ValueError("lane no aparece en la coleccion capturada")
        artifact_dir = _calibration_artifact_dir()
        serial_summary = _execute_shard_pass(
            interpreter=interpreter,
            pytest_args=pytest_args,
            collection=collection,
            plans=[
                {
                    "index": 0,
                    "mode": "serie",
                    "files": sorted(
                        {
                            str(nodeid).split("::", 1)[0]
                            for nodeid in collection["nodeids"]
                        }
                    ),
                    "nodeids": list(collection["nodeids"]),
                }
            ],
            run_dir=artifact_dir / "serial-reference",
        )

        def calibration_record(summary: dict[str, object]) -> dict[str, object]:
            """Convert one executed summary into comparable calibration evidence."""
            seal = summary.get("shard_seal")
            return {
                "head_sha": collection["head_sha"],
                "collection_hash": collection["collection_hash"],
                "pytest_args": pytest_args,
                "nodeids": collection["nodeids"] if isinstance(seal, dict) else [],
                "failed_test_ids": summary.get("failed_test_ids", []),
                "error_test_ids": summary.get("error_test_ids", []),
                "failure_details": summary.get("failure_details", {}),
                "complete": summary.get("status") == "finished"
                and isinstance(seal, dict),
                "summary": summary,
            }

        serial_reference = calibration_record(serial_summary)
        pass_records: list[dict[str, object]] = []
        for pass_number in (1, 2):
            summary = _execute_shard_pass(
                interpreter=interpreter,
                pytest_args=pytest_args,
                collection=collection,
                plans=plans,
                run_dir=artifact_dir / f"pass-{pass_number}",
            )
            pass_records.append(calibration_record(summary))
        comparison = compare_calibration_passes(pass_records, serial_reference)
        evidence = {
            "schema_version": SHARD_LANE_SCHEMA_VERSION,
            "mode": "shards-calibration",
            "accepted": bool(comparison.get("accepted")),
            "lane_path": str(lane_path),
            "lane_fingerprint": shard_lane_fingerprint(lane),
            "lane": list(lane),
            "head_sha": collection["head_sha"],
            "pytest_args": pytest_args,
            "focal_reason": focal_reason,
            "args_mode": args_mode,
            "collection_hash": collection["collection_hash"],
            "collection": collection["nodeids"],
            "serial_reference": serial_reference,
            "plans": plans,
            "comparison": comparison,
            "passes": pass_records,
            "canonical_artifacts_touched": False,
        }
        evidence_path = artifact_dir / "calibration.json"
        write_json(evidence_path, evidence, fsync=True)
        print(f"[pytest-safe] calibracion: evidencia en {evidence_path}")
        return 0 if comparison.get("accepted") else 1
    except (_ShardCaptureError, OSError, ValueError) as exc:
        print(
            f"[pytest-safe] BLOQUEADO: calibracion no verificable: {exc}",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED


def _run_shard_coordinator(args, acceptance: ShardAcceptanceRegistry) -> int:
    """Run the accepted ordinary coordinator and persist private evidence."""
    pytest_args, focal_reason, args_mode, project_root = _prepare_shard_inputs(args)
    interpreter = resolve_test_interpreter()
    run_dir = make_run_dir()
    run_dir.mkdir(parents=True, exist_ok=True)
    cross_exit, _cross_result = ensure_cross_worktree_slot(
        force_parallel=args.force_parallel,
        wait_lock=args.wait_lock,
        level=args.level,
        force_relevo=args.force_relevo,
    )
    if cross_exit is not None:
        return cross_exit
    lock = acquire_lock(force_unlock=args.force_unlock)
    artifact_dir: Path | None = None
    try:
        artifact_dir = _shard_artifact_dir()
        collection = _capture_collection(
            Path(project_root), pytest_args, interpreter=interpreter
        )
        plans = _build_shard_plans(collection, acceptance.parallel_files, args.shards)
        summary = _execute_shard_pass(
            interpreter=interpreter,
            pytest_args=pytest_args,
            collection=collection,
            plans=plans,
            run_dir=run_dir,
        )
        summary.update(
            {
                "started_at": iso_now(),
                "finished_at": iso_now(),
                "level": args.level,
                "args_mode": args_mode,
                "pytest_args": pytest_args,
                "focal_selection": (
                    {"requested": True, "reason": focal_reason}
                    if args.select_from_diff
                    else None
                ),
                "run_dir": str(run_dir),
                "lock": lock,
                "acceptance_registry": str(acceptance.path),
                "shard_plan": plans,
                "environment_at_start": _collect_environment(),
            }
        )
        allow_full_unit_reason = (
            getattr(args, "allow_full_unit", None) or ""
        ).strip() or None
        if allow_full_unit_reason:
            summary["allow_full_unit_reason"] = allow_full_unit_reason
        write_json(artifact_dir / "shard_summary.json", summary, fsync=True)
        emit_failure_footer(summary, artifact_path=artifact_dir / "shard_summary.json")
        return int(summary.get("exit_code", 1))
    except (_ShardCaptureError, OSError, ValueError) as exc:
        summary = {
            "status": "aborted",
            "exit_code": 1,
            "tested_commit_sha": _delivery_head_sha(),
            "level": args.level,
            "args_mode": args_mode,
            "pytest_args": pytest_args,
            "seal_error": str(exc),
        }
        if artifact_dir is None:
            with contextlib.suppress(OSError):
                artifact_dir = _shard_artifact_dir()
        if artifact_dir is not None:
            with contextlib.suppress(OSError):
                write_json(artifact_dir / "shard_summary.json", summary, fsync=True)
        return 1
    finally:
        remove_tree(run_dir)
        release_lock()
        release_cross_worktree_lock()


def _rehearsal_artifact_root() -> Path:
    """Create the isolated artifact root for one parallel rehearsal.

    Before: the caller has validated the rehearsal-only CLI contract.
    During: create one unique directory below ``.agent/runtime`` and reserve
        an audit lock owned by this process.
    After: return the directory; no canonical pytest-safe artifact is touched.
    """
    root = Path(RUNTIME_DIR).resolve().parent / "pytest-rehearsal"
    root.mkdir(parents=True, exist_ok=True)
    run_id = (
        f"run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')}-{os.getpid()}"
    )
    directory = root / run_id
    directory.mkdir()
    write_json(
        directory / "rehearsal.lock",
        {"pid": os.getpid(), "started_at": iso_now(), "run_id": run_id},
        fsync=True,
    )
    return directory


def _open_parallel_isolation() -> _ParallelIsolation:
    """Open the shared private isolation used by rehearsal and seal runs.

    Before: no child process has been started for the current parallel route.
    During: snapshot canonical runtime files, create the evidence directory
        and sandbox, and prepare the six inherited isolation variables.
    After: return immutable route metadata whose sandbox remains caller-owned.
    """
    canonical_before = _canonical_runtime_files()
    directory = _rehearsal_artifact_root()
    sandbox_root = _create_rehearsal_sandbox_root()
    env_overrides = {
        "PYTEST_SAFE_REHEARSAL_ROOT": str(sandbox_root),
        "PYTEST_SAFE_GIT_GUARD_RUN_ID": uuid.uuid4().hex,
        "PYTEST_SAFE_HEARTBEAT_DIR": str(directory / "heartbeats"),
        "PYTEST_SAFE_PROCESS_ROLE": "controller",
        "PYTEST_SAFE_STATE_REPORT": str(directory / "state.json"),
        "PYTEST_SAFE_LIVE_STATE_GUARD_DIR": str(directory / "live-state-guard"),
    }
    return _ParallelIsolation(
        canonical_before=canonical_before,
        directory=directory,
        sandbox_root=sandbox_root,
        env_overrides=env_overrides,
    )


def _collect_parallel_evidence(
    isolation: _ParallelIsolation, tests: Iterable[str]
) -> dict[str, object]:
    """Collect and persist all shared parallel isolation evidence.

    Before: the child has finished and its state reports are in the private
        evidence directory. ``tests`` are the ids with a result.
    During: combine process leaks, sandbox mismatches, canonical writes, xdist
        inheritance attempts, sys.path restoration reports, and the count of
        who ran each test: evidence nobody delivered is a leak nobody saw.
    After: write the two evidence JSON files and return the summary fields.
    """
    census, census_leaks = _worker_census(isolation.directory, PARALLEL_WORKERS, tests)
    leaks = [
        *census_leaks,
        *_rehearsal_leaks(isolation.directory),
        *_rehearsal_sandbox_mismatches(isolation.directory, isolation.sandbox_root),
        *_canonical_runtime_writes(isolation.canonical_before),
    ]
    inherit_attempts = _rehearsal_evidence(
        isolation.directory, "xdist_inherit_attempts"
    )
    restored = _rehearsal_evidence(isolation.directory, "sys_path_restored")
    write_json(isolation.directory / "fugas.json", leaks, fsync=True)
    write_json(
        isolation.directory / "intentos-herencia-xdist.json",
        inherit_attempts,
        fsync=True,
    )
    return {
        "leaks": leaks,
        "workers_observed": census,
        "xdist_inherit_attempts": inherit_attempts,
        "sys_path_restored_total": len(restored),
        "sys_path_restored": restored,
    }


def _canonical_parallel_command(command: list[str]) -> tuple[list[str], Path]:
    """Rebuild the only order that may run in parallel as the whole suite.

    Before: ``command`` is the order the caller wants to launch.
    During: take nothing from it but its private ``--basetemp``.
    After: return the expected order and that directory; without exactly one
        directory, an empty order, which matches nothing.
    """
    declared = [a for a in command if a.startswith("--basetemp=")]
    if len(declared) != 1:
        return [], Path()
    run_dir = Path(declared[0].split("=", 1)[1])
    expected, _runner = select_test_runner(
        sys.executable,
        normalize_pytest_args([], "all"),
        ["-n", str(PARALLEL_WORKERS), "--dist", "loadfile"],
        run_dir,
        _probe=True,
    )
    return expected, run_dir


def _stream_canonical_parallel(
    command: list[str], summary: dict[str, object]
) -> tuple[int, list[str], list[str], bool]:
    """Stream a canonical parallel run through the rehearsal isolation.

    Before: ``command`` is the selected pytest command and ``summary`` already
        identifies the canonical parallel run.
    During: refuse any order but the canonical one; stream to private evidence,
        publish evidence before canonical log copying, and fail closed on
        detected leaks. ``parallel_result`` keeps what this code saw, so that the
        seal can be contrasted with it (``parallel_contract.seal_problem``).
    After: return the same four-tuple as :func:`stream_pytest`; remove the
        sandbox after copying the fresh log and retain the evidence directory.
    """
    expected, run_dir = _canonical_parallel_command(command)
    problem = _noncanonical_command(command, expected)
    if problem:
        print(f"[pytest-safe] BLOQUEADO: {problem}", file=sys.stderr)
        summary["leaks"] = [{"kind": "noncanonical_command", "detail": problem}]
        return 1, [], [], False
    isolation = _open_parallel_isolation()
    private_log = isolation.directory / "pytest.log"
    result: tuple[int, list[str], list[str], bool] | None = None
    try:
        result = stream_pytest(
            command,
            log_path=private_log,
            env_overrides=isolation.env_overrides,
            terminate_tree=True,
        )
        _xml, _nodes, statuses = _sanitized_junit_payload(
            run_dir / "junit.xml", Path(PROJECT_ROOT)
        )
        evidence = _collect_parallel_evidence(isolation, statuses)
        summary.update(evidence)
        summary["parallel_evidence_dir"] = str(isolation.directory)
        if evidence["leaks"]:
            print(
                f"[pytest-safe] FUGAS PARALELAS: {len(evidence['leaks'])} "
                f"en {isolation.directory}"
            )
            if result[0] == 0:
                result = (1, result[1], result[2], result[3])
        summary["parallel_result"] = {
            "exit_code": result[0],
            "tests": len(statuses),
            "passed": sum(state == "passed" for state in statuses.values()),
            "workers": evidence["workers_observed"],
        }
        return result
    finally:
        try:
            if private_log.exists():
                shutil.copyfile(private_log, LAST_RUN_LOG)
            elif Path(LAST_RUN_LOG).exists():
                Path(LAST_RUN_LOG).unlink()
        finally:
            _remove_rehearsal_sandbox_root(isolation.sandbox_root)


def _create_rehearsal_sandbox_root() -> Path:
    """Create the per-run sandbox root of a rehearsal, outside the repository.

    Before: the evidence directory lives under ``.agent/runtime``, inside the
        repository, so it cannot host the sandboxes (``tests/conftest`` rejects
        a root that a test walking the tree could read).
    During: remove the roots of dead rehearsals of this checkout, then create
        one named after this process and a random token.
    After: return the new directory; the caller removes it when the run ends.
    """
    key = hashlib.sha256(str(_PROJECT_ROOT).encode("utf-8")).hexdigest()[:10]
    base = Path(os.environ.get("TEMP", tempfile.gettempdir())).resolve()
    base = base / f"orq-rehearsal-{key}"
    base.mkdir(parents=True, exist_ok=True)
    for stale in base.iterdir():
        owner = stale.name.split("-", 1)[0]
        if owner.isdigit() and not is_pid_running(int(owner)):
            _remove_rehearsal_sandbox_root(stale)
    root = base / f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    root.mkdir()
    return root


def _remove_rehearsal_sandbox_root(root: Path) -> None:
    """Remove a sandbox root, clearing the read-only bit git sets on objects."""

    def _clear_readonly(func, path, _exc) -> None:
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            func(path)

    shutil.rmtree(root, onerror=_clear_readonly)


def _rehearsal_sandbox_mismatches(
    directory: Path, sandbox_root: Path
) -> list[dict[str, object]]:
    """Return the processes whose sandbox was not under the rehearsal root.

    Before: every process of the rehearsal has written its state report.
    During: compare the root each process says it used, not the one requested.
    After: a non-empty list means the run is not evidence of isolation.
    """
    mismatches: list[dict[str, object]] = []
    for path in sorted(directory.glob("state-*.json")):
        try:
            used = json.loads(path.read_text(encoding="utf-8")).get("runtime_root")
        except (OSError, UnicodeError, ValueError, AttributeError):
            continue  # already reported as unreadable by _rehearsal_leaks
        if not isinstance(used, str) or sandbox_root not in Path(used).parents:
            mismatches.append(
                {"kind": "sandbox_root", "report": path.name, "observed": used}
            )
    return mismatches


def _rehearsal_live_lock(path: Path) -> bool:
    """Read one canonical lock and report whether its owner is alive."""
    try:
        payload = read_json(path)
        return is_pid_running(int(payload.get("pid", 0) or 0))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return False


def _wait_for_rehearsal_admission(wait_lock: int | None) -> int | None:
    """Reject or wait for live canonical locks without writing canonical state.

    Before: ``wait_lock`` is the caller's explicit wait budget.
    During: inspect only the existing pytest-safe and cross-worktree locks.
    After: return ``None`` when the rehearsal may proceed, otherwise the
        canonical temporary-failure exit code.
    """
    deadline = None if wait_lock is None else time.monotonic() + max(wait_lock, 0)
    while True:
        blockers = [
            path
            for path in (Path(LOCK_FILE), Path(CROSS_WORKTREE_LOCK_FILE))
            if path.exists() and _rehearsal_live_lock(path)
        ]
        if not blockers:
            return None
        if deadline is None or time.monotonic() >= deadline:
            print(
                "[pytest-safe] FALLO CERRADO: ensayo bloqueado por lock vivo: "
                + ", ".join(str(path) for path in blockers),
                file=sys.stderr,
            )
            return EX_TEMPFAIL
        time.sleep(min(10.0, max(0.1, deadline - time.monotonic())))


def _canonical_runtime_files() -> dict[str, tuple[int, int]]:
    """Return size and mtime of every file under the canonical pytest-safe."""
    root = Path(RUNTIME_DIR).resolve()
    files: dict[str, tuple[int, int]] = {}
    for folder, _folders, names in os.walk(root):
        for path in (Path(folder) / name for name in names):
            with contextlib.suppress(OSError):  # removed between walk and stat
                info = path.stat()
                key = path.relative_to(root).as_posix()
                files[key] = (info.st_size, info.st_mtime_ns)
    return files


def _canonical_runtime_writes(
    before: dict[str, tuple[int, int]],
) -> list[dict[str, object]]:
    """Report every canonical pytest-safe file touched since ``before``.

    WOT-2026-069k. Before: the snapshot was taken before the first child.
    During: compare the WHOLE directory, not a list of known names, so a child
        that lost its rehearsal environment is caught whatever it writes.
    After: a non-empty list makes the rehearsal fail. A canonical run started
        meanwhile in this checkout is reported too: it contended with it.
    """
    after = _canonical_runtime_files()
    return [
        {"kind": "canonical_runtime_write", "path": name}
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    ]


def _rehearsal_evidence(directory: Path, field: str) -> list[dict[str, object]]:
    """Collect the xdist inheritance attempts of every state report.

    Before: the processes of the rehearsal have written their reports.
    During: add the report name to each ``nodeid``/``variables`` record.
    After: return evidence, not leaks: the attempt was cut before the child
        started. Reports without the field are leaks (:func:`_rehearsal_leaks`).
    """
    attempts: list[dict[str, object]] = []
    for path in sorted(directory.glob("state-*.json")):
        try:
            values = json.loads(path.read_text(encoding="utf-8")).get(field)
        except (OSError, UnicodeError, ValueError, AttributeError):
            continue  # already reported as unreadable by _rehearsal_leaks
        if isinstance(values, list):
            attempts.extend(
                {"report": path.name, **value}
                for value in values
                if isinstance(value, dict)
            )
    return attempts


def _rehearsal_leaks(directory: Path) -> list[dict[str, object]]:  # noqa: C901
    """Aggregate per-process leak reports emitted by conftest."""
    leaks: list[dict[str, object]] = []
    reports = sorted(directory.glob("state-*.json"))
    roles: set[str] = set()
    for path in reports:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            leaks.append({"report": str(path), "kind": "unreadable"})
            continue
        if isinstance(payload, dict) and isinstance(payload.get("process_role"), str):
            roles.add(payload["process_role"])
        if not isinstance(payload, dict) or not isinstance(
            payload.get("xdist_inherit_attempts"), list
        ):
            leaks.append({"report": path.name, "kind": "missing_xdist_evidence"})
        for record in payload.get("tests", []) if isinstance(payload, dict) else []:
            if not isinstance(record, dict):
                continue
            for leak in record.get("leaks", []):
                if isinstance(leak, dict):
                    leaks.append(  # noqa: PERF401 - add report attribution
                        {
                            "report": path.name,
                            "nodeid": record.get("nodeid"),
                            **leak,
                        }
                    )
    if "controller" not in roles:
        leaks.append({"kind": "missing_state_report", "process_role": "controller"})
    if "worker" not in roles:
        leaks.append({"kind": "missing_state_report", "process_role": "worker"})
    return leaks


# WOT-2026-069z: workers of the rehearsal, of each accepted trial and of the
# registry. Same commit, 29 December: 2645 s with 8 and 3097 s with 4, no reds.
# It lives here so that changing it expires the trials already saved.
PARALLEL_WORKERS = 8


def _tree_state() -> tuple[str, str] | None:
    """Read HEAD and the pending changes of the measured tree.

    Before: the project root is a git checkout. During: the same reading that the
        serial seal does, without the live collaboration files.
    After: return ``(head, status)``, or ``None`` when git cannot answer.
    """
    try:
        state = _invariant_capture_state(
            Path(PROJECT_ROOT).resolve(), ignore_paths=frozenset(_LIVE_SURFACES_REL)
        )
    except Exception:
        return None
    return state.head, state.status.strip()


def _run_parallel_rehearsal(args) -> int:
    """Run the parallel loadfile rehearsal without canonical side effects.

    Before: ``--parallel-rehearsal`` has been parsed and its incompatible
        options have been rejected before any lock or runtime write.
    During: collect the canonical all-level nodeids, execute them with exactly
        ``PARALLEL_WORKERS`` xdist workers and ``loadfile``, and write all evidence below the
        rehearsal run directory.
    After: return pytest's result code (or a fail-closed diagnostic code). Any
        file written under the canonical ``pytest-safe`` meanwhile is a leak.
    """
    if args.level != "all":
        print("--parallel-rehearsal requiere --level all", file=sys.stderr)
        return 2
    if args.shards != 1 or args.xdist_workers is not None:
        print(
            "--parallel-rehearsal es incompatible con --shards y --xdist-workers",
            file=sys.stderr,
        )
        return 2
    raw_args = strip_pytest_separator(list(args.pytest_args))
    if explicit_test_files(raw_args):
        print(
            "--parallel-rehearsal no admite ficheros pytest explicitos",
            file=sys.stderr,
        )
        return 2

    lock_exit = _wait_for_rehearsal_admission(args.wait_lock)
    if lock_exit is not None:
        return lock_exit

    interpreter = resolve_test_interpreter()
    fingerprints = _tree_fingerprints(interpreter)
    tree_before = _tree_state()
    pytest_args = normalize_pytest_args([], "all")
    command: list[str] = []
    isolation = _open_parallel_isolation()
    directory = isolation.directory
    # pytest EMPTIES --basetemp when it starts: it must never be the evidence
    # directory, where the lock, the heartbeats and the reports already live.
    run_dir = isolation.sandbox_root / "run"
    env_overrides = isolation.env_overrides
    try:
        captured_environment = {name: os.environ.get(name) for name in env_overrides}
        os.environ.update(env_overrides)
        try:
            collection = _capture_collection(
                Path(PROJECT_ROOT).resolve(), pytest_args, interpreter=interpreter
            )
        finally:
            for name, value in captured_environment.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        write_json(directory / "collection.json", collection, fsync=True)
        command, runner = select_test_runner(
            interpreter,
            pytest_args,
            ["-n", str(PARALLEL_WORKERS), "--dist", "loadfile"],
            run_dir,
        )
        if runner != "pytest":
            raise RuntimeError("parallel rehearsal requires pytest, not unittest")
        exit_code, failed_ids, error_ids, timed_out = stream_pytest(
            command,
            log_path=directory / "pytest.log",
            env_overrides=env_overrides,
            terminate_tree=True,
        )
        metrics = parse_run_metrics(
            (directory / "pytest.log").read_text(encoding="utf-8")
        )
        safe_xml, _junit_nodes, statuses = _sanitized_junit_payload(
            run_dir / "junit.xml", Path(PROJECT_ROOT)
        )
        if safe_xml is not None:
            (directory / "junit-sanitized.xml").write_bytes(safe_xml)
        evidence = _collect_parallel_evidence(isolation, statuses)
        leaks = evidence["leaks"]
        tree_after = _tree_state()
        inherit_attempts = evidence["xdist_inherit_attempts"]
        measurement = {
            "tested_commit_sha": collection["head_sha"],
            "interpreter_kind": classify_interpreter_kind(
                interpreter, Path(PROJECT_ROOT)
            ),
            "collection_hash": collection["collection_hash"],
            "nodeids": collection["nodeids"],
            "statuses": statuses,
            "test_statuses": statuses,
            "status": "aborted" if timed_out else "finished",
            "exit_code": exit_code,
            "passed": metrics.get("passed"),
            "skipped": metrics.get("skipped"),
            "failed_count": metrics.get("failed_count"),
            "errors": metrics.get("errors"),
            # pytest.ini sets ``-rs``: no FAILED/ERROR line reaches the stream.
            "failed_test_ids": failed_ids
            or sorted(node for node, state in statuses.items() if state == "failed"),
            "error_test_ids": error_ids
            or sorted(node for node, state in statuses.items() if state == "error"),
            "xdist": _xdist_measurement_from_command(command),
            "leaks": leaks,
            "workers_observed": evidence["workers_observed"],
            # None: it could not be read. Only False says the commit was measured.
            "stamp_tree_dirty": None
            if tree_before is None or tree_after is None
            else tree_before != tree_after or bool(tree_after[1]),
            "xdist_inherit_attempts": inherit_attempts,
            "sys_path_restored_total": evidence["sys_path_restored_total"],
            "sys_path_restored": evidence["sys_path_restored"],
            "huellas": fingerprints,
        }
        write_json(directory / "measurement.json", measurement, fsync=True)
        restored_files = {
            str(r.get("nodeid")).split("::")[0] for r in evidence["sys_path_restored"]
        }
        print(
            f"[pytest-safe] ensayo paralelo: {len(leaks)} fugas; sys.path restaurado "
            f"tras {evidence['sys_path_restored_total']} tests de "
            f"{len(restored_files)} ficheros"
        )
        print(f"[pytest-safe] ensayo paralelo: evidencia en {directory}")
        return int(exit_code or (1 if leaks else 0))
    except (_ShardCaptureError, OSError, RuntimeError, ValueError) as exc:
        write_json(
            directory / "measurement.json",
            {
                "status": "aborted",
                "exit_code": 1,
                "error": str(exc),
                "xdist": _xdist_measurement_from_command(command),
                "huellas": fingerprints,
            },
            fsync=True,
        )
        print(f"[pytest-safe] ensayo no verificable: {exc}", file=sys.stderr)
        return 1
    finally:
        _remove_rehearsal_sandbox_root(isolation.sandbox_root)


_RUNTIME_SNAPSHOT_EXCLUDED_DIRS: frozenset[str] = frozenset({"pytest-safe"})
# Live-session files written by .agent/hooks/native_stop_hook.py:
# verification_mode.json, espera_checklist_mode.json, espera_observations.json,
# and verification_observations.json. They are first-level runtime sentinels,
# not test-owned canonical state.
_RUNTIME_SNAPSHOT_SESSION_HOOK_FILES: frozenset[str] = frozenset(
    {
        "verification_mode.json",
        "espera_checklist_mode.json",
        "espera_observations.json",
        "verification_observations.json",
    }
)


def snapshot_canonical_state() -> dict[str, str]:
    """Snapshot canonical collaboration files and runtime top-level before the suite runs.

    Barrier (CEM class B - state leak): some historical tests wrote to the
    REAL .agent/collaboration/ and .agent/runtime/ of the motor instead of
    tmp_path. Capturing content before and comparing after turns that silent
    leak into a visible failure with the offending delta.

    WOT-2026-020f: also snapshots ``*_WOT-*.md`` files (recursive) so a staged
    deletion of an AUDIT_WOT-*/PLAN_WOT-* artifact during the suite is detected.

    WOT-2026-091a: extends the barrier to regular files at the top-level of
    ``_AGENT_DIR / "runtime"`` (non-recursive) so that fixtures written by
    tests into the motor's real .agent/runtime/ (e.g. builder_session.json,
    circuit_breaker.json) are also detected. Excludes directories listed in
    ``_RUNTIME_SNAPSHOT_EXCLUDED_DIRS`` (currently only "pytest-safe", which
    holds the runner's own artefacts) and
    ``_RUNTIME_SNAPSHOT_SESSION_HOOK_FILES`` (the four live-session hook
    sentinels written at runtime top-level).

    CTL-2026-012j: WOT files are keyed by their path RELATIVE to the collab dir
    (e.g. ``_archive/plan_audit/AUDIT_WOT-2026-015l.md``), not by basename. The
    prior basename key made ``check_canonical_state_leak`` look up
    ``collab / name`` (the root), so archived files living under ``_archive/``
    were never found at compare time and were reported as a false leak even
    when unchanged -- turning a green suite (0 failed) into exit 1. The 4
    canonical files stay keyed by basename (they live at the collab root).

    Key schema:
      - collaboration: ``collaboration/<relative-path>`` (e.g.
        ``collaboration/STATE.md``, ``collaboration/_archive/plan_audit/AUDIT_WOT-2026-015l.md``)
      - runtime top-level: ``runtime/<filename>`` (e.g. ``runtime/builder_session.json``)
    """
    _RECURSIVE_SCAN_OMISSIONS.clear()
    snapshot: dict[str, str] = {}
    collab = _AGENT_DIR / "collaboration"
    for name in ("STATE.md", "TURN.md", "work_plan.md", "execution_log.md"):
        path = collab / name
        with contextlib.suppress(OSError):
            snapshot[f"collaboration/{name}"] = path.read_text(
                encoding="utf-8", errors="replace"
            )
    for wot_file in _iter_rglob_tolerant(
        collab, "*_WOT-*.md", scan="snapshot_canonical_state"
    ):
        try:
            rel = wot_file.relative_to(collab).as_posix()
        except ValueError:
            rel = wot_file.name
        with contextlib.suppress(OSError):
            snapshot[f"collaboration/{rel}"] = wot_file.read_text(
                encoding="utf-8", errors="replace"
            )
    # WOT-2026-091a: snapshot regular files at the top-level of runtime/.
    snapshot.update(_snapshot_runtime_top_level())
    # WOT-2026-100k-fix (H4): snapshot ALL regular files at the top-level of
    # collaboration/ (non-recursive), not just the 4 canonical. This prevents
    # false-positive leaks in destinos with extra top-level files (e.g.
    # notifications.md, review_queue.md, backlog.md).
    if collab.is_dir():
        for entry in collab.iterdir():
            if entry.is_dir():
                continue
            ckey = f"collaboration/{entry.name}"
            if ckey not in snapshot:
                with contextlib.suppress(OSError):
                    snapshot[ckey] = entry.read_text(encoding="utf-8", errors="replace")
    return snapshot


def _snapshot_runtime_top_level() -> dict[str, str]:
    """Snapshot regular files at the top-level of ``_AGENT_DIR / "runtime"``.

    WOT-2026-091a: non-recursive by design -- directories are always skipped
    and entries whose name is in ``_RUNTIME_SNAPSHOT_EXCLUDED_DIRS`` are
    skipped too (currently only "pytest-safe", which holds the runner's own
    artefacts).  WOT-2026-091h: entries whose name is in
    ``_RUNTIME_SNAPSHOT_SESSION_HOOK_FILES`` (the four live-session hook
    sentinels) are skipped as well.  Entries are excluded by name, not by
    full path: a future runner artefact landing at the top-level must be
    added there explicitly so the barrier keeps ignoring it.
    """
    snapshot: dict[str, str] = {}
    runtime_dir = _AGENT_DIR / "runtime"
    if not runtime_dir.is_dir():
        return snapshot
    for entry in sorted(runtime_dir.iterdir()):
        if (
            entry.is_dir()
            or entry.name in _RUNTIME_SNAPSHOT_EXCLUDED_DIRS
            or entry.name in _RUNTIME_SNAPSHOT_SESSION_HOOK_FILES
        ):
            continue  # non-recursive; exclude runner artefacts and hook sentinels
        try:
            snapshot[f"runtime/{entry.name}"] = entry.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            snapshot[f"runtime/{entry.name}"] = ""
    return snapshot


def check_canonical_state_leak(snapshot: dict[str, str]) -> list[str]:  # noqa: C901
    """Compare canonical files and runtime top-level against the pre-suite snapshot.

    WOT-2026-091a: keys are resolved relative to ``_AGENT_DIR`` (not
    ``collab``), so both ``collaboration/...`` and ``runtime/...`` keys
    resolve correctly.  Detects file deletion (None sentinel) and new files
    (key not in snapshot).  Runtime entries are always excluded if their name
    is in ``_RUNTIME_SNAPSHOT_EXCLUDED_DIRS`` (the runner's ``pytest-safe``
    directory) or ``_RUNTIME_SNAPSHOT_SESSION_HOOK_FILES`` (the four exact
    live-session hook sentinels).

    Returns a list of leaked file keys (content changed, newly created, or
    deleted during the run).
    """
    leaked: list[str] = []
    for key, before in snapshot.items():
        path = _AGENT_DIR / key
        try:
            after = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            after = None  # file deleted during the run
        if after != before:
            leaked.append(key)
    # WOT-2026-091a: detect NEW files at runtime top-level that were not in
    # the snapshot. The snapshot only covers files that existed before the run;
    # a test that creates a new file in runtime/ must also be caught.
    runtime_dir = _AGENT_DIR / "runtime"
    if runtime_dir.is_dir():
        for entry in runtime_dir.iterdir():
            if (
                entry.is_dir()
                or entry.name in _RUNTIME_SNAPSHOT_EXCLUDED_DIRS
                or entry.name in _RUNTIME_SNAPSHOT_SESSION_HOOK_FILES
            ):
                continue  # exclude runner artefacts and exact hook sentinels
            rkey = f"runtime/{entry.name}"
            if rkey not in snapshot:
                # New file in runtime/ is always a leak (even 0-byte: key not
                # in snapshot -> newly created).
                leaked.append(rkey)
    # WOT-2026-091a H4: detect NEW WOT files at the top-level of collaboration/
    # (the rglob in snapshot covers recursive, but top-level files that appeared
    # during the run must be caught).  Also catch any other top-level file that
    # exists now but was not in the snapshot.
    collab_dir = _AGENT_DIR / "collaboration"
    if collab_dir.is_dir():
        for entry in collab_dir.iterdir():
            if entry.is_dir():
                continue
            ckey = f"collaboration/{entry.name}"
            if ckey not in snapshot and entry.is_file():
                leaked.append(ckey)
    return leaked


def main() -> int:  # noqa: C901
    """Run the safe pytest coordinator.

    Before: command-line arguments are parsed but no focal selection or shared
        lock, preflight, rehearsal or calibration operation has been performed.
    During: apply the role gate immediately after parsing, resolve focal
        arguments once before the lock, and reuse that result for the run.
        Status and cleanup-only remain free unless paired with a test-running
        rehearsal or calibration mode.
    After: return the runner exit code and persist normal run evidence when a
        real run proceeds.
    """
    args = parse_args()
    role_gate_exit = _role_gate_exit(args)
    if role_gate_exit is not None:
        return role_gate_exit
    # This branch must run before any canonical registry, lock, preflight or
    # last-run operation: incompatible rehearsal invocations are rejected with
    # zero effects on pytest-safe state.
    if getattr(args, "parallel_rehearsal", False):
        return _run_parallel_rehearsal(args)
    # Calibration is a separate pilot path. It must not load/reconcile the
    # canonical run state before deciding whether its bounded invocation is
    # legal, and it never emits a closing seal.
    if getattr(args, "shards_calibration", False):
        return _run_shards_calibration(args)
    suite_preflight_gate: dict[str, object] | None = None
    acceptance, acceptance_reason, acceptance_path = _load_shard_acceptance_registry(
        args.shard_acceptance_registry
    )
    if args.shards > 1 and acceptance is None:
        print(
            f"[pytest-safe] BLOQUEADO (exit {EX_SHARDS_BLOCKED}): "
            f"{SHARDS_BLOCKED_MESSAGE} Registro de aceptacion ausente o "
            f"invalido en {acceptance_path} ({acceptance_reason}).",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED
    if args.level == "all" and args.shards > 1:
        print(
            f"[pytest-safe] BLOQUEADO (exit {EX_SHARDS_BLOCKED}): "
            "--level all debe ejecutarse exclusivamente en serie; "
            "--shards > 1 no puede producir un sello canonico.",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED
    if args.level == "all" and args.xdist_workers is not None and acceptance is None:
        print(
            f"[pytest-safe] BLOQUEADO (exit {EX_SHARDS_BLOCKED}): "
            f"{SHARDS_BLOCKED_MESSAGE} La opcion --xdist-workers con "
            f"--level all requiere un registro de aceptacion aligerada "
            f"valido en {acceptance_path} ({acceptance_reason}).",
            file=sys.stderr,
        )
        return EX_SHARDS_BLOCKED
    _abort_on_mismatch()
    ensure_runtime_dir()
    if _runs_suite(args):
        if _is_canonical_parallel(read_json(Path(LAST_RUN_JSON))):
            _reconcile_dead_run()
        pre_suite_exit = _pre_suite_env_gate(args)
        if pre_suite_exit is not None:
            return pre_suite_exit
    if _canonical_suite_gate_applies(args):
        suite_preflight_gate = run_suite_preflight_gate()
        print(
            f"[pytest-safe] Puerta de la suite completa: "
            f"{suite_preflight_gate.get('verdict', 'sin veredicto')}: "
            f"{suite_preflight_gate.get('reason', 'sin motivo')}"
        )
        if suite_preflight_gate.get("blocked"):
            print(
                "[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): puerta de "
                "consumidores no satisfactoria. "
                + "; ".join(
                    str(reason)
                    for reason in suite_preflight_gate.get("blocking_reasons")
                    or ["evidencia no verificable"]
                ),
                file=sys.stderr,
            )
            return _write_pre_suite_consumer_block(args, suite_preflight_gate)
        gitleaks_exit = _pre_suite_gitleaks_gate(args)
        if gitleaks_exit is not None:
            return gitleaks_exit
    if args.status:
        print_status(build_status_payload())
        return 0

    cleanup = cleanup_known_temp_dirs()

    if args.cleanup_only:
        print("Cleanup terminado.")
        print(f"Eliminados: {len(cleanup['removed'])}")
        if cleanup["failed"]:
            print(f"No eliminados: {len(cleanup['failed'])}")
            for item in cleanup["failed"]:
                print(f"- {item['path']}: {item['error']}")
            print("Consulta el estado con --status antes de relanzar pytest.")
            return 1
        return 0

    effective_focal = getattr(args, "effective_focal", None)
    if effective_focal is None:
        raw_pytest_args, focal_reason = resolve_effective_focal_args(
            list(args.pytest_args),
            select_from_diff=args.select_from_diff,
            focal_range=args.focal_range,
        )
    else:
        raw_pytest_args, focal_reason = effective_focal
    allow_full_unit_reason = (
        getattr(args, "allow_full_unit", None) or ""
    ).strip() or None
    if (
        args.level == "unit"
        and not args.dry_run
        and not has_valid_test_selector(raw_pytest_args)
        and not allow_full_unit_reason
    ):
        print(
            "[pytest-safe] BLOQUEADO (exit 2): --level unit necesita un selector "
            "focal tras --, por ejemplo -- <ficheros de test> (fichero, nodeid, "
            "subdirectorio de tests/ o -k expr). Para autorizar la suite unit "
            "completa, usa --allow-full-unit <MOTIVO> con un motivo no vacio.",
            file=sys.stderr,
        )
        return 2

    if args.shards > 1:
        # Ordinary shard execution has private evidence only; canonical state
        # belongs exclusively to the serial closing path.
        return _run_shard_coordinator(args, acceptance)

    # WOT-2026-062e (Pieza B): reconcile dead runs BEFORE acquiring a new lock.
    # If last-run.json shows status=started with a dead PID, mark it aborted
    # and append to run_history so the telemetry is complete.
    _reconcile_dead_run()

    suite_floor = None
    suite_floor_delivery_root = None
    if _runs_suite(args) and pytest_args_mode(raw_pytest_args) == DEFAULT_ARGS_MODE:
        try:
            suite_floor_delivery_root = _delivery_repo_root()
            suite_floor = load_suite_floor(suite_floor_delivery_root)
        except SuiteFloorInvalidError as exc:
            print(
                "[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): fichero "
                f"{SUITE_FLOOR_RELATIVE} invalido ({exc}). Corrige el fichero "
                "y declara un entero positivo en min_collected_all.",
                file=sys.stderr,
            )
            return _write_suite_floor_invalid_block(
                args, pytest_args_mode(raw_pytest_args), str(exc)
            )

    cross_exit, _cross_lock_result = ensure_cross_worktree_slot(
        force_parallel=args.force_parallel,
        wait_lock=args.wait_lock,
        level=args.level,
        force_relevo=args.force_relevo,
    )
    if cross_exit is not None:
        return cross_exit

    lock = acquire_lock(force_unlock=args.force_unlock)
    if args.xdist_workers is not None:
        try:
            pre_args_mode = pytest_args_mode(raw_pytest_args)
            pre_requested_files = explicit_test_files(raw_pytest_args)
            _, pre_xdist_meta = resolve_xdist(
                args.xdist_workers,
                args.level,
                pre_args_mode,
                acceptance=acceptance,
                requested_files=pre_requested_files,
            )
            if _is_canonical_parallel(
                {
                    "level": args.level,
                    "args_mode": pre_args_mode,
                    "xdist": pre_xdist_meta,
                }
            ):
                retry_reason = _canonical_parallel_retry_block(_delivery_head_sha())
                if retry_reason:
                    release_lock()
                    release_cross_worktree_lock()
                    print(f"[pytest-safe] {retry_reason}", file=sys.stderr)
                    return EX_SHARDS_BLOCKED
        except Exception:
            release_lock()
            release_cross_worktree_lock()
            raise
    run_dir = make_run_dir()

    args_mode = pytest_args_mode(raw_pytest_args)
    try:
        suite_warning = canonical_suite_warning(args.level, args_mode)
    except Exception as exc:
        print(
            "[pytest-safe] AVISO NO_VERIFICABLE: no se pudo construir el aviso "
            f"de suite ({exc}); la corrida continúa sin cambios.",
            file=sys.stderr,
        )
    else:
        if suite_warning:
            print(suite_warning, file=sys.stderr)
    requested_files = explicit_test_files(raw_pytest_args)
    pytest_args = normalize_pytest_args(raw_pytest_args, args.level)
    # WOT-2026-011e: opt-in xdist for an explicit unit subset only; auditable
    # fallback to serial otherwise. Never touches the canonical close path.
    xdist_workers, xdist_meta = resolve_xdist(
        args.xdist_workers,
        args.level,
        args_mode,
        acceptance=acceptance,
        requested_files=requested_files,
    )
    xdist_flags = ["-n", str(xdist_workers)] if xdist_workers else []
    if xdist_workers and xdist_meta.get("dist") == "loadfile":
        xdist_flags.extend(["--dist", "loadfile"])
    # CTL-2026-007b (Fase 2.4): run the suite with the delivery repo's
    # interpreter so the destination's deps are present. Falls back to
    # sys.executable for the motor/single-repo case.
    # WOT-2026-014b: runner-detection seam. select_test_runner falls back to
    # unittest discover only when the resolved interpreter lacks pytest. An
    # unconfirmed probe blocks before any runner command is built. For
    # interpreters that DO have pytest the command matches the
    # historic construction plus the --durations=25 telemetry flag (WOT-2026-021t).
    _chosen_interpreter = resolve_test_interpreter()
    try:
        command, _runner = select_test_runner(
            _chosen_interpreter,
            pytest_args,
            xdist_flags,
            run_dir,
            test_dir=default_test_target().rstrip("/"),
        )
    except PytestProbeError as exc:
        return _block_unconfirmed_pytest(args, args_mode, str(exc))
    if _runner == "unittest" and _is_canonical_parallel(
        {"level": args.level, "args_mode": args_mode, "xdist": xdist_meta}
    ):
        xdist_meta = {
            **xdist_meta,
            "enabled": False,
            "workers": None,
            "dist": "serial",
            "fallback_reason": (
                "level=all default_discovery remains serial: unittest runner"
            ),
        }
    if _runner == "unittest":
        print(unittest_fallback_reason(_chosen_interpreter))

    # WOT-2026-017a: capture the baseline failed_test_ids from the previous
    # last-run.json (if it exists and has the field) BEFORE this run overwrites
    # it. This becomes field B for the subset comparison in pre_handoff_guard.
    #
    # LIMITATION (R3 - carry-forward, not commit-base): baseline_failed_test_ids
    # is the failed_test_ids of the run IMMEDIATELY PRECEDING this one, NOT
    # necessarily the run against the ticket's base commit. If intermediate runs
    # occurred during the ticket (e.g. a run with uncommitted work_plan.md that
    # triggered spurious gate failures), those transient ids become the baseline
    # for the NEXT run. The operational mitigation is to ensure that a clean run
    # (against an unmodified tree, with all collaboration artifacts committed)
    # executes immediately before handoff so that the baseline reflects the true
    # pre-existing failure set, not transient states.
    # WOT-2026-040t (Pieza 4): snapshot the delivery tree BEFORE the suite. The
    # suite runs pytest with cwd=PROJECT_ROOT over the LIVE working tree for
    # minutes (371s measured 2026-07-25), and a concurrent flight can stash or
    # reset inside that window -- which is how the contaminated 8-failed run
    # happened. Failing to snapshot must never abort the run: an unavailable
    # snapshot degrades to "cannot verify", never to a false "verified stable".
    _audit_state_pre = None
    _audit_state_pre_repr = None
    # WOT-2026-073e (Pieza b): exclude the runner's own seal/log from the
    # audit window so the runner's writes do not invalidate its own measurement.
    # WOT-2026-079c: tambien excluye las superficies vivas de colaboracion
    # (work_plan.md, TURN.md, STATE.md, execution_log.md, notifications.md,
    # review_queue.md) para que el sello sobreviva a escrituras de sesion
    # close en arboles compartidos: la ventana de medicion dura minutos y
    # otra sesion puede modificar esas rutas durante la corrida. Sin la
    # exclusion, el sello invalida resultados legitimos (falso negativo).
    _delivery_root = _delivery_repo_root()
    _ignore_paths: frozenset[str] = frozenset()
    for _lp in (LAST_RUN_JSON, LAST_RUN_LOG):
        with contextlib.suppress(ValueError):
            _ignore_paths = _ignore_paths | frozenset(
                [str(_lp.resolve().relative_to(_delivery_root)).replace("\\", "/")]
            )
    # Superficies vivas canonicas (pre_handoff_guard.py::LIVE_SURFACES_REL):
    # muchas DE ESTAS rutas son trackeadas en el destino (work_plan.md,
    # execution_log.md, TURN.md, STATE.md, notifications.md, review_queue.md,
    # backlog.md, archive/, _archive/); las excluye el auditor porque el sello
    # no debe invalidar si una sesion las modifica durante la ventana de
    # medicion (un cierre commitea backlog.md o archive/ en el mismo minuto).
    for _v in _LIVE_SURFACES_REL:
        _ignore_paths = _ignore_paths | frozenset([_v])
    try:
        _audit_state_pre = _invariant_capture_state(
            _delivery_root, ignore_paths=_ignore_paths
        )
        _audit_state_pre_repr = {
            "head": _audit_state_pre.head,
            "status_entries": len(_audit_state_pre.status.splitlines()),
            "head_reflog_len": _audit_state_pre.head_reflog_len,
        }
    except Exception as exc:
        _audit_state_pre_repr = {"unavailable": str(exc)}
        # WOT-2026-040t (review): without this line the post-check is skipped
        # and the run prints a normal green, so a consumer reading only the exit
        # code cannot tell "verified stable" from "never verified". Say it on
        # stdout. Still non-blocking -- telemetry must never fail a suite -- but
        # it must not be silent either.
        print(
            "[pytest-safe] AVISO: no se pudo fotografiar el arbol antes de la "
            f"corrida ({exc}). El invariante pre/post NO se verificara: este "
            "resultado es 'no verificado', no 'verificado estable'."
        )

    _current_commit = _delivery_head_sha()
    _baseline_failed: list[str] = []
    _baseline_commit: str | None = None
    _baseline_declared = False
    _prev: dict = {}
    if LAST_RUN_JSON.exists():
        try:
            _prev = json.loads(LAST_RUN_JSON.read_text(encoding="utf-8"))
            if not isinstance(_prev, dict):
                _prev = {}
        except Exception:
            _prev = {}

    _explicit_base = args.baseline_base
    if _explicit_base:
        _explicit_base = _explicit_base.strip().lower()
        _prev_baseline = _prev.get("baseline_commit")
        _prev_baseline_norm = (
            _prev_baseline.strip().lower() if isinstance(_prev_baseline, str) else None
        )
        _prev_tested = _prev.get("tested_commit_sha")
        _prev_tested_norm = (
            _prev_tested.strip().lower() if isinstance(_prev_tested, str) else None
        )
        if _prev_baseline_norm == _explicit_base:
            _baseline_failed = list(_prev.get("baseline_failed_test_ids") or [])
        elif _prev_tested_norm == _explicit_base:
            _leaks_reason = _previous_run_leaks(_prev)
            if _leaks_reason is None:
                _baseline_failed = list(_prev.get("failed_test_ids") or [])
            else:
                print(
                    f"[pytest-safe] baseline declared: {_leaks_reason} -> "
                    "baseline vacio (fail-closed)"
                )
        else:
            print(
                "[pytest-safe] baseline declared sin fuente heredable -> "
                "baseline vacio (fail-closed)"
            )
        _baseline_commit = _explicit_base
        _baseline_declared = True
    elif (
        isinstance(_prev.get("baseline_commit"), str)
        and _current_commit is not None
        and _prev["baseline_commit"].strip().lower() == _current_commit.strip().lower()
    ):
        _baseline_failed = list(_prev.get("baseline_failed_test_ids") or [])
        _baseline_commit = _current_commit
        _baseline_declared = bool(_prev.get("baseline_declared"))
    elif _current_commit is not None:
        _baseline_commit = _current_commit
        _baseline_declared = False
        _prev_baseline = _prev.get("baseline_commit")
        if not isinstance(_prev_baseline, str) or not _prev_baseline.strip():
            print(
                "[pytest-safe] baseline reset: prev baseline_commit ausente o "
                "desconocido -> baseline vacio (fail-closed)"
            )
        else:
            print(
                "[pytest-safe] baseline reset: prev baseline_commit != commit "
                "actual -> baseline vacio (fail-closed)"
            )
    else:
        print(
            "[pytest-safe] baseline reset: commit actual no resoluble -> "
            "baseline vacio (fail-closed)"
        )

    _da_value, _da_reason = resolve_delivery_authority()
    if _da_reason != "metadata_field":
        print(
            f"[pytest-safe] delivery_authority={_da_value} ({_da_reason})",
            file=sys.stderr,
        )
    # WOT-2026-069g (I1): la ETA se deriva de duraciones YA medidas en el
    # historico comparable (techo de una ventana reciente de duration_s). Se imprime antes de
    # lanzar el hijo para que el primer receptor sea el operador en vivo.
    print(
        f"[pytest-safe] {suite_eta_note(RUN_HISTORY_JSONL, args.level, args_mode, xdist_meta, classify_interpreter_kind(_chosen_interpreter, _PROJECT_ROOT))}",
        file=sys.stderr,
    )
    env_at_start = _collect_environment()
    _apply_sleep_preflight(args.level, env_at_start)
    summary = {
        "started_at": iso_now(),
        # WOT-2026-069g (I1): el interprete usado, como clase (venv-local u
        # otro). El path completo NO va a run_history: la fila es telemetria
        # agregada y el path solo aporta ruido de usuario/maquina.
        "interpreter_kind": classify_interpreter_kind(
            _chosen_interpreter, _PROJECT_ROOT
        ),
        "delivery_authority": _da_value,
        "delivery_authority_reason": _da_reason,
        "lock": lock,
        # WOT-2026 (coordinacion cross-worktree, punto 2 del contrato de
        # `propuesta_coordinacion_suites_crossworktree.md` Fase C): un bypass
        # `--force-parallel` deja un marcador de override SEPARADO del lock
        # ajeno (la funcion nunca escribe ni borra sobre el lock de otra
        # sesion); el registro vive aqui, por corrida, y es auditable.
        "cross_worktree": {
            "acquired": _cross_lock_result.acquired,
            "forced_parallel_override": bool(
                args.force_parallel and not _cross_lock_result.acquired
            ),
            "conflict_holder": (
                None
                if _cross_lock_result.holder is None
                else dataclasses.asdict(_cross_lock_result.holder)
            ),
        },
        "relevo_lock": {
            "acquired": getattr(_cross_lock_result, "relevo_holder", None) is None
            or getattr(_cross_lock_result, "forced_relevo_override", None) is not None,
            "forced_relevo_override": getattr(
                _cross_lock_result, "forced_relevo_override", None
            ),
            "conflict_holder": (
                None
                if getattr(_cross_lock_result, "relevo_holder", None) is None
                else dataclasses.asdict(_cross_lock_result.relevo_holder)
            ),
        },
        "level": args.level,
        "args_mode": args_mode,
        "default_discovery_target": default_test_target()
        if args_mode == DEFAULT_ARGS_MODE
        else None,
        "pytest_args": pytest_args,
        # WOT-2026-010l: when focal selection ran, record whether it produced a
        # subset or fell open, with the auditable reason.
        "focal_selection": (
            {"requested": True, "fell_open": bool(focal_reason), "reason": focal_reason}
            if args.select_from_diff
            else None
        ),
        # WOT-2026-011e: xdist request/enablement metadata so review can see
        # whether parallelization ran, with how many workers, or why it fell back.
        "xdist": xdist_meta,
        "huellas": _tree_fingerprints(_chosen_interpreter),
        "command": command,
        "cleanup_before": cleanup,
        "run_id": uuid.uuid4().hex,
        # WOT-2026-010c: record the motor HEAD this run tested, so the
        # canonical-suite handoff gate can verify freshness by SHA (not by
        # timestamp). Provisional at run start; the tree must not change DURING
        # the run. WOT-2026-040n re-resolves this field when the measurement
        # window closes (see "re-stamp" below), so a content-preserving rewrite
        # by the mutating pre-commit hooks -- which happens AFTER the window --
        # does not make a legitimately-green suite look stale.
        "tested_commit_sha": _current_commit,
        # WOT-2026-040n (review A-1): declare the stamp PROVISIONAL from the
        # start. The re-stamp below lives inside the `try`, so a crash or a
        # Ctrl-C jumps straight to the `finally`, which persists this summary
        # with the run-start SHA. Without this field that stale stamp would be
        # written with exactly the same confidence as a validated one. It is
        # overwritten with "revalidated_at_window_close" only when the window
        # actually closed clean.
        "stamp_scope": "provisional_at_run_start",
        # WOT-2026-040t (Pieza 4): the line above says "the tree must not
        # change" -- until now a NORM nobody enforced. audit_state_pre is the
        # snapshot that turns it into a MECHANISM: it is compared after the run
        # and an INVALIDATED verdict is recorded if the tree moved.
        "audit_state_pre": _audit_state_pre_repr,
        # WOT-2026-014b: informative field; does not change gate contract.
        "runner": _runner,
        "status": "started",
        # WOT-2026-062e (Pieza A): environment snapshot at run start.
        # Written with fsync so it persists even if the process is killed.
        "environment_at_start": env_at_start,
    }
    if args.passed_explanation:
        summary["explanation"] = args.passed_explanation
    if allow_full_unit_reason:
        summary["allow_full_unit_reason"] = allow_full_unit_reason
    if _runner == "unittest":
        summary["runner_reason"] = unittest_fallback_reason(_chosen_interpreter)
    if "PYTHONIOENCODING" in os.environ:
        summary["pre_suite"] = {
            "blocked": False,
            "allow_env": bool(args.allow_env),
            "env_inherited": ["PYTHONIOENCODING"],
        }
    write_json(LAST_RUN_JSON, summary, fsync=True)

    # WOT-2026-062e (Pieza C): preflight RAM warning (non-blocking).
    _emit_env_preflight(summary.get("environment_at_start", {}))
    _clock_monitor = _start_clock_gap_monitor(args.level)

    espera_state = None
    try:
        if args.dry_run:
            print_default_discovery_notice(args_mode)
            print("Comando pytest:")
            print(" ".join(command))
            summary["status"] = "dry-run"
            write_json(LAST_RUN_JSON, summary)
            return 0

        print(f"[pytest-safe] Proyecto: {PROJECT_ROOT}")
        print(f"[pytest-safe] Lock: {LOCK_FILE}")
        print(f"[pytest-safe] Temp: {run_dir}")
        print_default_discovery_notice(args_mode)
        print(f"[pytest-safe] Ejecutando: {' '.join(command)}")
        espera_state = _espera_disarm(_AGENT_DIR.parent) if _runs_suite(args) else None
        if suite_preflight_gate is not None:
            current, reason = suite_preflight_evidence_current(suite_preflight_gate)
            if not current:
                suite_preflight_gate["blocked"] = True
                suite_preflight_gate.setdefault("blocking_reasons", []).append(reason)
                summary["suite_preflight"] = suite_preflight_gate
                if _is_canonical_parallel(summary):
                    summary["status"] = "pre_suite_blocked"
                print(
                    "[pytest-safe] PRE-SUITE BLOQUEADO (exit 78): la evidencia "
                    f"de consumidores quedo obsoleta: {reason}",
                    file=sys.stderr,
                )
                return EX_PRE_SUITE_BLOCKED
        state_snapshot = snapshot_canonical_state()
        try:
            _cpu_counters_start = _read_cpu_counters()
        except Exception:
            _cpu_counters_start = None
        canonical_parallel = _is_canonical_parallel(summary)
        if canonical_parallel:
            exit_code, failed_ids, error_ids, timed_out = _stream_canonical_parallel(
                command, summary
            )
        else:
            exit_code, failed_ids, error_ids, timed_out = stream_pytest(command)
        # WOT-2026-109a: load averaged over the pytest window and the foreign
        # pytest sessions alive when it ended. Fail-open: telemetry only.
        # Declared up front so a failing probe leaves an explicit None, not a
        # missing key (every other probe degrades to None + a declared error).
        summary["cpu_load_run_avg_pct"] = None
        summary["foreign_pytest_at_end"] = None
        try:
            summary["cpu_load_run_avg_pct"] = _cpu_load_between(
                _cpu_counters_start, _read_cpu_counters()
            )
            summary["foreign_pytest_at_end"] = _probe_foreign_pytest()[0]
        except Exception:  # noqa: S110 - telemetry must not abort the run
            pass
        summary["status"] = "finished"
        summary["exit_code"] = exit_code
        # WOT-2026-077a (Blocker 1): an internal MAX_RUNTIME_SECONDS exceedance
        # must not be recorded as `status: finished` indistinguishable from a
        # normal completion.
        if timed_out:
            summary["status"] = "timeout"
            summary["timed_out"] = True
        if (
            _runner == "unittest"
            and not timed_out
            and exit_code == 0
            and unittest_declares_zero_tests(_read_last_run_log_text())
        ):
            exit_code = 5
            summary["exit_code"] = exit_code
        # WOT-2026-055j: un `exit_code: 5` (pytest: NINGUN TEST RECOLECTADO) no
        # puede quedar registrado como `status: finished` indistinguible de una
        # corrida legitima. Ver helper _mark_no_tests_collected.
        _mark_no_tests_collected(exit_code, summary)
        # WOT-2026-021w: enrich the summary with pass/skip/fail counts + duration
        # + top-slowest, parsed ONCE from the log stream_pytest just wrote. These
        # feed both last-run.json and the run-history append. Fail-soft: a parse
        # failure leaves the fields at their None/[] defaults, never aborts.
        try:
            _metrics = parse_run_metrics(
                LAST_RUN_LOG.read_text(encoding="utf-8")
                if LAST_RUN_LOG.exists()
                else ""
            )
            summary.update(_metrics)
            # WOT-2026-022h: sanity signal for silent telemetry degradation. If the
            # suite finished green (exit_code == 0) but the summary line yielded NO
            # passed count, the regex almost certainly stopped matching pytest's
            # output format -- run-history would fill with counts=None WITHOUT any
            # signal, mitigated only by the fail-soft defaults. Emit a WARNING (not
            # an abort: the non-goal is to preserve fail-soft) so the degradation is
            # visible instead of silent.
            if exit_code == 0 and _metrics.get("passed") is None:
                summary["telemetry_sanity_warning"] = (
                    "exit_code==0 but parse_run_metrics found no 'passed' count; "
                    "the pytest summary-line regex may no longer match the output "
                    "format (run-history telemetry would be empty)."
                )
                print(
                    "[pytest-safe] WARNING: telemetria vacia inesperada "
                    "(exit 0 pero passed=None): el formato de la linea resumen de "
                    "pytest pudo cambiar; revise _parse_pytest_summary_line.",
                    file=sys.stderr,
                )
        except Exception:  # noqa: S110 - telemetry enrichment must not abort
            pass
        exit_code = _apply_suite_floor(
            suite_floor,
            run_dir,
            summary,
            exit_code,
            suite_floor_delivery_root,
        )
        # WOT-2026-017a: persist node-ids of failed tests so pre_handoff_guard
        # can compare them against the baseline (D2/D3). Always a list; empty
        # when exit_code==0 or when no FAILED lines appeared in the stream.
        if _runner == "pytest":
            # WOT-2026-017c: the XML is the authoritative source for failed
            # and error node-ids. The stream regexes remain visual telemetry,
            # but cannot safely identify results when pytest's ``-rs`` hides
            # the short summary.
            _summary_failed_count = summary.get("failed_count")
            _summary_errors = summary.get("errors")
            if summary.get("duration_s") is not None:
                # Pytest omits zero-valued categories from its summary line;
                # a parsed duration proves that the count line itself exists.
                _summary_failed_count = _summary_failed_count or 0
                _summary_errors = _summary_errors or 0
            summary.update(
                _parse_junit_report(
                    run_dir / "junit.xml",
                    project_root=Path(PROJECT_ROOT),
                    failed_count=_summary_failed_count,
                    errors=_summary_errors,
                )
            )
        else:
            # unittest has no JUnit report. Preserve its existing stream
            # fields while keeping the new details field type-stable.
            summary["failed_test_ids"] = failed_ids
            summary["error_test_ids"] = error_ids
            summary["failure_details"] = {}
            summary["enumeration_status"] = "not_applicable"
        # WOT-2026-017a: persist the failed_test_ids that were on disk before
        # this run so the guard can use them as baseline B for subset comparison.
        summary["baseline_failed_test_ids"] = _baseline_failed
        summary["baseline_commit"] = _baseline_commit
        summary["baseline_declared"] = _baseline_declared

        # Barrier: fail the run if the suite mutated canonical collaboration
        # state of the motor (state-leak tests writing outside tmp_path).
        leaked = check_canonical_state_leak(state_snapshot)
        if leaked:
            summary["state_leak"] = leaked
            print(
                "[pytest-safe] STATE LEAK: la suite modifico archivos canonicos "
                f"en {_AGENT_DIR!s}: {', '.join(leaked)}. "
                "Algun test escribe fuera de tmp_path. Restaura con git checkout "
                "y biseca el test culpable."
            )
            if exit_code == 0:
                exit_code = 1
                summary["exit_code"] = exit_code

        # WOT-2026-040t (Pieza 4): close the invariant. If the delivery tree
        # moved while the suite ran, this result describes no single state and
        # must be REPEATED -- it is neither green nor red. Recorded as
        # audit_window_invalidated so a consumer can tell "invalid" from
        # "failed": treating a contaminated run as a content verdict is exactly
        # the 2026-07-25 mistake (three verdicts, one tree, all meaningless).
        if _audit_state_pre is not None:
            try:
                _invariant_verify_unchanged(
                    _delivery_root, _audit_state_pre, ignore_paths=_ignore_paths
                )
            except _AuditInvariantViolation as exc:
                summary["audit_window_invalidated"] = str(exc)
                print(f"[pytest-safe] {exc}")
                if exit_code == 0:
                    exit_code = 1
                    summary["exit_code"] = exit_code
            except Exception as exc:
                summary["audit_window_invalidated"] = None
                summary["audit_window_check_error"] = str(exc)

        # WOT-2026-040n: re-stamp tested_commit_sha now that the measurement
        # window is CLOSED. The stamp used to be captured only at run start,
        # i.e. on the wrong side of the mutating pre-commit hooks
        # (end-of-file-fixer, mixed-line-ending, trailing-whitespace,
        # ruff-format). Those hooks rewrite the tree between the stamp and the
        # commit, so the commit produced a HEAD the stamp could never match and
        # pre_handoff_guard fired `stale_run` on legitimate work -- an
        # AVOIDABLE full-suite re-run, observed in 2 of 2 closeouts.
        #
        # This REORDERS the stamping point; it does not relax the freshness
        # gate. The asymmetry is the whole point, and it is load-bearing:
        #   * tree moved DURING the suite (stash/reset/checkout) -> the 040t
        #     invariant already invalidated the run above, and the guard below
        #     keeps `tested_commit_sha` at its run-start value, so the result
        #     stays invalid. Re-stamping here would have laundered exactly the
        #     contaminated run 040t exists to catch.
        #   * tree only reformatted by hooks AFTER the window -> not
        #     contamination of the measurement, just a post-measurement
        #     content-preserving rewrite; the stamp is allowed to describe the
        #     tree that was actually measured.
        # Requires POSITIVE proof of stability, not merely absence of a
        # violation: when the pre-snapshot was unavailable (_audit_state_pre is
        # None) the window is "not verified", and re-stamping there would
        # assert a stability nobody measured -- the same laundering, reached by
        # a different route. Keep the run-start value in that case.
        # Fail-open: if the delivery HEAD cannot be resolved, keep the
        # run-start value rather than blanking a field the gate depends on.
        if (
            _audit_state_pre is not None
            and not summary.get("audit_window_invalidated")
            and not summary.get("audit_window_check_error")
        ):
            _restamped = _delivery_head_sha()
            if _restamped:
                summary["tested_commit_sha"] = _restamped
                # WOT-2026-040n (review A-1/A-2): the SHA alone cannot say what
                # it MEANS. Two stamps that look identical -- one validated at
                # window close, one persisted by the `finally` after a crash or
                # Ctrl-C -- would otherwise be indistinguishable to any
                # consumer. Record the provenance explicitly, and with it the
                # tree state the stamp actually describes: a re-stamp over a
                # DIRTY tree still names a commit the working tree does not
                # match (status_entries is already 1 in the motor, so this is
                # a real case, not a hypothetical one).
                summary["stamp_scope"] = "revalidated_at_window_close"
                try:
                    _post = _invariant_capture_state(
                        _delivery_root, ignore_paths=_ignore_paths
                    )
                    summary["stamp_tree_dirty"] = bool(_post.status.strip())
                    summary["stamp_status_entries"] = len(_post.status.splitlines())
                except Exception as exc:
                    summary["stamp_tree_dirty"] = None
                    summary["stamp_scope_error"] = str(exc)
        return exit_code
    finally:
        if espera_state is not None:
            _espera_restore(espera_state)
        cleanup_after = {"removed": [], "failed": []}
        if run_dir.exists():
            summary["run_dir"] = str(run_dir)
            telemetry = persist_run_telemetry(summary, run_dir)
            if telemetry.get("telemetry_status") != "unavailable":
                for key in (
                    "collection_hash",
                    "nodeids",
                    "test_statuses",
                    "junit_sha256",
                ):
                    summary[key] = telemetry.get(key)
            ok, error = remove_tree(run_dir)
            if ok:
                cleanup_after["removed"].append(str(run_dir))
            else:
                cleanup_after["failed"].append({"path": str(run_dir), "error": error})
        else:
            summary.pop("run_dir", None)
        summary["finished_at"] = iso_now()
        summary["cleanup_after"] = cleanup_after
        try:
            summary["clock_gap"] = (
                _clock_monitor.stop() if _clock_monitor is not None else None
            )
        except Exception:
            summary["clock_gap"] = None
        write_json(LAST_RUN_JSON, summary)
        # WOT-2026-021w: append this run to the run-history evolutivo. Placed
        # AFTER last-run.json is written and is fully fail-open (its own
        # try/except) so it can never abort the run nor block release_lock().
        append_run_history(summary)
        # WOT-2026-031a: emit the suite performance regression REPORT (INFORMATIVE,
        # fail-open, never affects exit_code). Placed AFTER append_run_history so
        # it reads a history that already includes this run. NOT a blocking gate.
        suite_regression = emit_suite_regression_report()
        if isinstance(suite_regression, dict):
            summary["suite_regression"] = suite_regression
            # Keep the existing write and stdout order; this second additive
            # write persists the report after it has been calculated.
            write_json(LAST_RUN_JSON, summary)
        if suite_preflight_gate is not None:
            suite_preflight = emit_suite_preflight_report(suite_preflight_gate)
        else:
            suite_preflight = emit_suite_preflight_report()
        if isinstance(suite_preflight, dict):
            summary["suite_preflight"] = suite_preflight
            write_json(LAST_RUN_JSON, summary)
        emit_failure_footer(summary)
        release_lock()
        release_cross_worktree_lock()


if __name__ == "__main__":
    sys.exit(main())
