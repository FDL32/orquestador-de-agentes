#!/usr/bin/env python3
"""Registra en el scorecard una lente P34 ejecutada en una sesión T3."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
_AGENT_DIR = MOTOR_ROOT / ".agent"
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
# APPEND, nunca insert(0): evita el hazard WOT-2026-048d de resolver runtime desde .agent/runtime.
if str(_AGENT_DIR) not in sys.path:
    sys.path.append(str(_AGENT_DIR))

from agents_config import AgentsConfigError  # noqa: E402
from bus.ticket_id import TICKET_ID_RE  # noqa: E402
from scripts.check_loop_execution import (  # noqa: E402
    LEVEL_GATE_VERSION,
    _read_commits,
    _subject_mentions_ticket,
    coverage_for_root,
    effective_eligible,
    load_eligible_coverage,
)
from scripts.encoding_guard import find_mojibake  # noqa: E402
from scripts.ensemble_dispatch import (  # noqa: E402
    append_scorecard,
    avisar_cita,
    derive_usage,
    load_motor_config,
    medir_cita_ronda,
    read_emitted_nonces,
)
from scripts.filter_lens_output import (  # noqa: E402
    classify_verdict,
    declared_verdicts,
    detect_self_declared_utc,
    has_substantive_remainder,
)
from scripts.flight import resolver_asignacion  # noqa: E402


VERDICTS = frozenset({"APPROVE", "CHANGES", "BLOQUEA"})
LEVEL_ORDER = {"base": 0, "medio": 1, "alto": 2, "premium": 3}


class RecordError(ValueError):
    """Before: una validación del registro no se cumple.
    During: conserva la causa operativa.
    After: el CLI puede rechazar sin tocar el scorecard.
    """


class UnreadableError(OSError):
    """Before: un artefacto requerido no se puede leer.
    During: distingue falta de medibilidad de rechazo semántico.
    After: el CLI devuelve rc 2 sin escribir.
    """


def _objeto_ronda(
    project_root: Path, ticket: str, commit_sha: str
) -> tuple[str | None, str]:
    """Before: `ticket` y `commit_sha` identifican la ronda que se va a guardar.
    During: clasifica primero las retros y tickets no canonicos sin leer Git;
        despues distingue commits no resolubles y, para tickets canonicos,
        compara la forma completa y la forma base con el asunto, buscando
        primero en `MOTOR_ROOT` y luego en el destino. Un ticket con sufijo `R1`
        cuenta como su ticket base, tambien en sus rondas de ficha, a proposito.
    After: devuelve `retro`, `sin_ticket`, `sin_commit`, `ficha` o `None` segun
        el orden de clasificacion, con el aviso literal correspondiente.
    """
    sha12 = commit_sha[:12]
    if ticket.startswith("RETRO-P13-"):
        return (
            "retro",
            f"AVISO: ronda de RETRO: {ticket} solo cuenta para la fase K; "
            f"no acredita el codigo de {sha12}",
        )

    match = TICKET_ID_RE.match(ticket)
    if match is None:
        return (
            "sin_ticket",
            f"AVISO: ronda SIN TICKET: {ticket} no es un id de ticket; "
            f"no acredita el codigo de {sha12}. Registrala otra vez con el id "
            "del ticket del commit y el mismo nonce",
        )

    complete_id = match.group(0)
    shortened_id = None
    shortened_match = re.match(r"(?:WP|WT|[A-Z]{3})-\d{4}-\d+[a-z]*", complete_id)
    if shortened_match is not None:
        shortened_id = shortened_match.group(0)

    commit_info = None
    for root in (MOTOR_ROOT, project_root):
        commits = _read_commits(root, [commit_sha])
        if commit_sha in commits:
            commit_info = commits[commit_sha]
            break

    if commit_info is None:
        return (
            "sin_commit",
            f"AVISO: ronda SIN COMMIT: {sha12} no se encuentra en el motor ni "
            "en el destino; no acredita. Registrala otra vez, con el mismo nonce, "
            "desde un arbol que tenga el commit",
        )

    subject = commit_info[1]
    if _subject_mentions_ticket(subject, complete_id) or (
        shortened_id is not None and _subject_mentions_ticket(subject, shortened_id)
    ):
        return None, ""
    return (
        "ficha",
        f"AVISO: ronda de FICHA: {ticket} no esta en el asunto de {sha12} ({subject}); "
        "no acredita el codigo de ese commit",
    )


def _print_record_notice(aviso: str) -> None:
    """Before: `aviso` es el texto opcional de clasificacion de la ronda.
    During: imprime el aviso solo cuando existe.
    After: no emite una linea vacia para rondas sin aviso.
    """
    if aviso:
        print(aviso)


def _parser() -> argparse.ArgumentParser:
    """Before: el proceso recibe argumentos externos.
    During: declara únicamente el contrato del subcomando record.
    After: argparse rechaza flags de identidad no declarados con rc 2.
    """
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("--project-root", type=Path, required=True)
    record.add_argument("--ticket", required=True)
    record.add_argument("--commit-sha", required=True)
    record.add_argument("--loop-id", required=True)
    record.add_argument("--nonce", required=True)
    record.add_argument("--candidato", required=True)
    record.add_argument("--veredicto", required=True)
    record.add_argument("--salida", type=Path, required=True)
    record.add_argument("--thread-id", required=True)
    check_eligible_parser = commands.add_parser("check-eligible")
    check_eligible_parser.add_argument("--candidato", required=True)
    check_eligible_parser.add_argument("--loop-id", required=True)
    check_eligible_parser.add_argument("--delivery-authority", default="repo_motor")
    check_eligible_parser.add_argument(
        "--project-root",
        type=Path,
        help="raiz del destino: en uno con equipo cambian algunas lentes del panel",
    )
    return parser


def _read_output(path: Path) -> str:
    """Before: path es el fichero íntegro de la lente.
    During: lo decodifica como UTF-8 y valida que sea no vacío.
    After: devuelve su texto o distingue rc 1 de rc 2.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise UnreadableError(f"salida ilegible: {path}") from exc
    if not content:
        raise RecordError("salida vacía")
    return content


