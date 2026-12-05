# ruff: noqa: I001

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import ensemble_dispatch as ed


MESSAGE = "77777777-7777-4777-8777-777777777777"
ANCHOR = "88888888-8888-4888-8888-888888888888"


def _config(level: str = "medio", access: str = "cuenta_propia") -> dict:
    return {
        "backends": {"fake": {"family": "fake"}},
        "ensemble_profiles": {
            "medio": {
                "backend": "fake",
                "model": "m",
                "backend_key": "BA-M",
                "channel": "api",
            },
            "premium": {
                "backend": "fake",
                "model": "p",
                "backend_key": "BA-P",
                "channel": "api",
            },
        },
        "ensemble_registry": {
            "backend_keys": {
                "BA-M": {
                    "status": "active",
                    "nivel": "medio",
                    "niveles": ["medio"],
                    "acceso": access,
                    "presupuesto": "cuenta-m",
                },
                "BA-P": {
                    "status": "active",
                    "nivel": "premium",
                    "niveles": ["premium"],
                    "acceso": "cuenta-p",
                    "presupuesto": "cuenta-p",
                },
            },
            "roles": {"U4": {"nivel": level}, "U8": {"nivel": "alto"}},
            "uso_maximo_por_tipo": {"base": 1, "medio": 2, "alto": 3, "premium": 4},
            "presupuesto_nan": {"modelos_gratuitos_declarados": ["nan/m"]},
        },
    }


def _level_record() -> dict:
    created = datetime.now(timezone.utc).replace(microsecond=123000)
    expires = (created + timedelta(hours=1)).isoformat()
    text = (
        f"AUTORIZO el relevo sintetico ticket -> premium cuando el saliente llegue "
        f"a 330k de contexto, hasta {expires}"
    )
    return {
        "successors": ["ticket", "premium"],
        "trigger_context_tokens": 330000,
        "expires_at": expires,
        "literal_text": text,
        "message_id": MESSAGE,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "max_duration_hours": 12,
        "created_at": created.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }


