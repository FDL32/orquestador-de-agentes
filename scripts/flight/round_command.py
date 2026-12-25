#!/usr/bin/env python3
"""Envoltorio fino para ejecutar dos lentes en una ronda."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.ensemble_dispatch import (  # noqa: E402
    CANONICAL_PHASES,
    TASK_TYPES,
    emit_nonce,
    load_motor_config,
    read_emitted_nonces,
)
from scripts.flight.resolver_asignacion import (  # noqa: E402
    load_declaration,
    resolve_panel_lentes_p34,
)


MAX_CHANGES_ROUNDS = 3


class RoundInputError(ValueError):
    """Before: la CLI puede contener una identidad no admisible.
    During: conserva el motivo del rechazo.
    After: no se lanza ninguna lente ni se escribe un recibo.
    """


def _parser() -> argparse.ArgumentParser:
    """Before: el proceso recibe argv externo.
    During: declara el contrato minimo y material opcional.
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
    parser.add_argument("--autor-familia", required=True)
    parser.add_argument("--revisor-familia", required=True)
    parser.add_argument("--autor-modelo")
    parser.add_argument("--revisor-modelo")
    parser.add_argument("--exploration-profile")
    parser.add_argument("--data-sensitivity", default="public")
    parser.add_argument("--delivery-authority", default="repo_motor")
    return parser


def _validate(args: argparse.Namespace, config: dict[str, Any]) -> None:  # noqa: C901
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
    shapes = config.get("ensemble_registry", {}).get("loop_shapes", {})
    shape = shapes.get(args.loop_id)
    if not isinstance(shape, dict) or shape.get("status", "active") not in {
        "active",
        None,
    }:
        raise RoundInputError(f"loop-id no registrado o inactivo: {args.loop_id}")
    if args.round < 1 or args.round > MAX_CHANGES_ROUNDS:
        raise RoundInputError("P38: maximo 3 rondas CHANGES")
    from scripts.check_loop_execution import FamilyResolutionError, model_family

    for role, family, raw in (
        ("autor", args.autor_familia, args.autor_modelo),
        ("revisor", args.revisor_familia, args.revisor_modelo),
    ):
        if raw is None:
            continue
        parts = [part.strip() for part in raw.split("|")]
        if len(parts) != 2 or any(not part for part in parts):
            raise RoundInputError(f"--{role}-modelo debe tener forma backend|modelo")
        try:
            resolved_family = model_family(parts[0], parts[1])
        except FamilyResolutionError as exc:
            raise RoundInputError(f"--{role}-modelo no resoluble: {exc}") from exc
        if resolved_family.casefold() != family.casefold():
            raise RoundInputError(
                f"--{role}-modelo no pertenece a la familia --{role}-familia"
            )


def _profiles(
    config: dict[str, Any], args: argparse.Namespace
) -> list[tuple[str, dict[str, Any]]]:
    """Before: config contiene perfiles declarativos.
    During: selecciona dos perfiles sin fijar backend ni modelo.
    After: devuelve exactamente dos identidades configuradas o falla cerrado.
    """
    if args.task_type == "exploracion":
        if not args.exploration_profile:
            raise RoundInputError("exploracion requiere --exploration-profile")
        profile = (config.get("ensemble_profiles") or {}).get(args.exploration_profile)
        if not isinstance(profile, dict):
            raise RoundInputError(
                f"perfil de exploracion ausente: {args.exploration_profile}"
            )
        return [(args.exploration_profile, profile)]
    declaration, assignments = load_declaration()
    registry = declaration.get("ensemble_registry") or {}
    model_kwargs = {}
    if args.autor_modelo is not None:
        model_kwargs["autor_modelo"] = args.autor_modelo.split("|", 1)[1].strip()
    if args.revisor_modelo is not None:
        model_kwargs["revisor_modelo"] = args.revisor_modelo.split("|", 1)[1].strip()
    resolved = resolve_panel_lentes_p34(
        assignments,
        registry.get("backend_keys", {}),
        args.autor_familia,
        args.revisor_familia,
        celda="im",
        **model_kwargs,
    )
    profiles = config.get("ensemble_profiles") or {}
    result: list[tuple[str, dict[str, Any]]] = []
    for role in ("revision_1", "revision_2"):
        info = resolved[role]["info"]
        matches = [
            (name, profile)
            for name, profile in profiles.items()
            if isinstance(profile, dict)
            and profile.get("backend_key") == info["backend_key"]
        ]
        if len(matches) != 1:
            raise RoundInputError(
                f"sin perfil ensemble para backend_key {info['backend_key']}"
            )
        name, profile = matches[0]
        result.append(
            (
                name,
                {
                    **profile,
                    "backend": info["backend"],
                    "model": info["model"],
                    "familia": info["familia"],
                    "status": info["status"],
                },
            )
        )
    return result


