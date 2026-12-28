"""Pruebas del tick de medición de contexto WOT-2026-226e."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.flight import paquete_relevo, registry_ops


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


def _identity_setup(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Construye un store T3 mínimo y un transcript identificado por UUID."""
    roster, registry = _setup(tmp_path)
    native_id = str(uuid.uuid4())
    database = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            active_provider_thread_id TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            provider_thread_id TEXT PRIMARY KEY,
            driver TEXT,
            payload_json TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
        ("thread-1", "provider-1"),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?)",
        (
            "provider-1",
            "claudeAgent",
            json.dumps(
                {
                    "nativeThreadRef": {
                        "driver": "claudeAgent",
                        "nativeId": native_id,
                        "strength": "strong",
                    }
                }
            ),
        ),
    )
    connection.commit()
    connection.close()
    claude_home = tmp_path / "claude"
    project = claude_home / "projects" / "encoded-project"
    project.mkdir(parents=True)
    (project / f"{native_id}.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": "RELEVO APLICADO"}}),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-10T12:00:00",
                        "message": {
                            "role": "assistant",
                            "usage": {
                                "input_tokens": 1_000,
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
    return roster, registry, database, claude_home


def _identity_args(
    roster: Path, registry: Path, tmp_path: Path, database: Path, claude_home: Path
) -> list[str]:
    return [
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
        "--thread-id",
        "thread-1",
        "--store-path",
        str(database),
        "--claude-home",
        str(claude_home),
        "--marker",
        "CO-299",
        "--now",
        "2026-12-10T12:01:00",
    ]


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
    assert "motivo=sin_binding" in output


def test_invalid_existing_binding_is_named_obsolete(tmp_path: Path, capsys) -> None:
    roster, registry = _setup(tmp_path)
    registry.write_text(json.dumps({"ctx_binding": {"s1": {"ts": "bad"}}}))
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "otro"}}) + "\n",
        encoding="utf-8",
    )

    ctx_tick.main(_args(tmp_path, roster, registry))

    assert "motivo=binding_obsoleto" in capsys.readouterr().out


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


def _state(tmp_path: Path) -> Path:
    return tmp_path / "ops" / "state.json"


def test_relevo_reinicia_escalada(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    transcript = tmp_path / "a.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "CO-28"}}) + "\n",
        encoding="utf-8",
    )
    alerts: list[str] = []
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: alerts.append(args[1]) or 0)
    pinned = datetime.fromisoformat("2026-12-07T10:30:00").timestamp()
    os.utime(tmp_path / "a.jsonl", (pinned, pinned))
    for now in ("2026-12-07T10:00:00", "2026-12-07T10:10:00"):
        ctx_tick.main(
            _args(
                tmp_path,
                roster,
                registry,
                "--state-file",
                str(_state(tmp_path)),
                "--now",
                now,
            )
        )
    original_read_json = ctx_tick._read_json
    changed = False

    def read_json_with_relevo(path: Path):
        nonlocal changed
        result = original_read_json(path)
        if path == roster and not changed:
            changed = True
            path.write_text(json.dumps({"version": 2}), encoding="utf-8")
        return result

    monkeypatch.setattr(ctx_tick, "_read_json", read_json_with_relevo)
    alerts.clear()
    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--state-file",
            str(_state(tmp_path)),
            "--now",
            "2026-12-07T10:20:00",
        )
    )
    capsys.readouterr()
    data = json.loads(_state(tmp_path).read_text(encoding="utf-8"))
    assert data["sessions"].get("s1", {}).get("count", 0) == 0
    assert "ctx_tick_consulta:s1" not in alerts


def test_same_bucket_counts_once(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    for _ in range(3):
        ctx_tick.main(
            _args(
                tmp_path,
                roster,
                registry,
                "--state-file",
                str(_state(tmp_path)),
                "--now",
                "2026-12-07T10:01:00",
            )
        )
    capsys.readouterr()
    entry = json.loads(_state(tmp_path).read_text(encoding="utf-8"))["sessions"]["s1"]
    assert entry["count"] == 1


def test_valid_reading_resets_escalation(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    pinned = datetime.fromisoformat("2026-12-07T10:30:00").timestamp()
    os.utime(tmp_path / "a.jsonl", (pinned, pinned))
    for now in ("2026-12-07T10:00:00", "2026-12-07T10:10:00"):
        ctx_tick.main(
            _args(
                tmp_path,
                roster,
                registry,
                "--state-file",
                str(_state(tmp_path)),
                "--now",
                now,
            )
        )
    transcript = tmp_path / "a.jsonl"
    _write_transcript(transcript, "sesion CO-27 lista", 1_000)
    pinned = datetime.fromisoformat("2026-12-07T10:30:00").timestamp()
    os.utime(transcript, (pinned, pinned))
    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--state-file",
            str(_state(tmp_path)),
            "--now",
            "2026-12-07T10:20:00",
        )
    )
    capsys.readouterr()
    assert (
        json.loads(_state(tmp_path).read_text(encoding="utf-8"))["sessions"]["s1"][
            "count"
        ]
        == 0
    )


def test_alert_rc10_is_limited(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 10)
    ctx_tick.main(_args(tmp_path, roster, registry))
    output = capsys.readouterr().out
    assert "estado=DEGRADADO" in output
    assert "aviso=limitado" in output