def _validate_output_content(content: str, nonce: str) -> list[str]:
    """Valida aportación y devuelve las marcas UTC autodeclaradas.

    Before: `content` contiene una salida UTF-8 no vacía con `nonce` literal.
    During: rechaza mojibake. Si `classify_verdict` da 'neutral' (ni objecion
        ni confirmacion reconocida -- p.ej. un veredicto desnudo "APPROVE"
        sin razonamiento, en castellano o en el vocabulario de veredicto),
        solo se salva si queda prosa sustantiva mas alla del nonce, el
        veredicto desnudo y el bloque cite (WOT-2026-372a ronda 3: un
        APPROVE legitimo con razonamiento real no debe caer en no_contribution
        solo porque su prosa no dispara un marcador de objecion en castellano).
    After: devuelve marcas UTC para emitir un aviso no bloqueante.
    """
    mojibake = find_mojibake(content)
    if mojibake:
        raise RecordError(f"mojibake detectado en la salida: {mojibake[0]!r}")
    if classify_verdict(content) == "neutral" and not has_substantive_remainder(
        content, nonce
    ):
        raise RecordError(
            "no_contribution: la salida no aporta prosa sustantiva (solo nonce/cite)"
        )
    return detect_self_declared_utc(content)


def _read_nonces(project_root: Path) -> list[dict]:
    """Before: el destino puede contener el ledger de nonces.
    During: comprueba legibilidad y delega el parseo en read_emitted_nonces.
    After: devuelve las filas del ledger o levanta rc 2 si el fichero es ilegible.
    """
    path = project_root / ".agent" / "runtime" / "ensemble" / "emitted_nonces.jsonl"
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
        for line in raw.splitlines():
            if line.strip():
                json.loads(line)
        return read_emitted_nonces(project_root)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise UnreadableError(f"nonces ilegible: {path}") from exc


def _check_scorecard(project_root: Path) -> None:
    """Before: el scorecard puede existir antes del registro.
    During: valida UTF-8 y JSONL para no anexar sobre un artefacto ilegible.
    After: retorna sin efectos o marca rc 2 antes de cualquier append.
    """
    path = project_root / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    if not path.exists():
        return
    try:
        raw = path.read_text(encoding="utf-8")
        for line in raw.splitlines():
            if line.strip():
                json.loads(line)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise UnreadableError(f"scorecard ilegible: {path}") from exc


