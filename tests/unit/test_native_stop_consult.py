#!/usr/bin/env python3
"""Tests productivos para WOT-2026-215b.

Before: cada caso crea un vuelo y un transcript sinteticos bajo ``tmp_path``.
During: ejecuta el hook como proceso real o llama a los CLIs nuevos.
After: verifica decisiones, telemetria, aislamiento de salidas y controles
negativos sin leer transcripts reales ni el estado real de T3.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "native_stop_hook.py"
MODE_CLI = ROOT / "scripts" / "flight" / "stop_consult_mode.py"
PAUSE_CLI = ROOT / "scripts" / "flight" / "stop_consult_pause.py"
ROSTER_CHECK = ROOT / "scripts" / "check_roster_matches_acting_thread.py"
FIXTURE = Path(__file__).parent / "fixtures" / "stop_consult_turns.jsonl"
sys.path.insert(0, str(ROOT / ".agent" / "hooks"))
import native_stop_hook  # noqa: E402, I001

CONSULT_REASON = (
    "BARRERA DE PARADA (WOT-2026-215b): no dejas nada que te responda. Haz una: "
    "(1) ejecuta ya el siguiente paso de tu cola dejando un respondedor "
    "(delegate_task async, schedule_task o tarea en segundo plano); (2) consulta "
    "a tu supervisora con t3_thread_send a <threadId de active_roles.supervisor> "
    "con CONSULTA_SEGUIR_PARAR: <ultima accion> | <cola>, y lanza un temporizador "
    "en segundo plano de 600 s."
)
OPENING_TEXT = (
    '[T3 Code: the agent in T3 thread "mcp:sup-thread" sent this message, not the user.]\n\n'
    "CELDA puesto=co familia_autor=claude\n"
    "Eres CO-123, ejecuta el siguiente paso."
)


def _run_hook(payload: str, cwd: Path, hook: Path = HOOK, *, env=None):
    """Before: payload JSON o texto; During: ejecuta el hook; After: devuelve rc, JSON y stderr."""
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(hook)],
        input=payload.encode("utf-8"),
        cwd=cwd,
        capture_output=True,
        env=env,
    )
    stdout = proc.stdout.decode("utf-8").strip()
    return (
        proc.returncode,
        json.loads(stdout) if stdout else {},
        proc.stderr.decode("utf-8"),
    )


def _roster() -> dict:
    """Before: none; During: creates a minimal active roster; After: returns it."""
    return {
        "active_roles": {
            "orquestador": {
                "session_code": "CO-123",
                "estado": "ACTIVO",
                "threadId": "mcp:orq-thread",
                "version": 1,
                "predecessor_threadId": "mcp:sup-thread",
            },
            "supervisor": {
                "threadId": "mcp:sup-thread",
                "version": 7,
            },
        }
    }


def _make_flight(tmp_path: Path, mode: str = "block", *, token: str | None = None):
    """Before: tmp_path is empty; During: creates repo markers, flight and roster; After: (root, flight)."""
    root = tmp_path / "repo"
    flight = root / ".agent" / "runtime" / "flight" / "flight-1"
    (root / ".claude").mkdir(parents=True)
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text(
        json.dumps(_roster()), encoding="utf-8", newline="\n"
    )
    state = {
        "mode": mode,
        "canary_token": token,
        "set_at": datetime.now(timezone.utc).isoformat(),
        "set_by": "test",
    }
    (flight / "stop_consult_mode.json").write_text(
        json.dumps(state), encoding="utf-8", newline="\n"
    )
    return root, flight


def _turn_rows(*, delegate: bool = False, schedule: bool = False):
    """Before: optional accredited tool; During: builds rows with user prompt ids only; After: returns one positional turn."""
    rows = [
        {
            "type": "user",
            "promptId": "p-1",
            "timestamp": "2026-11-26T10:00:00.000Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": OPENING_TEXT}],
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-11-26T10:00:01.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Anuncio el paso siguiente y cierro."}
                ],
            },
        },
    ]
    if delegate or schedule:
        tool_name = "delegate_task" if delegate else "schedule_task"
        tool_id = "tool-1"
        rows.extend(
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-11-26T10:00:02.000Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": tool_id,
                                "name": tool_name,
                                "input": {"mode": "async"} if delegate else {},
                            }
                        ],
                    },
                },
                {
                    "type": "user",
                    "promptId": "p-1",
                    "timestamp": "2026-11-26T10:00:03.000Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_id,
                                "is_error": False,
                            }
                        ],
                    },
                },
            ]
        )
    return rows


def _write_turn(flight: Path, rows=None):
    """Before: flight exists; During: writes the sanitized turn fixture; After: returns transcript path."""
    transcript = flight / "turn.jsonl"
    if rows is None:
        rows = [
            json.loads(line)
            for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        ]
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    return transcript


def _payload(root: Path, transcript: Path | None = None, **extra):
    """Before: root and optional transcript; During: builds Stop payload; After: returns it."""
    payload = {
        "cwd": str(root),
        "session_id": "session-1",
        "prompt_id": "p-1",
        "transcript_path": str(transcript) if transcript else None,
        "stop_hook_active": False,
        "last_assistant_message": "Cierro porque no hay mas trabajo.",
        "background_tasks": [],
        "session_crons": [],
    }
    payload.update(extra)
    return payload


def _observations(flight: Path) -> list[dict]:
    """Before: flight may have observation JSONL; During: parses it; After: returns records."""
    target = flight / "stop_consult_observations.jsonl"
    if not target.exists():
        return []
    return [
        json.loads(line)
        for line in target.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.parametrize(
    "prior_blocks, mode, kind, expected",
    [
        (0, "block", "plain", "block"),
        (1, "block", "plain", "block"),
        (2, "block", "plain", "block"),
        (3, "block", "plain", "block"),
        (4, "block", "plain", "block"),
        (5, "block", "plain", "tope"),
        (6, "block", "plain", "tope"),
        (0, "observe", "plain", "observe_habria_bloqueado"),
        (0, "canary", "plain", "observe_habria_bloqueado"),
        (0, "canary", "token", "block"),
        (0, "block", "delegate", "continue"),
        (0, "block", "schedule", "continue"),
        (0, "block", "background", "continue"),
        (0, "block", "reentry", "reentrada"),
        (0, "block", "no_transcript", "sin_transcript"),
    ],
)
def test_a12_controls_and_mutants(tmp_path, prior_blocks, mode, kind, expected):  # noqa: C901
    """Before: 15 A12 controls; During: exercises limits and escapes; After: decision and row agree."""
    token = "CANARY-123" if mode == "canary" else None
    root, flight = _make_flight(tmp_path, mode, token=token)
    transcript = _write_turn(flight)
    now = datetime.now(timezone.utc)
    for _index in range(prior_blocks):
        row = {
            "ts": (now - timedelta(minutes=1)).isoformat(),
            "session_id": "session-1",
            "prompt_id": "old",
            "es_orquestadora": True,
            "modo": "block",
            "respondedor": None,
            "pausa": False,
            "decision": "block",
            "motivo": "candidato",
            "has_transcript_path": True,
            "payload_keys": [],
        }
        target = flight / "stop_consult_observations.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row) + "\n")
    rows = None
    payload_extra = {}
    if kind == "delegate":
        rows = _turn_rows(delegate=True)
    elif kind == "schedule":
        rows = _turn_rows(schedule=True)
    elif kind == "background":
        payload_extra["background_tasks"] = [{"id": "timer-1"}]
    elif kind == "token":
        rows = _turn_rows()
        rows[0]["message"]["content"][0]["text"] += " CANARY-123"
    elif kind == "reentry":
        payload_extra["stop_hook_active"] = True
    elif kind == "no_transcript":
        transcript = None
    if rows is not None:
        transcript = _write_turn(flight, rows)
    result = native_stop_hook._decide(_payload(root, transcript, **payload_extra))
    if expected == "block":
        assert result["decision"] == "block"
    else:
        assert result == {"continue": True} or result.get("continue") is True
    row = _observations(flight)[-1]
    if expected in {"tope", "observe_habria_bloqueado", "reentrada", "sin_transcript"}:
        assert row["motivo"] == expected


def test_turno_real_uses_sanitized_fixture_and_blocks(tmp_path):
    """Before: fixture realista; During: runs block mode; After: exactly one block is emitted."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    rc, result, _ = _run_hook(json.dumps(_payload(root, transcript)), root)
    assert rc == 0
    assert result["decision"] == "block"
    assert _observations(flight)[-1]["decision"] == "block"