def test_alert_rc2_fails_and_notifies(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    notified: list[str] = []
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 2)
    monkeypatch.setattr(
        ctx_tick, "_notify_user", lambda args, message: notified.append(message)
    )
    ctx_tick.main(_args(tmp_path, roster, registry))
    output = capsys.readouterr().out
    assert "estado=FALLO" in output
    assert "motivo=entrega_aviso_fallida" in output
    assert "aviso=fallido" in output
    assert notified


def test_rc6_translates_to_named_failure(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    path = tmp_path / "a.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}}) + "\nnot-json\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    ctx_tick.main(_args(tmp_path, roster, registry))
    output = capsys.readouterr().out
    assert "estado=FALLO" in output
    assert "motivo=transcript_ilegible" in output


def test_rc5_and_rc7_are_named_no_measurement(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry = _setup(tmp_path)
    path = tmp_path / "a.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    ctx_tick.main(_args(tmp_path, roster, registry))
    assert "motivo=sin_asistente_aun" in capsys.readouterr().out
    _write_transcript(tmp_path / "b.jsonl", "CO-27", 1_000)
    ctx_tick.main(_args(tmp_path, roster, registry))
    assert "motivo=lectura_ambigua" in capsys.readouterr().out


def test_dead_transcript_counts_for_escalation(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry = _setup(tmp_path)
    os.utime(tmp_path / "a.jsonl", (0, 0))
    alerts: list[str] = []
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: alerts.append(args[1]) or 0)
    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--now",
            "2026-12-07T10:00:00",
            "--window-minutes",
            "30",
        )
    )
    output = capsys.readouterr().out
    assert "motivo=transcript_no_vivo_no_coincide_sesion_activa" in output
    assert not alerts


