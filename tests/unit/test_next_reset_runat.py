"""Tests for the stateless weekly/session reset heartbeat measurement."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "next_reset_runat.py"
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
NOW_TEXT = "2026-12-12T10:00:00Z"


def load_module():
    """Load the production script without relying on package installation."""
    spec = importlib.util.spec_from_file_location("next_reset_runat", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _iso(value: datetime) -> str:
    """Format a test timestamp with an explicit UTC offset."""
    return value.isoformat().replace("+00:00", "Z")


def cache_entry(
    *,
    weekly_pct=50,
    session_pct=50,
    weekly_reset=NOW + timedelta(hours=5),
    session_reset=NOW + timedelta(hours=1),
    checked_at=NOW - timedelta(minutes=5),
    include_session=True,
):
    """Build the real flat-plus-windows cache shape used by the flight scripts."""
    entry = {
        "pct": session_pct,
        "resets": _iso(session_reset)
        if isinstance(session_reset, datetime)
        else session_reset,
        "weekly_pct": weekly_pct,
        "weekly_resets": _iso(weekly_reset)
        if isinstance(weekly_reset, datetime)
        else weekly_reset,
        "checked_at": _iso(checked_at)
        if isinstance(checked_at, datetime)
        else checked_at,
    }
    windows = []
    if include_session:
        windows.append(
            {
                "id": "session",
                "label": "5h",
                "pct": session_pct,
                "resets": entry["resets"],
            }
        )
    windows.append(
        {
            "id": "weekly",
            "label": "semanal",
            "pct": weekly_pct,
            "resets": entry["weekly_resets"],
        }
    )
    entry["windows"] = windows
    return entry


def write_cache(tmp_path: Path, entry: dict, account="alvarovans") -> Path:
    """Write a BOM-prefixed cache fixture."""
    path = tmp_path / "cc-usage-cache.json"
    path.write_text(json.dumps({account: entry}, allow_nan=True), encoding="utf-8-sig")
    return path


def measure(tmp_path: Path, entry: dict, *extra: str):
    """Run the production function with a temporary BOM cache."""
    module = load_module()
    return module.measure(
        "alvarovans",
        write_cache(tmp_path, entry),
        now=NOW,
        retorno_ventana_agotada_antes=extra[0] if extra else "none",
    )


@pytest.mark.parametrize("session_pct", [None, 100, 50])
def test_a01_weekly_100_always_uses_weekly_reset(tmp_path, session_pct):
    """Weekly exhaustion wins even when session is unopened or exhausted."""
    result = measure(
        tmp_path,
        cache_entry(weekly_pct=100, session_pct=session_pct),
        "weekly",
    )
    assert result["medida"] == "MEDIDO"
    assert result["causa"] == "semanal_agotada"
    assert result["reset_fuente"] == "weekly"
    assert result["reloj_ventana"] == "semanal"
    assert result["elegible_retorno"] is False
    assert result["runAt_utc"] == "2026-12-12T15:00:30Z"


def test_a01_real_weekly_exhausted_fixture_ignores_session_validity():
    """The real weekly-exhausted fixture keeps its weekly clock with session 6."""
    module = load_module()
    result = module.measure(
        "alvarovans",
        ROOT / "tests" / "fixtures" / "cc-usage-cache-weekly-exhausted.json",
        now="2026-11-21T14:00:00Z",
    )
    assert result["medida"] == "MEDIDO"
    assert result["causa"] == "semanal_agotada"
    assert result["reset_fuente"] == "weekly"


def test_a01_weekly_exhausted_ignores_expired_session_reset(tmp_path):
    """A weekly terminal value wins even when the session reset is expired."""
    result = measure(
        tmp_path,
        cache_entry(
            weekly_pct=100,
            session_pct=50,
            session_reset=NOW - timedelta(seconds=1),
        ),
    )
    assert result["medida"] == "MEDIDO"
    assert result["causa"] == "semanal_agotada"
    assert result["reset_fuente"] == "weekly"


@pytest.mark.parametrize("weekly_pct", [99, 99.6])
def test_a02_weekly_with_session_100_uses_session_reset(tmp_path, weekly_pct):
    """Weekly values below exact 100 do not force the weekly clock."""
    result = measure(
        tmp_path,
        cache_entry(weekly_pct=weekly_pct, session_pct=100),
    )
    assert result["causa"] == "sesion_agotada"
    assert result["reset_fuente"] == "session"
    assert result["reloj_ventana"] == "5h"
    assert result["runAt_utc"] == "2026-12-12T11:00:30Z"
    assert result["elegible_retorno"] is False


def test_a02_weekly_100_is_the_control_for_weekly_clock(tmp_path):
    """The exact terminal weekly value remains the row-one control."""
    result = measure(tmp_path, cache_entry(weekly_pct=100, session_pct=100))
    assert result["causa"] == "semanal_agotada"
    assert result["reset_fuente"] == "weekly"


def test_a03_both_windows_with_balance_and_unified_return_rule(tmp_path):
    """Rows three uses the explicit flag and current percentage only."""
    entry = cache_entry(weekly_pct=80, session_pct=50)
    assert measure(tmp_path, entry)["elegible_retorno"] is False
    assert measure(tmp_path, entry, "session")["elegible_retorno"] is True
    assert measure(tmp_path, entry, "weekly")["elegible_retorno"] is True
    entry["windows"][0]["pct"] = 85
    entry["pct"] = 85
    assert measure(tmp_path, entry, "session")["elegible_retorno"] is False


def test_a03_session_reset_vencido_is_not_measured(tmp_path):
    """A selected reset in the past cannot produce a runnable clock."""
    result = measure(
        tmp_path,
        cache_entry(session_pct=50, session_reset=NOW - timedelta(seconds=1)),
    )
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == "reset_vencido"
    assert result["runAt_utc"] is None


def test_a04_unopened_session_uses_bounded_probe_and_same_return_rule(tmp_path):
    """An explicit zero/null session gets a probe and unified eligibility."""
    for session_pct in (0, None):
        result = measure(
            tmp_path,
            cache_entry(weekly_pct=50, session_pct=session_pct, session_reset=None),
            "session",
        )
        assert result["causa"] == "sesion_sin_abrir"
        assert result["reloj_ventana"] == "sonda"
        assert result["reset_fuente"] is None
        assert result["runAt_utc"] == result["proxima_comprobacion"]
        run_at = datetime.fromisoformat(result["runAt_utc"].replace("Z", "+00:00"))
        assert run_at >= NOW
        assert run_at <= NOW + timedelta(minutes=30)


def test_a04_session_absent_is_unknown(tmp_path):
    """A cache with no session window is not silently treated as unopened."""
    result = measure(
        tmp_path,
        cache_entry(weekly_pct=50, session_pct=0, include_session=False),
    )
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == "dato_desconocido"
    assert result["elegible_retorno"] is False


def test_a04_positive_session_without_reset_is_unknown(tmp_path):
    """A positive session percentage without a reset is unknown data."""
    result = measure(
        tmp_path,
        cache_entry(weekly_pct=50, session_pct=20, session_reset=None),
    )
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == "dato_desconocido"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("stale", "cache_vieja"),
        ("invalid_json", "cache_ilegible"),
        ("weekly_missing", "semanal_ausente"),
        ("invalid_pct", "campo_invalido"),
        ("reset_missing", "reset_ausente"),
        ("reset_expired", "reset_vencido"),
        ("reset_no_offset", "reset_sin_offset"),
    ],
)
def test_a05_negative_rows_have_bounded_retry(tmp_path, kind, expected):
    """Every negative row is explicit and schedules a retry within 30 minutes."""
    entry = cache_entry()
    path = write_cache(tmp_path, entry)
    if kind == "stale":
        entry["checked_at"] = _iso(NOW - timedelta(hours=3))
    elif kind == "weekly_missing":
        del entry["weekly_pct"]
        del entry["weekly_resets"]
    elif kind == "invalid_pct":
        entry["weekly_pct"] = 100.1
    elif kind == "reset_missing":
        entry["weekly_pct"] = 100
        entry["weekly_resets"] = None
        entry["windows"][1]["pct"] = 100
        entry["windows"][1]["resets"] = None
    elif kind == "reset_expired":
        entry["windows"][0]["resets"] = _iso(NOW - timedelta(seconds=1))
        entry["resets"] = entry["windows"][0]["resets"]
    elif kind == "reset_no_offset":
        entry["windows"][0]["resets"] = "2026-12-12T11:00:00"
        entry["resets"] = entry["windows"][0]["resets"]
    if kind == "invalid_json":
        path.write_text("{not json", encoding="utf-8-sig")
    else:
        path.write_text(json.dumps({"alvarovans": entry}), encoding="utf-8-sig")
    result = load_module().measure("alvarovans", path, now=NOW)
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == expected
    assert result["elegible_retorno"] is False
    assert result["runAt_utc"] is None
    retry = datetime.fromisoformat(
        result["proxima_comprobacion"].replace("Z", "+00:00")
    )
    if kind == "stale":
        assert retry <= NOW + timedelta(minutes=30)
    else:
        assert NOW <= retry <= NOW + timedelta(minutes=30)


@pytest.mark.parametrize("bad", [float("nan"), True, 100.1, -0.1])
def test_a06_pct_validation_rejects_nonfinite_boolean_and_out_of_range(tmp_path, bad):
    """Percentages must be finite real numbers in the closed interval."""
    result = measure(tmp_path, cache_entry(weekly_pct=bad))
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == "campo_invalido"


def test_a06_duplicate_window_ids_are_invalid(tmp_path):
    """Window ids are a unique identity boundary."""
    entry = cache_entry()
    entry["windows"].append(dict(entry["windows"][0]))
    result = measure(tmp_path, entry)
    assert result["medida"] == "NO_MEDIDO"
    assert result["causa"] == "campo_invalido"


def test_a06_utc_conversion_and_reset_fraction_truncate(tmp_path):
    """Offsets convert to UTC and reset fractions are truncated before +30s."""
    entry = cache_entry(
        weekly_pct=99,
        session_pct=50,
        session_reset="2026-12-12T13:00:00.999999+02:00",
        checked_at="2026-12-12T11:55:00.750000+01:00",
    )
    result = measure(tmp_path, entry)
    assert result["runAt_utc"] == "2026-12-12T11:00:30Z"
    assert result["checked_at"] == "2026-12-12T10:55:00.750000Z"


def test_a06_100_point_0_is_valid(tmp_path):
    """JSON numeric 100.0 is the exact terminal value."""
    result = measure(tmp_path, cache_entry(weekly_pct=100.0))
    assert result["medida"] == "MEDIDO"
    assert result["causa"] == "semanal_agotada"


def test_a07_mutant_ge_99_breaks_99_and_99_6_cases(tmp_path):
    """A disposable >=99 weekly mutant fails both below-terminal controls."""
    sandbox = ROOT / "tests" / "sandbox" / "im-522"
    sandbox.mkdir(parents=True, exist_ok=True)
    mutant = sandbox / "next_reset_runat_mutant.py"
    mutant.write_text(
        SCRIPT.read_text(encoding="utf-8").replace(
            "weekly_pct == 100", "weekly_pct >= 99"
        ),
        encoding="utf-8",
    )
    try:
        for weekly_pct in (99, 99.6):
            cache = write_cache(
                tmp_path, cache_entry(weekly_pct=weekly_pct, session_pct=100)
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(mutant),
                    "--account",
                    "alvarovans",
                    "--cache",
                    str(cache),
                    "--now",
                    NOW_TEXT,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            payload = json.loads(completed.stdout)
            assert payload["causa"] != "sesion_agotada"
            assert payload["reset_fuente"] != "session"
    finally:
        mutant.unlink(missing_ok=True)
        try:
            sandbox.rmdir()
            sandbox.parent.rmdir()
        except OSError:
            pass


def test_a08_cli_has_exactly_eight_keys(tmp_path, capsys):
    """The CLI emits one JSON object with the frozen eight-key contract."""
    module = load_module()
    cache = write_cache(tmp_path, cache_entry())
    assert (
        module.main(
            ["--account", "alvarovans", "--cache", str(cache), "--now", NOW_TEXT]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "medida",
        "reloj_ventana",
        "runAt_utc",
        "elegible_retorno",
        "causa",
        "checked_at",
        "reset_fuente",
        "proxima_comprobacion",
    }


def test_a10_97_in_both_windows_is_balance(tmp_path):
    """Alert thresholds 92/97 are not exhaustion thresholds."""
    result = measure(tmp_path, cache_entry(weekly_pct=97, session_pct=97))
    assert result["medida"] == "MEDIDO"
    assert result["causa"] == "saldo_ambas"
    assert result["reloj_ventana"] == "5h"


def test_a11_each_invocation_re_reads_mutated_cache(tmp_path):
    """Two calls observe a changed cache and do not use memoized state."""
    path = write_cache(tmp_path, cache_entry(weekly_pct=99, session_pct=50))
    module = load_module()
    first = module.measure("alvarovans", path, now=NOW)
    path.write_text(
        json.dumps({"alvarovans": cache_entry(weekly_pct=100, session_pct=50)}),
        encoding="utf-8-sig",
    )
    second = module.measure("alvarovans", path, now=NOW)
    assert first["runAt_utc"] == "2026-12-12T11:00:30Z"
    assert second["runAt_utc"] == "2026-12-12T15:00:30Z"
    assert first["runAt_utc"] != second["runAt_utc"]
