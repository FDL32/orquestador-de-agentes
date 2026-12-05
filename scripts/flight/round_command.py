#!/usr/bin/env python3
"""Ejecuta una ronda de dos lentes usando el dispatcher canonico.

Before: recibe identidad, forma y material de una ronda.
During: emite un nonce, persiste el bundle y lanza las dos lentes declaradas.
After: registra cada recibo y ejecuta el gate de cierre de la ronda.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.ensemble_dispatch import (  # noqa: E402
    CANONICAL_PHASES,
    TASK_TYPES,
    append_scorecard,
    emit_nonce,
    load_motor_config,
    read_emitted_nonces,
)


MAX_INLINE_BYTES = 15 * 1024
MAX_CHANGES_ROUNDS = 3


class RoundInputError(ValueError):
    """Before: la CLI puede contener una identidad no admisible.
    During: conserva el motivo del rechazo.
    After: no se lanza ninguna lente ni se escribe un recibo.
    """


def _parser() -> argparse.ArgumentParser:
    """Before: el proceso recibe argv externo.
    During: declara el contrato mínimo y material opcional.
    After: devuelve un parser determinista.
    """
    parser = argparse.ArgumentParser(description="Ejecuta una ronda de ensemble")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--task-type", required=True)
    parser.add_argument("--loop-id", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--diff-file", type=Path)
    parser.add_argument("--material-file", action="append", type=Path, default=[])
    parser.add_argument("--round", type=int, default=1)
    parser.add_argument("--session-id", default="default")
    return parser


def _validate(args: argparse.Namespace, config: dict[str, Any]) -> None:
    """Before: args y config estan cargados.
    During: valida enums, forma registrada y tope P38.
    After: retorna solo si la ronda puede comenzar.
    """
    if not args.commit_sha.strip():
        raise RoundInputError("commit-sha no puede estar vacio")
    if args.task_type not in TASK_TYPES:
        raise RoundInputError(f"task-type invalido: {args.task_type}")
    if args.phase not in CANONICAL_PHASES:
        raise RoundInputError(f"phase invalida: {args.phase}")
    if not isinstance(args.loop_id, str) or not args.loop_id.startswith("L"):
        raise RoundInputError(f"loop-id invalido: {args.loop_id}")
    shapes = config.get("ensemble_registry", {}).get("loop_shapes", {})
    shape = shapes.get(args.loop_id)
    if not isinstance(shape, dict) or shape.get("status", "active") not in {
        "active",
        None,
    }:
        raise RoundInputError(f"loop-id no registrado o inactivo: {args.loop_id}")
    if args.round < 1 or args.round > MAX_CHANGES_ROUNDS:
        raise RoundInputError("P38: maximo 3 rondas CHANGES")


def _profiles(config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Before: config contiene perfiles declarativos.
    During: selecciona dos perfiles sin fijar backend ni modelo.
    After: devuelve exactamente dos identidades configuradas o falla cerrado.
    """
    entries = list((config.get("ensemble_profiles") or {}).items())
    challengers = [(name, item) for name, item in entries if "challenger" in name]
    selected = challengers if len(challengers) >= 2 else entries
    if len(selected) < 2:
        raise RoundInputError("configuracion sin dos perfiles de lentes")
    return selected[:2]


def _bundle(args: argparse.Namespace, nonce: str) -> Path:
    """Before: diff/material apuntan a artefactos locales.
    During: escribe un paquete bajo runtime, nunca como payload inline.
    After: devuelve el fichero de bundle persistente.
    """
    runtime = args.project_root / ".agent" / "runtime" / "ensemble" / "round-bundles"
    runtime.mkdir(parents=True, exist_ok=True)
    parts = [f"commit_sha: {args.commit_sha}\n", f"loop_id: {args.loop_id}\n"]
    if args.diff_file:
        parts.append("\n--- DIFF ---\n")
        parts.append(args.diff_file.read_text(encoding="utf-8"))
    for path in args.material_file:
        parts.append(f"\n--- MATERIAL {path.name} ---\n")
        parts.append(path.read_text(encoding="utf-8"))
    target = runtime / f"{args.ticket}-{nonce}.txt"
    target.write_text("".join(parts), encoding="utf-8")
    return target


def _capability_snapshot(
    project_root: Path, session_id: str, profiles: list[tuple[str, dict[str, Any]]]
) -> Path:
    """Before: una sesion puede no tener snapshot de capabilities.
    During: captura solo nombres e identidades configuradas, una vez por sesion.
    After: devuelve el snapshot reutilizable, sin credenciales ni prompts.
    """
    target = (
        project_root
        / ".agent"
        / "runtime"
        / "ensemble"
        / "sessions"
        / session_id
        / "capabilities.json"
    )
    if target.exists():
        print("limite capabilities: una llamada maxima por sesion", file=sys.stderr)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": session_id,
        "profiles": [
            {"name": name, "backend_key": cfg.get("backend_key")}
            for name, cfg in profiles
        ],
    }
    target.write_text(json.dumps(payload, ensure_ascii=True) + "\n", encoding="utf-8")
    return target


