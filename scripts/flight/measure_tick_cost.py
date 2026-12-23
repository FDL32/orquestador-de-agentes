"""Before: provide a read-only CLI for measuring Claude transcript pulses.

During: parse only user, assistant, and system records, calculate pulse costs,
inventory the supplied heartbeat text, or compare two measurement artifacts.
Inventory historical blocks start at each ``[HISTORICO]`` marker and end at the
next marker; the last one ends at its line end. References and protocol names
are classified only outside those spans. ``resto`` is the byte complement of
the three classified unions.

After: write exactly one new JSON artifact requested by ``--out`` and return
zero, or fail closed with return code two.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import statistics
import sys
from pathlib import Path
from typing import Any


_thread_id_path = Path(__file__).resolve().with_name("thread_id.py").resolve()
_thread_id_name = "_flt_measure_thread_id_" + str(_thread_id_path).replace(
    "\\", "_"
).replace(":", "_")
_thread_id_spec = importlib.util.spec_from_file_location(
    _thread_id_name, _thread_id_path
)
if _thread_id_spec is None or _thread_id_spec.loader is None:
    raise ImportError("no se pudo cargar thread_id.py")
_thread_id_module = importlib.util.module_from_spec(_thread_id_spec)
try:
    _thread_id_spec.loader.exec_module(_thread_id_module)
    THREAD_ID_PATTERN = _thread_id_module.THREAD_ID_PATTERN
except Exception as exc:
    raise ImportError(f"no se pudo cargar thread_id.py: {exc}") from exc


PULSE_RE = re.compile(r"^\s*LATIDO (?:SUPERVISION )?CO-(\d+)\b")
# T3 prepends this line to every scheduled task.
SCHEDULED_RE = re.compile(r"^\s*\[T3 Code: scheduled task [^\]\n]*\]")
HEARTBEAT_FILE_RE = re.compile(r"LATIDO_CO-(\d+)")
LEADING_WORD_RE = re.compile(r"latido\b", re.IGNORECASE)
YOU_ARE_RE = re.compile(r"Eres CO-(\d+)(?!\d)", re.IGNORECASE)
HEARTBEAT_WORD_RE = re.compile(r"\blatido\b", re.IGNORECASE)
CO_MENTION_RE = re.compile(r"\bCO-(\d+)(?!\d)")
# Prose (the loose word and the loose CO mention) only counts this far in.
PROSE_WINDOW = 600
DEFAULT_CACHE_READ_WEIGHT = 0.1
DEFAULT_FRESH_WEIGHT = 1.0
DEFAULT_CACHE_COLD_THRESHOLD = 100_000
METRICS = (
    "llamadas",
    "vueltas",
    "salida",
    "ctx0",
    "ctx1",
    "crecimiento",
    "fresco",
    "cache_read",
)


def _json_lines(path: Path) -> list[dict[str, Any]]:
    """Before: receive one JSONL transcript path.

    During: read and validate every line as a JSON object.

    After: return the ordered record list or raise a value error.
    """
    try:
        records: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"{path}:{number}: registro no es objeto")
                records.append(value)
        return records
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"no se puede leer {path}: {exc}") from exc


def _content_text(content: Any) -> str:
    """Before: receive tool-result content in any supported JSON shape.

    During: concatenate textual list blocks or serialize non-text blocks.

    After: return the exact text whose UTF-8 bytes are measured.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for block in content:
            if isinstance(block, dict) and "text" in block:
                pieces.append(str(block["text"]))
            elif isinstance(block, str):
                pieces.append(block)
            else:
                pieces.append(
                    json.dumps(block, ensure_ascii=False, separators=(",", ":"))
                )
        return "".join(pieces)
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _tool_result_sizes(value: Any) -> tuple[int, int]:
    """Before: receive a tool-result content value.

    During: encode its complete text and its first line as UTF-8.

    After: return total and first-line byte counts.
    """
    raw = _content_text(value).encode("utf-8")
    return len(raw), len(raw.split(b"\n", 1)[0])


def _timestamp(value: Any) -> dt.datetime:
    """Before: receive an ISO timestamp.

    During: normalize a trailing Z and parse it.

    After: return an aware datetime or raise a value error.
    """
    if not isinstance(value, str):
        raise ValueError("timestamp ISO ausente")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"timestamp ISO invalido: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _label(folder: Path) -> str:
    """Before: receive a project directory.

    During: derive a stable label from its final useful path component.

    After: return the folder label without inventing a business account.
    """
    return folder.name or folder.parent.name