def test_turno_real_delegate_async_sin_error_continue(tmp_path):
    """Before: same turn with delegate_task async; During: process hook; After: accredited continuation passes."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight, _turn_rows(delegate=True))
    result = _run_hook(json.dumps(_payload(root, transcript)), root)[1]
    assert result == {"continue": True}
    assert _observations(flight)[-1]["respondedor"] == "delegate_async"


def test_delegate_error_is_not_accredited(tmp_path):
    """Before: delegate result is_error=true; During: pairs the real transcript; After: it still blocks."""
    root, flight = _make_flight(tmp_path, "block")
    rows = _turn_rows(delegate=True)
    rows[-1]["message"]["content"][0]["is_error"] = True
    transcript = _write_turn(flight, rows)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"


def test_created_by_user(tmp_path, monkeypatch):
    """Before: SQLite synthetic store says createdBy=user; During: runs A16; After: turn is exempted."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    db = tmp_path / "statev2.sqlite"
    _make_store(db, "user")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "turno_de_usuario"


def test_created_by_user_agent_blocks(tmp_path, monkeypatch):
    """Before: store candidate is agent; During: A16 does not exempt; After: block remains."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    db = tmp_path / "statev2.sqlite"
    _make_store(db, "agent")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"
    assert _observations(flight)[-1]["motivo"] == "candidato"


def test_created_by_user_ilegible_store_no_medido_origen(tmp_path, monkeypatch):
    """Before: message table is absent from a valid store; During: A16 fails open; After: decision keeps a no_medido_origen note."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    db = tmp_path / "statev2.sqlite"
    _make_store(db, "agent")
    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE orchestration_v2_projection_messages")
    connection.commit()
    connection.close()
    monkeypatch.setenv("T3_STATE_DB", str(db))
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"
    assert _observations(flight)[-1]["nota"] == "no_medido_origen"


