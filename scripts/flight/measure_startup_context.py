#!/usr/bin/env python3
"""WOT-2026-192b: Medidor de arranque por rol (WARN, no gate).

Mide el contexto de arranque (startup context) agrupado por rol inferido
a partir de la ruta del worktree (-orquestadora-\\d -> CO, -implantador- -> IM,
-triaje- -> TRclaude, resto -> DESCONOCIDO).

Soporta 3 formatos de entrada en modo solo lectura:
- Claude JSONL (--claude-jsonl)
- Codex JSONL (--codex-jsonl)
- OpenCode SQLite (--opencode-db)
- Creditos NaN por dia, modelo, ficha y sesion (--nan-credits), con tarifas
  opcionales (--tarifas).

Dimensiones opcionales (WOT-2026-259c), aditivas y solo si se piden:
- --worktree: limita el universo a las sesiones de un worktree declarado.
- --entregas: manifiesto read-only; reparto por entrega cerrada y fase del IM.
- --por-backend: reparto por backend (nan, codex, claude, otro, desconocido).
- --herramienta-declarada: presencia por rol de un nombre o prefijo.
Sin ellas el informe es el de siempre. La seccion de caracteres por herramienta
sale ademas cuando alguna sesion trae registros api-request-shape.

Contrato de salida:
- rc=0: informe emitido con exito (incluyendo avisos WARN).
- rc=2: entrada totalmente ilegible, fichero inexistente, tarifas invalidas,
  --tarifas sin --nan-credits o combinacion incompatible con --nan-credits.
Sin gates numericos ni SLOs (WOT-2026-024t).
Pure ASCII encoding only.
"""

from __future__ import annotations

import argparse
import json
import math
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any


class StartupContextError(Exception):
    """Error fatal por entrada ilegible o invalida (rc=2)."""


COMPONENTS = ("sistema", "instrucciones", "memoria", "skills", "herramientas")
FRAC_ATRIB_MIN = 0.5
"""Umbral derivado del fixture sintetico completo: cubre al menos la mitad del total."""
IM_PHASES = ("A", "B", "C", "D")
"""Vocabulario de fases del IM que ya declara check_cell_conformance.py."""
DELIVERY_STATES = ("cerrada", "abierta")
DEFAULT_NAN_AGENTS_PATH = (
    Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
)
NAN_FICHA_RE = re.compile(r"WOT-\d{4}-\d{3}[a-z]{0,2}(?![a-z0-9])")


def normalize_worktree(value: str) -> str:
    """Normaliza la ruta absoluta de un worktree para compararla.

    Before: recibe una ruta declarada o registrada, con cualquier separador.
    During: exige que sea absoluta, unifica separadores y colapsa redundancias;
    las rutas con unidad de Windows se comparan sin distinguir mayusculas.
    After: devuelve la forma canonica o lanza ValueError si es relativa.
    """
    text = str(value).replace("\\", "/")
    has_drive = re.match(r"^[A-Za-z]:/", text) is not None
    if not (has_drive or text.startswith("/")):
        raise ValueError(f"worktree no es una ruta absoluta: {value!r}")
    normalized = posixpath.normpath(text)
    return normalized.casefold() if has_drive else normalized


def matches_worktree(directory: str, wanted: str) -> bool:
    """Indica si el directorio registrado de una sesion es el worktree pedido.

    Before: recibe el directorio de la sesion y un worktree ya normalizado.
    During: normaliza el directorio; uno vacio o relativo no puede demostrar
    que pertenece.
    After: devuelve True solo si ambas formas canonicas son iguales.
    """
    try:
        return normalize_worktree(directory) == wanted
    except ValueError:
        return False


def load_deliveries(path: Path) -> dict[str, tuple[str | None, str | None]]:
    """Lee el manifiesto declarado de entregas, sin escribirlo.

    Before: recibe un JSON {"entregas": [{"id", "estado": "cerrada"|"abierta",
    "sesiones": [{"id", "fase" opcional}]}]}.
    During: valida la forma, los estados y las fases; rechaza una entrega o una
    sesion declaradas dos veces, porque su atribucion seria ambigua.
    After: devuelve {id_de_sesion: (entrega_cerrada o None, fase o None)} o
    lanza ValueError.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"entregas invalido: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("entregas"), list):
        raise ValueError("entregas requiere la lista entregas")
    attribution: dict[str, tuple[str | None, str | None]] = {}
    seen: set[str] = set()
    for item in value["entregas"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not item["id"]
            or item.get("estado") not in DELIVERY_STATES
            or not isinstance(item.get("sesiones"), list)
        ):
            raise ValueError("entrega invalida")
        if item["id"] in seen:
            raise ValueError(f"entrega declarada dos veces: {item['id']}")
        seen.add(item["id"])
        label = item["id"] if item["estado"] == "cerrada" else None
        for session in item["sesiones"]:
            if (
                not isinstance(session, dict)
                or not isinstance(session.get("id"), str)
                or not session["id"]
            ):
                raise ValueError("sesion de entrega invalida")
            phase = session.get("fase")
            if phase is not None and phase not in IM_PHASES:
                raise ValueError(f"fase del IM invalida: {phase!r}")
            if session["id"] in attribution:
                raise ValueError(f"sesion declarada dos veces: {session['id']}")
            attribution[session["id"]] = (label, phase)
    return attribution


def classify_backend(model: object, provider: object = None) -> str:
    """Clasifica el backend con un conjunto cerrado de etiquetas.

    Before: recibe el modelo y, si el registro lo trae, el proveedor.
    During: el proveedor nan o el prefijo nan/ mandan sobre el nombre del
    modelo; despues se reconocen las familias codex y claude.
    After: devuelve nan, codex, claude, otro o desconocido; nunca devuelve el
    texto de entrada.
    """
    model_name = str(model or "").lower()
    provider_name = str(provider or "").lower()
    if provider_name == "nan" or model_name.startswith("nan/"):
        return "nan"
    if model_name.startswith("gpt-") or "codex" in model_name:
        return "codex"
    if model_name.startswith("claude-"):
        return "claude"
    if model_name in ("", "desconocido") and not provider_name:
        return "desconocido"
    return "otro"


@dataclass(frozen=True)
class ComponentMeasurement:
    """Representa una atribucion de caracteres y su campo de origen."""

    chars: int = 0
    origin: str = ""
    measured: bool = False

    @property
    def estimated_tokens(self) -> int | None:
        """Convierte caracteres a tokens o conserva NO MEDIDO."""
        if not self.measured:
            return None
        return math.ceil(self.chars / 4)


def _empty_component_profile(origin: str) -> dict[str, ComponentMeasurement]:
    """Crea un perfil con las cinco categorias explicitamente no medidas."""
    return {name: ComponentMeasurement(origin=origin) for name in COMPONENTS}


def _value_chars(value: object) -> int:
    """Cuenta caracteres de strings anidados sin serializar el envoltorio JSON."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_value_chars(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_value_chars(item) for item in value)
    return 0


def _measured(chars: int, origin: str) -> ComponentMeasurement:
    """Construye una medida incluso cuando el campo real tiene longitud cero."""
    return ComponentMeasurement(chars=chars, origin=origin, measured=True)


