"""Pruebas del tick de medición de contexto WOT-2026-226e."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "scripts" / "flight" / "ctx_tick.py"
SPEC = importlib.util.spec_from_file_location("ctx_tick", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("no se pudo cargar ctx_tick.py")
ctx_tick = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ctx_tick)


def _write_transcript(path: Path, text: str, usage: int = 1_000) -> None:
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": text}}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "usage": {
                                "input_tokens": usage,
                                "cache_read_input_tokens": 0,
                                "cache_creation_input_tokens": 0,
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _args(tmp_path: Path, roster: Path, registry: Path, *extra: str) -> list[str]:
    return [
        "--project-dir",
        str(tmp_path),
        "--session-code",
        "s1",
        "--role",
        "coordinadora",
        "--roster-path",
        str(roster),
        "--session-registry",
        str(registry),
        "--ops-dir",
        str(tmp_path / "ops"),
        "--marker",
        "CO-27",
        *extra,
    ]


def _setup(tmp_path: Path, *, thresholds: object = None) -> tuple[Path, Path]:
    roster = tmp_path / "roster.json"
    registry = tmp_path / "registry.json"
    payload = {} if thresholds is None else {"ctx_umbrales": thresholds}
    roster.write_text(json.dumps(payload), encoding="utf-8")
    registry.write_text("{}", encoding="utf-8")
    (tmp_path / "ops").mkdir()
    _write_transcript(tmp_path / "a.jsonl", "sesion CO-27 lista")
    return roster, registry


def test_invalid_roster_threshold_is_named_failure(tmp_path: Path, capsys) -> None:
    roster, registry = _setup(tmp_path, thresholds={"prepare_at": 550_000})

    rc = ctx_tick.main(_args(tmp_path, roster, registry))

    assert rc == 1
    output = capsys.readouterr().out
    assert "CTX_LECTURA" in output
    assert "configuracion" in output


def test_missing_threshold_never_prepares_and_exact_marker_is_used(
    tmp_path: Path, capsys
) -> None:
    roster, registry = _setup(tmp_path)
    (tmp_path / "a.jsonl").write_text(
        (tmp_path / "a.jsonl").read_text(encoding="utf-8").replace("CO-27", "CO-277"),
        encoding="utf-8",
    )

    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    output = capsys.readouterr().out

    assert rc == 0
    assert "estado=NO_MEDIDO" in output


def test_atomic_state_escalates_on_three_distinct_buckets(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry = _setup(tmp_path)
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}}) + "\n",
        encoding="utf-8",
    )
    state = tmp_path / "ops" / "state.json"
    alerts: list[str] = []
    monkeypatch.setattr(
        ctx_tick,
        "_alert",
        lambda args, key, message: alerts.append(key) or 0,
    )
    for now in ("2026-12-07T10:00:00", "2026-12-07T10:10:00", "2026-12-07T10:20:00"):
        ctx_tick.main(
            _args(tmp_path, roster, registry, "--state-file", str(state), "--now", now)
        )
    capsys.readouterr()

    assert state.exists()
    assert "ctx_tick_consulta:s1" in alerts
    assert len(json.loads(state.read_text(encoding="utf-8"))["sessions"]) == 1
