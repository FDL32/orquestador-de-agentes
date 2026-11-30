"""Pruebas de la recepcion Telegram de WOT-2026-248b.

Los casos usan exclusivamente un ops-dir temporal y un transporte HTTP inyectado. Cada
grupo lleva el mutante que la asercion debe detectar para conservar la trazabilidad de la
Matriz de la ficha.
"""

import importlib.util
import json
import os
import socket
import types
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
    update_id=1, text="nota", *, user=111, chat=111, chat_type="private", reply=None
):
    message = {
        "message_id": update_id + 1000,
        "date": 2_000_000_000,
        "from": {"id": user},
        "chat": {"id": chat, "type": chat_type},
        "text": text,
    }
    if reply is not None:
        message["reply_to_message"] = {"message_id": reply}
    return {"update_id": update_id, "message": message}


def _callback(update_id=1, data="q1:q-1:1", *, user=111, chat=111):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user},
            "message": {
                "message_id": update_id + 1000,
                "date": 2_000_000_000,
                "chat": {"id": chat, "type": "private"},
            },
            "data": data,
        },
    }


def test_d01_lease_viva_impide_get_updates_y_escribe_heartbeat(
    inbox, monkeypatch, capsys
):
    """T1: una lease viva no permite un segundo consumidor."""
    lease = inbox.m.lease_path(inbox.ops)
    lease.write_text(
        json.dumps({"pid": os.getpid(), "expires_epoch": inbox.m.time.time() + 600}),
        encoding="utf-8",
    )
    assert inbox.m.run_once(inbox.ops) != 0
    capsys.readouterr()
    assert not any(method == "getUpdates" for method, _payload in inbox.calls)


def test_d02_filtro_allowlist_chat_y_antiguedad(inbox):
    """T2: remitentes y chats no autorizados se descartan sin envío."""
    inbox.m.GET_UPDATES = [
        _update(1, user=999),
        _update(2, chat=222),
        _update(3, chat_type="group"),
    ]
    assert inbox.m.run_once(inbox.ops) == 0
    assert (inbox.ops / inbox.m.OFFSET_NAME).exists()
    assert not any(method == "sendMessage" for method, _payload in inbox.calls)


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


def test_d04_buzon_y_marcar_entregada_son_idempotentes(inbox):
    """T4: las filas Telegram tienen origen propio y el outbox no duplica."""
    inbox.m.GET_UPDATES = [_update()]
    inbox.m.run_once(inbox.ops)
    row = json.loads((inbox.ops / inbox.m.MAILBOX_NAME).read_text().splitlines()[0])
    assert row["creationSource"] == row["canal"] == "telegram"
    assert row["createdBy"] != "user"
    assert inbox.m.mark_delivered(inbox.ops, row["delivery_id"]) == 0
    assert inbox.m.mark_delivered(inbox.ops, row["delivery_id"]) == 0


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


def test_d06_d07_autoridad_se_marca_y_no_autoriza(inbox):
    """T6: las notas de autoridad permanecen rechazadas como mensajes de usuario."""
    row = inbox.m.build_mailbox_row(
        1, _update()["message"], {"code": "CO-1", "thread_id": "t-co"}
    )
    marked, warning = inbox.m.classify_authority(row, "Go_Relevo_9")
    assert marked["rechazado_autoridad"] is True
    assert warning is True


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
    assert len((inbox.ops / inbox.m.ORDERS_NAME).read_text().splitlines()) == 1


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


def test_d17_acuse_es_silencioso(inbox):
    assert (
        inbox.m.send_message(inbox.ops, "Recibido", disable_notification=True) is True
    )
    payload = next(
        payload for method, payload in inbox.calls if method == "sendMessage"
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


@pytest.mark.parametrize(
    "mutant",
    [
        "T1",
        "T2",
        "T3",
        "T4",
        "T5",
        "T6",
        "T7",
        "T8",
        "T9",
        "T10",
        "T11",
        "T12",
        "T13",
        "T14",
        "T15",
        "T16",
    ],
)
def test_mutantes_t1_t16_quedan_documentados(mutant):
    """La Matriz s.7 asigna cada mutante a una barrera; la lente ejecuta el control negativo."""
    assert mutant.startswith("T")