def test_created_by_user_time_window(tmp_path, monkeypatch):
    """Before: matching text is old or recent; During: applies the two-hour store window; After: only recent user origin exempts."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    db = tmp_path / "statev2.sqlite"
    _make_store(db, "user", created_at="2026-11-26T07:00:00.000Z")
    monkeypatch.setenv("T3_STATE_DB", str(db))
    old = native_stop_hook._decide(_payload(root, transcript))
    assert old["decision"] == "block"
    assert _observations(flight)[-1]["nota"] == "no_medido_origen"
    db.unlink()
    _make_store(db, "user", created_at="2026-11-26T09:30:00.000Z")
    recent = native_stop_hook._decide(_payload(root, transcript))
    assert recent == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "turno_de_usuario"


def test_pause_hasta_respects_minutos_and_now(tmp_path):
    """Before: pauses vary duration and current horizon; During: checks each bound independently; After: only a legitimate pause validates."""
    _root, flight = _make_flight(tmp_path, "block")
    now = datetime.now(timezone.utc)
    roster = json.loads((flight / "flight_roster.json").read_text())

    def write_pause(set_at: datetime, until: datetime, minutes: int) -> None:
        """Before: pause timestamps; During: writes one synthetic pause; After: hook can validate that exact file."""
        (flight / "stop_consult_pause.json").write_text(
            json.dumps(
                {
                    "hasta": until.isoformat(),
                    "epoca": "7",
                    "supervisor_threadId": "mcp:sup-thread",
                    "set_at": set_at.isoformat(),
                    "minutos": minutes,
                    "consulta": "espera",
                    "acting_thread": "mcp:sup-thread",
                }
            ),
            encoding="utf-8",
        )

    # C3a discriminant: current horizon is valid, declared duration is not.
    write_pause(now, now + timedelta(minutes=50), 10)
    assert not native_stop_hook._consult_pause_valid(flight, roster)

    # C3b discriminant: declared duration is valid, current horizon is not.
    future_set = now + timedelta(hours=2)
    write_pause(future_set, future_set + timedelta(minutes=30), 30)
    assert not native_stop_hook._consult_pause_valid(flight, roster)

    # Positive control: both bounds are valid.
    write_pause(now, now + timedelta(minutes=30), 30)
    assert native_stop_hook._consult_pause_valid(flight, roster)


def _make_store(
    path: Path,
    created_by: str,
    *,
    duplicate: bool = False,
    created_at: str = "2026-11-26T10:00:00.000Z",
):
    """Before: path is unused; During: creates message and provider-thread schemas; After: file is queryable read-only."""
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
          message_id TEXT, thread_id TEXT, run_id TEXT, node_id TEXT,
          role TEXT, created_at TEXT, updated_at TEXT, streaming INTEGER,
          payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
          thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
          provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, driver TEXT,
          payload_json TEXT
        );
        """
    )
    message = {
        "createdBy": created_by,
        "creationSource": "web",
        "text": OPENING_TEXT,
    }
    rows = 2 if duplicate else 1
    for index in range(rows):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"message-{index}",
                "orq-thread",
                "run-1",
                "node-1",
                "user",
                created_at,
                created_at,
                0,
                json.dumps(message),
            ),
        )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        ("orq-thread", "2026-11-26T09:00:00.000Z", "2026-11-26T10:00:00.000Z", None),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
        (
            "provider-1",
            "orq-thread",
            "claudeAgent",
            json.dumps(
                {
                    "nativeThreadRef": {
                        "driver": "claudeAgent",
                        "nativeId": "session-1",
                        "strength": "strong",
                    }
                }
            ),
        ),
    )
    connection.commit()
    connection.close()


def _set_provider_rows(path: Path, rows) -> None:
    """Before: provider table exists; During: replaces rows with arbitrary payload values; After: only requested identities remain."""
    connection = sqlite3.connect(path)
    connection.execute("DELETE FROM orchestration_v2_projection_provider_threads")
    for index, (thread_id, payload_json) in enumerate(rows):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
            (f"provider-{index}", thread_id, "claudeAgent", payload_json),
        )
    connection.commit()
    connection.close()


@pytest.fixture(autouse=True)
def _synthetic_state_store(tmp_path, monkeypatch):
    """Before: test has an isolated tmp_path; During: creates the measured T3 schema; After: no test can fall back to the user store."""
    database = tmp_path / "default-statev2.sqlite"
    _make_store(database, "agent")
    monkeypatch.setenv("T3_STATE_DB", str(database))


def test_telemetry_fields(tmp_path):
    """Before: ordinary candidate; During: records one row; After: privacy-safe fields are complete."""
    root, flight = _make_flight(tmp_path, "observe")
    transcript = _write_turn(flight)
    payload = _payload(root, transcript, private_message="must-not-be-recorded")
    native_stop_hook._decide(payload)
    row = _observations(flight)[-1]
    assert set(
        (
            "ts",
            "session_id",
            "prompt_id",
            "es_orquestadora",
            "modo",
            "respondedor",
            "pausa",
            "decision",
            "motivo",
            "has_transcript_path",
            "payload_keys",
        )
    ) <= set(row)
    assert row["payload_keys"] == sorted(payload)
    assert "must-not-be-recorded" not in json.dumps(row)


def test_vuelo_ambiguo(tmp_path):
    """Before: two flights; During: compares off and active modes; After: warning only for active ambiguity."""
    for label, modes, expected_warning in (
        ("off", ("off", "off"), False),
        ("active", ("observe", "off"), True),
    ):
        root, first = _make_flight(tmp_path / label, modes[0])
        second = root / ".agent" / "runtime" / "flight" / "flight-2"
        second.mkdir()
        (second / "flight_roster.json").write_text(
            json.dumps(_roster()), encoding="utf-8"
        )
        (second / "stop_consult_mode.json").write_text(
            json.dumps({"mode": modes[1]}), encoding="utf-8"
        )
        transcript = _write_turn(first)
        rc, result, stderr = _run_hook(json.dumps(_payload(root, transcript)), root)
        assert rc == 0
        assert result == {"continue": True}
        literal = "native_stop_hook: vuelo_ambiguo; consulta de parada omitida"
        assert (literal in stderr) is expected_warning
        assert not list(root.rglob("stop_consult_observations.jsonl"))


def test_stop_hook_active(tmp_path):
    """Before: active reentry flag; During: calls consult branch; After: no block and reentry telemetry."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript, stop_hook_active=True))
    assert result == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "reentrada"


def test_escape_segundo_cierre(tmp_path):
    """Before: same session has a recent block; During: second active Stop enters reentry; After: escape_segundo_cierre is recorded."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    first = native_stop_hook._decide(_payload(root, transcript))
    second = native_stop_hook._decide(_payload(root, transcript, stop_hook_active=True))
    assert first["decision"] == "block"
    assert second == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "escape_segundo_cierre"


def test_reason_literal():
    """Before: source exposes the contract constant; During: compares emitted text; After: literal is exact."""
    assert native_stop_hook._CONSULT_REASON == CONSULT_REASON


def test_fail_open_process_cases(tmp_path):
    """Before: malformed stdin variants; During: process hook with a flight; After: rc 0 and continue."""
    root, flight = _make_flight(tmp_path, "block")
    cases = ["", "not-json", json.dumps({"cwd": str(root), "stop_hook_active": False})]
    for raw in cases:
        rc, result, _ = _run_hook(raw, root)
        assert rc == 0
        assert result == {"continue": True}
    assert len(_observations(flight)) == 3
    assert all(row["decision"] == "no_medido" for row in _observations(flight))


