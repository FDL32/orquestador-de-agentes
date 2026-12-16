#!/usr/bin/env python3
"""Validate the operational receipt produced by the pipeline close phase.

Before: ``repo`` identifies the pushed checkout and ``sha`` is the exact
commit named by the push.  During: read the receipt under
``.agent/runtime/pipeline_close`` and validate its phase fields, timestamps,
SHA chain, and destination motor link.  With ``ensayo=True`` the final receipt
may be absent, which is the entry used by PS2 and PP before PP writes it.
After: return a :class:`VerifyResult`; no repository state is modified.

The push hook is warning-only by default.  Set
``PIPELINE_CLOSE_RECEIPT_ENFORCE=1`` for the explicit blocking mode; the hook
owns that policy while this module remains a pure, fast verifier.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


try:
    from . import declared_phase
except ImportError:
    _declared_path = Path(__file__).resolve().with_name("declared_phase.py")
    _declared_spec = importlib.util.spec_from_file_location(
        "_receipt_declared_phase", _declared_path
    )
    if _declared_spec is None or _declared_spec.loader is None:
        raise ImportError("no se pudo cargar declared_phase.py") from None
    declared_phase = importlib.util.module_from_spec(_declared_spec)
    sys.modules[_declared_spec.name] = declared_phase
    _declared_spec.loader.exec_module(declared_phase)


PIPELINE_CLOSE = Path(".agent") / "runtime" / "pipeline_close"
LINK_PATH = Path(".agent") / "config" / "motor_destination_link.json"
PHASES = ("K", "L1", "PS", "S", "PP")
DECLARABLE_PHASES = ("K", "L2")
ZERO_SHA = "0" * 40


@dataclass(frozen=True)
class VerifyResult:
    """Result of one receipt verification, with a user-facing reason."""

    ok: bool
    reason: str


def _failure(reason: str) -> VerifyResult:
    return VerifyResult(False, reason)


def _timestamp(value: Any, label: str) -> tuple[datetime | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, f"{label} ausente"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")), None
    except ValueError:
        return None, f"{label} no es una fecha ISO valida"


def _read_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "recibo ausente"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"recibo ilegible: {type(exc).__name__}: {exc}"
    if not isinstance(value, dict):
        return None, "recibo invalido: la raiz no es un objeto"
    return value, None


def _receipt_path(repo: Path, sha: str) -> Path | None:
    directory = repo / PIPELINE_CLOSE
    candidates = [directory / f"receipt_{repo.name}_{sha}.json"]
    candidates.extend(
        directory / f"receipt_{label}_{sha}.json" for label in ("motor", "destino")
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    try:
        matches = sorted(directory.glob(f"receipt_*_{sha}.json"))
    except OSError:
        return None
    return matches[0] if len(matches) == 1 else None


def _phase_map(data: dict[str, Any]) -> dict[str, Any] | None:
    phases = data.get("phases")
    if isinstance(phases, dict):
        return phases
    # Accept the equivalent top-level phase layout used by early PP receipts.
    if all(isinstance(data.get(name), dict) for name in PHASES):
        return {name: data[name] for name in PHASES}
    return None


def _validate_phases(  # noqa: C901
    data: dict[str, Any], sha: str, *, is_motor_repo: bool
) -> list[str]:
    phases = _phase_map(data)
    if phases is None:
        return ["recibo invalido: faltan las fases K/L1/PS/S/PP"]
    errors: list[str] = []
    expected_tested_sha = {
        "PS": sha,
        "S": sha if is_motor_repo else data.get("motor_sha"),
        "PP": sha,
    }
    if data.get("verdict") != "PASS":
        if "verdict" not in data:
            errors.append("veredicto global ausente")
        else:
            errors.append(f"veredicto global invalido: {data.get('verdict')!r}")
    parsed: dict[str, dict[str, datetime]] = {}
    phase_names = (*PHASES, "L2") if isinstance(phases.get("L2"), dict) else PHASES
    for name in phase_names:
        entry = phases.get(name)
        if not isinstance(entry, dict):
            errors.append(f"veredicto ausente para {name}")
            continue
        phase_verdict = entry.get("verdict")
        allowed_verdicts = {"GREEN"}
        if name in DECLARABLE_PHASES:
            allowed_verdicts.add("DECLARADO")
        else:
            allowed_verdicts.add("PASS")
        if phase_verdict not in allowed_verdicts:
            if not str(phase_verdict or "").strip():
                errors.append(f"veredicto ausente para {name}")
            else:
                errors.append(f"veredicto invalido para {name}: {phase_verdict!r}")
        if "rc" in entry and entry.get("rc") != 0:
            errors.append(f"rc invalido para {name}: {entry.get('rc')!r}")
        for field in ("started_at", "finished_at", "sha256"):
            if field == "sha256":
                if not str(entry.get(field, "")).strip():
                    errors.append(f"evidencia sha256 ausente para {name}")
                continue
            stamp, error = _timestamp(entry.get(field), f"{name}.{field}")
            if error:
                errors.append(error)
            elif stamp is not None:
                parsed.setdefault(name, {})[field] = stamp
        tested = entry.get("tested_sha", entry.get("sha"))
        if name in {"PS", "S", "PP"}:
            expected = expected_tested_sha[name]
            if not expected:
                errors.append(f"motor_sha ausente en el recibo para {name}")
            elif tested != expected:
                errors.append(
                    f"SHA no coincide en {name}: esperado {expected}, recibido {tested}"
                )

    chain = (
        ("K", "finished_at", "PS", "finished_at"),
        ("PS", "finished_at", "S", "started_at"),
        ("S", "started_at", "S", "finished_at"),
        ("S", "finished_at", "PP", "finished_at"),
    )
    for left, left_field, right, right_field in chain:
        first = parsed.get(left, {}).get(left_field)
        second = parsed.get(right, {}).get(right_field)
        if first is not None and second is not None and not first < second:
            errors.append(
                f"orden temporal invalido: {left}.{left_field} < {right}.{right_field}"
            )
    return errors


def _validate_declarations(  # noqa: C901
    data: dict[str, Any], repo: Path, sha: str
) -> list[str]:
    """Validate receipt metadata through the single declaration helper."""

    phases = _phase_map(data) or {}
    has_l2 = "L2" in phases
    has_declared = any(
        isinstance(phases.get(phase), dict)
        and (
            phases[phase].get("verdict") == "DECLARADO"
            or "declaration" in phases[phase]
        )
        for phase in DECLARABLE_PHASES
    )
    if not has_l2 and not has_declared and not data.get("pipeline_complete"):
        return []
    errors: list[str] = []
    if not has_l2:
        errors.append("L2 ausente en recibo final")
    motor_sha = data.get("motor_sha") or (phases.get("S") or {}).get("tested_sha")
    pipeline_id = data.get("pipeline_id")
    if not isinstance(pipeline_id, str) or not pipeline_id:
        errors.append("pipeline_id ausente para declaracion")
        return errors
    project_value = data.get("project_root", str(repo))
    project_root = (
        Path(project_value).resolve() if isinstance(project_value, str) else repo
    )
    for phase in DECLARABLE_PHASES:
        entry = phases.get(phase)
        if not isinstance(entry, dict):
            continue
        declaration = entry.get("declaration")
        if entry.get("verdict") == "DECLARADO":
            if not isinstance(declaration, dict):
                errors.append(f"declaration ausente para {phase}")
                continue
            artifact_path = declaration.get("artifact_path")
            if not isinstance(motor_sha, str):
                errors.append(f"SHA motor ausente para {phase}")
                continue
            result = declared_phase.load_and_validate(
                project_root,
                pipeline_id,
                phase,
                motor_sha,
                artifact_path=artifact_path,
            )
            if not result.ok:
                errors.append(f"declaration {phase}: {result.reason}")
                continue
            expected = result.metadata or {}
            errors.extend(
                f"declaration {phase}.{field} no coincide con artefacto"
                for field in (
                    "artifact_path",
                    "sha256",
                    "user_message_id",
                    "expires_at",
                )
                if declaration.get(field) != expected.get(field)
            )
        elif "declaration" in entry:
            errors.append(f"DECLARADO sustituido por {entry.get('verdict')} en {phase}")
    return errors


def _git_common_dir(path: Path) -> Path | None:
    """Resolve a checkout's common ``.git`` directory without a subprocess.

    Before: ``path`` is a non-bare Git checkout, directly cloned or a
    ``git worktree`` of some repository.  During: read ``.git`` as either the
    directory itself (direct checkout) or the ``gitdir:`` pointer file a
    worktree leaves behind, then follow its ``commondir`` file -- the same
    record ``git worktree`` itself writes and trusts -- back to the shared
    directory every worktree of that repository has in common.  After:
    return that shared directory, or ``None`` when ``path`` is not a
    readable Git checkout at all.
    """
    dot_git = path / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve()
        if not dot_git.is_file():
            return None
        text = dot_git.read_text(encoding="utf-8")
    except OSError:
        return None
    gitdir_line = next(
        (line for line in text.splitlines() if line.startswith("gitdir:")), None
    )
    if gitdir_line is None:
        return None
    gitdir = Path(gitdir_line.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = path / gitdir
    gitdir = gitdir.resolve()
    try:
        common_rel = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        return gitdir
    common = Path(common_rel)
    if not common.is_absolute():
        common = gitdir / common
    return common.resolve()


def _destination_link_matches(repo: Path, motor_root: Path) -> str | None:
    """Before: ``motor_root`` is the motor checkout verify() was given, and
    the destination's link records ``motor_checkout`` from its own
    install/sync.  During: the two paths legitimately differ when the motor
    is used through ``git worktree`` -- same repository, different
    directory (measured on the real flight link: ``motor_root`` and
    ``motor_checkout`` are distinct worktrees sharing one commondir) -- so
    compare the repository identity via its common ``.git`` directory, not
    the checkout path itself.  After: return a reason naming the actual
    mismatch, or ``None`` when both checkouts share one repository.
    """
    if repo.resolve() == motor_root.resolve():
        return None
    link_path = repo / LINK_PATH
    link, error = _read_json(link_path)
    if error or link is None:
        return error or "link motor-destino ausente"
    checkout = link.get("motor_checkout")
    if not isinstance(checkout, str) or not checkout.strip():
        return "motor_checkout ausente en el link del destino"
    checkout_common = _git_common_dir(Path(checkout))
    motor_common = _git_common_dir(motor_root)
    if (
        checkout_common is None
        or motor_common is None
        or checkout_common != motor_common
    ):
        return (
            f"motor_checkout no coincide: el link del destino apunta a "
            f"{checkout!r} y el motor usado es {str(motor_root.resolve())!r} "
            "(no comparten el mismo repositorio Git)"
        )
    return None


def verify(
    repo: Path | str, sha: str, motor_root: Path | str, *, ensayo: bool = False
) -> VerifyResult:
    """Verify one close receipt without spawning a subprocess."""
    root = Path(repo).resolve()
    motor = Path(motor_root).resolve()
    if not isinstance(sha, str) or len(sha) != 40 or sha == ZERO_SHA:
        return _failure("SHA a empujar invalido")
    path = _receipt_path(root, sha)
    if path is None:
        return (
            VerifyResult(True, "ENSAYO: recibo final ausente, comprobacion diferida")
            if ensayo
            else _failure("recibo ausente")
        )
    data, error = _read_json(path)
    if error or data is None:
        return _failure(error or "recibo ilegible")
    if data.get("sha40") != sha:
        return _failure(
            f"SHA no coincide en recibo: esperado {sha}, recibido {data.get('sha40')}"
        )
    if not str(data.get("remote_sha", "")).strip():
        return _failure("remote_sha ausente en recibo")
    errors = _validate_phases(data, sha, is_motor_repo=root == motor)
    errors.extend(_validate_declarations(data, root, sha))
    link_error = _destination_link_matches(root, motor)
    if link_error:
        errors.append(link_error)
    if errors:
        return _failure("; ".join(errors))
    return VerifyResult(True, "recibo conforme")


def resolve_motor_root(project_root: Path) -> Path:
    """Resolve the motor path from a destination link or raise an actionable error."""
    link = project_root / LINK_PATH
    data, error = _read_json(link)
    if error or data is None:
        raise ValueError(f"No se puede resolver el motor: falta o es ilegible {link}")
    value = data.get("motor_root")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"No se puede resolver el motor: motor_root ausente en {link}")
    return Path(value).resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--sha", required=True)
    parser.add_argument("--ensayo", action="store_true")
    args = parser.parse_args(argv)
    root = args.project_root.resolve()
    try:
        motor = resolve_motor_root(root)
        result = verify(root, args.sha, motor, ensayo=args.ensayo)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 2
    print(f"{'PASS' if result.ok else 'FAIL'}: {result.reason}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