@dataclass(frozen=True)
class SessionStartup:
    session_id: str
    role: str
    directory: str
    timestamp: datetime
    input_tokens: int
    cache_creation: int
    cache_read: int
    component_profile: dict[str, ComponentMeasurement] = field(
        default_factory=lambda: _empty_component_profile("no medido")
    )
    backend: str = "desconocido"
    has_shape: bool = False
    tool_chars: dict[str, int] | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_creation + self.cache_read

    @property
    def attributed_tokens(self) -> int:
        """Suma solo categorias medidas, sin convertir NO MEDIDO en cero."""
        return sum(
            item.estimated_tokens or 0 for item in self.component_profile.values()
        )

    @property
    def remainder(self) -> int:
        """Devuelve el resto exacto, incluido un posible valor negativo."""
        return self.total_tokens - self.attributed_tokens

    @property
    def has_measured_components(self) -> bool:
        """Indica si al menos una categoria tiene medicion real."""
        return any(item.measured for item in self.component_profile.values())

    @property
    def meets_fraction_cota(self) -> bool:
        """Comprueba la fraccion minima atribuida sobre el total exacto."""
        return self.attributed_tokens >= FRAC_ATRIB_MIN * self.total_tokens


def classify_role(directory: str) -> str:
    """Clasifica el rol a partir de regex sobre la ruta del worktree."""
    normalized = directory.replace("\\", "/")
    if re.search(r"(?:^|[-_/])orquestadora-\d", normalized):
        return "CO"
    if re.search(r"(?:^|[-_/])implantador(?:[-_/]|\d|$)", normalized):
        return "IM"
    if re.search(r"(?:^|[-_/])triaje(?:[-_/]|$)", normalized):
        return "TRclaude"
    return "DESCONOCIDO"


