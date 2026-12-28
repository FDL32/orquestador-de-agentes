#!/usr/bin/env python3
"""Aviso de escritorio ante una causa de parada del vuelo (estado, bloqueo, ledger, scan).

Before: Windows (o POSIX) con un directorio de operacion existente y ABSOLUTO que
    contiene (o contendra) el ledger y el estado; ``notify_user.ps1`` vive junto a
    este fichero. El directorio se da con ``--ops-dir`` o ``FLIGHT_OPS_DIR``; sin
    resolver es un error (rc 2), nunca el cwd.
During: modo manual (--what/--error), ``--event`` (causa con nivel), ``--scan`` (FAIL
    nuevos del ledger desde el ultimo escaneo), ``--ack`` y ``--resolve``. El estado
    se actualiza bajo un bloqueo del sistema operativo sobre un fichero de lock
    SEPARADO; si no se obtiene, el aviso sigue pero el estado no se escribe. El directorio de
    operacion es DATOS: de el nunca se carga ni se ejecuta codigo.
After: rc 0 = aviso emitido, 10 = limitado o nada nuevo, 2 = error (incluye ops-dir
    sin resolver y aviso fallido). Un fallo del propio aviso nunca se confunde con
    "sin novedad".
    Deuda 2 (cerrada): un registro de estado que no es un dict o con ``last``/``nu``
    no numericos se trata como NUEVO (el aviso sale), nunca como traceback mudo.
    Limite declarado: ``send_with_ledger.cmd_record`` anade al ledger sin el lock de
    ``comms_ledger.oslock``; queda una carrera residual entre ese escritor y este.
"""

import argparse
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import time
import time as _real_time
import uuid
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from urllib import (
    error as urllib_error,
    parse as urllib_parse,
    request as urllib_request,
)


try:
    import msvcrt
except ImportError:  # no Windows
    msvcrt = None
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

OPS_DIR_ENV = "FLIGHT_OPS_DIR"
THROTTLE_S = 30 * 60
LOCK_WAIT_S = 5
IO_RETRY_ATTEMPTS = 10
IO_RETRY_SLEEP_S = 0.1
NO_WINDOW = 0x08000000
LEVELS = ("URGENTE", "AVISO")
# URGENTE persistente: espera entre avisos (minutos), tope 4 h, hasta ack o hasta que el detector deje de verla.
BACKOFF_MIN = (30, 60, 120, 240)
_CONTENTION = (errno.EACCES, errno.EDEADLK, errno.EAGAIN)

# notify_user.ps1 y send_with_ledger.py se localizan junto a ESTE fichero (nunca en el directorio de operacion).
NOTIFY = Path(__file__).resolve().with_name("notify_user.ps1")
_HELPER_PATH = Path(__file__).resolve().with_name("send_with_ledger.py")
_HELPER = None
STATE_LOAD_STATUS = None
# Las 9 claves fijas del ledger (las mismas que send_with_ledger.FIXED_KEYS; una prueba las compara).
_ROW_KEYS = (
    "ts",
    "by",
    "a",
    "modo",
    "resultado",
    "error",
    "providerInstanceId",
    "mensaje_id",
    "nota",
)
OWN_PREFIX = "comms_alert:"  # prefijo de mensaje_id de las filas propias (mas un UUID aleatorio por fila)
POWERSHELL_APP_ID = (
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
)
ENVIRONMENT_ID_ENV = "T3_ENVIRONMENT_ID"
THREAD_ID_ENV = "T3_THREAD_ID"
TEXT_LIMIT = 160
TELEGRAM_TEXT_LIMIT = 1000
TELEGRAM_DIR_ENV = "FLIGHT_TELEGRAM_DIR"
TELEGRAM_MARKER_NAME = "telegram_activo.json"
_ROLE_NORMALIZATION = {
    "orquestador": "orquestadora",
    "coordinadora": "orquestadora",
    "orquestadora": "orquestadora",
    "supervisor": "supervisora",
    "supervisora": "supervisora",
}
TELEGRAM_STATE_NAME = "telegram_canal_estado.json"
TELEGRAM_SENT_NAME = "telegram_enviados.jsonl"
TELEGRAM_QUESTIONS_NAME = "telegram_preguntas.json"
TELEGRAM_FAIL_LIMIT = 3
TELEGRAM_RETRY_LIMIT = 3
TELEGRAM_TIMEOUT_S = 8
TELEGRAM_TYPES = ("decision_proceso", "si_no_memoria", "eleccion_cola")
TELEGRAM_EXPIRY_CHOICES = (
    "SIGUE_EN_T3_SIN_CAMBIO",
    "PAUSA_SIN_CAMBIO",
    "CANCELA_CONSULTA",
)
TELEGRAM_TRANSPORT = None
AUTHORITY_PHRASES_VERSION = "C-8-v1"
AUTHORITY_PHRASE_PATTERNS = (
    re.compile(r"\bGo_Relevo_[0-9]+\b", re.IGNORECASE),
    re.compile(r"\bGo relevo 24h [0-9]+\b", re.IGNORECASE),
    re.compile(
        r"\bPUSH\s+\S+\s+\S+/\S+\s+[0-9a-f]{12}\s+[0-9]+\b",
        re.IGNORECASE,
    ),
)
MAX_SPLIT_PARSE_ATTEMPTS = 4096
GO_ID_RE = re.compile(r"^go-[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?$")
OWNER_RE = re.compile(r"^[A-Z]{2,3}-[0-9]{1,4}$")
SESSION_CODE_RE = OWNER_RE
GO_QUEUE_REL = Path("diseno") / "COLA_PARA_USUARIO.md"
GO_LINE_RE = re.compile(
    r"^- \[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    r"\[(?P<owner>[A-Z]{2,3}-\d{1,4})\] ABIERTA BLOQUEA \| "
    r"(?P<id>go-[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?): (?P<what>.*)$"
)
GO_RESOLVED_RE = re.compile(
    r"^- \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] "
    r"\[[A-Z]{2,3}-\d{1,4}\] RESUELTA(?:-SIN-EFECTO)? \| "
    r"(?P<id>go-[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?): .*$"
)
GO_SEPARATORS = "\n\r\u2028\u2029\u0085\u000b\u000c\u001c\u001d\u001e"
_FREE_FIELDS = ("what", "nota", "error", "note")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_RE_THREAD = re.compile(r"mcp:" + _UUID, re.IGNORECASE)
# Excluye el UUID de nuestras propias filas de ledger (OWN_PREFIX + uuid4), para que la
# correlacion toast_mensaje_id de D4/WOT-2026-248a sobreviva a redact() en el campo nota;
# cualquier otro UUID suelto (incluido uno con otro prefijo) sigue redactandose igual.
_RE_UUID = re.compile(r"(?<!" + re.escape(OWN_PREFIX) + r")" + _UUID, re.IGNORECASE)
_RE_WINPATH = re.compile(
    r"(?<![a-z0-9])(?:\\\\\?\\)?[a-z]:[\\/][^\s'\"<>|]*", re.IGNORECASE
)
_RE_UNCPATH = re.compile(
    r"(?<![A-Za-z0-9])\\\\[^\\/\s'\"<>|]+(?:[\\/][^\\/\s'\"<>|]+)+"
)
# una `{` que abre un objeto JSON plausible (no una llave suelta del texto)
_RE_OBJ_START = re.compile(r'\{\s*["}]')
_RE_OWN_FRAGMENT = re.compile(r'"(?:by|from)"\s*:\s*"comms_alert"')
_RE_HOMEPATH = re.compile(r"/(?:home|Users)/[^\s'\"<>|]*")
_RE_SECRET = re.compile(
    r"(?i)(?:token|secret|secreto|password|passwd|api[_-]?key)[=:_-][ ]*[^ ,;]+"
)
_RE_BEARER_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?:authorization:\s*)?bearer\s+[A-Za-z0-9._~+/=-]{8,}"
)
_RE_SPACED_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])token\s+(?=[A-Za-z0-9._~+/=-]*[0-9])"
    r"[A-Za-z0-9._~+/=-]{8,}"
)
_RE_API_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])api[-_]?key(?:\s*[=:]\s*|\s+(?=[A-Za-z0-9._~+/=-]*[0-9]))"
    r"[A-Za-z0-9._~+/=-]{8,}"
)
_RE_PREFIX_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?:ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk-)[A-Za-z0-9_-]{8,}"
)
_RE_TELEGRAM_BOT_TOKEN = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
_SECRET_PATTERNS = (
    _RE_BEARER_SECRET,
    _RE_SPACED_SECRET,
    _RE_API_SECRET,
    _RE_PREFIX_SECRET,
    _RE_SECRET,
    _RE_TELEGRAM_BOT_TOKEN,
)
# Rutas del directorio de operacion: las fija configure(); None = sin configurar.
LEDGER = None
STATE = None
LOCK = None
LEDGER_LOCK = None


class OpsDirError(Exception):
    """El directorio de operacion no se pudo resolver o no es utilizable."""


class StateNotSavedError(OSError):
    """El estado no se pudo guardar de forma segura."""

    def __init__(self, path, reason):
        super().__init__(f"estado no guardado: {Path(path).name}: {reason}")
        self.path = Path(path)
        self.reason = reason


def _with_permission_retries(operation):
    """Ejecuta una operacion de I/O y reintenta solo PermissionError.

    Before: ``operation`` es una funcion sin argumentos que realiza una lectura o sustitucion.
    During: cuenta intentos y espera 0,1 s entre los diez intentos permitidos.
    After: devuelve el resultado; propaga el ultimo error, sin reintentar otros OSError.
    """
    for attempt in range(IO_RETRY_ATTEMPTS):
        try:
            return operation()
        except PermissionError:  # noqa: PERF203 - the contract counts I/O attempts
            if attempt + 1 == IO_RETRY_ATTEMPTS:
                raise
            _real_time.sleep(IO_RETRY_SLEEP_S)