def _load_config() -> dict:
    """Before: el motor contiene la configuración declarativa.
    During: la carga por la ruta canónica del dispatcher.
    After: devuelve el registro y el panel, o marca agents.json ilegible.
    """
    try:
        return load_motor_config()
    except (
        AgentsConfigError,
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        raise UnreadableError("agents.json ilegible") from exc


def _find_candidate(
    config: dict, requested_key: str, project_root: Path | None = None
) -> tuple[dict, dict]:
    """Before: requested_key identifica una lente del panel; project_root, donde corrió.
    During: resuelve de forma única por backend_key exacto; en un destino con equipo,
        el panel es el del motor con sus claves retiradas ya cambiadas por la sustituta.
    After: devuelve candidato e identidad derivada del registro.
    """
    assignments = config.get("asignaciones")
    registry = config.get("ensemble_registry", {})
    candidates = assignments["lentes_p34"]["candidatos"]
    swaps = (
        resolver_asignacion.lentes_de_destino(project_root, config)
        if project_root is not None
        else {}
    )
    if requested_key in swaps:
        substitute = swaps[requested_key]
        raise RecordError(
            f"en un destino {requested_key} no va como lente: "
            + (
                f"registra {substitute}"
                if substitute
                else "su sustituto no tiene una clave activa, y solo una; avisa al motor"
            )
        )
    if swaps:
        by_key = {}
        for candidate in candidates:
            key = candidate.get("backend_key")
            by_key.setdefault(
                swaps.get(key, key), {**candidate, "backend_key": swaps.get(key, key)}
            )
        candidates = [value for key, value in by_key.items() if key]
    matches = [
        candidate
        for candidate in candidates
        if candidate.get("backend_key") == requested_key
    ]
    if len(matches) != 1:
        raise RecordError(
            "candidato invalido para lentes_p34: se esperaba un backend_key "
            f"(ej. BA273), recibido {requested_key!r}"
        )
    try:
        info = resolver_asignacion.candidate_info(matches[0], registry["backend_keys"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RecordError(f"identidad de candidato inválida: {requested_key}") from exc
    return matches[0], info


def _level_receipt(config: dict, backend_key: str, candidate: dict) -> dict:
    """Before: la clave está en el registro y code-review usa MANAGER_REVIEW.
    During: deriva U4 y el mayor nivel autorizado sin invocar el gate de perfiles.
    After: devuelve exactamente el recibo exigido o rechaza la escritura.
    """
    registry = config["ensemble_registry"]
    usage = derive_usage("MANAGER_REVIEW", "code-review")
    max_usage = registry["roles"][usage]["nivel"]
    entry = registry["backend_keys"].get(backend_key)
    if not isinstance(entry, dict):
        raise RecordError(f"backend_key ausente del registro: {backend_key}")
    levels = entry.get("niveles", [entry.get("nivel")])
    eligible = [
        level
        for level in levels
        if level in LEVEL_ORDER and LEVEL_ORDER[level] <= LEVEL_ORDER[max_usage]
    ]
    petition = None
    if eligible:
        level = max(eligible, key=LEVEL_ORDER.__getitem__)
    else:
        exception = candidate.get("excepcion_nivel")
        exception_id = (
            exception.get("messageId") if isinstance(exception, dict) else None
        )
        exception_until = (
            exception.get("hasta") if isinstance(exception, dict) else None
        )
        highest = max(levels, key=LEVEL_ORDER.__getitem__) if levels else None
        if (
            isinstance(exception_id, str)
            and resolver_asignacion.UUID_RE.fullmatch(exception_id)
            and isinstance(exception_until, str)
            and exception_until in LEVEL_ORDER
            and highest in LEVEL_ORDER
            and LEVEL_ORDER[highest] <= LEVEL_ORDER[exception_until]
        ):
            level = highest
            petition = exception_id
        else:
            order = candidate.get("orden")
            message_id = order.get("messageId") if isinstance(order, dict) else None
            if candidate.get("auto_select") is not False or not (
                isinstance(message_id, str)
                and resolver_asignacion.UUID_RE.fullmatch(message_id)
            ):
                raise RecordError(f"ningún nivel autorizado para {backend_key}")
            level = highest
            petition = message_id
    ceiling = registry["uso_maximo_por_tipo"][max_usage]
    return {
        "nivel_gate_version": LEVEL_GATE_VERSION,
        "uso": usage,
        "nivel_max_uso": max_usage,
        "nivel_clave": level,
        "peticion": petition,
        "techo": ceiling,
    }


def record(args: argparse.Namespace) -> int:
    """Before: todos los argumentos del subcomando están presentes.
    During: valida nonce, shape, salida, candidato y nivel, y contrasta el
        veredicto solicitado con el declarado por la salida, mide la cita y
        anexa una sola fila.
    After: añade una sola fila conforme o devuelve rc 1/2 sin escribir; un
        rechazo de veredicto nombra lo declarado, lo pedido y la forma valida;
        el aviso de cita se emite despues del registro.
    """
    project_root = args.project_root.resolve()
    try:
        config = _load_config()
        nonces = _read_nonces(project_root)
        _check_scorecard(project_root)
        emitted = [
            row
            for row in nonces
            if row.get("challenge_nonce") == args.nonce
            and row.get("commit_sha") == args.commit_sha
            and row.get("loop_id") == args.loop_id
        ]
        if not emitted:
            raise RecordError("nonce no emitido para el commit_sha y loop_id indicados")

        shapes = config["ensemble_registry"]["loop_shapes"]
        shape = shapes.get(args.loop_id)
        if not isinstance(shape, dict) or shape.get("status") != "active":
            raise RecordError(f"loop_id no activo: {args.loop_id}")

        content = _read_output(args.salida)
        if args.nonce not in content:
            raise RecordError("la salida no contiene el nonce literal")
        utc_markers = _validate_output_content(content, args.nonce)
        if utc_markers:
            print(f"AVISO: UTC autodeclarado por la lente: {utc_markers}")
        if args.veredicto not in VERDICTS:
            raise RecordError(f"veredicto inválido: {args.veredicto}")

        candidate, info = _find_candidate(config, args.candidato, project_root)
        backend_key = info["backend_key"]
        if not backend_key:
            raise RecordError("el candidato no tiene backend_key de registro")
        receipt = _level_receipt(config, backend_key, candidate)
        declared = declared_verdicts(content)
        declared_without_other = declared - {"OTRO"}
        verdict_matches = (
            declared == {"APPROVE"}
            if args.veredicto == "APPROVE"
            else not declared_without_other or args.veredicto in declared_without_other
        )
        if not verdict_matches:
            declared_label = ", ".join(sorted(declared)) if declared else "ninguno"
            raise RecordError(
                "veredicto declarado: "
                f"{declared_label}; veredicto pedido: {args.veredicto}; "
                "la salida debe declarar la forma "
                "VEREDICTO: <APPROVE|CHANGES|BLOQUEA>"
            )
        objeto, aviso = _objeto_ronda(project_root, args.ticket, args.commit_sha)
        cita = medir_cita_ronda(
            content,
            motor_root=MOTOR_ROOT,
            project_root=project_root,
            commit_sha=args.commit_sha,
            salida=args.salida,
        )
        row = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "ronda",
            "ticket": args.ticket,
            "rol": "challenger",
            "task_type": "contract-audit" if objeto == "ficha" else "code-review",
            "objeto": objeto,
            "phase": "MANAGER_REVIEW",
            "loop_id": args.loop_id,
            "backend": info["backend"],
            "model": info["model"],
            "backend_key": backend_key,
            "commit_sha": args.commit_sha,
            "challenge_nonce": args.nonce,
            "output_chars": len(content),
            "outcome": args.veredicto,
            "evidencia": {
                "salida": str(args.salida),
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "thread_id": args.thread_id,
            },
            **receipt,
            "cita": cita,
        }
        append_scorecard(project_root, row)
    except UnreadableError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (RecordError, KeyError, TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _print_record_notice(aviso)
    print("ronda registrada")
    avisar_cita(project_root, cita)
    return 0


def check_eligible(args: argparse.Namespace) -> int:
    """Before: args identifica un candidato y un loop activo.
    During: consulta la cobertura elegible declarada sin leer ni escribir artefactos de ronda.
    After: imprime el veredicto de cobertura y devuelve rc 0, o rc 1/2 ante rechazo o ilegibilidad.
    """
    try:
        config = _load_config()
        shape = config["ensemble_registry"]["loop_shapes"].get(args.loop_id)
        if not isinstance(shape, dict) or shape.get("status") != "active":
            raise RecordError(f"loop_id no activo: {args.loop_id}")
        _candidate, info = _find_candidate(config, args.candidato, args.project_root)
        backend_key = info["backend_key"]
        if not backend_key:
            raise RecordError("el candidato no tiene backend_key de registro")

        phase = "MANAGER_REVIEW"
        entry, reason, key = coverage_for_root(
            load_eligible_coverage(config, phase, args.delivery_authority),
            args.project_root,
            config,
        )
        if entry is None and reason is None:
            print(
                "SIN_COBERTURA_DECLARADA "
                f"backend_key={backend_key} "
                f"clave=MANAGER_REVIEW:{args.delivery_authority}"
            )
            return 0
        if entry is None and reason is not None:
            raise RecordError(f"eligible_coverage invalida para {key}: {reason}")

        eligible, _removed = effective_eligible(entry, config)
        if backend_key in eligible:
            print(f"ELEGIBLE backend_key={backend_key} clave={key}")
            return 0
        print(
            f"NO_ELEGIBLE backend_key={backend_key} clave={key} "
            f"acredita={','.join(sorted(eligible))}"
        )
        return 0
    except UnreadableError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (RecordError, KeyError, TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    """Before: argv es la línea de comandos del registrador.
    During: argparse valida la forma y ejecuta el subcomando solicitado.
    After: devuelve el código operativo; errores de argparse quedan en rc 2.
    """
    args = _parser().parse_args(argv)
    if args.command == "record":
        return record(args)
    if args.command == "check-eligible":
        return check_eligible(args)
    raise RecordError(f"comando no soportado: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