def _level_store(path: Path, record: dict) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
          message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, thread_id2 TEXT,
          run_id TEXT, node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_threads (
          thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
          default_provider TEXT NOT NULL, runtime_mode TEXT NOT NULL,
          interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
          deleted_at TEXT, payload_json TEXT NOT NULL, provider_instance_id TEXT
        );
        """
    )
    # The production projection schema is intentionally reproduced by the fixture.
    conn.execute("DROP TABLE orchestration_v2_projection_messages")
    conn.execute(
        """CREATE TABLE orchestration_v2_projection_messages (
        message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
        node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL)"""
    )
    thread = "11111111-1111-4111-8111-111111111111"
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            thread,
            "project",
            "title",
            "provider",
            "default",
            "default",
            None,
            "2026-11-23T00:00:00Z",
            "2026-11-23T00:00:00Z",
            None,
            None,
            "{}",
            None,
        ),
    )
    for mid, role, text in (
        (ANCHOR, "assistant", "anchor"),
        (MESSAGE, "user", record["literal_text"]),
    ):
        created_at = (
            "2026-11-23T00:00:00.000Z" if mid == ANCHOR else record["created_at"]
        )
        payload = json.dumps(
            {
                "id": mid,
                "threadId": thread,
                "role": role,
                "text": text,
                "createdBy": "user" if role == "user" else "agent",
                "creationSource": "web" if role == "user" else "provider",
                "streaming": False,
                "createdAt": created_at,
                "updatedAt": created_at,
            }
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?,?,?)",
            (mid, thread, "run", "node", role, 0, created_at, created_at, payload),
        )
    conn.commit()
    conn.close()


def _authorized_level_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    flight = tmp_path / "flight"
    flight.mkdir()
    record = _level_record()
    (flight / "autorizacion_cadena.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    store = tmp_path / "state.sqlite"
    _level_store(store, record)
    monkeypatch.setenv("FLIGHT_DIR", str(flight))
    return store


def test_b01_one_row_per_candidate_and_exact_level_detail(tmp_path: Path):
    cfg = _config()
    rows = ed.build_plan_rows(
        config=cfg,
        profiles=["medio", "premium"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket=None,
        ronda=1,
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        ignore_quarantine=False,
    )
    assert len(rows) == 2
    assert rows[0]["veredicto"] == "listo"
    assert rows[1]["veredicto"] == "nivel-no-autorizado: premium>medio"
    assert rows[1]["nivel_clave"] == "premium"
    assert rows[1]["nivel_max_uso"] == "medio"
    cfg["ensemble_registry"]["roles"]["U4"]["nivel"] = "premium"
    assert (
        ed.build_plan_rows(
            config=cfg,
            profiles=["premium"],
            gratuitas=None,
            project_root=tmp_path,
            phase="MANAGER_REVIEW",
            task_type=None,
            ticket=None,
            ronda=1,
            peticion_usuario=None,
            peticion_store_path=None,
            peticion_anchor=None,
            ignore_quarantine=False,
        )[0]["veredicto"]
        == "listo"
    )


def test_r01_loop_round_consumes_authorization_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _config("medio")
    store = _authorized_level_environment(tmp_path, monkeypatch)
    call = dict(
        config=cfg,
        project_root=tmp_path,
        ticket="ticket",
        task_type="prose",
        rol="challenger",
        phase="DESIGN_REVIEW",
        loop_id="L261B",
        backend_key="BA-P",
        sensitivity="public",
        ronda=1,
        transport=lambda *args: "ok",
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
    )
    ed.run_loop_round("premium", "contenido publico", **call)
    ledger = tmp_path / "flight" / "autorizacion_cadena.ledger.jsonl"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
    with pytest.raises(ed.LevelGateError):
        ed.run_loop_round("premium", "contenido publico", **call)
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_b02_plan_does_not_consume_but_default_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _config("medio")
    store = _authorized_level_environment(tmp_path, monkeypatch)
    kwargs = dict(
        config=cfg,
        profiles=["premium"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket="ticket",
        ronda=1,
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
        ignore_quarantine=False,
    )
    ed.build_plan_rows(**kwargs)
    ledger = tmp_path / "flight" / "autorizacion_cadena.ledger.jsonl"
    assert not ledger.exists() or not ledger.read_text(encoding="utf-8").strip()
    ed.evaluate_level_gate(
        "premium",
        config=cfg,
        phase="MANAGER_REVIEW",
        ticket="ticket",
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
    )
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_b03_plan_never_dispatches_or_writes_scorecard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls = []
    monkeypatch.setattr(ed, "send_to_profile", lambda *a, **k: calls.append(1))
    rows = ed.build_plan_rows(
        config=_config(),
        profiles=["medio"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket="T",
        ronda=1,
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        ignore_quarantine=False,
    )
    assert calls == []
    assert rows and not (tmp_path / ed.SCORECARD_REL).exists()


def test_b04_free_candidates_use_declared_models_and_families(tmp_path: Path):
    cfg = _config()
    cfg["ensemble_registry"]["backend_keys"]["BA-M"]["family"] = "qwen"
    del cfg["ensemble_profiles"]["medio"]
    cfg["ensemble_profiles"].update(
        {
            "q": {
                "backend": "fake",
                "model": "nan/m",
                "backend_key": "BA-M",
                "channel": "api",
            },
            "g": {
                "backend": "fake",
                "model": "nan/g",
                "backend_key": "BA-G",
                "channel": "api",
            },
        }
    )
    cfg["ensemble_registry"]["backend_keys"]["BA-G"] = {
        "status": "active",
        "nivel": "medio",
        "niveles": ["medio"],
        "acceso": "cuenta_propia",
        "presupuesto": "cuenta-g",
        "family": "gemma",
    }
    cfg["ensemble_registry"]["presupuesto_nan"]["modelos_gratuitos_declarados"] = [
        "nan/m",
        "nan/g",
    ]
    selected, reason = ed._plan_free_candidates(
        cfg, n=2, project_root=tmp_path, ignore_quarantine=False
    )
    assert set(selected) == {"q", "g"}
    assert {
        cfg["ensemble_registry"]["backend_keys"][
            cfg["ensemble_profiles"][name]["backend_key"]
        ]["family"]
        for name in selected
    } == {"qwen", "gemma"}
    cfg["ensemble_registry"]["presupuesto_nan"]["modelos_gratuitos_declarados"] = [
        "nan/m"
    ]
    selected, reason = ed._plan_free_candidates(
        cfg, n=2, project_root=tmp_path, ignore_quarantine=False
    )
    assert selected == ["q"]
    assert reason == "insuficiencia: pedidas 2, elegibles 1"


def test_b05_plan_exposes_level_access_status_and_quarantine(tmp_path: Path):
    cfg = _config()
    cfg["ensemble_registry"]["backend_keys"]["BA-M"]["status"] = "deprecated"
    row = ed.build_plan_rows(
        config=cfg,
        profiles=["medio"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket=None,
        ronda=1,
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        ignore_quarantine=False,
    )[0]
    assert row["veredicto"] == "nivel-no-autorizado: clave-inactiva"
    cfg["ensemble_registry"]["backend_keys"]["BA-M"]["status"] = "active"
    cfg["ensemble_registry"]["backend_keys"]["BA-M"]["acceso"] = "externo_pago"
    assert (
        "acceso-externo-pago"
        in ed.build_plan_rows(
            config=cfg,
            profiles=["medio"],
            gratuitas=None,
            project_root=tmp_path,
            phase="MANAGER_REVIEW",
            task_type=None,
            ticket=None,
            ronda=1,
            peticion_usuario=None,
            peticion_store_path=None,
            peticion_anchor=None,
            ignore_quarantine=False,
        )[0]["veredicto"]
    )
    cfg["ensemble_registry"]["backend_keys"]["BA-M"]["acceso"] = "cuenta_propia"
    quarantine_path = (
        tmp_path / ".agent" / "runtime" / "ensemble" / "backend_quarantine.json"
    )
    quarantine_path.parent.mkdir(parents=True)
    quarantine_path.write_text(
        json.dumps(
            {
                "by_backend": {},
                "by_profile": {
                    "medio": {
                        "reason_class": "network_timeout",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                        "source": "test",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    quarantined = ed.build_plan_rows(
        config=cfg,
        profiles=["medio"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket=None,
        ronda=1,
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        ignore_quarantine=False,
    )[0]
    assert quarantined["veredicto"].startswith("cuarentena:")
    forced = ed.build_plan_rows(
        config=cfg,
        profiles=["medio"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket=None,
        ronda=1,
        peticion_usuario=None,
        peticion_store_path=None,
        peticion_anchor=None,
        ignore_quarantine=True,
    )[0]
    assert forced["veredicto"] == "listo"


def test_cond2_consumed_authorization_is_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _config("medio")
    store = _authorized_level_environment(tmp_path, monkeypatch)
    ed.evaluate_level_gate(
        "premium",
        config=cfg,
        phase="MANAGER_REVIEW",
        ticket="ticket",
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
    )
    row = ed.build_plan_rows(
        config=cfg,
        profiles=["premium"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket="ticket",
        ronda=1,
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
        ignore_quarantine=False,
    )[0]
    assert "autorizacion-ya-consumida" in row["veredicto"]
    ledger = tmp_path / "flight" / "autorizacion_cadena.ledger.jsonl"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_cond3_corrupt_ledger_is_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = _config("medio")
    store = _authorized_level_environment(tmp_path, monkeypatch)
    (tmp_path / "flight" / "autorizacion_cadena.ledger.jsonl").write_text(
        "no-json\n", encoding="utf-8"
    )
    row = ed.build_plan_rows(
        config=cfg,
        profiles=["premium"],
        gratuitas=None,
        project_root=tmp_path,
        phase="MANAGER_REVIEW",
        task_type=None,
        ticket="ticket",
        ronda=1,
        peticion_usuario=MESSAGE,
        peticion_store_path=store,
        peticion_anchor=ANCHOR,
        ignore_quarantine=False,
    )[0]
    assert "ledger-ilegible" in row["veredicto"]


def test_wiring_plan_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(ed, "load_motor_config", lambda: _config())
    assert (
        ed.main(
            ["plan", "--profile", "medio", "--project-root", str(tmp_path), "--json"]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output[0]["perfil"] == "medio"
