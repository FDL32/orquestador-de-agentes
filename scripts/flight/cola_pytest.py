#!/usr/bin/env python3
"""Cola secuencial de tandas y puertas de integracion.

Uso: ``cola_pytest.py apuntar ...`` (rc 0/2), ``paso ...`` (rc 0/1/2/75),
``correr ...`` (rc 0/2/3), ``prever ...`` (rc 0/1/2), ``retirar ...`` (rc 0/2),
``pausar ...`` y ``reanudar ...`` (rc 0), o ``estado ...`` (rc 0). Cada orden
escribe una causa ASCII cuando rechaza una operacion; no se integra ante duda.

Before: el llamador proporciona un vuelo, un motor y, para cada operacion, las
    rutas declaradas por la ficha del vuelo.
During: la cola serializa sus datos, ejecuta solamente los procesos permitidos
    y ata cada llamada a la puerta a un pase vigente.
After: devuelve un codigo de contrato y deja entradas, eventos y salidas
    suficientes para reconciliar una interrupcion sin relanzar nada.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))


PASE_ENV = "COLA_PYTEST_PASE"
ENTRY_FIELDS = ("estado", "ticket", "commit")
LIVE_STATES = {"apuntada", "en_tanda", "en_puerta", "espera_puerta"}
FINAL_STATES = {
    "integrada",
    "integrada_sin_recibo",
    "verde_sin_puerta",
    "roja_tanda",
    "roja_puerta",
    "sin_turno",
    "no_verificable",
    "interrumpida",
    "retirada",
}
TICKET_RE = re.compile(r"^[A-Z]+-\d{4}-\d{3}[a-z]*$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
STEP_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _local_now() -> datetime:
    """Before: no se recibe reloj. During: consulta la hora local con zona.
    After: devuelve un datetime aware.
    """
    return datetime.now().astimezone()


def _sleep(seconds: float) -> None:
    """Before: seconds es un intervalo no negativo. During: duerme el proceso.
    After: el proceso continua despues del intervalo.
    """
    time.sleep(seconds)


def _execute(
    argv: list[str], cwd: Path, env: dict[str, str], salida: Path, errores: Path | None
) -> int:
    """Before: argv y cwd describen el proceso hijo. During: lo ejecuta sin shell.
    After: devuelve su rc, o 127 si no pudo arrancar.
    """
    salida.parent.mkdir(parents=True, exist_ok=True)
    errores_path = errores or salida
    if errores_path != salida:
        errores_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with salida.open("w", encoding="utf-8", newline="") as out:
            if errores is None:
                result = subprocess.run(  # noqa: S603
                    argv,
                    cwd=str(cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            else:
                with errores.open("w", encoding="utf-8", newline="") as err:
                    result = subprocess.run(  # noqa: S603
                        argv,
                        cwd=str(cwd),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=err,
                        check=False,
                    )
    except OSError:
        return 127
    return result.returncode


@dataclasses.dataclass(frozen=True)
class Entorno:
    """Dependencias de tiempo y procesos para una corrida determinista.

    Before: las tres funciones cumplen las firmas del encargo.
    During: el programa las usa para toda espera, hora y proceso hijo.
    After: una prueba puede sustituirlas sin cambiar la politica de la cola.
    """

    ahora: Callable[[], datetime] = _local_now
    dormir: Callable[[float], None] = _sleep
    ejecuta: Callable[[list[str], Path, dict[str, str], Path, Path | None], int] = (
        _execute
    )


class ColaOcupadaError(RuntimeError):
    """Before: otro proceso sostiene el cerrojo de la cola.
    During: se propaga al llamador de correr o al verificador de pase.
    After: no se escribe ningun dato de cola.
    """


class ColaNoVerificableError(RuntimeError):
    """Before: la carpeta comun de Git no puede resolverse.
    During: impide crear o inspeccionar el cerrojo compartido.
    After: el llamador convierte la causa en rc 2.
    """


class RechazoError(RuntimeError):
    """Before: una orden no cumple una precondicion explicable.
    During: conserva la orden y su causa sin escribir estado operativo.
    After: main la convierte en una linea ASCII y rc 2.
    """

    def __init__(self, orden: str, causa: str):
        super().__init__(causa)
        self.orden = orden
        self.causa = causa


def _runner_paths(motor_root: Path):
    """Before: motor_root es un checkout Git. During: importa el resolver comun.
    After: devuelve las rutas de coordinacion del runner.
    """
    from scripts.run_pytest_safe import resolve_coordination_paths

    paths = resolve_coordination_paths(motor_root)
    fallback = (Path(motor_root).resolve() / "agent-runtime").resolve()
    if paths.cross_worktree_lock.parent.resolve() == fallback:
        raise ColaNoVerificableError("carpeta comun de Git no resuelta")
    return paths


class CerrojoCola:
    """Cerrojo compartido por un corredor y todas sus puertas.

    Before: motor_root pertenece a un repositorio con git-common-dir resoluble.
    During: bloquea solo el byte cero y guarda el pase JSON desde el byte uno.
    After: borra el pase, libera el byte y cierra el descriptor.
    """

    def __init__(self, motor_root: Path):
        self.motor_root = Path(motor_root)
        self.handle = None
        self.held = False
        self.path: Path | None = None
        self._runner = None

    def __enter__(self) -> CerrojoCola:
        """Before: no hay descriptor abierto. During: adquiere el byte cero.
        After: devuelve este cerrojo o lanza ColaOcupadaError.
        """
        self._runner = _runner_paths(self.motor_root)
        self.path = self._runner.cross_worktree_lock.parent / "cola_pytest.lock"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch()
            self.handle = self.path.open("r+b", buffering=0)
        except OSError as exc:
            raise ColaNoVerificableError(str(exc)) from exc
        try:
            from scripts.flight.registry_ops import _lock_try

            for attempt in range(20):
                try:
                    _lock_try(self.handle)
                    self.held = True
                    break
                except OSError:
                    if attempt < 19:
                        time.sleep(0.05)
            else:
                raise ColaOcupadaError(str(self.path))
            self._write_payload({"pid": os.getpid(), "pase": None})
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def _write_payload(self, data: dict[str, Any]) -> None:
        """Before: el descriptor esta abierto. During: reemplaza datos desde byte uno.
        After: otros procesos pueden leer un JSON completo sin leer el byte bloqueado.
        """
        if self.handle is None:
            raise RuntimeError("cerrojo sin descriptor")
        payload = json.dumps(data, ensure_ascii=True, sort_keys=True).encode("utf-8")
        self.handle.seek(1)
        self.handle.truncate(1)
        self.handle.write(payload)
        self.handle.flush()

    def escribe_pase(self, token: str, entrada: str, ticket: str, commit: str) -> None:
        """Before: el cerrojo esta tomado. During: escribe un pase vigente.
        After: el pase vincula token, entrada, ticket y commit sin imprimirlos.
        """
        self._write_payload(
            {
                "pid": os.getpid(),
                "pase": token,
                "entrada": entrada,
                "ticket": ticket,
                "commit": commit,
            }
        )

    def borra_pase(self) -> None:
        """Before: puede haber un pase vigente. During: vuelve a pase null.
        After: la cola no autoriza ninguna entrada residual.
        """
        if self.handle is not None and self.held:
            self._write_payload({"pid": os.getpid(), "pase": None})

    def __exit__(self, exc_type, exc_value, traceback):
        """Before: el contexto puede sostener el byte cero. During: limpia y libera.
        After: el fichero queda disponible y el descriptor cerrado.
        """
        from scripts.flight.registry_ops import _lock_release

        try:
            if self.handle is not None and self.held:
                with contextlib.suppress(OSError):
                    self.borra_pase()
                with contextlib.suppress(OSError):
                    _lock_release(self.handle)
        finally:
            if self.handle is not None:
                with contextlib.suppress(OSError):
                    self.handle.close()
            self.handle = None
            self.held = False


def _read_lock_payload(path: Path) -> dict[str, Any] | None:
    """Before: path existe y puede ser un lock de cola. During: lee desde byte uno.
    After: devuelve un objeto JSON o None, nunca el byte bloqueado.
    """
    try:
        with path.open("rb", buffering=0) as handle:
            handle.seek(1)
            data = handle.read()
        value = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _probe_cola_lock(
    motor_root: Path,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Before: motor_root puede tener el cerrojo compartido de la cola.
    During: intenta tomar el byte cero y, si esta ocupado, lee el pase.
    After: devuelve (sostenido, pase, error) sin crear un lock ausente.
    """
    try:
        paths = _runner_paths(Path(motor_root))
    except (OSError, ColaNoVerificableError) as exc:
        return (
            False,
            None,
            f"NO VERIFICABLE cerrojo de la cola de pytest no comprobable: {exc}",
        )
    path = paths.cross_worktree_lock.parent / "cola_pytest.lock"
    if not path.exists():
        return False, None, None
    try:
        handle = path.open("r+b", buffering=0)
    except FileNotFoundError:
        return False, None, None
    except OSError as exc:
        return (
            False,
            None,
            f"NO VERIFICABLE cerrojo de la cola de pytest no comprobable: {exc}",
        )
    try:
        from scripts.flight.registry_ops import _lock_release, _lock_try

        for attempt in range(6):
            try:
                _lock_try(handle)
                _lock_release(handle)
                return False, None, None
            except OSError:  # noqa: PERF203
                if attempt < 5:
                    time.sleep(0.05)
        return True, _read_lock_payload(path), None
    finally:
        handle.close()


def rechazo_de_cola(
    motor_root: Path, ticket: str, commit: str, pase: str | None
) -> str | None:
    """Comprueba si una integracion externa invade una cola viva.

    Before: ticket y commit son los candidatos de la puerta.
    During: intenta el cerrojo brevemente y valida el pase solo si otro proceso lo sostiene.
    After: devuelve un motivo fail-closed o None cuando la integracion es segura.
    """
    held, payload, error = _probe_cola_lock(motor_root)
    if error is not None:
        return error
    if not held:
        return None
    if (
        pase
        and isinstance(payload, dict)
        and payload.get("pase") == pase
        and payload.get("ticket") == ticket
        and payload.get("commit") == commit
    ):
        return None
    return "NO VERIFICABLE cola de pytest viva: apunta la entrega o pausa la cola"


def cola_sostenida(motor_root: Path) -> bool:
    """Before: motor_root puede tener el cerrojo de la cola.
    During: intenta tomar y soltar el byte cero sin crear el fichero.
    After: devuelve True solo cuando otro proceso lo sostiene.
    """
    held, _payload, _error = _probe_cola_lock(motor_root)
    return held


def _queue_dir(flight_dir: Path) -> Path:
    """Before: flight_dir identifica un vuelo. During: compone su carpeta de datos.
    After: devuelve flight-dir/cola_pytest.
    """
    return Path(flight_dir) / "cola_pytest"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    """Before: path.parent existe y data es JSON. During: delega en el escritor atomico.
    After: path contiene el objeto completo.
    """
    from scripts.flight.launch_suite_detached import _write_json_atomic

    _write_json_atomic(path, data, 0.5)


def _read_json(path: Path) -> dict[str, Any] | None:
    """Before: path puede faltar o estar cortado. During: usa el lector tolerante canonico.
    After: devuelve un objeto o None.
    """
    from scripts.flight.launch_suite_detached import _read_json as reader

    return reader(path)


def _entry_paths(flight_dir: Path) -> list[Path]:
    """Before: flight_dir puede no tener cola. During: enumera solo JSON de entradas.
    After: devuelve rutas ordenadas por nombre.
    """
    directory = _queue_dir(flight_dir)
    if not directory.is_dir():
        return []
    return sorted(
        path for path in directory.glob("*.json") if path.name != "pausa.json"
    )


