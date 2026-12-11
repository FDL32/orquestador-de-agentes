#!/usr/bin/env python3
"""Measure the next reset heartbeat for one explicit account.

Before: the caller supplies one account, a read-only usage cache, and optionally
an observation time plus the explicit P41 return hint.  The cache is the only
source of current window percentages; the return hint is an argument because
this stateless script cannot infer that a window was exhausted earlier.
During: read and validate the cache on every call, choose the weekly/session
clock or a bounded probe, and apply the unified return rule only to rows three
and four.  Rows one, two, and all NO_MEDIDO results always force false return
eligibility at their decision point.
The cache is stale when checked_at is more than two hours older than now; stale
results remain NO_MEDIDO and retry from their measured checked_at anchor.
After: emit a frozen eight-key JSON object.  The script never writes the cache,
stores no readings between calls, moves threads, or schedules tasks.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


CACHE_ENV = "CC_USAGE_CACHE"
STALE_AFTER = timedelta(hours=2)
RETRY_AFTER = timedelta(minutes=30)
SONDA_AFTER = timedelta(minutes=30)
UTC = timezone.utc


class CacheProblemError(ValueError):
    """A cache defect that can still be represented by the JSON contract."""

    def __init__(self, cause: str, checked_at: datetime | None = None):
        super().__init__(cause)
        self.cause = cause
        self.checked_at = checked_at


def _is_number(value: Any) -> bool:
    """Check a JSON number without accepting booleans or non-finite values."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _parse_timestamp(value: Any) -> datetime:
    """Parse an epoch or an ISO timestamp and normalize it to UTC.

    Before: ``value`` comes from checked_at or a reset field.
    During: accept numeric epochs and offset-bearing ISO strings, truncating
        excess ISO fractional digits to Python's microsecond precision.
    After: return an aware UTC datetime or raise ValueError for missing offsets.
    """
    if _is_number(value):
        return datetime.fromtimestamp(value, tz=UTC)
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp invalido")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    if "." in text:
        head, tail = text.split(".", 1)
        offset = ""
        for marker in ("+", "-"):
            position = tail.find(marker)
            if position > 0:
                tail, offset = tail[:position], tail[position:]
                break
        text = f"{head}.{tail[:6]}{offset}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp sin offset")
    return parsed.astimezone(UTC)


def _format_timestamp(value: datetime | None) -> str | None:
    """Render an aware datetime as normalized UTC with a ``Z`` suffix."""
    if value is None:
        return None
    value = value.astimezone(UTC)
    timespec = "microseconds" if value.microsecond else "seconds"
    return value.isoformat(timespec=timespec).replace("+00:00", "Z")


def _retry_at(now: datetime, checked_at: datetime | None) -> datetime:
    """Choose the bounded retry anchor for a NO_MEDIDO result."""
    return (checked_at or now) + RETRY_AFTER


def _no_measured(
    cause: str,
    now: datetime,
    checked_at: datetime | None = None,
) -> OrderedDict[str, Any]:
    """Build the exact eight-key negative result.

    Before: validation found a typed defect before a usable clock was chosen.
    During: keep the measured timestamp when available and bound the retry.
    After: return NO_MEDIDO with false eligibility and no clock fields.
    """
    retry = _retry_at(now, checked_at)
    return OrderedDict(
        (
            ("medida", "NO_MEDIDO"),
            ("reloj_ventana", None),
            ("runAt_utc", None),
            ("elegible_retorno", False),
            ("causa", cause),
            ("checked_at", _format_timestamp(checked_at)),
            ("reset_fuente", None),
            ("proxima_comprobacion", _format_timestamp(retry)),
        )
    )


def _measured(
    *,
    clock: str,
    run_at: datetime,
    eligible: bool,
    cause: str,
    checked_at: datetime,
    reset_source: str | None,
) -> OrderedDict[str, Any]:
    """Build the exact eight-key positive result."""
    rendered = _format_timestamp(run_at)
    return OrderedDict(
        (
            ("medida", "MEDIDO"),
            ("reloj_ventana", clock),
            ("runAt_utc", rendered),
            ("elegible_retorno", eligible),
            ("causa", cause),
            ("checked_at", _format_timestamp(checked_at)),
            ("reset_fuente", reset_source),
            ("proxima_comprobacion", rendered),
        )
    )


