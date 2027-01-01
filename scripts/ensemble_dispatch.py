#!/usr/bin/env python3
# ruff: noqa: S603
"""Ensemble dispatcher: bucles proposer/challenger multi-backend (WOT-2026-019o).

Before: el agents.json del MOTOR (schema 1.3+) declara `ensemble_profiles`,
    `ensemble_pipelines` y `ensemble_private_roots`, validados en capa UNICA
    por `.agent/agents_config.py::_validate_config`. El scorecard y la
    proyeccion viven en el destino-rol (`--project-root`), NUNCA en el motor.
During: expone subcomandos CLI:
    - `smoke`: round-trip por CONTENIDO (token en la respuesta), nunca por
      exit code (`opencode run` devuelve exit 0 con Auth Error, medido).
    - `run`: ejecuta un pipeline; ROUND 0 = premise_check es INVARIANTE del
      dispatcher (no configurable: las premisas falsas son el modo de fallo
      dominante medido). `task_type` se valida contra `TASK_TYPES` (enum
      cerrado) en la ENTRADA de `run_pipeline`, antes de ROUND 0; invalido
      -> ValueError (WOT-2026-025y, D2). Cada fila de ronda mide
      `latency_ms` con `time.perf_counter()` (monotonico, nunca estimado) y
      porta `session_id` opcional (`--session-id`). Escribe una fila de
      scorecard por CADA intervencion, incluida `no-aportacion` (sin ceros
      hay sesgo de supervivencia).
    - `adjudicate`: el TERCER rol (sesion orquestadora) adjudica el outcome
      con evidencia OBLIGATORIA; registra `adjudicator_backend`
      (OBLIGATORIO) y `adjudicator_model` (opcional) para no perder QUIEN
      adjudico, en campos NUEVOS que no tocan `backend`/`task_type`
      (siguen copiados del SOURCE: mover la identidad ahi corrompe la
      proyeccion, WOT-2026-025y). `session_id` en la fila adjudicada viene
      del flag `--session-id` de la adjudicacion, nunca del source. El veto
      humano usa `--supersede` (evento nuevo, nunca mutacion de filas:
      append-only se preserva por evento).
    - `leaders`: regenera `backend_leaders.json` DERIVADO del scorecard
      (hash de la fuente; lider solo con n>=5; politica de exploracion
      documentada en el propio artefacto).
    - `status` (WOT-2026-055o): deriva `backend_status.json` desde las filas
      `task_type="exploracion"` del scorecard -- la fila mas reciente por
      `backend_key`, con `checked_at` propio y `generated_at` para que un
      agente frio compare la frescura en su bootstrap en vez de correr los
      smoke tests el.
    Todo envio a backend POR PERFIL pasa por `send_to_profile`, cuyo PRIMER
    paso es `privacy_preflight` (fail-closed): backend sin `trusted:true` +
    (`data_sensitivity != public` O rutas bajo `ensemble_private_roots`)
    -> DispatchBlockedError ANTES de tocar red. Auth por-invocacion via la
    env var nombrada en `api_key_env` (`setx` no propaga a procesos vivos,
    medido). GENERACION B2: el dispatcher NUNCA aplica escrituras de un
    backend al arbol; solo captura propuestas (stdout + scorecard).
    La UNICA otra salida de CODIGO del motor hacia un backend externo es
    `scripts/run_codex_audit.py` (auditoria codex M4): desde WOT-2026-046c
    llama al MISMO `privacy_preflight` antes de abrir su `Popen`. El censo
    de ambas vias es AST y vive en `tests/unit/test_ensemble_dispatch.py`
    (registro de rutas POR SALIDA: una salida nueva sin barrera o sin
    exencion declarada lo pone en ROJO; la tercera salida que la ficha
    declara -- CLI directo de builders por prescripcion de prompts, launcher
    PowerShell -- es prescripcion operativa fuera del alcance de un AST de
    codigo y se coordina al cerrar 046c, no se bloquea desde aqui).
After: scorecard.jsonl (UTF-8 SIN BOM, append-only) y backend_leaders.json
    actualizados bajo `<destino>/.agent/runtime/ensemble/`; exit 0 en exito,
    1 en bloqueo/validacion, 2 en error de invocacion.

Resolucion de config MOTOR-EXPLICITA (M9 del contrato): la config se resuelve
desde la ubicacion de ESTE script, con independencia de AGENT_PROJECT_ROOT
(cuya prioridad 1 apuntaria al workspace, que no tiene claves ensemble_*).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import difflib
import gzip
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path


# WOT-2026-041b: lock de fichero por plataforma. Solo uno de los dos existe en
# cada SO; el que falte queda en None y `_locked_for_append` degrada a no-op.
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover -- POSIX
    msvcrt = None  # type: ignore[assignment]
try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover -- Windows
    fcntl = None
if msvcrt is not None:  # Windows: tipos Win32 para `_win32_open_share_delete`
    from ctypes import wintypes as _ctypes_wintypes
else:  # pragma: no cover -- POSIX
    _ctypes_wintypes = None  # type: ignore[assignment]  # type: ignore[assignment]
if sys.platform == "win32":
    import winreg
else:  # pragma: no cover -- POSIX
    winreg = None


MOTOR_ROOT = Path(__file__).resolve().parent.parent
_AGENT_DIR = MOTOR_ROOT / ".agent"
# WOT-2026-048d: MOTOR_ROOT va DELANTE de `.agent`, y esto no contradice el
# comentario de abajo: lo COMPLETA. `agents_config` (que vive en `.agent/`)
# importa `runtime.project_root`, y `runtime` debe resolver a
# `<motor>/runtime/`, NO a `.agent/runtime/` (que tiene `__init__.py` y gana si
# esta antes). Medido: con MOTOR_ROOT por APPEND, el import revienta con
# `No module named 'runtime.project_root'`. Poner el motor primero fija la
# resolucion correcta y de paso hace importable `bus/`.
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
# APPEND, nunca insert(0): con .agent al frente, `runtime` resolveria a
# `.agent/runtime/` en vez de `<motor>/runtime/` (hazard documentado en
# AGENTS.md para la coleccion de pytest).
if str(_AGENT_DIR) not in sys.path:
    sys.path.append(str(_AGENT_DIR))

from agents_config import load_agents_config  # noqa: E402
from bus.redact import redact  # noqa: E402
from bus.subprocess_env import build_backend_env  # noqa: E402
from scripts import filter_lens_output as lens_cites  # noqa: E402
from scripts.flight.verify_user_authorization import (  # noqa: E402
    LEVEL_GATE_VERSION,
    ChainAuthorityLedger,
    ChainAuthorizationRecord,
    InfraError,
    open_store_ro,
    revalidate_chain_authorization,
)


SCORECARD_REL = Path(".agent/runtime/ensemble/scorecard.jsonl")
# WOT-2026-079a (D1, Decision 2.1 de DEC-079A-001): umbral de rotacion por
# TAMANO en BYTES, fijado como constante de modulo (mecanismo de
# "configurable" decidido en el plan: NO env var, NO fichero de config;
# un test que necesite un umbral bajo lo sobreescribe con
# `monkeypatch.setattr` sobre este modulo, nunca inyectando un parametro
# nuevo en la firma publica de `append_scorecard`, que no cambia). Solo
# `scorecard.jsonl` rota; los otros 3 JSONL (`_NON_ROTATING_ENSEMBLE_JSONL`)
# solo WARNAN de tamano con esta MISMA constante (reusada, no una segunda).
SCORECARD_ROTATION_THRESHOLD_BYTES = 10 * 1024 * 1024
LEADERS_REL = Path(".agent/runtime/ensemble/backend_leaders.json")
# WOT-2026-083b: un evento por CADA vez que resolve_similar_fallback sustituyo
# un perfil caido. scorecard.jsonl ya registra las DOS rondas (la fallida y la
# del sustituto) como filas independientes; este fichero las UNE en un evento
# de DECISION explicito -- la fuente que un futuro `backend_quarantine.json`
# (disenado, aun no implementado) leera para decidir si escala a cuarentena.
# Registrar la evidencia AHORA no implica actuar automaticamente sobre ella
# (mismo principio que loop_registry.md ya aplica a `status`: un fallo no
# cambia nada por si solo, la decision de escalar es de quien lee el patron).
# H3 (fuente unica de verdad, 2026-09-29): UNICO productor autorizado de
# `failure_class` -- su valor viene SIEMPRE de `_classify_transport_failure`
# y ningún consumidor debe re-derivarlo (ni desde `scorecard.jsonl::failure_mode`
# ni reimplementando el parseo de excepcion/status/body).
FALLBACK_EVENTS_REL = Path(".agent/runtime/ensemble/fallback_events.jsonl")
# WOT-2026-040b: registro append-only de los challenge_nonce EMITIDOS antes de
# cada fan-out de gobierno. Fuente externa contra la que check_loop_execution
# valida cada receipt. Vive en el runtime del destino-rol (nunca en repo_motor).
EMITTED_NONCES_REL = Path(".agent/runtime/ensemble/emitted_nonces.jsonl")
# WOT-2026-079a (D1): los 3 JSONL del ensemble que NO rotan en este ticket
# (via REFUTADA: rotarlos ampliaba superficie sobre el guard sin necesidad).
# Si alguno supera el mismo umbral (la MISMA constante
# `SCORECARD_ROTATION_THRESHOLD_BYTES`, reusada, no una segunda paralela),
# `ensemble_dispatch.py status` emite `[ensemble-size] WARN <fichero> <bytes>
# B > <umbral> B owner=WOT-2026-079a` por stderr, sin cambiar el exit code.
# `adversarial_findings_raw.jsonl` no tiene constante REL propia en este
# modulo (ningun escritor suyo vive aqui; `remap_evidence_shas.py` la declara
# en su inventario): la ruta se fija aqui como literal para que el WARN la
# nombre igualmente.
_NON_ROTATING_ENSEMBLE_JSONL = (
    EMITTED_NONCES_REL,
    FALLBACK_EVENTS_REL,
    Path(".agent/runtime/ensemble/adversarial_findings_raw.jsonl"),
)
# Campos de una fila de emision. issuer_role/issuer_backend_key documentan QUIEN
# emitio (el gate exige que ese backend_key NO cuente como lente ejecutora para N);
# issued_before_ts fija el orden emision-antes-que-receipt que prueba la ceremonia
# previa (adjudicado por Codex 2026-07-24: independencia OPERACIONAL, no criptografica).
EMITTED_NONCE_FIELDS = [
    "ts",
    "issuer_role",
    "issuer_backend_key",
    "issued_before_ts",
    "commit_sha",
    "loop_id",
    "challenge_nonce",
    # WOT-2026-067i: contra QUE raiz se resolvio el sha ("repo_motor" |
    # "repo_destino"). Sin el, dos raices que comparten prefijo dejan un ledger
    # que no dice cual acredito. Las filas anteriores a 067i no lo llevan: el
    # lector trata su ausencia como "no comprobable", nunca como discrepancia.
    "resolved_against",
    "unregistered_reason",
]

CUTOFF_SHA = "62355f4f9abd067ec680d55a54edad7d5efa5965"

SCORECARD_FIELDS = [
    "ts",
    "event",
    "ticket",
    "rol",
    "task_type",
    "backend",
    "model",
    "backend_version",
    "ronda",
    "outcome",
    "evidencia",
    "finding_confirmed_by",
    "adjudication_evidence",
    "input_bytes",
    "context_kind",
    "failure_mode",
    # WOT-2026-025y: los 4 campos siguientes van SIEMPRE al final. El
    # prefijo de 16 campos de arriba es INVARIANTE (frozen, ver
    # test_scorecard_fields_prefix_is_frozen): insertar algo en medio
    # reordena la comprehension de append_scorecard y rompe consumidores
    # posicionales.
    "session_id",
    "latency_ms",
    "adjudicator_backend",
    "adjudicator_model",
    # WOT-2026-037b: campos del registro citable de bucles, tambien SIEMPRE
    # al final por el mismo motivo (prefijo frozen invariante).
    "phase",
    "loop_id",
    "backend_key",
    # WOT-2026-040b: commit_sha ata el receipt al commit generado FUERA del
    # ejecutor; challenge_nonce es el nonce emitido FUERA (emitted_nonces.jsonl)
    # y copiado a cada receipt de ronda. check_loop_execution exige el join dual
    # (commit + nonce match, emision anterior) para probar que la ronda respondio
    # a ESE challenge de ESE commit. Al final (prefijo frozen invariante).
    "commit_sha",
    "challenge_nonce",
    # WOT-2026-043q: tamano REAL de la respuesta del backend, en caracteres del
    # texto crudo ANTES de truncar. `evidencia` NO sirve para medirlo: se guarda
    # como `text[:500]`, asi que 249 de 472 rondas historicas caen exactamente en
    # el tope, y una respuesta almacenada fuera de linea ("raw/....json (2134c)")
    # ocupa 46 caracteres pese a ser sustantiva. Sin este campo, una lente que NO
    # RESPONDE y una que RESPONDE VACIO son indistinguibles para la barrera del
    # bucle. Al final (prefijo frozen invariante).
    "output_chars",
    # WOT-2026-048g: el modelo que el backend dice haber USADO, extraido de su
    # STDERR. `model` es el DECLARADO por el perfil; este es el REPORTADO por el
    # proceso. WOT-2026-047y hizo que coincidieran por construccion (el flag
    # entra en el argv), pero un CLI que ACEPTE el flag y sirva otro modelo
    # seguia siendo invisible: el scorecard solo tenia la version declarada.
    # No hace falta parsear cada CLI ni disenar nada: AMBOS lo declaran ya y el
    # transporte tiraba el stderr (medido 2026-08-03: opencode escribe
    # "> builder - glm-5.2"; codex escribe "model: gpt-5.5"). None = el backend
    # no lo declaro (canal api, o CLI sin banner): AUSENCIA de dato, nunca
    # desacuerdo. Al final (prefijo frozen invariante).
    "model_reported",
    # WOT-2026-042v: AMBITO EFECTIVO desde el que observo la lente
    # (`destino` | `motor` | `sin-fs` | `declarado` | `motor:<causa>`). Sin este
    # campo el scorecard MEZCLA dos poblaciones con tasas de acierto distintas
    # -- una lente que ve el arbol y otra que opina sobre el -- y
    # `backend_leaders.json` elegiria lider comparando lo incomparable. Se
    # ANADE AL FINAL, que es el mecanismo de extension que el propio contrato
    # WOT-2026-025y documenta (el prefijo frozen son los 16 primeros campos;
    # 037b, 040b, 043q y 048g ya crecieron por aqui), asi que no lo rompe.
    "lens_scope",
    # WOT-2026-089n (sesion piloto Kilo/nan): CANAL declarado del perfil
    # (`api` | `agent` | None). Sin este campo el scorecard no distingue
    # labs sin filesystem (api, un solo turno de bundle) de labs CON
    # filesystem real (agent, CLI con herramientas) -- la misma clase de
    # mezcla de poblaciones que motivo `lens_scope` (042v), pero en el eje
    # S/F de la propuesta de lentes por familia, no en el eje de ambito.
    # None = el perfil no declaro `channel` (no deberia ocurrir en produccion,
    # es AUSENCIA de dato, no un tercer valor). Al final, prefijo frozen.
    "channel",
    # WOT-2026-044l: SHA-256 del contenido EXACTO enviado a la lente (el
    # payload de `send_to_profile`), calculado por el DESPACHADOR, nunca por la
    # lente. El scorecard probaba que hubo rondas con `backend_key` distintos y
    # nonce emitido antes, pero NO que auditaran el mismo bundle: el receipt
    # ata la ronda al COMMIT, no a lo que la lente realmente leyo, y un commit
    # citado por bucles sobre OTRA cosa (medido 2026-08-11: 17 citas de un
    # commit, 0 legitimas) quedaba indistinguible de una auditoria real. None =
    # fila sin bundle registrado (legacy, o ronda que fallo antes de leer el
    # contenido: usage-error, missing-nonce). Al final, prefijo frozen.
    "bundle_sha256",
    # WOT-2026-221c: extension append-only del recibo de nivel.
    "nivel_gate_version",
    "uso",
    "nivel_max_uso",
    "nivel_clave",
    "peticion",
    "techo",
    "procedencia_stall",
    # WOT-2026-548: perfil solicitado antes de una sustitucion por fallback.
    # Extensiones append-only; backend/model/backend_key siguen describiendo
    # al perfil realmente ejecutado.
    "requested_profile",
    "requested_backend_key",
    # WOT-2026-580c: distingue rondas de ficha de revisiones de codigo.
    "objeto",
    # WOT-2026-088a: estado de verificacion de la cita de la lente.
    "cita",
]

_LEVEL_ORDER = {"base": 0, "medio": 1, "alto": 2, "premium": 3}
_UUID36_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def derive_usage(phase: object, task_type: str | None = None) -> str:
    """Deriva el uso del gate; ``task_type`` solo se valida contra el enum."""
    if task_type is not None and task_type not in TASK_TYPES:
        raise ValueError(_invalid_task_type_message(task_type))
    return "U8" if canonical_phase(phase) == "CLOSE" else "U4"


def _level_rejection(reason: str, detail: str = "", **context) -> LevelGateError:
    instruction = (
        "Revalida con --peticion-usuario <messageId> de usuario UUID36 verificable "
        "y repite la ronda; en vuelo usa --peticion-store-path <almacen de mensajes>, "
        "--peticion-anchor <messageId ancla> y FLIGHT_DIR apuntando al vuelo "
        "(registro autorizacion_cadena.json). Fuera de vuelo (FLIGHT_DIR "
        "ausente o en blanco), el registro "
        "<destino>/.agent/runtime/authorizations/<messageId>.json se emite con "
        "scripts/flight/autorizacion_fuera_vuelo.py desde el mensaje del usuario "
        "y no exige ancla; verifica con "
        "scripts/flight/verify_user_authorization.py; un plan, brief o decision "
        "de agente no sustituye la peticion."
    )
    error = LevelGateError(f"{reason}: {detail}. {instruction}")
    error.reason = reason
    error.detail = detail
    error.context = dict(context)
    return error


def validate_message_id(message_id: str | None) -> bool:
    """Acepta solo el formato UUID36 requerido por la peticion."""
    return isinstance(message_id, str) and bool(_UUID36_RE.fullmatch(message_id))


def _authorize_level_request(
    *,
    message_id: str,
    step: int,
    out_code: str,
    in_code: str,
    store_path: Path | None,
    anchor_message_id: str | None,
    consume: bool = True,
) -> bool:
    """Revalida y consume una peticion real desde el vuelo aislado.

    Before: ``FLIGHT_DIR`` contiene el registro de cadena y el llamador aporta
        el store SQLite y el messageId ancla mediante flags explícitos.
    During: abre el store en solo lectura, revalida la identidad completa y
        consume una sola vez ``(messageId, step)`` en el ledger del vuelo.
    After: devuelve True solo si ambas operaciones fueron autorizadas; todas
        las conexiones se cierran aunque la revalidación falle.
    """
    raw_flight_dir = os.environ.get("FLIGHT_DIR")
    flight_dir = (
        Path(raw_flight_dir.strip())
        if raw_flight_dir and raw_flight_dir.strip()
        else None
    )
    if flight_dir is None or store_path is None or not anchor_message_id:
        return False
    try:
        raw_record = json.loads(
            (flight_dir / "autorizacion_cadena.json").read_text(encoding="utf-8")
        )
        record = ChainAuthorizationRecord.from_mapping(raw_record)
        if record.message_id != message_id:
            return False
        connection = open_store_ro(store_path)
        try:
            ledger = ChainAuthorityLedger(
                flight_dir / "autorizacion_cadena.ledger.jsonl"
            )
            now = datetime.now(timezone.utc)
            if not consume:
                decision = revalidate_chain_authorization(
                    connection,
                    record=record,
                    anchor_message_id=anchor_message_id,
                    now=now,
                )
                if not decision.allowed:
                    return False
                return not ledger.is_consumed(message_id, step)
            from scripts.flight.verify_user_authorization import (
                consume_chain_authorization,
            )

            return consume_chain_authorization(
                ledger,
                message_id,
                step,
                out_code,
                in_code,
                connection=connection,
                record=record,
                anchor_message_id=anchor_message_id,
                now=now,
            )
        finally:
            connection.close()
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        AttributeError,
        TypeError,
        ValueError,
        InfraError,
    ):
        return False


def _authorize_outside_flight(
    *,
    message_id: str,
    backend: object,
    model: object,
    project_root: Path | None,
    store_path: Path | None,
    consume: bool,
) -> bool:
    """Consulta la autorizacion del usuario cuando no hay vuelo activo.

    Before: ``message_id`` identifica la peticion y el backend/modelo aportan
        el ambito completo que se debe revalidar.
    During: importa perezosamente el registro fuera de vuelo y consulta el
        store y el registro del destino, consumiendo solo si ``consume`` es
        verdadero.
    After: devuelve True solo para una decision explicitamente permitida y
        devuelve False ante cualquier ambito incompleto o fallo de consulta.
    """
    if (
        not isinstance(backend, str)
        or not isinstance(model, str)
        or not backend
        or not model
    ):
        return False
    try:
        from scripts.flight.autorizacion_fuera_vuelo import (
            consultar_autorizacion_fuera_vuelo,
        )

        destino = (
            Path(project_root).resolve()
            if project_root is not None
            else Path.cwd().resolve()
        )
        decision = consultar_autorizacion_fuera_vuelo(
            destino=destino,
            message_id=message_id,
            backend=backend,
            modelo=model,
            superficie="ensemble_dispatch",
            ahora=datetime.now(timezone.utc),
            store_path=store_path,
            registrar_uso=consume,
        )
        return decision.allowed is True
    except Exception:
        return False


def _stall_receipt(project_root: Path | None) -> tuple[object | None, bool]:
    """Lee solo el recibo T1 desde ``FLIGHT_OPS_DIR``; ausente permite."""
    del project_root
    ops = os.environ.get("FLIGHT_OPS_DIR")
    if not ops:
        return None, False
    path = Path(ops) / "stall_state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, False
    receipt = state.get("nan_receipt") if isinstance(state, dict) else None
    if not isinstance(receipt, dict):
        return None, False
    projection = receipt.get("proyeccion")
    sanctioned = isinstance(projection, dict) and projection.get("nivel") == "URGENTE"
    return receipt, sanctioned


def evaluate_level_gate(  # noqa: C901
    profile_name: str,
    *,
    config: dict,
    phase: object = None,
    task_type: str | None = None,
    project_root: Path | None = None,
    ticket: str | None = None,
    ronda: int = 1,
    peticion_usuario: str | None = None,
    peticion_store_path: Path | None = None,
    peticion_anchor: str | None = None,
    consume_authorization: bool = True,
) -> dict:
    """Evalua nivel, acceso, techo y recibo T1 antes de gastar una llamada.

    Before: el perfil, la clave y la peticion identifican el nivel solicitado.
    During: con ``FLIGHT_DIR`` revalida contra la cadena y el ancla del vuelo;
        sin ``FLIGHT_DIR`` (ausente o en blanco) consulta el registro fuera de
        vuelo usando una peticion_usuario UUID36, sin exigir ancla.
    After: devuelve el recibo del nivel autorizado o rechaza antes del gasto.
    """
    registry = config.get("ensemble_registry")
    profile = (config.get("ensemble_profiles") or {}).get(profile_name, {})
    if not isinstance(registry, dict):
        raise _level_rejection("nivel-no-autorizado", "registro-ausente")
    if not profile.get("backend_key"):
        raise _level_rejection("nivel-no-autorizado", "backend-key-ausente")
    usage = derive_usage(phase, task_type)
    roles = registry.get("roles") or {}
    role = roles.get(usage) or {}
    if usage == "U8":
        lens_level = None
        if project_root is not None and ticket:
            ficha = (
                Path(project_root) / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
            )
            try:
                for line in ficha.read_text(encoding="utf-8").splitlines():
                    if line.strip().lower().startswith("nivel_lentes:"):
                        lens_level = line.split(":", 1)[1].strip().lower()
                        break
            except (OSError, UnicodeError):
                lens_level = None
        if lens_level != "alto":
            role = roles.get("U4") or {}
    max_level = role.get("nivel")
    ceilings = registry.get("uso_maximo_por_tipo") or {}
    ceiling = ceilings.get(max_level)
    if (
        max_level not in _LEVEL_ORDER
        or not isinstance(ceiling, (int, float))
        or isinstance(ceiling, bool)
        or not math.isfinite(float(ceiling))
        or ceiling < 0
    ):
        raise _level_rejection(
            "nivel-no-autorizado",
            "uso_maximo_por_tipo ausente o invalido",
            nivel_clave=None,
            nivel_max_uso=max_level,
            techo=ceiling,
            uso=usage,
        )
    key = (registry.get("backend_keys") or {}).get(profile.get("backend_key"))
    if not isinstance(key, dict):
        raise _level_rejection(
            "nivel-no-autorizado",
            "clave-ausente",
            nivel_clave=None,
            nivel_max_uso=max_level,
            techo=ceiling,
            uso=usage,
        )
    if key.get("status") != "active":
        raise _level_rejection(
            "nivel-no-autorizado",
            "clave-inactiva",
            nivel_clave=None,
            nivel_max_uso=max_level,
            techo=ceiling,
            uso=usage,
        )
    levels = key.get("niveles") if isinstance(key, dict) else None
    declared = (
        levels
        if isinstance(levels, list) and levels
        else [key.get("nivel") if isinstance(key, dict) else None]
    )
    valid = sorted(
        (level for level in declared if level in _LEVEL_ORDER), key=_LEVEL_ORDER.get
    )
    effective = next(
        (
            level
            for level in reversed(valid)
            if _LEVEL_ORDER[level] <= _LEVEL_ORDER[max_level]
        ),
        "premium",
    )
    access = key.get("acceso") if isinstance(key, dict) else None
    if access == "externo_pago":
        raise _level_rejection(
            "acceso-externo-pago",
            profile.get("backend_key", ""),
            nivel_clave=effective,
            nivel_max_uso=max_level,
            techo=ceiling,
            uso=usage,
        )
    if _LEVEL_ORDER.get(effective, 3) > _LEVEL_ORDER[max_level]:
        authorized = False
        if validate_message_id(peticion_usuario):
            if os.environ.get("FLIGHT_DIR", "").strip():
                authorized = _authorize_level_request(
                    message_id=peticion_usuario,
                    step=ronda,
                    out_code=ticket or "ticket",
                    in_code=profile_name,
                    store_path=peticion_store_path,
                    anchor_message_id=peticion_anchor,
                    consume=consume_authorization,
                )
            else:
                authorized = _authorize_outside_flight(
                    message_id=peticion_usuario,
                    backend=profile.get("backend"),
                    model=key.get("model"),
                    project_root=project_root,
                    store_path=peticion_store_path,
                    consume=consume_authorization,
                )
        if not authorized:
            raise _level_rejection(
                "nivel-no-autorizado",
                f"{effective}>{max_level}",
                nivel_clave=effective,
                nivel_max_uso=max_level,
                techo=ceiling,
                uso=usage,
            )
    stall, sanctioned = _stall_receipt(project_root)
    if sanctioned:
        raise _level_rejection(
            "gasto-sancionado",
            "recibo T1 sancionado",
            nivel_clave=effective,
            nivel_max_uso=max_level,
            techo=ceiling,
            uso=usage,
        )
    result = {
        "nivel_gate_version": LEVEL_GATE_VERSION,
        "uso": usage,
        "nivel_max_uso": max_level,
        "nivel_clave": effective,
        "peticion": peticion_usuario,
        "techo": ceiling,
    }
    if stall is not None:
        result["procedencia_stall"] = stall.get("procedencia")
    return result


ADJUDICATED_OUTCOMES = {
    "adoptada",
    "rechazada-redundante",
    "falso-positivo",
    "error-factual",
    "no-aportacion",
}

TASK_TYPES = {
    "code-gen",
    "code-review",
    "prose",
    "translation",
    "triage",
    "contract-audit",
    "adjudication",
    "prompt-audit",
    # WOT-2026-055o: trafico exploratorio (smoke/preflight/llamadas ad-hoc).
    # Es un task_type PROPJO, no un alias de gobierno: sus filas NO tienen
    # `phase`/`challenge_nonce` y `check_loop_execution` las excluye EXPLICITAMENTE
    # de la barrera de independencia (defensa en profundidad, ver
    # `structurally_valid_rounds`).
    "exploracion",
}


def _invalid_task_type_message(task_type: str) -> str:
    """Texto del rechazo de un `task_type` fuera de `TASK_TYPES`, con sugerencia.

    WOT-2026-086b: el rechazo se mantiene sin excepciones para alias; solo se
    anade el valor valido mas probable (`contract_audit` -> `contract-audit`),
    normalizando mayusculas, `_` y espacios antes de `difflib`. Sin candidato
    razonable no se sugiere nada: una sugerencia inventada es peor que ninguna.
    """
    base = f"task_type '{task_type}' invalido; usa uno de {sorted(TASK_TYPES)}"
    normalized = str(task_type).strip().lower().replace("_", "-").replace(" ", "-")
    if normalized in TASK_TYPES:
        hint = normalized
    else:
        close = difflib.get_close_matches(
            normalized, sorted(TASK_TYPES), n=1, cutoff=0.6
        )
        hint = close[0] if close else None
    return f"{base} (quisiste decir '{hint}'?)" if hint else base


# Fases de gobierno del bucle 1->9->2 (WOT-2026-040i): exigen challenge_nonce.
# Las fases NO de gobierno (p.ej. premise_check, smoke) siguen aceptando la
# ausencia. La lista la deriva el lector `check_loop_execution` para su recuento.
GOVERNMENT_PHASES = frozenset(
    {
        "challenge_fanout",
        "challenge-fanout",
        "contract_audit",
        "contract-audit",
        "manager_review",
        "manager-review",
        "close",
    }
)

# WOT-2026-055a: las 8 ETAPAS canonicas que gobiernan `--phase` (enum CERRADO,
# mismo contrato que `TASK_TYPES`). El campo `phase` del scorecard dejo de ser
# texto libre: medido 2026-08-11 sobre 1383 filas reales, habia 40 valores
# distintos para estas etapas, y 28% de las filas no traian la ETAPA sino la RAMA
# del fan-out (`fanout-comun`, `challenge-fanout`...). Decision SEMANTICA (no de
# recencia): la RAMA se DECIDE al lanzar, nunca se CONSULTA despues; la UNICA
# dimension que alguien lee es la ETAPA (`phase_value_report.py:158` agrega por
# `(task_type, phase, backend_key, lens_scope)`). Por eso `phase`=ETAPA y la rama
# se cae. Nombres tomados del vocabulario ya declarado en el motor: D5 de
# `DEC-router-prompts-001` (TRIAGE_AUDIT, CONTRACT_AUDIT, MANAGER_REVIEW, CLOSE)
# mas DESIGN_REVIEW (documentado en `prompts/ensemble_loop.md`) y las etapas
# medidas en la tabla cerrada de `DEC-086G-001` (IMPLEMENTATION_REVIEW,
# ADJUDICATION, y PROMPT_AUDIT por la fragmentacion
# CONTRACT_AUDIT/PROMPT_AUDIT/ARRANQUE_PROMPT_AUDIT que mide el backlog).
CANONICAL_PHASES: tuple[str, ...] = (
    "TRIAGE_AUDIT",
    "CONTRACT_AUDIT",
    "PROMPT_AUDIT",
    "DESIGN_REVIEW",
    "IMPLEMENTATION_REVIEW",
    "MANAGER_REVIEW",
    "ADJUDICATION",
    "CLOSE",
)

# WOT-2026-055a: MECANISMO DE LEGACY explicito. El historico NO se reescribe
# (precedente del repo: "no se reconstruyen aqui para no falsear el historico"),
# asi que las etiquetas que se escribieron ANTES del enum no se borran: se MARCA
# cada una con su etapa canonica en `LEGACY_PHASE_MAP`, y las que no mapean a
# ninguna etapa (la RAMA del fan-out, pasos de bucle como `verify`) se PUBLICAN
# como `dropped_semantic_mismatch` en el consumidor -- nunca se inventa una
# categoria ni se agrupan a la fuerza en una etapa que no les corresponde.
# `None` NO es un valor de `--phase` (el flag es `required=True`): es el estado
# de las rondas que no pasan por el CLI (`run_pipeline` escribe la ronda 0
# `premise_check` con `phase=None`) y del historico anterior al campo; el
# consumidor lo cuenta como `dropped_legacy`, igual que hoy.
#
# Las claves van en MAYUSCULAS: `canonical_phase` normaliza a mayusculas antes de
# buscar, asi que las variantes de caja ya historicas (`contract_audit`,
# `prompt_audit`, `review`, `adjudicacion`) resuelven por la propia normalizacion
# sin una entrada por cada grafia.
LEGACY_PHASE_MAP: dict[str, str] = {
    # TRIAGE_AUDIT
    "TRIAGE": "TRIAGE_AUDIT",
    "BACKLOG_TRIAGE": "TRIAGE_AUDIT",
    "TRIAGE_INVENTORY": "TRIAGE_AUDIT",
    "FINDING_TRIAGE": "TRIAGE_AUDIT",
    # CONTRACT_AUDIT
    "CONTRACT_FORMATION": "CONTRACT_AUDIT",
    "CONTRACT_AUDIT_DIF": "CONTRACT_AUDIT",
    # PROMPT_AUDIT
    "PROMPT_TEMPLATE_AUDIT": "PROMPT_AUDIT",
    "ARRANQUE_PROMPT_AUDIT": "PROMPT_AUDIT",
    # DESIGN_REVIEW (revisar una propuesta/plan sin commit)
    "DESIGN_AUDIT": "DESIGN_REVIEW",
    "PROPOSAL_AUDIT": "DESIGN_REVIEW",
    # IMPLEMENTATION_REVIEW
    "IMPLEMENTACION_REVIEW": "IMPLEMENTATION_REVIEW",
    "IMPLEMENTATION_AUDIT": "IMPLEMENTATION_REVIEW",
    "IMPL_AUDIT": "IMPLEMENTATION_REVIEW",
    # MANAGER_REVIEW
    "CODE_REVIEW": "MANAGER_REVIEW",
    "REVIEW_AUDIT": "MANAGER_REVIEW",
    "REVIEW": "MANAGER_REVIEW",
    "REVIEW1": "MANAGER_REVIEW",
    "REVIEW_1": "MANAGER_REVIEW",
    "REVIEW_2": "MANAGER_REVIEW",
    # ADJUDICATION
    "ADJUDICACION": "ADJUDICATION",
    "PREFLIGHT_ADJUDICATION": "ADJUDICATION",
    # CLOSE (las CINCO grafias de la etapa de cierre que el backlog midio como
    # fragmentacion, mas las de memoria, que ocurren en el cierre de sesion)
    "SESSION_CLOSE": "CLOSE",
    "CLOSE_AUDIT": "CLOSE",
    "SESSION_CLOSE_AUDIT": "CLOSE",
    "CLOSEOUT_GOVERNANCE": "CLOSE",
    "CLOSE_ADJUDICATION": "CLOSE",
    "CLOSEOUT_ADJUDICATION": "CLOSE",
    "MEMORY_PROPOSAL": "CLOSE",
    "MEMORY_UPLOAD": "CLOSE",
    "MEMORY_AUDIT": "CLOSE",
}


def canonical_phase(phase: object) -> str | None:
    """Etapa canonica de `phase`, o None si no resuelve a ninguna de las 8.

    Before: `phase` es el valor crudo del campo homonimo del scorecard (puede
        ser None, cadena vacia, una grafia historica o una etiqueta de RAMA).
    During: `None`/vacio -> None; si no, normaliza a MAYUSCULAS y busca primero
        en `CANONICAL_PHASES` (identidad) y despues en `LEGACY_PHASE_MAP`.
    After: la etapa canonica (uno de los 8 valores de `CANONICAL_PHASES`) o
        None. Pura, sin I/O y sin lanzar: el consumidor decide que hacer con el
        None (contarlo como `dropped_semantic_mismatch`), nunca inventar valor.
    """
    if phase is None:
        return None
    text = str(phase).strip().upper()
    if not text:
        return None
    if text in CANONICAL_PHASES:
        return text
    return LEGACY_PHASE_MAP.get(text)


# WOT-2026-066t: task_types de GOBIERNO. Una ronda cuyo task_type es de
# gobierno es evidencia de auditoria (OBJ-002: la flota es auditable) y por
# eso NO puede escribirse sin el par nonce+sha VALIDO. El censo del scorecard
# midio 118 de 157 rondas sin par de gobierno (contract-audit 63, code-review
# 46, prompt-audit 7, adjudication 2) -- exactamente estos cuatro. Definido
# UNA vez aqui; la barrera vive en `_validated_governance_pair`, invocada por
# `run_loop_round` (la ruta comun: CLI `loop-round` y Python directo por igual).
# Ortogonal a `GOVERNMENT_PHASES` (WOT-2026-040i): `GOVERNMENT_PHASES` guarda la
# `phase` del bucle 1->9->2 en el wrapper CLI; este conjunto guarda el
# `task_type` de la ronda en la funcion que registra, y cierra el hueco de la
# fase NO de gobierno con task_type de gobierno (las rondas sin par via
# `loop-round` que 040i dejaba pasar).
GOVERNANCE_TASK_TYPES = frozenset(
    {
        "contract-audit",
        "code-review",
        "prompt-audit",
        "adjudication",
    }
)

LEADER_MIN_N = 5
EXPLORATION_POLICY = (
    "1-de-5 rondas, o al cambiar la version del modelo/backend, el challenger "
    "se elige entre NO-lideres y se registra igual (sin exploracion el ranking "
    "se auto-confirma)"
)

# WOT-2026-nomenclatura-familia (2026-09-26): mapeo (backend, model) -> familia,
# EXPLICITO -- nunca heuristica por substring (un "glm" en un nombre de modelo
# ajeno daria falso positivo). Poblado desde los perfiles nan_api/nvidia_api/
# opencode vigentes en agents.json tras el renombrado familia+slot, y desde los
# perfiles groq_api/openrouter_api/aihubmix_api/tokenharbor_api dados de alta en
# b3c77d2 (cobertura de los 26 combos vivos, WOT-2026-082a). Una
# combinacion (backend, model) sin entrada cae a "sin_familia" en
# regenerate_family_leaders (WARN en el artefacto, nunca excluida: no se
# pierde historico del scorecard por mapeo incompleto). Se actualiza a mano al
# dar de alta un backend nuevo, igual que ensemble_profiles.
MODEL_FAMILY_MAP: dict[tuple[str, str | None], str] = {
    ("nan_api", "deepseek-v4-flash"): "deepseek",
    # BA14, status=deprecated en ensemble_registry: version historica anterior
    # del mismo modelo, mismo transporte. Se mapea a la misma familia que su
    # sucesor -- no se pierde historico del scorecard por deprecar el perfil.
    ("nan_api", "deepseek-v4-flash-0731"): "deepseek",
    ("nan_api", "gemma4"): "gemma",
    ("nan_api", "glm5.3-flash"): "glm",
    ("nan_api", "mimo-v2.5"): "mimo",
    ("nan_api", "mimo-v2.6-flash"): "mimo",
    ("nan_api", "qwen3.6"): "qwen",
    ("nan_api", "qwen3.8-flash"): "qwen",
    # WOT-2026-161s: altas nan_api (familia tomada del registro).
    ("nan_api", "glm5.3"): "glm",
    ("nan_api", "deepseek-v4-pro"): "deepseek",
    ("nan_api", "hy4"): "hy",
    ("nan_api", "qwen3.8-max"): "qwen",
    ("nan_api", "kimi-k3.1-pro"): "kimi",
    ("nan_api", "minimax-h3"): "minimax",
    ("opencode", "opencode-go/glm-5.2"): "glm",
    # WOT-2026-082a: el perfil vivo paso a glm-5.3-flash en 055aba5. La
    # entrada de arriba se CONSERVA (384 filas historicas de scorecard, mismo
    # precedente que BA14) y esta cubre las rondas emitidas desde el cambio.
    ("opencode", "opencode-go/glm-5.3-flash"): "glm",
    ("opencode", "opencode-go/deepseek-v4.1-flash"): "deepseek",
    ("opencode", "opencode-go/minimax-m3.1-flash"): "minimax",
    ("opencode", "opencode-go/qwen3.8-flash"): "qwen",
    ("opencode", "opencode-go/mimo-v2.6-flash"): "mimo",
    ("opencode", "nan/deepseek-v4-flash"): "deepseek",
    ("opencode", "nan/mimo-v2.6-flash"): "mimo",
    ("opencode", "nan/qwen3.6"): "qwen",
    ("opencode", "nan/qwen4-35b-a3b"): "qwen",
    ("opencode", "nan/gemma4"): "gemma",
    ("opencode", "nan/qwen3.8-flash"): "qwen",
    ("opencode", "opencode/deepseek-v4.1-flash-free"): "deepseek",
    ("opencode", "opencode/hy4-flash-free"): "hy",
    ("opencode", "opencode/longcat-2.5-free"): "longcat",
    ("opencode", "opencode/mimo-v2.6-flash-free"): "mimo",
    ("opencode", "opencode/nemotron-3.5-lightning-free"): "nemotron",
    ("opencode", "opencode/nemotron-3.5-super-vl-free"): "nemotron",
    ("kilo", "nan/deepseek-v4-flash"): "deepseek",
    ("kilo", "nan/qwen3.6"): "qwen",
    ("kilo", "nan/gemma4"): "gemma",
    ("kilo", "nan/qwen3.8-flash"): "qwen",
    ("kilo", "nan/glm5.3-flash"): "glm",
    ("kilo", "nan/glm5.3"): "glm",
    ("kilo", "nan/mimo-v2.6-flash"): "mimo",
    # WOT-2026-222a: equivalentes OpenCode nan de GLM (sustitutos de los
    # challenger_kilo_glm* ahora legacy).
    ("opencode", "nan/glm5.3-flash"): "glm",
    ("opencode", "nan/glm5.3"): "glm",
    # WOT: orden del usuario 7922c951 (2026-12-01): opencode como backend de
    # sesion T3 completa (co/supervisora/im.revisor/tr.triador) con el modelo
    # anthropic/claude-sonnet-5 via API directa, no suscripcion claudeAgent.
    # Detectado como hueco real por TR-244 (--check-tr-lenses rc=2,
    # FamilyResolutionError) al triar la celda nueva.
    ("opencode", "anthropic/claude-sonnet-5"): "claude",
    ("nvidia_api", "z-ai/glm-5.3"): "glm",
    ("nvidia_api", "z-ai/glm-5.3-flash"): "glm",
    ("nvidia_api", "deepseek-ai/deepseek-v4.1-flash"): "deepseek",
    ("nvidia_api", "moonshotai/kimi-k3"): "kimi",
    ("nvidia_api", "nvidia/nemotron-3-super-120b-a12b"): "nemotron",
    # WOT-2026-082a: perfiles dados de alta en b3c77d2 (2026-09-29) que no
    # tenian entrada -- caian a "sin_familia". Familias tomadas de la CLAVE
    # de cada perfil vivo (convencion de nomenclatura de AGENTS.md); para
    # `minimax` y `spacebunny` (sin vocabulario previo) se adopta el nombre
    # del propio modelo, mismo patron mono-modelo que `codex`.
    ("aihubmix_api", "coding-glm-5.1-free"): "codingglm",
    ("aihubmix_api", "coding-minimax-m2.7-free"): "minimax",
    ("aihubmix_api", "xiaomi-mimo-v2.5-free"): "mimo",
    ("groq_api", "openai/gpt-oss-120b"): "gptoss",
    ("groq_api", "qwen/qwen3.8-27b"): "qwen",
    ("openrouter_api", "cohere/north-mini-code:free"): "northcode",
    ("openrouter_api", "nvidia/nemotron-3-ultra-550b-a55b:free"): "nemotron",
    ("openrouter_api", "stealth/space-bunny-alpha"): "spacebunny",
    ("tokenharbor_api", "deepseek-v4.1-flash:free"): "deepseek",
    ("tokenharbor_api", "mimo-v2.6-flash:free"): "mimo",
    ("tokenharbor_api", "qwen3.8-flash:free"): "qwen",
    # Canales directos de proveedor (gemini_api BA110-BA129, cohere_api
    # BA130-BA149). north-mini-code-1-0 es el MISMO modelo que BA50 (via
    # OpenRouter): misma familia, ruta directa y estable.
    ("gemini_api", "gemini-3.8-flash"): "gemini",
    # WOT-2026-229e: pareja declarada por las fichas con revisor Gemini del
    # panel unico; t3_session antigravity.
    ("gemini", "gemini-3.8-flash-high"): "gemini",
    # WOT-2026-088q: Hydrogen por antigravity (BA271). Sin esta entrada
    # check-family y la admision TR no pueden resolver su familia.
    ("antigravity", "gemini-4-hydrogen-medium"): "gemini",
    ("antigravity", "gemini-4-carbon"): "gemini",
    ("cohere_api", "command-a-plus-05-2026"): "command",
    ("cohere_api", "north-mini-code-1-0"): "northcode",
    # mistral_api BA150-BA169: IDs con fecha, nunca alias `-latest` (el
    # scorecard agrega por modelo y un alias cambia bajo el perfil).
    ("mistral_api", "mistral-large-2512"): "mistral",
    ("mistral_api", "codestral-2508"): "codestral",
    # llm7_api BA170-BA189 (agregador; los IDs son los del catalogo de LLM7).
    ("llm7_api", "DeepSeek-V4-Flash-0731"): "deepseek",
    ("llm7_api", "GLM-5.3-Flash"): "glm",
    ("llm7_api", "minimax-m2.7"): "minimax",
    ("llm7_api", "mistral-Nemo-Instruct-2407"): "nemo",
    # `codestral-latest` es un alias (LLM7 no publica el ID con fecha): el
    # scorecard agrega por modelo y puede cambiar bajo el perfil. Aceptado
    # por decision del usuario 2026-10-02; misma familia que codestral-2508.
    ("llm7_api", "codestral-latest"): "codestral",
    # kiosapi_api BA190-BA191 (2026-10-03/04): agregador "New API" (grupo
    # Free, requiere verificacion Telegram previa). Transporte/cuenta
    # independiente de nan/nvidia/llm7 para las mismas familias -- redundancia
    # real si esos backends fallan, no duplicado de familia nueva.
    ("kiosapi_api", "deepseek-v4.1-flash-free"): "deepseek",
    ("kiosapi_api", "glm-5.3-flash-free"): "glm",
    # anthropic_api BA250-BA259 (2026-10-20): API nativa de Anthropic (no
    # OpenAI-compatible). Misma familia "claude" que el backend CLI: un
    # fallback entre haiku/sonnet es razonable y conserva el historico.
    ("anthropic_api", "claude-haiku-5-5"): "claude",
    ("anthropic_api", "claude-sonnet-5-5"): "claude",
    ("anthropic_api", "claude-sonnet-5-6"): "claude",
    ("claude", "claude-opus-5-6"): "claude",
    ("claude", "claude-sonnet-5-6"): "claude",
    ("claude", "claude-fable-5-2"): "claude",
    ("claude", "claude-sonnet-5-5"): "claude",
    ("claude", "claude-opus-5-5"): "claude",
    # Backends mono-modelo (model=None por diseno VIGENTE, ver docstring de
    # regenerate_leaders): la familia coincide con el propio backend.
    ("codex", None): "codex",
    ("claude", None): "claude",
    ("claude", "sonnet"): "claude",
    # WOT-2026-142a: nuevas lentes CLI, misma familia que sus gemelos.
    ("claude", "opus"): "claude",
    ("codex", "gpt-6.1-sol"): "codex",
    # WOT-2026-284a (ronda 2): refresco de modelo, misma familia que BA254.
    ("codex", "gpt-6.2-sol"): "codex",
    ("codex", "gpt-6.2-astra"): "codex",
    # codex tiene filas HISTORICAS del scorecard (anteriores a la convencion
    # model=None) con el modelo real anotado -- verificado sobre el scorecard
    # real 2026-09-26: 'gpt-5.4', 'gpt-5.4-mini', 'gpt-5.5', 'gpt-5.6-luna',
    # 'gpt-6-astra'. Todas mapean a la misma familia "codex" (es un backend
    # mono-modelo: el modelo que corre por dentro no es el discriminante,
    # igual que para model=None).
    ("codex", "gpt-5.4"): "codex",
    ("codex", "gpt-5.4-mini"): "codex",
    ("codex", "gpt-5.5"): "codex",
    ("codex", "gpt-5.6-luna"): "codex",
    ("codex", "gpt-6-astra"): "codex",
    # WOT-2026-088i: alta SubQ (lente adversarial por API, reserva manual).
    ("subq_api", "subq-savant-1.4"): "subq",
}
# Grupo "otros" (decision del usuario 2026-10-02): modelos SIN hermano de
# familia en otro proveedor. Su fallback NO busca por familia: delega directo
# en `resolve_fallback_backend` (otro backend, primero vivo -> claude). Es un
# grupo APARTE y no una familia a proposito: una familia `otros` los haria
# hermanos entre si (minimax caeria a nemo, mismo backend y mismo cupo de
# cuenta) y mezclaria sus estadisticas en `regenerate_family_leaders`.
# Sacar un modelo de aqui cuando aparezca un segundo proveedor que lo sirva.
FALLBACK_DIRECTO_SIN_HERMANO: frozenset[tuple[str, str | None]] = frozenset(
    {
        ("llm7_api", "minimax-m2.7"),
        ("llm7_api", "mistral-Nemo-Instruct-2407"),
    }
)
# Perfil LEGACY (decision del usuario 2026-10-02, marca BLANDA): se conserva en
# `ensemble_profiles` por los tests e historico que lo citan por nombre, pero
# queda FUERA de toda seleccion automatica (fallback, smoke/preflight globales,
# `--backend-keys`, mapa backend_key->perfil). Invocarlo por nombre explicito
# sigue funcionando y avisa por stderr con `replaced_by`. Toda ruta que ELIJA
# perfiles por si misma debe pasar por `selectable_profiles`, no por
# `config["ensemble_profiles"]` a pelo: asi una ruta nueva no reabre el hueco.
PROFILE_STATUS_LEGACY = "legacy"


def is_legacy_profile(profile: object) -> bool:
    """True si el perfil declara `status: legacy` (nunca por heuristica de nombre)."""
    return isinstance(profile, dict) and profile.get("status") == PROFILE_STATUS_LEGACY


def selectable_profiles(config: dict) -> dict[str, dict]:
    """Perfiles ELEGIBLES por seleccion automatica: `ensemble_profiles` sin legacy.

    Before: `config` es la config del motor ya cargada.
    During: filtra por `status` (nunca legacy) y por `auto_select` (WOT-2026-222a:
        un perfil PREMIUM puede declarar `auto_select: false` para quedar fuera
        de fallback/seleccion automatica sin dejar de ser invocable por nombre
        explicito via `send_to_profile`; ausencia del campo = True, aditivo).
        Conserva el orden de insercion (del que depende
        `resolve_fallback_backend`).
    After: dict nuevo; no muta `config`. Los validadores que auditan TODOS los
        perfiles (incluido el legacy) siguen leyendo `ensemble_profiles`.
    """
    return {
        name: prof
        for name, prof in (config.get("ensemble_profiles") or {}).items()
        if not is_legacy_profile(prof) and prof.get("auto_select", True)
    }


FAMILY_LEADERS_REL = Path(".agent/runtime/ensemble/backend_family_leaders.json")

PREMISE_CHECK_PREAMBLE = (
    "ROUND 0 - PREMISE CHECK (invariante del dispatcher): ANTES de refinar o "
    "proponer nada, verifica las premisas factuales del material siguiente. "
    "Lista cada premisa falsa, stale o no verificable con su evidencia. Si "
    "todas sostienen, responde PREMISES-OK y nada mas."
)


class DispatchBlockedError(RuntimeError):
    """El privacy_preflight bloqueo el envio (fail-closed)."""


class AgentCheckError(DispatchBlockedError):
    """No se pudo confirmar el agente read-only.

    Es SUBCLASE a proposito: el CLI (`[BLOCKED]`, rc 1), `smoke` y quien
    capture `DispatchBlockedError` siguen igual.
    """


def load_motor_config() -> dict:
    """Config del MOTOR, motor-explicita (M9): ignora AGENT_PROJECT_ROOT."""
    return load_agents_config(project_root=MOTOR_ROOT)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_project_root(raw: str) -> Path:
    """El destino-rol de los artefactos runtime. NUNCA el propio motor."""
    root = Path(raw).resolve()
    if root == MOTOR_ROOT:
        raise ValueError(
            "El dispatcher NUNCA escribe runtime en repo_motor: --project-root "
            "debe apuntar al destino-rol (workspace / repo_destino)"
        )
    return root


def resolve_default_session_id(project_root: Path) -> str | None:
    """session_id POR DEFECTO de un despacho de gobierno (WOT-2026-040g).

    Cierra el hueco de CABLEADO del ticket: `run_loop_round` YA aceptaba y
    propagaba `session_id`, pero el unico modo de poblarlo era que el ejecutor
    recordara pasar `--session-id` en cada ronda; cuatro cierres consecutivos
    dejaron filas con `session_id=None` y el cruce 2.5.i salio SKIP. Este
    resolutor toma el `session_id` de la sesion VIVA del scratch, de modo que
    el despacho lo hereda POR DEFECTO.

    Before: `project_root` es el destino-rol resuelto (nunca el motor).
    During: delega en el DUENO del scratch (`init_session_scratch.
        resolve_current_session_id`, que solo LEE); el import es LAZY para no
        acoplar el dispatcher a la infra de scratch en el arranque del modulo
        ni crear un import cycle.
    After: el `session_id` de la sesion viva mas reciente, o `None` si el
        scratch no existe o esta vacio. FAIL-OPEN declarado: un default ausente
        NO bloquea la ronda -- deja la fila honestamente NO-ATRIBUIBLE
        (`session_id=None`), que el cierre reporta (DoD (d)), nunca la esconde.
    """

    try:
        from scripts.init_session_scratch import resolve_current_session_id
    except ImportError:  # pragma: no cover - scratch no importable
        return None
    return resolve_current_session_id(project_root)


class LevelGateError(DispatchBlockedError):
    """Rechazo estable del gate WOT-2026-221c."""


# WOT-2026-027n: gate de CONTENIDO, acotado a ASIGNACION CON VALOR DE ALTA
# ENTROPIA y a prefijos de credencial inequivocos. NUNCA substring suelto.
#
# POR QUE ACOTADO (medido 2026-07-22, no teorico): un gate por substring
# ('token', 'secret', 'api_key', 'sk-') bloquea bundles REALES del repo que
# citan esos terminos en PROSA TECNICA -- incluido el bundle de gobernanza de
# este mismo ticket, con lo que el vuelo se auto-bloquearia en su propio
# MANAGER_REVIEW. Un gate que bloquea el trabajo legitimo ensena al operador a
# saltarselo, y un gate que se saltan es peor que no tenerlo (anti-patron
# "aplicate tu propia vara", AGENTS.md). Los fixtures versionados de
# tests/fixtures/ensemble_bundles/ fijan ese limite: DEBEN pasar.
#
# RIESGO RESIDUAL DECLARADO (no lo cierra este ticket): de los 7 vectores
# medidos, esto cierra .env clasico, clave privada PEM y tokens con prefijo
# reconocible. SIGUEN SALIENDO: valor sin patron, base64 opaco, PII y rutas de
# maquina. Hoy el riesgo es BAJO porque el AGENTE elige que va en el bundle; se
# dispara cuando lo elija el MODELO (WOT-2026-027m, que declara 027n como
# precondicion dura).
# WOT-2026-027s: renombrado desde `_HIGH_ENTROPY_ASSIGNMENT`. El nombre viejo
# MENTIA: pese a decir "entropia" no mide entropia alguna -- exige un nombre de
# clave RECONOCIBLE (password|api_key|token|secret) y solo entonces un valor de
# >=8 chars. Es un gate por NOMBRE-DE-CLAVE, no por aleatoriedad del valor.
# Conservarlo hacia irrealizable el DoD (e) de aislamiento por capa: la capa 3,
# que si mide entropia de Shannon, colisionaba nominalmente con esta y "quitar
# la capa de entropia" no tenia un referente unico. Simbolo privado: el
# renombrado no toca ninguna firma publica.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?<!\w)(password|passwd|pwd|secret|api[_-]?key|token|"
    r"clave[_-](?:maestra|secreta)|credencial(?:es)?|credential|auth|bearer)"
    r"(?!\w)[ \t]*[:=][ \t]*"
    r"(?:[\"'][^\"'\r\n]{8,}[\"']|"
    r"(?![A-Za-z0-9_]+[.(])[A-Za-z0-9_./+=-]{8,})",
    re.IGNORECASE,
)
_CREDENTIAL_LITERALS = (
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


# WOT-2026-027s CAPA 3: entropia REAL (Shannon), ortogonal a
# `_CREDENTIAL_ASSIGNMENT` (que casa NOMBRES de clave conocidos y no mide nada
# aleatorio). Cierra el vector "valor sin patron" que 027n dejo abierto y
# declaro como riesgo residual.
#
# DEUDA DECLARADA -- DUENO: WOT-2026-041n. El umbral NO esta calibrado contra un
# corpus: los bundles reales vivian en `.agent/runtime/tmp/` (gitignored) y se
# purgaron, hecho ya declarado en el propio plan de vuelo. Elegir un numero "a
# ojo" seria exactamente la "meseta sin medir" que AGENTS.md prohibe. Por eso
# esta capa nace en DETECCION BASICA y deliberadamente CONSERVADORA:
#   - solo mira tokens LARGOS (>=32 chars) y sin espacios, la forma de un
#     secreto opaco en BASE64, no de la prosa. El HEX puro NO lo cubre esta
#     rama (solo tiene 2 clases de caracter y cae en el guardia de abajo): lo
#     cubre la capa 3b `_HEX_SECRET`, anadida en WOT-2026-041q. Hasta ese
#     ticket este comentario decia "base64/hex" y era FALSO;
#   - exige entropia >= 4.0 bits/caracter, que la prosa natural (~2.5-3.5) y los
#     identificadores de codigo no alcanzan, pero base64 aleatorio (~5.5-6.0) si;
#   - exige mezcla de clases de caracter, para no morder un hash hex de commit
#     ni una cadena repetitiva.
# FALSO-POSITIVO RESIDUAL MEDIDO (2026-07-27, contra el REPO REAL -- 481
# ficheros .md/.py, no contra los fixtures de este ticket, que medirian solo a
# si mismos): 6/481 (1.2%) muerden, y los 6 son ficheros de TEST que llevan
# credenciales sinteticas o identificadores CamelCase largos. Prosa, prompts y
# documentacion: 0 mordidos. Ese perfil es ACEPTABLE porque el payload real de
# un envio son bundles de prosa, no la suite. Iteracion previa MEDIDA y
# DESCARTADA: incluir `/ _ -` en el alfabeto daba 6/120 mordidos, todos rutas y
# URLs (`docs/BUS_ARCHITECTURE_WT-2026-210`); una segunda iteracion que exigia
# densidad de digitos bajaba el residual pero DEJABA DE CAZAR base64 real, asi
# que se revirtio: un filtro que no detecta es peor que un falso positivo.
# CRITERIO DE SALIDA de la deuda (WOT-2026-041n): reunir un corpus versionado de
# bundles reales, barrer el umbral contra la SUITE REAL (no contra fixtures
# escritos para el barrido) y publicar AMBOS bordes de la meseta; si la cota
# superior queda abierta, decirlo. Hasta entonces el numero es un DEFAULT
# CONSERVADOR declarado, no un umbral medido.
_ENTROPY_MIN_TOKEN_LEN = 32
_ENTROPY_BITS_THRESHOLD = 4.0
# WOT-2026-041r: alfabeto ampliado a base64URL con `_` y `-`. Sin ellos, un
# token OAuth/JWT estandar SALIA LIMPIO -- vector (B), preexistente desde 027s y
# hallado por dos lentes independientes del bucle L700.
#
# `/` SE QUEDA FUERA A PROPOSITO (medido 2026-07-27, no teorico): incluirlo hace
# que una RUTA entera case como un solo token y reintroduce el falso positivo que
# 027s ya habia medido y descartado -- `docs/BUS_ARCHITECTURE_WT-2026-210`,
# `repos/FDL32/orquestador-de-agentes/rules/branches/main`. Con `/` dentro: 26
# ficheros mordidos y 4 de prosa; sin el: los numeros de abajo. El guardia de
# ETIQUETA no cubre esto, porque solo se aplica a la rama hex, no a esta.
# Consecuencia aceptada: un base64 estandar que use `/` en la posicion justa
# puede partirse en dos tramos; como cada tramo de >=32 chars sigue casando, el
# secreto se caza igual salvo que AMBOS lados queden por debajo del minimo.
#
# COSTE MEDIDO DE ADMITIR `_` y `-` (snapshot 2026-07-27, repo real de 481
# ficheros): 11 mordidos en total -- el MISMO numero que 041q -- y 2 de PROSA,
# frente a 1 en 041q. El fichero que entra es un NOMBRE DE FICHERO con guiones
# bajos (`execution_log_WP-2026-037-to-041`, `DEC-008G-001-vocabulary-...`), que
# es el precio directo e inevitable de aceptar el alfabeto url-safe. A cambio se
# cierra la salida de tokens OAuth/JWT, que ANTES salian limpios. Se acepta: un
# nombre de fichero bloqueado es visible y recuperable; un token de sesion que
# sale, no. CREDITS.md, que era el falso positivo de 041q, YA NO MUERDE gracias
# al guardia de etiqueta.
_OPAQUE_TOKEN = re.compile(rf"[A-Za-z0-9+=_-]{{{_ENTROPY_MIN_TOKEN_LEN},}}")
# WOT-2026-059e: un token seguido de '.' + alfanumerico es un nombre de
# fichero con extension, no un valor de credencial (filtro de contexto de
# la rama de token opaco; la rama HEX tiene el suyo con _CREDENTIAL_LABEL).
_FILE_EXT_AFTER = re.compile(r"\.[A-Za-z0-9]")
# WOT-2026-066p: un identificador de ticket/plan de la casa (prefijo FP, FV,
# WOT, CTL o EXF + fecha/numero + palabras separadas por guion) citado en
# PROSA, sin ruta ni extension, no entra en ninguna de las 2 exenciones de
# arriba y bloqueaba el fan-out entero (medido 2 veces: bucles L731/L733, mas
# un 3er ejemplo real en backlog_inbox/). Censo sobre el corpus real (516
# tokens opacos en *.md del repo): 2 matches, ambos nombres de ficha `FP-`
# reales -- superficie de exencion acotada, no una valvula de escape
# generica. Ancla el TOKEN COMPLETO (^...$), no una subcadena: un secreto
# real que por azar contuviera "WOT-" en medio no debe colarse por esto.
_HOUSE_ID_PATTERN = re.compile(r"^(FP|FV|WOT|CTL|EXF)-[0-9]+(-[A-Za-z0-9]+)*$")
# WOT-2026-253: tres formas: bucle exploratorio, mapeo CLAVE=nombre
# e identificador de lote con fecha; todas casan el token ENTERO.
# Las corta una etiqueta de credencial a la izquierda, en las tres formas.
# Tambien las corta una palabra de _CREDENTIAL_WORDS en la CLAVE del mapeo.
# En el lote, la palabra se busca en cualquier parte, sin distinguir mayusculas.
# Los topes de 12 por trozo del mapeo y 10 letras o etiqueta corta del lote
# dejan pasar nombres normales, pero no un bloque aleatorio.
# LIMITE ACEPTADO: pasa un secreto troceado en minusculas y digitos si imita
# una forma sin nombre de credencial; evita falsos positivos, no fuga deliberada.
# No ensanchar estas formas sin decision del usuario.
_LOOP_NAME_PATTERN = re.compile(r"^EXPLORATORY-[a-z0-9]+(-[a-z0-9]+)+$")
_KEY_NAME_MAPPING_PATTERN = re.compile(
    r"^[A-Z][A-Z0-9_]{0,15}=[a-z0-9]{1,12}(_[a-z0-9]{1,12})*$"
)
_BATCH_ID_PATTERN = re.compile(
    r"^[A-Z]{2,10}[0-9]{0,6}(?:-[a-z]{1,12}){1,2}-20[0-9]{6}(?:-(?:[a-z]{1,10}|[a-z]{1,3}[0-9]{1,3}[a-z]?)){1,4}$"
)
_CREDENTIAL_WORDS = ("KEY", "SECRET", "TOKEN", "PASS", "PWD", "AUTH", "BEARER", "CRED")
# WOT-2026-041q CAPA 3b: el hex puro NO PASA por _OPAQUE_TOKEN + clases.
#
# EL DEFECTO QUE CIERRA (medido 2026-07-27 por un bucle adversarial externo, no
# por la suite de 027s: 4 lentes convergieron en el mismo hueco): un secreto en
# hex -- el formato MAS COMUN de clave API y de hash -- tiene solo DOS clases de
# caracter (letras + digitos), asi que el guardia `classes < 3` lo descartaba
# ANTES de mirar su entropia. Par medido: 'd41d8cd98f00b204e9800998ecf8427e5f1a2b3c'
# ESCAPABA; con esta rama, se caza. El comentario de arriba ya prometia
# "base64/hex" y el codigo solo cubria base64: la promesa era FALSA, que es la
# familia "barrera del alcance" de AGENTS.md.
#
# POR QUE UNA RAMA PROPIA Y NO relajar `classes` a >=2: relajar el guardia
# generico reabre falsos positivos en identificadores CamelCase largos (ya
# medidos en 027s). El hex tiene alfabeto CERRADO, asi que se reconoce por FORMA
# sin tocar el resto de la capa 3.
#
# POR QUE SIN EXCEPCION POR LONGITUD (iteracion MEDIDA Y DESCARTADA, no la
# repitas): excluir las longitudes canonicas de hash (32/40/64) deja el repo real
# en 0 falsos positivos... pero hace ESCAPAR MD5, SHA-1 y SHA-256, que es
# justamente donde caen las claves API hex reales. Compraba silencio a costa de
# la cobertura que esta capa viene a dar.
#
# COSTE DE 041q, SUPERADO POR WOT-2026-041r (se conserva el registro porque el
# razonamiento fue REFUTADO por medicion, y borrarlo perderia la leccion):
# 041q mordia 5 ficheros, 1 de ellos PROSA (CREDITS.md, que cita SHAs de repos
# externos), y justificaba ese falso positivo con una "asimetria de dano":
# bloquear un bundle que cita un SHA seria RECUPERABLE, dejar salir una clave no.
# LA PARTE "RECUPERABLE" RESULTO FALSA: la capa bloqueo el bundle de gobernanza
# de su propio ticket y el operador se recupero OMITIENDO el literal, es decir,
# aprendiendo a evadir el gate en su primer contacto con trabajo legitimo.
# Hoy el hex NO muerde desnudo -- exige etiqueta de credencial (ver abajo) -- y
# CREDITS.md ya no es falso positivo. Sigue siendo cierto lo unico que aquel
# analisis acerto: un SHA-1 y una clave hex de 40 chars son INDISTINGUIBLES por
# forma, y por eso hace falta contexto.
_HEX_SECRET = re.compile(r"(?<![0-9a-zA-Z])[0-9a-fA-F]{32,}(?![0-9a-zA-Z])")
_HEX_BITS_THRESHOLD = 3.0
# WOT-2026-041r: ventana de contexto a la IZQUIERDA del token.
#
# POR QUE EXISTE (medido EN PRODUCCION, no teorico): la capa 3b de 041q decidia
# por FORMA pura y bloqueo el bundle de GOBERNANZA de su propio ticket, por citar
# el hash de ejemplo que documentaba el fix. La reaccion del operador fue OMITIR
# el literal para poder enviarlo -- o sea, la barrera enseno su propia evasion al
# primer contacto con trabajo legitimo. AGENTS.md lo predice: "un gate que se
# saltan es peor que no tenerlo". Una barrera que entrena la evasion se esta
# desactivando sola.
#
# LA SENAL (medida sobre el repo real, 481 ficheros): de los 15 hex que la capa
# 3b mordia, CERO llevaban etiqueta de credencial -- todos eran citas (URLs de
# commit, prosa tecnica, fixtures de test). O sea: exigir etiqueta elimina el
# 100% del falso positivo SIN perder ningun secreto realmente presente.
#
# ASIMETRIA DELIBERADA entre ramas, y por que NO es incoherente:
#   - HEX: exige etiqueta. Un SHA-1 y una clave hex son IDENTICOS en forma
#     (medido en 041q), asi que la forma no puede decidir y el contexto es la
#     unica senal disponible.
#   - BASE64 opaco (>=4.0 bits): NO exige etiqueta. No hay un "SHA base64" que la
#     gente cite en prosa; ese umbral ya da 0 mordidos sobre prosa real, luego
#     pedirle contexto solo debilitaria la deteccion sin ganar nada.
_CREDENTIAL_LABEL = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|pwd|auth|bearer|credential"
    r"|access[_-]?key)\w*\s*[:=]?\s*[\"']?\s*$",
    re.IGNORECASE,
)
_LABEL_WINDOW = 48


def _is_house_shaped_name(token: str, left_context: str) -> bool:
    """Indica si `token` tiene una forma nominal propia de la casa.

    Before: `token` es un candidato opaco y `left_context` es la ventana
        izquierda de contexto ya recortada.
    During: rechaza contexto etiquetado como credencial y compara el token
        completo contra las tres formas estrechas permitidas.
    After: retorna True solo para una forma completa no sospechosa; no lanza.
    """
    if _CREDENTIAL_LABEL.search(left_context):
        return False
    if _LOOP_NAME_PATTERN.fullmatch(token):
        return True
    key_match = _KEY_NAME_MAPPING_PATTERN.fullmatch(token)
    if key_match:
        key = token.split("=", 1)[0].upper()
        return not any(word in key for word in _CREDENTIAL_WORDS)
    if _BATCH_ID_PATTERN.fullmatch(token):
        upper_token = token.upper()
        return not any(word in upper_token for word in _CREDENTIAL_WORDS)
    return False


def _shannon_bits(value: str) -> float:
    """Entropia de Shannon en bits/caracter de `value`.

    Before: `value` es un token no vacio ya extraido del payload.
    During: cuenta frecuencias por caracter y aplica -sum(p*log2(p)). Sin I/O.
    After: retorna los bits por caracter (0.0 para cadena vacia o de un solo
        simbolo repetido). No lanza.
    """
    if not value:
        return 0.0
    total = len(value)
    counts = Counter(value)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _entropy_leak(payload_text: str) -> str | None:
    """Token opaco de alta entropia en el payload, o None si no lo hay.

    CAPA 3 (WOT-2026-027s), ortogonal a `_content_leak`: aquella mira NOMBRES de
    clave conocidos, esta mira la FORMA del valor. Un secreto sin patron
    reconocible (base64 opaco) solo lo ve esta.

    Before: `payload_text` es el material serializado que saldria al backend.
    During: extrae tokens de >=32 chars del alfabeto base64/hex y evalua, para
        cada uno, entropia de Shannon y diversidad de clases de caracter. Un
        token opaco con forma de nombre (ruta, fichero, identificador de la
        casa o las tres formas de WOT-2026-253) no cuenta como fuga. Sin I/O.
    After: retorna una etiqueta describiendo el hallazgo (sin FILTRAR el valor:
        el reason viaja a logs, incluirlo seria fugar el secreto que se intenta
        proteger) o None. No lanza.
    """
    for hex_hit in _HEX_SECRET.finditer(payload_text):
        token = hex_hit.group()
        # La FORMA hex no basta: 'a'*64 es hex valido y tiene entropia 0.00.
        # El umbral es MAS BAJO que el de base64 porque el alfabeto hex solo
        # tiene 16 simbolos: su maximo teorico es 4.0 bits/char (log2(16)), de
        # modo que exigirle 4.0 lo haria inalcanzable. 3.0 deja fuera la cadena
        # repetida y el patron trivial, y admite MD5/SHA/claves reales (medido:
        # 3.56-3.73 bits). Hereda la MISMA deuda de calibracion que el umbral de
        # base64: dueno WOT-2026-041n.
        if _shannon_bits(token) < _HEX_BITS_THRESHOLD:
            continue
        izquierda = payload_text[
            max(0, hex_hit.start() - _LABEL_WINDOW) : hex_hit.start()
        ]
        if not _CREDENTIAL_LABEL.search(izquierda):
            continue
        return (
            f"token hexadecimal opaco de {len(token)} chars "
            "(forma de clave API o hash; WOT-2026-041q)"
        )
    for hit in _OPAQUE_TOKEN.finditer(payload_text):
        token = hit.group()
        classes = sum(
            (
                any(c.islower() for c in token),
                any(c.isupper() for c in token),
                any(c.isdigit() for c in token),
            )
        )
        if classes < 3:
            continue
        bits = _shannon_bits(token)
        if bits >= _ENTROPY_BITS_THRESHOLD:
            # WOT-2026-059e: filtro de CONTEXTO, la asimetria que la ficha
            # documenta contra la rama HEX (que exige _CREDENTIAL_LABEL en su
            # ventana izquierda). Un token que es COMPONENTE DE RUTA
            # (precedido de separador de ruta) o NOMBRE DE FICHERO con
            # extension (seguido de '.' + alfanumerico) es un nombre, no un
            # valor: flaggearlo bloqueo fan-outs publicos legitimos sobre
            # nombres reales del repo ('reports/batch_run_<id>.json',
            # 'queued/<id>.json') y dejo el fan-out en N=0 (bucle L1500).
            # El token PELADO (sin contexto de ruta) sigue bloqueando: es el
            # residual por el que 027s creo esta capa (pines 027s/041r).
            prev_ch = payload_text[hit.start() - 1] if hit.start() > 0 else ""
            after = payload_text[hit.end() : hit.end() + 2]
            if prev_ch in ("/", "\\") or _FILE_EXT_AFTER.match(after):
                continue
            # WOT-2026-066p: identificador de ticket/plan de la casa citado en
            # prosa (sin ruta ni extension, por eso no cae en ninguna de las
            # 2 exenciones de arriba). Misma logica que esas dos: es un
            # NOMBRE, no un valor de credencial.
            if _HOUSE_ID_PATTERN.match(token):
                continue
            izquierda = payload_text[max(0, hit.start() - _LABEL_WINDOW) : hit.start()]
            if _is_house_shaped_name(token, izquierda):
                continue
            return (
                f"token opaco de {len(token)} chars con entropia "
                f"{bits:.2f} bits/char (umbral {_ENTROPY_BITS_THRESHOLD})"
            )
    return None


# WOT-2026-027s CAPA 1: allowlist de LECTURA. Que ficheros pueden ENTRAR al
# payload, decidido ANTES de leer el fichero -- no que contiene, que es lo que
# miran las capas 2 y 3. Es la unica capa que puede cerrar el vector "el MODELO
# elige el fichero" (WOT-2026-027m): las otras dos solo ven el texto una vez ya
# se leyo, y un fichero fuera de la allowlist no debe llegar siquiera a leerse.
#
# ESTADO MEDIDO 2026-07-27: `ensemble_private_roots` esta VACIA en el motor y
# AUSENTE en el destino. La capa por-RUTA que figura como existente NO PROTEGE
# NADA hoy; esta capa 1 no hereda esa cobertura inexistente.
#
# Config: clave ADITIVA `ensemble_payload_allowlist` en el agents.json del
# MOTOR, leida via `load_motor_config` (motor-explicita, ignora
# AGENT_PROJECT_ROOT por el contrato M9). Lista VACIA o AUSENTE = allowlist
# DESACTIVADA (retrocompatible: el pipeline de hoy sigue funcionando). Con
# entradas, se vuelve fail-closed.
def payload_read_allowed(
    payload_path: Path,
    allowlist: list[str],
    motor_root: Path | None = None,
) -> tuple[bool, str]:
    """Decide si `payload_path` puede leerse como payload de un envio.

    Before: `payload_path` es la ruta cruda pedida por el CLI (puede no
        existir); `allowlist` son prefijos de ruta RELATIVOS al motor,
        tal cual vienen de `ensemble_payload_allowlist`.
    During: resuelve la ruta (siguiendo symlinks, para que un enlace no
        sortee la barrera) y comprueba contencion bajo alguna raiz de la
        allowlist. Sin leer el CONTENIDO del fichero: la decision es por
        RUTA y ocurre ANTES de cualquier lectura.
    After: retorna (allowed, reason). Allowlist vacia/ausente -> (True,
        motivo nombrado) para preservar el comportamiento actual; con
        entradas, todo lo que no este contenido -> (False, motivo). No
        lanza: el caller decide (el CLI lo convierte en DispatchBlockedError).
    """
    if not allowlist:
        return True, "allowlist de payload no configurada (capa 1 inactiva)"
    root = (motor_root or MOTOR_ROOT).resolve()
    try:
        resolved = payload_path.resolve()
    except (OSError, ValueError):
        return False, f"ruta de payload irresoluble: {payload_path}"
    for entry in allowlist:
        if not entry:
            continue
        candidate = Path(entry)
        base = candidate if candidate.is_absolute() else root / candidate
        try:
            base = base.resolve()
        except (OSError, ValueError):
            continue
        if resolved == base or base in resolved.parents:
            return True, f"payload bajo raiz permitida: {entry}"
    return False, (
        f"payload fuera de ensemble_payload_allowlist: {resolved} no esta bajo "
        f"ninguna de {allowlist}"
    )


def _content_leak(payload_text: str) -> str | None:
    """Nombre del patron de credencial detectado, o None si el payload esta limpio.

    Before: `payload_text` es el material serializado que saldria hacia el
        backend. No se asume ningun encoding ni tamano.
    During: casa (1) asignacion con nombre de clave de credencial, separador
        `:` o `=`, y valor quoted o unquoted de >=8 chars, y (2) los prefijos
        de credencial inequivocos. Ambos exigen un VALOR, de modo que la
        mencion en prosa del nombre de la clave no dispara.
    After: retorna la etiqueta del patron (para el `reason` del caller) o None.
        No lanza: el caller decide el veredicto.
    """
    if _CREDENTIAL_ASSIGNMENT.search(payload_text):
        return "asignacion a nombre de clave de credencial"
    for pattern in _CREDENTIAL_LITERALS:
        if pattern.search(payload_text):
            return f"literal de credencial ({pattern.pattern})"
    entropy = _entropy_leak(payload_text)
    if entropy is not None:
        return entropy
    return None


def privacy_preflight(
    payload_text: str,
    sensitivity: str | None,
    backend_cfg: dict,
    private_roots: list[str],
) -> tuple[bool, str]:
    """Barrera portable (CI/headless) contra fuga de contenido privado.

    Before: `payload_text` es el material serializado que saldria hacia el
        backend; `sensitivity` viene del caller (CLI) o del perfil; AUSENTE
        se trata como `private` (fail-closed); `backend_cfg` es la entrada de
        `backends` (con `trusted` opcional, ausente = false).
    During: un backend `trusted: true` pasa siempre. Para el resto: bloquea
        si la sensibilidad no es `public`; en la rama `public` bloquea ademas
        si el payload nombra una raiz de `ensemble_private_roots` (filtro por
        RUTA) o si contiene una credencial (filtro por CONTENIDO, WOT-2026-027n:
        `_content_leak`, acotado a asignacion con valor de alta entropia y a
        prefijos inequivocos -- la mencion en prosa NO dispara).
    After: retorna (allowed, reason). El caller DEBE abortar el envio si
        allowed es False; `send_to_profile` lo hace lanzando
        DispatchBlockedError ANTES de tocar red (mutation: sin este paso,
        el payload sale).
    """
    if backend_cfg.get("trusted") is True:
        return True, "backend trusted:true"
    effective = sensitivity or "private"
    if effective != "public":
        return False, (f"data_sensitivity={effective} hacia backend sin trusted:true")
    for root in private_roots or []:
        if root and root in payload_text:
            return False, f"payload contiene raiz privada declarada: {root}"
    leak = _content_leak(payload_text)
    if leak is not None:
        return False, f"payload contiene contenido sensible: {leak}"
    return True, "payload public sin raices privadas ni contenido sensible"


# WOT-2026-029f: api.nan.builders vive tras Cloudflare, que rechaza la firma
# por defecto de urllib (Python-urllib/3.x -> HTTP 403, body "error code: 1010")
# ANTES de evaluar la auth; con un UA explicito la MISMA clave devuelve 200
# (par medido 2026-07-18: "orquestador-ensemble/1.0" -> 200;
# "Python-urllib/3.12" -> 403/1010). Sin esta cabecera, todo el canal nan_api
# muere en el WAF y el 403 se confunde con clave invalida.
ENSEMBLE_USER_AGENT = "orquestador-ensemble/1.0"

# WOT-2026-041a: el motor es un repo PUBLICO y `_transport_api` construye un
# Request con "Authorization: Bearer <key>". Si urlopen levanta HTTPError, el
# objeto crudo llega a los callers, que hacen `f"{type(exc).__name__}: {exc}"`
# (:575) o lo imprimen a stderr (:1173). MEDIDO 2026-07-24 (probe propio, NO
# heredado): `str(HTTPError)` NO contiene la key, pero `err.headers` SI (True) y
# `repr(req.header_items())` SI (True). Por eso el saneado NO consiste en
# reformatear el mensaje: consiste en no dejar salir el objeto crudo NI por
# __cause__/__context__.
#
# LIMITE DECLARADO (no lo cierra este ticket, medido bajo mutation): la local
# `api_key` de `_transport_api` sigue conteniendo la clave -- es necesaria para
# construir el Request--, asi que un reporter de terceros que vuelque
# `locals()` de los frames la vera. Cerrarlo exige no tener la clave en una
# local, que es otra superficie. Tampoco cubre la key en el CUERPO que devuelva
# el backend ni en query params de la URL.
REDACTED_MARKER = "***REDACTED***"


class TransportError(RuntimeError):
    """Error de transporte SANEADO: nunca referencia al HTTPError/Request crudo.

    Before: se construye solo desde `_transport_api` al capturar un fallo de
    `urlopen`, con la api_key en mano para poder redactarla.
    During: copia status/code y el cuerpo diagnostico ya redactado; no guarda
    referencia al objeto original ni a sus headers.
    After: `str()`, `repr()`, `.args` y el traceback quedan libres de la clave.
    Se levanta FUERA del bloque `except` (ver `_transport_api`) para que ni
    __cause__ ni __context__ apunten al HTTPError crudo.
    """

    def __init__(self, message: str, *, status: int | None, body: str | None) -> None:
        super().__init__(message)
        self.status = status
        self.code = status  # alias: HTTPError expone ambos
        self.body = body


class BackendTimeoutError(RuntimeError):
    """El CLI de un backend `agent` no respondio dentro de su `timeout_s` interno.

    Before: se levanta SOLO desde `_transport_agent` tras `subprocess.TimeoutExpired`
        y despues de INTENTAR matar el arbol de procesos del hijo.
    During: es un `RuntimeError` (WOT-2026-152s-2): todo `except RuntimeError` y todo
        caller Python que ya lo capturaba sigue funcionando igual. La subclase solo
        deja que `run_loop_round` y `_cmd_loop_round` lo distingan de un fallo
        inesperado cualquiera.
    After: `run_loop_round` lo registra como fila `timeout:` (no `unexpected:`) y
        `_cmd_loop_round` sale con `EXIT_WATCHDOG_TIMEOUT`. El mensaje NO afirma
        que el arbol haya muerto: aqui no hay `poll()` que lo confirme.
    """


def _redact_secret(text: str, secret: str | None) -> str:
    """Sustituye la clave por REDACTED_MARKER. Sin clave, devuelve el texto tal cual."""
    if not secret:
        return text
    return text.replace(secret, REDACTED_MARKER)


def _sanitized_transport_error(exc: Exception, api_key: str | None) -> TransportError:
    """Convierte un fallo de urlopen en un TransportError sin secretos.

    Preserva status/code y el cuerpo diagnostico (redactado) para no romper el
    diagnostico de cuota/429 de WOT-2026-027g: silenciar el error tambien es un
    fallo, no solo filtrarlo.
    """
    status = getattr(exc, "code", None)
    body: str | None = None
    read = getattr(exc, "read", None)
    if callable(read):
        try:
            raw = read()
        except Exception:  # cuerpo ilegible: no es motivo para perder el status
            raw = None
        if raw:
            body = _redact_secret(
                raw.decode("utf-8", errors="replace")
                if isinstance(raw, bytes)
                else str(raw),
                api_key,
            )
    reason = _redact_secret(str(getattr(exc, "reason", "") or ""), api_key)
    detail = _redact_secret(str(exc), api_key)
    parts = [type(exc).__name__]
    if status is not None:
        parts.append(f"HTTP {status}")
    if detail:
        parts.append(detail)
    if reason and reason not in detail:
        parts.append(reason)
    if body:
        parts.append(f"body={body}")
    return TransportError(" | ".join(parts), status=status, body=body)


_SSE_CONTENT_TYPE = "text/event-stream"

# WOT-2026-063d: misma forma que `_LENS_SCOPE_KEY` (WOT-2026-042v) -- clave
# privada sellada sobre el `profile` MUTABLE para que `_record_round` la lea
# sin cambiar la firma de `_transport_api` ni del transporte en si.
_SSE_ROUTE_KEY = "_sse_route_effective"


def _response_is_sse(resp) -> bool:
    """I6: discrimina la ruta de consumo por Content-Type, no por fe.

    Before: `resp` es lo que devuelve `urlopen`: un HTTPResponse real en
        produccion; en los fixtures pineados de :1343/:1608/:1768 es un objeto
        SIN atributo `headers` que representa cuerpos NO-SSE.
    During: lee `Content-Type` solo si el objeto expone `headers` con `get()`;
        sin headers no hay forma de afirmar streaming, y adivinarlo caeria al
        lado equivocado del contrato (leer como hoy es la via conservadora).
    After: True solo si la cabecera contiene `text/event-stream` (flexible
        ante `; charset=...`). No lanza nunca.
    """
    headers = getattr(resp, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return False
    try:
        content_type = getter("Content-Type", "") or ""
    except Exception:  # cabecera ilegible: consumir como HOY, no improvisar
        return False
    return _SSE_CONTENT_TYPE in str(content_type).lower()


def _sse_lines(resp, deadline: float, api_key: str | None) -> Iterator[str]:
    """Cede lineas ya decodificadas del stream, con deadline TOTAL (I2).

    Before: `resp` es una respuesta ya discriminada como SSE
        (`_response_is_sse`); `deadline` es un instante absoluto de
        `time.monotonic()`; `api_key` es solo para el saneado (I5).
    During: una lectura DIMENSIONADA por linea (`readline()`, nunca un `read()`
        sin tamano: con goteo sin EOF esa llamada nunca vuelve y no habria
        ninguna iteracion donde evaluar el deadline). Entre lectura y lectura
        se comprueba el deadline TOTAL (medido: el timeout de `urlopen` es
        POR-LECTURA: un timeout=3 completo 6.0 s de goteo).
    After: cede cada linea sin su terminador. Fallos: socket en silencio o
        roto -> TransportError con el patron I5 (saneado construido en el
        `except`, levantado despues, fuera del bloque); EOF ->
        TransportError (fracaso fail-closed: sin centinela NO hay ronda, y el
        parcial lo descarta el caller); deadline vencido -> TransportError.
    """
    while True:
        if time.monotonic() >= deadline:
            raise TransportError(
                "deadline: el presupuesto total del stream SSE se agoto antes "
                "del centinela [DONE] (parcial descartado)",
                status=None,
                body=None,
            )
        try:
            raw_line = resp.readline()
        except Exception as exc:  # silencio de socket, reset u otro fallo de I/O
            stalled = _sanitized_transport_error(exc, api_key)
        else:
            stalled = None
        if stalled is not None:
            raise stalled
        if not raw_line:
            raise TransportError(
                "EOF: el stream SSE termino sin el centinela [DONE] "
                "(parcial descartado, la ronda no se da por exitosa)",
                status=None,
                body=None,
            )
        yield raw_line.decode("utf-8", errors="replace").rstrip("\r\n")


def _sse_events(resp, deadline: float, api_key: str | None) -> Iterator[str]:
    """Cede el payload `data` unido de cada evento SSE COMPLETO (I1, framing).

    Before: como `_sse_lines`.
    During: una linea en blanco cierra un evento; el buffer de lineas del
        evento sobrevive a los cortes de chunk porque quien lee es el
        generador de lineas (I1): el centinela NUNCA se reconoce por substring
        del acumulado. Comentarios (`: ping`) y eventos vacios se ignoran; los
        campos `event:`, `id:` y `retry:` no deciden completitud.
    After: solo payloads de evento cerrado; ningun fallo de lectura se
        convierte en texto: los que hay suben desde `_sse_lines`.
    """
    data_lines: list[str] = []
    for line in _sse_lines(resp, deadline, api_key):
        if line == "":
            if data_lines:
                yield "\n".join(data_lines)
                data_lines = []
            continue
        if line.startswith(":"):
            continue  # comentario / keep-alive: no es payload
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())


def _collect_sse_content(
    resp, deadline: float, api_key: str | None, *, allow_reasoning: bool = False
) -> str:
    """Consume un stream SSE acumulando `delta.content` hasta el centinela.

    Before: `resp` SSE, `deadline` absoluto, `api_key` para saneado.
        `allow_reasoning` (WOT-2026-086h) es opt-in de la ruta SMOKE: cuando
        es True y no hubo `content`, la deliberacion `reasoning_content` se
        devuelve con el prefijo `_REASONING_ONLY_MARKER` en vez de fallar.
    During: recorre `_sse_events`; tras el centinela [DONE] NO se lee ni se
        parsea nada mas (I1: es la unica ruta de exito; basura posterior al
        centinela no puede tumbar una ronda completa). Un `data:` con JSON
        malformado ANTES del centinela es error de PARSEO, no de transporte
        (I4, frontera heredada de :1768): se propaga `JSONDecodeError` con su
        `doc` ya redactado (I5) y levantado FUERA del `except` para que ni
        `__cause__` ni `__context__` arrastren el crudo con la key.
    After: retorna el contenido acumulado. Default (`allow_reasoning=False`,
        ruta de gobierno/loop-round): si llego el centinela con content
        vacio, FALLO EXPLICITO `empty_content_despite_sentinel` (I3) -- nunca
        una ronda "exitosa" de 0 chars y nunca fallback a `reasoning_content`
        (devolveria deliberacion cruda sin nonce ni formato). Con
        `allow_reasoning=True` y reasoning presente, retorna el marcador +
        deliberacion (el caller smoke lo clasifica `ok_razonador`). Con
        cualquier fallo de framing/deadline/socket no devuelve parcial: lanza.
    """
    parts: list[str] = []
    reasoning_parts: list[str] = []
    for event_data in _sse_events(resp, deadline, api_key):
        if event_data.strip() == "[DONE]":
            break
        payload, parse_failure = _parse_sse_event(event_data, api_key)
        if parse_failure is not None:
            raise parse_failure
        _accumulate_sse_deltas(payload, parts, reasoning_parts, allow_reasoning)
    content = "".join(parts)
    if content:
        return content
    # WOT-2026-086h: un razonador que agota su presupuesto pensando y emite
    # `reasoning_content` sin `content` SI respondio (falso negativo medido:
    # hoy queda marcado no-vivo/unknown). En la ruta smoke opt-in se devuelve
    # con marcador para clasificarlo `ok_razonador`; el default conserva el
    # fallo explicito de abajo (lo pina
    # test_063c_content_vacio_con_centinela_es_fallo_explicito).
    if allow_reasoning:
        reasoning = "".join(reasoning_parts)
        if reasoning:
            return _REASONING_ONLY_MARKER + reasoning
    raise TransportError(
        "empty_content_despite_sentinel: el stream SSE cerro con centinela "
        "y content vacio (no se devuelve una ronda de 0 chars, ni "
        "deliberacion de reasoning_content como veredicto)",
        status=None,
        body=None,
    )


def _parse_sse_event(
    event_data: str, api_key: str | None
) -> tuple[dict | None, json.JSONDecodeError | None]:
    """Parsea un payload SSE; retorna `(payload, fallo)` SIN levantar.

    El fallo se CONSTRUYE aqui (con `doc` ya redactado, I5) pero se levanta
    FUERA, en `_collect_sse_content`: el interprete reasigna `__context__` al
    ejecutar el `raise` DENTRO del `except`, y ahi volveria el crudo con la
    key (lo pina test_063c_sanea_la_key_ante_chunk_malformado).

    WOT-2026-063e (I4): `json.loads` acepta cualquier JSON valido, no solo
    objetos -- `"null"`, `"42"`, `'"texto"'`, `"[]"` decodifican sin error.
    Un payload que no es un `dict` es una FORMA erronea, no un fallo de
    PARSEO JSON; sin esta guarda, `_accumulate_sse_deltas` (que asume dict)
    revienta con `AttributeError`, que `_transport_api` funde en
    `TransportError` -- la fusion de tipos que I4 prohibe. Se reporta como
    `JSONDecodeError` (mismo tipo que un parseo roto) porque ambos son
    errores de FORMA del cuerpo, no de transporte; el mensaje declara la
    forma real recibida para no perder la evidencia.
    """
    try:
        payload = json.loads(event_data)
    except json.JSONDecodeError as exc:
        return None, json.JSONDecodeError(
            exc.msg, _redact_secret(exc.doc, api_key), exc.pos
        )
    if not isinstance(payload, dict):
        redacted = _redact_secret(event_data, api_key)
        return None, json.JSONDecodeError(
            f"payload SSE valido pero no es un objeto (tipo real: "
            f"{type(payload).__name__})",
            redacted,
            0,
        )
    return payload, None


def _accumulate_sse_deltas(
    payload: dict, parts: list[str], reasoning_parts: list[str], allow_reasoning: bool
) -> None:
    """Acumula `delta.content` (siempre) y `delta.reasoning_content` (opt-in)."""
    for choice in payload.get("choices") or []:
        delta = choice.get("delta") or {}
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            parts.append(piece)
        if allow_reasoning:
            rpiece = delta.get("reasoning_content")
            if isinstance(rpiece, str) and rpiece:
                reasoning_parts.append(rpiece)


_API_MAX_TOKENS = 8192

# Anthropic's native API is NOT OpenAI-compatible. It uses `/v1/messages`,
# `x-api-key` + `anthropic-version` headers, and a different SSE event shape.
_ANTHROPIC_API_VERSION = "2023-06-01"
_ANTHROPIC_ALLOWED_HOSTS = frozenset({"api.anthropic.com"})


def _validate_anthropic_url(url: str) -> None:
    """Rechaza esquemas u hosts no permitidos para la clave de Anthropic."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise TransportError(
            f"anthropic_transport: esquema no permitido '{parsed.scheme}'",
            status=None,
            body=None,
        )
    if parsed.hostname not in _ANTHROPIC_ALLOWED_HOSTS:
        raise TransportError(
            f"anthropic_transport: host no permitido '{parsed.hostname}'",
            status=None,
            body=None,
        )


def _is_anthropic(profile: dict, backend_cfg: dict | None = None) -> bool:
    """True si el perfil habla la API NATIVA de Anthropic (/v1/messages).

    Prioridad: `protocol == "anthropic_messages"` (campo explicito, fuente
    de verdad); despues `backend == "anthropic_api"`; el host de
    `api_base_url` es solo un ultimo recurso de compatibilidad.
    """
    cfg = backend_cfg or {}
    if cfg.get("protocol") == "anthropic_messages":
        return True
    if profile.get("protocol") == "anthropic_messages":
        return True
    if profile.get("backend") == "anthropic_api":
        return True
    url = profile.get("api_base_url") or ""
    if backend_cfg:
        url = backend_cfg.get("api_base_url") or url
    return "api.anthropic.com" in url


def _anthropic_messages_url(profile: dict) -> str:
    """Deriva `/v1/messages` del `api_base_url` del perfil."""
    base = (profile.get("api_base_url") or "https://api.anthropic.com").rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1/messages"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return f"{base}/v1/messages"


def _collect_anthropic_sse_content(  # noqa: C901
    resp, deadline: float, api_key: str | None
) -> str:
    """Consume el stream SSE nativo de Anthropic hasta `message_stop`.

    Anthropic no envia `[DONE]`: el cierre logico es el evento
    `message_stop`. Los deltas de texto llegan en `content_block_delta`
    con `delta.type == "text_delta"`. Un `event: error` se propaga como
    `TransportError`; un stream truncado (EOF antes de `message_stop`)
    falla cerrado, nunca se devuelve texto parcial como exito.
    """
    parts: list[str] = []
    saw_message_stop = False
    for event_data in _sse_events(resp, deadline, api_key):
        payload, parse_failure = _parse_sse_event(event_data, api_key)
        if parse_failure is not None:
            raise parse_failure
        etype = payload.get("type")
        if etype == "content_block_delta":
            delta = payload.get("delta") or {}
            if delta.get("type") == "text_delta":
                piece = delta.get("text")
                if isinstance(piece, str) and piece:
                    parts.append(piece)
        elif etype == "content_block_start":
            block = payload.get("content_block") or {}
            if block.get("type") == "text":
                piece = block.get("text")
                if isinstance(piece, str) and piece:
                    parts.append(piece)
        elif etype == "error":
            err = payload.get("error") or {}
            raise TransportError(
                "anthropic_sse_error: "
                f"{err.get('type', 'unknown')}: {err.get('message', '')}".strip(),
                status=None,
                body=None,
            )
        elif etype == "message_stop":
            saw_message_stop = True
            break
    if not saw_message_stop:
        raise TransportError(
            "incomplete_stream: el stream Anthropic cerro sin `message_stop` "
            "(respuesta parcial descartada)",
            status=None,
            body=None,
        )
    content = "".join(parts)
    if not content:
        raise TransportError(
            "empty_content_despite_message_stop: el stream Anthropic cerro con "
            "`message_stop` y content vacio",
            status=None,
            body=None,
        )
    return content


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Rechaza redirects: la clave nunca debe viajar a otro host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_no_redirect(req, *, timeout):
    """Abre una peticion HTTP sin seguir redirecciones.

    Before: ``req`` es una peticion preparada con credenciales y ``timeout``
        es el limite de transporte seleccionado por el caller.
    During: construye un opener local con ``_NoRedirect`` y delega la apertura
        sin permitir que urllib envie la peticion a una URL de Location.
    After: devuelve la respuesta del proveedor o propaga el fallo para que el
        caller aplique su saneamiento de transporte existente.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(req, timeout=timeout)


def _read_hkcu_api_key(
    key_env: str, *, winreg_module: object | None = None
) -> str | None:
    """Lee ``key_env`` de ``HKCU\\Environment`` en Windows (d-08).

    Before: ``key_env`` es el nombre de una variable de entorno, no su valor;
        ``winreg_module`` permite inyectar un doble hermetico en tests.
    During: fuera de Windows o sin referencia de registro devuelve ``None``;
        en Windows abre ``HKEY_CURRENT_USER\\Environment`` en solo lectura y
        convierte cualquier ``OSError`` en un resultado fail-closed.
    After: devuelve un valor no vacio o ``None``; nunca imprime ni persiste la
        clave leida.
    """
    module_winreg = winreg_module if winreg_module is not None else winreg
    if module_winreg is None:
        return None
    try:
        with module_winreg.OpenKey(
            module_winreg.HKEY_CURRENT_USER, "Environment"
        ) as hkey:
            value, _ = module_winreg.QueryValueEx(hkey, key_env)
    except OSError:
        return None
    return value or None


def _resolve_api_key(key_env: str) -> str | None:
    """Resuelve ``key_env`` desde el proceso y despues desde HKCU.

    Before: ``key_env`` es el nombre de la variable ``api_key_env``.
    During: consulta primero ``os.environ`` y solo si esta vacia usa el
        fallback Windows de ``_read_hkcu_api_key``.
    After: devuelve la clave o ``None``; el caller conserva la politica de
        lanzar ``RuntimeError`` cuando falta autenticacion.
    """
    value = os.environ.get(key_env)
    if value:
        return value
    return _read_hkcu_api_key(key_env)


def _transport_anthropic(  # noqa: C901
    profile: dict, backend_cfg: dict, messages: list[dict], timeout: int
) -> str:
    """POST /v1/messages (API nativa de Anthropic) con auth x-api-key."""
    key_env = profile["api_key_env"]
    api_key = _resolve_api_key(key_env)
    if not api_key:
        raise RuntimeError(
            f"auth por-invocacion: la variable {key_env} no esta en el entorno"
        )
    max_tokens = backend_cfg.get("max_tokens") or _API_MAX_TOKENS
    system_text: str | None = None
    chat_messages: list[dict] = []
    for msg in messages:
        if msg.get("role") == "system":
            system_text = (system_text + "\n\n" if system_text else "") + str(
                msg.get("content", "")
            )
        else:
            chat_messages.append(msg)
    body_dict: dict = {
        "model": profile.get("model"),
        "messages": chat_messages,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if system_text:
        body_dict["system"] = system_text
    body = json.dumps(body_dict).encode("utf-8")
    url = _anthropic_messages_url(profile)
    _validate_anthropic_url(url)
    req = urllib.request.Request(  # noqa: S310 -- https exigido por el validador
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_API_VERSION,
            "User-Agent": ENSEMBLE_USER_AGENT,
        },
        method="POST",
    )
    sanitized: TransportError | None = None
    raw_body: bytes | None = None
    streamed: str | None = None
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            if _response_is_sse(resp):
                profile[_SSE_ROUTE_KEY] = "sse"
                streamed = _collect_anthropic_sse_content(resp, deadline, api_key)
            else:
                profile[_SSE_ROUTE_KEY] = "no-sse"
                raw_body = resp.read()
    except (TransportError, json.JSONDecodeError):
        raise
    except Exception as exc:
        sanitized = _sanitized_transport_error(exc, api_key)
    if sanitized is not None:
        raise sanitized
    if streamed is not None:
        return streamed
    data = json.loads(raw_body.decode("utf-8"))
    parts: list[str] = []
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    content = "".join(parts)
    if not content:
        raise TransportError(
            "empty_content: la respuesta de Anthropic no trajo bloques de texto",
            status=None,
            body=None,
        )
    return content


def _transport_api(
    profile: dict, backend_cfg: dict, messages: list[dict], timeout: int
) -> str:
    """POST chat-completions con auth por-invocacion (env var de api_key_env).

    WOT-2026-063c: pide `stream: true` y consume la respuesta como SSE. Causa
    raiz medida: Cloudflare corta con 524 (~100 s) un POST que no emite bytes
    -- 106 fallos en el scorecard -- mientras el modelo si podia responder
    (mismo bundle: 2414 chars en 148 s con stream, primer chunk a 4.3 s).
    Con SSE los bytes fluyen desde el primer delta y el proxy nunca ve
    silencio. La aditividad es segura solo con I6: una respuesta que NO se
    anuncia `text/event-stream` (backend que ignora `stream`, o los fixtures
    pineados) se lee y parsea EXACTAMENTE como antes. No hay flag por perfil
    ni fallback runtime a no-stream: un flag dejaria el 524 como default
    silencioso del proximo perfil.

    `max_tokens` (medido 2026-09-28): el body no lo llevaba, y un modelo con
    razonamiento interno (p.ej. mimo-v2.6-flash) puede agotar su presupuesto
    de salida DENTRO del `reasoning_content` antes de emitir `content`, sin
    limite del lado del cliente -- coincide con varios `empty_content_despite_
    sentinel` del scorecard. `_API_MAX_TOKENS` acota la respuesta sin
    silenciar el error: si el modelo sigue sin producir `content` dentro de
    ese presupuesto, `_collect_sse_content`/el parser no-SSE siguen fallando
    igual de explicito que antes (I6, sin cambiar esa rama).

    WOT-2026-086h (aditivo): `backend_cfg` puede declarar `max_tokens` (ruta
    smoke rapida, `--max-tokens 64`); ausente = `_API_MAX_TOKENS` historico.
    `backend_cfg["_allow_reasoning_content"]` activa la ruta opt-in de
    `ok_razonador` (el razonador que emite reasoning sin content). Ambos son
    LECTURAS del dict copiado que el llamador smoke inyecta; el default de
    `loop-round` (backend_cfg sin esas claves) no cambia.
    """
    if _is_anthropic(profile, backend_cfg):
        return _transport_anthropic(profile, backend_cfg, messages, timeout)
    key_env = profile["api_key_env"]
    api_key = _resolve_api_key(key_env)
    if not api_key:
        raise RuntimeError(
            f"auth por-invocacion: la variable {key_env} no esta en el entorno"
        )
    max_tokens = backend_cfg.get("max_tokens") or _API_MAX_TOKENS
    allow_reasoning = bool(backend_cfg.get("_allow_reasoning_content"))
    body = json.dumps(
        {
            "model": profile.get("model"),
            "messages": messages,
            "temperature": 0,
            "stream": True,
            "max_tokens": max_tokens,
        }
    ).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 -- https exigido por el validador
        profile["api_base_url"],
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": ENSEMBLE_USER_AGENT,
        },
        method="POST",
    )
    # WOT-2026-041a: el saneado se CONSTRUYE dentro del except pero se LEVANTA
    # fuera. Motivo medido: `raise ... from None` limpia __cause__, pero el
    # interprete reasigna __context__ al ejecutar el `raise` DENTRO del except,
    # y ahi vuelve a quedar el HTTPError crudo con sus headers (la asercion (d)
    # de la mutation lo caza). Levantarlo fuera deja ambos encadenamientos en
    # None. `req` tampoco se referencia nunca: repr(req) filtra la key. El
    # mismo patron rige dentro del parser SSE (I5, extendido por WOT-2026-063c).
    #
    # El try envuelve SOLO el urlopen y la lectura de la respuesta, NO el
    # json.loads del cuerpo NO-SSE: una respuesta 200 con cuerpo malformado es
    # un error de PARSEO, no de transporte, y convertirlo en TransportError con
    # status=None borraria el tipo original (JSONDecodeError) que un caller
    # podria estar discriminando. Hallazgo de dos lentes del MANAGER_REVIEW,
    # confirmado midiendo: antes de acotarlo, un 200 con cuerpo no-JSON salia
    # como "TransportError | JSONDecodeError ... status=None". Por eso la ruta
    # SSE tampoco los funde: `_collect_sse_content` Levanta JSONDecodeError
    # (parseo) o TransportError (transporte) ya saneados, y ambos pasan a
    # traves de este except sin re-envolverse (I4).
    sanitized: TransportError | None = None
    raw_body: bytes | None = None
    streamed: str | None = None
    # I2: deadline TOTAL del stream. `timeout` es el MISMO valor que resuelve
    # :1212 en send_to_profile -- ningun default nuevo aqui (seria cambiar
    # politica dentro de un fix de transporte). Solo gobernado en la ruta SSE:
    # la lectura unica del no-SSE queda protegida por el timeout de socket,
    # exactamente como hoy.
    deadline = time.monotonic() + timeout
    try:
        with _open_no_redirect(req, timeout=timeout) as resp:
            if _response_is_sse(resp):
                profile[_SSE_ROUTE_KEY] = "sse"
                streamed = _collect_sse_content(
                    resp, deadline, api_key, allow_reasoning=allow_reasoning
                )
            else:
                profile[_SSE_ROUTE_KEY] = "no-sse"
                raw_body = resp.read()
    except (TransportError, json.JSONDecodeError):
        raise
    except Exception as exc:
        sanitized = _sanitized_transport_error(exc, api_key)
    if sanitized is not None:
        raise sanitized
    if streamed is not None:
        return streamed
    data = json.loads(raw_body.decode("utf-8"))
    message = data["choices"][0]["message"]
    # WOT-2026-086h: misma ruta opt-in que el SSE, para un 200 no-stream que
    # devuelve reasoning sin content. Con `content` ausente Y sin reasoning,
    # se conserva el KeyError historico (no se silencia).
    if (
        allow_reasoning
        and not message.get("content")
        and message.get("reasoning_content")
    ):
        return _REASONING_ONLY_MARKER + message["reasoning_content"]
    return message["content"]


def _kill_process_tree(pid: int) -> None:
    """Mata el ARBOL completo del proceso (Windows: taskkill /T /F).

    Motivo (medido 2026-07-16, smoke real): `codex exec` via shim .cmd spawnea
    node.exe que HEREDA los pipes; el timeout de subprocess.run mata solo al
    hijo directo y el communicate() posterior BLOQUEA para siempre esperando
    el EOF del pipe retenido por el descendiente superviviente. Sin kill de
    arbol, un backend colgado congela el smoke/piloto entero.
    """
    if os.name == "nt":
        taskkill = (
            Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
            / "System32"
            / "taskkill.exe"
        )
        subprocess.run(
            [str(taskkill), "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=30,
            shell=False,
        )
    else:  # pragma: no cover -- rama no-Windows
        import contextlib
        import signal

        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


# WOT-2026-048g: marca que `_transport_agent` antepone cuando el CLI sale con
# rc != 0. `_record_round` la reconoce y registra la fila como `no-aportacion`
# con `failure_mode`, en vez de contarla como intervencion valida.
_TRANSPORT_FAILED_PREFIX = "[transport-failed] "

# WOT-2026-086d: cola de STDERR que acompana a un rc != 0 del canal `agent`.
# Codex escribe ahi la causa ("You've hit your usage limit ... try again at
# HH:MM") con stdout vacio: sin esta cola la fila solo decia `rc=1`. Acotada
# para no inflar la fila con un volcado entero.
_AGENT_STDERR_TAIL_CHARS = 600
_STDERR_MARKER = "[stderr] "

# WOT-2026-086d: codigo de salida de `loop-round` cuando la ronda no aporto
# (transporte fallido o respuesta vacia). 1 y 2 ya significan [BLOCKED] y
# [ERROR] en `main`; 3 dice "la ronda corrio, se registro, y no vale".
EXIT_NO_CONTRIBUTION = 3

# WOT-2026-046d: codigo de salida de la rama de ENTRADA INVALIDA (un
# `ValueError`, p.ej. `--task-type` desconocido o un `--commit-sha` que no
# resuelve). Un ValueError NO es un veto de politica: `DispatchBlockedError`
# (la barrera que bloquea A PROPOSITO) conserva `[BLOCKED]`/1, mientras que un
# ValueError sale por una rama PROPIA con prefijo `[INVALID]` y este codigo,
# para que "la barrera funciono" y "la invocacion estaba mal" no se reporten
# igual. Un rc solo no basta como discriminante: el TIPO observable es el
# prefijo, y el codigo lo refuerza.
EXIT_INVALID_INPUT = 4

# WOT-2026-152s-1: codigo de salida de `loop-round --watchdog-s N` cuando el
# limite POR INVOCACION vencio y se intento matar el arbol del hijo (la fila dice
# si el kill se confirmo). WOT-2026-152s-2: tambien lo devuelve `loop-round` cuando
# vence el `timeout_s` INTERNO del backend (`BackendTimeoutError`): misma
# significacion ("la lente no respondio a tiempo") y misma accion. Distinto de 3
# (`[NO-APORTA]`: la ronda corrio y devolvio vacio o transporte fallido) y de 2
# (`[ERROR]`): "la lente no respondio a tiempo" no es "respondio mal". Medido
# 2026-11-01: ningun consumidor del repo ni de los .sh de las coordinadoras
# interpreta un rc concreto de loop-round mas alla de 0 / != 0 (solo lo anotan).
EXIT_WATCHDOG_TIMEOUT = 5

# WOT-2026-152s-1: marcador de entorno que el supervisor pone al HIJO. Con el, un
# `--watchdog-s` que llegue al hijo NO vuelve a supervisar (un watchdog que
# relanza otro watchdog seria una fork-bomb). El supervisor ademas retira la
# bandera del argv del hijo: son dos barreras independientes.
WATCHDOG_CHILD_ENV = "ENSEMBLE_LOOP_ROUND_WATCHDOG_CHILD"

# WOT-2026-152s-1 (ronda 2): segundos que el supervisor espera, tras el kill, a que
# el hijo confirme su muerte. Pasado ese plazo la fila y el stderr dicen
# `kill NO confirmado`: afirmar `matado` con el hijo vivo seria una fila falsa.
WATCHDOG_KILL_CONFIRM_S = 10


def _stderr_tail(stderr_text: str | None) -> str:
    """Ultimos `_AGENT_STDERR_TAIL_CHARS` de stderr, redactados; '' si no hay.

    Orden deliberado (bucle L720 sobre f8f208a, 4/4 lentes API): se redacta con
    `bus.redact` ANTES de truncar, porque un corte a mitad de un token dejaria
    un fragmento que el patron ya no reconoce; despues se quitan las
    secuencias ANSI y OSC y todo caracter de control salvo salto de linea y
    tabulador.
    """
    if not stderr_text:
        return ""
    clean = redact(stderr_text)
    clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", clean)
    clean = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?", "", clean)
    clean = "".join(ch for ch in clean if ch >= " " or ch in "\n\t").strip()
    return clean[-_AGENT_STDERR_TAIL_CHARS:]


# WOT-2026-046b: prefijos de ruido del CLI wrapper medidos en el corpus
# (taskkill en castellano, Codex). Nivel de modulo desde WOT-2026-086d: el
# registrador (`_record_round`) y el codigo de salida de `loop-round` deben
# sanear IGUAL, o la fila dice `shell_noise_only` y el exit dice 0.
_SHELL_NOISE_PREFIXES = (
    "CORRECTO:",
    "proceso con PID",
    "terminado.",
    "Se ha cancelado",
    "ERROR:",
)


def _strip_leading_shell_noise(text: str) -> str:
    """Quita las lineas INICIALES de ruido de shell; el resto queda intacto."""
    lines = text.splitlines() if text else []
    while lines and any(lines[0].startswith(p) for p in _SHELL_NOISE_PREFIXES):
        lines.pop(0)
    return "\n".join(lines)


# WOT-2026-152x (H148): tipos de evento de CICLO DE VIDA del stream de
# kilo/opencode (`--format json`), el UNICO protocolo observado. Evidencia: el
# stream real de la ronda muda de BA03 (nonce eb8b902d, 778 B) eran exactamente
# dos lineas, `{"type":"step_start",...,"part":{"type":"step-start",...}}` y
# `{"type":"step_finish",...,"part":{"type":"step-finish",...}}`. Conjunto
# CERRADO a proposito: una respuesta JSON legitima de cualquier canal (p. ej. un
# veredicto `{"type":"review",...}`) o un evento `error`/`tool_use`/`reasoning`
# /`text` NO es "stream mudo" (un falso "muda" bloquea el gate).
_LIFECYCLE_EVENT_TYPES = frozenset(
    {"step_start", "step-start", "step_finish", "step-finish"}
)


def _json_has_nonempty_text(root: object) -> bool:
    """True si algun valor bajo la clave `text`, a cualquier profundidad, es un str no vacio.

    Before: `root` es el resultado de `json.loads` (dict/list/escalar).
    During: puro; recorrido ITERATIVO (sin recursion) de dicts y listas.
    After: bool; un `text` no-str o en blanco no cuenta. No lanza.
    """
    pending: list = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "text" and isinstance(value, str) and value.strip():
                    return True
                pending.append(value)
        elif isinstance(node, list):
            pending.extend(node)
    return False


def _event_stream_has_no_model_text(raw: str) -> bool:
    """True sii `raw` es un stream NDJSON de eventos SIN ningun texto del modelo.

    WOT-2026-152x (H148). `kilo --format json` devuelve la respuesta como stream
    de eventos (step_start / text / step_finish ...) y `_record_round` media ese
    stream CRUDO: una ronda que solo emitio step_start+step_finish (778 B, sin
    parte `text`) quedaba con output_chars 778 y contaba como lente que aporta.

    Before: `raw` es el texto de respuesta ya saneado (`str`); cualquier otro
        tipo o vacio devuelve False.
    During: puro, sin I/O. Parsea cada linea no vacia con `json.loads`. Es
        stream mudo SOLO si TODA linea es un objeto JSON cuyo `type` de nivel
        superior es un str del conjunto CERRADO `_LIFECYCLE_EVENT_TYPES` (eventos
        de ciclo de vida de kilo/opencode) Y NINGUN evento contiene, a CUALQUIER
        profundidad, un string no vacio (tras strip) bajo la clave `text`
        (superset de `part.type == "text"`). Sin umbral de longitud.
    After: bool. FAIL-OPEN: cualquier otro `type` (review, error, tool_use,
        reasoning, text, desconocido, no-str), una linea que no es un objeto
        JSON, texto libre, stream truncado a medias, JSON demasiado anidado o
        stream vacio devuelven False y el registrador conserva el
        comportamiento anterior. Un falso "muda" bloquea el gate; un falso
        "sustantiva" es el defecto previo. LIMITES declarados: un stream de
        solo error/tool_use/reasoning no se detecta mudo, y uno con un `text`
        no vacio cuenta como CON texto.
    """
    if not isinstance(raw, str):
        return False
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return False
        if not isinstance(event, dict):
            return False
        event_type = event.get("type")
        if not isinstance(event_type, str) or event_type not in _LIFECYCLE_EVENT_TYPES:
            return False
        if _json_has_nonempty_text(event):
            return False
    return True


def _agent_failure_detail(text: str) -> str:
    """Cola de evidencia de un fallo del canal `agent`, anclada a la causa.

    WOT-2026-086k (Decision 2 de `DEC-086K-001`). Se toma la ULTIMA linea que
    contenga `try again` (el banner de cuota real, NO el eco del prompt que
    codex antepone) recortada a 300 caracteres. Si no hay ninguna, los ULTIMOS
    300 caracteres: el eco del prompt (~1140 caracteres) desplazaria la hora de
    reset fuera de un corte de CABEZA (`text[:300]`).
    """
    for line in reversed(text.splitlines()):
        if "try again" in line.lower():
            return line[:300]
    return text[-300:]


# WOT-2026-048g: el modelo que el CLI dice estar usando, en su banner de STDERR.
# Medido 2026-08-03 sobre los dos backends CLI reales:
#   opencode -> "> builder - glm-5.2"   (separador U+00B7 en la salida real)
#   codex    -> "model: gpt-5.5"
# Deliberadamente ESTRECHO: solo estas dos formas. Un parser generoso inventaria
# desacuerdos donde solo hay un formato no previsto, y un falso "el backend
# corrio otro modelo" es peor que no tener el dato -- por eso lo no reconocido
# es None (ausencia), nunca un valor adivinado.
_REPORTED_MODEL_KEY = "_model_reported"

# WOT-2026-042v: AMBITO EFECTIVO de la lente, sellado sobre el `profile` (dict
# mutable que el caller ya tiene) por la MISMA razon que `_REPORTED_MODEL_KEY`:
# la firma `transport(profile, backend_cfg, messages, timeout)` es CONTRATO --
# los tests inyectan `_FakeTransport` con esa aridad exacta -- y anadir un valor
# de retorno la rompe. `_record_round` lo lee de ahi y lo escribe como
# `lens_scope`.
_LENS_SCOPE_KEY = "_lens_scope_effective"

_MODEL_REPORTED_PATTERNS = (
    re.compile(r"^\s*model:\s*(?P<model>[^\s]+)\s*$", re.MULTILINE),
    re.compile(r"^\s*>\s*\w+\s*[·|-]\s*(?P<model>[^\s]+)\s*$", re.MULTILINE),
)


def _extract_reported_model(stderr_text: str) -> str | None:
    """Modelo que el CLI declara usar, o None si no lo declara.

    Before: `stderr_text` es el STDERR crudo del backend (puede traer codigos
        ANSI y venir vacio).
    During: limpia los escapes ANSI y prueba los patrones conocidos en orden.
    After: retorna el primer modelo reconocido, o None. NUNCA lanza: este dato
        es telemetria y no puede tumbar una ronda que si respondio.
    """
    if not stderr_text:
        return None
    clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", stderr_text)
    for pattern in _MODEL_REPORTED_PATTERNS:
        match = pattern.search(clean)
        if match:
            return match.group("model").strip() or None
    return None


def _render_model_flag(profile: dict, backend_cfg: dict) -> list[str]:
    """Renderiza la plantilla `model_flag` del BACKEND con el modelo del PERFIL.

    WOT-2026-047y. El modelo es atributo del PERFIL pero su SINTAXIS es del
    BACKEND: cada CLI la escribe a su manera (`--model X`, `-m X`, `--model=X`).
    Por eso la plantilla se declara en el backend -- `model_flag: ["--model",
    "{model}"]` -- y aqui solo se sustituye. Meter `--model` en
    `backends.<n>.args` seria PEOR que no hacer nada: `args` aplica a TODOS los
    perfiles del backend y fijaria un modelo unico, rompiendo el contrato
    perfil->modelo. Precedente de sintaxis en el arbol: `bus/review_bridge.py`
    invoca opencode con `["--agent", "manager", "--model", model]`.

    Before: `profile` puede declarar `model` (str no vacio) o no declararlo /
        declararlo `null`; `backend_cfg` puede declarar `model_flag` como lista
        de strings con `{model}` en algun elemento.
    During: sin modelo en el perfil no renderiza nada (los perfiles
        `model: null` -- `proposer_claude`, `challenger_codex` -- dejan que el
        CLI use su default, que es el contrato vigente). Con modelo, sustituye
        `{model}` en cada elemento de la plantilla.
    After: retorna la lista de argumentos a insertar (vacia si el perfil no
        declara modelo). Un perfil CON modelo contra un backend SIN plantilla
        lanza RuntimeError en vez de devolver `[]`: devolver la lista vacia
        reintroduciria el defecto exacto que el ticket cierra -- el CLI correria
        su default y el scorecard registraria el declarado, sin senal. El
        validador de config (`_validate_ensemble_agent_model`) lo bloquea antes,
        en la carga; esta comprobacion es la defensa en profundidad para el
        `backend_cfg` que NO pasa por el loader (inyeccion directa en tests o en
        un caller futuro), porque el modo de fallo es SILENCIOSO y por eso no
        puede depender de una sola barrera.
    """
    model = profile.get("model")
    if not model:
        return []
    template = backend_cfg.get("model_flag")
    if not template:
        raise RuntimeError(
            f"el perfil declara model '{model}' pero el backend "
            f"'{profile.get('backend')}' no declara plantilla 'model_flag': el "
            "modelo se perderia y el CLI correria su default en silencio "
            "(WOT-2026-047y)"
        )
    return [part.replace("{model}", model) for part in template]


def _render_variant_flag(profile: dict, backend_cfg: dict) -> list[str]:
    """Renderiza la variante declarada o la del proveedor en el argv.

    Before: `profile` puede declarar `reasoning_variant` y/o un modelo con
        prefijo de proveedor; `backend_cfg` puede declarar el mapa y la
        plantilla `variant_flag`.
    During: prioriza `reasoning_variant`; si falta, busca el prefijo del modelo
        en `variant_por_proveedor` y exige una plantilla utilizable cuando hay
        una variante resuelta.
    After: retorna los argumentos renderizados, o `[]` si no hay variante.
        Una declaracion invalida o una variante que no puede transmitirse lanza
        RuntimeError para no perderla en silencio.
    """
    if "reasoning_variant" in profile:
        variant = profile["reasoning_variant"]
        if not isinstance(variant, str) or not variant.strip():
            raise RuntimeError(
                "reasoning_variant debe ser texto no vacio para renderizar"
            )
        variant_resolved = True
    else:
        variant = None
        variant_resolved = False
        model = profile.get("model")
        if isinstance(model, str) and "/" in model:
            provider = model.split("/", 1)[0]
            variants = backend_cfg.get("variant_por_proveedor")
            if isinstance(variants, dict) and provider in variants:
                variant = variants[provider]
                variant_resolved = True
    if not variant_resolved:
        return []
    template = backend_cfg.get("variant_flag")
    if not isinstance(variant, str) or not variant.strip():
        raise RuntimeError(
            f"la variante resuelta '{variant}' no es texto no vacio y se perderia"
        )
    if not (
        isinstance(template, list)
        and template
        and all(isinstance(part, str) for part in template)
        and any("{variant}" in part for part in template)
    ):
        raise RuntimeError(
            f"el perfil declara la variante '{variant}' pero el backend "
            f"'{profile.get('backend')}' no declara una plantilla utilizable "
            "'variant_flag': la variante se perderia y el CLI correria su "
            "default en silencio (WOT-2026-088r)"
        )
    return [part.replace("{variant}", variant) for part in template]


def _render_readonly_agent_flag(profile: dict, backend_cfg: dict) -> list[str]:
    """Traduce `write: false` del PERFIL a `--agent <readonly>` del BACKEND.

    WOT-2026-048k. `write: false` era un campo DECORATIVO: `agents_config.py`
    validaba su TIPO (bool) y nadie validaba su EFECTO, asi que la unica
    consecuencia de declararlo era que el lector confiaba en el. Sin `--agent`,
    `opencode run` cae en su `default_agent` -- que en este repo es `builder`,
    con `edit/bash/task: allow` -- y la lente auditora recibia el system prompt
    del Builder: instrucciones para implementar el ticket activo y cerrarlo con
    `--mark-ready`. Medido 2026-08-05: una lente GLM delibero sobre su whitelist
    de `Files Likely Touched` y sobre si invocar `--mark-ready`, ninguna de las
    dos cosas presente en su bundle. Lo unico que impidio la escritura fue la
    disciplina del propio modelo, que no es un guardrail.

    La asimetria con `_render_model_flag` es DELIBERADA. Alli un perfil con
    modelo contra un backend sin plantilla lanza RuntimeError, porque el modo de
    fallo es silencioso Y el scorecard registraria un dato FALSO. Aqui, en
    cambio, un backend sin `readonly_agent` no puede recibir un nombre de agente
    inventado: el CLI lo rechazaria, o peor, lo resolveria a otra cosa. Se
    devuelve `[]` y la restriccion queda sin cablear para ESE backend. Esa
    laguna es real y se cierra con el gate fail-closed
    (`check_agent_write_enforced`), que es superficie propia y NO entra aqui:
    hoy los 7 perfiles del ensemble declaran `write: false` y ningun backend
    salvo `opencode` declara enforcement, asi que un fail-closed en esta funcion
    tumbaria el ensemble entero -- incluidos los `channel: api`, que van por HTTP
    y nunca tuvieron el problema.

    Before: `profile` puede declarar `write` (bool) o no declararlo;
        `backend_cfg` puede declarar `readonly_agent` (str no vacio).
    During: sin `write: false` no renderiza nada (backward-compat). Con
        `write: false` y `readonly_agent` declarado, emite `["--agent", <name>]`.
    After: retorna la lista de argumentos a insertar (vacia si no aplica). El
        caller la coloca ANTES del prompt / del sentinel `-`, porque cualquier
        argumento posterior al prompt lo leeria el CLI como parte del mensaje.
    """
    if profile.get("write") is not False:
        return []
    agent_name = profile.get("readonly_agent") or backend_cfg.get("readonly_agent")
    if not agent_name:
        return []
    return ["--agent", agent_name]


# La primera llamada en una carpeta nueva instala dependencias de `.opencode/`
# (17-26 s en frio, medido el 2026-12-24); las lentes verificadoras corren
# siempre en una carpeta nueva y la maquina suele ir cargada. Con 30 s se
# perdieron rondas y el reintento inmediato tampoco pasaba. Dos intentos
# acotan la comprobacion a 240 s.
_AGENT_LIST_TIMEOUT_S = 120
_AGENT_LIST_STDERR_CHARS = 150


def _redact_agent_check_text(text: str) -> str:
    """Redact a complete agent-check message.

    Before: `text` is the complete reason, including paths and diagnostics.
    During: apply payload redaction and the bus redactor in that order.
    After: return the same reason with secrets and user names redacted.
    """
    from bus.payload_redaction import redact_payload_text

    return redact(redact_payload_text(text))


def _agent_list_stderr(value: str | bytes | None) -> str:
    """Normalize, redact, and bound stderr from an agent-list attempt.

    Before: `value` is stderr as text, bytes, or None.
    During: normalize slashes, redact the complete value, then tail it.
    After: return at most `_AGENT_LIST_STDERR_CHARS` single-line characters.
    """
    from bus.payload_redaction import redact_payload_text

    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    value = value.replace("\\\\", "\\")
    value = redact_payload_text(value)
    value = _stderr_tail(value)
    value = value[-_AGENT_LIST_STDERR_CHARS:]
    return re.sub(r"[\r\n\t]", " ", value)


def _agent_list_exception_text(exc: Exception) -> str:
    """Normalize backslashes in an agent-list execution exception.

    Before: `exc` is the exception raised by the CLI invocation.
    During: convert escaped double backslashes to single backslashes.
    After: return exception text suitable for redaction and diagnostics.
    """
    return str(exc).replace("\\\\", "\\")


def _agent_missing_reason(executable: str, cwd: str, agent: str) -> str | None:
    """Comprueba que el agente read-only existe desde el cwd final.

    Before: `executable` es el CLI del backend, `cwd` la raíz efectiva de la
        lente y `agent` el nombre explícito que se pasará a `run`.
    During: ejecuta hasta dos veces `<executable> agent list` con el mismo
        cwd, reintentando solo timeout o rc distinto de cero; captura stdout
        y exige que el primer token de una línea no vacía sea el agente
        solicitado. Cualquier error es fail-closed.
    After: devuelve `None` si el agente aparece; en otro caso devuelve una
        razon legible y completamente redactada que identifica agente y cwd.
    """

    failure_cause = f"tiempo agotado tras {_AGENT_LIST_TIMEOUT_S}s"
    failure_stderr: str | bytes | None = None

    for _attempt in range(2):
        try:
            proc = subprocess.run(
                [executable, "agent", "list"],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=_AGENT_LIST_TIMEOUT_S,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            failure_cause = f"tiempo agotado tras {_AGENT_LIST_TIMEOUT_S}s"
            failure_stderr = exc.stderr
            continue
        except Exception as exc:
            reason = (
                f"agent list: {type(exc).__name__}: "
                f"{_agent_list_exception_text(exc)}; "
                f"agente '{agent}' desde cwd={cwd}"
            )
            return _redact_agent_check_text(reason)

        if proc.returncode != 0:
            failure_cause = f"rc={proc.returncode}"
            failure_stderr = proc.stderr
            continue

        names = {
            line.strip().split(maxsplit=1)[0]
            for line in (proc.stdout or "").splitlines()
            if line.strip()
        }
        if agent not in names:
            return _redact_agent_check_text(
                f"el agente '{agent}' no aparece desde cwd={cwd}"
            )
        return None

    reason = (
        f"agent list: {failure_cause}; 2 intentos; "
        f"stderr={_agent_list_stderr(failure_stderr)}; agente '{agent}' "
        f"desde cwd={cwd}"
    )
    return _redact_agent_check_text(reason)


def _transport_agent(
    profile: dict, backend_cfg: dict, messages: list[dict], timeout: int
) -> str:
    """One-shot CLI del backend (p.ej. `claude -p`, `codex exec`).

    El exit code NO se usa como veredicto (exit 0 con Auth Error, medido en
    opencode): el caller valida por CONTENIDO. En timeout se mata el ARBOL de
    procesos (ver _kill_process_tree) y se lanza RuntimeError: el caller lo
    registra como backend caido (STEP_SKIP), nunca lo inventa.

    WOT-2026-026n -- entrega del prompt:
    - Por DEFECTO el prompt va por argv (backward-compat).
    - Si el backend declara ``prompt_via_stdin: true``, el prompt va por STDIN
      (``communicate(input=...)``) y el cmd lleva el sentinel ``-``. Es la causa
      raiz del hang del bucle ``run`` en Windows: ``proposer_claude``
      (channel=agent) metia el payload completo en la linea de comando y el CLI
      colgaba (analogo al WinError 206 de codex, WOT-2026-035c, resuelto igual:
      prompt por stdin). Los backends ``channel: api`` (los nan) no pasan por
      aqui -- van por HTTP y nunca sufrieron el hang.

    WOT-2026-038o -- contrato de AMBITO:
    - `backend_cfg["repo_root"]` (opcional) es el arbol desde el que el hijo
      debe operar. Se pasa como `cwd=` al Popen SOLO si viene declarado; si
      falta, el hijo hereda el cwd del padre (conducta previa intacta).
    - Sin esto, un codex despachado por esta ruta refutaba sobre el arbol del
      PROCESO PADRE, no sobre el repo que la llamada declara. 038l cerro la
      misma clase de fallo en run_codex_audit.py y dejo ESTA ruta declarada
      OUT-OF-SCOPE; aqui se cierra con el mismo patron (repo_root opcional,
      `cwd=` condicional) y sin tocar la firma publica del transporte
      `transport(profile, backend_cfg, messages, timeout)`, que los tests
      inyectan como `_FakeTransport` con esa aridad exacta.

    WOT-2026-047y -- inyeccion del modelo:
    - `profile["model"]` NO entraba en argv en NINGUNA de las dos ramas, asi
      que el CLI corria su modelo por DEFECTO mientras el scorecard registraba
      el DECLARADO: la telemetria que rankea `backend_leaders.json` era falsa
      para todo perfil `channel: agent` con modelo. Se inyecta via
      `_render_model_flag` (plantilla del backend), antes del sentinel `-` en
      la rama stdin y antes del prompt en la rama argv.
    - `_transport_api` NO se toca: los `channel: api` pasan el modelo en el
      body JSON y estaban sanos.

    WOT-2026-088r -- inyeccion de la variante de razonamiento:
    - `reasoning_variant` tiene prioridad; si falta, se resuelve por el prefijo
      del modelo y el mapa del backend, siempre antes del prompt o sentinel.

    WOT-2026-048k -- inyeccion del agente read-only:
    - `profile["write"]` tampoco entraba en argv, asi que `write: false` era
      DECORATIVO y el CLI caia en su `default_agent` (aqui `builder`, con
      `edit/bash/task: allow`): una lente AUDITORA recibia el system prompt del
      IMPLEMENTADOR. Se inyecta via `_render_readonly_agent_flag`, en la misma
      posicion que el modelo y por la misma razon (antes del prompt / del
      sentinel `-`).
    - `_transport_api` NO se toca aqui tampoco: los `channel: api` no tienen
      system prompt de agente ni permisos de FS -- el vector no existe.
    """
    prompt = "\n\n".join(m["content"] for m in messages)
    via_stdin = bool(backend_cfg.get("prompt_via_stdin"))
    model_args = _render_model_flag(profile, backend_cfg)
    variant_args = _render_variant_flag(profile, backend_cfg)
    agent_args = _render_readonly_agent_flag(profile, backend_cfg)
    base = [
        backend_cfg["executable"],
        *backend_cfg.get("args", []),
        *model_args,
        *variant_args,
        *agent_args,
    ]
    if via_stdin:
        # El flag del modelo va ANTES del sentinel: `-` cierra la linea de
        # comando diciendo "el prompt viene por stdin", y cualquier argumento
        # posterior lo leeria el CLI como parte del prompt.
        cmd = [*base, "-"]
        stdin_mode = subprocess.PIPE
        stdin_payload: str | None = prompt
    else:
        cmd = [*base, prompt]
        stdin_mode = subprocess.DEVNULL
        stdin_payload = None
    repo_root = backend_cfg.get("repo_root")
    popen_kwargs: dict = {}
    if repo_root is not None:
        popen_kwargs["cwd"] = repo_root
    readonly_agent = profile.get("readonly_agent") or backend_cfg.get("readonly_agent")
    if profile.get("write") is False and readonly_agent:
        final_cwd = repo_root or os.getcwd()
        missing_reason = _agent_missing_reason(
            backend_cfg["executable"], final_cwd, readonly_agent
        )
        if missing_reason is not None:
            raise AgentCheckError(missing_reason)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=stdin_mode,
        text=True,
        shell=False,
        encoding="utf-8",
        errors="replace",
        # WOT-2026-048d: `env` EXPLICITO. Sin este argumento, Popen hereda el
        # entorno completo del orquestador y cada lente recibia sus 4
        # credenciales (medido 2026-08-03). La auth de los CLI vive en el HOME,
        # no en variables: probe funcional con este entorno minimo -> `opencode
        # run --model ...` y `codex exec` responden correctamente.
        env=build_backend_env(),
        **popen_kwargs,
    )
    try:
        out, err = proc.communicate(input=stdin_payload, timeout=timeout)
        # WOT-2026-048g: el modelo REPORTADO viaja por el perfil (dict mutable
        # que el caller ya tiene) y no por el valor de retorno. La firma
        # `transport(profile, backend_cfg, messages, timeout) -> str` es
        # CONTRATO: los tests inyectan `_FakeTransport` con esa aridad exacta y
        # devolviendo un str; cambiarla a tupla los rompe a todos y convierte un
        # anadido de telemetria en una migracion.
        profile[_REPORTED_MODEL_KEY] = _extract_reported_model(err)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc.pid)
        # El mensaje NO debe AFIRMAR una causa que no ha medido. La version
        # anterior decia "pipe-inheritance hang" en TODO timeout, y ese texto fijo
        # se leyo como diagnostico: el 2026-08-04 llevo a atribuir tres timeouts de
        # `opencode` a un cuelgue del backend cuando el proceso estaba VIVO
        # trabajando y solo era lento (p90=236s contra un techo de 300s). Un
        # diagnostico inventado viaja a los informes y cuesta mas que el fallo.
        # Se enumeran las causas POSIBLES y se dice cual verificar primero.
        # WOT-2026-152s-2: el mensaje dice "se intento", no "matado": aqui no hay
        # `poll()` ni espera que confirme la muerte de la raiz, y los descendientes
        # nunca se verifican (misma clase de defecto que edb5b77f en el watchdog).
        raise BackendTimeoutError(
            f"backend CLI sin respuesta tras {timeout}s; se intento matar el arbol de "
            "procesos (taskkill /T /F), muerte NO verificada. "
            "CAUSA NO DETERMINADA -- comprueba en este orden: (1) latencia normal "
            "del backend por encima del techo (mira `latency_ms` de sus rondas OK "
            "en scorecard.jsonl y sube `timeout_s` de ese backend en agents.json "
            "si roza); (2) el proceso seguia vivo al morir (tasklist durante la "
            "corrida); (3) pipe-inheritance hang (medido 2026-07-16), que es UNA "
            "hipotesis, no el veredicto por defecto."
        ) from None
    # WOT-2026-048g: un rc != 0 marca la salida como NO UTILIZABLE. El exit code
    # sigue sin ser veredicto POSITIVO -- un rc 0 con Auth Error es el caso que
    # obliga a validar por CONTENIDO, y eso no cambia --, pero un rc != 0 es un
    # fallo DECLARADO por el propio CLI y descartarlo era lo que dejaba pasar
    # basura como aportacion. Medido 2026-08-03: `codex.cmd exec` devuelve rc=1
    # con el volcado de un `taskkill` ("CORRECTO: el proceso con PID ... ha sido
    # terminado.") en STDOUT; el scorecard lo registraba con failure_mode None,
    # o sea indistinguible de una revision real. Se anota en el texto en vez de
    # vaciarlo: vaciar borraria la evidencia de QUE devolvio el backend.
    # `getattr` y no `proc.returncode`: un Popen REAL siempre lo tiene tras
    # `communicate()`, pero los dobles de test que solo capturan el argv no, y
    # un AttributeError aqui convertiria un fallo de fixture en un fallo de
    # transporte. Ausente = 0 = conducta heredada (aditividad).
    rc = getattr(proc, "returncode", 0)
    if rc:
        failed = f"{_TRANSPORT_FAILED_PREFIX}rc={rc}\n{out or ''}"
        # WOT-2026-086d: la causa suele vivir en stderr; solo en el fallo, para
        # no mezclar el banner de stderr (modelo, avisos) en una respuesta sana.
        tail = _stderr_tail(err)
        if tail:
            failed = f"{failed.rstrip(chr(10))}\n{_STDERR_MARKER}{tail}"
        return failed
    return out or ""


# WOT-2026-042v: NINGUNA LENTE VE EL repo_destino. El mecanismo de ambito lo
# cerro WOT-2026-038o (`repo_root` -> `cwd` del Popen, _transport_agent) y
# quedo CABLEADO PERO SIN INVOCAR: censo al HEAD 8f7c5ff -- `'repo_root' in
# json.dumps(agents.json)` -> False en motor Y destino. Consecuencia medida: un
# perfil `channel: agent` hereda el cwd del PADRE (el repo_motor), asi que su
# "no existe" sobre un artefacto del destino es un FALSO NEGATIVO POR AMBITO,
# no un hallazgo (14 objeciones auditadas en 2026-08-10/11: 9 falsos positivos,
# y los 9 son afirmaciones SOBRE EL ARBOL emitidas sin poder verlo).
#
# POR QUE SE RESUELVE AQUI Y NO EN `agents.json`: el DoD (b) prohibe hardcodear
# la ruta del destino -- el motor es portable y `backend_cfg` es POR BACKEND
# (compartido por todos los perfiles que lo usan), mientras que el ambito es
# POR VUELO. La ruta solo puede salir del runtime: `--project-root` (que el CLI
# ya resuelve con `_resolve_project_root`) o `AGENT_PROJECT_ROOT`.
#
# POR QUE NO EXIGE ALLOWLIST DE LECTURA (pregunta abierta de la ficha,
# resuelta por medicion): cambiar el `cwd` de un hijo NO le concede ninguna
# lectura nueva -- ya tiene filesystem completo y alcanza cualquier ruta
# ABSOLUTA (medido en WOT-2026-030a: una lente leyo un fichero del repo real
# por ruta absoluta desde dentro de su sandbox). El bloqueante de seguridad de
# la ficha aplica a la via que DA filesystem a quien hoy no lo tiene (tools en
# el payload de los `channel: api`), que es NON-GOAL declarado de este ticket.
# `ensemble_payload_allowlist` (WOT-2026-041t) es OTRA capa y no puede
# sustituir a esta: decide que fichero lee EL DISPATCHER antes de enviar, y no
# alcanza a un subproceso.
def resolve_lens_repo_root(
    profile: dict,
    backend_cfg: dict,
    project_root: Path | None = None,
    override_scope: str | None = None,
) -> tuple[str | None, str]:
    """Ambito desde el que debe observar la lente, y su etiqueta auditable.

    Before: `profile` es la entrada de `ensemble_profiles` (declara `channel` y,
        opcionalmente, `repo_scope: "destino"`); `backend_cfg` es su entrada de
        `backends` (puede declarar `repo_root` explicito, contrato 038o);
        `project_root` es el destino-rol ya resuelto por el caller, o None.
    During: decide por precedencia -- canal sin filesystem, `repo_root`
        explicito del backend, override de ambito, perfil que no pide destino,
        y por ultimo la resolucion del destino desde `project_root` o
        `AGENT_PROJECT_ROOT`. No lee ningun fichero ni lanza procesos.
    After: retorna `(cwd_o_None, scope)`. NUNCA lanza: un ticket code-only, o
        un vuelo sin destino resoluble, cae a la conducta heredada (el hijo
        hereda el cwd del padre) en vez de empezar a fallar -- es el
        ANTI-FALSO-POSITIVO del DoD. La degradacion NO es muda: `scope` la
        nombra (`motor:destino-no-resoluble`), porque un fallback silencioso
        haria indistinguible "la lente vio el arbol" de "la lente iba ciega",
        que es justo el falso verde que este ticket persigue.

    WOT-2026-055m: la rama `repo_scope != "destino"` YA NO retorna
    `(None, "motor")`. Devolver `None` dejaba la etiqueta `motor` afirmando un
    ambito que el Popen no garantizaba -- el hijo heredaba el cwd real del
    proceso padre, y si ese padre corria desde un destino (medido en
    produccion, bucle L942: BA06 corrio con cwd=<destino> y el scorecard
    registro `motor`), la etiqueta mentia. Ahora se fuerza `MOTOR_ROOT`
    explicito: la etiqueta `motor` pasa a ser una garantia del cwd real del
    hijo, no una suposicion sobre el cwd heredado del padre.
    """
    # Limite de CLASE, no bug: un `channel: api` no tiene filesystem que apuntar
    # (NON-GOAL explicito de la ficha). Se etiqueta para que el scorecard no
    # mezcle dos poblaciones con tasas de acierto distintas.
    if profile.get("channel") == "api":
        return None, "sin-fs"
    # Contrato WOT-2026-038o intacto: un `repo_root` declarado manda y su
    # conducta no cambia, incluso frente al override.
    declared = backend_cfg.get("repo_root")
    if declared is not None:
        return str(declared), "declarado"
    effective_scope = (
        override_scope if override_scope is not None else profile.get("repo_scope")
    )
    if effective_scope != "destino":
        # WOT-2026-055m: cwd explicito, no None -- ver nota del docstring.
        return str(MOTOR_ROOT), "motor"
    candidato = project_root or os.environ.get("AGENT_PROJECT_ROOT") or ""
    if not str(candidato).strip():
        return None, "motor:destino-no-resoluble"
    try:
        resuelto = Path(candidato).resolve()
    except (OSError, ValueError):
        return None, "motor:destino-irresoluble"
    # Mismo invariante que `_resolve_project_root`: el destino-rol NUNCA es el
    # propio motor. Sin esto, un AGENT_PROJECT_ROOT mal puesto daria un
    # "destino" verde que en realidad observa el motor -- el falso verde exacto
    # que el DoD (d) obliga a poder distinguir.
    if resuelto == MOTOR_ROOT:
        return None, "motor:destino-es-el-motor"
    if not resuelto.is_dir():
        return None, "motor:destino-inexistente"
    return str(resuelto), "destino"


def create_lens_snapshot(
    repo_root: Path, *, extra_gitignored_globs: list[str] | None = None
) -> Path:
    """Create a disposable, filtered git-archive snapshot for a verifier.

    Before: ``repo_root`` is a git repository whose current HEAD is the
        evidence source. ``extra_gitignored_globs`` (optional) names
        *gitignored* path globs (POSIX-relative to ``repo_root``) that the
        verifier must also see even though HEAD never has them.
    During: archive HEAD without a shell, extract into a fresh temporary
        directory, remove forbidden paths, and compare remaining files to
        ``git ls-tree -r --name-only -z HEAD`` under the same exclusion predicate.
        Afterwards, for each glob in ``extra_gitignored_globs``, copy matching
        *working-tree* files into the snapshot IF AND ONLY IF ``git
        check-ignore`` confirms each one is gitignored -- never a merely
        untracked-but-unignored file (that would readmit the exact
        work-in-progress leak ``test_snapshot_ignores_staged_uncommitted_files``
        guards against: a verifier judging against uncommitted code changes
        instead of the HEAD it is supposed to audit).
    After: return the snapshot path, or raise ``DispatchBlockedError`` without
        returning a partial snapshot when the invariant cannot be proven.

    WOT content_es tapiz_nacimiento (2026-12-09/10): ``output/**`` y
    ``data/intake/**`` son artefactos de contenido gitignorados por diseno
    (nunca pensados como "codigo fuente versionado"), pero el VERIFICADOR
    los necesita para su encargo real (articulo + request.yaml). Sin esta
    excepcion, create_lens_snapshot garantizaba el aislamiento a costa de
    volver el rol estructuralmente ciego a su propio objeto de trabajo --
    4 rondas reales colgaron devolviendo "INSUFICIENTE: el articulo no
    existe en la instantanea" en vez de verificar nada.
    """
    root = Path(repo_root).resolve()
    target = Path(tempfile.mkdtemp(prefix="ensemble-lens-"))
    try:
        proc = subprocess.run(
            ["git", "archive", "--format=tar", "HEAD"],  # noqa: S607
            cwd=root,
            capture_output=True,
            shell=False,
            check=False,
        )
        if proc.returncode != 0:
            raise DispatchBlockedError(
                f"no se pudo crear snapshot git archive desde {root}: {proc.stderr.decode(errors='replace')}"
            )
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
            archive.extractall(target)  # noqa: S202

        def excluded(path: Path) -> bool:
            posix = path.as_posix()
            return (
                ".git" in path.parts
                or posix in {".agent/runtime", ".agent/collaboration"}
                or posix.startswith(".agent/runtime/")
                or posix.startswith(".agent/collaboration/")
                or path.name == ".env"
                or path.name.startswith(".env.")
            )

        for candidate in sorted(target.rglob("*"), reverse=True):
            relative = candidate.relative_to(target)
            if excluded(relative):
                if candidate.is_dir():
                    shutil.rmtree(candidate)
                elif candidate.exists():
                    candidate.unlink()
        actual = sorted(
            path.relative_to(target).as_posix()
            for path in target.rglob("*")
            if path.is_file()
        )
        listed = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"],  # noqa: S607
            cwd=root,
            capture_output=True,
            shell=False,
            check=False,
        )
        if listed.returncode != 0:
            raise DispatchBlockedError(
                f"git ls-tree fallo al validar snapshot: rc={listed.returncode}"
            )
        expected = sorted(
            name
            for name in listed.stdout.decode("utf-8").split("\0")
            if name and not excluded(Path(name))
        )
        if actual != expected:
            raise DispatchBlockedError(
                f"snapshot git incompleto o contaminado: esperado={expected!r}, actual={actual!r}"
            )
        _copy_extra_gitignored_files(
            root, target, extra_gitignored_globs or [], excluded
        )
        return target
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _copy_extra_gitignored_files(
    root: Path,
    target: Path,
    globs: list[str],
    excluded: Callable[[Path], bool],
) -> None:
    """Copy explicitly-requested gitignored files into a verifier snapshot.

    Before: ``root`` is the real repo, ``target`` the snapshot directory
        already validated against HEAD, ``globs`` the caller-declared
        gitignored paths to readmit, ``excluded`` the same forbidden-path
        predicate ``create_lens_snapshot`` enforces for HEAD.
    During: for each glob match that is a regular file and not forbidden,
        confirm via ``git check-ignore`` that it is truly gitignored before
        copying it.
    After: mutates ``target`` in place; raises nothing of its own (a
        ``git`` invocation failure here only means the file is skipped,
        never silently promoted to ``trusted``).
    """
    for glob in globs:
        for candidate in sorted(root.glob(glob)):
            if not candidate.is_file():
                continue
            relative = candidate.relative_to(root)
            if excluded(relative):
                continue
            check = subprocess.run(
                ["git", "check-ignore", "-q", "--", str(relative)],  # noqa: S607
                cwd=root,
                capture_output=True,
                shell=False,
                check=False,
            )
            if check.returncode != 0:
                # 0 = ignorado; 1 = NO ignorado (podria ser untracked real o
                # staged); >1 = error. Solo 0 autoriza la copia -- el mismo
                # invariante que protege
                # test_snapshot_ignores_staged_uncommitted_files.
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(candidate, destination)


def tree_fingerprint(root: Path) -> str:  # noqa: C901
    """Mide el arbol real aunque contenga entradas ilegibles o enlaces rotos.

    Before: ``root`` es el arbol real monitorizado alrededor de una ronda de
        verificacion; puede contener entradas ilegibles o enlaces que no deben
        seguirse, como junctions Windows con destino borrado. WOT-2026-221e:
        el ``root.rglob("*")`` anterior abortaba ante un junction colgante.
    During: recorre con ``os.walk`` topdown sin seguir enlaces; registra cada
        symlink o junction resuelto por ``os.readlink`` como enlace determinista
        sin descender ni leer su objetivo, excluye ``.git``, hashea ficheros
        regulares legibles y registra entradas ilegibles mediante ``OSError``.
        Anade la observacion exacta de ``git status --porcelain`` o su fallo.
    After: devuelve el SHA-256 determinista de las entradas ordenadas y del
        estado observado, estable ante enlaces rotos y sensible a cambios de
        contenido legible sin abortar por entradas ilegibles.
    """
    root = Path(root).resolve()
    entries: list[str] = []

    def _skip(relative: str, detail: str) -> None:
        entries.append(f"{relative}\0{detail}")

    def _on_walk_error(err: OSError) -> None:
        raw = getattr(err, "filename", None)
        if raw:
            try:
                relative = Path(raw).relative_to(root).as_posix()
            except ValueError:
                relative = str(raw)
        else:
            relative = "<directorio>"
        _skip(relative, f"<ilegible:{type(err).__name__}>")

    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, onerror=_on_walk_error, followlinks=False
    ):
        dirnames.sort()
        filenames.sort()
        for name in list(dirnames):
            full = Path(dirpath) / name
            if name == ".git":
                dirnames.remove(name)
                continue
            try:
                target = os.readlink(full)
            except OSError:
                continue
            dirnames.remove(name)
            _skip(full.relative_to(root).as_posix(), f"<enlace:{target}>")
        for name in filenames:
            full = Path(dirpath) / name
            relative = full.relative_to(root).as_posix()
            if ".git" in Path(relative).parts:
                continue
            try:
                target = os.readlink(full)
            except OSError:
                pass
            else:
                _skip(relative, f"<enlace:{target}>")
                continue
            try:
                if not full.is_file():
                    continue
            except OSError:
                _skip(relative, "<ilegible:OSError>")
                continue
            try:
                digest = hashlib.sha256(full.read_bytes()).hexdigest()
            except OSError as err:
                _skip(relative, f"<ilegible:{type(err).__name__}>")
                continue
            entries.append(f"{relative}\0{digest}")
    status = subprocess.run(
        ["git", "status", "--porcelain"],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    status_value = (
        f"status:{status.stdout}"
        if status.returncode == 0
        else f"status-command-failed:{status.returncode}:{status.stderr}"
    )
    return hashlib.sha256(
        ("\n".join(entries) + "\n" + status_value).encode()
    ).hexdigest()


def post_round_incident(before: str, after: str) -> bool:
    """Report whether a post-round tree fingerprint differs from its baseline.

    Before: ``before`` and ``after`` are fingerprints around one verifier round.
    During: compare them without interpreting the underlying filesystem delta.
    After: return ``True`` only for a changed observation.
    """
    return before != after


def check_loop_lenses(
    lens_names: list[str], *, config: dict, author_family: str | None
) -> None:
    """Validate verifier presence and family independence before loop spend.

    Before: ``lens_names`` names profiles in ``config`` and ``author_family``
        is the resolved author family or ``None``.
    During: reject missing profiles, compositions without a verifier, and a
        verifier set wholly matching the author family when resolvable.
    After: return for an admissible composition; raise ``DispatchBlockedError``
        naming the violated cause otherwise.
    """
    profiles = config.get("ensemble_profiles") or {}
    selected = []
    for name in lens_names:
        if name not in profiles:
            raise DispatchBlockedError(f"lente no existe: {name}")
        selected.append((name, profiles[name]))
    verifiers = [
        (name, profile)
        for name, profile in selected
        if profile.get("lens_class") == "verificadora"
        and not is_legacy_profile(profile)
    ]
    if not verifiers:
        raise DispatchBlockedError("composicion sin lente lens_class=verificadora")
    if author_family is None:
        print(
            "[ensemble] WARN: familia del autor no resoluble; no se puede comprobar independencia",
            file=sys.stderr,
        )
        return
    from scripts.check_loop_execution import FamilyResolutionError, model_family

    resolved = []
    for name, profile in verifiers:
        try:
            family = model_family(
                profile.get("backend"), profile.get("model"), MODEL_FAMILY_MAP
            )
        except FamilyResolutionError:  # noqa: PERF203
            print(
                f"[ensemble] WARN: familia no resoluble para lente verificadora {name}",
                file=sys.stderr,
            )
        else:
            resolved.append(family)
    if resolved and all(family == author_family for family in resolved):
        raise DispatchBlockedError(
            f"familia: todas las lentes verificadoras resolubles coinciden con la familia del autor ({author_family})"
        )


def enforce_profile_policy(
    profile: dict,
    *,
    caller: str,
    backend_cfg: dict | None = None,
) -> None:
    """Guard de rol (WOT-2026-222a): rechaza fail-closed ANTES de transportar.

    FASE 1 de la retirada de Kilo. Alcance DELIBERADAMENTE ESTRECHO -- ver
    AGENTS.md ("Hacer ahora vs aplazar" + "Haz el cambio minimo util") y el
    hallazgo medido P34 ronda 3 (ds H-01/H-02, sonnet H-01): una version
    anterior de este guard exigia `readonly_agent` efectivo para TODA lente
    `channel: agent` dentro de esta misma funcion, y eso rompio 23 tests
    canonicos de `test_ensemble_dispatch.py` -- no solo los dos que fijan la
    marca BLANDA de legacy, sino sobre todo los fixtures hermeticos
    (`channel: agent` + backend sintetico sin `readonly_agent`) que esta
    funcion comparte con MUCHOS tests sin relacion con escritura (ambito,
    timeout, backend_key). Esa exigencia universal tambien CONTRADICE una
    decision ya medida (WOT-2026-048h, docstring de `check_agent_write_enforced`):
    un fail-closed DENTRO de `send_to_profile` para todo `channel: agent`
    "tumbaria el ensemble entero". Por eso la comprobacion de si un backend
    `channel: agent` write:false puede enforcear read-only de verdad sigue
    viviendo EXCLUSIVAMENTE en el gate externo `check_agent_write_enforced.py`
    (estatico + `--check-dynamic`), que esta funcion NO duplica.

    Lo que SI es nuevo y NO existia: Kilo (`backend == "kilo"`) queda excluido
    de la ruta de lentes de forma DURA, exactamente como pedia el contrato
    original (`C:/Temp/co152/ficha_kilo_congelada/FICHA_KILO_F1.md` s.1:
    "aunque el perfil se edite a write:false"), sin generalizar el rechazo a
    TODO perfil legacy (eso rompia los dos tests de la marca BLANDA
    preexistente, que usan perfiles legacy `write:false` NO kilo).

    Before: `profile` es el dict ya resuelto de `ensemble_profiles`; `caller`
        es `"lens"` (gobierno: proposer/challenger/smoke, los 5 call-sites
        productivos VERIFICADOS de `send_to_profile` hoy) o `"builder"`
        (ruta NO VERIFICADA: ningun caller real de `send_to_profile` declara
        hoy `caller="builder"` -- el Builder CLI directo queda fuera de este
        call-site por contrato, ver FICHA s.1). `backend_cfg` es opcional y
        NO se usa en esta version (se acepta por simetria de firma con otros
        guards del modulo y para no forzar un cambio de firma si una ronda
        futura necesita inspeccionarlo).
    During: puro, sin I/O. `builder` exige `write: true`. `lens` rechaza
        SIEMPRE `backend == "kilo"` (antes de mirar `write`) y ademas
        cualquier perfil con `write: true`; NUNCA exige `write: false`
        presente: un perfil que no declara `write` sigue aceptado (FICHA
        s.3 -- exigir el campo exacto fue la causa medida de 2 fallos
        canonicos).
    After: no retorna nada; lanza `DispatchBlockedError` si el perfil no
        cumple la politica de su `caller`, o `ValueError` si `caller` no es
        uno de los dos valores conocidos (defensivo: un call-site nuevo con
        un typo no debe fallar abierto).
    """
    if caller not in ("lens", "builder"):
        raise ValueError(f"enforce_profile_policy: caller desconocido: {caller!r}")
    if caller == "builder":
        if profile.get("write") is not True:
            raise DispatchBlockedError(
                "el Builder exige write:true; el perfil declara write:false "
                "o no lo declara"
            )
        return
    if profile.get("backend") == "kilo":
        raise DispatchBlockedError(
            "Kilo no aporta contencion verificable (sin sandbox nativo ni "
            "allowlist de tools fiable en argv, WOT-2026-222a): ningun "
            "perfil kilo puede despacharse como lente, aunque declare "
            "write:false o no sea legacy"
        )
    if profile.get("write") is True:
        raise DispatchBlockedError(
            "la lente exige NO declarar write:true; el perfil declara write:true"
        )


def send_to_profile(
    profile_name: str,
    messages: list[dict],
    *,
    config: dict,
    sensitivity: str | None = None,
    transport=None,
    # WOT-2026-042v: el destino-rol desde el que debe observar una lente que
    # declara `repo_scope: destino`. Opcional y por defecto None: los callers
    # que no lo pasan (p.ej. `smoke_profile`) caen a `AGENT_PROJECT_ROOT` y, sin
    # el, a la conducta heredada. Aditivo: cero efecto sobre los perfiles que no
    # declaran `repo_scope`.
    project_root: Path | None = None,
    repo_scope_override: str | None = None,
    # 120 s no daba: un reto de review sobre un repo real hace que el backend
    # CLI inspeccione arbol e historial. Medido 2026-07-31: prompt trivial
    # rc=0 en 10,1 s; payload real de 1,9 KB rc=0 en 143,4 s. Con 120 s el
    # dispatch abortaba y el mensaje "backend CLI sin respuesta" atribuia mal
    # la causa -> reviews decorativas.
    timeout: int = 300,
    # WOT-2026-222a: rol del llamador para `enforce_profile_policy`. Default
    # "lens" porque los 5 call-sites productivos de hoy (proposer/challenger
    # de gobierno + smoke_profile) son SIEMPRE gobierno/lente -- verificado,
    # no supuesto. "builder" queda declarado para cuando exista un caller
    # real; hoy es ruta NO VERIFICADA (ningun test la ejercita contra un
    # Builder real, ver FICHA s.1).
    caller: str = "lens",
    peticion_usuario: str | None = None,
    peticion_store_path: Path | None = None,
    peticion_anchor: str | None = None,
) -> str:
    """Camino de salida POR PERFIL hacia un backend; el preflight corre AQUI.

    WOT-2026-046c corrigio la afirmacion historica de ser la ruta EXCLUSIVA
    de salida hacia un backend: era falsa mientras `run_codex_audit.py` abria su propio
    `Popen` sin barrera. Hoy es VERDADERA EN SU AMBITO (todo envio por perfil)
    y la otra salida de codigo, `run_codex_audit`, corre el MISMO
    `privacy_preflight`; el censo AST de `tests/unit/test_ensemble_dispatch.py`
    fija que ninguna otra ruta pueda aparecer sin barrera o exencion declarada.

    Before: `profile_name` existe en `ensemble_profiles` (config validada);
        `messages` es la lista chat-completions; `sensitivity` es la del
        payload (CLI) o None (cae al perfil; ausente en ambos = private);
        `project_root` es el destino-rol ya resuelto, o None.
    During: (1) privacy_preflight fail-closed -- si bloquea, lanza
        DispatchBlockedError SIN tocar red; (2) resuelve transporte por
        `channel` (api|agent) salvo `transport` inyectado (tests hermeticos);
        (3) WOT-2026-042v: resuelve el AMBITO de la lente y sella su etiqueta
        en `profile[_LENS_SCOPE_KEY]` para que `_record_round` la registre.
    After: retorna el texto de respuesta del backend (puede ser vacio: el
        caller lo registra como no-aportacion, nunca lo inventa). El `profile`
        queda sellado con el ambito EFECTIVO (no el pedido): si el destino no
        se pudo resolver, la etiqueta lo dice.
    """
    profile = config["ensemble_profiles"][profile_name]
    profile.pop("post_round_incident", None)
    if is_legacy_profile(profile):
        print(
            f"[ensemble] WARN: el perfil '{profile_name}' es LEGACY (sustituido "
            f"por '{profile.get('replaced_by') or 'SIN replaced_by DECLARADO'}'); "
            "sigue invocable por nombre "
            "pero no entra en ninguna seleccion automatica",
            file=sys.stderr,
        )
    backend_cfg = config["backends"][profile["backend"]]
    enforce_profile_policy(profile, caller=caller, backend_cfg=backend_cfg)
    level_gate_prechecked = profile.pop("_level_gate_prechecked", False) is True
    # WOT-2026-042v: el ambito se resuelve AQUI porque esta es la salida
    # POR PERFIL hacia un backend (lo declara el docstring, y el canary de
    # WOT-2026-042k midio que 9 de 9 `dispatch.py` de gobierno llaman a esta
    # funcion DIRECTAMENTE sin pasar por el CLI `run`): cualquier otro punto
    # dejaria fuera la ruta por la que circulan los bundles reales. La unica
    # otra salida de codigo del motor (run_codex_audit) NO resuelve ambito
    # por perfil: lo recibe de forma explicita via `repo_root` (WOT-2026-038l).
    cwd_lente, lens_scope = resolve_lens_repo_root(
        profile,
        backend_cfg,
        project_root,
        override_scope=repo_scope_override,
    )
    profile[_LENS_SCOPE_KEY] = lens_scope
    if cwd_lente is not None and backend_cfg.get("repo_root") != cwd_lente:
        # COPIA, nunca mutacion: `backend_cfg` es la entrada COMPARTIDA de
        # `backends` -- 3 perfiles del motor comparten backend --, y escribir el
        # `repo_root` de un vuelo dentro de la config viva se lo colaria a los
        # demas perfiles y persistiria entre llamadas dentro del proceso.
        backend_cfg = {**backend_cfg, "repo_root": cwd_lente}
    # WOT-2026-026t: el techo NO puede ser uno solo para todos los backends. El
    # default de 300 s se fijo con datos de codex. `opencode` (GLM) no tiene una
    # media alta: tiene VARIANZA enorme. Medido 2026-08-04 sobre 14 rondas del
    # scorecard: p50=91 s, max=280 s, desviacion tipica 83 s, ratio max/min 80x.
    # Y la MISMA tarea (un bundle de auditoria de 5,9 KB) se midio TRES veces con
    # resultados distintos: 388 s completo, 500 s completo, y una que agoto 600 s.
    # De ahi 900 s: lo que hay que cubrir no es la media, es la COLA.
    #
    # CINCO hipotesis REFUTADAS por probe antes de llegar aqui -- no repetirlas:
    #   backend caido/geo-bloqueado -> un PONG responde en 7 s;
    #   tamano del payload          -> 5000 chars en 5 s, y hay rondas OK con 17 KB;
    #   acceso a filesystem         -> leer un fichero y contar sus lineas, 9 s;
    #   bug en este modulo          -> el CLI directo `opencode run --model` tarda igual;
    #   concurrencia entre lentes   -> el control con GLM SOLO tardo 500 s, MAS
    #                                  que los 388 s con Codex en paralelo.
    # Lo que si tarda es el TRABAJO que el bundle ordena (leer un contrato de 259
    # lineas, auditar 3 entradas, responder 6 preguntas), no el transporte.
    #
    # Se lee del backend para no regalarle 900 s a `nan_api`, que responde en
    # segundos; el default del parametro sigue mandando si el backend no declara
    # `timeout_s` (aditivo: cero efecto sobre los que no lo usan).
    timeout = int(backend_cfg.get("timeout_s") or timeout)
    payload_text = json.dumps(messages, ensure_ascii=False)
    effective = sensitivity or profile.get("data_sensitivity")
    allowed, reason = privacy_preflight(
        payload_text,
        effective,
        backend_cfg,
        config.get("ensemble_private_roots", []),
    )
    if not allowed:
        raise DispatchBlockedError(
            f"privacy_preflight BLOQUEA el envio via '{profile_name}': {reason}"
        )
    from bus.payload_redaction import redact_messages

    if not level_gate_prechecked:
        profile["_level_gate_receipt"] = evaluate_level_gate(
            profile_name,
            config=config,
            project_root=project_root,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
        )
    # WOT-2026-042k: el canary observa AQUI, no solo en `run_pipeline`.
    # MEDIDO en el review: 9 de 9 `dispatch.py` de gov_* llaman a esta funcion
    # DIRECTAMENTE y CERO pasan por el CLI `run`, asi que un canary anclado solo
    # a `run_pipeline` vigilaba una ruta por la que no circula ningun bundle real
    # -- "barrera del alcance" de AGENTS.md: cableado, muerde, y no mira donde
    # ocurre el fallo. `send_to_profile` es el paso obligado de TODO envio
    # por perfil hacia un backend (lo declara su propio docstring), luego es
    # el paso obligado de su ambito; la otra salida de codigo del motor
    # (`run_codex_audit`) corre el MISMO `privacy_preflight` desde
    # WOT-2026-046c y queda vigilada por su censo AST.
    # Va DESPUES del preflight a proposito: si el envio se bloquea por privacidad
    # no hay nada que auditar, y el canary nunca debe retrasar un fail-closed.
    mensajes_envio = redact_messages(messages)
    payload_envio = json.dumps(mensajes_envio, ensure_ascii=False)
    receipt_canary(payload_envio, root=MOTOR_ROOT, ticket=profile_name)
    if transport is None:
        transport = _transport_api if profile["channel"] == "api" else _transport_agent
    verifier_snapshot = None
    verifier_before = None
    if (
        profile.get("lens_class") == "verificadora"
        and profile.get("channel") == "agent"
        and cwd_lente
        and (Path(cwd_lente) / ".git").exists()
    ):
        verifier_before = tree_fingerprint(Path(cwd_lente))
        verifier_snapshot = create_lens_snapshot(
            Path(cwd_lente),
            extra_gitignored_globs=profile.get("verifier_extra_gitignored_globs"),
        )
        backend_cfg = {**backend_cfg, "repo_root": str(verifier_snapshot)}
    try:
        return transport(profile, backend_cfg, mensajes_envio, timeout)
    finally:
        if verifier_snapshot is not None:
            try:
                verifier_after = tree_fingerprint(Path(cwd_lente))
                if post_round_incident(verifier_before, verifier_after):
                    profile["post_round_incident"] = True
                    print("POST-ROUND-INCIDENT", file=sys.stderr)
            finally:
                shutil.rmtree(verifier_snapshot, ignore_errors=True)


@contextlib.contextmanager
def _locked_for_append(handle):
    """Lock EXCLUSIVO del SO sobre el fichero abierto, liberado siempre.

    WOT-2026-041b. Es lock de ESCRITURA unicamente: `_read_scorecard` no pasa
    por aqui, asi que la lectura nunca se serializa.

    Before: `handle` esta abierto en modo append binario.
    During: toma el lock (msvcrt en Windows, fcntl en POSIX). Si la plataforma
        no ofrece ninguno de los dos, degrada a no-op en vez de romper: el
        append de una linea corta ya era el comportamiento historico.
    After: libera el lock aunque el bloque levante.
    """
    locker = None
    if msvcrt is not None:
        locker = "msvcrt"
    elif fcntl is not None:
        locker = "fcntl"
    if locker == "fcntl":
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    elif locker == "msvcrt":
        # msvcrt.locking bloquea un RANGO relativo a la POSICION ACTUAL. Hay
        # que anclarlo en un offset FIJO (el byte 0) que todos los procesos
        # compartan: si cada uno bloquea desde su propio fin-de-fichero, los
        # rangos son DISTINTOS y no se excluyen entre si -- el lock no serviria
        # de nada. Medido: con el ancla en el EOF el unlock fallaba con
        # "Permission denied" porque el write habia movido la posicion.
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                # LK_LOCK reintenta 10 veces y luego lanza: seguimos esperando
                # en vez de perder la fila.
                time.sleep(0.05)
    try:
        yield
    finally:
        # El fallo al LIBERAR no puede enmascarar la excepcion del cuerpo (un
        # disco lleno debe seguir propagando), pero tampoco debe desaparecer en
        # silencio: se avisa por stderr. El cierre del fichero libera el lock
        # de todos modos. Hallazgo del MANAGER_REVIEW: el `except OSError:
        # pass` original se tragaba esta senal entera.
        try:
            if locker == "fcntl":
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif locker == "msvcrt":
                # mismo ancla que al tomarlo: el write dejo la posicion al
                # final, y liberar desde ahi apuntaria a OTRO rango.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError as exc:
            print(
                f"[WARN] no se pudo liberar el lock del scorecard: {exc}",
                file=sys.stderr,
            )


# WOT-2026-079a (resolucion de CG-WOT-2026-079a, Opcion A con alcance corregido
# por medicion -- PROPUESTA_CG-WOT-2026-079a, probes 1/2/2b): en Windows, el
# rename/replace del activo bajo lock exige que TODOS los handles abiertos
# simultaneamente sobre el nombre compartan `FILE_SHARE_DELETE` (probe 1: con
# un solo escritor sin el flag, el rename falla con WinError 32; la `open()` de
# CPython omite el flag). Los UNICOS 2 puntos que abren `SCORECARD_REL` bajo
# `_locked_for_append` (censo verificado linea a linea, seccion 8 del CG) son
# `append_scorecard` y `_rotate_scorecard`: ambos abren via
# `_open_append_handle`, que en Windows crea el handle con `CreateFileW` +
# `FILE_SHARE_DELETE` y lo adjunta a un fd CRT con `msvcrt.open_osfhandle`
# (mismo `msvcrt.locking` byte 0 de siempre via `_locked_for_append`; el flag
# NO afecta al byte-range lock, que sigue excluyendo lectura concurrente por
# diseno -- probe 2, parte 2). POSIX sin cambios: `open("ab")` de siempre
# (flock advisory + rename con handle abierto ya funcionan ahi).
_SCORECARD_WIN32_ACCESS = 0x80000000 | 0x40000000  # GENERIC_READ | GENERIC_WRITE
_SCORECARD_WIN32_SHARE = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | WRITE | DELETE
_SCORECARD_WIN32_OPEN_ALWAYS = 4
_SCORECARD_WIN32_OPEN_EXISTING = 3
_SCORECARD_WIN32_ATTRIBUTE_NORMAL = 0x80
_WIN32_ERROR_FILE_NOT_FOUND = (2, 3)  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND


def _win32_open_share_delete(path: Path, *, create: bool = True):
    """Abre `path` con `FILE_SHARE_DELETE` (Windows, resolucion del CG 079a).

    Before: `path` es el scorecard activo; `msvcrt` disponible (plataforma
        Windows). Si `CreateFileW` falla, propaga el OSError de Win32; con
        `create=False` un fichero ausente levanta `FileNotFoundError`.
    During: `CreateFileW` con GENERIC_READ|GENERIC_WRITE,
        FILE_SHARE_READ|WRITE|DELETE y OPEN_ALWAYS (create=True) u
        OPEN_EXISTING (create=False); el handle Win32 se adjunta a un fd CRT
        via `msvcrt.open_osfhandle` con `_O_APPEND` (el write de
        `append_scorecard` aterriza al final, igual que con `open("ab")`) y
        `_O_BINARY`. El fd toma PROPIEDAD del handle: cerrar el fichero Python
        cierra el handle Win32 (sin leak).
    After: file object binario (append si create, read/write si no) usable por
        `_locked_for_append` (seek + `msvcrt.locking` sobre su fileno) o para
        LEER el activo sin bloquear el rename/replace de una rotacion
        concurrente: un handle de lectura SIN el flag bloquea el
        `os.replace`/`os.rename` del rotador igual que un escritor (simetria
        del probe 4 del CG, medida contra el lector unificado en el test
        `test_reader_never_sees_partial_or_duplicated_sets`).
    """
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = _ctypes_wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        _ctypes_wintypes.LPCWSTR,
        _ctypes_wintypes.DWORD,
        _ctypes_wintypes.DWORD,
        _ctypes_wintypes.LPVOID,
        _ctypes_wintypes.DWORD,
        _ctypes_wintypes.DWORD,
        _ctypes_wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        str(path),
        _SCORECARD_WIN32_ACCESS,
        _SCORECARD_WIN32_SHARE,
        None,
        _SCORECARD_WIN32_OPEN_ALWAYS if create else _SCORECARD_WIN32_OPEN_EXISTING,
        _SCORECARD_WIN32_ATTRIBUTE_NORMAL,
        None,
    )
    invalid = _ctypes_wintypes.HANDLE(-1).value
    if not handle or handle == invalid:
        err = ctypes.GetLastError()
        if err in _WIN32_ERROR_FILE_NOT_FOUND:
            raise FileNotFoundError(2, "no such file", str(path))
        raise ctypes.WinError(err)
    flags = (
        os.O_APPEND | getattr(os, "O_BINARY", 0)
        if create
        else getattr(os, "O_BINARY", 0)
    )
    fd = msvcrt.open_osfhandle(handle, flags)
    return os.fdopen(fd, "ab" if create else "rb+")


def _open_append_handle(path: Path):
    """Handle de escritura/lock del scorecard para SUS 2 puntos de apertura.

    Windows: `FILE_SHARE_DELETE` via `_win32_open_share_delete` (sin el flag en
    estos handles, el rename de la rotacion falla con WinError 32 -- probe 1).
    POSIX: `open(path, "ab")` de siempre.
    """
    if msvcrt is not None:
        return _win32_open_share_delete(path)
    return open(path, "ab")


def append_scorecard(project_root: Path, row: dict) -> Path:
    """Append-only, UTF-8 SIN BOM, una linea JSON (claves normalizadas) por evento.

    WOT-2026-041b: la escritura va bajo lock EXCLUSIVO del SO y en UNA sola
    llamada `write` de bytes ya serializados. Con 4 HILOS nunca se corrompio
    (el GIL serializa un write corto: 435 lineas reales, 0 corruptas), pero
    con PROCESOS concurrentes -- hacia donde empuja el sistema-- dos appends
    pueden entrelazarse y partir una linea. El formato de linea y
    SCORECARD_FIELDS no cambian (contrato de WOT-2026-025y).

    WOT-2026-079a (D1): ANTES de cada append se comprueba el tamano del
    activo; si YA supera `SCORECARD_ROTATION_THRESHOLD_BYTES`, rota
    INMEDIATAMENTE (la rotacion ocurre en el append que CRUZA la visita
    siguiente al que supero el umbral, no en el que lo supera exactamente).
    Sin firma nueva: el umbral se lee de la constante de modulo (mutable por
    `monkeypatch.setattr` en tests).
    """
    path = project_root / SCORECARD_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    _maybe_rotate_scorecard(path)
    normalized = {k: row.get(k) for k in SCORECARD_FIELDS}
    payload = (json.dumps(normalized, ensure_ascii=False) + "\n").encode("utf-8")
    # binario a proposito: sin traduccion de saltos de linea y con el payload
    # completo en un unico write, de modo que el lock cubre la linea entera.
    # SIN os.fsync a proposito: el contrato de este ticket es NO CORRUPCION, y
    # eso lo da el lock + el write unico. fsync anade DURABILIDAD ante corte de
    # energia, que es otra propiedad y otro ticket. Medido (200 filas): 1.343
    # ms/fila con fsync vs 1.118 sin el (~20%). Una lente del MANAGER_REVIEW
    # estimo "100x mas lento" y pidio quitarlo; la cifra real es mucho menor,
    # pero se retira igualmente por ALCANCE, no por coste.
    #
    # WOT-2026-079a (REVALIDACION escritor-side, la pieza que cierra la perdida
    # medida 119/120): entre el `rename` y el `replace` de una rotacion
    # concurrente hay una ventana en la que el `OPEN_ALWAYS` de ESTE escritor
    # crea un fichero que el `replace` posterior pisa -- el handle queda
    # huerfano (inode fuera del arbol) y la fila se escribe a un fichero que
    # nadie volvera a leer. Tras tomar el lock se compara el inode del handle
    # con el del path AHORA (`samestat`, st_dev + st_ino, como comparacion PUNTUAL handle-vs-path,
    # NO como identidad de lector D11: ahi sigue baneado); si difieren, el
    # handle es huerfano: cerrar y re-abrir sobre el activo actual.
    for _ in range(4):
        with _open_append_handle(path) as f, _locked_for_append(f):
            try:
                same_inode = os.path.samestat(os.fstat(f.fileno()), os.stat(path))
            except OSError:
                # FileNotFoundError: la rotacion en vuelo aun no repuso el
                # activo. PermissionError: colision transitoria del stat.
                same_inode = False
            if same_inode:
                f.write(payload)
                f.flush()
                return path
    raise RuntimeError(
        "append_scorecard: el handle no convergio con el activo tras 4 "
        "revalidaciones (rotaciones concurrentes en cadena); la fila NO se "
        "escribio para no perderla en un inode huerfano (WOT-2026-079a). "
        "Reintente el append."
    )


# --------------------------------------------------------------------------- #
# WOT-2026-079a: rotacion por tamano del scorecard (D1-D4, D6) y lectura
# unificada activo+archivados (D5, D7, D8, D10, D11).
# --------------------------------------------------------------------------- #

# Nombre archivado: `<stem>.<YYYYMMDD-HHMMSS>[-N].jsonl` (D2) y su variante
# comprimida `.jsonl.gz` (D8). `scorecard_summary.<mismo-ts>[-N].json` (D6) NO
# casa con esta regex y queda invisible para el lector, igual que los
# temporales de rotacion (`*.rotate-*.tmp`).
_SCORECARD_ARCHIVE_NAME_RE = re.compile(
    r"^scorecard\.\d{8}-\d{6}(?:-\d+)?\.jsonl(?:\.gz)?$"
)
# Esperas del protocolo de lectura consistente (D11): 3 reintentos.
_SCORECARD_RETRY_DELAYS_S = (0.05, 0.1, 0.2)


def _maybe_rotate_scorecard(path: Path) -> Path | None:
    """D1: dispara la rotacion cuando el activo YA supera el umbral en BYTES.

    Se comprueba ANTES de cada `append_scorecard`; la rotacion ocurre en el
    append siguiente al que CRUZO el umbral (el que lo supero exactamente
    completa su escritura normal). El umbral se lee de la constante de modulo
    en cada llamada (mutable por tests, sin firma nueva).
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size <= SCORECARD_ROTATION_THRESHOLD_BYTES:
        return None
    return _rotate_scorecard(path)


def _rotate_scorecard(path: Path) -> Path:
    """UNA rotacion completa del activo, bajo el MISMO lock del append (D3).

    El lock de escritura (`_locked_for_append`) es el que ya serializa los
    appends: nigun escritor puede interleave con la secuencia de rename. La
    comprobacion de tamano y la revalidacion de inode se RE-HACEN dentro del
    lock via `os.path.samestat(os.fstat(f.fileno()), os.stat(path))`, es decir
    `st_dev` + `st_ino` (NO via el
    handle antes del lock: un handle abierto ANTES de la rotacion de otro
    proceso apuntaria al inode viejo ya renombrado). El handle se abre via
    `_open_append_handle` (con `FILE_SHARE_DELETE` en Windows: sin el flag en
    TODOS los handles abiertos sobre el nombre, el rename falla con WinError 32
    -- probe 1 del CG).

    WOT-2026-124i (A2): tras tomar el lock se compara el inode del handle con
    el del path ahora; si difieren, el handle es huerfano (otro proceso ya
    rotó): se devuelve sin intentar la rotacion.

    El resumen L2 se genera DESPUES de soltar el lock y cerrar el handle
    (`_write_rotation_summary`), leyendo desde el ARCHIVADO: el byte-range lock
    sigue anclado al fichero fisico via el handle aunque este renombrado, y
    leer bajo el lock todavia vivo falla igual que M2 (probe 2b del CG).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open_append_handle(path) as f, _locked_for_append(f):
        try:
            same_inode = os.path.samestat(os.fstat(f.fileno()), os.stat(path))
            if not same_inode:
                return path  # WOT-2026-124i: handle huerfano, otro proceso ya roto
        except OSError:
            return path  # FileNotFoundError / PermissionError: rotacion en vuelo
        try:
            if path.stat().st_size <= SCORECARD_ROTATION_THRESHOLD_BYTES:
                return path  # otro proceso acabo de rotar: nada que hacer
        except FileNotFoundError:
            return path  # rotacion en vuelo: el append recreara el activo
        archived = _rotate_scorecard_locked(path)
    _write_rotation_summary(archived)
    return archived


def _scorecard_summary_name(archived_name: str) -> str:
    """D6: `scorecard.<ts>[-N].jsonl` -> `scorecard_summary.<ts>[-N].json`.

    El resumen lleva el MISMO timestamp (y el mismo sufijo de colision) que su
    archivado hermano, para que el par sea emparejable por nombre.
    """
    stem = (
        archived_name[: -len(".jsonl.gz")]
        if archived_name.endswith(".jsonl.gz")
        else archived_name[: -len(".jsonl")]
    )
    return f"scorecard_summary.{stem.split('.', 1)[1]}.json"


def _nearest_rank(values: list[float], pct: float) -> float:
    """Percentil nearest-rank FIJADO por D6: `sorted(vals)[ceil(p/100*n) - 1]`.

    Sin interpolacion (declarado en el plan para que el test lo fije exacto).
    """
    ordered = sorted(values)
    rank = math.ceil(pct / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def _summary_value_rates(rows: list[dict], field: str) -> dict[str, float]:
    """Tasa por valor distinto observado en el tramo (D6).

    Cada valor distinto del campo cuenta; None/ausente entra como clave propia
    `"_ausente"` -- NUNCA se descarta en silencio. NOTA MEDIDA (declarada en el
    commit): `scorecard.jsonl` NO porta `failure_class` (fuente unica =
    `fallback_events.jsonl`, declaracion H3 del modulo: la clase NUNCA se
    re-deriva aqui), asi que en produccion `failure_class_rate` vale
    `{"_ausente": 1.0}` por celda; el codigo es generico por si el campo
    aparece en el futuro.
    """
    counts: Counter[str] = Counter()
    for row in rows:
        value = row.get(field)
        counts[str(value) if value is not None else "_ausente"] += 1
    total = len(rows)
    return {key: counts[key] / total for key in sorted(counts)}


def _scorecard_summary_payload(raw: bytes) -> dict:
    """Schema JSON EXACTO del resumen L2 (D6) sobre el tramo rotado.

    Parseo TOLERANTE a proposito: el tramo va a archivarse y el resumen no
    puede wedgear al escritor; una linea invalida no entra al agregado (el
    archivado la WARNera en cada lectura futura, y el schema no tiene campo
    para contarla -- declarado en el commit). `covers_from`/`covers_to` son el
    minimo/maximo del `ts` REAL del tramo (nunca el momento de la rotacion ni
    un nombre de mes). Una celda sin ningun `latency_ms` numerico publica
    `None` en sus percentiles (ausencia declarada, no cero imputado).
    """
    rows: list[dict] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    by_cell: dict[str, list[dict]] = {}
    for row in rows:
        key = f"{row.get('backend')}|{row.get('model')}"
        by_cell.setdefault(key, []).append(row)
    cells: dict[str, dict] = {}
    for key, cell_rows in by_cell.items():
        latencies = [
            float(row["latency_ms"])
            for row in cell_rows
            if isinstance(row.get("latency_ms"), (int, float))
            and not isinstance(row.get("latency_ms"), bool)
        ]
        cells[key] = {
            "n": len(cell_rows),
            "latency_ms_p50": _nearest_rank(latencies, 50) if latencies else None,
            "latency_ms_p90": _nearest_rank(latencies, 90) if latencies else None,
            "outcome_rate": _summary_value_rates(cell_rows, "outcome"),
            "failure_class_rate": _summary_value_rates(cell_rows, "failure_class"),
        }
    tss = sorted(str(row["ts"]) for row in rows if row.get("ts"))
    return {
        "covers_from": tss[0] if tss else None,
        "covers_to": tss[-1] if tss else None,
        "by_backend_model": cells,
    }


def _rotate_scorecard_locked(path: Path) -> Path:
    """Secuencia de rotacion con el lock YA tomado (D2, D4).

    Orden: rename del activo al archivado y despues creacion EXCLUSIVA del
    activo nuevo vacio (WOT-2026-124i: antes era un temporal + `os.replace`,
    que pisaba el activo que un escritor concurrente hubiera recreado en la
    ventana; ver `_create_active_if_absent`). El resumen L2 NO vive aqui: se
    genera FUERA del lock por `_write_rotation_summary` (probe 2b del CG: el
    byte-range lock sigue anclado al fichero fisico via el handle aunque este
    renombrado, y leer el archivado con el lock vivo falla igual que M2). Un
    corte simulado entre cada par de pasos deja estado RECUPERABLE (nunca sin
    remedio):
      - corte antes del rename: activo intacto; sin archivado ni resumen; los
        temporales `*.rotate-*.tmp` de versiones anteriores se barren al
        inicio de la siguiente rotacion;
      - corte tras el rename y antes de crear el activo: archivado COMPLETO y
        visible (requisito simetrico de D11) y activo ausente -> el siguiente
        `append_scorecard` lo recrea vacio (self-heal);
      - corte durante el resumen: archivado y activo ya sanos; el resumen a
        medias queda en `*.tmp`, que no casa ni con la regex de archivados ni
        con el nombre final del resumen (nunca un L2 a medias con nombre
        definitivo).
    """
    try:
        if path.stat().st_size == 0:
            return path  # umbral cruzado pero ya vaciado por otra rotacion
    except FileNotFoundError:
        return path
    ts_name = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archived = path.with_name(f"{path.stem}.{ts_name}.jsonl")
    collision = 0
    while archived.exists():  # D2: mismo segundo bajo el mismo lock -> -1, -2...
        collision += 1
        archived = path.with_name(f"{path.stem}.{ts_name}-{collision}.jsonl")
    # Barrer temporales huerfanos de rotaciones muertas: bajo el lock no hay
    # ninguna rotacion viva en curso, todo `*.rotate-*.tmp` es residuo.
    for stale in path.parent.glob(f"{path.stem}.rotate-*.tmp"):
        with contextlib.suppress(OSError):
            stale.unlink()
    _retry_fs_op(os.rename, path, archived)  # archivado COMPLETO y visible (D11)
    # WOT-2026-124i: el activo nuevo se crea con creacion EXCLUSIVA, nunca con
    # `os.replace`. Entre el rename y este punto el activo no existe, y un
    # escritor que llegue ahi lo recrea (`OPEN_ALWAYS`/`"ab"`) y escribe su fila
    # tras revalidar el inode: el `os.replace(tmp, path)` anterior pisaba ese
    # fichero y la fila se perdia en silencio (reproducido de forma
    # determinista; mecanismo del 115/120 de CI). Con `O_EXCL`, si el activo ya
    # existe es el de ese escritor y se conserva tal cual.
    _retry_fs_op(_create_active_if_absent, path)
    return archived


def _create_active_if_absent(path: Path) -> None:
    """Crea ``path`` vacio solo si no existe (WOT-2026-124i).

    Before: ``path`` es el activo recien archivado por la rotacion.
    During: ``os.open`` con ``O_CREAT | O_EXCL`` (atomico en POSIX y Windows).
    After: ``path`` existe; si ya existia (lo recreo un escritor concurrente)
        no se toca. ``PermissionError`` propaga para que `_retry_fs_op` reintente.
    """
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
    except FileExistsError:
        return
    os.close(fd)


# WOT-2026-147a: intentos del resumen L2 si otra rotacion barre su temporal.
_SCORECARD_SUMMARY_ATTEMPTS = 4


def _write_rotation_summary(archived: Path) -> Path:
    """Resumen L2 del tramo (D6), FUERA del lock (probe 2b del CG).

    El byte-range lock del rotador sigue anclado al fichero fisico via su
    handle aunque el fichero ya este renombrado: leer el archivado dentro del
    bloque `with` falla con PermissionError 13 igual que la lectura del activo.
    Esta funcion corre DESPUES de que `_rotate_scorecard` solto el lock y cerro
    el handle, y lee desde `archived` (inmutable, fuera de todo lock). El
    resumen se escribe en temporal y se renombra atomicamente: un corte aqui
    deja el `*.tmp` huerfano (barrido de la rotacion siguiente), nunca un L2 a
    medias con su nombre definitivo.
    """
    summary = archived.with_name(_scorecard_summary_name(archived.name))
    text = (
        json.dumps(
            _scorecard_summary_payload(_read_scorecard_source_bytes(archived)),
            ensure_ascii=False,
        )
        + "\n"
    )
    # WOT-2026-147a: esta funcion corre FUERA del lock, y la rotacion de OTRO
    # hilo/proceso barre bajo su lock todo `scorecard.rotate-*.tmp`, tambien el
    # temporal vivo de este resumen: entre el `write_text` y el `os.replace` el
    # temporal puede desaparecer (`FileNotFoundError`). Cada intento reescribe un
    # temporal NUEVO desde el mismo texto; solo el ultimo fallo propaga.
    attempt = 0
    while True:
        summary_tmp = archived.with_name(
            f"scorecard.rotate-{os.getpid()}-{time.time_ns()}-summary.tmp"
        )
        summary_tmp.write_text(text, encoding="utf-8")
        try:
            _retry_fs_op(os.replace, summary_tmp, summary)
        except FileNotFoundError:
            attempt += 1
            if attempt >= _SCORECARD_SUMMARY_ATTEMPTS:
                raise
        else:
            return summary


def _scorecard_archive_sort_key(path: Path) -> tuple[str, int]:
    """Clave de orden D10 de un archivado: (timestamp, sufijo -N numerico).

    El nombre completo NO sirve como clave lexicografica: `-1` (0x2D) ordena
    ANTES que `.` (0x2E), asi que `scorecard.<ts>-1.jsonl` quedaria delante de
    `scorecard.<ts>.jsonl` cuando la rotacion base ocurrio PRIMERO. El contrato
    (D10) fija: por nombre lexicografico para el timestamp, el sufijo de
    colision NUMERICAMENTE (base=0, luego -1, -2...). El parseo va por GRUPOS
    de regex (no por split sobre `-`): el timestamp YA contiene un guion
    (`YYYYMMDD-HHMMSS`) y un split ingenuo se lo come (`int('000000-1')`).
    """
    match = re.match(
        r"^scorecard\.(\d{8}-\d{6})(?:-(\d+))?\.jsonl(?:\.gz)?$", path.name
    )
    if match is None:  # pragma: no cover - solo se llama con nombres validados
        return (path.name, 0)
    return (match.group(1), int(match.group(2) or 0))


def _list_scorecard_archives(ensemble_dir: Path) -> list[Path]:
    """Archivados del scorecard en el directorio, ORDENADOS por clave D10.

    Nunca devuelve el activo ni los resumenes L2: solo nombres que casan con
    `_SCORECARD_ARCHIVE_NAME_RE`. El orden NO es el orden de lectura (D5 ordena
    las filas por `ts` real); es el orden del `sha` combinado (D10).
    """
    if not ensemble_dir.is_dir():
        return []
    return sorted(
        (p for p in ensemble_dir.iterdir() if _SCORECARD_ARCHIVE_NAME_RE.match(p.name)),
        key=_scorecard_archive_sort_key,
    )


# Reintentos FINOS de lectura (distintos de los de D11): el byte-range lock de
# un ESCRITOR vivo (el append en curso, o el stray-append de un handle abierto
# antes de un rename) excluye la lectura por segundo handle en Windows incluso
# con `FILE_SHARE_DELETE` (probe 2 parte 2 del CG: el flag resuelve
# rename/replace/delete, NO el lock). La ventana dura sub-milisegundos: 5/15/45
# ms la cubren con holgura sin serializar lectores (el lock NUNCA lo toma el
# lector).
_SCORECARD_READ_RETRIES_S = (0.005, 0.015, 0.045)
# Reintentos de las OPERACIONES de FS de la rotacion (rename/replace): en
# Windows pueden fallar con WinError 5/32 TRANSITORIAMENTE aunque todos los
# handles abiertos compartan `FILE_SHARE_DELETE` (el byte-range lock de un
# escritor en su ventana de append, o un escaneo del antivirus). Cada operacion
# es atomica (si levanto, no ocurrio) y la secuencia D4 es recuperable en cada
# corte: reintentar SOLO la operacion fallida es seguro.
_SCORECARD_FS_RETRIES_S = (0.01, 0.03, 0.09)


def _retry_fs_op(op, /, *args):
    """Ejecuta una operacion de FS de la rotacion con reintentos finos.

    Solo reintenta `PermissionError` (WinError 5/32 transitorio); cualquier
    otro error propaga igual (y los cortes simulados de los tests D4 usan
    OSError generico justo para no ser reintentados). POSIX pasa directo.
    """
    if msvcrt is None:
        return op(*args)
    for attempt in range(len(_SCORECARD_FS_RETRIES_S) + 1):
        try:
            return op(*args)
        except PermissionError:  # noqa: PERF203 - reintento fino deliberado
            if attempt >= len(_SCORECARD_FS_RETRIES_S):
                raise
            time.sleep(_SCORECARD_FS_RETRIES_S[attempt])
    raise PermissionError(f"{op} no convergio")  # pragma: no cover


def _read_scorecard_source_bytes(path: Path) -> bytes:
    """Bytes crudos de una fuente, `.jsonl` o `.jsonl.gz` (D8, transparente).

    En Windows abre con `FILE_SHARE_DELETE` (probe 4 del CG en sentido
    inverso: un handle de lectura SIN el flag bloquea el rename/replace del
    rotador) y reintenta ante `PermissionError` del byte-range lock de un
    escritor vivo (ver `_SCORECARD_READ_RETRIES_S`). POSIX: `read_bytes()` de
    siempre (flock es advisory y no bloquea lecturas). Sirve para el ACTIVO y
    para los ARCHIVADOS (el stray-append de un handle anterior a un rename
    puede dejar su lock vivo sobre el fichero fisico ya renombrado).
    """
    gz = path.name.endswith(".gz")
    for attempt in range(len(_SCORECARD_READ_RETRIES_S) + 1):
        try:
            if gz:
                with gzip.open(path, "rb") as f:
                    return f.read()
            if msvcrt is not None:
                f = _win32_open_share_delete(path, create=False)
                try:
                    return f.read()
                finally:
                    f.close()
            return path.read_bytes()
        except PermissionError:  # noqa: PERF203 - reintento fino deliberado
            if attempt >= len(_SCORECARD_READ_RETRIES_S):
                raise
            time.sleep(_SCORECARD_READ_RETRIES_S[attempt])
    raise OSError(f"lectura de {path} no convergio")  # pragma: no cover


def _parse_scorecard_source(raw: bytes, *, name: str, strict: bool) -> list[dict]:
    """Parsea las filas de UNA fuente con la politica por tipo (D5, enmienda).

    - strict=True (el ACTIVO): `json.loads` por linea SIN capturar, igual que
      `_read_scorecard` hoy -- una linea invalida LANZA (la corrupcion del
      ledger activo es un estado de crash que no se calla).
    - strict=False (ARCHIVADOS, inmutables): tolerante SIEMPRE -- la linea
      invalida se cuenta y SALTA con WARN nombrando fichero y numero de linea;
      un archivado truncado por un crash previo no puede repararse y un lector
      estricto ahi romperia el guard PARA SIEMPRE. Las lineas vacias se saltan
      en silencio en ambos casos (comportamiento preservado).
    """
    text = raw.decode("utf-8", errors="strict" if strict else "replace")
    rows: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        if not strict:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                print(
                    f"[scorecard-archive] WARN fila ilegible en {name}:{lineno} "
                    f"saltada: {exc}",
                    file=sys.stderr,
                )
                continue
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                print(
                    f"[scorecard-archive] WARN fila no-objeto en {name}:{lineno} "
                    "saltada",
                    file=sys.stderr,
                )
            continue
        rows.append(json.loads(line))
    return rows


def _active_scorecard_identity(path: Path) -> tuple[int, int] | None:
    """Identidad del activo (D11, criterio EXACTO del plan): (st_size, mtime_ns).

    La MISMA tupla en POSIX y Windows -- NUNCA `st_ino`: su inestabilidad medida
    en Windows tras `os.replace` es la pieza que la enmienda cierra. Un rename
    real no se detecta comparando esta tupla en aislamiento (el lector abre por
    RUTA): se detecta por el RELISTADO del directorio en el protocolo.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _scorecard_snapshot_stable(
    id1: tuple[int, int] | None,
    id2: tuple[int, int] | None,
    archives1: list[str],
    archives2: list[str],
) -> bool:
    """Criterio de estabilidad del protocolo D11 (con la correccion del plan).

    Reintenta si el conjunto de archivados cambio; si el activo aparecio o
    desaparecio; si su tamano DISMINUYO; o si el tamano se mantuvo con
    `mtime_ns` distinto (reescritura in situ). Crecer con `mtime_ns` avanzado
    es APPEND BENIGNO: el lector devuelve la instantanea del paso 1.
    """
    if archives1 != archives2:
        return False
    if id1 == id2:
        return True
    if id1 is None or id2 is None:
        return False
    size1, _mtime1 = id1
    size2, _mtime2 = id2
    return size2 > size1


def _scorecard_snapshot_rows(project_root: Path) -> list[dict]:
    """Filas del scorecard (activo + archivados) bajo el protocolo D11.

    Un intento = (1) identidad del activo + lectura del activo (ESTRICTO);
    (2) listado y lectura de los archivados (TOLERANTES, WARN nombrado);
    (3) re-identidad del activo y re-listado. Reintenta (50/100/200 ms) si el
    conjunto de archivados cambio, la identidad del activo cambio sin ser
    append benigno, o el tamano disminuyo. Agotados los 3 reintentos, lanza
    `ScorecardRotationRaceError` (se propaga; NINGUN exit code nuevo del
    guard). El requisito simetrico lo cumple la rotacion: el archivado queda
    visible y COMPLETO (rename) antes de vaciar/reemplazar el activo.

    Un activo que desaparece ENTRE el stat y la lectura (ventana del rename de
    una rotacion concurrente) se trata como activo ausente en ESE intento: el
    re-listado + re-identidad del mismo intento fuerza el reintento si la
    rotacion aun no repuso el activo, y una instantanea consistente
    (sin-activo + esos archivados) si ya repuso todo. Un `PermissionError`
    transitorio (stat/open en la ventana rename/replace, o el byte-range lock
    de un escritor que agoto los reintentos finos) REINTENTA al nivel de
    intento con las mismas esperas de D11; solo se propaga si agota.
    """
    active_path = project_root / SCORECARD_REL
    ensemble_dir = active_path.parent
    attempts = len(_SCORECARD_RETRY_DELAYS_S) + 1
    for attempt in range(attempts):
        try:
            return _scorecard_snapshot_rows_attempt(active_path, ensemble_dir)
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
        except _ScorecardUnstableError:
            if attempt + 1 >= attempts:
                raise ScorecardRotationRaceError(
                    "scorecard.jsonl no se estabilizo durante la lectura "
                    "unificada tras 3 reintentos (rotacion concurrente): "
                    "identidad del activo o conjunto de archivados cambio en "
                    "cada intento. Reintenta la operacion; NINGUN exit code "
                    "nuevo del guard (WOT-2026-079a D11)."
                ) from None
        time.sleep(_SCORECARD_RETRY_DELAYS_S[attempt])
    raise ScorecardRotationRaceError(  # pragma: no cover - inalcanzable
        "scorecard.jsonl: intentos de lectura agotados (WOT-2026-079a D11)."
    )


def _scorecard_snapshot_rows_attempt(
    active_path: Path, ensemble_dir: Path
) -> list[dict]:
    """UN intento del protocolo D11 (cuerpo de `_scorecard_snapshot_rows`)."""
    # Listar ANTES de leer el activo (WOT-2026-069k): una rotacion entre ambos
    # pasos cambia el listado final y fuerza el reintento. Al reves, sus filas
    # salian dos veces si el activo nuevo ya superaba el tamano del leido.
    archives1 = [p.name for p in _list_scorecard_archives(ensemble_dir)]
    id1 = _active_scorecard_identity(active_path)
    try:
        active_raw = _read_scorecard_source_bytes(active_path) if id1 else b""
    except FileNotFoundError:
        active_raw = None  # el rename de una rotacion se colo en la ventana
    # strict ante linea invalida del ACTIVO: lanza igual que hoy (D5). La
    # lectura estricta FUERA del lock es el riesgo preexistente de
    # `_read_scorecard` (medido en el contrato): no se amplia aqui.
    active_rows = (
        _parse_scorecard_source(active_raw or b"", name=active_path.name, strict=True)
        if active_raw is not None and id1
        else []
    )
    archived_rows: list[dict] = []
    for archive_name in archives1:
        archive_path = ensemble_dir / archive_name
        archived_rows.extend(
            _parse_scorecard_source(
                _read_scorecard_source_bytes(archive_path),
                name=archive_name,
                strict=False,
            )
        )
    id2 = _active_scorecard_identity(active_path)
    archives2 = [p.name for p in _list_scorecard_archives(ensemble_dir)]
    effective_id1 = id1 if active_raw is not None else None
    if _scorecard_snapshot_stable(effective_id1, id2, archives1, archives2):
        # D5: orden CRONOLOGICO por `ts` real de cada fila, nunca por
        # `Path.glob()` ni por nombre de fichero. Sort estable: filas con
        # el mismo `ts` (o sin el: "" ordena primero, "el mas antiguo",
        # mismo criterio que `regenerate_backend_status`) conservan el
        # orden de lectura archivados-antes/activo-ultimo.
        return sorted(
            [*archived_rows, *active_rows],
            key=lambda row: str(row.get("ts") or ""),
        )
    raise _ScorecardUnstableError()


class _ScorecardUnstableError(Exception):
    """Senal INTERNA: la instantanea del intento no estabilizo (D11)."""


class ScorecardRotationRaceError(RuntimeError):
    """D11: la lectura unificada no estabilizo tras 3 reintentos.

    Se PROPAGA tal cual (sin exit code nuevo del guard): el mensaje fijo
    explica el reintento y la causa. La pieza mas incierta del diseno
    (`st_ino` en Windows) quedo cerrada por la correccion del plan: la
    identidad del activo es `(st_size, mtime_ns)` en TODAS las plataformas.
    """


def read_scorecard_unified(project_root: Path) -> Iterator[dict]:
    """Lectura UNIFICADA del scorecard: archivados + activo, orden por `ts` (D5/D7).

    Nombre y firma FIJADOS por `T-079A-001`/`DEC-079A-001` (Decision 1): vive
    aqui, es la UNICA excepcion al Forbidden Surface de `WOT-2026-055o` y
    `phase_value_report.py` la consume en vez de parsear por su cuenta. El
    ACTIVO es estricto (lanza ante linea invalida, igual que hoy); los
    ARCHIVADOS son SIEMPRE tolerantes (WARN nombrado con fichero y linea).
    Soporta transparentemente `.jsonl` y `.jsonl.gz` (D8). Bajo rotacion
    concurrente aplica el protocolo de reintentos de D11 y puede lanzar
    `ScorecardRotationRaceError`.

    Before: `project_root` es el destino-rol con `.agent/runtime/ensemble/`.
    During: protocolo D11 (leer activo+archivados, re-verificar identidad y
        listado, hasta 3 reintentos), orden cronologico por `ts` real.
    After: Iterator[dict] sobre la instantanea consistente; sin escrituras.
    """
    return iter(_scorecard_snapshot_rows(project_root))


def medir_cita_ronda(
    texto: str,
    *,
    motor_root: Path,
    project_root: Path,
    commit_sha: str,
    salida: Path | None = None,
) -> str:
    """Mide una cita de ronda sin impedir el registro ante fallos.

    Before: `texto` es la respuesta y las raices identifican motor y destino.
    During: resuelve la salida y delega la verificacion en el filtro de citas.
    After: devuelve el estado de cita o `no_medible` si la medicion falla.
    """
    try:
        salida_resuelta = salida.resolve() if salida is not None else None
        raices = [motor_root, project_root]
        if salida_resuelta is not None:
            raices.append(salida_resuelta.parent)
        return lens_cites.medir_cita(
            texto,
            commit_sha=commit_sha,
            raices_git=(motor_root, project_root),
            raices=raices,
            salida=salida_resuelta,
        )
    except Exception:
        return "no_medible"


def _lineas_citas(filas: Iterator[dict] | Sequence[dict]) -> list[str]:
    """Resume las citas acumuladas por total y por backend.

    Before: `filas` contiene filas de scorecard, posiblemente con campos ausentes.
    During: cuenta solo estados de cita no nulos y ordena las claves de backend.
    After: devuelve las lineas exactas del resumen de citas.
    """
    rows = [fila for fila in filas if fila.get("cita") is not None]
    keys = sorted({fila.get("backend_key") or "-" for fila in rows})

    def counts(selected: Sequence[dict]) -> str:
        total = len(selected)
        con_bloque = sum(fila.get("cita") in {"ok", "no_verifica"} for fila in selected)
        sin_bloque = sum(fila.get("cita") == "sin_bloque" for fila in selected)
        no_verifica = sum(fila.get("cita") == "no_verifica" for fila in selected)
        no_medible = sum(fila.get("cita") == "no_medible" for fila in selected)
        return (
            f"vistas={total} con_bloque={con_bloque} sin_bloque={sin_bloque} "
            f"no_verifica={no_verifica} no_medible={no_medible}"
        )

    lines = [f"CITAS total: {counts(rows)}"]
    lines.extend(
        f"CITAS {key}: {counts([fila for fila in rows if (fila.get('backend_key') or '-') == key])}"
        for key in keys
    )
    return lines


def avisar_cita(project_root: Path, cita: str | None) -> None:
    """Emite el aviso de cita y el acumulado por stderr.

    Before: `cita` es el estado de la ronda recien registrada o `None`.
    During: imprime el formato para estados no validos y siempre intenta sumar filas.
    After: no propaga excepciones de lectura ni de formateo del scorecard.
    """
    if cita is None:
        return
    try:
        if cita != "ok":
            print(lens_cites.aviso_cita(cita), file=sys.stderr)
        for line in _lineas_citas(read_scorecard_unified(project_root)):
            print(line, file=sys.stderr)
    except Exception as exc:
        with contextlib.suppress(Exception):
            print(
                f"AVISO CITAS: no se pudo sumar ({type(exc).__name__})", file=sys.stderr
            )


def _scorecard_sha256_unified(project_root: Path) -> str:
    """Formula del `sha` combinado (D10) bajo el mismo protocolo D11.

    Sin archivados: `sha256(bytes del activo).hexdigest()` EXACTO (identidad
    con el `_read_scorecard` historico; activo ausente o vacio -> `H(b"")`).
    Con archivados: `sha256("\\n".join(H(f) for f in ordenados)).hexdigest()`,
    delimitador `\\n`, archivados por la clave D10 (timestamp lexicografico,
    sufijo `-N` numerico) y el ACTIVO AL FINAL. Declarado (D10): los
    `scorecard_sha256` guardados en artefactos derivados quedan OBSOLETOS
    hasta su regeneracion normal; la rotacion NO los regenera.

    Nota de coste declarada (D13): las filas (`read_scorecard_unified`) y este
    hash hacen DOS pasadas de lectura independientes; bajo rotacion concurrente
    pueden salir de instantaneas adyacentes (el `sha` es metadato de staleness
    que el consumidor recomputa, no una clave de integridad fila a fila).
    """
    active_path = project_root / SCORECARD_REL
    ensemble_dir = active_path.parent
    attempts = len(_SCORECARD_RETRY_DELAYS_S) + 1
    for attempt in range(attempts):
        try:
            return _scorecard_sha256_attempt(active_path, ensemble_dir)
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
        except _ScorecardUnstableError:
            if attempt + 1 >= attempts:
                raise ScorecardRotationRaceError(
                    "scorecard.jsonl no se estabilizo durante el calculo del "
                    "sha combinado tras 3 reintentos (rotacion concurrente): "
                    "identidad del activo o conjunto de archivados cambio en "
                    "cada intento (WOT-2026-079a D10/D11)."
                ) from None
        time.sleep(_SCORECARD_RETRY_DELAYS_S[attempt])
    raise ScorecardRotationRaceError(  # pragma: no cover - inalcanzable
        "scorecard.jsonl: intentos del sha agotados (WOT-2026-079a D10/D11)."
    )


def _scorecard_sha256_attempt(active_path: Path, ensemble_dir: Path) -> str:
    """UN intento del sha combinado (cuerpo de `_scorecard_sha256_unified`)."""
    # Mismo orden que `_scorecard_snapshot_rows_attempt`, por la misma razon.
    archives1 = [p.name for p in _list_scorecard_archives(ensemble_dir)]
    id1 = _active_scorecard_identity(active_path)
    try:
        active_raw = _read_scorecard_source_bytes(active_path) if id1 else b""
    except FileNotFoundError:
        active_raw = None
    archive_raws = [
        _read_scorecard_source_bytes(ensemble_dir / name) for name in archives1
    ]
    id2 = _active_scorecard_identity(active_path)
    archives2 = [p.name for p in _list_scorecard_archives(ensemble_dir)]
    effective_id1 = id1 if active_raw is not None else None
    if _scorecard_snapshot_stable(effective_id1, id2, archives1, archives2):
        if not archive_raws:
            # D10, identidad EXACTA con hoy: sin archivados el sha es
            # sha256(bytes del activo) -- NUNCA el join de un solo
            # elemento (eso seria sha256(H(activo)), OTRO valor).
            return hashlib.sha256(active_raw or b"").hexdigest()
        # `archive_raws` ya sigue el orden de `archives1`, y
        # `_list_scorecard_archives` devuelve las rutas en el ORDEN D10
        # (timestamp lexicografico, sufijo -N numerico): no se re-ordena.
        digests = [hashlib.sha256(raw).hexdigest() for raw in archive_raws]
        digests.append(hashlib.sha256(active_raw or b"").hexdigest())
        return hashlib.sha256("\n".join(digests).encode("utf-8")).hexdigest()
    raise _ScorecardUnstableError()


def _read_scorecard(project_root: Path) -> tuple[list[dict], str]:
    """(rows, sha) del scorecard UNIFICADO (D7, enmienda): misma firma que hoy.

    Las filas pasan SIEMPRE por el nombre de modulo `read_scorecard_unified`
    (activo+archivados, orden por `ts`): la busqueda se resuelve en cada
    llamada sobre el namespace del modulo, de modo que la mutacion de D12
    (`monkeypatch.setattr(ensemble_dispatch, "read_scorecard_unified", <stub
    activo-solo>)`) produzca el veredicto 0-rondas que la prueba de la ruta de
    produccion espera, sobre el MISMO objeto de funcion que
    `check_loop_execution.py` y `pool_permanence_metric.py` importaron por
    nombre plano. NINGUNO de los dos ficheros se edita: heredan la lectura
    unificada por esta reescritura interna.
    """
    rows = list(read_scorecard_unified(project_root))
    return rows, _scorecard_sha256_unified(project_root)


def append_fallback_event(project_root: Path, event: dict) -> Path:
    """Append-only de un evento de FALLBACK (WOT-2026-083b), mismo patron de
    lock+write unico que `append_scorecard` pero esquema propio (no reutiliza
    `SCORECARD_FIELDS`: es un evento de DECISION, no una fila de ronda).

    Campos esperados: `ts`, `ticket`, `loop_id`, `phase`, `failed_profile`,
    `failed_backend`, `failure_class`, `failure_detail` (texto truncado),
    `fallback_profile`, `fallback_backend`, `fallback_backend_key`,
    `challenge_nonce` (H3, campo 12, opcional: `None` en rondas
    exploratorias sin gobierno). La llave de correlacion con
    `scorecard.jsonl` es el PAR `(challenge_nonce, failed_profile)` --
    el nonce SOLO no distingue dos intentos de sustitucion encadenados
    dentro de la misma ronda (misma sesion 2026-09-29, Seccion 0-bis de
    `PROPUESTA_h3_fuente_unica_failure_class.md`). Se normalizan por
    presencia (`event.get(k)`) para que un evento incompleto
    no rompa el append -- mejor un campo `None` visible que perder la fila.

    FUENTE UNICA DE `failure_class` (H3, declaracion normativa): este
    escritor es el UNICO productor autorizado de `failure_class` en
    cualquier esquema persistido; su unico valor proviene de
    `_classify_transport_failure`. Ningun consumidor (cuarentena,
    ranking, avisos) debe re-derivar la clase por su cuenta desde
    `scorecard.jsonl::failure_mode` (texto libre, dominio distinto).
    """
    path = project_root / FALLBACK_EVENTS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = (
        "ts",
        "ticket",
        "loop_id",
        "phase",
        "failed_profile",
        "failed_backend",
        "failure_class",
        "failure_detail",
        "fallback_profile",
        "fallback_backend",
        "fallback_backend_key",
        "challenge_nonce",
    )
    normalized = {k: event.get(k) for k in fields}
    payload = (json.dumps(normalized, ensure_ascii=False) + "\n").encode("utf-8")
    with open(path, "ab") as f, _locked_for_append(f):
        f.write(payload)
        f.flush()
    return path


def emit_nonce(
    project_root: Path,
    *,
    commit_sha: str,
    loop_id: str,
    issuer_role: str,
    issuer_backend_key: str,
    nonce: str | None = None,
    resolved_against: str | None = None,
    unregistered_reason: str | None = None,
) -> tuple[str, Path]:
    """Emite (registra) un challenge_nonce ANTES de un fan-out de gobierno.

    WOT-2026-040b. El nonce nace AQUI, en un paso SEPARADO del fan-out, para que
    `check_loop_execution` pueda exigir que cada receipt de ronda copie un nonce
    que ya existia en `emitted_nonces.jsonl`. La independencia es OPERACIONAL, no
    criptografica (adjudicado por Codex 2026-07-24): en dogfooding el mismo agente
    puede encarnar orquestador y ejecutor, asi que esto NO prueba "otro actor" --
    prueba "paso previo separado, no derivable de los receipts". Por eso el gate
    tambien excluye `issuer_backend_key` del recuento de N lentes distintas: quien
    emite no cuenta como quien ejecuta.

    Before: `project_root` es el destino-rol (no el motor); `commit_sha`/`loop_id`
        identifican el fan-out; `issuer_role`/`issuer_backend_key` declaran quien
        emite (p.ej. orchestrator / BA01). `nonce` se genera si no se pasa.
    During: genera un nonce aleatorio (secrets.token_hex, si no se dio uno) y
        APPENDEA UNA fila con los `EMITTED_NONCE_FIELDS` bajo lock exclusivo del SO
        (mismo mecanismo que el scorecard). `issued_before_ts == ts` de emision.
    After: retorna `(nonce, path)`. La fila es la unica prueba de que la ceremonia
        previa ocurrio; sin ella, un receipt con ese nonce es un nonce fabricado.
        Si hubo escape para un loop_id no registrado, la fila conserva el motivo.
    """
    if nonce is None:
        nonce = secrets.token_hex(16)
    ts = _now_iso()
    row = {
        "ts": ts,
        "issuer_role": issuer_role,
        "issuer_backend_key": issuer_backend_key,
        "issued_before_ts": ts,
        "commit_sha": commit_sha,
        "loop_id": loop_id,
        "challenge_nonce": nonce,
        "resolved_against": resolved_against,
        "unregistered_reason": unregistered_reason,
    }
    path = project_root / EMITTED_NONCES_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {k: row.get(k) for k in EMITTED_NONCE_FIELDS}
    payload = (json.dumps(normalized, ensure_ascii=False) + "\n").encode("utf-8")
    with open(path, "ab") as f, _locked_for_append(f):
        f.write(payload)
        f.flush()
    return nonce, path


def read_emitted_nonces(project_root: Path) -> list[dict]:
    """Filas de emision del destino-rol (vacio si el fichero no existe).

    Lectura ESTRICTA de UTF-8: un fichero ilegible NO se lee "a la fuerza" a
    mojibake (que dejaria cero nonces = todo receipt rechazado en falso). Una
    linea corrupta se salta con aviso, nunca se inventa un nonce.
    """
    path = project_root / EMITTED_NONCES_REL
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            print(f"[WARN] fila de nonce ilegible, saltada: {exc}", file=sys.stderr)
    return rows


# WOT-2026-086b: `failure_mode` de filas `ronda` en las que la lente NUNCA
# recibio el contenido -- el intento lo rechazo el propio dispatcher antes de
# llamar al proveedor. Se registran (el intento es auditable) pero no son
# muestra de la calidad de la lente.
_CALLER_ERROR_FAILURE_MODES = frozenset({"usage-error", "missing-nonce"})


def _is_non_sample_round(row: dict) -> bool:
    """True si la fila `ronda` no mide la calidad de la lente.

    Before: `row` es una fila del scorecard; `failure_mode` es texto libre o None.
    During: puro. Dos clases: error del llamante (`_CALLER_ERROR_FAILURE_MODES`,
        igualdad exacta) y cuota agotada (algun `_QUOTA_MARKERS` en el texto,
        los mismos que usa `_classify_transport_failure`). Un fallo de red o un
        silencio real SI son muestra: la lente recibio el contenido y no aporto.
    After: bool. Medido 2026-09-29: 5 filas `usage-error` de `contract_audit`
        fabricaban un lider fantasma nan qwen3.6 con tasa 0.0.
    """
    failure_mode = row.get("failure_mode") or ""
    if failure_mode in _CALLER_ERROR_FAILURE_MODES:
        return True
    lowered = failure_mode.lower()
    # Bucle L720 sobre f8f208a (4/4 lentes API): un marcador de cuota solo
    # significa cuota en una fila de TRANSPORTE fallido, cuyo texto escribio el
    # proveedor; en cualquier otra fila es texto libre y la ronda es muestra.
    if not lowered.startswith("transport_failed"):
        return False
    # WOT-2026-086d: las filas del canal `agent` llevan la CLASE, no el texto.
    if _FAILURE_CLASS_QUOTA in lowered:
        return True
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _adjudicated_cells(rows: list[dict]) -> dict:
    """Ultima adjudicacion por (ticket, ronda, rol); supersede pisa por orden.

    Una `ronda` con `outcome=no-aportacion` cuenta como adjudicada salvo que
    `_is_non_sample_round` la descarte (WOT-2026-086b): antes entraba por
    `setdefault` y ademas OCUPABA la clave, tapando una ronda real posterior.
    """
    adjudicated: dict = {}
    for row in rows:
        key = (row.get("ticket"), row.get("ronda"), row.get("rol"))
        if row.get("event") in ("adjudicacion", "supersede"):
            if row.get("outcome") in ADJUDICATED_OUTCOMES:
                adjudicated[key] = row
        elif (
            row.get("event") == "ronda"
            and row.get("outcome") == "no-aportacion"
            and not _is_non_sample_round(row)
        ):
            adjudicated.setdefault(key, row)
    return adjudicated


def regenerate_leaders(project_root: Path) -> Path:
    """Proyeccion DERIVADA del scorecard: nunca editada a mano, regenerable.

    Lider por task_type SOLO con n>=LEADER_MIN_N; por debajo, 'sin lider,
    rotar'. Incluye hash sha256 de la fuente (proyeccion desfasada =
    detectable) y la politica de exploracion como campo del artefacto.

    IDENTIDAD DE CELDA: `backend|model`, y `model=None` NO es un dato ausente
    ------------------------------------------------------------------------
    La celda de ranking es `f"{backend}|{model}"`. Para `claude` y `codex`,
    `model` es None POR DISENO: son UN backend, independientemente de que modelo
    corran por dentro. `agents.json` lo declara asi en el registro (BA01 =
    `{backend: claude, model: None}`), y por eso una fila `codex|None` es la
    identidad CORRECTA y COMPLETA de ese backend, no una identidad perdida.

    Los backends multi-modelo SI se distinguen por modelo: `nan_api` produce
    cuatro celdas (`nan_api|qwen3.6`, `nan_api|gemma4`, ...) porque ahi el modelo
    ES el discriminante -- son lentes distintas que comparten transporte.

    Corolario para quien lea el scorecard: al medir adjudicaciones, filtra SIEMPRE
    por `event`. Las filas de `ronda` llevan `model` y `backend_key`; las de
    `adjudicacion` llevan `model` pero NO `backend_key`, y para claude/codex ese
    `model` es None. Mezclar ambos eventos hace ver un "split" que no existe:
    medido 2026-09-04, `codex|gpt-5.4` aparece 200 veces en RONDAS y CERO en
    adjudicaciones. Tres diagnosticos falsos seguidos salieron de no filtrar por
    evento; ninguno era un defecto del ranking.
    """
    rows, sha = _read_scorecard(project_root)
    per_type: dict = {}
    for row in _adjudicated_cells(rows).values():
        task_type = row.get("task_type") or "desconocido"
        cells = per_type.setdefault(task_type, {})
        # `model=None` es la identidad correcta de claude/codex (un backend, sin
        # discriminar modelo), no un campo perdido. Ver docstring de esta funcion.
        cell_key = f"{row.get('backend')}|{row.get('model')}"
        cell = cells.setdefault(
            cell_key,
            {
                "backend": row.get("backend"),
                "model": row.get("model"),
                "n": 0,
                "adoptadas": 0,
                "falsos": 0,
            },
        )
        cell["n"] += 1
        if row.get("outcome") == "adoptada":
            cell["adoptadas"] += 1
        if row.get("outcome") in ("falso-positivo", "error-factual"):
            cell["falsos"] += 1

    por_task_type: dict = {}
    for task_type, cells in per_type.items():
        best = max(
            cells.values(),
            key=lambda c: (c["adoptadas"] / c["n"] if c["n"] else 0.0, c["n"]),
        )
        if best["n"] >= LEADER_MIN_N:
            por_task_type[task_type] = {
                "lider": {"backend": best["backend"], "model": best["model"]},
                "n_muestras": best["n"],
                "tasa_adoptadas": round(best["adoptadas"] / best["n"], 3),
                "falsos": best["falsos"],
            }
        else:
            por_task_type[task_type] = {
                "lider": None,
                "nota": f"sin lider, rotar (n={best['n']} < {LEADER_MIN_N})",
                "n_muestras": best["n"],
            }

    out = {
        "generated_at": _now_iso(),
        "scorecard_sha256": sha,
        "leader_min_n": LEADER_MIN_N,
        "exploration_policy": EXPLORATION_POLICY,
        "por_task_type": por_task_type,
        "derivado": "NUNCA editar a mano: regenerado desde scorecard.jsonl",
    }
    out_path = project_root / LEADERS_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out_path


# WOT-2026-055o: proyeccion hermana de `backend_leaders.json`, misma regla
# (derivada del scorecard, nunca editada a mano, regenerable).
BACKEND_STATUS_REL = Path(".agent/runtime/ensemble/backend_status.json")


def regenerate_backend_status(project_root: Path, *, config: dict) -> Path:
    """Ultima fila de EXPLORACION por `backend_key` -> `backend_status.json`.

    WOT-2026-055o. Responde a "que backends estan vivos HOY" sin que un agente
    frio tenga que correr los smoke tests el (y gastar la cuota de todos).

    Before: `project_root` es el destino-rol con `scorecard.jsonl`; `config`
        es la config del motor (`ensemble_profiles`) usada SOLO para derivar
        el nombre de perfil a partir de `backend_key` -- el scorecard no
        guarda el nombre del perfil, solo su clave.
    During: filtra `task_type == "exploracion"` y conserva, POR `backend_key`,
        la fila con `ts` mas reciente (append-only: un `ts` ISO-8601 UTC se
        ordena lexicograficamente igual que cronologicamente; en empate gana
        la ULTIMA en el fichero). `ts` ausente/vacio ordena el mas antiguo.
    After: escribe `BACKEND_STATUS_REL` con `generated_at`,
        `scorecard_sha256` (misma atestacion de staleness que
        `backend_leaders.json`), `freshness_hours_declared` (umbral que el
        consumidor debe comparar contra `checked_at`, propuesto 24h -- el
        artefacto DECLARA la frescura, nunca la asume) y `backends`, una
        entrada por perfil con `{backend_key, profile, backend, model, alive,
        latency_ms, checked_at, failure_mode}`. Retorna la ruta.
    """
    rows, sha = _read_scorecard(project_root)
    profile_by_key = {
        prof.get("backend_key"): name
        for name, prof in selectable_profiles(config).items()
        if prof.get("backend_key")
    }
    best: dict[str, dict] = {}
    for row in rows:
        if row.get("task_type") != "exploracion":
            continue
        key = row.get("backend_key")
        if not key:
            continue
        prev = best.get(key)
        ts = row.get("ts") or ""
        if prev is None or ts >= (prev.get("ts") or ""):
            best[key] = row
    backends = []
    for key in sorted(best):
        row = best[key]
        backends.append(
            {
                "backend_key": key,
                "profile": profile_by_key.get(key),
                "backend": row.get("backend"),
                "model": row.get("model"),
                "alive": row.get("outcome") == "alive",
                "latency_ms": row.get("latency_ms"),
                "checked_at": row.get("ts"),
                "failure_mode": row.get("failure_mode"),
            }
        )
    out = {
        "generated_at": _now_iso(),
        "scorecard_sha256": sha,
        "freshness_hours_declared": 24,
        "backends": backends,
        "derivado": "NUNCA editar a mano: regenerado desde scorecard.jsonl "
        "(ensemble_dispatch.py status)",
    }
    out_path = project_root / BACKEND_STATUS_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out_path


# ---------------------------------------------------------------------------
# Cuarentena de backends/perfiles con expiracion
# (PROPUESTA_cuarentena_backends_con_expiracion.md; ronda adversarial
# EXPLORATORY-quarantine-design, 8 hallazgos, incorporados al diseno).
# Artefacto DERIVADO de `fallback_events.jsonl` -- H3: esa fuente es la UNICA
# que porta `failure_class`; `scorecard.jsonl` NO lo tiene y nunca se
# re-deriva la clase aqui (declaracion de fuente unica en FALLBACK_EVENTS_REL).
# ---------------------------------------------------------------------------
QUARANTINE_REL = Path(".agent/runtime/ensemble/backend_quarantine.json")

# Caso B del diseno (sin fecha explicita del proveedor): TTL corto. Borrador
# de sesion declarado (no barrido); 1h acota el danio de un sobre-bloqueo si
# la clasificacion es imperfecta (hallazgo 3 de la ronda: `quota_exhausted`
# no prueba por si solo que la CUENTA sea compartida).
_QUARANTINE_TTL = timedelta(hours=1)


# WOT-2026-086k: los TRES formatos reales de hora de reset de `codex.exe`
# 0.153.4, expresados en hora LOCAL del evento (no UTC). El mes y AM/PM se
# resuelven con regex y esta tabla fija: `%b`/`%p` de `strptime` dependen del
# locale del proceso (Windows en espanol) y darian `ValueError` o un valor
# equivocado sin avisar.
_CODEX_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
# "try again" sin distinguir mayusculas; el banner REAL es la ULTIMA mencion,
# porque codex hace eco del prompt y este puede traer una mencion anterior.
_TRY_AGAIN_RE = re.compile(r"try again\b", re.IGNORECASE)
# "... try again at Jul 28th, 2026 7:56 PM": fecha explicita ABSOLUTA (el
# sufijo ordinal se descarta; el ancla del evento no decide si ya paso).
_CODEX_DATE_RE = re.compile(
    r"at\s+([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})\s+"
    r"(\d{1,2}):(\d{2})\s*([AaPp])\.?[Mm]\.?",
    re.IGNORECASE,
)
# "... try again at 3:05 PM": solo-hora, localizada en la fecha del EVENTO.
_CODEX_HOUR_RE = re.compile(
    r"at\s+(\d{1,2}):(\d{2})\s*([AaPp])\.?[Mm]\.?",
    re.IGNORECASE,
)


def _codex_hour_24(hour: str, meridiem: str) -> int:
    """12h -> 24h: 12 AM = 00, 12 PM = 12; PM suma 12 salvo a las 12."""
    h = int(hour)
    if h == 12:
        h = 0
    if meridiem.lower() == "p":
        h += 12
    return h


def _codex_reset_at(
    tail: str, local: datetime, zone, event_ts: datetime
) -> datetime | None:
    """Hora de reset de codex en `tail` (texto tras la ULTIMA mencion).

    `local`/`zone` son la fecha y la zona LOCAL del evento; `event_ts` es el
    ancla UTC. La fecha explicita es ABSOLUTA; la solo-hora se localiza sobre la
    fecha local del evento y, si ya paso (`<= event_ts`), -> `None` (jamas "+1
    dia"). Sin hora ("later") -> `None` (cae al TTL por defecto).
    """
    date_m = _CODEX_DATE_RE.search(tail)
    if date_m:
        month = _CODEX_MONTHS.get(date_m.group(1).lower()[:3])
        if month is None:
            return None
        hour = _codex_hour_24(date_m.group(4), date_m.group(6))
        try:
            naive = datetime(
                int(date_m.group(3)),
                month,
                int(date_m.group(2)),
                hour,
                int(date_m.group(5)),
            )
        except ValueError:
            return None
        return naive.replace(tzinfo=zone).astimezone(timezone.utc)
    hour_m = _CODEX_HOUR_RE.search(tail)
    if hour_m:
        hour = _codex_hour_24(hour_m.group(1), hour_m.group(3))
        try:
            naive = datetime(
                local.year, local.month, local.day, hour, int(hour_m.group(2))
            )
        except ValueError:
            return None
        candidate = naive.replace(tzinfo=zone)
        if candidate <= event_ts:
            return None
        return candidate.astimezone(timezone.utc)
    # "or try again later." (sin hora) u otra forma no reconocida -> TTL.
    return None


def _parse_provider_reset_at(
    detail: str | None,
    event_ts: datetime,
    *,
    tz=None,
) -> datetime | None:
    """Hora de reset del proveedor dentro de `failure_detail`.

    WOT-2026-086k (`DEC-086K-001`, Decision 1).

    Before: `detail` es el `failure_detail` persistido en un evento de
        fallback (texto libre). `event_ts` es OBLIGATORIO: el `ts` del EVENTO
        de fallo (lo que devuelve `_iso_or_now`), un `datetime` tz-aware en
        UTC. `tz` es la zona en que codex emitio la hora local (`None` = zona
        local del sistema; NUNCA se consulta el reloj).
    During: parser puro, sin I/O ni reloj. Si hay menciones de `try again`,
        manda la ULTIMA (el eco del prompt puede traer una anterior) y se
        reconocen las 3 variantes de codex: solo-hora, con fecha explicita y
        "later" sin hora. Sin menciones, conserva el Caso A historico
        (`YYYY-MM-DD HH:MM`, UTC). Mes y AM/PM por regex y tabla fija, nunca
        `strptime` (depende del locale).
    After: `datetime` aware-UTC, o `None` si no hay hora legible. `None` no es
        error: la causa cae al TTL por defecto. Regla del solo-hora: si esa
        hora local ya paso respecto al EVENTO (`<= event_ts`) -> `None`, jamas
        "+1 dia"; la fecha explicita es ABSOLUTA y no depende de `event_ts`
        para decidir si ya paso.
    """
    if not detail:
        return None
    mentions = list(_TRY_AGAIN_RE.finditer(detail))
    if mentions:
        # El banner REAL es la ULTIMA mencion de `try again`; su fecha/zona
        # local sale del ancla del EVENTO (nunca del reloj).
        local = event_ts.astimezone(tz)
        tail = detail[mentions[-1].end() :]
        return _codex_reset_at(tail, local, local.tzinfo, event_ts)
    # Caso A historico: `YYYY-MM-DD HH:MM` en UTC (conducta sin cambios).
    m = re.search(r"(\d{4}-\d{2}-\d{2})[T ,]+(\d{2}:\d{2})(?::(\d{2}))?", detail)
    if not m:
        return None
    seconds = m.group(3) or "00"
    try:
        naive = datetime.strptime(
            f"{m.group(1)} {m.group(2)}:{seconds}", "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return None
    return naive.replace(tzinfo=timezone.utc)


def read_quarantine(  # noqa: C901 - WOT-2026-267 valida la fuente antes del filtro
    project_root: Path, *, config: dict
) -> dict:
    """Carga `backend_quarantine.json` DESCARTANDO entradas vencidas al leer.

    Before: `project_root` es el destino-rol (artefacto project_root-scoped,
        igual que leaders/status); `config` es la configuracion activa que
        necesitan las funciones de derivacion en memoria.
    During: lee el JSON y compara `fallback_events_sha256` con el SHA-256
        actual de `fallback_events.jsonl`. Si difieren, deriva en memoria las
        tablas desde la fuente real (`_quarantine_buckets` y
        `_quarantine_tables`) y no usa las tablas obsoletas del artefacto.
        Con hash coincidente, parsea `expires_at` por entrada y descarta
        vencidas (`<= ahora`) y tambien entradas con `expires_at` ilegible --
        una cuarentena corrupta no debe bloquear (sobre-bloquear por datos
        ilegibles es peor que no bloquear: la cuarentena OPTIMIZA, no es
        autoridad). Sin paso de limpieza aparte: la Seccion 6 del diseno
        recomienda filtrar en el momento de LEER, y asi se implementa.
    After: `{"by_backend": {...}, "by_profile": {...}}` solo con vigentes.
        Ausente o ilegible -> dos tablas vacias: **ausencia de artefacto NO
        es cuarentena** (fail-open declarado: sin evidencia no se excluye a
        nadie). Nunca lanza.
    """
    empty = {"by_backend": {}, "by_profile": {}}
    path = project_root / QUARANTINE_REL
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    now = datetime.now(timezone.utc)
    events_path = project_root / FALLBACK_EVENTS_REL
    try:
        raw_events = events_path.read_bytes() if events_path.exists() else b""
    except OSError:
        raw_events = b""
    declared_hash = data.get("fallback_events_sha256")
    if (
        declared_hash is not None
        and declared_hash != hashlib.sha256(raw_events).hexdigest()
    ):
        buckets = _quarantine_buckets(raw_events, now=now, config=config)
        by_backend, by_profile = _quarantine_tables(buckets, config=config, now=now)
        return {"by_backend": by_backend, "by_profile": by_profile}
    out = {"by_backend": {}, "by_profile": {}}
    for section in ("by_backend", "by_profile"):
        entries = data.get(section)
        if not isinstance(entries, dict):
            continue
        for key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            try:
                exp_dt = datetime.fromisoformat(
                    str(entry.get("expires_at", "")).replace("Z", "+00:00")
                )
            except (TypeError, ValueError):
                continue
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt <= now:
                continue
            out[section][key] = entry
    return out


def quarantine_reason(
    profile_name: str, *, config: dict, quarantine: dict
) -> str | None:
    """Mensaje de WARN si `profile_name` esta en cuarentena vigente; `None` si no.

    Orden de consulta (diseno Seccion 5): primero `by_backend[backend]`
    (cuota de un proveedor con `quota_scope: cuenta`, clave = backend),
    despues `by_profile[profile_name]` (`network_timeout`, o cuota por modelo
    desde WOT-2026-086c). El dict ya llega filtrado de vencidas de
    `read_quarantine`; esta funcion NO lee disco.
    """
    prof = (config.get("ensemble_profiles") or {}).get(profile_name) or {}
    entry = (quarantine.get("by_backend") or {}).get(prof.get("backend"))
    if entry is None:
        entry = (quarantine.get("by_profile") or {}).get(profile_name)
    if entry is None:
        return None
    return (
        f"en cuarentena ({entry.get('reason_class')}) hasta "
        f"{entry.get('expires_at')} [origen: {entry.get('source')}]"
    )


def _filter_quarantined(
    names: list[str], *, config: dict, quarantine: dict
) -> list[str]:
    """Excluye de `names` los perfiles con cuarentena vigente, SIN gastar red.

    Mismo contrato que la exclusion por familia/`exclude_profiles`: el
    descarte ocurre ANTES de `check_alive`/ranking (Seccion 5-bis: la
    cuarentena es el PRIMER filtro). Sin artefacto util -> lista intacta.
    """
    if not quarantine.get("by_backend") and not quarantine.get("by_profile"):
        return names
    return [
        n
        for n in names
        if quarantine_reason(n, config=config, quarantine=quarantine) is None
    ]


def _split_quarantined(
    names: list[str], *, config: dict, project_root: Path | None, force: bool, tag: str
) -> tuple[list[str], list[dict]]:
    """Filtro de cuarentena del CLI (`smoke`/`preflight`): skip por defecto.

    Contrato unico de ambos comandos (diseno Seccion 5.2): WARN + omision
    sin gastar la llamada; `force` = intento explicito del operador (la
    regla dura prohibe BLOQUEARLO, aqui se avisa y se ejecuta). Retorna
    `(nombres_a_ejecutar, omitidos)`; sin destino o sin nombres, sin cambios.
    """
    skipped: list[dict] = []
    if project_root is None or not names:
        return names, skipped
    quarantine = read_quarantine(project_root, config=config)
    runnable: list[str] = []
    for name in names:
        reason = quarantine_reason(name, config=config, quarantine=quarantine)
        if reason and not force:
            print(
                f"[{tag}] SKIP '{name}': {reason} -- usa "
                "--ignore-quarantine para forzar el intento",
                file=sys.stderr,
            )
            skipped.append({"profile": name, "reason": reason})
        else:
            if reason and force:
                print(
                    f"[{tag}] WARN '{name}': {reason} -- intento "
                    "FORZADO por --ignore-quarantine",
                    file=sys.stderr,
                )
            runnable.append(name)
    return runnable, skipped


def _iso_or_now(raw: str | None, now: datetime) -> datetime:
    """Parsea un `ts` ISO-8601; ilegible -> `now` (conservador, no inventa)."""
    try:
        ts = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return now
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


# WOT-2026-086c: alcance del cupo de un proveedor, declarado en
# `agents.json::backends.<b>.quota_scope`. `modelo` (default): cada modelo
# tiene su cupo (nan: gemma4/qwen3.6 ilimitados junto a modelos con cupo).
# `cuenta`: el cupo es de la cuenta y agotarlo deja sin servicio a todos sus
# modelos (tokenharbor). Decision del usuario 2026-09-29: cuarentena por
# modelo por defecto, por proveedor solo con cupo de cuenta.
QUOTA_SCOPES = frozenset({"modelo", "cuenta"})
_DEFAULT_QUOTA_SCOPE = "modelo"


def _quota_scope(backend: str | None, config: dict | None) -> str:
    """`quota_scope` declarado del proveedor; ausente o no reconocido -> modelo.

    Un valor desconocido NO amplia la cuarentena a todo el proveedor: un typo
    no debe sobre-bloquear (la cuarentena optimiza, no es autoridad).
    """
    declared = ((config or {}).get("backends") or {}).get(backend or "", {})
    scope = declared.get("quota_scope") if isinstance(declared, dict) else None
    return scope if scope in QUOTA_SCOPES else _DEFAULT_QUOTA_SCOPE


def _quarantine_reset_at(failure_class: str, failure_detail, ts: datetime):
    """Hora de reset explicita del proveedor, o `None` si la clase no la trae.

    WOT-2026-086u: la clase `unknown` JAMAS deriva `reset_at` (un `UnknownError`
    no trae hora parseable; se declara `None` por diseno, no por casualidad del
    parser) y su bucket cae al TTL por defecto. El resto de clases usan el parser
    de hora existente (`WOT-2026-086k` para `quota_exhausted`).
    """
    if failure_class == _FAILURE_CLASS_UNKNOWN:
        return None
    return _parse_provider_reset_at(failure_detail, ts)


def _quarantine_buckets(  # noqa: C901 - WOT-2026-086u anade una rama MANDADA (unknown) a una funcion ya en el umbral (10)
    raw: bytes, *, now: datetime, config: dict | None = None
) -> dict:
    """Agrega los eventos de fallback por clave de cuarentena.

    Un evento por rama: `network_timeout` -> (by_profile, perfil);
    `quota_exhausted` -> (by_profile, perfil) salvo que el proveedor declare
    `quota_scope: cuenta`, entonces (by_backend, backend) (WOT-2026-086c);
    `unknown` -> (by_profile, perfil) SIN `reset_at` (un `UnknownError` no trae
    ninguna hora de reset parseable, asi que el bucket cae al TTL por defecto)
    (WOT-2026-086u, `DEC-086U-001` Decision 1). El resto de clases no agrega
    nada (decision de la Seccion 3 + hallazgo 3 de la ronda).
    """
    buckets: dict[tuple[str, str], dict] = {}
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        cls = ev.get("failure_class")
        if cls == _FAILURE_CLASS_QUOTA:
            if _quota_scope(ev.get("failed_backend"), config) == "cuenta":
                section, key = "by_backend", ev.get("failed_backend")
            else:
                section, key = "by_profile", ev.get("failed_profile")
        elif cls == _FAILURE_CLASS_NETWORK:
            section, key = "by_profile", ev.get("failed_profile")
        elif cls == _FAILURE_CLASS_UNKNOWN:
            # WOT-2026-086u (DEC-086U-001, Decision 1): se agrega igual que
            # `network_timeout` (por perfil) pero SIN derivar `reset_at` -- un
            # `UnknownError` no trae hora de reset parseable. La rama NO se
            # fusiona con las existentes (Forbidden Surface del contrato).
            section, key = "by_profile", ev.get("failed_profile")
        else:
            continue
        if not key:
            continue
        ts = _iso_or_now(ev.get("ts"), now)
        # WOT-2026-086k (Decision 1): el ancla del parser es el `ts` del EVENTO
        # (no el momento del `sync`); una hora solo-hora vencida respecto al
        # evento cae al TTL, nunca se asume "manana".
        # WOT-2026-086u: `unknown` nunca deriva `reset_at` (ver `_quarantine_reset_at`).
        reset = _quarantine_reset_at(cls, ev.get("failure_detail"), ts)
        b = buckets.get((section, key))
        if b is None:
            buckets[(section, key)] = {
                "reason_class": cls,
                "first_ts": ts,
                "last_ts": ts,
                "count": 1,
                "triggered_by": ev.get("failed_profile"),
                "evidence": ev.get("failure_detail"),
                "reset_at": reset,
            }
        else:
            b["first_ts"] = min(b["first_ts"], ts)
            b["last_ts"] = max(b["last_ts"], ts)
            b["count"] += 1
            b["evidence"] = ev.get("failure_detail") or b["evidence"]
            if reset is not None and (b["reset_at"] is None or reset > b["reset_at"]):
                b["reset_at"] = reset
    return buckets


def _quarantine_tables(
    buckets: dict, *, config: dict, now: datetime
) -> tuple[dict, dict]:
    """Convierte los agregados en las dos tablas del artefacto.

    `expires_at` = fecha del proveedor (Caso A) o ultimo evento + TTL
    (Caso B; un fallo repetido renueva la ventana). Claves ya vencidas no
    se escriben (la re-infeccion las re-crea con su proximo evento).
    """
    by_backend: dict[str, dict] = {}
    by_profile: dict[str, dict] = {}
    for (section, key), b in buckets.items():
        source = "explicit_provider_date" if b["reset_at"] else "default_ttl"
        expires = b["reset_at"] if b["reset_at"] else b["last_ts"] + _QUARANTINE_TTL
        if expires <= now:
            continue
        common = {
            "reason_class": b["reason_class"],
            "source": source,
            "triggered_by_profile": b["triggered_by"],
            "quarantined_since": b["first_ts"].isoformat(),
            "expires_at": expires.isoformat(),
            "evidence": b["evidence"],
            "renewal_count": b["count"] - 1,
        }
        if section == "by_backend":
            common["affected_profiles"] = sum(
                1
                for p in (config.get("ensemble_profiles") or {}).values()
                if p.get("backend") == key
            )
            by_backend[key] = common
        else:
            entry = dict(common)
            entry["backend"] = (
                (config.get("ensemble_profiles") or {}).get(key) or {}
            ).get("backend")
            by_profile[key] = entry
    return by_backend, by_profile


def regenerate_quarantine(project_root: Path, *, config: dict) -> Path:
    """Deriva `backend_quarantine.json` desde `fallback_events.jsonl` (H1/H3).

    Before: `project_root` es el destino-rol con `fallback_events.jsonl`
        (fuente UNICA de `failure_class`; ver declaracion en
        `FALLBACK_EVENTS_REL`). `config` aporta `affected_profiles` y el
        `backend` del perfil en `by_profile`.
    During: agrega los eventos (`_quarantine_buckets`), convierte a tablas
        con expiracion por causa (`_quarantine_tables`) y escribe.
    After: escribe `QUARANTINE_REL` con `generated_at`,
        `fallback_events_sha256` (atestacion de staleness -- la fuente es
        fallback_events, NO scorecard, corregido por H1), las dos tablas y
        `derivado: NUNCA editar a mano`. Tablas vacias = "sin cuarentena
        activa" (el sync tambien LIMPIA). Retorna la ruta. Eventos
        ilegibles se saltan; nunca lanza.
    """
    path = project_root / FALLBACK_EVENTS_REL
    raw = path.read_bytes() if path.exists() else b""
    now = datetime.now(timezone.utc)
    buckets = _quarantine_buckets(raw, now=now, config=config)
    by_backend, by_profile = _quarantine_tables(buckets, config=config, now=now)
    out = {
        "generated_at": now.isoformat(),
        "fallback_events_sha256": hashlib.sha256(raw).hexdigest(),
        "by_backend": by_backend,
        "by_profile": by_profile,
        "derivado": "NUNCA editar a mano: regenerado desde "
        "fallback_events.jsonl (ensemble_dispatch.py quarantine --sync)",
    }
    out_path = project_root / QUARANTINE_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out_path


# ---------------------------------------------------------------------------
# Jerarquia de cuota por modelo nan_api, lectura ex-ante via GET /v1/usage
# (PROPUESTA_jerarquia_cuota_modelos_nan_20261008.md, destino
# orquestador_de_agentes_workspace/.agent/planning/; bucles de gobierno
# EXPLORATORY-cuota-nan y EXPLORATORY-cuota-nan-redaccion, 2026-10-08).
#
# Complementa, NO sustituye, la cuarentena reactiva de arriba: la cuarentena
# bloquea DESPUES de un 402 real; esto da una preferencia de ORDEN basada en
# consumo leido EN VIVO antes de gastar la llamada. Nunca es gate duro (la
# propuesta Seccion 3 lo declara explicito): un modelo "dentro de su margen"
# sigue siendo usable, solo se prefiere otro para trabajo pesado.
# ---------------------------------------------------------------------------
USAGE_REL = Path(".agent/runtime/ensemble/nan_usage_quota.json")

# Margen reservado para bucles adversariales (propuesta del operador,
# 2026-10-08): los ultimos N tokens de cada modelo CON limite declarado
# quedan preferidos para rondas de gobierno, nunca para Builders pesados.
_USAGE_GOVERNANCE_MARGIN_TOKENS = 50_000_000

# Tabla de limites ESTATICA: fuente es el panel web del operador en
# nan.builders, NO una API -- ningun endpoint verificado expone el limite en
# si (GET /v1/usage da solo USADO, GET /v1/models no trae campo de limite;
# ver Seccion 4 preguntas 1 y 3 de la propuesta). Un valor `None` significa
# "sin limite declarado" (gemma4/qwen3.6, confirmado por el operador
# 2026-10-08 + apoyado por consumo bajo en ventana de 90 dias: qwen3.6
# 57.7M, gemma4 7.9M, verificado con llamada real el mismo dia).
#
# MANTENIMIENTO: esta tabla NO se autoactualiza. Si el proveedor cambia un
# limite, la unica deteccion hoy es REACTIVA -- un 402 real cuyo
# `failure_detail` declare una cifra distinta a la de aqui (ver
# `_parse_provider_reset_at`, mismo patron de parseo de texto libre, para
# una extension futura que compare esa cifra contra esta tabla y emita WARN
# en `quarantine --sync`). Revisar esta tabla si se recibe un WARN de ese
# tipo, o periodicamente contra el panel del operador.
_NAN_QUOTA_LIMITS_FUENTE = "panel del operador en nan.builders, revisado 2026-10-08"
_NAN_QUOTA_LIMITS: dict[str, int | None] = {
    "deepseek-v4-flash": 3_000_000_000,
    "glm5.3-flash": 2_000_000_000,
    "mimo-v2.6-flash": 1_000_000_000,
    "qwen3.8-flash": 500_000_000,
    "qwen3.6": None,
    "qwen4-35b-a3b": None,
    "gemma4": None,
}


def _usage_api_base_url(config: dict) -> str:
    """Deriva la URL de `GET /v1/usage` desde `api_base_url` de un perfil
    `nan_api` ya declarado en `agents.json` -- nunca hardcodea el dominio
    del proveedor por su cuenta: si `api_base_url` cambia (migracion de
    dominio, version de API), esta funcion lo sigue sin tocarse.
    """
    for profile in (config.get("ensemble_profiles") or {}).values():
        if profile.get("backend") != "nan_api":
            continue
        base = profile.get("api_base_url", "")
        if base.endswith("/chat/completions"):
            return base[: -len("/chat/completions")] + "/usage"
    raise ValueError("ningun perfil nan_api con api_base_url en agents.json")


def fetch_usage_report(
    *, start_date: str, end_date: str, config: dict, timeout: int = 30
) -> dict:
    """GET /v1/usage real, con paginacion seguida hasta `has_more: false`.

    Before: `start_date`/`end_date` en forma `YYYY-MM-DD`; el llamante los
        fija SIEMPRE (nunca se omite: la ventana por defecto de 30 dias
        rodantes mezcla dos ciclos de facturacion, medido 2026-10-08 --
        propuesta Seccion 4 pregunta 1). `NAN_API_KEY` debe estar en el
        entorno (mismo `api_key_env` que los perfiles `challenger_nan_*`).
    During: sigue `next_cursor` mientras `has_more` sea verdadero, acumula
        `by_model` de cada pagina sumando por `model` (el agregado
        `totals.by_model` de cada pagina NO es acumulativo entre paginas:
        cada respuesta solo agrega SU PROPIA pagina de filas `data`, asi
        que sumar page a page es necesario para el total real del rango).
        Un fallo de transporte (red, 429, 5xx) propaga `TransportError`
        SIN reintentar -- el llamante (`regenerate_usage_quota`) decide el
        fail-closed, esta funcion no lo decide por el caller.
    After: devuelve `{"by_model": {modelo: total_tokens}, "all_time": {...},
        "pages_read": N}`. Nunca escribe nada; solo lectura.
    """
    base_url = _usage_api_base_url(config)
    api_key = os.environ.get("NAN_API_KEY")
    if not api_key:
        raise RuntimeError("NAN_API_KEY no esta en el entorno")
    by_model: dict[str, int] = {}
    all_time: dict | None = None
    cursor: str | None = None
    pages_read = 0
    while True:
        params = {"start_date": start_date, "end_date": end_date, "limit": "500"}
        if cursor:
            params["cursor"] = cursor
        url = base_url + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(  # noqa: S310 -- https exigido
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": ENSEMBLE_USER_AGENT,
            },
            method="GET",
        )
        try:
            with _open_no_redirect(req, timeout=timeout) as resp:
                raw_body = resp.read()
        except (TransportError, json.JSONDecodeError):
            raise
        except Exception as exc:
            raise _sanitized_transport_error(exc, api_key) from None
        page = json.loads(raw_body)
        pages_read += 1
        for row in page.get("totals", {}).get("by_model", []):
            model = row.get("model")
            tokens = row.get("total_tokens", 0)
            if model:
                by_model[model] = by_model.get(model, 0) + tokens
        all_time = page.get("all_time", all_time)
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return {"by_model": by_model, "all_time": all_time, "pages_read": pages_read}


def regenerate_usage_quota(
    project_root: Path, *, config: dict, start_date: str, end_date: str
) -> Path:
    """Deriva `nan_usage_quota.json`: `cuota_restante`/`margen_consumido`
    por modelo `nan_api`, leyendo `GET /v1/usage` EN VIVO.

    Before: `project_root` es el destino-rol donde escribir el artefacto
        (mismo patron que `leaders`/`status`/`quarantine`). `start_date`/
        `end_date` los fija el llamante (CLI); esta funcion NO decide la
        ventana, solo la consume -- declarada en la propuesta como
        aproximacion al ciclo real de facturacion, que sigue sin
        confirmarse (ver _NAN_QUOTA_LIMITS arriba).
    During: llama `fetch_usage_report`. Si falla (red, auth, rate limit
        propio del endpoint), NO propaga la excepcion: cada modelo CON
        limite declarado queda en estado `"desconocido"`
        (`margen_consumido: true`, fail-closed hacia el margen reservado --
        propuesta Seccion 2-bis, "el coste de negar un Builder pesado por
        un dato ausente es bajo; el de asumir margen intacto sin evidencia
        es alto"). Un modelo SIN limite declarado (gemma4/qwen3.6) nunca
        tiene margen que proteger, asi que un fallo de lectura no cambia su
        estado: siempre preferente para volumen.
    After: escribe `USAGE_REL` con una fila por modelo de `_NAN_QUOTA_LIMITS`,
        `generated_at`, `window` consultada, y `fetch_error` (string o None)
        si la lectura en vivo fallo. Retorna la ruta. Nunca lanza.
    """
    fetch_error: str | None = None
    usage: dict[str, int] = {}
    try:
        report = fetch_usage_report(
            start_date=start_date, end_date=end_date, config=config
        )
        usage = report["by_model"]
    except Exception as exc:
        fetch_error = f"{type(exc).__name__}: {exc}"

    models: dict[str, dict] = {}
    for model, limit in _NAN_QUOTA_LIMITS.items():
        if limit is None:
            models[model] = {
                "limite_declarado": None,
                "usado_en_vivo": usage.get(model),
                "cuota_restante": None,
                "margen_consumido": False,
                "estado": "sin_limite",
            }
            continue
        used = usage.get(model)
        if used is None:
            models[model] = {
                "limite_declarado": limit,
                "usado_en_vivo": None,
                "cuota_restante": None,
                "margen_consumido": True,
                "estado": "desconocido",
            }
            continue
        restante = limit - used
        margen_tocado = used > (limit - _USAGE_GOVERNANCE_MARGIN_TOKENS)
        models[model] = {
            "limite_declarado": limit,
            "usado_en_vivo": used,
            "cuota_restante": restante,
            "margen_consumido": margen_tocado,
            "estado": "margen_reservado" if margen_tocado else "con_holgura",
        }

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"start_date": start_date, "end_date": end_date},
        "limites_fuente": _NAN_QUOTA_LIMITS_FUENTE,
        "margen_gobierno_tokens": _USAGE_GOVERNANCE_MARGIN_TOKENS,
        "fetch_error": fetch_error,
        "models": models,
        "derivado": "NUNCA editar a mano: regenerado desde GET /v1/usage "
        "(ensemble_dispatch.py usage --sync). Preferencia de ORDEN, "
        "nunca gate duro -- ver PROPUESTA_jerarquia_cuota_modelos_nan_"
        "20261008.md seccion 3.",
    }
    out_path = project_root / USAGE_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out_path


def regenerate_family_leaders(project_root: Path) -> Path:
    """Proyeccion DERIVADA por FAMILIA de modelo, nunca editada a mano.

    Hermana de `regenerate_leaders`: misma fuente (scorecard.jsonl), misma
    deduplicacion via `_adjudicated_cells` (ultima adjudicacion por
    (ticket, ronda, rol), supersede pisa por orden), mismo umbral
    `LEADER_MIN_N`. La diferencia es la IDENTIDAD DE CELDA: aqui es la
    FAMILIA (`MODEL_FAMILY_MAP[(backend, model)]`) en vez de `backend|model`.

    Responde una pregunta DISTINTA a `regenerate_leaders`: "como rinde GLM en
    general, cruzando nan_api/opencode/nvidia_api" -- nunca "que LENTE
    concreta elegir para la proxima ronda" (esa sigue siendo
    `backend_leaders.json`, sin tocar). Ambas proyecciones coexisten; esta no
    reemplaza ni oculta la otra.

    Before: `project_root` es el destino-rol con `scorecard.jsonl` en
        `SCORECARD_REL`.
    During: agrupa filas adjudicadas por `(task_type, familia)`. Una
        combinacion `(backend, model)` sin entrada en `MODEL_FAMILY_MAP` cae a
        familia `"sin_familia"` -- WARN en el artefacto (`unmapped_backend_
        model_pairs`), NUNCA excluida del conteo: no se pierde historico del
        scorecard por un mapeo incompleto.
    After: escribe `FAMILY_LEADERS_REL` con su propio `scorecard_sha256`
        (misma atestacion de staleness que `backend_leaders.json`) y retorna
        la ruta.
    """
    rows, sha = _read_scorecard(project_root)
    per_type: dict = {}
    unmapped: set[tuple[str | None, str | None]] = set()
    for row in _adjudicated_cells(rows).values():
        task_type = row.get("task_type") or "desconocido"
        backend, model = row.get("backend"), row.get("model")
        familia = MODEL_FAMILY_MAP.get((backend, model))
        if familia is None:
            familia = "sin_familia"
            unmapped.add((backend, model))
        cells = per_type.setdefault(task_type, {})
        cell = cells.setdefault(
            familia,
            {"familia": familia, "n": 0, "adoptadas": 0, "falsos": 0},
        )
        cell["n"] += 1
        if row.get("outcome") == "adoptada":
            cell["adoptadas"] += 1
        if row.get("outcome") in ("falso-positivo", "error-factual"):
            cell["falsos"] += 1

    por_task_type: dict = {}
    for task_type, cells in per_type.items():
        best = max(
            cells.values(),
            key=lambda c: (c["adoptadas"] / c["n"] if c["n"] else 0.0, c["n"]),
        )
        if best["n"] >= LEADER_MIN_N:
            por_task_type[task_type] = {
                "lider": {"familia": best["familia"]},
                "n_muestras": best["n"],
                "tasa_adoptadas": round(best["adoptadas"] / best["n"], 3),
                "falsos": best["falsos"],
            }
        else:
            por_task_type[task_type] = {
                "lider": None,
                "nota": f"sin lider, rotar (n={best['n']} < {LEADER_MIN_N})",
                "n_muestras": best["n"],
            }

    out = {
        "generated_at": _now_iso(),
        "scorecard_sha256": sha,
        "leader_min_n": LEADER_MIN_N,
        "por_task_type": por_task_type,
        "unmapped_backend_model_pairs": sorted(str(p) for p in unmapped),
        "derivado": (
            "NUNCA editar a mano: regenerado desde scorecard.jsonl, agrupado "
            "por familia (MODEL_FAMILY_MAP)"
        ),
    }
    out_path = project_root / FAMILY_LEADERS_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out_path


def _backend_version(backend_cfg: dict) -> str | None:
    """Version del CLI del backend (best-effort); None para channel=api."""
    executable = backend_cfg.get("executable")
    if not executable:
        return None
    try:
        proc = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
            encoding="utf-8",
            errors="replace",
        )
        return (proc.stdout or proc.stderr or "").strip().splitlines()[0][:120]
    except Exception:
        return None


# WOT-2026-068k-followup (pedido explicito: "para que cuando un agente frio
# lanza nvidia o nan o otro modelo, sepa cual es el problema y el usuario
# pueda tomar medidas", 2026-09-28): `TransportError` ya guarda `.status` y
# `.body` (redactado), pero nada los clasifica -- smoke/preflight solo pegan
# el mensaje crudo en `detail`, y un agente sin el historial de esta sesion
# no puede distinguir "hay que esperar al reset de cuota" de "hay que
# cambiar el modelo del perfil" de "es un problema de red pasajero" sin leer
# prosa libre. Las 3 categorias vienen de errores REALES vistos hoy mismo:
# `monthly_cap_reached`/"allowance exhausted" (nan_api, HTTP 402),
# `invalid_request_error`/"is not supported" (Codex, HTTP 400, modelo
# retirado del perfil), y timeouts sin status HTTP (nvidia_api, socket).
_FAILURE_CLASS_QUOTA = "quota_exhausted"
_FAILURE_CLASS_MODEL_UNAVAILABLE = "model_unavailable"
_FAILURE_CLASS_NETWORK = "network_timeout"
_FAILURE_CLASS_UNKNOWN = "unknown"
# WOT-2026-086h (DEC-086H-001 Decision 1): ADICIONES puras a
# `_classify_transport_failure`. Las 4 clases de arriba NO cambian de
# significado ni de cobertura -- sus fixtures existentes siguen dando la misma
# clase (p.ej. status 504 sin texto sigue siendo `network_timeout`, no se
# re-clasifica). Estas dos cubren familias que HOY caian en `unknown`:
# `sin_acceso` (401/403 de auth) y `proveedor_caido` (502/503 de gateway; el
# 504/524 lo sigue capturando `network_timeout`, ver NO-REGRESION en el
# docstring de `_classify_transport_failure`).
_FAILURE_CLASS_SIN_ACCESO = "sin_acceso"
_FAILURE_CLASS_PROVEEDOR_CAIDO = "proveedor_caido"
# Taxonomia del SMOKE (las 8 clases de DEC-086H-001 Decision 1). `ok` y
# `ok_razonador` son respuestas VALIDAS (no fallos de transporte);
# `lento`/`respuesta_sin_token` solo se producen en la ruta smoke rapida con
# `--timeout` corto y NUNCA emanan de `_classify_transport_failure` (que
# conserva `network_timeout`/`unknown` para el resto del sistema, incluido
# `loop-round`).
_SMOKE_CLASS_OK = "ok"
_SMOKE_CLASS_OK_REASONER = "ok_razonador"
_SMOKE_CLASS_LENTO = "lento"
# Nombre de variable SIN "token" a proposito: el linter de seguridad (S105)
# confunde un literal de clase con un secreto si el identificador lo dice. El
# VALOR si es el literal de la taxonomia `respuesta_sin_token`.
_SMOKE_CLASS_SIN_NONCE = "respuesta_sin_token"
# Marcador interno que `_collect_sse_content` (via `_transport_api`) antepone
# a la deliberacion `reasoning_content` cuando la ruta smoke pide
# explicitamente `_allow_reasoning_content` y NO hubo `content`. Permite que
# `smoke_profile(..., probe=True)` distinga `ok_razonador` (disponible) de un
# fallo de transporte sin tocar el contrato de retorno (str) de
# `send_to_profile`.
_REASONING_ONLY_MARKER = "\x00ensemble-smoke-reasoning-only\x00"
# Estados HTTP cuyo solo status ya es inequivoco (mismo criterio que
# `network_timeout` con 504/524): 401/403 = sin acceso, 502/503 = proveedor
# caido. Se comprueban ANTES de la rama de red; el 504/524 NO entra aqui
# (NO-REGRESION: su fixture existente exige `network_timeout`).
_ACCESS_DENIED_STATUSES = (401, 403)
_PROVIDER_DOWN_STATUSES = (502, 503)

_QUOTA_MARKERS = (
    "monthly_cap_reached",
    "allowance exhausted",
    "usage limit",
    "rate_limit_exceeded",
    "insufficient_quota",
)
# WOT-2026-068k-followup, ronda adversarial (Codex + GLM, 2026-09-28):
# "invalid_request_error" RETIRADO -- ambas lentes lo senalaron como
# demasiado generico (un 400 por prompt-demasiado-largo o parametro
# invalido TAMBIEN trae ese type, y no es "modelo no disponible"). Los
# marcadores restantes son especificos al caso real medido (Codex,
# gpt-6-astra retirado del perfil).
_MODEL_UNAVAILABLE_MARKERS = (
    "is not supported",
    "model_not_found",
    "does not exist",
    "unknown model",
    "invalid model",
)
_NETWORK_MARKERS = (
    "timeouterror",
    "timed out",
    "gateway timeout",
    "connectionerror",
    "connection refused",
)


def _classify_transport_failure(exc: Exception) -> str:
    """Etiqueta corta y ESTABLE para un fallo de dispatch, legible sin contexto.

    Before: `exc` es la excepcion capturada en el `except Exception` de
        `smoke_profile`/`preflight_profile` (normalmente `TransportError`,
        pero tambien `TimeoutError`/`RuntimeError` genericos de mas arriba
        en la pila -- por eso NO asume `.status`/`.body`, los lee con
        `getattr` y cae a texto libre si faltan).
    During: puro, sin I/O. Combina `str(exc)` con `.body` (si existe) en un
        solo texto en minusculas. WOT-2026-068k-followup (ronda adversarial
        Codex+GLM, 2026-09-28): el `status` HTTP NUNCA basta solo -- Codex
        midio que `status == 400`/`402` en solitario clasificaria cualquier
        400 (payload invalido, auth mal formada) como "modelo no
        disponible", y cualquier 402 no-de-cuota como "cuota". Cada
        categoria exige status Y AL MENOS un marcador de texto del cuerpo;
        el status por si solo NUNCA decide. Orden fijo (cuota -> modelo ->
        red): un cuerpo de cuota que mencione "does not exist" en otro
        campo (nombre de modelo dentro del mensaje) sigue siendo cuota.
        `status == 429` se trata igual que `402` (ambos exigen marcador):
        los backends OpenAI-compatible (Groq confirmado en su doc de
        rate-limits) devuelven 429 para rate-limit, no 402 -- un backend
        `nan_api`/`nvidia_api` que ya usaba 402 y uno OpenAI-compatible
        nuevo que use 429 deben caer en la MISMA clase `quota_exhausted`.
    After: una de `_FAILURE_CLASS_*` (nunca lanza). `unknown` es una
        respuesta LEGITIMA, no un bug: significa que el texto no calzo con
        ninguna familia conocida (incluye un status 400/402/429/504 SIN
        marcador de texto reconocido) y un humano/agente debe leer `detail`
        tal cual -- no se debe inferir mas alla de lo que el texto dice.
    NO-REGRESION (WOT-2026-086h): las 4 clases historicas conservan su
        cobertura EXACTA. Las dos nuevas (`sin_acceso` 401/403,
        `proveedor_caido` 502/503) son adiciones puras sobre inputs que hoy
        devolvian `unknown`; el 504/524 sigue siendo `network_timeout`.
    LIMITE CONOCIDO (declarado, no resuelto): un cuelgue SIN excepcion
        (backend vivo segun smoke pero que nunca completa una ronda real,
        ej. modelo degradado del lado del proveedor) no llega aqui -- solo
        se clasifica lo que SI lanzo una excepcion. Si el wrapper agota su
        propio timeout, la excepcion resultante (`TimeoutError`) cae en
        `network_timeout`, aunque la causa real pueda ser "backend vivo
        pero indeciso" en vez de "sin red" -- ambas lentes confirmaron que
        hoy son indistinguibles desde fuera sin una señal adicional (ver
        propuesta_classify_transport_failure_20260928.md, P3).
    """
    status = getattr(exc, "status", None)
    body = getattr(exc, "body", None) or ""
    haystack = f"{exc} {body}".lower()
    has_quota_marker = any(marker in haystack for marker in _QUOTA_MARKERS)
    has_model_marker = any(marker in haystack for marker in _MODEL_UNAVAILABLE_MARKERS)
    if (status in (402, 429) and has_quota_marker) or (
        status is None and has_quota_marker
    ):
        return _FAILURE_CLASS_QUOTA
    if (status == 400 and has_model_marker) or (status is None and has_model_marker):
        return _FAILURE_CLASS_MODEL_UNAVAILABLE
    # WOT-2026-086h (ADICIONES puras): 401/403 y 502/503 caian hoy en
    # `unknown`; ahora tienen clase propia. El 504/524 NO se toca aqui a
    # proposito (NO-REGRESION: sigue siendo `network_timeout`, su fixture
    # existente lo pina).
    if status in _ACCESS_DENIED_STATUSES:
        return _FAILURE_CLASS_SIN_ACCESO
    if status in _PROVIDER_DOWN_STATUSES:
        return _FAILURE_CLASS_PROVEEDOR_CAIDO
    if any(marker in haystack for marker in _NETWORK_MARKERS) or status in (504, 524):
        return _FAILURE_CLASS_NETWORK
    return _FAILURE_CLASS_UNKNOWN


# WOT-2026-088d: el smoke con carga real conserva la comprobacion por nonce,
# pero envia el bundle completo para probar el canal con el mismo tipo de carga
# que recibira una ronda real.
_SMOKE_CONTENT_PROMPT = (
    "Lee el documento siguiente y devuelve una respuesta breve. "
    "Incluye exactamente este nonce en el contenido de tu respuesta: {nonce}"
    "\n\n---DOCUMENTO---\n{content}"
)


def smoke_profile(
    profile_name: str,
    *,
    config: dict,
    transport=None,
    nonce: str = "PONG-019o",
    timeout: int = 90,
    # WOT-2026-055o: destino-rol donde apendar la fila de EXPLORACION. None
    # (default) = NO se registra, para que ninguna llamada de test o de un
    # caller sin destino escriba en el scorecard por sorpresa. El CLI lo
    # resuelve con `_exploration_root` (flag o AGENT_PROJECT_ROOT).
    project_root: Path | None = None,
    # WOT-2026-086h: ruta smoke rapida OPT-IN. `backend_cfg_override` es una
    # COPIA del backend_cfg del perfil (con `timeout_s`/`max_tokens` forzados
    # por el operador); `smoke_profile` la inyecta via un `config` COPIADO, de
    # forma que `send_to_profile` la use para ESA llamada sin tocar su linea
    # de precedencia (`timeout = int(backend_cfg.get("timeout_s") or timeout)`).
    # `None` (default) = comportamiento historico exacto: el `backend_cfg` vivo
    # del motor, sin copia. `probe=True` activa la taxonomia de 8 clases del
    # smoke (ok/ok_razonador/respuesta_sin_token/lento) y anade la clave `class`;
    # `False` (default) conserva el dict historico sin `class`.
    backend_cfg_override: dict | None = None,
    probe: bool = False,
    peticion_usuario: str | None = None,
    peticion_store_path: Path | None = None,
    peticion_anchor: str | None = None,
    content: str | None = None,
) -> dict:
    """Smoke round-trip por CONTENIDO: el token debe volver en la respuesta.

    WOT-2026-055o: si se pasa `project_root`, cada intento (exito O excepcion)
        deja UNA fila `task_type="exploracion"` en el scorecard via
        `record_exploration_result`, cronometrada con `time.perf_counter()`.
        `DispatchBlockedError` NO deja fila (no hubo ronda). Sin
        `project_root` el comportamiento es IDENTICO al historico: cero filas.

    WOT-2026-086h: con `backend_cfg_override` se pasa a `send_to_profile` un
        `config` COPIADO cuyo `backends[<backend>]` ES el override. La copia
        (no mutacion) evita colar el timeout de un vuelo al `backends` vivo
        compartido (varios perfiles comparten dict). El default (`None`) deja
        el camino de `resolve_fallback_backend`/`resolve_similar_fallback`
        EXACTAMENTE como estaba. Con `probe=True`, un razonador que solo
        emite `reasoning_content` cuenta como `ok_razonador` disponible.

    WOT-2026-088d: con `content` se envia el bundle entero y se anade
        `evidence` con latencia, tamaños y tipo de salida. Sin `content`, el
        dict y el prompt conservan el contrato historico.

    Before: requiere un perfil resoluble y un transporte compatible con
        `send_to_profile`.
    During: envia el ping trivial o el bundle, clasifica la respuesta y mide
        la latencia del intento.
    After: devuelve el resultado del smoke; una excepcion de transporte se
        clasifica como no vivo y `DispatchBlockedError` se propaga.
    """
    prompt = (
        f"Reply with exactly this token and nothing else: {nonce}"
        if content is None
        else _SMOKE_CONTENT_PROMPT.format(nonce=nonce, content=content)
    )
    messages = [{"role": "user", "content": prompt}]
    call_config = _config_with_backend_override(
        config, profile_name, backend_cfg_override
    )
    _t0 = time.perf_counter()
    try:
        reply = send_to_profile(
            profile_name,
            messages,
            config=call_config,
            sensitivity="public",
            transport=transport,
            timeout=timeout,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
        )
    except DispatchBlockedError:
        # WOT-2026-055o: el preflight bloqueo ANTES de tocar red -- no hubo
        # ronda, asi que NO se registra fila (mismo criterio que ya aplica
        # `run_loop_round` para el canal de gobierno). Una fila aqui seria un
        # fantasma de una comprobacion que nunca ocurrio.
        raise
    except Exception as exc:  # STEP_SKIP documentado: backend caido no aborta
        failure_class = _classify_transport_failure(exc)
        # La evidencia se mide ANTES de escribir el scorecard: la latencia del
        # intento no debe incluir el I/O de `record_exploration_result`.
        evidence = _smoke_evidence(content, _t0, "", False)
        if project_root is not None:
            record_exploration_result(
                project_root,
                profile_name=profile_name,
                config=config,
                outcome="failed",
                latency_ms=round((time.perf_counter() - _t0) * 1000),
                failure_mode=f"{type(exc).__name__}: {exc}"[:300],
            )
        return _smoke_result(
            profile_name,
            alive=False,
            detail=f"{type(exc).__name__}: {exc}",
            failure_class=failure_class,
            probe=probe,
            reasoning_only=False,
            evidence=evidence,
        )
    reasoning_only = isinstance(reply, str) and reply.startswith(_REASONING_ONLY_MARKER)
    cleaned = reply[len(_REASONING_ONLY_MARKER) :] if reasoning_only else (reply or "")
    # Evidencia por intento (088d), medida ANTES del scorecard. Un fallo de
    # transporte DEVUELTO (canal agent: prefijo + eco del prompt, que lleva el
    # bundle) no es contenido del modelo: cuenta como salida vacia.
    transport_failed = _is_transport_failed_reply(reply)
    evidence = _smoke_evidence(
        content,
        _t0,
        "" if transport_failed else cleaned,
        reasoning_only and not transport_failed,
    )
    # El modelo que SI responde via deliberacion (reasoning sin content) esta
    # disponible: cuenta como vivo (DEC-086H-001 Decision 1), salvo que la
    # respuesta sea un fallo de transporte (WOT-2026-089g).
    if content is not None and reasoning_only:
        alive = False
    else:
        alive = _probe_alive(reply, nonce, reasoning_only=reasoning_only)
    result_reasoning_only = reasoning_only and alive
    if project_root is not None:
        record_exploration_result(
            project_root,
            profile_name=profile_name,
            config=config,
            outcome="alive" if alive else "failed",
            latency_ms=round((time.perf_counter() - _t0) * 1000),
            failure_mode=None if alive else _probe_failure_mode(reply, "smoke"),
        )
    return _smoke_result(
        profile_name,
        alive=alive,
        detail=cleaned[:200].strip(),
        failure_class=None,
        probe=probe,
        reasoning_only=result_reasoning_only,
        evidence=evidence,
    )


def _is_transport_failed_reply(reply: str | None) -> bool:
    """True si `reply` es un fallo de transporte del canal `agent` (WOT-2026-089g).

    `_transport_agent` DEVUELVE (no lanza) `_TRANSPORT_FAILED_PREFIX` + el eco
    del prompt ante rc != 0, y el eco lleva el nonce. Se mira el prefijo antes
    y despues de quitar el marcador de razonador.
    """
    return _without_reasoning_marker(reply).startswith(_TRANSPORT_FAILED_PREFIX)


def _without_reasoning_marker(reply: str | None) -> str:
    """`reply` sin el marcador de razonador inicial (si lo lleva)."""
    text = reply or ""
    if text.startswith(_REASONING_ONLY_MARKER):
        return text[len(_REASONING_ONLY_MARKER) :]
    return text


def _probe_alive(
    reply: str | None, nonce: str, *, reasoning_only: bool = False
) -> bool:
    """Veredicto UNICO de `smoke_profile` y `preflight_profile` (WOT-2026-089g).

    Un fallo de transporte NUNCA es vivo, tampoco en la rama razonador. Si no,
    vivo = el nonce aparece LITERAL (o respuesta solo-razonador, que el smoke
    cuenta como disponible: DEC-086H-001 Decision 1).
    """
    if _is_transport_failed_reply(reply):
        return False
    return reasoning_only or nonce in _without_reasoning_marker(reply)


def _probe_failure_mode(reply: str | None, kind: str) -> str:
    """`failure_mode` del scorecard de una sonda muerta: causa, no solo ausencia."""
    if _is_transport_failed_reply(reply):
        return "transport_failed"
    return f"{kind}_nonce_ausente"


def _config_with_backend_override(
    config: dict, profile_name: str, backend_cfg_override: dict | None
) -> dict:
    """`config` COPIADO con `backends[<backend>]` sustituido por el override.

    WOT-2026-086h. `None` -> devuelve `config` sin copia (camino historico).
    La copia superficial evita mutar el `backends` vivo compartido (varios
    perfiles comparten el mismo dict de backend en el motor real).
    """
    if backend_cfg_override is None:
        return config
    backend_key = config["ensemble_profiles"][profile_name]["backend"]
    return {
        **config,
        "backends": {**config.get("backends", {}), backend_key: backend_cfg_override},
    }


def _smoke_result(
    profile_name: str,
    *,
    alive: bool,
    detail: str,
    failure_class: str | None,
    probe: bool,
    reasoning_only: bool,
    evidence: dict | None = None,
) -> dict:
    """Construye el resultado del smoke y anade campos optativos.

    Before: recibe el veredicto y las clasificaciones del intento.
    During: materializa las claves historicas y anade solo los campos pedidos.
    After: devuelve un dict sin `evidence` cuando no hubo carga real.
    """
    result = {
        "profile": profile_name,
        "alive": alive,
        "detail": detail,
        "failure_class": failure_class,
    }
    if probe:
        result["class"] = _smoke_class(
            alive=alive, failure_class=failure_class, reasoning_only=reasoning_only
        )
    if evidence is not None:
        result["evidence"] = evidence
    return result


def _smoke_evidence(
    content: str | None, started_at: float, cleaned: str, reasoning_only: bool
) -> dict | None:
    """Devuelve la evidencia de una sonda con bundle o `None` para el ping.

    Before: `started_at` marca el inicio del intento y `cleaned` no contiene el
        marcador interno de razonamiento.
    During: calcula latencia y tamaños desde el bundle y la respuesta recibida.
    After: entrega las cuatro claves de evidencia o no cambia el contrato viejo.
    """
    if content is None:
        return None
    content_kind = (
        "reasoning_only" if reasoning_only else "content" if cleaned else "empty"
    )
    return {
        "latency_ms": round((time.perf_counter() - started_at) * 1000),
        "output_chars": len(cleaned),
        "input_chars": len(content),
        "content_kind": content_kind,
    }


def _smoke_class(
    *, alive: bool, failure_class: str | None, reasoning_only: bool
) -> str:
    """Etiqueta de la taxonomia de 8 del smoke para un resultado."""
    if reasoning_only:
        return _SMOKE_CLASS_OK_REASONER
    if alive:
        return _SMOKE_CLASS_OK
    if failure_class:
        return _classify_smoke_failure(failure_class)
    return _SMOKE_CLASS_SIN_NONCE


def _classify_smoke_failure(failure_class: str | None) -> str:
    """Mapea una clase de TRANSPORTE a la taxonomia de 8 del smoke.

    WOT-2026-086h. En la ruta smoke con `--timeout` corto, un
    `network_timeout` de `_classify_transport_failure` es la senal de un
    backend LENTO (no de una caida confirmada): se reclasifica `lento`, que
    DEC-086H-001 Decision 1 declara "NO se excluye del pool". Las clases de
    cuota/modelo/acceso/caida se propagan tal cual; `unknown` se conserva como
    fallback honesto (no todas las excepciones caen en las 8).
    """
    if failure_class == _FAILURE_CLASS_NETWORK:
        return _SMOKE_CLASS_LENTO
    if failure_class in (
        _FAILURE_CLASS_QUOTA,
        _FAILURE_CLASS_MODEL_UNAVAILABLE,
        _FAILURE_CLASS_SIN_ACCESO,
        _FAILURE_CLASS_PROVEEDOR_CAIDO,
    ):
        return failure_class
    return failure_class or _FAILURE_CLASS_UNKNOWN


def _provider_models_url(api_base_url: str) -> str:
    """Deriva el endpoint `/models` del proveedor desde su `api_base_url`.

    WOT-2026-086h: los backends OpenAI-compatible declaran en el perfil
    `api_base_url = <base>/v1/chat/completions`; el catalogo vive en
    `<base>/v1/models` (mismo host, mismo prefijo `/v1`). Se retira el sufijo
    `/chat/completions` SOLO si esta; si no, se anade `/models` al base tal
    cual (nunca se inventa un host ni una ruta distinta).
    """
    base = str(api_base_url or "").rstrip("/")
    for suffix in ("/chat/completions", "/messages"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return f"{base}/models"


def fetch_provider_models(
    api_key_env: str, api_base_url: str, timeout: int
) -> set[str]:
    """GET `<base>/models` del proveedor; retorna el set de IDs de modelo.

    WOT-2026-086h (DEC-086H-001 Decision 3). Esquema VERIFICADO en la
    implementacion (2026-10-09, una verificacion empirica real):

    - nan (`GET https://api.nan.builders/v1/models`, HTTP 200):
      `{"object":"models","data":[{"id":"glm5.3-flash","object":"model",
      "created":...,"owned_by":"openai"}, ...]}` -- 13 ids.
    - groq (`GET https://api.groq.com/openai/v1/models`, HTTP 200):
      misma forma `{"object":"models","data":[...]}`; cada entrada trae
      ADEMAS `name` (etiqueta legible, p.ej. "Canopy Labs Orpheus Arabic
      Saudi") junto al `id` ("canopylabs/orpheus-arabic-saudi").

    El campo que identifica el modelo que viaja en `body["model"]` de
    chat-completions es `id` EXACTO y sensible a mayusculas; `name` NO se usa.
    Por eso el match contra `profile["model"]` es por IGUALDAD EXACTA de `id`.

    Before: `api_key_env` nombra una env var ya declarada en el perfil;
        `api_base_url` es la del perfil (mismo host para perfiles del mismo
        `backend`); `timeout` corto (el del smoke). `api_key_env` ausente del
        entorno -> RuntimeError (mismo contrato que `_transport_api`).
    During: GET autenticado (`Authorization: Bearer`) con el User-Agent del
        motor; los fallos de red/HTTP se sanean como `TransportError` (misma
        via que `_transport_api`: la key NUNCA se filtra).
    After: set de ids `str`; `data` ausente o no-lista -> `TransportError`
        (contrato de respuesta incumplido, fail-closed en vez de adivinar).
    """
    api_key = _resolve_api_key(api_key_env)
    if not api_key:
        raise RuntimeError(
            f"auth por-invocacion: la variable {api_key_env} no esta en el entorno"
        )
    url = _provider_models_url(api_base_url)
    headers = {"User-Agent": ENSEMBLE_USER_AGENT}
    if "api.anthropic.com" in url:
        _validate_anthropic_url(url)
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = _ANTHROPIC_API_VERSION
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(  # noqa: S310 -- https exigido por el validador
        url,
        headers=headers,
        method="GET",
    )
    # Mismo patron que `_transport_api`: el saneado se CONSTRUYE dentro del
    # except y se LEVANTA fuera, para que ni `__cause__` ni `__context__`
    # arrastren el HTTPError crudo con la key.
    sanitized: TransportError | None = None
    raw: bytes = b""
    try:
        with _open_no_redirect(req, timeout=timeout) as resp:
            raw = resp.read()
    except Exception as exc:
        sanitized = _sanitized_transport_error(exc, api_key)
    if sanitized is not None:
        raise sanitized
    data = json.loads(raw.decode("utf-8"))
    entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise TransportError(
            "respuesta /v1/models sin lista `data`",
            status=None,
            body="",
        )
    return {
        entry["id"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }


def _fetch_models_for_group(
    names: list[str], *, config: dict, timeout: int
) -> set[str] | None:
    """UNA llamada `/v1/models` por PROVEEDOR (no por perfil).

    WOT-2026-086h: perfiles que comparten `backend` (p.ej. los 3 `nan_api`)
    comparten host, asi que el catalogo se pide UNA vez usando el primer
    perfil del grupo. `None` = no verificable (sin `api_base_url`/`api_key_env`
    o fallo de red/HTTP), y el caller DEGRADA a completion minima SOLO para
    ese proveedor (nunca inventa un endpoint), con WARN a stderr.
    """
    if not names:
        return None
    profile = config["ensemble_profiles"][names[0]]
    api_base_url = profile.get("api_base_url")
    api_key_env = profile.get("api_key_env")
    if not api_base_url or not api_key_env:
        return None
    return fetch_provider_models(api_key_env, api_base_url, timeout)


# FP-014 (docs/KNOWN_FAILURE_PATTERNS.md): un smoke con nonce trivial
# ("PONG-...") pasa en backends que luego cuelgan o fallan silenciosos con un
# prompt real -- un modelo razonador puede responder al instante a "ping" y
# agotar su presupuesto pensando sobre una pregunta con mas sustancia, sin
# emitir nunca `content` (empty_content_despite_sentinel). Este prompt fuerza
# un razonamiento MODERADO (una pregunta con 3 pasos, no una palabra) para
# que el preflight detecte esa clase de fallo antes del fanout, sin gastar el
# bundle real (varios KB) en la comprobacion.
_PREFLIGHT_PROMPT = (
    "Tienes tres tareas breves. (1) Suma 47 y 85. (2) Nombra un antonimo de "
    "'rapido'. (3) Repite exactamente este token al final de tu respuesta: "
    "{nonce}"
)

# WOT-2026-068k-followup (propuesta D, bucle L800 sobre docs/KNOWN_FAILURE_
# PATTERNS.md FP-014, adjudicado por Codex): el prompt SINTETICO de arriba no
# es representativo del payload real -- medido, un backend paso ese preflight
# (`alive: true`) y fallo con `empty_content_despite_sentinel` contra un
# bundle real de ~26 KB en la MISMA sesion. Un preflight con `content_sample`
# usa un FRAGMENTO del contenido real (truncado a este tope) en vez del
# prompt sintetico: acerca la señal al comportamiento bajo carga real sin
# gastar el bundle completo (el ahorro de tiempo del preflight depende de
# quedar MUY por debajo del payload real).
_PREFLIGHT_SAMPLE_MAX_CHARS = 4000


def preflight_profile(
    profile_name: str,
    *,
    config: dict,
    transport=None,
    nonce: str = "PREFLIGHT-OK",
    timeout: int = 60,
    content_sample: str | None = None,
    # WOT-2026-055o: mismo contrato que `smoke_profile` -- None = no registrar.
    project_root: Path | None = None,
) -> dict:
    """Smoke de CONTENIDO NO TRIVIAL: detecta backends que solo responden a ping.

    Before: `profile_name` existe en `ensemble_profiles`; `timeout` es
        DELIBERADAMENTE mas corto que el timeout normal de dispatch (300s,
        WOT-2026-063c) -- un preflight que tarda lo mismo que la ronda real
        no ahorra nada, y el objetivo es descartar backends lentos/atascados
        ANTES de comprometerse al fanout completo, no esperar su limite.
        `content_sample` (opcional) es un fragmento del bundle REAL que va a
        despacharse despues; si se pasa, sustituye a `_PREFLIGHT_PROMPT`
        sintetico (propuesta D, adjudicada por Codex sobre el defecto
        medido: el prompt sintetico NO predice el fallo con payload real).
    During: si `content_sample` esta presente, lo trunca a
        `_PREFLIGHT_SAMPLE_MAX_CHARS` y construye un prompt que pide analizar
        el fragmento en una frase Y repetir el nonce -- fuerza al backend a
        LEER y PROCESAR contenido de tamaño/naturaleza real, no solo una
        pregunta trivial de 3 pasos. Sin `content_sample`, usa
        `_PREFLIGHT_PROMPT` (compat: llamadas existentes sin el nuevo
        parametro no cambian de comportamiento). Un modelo razonador que
        agota su presupuesto sin emitir el nonce reproduce el MISMO fallo
        (`empty_content_despite_sentinel` o timeout) que produciria con el
        bundle real, pero en <=60s en vez de minutos.
    After: dict `{"profile", "alive", "detail"}` -- `alive` es True solo si
        el nonce aparece LITERAL en la respuesta (veredicto por contenido,
        igual que `smoke_profile`; nunca por exit code). Un backend que
        responde con contenido pero SIN el nonce exacto (deriva de
        instrucciones) cuenta como no vivo para este preflight: el fanout
        real exige seguir instrucciones de formato con precision. NO
        garantiza que el bundle COMPLETO (mas grande que la muestra) vaya a
        funcionar -- reduce el riesgo, no lo elimina (declarado en FP-014).
        WOT-2026-055o: con `project_root`, cada intento deja ademas UNA fila
        `task_type="exploracion"` (mismo contrato que `smoke_profile`;
        `DispatchBlockedError` no deja fila).
    """
    if content_sample:
        sample = content_sample[:_PREFLIGHT_SAMPLE_MAX_CHARS]
        prompt = (
            "Este es un fragmento de un documento real (puede estar "
            "truncado a mitad de frase, ignora eso). Resume su tema "
            "principal en UNA frase, y despues repite exactamente este "
            f"nonce: {nonce}\n\n---FRAGMENTO---\n{sample}"
        )
    else:
        prompt = _PREFLIGHT_PROMPT.format(nonce=nonce)
    messages = [{"role": "user", "content": prompt}]
    _t0 = time.perf_counter()
    try:
        reply = send_to_profile(
            profile_name,
            messages,
            config=config,
            sensitivity="public",
            transport=transport,
            timeout=timeout,
        )
    except DispatchBlockedError:
        # WOT-2026-055o: preflight de privacidad bloqueo ANTES de tocar red ->
        # no hubo ronda -> NO se registra fila (mismo criterio que smoke_profile
        # y que `run_loop_round`).
        raise
    except Exception as exc:  # mismo contrato STEP_SKIP que smoke_profile
        if project_root is not None:
            record_exploration_result(
                project_root,
                profile_name=profile_name,
                config=config,
                outcome="failed",
                latency_ms=round((time.perf_counter() - _t0) * 1000),
                failure_mode=f"{type(exc).__name__}: {exc}"[:300],
            )
        return {
            "profile": profile_name,
            "alive": False,
            "detail": f"{type(exc).__name__}: {exc}",
            "failure_class": _classify_transport_failure(exc),
        }
    alive = _probe_alive(reply, nonce)
    if project_root is not None:
        record_exploration_result(
            project_root,
            profile_name=profile_name,
            config=config,
            outcome="alive" if alive else "failed",
            latency_ms=round((time.perf_counter() - _t0) * 1000),
            failure_mode=None if alive else _probe_failure_mode(reply, "preflight"),
        )
    return {
        "profile": profile_name,
        "alive": alive,
        "detail": (reply or "")[:200].strip(),
        "failure_class": None,
    }


def record_exploration_result(
    project_root: Path,
    *,
    profile_name: str,
    config: dict,
    outcome: str,
    latency_ms: int,
    failure_mode: str | None = None,
) -> Path:
    """Append UNA fila MINIMA de trafico EXPLORATORIO (WOT-2026-055o).

    Before: `project_root` es el destino-rol (nunca el motor) con el scorecard
        en `SCORECARD_REL`; `profile_name` existe en `ensemble_profiles`;
        `outcome` es `"alive"` | `"failed"` (veredicto por CONTENIDO, igual que
        el dict que devuelven `smoke_profile`/`preflight_profile`).
    During: resuelve `backend`/`model`/`backend_key` DEL PERFIL y appenda UNA
        linea via `append_scorecard` (bajo lock, UTF-8 sin BOM, normalizado a
        `SCORECARD_FIELDS`). NO lleva `context_kind`/`input_bytes`/
        `session_id`/bundle: la fila es un RESUMEN de latencia y vida del
        backend, no un registro de auditoria de gobierno. Tampoco lleva
        `phase`/`challenge_nonce`: no es una ronda de gobierno, y por eso
        `phase_value_report` la descarta como legacy y
        `check_loop_execution` la excluye de la barrera.
    After: retorna la ruta del scorecard. `context_kind`/`input_bytes`/
        `session_id` quedan en `None` (relleno de `append_scorecard`), nunca
        poblados: fabricarlos mentiria sobre el tamano de un payload que no
        existio.

    POR QUE ESTA FUNCION Y NO `send_to_profile` (decision del bucle adversarial
    2026-09-29, ambas lentes CONFORME): cablear el registro en la primitiva
    produciria DOBLE CONTEO con los callers de gobierno (`run_loop_round`) que
    ya registran por su cuenta. Un caller ad-hoc fuera de `smoke`/`preflight`
    que quiera registrar exploracion la llama EXPLICITAMENTE.
    """
    if outcome not in ("alive", "failed"):
        raise ValueError(
            f"outcome '{outcome}' invalido para exploracion; usa 'alive' o 'failed'"
        )
    profile = config["ensemble_profiles"][profile_name]
    return append_scorecard(
        project_root,
        {
            "ts": _now_iso(),
            "event": "ronda",
            "task_type": "exploracion",
            "backend": profile.get("backend"),
            "model": profile.get("model"),
            "backend_key": profile.get("backend_key"),
            "latency_ms": latency_ms,
            "outcome": outcome,
            "failure_mode": failure_mode,
        },
    )


def _exploration_root(raw: str | None) -> Path | None:
    """Destino-rol donde apendar filas de exploracion; None = NO se registra.

    WOT-2026-055o. Resuelve `raw` (el flag `--project-root` del CLI) y, si no
    se dio, `AGENT_PROJECT_ROOT`. Devuelve None -- sin lanzar -- cuando no hay
    destino utilizable: el motor NUNCA es un destino de runtime
    (`_resolve_project_root` lo prohibe) y un smoke sin destino debe seguir
    siendo un smoke, no un crash. La degradacion NO es muda: el caller avisa
    por stderr, igual que `resolve_lens_repo_root` nombra su propio fallback.
    """
    candidato = raw if raw is not None else (os.environ.get("AGENT_PROJECT_ROOT") or "")
    if not str(candidato).strip():
        return None
    try:
        resuelto = Path(candidato).resolve()
    except (OSError, ValueError):
        return None
    if resuelto == MOTOR_ROOT or not resuelto.is_dir():
        return None
    return resuelto


def resolve_fallback_backend(
    pool_backend: str,
    *,
    config: dict,
    check_alive=None,
    exclude_profiles: frozenset[str] = frozenset(),
    project_root: Path | None = None,
) -> str:
    """Elige un perfil de backend con `backend` DISTINTO al del pool auditado.

    Before: `pool_backend` es el valor `backend` (p.ej. `nan_api`) del pool
        que se esta auditando; "clase distinta" (WOT-2026-026k) se define
        como `profile["backend"] != pool_backend`, NUNCA una taxonomia mas
        fina. `config` es la config ya cargada (`load_motor_config()` o
        equivalente) con `ensemble_profiles` y `backends`. `check_alive` es
        inyectable para tests hermeticos; por defecto usa `smoke_profile`
        (round-trip real por CONTENIDO, nunca por exit code).
    During: recorre `ensemble_profiles` en orden estable (orden de
        insercion del dict de config), descarta los perfiles cuyo
        `backend` coincide con `pool_backend` O cuyo nombre este en
        `exclude_profiles`, y prueba cada candidato con
        `check_alive(profile_name, config=config)` hasta encontrar uno
        vivo. `check_alive` debe devolver un dict con clave `alive: bool`
        (mismo contrato que `smoke_profile`).
    After: retorna el `profile_name` del primer candidato vivo de clase
        distinta. Si no hay NINGUN candidato de clase distinta (o ninguno
        vivo), lanza `DispatchBlockedError` fail-cerrado: el caller NUNCA
        debe caer de vuelta a `pool_backend` en silencio.

    HALLAZGO DE AUDITORIA FRIA (H5, 2026-09-29): `resolve_similar_fallback`
        delega aqui en 4 puntos cuando la familia se agota, pero hasta esta
        correccion NO propagaba su propio `exclude_profiles` -- el
        parametro se detenia en la frontera de esa funcion. Esto reabria
        exactamente el bug de ping-pong (medido en vivo: 3 llamadas reales
        de red) que `exclude_profiles` existe para cerrar, porque este
        delegado podia devolver un perfil YA intentado en la cadena si
        pertenecia a una clase de backend distinta del `pool_backend`
        actual (cierto con frecuencia en cadenas de 3+ pasos). El test
        `test_run_loop_round_no_ping_pong_between_two_family_members`
        maquillaba este camino real mockeando `resolve_fallback_backend`
        por completo, asi que el hueco sobrevivio sin que ningun test lo
        ejerciera -- lo cazo una auditoria fria de sesion nueva, no un
        test propio.
    """
    if check_alive is None:
        check_alive = smoke_profile

    profiles = selectable_profiles(config)
    candidates = [
        name
        for name, profile in profiles.items()
        if profile.get("backend") != pool_backend and name not in exclude_profiles
    ]
    # Cuarentena (diseno Seccion 5): el filtro de exclusion se aplica en
    # AMBOS constructores de candidatos -- el delegado aqui es una de las
    # rutas por las que un perfil cuarentenado podria re-entrar (hallazgo 5
    # de la ronda: "las delegaciones pueden volver a considerar perfiles
    # cuarentenados"). `project_root=None` (llamantes de test/legacy) no
    # consulta el artefacto; los llamantes productivos pasan el destino.
    if project_root is not None and candidates:
        candidates = _filter_quarantined(
            candidates,
            config=config,
            quarantine=read_quarantine(project_root, config=config),
        )
    if not candidates:
        raise DispatchBlockedError(
            f"sin candidatos de clase distinta a '{pool_backend}' en "
            "ensemble_profiles: fallback fail-cerrado (WOT-2026-026k)"
        )

    tried: list[str] = []
    for name in candidates:
        result = check_alive(name, config=config)
        tried.append(f"{name}:{'alive' if result.get('alive') else 'dead'}")
        if result.get("alive"):
            return name

    raise DispatchBlockedError(
        f"ningun candidato de clase distinta a '{pool_backend}' esta vivo "
        f"(probados: {', '.join(tried)}); fallback fail-cerrado (WOT-2026-026k)"
    )


def _profile_p50_latency_ms(
    profile_name: str, *, config: dict, rows: list[dict]
) -> float | None:
    """P50 de latencia (ms) de un perfil en el scorecard, o None sin datos.

    Before: `rows` es la lista de filas `event=="ronda"` de `_read_scorecard`
        (ya leida por el caller, para no releer el fichero por candidato).
    During: filtra filas cuyo (backend, model) coincide con el perfil, ordena
        `latency_ms` y toma la mediana (n impar) o el promedio de los dos
        centrales (n par) -- mismo criterio de "p50" ya usado en los censos
        manuales de esta sesion (`phase_value_report.py` y las propuestas de
        diseno de fallback).
    After: retorna el p50 en ms, o `None` si el perfil no tiene ninguna fila
        con `latency_ms` numerico (no se inventa un valor).
    """
    profile = config.get("ensemble_profiles", {}).get(profile_name, {})
    backend, model = profile.get("backend"), profile.get("model")
    latencies = sorted(
        row["latency_ms"]
        for row in rows
        if row.get("backend") == backend
        and row.get("model") == model
        and isinstance(row.get("latency_ms"), (int, float))
    )
    if not latencies:
        return None
    mid = len(latencies) // 2
    if len(latencies) % 2:
        return float(latencies[mid])
    return (latencies[mid - 1] + latencies[mid]) / 2.0


# Orden del usuario 2026-11-16: los modelos `nan/*` solo se lanzan por las dos
# rutas de agente (opencode primero, kilo de respaldo). Dentro de la familia,
# el hermano por la OTRA ruta se prueba ANTES que cualquier otro candidato y no
# se le aplica el filtro de latencia (es una preferencia de ruta, no de rapidez).
_NAN_AGENT_ROUTE_SIBLING = {"opencode": "kilo", "kilo": "opencode"}


def _nan_route_sibling_candidates(
    failed: dict, candidates: list[str], config: dict
) -> list[str]:
    """Hermanos `nan/*` de `candidates` por la otra ruta de agente (opencode<->kilo).

    Before: `failed` es el perfil caido; `candidates` son los de su familia.
    During: solo si el caido es `nan/*` por opencode o kilo; devuelve los
        candidatos `nan/*` de la ruta contraria, en el orden recibido.
    After: lista vacia si el caido no es un lente nan por agente (cero efecto
        sobre el resto de familias).
    """
    sibling = _NAN_AGENT_ROUTE_SIBLING.get(failed.get("backend"))
    if sibling is None or not str(failed.get("model", "")).startswith("nan/"):
        return []
    profiles = config.get("ensemble_profiles", {})
    return [
        name
        for name in candidates
        if profiles.get(name, {}).get("backend") == sibling
        and str(profiles.get(name, {}).get("model", "")).startswith("nan/")
    ]


def resolve_similar_fallback(
    failed_profile: str,
    *,
    config: dict,
    project_root: Path,
    max_latency_ratio: float = 2.0,
    min_samples_for_ranking: int = 10,
    max_attempts: int = 3,
    exclude_profiles: frozenset[str] = frozenset(),
    check_alive=None,
) -> str:
    """Fallback en DOS pasos: familia de modelo, luego rendimiento similar.

    WOT-2026-083a (diseno: `.agent/planning/PROPUESTA_fallback_familia_
    rendimiento.md`, verificado por bucle adversarial real de 7 lentes antes
    de implementar). Orden EXPLICITO del operador: primero se acota el
    espacio por FAMILIA (`MODEL_FAMILY_MAP`), despues se descartan los
    candidatos de esa familia cuyo rendimiento historico es demasiado lento.
    Medido en esta sesion (scorecard real): la familia `glm` sola tiene una
    dispersion de latencia de 6.4x entre backends (141s vs 900s) -- agrupar
    solo por familia, sin filtrar por rendimiento, puede convertir un
    fallback en una ronda mucho mas lenta que el perfil que fallo.

    Before: `failed_profile` existe en `ensemble_profiles` y tiene una
        entrada en `MODEL_FAMILY_MAP` (si no la tiene, este fallback no puede
        acotar por familia y DELEGA integro en `resolve_fallback_backend`,
        nunca inventa una familia). `check_alive` es inyectable para tests
        hermeticos; por defecto usa `smoke_profile` (round-trip real por
        CONTENIDO, igual que `resolve_fallback_backend`).
    During:
        1. Resuelve la familia de `failed_profile` via `MODEL_FAMILY_MAP`.
        2. Lista candidatos vivos-en-config de la MISMA familia, excluyendo
           `failed_profile`.
        3. Si no hay familia o no hay candidatos de esa familia, DELEGA en
           `resolve_fallback_backend` (mismo backend de origen que el pool
           del perfil caido) -- es el paso 2 declarado por el operador
           ("si family no da candidato aceptable, buscar por rendimiento"),
           reusando el mecanismo YA EXISTENTE en vez de duplicar logica.
        4. Calcula el p50 historico (`_profile_p50_latency_ms`) del perfil
           caido y de cada candidato de la familia. Filtra los candidatos
           cuyo p50 sea <= `p50(failed_profile) * max_latency_ratio`. Un
           candidato SIN historico (`p50 is None`) se conserva (no se
           descarta por falta de dato: usar el dato que haya, con aviso --
           decision del operador en `PROPUESTA_loop_shapes_1-4-2_y_
           seleccion_backend.md` seccion 3), pero se ordena DESPUES de los
           que si tienen dato, nunca antes.
        5. Si el filtro de rendimiento deja la lista vacia, DELEGA en
           `resolve_fallback_backend` (mismo criterio que el paso 3): la
           familia dio candidatos pero ninguno con rendimiento aceptable.
        6. Prueba los candidatos supervivientes en orden de p50 ascendente
           (mas rapido primero; los sin dato al final) con `check_alive`
           hasta encontrar uno vivo.
    After: retorna el `profile_name` elegido. Si ningun candidato de la
        familia esta vivo, propaga a `resolve_fallback_backend` como ultimo
        recurso (nunca devuelve un candidato muerto, nunca cae en silencio
        al `failed_profile` original). Si `resolve_fallback_backend` tampoco
        encuentra nada, su `DispatchBlockedError` fail-cerrado se propaga
        sin capturar.

    AVISO DE CONFIANZA (obligatorio, no opcional): si el candidato elegido
        tiene menos de `min_samples_for_ranking` filas en el scorecard, el
        caller DEBE anunciar la baja confianza del dato -- este metodo no
        imprime nada (es una funcion pura de resolucion), pero el receipt
        de la ronda subsiguiente es responsabilidad del caller. Ver DoD
        pendiente en la propuesta de diseno: el umbral 10 es un borrador de
        sesion, no un valor barrido contra la meseta real.

    LIMITE DE GASTO (`max_attempts`, hallazgo de auditoria de cableado
        2026-09-29): sin tope, una familia con muchos miembros vivos pero
        todos caidos intentaria una llamada real de pago por candidato antes
        de rendirse -- el `check_alive` por defecto (`smoke_profile`) golpea
        la red de verdad. `max_attempts` acota cuantos candidatos de la
        familia se prueban (los primeros N del orden por p50, el resto se
        descarta) antes de delegar en `resolve_fallback_backend`; NO reduce
        la seguridad fail-cerrada (`resolve_fallback_backend` sigue siendo
        el ultimo recurso, con su propio fail-closed intacto), solo el COSTE
        de la busqueda por familia.

    PING-PONG ENTRE DOS MIEMBROS DE LA MISMA FAMILIA (`exclude_profiles`,
        medido en vivo 2026-09-29): A falla -> se prueba B (companero de
        familia) -> B TAMBIEN falla con un transporte distinto -> desde el
        punto de vista de B, A es un companero de familia igual de valido,
        asi que sin esta exclusion `run_loop_round` podria re-intentar A un
        SEGUNDO ciclo completo. Medido: cadena real
        openrouter/nemotron -> nvidia/nemotron -> openrouter/nemotron ->
        proposer_claude (3 llamadas reales de red por errores SSE
        transitorios, ninguna de cuota). `exclude_profiles` acumula, a lo
        largo de la cadena de reintentos de `run_loop_round`, todos los
        perfiles YA intentados (el original + cada sustituto fallido) y los
        saca del universo de candidatos aqui, ANTES de rankear -- no depende
        de que `max_attempts` los descarte por casualidad de orden.
    """
    if check_alive is None:
        check_alive = smoke_profile

    profiles = config.get("ensemble_profiles", {})
    failed = profiles.get(failed_profile, {})
    failed_key = (failed.get("backend"), failed.get("model"))
    familia = MODEL_FAMILY_MAP.get(failed_key)
    if failed_key in FALLBACK_DIRECTO_SIN_HERMANO:
        familia = None
    excluded = exclude_profiles | {failed_profile}
    # Cuarentena: un solo disco-read por invocacion; el filtro se aplica
    # ANTES del ranking (precedencia Seccion 5-bis: 1) cuarentena,
    # 2) ranking de latencia, 3) leaders/status NO participan).
    quarantine = read_quarantine(project_root, config=config)

    if familia is None:
        return resolve_fallback_backend(
            failed.get("backend"),
            config=config,
            check_alive=check_alive,
            exclude_profiles=excluded,
            project_root=project_root,
        )

    same_family = [
        name
        for name, profile in selectable_profiles(config).items()
        if name not in excluded
        and MODEL_FAMILY_MAP.get((profile.get("backend"), profile.get("model")))
        == familia
    ]
    same_family = _filter_quarantined(same_family, config=config, quarantine=quarantine)
    if not same_family:
        return resolve_fallback_backend(
            failed.get("backend"),
            config=config,
            check_alive=check_alive,
            exclude_profiles=excluded,
            project_root=project_root,
        )

    rows, _ = _read_scorecard(project_root)
    ronda_rows = [r for r in rows if r.get("event") == "ronda"]
    ordered = _rank_family_candidates_by_latency(
        same_family,
        failed_profile=failed_profile,
        config=config,
        rows=ronda_rows,
        max_latency_ratio=max_latency_ratio,
    )
    route_siblings = _nan_route_sibling_candidates(failed, same_family, config)
    if route_siblings:
        ordered = route_siblings + [n for n in ordered if n not in route_siblings]
    if not ordered:
        return resolve_fallback_backend(
            failed.get("backend"),
            config=config,
            check_alive=check_alive,
            exclude_profiles=excluded,
            project_root=project_root,
        )

    tried: list[str] = []
    for name in ordered[:max_attempts]:
        result = check_alive(name, config=config)
        tried.append(f"{name}:{'alive' if result.get('alive') else 'dead'}")
        if result.get("alive"):
            return name

    return resolve_fallback_backend(
        failed.get("backend"),
        config=config,
        check_alive=check_alive,
        exclude_profiles=excluded,
        project_root=project_root,
    )


def _rank_family_candidates_by_latency(
    candidates: list[str],
    *,
    failed_profile: str,
    config: dict,
    rows: list[dict],
    max_latency_ratio: float,
) -> list[str]:
    """Filtra por presupuesto de latencia y ordena por p50 ascendente.

    Un candidato sin `latency_ms` propio en el scorecard se CONSERVA (usar el
    dato que haya, con el caller responsable de avisar la baja confianza) y
    se ordena AL FINAL, nunca antes de uno con dato real. Sin baseline del
    perfil caido (`failed_profile` sin historico), no hay presupuesto que
    aplicar: se devuelven todos los candidatos, sin filtrar.
    """
    failed_p50 = _profile_p50_latency_ms(failed_profile, config=config, rows=rows)
    scored = [
        (name, _profile_p50_latency_ms(name, config=config, rows=rows))
        for name in candidates
    ]
    if failed_p50 is not None:
        scored = [
            (name, p50)
            for name, p50 in scored
            if p50 is None or p50 <= failed_p50 * max_latency_ratio
        ]
    scored.sort(key=lambda pair: (1, 0.0) if pair[1] is None else (0, pair[1]))
    return [name for name, _ in scored]


def _load_lens_filter():
    """Importa `filter_lens_output` del script hermano (WOT-2026-039c).

    Before: `scripts/filter_lens_output.py` existe (entregado por 027o).
    During: carga por ruta y registra en sys.modules antes de ejecutar
        (el modulo carga a su vez check_bundle_receipts por el mismo patron).
    After: retorna la funcion. Lanza ImportError si no carga: sin filtro NO se
        corre en modo degradado -- un pipeline que declara el filtro y lo
        pierde en silencio seria exactamente el fail-open que este ticket
        cierra.
    """
    path = Path(__file__).resolve().parent / "filter_lens_output.py"
    spec = importlib.util.spec_from_file_location("filter_lens_output", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensivo
        raise ImportError(f"no se puede cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["filter_lens_output"] = module
    spec.loader.exec_module(module)
    return module.filter_lens_output


def _load_receipt_checker():
    """Importa `check_bundle` de check_bundle_receipts SIN modificarlo (WOT-2026-042k).

    Before: `scripts/check_bundle_receipts.py` existe y define `check_bundle(text, root)`.
    During: carga por ruta y REGISTRA en `sys.modules` antes de ejecutar -- un
        `@dataclass` del modulo lo exige (mismo patron que `filter_lens_output`).
    After: retorna la funcion, o `None` si el modulo no carga. A diferencia del
        filtro de salida, aqui NO es fail-closed: el canary OBSERVA, y perder el
        observador no debe tumbar un fan-out legitimo.
    """
    path = Path(__file__).resolve().parent / "check_bundle_receipts.py"
    try:
        spec = importlib.util.spec_from_file_location("check_bundle_receipts", path)
        if spec is None or spec.loader is None:  # pragma: no cover - defensivo
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules["check_bundle_receipts"] = module
        spec.loader.exec_module(module)
        return module.check_bundle
    except (OSError, ImportError, AttributeError):  # pragma: no cover - defensivo
        return None


CANARY_LOG_REL = Path(".agent/runtime/ensemble/receipt_canary.jsonl")

# ---------------------------------------------------------------------------
# Inventario cerrado de artefactos de runtime (H2+H9, WOT-2026-084a)
# Cada artefacto JSON/JSONL de lectura/escritura mecanizada bajo
# `.agent/runtime/ensemble/` DEBE tener su constante `_REL` registrada aqui.
# Los ficheros manuales sueltos (bundles, logs de sesion) NO forman parte de
# este inventario -- ver `PROPUESTA_rotacion_runtime_ensemble.md` Seccion 4.
# ---------------------------------------------------------------------------
ENSEMBLE_RUNTIME_ARTIFACTS: dict[str, Path] = {
    "SCORECARD_REL": SCORECARD_REL,
    "LEADERS_REL": LEADERS_REL,
    "FALLBACK_EVENTS_REL": FALLBACK_EVENTS_REL,
    "EMITTED_NONCES_REL": EMITTED_NONCES_REL,
    "FAMILY_LEADERS_REL": FAMILY_LEADERS_REL,
    "BACKEND_STATUS_REL": BACKEND_STATUS_REL,
    "QUARANTINE_REL": QUARANTINE_REL,
    "CANARY_LOG_REL": CANARY_LOG_REL,
    "USAGE_REL": USAGE_REL,
}


def _iter_ensemble_runtime_rel_constants() -> dict[str, Path]:
    """Devuelve todas las constantes module-level `*_REL` que apuntan a
    `.agent/runtime/ensemble/` (Path o str cuyo repr contiene esa subcadena).

    This function introspects the module globals to find every constant whose
    name ends with ``_REL`` and whose value is a ``pathlib.Path`` or ``str``
    containing ``"runtime/ensemble/"``.  Used by tests to verify that
    ``ENSEMBLE_RUNTIME_ARTIFACTS`` is in sync with the actual constants defined
    in this module -- a manual copy-pasted list is not enough to catch new
    artefacts added without registration.
    """
    import sys as _sys

    _mod = _sys.modules[__name__]
    result: dict[str, Path] = {}
    for _name, _val in vars(_mod).items():
        if not _name.endswith("_REL"):
            continue
        _repr: str = repr(_val)
        if "runtime/ensemble/" not in _repr:
            continue
        # Normalise str -> Path so the return type is uniform.
        if isinstance(_val, Path):
            result[_name] = _val
        else:
            result[_name] = Path(_val)
    return result


def _persist_canary_measurement(measurement: dict) -> None:
    """Anade la medicion del canary como una linea NDJSON. NUNCA lanza.

    WOT-2026-042k, hueco senalado por el MANAGER_REVIEW: sin artefacto, el DoD
    de promocion a bloqueante ("cuando sus mediciones muestren saneado el rojo")
    no es ejecutable, porque no hay mediciones que consultar.

    Before: `measurement` es el dict que devuelve `receipt_canary`.
    During: append con el MISMO patron que el scorecard -- lock del SO +
        write binario unico, de modo que dos fan-outs concurrentes no entrelacen
        lineas. Reutiliza `_locked_for_append` en vez de abrir un segundo
        mecanismo de escritura.
    After: la linea queda en `<motor>/.agent/runtime/ensemble/receipt_canary.jsonl`.
        Ante CUALQUIER error de I/O degrada en silencio: observar es opcional,
        enviar no. Un canary que rompe el envio deja de ser canary.
    """
    try:
        path = MOTOR_ROOT / CANARY_LOG_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        row = dict(measurement)
        row["timestamp"] = _now_iso()
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        with open(path, "ab") as handle, _locked_for_append(handle):
            handle.write(line)
            handle.flush()
    except (OSError, ValueError, TypeError):  # pragma: no cover - defensivo
        return


def receipt_canary(
    payload: str,
    *,
    root: Path,
    ticket: str,
    session_id: str | None = None,
) -> dict | None:
    """CANARY de recibos sobre el bundle que sale al fan-out (WOT-2026-042k).

    CONTRATO CANARY -- declarado explicitamente, porque "modo canary" sin estas
    cuatro respuestas es una palabra, no un modo:

    1. QUE AUDITA: el `payload` REAL de ESTE envio, no un glob del arbol. Es la
       diferencia que evita el deadlock de WOT-2026-042h: la deuda historica
       (35 pass / 19 fail sobre 54 bundles con `## PROBE`, medido 2026-07-27 con
       `--root <motor>`) NUNCA es evaluada, porque solo se mira lo que esta
       sesion esta a punto de enviar.
    2. QUE CUENTA COMO ROJO: >=1 seccion `## PROBE` sin recibo valido. Un payload
       SIN secciones `## PROBE` no es rojo: es `n/a` (no todos los pipelines son
       bundles de gobernanza con recibos).
    3. BLOQUEA O AVISA: **NO BLOQUEA**. Emite WARN a stderr y devuelve el conteo.
       Cablear fail-closed nace en rojo (1 de cada 3 bundles historicos falla) y
       reproduciria el deadlock que ya tumbo a 042h. Promover a bloqueante es
       decision posterior, CON los datos que este canary recoge.
    4. QUE ARTEFACTO CONSERVA: una linea NDJSON por medicion en
       `<motor>/.agent/runtime/ensemble/receipt_canary.jsonl`, ademas de
       devolverla al llamante. La primera version solo la devolvia, y el review
       lo marco como hueco con razon: sin artefacto, el DoD que el propio
       `guard_wiring_policy.yaml` escribe -- "promover a bloqueante cuando sus
       mediciones muestren saneado el rojo historico" -- es INEJECUTABLE, porque
       no habria mediciones que consultar. Un WARN a stderr que nadie agrega es
       indistinguible de no hacer nada.

    Before: `payload` es el texto que ira a las lentes; `root` es el repo contra
        el que resuelven los `path:` de los recibos.
    During: read-only. Si el checker no carga, devuelve None (degrada en
        silencio: observar es opcional, enviar no).
    After: devuelve `{"probes", "ok", "failed", "ticket", "session_id"}` o None
        si no aplica. NUNCA lanza ni bloquea el envio.
    """
    check_bundle = _load_receipt_checker()
    if check_bundle is None:
        return None
    try:
        results = check_bundle(payload, root)
    except (OSError, ValueError):  # pragma: no cover - defensivo
        return None
    if not results:
        return None
    failed = [r for r in results if not r.ok]
    measurement = {
        "probes": len(results),
        "ok": len(results) - len(failed),
        "failed": len(failed),
        "ticket": ticket,
        "session_id": session_id,
    }
    _persist_canary_measurement(measurement)
    if failed:
        print(
            f"[receipt-canary] WARN {ticket}: {len(failed)}/{len(results)} probe(s) "
            f"sin recibo valido en el bundle que sale al fan-out (NO bloquea; "
            f"WOT-2026-042k). Revalida: python scripts/check_bundle_receipts.py "
            f"--bundle <bundle.md> --root {root}",
            file=sys.stderr,
        )
        for r in failed:
            print(f"[receipt-canary]   {r.header}", file=sys.stderr)
            for p in r.problems:
                print(f"[receipt-canary]     - {p}", file=sys.stderr)
    else:
        print(
            f"[receipt-canary] OK {ticket}: {len(results)} probe(s) con recibo valido.",
            file=sys.stderr,
        )
    return measurement


def bundle_sha256(content: str) -> str:
    """SHA-256 hexdigest del contenido EXACTO que el despachador envia a la lente.

    WOT-2026-044l. Se calcula SOLO desde `content` (la cadena que
    `send_to_profile` recibe como `content` del mensaje `user`), nunca desde la
    respuesta de la lente: es el despachador quien certifica QUE se envio, no
    la lente quien lo declara. Dos bundles byte-identicos producen el mismo
    hash; alterar un solo caracter del bundle entre la emision del nonce y el
    despacho produce un hash DISTINTO (DoD d).
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def run_lens_sequence(
    steps: Sequence[tuple[dict, Callable[[], dict]]],
    *,
    batch_total_budget_s: float | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[list[dict], list[dict], bool]:
    """Ejecuta pasos de lente respetando un presupuesto total opcional.

    Before: ``steps`` contiene al menos un paso; cada paso declara los campos
        de su futura entrada de transcript y una callable que ejecuta una
        unica lente.
    During: toma el reloj al inicio y comprueba el deadline antes de cada
        callable; los pasos no ejecutados se convierten en pendientes.
    After: retorna ``(completadas, pendientes, exhausto)`` sin ejecutar ningun
        paso pendiente; ``None`` conserva la ejecucion sin limite total.
    """
    if not steps:
        raise ValueError("run_lens_sequence requiere al menos un paso")
    if batch_total_budget_s is not None and batch_total_budget_s < 0:
        raise ValueError("batch_total_budget_s no puede ser negativo")
    clock = time.monotonic if clock is None else clock
    deadline = None
    if batch_total_budget_s is not None:
        deadline = clock() + batch_total_budget_s
    completed: list[dict] = []
    pending: list[dict] = []
    exhausted = False
    for index, (_metadata, execute) in enumerate(steps):
        if deadline is not None and clock() >= deadline:
            exhausted = True
            pending.extend({**item, "pending": True} for item, _ in steps[index:])
            break
        completed.append(execute())
    return completed, pending, exhausted


def _ronda_pide_cita(
    task_type: str, commit_sha: str | None, challenge_nonce: str | None
) -> bool:
    """Determina si una ronda debe pedir y medir una cita.

    Before: se reciben el tipo de tarea y el par opcional de trazabilidad.
    During: exige ambos valores y excluye las rondas de exploracion.
    After: devuelve si la ronda cuenta para el contrato de citas.
    """
    return bool(commit_sha and challenge_nonce) and task_type != "exploracion"


def _cita_de_la_respuesta(
    reply: str | None,
    *,
    project_root: Path,
    commit_sha: str,
    motor_root: str | Path | None = None,
) -> str | None:
    """Mide la cita de una respuesta si contiene texto de modelo medible.

    Before: `reply` es la respuesta cruda y `commit_sha` identifica la ronda.
    During: sanea ruido de shell y excluye respuestas vacias, fallidas o mudas.
    After: devuelve el estado de cita medido o `None` si no corresponde medir.
    """
    texto = _strip_leading_shell_noise((reply or "").strip())
    if (
        not texto
        or texto.startswith(_TRANSPORT_FAILED_PREFIX)
        or _event_stream_has_no_model_text(texto)
    ):
        return None
    return medir_cita_ronda(
        texto,
        motor_root=Path(motor_root) if motor_root is not None else MOTOR_ROOT,
        project_root=project_root,
        commit_sha=commit_sha,
    )


def _record_round(
    project_root: Path,
    *,
    ticket: str,
    task_type: str,
    rol: str,
    profile: dict,
    backend_version: str | None,
    ronda: int,
    reply: str,
    input_bytes: int,
    context_kind: str,
    failure_mode: str | None = None,
    session_id: str | None = None,
    latency_ms: int | None = None,
    outcome_override: str | None = None,
    phase: str | None = None,
    loop_id: str | None = None,
    backend_key: str | None = None,
    commit_sha: str | None = None,
    challenge_nonce: str | None = None,
    bundle_sha256_value: str | None = None,
    requested_profile: str | None = None,
    requested_backend_key: str | None = None,
    cita: str | None = None,
) -> None:
    # WOT-2026-039c: `outcome_override` permite registrar una salida DESCARTADA
    # por el filtro de lente sin vaciar `reply` -- vaciarlo para forzar el
    # outcome mentiria sobre lo que respondio el backend y borraria la
    # evidencia. La derivacion original (texto vacio -> no-aportacion) se
    # conserva intacta cuando no se pasa override.
    text = (reply or "").strip()
    # WOT-2026-046b: saneado de ruido de shell (CLI wrapper) del inicio del
    # texto. Se aplica ANTES del truncado a 500 y ANTES del check de
    # transporte fallido (048g) porque un transporte fallido cuyo texto empiece
    # por uno de estos prefijos sigue siendo fallido; el saneado solo elimina
    # la capa del CLI, no clasifica el transporte. Prefijos: `_SHELL_NOISE_PREFIXES`.
    _raw_chars = len(text)  # output_chars mide el texto CRUDO (DoD 2, contract)
    text = _strip_leading_shell_noise(text)
    # WOT-2026-152x (H148): un stream de eventos SIN texto del modelo (kilo
    # `--format json` con solo step_start/step_finish) no es una intervencion: se
    # registra muda (output_chars 0 + no-aportacion) igual que una respuesta
    # vacia. La evidencia conserva el stream crudo (text[:500]); failure_mode
    # queda intacto. Fail-open: ver `_event_stream_has_no_model_text`.
    if _event_stream_has_no_model_text(text):
        _raw_chars = 0
        outcome_override = outcome_override or "no-aportacion"
    # WOT-2026-048g: un transporte que fallo (rc != 0) NO es una intervencion.
    # Se deriva AQUI, en el registrador, y no solo en el bucle `run`, porque
    # `run_loop_round` -- la ruta que usa el gobierno por chat -- no pasa por el
    # filtro de lente y registraba la basura como aportacion valida. El texto se
    # CONSERVA (es la evidencia de que devolvio el backend); lo que cambia es su
    # clasificacion. Un `outcome_override` explicito del caller sigue mandando.
    if text.startswith(_TRANSPORT_FAILED_PREFIX):
        rc_line = text[len(_TRANSPORT_FAILED_PREFIX) :].split("\n", 1)[0].strip()
        outcome_override = outcome_override or "no-aportacion"
        # WOT-2026-086d: la clase sale de la MISMA taxonomia que los fallos del
        # canal `api` (sin status HTTP: decide el marcador de texto), para que
        # `quota_exhausted` se lea sin abrir la evidencia.
        failure_class = _classify_transport_failure(RuntimeError(text))
        failure_mode = failure_mode or f"transport_failed: {rc_line}; {failure_class}"
    # WOT-2026-046b: si tras el saneado no queda texto, es backend mudo/caido,
    # no una respuesta valida. El mismo mecanismo que 048g para rc != 0.
    if not text:
        outcome_override = outcome_override or "no-aportacion"
        failure_mode = failure_mode or "shell_noise_only"
    append_scorecard(
        project_root,
        {
            "ts": _now_iso(),
            "event": "ronda",
            "ticket": ticket,
            "rol": rol,
            "task_type": task_type,
            "backend": profile["backend"],
            "model": profile.get("model"),
            "backend_version": backend_version,
            "ronda": ronda,
            "outcome": outcome_override or ("no-aportacion" if not text else None),
            "evidencia": text[:500] or "(respuesta vacia)",
            "input_bytes": input_bytes,
            "context_kind": context_kind,
            "failure_mode": failure_mode,
            "session_id": session_id,
            "latency_ms": latency_ms,
            # WOT-2026-026q: ausentes (None) en las rondas del runner CLI, que
            # no pertenece a ningun bucle del registro citable.
            "phase": phase,
            "loop_id": loop_id,
            "backend_key": backend_key,
            # WOT-2026-040b: None en el runner CLI (no hay challenge emitido);
            # solo los bucles de gobierno atan el receipt al commit + al nonce
            # emitido fuera.
            "commit_sha": commit_sha,
            "challenge_nonce": challenge_nonce,
            # WOT-2026-043q: se mide sobre `text` (crudo, ANTES de saneado 046b) y NO
            # sobre `evidencia`, que va truncada a 500. 0 == el backend no
            # aporto nada; es el unico observable que distingue "corrio y callo"
            # de "corrio y respondio".
            "output_chars": _raw_chars,
            # WOT-2026-048g: el DECLARADO va en `model`; este es el que el
            # backend dijo usar. Que difieran es la senal que 047y no podia dar.
            "model_reported": profile.get(_REPORTED_MODEL_KEY),
            # WOT-2026-042v: lo sella `send_to_profile` sobre el profile. None =
            # la ronda no paso por el dispatcher (fila historica o caller que no
            # despacha): AUSENCIA de dato, que no es lo mismo que `motor`.
            "lens_scope": profile.get(_LENS_SCOPE_KEY),
            # WOT-2026-548: None en rondas normales; en un fallback identifica
            # el perfil pedido, mientras `profile` conserva el ejecutado.
            "requested_profile": requested_profile,
            "requested_backend_key": requested_backend_key,
            # WOT-2026-089n: canal DECLARADO del perfil (api | agent | None).
            # Permite analizar rendimiento por S (sin filesystem) vs F (con
            # filesystem) sin un join manual contra agents.json.
            "channel": profile.get("channel"),
            # WOT-2026-063d: ruta de consumo EFECTIVA (sse | no-sse | None).
            # None para el canal `agent` (`_transport_api` no se invoca) o si
            # el transporte fallo antes de llegar a `urlopen` -- ausencia de
            # dato, igual que `lens_scope` cuando la ronda no pasa por el
            # dispatcher.
            "sse_route": profile.get(_SSE_ROUTE_KEY),
            # WOT-2026-044l: SHA-256 del bundle EXACTO enviado a la lente,
            # calculado por el llamador (que tiene `content`) antes de invocar
            # este registrador. None cuando la fila no llego a leer un bundle
            # (usage-error, missing-nonce).
            "bundle_sha256": bundle_sha256_value,
            "cita": cita,
            **(profile.get("_level_gate_receipt") or {}),
            **(
                {"post_round_incident": True}
                if profile.get("post_round_incident")
                else {}
            ),
        },
    )


def run_loop_round(  # noqa: C901 - WOT-2026-034a anade el fallback de sintesis glm->nan a una funcion ya en el umbral (10)
    profile_name: str,
    content: str,
    *,
    config: dict,
    project_root: Path,
    repo_scope_override: str | None = None,
    ticket: str,
    task_type: str,
    rol: str,
    phase: str,
    loop_id: str,
    backend_key: str,
    sensitivity: str,
    ronda: int = 0,
    context_kind: str = "diff",
    transport=None,
    session_id: str | None = None,
    commit_sha: str | None = None,
    challenge_nonce: str | None = None,
    motor_root: str | Path | None = None,
    author_model: str | None = None,
    reviewer_model: str | None = None,
    peticion_usuario: str | None = None,
    peticion_store_path: Path | None = None,
    peticion_anchor: str | None = None,
    no_substitute: bool = False,
    requested_profile: str | None = None,
    requested_backend_key: str | None = None,
    _tried_profiles: frozenset[str] = frozenset(),
) -> str:
    """UNA ronda de un bucle de GOBIERNO (`launched_from: chat`), registrada.

    WOT-2026-026q. `run_pipeline` es el runner de la CLI y registra SOLO sus
    propias rondas; los bucles `1->9->2` (CONTRACT_AUDIT, MANAGER_REVIEW,
    CLOSE) los despacha el chat paso a paso, sin pasar por ese bucle, y por
    eso su telemetria se perdia entera: el scorecard quedaba MUDO y los campos
    `phase`/`loop_id`/`backend_key` del schema (WOT-2026-037b) no tenian ni un
    escritor. Esta funcion es el hueco que faltaba en el RUNNER.

    El registro va AQUI y NO en `send_to_profile` a proposito: esa primitiva la
    comparte el smoke check (`_premise_check`), cuyo trafico NO debe contar --
    un backend caido no puede ensuciar el ranking-- y los callers de
    `run_pipeline` ya registran via `_record_round`. Cablearlo en la primitiva
    produciria doble-conteo mas ruido de smoke.

    Before: `profile_name` existe en `ensemble_profiles`; `task_type` pertenece
        a `TASK_TYPES`; `phase`/`loop_id`/`backend_key` son los del registro
        citable de bucles (`.agent/config/agents.json::ensemble_registry`, ver
        `scripts/discover_loops.py`). `commit_sha`/`challenge_nonce`
        (WOT-2026-040b), cuando el caller los pasa, atan el receipt al commit
        bajo review y al nonce EMITIDO FUERA (`emit-nonce` ->
        `emitted_nonces.jsonl`), NO uno que esta funcion invente.
        WOT-2026-066t: si `task_type` pertenece a `GOVERNANCE_TASK_TYPES`, el
        par NO es opcional -- `_validated_governance_pair` lo exige VALIDO
        (sha que resuelve + nonce en el ledger para ESE sha, emitido ANTES) y
        normaliza `commit_sha` a sha40 antes de registrarlo. `motor_root`, si
        se proporciona, sale del caller y se valida antes del gasto; la cita se
        mide en esa raiz; sin el, el par se valida con el motor del enlace y la
        cita se mide en `MOTOR_ROOT`.
    During: tras `_validated_governance_pair`, hace la comprobacion de familia
        previa al gasto (WOT-2026-200a); DESPUES decide si la ronda pide cita y
        amplia el material enviado cuando corresponde, todo antes de
        `send_to_profile` y de cualquier `_record_round`; lo no verificable avisa `familia no
        verificable` por stderr y la ronda sigue. Despacha por
        `send_to_profile` (el preflight de privacidad corre alli, fail-closed)
        cronometrando con `time.perf_counter()`; luego
        APPENDEA exactamente UNA fila via `_record_round`, midiendo la cita
        de la respuesta normal y copiando
        `challenge_nonce` al receipt para que `check_loop_execution` pruebe que
        esta ronda respondio a ESE challenge. Una respuesta vacia se registra
        como `no-aportacion`, nunca como fila ausente.
    After: retorna el texto del backend tal cual (el consolidador es el chat,
        nivel 0: esta funcion no interpreta ni adjudica); la cita queda registrada
        y avisada sin alterar rc, stdout ni el valor devuelto. Propaga
        `DispatchBlockedError` con `[BLOCKED]` y rc 1 si la familia bloquea,
        sin fila ni llamada; si el preflight bloquea -- en ese caso SI
        deja fila con `failure_mode="privacy_preflight_blocked: ..."` o
        `failure_mode="agent_check_failed: ..."` segun el tipo de error,
        registrando la identidad de la lente vetada (backend_key, loop_id).
        Propaga tambien el `ValueError` de WOT-2026-066t cuando el task_type
        es de gobierno y falta el par o no es valido: FALLA ANTES de gastar
        la llamada y SIN escribir fila.
    """
    # WOT-2026-040g: una ronda de GOBIERNO hereda POR DEFECTO el session_id de
    # la sesion viva del scratch, para que el cruce 2.5.i (manifest x
    # scorecard) sea posible sin que el ejecutor tenga que acordarse de pasar
    # `--session-id` en cada fan-out. Si no hay scratch, queda `None` -- la
    # ronda NO se bloquea, la fila se vuelve NO-ATRIBUIBLE y el cierre la
    # reporta (DoD (d)).
    if session_id is None:
        session_id = resolve_default_session_id(project_root)
    if task_type not in TASK_TYPES:
        raise ValueError(_invalid_task_type_message(task_type))
    # WOT-2026-066t: un task_type de gobierno exige el par nonce+sha VALIDO
    # ANTES de gastar la llamada y SIN escribir fila. Tambien normaliza el
    # sha40 que se registrara (una abreviatura acreditada no puede dejar una
    # fila cuyo join con el ledger falle por formato).
    commit_sha = _validated_governance_pair(
        project_root,
        task_type=task_type,
        commit_sha=commit_sha,
        challenge_nonce=challenge_nonce,
        motor_root=motor_root,
    )
    profile = config["ensemble_profiles"][profile_name]
    # WOT-2026-034a: el gatillo del fallback de sintesis acepta el perfil
    # ACTIVO y cualquier perfil legacy cuyo `replaced_by` apunte a el (Revisor
    # H2: `prompts/orchestrator_autonomous_ticket_batch.md` despacha close via
    # el nombre legacy `challenger_opencode_glm_5_2`, mismo backend/model,
    # `replaced_by` lo confirma en agents.json -- sin esto el fallback queda
    # muerto en la ruta de despacho canonica documentada).
    _is_glm_close_synthesis_profile = (
        profile_name == "challenger_opencode_glm_flash"
        or (profile.get("replaced_by") == "challenger_opencode_glm_flash")
    )
    # WOT-2026-026t: `backend_key` es el RECIBO de quien ejecuto la ronda, y
    # `check_loop_execution` cuenta claves DISTINTAS para acreditar la
    # independencia del bucle. Una clave que no es la del perfil no "elige" nada
    # -- el transporte resuelve backend y modelo desde el PERFIL -- pero deja un
    # receipt que MIENTE sobre que lente audito. Medido 2026-08-04: dos rondas
    # de `challenger_opencode_glm_5_2` quedaron archivadas como BA12 (nan_api /
    # mimo-v2.5) por pasar la clave equivocada; el fallo no dio ningun sintoma.
    #
    # La comparacion es de IDENTIDAD EXACTA, no de backend: los cuatro perfiles
    # `nan_api` comparten backend, asi que un check por backend aceptaria
    # `challenger_nan_qwen3_6 + BA12` y fabricaria independencia entre dos
    # rondas del MISMO modelo. Se valida ANTES de despachar para no gastar una
    # llamada al backend en una ronda cuyo receipt ya nace invalido.
    expected_key = profile.get("backend_key")
    if expected_key and backend_key != expected_key:
        actual = (
            config.get("ensemble_registry", {}).get("backend_keys", {}).get(backend_key)
        ) or {}
        detalle = (
            f" ('{backend_key}' es {actual.get('backend')}/{actual.get('model')})"
            if actual
            else f" ('{backend_key}' no existe en el registro)"
        )
        raise ValueError(
            f"backend_key '{backend_key}' no corresponde al perfil "
            f"'{profile_name}', cuya clave es '{expected_key}'{detalle}. El "
            "receipt de la ronda quedaria atribuido a una lente que no ejecuto, "
            f"y la barrera de independencia cuenta esa columna. Usa "
            f"--backend-key {expected_key}."
        )
    # CO-161 06:3x: la identidad preexistente se valida antes del gate de
    # nivel; asi un argumento de perfil incorrecto no consume ni evalua una
    # peticion. El gate queda inmediatamente antes del primer gasto.
    profile["_level_gate_receipt"] = evaluate_level_gate(
        profile_name,
        config=config,
        phase=phase,
        task_type=task_type,
        project_root=project_root,
        ticket=ticket,
        ronda=ronda,
        peticion_usuario=peticion_usuario,
        peticion_store_path=peticion_store_path,
        peticion_anchor=peticion_anchor,
    )
    profile["_level_gate_prechecked"] = True
    # WOT-2026-200a: familia antes del hash, despacho y registro de la ronda.
    _family_check_before_spend(
        project_root,
        ticket=ticket,
        profile=profile,
        backend_key=backend_key,
        author_model=author_model,
        reviewer_model=reviewer_model,
    )
    # WOT-2026-046h: `send_to_profile` en el canal `api` (`_transport_api`) NO
    # devuelve texto ante un fallo de transporte -- LANZA (`TransportError` por
    # HTTP/SSE, `RuntimeError` por env var ausente, `json.JSONDecodeError` por
    # cuerpo malformado). Antes de este fix esa excepcion escapaba de
    # `run_loop_round` sin pasar por `_record_round`: CERO fila en el
    # scorecard, indistinguible de "nadie lo intento". Medido en vivo
    # 2026-09-26: 4 llamadas con HTTP 402 (cuota agotada) NO dejaron ninguna
    # fila nueva.
    #
    # WOT-2026-048x YA HABIA CERRADO ESTE HUECO -- pero solo en `_cmd_loop_round`
    # (el wrapper CLI, `ensemble_dispatch.py loop-round`), no aqui. Esta
    # funcion (`run_loop_round`) es la que consumen los bucles de gobierno
    # despachados directamente en Python (import + llamada), que es la ruta
    # que uso este ticket. El try/except de abajo REPLICA la misma
    # clasificacion adjudicada por el bucle L1104 -- NO la reinventa: la
    # captura es ANCHA (ninguna excepcion se pierde sin fila) pero la ETIQUETA
    # es PRECISA (`transport_failed` solo para `TransportError`/`OSError`;
    # todo lo demas es `unexpected`, para no mandar a buscar una caida de red
    # donde hay un bug de programacion). `DispatchBlockedError` se EXCLUYE a
    # proposito del except Exception generico (no se clasifica como `unexpected`);
    # el bloque posterior a ese except la registra con una etiqueta por TIPO
    # (`agent_check_failed` para AgentCheckError, `privacy_preflight_blocked`
    # para el resto) ANTES de re-lanzar: asi la lente vetada queda acreditada
    # en el scorecard con su backend_key.
    #
    # Se registra y se RE-LANZA (igual que `_cmd_loop_round`): el caller (los
    # scripts de bucle) sigue viendo la excepcion y no puede confundir un
    # fallo con una respuesta valida; la fila es ADITIVA, no la sustituye.
    pide_cita = _ronda_pide_cita(task_type, commit_sha, challenge_nonce)
    enviado = lens_cites.con_formato_cita(content) if pide_cita else content

    # WOT-2026-044l: el hash se calcula UNA vez sobre el `enviado` que de verdad
    # se envia en la ronda normal; los reintentos conservan el `content` original.
    from bus.payload_redaction import redact_payload_text

    _bundle_sha = bundle_sha256(redact_payload_text(enviado))
    _t0 = time.perf_counter()
    try:
        reply = send_to_profile(
            profile_name,
            [{"role": "user", "content": enviado}],
            config=config,
            sensitivity=sensitivity,
            transport=transport,
            project_root=project_root,
            repo_scope_override=repo_scope_override,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
        )
    except DispatchBlockedError as _block_exc:
        _latency_ms = round((time.perf_counter() - _t0) * 1000)
        _block_label = (
            "agent_check_failed"
            if isinstance(_block_exc, AgentCheckError)
            else "privacy_preflight_blocked"
        )
        _record_round(
            project_root,
            ticket=ticket,
            task_type=task_type,
            rol=rol,
            profile=profile,
            backend_version=_backend_version(config["backends"][profile["backend"]]),
            ronda=ronda,
            reply="",
            input_bytes=len(enviado.encode("utf-8")),
            context_kind=context_kind,
            failure_mode=f"{_block_label}: {_block_exc}"[:300],
            session_id=session_id,
            latency_ms=_latency_ms,
            phase=phase,
            loop_id=loop_id,
            backend_key=backend_key,
            commit_sha=commit_sha,
            challenge_nonce=challenge_nonce,
            bundle_sha256_value=_bundle_sha,
            requested_profile=requested_profile,
            requested_backend_key=requested_backend_key,
        )
        raise
    except Exception as exc:
        latency_ms = round((time.perf_counter() - _t0) * 1000)
        # WOT-2026-152s-2: el timeout INTERNO del backend deja una fila `timeout:`
        # (distinguible de `unexpected:` y de `transport_failed:`), no `unexpected:`.
        # El tipo se escribe `RuntimeError` -la superclase, lo que el scorecard
        # guardaba hasta hoy- para que el literal `RuntimeError: backend CLI sin
        # respuesta tras` que greppea prompts/ensemble_loop.md siga hallando tambien
        # las filas nuevas. "timeout" NO es "transport_failed": la rama de abajo
        # (GLM close / re-lanzar) se comporta exactamente igual que con `unexpected`.
        if isinstance(exc, BackendTimeoutError):
            clase = "timeout"
            exc_type_name = "RuntimeError"
        else:
            clase = (
                "transport_failed"
                if isinstance(exc, (TransportError, OSError))
                else "unexpected"
            )
            exc_type_name = type(exc).__name__
        _record_round(
            project_root,
            ticket=ticket,
            task_type=task_type,
            rol=rol,
            profile=profile,
            backend_version=_backend_version(config["backends"][profile["backend"]]),
            ronda=ronda,
            reply="",
            input_bytes=len(enviado.encode("utf-8")),
            context_kind=context_kind,
            failure_mode=f"{clase}: {exc_type_name}: {exc}"[:300],
            session_id=session_id,
            latency_ms=latency_ms,
            phase=phase,
            loop_id=loop_id,
            backend_key=backend_key,
            commit_sha=commit_sha,
            challenge_nonce=challenge_nonce,
            bundle_sha256_value=_bundle_sha,
            requested_profile=requested_profile,
            requested_backend_key=requested_backend_key,
        )
        if clase != "transport_failed":
            # WOT-2026-034a (Revisor N1): `clase != "transport_failed"` ya
            # IMPLICA `not isinstance(exc, (TransportError, OSError))` (misma
            # ternaria de arriba) -- repetir el isinstance aqui era tautologico.
            if phase == "close" and _is_glm_close_synthesis_profile:
                return _retry_with_nan_leader_fallback(
                    failed_profile_name=profile_name,
                    content=content,
                    config=config,
                    project_root=project_root,
                    ticket=ticket,
                    task_type=task_type,
                    rol=rol,
                    phase=phase,
                    loop_id=loop_id,
                    sensitivity=sensitivity,
                    ronda=ronda,
                    context_kind=context_kind,
                    transport=transport,
                    session_id=session_id,
                    commit_sha=commit_sha,
                    challenge_nonce=challenge_nonce,
                    original_exc=exc,
                    failure_class="unexpected_synthesis_failure",
                    tried_profiles=_tried_profiles | {profile_name},
                    author_model=author_model,
                    reviewer_model=reviewer_model,
                    repo_scope_override=repo_scope_override,
                    motor_root=motor_root,
                )
            raise
        if no_substitute:
            raise
        return _retry_with_similar_fallback(
            profile_name,
            content,
            config=config,
            project_root=project_root,
            ticket=ticket,
            task_type=task_type,
            rol=rol,
            phase=phase,
            loop_id=loop_id,
            sensitivity=sensitivity,
            ronda=ronda,
            context_kind=context_kind,
            transport=transport,
            session_id=session_id,
            commit_sha=commit_sha,
            challenge_nonce=challenge_nonce,
            original_exc=exc,
            failure_class=_classify_transport_failure(exc),
            tried_profiles=_tried_profiles | {profile_name},
            author_model=author_model,
            reviewer_model=reviewer_model,
            repo_scope_override=repo_scope_override,
            motor_root=motor_root,
        )
    latency_ms = round((time.perf_counter() - _t0) * 1000)
    # WOT-2026-086k (Decision 2 de `DEC-086K-001`): el canal `agent` NO lanza
    # ante un fallo de transporte -- devuelve TEXTO con `_TRANSPORT_FAILED_PREFIX`
    # (a diferencia de `_transport_api`, que si lanza y por eso SI pasa por
    # `_retry_with_similar_fallback`). Sin esta rama un fallo de CUOTA del canal
    # agent nunca escribia en `fallback_events.jsonl`, la unica fuente de
    # `backend_quarantine.json`, y la lente no entraba en cuarentena.
    #
    # Se escribe AQUI (y NO en `_cmd_loop_round`, que solo COMPONE esta funcion:
    # duplicar el registro alli producia una SEGUNDA fila para el mismo fallo,
    # medido por WOT-2026-046h) y ANTES de `_record_round`, reutilizando la MISMA
    # clasificacion que el registrador (`_classify_transport_failure`), no una
    # reclasificacion por texto aparte. La condicion `channel == "agent"` es
    # EXPLICITA: un backend `api` cuyo texto empezara por el prefijo no escribe
    # evento. Esto NO sustituye la lente ni cambia el valor de retorno: es
    # VISIBILIDAD (cuarentena), no bloqueo -- `loop-round` sigue llamando al
    # perfil pedido aunque este en cuarentena.
    _fail_text = _strip_leading_shell_noise((reply or "").strip())
    if _fail_text.startswith(_TRANSPORT_FAILED_PREFIX) and (
        profile.get("channel") == "agent"
    ):
        _fail_class = _classify_transport_failure(RuntimeError(_fail_text))
        # WOT-2026-086u: `unknown` se agrega a la lista EXPLICITA (nunca un
        # `else` generico que capture cualquier clase). Una clase fuera de las
        # TRES sigue sin escribir evento.
        if _fail_class in (
            _FAILURE_CLASS_QUOTA,
            _FAILURE_CLASS_NETWORK,
            _FAILURE_CLASS_UNKNOWN,
        ):
            append_fallback_event(
                project_root,
                {
                    "ts": _now_iso(),
                    "ticket": ticket,
                    "loop_id": loop_id,
                    "phase": phase,
                    "failed_profile": profile_name,
                    "failed_backend": profile.get("backend"),
                    "failure_class": _fail_class,
                    "failure_detail": _agent_failure_detail(_fail_text),
                    # El canal `agent` no tiene sustituto automatico hoy: se
                    # conserva la tupla de campos existente con estos en None.
                    "fallback_profile": None,
                    "fallback_backend": None,
                    "fallback_backend_key": None,
                    "challenge_nonce": challenge_nonce,
                },
            )
    cita = None
    if pide_cita:
        cita = _cita_de_la_respuesta(
            reply,
            project_root=project_root,
            commit_sha=commit_sha,
            motor_root=motor_root,
        )
    _record_round(
        project_root,
        ticket=ticket,
        task_type=task_type,
        rol=rol,
        profile=profile,
        backend_version=_backend_version(config["backends"][profile["backend"]]),
        ronda=ronda,
        reply=reply,
        input_bytes=len(enviado.encode("utf-8")),
        context_kind=context_kind,
        session_id=session_id,
        latency_ms=latency_ms,
        phase=phase,
        loop_id=loop_id,
        backend_key=backend_key,
        commit_sha=commit_sha,
        challenge_nonce=challenge_nonce,
        bundle_sha256_value=_bundle_sha,
        requested_profile=requested_profile,
        requested_backend_key=requested_backend_key,
        cita=cita,
    )

    if pide_cita:
        avisar_cita(project_root, cita)

    _reply_stripped = reply.strip()
    # WOT-2026-034a (Revisor H1): el canal `agent` NO lanza ante rc!=0 (cuota
    # agotada, auth, crash del CLI) -- devuelve TEXTO con
    # `_TRANSPORT_FAILED_PREFIX` (ver `_transport_agent`, WOT-2026-048g). Sin
    # esta rama, ese texto se devolvia tal cual como "sintesis", exactamente
    # el modo de fallo ("fin de cuota") que motivo el alta del ticket.
    _reply_is_transport_failed_text = _reply_stripped.startswith(
        _TRANSPORT_FAILED_PREFIX
    )
    if (
        phase == "close"
        and _is_glm_close_synthesis_profile
        and (not _reply_stripped or _reply_is_transport_failed_text)
    ):
        _bad_content_detail = (
            f"transport-failed text: {_reply_stripped[:200]}"
            if _reply_is_transport_failed_text
            else "Empty reply (0 bytes / no-PONG)"
        )
        return _retry_with_nan_leader_fallback(
            failed_profile_name=profile_name,
            content=content,
            config=config,
            project_root=project_root,
            ticket=ticket,
            task_type=task_type,
            rol=rol,
            phase=phase,
            loop_id=loop_id,
            sensitivity=sensitivity,
            ronda=ronda,
            context_kind=context_kind,
            transport=transport,
            session_id=session_id,
            commit_sha=commit_sha,
            challenge_nonce=challenge_nonce,
            original_exc=RuntimeError(_bad_content_detail),
            failure_class="bad_content",
            tried_profiles=_tried_profiles | {profile_name},
            author_model=author_model,
            reviewer_model=reviewer_model,
            repo_scope_override=repo_scope_override,
            motor_root=motor_root,
        )

    return reply


def _ultimate_claude_fallback(
    config: dict, *, excluded: frozenset[str], project_root: Path
) -> str | None:
    """Fallback DEFINITIVO: si la cascada se agota, ejecuta un subagente de Claude.

    Decision del usuario (2026-09-29, sesion de implantacion H3+H1): cuando
    `resolve_similar_fallback` no encuentra NINGUN sustituto
    (`DispatchBlockedError`), en vez de rendir la ronda, se busca un perfil
    del backend `claude` como ultimo recurso -- el caso que origino la
    cuarentena era justamente "todos los candidatos agotados a la vez".

    Before: `excluded` = perfiles ya intentados en la cadena + el fallo
        original (jamas se re-propone Claude si ya fallo en esta cadena).
        `project_root` alimenta el filtro de cuarentena: si Claude mismo
        esta en cuarentena vigente, tampoco se usa (la precedencia 5-bis
        manda, pero la regla dura "la cuarentena nunca bloquea un intento
        EXPLICITO del operador" sigue intacta -- esto es un intento
        AUTOMATICO).
    During: itera `ensemble_profiles` en orden de insercion; selecciona el
        primero con `backend == "claude"`, con `backend_key` presente (el
        receipt debe nombrar a quien ejecuta), no excluido y no
        cuarentenado. **NO aplica veto de smoke**: si llegamos aqui, el
        smoke ya participo en el camino normal y agoto la cascada (con el
        veto, este ultimo recurso seria inalcanzable -- el propio smoke que
        dice "muerto" es quien provoco el DispatchBlockedError). La
        verificacion ES la ronda real: `run_loop_round` registra el exito o
        el fallo del subagente como cualquier otro sustituto.
    After: el `profile_name` elegido, o `None` (Claude ausente, agotado o
        cuarentenado) -- el caller propaga entonces la excepcion original.
        Nunca lanza.
    """
    quarantine = read_quarantine(project_root, config=config)
    for name, prof in (config.get("ensemble_profiles") or {}).items():
        if prof.get("backend") != "claude" or name in excluded:
            continue
        if not prof.get("backend_key"):
            continue
        if quarantine_reason(name, config=config, quarantine=quarantine):
            continue
        return name
    return None


def _retry_with_similar_fallback(
    failed_profile_name: str,
    content: str,
    *,
    config: dict,
    project_root: Path,
    ticket: str,
    task_type: str,
    rol: str,
    phase: str,
    loop_id: str,
    sensitivity: str,
    ronda: int,
    context_kind: str,
    transport,
    session_id: str | None,
    commit_sha: str | None,
    challenge_nonce: str | None,
    original_exc: Exception,
    failure_class: str,
    tried_profiles: frozenset[str],
    author_model: str | None = None,
    reviewer_model: str | None = None,
    repo_scope_override: str | None = None,
    motor_root: str | Path | None = None,
) -> str:
    """Reintenta UNA vez con `resolve_similar_fallback` tras un transport_failed.

    WOT-2026-083b (cableado del fallback automatico; hasta aqui
    `resolve_similar_fallback` existia como funcion suelta, sin ningun
    call-site real -- medido en auditoria de cableado 2026-09-29: una ronda
    de gobierno que perdia una lente por HTTP 402 se quedaba con una lente
    de menos, sin que nada intentara sustituirla).

    Before: `original_exc` es la excepcion que disparo el fallback (para
        propagarla intacta si el fallback tambien falla -- NUNCA se inventa
        un fallo nuevo que oculte la causa raiz). `failure_class` es la
        clasificacion FINA de `_classify_transport_failure` (quota_exhausted/
        model_unavailable/network_timeout/unknown), no el `clase` grueso
        (transport_failed/unexpected) del caller -- es lo que el futuro
        lector de `fallback_events.jsonl` necesita para decidir alcance de
        cuarentena (por-backend vs por-perfil, ver
        `PROPUESTA_cuarentena_backends_con_expiracion.md` seccion 3).
    During: pide un sustituto vivo (`resolve_similar_fallback`, familia ->
        rendimiento, fail-cerrado si no hay ninguno) y, si lo encuentra,
        reintenta la MISMA ronda con el perfil sustituto -- incluida su
        propia clasificacion de fallo si el sustituto TAMBIEN falla (no hay
        segundo nivel de fallback: `max_attempts` de `resolve_similar_fallback`
        ya agoto sus propios candidatos; un fallo aqui es del PERFIL
        SUSTITUTO, se registra igual, y se propaga). Registra el evento en
        `fallback_events.jsonl` (`append_fallback_event`) ANTES de reintentar
        -- el evento de DECISION queda escrito aunque el sustituto tambien
        falle, porque el patron (que fallo, por que) ya ocurrio
        independientemente del resultado del reintento.
    After: devuelve la respuesta del sustituto, con la MISMA regla de
        `backend_key` que el resto de este runner: la clave que se registra
        es la del perfil que REALMENTE respondio (`fallback_profile`), nunca
        la del perfil original que fallo -- mismo invariante que la
        validacion de `expected_key` de mas arriba (2933-2949): un receipt
        debe identificar a quien EJECUTO, no a quien se pidio. Imprime un
        WARN a stderr (no silencioso) declarando el reemplazo, ADEMAS del
        evento persistido (el WARN es para quien mira la consola AHORA; el
        evento es para quien analice el patron DESPUES). Si
        `resolve_similar_fallback` no encuentra ningun candidato
        (`DispatchBlockedError`, fail-cerrado), prueba el FALLBACK
        DEFINITIVO `_ultimate_claude_fallback` (subagente de Claude,
        decision del usuario 2026-09-29: intento REAL directo, sin veto de
        smoke -- el smoke ya agoto la cascada): si hay un perfil `claude`
        disponible, la ronda se ejecuta via el y el evento SI se escribe
        (para ese caso cierra la brecha "sin fila en fallback_events NO
        implica sin fallo" que declaro la Seccion 3 de la cuarentena). Solo
        si el fallback definitivo TAMBIEN no esta disponible se propaga la
        excepcion ORIGINAL (`original_exc`), no la del fallback -- el caller
        debe ver la causa raiz -- y en ESE caso residual NO se escribe
        evento: no hubo sustituto posible (Claude ausente/excluido/
        cuarentenado); el fallo original ya quedo en el scorecard via
        `_record_round`.
    """
    fallback_route = "resolve_similar_fallback (WOT-2026-083b)"
    try:
        fallback_profile = resolve_similar_fallback(
            failed_profile_name,
            config=config,
            project_root=project_root,
            exclude_profiles=tried_profiles,
        )
    except DispatchBlockedError:
        # Cascada agotada: exactamente el caso que origino el diseno de
        # cuarentena (todos los perfiles de un backend caidos a la vez).
        fallback_profile = _ultimate_claude_fallback(
            config,
            excluded=tried_profiles | {failed_profile_name},
            project_root=project_root,
        )
        if fallback_profile is None:
            raise original_exc from None
        fallback_route = "fallback-definitivo-claude (2026-09-29)"

    failed_profile_cfg = config["ensemble_profiles"].get(failed_profile_name, {})
    fallback_profile_cfg = config["ensemble_profiles"][fallback_profile]
    fallback_backend_key = fallback_profile_cfg.get("backend_key")
    requested_backend_key = failed_profile_cfg.get("backend_key")

    append_fallback_event(
        project_root,
        {
            "ts": _now_iso(),
            "ticket": ticket,
            "loop_id": loop_id,
            "phase": phase,
            "failed_profile": failed_profile_name,
            "failed_backend": failed_profile_cfg.get("backend"),
            "failure_class": failure_class,
            "failure_detail": f"{type(original_exc).__name__}: {original_exc}"[:300],
            "fallback_profile": fallback_profile,
            "fallback_backend": fallback_profile_cfg.get("backend"),
            "fallback_backend_key": fallback_backend_key,
            "challenge_nonce": challenge_nonce,
        },
    )
    print(
        f"[fallback] '{failed_profile_name}' fallo ({failure_class}); "
        f"sustituido por '{fallback_profile}' (backend_key={fallback_backend_key}) "
        f"via {fallback_route}. Evento registrado en "
        f"{FALLBACK_EVENTS_REL}.",
        file=sys.stderr,
    )
    return run_loop_round(
        fallback_profile,
        content,
        config=config,
        project_root=project_root,
        ticket=ticket,
        task_type=task_type,
        rol=rol,
        phase=phase,
        loop_id=loop_id,
        backend_key=fallback_backend_key,
        sensitivity=sensitivity,
        ronda=ronda,
        context_kind=context_kind,
        transport=transport,
        session_id=session_id,
        commit_sha=commit_sha,
        challenge_nonce=challenge_nonce,
        motor_root=motor_root,
        author_model=author_model,
        reviewer_model=reviewer_model,
        repo_scope_override=repo_scope_override,
        requested_profile=failed_profile_name,
        requested_backend_key=requested_backend_key,
        _tried_profiles=tried_profiles,
    )


def run_pipeline(  # noqa: C901
    pipeline_name: str,
    *,
    config: dict,
    project_root: Path,
    ticket: str,
    task_type: str,
    payload: str,
    sensitivity: str,
    context_kind: str = "diff",
    transport=None,
    max_rounds: int | None = None,
    session_id: str | None = None,
    batch_total_budget_s: float | None = None,
) -> list[dict]:
    """Ejecuta un bucle proposer/challenger. ROUND 0 = premise_check SIEMPRE.

    Before: `task_type` debe pertenecer a `TASK_TYPES` (enum cerrado); es la
        UNICA puerta de validacion (D2b: gobierna el 100% de la provenance,
        `append_scorecard` no revalida).
    During: B2 (default): las respuestas de los backends se capturan como
        PROPUESTAS (retorno + scorecard); este dispatcher no aplica nada al
        arbol. Cada envio a `send_to_profile` se cronometra con
        `time.perf_counter()` (monotonico) y el delta en ms entero se
        persiste como `latency_ms` de la fila. `session_id` (opcional) se
        propaga tal cual a cada fila de ronda.
    After: retorna el transcript en memoria; `ValueError` si `task_type` es
        invalido (WOT-2026-025y, D2), listando `sorted(TASK_TYPES)`.
    """
    if task_type not in TASK_TYPES:
        raise ValueError(_invalid_task_type_message(task_type))
    pipe = config["ensemble_pipelines"][pipeline_name]
    rounds_cap = int(pipe.get("max_rounds", 2))
    total_rounds = min(max_rounds or rounds_cap, rounds_cap)
    participants = (
        ("proposer", pipe["proposer"]),
        ("challenger", pipe["challenger"]),
    )
    author_family = None
    try:
        from scripts.check_loop_execution import model_family
        from scripts.flight.integrate_ticket import parse_ficha_models

        ficha = project_root / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
        ficha_text = ficha.read_text(encoding="utf-8")
        declarations = parse_ficha_models(ficha_text)
        author_backend, author_model = declarations["autor"]
        author_family = model_family(author_backend, author_model, MODEL_FAMILY_MAP)
    except (
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
        KeyError,
        ValueError,
    ) as exc:
        print(
            f"[ensemble] WARN: familia del autor no resoluble: {exc}", file=sys.stderr
        )
    if any(
        "lens_class" in config.get("ensemble_profiles", {}).get(name, {})
        for _role, name in participants
    ):
        check_loop_lenses(
            [name for _role, name in participants],
            config=config,
            author_family=author_family,
        )
    else:
        print(
            "[ensemble] WARN: perfiles legacy sin lens_class; se omite la barrera de composicion",
            file=sys.stderr,
        )
    versions = {
        rol: _backend_version(
            config["backends"][config["ensemble_profiles"][prof]["backend"]]
        )
        for rol, prof in participants
    }
    input_bytes = len(payload.encode("utf-8"))
    transcript: list[dict] = []

    # CANARY de recibos (WOT-2026-042k): observa el bundle REAL antes de que
    # llegue a las lentes -- el momento exacto en que un probe sin recibo
    # propaga una premisa falsa a las 9 lentes (HUECO-1). NO bloquea: ver el
    # contrato canary completo en `receipt_canary`.
    from bus.payload_redaction import redact_payload_text

    receipt_canary(
        redact_payload_text(payload),
        root=project_root,
        ticket=ticket,
        session_id=session_id,
    )

    # WOT-2026-039c: filtro de salida de lente. Clave AUSENTE = OFF = conducta
    # heredada (aditividad real: los pipelines que no la declaran no cambian).
    # Solo aplica al CHALLENGER y solo en rondas >=1: la ronda 0 es el
    # premise_check, invariante del dispatcher, cuya respuesta legitima no
    # trae bloque cite y quedaria siempre descartada.
    lens_filter_on = bool(pipe.get("lens_output_filter", False))
    filter_lens_output = _load_lens_filter() if lens_filter_on else None

    rubric = pipe.get("rubric", "")
    steps: list[tuple[dict, Callable[[], dict]]] = []

    def make_step(
        rol: str,
        prof_name: str,
        ronda: int,
        content_factory: Callable[[], str],
    ) -> tuple[dict, Callable[[], dict]]:
        """Construye una invocacion diferida y su marcador de pendiente."""

        metadata = {"ronda": ronda, "rol": rol}

        def execute() -> dict:
            profile = config["ensemble_profiles"][prof_name]
            content = content_factory()
            _t0 = time.perf_counter()
            reply = send_to_profile(
                prof_name,
                [{"role": "user", "content": content}],
                config=config,
                sensitivity=sensitivity,
                transport=transport,
                project_root=project_root,
            )
            latency_ms = round((time.perf_counter() - _t0) * 1000)
            discarded_reason = None
            if (
                filter_lens_output is not None
                and rol == "challenger"
                and ronda >= 1
                and reply
            ):
                accepted, reason, problems = filter_lens_output(
                    reply, project_root, cite_only=True, extra_roots=[MOTOR_ROOT]
                )
                if not accepted:
                    discarded_reason = reason
                    if problems:
                        discarded_reason = f"{reason}: {problems[0]}"
            _record_round(
                project_root,
                ticket=ticket,
                task_type=task_type,
                rol=rol,
                profile=profile,
                backend_version=versions[rol],
                ronda=ronda,
                reply=reply,
                input_bytes=input_bytes,
                context_kind=context_kind,
                session_id=session_id,
                latency_ms=latency_ms,
                failure_mode=discarded_reason,
                outcome_override="no-aportacion" if discarded_reason else None,
                bundle_sha256_value=bundle_sha256(redact_payload_text(content)),
            )
            entry = {"ronda": ronda, "rol": rol, "reply": reply}
            if discarded_reason:
                entry["discarded_reason"] = discarded_reason
            transcript.append(entry)
            return entry

        return metadata, execute

    # ROUND 0: premise_check -- INVARIANTE del dispatcher, no configurable.
    for rol, prof_name in participants:
        steps.append(
            make_step(
                rol,
                prof_name,
                0,
                lambda: f"{PREMISE_CHECK_PREAMBLE}\n\n{payload}",
            )
        )

    for ronda in range(1, total_rounds + 1):
        for rol, prof_name in participants:
            if rol == "proposer":
                instruction = (
                    f"Ronda {ronda} (proposer). Rubrica canonica: {rubric}. "
                    "PROPON tu analisis/patch como texto (B2: el orquestador "
                    "aplica tras diff-review; tu NO escribes ficheros)."
                )
            else:
                instruction = (
                    f"Ronda {ronda} (challenger). Rubrica canonica: {rubric}. "
                    "REFUTA la propuesta anterior con evidencia concreta; si "
                    "no hay objecion CONFIRMADA con evidencia, dilo."
                )

            def content_factory(instruction=instruction):
                prior = "\n\n".join(
                    f"[{t['rol']} r{t['ronda']}]\n{t['reply']}"
                    for t in transcript
                    if t["reply"] and not t.get("discarded_reason")
                )
                return (
                    f"{instruction}\n\n=== MATERIAL ===\n{payload}"
                    f"\n\n=== RONDAS PREVIAS ===\n{prior}"
                )

            steps.append(make_step(rol, prof_name, ronda, content_factory))
    _completed, pending, _exhausted = run_lens_sequence(
        steps,
        batch_total_budget_s=batch_total_budget_s,
        clock=time.monotonic,
    )
    transcript.extend(pending)
    return transcript


def adjudicate(
    project_root: Path,
    *,
    ticket: str,
    ronda: int,
    rol: str,
    outcome: str,
    evidence: str,
    adjudicator_backend: str | None = None,
    adjudicator_model: str | None = None,
    finding_confirmed_by: str | None = None,
    session_id: str | None = None,
    supersede: bool = False,
) -> Path:
    """Adjudicacion del TERCER rol (o veto humano via --supersede).

    Before: existe una fila `event=ronda` previa para (ticket, ronda, rol);
        `evidence` y `adjudicator_backend` son OBLIGATORIOS (idiom de
        evidence, WOT-2026-025y D4): una adjudicacion sin evidencia es
        relato y una sin adjudicador es anonima.
    During: La evidencia (comando + salida / artefacto) es OBLIGATORIA. El
        evento se APPENDEA (nunca muta filas previas) y regenera la
        proyeccion. `adjudicator_backend`/`adjudicator_model` registran QUIEN
        adjudico en columnas NUEVAS, sin tocar `backend`/`task_type`
        (siguen copiados del SOURCE: HALLAZGO 1, mover la identidad ahi
        corrompe el bucket/cell_key de `regenerate_leaders`).
        `session_id` se toma del FLAG de esta llamada, NUNCA de
        `source.get('session_id')` (es la sesion en que se ADJUDICA, no la
        de la ronda original).
    After: retorna la ruta de `backend_leaders.json` regenerado; lanza
        `ValueError` si `outcome`, `evidence` o `adjudicator_backend` son
        invalidos/ausentes, o si no existe la fila de ronda fuente.
    """
    if outcome not in ADJUDICATED_OUTCOMES:
        raise ValueError(
            f"outcome '{outcome}' invalido; usa uno de {sorted(ADJUDICATED_OUTCOMES)}"
        )
    if not evidence or not evidence.strip():
        raise ValueError(
            "adjudication_evidence es OBLIGATORIA (comando + salida o "
            "artefacto verificable); una adjudicacion sin evidencia es relato"
        )
    if not adjudicator_backend or not adjudicator_backend.strip():
        raise ValueError(
            "adjudicator_backend es OBLIGATORIO (WOT-2026-025y D4): la fila "
            "REGISTRA la identidad de quien adjudico (veto humano usa "
            "--adjudicator-backend human); una adjudicacion sin adjudicador "
            "es anonima"
        )
    rows, _sha = _read_scorecard(project_root)
    source = next(
        (
            r
            for r in reversed(rows)
            if r.get("event") == "ronda"
            and r.get("ticket") == ticket
            and r.get("ronda") == ronda
            and r.get("rol") == rol
        ),
        None,
    )
    if source is None:
        raise ValueError(
            f"no existe fila de ronda para (ticket={ticket}, ronda={ronda}, "
            f"rol={rol}): no se adjudica lo que no se registro"
        )
    append_scorecard(
        project_root,
        {
            "ts": _now_iso(),
            "event": "supersede" if supersede else "adjudicacion",
            "ticket": ticket,
            "rol": rol,
            "task_type": source.get("task_type"),
            "backend": source.get("backend"),
            "model": source.get("model"),
            "backend_version": source.get("backend_version"),
            "ronda": ronda,
            "outcome": outcome,
            "finding_confirmed_by": finding_confirmed_by,
            "adjudication_evidence": evidence,
            "input_bytes": source.get("input_bytes"),
            "context_kind": source.get("context_kind"),
            "session_id": session_id,
            "adjudicator_backend": adjudicator_backend,
            "adjudicator_model": adjudicator_model,
            # WOT-2026-055o: CLAVE HACIA ADELANTE. Copiados de `source` con el
            # MISMO patron de las 6 lineas de arriba, para que
            # `phase_value_report` una adjudicacion con su ronda de forma
            # DETERMINISTA en vez de por heuristica de etiqueta libre (medido
            # 2026-09-23: el join aproximado daba 144/257 sin match unico).
            # Aditivo puro: ningun campo existente cambia de nombre ni
            # semantica; las adjudicaciones ANTERIORES a este commit quedan
            # honestamente NO-UNIBLES (sin estas claves), no emparejadas a ojo.
            "phase": source.get("phase"),
            "loop_id": source.get("loop_id"),
            "backend_key": source.get("backend_key"),
            "lens_scope": source.get("lens_scope"),
            "challenge_nonce": source.get("challenge_nonce"),
        },
    )
    return regenerate_leaders(project_root)


def _resolve_smoke_names(args, config, profiles: dict) -> tuple[list[str], int] | None:
    """Universo del smoke: `(names, denominador)`, o `None` si el perfil no existe."""
    explicit_profile = getattr(args, "profile", None)
    if explicit_profile:
        if explicit_profile not in profiles:
            print(
                f"[smoke] ERROR: perfil '{explicit_profile}' no existe en "
                "ensemble_profiles",
                file=sys.stderr,
            )
            return None
        return [explicit_profile], 1
    names = sorted(selectable_profiles(config))
    return names, len(names)


def _filter_agent_channel(
    names: list[str],
    profiles: dict,
    explicit_profile: str | None,
    include_agents: bool,
) -> tuple[list[str], list[dict]]:
    """Canal `agent` (Forbidden Surface, DEC-086H-001): excluido por defecto.

    Coste medido: un PONG a codex costo 11.278 tokens. Solo se incluye con
    `--include-agents` o pidiendo ESE perfil con `--profile` (WARN de coste).
    """
    agent_explicit = (
        explicit_profile is not None
        and profiles.get(explicit_profile, {}).get("channel") == "agent"
    )
    kept: list[str] = []
    saltados: list[dict] = []
    for name in names:
        channel = profiles.get(name, {}).get("channel")
        if channel == "agent" and not (include_agents or agent_explicit):
            print(
                f"[smoke] SKIP '{name}': canal 'agent' excluido por defecto "
                "(coste alto medido: un PONG a codex costo 11.278 tokens); "
                f"usa --include-agents o --profile {name} para incluirlo",
                file=sys.stderr,
            )
            saltados.append({"profile": name, "reason": "canal_agent"})
            continue
        if channel == "agent":
            print(
                f"[smoke] WARN '{name}': canal 'agent' incluido explicitamente "
                "-- COSTE ALTO (medido: 11.278 tokens por PONG a codex)",
                file=sys.stderr,
            )
        kept.append(name)
    return kept, saltados


def _group_by_backend(names: list[str], profiles: dict) -> dict[str, list[str]]:
    """Agrupa perfiles por PROVEEDOR real (`backend`), preservando el orden."""
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(profiles.get(name, {}).get("backend"), []).append(name)
    return groups


def _fetch_models_by_backend(
    groups: dict[str, list[str]], *, config: dict, timeout: int, models_fetcher
) -> dict[str, set[str] | None]:
    """UNA llamada `/v1/models` por PROVEEDOR, en paralelo entre proveedores.

    Un fallo de descubrimiento NO aborta: se registra `None` (= no verificable,
    el caller degrada a completion minima SOLO para ese proveedor) con WARN.
    """
    models_by_backend: dict[str, set[str] | None] = {}
    workers = max(1, len(groups))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                models_fetcher, group_names, config=config, timeout=timeout
            ): backend
            for backend, group_names in groups.items()
        }
        for fut in as_completed(futures):
            backend = futures[fut]
            try:
                models_by_backend[backend] = fut.result()
            except Exception as exc:  # degradar, no abortar el smoke
                print(
                    f"[smoke] WARN: /v1/models no verificable para '{backend}': "
                    f"{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                models_by_backend[backend] = None
    return models_by_backend


def _probe_one_profile(
    name: str,
    *,
    profiles: dict,
    config: dict,
    models_by_backend: dict[str, set[str] | None],
    semaphores: dict[str, threading.Semaphore],
    max_tokens: int,
    timeout: int,
    transport,
    project_root: Path | None,
    peticion_usuario: str | None,
    peticion_store_path: Path | None,
    peticion_anchor: str | None,
    content: str | None = None,
) -> dict:
    """Prueba UN perfil: `/v1/models` ausente -> skip; si no, smoke con tope.

    Before: `name` pertenece a `profiles` y su proveedor tiene semáforo.
    During: aplica los techos efectivos y propaga el bundle opcional al smoke.
    After: devuelve el resultado del perfil o su skip por modelo ausente.
    """
    profile = profiles[name]
    backend = profile.get("backend")
    model = profile.get("model")
    models = models_by_backend.get(backend)
    if models is not None and model not in models:
        # Modelo retirado/ausente: NO se gasta completion.
        return {
            "profile": name,
            "alive": False,
            "detail": (
                f"modelo '{model}' ausente de /v1/models del proveedor '{backend}'"
            ),
            "failure_class": _FAILURE_CLASS_MODEL_UNAVAILABLE,
            "class": _FAILURE_CLASS_MODEL_UNAVAILABLE,
            "skipped_reason": "modelo_ausente_en_models",
        }
    with semaphores[backend]:
        backend_cfg = config.get("backends", {}).get(backend, {})
        # COPIA (nunca mutacion del dict compartido de `backends`):
        # `timeout_s` forzado = techo EFECTIVO de la ruta smoke; `max_tokens`
        # al body; `_allow_reasoning_content` activa `ok_razonador`.
        # `send_to_profile` ve esta copia via el `config` copiado que
        # `smoke_profile` construye.
        override = {
            **backend_cfg,
            "timeout_s": timeout,
            "max_tokens": max_tokens,
            "_allow_reasoning_content": True,
        }
        return smoke_profile(
            name,
            config=config,
            transport=transport,
            project_root=project_root,
            backend_cfg_override=override,
            probe=True,
            timeout=timeout,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
            content=content,
        )


def _probe_all_profiles(
    names: list[str],
    groups: dict[str, list[str]],
    *,
    config: dict,
    models_by_backend: dict[str, set[str] | None],
    max_concurrent: int,
    max_tokens: int,
    timeout: int,
    transport,
    project_root: Path | None,
    peticion_usuario: str | None = None,
    peticion_store_path: Path | None = None,
    peticion_anchor: str | None = None,
    content: str | None = None,
) -> dict[str, dict]:
    """Smoke en paralelo con un `ThreadPoolExecutor` compartido + semaforo POR
    PROVEEDOR.

    Before: `names`, grupos y límites ya están resueltos por `_cmd_smoke`.
    During: ejecuta cada perfil con su semáforo y propaga la carga opcional.
    After: devuelve resultados indexados por nombre; un fallo aislado no aborta.

    Workers = tope x n_proveedores (deriva del runtime, sin total fijo): los
    grupos de proveedores corren a la vez y cada uno queda acotado a
    `max_concurrent` por su semaforo. Un perfil que revienta NO aborta el resto.
    """
    profiles = config["ensemble_profiles"]
    workers = max(1, max_concurrent * max(1, len(groups)))
    semaphores = {backend: threading.Semaphore(max_concurrent) for backend in groups}
    results_by_name: dict[str, dict] = {}

    def probe_one(name: str) -> tuple[str, dict]:
        return name, _probe_one_profile(
            name,
            profiles=profiles,
            config=config,
            models_by_backend=models_by_backend,
            semaphores=semaphores,
            max_tokens=max_tokens,
            timeout=timeout,
            transport=transport,
            project_root=project_root,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
            content=content,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(probe_one, name): name for name in names}
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                name, result = fut.result()
            except LevelGateError:
                raise
            except Exception as exc:  # un perfil no aborta el smoke
                result = {
                    "profile": name,
                    "alive": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "failure_class": _FAILURE_CLASS_UNKNOWN,
                    "class": _FAILURE_CLASS_UNKNOWN,
                }
            results_by_name[name] = result
    return results_by_name


def _emit_smoke_report(
    names: list[str],
    results_by_name: dict[str, dict],
    *,
    denominador: int,
    saltados: list[dict],
    skipped: list[dict],
) -> int:
    """Agrega en el orden ORIGINAL de `names` (JSON deterministico) y reporta.

    Consistencia: `inspeccionados + len(saltados) == denominador`. Exit 1 si
    `inspeccionados == 0` (universo vacio jamas verde); 0 si algun vivo.
    """
    ordered = [results_by_name[name] for name in names if name in results_by_name]
    saltados = list(saltados)
    saltados.extend(
        {"profile": result["profile"], "reason": result["skipped_reason"]}
        for result in ordered
        if result.get("skipped_reason")
    )
    inspeccionados = sum(1 for result in ordered if not result.get("skipped_reason"))
    vivos = sum(1 for result in ordered if result.get("alive"))
    print(
        json.dumps(
            {
                "smoke": ordered,
                "denominador": denominador,
                "inspeccionados": inspeccionados,
                "vivos": vivos,
                "saltados": saltados,
                "skipped_quarantine": skipped,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(
        f"[smoke] {vivos}/{inspeccionados} backends vivos ({denominador} en el "
        f"denominador, {len(saltados)} saltados; veredicto por CONTENIDO, no "
        "por exit code)",
        file=sys.stderr,
    )
    if inspeccionados == 0:
        print(
            "[smoke] 0 por inspeccionar: todos los perfiles del denominador se "
            "saltaron (cuarentena/canal_agent/modelo_ausente_en_models); usa "
            "--ignore-quarantine/--include-agents para forzar",
            file=sys.stderr,
        )
        return 1
    return 0 if vivos else 1


def _plan_ledger_state(
    *, peticion_usuario: str | None, ronda: int, flight_dir: Path | None
) -> str:
    """Consulta el estado del ledger para explicar un plan sin mutarlo.

    Before: ``flight_dir`` apunta al vuelo y la petición ya tiene formato UUID.
    During: solo lee el ledger mediante ``is_consumed``.
    After: devuelve ``consumed``, ``free``, ``unreadable`` o ``no-context``.
    """
    if not peticion_usuario or flight_dir is None:
        return "no-context"
    try:
        ledger = ChainAuthorityLedger(flight_dir / "autorizacion_cadena.ledger.jsonl")
        return "consumed" if ledger.is_consumed(peticion_usuario, ronda) else "free"
    except (OSError, UnicodeError, ValueError, TypeError, InfraError):
        return "unreadable"


_PLAN_AUTH_MISSING = (
    "faltante (usa --peticion-usuario UUID --peticion-store-path P "
    "--peticion-anchor A con FLIGHT_DIR; sin vuelo basta --peticion-usuario "
    "con el registro <destino>/.agent/runtime/authorizations/)"
)


def _plan_family(profile: dict, backend_key: dict) -> str:
    return str(
        backend_key.get("family")
        or MODEL_FAMILY_MAP.get((profile.get("backend"), profile.get("model")))
        or "sin_familia"
    )


def _plan_free_candidates(  # noqa: C901
    config: dict, *, n: int, project_root: Path, ignore_quarantine: bool
) -> tuple[list[str], str | None]:
    """Selecciona perfiles gratuitos declarados, sin inventar modelos."""
    declared = (
        config.get("ensemble_registry", {})
        .get("presupuesto_nan", {})
        .get("modelos_gratuitos_declarados", [])
    )
    selectable = selectable_profiles(config)
    registry_keys = config.get("ensemble_registry", {}).get("backend_keys", {})
    quarantine = read_quarantine(project_root, config=config)
    eligible: list[tuple[str, str]] = []
    for model in declared:
        bare = str(model).removeprefix("nan/")
        for name, profile in selectable.items():
            if str(profile.get("model", "")).removeprefix("nan/") != bare:
                continue
            key = registry_keys.get(profile.get("backend_key"), {})
            if key.get("status") != "active":
                continue
            if not ignore_quarantine and quarantine_reason(
                name, config=config, quarantine=quarantine
            ):
                continue
            eligible.append((name, _plan_family(profile, key)))
    unique: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for item in eligible:
        if item[0] not in seen_names and item[1] not in {
            family for _, family in unique
        }:
            unique.append(item)
            seen_names.add(item[0])
            if len(unique) >= n:
                break
    if len(unique) < n:
        for item in eligible:
            if item[0] not in seen_names:
                unique.append(item)
                seen_names.add(item[0])
                if len(unique) >= n:
                    break
    result = [name for name, _ in unique[:n]]
    reason = (
        None
        if len(result) >= n
        else f"insuficiencia: pedidas {n}, elegibles {len(result)}"
    )
    return result, reason


def build_plan_rows(
    *,
    config: dict,
    profiles: list[str],
    gratuitas: int | None,
    project_root: Path,
    phase: object,
    task_type: str | None,
    ticket: str | None,
    ronda: int,
    peticion_usuario: str | None,
    peticion_store_path: Path | None,
    peticion_anchor: str | None,
    ignore_quarantine: bool,
) -> list[dict]:
    """Construye un informe de elegibilidad sin transporte, consumo ni escritura."""
    selected = list(profiles)
    if gratuitas is not None:
        free, _ = _plan_free_candidates(
            config,
            n=gratuitas,
            project_root=project_root,
            ignore_quarantine=ignore_quarantine,
        )
        selected.extend(name for name in free if name not in selected)
    registry = config.get("ensemble_registry", {})
    keys = registry.get("backend_keys", {})
    quarantine = read_quarantine(project_root, config=config)
    raw_flight_dir = os.environ.get("FLIGHT_DIR", "").strip()
    flight_dir = Path(raw_flight_dir) if raw_flight_dir else None
    rows: list[dict] = []
    for name in selected:
        profile = config.get("ensemble_profiles", {}).get(name, {})
        backend = profile.get("backend")
        backend_cfg = config.get("backends", {}).get(backend, {})
        key = keys.get(profile.get("backend_key"), {})
        quarantine_text = quarantine_reason(name, config=config, quarantine=quarantine)
        _, scope = resolve_lens_repo_root(profile, backend_cfg, project_root)
        row = {
            "perfil": name,
            "modelo": profile.get("model"),
            "transporte": profile.get("channel"),
            "cuenta": key.get("presupuesto"),
            "nivel_clave": None,
            "nivel_max_uso": None,
            "techo": None,
            "acceso": key.get("acceso"),
            "familia": _plan_family(profile, key),
            "estado": key.get("status"),
            "cuarentena": quarantine_text,
            "capacidad_lectura": scope != "sin-fs",
            "veredicto": "",
            "autorizacion": "no requerida",
        }
        try:
            receipt = evaluate_level_gate(
                name,
                config=config,
                phase=phase,
                task_type=task_type,
                project_root=project_root,
                ticket=ticket,
                ronda=ronda,
                peticion_usuario=peticion_usuario,
                peticion_store_path=peticion_store_path,
                peticion_anchor=peticion_anchor,
                consume_authorization=False,
            )
            row.update(
                {
                    field: receipt.get(field)
                    for field in ("nivel_clave", "nivel_max_uso", "techo")
                }
            )
            needs_auth = _LEVEL_ORDER.get(
                receipt.get("nivel_clave"), 3
            ) > _LEVEL_ORDER.get(receipt.get("nivel_max_uso"), 3)
            row["autorizacion"] = (
                "valida-no-consumida"
                if peticion_usuario and needs_auth
                else "no requerida"
            )
            row["veredicto"] = (
                f"cuarentena: {quarantine_text}"
                if quarantine_text and not ignore_quarantine
                else "listo"
            )
        except LevelGateError as exc:
            context = getattr(exc, "context", {})
            row.update(
                {
                    field: context.get(field)
                    for field in ("nivel_clave", "nivel_max_uso", "techo")
                }
            )
            if peticion_usuario and exc.reason == "nivel-no-autorizado":
                state = _plan_ledger_state(
                    peticion_usuario=peticion_usuario,
                    ronda=ronda,
                    flight_dir=flight_dir,
                )
                detail = {
                    "consumed": "autorizacion-ya-consumida",
                    "unreadable": "ledger-ilegible",
                }.get(state, exc.detail)
                row["autorizacion"] = (
                    "valida-no-consumida" if state == "free" else _PLAN_AUTH_MISSING
                )
                row["veredicto"] = f"{exc.reason}: {detail}"
            else:
                row["autorizacion"] = (
                    _PLAN_AUTH_MISSING
                    if exc.reason == "nivel-no-autorizado"
                    else "no requerida"
                )
                row["veredicto"] = f"{exc.reason}: {exc.detail}"
        rows.append(row)
    return rows


def _cmd_plan(args, config) -> int:
    """Emite el informe seco de elegibilidad por lente."""
    profiles = list(args.profile or [])
    known = config.get("ensemble_profiles", {})
    unknown = [name for name in profiles if name not in known]
    if unknown:
        raise ValueError(f"perfil desconocido: {unknown[0]}")
    if not profiles and args.gratuitas is None:
        raise ValueError("indica --profile o --gratuitas")
    project_root = Path(args.project_root).resolve()
    free, shortage = (
        _plan_free_candidates(
            config,
            n=args.gratuitas,
            project_root=project_root,
            ignore_quarantine=args.ignore_quarantine,
        )
        if args.gratuitas is not None
        else ([], None)
    )
    rows = build_plan_rows(
        config=config,
        profiles=profiles + [p for p in free if p not in profiles],
        gratuitas=None,
        project_root=project_root,
        phase=args.phase,
        task_type=args.task_type,
        ticket=args.ticket,
        ronda=args.ronda,
        peticion_usuario=args.peticion_usuario,
        peticion_store_path=args.peticion_store_path,
        peticion_anchor=args.peticion_anchor,
        ignore_quarantine=args.ignore_quarantine,
    )
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(" ".join(f"{key}={value}" for key, value in row.items()))
    if shortage:
        print(f"# {shortage}", file=sys.stderr)
    return 0


def _cmd_smoke(args, config, *, models_fetcher=None, transport=None) -> int:
    """Smoke rapido (WOT-2026-086h): paralelo por proveedor, con /v1/models.

    Before: `args` trae `profile`, `project_root`, `ignore_quarantine`,
        `timeout`, `max_tokens` (ambos `None` si el operador no los pasa; 0
        cuenta como no especificado), `content_file` (WOT-2026-088d: `None`
        o ruta del bundle), `include_agents`, `max_concurrent_per_provider`
        (4). `models_fetcher`/`transport` son hooks OPT-IN de test (default:
        `_fetch_models_for_group` y el transporte real de `send_to_profile`).
    During: (0) WOT-2026-088d: con `content_file` lee el bundle (utf-8); un
        fichero ausente o ilegible termina con rc 2 y mensaje por stderr SIN
        llamar al transporte. Los techos sin flags son 15 s / 64 tokens (ping)
        o 120 s / `_API_MAX_TOKENS` (carga real); `--timeout`/`--max-tokens`
        explicitos mandan. (1) resuelve el universo y separa canal `agent`
        (excluido por
        defecto) y cuarentena; (2) UNA llamada `/v1/models` por PROVEEDOR;
        (3) smoke en paralelo con un `ThreadPoolExecutor` compartido de
        `max_concurrent * n_proveedores` workers y un semaforo POR PROVEEDOR
        que impone el tope de 4 (los grupos de proveedores corren a la vez;
        el tope NO es un total global); (4) un modelo ausente de `/v1/models`
        se marca `model_unavailable` SIN gastar completion; (5) agrega en el
        orden original de `names` (JSON deterministico). La opcion A de
        WOT-2026-221c deja el consumo de peticiones exclusivamente en
        `send_to_profile`: los skips por cuarentena o modelo ausente no
        consumen, y un `LevelGateError` se propaga desde el executor para
        conservar el rc 2 del CLI cuando el perfil realmente se intenta.
    After: imprime el JSON con `denominador`/`inspeccionados`/`vivos`/
        `saltados` (consistente: `inspeccionados + len(saltados) ==
        denominador`) y retorna 0 si hay algun vivo, 1 si `inspeccionados==0`
        o ninguno vivo; 2 si el `content_file` no se puede leer o el
        `--profile` pedido no existe. Con `content_file` cada resultado lleva `evidence`. Un
        perfil que falla NO aborta el resto.
    """
    if models_fetcher is None:
        models_fetcher = _fetch_models_for_group
    content_file = getattr(args, "content_file", None)
    content = None
    if content_file is not None:
        content_path = Path(content_file)
        try:
            content = content_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(
                f"[smoke] ERROR: no se pudo leer --content-file '{content_path}': "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return 2
    timeout = int(
        getattr(args, "timeout", None) or (120 if content is not None else 15)
    )
    max_tokens = int(
        getattr(args, "max_tokens", None)
        or (_API_MAX_TOKENS if content is not None else 64)
    )
    include_agents = bool(getattr(args, "include_agents", False))
    max_concurrent = int(getattr(args, "max_concurrent_per_provider", 4) or 4)
    profiles = config.get("ensemble_profiles") or {}

    resolved = _resolve_smoke_names(args, config, profiles)
    if resolved is None:
        return 2
    names, denominador = resolved

    # WOT-2026-055o: el trafico exploratorio solo es registrable si hay un
    # destino-rol resoluble. Sin el, el smoke sigue funcionando pero NO deja
    # fila -- y eso se DECLARA, no se calla (mismo principio que el fallback
    # nombrado de `resolve_lens_repo_root`).
    project_root = _exploration_root(getattr(args, "project_root", None))
    if project_root is None:
        print(
            "[smoke] WARN: sin destino resoluble (--project-root / "
            "AGENT_PROJECT_ROOT): el trafico exploratorio NO se registrara "
            "en el scorecard",
            file=sys.stderr,
        )
    peticion_usuario = getattr(args, "peticion_usuario", None)
    peticion_store_path = getattr(args, "peticion_store_path", None)
    peticion_anchor = getattr(args, "peticion_anchor", None)
    saltados: list[dict] = []

    # Cuarentena (diseno Seccion 5.2): aviso ANTES de la llamada real, para
    # que un agente frio no gaste el 402 que ya conocemos. Contrato comun
    # en `_split_quarantined`: skip por defecto (WARN + JSON), y la regla
    # dura "la cuarentena jamas bloquea un intento EXPLICITO del operador"
    # se cumple via `--ignore-quarantine` (warn + ejecucion).
    names, skipped = _split_quarantined(
        names,
        config=config,
        project_root=project_root,
        force=bool(getattr(args, "ignore_quarantine", False)),
        tag="smoke",
    )
    saltados.extend({"profile": s["profile"], "reason": "cuarentena"} for s in skipped)

    names, agent_skips = _filter_agent_channel(
        names, profiles, getattr(args, "profile", None), include_agents
    )
    saltados.extend(agent_skips)

    groups = _group_by_backend(names, profiles)
    results_by_name: dict[str, dict] = {}
    if names:
        models_by_backend = _fetch_models_by_backend(
            groups, config=config, timeout=timeout, models_fetcher=models_fetcher
        )
        results_by_name = _probe_all_profiles(
            names,
            groups,
            config=config,
            models_by_backend=models_by_backend,
            max_concurrent=max_concurrent,
            max_tokens=max_tokens,
            timeout=timeout,
            transport=transport,
            project_root=project_root,
            peticion_usuario=peticion_usuario,
            peticion_store_path=peticion_store_path,
            peticion_anchor=peticion_anchor,
            content=content,
        )

    return _emit_smoke_report(
        names,
        results_by_name,
        denominador=denominador,
        saltados=saltados,
        skipped=skipped,
    )


def _cmd_preflight(args, config) -> int:
    """FP-014: valida backends candidatos ANTES de comprometerse al fanout.

    Secuencial (no paralelo -- ver docstring de `preflight_profile`: cada
    llamada ya usa timeout corto de 60s, y el proyecto no tiene precedente
    de concurrencia en este modulo; paralelizar es una expansion de alcance
    propia, no parte de este fix). Con N backends tipicos de un fanout (5),
    el peor caso es 5*60s=300s -- comparable a UNA sola ronda con el timeout
    normal, y muy por debajo de la hora perdida reintentando ciego contra un
    backend colgado.
    """
    if args.profile:
        names = [args.profile]
    elif args.backend_keys:
        wanted = {k.strip() for k in args.backend_keys.split(",") if k.strip()}
        profiles = selectable_profiles(config)
        names = sorted(
            name for name, prof in profiles.items() if prof.get("backend_key") in wanted
        )
        missing = wanted - {profiles[n]["backend_key"] for n in names}
        if missing:
            print(
                f"[preflight] WARN: backend_key sin perfil en config: "
                f"{sorted(missing)}",
                file=sys.stderr,
            )
    else:
        names = sorted(selectable_profiles(config))
    content_sample = None
    if args.content_sample_file:
        content_sample = Path(args.content_sample_file).read_text(encoding="utf-8")
    # WOT-2026-055o: mismo contrato que `_cmd_smoke` -- sin destino resoluble
    # el preflight sigue corriendo pero no deja fila, y lo declara.
    project_root = _exploration_root(getattr(args, "project_root", None))
    if project_root is None:
        print(
            "[preflight] WARN: sin destino resoluble (--project-root / "
            "AGENT_PROJECT_ROOT): el trafico exploratorio NO se registrara "
            "en el scorecard",
            file=sys.stderr,
        )
    # Cuarentena: mismo contrato que `_cmd_smoke` via `_split_quarantined`
    # (aviso antes de la llamada, skip por defecto, flag = intento explicito).
    names, skipped = _split_quarantined(
        names,
        config=config,
        project_root=project_root,
        force=bool(getattr(args, "ignore_quarantine", False)),
        tag="preflight",
    )
    results = [
        preflight_profile(
            name,
            config=config,
            content_sample=content_sample,
            project_root=project_root,
        )
        for name in names
    ]
    print(
        json.dumps(
            {"preflight": results, "skipped_quarantine": skipped},
            ensure_ascii=False,
            indent=2,
        )
    )
    alive = sum(1 for r in results if r["alive"])
    print(
        f"[preflight] {alive}/{len(results)} backends listos para fanout "
        "(prompt no-trivial, veredicto por CONTENIDO); declara los NO vivos "
        "en el recibo del bucle ANTES de emitir el nonce, no despues de que "
        "cuelguen" + (f"; {len(skipped)} omitidos por cuarentena" if skipped else ""),
        file=sys.stderr,
    )
    if not results:
        # Universo vacio JAMAS verde: sin resultados (todos en cuarentena o
        # config sin perfiles) rc=1, distinto del "todos vivos" rc=0.
        return 1
    return 0 if alive == len(results) else 1


def _cmd_run(args, config) -> int:
    project_root = _resolve_project_root(args.project_root)
    # WOT-2026-027s CAPA 1: la allowlist decide ANTES de leer. Fail-closed con
    # la MISMA semantica que la barrera ya existente en `send_to_profile`
    # (DispatchBlockedError antes de tocar red); no se introduce una tercera
    # semantica tipo skip-con-warn. Mutation: sin este bloque, un payload de
    # cualquier ruta entra al pipeline.
    payload_path = Path(args.payload_file)
    allowed, reason = payload_read_allowed(
        payload_path, config.get("ensemble_payload_allowlist", [])
    )
    if not allowed:
        raise DispatchBlockedError(f"lectura de payload BLOQUEADA: {reason}")
    payload = payload_path.read_text(encoding="utf-8")
    transcript = run_pipeline(
        args.pipeline,
        config=config,
        project_root=project_root,
        ticket=args.ticket,
        task_type=args.task_type,
        payload=payload,
        sensitivity=args.data_sensitivity,
        context_kind=args.context_kind,
        max_rounds=args.max_rounds,
        session_id=args.session_id,
    )
    print(json.dumps({"transcript": transcript}, ensure_ascii=False, indent=2))
    return 0


def _motor_root_git(root: str, *args: str) -> subprocess.CompletedProcess:
    """Ejecuta una consulta Git acotada a una ruta alternativa.

    Before: `root` es la ruta alternativa ya normalizada.
    During: ejecucion de Git con `-C` y limites de captura y tiempo.
    After: devuelve el resultado de Git o propaga su error de ejecución.
    """
    return subprocess.run(
        [shutil.which("git") or "git", "-C", root, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )


def _validate_motor_root_worktree(
    given: str, given_real: str, norm_given: str, norm_linked: str
) -> None:
    """Comprueba Git y la pertenencia al conjunto de worktrees enlazado.

    Before: las rutas ya fueron comparadas y `given_real` es una carpeta.
    During: consulta la raiz y la lista porcelain solo desde `given_real`.
    After: retorna si la ruta es una raiz del repositorio enlazado; si no,
        lanza `ValueError` con la ruta original y la causa.
    """
    try:
        top = _motor_root_git(given_real, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: git no pudo "
            f"validar la raiz ({exc})"
        ) from exc
    if (
        top.returncode != 0
        or os.path.normcase(os.path.realpath(top.stdout.strip())) != norm_given
    ):
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: no es la raiz "
            "de un repositorio git"
        )
    try:
        worktrees = _motor_root_git(given_real, "worktree", "list", "--porcelain")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: no pude leer "
            f"los worktrees ({exc})"
        ) from exc
    listed = {
        os.path.normcase(os.path.realpath(line[9:].strip()))
        for line in worktrees.stdout.splitlines()
        if line.startswith("worktree ")
    }
    if worktrees.returncode != 0:
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: git worktree "
            f"fallo (rc={worktrees.returncode})"
        )
    if norm_linked not in listed:
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: su repositorio "
            "no incluye el motor_root del enlace en git worktree list"
        )


def _validated_motor_root_arg(project_root: Path, motor_root: str | Path) -> Path:
    """Valida una raiz alternativa del mismo repositorio (WOT-2026-075n).

    Before: `project_root` tiene un enlace de destino y `motor_root` es la
        ruta escrita por el caller.
    During: lee solo el enlace, compara rutas normalizadas y consulta Git
        exclusivamente en la ruta dada.
    After: devuelve la raiz real de un worktree del repositorio enlazado; si
        falla cualquier condicion, lanza `ValueError` con causa y ruta.
    """
    given = str(motor_root)
    if not given.strip():
        raise ValueError(f"WOT-2026-075n: --motor-root {given} no vale: ruta vacia")
    from runtime.motor_link import LINK_OK, read_motor_link

    link_path = project_root / ".agent" / "config" / "motor_destination_link.json"
    link = read_motor_link(link_path)
    if link.state != LINK_OK or not isinstance(link.data, dict):
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: el enlace del "
            f"destino no es LINK_OK ({link.state})"
        )
    linked_value = link.data.get("motor_root")
    if not isinstance(linked_value, str) or not linked_value.strip():
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: el enlace no "
            "contiene un motor_root de texto"
        )
    given_real = os.path.realpath(given)
    linked_real = os.path.realpath(linked_value)
    norm_given = os.path.normcase(given_real)
    norm_linked = os.path.normcase(linked_real)
    if norm_given == norm_linked:
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: es la misma "
            "raiz del enlace; omite --motor-root"
        )
    if not os.path.isdir(given_real):
        raise ValueError(
            f"WOT-2026-075n: --motor-root {given} no vale: no es una carpeta"
        )
    _validate_motor_root_worktree(given, given_real, norm_given, norm_linked)
    return Path(given_real)


def _validated_motor_sha(
    project_root: Path, commit_sha: str, motor_root: str | Path | None = None
) -> str:
    """WOT-2026-059m: valida y NORMALIZA el --commit-sha de una ronda.

    La ronda escribe en el MISMO ledger que emit-nonce y su emparejamiento
    con el nonce depende de commit_sha; aceptar cualquier cadena deja la
    acreditacion en N=0 sin que nadie avise (medido en
    FP-20260826-G3-ID-GUARDS: 5 rondas contra 2331c010e294b5df, inexistente,
    compartiendo los 8 primeros chars con el commit real). La barrera ya
    existia en el extremo EMISOR (WOT-2026-059c, _cmd_emit_nonce); esta es
    la misma via en el extremo RONDA: resuelve el motor por link, valida
    con _canonical_motor_commit_sha y normaliza a sha40.

    WOT-2026-067i: la RONDA es la TERCERA superficie de la misma asimetria.
    El fix inicial compartio la resolucion entre EMISOR y LECTOR y dejo esta
    fuera, asi que el dominio ampliado era INALCANZABLE EN LA PRACTICA: se
    podia emitir el nonce de un commit del destino pero no gastar la ronda que
    lo acredita. Medido en produccion por la sesion del destino:
    `loop-round --commit-sha 043b1d31...` -> `[BLOCKED] 059m`. El censo del
    bucle L818 miro emisor/lector/barrera/escritor y NO vio este call-site --
    por eso ahora las TRES vias comparten `resolve_governed_commit_sha`, que es
    lo que hace el dominio comun POR CONSTRUCCION y no por acuerdo.

    Before: project_root es el destino-rol resuelto; commit_sha la forma
        que el CLI recibio (puede ser abreviada); `motor_root`, si no es None,
        es la ruta alternativa escrita por el caller.
    During: valida `motor_root` mediante `_validated_motor_root_arg` cuando se
        proporciona; en caso contrario lee el enlace, y despues hace git
        rev-parse contra la raiz seleccionada y el destino. Sin
        filas, sin envio: quien llama NO ha gastado todavia la ronda.
    After: sha40 pleno si el sha resuelve en ALGUNA de las dos raices;
        ValueError fail-closed en caso contrario, y tambien si una abreviatura
        es AMBIGUA entre ellas.
    """
    try:
        from runtime.motor_link import resolve_motor_root
    except ImportError:  # pragma: no cover - ruta de import alternativa
        from runtime.motor_link import (  # type: ignore[no-redef]
            resolve_motor_root,
        )
    selected_motor_root = (
        _validated_motor_root_arg(project_root, motor_root)
        if motor_root is not None
        else resolve_motor_root(project_root)
    )
    if selected_motor_root is None:
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-059m): no pude comprobar "
            f"'{commit_sha}' -- sin motor_destination_link.json valido "
            f"para {project_root} (UNKNOWN, no INVALIDO)"
        )
    try:
        resolved, _resolved_against = resolve_governed_commit_sha(
            selected_motor_root, project_root, commit_sha
        )
    except ValueError as exc:
        raise ValueError(f"loop-round bloqueado (WOT-2026-059m): {exc}") from exc
    return resolved


def reject_nonce_reuse(
    project_root: Path,
    *,
    challenge_nonce: str,
    commit_sha: str,
    loop_id: str,
) -> None:
    """C' (DEC-bucle-doc-001): rechaza un nonce YA USADO con otro sha/loop_id.

    Un nonce identifica UNA corrida del bucle (una emision fuera). Si ya dejo
    rondas con OTRO `commit_sha` u OTRO `loop_id`, reutilizarlo funde fan-outs
    distintos en el recuento de lentes (los 3 casos sucios medidos en la DEC).
    El MISMO par (sha, loop_id) es un reintento legitimo y NO rechaza.

    Before: `project_root` es el destino-rol con `.agent/runtime/ensemble/`;
        `challenge_nonce`/`commit_sha`/`loop_id` los de ESTA ronda
        (commit_sha ya normalizado por `_validated_motor_sha`).
    During: lectura del scorecard (read-only). Sin filas, sin envio.
    After: None si el nonce no esta usado o solo lo esta con el MISMO par;
        `ValueError` nombrando la colision en caso contrario (fail-closed
        ANTES de gastar la ronda y de escribir fila).
    """
    rows, _sha = _read_scorecard(project_root)
    for row in rows:
        if row.get("event") != "ronda":
            continue
        if row.get("challenge_nonce") != challenge_nonce:
            continue
        row_sha = row.get("commit_sha")
        row_loop = row.get("loop_id")
        if row_sha == commit_sha and row_loop == loop_id:
            continue
        raise ValueError(
            f"loop-round bloqueado (DEC-bucle-doc-001, C'): el nonce "
            f"'{challenge_nonce[:12]}...' YA fue usado por una ronda con "
            f"commit_sha={row_sha!r}, loop_id={row_loop!r}; esta ronda lo "
            f"pretende con commit_sha={commit_sha!r}, loop_id={loop_id!r}. Un "
            "nonce identifica UNA corrida: reusarlo funde fan-outs distintos "
            "en el recuento de lentes. Emita un nonce nuevo (emit-nonce)."
        )
    return None


def _validated_governance_pair(
    project_root: Path,
    *,
    task_type: str,
    commit_sha: str | None,
    challenge_nonce: str | None,
    motor_root: str | Path | None = None,
) -> str | None:
    """WOT-2026-066t: un `task_type` de gobierno exige el par nonce+sha VALIDO.

    La barrera vive en `run_loop_round` -- la ruta COMUN que escribe
    `event: ronda`, tanto la CLI `loop-round` como el Python directo (import +
    llamada, la leccion de WOT-2026-046h: arreglar solo el wrapper CLI deja el
    hueco abierto por la otra via) -- y es BLOQUEANTE, no WARN: una ronda de
    gobierno sin par es inauditable y no puede salir rc=0 (OBJ-002). La validez
    exige PAR, no presencia: (a) `commit_sha` resuelve (misma via que el
    extremo emisor, `_validated_motor_sha`/WOT-2026-059m); (b)
    `challenge_nonce` esta en `emitted_nonces.jsonl` PARA ESE sha y fue
    emitido ANTES (la lectura del ledger ANTES de escribir la fila ES la
    prueba de anterioridad; el ledger es append-only, `read_emitted_nonces` es
    la misma puerta que lee el lector `check_loop_execution`). Los nonces
    fabricados se NOMBRAN en el error, nunca un `continue` mudo.

    Before: `project_root` es el destino-rol con
        `.agent/runtime/ensemble/emitted_nonces.jsonl`; `task_type` ya valido
        contra `TASK_TYPES`; `commit_sha`/`challenge_nonce` los crudos del
        caller (la abreviatura se normaliza aqui); `motor_root`, si se da,
        sale del argumento CLI y se valida antes de gastar la ronda, mientras
        que sin el se usa el motor del enlace.
    During: lectura del link motor + `git rev-parse` (via
        `_validated_motor_sha`) y lectura del ledger de nonces. SIN filas, SIN
        envio al backend: quien llama aun no ha gastado la ronda.
    After: sha40 normalizado si el task_type es de gobierno y el par es
        VALIDO; `commit_sha` intacto si NO es de gobierno. `ValueError`
        fail-closed nombrando la causa (par ausente, sha no resuelve, nonce
        fabricado, nonce emitido contra otro sha, emision posterior) -- la
        fila NO se escribe.
    """
    if task_type not in GOVERNANCE_TASK_TYPES:
        return commit_sha
    if not commit_sha or not challenge_nonce:
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-066t): el task_type de gobierno "
            f"'{task_type}' exige el par VALIDO --commit-sha + "
            f"--challenge-nonce; sin el par la ronda es inauditable y NO se "
            "escribe la fila. Emite el nonce ANTES del fan-out con "
            "`emit-nonce` y pasa ambas banderas en esta ronda."
        )
    sha40 = _validated_motor_sha(project_root, commit_sha, motor_root)
    with_nonce = [
        row
        for row in read_emitted_nonces(project_root)
        if row.get("challenge_nonce") == challenge_nonce
    ]
    if not with_nonce:
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-066t): el challenge_nonce "
            f"'{challenge_nonce}' NO esta en emitted_nonces.jsonl: es un nonce "
            "FABRICADO (se nombra, no se pasa por alto). Un nonce nace solo "
            "con `emit-nonce` ANTES del fan-out; NO se escribio la fila."
        )
    for_this_sha = [row for row in with_nonce if row.get("commit_sha") == sha40]
    if not for_this_sha:
        issued_against = ", ".join(
            sorted({str(row.get("commit_sha")) for row in with_nonce})
        )
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-066t): el challenge_nonce "
            f"'{challenge_nonce}' fue emitido contra commit_sha={issued_against}"
            f", no contra {sha40}: el par (sha, nonce) debe casar con UNA "
            "emision DE ESTE commit; NO se escribio la fila."
        )
    now = _now_iso()
    issued_befores = [
        str(row.get("issued_before_ts") or row.get("ts") or "") for row in for_this_sha
    ]
    if all(issued > now for issued in issued_befores):
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-066t): el challenge_nonce "
            f"'{challenge_nonce}' declara issued_before_ts="
            f"{issued_befores[0]!r}, POSTERIOR a esta ronda ({now}): la "
            "emision debe ser ANTERIOR al fan-out; NO se escribio la fila."
        )
    return sha40


def _warn_bundle_protocol(content_path: Path, lens_class: str | None = None) -> None:
    """PROTOCOLO DE BUNDLE (2026-08-05): avisa ANTES de gastar la ronda si el
    encargo no declara sus invariantes de suficiencia.

    Medido con la MISMA lente (BA06), el MISMO cwd y ficheros del MISMO repo:
    bundle SIN protocolo -> 106 bytes sin veredicto; CON protocolo -> 4708 y
    un informe completo. Una lente muda es indistinguible de una que no
    encontro nada, asi que el fallo NO es ruidoso: por eso se avisa aqui.

    WARN y NO bloqueo, a proposito: el guard verifica FORMA (que los
    invariantes esten declarados), no que sean CIERTOS. Bloquear con un
    detector de cadenas obligaria a escribir las palabras magicas y
    convertiria el protocolo en cargo cult. El aviso llega cuando aun es
    barato corregir; la decision sigue siendo del operador.

    Before: content_path es la ruta del bundle declarada por el CLI.
    During: lectura utf-8 con errors=replace y chequeo de marcadores; un
        fallo del checker se REPORTA y nunca rompe el despacho (un `except:
        pass` silencioso es el modo de fallo que este guard existe para
        cazar: algo que calla es indistinguible de algo que no encontro
        nada).
    After: 0 o 1 avisos por stderr; sin retorno.
    """
    if not content_path.is_file():
        return
    try:
        from scripts.check_loop_bundle_protocol import check_bundle

        _missing = check_bundle(
            content_path.read_text(encoding="utf-8", errors="replace")
        )
        if _missing:
            print(
                f"[loop-bundle] WARN: el bundle no declara {len(_missing)} "
                f"invariante(s) del protocolo: {', '.join(_missing)}. "
                "Medido: una lente sin protocolo devolvio 106 bytes; con el, 4708.",
                file=sys.stderr,
            )
        if lens_class == "texto":
            from scripts.check_loop_bundle_protocol import has_lens_class_section

            if not has_lens_class_section(
                content_path.read_text(encoding="utf-8", errors="replace"), "texto"
            ):
                print(
                    "[loop-bundle] WARN: falta CLASE DE LENTE: texto para esta lente.",
                    file=sys.stderr,
                )
    except Exception as exc:  # un aviso NUNCA rompe el despacho
        print(f"[loop-bundle] aviso no disponible: {exc}", file=sys.stderr)


def _check_government_nonce(
    *,
    project_root: Path,
    config: dict,
    phase: str | None,
    challenge_nonce: str | None,
    ticket: str,
    task_type: str,
    rol: str,
    ronda: int,
    context_kind: str,
    session_id: str | None,
    phase_str: str,
    loop_id: str,
    backend_key: str,
    commit_sha: str | None,
    profile_name: str,
) -> None:
    """WOT-2026-040i: exige challenge_nonce para fases de gobierno.

    Si la fase es de gobierno y falta el nonce, escribe una fila con
    failure_mode=missing-nonce y lanza ValueError. Las fases no-gobierno
    pasan sin nonce.
    """
    if (
        phase
        and phase.lower().replace("-", "_")
        in {p.lower().replace("-", "_") for p in GOVERNMENT_PHASES}
        and not challenge_nonce
    ):
        profiles = config.get("ensemble_profiles") or {}
        profile = profiles.get(profile_name)
        if profile is not None:
            _record_round(
                project_root,
                ticket=ticket,
                task_type=task_type,
                rol=rol,
                profile=profile,
                backend_version=None,
                ronda=ronda,
                reply="",
                input_bytes=0,
                context_kind=context_kind,
                failure_mode="missing-nonce",
                session_id=session_id,
                phase=phase_str,
                loop_id=loop_id,
                backend_key=backend_key,
                commit_sha=commit_sha,
                challenge_nonce=challenge_nonce,
            )
        raise ValueError(
            f"loop-round bloqueado (WOT-2026-040i): la fase de gobierno "
            f"'{phase_str}' exige --challenge-nonce. Emitelo antes de esta "
            "ronda con el subcomando `emit-nonce`."
        )


_GOVERNMENT_PHASE_TYPO_CUTOFF = 0.8


def _warn_phase_typo(phase: str | None) -> None:
    """Aviso (nunca bloqueante) de una `--phase` que PARECE un typo de una
    fase de gobierno real, para no depender solo de que el operador recuerde
    la lista exacta (hallazgo de auditoria de cableado, 2026-09-29: una fase
    NO reconocida pasa `_check_government_nonce` en silencio -- correcto
    quando es una fase exploratoria deliberada tipo 'DESIGN_REVIEW', pero
    indistinguible de un typo real como 'manager_reviw' sin este aviso).

    WOT-2026-055a: desde que `--phase` tiene `choices` sobre `CANONICAL_PHASES`,
    el CLI RECHAZA cualquier valor fuera del enum ANTES de llegar aqui, asi que
    un typo ya no puede colarse por esta via. Este aviso queda como defensa en
    profundidad para los llamantes PYTHON directos de `_cmd_loop_round`.

    Before: `phase` es el string crudo de `--phase` (puede ser None).
    During: normaliza igual que `_check_government_nonce` (minuscula, guion
        -> guion bajo) y compara por similitud (`difflib.get_close_matches`)
        contra `GOVERNMENT_PHASES`. Una coincidencia EXACTA no avisa (es una
        fase de gobierno real, ya la maneja `_check_government_nonce`); solo
        avisa si esta CERCA pero no es exacta.
    After: imprime un WARN a stderr y retorna. Nunca lanza, nunca bloquea --
        una fase exploratoria nueva y deliberada debe poder declararse sin
        friccion; esto es una red de seguridad para el typo, no un enum
        cerrado nuevo.
    """
    if not phase:
        return
    normalized = phase.lower().replace("-", "_")
    known = {p.lower().replace("-", "_") for p in GOVERNMENT_PHASES}
    if normalized in known:
        return
    close = difflib.get_close_matches(
        normalized, known, n=1, cutoff=_GOVERNMENT_PHASE_TYPO_CUTOFF
    )
    if close:
        print(
            f"[WARN] --phase '{phase}' no es una fase de gobierno reconocida, "
            f"pero se parece a '{close[0]}' -- si querias decir esa fase, "
            "corrigela (una fase NO reconocida pasa SIN exigir "
            "--challenge-nonce). Si es una fase exploratoria nueva a "
            "proposito, ignora este aviso.",
            file=sys.stderr,
        )


def _positive_seconds(raw: str) -> float:
    """Tipo argparse de `--watchdog-s`: un numero finito y > 0.

    Un limite de 0 (o negativo) mataria la ronda al nacer y se leeria como un
    fallo de la lente; `nan` e `inf` no son limites. Rechazar aqui deja el error
    en el borde del CLI (exit 2 de argparse), antes de lanzar ningun proceso.
    """
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"no es un numero: {raw!r}") from None
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"debe ser un numero finito > 0: {raw!r}")
    return value


def _backend_model_override(raw: str) -> str:
    """Tipo argparse de --author-model/--reviewer-model: forma backend|model."""
    parts = [part.strip() for part in raw.split("|")]
    if len(parts) != 2 or any(not part for part in parts):
        raise argparse.ArgumentTypeError(
            f"se espera backend|model (p.ej. opencode|nan/deepseek-v4-flash): {raw!r}"
        )
    return raw


def _family_check_before_spend(  # noqa: C901 - WOT-2026-200a role resolution
    project_root: Path,
    *,
    ticket: str,
    profile: dict,
    backend_key: str,
    author_model: str | None,
    reviewer_model: str | None,
) -> None:
    """Comprueba modelos y trazabilidad antes de gastar una ronda.

    Before: recibe el destino, la ficha opcional, la lente y sus overrides.
    During: resuelve familias, compara los modelos y bloquea una lente de la
        familia que no puede identificarse; no comprueba laboratorios.
    After: no escribe ni registra nada; un bloqueo lanza `DispatchBlockedError`.
    """
    from scripts.check_loop_execution import FamilyResolutionError, model_family
    from scripts.flight.integrate_ticket import (
        FamilyCheckError,
        family_unverifiable,
        family_violations,
        parse_ficha_models,
    )

    try:
        lens_family = model_family(
            profile.get("backend"), profile.get("model"), MODEL_FAMILY_MAP
        )
    except FamilyResolutionError as exc:
        print(
            f"familia no verificable: lente {backend_key} {profile.get('backend')}/{profile.get('model')}: {exc}; la ronda sigue",
            file=sys.stderr,
        )
        return
    ficha_path = project_root / ".agent" / "collaboration" / f"FICHA_{ticket}.md"
    ficha_text: str | None = None
    ficha_reason = "ficha ausente"
    try:
        ficha_text = ficha_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        ficha_reason = "ficha ilegible"
    unresolved: list[str] = []
    resolved: dict[str, str] = {}
    resolved_models: dict[str, tuple[str, str]] = {}
    overrides = {"autor": author_model, "revisor": reviewer_model}
    keys = {"autor": "autor_modelo", "revisor": "revisor_modelo"}
    for role in ("autor", "revisor"):
        override = overrides[role]
        if override is not None:
            parts = [part.strip() for part in override.split("|")]
            if len(parts) != 2 or any(not part for part in parts):
                raise ValueError(f"{keys[role]} override: formato invalido")
            declaration = (parts[0], parts[1])
        elif ficha_text is None:
            unresolved.append(f"{role}: {ficha_reason}")
            continue
        else:
            wanted = keys[role]
            other = "revisor_modelo" if role == "autor" else "autor_modelo"
            lines = [
                line
                for line in ficha_text.splitlines()
                if line.partition(":")[0].strip().casefold() == wanted
            ]
            lines.append(f"{other}: placeholder|placeholder")
            try:
                declaration = parse_ficha_models("\n".join(lines))[role]
            except FamilyCheckError as exc:
                unresolved.append(f"{role}: {exc}")
                continue
        try:
            resolved[role] = model_family(*declaration, MODEL_FAMILY_MAP)
            resolved_models[role] = declaration
        except FamilyResolutionError as exc:
            unresolved.append(f"{role}: {exc}")
    candidate_lens = [
        {
            "family": lens_family,
            "backend_key": backend_key,
            "backend": profile.get("backend"),
            "model": profile.get("model"),
        }
    ]
    violations = (
        family_violations(
            resolved.get("autor", ""),
            resolved.get("revisor", ""),
            candidate_lens,
            author_model=resolved_models.get("autor", (None, None))[1],
            reviewer_model=resolved_models.get("revisor", (None, None))[1],
        )
        if resolved
        else []
    )
    unverifiable = (
        family_unverifiable(
            resolved.get("autor", ""),
            resolved.get("revisor", ""),
            candidate_lens,
            author_model=resolved_models.get("autor", (None, None))[1],
            reviewer_model=resolved_models.get("revisor", (None, None))[1],
        )
        if resolved
        else []
    )
    blocking = [*violations, *unverifiable]
    if blocking:
        raise DispatchBlockedError(
            f"familia WOT-2026-200a: {'; '.join(blocking)}. "
            "Usa --author-model backend|model y --reviewer-model backend|model para declarar overrides."
        )
    if unresolved:
        print(
            f"familia no verificable: {'; '.join(unresolved)}; la ronda sigue",
            file=sys.stderr,
        )


def _watchdog_requested(args) -> bool:
    """True si el caller pidio `--watchdog-s`. Un Namespace SIN el atributo (los
    callers Python que arman el suyo) cuenta como apagado: ausente == apagado."""
    return getattr(args, "watchdog_s", None) is not None


def _watchdog_kill(pid: int) -> bool:
    """Mata el ARBOL de `pid` salvo que sea el PID propio, el del padre o invalido.

    Before: `pid` es el de un hijo que ESTE proceso lanzo (nunca un patron ni un
        PID leido de fuera).
    During: rechaza `pid <= 0`, `os.getpid()` y `os.getppid()` ANTES de tocar
        nada (el patron de un `pkill` sin partir ya mato dos shells de
        coordinadora); si pasa, delega en `_kill_process_tree` (taskkill /T /F).
    After: False si lo rechazo (no se mato nada); True si intento el kill. Un
        fallo de taskkill NO sube: avisa por stderr, porque el caller debe poder
        seguir y dejar su fila `timeout:` aunque el kill falle.
    """
    if pid <= 0 or pid in (os.getpid(), os.getppid()):
        return False
    try:
        _kill_process_tree(pid)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"[ensemble-dispatch] WARN: no pude confirmar el kill del arbol de "
            f"{pid}: {type(exc).__name__}: {exc}. Comprueba con tasklist.",
            file=sys.stderr,
        )
    return True


def _watchdog_child_argv(args) -> list[str]:
    """Comando del HIJO: este mismo script y `loop-round` con las MISMAS opciones.

    Solo omite `--watchdog-s` (el hijo corre la ronda normal) y las opcionales
    ausentes (None). Se arma desde `args`, no desde `sys.argv`, para que un
    caller Python con su propio Namespace obtenga el mismo comando.
    """
    cmd = [sys.executable, str(Path(__file__).resolve()), "loop-round"]
    for flag, value in (
        ("--profile", args.profile),
        ("--content-file", args.content_file),
        ("--ticket", args.ticket),
        ("--task-type", args.task_type),
        ("--rol", args.rol),
        ("--phase", args.phase),
        ("--loop-id", args.loop_id),
        ("--backend-key", args.backend_key),
        ("--data-sensitivity", args.data_sensitivity),
        ("--ronda", args.ronda),
        ("--context-kind", args.context_kind),
        ("--commit-sha", args.commit_sha),
        ("--challenge-nonce", args.challenge_nonce),
        ("--motor-root", getattr(args, "motor_root", None)),
        ("--author-model", getattr(args, "author_model", None)),
        ("--reviewer-model", getattr(args, "reviewer_model", None)),
        ("--repo-scope", getattr(args, "repo_scope", None)),
        ("--session-id", args.session_id),
        ("--project-root", args.project_root),
    ):
        if value is not None:
            cmd += [flag, str(value)]
    for flag, value in (
        ("--peticion-usuario", getattr(args, "peticion_usuario", None)),
        ("--peticion-store-path", getattr(args, "peticion_store_path", None)),
        ("--peticion-anchor", getattr(args, "peticion_anchor", None)),
    ):
        if value is not None:
            cmd += [flag, str(value)]
    if getattr(args, "no_substitute", False):
        cmd.append("--no-substitute")
    return cmd


def _count_round_rows(project_root: Path, args) -> int | None:
    """Filas `ronda` de ESTA lente (ticket + ronda + backend_key) en el scorecard.

    None si no se pudo leer (rotacion concurrente, linea ilegible): el caller
    decide en fail-OPEN hacia registrar, porque un duplicado es un defecto menor
    y una ronda sin rastro es el que cierra este ticket.
    """
    try:
        return sum(
            1
            for row in read_scorecard_unified(project_root)
            if row.get("event") == "ronda"
            and row.get("ticket") == args.ticket
            and row.get("ronda") == args.ronda
            and row.get("backend_key") == args.backend_key
        )
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, ScorecardRotationRaceError):
        return None


def _record_watchdog_timeout(
    args,
    config: dict,
    project_root: Path,
    *,
    watchdog_s: float,
    child_pid: int,
    elapsed_ms: int,
    rows_before: int | None,
    kill_confirmed: bool,
) -> bool:
    """Escribe UNA fila `timeout:` salvo que el hijo ya haya escrito la suya.

    Before: se intento matar al hijo; `kill_confirmed` dice si su muerte quedo
        confirmada (`proc.poll()` tras la espera); `rows_before` es el recuento de
        filas de esta lente tomado ANTES de lanzarlo (None = no se pudo leer).
    During: si desde el arranque del hijo hay MAS filas de (ticket, ronda,
        backend_key), el hijo registro su ronda y no se duplica (dos filas de la
        misma ronda inflan el recuento de lentes). Si no, `_record_round` con
        `failure_mode="timeout: ..."` y `outcome=no-aportacion`.
    After: True si escribio fila. Sin perfil resoluble no hay fila posible
        (`_record_round` exige el dict del perfil): avisa y devuelve False.
    """
    rows_after = _count_round_rows(project_root, args)
    if rows_before is not None and rows_after is not None and rows_after > rows_before:
        return False
    profile = (config.get("ensemble_profiles") or {}).get(args.profile)
    if profile is None:
        print(
            f"[ensemble-dispatch] WARN: perfil '{args.profile}' no resoluble; "
            "no puedo registrar la fila `timeout:`.",
            file=sys.stderr,
        )
        return False
    session_id = args.session_id or resolve_default_session_id(project_root)
    commit_sha = None
    challenge_nonce = None
    if args.commit_sha:
        try:
            commit_sha = _validated_motor_sha(
                project_root, args.commit_sha, getattr(args, "motor_root", None)
            )
            challenge_nonce = args.challenge_nonce
        except ValueError:
            commit_sha = None  # sha ilegible: la fila va sin traza de cierre
    try:
        input_bytes = Path(args.content_file).stat().st_size
    except OSError:
        input_bytes = 0
    _record_round(
        project_root,
        ticket=args.ticket,
        task_type=args.task_type,
        rol=args.rol,
        profile=profile,
        backend_version=None,
        ronda=args.ronda,
        reply="",
        input_bytes=input_bytes,
        context_kind=args.context_kind,
        failure_mode=(
            f"timeout: watchdog de {watchdog_s:g}s vencido sin respuesta de la "
            "lente; "
            + (
                f"hijo (pid {child_pid}) matado, confirmado por poll(); "
                "descendientes no verificados"
                if kill_confirmed
                else f"kill NO confirmado; el hijo (pid {child_pid}) puede seguir vivo"
            )
        ),
        session_id=session_id,
        latency_ms=elapsed_ms,
        phase=args.phase,
        loop_id=args.loop_id,
        backend_key=args.backend_key,
        commit_sha=commit_sha,
        challenge_nonce=challenge_nonce,
    )
    return True


def _supervise_loop_round(args, config) -> int:
    """`loop-round --watchdog-s N`: corre la ronda como HIJO bajo un limite duro.

    Before: `args.watchdog_s` es un float > 0 (validado por argparse); el
        proceso NO esta ya bajo `WATCHDOG_CHILD_ENV`.
    During: relanza este script con las mismas opciones menos `--watchdog-s`; el
        hijo hereda stdin/stdout/stderr (el flujo pasa tal cual y no hay pipes
        que un descendiente pueda retener) y recibe `WATCHDOG_CHILD_ENV=1`. Espera
        `watchdog_s`. Si vence: `_watchdog_kill` (taskkill /T /F sobre el hijo;
        el supervisor y su padre quedan fuera), fila `timeout:` deduplicada.
    After: rc del hijo tal cual si termino a tiempo; `EXIT_WATCHDOG_TIMEOUT` si
        vencio. Una interrupcion (Ctrl-C) mata tambien el arbol del hijo antes
        de propagarse. La fila y el stderr dicen `matado` SOLO si `poll()` confirma
        la muerte de la RAIZ del hijo tras `WATCHDOG_KILL_CONFIRM_S` (y lo
        acotan con `descendientes no verificados`: `poll()` no ve a un nieto
        desacoplado); si no, dicen
        `kill NO confirmado` (un hijo superviviente que luego escriba su propia fila queda
        como duplicado: LIMITE declarado, no se arregla aqui).

    LIMITES (declarados): si el SUPERVISOR muere, el hijo queda huerfano (Job
    Object: 152s-3); un nieto DESACOPLADO sobrevive a `taskkill /T`.
    """
    watchdog_s = args.watchdog_s
    project_root = _resolve_project_root(args.project_root)
    rows_before = _count_round_rows(project_root, args)
    env = {**os.environ, WATCHDOG_CHILD_ENV: "1"}
    started = time.monotonic()
    proc = subprocess.Popen(_watchdog_child_argv(args), env=env)
    try:
        return proc.wait(timeout=watchdog_s)
    except subprocess.TimeoutExpired:
        pass
    except BaseException:
        _watchdog_kill(proc.pid)
        raise
    _watchdog_kill(proc.pid)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=WATCHDOG_KILL_CONFIRM_S)
    # La muerte se CONFIRMA con `poll()`, no se presupone por haber lanzado el
    # kill: `_watchdog_kill` devuelve True aunque taskkill falle.
    kill_confirmed = proc.poll() is not None
    if not kill_confirmed:
        print(
            f"[ensemble-dispatch] WARN: el hijo {proc.pid} no confirmo su muerte "
            f"en {WATCHDOG_KILL_CONFIRM_S:g} s tras el kill del arbol.",
            file=sys.stderr,
        )
    wrote = _record_watchdog_timeout(
        args,
        config,
        project_root,
        watchdog_s=watchdog_s,
        child_pid=proc.pid,
        elapsed_ms=round((time.monotonic() - started) * 1000),
        rows_before=rows_before,
        kill_confirmed=kill_confirmed,
    )
    print(
        f"[TIMEOUT] loop-round no respondio en {watchdog_s:g}s (--watchdog-s); "
        + (
            f"hijo {proc.pid} matado, confirmado por poll(); "
            "descendientes no verificados; "
            if kill_confirmed
            else f"kill NO confirmado; el hijo (pid {proc.pid}) puede seguir vivo; "
        )
        + (
            "fila `timeout:` registrada en scorecard.jsonl"
            if wrote
            else "sin fila nueva (el hijo ya habia registrado la suya, o el "
            "perfil no es resoluble)"
        ),
        file=sys.stderr,
    )
    return EXIT_WATCHDOG_TIMEOUT


def _cmd_loop_round(args, config) -> int:  # noqa: C901 - WOT-2026-152s-2 anade el except del timeout interno a una funcion ya en el umbral (10)
    """UNA ronda de un bucle de GOBIERNO por CLI (WOT-2026-043z).

    `run_loop_round` existia y propagaba los 4 campos que lee la barrera
    (WOT-2026-026q) pero no tenia puerta: los bucles `1->9->2` la importaban a
    mano, asi que ninguna ruta DOCUMENTADA dejaba un bucle atestiguable. Este
    subcomando es esa puerta -- nada mas. NO toca `run_pipeline`: su ronda 0 es
    `premise_check` (INVARIANTE) y su trafico de smoke no debe contar como
    ronda de gobierno (:1465-1469).

    UNA invocacion = UNA ronda = UN `backend_key`. El fan-out de N lentes son N
    invocaciones: es lo que hace que el recuento de claves DISTINTAS de
    `check_loop_execution` sea significativo en vez de decorativo.

    Before: `--content-file` pasa la allowlist de payload (misma barrera que
        `run`); `--project-root` es el destino-rol, nunca el motor; `motor_root`
        sale del CLI y se valida antes del watchdog y del gasto, o se usa el
        enlace si no se proporciona.
    During: delega en `run_loop_round`, que despacha via `send_to_profile`
        (preflight de privacidad fail-closed) y APPENDEA exactamente UNA fila.
    After: imprime la respuesta del backend tal cual (el consolidador es el
        chat, nivel 0) y retorna 0. Propaga `DispatchBlockedError` /
        `ValueError` a `main`, que los mapea a exit != 0.
    """
    motor_root = None
    if getattr(args, "motor_root", None) is not None:
        motor_root = _validated_motor_root_arg(
            _resolve_project_root(args.project_root), args.motor_root
        )
    # WOT-2026-152s-1: `--watchdog-s N` ejecuta la ronda como HIJO bajo un limite
    # duro (ver `_supervise_loop_round`). ADITIVO: sin la bandera -- o dentro del
    # hijo, que lleva `WATCHDOG_CHILD_ENV` -- esta funcion sigue exactamente igual.
    if _watchdog_requested(args) and not os.environ.get(WATCHDOG_CHILD_ENV):
        return _supervise_loop_round(args, config)
    project_root = _resolve_project_root(args.project_root)
    # WOT-2026-040g: el default del session_id se fija en el BORDE del handler
    # para que TODA fila de este camino de gobierno -- no solo la ronda, tambien
    # las de fallo de USO (`usage-error`) y de nonce ausente (`missing-nonce`)
    # que se escriben antes de `run_loop_round` -- herede la sesion viva. Sin
    # esto, esas filas quedarian NO-ATRIBUIBLES aunque la ronda si lo fuera.
    if args.session_id is None:
        args.session_id = resolve_default_session_id(project_root)
    # WOT-2026-059m: la ronda escribe en el MISMO ledger que emit-nonce y su
    # emparejamiento con el nonce depende de commit_sha; aceptar cualquier
    # cadena deja la acreditacion en N=0 sin que nadie avise (medido en
    # FP-20260826-G3-ID-GUARDS). La barrera ya existia en el extremo EMISOR
    # (WOT-2026-059c, _cmd_emit_nonce); esta es la misma via en el extremo
    # RONDA, extraida a _validated_motor_sha. Falla cerrado ANTES de gastar
    # el envio y ANTES de escribir fila (DoD: rc != 0 SIN fila).
    if args.commit_sha:
        args.commit_sha = _validated_motor_sha(
            project_root, args.commit_sha, motor_root
        )
    # C' (DEC-bucle-doc-001): un nonce ya usado con OTRO sha u OTRO loop_id se
    # rechaza AQUI, ANTES de gastar el envio y de escribir fila (misma via que
    # 059m; un nonce identifica UNA corrida).
    if args.commit_sha and args.challenge_nonce:
        reject_nonce_reuse(
            project_root,
            challenge_nonce=args.challenge_nonce,
            commit_sha=args.commit_sha,
            loop_id=args.loop_id,
        )
    content_path = Path(args.content_file)
    profile_cfg = config.get("ensemble_profiles", {}).get(args.profile, {})
    _warn_bundle_protocol(content_path, profile_cfg.get("lens_class"))

    # Hallazgo de auditoria de cableado (2026-09-29): un typo en --phase cae
    # SILENCIOSAMENTE en "no es gobierno" y pasa sin nonce. Aviso NO
    # bloqueante antes de la barrera real.
    _warn_phase_typo(args.phase)

    # WOT-2026-067i: rondas sin commit_sha registran sin traza de cierre.
    # WARN antes de la validacion de nonce: el operador necesita ver el aviso
    # en cada invocacion, no solo en las fases de gobierno (el error de
    # _validated_governance_pair llega tarde para la traza).
    if not args.commit_sha:
        print(
            "[ensemble-dispatch] WARN: --commit-sha no proporcionado. "
            "Esta ronda se registrara sin traza de cierre: check_loop_execution "
            "no podra acreditar que respondio a un challenge concreto. "
            "Pasa --commit-sha <sha40> para que la ronda sea trazable. "
            "owner=WOT-2026-067i",
            file=sys.stderr,
        )

    # WOT-2026-040i: las fases de gobierno del bucle 1->9->2 EXIGEN
    # challenge_nonce. Sin el, FALLA ANTES de gastar la llamada al backend.
    # Las fases NO de gobierno siguen aceptando la ausencia.
    _check_government_nonce(
        project_root=project_root,
        config=config,
        phase=args.phase,
        challenge_nonce=args.challenge_nonce,
        ticket=args.ticket,
        task_type=args.task_type,
        rol=args.rol,
        ronda=args.ronda,
        context_kind=args.context_kind,
        session_id=args.session_id,
        phase_str=args.phase,
        loop_id=args.loop_id,
        backend_key=args.backend_key,
        commit_sha=args.commit_sha,
        profile_name=args.profile,
    )

    # WOT-2026-048i: un error de USO deja RASTRO, no solo un stderr.
    #
    # El exit code YA era correcto (`main` mapea ValueError -> 1) y NO se toca:
    # ese es el NON-GOAL de la ficha. Lo que faltaba es la FILA. Sin ella, el
    # scorecard no distingue "nadie consulto a esta lente" de "la invocacion
    # estaba mal escrita", y un consolidador que cuente filas para acreditar N
    # lentes distintas cuenta de menos SIN sintoma.
    #
    # POR QUE AQUI Y NO EN `run_loop_round`: alli la validacion de `task_type`
    # (`:1749`) corre ANTES de resolver `profile` (`:1753`), y `_record_round`
    # EXIGE un `profile` dict. En este handler el perfil SI es resoluble desde
    # la config, asi que la fila puede ser ATRIBUIBLE (ticket, loop_id,
    # backend_key) en vez de un registro huerfano.
    #
    # Se registra y se RE-LANZA: el contrato de `main` sigue mapeando el
    # ValueError a exit 1. La fila es aditiva, no sustituye al fallo.
    if args.task_type not in TASK_TYPES:
        profile = (config.get("ensemble_profiles") or {}).get(args.profile)
        if profile is not None:
            _record_round(
                project_root,
                ticket=args.ticket,
                task_type=args.task_type,
                rol=args.rol,
                profile=profile,
                backend_version=None,
                ronda=args.ronda,
                reply="",
                input_bytes=0,
                context_kind=args.context_kind,
                failure_mode="usage-error",
                session_id=args.session_id,
                phase=args.phase,
                loop_id=args.loop_id,
                backend_key=args.backend_key,
                commit_sha=args.commit_sha,
                challenge_nonce=args.challenge_nonce,
            )
        raise ValueError(_invalid_task_type_message(args.task_type))
    allowed, reason = payload_read_allowed(
        content_path, config.get("ensemble_payload_allowlist", [])
    )
    if not allowed:
        raise DispatchBlockedError(f"lectura de payload BLOQUEADA: {reason}")
    content = content_path.read_text(encoding="utf-8")
    # WOT-2026-048x: una ronda que muere por el TRANSPORTE no dejaba NINGUNA
    # fila, asi que en el scorecard "nadie consulto a esta lente" y "la lente no
    # llego a responder" eran indistinguibles -- y el silencio se lee como
    # acuerdo. Medido 2026-08-11 en los bucles L1100/L1102 de esta misma sesion:
    # 12 rondas lanzadas, 8 registradas; las 4 caidas (HTTP 524) no dejaron
    # rastro. La cobertura efectiva de un bucle era INCOMPUTABLE desde su propio
    # artefacto.
    #
    # WOT-2026-046h (2026-09-27): la clasificacion `transport_failed` vs
    # `unexpected` que este bloque construia AQUI se MOVIO dentro de
    # `run_loop_round` -- es la unica funcion que registra, tanto si la llama
    # este wrapper CLI como si la llaman los bucles de gobierno por Python
    # directo (import + llamada), que antes de este ticket quedaban SIN el
    # fix (el hueco original de WOT-2026-048x solo cerraba la ruta CLI).
    # Duplicar el try/except aqui TAMBIEN registraba una SEGUNDA fila para el
    # mismo fallo (medido: `len(rows) == 2` en vez de 1, con la version
    # duplicada) -- `run_loop_round` ya registra y RE-LANZA, asi que este
    # wrapper solo necesita propagar; `main` sigue mapeando la excepcion a su
    # exit code exactamente igual que antes (esta funcion no atrapa nada, la
    # excepcion sube intacta).
    # WOT-2026-152s-2: el timeout INTERNO del backend (`timeout_s`) sale ahora con el
    # MISMO codigo que el watchdog por invocacion. Before: `run_loop_round` ya
    # escribio la fila `timeout:` antes de re-lanzar. During: se atrapa SOLO
    # `BackendTimeoutError` (un `RuntimeError` inesperado sigue subiendo a `main`
    # como `[ERROR]`/2) y SOLO en este subcomando (`run`/`smoke`/Python directo no
    # cambian). After: stderr `[TIMEOUT]` y `EXIT_WATCHDOG_TIMEOUT`; la fila no se
    # duplica porque aqui no se vuelve a registrar nada.
    try:
        reply = run_loop_round(
            args.profile,
            content,
            config=config,
            project_root=project_root,
            ticket=args.ticket,
            task_type=args.task_type,
            rol=args.rol,
            phase=args.phase,
            loop_id=args.loop_id,
            backend_key=args.backend_key,
            sensitivity=args.data_sensitivity,
            ronda=args.ronda,
            context_kind=args.context_kind,
            session_id=args.session_id,
            commit_sha=args.commit_sha,
            challenge_nonce=args.challenge_nonce,
            author_model=getattr(args, "author_model", None),
            reviewer_model=getattr(args, "reviewer_model", None),
            peticion_usuario=getattr(args, "peticion_usuario", None),
            peticion_store_path=getattr(args, "peticion_store_path", None),
            peticion_anchor=getattr(args, "peticion_anchor", None),
            no_substitute=getattr(args, "no_substitute", False),
            repo_scope_override=getattr(args, "repo_scope", None),
            motor_root=motor_root,
        )
    except BackendTimeoutError as exc:
        print(
            f"[TIMEOUT] loop-round: el backend no respondio dentro de su timeout_s "
            f"interno; fila `timeout:` registrada en scorecard.jsonl. {exc}",
            file=sys.stderr,
        )
        return EXIT_WATCHDOG_TIMEOUT
    print(reply)
    # WOT-2026-086d: el canal `agent` devuelve su fallo como TEXTO y una
    # respuesta vacia tampoco aporta. Con `return 0` el lanzador daba la lente
    # por ejecutada; la fila ya esta escrita (no-aportacion), aqui solo se
    # hace visible en el codigo de salida.
    if (
        reply.startswith(_TRANSPORT_FAILED_PREFIX)
        or not _strip_leading_shell_noise(reply.strip()).strip()
    ):
        print(
            "[NO-APORTA] la ronda se registro sin aportacion (transporte "
            "fallido o respuesta vacia); mira failure_mode en scorecard.jsonl",
            file=sys.stderr,
        )
        return EXIT_NO_CONTRIBUTION
    return 0


def _cmd_adjudicate(args, config) -> int:
    project_root = _resolve_project_root(args.project_root)
    out_path = adjudicate(
        project_root,
        ticket=args.ticket,
        ronda=args.ronda,
        rol=args.rol,
        outcome=args.outcome,
        evidence=args.evidence,
        adjudicator_backend=args.adjudicator_backend,
        adjudicator_model=args.adjudicator_model,
        finding_confirmed_by=args.finding_confirmed_by,
        session_id=args.session_id,
        supersede=args.supersede,
    )
    print(f"[adjudicate] evento registrado; proyeccion regenerada: {out_path}")
    return 0


def _cmd_leaders(args, config) -> int:
    project_root = _resolve_project_root(args.project_root)
    out_path = regenerate_leaders(project_root)
    print(f"[leaders] proyeccion regenerada: {out_path}")
    family_path = regenerate_family_leaders(project_root)
    print(f"[leaders] proyeccion por familia regenerada: {family_path}")
    return 0


def _warn_oversized_ensemble_jsonl(project_root: Path) -> None:
    """D1 (WOT-2026-079a): WARN de tamano sobre los 3 JSONL que NO rotan.

    `emitted_nonces.jsonl`, `fallback_events.jsonl` y
    `adversarial_findings_raw.jsonl` no rotan en este ticket (via REFUTADA en
    la enmienda); si superan el MISMO umbral del scorecard (misma constante,
    reusada), `status` lo nombra por stderr con el ticket dueno de la decision
    de NO rotarlos (literal `WOT-2026-079a`), sin cambiar el exit code.
    """
    for rel in _NON_ROTATING_ENSEMBLE_JSONL:
        candidate = project_root / rel
        try:
            size = candidate.stat().st_size
        except FileNotFoundError:
            continue
        if size > SCORECARD_ROTATION_THRESHOLD_BYTES:
            print(
                f"[ensemble-size] WARN {rel.as_posix()} {size} B > "
                f"{SCORECARD_ROTATION_THRESHOLD_BYTES} B owner=WOT-2026-079a",
                file=sys.stderr,
            )


def _cmd_status(args, config) -> int:
    """WOT-2026-055o: deriva `backend_status.json` desde lo ya explorado."""
    project_root = _resolve_project_root(args.project_root)
    _warn_oversized_ensemble_jsonl(project_root)
    out_path = regenerate_backend_status(project_root, config=config)
    print(f"[status] proyeccion regenerada: {out_path}")
    return 0


# WOT-2026-059c: markers de stderr (MEDIDOS 2026-08-25 sobre git del motor real)
# que clasifican un `git rev-parse --verify <sha>^{commit}` fallido como INVALIDO
# ("el sha no resuelve a un commit") frente a UNKNOWN ("no pude comprobar"):
#   - "fatal: Needed a single revision"      <- sha inexistente o abbrev irresoluble
#   - "expected commit type, but the object" <- objeto existe pero no es commit
#   - "unknown revision" / "not a valid object name" / "ambiguous argument"
# Un rc != 0 SIN estos markers es infraestructura (repos danado, config rota):
# la doctrina de WOT-2026-059b es "un git que no arranca es DESCONOCIDO, no
# INVALIDO", y reportarlo como "no existe" es falso-rojo con causa falsa.
_INVALID_SHA_MARKERS = (
    "needed a single revision",
    "unknown revision",
    "not a valid object name",
    "ambiguous argument",
    "expected commit type",
)


def _canonical_motor_commit_sha(motor_root: Path, commit_sha: str) -> tuple[bool, str]:
    """WOT-2026-059c: resuelve y normaliza un --commit-sha contra el MOTOR.

    Before: `motor_root` es un repo git (resuelto del link del destino);
        `commit_sha` es la forma que el CLI recibio (puede ser abreviada).
    During: una lectura `git rev-parse --verify <sha>^{commit}` contra el motor
        (timeout 10s). Sin escrituras.
    After: (True, sha40 pleno) si el sha resuelve a un commit; (False, razon)
        si no. La razon distingue INVALIDO (markers medidos) de UNKNOWN
        (infraestructura: OSError/SubprocessError, o rc sin markers) -- nunca
        un fallo de git se reporta como "el sha no existe".
    """
    try:
        probe = subprocess.run(
            [  # noqa: S607 - git es el binario canonico del motor
                "git",
                "-C",
                str(motor_root),
                "rev-parse",
                "--verify",
                f"{commit_sha}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"UNKNOWN: git no pudo ejecutarse contra el motor ({exc})"
    if probe.returncode == 0:
        return True, probe.stdout.strip()
    err = (probe.stderr or "").lower()
    if any(marker in err for marker in _INVALID_SHA_MARKERS):
        return False, f"'{commit_sha}' no resuelve a un commit del motor"
    return False, (
        f"UNKNOWN: no pude comprobar '{commit_sha}' contra el motor (git "
        f"rc={probe.returncode}: {(probe.stderr or '').strip()[:120]})"
    )


def resolve_governed_commit_sha(
    motor_root: Path, project_root: Path, commit_sha: str
) -> tuple[str, str]:
    """Resuelve un sha gobernado contra el motor O el destino (WOT-2026-067i).

    EMISOR y LECTOR comparten esta funcion, y ese es el punto: hasta 067i el
    emisor (`emit-nonce`) resolvia SOLO contra el motor mientras su lector
    (`check_loop_execution`) ya aceptaba ambas raices. La asimetria hacia
    INSATISFACIBLE el cierre de cualquier ticket `delivery_authority:
    repo_destino`: el lector exigia rondas con nonce y el emisor prohibia
    emitir ese nonce (medido sobre `5eff360b`, commit real de CTL-2026-027f).

    AMPLIA el dominio de WOT-2026-059c de "resoluble en el motor" a "resoluble
    en el motor O en el destino" -- deliberadamente, no por efecto colateral.
    Lo que se CONSERVA es el nucleo fail-closed: un sha que no resuelve en
    NINGUNA raiz se rechaza nombrandolo. Al compartir funcion, emisor y lector
    tienen el mismo dominio POR CONSTRUCCION, no por acuerdo.

    ENDURECE ademas la resolucion previa del lector: una abreviatura que
    resuelve a sha40 DISTINTOS en cada raiz se aceptaba en silencio (ganaba el
    motor). Ahora es error nombrado -- un veredicto sobre el commit equivocado
    es peor que no emitirlo.

    Before: `motor_root` y `project_root` resueltos por el llamador (AMBOS
        call-sites pasan el MISMO `motor_root`, resuelto por
        `resolve_motor_link`; no se usa ningun global de modulo).
        `commit_sha` es la forma que llego por CLI (puede ser abreviada).
    During: hasta dos lecturas `git rev-parse --verify` (read-only, 10 s c/u).
        Si `project_root == motor_root`, solo una.
    After: `(sha40, resolved_against)` con `resolved_against` in
        {"repo_motor", "repo_destino"}. `ValueError` NOMBRANDO el sha si es
        ambiguo entre raices o si no resuelve en ninguna.
    """
    ok_m, sha_m = _canonical_motor_commit_sha(motor_root, commit_sha)
    ok_d, sha_d = (False, "")
    if project_root != motor_root and project_root.is_dir():
        ok_d, sha_d = _canonical_motor_commit_sha(project_root, commit_sha)

    if ok_m and ok_d and sha_m != sha_d:
        raise ValueError(
            f"'{commit_sha}' es AMBIGUO: resuelve a {sha_m[:12]} en el motor y a "
            f"{sha_d[:12]} en el destino. Pasa el sha40 completo."
        )
    if ok_m:
        return sha_m, "repo_motor"
    if ok_d:
        return sha_d, "repo_destino"
    raise ValueError(
        f"'{commit_sha}' no resuelve a un commit ni del motor ({motor_root}) "
        f"ni del destino ({project_root}): {sha_m}"
    )


def validate_loop_id(loop_id: str, config: dict) -> str | None:
    """Valida `loop_id` contra el registro citable de bucles.

    WOT-2026-070g (arreglo inmediato, 2026-09-18). El registro
    (`.agent/config/agents.json::ensemble_registry.loop_shapes`) declara los
    bucles y su `status`, y NADIE lo hacia cumplir: `emit-nonce` aceptaba
    cualquier cadena. Probe en ruta productiva: `--loop-id L999-INVENTADO` ->
    `exit 0` y fila APPENDEADA al ledger. Ese ledger es la unica prueba de que la
    ceremonia previa ocurrio y `check_loop_execution` agrupa por el, asi que un
    `loop_id` fabricado contamina la auditoria sin dar sintoma.

    Simetria con la validacion hermana de `backend_key` (misma funcion de
    despacho, mismo registro): se valida ANTES de escribir, para no archivar una
    fila que ya nace invalida.

    WOT-2026-086f (2026-09-30): los `loop_shapes` ahora incluyen formas
    parametricas (`UNI-N`, `DBL-N`, `ROL-N`, `CHA-N`) y alias legacy (`L###`
    -> `alias_of: <forma>`). La validacion RESUELVE el alias antes de verificar
    la forma subyacente: un `loop_id` que es un alias `deprecated` pasa si la
    forma resuelta es `active` (migra el alias sin romper la corrida).

    Before: `loop_id` es la cadena del CLI; `config` es el agents.json cargado.
    During: solo lee el registro. Sin red, sin escritura.
    After: retorna `None` si el bucle es `active` (o si el registro no declara
        `loop_shapes`); retorna un texto de WARN si esta `deprecated`/`archived`
        o si NO existe en el registro. NUNCA lanza ni bloquea.

    WOT-2026-075d: el WARN de un id ausente se convierte en bloqueo solo en
    `_cmd_emit_nonce` cuando el commit es NUEVO. Motor-only usa
    `git merge-base --is-ancestor` contra el `CUTOFF_SHA` versionado en el
    mismo motor; destino-only es NUEVO fail-closed por definicion. SHA ambiguo,
    no resoluble o corte no resoluble falla cerrado sin fila.

    ALCANCE DECLARADO -- por que AVISA y no BLOQUEA (decision del usuario,
    2026-09-18, tras aplicar el STOP de degeneracion de AGENTS.md):
    una primera version lanzaba `ValueError` ante un `loop_id` inexistente. Rompio
    4 tests hermanos y el censo midio **7+ identificadores sinteticos**
    (`LX`, `L-B`, `L-MOTOR`, `L-DEST`, `L-A`, `L-TEST`, `L-SHATEST`) repartidos en
    **6+ ficheros** de test que los usan A PROPOSITO, para no acoplarse al registro
    real. Convertir eso en rojo exigia tocar ficheros ajenos al defecto: el parche
    empezaba a pedir otro parche. Aplicando la hipotesis por defecto del repo --
    "si una barrera nueva rompe tests existentes en masa, la barrera mide una
    propiedad demasiado ancha" -- se degrada a WARN.
    El WARN cierra el fallo que origino esto (lanzar un bucle `deprecated` en
    SILENCIO) sin romper nada. El BLOQUEO duro queda como deuda declarada, con su
    censo ya medido; exige primero adaptar los sinteticos.

    Fail-OPEN si el registro esta vacio: un motor sin `ensemble_registry` es una
    carencia de INFRAESTRUCTURA, no una llamada invalida (misma distincion que
    `CF_NOT_MATERIALIZED`).
    """
    shapes = (config or {}).get("ensemble_registry", {}).get("loop_shapes", {})
    if not shapes:
        return None
    activos = sorted(
        lid for lid, meta in shapes.items() if (meta or {}).get("status") == "active"
    )
    meta = shapes.get(loop_id)
    if meta is None:
        return (
            f"[emit-nonce] WARN: el loop-id '{loop_id}' NO existe en el registro "
            f"citable de bucles (.agent/config/agents.json::ensemble_registry."
            f"loop_shapes). Un loop_id fabricado contamina emitted_nonces.jsonl, "
            f"que es la unica prueba de que la ceremonia previa ocurrio, y "
            f"check_loop_execution agrupa las rondas por el. Bucles ACTIVOS: "
            f"{', '.join(activos) or '(ninguno)'}."
        )
    # WOT-2026-086f: resolver alias legacy (L### -> forma parametrica)
    alias_of = meta.get("alias_of")
    if alias_of is not None:
        resolved = shapes.get(alias_of)
        if resolved is None:
            return (
                f"[emit-nonce] WARN: el alias '{loop_id}' apunta a la forma "
                f"'{alias_of}' que NO existe en el registro. Bucles ACTIVOS: "
                f"{', '.join(activos) or '(ninguno)'}."
            )
        status = (resolved or {}).get("status")
        if status != "active":
            return (
                f"[emit-nonce] WARN: el alias '{loop_id}' (-> '{alias_of}') esta "
                f"'{status}' en el registro: no es recomendable para uso NUEVO. "
                f"Activos: {', '.join(activos) or '(ninguno)'}. Se emite "
                f"igualmente (un bucle retirado puede seguir en un loop_shape "
                f"mientras se migra)."
            )
        return None
    status = (meta or {}).get("status")
    if status != "active":
        return (
            f"[emit-nonce] WARN: el bucle '{loop_id}' esta '{status}' en el "
            f"registro: no es recomendable para uso NUEVO. Activos: "
            f"{', '.join(activos) or '(ninguno)'}. Se emite igualmente (un bucle "
            f"retirado puede seguir en un loop_shape mientras se migra)."
        )
    return None


def _loop_id_is_unregistered(loop_id: str, config: dict) -> bool:
    """Determina si un loop_id carece de entrada citable sin escribir estado.

    Before: `loop_id` es el valor del CLI y `config` el registro cargado.
    During: consulta `loop_shapes` y resuelve aliases legacy.
    After: devuelve `True` solo para un id ausente o un alias roto; un registro
        vacio conserva el fail-open de `validate_loop_id`.
    """
    shapes = (config or {}).get("ensemble_registry", {}).get("loop_shapes", {})
    if not shapes:
        return False
    meta = shapes.get(loop_id)
    if meta is None:
        return True
    alias_of = meta.get("alias_of")
    return alias_of is not None and shapes.get(alias_of) is None


def _commit_is_new(
    canonical_sha: str,
    resolved_against: str,
    motor_root: Path,
) -> bool:
    """Clasifica un commit respecto al corte versionado de 075d.

    Before: `canonical_sha` resolvio en una sola raiz y `resolved_against` es
        `repo_motor` o `repo_destino`.
    During: para el motor ejecuta `git merge-base --is-ancestor` en esa raiz;
        destino-only es NUEVO sin comparar repositorios.
    After: devuelve `True` para NUEVO y `False` para pre-corte; cualquier fallo
        de git o corte no resoluble lanza `ValueError` fail-closed.
    """
    if resolved_against == "repo_destino":
        return True
    if resolved_against != "repo_motor":
        raise ValueError(f"raiz de commit no gobernada: {resolved_against!r}")
    if canonical_sha == CUTOFF_SHA:
        return False
    git_executable = shutil.which("git")
    if git_executable is None:
        raise ValueError("git no esta disponible para evaluar CUTOFF_SHA")
    try:
        probe = subprocess.run(
            [
                git_executable,
                "-C",
                str(motor_root),
                "merge-base",
                "--is-ancestor",
                CUTOFF_SHA,
                canonical_sha,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"no pude evaluar CUTOFF_SHA contra el motor: {exc}") from exc
    if probe.returncode == 0:
        return True
    if probe.returncode == 1:
        return False
    detail = (probe.stderr or probe.stdout or "").strip()[:200]
    raise ValueError(
        f"CUTOFF_SHA o commit_sha no resoluble en el motor (git rc="
        f"{probe.returncode}: {detail})"
    )


def _cmd_emit_nonce(args, config) -> int:
    """Emite un nonce y aplica el guard de loop_id nuevo de WOT-2026-075d.

    Before: el destino, el registro citable, el commit_sha y la raiz opcional
        vienen del CLI.
    During: motor-only usa ancestria contra `CUTOFF_SHA`; destino-only es NUEVO
        por definicion; ambiguedad, SHA no resoluble o corte no resoluble fallan
        cerrado sin fila. El escape exige motivo no vacio y lo persiste.
    After: retorna 0 con fila valida, o un codigo de bloqueo/entrada invalida
        sin escribir fila.
    """
    project_root = _resolve_project_root(args.project_root)
    # WOT-2026-059c: el emisor NUNCA registra un sha que NADIE puede resolver
    # (la contraparte productiva de la barrera de WOT-2026-059b que ya falla
    # cerrado en prepush). La validacion vive AQUI, en la unica ruta productiva
    # hacia el ledger: `emit_nonce()` es primitiva interna del estilo
    # `append_scorecard` (grep verificado: solo `_cmd_emit_nonce` la invoca en
    # produccion; los tests de join existentes la usan con shas sinteticos).
    # WOT-2026-067i: el dominio incluye el DESTINO, no solo el motor -- ver
    # `resolve_governed_commit_sha`, compartida con el lector.
    requested_motor_root = getattr(args, "motor_root", None)
    if requested_motor_root is not None:
        motor_root = _validated_motor_root_arg(project_root, requested_motor_root)
    else:
        from runtime.motor_link import resolve_motor_root

        motor_root = resolve_motor_root(project_root)
    if motor_root is None:
        raise ValueError(
            f"emit-nonce bloqueado (WOT-2026-059c): no pude comprobar "
            f"'{args.commit_sha}' -- sin motor_destination_link.json valido para "
            f"{project_root} (UNKNOWN, no INVALIDO)"
        )
    try:
        canonical_sha, resolved_against = resolve_governed_commit_sha(
            motor_root, project_root, args.commit_sha
        )
    except ValueError as exc:
        raise ValueError(f"emit-nonce bloqueado (WOT-2026-059c): {exc}") from exc
    # WOT-2026-070g: valida antes de tocar el ledger.
    _loop_warning = validate_loop_id(args.loop_id, config)
    if _loop_warning:
        print(_loop_warning, file=sys.stderr)
    unregistered_reason = getattr(args, "allow_unregistered_reason", None)
    if _loop_id_is_unregistered(args.loop_id, config):
        if unregistered_reason is not None and not unregistered_reason.strip():
            raise ValueError("--allow-unregistered-reason exige un motivo no vacio")
        if _commit_is_new(canonical_sha, resolved_against, motor_root) and (
            not unregistered_reason or not unregistered_reason.strip()
        ):
            raise DispatchBlockedError(
                f"emit-nonce bloqueado (WOT-2026-075d): loop_id "
                f"'{args.loop_id}' es NUEVO y no esta en el registro citable; "
                "usa --allow-unregistered-reason '<motivo>'"
            )
    if canonical_sha != args.commit_sha:
        print(
            f"[emit-nonce] sha normalizado: {args.commit_sha} -> {canonical_sha}",
            file=sys.stderr,
        )
    nonce, out_path = emit_nonce(
        project_root,
        commit_sha=canonical_sha,
        loop_id=args.loop_id,
        issuer_role=args.issuer_role,
        issuer_backend_key=args.issuer_backend_key,
        nonce=args.nonce,
        resolved_against=resolved_against,
        unregistered_reason=unregistered_reason,
    )
    # El nonce va a stdout para que el orquestador lo pase al fan-out; la fila
    # ya quedo registrada en emitted_nonces.jsonl (la prueba de la ceremonia).
    print(nonce)
    print(f"[emit-nonce] registrado en {out_path}", file=sys.stderr)
    return 0


def _force_utf8_stdio() -> None:
    """Fuerza UTF-8 en los streams del PROPIO proceso (WOT-2026-054j).

    Before: `sys.stdout`/`sys.stderr` son los que herede el proceso. En Windows
        eso es `cp1252` (medido en esta maquina: `sys.stdout.encoding` ->
        `cp1252`, `locale.getpreferredencoding()` -> `cp1252`).
    During: reconfigura ambos a UTF-8 si el stream lo soporta. No toca red, no
        escribe, no lee configuracion.
    After: cualquier `print` posterior admite el repertorio Unicode completo.
        Idempotente y sin efecto observable cuando el stream ya es UTF-8.

    POR QUE AQUI Y NO EN EL ENTORNO DEL LLAMANTE: el DoD original pedia
    `PYTHONIOENCODING=utf-8` en el entorno del subproceso, lo que deja el
    arreglo en manos de QUIEN INVOCA. Este repo distingue NORMA de BARRERA
    CABLEADA, y una norma "depende de que alguien se acuerde": basta un
    llamante que no exporte la variable para perder la ronda. La reconfiguracion
    DENTRO del proceso que falla es la barrera, y ademas cubre los TRES puntos
    de impresion afectados (`:2084` smoke, `:2120` transcript, `:2245` reply),
    no solo el que la ficha nombraba. `PYTHONIOENCODING` sigue siendo valido y
    complementario: esta cableado para los SUBPROCESOS en
    `bus/subprocess_env.py` (`_BASE_ALLOWLIST`).

    `errors="backslashreplace"` es DEFENSA EN PROFUNDIDAD DECLARADA, no la
    correccion de una violacion probada: con `encoding="utf-8"` el parametro es
    practicamente inerte porque UTF-8 codifica cualquier codepoint. Importa solo
    si el stream NO es reconfigurable y queda en cp1252; entonces
    `backslashreplace` deja `\\u2192` -- legible y reversible -- en vez del `?`
    que produciria `replace`, que es justo la "question-mark corruption" que
    persigue `scripts/check_encoding_guard.py`.

    La guarda `hasattr` NO es decorativa: bajo captura de pytest `sys.stdout` es
    un objeto tipo `io.StringIO`, que carece de `reconfigure` (verificado).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")


def _cmd_quarantine(args, config) -> int:
    """CLI `quarantine --sync`: deriva `backend_quarantine.json` bajo demanda.

    Mismo patron que `leaders`/`status` (Seccion 6 del diseno, decision
    adoptada: derivado bajo demanda, NUNCA escritura lateral de otra
    operacion -- hallazgo 8 de la ronda adversarial). Imprime un resumen
    legible de las dos tablas resultantes y retorna 0 (la existencia del
    artefacto es el artefacto; los lectores filtran vencidas aparte).
    """
    project_root = _resolve_project_root(args.project_root)
    out = regenerate_quarantine(project_root, config=config)
    data = json.loads(out.read_text(encoding="utf-8"))
    print(
        json.dumps(
            {
                "quarantine": {
                    "path": str(out),
                    "by_backend": sorted(data.get("by_backend") or {}),
                    "by_profile": sorted(data.get("by_profile") or {}),
                    "fallback_events_sha256": data.get("fallback_events_sha256"),
                }
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_usage(args, config) -> int:
    """CLI `usage --sync`: deriva `nan_usage_quota.json` bajo demanda.

    Mismo patron que `quarantine --sync` (derivado bajo demanda, nunca
    efecto lateral de una ronda). `--start-date`/`--end-date` son
    obligatorios (nunca un default que pueda mezclar ciclos de
    facturacion, ver `fetch_usage_report`). Imprime un resumen legible por
    modelo y retorna 0 incluso si la lectura en vivo fallo -- el
    `fetch_error` queda en el artefacto, es informacion, no un fallo del
    comando (fail-closed ya resuelto dentro de `regenerate_usage_quota`).
    """
    project_root = _resolve_project_root(args.project_root)
    out = regenerate_usage_quota(
        project_root,
        config=config,
        start_date=args.start_date,
        end_date=args.end_date,
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    print(
        json.dumps(
            {
                "usage": {
                    "path": str(out),
                    "window": data.get("window"),
                    "fetch_error": data.get("fetch_error"),
                    "models": data.get("models"),
                }
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Ensemble dispatcher (WOT-2026-019o): proposer/challenger "
        "multi-backend con scorecard adjudicado."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="evaluar en seco la puerta por lente")
    p_plan.add_argument("--profile", action="append", default=[])
    p_plan.add_argument("--gratuitas", type=int, default=None)
    p_plan.add_argument("--project-root", required=True)
    p_plan.add_argument("--phase", choices=list(CANONICAL_PHASES), default=None)
    p_plan.add_argument("--task-type", choices=sorted(TASK_TYPES), default=None)
    p_plan.add_argument("--ticket", default=None)
    p_plan.add_argument("--ronda", type=int, default=1)
    p_plan.add_argument("--peticion-usuario", default=None)
    p_plan.add_argument("--peticion-store-path", type=Path, default=None)
    p_plan.add_argument("--peticion-anchor", default=None)
    p_plan.add_argument("--ignore-quarantine", action="store_true")
    p_plan.add_argument("--json", action="store_true")

    p_smoke = sub.add_parser("smoke", help="round-trip por contenido")
    p_smoke.add_argument("--profile", help="perfil concreto (default: todos)")
    # WOT-2026-055o: opcional a proposito -- el uso documentado
    # (`ensemble_dispatch smoke` sin flags) sigue funcionando; sin el flag ni
    # AGENT_PROJECT_ROOT el smoke corre pero NO deja fila de exploracion.
    p_smoke.add_argument(
        "--project-root",
        default=None,
        help="destino-rol donde registrar la fila de exploracion "
        "(default: AGENT_PROJECT_ROOT; sin ninguno no se registra)",
    )
    p_smoke.add_argument("--peticion-usuario", default=None)
    p_smoke.add_argument("--peticion-store-path", type=Path, default=None)
    p_smoke.add_argument("--peticion-anchor", default=None)
    p_smoke.add_argument(
        "--content-file",
        type=Path,
        default=None,
        help=(
            "envia el bundle entero como carga real y juzga por nonce; usalo "
            "con --profile porque cada perfil recibe el bundle completo y, sin "
            "ese filtro, se lanza una peticion grande por cada perfil API. "
            "Con esta opcion los techos por defecto pasan a 120 s y "
            "_API_MAX_TOKENS; --timeout y --max-tokens explicitos mandan"
        ),
    )
    p_smoke.add_argument(
        "--ignore-quarantine",
        action="store_true",
        help="fuerza el intento aunque el perfil este en cuarentena "
        "vigente (por defecto se omite con WARN: regla dura del diseno "
        "Seccion 5 -- la cuarentena jamas bloquea un intento explicito)",
    )
    # WOT-2026-086h: smoke rapido (DEC-086H-001 Decision 4).
    p_smoke.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="techo EFECTIVO de cada ping (segundos): gana a "
        "backends.<b>.timeout_s EN ESTA RUTA (default 15; 120 con "
        "--content-file). No cambia loop-round, que sigue respetando "
        "timeout_s",
    )
    p_smoke.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="max_tokens del body HTTP del ping (default 64; con "
        "--content-file el tope de la ruta API, _API_MAX_TOKENS); acota el "
        "presupuesto de salida de la comprobacion",
    )
    p_smoke.add_argument(
        "--include-agents",
        action="store_true",
        help="incluye tambien los perfiles channel=agent (codex/opencode/"
        "claude/kilo): COSTE ALTO (medido: 11.278 tokens por PONG a codex); "
        "por defecto se omiten",
    )
    p_smoke.add_argument(
        "--max-concurrent-per-provider",
        type=int,
        default=4,
        help="tope de pings SIMULTANEOS por proveedor (default 4; medido "
        "2026-09-29: 8 concurrentes da 429 en nan). Los distintos proveedores "
        "corren a la vez entre si",
    )

    p_preflight = sub.add_parser(
        "preflight",
        help="FP-014: valida backends con prompt NO trivial antes de un fanout",
    )
    p_preflight.add_argument("--profile", help="perfil concreto (default: todos)")
    p_preflight.add_argument(
        "--project-root",
        default=None,
        help="destino-rol donde registrar la fila de exploracion "
        "(default: AGENT_PROJECT_ROOT; sin ninguno no se registra)",
    )
    p_preflight.add_argument(
        "--backend-keys",
        help="lista separada por comas de backend_key a validar (ej. BA05,BA11,BA13)",
    )
    p_preflight.add_argument(
        "--ignore-quarantine",
        action="store_true",
        help="fuerza el intento aunque el perfil este en cuarentena "
        "vigente (mismo contrato que smoke --ignore-quarantine)",
    )
    p_preflight.add_argument(
        "--content-sample-file",
        help=(
            "ruta a un fichero con el bundle/contenido REAL que va a "
            "despacharse despues; el preflight usa un fragmento truncado de "
            "este fichero en vez del prompt sintetico (WOT-2026-068k-followup, "
            "propuesta D: el prompt sintetico no predice fallos con payload real)"
        ),
    )

    p_run = sub.add_parser("run", help="ejecuta un pipeline")
    p_run.add_argument("--pipeline", required=True)
    p_run.add_argument("--ticket", required=True)
    p_run.add_argument("--task-type", required=True)
    p_run.add_argument("--payload-file", required=True)
    p_run.add_argument(
        "--data-sensitivity",
        required=True,
        choices=["public", "private", "secret"],
    )
    p_run.add_argument("--context-kind", default="diff")
    p_run.add_argument("--max-rounds", type=int, default=None)
    p_run.add_argument("--project-root", required=True)
    p_run.add_argument(
        "--session-id",
        default=None,
        help="sesion scratch opcional (D5: legitimo correr fuera de una)",
    )

    p_loop = sub.add_parser(
        "loop-round",
        help="UNA ronda de un bucle de gobierno 1->9->2, registrada y atestiguable",
        description=(
            "UNA ronda de un bucle de gobierno, registrada en scorecard.jsonl. "
            "Salida: 0 la ronda aporto; 1 [BLOCKED] (rechazada antes de llamar); "
            "2 [ERROR]; 3 [NO-APORTA] la ronda corrio y se registro pero el "
            "transporte fallo o la respuesta vino vacia (WOT-2026-086d); "
            "4 [INVALID] la invocacion estaba mal (ValueError; WOT-2026-046d); "
            "5 [TIMEOUT] vencio --watchdog-s: se intenta matar el arbol del hijo "
            "y se registra el timeout (confirmacion del kill y dedupe segun las "
            "condiciones documentadas en la fila `timeout:`) (WOT-2026-152s-1), "
            "o vencio el timeout_s interno del backend (fila `timeout:`; "
            "WOT-2026-152s-2)."
        ),
    )
    p_loop.add_argument("--profile", required=True)
    p_loop.add_argument("--content-file", required=True)
    p_loop.add_argument("--ticket", required=True)
    p_loop.add_argument("--task-type", required=True)
    p_loop.add_argument("--rol", required=True, choices=["proposer", "challenger"])
    p_loop.add_argument(
        "--phase",
        required=True,
        choices=list(CANONICAL_PHASES),
        help=(
            "etapa canonica del ciclo (WOT-2026-055a); un valor fuera del enum "
            "FALLA con exit != 0. Valores: " + ", ".join(CANONICAL_PHASES)
        ),
    )
    p_loop.add_argument(
        "--loop-id", required=True, help="registro citable del bucle (Lxxxx)"
    )
    p_loop.add_argument(
        "--backend-key",
        required=True,
        help="clave del backend de ESTA ronda; la barrera cuenta claves DISTINTAS",
    )
    p_loop.add_argument(
        "--data-sensitivity",
        required=True,
        choices=["public", "private", "secret"],
    )
    p_loop.add_argument("--ronda", type=int, default=1)
    p_loop.add_argument("--context-kind", default="diff")
    p_loop.add_argument(
        "--repo-scope",
        choices=["destino", "motor"],
        default=None,
        help=(
            "override aditivo de ambito por ronda (WOT-2026-055l); gana al "
            "repo_scope del perfil, pierde ante repo_root del backend"
        ),
    )
    p_loop.add_argument(
        "--commit-sha",
        default=None,
        help="commit bajo review (WOT-2026-040b); OBLIGATORIO junto con "
        f"--challenge-nonce si el --task-type es de gobierno "
        f"{sorted(GOVERNANCE_TASK_TYPES)} (WOT-2026-066t)",
    )
    p_loop.add_argument(
        "--challenge-nonce",
        default=None,
        help="nonce emitido FUERA por `emit-nonce`, ANTES de esta ronda; "
        "OBLIGATORIO con --commit-sha para task_types de gobierno "
        "(WOT-2026-066t)",
    )
    p_loop.add_argument("--session-id", default=None)
    p_loop.add_argument(
        "--author-model",
        default=None,
        type=_backend_model_override,
        help="override backend|model que manda sobre FICHA_<ticket>.md (WOT-2026-200a)",
    )
    p_loop.add_argument(
        "--reviewer-model",
        default=None,
        type=_backend_model_override,
        help="override backend|model que manda sobre FICHA_<ticket>.md (WOT-2026-200a)",
    )
    p_loop.add_argument(
        "--watchdog-s",
        type=_positive_seconds,
        default=None,
        help="limite DURO por invocacion en segundos (WOT-2026-152s-1). Por "
        "defecto no hay (solo el timeout_s del backend). Con el, la ronda corre "
        "como proceso hijo; si vence se intenta matar su arbol de procesos y se "
        "registra el timeout en scorecard.jsonl (una fila `timeout:`; la "
        "confirmacion del kill y el dedupe, segun las condiciones documentadas) "
        "y sale con 5",
    )
    p_loop.add_argument("--project-root", required=True)
    p_loop.add_argument(
        "--motor-root", default=None, help="raiz alternativa del mismo repositorio"
    )
    p_loop.add_argument(
        "--peticion-usuario",
        default=None,
        help="messageId UUID36 de una peticion de usuario verificada para elevar nivel",
    )
    p_loop.add_argument("--peticion-store-path", type=Path, default=None)
    p_loop.add_argument("--peticion-anchor", default=None)
    p_loop.add_argument(
        "--no-substitute",
        action="store_true",
        help="no sustituir la lente fallida; el lanzador pasa el flag cuando el usuario nombra lentes",
    )

    p_adj = sub.add_parser("adjudicate", help="adjudicar outcome de una ronda")
    p_adj.add_argument("--ticket", required=True)
    p_adj.add_argument("--ronda", type=int, required=True)
    p_adj.add_argument("--rol", required=True, choices=["proposer", "challenger"])
    p_adj.add_argument("--outcome", required=True)
    p_adj.add_argument("--evidence", required=True)
    p_adj.add_argument(
        "--adjudicator-backend",
        required=True,
        help="identidad de quien adjudico (OBLIGATORIO, D4); veto humano usa 'human'",
    )
    p_adj.add_argument("--adjudicator-model", default=None)
    p_adj.add_argument("--finding-confirmed-by", default=None)
    p_adj.add_argument(
        "--session-id",
        default=None,
        help="sesion en la que se ADJUDICA (nunca la del source)",
    )
    p_adj.add_argument(
        "--supersede",
        action="store_true",
        help="veto humano: evento supersede (nunca mutacion de filas)",
    )
    p_adj.add_argument("--project-root", required=True)

    p_lead = sub.add_parser("leaders", help="regenerar backend_leaders.json")
    p_lead.add_argument("--project-root", required=True)

    p_status = sub.add_parser(
        "status",
        help="deriva backend_status.json desde las filas de exploracion "
        "(WOT-2026-055o): que backends estan vivos SIN correr smoke tests",
    )
    p_status.add_argument("--project-root", required=True)

    p_nonce = sub.add_parser(
        "emit-nonce",
        help="emitir un challenge_nonce ANTES de un fan-out de gobierno (WOT-2026-040b)",
    )
    p_nonce.add_argument("--commit-sha", required=True)
    p_nonce.add_argument("--loop-id", required=True, help="p.ej. L700 / L800")
    p_nonce.add_argument(
        "--issuer-role",
        default="orchestrator",
        help="rol que emite (NO cuenta como lente ejecutora para N)",
    )
    p_nonce.add_argument(
        "--issuer-backend-key",
        required=True,
        help="backend_key del emisor (excluido del recuento de N lentes distintas)",
    )
    p_nonce.add_argument(
        "--nonce",
        default=None,
        help="nonce explicito (default: aleatorio); util para tests reproducibles",
    )
    p_nonce.add_argument(
        "--allow-unregistered-reason",
        default=None,
        help="motivo no vacio para emitir un loop_id nuevo fuera del registro",
    )
    p_nonce.add_argument("--project-root", required=True)
    p_nonce.add_argument(
        "--motor-root", default=None, help="raiz alternativa del mismo repositorio"
    )

    p_quar = sub.add_parser(
        "quarantine",
        help="deriva backend_quarantine.json desde fallback_events.jsonl",
    )
    p_quar.add_argument(
        "--sync",
        action="store_true",
        required=True,
        help="regenera el artefacto (unico modo; derivado, nunca a mano)",
    )
    p_quar.add_argument("--project-root", required=True)

    p_usage = sub.add_parser(
        "usage",
        help="deriva nan_usage_quota.json desde GET /v1/usage (jerarquia de "
        "cuota nan_api, preferencia de orden, nunca gate duro)",
    )
    p_usage.add_argument(
        "--sync",
        action="store_true",
        required=True,
        help="regenera el artefacto (unico modo; derivado, nunca a mano)",
    )
    p_usage.add_argument(
        "--start-date",
        required=True,
        help="YYYY-MM-DD; el llamante decide la ventana (sin default: la "
        "ventana por defecto del endpoint mezcla ciclos de facturacion, "
        "ver PROPUESTA_jerarquia_cuota_modelos_nan_20261008.md seccion 4)",
    )
    p_usage.add_argument("--end-date", required=True, help="YYYY-MM-DD")
    p_usage.add_argument("--project-root", required=True)

    args = parser.parse_args(argv)
    config = load_motor_config()

    handlers = {
        "plan": _cmd_plan,
        "smoke": _cmd_smoke,
        "preflight": _cmd_preflight,
        "run": _cmd_run,
        "loop-round": _cmd_loop_round,
        "adjudicate": _cmd_adjudicate,
        "leaders": _cmd_leaders,
        "status": _cmd_status,
        "emit-nonce": _cmd_emit_nonce,
        "quarantine": _cmd_quarantine,
        "usage": _cmd_usage,
    }
    try:
        return handlers[args.command](args, config)
    except LevelGateError as exc:
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 2
    except DispatchBlockedError as exc:
        # Veto de politica: la barrera bloqueo A PROPOSITO. Conserva su
        # prefijo `[BLOCKED]` y su codigo de salida.
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        # WOT-2026-046d: entrada/argumento invalido (p.ej. --task-type
        # desconocido, un sha que no resuelve). NO es un veto de politica:
        # sale por una rama PROPIA, con prefijo `[INVALID]` y codigo propios,
        # para que "la barrera funciono" y "la invocacion estaba mal" no se
        # reporten igual.
        print(f"[INVALID] {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())


def _get_best_nan_for_task(
    task_type: str,
    *,
    config: dict,
    project_root: Path,
    transport=None,
) -> tuple[str, str] | tuple[None, None]:
    """Finds the best nan model for a given task_type based on backend_leaders.json.

    `backend_leaders.json` (escrito por `regenerate_leaders`) nunca lleva una
    clave `profile`: el lider se declara como `{"lider": {"backend", "model"}}`
    (ya filtrado por `LEADER_MIN_N`, o `"lider": None` con `nota` si n < umbral).
    Aqui se resuelve ese par `(backend, model)` al perfil `nan_api` vivo que lo
    sirve; si no hay match o no hay lider, cae a rotacion PONG-019o.

    Returns `(profile_name, selection)` con `selection` en
    `{"lider", "pong_rotacion"}` -- DoD (b) exige que el fallback sea
    EXPLICITO, no silencioso: el caller lo persiste en `fallback_events.jsonl`
    (Revisor N2, WOT-2026-034a) en vez de dejar la procedencia solo en este
    docstring. `(None, None)` si ni el lider ni la rotacion encuentran nada.
    """
    leaders_path = project_root / LEADERS_REL
    if leaders_path.exists():
        try:
            leaders = json.loads(leaders_path.read_text(encoding="utf-8"))
            entry = leaders.get("por_task_type", leaders).get(task_type)
            lider = entry.get("lider") if entry else None
            if lider:
                # Solo perfiles SELECCIONABLES: un nan_api legacy (orden del
                # usuario 2026-11-16) no se elige por si mismo, ni como lider.
                for name, prof in selectable_profiles(config).items():
                    if (
                        prof.get("backend") == "nan_api"
                        and prof.get("backend") == lider.get("backend")
                        and prof.get("model") == lider.get("model")
                    ):
                        return name, "lider"
        except Exception:  # noqa: S110 - JSON de leaders corrupto o ausente: caer a rotacion PONG, no es motivo de abortar
            pass

    nan_profiles = [
        name
        for name, prof in selectable_profiles(config).items()
        if prof.get("backend") == "nan_api"
    ]

    for name in nan_profiles:
        try:
            res = smoke_profile(
                name,
                config=config,
                transport=transport,
                project_root=project_root,
                nonce="PONG-019o",
                timeout=30,
            )
            if res.get("alive") and res.get("outcome") == "ok":
                return name, "pong_rotacion"
        except Exception:  # noqa: PERF203, S112 - rotacion PONG: un candidato caido no debe abortar el barrido de los demas
            continue

    return None, None


def _retry_with_nan_leader_fallback(
    failed_profile_name: str,
    content: str,
    *,
    config: dict,
    project_root: Path,
    ticket: str,
    task_type: str,
    rol: str,
    phase: str,
    loop_id: str,
    sensitivity: str,
    ronda: int,
    context_kind: str,
    transport,
    session_id: str | None,
    commit_sha: str | None,
    challenge_nonce: str | None,
    original_exc: Exception,
    failure_class: str,
    tried_profiles: frozenset[str],
    author_model: str | None = None,
    reviewer_model: str | None = None,
    repo_scope_override: str | None = None,
    motor_root: str | Path | None = None,
) -> str:
    """Specialized fallback for synthesis using the best nan model from leaders.json."""
    fallback_profile, fallback_selection = _get_best_nan_for_task(
        task_type,
        config=config,
        project_root=project_root,
        transport=transport,
    )

    if fallback_profile is None:
        raise original_exc from None

    fallback_profile_cfg = config["ensemble_profiles"][fallback_profile]
    fallback_backend_key = fallback_profile_cfg.get("backend_key")

    append_fallback_event(
        project_root,
        {
            "ts": _now_iso(),
            "ticket": ticket,
            "loop_id": loop_id,
            "phase": phase,
            "failed_profile": failed_profile_name,
            "failed_backend": config["ensemble_profiles"][failed_profile_name].get(
                "backend"
            ),
            "failure_class": failure_class,
            "failure_detail": f"synthesis_fallback_triggered: {type(original_exc).__name__}: {original_exc}"[
                :300
            ],
            "fallback_profile": fallback_profile,
            "fallback_backend": fallback_profile_cfg.get("backend"),
            "fallback_backend_key": fallback_backend_key,
            # DoD (b)/Revisor N2: procedencia EXPLICITA del fallback, nunca
            # solo implicita en el docstring -- "lider" (backend_leaders.json,
            # n>=LEADER_MIN_N) vs "pong_rotacion" (sin lider calificado).
            "selection": fallback_selection,
            "challenge_nonce": challenge_nonce,
        },
    )

    print(
        f"[fallback] '{failed_profile_name}' (synthesis) fallo ({failure_class}); "
        f"sustituido por '{fallback_profile}' (nan leader) via backend_leaders.json. "
        f"Evento registrado en {FALLBACK_EVENTS_REL}.",
        file=sys.stderr,
    )

    return run_loop_round(
        fallback_profile,
        content,
        config=config,
        project_root=project_root,
        ticket=ticket,
        task_type=task_type,
        rol=rol,
        phase=phase,
        loop_id=loop_id,
        backend_key=fallback_backend_key,
        sensitivity=sensitivity,
        ronda=ronda,
        context_kind=context_kind,
        transport=transport,
        session_id=session_id,
        commit_sha=commit_sha,
        challenge_nonce=challenge_nonce,
        author_model=author_model,
        reviewer_model=reviewer_model,
        repo_scope_override=repo_scope_override,
        motor_root=motor_root,
        _tried_profiles=tried_profiles,
    )