def _launch_lens(**kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Before: kwargs identifica una lente y un bundle ya persistido.
    During: invoca la unica puerta productiva `loop-round`.
    After: devuelve el resultado del proceso sin registrar por segunda vez.
    """
    profile = kwargs["profile"]
    command = [
        sys.executable,
        str(MOTOR_ROOT / "scripts" / "ensemble_dispatch.py"),
        "loop-round",
        "--profile",
        profile,
        "--content-file",
        str(kwargs["bundle"]),
        "--ticket",
        kwargs["ticket"],
        "--task-type",
        kwargs["task_type"],
        "--rol",
        "challenger",
        "--phase",
        kwargs["phase"],
        "--loop-id",
        kwargs["loop_id"],
        "--backend-key",
        kwargs["backend_key"],
        "--data-sensitivity",
        "private",
        "--project-root",
        str(kwargs["project_root"]),
        "--commit-sha",
        kwargs["commit_sha"],
    ]
    if kwargs.get("challenge_nonce"):
        command.extend(("--challenge-nonce", kwargs["challenge_nonce"]))
    return subprocess.run(  # noqa: S603 - command is assembled from validated config
        command, capture_output=True, text=True, check=False
    )


def _run_check(project_root: Path, commit_sha: str) -> int:
    """Before: los recibos de ronda ya estan registrados.
    During: ejecuta el auditor canonico en proceso separado.
    After: propaga exactamente su codigo de salida.
    """
    command = [
        sys.executable,
        str(MOTOR_ROOT / "scripts" / "check_loop_execution.py"),
        "--commit-sha",
        commit_sha,
        "--project-root",
        str(project_root),
    ]
    return subprocess.run(command, check=False).returncode  # noqa: S603 - fixed script path


def _record(
    project_root: Path,
    args: argparse.Namespace,
    profile: str,
    profile_cfg: dict[str, Any],
    result: Any,
    nonce: str | None,
    bundle: Path,
) -> None:
    """Before: una lente terminó y su bundle es estable.
    During: anexa un unico recibo por lente mediante append_scorecard.
    After: deja un evento auditable sin crear JSON paralelo.
    """
    stdout = getattr(result, "stdout", "") or ""
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "ronda",
        "ticket": args.ticket,
        "rol": "challenger",
        "task_type": args.task_type,
        "phase": args.phase,
        "loop_id": args.loop_id,
        "backend_key": profile_cfg.get("backend_key"),
        "backend": profile_cfg.get("backend"),
        "model": profile_cfg.get("model"),
        "commit_sha": args.commit_sha,
        "challenge_nonce": nonce,
        "ronda": args.round,
        "outcome": "CHANGES" if getattr(result, "returncode", 1) else "APPROVE",
        "profile": profile,
        "evidencia": {"bundle": str(bundle)},
        "bundle_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "output_chars": len(stdout),
    }
    append_scorecard(project_root, row)


def run(args: argparse.Namespace) -> int:
    """Before: args representa una ronda solicitada.
    During: ejecuta nonce, bundle, fan-out, registro y gate en orden.
    After: devuelve cero o el rc del gate; los fallos son fail-closed.
    """
    config = load_motor_config()
    _validate(args, config)
    profiles = _profiles(config)
    _capability_snapshot(args.project_root, args.session_id, profiles)
    nonce, _ = emit_nonce(
        args.project_root,
        commit_sha=args.commit_sha,
        loop_id=args.loop_id,
        issuer_role="orchestrator",
        issuer_backend_key="orchestrator",
    )
    bundle = _bundle(args, nonce)
    challenge_nonce = None if args.task_type == "exploracion" else nonce
    emitted = read_emitted_nonces(args.project_root)
    if not any(row.get("challenge_nonce") == nonce for row in emitted):
        raise RoundInputError("nonce emitido no aparece en el ledger canonico")
    for profile, profile_cfg in profiles:
        result = _launch_lens(
            profile=profile,
            profile_cfg=profile_cfg,
            backend_key=profile_cfg.get("backend_key", ""),
            bundle=bundle,
            ticket=args.ticket,
            task_type=args.task_type,
            phase=args.phase,
            loop_id=args.loop_id,
            project_root=args.project_root,
            commit_sha=args.commit_sha,
            nonce=challenge_nonce,
            challenge_nonce=challenge_nonce,
        )
        _record(
            args.project_root,
            args,
            profile,
            profile_cfg,
            result,
            challenge_nonce,
            bundle,
        )
    return _run_check(args.project_root, args.commit_sha)


def main(argv: list[str] | None = None) -> int:
    """Before: argv es opcional y proviene de la CLI.
    During: parsea y traduce errores de contrato a rc 2.
    After: devuelve el rc operativo.
    """
    try:
        return run(_parser().parse_args(argv))
    except (OSError, RoundInputError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