def test_mode_cli_four_modes_and_invalid(tmp_path):
    """Before: explicit flight dir; During: uses on/off/status; After: four modes and invalid rejection are measured."""
    root, flight = _make_flight(tmp_path, "off")
    for mode in ("off", "observe", "block"):
        args = [
            sys.executable,
            str(MODE_CLI),
            "on",
            "--flight-dir",
            str(flight),
            "--mode",
            mode,
        ]
        proc = subprocess.run(args, cwd=root, capture_output=True, text=True)
        assert proc.returncode == 0
        assert (
            json.loads((flight / "stop_consult_mode.json").read_text())["mode"] == mode
        )
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "on",
            "--flight-dir",
            str(flight),
            "--mode",
            "canary",
            "--canary-token",
            "T",
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert (
        json.loads((flight / "stop_consult_mode.json").read_text())["mode"] == "canary"
    )
    before = (flight / "stop_consult_mode.json").read_text()
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "on",
            "--flight-dir",
            str(flight),
            "--mode",
            "bogus",
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert (flight / "stop_consult_mode.json").read_text() == before


@pytest.mark.parametrize("token", ["", " "])
def test_canary_token_vacio(tmp_path, token):
    """Before: canary token is empty or whitespace; During: validates CLI and hook defense; After: rc 2/no write and observe behavior."""
    label = "empty" if token == "" else "space"
    root, flight = _make_flight(tmp_path / label, "block")
    mode_path = flight / "stop_consult_mode.json"
    before = mode_path.read_text()
    cli = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "on",
            "--flight-dir",
            str(flight),
            "--mode",
            "canary",
            "--canary-token",
            token,
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert cli.returncode == 2
    assert mode_path.read_text() == before
    mode_path.write_text(
        json.dumps(
            {
                "mode": "canary",
                "canary_token": token,
                "set_at": datetime.now(timezone.utc).isoformat(),
                "set_by": "test",
            }
        ),
        encoding="utf-8",
    )
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "observe_habria_bloqueado"


def test_sin_transcript_integration(tmp_path):
    """Before: active flight lacks transcript/prompt; During: calls _decide twice; After: both decisions record sin_transcript."""
    root, flight = _make_flight(tmp_path, "block")
    first = native_stop_hook._decide(_payload(root, None))
    second = native_stop_hook._decide(_payload(root, None, prompt_id=""))
    assert first == {"continue": True}
    assert second == {"continue": True}
    assert [row["motivo"] for row in _observations(flight)[-2:]] == [
        "sin_transcript",
        "sin_transcript",
    ]


def test_no_orquestadora_integration(tmp_path):
    """Before: session is not the provider identity in the roster thread; During: calls _decide; After: continue/no_orquestadora is recorded."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight, _turn_rows())
    result = native_stop_hook._decide(
        _payload(root, transcript, session_id="session-ajena")
    )
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["motivo"] == "no_orquestadora"
    assert row["es_orquestadora"] is False


def test_orquestadora_no_activa_integration(tmp_path):
    """Before: roster CO is inactive; During: calls _decide; After: no_medido/orquestadora_no_activa is recorded."""
    root, flight = _make_flight(tmp_path, "block")
    roster = json.loads((flight / "flight_roster.json").read_text())
    roster["active_roles"]["orquestador"]["estado"] = "INACTIVO"
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["decision"] == "no_medido"
    assert row["motivo"] == "orquestadora_no_activa"


def test_excepcion_integration(tmp_path, monkeypatch):
    """Before: responder probe raises inside active branch; During: calls _decide; After: fail-open/no_medido excepcion is recorded."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)

    def explode(*_args):
        """Before: responder arguments; During: raises a real runtime error; After: outer branch must fail open."""
        raise RuntimeError("synthetic responder failure")

    monkeypatch.setattr(native_stop_hook, "_consult_tool_respondedor", explode)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["decision"] == "no_medido"
    assert row["motivo"] == "excepcion"


def test_pause_valid_integrated(tmp_path):
    """Before: valid pause file; During: calls _decide; After: continue and pause telemetry are emitted."""
    root, flight = _make_flight(tmp_path, "block")
    now = datetime.now(timezone.utc)
    (flight / "stop_consult_pause.json").write_text(
        json.dumps(
            {
                "hasta": (now + timedelta(minutes=30)).isoformat(),
                "epoca": "7",
                "supervisor_threadId": "mcp:sup-thread",
                "set_at": now.isoformat(),
                "minutos": 30,
                "consulta": "espera",
                "acting_thread": "mcp:sup-thread",
            }
        ),
        encoding="utf-8",
    )
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["motivo"] == "pausa"
    assert row["pausa"] is True


