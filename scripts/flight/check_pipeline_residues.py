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
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CLASSES = frozenset({"BORRAR", "ARCHIVAR", "CONSERVAR", "DECISION_USUARIO"})
ALLOWED_BRANCH_PREFIXES = ("triaje/", "builder/", "implantador/")
CO_NAME_PREFIX = "co"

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
    """Before: ``root`` is an existing regular directory.
    During: walk it without following links and hash every file and empty dir.
    After: return deterministic relative manifest rows, or raise on an
    unreadable/link-backed tree.
    """

    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"raiz no es un directorio regular: {root}")
    rows: list[dict[str, Any]] = []
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(
            name for name in dirs if not (current_path / name).is_symlink()
        )
        files[:] = sorted(files)
        if not dirs and not files and current_path != root:
            rows.append({"dir": True, "rel": current_path.relative_to(root).as_posix()})
        for name in files:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"enlace o fichero no regular: {path}")
            info = path.stat()
            rows.append(
                {
                    "mtime_ns": info.st_mtime_ns,
                    "rel": path.relative_to(root).as_posix(),
                    "sha256": _sha256_bytes(path.read_bytes()),
                    "size": info.st_size,
                }
            )
    return sorted(rows, key=lambda row: (row["rel"], row.get("dir", False)))


def _candidate_digest(path: Path) -> tuple[str, list[dict[str, Any]] | None]:
    """Before: ``path`` is an existing candidate.
    During: hash a file directly or hash its complete directory manifest.
    After: return the content/tree digest and an optional directory manifest.
    """

    if path.is_symlink():
        raise ValueError(f"candidato enlazado: {path}")
    if path.is_dir():
        manifest = _tree_manifest(path)
        return _sha256_bytes(_canonical(manifest)), manifest
    if path.is_file():
        return _sha256_bytes(path.read_bytes()), None
    raise ValueError(f"candidato inexistente o no regular: {path}")


def _classification(kind: str) -> tuple[str | None, str, str]:
    """Before: ``kind`` comes from the closed basic census selectors.
    During: map recognized selectors to one closed class and its rationale.
    After: return ``(class, reason, rule)``; unknown selectors stay unclassified
    instead of receiving a fail-open default.
    """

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


def _entry(candidate: Candidate) -> dict[str, Any]:
    """Before: ``candidate`` identifies a readable basic root.
    During: collect its class, rationale, content/tree hash and manifest.
    After: return one self-contained, serializable census entry.
    """

    path = candidate.path.resolve()
    digest, manifest = _candidate_digest(path)
    residue_class, reason, rule = _classification(candidate.kind)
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


def census(candidates: Iterable[Candidate], *, pipeline: str) -> dict[str, Any]:
    """Before: ``candidates`` is the selected basic-root photo.
    During: deduplicate paths, emit deterministic entries and classify unknowns
    as dirty without deleting or changing any source.
    After: return a validated ``LIMPIO``/``SUCIO`` report with list and entry
    hashes.
    """

    unique: dict[str, Candidate] = {}
    for candidate in candidates:
        key = os.path.normcase(str(candidate.path.resolve()))
        unique.setdefault(key, candidate)
    entries = [_entry(unique[key]) for key in sorted(unique, key=os.path.normcase)]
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


def _git_worktrees(motor_root: Path) -> list[tuple[Path, str]]:
    """Before: ``motor_root`` may be a Git checkout.
    During: read porcelain worktree records and retain approved branch names.
    After: return path/branch pairs; an absent or non-Git checkout contributes
    no candidates and never causes a write.
    """

    try:
        git = shutil.which("git")
        if not git:
            return []
        completed = subprocess.run(  # noqa: S603
            [git, "-C", str(motor_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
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


def discover_candidates(project_root: Path, motor_root: Path) -> list[Candidate]:
    """Before: project and motor roots identify the live invocation context.
    During: discover only the four basic root families named by the ticket.
    After: return a read-only candidate photo; no scratch, SQLite or inherited
    pending state is inspected.
    """

    candidates: list[Candidate] = []
    is_short_delivery_context = (
        project_root.parent.name.lower() == "w" and project_root.is_dir()
    )
    if is_short_delivery_context:
        for base in (Path("C:/Temp"), Path.home() / "tmp_or8"):
            if not base.is_dir():
                continue
            candidates.extend(
                Candidate(child, "co")
                for child in sorted(base.iterdir(), key=lambda item: item.name.lower())
                if child.is_dir() and child.name.lower().startswith(CO_NAME_PREFIX)
            )
    for worktree, _branch in _git_worktrees(motor_root):
        if not worktree.is_dir():
            continue
        candidates.append(Candidate(worktree, "worktree"))
        sandbox = worktree / "tests" / "sandbox"
        if sandbox.is_dir():
            candidates.append(Candidate(sandbox, "sandbox"))
    if is_short_delivery_context:
        candidates.append(Candidate(project_root, "delivery"))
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
    args = parser.parse_args(argv)
    try:
        project_root = args.project_root.resolve()
        motor_root = args.motor_root.resolve()
        if not project_root.is_dir() or not motor_root.is_dir():
            raise ValueError("project-root y motor-root deben ser directorios")
        report = census(
            discover_candidates(project_root, motor_root), pipeline=args.pipeline
        )
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"ERROR: {exc}")
        print("VERDICT: NO_VERIFICABLE")
        return 2
    verdict = "GREEN" if report["status"] == "LIMPIO" else "FAIL"
    _print_report(report, verdict)
    return 0 if verdict == "GREEN" else 1


if __name__ == "__main__":
    raise SystemExit(main())
