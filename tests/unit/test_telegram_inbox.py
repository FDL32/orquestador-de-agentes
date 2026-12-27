"""Pruebas de la recepcion Telegram de WOT-2026-248b.

Los casos usan exclusivamente un ops-dir temporal y un transporte HTTP inyectado. Cada
grupo lleva el mutante que la asercion debe detectar para conservar la trazabilidad de la
Matriz de la ficha.
"""

import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest


PATH = Path(__file__).resolve().parents[2] / "scripts" / "flight" / "telegram_inbox.py"


def _load(name="telegram_inbox_ut"):
    spec = importlib.util.spec_from_file_location(name, PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    """Prepara canal, allowlist, identidad y transporte sintéticos."""
    module = _load(f"telegram_inbox_{os.getpid()}_{id(tmp_path)}")
    config = tmp_path / "telegram-config"
    config.mkdir()
    (tmp_path / "telegram_activo.json").write_text(str(config), encoding="utf-8")
    (config / "allowlist.json").write_text(
        json.dumps({"enabled": True, "c10_enabled": True, "chat_ids": [111]}),
        encoding="utf-8",
    )
    (config / "token.dpapi").write_bytes(b"synthetic")
    monkeypatch.setattr(module.ca, "_decrypt_dpapi", lambda _path: "token-synthetic")
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("red real prohibida")
        ),
    )
    module.ca.configure(str(tmp_path))
    monkeypatch.setenv("FLIGHT_TELEGRAM_DIR", str(config))
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-co",
                "session_code": "CO-1",
                "role": "coordinadora",
            }
        }
    }
    registry = {"sessions": []}
    roster_path = tmp_path / "flight_roster.json"
    registry_path = tmp_path / "session_registry.json"
    roster_path.write_text(json.dumps(roster), encoding="utf-8")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster_path))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry_path))
    calls = []

    def transport(method, payload):
        calls.append((method, payload))
        if method == "getUpdates":
            return {"ok": True, "result": []}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": len(calls) + 100}}
        return {"ok": True, "result": True}

    module.API_TRANSPORT = transport
    return types.SimpleNamespace(m=module, ops=tmp_path, config=config, calls=calls)


def _update(
    update_id=1,
    text="nota",
    *,
    user=111,
    chat=111,
    chat_type="private",
    reply=None,
    date=2_000_000_000,
):
    message = {
        "message_id": update_id + 1000,
        "date": date,
        "from": {"id": user},
        "chat": {"id": chat, "type": chat_type},
        "text": text,
    }
    if reply is not None:
        message["reply_to_message"] = {"message_id": reply}
    return {"update_id": update_id, "message": message}


def _callback(
    update_id=1, data="q1:q-1:1", *, user=111, chat=111, date=2_000_000_000, text=None
):
    message = {
        "message_id": update_id + 1000,
        "date": date,
        "chat": {"id": chat, "type": "private"},
    }
    if text is not None:
        message["text"] = text
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user},
            "message": message,
            "data": data,
        },
    }


def _question(inbox, question_id="q-1", **overrides):
    value = {
        "id": question_id,
        "tipo": "orden_autoridad",
        "estado": "pending",
        "expires_epoch": inbox.m.time.time() + 60,
        "orden": "hazlo",
        "alcance": "uno",
        "regla": "r",
        "no_incluye": "push",
        "mensajes": [{"chat_sha": inbox.m.chat_hash("111"), "message_id": 1001}],
    }
    value.update(overrides)
    inbox.m.write_question(inbox.ops, question_id, value)
    return value


