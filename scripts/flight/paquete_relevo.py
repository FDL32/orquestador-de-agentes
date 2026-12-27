"""Ejecutor fail-closed del paquete de relevo WOT-2026-232v.

Before: recibe un vuelo, un motor y una identidad de relevo.
During: conserva el orden del protocolo, delega validaciones a los programas
canonicos y registra cada paso, incluidos los rechazos.
After: devuelve cero unicamente cuando el paso solicitado quedo hecho.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
orchestrator_entry = importlib.import_module(
    "scripts.flight.roster_role_key"
).orchestrator_entry

STATES = {"A_DONE", "B_INTENT", "B_DONE", "RB_INTENT", "RB_DONE"}
LIMITS = {"compactacion", "transcript", "no-medido"}


@dataclass
class Entorno:
    """Dependencias sustituibles de reloj, espera y procesos.

    Before: las funciones son invocables con las firmas indicadas.
    During: el paquete usa estas dependencias para no ocultar tiempo ni hijos.
    After: las pruebas pueden reproducir el protocolo sin tocar un vuelo real.
    """

    ahora: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    dormir: Callable[[float], None] = lambda seconds: __import__("time").sleep(seconds)
    ejecuta: Callable[..., tuple[int, str, str]] | None = None
    _calls: list[list[str]] = field(default_factory=list)

    def run(
        self, argv: list[str], cwd: Path, env: dict[str, str]
    ) -> tuple[int, str, str]:
        """Ejecuta un hijo con UTF-8 y conserva su salida.

        Before: ``argv`` contiene una orden sin shell.
        During: anade PYTHONUTF8 y delega en el ejecutor inyectado o subprocess.
        After: devuelve rc, stdout y stderr, normalizados con reemplazo.
        """
        effective = dict(env)
        effective["PYTHONUTF8"] = "1"
        self._calls.append(list(argv))
        if self.ejecuta is not None:
            result = self.ejecuta(argv, cwd, effective)
            if hasattr(result, "returncode"):
                return (
                    int(result.returncode),
                    str(result.stdout or ""),
                    str(result.stderr or ""),
                )
            return tuple(result)  # type: ignore[return-value]
        try:
            result = subprocess.run(  # noqa: S603
                argv, cwd=str(cwd), env=effective, capture_output=True, check=False
            )
        except OSError as exc:
            return 127, "", str(exc)
        return (
            result.returncode,
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        )


class RelevoError(RuntimeError):
    """Causa explicable que debe terminar el paso con rc 2."""


def _sha12(path: Path) -> str:
    """Calcula la huella corta de un fichero.

    Before: ``path`` es un fichero existente.
    During: lee bytes sin transformar saltos de linea.
    After: devuelve los primeros doce caracteres SHA-256.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _read_json(path: Path, label: str) -> dict[str, Any]:
    """Lee un objeto JSON o produce una causa nombrada."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RelevoError(f"{label} ilegible: {exc}") from exc
    if not isinstance(value, dict):
        raise RelevoError(f"{label} ilegible: no es un objeto")
    return value


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    """Escribe JSON mediante un hermano temporal y reemplazo atomico."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


def _now(env: Entorno) -> dt.datetime:
    """Devuelve una hora consciente de zona horaria."""
    value = env.ahora()
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def _iso(value: dt.datetime) -> str:
    """Serializa una hora con zona y precision de segundos."""
    return value.isoformat(timespec="seconds")


def _roster(flight: Path) -> dict[str, Any]:
    """Carga el roster canonico del vuelo."""
    return _read_json(flight / "flight_roster.json", "roster")