def test_state_file_outside_ops_is_named_failure(tmp_path: Path, capsys) -> None:
    roster, registry = _setup(tmp_path)
    rc = ctx_tick.main(
        _args(
            tmp_path, roster, registry, "--state-file", str(tmp_path / "outside.json")
        )
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "state_file_fuera_de_ops_dir" in captured.err


def test_marker_is_optional_for_identity_cli(tmp_path: Path) -> None:
    args = ctx_tick._parser().parse_args(
        [
            "--project-dir",
            str(tmp_path),
            "--session-code",
            "s1",
            "--role",
            "coordinadora",
            "--roster-path",
            str(tmp_path / "roster.json"),
            "--session-registry",
            str(tmp_path / "registry.json"),
            "--ops-dir",
            str(tmp_path),
        ]
    )

    assert args.marker == []


def test_fallo_no_reinicia_el_contador_de_escalada(tmp_path: Path, capsys) -> None:
    """m-08/H2: un tick FALLO no borra el contador NO_MEDIDO acumulado."""
    roster, registry = _setup(tmp_path)
    state = tmp_path / "ops" / "ctx_tick_state.json"
    state.write_text(
        json.dumps(
            {
                "sessions": {
                    "s1": {
                        "count": 2,
                        "bucket": "2026-12-07T10:00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}})
        + "\n{invalida no final}\n"
        + json.dumps(
            {
                "type": "assistant",
                "message": {"role": "assistant", "usage": {"input_tokens": 5}},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    rc = ctx_tick.main(
        _args(tmp_path, roster, registry, "--now", "2026-12-07T10:10:00")
    )

    assert rc == 0
    assert "estado=FALLO" in capsys.readouterr().out
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["sessions"]["s1"]["count"] == 2


def test_estado_atomico_unico_bajo_ops_dir(tmp_path: Path, capsys, monkeypatch) -> None:
    """m-06: la unica escritura del tick es el estado atomico bajo ops-dir."""
    roster, registry = _setup(tmp_path)
    monkeypatch.setattr(
        ctx_tick, "_alert", lambda args, key, message, level="URGENTE": 0
    )
    before = {
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
    }
    transcript_before = (tmp_path / "a.jsonl").read_bytes()

    rc = ctx_tick.main(_args(tmp_path, roster, registry))

    assert rc == 0
    capsys.readouterr()
    after = {
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
    }
    created = after - before
    assert created == {"ops/ctx_tick_state.json", "ops/ctx_tick_state.json.lock"}
    assert not any(name.endswith(".tmp") for name in after)
    assert (tmp_path / "a.jsonl").read_bytes() == transcript_before


def test_nivel_de_aviso_urgente_solo_en_hito(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Mutante m-B (CO-282): HITO emite URGENTE; OK y PREPARA emiten AVISO."""
    levels: dict[str, str] = {}
    monkeypatch.setattr(
        ctx_tick,
        "_alert",
        lambda args, key, message, level="URGENTE": (
            levels.__setitem__(message, level) or 0
        ),
    )
    cases = (
        (1_000, None, "OK"),
        (200_000, {"prepare_at": 100_000}, "PREPARA"),
        (600_000, {"prepare_at": 100_000}, "HITO"),
    )
    for usage, thresholds, expected in cases:
        case = tmp_path / expected
        case.mkdir()
        roster, registry = _setup(case, thresholds=thresholds)
        _write_transcript(case / "a.jsonl", "sesion CO-27 lista", usage=usage)
        ctx_tick.main(_args(case, roster, registry))
        assert "estado=DEGRADADO" in capsys.readouterr().out

    assert levels == {
        "CTX OK s1": "AVISO",
        "CTX PREPARA s1": "AVISO",
        "CTX HITO s1": "URGENTE",
    }


def test_binding_obsoleto_fallback_elige_transcript_mas_activo(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: binding points at old project A while newer project B is active.

    During: validates binding identity and falls back to the freshest matching project.
    After: measures B and reports its high live segment instead of A's false OK.
    """
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    roster, registry = _setup(tmp_path, thresholds={"prepare_at": 400_000})
    old = project_a / "a.jsonl"
    new = project_b / "b.jsonl"
    _write_transcript(old, "Eres CO-293, la SIGUIENTE coordinadora", 216_470)
    _write_transcript(new, "Eres CO-293, la SIGUIENTE coordinadora", 430_478)
    os.utime(old, (1, 1))
    fresh = datetime.fromisoformat("2026-12-09T12:00:00").timestamp()
    os.utime(new, (fresh, fresh))
    registry.write_text(
        json.dumps(
            {
                "ctx_binding": {
                    "s1": {
                        "project_dir": str(project_a),
                        "transcript_path": str(old),
                        "session_id": "wrong-session",
                        "hilo": "wrong-thread",
                        "ts": "2026-12-09T10:00:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)

    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--project-dir",
            str(project_a),
            "--project-dir",
            str(project_b),
            "--now",
            "2026-12-09T12:00:00",
            "--window-minutes",
            "30",
            "--marker",
            "Eres CO-293",
        )
    )
    output = capsys.readouterr().out
    assert "estado=DEGRADADO" in output
    assert "tramo=430478" in output


def test_binding_vigente_mide_transcript_designado_aunque_b_sea_mas_nuevo(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: A and B share a marker, but a fresh binding designates A.

    During: trusts the validated transcript identity and skips marker rediscovery.
    After: the reading contains A's usage, not B's newer usage.
    """
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    roster, registry = _setup(tmp_path, thresholds={"prepare_at": 100_000})
    transcript_a = project_a / "a.jsonl"
    transcript_b = project_b / "b.jsonl"
    _write_transcript(transcript_a, "Eres CO-293", 216_470)
    _write_transcript(transcript_b, "Eres CO-293", 430_478)
    fresh = datetime.fromisoformat("2026-12-09T12:00:00").timestamp()
    os.utime(transcript_a, (fresh - 60, fresh - 60))
    os.utime(transcript_b, (fresh, fresh))
    registry.write_text(
        json.dumps(
            {
                "ctx_binding": {
                    "s1": {
                        "transcript_path": str(transcript_a),
                        "session_id": "s1",
                        "hilo": "thread-a",
                        "ts": "2026-12-09T11:59:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)

    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--project-dir",
            str(project_a),
            "--project-dir",
            str(project_b),
            "--now",
            "2026-12-09T12:00:00",
            "--marker",
            "Eres CO-293",
        )
    )

    output = capsys.readouterr().out
    assert "tramo=216470" in output
    assert "motivo=marker_degradado" in output


def test_hito_persiste_boundary_y_generacion_idempotente(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: a session has a compact boundary and no prior tick state.

    During: records the boundary and persists the active generation twice.
    After: both reads retain one identical generation and compactation count.
    """
    roster, registry = _setup(tmp_path)
    path = tmp_path / "a.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": "CO-27"}}),
                json.dumps({"type": "system", "subtype": "compact_boundary"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "usage": {"input_tokens": 600_000},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    state = _state(tmp_path)
    for now in ("2026-12-09T10:00:00", "2026-12-09T10:45:00"):
        ctx_tick.main(
            _args(
                tmp_path,
                roster,
                registry,
                "--state-file",
                str(state),
                "--now",
                now,
            )
        )
        capsys.readouterr()
    entry = json.loads(state.read_text(encoding="utf-8"))["sessions"]["s1"]
    assert entry["compactaciones_vistas"] == 1
    assert entry["limite_persistido"]["generacion"] == "2026-12-09T10:00:00"


def test_no_medido_reintenta_una_vez_y_persiste_limite(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: both reads remain unavailable for one tick.

    During: performs exactly one injected wait/retry and persists the named limit.
    After: the state records sin_transcript and the wait happens once.
    """
    roster, registry = _setup(tmp_path)
    transcript = tmp_path / "a.jsonl"
    registry.write_text(
        json.dumps(
            {
                "ctx_binding": {
                    "s1": {
                        "transcript_path": str(transcript),
                        "session_id": "s1",
                        "hilo": "thread-a",
                        "ts": "2026-12-09T09:59:00",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    waits: list[float] = []
    monkeypatch.setattr(ctx_tick, "_sleep", waits.append)

    class EmptyContext:
        def main(self, _argv):
            return 2

    monkeypatch.setattr(ctx_tick, "_load_sibling", lambda _name: EmptyContext())
    ctx_tick.main(
        _args(
            tmp_path,
            roster,
            registry,
            "--state-file",
            str(_state(tmp_path)),
            "--now",
            "2026-12-09T10:00:00",
        )
    )
    capsys.readouterr()
    data = json.loads(_state(tmp_path).read_text(encoding="utf-8"))
    assert waits == [5.0]
    assert data["sessions"]["s1"]["limite_persistido"]["motivo"] == "sin_transcript"


def test_non_active_co_returns_before_transcript_read(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: roster names another coordinator as active.

    During: applies the pure early-exit decision before loading transcripts.
    After: returns an explicit non-active state without invoking the reader.
    """
    roster, registry = _setup(tmp_path)
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"session_code": "s2"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ctx_tick,
        "_load_sibling",
        lambda name: (_ for _ in ()).throw(AssertionError(name)),
    )

    rc = ctx_tick.main(_args(tmp_path, roster, registry))

    assert rc == 0
    output = capsys.readouterr().out
    assert "estado=NO_MEDIDO" in output
    assert "coordinadora_no_activa" in output


def test_identity_route_ignores_first_marker_and_reports_co299_fields(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """a-02/CO-299: el primer mensaje puede ser RELEVO APLICADO, no el marker."""
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)

    rc = ctx_tick.main(
        _identity_args(roster, registry, tmp_path, database, claude_home)
    )

    output = capsys.readouterr().out
    assert rc == 0
    assert "estado=OK" in output
    assert "fuente=identidad" in output
    assert "native_id=" in output
    assert "edad_verificacion=0" in output
    assert "marker_discrepa" in output
    state = json.loads((tmp_path / "ops" / "ctx_tick_state.json").read_text())
    assert "identity_cache" in state
    assert not registry.read_text(encoding="utf-8").startswith('{"identity_cache"')


def test_identity_obsoleta_degrada_y_conserva_escalada(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    transcript = next((claude_home / "projects").rglob("*.jsonl"))
    transcript.write_text(
        transcript.read_text(encoding="utf-8").replace(
            "2026-12-10T12:00:00", "2026-12-10T10:00:00"
        ),
        encoding="utf-8",
    )
    state_file = tmp_path / "ops" / "ctx_tick_state.json"
    state_file.write_text(
        json.dumps({"sessions": {"s1": {"count": 2, "bucket": "2026-12-10T12:00:00"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    args = _identity_args(roster, registry, tmp_path, database, claude_home)
    args.extend(("--state-file", str(state_file)))

    ctx_tick.main(args)

    output = capsys.readouterr().out
    assert "estado=DEGRADADO" in output
    assert "estado=OK" not in output
    assert "estado=PREPARA" not in output
    assert "estado=HITO" not in output
    assert "motivo=identidad_obsoleta" in output
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["sessions"]["s1"]["count"] == 2


def test_identity_timestamp_z_y_now_offset_miden_edad_real(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Un transcript UTC fresco no se degrada por el offset local del proceso."""
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    transcript = next((claude_home / "projects").rglob("*.jsonl"))
    transcript.write_text(
        transcript.read_text(encoding="utf-8").replace(
            "2026-12-10T12:00:00", "2026-12-10T10:50:00Z"
        ),
        encoding="utf-8",
    )
    args = _identity_args(roster, registry, tmp_path, database, claude_home)
    now_index = args.index("--now") + 1
    args[now_index] = "2026-12-10T12:00:00+01:00"
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)

    ctx_tick.main(args)

    output = capsys.readouterr().out
    assert "estado=OK" in output
    assert "identidad_obsoleta" not in output
    assert "estado=DEGRADADO" not in output
    assert "edad_ultimo_usage=600" in output


def test_identity_cache_round_trip_preserves_utc_age(tmp_path: Path) -> None:
    state_path = tmp_path / "ops" / "ctx_tick_state.json"
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    verified_at = datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc)
    later = verified_at + timedelta(seconds=600)
    identity = {
        "native_id": str(uuid.uuid4()),
        "transcript_path": str(transcript),
        "project_dir": str(tmp_path),
    }

    ctx_tick._persist_identity_cache(state_path, "s1", identity, verified_at)
    cached = ctx_tick._identity_cache_entry(state_path, "s1", later)

    assert cached is not None
    assert cached["verified_at"].endswith("+00:00")
    parsed = ctx_tick._parse_timestamp(cached["verified_at"])
    assert parsed is not None and parsed.tzinfo == timezone.utc
    assert ctx_tick._age_seconds(parsed, later) == 600


def test_identity_ambiguity_is_fail_closed_without_marker_fallback(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    native_id = next((claude_home / "projects").rglob("*.jsonl")).stem
    second = claude_home / "projects" / "another"
    second.mkdir()
    (second / f"{native_id}.jsonl").write_text(
        '{"type":"user","message":{"content":"RELEVO APLICADO"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)

    identity_argv = _identity_args(roster, registry, tmp_path, database, claude_home)
    marker_index = identity_argv.index("--marker")
    del identity_argv[marker_index : marker_index + 2]
    rc = ctx_tick.main(identity_argv)

    assert rc == 0
    assert "transcript_ambiguo" in capsys.readouterr().out


def test_identity_cache_is_degraded_and_native_change_replaces_it(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    args = _identity_args(roster, registry, tmp_path, database, claude_home)
    ctx_tick.main(args)
    capsys.readouterr()
    monkeypatch.setattr(
        ctx_tick,
        "_resolve_identity",
        lambda *ignored: {"motivo": "sin_store", "native_id": ""},
    )
    ctx_tick.main(args)
    output = capsys.readouterr().out
    assert "estado=DEGRADADO" in output
    assert "fuente=cache" in output
    new_native_id = str(uuid.uuid4())
    new_project = claude_home / "projects" / "new-project"
    new_project.mkdir()
    new_transcript = new_project / f"{new_native_id}.jsonl"
    _write_transcript(new_transcript, "RELEVO APLICADO", 2_000)
    monkeypatch.setattr(
        ctx_tick,
        "_resolve_identity",
        lambda *ignored: {
            "native_id": new_native_id,
            "transcript_path": str(new_transcript),
            "project_dir": str(new_project),
            "motivo": None,
        },
    )
    ctx_tick.main(args)
    output = capsys.readouterr().out
    assert "fuente=identidad" in output
    assert f"native_id={new_native_id}" in output


_226L_INITIAL_STATE = {
    "sessions": {
        "OTRA": {
            "pico": 512345,
            "limite_persistido": {"motivo": "umbral_hito"},
        }
    },
    "identity_cache": {
        "OTRA": {
            "native_id": "otra-native",
            "transcript_path": "otra.jsonl",
            "project_dir": "otra",
            "verified_at": "2026-12-27T10:00:00+00:00",
        }
    },
}


def _226l_case(
    tmp_path: Path, monkeypatch, *, previous: bool = True
) -> tuple[Path, Path, Path]:
    """Before: tmp_path es una carpeta temporal vacia para un tick.
    During: prepara ops-dir, fuentes y opcionalmente el estado de otra sesion.
    After: devuelve roster, registry y estado del caso aislado.
    """
    roster, registry = _setup(tmp_path)
    _write_transcript(tmp_path / "a.jsonl", "sesion CO-27 lista", 600_000)
    state = tmp_path / "ops" / "ctx_tick_state.json"
    if previous:
        state.write_text(json.dumps(_226L_INITIAL_STATE), encoding="utf-8")
    monkeypatch.setattr(ctx_tick, "IO_DELAY_S", 0, raising=False)
    monkeypatch.setattr(ctx_tick, "_sleep", lambda *_: None, raising=False)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args, **kwargs: 0)
    return roster, registry, state


def _226l_read_state_only(path: Path, count: int):
    """Before: path es el unico estado que debe fallar al leerse.
    During: devuelve PermissionError las primeras count lecturas de ese estado.
    After: permite leer cualquier otra ruta y las lecturas agotadas.
    """
    real = Path.read_text
    calls = [0]

    def read(self: Path, *args, **kwargs):
        if self == path and calls[0] < count:
            calls[0] += 1
            raise PermissionError(13, "doblado")
        return real(self, *args, **kwargs)

    return read, calls


def _226l_replace_state_only(module, path: Path, count: int):
    """Before: path es el fichero de estado que se reemplaza atomicamente.
    During: falla count veces solo cuando os.replace apunta a ese estado.
    After: devuelve el doble y su contador para retirarlos con monkeypatch.
    """
    real = module.os.replace
    calls = [0]

    def replace(source: Path, target: Path):
        if target == path and calls[0] < count:
            calls[0] += 1
            raise PermissionError(5, "doblado")
        return real(source, target)

    return replace, calls


def test_226l_a01_lo_que_guarda_otra_sesion_no_se_pierde(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: s1 mide 600000 y OTRA ya tiene limite e identidad guardados.
    During: otro hilo persiste la identidad B mientras main toma su cerrojo.
    After: ambas escrituras sobreviven y el hilo termina antes de entregar.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    operations = getattr(ctx_tick, "_registry_ops", None)
    if operations is not None:
        monkeypatch.setattr(operations, "LOCK_ATTEMPTS", 400, raising=False)
    original = ctx_tick._atomic_state
    threads: list[threading.Thread] = []

    def atomic_with_competitor(path: Path, data: dict) -> None:
        if not threads:
            thread = threading.Thread(
                target=ctx_tick._persist_identity_cache,
                args=(
                    state,
                    "B",
                    {"native_id": "b-native", "transcript_path": "b.jsonl"},
                    datetime.now(timezone.utc),
                ),
                daemon=True,
            )
            threads.append(thread)
            thread.start()
            thread.join(0.3)
        original(path, data)

    monkeypatch.setattr(ctx_tick, "_atomic_state", atomic_with_competitor)
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    assert len(threads) == 1, f"a-01 hilos={len(threads)}"
    threads[0].join(30)
    captured = capsys.readouterr()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert not threads[0].is_alive(), f"a-01 hilo activo={threads[0].is_alive()}"
    assert rc == 0, f"a-01 rc={rc}"
    assert "s1" in data["sessions"], f"a-01 sessions={data['sessions']}"
    assert data["sessions"].get("OTRA") == _226L_INITIAL_STATE["sessions"]["OTRA"], (
        f"a-01 OTRA={data['sessions'].get('OTRA')}"
    )
    assert "B" in data["identity_cache"], f"a-01 cache={data['identity_cache']}"
    assert (
        data["identity_cache"].get("OTRA")
        == _226L_INITIAL_STATE["identity_cache"]["OTRA"]
    ), f"a-01 identidad OTRA={data['identity_cache'].get('OTRA')}"
    assert captured.out.startswith("CTX_LECTURA code=s1 "), (
        f"a-01 stdout={captured.out}"
    )


def test_226l_a02_sin_cerrojo_no_se_escribe(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: otro actor mantiene tomado el cerrojo del estado.
    During: main intenta guardar una medicion de s1 bajo ese cerrojo.
    After: el tick termina y conserva el fichero original con un aviso.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    before = state.read_bytes()
    lock = state.with_name(f"{state.name}.lock")
    with registry_ops._RegistryLock(lock):
        rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    assert rc == 0, f"a-02 rc={rc}"
    assert captured.out.startswith("CTX_LECTURA code=s1 "), (
        f"a-02 stdout={captured.out}"
    )
    assert "estado no guardado" in captured.err, f"a-02 stderr={captured.err}"
    assert state.read_bytes() == before, f"a-02 bytes={state.read_bytes()!r}"


def test_226l_a03_lectura_fallida_no_borra_en_main(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: todas las lecturas del fichero de estado fallan.
    During: main mide s1 y trata de actualizar el estado compartido.
    After: no propaga el error ni cambia los bytes del estado anterior.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    before = state.read_bytes()
    read, _calls = _226l_read_state_only(state, 10_000)
    monkeypatch.setattr(Path, "read_text", read)
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    assert rc == 0, f"a-03 rc={rc}"
    assert captured.out.startswith("CTX_LECTURA code=s1 "), (
        f"a-03 stdout={captured.out}"
    )
    assert "estado no guardado" in captured.err, f"a-03 main stderr={captured.err}"
    assert state.read_bytes() == before, f"a-03 bytes={state.read_bytes()!r}"


def test_226l_a03_lectura_fallida_no_borra_en_identidad(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: el estado compartido contiene datos de OTRA y su lectura falla.
    During: la persistencia de identidad B intenta actualizarlo.
    After: informa el fallo y mantiene el fichero byte a byte.
    """
    _roster, _registry, state = _226l_case(tmp_path, monkeypatch)
    before = state.read_bytes()
    read, _calls = _226l_read_state_only(state, 10_000)
    monkeypatch.setattr(Path, "read_text", read)
    ctx_tick._persist_identity_cache(
        state,
        "B",
        {"native_id": "b-native", "transcript_path": "b.jsonl"},
        datetime.now(timezone.utc),
    )
    captured = capsys.readouterr()
    assert "estado no guardado" in captured.err, f"a-03 stderr={captured.err}"
    assert state.read_bytes() == before, f"a-03 bytes={state.read_bytes()!r}"


def test_226l_a04_fallo_breve_al_leer(tmp_path: Path, capsys, monkeypatch) -> None:
    """Before: las dos primeras lecturas del estado fallan y luego funcionan.
    During: se dobla _identity_cache_entry y los dos errores caen en el estado.
    After: s1 y OTRA quedan guardadas y no se informa estado no guardado.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    read, calls = _226l_read_state_only(state, 2)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(
        ctx_tick, "_identity_cache_entry", lambda *args: None, raising=False
    )
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    monkeypatch.undo()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert rc == 0, f"a-04 rc={rc}"
    assert "s1" in data["sessions"], f"a-04 sessions={data['sessions']}"
    assert data["sessions"].get("OTRA") == _226L_INITIAL_STATE["sessions"]["OTRA"], (
        f"a-04 OTRA={data['sessions'].get('OTRA')}"
    )
    assert (
        data["identity_cache"].get("OTRA")
        == _226L_INITIAL_STATE["identity_cache"]["OTRA"]
    ), f"a-04 identidad OTRA={data['identity_cache'].get('OTRA')}"
    assert calls[0] == 2, f"a-04 lecturas_consumidas={calls[0]}"
    assert "estado no guardado" not in captured.err, f"a-04 stderr={captured.err}"


def test_226l_a04_fallo_breve_al_reemplazar(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: los dos primeros reemplazos del estado fallan y luego funcionan.
    During: main repite el reemplazo atomico sin abandonar la medicion.
    After: s1 y OTRA quedan guardadas y se consumen dos fallos.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    replace, calls = _226l_replace_state_only(ctx_tick, state, 2)
    monkeypatch.setattr(ctx_tick.os, "replace", replace)
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert rc == 0, f"a-04 rc={rc}"
    assert "s1" in data["sessions"], f"a-04 sessions={data['sessions']}"
    assert data["sessions"].get("OTRA") == _226L_INITIAL_STATE["sessions"]["OTRA"], (
        f"a-04 OTRA={data['sessions'].get('OTRA')}"
    )
    assert (
        data["identity_cache"].get("OTRA")
        == _226L_INITIAL_STATE["identity_cache"]["OTRA"]
    ), f"a-04 identidad OTRA={data['identity_cache'].get('OTRA')}"
    assert calls[0] == 2, f"a-04 reemplazos_consumidos={calls[0]}"
    assert "estado no guardado" not in captured.err, f"a-04 stderr={captured.err}"


def test_226l_a05_no_poder_reemplazar_no_tumba_el_tick(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: cada reemplazo del fichero de estado falla con PermissionError.
    During: main agota los reintentos mientras completa la medicion de s1.
    After: devuelve rc 0, avisa y conserva el estado anterior.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    before = state.read_bytes()
    replace, calls = _226l_replace_state_only(ctx_tick, state, 10_000)
    monkeypatch.setattr(ctx_tick.os, "replace", replace)
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    assert rc == 0, f"a-05 rc={rc}"
    assert "tramo=600000" in captured.out, f"a-05 stdout={captured.out}"
    assert "estado no guardado" in captured.err, f"a-05 stderr={captured.err}"
    assert state.read_bytes() == before, f"a-05 bytes={state.read_bytes()!r}"
    assert calls[0] == 10, f"a-05 reemplazos_consumidos={calls[0]}"


@pytest.mark.parametrize(
    ("initial", "invalid"),
    ((None, False), ("{a medias", True), ("[1]", True)),
    ids=["sin_fichero", "cortado", "lista"],
)
def test_226l_a06_vacio_solo_si_no_hay_o_no_vale(
    tmp_path: Path, capsys, monkeypatch, initial: str | None, invalid: bool
) -> None:
    """Before: el estado falta o contiene JSON invalido/no objeto.
    During: main mide s1 y crea un estado inicial cuando procede.
    After: solo s1 queda guardada y el aviso coincide; sin_fichero es control verde en BASE.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch, previous=False)
    if initial is not None:
        state.write_text(initial, encoding="utf-8")
    rc = ctx_tick.main(_args(tmp_path, roster, registry))
    captured = capsys.readouterr()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert rc == 0, f"a-06 rc={rc}"
    assert list(data["sessions"]) == ["s1"], f"a-06 sessions={data['sessions']}"
    assert ("estado invalido" in captured.err) is invalid, f"a-06 stderr={captured.err}"


def test_226l_a07_consulta_urgente_con_el_cerrojo_libre(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: hay tres lecturas sin asistente en cubos de diez minutos.
    During: el aviso intenta tomar el cerrojo y leer la cuenta de s1.
    After: el aviso observa cuenta cero porque el cambio ya solto el cerrojo.
    """
    roster, registry, state = _226l_case(tmp_path, monkeypatch)
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "CO-27"}}) + "\n",
        encoding="utf-8",
    )
    alerts: list[int | str] = []

    def alert(args, key, message, level="URGENTE"):
        if key == "ctx_tick_consulta:s1":
            try:
                with registry_ops._RegistryLock(state.with_name(f"{state.name}.lock")):
                    alerts.append(
                        json.loads(state.read_text(encoding="utf-8"))["sessions"]["s1"][
                            "count"
                        ]
                    )
            except Exception as exc:
                alerts.append(type(exc).__name__)
        return 0

    monkeypatch.setattr(ctx_tick, "_alert", alert)
    for now in ("10:00", "10:10", "10:20"):
        rc = ctx_tick.main(
            _args(tmp_path, roster, registry, "--now", f"2026-12-07T{now}:00")
        )
        assert rc == 0, f"a-07 rc={rc} now={now}"
    capsys.readouterr()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert alerts == [0], f"a-07 alertas={alerts}"
    assert data["sessions"].get("OTRA") == _226L_INITIAL_STATE["sessions"]["OTRA"], (
        f"a-07 OTRA={data['sessions'].get('OTRA')}"
    )
    assert (
        data["identity_cache"].get("OTRA")
        == _226L_INITIAL_STATE["identity_cache"]["OTRA"]
    ), f"a-07 identidad OTRA={data['identity_cache'].get('OTRA')}"


def test_226m_hito_con_identidad_guarda_el_limite_del_relevo(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: s1 mide 600000 por identidad y OTRA ya tiene su limite guardado.
    During: dos ticks en franjas distintas, los dos en HITO.
    After: el limite de s1 queda guardado, conserva la generacion de la primera
        lectura, y lo de OTRA no cambia.
    """
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    transcript = next((claude_home / "projects").rglob("*.jsonl"))
    text = transcript.read_text(encoding="utf-8")
    assert text.count('"input_tokens": 1000,') == 1
    transcript.write_text(
        text.replace('"input_tokens": 1000,', '"input_tokens": 600000,'),
        encoding="utf-8",
    )
    state = tmp_path / "ops" / "ctx_tick_state.json"
    state.write_text(json.dumps(_226L_INITIAL_STATE), encoding="utf-8")
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 0)
    args = _identity_args(roster, registry, tmp_path, database, claude_home)
    args = args[: args.index("--marker")]
    entries = []
    for now in ("2026-12-10T12:01:00", "2026-12-10T12:20:00"):
        rc = ctx_tick.main([*args, "--now", now])
        output = capsys.readouterr().out
        assert rc == 0
        assert "estado=HITO" in output, output
        assert "fuente=identidad" in output, output
        data = json.loads(state.read_text(encoding="utf-8"))
        for part in ("sessions", "identity_cache"):
            assert data[part]["OTRA"] == _226L_INITIAL_STATE[part]["OTRA"], part
        entries.append(data["sessions"]["s1"])
    first, second = entries
    assert first["pico"] == 600_000
    assert first["entrega_confirmada"] is True
    assert first["limite_persistido"]["motivo"] == "umbral_hito"
    assert first["limite_persistido"]["generacion"]
    assert (
        second["limite_persistido"]["generacion"]
        == first["limite_persistido"]["generacion"]
    )
    assert second["limite_persistido"]["ts"] != first["limite_persistido"]["ts"]


def _226n_case(
    tmp_path: Path, usage: int
) -> tuple[list[str], Path, Path, dict[str, object]]:
    """Before: tmp_path vacio y el uso que debe medir la sesion s1.
    During: monta la identidad y un estado con el limite guardado de OTRA.
    After: devuelve argumentos sin marcador, el estado, la transcripcion y las sesiones.
    """
    roster, registry, database, claude_home = _identity_setup(tmp_path)
    roster.write_text(
        json.dumps({"ctx_umbrales": {"prepare_at": 400_000}}), encoding="utf-8"
    )
    transcript = next((claude_home / "projects").rglob("*.jsonl"))
    text = transcript.read_text(encoding="utf-8")
    assert text.count('"input_tokens": 1000,') == 1, "n-00 input token fixture"
    transcript.write_text(
        text.replace('"input_tokens": 1000,', f'"input_tokens": {usage},'),
        encoding="utf-8",
    )
    initial = json.loads(json.dumps(_226L_INITIAL_STATE))
    state = tmp_path / "ops" / "ctx_tick_state.json"
    state.write_text(json.dumps(initial), encoding="utf-8")
    args = _identity_args(roster, registry, tmp_path, database, claude_home)
    return args[: args.index("--marker")], state, transcript, initial["sessions"]


def test_226n_el_limite_se_guarda_aunque_falle_el_aviso(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Before: s1 llega al limite, medido por identidad, y el aviso no se entrega.
    During: un tick con el aviso fallido y otro, en otra franja, con el aviso bueno.
    After: el relevo acepta el limite desde el primero; el segundo confirma la entrega
        y conserva la generacion.
    """
    args, state, _transcript, sessions = _226n_case(tmp_path, 600_000)
    notified: list[str] = []
    monkeypatch.setattr(
        ctx_tick, "_notify_user", lambda _a, text: notified.append(text)
    )
    relevo_args = SimpleNamespace(
        ops_dir=state.parent, limite_declarado=None, orden_usuario=None, prueba=None
    )
    entries = []
    for alert_rc, now in ((2, "2026-12-10T12:01:00"), (0, "2026-12-10T12:20:00")):
        monkeypatch.setattr(ctx_tick, "_alert", lambda *_args, rc=alert_rc: rc)
        assert ctx_tick.main([*args, "--now", now]) == 0, "n-01 rc"
        output = capsys.readouterr().out
        assert "estado=HITO" in output, f"n-01 {output}"
        assert "motivo=umbral_hito" in output, f"n-01 {output}"
        assert f"aviso={'ok' if alert_rc == 0 else 'fallido'} " in output, (
            f"n-02 {output}"
        )
        data = json.loads(state.read_text(encoding="utf-8"))["sessions"]
        assert data["OTRA"] == sessions["OTRA"], f"n-01 {data['OTRA']}"
        assert paquete_relevo._limit(relevo_args, ("s1",)) == (
            "umbral_hito",
            "600000",
        ), "n-01 relevo"
        entries.append(data["s1"])
        assert len(notified) == 1, f"n-02 {notified}"
    first, second = entries
    assert first["entrega_confirmada"] is False, f"n-02 {first}"
    assert second["entrega_confirmada"] is True, f"n-03 {second}"
    assert (
        second["limite_persistido"]["generacion"]
        == first["limite_persistido"]["generacion"]
    ), "n-03 generacion"


@pytest.mark.parametrize(
    "case", ["ok", "prepara", "obsoleta", "discrepa", "cache", "marcador"]
)
def test_226n_las_demas_lecturas_siguen_en_fallo(
    tmp_path: Path, capsys, monkeypatch, case: str
) -> None:
    """Before: el aviso no se entrega y la lectura no es un limite fiable.
    During: un tick por cada forma de no serlo.
    After: sale FALLO, se avisa en local y las sesiones guardadas no cambian.
    """
    usage = {"ok": 1_000, "prepara": 450_000}.get(case, 600_000)
    args, state, transcript, sessions = _226n_case(tmp_path, usage)
    now = "2026-12-10T14:01:00" if case == "obsoleta" else "2026-12-10T12:01:00"
    source = "identidad"
    if case == "discrepa":
        args += ["--marker", "CO-299"]
    elif case == "cache":
        source = "cache"
        args[args.index("thread-1")] = "thread-ausente"
        data = json.loads(state.read_text(encoding="utf-8"))
        data["identity_cache"]["s1"] = {
            "native_id": transcript.stem,
            "transcript_path": str(transcript),
            "project_dir": str(transcript.parent),
            "verified_at": datetime.fromisoformat(now)
            .astimezone(timezone.utc)
            .isoformat(),
        }
        state.write_text(json.dumps(data), encoding="utf-8")
    elif case == "marcador":
        source = "marker"
        args[args.index("thread-1")] = "thread-ausente"
        args += ["--marker", "RELEVO APLICADO", "--project-dir", str(transcript.parent)]
        moment = datetime.fromisoformat(now).timestamp()
        os.utime(transcript, (moment, moment))
    notified: list[str] = []
    monkeypatch.setattr(
        ctx_tick, "_notify_user", lambda _a, text: notified.append(text)
    )
    monkeypatch.setattr(ctx_tick, "_alert", lambda *_args: 2)
    assert ctx_tick.main([*args, "--now", now]) == 0, "n-04 rc"
    output = capsys.readouterr().out
    assert f"fuente={source} " in output, f"n-04 {output}"
    assert "estado=FALLO" in output, f"n-04 {output}"
    assert "motivo=entrega_aviso_fallida" in output, f"n-04 {output}"
    assert len(notified) == 1, f"n-04 {notified}"
    data = json.loads(state.read_text(encoding="utf-8"))["sessions"]
    assert data == sessions, f"n-04 {data}"