def _state_windows(path: Path | None) -> list[tuple[dt.datetime, dt.datetime, str]]:
    """Before: receive an optional state-window file.

    During: validate JSON shape, states, and strict ISO ordering.

    After: return validated half-open windows, or an empty list when omitted.
    """
    if path is None:
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"estados invalido: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("ventanas"), list):
        raise ValueError("estados requiere ventanas")
    windows: list[tuple[dt.datetime, dt.datetime, str]] = []
    for item in value["ventanas"]:
        if not isinstance(item, dict) or item.get("estado") not in {"activo", "reposo"}:
            raise ValueError("estado invalido")
        start = _timestamp(item.get("desde"))
        end = _timestamp(item.get("hasta"))
        if start >= end:
            raise ValueError("ventana desde>=hasta")
        windows.append((start, end, item["estado"]))
    return windows


def _pulse_state(
    stamp: dt.datetime, windows: list[tuple[dt.datetime, dt.datetime, str]]
) -> str:
    """Before: receive a pulse timestamp and validated state windows.

    During: find the window containing the timestamp.

    After: return active, resting, or unknown without inference.
    """
    for start, end, state in windows:
        if start <= stamp < end:
            return state
    return "desconocido"


def _usage(record: dict[str, Any]) -> tuple[str, dict[str, int]] | None:
    """Before: receive an assistant record.

    During: ignore synthetic/no-usage assistants and validate required usage.

    After: return model and integer usage components, or None when excluded.
    """
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    model = message.get("model")
    usage = message.get("usage")
    if model == "<synthetic>" or not isinstance(usage, dict):
        return None
    if "input_tokens" not in usage:
        raise ValueError("usage sin input_tokens")
    keys = (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
    )
    values: dict[str, int] = {}
    for key in keys:
        value = usage.get(key, 0)
        if not isinstance(value, int):
            raise ValueError(f"usage invalido: {key}")
        values[key] = value
    return str(model or "desconocido"), values


def _deduplicate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Before: receive bounded transcript records.

    During: retain the first record for every non-empty ``message.id`` while
    preserving records without an id because they cannot be proven duplicates.

    After: return records in transcript order without repeated messages.
    """
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for record in records:
        message = record.get("message")
        message_id = message.get("id") if isinstance(message, dict) else None
        if message_id is not None:
            key = str(message_id)
            if key in seen:
                continue
            seen.add(key)
        unique.append(record)
    return unique


def _opening_text(content: Any) -> str:
    """Before: receive the content of one opening user record.

    During: keep a string as it is, or join the text blocks of a list with line
    breaks, ignoring every other block.

    After: return the text used to decide whether the opening is a heartbeat.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _in_window(pattern: re.Pattern[str], body: str) -> re.Match[str] | None:
    """Before: receive a prose pattern and the body of a scheduled task.

    During: search the whole body, so word and digit boundaries are judged
    against the real text instead of against a cut copy.

    After: return the first match only when it ends inside the prose window.
    """
    match = pattern.search(body)
    return match if match is not None and match.end() <= PROSE_WINDOW else None


def _classify_opening(content: Any) -> tuple[bool, bool, int | None]:
    """Before: receive the content of one opening user record.

    During: try the legacy format first; otherwise require the T3 scheduled task
    line and one of the three heartbeat signals, then attribute the CO by
    "Eres CO-n", heartbeat file name, and loose mention, in that order.

    After: return (is scheduled task, is heartbeat, CO number or None).
    """
    if isinstance(content, str):
        legacy = PULSE_RE.match(content)
        if legacy is not None:
            return False, True, int(legacy.group(1))
    text = _opening_text(content)
    scheduled = SCHEDULED_RE.match(text)
    if scheduled is None:
        return False, False, None
    body = text[scheduled.end() :].lstrip()
    you_are = YOU_ARE_RE.match(body)
    heartbeat_file = HEARTBEAT_FILE_RE.search(body)
    if not (
        heartbeat_file
        or LEADING_WORD_RE.match(body)
        or (you_are and _in_window(HEARTBEAT_WORD_RE, body))
    ):
        return True, False, None
    number = you_are or heartbeat_file or _in_window(CO_MENTION_RE, body)
    return True, True, None if number is None else int(number.group(1))


