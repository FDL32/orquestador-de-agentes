"""Read-only census guard for the basic pipeline residue roots.

Before: the project root, motor root and pipeline identifier identify the
pipeline whose basic roots are to be inspected.
During: enumerate only the approved CO, worktree, sandbox and short-delivery
roots, create deterministic file/tree hashes, and classify every discovered
candidate with the closed four-class vocabulary.
After: print a hashable census and one explicit ``VERDICT`` line; this module
never removes, moves, archives or otherwise mutates a residue.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

p7_common = importlib.import_module("scripts.flight.p7_common")


CLASSES = frozenset({"BORRAR", "ARCHIVAR", "CONSERVAR", "DECISION_USUARIO"})
ALLOWED_BRANCH_PREFIXES = ("triaje/", "builder/", "implantador/")
CO_NAME_PREFIX = "co"
DEFAULT_BARRIDOS = Path("D:/flight_archive/worktrees/barridos.jsonl")
# Timeout ceiling prevents a loaded host from hanging the close indefinitely;
# it is not a performance measurement.
WORKTREE_LIST_TIMEOUT_S = 300


class NoVerifiableError(ValueError):
    """The pipeline window cannot be established from its durable state."""


class GitWorktreeDiscoveryError(NoVerifiableError):
    """Git worktree enumeration failed and the residue photo is incomplete."""


sys.dont_write_bytecode = True


@dataclass(frozen=True)
class Candidate:
    """One basic root selected for census.

    Before: ``path`` names an existing basic root and ``kind`` is supplied by
    the closed discovery rules.
    During: no mutation occurs; the candidate is converted to a manifest row.
    After: the immutable description can be classified and hashed.
    """

    path: Path
    kind: str


def _canonical(value: Any) -> bytes:
    """Before: ``value`` contains JSON-compatible census data.
    During: serialize it with stable keys and separators.
    After: return the exact UTF-8 bytes used by every census hash.
    """

    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    """Before: ``value`` is the byte representation to attest.
    During: calculate SHA-256 without touching the source.
    After: return the lowercase hexadecimal digest.
    """

    return hashlib.sha256(value).hexdigest()


def _tree_manifest(root: Path) -> list[dict[str, Any]]:
    """Before: ``root`` is an existing regular directory candidate.
    During: walk it without following reparse points and record only relative
    path, size and mtime for regular files.  This is deliberately a structural
    manifest: unlike the original ficha's content manifest, it never reads
    file bytes, which keeps L2 bounded for large worktrees.
    After: return deterministic structural rows; junctions/reparse points and
    their descendants are omitted rather than followed or failed closed.
    """

    if not root.is_dir() or p7_common.is_reparse_or_link(root):
        raise ValueError(f"raiz no es un directorio regular: {root}")
    rows: list[dict[str, Any]] = []
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(
            name
            for name in dirs
            if not p7_common.is_reparse_or_link(current_path / name)
        )
        files[:] = sorted(files)
        for name in files:
            path = current_path / name
            if p7_common.is_reparse_or_link(path) or not path.is_file():
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            rows.append(
                {
                    "mtime_ns": info.st_mtime_ns,
                    "rel": path.relative_to(root).as_posix(),
                    "size": info.st_size,
                }
            )
    return sorted(rows, key=lambda row: (row["rel"], row.get("dir", False)))


def _candidate_digest(path: Path) -> tuple[str, list[dict[str, Any]] | None]:
    """Before: ``path`` is an existing candidate.
    During: hash a file directly or hash a structural directory manifest.
    After: return the digest and optional manifest without reading directory
    file contents; a regular standalone file retains its direct byte hash.
    """

    if p7_common.is_reparse_or_link(path):
        raise ValueError(f"candidato enlazado: {path}")
    if path.is_dir():
        manifest = _tree_manifest(path)
        return _sha256_bytes(_canonical(manifest)), manifest
    if path.is_file():
        return _sha256_bytes(path.read_bytes()), None
    raise ValueError(f"candidato inexistente o no regular: {path}")


def _classification(
    kind: str,
    *,
    worktree_live: bool = False,
    session_registry_available: bool = True,
) -> tuple[str | None, str, str]:
    """Before: ``kind`` comes from the closed basic census selectors.
    During: map recognized selectors to one closed class and its rationale.
    After: return ``(class, reason, rule)``; unknown selectors stay unclassified
    instead of receiving a fail-open default.
    """

    if kind == "worktree" and worktree_live:
        return (
            "CONSERVAR",
            "worktree citado por una sesion ACTIVA o en PAUSADA",
            "ticket-vivo-session-registry",
        )
    if kind == "worktree" and not session_registry_available:
        return (
            "DECISION_USUARIO",
            "registro de sesiones ausente o ilegible; retirada no verificable",
            "session-registry-fail-closed",
        )
    rules = {
        "co": (
            "BORRAR",
            "codigo regenerable del corte sin cita viva en el censo basico",
            "regenerable-co-scratch",
        ),
        "worktree": (
            "BORRAR",
            "worktree regenerable de rama de triaje o implementacion",
            "regenerable-pipeline-worktree",
        ),
        "sandbox": (
            "ARCHIVAR",
            "evidencia de tests/sandbox que puede estar citada por la bitacora",
            "evidencia-tests-sandbox",
        ),
        "delivery": (
            "CONSERVAR",
            "arbol corto de entrega y respaldo unico del pipeline",
            "respaldo-unico-entrega",
        ),
        "decision": (
            "DECISION_USUARIO",
            "resto cuya retirada o archivo requiere ratificacion del usuario",
            "decision-usuario-pendiente",
        ),
    }
    return rules.get(
        kind,
        (None, "resto sin clase reconocida", "sin-regla-reconocida"),
    )


def _entry(
    candidate: Candidate,
    *,
    live_worktrees: set[str] | None = None,
    session_registry_available: bool = True,
) -> dict[str, Any]:
    """Before: ``candidate`` identifies a readable basic root.
    During: collect its class, rationale, content/tree hash and manifest.
    After: return one self-contained, serializable census entry.
    """

    path = candidate.path.resolve()
    digest, manifest = _candidate_digest(path)
    live_worktrees = live_worktrees or set()
    residue_class, reason, rule = _classification(
        candidate.kind,
        worktree_live=os.path.normcase(str(path)) in live_worktrees,
        session_registry_available=session_registry_available,
    )
    entry: dict[str, Any] = {
        "class": residue_class,
        "kind": candidate.kind,
        "path": str(path),
        "reason": reason,
        "rel": path.as_posix(),
        "rule": rule,
        "sha256": digest,
    }
    if manifest is not None:
        entry["manifest"] = manifest
    entry["entry_sha256"] = _sha256_bytes(_canonical(entry))
    return entry


def validate_report(report: dict[str, Any]) -> None:
    """Before: ``report`` is a decoded census report.
    During: validate the closed class vocabulary, row hashes and list hash.
    After: return only for an internally consistent report; otherwise raise
    ``ValueError`` so invented/open classes cannot pass silently.
    """

    entries = report.get("entries")
    if not isinstance(entries, list):
        raise ValueError("entries debe ser una lista")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("cada entrada debe ser un objeto")
        residue_class = entry.get("class")
        if residue_class is not None and residue_class not in CLASSES:
            raise ValueError(f"clase fuera de la lista cerrada: {residue_class}")
        if (
            not str(entry.get("reason", "")).strip()
            or not str(entry.get("rule", "")).strip()
        ):
            raise ValueError("cada entrada necesita motivo y regla")
        without_hash = dict(entry)
        actual = without_hash.pop("entry_sha256", None)
        expected = _sha256_bytes(_canonical(without_hash))
        if actual != expected:
            raise ValueError("hash de entrada no coincide")
    expected_list = _sha256_bytes(_canonical(entries))
    if report.get("list_sha256") != expected_list:
        raise ValueError("hash de lista no coincide")


def census(
    candidates: Iterable[Candidate],
    *,
    pipeline: str,
    live_worktrees: Iterable[Path] = (),
    session_registry_available: bool = True,
) -> dict[str, Any]:
    """Before: ``candidates`` is the selected basic-root photo.
    During: deduplicate paths, emit deterministic entries and classify unknowns
    as dirty without deleting or changing any source.
    After: return a validated ``LIMPIO``/``SUCIO`` report with list and entry
    hashes.
    """

    unique: dict[str, Candidate] = {}
    for candidate in candidates:
        if p7_common.is_reparse_or_link(candidate.path):
            continue
        key = os.path.normcase(str(candidate.path.resolve()))
        existing = unique.get(key)
        if existing is None or (
            candidate.kind == "delivery" and existing.kind == "worktree"
        ):
            unique[key] = candidate
    live_worktree_keys = {
        os.path.normcase(str(Path(path).resolve())) for path in live_worktrees
    }
    entries = [
        _entry(
            unique[key],
            live_worktrees=live_worktree_keys,
            session_registry_available=session_registry_available,
        )
        for key in sorted(unique, key=os.path.normcase)
    ]
    report: dict[str, Any] = {
        "entries": entries,
        "pipeline": pipeline,
        "schema": "pipeline-residue-census-v1",
        "status": "LIMPIO"
        if all(entry["class"] is not None for entry in entries)
        else "SUCIO",
    }
    report["list_sha256"] = _sha256_bytes(_canonical(entries))
    validate_report(report)
    return report


def _pipeline_created_at(project_root: Path, pipeline: str) -> float:
    """Before: ``project_root`` and ``pipeline`` identify a close state.
    During: read and parse its timezone-aware ``created_at`` field.
    After: return epoch seconds, or raise ``NoVerifiableError`` before any
    residue discovery when the durable window cannot be established.
    """

    state_path = (
        project_root / ".agent" / "runtime" / "pipeline_close" / pipeline / "state.json"
    )
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        value = data.get("created_at") if isinstance(data, dict) else None
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (OSError, TypeError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise NoVerifiableError(
            f"created_at ausente o ilegible en state.json: {state_path}"
        ) from exc
    if parsed.tzinfo is None:
        raise NoVerifiableError(f"created_at sin zona horaria: {state_path}")
    return parsed.timestamp()


def _creation_time(path: Path) -> float:
    """Before: ``path`` is a candidate root.
    During: read the platform creation timestamp used for the pipeline window.
    After: return ``st_ctime`` without opening or modifying candidate content.
    """

    return path.stat().st_ctime


def filter_candidates_by_window(
    candidates: Iterable[Candidate], *, created_after: float
) -> list[Candidate]:
    """Before: candidates are basic roots and ``created_after`` is state time.
    During: retain only CO/worktree roots created at or after the window; other
    kinds are retained because their inclusion follows an admitted parent/root.
    After: return the temporal photo without hashing or reading file bytes.
    """

    filtered: list[Candidate] = []
    for candidate in candidates:
        if candidate.kind not in {"co", "worktree"}:
            filtered.append(candidate)
            continue
        try:
            if _creation_time(candidate.path) >= created_after:
                filtered.append(candidate)
        except OSError:
            continue
    return filtered


def _session_registry_state(project_root: Path) -> tuple[set[Path], bool]:
    """Before: ``project_root`` contains zero or more flight registries.
    During: load every parseable ``sessions`` list and collect ACTIVA/PAUSADA paths.
    After: return live worktree roots and whether at least one registry was
    legible; an absent/corrupt complete registry set is fail-closed metadata.
    """

    active: set[Path] = set()
    valid_registries = 0
    registry_glob = (project_root / ".agent" / "runtime" / "flight").glob(
        "*/session_registry.json"
    )
    for registry_path in sorted(registry_glob):
        if p7_common.is_reparse_or_link(registry_path):
            continue
        try:
            data = json.loads(registry_path.read_text(encoding="utf-8"))
            sessions = data.get("sessions") if isinstance(data, dict) else None
            if not isinstance(sessions, list):
                continue
        except (OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
            continue
        valid_registries += 1
        for session in sessions:
            if not isinstance(session, dict) or session.get("status") not in (
                "ACTIVA",
                "PAUSADA",
            ):
                continue
            worktree = session.get("worktree")
            if isinstance(worktree, str) and worktree.strip():
                try:
                    active.add(Path(worktree).resolve())
                except OSError:
                    continue
    return active, valid_registries > 0


def _git_worktrees(motor_root: Path) -> list[tuple[Path, str]]:
    """Before: ``motor_root`` may be a Git checkout.
    During: read porcelain worktree records and retain approved branch names.
    After: return path/branch pairs; an unavailable or failed Git probe raises
    ``GitWorktreeDiscoveryError`` so an incomplete photo cannot pass as clean.
    """

    try:
        git = shutil.which("git")
        if not git:
            raise GitWorktreeDiscoveryError(
                "git no esta disponible para enumerar worktrees"
            )
        completed = subprocess.run(  # noqa: S603
            [git, "-C", str(motor_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=WORKTREE_LIST_TIMEOUT_S,
        )
    except GitWorktreeDiscoveryError:
        raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitWorktreeDiscoveryError(
            f"no se pudo enumerar worktrees con git: {exc}"
        ) from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or f"rc={completed.returncode}"
        raise GitWorktreeDiscoveryError(
            f"git worktree list fallo al enumerar worktrees: {detail}"
        )
    result: list[tuple[Path, str]] = []
    current: Path | None = None
    for line in completed.stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[9:].strip())
        elif line.startswith("branch refs/heads/") and current is not None:
            branch = line[len("branch refs/heads/") :].strip()
            if branch.startswith(ALLOWED_BRANCH_PREFIXES):
                result.append((current, branch))
            current = None
    return result


def discover_candidates(
    project_root: Path, motor_root: Path, *, created_after: float
) -> list[Candidate]:
    """Before: project and motor roots identify the live invocation context.
    During: discover only the four basic root families named by the ticket.
    After: return a read-only candidate photo; no scratch, SQLite or inherited
    pending state is inspected.
    """

    candidates: list[Candidate] = []
    is_short_delivery_context = (
        motor_root.parent.name.lower() == "w" and motor_root.is_dir()
    )
    if is_short_delivery_context:
        for base in (Path("C:/Temp"), Path.home() / "tmp_or8"):
            if not base.is_dir():
                continue
            candidates.extend(
                Candidate(child, "co")
                for child in sorted(base.iterdir(), key=lambda item: item.name.lower())
                if child.is_dir()
                and not p7_common.is_reparse_or_link(child)
                and child.name.lower().startswith(CO_NAME_PREFIX)
            )
        candidates = filter_candidates_by_window(
            candidates, created_after=created_after
        )
    for worktree, _branch in _git_worktrees(motor_root):
        if (
            not worktree.is_dir()
            or p7_common.is_reparse_or_link(worktree)
            or _creation_time(worktree) < created_after
        ):
            continue
        candidates.append(Candidate(worktree, "worktree"))
        sandbox = worktree / "tests" / "sandbox"
        if sandbox.is_dir() and not p7_common.is_reparse_or_link(sandbox):
            candidates.append(Candidate(sandbox, "sandbox"))
    if is_short_delivery_context:
        candidates.append(Candidate(motor_root, "delivery"))
    return candidates


def _print_report(report: dict[str, Any], verdict: str) -> None:
    """Before: ``report`` has passed internal validation.
    During: print compact, parseable list and per-entry hash evidence.
    After: print exactly one aggregate ``VERDICT`` marker for the caller.
    """

    print(f"STATUS: {report['status']}")
    print(f"LIST_SHA256: {report['list_sha256']}")
    for entry in report["entries"]:
        print(
            "ENTRY_SHA256: "
            f"{entry['rel']} {entry['sha256']} "
            f"CLASS={entry['class'] or 'SIN_CLASE'}"
        )
    print(f"VERDICT: {verdict}")


def worktree_sweep_warning(path: Path) -> str | None:  # noqa: C901
    """Before: ``path`` names the optional applied-sweep ledger.
    During: read UTF-8 JSONL and inspect the last applied pass for failure or age.
    After: return one warning reason or ``None`` without ever raising.
    """
    try:
        if not path.exists():
            return "falta el registro de pasadas"
        if not path.is_file():
            return "registro de pasadas ilegible"
        rows: list[dict[str, Any]] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            value = json.loads(raw)
            if not isinstance(value, dict):
                return "registro de pasadas ilegible"
            rows.append(value)
        applied = [row for row in rows if row.get("aplicado") is True]
        if not applied:
            return "no hay ninguna pasada aplicada"
        last = applied[-1]
        stamp = str(last["ts"])
        if stamp.endswith("Z"):
            stamp = stamp[:-1] + "+00:00"
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        if last.get("rc") != 0:
            return f"la ultima pasada aplicada fallo (rc={last.get('rc')})"
        if (datetime.now(timezone.utc) - parsed).total_seconds() > 24 * 60 * 60:
            return "la ultima pasada aplicada tiene mas de 24 h"
    except Exception:
        return "registro de pasadas ilegible"
    return None


def main(argv: list[str] | None = None) -> int:
    """Before: the three close-pipeline CLI flags are available.
    During: run the basic read-only census and print its evidence.
    After: return 0 only for ``GREEN``; failures and unverifiable inputs are
    non-zero and therefore fail closed in ``close_pipeline.py``.
    """

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--motor-root", required=True, type=Path)
    parser.add_argument("--pipeline", required=True)
    parser.add_argument("--barridos", type=Path, default=DEFAULT_BARRIDOS)
    args = parser.parse_args(argv)
    warning = worktree_sweep_warning(args.barridos)
    if warning:
        print(f"AVISO: barrido de worktrees: {warning}")
    try:
        project_root = args.project_root.resolve()
        motor_root = args.motor_root.resolve()
        if not project_root.is_dir() or not motor_root.is_dir():
            raise ValueError("project-root y motor-root deben ser directorios")
        created_after = _pipeline_created_at(project_root, args.pipeline)
        live_worktrees, registry_available = _session_registry_state(project_root)
        report = census(
            discover_candidates(project_root, motor_root, created_after=created_after),
            pipeline=args.pipeline,
            live_worktrees=live_worktrees,
            session_registry_available=registry_available,
        )
    except (NoVerifiableError, OSError, ValueError, UnicodeError) as exc:
        print(f"ERROR: {exc}")
        print("VERDICT: NO_VERIFICABLE")
        return 2
    verdict = "GREEN" if report["status"] == "LIMPIO" else "FAIL"
    _print_report(report, verdict)
    return 0 if verdict == "GREEN" else 1


if __name__ == "__main__":
    raise SystemExit(main())