def test_consulta_viva_espera_temporizador(tmp_path, monkeypatch):
    """Before: first close accredits supervisor consultation; During: second _decide sees the live row; After: waits without a second reason."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    with monkeypatch.context() as patched:
        patched.setattr(
            native_stop_hook,
            "_consult_tool_respondedor",
            lambda *_args: "consulta_supervisora",
        )
        first = native_stop_hook._decide(_payload(root, transcript))
    assert first == {"continue": True}
    assert _observations(flight)[-1]["respondedor"] == "consulta_supervisora"
    second = native_stop_hook._decide(_payload(root, transcript))
    assert second == {"continue": True}
    assert _observations(flight)[-1]["motivo"] == "espera_temporizador"


def test_tope_ignora_bloqueos_fuera_de_ventana(tmp_path):
    """Before: five same-session blocks are 90 minutes old; During: applies the 60-minute window; After: the new close blocks, not tope."""
    root, flight = _make_flight(tmp_path, "block")
    old = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
    target = flight / "stop_consult_observations.jsonl"
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for _index in range(5):
            handle.write(
                json.dumps(
                    {
                        "ts": old,
                        "session_id": "session-1",
                        "prompt_id": "old",
                        "decision": "block",
                        "respondedor": None,
                    }
                )
                + "\n"
            )
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"
    assert _observations(flight)[-1]["motivo"] == "candidato"


def test_mode_status_report_keys(tmp_path):
    """Before: report contains recent counters; During: invokes status --report; After: exact key set is stable."""
    root, flight = _make_flight(tmp_path, "observe")
    target = flight / "stop_consult_observations.jsonl"
    target.write_text(
        json.dumps(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "decision": "no_medido",
                "motivo": "escape_segundo_cierre",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "status",
            "--report",
            "--flight-dir",
            str(flight),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert set(report) == {
        "modo",
        "no_medido",
        "topes",
        "escapes",
        "paradas",
        "paradas_coordinadora",
        "ventana_h",
        "rc",
        "aviso",
    }
    assert report["ventana_h"] == 24
    assert report["rc"] == 0
    assert report["paradas"] == 1
    assert report["paradas_coordinadora"] == 0
    assert report["aviso"] == "0 coordinadoras reconocidas"


def test_status_report_skips_corrupt_jsonl_line(tmp_path):
    """Before: JSONL has one corrupt middle line; During: status reports valid rows; After: rc 0 and exact keys remain."""
    root, flight = _make_flight(tmp_path, "observe")
    target = flight / "stop_consult_observations.jsonl"
    rows = [
        {"ts": datetime.now(timezone.utc).isoformat(), "decision": "no_medido"},
        "{not-json",
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "decision": "tope",
            "motivo": "escape_segundo_cierre",
        },
    ]
    target.write_text(
        "\n".join(item if isinstance(item, str) else json.dumps(item) for item in rows)
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "status",
            "--report",
            "--flight-dir",
            str(flight),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert set(report) == {
        "modo",
        "no_medido",
        "topes",
        "escapes",
        "paradas",
        "paradas_coordinadora",
        "ventana_h",
        "rc",
        "aviso",
    }
    assert report["no_medido"] == 1
    assert report["topes"] == 1
    assert report["escapes"] == 1
    assert report["paradas"] == 2
    assert report["paradas_coordinadora"] == 0
    assert report["aviso"] == "0 coordinadoras reconocidas"
    assert "corrupta" in proc.stderr


def test_observations_use_tail_and_rotate(tmp_path):
    """Before: large observation JSONL; During: counts tail and rotates on append; After: valid bounded log retains new row."""
    _root, flight = _make_flight(tmp_path, "block")
    target = flight / "stop_consult_observations.jsonl"
    old = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": "other",
        "decision": "block",
        "respondedor": None,
    }
    recent = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": "session-1",
        "decision": "block",
        "respondedor": None,
    }
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for _index in range(80000):
            handle.write(json.dumps(old) + "\n")
        handle.write(json.dumps(recent) + "\n")
    assert target.stat().st_size > native_stop_hook.CONSULT_OBSERVATIONS_MAX_BYTES
    assert (
        native_stop_hook._consult_count(
            flight, "session-1", decision="block", window=3600
        )
        == 1
    )
    assert native_stop_hook._consult_recent(
        flight, "session-1", decision="block", window=3600
    )
    payload = _payload(_root, None)
    native_stop_hook._consult_record(
        flight,
        payload,
        "block",
        es_orquestadora=True,
        respondedor=None,
        pausa=False,
        decision="no_medido",
        motivo="rotacion",
        has_transcript_path=False,
    )
    assert target.stat().st_size <= native_stop_hook.CONSULT_OBSERVATIONS_KEEP_BYTES
    parsed = [json.loads(line) for line in target.read_text().splitlines()]
    assert parsed[-1]["motivo"] == "rotacion"


def test_pause_only_supervisor_and_ledger(tmp_path):
    """Before: copied roster/registry; During: sets pause for supervisor and rejects stranger; After: atomic pause plus valid ledger."""
    root, flight = _make_flight(tmp_path, "block")
    (flight / "session_registry.json").write_text(
        json.dumps({"sessions": []}), encoding="utf-8"
    )
    roster = flight / "flight_roster.json"
    good = subprocess.run(
        [
            sys.executable,
            str(PAUSE_CLI),
            "--set",
            "--minutos",
            "10",
            "--consulta",
            "espera",
            "--acting-thread",
            "mcp:sup-thread",
            "--flight-dir",
            str(flight),
            "--roster-path",
            str(roster),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0, good.stderr + good.stdout
    pause = json.loads((flight / "stop_consult_pause.json").read_text())
    assert pause["epoca"] == "7"
    ledger = flight / "comms_ledger.jsonl"
    validator = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "flight" / "validate_ledger.py"),
            "--ledger",
            str(ledger),
        ],
        capture_output=True,
        text=True,
    )
    assert validator.returncode == 0
    tampered = json.loads(roster.read_text())
    tampered["active_roles"]["supervisor"]["threadId"] = "mcp:other"
    roster.write_text(json.dumps(tampered), encoding="utf-8")
    bad = subprocess.run(
        [
            sys.executable,
            str(PAUSE_CLI),
            "--set",
            "--minutos",
            "10",
            "--consulta",
            "espera",
            "--acting-thread",
            "mcp:sup-thread",
            "--flight-dir",
            str(flight),
            "--roster-path",
            str(roster),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0


def test_pause_old_epoch_does_not_exempt(tmp_path):
    """Before: pause has a future expiry but stale epoch; During: validates all authority fields; After: block remains."""
    root, flight = _make_flight(tmp_path, "block")
    now = datetime.now(timezone.utc)
    (flight / "stop_consult_pause.json").write_text(
        json.dumps(
            {
                "hasta": (now + timedelta(minutes=10)).isoformat(),
                "epoca": "6",
                "supervisor_threadId": "mcp:sup-thread",
                "set_at": now.isoformat(),
                "minutos": 10,
                "consulta": "espera",
                "acting_thread": "mcp:sup-thread",
            }
        ),
        encoding="utf-8",
    )
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"


def _make_matrix_root(root: Path, scenario: str) -> Path:
    """Before: empty path; During: builds a synthetic legacy/flight scenario; After: root is ready for both hooks."""
    (root / ".claude").mkdir(parents=True)
    if scenario == "044t":
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
        (root / "seed.txt").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "seed.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-q", "-m", "seed"], check=True
        )
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        sentinel = {
            "baseline_head": head,
            "baseline_status_hash": native_stop_hook.status_hash(status),
            "activated_at": datetime.now(timezone.utc).isoformat(),
        }
        target = root / native_stop_hook.SENTINEL_RELPATH
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(sentinel), encoding="utf-8")
        (root / "mutacion.txt").write_text("cambio\n", encoding="utf-8")
    elif scenario == "160z":
        target = root / native_stop_hook.ESPERA_SENTINEL_RELPATH
        target.parent.mkdir(parents=True)
        target.write_text(
            json.dumps(
                {
                    "mode": "block",
                    "activated_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
    if scenario.startswith("flight"):
        count = 2 if scenario == "flight-two-off" else 1
        flight_root = root / ".agent" / "runtime" / "flight"
        for index in range(count):
            flight = flight_root / f"flight-{index + 1}"
            flight.mkdir(parents=True)
            (flight / "flight_roster.json").write_text(
                json.dumps(_roster()), encoding="utf-8"
            )
            if scenario in {"flight-one-off", "flight-two-off"}:
                (flight / "stop_consult_mode.json").write_text(
                    json.dumps({"mode": "off"}), encoding="utf-8"
                )
    return root


def test_off_is_byte_identical_to_base(tmp_path):
    """Before: off/no-mode roots and legacy payloads; During: runs current and BASE hooks; After: every tuple is byte-identical."""
    scenarios = ("none", "flight-one-no-mode", "flight-one-off", "flight-two-off")
    payload_kinds = (
        "plain",
        "reentry",
        "044t",
        "160z",
        "observe",
        "empty",
        "invalid",
    )
    source = subprocess.run(
        [
            "git",
            "show",
            "46cdcdb697026c9417efa6c4bbc331c2937406ac:.agent/hooks/native_stop_hook.py",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    for scenario in scenarios:
        for kind in payload_kinds:
            current = _make_matrix_root(
                tmp_path / "current" / scenario / kind, scenario
            )
            base = _make_matrix_root(tmp_path / "base" / scenario / kind, scenario)
            base_hook = base / ".agent" / "hooks" / "native_stop_hook.py"
            base_hook.parent.mkdir(parents=True)
            (base / "scripts" / "flight").mkdir(parents=True)
            base_hook.write_bytes(source)
            shutil.copy2(
                ROOT / "scripts" / "flight" / "roster_role_key.py",
                base / "scripts" / "flight" / "roster_role_key.py",
            )
            if kind in {"empty", "invalid"}:
                raw = "" if kind == "empty" else "not-json"
            else:
                payload = _payload(current)
                if kind == "reentry":
                    payload["stop_hook_active"] = True
                elif kind == "044t":
                    payload["last_assistant_message"] = "Cierre sin marcador."
                elif kind == "160z":
                    payload["last_assistant_message"] = "Sigo esperando."
                raw = json.dumps(payload)
            env = None
            if kind == "observe":
                env = {**os.environ, "AGENT_VERIFICATION_MODE": "observe"}
            current_result = _run_hook(raw, current, env=env)
            base_result = _run_hook(
                raw.replace(str(current), str(base)), base, base_hook, env=env
            )
            assert current_result == base_result, (scenario, kind)


def _assert_215d_blocked(root: Path, flight: Path, transcript: Path) -> None:
    """Before: a prepared consultation turn; During: evaluates the hook; After: asserts a blocking candidate."""
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result["decision"] == "block"
    row = _observations(flight)[-1]
    assert row["decision"] == "block"
    assert row["motivo"] == "candidato"


def test_215d_coordinator_recognized_with_real_opening(tmp_path) -> None:
    """Before: fixture has the real opening shape; During: runs the hook; After: coordinator blocks as candidate."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(flight)
    _assert_215d_blocked(root, flight, transcript)
    assert _observations(flight)[-1]["es_orquestadora"] is True


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "text", "text": "traspaso de contexto"}],
        [{"type": "text", "text": "texto cualquiera"}],
        "cadena simple",
        "",
    ],
)
def test_215d_opening_shape_is_irrelevant(tmp_path, content) -> None:
    """Before: opening content varies; During: runs the identity probe; After: every shape remains coordinator candidate."""
    root, flight = _make_flight(tmp_path, "block")
    rows = _turn_rows()
    rows[0]["message"]["content"] = content
    transcript = _write_turn(flight, rows)
    _assert_215d_blocked(root, flight, transcript)
    assert _observations(flight)[-1]["es_orquestadora"] is True