def _tool_uses(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Before: receive every raw record of one pulse, one block per record or more.

    During: collect the assistant tool_use blocks, dropping a block id already
    seen in this pulse; a block without id cannot be proven repeated.

    After: return the tool_use blocks in transcript order.
    """
    seen: set[str] = set()
    tools: list[dict[str, Any]] = []
    for record in records:
        if record.get("type") != "assistant":
            continue
        content = record.get("message", {}).get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            block_id = block.get("id")
            if block_id is not None:
                if str(block_id) in seen:
                    continue
                seen.add(str(block_id))
            tools.append(block)
    return tools


def _pulse(  # noqa: C901
    records: list[dict[str, Any]],
    folder: Path,
    windows: list[tuple[dt.datetime, dt.datetime, str]],
    cache_read_weight: float = DEFAULT_CACHE_READ_WEIGHT,
    fresh_weight: float = DEFAULT_FRESH_WEIGHT,
    raw_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Before: receive one pulse's bounded records and, when the caller already
    deduplicated them by message, the raw records of the same span.

    During: calculate usage from one record per message, and tools and their
    sizes from every raw record; also model, timestamps, and compact state.

    After: return one complete pulse mapping, including nulls for absent data.
    """
    tool_records = records if raw_records is None else raw_records
    records = _deduplicate_records(records)
    opening = records[0]
    message = opening.get("message", {})
    stamp = _timestamp(opening.get("timestamp"))
    _, _, co = _classify_opening(message.get("content", ""))
    if co is None:
        raise ValueError("pulso sin CO")
    usages: list[tuple[str, dict[str, int]]] = []
    tools = _tool_uses(tool_records)
    results: dict[str, Any] = {}
    compact = any(
        record.get("type") == "system" and record.get("subtype") == "compact_boundary"
        for record in records
    )
    for record in records:
        if record.get("type") == "assistant":
            used = _usage(record)
            if used is not None:
                usages.append(used)
    for record in tool_records:
        if record.get("type") == "user":
            content = record.get("message", {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_result"
                        and "tool_use_id" in block
                        and "content" in block
                    ):
                        results[str(block["tool_use_id"])] = block["content"]
    model = usages[0][0] if usages else "desconocido"
    input_values = [
        item[1]["input_tokens"]
        + item[1]["cache_read_input_tokens"]
        + item[1]["cache_creation_input_tokens"]
        for item in usages
    ]
    orders: list[dict[str, Any]] = []
    for tool in tools:
        sizes = (
            _tool_result_sizes(results[tool["id"]])
            if str(tool.get("id")) in results
            else (None, None)
        )
        orders.append(
            {
                "tool": str(tool.get("name", tool.get("tool", "desconocido"))),
                "bytes_totales": sizes[0],
                "bytes_primera_linea": sizes[1],
            }
        )
    pulse: dict[str, Any] = {
        "co": co,
        "cuenta": _label(folder),
        "modelo": model,
        "llamadas": len(tools),
        "vueltas": len(usages),
        "salida": sum(item[1]["output_tokens"] for item in usages),
        "ctx0": input_values[0] if input_values else None,
        "ctx1": input_values[-1] if input_values else None,
        "crecimiento": None
        if compact or not input_values
        else input_values[-1] - input_values[0],
        "fresco": sum(
            item[1]["input_tokens"] + item[1]["cache_creation_input_tokens"]
            for item in usages
        ),
        "cache_read": sum(item[1]["cache_read_input_tokens"] for item in usages),
        "coste_ponderado": sum(
            item[1]["input_tokens"] + item[1]["cache_creation_input_tokens"]
            for item in usages
        )
        * fresh_weight
        + sum(item[1]["cache_read_input_tokens"] for item in usages)
        * cache_read_weight,
        "timestamp": opening.get("timestamp"),
        "estado": _pulse_state(stamp, windows),
        "compact_boundary": compact,
        "estado_tick": "despierta"
        if not usages
        else "quieto"
        if len(tools) <= 1
        else "activo",
        "ordenes": orders,
    }
    return pulse


def _fingerprint(folder: Path) -> tuple[tuple[str, int], ...]:
    """Before: receive a transcript directory.

    During: collect relative names and byte sizes without reading contents.

    After: return a comparable deterministic content-shape fingerprint.
    """
    return tuple(
        sorted(
            (str(path.relative_to(folder)), path.stat().st_size)
            for path in folder.rglob("*")
            if path.is_file()
        )
    )


def _shared() -> Any:
    """Before: a declared dimension (worktree, deliveries, backend) was requested.

    During: load the sibling startup meter by path, so both meters apply the same
    rules whether this file runs as a script or is imported.

    After: return the loaded sibling module, cached for the process.
    """
    path = Path(__file__).resolve().with_name("measure_startup_context.py")
    name = "_flt_measure_startup_" + str(path).replace("\\", "_").replace(":", "_")
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar measure_startup_context.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            del sys.modules[name]
            raise
    return module


def _first_text(records: list[dict[str, Any]], key: str) -> str:
    """Before: receive the ordered records of one transcript.

    During: look for the first non-empty string stored under ``key``.

    After: return it, or an empty string when the transcript never declares it.
    """
    return next(
        (
            record[key]
            for record in records
            if isinstance(record.get(key), str) and record[key]
        ),
        "",
    )


def _read_measurement(  # noqa: C901
    folders: list[Path],
    co_from: int | None,
    co_to: int | None,
    windows: list[tuple[dt.datetime, dt.datetime, str]],
    cache_read_weight: float = DEFAULT_CACHE_READ_WEIGHT,
    fresh_weight: float = DEFAULT_FRESH_WEIGHT,
    worktree: str | None = None,
    attribution: dict[str, tuple[str | None, str | None]] | None = None,
    by_backend: bool = False,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[str],
    bool,
    int,
    int,
    dict[str, int],
]:
    """Before: receive validated folders and filters.

    During: deduplicate real paths, read JSONL sessions, and bound pulses by user openings.

    After: return pulses, session accounting, notices, identical-content status,
    pulse/no-response denominators, and the scheduled task counts taken before
    the CO filters.
    """
    scheduled_counts = {
        "n_tareas_programadas": 0,
        "n_latidos_programados": 0,
        "n_latidos_sin_co": 0,
    }
    pulses: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    notices: list[str] = []
    total_candidates = 0
    no_response = 0
    seen: dict[str, str] = {}
    actual: list[Path] = []
    for folder in folders:
        real = os.path.realpath(folder)
        if real in seen:
            notices.append(f"{folder}: duplicada de {seen[real]}: no leida")
        else:
            seen[real] = str(folder)
            actual.append(folder)
    fingerprints = [_fingerprint(folder) for folder in actual]
    identical = len(fingerprints) > 1 and len(set(fingerprints)) == 1
    if identical:
        notices.append("carpetas con identico contenido: no sumar")
    wanted = None if worktree is None else _shared().normalize_worktree(worktree)
    for folder in actual:
        for path in sorted(folder.rglob("*.jsonl")):
            raw_records = _json_lines(path)
            records = _deduplicate_records(raw_records)
            # The launch directory (first cwd) decides; a later cd does not.
            if wanted is not None and not _shared().matches_worktree(
                _first_text(records, "cwd"), wanted
            ):
                continue
            session_id = _first_text(records, "sessionId") or path.stem
            boundaries = [
                index
                for index, record in enumerate(records)
                if record.get("type") == "user"
                and not (
                    isinstance(record.get("message", {}).get("content"), list)
                    and any(
                        isinstance(block, dict) and block.get("type") == "tool_result"
                        for block in record["message"]["content"]
                    )
                )
            ]
            starts: list[tuple[int, int]] = []
            for index in boundaries:
                scheduled, heartbeat, co = _classify_opening(
                    records[index].get("message", {}).get("content")
                )
                scheduled_counts["n_tareas_programadas"] += scheduled
                scheduled_counts["n_latidos_programados"] += scheduled and heartbeat
                scheduled_counts["n_latidos_sin_co"] += heartbeat and co is None
                if co is not None:
                    starts.append((index, co))
            # Deduplication keeps the same objects, so identity gives the raw span.
            position = {id(record): index for index, record in enumerate(raw_records)}
            session_total = 0
            session_pulse = 0
            usage_pulses = 0
            previous_stamp: dt.datetime | None = None
            compactation_before = False
            previous_call_by_index: dict[int, dt.datetime | None] = {}
            last_call_stamp: dt.datetime | None = None
            for index, record in enumerate(records):
                if record.get("type") == "assistant" and _usage(record) is not None:
                    previous_call_by_index[index] = last_call_stamp
                    timestamp_value = record.get("timestamp")
                    last_call_stamp = (
                        _timestamp(timestamp_value)
                        if isinstance(timestamp_value, str)
                        else None
                    )
                if record.get("type") != "assistant":
                    continue
                used = _usage(record)
                if used is not None:
                    session_total += used[1]["cache_read_input_tokens"]
            for start, co in starts:
                end = next(
                    (boundary for boundary in boundaries if boundary > start),
                    len(records),
                )
                pulse_records = records[start:end]
                raw_end = (
                    position[id(records[end])]
                    if end < len(records)
                    else len(raw_records)
                )
                if (co_from is not None and co < co_from) or (
                    co_to is not None and co > co_to
                ):
                    continue
                pulse_usages = [
                    used
                    for record in _deduplicate_records(pulse_records)
                    if record.get("type") == "assistant"
                    for used in [_usage(record)]
                    if used is not None
                ]
                session_pulse += sum(
                    used[1]["cache_read_input_tokens"] for used in pulse_usages
                )
                usage_pulses += bool(pulse_usages)
                total_candidates += 1
                if not pulse_usages:
                    no_response += 1
                pulse = _pulse(
                    pulse_records,
                    folder,
                    windows,
                    cache_read_weight,
                    fresh_weight,
                    raw_records[position[id(records[start])] : raw_end],
                )
                stamp = _timestamp(pulse["timestamp"])
                pulse["segundos_desde_pulso_anterior"] = (
                    None
                    if previous_stamp is None
                    else int((stamp - previous_stamp).total_seconds())
                )
                first_call_index = next(
                    (
                        index
                        for index in range(start, end)
                        if records[index].get("type") == "assistant"
                        and _usage(records[index]) is not None
                    ),
                    None,
                )
                pulse["segundos_desde_llamada_anterior"] = (
                    None
                    if first_call_index is None
                    or previous_call_by_index[first_call_index] is None
                    or not isinstance(records[first_call_index].get("timestamp"), str)
                    else int(
                        (
                            _timestamp(records[first_call_index].get("timestamp"))
                            - previous_call_by_index[first_call_index]
                        ).total_seconds()
                    )
                )
                pulse["compactacion_previa"] = compactation_before
                if attribution is not None:
                    pulse["entrega"], pulse["fase_im"] = attribution.get(
                        session_id, (None, None)
                    )
                if by_backend:
                    pulse["backend"] = _shared().classify_backend(pulse["modelo"])
                previous_stamp = stamp
                compactation_before = compactation_before or pulse["compact_boundary"]
                pulses.append(pulse)
            sessions.append(
                {
                    "fichero": str(path),
                    "cache_read_total": session_total,
                    "cache_read_pulsos": session_pulse,
                    "fraccion": session_pulse / session_total
                    if session_total
                    else None,
                    "pulsos": usage_pulses,
                }
            )
    return (
        pulses,
        sessions,
        notices,
        identical,
        total_candidates,
        no_response,
        scheduled_counts,
    )


def _percentile(values: list[int], minimum: int = 5) -> int | None:
    """Before: receive numeric observations.

    During: apply the ticket's minimum sample and indexed p90 rule.

    After: return null below five observations or the ordered p90 value.
    """
    if len(values) < minimum:
        return None
    return sorted(values)[int(0.9 * (len(values) - 1))]


def _aggregate(pulses: list[dict[str, Any]]) -> dict[str, Any]:
    """Before: receive a pulse group.

    During: calculate n, median, and p90 for every measured numeric field.

    After: return a self-describing aggregate mapping.
    """
    result: dict[str, Any] = {
        "n": len(pulses),
        "alcance": {
            "carpetas": sorted({p["cuenta"] for p in pulses}),
            "co": sorted({p["co"] for p in pulses}),
            "modelos": sorted({p["modelo"] for p in pulses}),
        },
    }
    responsive = [pulse for pulse in pulses if pulse.get("vueltas", 0) > 0]
    result["n"] = len(responsive)
    for metric in METRICS:
        values = [
            pulse[metric] for pulse in responsive if isinstance(pulse.get(metric), int)
        ]
        result[metric] = {
            "n": len(values),
            "mediana": statistics.median(values) if values else None,
            "p90": _percentile(values),
        }
    return result


def _group_aggregates(pulses: list[dict[str, Any]]) -> dict[str, Any]:
    """Before: receive all measured pulses.

    During: partition by the required global, CO, account, model, and account-model keys.

    After: return all aggregate groups with stable string keys.
    """
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {
        "global": {"global": pulses},
        "por_co": {},
        "por_cuenta": {},
        "por_modelo": {},
        "por_cuenta_modelo": {},
    }
    for pulse in pulses:
        for name, key in (
            ("por_co", str(pulse["co"])),
            ("por_cuenta", pulse["cuenta"]),
            ("por_modelo", pulse["modelo"]),
            ("por_cuenta_modelo", f"{pulse['cuenta']}|{pulse['modelo']}"),
        ):
            groups[name].setdefault(key, []).append(pulse)
    return {
        name: (
            {key: _aggregate(value) for key, value in group.items()}
            if name != "global"
            else _aggregate(pulses)
        )
        for name, group in groups.items()
    }


def _declared_groups(pulses: list[dict[str, Any]], field: str) -> dict[str, Any]:
    """Before: receive pulses already labelled with an optional dimension.

    During: partition by ``field``; pulses without a label join no group.

    After: return one aggregate per label, in stable label order.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for pulse in pulses:
        if pulse.get(field) is not None:
            groups.setdefault(pulse[field], []).append(pulse)
    return {key: _aggregate(groups[key]) for key in sorted(groups)}


def _inventory(path: Path) -> dict[str, Any]:
    """Before: receive a heartbeat markdown file.

    During: classify UTF-8 byte spans for historical blocks, references, and protocol names.

    After: return class bytes, counts, unique references, and the byte complement.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"no se puede leer inventario: {exc}") from exc
    encoded = text.encode("utf-8")
    historical: list[tuple[int, int]] = []
    marks = list(re.finditer(r"\[HISTORICO\]", text))
    for index, mark in enumerate(marks):
        end = (
            marks[index + 1].start()
            if index + 1 < len(marks)
            else text.find("\n", mark.end())
        )
        if end < 0:
            end = len(text)
        historical.append(
            (len(text[: mark.start()].encode()), len(text[:end].encode()))
        )
    occupied = [False] * len(encoded)
    for start, end in historical:
        for index in range(start, end):
            occupied[index] = True
    refs = list(re.finditer(r"CO-\d+ \(" + THREAD_ID_PATTERN + r"\)", text))
    protocols = list(re.finditer(r"PROTOCOLO_POSTCOMPACTACION_CO-\d+\.md", text))
    ref_spans: list[tuple[int, int]] = []
    protocol_spans: list[tuple[int, int]] = []
    for match, target in [(match, ref_spans) for match in refs] + [
        (match, protocol_spans) for match in protocols
    ]:
        start = len(text[: match.start()].encode())
        end = len(text[: match.end()].encode())
        if not any(occupied[start:end]):
            target.append((start, end))
            for index in range(start, end):
                occupied[index] = True
    hist_bytes = sum(end - start for start, end in historical)
    ref_bytes = sum(end - start for start, end in ref_spans)
    protocol_bytes = sum(end - start for start, end in protocol_spans)
    return {
        "total_bytes": len(encoded),
        "por_clase": {
            "historico": {"bytes": hist_bytes, "ocurrencias": len(historical)},
            "referencias": {"bytes": ref_bytes, "ocurrencias": len(ref_spans)},
            "protocolo": {"bytes": protocol_bytes, "ocurrencias": len(protocol_spans)},
        },
        "referencias": {
            "total": len(refs),
            "unicas": len(set(match.group(0) for match in refs)),
        },
        "n_bloques_historico": len(historical),
        "resto_bytes": len(encoded) - hist_bytes - ref_bytes - protocol_bytes,
    }


def _comparison(current: Path, candidate: Path) -> dict[str, Any]:
    """Before: receive two measurement artifacts.

    During: pair pulse groups by state, account, model, and context tranche.

    After: return per-state threshold verdicts and global comparability.
    """
    try:
        left = json.loads(current.read_text(encoding="utf-8"))["pulsos"]
        right = json.loads(candidate.read_text(encoding="utf-8"))["pulsos"]
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f"comparacion invalida: {exc}") from exc
    states: dict[str, Any] = {}
    for state in ("activo", "reposo"):
        groups: dict[
            tuple[Any, ...], tuple[list[dict[str, Any]], list[dict[str, Any]]]
        ] = {}
        for side, pulses in enumerate((left, right)):
            for pulse in pulses:
                if pulse.get("estado") != state:
                    continue
                key = (
                    pulse.get("cuenta"),
                    pulse.get("modelo"),
                    (pulse.get("ctx0") or 0) // 100000,
                )
                if key not in groups:
                    groups[key] = ([], [])
                groups[key][side].append(pulse)
        paired: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for left_group, right_group in groups.values():
            paired.extend(zip(left_group, right_group, strict=False))
        if len(paired) < 30:
            states[state] = {"veredicto": "INSUFICIENTE"}
            continue
        left_turns = [pair[0]["vueltas"] for pair in paired]
        right_turns = [pair[1]["vueltas"] for pair in paired]
        left_cache = [pair[0]["cache_read"] for pair in paired]
        right_cache = [pair[1]["cache_read"] for pair in paired]
        lv = statistics.median(left_turns)
        rv = statistics.median(right_turns)
        lc = statistics.median(left_cache)
        rc = statistics.median(right_cache)
        states[state] = {
            "pares": len(paired),
            "mediana_vigente_vueltas": lv,
            "mediana_candidato_vueltas": rv,
            "diff_vueltas": rv - lv,
            "mediana_vigente_cache_read": lc,
            "mediana_candidato_cache_read": rc,
            "diff_cache_read": rc - lc,
            "veredicto": "COMPARABLE",
        }
    return {
        **states,
        "veredicto": "COMPARABLE"
        if all(
            states[state]["veredicto"] == "COMPARABLE" for state in ("activo", "reposo")
        )
        else "INSUFICIENTE",
    }