def _read_json_document(path):
    """Lee un documento JSON distinguiendo ausencia, corrupcion y fallo de lectura.

    Before: ``path`` es un fichero de estado configurado.
    During: lee sin ``exists()``, reintenta permisos y clasifica JSON invalido como vacio.
    After: devuelve un dict, ``{}`` si falta o es invalido, y propaga otros fallos de lectura.
    """
    try:
        raw = _with_permission_retries(lambda: path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_state():
    """Lee el estado principal y conserva el diagnostico de su resultado.

    Before: ``STATE`` esta configurado y puede faltar, estar corrupto o no poder leerse.
    During: lee sin ``exists()``, reintenta permisos y clasifica solo el contenido invalido.
    After: devuelve un dict; lanza ``OSError`` cuando la lectura no fue posible.
    """
    global STATE_LOAD_STATUS
    try:
        raw = _with_permission_retries(lambda: STATE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        STATE_LOAD_STATUS = "missing"
        return {}
    except (ValueError, RecursionError):
        STATE_LOAD_STATUS = "corrupt"
        return {}
    except OSError:
        STATE_LOAD_STATUS = "corrupt"
        raise
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        STATE_LOAD_STATUS = "corrupt"
        return {}
    if not isinstance(data, dict):
        STATE_LOAD_STATUS = "corrupt"
        return {}
    STATE_LOAD_STATUS = None
    return data


def _replace_with_retries(tmp, path):
    """Sustituye un fichero atomico reintentando solo permisos transitorios.

    Before: ``tmp`` contiene el documento completo y ``path`` es su destino.
    During: llama a ``os.replace`` hasta diez veces solo ante PermissionError.
    After: el destino queda sustituido o se propaga el OSError original.
    """
    return _with_permission_retries(lambda: os.replace(tmp, path))


def resolve_ops_dir(arg=None, environ=None):
    """Resuelve el directorio de operacion: argumento > entorno, ABSOLUTO y existente.

    Before: ``arg`` es el valor de --ops-dir (o None); ``environ`` un mapping (por
        defecto os.environ) que puede traer FLIGHT_OPS_DIR.
    During: elige argumento o entorno, rechaza vacio, relativo, UNC y ausente, y
        canoniza con resolve(strict=True). No crea nada.
    After: devuelve el Path resuelto; lanza OpsDirError con la causa nombrada.
    """
    env = os.environ if environ is None else environ
    raw = arg if arg else env.get(OPS_DIR_ENV)
    if not raw:
        raise OpsDirError(
            f"ops-dir sin resolver: pasa --ops-dir o define {OPS_DIR_ENV}"
        )
    cand = Path(raw)
    if cand.drive.startswith("\\\\") and not re.fullmatch(
        r"\\\\\?\\[A-Za-z]:", cand.drive
    ):
        raise OpsDirError(f"ops-dir en ruta de red (UNC) no admitida: {raw}")
    if not cand.is_absolute():
        raise OpsDirError(
            f"ops-dir debe ser una ruta absoluta (una relativa depende del cwd): {raw}"
        )
    try:
        real = cand.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise OpsDirError(
            f"ops-dir no existe o no se puede resolver: {raw} ({type(exc).__name__})"
        ) from exc
    if not real.is_dir():
        raise OpsDirError(f"ops-dir no es un directorio: {raw}")
    return real


def configure(arg=None, environ=None):
    """Fija LEDGER, STATE y los ficheros de lock dentro del directorio de operacion.

    Before: ver resolve_ops_dir.
    During: resuelve el directorio y asigna las rutas globales del modulo.
    After: devuelve el directorio resuelto; OpsDirError si no es utilizable.
    """
    global LEDGER, STATE, LOCK, LEDGER_LOCK
    base = resolve_ops_dir(arg, environ)
    LEDGER = base / "comms_ledger.jsonl"
    STATE = base / "comms_alert_state.json"
    LOCK = base / "comms_alert.oslock"
    LEDGER_LOCK = base / "comms_ledger.oslock"
    return base


class TelegramConfigError(Exception):
    """La configuración sintética o activada del canal no es utilizable."""


class TelegramInactiveError(TelegramConfigError):
    """El vuelo no ha activado el canal externo mediante su marcador."""


def _telegram_marker_path():
    """Devuelve el marcador del canal dentro del ops-dir ya configurado.

    Before: ``configure`` ha fijado ``STATE`` y el proceso no ha leído configuración externa.
    During: deriva únicamente una ruta local del ops-dir.
    After: retorna el marcador esperado o eleva ``OpsDirError`` si falta configuración.
    """
    _require_configured()
    return STATE.parent / TELEGRAM_MARKER_NAME


def telegram_activation_present():
    """Indica si el ops-dir contiene el marcador explícito de activación.

    Before: ``configure`` ha sido llamado.
    During: consulta solo la existencia del marcador, sin abrir la configuración externa.
    After: devuelve ``True`` únicamente cuando el marcador es un fichero regular.
    """
    try:
        return _telegram_marker_path().is_file()
    except (OSError, OpsDirError):
        return False


def _telegram_config_path():
    """Resuelve el directorio externo declarado por ``telegram_activo.json``.

    Before: el ops-dir está configurado y el marcador existe.
    During: lee el marcador como texto o JSON con una clave de directorio; no imprime su valor.
    After: devuelve una ruta absoluta existente o eleva un error sin incluir secretos.
    """
    marker = _telegram_marker_path()
    if not marker.is_file():
        raise TelegramInactiveError("canal no activado")
    try:
        raw = marker.read_text(encoding="utf-8-sig").strip()
        try:
            decoded = json.loads(raw)
        except ValueError:
            decoded = raw
        if isinstance(decoded, dict):
            raw = (
                decoded.get("config_dir")
                or decoded.get("directory")
                or decoded.get("configuracion")
                or decoded.get("telegram_dir")
                or decoded.get("path")
            )
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("marcador sin directorio")
        path = Path(raw).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("directorio de configuración no utilizable")
        return path.resolve()
    except (OSError, ValueError, TypeError) as exc:
        raise TelegramConfigError("configuración del canal ilegible") from exc


def decrypt_dpapi(value):
    """Descifra una credencial DPAPI con ctypes cargado solo al invocar la función.

    Before: ``value`` es la ruta a un blob DPAPI legible en Windows.
    During: carga ``CryptUnprotectData`` mediante ``ctypes`` dentro de la función.
    After: devuelve el token UTF-8; nunca incluye el valor en excepciones ni mensajes.
    """
    if os.name != "nt":
        raise TelegramConfigError("DPAPI no disponible en esta plataforma")
    import ctypes

    class _Blob(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.c_uint32),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    raw = Path(value).read_bytes() if isinstance(value, (str, Path)) else bytes(value)
    source = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    blob_in = _Blob(len(raw), source)
    blob_out = _Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    )
    if not ok:
        raise TelegramConfigError("credencial DPAPI ilegible")
    try:
        data = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TelegramConfigError("credencial DPAPI no es UTF-8") from exc


def _decrypt_dpapi(value):
    """Compatibilidad de inyección para runners que sustituyen el descifrador.

    Before: ``value`` identifica el blob que debe descifrarse.
    During: delega en el descifrador inyectable sin importar ``ctypes`` al cargar el módulo.
    After: devuelve el token descifrado o el error seguro del descifrador.
    """
    return decrypt_dpapi(value)


def _read_json(path):
    """Lee un JSON de configuración sin reflejar sus valores en errores.

    Before: ``path`` es un fichero de configuración externo.
    During: abre y valida que el contenido sea un objeto.
    After: devuelve el diccionario o eleva ``TelegramConfigError`` con texto seguro.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        raise TelegramConfigError("configuración del canal ilegible") from exc
    if not isinstance(data, dict):
        raise TelegramConfigError("configuración del canal ilegible")
    return data


def _telegram_recipients(data):
    """Normaliza ids numéricos de la allowlist sin exponerlos.

    Before: ``data`` es el JSON de allowlist.
    During: acepta ``chat_ids``/``chats`` y entradas de chat con ``chat_id``.
    After: devuelve una lista estable de ids, sin duplicados.
    """
    candidates = (
        data.get("chat_ids")
        or data.get("chats")
        or data.get("allowlist")
        or data.get("users")
    )
    if not isinstance(candidates, list):
        candidates = list(candidates) if isinstance(candidates, dict) else []
    result = []
    for item in candidates:
        if isinstance(item, dict) and item.get("enabled") is False:
            continue
        value = item.get("chat_id") if isinstance(item, dict) else item
        if isinstance(value, (int, str)) and not isinstance(value, bool):
            text = str(value).strip()
            if re.fullmatch(r"-?[0-9]+", text) and text not in result:
                result.append(text)
    return result


def _load_telegram_config():
    """Carga credencial, allowlist y opciones del canal solo tras la activación.

    Before: ``telegram_activo.json`` apunta a un directorio externo sintético o real autorizado.
    During: lee nombres de fichero cerrados y descifra el blob mediante la función inyectable.
    After: devuelve configuración normalizada; ante cualquier fallo eleva un error sin secretos.
    """
    root = _telegram_config_path()
    allowlist_path = root / "allowlist.json"
    allowlist = _read_json(allowlist_path)
    settings = {}
    for name in ("config.json", "telegram_config.json"):
        if (root / name).is_file():
            settings = _read_json(root / name)
            break
    enabled = allowlist.get("enabled", settings.get("enabled", True)) is not False
    if not enabled:
        return {
            "token": "",
            "chat_ids": [],
            "enabled": False,
            "c10_enabled": allowlist.get(
                "c10_enabled", settings.get("c10_enabled", True)
            )
            is not False,
            "config_dir": root,
        }
    credential_path = next(
        (
            root / name
            for name in (
                "token.dpapi",
                "telegram_token.dpapi",
                "credential.dpapi",
                "telegram_credential.dpapi",
                "credencial.dpapi",
                "telegram_credencial.dpapi",
                "token.bin",
                "telegram_token.bin",
            )
            if (root / name).is_file()
        ),
        None,
    )
    if credential_path is None:
        raise TelegramConfigError("credencial del canal ausente")
    try:
        token = _decrypt_dpapi(credential_path)
    except TelegramConfigError:
        raise
    except Exception as exc:
        raise TelegramConfigError("credencial del canal ilegible") from exc
    if not isinstance(token, str) or not token.strip():
        raise TelegramConfigError("credencial del canal ilegible")
    return {
        "token": token,
        "chat_ids": _telegram_recipients(allowlist),
        "enabled": enabled,
        "c10_enabled": allowlist.get("c10_enabled", settings.get("c10_enabled", True))
        is not False,
        "config_dir": root,
    }


def _require_configured():
    """Rechaza el uso de rutas de estado antes de configurar el directorio operativo.

    Before: configure() puede no haberse llamado y una o mas rutas globales pueden ser None.
    During: comprueba STATE, LEDGER y LOCK sin hacer I/O adicional.
    After: retorna None cuando todo esta configurado; lanza OpsDirError si falta una ruta.
    """
    if STATE is None or LEDGER is None or LOCK is None:
        raise OpsDirError(
            "ops-dir sin configurar: llama a configure() antes de usar el estado"
        )


def load_state():
    """Lee el estado y distingue ausencia legitima de corrupcion.

    Before: STATE configurado.
    During: distingue ausencia y corrupcion de un fallo de lectura del documento.
    During: lee con utf-8-sig (tolera BOM), parsea JSON y actualiza STATE_LOAD_STATUS a
        ``missing`` para ausencia o ``corrupt`` para vacio, truncado, tipo equivocado, JSON
        anidado que desborda la recursion o error de I/O.
    After: devuelve un dict; ante corrupcion devuelve ``{}`` para que el llamante aplique
        fail-closed, mientras el marcador permite conservar el primer uso legitimo ausente.
    """
    global STATE_LOAD_STATUS
    _require_configured()
    try:
        return _read_state()
    except OSError:
        STATE_LOAD_STATUS = "corrupt"
        return {}


def save_state(st):
    """Guarda el estado de forma atomica (tmp unico por proceso + replace).

    Before: STATE configurado; ``st`` serializable.
    During: escribe ``<estado>.<pid>.tmp`` y lo sustituye con os.replace.
    After: el estado viejo queda integro si algo falla; el .tmp se limpia y el OSError se propaga.
    """
    _require_configured()
    tmp = STATE.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n"
        )
        _replace_with_retries(tmp, STATE)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _try_lock(fh):
    """Intenta tomar sin espera el byte cero del bloqueo del sistema operativo.

    Before: fh es un fichero abierto y utilizable por el backend de bloqueo disponible.
    During: reposiciona el descriptor y usa msvcrt en Windows o fcntl en POSIX.
    After: retorna None con el lock tomado; propaga OSError ante contencion o fallo.
    """
    fh.seek(0)
    if msvcrt is not None:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise OSError(errno.ENOSYS, "sin bloqueo del sistema operativo")


def _unlock(fh):
    """Libera el byte de bloqueo que tomo _try_lock.

    Before: fh sigue abierto y conserva el bloqueo tomado por _try_lock.
    During: reposiciona el descriptor y llama a la primitiva de desbloqueo del backend activo.
    After: con msvcrt o fcntl retorna None con el lock liberado; sin backend retorna None sin
        desbloquear; propaga OSError del backend.
    """
    fh.seek(0)
    if msvcrt is not None:
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class _Lock:
    """Exclusion del fichero de estado (leer-modificar-guardar) por bloqueo del SO.

    Todos los procesos bloquean el MISMO intervalo (1 byte en el offset 0) de un fichero de
    lock SEPARADO, abierto SIN truncado y mantenido abierto hasta liberar. Si no se obtiene
    Before: ``path`` es el lock separado del documento que el llamador va a escribir.
    During: abre sin truncar, intenta el mismo byte en todos los procesos y reintenta solo
        la contencion hasta ``LOCK_WAIT_S``; toda perdida se informa por stderr.
    After: devuelve ``held=False`` sin lanzar cuando no obtiene el lock; el llamador decide
        si debe rechazar la escritura. Libera y cierra el descriptor siempre.
    """

    def __init__(self, path):
        self.path = path
        self.fh = None
        self.held = False

    def __enter__(self):
        end = _real_time.time() + LOCK_WAIT_S
        try:
            self.fh = open(self.path, "a+b")
        except OSError as exc:
            print(
                f"bloqueo no obtenido en {Path(self.path).name}: {exc}", file=sys.stderr
            )
            return self
        while True:
            try:
                _try_lock(self.fh)
                self.held = True
                return self
            except OSError as exc:  # noqa: PERF203 - un intento de bloqueo por vuelta es el diseno
                if exc.errno not in _CONTENTION:
                    print(
                        f"bloqueo no obtenido en {Path(self.path).name}: {exc}",
                        file=sys.stderr,
                    )
                    return self
                if _real_time.time() >= end:
                    print(
                        f"bloqueo no obtenido en {Path(self.path).name}: espera agotada",
                        file=sys.stderr,
                    )
                    return self
                _real_time.sleep(0.1)

    def __exit__(self, *exc):
        if self.fh is None:
            return
        try:
            if self.held:
                _unlock(self.fh)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                self.fh.close()


def update_state(fn):
    """Relee el estado BAJO el bloqueo, aplica fn y guarda: dos procesos no se pisan.

    Before: STATE y LOCK configurados; ``fn(st)`` muta el dict.
    During: toma el bloqueo, relee, aplica fn y guarda de forma atomica.
    After: el bloqueo se libera siempre; sin bloqueo o ante I/O fallido lanza
        ``StateNotSavedError`` y conserva el fichero anterior.
    """
    _require_configured()
    with _Lock(LOCK) as lock:
        if not lock.held:
            raise StateNotSavedError(STATE, "bloqueo no obtenido")
        try:
            st = _read_state()
        except OSError as exc:
            raise StateNotSavedError(STATE, f"lectura fallida: {exc}") from exc
        fn(st)
        try:
            save_state(st)
        except OSError as exc:
            raise StateNotSavedError(STATE, f"sustitucion fallida: {exc}") from exc


class HelperError(Exception):
    """send_with_ledger.py (junto a este fichero) no se pudo cargar o no define lo esperado."""


def _helper():
    """Carga una vez send_with_ledger.py POR RUTA, junto a este fichero (nunca del ops-dir).

    Before: ``send_with_ledger.py`` existe junto a este fichero.
    During: lo carga con importlib y comprueba que define VALID_RESULTADOS y FIXED_KEYS.
    After: devuelve el modulo (cacheado); HelperError con la causa si falla.
    """
    global _HELPER
    if _HELPER is None:
        try:
            spec = importlib.util.spec_from_file_location(
                "send_with_ledger_ca", _HELPER_PATH
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.VALID_RESULTADOS  # noqa: B018 - comprueba que el nombre existe
            mod.FIXED_KEYS  # noqa: B018
        except Exception as exc:
            raise HelperError(
                f"no se pudo cargar {_HELPER_PATH.name}: {type(exc).__name__}: {exc}"
            ) from exc
        _HELPER = mod
    return _HELPER


def _redact_secrets(text):
    """Aplica en orden todos los patrones de secretos de la lista cerrada.

    Before: ``text`` es un str y ``_SECRET_PATTERNS`` contiene regex compiladas.
    During: sustituye cada coincidencia por ``<secreto>`` en el orden declarado.
    After: devuelve el texto con los secretos reconocidos ocultos; no recorta ni normaliza.
    """
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<secreto>", text)
    return text


def redact(text):
    """Redacta un texto libre antes de que salga por el toast o el ledger (D21), idempotente.

    Before: ``text`` es cualquier valor (se convierte con str).
    During: sustituye UUID de hilo (``mcp:<uuid>``), UUID sueltos y rutas (Windows en cualquier
        forma/capitalizacion, ``\\\\?\\``, UNC y /home, /Users), mas la lista cerrada de secretos
        Authorization/Bearer, token con espacio, api-key/api_key/apikey y prefijos ghp_/gho_/ghu_/
        ghs_/ghr_/github_pat_/sk-. En las formas separadas por espacio el valor debe contener un
        digito (solo token y api-key/apikey separados por espacio; Bearer no usa esta condicion):
        se midieron como falsos positivos ``token validation failed in step 3``, ``token
        verification pending``, ``token expiration soon`` y ``apikey rotation scheduled``; queda
        como falso negativo medido un valor solo de letras tras espacio. Las formas fuera de esta
        lista quedan como limite medido. Las rutas UNC y con unidad se redactan solo hasta el
        primer espacio: la cola visible es un limite medido; ``//server/share`` con barras
        normales tampoco se cubre. Tambien se midieron las sobre-redacciones ``Bearer
        authentication failed``, ``token 2026-11-06`` y ``Bearer 2026-11-06``. DESPUES acota a
        TEXT_LIMIT caracteres y revalida el sufijo para conservar idempotencia.
    After: devuelve un str de como mucho TEXT_LIMIT caracteres; para los SECRETOS reconocidos,
        redact(redact(x)) == redact(x). Las rutas pegadas pueden cambiar al aplicar dos veces.
    """
    out = _RE_THREAD.sub("mcp:<hilo>", str(text))
    out = _RE_UUID.sub("<uuid>", out)
    out = _RE_UNCPATH.sub("<ruta>", out)
    out = _RE_WINPATH.sub("<ruta>", out)
    out = _RE_HOMEPATH.sub("<ruta>", out)
    out = _redact_secrets(out)
    if len(out) > TEXT_LIMIT:
        out = out[: TEXT_LIMIT - 3] + "..."
        out = _redact_secrets(out)
        if len(out) > TEXT_LIMIT:
            out = out[: TEXT_LIMIT - 3] + "..."
    return out


def redact_telegram(text):
    """Redacta texto para Telegram con un límite independiente de 1000 caracteres.

    Before: ``text`` es material libre que puede contener rutas, identificadores o secretos.
    During: aplica la misma transformación de secretos que ``redact`` y recorta al límite del
        canal, sin consultar ni modificar ``TEXT_LIMIT``.
    After: devuelve texto seguro de como máximo ``TELEGRAM_TEXT_LIMIT`` caracteres.
    """
    out = _RE_THREAD.sub(
        lambda match: match.group(0).split(":", 1)[0] + ":<hilo>", str(text)
    )
    out = _RE_UUID.sub("<" + "uuid>", out)
    out = _RE_UNCPATH.sub("<ruta>", out)
    out = _RE_WINPATH.sub("<ruta>", out)
    out = _RE_HOMEPATH.sub("<ruta>", out)
    out = _redact_secrets(out)
    if len(out) > TELEGRAM_TEXT_LIMIT:
        out = out[: TELEGRAM_TEXT_LIMIT - 3] + "..."
        out = _redact_secrets(out)
        if len(out) > TELEGRAM_TEXT_LIMIT:
            out = out[: TELEGRAM_TEXT_LIMIT - 3] + "..."
    return out


def tag_for_toast(key):
    """Deriva un Tag estable y no colisionante para la clave cruda del aviso.

    Before: ``key`` es la clave del estado que identifica una causa.
    During: reserva ``flight-`` para Tags derivados y usa SHA-256 de la clave
        cruda cuando aparece ese prefijo o ``redact`` la transforma; las demas
        claves de hasta 64 caracteres no transformadas se conservan.
    After: la funcion aplica redact a la clave cruda SIEMPRE y su salida NO es
        idempotente, asi que publicacion y retirada deben derivar el Tag de la
        MISMA clave cruda y nunca aplicar tag_for_toast sobre un Tag ya derivado.
    """
    raw = str(key)
    clean = redact(raw)
    if not raw.startswith("flight-") and clean == raw and len(raw) <= 64:
        return raw
    return "flight-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:57]


def ledger_append(row):
    """Anade una fila JSON al ledger bajo su propio bloqueo del SO (crea el fichero).

    Before: LEDGER y LEDGER_LOCK configurados; ``row`` serializable.
    During: redacta los campos libres (what, nota, error), toma ``comms_ledger.oslock``
        y, aunque el libro degrade sin bloqueo, repara un final sin salto de linea y escribe UNA
        linea con un solo write. LIMITE declarado: ``send_with_ledger.cmd_record`` (no se toca)
        anade al mismo ledger SIN este bloqueo, asi que entre ambos escritores sigue habiendo carrera.
    After: el ledger termina en salto de linea; un fallo del libro se propaga al llamador,
        pero no convierte el libro en un escritor fail-closed como el estado.
    """
    _require_configured()
    clean = {
        k: (redact(v) if k in _FREE_FIELDS and isinstance(v, str) else v)
        for k, v in row.items()
    }
    data = (json.dumps(clean, ensure_ascii=False) + "\n").encode("utf-8")
    with _Lock(LEDGER_LOCK), open(LEDGER, "a+b") as fh:
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                data = b"\n" + data
        fh.write(data)


def _ledger_row(a, resultado, nota, error=""):
    """Construye una fila propia con nueve claves fijas y un identificador nuevo.

    Before: los argumentos son valores serializables y OWN_PREFIX esta configurado.
    During: obtiene la hora local, fija campos de compatibilidad y genera un UUID bajo comms_alert:.
    After: devuelve un dict con exactamente nueve claves; no escribe ni modifica estado.
    """
    return {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "by": "comms_alert",
        "a": a,
        "modo": "",
        "resultado": resultado,
        "error": error,
        "providerInstanceId": "",
        "mensaje_id": f"{OWN_PREFIX}{uuid.uuid4()}",
        "nota": nota,
    }


def _nota(level, why, rc, what):
    """Formatea una causa de aviso para el campo nota del ledger.

    Before: los cuatro argumentos representan nivel, motivo, rc y descripcion.
    During: los interpola en el orden contractual y separa componentes con puntuacion fija.
    After: devuelve el str interpolado tal cual; no sanea saltos de linea de los argumentos ni
        hace I/O adicional.
    """
    return f"nivel={level}; motivo={why}; rc={rc}; {what}"


def _niveles_escritorio():
    """Lee los niveles habilitados para el canal de escritorio.

    Before: ``STATE`` esta configurado y puede no existir el fichero de opciones.
    During: lee ``avisos_escritorio.json`` y valida la lista contra ``LEVELS``.
    After: devuelve una tupla de niveles efectivos y un diagnostico opcional; ante cualquier
        formato invalido conserva todos los niveles para no silenciar avisos por accidente.
    """
    ruta = STATE.parent / "avisos_escritorio.json"
    niveles_defecto = tuple(LEVELS)
    if not ruta.exists():
        return niveles_defecto, None
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
        niveles = datos["niveles_escritorio"]
        if (
            not isinstance(niveles, list)
            or not niveles
            or any(nivel not in LEVELS for nivel in niveles)
        ):
            raise ValueError("niveles_escritorio debe ser una lista no vacia de LEVELS")
        return tuple(niveles), None
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return niveles_defecto, f"avisos_escritorio.json invalido: {exc}"


def _powershell_exe():
    """Resuelve el ejecutable PowerShell desde override o SYSTEMROOT.

    Before: el entorno puede contener FLIGHT_POWERSHELL_EXE, SYSTEMROOT o ninguno.
    During: prioriza el override; si falta, compone la ruta Windows bajo SYSTEMROOT.
    After: devuelve un Path candidato o None si SYSTEMROOT falta; no valida ni ejecuta.
    """
    override = os.environ.get("FLIGHT_POWERSHELL_EXE")
    if override:
        return Path(override)
    root = os.environ.get("SYSTEMROOT")
    if not root:
        return None
    return Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def _valid_session_code(value):
    """Valida un codigo corto seguro para usarlo en el titulo del aviso.

    Before: value puede ser ausente, de cualquier tipo o contener caracteres no permitidos.
    During: convierte a texto solo para validar y aplica SESSION_CODE_RE.fullmatch.
    After: devuelve el texto convertido si coincide; devuelve None si falta o es invalido.
    """
    return str(value) if value and SESSION_CODE_RE.fullmatch(str(value)) else None


def session_open_uri():
    """Construye el enlace de sesión básico si el entorno aporta ambos identificadores."""
    environment_id = os.environ.get(ENVIRONMENT_ID_ENV) or os.environ.get(
        "FLIGHT_ENVIRONMENT_ID"
    )
    thread_id = os.environ.get(THREAD_ID_ENV) or os.environ.get("FLIGHT_THREAD_ID")
    if not environment_id or not thread_id:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", environment_id) or not re.fullmatch(
        r"[A-Za-z0-9._-]+", thread_id
    ):
        return None
    return f"t3code://threads/{environment_id}/mcp:{thread_id}"


def _telegram_hash(value):
    """Calcula un digest corto de una fuente de identidad serializable.

    Before: ``value`` es un roster o registry ya cargado.
    During: serializa de forma determinista y hashea en memoria.
    After: devuelve solo los primeros doce caracteres hexadecimales del digest.
    """
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _identity_rows(source, *, registry=False):
    """Extrae filas de identidad de roster o registry sin completar valores ausentes.

    Before: ``source`` es un objeto JSON ya parseado.
    During: recorre ``active_roles`` o ``sessions`` y acepta ambas grafías de hilo.
    After: devuelve pares de identidad estructurados para el resolver fail-closed.
    """
    if not isinstance(source, dict):
        return []
    if registry:
        values = source.get("sessions")
        if not isinstance(values, list):
            return []
        iterable = [(None, item) for item in values]
    else:
        values = source.get("active_roles")
        if not isinstance(values, dict):
            return []
        iterable = list(values.items())
    rows = []
    for role_name, item in iterable:
        if not isinstance(item, dict):
            continue
        thread = item.get("threadId") or item.get("thread_id")
        code = item.get("session_code") or item.get("code")
        role = item.get("role") or role_name
        if isinstance(thread, str) and isinstance(code, str) and isinstance(role, str):
            rows.append({"thread_id": thread, "code": code, "role": role})
    return rows


def resolve_sender(thread_id, roster, registry):
    """Resuelve de forma fail-closed la identidad del hilo que origina el envío.

    Before: ``thread_id`` es el hilo observado y ``roster``/``registry`` son fuentes JSON.
    During: da precedencia al roster, contrasta coincidencias del registry y rechaza ausencias,
        duplicados, conflictos o fuentes ilegibles.
    After: devuelve un mapping inmutable con identidad y hashes de fuentes; los fallos usan
        ``estado = sesion no registrada`` y nunca inventan un remitente.
    """
    safe_thread = thread_id if isinstance(thread_id, str) and thread_id else None
    roster_rows = [
        {**row, "role": _ROLE_NORMALIZATION.get(row["role"], row["role"])}
        for row in _identity_rows(roster)
    ]
    registry_rows = [
        {**row, "role": _ROLE_NORMALIZATION.get(row["role"], row["role"])}
        for row in _identity_rows(registry, registry=True)
    ]
    sources_valid = (
        isinstance(roster, dict)
        and isinstance(roster.get("active_roles"), dict)
        and isinstance(registry, dict)
        and isinstance(registry.get("sessions"), list)
    )
    roster_matches = [row for row in roster_rows if row["thread_id"] == safe_thread]
    registry_matches = [row for row in registry_rows if row["thread_id"] == safe_thread]
    invalid = (
        safe_thread is None
        or not sources_valid
        or len(roster_matches) > 1
        or len(registry_matches) > 1
        or (
            len(roster_matches) == 1
            and len(registry_matches) == 1
            and roster_matches[0] != registry_matches[0]
        )
        or (not roster_rows and not registry_rows)
    )
    if invalid or (not roster_matches and not registry_matches):
        return MappingProxyType(
            {
                "code": "",
                "role": "",
                "thread_id": safe_thread or "",
                "estado": "sesion no registrada",
                "roster_sha12": _telegram_hash(roster),
                "registry_sha12": _telegram_hash(registry),
            }
        )
    row = roster_matches[0] if roster_matches else registry_matches[0]
    return MappingProxyType(
        {
            **row,
            "estado": "resuelta",
            "roster_sha12": _telegram_hash(roster),
            "registry_sha12": _telegram_hash(registry),
        }
    )


def _load_identity_sources():
    """Carga roster y registry desde rutas declaradas por el entorno del vuelo.

    Before: las rutas opcionales provienen de variables del proceso.
    During: lee ambas fuentes solo para modos que necesitan identidad de Telegram.
    After: devuelve dos objetos JSON o eleva ``TelegramConfigError`` sin sus valores.
    """
    roster_raw = os.environ.get("FLIGHT_ROSTER_PATH")
    registry_raw = os.environ.get("SESSION_REGISTRY_PATH")
    if not roster_raw or not registry_raw:
        raise TelegramConfigError("sesion no registrada")
    try:
        return _read_json(Path(roster_raw)), _read_json(Path(registry_raw))
    except TelegramConfigError as exc:
        raise TelegramConfigError("sesion no registrada") from exc


def _urllib_telegram_transport(
    *,
    token,
    chat_id,
    text,
    reply_markup=None,
    timeout=TELEGRAM_TIMEOUT_S,
    silent=False,
    **_kwargs,
):
    """Envía un ``sendMessage`` mediante urllib sin escribir la URL en diagnósticos.

    Before: token y chat id proceden de configuración activada y ``text`` ya está redactado.
    During: construye el POST HTTPS y parsea la respuesta JSON del Bot API.
    After: devuelve el objeto JSON del servicio; los errores de transporte se propagan para
        que ``notify_telegram`` los convierta en un fallo seguro.
    """
    base = f"https://api.telegram.org/bot{urllib_parse.quote(token, safe=':_-')}"
    payload = {"chat_id": chat_id, "text": text, "disable_notification": silent}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib_request.Request(  # noqa: S310 - esquema HTTPS fijado abajo
        base + "/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib_request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - HTTPS Bot API
        raw = response.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise TelegramConfigError("respuesta Telegram ilegible") from exc


_telegram_transport = _urllib_telegram_transport


def _telegram_sleep(seconds):
    """Duerme entre intentos mediante una función aislada para pruebas deterministas.

    Before: ``seconds`` es el retroceso calculado por el reintento.
    During: delega en el reloj real del proceso.
    After: el proceso queda pausado el intervalo solicitado.
    """
    time.sleep(seconds)


def _retry_after(response):
    """Extrae ``retry_after`` de una respuesta Bot API sin devolver su contenido crudo.

    Before: ``response`` es la respuesta normalizada del transporte.
    During: inspecciona únicamente ``parameters.retry_after`` y descarta tipos inválidos.
    After: devuelve un número no negativo o ``None``.
    """
    if not isinstance(response, dict):
        return None
    parameters = response.get("parameters")
    value = parameters.get("retry_after") if isinstance(parameters, dict) else None
    return value if isinstance(value, (int, float)) and value >= 0 else None


def _write_json_atomic(path, data):
    """Escribe un JSON con temporal por proceso y ``os.replace``.

    Before: ``path`` pertenece al ops-dir y ``data`` es serializable.
    During: escribe un temporal UTF-8 y lo sustituye de forma atómica.
    After: ``path`` contiene el documento completo o el temporal se limpia ante error.
    """
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=1),
            encoding="utf-8",
            newline="\n",
        )
        _replace_with_retries(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _channel_state_path():
    """Devuelve la ruta del estado del canal dentro del ops-dir.

    Before: ``configure`` ha fijado el estado operativo.
    During: deriva el nombre cerrado de estado sin consultar configuración externa.
    After: devuelve ``telegram_canal_estado.json`` bajo el ops-dir.
    """
    _require_configured()
    return STATE.parent / TELEGRAM_STATE_NAME


def _load_channel_state():
    """Lee el estado del canal, tratando JSON ilegible como estado vacío.

    Before: el ops-dir está configurado y el fichero puede faltar o estar corrupto.
    During: parsea el documento sin propagar secretos ni errores de formato.
    After: devuelve un mapping válido o ``{}`` para que el estado se reconstruya.
    """
    path = _channel_state_path()
    try:
        data = _read_json_document(path)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_channel_result(ok):
    """Registra una sola tentativa lógica de envío bajo el lock del estado.

    Before: ``ok`` representa el resultado agregado tras agotar los reintentos.
    During: si no hay lock o falla la lectura, lanza ``StateNotSavedError`` sin sobrescribir.
    During: actualiza contador consecutivo y persiste con temporal atómico bajo ``LOCK``.
    After: devuelve el estado normalizado y si acaba de cruzarse el umbral ROTO.
    """
    path = _channel_state_path()
    with _Lock(LOCK) as lock:
        if not lock.held:
            raise StateNotSavedError(path, "bloqueo no obtenido")
        try:
            data = _read_json_document(path)
        except OSError as exc:
            raise StateNotSavedError(path, f"lectura fallida: {exc}") from exc
        try:
            previous = int(data.get("fallos_consecutivos", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            previous = 0
        if ok:
            data["fallos_consecutivos"] = 0
            data["ultimo_ok"] = time.time()
        else:
            data["fallos_consecutivos"] = previous + 1
            data["ultimo_fallo"] = time.time()
        data["estado"] = (
            "ACTIVO" if data["fallos_consecutivos"] < TELEGRAM_FAIL_LIMIT else "ROTO"
        )
        try:
            _write_json_atomic(path, data)
        except OSError as exc:
            raise StateNotSavedError(path, f"sustitucion fallida: {exc}") from exc
    broken = not ok and previous < TELEGRAM_FAIL_LIMIT <= data["fallos_consecutivos"]
    return data, broken


def _config_status(config, state):
    """Deriva uno de los cuatro estados contractuales del canal.

    Before: ``config`` y ``state`` son mappings normalizados del canal.
    During: aplica enabled, credencial, allowlist y el umbral de fallos consecutivos.
    After: devuelve ACTIVO, APAGADO_DECLARADO, NO_MEDIDO o ROTO.
    """
    if not config.get("enabled", True):
        return "APAGADO_DECLARADO"
    if not config.get("token") or not config.get("chat_ids"):
        return "NO_MEDIDO"
    try:
        failures = int(state.get("fallos_consecutivos", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        failures = TELEGRAM_FAIL_LIMIT
    if failures >= TELEGRAM_FAIL_LIMIT:
        return "ROTO"
    return "ACTIVO"


def telegram_channel_status(ops_dir=None):
    """Devuelve el estado visible del canal, sin leer configuración si no hay marcador.

    Before: el ops-dir es el actual o el argumento indicado.
    During: comprueba primero el marcador y después carga credencial/allowlist y racha.
    After: devuelve ``None`` sin marcador, o uno de ACTIVO, APAGADO_DECLARADO, NO_MEDIDO y ROTO.
    """
    if ops_dir is not None:
        configure(ops_dir)
    if not telegram_activation_present():
        return None
    try:
        config = _load_telegram_config()
    except TelegramConfigError:
        return "NO_MEDIDO"
    return _config_status(config, _load_channel_state())


get_telegram_channel_status = telegram_channel_status


def _append_sent_record(message_id, sender, *, expires_at=None):
    """Añade un recibo mínimo del envío y poda entradas caducadas o antiguas.

    Before: ``sender`` contiene la identidad resuelta y ``message_id`` es seguro.
    During: sin lock o ante lectura/escritura fallida lanza ``StateNotSavedError``.
    During: filtra retención y añade el recibo bajo su lock con escritura atómica.
    After: ``telegram_enviados.jsonl`` conserva solo filas dentro de la retención.
    """
    path = STATE.parent / TELEGRAM_SENT_NAME
    with _Lock(STATE.parent / "telegram_enviados.oslock") as lock:
        if not lock.held:
            raise StateNotSavedError(path, "bloqueo no obtenido")
        now = time.time()
        rows = []
        try:
            raw = _with_permission_retries(lambda: path.read_text(encoding="utf-8"))
            rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        except FileNotFoundError:
            rows = []
        except OSError as exc:
            raise StateNotSavedError(path, f"lectura fallida: {exc}") from exc
        except (ValueError, RecursionError):
            rows = []
        kept = []
        for row in rows:
            try:
                stamp = float(row.get("_epoch", 0))
            except (TypeError, ValueError):
                stamp = 0
            if now - stamp <= 72 * 60 * 60 and (
                not row.get("expires_epoch") or row["expires_epoch"] > now
            ):
                kept.append(row)
        kept.append(
            {
                "message_id": str(message_id),
                "thread_id": sender.get("thread_id", ""),
                "code": sender.get("code", ""),
                "roster_sha12": sender.get("roster_sha12", ""),
                "fecha": datetime.now().isoformat(timespec="seconds"),
                "_epoch": now,
                **({"expires_epoch": expires_at} if expires_at else {}),
            }
        )
        try:
            _write_json_lines_atomic(path, kept)
        except OSError as exc:
            raise StateNotSavedError(path, f"sustitucion fallida: {exc}") from exc


def _write_json_lines_atomic(path, rows):
    """Persiste JSONL temporalmente para que un recibo no quede partido.

    Before: ``rows`` contiene únicamente objetos JSON serializables.
    During: materializa el JSONL en un temporal y usa ``os.replace``.
    After: el fichero destino es completo o el temporal se elimina ante I/O fallido.
    """
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
            newline="\n",
        )
        _replace_with_retries(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def redact_literal_first(text, *, preserve_literal=False):
    """Redacta un texto libre o conserva el literal explicito de un emisor GO.

    Before: ``text`` puede ser cualquier valor; ``preserve_literal`` indica si el llamador conoce que el valor completo es la frase literal de un GO.
    During: con ``False`` aplica ``redact`` completo; con ``True`` conserva el texto salvo los
        secretos de la lista cerrada, normaliza CR/LF a espacios y recorta a ``TEXT_LIMIT``. El
        llamador GO no pre-redacta.
    After: devuelve texto seguro de como mucho ``TEXT_LIMIT`` caracteres.
    """
    raw = str(text)
    if not preserve_literal:
        return redact(raw)
    value = _redact_secrets(raw)
    value = value.replace("\r", " ").replace("\n", " ")
    return value if len(value) <= TEXT_LIMIT else value[: TEXT_LIMIT - 3] + "..."


def _authority_phrase(text):
    """Comprueba best-effort si un campo contiene una frase de autoridad versionada.

    Before: ``text`` es uno de los campos libres de una pregunta.
    During: prueba las expresiones compiladas de ``AUTHORITY_PHRASE_PATTERNS``.
    After: devuelve ``True`` si aparece una frase reservada y ``False`` en otro caso.
    """
    raw = str(text or "")
    return any(pattern.search(raw) for pattern in AUTHORITY_PHRASE_PATTERNS)


def _send_one_telegram(
    config, chat_id, text, reply_markup, *, transport, sleep_fn, silent=False
):
    """Envía a un chat con reintentos acotados y respeto de ``retry_after``.

    Before: ``config`` contiene el token validado y ``text`` está redactado.
    During: invoca el transporte inyectable hasta el límite y retrocede ante 429 o error.
    After: devuelve éxito, ``message_id`` y error seguro sin propagar credenciales.
    """
    delay = 1.0
    last_error = "fallo de transporte"
    for attempt in range(TELEGRAM_RETRY_LIMIT):
        try:
            try:
                response = transport(
                    token=config["token"],
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    timeout=TELEGRAM_TIMEOUT_S,
                    **({"silent": True} if silent else {}),
                )
            except TypeError:
                response = transport(
                    config["token"],
                    chat_id,
                    text,
                    reply_markup,
                    TELEGRAM_TIMEOUT_S,
                )
            if isinstance(response, dict) and response.get("ok") is True:
                result = response.get("result")
                message_id = (
                    result.get("message_id") if isinstance(result, dict) else None
                )
                return True, message_id, ""
            retry_after = _retry_after(response)
            if retry_after is not None and attempt + 1 < TELEGRAM_RETRY_LIMIT:
                sleep_fn(max(delay, float(retry_after)))
                delay *= 2
                continue
            last_error = "respuesta Telegram no valida"
        except (urllib_error.URLError, TimeoutError, OSError, TelegramConfigError):
            last_error = "fallo de transporte"
        except Exception:
            last_error = "fallo de transporte"
        if attempt + 1 < TELEGRAM_RETRY_LIMIT:
            sleep_fn(delay)
            delay *= 2
    return False, None, last_error


def notify_telegram(
    text,
    *,
    level="URGENTE",
    question_type="",
    reply_markup=None,
    sender=None,
    transport=None,
    sleep_fn=None,
    record=True,
    expires_at=None,
    silent=False,
):
    """Envía una notificación Telegram fail-soft y registra el resultado del canal.

    Before: el marcador activa una configuración válida y ``text`` describe el aviso o pregunta.
    During: carga la allowlist, intenta cada chat con reintentos propios y anota una única racha
        por envío lógico; el transporte es inyectable y el predicado de Telegram no toca el toast.
    After: devuelve un dict seguro con ``ok``, ids y error redactado; nunca propaga el token ni
        deja que un fallo de persistencia corte los chats restantes.
    """
    try:
        config = _load_telegram_config()
    except TelegramInactiveError:
        return {
            "ok": False,
            "inactive": True,
            "message_ids": [],
            "envios": [],
            "error": "canal no activado",
        }
    except TelegramConfigError as exc:
        return {
            "ok": False,
            "inactive": False,
            "message_ids": [],
            "envios": [],
            "error": str(exc),
        }
    if not config["enabled"] or not config["chat_ids"]:
        return {
            "ok": False,
            "inactive": False,
            "message_ids": [],
            "envios": [],
            "error": "canal no disponible",
        }
    sender = sender or MappingProxyType(
        {"thread_id": "", "code": "", "roster_sha12": ""}
    )
    transport = transport or TELEGRAM_TRANSPORT or _telegram_transport
    sleep_fn = sleep_fn or _telegram_sleep
    safe_text = redact_telegram(text)
    message_ids = []
    envios = []
    errors = []
    for chat_id in config["chat_ids"]:
        ok, message_id, error = _send_one_telegram(
            config,
            chat_id,
            safe_text,
            reply_markup,
            transport=transport,
            sleep_fn=sleep_fn,
            silent=silent,
        )
        if ok:
            message_ids.append(message_id)
            envios.append(
                {"chat_sha": _telegram_hash(chat_id), "message_id": message_id}
            )
            if record:
                try:
                    _append_sent_record(message_id, sender, expires_at=expires_at)
                except StateNotSavedError as exc:
                    print(f"telegram: recibo no guardado: {exc}", file=sys.stderr)
        else:
            errors.append(error)
    ok = bool(message_ids) and not errors
    try:
        state, broken = _record_channel_result(ok)
    except StateNotSavedError as exc:
        print(f"telegram: estado de canal no guardado: {exc}", file=sys.stderr)
        state = _load_channel_state()
        broken = False
    if broken:
        event(
            "telegram-canal-roto",
            "URGENTE",
            None,
            "El canal Telegram está roto; el toast sigue activo",
            True,
            False,
            owner="comms",
            _skip_telegram=True,
        )
    return {
        "ok": ok,
        "inactive": False,
        "message_ids": message_ids,
        "envios": envios,
        "error": "; ".join(errors) if errors else "",
        "state": state,
        "broken": broken,
        "record": record,
    }


def _question_state():
    """Lee el almacén de preguntas pendientes del ops-dir.

    Before: el estado operativo está configurado.
    During: abre el documento cerrado y tolera ausencia o corrupción.
    After: devuelve el mapping de preguntas o ``{}``.
    """
    path = STATE.parent / TELEGRAM_QUESTIONS_NAME
    try:
        data = _read_json_document(path)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_question(question_id, question):
    """Guarda una pregunta bajo el lock del estado del canal.

    Before: ``question_id`` y ``question`` ya fueron validados y redactados.
    During: sin lock o ante I/O fallido lanza ``StateNotSavedError`` y conserva el documento.
    During: combina el mapping existente y persiste con el temporal atómico.
    After: la pregunta queda disponible como ``pending`` en el ops-dir.
    """
    path = STATE.parent / TELEGRAM_QUESTIONS_NAME
    with _Lock(LOCK) as lock:
        if not lock.held:
            raise StateNotSavedError(path, "bloqueo no obtenido")
        try:
            questions = _read_json_document(path)
        except OSError as exc:
            raise StateNotSavedError(path, f"lectura fallida: {exc}") from exc
        questions[question_id] = question
        try:
            _write_json_atomic(path, questions)
        except OSError as exc:
            raise StateNotSavedError(path, f"sustitucion fallida: {exc}") from exc


def _load_sender_for_cli():
    """Resuelve el remitente del entorno actual o eleva un rechazo seguro.

    Before: el entorno declara el hilo y las rutas de identidad del vuelo.
    During: carga roster y registry y aplica ``resolve_sender`` fail-closed.
    After: devuelve la identidad inmutable o eleva ``TelegramConfigError`` sin datos crudos.
    """
    thread_id = os.environ.get(THREAD_ID_ENV)
    if not thread_id:
        raise TelegramConfigError("sesion no registrada")
    roster, registry = _load_identity_sources()
    sender = resolve_sender(thread_id, roster, registry)
    if sender["estado"] != "resuelta":
        raise TelegramConfigError("sesion no registrada")
    return sender


def _validate_question_fields(args):  # noqa: C901 - validation keeps C-8 boundaries together
    """Valida la plantilla C-8 y devuelve opciones estructuradas o un error de negocio.

    Before: ``args`` contiene solo opciones nominales del parser.
    During: comprueba tipo, caducidad, opciones, autoridad y límite del mensaje.
    After: devuelve la pregunta normalizada o una causa segura de rc dos.
    """
    required = (
        args.tipo,
        args.que_pasa,
        args.decision,
        args.al_caducar,
        args.efecto,
        args.caduca,
    )
    if any(value is None or not str(value).strip() for value in required):
        return None, "falta un campo obligatorio"
    if args.tipo not in TELEGRAM_TYPES:
        return None, "tipo de consulta no permitido"
    if args.al_caducar not in TELEGRAM_EXPIRY_CHOICES:
        return None, "al-caducar no permitido"
    if not re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", str(args.caduca)):
        return None, "caduca debe tener formato HH:MM"
    options = args.opcion or []
    if not 2 <= len(options) <= 4:
        return None, "se requieren entre 2 y 4 opciones"
    parsed = []
    for option in options:
        if option.count("|") != 1:
            return None, "cada opción debe tener formato etiqueta|consecuencia"
        label, consequence = option.split("|", 1)
        if not label.strip() or not consequence.strip():
            return None, "cada opción debe tener etiqueta y consecuencia"
        parsed.append((label.strip(), consequence.strip()))
    recommended = args.recomendada or []
    if len(recommended) > 1:
        return None, "--recomendada no puede repetirse"
    if recommended:
        try:
            position = int(recommended[0])
        except (TypeError, ValueError):
            return None, "--recomendada fuera de rango"
        if not 1 <= position <= len(parsed):
            return None, "--recomendada fuera de rango"
    free = [args.que_pasa, args.decision, args.efecto]
    free.extend(value for pair in parsed for value in pair)
    if any(_authority_phrase(value) for value in free):
        return None, f"frase de autoridad no permitida ({AUTHORITY_PHRASES_VERSION})"
    question = {
        "tipo": args.tipo,
        "que_pasa": str(args.que_pasa),
        "decision": str(args.decision),
        "al_caducar": args.al_caducar,
        "efecto": str(args.efecto),
        "opciones": parsed,
        "recomendada": int(recommended[0]) if recommended else None,
        "caduca": args.caduca,
    }
    rendered = json.dumps(question, ensure_ascii=False)
    if len(rendered) > TELEGRAM_TEXT_LIMIT:
        return None, "mensaje supera el límite del canal"
    return question, None


def _question_message(question, sender, question_id):
    """Renderiza una pregunta validada con identidad y botones InlineKeyboard.

    Before: ``question`` y ``sender`` ya pasaron sus validaciones fail-closed.
    During: compone el texto redactado y un callback por opción.
    After: devuelve texto de canal y teclado con callbacks acotados.
    """
    options = "\n".join(
        f"{index}. {label}: {consequence}"
        for index, (label, consequence) in enumerate(question["opciones"], 1)
    )
    text = (
        f"CONSULTA #{question_id[:4]} | {question['tipo']}\n"
        f"De: {sender['code']} ({sender['role']})\n"
        f"Qué pasa: {question['que_pasa']}\n"
        f"Decisión: {question['decision']}\n"
        f"Al caducar: {question['al_caducar']}\n"
        f"Efecto: {question['efecto']}\n{options}"
    )
    buttons = [
        [{"text": label, "callback_data": f"q1:{question_id}:{index}"}]
        for index, (label, _consequence) in enumerate(question["opciones"], 1)
    ]
    return redact_telegram(text), {"inline_keyboard": buttons}


def ask_question(args):
    """Valida y envía una consulta C-8, dejando su pregunta en estado pending.

    Before: ``args`` procede del parser nominal de ``--ask`` y el canal está activado.
    During: valida campos, resuelve identidad, persiste pending y usa el transporte inyectable.
    After: devuelve 0 solo si mensaje y pregunta quedan procesados; devuelve 2 ante un fallo
        de negocio, transporte o persistencia.
    """
    if not telegram_activation_present():
        print("canal no activado", file=sys.stderr)
        return 2
    question, reason = _validate_question_fields(args)
    if reason:
        print(reason, file=sys.stderr)
        return 2
    try:
        sender = _load_sender_for_cli()
        _load_telegram_config()
    except TelegramConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    question_id = secrets.token_hex(16)
    text, markup = _question_message(question, sender, question_id)
    expires_epoch = time.time() + 3600
    result = notify_telegram(
        text,
        question_type=args.tipo,
        reply_markup=markup,
        sender=sender,
        expires_at=expires_epoch,
    )
    if not result["ok"]:
        print(result["error"] or "envío Telegram fallido", file=sys.stderr)
        return 2
    safe_question = {
        **question,
        "que_pasa": redact_telegram(question["que_pasa"]),
        "decision": redact_telegram(question["decision"]),
        "efecto": redact_telegram(question["efecto"]),
        "opciones": [
            (redact_telegram(label), redact_telegram(consequence))
            for label, consequence in question["opciones"]
        ],
    }
    ask_key = getattr(args, "ask", None)
    try:
        _save_question(
            question_id,
            {
                **safe_question,
                "id": question_id,
                "estado": "pending",
                "expires_epoch": expires_epoch,
                **({"clave": ask_key} if ask_key is not None else {}),
                "mensajes": result.get("envios", []),
            },
        )
    except StateNotSavedError as exc:
        print(f"la respuesta no se reconocera: {exc}", file=sys.stderr)
        return 2
    return 0


def confirmar_question(args):
    """Valida y envía la confirmación C-10, excluyendo push y GO de relevo.

    Before: ``args`` contiene la orden y sus tres campos libres.
    During: exige activación, ``c10_enabled`` e identidad, bloquea frases de autoridad y envía
        exactamente los botones contractuales con caducidad fija de quince minutos.
    After: devuelve 0 tras registrar una pregunta pending o 2 ante rechazo, transporte o I/O.
    """
    if not telegram_activation_present():
        print("canal no activado", file=sys.stderr)
        return 2
    fields = (args.orden, args.alcance, args.regla, args.no_incluye)
    if any(value is None or not str(value).strip() for value in fields):
        print("falta un campo obligatorio", file=sys.stderr)
        return 2
    if any(_authority_phrase(value) for value in fields):
        print("frase de autoridad no permitida", file=sys.stderr)
        return 2
    try:
        config = _load_telegram_config()
        if not config["c10_enabled"]:
            print("c10_enabled=false", file=sys.stderr)
            return 2
        sender = _load_sender_for_cli()
    except TelegramConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    question_id = str(args.confirmar)
    confirmar_key = getattr(args, "confirmar", None)
    if len(f"q1:{question_id}:1".encode()) > 64:
        print("id de pregunta demasiado largo", file=sys.stderr)
        return 2
    if question_id in _question_state():
        print("id de pregunta ya existe", file=sys.stderr)
        return 2
    question = {
        "id": question_id,
        "tipo": "orden_autoridad",
        "orden": str(args.orden),
        "alcance": str(args.alcance),
        "regla": str(args.regla),
        "no_incluye": str(args.no_incluye),
        "estado": "pending",
        "expires_epoch": time.time() + 15 * 60,
    }
    text = redact_telegram(
        f"ORDEN #{question_id}\nDe: {sender['code']} ({sender['role']})\n"
        f"Orden: {args.orden}\nAlcance: {args.alcance}\nRegla: {args.regla}\n"
        f"No incluye: {args.no_incluye}"
    )
    markup = {
        "inline_keyboard": [
            [
                {
                    "text": f"CONFIRMO #q{question_id}",
                    "callback_data": f"q1:{question_id}:1",
                },
                {"text": "NO", "callback_data": f"q1:{question_id}:0"},
            ]
        ]
    }
    result = notify_telegram(
        text,
        question_type="orden_autoridad",
        reply_markup=markup,
        sender=sender,
        expires_at=question["expires_epoch"],
    )
    if not result["ok"]:
        print(result["error"] or "envío Telegram fallido", file=sys.stderr)
        return 2
    try:
        _save_question(
            question_id,
            {
                **question,
                "orden": redact_telegram(question["orden"]),
                "alcance": redact_telegram(question["alcance"]),
                "regla": redact_telegram(question["regla"]),
                "no_incluye": redact_telegram(question["no_incluye"]),
                **({"clave": confirmar_key} if confirmar_key is not None else {}),
                "mensajes": result.get("envios", []),
            },
        )
    except StateNotSavedError as exc:
        print(f"la respuesta no se reconocera: {exc}", file=sys.stderr)
        return 2
    return 0


def notify(  # noqa: C901
    title,
    message,
    dry,
    *,
    tag=None,
    group=None,
    open_uri=None,
    urgent=False,
    app_id=None,
    clear_group=False,
    no_flash=False,
    preserve_literal=False,
    presentation="decision",
):
    """Lanza notify_user.ps1 sin ventana y devuelve su rc (2 si no pudo lanzarse).

    Before: ``notify_user.ps1`` junto a este fichero; SystemRoot definido (Windows).
    During: ejecuta PowerShell por ruta absoluta, sin Bypass, con timeout de 60 s.
    After: rc del proceso tal cual; 2 ante SystemRoot ausente, timeout u OSError. Titulo y
        mensaje se redactan completos salvo ``preserve_literal=True``, reservado a GO;
        la salida de PowerShell se redacta completa y despues se imprime recortada a 200 caracteres.
        ``presentation`` es ``decision``, ``integridad`` o ``discreta``; solo discreta
        añade ``-Discreet`` al notifier y por tanto inhibe flash y sonido; decision e
        integridad conservan la presentacion actual.
    """
    title = redact(title)
    message = redact_literal_first(message, preserve_literal=preserve_literal)
    if dry:
        print("DRY-RUN notify:", title, "|", message)
        return 0
    exe = _powershell_exe()
    if exe is None:
        print("notify FALLO: SystemRoot ausente")
        return 2
    cmd = [
        str(exe),
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(NOTIFY),
        "-Title",
        title,
        "-Message",
        message,
    ]
    if tag is not None:
        cmd += ["-Tag", tag_for_toast(tag)]
    if group is not None:
        cmd += ["-Group", redact(group)]
    if open_uri is not None:
        cmd += ["-OpenUri", open_uri]
    cmd += ["-AppId", app_id or POWERSHELL_APP_ID]
    if urgent:
        cmd.append("-Urgent")
    if clear_group:
        cmd.append("-ClearGroup")
    if no_flash:
        cmd.append("-NoFlash")
    if presentation == "discreta":
        cmd.append("-Discreet")
    flags = NO_WINDOW if os.name == "nt" else 0
    try:
        r = subprocess.run(  # noqa: S603 - ruta absoluta del sistema, argumentos propios
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=flags,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"notify FALLO: {type(exc).__name__}")
        return 2
    stdout = redact((r.stdout or "").strip())[:200]
    print(f"notify rc={r.returncode} {stdout}")
    return r.returncode


def remove_toast(tag, group="flight", app_id=POWERSHELL_APP_ID, dry=False):
    """Intenta limpiar solo nuestro toast; el fallo no revierte el estado canónico."""
    if dry:
        return True
    exe = _powershell_exe()
    if exe is None:
        return False
    cmd = [
        str(exe),
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(NOTIFY),
        "-Title",
        ".",
        "-Message",
        ".",
        "-Tag",
        tag_for_toast(tag),
        "-Group",
        redact(group),
        "-AppId",
        app_id,
        "-Remove",
        "-NoFlash",
    ]
    try:
        return (
            subprocess.run(  # noqa: S603
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=NO_WINDOW if os.name == "nt" else 0,
                check=False,
            ).returncode
            == 0
        )
    except (subprocess.TimeoutExpired, OSError):
        return False


def clear_group(dry=False):
    """Limpia solo nuestro Group/AppId al arrancar el vigilante, fail-soft."""
    return (
        notify(
            ".",
            ".",
            dry,
            group="flight",
            app_id=POWERSHELL_APP_ID,
            clear_group=True,
            no_flash=True,
        )
        == 0
    )


def alert(key, what, error, force, dry):
    """Aviso manual con limite de 30 min por clave.

    Before: configurado.
    During: consulta el limite, avisa y deja una fila en el ledger. Decide FUERA del bloqueo
        (leer, avisar, registrar): dos procesos simultaneos pueden avisar los dos.
    After: rc 0 avisado, 10 limitado, 2 aviso fallido o estado no guardado. Un fallo de estado
        no calla el aviso.
    """
    st = load_state()
    now = time.time()
    last = _num(st.get(key), 0)
    if not force and now - last < THROTTLE_S:
        if not dry:
            ledger_append(
                _ledger_row(
                    key, "THROTTLED", _nota("-", "limite 30 min", 10, what), error
                )
            )
        print(f"limitado: ya se aviso hace {int((now - last) / 60)} min")
        return 10
    rc = notify(
        "Vuelo: comunicacion T3 con problemas",
        f"{what}: {error}. El vuelo puede estar parado; sigo reintentando.",
        dry,
    )
    state_not_saved = False
    if not dry:
        if rc == 0:
            try:
                update_state(lambda s: s.__setitem__(key, now))
            except StateNotSavedError as exc:
                state_not_saved = True
                print(f"estado no guardado: {exc}", file=sys.stderr)
        nota = _nota("-", "manual", rc, what)
        if state_not_saved:
            nota = "estado=no_guardado; " + nota
        ledger_append(
            _ledger_row(
                key,
                "ALERT" if rc == 0 else "ALERT_FALLIDO",
                nota,
                error,
            )
        )
    return 2 if state_not_saved else (0 if rc == 0 else 2)


def _is_num(v):
    """True solo para un numero real y razonable, con cota absoluta 1e15.

    Before: cualquier valor persistido que pueda representar un instante o contador.
    During: acepta int/float finito salvo bool y rechaza NaN, infinito y valores enormes.
        El censo de 2026-11-06 no encontro timestamps heredados en microsegundos; por eso la
        cota 1e15 se conserva como NO-DEFECTO y no se amplia por especulacion.
    After: devuelve bool sin lanzar, incluso para formas ilegibles.
    """
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e15


def _num(v, default=0):
    """Selecciona un numero persistido o un valor por defecto seguro.

    Before: v puede tener cualquier tipo y default representa el fallback del llamador.
    During: delega la comprobacion de numero no booleano y finito en _is_num.
    After: devuelve v si es valido; en caso contrario devuelve default sin lanzar.
    """
    return v if _is_num(v) else default


def _is_int(v):
    """Comprueba que un valor sea entero sin aceptar bool como entero accidental.

    Before: v puede tener cualquier tipo.
    During: aplica isinstance contra int y excluye explicitamente bool.
    After: devuelve un bool y no realiza I/O ni conversiones.
    """
    return isinstance(v, int) and not isinstance(v, bool)


def _rec(v):
    """Registro de una clave de evento, o None si no es utilizable (None = clave nueva: avisa).

    Before: v es un valor persistido que puede ser numero, dict o una forma ilegible.
    During: valida level, ack y last, y normaliza el legado numerico a un dict.
    After: devuelve un registro utilizable o None para que el llamador avise fail-closed.

    Legado: un numero era la hora del unico aviso (nivel desconocido). Un dict solo es utilizable
    con ``level`` en LEVELS, ``acked`` booleano (o ausente) y ``last`` numerico (o ausente). Cualquier
    otra forma (dict vacio, ``acked`` cadena, cadena, lista...) es ilegible: se trata como ausente
    para que el aviso SALGA en vez de callar para siempre (``{}`` con AVISO) o de silenciar por un
    ``acked`` que no es booleano (``"false"`` se evaluaba verdadero).
    """
    if isinstance(v, dict):
        usable = (
            v.get("level") in LEVELS
            and isinstance(v.get("acked", False), bool)
            and ("last" not in v or _is_num(v["last"]))
        )
        return v if usable else None
    if _is_num(v):
        return {"level": None, "first": v, "last": v, "n": 1, "acked": False}
    return None


def traspaso_estado(key, now=None):
    """Devuelve el primer aviso, su edad y ACK del registro de una clave.

    Before: ``configure`` ha fijado el estado y ``key`` identifica una alerta.
    During: lee ``event:<key>`` mediante ``load_state``/``_rec``; ``now`` permite
        un reloj determinista y por defecto usa ``time.time()``.
    After: devuelve ``{"first": ..., "age": ..., "acked": ...}``; una clave
        ausente devuelve ``first=None``, ``age=None`` y ``acked=False``.
    """
    if now is None:
        now = time.time()
    rec = _rec(load_state().get("event:" + key))
    first = rec.get("first") if rec is not None else None
    return {
        "first": first,
        "age": now - first if _is_num(first) else None,
        "acked": bool(rec.get("acked")) if rec is not None else False,
    }


def presentation_category(key):
    """Clasifica una clave como ``decision``, ``integridad`` o ``discreta``.

    Before: ``key`` es una clave de alerta arbitraria.
    During: aplica la tabla cerrada de presentación; la cola hexadecimal de ocho
        caracteres es decisión y las demás ``cola-*`` son integridad.
    After: devuelve exactamente una categoría; lo no listado cae en ``discreta``.
    """
    if (
        key.startswith(("decision", "aprobacion", "parada", "go-", "huerfano"))
        or re.fullmatch(r"cola-[0-9a-f]{8}", key)
        or key == "ctx_cerrar_y_saltar"
    ):
        return "decision"
    if (
        key.startswith(
            (
                "im-sin-asentar",
                "cupo-",
                "git-",
                "hook-",
                "detector-",
                "busqueda-huerfana-",
                "gasto-",
                "l6-",
                "telegram-canal-",
                "indexador-",
                "latido-",
                "hilo-failed-",
            )
        )
        or key
        in {
            "co-sin-asentar",
            "asiento-sin-drenar",
            "cola-despachable-ociosa",
            "ocio-con-cola",
            "disco",
            "telegram-poller-parado",
            "hueco-puestos",
            "presupuesto-nan",
            "p8-sin-tr",
        }
        or key.startswith(("hueco-puestos-", "hueco-ocioso-"))
        or (key.startswith("cola-") and not re.fullmatch(r"cola-[0-9a-f]{8}", key))
    ):
        return "integridad"
    return "discreta"


def _nu(rec):
    """Calcula el contador de avisos URGENTE de un registro normalizado.

    Before: rec es un dict utilizable devuelto por _rec.
    During: conserva un nu entero real o deriva uno a partir del nivel legado.
    After: devuelve cuantos avisos URGENTE lleva la clave: conserva un nu entero real tal cual,
        incluido su signo; si no, deriva 1 para nivel None/URGENTE y 0 para otros niveles. El
        retroceso cuenta solo esos avisos y un registro legado sin nivel cuenta como 1.
    """
    nu = rec.get("nu")
    if isinstance(nu, int) and not isinstance(nu, bool):
        return nu
    return 1 if rec.get("level") in (None, "URGENTE") else 0


def _due(rec, level, now):
    """Decide si un registro requiere un nuevo aviso y devuelve su motivo.

    Before: rec es None o un registro utilizable; level pertenece a LEVELS; now es numerico.
    During: aplica ack, subida de nivel y retroceso URGENTE con el contador _nu.
    After: devuelve un motivo textual cuando toca avisar o None cuando debe limitarse.
    """
    if rec is None:
        return "nueva"
    # D3 de WOT-2026-248f: una subida invalida el ack
    if level == "URGENTE" and rec.get("level") == "AVISO" and rec.get("acked"):
        return "sube de nivel"
    if rec.get("acked"):
        return None
    if level == "URGENTE" and rec.get("level") == "AVISO":
        return "sube de nivel"
    if level == "URGENTE":
        wait = BACKOFF_MIN[min(max(_nu(rec), 1) - 1, len(BACKOFF_MIN) - 1)] * 60
        return "persiste" if now - rec.get("last", 0) >= wait else None
    return None


def _record(st, key, level, now, owner):
    """Actualiza en memoria el registro de una causa que ya fue avisada.

    Before: st es un dict mutable, key identifica la causa y level/now/owner estan normalizados.
    During: lee el registro previo y escribe contador, tiempos, nivel, owner y marca de toast.
    After: st contiene event:key actualizado; no persiste el dict ni emite un aviso.
    """
    rec = _rec(st.get("event:" + key))
    st["event:" + key] = {
        "level": level,
        "first": (rec or {}).get("first", now),
        "last": now,
        "n": _num((rec or {}).get("n"), 0) + 1,
        "nu": (_nu(rec) if rec else 0) + (1 if level == "URGENTE" else 0),
        "acked": False,
        "owner": owner or (rec or {}).get("owner"),
        "toast": True,
        "telegram": (rec or {}).get("telegram", ""),
    }


def _note_telegram(st, key, what):
    """Keep in the alert record the text that did reach Telegram."""
    rec = _rec(st.get("event:" + key))
    if rec is not None:
        rec["telegram"] = redact_telegram(what)[:200]
        st["event:" + key] = rec


def event(  # noqa: C901
    key,
    level,
    title,
    what,
    force,
    dry,
    owner=None,
    session_code=None,
    open_uri=None,
    preserve_literal=False,
    _skip_telegram=False,
):
    """Aviso de escritorio por una causa de parada, UNA vez por aparicion; URGENTE se repite con retroceso hasta ack o hasta que deje de verse.

    Before: configurado; ``level`` URGENTE o AVISO.
    During: decide con _due FUERA del bloqueo, avisa y registra la clave; un fallo de estado
        se marca en el ledger y no impide el envio Telegram.
    After: rc 0 avisado, 10 limitado, 2 nivel desconocido o aviso fallido; el rc 0 se conserva
        aunque el estado no se haya podido guardar.
        Antes de ``_due``, ``decision``, ``aprobacion`` y ``parada`` con separador ``-``/``_``
        o fin fuerzan el nivel efectivo URGENTE. La categoria de presentación se calcula
        con ``presentation_category`` y se entrega a ``notify``; Telegram sigue dependiendo
        únicamente de URGENTE. Riesgo residual: un doble toast, nunca un aviso perdido.
    """
    level = level.upper()
    if level not in LEVELS:
        print(f"nivel desconocido: {level} (URGENTE o AVISO)")
        return 2
    # El nivel nominal del productor queda intacto; solo el nivel efectivo de
    # esta ruta se fuerza antes de consultar el limite persistido.
    if re.match(r"^(decision|aprobacion|parada)([-_]|$)", key):
        level = "URGENTE"
    st = load_state()
    now = time.time()
    rec = _rec(st.get("event:" + key))
    why = "forzado" if force else _due(rec, level, now)
    if why is None:
        mins = int((now - rec.get("last", now)) / 60)
        print(
            f"limitado ({key}, {level}): ya avisado hace {mins} min (n={_num(rec.get('n'), 1)}{', ack' if rec.get('acked') else ''})"
        )
        return 10
    niveles_efectivos, diagnostico = _niveles_escritorio()
    if diagnostico:
        print(diagnostico, file=sys.stderr)
    silenced = level not in niveles_efectivos
    safe_code = _valid_session_code(session_code)
    effective_title = safe_code or "Vuelo ?"
    if not safe_code:
        print("titulo de sesion ausente o invalido: se usa Vuelo ?")
    if silenced:
        rc = 0
    else:
        rc = notify(
            effective_title,
            what,
            dry,
            tag=key,
            group="flight",
            urgent=level == "URGENTE",
            open_uri=open_uri if open_uri is not None else session_open_uri(),
            preserve_literal=preserve_literal,
            presentation=presentation_category(key),
        )
    if not dry:
        state_not_saved = False
        if rc == 0:
            try:
                update_state(lambda s: _record(s, key, level, now, owner))
            except StateNotSavedError as exc:
                state_not_saved = True
                print(f"estado no guardado: {exc}", file=sys.stderr)
            if silenced and not state_not_saved:

                def mark_silenced(state):
                    record = state.get("event:" + key)
                    if isinstance(record, dict):
                        record["toast"] = False

                try:
                    update_state(mark_silenced)
                except StateNotSavedError as exc:
                    state_not_saved = True
                    print(f"estado no guardado: {exc}", file=sys.stderr)
        nota = _nota(level, why, rc, what)
        if silenced and rc == 0:
            nota += "; toast=silenciado"
        if state_not_saved:
            nota = "estado=no_guardado; " + nota
        row_nota = nota + (
            "; titulo_sesion=ok" if safe_code else "; titulo_sesion=fallback"
        )
        toast_row = _ledger_row(
            key,
            "ALERT" if rc == 0 else "ALERT_FALLIDO",
            row_nota,
            "" if rc == 0 else f"notify rc={rc}",
        )
        first_error = None
        try:
            ledger_append(toast_row)
        except OSError as exc:
            first_error = exc
        if level == "URGENTE" and not _skip_telegram and telegram_activation_present():
            telegram = notify_telegram(what, level=level)
            if telegram.get("message_ids") and not state_not_saved:
                try:
                    update_state(lambda s: _note_telegram(s, key, what))
                except StateNotSavedError as exc:
                    print(f"cierre sin texto para {key}: {exc}", file=sys.stderr)
            if not telegram.get("inactive"):
                telegram_error = telegram.get("error", "")
                telegram_row = _ledger_row(
                    key,
                    "TELEGRAM_OK" if telegram.get("ok") else "TELEGRAM_FALLIDO",
                    f"toast_mensaje_id={toast_row['mensaje_id']}; rc={'0' if telegram.get('ok') else '2'}",
                    telegram_error,
                )
                try:
                    ledger_append(telegram_row)
                except OSError as exc:
                    if first_error is None:
                        first_error = exc
            if key.startswith("hueco-puestos-") and not telegram.get("ok"):
                print(f"ENTREGA_HUECO_NO_MEDIDA {key} motivo=telegram-no-entregado")
        if first_error is not None:
            raise first_error
    if silenced and rc == 0:
        print(f"toast silenciado (niveles_escritorio={niveles_efectivos})")
    return 0 if rc == 0 else 2


def mark_seen(key, level, owner=None, dry=False):
    """Da la clave por avisada sin notificar y exige guardar el estado.

    Before: ``key`` y ``level`` identifican una alerta y el modulo esta configurado.
    During: construye el registro y delega la persistencia en ``update_state``.
    After: devuelve ``None`` si guarda; propaga ``StateNotSavedError`` y conserva el fichero
        anterior si no hay bloqueo o falla la escritura.
    """
    if dry:
        return
    now = time.time()
    update_state(
        lambda s: s.__setitem__(
            "event:" + key,
            {
                "level": level.upper(),
                "first": now,
                "last": now,
                "n": 1,
                "nu": 1 if level.upper() == "URGENTE" else 0,
                "acked": False,
                "owner": owner,
                "toast": False,
            },
        )
    )


def ack(key, dry=False):
    """Reconoce la causa y no la repite mientras el detector la siga viendo.

    Before: ``key`` tiene un registro utilizable en el estado.
    During: marca ``acked`` bajo persistencia atomica y retira el toast si procede.
    After: devuelve 0 al guardar, 10 si falta la clave y 2 ante un fallo de estado sin imprimir
        un reconocimiento falso.
    """
    state = load_state()
    if "event:" + key not in state:
        print(f"sin registro de {key}")
        return 10
    if _rec(state["event:" + key]) is None:
        print(f"ack FALLO: registro ilegible para {key}", file=sys.stderr)
        return 2
    if not dry:

        def f(s):
            if "event:" + key in s:
                r = _rec(s["event:" + key]) or _rec(0)
                r["acked"] = True
                s["event:" + key] = r

        try:
            update_state(f)
        except StateNotSavedError as exc:
            print(f"ack FALLO: {exc}", file=sys.stderr)
            return 2
        rec = _rec(load_state().get("event:" + key))
        if (
            rec is not None
            and rec.get("toast") is True
            and not remove_toast(key, dry=False)
        ):
            ledger_append(
                _ledger_row(key, "TOAST_REMOVE_FALLIDO", "ack: limpieza fail-soft", "")
            )
    print(f"ack {key}")
    return 0


def _close_row(key, result, note, error=""):
    """Write a ledger row about a close that already happened.

    Before: the alert record is already out of the state.
    During: appends one row; an unwritable ledger is reported on stderr.
    After: returns None and never raises ``OSError``: the close stands.
    """
    try:
        ledger_append(_ledger_row(key, result, note, error))
    except OSError as exc:
        print(f"cerrada {key}, sin fila en el libro: {exc}", file=sys.stderr)


def _tell_closed(key, rec):
    """Tell Telegram, silently, that an alert it received is closed.

    Before: ``rec`` is the record just removed; ``telegram`` holds the sent text.
    During: one silent message; alerts that never reached Telegram send nothing.
    After: leaves its ledger row; a failure is printed and never undoes the close.
    """
    text = (rec or {}).get("telegram")
    if not isinstance(text, str) or not text:
        return
    try:
        sent = notify_telegram(f"CERRADO ({key}): {text}", level="AVISO", silent=True)
    except OSError as exc:  # el aviso de canal roto tambien escribe en el libro
        sent = {"ok": False, "error": str(exc)}
    if sent.get("inactive"):
        return
    ok = bool(sent.get("ok"))
    _close_row(
        key,
        "TELEGRAM_OK" if ok else "TELEGRAM_FALLIDO",
        "resolve: aviso de cierre",
        sent.get("error", ""),
    )
    if not ok:
        print(f"cerrada {key}, pero Telegram no lo sabe", file=sys.stderr)


def resolve(key, dry=False, tell=False):
    """Resolve a valid alert record, preserving unreadable evidence.

    Before: ``key`` identifies a detector-owned alert record.
    During: valida el registro persistido antes de quitarlo; uno ilegible es un error operativo,
        no prueba de que la condicion se resolvio.
    After: quita un registro valido y su toast, o devuelve un codigo distinto de cero sin
        destruir evidencia si falla la persistencia. Con ``tell`` (solo el cierre a mano) lo dice
        en Telegram, con el texto del registro quitado bajo el bloqueo; una vez quitado, ni
        Telegram ni el libro cambian el rc.
    """
    state = load_state()
    if "event:" + key not in state:
        print(f"sin registro de {key}")
        return 10
    rec = _rec(state.get("event:" + key))
    if rec is None:
        print(f"resolve FALLO: registro ilegible para {key}", file=sys.stderr)
        return 2
    if not dry:
        removed = []
        try:
            update_state(lambda s: removed.append(s.pop("event:" + key, None)))
        except StateNotSavedError as exc:
            print(f"resolve FALLO: {exc}", file=sys.stderr)
            return 2
        if (
            rec is not None
            and rec.get("toast") is True
            and not remove_toast(key, dry=False)
        ):
            _close_row(key, "TOAST_REMOVE_FALLIDO", "resolve: limpieza fail-soft")
        if tell:
            _tell_closed(key, _rec(removed[0]))
    print(f"resuelta {key}")
    return 0


def _validate_go_value(value, *, identifier=False):
    """Valida un identificador o frase GO antes de cualquier I/O de la cola.

    Before: ``value`` es texto recibido por el CLI.
    During: aplica la gramática ASCII del identificador o la política monolínea de la frase.
    After: devuelve ``None`` si es válido; imprime la causa y devuelve 2 si no lo es.
    """
    text = str(value)
    if identifier:
        if not GO_ID_RE.fullmatch(text):
            print(
                "go-id invalido: se espera go-[a-z0-9]([a-z0-9-]{0,59}[a-z0-9])?",
                file=sys.stderr,
            )
            return 2
        return None
    if not text or len(text) > TEXT_LIMIT or any(ch in text for ch in GO_SEPARATORS):
        print("--what invalido: debe ser una frase UTF-8 de una linea", file=sys.stderr)
        return 2
    upper = text.upper()
    reserved_scan = upper.replace("DESBLOQUEAR", "")
    if " | " in text or any(
        token in reserved_scan for token in ("ABIERTA", "RESUELTA", "BLOQUEA")
    ):
        print(
            "--what invalido: contiene un separador o palabra reservada",
            file=sys.stderr,
        )
        return 2
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        print("--what invalido: contiene un caracter de control", file=sys.stderr)
        return 2
    if "\ufeff" in text:
        print("--what invalido: contiene BOM intermedio", file=sys.stderr)
        return 2
    return None


def _validate_owner(value):
    """Valida el identificador textual del owner del vuelo.

    Before: value procede del CLI y puede ser None o cualquier texto.
    During: aplica OWNER_RE.fullmatch y escribe un diagnostico en stderr si falla.
    After: devuelve None para un owner valido o rc 2 para uno invalido.
    """
    if value is None or not OWNER_RE.fullmatch(value):
        print("--owner invalido: se espera ^[A-Z]{2,3}-[0-9]{1,4}$", file=sys.stderr)
        return 2
    return None


def _go_queue_path(raw):
    """Resuelve el directorio de vuelo y exige una cola existente.
    Before: raw es el argumento --flight-dir y puede faltar, ser relativo o no ser directorio.
    During: valida ruta absoluta/directorio y comprueba el fichero GO_QUEUE_REL.
    After: devuelve la cola como Path o None tras imprimir el motivo de rechazo en stderr.
    """
    if not raw:
        print("flight-dir sin resolver", file=sys.stderr)
        return None
    path = Path(raw)
    if not path.is_absolute() or not path.is_dir():
        print(f"flight-dir no existe o no es absoluto: {raw}", file=sys.stderr)
        return None
    queue = path.resolve() / GO_QUEUE_REL
    if not queue.is_file():
        print(f"cola ausente: {queue}", file=sys.stderr)
        return None
    return queue


def _go_lines(data):
    """Devuelve los GO ABIERTOS de bytes UTF-8, tolerando BOM inicial y EOL mixto.
    Before: data son bytes UTF-8 validos con posible BOM y saltos LF/CRLF.
    During: decodifica con utf-8-sig, separa lineas y aplica GO_LINE_RE.fullmatch.
    After: devuelve una lista de matches, incluyendo None para lineas no validas.
    """
    text = data.decode("utf-8-sig")
    return [GO_LINE_RE.fullmatch(line.rstrip("\r\n")) for line in text.splitlines()]


def _go_resolved_ids(data):
    """Extrae los ids de GO resueltos de bytes UTF-8 tolerantes a BOM y EOL.

    Before: data contiene bytes que deben ser UTF-8 valido con posible BOM inicial.
    During: decodifica, separa lineas y conserva solo coincidencias de GO_RESOLVED_RE.
    After: devuelve un set de ids; propaga UnicodeDecodeError si los bytes no son UTF-8.
    """
    text = data.decode("utf-8-sig")
    return {
        match.group("id")
        for line in text.splitlines()
        if (match := GO_RESOLVED_RE.fullmatch(line.rstrip("\r\n")))
    }


def _go_eol(data):
    """Elige el EOL dominante, con LF como desempate y fallback.
    Before: data son bytes de un fichero de cola, posiblemente con LF y CRLF mezclados.
    During: cuenta ambos finales sin doble contar CRLF y compara sus frecuencias.
    After: devuelve b"\\r\\n" si domina CRLF; en empate o dominio LF devuelve b"\\n".
    """
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    return b"\r\n" if crlf > lf else b"\n"


def local_timestamp():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def go_request(  # noqa: C901
    go_id, what, flight_dir, owner, dry=False, now_fn=local_timestamp
):
    """Añade un GO idempotente y avisa sólo después del append.

    Before: ops configurado, flight-dir absoluto existente y cola existente.
    During: valida texto, bloquea la cola entre procesos, detecta repetición/conflicto, añade una
        línea con el EOL dominante y delega el aviso URGENTE a ``event``.
    After: rc 0 tras aviso, 10 si ya avisado con la misma frase, 2 ante entrada/I/O/notificador;
        un fallo del notificador conserva la línea pero no registra evento de éxito.
    """
    if (
        _validate_go_value(go_id, identifier=True)
        or _validate_go_value(what)
        or _validate_owner(owner)
    ):
        return 2
    queue = _go_queue_path(flight_dir)
    if queue is None:
        return 2
    lock_path = queue.with_name(queue.name + ".go.lock")
    line = f"- [{now_fn()}] [{owner}] ABIERTA BLOQUEA | {go_id}: {what}".encode()
    already_present = False
    with _Lock(lock_path):
        data = queue.read_bytes()
        try:
            resolved_ids = _go_resolved_ids(data)
            matches = _go_lines(data)
        except UnicodeDecodeError:
            print("cola invalida: no es UTF-8", file=sys.stderr)
            return 2
        if go_id in resolved_ids:
            print(f"go-id ya resuelto: usa otra clave: {go_id}", file=sys.stderr)
            return 2
        for match in matches:
            if match and match.group("id") == go_id:
                if match.group("what") == what:
                    if "event:" + go_id in load_state():
                        return 10
                    already_present = True
                else:
                    print(f"go-id en conflicto: {go_id}", file=sys.stderr)
                    return 2
        eol = _go_eol(data)
        prefix = b"" if not data or data.endswith((b"\n", b"\r")) else eol
        if not dry and not already_present:
            with queue.open("ab") as handle:
                handle.write(prefix + line + eol)
    if dry:
        return 0
    literal = redact_literal_first(what, preserve_literal=True)
    rc = event(
        go_id,
        "URGENTE",
        None,
        literal,
        False,
        False,
        owner="go",
        session_code=owner,
        preserve_literal=True,
    )
    # La cola puede haberse resuelto mientras el notificador estaba bloqueado.
    with _Lock(lock_path):
        try:
            resolved_after = _go_resolved_ids(queue.read_bytes())
        except UnicodeDecodeError:
            return rc
        if go_id in resolved_after:
            resolve(go_id, dry=False)
    return rc


def go_resolve(  # noqa: C901 - contrato de cola, estado y reconciliacion en un unico lock
    go_id, flight_dir, owner, dry=False, without_effect=False, now_fn=local_timestamp
):
    """Marca un GO como recibido o cancelado y resuelve su evento.

    Before: ``go_id`` válido y un flight-dir absoluto.
    During: bloquea la cola, añade una marca RESUELTA asociada si hay ABIERTA y elimina el
        evento de estado si existe; una cola ausente se trata como no registrada.
    After: rc 0 al resolver una ABIERTA o evento, rc 10 si no hay ninguno o si ya estaba
        RESUELTA; dry-run no muta cola ni estado.
    """
    if _validate_go_value(go_id, identifier=True) or _validate_owner(owner):
        return 2
    raw_path = Path(flight_dir) if flight_dir is not None else None
    if raw_path is None or not raw_path.is_absolute() or not raw_path.is_dir():
        print(f"flight-dir no existe o no es absoluto: {flight_dir}", file=sys.stderr)
        return 2
    queue = _go_queue_path(flight_dir)
    if queue is None:
        return 10
    lock_path = queue.with_name(queue.name + ".go.lock")
    with _Lock(lock_path):
        data = queue.read_bytes()
        try:
            resolved_ids = _go_resolved_ids(data)
            open_ids = {
                match.group("id") for match in _go_lines(data) if match is not None
            }
        except UnicodeDecodeError:
            print("cola invalida: no es UTF-8", file=sys.stderr)
            return 2
        has_event = "event:" + go_id in load_state()
        if go_id in resolved_ids:
            if has_event:
                # A crash may leave the marker committed before event cleanup.
                # Reconcile that active event while keeping the queue immutable.
                return resolve(go_id, dry)
            print(f"go ya resuelto: {go_id}")
            return 10
        if go_id in open_ids:
            marker = "RESUELTA-SIN-EFECTO" if without_effect else "RESUELTA"
            eol = _go_eol(data)
            if not dry:
                with queue.open("ab") as handle:
                    if data and not data.endswith((b"\n", b"\r")):
                        handle.write(eol)
                    handle.write(
                        f"- [{now_fn()}] [{owner}] {marker} | {go_id}: {marker}".encode()
                        + eol
                    )
            if not has_event:
                return 0
        elif not has_event:
            print(f"sin registro de {go_id}")
            return 10
        else:
            return resolve(go_id, dry)
    return resolve(go_id, dry)


def reconcile(prefixes, active, dry=False, owner=None):  # noqa: C901 - filtros de estado y limpieza fail-soft
    """Borra eventos ya ausentes y retira sus toasts tras guardar.

    Before: ``prefixes`` delimita causas y ``active`` contiene las aun visibles.
    During: calcula las claves fuera del lock; si falla ``update_state``, informa y no devuelve
        ni retira claves que no se hayan persistido.
    After: devuelve las claves borradas y limpia sus toasts, o ``[]`` ante un fallo de estado.
    Con ``owner``, solo actua sobre las suyas o las heredadas sin dueno.
    """
    gone = []
    toast_keys = set()

    def f(s):
        for k in list(s):
            if not (
                k.startswith("event:")
                and k[6:].startswith(tuple(prefixes))
                and k[6:] not in active
            ):
                continue
            dueno = (_rec(s[k]) or {}).get("owner")
            if owner is not None and dueno not in (owner, None):
                continue
            gone.append(k[6:])
            if (_rec(s[k]) or {}).get("toast") is True:
                toast_keys.add(k[6:])
            if not dry:
                del s[k]

    if dry:
        f(load_state())
    else:
        try:
            update_state(f)
        except StateNotSavedError as exc:
            print(f"reconcile FALLO: {exc}", file=sys.stderr)
            return []
        for key in gone:
            if key not in toast_keys:
                continue
            if not remove_toast(key, dry=False):
                ledger_append(
                    _ledger_row(
                        key, "TOAST_REMOVE_FALLIDO", "reconcile: limpieza fail-soft", ""
                    )
                )
    return gone


def _is_own(d):
    """Fila propia: ``from``=comms_alert o ``by``=comms_alert con marca propia.
    Before: d es un dict obtenido al decodificar una fila del ledger.
    During: comprueba primero la forma antigua y luego by junto con OWN_PREFIX.
    After: devuelve True solo para filas propias; no modifica d ni hace I/O.
    """
    if d.get("from") == "comms_alert":
        return True
    return d.get("by") == "comms_alert" and str(d.get("mensaje_id", "")).startswith(
        OWN_PREFIX
    )


def _failure_resultados():
    """Obtiene resultados del vocabulario cerrado que deben tratarse como fallo.
    Before: el helper de send_with_ledger es cargable y expone VALID_RESULTADOS.
    During: obtiene el vocabulario cacheado y elimina el resultado enviado.
    After: devuelve un frozenset de resultados que deben tratarse como fallo.
    """
    return frozenset(_helper().VALID_RESULTADOS) - {"enviado"}


def _scan_failure(d, failures):
    """Convierte una fila ajena del ledger en un fallo ``{to, status}`` o None.
    Before: d es un dict ajeno y failures es el vocabulario cerrado de fallos.
    During: selecciona resultado/status/result, compara sin case y detecta parent_not_active.
    After: devuelve to/status normalizado para un fallo o None si la fila no es fallo.
    """
    verdict = str(d.get("resultado") or d.get("status") or d.get("result") or "")
    folded = verdict.casefold()
    if not (
        folded.startswith("fail") or folded in {item.casefold() for item in failures}
    ):
        return None
    pna = "parent_not_active" in (str(d.get("error")) + verdict)
    return {
        "to": str(d.get("a") or d.get("to") or "?"),
        "status": "FAIL parent_not_active" if pna else "FAIL",
    }


def _split_line(line):  # noqa: C901 - bounded recovery keeps parser state together.
    """Parte una linea en sus piezas, en orden: ``("obj", valor)`` o ``("frag", texto)``.

    Before: line es una cadena de una linea de ledger, incluso si esta fusionada o truncada.
    During: intenta raw_decode, resincroniza en anclas plausibles y limita los intentos de parseo.
    After: devuelve piezas ordenadas de objetos dict o fragmentos; captura ValueError/RecursionError.

    Una linea fusionada (``{..}{..}``) trae varios objetos JSON completos. Si un objeto esta roto, se
    RESINCRONIZA en la siguiente ``{`` que abre un objeto plausible (``{`` + espacios + ``"`` o ``}``; una
    llave suelta dentro del texto no corta) y el texto roto es un ``frag``: asi una fila propia rota no
    esconde una ajena completa que la sigue, ni al reves. Sin ninguna ``{`` decodificable la linea
    entera es un ``frag``. Tras 4096 intentos de parseo el resto se fragmenta por las anclas ya
    indexadas como ultimo recurso. Cada fragmento se reparsea una vez con ``json.loads`` para
    conservar colas ajenas completas, incluso si contienen anclas plausibles anidadas o dentro
    de texto; este recurso esta acotado en los intentos de ``raw_decode``, pero no garantiza
    linealidad global. Nunca se descarta silenciosamente una cola ajena.
    """
    dec = json.JSONDecoder()
    plausible_starts = [match.start() for match in _RE_OBJ_START.finditer(line)]
    start_index = 0
    parse_attempts = 0
    out, pos, n = [], 0, len(line)
    while pos < n:
        if line[pos].isspace():
            pos += 1
            continue
        try:
            obj, pos = dec.raw_decode(line, pos)
        except (ValueError, RecursionError):
            parse_attempts += 1
            if parse_attempts > MAX_SPLIT_PARSE_ATTEMPTS:
                while (
                    start_index < len(plausible_starts)
                    and plausible_starts[start_index] <= pos
                ):
                    start_index += 1
                while start_index < len(plausible_starts):
                    nxt = plausible_starts[start_index]
                    try:
                        parsed = json.loads(line[pos:])
                    except (ValueError, RecursionError):
                        fragment = line[pos:nxt]
                        try:
                            parsed = json.loads(fragment)
                        except (ValueError, RecursionError):
                            out.append(("frag", fragment))
                        else:
                            out.append(
                                ("obj", parsed)
                                if isinstance(parsed, dict)
                                else ("frag", fragment)
                            )
                        pos = nxt
                        start_index += 1
                    else:
                        out.append(
                            ("obj", parsed)
                            if isinstance(parsed, dict)
                            else ("frag", line[pos:])
                        )
                        pos = n
                        break
                if pos < n:
                    fragment = line[pos:]
                    try:
                        parsed = json.loads(fragment)
                    except (ValueError, RecursionError):
                        out.append(("frag", fragment))
                    else:
                        out.append(
                            ("obj", parsed)
                            if isinstance(parsed, dict)
                            else ("frag", fragment)
                        )
                break
            while (
                start_index < len(plausible_starts)
                and plausible_starts[start_index] <= pos
            ):
                start_index += 1
            nxt = (
                plausible_starts[start_index]
                if start_index < len(plausible_starts)
                else None
            )
            end = n if nxt is None else nxt
            out.append(("frag", line[pos:end]))
            pos = end
            continue
        out.append(("obj", obj))
    return out


def _ledger_identity(prefix_n=None):
    """Calcula la identidad acotada del ledger para detectar sustituciones silenciosas.

    Before: LEDGER configurado y accesible.
    During: obtiene tamaño y mtime_ns y hashea los primeros ``prefix_n`` bytes, o como máximo
        4096 cuando no se especifica. El tamaño y mtime describen el fichero completo; el hash
        solo describe el prefijo que se haya pedido para comparar una identidad guardada.
    After: devuelve un dict serializable con el número real de bytes hasheados; propaga OSError
        para que scan devuelva rc 2.
    """
    stat = LEDGER.stat()
    limit = 4096 if prefix_n is None else prefix_n
    with open(LEDGER, "rb") as fh:
        prefix = fh.read(min(stat.st_size, limit))
    return {
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "prefix_sha256": hashlib.sha256(prefix).hexdigest(),
        "prefix_n": len(prefix),
    }


def _scan_chunk(chunk, failures):
    """Lista los fallos de las lineas completas de ``chunk``; las filas propias NO cuentan.

    Before: chunk es texto de ledger y failures contiene resultados de fallo normalizados.
    During: separa piezas, ignora filas propias y aplica el ultimo recurso a fragmentos no parseables.
    After: devuelve una lista de dicts to/status sin escribir estado ni emitir avisos.

    Cada objeto JSON completo se evalua por separado (una fila propia fusionada con una ajena no
    esconde el fallo ajeno). El ultimo recurso por subcadena se aplica a cada FRAGMENTO no parseable
    por separado, y se omite cuando ese fragmento es propio por su clave ``by``/``from`` = comms_alert
    (no por la palabra suelta: una fila ajena rota que solo MENCIONA comms_alert sigue contando).
    LIMITE DECLARADO: un UNICO fragmento que mezcla una cabecera propia y una cola ajena sin una segunda
    llave de objeto (``{"by":"comms_alert",...FAIL``) se descarta entero como propio, y el FAIL ajeno
    queda oculto; exige la carrera de escritura ya declarada en ledger_append. Como compromiso D18/D19,
    las anclas plausibles priorizan no perder la cola ajena, y se acepta/declarara el falso positivo
    residual cuando una llave seguida de comillas aparece dentro de una nota propia rota.
    """
    fused = re.compile(
        r'"resultado"\s*:\s*"(?:'
        + "|".join(re.escape(v) for v in sorted(failures))
        + r')"'
    )
    new = []
    for line in chunk.splitlines():
        if not line.strip():
            continue
        for kind, val in _split_line(line):
            if kind == "obj":
                found = None
                if isinstance(val, dict) and not _is_own(val):
                    found = _scan_failure(val, failures)
                if found:
                    new.append(found)
            elif not _RE_OWN_FRAGMENT.search(val) and (
                "FAIL" in val or "parent_not_active" in val or fused.search(val)
            ):
                new.append({"to": "?", "status": "FAIL (linea no parseable)"})
    return new


def scan(force, dry):  # noqa: C901 - scan keeps the fail-closed cursor transitions together.
    """Mira solo los bytes COMPLETOS (hasta el ultimo salto de linea) del ledger posteriores al ultimo escaneo.

    Before: configurado; ``send_with_ledger.py`` junto a este fichero.
    During: lee desde el offset guardado (primer uso = final del fichero), quita un BOM en el
        offset 0, y avisa de los fallos ajenos: prefijo FAIL de las filas antiguas y todo
        ``resultado`` del vocabulario cerrado salvo ``enviado``. Un offset no entero, negativo o MAYOR
        que el fichero (ledger encogido o sustituido) se trata como 0: relee todo y avisa una vez
        agrupado (el limite de 30 min acota el coste). DIFERENCIA AUTORIZADA frente a la version
        vigente, que saltaba al final y descartaba en silencio las filas FAIL no escaneadas (falso
        negativo = parada sin aviso); antes un offset no entero daba TypeError sin aviso.
        Un ledger solo crece por append: una sustitucion es hash distinto de los primeros
        ``stored_prefix_n`` bytes, o tamaño igual al guardado con mtime_ns distinto, o truncado
        por debajo del offset. Un crecimiento con prefijo igual no reinicia el cursor aunque cambie
        mtime_ns. El prefijo guardado crece con el ledger hasta 4096 bytes y no baja; limite
        conocido residual: una sustitucion mayor que el offset que conserva esos primeros 4096
        bytes no se detecta si el resto cambia.
        Un estado viejo sin identidad adopta la actual conservando el offset si sigue dentro del
        fichero; un estado corrupto relee desde 0, avisa ``estado ilegible`` y se reescribe.
    After: rc 0 avisado, 10 nada nuevo o agrupado, 2 aviso fallido, ledger ausente/ilegible o helper
        no cargable (con la causa en la salida; nunca "sin novedad").
    """
    try:
        failures = _failure_resultados()
        identity = _ledger_identity()
        size = identity["size"]
    except (HelperError, OSError) as exc:
        print(f"scan FALLO: {exc}")
        return 2
    state = load_state()
    state_corrupt = STATE_LOAD_STATUS == "corrupt"
    stored_identity = {
        "size": state.get("_ledger_size"),
        "mtime_ns": state.get("_ledger_mtime_ns"),
        "prefix_sha256": state.get("_ledger_prefix_sha256"),
        "prefix_n": state.get("_ledger_prefix_n"),
    }
    has_identity = (
        all(value is not None for value in stored_identity.values())
        and _is_int(stored_identity["prefix_n"])
        and stored_identity["prefix_n"] >= 0
    )
    compare_identity = (
        _ledger_identity(stored_identity["prefix_n"]) if has_identity else identity
    )
    replaced = has_identity and (
        compare_identity["prefix_sha256"] != stored_identity["prefix_sha256"]
        or (
            identity["size"] == stored_identity["size"]
            and identity["mtime_ns"] != stored_identity["mtime_ns"]
        )
    )
    offset = state.get("_last_scan_offset")
    if state_corrupt or replaced:
        offset = 0
    elif offset is None:
        offset = size
    elif not _is_int(offset) or offset < 0 or offset > size:
        offset = 0  # estado basura o ledger encogido/sustituido: se relee desde el principio (un aviso agrupado), nunca traceback ni filas FAIL descartadas
    try:
        with open(LEDGER, "rb") as fh:
            fh.seek(offset)
            raw = fh.read()
    except OSError as exc:
        print(f"scan FALLO: {exc}")
        return 2
    cut = raw.rfind(b"\n")
    consumed = cut + 1 if cut >= 0 else 0
    new_off = offset + consumed
    chunk = raw[:consumed].decode("utf-8", errors="replace")
    if offset == 0:
        chunk = chunk.removeprefix("\ufeff")
    new = _scan_chunk(chunk, failures)

    def setoff(s):
        current_identity = _ledger_identity()
        s["_last_scan_offset"] = new_off
        s["_ledger_size"] = current_identity["size"]
        s["_ledger_mtime_ns"] = current_identity["mtime_ns"]
        s["_ledger_prefix_sha256"] = current_identity["prefix_sha256"]
        s["_ledger_prefix_n"] = current_identity["prefix_n"]
        s.pop("_last_scan_ts", None)

    if state_corrupt and not new:
        rc = alert(
            "scan", "estado ilegible; 0 envios fallidos", "estado ilegible", force, dry
        )
        if rc != 2 and not dry:
            update_state(setoff)
        return rc
    if not new:
        if not dry:
            update_state(setoff)
        print(f"sin FAIL nuevos en el ledger (desde la posicion {offset})")
        return 10
    prefix = "estado ilegible; " if state_corrupt else ""
    what = f"{prefix}{len(new)} envio(s) fallido(s), ultimo hacia {new[-1]['to']}"
    error = (
        "estado ilegible; " + new[-1]["status"] if state_corrupt else new[-1]["status"]
    )
    rc = alert("scan", what, error, force, dry)
    # rc 10 = agrupado con el aviso de hace menos de 30 min: se consume; solo un aviso FALLIDO (rc 2) deja el offset donde estaba
    if rc != 2 and not dry:
        update_state(setoff)
    return rc


def main(argv=None):  # noqa: C901 - CLI dispatch keeps legacy and GO paths explicit.
    """CLI de comms_alert.

    Before: argumentos de linea de comandos (o ``argv``).
    During: resuelve el directorio de operacion y despacha resolve, ack, scan, event o alert.
    After: rc 0/10/2 del subcomando; 2 si el directorio de operacion no se resuelve.
    """
    ap = argparse.ArgumentParser(
        description="Aviso de escritorio por problema de comunicacion T3"
    )
    ap.add_argument(
        "--ops-dir",
        help=f"directorio de operacion (ledger y estado); por defecto ${OPS_DIR_ENV}",
    )
    ap.add_argument(
        "--flight-dir",
        help="directorio del vuelo que contiene diseno/COLA_PARA_USUARIO.md",
    )
    ap.add_argument("--what", help="llamada y destino que fallo")
    ap.add_argument("--error", default="parent_not_active")
    ap.add_argument(
        "--scan", action="store_true", help="avisa si hay FAIL nuevos en el ledger"
    )
    ap.add_argument(
        "--event",
        help="clave de la causa de parada (p. ej. decision-usuario, cupo-97, hilo-failed)",
    )
    ap.add_argument("--level", default="AVISO", help="URGENTE o AVISO")
    ap.add_argument("--title", default=None)
    ap.add_argument("--ask", help="id de una consulta C-8")
    ap.add_argument("--tipo")
    ap.add_argument("--que-pasa")
    ap.add_argument("--decision")
    ap.add_argument("--al-caducar")
    ap.add_argument("--efecto")
    ap.add_argument("--opcion", action="append")
    ap.add_argument("--recomendada", action="append")
    ap.add_argument("--caduca")
    ap.add_argument("--confirmar", help="id de una orden C-10")
    ap.add_argument("--orden")
    ap.add_argument("--alcance")
    ap.add_argument("--regla")
    ap.add_argument("--no-incluye")
    ap.add_argument(
        "--force", action="store_true", help="salta el limite de repeticion"
    )
    ap.add_argument(
        "--ack", help="reconoce una clave de evento: no se repite mientras siga activa"
    )
    ap.add_argument(
        "--resolve",
        help="la causa ya no existe: borra la clave (una recaida avisa de nuevo)",
    )
    ap.add_argument("--go-id", help="clave estable de una solicitud GO")
    ap.add_argument("--owner", help="propietario: AA-1..AAA-9999")
    ap.add_argument(
        "--sin-efecto", action="store_true", help="marca un GO cancelado sin efecto"
    )
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        configure(a.ops_dir)
    except OpsDirError as exc:
        print(f"comms_alert: {exc}", file=sys.stderr)
        return 2
    mode_options = [
        ("--scan", a.scan),
        ("--event", a.event is not None),
        ("--resolve", a.resolve is not None),
        ("--ack", a.ack is not None),
        ("--ask", a.ask is not None),
        ("--confirmar", a.confirmar is not None),
    ]
    selected_modes = [name for name, selected in mode_options if selected]
    if len(selected_modes) >= 2:
        print(
            "opciones incompatibles: " + ", ".join(selected_modes),
            file=sys.stderr,
        )
        return 2
    if a.resolve and a.what:
        print("--resolve no se combina con --what", file=sys.stderr)
        return 2
    if a.resolve and a.owner is not None and a.flight_dir is None:
        print("--owner con --resolve exige --flight-dir", file=sys.stderr)
        return 2
    if a.sin_efecto and (not a.resolve or not a.flight_dir):
        print(
            "--sin-efecto solo es valido con --resolve y --flight-dir", file=sys.stderr
        )
        return 2
    go_mode = (
        a.go_id is not None
        or a.flight_dir is not None
        or (a.owner is not None and a.event is None)
        or a.sin_efecto
    )
    try:
        if a.ask is not None:
            if a.confirmar is not None:
                print("--ask y --confirmar son incompatibles", file=sys.stderr)
                return 2
            return ask_question(a)
        if a.confirmar is not None:
            return confirmar_question(a)
        if go_mode:
            mixed = (
                a.event
                or a.ack
                or a.scan
                or (a.resolve and a.go_id is not None)
                or a.sin_efecto
                or a.error != "parent_not_active"
            )
            if a.resolve and (a.event or a.ack or a.scan or a.go_id is not None):
                print(
                    "--resolve no se combina con --event/--ack/--scan/--go-id",
                    file=sys.stderr,
                )
                return 2
            if a.go_id is None and not a.resolve:
                print(
                    "modo GO incompleto: --flight-dir/--owner/--sin-efecto exige --go-id o --resolve",
                    file=sys.stderr,
                )
                return 2
            if a.go_id is not None and (not a.what or not a.flight_dir or mixed):
                print(
                    "modo GO incompleto o mezclado: --go-id exige --what, --flight-dir y --owner",
                    file=sys.stderr,
                )
                return 2
            if a.resolve and not a.flight_dir:
                return resolve(a.resolve, a.dry_run, tell=True)
            if a.resolve:
                return go_resolve(
                    a.resolve, a.flight_dir, a.owner, a.dry_run, a.sin_efecto
                )
            return go_request(a.go_id, a.what, a.flight_dir, a.owner, a.dry_run)
        if a.resolve:
            return resolve(a.resolve, a.dry_run, tell=True)
        if a.ack:
            return ack(a.ack, a.dry_run)
        if a.scan:
            return scan(a.force, a.dry_run)
        if a.event:
            if not a.what:
                ap.error(
                    "--event exige --what (una frase con lo que hace falta del usuario)"
                )
            return event(
                a.event,
                a.level,
                a.title,
                a.what,
                a.force,
                a.dry_run,
                owner="manual",
                session_code=a.owner,
            )
        if not a.what:
            ap.error("falta --what o --scan")
        return alert(a.error, a.what, a.error, a.force, a.dry_run)
    except OSError as exc:
        print(f"comms_alert: I/O: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
