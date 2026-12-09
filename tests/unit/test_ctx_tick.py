"""Pruebas del tick de medición de contexto WOT-2026-226e."""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime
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
    assert "motivo=binding_obsoleto" in output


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
        "s1" not in json.loads(_state(tmp_path).read_text(encoding="utf-8"))["sessions"]
    )


def test_alert_rc10_is_limited(tmp_path: Path, capsys, monkeypatch) -> None:
    roster, registry = _setup(tmp_path)
    monkeypatch.setattr(ctx_tick, "_alert", lambda *args: 10)
    ctx_tick.main(_args(tmp_path, roster, registry))
    output = capsys.readouterr().out
    assert "estado=OK" in output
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


def test_marker_is_required_by_argparse(tmp_path: Path) -> None:
    try:
        ctx_tick.main(["--project-dir", str(tmp_path)])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("argparse debia rechazar marker ausente")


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
    assert created == {"ops/ctx_tick_state.json"}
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
        assert f"estado={expected}" in capsys.readouterr().out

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
    assert "estado=PREPARA" in output or "estado=HITO" in output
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
    assert "motivo=umbral_prepare" in output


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