def _parser() -> argparse.ArgumentParser:
    """Before: no arguments have been parsed.

    During: define mutually exclusive measurement, inventory, and comparison modes.

    After: return the configured argparse parser.
    """
    parser = argparse.ArgumentParser(prog="measure_tick_cost")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--project-dir", action="append")
    modes.add_argument("--inventario")
    modes.add_argument("--comparar", nargs=2, metavar=("VIGENTE", "CANDIDATO"))
    parser.add_argument("--co-from", type=int)
    parser.add_argument("--co-to", type=int)
    parser.add_argument("--estados")
    parser.add_argument(
        "--peso-cache-read", type=float, default=DEFAULT_CACHE_READ_WEIGHT
    )
    parser.add_argument("--peso-fresco", type=float, default=DEFAULT_FRESH_WEIGHT)
    parser.add_argument(
        "--cache-fria-umbral", type=int, default=DEFAULT_CACHE_COLD_THRESHOLD
    )
    parser.add_argument("--out")
    parser.add_argument("--worktree")
    parser.add_argument("--entregas")
    parser.add_argument("--por-backend", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: receive CLI arguments for one measurement operation.

    During: validate the selected mode, create exactly one output, and dispatch it.

    After: return zero on success and two for all usage, I/O, or data errors.
    """
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        if not args.out or Path(args.out).exists():
            raise ValueError("--out obligatorio y de creacion exclusiva")
        modes = sum(
            value is not None
            for value in (args.project_dir, args.inventario, args.comparar)
        )
        if modes != 1:
            raise ValueError("exactamente un modo")
        if args.inventario and (
            args.co_from is not None or args.co_to is not None or args.estados
        ):
            raise ValueError("opciones de medida fuera de modo medida")
        if args.comparar and (
            args.co_from is not None or args.co_to is not None or args.estados
        ):
            raise ValueError("opciones de medida fuera de modo comparador")
        if args.project_dir is None and (
            args.worktree is not None or args.entregas is not None or args.por_backend
        ):
            raise ValueError("opciones de medida fuera de modo medida")
        if (
            args.co_from is not None
            and args.co_to is not None
            and args.co_from > args.co_to
        ):
            raise ValueError("rango CO invalido")
        out = Path(args.out)
        if args.inventario:
            artifact = {"inventario": _inventory(Path(args.inventario))}
        elif args.comparar:
            artifact = {
                "comparacion": _comparison(
                    Path(args.comparar[0]), Path(args.comparar[1])
                )
            }
        else:
            folders = [Path(folder) for folder in args.project_dir]
            if not all(folder.is_dir() for folder in folders):
                raise ValueError("carpeta inexistente")
            windows = _state_windows(Path(args.estados) if args.estados else None)
            attribution = (
                None
                if args.entregas is None
                else _shared().load_deliveries(Path(args.entregas))
            )
            (
                pulses,
                sessions,
                notices,
                identical,
                total_candidates,
                no_response,
                scheduled_counts,
            ) = _read_measurement(
                folders,
                args.co_from,
                args.co_to,
                windows,
                args.peso_cache_read,
                args.peso_fresco,
                args.worktree,
                attribution,
                args.por_backend,
            )
            compacted = sum(1 for pulse in pulses if pulse["compact_boundary"])
            accounts = [folder for folder in folders]
            real_accounts = {os.path.realpath(folder) for folder in accounts}
            non_separable = len(accounts) > 1 and (
                identical or len(real_accounts) < len(accounts)
            )
            account = (
                "n/a"
                if non_separable
                else ("separable" if len(accounts) > 1 else _label(accounts[0]))
            )
            meta = {
                "carpetas_leidas": [str(folder) for folder in folders] + notices,
                "rango_co": {
                    "min": min((pulse["co"] for pulse in pulses), default=None),
                    "max": max((pulse["co"] for pulse in pulses), default=None),
                },
                "modelos": sorted({pulse["modelo"] for pulse in pulses}),
                "n": total_candidates,
                "n_sin_respuesta": no_response,
                "n_compactados": compacted,
                "n_tareas_programadas": scheduled_counts["n_tareas_programadas"],
                "n_latidos_programados": scheduled_counts["n_latidos_programados"],
                "n_latidos_sin_co": scheduled_counts["n_latidos_sin_co"],
                "cuenta": account,
                "sesiones": sessions,
                "pesos_coste": {
                    "cache_read": args.peso_cache_read,
                    "fresco": args.peso_fresco,
                },
            }
            if non_separable:
                meta["cuenta_motivo"] = "cuenta no separable"
            artifact = {
                "meta": meta,
                "pulsos": pulses,
                "agregados": _group_aggregates(pulses),
                "cache_fria": {
                    "umbral_fresco_tokens": args.cache_fria_umbral,
                    "pulsos": [
                        {
                            "co": pulse["co"],
                            "timestamp": pulse["timestamp"],
                            "fresco": pulse["fresco"],
                            "coste_ponderado": pulse["coste_ponderado"],
                            "segundos_desde_pulso_anterior": pulse[
                                "segundos_desde_pulso_anterior"
                            ],
                            "segundos_desde_llamada_anterior": pulse[
                                "segundos_desde_llamada_anterior"
                            ],
                            "compactacion_previa": pulse["compactacion_previa"],
                        }
                        for pulse in pulses
                        if pulse["fresco"] >= args.cache_fria_umbral
                    ],
                },
            }
            qualifying = [
                session["fraccion"]
                for session in sessions
                if session["pulsos"] >= 3 and session["fraccion"] is not None
            ]
            artifact["agregados"]["m11"] = {
                "n": len(qualifying),
                "mediana": statistics.median(qualifying)
                if len(qualifying) >= 5
                else None,
            }
            if args.entregas is not None:
                artifact["agregados"]["por_entrega"] = _declared_groups(
                    pulses, "entrega"
                )
                artifact["agregados"]["por_fase_im"] = _declared_groups(
                    pulses, "fase_im"
                )
            if args.por_backend:
                artifact["agregados"]["por_backend"] = _declared_groups(
                    pulses, "backend"
                )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"n={artifact.get('meta', {}).get('n', 'n/a')} alcance={artifact.get('meta', {}).get('carpetas_leidas', 'n/a')}"
        )
        measured = artifact.get("meta")
        if measured is not None and measured["n"] == 0:
            print(
                "aviso: 0 latidos medidos: "
                f"n_tareas_programadas={measured['n_tareas_programadas']} "
                f"n_latidos_programados={measured['n_latidos_programados']} "
                f"n_latidos_sin_co={measured['n_latidos_sin_co']}",
                file=sys.stderr,
            )
        return 0
    except SystemExit as exc:
        return int(exc.code)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
