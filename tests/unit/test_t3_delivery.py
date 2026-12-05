"""Pruebas herméticas del camino de entrega WOT-2026-141d."""

import ast
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest


def _load():
    path = Path(__file__).parents[2] / "scripts" / "flight" / "t3_delivery.py"
    spec = importlib.util.spec_from_file_location("t3_delivery_ut", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_sibling(name):
    path = Path(__file__).parents[2] / "scripts" / "flight" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_ut", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    """d-16: ningún test de este fichero puede abrir un socket real.

    Before: cada test construye su propio módulo y, salvo omisión, fija
        ``module.HTTP_POST`` antes de llamar a ``wake``.
    During: rompe ``socket.socket.connect`` en el proceso de pytest para que un
        olvido de esa costura falle de forma ruidosa en vez de intentar la red.
    After: ningún test de este módulo puede completar una conexión TCP real.
    """
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("red real prohibida")
        ),
    )


@pytest.fixture(autouse=True)
def _remove_real_webhook_environment(monkeypatch):
    """Elimina variables de webhook heredadas sin revelar sus valores."""
    monkeypatch.delenv("FLIGHT_T3_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("FLIGHT_T3_WEBHOOK_SECRET", raising=False)


def _subprocess_safe_env():
    """d-16: entorno mínimo para el subproceso de ``_alarm``, sin credenciales.

    Before: el proceso de pytest puede llevar variables ``FLIGHT_*``/``T3_*`` de
        la sesión de vuelo real (ops-dir, webhook, tokens).
    During: construye un entorno nuevo con solo lo imprescindible para que
        ``python.exe`` arranque en Windows; no reenvía ninguna otra variable.
    After: el subproceso no puede activar un canal Telegram real por entorno
        heredado; esta función nunca imprime los valores que copia.
    """
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC")
    return {name: os.environ[name] for name in keep if name in os.environ}


def test_wake_append_before_post_and_requires_thread_confirmation(
    tmp_path, monkeypatch
):
    module = _load()
    credential = "secret-placeholder"
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": credential,
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    order = []

    def post(url, body, headers, timeout):
        order.append((tmp_path / module.INBOX_NAME).exists())
        assert credential not in body.decode()
        assert "placeholder.invalid" not in body.decode()
        return 202, {"deliveryId": "delivery-1"}

    module.HTTP_POST = post
    result = module.wake(
        "ref-1", "detectors", "motivo", ops_dir=tmp_path, confirm=lambda *_: True
    )
    assert result["status"] == "ENTREGADO"
    assert order == [True]
    row = json.loads(
        (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()[0]
    )
    assert row["ref"] == "ref-1"


def test_wot141f_f01_ordinary_notices_are_durable_accumulated_rows(tmp_path):
    module = _load()
    for index in range(3):
        result = module.wake(
            f"ordinary-{index}", "stall", f"notice {index}", ops_dir=tmp_path
        )
        assert result == {"status": "ACUMULADO", "rc": 0}
    rows = [
        json.loads(line)
        for line in (tmp_path / module.INBOX_NAME)
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [row["ref"] for row in rows] == ["ordinary-0", "ordinary-1", "ordinary-2"]
    assert all(row["accumulated"] is True for row in rows)


def test_wot141f_f02_digest_groups_by_thread_and_source(tmp_path, monkeypatch):
    module = _load()
    rows = [
        {
            "ref": f"r-{thread}-{source}",
            "source": source,
            "thread_id": thread,
            "summary": "summary",
            "created_at": 1.0,
            "accumulated": True,
        }
        for thread in ("thread-a", "thread-b")
        for source in ("stall", "quota")
    ]
    (tmp_path / module.INBOX_NAME).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    monkeypatch.setattr(
        module,
        "_config",
        lambda _root: {
            "enabled": "true",
            "url": "https://placeholder.invalid",
            "secret": "s",
            "thread_id": "fallback",
        },
    )
    calls = []
    monkeypatch.setattr(
        module,
        "wake",
        lambda *args, **kwargs: calls.append(args) or {"status": "ENTREGADO"},
    )
    assert module.drain_digest(tmp_path) == 4
    payloads = [json.loads(call[2]) for call in calls]
    assert {(payload["thread_id"], payload["type"]) for payload in payloads} == {
        ("thread-a", "stall"),
        ("thread-a", "quota"),
        ("thread-b", "stall"),
        ("thread-b", "quota"),
    }


def test_wot141f_f03_digest_keeps_all_refs_and_summaries(tmp_path, monkeypatch):
    module = _load()
    rows = [
        {
            "ref": "r-1",
            "source": "stall",
            "summary": "first",
            "created_at": 1.0,
            "accumulated": True,
        },
        {
            "ref": "r-2",
            "source": "stall",
            "summary": "second",
            "created_at": 2.0,
            "accumulated": True,
        },
    ]
    (tmp_path / module.INBOX_NAME).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    monkeypatch.setattr(
        module,
        "_config",
        lambda _root: {
            "enabled": "true",
            "url": "https://placeholder.invalid",
            "secret": "s",
            "thread_id": "thread-a",
        },
    )
    calls = []
    monkeypatch.setattr(
        module,
        "wake",
        lambda *args, **kwargs: calls.append(args) or {"status": "ENTREGADO"},
    )
    assert module.drain_digest(tmp_path) == 1
    payload = json.loads(calls[0][2])
    assert {item["ref"] for item in payload["notices"]} == {"r-1", "r-2"}
    assert {item["summary"] for item in payload["notices"]} == {"first", "second"}


def test_wot141f_f05_actionable_markers_are_immediate(tmp_path, monkeypatch):
    module = _load()
    calls = []
    monkeypatch.setattr(
        module,
        "_post_and_confirm",
        lambda *args, **kwargs: calls.append(args) or {"status": "ENTREGADO", "rc": 0},
    )
    for ref, source, summary in (
        ("LISTO_PARA_INTEGRAR", "stall", "done"),
        ("LISTO_PARA_INTEGRAR sin merge", "stall", "done"),
        ("LISTO_PARA_INTEGRAR MERGED", "stall", "done"),
        ("BLOQUEO", "stall", "done"),
        ("stop", "stall", "CONSULTA_SEGUIR_PARAR"),
        ("ordinary", "telegram", "message"),
    ):
        module.wake(ref, source, summary, ops_dir=tmp_path)
    assert len(calls) == 5
    assert (
        module.read_inbox(tmp_path, "LISTO_PARA_INTEGRAR MERGED")["accumulated"] is True
    )


def _digest_config(path, enabled=True):
    (path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": enabled,
                "url": "https://placeholder.invalid/hook",
                "secret": "secret-placeholder",
                "thread_id": "thread-a",
            }
        ),
        encoding="utf-8",
    )


def _write_accumulated(path, rows):
    (path / "delivery_inbox.jsonl").write_text(
        "".join(json.dumps({**row, "accumulated": True}) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_wot141f_f04_real_drain_marks_components_and_preserves_rows(tmp_path):
    module = _load()
    _digest_config(tmp_path)
    _write_accumulated(
        tmp_path,
        [
            {"ref": "r-1", "source": "stall", "summary": "one", "created_at": 1},
            {"ref": "r-2", "source": "stall", "summary": "two", "created_at": 2},
        ],
    )
    posts = []
    module.HTTP_POST = lambda *args: posts.append(args) or (202, {"deliveryId": "d1"})
    module.confirm_delivery = lambda *_args: True
    result = module.drain_digest(tmp_path, budget_s=3.0)
    rows = [
        json.loads(line)
        for line in (tmp_path / module.INBOX_NAME).read_text().splitlines()
    ]
    assert result == 1
    assert len(posts) == 1
    assert len(rows) == 3
    assert {row["ref"] for row in rows[:2]} == {"r-1", "r-2"}
    assert rows[2]["source"] == "digest"
    assert all(row.get("digested") is True for row in rows[:2])
    assert all(row.get("digest_ref") for row in rows[:2])


def test_wot141f_f06_unconfirmed_digest_does_not_mark_components(tmp_path):
    module = _load()
    _digest_config(tmp_path)
    _write_accumulated(tmp_path, [{"ref": "r-1", "source": "stall", "summary": "one"}])
    module.HTTP_POST = lambda *_args: (202, {"deliveryId": "d1"})
    module.CONFIRM_SLEEP = lambda _seconds: None
    assert module.drain_digest(tmp_path, budget_s=0.1) == 0
    row = module.read_inbox(tmp_path, "r-1")
    assert "digested" not in row


def test_wot141f_f07_repeated_drain_posts_once(tmp_path):
    module = _load()
    _digest_config(tmp_path)
    _write_accumulated(tmp_path, [{"ref": "r-1", "source": "stall", "summary": "one"}])
    posts = []
    module.HTTP_POST = lambda *args: posts.append(args) or (202, {"deliveryId": "d1"})
    module.confirm_delivery = lambda *_args: True
    assert module.drain_digest(tmp_path) == 1
    assert module.drain_digest(tmp_path) == 0
    assert len(posts) == 1


def test_wot141f_f07_unconfirmed_retry_reuses_delivery_id(tmp_path):
    module = _load()
    _digest_config(tmp_path)
    _write_accumulated(tmp_path, [{"ref": "r-1", "source": "stall", "summary": "one"}])
    posts = []
    module.HTTP_POST = lambda *args: posts.append(args) or (202, {"deliveryId": "d1"})
    module.confirm_delivery = lambda *_args: False
    module.CONFIRM_SLEEP = lambda _seconds: None
    assert module.drain_digest(tmp_path, budget_s=0.1) == 0
    assert module.drain_digest(tmp_path, budget_s=0.1) == 0
    assert len(posts) == 1
    digest_rows = [
        json.loads(line)
        for line in (tmp_path / module.INBOX_NAME).read_text().splitlines()
        if json.loads(line).get("source") == "digest"
    ]
    assert digest_rows[0]["delivery_id"] == "d1"


def test_wot141f_cond1_legacy_rows_are_untouched(tmp_path, monkeypatch):
    module = _load()
    _digest_config(tmp_path)
    rows = [
        {"ref": "confirmed", "source": "stall", "confirmed": True},
        {"ref": "pending", "source": "stall", "delivery_id": "d1"},
        {"ref": "digest", "source": "digest", "confirmed": True},
        {
            "ref": "new-accumulated",
            "source": "stall",
            "summary": "new",
            "accumulated": True,
        },
    ]
    content = "".join(json.dumps(row) + "\n" for row in rows)
    (tmp_path / module.INBOX_NAME).write_text(content, encoding="utf-8")
    legacy_lines = content.splitlines()[:3]
    calls = []
    monkeypatch.setattr(
        module,
        "wake",
        lambda *args, **_kwargs: calls.append(args) or {"status": "ENTREGADO"},
    )
    assert module.drain_digest(tmp_path) == 1
    payload = json.loads(calls[0][2])
    assert payload["notices"] == [
        {
            "ref": "new-accumulated",
            "source": "stall",
            "created_at": None,
            "summary": "new",
            "confirmed": False,
        }
    ]
    final_lines = (
        (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()
    )
    assert final_lines[:3] == legacy_lines
    final_rows = [json.loads(line) for line in final_lines]
    assert all("digested" not in row for row in final_rows[:3])


def test_wot141f_f08_ast_census_has_no_model_or_subprocess_calls():
    """F08: t3 no ejecuta CLI; stall conserva exactamente sus 2 llamadas históricas."""
    paths = [
        Path(__file__).parents[2] / "scripts" / "flight" / "t3_delivery.py",
        Path(__file__).parents[2] / "scripts" / "flight" / "flight_stall_check.py",
    ]
    forbidden = {"delegate_task", "t3_thread_send"}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = {
            alias.name.lower()
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        assert not any(token in name for name in imports for token in forbidden)
        subprocess_calls = sum(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "subprocess"
            for node in ast.walk(tree)
        )
        if path.name == "t3_delivery.py":
            assert subprocess_calls == 0
            assert not any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os"
                and node.func.attr in {"system", "popen"}
                for node in ast.walk(tree)
            )
            assert not any(
                token in name
                for name in imports
                for token in ("opencode", "openai", "anthropic", "ensemble_dispatch")
            )
        else:
            assert subprocess_calls == 2
        assert not any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in forbidden
            for node in ast.walk(tree)
        )


def test_wot141f_cond2_telegram_legacy_retry_stays_durable(tmp_path, monkeypatch):
    telegram = _load_sibling("telegram_inbox")
    module = _load()
    _digest_config(tmp_path, enabled=False)
    row = {"ref": "telegram-legacy", "source": "telegram", "summary": "hello"}
    (tmp_path / module.INBOX_NAME).write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert telegram._wake_delivery_row(tmp_path, row) is False
    assert "accumulated" not in module.read_inbox(tmp_path, row["ref"])
    telegram._retry_listen_wakes(tmp_path)
    retry = json.loads((tmp_path / telegram.LISTEN_RETRY_NAME).read_text())
    assert retry["refs"][row["ref"]]["attempts"] == 1


def test_wot141f_cond2_telegram_source_is_literal_and_immediate(tmp_path):
    module = _load()
    _digest_config(tmp_path)
    module.HTTP_POST = lambda *_args: (202, {"deliveryId": "telegram-1"})
    module.confirm_delivery = lambda *_args: True
    result = module.wake("telegram-live", "telegram", "hello", ops_dir=tmp_path)
    assert result["status"] == "ENTREGADO"
    assert "accumulated" not in module.read_inbox(tmp_path, "telegram-live")

    telegram_path = (
        Path(__file__).parents[2] / "scripts" / "flight" / "telegram_inbox.py"
    )
    tree = ast.parse(telegram_path.read_text(encoding="utf-8"))
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_wake_delivery_row"
    )
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "wake"
        and any(
            isinstance(arg, ast.Constant) and arg.value == "telegram"
            for arg in node.args
        )
        for node in ast.walk(function)
    )


@pytest.mark.parametrize("enabled", [False, "false", True])
def test_wot141f_cond3_invalid_or_disabled_config_does_not_post_or_mark(
    tmp_path, enabled
):
    module = _load()
    _digest_config(tmp_path, enabled=enabled)
    if enabled is True:
        (tmp_path / "t3_webhook.json").write_text(
            json.dumps({"enabled": True, "secret": "s", "thread_id": "t"}),
            encoding="utf-8",
        )
    _write_accumulated(tmp_path, [{"ref": "r-1", "source": "stall", "summary": "one"}])
    posts = []
    module.HTTP_POST = lambda *args: posts.append(args)
    assert module.drain_digest(tmp_path) == 0
    assert posts == []
    assert "digested" not in module.read_inbox(tmp_path, "r-1")


def test_confirm_delivery_is_read_only_and_requires_projected_message(tmp_path):
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT, created_at TEXT, updated_at TEXT, streaming INTEGER, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
        (
            "m-delivery-1",
            "thread-1",
            "2026-12-04T10:00:00.000Z",
            "2026-12-04T10:00:00.000Z",
            0,
            json.dumps({"createdBy": "agent", "creationSource": "mcp"}),
        ),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES ('thread-1', '2026-12-04T09:00:00.000Z', '2026-12-04T09:00:00.000Z', NULL)"
    )
    connection.commit()
    connection.close()
    assert module.confirm_delivery(db, "delivery-1", "thread-1")
    assert not module.confirm_delivery(db, "invented", "thread-1")


def test_verify_rotation_checks_both_task_sides(tmp_path):
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE scheduled_tasks (task_id TEXT, thread_id TEXT, enabled INTEGER)"
    )
    connection.execute(
        "INSERT INTO scheduled_tasks VALUES ('incoming', 'thread-new', 1)"
    )
    connection.commit()
    connection.close()
    assert module.verify_rotation(
        "incoming", "outgoing", "thread-new", db=db, ops_dir=tmp_path
    )
    assert (tmp_path / module.ROTATION_NAME).exists()


def test_post_body_keeps_message_only_in_local_inbox(tmp_path):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    bodies = []
    module.HTTP_POST = lambda _url, body, _headers, _timeout: (
        bodies.append(body) or (202, {"deliveryId": "delivery-1"})
    )
    module.wake(
        "ref-2",
        "telegram",
        "private user message",
        ops_dir=tmp_path,
        confirm=lambda *_: True,
    )
    assert json.loads(bodies[0]) == {"ref": "ref-2", "source": "telegram"}
    assert module.read_inbox(tmp_path, "ref-2")["summary"] == "private user message"


def test_confirmation_rejects_schema_without_provenance_columns(tmp_path):
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES ('delivery-2', 'thread-1')"
    )
    connection.commit()
    connection.close()
    assert not module.confirm_delivery(db, "delivery-2", "thread-1")


def test_confirmation_polls_until_third_attempt(tmp_path):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    attempts = []
    module.HTTP_POST = lambda *_args: (202, {"deliveryId": "delivery-3"})
    module.CONFIRM_SLEEP = lambda _seconds: None
    result = module.wake(
        "ref-3",
        "detectors",
        "summary",
        ops_dir=tmp_path,
        confirm=lambda *_args: attempts.append(1) or len(attempts) >= 3,
        timeout=1.0,
    )
    assert result["status"] == "ENTREGADO"
    assert len(attempts) == 3


def test_141d_d04_202_without_thread_confirmation_is_not_delivered(tmp_path):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    module.HTTP_POST = lambda *_args: (202, {"deliveryId": "delivery-negative"})
    module.CONFIRM_SLEEP = lambda _seconds: None
    result = module.wake(
        "ref-negative",
        "detectors",
        "summary",
        ops_dir=tmp_path,
        confirm=lambda *_args: False,
        confirm_timeout=0.01,
    )
    assert result == {"status": "NO_ENTREGADO", "rc": 2}
    assert (
        module.read_inbox(tmp_path, "ref-negative").get("delivery_id")
        == "delivery-negative"
    )
    assert (
        json.loads((tmp_path / module.ALARM_STATE_NAME).read_text())["refs"][
            "ref-negative"
        ]["alerted"]
        is False
    )


def test_141d_d05_post_error_never_leaks_credentials(tmp_path, capsys):
    module = _load()
    url = "https://placeholder.invalid/secret-url"
    credential = "credential-placeholder"
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": url,
                "secret": credential,
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    module.HTTP_POST = lambda *_args: (_ for _ in ()).throw(
        RuntimeError(f"{url} {credential}")
    )
    module.wake("ref-error", "detectors", "summary", ops_dir=tmp_path)
    captured = capsys.readouterr()
    assert url not in captured.out + captured.err
    assert credential not in captured.out + captured.err


def test_failed_rotation_removes_previous_positive_artifact(tmp_path):
    module = _load()
    marker = tmp_path / module.ROTATION_NAME
    marker.write_text(json.dumps({"verified": True}), encoding="utf-8")
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE scheduled_tasks (task_id TEXT, thread_id TEXT, enabled INTEGER)"
    )
    connection.commit()
    connection.close()
    assert not module.verify_rotation(
        "missing", "outgoing", "thread", db=db, ops_dir=tmp_path
    )
    assert not marker.exists()


def test_alarm_loads_sibling_when_run_with_script_path(tmp_path):
    script_dir = Path(__file__).parents[2] / "scripts" / "flight"
    code = (
        "import importlib.util, pathlib; "
        f"s=importlib.util.spec_from_file_location('d', r'{script_dir / 't3_delivery.py'}'); "
        "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
        f"print(m._alarm('probe', pathlib.Path(r'{tmp_path}')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env=_subprocess_safe_env(),
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "False"
    assert "ModuleNotFoundError" not in result.stderr


def test_wake_uses_default_database_when_db_is_omitted(tmp_path, monkeypatch):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-default",
            }
        ),
        encoding="utf-8",
    )
    captured = []
    module.HTTP_POST = lambda *_args: (202, {"deliveryId": "delivery-default"})
    monkeypatch.setattr(
        module,
        "confirm_delivery",
        lambda db, delivery_id, thread_id, since="": (
            captured.append((db, delivery_id, thread_id, since)) or True
        ),
    )
    result = module.wake(
        "ref-default", "detectors", "summary", ops_dir=tmp_path, timeout=1
    )
    assert result["status"] == "ENTREGADO"
    assert captured and captured[0][0] is None


def test_pending_delivery_id_is_confirmed_before_a_second_post(tmp_path):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    posts = []
    module.HTTP_POST = lambda *_args: (
        posts.append(1)
        or (
            202,
            {"deliveryId": "delivery-pending"},
        )
    )
    module.CONFIRM_SLEEP = lambda _seconds: None
    first = module.wake(
        "ref-pending",
        "telegram",
        "summary",
        ops_dir=tmp_path,
        confirm=lambda *_: False,
        confirm_timeout=0.01,
    )
    second = module.wake(
        "ref-pending",
        "telegram",
        "summary",
        ops_dir=tmp_path,
        confirm=lambda *_: True,
        confirm_timeout=0.01,
    )
    assert first["status"] == "NO_ENTREGADO"
    assert second["status"] == "ENTREGADO"
    assert posts == [1]


def test_same_ref_posts_once_even_when_wake_is_called_twice(tmp_path):
    module = _load()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    posts = []
    module.HTTP_POST = lambda *_args: (
        posts.append(1) or (202, {"deliveryId": "delivery-once"})
    )
    module.CONFIRM_SLEEP = lambda _seconds: None
    assert (
        module.wake(
            "ref-once",
            "detectors",
            "summary",
            ops_dir=tmp_path,
            confirm=lambda *_: True,
        )["status"]
        == "ENTREGADO"
    )
    assert (
        module.wake(
            "ref-once",
            "detectors",
            "summary",
            ops_dir=tmp_path,
            confirm=lambda *_: True,
        )["status"]
        == "ENTREGADO"
    )
    assert posts == [1]


def _projection_schema(connection):
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_messages "
        "(message_id TEXT, thread_id TEXT, created_at TEXT, updated_at TEXT, "
        "streaming INTEGER, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads "
        "(thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES "
        "('thread-1', '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z', NULL)"
    )


def _iso(ts):
    return (
        datetime.fromtimestamp(ts, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _insert_message(connection, delivery_id, thread_id, ts):
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
        (
            f"m-{delivery_id}",
            thread_id,
            _iso(ts),
            _iso(ts),
            0,
            json.dumps({"createdBy": "agent", "creationSource": "mcp"}),
        ),
    )


def test_141d_a_confirmed_within_window_skips_post_and_row(tmp_path):
    """d-07/d-17: ref confirmada dentro de PERIOD_S => ENTREGADO, 0 POST, 0 filas nuevas.

    Sin ``confirm=`` inyectado: la confirmación se mide contra el sqlite real,
    como hace la sonda ``sonda_dedupe_141d.py``.
    """
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    _projection_schema(connection)
    connection.commit()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    posts = []
    clock = {"t": 1_000_000.0}
    module.NOW = lambda: clock["t"]
    module.CONFIRM_SLEEP = lambda _seconds: None

    def post(_url, _body, _headers, _timeout):
        posts.append(1)
        delivery_id = f"delivery-{len(posts)}"
        _insert_message(connection, delivery_id, "thread-1", clock["t"])
        connection.commit()
        return 202, {"deliveryId": delivery_id}

    module.HTTP_POST = post

    first = module.wake(
        "ref-window",
        "detectors",
        "motivo",
        ops_dir=tmp_path,
        db=db,
        confirm_timeout=1.5,
    )
    assert first["status"] == "ENTREGADO"
    assert posts == [1]
    rows_after_first = (
        (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()
    )
    assert len(rows_after_first) == 1

    clock["t"] += 5  # dentro de la ventana PERIOD_S
    second = module.wake(
        "ref-window",
        "detectors",
        "motivo",
        ops_dir=tmp_path,
        db=db,
        confirm_timeout=1.5,
    )
    assert second["status"] == "ENTREGADO"
    assert posts == [1]
    rows_after_second = (
        (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()
    )
    assert len(rows_after_second) == 1
    connection.close()


def test_141d_a_pending_within_window_rechecks_same_delivery_id(tmp_path):
    """d-04/d-17: 202+deliveryId sin confirmar dentro de la ventana => se recomprueba
    ESE deliveryId filtrando desde su ``posted_at`` original, sin POST ni fila nuevos.
    """
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    _projection_schema(connection)
    connection.commit()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    posts = []
    clock = {"t": 2_000_000.0}
    module.NOW = lambda: clock["t"]
    module.CONFIRM_SLEEP = lambda _seconds: None
    module.HTTP_POST = lambda *_args: (
        posts.append(1) or (202, {"deliveryId": "delivery-lag"})
    )

    first = module.wake(
        "ref-lag", "telegram", "motivo", ops_dir=tmp_path, db=db, confirm_timeout=0.0
    )
    assert first["status"] == "NO_ENTREGADO"
    assert posts == [1]

    posted_at = json.loads(
        (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()[0]
    )["posted_at"]
    _insert_message(connection, "delivery-lag", "thread-1", posted_at)
    connection.commit()
    connection.close()

    clock["t"] += 5  # dentro de la ventana PERIOD_S
    second = module.wake(
        "ref-lag", "telegram", "motivo", ops_dir=tmp_path, db=db, confirm_timeout=1.5
    )
    assert second["status"] == "ENTREGADO"
    assert posts == [1]
    rows = (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1


def test_141d_a_confirmed_past_window_opens_new_episode(tmp_path):
    """d-04/d-07: confirmada y pasada PERIOD_S => episodio nuevo (1 fila y 1 POST nuevos)."""
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    _projection_schema(connection)
    connection.commit()
    (tmp_path / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "credential-placeholder",
                "thread_id": "thread-1",
            }
        ),
        encoding="utf-8",
    )
    posts = []
    clock = {"t": 3_000_000.0}
    module.NOW = lambda: clock["t"]
    module.CONFIRM_SLEEP = lambda _seconds: None

    def post(_url, _body, _headers, _timeout):
        posts.append(1)
        delivery_id = f"delivery-{len(posts)}"
        _insert_message(connection, delivery_id, "thread-1", clock["t"])
        connection.commit()
        return 202, {"deliveryId": delivery_id}

    module.HTTP_POST = post

    first = module.wake(
        "ref-episode",
        "detectors",
        "motivo",
        ops_dir=tmp_path,
        db=db,
        confirm_timeout=1.5,
    )
    assert first["status"] == "ENTREGADO"
    assert posts == [1]

    clock["t"] += module.PERIOD_S + 5  # ventana vencida

    second = module.wake(
        "ref-episode",
        "detectors",
        "motivo",
        ops_dir=tmp_path,
        db=db,
        confirm_timeout=1.5,
    )
    assert second["status"] == "ENTREGADO"
    assert len(posts) == 2
    rows = (tmp_path / module.INBOX_NAME).read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2
    connection.close()


def test_verify_rotation_has_three_negative_guards(tmp_path):
    module = _load()
    db = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE scheduled_tasks (task_id TEXT, thread_id TEXT, enabled INTEGER)"
    )
    connection.execute(
        "INSERT INTO scheduled_tasks VALUES ('outgoing', 'thread-old', 1)"
    )
    connection.execute(
        "INSERT INTO scheduled_tasks VALUES ('incoming', 'thread-new', 1)"
    )
    connection.commit()
    connection.close()
    assert not module.verify_rotation(
        "missing", "outgoing", "thread-new", db=db, ops_dir=tmp_path
    )
    assert not module.verify_rotation(
        "incoming", "outgoing", "thread-new", db=db, ops_dir=tmp_path
    )
    assert not module.verify_rotation(
        "incoming", "missing", "wrong-thread", db=db, ops_dir=tmp_path
    )