def parse_timestamp(value: str | int | float | None) -> datetime:
    """Convierte un timestamp ISO o numerico a datetime UTC consciente de zona."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        # Si es timestamp en milisegundos
        if value > 1e11:
            value = value / 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str):
        clean = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(clean)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _extract_claude_usage(data: dict, path: Path) -> SessionStartup | None:
    """Extrae la sesion de arranque de una linea Claude si corresponde a un assistant con usage."""
    msg_type = data.get("type")
    msg_role = data.get("role")
    if msg_type != "assistant" and msg_role != "assistant":
        return None

    msg = data.get("message")
    usage = {}
    if isinstance(msg, dict):
        usage = msg.get("usage", {})
    if not usage and isinstance(data.get("usage"), dict):
        usage = data.get("usage", {})

    if not usage:
        return None

    input_tokens = int(usage.get("input_tokens", 0) or 0)
    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    cache_creation = int(usage.get("cache_creation_input_tokens", 0) or 0)

    # Si usage existe pero tiene todos los valores en 0, no es medicion valida
    if input_tokens == 0 and cache_read == 0 and cache_creation == 0:
        return None

    cwd = (
        data.get("cwd")
        or data.get("directory")
        or (msg.get("cwd") if isinstance(msg, dict) else None)
        or str(path.parent)
    )
    role = classify_role(cwd)
    ts = parse_timestamp(data.get("timestamp"))
    session_id = str(data.get("sessionId") or path.stem)

    return SessionStartup(
        session_id=session_id,
        role=role,
        directory=cwd,
        timestamp=ts,
        input_tokens=input_tokens,
        cache_creation=cache_creation,
        cache_read=cache_read,
        backend=classify_backend(msg.get("model") if isinstance(msg, dict) else None),
    )


def _parse_json_line(raw_line: str, line_no: int, path: Path) -> dict | None:
    """Decodifica una linea JSON capturando errores y emitiendo WARN."""
    raw = raw_line.strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        sys.stderr.write(f"WARN: Linea corrupta ignorada en {path}:{line_no}: {exc}\n")
        return None


def _claude_component_update(
    data: dict, component_chars: dict[str, int], component_origins: dict[str, str]
) -> None:
    """Atribuye un attachment Claude a su categoria canonica."""
    if data.get("type") != "attachment" or not isinstance(data.get("attachment"), dict):
        return
    attachment = data["attachment"]
    att_type = str(attachment.get("type", ""))
    mapping = {
        "prompt_snapshot": ("sistema", "systemPrompt", "prompt_snapshot.systemPrompt"),
        "instructions": ("instrucciones", "files", "instructions.files"),
        "hook_additional_context": (
            "memoria",
            "content",
            "hook_additional_context.content",
        ),
        "skill_listing": ("skills", "content", "skill_listing.content"),
        "deferred_tools_delta": (
            "herramientas",
            "addedLines",
            "deferred_tools_delta.addedLines",
        ),
        "agent_listing_delta": (
            "herramientas",
            "addedLines",
            "agent_listing_delta.addedLines",
        ),
        "mcp_instructions_delta": (
            "herramientas",
            "addedBlocks",
            "mcp_instructions_delta.addedBlocks",
        ),
    }
    spec = mapping.get(att_type)
    if spec is None:
        return
    key, field_name, origin = spec
    field_container = attachment.get(att_type)
    if not isinstance(field_container, dict):
        field_container = attachment
    component_chars[key] = component_chars.get(key, 0) + _value_chars(
        field_container.get(field_name)
    )
    component_origins[key] = origin


def _tool_definition_chars(shape: object) -> dict[str, int] | None:
    """Cuenta los caracteres de cada definicion de herramienta de una forma.

    Before: recibe el campo shape de un registro api-request-shape.
    During: toma los objetos de shape.tools con name de texto no vacio, tengan o
    no input_schema, y suma los que repiten nombre.
    After: devuelve {nombre: caracteres}, o None (NO MEDIDO) si no hay lista.
    """
    tools = shape.get("tools") if isinstance(shape, dict) else None
    if not isinstance(tools, list):
        return None
    sizes: dict[str, int] = {}
    for definition in tools:
        if not isinstance(definition, dict):
            continue
        name = definition.get("name")
        if isinstance(name, str) and name:
            size = len(json.dumps(definition, ensure_ascii=False))
            sizes[name] = sizes.get(name, 0) + size
    return sizes


def _startup_tool_chars(
    shapes: dict[str, object], requests: list[dict]
) -> dict[str, int] | None:
    """Mide la forma con que se hizo la primera peticion, sin alternativas.

    Before: recibe, en orden de linea y anteriores a la primera respuesta con
    usage, las formas por shapeHash (gana la ultima) y los api-request.
    During: manda el ultimo api-request por linea y solo su shapeHash.
    After: devuelve los caracteres por herramienta o None (NO MEDIDO) si falta
    la peticion, su shapeHash, la forma que case o su lista de herramientas.
    """
    if not requests:
        return None
    request_hash = requests[-1].get("shapeHash")
    if not isinstance(request_hash, str) or not request_hash:
        return None
    if request_hash not in shapes:
        return None
    return _tool_definition_chars(shapes[request_hash])


def parse_claude_jsonl(path: Path) -> list[SessionStartup]:  # noqa: C901
    """Parsea una transcripcion Claude JSONL extrayendo el arranque del primer assistant."""
    if not path.is_file():
        raise StartupContextError(f"Fichero Claude JSONL no existe o ilegible: {path}")

    sessions: list[SessionStartup] = []
    found_startup = False
    saw_assistant = False
    component_chars: dict[str, int] = {}
    component_origins: dict[str, str] = {}
    valid_lines = 0
    has_shape = False
    shapes: dict[str, object] = {}
    requests: list[dict] = []

    try:
        with open(path, encoding="utf-8") as f:
            for line_no, raw_line in enumerate(f, start=1):
                data = _parse_json_line(raw_line, line_no, path)
                if data is None:
                    continue
                valid_lines += 1

                if data.get("type") == "api-request-shape":
                    has_shape = True
                    if not found_startup and isinstance(data.get("shapeHash"), str):
                        shapes[data["shapeHash"]] = data.get("shape")
                elif data.get("type") == "api-request" and not found_startup:
                    requests.append(data)

                if not saw_assistant:
                    _claude_component_update(data, component_chars, component_origins)

                if data.get("type") == "assistant":
                    saw_assistant = True
                    if not found_startup:
                        startup = _extract_claude_usage(data, path)
                        if startup:
                            profile = _empty_component_profile(
                                "Claude attachment no medido"
                            )
                            for key, chars in component_chars.items():
                                profile[key] = _measured(chars, component_origins[key])
                            tool_chars = _startup_tool_chars(shapes, requests)
                            startup = SessionStartup(
                                **{
                                    **startup.__dict__,
                                    "component_profile": profile,
                                    "tool_chars": tool_chars,
                                }
                            )
                            sessions.append(startup)
                            found_startup = True

        if valid_lines == 0:
            raise StartupContextError(
                f"Fichero Claude JSONL sin lineas validas: {path}"
            )

        if not found_startup:
            sys.stderr.write(
                f"WARN: Sesion Claude sin medicion de usage en primer assistant: {path}\n"
            )

    except (OSError, UnicodeDecodeError) as exc:
        raise StartupContextError(f"Error al leer Claude JSONL {path}: {exc}") from exc

    # Any shape record counts for the section, even one after the first response.
    return [replace(session, has_shape=has_shape) for session in sessions]


def _extract_codex_token_count(
    payload: dict,
    cwd: str,
    default_ts: datetime | None,
    record_ts: str | None,
    session_id: str,
) -> SessionStartup | None:
    """Extrae SessionStartup de un payload token_count de Codex."""
    info = payload.get("info", {})
    if not isinstance(info, dict):
        return None

    usage = info.get("last_token_usage") or info.get("total_token_usage") or {}
    if not isinstance(usage, dict) or not usage:
        return None

    input_tokens = int(usage.get("input_tokens", 0) or 0)
    cache_read = int(
        usage.get("cached_input_tokens", 0)
        or usage.get("cache_read_input_tokens", 0)
        or usage.get("cache_read", 0)
        or 0
    )
    cache_creation = int(
        usage.get("cache_write_input_tokens", 0)
        or usage.get("cache_creation_input_tokens", 0)
        or usage.get("cache_creation", 0)
        or 0
    )

    if input_tokens == 0 and cache_read == 0 and cache_creation == 0:
        return None

    role = classify_role(cwd)
    ts = default_ts or parse_timestamp(record_ts)

    return SessionStartup(
        session_id=session_id,
        role=role,
        directory=cwd,
        timestamp=ts,
        input_tokens=input_tokens,
        cache_creation=cache_creation,
        cache_read=cache_read,
    )


def _update_codex_state(
    data: dict,
    cwd: str,
    session_id: str,
    session_ts: datetime | None,
    default_parent: str,
) -> tuple[str, str, datetime | None]:
    """Actualiza metadatos de sesion codex (cwd, id, timestamp)."""
    rec_type = data.get("type")
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return cwd, session_id, session_ts

    if rec_type == "session_meta":
        if payload.get("cwd"):
            cwd = payload.get("cwd")
        if payload.get("id") or payload.get("session_id"):
            session_id = str(payload.get("id") or payload.get("session_id"))
        if payload.get("timestamp"):
            session_ts = parse_timestamp(payload.get("timestamp"))
    elif rec_type == "turn_context" and payload.get("cwd") and cwd == default_parent:
        cwd = payload.get("cwd")

    return cwd, session_id, session_ts


def _codex_component_update(
    data: dict,
    profile: dict[str, ComponentMeasurement],
) -> bool:
    """Añade una unidad de arranque Codex y devuelve si es el primer assistant."""
    rec_type = data.get("type")
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return False
    if rec_type == "session_meta" and "base_instructions" in payload:
        profile["sistema"] = _measured(
            _value_chars(payload.get("base_instructions")),
            "session_meta.payload.base_instructions",
        )
    if rec_type != "response_item":
        return False
    item_type = payload.get("type")
    if item_type == "additional_tools":
        profile["herramientas"] = _measured(
            _value_chars(payload.get("content", payload)),
            "response_item.payload.type=additional_tools",
        )
    if item_type == "message":
        role = payload.get("role")
        if role == "developer":
            previous = profile["instrucciones"]
            chars = (previous.chars if previous.measured else 0) + _value_chars(
                payload.get("content")
            )
            profile["instrucciones"] = _measured(
                chars, "response_item.payload.message.role=developer"
            )
        return role == "assistant"
    return False


def _extract_codex_record_usage(data: dict) -> dict | None:
    """Obtiene total_token_usage del registro Codex de uso exacto."""
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return None
    if data.get("type") == "token_usage_record":
        info = payload.get("info")
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            return info["total_token_usage"]
    if data.get("type") == "event_msg" and payload.get("type") == "token_count":
        info = payload.get("info")
        if isinstance(info, dict):
            return info.get("last_token_usage") or info.get("total_token_usage")
    return None


def _codex_backend(data: dict, seen: dict[str, str]) -> str:
    """Acumula proveedor y modelo de un registro Codex y clasifica la sesion.

    Before: recibe un registro y lo ya visto de la misma sesion.
    During: conserva el primer model_provider y el primer model declarados.
    After: devuelve el backend; un rollout de Codex sin proveedor ajeno cuenta
    como codex aunque no declare modelo.
    """
    payload = data.get("payload")
    if data.get("type") in ("session_meta", "turn_context") and isinstance(
        payload, dict
    ):
        for key in ("model_provider", "model"):
            if payload.get(key):
                seen.setdefault(key, str(payload[key]))
    provider = seen.get("model_provider", "").lower()
    backend = classify_backend(seen.get("model"), provider)
    if backend in ("otro", "desconocido") and provider in ("", "openai"):
        return "codex"
    return backend


def parse_codex_jsonl(path: Path) -> list[SessionStartup]:  # noqa: C901
    """Parsea una sesion Codex JSONL extrayendo el primer token_count."""
    if not path.is_file():
        raise StartupContextError(f"Fichero Codex JSONL no existe o ilegible: {path}")

    sessions: list[SessionStartup] = []
    found_startup = False
    saw_assistant = False
    component_profile = _empty_component_profile("Codex registro no medido")
    valid_lines = 0
    cwd = str(path.parent)
    session_id = path.stem
    session_ts: datetime | None = None
    backend_seen: dict[str, str] = {}

    try:
        with open(path, encoding="utf-8") as f:
            for line_no, raw_line in enumerate(f, start=1):
                data = _parse_json_line(raw_line, line_no, path)
                if data is None:
                    continue
                valid_lines += 1

                cwd, session_id, session_ts = _update_codex_state(
                    data, cwd, session_id, session_ts, str(path.parent)
                )
                backend = _codex_backend(data, backend_seen)

                if not saw_assistant:
                    saw_assistant = _codex_component_update(data, component_profile)

                if not found_startup:
                    usage = _extract_codex_record_usage(data)
                    if usage:
                        payload = {"info": {"total_token_usage": usage}}
                        st = _extract_codex_token_count(
                            payload, cwd, session_ts, data.get("timestamp"), session_id
                        )
                        if st:
                            st = SessionStartup(
                                **{
                                    **st.__dict__,
                                    "component_profile": component_profile,
                                    "backend": backend,
                                }
                            )
                            sessions.append(st)
                            found_startup = True

        if valid_lines == 0:
            raise StartupContextError(f"Fichero Codex JSONL sin lineas validas: {path}")

        if not found_startup:
            sys.stderr.write(f"WARN: Sesion Codex sin evento token_count en {path}\n")

    except (OSError, UnicodeDecodeError) as exc:
        raise StartupContextError(f"Error al leer Codex JSONL {path}: {exc}") from exc

    return sessions


def _extract_opencode_tokens(
    m_data: str | dict,
    s_id: str,
    s_dir: str,
    s_role: str,
    default_ts: datetime,
    m_time: str | None,
) -> SessionStartup | None:
    """Extrae SessionStartup de un mensaje OpenCode si contiene tokens."""
    try:
        data = json.loads(m_data) if isinstance(m_data, str) else m_data
    except Exception as exc:
        sys.stderr.write(f"WARN: Mensaje corrupto en OpenCode session {s_id}: {exc}\n")
        return None

    if not isinstance(data, dict):
        return None

    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not tokens:
        return None

    input_tokens = int(tokens.get("input", 0) or 0)
    cache = tokens.get("cache")
    cache_read = 0
    cache_creation = 0
    if isinstance(cache, dict):
        cache_read = int(cache.get("read", 0) or 0)
        cache_creation = int(cache.get("write", 0) or 0)

    if input_tokens == 0 and cache_read == 0 and cache_creation == 0:
        return None

    msg_ts = parse_timestamp(m_time) if m_time else default_ts

    return SessionStartup(
        session_id=str(s_id),
        role=s_role,
        directory=s_dir,
        timestamp=msg_ts,
        input_tokens=input_tokens,
        cache_creation=cache_creation,
        cache_read=cache_read,
        component_profile=_empty_component_profile(
            "OpenCode DB: tablas instruction_* vacias"
        ),
        backend=classify_backend(data.get("modelID"), data.get("providerID")),
    )


def parse_opencode_db(uri_or_path: str) -> list[SessionStartup]:
    """Parsea una base de datos OpenCode SQLite en modo solo lectura."""
    clean_path = uri_or_path
    if clean_path.startswith("file:"):
        clean_path = clean_path[5:]
    if "?mode=" in clean_path:
        clean_path = clean_path.split("?mode=")[0]

    p = Path(clean_path)
    if not p.is_file():
        raise StartupContextError(f"Base de datos OpenCode no existe: {uri_or_path}")

    sessions: list[SessionStartup] = []
    try:
        conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
        cur = conn.cursor()

        cur.execute("SELECT id, directory, title, time_created FROM session")
        raw_sessions = cur.fetchall()

        for s_id, s_dir, _s_title, s_time in raw_sessions:
            s_dir = s_dir or ""
            role = classify_role(s_dir)
            ts = parse_timestamp(s_time)

            cur.execute(
                "SELECT time_created, data FROM message WHERE session_id = ? ORDER BY time_created ASC",
                (s_id,),
            )
            messages = cur.fetchall()
            found_startup = False

            for m_time, m_data in messages:
                if not m_data:
                    continue
                st = _extract_opencode_tokens(m_data, s_id, s_dir, role, ts, m_time)
                if st:
                    sessions.append(st)
                    found_startup = True
                    break

            if not found_startup:
                sys.stderr.write(
                    f"WARN: Sesion OpenCode {s_id} sin tokens en sus mensajes\n"
                )

        conn.close()

    except sqlite3.Error as exc:
        raise StartupContextError(
            f"Error SQLite en OpenCode {uri_or_path}: {exc}"
        ) from exc

    return sessions


@dataclass(frozen=True)
class NanCreditSession:
    """Representa una sesion NaN validada para el desglose de creditos.

    Before: recibe una fila de ``session`` ya normalizada, con sus tokens y
    fecha estrictamente validados.
    During: conserva solo los campos necesarios para sumar y presentar el
    registro, sin retener el titulo ni la columna ``cost``.
    After: ofrece una unidad inmutable para todas las agregaciones del modo
    ``--nan-credits``.
    """

    session_id: str
    directory: str
    timestamp: datetime
    model: str
    ficha: str
    input_tokens: int | float
    cache_read_tokens: int | float
    output_tokens: int | float
    creditos: float | None


def _opencode_read_path(uri_or_path: str) -> Path:
    """Normaliza una ruta o URI ``file:`` de OpenCode.

    Before: recibe la misma forma de ruta que acepta ``parse_opencode_db``.
    During: elimina el prefijo y los parametros de modo de lectura.
    After: devuelve la ruta local absoluta solo si el fichero existe.
    """
    clean_path = uri_or_path
    if clean_path.startswith("file:"):
        clean_path = clean_path[5:]
    if "?mode=" in clean_path:
        clean_path = clean_path.split("?mode=", 1)[0]
    path = Path(clean_path)
    if not path.is_file():
        raise StartupContextError(f"Base de datos OpenCode no existe: {uri_or_path}")
    return path


def _nan_timestamp(value: object) -> datetime:
    """Convierte una fecha de sesion sin aceptar el fallback de ``parse_timestamp``.

    Before: recibe un valor SQLite numerico o ISO 8601.
    During: distingue nulos, tipos no soportados y fechas invalidas antes de
    delegar la conversion UTC comun.
    After: devuelve un datetime UTC o lanza ``StartupContextError``.
    """
    if value is None or isinstance(value, bool):
        raise StartupContextError("time_created invalido en session")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise StartupContextError("time_created invalido en session")
    elif not isinstance(value, str) or not value.strip():
        raise StartupContextError("time_created invalido en session")
    if isinstance(value, str):
        clean = value.strip().replace("Z", "+00:00")
        try:
            datetime.fromisoformat(clean)
        except ValueError as exc:
            raise StartupContextError("time_created invalido en session") from exc
    try:
        parsed = parse_timestamp(value)  # parse_timestamp solo se usa tras validar.
    except (OverflowError, OSError, ValueError) as exc:
        raise StartupContextError("time_created invalido en session") from exc
    return parsed


def _nan_number(value: object, field_name: str) -> int | float:
    """Valida un contador de tokens nullable y no negativo.

    Before: recibe un valor de una de las cuatro columnas de tokens.
    During: convierte ``NULL`` en cero y rechaza booleanos, no numericos,
    infinitos y negativos.
    After: devuelve el contador numerico listo para la formula de creditos.
    """
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StartupContextError(f"{field_name} invalido en session")
    if not math.isfinite(float(value)) or value < 0:
        raise StartupContextError(f"{field_name} invalido en session")
    return value


def _nan_model(value: object) -> str | None:  # noqa: C901
    """Normaliza un modelo NaN y devuelve ``None`` para modelos ajenos.

    Before: recibe el texto SQLite del campo ``model``.
    During: decodifica JSON con ``id`` y ``providerID`` o acepta el atajo
    ``nan/<modelo>``; solo clasifica como NaN los proveedores y prefijos
    declarados.
    After: devuelve el identificador canonico ``nan/<id>`` o ``None`` si es
    legible pero no pertenece a NaN; los valores ilegibles lanzan un error.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("modelo ilegible")
    raw = value.strip()
    if raw.startswith(("nan/", "nan_api/")):
        model_id = raw.split("/", 1)[1]
        if not model_id:
            raise ValueError("modelo ilegible")
        return f"nan/{model_id}"
    json_candidate = raw[0] in '{["'
    if not json_candidate and "/" in raw:
        return None
    try:
        decoded: Any = json.loads(raw)
    except (json.JSONDecodeError, TypeError, RecursionError) as exc:
        if not json_candidate and "/" in raw:
            return None
        raise ValueError("modelo ilegible") from exc
    if not isinstance(decoded, dict):
        raise ValueError("modelo ilegible")
    model_id = decoded.get("id")
    provider = decoded.get("providerID")
    if not isinstance(model_id, str) or not model_id:
        raise ValueError("modelo ilegible")
    if model_id.startswith("nan/"):
        return f"nan/{model_id[4:]}"
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("modelo ilegible")
    if provider in {"nan", "nan_api"} or model_id.startswith("nan/"):
        return model_id if model_id.startswith("nan/") else f"nan/{model_id}"
    return None