def _jsonl(inbox, name):
    path = inbox.ops / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _load_authorization_module():
    path = PATH.parents[2] / "scripts" / "flight" / "verify_user_authorization.py"
    spec = importlib.util.spec_from_file_location("verify_user_authorization_d7", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_d01_lease_viva_impide_get_updates_y_escribe_heartbeat(
    inbox, monkeypatch, capsys
):
    """T1: una lease viva no permite un segundo consumidor."""
    _probe_doubles(inbox.m, monkeypatch, vivos={os.getpid()})
    lease = inbox.m.lease_path(inbox.ops)
    lease.write_text(
        json.dumps({"pid": os.getpid(), "expires_epoch": inbox.m.time.time() + 600}),
        encoding="utf-8",
    )
    assert inbox.m.run_once(inbox.ops) != 0
    capsys.readouterr()
    assert not any(method == "getUpdates" for method, _payload in inbox.calls)
    lease.write_text(
        json.dumps({"pid": 99999999, "expires_epoch": inbox.m.time.time() + 600}),
        encoding="utf-8",
    )
    inbox.m.GET_UPDATES = []
    assert inbox.m.run_once(inbox.ops) == 0
    assert (inbox.ops / inbox.m.HEARTBEAT_NAME).exists()


def test_141d_d09_listen_task_keeps_polling_when_t3_wake_fails(inbox, monkeypatch):
    inbox.m.LISTEN_TASK_MODE = True
    inbox.m.GET_UPDATES = [_update(101, "mensaje durable")]
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    assert inbox.m.run_once(inbox.ops) == 0
    rows = _jsonl(inbox, inbox.m.MAILBOX_NAME)
    assert rows[-1]["delivery_id"] == "telegram:101"
    assert (inbox.ops / "delivery_inbox.jsonl").exists()


def test_141d_d12_watchdog_has_startup_grace_and_episode_dedupe(inbox, monkeypatch):
    inbox.m.LISTEN_TASK_MODE = True
    calls = []
    monkeypatch.setattr(
        inbox.m.ca,
        "notify_telegram",
        lambda *_args, **_kwargs: calls.append(1) or {"ok": False},
    )
    assert inbox.m._watchdog_alarm_if_stale(inbox.ops) is True
    assert calls == []
    (inbox.ops / "watchdog_state.json").write_text(
        json.dumps({"ts_vigilancia": inbox.m._now() - 1300}), encoding="utf-8"
    )
    assert inbox.m._watchdog_alarm_if_stale(inbox.ops) is True
    assert inbox.m._watchdog_alarm_if_stale(inbox.ops) is True
    assert calls == [1]


def test_listen_pending_wake_retries_then_delivers_without_duplicate_rows(
    inbox, monkeypatch
):
    row = {"ref": "telegram:retry", "source": "telegram", "summary": "mensaje"}
    (inbox.ops / "delivery_inbox.jsonl").write_text(
        json.dumps(row) + "\n", encoding="utf-8"
    )
    attempts = []
    monkeypatch.setattr(
        inbox.m,
        "_wake_delivery_row",
        lambda *_args: (attempts.append(1), len(attempts) >= 2)[1],
    )
    clock = [100.0]
    monkeypatch.setattr(inbox.m, "_now", lambda: clock[0])
    inbox.m._retry_listen_wakes(inbox.ops)
    clock[0] = 102.0
    inbox.m._retry_listen_wakes(inbox.ops)
    assert len(attempts) == 2
    assert len(_jsonl(inbox, "delivery_inbox.jsonl")) == 1


def test_watchdog_missing_file_alarms_after_two_startup_periods(inbox, monkeypatch):
    now = [100.0]
    calls = []
    monkeypatch.setattr(inbox.m, "_now", lambda: now[0])
    monkeypatch.setattr(
        inbox.m.ca,
        "notify_telegram",
        lambda *_args, **_kwargs: calls.append(1) or {"ok": True},
    )
    assert inbox.m._watchdog_alarm_if_stale(inbox.ops) is True
    now[0] += 20 * 60 + 1
    assert inbox.m._watchdog_alarm_if_stale(inbox.ops) is True
    assert calls == [1]


def test_d02_filtro_allowlist_chat_y_antiguedad(inbox):
    """T2: remitentes y chats no autorizados se descartan sin envío."""
    inbox.m.GET_UPDATES = [
        _update(1, user=999),
        _update(2, chat=222),
        _update(3, chat_type="group"),
        _update(4, date=1),
    ]
    assert inbox.m.run_once(inbox.ops) == 0
    assert (inbox.ops / inbox.m.OFFSET_NAME).exists()
    assert not any(method == "sendMessage" for method, _payload in inbox.calls)
    _question(inbox, "q-old", created_epoch=2_000_000_100)
    inbox.m.GET_UPDATES = [_callback(5, "q1:q-old:1", date=2_000_000_000)]
    assert inbox.m.run_once(inbox.ops) == 0
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 0


def test_d03_orden_durable_buzon_antes_offset(inbox):
    """T3: el update produce una fila deduplicada antes de avanzar offset."""
    inbox.m.GET_UPDATES = [_update()]
    assert inbox.m.run_once(inbox.ops) == 0
    assert inbox.m.run_once(inbox.ops) == 0
    rows = [
        json.loads(line)
        for line in (inbox.ops / inbox.m.MAILBOX_NAME).read_text().splitlines()
    ]
    assert len(rows) == 1
    assert json.loads((inbox.ops / inbox.m.OFFSET_NAME).read_text())["offset"] == 2


@pytest.mark.parametrize("boundary", ["mailbox", "offset"])
def test_d03_fallo_en_dos_fronteras_reprocesa_sin_duplicar(
    inbox, monkeypatch, boundary
):
    """D3/T3: un fallo antes o después del buzón deja reproceso durable."""
    update_id = 50 if boundary == "mailbox" else 51
    if boundary == "mailbox":
        original = inbox.m._write_lines
        failed = {"once": True}

        def fail_mailbox(path, rows):
            if Path(path).name == inbox.m.MAILBOX_NAME and failed["once"]:
                failed["once"] = False
                raise OSError("fallo synthetic mailbox")
            return original(path, rows)

        monkeypatch.setattr(inbox.m, "_write_lines", fail_mailbox)
    else:
        original = inbox.m._save_offset
        failed = {"once": True}

        def fail_offset(ops_dir, offset):
            if failed["once"]:
                failed["once"] = False
                raise OSError("fallo synthetic offset")
            return original(ops_dir, offset)

        monkeypatch.setattr(inbox.m, "_save_offset", fail_offset)
    inbox.m.GET_UPDATES = [_update(update_id)]
    assert inbox.m.run_once(inbox.ops) == 2
    monkeypatch.setattr(
        inbox.m, "_write_lines", original
    ) if boundary == "mailbox" else monkeypatch.setattr(
        inbox.m, "_save_offset", original
    )
    inbox.m.GET_UPDATES = [_update(update_id)]
    assert inbox.m.run_once(inbox.ops) == 0
    rows = _jsonl(inbox, inbox.m.MAILBOX_NAME)
    assert [row["update_id"] for row in rows].count(update_id) == 1
    assert (
        json.loads((inbox.ops / inbox.m.OFFSET_NAME).read_text())["offset"]
        == update_id + 1
    )


@pytest.mark.parametrize("boundary", ["transition", "answer_callback"])
def test_d03_fallo_despues_de_transicion_reprocesa_sin_duplicar(
    inbox, monkeypatch, boundary
):
    """D3/T3: fallar tras la transición o el acuse no duplica la orden."""
    question_id = f"q-d03-{boundary}"
    _question(inbox, question_id)
    callback = _callback(52, f"q1:{question_id}:1")
    failed = {"once": True}
    if boundary == "transition":
        original = inbox.m._question_transition

        def fail_after_transition(*args, **kwargs):
            result = original(*args, **kwargs)
            if failed["once"]:
                failed["once"] = False
                raise OSError("fallo synthetic tras transición")
            return result

        monkeypatch.setattr(inbox.m, "_question_transition", fail_after_transition)
    else:
        original = inbox.m._answer_callback

        def fail_after_callback(*args, **kwargs):
            result = original(*args, **kwargs)
            if failed["once"]:
                failed["once"] = False
                raise OSError("fallo synthetic answerCallbackQuery")
            return result

        monkeypatch.setattr(inbox.m, "_answer_callback", fail_after_callback)
    inbox.m.GET_UPDATES = [callback]
    assert inbox.m.run_once(inbox.ops) == 2
    if boundary == "transition":
        monkeypatch.setattr(inbox.m, "_question_transition", original)
    else:
        monkeypatch.setattr(inbox.m, "_answer_callback", original)
    inbox.m.GET_UPDATES = [callback]
    assert inbox.m.run_once(inbox.ops) == 0
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1


def test_d04_buzon_y_marcar_entregada_son_idempotentes(inbox):
    """T4: las filas Telegram tienen origen propio y el outbox no duplica."""
    inbox.m.GET_UPDATES = [_update()]
    inbox.m.run_once(inbox.ops)
    row = json.loads((inbox.ops / inbox.m.MAILBOX_NAME).read_text().splitlines()[0])
    assert row["creationSource"] == row["canal"] == "telegram"
    assert row["createdBy"] != "user"
    assert inbox.m.mark_delivered(inbox.ops, row["delivery_id"]) == 0
    assert inbox.m.mark_delivered(inbox.ops, row["delivery_id"]) == 0
    mailbox = _jsonl(inbox, inbox.m.MAILBOX_NAME)
    assert mailbox[0]["intentos"] == 1
    assert (
        sum(
            payload.get("text", "").startswith("Entregado a ")
            for method, payload in inbox.calls
            if method == "sendMessage"
        )
        == 1
    )


def test_d04_lector_rechaza_fuentes_web_y_mobile(inbox, capsys):
    """D4: el lector no entrega filas declaradas por otro canal."""
    # Mutante T4: admitir web/mobile en --pendientes rompe la frontera del buzón.
    path = inbox.ops / inbox.m.MAILBOX_NAME
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "delivery_id": f"bad-{source}",
                    "update_id": index,
                    "estado": "recibida",
                    "creationSource": source,
                    "canal": source,
                    "texto": "no entregar",
                }
            )
            for index, source in enumerate(("web", "mobile"), 1)
        )
        + "\n",
        encoding="utf-8",
    )
    assert inbox.m.main(["--ops-dir", str(inbox.ops), "--pendientes"]) == 0
    output = capsys.readouterr().out
    assert output.count('"estado": "rechazada"') == 2
    assert "fuente-no-telegram" in output


def test_d05_enrutado_puro_resuelve_reply_y_prefijo(inbox):
    """T5/T11: el destino se resuelve al leer y quita solo prefijos de rol."""
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-co",
                "session_code": "CO-1",
                "role": "coordinadora",
            }
        }
    }
    assert (
        inbox.m.resolve_destination("coordinadora: hola", None, [], roster, {})["code"]
        == "CO-1"
    )
    assert (
        inbox.m.resolve_destination("implantadora texto", None, [], roster, {})["code"]
        == "CO-1"
    )