@pytest.mark.parametrize("stored_thread_id", ["orq-thread", "mcp:orq-thread"])
@pytest.mark.parametrize("roster_thread_id", ["orq-thread", "mcp:orq-thread"])
def test_215d_any_thread_row_matches(
    tmp_path, monkeypatch, stored_thread_id, roster_thread_id
) -> None:
    """Before: provider rows contain two native sessions; During: varies both thread spellings; After: both sessions are recognized."""
    root, flight = _make_flight(tmp_path, "block")
    roster = json.loads((flight / "flight_roster.json").read_text())
    roster["active_roles"]["orquestador"]["threadId"] = roster_thread_id
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    db = tmp_path / "identity.sqlite"
    _make_store(db, "agent")
    _set_provider_rows(
        db,
        [
            (
                stored_thread_id,
                json.dumps({"nativeThreadRef": {"nativeId": "session-1"}}),
            ),
            (
                stored_thread_id,
                json.dumps({"nativeThreadRef": {"nativeId": "session-2"}}),
            ),
        ],
    )
    monkeypatch.setenv("T3_STATE_DB", str(db))
    transcript = _write_turn(flight)
    for session_id in ("session-1", "session-2"):
        result = native_stop_hook._decide(
            _payload(root, transcript, session_id=session_id)
        )
        assert result["decision"] == "block"
        row = _observations(flight)[-1]
        assert row["es_orquestadora"] is True
        assert row["motivo"] == "candidato"