def _entry(path: Path) -> dict[str, Any] | None:
    """Before: path es una entrada potencial. During: valida todos los campos operativos.
    After: devuelve el dict valido o None sin tocar el fichero.
    """
    value = _read_json(path)
    if not isinstance(value, dict) or any(
        not value.get(field) for field in ENTRY_FIELDS
    ):
        return None
    if not isinstance(value.get("id"), str) or value["id"] != path.stem:
        return None
    if not isinstance(value.get("secuencia"), int) or isinstance(
        value["secuencia"], bool
    ):
        return None
    if not isinstance(value.get("arbol"), str) or not isinstance(
        value.get("guion"), str
    ):
        return None
    digest = value.get("guion_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    for field in ("minutos", "plazo_minutos"):
        if (
            not isinstance(value.get(field), int)
            or isinstance(value[field], bool)
            or value[field] <= 0
        ):
            return None
    steps = value.get("pasos_declarados")
    if not isinstance(steps, dict) or not steps:
        return None
    if any(
        not isinstance(name, str)
        or not STEP_RE.fullmatch(name)
        or color not in {"verde", "rojo"}
        for name, color in steps.items()
    ):
        return None
    return value


def _data_lock(flight_dir: Path):
    """Before: flight_dir identifica los datos. During: crea el cerrojo de datos.
    After: devuelve el context manager canonico.
    """
    from scripts.flight.registry_ops import _RegistryLock

    directory = _queue_dir(flight_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return _RegistryLock(directory / "cola.lock")


def _event_locked(flight_dir: Path, value: dict[str, Any]) -> None:
    """Before: el cerrojo de datos ya esta tomado. During: anade una linea JSON.
    After: eventos.jsonl conserva el cambio al final del fichero.
    """
    path = _queue_dir(flight_dir) / "eventos.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(value, ensure_ascii=True, sort_keys=True) + "\n")


def _pause_locked(flight_dir: Path, now: datetime, motivo: str) -> None:
    """Before: el cerrojo de datos esta tomado. During: crea la pausa si no existe.
    After: la primera causa queda conservada.
    """
    path = _queue_dir(flight_dir) / "pausa.json"
    if not path.exists():
        _atomic_write(path, {"motivo": motivo, "ts": now.isoformat()})
        _event_locked(
            flight_dir, {"ts": now.isoformat(), "evento": "pausa", "motivo": motivo}
        )


def _maybe_pause_locked(flight_dir: Path, data: dict[str, Any], now: datetime) -> None:
    """Before: data acaba de entrar en un estado final. During: aplica su politica de pausa.
    After: solo bloquea finales no verdes, no integrados y no retirados.
    """
    if data.get("bloquea_si_roja") and data.get("estado") not in {
        "integrada",
        "verde_sin_puerta",
        "retirada",
    }:
        _pause_locked(flight_dir, now, f"{data['id']}: {data.get('estado')}")


def _transition(
    flight_dir: Path,
    entry_id: str,
    expected: set[str] | tuple[str, ...] | None,
    new_state: str,
    detail: str,
    now: datetime,
    pausa: bool = False,
) -> bool:
    """Cambia un estado bajo el cerrojo y registra el evento atomico.

    Before: entry_id identifica una entrada JSON y new_state es un literal de contrato.
    During: relee, comprueba el estado esperado, escribe y registra en ese orden.
    After: devuelve True si cambio el estado y False si la entrada ya no coincide.
    """
    with _data_lock(flight_dir):
        path = _queue_dir(flight_dir) / f"{entry_id}.json"
        data = _entry(path)
        if data is None or (
            expected is not None and data.get("estado") not in expected
        ):
            return False
        data["estado"] = new_state
        data["detalle"] = detail
        _atomic_write(path, data)
        _event_locked(
            flight_dir,
            {
                "ts": now.isoformat(),
                "entrada": entry_id,
                "ticket": data["ticket"],
                "estado": new_state,
                "detalle": detail,
            },
        )
        if new_state in FINAL_STATES and pausa:
            _pause_locked(flight_dir, now, f"{data['id']}: {new_state}")
        elif new_state in FINAL_STATES and data.get("bloquea_si_roja"):
            _maybe_pause_locked(flight_dir, data, now)
        return True


def _git(root: Path, *args: str) -> tuple[int, str]:
    """Before: root es un checkout. During: ejecuta git sin shell.
    After: devuelve rc y stdout limpio, incluyendo errores como texto vacio.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return 127, str(exc)
    return result.returncode, result.stdout.rstrip("\r\n")


def _git_common(root: Path) -> Path | None:
    """Before: root puede ser un worktree. During: resuelve git-common-dir absoluto.
    After: devuelve la carpeta comun o None si Git no pudo leerla.
    """
    rc, value = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(value).resolve() if rc == 0 and value else None


def problema_del_arbol(arbol: Path, commit: str, motor_root: Path) -> str | None:
    """Comprueba existencia, pertenencia, HEAD y limpieza completa del arbol.

    Before: commit es el SHA que se apunto y motor_root es el motor de la cola.
    During: ejecuta las cuatro comprobaciones de Git sin restaurar nada.
    After: devuelve None si todo coincide o una frase que nombra el fallo.
    """
    if not Path(arbol).is_dir():
        return f"arbol ausente: {arbol}"
    common = _git_common(Path(arbol))
    motor_common = _git_common(Path(motor_root))
    if common is None or motor_common is None or common != motor_common:
        return f"arbol no pertenece al repositorio de M: {arbol}"
    rc, head = _git(Path(arbol), "rev-parse", "HEAD")
    if rc != 0 or head != commit:
        return (
            f"HEAD del arbol no es {commit[:12]}: {head[:12] if head else 'ilegible'}"
        )
    rc, dirty = _git(Path(arbol), "status", "--porcelain", "--untracked-files=all")
    if rc != 0:
        return f"estado del arbol ilegible (rc={rc})"
    if dirty:
        files = ", ".join(
            line[3:] if len(line) > 3 else line for line in dirty.splitlines()
        )
        return f"arbol sucio: {files}"
    return None


def _sha256(path: Path) -> str:
    """Before: path es el guion apuntado. During: lee bytes en bloques.
    After: devuelve la huella SHA-256 hexadecimal.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Before: extra contiene solo variables de proceso autorizadas.
    During: copia solo lo que un proceso de pruebas necesita (child_test_env): ni
        las claves de la maquina, ni el contexto de la cola, ni el del destino.
    After: devuelve una copia con extra aplicado.
    """
    from scripts.prefix_resolver import child_test_env

    env = child_test_env()
    env.pop("AGENT_PROJECT_ROOT", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _parse_steps(
    raw: str | None, solo: bool, sin_rojo: bool = False
) -> dict[str, str] | None:
    """Before: raw es la lista nombre=color. During: valida nombres, colores y cobertura.
    Falta un rojo salvo en una tanda sola o si quien apunta escribio por que no lo hay.
    After: devuelve el mapa declarado o None para un rechazo de apuntar.
    """
    if raw is None or not raw:
        return None
    result: dict[str, str] = {}
    for item in raw.split(","):
        name, sep, color = item.partition("=")
        if not sep or not STEP_RE.fullmatch(name) or color not in {"verde", "rojo"}:
            return None
        if name in result:
            return None
        result[name] = color
    if (
        not result
        or "verde" not in result.values()
        or (not solo and not sin_rojo and "rojo" not in result.values())
    ):
        return None
    return result


def _roster_ok(flight_dir: Path, autoriza: str, hilo: str) -> bool:
    """Before: autoriza e hilo son argumentos no vacios. During: valida el roster activo.
    After: True solo con rol, session_code y threadId coincidentes.
    """
    from scripts.flight.roster_role_key import resolve_orchestrator_role

    try:
        data = json.loads(
            (flight_dir / "flight_roster.json").read_text(encoding="utf-8")
        )
        roles = data["active_roles"]
        key = resolve_orchestrator_role(roles)
        active = roles[key] if key else None
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return False
    return (
        isinstance(active, dict)
        and active.get("session_code") == autoriza
        and active.get("threadId") == hilo
    )


def _next_sequence(paths: list[Path]) -> int:
    """Before: paths son nombres de entrada, incluso ilegibles. During: toma maximo numerico.
    After: devuelve maximo mas uno.
    """
    values = []
    for path in paths:
        match = re.match(r"^(\d{4})-", path.stem)
        if match:
            values.append(int(match.group(1)))
    return max(values, default=0) + 1


def _parse_until(raw: str, now: datetime) -> datetime | None:
    """Before: raw es HH:MM o ISO. During: interpreta zona local cuando falta.
    After: devuelve el proximo instante objetivo o None si es ilegible.
    """
    try:
        if re.fullmatch(r"\d{2}:\d{2}", raw):
            hour, minute = (int(value) for value in raw.split(":"))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return target
        value = datetime.fromisoformat(raw)
        return value if value.tzinfo else value.replace(tzinfo=now.tzinfo)
    except (TypeError, ValueError):
        return None


def _parser() -> argparse.ArgumentParser:
    """Before: no se recibe argv. During: construye todos los subcomandos sin abreviaturas.
    After: devuelve el parser principal.
    """
    parser = argparse.ArgumentParser(prog="cola_pytest", allow_abbrev=False)
    subs = parser.add_subparsers(
        dest="comando", required=True, parser_class=argparse.ArgumentParser
    )

    point = subs.add_parser("apuntar", allow_abbrev=False)
    point.add_argument("--flight-dir", required=True)
    point.add_argument("--motor-root", required=True)
    point.add_argument("--ticket", required=True)
    point.add_argument("--arbol", required=True)
    point.add_argument("--commit", required=True)
    point.add_argument("--modo", choices=("cherry-pick", "ff"))
    point.add_argument("--guion", required=True)
    point.add_argument("--minutos", type=int, required=True)
    point.add_argument("--plazo", type=int, required=True)
    point.add_argument("--autoriza", required=True)
    point.add_argument("--hilo", required=True)
    point.add_argument("--pasos")
    point.add_argument("--solo-tanda", action="store_true")
    point.add_argument("--bloquea-si-roja", action="store_true")
    point.add_argument("--tras", default="", metavar="ENTRADA")
    point.add_argument("--sin-rojo", metavar="MOTIVO")
    point.add_argument("--primera", metavar="MOTIVO")

    step = subs.add_parser("paso", allow_abbrev=False)
    step.add_argument(
        "--flight-dir", default=os.environ.get("COLA_PYTEST_FLIGHT_DIR", "")
    )
    step.add_argument("--entrada", required=True)
    step.add_argument("--nombre", required=True)
    step.add_argument("--soltar", action="store_true")
    step.add_argument("objetivos", nargs="*")

    run = subs.add_parser("correr", allow_abbrev=False)
    run.add_argument("--flight-dir", required=True)
    run.add_argument("--project-root", required=True)
    run.add_argument("--motor-root", required=True)
    run.add_argument("--hasta", required=True)
    run.add_argument("--bash", required=True)

    ask = subs.add_parser("prever", allow_abbrev=False)
    ask.add_argument("--motor-root", required=True)
    ask.add_argument("--commit", required=True)
    ask.add_argument("--modo", choices=("cherry-pick", "ff"), required=True)

    withdraw = subs.add_parser("retirar", allow_abbrev=False)
    withdraw.add_argument("--flight-dir", required=True)
    withdraw.add_argument("--entrada", required=True)

    pause = subs.add_parser("pausar", allow_abbrev=False)
    pause.add_argument("--flight-dir", required=True)
    pause.add_argument("--motivo", default="pausa solicitada")

    resume = subs.add_parser("reanudar", allow_abbrev=False)
    resume.add_argument("--flight-dir", required=True)

    status = subs.add_parser("estado", allow_abbrev=False)
    status.add_argument("--flight-dir", required=True)
    status.add_argument("--motor-root")
    status.add_argument("--json", action="store_true")
    return parser


def _motivo(value: str | None, option: str) -> str:
    """Before: value es el texto de una opcion con motivo, o None si no se dio.
    During: lo deja en una linea. After: devuelve el motivo, "" sin opcion, o rechaza.
    """
    if value is None:
        return ""
    text = " ".join(value.split())
    if not text:
        raise RechazoError("apuntar", f"{option} pide un motivo escrito")
    return text


def _validate_pointing(args: argparse.Namespace, solo: bool) -> dict[str, str]:
    """Before: args contiene los campos de apuntar.
    During: valida contrato de ticket, commit y pasos sin tocar el vuelo.
    After: devuelve los pasos validados o lanza RechazoError.
    """
    if args.modo is None and not solo:
        raise RechazoError("apuntar", "falta --modo o --solo-tanda")
    if args.minutos <= 0 or args.plazo <= 0 or not args.autoriza or not args.hilo:
        raise RechazoError(
            "apuntar",
            "minutos y plazo deben ser positivos; autoriza e hilo son obligatorios",
        )
    if not TICKET_RE.fullmatch(args.ticket):
        raise RechazoError("apuntar", f"ticket ilegible: {args.ticket}")
    if not COMMIT_RE.fullmatch(args.commit):
        raise RechazoError("apuntar", "el commit no son 40 hexadecimales")
    sin_rojo = bool(_motivo(args.sin_rojo, "--sin-rojo"))
    _motivo(args.primera, "--primera")
    steps = _parse_steps(args.pasos, solo, sin_rojo)
    if steps is None:
        raise RechazoError(
            "apuntar",
            "--pasos ilegible, o le falta un paso verde o uno rojo "
            '(sin rojo, solo con --sin-rojo "<motivo>")',
        )
    if sin_rojo and (solo or "rojo" in steps.values()):
        raise RechazoError(
            "apuntar", "--sin-rojo sobra: hay un paso rojo o es una tanda sola"
        )
    return steps


def _check_live_duplicate(paths: list[Path], ticket: str) -> None:
    """Before: paths son entradas bajo el cerrojo de datos.
    During: busca una entrada viva o ilegible del mismo ticket.
    After: termina en silencio o lanza la causa exacta de duplicado.
    """
    for path in paths:
        data = _entry(path)
        if data is None and ticket in path.stem:
            raise RechazoError("apuntar", f"ya hay una entrada viva: {path.stem}")
        if (
            data is not None
            and data.get("ticket") == ticket
            and data.get("estado") in LIVE_STATES
        ):
            raise RechazoError("apuntar", f"ya hay una entrada viva: {data['id']}")


def _marcas(data: dict[str, Any]) -> str:
    """Before: data es una entrada, quiza anterior a las marcas. During: solo lee.
    After: devuelve los motivos escritos al apuntar, o "" si no hay ninguno.
    """
    return "".join(
        f" {field}={data[field]!a}"
        for field in ("sin_rojo", "primera")
        if data.get(field)
    )


def _apuntar(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args contiene todos los requisitos de una entrada nueva.
    During: valida y guarda la entrada bajo cerrojo, luego mide cruces fuera de el.
    After: imprime el id, avisa sin cambiar rc ni stdout y devuelve 0.
    """
    solo = bool(args.solo_tanda)
    steps = _validate_pointing(args, solo)
    flight = Path(args.flight_dir)
    tree = Path(args.arbol).resolve()
    motor = Path(args.motor_root).resolve()
    script = Path(args.guion).resolve()
    if not script.is_file():
        raise RechazoError("apuntar", f"el guion no existe: {script}")
    tree_problem = problema_del_arbol(tree, args.commit, motor)
    if tree_problem is not None:
        raise RechazoError("apuntar", tree_problem)
    if not _roster_ok(flight, args.autoriza, args.hilo):
        raise RechazoError(
            "apuntar", f"{args.autoriza} no es la coordinadora activa del roster"
        )
    if solo and args.tras:
        raise RechazoError("apuntar", "--tras no vale con --solo-tanda")
    _check_live_duplicate(_entry_paths(flight), args.ticket)
    avisos = [] if solo else _mira_m(motor, tree, args)
    with _data_lock(flight) if solo else _cerrojo_en_orden(flight, motor, args):
        paths = _entry_paths(flight)
        _check_live_duplicate(paths, args.ticket)
        sequence = _next_sequence(paths)
        entry_id = f"{sequence:04d}-{args.ticket}"
        now = entorno.ahora()
        marks = {
            "sin_rojo": _motivo(args.sin_rojo, "--sin-rojo"),
            "primera": _motivo(args.primera, "--primera"),
        }
        data = {
            "id": entry_id,
            "secuencia": sequence,
            "ticket": args.ticket,
            "arbol": str(tree),
            "commit": args.commit,
            "modo": args.modo or "ff",
            "guion": str(script),
            "guion_sha256": _sha256(script),
            "minutos": args.minutos,
            "plazo_minutos": args.plazo,
            "autoriza": args.autoriza,
            "hilo": args.hilo,
            "pasos_declarados": steps,
            "solo_tanda": solo,
            "bloquea_si_roja": bool(args.bloquea_si_roja),
            "tras": args.tras,
            "estado": "apuntada",
            "detalle": "",
            "creada": now.isoformat(),
            "adelantos": 0,
            "retirada_pedida": False,
            "sin_turno": False,
            "plazo_hasta": "",
            "pasos": {},
            "guion_rc": None,
            "head_m": "",
            "llamadas_puerta": 0,
            **marks,
        }
        _atomic_write(_queue_dir(flight) / f"{entry_id}.json", data)
        _event_locked(
            flight,
            {
                "ts": now.isoformat(),
                "entrada": entry_id,
                "ticket": args.ticket,
                "estado": "apuntada",
                "detalle": _marcas(marks).strip(),
            },
        )
    print(entry_id)
    if not solo:
        try:
            avisos += _cruces(flight, motor, entry_id)
        except Exception as exc:
            avisos.append(f"AVISO choques sin medir: {exc!r}")
        for aviso in avisos:
            print(_ascii(aviso), file=sys.stderr)
    return 0


def _objective_file(tree: Path, objective: str) -> bool:
    """Before: objective es un objetivo de pytest. During: comprueba su parte de fichero.
    After: True solo si el fichero existe dentro del arbol.
    """
    if not objective or objective.startswith("-"):
        return False
    raw = objective.split("::", 1)[0]
    path = (tree / raw).resolve()
    try:
        path.relative_to(tree.resolve())
    except ValueError:
        return False
    return path.is_file()


def _step_output(
    flight: Path, entry_id: str, name: str, attempt: int
) -> tuple[Path, Path]:
    """Before: identificadores ya fueron validados. During: compone salidas separadas.
    After: devuelve stdout y stderr numerados.
    """
    directory = _queue_dir(flight) / "salidas"
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{entry_id}-paso-{name}-{attempt}"
    return directory / f"{base}-stdout.txt", directory / f"{base}-stderr.txt"


def _mark_step(
    flight: Path,
    entry_id: str,
    name: str,
    rc: int,
    reds: list[str],
    attempt: int,
    started: str,
    ended: str,
    cuentas: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Before: el paso acaba y rc es resultado real. During: guarda resultado bajo cerrojo.
    After: devuelve la entrada actualizada o None si la tanda ya no esta activa.
    """
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{entry_id}.json"
        data = _entry(path)
        if data is None:
            return None
        if data.get("estado") != "en_tanda":
            _event_locked(
                flight,
                {
                    "ts": ended,
                    "entrada": entry_id,
                    "ticket": data["ticket"],
                    "paso": name,
                    "rc": rc,
                },
            )
            return data
        data.setdefault("pasos", {})[name] = {
            "rc": rc,
            "intentos": attempt,
            "rojas": reds,
            "inicio": started,
            "fin": ended,
            "cuentas": cuentas,
        }
        _atomic_write(path, data)
        _event_locked(
            flight,
            {
                "ts": ended,
                "entrada": entry_id,
                "ticket": data["ticket"],
                "paso": name,
                "rc": rc,
            },
        )
        return data


def _mark_sin_turno(flight: Path, entry_id: str, now: datetime) -> None:
    """Before: el plazo del paso se agoto. During: marca sin_turno sin finalizar.
    After: el guion puede terminar y la cola decidira el estado final.
    """
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{entry_id}.json"
        data = _entry(path)
        if data is not None and data.get("estado") == "en_tanda":
            data["sin_turno"] = True
            data["detalle"] = "plazo de pytest agotado"
            _atomic_write(path, data)


def _prepare_paso(  # noqa: C901
    args: argparse.Namespace, entorno: Entorno, raw: list[str]
) -> tuple[Path, Path, datetime, datetime]:
    """Before: args describe un paso y raw conserva opciones peligrosas.
    During: valida la entrada, los objetivos y fija el plazo comun bajo cerrojo.
    After: devuelve sus rutas y fechas, 2 por rechazo o 75 por turno ya perdido.
    """
    if "--level" in raw:
        raise RechazoError("paso", "--level no se permite en paso")
    if "--force-parallel" in raw:
        raise RechazoError("paso", "--force-parallel no se permite en paso")
    if not args.flight_dir or not args.entrada or not args.nombre:
        raise RechazoError("paso", "entrada, nombre o flight-dir ausente")
    flight = Path(args.flight_dir)
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{args.entrada}.json"
        data = _entry(path)
        if data is not None and data.get("retirada_pedida"):
            raise RechazoError("paso", f"entrada retirada: {args.entrada}")
        if data is None or data.get("estado") != "en_tanda":
            cause = (
                f"entrada ilegible: {args.entrada}"
                if data is None
                else (f"entrada no esta en_tanda: {data.get('estado')}")
            )
            raise RechazoError("paso", cause)
        declared = data.get("pasos_declarados", {})
        if args.nombre not in declared:
            raise RechazoError("paso", f"paso no declarado: {args.nombre}")
        if args.nombre in data.get("pasos", {}):
            raise RechazoError("paso", f"paso ya terminado: {args.nombre}")
        if data.get("sin_turno"):
            return 75
        tree = Path(data["arbol"])
        if not args.objetivos or any(
            not _objective_file(tree, value) for value in args.objetivos
        ):
            raise RechazoError("paso", "objetivo no es un fichero del arbol")
        now = entorno.ahora()
        deadline = data.get("plazo_hasta")
        if not deadline:
            deadline_dt = now + timedelta(minutes=int(data["plazo_minutos"]))
            data["plazo_hasta"] = deadline_dt.isoformat()
        else:
            deadline_dt = datetime.fromisoformat(deadline)
        data.setdefault("pasos", {})[args.nombre] = {
            "rc": None,
            "intentos": 0,
            "rojas": [],
            "inicio": now.isoformat(),
            "fin": "",
        }
        _atomic_write(path, data)
    return flight, tree, deadline_dt, now


def _run_paso_attempts(
    flight: Path,
    args: argparse.Namespace,
    tree: Path,
    deadline_dt: datetime,
    start: datetime,
    entorno: Entorno,
) -> tuple[int, list[str], int] | None:
    """Before: un paso fue reservado y tiene un plazo comun.
    During: llama al corredor y reintenta solo los codigos de espera.
    After: devuelve rc, rojas e intentos, o None cuando pierde el turno.
    """
    attempt = 0
    final_rc = 75
    reds: list[str] = []
    while True:
        attempt += 1
        stdout, stderr = _step_output(flight, args.entrada, args.nombre, attempt)
        env = _clean_env()
        argv = [
            sys.executable,
            str(tree / "scripts" / "run_pytest_safe.py"),
            "--level",
            "unit",
            "--wait-lock",
            str(
                max(1, min(3600, int((deadline_dt - entorno.ahora()).total_seconds())))
            ),
            "--",
            *args.objetivos,
        ]
        final_rc = entorno.ejecuta(argv, tree, env, stdout, stderr)
        combined = "\n".join(
            value
            for value in (
                stdout.read_text(encoding="utf-8", errors="replace"),
                stderr.read_text(encoding="utf-8", errors="replace"),
            )
            if value
        )
        reds = [
            match.group(2)
            for match in re.finditer(r"^(FAILED|ERROR) (\S+)", combined, re.MULTILINE)
        ]
        if final_rc not in {75, 76}:
            break
        remaining = (deadline_dt - entorno.ahora()).total_seconds()
        if remaining <= 0:
            _mark_sin_turno(flight, args.entrada, entorno.ahora())
            return None
        entorno.dormir(min(20.0, remaining))
    return final_rc, reds, attempt


def _guarda_soltadas(flight: Path, entry_id: str, fuera: list[str]) -> None:
    """Before: fuera contiene focales que la puerta ha marcado SOLTAR.
    During: conserva la union ordenada bajo el cerrojo de la entrada en tanda.
    After: la entrada queda actualizada o se rechaza si ya no esta en tanda.
    """
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{entry_id}.json"
        data = _entry(path)
        if data is None or data.get("estado") != "en_tanda":
            raise ValueError("la entrada ya no esta en tanda")
        data["soltadas"] = sorted({*data.get("soltadas", []), *fuera})
        _atomic_write(path, data)


def _suelta(flight: Path, args: argparse.Namespace, entorno: Entorno) -> list[str]:
    """Before: el paso pide soltar y la entrada identifica una entrega valida.
    During: consulta la puerta focal del motor y guarda solo las rutas SOLTAR.
    After: devuelve los objetivos que aun debe ejecutar el corredor; ante duda, todos.
    """
    data = _load_entry(flight, args.entrada) or {}
    enteros = [value for value in args.objetivos if "::" not in value]
    rojo = data.get("pasos_declarados", {}).get(args.nombre) != "verde"
    if rojo or data.get("solo_tanda") or not enteros:
        print("AVISO --soltar no vale aqui: se corre todo")
        return args.objetivos
    motor = Path(__file__).resolve().parents[2]
    try:
        stdout, stderr = _step_output(flight, args.entrada, f"{args.nombre}-soltar", 1)
        argv = [
            sys.executable,
            str(motor / "scripts" / "flight" / "gate_focales.py"),
            "--motor-root",
            str(motor),
            "--candidate",
            data["commit"],
            "--json",
        ]
        if data.get("modo") == "cherry-pick":
            argv.append("--cherry-pick")
        argv.extend(["--focal", *enteros])
        rc = entorno.ejecuta(argv, motor, _clean_env(), stdout, stderr)
        if rc != 0:
            raise ValueError(f"rc={rc}")
        answer = json.loads(stdout.read_text(encoding="utf-8"))
        head = str(answer["m"])[:12]
        fuera = [value for value in enteros if answer["focal"].get(value) == "SOLTAR"]
        if not fuera:
            raise ValueError("ninguna")
        _guarda_soltadas(flight, args.entrada, fuera)
    except Exception as exc:
        print(_ascii(f"AVISO --soltar no suelta nada, se corre todo: {exc!r}"))
        return args.objetivos
    print(_ascii(f"soltadas={','.join(fuera)} M={head}"))
    return [value for value in args.objetivos if value not in fuera]


def _cuentas(tree: Path, objetivos: list[str], start: datetime) -> dict[str, Any]:
    """Before: el corredor acabo un paso sobre objetivos. During: lee su sello.
    After: devuelve el resultado de cada prueba; vacio si el sello falta, es de
        otra corrida o no trae resultados: nada contado no es nada roto.
    """
    seal = _read_json(tree / ".agent" / "runtime" / "pytest-safe" / "last-run.json")
    try:
        began = datetime.fromisoformat(str((seal or {})["started_at"]))
        own = list((seal or {})["pytest_args"])[-len(objetivos) :] == objetivos
        if not own or began < start - timedelta(seconds=1):
            return {}
        return dict((seal or {})["test_statuses"])
    except (KeyError, TypeError, ValueError):
        return {}


def _paso(args: argparse.Namespace, entorno: Entorno, raw: list[str]) -> int:
    """Before: args describe un paso y raw conserva opciones peligrosas.
    During: valida, opcionalmente pregunta por focales, ejecuta y registra el paso.
    After: devuelve 0/1 por color, 2 por rechazo y 75 al perder turno.
    """
    prepared = _prepare_paso(args, entorno, raw)
    if isinstance(prepared, int):
        return prepared
    flight, tree, deadline_dt, start = prepared
    pedidos = list(args.objetivos)
    if args.soltar:
        args.objetivos = _suelta(flight, args, entorno)
    delegadas = [value for value in pedidos if value not in args.objetivos]
    if args.objetivos:
        result = _run_paso_attempts(flight, args, tree, deadline_dt, start, entorno)
    else:
        result = (0, [], 0)
    if result is None:
        return 75
    final_rc, reds, attempt = result
    ended = entorno.ahora()
    pruebas = _cuentas(tree, args.objetivos, start) if args.objetivos else {}
    # The runner does not print FAILED lines: its seal is the only complete list.
    reds = sorted(k for k, v in pruebas.items() if v in {"failed", "error"}) or reds
    cuentas = {"pruebas": pruebas, "delegadas": delegadas, "pedidos": pedidos}
    data = _mark_step(
        flight,
        args.entrada,
        args.nombre,
        final_rc,
        reds,
        attempt,
        start.isoformat(),
        ended.isoformat(),
        cuentas,
    )
    if data is None:
        return final_rc
    color = data["pasos_declarados"][args.nombre]
    expected = 0 if color == "verde" else 1
    result = 0 if final_rc == expected else 1
    line = (
        f"paso={args.nombre} color={color} codigo={final_rc} rojas={','.join(reds) or '-'}"
        f" ejecutadas={len(pruebas)} delegadas={','.join(delegadas) or '-'}"
    )
    print(_ascii(line))
    return result


def _script_env(entry_id: str, flight: Path) -> dict[str, str]:
    """Before: entry_id y flight son identificadores validos. During: prepara el entorno del guion.
    After: devuelve solo las variables de cola necesarias para sus pasos.
    """
    return _clean_env(
        {
            "COLA_PYTEST_ENTRADA": entry_id,
            "COLA_PYTEST_FLIGHT_DIR": flight.resolve().as_posix(),
            "COLA_PYTEST_PROGRAMA": Path(__file__).resolve().as_posix(),
            "COLA_PYTEST_PYTHON": sys.executable,
        }
    )


def _load_entry(flight: Path, entry_id: str) -> dict[str, Any] | None:
    """Before: flight/entry_id identifica una entrada. During: lee el JSON actual.
    After: devuelve la entrada valida o None.
    """
    return _entry(_queue_dir(flight) / f"{entry_id}.json")


def _green(data: dict[str, Any]) -> tuple[bool, str]:
    """Before: data contiene pasos declarados y resultados. During: compara colores y rc.
    After: devuelve veredicto verde y detalle de la primera discrepancia.
    """
    steps = data.get("pasos", {})
    for name, color in data.get("pasos_declarados", {}).items():
        if name not in steps or steps[name].get("rc") is None:
            return False, f"paso {name} sin resultado"
        expected = 0 if color == "verde" else 1
        if steps[name].get("rc") != expected:
            return (
                False,
                f"paso {name} codigo {steps[name].get('rc')} para color {color}",
            )
    return True, "tanda verde"


def _out_path(flight: Path, entry_id: str, kind: str, call: int) -> tuple[Path, Path]:
    """Before: call es el ordinal de salida. During: compone stdout y stderr de un proceso.
    After: devuelve dos rutas separadas bajo salidas.
    """
    directory = _queue_dir(flight) / "salidas"
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{entry_id}-{kind}-{call}"
    return directory / f"{base}-stdout.txt", directory / f"{base}-stderr.txt"


def _receipt_ok(project: Path, data: dict[str, Any]) -> bool:  # noqa: C901
    """Before: data describe una entrada integrada potencialmente.

    During: valida el recibo del ticket y commit, y cuando hay numeros de puerta
        exige que su llamada figure en ellos; entradas antiguas sin numeros
        conservan la regla previa.
    After: True solo para un recibo valido bajo esas reglas.
    """
    from scripts.flight.integrate_ticket import RECEIPTS_REL, receipt_problem

    has_call_numbers = "numeros_puerta" in data
    call_numbers = data.get("numeros_puerta")
    if has_call_numbers and (
        not isinstance(call_numbers, list)
        or not all(isinstance(item, str) for item in call_numbers)
    ):
        return False
    legacy_numbers = not has_call_numbers or call_numbers == []
    directory = project / RECEIPTS_REL
    if data.get("modo") == "ff":
        if receipt_problem(project, data["commit"]) is not None:
            return False
        if legacy_numbers:
            return True
        receipt = (
            _read_json(directory / f"{data['commit']}.json")
            if directory.is_dir()
            else None
        )
        if not isinstance(receipt, dict):
            return False
        return receipt.get("llamada") in call_numbers
    if not directory.is_dir():
        return False
    for path in directory.glob("*.json"):
        value = _read_json(path)
        if not isinstance(value, dict) or value.get("ticket") != data.get("ticket"):
            continue
        if value.get("audited_tip") != data.get("commit"):
            continue
        if not legacy_numbers and value.get("llamada") not in call_numbers:
            continue
        if receipt_problem(project, str(value.get("tip", ""))) is None:
            return True
    return False


def _git_operation_open(root: Path) -> bool:
    """Before: root es el motor. During: consulta los tres marcadores de operacion.
    After: True si hay cherry-pick, merge o sequencer abierto.
    """
    for name in ("CHERRY_PICK_HEAD", "MERGE_HEAD"):
        rc, value = _git(root, "rev-parse", "--git-path", name)
        if rc != 0 or not value:
            return True
        candidate = Path(value) if value else Path()
        if (candidate if candidate.is_absolute() else root / candidate).exists():
            return True
    rc, value = _git(root, "rev-parse", "--git-path", "sequencer")
    if rc != 0 or not value:
        return True
    candidate = Path(value) if value else Path()
    return (candidate if candidate.is_absolute() else root / candidate).is_dir()


def _reconcile_tanda(flight: Path, entry_id: str, data: dict[str, Any], now: datetime):
    """Before: data es una entrada en_tanda. During: finaliza su interrupcion.
    After: devuelve el resultado de reconciliacion de la tanda.
    """
    final = "retirada" if data.get("retirada_pedida") else "interrumpida"
    _transition(flight, entry_id, {"en_tanda"}, final, "proceso interrumpido", now)
    return final, "proceso interrumpido", final not in {"retirada"}


def _reconcile_one(
    flight: Path, entry_id: str, project: Path, motor: Path, now: datetime
):
    """Before: la entrada pudo quedar interrumpida.
    During: clasifica tanda, puerta o estado no relanzable.
    After: devuelve ``no esta`` o una tupla de resultado final.
    """
    data = _load_entry(flight, entry_id)
    if data is None:
        return "no esta"
    state = data.get("estado")
    if state == "en_tanda":
        return _reconcile_tanda(flight, entry_id, data, now)
    if state not in {"en_puerta", "espera_puerta"}:
        return "no esta"
    return _reconcile_door(flight, entry_id, project, motor, data, state, now)


def _reconcile_door(
    flight: Path,
    entry_id: str,
    project: Path,
    motor: Path,
    data: dict[str, Any],
    state: str,
    now: datetime,
):
    """Before: data esta en_puerta o espera_puerta.
    During: comprueba M, historia y recibo sin relanzar la puerta.
    After: devuelve no esta o un resultado final con pausa.
    """
    rc, dirty = _git(motor, "status", "--porcelain", "--untracked-files=no")
    if rc != 0 or dirty or _git_operation_open(motor):
        detail = f"M ilegible, sucio u operacion abierta: {dirty or 'git'}"
        _transition(
            flight, entry_id, {state}, "no_verificable", detail, now, pausa=True
        )
        return "no verificable", detail, True
    rc, head = _git(motor, "rev-parse", "HEAD")
    if rc != 0 or not head:
        detail = "HEAD del motor ilegible al reconciliar"
        _transition(
            flight, entry_id, {state}, "no_verificable", detail, now, pausa=True
        )
        return "no verificable", detail, True
    rc, cherry = _git(motor, "cherry", head, data["commit"])
    lines = cherry.splitlines() if rc == 0 else []
    if rc != 0:
        detail = f"git cherry ilegible (rc={rc})"
        _transition(
            flight, entry_id, {state}, "no_verificable", detail, now, pausa=True
        )
        return "no verificable", detail, True
    if any(not line.startswith(("+ ", "- ")) for line in lines):
        detail = "git cherry contiene una linea ilegible"
        _transition(
            flight, entry_id, {state}, "no_verificable", detail, now, pausa=True
        )
        return "no verificable", detail, True
    plus = any(line.startswith("+ ") for line in lines)
    minus = any(line.startswith("- ") for line in lines)
    if plus and minus:
        detail = "integracion a medias: git cherry contiene + y -"
        _transition(
            flight, entry_id, {state}, "no_verificable", detail, now, pausa=True
        )
        return "no verificable", detail, True
    if plus:
        return "no esta"
    if _receipt_ok(project, data):
        _transition(
            flight, entry_id, {state}, "integrada", "reconciliada con recibo", now
        )
        return "integrada", "reconciliada con recibo", False
    head_m = data.get("head_m")
    if head_m:
        log_rc, log = _git(motor, "log", "--format=%h %s", f"{head_m}..HEAD")
        commits = log if log_rc == 0 else "ilegible"
    else:
        commits = "no apuntado"
    detail = f"cambio entero sin recibo; commits desde HEAD apuntado: {commits}"
    _transition(
        flight, entry_id, {state}, "integrada_sin_recibo", detail, now, pausa=True
    )
    return "integrada_sin_recibo", detail, True


def _reconcile_all(flight: Path, project: Path, motor: Path, now: datetime) -> None:
    """Before: hay entradas en datos. During: reconcilia estados de puerta y tanda.
    After: ninguna entrada interrumpida queda relanzable.
    """
    for path in _entry_paths(flight):
        data = _entry(path)
        if data is None:
            continue
        if data.get("estado") in {"en_puerta", "espera_puerta", "en_tanda"}:
            result = _reconcile_one(flight, data["id"], project, motor, now)
            if result == "no esta":
                final = "retirada" if data.get("retirada_pedida") else "interrumpida"
                _transition(
                    flight,
                    data["id"],
                    {data["estado"]},
                    final,
                    "entrada no estaba integrada al reconciliar",
                    now,
                )


def _holders(motor: Path) -> tuple[bool, bool]:
    """Before: motor es el checkout de la cola. During: lee suite y relevo vivos.
    After: devuelve (suite_bloqueante, relevo_vivo).
    """
    from scripts.run_pytest_safe import (
        is_suite_lock_blocking,
        read_live_cross_worktree_holder,
        read_live_relevo_holder,
    )

    paths = _runner_paths(motor)
    suite = read_live_cross_worktree_holder(paths.cross_worktree_lock)
    relevo = read_live_relevo_holder(paths.relevo_lock)
    return suite is not None and is_suite_lock_blocking(suite), relevo is not None


def _choose(
    entries: list[dict[str, Any]], now: datetime, until: datetime
) -> dict[str, Any] | None:
    """Before: entries son apuntadas y legibles. During: filtra por hora y aplica el tope.
    Las apuntadas con --primera van antes que las demas, por orden de llegada entre ellas.
    After: devuelve la siguiente entrada o None.
    """
    fitting = [
        data
        for data in entries
        if now + timedelta(minutes=int(data["minutos"])) <= until
    ]
    if not fitting:
        return None
    first = [data for data in fitting if data.get("primera")]
    if first:
        return min(first, key=lambda value: int(value["secuencia"]))
    advanced = [data for data in fitting if int(data.get("adelantos", 0)) >= 2]
    pool = advanced or fitting
    return (
        min(pool, key=lambda value: (int(value["secuencia"]), int(value["minutos"])))
        if advanced
        else min(
            pool, key=lambda value: (int(value["minutos"]), int(value["secuencia"]))
        )
    )


def _begin_tanda(flight: Path, chosen: dict[str, Any], now: datetime) -> bool:
    """Before: chosen esta apuntada. During: suma adelantos y entra en tanda bajo lock.
    After: la entrada elegida queda en_tanda.
    """
    with _data_lock(flight):
        paths = _entry_paths(flight)
        selected_sequence = int(chosen["secuencia"])
        for path in paths:
            data = _entry(path)
            if (
                data is not None
                and data.get("estado") == "apuntada"
                and int(data["secuencia"]) < selected_sequence
            ):
                data["adelantos"] = int(data.get("adelantos", 0)) + 1
                _atomic_write(path, data)
        path = _queue_dir(flight) / f"{chosen['id']}.json"
        data = _entry(path)
        if data is not None and data.get("estado") == "apuntada":
            data["estado"] = "en_tanda"
            data["detalle"] = ""
            _atomic_write(path, data)
            _event_locked(
                flight,
                {
                    "ts": now.isoformat(),
                    "entrada": data["id"],
                    "ticket": data["ticket"],
                    "estado": "en_tanda",
                    "detalle": "",
                },
            )
            return True
        return False


def _enter_door(
    flight: Path, entry_id: str, head: str, now: datetime
) -> tuple[bool, str]:
    """Before: head es el HEAD leido de M y la entrada espera puerta.
    During: relee bajo cerrojo, registra la transicion y honra retirada.
    After: devuelve si se puede llamar y el estado resultante.
    """
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{entry_id}.json"
        data = _entry(path)
        if data is None:
            return False, "no_verificable"
        state = data.get("estado")
        if state == "retirada" or data.get("retirada_pedida"):
            if state != "retirada":
                data["estado"] = "retirada"
                data["detalle"] = "retirada solicitada"
                _atomic_write(path, data)
                _event_locked(
                    flight,
                    {
                        "ts": now.isoformat(),
                        "entrada": entry_id,
                        "ticket": data["ticket"],
                        "estado": "retirada",
                        "detalle": "retirada solicitada",
                    },
                )
            return False, "retirada"
        if state not in {"en_puerta", "espera_puerta"}:
            return False, "no_verificable"
        data["head_m"] = head
        data["estado"] = "en_puerta"
        data["detalle"] = ""
        _atomic_write(path, data)
        _event_locked(
            flight,
            {
                "ts": now.isoformat(),
                "entrada": entry_id,
                "ticket": data["ticket"],
                "estado": "en_puerta",
                "detalle": "",
            },
        )
        return True, "en_puerta"


def _door_call(
    flight: Path,
    data: dict[str, Any],
    project: Path,
    motor: Path,
    entorno: Entorno,
    queue_lock: CerrojoCola,
) -> tuple[int, str]:
    """Before: la entrada esta en_puerta y el cerrojo global esta tomado.
    During: escribe un pase nuevo y un numero UUID, llama integrate_ticket con
        ese numero y las soltadas de la entrada, leidas bajo cerrojo en cada
        llamada, y revoca el pase siempre.
    After: devuelve rc y stdout de la puerta.
    """
    token = secrets.token_hex(16)
    import uuid

    with _data_lock(flight):
        path = _queue_dir(flight) / f"{data['id']}.json"
        current = _entry(path)
        if (
            current is None
            or current.get("retirada_pedida")
            or current.get("estado") == "retirada"
        ):
            return 75, "retirada"
        current["llamadas_puerta"] = int(current.get("llamadas_puerta", 0)) + 1
        llamada = uuid.uuid4().hex
        current.setdefault("numeros_puerta", []).append(llamada)
        _atomic_write(path, current)
    queue_lock.escribe_pase(token, data["id"], data["ticket"], data["commit"])
    stdout, stderr = _out_path(
        flight, data["id"], "puerta", int(data.get("llamadas_puerta", 1))
    )
    argv = [
        sys.executable,
        str(motor / "scripts" / "flight" / "integrate_ticket.py"),
        "--ticket",
        data["ticket"],
        "--candidate",
        data["commit"],
        "--project-root",
        str(project),
        "--motor-root",
        str(motor),
        "--llamada",
        llamada,
    ]
    if data.get("modo") == "cherry-pick":
        argv.append("--cherry-pick")
    if current.get("soltadas"):
        argv.extend(["--soltadas", *current["soltadas"]])
    try:
        rc = entorno.ejecuta(argv, motor, _clean_env({PASE_ENV: token}), stdout, stderr)
    finally:
        queue_lock.borra_pase()
    return rc, stdout.read_text(encoding="utf-8", errors="replace")


def _finish_tanda(
    flight: Path,
    data: dict[str, Any],
    script_rc: int,
    tree_problem: str | None,
    project: Path,
    motor: Path,
    queue_lock: CerrojoCola,
    entorno: Entorno,
) -> str:
    """Before: el guion termino y la entrada conserva sus pasos. During: decide final o puerta.
    After: devuelve el estado final escrito para la entrada.
    """
    now = entorno.ahora()
    if data.get("retirada_pedida"):
        detail = "retirada solicitada"
        if tree_problem:
            detail = f"retirada solicitada; arbol sucio: {tree_problem}"
        _transition(flight, data["id"], {"en_tanda"}, "retirada", detail, now)
        return "retirada"
    if tree_problem:
        _transition(
            flight, data["id"], {"en_tanda"}, "no_verificable", tree_problem, now
        )
        return "no_verificable"
    if data.get("sin_turno"):
        _transition(
            flight,
            data["id"],
            {"en_tanda"},
            "sin_turno",
            data.get("detalle") or "plazo de pytest agotado",
            now,
        )
        return "sin_turno"
    green, detail = _green(data)
    if script_rc != 0:
        detail = f"guion codigo {script_rc}; {detail}"
        green = False
    if not green:
        _transition(flight, data["id"], {"en_tanda"}, "roja_tanda", detail, now)
        return "roja_tanda"
    if data.get("solo_tanda"):
        _transition(
            flight,
            data["id"],
            {"en_tanda"},
            "verde_sin_puerta",
            "tanda verde sin puerta",
            now,
        )
        return "verde_sin_puerta"
    if not _transition(
        flight, data["id"], {"en_tanda"}, "en_puerta", "tanda verde", now
    ):
        return "no_verificable"
    return _door_loop(flight, data["id"], project, motor, queue_lock, entorno)


def _door_prepare(
    flight: Path, entry_id: str, motor: Path, entorno: Entorno
) -> tuple[str, dict[str, Any] | None]:
    """Before: entry_id esta en tanda verde y puede esperar puerta.
    During: observa titulares, arbol, HEAD y retirada antes de llamar a la puerta.
    After: devuelve ``call`` con la entrada actual o un estado final/continue.
    """
    data = _load_entry(flight, entry_id)
    if data is None:
        return "no_verificable", None
    now = entorno.ahora()
    try:
        _suite, relevo = _holders(motor)
    except (OSError, ColaNoVerificableError) as exc:
        _transition(
            flight,
            entry_id,
            {"en_puerta", "espera_puerta"},
            "no_verificable",
            str(exc),
            now,
            pausa=True,
        )
        return "no_verificable", None
    if relevo:
        if data.get("plazo_hasta") and now >= datetime.fromisoformat(
            data["plazo_hasta"]
        ):
            _transition(
                flight,
                entry_id,
                {"en_puerta", "espera_puerta"},
                "sin_turno",
                "plazo agotado esperando relevo",
                now,
            )
            return "sin_turno", None
        _transition(
            flight,
            entry_id,
            {"en_puerta"},
            "espera_puerta",
            "relevo de coordinadora",
            now,
        )
        entorno.dormir(20)
        return "continue", None
    tree_problem = problema_del_arbol(Path(data["arbol"]), data["commit"], motor)
    if tree_problem:
        _transition(
            flight,
            entry_id,
            {"en_puerta", "espera_puerta"},
            "no_verificable",
            tree_problem,
            now,
        )
        return "no_verificable", None
    rc, head = _git(motor, "rev-parse", "HEAD")
    if rc != 0:
        _transition(
            flight,
            entry_id,
            {"en_puerta", "espera_puerta"},
            "no_verificable",
            "HEAD del motor ilegible",
            now,
            pausa=True,
        )
        return "no_verificable", None
    can_call, state = _enter_door(flight, entry_id, head, now)
    if not can_call:
        return state, None
    current = _load_entry(flight, entry_id)
    return ("no_verificable", None) if current is None else ("call", current)


def _first_door_line(stdout: str) -> str:
    """Before: stdout es la salida de una puerta. During: conserva la primera linea visible.
    After: devuelve una linea sin espacios exteriores o una cadena vacia.
    """
    return next((line.strip() for line in stdout.splitlines() if line.strip()), "")


def _door_result(
    flight: Path,
    entry_id: str,
    project: Path,
    motor: Path,
    queue_lock: CerrojoCola,
    entorno: Entorno,
    current: dict[str, Any],
    retry: int,
) -> tuple[str | None, int]:
    """Before: current esta en_puerta y la puerta acaba de responder.
    During: reconcilia aplicacion, clasifica rechazo y duerme solo lo debido.
    After: devuelve estado final o None para repetir el principio del bucle.
    """
    rc, stdout = _door_call(flight, current, project, motor, entorno, queue_lock)
    now = entorno.ahora()
    if rc == 0:
        _transition(flight, entry_id, {"en_puerta"}, "integrada", "puerta verde", now)
        return "integrada", retry
    first = _first_door_line(stdout)
    if first == "retirada":
        _transition(
            flight, entry_id, {"en_puerta"}, "retirada", "retirada solicitada", now
        )
        return "retirada", retry
    reconciled = _reconcile_one(flight, entry_id, project, motor, now)
    if isinstance(reconciled, tuple):
        return reconciled[0], retry
    if rc == 1:
        _transition(
            flight, entry_id, {"en_puerta"}, "roja_puerta", first or "puerta roja", now
        )
        return "roja_puerta", retry
    if first.startswith(
        (
            "NO VERIFICABLE turno de pytest no concedido: relevo de coordinadora",
            "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado",
        )
    ):
        data = _load_entry(flight, entry_id) or current
        if data.get("plazo_hasta") and now >= datetime.fromisoformat(
            data["plazo_hasta"]
        ):
            _transition(
                flight,
                entry_id,
                {"en_puerta"},
                "sin_turno",
                "plazo agotado esperando relevo",
                now,
            )
            return "sin_turno", retry
        _transition(flight, entry_id, {"en_puerta"}, "espera_puerta", first, now)
        entorno.dormir(20)
        return None, retry
    if first.startswith("NO VERIFICABLE el HEAD del motor cambio") or first.startswith(
        "NO VERIFICABLE turno de pytest no concedido"
    ):
        retry += 1
        if retry >= 2:
            _transition(flight, entry_id, {"en_puerta"}, "no_verificable", first, now)
            return "no_verificable", retry
        _transition(flight, entry_id, {"en_puerta"}, "espera_puerta", first, now)
        return None, retry
    _transition(
        flight,
        entry_id,
        {"en_puerta"},
        "no_verificable",
        first or f"puerta rc={rc}",
        now,
    )
    return "no_verificable", retry


def _door_loop(
    flight: Path,
    entry_id: str,
    project: Path,
    motor: Path,
    queue_lock: CerrojoCola,
    entorno: Entorno,
) -> str:
    """Before: la tanda verde esta lista para la puerta.
    During: repite el principio solo tras una espera autorizada.
    After: devuelve el estado final sin repetir la tanda.
    """
    retry = 0
    while True:
        status, current = _door_prepare(flight, entry_id, motor, entorno)
        if status != "call":
            if status == "continue":
                continue
            return status
        result, retry = _door_result(
            flight, entry_id, project, motor, queue_lock, entorno, current, retry
        )
        if result is not None:
            return result


def _pointed_entries(flight: Path) -> list[dict[str, Any]]:
    """Before: flight contiene JSON de entradas. During: conserva apuntadas validas.
    After: devuelve solo entradas que pueden elegirse.
    """
    return [
        data
        for path in _entry_paths(flight)
        if (data := _entry(path)) is not None and data.get("estado") == "apuntada"
    ]


def _unreadable_names(flight: Path) -> list[str]:
    """Before: flight contiene JSON potenciales. During: identifica los ilegibles.
    After: devuelve nombres sin modificar sus bytes.
    """
    return [path.name for path in _entry_paths(flight) if _entry(path) is None]


def _script_problem(data: dict[str, Any]) -> str | None:
    """Before: data es una entrada apuntada. During: comprueba arbol y huella del guion.
    After: devuelve la causa o None.
    """
    tree = Path(data["arbol"])
    tree_problem = problema_del_arbol(tree, data["commit"], Path(data["motor_root"]))
    if tree_problem:
        return tree_problem
    try:
        digest = _sha256(Path(data["guion"]))
    except OSError as exc:
        return f"guion ausente o ilegible: {exc}"
    if digest != data.get("guion_sha256"):
        return "guion de tanda cambiado"
    return None


PREVER_TIMEOUT_SECONDS = 600


def _ascii(text: str) -> str:
    """Before: text es texto de una herramienta externa. During: codifica ASCII.
    After: devuelve texto imprimible ASCII sin perder caracteres no ASCII.
    """
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _confirma_distintos(tree: Path, commit: str, mismatches: list[str]) -> str:
    """Before: mismatches son rutas que parecen distintas en el checkout resultante.
    During: confirma las diferencias con Git en disco.
    After: devuelve un rechazo o una causa no verificable.
    """
    rc, output = _git(
        tree,
        "--literal-pathspecs",
        "diff",
        "--no-renames",
        "--name-only",
        "HEAD",
        commit,
        "--",
        *mismatches,
    )
    distintos = output.splitlines()
    if rc != 0 or not distintos:
        return "NO VERIFICABLE no se pudieron confirmar los ficheros distintos"
    return "FAIL M ya cambio estos ficheros: " + ", ".join(distintos)


def _conflicto(motor: Path, head: str, commit: str, line: str) -> str:
    """Before: line es el motivo truncado de un checkout resultante fallido.
    During: pregunta siempre a Git y despues clasifica el texto de la puerta.
    After: devuelve un conflicto probado, el FAIL original o una causa no verificable.
    """
    rc, output = _git(
        motor,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        head,
        commit,
    )
    if rc == 1:
        return f"{line} [en conflicto: {', '.join(output.splitlines()[1:])}]"
    text = line.partition(":")[2]
    if "CONFLICT (" in text or "You are currently cherry-picking" in text:
        return line
    return f"NO VERIFICABLE cherry-pick de prueba fallido sin conflicto probado: {line}"


def _juzga_arbol(motor: Path, tree: Path, commit: str, paths: list[str]) -> str | None:
    """Before: tree es el checkout resultante de aplicar commit sobre M.
    During: comprueba blobs y vistas usando el codigo de la puerta en disco.
    After: devuelve None si no ve rechazo o el motivo contractual.
    """
    from scripts.flight import integrate_ticket as puerta

    mismatches, _ = puerta._compare_blobs(tree, "HEAD", commit, paths)
    if mismatches:
        return _confirma_distintos(tree, commit, mismatches)
    rc, lines = puerta.check_pilares_views(
        tree, canon_required=(motor / puerta.PILARES_CANON_REL).exists()
    )
    return None if rc == 0 else lines[0]


def _rechazo_previsto(motor: Path, commit: str, modo: str) -> str | None:
    """Before: commit y modo describen la entrega que se quiere anticipar.
    During: reproduce la aplicacion y las comprobaciones de la puerta sin mover M.
    After: devuelve None, FAIL o NO VERIFICABLE y retira siempre el checkout.
    """
    from scripts.flight import integrate_ticket as puerta

    rc, head = _git(motor, "rev-parse", "HEAD")
    if rc != 0:
        return "NO VERIFICABLE HEAD del motor ilegible"
    rc, _ancestor = _git(motor, "merge-base", "--is-ancestor", commit, head)
    if rc == 0:
        return None
    if rc != 1:
        return "NO VERIFICABLE no se pudo comprobar la ancestria"
    rc, base = _git(motor, "merge-base", head, commit)
    if rc != 0 or not base:
        return "NO VERIFICABLE sin antepasado comun con M"
    if modo == "ff" and base != head:
        return "FAIL M avanzo y la entrega no permite fast-forward"
    rc, paths, output = puerta._changed_paths(motor, base, commit)
    if rc != 0:
        return f"NO VERIFICABLE rutas de la entrega: {output[:200]}"
    tree, lines = puerta._resultant_tree_checkout(
        motor,
        "cherry-pick" if modo == "cherry-pick" else "integrate",
        head,
        commit,
        base,
    )
    if tree is None:
        if not lines:
            return "NO VERIFICABLE checkout resultante ilegible"
        return _conflicto(motor, head, commit, lines[0])
    try:
        return _juzga_arbol(motor, tree, commit, paths)
    finally:
        puerta._remove_resultant_tree(motor, tree)


def _prever(args: argparse.Namespace) -> int:
    """Before: args trae motor, commit y modo. During: juzga la entrega en disco.
    After: imprime un unico veredicto ASCII y devuelve 0, 1 o 2.
    """
    if not COMMIT_RE.fullmatch(args.commit):
        raise RechazoError("prever", "el commit no son 40 hexadecimales")
    with contextlib.redirect_stdout(sys.stderr):
        rejection = _rechazo_previsto(
            Path(args.motor_root).resolve(), args.commit, args.modo
        )
    verdict = _ascii(" ".join((rejection or "OK la puerta no la rechazaria").split()))
    print(verdict)
    if verdict.startswith("FAIL"):
        return 1
    return 0 if rejection is None else 2


def _pregunta_previa(motor: Path, chosen: dict[str, Any]) -> str | None:
    """Before: chosen contiene commit y modo. During: ejecuta prever en proceso nuevo.
    After: devuelve None, FAIL o NO VERIFICABLE sin propagar fallos del hijo.
    """
    import tempfile

    argv = [sys.executable, str(Path(__file__).resolve()), "prever"]
    argv.extend(["--motor-root", str(motor), "--commit", chosen["commit"]])
    argv.extend(["--modo", chosen["modo"]])
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            result = subprocess.run(  # noqa: S603
                argv,
                cwd=str(motor),
                env=_clean_env({"PYTHONUTF8": "1"}),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                timeout=PREVER_TIMEOUT_SECONDS,
                check=False,
            )
            out.seek(0)
            stdout = _ascii(out.read().decode("utf-8", errors="replace"))
            err.seek(0)
            stderr = _ascii(err.read().decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError) as exc:
        return f"NO VERIFICABLE comprobacion previa: {_ascii(str(exc))}"
    first = next((line.strip() for line in stdout.splitlines() if line.strip()), "")
    if result.returncode == 0:
        return None
    if result.returncode == 1 and first.startswith("FAIL"):
        return first
    fallback = next(
        (line.strip() for line in reversed(stderr.splitlines()) if line.strip()), ""
    )
    detail = first or fallback
    return f"NO VERIFICABLE comprobacion previa: rc={result.returncode}{' ' + detail if detail else ''}"


def _descarta(
    flight: Path, motor: Path, chosen: dict[str, Any], entorno: Entorno
) -> bool:
    """Before: chosen es la entrada siguiente. During: comprueba el rechazo previo.
    After: cierra en roja_puerta la entrada rechazada o deja que consuma su tanda.
    """
    if chosen.get("solo_tanda"):
        return False
    rejection = _pregunta_previa(motor, chosen)
    if rejection is None:
        return False
    if not rejection.startswith("FAIL"):
        print(f"AVISO {chosen['ticket']}: {rejection}")
        return False
    detail = f"antes de la tanda: {rejection}"
    changed = _transition(
        flight,
        chosen["id"],
        {"apuntada"},
        "roja_puerta",
        detail,
        entorno.ahora(),
    )
    if changed:
        print(f"{chosen['ticket']}: {detail}")
    return True


def _rutas_entrega(motor: Path, head: str, commit: str) -> tuple[str, set[str]] | None:
    """Before: head y commit identifican M y una entrega candidata.
    During: resuelve su base comun y lista las rutas modificadas por la entrega.
    After: devuelve la base y sus rutas, o None si Git no permite medirlas.
    """
    rc, base = _git(motor, "merge-base", head, commit)
    if rc != 0 or not base:
        return None
    rc, output = _git(motor, "diff", "--no-renames", "--name-only", base, commit)
    if rc != 0:
        return None
    return base, set(output.splitlines())


IN_MOTOR_STATES = {"integrada", "integrada_sin_recibo"}


def _mira_m(motor: Path, tree: Path, args: argparse.Namespace) -> list[str]:
    """Before: args es una entrega con puerta. During: pregunta por su choque con M.
    After: devuelve los avisos; solo un choque probado lanza RechazoError.
    """
    try:
        choque = _choque_con_m(motor, tree, args.commit, args.modo, args.tras)
    except (OSError, subprocess.SubprocessError) as exc:
        choque = f"NO VERIFICABLE choques sin medir: {exc}"
    if choque is not None and choque.startswith("FAIL"):
        raise RechazoError("apuntar", choque)
    return [] if choque is None else [f"AVISO {choque}"]


def _choque_con_m(
    motor: Path, tree: Path, commit: str, modo: str, tras: str
) -> str | None:
    """Before: tree es el arbol limpio de la entrega, con commit puesto.
    During: anticipa lo que la puerta rechazaria hoy sin crear ningun checkout.
        Con ``tras`` no se juzga contra M, que aun no trae a la anterior.
    After: devuelve None, FAIL con la salida o NO VERIFICABLE. No es la ultima
        palabra: ``prever`` lo repite entero cuando a la entrada le toca.
    """
    rc, head = _git(motor, "rev-parse", "HEAD")
    rutas = _rutas_entrega(motor, head, commit) if rc == 0 else None
    if rutas is None:
        return "NO VERIFICABLE choques sin medir: git no lista sus ficheros"
    base, propias = rutas
    choque = None
    if not tras and modo == "ff":
        if base not in (head, commit):
            choque = "FAIL M avanzo y la entrega no permite fast-forward"
    elif not tras:
        choque = _copia_en_seco(motor, head, base, commit, propias)
    return choque or _vistas_propias(tree, propias)


def _copia_en_seco(
    motor: Path, head: str, base: str, commit: str, propias: set[str]
) -> str | None:
    """Before: base es el antepasado comun de head y commit.
    During: copia los commits uno a uno sobre M, como la puerta, pero solo con
        arboles de Git (``merge-tree``). Un commit que no cambia nada ya esta en
        M; uno que M revirtio, no. Un conflicto deja sus marcas en el fichero.
    After: devuelve None, FAIL si la puerta la rechazaria o NO VERIFICABLE.
    """
    rc, picks = _git(
        motor, "rev-list", "--topo-order", "--reverse", f"{base}..{commit}"
    )
    rc_tree, unido = _git(motor, "rev-parse", f"{head}^{{tree}}")
    if rc != 0 or rc_tree != 0:
        return "NO VERIFICABLE choques sin medir: git no lista sus commits"
    for uno in picks.split():
        rc, output = _git(
            motor,
            *("merge-tree", "--write-tree", "--name-only", "--no-messages"),
            *(f"--merge-base={uno}^", unido, uno),
        )
        if rc not in (0, 1) or not output:
            return "NO VERIFICABLE choques sin medir: git no une los arboles"
        siguiente = output.splitlines()[0]
        if rc == 0 and siguiente == unido:
            return (
                f"FAIL lleva debajo {uno[:12]}, que ya esta en M con otro "
                "nombre: recoloca la entrega sobre M y apuntala otra vez"
            )
        unido = siguiente
    distintos = _distintos(motor, unido, commit, propias)
    if not distintos:
        return None
    return (
        f"FAIL M ya cambio estos ficheros: {', '.join(distintos)}. "
        "Recoloca la entrega sobre M y apuntala otra vez"
    )


def _vistas_propias(tree: Path, propias: set[str]) -> str | None:
    """Before: propias son los ficheros de la entrega. During: si toca algun
    documento, pasa su propio comprobador de vistas: el de M puede ser posterior
    y rechazar una entrega sana. After: None, FAIL con su primera causa, o NO
    VERIFICABLE si el comprobador se rompe sin decir ninguna.
    """
    program = tree / "scripts" / "flight" / "check_pilares_views_fresh.py"
    if not program.is_file() or not any(path.endswith(".md") for path in propias):
        return None
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-B", str(program), "--check", "--project-root", str(tree)],
        cwd=tree,
        env=_clean_env({"PYTHONUTF8": "1"}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=PREVER_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode == 0:
        return None
    causa = _first_door_line(result.stdout)
    if result.returncode != 1 or not causa:
        return f"NO VERIFICABLE vistas sin medir: rc={result.returncode}"
    return f"FAIL vistas de pilares sin regenerar en la entrega: {causa}"


def _distintos(motor: Path, uno: str, otro: str, rutas: set[str]) -> list[str]:
    """Before: uno y otro son arboles o commits. During: los compara enteros y se
    queda con rutas: como argumentos, muchas no caben en una orden de Windows.
    After: devuelve las que no acaban con el mismo contenido, u OSError si git calla.
    """
    rc, output = _git(motor, "diff", "--no-renames", "--name-only", uno, otro)
    if rc != 0:
        raise OSError(f"git no compara {uno} con {otro}")
    return sorted(rutas & set(output.splitlines()))


def _debajo(motor: Path, otra: dict[str, Any], commit: str) -> str:
    """Before: otra es una entrada. During: busca su commit, tambien el que tenia
    antes de recolocarla. After: el que commit lleva debajo, o '' si ninguno.
    """
    for debajo in (otra["commit"], otra.get("commit_apuntado")):
        if (
            debajo
            and _git(motor, "merge-base", "--is-ancestor", debajo, commit)[0] == 0
        ):
            return str(debajo)
    return ""


def _vivas(flight: Path) -> dict[str, dict[str, Any]]:
    """Before: flight contiene entradas. During: lee las vivas que van a la puerta.
    After: devuelve, por id, solo lo que decide el orden entre ellas.
    """
    return {
        data["id"]: {
            key: data.get(key) for key in ("commit", "commit_apuntado", "tras")
        }
        for path in _entry_paths(flight)
        if (data := _entry(path)) is not None
        and data.get("estado") in LIVE_STATES
        and not data.get("solo_tanda")
    }


@contextlib.contextmanager
def _cerrojo_en_orden(flight: Path, motor: Path, args: argparse.Namespace):
    """Before: args es una entrega con puerta. During: mide el orden SIN el cerrojo
    de datos, que una tanda en marcha solo espera un segundo; ya con el, comprueba
    que las vivas son las medidas y, si cambiaron, vuelve a medir.
    After: entrega el cerrojo tomado, o propaga el rechazo sin escribir nada.
    """
    while True:
        vivas = _vivas(flight)
        _exige_orden(vivas, motor, args.commit, args.tras)
        with _data_lock(flight):
            if _vivas(flight) == vivas:
                yield
                return


def _cadena(vivas: dict[str, dict[str, Any]], tras: str) -> set[str]:
    """Before: tras es un id vivo o ''. During: sigue de cada una a la suya.
    After: devuelve todas las que van delante.
    """
    delante: set[str] = set()
    while tras in vivas and tras not in delante:
        delante.add(tras)
        tras = str(vivas[tras].get("tras") or "")
    return delante


def _exige_orden(
    vivas: dict[str, dict[str, Any]], motor: Path, commit: str, tras: str
) -> None:
    """Before: vivas son las entradas vivas con puerta.
    During: busca las que esta entrega lleva debajo o con las que comparte un
        fichero que las dos dejan distinto. Compartirlo con el mismo contenido no
        estorba: la puerta acepta a las dos.
    After: termina en silencio o lanza el rechazo con lo que hay que hacer.
    """
    if tras and tras not in vivas:
        raise RechazoError("apuntar", f"--tras no es una entrada viva: {tras}")
    if tras and not _debajo(motor, vivas[tras], commit):
        raise RechazoError(
            "apuntar", f"--tras {tras}, pero la entrega no esta hecha encima de ella"
        )
    rc, head = _git(motor, "rev-parse", "HEAD")
    propias = _rutas_entrega(motor, head, commit) if rc == 0 else None
    if propias is None:
        return  # _choque_con_m y _cruces ya avisan de lo que no se pudo medir
    delante = _cadena(vivas, tras)
    for ident, otra in vivas.items():
        if ident in delante:
            continue
        if _debajo(motor, otra, commit):
            raise RechazoError(
                "apuntar", f"esta hecha encima de {ident}: declara --tras {ident}"
            )
        suyas = _rutas_entrega(motor, head, otra["commit"])
        if suyas is None:
            continue
        try:
            choca = _distintos(motor, otra["commit"], commit, propias[1] & suyas[1])
        except OSError:
            continue  # sin medir no se rechaza: _cruces avisa del fichero comun
        if choca:
            raise RechazoError(
                "apuntar",
                f"{ident} deja distinto {', '.join(choca)}: hazla encima de ella y "
                f"declara --tras {ident}, o espera a que entre y recolocala",
            )


def _recoloca(motor: Path, chosen: dict[str, Any], anterior: str) -> tuple[str, str]:
    """Before: anterior es el commit que chosen lleva debajo y ya esta en M.
    During: pasa a M solo lo de chosen, en su propio arbol, sin tocar un byte y
        sin ganchos: el de post-commit crearia un .venv en el arbol de la entrega.
    After: devuelve (commit nuevo, ''), o ('', causa) con el arbol como estaba.
    """
    tree, viejo = Path(chosen["arbol"]), chosen["commit"]
    rc, head = _git(motor, "rev-parse", "HEAD")
    rutas = _rutas_entrega(motor, anterior, viejo) if rc == 0 else None
    if rutas is None:
        return "", "git no lista sus ficheros"
    try:
        ajenas = _distintos(motor, anterior, head, rutas[1])
        if ajenas:
            return "", f"M ya cambio estos ficheros: {', '.join(ajenas)}"
        rc, output = _git(
            tree,
            *("-c", "core.hooksPath=/dev/null", "rebase", "--onto", head, anterior),
        )
        if rc != 0:
            _git(tree, "rebase", "--abort")
            return "", f"git no la recoloca: {output[-200:]}"
        rc, nuevo = _git(tree, "rev-parse", "HEAD")
        if rc != 0 or _distintos(motor, viejo, nuevo, rutas[1]):
            _git(tree, "reset", "--keep", viejo)
            return "", "al recolocarla cambio su contenido"
    except OSError as exc:
        with contextlib.suppress(OSError):
            _git(tree, "reset", "--keep", viejo)
        return "", str(exc)
    return nuevo, ""


def _tras_la_anterior(
    flight: Path, motor: Path, chosen: dict[str, Any], entorno: Entorno
) -> bool:
    """Before: chosen es la siguiente y su anterior, si la tiene, ya acabo.
    During: si la anterior entro, recoloca chosen sobre M y guarda su commit.
    After: devuelve True si chosen puede seguir; si no, queda cerrada con su causa.
    """
    ident = str(chosen.get("tras") or "")
    if not ident:
        return True
    anterior = _load_entry(flight, ident) or {}
    estado = str(anterior.get("estado") or "ilegible")
    nuevo, causa = "", f"acabo {estado}"
    if estado in IN_MOTOR_STATES:
        # Si la anterior tambien se recoloco, chosen lleva debajo su commit de antes.
        nuevo, causa = _recoloca(
            motor, chosen, _debajo(motor, anterior, chosen["commit"])
        )
    if not nuevo:
        detail = f"iba detras de {ident}: {causa}"
        final = "roja_puerta" if estado in IN_MOTOR_STATES else "retirada"
        _transition(flight, chosen["id"], {"apuntada"}, final, detail, entorno.ahora())
        print(f"{chosen['ticket']}: {_ascii(detail)}")
        return False
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{chosen['id']}.json"
        data = _entry(path)
        if data is None or data.get("estado") != "apuntada":
            return False
        data.update(commit=nuevo, commit_apuntado=chosen["commit"], tras="")
        _atomic_write(path, data)
        _event_locked(
            flight,
            {
                "ts": entorno.ahora().isoformat(),
                "entrada": chosen["id"],
                "ticket": chosen["ticket"],
                "recolocada": nuevo,
                "tras": ident,
            },
        )
    chosen.update(commit=nuevo, tras="")
    return True


def _cruces(flight: Path, motor: Path, entry_id: str) -> list[str]:
    """Before: entry_id identifica una entrada recien guardada.
    During: compara sus rutas con M y con otras entradas vivas sin escribir estado.
    After: devuelve avisos de cruces o de medicion imposible.
    """
    entry = _entry(_queue_dir(flight) / f"{entry_id}.json") or {"commit": ""}
    rc, head = _git(motor, "rev-parse", "HEAD")
    if rc != 0 or not head:
        return ["AVISO choques sin medir: HEAD de M ilegible"]
    rutas = _rutas_entrega(motor, head, entry["commit"])
    if rutas is None:
        return ["AVISO choques sin medir: git no lista sus ficheros"]
    base, propias = rutas
    rc, output = _git(motor, "diff", "--no-renames", "--name-only", base, head)
    if rc != 0:
        return ["AVISO M sin medir: git no lista cambios de M"]
    en_m = propias & set(output.splitlines())
    avisos: list[str] = []
    if en_m:
        avisos.append(
            "AVISO M ya cambio ficheros de la entrega: " + ", ".join(sorted(en_m))
        )
    for path in _entry_paths(flight):
        otra = _entry(path)
        if otra is None or otra.get("id") == entry_id:
            continue
        if otra.get("estado") not in LIVE_STATES or otra.get("solo_tanda"):
            continue
        suyos = _rutas_entrega(motor, head, otra["commit"])
        if suyos is None:
            avisos.append(
                f"AVISO sin medir contra {otra['id']}: git no lista sus ficheros"
            )
            continue
        comunes = propias & suyos[1]
        if comunes:
            avisos.append(
                f"AVISO comparte ficheros con {otra['id']}: "
                + ", ".join(sorted(comunes))
            )
    return avisos


def _run_entry(
    flight: Path,
    project: Path,
    motor: Path,
    bash: str,
    chosen: dict[str, Any],
    queue_lock: CerrojoCola,
    entorno: Entorno,
) -> None:
    """Before: chosen cabe y fue validada. During: corre una tanda y decide su puerta.
    After: chosen queda en un estado final o en espera de puerta.
    """
    if not _begin_tanda(flight, chosen, entorno.ahora()):
        return
    entry_id = chosen["id"]
    stdout, stderr = _out_path(flight, entry_id, "guion", 1)
    current = _load_entry(flight, entry_id)
    if current is None:
        return
    rc = entorno.ejecuta(
        [bash, current["guion"]],
        Path(current["arbol"]),
        _script_env(entry_id, flight),
        stdout,
        stderr,
    )
    with _data_lock(flight):
        latest = _entry(_queue_dir(flight) / f"{entry_id}.json") or current
        latest["guion_rc"] = rc
        _atomic_write(_queue_dir(flight) / f"{entry_id}.json", latest)
    after_problem = problema_del_arbol(Path(current["arbol"]), current["commit"], motor)
    latest = _load_entry(flight, entry_id) or current
    _finish_tanda(
        flight, latest, rc, after_problem, project, motor, queue_lock, entorno
    )


def _queue_end(flight: Path, message: str, rc: int = 0) -> int:
    """Before: correr va a terminar por message. During: imprime ilegibles vigentes.
    After: toda salida de fin nombra los JSON que no se pudieron leer.
    """
    print(message)
    unreadable = _unreadable_names(flight)
    if unreadable:
        print(f"ilegibles: {','.join(unreadable)}")
    return rc


def _run_queue(
    flight: Path,
    project: Path,
    motor: Path,
    until: datetime,
    bash: str,
    queue_lock: CerrojoCola,
    entorno: Entorno,
) -> int:
    """Before: queue_lock esta tomado y las rutas estan resueltas. During: procesa la cola.
    After: devuelve 0 cuando no queda trabajo elegible o la cola esta pausada.
    """
    _reconcile_all(flight, project, motor, entorno.ahora())
    while True:
        if (_queue_dir(flight) / "pausa.json").exists():
            pause = _read_json(_queue_dir(flight) / "pausa.json") or {}
            return _queue_end(
                flight, f"cola pausada: {pause.get('motivo', 'motivo ilegible')}"
            )
        entries = _pointed_entries(flight)
        if not entries:
            unreadable = _unreadable_names(flight)
            return _queue_end(
                flight, f"nada apuntado; ilegibles={','.join(unreadable) or 'ninguna'}"
            )
        vivas = _vivas(flight)
        libres = [data for data in entries if data.get("tras") not in vivas]
        chosen = _choose(libres, entorno.ahora(), until)
        if chosen is None:
            return _queue_end(flight, "ninguna entrada cabe antes de la hora limite")
        try:
            suite, relevo = _holders(motor)
        except (OSError, ColaNoVerificableError) as exc:
            raise RechazoError("correr", f"cerrojos de coordinacion: {exc}") from exc
        if suite or relevo:
            entorno.dormir(20)
            continue
        chosen = dict(chosen)
        chosen["motor_root"] = str(motor)
        problem = _script_problem(chosen)
        if problem:
            print(f"NO VERIFICABLE {chosen['ticket']}: {problem}")
            _transition(
                flight,
                chosen["id"],
                {"apuntada"},
                "no_verificable",
                problem,
                entorno.ahora(),
            )
            continue
        if not _tras_la_anterior(flight, motor, chosen, entorno):
            continue
        if _descarta(flight, motor, chosen, entorno):
            continue
        _run_entry(flight, project, motor, bash, chosen, queue_lock, entorno)


def _correr(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args contiene vuelo, destino, motor, hora limite y bash existente.
    During: sostiene CerrojoCola y ejecuta entradas elegibles una por una.
    After: devuelve 0, rc 2 por rutas ilegibles o 3 por cola ocupada.
    """
    unreadable = _unreadable_names(Path(args.flight_dir))
    if unreadable:
        print(f"ilegibles: {', '.join(unreadable)}")
    if not Path(args.bash).exists():
        raise RechazoError("correr", f"--bash no existe: {args.bash}")
    until = _parse_until(args.hasta, entorno.ahora())
    if until is None:
        raise RechazoError("correr", "--hasta ilegible")
    flight = Path(args.flight_dir).resolve()
    project = Path(args.project_root).resolve()
    motor = Path(args.motor_root).resolve()
    try:
        with CerrojoCola(motor) as lock:
            return _run_queue(flight, project, motor, until, args.bash, lock, entorno)
    except ColaOcupadaError:
        print("NO VERIFICABLE correr: cola ocupada: otro correr sostiene el cerrojo")
        return 3
    except ColaNoVerificableError as exc:
        raise RechazoError("correr", str(exc)) from exc


def _retirar(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args identifica una entrada. During: retira antes de la puerta o pide retirada.
    After: devuelve 0 en retirada aceptada y 2 si la puerta ya empezo.
    """
    flight = Path(args.flight_dir)
    with _data_lock(flight):
        path = _queue_dir(flight) / f"{args.entrada}.json"
        data = _entry(path)
        if data is None:
            raise RechazoError("retirar", f"entrada ilegible: {args.entrada}")
        if data.get("estado") in {"en_puerta", *FINAL_STATES}:
            raise RechazoError(
                "retirar", f"entrada no se puede retirar desde {data['estado']}"
            )
        state = data.get("estado")
        if state in {"apuntada", "espera_puerta"}:
            data["estado"] = "retirada"
            data["detalle"] = "retirada solicitada"
        else:
            data["retirada_pedida"] = True
        _atomic_write(path, data)
        _event_locked(
            flight,
            {
                "ts": entorno.ahora().isoformat(),
                "entrada": args.entrada,
                "ticket": data["ticket"],
                "estado": data.get("estado", "en_tanda"),
                "detalle": "retirada solicitada",
            },
        )
        if data.get("estado") == "retirada":
            _maybe_pause_locked(flight, data, entorno.ahora())
    return 0


def _pausar(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args identifica el vuelo. During: crea pausa si no existe.
    After: devuelve 0 y conserva la primera causa.
    """
    with _data_lock(Path(args.flight_dir)):
        _pause_locked(Path(args.flight_dir), entorno.ahora(), args.motivo)
    return 0


def _reanudar(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args identifica el vuelo. During: borra pausa bajo cerrojo.
    After: la cola vuelve a poder elegir entradas.
    """
    flight = Path(args.flight_dir)
    with _data_lock(flight):
        path = _queue_dir(flight) / "pausa.json"
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        _event_locked(flight, {"ts": entorno.ahora().isoformat(), "evento": "reanudar"})
    return 0


def _lost_minutes(flight: Path, now: datetime) -> tuple[float, float]:
    """Before: eventos.jsonl contiene cambios de estado. During: integra tramos sin corrida.
    After: devuelve minutos esperando y minutos sin nada apuntado.
    """
    path = _queue_dir(flight) / "eventos.jsonl"
    if not path.is_file():
        return 0.0, 0.0
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            value = json.loads(line)
            if "estado" in value:
                events.append((datetime.fromisoformat(value["ts"]), value))
        except (ValueError, TypeError, json.JSONDecodeError):  # noqa: PERF203
            continue
    events.sort(key=lambda item: item[0])
    states: dict[str, str] = {}
    waiting = 0.0
    empty = 0.0
    for index, (stamp, value) in enumerate(events):
        end = events[index + 1][0] if index + 1 < len(events) else now
        if value.get("entrada"):
            states[value["entrada"]] = value["estado"]
        seconds = max(0.0, (end - stamp).total_seconds())
        running = any(state in {"en_tanda", "en_puerta"} for state in states.values())
        waiting_now = any(
            state in {"apuntada", "espera_puerta"} for state in states.values()
        )
        if not running:
            if waiting_now:
                waiting += seconds / 60
            else:
                empty += seconds / 60
    return waiting, empty


def _estado(args: argparse.Namespace, entorno: Entorno) -> int:
    """Before: args identifica un vuelo y opcionalmente el motor. During: lee estado atomico.
    After: imprime JSON exacto o un resumen legible.
    """
    flight = Path(args.flight_dir)
    entries = []
    unreadable = []
    for path in _entry_paths(flight):
        data = _entry(path)
        if data is None:
            unreadable.append(path.name)
        else:
            entries.append(
                {
                    key: data.get(key)
                    for key in (
                        "id",
                        "ticket",
                        "estado",
                        "detalle",
                        "minutos",
                        "autoriza",
                        "hilo",
                        "pasos",
                        "tras",
                        "sin_rojo",
                        "primera",
                    )
                }
            )
    events_path = _queue_dir(flight) / "eventos.jsonl"
    bad_events = 0
    if events_path.is_file():
        for line in events_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    bad_events += 1
            except (ValueError, json.JSONDecodeError):  # noqa: PERF203
                bad_events += 1
    pause = _read_json(_queue_dir(flight) / "pausa.json")
    result = {
        "corredor_vivo": None,
        "pausa": pause,
        "corriendo": [
            data for data in entries if data["estado"] in {"en_tanda", "en_puerta"}
        ],
        "esperan": [
            data for data in entries if data["estado"] in {"apuntada", "espera_puerta"}
        ],
        "terminadas": [data for data in entries if data["estado"] in FINAL_STATES],
        "ilegibles": unreadable,
        "eventos_ilegibles": bad_events,
        "minutos_sin_correr_con_algo_apuntado": 0.0,
        "minutos_sin_correr_sin_nada_apuntado": 0.0,
    }
    if args.motor_root:
        result["corredor_vivo"] = cola_sostenida(Path(args.motor_root))
    (
        result["minutos_sin_correr_con_algo_apuntado"],
        result["minutos_sin_correr_sin_nada_apuntado"],
    ) = _lost_minutes(flight, entorno.ahora())
    if args.json:
        print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    else:
        print(f"Pausa: {pause or 'no'}")
        vivo = result["corredor_vivo"]
        print(
            f"Corredor vivo: {'si' if vivo is True else 'no' if vivo is False else 'no medible'}"
        )
        print(
            "Corriendo: "
            + (
                "; ".join(
                    f"{item['id']} estado={item['estado']} minutos={item['minutos']} "
                    f"autoriza={item['autoriza']} detalle={item['detalle'] or '-'}{_marcas(item)}"
                    for item in result["corriendo"]
                )
                or "ninguna"
            )
        )
        print(
            "Esperan: "
            + (
                "; ".join(
                    f"{item['id']} estado={item['estado']} minutos={item['minutos']} "
                    f"autoriza={item['autoriza']} detalle={item['detalle'] or '-'}{_marcas(item)}"
                    for item in result["esperan"]
                )
                or "ninguna"
            )
        )
        print(
            "Terminadas: "
            + (
                "; ".join(
                    f"{item['id']} estado={item['estado']} minutos={item['minutos']} "
                    f"autoriza={item['autoriza']} detalle={item['detalle'] or '-'}{_marcas(item)}"
                    for item in result["terminadas"]
                )
                or "ninguna"
            )
        )
        print(f"Ilegibles: {', '.join(unreadable) or 'ninguna'}")
        print(f"Eventos ilegibles: {bad_events}")
        print(
            f"Minutos con algo apuntado: {result['minutos_sin_correr_con_algo_apuntado']}"
        )
        print(
            f"Minutos sin nada apuntado: {result['minutos_sin_correr_sin_nada_apuntado']}"
        )
    return 0


def _dispatch(args: argparse.Namespace, raw: list[str], entorno: Entorno) -> int:
    """Before: args ya paso argparse. During: ejecuta el subcomando seleccionado.
    After: devuelve su rc y explica rechazos de apuntar, paso o retirar.
    """
    result = 2
    if args.comando == "apuntar":
        result = _apuntar(args, entorno)
    elif args.comando == "paso":
        result = _paso(args, entorno, raw)
    elif args.comando == "correr":
        result = _correr(args, entorno)
    elif args.comando == "prever":
        result = _prever(args)
    elif args.comando == "retirar":
        result = _retirar(args, entorno)
    elif args.comando == "pausar":
        result = _pausar(args, entorno)
    elif args.comando == "reanudar":
        result = _reanudar(args, entorno)
    elif args.comando == "estado":
        result = _estado(args, entorno)
    return result


def main(argv: list[str] | None = None, entorno: Entorno | None = None) -> int:
    """Before: argv puede ser None y entorno puede inyectarse.
    During: parsea sin SystemExit y despacha exactamente un subcomando.
    After: devuelve el rc de contrato, 2 ante argumentos ilegibles.
    """
    env = entorno or Entorno()
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        args = _parser().parse_args(raw)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
        if (
            code == 2
            and raw
            and raw[0]
            in {
                "apuntar",
                "paso",
                "correr",
                "prever",
                "retirar",
            }
        ):
            print(f"NO VERIFICABLE {raw[0]}: argumentos ilegibles")
        return code
    try:
        return _dispatch(args, raw, env)
    except RechazoError as exc:
        print(f"NO VERIFICABLE {exc.orden}: {exc.causa}")
        return 2
    except (OSError, ValueError, ColaOcupadaError, ColaNoVerificableError) as exc:
        print(f"NO VERIFICABLE {args.comando}: {exc}")
        return 2
    except Exception as exc:
        print(f"NO VERIFICABLE {args.comando}: {exc}")
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