def _load_entry(cache_path: Path, account: str) -> tuple[dict[str, Any], datetime]:
    """Read one account from the BOM-tolerant cache.

    Before: ``cache_path`` must point to a JSON object and ``account`` must be
        present in it.
    During: parse with utf-8-sig and normalize checked_at.
    After: return the account dictionary and its UTC checked_at, or a typed
        cache_ilegible problem.
    """
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise CacheProblemError("cache_ilegible") from exc
    if not isinstance(data, dict) or account not in data:
        raise CacheProblemError("cache_ilegible")
    entry = data[account]
    if not isinstance(entry, dict):
        raise CacheProblemError("cache_ilegible")
    try:
        checked_at = _parse_timestamp(entry.get("checked_at"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise CacheProblemError("cache_ilegible") from exc
    return entry, checked_at


def _window_ids(entry: dict[str, Any]) -> tuple[bool, set[str]]:
    """Validate optional window identities and report whether session exists."""
    windows = entry.get("windows")
    if windows is None:
        return False, set()
    if not isinstance(windows, list):
        raise CacheProblemError("campo_invalido")
    ids: set[str] = set()
    for window in windows:
        if not isinstance(window, dict) or not isinstance(window.get("id"), str):
            raise CacheProblemError("campo_invalido")
        window_id = window["id"]
        if window_id in ids:
            raise CacheProblemError("campo_invalido")
        ids.add(window_id)
    return True, ids


def _validate_pct(value: Any, *, allow_null: bool = False) -> None:
    """Validate one percentage field against the closed [0, 100] interval."""
    if value is None and allow_null:
        return
    if not _is_number(value) or not 0 <= value <= 100:
        raise CacheProblemError("campo_invalido")


def _window_value(
    entry: dict[str, Any],
    window_id: str,
    field: str,
    *,
    window_ids: set[str],
) -> tuple[bool, Any]:
    """Resolve a flat cache field while honoring an explicitly absent window."""
    flat_key = {
        "session": {"pct": "pct", "resets": "resets"},
        "weekly": {"pct": "weekly_pct", "resets": "weekly_resets"},
    }[window_id][field]
    if "windows" in entry and window_id not in window_ids:
        return False, None
    if flat_key in entry:
        return True, entry[flat_key]
    if "windows" in entry:
        for window in entry["windows"]:
            if window.get("id") == window_id and field in window:
                return True, window[field]
        return True, None
    return False, None


def _valid_reset(value: Any, now: datetime) -> datetime:
    """Parse a required reset and distinguish absent, offset, and expired data."""
    if value is None:
        raise CacheProblemError("reset_ausente")
    try:
        reset = _parse_timestamp(value)
    except ValueError as exc:
        if "sin offset" in str(exc):
            raise CacheProblemError("reset_sin_offset") from exc
        raise CacheProblemError("campo_invalido") from exc
    except (TypeError, OverflowError) as exc:
        raise CacheProblemError("campo_invalido") from exc
    if reset <= now:
        raise CacheProblemError("reset_vencido")
    return reset


def _run_at(reset: datetime) -> datetime:
    """Truncate reset fractions before adding the 30-second heartbeat delay."""
    return reset.replace(microsecond=0) + timedelta(seconds=30)


def _return_eligible(
    flag: str,
    weekly_pct: float,
    session_pct: float | None,
) -> bool:
    """Apply the explicit, stateless P41 return hint for rows three and four."""
    current = (
        weekly_pct if flag == "weekly" else session_pct if flag == "session" else None
    )
    return current is not None and current < 85


def _validate_entry(
    entry: dict[str, Any], now: datetime
) -> tuple[float, datetime, bool, float | None, bool, Any]:
    """Validate the common weekly/session fields before row selection.

    Before: ``entry`` is a fresh account dictionary and ``now`` is UTC.
    During: enforce unique window ids, weekly presence, percentage bounds, and
        the weekly reset needed by every measured row.
    After: return normalized weekly data plus the raw session reset decision
        inputs, or raise a typed CacheProblemError.
    """
    windows_present, window_ids = _window_ids(entry)
    weekly_pct_present, weekly_pct = _window_value(
        entry, "weekly", "pct", window_ids=window_ids
    )
    weekly_reset_present, weekly_reset_value = _window_value(
        entry, "weekly", "resets", window_ids=window_ids
    )
    if "weekly_pct" not in entry or "weekly_resets" not in entry:
        raise CacheProblemError("semanal_ausente")
    if not weekly_pct_present or not weekly_reset_present:
        raise CacheProblemError("semanal_ausente")
    _validate_pct(weekly_pct)
    weekly_reset = _valid_reset(weekly_reset_value, now)

    session_present, session_pct = _window_value(
        entry, "session", "pct", window_ids=window_ids
    )
    session_reset_present, session_reset_value = _window_value(
        entry, "session", "resets", window_ids=window_ids
    )
    if session_present:
        _validate_pct(session_pct, allow_null=True)
    elif not windows_present:
        raise CacheProblemError("dato_desconocido")
    return (
        weekly_pct,
        weekly_reset,
        session_present,
        session_pct,
        session_reset_present,
        session_reset_value,
    )


def _choose_result(
    *,
    weekly_pct: float,
    weekly_reset: datetime,
    session_present: bool,
    session_pct: float | None,
    session_reset_present: bool,
    session_reset_value: Any,
    checked_at: datetime,
    now: datetime,
    return_flag: str,
) -> OrderedDict[str, Any]:
    """Select one validated row and construct its positive result."""
    if weekly_pct == 100:
        if session_present and session_pct not in (None, 0, 100):
            if not session_reset_present or session_reset_value is None:
                raise CacheProblemError("dato_desconocido")
            _valid_reset(session_reset_value, now)
        # Rows one and two are deliberately fixed false; this must not be
        # generalized to the explicit return flag used only by rows 3/4.
        return _measured(
            clock="semanal",
            run_at=_run_at(weekly_reset),
            eligible=False,
            cause="semanal_agotada",
            checked_at=checked_at,
            reset_source="weekly",
        )

    if not session_present:
        raise CacheProblemError("dato_desconocido")
    if session_pct is None or session_pct == 0:
        return _measured(
            clock="sonda",
            run_at=now + SONDA_AFTER,
            eligible=_return_eligible(return_flag, weekly_pct, session_pct),
            cause="sesion_sin_abrir",
            checked_at=checked_at,
            reset_source=None,
        )
    if not session_reset_present or session_reset_value is None:
        if session_pct > 0:
            raise CacheProblemError("dato_desconocido")
        raise CacheProblemError("dato_desconocido")
    session_reset = _valid_reset(session_reset_value, now)
    if session_pct == 100:
        # Row two is deliberately fixed false; it never consults the flag.
        return _measured(
            clock="5h",
            run_at=_run_at(session_reset),
            eligible=False,
            cause="sesion_agotada",
            checked_at=checked_at,
            reset_source="session",
        )
    return _measured(
        clock="5h",
        run_at=_run_at(session_reset),
        eligible=_return_eligible(return_flag, weekly_pct, session_pct),
        cause="saldo_ambas",
        checked_at=checked_at,
        reset_source="session",
    )


def measure(
    account: str,
    cache_path: str | Path | None,
    *,
    now: datetime | str | None = None,
    retorno_ventana_agotada_antes: str = "none",
) -> OrderedDict[str, Any]:
    """Measure one account without retaining state.

    Before: ``account`` is explicit, cache_path is read-only, and the optional
        flag is one of weekly/session/none; ``now`` is injectable for tests.
    During: reread the cache, reject stale or malformed input, select weekly
        exhaustion before session exhaustion, and use the explicit flag only
        for rows three and four.  It is never inferred from cache history.
    After: return exactly eight JSON-compatible keys with rc-independent result
        semantics; every NO_MEDIDO result has false return eligibility.
    """
    if retorno_ventana_agotada_antes not in {"weekly", "session", "none"}:
        raise ValueError("retorno_ventana_agotada_antes invalido")
    if now is None:
        current = datetime.now(tz=UTC)
    elif isinstance(now, datetime):
        if now.tzinfo is None:
            raise ValueError("now sin offset")
        current = now.astimezone(UTC)
    else:
        current = _parse_timestamp(now)

    if cache_path is None:
        return _no_measured("cache_ilegible", current)
    try:
        entry, checked_at = _load_entry(Path(cache_path), account)
    except CacheProblemError as problem:
        return _no_measured(problem.cause, current, problem.checked_at)

    if current - checked_at > STALE_AFTER:
        return _no_measured("cache_vieja", current, checked_at)

    try:
        values = _validate_entry(entry, current)
        return _choose_result(
            weekly_pct=values[0],
            weekly_reset=values[1],
            session_present=values[2],
            session_pct=values[3],
            session_reset_present=values[4],
            session_reset_value=values[5],
            checked_at=checked_at,
            now=current,
            return_flag=retorno_ventana_agotada_antes,
        )
    except CacheProblemError as problem:
        return _no_measured(problem.cause, current, checked_at)


def main(argv=None):
    """Parse the CLI and emit one JSON line.

    Before: argparse receives an explicit account and optional cache/time flags.
    During: call the stateless measure function and serialize exactly its result.
    After: return zero whenever a JSON result was emitted; argparse misuse keeps
        its conventional rc 2 and does not fabricate a result.
    """
    parser = argparse.ArgumentParser(description="Medidor de reset por saldo semanal")
    parser.add_argument("--account", required=True)
    parser.add_argument("--cache", default=os.environ.get(CACHE_ENV))
    parser.add_argument("--now")
    parser.add_argument(
        "--retorno-ventana-agotada-antes",
        choices=("weekly", "session", "none"),
        default="none",
    )
    args = parser.parse_args(argv)
    try:
        result = measure(
            args.account,
            args.cache,
            now=args.now,
            retorno_ventana_agotada_antes=args.retorno_ventana_agotada_antes,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
