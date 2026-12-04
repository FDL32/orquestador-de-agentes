"""Pruebas de scripts/flight/coordinadora_state.py (WOT-2026-259b).

Before: no se usa el almacen real; cada prueba crea un sqlite propio en tmp_path.
During: ejecuta el digest contra ese fixture y comprueba salida, rc e inmutabilidad.
After: no queda estado fuera de tmp_path.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from scripts.flight import coordinadora_state as state


def make_store(
    path: Path,
    threads=(),
    runs=(),
    requests=(),
    subagents=(),
    messages=(),
    drop=None,
):
    """Crea un statev2 minimo con las columnas que consume el digest."""
    connection = sqlite3.connect(path)
    schema = {
        "threads": "thread_id TEXT, project_id TEXT, title TEXT, archived_at TEXT, "
        "deleted_at TEXT, payload_json TEXT",
        "messages": "message_id TEXT, thread_id TEXT, payload_json TEXT",
        "runs": "run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT, "
        "payload_json TEXT",
        "runtime_requests": "runtime_request_id TEXT, thread_id TEXT, kind TEXT, "
        "status TEXT, resolved_at TEXT",
        "subagents": "subagent_id TEXT, thread_id TEXT, child_thread_id TEXT, "
        "origin TEXT, status TEXT, completion_delivery_state TEXT",
    }
    for name, columns in schema.items():
        if name != drop:
            connection.execute(
                f"CREATE TABLE orchestration_v2_projection_{name} ({columns})"
            )
    for thread in threads:
        payload = {
            "settledAt": thread.get("settled"),
            "settledOverride": thread.get("override"),
        }
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            (
                thread["id"],
                thread.get("project", "p1"),
                thread.get("title", thread["id"]),
                thread.get("archived"),
                thread.get("deleted"),
                json.dumps(payload),
            ),
        )
    for index, (thread_id, ordinal, status) in enumerate(runs):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?)",
            (f"run-{index}", thread_id, ordinal, status, '{"text": "MENSAJE-PRIVADO"}'),
        )
    for index, (thread_id, kind, status, resolved) in enumerate(requests):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?,?)",
            (f"req-{index}", thread_id, kind, status, resolved),
        )
    for index, (parent, child, origin, status, delivery) in enumerate(subagents):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?)",
            (f"sub-{index}", parent, child, origin, status, delivery),
        )
    for index, (thread_id, text) in enumerate(messages):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?)",
            (f"message-{index}", thread_id, json.dumps({"text": text})),
        )
    connection.commit()
    connection.close()
    return path


def run_cli(capsys, store: Path, *extra: str):
    """Ejecuta main() y devuelve (rc, stdout, stderr)."""
    rc = state.main(["--store", str(store), *extra])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def two_tickets(tmp_path: Path) -> Path:
    return make_store(
        tmp_path / "s.sqlite",
        threads=[
            {"id": "t-a", "title": "IM-1 WOT-2026-111a algo"},
            {"id": "t-b", "title": "IM-2 WOT-2026-222b otra"},
            {"id": "t-old", "title": "WOT-2026-333c vieja", "settled": "2026-01-01"},
        ],
        runs=[("t-a", 1, "completed"), ("t-a", 2, "running"), ("t-b", 1, "completed")],
    )


def test_d01_opens_store_once_and_read_only(tmp_path, capsys, monkeypatch):
    store = two_tickets(tmp_path)
    calls = []
    real = state.open_store_ro

    def spy(path, **kwargs):
        connection = real(path, **kwargs)
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE x (y)")
        calls.append(path)
        return connection

    monkeypatch.setattr(state, "open_store_ro", spy)
    rc, _, _ = run_cli(capsys, store)
    assert rc == 0
    assert len(calls) == 1


def test_d02_digest_lists_active_threads_with_ticket(tmp_path, capsys):
    rc, out, _ = run_cli(capsys, two_tickets(tmp_path))
    assert rc == 0
    assert "WOT-2026-111a" in out and "t-a" in out
    assert "WOT-2026-222b" in out and "t-b" in out
    assert "WOT-2026-333c" not in out
    assert "running" in out


def test_d03_d04_actionable_vs_informative_grouped(tmp_path, capsys):
    store = make_store(
        tmp_path / "s.sqlite",
        threads=[{"id": "t-bad"}, {"id": "t-ok1"}, {"id": "t-ok2"}],
        runs=[
            ("t-bad", 1, "failed"),
            ("t-ok1", 1, "completed"),
            ("t-ok2", 1, "completed"),
        ],
        messages=[("t-ok1", "MENSAJE-PRIVADO")],
    )
    rc, out, _ = run_cli(capsys, store)
    assert rc == 0
    actionable = [line for line in out.splitlines() if line.startswith("ACCION ")]
    informative = [line for line in out.splitlines() if line.startswith("INFO ")]
    assert len(actionable) == 1 and "ronda-fallida" in actionable[0]
    assert informative == ["INFO ronda=completed hilos=2"]
    assert "MENSAJE-PRIVADO" not in out
    assert "t-ok1" not in "\n".join(informative)


def test_recovered_thread_is_not_actionable(tmp_path, capsys):
    store = make_store(
        tmp_path / "s.sqlite",
        threads=[{"id": "t-a"}],
        runs=[("t-a", 1, "failed"), ("t-a", 2, "completed")],
    )
    _, out, _ = run_cli(capsys, store)
    assert "ronda-fallida" not in out


def test_d05_pending_requests_and_unread_results(tmp_path, capsys):
    store = make_store(
        tmp_path / "s.sqlite",
        threads=[{"id": "t-parent"}, {"id": "t-ask", "settled": "2026-01-01"}],
        requests=[
            ("t-ask", "user_input", "pending", None),
            ("t-parent", "command", "resolved", "2026-01-01"),
        ],
        subagents=[
            ("t-parent", "c-unread", "app_owned", "completed", None),
            ("t-parent", "c-claimed", "app_owned", "failed", "claimed"),
            ("t-parent", "c-cancelled", "app_owned", "cancelled", None),
            ("t-parent", "c-read", "app_owned", "completed", "delivered"),
            ("t-parent", "c-native", "provider_native", "completed", None),
            ("t-parent", "c-live", "app_owned", "running", None),
        ],
    )
    rc, out, _ = run_cli(capsys, store)
    assert rc == 0
    assert "peticion-pendiente" in out and "t-ask" in out
    assert "c-unread" in out and "c-claimed" in out and "c-cancelled" in out
    for absent in ("c-read", "c-native", "c-live"):
        assert absent not in out


def big_store(tmp_path: Path) -> Path:
    return make_store(
        tmp_path / "big.sqlite",
        threads=[{"id": f"t-{i:03d}", "title": "x" * 400} for i in range(300)],
        runs=[(f"t-{i:03d}", 1, "failed" if i % 2 else "running") for i in range(300)],
    )


@pytest.mark.parametrize("limits", [(), ("--max-lines", "10"), ("--max-bytes", "900")])
def test_d06_default_limits_are_effective_and_declared(tmp_path, capsys, limits):
    rc, out, _ = run_cli(capsys, big_store(tmp_path), *limits)
    assert rc == 0
    max_lines = int(limits[1]) if "--max-lines" in limits else state.MAX_LINES
    max_bytes = int(limits[1]) if "--max-bytes" in limits else state.MAX_BYTES
    assert len(out.splitlines()) <= max_lines
    assert len(out.encode("utf-8")) <= max_bytes
    assert "OMITIDAS" in out and "--full" in out


def test_d07_full_only_when_requested(tmp_path, capsys):
    store = big_store(tmp_path)
    _, short, _ = run_cli(capsys, store)
    _, full, _ = run_cli(capsys, store, "--full")
    assert len(full) > len(short)
    assert "OMITIDAS" not in full
    assert sum(line.startswith("ACCION ") for line in full.splitlines()) == 150


def test_d08_does_not_use_t3_tools():
    source = Path(state.__file__).read_text(encoding="utf-8")
    assert "t3_thread_read" not in source
    assert "t3_thread_list" not in source
    assert "mcp__" not in source


def test_d09_store_is_byte_identical(tmp_path, capsys):
    store = two_tickets(tmp_path)
    before = hashlib.sha256(store.read_bytes()).hexdigest()
    run_cli(capsys, store, "--full")
    assert hashlib.sha256(store.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("case", ["missing", "corrupt", "no-table"])
def test_d10_route_and_schema_errors_are_not_ok(tmp_path, capsys, case):
    store = tmp_path / "s.sqlite"
    if case == "corrupt":
        store.write_bytes(b"esto no es sqlite" * 100)
    elif case == "no-table":
        make_store(store, drop="runs")
    rc, out, err = run_cli(capsys, store)
    assert rc == state.RC_NOT_MEASURED
    assert out == ""
    assert "NO MEDIDO" in err


def test_env_store_value_is_never_printed(tmp_path, capsys, monkeypatch):
    secret = tmp_path / "VALOR-DE-ENTORNO.sqlite"
    monkeypatch.setenv(state.STORE_ENV, str(secret))
    rc = state.main([])
    captured = capsys.readouterr()
    assert rc == state.RC_NOT_MEASURED
    assert "VALOR-DE-ENTORNO" not in captured.out + captured.err
    assert state.STORE_ENV in captured.err


def test_infra_error_detail_is_never_printed(tmp_path, capsys, monkeypatch):
    secret = tmp_path / "RUTA-PRIVADA.sqlite"

    def fail_open(_path):
        raise state.InfraError("store-corrupt", str(secret))

    monkeypatch.setattr(state, "open_store_ro", fail_open)
    rc = state.main(["--store", str(secret)])
    captured = capsys.readouterr()
    assert rc == state.RC_NOT_MEASURED
    assert "store-corrupt" in captured.err
    assert "RUTA-PRIVADA" not in captured.out + captured.err


def test_project_filter(tmp_path, capsys):
    store = make_store(
        tmp_path / "s.sqlite",
        threads=[{"id": "t-a", "project": "p1"}, {"id": "t-b", "project": "p2"}],
        runs=[("t-a", 1, "failed"), ("t-b", 1, "failed")],
    )
    _, out, _ = run_cli(capsys, store, "--project-id", "p2")
    assert "t-b" in out and "t-a" not in out