def _bundle(args: argparse.Namespace, nonce: str) -> Path:
    """Before: diff/material apuntan a artefactos locales.
    During: escribe un paquete bajo runtime, nunca como payload inline.
    After: devuelve el fichero de bundle persistente.
    """
    runtime = args.project_root / ".agent" / "runtime" / "ensemble" / "round-bundles"
    runtime.mkdir(parents=True, exist_ok=True)
    parts = [f"commit_sha: {args.commit_sha}\n", f"loop_id: {args.loop_id}\n"]
    if args.diff_file:
        parts.extend(("\n--- DIFF ---\n", args.diff_file.read_text(encoding="utf-8")))
    for path in args.material_file:
        parts.extend(
            (f"\n--- MATERIAL {path.name} ---\n", path.read_text(encoding="utf-8"))
        )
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
    """Before: kwargs identifica una lente y un bundle persistido.
    During: invoca la unica puerta productiva `loop-round`.
    After: devuelve el resultado; esa puerta registra el recibo.
    """
    command = [
        sys.executable,
        str(MOTOR_ROOT / "scripts" / "ensemble_dispatch.py"),
        "loop-round",
        "--profile",
        kwargs["profile"],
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
        "--project-root",
        str(kwargs["project_root"]),
        "--commit-sha",
        kwargs["commit_sha"],
        "--data-sensitivity",
        kwargs["data_sensitivity"],
    ]
    if kwargs.get("challenge_nonce"):
        command.extend(("--challenge-nonce", kwargs["challenge_nonce"]))
    if kwargs.get("autor_modelo") is not None:
        command.extend(("--author-model", kwargs["autor_modelo"]))
    if kwargs.get("revisor_modelo") is not None:
        command.extend(("--reviewer-model", kwargs["revisor_modelo"]))
    return subprocess.run(  # noqa: S603 - command comes from validated config
        command, capture_output=True, text=True, check=False
    )


def _run_check(
    project_root: Path, commit_sha: str, phase: str, delivery_authority: str
) -> int:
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
        "--phase",
        phase,
        "--delivery-authority",
        delivery_authority,
    ]
    return subprocess.run(command, check=False).returncode  # noqa: S603


def run(args: argparse.Namespace) -> int:
    """Before: args representa una ronda solicitada.
    During: ejecuta nonce, bundle, fan-out y gate en orden.
    After: devuelve cero o el rc del gate; loop-round registra cada lente.
    """
    config = load_motor_config()
    _validate(args, config)
    profiles = _profiles(config, args)
    _capability_snapshot(args.project_root, args.session_id, profiles)
    if args.task_type == "exploracion":
        challenge_nonce = None
        bundle_nonce = "exploracion"
    else:
        challenge_nonce, _ = emit_nonce(
            args.project_root,
            commit_sha=args.commit_sha,
            loop_id=args.loop_id,
            issuer_role="orchestrator",
            issuer_backend_key="orchestrator",
        )
        emitted = read_emitted_nonces(args.project_root)
        if not any(row.get("challenge_nonce") == challenge_nonce for row in emitted):
            raise RoundInputError("nonce emitido no aparece en el ledger canonico")
        bundle_nonce = challenge_nonce
    bundle = _bundle(args, bundle_nonce)
    for index, (profile, profile_cfg) in enumerate(profiles, start=1):
        result = _launch_lens(
            profile=profile,
            backend_key=profile_cfg.get("backend_key", ""),
            bundle=bundle,
            ticket=args.ticket,
            task_type=args.task_type,
            phase=args.phase,
            loop_id=args.loop_id,
            project_root=args.project_root,
            commit_sha=args.commit_sha,
            challenge_nonce=challenge_nonce,
            autor_modelo=args.autor_modelo,
            revisor_modelo=args.revisor_modelo,
            data_sensitivity=args.data_sensitivity,
        )
        returncode = result if isinstance(result, int) else result.returncode
        if returncode != 0:
            output_path = (
                args.project_root
                / ".agent"
                / "runtime"
                / "ensemble"
                / "round-bundles"
                / f"{args.ticket}-{bundle_nonce}-lente-{index}.out"
            )
            stdout = getattr(result, "stdout", "") or ""
            stderr = getattr(result, "stderr", "") or ""
            output_path.write_text(stdout + stderr, encoding="utf-8")
            print(
                f"lente fallo: perfil={profile} backend_key={profile_cfg.get('backend_key')} rc={returncode}",
                file=sys.stderr,
            )
            return returncode
    return _run_check(
        args.project_root,
        args.commit_sha,
        args.phase,
        args.delivery_authority,
    )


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
