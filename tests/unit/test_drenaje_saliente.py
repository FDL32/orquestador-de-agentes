"""Tests for the read-only outgoing coordinator drainage probe."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "drenaje_saliente.py"


def _write_registry(path: Path) -> None:
    """Write a registry whose IM/TR thread IDs are the only valid emitters.

    Before: the drainage probe needs a coordinator and two worker identities.
    During: serialize the minimal registry in the same shape as the flight
        registry, including a misleading title-like value nowhere in identity.
    After: the probe can resolve traffic only through the canonical thread IDs.
    """
    path.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "code": "CO-A",
                        "role": "orquestadora",
                        "threadId": "thread-co-a",
                        "status": "ACTIVA",
                    },
                    {
                        "code": "IM-1",
                        "role": "implantacion",
                        "threadId": "thread-im-1",
                        "status": "ACTIVA",
                    },
                    {
                        "code": "TR-1",
                        "role": "triaje",
                        "threadId": "thread-tr-1",
                        "status": "ACTIVA",
                    },
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _make_store(path: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    """Create a hermetic message projection fixture.

    Before: ``rows`` contains message id, destination thread, role, timestamp,
        and sender thread ID for a copy of the T3 store.
    During: create only the projection table queried by the drainage script.
    After: close the database so tests can compare its bytes for no writes.
    """
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_messages ("
        "message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, "
        "created_at TEXT, payload_json TEXT)"
    )
    connection.executemany(
        "INSERT INTO orchestration_v2_projection_messages "
        "(message_id, thread_id, role, created_at, payload_json) VALUES (?, ?, ?, ?, ?)",
        [
            (
                message_id,
                thread_id,
                role,
                created_at,
                json.dumps({"senderThreadId": sender}),
            )
            for message_id, thread_id, role, created_at, sender in rows
        ],
    )
    connection.commit()
    connection.close()


def _run(
    tmp_path: Path,
    *,
    ledger: Path,
    store: Path,
    registry: Path,
    now: str,
) -> subprocess.CompletedProcess[str]:
    """Run the drainage CLI against explicit fixture copies only."""
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--saliente",
            "CO-A",
            "--ledger",
            str(ledger),
            "--store",
            str(store),
            "--registry",
            str(registry),
            "--now",
            now,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def _ts(now: datetime, minutes_ago: int) -> str:
    """Return an aware UTC timestamp at a controlled age."""
    return (now - timedelta(minutes=minutes_ago)).isoformat()


def test_drenaje_exactly_thirty_minutes_is_drained_and_read_only(tmp_path):
    """D-03 positive: clean ledger plus an exact 30-minute boundary passes."""
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "comms_ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "by": "CO-A",
                "mensaje_id": "r4-1",
                "resultado": "error",
                "a": "thread-im-1",
            }
        )
        + "\n"
        + json.dumps(
            {
                "by": "CO-A",
                "mensaje_id": "r4-1",
                "resultado": "enviado",
                "a": "thread-im-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    store = tmp_path / "statev2.sqlite"
    _make_store(
        store,
        [
            ("message-1", "thread-co-a", "user", _ts(now, 30), "thread-im-1"),
        ],
    )
    ledger_before = ledger.read_bytes()
    store_before = store.read_bytes()

    result = _run(
        tmp_path,
        ledger=ledger,
        store=store,
        registry=registry,
        now=now.isoformat(),
    )

    assert result.returncode == 0, result.stderr
    assert "DRENADA" in result.stdout
    assert ledger.read_bytes() == ledger_before
    assert store.read_bytes() == store_before


def test_drenaje_rejects_29_minutes_even_without_pending_send(tmp_path):
    """D-03/H5: traffic at 29 minutes is explicitly not drained."""
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "comms_ledger.jsonl"
    ledger.write_text("", encoding="utf-8")
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    store = tmp_path / "statev2.sqlite"
    _make_store(
        store,
        [
            ("message-1", "thread-co-a", "user", _ts(now, 29), "thread-im-1"),
        ],
    )

    result = _run(
        tmp_path,
        ledger=ledger,
        store=store,
        registry=registry,
        now=now.isoformat(),
    )

    assert result.returncode == 1
    assert "menos de 30" in result.stdout


def test_drenaje_pending_reenvio_blocks_even_with_old_traffic(tmp_path):
    """D-03/H5: a latest non-enviado result remains a pending re-send."""
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "comms_ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "by": "CO-A",
                "mensaje_id": "r4-pending",
                "resultado": "error",
                "a": "thread-im-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    store = tmp_path / "statev2.sqlite"
    _make_store(
        store,
        [
            ("message-1", "thread-co-a", "user", _ts(now, 60), "thread-im-1"),
        ],
    )

    result = _run(
        tmp_path,
        ledger=ledger,
        store=store,
        registry=registry,
        now=now.isoformat(),
    )

    assert result.returncode == 1
    assert "pendiente" in result.stdout.casefold()


@pytest.mark.parametrize("missing", ["ledger", "store"])
def test_drenaje_missing_source_is_fail_closed(tmp_path, missing):
    """D-03/H6: an absent source can never produce DRENADA."""
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    ledger = tmp_path / "comms_ledger.jsonl"
    store = tmp_path / "statev2.sqlite"
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    if missing != "ledger":
        ledger.write_text("", encoding="utf-8")
    if missing != "store":
        _make_store(store, [])

    result = _run(
        tmp_path,
        ledger=ledger,
        store=store,
        registry=registry,
        now=now.isoformat(),
    )

    assert result.returncode == 2
    assert (
        "ilegible" in result.stdout.casefold() or "ausente" in result.stdout.casefold()
    )