@pytest.mark.parametrize(
    ("text", "code", "remaining"),
    [
        ("coordinadora: uno", "CO-1", "uno"),
        ("@coordinadora uno", "CO-1", "uno"),
        ("Coordinadora: uno", "CO-1", "uno"),
        ("co uno", "CO-1", "uno"),
        ("COORDINADORA uno", "CO-1", "uno"),
        ("supervisora: dos", "SUP-1", "dos"),
        ("@supervisora dos", "SUP-1", "dos"),
        ("Supervisora: dos", "SUP-1", "dos"),
        ("sup dos", "SUP-1", "dos"),
        ("súp dos", "SUP-1", "dos"),
        ("implantadora texto", "CO-1", "implantadora texto"),
        ("@DESCONOCIDO texto", "", "@DESCONOCIDO texto"),
    ],
)
def test_d05_enrutado_cubre_las_12_formas_de_c9(inbox, text, code, remaining):
    """D5/T11: los roles válidos se quitan y los no-roles no se inventan."""
    # Mutantes T5/T11: no detenerse en una identidad intermedia ni fijar ``orquestador``.
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-co",
                "session_code": "CO-1",
                "role": "coordinadora",
            },
            "supervisor": {
                "threadId": "t-sup",
                "session_code": "SUP-1",
                "role": "supervisora",
            },
        }
    }
    result = inbox.m.resolve_destination(text, None, [], roster, {})
    assert result["code"] == code
    assert result["text"] == remaining
    assert result["unknown_code"] is (code == "")


def test_d05_relevo_cabeza_fork_y_ciclo_caen_a_coordinadora(inbox):
    """D5: el reply sigue la cabeza, no una VIVA intermedia, y falla cerrado en fork/ciclo."""
    # Mutante T5: parar en la primera VIVA o aceptar un fork/ciclo entrega al hilo equivocado.
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-co",
                "session_code": "CO-9",
                "role": "coordinadora",
            }
        }
    }
    chain = {
        "sessions": [
            {"code": "CO-1", "threadId": "t-1", "status": "RELEVADA"},
            {
                "code": "CO-2",
                "threadId": "t-2",
                "status": "ACTIVA",
                "supersedes": "CO-1",
            },
            {
                "code": "CO-3",
                "threadId": "t-3",
                "status": "ACTIVA",
                "supersedes": "CO-2",
            },
        ]
    }
    sent = [{"message_id": 7, "code": "CO-1", "thread_id": "t-1"}]
    assert (
        inbox.m.resolve_destination("respuesta", 7, sent, roster, chain)["code"]
        == "CO-3"
    )
    fork = {
        "sessions": chain["sessions"]
        + [
            {
                "code": "CO-4",
                "threadId": "t-4",
                "status": "ACTIVA",
                "supersedes": "CO-1",
            }
        ]
    }
    assert (
        inbox.m.resolve_destination("respuesta", 7, sent, roster, fork)["code"]
        == "CO-9"
    )
    cycle = {
        "sessions": [
            {
                "code": "CO-1",
                "threadId": "t-1",
                "status": "RELEVADA",
                "supersedes": "CO-2",
            },
            {
                "code": "CO-2",
                "threadId": "t-2",
                "status": "ACTIVA",
                "supersedes": "CO-1",
            },
        ]
    }
    assert (
        inbox.m.resolve_destination("respuesta", 7, sent, roster, cycle)["code"]
        == "CO-9"
    )
    superseded = {
        "sessions": [
            {
                "code": "CO-5",
                "threadId": "t-5",
                "status": "SUPERSEDED (estaba ACTIVA...) ",
            }
        ]
    }
    assert (
        inbox.m.resolve_destination(
            "respuesta",
            7,
            [{"message_id": 7, "code": "CO-5", "thread_id": "t-5"}],
            roster,
            superseded,
        )["code"]
        == "CO-9"
    )


def test_d06_d07_autoridad_se_marca_y_no_autoriza(inbox, tmp_path):
    """D7: la frontera usa el flujo real de autorización y deja intacto su módulo."""
    # Mutante T6: cambiar la fuente Telegram/web o createdBy/user debe cambiar el motivo real.
    authorization = _load_authorization_module()
    source_path = (
        PATH.parents[2] / "scripts" / "flight" / "verify_user_authorization.py"
    )
    before = hashlib.sha256(source_path.read_bytes()).hexdigest()
    cases = [
        ("agent", "telegram", "sender-1", "source-not-accepted"),
        ("user", "telegram", "sender-1", "source-not-accepted"),
        ("user", "web", "sender-1", "sender-thread"),
        ("agent", "web", None, "source-not-accepted"),
        ("agent", "web", "sender-1", "source-not-accepted"),
    ]
    for index, (created_by, creation_source, sender, reason) in enumerate(cases):
        database = sqlite3.connect(tmp_path / f"d7-{index}.sqlite")
        database.row_factory = sqlite3.Row
        database.execute(
            f"CREATE TABLE {authorization.SCHEMA_MESSAGES} "
            "(message_id TEXT, thread_id TEXT, created_at TEXT, updated_at TEXT, "
            "streaming INTEGER, payload_json TEXT)"
        )
        database.execute(
            f"CREATE TABLE {authorization.SCHEMA_THREADS} "
            "(thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        before_ts = "2026-01-01T00:00:00.000Z"
        candidate_ts = "2026-01-01T00:01:00.000Z"
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_THREADS} VALUES (?,?,?,?)",  # noqa: S608 - production constant
            ("thread-1", before_ts, candidate_ts, None),
        )
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_MESSAGES} VALUES (?,?,?,?,?,?)",  # noqa: S608 - production constant
            (
                "12345678-1234-1234-1234-123456789011",
                "thread-1",
                before_ts,
                before_ts,
                0,
                json.dumps(
                    {
                        "createdBy": "user",
                        "creationSource": "web",
                        "senderThreadId": "sender-1",
                        "text": "anchor",
                    }
                ),
            ),
        )
        text = "PUSH synthetic"
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_MESSAGES} VALUES (?,?,?,?,?,?)",  # noqa: S608 - production constant
            (
                "12345678-1234-1234-1234-123456789012",
                "thread-1",
                candidate_ts,
                candidate_ts,
                0,
                json.dumps(
                    {
                        "createdBy": created_by,
                        "creationSource": creation_source,
                        "senderThreadId": sender,
                        "text": text,
                    }
                ),
            ),
        )
        database.commit()
        expected = authorization.ExpectedAuthorization("PUSH", "abc123456789", 1)
        decision = authorization.find_authorization(
            database,
            anchor_message_id="12345678-1234-1234-1234-123456789011",
            expected=expected,
        )
        assert decision.allowed is False
        assert decision.reason == reason
        database.close()
    assert hashlib.sha256(source_path.read_bytes()).hexdigest() == before
    row = inbox.m.build_mailbox_row(
        1, _update()["message"], {"code": "CO-1", "thread_id": "t-co"}
    )
    marked, warning = inbox.m.classify_authority(row, "Go_Relevo_9")
    assert marked["rechazado_autoridad"] is True
    assert warning is True