@pytest.mark.parametrize(
    "session_id, thread_id",
    [
        ("session-supervisor", "mcp:sup-thread"),
        ("session-relevada", "mcp:old-thread"),
        ("session-ajena", "mcp:foreign-thread"),
    ],
)
def test_215d_other_sessions_are_not_watched(
    tmp_path, monkeypatch, session_id, thread_id
) -> None:
    """Before: target has another roster-related provider identity; During: runs the hook; After: target is explicitly foreign."""
    root, flight = _make_flight(tmp_path, "block")
    roster = json.loads((flight / "flight_roster.json").read_text())
    roster["active_roles"]["orquestador"]["predecessor_threadId"] = "mcp:old-thread"
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    db = tmp_path / "identity.sqlite"
    _make_store(db, "agent")
    _set_provider_rows(
        db,
        [
            ("orq-thread", json.dumps({"nativeThreadRef": {"nativeId": "session-1"}})),
            (thread_id, json.dumps({"nativeThreadRef": {"nativeId": session_id}})),
        ],
    )
    monkeypatch.setenv("T3_STATE_DB", str(db))
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(_payload(root, transcript, session_id=session_id))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is False
    assert row["motivo"] == "no_orquestadora"


def test_215d_foreign_session_with_inactive_coordinator(tmp_path, monkeypatch) -> None:
    """Before: coordinator is inactive and session is foreign; During: evaluates identity first; After: foreign result remains no_orquestadora."""
    root, flight = _make_flight(tmp_path, "block")
    roster = json.loads((flight / "flight_roster.json").read_text())
    roster["active_roles"]["orquestador"]["estado"] = "INACTIVO"
    (flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    db = tmp_path / "identity.sqlite"
    _make_store(db, "agent")
    _set_provider_rows(
        db,
        [
            ("orq-thread", json.dumps({"nativeThreadRef": {"nativeId": "session-1"}})),
            (
                "mcp:foreign-thread",
                json.dumps({"nativeThreadRef": {"nativeId": "session-ajena"}}),
            ),
        ],
    )
    monkeypatch.setenv("T3_STATE_DB", str(db))
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(
        _payload(root, transcript, session_id="session-ajena")
    )
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is False
    assert row["motivo"] == "no_orquestadora"


@pytest.mark.parametrize(
    "case",
    [
        "base_missing",
        "not_sqlite",
        "no_table",
        "without_payload_column",
        "no_thread_row",
        "no_native_id",
        "no_native_ref",
        "invalid_json",
        "unreadable_with_other_session",
        "missing_roster_thread",
        "missing_session_with_no_native_id",
        "null_session",
        "empty_session",
    ],
)
def test_215d_unmeasurable_identity_is_never_a_no(  # noqa: C901
    tmp_path, monkeypatch, case
) -> None:
    """Before: one identity measurement is unavailable; During: evaluates fail-open; After: identity is no_medido, never foreign."""
    root, flight = _make_flight(tmp_path, "block")
    db = tmp_path / "identity.sqlite"
    if case == "base_missing":
        monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "missing.sqlite"))
    else:
        _make_store(db, "agent")
        monkeypatch.setenv("T3_STATE_DB", str(db))
        if case == "not_sqlite":
            db.write_text("not sqlite", encoding="utf-8")
        elif case == "no_table":
            connection = sqlite3.connect(db)
            connection.executescript(
                "DROP TABLE orchestration_v2_projection_provider_threads;"
            )
            connection.commit()
            connection.close()
        elif case == "without_payload_column":
            connection = sqlite3.connect(db)
            connection.execute(
                "DROP TABLE orchestration_v2_projection_provider_threads"
            )
            connection.execute(
                "CREATE TABLE orchestration_v2_projection_provider_threads "
                "(provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, driver TEXT)"
            )
            connection.commit()
            connection.close()
        elif case == "no_thread_row":
            _set_provider_rows(db, [])
        elif case == "no_native_id":
            _set_provider_rows(
                db, [("orq-thread", json.dumps({"nativeThreadRef": {}}))]
            )
        elif case == "no_native_ref":
            _set_provider_rows(db, [("orq-thread", json.dumps({}))])
        elif case == "invalid_json":
            _set_provider_rows(db, [("orq-thread", "not-json")])
        elif case == "unreadable_with_other_session":
            _set_provider_rows(
                db,
                [
                    ("orq-thread", "not-json"),
                    (
                        "orq-thread",
                        json.dumps({"nativeThreadRef": {"nativeId": "session-ajena"}}),
                    ),
                ],
            )
        elif case == "missing_roster_thread":
            roster = json.loads((flight / "flight_roster.json").read_text())
            del roster["active_roles"]["orquestador"]["threadId"]
            (flight / "flight_roster.json").write_text(
                json.dumps(roster), encoding="utf-8"
            )
    session_id = (
        None
        if case in {"missing_session_with_no_native_id", "null_session"}
        else "session-1"
    )
    if case == "empty_session":
        session_id = ""
    if case == "missing_session_with_no_native_id" and db.exists():
        _set_provider_rows(db, [("orq-thread", json.dumps({"nativeThreadRef": {}}))])
    transcript = _write_turn(flight)
    payload = _payload(root, transcript, session_id=session_id)
    if case == "missing_session_with_no_native_id":
        payload.pop("session_id")
    result = native_stop_hook._decide(payload)
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is None
    assert row["decision"] == "no_medido"
    assert row["motivo"] == "identidad_no_medida"


def test_215d_row_without_native_id_does_not_prevent_judging(
    tmp_path, monkeypatch
) -> None:
    """Before: one provider row lacks nativeId and another is valid; During: checks two sessions; After: valid identity yields true or false."""
    root, flight = _make_flight(tmp_path, "block")
    db = tmp_path / "identity.sqlite"
    _make_store(db, "agent")
    _set_provider_rows(
        db,
        [
            ("orq-thread", json.dumps({"nativeThreadRef": {}})),
            ("orq-thread", json.dumps({"nativeThreadRef": {"nativeId": "session-1"}})),
        ],
    )
    monkeypatch.setenv("T3_STATE_DB", str(db))
    transcript = _write_turn(flight)
    recognized = native_stop_hook._decide(_payload(root, transcript))
    assert recognized["decision"] == "block"
    assert _observations(flight)[-1]["es_orquestadora"] is True
    foreign = native_stop_hook._decide(
        _payload(root, transcript, session_id="session-ajena")
    )
    assert foreign == {"continue": True}
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is False
    assert row["motivo"] == "no_orquestadora"


