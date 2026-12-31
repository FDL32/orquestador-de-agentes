#!/usr/bin/env python3
# ruff: noqa: RUF100
"""Detectores deterministas de causas de parada de un vuelo (se ejecuta en CADA tick del latido).

Before: ``comms_alert.py`` y ``notify_user.ps1`` viven junto a este fichero (nunca se
    carga codigo del directorio de operacion). Hace falta un directorio de operacion
    existente y ABSOLUTO (``--ops-dir`` o ``FLIGHT_OPS_DIR``, sin resolver = rc 2) con el
    estado ``stall_state.json`` y el ultimo cupo ``quota_last.txt``; el directorio del
    vuelo (``--flight-dir`` o ``FLIGHT_DIR``) aporta la cola del usuario: sin resolver el
    detector de cola queda ciego y se AVISA (``detector-sin-config``).
During: solo lectura (git status, ficheros, disco), salvo la fila diaria de espacio libre
    en ``flight_coordination/disk_free_log.csv`` o en ``STALL_DISK_FREE_LOG``; avisa con ``comms_alert.event()`` y
    limita por clave. No llama a T3: lo que necesita estado de hilos lo mide el LLM del tick.
    Un detector ciego (cola ausente, git que no responde, configuracion invalida) avisa
    con AVISO (``detector-ciego-cola``, ``detector-ciego-git``, ``detector-sin-config``) y
    no borra las claves de las causas que no puede ver.
After: imprime una linea por hallazgo y un resumen. rc 0 = sin hallazgos, rc 1 = hubo
    hallazgos (avisados o ya avisados; ES NORMAL), rc 2 = el script o un aviso FALLO
    (``STALL_CHECK_BROKEN`` en la salida salvo aviso fallido): no se fie del silencio.
    En ``stall_state.json`` el latido escribe ``ts_latido`` (D25) y el contador ``motor_sucio``.
"""

import argparse  # noqa: I001 - dynamic sibling import follows
import calendar
import contextlib
import datetime as dt
import glob
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace

try:
    from . import check_obligaciones_diferidas as od
except ImportError:
    _od_path = Path(__file__).resolve().with_name("check_obligaciones_diferidas.py")
    _od_spec = importlib.util.spec_from_file_location(
        "_flight_obligaciones_validator", _od_path
    )
    if _od_path.is_file() and _od_spec is not None and _od_spec.loader is not None:
        od = importlib.util.module_from_spec(_od_spec)
        _od_spec.loader.exec_module(od)
    else:
        raise ImportError("no se pudo cargar check_obligaciones_diferidas.py") from None


_tick_trace_load_error: Exception | None = None
try:
    from . import tick_trace
except Exception as _tick_trace_exc:
    _tick_trace_load_error = _tick_trace_exc
    _tick_trace_path = Path(__file__).resolve().with_name("tick_trace.py")
    _tick_trace_spec = importlib.util.spec_from_file_location(
        "_flight_tick_trace", _tick_trace_path
    )
    if (
        _tick_trace_path.is_file()
        and _tick_trace_spec is not None
        and _tick_trace_spec.loader is not None
    ):
        try:
            tick_trace = importlib.util.module_from_spec(_tick_trace_spec)
            _tick_trace_spec.loader.exec_module(tick_trace)
        except Exception as _tick_trace_exc:
            _tick_trace_load_error = _tick_trace_exc
            tick_trace = None
    else:
        tick_trace = None


if tick_trace is not None:
    QUEUE_MOTIVES = tick_trace.QUEUE_MOTIVES
    LEGACY_QUEUE_MOTIVES = tick_trace.LEGACY_QUEUE_MOTIVES
    EAP_QUEUE_MOTIVES = tick_trace.EAP_QUEUE_MOTIVES
    QUEUE_MOTIVE_TABLE = tick_trace.QUEUE_MOTIVE_TABLE
    parse_queue_motive = tick_trace.parse_queue_motive
else:
    QUEUE_MOTIVES = frozenset()
    LEGACY_QUEUE_MOTIVES = frozenset()
    EAP_QUEUE_MOTIVES = frozenset()
    QUEUE_MOTIVE_TABLE = {}

    def parse_queue_motive(_raw):
        """Return no projection when the optional sibling trace module is unavailable."""
        return None


try:
    import scripts.check_backlog_contract as _backlog_contract
    from scripts.check_backlog_contract import (
        _DEPENDS_ON_ID_RE,
        _require,
        _terminal_ticket_states,
        _validate_reactivation,
        ensure_bound,
    )
except ImportError:
    _backlog_contract_path = (
        Path(__file__).resolve().parents[1] / "check_backlog_contract.py"
    )
    _backlog_contract_spec = importlib.util.spec_from_file_location(
        "_flight_backlog_contract", _backlog_contract_path
    )
    if (
        _backlog_contract_path.is_file()
        and _backlog_contract_spec is not None
        and _backlog_contract_spec.loader is not None
    ):
        _backlog_contract = importlib.util.module_from_spec(_backlog_contract_spec)
        _backlog_contract_spec.loader.exec_module(_backlog_contract)
        _DEPENDS_ON_ID_RE = _backlog_contract._DEPENDS_ON_ID_RE
        _require = _backlog_contract._require
        _terminal_ticket_states = _backlog_contract._terminal_ticket_states
        _validate_reactivation = _backlog_contract._validate_reactivation
        ensure_bound = _backlog_contract.ensure_bound
    else:
        _backlog_contract = None
        _DEPENDS_ON_ID_RE = None

        def _require(_pattern):
            raise RuntimeError("check_backlog_contract.py no disponible")

        def _terminal_ticket_states(_archive):
            return {}

        def _validate_reactivation(_status, _reactivation):
            return "check_backlog_contract.py no disponible"

        def ensure_bound(_root):
            return False, "check_backlog_contract.py no disponible"


def _bound_dependency_pattern():
    """Before: el modulo de contrato puede haber enlazado el prefijo;
    During: refleja ese patron y pasa por ``_require``; After: regex enlazada."""
    global _DEPENDS_ON_ID_RE
    _DEPENDS_ON_ID_RE = getattr(
        _backlog_contract, "_DEPENDS_ON_ID_RE", _DEPENDS_ON_ID_RE
    )
    return _require(_DEPENDS_ON_ID_RE)


_role_key_load_error: Exception | None = None
try:
    _role_key_path = (
        Path(__file__).resolve().with_name("roster_role_key.py")
    ).resolve()
    _role_key_name = "_flt_roster_role_key_" + str(_role_key_path).replace(
        "\\", "_"
    ).replace(":", "_")
    _role_key_spec = importlib.util.spec_from_file_location(
        _role_key_name, _role_key_path
    )
    if _role_key_spec is None or _role_key_spec.loader is None:
        raise ImportError("no se pudo cargar roster_role_key.py")
    _role_key_module = importlib.util.module_from_spec(_role_key_spec)
    _role_key_spec.loader.exec_module(_role_key_module)
    RosterRoleKeyError = _role_key_module.RosterRoleKeyError
    orchestrator_entry = _role_key_module.orchestrator_entry
    resolve_orchestrator_role = _role_key_module.resolve_orchestrator_role
    set_orchestrator_entry = _role_key_module.set_orchestrator_entry