def test_d14_cadena_go_relevo_se_rechaza_sin_tocar_verify(tmp_path):
    """D7/D14: la cadena usa su flujo real y conserva la misma frontera de autoridad."""
    # Mutante T10: el espejo o una fila Telegram nunca puede convertirse en GO autorizado.
    authorization = _load_authorization_module()
    source_path = (
        PATH.parents[2] / "scripts" / "flight" / "verify_user_authorization.py"
    )
    before = hashlib.sha256(source_path.read_bytes()).hexdigest()
    cases = [
        ("agent", "telegram", "sender-1", "source-not-accepted"),
        ("user", "telegram", "sender-1", "source-not-accepted"),
        ("user", "web", "sender-1", "sender-thread"),
        ("agent", "web", None, "source-not-accepted"),
        ("agent", "web", "sender-1", "source-not-accepted"),
    ]
    now = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)
    for index, (created_by, creation_source, sender, reason) in enumerate(cases, 1):
        anchor_id = f"00000000-0000-0000-0000-{index:012d}"
        candidate_id = f"00000000-0000-0000-0000-{index + 100:012d}"
        created_at = "2026-01-01T00:01:00.000Z"
        expires_at = "2026-01-01T01:00:00+00:00"
        literal = f"Go_Relevo_9 {anchor_id} -> {candidate_id} 1k {expires_at}"
        database = sqlite3.connect(tmp_path / f"d14-{index}.sqlite")
        database.row_factory = sqlite3.Row
        database.execute(
            f"CREATE TABLE {authorization.SCHEMA_MESSAGES} "
            "(message_id TEXT, thread_id TEXT, created_at TEXT, updated_at TEXT, "
            "streaming INTEGER, payload_json TEXT)"
        )
        database.execute(
            f"CREATE TABLE {authorization.SCHEMA_THREADS} "
            "(thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_THREADS} VALUES (?,?,?,?)",  # noqa: S608 - production constant
            (
                "thread-chain",
                "2026-01-01T00:00:00.000Z",
                created_at,
                None,
            ),
        )
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_MESSAGES} VALUES (?,?,?,?,?,?)",  # noqa: S608 - production constant
            (
                anchor_id,
                "thread-chain",
                "2026-01-01T00:00:00.000Z",
                "2026-01-01T00:00:00.000Z",
                0,
                json.dumps(
                    {
                        "createdBy": "user",
                        "creationSource": "web",
                        "senderThreadId": "sender-1",
                        "text": "anchor",
                    }
                ),
            ),
        )
        database.execute(
            f"INSERT INTO {authorization.SCHEMA_MESSAGES} VALUES (?,?,?,?,?,?)",  # noqa: S608 - production constant
            (
                candidate_id,
                "thread-chain",
                created_at,
                created_at,
                0,
                json.dumps(
                    {
                        "createdBy": created_by,
                        "creationSource": creation_source,
                        "senderThreadId": sender,
                        "text": literal,
                    }
                ),
            ),
        )
        database.commit()
        record = authorization.ChainAuthorizationRecord.from_mapping(
            {
                "successors": [anchor_id, candidate_id],
                "trigger_context_tokens": 1000,
                "max_duration_hours": 12,
                "created_at": created_at,
                "expires_at": expires_at,
                "message_id": candidate_id,
                "literal_text": literal,
                "text_sha256": authorization.sha256_text(literal),
            }
        )
        decision = authorization.revalidate_chain_authorization(
            database,
            record=record,
            anchor_message_id=anchor_id,
            now=now,
        )
        assert decision.allowed is False
        assert decision.reason == reason
        database.close()
    assert hashlib.sha256(source_path.read_bytes()).hexdigest() == before


def test_d07_nota_normal_no_se_marca(inbox):
    row = inbox.m.build_mailbox_row(
        1, _update()["message"], {"code": "CO-1", "thread_id": "t-co"}
    )
    marked, warning = inbox.m.classify_authority(row, "consulta ordinaria")
    assert "rechazado_autoridad" not in marked
    assert warning is False


def test_d09_transporte_inyectado_y_token_no_sale(inbox, capsys):
    """La costura HTTP permite probar el poller sin socket y sin reflejar el token."""
    inbox.m.GET_UPDATES = []
    assert inbox.m.run_once(inbox.ops) == 0
    assert "token-synthetic" not in capsys.readouterr().out


def test_d11_whoami_no_escribe_estado(inbox):
    before = {p.name: p.read_bytes() for p in inbox.ops.iterdir() if p.is_file()}
    inbox.m.GET_UPDATES = [_update(text="/start")]
    assert inbox.m.whoami(inbox.ops) == 0
    after = {p.name: p.read_bytes() for p in inbox.ops.iterdir() if p.is_file()}
    assert before == after


def test_d11_whoami_valido_imprime_identidades(inbox, capsys):
    """D11: un ``/start`` privado permitido imprime ambas identidades."""
    inbox.m.GET_UPDATES = [_update(text="/start")]
    assert inbox.m.whoami(inbox.ops) == 0
    output = capsys.readouterr().out
    assert "from.id=111 chat.id=111" in output


def test_d11_whoami_sin_updates_informa_y_no_ofrece_chat_grupo(inbox, capsys):
    """D11/T8: whoami distingue cero updates y chats no privados sin escribir estado."""
    before = {p.name: p.read_bytes() for p in inbox.ops.iterdir() if p.is_file()}
    inbox.m.GET_UPDATES = [
        _update(40, text="/start", chat_type="group"),
    ]
    assert inbox.m.whoami(inbox.ops) == 0
    assert "from.id=" not in capsys.readouterr().out
    inbox.m.GET_UPDATES = []
    assert inbox.m.whoami(inbox.ops) == 0
    assert "0 updates" in capsys.readouterr().out
    after = {p.name: p.read_bytes() for p in inbox.ops.iterdir() if p.is_file()}
    assert before == after


def test_d12_fila_de_buzon_no_declara_fuente_web(inbox):
    row = inbox.m.build_mailbox_row(
        1, _update()["message"], {"code": "CO-1", "thread_id": "t-co"}
    )
    assert row["creationSource"] == "telegram"
    assert row["createdBy"] != "user"


