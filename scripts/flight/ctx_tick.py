"""Ejecuta una medicion viva de contexto para una sesion.

Before: se reciben roster, registro, directorios de proyecto y marcadores del vuelo.
During: valida umbrales, delega la lectura a ctx_acumulado y controla la escalada.
After: imprime exactamente una linea CTX_LECTURA y persiste solo su estado atomico.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HITO = 500_000
RETRY_DELAY_S = 5.0
CACHE_TTL_S = 30 * 60
IO_ATTEMPTS = 10
IO_DELAY_S = 0.1
_sleep = time.sleep


def _load_sibling(name: str) -> Any:
    """Before: `name` identifica un modulo de scripts/flight.

    During: carga el modulo desde la carpeta del script, sin depender del cwd.
    After: devuelve el modulo cargado o propaga un error de importacion.
    """
    path = Path(__file__).resolve().with_name(name)
    spec = importlib.util.spec_from_file_location(f"ctx_tick_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Se carga una vez al importar y aporta el cerrojo.
_registry_ops = _load_sibling("registry_ops.py")


def _read_json(path: Path) -> tuple[Any, str]:
    """Before: `path` existe y contiene JSON.

    During: lee el contenido y conserva una huella exacta para revalidacion.
    After: devuelve objeto JSON y contenido original.
    """
    content = path.read_text(encoding="utf-8")
    return json.loads(content), content


def _threshold(roster: Any) -> tuple[int | None, str | None]:
    """Before: `roster` es el JSON del roster.

    During: valida que ctx_umbrales solo declare prepare_at dentro del rango.
    After: devuelve el umbral o un motivo de configuracion nombrado.
    """
    if "ctx_umbrales" not in roster:
        return None, None
    value = roster["ctx_umbrales"]
    if (
        not isinstance(value, dict)
        or set(value) != {"prepare_at"}
        or isinstance(value.get("prepare_at"), bool)
        or not isinstance(value.get("prepare_at"), int)
        or not 0 < value["prepare_at"] < HITO
    ):
        return None, "configuracion_ctx_umbrales_invalida"
    return value["prepare_at"], None


def _bound_projects(  # noqa: C901
    registry: Any,
    code: str,
    declared: list[Path],
    now: datetime | None = None,
    window_minutes: int = 30,
    markers: list[str] | None = None,
) -> list[Path]:
    """Before: `registry` contiene opcionalmente enlaces de sesion.

    During: aplica project-dir explicitos del binding cuando existe.
    After: devuelve la identidad de proyecto que se medira.
    """
    binding = registry.get("ctx_binding", {}) if isinstance(registry, dict) else {}
    if isinstance(binding, dict) and code in binding:
        selected = binding[code]
        if isinstance(selected, dict):
            transcript = selected.get("transcript_path")
            timestamp = selected.get("ts")
            valid = (
                isinstance(transcript, (str, Path))
                and selected.get("session_id") == code
                and isinstance(selected.get("hilo"), str)
                and isinstance(timestamp, str)
            )
            try:
                moment = datetime.fromisoformat(timestamp) if valid else None
                valid = valid and moment is not None and Path(transcript).is_file()
                if valid and now is not None:
                    valid = (
                        Path(transcript).stat().st_mtime
                        >= now.timestamp() - window_minutes * 60
                    )
            except (OSError, TypeError, ValueError):
                valid = False
            if valid:
                # The validated transcript is authoritative; do not rediscover a
                # newer sibling merely because it shares the marker.
                return [Path(transcript).parent]
            selected = None
        if isinstance(selected, (str, Path)):
            selected = [selected]
        if isinstance(selected, list) and all(
            isinstance(item, (str, Path)) for item in selected
        ):
            declared = [Path(item) for item in selected]
    candidates = [path for path in declared if path.is_dir()]
    if markers:
        for marker in reversed(markers):
            matching = []
            for path in candidates:
                for transcript in path.glob("*.jsonl"):
                    try:
                        if marker in transcript.read_text(encoding="utf-8"):
                            matching.append(path)
                            break
                    except (OSError, UnicodeDecodeError):
                        continue
            if matching:
                candidates = matching
                break
    return (
        sorted(
            candidates,
            key=lambda path: max(
                (item.stat().st_mtime for item in path.glob("*.jsonl")), default=0
            ),
            reverse=True,
        )[:1]
        or declared
    )


def _co_is_active(roster: Any, session_code: str) -> bool:
    """Before: roster is decoded and session_code identifies the caller.

    During: compares the caller with the active coordinator when the roster exposes it.
    After: returns a pure decision without touching transcripts.
    """
    active_roles = roster.get("active_roles") if isinstance(roster, dict) else None
    if not isinstance(active_roles, dict) or "orquestador" not in active_roles:
        return True
    active = active_roles["orquestador"]
    return (
        isinstance(active, dict)
        and active.get("session_code", active.get("code")) == session_code
    )


def _binding_is_valid(
    registry: Any, code: str, now: datetime, window_minutes: int
) -> bool:
    """Before: registry is decoded and now is the tick clock.

    During: verifies every identity field and transcript freshness in ctx_binding.
    After: returns whether the binding can be trusted without marker discovery.
    """
    bindings = registry.get("ctx_binding") if isinstance(registry, dict) else None
    selected = bindings.get(code) if isinstance(bindings, dict) else None
    if not isinstance(selected, dict):
        return False
    transcript = selected.get("transcript_path")
    timestamp = selected.get("ts")
    if not (
        isinstance(transcript, (str, Path))
        and selected.get("session_id") == code
        and isinstance(selected.get("hilo"), str)
        and isinstance(timestamp, str)
    ):
        return False
    try:
        datetime.fromisoformat(timestamp)
        return Path(transcript).is_file() and Path(transcript).stat().st_mtime >= (
            now.timestamp() - window_minutes * 60
        )
    except (OSError, TypeError, ValueError):
        return False


def _binding_failure_reason(registry: Any, code: str) -> str:
    """Distingue binding ausente de binding presente pero caducado/incorrecto."""
    bindings = registry.get("ctx_binding") if isinstance(registry, dict) else None
    selected = bindings.get(code) if isinstance(bindings, dict) else None
    return "binding_obsoleto" if selected is not None else "sin_binding"


def _state_path(args: argparse.Namespace) -> Path:
    """Before: args contiene ops-dir y un state-file opcional.

    During: comprueba que el fichero de estado queda bajo ops-dir.
    After: devuelve la ruta aceptable o lanza ValueError nombrado.
    """
    ops = args.ops_dir.resolve()
    target = (args.state_file or (ops / "ctx_tick_state.json")).resolve()
    if target != ops and ops not in target.parents:
        raise ValueError("state_file_fuera_de_ops_dir")
    return target


def _now_bucket(value: str | None) -> str:
    """Before: `value` es un ISO timestamp opcional.

    During: obtiene la hora actual o analiza el reloj inyectado y redondea a diez minutos.
    After: devuelve el cubo estable usado por la escalada.
    """
    moment = datetime.fromisoformat(value) if value else datetime.now()
    return moment.replace(
        minute=moment.minute // 10 * 10, second=0, microsecond=0
    ).isoformat()


def _retry_permission(operation: Callable[[], Any]) -> Any:
    """Before: ``operation`` lee o sustituye el estado y no recibe argumentos.

    During: reintenta solo ``PermissionError``: otro proceso tiene abierto el fichero.
    After: devuelve su resultado o propaga el ultimo error.
    """
    for attempt in range(IO_ATTEMPTS):
        try:
            return operation()
        except PermissionError:  # noqa: PERF203 - el contrato cuenta intentos
            if attempt + 1 == IO_ATTEMPTS:
                raise
            time.sleep(IO_DELAY_S)


def _atomic_state(path: Path, data: dict[str, Any]) -> None:
    """Before: `path` está bajo ops-dir y `data` es JSON serializable.

    During: con el cerrojo del estado tomado, escribe un temporal y lo reemplaza.
    After: el estado queda durable; si falla, queda el anterior.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    _retry_permission(lambda: os.replace(temporary, path))