def _nan_ficha(title: object) -> str:
    """Extrae una ficha solo cuando el titulo contiene un unico id distinto.

    Before: recibe el titulo de ``session`` sin exponerlo en la salida.
    During: busca ids completos sin recortar ids mas largos, incluso junto a
    guiones bajos o mayusculas, y elimina repeticiones.
    After: devuelve el unico id o ``SIN_FICHA``.
    """
    if not isinstance(title, str):
        return "SIN_FICHA"
    ids = sorted(set(NAN_FICHA_RE.findall(title)))
    return ids[0] if len(ids) == 1 else "SIN_FICHA"


def _nan_rate(
    values: object, message: str = "tarifa invalida"
) -> tuple[float, float, float]:
    """Valida una tarifa comun a las tablas por defecto y explicita.

    Before: recibe una secuencia de tres tarifas numericas.
    During: rechaza booleanos, textos, NaN, infinitos, negativos y formas no
    ternarias.
    After: devuelve (input, cache_read, output) como floats finitos.
    """
    if not isinstance(values, tuple) or len(values) != 3:
        raise StartupContextError(message)
    if any(
        isinstance(item, bool)
        or not isinstance(item, (int, float))
        or not math.isfinite(float(item))
        or item < 0
        for item in values
    ):
        raise StartupContextError(message)
    return tuple(float(item) for item in values)