def _roles(roster: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extrae coordinadora y supervisora sin asumir la clave historica."""
    active = roster.get("active_roles")
    if not isinstance(active, dict):
        raise RelevoError("roster ilegible: active_roles ausente")
    coord = orchestrator_entry(active)
    sup = active.get("supervisor")
    if not isinstance(coord, dict) or not isinstance(sup, dict):
        raise RelevoError("roster ilegible: identidades saliente o actor ausentes")
    return coord, sup


def _identity(item: dict[str, Any], label: str) -> tuple[str, str]:
    """Obtiene codigo e hilo de una entrada de roster."""
    code = item.get("session_code")
    thread = item.get("threadId")
    if (
        not isinstance(code, str)
        or not code
        or not isinstance(thread, str)
        or not thread
    ):
        raise RelevoError(f"{label} sin codigo o hilo")
    return code, thread


def _journal(flight: Path) -> dict[str, Any]:
    """Lee el diario de relevo y comprueba su estado."""
    value = _read_json(flight / "relevo_journal.json", "diario")
    if value.get("state") not in STATES:
        raise RelevoError("diario ilegible: estado invalido")
    return value


def _journal_identities(journal: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    """Devuelve las tres identidades durables del diario."""
    keys = (
        "out_code",
        "out_thread",
        "in_code",
        "in_thread",
        "actor_code",
        "actor_thread",
    )
    values = tuple(journal.get(key) for key in keys)
    if not all(isinstance(value, str) and value for value in values):
        raise RelevoError("diario ilegible: identidades incompletas")
    return values  # type: ignore[return-value]


def _first_ancestor_backlog(flight: Path) -> Path | None:
    """Busca el backlog en el primer antecesor que lo contiene."""
    for parent in (flight, *flight.parents):
        candidate = parent / ".agent" / "collaboration" / "backlog.md"
        if candidate.is_file():
            return candidate
    return None


def _actor_and_incoming(
    args: argparse.Namespace,
) -> tuple[str, str, str, str, str, str]:
    """Resuelve saliente, actor y entrante desde el roster previo."""
    coord, sup = _roles(_roster(args.flight_dir))
    out_code, out_thread = _identity(coord, "saliente")
    actor_code, actor_thread = _identity(sup, "actor")
    if not isinstance(args.in_code, str) or not args.in_code:
        raise RelevoError("falta --in-code")
    if not isinstance(args.in_thread, str) or not args.in_thread:
        raise RelevoError("falta --in-thread")
    return out_code, out_thread, args.in_code, args.in_thread, actor_code, actor_thread


def _step_log_path(args: argparse.Namespace) -> Path:
    """Devuelve el recibo operativo del paquete."""
    return args.ops_dir / "relevo_pasos.jsonl"


def _last_steps(path: Path) -> list[dict[str, Any]]:
    """Lee el diario de pasos; una linea ilegible bloquea el protocolo."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise RelevoError(f"relevo_pasos.jsonl ilegible: {exc}") from exc
    result = []
    for number, line in enumerate(lines, 1):
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RelevoError(
                f"relevo_pasos.jsonl ilegible en linea {number}: {exc}"
            ) from exc
        if not isinstance(item, dict):
            raise RelevoError(f"relevo_pasos.jsonl ilegible en linea {number}")
        result.append(item)
    return result


def _record(
    args: argparse.Namespace,
    step: str,
    rc: int,
    cause: str,
    identities: tuple[str, ...] | None = None,
    **extra: Any,
) -> None:
    """Anade exactamente un recibo JSON de paso cuando hay identidades."""
    if identities is None:
        try:
            identities = _actor_and_incoming(args)
        except RelevoError:
            return
    out_code, out_thread, in_code, in_thread, actor_code, actor_thread = identities
    item: dict[str, Any] = {
        "ts": _iso(_now(args.entorno)),
        "saliente": {"codigo": out_code, "hilo": out_thread},
        "entrante": {"codigo": in_code, "hilo": in_thread},
        "actor": {"codigo": actor_code, "hilo": actor_thread},
        "paso": step,
        "rc": rc,
        "head": _head(args),
        "causa": cause,
    }
    if getattr(args, "paso_id", None):
        item["paso_id"] = args.paso_id
    if getattr(args, "limit_info", None):
        item["limite"] = {"tipo": args.limit_info[0], "prueba": args.limit_info[1]}
    item.update(extra)
    path = _step_log_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")


def _record_dia(args: argparse.Namespace) -> None:
    """Registra dia con entrante nula, como exige el protocolo."""
    coord, sup = _roles(_roster(args.flight_dir))
    out_code, out_thread = _identity(coord, "saliente")
    actor_code, actor_thread = _identity(sup, "actor")
    item = {
        "ts": _iso(_now(args.entorno)),
        "saliente": {"codigo": out_code, "hilo": out_thread},
        "entrante": None,
        "actor": {"codigo": actor_code, "hilo": actor_thread},
        "paso": "dia",
        "rc": 0,
        "head": _head(args),
        "sha12": {
            "manifiesto": _sha12(
                args.flight_dir
                / "diseno"
                / f"MANIFIESTO_ARRANQUE_ROLES_{_now(args.entorno).astimezone(dt.timezone.utc):%Y%m%d}.md"
            )
        },
        "causa": "hecho",
    }
    path = _step_log_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")


def _record_best_effort(args: argparse.Namespace, *values: Any, **extra: Any) -> None:
    """Registra un paso sin convertir un fallo de recibo en fallo del efecto."""
    try:
        _record(args, *values, **extra)
    except Exception as exc:
        print(f"AVISO: paso hecho pero fallo el recibo: {exc}")


def _head(args: argparse.Namespace) -> str | None:
    """Obtiene HEAD sin shell; un fallo no oculta la causa primaria."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            [git, "-C", str(args.motor_root), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            return None
        value = result.stdout.decode("ascii", "replace").strip()
        return value if value else None
    except OSError:
        return None


def _path_guard(
    args: argparse.Namespace, path: str | Path | None, label: str
) -> Path | None:
    """Rechaza rutas dentro del diseno de otra sesion."""
    if path is None:
        return None
    candidate = Path(path).resolve()
    design = (args.flight_dir / "diseno").resolve()
    try:
        relative = candidate.relative_to(design)
    except ValueError:
        return candidate
    if relative.parts and re.fullmatch(r"co\d+", relative.parts[0], re.IGNORECASE):
        allowed = _path_guard_actor_dirs(args)
        if relative.parts[0].lower() not in allowed:
            raise RelevoError(f"{label} cae en la sesion de otra persona: {candidate}")
    return candidate


def _path_guard_actor_dirs(args: argparse.Namespace) -> set[str]:
    """Devuelve las carpetas de actor validas para la guarda de rutas."""
    _coord, supervisor = _roles(_roster(args.flight_dir))
    roster_actor = _actor_copy_name(_identity(supervisor, "actor")[0])
    journal_path = args.flight_dir / "relevo_journal.json"
    journal = _journal(args.flight_dir) if journal_path.exists() else {}
    state = journal.get("state")
    journal_actor = None
    if journal:
        journal_actor = _actor_copy_name(_journal_identities(journal)[4])
    journal_step = args.paso in {"ack", "latidos", "mensaje", "volver"} or (
        args.paso == "fase" and args.subpaso == "B"
    )
    if journal_step:
        return {journal_actor} if journal_actor else {roster_actor}
    if state in {"A_DONE", "B_INTENT", "RB_INTENT"} and journal_actor:
        return {journal_actor}
    if args.paso == "estado" and state == "B_DONE" and journal_actor:
        return {roster_actor, journal_actor}
    return {roster_actor}


def _actor_copy_name(code: str) -> str:
    """Forma el directorio coNNN desde un codigo CO-NNN o coNNN."""
    digits = "".join(char for char in code if char.isdigit())
    if not digits:
        raise RelevoError(f"codigo de actor sin digitos: {code}")
    return f"co{digits}"


def _copy_dir(args: argparse.Namespace, actor_code: str) -> Path:
    """Devuelve la carpeta de copias del actor."""
    return args.flight_dir / "diseno" / _actor_copy_name(actor_code) / "relevo_copias"


def _validate_journal_options(
    args: argparse.Namespace, journal: dict[str, Any]
) -> None:
    """Rechaza identidades opcionales distintas del diario durable."""
    _out_code, _out_thread, in_code, in_thread, _actor_code, _actor_thread = (
        _journal_identities(journal)
    )
    if args.in_code is not None and args.in_code != in_code:
        raise RelevoError("--in-code no coincide con el diario")
    if args.in_thread is not None and args.in_thread != in_thread:
        raise RelevoError("--in-thread no coincide con el diario")


def _guard_option_paths(args: argparse.Namespace) -> None:
    """Aplica la guarda de sesiones a todas las rutas de opciones."""
    for name in ("ops_dir", "monitor", "probe", "codex_home", "backlog", "powershell"):
        value = getattr(args, name, None)
        if value is not None:
            _path_guard(args, value, f"--{name.replace('_', '-')}")


def _ack_receipt_for_journal(args: argparse.Namespace, journal: dict[str, Any]) -> Path:
    """Comprueba la existencia y relevo_id del recibo ACK vigente."""
    path = args.flight_dir / "diseno" / f"RECIBO_ACK_{journal['in_code']}.json"
    receipt = _read_json(path, "recibo ACK")
    if receipt.get("relevo_id") != journal.get("relevo_id"):
        raise RelevoError("recibo ACK de otro relevo")
    return path


def _run(
    args: argparse.Namespace, argv: list[str], extra_env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Ejecuta una orden bajo el motor y devuelve sus tres salidas."""
    environment = dict(os.environ)
    if extra_env:
        environment.update(extra_env)
    return args.entorno.run(argv, args.motor_root, environment)


def _show_failure(rc: int, stdout: str, stderr: str) -> str:
    """Imprime la salida completa del hijo que fallo y compone una causa."""
    if stdout:
        print(stdout, end="" if stdout.endswith("\n") else "\n")
    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n")
    return f"programa hijo termino rc {rc}"


def _flight_snapshot(flight: Path) -> dict[str, bytes]:
    """Captura las superficies que el ensayo no puede modificar."""
    names = (
        "flight_roster.json",
        "session_registry.json",
        "relevo_journal.json",
        "roster_changes.jsonl",
    )
    return {
        name: (flight / name).read_bytes() for name in names if (flight / name).exists()
    }


def _required_rehearsal_line(output: str, pattern: str, label: str) -> None:
    """Exige exactamente una linea completa del contrato de ensayo."""
    matches = [line for line in output.splitlines() if re.fullmatch(pattern, line)]
    if len(matches) != 1:
        raise RelevoError(
            f"NO_MEDIDO ensayo: {label} ausente, ambiguo o con rc incorrecto"
        )


def _python(args: argparse.Namespace, script: str) -> str:
    """Devuelve la ruta del programa Python del motor."""
    return str(args.motor_root / "scripts" / script)


def _required(args: argparse.Namespace, names: tuple[str, ...]) -> None:
    """Comprueba opciones obligatorias y nombra la primera ausente."""
    for name in names:
        if getattr(args, name, None) in (None, ""):
            raise RelevoError(f"falta --{name.replace('_', '-')}")


def _reason(args: argparse.Namespace) -> str:
    """Compone el motivo auditable de la rotacion."""
    if args.reason:
        if getattr(args, "limite_declarado", None):
            return (
                f"{args.reason}; LIMITE declarado {args.limite_declarado}; "
                f"prueba={args.prueba}"
            )
        if getattr(args, "orden_usuario", None):
            return f"{args.reason}; orden_usuario={args.orden_usuario}"
        return args.reason
    if getattr(args, "limit_reason", None):
        return args.limit_reason
    return "relevo planificado"


def _prepare(args: argparse.Namespace, ids: tuple[str, ...]) -> dict[str, Path]:
    """Genera ARRANQUE y HANDOFF desde los programas canonicos."""
    _required(args, ("in_code", "in_thread", "monitor", "probe", "codex_home"))
    for label in ("monitor", "probe", "codex_home", "backlog"):
        _path_guard(args, getattr(args, label, None), f"--{label.replace('_', '-')}")
    day = _now(args.entorno).astimezone(dt.timezone.utc).strftime("%Y%m%d")
    design = args.flight_dir / "diseno"
    design.mkdir(parents=True, exist_ok=True)
    arranque = design / f"ARRANQUE_{args.in_code}_{day}.md"
    handoff = design / f"HANDOFF_{args.in_code}.md"
    gen = [
        sys.executable,
        _python(args, "flight/gen_brief_roles.py"),
        "--tipo",
        "arranque",
        "--out",
        str(arranque),
        "--in-code",
        args.in_code,
        "--in-thread",
        args.in_thread,
        "--motor-root",
        str(args.motor_root),
        "--flight-dir",
        str(args.flight_dir),
        "--ops-dir",
        str(args.ops_dir),
        "--python",
        sys.executable,
        "--monitor",
        str(args.monitor),
        "--probe",
        str(args.probe),
        "--codex-home",
        str(args.codex_home),
    ]
    rc, out, err = _run(args, gen)
    if rc != 0:
        raise RelevoError(_show_failure(rc, out, err))
    hand = [
        sys.executable,
        _python(args, "flight/render_latido.py"),
        "--handoff",
        "--fl-dir",
        str(args.flight_dir),
        "--in-code",
        args.in_code,
        "--motor-root",
        str(args.motor_root),
        "--out",
        str(handoff),
    ]
    rc, out, err = _run(args, hand)
    if rc != 0:
        raise RelevoError(_show_failure(rc, out, err))
    if not arranque.is_file() or not handoff.is_file():
        raise RelevoError("preparar no produjo ARRANQUE y HANDOFF")
    return {"arranque": arranque, "handoff": handoff}


def _prepared(
    args: argparse.Namespace, ids: tuple[str, ...]
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Obtiene el ultimo preparar de este relevo."""
    steps = _last_steps(_step_log_path(args))
    for item in reversed(steps):
        incoming = item.get("entrante") or {}
        outgoing = item.get("saliente", {})
        if (
            item.get("paso") == "preparar"
            and item.get("rc") == 0
            and outgoing.get("codigo") == ids[0]
            and outgoing.get("hilo") == ids[1]
            and incoming.get("codigo") == ids[2]
            and incoming.get("hilo") == ids[3]
        ):
            routes = {key: Path(item["rutas"][key]) for key in ("arranque", "handoff")}
            return routes, item
    raise RelevoError("no consta un preparar correcto; ejecuta preparar")


def _limit(args: argparse.Namespace, ids: tuple[str, ...]) -> tuple[str, str]:  # noqa: C901
    """Valida el limite persistido o una excepcion documentada."""
    state_path = args.ops_dir / "ctx_tick_state.json"
    if args.limite_declarado and args.orden_usuario:
        raise RelevoError("--limite-declarado y --orden-usuario son excluyentes")
    if args.prueba and not args.limite_declarado:
        raise RelevoError("--prueba requiere --limite-declarado")
    if args.limite_declarado:
        if not args.prueba:
            raise RelevoError("--limite-declarado requiere --prueba")
        if args.limite_declarado not in LIMITS:
            raise RelevoError("--limite-declarado invalido")
        return args.limite_declarado, args.prueba
    if args.orden_usuario:
        try:
            user_msgs = importlib.import_module("scripts.flight.user_msgs")
            decision = user_msgs.validate_user_message_id(args.orden_usuario)
        except (ImportError, OSError, ValueError) as exc:
            raise RelevoError(f"orden de usuario ilegible: {exc}") from exc
        if not getattr(decision, "valid", False):
            raise RelevoError(
                f"orden de usuario rechazada: {getattr(decision, 'code', decision)}"
            )
        return "orden-usuario", args.orden_usuario
    state = _read_json(state_path, "ctx_tick_state")
    sessions = state.get("sessions")
    if not isinstance(sessions, dict):
        raise RelevoError(
            "NO_MEDIDO LIMITE: sessions ausente; mide otra vez con espera"
        )
    out_code = ids[0]
    entry = sessions.get(out_code)
    if not isinstance(entry, dict):
        raise RelevoError(
            f"NO_MEDIDO LIMITE: sesion {out_code} ausente; mide otra vez con espera"
        )
    limit = entry.get("limite_persistido")
    if not isinstance(limit, dict):
        raise RelevoError("NO_MEDIDO LIMITE ausente; mide otra vez con espera")
    reason = limit.get("motivo")
    normalized_reason = str(reason).strip().upper() if reason is not None else ""
    if normalized_reason != "UMBRAL_HITO":
        raise RelevoError(
            f"NO_MEDIDO LIMITE motivo={reason!r}; mide otra vez con espera"
        )
    return str(reason), str(entry.get("pico", ""))


def _phase_snapshot(  # noqa: C901
    args: argparse.Namespace, ids: tuple[str, ...]
) -> tuple[dict[str, Any], dict[str, Path], tuple[str, str]]:
    """Comprueba roster, HEAD, ensayo, limite y diario en una sola funcion."""
    journal = (
        _journal(args.flight_dir)
        if (args.flight_dir / "relevo_journal.json").exists()
        else {}
    )
    if journal:
        journal_ids = _journal_identities(journal)
        same_relevo = journal_ids[:4] == ids[:4]
        if same_relevo and journal.get("state") != "RB_DONE":
            raise RelevoError(
                f"fase A ya hecha o abierta segun el diario: {journal.get('state')}"
            )
        if not same_relevo and journal.get("state") in {
            "A_DONE",
            "B_INTENT",
            "RB_INTENT",
        }:
            raise RelevoError(f"diario de otro relevo abierto: {journal.get('state')}")
    coord, sup = _roles(_roster(args.flight_dir))
    out_code, out_thread = _identity(coord, "saliente")
    actor_code, actor_thread = _identity(sup, "actor")
    if (out_code, out_thread, actor_code, actor_thread) != (
        ids[0],
        ids[1],
        ids[4],
        ids[5],
    ):
        raise RelevoError("roster cambio durante el relevo")
    routes, prepared = _prepared(args, ids)
    current_head = _head(args)
    if current_head is None:
        raise RelevoError("HEAD no medible; no es un repositorio git")
    if current_head != prepared.get("head"):
        raise RelevoError("HEAD cambio; repite preparar")
    if any(not path.is_file() for path in routes.values()):
        raise RelevoError("ARRANQUE o HANDOFF ausente; repite preparar")
    if prepared.get("sha12") != {key: _sha12(value) for key, value in routes.items()}:
        raise RelevoError("ARRANQUE o HANDOFF cambio; repite preparar")
    ensayos = _last_steps(_step_log_path(args))
    matching = [
        item
        for item in ensayos
        if item.get("paso") == "ensayar"
        and item.get("saliente", {}).get("codigo") == ids[0]
        and item.get("saliente", {}).get("hilo") == ids[1]
        and (item.get("entrante") or {}).get("codigo") == ids[2]
        and (item.get("entrante") or {}).get("hilo") == ids[3]
    ]
    if not matching:
        raise RelevoError("no consta ensayo correcto para este relevo")
    rehearsal = matching[-1]
    if rehearsal.get("rc") != 0:
        raise RelevoError("el ultimo ensayo de este relevo no fue correcto")
    if rehearsal.get("head") != current_head or rehearsal.get("sha12") != prepared.get(
        "sha12"
    ):
        raise RelevoError("ensayo no corresponde al HEAD y documentos actuales")
    if journal.get("state") == "RB_DONE":

        def parse_ts(value: object) -> dt.datetime | None:
            """Parse one journal timestamp for the post-rollback rehearsal gate."""
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)

        rollback_ts = parse_ts(journal.get("rollback_ts"))
        rehearsal_ts = parse_ts(rehearsal.get("ts"))
        if rollback_ts is None or rehearsal_ts is None or rehearsal_ts <= rollback_ts:
            raise RelevoError("ensayo no es posterior al rollback")
    args.limit_info = _limit(args, ids)
    if args.limite_declarado:
        args.limit_reason = (
            f"relevo {ids[0]} -> {ids[2]}; LIMITE declarado "
            f"{args.limit_info[0]}; prueba={args.limit_info[1]}"
        )
    elif args.orden_usuario:
        args.limit_reason = (
            f"relevo {ids[0]} -> {ids[2]}; orden_usuario={args.orden_usuario}"
        )
    else:
        args.limit_reason = (
            f"relevo {ids[0]} -> {ids[2]}, tramo "
            f"{args.limit_info[1] or 'no medido'}: LIMITE persistido"
        )
    return journal, routes, (actor_code, actor_thread)


def _lock_file(args: argparse.Namespace) -> Path:
    """Resuelve el cerrojo del corredor desde el repositorio motor."""
    module = importlib.import_module("scripts.run_pytest_safe")
    return Path(module.resolve_coordination_paths(args.motor_root).cross_worktree_lock)


def _suite_holder(args: argparse.Namespace) -> Any:
    """Lee el cerrojo antes de llamar a su lector que puede borrarlo."""
    path = _lock_file(args)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RelevoError(f"NO_MEDIDO cerrojo pytest ilegible: {exc}") from exc
    pid = payload.get("pid") if isinstance(payload, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RelevoError("NO_MEDIDO cerrojo pytest sin pid entero positivo")
    module = importlib.import_module("scripts.run_pytest_safe")
    return module.read_live_cross_worktree_holder(path)


def _queue_reason(args: argparse.Namespace) -> str | None:
    """Comprueba la cola sin pausar ni reanudarla."""
    module = importlib.import_module("scripts.flight.cola_pytest")
    return module.rechazo_de_cola(args.motor_root, "", "", None)


def _wait_turn(
    args: argparse.Namespace, phase: str, deadline: dt.datetime | None = None
) -> None:
    """Espera hasta que el cerrojo de pytest y, en A, la cola esten libres."""
    warned_queue = False
    while True:
        now = _now(args.entorno)
        if deadline is not None and now >= deadline:
            raise RelevoError("tope alcanzado esperando el turno de pytest")
        holder = _suite_holder(args)
        queue = _queue_reason(args) if phase == "A" else None
        if queue and "no comprobable" in queue.lower():
            raise RelevoError(queue)
        if queue and not warned_queue:
            print(
                "cola viva; ejecuta "
                f"{sys.executable} {_python(args, 'flight/cola_pytest.py')} pausar "
                f"--flight-dir {args.flight_dir}"
            )
            warned_queue = True
        if holder is None and queue is None:
            return
        args.entorno.dormir(3)


def _rotator_args(
    args: argparse.Namespace,
    ids: tuple[str, ...],
    actor: tuple[str, str],
    mode: str,
    backups: Path,
    routes: dict[str, Path] | None = None,
) -> list[str]:
    """Compone la llamada completa al rotador sin shell."""
    out_code, out_thread, in_code, in_thread, _actor_code, _actor_thread = ids
    actor_code, actor_thread = actor
    argv = [
        sys.executable,
        _python(args, "flight/rotate_coordinator_real.py"),
        "--motor-root",
        str(args.motor_root),
        "--fl-dir",
        str(args.flight_dir),
        "--backups-dir",
        str(backups),
        "--out-code",
        out_code,
        "--out-thread",
        out_thread,
        "--in-code",
        in_code,
        "--in-thread",
        in_thread,
        "--slot",
        f"coordinadora-{in_code.split('-')[-1]}",
        "--actor",
        actor_code,
        "--actor-thread",
        actor_thread,
        "--approved-by",
        args.approved_by,
        "--reason",
        _reason(args),
    ]
    if routes:
        argv += [
            "--package",
            str(routes["arranque"]),
            "--handoff",
            str(routes["handoff"]),
        ]
    if mode == "rehearsal":
        argv.append("--rehearsal")
    elif mode == "rollback":
        argv.append("--rollback")
    else:
        argv += ["--apply-phase", mode]
    return argv


def _ensayar(args: argparse.Namespace, ids: tuple[str, ...]) -> None:
    """Ensaya fuera del vuelo y juzga todas las lineas canonicas."""
    routes, prepared = _prepared(args, ids)
    current = _head(args)
    if current is None:
        raise RelevoError("HEAD no medible; no es un repositorio git")
    if current != prepared.get("head"):
        raise RelevoError("HEAD cambio; manda repetir preparar")
    check = [
        sys.executable,
        _python(args, "flight/gen_brief_roles.py"),
        "--comprobar",
        str(routes["arranque"]),
    ]
    rc, out, err = _run(args, check)
    if rc != 0:
        raise RelevoError(_show_failure(rc, out, err))
    if not (out.strip() or err.strip()):
        raise RelevoError("gen_brief_roles.py --comprobar no produjo confirmacion")
    backup = Path(tempfile.mkdtemp(prefix="relevo_ensayo_"))
    before = _flight_snapshot(args.flight_dir)
    rc, out, err = _run(
        args, _rotator_args(args, ids, (ids[4], ids[5]), "rehearsal", backup, routes)
    )
    print(out, end="" if out.endswith("\n") else "\n")
    if err:
        print(err, end="" if err.endswith("\n") else "\n")
    if rc != 0:
        raise RelevoError(f"ensayo termino rc {rc}")
    _required_rehearsal_line(out, r"PARIDAD ARRANQUE: rc 0", "paridad")
    _required_rehearsal_line(out, r"ESTADO FIRMADO: rc 0", "estado firmado")
    _required_rehearsal_line(out, r"HANDOFF: ok", "handoff")
    _required_rehearsal_line(out, r"ARRANQUE VALORES: ok", "valores de arranque")
    _required_rehearsal_line(
        out,
        rf"TRAS FASE A guard acting={re.escape(ids[2])}: rc 0 .*",
        "guarda entrante A",
    )
    _required_rehearsal_line(
        out,
        rf"TRAS FASE A guard acting={re.escape(ids[0])} \(control: debe FALLAR, ya no es la coordinadora\): rc (?:-[1-9]\d*|[1-9]\d*)(?: .*)?",
        "guarda saliente A",
    )
    _required_rehearsal_line(
        out,
        rf"TRAS FASE B guard acting={re.escape(ids[2])}: rc 0 .*",
        "guarda entrante B",
    )
    _required_rehearsal_line(
        out,
        r"CONTROL NEGATIVO \(roster rotado, registro NO\): rc 1 \(debe ser 1\)(?: .*)?",
        "control negativo",
    )
    _required_rehearsal_line(
        out, r"FICHEROS REALES INTACTOS: True(?: .*)?", "ficheros intactos"
    )
    after = _flight_snapshot(args.flight_dir)
    if before != after:
        changed = sorted(set(before) ^ set(after))
        if changed:
            bad = changed[0]
        else:
            bad = next(name for name in before if before[name] != after[name])
        raise RelevoError(f"ensayo modifico el vuelo: {bad}")


def _phase(args: argparse.Namespace, ids: tuple[str, ...], phase: str) -> None:  # noqa: C901
    """Aplica una fase despues de dos comprobaciones identicas."""
    if phase == "B":
        journal = _journal(args.flight_dir)
        _validate_journal_options(args, journal)
        if journal.get("state") == "B_DONE":
            raise RelevoError("fase B ya hecha")
        if journal.get("state") not in {"A_DONE", "B_INTENT"}:
            raise RelevoError("fase B requiere A_DONE o B_INTENT")
        _ack_receipt_for_journal(args, journal)
        deadline = dt.datetime.fromisoformat(journal["ack_deadline"])
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=dt.timezone.utc)
        if journal.get("state") == "B_INTENT":
            deadline = _now(args.entorno) + dt.timedelta(minutes=args.tope_min)
        elif _now(args.entorno) >= deadline:
            raise RelevoError("plazo de fase B vencido (900 s)")
        routes, _ = _prepared(args, ids)
        _wait_turn(args, phase, deadline)
        if _now(args.entorno) >= deadline:
            raise RelevoError("plazo de fase B vencido (900 s)")
        actor = _journal_identities(journal)[4:]
    else:
        journal, routes, actor = _phase_snapshot(args, ids)
        _wait_turn(
            args, phase, _now(args.entorno) + dt.timedelta(minutes=args.tope_min)
        )
        journal, routes, actor = _phase_snapshot(args, ids)
        protected_before = {
            name: (args.flight_dir / name).read_bytes()
            for name in ("flight_roster.json", "session_registry.json")
            if (args.flight_dir / name).exists()
        }
    paso_id = str(uuid.uuid4())
    args.paso_id = paso_id
    rc, out, err = _run(
        args,
        _rotator_args(
            args,
            ids
            if phase == "A"
            else _journal_identities(_journal(args.flight_dir))[:4] + actor,
            actor,
            phase,
            args.flight_dir / "diseno" / _actor_copy_name(actor[0]) / "relevo_copias",
            routes,
        ),
        {"RELEVO_PASO_ID": paso_id},
    )
    if rc != 0:
        _show_failure(rc, out, err)
    try:
        journal_after = _journal(args.flight_dir)
    except RelevoError:
        journal_after = {}
    expected = f"{phase}_DONE"
    if (
        journal_after.get("state") != expected
        or _journal_identities(journal_after)[:4] != ids[:4]
    ):
        if phase == "A":
            changed = [
                name
                for name, value in protected_before.items()
                if not (args.flight_dir / name).exists()
                or (args.flight_dir / name).read_bytes() != value
            ]
            if not changed:
                raise RelevoError("FASE A fallida y restaurada: se puede repetir")
            copies = _copy_dir(args, actor[0])
            suffix = ids[2].lower().replace("-", "")
            roster_copy = copies / f"flight_roster.json.pre_rotacion_{suffix}"
            registry_copy = copies / f"session_registry.json.pre_rotacion_{suffix}"
            raise RelevoError(
                "FASE A fallida sin restaurar: roster o registro cambiaron; "
                f"copias previas: {roster_copy}, {registry_copy}; "
                "salida manual seccion 5 de 586c"
            )
        raise RelevoError(f"rotador rc {rc}, pero el diario no dice {expected}")
    if rc != 0:
        print(f"diario {expected}; el rotador termino rc {rc}")
    if phase == "B" and (args.flight_dir / "cola_pytest" / "pausa.json").exists():
        print("recuerda reanudar la cola y volver a lanzar correr")


def _ack(args: argparse.Namespace) -> Path:
    """Encuentra el ACK y escribe el recibo que valida el rotador."""
    journal = _journal(args.flight_dir)
    if journal.get("state") != "A_DONE":
        raise RelevoError("ack requiere A_DONE")
    out_code, out_thread, in_code, in_thread, actor_code, actor_thread = (
        _journal_identities(journal)
    )
    module = importlib.import_module("scripts.flight.rotate_coordinator_real")
    start = dt.datetime.fromisoformat(journal["phase_a_ts"])
    end = min(start + dt.timedelta(seconds=900), _now(args.entorno))
    ns = argparse.Namespace(in_code=in_code, in_thread=in_thread)
    try:
        message_id = module._find_t3_ack_message_id(ns, start, end)
    except Exception as exc:
        raise RelevoError(f"T3 ilegible: {exc}") from exc
    if not message_id:
        raise RelevoError("no consta ACK en T3")
    verifier_module = module._load_user_msgs_module()
    verifier = verifier_module._load_verifier()
    database = verifier_module._database_path(None)
    connection = verifier.open_store_ro(database, timeout=5.0)
    try:
        row = verifier._fetch_one(
            connection, verifier._SQL_BY_MESSAGE_ID, (message_id,)
        )
        if row is None:
            raise RelevoError("mensaje ACK ausente al releerlo")
        record = verifier._row_to_record(row)
    finally:
        connection.close()
    receipt = {
        "relevo_id": journal["relevo_id"],
        "out_code": out_code,
        "out_thread": out_thread,
        "in_code": in_code,
        "in_thread": in_thread,
        "ack_ts": record.created_dt.isoformat(),
        "nonce": str(uuid.uuid4()),
        "by": f"{actor_code}:{message_id}",
        "actor_thread": actor_thread,
        "actor_code": actor_code,
    }
    path = args.flight_dir / "diseno" / f"RECIBO_ACK_{in_code}.json"
    if path.exists():
        copies = (
            args.flight_dir / "diseno" / _actor_copy_name(actor_code) / "relevo_copias"
        )
        copies.mkdir(parents=True, exist_ok=True)
        previous = copies / (path.name + ".previo")
        index = 1
        while previous.exists():
            previous = copies / f"{path.name}.previo.{index}"
            index += 1
        shutil.copy2(path, previous)
    temporary = path.with_name(path.name + ".validating")
    try:
        _write_json_atomic(temporary, receipt)
        validation_args = argparse.Namespace(**receipt, ack_receipt=str(temporary))
        module._validate_ack(
            args.flight_dir,
            validation_args,
            journal,
            _iso(_now(args.entorno)),
        )
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return path


def _heartbeat(args: argparse.Namespace) -> dict[str, Path]:  # noqa: C901
    """Genera los dos latidos y ejecuta la comprobacion de wiring."""
    journal = _journal(args.flight_dir)
    if journal.get("state") != "B_DONE":
        raise RelevoError("latidos requiere B_DONE")
    _required(args, ("monitor", "probe", "codex_home"))
    out_code, _, in_code, _, _actor_code, _ = _journal_identities(journal)
    backlog = args.backlog or _first_ancestor_backlog(args.flight_dir)
    if backlog is None:
        raise RelevoError("falta --backlog y no se encontro backlog.md")
    _path_guard(args, backlog, "--backlog")
    design = args.flight_dir / "diseno"
    day = _now(args.entorno).astimezone(dt.timezone.utc).strftime("%Y%m%d")
    specifications = (
        ("coordinadora", in_code, 15, ""),
        ("supervisora", out_code, 30, "_sup"),
    )
    paths: dict[str, Path] = {}
    for role, code, _cadence, suffix in specifications:
        pattern = f"LATIDO_{code}{suffix}_v"
        versions = []
        for path in design.glob(pattern + "*.md"):
            version = _heartbeat_version(path)
            if version is not None:
                versions.append(version)
        version = max(versions, default=0) + 1
        path = design / f"{pattern}{version}_{day}.md"
        paths[role] = path
    command_values = {
        "coordinadora": paths["coordinadora"],
        "supervisora": paths["supervisora"],
    }
    for role, _code, cadence, _suffix in specifications:
        path = paths[role]
        command = [
            sys.executable,
            _python(args, "flight/render_latido.py"),
            "--from-template",
            "--out",
            str(path),
            "--roster",
            str(args.flight_dir / "flight_roster.json"),
            "--rol",
            role,
            "--vuelo-id",
            args.flight_dir.name,
            "--motor-root",
            str(args.motor_root),
            "--fl-dir",
            str(args.flight_dir),
            "--ops-dir",
            str(args.ops_dir),
            "--backlog",
            str(backlog),
            "--python",
            sys.executable,
            "--powershell",
            str(
                args.powershell
                or (
                    Path(os.environ.get("SYSTEMROOT", "C:/Windows"))
                    / "System32"
                    / "WindowsPowerShell"
                    / "v1.0"
                    / "powershell.exe"
                )
            ),
            "--latido-coordinadora",
            str(command_values["coordinadora"]),
            "--latido-supervisora",
            str(command_values["supervisora"]),
            "--cadencia-min",
            str(cadence),
            "--comando-cupo-opcional",
            f"{sys.executable} {args.motor_root / 'scripts' / 'flight' / 'quota_tick.py'} --flight-dir {args.flight_dir} --monitor {args.monitor} --probe {args.probe} --codex-home {args.codex_home}",
        ]
        rc, out, err = _run(args, command)
        if rc != 0:
            raise RelevoError(_show_failure(rc, out, err))
        if not path.is_file() or not path.read_bytes():
            raise RelevoError("render_latido.py no produjo un latido no vacio")
    check = [
        sys.executable,
        _python(args, "flight/check_latido_alert_wiring.py"),
        "--flight-dir",
        str(args.flight_dir),
        "--roster-path",
        str(args.flight_dir / "flight_roster.json"),
        "--ops-dir",
        str(args.ops_dir),
        "--latido-file",
        f"coordinadora={paths['coordinadora']}",
        "--latido-file",
        f"supervisora={paths['supervisora']}",
    ]
    rc, out, err = _run(args, check)
    if rc != 0:
        raise RelevoError(_show_failure(rc, out, err))
    if not (out.strip() or err.strip()):
        raise RelevoError("check_latido_alert_wiring.py no produjo confirmacion")
    return paths


def _heartbeat_version(path: Path) -> int | None:
    """Extrae una version de latido sin convertir nombres ilegibles."""
    try:
        value = path.name.split("_v", 1)[1].split("_", 1)[0]
        return int(value.split(".", 1)[0])
    except (ValueError, IndexError):
        return None


def _message(args: argparse.Namespace, kind: str) -> None:  # noqa: C901
    """Imprime el mensaje literal de la fase solicitada.

    Before: el diario contiene la fase solicitada y sus identidades durables.
    During: prepara las rutas y, para B, valida el recibo de latidos del relevo.
    After: imprime exclusivamente el mensaje de A o B definido por el protocolo.
    """
    journal = _journal(args.flight_dir)
    expected = "A_DONE" if kind == "A" else "B_DONE"
    if journal.get("state") != expected:
        raise RelevoError(f"mensaje {kind} requiere {expected}")
    out_code, out_thread, in_code, in_thread, actor_code, actor_thread = (
        _journal_identities(journal)
    )
    routes, _prepared_record = _prepared(args, _journal_identities(journal))
    draft = sorted(
        (args.flight_dir / "diseno").glob(f"HANDOFF_{out_code}_BORRADOR_*.md")
    )
    motor_head = str(_head(args) or "")[:12]
    destination_head = _destination_head(args)[:12]
    if kind == "A":
        print(
            f"FASE A APLICADA. Te escribe {actor_code} ({actor_thread}), que ejecuta el relevo. "
            f"Eres {in_code}, la coordinadora ENTRANTE; la saliente es {out_code}."
        )
        print("Lee enteros y en este orden:")
        print(f'1. ARRANQUE "{routes["arranque"]}" {_sha12(routes["arranque"])}')
        print(f'2. HANDOFF "{routes["handoff"]}" {_sha12(routes["handoff"])}')
        if draft:
            print(f'3. BORRADOR "{draft[-1]}" {_sha12(draft[-1])}')
        else:
            print("3. BORRADOR no consta")
        orders = importlib.import_module("scripts.flight.user_orders_registry")
        first, *rest = orders.summary_lines(args.flight_dir / orders.FILE_NAME)
        print(f"4. {orders.printable(first)}")
        for line in rest:
            print(orders.printable(line))
        print(
            "El resumen es lectura de quien anoto; manda el texto. Leelo, y anota o retira ordenes, con: "
            f'"{sys.executable}" "{_python(args, "flight/user_orders_registry.py")}" '
            f'listar|anotar|aplicar|retirar --flight-dir "{args.flight_dir}"'
        )
        print(
            f'Mide git rev-parse HEAD en "{args.motor_root}" y en "{_destination_root(args)}".'
        )
        print(f"Medido por el actor: HEAD {motor_head}, D {destination_head}")
        print(
            f"Envia a {actor_thread}, antes de {journal.get('ack_deadline')}, exactamente: "
            f"ACK {in_code}: HEAD <sha12>, D <sha12>"
        )
        print("No lances nada ni toques el registro hasta recibir FASE B.")
        return

    current_ids = {(out_code, out_thread, in_code, in_thread)}
    heartbeat = next(
        (
            item
            for item in reversed(_last_steps(_step_log_path(args)))
            if item.get("paso") == "latidos"
            and item.get("rc") == 0
            and (
                item.get("saliente", {}).get("codigo"),
                item.get("saliente", {}).get("hilo"),
                (item.get("entrante") or {}).get("codigo"),
                (item.get("entrante") or {}).get("hilo"),
            )
            in current_ids
        ),
        None,
    )
    if heartbeat is None:
        raise RelevoError("mensaje B requiere un recibo latidos rc 0")
    heartbeat_routes = heartbeat.get("rutas")
    if not isinstance(heartbeat_routes, dict):
        raise RelevoError("mensaje B requiere rutas de latidos")
    heartbeat_paths: dict[str, Path] = {}
    for role in ("coordinadora", "supervisora"):
        value = heartbeat_routes.get(role)
        if not isinstance(value, str) or not value:
            raise RelevoError(f"mensaje B requiere ruta de latido {role}")
        path = Path(value)
        if not path.is_file():
            raise RelevoError(f"mensaje B requiere fichero de latido {role}")
        heartbeat_paths[role] = path

    print(
        f"FASE B APLICADA. {in_code} ({in_thread}) es la coordinadora activa. "
        f"La supervisora es {out_code} ({out_thread}); {actor_code} pasa a cascada."
    )
    for role in ("coordinadora", "supervisora"):
        path = heartbeat_paths[role]
        print(f'LATIDO {role} "{path}" {_sha12(path)}')
        print(
            f'"{sys.executable}" "{_python(args, "flight/tick_latido.py")}" '
            f'--latido "{path}" --rol {role} --programar'
        )
        print(
            "Si termina con rc 0 y no imprime nada, NO se ha programado: avisa a la supervisora."
        )
    registry = args.flight_dir / "session_registry.json"
    ledger = args.flight_dir / "registry_changes.jsonl"
    roster = args.flight_dir / "flight_roster.json"
    comms = args.ops_dir / "comms_ledger.jsonl"
    print("Traspasos, en seco (sin --apply):")
    for source, target in ((out_code, in_code), (actor_code, out_code)):
        print(
            f'"{sys.executable}" "{_python(args, "flight/registry_ops.py")}" traspaso '
            f'--de {source} --a {target} --registry "{registry}" --ledger "{ledger}" '
            f'--roster "{roster}" --by {actor_code} '
            f'--reason "relevo {out_code} -> {in_code}" --comms-ledger "{comms}"'
        )


def _destination_head(args: argparse.Namespace) -> str:
    """Obtiene HEAD completo del repositorio que contiene el vuelo."""
    git = shutil.which("git")
    if git is None:
        raise RelevoError("git no disponible para HEAD del destino")
    result = subprocess.run(  # noqa: S603
        [git, "-C", str(args.flight_dir), "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RelevoError("HEAD destino no medible")
    value = result.stdout.decode("ascii", "replace").strip()
    if not value:
        raise RelevoError("HEAD destino vacio")
    return value


def _destination_root(args: argparse.Namespace) -> str:
    """Obtiene la raiz git del destino que contiene el vuelo."""
    git = shutil.which("git")
    if git is None:
        raise RelevoError("git no disponible para raiz del destino")
    result = subprocess.run(  # noqa: S603
        [git, "-C", str(args.flight_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RelevoError("raiz destino no medible")
    value = result.stdout.decode("ascii", "replace").strip()
    if not value:
        raise RelevoError("raiz destino vacia")
    return value


def _espera(args: argparse.Namespace, ids: tuple[str, ...]) -> None:
    """Mide el tramo de la saliente hasta el umbral solicitado.

    Before: ``--umbral`` es un entero no negativo y el roster conserva la
    identidad saliente.
    During: invoca ctx_tick cada minuto y acepta solo una lectura saludable.
    After: devuelve cuando el tramo alcanza el umbral o falla con la lectura
    literal y la causa del proceso hijo.
    """
    if not isinstance(args.umbral, int) or args.umbral < 0:
        raise RelevoError("--umbral debe ser un entero no negativo")
    out_code, out_thread = ids[:2]
    roster = args.flight_dir / "flight_roster.json"
    registry = args.flight_dir / "session_registry.json"
    deadline = _now(args.entorno) + dt.timedelta(minutes=args.tope_min)
    last = ""
    while True:
        if _now(args.entorno) >= deadline:
            raise RelevoError(
                f"tope alcanzado; ultima lectura literal: {last or 'NO MEDIDO'}"
            )
        command = [
            sys.executable,
            _python(args, "flight/ctx_tick.py"),
            "--role",
            "supervisora",
            "--session-code",
            out_code,
            "--marker",
            out_code,
            "--thread-id",
            out_thread,
            "--roster-path",
            str(roster),
            "--session-registry",
            str(registry),
            "--ops-dir",
            str(args.ops_dir),
        ]
        rc, stdout, stderr = _run(args, command)
        last = stdout.strip() or stderr.strip()
        if rc != 0:
            raise RelevoError(_show_failure(rc, stdout, stderr))
        line = next(
            (item for item in stdout.splitlines() if item.startswith("CTX_LECTURA")), ""
        )
        fields = dict(item.split("=", 1) for item in line.split()[1:] if "=" in item)
        state = fields.get("estado", "")
        try:
            segment = int(fields.get("tramo", "-1"))
        except ValueError:
            segment = -1
        if state not in {"NO_MEDIDO", "DEGRADADO", "FALLO"} and segment >= args.umbral:
            return
        args.entorno.dormir(60)


def _dia(args: argparse.Namespace) -> None:
    """Materializa el manifiesto diario y aparta dias anteriores sin borrar."""
    hook_path = ROOT / ".agent" / "hooks" / "session_start_hook.py"
    spec = importlib.util.spec_from_file_location("session_start_hook_232v", hook_path)
    if spec is None or spec.loader is None:
        raise RelevoError("no se pudo cargar session_start_hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    day = _now(args.entorno).astimezone(dt.timezone.utc).strftime("%Y%m%d")
    target = module._manifest_path(args.flight_dir, day)
    if not target.exists():
        module.materialize_manifest(
            args.flight_dir, motor_root=args.motor_root, day=day
        )
    _, sup = _roles(_roster(args.flight_dir))
    actor, _ = _identity(sup, "actor")
    copies = args.flight_dir / "diseno" / _actor_copy_name(actor) / "relevo_copias"
    copies.mkdir(parents=True, exist_ok=True)
    for path in (args.flight_dir / "diseno").glob("MANIFIESTO_ARRANQUE_ROLES_*.md"):
        if path != target:
            destination = copies / path.name
            index = 1
            while destination.exists():
                destination = copies / f"{path.name}.{index}"
                index += 1
            shutil.move(str(path), str(destination))


def _state(args: argparse.Namespace) -> None:
    """Muestra el diario y el siguiente paso sin escribir."""
    journal = (
        _journal(args.flight_dir)
        if (args.flight_dir / "relevo_journal.json").exists()
        else None
    )
    steps = _last_steps(_step_log_path(args))
    print(
        json.dumps(
            {
                "diario": journal,
                "pasos": [item.get("paso") for item in steps],
                "siguiente": _next_step(journal, steps),
            },
            ensure_ascii=False,
        )
    )


def _next_step(journal: dict[str, Any] | None, steps: list[dict[str, Any]]) -> str:  # noqa: C901
    """Determina el siguiente paso observable.

    Before: ``journal`` y ``steps`` contienen el diario y sus recibos legibles.
    During: limita las fases abiertas al relevo actual y calcula el corte global.
    After: devuelve el siguiente paso, incluido el ciclo diario tras un cierre.
    """
    current_ids = (
        {
            (
                journal.get("out_code"),
                journal.get("out_thread"),
                journal.get("in_code"),
                journal.get("in_thread"),
            )
        }
        if journal
        else set()
    )
    valid_items = []
    if journal:
        for item in steps:
            if item.get("rc") != 0:
                continue
            if (
                item.get("saliente", {}).get("codigo"),
                item.get("saliente", {}).get("hilo"),
                (item.get("entrante") or {}).get("codigo"),
                (item.get("entrante") or {}).get("hilo"),
            ) not in current_ids:
                continue
            valid_items.append(item)
    valid = {item.get("paso") for item in valid_items}
    state = journal.get("state") if journal else None
    if state == "A_DONE":
        if "mensaje A" not in valid:
            return "mensaje A"
        return "ack" if "ack" not in valid else "fase B"
    if state == "B_INTENT":
        return "fase B"
    if state == "RB_INTENT":
        return "volver"
    current_line_indexes = [
        index
        for index, item in enumerate(steps)
        if (
            item.get("saliente", {}).get("codigo"),
            item.get("saliente", {}).get("hilo"),
            (item.get("entrante") or {}).get("codigo"),
            (item.get("entrante") or {}).get("hilo"),
        )
        in current_ids
    ]
    newer_relevo = any(
        index > max(current_line_indexes, default=-1)
        and item.get("rc") == 0
        and item.get("paso") in {"preparar", "ensayar"}
        and (
            item.get("saliente", {}).get("codigo"),
            item.get("saliente", {}).get("hilo"),
            (item.get("entrante") or {}).get("codigo"),
            (item.get("entrante") or {}).get("hilo"),
        )
        not in current_ids
        for index, item in enumerate(steps)
    )
    relevo_cerrado = (not current_line_indexes) or newer_relevo
    if state == "B_DONE" and "mensaje B" not in valid and not relevo_cerrado:
        if "latidos" not in valid:
            return "latidos"
        return "mensaje B"
    closed_b = state == "B_DONE" and "mensaje B" not in valid and relevo_cerrado
    if (
        not journal
        or state == "RB_DONE"
        or (state == "B_DONE" and "mensaje B" in valid)
        or closed_b
    ):
        closed_at = -1
        for index, item in enumerate(steps):
            if item.get("rc") == 0 and item.get("paso") in {"mensaje B", "volver"}:
                closed_at = index
        post = [
            item
            for index, item in enumerate(steps)
            if index > closed_at and item.get("rc") == 0
        ]
        last = next(
            (
                item.get("paso")
                for item in reversed(post)
                if item.get("paso") in {"dia", "preparar", "ensayar"}
            ),
            None,
        )
        return {
            None: "dia",
            "dia": "preparar",
            "preparar": "ensayar",
            "ensayar": "fase A",
        }[last]
    return "fase A" if "ensayar" in valid else "preparar"


def _parser() -> argparse.ArgumentParser:
    """Construye el parser cerrado del paquete."""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "paso",
        help="paso: dia, preparar, ensayar, espera, fase, ack, latidos, mensaje, volver o estado",
        choices=(
            "dia",
            "preparar",
            "ensayar",
            "espera",
            "fase",
            "ack",
            "latidos",
            "mensaje",
            "volver",
            "estado",
        ),
    )
    parser.add_argument(
        "subpaso", nargs="?", choices=("A", "B"), help="fase A o B cuando aplica"
    )
    for name in ("flight-dir", "motor-root", "ops-dir"):
        parser.add_argument(
            "--" + name,
            dest=name.replace("-", "_"),
            required=True,
            type=Path,
            help={
                "flight-dir": "carpeta del vuelo",
                "motor-root": "raiz del motor",
                "ops-dir": "carpeta operativa donde queda relevo_pasos.jsonl",
            }[name],
        )
    parser.add_argument(
        "--in-code",
        help="codigo de la coordinadora entrante (obligatorio en preparar, ensayar, espera y fase A)",
    )
    parser.add_argument(
        "--in-thread",
        help="hilo de la coordinadora entrante (obligatorio en preparar, ensayar, espera y fase A)",
    )
    parser.add_argument(
        "--approved-by",
        help="orden que autoriza (obligatorio en ensayar, fase A, fase B y volver)",
    )
    parser.add_argument("--reason", help="motivo que recibe el rotador")
    parser.add_argument(
        "--monitor", type=Path, help="monitor (obligatorio en preparar y latidos)"
    )
    parser.add_argument(
        "--probe", type=Path, help="probe (obligatorio en preparar y latidos)"
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        help="codex-home (obligatorio en preparar y latidos)",
    )
    parser.add_argument(
        "--umbral",
        type=int,
        help="tokens del tramo a los que termina la espera (obligatorio en espera)",
    )
    parser.add_argument(
        "--tope-min",
        type=int,
        default=50,
        help="minutos maximos que esperan espera, fase A y fase B en B_INTENT",
    )
    parser.add_argument(
        "--limite-declarado",
        choices=tuple(LIMITS),
        help="limite excepcional con --prueba (solo fase A)",
    )
    parser.add_argument("--prueba", help="prueba que justifica --limite-declarado")
    parser.add_argument(
        "--orden-usuario", help="orden de usuario que justifica el limite (solo fase A)"
    )
    parser.add_argument(
        "--backlog",
        type=Path,
        help="backlog.md que usa el latido; por defecto, el del destino",
    )
    parser.add_argument(
        "--powershell",
        type=Path,
        help="powershell.exe que usa el latido; por defecto, el del sistema",
    )
    return parser


def main(argv: list[str] | None = None, entorno: Entorno | None = None) -> int:  # noqa: C901
    """Ejecuta un paso y convierte toda causa en rc 2 sin traceback."""
    args = _parser().parse_args(argv)
    args.flight_dir = args.flight_dir.resolve()
    args.motor_root = args.motor_root.resolve()
    args.ops_dir = args.ops_dir.resolve()
    args.entorno = entorno or Entorno()
    identities: tuple[str, ...] | None = None
    try:
        _guard_option_paths(args)
        if args.paso == "dia":
            _dia(args)
            try:
                _record_dia(args)
            except Exception as exc:
                print(f"AVISO: dia hecho pero fallo el recibo: {exc}")
            print("dia hecho")
        elif args.paso == "estado":
            _state(args)
        else:
            use_journal = args.paso in {"ack", "latidos", "mensaje", "volver"} or (
                args.paso == "fase" and args.subpaso == "B"
            )
            identities = (
                _journal_identities(_journal(args.flight_dir))
                if use_journal
                else _actor_and_incoming(args)
            )
            if use_journal:
                _validate_journal_options(args, _journal(args.flight_dir))
            if args.paso == "preparar":
                _required(
                    args, ("in_code", "in_thread", "monitor", "probe", "codex_home")
                )
                routes = _prepare(args, identities)
                _record_best_effort(
                    args,
                    "preparar",
                    0,
                    "hecho",
                    identities,
                    rutas={k: str(v) for k, v in routes.items()},
                    head=_head(args),
                    sha12={k: _sha12(v) for k, v in routes.items()},
                )
                print("preparar hecho")
            elif args.paso == "ensayar":
                _required(args, ("approved_by",))
                _ensayar(args, identities)
                routes, _ = _prepared(args, identities)
                _record_best_effort(
                    args,
                    "ensayar",
                    0,
                    "hecho",
                    identities,
                    rutas={k: str(v) for k, v in routes.items()},
                    head=_head(args),
                    sha12={k: _sha12(v) for k, v in routes.items()},
                )
                print("ensayar hecho")
            elif args.paso == "espera":
                _required(args, ("umbral",))
                _espera(args, identities)
                _record_best_effort(args, "espera", 0, "hecho", identities)
                print("espera hecha")
            elif args.paso == "fase":
                if args.subpaso not in {"A", "B"}:
                    raise RelevoError("fase requiere A o B")
                _required(args, ("approved_by",))
                _phase(args, identities, args.subpaso)
                _record_best_effort(
                    args, f"fase {args.subpaso}", 0, "hecho", identities
                )
                print(f"fase {args.subpaso} hecha")
            elif args.paso == "ack":
                ack_path = _ack(args)
                _record_best_effort(
                    args, "ack", 0, "hecho", identities, sha12={"ack": _sha12(ack_path)}
                )
                print("ack hecho")
            elif args.paso == "latidos":
                heartbeat_paths = _heartbeat(args)
                _record_best_effort(
                    args,
                    "latidos",
                    0,
                    "hecho",
                    identities,
                    rutas={key: str(value) for key, value in heartbeat_paths.items()},
                    sha12={
                        key: _sha12(value) for key, value in heartbeat_paths.items()
                    },
                )
                print("latidos hechos")
            elif args.paso == "mensaje":
                if args.subpaso not in {"A", "B"}:
                    raise RelevoError("mensaje requiere A o B")
                _message(args, args.subpaso)
                _record_best_effort(
                    args, f"mensaje {args.subpaso}", 0, "hecho", identities
                )
            elif args.paso == "volver":
                _required(args, ("approved_by",))
                journal = _journal(args.flight_dir)
                if journal.get("state") not in {"A_DONE", "RB_INTENT"}:
                    raise RelevoError("volver requiere A_DONE o RB_INTENT")
                deadline = dt.datetime.fromisoformat(journal["ack_deadline"])
                deadline = (
                    deadline
                    if deadline.tzinfo
                    else deadline.replace(tzinfo=dt.timezone.utc)
                )
                if _now(args.entorno) <= deadline:
                    raise RelevoError("ACK aun dentro del plazo")
                actor = _journal_identities(journal)[4:]
                routes, _ = _prepared(args, identities)
                rc, out, err = _run(
                    args,
                    _rotator_args(
                        args,
                        identities[:4] + actor,
                        actor,
                        "rollback",
                        args.flight_dir
                        / "diseno"
                        / _actor_copy_name(actor[0])
                        / "relevo_copias",
                        routes,
                    ),
                )
                if rc != 0:
                    _show_failure(rc, out, err)
                if _journal(args.flight_dir).get("state") != "RB_DONE":
                    raise RelevoError(f"rollback rc {rc} sin RB_DONE")
                _record_best_effort(args, "volver", 0, "hecho", identities)
                print("volver hecho")
        return 0
    except Exception as exc:
        cause = str(exc) or type(exc).__name__
        print(cause)
        try:
            _record(
                args,
                f"{args.paso}{(' ' + args.subpaso) if args.subpaso else ''}",
                2,
                cause,
                identities,
            )
        except Exception as receipt_error:
            print(f"AVISO: no se pudo escribir el recibo de error: {receipt_error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