def test_d13_callback_valido_escribe_una_orden(inbox):
    """T9/T12: C-10 exige una pregunta emitida y el callback del botón."""
    inbox.m.write_question(
        inbox.ops,
        "q-1",
        {
            "id": "q-1",
            "tipo": "orden_autoridad",
            "estado": "pending",
            "expires_epoch": inbox.m.time.time() + 60,
            "orden": "hazlo",
            "alcance": "uno",
            "regla": "r",
            "no_incluye": "push",
        },
    )
    inbox.m.GET_UPDATES = [_callback(data="q1:q-1:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    row = _jsonl(inbox, inbox.m.ORDERS_NAME)[0]
    assert row["question_id"] == "q-1"
    assert row["texto"] == "hazlo"
    assert row["alcance"] == "uno"
    assert row["regla"] == "r"
    assert row["update_id"] == 1
    assert row["message_id"] == 1001
    assert row["fecha_utc"]
    assert row["creationSource"] == "telegram"
    assert row["createdBy"] == "telegram-inbox"
    assert row["from_sha"] == inbox.m.chat_hash(111)
    assert all("111" not in str(value) for value in row.values())


def test_d16_poll_consume_pregunta_emitida_por_comms_alert_real(inbox, monkeypatch):
    """D16: el poller consume una pregunta C-10 escrita por ``confirmar_question`` real."""
    ca = inbox.m.ca
    ca.configure(str(inbox.ops))
    monkeypatch.setenv("T3_THREAD_ID", "t-co")
    sent = []
    monkeypatch.setattr(
        ca, "_decrypt_dpapi", lambda _path: "123456:synthetic-token-value"
    )
    monkeypatch.setattr(
        ca,
        "TELEGRAM_TRANSPORT",
        lambda **kwargs: (
            sent.append(kwargs),
            {"ok": True, "result": {"message_id": 901}},
        )[1],
    )
    args = types.SimpleNamespace(
        confirmar="q-real-c10",
        orden="aplica la excepcion puntual",
        alcance="solo esta tarea",
        regla="regla local",
        no_incluye="push",
    )

    assert ca.confirmar_question(args) == 0
    assert inbox.m.load_questions(inbox.ops)["q-real-c10"]["estado"] == "pending"
    inbox.m.GET_UPDATES = [_callback(70, "q1:q-real-c10:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    inbox.m.GET_UPDATES = [_callback(71, "q1:q-real-c10:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1
    answer_texts = [
        payload["text"]
        for method, payload in inbox.calls
        if method == "answerCallbackQuery"
    ]
    assert "c10-ya-usada" in answer_texts


def test_d13_rechazos_c10_no_escriben_orden(inbox):
    """D9: los siete rechazos C-10 conservan el buzón, pero nunca crean una orden."""
    # Mutante T9: aceptar texto libre, callback ajeno o una pregunta caducada debe romperse.
    _question(inbox, "q-text")
    inbox.m.GET_UPDATES = [_update(10, "CONFIRMO #qq-text")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-si")
    inbox.m.GET_UPDATES = [_update(11, "si")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-owner")
    inbox.m.GET_UPDATES = [_callback(12, "q1:q-otro:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-used", estado="answered", resuelta_opcion=1)
    inbox.m.GET_UPDATES = [_callback(13, "q1:q-used:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-expired", expires_epoch=inbox.m.time.time() - 1)
    inbox.m.GET_UPDATES = [_callback(14, "q1:q-expired:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-outsider")
    inbox.m.GET_UPDATES = [_callback(15, "q1:q-outsider:1", user=999)]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-cancel")
    inbox.m.GET_UPDATES = [_callback(16, "q1:q-cancel:0")]
    assert inbox.m.run_once(inbox.ops) == 0
    assert inbox.m.load_questions(inbox.ops)["q-cancel"]["estado"] == "cancelled"
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 0

    allowlist = inbox.config / "allowlist.json"
    allowlist.write_text(
        json.dumps({"enabled": True, "c10_enabled": False, "chat_ids": [111]}),
        encoding="utf-8",
    )
    _question(inbox, "q-disabled")
    inbox.m.GET_UPDATES = [_callback(17, "q1:q-disabled:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 0


def test_d14_c10_no_declara_mobile(inbox):
    row = inbox.m.build_order_row("q-1", _callback()["callback_query"], "hazlo")
    assert row["creationSource"] == "telegram"
    assert row["createdBy"] != "user"


def test_d15_prefijo_se_resuelve_al_drenar(inbox):
    roles = {
        "active_roles": {
            "supervisor": {
                "threadId": "t-sup",
                "session_code": "CO-2",
                "role": "supervisora",
            }
        }
    }
    result = inbox.m.resolve_destination("@sup: texto", None, [], roles, {})
    assert result["code"] == "CO-2" and result["text"] == "texto"


def test_d16_callback_id_no_emitido_se_rechaza(inbox):
    inbox.m.GET_UPDATES = [_callback(data="q1:no-emitido:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    assert not (inbox.ops / inbox.m.ORDERS_NAME).exists()
    assert "c10-id-no-emitido" in (inbox.ops / inbox.m.MAILBOX_NAME).read_text()


def test_d16_rechazos_c10_y_lock_fail_closed(inbox, monkeypatch):
    """D16: cubre causas de callback, texto libre, C-8, expiración y reintento de lock."""
    # Mutante T12: ningún callback fuera del registro, usado o malformado puede crear autoridad.
    _question(inbox, "q-bad-option")
    inbox.m.GET_UPDATES = [_callback(20, "q1:q-bad-option:2")]
    assert inbox.m.run_once(inbox.ops) == 0

    inbox.m.GET_UPDATES = [_callback(21, "malformado")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-expired-d16", expires_epoch=inbox.m.time.time() - 1)
    inbox.m.GET_UPDATES = [_callback(22, "q1:q-expired-d16:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    assert inbox.m.load_questions(inbox.ops)["q-expired-d16"]["estado"] == "expired"

    _question(inbox, "q-answered-d16", estado="answered", resuelta_opcion=1)
    inbox.m.GET_UPDATES = [_callback(23, "q1:q-answered-d16:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    _question(inbox, "q-used-d16")
    (inbox.ops / inbox.m.ORDERS_NAME).write_text(
        json.dumps({"question_id": "q-used-d16"}) + "\n", encoding="utf-8"
    )
    inbox.m.GET_UPDATES = [_callback(24, "q1:q-used-d16:1")]
    assert inbox.m.run_once(inbox.ops) == 0

    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1
    causes = {row.get("motivo") for row in _jsonl(inbox, inbox.m.MAILBOX_NAME)}
    assert {"c10-callback-malformado", "c10-caducada", "c10-ya-usada"} <= causes

    for question_id in ("q-bad-option", "q-used-d16"):
        closed = inbox.m.load_questions(inbox.ops)[question_id]
        closed["estado"] = "cancelled"
        inbox.m.write_question(inbox.ops, question_id, closed)
    inbox.m.GET_UPDATES = [_update(25, "si")]
    assert inbox.m.run_once(inbox.ops) == 0
    note_without_pending = _jsonl(inbox, inbox.m.MAILBOX_NAME)[-1]
    assert "c10_rechazada" not in note_without_pending

    for update_id, text, reply in (
        (26, "confirmo la orden", None),
        (27, "respuesta", 1001),
        (28, "vale", None),
    ):
        _question(inbox, f"q-text-{update_id}")
        inbox.m.GET_UPDATES = [_update(update_id, text, reply=reply)]
        assert inbox.m.run_once(inbox.ops) == 0
    text_notes = [
        row for row in _jsonl(inbox, inbox.m.MAILBOX_NAME) if row.get("c10_rechazada")
    ]
    assert len(text_notes) == 3
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1

    _question(inbox, "q-c8", tipo="decision_proceso")
    inbox.m.GET_UPDATES = [_callback(29, "q1:q-c8:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    c8_notes = [
        row
        for row in _jsonl(inbox, inbox.m.MAILBOX_NAME)
        if row.get("resuelta_opcion") == 1
    ]
    assert c8_notes and len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1

    _question(inbox, "q-lock")

    class UnavailableLock:
        held = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    original_lock = inbox.m.ca._Lock
    monkeypatch.setattr(inbox.m.ca, "_Lock", lambda *_args: UnavailableLock())
    inbox.m.GET_UPDATES = [_callback(30, "q1:q-lock:1")]
    assert inbox.m.run_once(inbox.ops) == 75
    assert json.loads((inbox.ops / inbox.m.OFFSET_NAME).read_text())["offset"] < 31
    monkeypatch.setattr(inbox.m.ca, "_Lock", original_lock)
    inbox.m.GET_UPDATES = [_callback(30, "q1:q-lock:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 2


def test_d17_acuse_es_silencioso(inbox):
    assert (
        inbox.m.send_message(inbox.ops, "Recibido", disable_notification=True) is True
    )
    payload = next(
        payload for method, payload in inbox.calls if method == "sendMessage"
    )
    assert payload["disable_notification"] is True


def test_d17_poller_acusa_nota_aceptada_en_silencio(inbox):
    """D17: el poller conserva el acuse silencioso tras aceptar una nota."""
    inbox.m.GET_UPDATES = [_update(60, text="nota aceptada")]
    assert inbox.m.run_once(inbox.ops) == 0
    payload = next(
        payload
        for method, payload in inbox.calls
        if method == "sendMessage" and payload.get("text") == "Recibido, para CO-1"
    )
    assert payload["disable_notification"] is True


def test_d18_cierre_por_t3_es_idempotente(inbox):
    question = {
        "id": "q-1",
        "tipo": "decision_proceso",
        "estado": "pending",
        "expires_epoch": inbox.m.time.time() + 60,
        "mensajes": [{"chat_sha": inbox.m.chat_hash("111"), "message_id": 1001}],
        "opciones": [["A", "a"], ["B", "b"]],
    }
    inbox.m.write_question(inbox.ops, "q-1", question)
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-1",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 0
    )
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-1",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 0
    )
    assert (
        json.loads((inbox.ops / inbox.m.QUESTIONS_NAME).read_text())["q-1"]["estado"]
        == "answered"
    )


def test_d18_rechazos_y_reintento_de_botones_sin_espejo_duplicado(inbox, monkeypatch):
    """D18: los rechazos no mutan el registro y los efectos cosmeticos reintentan."""
    # Mutante T14: T3 solo gana una pregunta pending y no debe duplicar el espejo.
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="missing",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 2
    )
    _question(inbox, "q-amb-1", clave="amb")
    _question(inbox, "q-amb-2", clave="amb")
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            key="amb",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 2
    )
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-amb-1",
            response_id="not-a-uuid",
            option=1,
        )
        == 2
    )
    _question(inbox, "q-expired-t3", estado="expired")
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-expired-t3",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 2
    )

    _question(inbox, "q-lock-t3")
    original_lock = inbox.m.ca._Lock

    class UnavailableLock:
        held = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(inbox.m.ca, "_Lock", lambda *_args: UnavailableLock())
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-lock-t3",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 2
    )
    monkeypatch.setattr(inbox.m.ca, "_Lock", original_lock)

    _question(inbox, "q-retry")
    attempts = {"edit": 0, "send": 0}

    def transport(method, payload):
        if method == "editMessageReplyMarkup":
            attempts["edit"] += 1
            return {"ok": attempts["edit"] > 1}
        if method == "sendMessage":
            attempts["send"] += 1
        return {"ok": True, "result": {"message_id": 500 + attempts["send"]}}

    inbox.m.API_TRANSPORT = transport
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-retry",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 0
    )
    first = inbox.m.load_questions(inbox.ops)["q-retry"]
    assert first["botones_cerrados"] is False
    assert first["espejo_enviado"] is True
    inbox.m.GET_UPDATES = []
    assert inbox.m.run_once(inbox.ops) == 0
    second = inbox.m.load_questions(inbox.ops)["q-retry"]
    assert second["botones_cerrados"] is True
    assert attempts == {"edit": 2, "send": 1}


def test_d19_respuesta_tardia_distinta_se_entrega_como_nota(inbox):
    question = {
        "id": "q-1",
        "tipo": "decision_proceso",
        "estado": "answered",
        "resuelta_opcion": 1,
        "resuelta_canal": "t3",
        "resuelta_utc": "now",
        "clave": "q-1",
    }
    inbox.m.write_question(inbox.ops, "q-1", question)
    inbox.m.GET_UPDATES = [_callback(data="q1:q-1:2")]
    assert inbox.m.run_once(inbox.ops) == 0
    text = (inbox.ops / inbox.m.MAILBOX_NAME).read_text()
    assert "respuesta_tardia_distinta" in text


def test_d19_legacy_respondida_no_abre_consulta_nueva(inbox):
    """D19: una respuesta posterior a una pregunta legacy queda como nota tardía."""
    inbox.m.write_question(
        inbox.ops,
        "q-legacy-tardia",
        {
            "id": "q-legacy-tardia",
            "tipo": "decision_proceso",
            "estado": "respondida",
            "resuelta_opcion": 1,
            "mensajes": [{"chat_sha": inbox.m.chat_hash("111"), "message_id": 1001}],
        },
    )
    inbox.m.GET_UPDATES = [_callback(data="q1:q-legacy-tardia:0")]
    assert inbox.m.run_once(inbox.ops) == 0
    note = _jsonl(inbox, inbox.m.MAILBOX_NAME)[-1]
    assert "respuesta_tardia" in json.dumps(note)
    assert "abrir_consulta_nueva" not in note


def test_d19_cierre_t3_distinto_tras_ganar_telegram_devuelve_3(inbox):
    """D19: el canal perdedor no puede sobrescribir la opción ganadora."""
    # Mutante T15: una respuesta tardía distinta no debe convertirse en un nuevo cierre.
    _question(
        inbox,
        "q-telegram-winner",
        estado="answered",
        resuelta_canal="telegram",
        resuelta_opcion=1,
        resuelta_utc="now",
    )
    before = (inbox.ops / inbox.m.QUESTIONS_NAME).read_bytes()
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="q-telegram-winner",
            response_id="12345678-1234-1234-1234-123456789012",
            option=0,
        )
        == 3
    )
    assert (inbox.ops / inbox.m.QUESTIONS_NAME).read_bytes() == before


def test_d20_legacy_question_is_readable(inbox):
    inbox.m.write_question(
        inbox.ops,
        "legacy",
        {
            "id": "legacy",
            "estado": "respondida",
            "canal_respuesta": "t3",
            "respuesta": 1,
            "respuesta_ts": "now",
        },
    )
    assert inbox.m.load_questions(inbox.ops)["legacy"]["estado"] == "answered"
    assert (
        inbox.m.close_by_t3(
            inbox.ops,
            question_id="legacy",
            response_id="12345678-1234-1234-1234-123456789012",
            option=1,
        )
        == 0
    )
    assert (
        inbox.m.load_questions(inbox.ops)["legacy"]["botones_cerrados"] == "no_aplica"
    )


def test_141d_d09_d17_orden_autoridad_aceptada_despierta_por_buzon(inbox, monkeypatch):
    """T3-284 (141d): un callback ACEPTADO (option 1) de orden_autoridad debe dejar
    fila en MAILBOX_NAME -- donde ``_wake_listen_update`` busca -- y disparar el
    wake (fila en ``delivery_inbox.jsonl`` con ref telegram:<update_id>), ademas de
    la fila en ORDERS_NAME ya cubierta por d13."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-si")
    inbox.m.GET_UPDATES = [_callback(1, "q1:q-si:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    mailbox_rows = _jsonl(inbox, inbox.m.MAILBOX_NAME)
    assert any(row.get("update_id") == 1 for row in mailbox_rows)
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 1
    delivery_rows = _jsonl(inbox, "delivery_inbox.jsonl")
    assert any(row.get("ref") == "telegram:1" for row in delivery_rows)


def test_141d_wake_summary_dice_si_para_orden_autoridad_aceptada(inbox, monkeypatch):
    """CO-260: el summary del wake debe decir sin ambiguedad que fue "si", con
    question_id, y conservar el texto original de la pregunta."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-resumen-si")
    inbox.m.GET_UPDATES = [
        _callback(41, "q1:q-resumen-si:1", text="autorizas hazlo ya? si/no")
    ]
    assert inbox.m.run_once(inbox.ops) == 0
    row = next(
        r
        for r in _jsonl(inbox, "delivery_inbox.jsonl")
        if r.get("ref") == "telegram:41"
    )
    assert "orden_autoridad=si" in row["summary"]
    assert "orden_autoridad=no" not in row["summary"]
    assert "q-resumen-si" in row["summary"]
    assert "autorizas hazlo ya? si/no" in row["summary"]


def test_141d_wake_summary_dice_no_para_orden_autoridad_rechazada(inbox, monkeypatch):
    """CO-260: el "no" debe leerse de forma distinta del "si" en el mismo buzon."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-resumen-no")
    inbox.m.GET_UPDATES = [
        _callback(42, "q1:q-resumen-no:0", text="autorizas hazlo ya? si/no")
    ]
    assert inbox.m.run_once(inbox.ops) == 0
    row = next(
        r
        for r in _jsonl(inbox, "delivery_inbox.jsonl")
        if r.get("ref") == "telegram:42"
    )
    assert "orden_autoridad=no" in row["summary"]
    assert "orden_autoridad=si" not in row["summary"]
    assert "q-resumen-no" in row["summary"]


def test_141d_wake_summary_dice_opcion_para_accepted_c8(inbox, monkeypatch):
    """CO-260: una pregunta C-8 (no orden_autoridad) tambien debe decir que es una
    respuesta y que opcion se eligio, no solo repetir la pregunta."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-resumen-c8", tipo="decision_proceso")
    inbox.m.GET_UPDATES = [
        _callback(43, "q1:q-resumen-c8:1", text="elige una opcion del proceso")
    ]
    assert inbox.m.run_once(inbox.ops) == 0
    row = next(
        r
        for r in _jsonl(inbox, "delivery_inbox.jsonl")
        if r.get("ref") == "telegram:43"
    )
    assert "opcion=1" in row["summary"]
    assert "q-resumen-c8" in row["summary"]
    assert "elige una opcion del proceso" in row["summary"]


def test_141d_orden_autoridad_aceptada_no_aparece_en_pendientes(inbox, monkeypatch):
    """CO-260: --pendientes es para notas libres por rutear; una fila ya resuelta
    por botones no debe aparecer ahi como si fuera un mensaje del usuario."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-no-pendiente")
    inbox.m.GET_UPDATES = [_callback(44, "q1:q-no-pendiente:1")]
    assert inbox.m.run_once(inbox.ops) == 0
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert inbox.m.main(["--ops-dir", str(inbox.ops), "--pendientes"]) == 0
    printed_update_ids = {
        json.loads(line)["update_id"]
        for line in buf.getvalue().splitlines()
        if line.strip()
    }
    assert 44 not in printed_update_ids


def test_141d_d09_d17_orden_autoridad_rechazada_tambien_despierta(inbox, monkeypatch):
    """La opcion "no" (option 0) de orden_autoridad tambien es una respuesta valida
    del usuario: debe dejar fila en MAILBOX_NAME y disparar el wake, sin crear
    fila en ORDERS_NAME."""
    inbox.m.LISTEN_TASK_MODE = True
    monkeypatch.setattr(inbox.m, "_watchdog_alarm_if_stale", lambda _ops: True)
    _question(inbox, "q-no")
    inbox.m.GET_UPDATES = [_callback(2, "q1:q-no:0")]
    assert inbox.m.run_once(inbox.ops) == 0
    mailbox_rows = _jsonl(inbox, inbox.m.MAILBOX_NAME)
    assert any(row.get("update_id") == 2 for row in mailbox_rows)
    assert len(_jsonl(inbox, inbox.m.ORDERS_NAME)) == 0
    delivery_rows = _jsonl(inbox, "delivery_inbox.jsonl")
    assert any(row.get("ref") == "telegram:2" for row in delivery_rows)


def _probe_doubles(
    inbox_module, monkeypatch, *, vivos=(), hook=None, timeout=False
) -> tuple[list[tuple[int, int]], list[int]]:
    """Instala dobles para liveness sin ejecutar ``os.kill`` real.

    Before: ``inbox_module`` usa ``p7_common`` para consultar PIDs.
    During: sustituye el ``os.kill`` global y la rama Windows de ``p7_common``.
    After: devuelve llamadas a senales y consultas observadas.
    """
    import subprocess as real_subprocess

    killed = []
    queries = []
    alive = {int(pid) for pid in vivos}

    def fake_kill(pid, signal):
        killed.append((pid, signal))
        if hook is not None:
            hook("kill", int(pid))
        raise ProcessLookupError(pid)

    def fake_run(command, **_kwargs):
        pid = int(str(command[2]).split()[-1])
        queries.append(pid)
        if hook is not None:
            hook("run", pid)
        if timeout:
            raise real_subprocess.TimeoutExpired(command, 5)
        stdout = str(pid) if pid in alive else ""
        return types.SimpleNamespace(returncode=0, stdout=stdout)

    from scripts.flight import p7_common

    monkeypatch.setattr(
        p7_common, "os", types.SimpleNamespace(name="nt", kill=fake_kill)
    )
    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(
        p7_common, "shutil", types.SimpleNamespace(which=lambda _: "tasklist")
    )
    monkeypatch.setattr(
        p7_common,
        "subprocess",
        types.SimpleNamespace(
            run=fake_run,
            SubprocessError=real_subprocess.SubprocessError,
            TimeoutExpired=real_subprocess.TimeoutExpired,
        ),
    )
    return killed, queries


def _write_lease(inbox, value) -> Path:
    """Escribe una lease sintetica para los casos 248p.

    Before: ``inbox`` ofrece el directorio de operaciones y ``value`` es JSON.
    During: serializa la lease en su ruta canonica.
    After: devuelve la ruta escrita sin arrancar el lector.
    """
    path = inbox.m.lease_path(inbox.ops)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_248p_p01_windows_no_manda_senal(inbox, monkeypatch) -> None:
    """p-01: Windows consulta tasklist y nunca manda una senal.

    Before: existe una lease vigente de otro pid.
    During: se ejecuta la adquisicion con tasklist doble.
    After: la lease sigue bloqueando sin llamadas a ``os.kill``.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos={4321})
    _write_lease(
        inbox, {"pid": 4321, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    )
    result = inbox.m._acquire_lease(inbox.ops)
    assert killed == []
    assert result is None
    assert queries == [4321]


def test_248p_p02_caducado_no_pregunta_por_nadie(inbox, monkeypatch) -> None:
    """p-02: una lease caducada se recupera sin consultar al propietario.

    Before: la lease tiene un plazo vencido.
    During: se intenta adquirirla con dobles de liveness.
    After: se recupera sin consultas ni senales.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos={4321})
    path = _write_lease(inbox, {"pid": 4321, "expires_epoch": inbox.m._now() - 1})
    result = inbox.m._acquire_lease(inbox.ops)
    assert killed == []
    assert queries == []
    assert result == path
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_248p_p03_muerto_se_recupera_con_su_plazo_entero(inbox, monkeypatch) -> None:
    """p-03: el plazo empieza despues de la consulta lenta de liveness.

    Before: el propietario no aparece en tasklist y el reloj es controlable.
    During: tasklist adelanta el reloj antes de crear la nueva lease.
    After: el plazo completo parte de la hora posterior a la consulta.
    """
    clock = [100.0]
    queried_at = []

    def now():
        return clock[0]

    def advance(event, _pid):
        if event == "run":
            queried_at.append(clock[0])
            clock[0] = 105.0

    monkeypatch.setattr(inbox.m, "_now", now)
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos=set(), hook=advance)
    path = _write_lease(inbox, {"pid": 4321, "expires_epoch": 110.0})
    result = inbox.m._acquire_lease(inbox.ops)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert killed == []
    assert result == path
    assert queries == [4321]
    assert queried_at == [100.0]
    assert data["pid"] == os.getpid()
    assert data["expires_epoch"] == 105.0 + inbox.m.LEASE_TTL_S


def test_248p_p04_ante_la_duda_no_se_quita(inbox, monkeypatch) -> None:
    """p-04: un timeout de tasklist conserva la lease byte a byte.

    Before: la lease vigente pertenece a un pid cuya consulta expira.
    During: se adquiere con ``TimeoutExpired`` en el doble de tasklist.
    After: no se borra ni se manda ninguna senal.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, timeout=True)
    path = _write_lease(
        inbox, {"pid": 4321, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    )
    before = path.read_bytes()
    result = inbox.m._acquire_lease(inbox.ops)
    assert path.read_bytes() == before
    assert result is None
    assert queries == [4321]
    assert killed == []


@pytest.mark.parametrize(
    "pid", [None, "x", 0, -5], ids=["null", "texto", "cero", "negativo"]
)
def test_248p_p05_pid_ilegible_no_bloquea(inbox, monkeypatch, pid) -> None:
    """p-05: un pid ilegible no impide recuperar una lease vigente.

    Before: la lease contiene uno de los cuatro valores ilegibles.
    During: se intenta adquirir sin llegar a tasklist.
    After: la lease nueva pertenece al proceso actual.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos={4321})
    path = _write_lease(
        inbox, {"pid": pid, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    )
    assert inbox.m._acquire_lease(inbox.ops) == path
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert killed == []
    assert queries == []


@pytest.mark.parametrize(
    "expires_epoch", ["x", [1], 10**400], ids=["texto", "lista", "enorme"]
)
def test_248p_p05_plazo_ilegible_dueno_muerto_se_recupera(
    inbox, monkeypatch, expires_epoch
) -> None:
    """p-05: un plazo ilegible no bloquea la recuperacion de un pid muerto.

    Before: la lease contiene un plazo que no se puede convertir a ``float``.
    During: tasklist doble no encuentra al pid 4321.
    After: se recupera la lease sin senales y con el pid actual.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos=set())
    path = _write_lease(inbox, {"pid": 4321, "expires_epoch": expires_epoch})
    result = inbox.m._acquire_lease(inbox.ops)
    assert result == path
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert queries == [4321]
    assert killed == []


@pytest.mark.parametrize(
    "expires_epoch", ["x", [1], 10**400], ids=["texto", "lista", "enorme"]
)
def test_248p_p05_plazo_ilegible_dueno_vivo_no_se_quita(
    inbox, monkeypatch, expires_epoch
) -> None:
    """p-05: un plazo ilegible no permite quitar la lease de un pid vivo.

    Before: la lease contiene un plazo no convertible y el pid 4321 esta vivo.
    During: tasklist doble consulta al propietario.
    After: los bytes permanecen iguales y no se manda ninguna senal.
    """
    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos={4321})
    path = _write_lease(inbox, {"pid": 4321, "expires_epoch": expires_epoch})
    before = path.read_bytes()
    result = inbox.m._acquire_lease(inbox.ops)
    assert path.read_bytes() == before
    assert result is None
    assert queries == [4321]
    assert killed == []


def test_248p_p06_arranca_como_guion_suelto(monkeypatch) -> None:
    """p-06: la carga por ruta hermana funciona sin el paquete scripts.

    Before: ``scripts`` y ``scripts.flight`` no estan disponibles en imports.
    During: se carga ``telegram_inbox.py`` por su ruta absoluta.
    After: el pid actual se reconoce como vivo.
    """
    monkeypatch.setitem(sys.modules, "scripts", None)
    monkeypatch.setitem(sys.modules, "scripts.flight", None)
    module = _load(f"telegram_inbox_standalone_{os.getpid()}")
    assert module._pid_alive(os.getpid()) is True


def test_248p_p08_no_borra_el_permiso_de_otro(inbox, monkeypatch) -> None:
    """p-08: una lease cambiada durante tasklist nunca se borra.

    Before: otro lector puede escribir una lease vigente durante la consulta.
    During: el gancho reemplaza la lease en la primera llamada a run o kill.
    After: quedan exactamente los bytes del otro lector y no se toma la lease.
    """
    other = {"pid": 8765, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    writes = {"count": 0}

    def race(event, _pid):
        if event in {"run", "kill"} and writes["count"] == 0:
            writes["count"] += 1
            _write_lease(inbox, other)

    killed, queries = _probe_doubles(inbox.m, monkeypatch, vivos={8765}, hook=race)
    _write_lease(
        inbox, {"pid": 4321, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    )
    result = inbox.m._acquire_lease(inbox.ops)
    assert inbox.m.lease_path(inbox.ops).read_bytes() == json.dumps(other).encode(
        "utf-8"
    )
    assert result is None
    assert killed == []
    assert queries == [4321, 8765]


def test_248p_p08_nan_se_recupera(inbox, monkeypatch) -> None:
    """p-08: NaN no consta como lease vigente y permite recuperar.

    Before: el plazo JSON es ``NaN`` y el pid ajeno figura vivo.
    During: se evalua la lease con bytes y tasklist doble.
    After: la lease queda en manos del proceso actual.
    """
    _probe_doubles(inbox.m, monkeypatch, vivos={4321})
    path = _write_lease(inbox, {"pid": 4321, "expires_epoch": float("nan")})
    assert inbox.m._acquire_lease(inbox.ops) == path
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_248p_p08_relectura_fallida_se_recupera(inbox, monkeypatch) -> None:
    """p-08: una relectura fallida deja un tercer intento disponible.

    Before: la segunda lectura de la lease falla solo una vez.
    During: se intenta adquirir con una lectura transitoriamente prohibida.
    After: el tercer intento recupera la lease en la misma llamada.
    """
    _probe_doubles(inbox.m, monkeypatch, vivos=set())
    path = _write_lease(
        inbox, {"pid": 4321, "expires_epoch": inbox.m._now() + inbox.m.LEASE_TTL_S}
    )
    original = Path.read_bytes
    calls = {"count": 0}

    def flaky_read(candidate):
        if candidate == path:
            calls["count"] += 1
            if calls["count"] == 2:
                raise PermissionError("transitorio")
        return original(candidate)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    assert inbox.m._acquire_lease(inbox.ops) == path
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