def _nan_default_rates() -> dict[str, tuple[float, float, float]]:  # noqa: C901
    """Carga las tarifas NaN por defecto desde el registro del motor.

    Before: abre el ``agents.json`` situado junto al motor.
    During: recorre ``precios`` en orden, conserva la ultima clave para cada
    modelo NaN y aplica despues los modelos gratuitos declarados.
    After: devuelve una tabla canonica de (input, cache_read, output).
    """
    try:
        data = json.loads(DEFAULT_NAN_AGENTS_PATH.read_text(encoding="utf-8"))
        registry = data["ensemble_registry"]
        prices = registry["precios"]
        backend_keys = registry["backend_keys"]
        budget = registry.get("presupuesto_nan", {})
    except (OSError, UnicodeError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise StartupContextError(f"agents.json ilegible: {exc}") from exc
    if not isinstance(prices, dict) or not isinstance(backend_keys, dict):
        raise StartupContextError("agents.json invalido")
    rates: dict[str, tuple[float, float, float]] = {}
    for key, info in prices.items():
        if not isinstance(info, dict) or "precio_por_m_creditos" not in info:
            continue
        price = info["precio_por_m_creditos"]
        backend = backend_keys.get(key)
        if not isinstance(price, dict) or not isinstance(backend, dict):
            continue
        model = backend.get("model")
        if not isinstance(model, str) or not model.startswith("nan/"):
            continue
        try:
            values = (
                price["entrada_sin_cache"],
                price["cache"],
                price["salida"],
            )
        except KeyError as exc:
            raise StartupContextError("tarifa por defecto invalida") from exc
        rates[model] = _nan_rate(values, "tarifa por defecto invalida")
    free = budget.get("modelos_gratuitos_declarados", [])
    if not isinstance(free, list):
        raise StartupContextError("modelos_gratuitos_declarados invalido")
    for model in free:
        if isinstance(model, str) and model.startswith("nan/"):
            rates[model] = (0.0, 0.0, 0.0)
    return rates


def _nan_custom_rates(path: str) -> dict[str, tuple[float, float, float]]:
    """Lee y valida una tabla de tarifas que sustituye la tabla por defecto.

    Before: recibe la ruta de un JSON con un mapa de modelos NaN.
    During: exige exactamente los tres campos numericos finitos y no negativos.
    After: devuelve la tabla validada o lanza ``StartupContextError``.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StartupContextError(f"tarifas ilegibles: {exc}") from exc
    if not isinstance(data, dict):
        raise StartupContextError("tarifas invalidas")
    result: dict[str, tuple[float, float, float]] = {}
    for model, value in data.items():
        if not isinstance(model, str) or not isinstance(value, dict):
            raise StartupContextError("tarifas invalidas")
        if set(value) != {"input", "cache_read", "output"}:
            raise StartupContextError("tarifa invalida")
        values = tuple(value[name] for name in ("input", "cache_read", "output"))
        result[model] = _nan_rate(values)
    return result


def _nan_credit_sum(items: list[NanCreditSession]) -> float | None:
    """Suma con ``math.fsum`` los creditos tarifados de un grupo.

    Before: recibe un grupo de sesiones ya clasificado.
    During: ignora sesiones sin tarifa y evita convertir un grupo totalmente
    no tarifado en cero.
    After: devuelve ``None`` si el grupo no tiene tarifa, o la suma exacta de
    los valores disponibles; un grupo vacio devuelve ``0.0``.
    """
    if not items:
        return 0.0
    values = [item.creditos for item in items if item.creditos is not None]
    return math.fsum(values) if values else None


def _nan_session_dict(item: NanCreditSession) -> dict[str, object]:
    """Serializa una sesion NaN sin incluir titulo ni columnas ajenas."""
    return {
        "session_id": item.session_id,
        "directory": item.directory,
        "time_created": item.timestamp.isoformat(),
        "dia": item.timestamp.date().isoformat(),
        "modelo": item.model,
        "ficha": item.ficha,
        "tokens": {
            "input": item.input_tokens,
            "cache_read": item.cache_read_tokens,
            "output": item.output_tokens,
        },
        "creditos": item.creditos,
        "motivo": None if item.creditos is not None else "sin_tarifa",
    }


def _nan_row_to_session(
    row: tuple[object, ...],
    rates: dict[str, tuple[float, float, float]],
    wanted: str | None,
) -> tuple[NanCreditSession | None, str | None]:
    """Convierte una fila NaN o devuelve el motivo de descarte.

    Before: recibe una fila con las nueve columnas seleccionadas, tarifas y
    worktree ya normalizado.
    During: descarta primero modelos ajenos, aplica worktree, valida tokens,
    omite sumas cero, cuenta modelos ilegibles y solo despues valida la fecha.
    After: devuelve (sesion, None), (None, "modelo-ilegible") o una fila fuera.
    """
    session_id, directory, title, created, raw_model, *token_values = row
    try:
        model = _nan_model(raw_model)
    except ValueError:
        model = ""
    if model is None:
        return None, None
    directory = directory or ""
    if wanted is not None and not matches_worktree(str(directory), wanted):
        return None, None
    numbers = [
        _nan_number(value, name)
        for value, name in zip(
            token_values,
            ("tokens_input", "tokens_cache_read", "tokens_output", "tokens_reasoning"),
            strict=True,
        )
    ]
    input_tokens, cache_read, output, reasoning = numbers
    output_tokens = output + reasoning
    total_tokens = input_tokens + cache_read + output_tokens
    if total_tokens == 0:
        return None, None
    if model == "":
        return None, "modelo-ilegible"
    timestamp = _nan_timestamp(created)
    rate = rates.get(model)
    creditos = (
        (input_tokens * rate[0] + cache_read * rate[1] + output_tokens * rate[2])
        / 1000000.0
        if rate is not None
        else None
    )
    return (
        NanCreditSession(
            session_id=str(session_id),
            directory=str(directory),
            timestamp=timestamp,
            model=model,
            ficha=_nan_ficha(title),
            input_tokens=input_tokens,
            cache_read_tokens=cache_read,
            output_tokens=output_tokens,
            creditos=creditos,
        ),
        None,
    )


def _nan_read_db(
    uri: str,
    rates: dict[str, tuple[float, float, float]],
    wanted: str | None,
) -> tuple[list[NanCreditSession], int]:
    """Lee una base NaN y devuelve sus filas aceptadas y avisos de modelo.

    Before: recibe una ruta o URI, tarifas validadas y worktree normalizado.
    During: abre el fichero en modo read-only, comprueba el esquema y convierte
    cada fila mediante ``_nan_row_to_session``.
    After: devuelve (sesiones, numero_de_modelos_ilegibles) o lanza rc 2.
    """
    path = _opencode_read_path(uri)
    required = {
        "id",
        "directory",
        "title",
        "time_created",
        "model",
        "tokens_input",
        "tokens_cache_read",
        "tokens_output",
        "tokens_reasoning",
    }
    conn = None
    sessions: list[NanCreditSession] = []
    unreadable_models = 0
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        columns = {
            row[1] for row in conn.execute('PRAGMA table_info("session")').fetchall()
        }
        if not required.issubset(columns):
            raise StartupContextError("session no contiene las columnas requeridas")
        query = (
            "SELECT id, directory, title, time_created, model, "
            "tokens_input, tokens_cache_read, tokens_output, tokens_reasoning "
            'FROM "session"'
        )
        for row in conn.execute(query):
            item, reason = _nan_row_to_session(row, rates, wanted)
            if reason == "modelo-ilegible":
                unreadable_models += 1
            if item is not None:
                sessions.append(item)
    except sqlite3.Error as exc:
        raise StartupContextError(f"Error SQLite en OpenCode {uri}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    return sessions, unreadable_models


def measure_nan_credits(
    opencode_paths: list[str],
    worktree: str | None = None,
    tariffs_path: str | None = None,
) -> dict[str, object]:
    """Mide creditos NaN por dia, modelo, ficha y sesion.

    Before: recibe bases OpenCode, un worktree opcional y una tabla de tarifas.
    During: lee solo ``session`` en modo SQLite de solo lectura, valida fecha,
    modelo y cuatro contadores, y calcula ``tokens.output`` como
    ``tokens_output + tokens_reasoning`` para permitir rehacer creditos con
    los tres numeros publicados.
    After: devuelve un JSON determinista con sumas ``math.fsum`` y sin titulo;
    ``completo`` es falso si falta una tarifa o hubo sesiones NaN ilegibles.
    """
    if not opencode_paths:
        raise StartupContextError("--nan-credits requiere --opencode-db")
    try:
        wanted = None if worktree is None else normalize_worktree(worktree)
    except ValueError as exc:
        raise StartupContextError(str(exc)) from exc
    rates = (
        _nan_custom_rates(tariffs_path)
        if tariffs_path is not None
        else _nan_default_rates()
    )
    rows: dict[str, NanCreditSession] = {}
    unreadable_models = 0
    for uri in opencode_paths:
        read_sessions, unreadable = _nan_read_db(uri, rates, wanted)
        unreadable_models += unreadable
        for item in read_sessions:
            item_total = item.input_tokens + item.cache_read_tokens + item.output_tokens
            previous = rows.get(item.session_id)
            previous_total = (
                previous.input_tokens
                + previous.cache_read_tokens
                + previous.output_tokens
                if previous is not None
                else -1
            )
            if item_total > previous_total:
                rows[item.session_id] = item
    sessions = sorted(rows.values(), key=lambda item: (item.timestamp, item.session_id))
    if unreadable_models:
        sys.stderr.write(
            f"WARN: {unreadable_models} sesiones con tokens y modelo ilegible "
            "no se cuentan; completo=false\n"
        )
    by_day: dict[str, list[NanCreditSession]] = {}
    by_model: dict[str, list[NanCreditSession]] = {}
    by_ficha: dict[str, list[NanCreditSession]] = {}
    for item in sessions:
        by_day.setdefault(item.timestamp.date().isoformat(), []).append(item)
        by_model.setdefault(item.model, []).append(item)
        by_ficha.setdefault(item.ficha, []).append(item)
    priced = [item for item in sessions if item.creditos is not None]
    with_ficha = [item for item in sessions if item.ficha != "SIN_FICHA"]
    return {
        "creditos_nan_total": _nan_credit_sum(sessions),
        "completo": not unreadable_models and len(priced) == len(sessions),
        "creditos_nan_por_dia": {
            key: _nan_credit_sum(by_day[key]) for key in sorted(by_day)
        },
        "por_modelo": {key: _nan_credit_sum(by_model[key]) for key in sorted(by_model)},
        "por_ficha": {key: _nan_credit_sum(by_ficha[key]) for key in sorted(by_ficha)},
        "por_sesion": [_nan_session_dict(item) for item in sessions],
        "faltan_tarifas": sorted(
            {item.model for item in sessions if item.creditos is None}
        ),
        "cobertura_fichas": {
            "sesiones_con_ficha": len(with_ficha),
            "sesiones_nan": len(sessions),
            "creditos_con_ficha": _nan_credit_sum(with_ficha),
        },
    }


def get_current_head() -> str:
    """Obtiene el HEAD commit de git o fallback a 'desconocido'."""
    git_bin = shutil.which("git") or "git"
    try:
        res = subprocess.check_output(  # noqa: S603
            [git_bin, "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
        return res.strip()
    except Exception:
        return "desconocido"


def format_table(sessions: list[SessionStartup], head: str | None = None) -> str:
    """Construye la tabla markdown por rol con mediana, cache separado, ventana y N."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    current_head = head or get_current_head()

    lines = [
        "# Medicion de contexto de arranque por rol (WOT-2026-192b)",
        f"Fecha: {now_str}",
        f"HEAD: {current_head}",
        "",
        "| Rol | Mediana | Input | Cache Creation | Cache Read | Ventana | N |",
        "|---|---|---|---|---|---|---|",
    ]

    for role, role_sessions in _by_role(sessions):
        lines.append(_stats_row(role, role_sessions))

    lines.append("")
    return "\n".join(lines)


def _by_role(sessions: list[SessionStartup]) -> list[tuple[str, list[SessionStartup]]]:
    """Agrupa las sesiones por rol en el orden de la tabla por rol.

    Before: recibe las sesiones medidas.
    During: agrupa y ordena CO, IM, TRclaude, DESCONOCIDO y despues el resto.
    After: devuelve los pares (rol, sesiones).
    """
    by_role: dict[str, list[SessionStartup]] = {}
    for s in sessions:
        by_role.setdefault(s.role, []).append(s)

    known_order = ["CO", "IM", "TRclaude", "DESCONOCIDO"]
    return sorted(
        by_role.items(),
        key=lambda item: known_order.index(item[0]) if item[0] in known_order else 99,
    )


def normalize_declared_tools(names: list[str]) -> list[str]:
    """Valida los nombres de herramienta declarados.

    Before: recibe nombres exactos o prefijos con un unico * final.
    During: rechaza el nombre vacio, el * solo y cualquier * que no sea final.
    After: devuelve los nombres ordenados y sin repetidos o lanza ValueError.
    """
    for name in names:
        stem = name[:-1] if name.endswith("*") else name
        if not stem or "*" in stem:
            raise ValueError(f"herramienta declarada invalida: {name!r}")
    return sorted(set(names))


def _declared_tool_present(declared: str, tools: dict[str, int]) -> bool:
    """Indica si la forma medida trae el nombre o el prefijo declarado.

    Before: recibe un nombre ya validado y las herramientas de una sesion.
    During: con * final compara el prefijo; sin el, el nombre entero.
    After: devuelve True si alguna herramienta casa.
    """
    if declared.endswith("*"):
        return any(name.startswith(declared[:-1]) for name in tools)
    return declared in tools


def format_tool_breakdown(sessions: list[SessionStartup], declared: list[str]) -> str:
    """Emite el arranque por herramienta y la presencia de las declaradas.

    Before: recibe las sesiones medidas y los nombres declarados ya validados.
    During: por rol cuenta sesiones medidas y NO MEDIDO, suma caracteres por
    herramienta y clasifica cada declarada en presente, ausente o NO MEDIDO.
    After: devuelve la seccion markdown; no modifica ninguna otra medicion.
    """
    summary = [
        "",
        "## Arranque por herramienta",
        "Caracteres de la definicion guardada en la forma de la primera peticion "
        "(no son tokens).",
        "",
        "| Rol | Sesiones medidas | Sesiones NO MEDIDO |",
        "|---|---:|---:|",
    ]
    detail = [
        "",
        "| Rol | Herramienta | Caracteres | Sesiones |",
        "|---|---|---:|---:|",
    ]
    presence = [
        "",
        "| Rol | Declarada | Presente | Ausente | NO MEDIDO |",
        "|---|---|---:|---:|---:|",
    ]
    for role, role_sessions in _by_role(sessions):
        measured = [s.tool_chars for s in role_sessions if s.tool_chars is not None]
        unmeasured = len(role_sessions) - len(measured)
        summary.append(f"| {role} | {len(measured)} | {unmeasured} |")
        for name in sorted({name for tools in measured for name in tools}):
            sizes = [tools[name] for tools in measured if name in tools]
            detail.append(f"| {role} | {name} | {sum(sizes)} | {len(sizes)} |")
        for wanted in declared:
            present = sum(_declared_tool_present(wanted, tools) for tools in measured)
            absent = len(measured) - present
            presence.append(
                f"| {role} | {wanted} | {present} | {absent} | {unmeasured} |"
            )
    lines = summary + detail + (presence if declared else []) + [""]
    return "\n".join(lines)


def _stats_row(label: str, group: list[SessionStartup]) -> str:
    """Construye la fila de medianas, ventana y N de un grupo de sesiones.

    Before: recibe una etiqueta y al menos una sesion.
    During: calcula las medianas de total y componentes de uso y el rango de
    fechas.
    After: devuelve la fila markdown, igual para rol y para grupos declarados.
    """
    med_total = round(median(s.total_tokens for s in group))
    med_input = round(median(s.input_tokens for s in group))
    med_creation = round(median(s.cache_creation for s in group))
    med_read = round(median(s.cache_read for s in group))

    dates = [s.timestamp for s in group]
    min_date = min(dates).strftime("%Y-%m-%dT%H:%M:%SZ")
    max_date = max(dates).strftime("%Y-%m-%dT%H:%M:%SZ")
    ventana = f"{min_date} .. {max_date}"

    return f"| {label} | {med_total} | {med_input} | {med_creation} | {med_read} | {ventana} | {len(group)} |"


def format_group_table(
    title: str, column: str, keyed: list[tuple[str | None, SessionStartup]]
) -> str:
    """Emite el reparto por una dimension declarada.

    Before: recibe pares (clave, sesion); la clave None no pertenece a ningun
    grupo.
    During: agrupa por clave y ordena las claves.
    After: devuelve la seccion markdown con las columnas de la tabla por rol.
    """
    groups: dict[str, list[SessionStartup]] = {}
    for key, session in keyed:
        if key is not None:
            groups.setdefault(key, []).append(session)
    lines = [
        "",
        f"## {title}",
        "",
        f"| {column} | Mediana | Input | Cache Creation | Cache Read | Ventana | N |",
        "|---|---|---|---|---|---|---|",
    ]
    lines.extend(_stats_row(key, groups[key]) for key in sorted(groups))
    lines.append("")
    return "\n".join(lines)


def format_component_profile(sessions: list[SessionStartup]) -> str:
    """Emite el perfil por rol con medicion, ausencia y resto exacto."""
    lines = [
        "## Perfil de lanzamiento por rol",
        "Unidad: total_tokens; estimacion de categorias: ceil(chars/4).",
        "Estadistico: suma sobre la poblacion medida.",
        'Las categorias "instrucciones" y "memoria" siguen la frontera del registro (puede haber memoria dentro de instrucciones o de mensajes developer).',
        "",
        "| Rol | Categoria | Tokens estimados | Sesiones medidas | Sesiones NO MEDIDO | Origen |",
        "|---|---|---:|---:|---:|---|",
    ]
    by_role: dict[str, list[SessionStartup]] = {}
    for session in sessions:
        by_role.setdefault(session.role, []).append(session)
    for role in sorted(by_role):
        role_sessions = by_role[role]
        measured_population = [s for s in role_sessions if s.has_measured_components]
        unprofiled = [s for s in role_sessions if not s.has_measured_components]
        for component in COMPONENTS:
            measurements = [
                s.component_profile.get(
                    component, ComponentMeasurement(origin="no medido")
                )
                for s in role_sessions
            ]
            measured = [item for item in measurements if item.measured]
            no_measured = len(measurements) - len(measured)
            value = sum(item.estimated_tokens or 0 for item in measured)
            origins = sorted({item.origin for item in measurements if item.origin})
            lines.append(
                f"| {role} | {component} | {value if measured else 'NO MEDIDO'} | {len(measured)} | {no_measured} | {'; '.join(origins) or 'NO MEDIDO'} |"
            )
        total = sum(s.total_tokens for s in measured_population)
        attributed = sum(s.attributed_tokens for s in measured_population)
        remainder = total - attributed
        markers = []
        if remainder < 0:
            markers.append("NEGATIVO")
        if any(not s.meets_fraction_cota for s in measured_population):
            markers.append("COTA_VIOLADA")
        marker = f" ({'; '.join(markers)})" if markers else ""
        lines.append(
            f"| {role} | resto | {remainder}{marker} | {len(measured_population)} | - | total exacto - suma estimada |"
        )
        if unprofiled:
            lines.append(
                f"| {role} | sin perfil | {len(unprofiled)} | - | - | total exacto excluido del resto |"
            )
    lines.extend(
        [
            "",
            "Cota declarada del resto: por sesion es total_tokens - suma de categorias medidas; puede ser negativo y se conserva visible.",
            "",
        ]
    )
    return "\n".join(lines)


def measure_startup(
    claude_paths: list[str] | None = None,
    codex_paths: list[str] | None = None,
    opencode_paths: list[str] | None = None,
    worktree: str | None = None,
    entregas: str | None = None,
    por_backend: bool = False,
    herramientas: list[str] | None = None,
) -> tuple[int, str]:
    """Mide arranque sobre las fuentes provistas. Devuelve (rc, salida_markdown).

    Before: recibe las fuentes y, opcionales, un worktree absoluto, la ruta del
    manifiesto de entregas, la peticion del reparto por backend y las
    herramientas declaradas.
    During: valida lo declarado antes de leer nada, mide, filtra por worktree y
    anade las secciones pedidas detras del informe de siempre.
    After: devuelve el informe; lanza StartupContextError ante entrada invalida.
    """
    claude_paths = claude_paths or []
    codex_paths = codex_paths or []
    opencode_paths = opencode_paths or []
    try:
        wanted = None if worktree is None else normalize_worktree(worktree)
        attribution = None if entregas is None else load_deliveries(Path(entregas))
        declared_tools = normalize_declared_tools(herramientas or [])
    except ValueError as exc:
        raise StartupContextError(str(exc)) from exc

    if not claude_paths and not codex_paths and not opencode_paths:
        sys.stderr.write("WARN: No se especificaron fuentes de entrada.\n")
        return 0, format_table([])

    all_sessions: list[SessionStartup] = []

    for cp in claude_paths:
        p = Path(cp)
        sessions = parse_claude_jsonl(p)
        all_sessions.extend(sessions)

    for cx in codex_paths:
        p = Path(cx)
        sessions = parse_codex_jsonl(p)
        all_sessions.extend(sessions)

    for oc in opencode_paths:
        sessions = parse_opencode_db(oc)
        all_sessions.extend(sessions)

    if wanted is not None:
        all_sessions = [
            s for s in all_sessions if matches_worktree(s.directory, wanted)
        ]

    table_md = format_table(all_sessions)
    report = table_md + format_component_profile(all_sessions)
    if declared_tools or any(s.has_shape for s in all_sessions):
        report += format_tool_breakdown(all_sessions, declared_tools)
    if attribution is not None:
        declared = [
            (attribution.get(s.session_id, (None, None)), s) for s in all_sessions
        ]
        report += format_group_table(
            "Reparto por entrega cerrada",
            "Entrega",
            [(keys[0], s) for keys, s in declared],
        )
        report += format_group_table(
            "Reparto por fase del IM",
            "Fase",
            [(keys[1], s) for keys, s in declared],
        )
    if por_backend:
        report += format_group_table(
            "Reparto por backend", "Backend", [(s.backend, s) for s in all_sessions]
        )
    return 0, report


def main(argv: list[str] | None = None) -> int:
    """Punto de entrada CLI del medidor de arranque."""
    parser = argparse.ArgumentParser(
        description="Medidor de contexto de arranque por rol (WOT-2026-192b)"
    )
    parser.add_argument(
        "--claude-jsonl",
        action="append",
        default=[],
        help="Ruta a fichero de transcripcion Claude JSONL (repetible)",
    )
    parser.add_argument(
        "--codex-jsonl",
        action="append",
        default=[],
        help="Ruta a fichero de sesion Codex JSONL (repetible)",
    )
    parser.add_argument(
        "--opencode-db",
        action="append",
        default=[],
        help="Ruta o URI a base de datos OpenCode SQLite (repetible)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Ruta opcional para guardar el informe emitido",
    )
    parser.add_argument(
        "--worktree",
        default=None,
        help="Ruta absoluta del worktree al que limitar las sesiones",
    )
    parser.add_argument(
        "--entregas",
        default=None,
        help="Manifiesto JSON de entregas: reparto por entrega cerrada y fase",
    )
    parser.add_argument(
        "--por-backend",
        action="store_true",
        help="Anade el reparto por backend",
    )
    parser.add_argument(
        "--herramienta-declarada",
        action="append",
        default=[],
        help="Nombre, o prefijo con * final, cuya presencia informar (repetible)",
    )
    parser.add_argument(
        "--nan-credits",
        action="store_true",
        help="Emite el desglose JSON de creditos NaN por sesion",
    )
    parser.add_argument(
        "--tarifas",
        default=None,
        help="JSON de tarifas NaN que sustituye la tabla por defecto",
    )

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code != 0 else 0

    try:
        if args.tarifas is not None and not args.nan_credits:
            raise StartupContextError("--tarifas requiere --nan-credits")
        if args.nan_credits:
            if (
                args.claude_jsonl
                or args.codex_jsonl
                or args.entregas is not None
                or args.por_backend
                or args.herramienta_declarada
            ):
                raise StartupContextError(
                    "--nan-credits no se puede combinar con otras fuentes o dimensiones"
                )
            report = measure_nan_credits(
                args.opencode_db,
                worktree=args.worktree,
                tariffs_path=args.tarifas,
            )
            rc, out_text = (
                0,
                json.dumps(report, ensure_ascii=True, sort_keys=False) + "\n",
            )
        else:
            rc, out_text = measure_startup(
                claude_paths=args.claude_jsonl,
                codex_paths=args.codex_jsonl,
                opencode_paths=args.opencode_db,
                worktree=args.worktree,
                entregas=args.entregas,
                por_backend=args.por_backend,
                herramientas=args.herramienta_declarada,
            )
    except StartupContextError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"ERROR inesperado: {exc}\n")
        return 2

    if args.output:
        try:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(out_text, encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"ERROR al escribir salida en {args.output}: {exc}\n")
            return 2

    sys.stdout.write(out_text)
    return rc


if __name__ == "__main__":
    sys.exit(main())