except Exception as _role_key_exc:
    _role_key_load_error = _role_key_exc

    class RosterRoleKeyError(ValueError):
        """Fallback resolver error for an isolated FLT copy."""

    def orchestrator_entry(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def resolve_orchestrator_role(_roles, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error

    def set_orchestrator_entry(_roles, _entry, _error=_role_key_exc):
        raise RosterRoleKeyError("roster_role_key.py no disponible") from _error


OPS_DIR_ENV = "FLIGHT_OPS_DIR"
FLIGHT_DIR_ENV = "FLIGHT_DIR"
ENCARGOS_TR_ENV = "ENCARGOS_TR_FILE"
T3_NEW_ROWS_ENV = "T3_NEW_ROWS"
DISK_LOG_ENV = "STALL_DISK_FREE_LOG"
NO_WINDOW = 0x08000000
FREE_GB_DEFAULT = 80.0
DISK_LOG_HEADER = "ts_local,free_gb,used_gb,total_gb,by"
QUOTA_STALE_MIN = 40
QUOTA_SOFT_FALLBACK = 92
QUOTA_HARD_FALLBACK = 97
HEARTBEAT_STALE_S = 35 * 60
HEARTBEAT_KEY = "latido-muerto"
HEARTBEAT_OWNER = "task"
SIBLING_GLOBS = ("implantador-*", "triaje-*")
COLA_REL = Path("diseno") / "COLA_PARA_USUARIO.md"
GO_LINE_RE = re.compile(
    r"^- \[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    r"\[(?P<owner>[A-Z]{2,3}-[0-9]{1,4})\] ABIERTA BLOQUEA \| "
    r"(?P<id>go-[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?): (?P<what>.*)$"
)
GO_RESOLVED_RE = re.compile(
    r"^- \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] "
    r"\[[A-Z]{2,3}-[0-9]{1,4}\] RESUELTA(?:-SIN-EFECTO)? \| "
    r"(?P<id>go-[a-z0-9](?:[a-z0-9-]{0,59}[a-z0-9])?): .*$"
)
QUOTA_NAME = "quota_last.txt"
QUOTA_READ_MAX = 4096
DIAG_TICKS = 2
URGENTE_TICKS = 4
TICK_GAP_MAX_MIN = 30
CUPO_HECHO_DIAS = 8
COLA_TICK_MIN_SEPARATION_S = 60
VIGILANCE_PERIOD_S = 10 * 60
WATCHDOG_STATE_NAME = "watchdog_state.json"
OCIO_IM_MIN = 2
HUECO_MOTIVO_NAME = "HUECO_MOTIVO.json"
HUECO_FIRST_TICK_KEY = "hueco_puestos_first_tick"
HUECO_LAST_TICK_KEY = "hueco_puestos_last_tick"
HUECO_RELOJ_KEY = "hueco_reloj"
HUECO_RELOJ_AVISO_MIN = 30
HUECO_RELOJ_URGENTE_MIN = 45
HUECO_TYPES = ("IM", "TR")
SEGUNDA_MIRADA_MIN = 90
RECIBOS_SIN_LANZAR_MAX = 2
SEGUNDA_MIRADA_KEY = "segunda_mirada"
HUECO_MOTIVES = {"CONGELACION", "COLA_VACIA", "BLOQUEO_USUARIO", "SATURADO"}
HUECO_MOTIVE_MAX_MIN = 60
HUECO_FREEZE_MAX_H = 24
GRACIA_IM_MIN = 5
GRACIA_MIN = 15
EXPOSICION_H = 24
PAUSA_AVISO_H = 24
ILEGIBLES_MAX_FRAC = 0.5
HUERFANO_CAP_TICK = 10
CO_TOPE = 3
# P10 de .agent/rules/common/vuelo_pilares.md: topes explicitos de 3 CO, 2 TR, 2 IM
IM_TOPE = 2
TR_TOPE = 2
CO_GRACIA_MIN = 15
CO_TITLE_RE = re.compile(r"^CO-\d{1,4}(?:\s|$)")
CO_REPOSO_RE = re.compile(r"^CO-(\d{1,4})\s.*\ben reposo\b", re.IGNORECASE)
_SUPERVISORA_ORDER_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CO_TERMINAL_RUNS = frozenset(
    {"completed", "failed", "interrupted", "cancelled", "canceled"}
)
FLIGHT_ROSTER_NAME = "flight_roster.json"
DESTINOS_EQUIPO_RELPATH = Path(".agent") / "config" / "destinos_con_equipo.json"
ENCARGOS_TR_NAME = "ENCARGOS_TR.json"
STATE_NAME = "stall_state.json"
TASK_STATE_NAME = "task_state.json"
OWNED_PREFIXES = (
    "cupo-",
    "cola-",
    "ocio-con-cola",
    "git-",
    "disco",
    "hook-",
    "detector-",
    "huerfano-",
    "busqueda-huerfana-",
    "gasto-",
    "co-sin-asentar",
    "im-sin-asentar",
    "dependiente-elegible-",
    "asiento-generalizado-",
    "hueco-puestos",
    "hueco-ocioso-",
    "obligaciones-",
    "l6-",
    "im-tr-parado-",
    "fila-sin-archivar-",
    "carpetas-",
    "entrega-sin-integrar-",
    "opencode-mensaje-",
)
GIT_MARKERS = ("index.lock", "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD")

_CA = None
_ASIENTO = None
CFG = None
DETECTOR_NAMES = (
    "quota",
    "cola",
    "git",
    "ocio-con-cola",
    "disco",
    "hook",
    "hueco-puestos",
    "cola-despachable",
    "huerfano",
    "busqueda-huerfana",
)
DETECTOR_NAMES += ("presupuesto-nan",)
DETECTOR_NAMES += ("co-sin-asentar",)
DETECTOR_NAMES += ("im-sin-asentar",)
DETECTOR_NAMES += ("l6",)
DETECTOR_NAMES += ("indexador",)
DETECTOR_NAMES += ("obligaciones-citadas",)
DETECTOR_NAMES += ("im-tr-parado",)
DETECTOR_NAMES += ("dependientes-elegibles",)
DETECTOR_NAMES += ("asiento-generalizado-ciego",)
DETECTOR_NAMES += ("fila-sin-archivar",)
DETECTOR_NAMES += ("carpetas",)
DETECTOR_NAMES += ("entrega-sin-integrar",)
DETECTOR_NAMES += ("opencode-mensaje",)
OPENCODE_MESSAGE_WINDOW_MS = 24 * 60 * 60 * 1000
OPENCODE_MESSAGE_MAX_BYTES = 20_000_000
OPENCODE_MESSAGE_TIMEOUT_S = 30
P8_DETECTOR_NAME = "p8-sin-tr"
RETIRED_EVENT_KEYS = ("tarea-muerta", "celda-no-conforme", "im-ocioso")
ESPERA_WAIT_THRESHOLD_S = 2 * 60 * 60
ESPERA_OBSERVATIONS_RELPATH = Path(".agent") / "runtime" / "espera_observations.json"
ESPERA_OBSERVATIONS_ARCHIVE_RELPATH = (
    Path(".agent") / "runtime" / "archive" / "espera_observations.json"
)
GENERALIZED_SEAT_LIVE_STATES = frozenset(
    {
        "pending",
        "blocked",
        "deferred",
        "ready-for-review",
        "awaiting-manager",
        "completed-partial",
    }
)
GENERALIZED_SEAT_ACTIVE_STATES = frozenset({"en_curso", "en curso", "activa"})


def _search_threshold(raw):
    """Parse one user-owned search-process threshold without inventing a fallback.

    Before: ``raw`` is an optional environment value supplied by the user.
    During: accept only a finite non-negative number.
    After: return the numeric threshold or ``None`` when it is absent/invalid.
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _parse_t3_n(raw):
    """Parse the configured T3 backlog threshold without inventing a default.

    Before: ``raw`` is the CLI or environment value for the T3 new-row threshold.
    During: accept only a decimal integer whose value is non-negative.
    After: return the configured integer or raise ``ValueError`` for absent,
        fractional, non-numeric, negative, or otherwise invalid input.
    """
    if raw is None or not re.fullmatch(r"[0-9]+", str(raw).strip()):
        raise ValueError(f"{T3_NEW_ROWS_ENV} invalido (entero finito no negativo)")
    try:
        value = int(str(raw).strip(), 10)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"{T3_NEW_ROWS_ENV} invalido (entero finito no negativo)"
        ) from exc
    if value < 0:
        raise ValueError(f"{T3_NEW_ROWS_ENV} invalido (entero finito no negativo)")
    return value


NAN_POOL_CREDITS = 14000.0
NAN_POOL_PROVIDERS = frozenset({"", "nan", "nan_api"})
NAN_RESET_AT = "2026-12-07T00:00:00+00:00"
NAN_UNKNOWN_KEY = "nan_unknown_streak"
NAN_SOURCE_ENV = ("NAN_OPENCODE_DB", "NAN_KILO_DB")
NAN_AGENTS_ENV = "NAN_AGENTS_JSON"
_CELL_CHECKER = None
_INDEXER_PROBE = None


def _load_indexer_probe():
    """Carga el modulo de registro por ruta para soportar imports aislados."""
    global _INDEXER_PROBE
    if _INDEXER_PROBE is None:
        path = Path(__file__).resolve().with_name("indexer_registry_probe.py")
        spec = importlib.util.spec_from_file_location("indexer_registry_probe", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"no se pudo cargar {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _INDEXER_PROBE = module
    return _INDEXER_PROBE


def read_indexer_registry(**kwargs):
    """Delega en el lector unico de WorkingSetRules, sin duplicar la apertura."""
    return _load_indexer_probe().read_indexer_registry(**kwargs)


def _load_alert():
    """Carga ``comms_alert.py`` de junto a ESTE fichero (D17), una sola vez.

    Before: ``comms_alert.py`` existe junto a ``__file__``.
    During: importlib por ruta; nunca busca en el directorio de operacion.
    After: devuelve el modulo (cacheado); propaga la excepcion de carga.
    """
    global _CA
    if _CA is None:
        path = Path(__file__).resolve().with_name("comms_alert.py")
        spec = importlib.util.spec_from_file_location("comms_alert", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CA = mod
    return _CA


def _load_cell_checker():
    """Carga el comprobador de celdas por ruta del motor.

    Before: ``check_cell_conformance.py`` vive junto a este detector.
    During: usa importlib para conservar el aislamiento de imports del vuelo.
    After: devuelve el modulo cacheado o propaga el fallo de carga al aislador.
    """
    global _CELL_CHECKER
    if _CELL_CHECKER is None:
        path = Path(__file__).resolve().with_name("check_cell_conformance.py")
        spec = importlib.util.spec_from_file_location("check_cell_conformance", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"no se pudo cargar {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _CELL_CHECKER = module
    return _CELL_CHECKER


def _load_asiento():
    """Carga ``asiento_sesiones.py`` de forma perezosa y cacheada.

    Before: el modulo hermano puede no estar presente en copias aisladas del detector.
    During: importa por ruta sin depender del directorio actual.
    After: devuelve el modulo cargado o propaga el fallo de carga.
    """
    global _ASIENTO
    if _ASIENTO is None:
        path = Path(__file__).resolve().with_name("asiento_sesiones.py")
        spec = importlib.util.spec_from_file_location("asiento_sesiones", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"no se pudo cargar {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _ASIENTO = module
    return _ASIENTO


def _sesion_viva(thread_id):
    """Consulta si un hilo tiene trabajo vivo medible.

    Before: ``CFG`` contiene el almacen del tick.
    During: delega en ``asiento_sesiones`` salvo en modos ciegos.
    After: devuelve false ante cualquier fallo, conservando el contrato del detector.
    """
    if getattr(CFG, "sin_asiento", False):
        return False
    try:
        return _load_asiento().esta_viva(CFG.store, thread_id)
    except Exception:
        return False


def _load_json_dict(path):
    """Lee un JSON que debe ser un diccionario; cualquier otra forma = ``{}``.

    Before: ``path`` es un Path (puede no existir).
    During: lee con utf-8-sig (tolera BOM) y parsea.
    After: dict; vacio si el fichero falta, no se lee, no es JSON, no es un objeto o es
        tan anidado que desborda el parser.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _state():
    """Carga el estado persistente del latido.

    Before: ``CFG.state`` apunta a ``stall_state.json``.
    During: delega en ``_load_json_dict`` para leer utf-8-sig y tolerar entradas ilegibles.
    After: devuelve un diccionario o ``{}`` si el fichero falta, es invalido o no es objeto.
    """
    return _load_json_dict(CFG.state)


def _count(value):
    """Normaliza el contador persistido de un worktree sucio.

    Before: ``value`` puede tener cualquier tipo por proceder del estado JSON.
    During: acepta solo un entero no booleano entre cero y un millon exclusivo.
    After: devuelve el entero aceptado o ``0`` para cualquier otra forma.
    """
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**6:
        return value
    return 0


def _is_finite(value):
    """Comprueba si un valor es un numero finito y no booleano.

    Before: ``value`` puede ser cualquier objeto del estado.
    During: valida ``int`` o ``float`` no booleano y aplica ``math.isfinite`` dentro
        de una guarda contra el desborde de conversion a ``float``.
    After: devuelve ``True`` solo para numeros finitos convertibles a ``float``;
        devuelve ``False`` para booleanos, objetos de otro tipo, valores no finitos
        y enteros cuyo ``float()`` desborda, sin propagar ``OverflowError``.
    """
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_ENCARGOS_REQUIRED = ("id", "bloque", "prioridad", "zona", "estado", "dueno")
_ENCARGOS_CLOSED = frozenset(
    {
        "cerrado",
        "cerrada",
        "completed",
        "completado",
        "resuelto",
        "resuelta",
        "cancelado",
        "cancelada",
    }
)
_RUN_CONFIRMED = frozenset(
    {"queued", "starting", "started", "running", "completed", "success", "succeeded"}
)


def _valid_encargo(row):
    """Validate the six-field ENCARGOS_TR row contract.

    Before: ``row`` is one decoded JSON value from the flight-owned queue.
    During: require the six named fields, textual identities, and a finite
        non-negative numeric priority.
    After: return ``True`` only for a complete row; never coerce bad input.
    """
    if not isinstance(row, dict) or any(key not in row for key in _ENCARGOS_REQUIRED):
        return False
    if any(
        not isinstance(row[key], str) or not row[key].strip()
        for key in ("id", "bloque", "zona", "estado", "dueno")
    ):
        return False
    priority = row["prioridad"]
    return (
        isinstance(priority, (int, float))
        and not isinstance(priority, bool)
        and _is_finite(priority)
        and priority >= 0
    )


def _read_encargos_tr(path, n):  # noqa: C901 - six-field queue and T1/T2/T3 gates
    """Read and measure the flight-owned ``ENCARGOS_TR`` JSON file.

    Before: ``path`` is the externally supplied flight file and ``n`` is the
        validated T3 threshold; the motor never writes this source.
    During: read ``{"encargos": [...]}``, validate every row's ``id``,
        ``bloque``, ``prioridad``, ``zona``, ``estado`` and ``dueno`` fields,
        then expose T1 (current block), T2 (next block), and T3 (backlog
        freshness only when no flight pass occurred or ``filas_nuevas >= n``).
    After: return a measurement dictionary. Missing/unreadable/invalid input
        is ``NO_MEDIDO``; readable input with no open rows is ``COLA_VACIA``;
        readable open work is ``PENDIENTE``. No file or state is mutated.
    """
    base = {
        "estado": "NO_MEDIDO",
        "motivo": "fuente ausente",
        "rows": [],
        "abiertos": [],
        "t1_count": 0,
        "t2_count": 0,
        "t3_count": 0,
        "t3_estado": "NO_MEDIDO",
        "t3_n": n,
        "t1_zonas_disjuntas": False,
        "lanzamientos": [],
    }
    if path is None or not Path(path).is_file():
        return base
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (
        OSError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
        RecursionError,
    ) as exc:
        base["motivo"] = f"fuente ilegible: {type(exc).__name__}"
        return base
    if not isinstance(payload, dict) or not isinstance(payload.get("encargos"), list):
        base["motivo"] = "formato ilegible: se esperaba encargos[]"
        return base
    lanzamientos = payload.get("lanzamientos", [])
    if not isinstance(lanzamientos, list):
        base["motivo"] = "lanzamientos ilegible: se esperaba una lista"
        return base
    rows = payload["encargos"]
    if not all(_valid_encargo(row) for row in rows):
        base["motivo"] = "fila ilegible: faltan campos ENCARGOS_TR"
        return base
    open_rows = [
        row for row in rows if row["estado"].strip().casefold() not in _ENCARGOS_CLOSED
    ]
    base.update(
        {
            "rows": rows,
            "abiertos": open_rows,
            "lanzamientos": lanzamientos,
        }
    )
    if not open_rows:
        base.update({"estado": "COLA_VACIA", "motivo": "sin encargos abiertos"})
        return base

    blocks = sorted({row["bloque"] for row in open_rows})
    current = payload.get("bloque_vigente") or blocks[0]
    following = payload.get("bloque_siguiente")
    if following is None:
        following = next((block for block in blocks if block != current), None)
    t1_rows = [row for row in open_rows if row["bloque"] == current]
    t2_rows = [row for row in open_rows if row["bloque"] == following]
    t1_zones = [row["zona"] for row in t1_rows]
    zone_owners = {}
    disjoint = True
    for row in t1_rows:
        owner = zone_owners.setdefault(row["zona"], row["dueno"])
        if owner != row["dueno"]:
            disjoint = False
    base.update(
        {
            "estado": "PENDIENTE",
            "motivo": "encargos abiertos",
            "bloque_vigente": current,
            "bloque_siguiente": following,
            "t1_count": len(t1_rows),
            "t2_count": len(t2_rows),
            "t1_zonas_disjuntas": len(t1_zones) == len(set(t1_zones)) and disjoint,
        }
    )
    passed = payload.get("pasada_vuelo")
    new_rows = payload.get("filas_nuevas")
    invalid_new_rows = new_rows is not None and (
        isinstance(new_rows, bool) or not isinstance(new_rows, int) or new_rows < 0
    )
    if (
        not isinstance(passed, bool)
        or (passed is True and new_rows is None)
        or invalid_new_rows
    ):
        base["t3_estado"] = "NO_MEDIDO"
    elif not passed or new_rows >= n:
        base["t3_estado"] = "VIGENTE"
        base["t3_count"] = len(open_rows)
    else:
        base["t3_estado"] = "OMITIDO"
    base["pasada_vuelo"] = passed
    base["filas_nuevas"] = new_rows
    return base


def _is_role_vivo(session, role, settled_lookup, checker):
    """Apply the canonical active/settled liveness rule to one role.

    Before: ``session`` is a registry row and ``settled_lookup`` is the
        read-only T3 settlement callable.
    During: use ``checker.is_im_vivo`` for IM and its exact role-substituted
        equivalent for TR, preserving the same active and unsettled gates.
    After: return a boolean without mutating the session or T3 store.
    """
    if role == "implantacion":
        return checker.is_im_vivo(session, settled_lookup)
    return (
        session.get("role") == role
        and checker.is_activa(session.get("status"))
        and not settled_lookup(session.get("threadId"))
    )


def _supervisora_identity(sessions):
    """Index registry sessions by their stable code and thread identity.

    Before: ``sessions`` is the decoded registry session list.
    During: retain dictionary rows addressable by either ``code`` or ``threadId``.
    After: return an identity map used only for supervisor ownership resolution.
    """
    identity = {}
    for session in sessions:
        if not isinstance(session, dict):
            continue
        for key in ("code", "threadId"):
            value = session.get(key)
            if isinstance(value, str) and value:
                identity[value] = session
    return identity


def _has_supervisora_order(session):
    """Return whether a row carries its own valid supervisor order UUID.

    Before: ``session`` is a registry row that may contain cell assignment data.
    During: read exactly ``celda_asignacion.orden.messageId`` and validate its UUID shape.
    After: return a boolean without accepting inherited or alternate order fields.
    """
    try:
        message_id = session["celda_asignacion"]["orden"]["messageId"]
    except (KeyError, TypeError):
        return False
    return isinstance(message_id, str) and bool(
        _SUPERVISORA_ORDER_UUID_RE.fullmatch(message_id)
    )


def _has_supervisora_marker(session):
    """Return whether a row carries its exact supervisor-post note marker.

    Before: ``session`` may have any JSON-compatible value in ``nota`` or
        ``reporta_a``.
    During: split a textual note into trimmed pipe-delimited segments and
        compare one segment with the row's literal ``reporta_a`` value.
    After: return false for malformed or non-textual marker data.
    """
    reporta_a = session.get("reporta_a")
    nota = session.get("nota")
    if not isinstance(reporta_a, str) or not reporta_a:
        return False
    if not isinstance(nota, str):
        return False
    marker = f"puesto_supervisora:{reporta_a}"
    return any(segment.strip() == marker for segment in nota.split("|"))


def _is_supervisora_puesto(session, identity):
    """Return whether an IM/TR row belongs to the ordered supervisor post.

    Before: ``session`` is an IM/TR registry row and ``identity`` resolves registry ids.
    During: require a supervisor parent, the row's own valid order marker, and
        its exact written supervisor-post note marker.
    After: return true only for an explicitly marked, ordered supervisor-owned row.
    """
    if session.get("role") not in ("implantacion", "triaje"):
        return False
    parent = identity.get(session.get("reporta_a"))
    return (
        isinstance(parent, dict)
        and parent.get("role") == "supervisora"
        and _has_supervisora_order(session)
        and _has_supervisora_marker(session)
    )


def _live_im_tr_split(sessions, settled_lookup, checker):
    """Split live IM/TR rows between coordinator and supervisor posts.

    Before: ``sessions`` and liveness dependencies come from the production readers.
    During: apply canonical liveness, then classify by supervisor ownership.
    After: return coordinator and supervisor lists in IM/TR order.
    """
    identity = _supervisora_identity(sessions)
    live_ims = checker.live_ims(sessions, settled_lookup)
    live_trs = [
        session
        for session in sessions
        if _is_role_vivo(session, "triaje", settled_lookup, checker)
    ]
    coord_ims = [
        session for session in live_ims if not _is_supervisora_puesto(session, identity)
    ]
    sup_ims = [
        session for session in live_ims if _is_supervisora_puesto(session, identity)
    ]
    coord_trs = [
        session for session in live_trs if not _is_supervisora_puesto(session, identity)
    ]
    sup_trs = [
        session for session in live_trs if _is_supervisora_puesto(session, identity)
    ]
    return coord_ims, coord_trs, sup_ims, sup_trs


def _live_im_tr(sessions, settled_lookup, checker):
    """Return live IM and TR rows using the shared liveness semantics.

    Before: ``sessions`` and the settlement lookup come from the canonical
        registry/T3 readers.
    During: call the canonical IM filter and the role-substituted TR predicate.
    After: return ``(live_ims, live_trs)`` as new lists.
    """
    coord_ims, coord_trs, _sup_ims, _sup_trs = _live_im_tr_split(
        sessions, settled_lookup, checker
    )
    return coord_ims, coord_trs


def p8_sin_tr(im_live, tr_live, dispatchable_im=0, dispatchable_tr=0):
    """Evaluate the one-tick P8-SIN-TR predicate.

    Before: counts are measured from the flight registry/T3 and current queue
        observation, not from a two- or four-tick streak.
    During: require fewer than two live IM, zero live TR, and zero dispatchable
        IM or TR work.
    After: return the pure boolean predicate result.
    """
    return (
        im_live < IM_TOPE
        and tr_live == 0
        and dispatchable_im == 0
        and dispatchable_tr == 0
    )


_MISSING_RUN_PAYLOAD = object()


def _cancelled_run_never_started(payload_json):
    """WOT-2026-579a: return whether a cancelled run explicitly records no start.

    Before: ``payload_json`` is the optional payload column from a projection
        run, or ``_MISSING_RUN_PAYLOAD`` when the legacy schema lacks it.
    During: decode a JSON object and require the explicit ``startedAt`` key
        with a JSON ``null`` value; malformed or incomplete payloads are kept.
    After: return ``True`` only for the safe-to-ignore cancelled-run shape.
    """
    if payload_json is _MISSING_RUN_PAYLOAD:
        return False
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return (
        isinstance(payload, dict)
        and "startedAt" in payload
        and payload["startedAt"] is None
    )


def _confirmed_run_ids(connection):  # noqa: C901 - projection and fail-closed gates are one contract
    """WOT-2026-579a: return thread ids with a latest confirmed run in T3.

    Before: ``connection`` is the read-only connection returned by
        ``check_cell_conformance._store_lookup``.
    During: select the highest ordinal run per thread, ignoring only a
        cancelled run whose readable payload explicitly contains
        ``startedAt: null``, and retain confirmed, non-terminal launch statuses.
    After: return a set of thread ids; malformed or unavailable run data yields
        an empty set so a launch cannot be falsely declared.
    """
    latest = {}
    try:
        try:
            rows = connection.execute(
                "SELECT thread_id, status, ordinal, payload_json "
                "FROM orchestration_v2_projection_runs"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such column: payload_json" not in str(exc).casefold():
                raise
            rows = connection.execute(
                "SELECT thread_id, status, ordinal FROM orchestration_v2_projection_runs"
            ).fetchall()
        for row in rows:
            if len(row) not in (3, 4):
                return set()
            thread_id, status, ordinal = row[0], row[1], row[2]
            if not isinstance(thread_id, str) or not isinstance(status, str):
                return set()
            if isinstance(ordinal, bool) or not isinstance(ordinal, (int, float)):
                return set()
            if isinstance(ordinal, float) and not ordinal.is_integer():
                return set()
            ordinal_value = int(ordinal)
            status_value = status.casefold()
            payload_json = row[3] if len(row) == 4 else _MISSING_RUN_PAYLOAD
            if status_value == "cancelled" and _cancelled_run_never_started(
                payload_json
            ):
                continue
            previous = latest.get(thread_id)
            if previous is None or ordinal_value > previous[0]:
                latest[thread_id] = (ordinal_value, status_value)
    except (sqlite3.Error, TypeError, ValueError):
        return set()
    return {
        thread_id
        for thread_id, (_, status) in latest.items()
        if status in _RUN_CONFIRMED
    }


def is_declared_launch(kind, launch_id, sessions, settled_lookup, connection, used_ids):
    """Purely validate one IM_LANZADO/TR_LANZADO declaration.

    Before: ``sessions`` is the flight registry, ``connection`` is the T3
        projection, and ``used_ids`` records ids already claimed in this tick.
    During: require a unique id, a live session under the canonical role
        predicate, and a confirmed latest T3 run for that session's thread.
    After: return ``True`` only when all gates pass; never mutate inputs or
        launch a session.
    """
    if kind not in {"IM", "TR"} or not isinstance(launch_id, str) or not launch_id:
        return False
    try:
        reused = launch_id in used_ids
    except (TypeError, AttributeError):
        return False
    if reused:
        return False
    checker = _load_cell_checker()
    role = "implantacion" if kind == "IM" else "triaje"
    session = next(
        (
            item
            for item in sessions
            if isinstance(item, dict)
            and launch_id in {item.get("code"), item.get("threadId")}
            and item.get("role") == role
        ),
        None,
    )
    if session is None or not _is_role_vivo(session, role, settled_lookup, checker):
        return False
    return session.get("threadId") in _confirmed_run_ids(connection)


def _trace_dispatchables():
    """Read the latest optional dispatchable-count observation from tick trace.

    Before: ``CFG.tick_trace`` is the flight-owned JSONL trace, if configured.
    During: read only the last valid JSON object and accept either the explicit
        ``despachables`` mapping or the legacy aggregate ``cola_despachable``.
    After: return non-negative ``(im, tr)`` counts; absent/invalid trace means
        zero currently dispatchable items for the P8 one-tick predicate.
    """
    if getattr(CFG, "tick_trace", None) is None:
        return 0, 0
    try:
        records = CFG.tick_trace.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, 0
    for raw in reversed(records):
        try:
            record = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        values = record.get("despachables")
        if isinstance(values, dict):
            result = []
            for key in ("im", "tr"):
                value = values.get(key, 0)
                result.append(
                    value
                    if isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 0
                    else 0
                )
            return tuple(result)
        value = record.get("cola_despachable", 0)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return 0, value
        return 0, 0
    return 0, 0


def _p8_gap_report():
    """Build the single-command P8 gaps report and its one-tick finding.

    Before: ``CFG`` contains resolved flight paths and a validated ``t3_n``.
    During: measure liveness, dispatchables, ENCARGOS_TR T1/T2/T3 and optional
        launch declarations; select only matrix values supported by evidence.
    After: return ``(report, found)`` without launching, notifying, or mutating
        any source; ``found`` is either empty or one ``p8-sin-tr`` AVISO.
    """
    n = CFG.t3_n
    report = {"t3_n": n, "estado_medicion": "NO_MEDIDO", "cola_motivo": "NO_MEDIDO"}
    if (
        CFG.registry is None
        or not CFG.registry.is_file()
        or CFG.store is None
        or not CFG.store.is_file()
    ):
        return report, []
    try:
        checker = _load_cell_checker()
        sessions = checker._registry(CFG.registry)
        connection, _, settled = checker._store_lookup(CFG.store)
    except Exception:
        return report, []
    try:
        live_ims, live_trs = _live_im_tr(sessions, settled, checker)
        dispatchable_im, dispatchable_tr = _rs1_measure()
        queue = _read_encargos_tr(CFG.encargos_tr, n)
        claimed = set()
        actions = []
        for launch in queue.get("lanzamientos", []):
            if not isinstance(launch, dict):
                continue
            kind = launch.get("tipo") or launch.get("kind")
            launch_id = launch.get("id")
            if is_declared_launch(
                kind, launch_id, sessions, settled, connection, claimed
            ):
                claimed.add(launch_id)
                actions.append(f"{kind}_LANZADO {launch_id}")
        action = (
            actions[0]
            if actions
            else (
                queue["estado"]
                if queue["estado"] in {"NO_MEDIDO", "COLA_VACIA"}
                else None
            )
        )
        if (
            action is not None
            and action not in {"NO_MEDIDO", "COLA_VACIA"}
            and parse_queue_motive(action) is None
        ):
            action = None
        tr_target = TR_TOPE if CFG.c1_approved else 1
        if (dispatchable_im is not None and dispatchable_im > 0) or (
            dispatchable_tr is not None and dispatchable_tr > 0
        ):
            p8 = False
        elif dispatchable_im is not None and dispatchable_tr is not None:
            p8 = p8_sin_tr(
                len(live_ims), len(live_trs), dispatchable_im, dispatchable_tr
            )
        else:
            p8 = "NO_MEDIDO"
        report.update(
            {
                "estado_medicion": "MEDIDO",
                "im_vivos": len(live_ims),
                "tr_vivos": len(live_trs),
                "hueco_im": max(IM_TOPE - len(live_ims), 0),
                "hueco_tr": max(tr_target - len(live_trs), 0),
                "despachables_im": (
                    dispatchable_im if dispatchable_im is not None else "NO_MEDIDO"
                ),
                "despachables_tr": (
                    dispatchable_tr if dispatchable_tr is not None else "NO_MEDIDO"
                ),
                "cola_motivo": queue["estado"],
                "t1_count": queue["t1_count"],
                "t1_zonas_disjuntas": queue["t1_zonas_disjuntas"],
                "t2_count": queue["t2_count"],
                "t3_count": queue["t3_count"],
                "t3_estado": queue["t3_estado"],
                "accion": action,
                "p8_sin_tr": p8,
            }
        )
        found = []
        if p8 is True:
            found.append(
                (
                    "p8-sin-tr",
                    "AVISO",
                    "P8-SIN-TR: menos de dos IM vivos, cero TR vivos y cero despachables",
                )
            )
        return report, found
    finally:
        connection.close()


def check_p8_sin_tr(out, st):
    """Emit the explicit one-tick P8-SIN-TR detector finding.

    Before: normal detector configuration contains a readable registry and T3
        store; ``st`` is the current heartbeat state.
    During: reuse the canonical live-session measurement and RS1 lane
        measurements; absent datum is ``NO_MEDIDO``, never zero (H4), with no
        streak or persistent counter.
    After: return one ``AVISO`` when P8 holds, otherwise an empty list; no
        session is launched and no state is written.
    """
    del st
    if (
        CFG.registry is None
        or not CFG.registry.is_file()
        or CFG.store is None
        or not CFG.store.is_file()
    ):
        out["p8_sin_tr_ciego"] = "registry/store no medido"
        return []
    checker = _load_cell_checker()
    sessions = checker._registry(CFG.registry)
    connection, _, settled = checker._store_lookup(CFG.store)
    try:
        live_ims, live_trs = _live_im_tr(sessions, settled, checker)
    finally:
        connection.close()
    dispatchable_im, dispatchable_tr = _rs1_measure()
    out.update(
        {
            "p8_im_vivos": len(live_ims),
            "p8_tr_vivos": len(live_trs),
            "p8_despachables_im": (
                dispatchable_im if dispatchable_im is not None else "NO_MEDIDO"
            ),
            "p8_despachables_tr": (
                dispatchable_tr if dispatchable_tr is not None else "NO_MEDIDO"
            ),
        }
    )
    if (dispatchable_im is not None and dispatchable_im > 0) or (
        dispatchable_tr is not None and dispatchable_tr > 0
    ):
        return []
    if dispatchable_im is None or dispatchable_tr is None:
        out["p8_sin_tr_ciego"] = "NO_MEDIDO"
        return []
    if p8_sin_tr(len(live_ims), len(live_trs), dispatchable_im, dispatchable_tr):
        return [
            (
                "p8-sin-tr",
                "AVISO",
                "P8-SIN-TR: menos de dos IM vivos, cero TR vivos y cero despachables",
            )
        ]
    return []


def _git(path, *args, raw=False):
    """Ejecuta git (ruta absoluta de ``shutil.which``) y devuelve (rc, stdout).

    Before: ``path`` es un directorio; git esta en el PATH.
    During: ``git -C path args`` con timeout de 30 s y sin ventana (en Windows),
        en texto salvo cuando ``raw`` pide bytes.
    After: con ``raw=False`` devuelve (returncode, stdout sin espacios), y con
        ``raw=True`` (returncode, stdout bytes); FileNotFoundError si no hay git
        y TimeoutExpired si no responde.
    """
    exe = shutil.which("git")
    if exe is None:
        raise FileNotFoundError("git no esta en el PATH")
    flags = NO_WINDOW if os.name == "nt" else 0
    r = subprocess.run(  # noqa: S603 - ruta absoluta de git, argumentos propios
        [exe, "-C", str(path), *args],
        capture_output=True,
        text=not raw,
        timeout=30,
        creationflags=flags,
        check=False,
    )
    if raw:
        return r.returncode, r.stdout or b""
    return r.returncode, (r.stdout or "").strip()


def _quota_accounts(text):
    """Parsea las cuentas de quota_tick y separa validas de cuentas marcadas.

    Before: ``text`` es la salida de una linea ``QUOTA ... | <cuenta> <ventana> <pct>%[ STALE] | ...``.
    During: por cuenta (hasta el siguiente ``|``) toma el ULTIMO token ``<algo>%`` (el productor
        imprime ``<cuenta> <ventana> <pct>%`` y la ventana va cruda, puede contener ``N%``) y lo
        lee ENTERO como imprime Python el ``block_pct`` crudo: entero, decimal (97.0, 92.5), con
        signo y con exponente (1e+20, 1e-05, 1.5e+300, 1E5); un valor entero exacto se devuelve int.
        ``STALE`` y ``NO_MEDIDO`` marcan una cuenta; una cuenta marcada no entra en las validas.
    After: ``(pcts, sin_pct, stale, desconocida, account_pcts, validas, marcadas, mal_formada)``;
        las cinco primeras posiciones conservan su semantica historica, ``validas`` contiene
        ``(cuenta, pct)`` sin marca y finitos, ``marcadas`` contiene ``(cuenta, marca)`` y
        ``mal_formada`` indica una cuenta conocida sin marca y sin ultimo token finito.
        El segmento codex se excluye por prefijo y quota_tick sanea ``|`` dentro de su parte informativa.
    """
    pcts, sin_pct, stale, desconocida, account_pcts = [], False, False, False, []
    validas, marcadas, mal_formada = [], [], False
    for segment in text.split("|")[1:]:
        if re.match(r"\s*codex(?:\s|$)", segment):
            continue
        m = re.match(r"\s*(?:alvarovans|brabander)(?=\s)(.*)", segment)
        if m is None:
            desconocida = desconocida or re.search(r"\S+%", segment) is not None
            continue
        rest = m.group(1)
        stale = stale or re.search(r"\bSTALE\b", rest) is not None
        marca_match = re.search(r"\b(STALE|NO_MEDIDO)\b", rest)
        marca = marca_match.group(1) if marca_match else None
        cuenta = m.group(0).split()[0]
        # el pct es el ULTIMO token: la ventana se imprime cruda y puede contener "N%"
        toks = re.findall(r"\S+%", rest)
        num = (
            re.fullmatch(r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)%", toks[-1])
            if toks
            else None
        )
        value = float(num.group(1)) if num else math.inf
        if math.isfinite(value):
            normalized = int(value) if value.is_integer() else value
            pcts.append(normalized)
            account_pcts.append((cuenta, normalized))
            if marca:
                marcadas.append((cuenta, marca))
            else:
                validas.append((cuenta, normalized))
        else:
            sin_pct = True
            if marca:
                marcadas.append((cuenta, marca))
            else:
                mal_formada = True
    return (
        pcts,
        sin_pct,
        stale,
        desconocida,
        account_pcts,
        validas,
        marcadas,
        mal_formada,
    )


def check_quota(out):  # noqa: C901 - source gates stay explicit
    """Detector de cupo: lee ``quota_last.txt`` (salida de quota_tick.py).

    Before: ``CFG.quota`` apunta al fichero (o es None si la configuracion era invalida).
    During: lee como mucho ``QUOTA_READ_MAX + 1`` caracteres; si la lectura supera la cota,
        queda ciego + ``cupo-no-medido`` sin truncar en silencio. Ausente = ciego + ``cupo-no-medido``;
        sin porcentajes (o una cuenta sin el suyo) = ciego + ``cupo-ilegible``; una lectura
        parcial reciente no queda ciega y emite un unico ``cupo-cuenta-sin-medida`` por sus
        cuentas marcadas; mas de 40 min, cabecera ``QUOTA NO_MEDIDO`` o una cuenta ``STALE``
        conserva el comportamiento ciego; maximo >= 97 URGENTE, >= 92 AVISO.
    After: lista de (clave, nivel, texto); ``out`` recibe ``ciego_cupo`` y ``cupo_max``. Un cupo
        ciego no borra las claves ``cupo-*`` ya avisadas (lo impide el reconcile).
    """
    q = CFG.quota
    if q is None:
        out["ciego_cupo"] = True
        out["cupo_max"] = None
        return []
    if not q.exists():
        out["ciego_cupo"] = True
        out["cupo_max"] = None
        return [
            (
                "cupo-no-medido",
                "AVISO",
                "Cupo sin medir: no existe la salida de quota_tick.py",
            )
        ]
    age_min = (time.time() - q.stat().st_mtime) / 60
    with q.open("r", encoding="utf-8", errors="replace") as stream:
        text = stream.read(QUOTA_READ_MAX + 1)
    if len(text) > QUOTA_READ_MAX:
        out["ciego_cupo"] = True
        out["cupo_max"] = None
        return [
            (
                "cupo-no-medido",
                "AVISO",
                f"La salida del cupo supera la cota de lectura de {QUOTA_READ_MAX} caracteres",
            )
        ]
    (
        pcts,
        sin_pct,
        stale,
        desconocida,
        account_pcts,
        validas,
        marcadas,
        mal_formada,
    ) = _quota_accounts(text)
    declara = re.search(r"\bNO_MEDIDO\b", text.split("|", 1)[0]) is not None
    razones = _quota_reasons(age_min, declara, stale)
    ilegible = (not pcts or sin_pct) and not declara
    parcial = (
        bool(validas and marcadas and not mal_formada) and age_min <= QUOTA_STALE_MIN
    )
    if parcial:
        razones = []
        ilegible = False
    found = []
    if razones or ilegible:
        out["ciego_cupo"] = True
    if ilegible:
        found.append(
            (
                "cupo-ilegible",
                "AVISO",
                "La salida del cupo no tiene porcentajes legibles",
            )
        )
    if razones:
        found.append(("cupo-no-medido", "AVISO", "; ".join(razones)))
    if parcial:
        cuentas = "; ".join(f"{account} {mark}" for account, mark in marcadas)
        found.append(
            ("cupo-cuenta-sin-medida", "AVISO", f"Cuentas sin medida: {cuentas}")
        )
    if desconocida:
        found.append(
            (
                "cupo-cuenta-desconocida",
                "AVISO",
                "La salida del cupo contiene una cuenta no reconocida",
            )
        )
    found += _quota_levels(validas if validas else account_pcts)
    if validas:
        out["cupo_max"] = max(pct for _, pct in validas)
    else:
        out["cupo_max"] = max(pcts) if pcts else None
    return found


def _quota_reasons(age_min, declara_no_medido, stale):
    """Construye las razones por las que una medicion de cupo queda ciega.

    Before: ``age_min`` es la antiguedad y los otros argumentos indican cabecera o cuenta stale.
    During: compara la antiguedad con ``QUOTA_STALE_MIN`` y prioriza ``NO_MEDIDO`` sobre ``STALE``.
    After: devuelve una lista de textos de razon, posiblemente vacia, sin efectos laterales.
    """
    razones = []
    if age_min > QUOTA_STALE_MIN:
        razones.append(f"El cupo lleva {int(age_min)} min sin medirse")
    if declara_no_medido:
        razones.append("quota_tick declara NO_MEDIDO")
    elif stale:
        razones.append("una cuenta del cupo esta STALE")
    return razones


def _quota_levels(pcts):
    """Clasifica el peor porcentaje de cupo en un hallazgo.

    Before: ``pcts`` contiene porcentajes ya parseados y puede estar vacio.
    During: toma el maximo y aplica los cortes 97 (URGENTE) y 92 (AVISO).
    After: devuelve como mucho ``cupo-97`` o ``cupo-92``; sin corte devuelve ``[]``.
    """
    if not pcts:
        return []
    if pcts and isinstance(pcts[0], tuple):
        worst_account, worst = max(pcts, key=lambda item: item[1])
    else:
        worst_account, worst = "desconocida", max(pcts)
    soft = getattr(CFG, "quota_soft", QUOTA_SOFT_FALLBACK)
    hard = getattr(CFG, "quota_hard", QUOTA_HARD_FALLBACK)
    fallback = " (corte de respaldo)" if getattr(CFG, "quota_fallback", True) else ""
    if worst >= hard:
        return [
            (
                "cupo-97",
                "URGENTE",
                f"Cupo de {worst_account} al {worst}% (corte duro {hard}%){fallback}: los implantadores se interrumpen",
            )
        ]
    if worst >= soft:
        return [
            (
                "cupo-92",
                "AVISO",
                f"Cupo de {worst_account} al {worst}% (congelado suave {soft}%){fallback}",
            )
        ]
    return []


def check_cola(out, st):
    """Detector de la cola del usuario: toda linea ABIERTA no resuelta es una causa.

    Before: ``CFG.cola`` apunta a ``COLA_PARA_USUARIO.md`` (o es None sin flight-dir).
    During: lee con utf-8-sig; ABIERTA sin RESUELTA avisa (BLOQUEA = URGENTE, si no AVISO);
        la clave ``cola-<sha1[:8]>`` de la linea es estable entre ticks. El resumen se
        redacta y DESPUES se acota a 60 caracteres (D21).
    After: lista de hallazgos; cola ausente = ciego + ``detector-ciego-cola`` AVISO.
    """
    del st
    out.setdefault("session_codes", {})
    if CFG.cola is None:
        out["ciego_cola"] = True
        return []
    if not CFG.cola.exists():
        out["ciego_cola"] = True
        return [
            (
                "detector-ciego-cola",
                "AVISO",
                "El detector de la cola esta ciego: no existe COLA_PARA_USUARIO.md",
            )
        ]
    alert_mod = _load_alert()
    redact = alert_mod.redact
    found = []
    abiertas = 0
    lines = CFG.cola.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    resolved_go = {
        match.group("id") for line in lines if (match := GO_RESOLVED_RE.fullmatch(line))
    }
    for line in lines:
        go_match = GO_LINE_RE.fullmatch(line)
        if go_match and go_match.group("id") in resolved_go:
            continue
        if "ABIERTA" not in line or "RESUELTA" in line:
            continue
        abiertas += 1
        if go_match:
            key = go_match.group("id")
            what = alert_mod.redact_literal_first(
                go_match.group("what"), preserve_literal=True
            )
            out["session_codes"][key] = go_match.group("owner")
            found.append((key, "URGENTE", what))
            continue
        h = hashlib.sha1(line.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
        resumen = re.sub(r"^- \[[^\]]*\] \[[^\]]*\] ABIERTA \| ", "", line)
        nivel = "URGENTE" if "BLOQUEA" in line else "AVISO"
        found.append(
            (
                "cola-" + h,
                nivel,
                f"Decision pendiente del usuario [cola-{h}]: {redact(resumen)[:60]}",
            )
        )
    out["cola_abiertas"] = abiertas
    return found


def _worktrees():
    """Reune el motor y sus worktrees hermanos sin duplicados.

    Before: ``CFG.motor`` y ``CFG.wt_globs`` contienen la raiz y los globos a vigilar.
    During: expande los globos, normaliza las rutas cuando puede y deduplica con ``normcase``.
    After: devuelve una lista de ``Path`` que empieza por el motor y no repite rutas.
    """
    seen, paths = set(), []
    for p in [
        CFG.motor,
        *(Path(x) for g in CFG.wt_globs for x in sorted(glob.glob(g))),
    ]:
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            paths.append(p)
    return paths


def _git_markers(p):
    """Hallazgos de bloqueo de git (index.lock, MERGE_HEAD, ...) en UN worktree.

    Before: ``p`` puede no ser un repositorio o puede tener una entrada ``.git`` rota; la
        entrada se detecta sin seguir enlaces mediante ``os.path.lexists``; un enlace colgante cuenta.
    During: una entrada ``.git`` ausente se trata como no-repo; si existe pero ``rev-parse``
        falla, se emite un AVISO con solo el basename de ``p``; después busca los marcadores.
        ``REBASE_HEAD`` puede quedar tras un rebase acabado: solo cuenta si en ese mismo
        gitdir hay un rebase en curso (``rebase-merge/`` o ``rebase-apply/``).
    After: ``list`` de hallazgos ``git-*`` sin rutas absolutas; el no-repo sigue siendo silencio.
    """
    git_entry = p / ".git"
    if not os.path.lexists(git_entry):
        return []
    rc, gitdir = _git(p, "rev-parse", "--absolute-git-dir")
    if rc != 0:
        return [
            (
                f"git-gitdir-{p.name}",
                "AVISO",
                f"Git no pudo resolver su directorio de datos en {p.name}",
            )
        ]
    gd = Path(gitdir)
    rebasing = any((gd / d).is_dir() for d in ("rebase-merge", "rebase-apply"))
    return [
        (
            f"git-{name.lower()}-{p.name}",
            "AVISO",
            f"Git bloqueado en {p.name}: existe {name}",
        )
        for name in GIT_MARKERS
        if (gd / name).exists() and (name != "REBASE_HEAD" or rebasing)
    ]


def check_git(out, st):
    """Detector de git: bloqueos en el motor y hermanos, y motor sucio dos ticks seguidos.

    Before: ``CFG.motor`` es un directorio absoluto (None = configuracion invalida).
    During: marcadores de bloqueo por worktree; ``git status --porcelain`` del motor sin
        ficheros sin seguimiento; el contador ``motor_sucio`` del estado sube con cada tick
        sucio y vuelve a 0 al limpiar (un valor no entero del estado cuenta 0).
    After: lista de hallazgos; si status falla = ciego + ``detector-ciego-git`` AVISO.
        git ausente o sin responder PROPAGA (el llamador lo marca ``detector-roto``).
    """
    out["git_marcadores"] = []
    if CFG.motor is None:
        out["ciego_git"] = True
        return []
    found = []
    previo = _count(st.get("motor_sucio"))
    for p in _worktrees():
        if p.exists():
            markers = _git_markers(p)
            out["git_marcadores"] += markers
            found += markers
    rc, porc = _git(CFG.motor, "status", "--porcelain", "--untracked-files=no")
    n = len([x for x in porc.splitlines() if x.strip()]) if rc == 0 else -1
    out["motor_sucio"] = n
    if n < 0:
        out["ciego_git"] = True
        found.append(
            (
                "detector-ciego-git",
                "AVISO",
                "El detector de git esta ciego: git status fallo en el motor",
            )
        )
    st["motor_sucio"] = (previo + 1) if n > 0 else 0
    if n > 0 and st["motor_sucio"] >= 2:
        found.append(
            (
                "git-motor-sucio",
                "AVISO",
                f"La rama del vuelo lleva {n} ficheros modificados en dos ticks seguidos (integrate_ticket exige limpio)",
            )
        )
    return found


def _load_queue_checker():
    """Load the sibling queue eligibility module by filesystem path.

    Before: ``cola_apta.py`` is next to this detector and exposes ``cola_apta``.
    During: import the sibling without relying on the current working directory.
    After: return the loaded module or propagate its import failure.
    """
    cached = sys.modules.get("cola_apta")
    if cached is not None:
        return cached
    path = Path(__file__).resolve().with_name("cola_apta.py")
    spec = importlib.util.spec_from_file_location("cola_apta", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _rs1_im_dispatchables():
    """Measure IM dispatchables from the RS1 per-lane queue source.

    Before: ``CFG`` contains the resolved queue and registry paths.
    During: derive the collaboration backlog and ask ``cola_apta`` for its
        SHA-cached complete-admission measurement.
    After: return a non-negative integer, or ``None`` for NO_MEDIDO.
    """
    try:
        flight_dir = _hueco_flight_dir()
        if flight_dir is None or CFG.registry is None or not CFG.registry.is_file():
            return None
        backlog = Path(flight_dir).parents[2] / "collaboration" / "backlog.md"
        return _load_queue_checker().medir_im(backlog, CFG.registry, backlog.parent)
    except Exception:
        return None


def _rs1_tr_dispatchables():
    """Measure TR dispatchables from ENCARGOS_TR and optional lane lists.

    Before: ``CFG.encargos_tr`` points to the flight-owned JSON source.
    During: count open validated rows and optional ``escalados`` and
        ``fichas_rojo`` lists without requiring a brief on any row.
    After: return the complete non-negative count, or ``None`` for NO_MEDIDO.
    """
    path = getattr(CFG, "encargos_tr", None)
    enc = _read_encargos_tr(path, getattr(CFG, "t3_n", None))
    if enc.get("estado") == "NO_MEDIDO" or path is None:
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        extras = sum(
            len(payload.get(key) or [])
            for key in ("escalados", "fichas_rojo")
            if isinstance(payload.get(key) or [], list)
        )
        return len(enc.get("abiertos") or []) + extras
    except (OSError, TypeError, ValueError, KeyError):
        return None


def _rs1_measure():
    """Return the independent RS1 IM and TR dispatchable measurements.

    Before: the two lane-specific source readers are available.
    During: isolate each reader so one malformed lane becomes NO_MEDIDO only.
    After: return ``(im, tr)`` with integers or ``None`` per lane.
    """
    values = []
    for reader in (_rs1_im_dispatchables, _rs1_tr_dispatchables):
        try:
            value = reader()
        except Exception:
            value = None
        values.append(
            value
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0
            else None
        )
    return tuple(values)


def _load_l6():
    """Load the L-6 detector from the concrete sibling source file.

    Before: this module is running from ``scripts/flight`` and the sibling file
        ``check_l6.py`` is readable.
    During: resolve and execute that exact path, independent of import search paths.
    After: return the loaded L-6 module or propagate its load failure to ``_detect``.
    """
    path = Path(__file__).resolve().with_name("check_l6.py")
    spec = importlib.util.spec_from_file_location("_flight_check_l6", path)
    if spec is None or spec.loader is None:
        raise ImportError("no se pudo cargar check_l6.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_l6(out):
    """Run the L-6 sibling detector with optional heartbeat configuration.

    Before: ``CFG`` may omit ``archive_index`` in isolated consumer tests.
    During: pass the configured index, or ``None`` when no flag was supplied.
    After: return only the detector list expected by ``_detect``.
    """
    return _load_l6().check_l6(out, getattr(CFG, "archive_index", None))


def _reset_ocio_con_cola(st):
    """Reset the persisted ocio-con-cola event timing.

    Before: ``st`` is the mutable heartbeat state.
    During: remove the qualifying plaza event timestamp and legacy tick counter.
    After: the next qualifying tick must create a fresh timestamp.
    """
    st.pop("ocio_con_cola_evento_ts", None)
    st.pop("ocio_con_cola_ticks", None)


def _is_im_ready(row):
    """Return whether one cola_apta row is an IM-launchable work item.

    Before: ``row`` is a dictionary returned by the sibling queue module.
    During: consume the queue's canonical ``lanzable`` predicate.
    After: return its boolean launchability decision without consulting briefs.
    """
    return bool(row.get("lanzable"))


def _hueco_flight_dir():
    """Resolve the flight directory from the already configured queue path.

    Before: ``CFG.cola`` was resolved by ``_resolve_paths`` or is absent in a
        direct detector call.
    During: derive the parent without consulting the process environment or cwd.
    After: return the flight directory or ``None`` when the queue route is not
        measurable.
    """
    cola = getattr(CFG, "cola", None)
    if cola is None:
        return None
    try:
        return Path(cola).resolve().parent.parent
    except (OSError, ValueError):
        return None


def _hueco_queue_detail(sessions):
    """Read IM-ready candidates without turning queue blindness into silence.

    Before: ``CFG.cola`` and the registry are the routes selected for this tick.
    During: ask the sibling queue checker for eligible rows and retain at most
        three ticket identifiers; malformed or missing queue data is named.
    After: return ``(candidate_text, cause)``; causes begin with ``NO_MEDIDO``
        for failed reads and ``COLA_VACIA`` for valid empty measurements.
    """
    flight_dir = _hueco_flight_dir()
    if flight_dir is None:
        return None, "NO_MEDIDO: flight-dir no medido"
    backlog = flight_dir.parents[2] / "collaboration" / "backlog.md"
    try:
        queue_checker = _load_queue_checker()
        rows = queue_checker.cola_apta(backlog, CFG.registry, backlog.parent)
    except Exception as exc:  # la cola es informativa: su fallo no ciega el hueco
        return None, f"NO_MEDIDO: {type(exc).__name__}: {exc}"
    candidates = [
        str(row.get("ticket"))
        for row in rows
        if isinstance(row, dict) and _is_im_ready(row) and row.get("ticket")
    ]
    if candidates:
        return ", ".join(candidates[:3]), None
    missing = [
        str(session.get("code"))
        for session in sessions
        if session.get("role") == "implantacion" and not _im_tr_ticket(session)
    ]
    if missing:
        return None, "NO_MEDIDO: sesiones sin ticket derivable: " + ", ".join(
            missing[:3]
        )
    return None, "COLA_VACIA: cola medida: sin candidato lanzable"


def _hueco_motive_path():
    """Return the flight-owned declared-motive path, or ``None`` if unavailable.

    Before: the detector configuration may or may not contain a queue path.
    During: derive a fixed filename under the flight directory.
    After: return a ``Path`` without opening or creating any file.
    """
    flight_dir = _hueco_flight_dir()
    return None if flight_dir is None else flight_dir / HUECO_MOTIVO_NAME


def _parse_utc_timestamp(raw):
    """Parse an aware UTC timestamp used by the declared-motive contract.

    Before: ``raw`` is untrusted JSON data.
    During: accept ISO-8601 text with ``Z`` or an explicit zero offset only.
    After: return an aware UTC ``datetime`` or ``None`` without raising.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        value = dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None or value.utcoffset() != dt.timedelta(0):
        return None
    return value.astimezone(dt.timezone.utc)


def _hueco_ocioso_clock(session):
    """Return the latest complete evidence timestamp for an idle IM session.

    Before: ``session`` is an untrusted registry row that may omit or corrupt
        any of the three lane-B evidence objects.
    During: parse each evidence ``date`` through the shared UTC parser and
        reject the whole set when one field is absent or invalid.
    After: return the maximum aware UTC timestamp, or ``None`` without raising.
    """
    if not isinstance(session, dict):
        return None
    timestamps = []
    for field in ("listo_at", "p28_closed_at", "j5_drained_at"):
        evidence = session.get(field)
        if not isinstance(evidence, dict):
            return None
        timestamp = _parse_utc_timestamp(evidence.get("date"))
        if timestamp is None:
            return None
        timestamps.append(timestamp)
    return max(timestamps)


def _es_hueco_ocioso(session):
    """Return whether a coordinator IM has the complete idle evidence set.

    Before: ``session`` is a registry row.
    During: require parseable ``listo_at``, ``p28_closed_at`` and
        ``j5_drained_at`` evidence; liveness/settlement is already filtered by
        ``_live_im_tr_split`` before this predicate is used.
    After: return ``True`` only for three complete evidence timestamps; malformed
        or incomplete rows return ``False`` without raising.
    """
    return _hueco_ocioso_clock(session) is not None


def _hueco_motive_timing(payload, path, now):
    """Validate expiry and maximum duration for a parsed motive payload.

    Before: ``payload`` has valid type, motive, text, author, and ``hasta``.
    During: compare the expiry with ``now`` and use the explicit declaration
        timestamp or the file mtime as the conservative fallback.
    After: return ``None`` for a current bounded motive or a rejection cause.
    """
    until = _parse_utc_timestamp(payload.get("hasta"))
    if until is None:
        return "hasta invalido"
    if until <= now:
        return "caducado"
    max_delta = (
        dt.timedelta(hours=HUECO_FREEZE_MAX_H)
        if payload["motivo"] == "CONGELACION"
        else dt.timedelta(minutes=HUECO_MOTIVE_MAX_MIN)
    )
    declared = _parse_utc_timestamp(payload.get("declarado_en"))
    if declared is None:
        try:
            declared = dt.datetime.fromtimestamp(
                path.stat().st_mtime, tz=dt.timezone.utc
            )
        except OSError:
            return "fecha de declaracion no medible"
    if until - declared > max_delta:
        return "plazo mayor que el maximo"
    if until - now > max_delta:
        return "plazo restante mayor que el maximo"
    return None


def _read_hueco_motive(kind):
    """Validate the optional declared reason for one IM/TR gap.

    Before: ``kind`` is ``IM`` or ``TR`` and the flight path is configured.
    During: validate the fixed JSON schema, UTC expiry, type, and maximum
        duration; no invalid or stale declaration can silence a finding.
    After: return ``(motive, None)`` only for a current matching declaration,
        otherwise ``(None, cause)``.
    """
    path = _hueco_motive_path()
    if path is None or not path.is_file():
        return None, "ausente"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return None, "JSON corrupto"
    if not isinstance(payload, dict):
        return None, "JSON no es objeto"
    if "tipo" in payload:
        if payload.get("tipo") != kind:
            return None, "tipo distinto"
        motive = payload
    else:
        motive = payload.get(kind)
        if motive is None:
            return None, "ausente"
    if not isinstance(motive, dict):
        return None, "motivo no es objeto"
    now = dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)
    validation_error = _validate_hueco_motive(motive, path, now)
    if validation_error is not None:
        return None, validation_error
    return motive, None


def _validate_hueco_motive(payload, path, now):
    """Validate fields and timing shared by legacy and per-type motives.

    Before: ``payload`` is one motive object and ``now`` is an aware UTC datetime.
    During: validate the allowed motive, non-empty text/author, expiry and duration.
    After: return ``None`` for a current bounded motive or its rejection cause.
    """
    if payload.get("motivo") not in HUECO_MOTIVES:
        return "motivo invalido"
    if not isinstance(payload.get("texto"), str) or not payload["texto"].strip():
        return "texto vacio"
    if (
        not isinstance(payload.get("declarado_por"), str)
        or not payload["declarado_por"].strip()
    ):
        return "declarado_por vacio"
    timing_error = _hueco_motive_timing(payload, path, now)
    if timing_error is not None:
        return timing_error
    return None


def _hueco_transition(st, kind, has_gap, now):
    """Advance the independent first-seen timestamp for one gap type.

    Before: ``st`` is the mutable heartbeat state and ``kind`` is IM or TR.
    During: clear resolved gaps, start new gaps at AVISO, and escalate only
        when the previous tick is within ``TICK_GAP_MAX_MIN``.
    After: return ``None``, ``AVISO`` or ``URGENTE`` and leave the state ready
        for the caller's normal atomic heartbeat save.
    """
    firsts = st.get(HUECO_FIRST_TICK_KEY)
    if not isinstance(firsts, dict):
        firsts = {}
        st[HUECO_FIRST_TICK_KEY] = firsts
    lasts = st.get(HUECO_LAST_TICK_KEY)
    if not isinstance(lasts, dict):
        lasts = {}
        st[HUECO_LAST_TICK_KEY] = lasts
    if not has_gap:
        firsts.pop(kind, None)
        lasts.pop(kind, None)
        return None
    previous = lasts.get(kind)
    lasts[kind] = now
    if (
        isinstance(previous, (int, float))
        and not isinstance(previous, bool)
        and 0 <= now - previous <= TICK_GAP_MAX_MIN * 60
    ):
        return "URGENTE"
    firsts[kind] = now
    return "AVISO"


RS3_RECEIPT_RE = re.compile(r"RS3-RECIBO:\s*(\{.*\})")
RS3_CAUSES = frozenset(
    {
        "dependencia_abierta",
        "sin_encolar",
        "decision_usuario",
        "solape_flt",
        "admision_rc_no_cero",
        "cupo_capacidad",
    }
)
RS3_LANES = frozenset({"IM", "TR", "AMBOS"})


def _active_operacion_path():
    """Resolve the active coordinator's operation document.

    Before: the configured flight directory may contain a roster selecting one
        active coordinator.
    During: resolve the compatibility roster key and accept only its operation file.
    After: return that file when it exists, otherwise ``None``.
    """
    flight_dir = _hueco_flight_dir()
    if flight_dir is None:
        return None
    roster = _load_json_dict(flight_dir / FLIGHT_ROSTER_NAME)
    if not roster:
        return None
    try:
        active_entry = orchestrator_entry(roster.get("active_roles"))
    except (RosterRoleKeyError, TypeError):
        return None
    if not isinstance(active_entry, dict):
        return None
    active_code = active_entry.get("session_code") or active_entry.get("code")
    if not isinstance(active_code, str) or not active_code:
        return None
    path = flight_dir / f"OPERACION_EN_CURSO_{active_code}.md"
    return path if path.is_file() else None


def _read_rs3_receipt(now):  # noqa: C901 - fail-closed receipt validation branches
    """Read and validate the newest current RS3 receipt.

    Before: ``now`` is the detector epoch and the active operation document is
        selected by the flight roster.
    During: validate timestamp, backlog digest, lane and closed causes.
    After: return ``(receipt, None)`` with parsed time and lanes, or a cause.
    """
    path = _active_operacion_path()
    if path is None:
        return None, "operacion-ausente"
    candidates = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None, "operacion-ilegible"
    for line in lines:
        match = RS3_RECEIPT_RE.search(line)
        if match is None:
            continue
        try:
            payload = json.loads(match.group(1))
            hora = dt.datetime.fromisoformat(payload["hora"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or hora.tzinfo is None:
            continue
        candidates.append((hora, payload))
    if not candidates:
        return None, "recibo-ausente-o-invalido"
    hora, receipt = max(candidates, key=lambda item: item[0])
    hora = hora.astimezone(dt.timezone.utc)
    elapsed = now - hora.timestamp()
    if not 0 <= elapsed <= 3600:
        return None, "recibo-caducado-o-futuro"
    lane = receipt.get("carril")
    if lane not in RS3_LANES:
        return None, "carril-invalido"
    causes = receipt.get("causas")
    if not isinstance(causes, list):
        return None, "causas-invalidas"
    if not causes:
        return None, "causas-vacias"
    for cause in causes:
        if (
            not isinstance(cause, dict)
            or not isinstance(cause.get("ticket"), str)
            or cause.get("causa") not in RS3_CAUSES
        ):
            return None, "causa-invalida"
    flight_dir = _hueco_flight_dir()
    backlog = (
        None
        if flight_dir is None
        else flight_dir.parents[2] / "collaboration" / "backlog.md"
    )
    if backlog is None or not backlog.is_file():
        return None, "backlog-ausente"
    try:
        digest = hashlib.sha256(backlog.read_bytes()).hexdigest()
    except OSError:
        return None, "backlog-ilegible"
    if receipt.get("backlog_sha") != digest:
        return None, "backlog-sha-distinto"
    receipt = dict(receipt)
    receipt["hora"] = hora
    receipt["carriles"] = {"IM", "TR"} if lane == "AMBOS" else {lane}
    return receipt, None


def _hueco_reloj_findings(st, gaps, now, receipt):
    """Advance independent wall-clock gap timers and return their findings.

    Before: ``gaps`` contains current IM/TR uncovered counts and ``receipt`` is
        a validated RS3 receipt or ``None``.
    During: start, reset, escalate, or clear each lane without reading queue state.
    After: persist the lane timers in ``st`` and return clock findings.
    """
    reloj = st.get(HUECO_RELOJ_KEY)
    if not isinstance(reloj, dict):
        reloj = {}
    covered = receipt.get("carriles", set()) if isinstance(receipt, dict) else set()
    found = []
    for kind in HUECO_TYPES:
        if gaps[kind] <= 0:
            reloj.pop(kind, None)
            continue
        if kind not in reloj:
            reloj[kind] = now
        receipt_ts = None
        if isinstance(receipt, dict) and isinstance(receipt.get("hora"), dt.datetime):
            receipt_ts = receipt["hora"].timestamp()
        if receipt_ts is not None and kind in covered and receipt_ts > reloj[kind]:
            reloj[kind] = receipt_ts
        elapsed_min = max(now - reloj[kind], 0) / 60
        if elapsed_min >= HUECO_RELOJ_URGENTE_MIN:
            found.append(
                (
                    f"hueco-reloj-{kind.casefold()}",
                    "URGENTE",
                    f"reloj {kind} {int(elapsed_min)} min; revision obligatoria",
                )
            )
        elif elapsed_min >= HUECO_RELOJ_AVISO_MIN:
            found.append(
                (
                    f"hueco-reloj-{kind.casefold()}",
                    "AVISO",
                    f"reloj {kind} {int(elapsed_min)} min; toca revisar",
                )
            )
    st[HUECO_RELOJ_KEY] = reloj
    return found


def _segunda_mirada_findings(st, now, receipt):  # noqa: C901 - RS6 contract branches
    """Detect an RS6 supervisory second look without launching work.

    Before: ``st`` is heartbeat state, ``now`` is the detector epoch, and ``receipt``
        is either a validated RS3 receipt or ``None``.
    During: compare live IM/TR codes, RS1 admitted measurements, and receipt epochs
        against the persistent two-receipt and ninety-minute supervision window.
    After: persist the second-look state and return at most one supervisory finding.
    """
    state = st.get(SEGUNDA_MIRADA_KEY)
    if not isinstance(state, dict):
        state = {}
    desde = state.get("desde")
    if not isinstance(desde, (int, float)) or isinstance(desde, bool):
        desde = now
    recibos = state.get("recibos", 0)
    if not isinstance(recibos, int) or isinstance(recibos, bool) or recibos < 0:
        recibos = 0
    ultimo_recibo = state.get("ultimo_recibo")
    if not isinstance(ultimo_recibo, (int, float)) or isinstance(ultimo_recibo, bool):
        ultimo_recibo = None
    previous_codes = state.get("codigos", [])
    if not isinstance(previous_codes, list):
        previous_codes = []
    try:
        checker = _load_cell_checker()
        sessions = checker._registry(CFG.registry)
        connection, _, settled = checker._store_lookup(CFG.store)
        coord_ims, coord_trs, sup_ims, sup_trs = _live_im_tr_split(
            sessions, settled, checker
        )
    except Exception:
        live_codes = set()
    else:
        live_codes = {
            code
            for session in [*coord_ims, *coord_trs, *sup_ims, *sup_trs]
            for code in (session.get("code") or session.get("threadId"),)
            if isinstance(code, str) and code
        }
        connection.close()
    codes = sorted(live_codes)
    if live_codes - set(previous_codes):
        desde, recibos, ultimo_recibo = now, 0, None
    if isinstance(receipt, dict) and isinstance(receipt.get("hora"), dt.datetime):
        receipt_ts = receipt["hora"].timestamp()
        if ultimo_recibo is None or receipt_ts > ultimo_recibo:
            recibos += 1
            ultimo_recibo = receipt_ts
            desde = now
    state.update(
        desde=desde,
        recibos=recibos,
        ultimo_recibo=ultimo_recibo,
        codigos=codes,
    )
    st[SEGUNDA_MIRADA_KEY] = state
    im_adm, tr_adm = _rs1_measure()
    admitted = (im_adm or 0) > 0 or (tr_adm or 0) > 0
    if recibos >= RECIBOS_SIN_LANZAR_MAX:
        level = "URGENTE" if admitted else "AVISO"
        return [
            ("segunda-mirada-supervisora", level, "dos recibos seguidos sin lanzar")
        ]
    if now - desde < SEGUNDA_MIRADA_MIN * 60:
        return []
    if admitted:
        return [
            (
                "segunda-mirada-supervisora",
                "URGENTE",
                "90 min con despachables admitidos y sin alta ni recibo",
            )
        ]
    if im_adm is None or tr_adm is None:
        return [("segunda-mirada-supervisora", "URGENTE", "90 min en NO_MEDIDO")]
    return [
        (
            "segunda-mirada-supervisora",
            "AVISO",
            "90 min sin despachables; revision de la supervisora",
        )
    ]


def check_hueco_puestos(out, st):  # noqa: C901 - measurement and fail-closed paths are one contract
    """Detect uncovered IM/TR posts in the normal heartbeat tick.

    Before: ``CFG.registry`` and ``CFG.store`` identify the flight registry and
        T3 projection; ``st`` is the heartbeat state.
    During: apply canonical live predicates, require a latest confirmed T3 run,
        measure IM/TR independently, report candidates or queue blindness, and
        validate a declared motive without contacting Telegram directly.
    After: return one AVISO/URGENTE per uncovered type, or a ciegas AVISO; the
        first-seen timestamps are persisted by the caller's normal state save.
    """
    if CFG.registry is None or not CFG.registry.is_file():
        out["hueco_puestos_ciego"] = "registry no medido"
        return [
            (
                "detector-ciego-hueco-puestos",
                "AVISO",
                "hueco-puestos: registry no medido",
            )
        ]
    if CFG.store is None or not CFG.store.is_file():
        out["hueco_puestos_ciego"] = "store no medido"
        return [
            ("detector-ciego-hueco-puestos", "AVISO", "hueco-puestos: store no medido")
        ]
    checker = _load_cell_checker()
    connection = None
    try:
        sessions = checker._registry(CFG.registry)
        connection, _, settled = checker._store_lookup(CFG.store)
        coord_ims, coord_trs, sup_ims, sup_trs = _live_im_tr_split(
            sessions, settled, checker
        )
        confirmed = _confirmed_run_ids(connection)
    except Exception as exc:
        out["hueco_puestos_ciego"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        return [
            (
                "detector-ciego-hueco-puestos",
                "AVISO",
                f"hueco-puestos: registry/store NO_MEDIDO ({type(exc).__name__})",
            )
        ]
    finally:
        if connection is not None:
            connection.close()
    unconfirmed_ims = list(coord_ims) + list(sup_ims)
    coord_ims = [
        session for session in coord_ims if session.get("threadId") in confirmed
    ]
    coord_trs = [
        session for session in coord_trs if session.get("threadId") in confirmed
    ]
    sup_ims = [session for session in sup_ims if session.get("threadId") in confirmed]
    sup_trs = [session for session in sup_trs if session.get("threadId") in confirmed]
    now = time.time()
    im_trabajando = [s for s in coord_ims if not _es_hueco_ocioso(s)]
    counts = {"IM": len(im_trabajando), "TR": len(coord_trs)}
    gaps = {
        kind: max((IM_TOPE if kind == "IM" else TR_TOPE) - count, 0)
        for kind, count in counts.items()
    }
    out["hueco_puestos"] = {kind: gaps[kind] for kind in HUECO_TYPES}
    out["puesto_supervisora"] = {"IM": len(sup_ims), "TR": len(sup_trs)}
    receipt, receipt_cause = _read_rs3_receipt(now)
    if receipt is None and receipt_cause is not None:
        out["rs3_recibo_causa"] = receipt_cause
    found = []
    for session in coord_ims:
        clock = _hueco_ocioso_clock(session)
        if clock is None:
            continue
        elapsed_min = max(now - clock.timestamp(), 0) / 60
        if elapsed_min >= 240:
            level = "URGENTE"
        elif elapsed_min >= 60:
            level = "AVISO"
        else:
            continue
        code = session.get("code")
        if isinstance(code, str) and code:
            found.append(
                (
                    f"hueco-ocioso-{code}",
                    level,
                    f"hueco ocioso {code}: {int(elapsed_min)} min desde evidencias completas",
                )
            )
    # Solo las sesiones vivas pueden cegar la cola: las filas historicas no.
    candidates, queue_cause = _hueco_queue_detail(unconfirmed_ims)
    if len(sup_ims) > 1 or len(sup_trs) > 1:
        found.append(
            (
                "supervisora-puesto-excedido",
                "AVISO",
                f"Puesto de supervisora excedido: IM={len(sup_ims)}, TR={len(sup_trs)}",
            )
        )
    for kind in HUECO_TYPES:
        level = _hueco_transition(st, kind, gaps[kind] > 0, now)
        if level is None:
            continue
        motive, motive_cause = _read_hueco_motive(kind)
        if motive is not None:
            print(
                f"HUECO_MOTIVO {kind} {motive['motivo']} hasta={motive['hasta']} "
                f"por={motive['declarado_por']}: {motive['texto']}"
            )
            continue
        if kind == "IM" and candidates:
            detail = f"hueco IM={gaps[kind]}; candidatos IM-ready: {candidates}"
        elif kind == "IM":
            detail = f"hueco IM={gaps[kind]}; {queue_cause}"
        else:
            detail = f"hueco TR={gaps[kind]}"
        if motive_cause not in (None, "ausente"):
            detail += f"; motivo no vigente: {motive_cause}"
        found.append((f"hueco-puestos-{kind.casefold()}", level, detail))
    found.extend(_hueco_reloj_findings(st, gaps, now, receipt))
    found.extend(_segunda_mirada_findings(st, now, receipt))
    return found


def _started_within_grace(session):
    """Return whether a registry session started within the grace window.

    Before: ``session`` may contain an ISO-8601 ``started`` field.
    During: parse the field and compare it with the detector clock.
    After: return true only for a parseable non-future start no older than five minutes.
    """
    raw = session.get("started")
    if not isinstance(raw, str):
        return False
    try:
        started = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=dt.timezone.utc)
    now = getattr(CFG, "nan_now", None) or (
        dt.datetime.fromisoformat(os.environ["NAN_NOW"]).astimezone(dt.timezone.utc)
        if "NAN_NOW" in os.environ
        else dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)
    )
    age = (now - started.astimezone(dt.timezone.utc)).total_seconds()
    return 0 <= age <= GRACIA_IM_MIN * 60


def _runtime_requests_schema(connection):
    """Check the production runtime-request projection before querying it.

    Before: ``connection`` is an open SQLite connection to the state store.
    During: distinguish a missing table from a table missing one required column.
    After: return ``(True, None)`` for the accredited schema or ``(False, cause)``.
    """
    table = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name = 'orchestration_v2_projection_runtime_requests'"
    ).fetchone()
    if table is None:
        return False, "tabla-ausente"
    columns = {
        row[1]
        for row in connection.execute(
            "PRAGMA table_info(orchestration_v2_projection_runtime_requests)"
        ).fetchall()
    }
    required = {"thread_id", "kind", "status", "resolved_at"}
    missing = sorted(required - columns)
    if missing:
        return False, f"columna-ausente:{missing[0]}"
    return True, None


def check_ocio_con_cola(out, st):  # noqa: C901 - source gates stay explicit
    """Detect queued launchable work with fewer than two stable live IMs.

    Before: ``CFG`` resolves flight, registry, store, and quota paths; ``out`` contains
        the results of the preceding queue and git detectors.
    During: measure live IMs through the shared checker/store, apply the started grace,
        inspect the sibling queue module, and reject measurable approval, queue, quota,
        or git explanations.
    After: return the ``ocio-con-cola`` AVISO only after 10 minutes from a
        persisted qualifying-plaza event; persist its identity and timestamp,
        or reset them whenever any gate is false.
    """
    if (
        CFG.registry is None
        or not CFG.registry.is_file()
        or CFG.store is None
        or not CFG.store.is_file()
    ):
        out["ocio_con_cola_ciego"] = "registro-o-store-ausente"
        _reset_ocio_con_cola(st)
        return []
    checker = _load_cell_checker()
    sessions = checker._registry(CFG.registry)
    connection, _, settled = checker._store_lookup(CFG.store)
    try:
        live = checker.live_ims(sessions, settled)
        live_ids = {
            str(session.get("threadId") or session.get("code")) for session in live
        }
        live_ids.update(
            str(session.get("threadId") or session.get("code"))
            for session in sessions
            if session.get("role") == "implantacion" and _started_within_grace(session)
        )
        try:
            schema_ok, _schema_cause = _runtime_requests_schema(connection)
            if not schema_ok:
                out["ocio_con_cola_ciego"] = "e1-desconocido"
                _reset_ocio_con_cola(st)
                return []
            pending = connection.execute(
                "SELECT 1 FROM orchestration_v2_projection_runtime_requests "
                "WHERE resolved_at IS NULL AND status = 'pending' LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            out["ocio_con_cola_ciego"] = "e1-desconocido"
            _reset_ocio_con_cola(st)
            return []
    finally:
        connection.close()
    evento_e1 = pending is not None
    out["ocio_con_cola_evento_e1"] = evento_e1
    if "cupo_max" not in out:
        out["ocio_con_cola_ciego"] = "cuota-desconocida"
        _reset_ocio_con_cola(st)
        return []
    if out.get("ciego_cupo") or out.get("cupo_max") is None:
        out["ocio_con_cola_ciego"] = "cuota-desconocida"
        _reset_ocio_con_cola(st)
        return []
    block_pct = out["cupo_max"]
    evento_e3 = bool(block_pct >= getattr(CFG, "quota_soft", QUOTA_SOFT_FALLBACK))
    flight_dir = CFG.cola.parent.parent if CFG.cola is not None else None
    if flight_dir is None or CFG.registry is None:
        out["ocio_con_cola_ciego"] = "cola-ilegible"
        _reset_ocio_con_cola(st)
        return []
    backlog = Path(flight_dir).parents[2] / "collaboration" / "backlog.md"
    try:
        queue_checker = _load_queue_checker()
        rows = queue_checker.cola_apta(backlog, CFG.registry, backlog.parent)
    except (OSError, ImportError, TypeError, ValueError):
        out["ocio_con_cola_ciego"] = "cola-ilegible"
        _reset_ocio_con_cola(st)
        return []
    im_vivos = len(live_ids)
    if im_vivos < OCIO_IM_MIN:
        pass
    else:
        _reset_ocio_con_cola(st)
        return []
    hay_im_ready = any(_is_im_ready(row) for row in rows)
    if (
        not hay_im_ready
        or evento_e1
        or out.get("cola_abiertas", 0) > 0
        or evento_e3
        or out.get("git_marcadores")
    ):
        _reset_ocio_con_cola(st)
        return []
    prior_ids = set(st.get("ocio_con_cola_ids", []))
    if "ocio_con_cola_ids" in st and prior_ids != live_ids:
        _reset_ocio_con_cola(st)
        st["ocio_con_cola_ids"] = sorted(live_ids)
        return []
    st["ocio_con_cola_ids"] = sorted(live_ids)
    if "ocio_con_cola_evento_ts" not in st:
        st["ocio_con_cola_evento_ts"] = time.time()
        return []
    if time.time() - st["ocio_con_cola_evento_ts"] < VIGILANCE_PERIOD_S:
        return []
    return [
        ("ocio-con-cola", "AVISO", "Hay trabajo IM lanzable y menos de dos IM vivos")
    ]


def check_disk(out):
    """Detecta si queda menos disco libre que el umbral configurado.

    Before: ``CFG.disk_anchor`` identifica la unidad y ``CFG.free_gb_min`` su minimo en GB.
    During: consulta ``shutil.disk_usage``, convierte bytes a GB y guarda el redondeo en ``out``.
    After: devuelve el aviso ``disco`` si queda por debajo o ``[]``; propaga errores de la consulta.
    """
    anchor = CFG.disk_anchor
    free_gb = shutil.disk_usage(anchor).free / 1e9
    out["disco_libre_gb"] = round(free_gb)
    if free_gb < CFG.free_gb_min:
        label = str(anchor).rstrip("\\/") or str(anchor)
        return [("disco", "AVISO", f"Quedan {free_gb:.1f} GB libres en {label}")]
    return []


def _load_tope():
    """Carga ``tope_carpetas.py`` de junto a este fichero.

    Before: el modulo hermano existe en el mismo arbol.
    During: lo importa por ruta, sin depender de ``sys.path``.
    After: devuelve el modulo; un fallo se propaga al detector.
    """
    path = Path(__file__).resolve().with_name("tope_carpetas.py")
    spec = importlib.util.spec_from_file_location("stall_tope_carpetas", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_carpetas(out):
    """Avisa del numero de carpetas de trabajo y de una retirada que no corre.

    Before: ``CFG.motor`` es un arbol del motor vigilado.
    During: resuelve la carpeta comun de Git leyendo ficheros y pregunta a ``tope_carpetas``.
    After: devuelve sus hallazgos; si falla queda ciego y el error se propaga.
    """
    out["carpetas_ciego"] = True
    module = _load_tope()
    marker = Path(CFG.motor) / ".git"
    if marker.is_file():
        gitdir = marker.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
        if not gitdir:
            raise ValueError(f"sin gitdir: {marker}")
        common = (Path(CFG.motor) / gitdir).resolve().parents[1]
    else:
        common = marker
    now = dt.datetime.fromtimestamp(time.time(), dt.timezone.utc)
    found = module.avisos(common, now)
    out["carpetas_ciego"] = False
    return found


# Fijado al cargar: las pruebas sustituyen ``time`` por un reloj con solo ``time()``.
_monotonic = time.monotonic


def check_opencode_message(out, clock=_monotonic):
    """Avisa de un mensaje gigante reciente en la base de opencode.

    Before: ``CFG.nan_sources["opencode"]`` es la base o ``None``.
    During: consulta en solo lectura, con tope de tiempo, el tamano de los mensajes recientes.
    After: un aviso por sesion, o ``opencode-mensaje-no-medido`` y la marca de ceguera.
    """
    path = getattr(CFG, "nan_sources", {}).get("opencode")
    if not path:
        out["opencode_mensaje_ciego"] = "sin configurar"
        return []
    connection = None
    try:
        if sqlite3.sqlite_version_info < (3, 43):
            raise ValueError(f"SQLite {sqlite3.sqlite_version} sin octet_length")
        if not Path(path).is_file():
            raise ValueError("base ausente")
        connection = sqlite3.connect(
            f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=5
        )
        limit = clock() + OPENCODE_MESSAGE_TIMEOUT_S
        connection.set_progress_handler(lambda: int(clock() > limit), 1000)
        rows = connection.execute(
            "select session_id, max(octet_length(data)) from message "
            "where time_updated > ? and octet_length(data) > ? group by session_id order by 2 desc",
            (
                int(time.time() * 1000) - OPENCODE_MESSAGE_WINDOW_MS,
                OPENCODE_MESSAGE_MAX_BYTES,
            ),
        ).fetchall()
    except (OSError, ValueError, sqlite3.Error) as exc:
        out["opencode_mensaje_ciego"] = str(exc)[:120]
        return [
            (
                "opencode-mensaje-no-medido",
                "AVISO",
                f"No se mide el tamano de los mensajes de opencode: {str(exc)[:120]}",
            )
        ]
    finally:
        if connection is not None:
            connection.close()
    return [
        (
            f"opencode-mensaje-{session}",
            "AVISO",
            f"La sesion {session} de opencode tiene un mensaje de {size / 1e6:.0f} MB: "
            "se reescribe entero en cada paso. Parala, y saca del arbol las copias que haya",
        )
        for session, size in rows
    ]


def _disk_log_path(ops):
    """Resuelve la ruta del registro diario del disco desde el entorno actual.

    Before: ``ops`` es el directorio operativo resuelto y el entorno puede contener
        ``STALL_DISK_FREE_LOG``.
    During: lee la variable en cada llamada y deriva la ruta hermana por defecto.
    After: devuelve la ruta configurada o ``flight_coordination/disk_free_log.csv``.
    """
    raw = os.environ.get(DISK_LOG_ENV)
    return (
        Path(raw)
        if raw
        else Path(ops).parent / "flight_coordination" / "disk_free_log.csv"
    )


def _disk_log_measure():
    """Mide el disco del registro en bytes, separado del detector de umbral.

    Before: ``CFG.disk_anchor`` identifica la unidad que vigila el tick.
    During: consulta una vez el uso del disco mediante ``shutil.disk_usage``.
    After: devuelve ``(libre, total)`` en bytes para formatear el registro.
    """
    usage = shutil.disk_usage(CFG.disk_anchor)
    return usage.free, usage.total


def _record_disk_free(ca, ops):
    """Registra como maximo una fila diaria de espacio libre sin afectar al tick.

    Before: ``ca`` expone ``_try_lock``/``_unlock`` y ``ops`` es el directorio operativo.
    During: crea la ruta, toma una vez el lock, lee UTF-8 estricto y anade una fila LF.
    After: devuelve ``None``; cualquier fallo normal se convierte en una advertencia ASCII.
    """
    try:
        path = _disk_log_path(ops)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a+b") as lock_fh:
            ca._try_lock(lock_fh)
            try:
                try:
                    with open(path, "rb") as handle:
                        raw = handle.read()
                except FileNotFoundError:
                    raw = b""
                text = raw.decode("utf-8", errors="strict")
                now = dt.datetime.fromtimestamp(time.time())
                today = now.strftime("%Y-%m-%d")
                if any(line.startswith(today) for line in text.splitlines()):
                    return None
                free_bytes, total_bytes = _disk_log_measure()
                used_bytes = total_bytes - free_bytes
                row = (
                    f"{now.strftime('%Y-%m-%dT%H:%M:%S')},{free_bytes / 1e9:.2f},"
                    f"{used_bytes / 1e9:.2f},{total_bytes / 1e9:.2f},flight_stall_check\n"
                ).encode("ascii")
                prefix = b""
                if raw and not raw.endswith(b"\n"):
                    prefix = b"\n"
                if not raw:
                    prefix += (DISK_LOG_HEADER + "\n").encode("ascii")
                with open(path, "ab") as handle:
                    handle.write(prefix + row)
            finally:
                with contextlib.suppress(Exception):
                    ca._unlock(lock_fh)
    except Exception as exc:
        detail = (
            str(exc)
            .replace("\r", r"\r")
            .replace("\n", r"\n")
            .encode("ascii", errors="backslashreplace")
            .decode("ascii")[:120]
        )
        print(f"STALL_CHECK_WARNING: registro de disco: {type(exc).__name__}: {detail}")
    return None


def check_indexer(out):
    """Adapta la lectura compartida del registro al canal de alertas del latido.

    Before: ``out`` es el acumulador del tick y el lector usa solo ``winreg`` en
        Windows, con import perezoso y vista explicita de 64 bits.
    During: conserva el diagnostico y devuelve sus AVISO como hallazgos normales.
    After: ``_notify_all`` entrega ``rc=1`` sin convertir ningun umbral en gate.
    """
    report = read_indexer_registry()
    out["indexador"] = {
        "label": report["label"],
        "item_count": report["item_count"],
        "num_subkeys": report["num_subkeys"],
    }
    return report["findings"]


def check_hook(out):
    """Detector del hook de seguridad de la rama del vuelo (``claude_guard_entry.py``).

    Before: ``CFG.motor`` puede ser ``None`` o una ruta existente.
    During: valida primero que ``git rev-parse`` resuelva el worktree; un fallo deja el
        detector ciego y no se interpreta como hook ausente.
    After: hook ausente en un worktree válido = URGENTE; no-worktree o repo roto = AVISO ciego.
    """
    if CFG.motor is None:
        out["ciego_hook"] = True
        return []
    rc, _ = _git(CFG.motor, "rev-parse", "--absolute-git-dir")
    if rc != 0:
        out["ciego_hook"] = True
        return [
            (
                "detector-ciego-hook",
                "AVISO",
                "El detector del hook esta ciego: git no pudo resolver el worktree",
            )
        ]
    guard = CFG.motor / ".agent" / "hooks" / "claude_guard_entry.py"
    out["hook_guard_existe"] = guard.exists()
    if not guard.exists():
        return [
            (
                "hook-seguridad",
                "URGENTE",
                "No existe .agent/hooks/claude_guard_entry.py en la rama del vuelo: el hook de seguridad bloquea TODA escritura",
            )
        ]
    return []


def self_check(a):
    """Comprueba que existen y compilan los tres scripts (junto a ``__file__``), la cola y el motor.

    Before: nada que configurar salvo flight-dir/motor (el ops-dir no hace falta).
    During: lee los ficheros del propio directorio; compila los .py; resuelve cola y motor.
    After: imprime ``self-check: OK`` o los problemas; devuelve 0 o 2.
    """
    here = Path(__file__).resolve().parent
    bad = []
    for name in ("comms_alert.py", "notify_user.ps1", "flight_stall_check.py"):
        f = here / name
        if not f.exists():
            bad.append("falta " + name)
        elif name.endswith(".py"):
            try:
                compile(f.read_text(encoding="utf-8-sig"), str(f), "exec")
            except (SyntaxError, ValueError, OSError) as exc:
                bad.append(f"sintaxis {name}: {type(exc).__name__}")
    if "hueco-puestos" not in DETECTOR_NAMES:
        bad.append("falta detector normal hueco-puestos")
    cfg, causes, fatal = _resolve_paths(a, None)
    bad += causes
    if fatal:
        bad.append(fatal)
    if cfg.cola is not None and not cfg.cola.exists():
        bad.append("no existe la cola del usuario")
    if cfg.motor is not None and not cfg.motor.exists():
        bad.append("no existe el motor")
    print("self-check:", "OK" if not bad else "; ".join(bad))
    return 0 if not bad else 2


def _is_unc(cand):
    """Comprueba si una ruta representa un recurso UNC de red.

    Before: ``cand`` es un ``Path`` construido desde la configuracion.
    During: inspecciona ``drive`` y excluye la forma extendida local ``\\?\\C:``.
    After: devuelve ``True`` para drives UNC de red y ``False`` para rutas locales.
    """
    return cand.drive.startswith("\\\\") and not re.fullmatch(
        r"\\\\\?\\[A-Za-z]:", cand.drive
    )


def _resolve_dir(raw, label):
    """Resuelve y valida un directorio local de configuracion.

    Before: ``raw`` es una ruta candidata y ``label`` identifica el parametro.
    During: rechaza UNC y rutas relativas, resuelve con ``strict=True`` y comprueba que sea directorio.
    After: devuelve el ``Path`` real o lanza ``ValueError`` con la causa etiquetada.
    """
    cand = Path(raw)
    if _is_unc(cand):
        raise ValueError(f"{label} en ruta de red (UNC) no admitida")
    if not cand.is_absolute():
        raise ValueError(f"{label} debe ser una ruta absoluta")
    try:
        real = cand.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} no existe o no se resuelve") from exc
    if not real.is_dir():
        raise ValueError(f"{label} no es un directorio")
    return real


def _resolve_paths(a, ops):  # noqa: C901
    """Resuelve cola, motor, worktrees, cupo y umbral de disco (argumento > entorno > derivado).

    Before: ``a`` son los argumentos; ``ops`` es el directorio de operacion ya resuelto
        (None en ``--self-check``).
    During: cada ruta invalida deja ciego SOLO a su detector y suma una causa; el umbral
        de disco invalido es un error de configuracion.
    After: (cfg, causas de detector-sin-config, error fatal o None).
    """
    env = os.environ
    causes = []
    cfg = SimpleNamespace(
        ops=ops,
        state=None,
        cola=None,
        motor=None,
        quota=None,
        quota_soft=QUOTA_SOFT_FALLBACK,
        quota_hard=QUOTA_HARD_FALLBACK,
        quota_fallback=True,
        tick_trace=None,
        roster_quota={},
        session_code=None,
        registry=None,
        archive_index=getattr(a, "archive_index", None),
        encargos_tr=None,
        t3_n=None,
        c1_approved=False,
        store=Path(
            env.get("T3_STATE_DB", Path.home() / ".t3" / "userdata" / "statev2.sqlite")
        ),
        nan_sources={},
        search_min_age_minutes=_search_threshold(
            env.get("STALL_SEARCH_MIN_AGE_MINUTES")
        ),
        search_min_cpu_seconds=_search_threshold(
            env.get("STALL_SEARCH_MIN_CPU_SECONDS")
        ),
    )
    default_nan = {
        "opencode": Path.home() / ".local" / "share" / "opencode" / "opencode.db",
        "kilo": Path.home() / ".local" / "share" / "kilo" / "kilo.db",
    }
    for name, variable in zip(("opencode", "kilo"), NAN_SOURCE_ENV, strict=True):
        raw_source = env.get(variable, str(default_nan[name]))
        if name == "kilo" and variable not in env and not default_nan[name].exists():
            continue  # Kilo esta apagado: sin su base no hay nada que medir.
        cfg.nan_sources[name] = Path(raw_source) if raw_source else None
    cfg.wt_globs, cfg.free_gb_min, cfg.disk_anchor = [], FREE_GB_DEFAULT, Path("/")
    if ops is not None:
        cfg.state = ops / STATE_NAME
    raw = a.flight_dir or env.get(FLIGHT_DIR_ENV)
    try:
        if not raw:
            raise ValueError(
                f"flight-dir sin resolver: pasa --flight-dir o define {FLIGHT_DIR_ENV}"
            )
        cfg.cola = _resolve_dir(raw, "flight-dir") / COLA_REL
        cfg.registry = Path(raw) / "session_registry.json"
        roster = Path(raw) / FLIGHT_ROSTER_NAME
        if roster.is_file():
            try:
                value = json.loads(roster.read_text(encoding="utf-8"))
                quota = value.get("quota", {})
                if isinstance(quota, dict):
                    cfg.roster_quota = quota
                    soft_valid = _is_finite(quota.get("soft_freeze_block_pct"))
                    hard_valid = _is_finite(quota.get("hard_stop_block_pct"))
                    if soft_valid:
                        cfg.quota_soft = quota["soft_freeze_block_pct"]
                    if hard_valid:
                        cfg.quota_hard = quota["hard_stop_block_pct"]
                    cfg.quota_fallback = not (soft_valid and hard_valid)
                cfg.c1_approved = bool(
                    value.get("c1_approved") is True or value.get("c1_aprobado") is True
                )
                candidate_entry = orchestrator_entry(value.get("active_roles", {}))
                candidate = (
                    candidate_entry.get("session_code")
                    if isinstance(candidate_entry, dict)
                    else None
                )
                if re.fullmatch(r"[A-Z]{2,3}-[0-9]{1,4}", str(candidate or "")):
                    cfg.session_code = candidate
            except (OSError, ValueError, AttributeError):
                pass
        cfg.tick_trace = Path(raw) / "ops" / "tick_trace.jsonl"
        raw_encargos = getattr(a, "encargos_tr_file", None) or env.get(ENCARGOS_TR_ENV)
        if raw_encargos:
            candidate_encargos = Path(raw_encargos)
            if _is_unc(candidate_encargos):
                causes.append("encargos-tr-file en ruta de red (UNC) no admitida")
            elif not candidate_encargos.is_absolute():
                causes.append("encargos-tr-file debe ser una ruta absoluta")
            else:
                cfg.encargos_tr = candidate_encargos
        else:
            cfg.encargos_tr = Path(raw) / ENCARGOS_TR_NAME
    except ValueError as exc:
        causes.append(str(exc))
    raw = a.motor_wt or env.get("STALL_MOTOR_WT")
    motor = Path(raw) if raw else Path(__file__).resolve().parents[2]
    if _is_unc(motor):
        causes.append("motor-wt en ruta de red (UNC) no admitida")
    elif motor.is_absolute():
        cfg.motor = motor
        cfg.disk_anchor = Path(motor.anchor or "/")
        globs = env.get("STALL_WT_GLOB")
        cfg.wt_globs = (
            [globs]
            if globs
            else [glob.escape(str(motor.parent)) + os.sep + g for g in SIBLING_GLOBS]
        )
    else:
        causes.append("motor-wt debe ser una ruta absoluta")
    raw = a.quota_file or env.get("STALL_QUOTA_FILE")
    if raw and _is_unc(Path(raw)):
        causes.append("quota-file en ruta de red (UNC) no admitida")
    elif raw and not Path(raw).is_absolute():
        causes.append("quota-file debe ser una ruta absoluta")
    elif raw:
        cfg.quota = Path(raw)
    elif ops is not None:
        cfg.quota = ops / QUOTA_NAME
    if ops is not None:
        cfg.tick_trace = ops / "tick_trace.jsonl"
    t3_raw = getattr(a, "t3_new_rows", None)
    if t3_raw is None:
        t3_raw = env.get(T3_NEW_ROWS_ENV)
    t3_error = None
    if t3_raw is not None:
        try:
            cfg.t3_n = _parse_t3_n(t3_raw)
        except ValueError as exc:
            t3_error = str(exc)
    fatal = _free_gb_min(cfg, env.get("STALL_FREE_GB_MIN"))
    if t3_error:
        fatal = f"{fatal}; {t3_error}" if fatal else t3_error
    return cfg, causes, fatal


def _free_gb_min(cfg, raw):
    """Fija el umbral de disco a partir de la configuracion textual.

    Before: ``cfg`` es el namespace de configuracion y ``raw`` es el valor opcional del entorno.
    During: convierte ``raw`` a ``float`` y valida finitud y no negatividad; si falta conserva el default.
    After: devuelve ``None`` cuando es valido o el texto del error fatal cuando no lo es.
    """
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        return "STALL_FREE_GB_MIN invalido (numero finito no negativo)"
    cfg.free_gb_min = value
    return None


def _save_state(st):
    """Guarda el estado del latido de forma atomica (tmp UNICO por PID + replace).

    Before: ``CFG.state`` y su directorio existen; ``st`` es serializable.
    During: escribe ``stall_state.<pid>.tmp`` y lo sustituye con os.replace.
    After: el estado viejo queda integro si algo falla; el tmp se limpia y el OSError se propaga.
    """
    tmp = CFG.state.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n"
        )
        os.replace(tmp, CFG.state)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _save_task_state(ts):
    """Guarda el reloj de la tarea con un temporal propio y sustitucion atomica.

    Before: ``CFG.ops`` existe y ``ts`` es un numero finito del reloj inyectado o real.
    During: escribe solo ``task_state.<pid>.tmp`` y lo sustituye por ``task_state.json``.
    After: queda un estado JSON con ``ts_tarea``; ante un fallo se elimina el temporal y se
        propaga ``OSError`` sin tocar el estado anterior.
    """
    target = CFG.ops / TASK_STATE_NAME
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps({"ts_tarea": ts}, ensure_ascii=False, indent=1),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _heartbeat_observation(st, now):
    """Clasifica el reloj del latido actual o el campo ``ts`` de transicion.

    Before: ``st`` es el diccionario tolerante de ``stall_state.json`` y ``now`` es el reloj.
    During: prefiere ``ts_latido``; si falta usa el ``ts`` legado, acepta solo relojes finitos
        no futuros y considera stale solo si pasa de 35 minutos (exclusivo).
    After: devuelve ``(ok, nombre_reloj, motivo)``; no escribe estado ni emite avisos.
    """
    if "ts_latido" in st:
        name, value = "ts_latido", st.get("ts_latido")
    elif "ts" in st:
        name, value = "ts antiguo", st.get("ts")
    else:
        return False, "ts_latido", "ts_latido ausente"
    if not _is_finite(value) or value > now:
        return False, name, f"{name} ausente o ilegible"
    age = now - value
    if age > HEARTBEAT_STALE_S:
        return False, name, f"{name} viejo: lleva {int(age / 60)} min sin actualizar"
    return True, name, "fresco"


def _heartbeat_check(a, ca):
    """Ejecuta exclusivamente la sonda que la tarea programada usa cuando T3 esta cerrado.

    Before: ``CFG`` esta resuelto, ``ca`` esta configurado y ``a`` contiene heartbeat-check.
    During: lee ``stall_state.json``, clasifica ``ts_latido`` o el ``ts`` de transicion, avisa
        solo ``latido-muerto`` con owner ``task`` y, fuera de dry-run, escribe ``ts_tarea``.
    After: devuelve 0 si el reloj es fresco, 2 si es viejo/ilegible o si falla el aviso/estado;
        nunca ejecuta los detectores ni escribe ``ts_latido``.
    """
    st = _load_json_dict(CFG.state)
    now = time.time()
    fresh, clock_name, reason = _heartbeat_observation(st, now)
    found = [] if fresh else [(HEARTBEAT_KEY, "URGENTE", reason)]
    state_failed = False
    if not a.dry_run:
        try:
            _save_task_state(now)
        except OSError as exc:
            print(
                f"STALL_CHECK_BROKEN: task_state: {type(exc).__name__}: {str(exc)[:120]}"
            )
            state_failed = True
    if fresh:
        if "event:" + HEARTBEAT_KEY in ca.load_state() and not a.dry_run:
            ca.resolve(HEARTBEAT_KEY, False)
        print(f"heartbeat-check: {clock_name} {reason}")
        return 2 if state_failed else 0
    if a.dry_run:
        print(f"URGENTE {HEARTBEAT_KEY} dry-run: {reason}")
        return 2
    notify_rc = _notify_all(ca, found, a, {}, owner=HEARTBEAT_OWNER)
    return max(2, notify_rc) if state_failed else 2


def _trace_records():
    """Read the bounded tick trace through its production compatibility reader.

    Before: ``CFG.tick_trace`` points to the operation trace file.
    During: parse JSONL records and ignore malformed lines without inventing queue state.
    After: return ordered dictionaries, including legacy v1 records without new fields.
    """
    target = getattr(CFG, "tick_trace", None) or (CFG.ops / "tick_trace.jsonl")
    if not target.is_file():
        return []
    records = []
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines()[
        -256:
    ]:
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _trace_ts(record):
    """Parse an offset-bearing trace timestamp or return null."""
    raw = record.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _queue_missing_evidence(raw, cause):
    """Build the observable fail-closed result for an EAP motive.

    Before: ``raw`` is a parsed EAP declaration and ``cause`` describes the
        unavailable or contradictory same-tick source.
    During: preserve the declared action in a bounded diagnostic string.
    After: return ``OTRO`` and a detail that names why the declaration did not
        validate; no EAP action is silently accepted.
    """
    return "OTRO", f"motivo {raw} NO_MEDIDO: {cause}"


def _queue_launch_evidence(raw, action, launch_id):
    """Contrast an IM/TR launch motive with registry liveness and a confirmed run.

    Before: ``CFG`` may point to a readable registry and projection store.
    During: reuse ``is_declared_launch`` with the exact id from this tick.
    After: return the raw EAP action only when all launch gates pass, otherwise
        return a named fail-closed result and close the read-only connection.
    """
    registry = getattr(CFG, "registry", None)
    store = getattr(CFG, "store", None)
    if (
        registry is None
        or not registry.is_file()
        or store is None
        or not store.is_file()
    ):
        return _queue_missing_evidence(raw, "registry/store ausente")
    connection = None
    try:
        checker = _load_cell_checker()
        sessions = checker._registry(registry)
        connection, _, settled = checker._store_lookup(store)
        valid = is_declared_launch(
            "IM" if action == "IM_LANZADO" else "TR",
            launch_id,
            sessions,
            settled,
            connection,
            set(),
        )
    except Exception as exc:
        return _queue_missing_evidence(
            raw, f"lanzamiento no medido: {type(exc).__name__}"
        )
    finally:
        if connection is not None:
            connection.close()
    if not valid:
        return _queue_missing_evidence(raw, "lanzamiento no confirmado o no vivo")
    return raw, f"motivo {raw}: lanzamiento confirmado"


def _queue_delegated_evidence(raw, launch_id, route):
    """Contrast a delegated-preparation motive with its readable artifact.

    Before: ``route`` is the path declared in the same tick as ``raw``.
    During: open the exact file in binary mode without creating or changing it.
    After: return the EAP motive only for a readable regular file, otherwise a
        named fail-closed result.
    """
    del launch_id
    path = Path(route)
    try:
        if not path.is_file():
            raise OSError("fichero ausente")
        with path.open("rb") as stream:
            stream.read(1)
    except (OSError, ValueError) as exc:
        return _queue_missing_evidence(raw, f"PREPARACION_DELEGADA no legible: {exc}")
    return raw, f"motivo {raw}: fichero legible"


def _queue_registry_message_evidence(raw, message_id):
    """Contrast a user-block motive with each session's ordered message id.

    Before: ``CFG.registry`` points to the flight-owned registry JSON.
    During: inspect only ``celda_asignacion.orden.messageId`` on each session.
    After: return the motive only for an exact non-empty match, otherwise a
        named fail-closed result without accepting alternate message fields.
    """
    path = getattr(CFG, "registry", None)
    if path is None or not path.is_file():
        return _queue_missing_evidence(raw, "registry ausente")
    payload = _load_json_dict(path)
    sessions = payload.get("sessions")
    if not isinstance(sessions, list):
        return _queue_missing_evidence(raw, "registry ilegible")
    for session in sessions:
        if not isinstance(session, dict):
            continue
        try:
            current = session["celda_asignacion"]["orden"]["messageId"]
        except (KeyError, TypeError):
            continue
        if isinstance(current, str) and current and current == message_id:
            return raw, f"motivo {raw}: messageId vigente"
    return _queue_missing_evidence(raw, "messageId no encontrado en celda_asignacion")


def _queue_freeze_evidence(raw):
    """Contrast CONGELACION against the current validated HUECO_MOTIVO object.

    Before: the flight may contain a current per-type or legacy motive object.
    During: reuse the existing validator, including non-empty text and author.
    After: return the EAP motive only for a current CONGELACION declaration;
        missing, invalid, or differently typed objects remain named blindness.
    """
    causes = []
    for kind in HUECO_TYPES:
        motive, cause = _read_hueco_motive(kind)
        if motive is not None and motive.get("motivo") == "CONGELACION":
            return raw, f"motivo {raw}: HUECO_MOTIVO vigente"
        if cause:
            causes.append(f"{kind}: {cause}")
    return _queue_missing_evidence(
        raw, "HUECO_MOTIVO no vigente (" + "; ".join(causes) + ")"
    )


def _queue_saturated_evidence(raw):
    """Contrast SATURADO with the P8 TR progress fields.

    Before: the P8 report is the current flight measurement or fails closed.
    During: require numeric dispatchable TR work and a full live TR target.
    After: return SATURADO only when both fields demonstrate a saturated TR
        lane; a missing field is named as NO_MEDIDO.
    """
    try:
        report, _ = _p8_gap_report()
    except Exception as exc:
        return _queue_missing_evidence(
            raw, f"p8_gap_report no medido: {type(exc).__name__}"
        )
    if not isinstance(report, dict):
        return _queue_missing_evidence(raw, "p8_gap_report no es un objeto")
    dispatchable = report.get("despachables_tr")
    tr_vivos = report.get("tr_vivos")
    if (
        isinstance(dispatchable, int)
        and not isinstance(dispatchable, bool)
        and dispatchable > 0
        and isinstance(tr_vivos, int)
        and not isinstance(tr_vivos, bool)
        and tr_vivos >= TR_TOPE
    ):
        return raw, f"motivo {raw}: TR vivos={tr_vivos}, despachables_tr={dispatchable}"
    return _queue_missing_evidence(
        raw, "p8_gap_report.despachables_tr/tr_vivos ausentes o sin progreso"
    )


def _queue_eap_reason(record, parsed):
    """Validate one parsed EAP action against its required same-tick source.

    Before: ``record`` contains a syntactically valid EAP ``cola_motivo`` and
        ``parsed`` is the canonical projection returned by ``parse_queue_motive``.
    During: dispatch to exactly one of the seven source-specific contrasts.
    After: return the accepted raw action or ``OTRO`` with a named evidence gap.
    """
    raw = record.get("cola_motivo")
    action = parsed["action"]
    arguments = parsed["arguments"]
    if action in {"IM_LANZADO", "TR_LANZADO"}:
        return _queue_launch_evidence(raw, action, arguments[0])
    if action == "PREPARACION_DELEGADA":
        return _queue_delegated_evidence(raw, arguments[0], arguments[1])
    if action in {"COLA_VACIA", "NO_MEDIDO"}:
        queue = _read_encargos_tr(
            getattr(CFG, "encargos_tr", None), getattr(CFG, "t3_n", None)
        )
        if queue.get("estado") == action:
            return raw, f"motivo {raw}: queue.estado={action} ({queue.get('motivo')})"
        return _queue_missing_evidence(
            raw, f"queue.estado={queue.get('estado')}: {queue.get('motivo')}"
        )
    if action == "CONGELACION":
        return _queue_freeze_evidence(raw)
    if action == "SATURADO":
        return _queue_saturated_evidence(raw)
    if action == "BLOQUEO_USUARIO":
        return _queue_registry_message_evidence(raw, arguments[0])
    return _queue_missing_evidence(raw, "accion EAP no soportada")


def _queue_reason(record):
    """Validate CUPO or an EAP motive against same-tick evidence.

    Before: ``record`` is one trace record, possibly legacy, CUPO, or EAP.
    During: preserve the legacy projection byte-for-byte; route only valid EAP
        forms through their named source contrast.
    After: return the canonical motive/detail pair, with unsupported or blind
        EAP declarations downgraded to an observable ``OTRO`` result.
    """
    motive = record.get("cola_motivo")
    parsed = parse_queue_motive(motive)
    if parsed is not None and parsed["projection"] == "eap":
        return _queue_eap_reason(record, parsed)
    if isinstance(motive, str) and motive.partition(" ")[0] in EAP_QUEUE_MOTIVES:
        return _queue_missing_evidence(motive, "forma EAP invalida")
    if motive != "CUPO":
        return (
            motive if isinstance(motive, str) and motive in QUEUE_MOTIVES else "OTRO"
        ), "motivo " + str(motive or "NO_DECLARADO")
    destination = record.get("destino")
    accounts = record.get("quota_accounts")
    if (
        not isinstance(destination, str)
        or not destination
        or not isinstance(accounts, list)
    ):
        return "OTRO", "motivo OTRO NO_MEDIDO"
    for item in accounts:
        if not isinstance(item, dict) or item.get("cuenta") != destination:
            continue
        pct = item.get("block_pct")
        state = item.get("estado_operativo")
        if (
            _is_finite(pct) and pct >= getattr(CFG, "quota_soft", QUOTA_SOFT_FALLBACK)
        ) or state in {
            "CAMBIO",
            "PREPARACION",
        }:
            return "CUPO", f"motivo CUPO: {destination} {pct}%"
    return "OTRO", "motivo OTRO NO_MEDIDO"


def check_cola_despachable(out, st):
    """Report IM dispatchable work left idle across contiguous heartbeat ticks.

    Before: registry/store configuration and the IM queue source are available.
    During: measure only ``_rs1_im_dispatchables``; IM NO_MEDIDO is ciego and
        TR does not participate. Enforce contiguity with
        ``COLA_TICK_MIN_SEPARATION_S`` and ``TICK_GAP_MAX_MIN``; tick_trace
        contributes only textual motive through ``_queue_reason``.
    After: return AVISO or URGENTE with the measured IM total, or remain silent
        when the IM queue is empty or unmeasured.
    """
    if (
        CFG.registry is None
        or not CFG.registry.is_file()
        or CFG.store is None
        or not CFG.store.is_file()
    ):
        return []
    dispatchable_im = _rs1_im_dispatchables()
    if dispatchable_im is None:
        out["cola_despachable_ciego"] = "NO_MEDIDO"
        return []
    checker = _load_cell_checker()
    sessions = checker._registry(CFG.registry)
    connection, _, settled = checker._store_lookup(CFG.store)
    try:
        live = checker.live_ims(sessions, settled)
    finally:
        connection.close()
    if len(live) >= 2:
        st["cola_despachable_ticks"] = 0
        st.pop("cola_despachable_last_ts", None)
        return []
    if dispatchable_im == 0:
        st["cola_despachable_ticks"] = 0
        st.pop("cola_despachable_last_ts", None)
        return []
    now = time.time()
    previous = st.get("cola_despachable_last_ts")
    if isinstance(previous, (int, float)) and not isinstance(previous, bool):
        elapsed = now - previous
        if elapsed < COLA_TICK_MIN_SEPARATION_S:
            return []
        ticks = (
            1
            if elapsed > TICK_GAP_MAX_MIN * 60
            else st.get("cola_despachable_ticks", 0) + 1
        )
    else:
        ticks = 1
    st["cola_despachable_ticks"] = ticks
    st["cola_despachable_last_ts"] = now
    if ticks < DIAG_TICKS:
        return []
    level = "URGENTE" if ticks >= URGENTE_TICKS else "AVISO"
    records = _trace_records()
    detail = "motivo NO_DECLARADO"
    if records:
        _motive, detail = _queue_reason(records[-1])
    return [
        (
            "cola-despachable-ociosa",
            level,
            f"Cola despachable ociosa ({dispatchable_im} despachables medidos en {ticks} ticks), {detail}",
        )
    ]


def now_utc():
    """Return the timezone-aware UTC clock used by the orphan detector.

    Before: the process clock is available and returns seconds since the epoch.
    During: convert the current timestamp to an explicit UTC datetime.
    After: return a timezone-aware ``datetime`` suitable for age comparisons.
    """
    return dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)


def _huerfano_blind(out, cause):
    """Build the observable fail-closed result for the orphan detector.

    Before: ``out`` is the current tick accumulator and ``cause`` names a known blindness.
    During: record the cause and create one diagnostic finding without changing stall state.
    After: return the diagnostic finding; the caller upgrades the tick to rc 2.
    """
    out["huerfano_ciego"] = cause
    return [
        (
            "detector-ciego-huerfano",
            "AVISO",
            f"Detector huerfano ciego: {cause}",
        )
    ]


def _huerfano_registry():
    """Read literal thread identifiers from the selected registry.

    Before: ``CFG.registry`` points to the flight registry file.
    During: decode the JSON object and preserve each identifier as a string without normalization.
    After: return the exact identifier set or raise ``ValueError`` for a missing or malformed file.
    """
    if CFG.registry is None or not CFG.registry.is_file():
        raise ValueError("registry-missing")
    try:
        value = json.loads(CFG.registry.read_text(encoding="utf-8"))
        sessions = value.get("sessions") if isinstance(value, dict) else None
        if not isinstance(sessions, list):
            raise ValueError("registry-missing")
        return {
            str(item.get("threadId"))
            for item in sessions
            if isinstance(item, dict) and item.get("threadId") is not None
        }
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("registry-missing") from exc


def _decode_process_stream(value):
    """Decode PowerShell bytes without letting a locale kill its reader thread.

    Before: ``value`` is stdout/stderr captured as bytes from the Windows PowerShell
        process.
    During: prefer UTF-8, then the Windows PowerShell codepage (cp1252), with replacement
        for an isolated undecodable byte; JSON syntax remains observable to the caller.
    After: return text suitable for diagnostics or JSON parsing without raising a
        ``UnicodeDecodeError`` from the subprocess reader.
    """
    if isinstance(value, str):
        return value
    if not isinstance(value, bytes):
        return str(value or "")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("cp1252", errors="replace")


def _enumerate_processes(*, runner=None):
    """Enumerate Windows processes with the production system tools.

    Before: Windows exposes ``Get-CimInstance`` and ``Get-Process`` through PowerShell.
    During: collect pid, ppid, executable, command line, creation time, and CPU seconds
        in one PowerShell invocation, without adding a Python dependency. Capture bytes
        and decode explicitly so a locale-specific diagnostic cannot break the reader;
        ``runner`` is injectable for deterministic tests and omitted in production.
    After: return a list of dictionaries, or raise a descriptive error when enumeration fails.
    """
    if os.name != "nt":
        raise RuntimeError("enumeracion-solo-Windows")
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        raise RuntimeError("powershell-no-encontrado")
    script = (
        "$ErrorActionPreference='Stop'; "
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "$p=Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
        "[pscustomobject]@{pid=[int]$_.ProcessId; ppid=[int]$_.ParentProcessId; "
        "executable=[string]$_.Name; command_line=[string]$_.CommandLine; "
        "created_at=$_.CreationDate.ToUniversalTime().ToString('o'); "
        "cpu_seconds=if($null -eq $p){0.0}else{[double]$p.CPU}} "
        "} | ConvertTo-Json -Compress"
    )
    run = subprocess.run if runner is None else runner
    result = run(  # noqa: S603 - executable is resolved from system PowerShell PATH
        [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=False,
        timeout=30,
        creationflags=NO_WINDOW,
        check=False,
    )
    if result.returncode != 0:
        detail = (
            _decode_process_stream(result.stderr or result.stdout)
            .strip()
            .replace("\n", " ")
        )
        raise RuntimeError(f"powershell-rc-{result.returncode}: {detail[:120]}")
    try:
        payload = json.loads(_decode_process_stream(result.stdout or b"[]"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("powershell-json-invalido") from exc
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        raise RuntimeError("powershell-payload-invalido")
    return payload


def _process_executable(value):
    """Normalize a process executable name for the closed search/ancestor sets.

    Before: ``value`` is an executable basename or path returned by Windows.
    During: strip a path and optional ``.exe`` suffix case-insensitively.
    After: return the lowercase basename without its platform suffix.
    """
    return Path(str(value or "")).name.lower().removesuffix(".exe")


def _has_agent_ancestor(process, by_pid):
    """Search the complete parent chain for a codex or claude ancestor.

    Before: ``process`` and ``by_pid`` are records from one process snapshot.
    During: walk parents through wrappers such as ``cmd`` and ``node`` with cycle protection.
    After: return true only when any ancestor executable is ``codex`` or ``claude``.
    """
    seen = set()
    parent_pid = process.get("ppid")
    while parent_pid not in (None, 0) and parent_pid not in seen:
        seen.add(parent_pid)
        parent = by_pid.get(parent_pid)
        if parent is None:
            return False
        if _process_executable(parent.get("executable")) in {"codex", "claude"}:
            return True
        parent_pid = parent.get("ppid")
    return False


def _process_age_minutes(record, current):
    """Return a non-negative process age in minutes from a Windows ISO timestamp.

    Before: ``record`` contains the creation timestamp emitted by PowerShell.
    During: parse the timestamp as timezone-aware UTC and compare with ``current``.
    After: return minutes, or ``None`` for malformed/future data.
    """
    raw = record.get("created_at")
    if isinstance(raw, str):
        raw = re.sub(
            r"(\.\d{6})\d+(?=(?:Z|[+-]\d{2}:\d{2})$)",
            r"\1",
            raw,
        )
    return _huerfano_date(raw, current)


def check_busqueda_huerfana(out, st, enumerate_processes=None):
    """Report aged, CPU-heavy search processes descended from codex or claude.

    Before: ``CFG`` has optional user thresholds; ``out`` is the tick accumulator and ``st``
        is existing state. The enumerator is injectable only for deterministic tests.
    During: fail closed on enumeration errors, otherwise filter ``rg``, ``grep``, and ``find``
        and inspect the complete ancestor chain through any wrappers.
    After: return AVISOs with pid/executable/age/CPU, or visible observations without killing
        or changing any process; no threshold means ``umbral_no_fijado`` and no AVISO.
    """
    del st
    age_limit = getattr(CFG, "search_min_age_minutes", None)
    cpu_limit = getattr(CFG, "search_min_cpu_seconds", None)
    if age_limit is None or cpu_limit is None:
        out["umbral_no_fijado"] = 1
        out["busqueda_huerfana"] = 0
        return []
    try:
        rows = (enumerate_processes or _enumerate_processes)()
    except Exception as exc:
        cause = str(exc)[:160] or type(exc).__name__
        out["busqueda_huerfana_ciego"] = cause
        return [
            (
                "busqueda-huerfana-ciego",
                "AVISO",
                f"Detector busqueda huerfana ciego: {cause}",
            )
        ]
    by_pid = {row.get("pid"): row for row in rows if isinstance(row, dict)}
    current = now_utc()
    search_names = {"rg", "grep", "find"}
    found = []
    for row in by_pid.values():
        if _process_executable(row.get("executable")) not in search_names:
            continue
        if not _has_agent_ancestor(row, by_pid):
            continue
        age = _process_age_minutes(row, current)
        cpu = row.get("cpu_seconds")
        if age is None or not isinstance(cpu, (int, float)):
            continue
        if age < age_limit or cpu < cpu_limit:
            continue
        found.append(
            (
                f"busqueda-huerfana-{row.get('pid')}",
                "AVISO",
                f"Proceso busqueda pid={row.get('pid')} "
                f"ejecutable={row.get('executable')} edad_min={age:.1f} cpu_s={cpu:g}",
            )
        )
    out["busqueda_huerfana"] = len(found)
    return found


def _huerfano_date(raw, current):
    """Parse an aware creation timestamp and return its age in minutes.

    Before: ``raw`` is the projection ``created_at`` value and ``current`` is UTC-aware.
    During: parse ISO-8601 without accepting naive or future timestamps.
    After: return a non-negative age in minutes, or ``None`` for an invalid date.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        return None
    age = (current - value.astimezone(dt.timezone.utc)).total_seconds() / 60
    return age if age >= 0 else None


def _active_coordinator_number():
    """Read the number of the active coordinator from the flight roster.

    Before: ``CFG.registry`` is the session registry; the roster sits beside it.
    During: read the roster once and take the code of its orchestrator entry.
    After: return the number, or ``None`` when the roster or the code is unreadable.
    """
    try:
        path = CFG.registry.parent / FLIGHT_ROSTER_NAME
        roles = json.loads(path.read_text(encoding="utf-8"))["active_roles"]
        match = re.fullmatch(r"CO-(\d{1,4})", orchestrator_entry(roles)["session_code"])
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        return None
    return int(match[1]) if match else None


def _is_resting_coordinator(title, active):
    """Tell whether a title declares a coordinator launched at rest and not yet active.

    Before: ``title`` is a thread title and ``active`` the active coordinator's number.
    During: require the ``CO-<n>`` prefix, the words ``en reposo`` and ``n > active``.
    After: return ``False`` on any doubt, ``active`` unreadable included, so it is reported.
    """
    match = CO_REPOSO_RE.match(title) if isinstance(title, str) else None
    return match is not None and active is not None and int(match[1]) > active


def _destinos_con_equipo(connection):
    """Read which T3 projects have their own flight team, and with which initials.

    Before: ``connection`` is the open store; the list lives in the flight's own repository,
        ``.agent/config/destinos_con_equipo.json``: ``{"destinos": [{"proyecto", "siglas"}]}``.
    During: validate every row and match ``proyecto`` with the folder name of exactly one live
        T3 project.
    After: return ``({project_id: siglas}, None)``; with no list, ``({}, None)``; with any doubt,
        ``({}, cause)``. An empty mapping leaves the orphan detector silencing nothing.
    """
    try:
        root = _generalized_project_root()
        path = None if root is None else root / DESTINOS_EQUIPO_RELPATH
        if path is None or not path.exists():
            return {}, None
        rows = json.loads(path.read_text(encoding="utf-8"))["destinos"]
        wanted = {str(row["proyecto"]).lower(): row["siglas"] for row in rows}
        if len(wanted) != len(rows) or len(set(wanted.values())) != len(rows):
            return {}, "repetido"
        if not all(re.fullmatch(r"[A-Z]{2,5}", siglas) for siglas in wanted.values()):
            return {}, "siglas"
        if not wanted:
            return {}, None
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        return {}, "ilegible"
    try:
        projects = connection.execute(
            "SELECT project_id, workspace_root FROM projection_projects "
            "WHERE deleted_at IS NULL"
        ).fetchall()
    except sqlite3.Error:
        return {}, "proyectos-de-t3"
    found = {}
    for project_id, folder in projects:
        name = re.split(r"[\\/]", str(folder).rstrip("\\/"))[-1].lower()
        if name in wanted:
            found[project_id] = wanted[name]
    if sorted(found.values()) != sorted(wanted.values()):
        return {}, "proyecto-no-encontrado-o-repetido"
    return found, None


def check_huerfano(out, st):  # noqa: C901 - explicit fail-closed branches are contractual
    """Find first-level agent threads absent from the literal session registry.

    Before: ``CFG.store`` and ``CFG.registry`` resolve to readable flight artifacts; ``out``
        is the tick accumulator and ``st`` is the existing heartbeat state.
    During: read projection rows and pending approvals in SQLite read-only mode, validate the
        payload/date contract, classify the UTC window, and calculate stable SHA-1 alert keys.
        The cap applies only to emitted findings while ``huerfano_activos`` retains every live key.
        A coordinator titled ``en reposo`` and numbered above the active one is not reported:
        its code is printed and kept in ``out["huerfano_en_reposo"]``.
        A thread of a destination's own team (its project and its initials, ``IM-LLM-1``) is not
        reported either: it is counted, printed and kept in ``out["huerfano_de_destino"]``. An
        approval pending in one of those projects only escalates the orphans of that project.
    After: return AVISO/URGENTE findings, expose active keys and counters, or return an observable
        fail-closed finding with ``out["huerfano_ciego"]``; mark a missing pending-approval
        projection as ``out["huerfano_pending_esquema_cambiado"]``; never mutate ``st``.
    """
    del st
    if CFG.registry is None:
        return _huerfano_blind(out, "registry-missing")
    if CFG.store is None or not CFG.store.exists():
        return _huerfano_blind(out, "store-missing")
    try:
        connection = sqlite3.connect(f"file:{CFG.store}?mode=ro", uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
    except (OSError, sqlite3.Error) as exc:
        return _huerfano_blind(
            out, "store-unavailable" if isinstance(exc, OSError) else "store-corrupt"
        )
    try:
        try:
            rows = connection.execute(
                "SELECT thread_id, project_id, title, runtime_mode, created_at, deleted_at, "
                "payload_json FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            return _huerfano_blind(
                out,
                "store-corrupt"
                if "no such table" in str(exc).lower()
                else "store-unavailable",
            )
        except sqlite3.DatabaseError:
            return _huerfano_blind(out, "store-corrupt")
        try:
            schema_ok, schema_cause = _runtime_requests_schema(connection)
            if not schema_ok:
                pending = set()
                out["huerfano_pending_esquema_cambiado"] = True
                out["huerfano_pending_no_medido_causa"] = schema_cause
            else:
                pending = {
                    row[0]
                    for row in connection.execute(
                        "SELECT DISTINCT t.project_id "
                        "FROM orchestration_v2_projection_runtime_requests r "
                        "LEFT JOIN orchestration_v2_projection_threads t "
                        "ON t.thread_id = r.thread_id "
                        "WHERE r.resolved_at IS NULL AND r.status = 'pending'"
                    )
                }
        except sqlite3.OperationalError:
            return _huerfano_blind(out, "store-unavailable")
        except sqlite3.DatabaseError:
            return _huerfano_blind(out, "store-corrupt")
        destinos, destinos_cause = _destinos_con_equipo(connection)
    finally:
        connection.close()
    if not rows:
        return _huerfano_blind(out, "store-empty")
    try:
        registered = _huerfano_registry()
    except ValueError as exc:
        return _huerfano_blind(out, str(exc))
    current = now_utc()
    illegible = 0
    bad_dates = 0
    resting = []
    de_destino = []
    active = _active_coordinator_number()
    candidates = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            illegible += 1
            continue
        lineage = payload.get("lineage") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or not isinstance(lineage, dict)
            or "parentThreadId" not in lineage
            or "createdBy" not in payload
        ):
            illegible += 1
            continue
        age = _huerfano_date(row["created_at"], current)
        if age is None:
            bad_dates += 1
            continue
        if (
            lineage["parentThreadId"] is not None
            or payload["createdBy"] != "agent"
            or str(row["thread_id"]) in registered
            or row["deleted_at"] is not None
            or age <= GRACIA_MIN
            or age > EXPOSICION_H * 60
        ):
            continue
        if _is_resting_coordinator(row["title"], active):
            resting.append(row["title"].split()[0])
            continue
        siglas = destinos.get(row["project_id"])
        if siglas and re.match(
            rf"(?:CO|IM|TR)-{siglas}-[0-9]{{1,4}}(?:\s|$)", str(row["title"])
        ):
            de_destino.append(row["title"].split()[0])
            continue
        thread_id = str(row["thread_id"])
        key = "huerfano-" + hashlib.sha1(str(thread_id).encode("utf-8")).hexdigest()[:12]  # noqa: S324  # fmt: skip
        waiting = any(
            project not in destinos or project == row["project_id"]
            for project in pending
        )
        level = (
            "URGENTE" if waiting or row["runtime_mode"] == "full-access" else "AVISO"
        )
        candidates.append((key, level, thread_id, row["created_at"]))
    out["huerfano_en_reposo"] = sorted(resting)
    if resting:
        print(
            f"huerfano: en reposo y sin relevar, no avisa: {', '.join(sorted(resting))}"
        )
    out["huerfano_de_destino"] = sorted(de_destino)
    if de_destino:
        print(
            f"huerfano: del equipo de un destino, no avisa: {len(de_destino)} "
            f"({', '.join(sorted(de_destino))})"
        )
    if destinos_cause:
        out["huerfano_destinos_no_medido"] = destinos_cause
        print(
            f"huerfano: lista de destinos sin aplicar ({destinos_cause}): "
            f"{DESTINOS_EQUIPO_RELPATH.as_posix()}"
        )
    out["huerfano_ilegibles"] = illegible
    out["huerfano_fecha_ilegible"] = bad_dates
    if illegible / len(rows) >= ILEGIBLES_MAX_FRAC:
        return _huerfano_blind(out, "payload-illegible")
    candidates.sort(key=lambda item: item[3])
    activos = {item[0] for item in candidates}
    total = len(candidates)
    if total > HUERFANO_CAP_TICK:
        activos.add("huerfano-resumen")
    out["huerfano_activos"] = sorted(activos)
    found = [
        (key, level, f"Hilo huerfano {thread_id} fuera del registry")
        for key, level, thread_id, _created in candidates[:HUERFANO_CAP_TICK]
    ]
    if total > HUERFANO_CAP_TICK:
        found.append(("huerfano-resumen", "AVISO", f"{total} hilos huerfanos vigentes"))
    return found


def _nan_json_records(path):
    """Read a bounded JSON fixture/source used by the NaN detector.

    Before: ``path`` identifies a readable JSON source.
    During: read at most one megabyte and accept a list or one mapping.
    After: return ``(records, reason)``; malformed or oversized input is UNKNOWN.
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return [], "source-too-large"
        value = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return [], "source-corrupt"
    if isinstance(value, list) and all(isinstance(item, dict) for item in value):
        return value, None
    if isinstance(value, dict):
        return [value], None
    return [], "source-schema"


def _nan_period_start(now=None):
    """Calculate the starting timestamp of the current Nan accounting period.

    Before: ``now`` is an optional UTC datetime; when absent it resolves from CFG or wall clock.
    During: read the reset day and UTC time from configuration and determine the closest past reset boundary.
    After: return the exact UTC datetime for the period start.
    """
    if now is None:
        raw_now = getattr(CFG, "nan_now", None)
        if raw_now is not None:
            now = raw_now
        elif "NAN_NOW" in os.environ:
            now = dt.datetime.fromisoformat(os.environ["NAN_NOW"])
        else:
            now = dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    else:
        now = now.astimezone(dt.timezone.utc)

    raw = os.environ.get(NAN_AGENTS_ENV)
    path = Path(raw) if raw else None
    data = _load_json_dict(path) if path and path.exists() else {}
    registry = data.get("ensemble_registry", {})
    if not isinstance(registry, dict):
        registry = {}
    presupuesto = registry.get("presupuesto_nan", {})
    periodo = presupuesto.get("periodo", {}) if isinstance(presupuesto, dict) else {}
    if not periodo:
        canon_path = (
            Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
        )
        canon_data = _load_json_dict(canon_path)
        canon_reg = canon_data.get("ensemble_registry", {})
        canon_presupuesto = (
            canon_reg.get("presupuesto_nan", {}) if isinstance(canon_reg, dict) else {}
        )
        periodo = (
            canon_presupuesto.get("periodo", {})
            if isinstance(canon_presupuesto, dict)
            else {}
        )
    dia = int(periodo.get("dia_reinicio", 7))
    hora_str = str(periodo.get("hora_reinicio_utc", "18:31:00"))
    parts = hora_str.split(":")
    hour = int(parts[0]) if len(parts) > 0 else 18
    minute = int(parts[1]) if len(parts) > 1 else 31
    second = int(parts[2]) if len(parts) > 2 else 0

    max_day_curr = calendar.monthrange(now.year, now.month)[1]
    candidate_curr = dt.datetime(
        now.year,
        now.month,
        min(dia, max_day_curr),
        hour,
        minute,
        second,
        0,
        tzinfo=dt.timezone.utc,
    )
    if now >= candidate_curr:
        return candidate_curr

    if now.month == 1:
        prev_year = now.year - 1
        prev_month = 12
    else:
        prev_year = now.year
        prev_month = now.month - 1
    max_day_prev = calendar.monthrange(prev_year, prev_month)[1]
    return dt.datetime(
        prev_year,
        prev_month,
        min(dia, max_day_prev),
        hour,
        minute,
        second,
        0,
        tzinfo=dt.timezone.utc,
    )


def _nan_pricing_table():
    """Read the Nan model pricing table and metadata declarations from agents.json.

    Before: agents.json contains ensemble_registry with precios and backend_keys.
    During: resolve rates per million credits for all declared keys and aliases.
    After: return (pricing_map, meta_config).
    """
    raw = os.environ.get(NAN_AGENTS_ENV)
    path = Path(raw) if raw else None
    data = _load_json_dict(path) if path and path.exists() else {}
    registry = data.get("ensemble_registry", {})
    if not isinstance(registry, dict):
        registry = {}
    if not registry.get("precios") or not registry.get("backend_keys"):
        canon_path = (
            Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
        )
        canon_data = _load_json_dict(canon_path)
        canon_reg = canon_data.get("ensemble_registry", {})
        if not registry.get("precios"):
            registry["precios"] = canon_reg.get("precios", {})
        if not registry.get("backend_keys"):
            registry["backend_keys"] = canon_reg.get("backend_keys", {})
        if not registry.get("presupuesto_nan"):
            registry["presupuesto_nan"] = canon_reg.get("presupuesto_nan", {})
    precios = registry.get("precios", {})
    backend_keys = registry.get("backend_keys", {})
    presupuesto = registry.get("presupuesto_nan", {})

    meta_cfg = {
        "gratuitos": set(
            presupuesto.get(
                "modelos_gratuitos_declarados", ["nan/qwen3.6", "nan/gemma4"]
            )
        ),
        "fuera_pool": set(
            presupuesto.get("proveedores_fuera_del_pool", ["opencode", "opencode-go"])
        ),
        "periodo": presupuesto.get("periodo", {}),
    }

    pricing_map = {}
    for k, pinfo in precios.items():
        rate = pinfo.get("precio_por_m_creditos", {})
        tin = float(rate.get("entrada_sin_cache", 0.0))
        tcache = float(rate.get("cache", 0.0))
        tout = float(rate.get("salida", 0.0))
        binfo = backend_keys.get(k, {})
        m = binfo.get("model")
        if m:
            pricing_map[m] = (tin, tcache, tout)
            if m.startswith("nan/"):
                pricing_map[m[4:]] = (tin, tcache, tout)
            else:
                pricing_map[f"nan/{m}"] = (tin, tcache, tout)
        pricing_map[k] = (tin, tcache, tout)

    return pricing_map, meta_cfg


def _nan_parse_model(model_raw):
    """Normalize a model value without turning unreadable data into a provider.

    Before: ``model_raw`` is a model string, a decoded object, or malformed source data.
    During: parse object-shaped strings through the same path as dictionaries and reject
        values that cannot identify text provider/model fields or that look like paths.
    After: return ``(provider, model_id)`` for readable values, otherwise ``(None, "")``.
    """
    payload = model_raw
    if isinstance(model_raw, str):
        raw = model_raw.strip()
        if not raw:
            return None, ""
        if raw[0] in '{["':
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError, RecursionError):
                return None, ""
            if not isinstance(payload, dict):
                return None, ""
        elif len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in "/\\":
            return None, ""
        else:
            if "/" in raw:
                parts = raw.split("/", 1)
                return parts[0].strip(), parts[1].strip()
            return "", raw
    elif not isinstance(model_raw, dict):
        return None, ""

    mid = payload.get("id") or payload.get("model") or ""
    prov = (
        payload.get("providerID")
        or payload.get("provider")
        or payload.get("backend")
        or ""
    )
    if not isinstance(prov, str) or not isinstance(mid, str):
        return None, ""
    return prov.strip(), mid.strip()


def _nan_model_rate(prov, mid, pricing_map, meta_cfg):
    """Resolve one model rate while preserving free and UNKNOWN classifications.

    Before: ``prov`` and ``mid`` describe one parsed model and the maps contain pricing
        and budget metadata.
    During: apply pool exclusions and declared free models, then try canonical and raw
        model identifiers in the existing pricing order.
    After: return ``(rate, None)`` for a billable/free model or ``(None, reason)`` when
        the model cannot be identified or priced.
    """
    if not mid:
        return None, "modelo-ilegible"

    canon = (
        f"nan/{mid}"
        if prov in NAN_POOL_PROVIDERS and not mid.startswith("nan/")
        else (f"{prov}/{mid}" if prov else mid)
    )
    fuera_pool = meta_cfg["fuera_pool"]
    if (
        prov in fuera_pool
        or any(mid.startswith(f"{foreign}/") for foreign in fuera_pool)
        or mid.endswith("-free")
    ):
        return (0.0, 0.0, 0.0), None
    gratuitos = meta_cfg["gratuitos"]
    if canon in gratuitos or mid in gratuitos or f"nan/{mid}" in gratuitos:
        return (0.0, 0.0, 0.0), None
    if canon in pricing_map:
        return pricing_map[canon], None
    if mid in pricing_map:
        return pricing_map[mid], None

    label = canon
    has_drive = any(
        label[index].isalpha() and label[index + 1] == ":" and label[index + 2] == "/"
        for index in range(len(label) - 2)
    )
    if (
        "\\" in label
        or "//" in label
        or has_drive
        or "/home/" in label
        or "/Users/" in label
    ):
        label = "ruta-omitida"
    else:
        label = label[:80]
    return None, f"modelo-no-tarifado:{label}"


def _nan_rows_cost(rows, pricing_map, meta_cfg, excluded):
    """Aggregate token rows without hiding foreign providers behind UNKNOWN.

    Before: ``rows`` contains model and token aggregates; pricing and metadata are loaded;
        ``excluded`` is the set shared by the period readers.
    During: skip empty rows, record every readable non-pool provider, and continue through
        all rows while retaining the first billability cause.
    After: return ``(total, None)`` when all pool rows are billable/free, otherwise return
        ``(None, first_cause)`` after processing every row.
    """
    total = 0.0
    first_cause = None
    for model_raw, tin, tcache, tout, treason in rows:
        tin = tin or 0
        tcache = tcache or 0
        tout = (tout or 0) + (treason or 0)
        if tin + tcache + tout == 0:
            continue
        prov, mid = _nan_parse_model(model_raw)
        if prov is not None and prov not in NAN_POOL_PROVIDERS:
            excluded.add(prov)
            continue
        rate, cause = _nan_model_rate(prov, mid, pricing_map, meta_cfg)
        if cause is not None:
            if first_cause is None:
                first_cause = cause
            continue
        total += (tin * rate[0] + tcache * rate[1] + tout * rate[2]) / 1000000.0
    if first_cause is not None:
        return None, first_cause
    return total, None


def _nan_rows_previas(path, query, desde, hasta):
    """Lee el gasto que ``rotate_opencode.py`` guardo de las bases ya cambiadas.

    Before: ``path`` es la base viva; a su lado puede estar ``gasto_anterior.db``.
    During: repite la misma consulta sobre ese fichero, en solo lectura.
    After: devuelve sus filas, ninguna si no existe, o propaga ``sqlite3.Error``.
    """
    previo = path.with_name("gasto_anterior.db")
    if not previo.is_file():
        return []
    conexion = sqlite3.connect(f"{previo.as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        return conexion.execute(query, (desde, hasta)).fetchall()
    finally:
        conexion.close()


def _nan_sqlite_records(path, source, excluded):  # noqa: C901
    """Read a bounded metadata sample and a complete credit aggregate.

    Before: ``path`` is an existing SQLite database, ``source`` names its producer, and
        ``excluded`` is the shared provider set for the period pass.
    During: open URI read-only; if an explicit credit column exists, aggregate via 24h window;
        if the real session table exists with token columns, aggregate within the dynamic
        period and multiply by model rates; ignore unbilled tokens and provider models outside the pool.
    After: return ``(records, provenance, reason)`` without mutating the database; foreign
        providers found in the period remain in ``excluded`` even when another row fails.
    """
    connection = None
    records = []
    schema = []
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name LIMIT 100"
            )
        ]
        preferred = (
            ("message", "session")
            if source == "opencode"
            else (
                "session_message",
                "message",
                "session",
            )
        )
        selected_table = None
        has_credit_col = False
        for table in preferred:
            if table not in tables:
                continue
            columns = [
                row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')
            ]
            if not columns:
                continue
            schema.append(f"{table}({','.join(columns)})")
            credit_columns = [
                column
                for column in columns
                if column.lower()
                in {"credits", "credit", "cost_credits", "costcredits"}
            ]
            if credit_columns:
                selected_table = table
                has_credit_col = True
                credit_column = credit_columns[0]
                break

        if has_credit_col:
            now_ms = int(time.time() * 1000)
            since_ms = now_ms - 24 * 60 * 60 * 1000
            columns = [
                row[1]
                for row in connection.execute(f'PRAGMA table_info("{selected_table}")')
            ]
            time_column = next(
                (
                    column
                    for column in ("time_created", "time_updated")
                    if column in columns
                ),
                None,
            )
            if time_column is None:
                return [], [], "source-schema-sin-ventana"
            selected = ",".join(f'"{column}"' for column in columns)
            metadata_query = (
                f'SELECT {selected} FROM "{selected_table}" '  # noqa: S608
                f'WHERE "{time_column}" >= ? AND "{time_column}" <= '
                f'? ORDER BY "{time_column}" DESC LIMIT 256'  # noqa: S608
            )
            rows = connection.execute(
                metadata_query,
                (since_ms, now_ms),
            ).fetchall()
            metadata = [dict(zip(columns, row, strict=True)) for row in rows]
            total = connection.execute(
                f'SELECT SUM("{credit_column}") FROM "{selected_table}" '  # noqa: S608
                f'WHERE "{time_column}" >= ? AND "{time_column}" <= ?',
                (since_ms, now_ms),
            ).fetchone()[0]
            if total is None:
                return [], [], "source-no-credits"
            aggregate = {
                "credits": total,
                "credits_24h": total,
                "__nan_aggregate__": True,
            }
            for record in metadata:
                raw_data = record.get("data")
                try:
                    payload = (
                        json.loads(raw_data) if isinstance(raw_data, str) else None
                    )
                except (TypeError, ValueError, RecursionError):
                    payload = None
                if isinstance(payload, dict):
                    for key in (
                        "nivel",
                        "level",
                        "autorizacion",
                        "authorization",
                        "peticion_usuario",
                        "user_request",
                        "ritmo_24h",
                        "rate_24h",
                    ):
                        if key in payload and key not in aggregate:
                            aggregate[key] = payload[key]
            records.extend(
                [aggregate]
                + [{**record, "__nan_metadata_only__": True} for record in metadata]
            )
            return records, schema, None

        if "session" in tables:
            columns = [
                row[1] for row in connection.execute('PRAGMA table_info("session")')
            ]
            if not any("session(" in s for s in schema):
                schema.append(f"session({','.join(columns)})")
            if (
                "time_created" in columns
                and "tokens_input" in columns
                and "model" in columns
            ):
                selected_table = "session"
                start_dt = _nan_period_start()
                start_ms = int(start_dt.timestamp() * 1000)
                now_dt = getattr(CFG, "nan_now", None)
                if now_dt is None and "NAN_NOW" in os.environ:
                    now_dt = dt.datetime.fromisoformat(os.environ["NAN_NOW"])
                now_ms = int((now_dt.timestamp() if now_dt else time.time()) * 1000)

                pricing_map, meta_cfg = _nan_pricing_table()
                if "tokens_reasoning" in columns:
                    agg_query = (
                        'SELECT "model", SUM("tokens_input"), '
                        'SUM(COALESCE("tokens_cache_read", 0)), SUM("tokens_output"), '
                        'SUM(COALESCE("tokens_reasoning", 0)) '
                        'FROM "session" WHERE "time_created" >= ? AND "time_created" <= ? '
                        'GROUP BY "model"'
                    )
                else:
                    agg_query = (
                        'SELECT "model", SUM("tokens_input"), '
                        'SUM(COALESCE("tokens_cache_read", 0)), SUM("tokens_output"), '
                        "0 "
                        'FROM "session" WHERE "time_created" >= ? AND "time_created" <= ? '
                        'GROUP BY "model"'
                    )
                agg_rows = connection.execute(agg_query, (start_ms, now_ms)).fetchall()
                agg_rows += _nan_rows_previas(path, agg_query, start_ms, now_ms)

                total_credits, err = _nan_rows_cost(
                    agg_rows, pricing_map, meta_cfg, excluded
                )
                if err is not None:
                    return [], schema, err

                since_24h_ms = now_ms - 24 * 60 * 60 * 1000
                agg_24h_rows = connection.execute(
                    agg_query, (since_24h_ms, now_ms)
                ).fetchall()
                agg_24h_rows += _nan_rows_previas(path, agg_query, since_24h_ms, now_ms)
                excluded_24h = set()
                total_credits_24h, err_24h = _nan_rows_cost(
                    agg_24h_rows, pricing_map, meta_cfg, excluded_24h
                )
                if total_credits_24h is None:
                    return [], schema, err_24h

                selected = ",".join(f'"{col}"' for col in columns)
                metadata_query = (
                    f'SELECT {selected} FROM "session" '  # noqa: S608
                    f'WHERE "time_created" >= ? AND "time_created" <= ? '
                    f'ORDER BY "time_created" DESC LIMIT 256'
                )
                meta_rows = connection.execute(
                    metadata_query, (start_ms, now_ms)
                ).fetchall()
                metadata = [dict(zip(columns, row, strict=True)) for row in meta_rows]
                aggregate = {
                    "credits": total_credits,
                    "credits_24h": total_credits_24h,
                    "__nan_aggregate__": True,
                }
                for record in metadata:
                    raw_data = record.get("metadata") or record.get("data")
                    try:
                        payload = (
                            json.loads(raw_data) if isinstance(raw_data, str) else None
                        )
                    except (TypeError, ValueError, RecursionError):
                        payload = None
                    if isinstance(payload, dict):
                        for key in (
                            "nivel",
                            "level",
                            "autorizacion",
                            "authorization",
                            "peticion_usuario",
                            "user_request",
                            "ritmo_24h",
                            "rate_24h",
                        ):
                            if key in payload and key not in aggregate:
                                aggregate[key] = payload[key]
                if "nivel" not in aggregate and "level" not in aggregate:
                    aggregate["nivel"] = "alto"
                records.extend(
                    [aggregate]
                    + [{**record, "__nan_metadata_only__": True} for record in metadata]
                )
                return records, schema, None

    except (OSError, sqlite3.Error, ValueError):
        return [], [], "source-corrupt"
    finally:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.close()
    if not schema:
        return [], [], "source-schema"
    if selected_table is None:
        return [], [], "sin-campo-de-creditos"
    return records, schema, None


def _nan_source_records(path, source, excluded):
    """Load one configured NaN source while preserving UNKNOWN semantics.

    Before: ``path`` is optional, ``source`` names the producer, and ``excluded`` receives
        readable providers outside the NaN pool from SQLite period rows.
    During: choose the bounded reader and attach source/schema provenance.
    After: return ``(records, provenance, reason)``; absence is never reported as zero.
    """
    if path is None:
        return [], [f"{source}:unconfigured"], "source-unconfigured"
    if not path.exists() or not path.is_file():
        return [], [f"{source}:{path.name}:absent"], "source-absent"
    if path.suffix.lower() == ".json":
        records, reason = _nan_json_records(path)
        if reason is None and not _nan_numbers(records):
            reason = "source-no-credits"
        return records, [f"{source}:{path.name}:json"], reason
    records, schema, reason = _nan_sqlite_records(path, source, excluded)
    return records, [f"{source}:{path.name}:" + ";".join(schema)], reason


def _nan_numbers(value, keys=None):
    """Extract bounded credit values from a source record.

    Before: ``value`` is decoded source data.
    During: recursively inspect mappings/lists and recognize explicit credit/cost keys only.
    After: return finite numeric credit amounts, never token counts or arbitrary numbers.
    """
    keys = keys or {
        "credits",
        "credit",
        "cost_credits",
        "costcredits",
        "total_cost",
    }
    found = []
    if isinstance(value, dict):
        if value.get("__nan_metadata_only__"):
            return found
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if (
                normalized in keys
                and isinstance(item, (int, float))
                and not isinstance(item, bool)
            ):
                if math.isfinite(float(item)) and float(item) >= 0:
                    found.append(float(item))
            elif isinstance(item, (dict, list)):
                found.extend(_nan_numbers(item, keys))
    elif isinstance(value, list):
        for item in value:
            found.extend(_nan_numbers(item, keys))
    return found


def _nan_has_invalid_credit(value):
    """Return whether an explicit credit field is negative, non-finite, or malformed."""
    keys = {"credits", "credit", "cost_credits", "costcredits", "total_cost"}
    if isinstance(value, dict):
        if value.get("__nan_metadata_only__"):
            return False
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in keys:
                if not isinstance(item, (int, float)) or isinstance(item, bool):
                    return True
                try:
                    if not math.isfinite(float(item)) or float(item) < 0:
                        return True
                except (OverflowError, ValueError):
                    return True
            elif isinstance(item, (dict, list)) and _nan_has_invalid_credit(item):
                return True
    elif isinstance(value, list):
        return any(_nan_has_invalid_credit(item) for item in value)
    return False


def _nan_agents_registry():
    """Read the configured per-level ceiling registry without inventing defaults."""
    raw = os.environ.get(NAN_AGENTS_ENV)
    path = (
        Path(raw)
        if raw
        else Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    )
    data = _load_json_dict(path)
    registry = data.get("ensemble_registry")
    ceilings = (
        registry.get("uso_maximo_por_tipo") if isinstance(registry, dict) else None
    )
    if not isinstance(ceilings, dict):
        return {}, "techo-ausente"
    valid = {}
    for level, ceiling in ceilings.items():
        if isinstance(level, str) and level and _is_finite(ceiling) and ceiling >= 0:
            valid[level] = float(ceiling)
    return (valid, None) if valid else ({}, "techo-ausente")


def _nan_metadata(records, ceilings):
    """Collect level, authorization and session-cap metadata from sampled records.

    Before: ``records`` are bounded dictionaries from the two sources.
    During: inspect only explicit T2/T3 field names and preserve missing values as ``None``.
    After: return ``(levels, authorizations, cap, user_request, rate_24h)``.
    """
    levels, authorizations = [], []
    cap = None
    user_request = False
    rate = None
    for record in records:
        if not isinstance(record, dict):
            continue
        level = record.get("nivel", record.get("level"))
        authorization = record.get("autorizacion", record.get("authorization"))
        if isinstance(level, str) and level:
            levels.append(level)
        if isinstance(authorization, str) and authorization:
            authorizations.append(authorization)
        if isinstance(level, str) and level in ceilings:
            candidate = ceilings[level]
            cap = float(candidate) if cap is None else min(cap, float(candidate))
        user_request = user_request or bool(
            record.get("peticion_usuario", record.get("user_request"))
        )
        candidate_rate = record.get("ritmo_24h", record.get("rate_24h"))
        if isinstance(candidate_rate, (int, float)) and math.isfinite(
            float(candidate_rate)
        ):
            rate = float(candidate_rate)
    return levels, authorizations, cap, user_request, rate


def _nan_projection(used, rate, now):
    """Project pool exhaustion using the mandatory reset and seven-day thresholds.

    Before: ``used`` and ``rate`` are measured finite credits and ``now`` is UTC-aware.
    During: with a positive rate calculate exhaustion from the remaining pool and compare it
        to reset and now; a non-positive rate means no observable spending, so there is no
        projected exhaustion to warn about (never an instant URGENTE).
    After: return projection metadata including pool, reset, period, rate and level, with
        ``agotamiento_proyectado`` and ``nivel`` set to ``None`` when the rate is not positive.
    """
    reset = dt.datetime.fromisoformat(NAN_RESET_AT).astimezone(dt.timezone.utc)
    reset_rodado = False
    while reset < now:
        next_month = reset.month % 12 + 1
        next_year = reset.year + (reset.month // 12)
        reset = reset.replace(
            year=next_year,
            month=next_month,
            day=min(reset.day, calendar.monthrange(next_year, next_month)[1]),
        )
        reset_rodado = True
    remaining = max(0.0, NAN_POOL_CREDITS - used)
    exhaustion = None
    level = None
    if remaining <= 0:
        # Pool ya agotado: agotamiento inmediato aunque el ritmo observable sea 0 (m3/H1).
        exhaustion = now
    elif rate > 0:
        try:
            exhaustion = now + dt.timedelta(hours=remaining / rate)
        except (OverflowError, ValueError):
            exhaustion = None
        if exhaustion is None:
            return {
                "pool": NAN_POOL_CREDITS,
                "periodo": "mensual",
                "reinicio": reset.isoformat(),
                "ritmo_observado_24h": rate * 24,
                "agotamiento_proyectado": None,
                "nivel": None,
                "motivo": "sin-agotamiento-observable",
                "reset_rodado": reset_rodado,
            }
    if exhaustion is not None:  # noqa: SIM102 - guard de None; la comparacion estricta de abajo es patron del mutante M2
        if exhaustion < reset:
            level = (
                "URGENTE" if (exhaustion - now).total_seconds() < 7 * 86400 else "AVISO"
            )
    return {
        "pool": NAN_POOL_CREDITS,
        "periodo": "mensual",
        "reinicio": reset.isoformat(),
        "ritmo_observado_24h": rate * 24,
        "agotamiento_proyectado": (
            exhaustion.isoformat() if exhaustion is not None else None
        ),
        "nivel": level,
        "reset_rodado": reset_rodado,
    }


def _nan_unknown_findings(values, records, ceilings, streak, reasons):
    """Build the fail-closed findings for an UNKNOWN NaN reading.

    Before: ``values``/``levels``/``authorizations``/``cap`` reflect only the sources that
        were readable, ``streak`` counts consecutive UNKNOWN readings, and ``reasons``
        contains the ordered causes collected during reading.
    During: deny the cap and the unauthorized premium from the readable partial sum
        (monotone: adding sources can only raise it) and escalate once at two readings.
    After: return the ordered ``gasto-*`` findings; the projection is never evaluated here.
    """
    found = []
    partial = sum(values)
    for record, amount in _nan_session_amounts(records):
        level = record.get("nivel", record.get("level"))
        cap = ceilings.get(level) if isinstance(level, str) else None
        authorization = record.get("autorizacion", record.get("authorization"))
        partial = amount
        if cap is not None and partial > cap:
            found.append(
                (
                    "gasto-tope",
                    "URGENTE",
                    f"Uso parcial {partial:g} supera el tope autorizado {cap:g}",
                )
            )
        if level == "premium" and not _valid_authorization(authorization):
            found.append(
                (
                    "gasto-premium",
                    "URGENTE",
                    "Gasto premium sin autorizacion registrada",
                )
            )
    if streak >= 2:
        cause_text = "; ".join(dict.fromkeys(reasons))
        found.append(
            (
                "gasto-unknown",
                "AVISO",
                f"{cause_text} (gasto NaN sin medir tras dos lecturas)",
            )
        )
    return found


def _valid_authorization(value):
    """Accept only a non-empty authorization identifier, never a denial marker."""
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value.strip().upper() != "DENEGADA"
    )


def _nan_session_amounts(records):
    """Return one finite credit amount and metadata tuple per measured record."""
    result = []
    for record in records:
        if not isinstance(record, dict) or record.get("__nan_metadata_only__"):
            continue
        values = _nan_numbers(record)
        if values:
            result.append((record, sum(values)))
    return result


def _nan_measured_findings(projection, user_request, records, ceilings, used):
    """Build the findings for a fully measured NaN reading.

    Before: ``projection`` comes from ``_nan_projection`` and the metadata from readable sources.
    During: a user request never suppresses a finding and elevates the projection to
        URGENTE (DISENO s.7 / FICHA s.1); premium and cap denials stay unconditional.
    After: return the ordered ``gasto-*`` findings for the tick.
    """
    found = []
    if projection["nivel"]:
        elevated = "URGENTE" if user_request else projection["nivel"]
        detail = "El pool NaN se agotara antes del reinicio"
        if user_request:
            detail += "; la peticion de usuario eleva el estado a URGENTE"
        found.append(("gasto-presupuesto", elevated, detail))
    for record, amount in _nan_session_amounts(records):
        level = record.get("nivel", record.get("level"))
        authorization = record.get("autorizacion", record.get("authorization"))
        cap = ceilings.get(level) if isinstance(level, str) else None
        used = amount
        if level == "premium" and not _valid_authorization(authorization):
            found.append(
                (
                    "gasto-premium",
                    "URGENTE",
                    "Gasto premium sin autorizacion registrada",
                )
            )
        if cap is not None and used > cap:
            found.append(
                (
                    "gasto-tope",
                    "URGENTE",
                    f"Uso {used:g} supera el tope autorizado {cap:g}",
                )
            )
    return found


def check_nan_budget(out, st):
    """Measure NaN budget, premium authorization, projection and session cap.

    Before: ``CFG`` resolves optional source paths and ``st`` is the mutable stall state.
    During: read sources read-only, retain UNKNOWN, update the atomic receipt payload and
        emit only the contractual ``gasto-*`` findings.
    After: return findings; only the later production ``_save_state`` can persist ``st``.
    """
    paths = getattr(CFG, "nan_sources", {})
    if not any(paths.values()):
        out["nan_sources_unconfigured"] = True
        return []
    records, provenance, reasons = [], [], []
    excluded = set()
    for source, path in paths.items():
        values, source_provenance, reason = _nan_source_records(path, source, excluded)
        records.extend(values)
        provenance.extend(source_provenance)
        if reason:
            reasons.append(reason)
    ceilings, ceiling_reason = _nan_agents_registry()
    if ceiling_reason:
        reasons.append(ceiling_reason)
    levels, authorizations, _cap, user_request, explicit_rate = _nan_metadata(
        records, ceilings
    )
    values = _nan_numbers(records)
    if _nan_has_invalid_credit(records):
        reasons.append("creditos-invalidos")
    measured_records = _nan_session_amounts(records)
    if values and any(
        _amount > 0
        and (
            not isinstance(record.get("nivel", record.get("level")), str)
            or not record.get("nivel", record.get("level"))
            or record.get("nivel", record.get("level")) not in ceilings
        )
        for record, _amount in measured_records
    ):
        reasons.append("nivel-o-techo-ausente")
    if not values and not reasons:
        # Sin valores de credito legibles hay UNKNOWN, nunca un cero fabricado,
        # aunque la fuente aporte un ritmo explicito (V1 r2 NIT-8).
        reasons = ["source-no-credits"]
    if reasons:
        streak = _count(st.get(NAN_UNKNOWN_KEY)) + 1
        st[NAN_UNKNOWN_KEY] = streak
        out.update(
            {
                "nan_status": "UNKNOWN",
                "nan_unknown_reason": reasons,
                "nan_provenance": provenance,
                "nan_excluded_providers": sorted(excluded),
            }
        )
        receipt = {
            "nivel": levels[0] if levels else None,
            "uso": None,
            "uso_parcial": sum(values) if values else None,
            "autorizacion": authorizations[0] if authorizations else None,
            "procedencia": provenance,
            "peticion_usuario": user_request,
            "proyeccion": None,
        }
        st["nan_receipt"] = receipt
        # El tope y el premium NO dependen de la proyeccion ni de que TODAS las
        # fuentes sean legibles (V1 r1 hallazgo 1); UNKNOWN solo calla la proyeccion.
        return _nan_unknown_findings(values, records, ceilings, streak, reasons)
    used = sum(values)
    st[NAN_UNKNOWN_KEY] = 0
    if explicit_rate is not None:
        explicit_rate /= 24.0
    used_24h_candidates = [
        float(record["credits_24h"])
        for record in records
        if isinstance(record, dict)
        and "credits_24h" in record
        and isinstance(record["credits_24h"], (int, float))
    ]
    used_24h = sum(used_24h_candidates) if used_24h_candidates else used
    rate = explicit_rate if explicit_rate is not None else used_24h / 24.0
    now = dt.datetime.fromtimestamp(time.time(), tz=dt.timezone.utc)
    projection = _nan_projection(used, rate, now)
    out.update(
        {
            "nan_status": "MEASURED",
            "nan_used": used,
            "nan_provenance": provenance,
            "nan_excluded_providers": sorted(excluded),
            "nan_projection_level": projection["nivel"],
            "nan_projection": projection,
        }
    )
    receipt = {
        "nivel": levels[0] if levels else None,
        "uso": used,
        "autorizacion": authorizations[0] if authorizations else None,
        "procedencia": provenance,
        "peticion_usuario": user_request,
        "proyeccion": projection,
    }
    st["nan_receipt"] = receipt
    return _nan_measured_findings(projection, user_request, records, ceilings, used)


def _relieved_coordinators(chain):
    """Validate the whole relief chain of the roster.

    Before: ``chain`` is the raw ``cadena_contexto``, or ``None`` when absent.
    During: require a list whose entries all carry ``threadId`` and ``session_code``.
    After: return the (threadId, code) pairs, empty without a chain; raise ``ValueError``
        on any unreadable entry.
    """
    if chain in (None, []):
        return []
    if not isinstance(chain, list):
        raise ValueError("cadena_contexto ilegible")
    pairs = []
    for entry in chain:
        pair = (
            (entry.get("threadId"), entry.get("session_code"))
            if isinstance(entry, dict)
            else ()
        )
        if not pair or not all(isinstance(x, str) and x.strip() for x in pair):
            raise ValueError("cadena_contexto con una entrada ilegible")
        pairs.append(pair)
    return pairs


def check_co_sin_asentar(out, st):  # noqa: C901 - ramas fail-closed del contrato
    """Detect first-level unsettled coordinator threads outside the active triad.

    Before: ``CFG.store`` points to the selected T3 projection and ``CFG.registry``
        identifies the flight directory; ``st`` is the heartbeat state.
    During: read the store through the canonical read-only checker, classify first-level
        CO rows and their latest runs, then reread the flight roster and apply the cap/
        grace rules without writing any state. With a relief chain, only a CO in it is
        listed to settle; the others outside the triad are named apart.
    After: return one stable AVISO or an observable fail-closed AVISO, preserving the
        blindness cause in ``out`` for reconciliation.
    """
    del st

    def blind(cause):
        """Return the observable fixed-key blindness finding.

        Before: ``cause`` identifies why the store or roster cannot be measured.
        During: record the cause in ``out`` and build the fixed-key AVISO tuple.
        After: return one finding without writing external state.
        """
        out["co_sin_asentar_ciego"] = cause
        return [("co-sin-asentar", "AVISO", f"CO sin asentar: {cause}")]

    if CFG.store is None or not CFG.store.is_file():
        return blind("store no medido")

    checker = _load_cell_checker()
    connection = None
    try:
        connection, _, settled = checker._store_lookup(CFG.store)
        rows = connection.execute(
            "SELECT thread_id, title, created_at, payload_json "
            "FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
        ).fetchall()
        latest_runs = {}
        for thread_id, status, ordinal in connection.execute(
            "SELECT thread_id, status, ordinal FROM orchestration_v2_projection_runs"
        ):
            if not isinstance(thread_id, str) or not isinstance(status, str):
                raise checker.MeasurementError("run ilegible")
            if isinstance(ordinal, bool) or not isinstance(ordinal, (int, float)):
                raise checker.MeasurementError("ordinal de run ilegible")
            if isinstance(ordinal, float) and not ordinal.is_integer():
                raise checker.MeasurementError("ordinal de run ilegible")
            try:
                ordinal_value = int(ordinal)
            except (TypeError, ValueError) as exc:
                raise checker.MeasurementError("ordinal de run ilegible") from exc
            previous = latest_runs.get(thread_id)
            if previous is None or ordinal_value > previous[0]:
                latest_runs[thread_id] = (ordinal_value, status.casefold())
        unsettled = []
        for row in rows:
            title = row["title"] if isinstance(row, sqlite3.Row) else row[1]
            if not isinstance(title, str) or CO_TITLE_RE.match(title) is None:
                continue
            payload_raw = (
                row["payload_json"] if isinstance(row, sqlite3.Row) else row[3]
            )
            try:
                payload = json.loads(payload_raw)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise checker.MeasurementError("payload CO ilegible") from exc
            if not isinstance(payload, dict):
                raise checker.MeasurementError("payload CO no es objeto")
            lineage = payload.get("lineage")
            if lineage is not None and not isinstance(lineage, dict):
                raise checker.MeasurementError("lineage CO ilegible")
            parent = lineage.get("parentThreadId") if lineage else None
            if parent not in (None, ""):
                continue
            thread_id = row["thread_id"] if isinstance(row, sqlite3.Row) else row[0]
            if settled(thread_id):
                continue
            created_at = row["created_at"] if isinstance(row, sqlite3.Row) else row[2]
            try:
                created = dt.datetime.fromisoformat(
                    str(created_at).strip().replace("Z", "+00:00")
                )
            except (TypeError, ValueError) as exc:
                raise checker.MeasurementError("created_at CO ilegible") from exc
            if created.tzinfo is None:
                raise checker.MeasurementError("created_at CO naive")
            code_match = re.match(r"^CO-\d{1,4}", title)
            if code_match is None:
                raise checker.MeasurementError("codigo CO ilegible")
            unsettled.append(
                {
                    "code": code_match.group(0),
                    "threadId": str(thread_id),
                    "created": created.astimezone(dt.timezone.utc),
                    "running": (
                        thread_id in latest_runs
                        and latest_runs[thread_id][1] not in CO_TERMINAL_RUNS
                    ),
                }
            )
    except (checker.MeasurementError, sqlite3.Error, OSError, TypeError, ValueError):
        return blind("store no medido")
    finally:
        if connection is not None:
            connection.close()

    total = len(unsettled)
    if total == 0:
        return []

    if CFG.registry is None:
        return blind("roster no medido")
    roster_path = CFG.registry.parent / FLIGHT_ROSTER_NAME
    try:
        roster = json.loads(roster_path.read_text(encoding="utf-8"))
        if not isinstance(roster, dict):
            raise ValueError("roster no es objeto")
        roles = roster.get("active_roles") if isinstance(roster, dict) else None
        orchestrator = orchestrator_entry(roles) if isinstance(roles, dict) else None
        if (
            not isinstance(orchestrator, dict)
            or not orchestrator.get("threadId")
            or not orchestrator.get("session_code")
        ):
            raise ValueError("orquestador sin threadId")
        supervisor = roles.get("supervisor") if isinstance(roles, dict) else None
        if (
            not isinstance(supervisor, dict)
            or not isinstance(supervisor.get("threadId"), str)
            or not supervisor["threadId"].strip()
            or not isinstance(supervisor.get("session_code"), str)
            or not supervisor["session_code"].strip()
        ):
            raise ValueError("supervisor ilegible")
        effective_ancestro = None
        ancestro_source = None
        if "ancestro_directo" in roles:
            ancestro = roles["ancestro_directo"]
            if (
                not isinstance(ancestro, dict)
                or not isinstance(ancestro.get("threadId"), str)
                or not ancestro["threadId"].strip()
                or not isinstance(ancestro.get("session_code"), str)
                or not ancestro["session_code"].strip()
            ):
                raise ValueError("ancestro_directo ilegible")
            effective_ancestro = ancestro
            ancestro_source = "ancestro_directo"
        relieved = _relieved_coordinators(roster.get("cadena_contexto"))
        if relieved and "ancestro_directo" not in roles:
            effective_ancestro = roster["cadena_contexto"][0]
            ancestro_source = "cadena_contexto[0]"
        since_raw = orchestrator.get("since")
        since = (
            dt.datetime.fromisoformat(since_raw.strip().replace("Z", "+00:00"))
            if isinstance(since_raw, str)
            else None
        )
        if since is None or since.tzinfo is None:
            raise ValueError("since ilegible")
        triad = []
        triad_roles = (orchestrator, supervisor, effective_ancestro)
        triad.extend(
            [
                (str(role.get("threadId") or ""), str(role.get("session_code") or ""))
                for role in triad_roles
                if isinstance(role, dict)
            ]
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return blind("roster no medido")

    def in_triad(item):
        """Return whether a candidate matches a literal active role identity.

        Before: ``item`` is an unsettled CO and ``triad`` contains roster identities.
        During: compare its exact thread ID and extracted code to each role.
        After: return a boolean membership result without changing either input.
        """
        return any(
            item["threadId"] == thread_id or item["code"] == code
            for thread_id, code in triad
        )

    def was_relieved(item):
        """Return whether a coordinator has already been relieved.

        Before: ``item`` is an unsettled CO and ``relieved`` holds the relief chain.
        During: compare its exact thread ID and code with every entry of the chain.
        After: return the membership; without a chain every CO counts, as before.
        """
        return not relieved or any(
            item["threadId"] == thread_id or item["code"] == code
            for thread_id, code in relieved
        )

    outside = [item for item in unsettled if not in_triad(item)]
    outside.sort(key=lambda item: (item["created"], item["code"]), reverse=True)
    candidates = [
        item for item in outside if not item["running"] and was_relieved(item)
    ]
    incoming = [item["code"] for item in outside if not was_relieved(item)]
    out["co_sin_asentar"] = [
        {"code": item["code"], "threadId": item["threadId"]} for item in candidates
    ]
    overdue = (
        now_utc() - since.astimezone(dt.timezone.utc)
    ).total_seconds() > CO_GRACIA_MIN * 60
    if total <= CO_TOPE and not (overdue and candidates):
        return []
    if candidates:
        detail = "asentar " + ", ".join(item["code"] for item in candidates)
    else:
        detail = "ninguno asentable"
    text = f"{total} CO de primer nivel sin asentar (tope {CO_TOPE}"
    if overdue and candidates:
        text += f"; pasados {CO_GRACIA_MIN} min del ACTIVO {orchestrator.get('session_code', 'desconocido')}"
    text += f"): {detail}"
    if effective_ancestro is None:
        text += "; terna sin ancestro directo en el roster"
    else:
        text += (
            f"; ancestro directo excluido {effective_ancestro['session_code']}"
            f" (fuente {ancestro_source})"
        )
    if incoming:
        text += "; fuera de la terna y sin relevar: " + ", ".join(incoming)
    return [("co-sin-asentar", "AVISO", text)]


FRONTERA_RECIBO_IM_TR = dt.datetime.fromisoformat("2026-11-26T17:28:44+01:00")


def _im_tr_thread_id(session):
    """Resolve the current and legacy registry keys for an IM/TR thread.

    Before: ``session`` is a registry row that may use either the current or
        legacy thread-key spelling.
    During: inspect ``threadId`` first, then ``thread_id``, accepting only
        non-empty strings after stripping for the readability guard.
    After: return the selected original string or ``None`` when neither key is
        readable.
    """
    for key in ("threadId", "thread_id"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _im_tr_receipt_roots():
    """Return the legacy roots and the first real ancestor receipt root.

    Before: ``CFG.registry`` points to a readable flight registry path.
    During: preserve the three historical parent probes and cwd, then inspect
        at most eight resolved ancestors for the first integration-receipt dir.
    After: return candidate roots without raising path-resolution errors.
    """
    roots = []
    with contextlib.suppress(IndexError, OSError, ValueError):
        roots.extend(
            CFG.registry.parent.parents[index]
            / ".agent"
            / "runtime"
            / "integration_receipts"
            for index in range(3)
        )
    roots.append(Path.cwd() / ".agent" / "runtime" / "integration_receipts")
    try:
        resolved_registry = CFG.registry.resolve()
        for ancestor in list(resolved_registry.parents)[:8]:
            candidate = ancestor / ".agent" / "runtime" / "integration_receipts"
            if candidate.is_dir():
                roots.append(candidate)
                break
    except (OSError, ValueError):
        pass
    return roots


def _im_tr_ticket(session):
    """Derive the receipt ticket from an explicit field or the session slot.

    Before: ``session`` is an IM/TR registry row with optional ``ticket`` and
        ``slot`` values.
    During: prefer a non-empty ticket string, otherwise find the first bounded
        three-digit/lowercase-letter token in ``slot``.
    After: return a normalized ``WOT-2026-NNNx`` ticket or ``None``.
    """
    ticket = session.get("ticket")
    if isinstance(ticket, str) and ticket.strip():
        return ticket.strip()
    slot = session.get("slot")
    if not isinstance(slot, str):
        return None
    match = re.search(r"(?<!\d)(\d{3}[a-z]{1,2})(?![a-z0-9])", slot)
    return f"WOT-2026-{match.group(1)}" if match else None


def _im_tr_started(value):
    """Parse an IM/TR start timestamp, including Python 3.10 UTC suffixes.

    Before: ``value`` may be a registry timestamp string, a non-string, or an
        invalid/naive timestamp.
    During: trim the value, normalize only a final ``Z``/``z`` to ``+00:00``,
        parse it, and reject parse errors and timestamps without timezone data.
    After: return an aware datetime or ``None`` without propagating parse errors.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        if text[-2:-1] in ("Z", "z"):
            return None
        text = text[:-1] + "+00:00"
    try:
        started_at = dt.datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    return started_at if started_at.tzinfo is not None else None


def _parse_generalized_epoch(value):
    """Before: valor de reloj no confiable; During: acepta epoch o ISO aware;
    After: devuelve segundos UTC o ``None`` sin lanzar excepciones."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.timezone.utc).timestamp()


def _espera_observation_paths(root):
    """Before: root de destino; During: enumera vivo y archive de ESPERA;
    After: devuelve rutas regulares, sin crear ningun store."""
    root = Path(root)
    runtime = root / ".agent" / "runtime"
    candidates = [
        root / ESPERA_OBSERVATIONS_ARCHIVE_RELPATH,
        runtime / "archive" / "espera_observations.jsonl",
        root / ESPERA_OBSERVATIONS_RELPATH,
    ]
    with contextlib.suppress(OSError):
        candidates.extend(
            sorted((runtime / "archive").glob("espera_observations*.json"))
        )
    return [path for path in dict.fromkeys(candidates) if path.is_file()]


def read_espera_observations(root):
    """Before: root de destino con telemetria opcional; During: lee JSONL vivo y
    archive, ordenando por ``ts``; After: devuelve registros validos sin mutar."""
    records = []
    sequence = 0
    for path in _espera_observation_paths(root):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(record, dict):
                records.append(
                    (record, _parse_generalized_epoch(record.get("ts")), sequence)
                )
            sequence += 1
    records.sort(key=lambda item: (item[1] is not None, item[1] or 0, item[2]))
    return [record for record, _timestamp, _sequence in records]


def _thread_observation_id(session):
    """Before: fila de registry; During: resuelve su identidad estable;
    After: devuelve un identificador o ``None``."""
    if not isinstance(session, dict):
        return None
    for key in ("threadId", "thread_id", "session_id", "code", "id"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _has_active_execution(session):
    """Before: fila de registry; During: revisa turnos y tool-calls en vuelo;
    After: ``True`` si alguno sigue activo, sin inferir actividad externa."""
    if not isinstance(session, dict):
        return True
    keys = (
        "active_turn",
        "turn_active",
        "turn_in_progress",
        "activeTurn",
        "active_tool_call",
        "tool_call_in_progress",
        "toolCallInProgress",
        "in_flight_tool_call",
    )
    for key in keys:
        value = session.get(key)
        if value is True:
            return True
        if isinstance(value, str) and value.casefold() in {
            "active",
            "running",
            "in_progress",
        }:
            return True
    for key in ("tool_call", "tool_calls", "active_tool_calls"):
        value = session.get(key)
        if isinstance(value, (list, tuple, set, dict)) and value:
            return True
        if isinstance(value, str) and value.strip():
            return True
    return False


def _next_external_wait_epoch(session, now):
    """Before: fila y reloj actual; During: lee la proxima espera externa;
    After: devuelve su epoch absoluto o ``None``."""
    if not isinstance(session, dict):
        return None
    for key in ("next_external_wait_seconds", "next_external_wait_s"):
        value = session.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            return now + float(value)
    for key in (
        "next_external_wait_at",
        "next_external_wait_until",
        "nextExternalWaitAt",
    ):
        epoch = _parse_generalized_epoch(session.get(key))
        if epoch is not None:
            return epoch
    return None


def is_sin_trabajo_avanzable(session, observations, now=None):
    """Before: registry row, observaciones JSONL y reloj inyectable; During:
    aplica las tres condiciones AND de P10; After: ``True`` solo si las tres
    condiciones son medibles y verdaderas."""
    if now is None:
        now = time.time()
    if (
        not isinstance(now, (int, float))
        or isinstance(now, bool)
        or not math.isfinite(now)
    ):
        return False
    if _has_active_execution(session):
        return False
    identity = _thread_observation_id(session)
    if not identity or not isinstance(observations, list):
        return False
    matching = [
        record
        for record in observations
        if isinstance(record, dict)
        and record.get("session_id")
        in {identity, session.get("session_id"), session.get("threadId")}
    ]
    if not matching or matching[-1].get("marker_type") != "NADA":
        return False
    next_wait = _next_external_wait_epoch(session, float(now))
    return next_wait is not None and next_wait - float(now) > ESPERA_WAIT_THRESHOLD_S


def _generalized_project_root():
    """Before: CFG/env pueden declarar el destino; During: resuelve su root;
    After: devuelve una ruta candidata sin leer ni escribir artefactos."""
    configured = getattr(CFG, "project_root", None) or os.environ.get(
        "AGENT_PROJECT_ROOT"
    )
    if configured:
        return Path(configured).resolve()
    flight_dir = _hueco_flight_dir()
    if flight_dir is not None:
        try:
            return flight_dir.resolve().parents[3]
        except (IndexError, OSError, ValueError):
            return None
    return None


def _generalized_backlog_rows(root):
    """Before: root destino; During: censa filas Prioridad-led vivas;
    After: devuelve filas normalizadas y nunca modifica backlog."""
    backlog = Path(root) / ".agent" / "collaboration" / "backlog.md"
    try:
        lines = backlog.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    rows = []
    for line in lines:
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 8 or cells[0] not in {"Alta", "Media", "Baja"}:
            continue
        ticket, status, dependency, reactivation = (
            cells[1],
            cells[4],
            cells[5],
            cells[7],
        )
        if status not in GENERALIZED_SEAT_LIVE_STATES:
            continue
        rows.append(
            {
                "ticket": ticket,
                "title": cells[2],
                "status": status,
                "dependency": dependency,
                "reactivation": reactivation,
                "raw": line,
            }
        )
    return rows


FILA_SIN_ARCHIVAR_GRACIA_S = 60 * 60


def _fila_sin_archivar_receipts(receipts_dir):
    """Lee y agrupa recibos validos por ticket.

    Before: ``receipts_dir`` es una carpeta de recibos existente.
    During: descarta recibos no integrados y cuenta los ilegibles.
    After: devuelve ``(ticket -> (epoch, instante UTC), ilegibles)``.
    """
    latest = {}
    ilegibles = 0
    receipt_paths = sorted(receipts_dir.glob("*.json"))
    for receipt_path in receipt_paths:
        try:
            payload = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict) or payload.get("merged") is not True:
                continue
            ticket = payload.get("ticket")
            ts = payload.get("ts")
            if (
                not isinstance(ticket, str)
                or not ticket.strip()
                or not isinstance(ts, str)
            ):
                continue
            instant = dt.datetime.fromisoformat(ts)
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=dt.timezone.utc)
            instant = instant.astimezone(dt.timezone.utc)
            epoch = instant.timestamp()
        except (
            OSError,
            ValueError,
            TypeError,
            OverflowError,
        ):
            ilegibles += 1
            continue
        previous = latest.get(ticket)
        if previous is None or epoch > previous[0]:
            latest[ticket] = (epoch, instant)
    return latest, ilegibles


def _fila_sin_archivar_candidates(rows, latest, now):
    """Selecciona filas cuyo recibo mas reciente ya supero la gracia.

    Before: ``rows`` son filas vivas y ``latest`` recibos agrupados.
    During: casa ids completos y tickets sufijo antes de aplicar la gracia.
    After: devuelve tuplas ``(fila, instante UTC)`` candidatas.
    """
    candidates = []
    for row in rows:
        matching = [
            (ticket, receipt)
            for ticket, receipt in latest.items()
            if ticket == row["ticket"] or row["ticket"].endswith(f"-{ticket}")
        ]
        if not matching:
            continue
        _, receipt = max(matching, key=lambda item: item[1][0])
        if now - receipt[0] > FILA_SIN_ARCHIVAR_GRACIA_S:
            candidates.append((row, receipt[1]))
    return candidates


def _fila_sin_archivar_compare(root, row, instant, show_cache):
    """Compara una fila viva con su revision de backlog anterior al recibo.

    Before: ``row`` es candidata y ``instant`` esta en UTC.
    During: ejecuta solo ``git log`` y ``git show`` y reutiliza shows por commit.
    After: devuelve ``(igual, causa)`` sin dejar escapar fallos de Git o lectura.
    """
    try:
        rc, commit_output = _git(
            root,
            "log",
            "-1",
            "--format=%H",
            f"--before={instant.isoformat()}",
            "--",
            ".agent/collaboration/backlog.md",
            raw=True,
        )
        if rc != 0:
            return False, f"git fallo en log (rc {rc})"
        commit = commit_output.decode("utf-8-sig").strip()
        if not commit:
            return False, "sin commit anterior"
        if commit not in show_cache:
            show_rc, show_output = _git(
                root,
                "show",
                f"{commit}:./.agent/collaboration/backlog.md",
                raw=True,
            )
            if show_rc != 0:
                return False, f"git fallo en show (rc {show_rc})"
            show_cache[commit] = show_output.decode("utf-8-sig").splitlines()
        old_lines = show_cache[commit]
        return row["raw"] in old_lines, None
    except (OSError, TimeoutExpired, UnicodeDecodeError) as exc:
        return False, f"{type(exc).__name__} en git"


def check_fila_sin_archivar(out):
    """Detecta filas vivas que siguen intactas despues de integrar un ticket.

    Before: el destino generalizado puede declarar recibos de integracion y un
        ``backlog.md`` con filas vivas.
    During: lee recibos y compara cada candidato con el ultimo ``backlog.md``
        anterior al recibo, sin modificar ningun artefacto del destino.
    After: devuelve hallazgos de aviso y deja en ``out`` los contadores o la
        causa corta de cualquier medicion ciega.
    """
    root = _generalized_project_root()
    if root is None:
        out["fila_sin_archivar_motivo"] = "root no resoluble"
        return []
    receipts_dir = Path(root) / ".agent" / "runtime" / "integration_receipts"
    if not receipts_dir.is_dir():
        out["fila_sin_archivar_motivo"] = "sin carpeta de recibos"
        return []

    latest, ilegibles = _fila_sin_archivar_receipts(receipts_dir)
    out["fila_sin_archivar_ilegibles"] = ilegibles

    now = time.time()
    old_receipts = [
        item for item in latest.values() if now - item[0] > FILA_SIN_ARCHIVAR_GRACIA_S
    ]
    if not old_receipts:
        return []

    backlog = Path(root) / ".agent" / "collaboration" / "backlog.md"
    try:
        backlog.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        cause = f"backlog ilegible ({type(exc).__name__})"
        out["fila_sin_archivar_ciego"] = cause[:120]
        return [
            (
                "fila-sin-archivar-no-medido",
                "AVISO",
                f"No se pudo comprobar si hay filas sin archivar: {cause}",
            )
        ]

    rows = _generalized_backlog_rows(root)
    candidates = _fila_sin_archivar_candidates(rows, latest, now)
    if not candidates:
        return []

    out["fila_sin_archivar"] = {
        "candidatos": len(candidates),
        "iguales": 0,
    }
    found = []
    show_cache = {}
    failure_cause = None

    for row, instant in candidates:
        equal, cause = _fila_sin_archivar_compare(root, row, instant, show_cache)
        if cause:
            failure_cause = failure_cause or cause
            continue
        if equal:
            out["fila_sin_archivar"]["iguales"] += 1
            fecha = instant.strftime("%Y-%m-%d %H:%M")
            found.append(
                (
                    f"fila-sin-archivar-{row['ticket']}",
                    "AVISO",
                    f"{row['ticket']} se integro el {fecha} UTC y su fila de backlog.md sigue igual: archivala o reducela a lo que falta",
                )
            )

    if failure_cause:
        cause = failure_cause[:120]
        out["fila_sin_archivar_ciego"] = cause
        found.append(
            (
                "fila-sin-archivar-no-medido",
                "AVISO",
                f"No se pudo comprobar si hay filas sin archivar: {cause}",
            )
        )
    return found


ENTREGA_SIN_INTEGRAR_H = 48
_ENTREGA_ID = r"[A-Z]+-\d{4}-\d{3}[a-z]*"
_ENTREGA_FORMAS = (
    re.compile(rf"^({_ENTREGA_ID}):"),
    re.compile(rf"^[a-z]+\(({_ENTREGA_ID})\)!?:"),
    re.compile(rf"\(({_ENTREGA_ID})\)\s*$"),
)
_ENTREGA_EVIDENCIA = ("tests/sandbox/", ".agent/runtime/")
_ENTREGA_TRAMO = re.compile(r"\d{3}[a-z]*")


class _EntregaNoMedidaError(Exception):
    """Before: una medicion puede fallar.
    During: conserva la causa del fallo de lectura.
    After: permite avisar sin borrar el estado medido.
    """


def _entrega_git(motor, *args, sep="\n"):
    """Before: recibe una orden Git de lectura y su separador.
    During: ejecuta Git en bytes y separa los trozos no vacios.
    After: devuelve la lista UTF-8 o lanza _EntregaNoMedidaError.
    """
    try:
        rc, raw = _git(motor, *args, raw=True)
    except (OSError, TimeoutExpired) as exc:
        raise _EntregaNoMedidaError(f"{type(exc).__name__} en git {args[0]}") from exc
    if rc != 0:
        raise _EntregaNoMedidaError(f"git fallo en {args[0]} (rc {rc})")
    return [piece for piece in raw.decode("utf-8", "replace").split(sep) if piece]


def _entrega_id(subject):
    """Before: recibe el asunto de un commit.
    During: prueba las tres formas de asunto de entrega.
    After: devuelve el ticket encontrado o None.
    """
    for forma in _ENTREGA_FORMAS:
        hit = forma.search(subject)
        if hit:
            return hit.group(1)
    return None


def _entrega_tickets(subject, ref, universe):
    """Before: recibe asunto, referencia y universo de tickets.
    During: prioriza forma, mencion explicita y tramos de la rama.
    After: devuelve los ids del universo atribuidos al commit.
    """
    propio = _entrega_id(subject)
    if propio:
        return {propio} & universe
    named = set(re.findall(rf"(?<![\w-]){_ENTREGA_ID}(?!\w)", subject))
    if named:
        return named & universe
    tramos = {
        tramo
        for tramo in re.split(r"[-/]", ref.removeprefix("refs/heads/"))
        if _ENTREGA_TRAMO.fullmatch(tramo)
    }
    return {ticket for ticket in universe if ticket.rsplit("-", 1)[-1] in tramos}


def _entrega_lentes(root, sha):
    """Before: recibe la raiz del destino y un sha completo.
    During: lee filas JSON del scorecard y cuenta backends APPROVE distintos.
    After: devuelve el conteo, sin registro o no medido.
    """
    path = Path(root) / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    keys = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return "sin registro"
    except (OSError, UnicodeDecodeError):
        return "no medido"
    for line in lines:
        if sha not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return "no medido"
        if not isinstance(row, dict):
            return "no medido"
        if row.get("commit_sha") == sha and row.get("outcome") == "APPROVE":
            keys.add(row.get("backend_key"))
    return str(len(keys)) if keys else "sin registro"


def _entrega_candidatos(motor, universe):
    """Before: recibe el motor y los tickets activos del backlog.
    During: selecciona commits de ramas implantador no identicos a HEAD.
    After: devuelve candidatos posteriores a la regla de entrega integrada.
    """
    head = [
        line.split("\t", 1)
        for line in _entrega_git(
            motor, "log", "--no-merges", "--format=%ct%x09%s", "HEAD"
        )
    ]
    subjects = {subject for _, subject in head}
    landed = {}
    for stamp, subject in head:
        ticket = _entrega_id(subject)
        if ticket:
            landed[ticket] = max(landed.get(ticket, 0), int(stamp))
    candidates = []
    for line in _entrega_git(
        motor,
        "log",
        "--no-merges",
        "--source",
        "--format=%H%x09%S%x09%at%x09%ct%x09%s",
        "--branches=implantador/*",
        "--branches=implantador-*",
        "--not",
        "HEAD",
    ):
        sha, ref, author, commit, subject = line.split("\t", 4)
        if subject in subjects:
            continue
        tickets = {
            ticket
            for ticket in _entrega_tickets(subject, ref, universe)
            if landed.get(ticket, 0) <= int(commit)
        }
        if tickets:
            candidates.append((sha, ref, int(author), tickets))
    return candidates


def _entrega_supervivientes(motor, universe):
    """Before: recibe el motor y los tickets activos del backlog.
    During: confirma candidatos con git cherry y descarta evidencia exclusiva.
    After: devuelve el superviviente mas nuevo por ticket.
    """
    candidates = _entrega_candidatos(motor, universe)
    plus = set()
    for ref in sorted({item[1] for item in candidates}):
        for line in _entrega_git(motor, "cherry", "HEAD", ref):
            if line.startswith("+ "):
                plus.add(line[2:])
    best = {}
    for sha, ref, author, tickets in candidates:
        if sha not in plus:
            continue
        files = _entrega_git(
            motor,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            sha,
            sep="\0",
        )
        if files and all(name.startswith(_ENTREGA_EVIDENCIA) for name in files):
            continue
        for ticket in tickets:
            if ticket not in best or author > best[ticket][0]:
                best[ticket] = (author, sha, ref.removeprefix("refs/heads/"))
    return best


def check_entrega_sin_integrar(out):
    """Before: el destino tiene backlog.md y el motor, ramas de implantadoras.
    During: solo lee git, el backlog y el scorecard; --source da una rama por commit.
        El aviso puede nombrar otra rama que tambien lleva el commit y, si el id solo
        esta en el nombre de la rama, atribuirlo por esa.
    After: avisa de entregas de mas de dos dias o deja marca de no medido.
    """
    root = _generalized_project_root()
    if root is None:
        out["entrega_sin_integrar_motivo"] = "root no resoluble"
        return []
    backlog = Path(root) / ".agent" / "collaboration" / "backlog.md"
    if not backlog.exists():
        out["entrega_sin_integrar_motivo"] = "sin backlog.md"
        return []
    try:
        try:
            backlog.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise _EntregaNoMedidaError(
                f"backlog ilegible ({type(exc).__name__})"
            ) from exc
        universe = {
            row["ticket"]
            for row in _generalized_backlog_rows(root)
            if row["status"] not in {"deferred", "blocked"}
        }
        if not universe:
            return []
        motor = getattr(CFG, "motor", None)
        if motor is None:
            raise _EntregaNoMedidaError("sin motor")
        best = _entrega_supervivientes(motor, universe)
    except (_EntregaNoMedidaError, ValueError) as exc:
        cause = str(exc)[:120]
        out["entrega_sin_integrar_ciego"] = cause
        return [
            (
                "entrega-sin-integrar-no-medido",
                "AVISO",
                f"No se pudo comprobar si hay entregas sin integrar: {cause}",
            )
        ]
    found = []
    now = time.time()
    for ticket, (author, sha, ref) in sorted(best.items()):
        if now - author <= ENTREGA_SIN_INTEGRAR_H * 3600:
            continue
        found.append(
            (
                f"entrega-sin-integrar-{ticket}",
                "AVISO",
                f"{ticket}: entrega {sha[:12]} en {ref} sin integrar desde hace "
                f"{int((now - author) // 3600)} h; lentes APPROVE registradas: "
                f"{_entrega_lentes(root, sha)}. Integrala o, si se descarta, renombra "
                f"la rama a archivada/<nombre>",
            )
        )
    return found


def _residue_element_name(element):
    """Before: elemento declarado en cualquier forma soportada; During: extrae
    su identificador visible; After: devuelve texto estable para diagnósticos."""
    if isinstance(element, dict):
        for key in ("ticket", "id", "element", "name", "title"):
            value = element.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "<elemento ilegible>"
    return str(element).strip()


def _row_has_structured_reactivation(row):
    """Before: fila viva ya parseada y patrones enlazados; During: combina el
    helper canonico con la forma estructurada; After: devuelve un bool."""
    status = row["status"]
    reactivation = row["reactivation"]
    if _validate_reactivation(status, reactivation) is not None:
        return False
    if reactivation.startswith(("condition:", "commit:", "external:")):
        return True
    return _bound_dependency_pattern().fullmatch(reactivation) is not None


def validate_generalized_residue(root, elements):
    """Before: root destino y elementos no hechos declarados por el hilo; During:
    enlaza el prefijo, exige fila viva, dependencia y Reactivation estructurada;
    After: devuelve ``(0, [])`` o ``(2, elementos_bloqueantes)`` sin mutar."""
    root = Path(root).resolve()
    if not isinstance(elements, (list, tuple, set)) or not elements:
        return 2, ["residuo no declarado"]
    bound, error = ensure_bound(root)
    if not bound:
        return 2, [f"ticket_prefix no resoluble: {error}"]
    try:
        dependency_pattern = _bound_dependency_pattern()
    except RuntimeError as exc:
        return 2, [str(exc)]
    rows = _generalized_backlog_rows(root)
    missing = []
    for element in elements:
        name = _residue_element_name(element)
        matches = [row for row in rows if row["ticket"] == name or row["title"] == name]
        if not matches:
            missing.append(name)
            continue
        row = matches[0]
        if (
            not row["dependency"].strip()
            or not dependency_pattern.findall(row["dependency"])
            or not _row_has_structured_reactivation(row)
        ):
            missing.append(name)
    return (2, missing) if missing else (0, [])


def _generalized_preconditions(session):
    """Before: fila de registry; During: comprueba J5, custodia y disparador;
    After: devuelve nombres de precondiciones ausentes, sin mutar."""
    if not isinstance(session, dict):
        return ["sesion ilegible"]
    j5 = (
        session.get("j5_drained")
        or session.get("j5_drenado")
        or session.get("j5_drained_at")
    )
    custody = session.get("worktree_in_custody")
    if custody is None:
        custody = session.get("worktree_custody", session.get("custodia_worktree"))
    trigger = session.get("trigger_written")
    if trigger is None:
        trigger = session.get(
            "seating_trigger_written", session.get("disparador_escrito")
        )
    missing = []
    if not j5:
        missing.append("J5 drenado")
    if custody is not True:
        missing.append("worktree en custodia")
    if not trigger:
        missing.append("disparador escrito")
    return missing


def generalized_seat_decision(root, session, elements, now=None):
    """Before: sesión candidata y residuo declarado; During: aplica P10, las
    precondiciones vigentes y el gate de residuo; After: devuelve una decisión
    auditable, permitiendo ``ASENTADA`` sin ``LISTO`` y sin escribir estado."""
    observations = read_espera_observations(root)
    if not is_sin_trabajo_avanzable(session, observations, now):
        return {"rc": 0, "status": "NO_ASENTADA", "reason": "predicado P10 falso"}
    missing_preconditions = _generalized_preconditions(session)
    if missing_preconditions:
        return {
            "rc": 2,
            "status": "BLOQUEADA",
            "reason": "precondiciones ausentes",
            "missing": missing_preconditions,
        }
    residue_rc, missing = validate_generalized_residue(root, elements)
    if residue_rc != 0:
        return {
            "rc": 2,
            "status": "BLOQUEADA",
            "reason": "residuo incompleto",
            "missing": missing,
        }
    return {"rc": 0, "status": "ASENTADA", "listo_required": False, "missing": []}


def _generalized_registry_sessions():
    """Before: CFG.registry apunta al registry del vuelo; During: valida JSON;
    After: devuelve sesiones o ``None`` sin tocar el fichero."""
    registry = getattr(CFG, "registry", None)
    if registry is None or not Path(registry).is_file():
        return None
    try:
        payload = json.loads(Path(registry).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, TypeError, ValueError, json.JSONDecodeError):
        return None
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    return (
        sessions
        if isinstance(sessions, list)
        and all(isinstance(item, dict) for item in sessions)
        else None
    )


def _generalized_session_is_live(session):
    """Before: registry row; During: usa ``check_cell_conformance.is_activa``
    para estados ACTIVA y acepta EN_CURSO; After: devuelve vivacidad canónica."""
    status = str(session.get("status") or "").strip()
    if status.casefold() in GENERALIZED_SEAT_ACTIVE_STATES:
        return True
    try:
        checker = _load_cell_checker()
        return checker.is_activa(status)
    except (AttributeError, ImportError, OSError, RuntimeError):
        return False


def _generalized_session_ticket(session):
    """Before: fila de registry; During: prioriza ticket y usa code heredado;
    After: devuelve la identidad que puede resolver una fila de backlog."""
    for key in ("ticket", "code"):
        value = session.get(key) if isinstance(session, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def check_dependientes_elegibles(out, st):  # noqa: C901 - cruza tres superficies de solo lectura
    """Before: backlog, archive y registry del vuelo son legibles; During:
    cruza dependencias con bloqueantes EN_CURSO o terminales archivados; After:
    emite AVISOs por ``out`` sin mutar ninguna superficie."""
    del st
    root = _generalized_project_root()
    if root is None:
        out["dependientes_elegibles_ciego"] = "root no resoluble"
        return []
    bound, error = ensure_bound(root)
    if not bound:
        out["dependientes_elegibles_ciego"] = error or "ticket_prefix no enlazado"
        return []
    rows = _generalized_backlog_rows(root)
    sessions = _generalized_registry_sessions()
    if sessions is None:
        out["dependientes_elegibles_ciego"] = "registry no medido"
        return []
    live = {
        _generalized_session_ticket(session): session
        for session in sessions
        if _generalized_session_is_live(session)
        and _generalized_session_ticket(session)
    }
    terminal = {}
    archive = root / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    if archive.is_file():
        try:
            terminal = _terminal_ticket_states(archive)
        except (OSError, UnicodeDecodeError, RuntimeError, ValueError):
            terminal = {}
    dependency_pattern = _bound_dependency_pattern()
    starting, closing = [], []
    for row in rows:
        dependent = row["ticket"]
        dependent_session = next(
            (
                session
                for session in sessions
                if _generalized_session_ticket(session) == dependent
            ),
            None,
        )
        if dependent_session is None or not _generalized_session_is_live(
            dependent_session
        ):
            continue
        for blocker in dict.fromkeys(dependency_pattern.findall(row["dependency"])):
            if blocker in live:
                starting.append({"dependent": dependent, "blocker": blocker})
            elif blocker in terminal:
                closing.append({"dependent": dependent, "blocker": blocker})
    out["dependiente_elegible"] = starting
    out["dependiente_elegible_cierre"] = closing
    found = [
        (
            f"dependiente-elegible-{item['dependent']}-{item['blocker']}",
            "AVISO",
            f"Dependiente elegible: {item['dependent']}<-{item['blocker']}",
        )
        for item in starting
    ]
    found.extend(
        (
            f"dependiente-elegible-{item['dependent']}-{item['blocker']}-cierre",
            "AVISO",
            f"Dependiente elegible por cierre: {item['dependent']}<-{item['blocker']}",
        )
        for item in closing
    )
    return found


def _generalized_declared_residue(session):
    """Before: fila de registry; During: lee el residuo que el propio hilo
    declaro antes de intentar asentarse (mismas claves tolerantes que
    _generalized_preconditions ya usa para sus propios campos); After:
    devuelve la lista de elementos declarados o ``[]`` sin inventar ninguno."""
    if not isinstance(session, dict):
        return []
    for key in ("residuo", "residuo_fichado", "elementos_residuo"):
        value = session.get(key)
        if isinstance(value, (list, tuple, set)):
            return list(value)
    return []


def check_asiento_generalizado(out, st):  # noqa: C901 - cruza registry, espera y backlog en solo lectura
    """Before: registry y backlog son legibles; During: para cada sesion viva
    que cumple P10 (sin trabajo avanzable), aplica el gate de residuo de
    WOT-2026-146v via generalized_seat_decision; After: devuelve hallazgos
    AVISO/URGENTE (la clausula v-02, antes invisible, pasa a observable) sin
    mutar ninguna superficie."""
    del st
    root = _generalized_project_root()
    if root is None:
        out["asiento_generalizado_ciego"] = "root no resoluble"
        return []
    bound, error = ensure_bound(root)
    if not bound:
        out["asiento_generalizado_ciego"] = error or "ticket_prefix no enlazado"
        return []
    sessions = _generalized_registry_sessions()
    if sessions is None:
        out["asiento_generalizado_ciego"] = "registry no medido"
        return []
    observations = read_espera_observations(root)
    found = []
    for session in sessions:
        if not _generalized_session_is_live(session):
            continue
        if not is_sin_trabajo_avanzable(session, observations):
            continue
        ticket = _generalized_session_ticket(session)
        if not ticket:
            continue
        elements = _generalized_declared_residue(session)
        decision = generalized_seat_decision(root, session, elements)
        if (
            decision["status"] == "BLOQUEADA"
            and decision.get("reason") == "residuo incompleto"
        ):
            found.append(
                (
                    f"asiento-generalizado-bloqueado-residuo-{ticket}",
                    "URGENTE",
                    f"Asiento generalizado bloqueado por residuo incompleto: {ticket}",
                )
            )
        elif decision["status"] == "ASENTADA":
            found.append(
                (
                    f"asiento-generalizado-elegible-{ticket}",
                    "AVISO",
                    f"Asiento generalizado elegible sin LISTO: {ticket}",
                )
            )
    return found


def _pause_resume_order(code, tickets):
    """Build the executable registry command for a paused session.

    Before: ``code`` identifies a registry row and ``tickets`` are integrated.
    During: resolve the sibling registry, ledger, and roster paths.
    After: return one pasteable command with only ``--by`` left symbolic.
    """
    registry = CFG.registry.resolve().as_posix()
    ledger = CFG.registry.with_name("registry_changes.jsonl").resolve().as_posix()
    roster = CFG.registry.with_name("flight_roster.json").resolve().as_posix()
    reason = "ya integrados: " + ",".join(tickets)
    return (
        f'"{Path(sys.executable).as_posix()}" '
        f'"{Path(__file__).resolve().with_name("registry_ops.py").as_posix()}" asiento '
        f'--registry "{registry}" --ledger "{ledger}" --roster "{roster}" '
        f'--code "{code}" --status ACTIVA --reason "{reason}" '
        f'--by "<tu codigo>" --apply'
    )


def _pause_aviso(session, integrated, now):
    """Return the first reminder applicable to one PAUSADA row.

    Before: ``session`` has exact status ``PAUSADA`` and ``integrated`` is the
        set of integration receipts visible to the detector.
    During: validate the pause object, then check receipts and the 24-hour age.
    After: return one AVISO tuple or ``None`` without mutating the row.
    """
    code = session["code"]
    pause = session.get("pausa")
    espera = pause.get("espera") if isinstance(pause, dict) else None
    tickets = pause.get("tickets") if isinstance(pause, dict) else None
    desde = pause.get("desde") if isinstance(pause, dict) else None
    started = _im_tr_started(desde)
    if (
        not isinstance(espera, str)
        or not espera.strip()
        or not isinstance(tickets, list)
        or any(not isinstance(ticket, str) or not ticket.strip() for ticket in tickets)
        or started is None
    ):
        return (
            f"im-sin-asentar-pausada-{code}",
            "AVISO",
            f"IM/TR en pausa sin dato de que espera: {code}; renueva la pausa",
        )
    espera_text = " ".join(espera.split())
    if tickets and all(ticket in integrated for ticket in tickets):
        order = _pause_resume_order(code, tickets)
        thread = _im_tr_thread_id(session)
        hilo = f"su hilo {thread}" if thread else "el hilo de esa sesion"
        return (
            f"im-sin-asentar-pausada-{code}",
            "AVISO",
            f"{code} en pausa: ya estan integrados los tickets que esperaba "
            f"({', '.join(tickets)}); decia: {espera_text}. Si no falta nada mas y hay "
            f"hueco dentro de los topes de P10, primero desasienta en T3 {hilo} "
            f"(t3_thread_organize, unsettle) y comprueba que ha quedado sin asentar: "
            f"si no, la retirada automatica puede llevarse su arbol. Solo entonces "
            f"reanudala: {order}; y despues comprueba que la fila dice ACTIVA y "
            f"mandale su mensaje. Si falta algo, renueva la pausa",
        )
    if now - started.timestamp() >= PAUSA_AVISO_H * 60 * 60:
        return (
            f"im-sin-asentar-pausada-{code}",
            "AVISO",
            f"{code} en pausa desde {desde}; espera {espera_text}: "
            "reanudala, cierrala o renueva la pausa",
        )
    return None


def check_im_sin_asentar(out, st):  # noqa: C901 - ramas fail-closed del contrato
    """Detect unsettled IM/TR sessions and remind about PAUSADA rows.

    Before: ``CFG.store`` points to the T3 projection and ``CFG.registry`` points to
        the flight session registry; ``st`` is the heartbeat state.
    During: read all live projection threads, their latest runs, the registry and
        integration receipts without filtering by project or archive status.
    After: return one AVISO per unsettled IM/TR session or valid pause reminder,
        plus cap warnings and reopened-session findings, or one observable
        fail-closed AVISO when the store or registry cannot be measured.
    """
    del st
    out["im_sin_asentar_omitidas"] = []
    out["im_sin_asentar_terminales"] = []
    out["im_sin_asentar_reabiertas"] = []
    out["im_sin_asentar_pausadas"] = []

    def blind(cause):
        """Return the fixed-key finding for an unreadable measurement.

        Before: ``cause`` explains why IM/TR settlement cannot be measured.
        During: store the cause in ``out`` and build the detector finding.
        After: return one AVISO without changing external state.
        """
        out["im_sin_asentar_ciego"] = cause
        return [("im-sin-asentar", "AVISO", f"IM/TR sin asentar: {cause}")]

    if CFG.store is None or not CFG.store.is_file():
        return blind("store no medido")
    if CFG.registry is None or not CFG.registry.is_file():
        return blind("registry no medido")

    checker = _load_cell_checker()
    connection = None
    try:
        connection, _, settled = checker._store_lookup(CFG.store)
        settled_threads = set()
        for row in connection.execute(
            "SELECT thread_id FROM orchestration_v2_projection_threads "
            "WHERE deleted_at IS NOT NULL"
        ):
            if isinstance(row[0], str):
                settled_threads.add(row[0])
        rows = connection.execute(
            "SELECT thread_id, payload_json FROM orchestration_v2_projection_threads "
            "WHERE deleted_at IS NULL"
        ).fetchall()
        latest_runs = {}
        for row in connection.execute(
            "SELECT thread_id, status, ordinal FROM orchestration_v2_projection_runs"
        ):
            thread_id = row[0]
            status = row[1]
            ordinal = row[2]
            if not isinstance(thread_id, str) or not isinstance(status, str):
                raise checker.MeasurementError("run ilegible")
            if isinstance(ordinal, bool) or not isinstance(ordinal, (int, float)):
                raise checker.MeasurementError("ordinal de run ilegible")
            if isinstance(ordinal, float) and not ordinal.is_integer():
                raise checker.MeasurementError("ordinal de run ilegible")
            ordinal = int(ordinal)
            previous = latest_runs.get(thread_id)
            if previous is None or ordinal > previous[0]:
                latest_runs[thread_id] = (ordinal, status.casefold())
        thread_state = {}
        for row in rows:
            thread_id = row[0]
            payload_raw = row[1]
            if not isinstance(thread_id, str):
                raise checker.MeasurementError("thread_id ilegible")
            try:
                payload = json.loads(payload_raw)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise checker.MeasurementError("payload IM/TR ilegible") from exc
            if not isinstance(payload, dict):
                raise checker.MeasurementError("payload IM/TR no es objeto")
            completed = latest_runs.get(thread_id, (None, ""))[1] == "completed"
            try:
                is_settled = settled(thread_id)
            except checker.MeasurementError:
                if completed:
                    raise
                is_settled = False
            if is_settled:
                settled_threads.add(thread_id)
            thread_state[thread_id] = completed and not is_settled
    except (checker.MeasurementError, sqlite3.Error, OSError, TypeError, ValueError):
        return blind("store no medido")
    finally:
        if connection is not None:
            connection.close()

    try:
        registry = json.loads(CFG.registry.read_text(encoding="utf-8"))
        sessions = registry.get("sessions") if isinstance(registry, dict) else None
        if not isinstance(sessions, list) or not all(
            isinstance(session, dict) for session in sessions
        ):
            raise ValueError("registry sin sessions valida")
    except (OSError, TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return blind("registry no medido")

    receipt_roots = _im_tr_receipt_roots()
    integrated = set()
    for root in receipt_roots:
        try:
            paths = root.glob("*.json")
        except OSError:
            continue
        for path in paths:
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
            except (
                OSError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
                RecursionError,
            ):
                continue
            if isinstance(receipt, dict) and isinstance(receipt.get("ticket"), str):
                integrated.add(receipt["ticket"])

    unsettled = []
    reopened = []
    paused_findings = []

    for session in sessions:
        code = session.get("code")
        role = session.get("role")
        status = session.get("status")
        if not (
            role in ("implantacion", "triaje")
            or (isinstance(code, str) and code.startswith(("IM-", "TR-")))
        ):
            continue
        if not isinstance(code, str) or not isinstance(status, str):
            return blind("registry no medido")
        if status == "PAUSADA":
            out["im_sin_asentar_pausadas"].append(
                {"code": code, "threadId": _im_tr_thread_id(session)}
            )
            aviso = _pause_aviso(session, integrated, time.time())
            if aviso is not None:
                paused_findings.append(aviso)
            continue
        status_folded = status.casefold()
        if status_folded in {"cancelada", "parada", "fallida"}:
            out["im_sin_asentar_terminales"].append(
                {
                    "code": code,
                    "status": status_folded,
                    "threadId": _im_tr_thread_id(session),
                }
            )
            continue
        if status.startswith("ASENTADA"):
            seated_thread = _im_tr_thread_id(session)
            if seated_thread is not None and thread_state.get(seated_thread, False):
                reopened.append((code, seated_thread))
            continue
        thread_id = _im_tr_thread_id(session)
        if thread_id is None:
            if status.startswith("ACTIVA"):
                return blind("registry no medido")
            out["im_sin_asentar_omitidas"].append(code)
            continue
        ticket = _im_tr_ticket(session)
        started_at = _im_tr_started(session.get("started"))
        receipt_trigger = bool(
            started_at is not None
            and started_at >= FRONTERA_RECIBO_IM_TR
            and ticket is not None
            and ticket in integrated
            and thread_id not in settled_threads
        )
        run_trigger = thread_state.get(thread_id, False) and not _sesion_viva(thread_id)
        if receipt_trigger or run_trigger:
            unsettled.append(
                {
                    "code": code,
                    "threadId": thread_id,
                    "ticket": ticket,
                }
            )

    out["im_sin_asentar"] = unsettled
    out["im_sin_asentar_reabiertas"] = [code for code, _ in reopened]
    found = paused_findings + [
        (
            f"im-sin-asentar-reabierta-{code}",
            "URGENTE",
            f"IM/TR asentada y reabierta en T3: {code} ({thread_id})",
        )
        for code, thread_id in reopened
    ]
    for item in unsettled:
        session = next(
            session for session in sessions if session.get("code") == item["code"]
        )
        level = (
            "URGENTE"
            if not str(session.get("status", "")).startswith("ACTIVA")
            else "AVISO"
        )
        found.append(
            (
                f"im-sin-asentar-{item['code']}",
                level,
                f"IM/TR sin asentar: {item['code']} ({item['threadId']})",
            )
        )
    total_im = sum(item["code"].startswith("IM-") for item in unsettled)
    total_tr = sum(item["code"].startswith("TR-") for item in unsettled)
    if total_im > IM_TOPE:
        found.append(
            (
                "im-sin-asentar-tope-im",
                "AVISO",
                f"IM sin asentar supera tope {IM_TOPE}: {total_im}",
            )
        )
    if total_tr > TR_TOPE:
        found.append(
            (
                "im-sin-asentar-tope-tr",
                "AVISO",
                f"TR sin asentar supera tope {TR_TOPE}: {total_tr}",
            )
        )
    return found


def _im_tr_run_usage_limit(connection, run_id):
    """Read whether one failed run was cut by the account usage limit.

    Before: ``connection`` is the read-only store with the turn-items table.
    During: read only the ``error`` items of ``run_id``.
    After: return ``(True, reset text or None)`` for a usage-limit failure and
        ``(False, None)`` otherwise; an unreadable payload raises ``ValueError``.
    """
    for (raw,) in connection.execute(
        "SELECT payload_json FROM orchestration_v2_projection_turn_items "
        "WHERE run_id = ? AND type = 'error'",
        (run_id,),
    ):
        payload = json.loads(raw)
        failure = payload.get("failure") if isinstance(payload, dict) else None
        if isinstance(failure, dict) and failure.get("class") == "usage_limit":
            reset = failure.get("resetAt")
            return True, reset if isinstance(reset, str) and reset.strip() else None
    return False, None


def _im_tr_cupo_findings(facts, shouted, now):
    """Build one finding per account and reset time, URGENTE only the first time.

    Before: ``facts`` maps ``(account, reset text or None)`` to session codes and
        ``shouted`` maps the keys already sent as URGENTE to their last time.
    During: a fact without reset time gets a key of its own for this tick.
    After: return the findings; ``shouted`` includes their keys.
    """
    found = []
    for (account, reset), codes in sorted(
        facts.items(), key=lambda item: (item[0][0], item[0][1] or "")
    ):
        mark = reset or f"sin-hora-{int(now)}"
        key = "im-tr-parado-cupo-" + re.sub(r"[^A-Za-z0-9]+", "-", f"{account}-{mark}")
        found.append(
            (
                key,
                "AVISO" if key in shouted else "URGENTE",
                f"IM/TR caidas por cupo agotado en {account}: "
                f"{', '.join(sorted(codes))}; se repone: {reset or 'sin hora'}",
            )
        )
        shouted[key] = now
    return found


def _im_tr_cupo(connection, watched, latest, st, now):
    """Group the runs of ACTIVE IM/TR sessions cut by the usage limit.

    Before: ``watched`` holds the ``(code, thread_id)`` pairs still unsettled,
        ``latest`` the last run of each thread and ``st`` the heartbeat state.
    During: read the failed runs finished since the previous tick (never less
        than ``TICK_GAP_MAX_MIN``) plus a failed last run, skip the ones already
        reported, and group the rest by account and reset time.
    After: return the findings, the threads whose last run is one of those cuts,
        and the state to save; ``st`` is not modified here. A missing table or
        column propagates ``sqlite3.Error``: the caller reports it as blind.
    """
    previous = st.get("im_tr_cupo_tick")
    since = now - TICK_GAP_MAX_MIN * 60
    if isinstance(previous, (int, float)) and not isinstance(previous, bool):
        since = min(since, previous)
    # An entry outlives its session leaving ``watched``: resuming must not repeat it.
    reported = {
        run_id: ts
        for run_id, ts in (st.get("im_tr_cupo_runs") or {}).items()
        if ts >= since
    }
    shouted = {
        key: ts
        for key, ts in (st.get("im_tr_cupo_hechos") or {}).items()
        if now - ts < CUPO_HECHO_DIAS * 86400
    }
    current, cut_last, facts = {}, set(), {}
    for code, thread_id in watched:
        for run_id, account, completed_at, ordinal in connection.execute(
            "SELECT run_id, provider_instance_id, completed_at, ordinal "
            "FROM orchestration_v2_projection_runs "
            "WHERE thread_id = ? AND lower(status) = 'failed'",
            (thread_id,),
        ):
            is_last = int(ordinal) == latest[thread_id][0]
            ended = _im_tr_started(completed_at)
            recent = ended is not None and ended.timestamp() >= since
            if not (recent or is_last):
                continue
            cut, reset = _im_tr_run_usage_limit(connection, run_id)
            if not cut:
                continue
            if is_last:
                cut_last.add(thread_id)
            if not recent and ended is not None:
                continue
            current[run_id] = now
            if run_id not in reported:
                facts.setdefault((str(account), reset), set()).add(code)
    found = _im_tr_cupo_findings(facts, shouted, now)
    state = {
        "im_tr_cupo_runs": {**reported, **current},
        "im_tr_cupo_hechos": shouted,
    }
    return found, cut_last, state


def check_im_tr_parado(out, st):  # noqa: C901
    """Detect active IM/TR threads whose latest turn ended without live work.

    Before: ``CFG.registry`` and ``CFG.store`` identify the flight registry and
        read-only projection store; ``st`` contains per-thread heartbeat state.
    During: validate the registry/store schemas, cross latest runs with pending
        requests and subagent latest runs, then apply contiguous tick thresholds.
        A run cut by the usage limit is reported once per account and reset time,
        also with live children or a pending request.
    After: return one finding per stalled thread and one per usage-limit cut, or
        one observable fail-closed finding when an active IM/TR cannot be measured.
    """

    def blind(cause):
        out["im_tr_parado_ciego"] = cause
        return [("im-tr-parado-ciego", "AVISO", f"IM/TR parado ciego: {cause}")]

    if CFG.registry is None or not CFG.registry.is_file():
        return blind("registry no medido")
    if CFG.store is None or not CFG.store.is_file():
        return blind("store no medido")
    try:
        registry = json.loads(CFG.registry.read_text(encoding="utf-8"))
        sessions = registry.get("sessions") if isinstance(registry, dict) else None
        if not isinstance(sessions, list) or not all(
            isinstance(item, dict) for item in sessions
        ):
            raise ValueError("registry ilegitimo")
        active = []
        for session in sessions:
            code, role, status = (
                session.get("code"),
                session.get("role"),
                session.get("status"),
            )
            if not (
                role in ("implantacion", "triaje")
                or (isinstance(code, str) and code.startswith(("IM-", "TR-")))
            ):
                continue
            if not isinstance(code, str) or not isinstance(status, str):
                raise ValueError("registry ilegitimo")
            if status.startswith("ACTIVA"):
                thread_id = _im_tr_thread_id(session)
                if thread_id is None:
                    raise ValueError("registry thread_id ilegible")
                active.append((code, thread_id))
        if not active:
            return []
    except (
        OSError,
        UnicodeError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return blind("registry no medido")

    settled_threads = set()
    settlement_connection = None
    try:
        checker = _load_cell_checker()
        settlement_connection, _, settled = checker._store_lookup(CFG.store)
        for _code, thread_id in active:
            try:
                if settled(thread_id):
                    settled_threads.add(thread_id)
            except checker.MeasurementError:  # noqa: PERF203
                continue
    except Exception:
        settled_threads = set()
    finally:
        if settlement_connection is not None:
            settlement_connection.close()

    now = time.time()
    connection = None
    try:
        connection = sqlite3.connect(f"file:{CFG.store}?mode=ro", uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {
            "orchestration_v2_projection_threads": {
                "thread_id",
                "deleted_at",
                "payload_json",
            },
            "orchestration_v2_projection_runs": {"thread_id", "status", "ordinal"},
            "orchestration_v2_projection_subagents": {
                "thread_id",
                "child_thread_id",
                "origin",
                "status",
                "completion_delivery_state",
            },
            "orchestration_v2_projection_runtime_requests": {
                "thread_id",
                "status",
                "resolved_at",
            },
        }
        for table, wanted in required.items():
            if table not in tables:
                raise ValueError(f"store-schema-missing-table:{table}")
            actual = {
                row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')
            }
            missing = wanted - actual
            if missing:
                raise ValueError(
                    f"store-schema-missing-column:{table}:{sorted(missing)[0]}"
                )
        latest = {}
        failed_threads = set()
        for row in connection.execute(
            "SELECT thread_id, status, ordinal FROM orchestration_v2_projection_runs"
        ):
            thread_id, status, ordinal = row
            if (
                not isinstance(thread_id, str)
                or not isinstance(status, str)
                or isinstance(ordinal, bool)
                or not isinstance(ordinal, (int, float))
            ):
                raise ValueError("run ilegible")
            if isinstance(ordinal, float) and not ordinal.is_integer():
                raise ValueError("ordinal de run ilegible")
            ordinal = int(ordinal)
            if status.casefold() == "failed":
                failed_threads.add(thread_id)
            if thread_id not in latest or ordinal > latest[thread_id][0]:
                latest[thread_id] = (ordinal, status.casefold())
        pending = {
            row[0]
            for row in connection.execute(
                "SELECT thread_id FROM orchestration_v2_projection_runtime_requests WHERE resolved_at IS NULL AND status = 'pending'"
            )
            if isinstance(row[0], str)
        }
        children = {thread_id: set() for _, thread_id in active}
        child_statuses = {}
        for row in connection.execute(
            "SELECT thread_id, child_thread_id, origin, status "
            "FROM orchestration_v2_projection_subagents "
            "WHERE origin = 'app_owned'"
        ):
            parent, child, origin, status = row
            if not isinstance(parent, str) or not isinstance(child, str):
                raise ValueError("subagent id ilegible")
            if not isinstance(origin, str) or not isinstance(status, str):
                raise ValueError("subagent status ilegible")
            if origin != "app_owned":
                continue
            child_statuses[child] = status.casefold()
            if parent in children:
                children[parent].add(child)
        watched = [
            pair
            for pair in active
            if pair[1] not in settled_threads and pair[1] in failed_threads
        ]
        found, cut_last, cupo_state = _im_tr_cupo(connection, watched, latest, st, now)
    except (
        OSError,
        sqlite3.Error,
        TypeError,
        ValueError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return blind("store no medido")
    finally:
        if connection is not None:
            connection.close()

    st.update(cupo_state)
    st["im_tr_cupo_tick"] = now
    for code, thread_id in active:
        if thread_id in settled_threads:
            st[f"im_tr_parado_ticks_{thread_id}"] = 0
            st.pop(f"im_tr_parado_last_ts_{thread_id}", None)
            continue
        run_status = latest.get(thread_id, (None, ""))[1]
        child_in_flight = any(
            latest.get(child, (None, child_statuses.get(child, "")))[1]
            not in CO_TERMINAL_RUNS
            for child in children[thread_id]
        )
        if (
            run_status not in CO_TERMINAL_RUNS
            or thread_id in pending
            or (child_in_flight and (run_status != "failed" or thread_id in cut_last))
        ):
            st[f"im_tr_parado_ticks_{thread_id}"] = 0
            st.pop(f"im_tr_parado_last_ts_{thread_id}", None)
            continue
        last_key = f"im_tr_parado_last_ts_{thread_id}"
        tick_key = f"im_tr_parado_ticks_{thread_id}"
        previous = st.get(last_key)
        if isinstance(previous, (int, float)) and not isinstance(previous, bool):
            elapsed = now - previous
            ticks = 1 if elapsed > TICK_GAP_MAX_MIN * 60 else st.get(tick_key, 0) + 1
        else:
            ticks = 1
        st[tick_key] = ticks
        st[last_key] = now
        if run_status == "failed" or ticks >= DIAG_TICKS:
            urgent = ticks >= URGENTE_TICKS and thread_id not in cut_last
            level = "URGENTE" if urgent else "AVISO"
            found.append(
                (
                    f"im-tr-parado-{code}",
                    level,
                    f"IM/TR parado: {code} ({thread_id}), ultima run {run_status}",
                )
            )
    return found


def check_obligaciones_citadas(out, st):  # noqa: C901, PERF203
    """Comprueba que las obligaciones diferidas abiertas aparecen citadas.

    Before: ``CFG`` puede aportar la cola del vuelo y el registro JSONL puede
        estar ausente, ser ilegible o contener obligaciones diferidas.
    During: lee el registro y los documentos de decision seleccionados, sin
        modificar estados ni documentos.
    After: devuelve avisos por cada obligacion abierta sin cita exacta y marca
        la ceguera interna cuando la medicion no es posible.
    """
    if CFG is None or getattr(CFG, "cola", None) is None:
        out["obligaciones_ciego"] = True
        return []
    flight_dir = CFG.cola.parent.parent
    try:
        records = list(flight_dir.glob("OBLIGACIONES_DIFERIDAS_*.jsonl"))
    except OSError:
        records = []
    if not records:
        out["obligaciones_ciego"] = True
        return []
    rows = []
    try:
        for path in records:
            rows.extend(od.read_rows(path))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, od.ODReadError):
        out["obligaciones_ciego"] = True
        return [
            (
                "obligaciones-citadas-no-medido",
                "AVISO",
                "Obligaciones diferidas no medibles: registro ilegible",
            )
        ]
    schema_findings = od.validate_rows(rows)
    schema_notices = [
        (
            f"obligaciones-esquema-{item['id']}",
            "AVISO",
            f"Obligacion diferida {item['id']} tiene esquema invalido: {item['msg']}",
        )
        for item in schema_findings
        if item["new"] and item["level"] == "error"
    ]
    paths, blind = _decision_source_paths()
    if blind or not paths:
        out["obligaciones_ciego"] = True
        return schema_notices

    def _read_source(path):
        try:  # noqa: PERF203
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    cited_text = [_read_source(path) for path in paths]
    if any(text is None for text in cited_text):
        out["obligaciones_ciego"] = True
        return [
            (
                "obligaciones-citadas-no-medido",
                "AVISO",
                "Obligaciones diferidas no medibles: documento ilegible",
            )
        ]
    corpus = "\n".join(cited_text)
    found = []
    closed = {"HECHA", "DESCARTADA", "RESUELTA"}
    for row in rows:
        obligation_id = row.get("id")
        if not isinstance(obligation_id, str) or not obligation_id:
            continue
        if str(row.get("estado", "")).upper() in closed:
            continue
        pattern = rf"(?<![A-Za-z0-9]){re.escape(obligation_id)}(?![A-Za-z0-9])"
        if re.search(pattern, corpus) is None:
            found.append(
                (
                    f"obligaciones-citadas-{obligation_id}",
                    "AVISO",
                    f"Obligacion diferida {obligation_id} no esta citada",
                )
            )
    return schema_notices + found


def _detect(out, st, only=None):
    """Ejecuta todos los detectores aislando el fallo de cada uno.

    Before: ``out`` es el acumulador y ``st`` el estado del tick.
    During: invoca quota, cola, git, disco, hook y hueco-puestos; captura
        excepciones y anade ``detector-roto``.
    After: devuelve ``(hallazgos, roto)`` y conserva los resultados de detectores sanos.
    """
    found, broke = [], False
    detectors = {
        "quota": lambda: check_quota(out),
        "cola": lambda: check_cola(out, st),
        "ocio-con-cola": lambda: check_ocio_con_cola(out, st),
        "git": lambda: check_git(out, st),
        "disco": lambda: check_disk(out),
        "carpetas": lambda: check_carpetas(out),
        "opencode-mensaje": lambda: check_opencode_message(out),
        "indexador": lambda: check_indexer(out),
        "hook": lambda: check_hook(out),
        "hueco-puestos": lambda: check_hueco_puestos(out, st),
        "cola-despachable": lambda: check_cola_despachable(out, st),
        "huerfano": lambda: check_huerfano(out, st),
        "busqueda-huerfana": lambda: check_busqueda_huerfana(out, st),
        "presupuesto-nan": lambda: check_nan_budget(out, st),
        "co-sin-asentar": lambda: check_co_sin_asentar(out, st),
        "im-sin-asentar": lambda: check_im_sin_asentar(out, st),
        "im-tr-parado": lambda: check_im_tr_parado(out, st),
        "dependientes-elegibles": lambda: check_dependientes_elegibles(out, st),
        "asiento-generalizado-ciego": lambda: check_asiento_generalizado(out, st),
        "l6": lambda: check_l6(out),
        "p8-sin-tr": lambda: check_p8_sin_tr(out, st),
        "obligaciones-citadas": lambda: check_obligaciones_citadas(out, st),
        "fila-sin-archivar": lambda: check_fila_sin_archivar(out),
        "entrega-sin-integrar": lambda: check_entrega_sin_integrar(out),
    }
    selected = [only] if only else list(DETECTOR_NAMES)
    for name in selected:
        fn = detectors[name]
        try:
            found += fn()
        except Exception as exc:
            broke = True
            found.append(
                (
                    "detector-roto",
                    "AVISO",
                    f"Un detector de paradas fallo: {str(exc)[:80]}",
                )
            )
    return found, broke


def _notify_all(ca, found, a, out, owner="stall"):
    """Publica o establece como baseline los hallazgos del tick.

    Before: ``ca`` ofrece ``event``/``mark_seen``; ``found``, ``a`` y ``out`` contienen resultados y modos.
    During: recorre cada hallazgo, marca baseline o llama a ``ca.event`` e imprime el resultado.
    After: devuelve 0 sin hallazgos, 1 con hallazgos o 2 si algun aviso fallo.
    """
    rc = 0
    for key, level, what in found:
        rc = max(rc, 1)
        if a.baseline:
            ca.mark_seen(key, level, owner, a.dry_run)
            print(f"BASELINE {level} {key}")
            continue
        session_code = out.get("session_codes", {}).get(key) or getattr(
            CFG, "session_code", None
        )
        r = ca.event(
            key,
            level,
            None,
            what,
            False,
            a.dry_run,
            owner=owner,
            session_code=session_code,
            preserve_literal=key in out.get("session_codes", {}),
        )
        if r == 2:
            rc = 2
        suffix = " aviso fallido" if r == 2 else ""
        print(f"{level} {key} rc_aviso={r}{suffix} {what}")
        if level == "URGENTE" and key.startswith("hueco-puestos-"):
            delivery_reason = "toast-fallido" if r == 2 else None
            if delivery_reason is None:
                try:
                    telegram_active = bool(ca.telegram_activation_present())
                except Exception:
                    telegram_active = False
                if not telegram_active:
                    delivery_reason = "canal-telegram-desactivado"
            if delivery_reason is not None:
                print(f"ENTREGA_HUECO_NO_MEDIDA {key} motivo={delivery_reason}")
    return rc


def _reconcile(ca, out, found, a):
    """Reconcilia las claves propias que ya no corresponden al estado observado.

    Before: ``ca`` mantiene el ledger; ``out``, ``found`` y ``a`` describen ceguera, hallazgos y dry-run.
    During: reconcilia solo prefijos no ciegos, borra claves ausentes y resuelve las claves de ``RETIRED_EVENT_KEYS``.
    After: deja el ledger reconciliado para owner ``stall`` y no devuelve ningun valor.
    """
    blind = {
        "cupo-": out.get("ciego_cupo"),
        "cola-": out.get("ciego_cola"),
        "ocio-con-cola": False,
        "git-": out.get("ciego_git"),
        "hook-": out.get("ciego_hook"),
        "huerfano-": out.get("huerfano_ciego"),
        "busqueda-huerfana-": out.get("busqueda_huerfana_ciego"),
        # Un tick NaN en UNKNOWN (o con las fuentes sin configurar) no puede ver la
        # causa de sus claves gasto-*: no las reconcilia mientras este ciego.
        "gasto-": out.get("nan_status") == "UNKNOWN"
        or bool(out.get("nan_sources_unconfigured")),
        "co-sin-asentar": out.get("co_sin_asentar_ciego"),
        "im-sin-asentar": out.get("im_sin_asentar_ciego"),
        "im-tr-parado-": out.get("im_tr_parado_ciego"),
        "hueco-puestos": out.get("hueco_puestos_ciego"),
        "hueco-ocioso-": out.get("hueco_puestos_ciego"),
        "obligaciones-": out.get("obligaciones_ciego"),
        "dependiente-elegible-": out.get("dependientes_elegibles_ciego"),
        "asiento-generalizado-": out.get("asiento_generalizado_ciego"),
        "fila-sin-archivar-": out.get("fila_sin_archivar_ciego"),
        "carpetas-": out.get("carpetas_ciego"),
        "entrega-sin-integrar-": out.get("entrega_sin_integrar_ciego"),
        "opencode-mensaje-": out.get("opencode_mensaje_ciego"),
    }
    if out.get("ocio_con_cola_ciego"):
        blind["ocio-con-cola"] = True
    prefixes = tuple(p for p in OWNED_PREFIXES if not blind.get(p))
    live_keys = {k for k, _, _ in found}
    if not blind.get("huerfano-") and "huerfano_activos" in out:
        live_keys = {key for key in live_keys if not key.startswith("huerfano-")} | set(
            out.get("huerfano_activos") or ()
        )
    cleared = ca.reconcile(prefixes, live_keys, a.dry_run, owner="stall")
    if cleared:
        print("resueltas (borradas, una recaida avisa de nuevo):", cleared)
    for key in RETIRED_EVENT_KEYS:
        if f"event:{key}" in ca.load_state():
            ca.resolve(key, a.dry_run)


def _watchdog_state(ops):
    """Before: ``ops`` es el directorio de operación ya validado.
    During: lee el estado exclusivo de vigilancia, tolerando ausencia o JSON inválido.
    After: devuelve un diccionario nuevo sin tocar ``stall_state.json``.
    """
    path = Path(ops) / WATCHDOG_STATE_NAME
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        value = {}
    return value if isinstance(value, dict) else {}


def _save_watchdog_state(ops, state):
    """Before: ``state`` contiene solo contadores y timestamps de vigilancia.
    During: escribe el estado propio de forma atómica y sin copiar el estado del latido.
    After: ``watchdog_state.json`` contiene una instantánea completa del watchdog.
    """
    path = Path(ops) / WATCHDOG_STATE_NAME
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(state, sort_keys=True), encoding="utf-8", newline="\n"
        )
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _load_t3_delivery():
    """Before: ``t3_delivery.py`` está junto al detector.
    During: carga el módulo por ruta absoluta, también en ejecución fría.
    After: devuelve el módulo de entrega sin importar el cwd.
    """
    import importlib.util

    delivery_path = Path(__file__).with_name("t3_delivery.py")
    spec = importlib.util.spec_from_file_location("flight_t3_delivery", delivery_path)
    if spec is None or spec.loader is None:
        raise ImportError("t3_delivery.py no disponible")
    delivery = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(delivery)
    return delivery


def _drain_digest_tick(ops):
    """Before: ``ops`` es el directorio operativo de este tick.
    During: carga el entregador y drena digestes sin emitir salida.
    After: cualquier fallo queda aislado del resultado del tick.
    """
    try:
        _load_t3_delivery().drain_digest(ops)
    except Exception:
        return None
    return None


def _vigilance_run(a, ca, ops, causes, fatal):
    """Before: ``ca`` está configurado y la rama vigilancia es exclusiva.
    During: persiste contadores, ejecuta detectores, despierta una vez si es accionable
        y renueva ``ts_vigilancia`` únicamente después de ENTREGADO.
    After: devuelve rc 0/2 y solo modifica ``watchdog_state.json`` salvo el buzón de wake.
    """
    state = _watchdog_state(ops)
    state["detector_ticks"] = int(state.get("detector_ticks", 0) or 0) + 1
    if a.dry_run:
        return 0
    _save_watchdog_state(ops, state)
    out = {}
    detector = None if a.test_detector == "todos" else a.test_detector
    found, broke = _detect(out, state, detector)
    poller_stale = _telegram_poller_stale(Path(ops) / "telegram_poller_heartbeat.json")
    if poller_stale:
        found.append(("telegram-poller-parado", "URGENTE", "poller Telegram vencido"))
    actionable = bool(broke or found or causes or fatal)
    state["last_found"] = [key for key, _level, _what in found]
    state["last_broke"] = bool(broke)
    state["last_causes"] = list(causes)
    state["last_fatal"] = bool(fatal)
    if actionable:
        fingerprint_parts = [(key, level) for key, level, _what in found]
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    fingerprint_parts,
                    sorted(causes),
                    bool(fatal),
                    state.get("episode", 0),
                ],
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        ).hexdigest()[:24]
        if state.get("active_fingerprint") != fingerprint:
            delivery = _load_t3_delivery()
            result = delivery.wake(
                fingerprint,
                "detectors",
                json.dumps(
                    {"found": found, "causes": causes, "fatal": bool(fatal)},
                    ensure_ascii=False,
                ),
                ops_dir=ops,
            )
            if result.get("status") != "ENTREGADO":
                _save_watchdog_state(ops, state)
                return 2
            state["active_fingerprint"] = fingerprint
    else:
        state.pop("active_fingerprint", None)
        state["episode"] = int(state.get("episode", 0) or 0) + 1
    _reconcile(ca, out, found, a)
    state["ts_vigilancia"] = time.time()
    _save_watchdog_state(ops, state)
    return 2 if fatal else 0


def _check_telegram_channel(ca, a):
    """Mide el estado del canal activado y avisa solo en estados no limpios.

    Before: ``ca`` es el módulo de avisos configurado y ``a`` contiene el modo del tick.
    During: comprueba primero el marcador; si existe, imprime el estado y usa ``event`` para
        NO_MEDIDO o ROTO sin añadir un detector a ``DETECTOR_NAMES``.
    After: devuelve 0 si no hay aviso fallido, 2 si el toast del estado falla, y no produce
        ninguna salida ni lectura externa cuando falta el marcador.
    """
    if not ca.telegram_activation_present():
        return 0
    status = ca.telegram_channel_status()
    print(f"telegram_canal_estado: {status}")
    if status not in ("NO_MEDIDO", "ROTO"):
        return 0
    key = "telegram-canal-roto" if status == "ROTO" else "telegram-canal-no-medido"
    message = f"Canal Telegram en estado {status}; requiere revisión"
    rc_canal = ca.event(
        key,
        "URGENTE",
        None,
        message,
        False,
        a.dry_run,
        owner="stall",
    )
    return 2 if rc_canal == 2 else 0


_DECISION_PREFIX = "DECISION_USUARIO_PENDIENTE:"
_PARADA_PREFIX = "PARADA_PIPELINE:"
_PARADA_CLASES = frozenset({"ronda_agotada", "bloqueo_espera_decision"})
_DECISION_Q_RE = re.compile(r"(?<![A-Za-z0-9])#q(?P<id>[0-9a-fA-F]{32})(?![0-9a-fA-F])")
_DECISION_UUID_RE = re.compile(
    r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9A-Za-z])"
)


def _parse_decision_line(line):
    """Parse one decision marker only when it starts the physical line.

    Before: ``line`` is one decoded line from an operation or handoff document.
    During: remove one optional ``- `` prefix and split the three D4 fields.
    After: return a normalized record, or ``None`` for ordinary prose.
    """
    candidate = line.rstrip("\r\n")
    if candidate.startswith("- "):
        candidate = candidate[2:]
    if not candidate.startswith(_DECISION_PREFIX):
        return None
    payload = candidate[len(_DECISION_PREFIX) :]
    fields = payload.split(" | ", 2)
    key = fields[0].strip() if fields else "MALFORMADA"
    malformed = len(fields) < 3
    if len(fields) >= 3:
        key = fields[0].strip()
        kind = fields[1].strip()
        rest_field = fields[2].lstrip()
        malformed = (
            not key
            or any(char.isspace() for char in key)
            or not kind
            or any(char.isspace() for char in kind)
            or not rest_field.startswith("consulta=")
        )
        rest = (
            rest_field[len("consulta=") :] if rest_field.startswith("consulta=") else ""
        )
    else:
        rest = ""
    if malformed:
        key = key if key and not any(char.isspace() for char in key) else "MALFORMADA"
    return {
        "key": key or "MALFORMADA",
        "rest": rest,
        "malformed": malformed,
        "closed": bool(re.search(r"\b(?:RESUELTA|SUPERADA)\b", rest)),
    }


def _parse_parada_pipeline_line(line):
    """Parse one PARADA_PIPELINE marker only when it starts the physical line.

    Before: ``line`` is one decoded line from an operation or handoff document.
    During: remove one optional ``- `` prefix and split the three fields
        (clave, clase, detalle=...) with the same separator as
        ``_parse_decision_line`` (" | "); ``clase`` must be one of
        ``_PARADA_CLASES`` or the line is malformed.
    After: return a normalized record, or ``None`` for ordinary prose.
    """
    candidate = line.rstrip("\r\n")
    if candidate.startswith("- "):
        candidate = candidate[2:]
    if not candidate.startswith(_PARADA_PREFIX):
        return None
    payload = candidate[len(_PARADA_PREFIX) :]
    fields = payload.split(" | ", 2)
    key = fields[0].strip() if fields else "MALFORMADA"
    malformed = len(fields) < 3
    clase = ""
    if len(fields) >= 3:
        key = fields[0].strip()
        clase = fields[1].strip()
        rest_field = fields[2].lstrip()
        malformed = (
            not key
            or any(char.isspace() for char in key)
            or clase not in _PARADA_CLASES
            or not rest_field.startswith("detalle=")
        )
        rest = (
            rest_field[len("detalle=") :] if rest_field.startswith("detalle=") else ""
        )
    else:
        rest = ""
    if malformed:
        key = key if key and not any(char.isspace() for char in key) else "MALFORMADA"
    return {
        "key": key or "MALFORMADA",
        "clase": clase,
        "rest": rest,
        "malformed": malformed,
        "closed": bool(re.search(r"\b(?:RESUELTA|SUPERADA)\b", rest)),
    }


def _handoff_sort_key(path):
    """Order handoffs by their date suffix and then by filename.

    Before: ``path`` is a candidate handoff selected for one roster code.
    During: extract the last eight-digit date embedded in its stem.
    After: return a deterministic key suitable for ``max``.
    """
    dates = re.findall(r"\d{8}", path.stem)
    return (dates[-1] if dates else "", path.name)


def _latest_vigente_handoff(flight_dir, code):
    """Select only the latest VIGENTE handoff for one resolved session code.

    Before: ``flight_dir`` is the already resolved flight directory and ``code``
        comes from the roster or its predecessor registry row.
    During: inspect only ``HANDOFF_<code>_a_*.md`` and accept a first
        line beginning with ``ESTADO: VIGENTE``.
    After: return the selected path, or ``None`` when no matching document exists.
    """
    design_dir = flight_dir / "diseno"
    candidates = []
    try:
        paths = design_dir.glob(f"HANDOFF_{code}_a_*.md")
        for path in paths:
            if not path.is_file():
                continue
            try:
                first_line = path.read_text(encoding="utf-8").splitlines()[0]
            except (OSError, IndexError):
                continue
            if first_line.startswith("ESTADO: VIGENTE"):
                candidates.append(path)
    except OSError:
        return None
    return max(candidates, key=_handoff_sort_key) if candidates else None


def _decision_source_paths():  # noqa: C901
    """Resolve B1's operation and roster-selected handoff documents.

    Before: ``CFG.cola`` and ``CFG.registry`` are the paths produced by
        ``_resolve_paths`` for the current tick.
    During: resolve the active coordinator, its predecessor, and only the three
        permitted document families; retain ceguera causes instead of changing rc.
    After: return ``(paths, blind_causes)`` with no writes to the flight tree.
    """
    blind = []
    if CFG is None or CFG.cola is None:
        return [], ["flight-dir no resuelto"]
    flight_dir = CFG.cola.parent.parent
    roster_path = flight_dir / FLIGHT_ROSTER_NAME
    roster = _load_json_dict(roster_path)
    if not roster:
        return [], ["roster ilegible"]
    active_roles = roster.get("active_roles")
    try:
        active_entry = orchestrator_entry(active_roles)
    except (RosterRoleKeyError, TypeError) as exc:
        return [], [str(exc)]
    if not isinstance(active_entry, dict):
        return [], ["sin coordinadora"]
    active_code = active_entry.get("session_code") or active_entry.get("code")
    if not isinstance(active_code, str) or not active_code:
        return [], ["codigo de coordinadora ausente"]
    paths = []
    operation = flight_dir / f"OPERACION_EN_CURSO_{active_code}.md"
    if operation.is_file():
        paths.append(operation)

    registry = _load_json_dict(CFG.registry)
    sessions = registry.get("sessions") if isinstance(registry, dict) else None
    if not isinstance(sessions, list):
        blind.append("registry ilegible")
    else:
        predecessor_thread = active_entry.get(
            "predecessor_threadId"
        ) or active_entry.get("predecessor_thread_id")
        predecessor = next(
            (
                row
                for row in sessions
                if isinstance(row, dict)
                and (row.get("threadId") or row.get("thread_id")) == predecessor_thread
            ),
            None,
        )
        predecessor_code = (
            predecessor.get("session_code") or predecessor.get("code")
            if isinstance(predecessor, dict)
            else None
        )
        if not isinstance(predecessor_code, str) or not predecessor_code:
            blind.append("predecesor no resoluble")
        else:
            predecessor_handoff = _latest_vigente_handoff(flight_dir, predecessor_code)
            if predecessor_handoff is not None:
                paths.append(predecessor_handoff)
    own_handoff = _latest_vigente_handoff(flight_dir, active_code)
    if own_handoff is not None:
        paths.append(own_handoff)
    return paths, blind


def _decision_documents(paths):
    """Read selected B1 documents and retain one effective line per key per file.

    Before: ``paths`` contains only files selected by ``_decision_source_paths``.
    During: parse every line and let the last occurrence of a key win in each file.
    After: return document snapshots plus read failures as ceguera causes.
    """
    documents = []
    blind = []
    for path in paths:
        try:
            snapshot = {}
            for line in path.read_text(encoding="utf-8").splitlines():
                parsed = _parse_decision_line(line)
                if parsed is not None:
                    snapshot[parsed["key"]] = parsed
            documents.append(snapshot)
        except (OSError, UnicodeError) as exc:  # noqa: PERF203
            blind.append(f"fuente ilegible {path.name}: {type(exc).__name__}")
    return documents, blind


def _parada_pipeline_documents(paths):
    """Read selected PARADA_PIPELINE markers from the same documents as B1.

    Before: ``paths`` contains only files selected by
        ``_decision_source_paths``.
    During: parse every line with ``_parse_parada_pipeline_line``; let the last
        occurrence of a key win in each file.
    After: return document snapshots plus read failures as ceguera causes.
    """
    documents = []
    blind = []
    for path in paths:
        try:
            snapshot = {}
            for line in path.read_text(encoding="utf-8").splitlines():
                parsed = _parse_parada_pipeline_line(line)
                if parsed is not None:
                    snapshot[parsed["key"]] = parsed
            documents.append(snapshot)
        except (OSError, UnicodeError) as exc:  # noqa: PERF203
            blind.append(f"fuente ilegible {path.name}: {type(exc).__name__}")
    return documents, blind


def _decision_level(marker, channel_status):
    """Choose the B1 severity from Telegram marker presence.

    The channel status remains a compatibility argument for existing callers,
    but does not lower an activated Telegram alert to a desktop-only notice.
    """
    return "URGENTE" if marker else "AVISO"


def _decision_cause(ca, parsed, questions, marker, channel_status):  # noqa: C901
    """Classify one effective open decision according to D5 and D6."""
    if parsed["malformed"]:
        return "MALFORMADA"
    rest = parsed["rest"]
    key = parsed["key"]
    q_match = _DECISION_Q_RE.search(rest)
    has_q_marker = "#q" in rest
    t3_match = _DECISION_UUID_RE.search(rest) or re.search(
        r"(?<!\S)message:[^\s]+", rest
    )
    t3_only = bool(
        re.search(rf"(?<!\S)aviso=decision-t3-{re.escape(key)}(?:\s|$)", rest)
    )
    if re.search(r"(?<!\w)SIN_ENVIAR(?!\w)", rest):
        return "SIN_ENVIAR"
    if has_q_marker and q_match is None:
        return "q-no-correlable"
    if q_match is not None:
        question_id = q_match.group("id")
        question = questions.get(question_id)
        if not isinstance(question, dict):
            return "q-inexistente"
        question_key = question.get("clave")
        if question_key is not None and question_key != key:
            return "q-de-otra-clave"
        state = str(question.get("estado", "")).lower()
        if state == "expired":
            return "q-caducada"
        if state == "pending":
            expires = question.get("expires_epoch")
            try:
                if expires is not None and float(expires) <= float(ca.time.time()):
                    return "q-caducada"
            except (TypeError, ValueError, OverflowError):
                pass
        if state in {"answered", "respondida", "cancelled"}:
            return None
        return None
    if t3_only:
        if not marker:
            return None
        if f"event:decision-t3-{key}" not in ca.load_state():
            return "aviso-t3-no-emitido"
    if t3_match or t3_only:
        if marker and t3_match and not t3_only:
            return "sin-telegram"
        return None
    return "sin-consulta"


def _check_decisiones_usuario(ca, a):  # noqa: C901
    """Check pending user decisions through the coordinator's selected documents.

    Before: ``ca`` is the configured comms_alert module and ``a`` contains dry-run.
    During: read-only B1 parsing emits one aggregate event and suppresses resolve's
        informational stdout; source blindness is reported only on stderr.
    After: return 2 only when the aggregate event or its resolution fails; blindness
        never changes the tick rc.
    """
    paths, blind = _decision_source_paths()
    documents, read_blind = _decision_documents(paths)
    blind.extend(read_blind)
    for cause in blind:
        print(f"b1-ciega: {cause}", file=sys.stderr)

    closed = set()
    effective = {}
    for document in documents:
        for key, parsed in document.items():
            if parsed["closed"]:
                closed.add(key)
            else:
                effective[key] = parsed
    for key in closed:
        effective.pop(key, None)

    marker = ca.telegram_activation_present()
    channel_status = ca.telegram_channel_status() if marker else None
    questions = ca._question_state()
    findings = []
    for key, parsed in effective.items():
        cause = _decision_cause(ca, parsed, questions, marker, channel_status)
        if cause is not None:
            findings.append((key, cause))
    if findings:
        entries = [f"{key}={cause}" for key, cause in findings]
        summary = f"decisiones_usuario: {len(findings)} hallazgo(s): " + ", ".join(
            entries
        )
        print(summary)
        level = _decision_level(marker, channel_status)
        event_text = summary
        if (
            marker
            and channel_status != "ACTIVO"
            and any(cause == "sin-telegram" for _, cause in findings)
        ):
            event_text = "La decision no ha salido por Telegram; " + summary
        event_rc = ca.event(
            "decision-usuario-pendiente",
            level,
            None,
            event_text[: getattr(ca, "TEXT_LIMIT", 160)],
            False,
            a.dry_run,
            owner="stall",
            session_code=getattr(CFG, "session_code", None),
        )
        return 2 if event_rc == 2 else 0

    if not blind and "event:decision-usuario-pendiente" in ca.load_state():
        with contextlib.redirect_stdout(io.StringIO()):
            resolve_rc = ca.resolve("decision-usuario-pendiente", a.dry_run)
        if resolve_rc == 2:
            return 2
    return 0


def _check_parada_pipeline(ca, a):  # noqa: C901
    """Check PARADA_PIPELINE markers through the coordinator's selected documents.

    Before: ``ca`` is the configured comms_alert module and ``a`` contains
        dry-run.
    During: reuse ``_decision_source_paths``; parse PARADA_PIPELINE markers
        from the same documents. Each valid (non-malformed, non-closed) marker
        escalates on its own via ``ca.event`` with level from
        ``_decision_level(marker, channel_status)`` -- URGENTE whenever
        Telegram is activated, regardless of channel health (mirrors Tanda 1's
        fix). A malformed marker never reaches ``_decision_level``: it is
        reported as its own AVISO finding ("parada-pipeline-malformada")
        instead. Reconciliation mirrors ``_check_decisiones_usuario`` (resolve
        only while not blind) but per-key, because several PARADA_PIPELINE
        markers can coexist.
    After: return 2 only when any ``event``/``resolve`` call fails; blindness
        never changes the tick rc.
    """
    paths, blind = _decision_source_paths()
    documents, read_blind = _parada_pipeline_documents(paths)
    blind.extend(read_blind)
    for cause in blind:
        print(f"b1-ciega-parada: {cause}", file=sys.stderr)

    closed = set()
    effective = {}
    malformed = []
    for document in documents:
        for key, parsed in document.items():
            if parsed["malformed"]:
                malformed.append((key, parsed))
                continue
            if parsed["closed"]:
                closed.add(key)
            else:
                effective[key] = parsed
    for key in closed:
        effective.pop(key, None)

    marker = ca.telegram_activation_present()
    channel_status = ca.telegram_channel_status() if marker else None
    level = _decision_level(marker, channel_status)
    rc = 0

    for key, parsed in effective.items():
        event_rc = ca.event(
            f"parada-pipeline-{key}",
            level,
            None,
            parsed["rest"][: getattr(ca, "TEXT_LIMIT", 160)],
            False,
            a.dry_run,
            owner="stall",
            session_code=getattr(CFG, "session_code", None),
        )
        if event_rc == 2:
            rc = 2

    for key, _parsed in malformed:
        event_rc = ca.event(
            "parada-pipeline-malformada",
            "AVISO",
            None,
            f"linea PARADA_PIPELINE malformada para clave {key}"[
                : getattr(ca, "TEXT_LIMIT", 160)
            ],
            False,
            a.dry_run,
            owner="stall",
            session_code=getattr(CFG, "session_code", None),
        )
        if event_rc == 2:
            rc = 2

    if not blind:
        live = {f"parada-pipeline-{key}" for key in effective}
        for state_key in list(ca.load_state()):
            if not state_key.startswith("event:parada-pipeline-"):
                continue
            tracked = state_key[len("event:") :]
            if tracked == "parada-pipeline-malformada":
                continue
            if tracked not in live:
                resolve_rc = ca.resolve(tracked, a.dry_run)
                if resolve_rc == 2:
                    rc = 2
    return rc


def _telegram_poller_stale(path, now=None):
    """Before: path apunta al heartbeat opcional del poller.
    During: aplica exactamente el umbral de tres ciclos y el intervalo configurado.
    After: devuelve None si nunca se desplegó, o un booleano de vencimiento.
    """
    if not path.is_file():
        return None
    try:
        heartbeat = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        heartbeat = {}
    if not isinstance(heartbeat, dict):
        heartbeat = {}
    try:
        age_cycles = heartbeat.get("age_cycles", heartbeat.get("cycles_since"))
        if age_cycles is None:
            interval = float(os.environ.get("TELEGRAM_POLLER_INTERVAL_S", "60"))
            stamp = float(heartbeat.get("updated_at", heartbeat.get("ts", 0)))
            age_cycles = ((time.time() if now is None else now) - stamp) / max(
                interval, 1.0
            )
        return float(age_cycles) > 3
    except (TypeError, ValueError, OverflowError):
        return True


def _check_telegram_poller_liveness(ca, a):
    """Comprueba el heartbeat del poller sin convertirlo en detector seleccionable.

    Before: ``ca`` está configurado, el canal puede estar activado y ``a`` contiene el modo del
        tick; el heartbeat del poller vive en el ops-dir.
    During: imprime ``NO_DESPLEGADO`` cuando nunca hubo heartbeat y mide antigüedad por ciclos o
        por el intervalo configurado; solo un heartbeat vencido en canal ACTIVO genera toast.
    After: devuelve 0 en silencio/medición o 2 si falla el toast; nunca entra en ``_detect``.
    """
    if not ca.telegram_activation_present():
        return 0
    if ca.telegram_channel_status() != "ACTIVO":
        return 0
    path = ca.STATE.parent / "telegram_poller_heartbeat.json"
    stale = _telegram_poller_stale(path)
    if stale is None:
        print("poller: NO_DESPLEGADO")
        return 0
    if not stale:
        return 0
    rc = ca.event(
        "telegram-poller-parado",
        "URGENTE",
        None,
        "El poller Telegram supera tres ciclos sin heartbeat",
        False,
        a.dry_run,
        owner="stall",
    )
    print("URGENTE telegram-poller-parado rc_aviso=" + str(rc))
    return 2 if rc == 2 else 1


def _check_tick_fuera_de_guion(ca, a, ops):
    """Detecta un tick de stall ejecutado fuera del tick_latido canonico.

    Before: ``ca`` esta configurado, ``a`` contiene el modo actual y ``ops`` es
        el directorio de operaciones validado.
    During: exige ``LATIDO_TICK_ID`` solo cuando existe el ledger de ticks;
        registra una recaida como evento nuevo y resuelve avisos al volver al
        camino canonico.
    After: devuelve 0 en el camino canonico o sin ledger, 1 por aviso y 2 si
        falla la publicacion del aviso.
    """
    path = Path(ops) / "latido_ticks.jsonl"
    if not path.exists():
        return 0
    tick_id = os.environ.get("LATIDO_TICK_ID", "").strip()
    key = "tick-fuera-de-guion"
    if tick_id:
        if f"event:{key}" in ca.load_state():
            ca.resolve(key, a.dry_run)
        return 0
    text = "Ejecuta el tick con tick_latido.py; no invoques flight_stall_check.py directamente"
    rc = ca.event(key, "URGENTE", None, text, False, a.dry_run, owner="stall")
    print(f"URGENTE {key} rc_aviso={rc} {text}")
    return 2 if rc == 2 else 1


def run(a):  # noqa: C901 - detector legacy mas el modo heartbeat aislado
    """Un tick: carga el aviso, resuelve la configuracion, detecta, avisa y guarda el reloj.

    Before: argumentos ``a`` (dry_run, baseline, ops_dir, ...).
    During: con ``--heartbeat-check`` retorna antes de cargar ``_state`` o ejecutar
        ``_detect``; esa rama lee ``ts_latido`` (o el ``ts`` de transicion), avisa y
        solo escribe ``ts_tarea`` fuera de ``--dry-run``.
    After: rc 0/1/2/3; ``--heartbeat-check`` no escribe ``ts_latido``; en la rama
        normal, ``--dry-run`` no escribe estado, ``ts_latido`` se escribe en cada
        ejecucion no-dry, tambien con ``--baseline``, y el tick real anota el disco.
        El modo normal y ``--baseline`` comprueban ademas que el tick provenga de
        ``tick_latido.py`` cuando ya existe su ledger.
    """
    global CFG
    try:
        ca = _load_alert()
    except Exception as exc:
        print(f"STALL_CHECK_BROKEN: no se pudo cargar comms_alert.py: {str(exc)[:120]}")
        return 2
    try:
        ops = ca.configure(a.ops_dir)
    except ca.OpsDirError as exc:
        print(f"STALL_CHECK_BROKEN: ops-dir: {str(exc)[:160]}")
        return 2
    CFG, causes, fatal = _resolve_paths(a, ops)
    CFG.sin_asiento = bool(
        a.dry_run
        or a.baseline
        or a.heartbeat_check
        or getattr(a, "vigilance_check", False)
    )
    if getattr(a, "vigilance_check", False):
        try:
            return _vigilance_run(a, ca, ops, causes, fatal)
        except Exception as exc:
            print(f"STALL_CHECK_BROKEN: vigilance: {type(exc).__name__}")
            return 2
    if fatal:
        print(f"STALL_CHECK_BROKEN: {fatal}")
        return 2
    if a.heartbeat_check:
        if causes:
            print("STALL_CHECK_BROKEN: " + "; ".join(causes[:3]))
            return 2
        return _heartbeat_check(a, ca)
    canal_rc = _check_telegram_channel(ca, a)
    decisiones_rc = _check_decisiones_usuario(ca, a)
    parada_rc = _check_parada_pipeline(ca, a)
    poller_rc = _check_telegram_poller_liveness(ca, a)
    st, out = _state(), {}
    detector = None if a.test_detector == "todos" else a.test_detector
    found, broke = _detect(out, st, detector)
    if not a.test_detector and CFG.registry is None:
        found = [item for item in found if item[0] != "detector-ciego-huerfano"]
        out.pop("huerfano_ciego", None)
    if out.get("huerfano_ciego"):
        print(
            f"detector-ciego-huerfano: {out['huerfano_ciego']}",
            file=sys.stderr,
        )
    if a.test_detector:
        if out.get("huerfano_ciego"):
            print("STALL_CHECK_BROKEN: detector huerfano ciego")
            return 2
        if broke:
            print("STALL_CHECK_BROKEN: detector de prueba fallo")
            return 2
        if a.test_detector == "presupuesto-nan" and not a.dry_run:
            _save_state(st)
        print("resumen:", json.dumps(out, ensure_ascii=False))
        print("test-detector:", a.test_detector, "hallazgos=", len(found))
        return 0 if a.test_detector == "todos" else 1 if found else 0
    tick_fuera_rc = _check_tick_fuera_de_guion(ca, a, ops) if not a.dry_run else 0
    if causes:
        found.insert(
            0,
            (
                "detector-sin-config",
                "AVISO",
                "Detector sin configurar: " + "; ".join(c[:80] for c in causes),
            ),
        )
    active_events = {key for key in ca.load_state() if str(key).startswith("event:")}
    if not found and not active_events and not ca.clear_group(a.dry_run):
        print("STALL_CHECK_WARNING: no se pudo limpiar nuestro Group de avisos")
    rc = _notify_all(ca, found, a, out)
    rc = max(rc, canal_rc, decisiones_rc, parada_rc, poller_rc, tick_fuera_rc)
    if out.get("huerfano_ciego"):
        rc = 2
    asiento_rc = _asiento_tick()
    if not a.dry_run and not a.baseline and not broke:
        _reconcile(ca, out, found, a)
    if not a.dry_run:
        st["ts_latido"] = time.time()
        st.pop("ts", None)
        st.pop("cola_vistas", None)
        _save_state(st)
        if not a.baseline and not a.test_detector:
            with contextlib.suppress(Exception):
                _drain_digest_tick(ops)
            _record_disk_free(ca, ops)
    print("resumen:", json.dumps(out, ensure_ascii=False), f"hallazgos={len(found)}")
    if broke:
        print(
            "STALL_CHECK_BROKEN: un detector fallo (ver detector-roto); el resto de la comprobacion es parcial"
        )
        rc = 2
    if asiento_rc == 2:
        rc = 2
    elif asiento_rc == 3 and rc != 2:
        rc = 3
    return rc


def _asiento_tick():  # noqa: C901
    """Ejecuta el tick de sesiones despues de los avisos.

    Before: ``CFG`` ya fue resuelto y el tick normal termino de notificar.
    During: mide sesiones, imprime pasos operativos con ``<codigo>`` y nunca entra en alertas.
    After: devuelve 0, 3 por pendiente/ceguera o 2 por fallo de integracion.
    """
    if getattr(CFG, "sin_asiento", False):
        return 0
    if (
        CFG.store is None
        or CFG.registry is None
        or not CFG.store.is_file()
        or not CFG.registry.is_file()
    ):
        return 0
    try:
        asiento = _load_asiento()
        results, module_rc = asiento.revisa(
            CFG.registry.parent,
            CFG.store,
            CFG.motor,
            _im_tr_receipt_roots(),
            ahora=time.time(),
        )
        visibles = [result for result in results if result.estado != "VIVA"]
        for result in visibles:
            print(asiento.linea(result))
        if module_rc != 0 and visibles:
            roots = []
            for root in _im_tr_receipt_roots():
                if root.exists() and root not in roots:
                    roots.append(root)
            motor = str(CFG.motor) if CFG.motor is not None else "<motor>"
            common = [
                sys.executable,
                str(Path(asiento.__file__).resolve()),
                "--flight-dir",
                str(CFG.registry.parent),
                "--store",
                str(CFG.store),
                "--motor-root",
                motor,
            ]
            for root in roots:
                common.extend(("--receipts-dir", str(root)))

            def order(flag):
                """Construye una orden que deja el codigo para quien la ejecuta."""
                command = [*common, flag, "<codigo>"]
                return " ".join(f'"{part}"' for part in command)

            if any("guardar copia" in item.motivo for item in visibles):
                print(
                    f"ASIENTO 1/3 {order('--custodia')}; <codigo> = cada una que diga guardar copia"
                )
            print(
                f"ASIENTO 1/3 {order('--code')}; <codigo> = cada ASENTAR; rc 0 = se puede"
            )
            print("ASIENTO 2/3 asentar ese hilo en T3 (t3_thread_organize)")
            print("ASIENTO 3/3 repetir el tick hasta que no salga rc 3")
        return 0 if module_rc == 0 else 3
    except Exception as exc:
        print(f"STALL_CHECK_BROKEN: asiento_sesiones: {type(exc).__name__}")
        return 2


def run_p8_gaps(a):
    """Run the single read-only command that reports P8 IM/TR gaps.

    Before: ``a`` contains the flight path, optional ENCARGOS_TR path, and
        configured T3 threshold; no operational directory is required.
    During: resolve external paths, reject absent/invalid N, and print one JSON
        measurement plus at most one one-tick P8 warning.
    After: return 0 for measured silence/NO_MEDIDO, 1 for the P8 AVISO, or 2
        for invalid configuration; never calls the alert ledger or launches work.
    """
    global CFG
    CFG, causes, fatal = _resolve_paths(a, None)
    if fatal:
        print(f"P8_GAPS_BROKEN: {fatal}")
        return 2
    if causes:
        print(f"P8_GAPS_NO_MEDIDO: {'; '.join(causes[:3])}")
        return 0
    if CFG.t3_n is None:
        print(f"P8_GAPS_BROKEN: {T3_NEW_ROWS_ENV} ausente")
        return 2
    report, found = _p8_gap_report()
    print("p8-gaps:", json.dumps(report, ensure_ascii=False, sort_keys=True))
    for key, level, message in found:
        print(level, key, message)
    return 1 if found else 0


def main(argv=None):
    """CLI del detector de paradas.

    Before: argumentos de linea de comandos (o ``argv``).
    During: ``--self-check`` comprueba los ficheros; si no, corre un tick.
    After: rc 0/1/2/3; una excepcion no prevista sale como rc 2 con ``STALL_CHECK_BROKEN``.
    """
    ap = argparse.ArgumentParser(
        description="Detectores de parada de vuelo (solo lectura) con aviso de escritorio"
    )
    ap.add_argument("--dry-run", action="store_true", help="no avisa ni guarda estado")
    ap.add_argument(
        "--baseline",
        action="store_true",
        help="da por ya avisado lo que hay ahora (sin notificar): primer arranque",
    )
    ap.add_argument(
        "--self-check",
        action="store_true",
        help="comprueba que existen y compilan los tres scripts",
    )
    ap.add_argument(
        "--heartbeat-check",
        action="store_true",
        help="sondea ts_latido y escribe solo ts_tarea",
    )
    ap.add_argument(
        "--vigilance-check",
        action="store_true",
        help="ejecuta la vigilancia sin tocar el estado del latido",
    )
    ap.add_argument(
        "--ops-dir", help=f"directorio de operacion; por defecto ${OPS_DIR_ENV}"
    )
    ap.add_argument(
        "--flight-dir",
        help=f"directorio del vuelo (cola); por defecto ${FLIGHT_DIR_ENV}",
    )
    ap.add_argument(
        "--motor-wt", help="worktree del motor vigilado; por defecto el de este script"
    )
    ap.add_argument(
        "--quota-file",
        help="ultima salida de quota_tick.py; por defecto <ops-dir>/quota_last.txt",
    )
    ap.add_argument(
        "--test-detector",
        nargs="?",
        const="todos",
        help="ejecuta un detector aislado, o todos si no se da nombre",
    )
    ap.add_argument(
        "--archive-index",
        default=None,
        help="indice JSONL del archivo para el detector L-6 (opcional)",
    )
    ap.add_argument(
        "--p8-gaps",
        action="store_true",
        help="informa los huecos IM/TR, cola ENCARGOS_TR y accion P8 en un tick",
    )
    ap.add_argument(
        "--encargos-tr-file",
        help=f"fichero ENCARGOS_TR; por defecto <flight-dir>/{ENCARGOS_TR_NAME}",
    )
    ap.add_argument(
        "--t3-new-rows",
        help=f"N de T3; por defecto ${T3_NEW_ROWS_ENV} (entero no negativo)",
    )
    a = ap.parse_args(argv)
    if a.test_detector and a.test_detector not in (
        "todos",
        *DETECTOR_NAMES,
        P8_DETECTOR_NAME,
    ):
        ap.error(
            "--test-detector exige 'todos' o uno de: "
            + ", ".join((*DETECTOR_NAMES, P8_DETECTOR_NAME))
        )
    if a.heartbeat_check and (
        a.baseline or a.self_check or a.test_detector or a.vigilance_check
    ):
        ap.error(
            "--heartbeat-check no se combina con --baseline, --self-check ni "
            "--test-detector"
        )
    if a.heartbeat_check and (not a.ops_dir or not a.flight_dir):
        ap.error("--heartbeat-check exige --ops-dir y --flight-dir")
    if a.vigilance_check and (
        a.baseline or a.self_check or a.heartbeat_check or a.test_detector or a.p8_gaps
    ):
        ap.error("--vigilance-check no se combina con otros modos de tick")
    if a.vigilance_check and not a.ops_dir:
        ap.error("--vigilance-check exige --ops-dir")
    if a.p8_gaps and (
        a.baseline or a.self_check or a.heartbeat_check or a.test_detector
    ):
        ap.error("--p8-gaps no se combina con modos de tick")
    if a.p8_gaps:
        try:
            return run_p8_gaps(a)
        except Exception as exc:
            print(f"STALL_CHECK_BROKEN: {type(exc).__name__}: {str(exc)[:160]}")
            return 2
    try:
        return self_check(a) if a.self_check else run(a)
    except Exception as exc:
        print(f"STALL_CHECK_BROKEN: {type(exc).__name__}: {str(exc)[:160]}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