def _read_state(path: Path) -> dict[str, Any]:
    """Before: quien llama tiene el cerrojo del estado.

    During: distingue un fichero que no existe o no es valido de uno que no se deja leer.
    After: devuelve el estado, uno vacio en los dos primeros casos, o propaga el error.
    """
    try:
        data = json.loads(_retry_permission(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {"sessions": {}}
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print("ERROR: estado invalido: se empieza uno vacio", file=sys.stderr)
        return {"sessions": {}}
    return data


def _update_state(path: Path, mutate: Callable[[dict[str, Any]], None]) -> bool:
    """Before: ``mutate`` cambia solo lo de su sesion en el estado recibido.

    During: lee, cambia y escribe con el cerrojo tomado, sin avisos dentro.
    After: True si quedo guardado; si no, False, el estado anterior intacto y el motivo
        en stderr.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _registry_ops._RegistryLock(path.with_name(f"{path.name}.lock")):
            data = _read_state(path)
            mutate(data)
            _atomic_state(path, data)
    except (OSError, _registry_ops.RegistryError) as exc:
        print(f"ERROR: estado no guardado: {exc}", file=sys.stderr)
        return False
    return True


def _alert(
    args: argparse.Namespace,
    key: str,
    message: str,
    level: str = "URGENTE",
) -> int:
    """Before: `args.ops_dir` es el directorio de operaciones.

    During: emite un evento mediante comms_alert.event con el nivel solicitado.
    After: devuelve literalmente el rc del aviso o 2 si no pudo cargarse.
    """
    try:
        module = _load_sibling("comms_alert.py")
        module.configure(str(args.ops_dir))
        return int(module.event(key, level, args.session_code, message, False, False))
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as exc:
        print(f"ERROR: aviso no entregado: {exc}", file=sys.stderr)
        return 2


def _notify_user(args: argparse.Namespace, message: str) -> None:
    """Before: la entrega de comms_alert ha fallado.

    During: intenta mostrar la notificacion local sin bloquear el tick.
    After: no cambia el rc ni escribe artefactos del tick.
    """
    script = Path(__file__).resolve().with_name("notify_user.ps1")
    with contextlib.suppress(OSError):
        subprocess.run(  # noqa: S603
            [
                r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(script),
                "-Title",
                "CTX",
                "-Message",
                message,
            ],
            check=False,
            capture_output=True,
            text=True,
        )


def _parse_measurement(output: str) -> tuple[int, int, int]:
    """Before: `output` es la salida tradicional de ctx_acumulado.

    During: extrae acumulado y compactaciones de la linea ACUMULADO.
    After: devuelve ambos enteros, o ceros si la lectura no produjo tabla.
    """
    import re

    match = re.search(r"tramo=(\d+).*?acumulado=(\d+).*?compactaciones=(\d+)", output)
    return (
        (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if match
        else (0, 0, 0)
    )


def _has_live_transcript(
    ctx: Any,
    project_dirs: list[Path],
    markers: list[str],
    now: datetime,
    window_minutes: int,
) -> bool:
    """Before: `project_dirs` y `markers` son la identidad ya resuelta.

    During: vuelve a descubrir transcripts, aplica marcador exacto y compara mtime con
        la ventana temporal del mismo reloj del tick.
    After: devuelve si al menos un transcript coincidente sigue vivo.
    """
    cutoff = now.timestamp() - window_minutes * 60
    for path in ctx._transcript_paths(project_dirs):
        try:
            records = ctx._json_records(path)
            first_user = ctx._first_user_text(records)
            matches = any(
                re.search(re.escape(marker) + r"(?![\w])", first_user) is not None
                for marker in markers
            )
            if matches and path.stat().st_mtime >= cutoff:
                return True
        except (OSError, UnicodeDecodeError, ValueError):  # noqa: PERF203
            continue
    return False


def _default_store_path() -> Path:
    """Devuelve la ruta T3 por defecto sin escribir ni crear directorios."""
    configured = os.environ.get("T3_STATE_DB")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".t3" / "userdata" / "statev2.sqlite"
    )


def _default_claude_home() -> Path:
    """Devuelve el home Claude suministrado por entorno o el home del usuario."""
    configured = os.environ.get("CLAUDE_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def _thread_id_from_sources(
    args: argparse.Namespace, roster: Any, registry: Any
) -> str | None:
    """Resuelve un thread id explícito o una forma declarada en roster/registro."""
    if isinstance(args.thread_id, str) and args.thread_id:
        return args.thread_id
    for source in (registry, roster):
        if not isinstance(source, dict):
            continue
        for key in ("thread_ids", "t3_thread_ids"):
            values = source.get(key)
            if isinstance(values, dict) and isinstance(
                values.get(args.session_code), str
            ):
                return values[args.session_code]
        binding = source.get("ctx_binding")
        selected = binding.get(args.session_code) if isinstance(binding, dict) else None
        if isinstance(selected, dict):
            for key in ("thread_id", "t3_thread_id"):
                if isinstance(selected.get(key), str):
                    return selected[key]
    return None


def _resolve_identity(
    thread_id: str | None, store_path: Path, claude_home: Path
) -> dict[str, Any] | None:
    """Carga ctx_identity y convierte cualquier fallo de infraestructura en ``None``."""
    if not thread_id:
        return None
    try:
        module = _load_sibling("ctx_identity.py")
        result = module.resolve(thread_id, store_path, claude_home)
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def _parse_timestamp(value: object) -> datetime | None:
    """Analiza timestamps ISO con ``Z`` y devuelve ``None`` para valores ilegibles."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def _age_seconds(moment: datetime | None, now: datetime) -> int | None:
    """Calcula una edad no negativa usando el reloj del tick."""
    if moment is None:
        return None
    return max(0, int((now - moment).total_seconds()))


def _last_usage_age(ctx: Any, transcript: Path, now: datetime) -> int | None:
    """Obtiene la edad del último uso assistant sin imprimir registros privados."""
    try:
        records = ctx._json_records(transcript)
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        records = []
    latest: datetime | None = None
    for record in records:
        if ctx._assistant_usage(record) is None:
            continue
        candidate = _parse_timestamp(
            record.get("timestamp") or record.get("created_at")
        )
        if candidate is not None and (latest is None or candidate > latest):
            latest = candidate
    if latest is None:
        try:
            latest = datetime.fromtimestamp(transcript.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return None
    return _age_seconds(latest, now)


def _identity_cache_entry(
    state_path: Path, session_code: str, now: datetime
) -> dict[str, Any] | None:
    """Lee una entrada de cache vigente desde ``ctx_tick_state.json``."""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    cache = data.get("identity_cache") if isinstance(data, dict) else None
    entry = cache.get(session_code) if isinstance(cache, dict) else None
    if not isinstance(entry, dict):
        return None
    verified = _parse_timestamp(entry.get("verified_at"))
    if verified is None or _age_seconds(verified, now) > CACHE_TTL_S:
        return None
    transcript = entry.get("transcript_path")
    native_id = entry.get("native_id")
    if not isinstance(transcript, str) or not isinstance(native_id, str):
        return None
    path = Path(transcript)
    if not path.is_file():
        return None
    return entry


def _persist_identity_cache(
    state_path: Path, session_code: str, identity: dict[str, Any], now: datetime
) -> None:
    """Before: identity contiene la identidad resuelta de la sesion.

    During: persiste la identidad bajo el cerrojo del estado.
    After: si no se puede guardar, lo dice en stderr y no lanza.
    """

    def mutate(data: dict[str, Any]) -> None:
        """Before: data es el estado leido bajo el cerrojo.
        During: actualiza la cache de identidad de la sesion.
        After: data conserva las demas sesiones y caches.
        """
        data.setdefault("identity_cache", {})[session_code] = {
            "native_id": identity.get("native_id"),
            "transcript_path": identity.get("transcript_path"),
            "project_dir": identity.get("project_dir"),
            "verified_at": now.isoformat(),
        }

    _update_state(state_path, mutate)


def _line(
    code: str,
    state: str,
    segment: int,
    accumulated: int,
    compactations: int,
    reason: str,
    alert: str,
    source: str = "marker",
    native_id: str = "",
    age_verification: str = "desconocida",
    age_last_usage: str = "desconocida",
) -> str:
    """Before: todos los campos son valores ya normalizados.

    During: compone el formato estable de una medicion.
    After: devuelve una linea sin espacios dentro del motivo.
    """
    return (
        f"CTX_LECTURA code={code} estado={state} tramo={segment} "
        f"acumulado={accumulated} compactaciones={compactations} motivo={reason} "
        f"aviso={alert} fuente={source} native_id={native_id} "
        f"edad_verificacion={age_verification} edad_ultimo_usage={age_last_usage}"
    )


def _parser() -> argparse.ArgumentParser:
    """Before: no se requiere estado externo.

    During: declara exclusivamente la CLI del contrato del tick.
    After: devuelve el parser argparse del script.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-dir", type=Path, action="append", default=[])
    parser.add_argument("--session-code", required=True)
    parser.add_argument(
        "--role", choices=("coordinadora", "supervisora"), required=True
    )
    parser.add_argument("--roster-path", type=Path, required=True)
    parser.add_argument("--session-registry", type=Path, required=True)
    parser.add_argument("--ops-dir", type=Path, required=True)
    parser.add_argument("--window-minutes", type=int, default=30)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--now", default=None)
    parser.add_argument("--marker", action="append", default=[])
    parser.add_argument("--thread-id", default=None)
    parser.add_argument("--store-path", type=Path, default=None)
    parser.add_argument("--claude-home", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: argv identifica una sesion y sus fuentes de configuracion.

    During: mide, revalida versiones, entrega avisos y actualiza la escalada.
    After: imprime una unica linea CTX_LECTURA y devuelve 0 en ticks procesados.
    """
    args = _parser().parse_args(argv)
    try:
        state_path = _state_path(args)
        roster, roster_snapshot = _read_json(args.roster_path)
        registry, registry_snapshot = _read_json(args.session_registry)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        print(
            _line(
                args.session_code,
                "FALLO",
                0,
                0,
                0,
                "configuracion_ilegible",
                "no_aplica",
            )
        )
        print(f"ERROR: configuracion ilegible: {exc}", file=sys.stderr)
        return 1
    prepare_at, threshold_error = _threshold(roster)
    if threshold_error:
        print(_line(args.session_code, "FALLO", 0, 0, 0, threshold_error, "no_aplica"))
        return 1
    if not _co_is_active(roster, args.session_code) and args.role == "coordinadora":
        print(
            _line(
                args.session_code,
                "NO_MEDIDO",
                0,
                0,
                0,
                "coordinadora_no_activa",
                "no_aplica",
            )
        )
        return 0
    try:
        now = (
            datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
        ).astimezone(timezone.utc)
    except ValueError:
        print(_line(args.session_code, "FALLO", 0, 0, 0, "reloj_invalido", "no_aplica"))
        return 1
    thread_id = _thread_id_from_sources(args, roster, registry)
    store_path = args.store_path or _default_store_path()
    claude_home = args.claude_home or _default_claude_home()
    identity_result = _resolve_identity(thread_id, store_path, claude_home)
    identity_source = "marker"
    identity_reason = None
    native_id = ""
    transcript_path: Path | None = None
    project_dirs: list[Path]
    if identity_result and identity_result.get("motivo") is None:
        identity_source = "identidad"
        native_id = str(identity_result.get("native_id") or "")
        transcript_value = identity_result.get("transcript_path")
        transcript_path = Path(transcript_value)
        project_dirs = [transcript_path.parent]
        identity_for_cache = identity_result
    else:
        identity_for_cache = None
        if identity_result:
            identity_reason = identity_result.get("motivo")
            native_id = str(identity_result.get("native_id") or "")
        cached = _identity_cache_entry(state_path, args.session_code, now)
        if cached is not None and (
            not native_id or native_id == cached.get("native_id")
        ):
            identity_source = "cache"
            native_id = str(cached["native_id"])
            transcript_path = Path(cached["transcript_path"])
            project_dirs = [transcript_path.parent]
            identity_for_cache = {
                "native_id": native_id,
                "transcript_path": str(transcript_path),
                "project_dir": str(transcript_path.parent),
            }
        else:
            project_dirs = _bound_projects(
                registry,
                args.session_code,
                args.project_dir,
                now,
                args.window_minutes,
                [marker for marker in args.marker if marker],
            )
    binding_obsolete = identity_source == "marker" and not _binding_is_valid(
        registry, args.session_code, now, args.window_minutes
    )
    if not project_dirs:
        print(
            _line(
                args.session_code,
                "NO_MEDIDO",
                0,
                0,
                0,
                identity_reason or "identidad_sin_project_dir",
                "no_aplica",
                identity_source,
                native_id,
            )
        )
        return 0
    ctx = _load_sibling("ctx_acumulado.py")
    call = []
    if identity_source in {"identidad", "cache"} and transcript_path is not None:
        call.extend(("--transcript", str(transcript_path)))
    else:
        for project in project_dirs:
            call.extend(("--project-dir", str(project)))
        for marker in args.marker:
            if marker:
                call.extend(("--marker", marker))
    call.extend(("--require-single", "--marker-exact"))
    if prepare_at is not None:
        call.extend(("--prepare-at", str(prepare_at)))
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = int(ctx.main(call))
    if rc in {2, 5, 7}:
        _sleep(RETRY_DELAY_S)
        retry_stdout = io.StringIO()
        retry_stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(retry_stdout),
            contextlib.redirect_stderr(retry_stderr),
        ):
            retry_rc = int(ctx.main(call))
        if retry_rc != rc or retry_stdout.getvalue():
            stdout = retry_stdout
            stderr = retry_stderr
            rc = retry_rc
    segment, accumulated, compactations = _parse_measurement(stdout.getvalue())
    states = {
        0: ("OK", "lectura_valida"),
        3: ("PREPARA", "umbral_prepare"),
        4: ("HITO", "umbral_hito"),
        2: ("NO_MEDIDO", "sin_transcript"),
        5: ("NO_MEDIDO", "sin_asistente_aun"),
        7: ("NO_MEDIDO", "lectura_ambigua"),
        6: ("FALLO", "transcript_ilegible"),
    }
    state, reason = states.get(rc, ("FALLO", "lectura_desconocida"))
    if "quota" in stderr.getvalue().lower() or "cuota" in stderr.getvalue().lower():
        state, reason = "BLOQUEADA_POR_CUOTA", "cuota"
    try:
        _roster_after, roster_after = _read_json(args.roster_path)
        _registry_after, registry_after = _read_json(args.session_registry)
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        roster_after, registry_after = "", ""
    relevo = roster_after != roster_snapshot or registry_after != registry_snapshot
    if relevo:
        state, reason, segment, accumulated, compactations = (
            "NO_MEDIDO",
            "relevo_en_curso",
            0,
            0,
            0,
        )
    age_verification: int | None = None
    age_last_usage = (
        _last_usage_age(ctx, transcript_path, now) if transcript_path else None
    )
    if identity_source == "cache":
        try:
            cached_data = _identity_cache_entry(state_path, args.session_code, now)
            age_verification = _age_seconds(
                _parse_timestamp(cached_data.get("verified_at"))
                if cached_data
                else None,
                now,
            )
        except AttributeError:
            age_verification = None
    elif identity_source == "identidad":
        age_verification = 0
    marker_discrepancy = False
    markers = [marker for marker in args.marker if marker]
    if identity_source == "identidad" and markers and transcript_path is not None:
        try:
            transcript_text = transcript_path.read_text(encoding="utf-8")
            marker_discrepancy = not any(
                marker in transcript_text for marker in markers
            )
        except (OSError, UnicodeDecodeError):
            marker_discrepancy = True
    if (
        identity_source == "marker"
        and state in {"OK", "PREPARA", "HITO"}
        and not _has_live_transcript(
            ctx, project_dirs, markers, now, args.window_minutes
        )
    ):
        state, reason, segment, accumulated, compactations = (
            "NO_MEDIDO",
            "transcript_no_vivo_no_coincide_sesion_activa",
            0,
            0,
            0,
        )
    if (
        state == "NO_MEDIDO"
        and reason == "sin_transcript"
        and binding_obsolete
        and not relevo
    ):
        reason = _binding_failure_reason(registry, args.session_code)
    if (
        identity_source == "identidad"
        and state in {"OK", "PREPARA", "HITO"}
        and age_last_usage is not None
        and age_last_usage > args.window_minutes * 60
    ):
        reason = "identidad_obsoleta"
    elif marker_discrepancy and state in {"OK", "PREPARA", "HITO"}:
        reason = "marker_discrepa"
    alert_status = "no_aplica"
    if state in {"OK", "PREPARA", "HITO"}:
        alert_rc = _alert(
            args,
            f"ctx_tick:{args.session_code}",
            f"CTX {state} {args.session_code}",
            "URGENTE" if state == "HITO" else "AVISO",
        )
        alert_status = {0: "ok", 10: "limitado", 2: "fallido"}.get(alert_rc, "fallido")
        if alert_rc == 2:
            # El limite medido vale aunque el aviso no salga: sin el no hay relevo.
            if (state, reason, identity_source) != ("HITO", "umbral_hito", "identidad"):
                state, reason = "FALLO", "entrega_aviso_fallida"
            _notify_user(args, "No se pudo entregar el aviso de contexto")
    if state in {"OK", "PREPARA", "HITO"} and identity_source == "marker":
        state, reason = "DEGRADADO", "marker_degradado"
    elif (
        state in {"OK", "PREPARA", "HITO"}
        and identity_source == "identidad"
        and reason == "identidad_obsoleta"
    ):
        state = "DEGRADADO"
    elif state in {"OK", "PREPARA", "HITO"} and identity_source == "cache":
        state, reason = "DEGRADADO", "cache_degradada"
    consult = False

    def forget(data: dict[str, Any]) -> None:
        """Before: data es el estado leido bajo el cerrojo.
        During: elimina solo la sesion que esta en relevo o estable.
        After: las demas sesiones permanecen intactas.
        """
        data.setdefault("sessions", {}).pop(args.session_code, None)

    def record_unmeasured(data: dict[str, Any]) -> None:
        """Before: data contiene el estado persistido de las sesiones.
        During: solo marca la consulta; el aviso sale despues de soltar el cerrojo.
        After: guarda la medicion y deja consult a True cuando corresponde.
        """
        nonlocal consult
        sessions = data.setdefault("sessions", {})
        key = args.session_code
        entry = sessions.get(key, {})
        entry.setdefault("session_id", args.session_code)
        entry.setdefault("pico", 0)
        entry["pico"] = max(entry["pico"], segment)
        entry.setdefault("compactaciones_vistas", compactations)
        entry.setdefault("entrega_confirmada", False)
        bucket = _now_bucket(args.now)
        if entry.get("bucket") != bucket:
            entry["count"] = int(entry.get("count", 0)) + 1
            entry["bucket"] = bucket
        if entry["count"] >= 3:
            consult = True
            entry["count"] = 0
        previous_limit = entry.get("limite_persistido", {})
        generation = (
            previous_limit.get("generacion", bucket)
            if isinstance(previous_limit, dict)
            else bucket
        )
        entry["limite_persistido"] = {
            "generacion": generation,
            "ts": now.isoformat(),
            "motivo": reason,
        }
        sessions[key] = entry

    def record_limit(data: dict[str, Any]) -> None:
        """Before: data contiene el estado persistido de las sesiones.
        During: registra el limite de la sesion medida.
        After: conserva las sesiones ajenas y actualiza la propia.
        """
        sessions = data.setdefault("sessions", {})
        entry = sessions.get(args.session_code, {})
        entry.update(
            {
                "session_id": args.session_code,
                "pico": max(int(entry.get("pico", 0)), segment),
                "compactaciones_vistas": compactations,
                "limite_persistido": {
                    "generacion": (
                        entry.get("limite_persistido", {}).get(
                            "generacion", _now_bucket(args.now)
                        )
                        if isinstance(entry.get("limite_persistido", {}), dict)
                        else _now_bucket(args.now)
                    ),
                    "ts": now.isoformat(),
                    "motivo": reason,
                },
                "entrega_confirmada": alert_status in {"ok", "limitado"},
            }
        )
        sessions[args.session_code] = entry

    if relevo or state in {"OK", "PREPARA"}:
        _update_state(state_path, forget)
    elif state in {"NO_MEDIDO", "DEGRADADO"}:
        _update_state(state_path, record_unmeasured)
    elif state == "HITO":
        _update_state(state_path, record_limit)
    if consult:
        _alert(
            args,
            f"ctx_tick_consulta:{args.session_code}",
            f"CONSULTA URGENTE {args.session_code}",
        )
    if identity_source == "identidad" and identity_for_cache is not None:
        _persist_identity_cache(state_path, args.session_code, identity_for_cache, now)
    print(
        _line(
            args.session_code,
            state,
            segment,
            accumulated,
            compactations,
            reason,
            alert_status,
            identity_source,
            native_id,
            str(age_verification) if age_verification is not None else "desconocida",
            str(age_last_usage) if age_last_usage is not None else "desconocida",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