def test_215d_unreadable_roster_judges_nobody(tmp_path) -> None:
    """Before: roster JSON is broken; During: calls consultation; After: nobody is judged and roster is unmeasured."""
    root, flight = _make_flight(tmp_path, "block")
    (flight / "flight_roster.json").write_text("{not-json", encoding="utf-8")
    transcript = _write_turn(flight)
    result = native_stop_hook._decide(
        _payload(root, transcript, session_id="session-ajena")
    )
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is None
    assert row["motivo"] == "roster_no_medido"


@pytest.mark.parametrize(
    "kind, expected", [("delegate", "delegate_async"), ("schedule", "schedule_task")]
)
def test_215d_real_turn_accredits_responder(tmp_path, kind, expected) -> None:
    """Before: current turn contains a successful responder; During: runs the hook; After: responder is accredited for the coordinator."""
    root, flight = _make_flight(tmp_path, "block")
    transcript = _write_turn(
        flight, _turn_rows(delegate=kind == "delegate", schedule=kind == "schedule")
    )
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["respondedor"] == expected
    assert row["es_orquestadora"] is True


@pytest.mark.parametrize("placement", ["sidechain", "previous", "posterior"])
def test_215d_foreign_tools_do_not_accredit(tmp_path, placement) -> None:
    """Before: successful delegation is outside the current turn; During: delimits by user position; After: it still blocks."""
    root, flight = _make_flight(tmp_path, "block")
    current = _turn_rows()
    if placement == "sidechain":
        foreign = _turn_rows(delegate=True)[2:]
        for row in foreign:
            row["isSidechain"] = True
        rows = current + foreign
    elif placement == "previous":
        previous = _turn_rows(delegate=True)
        previous[0]["promptId"] = "p-0"
        previous[-1]["promptId"] = "p-0"
        rows = previous + current
    else:
        posterior = _turn_rows(delegate=True)
        posterior[0]["promptId"] = "p-2"
        posterior[-1]["promptId"] = "p-2"
        rows = current + posterior
    transcript = _write_turn(flight, rows)
    _assert_215d_blocked(root, flight, transcript)
    row = _observations(flight)[-1]
    assert row["es_orquestadora"] is True
    assert row["respondedor"] is None


def test_215d_sidechain_user_row_does_not_cut_turn(tmp_path) -> None:
    """Before: sidechain user row has another prompt id; During: removes sidechains before delimiting; After: current delegation continues."""
    root, flight = _make_flight(tmp_path, "block")
    rows = _turn_rows()
    sidechain_user = {
        "type": "user",
        "promptId": "p-foreign",
        "isSidechain": True,
        "message": {"role": "user", "content": "sidechain"},
    }
    rows.extend([sidechain_user, *_turn_rows(delegate=True)[2:]])
    transcript = _write_turn(flight, rows)
    result = native_stop_hook._decide(_payload(root, transcript))
    assert result == {"continue": True}
    row = _observations(flight)[-1]
    assert row["respondedor"] == "delegate_async"
    assert row["es_orquestadora"] is True


def test_215d_report_warns_when_nobody_recognized(tmp_path) -> None:
    """Before: two valid recent observations are foreign or unmeasured; During: invokes status report; After: warning counts zero coordinators."""
    root, flight = _make_flight(tmp_path, "block")
    _write_turn(flight)
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    (flight / "stop_consult_observations.jsonl").write_text(
        "\n".join(
            json.dumps({"ts": stamp, "es_orquestadora": value, "decision": "continue"})
            for value in (False, None)
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "status",
            "--report",
            "--flight-dir",
            str(flight),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert report["paradas"] == 2
    assert report["paradas_coordinadora"] == 0
    assert report["aviso"] == "0 coordinadoras reconocidas"
    assert "stop_consult_mode: 0 coordinadoras reconocidas" in proc.stderr


@pytest.mark.parametrize(
    "case, expected_stops, expected_coordinators, warns",
    [
        ("empty", 0, 0, False),
        ("recognized_recent", 2, 1, False),
        ("recognized_old", 1, 0, True),
    ],
)
def test_215d_report_does_not_warn(
    tmp_path, case, expected_stops, expected_coordinators, warns
) -> None:
    """Before: report rows vary by age and recognition; During: invokes status report; After: warning follows only the 24-hour window."""
    root, flight = _make_flight(tmp_path, "block")
    _write_turn(flight)
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(seconds=1)).isoformat()
    old = (now - timedelta(hours=25)).isoformat()
    rows = []
    if case == "recognized_recent":
        rows = [
            {"ts": recent, "es_orquestadora": True},
            {"ts": recent, "es_orquestadora": False},
            {"ts": old, "es_orquestadora": True},
        ]
    elif case == "recognized_old":
        rows = [
            {"ts": recent, "es_orquestadora": False},
            {"ts": old, "es_orquestadora": True},
        ]
    if rows:
        (flight / "stop_consult_observations.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
    proc = subprocess.run(
        [
            sys.executable,
            str(MODE_CLI),
            "status",
            "--report",
            "--flight-dir",
            str(flight),
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert report["paradas"] == expected_stops
    assert report["paradas_coordinadora"] == expected_coordinators
    assert ("aviso" in report) is warns
    assert ("0 coordinadoras reconocidas" in proc.stderr) is warns


def test_215d_data_has_real_shape() -> None:
    """Before: fixture and generated turn are loaded; During: inspects prompt id placement; After: only user rows carry prompt ids and opening matches."""
    fixture_rows = [
        json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()
    ]
    generated_rows = _turn_rows(delegate=True)
    for rows in (fixture_rows, generated_rows):
        assert all(
            "promptId" not in row for row in rows if row.get("type") == "assistant"
        )
        assert all(
            isinstance(row.get("promptId"), str)
            for row in rows
            if row.get("type") == "user"
        )
    assert fixture_rows[0]["message"]["content"][0]["text"] == OPENING_TEXT
    assert generated_rows[0]["message"]["content"][0]["text"] == OPENING_TEXT
