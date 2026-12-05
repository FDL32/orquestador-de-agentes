"""Pruebas contractuales del verificador de instalacion read-only."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).parents[2]
MODULE_PATH = ROOT / "scripts" / "flight" / "verify_watchdog_install.py"
SPEC = importlib.util.spec_from_file_location("verify_watchdog_install", MODULE_PATH)
assert SPEC and SPEC.loader
verify = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = verify
SPEC.loader.exec_module(verify)


def _xml(tmp_path: Path, mode: str = "Vigilance", extra: str = "") -> Path:
    flag = {
        "Heartbeat": "--heartbeat-check",
        "Vigilance": "--vigilance-check",
        "Listen": "--listen-task",
    }[mode]
    script = "telegram_inbox.py" if mode == "Listen" else "flight_stall_check.py"
    path = tmp_path / f"{mode}.xml"
    path.write_text(
        f"""<Task><Actions><Exec><Command>C:\\motor\\.venv\\Scripts\\python.exe</Command>
        <Arguments>scripts/flight/{script} {flag} --ops-dir C:\\ops{extra}</Arguments>
        <WorkingDirectory>C:\\motor</WorkingDirectory></Exec></Actions></Task>""",
        encoding="utf-8",
    )
    return path


def _install(tmp_path: Path, mode: str = "Vigilance", **overrides: object) -> Path:
    task_xml = overrides.pop("task_xml", None)
    data = {
        "mode": mode,
        "register": True,
        "integrated_head": "abc",
        "head": "abc",
        "task_xml": str(task_xml or _xml(tmp_path, mode)),
    }
    data.update(overrides)
    path = tmp_path / "install.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _db(
    tmp_path: Path,
    incoming: bool = True,
    outgoing: bool = False,
    thread: str = "thread-1",
) -> Path:
    path = tmp_path / f"fixture-{len(list(tmp_path.glob('fixture-*.sqlite')))}.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE scheduled_tasks(task_id TEXT, thread_id TEXT, enabled INTEGER)"
    )
    if incoming:
        connection.execute("INSERT INTO scheduled_tasks VALUES ('in', ?, 1)", (thread,))
    if outgoing:
        connection.execute("INSERT INTO scheduled_tasks VALUES ('out', 'other', 1)")
    connection.commit()
    connection.close()
    return path


def _rotation(tmp_path: Path, db: Path | None = None, **overrides: object) -> Path:
    data = {
        "db": str(db or _db(tmp_path)),
        "incoming_task": "in",
        "outgoing_task": "out",
        "incoming_thread": "thread-1",
    }
    data.update(overrides)
    path = tmp_path / "rotation.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _run(
    tmp_path: Path, install: Path | None = None, rotation: Path | None = None
) -> tuple[int, dict]:
    out = tmp_path / "receipt.json"
    args = ["--out", str(out)]
    if install:
        args += ["--install-spec", str(install)]
    if rotation:
        args += ["--rotation-spec", str(rotation)]
    rc = verify.main(args)
    return rc, json.loads(out.read_text(encoding="utf-8"))


def test_positive_fixtures_are_hermetic_and_emit_receipt(tmp_path: Path) -> None:
    reserved = (
        MODULE_PATH,
        ROOT / "scripts" / "flight" / "flight_stall_check.py",
        ROOT / "scripts" / "flight" / "telegram_inbox.py",
        ROOT / "scripts" / "flight" / "register_stall_task.ps1",
    )
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in reserved}
    with (
        patch.object(subprocess, "run", side_effect=AssertionError),
        patch.object(os, "system", side_effect=AssertionError),
        patch.object(socket.socket, "connect", side_effect=AssertionError),
    ):
        rc, receipt = _run(tmp_path, _install(tmp_path), _rotation(tmp_path))
    assert rc == 0
    assert receipt["permiso"] is True
    assert receipt["actor"] == "verificador_read_only"
    assert receipt["resultado_instalacion"]["verificado"] is True
    assert receipt["resultado_rotacion"]["verificado"] is True
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in reserved}
    assert after == before


@pytest.mark.parametrize("mode", ["Vigilance", "Listen"])
def test_vigilance_and_listen_flags_pass(tmp_path: Path, mode: str) -> None:
    rc, _ = _run(tmp_path, _install(tmp_path, mode), _rotation(tmp_path))
    assert rc == 0


def test_heartbeat_without_register_is_valid(tmp_path: Path) -> None:
    rc, _ = _run(
        tmp_path,
        _install(
            tmp_path,
            "Heartbeat",
            register=False,
            integrated_head="",
            head="",
        ),
        _rotation(tmp_path),
    )
    assert rc == 0


def test_heartbeat_register_is_rejected_and_extra_flag_is_rejected(
    tmp_path: Path,
) -> None:
    rc, receipt = _run(tmp_path, _install(tmp_path, "Heartbeat"), _rotation(tmp_path))
    assert rc == 2 and receipt["permiso"] is False
    xml = _xml(tmp_path, extra=" --bad-flag")
    rc, _ = _run(tmp_path, _install(tmp_path, task_xml=str(xml)), _rotation(tmp_path))
    assert rc == 2
    xml = _xml(tmp_path, extra=" --listen-task")
    rc, _ = _run(tmp_path, _install(tmp_path, task_xml=str(xml)), _rotation(tmp_path))
    assert rc == 2
    xml = _xml(tmp_path, extra=" --ops-dir_x")
    rc, _ = _run(tmp_path, _install(tmp_path, task_xml=str(xml)), _rotation(tmp_path))
    assert rc == 2


def test_integrated_head_rules(tmp_path: Path) -> None:
    rc, _ = _run(tmp_path, _install(tmp_path, head="different"), _rotation(tmp_path))
    assert rc == 2
    rc, _ = _run(tmp_path, _install(tmp_path, integrated_head=""), _rotation(tmp_path))
    assert rc == 2
    rc, _ = _run(tmp_path, _install(tmp_path, head=""), _rotation(tmp_path))
    assert rc == 2


@pytest.mark.parametrize(
    "kwargs", [{"incoming": False}, {"outgoing": True}, {"thread": "wrong"}]
)
def test_rotation_negative_fixtures(tmp_path: Path, kwargs: dict[str, object]) -> None:
    rc, receipt = _run(
        tmp_path, _install(tmp_path), _rotation(tmp_path, _db(tmp_path, **kwargs))
    )
    assert rc == 2
    assert receipt["resultado_rotacion"]["verificado"] is False


@pytest.mark.parametrize("bad", ["missing.sqlite", "corrupt.sqlite"])
def test_unverifiable_store_is_exit_three(tmp_path: Path, bad: str) -> None:
    path = tmp_path / bad
    if "corrupt" in bad:
        path.write_text("not sqlite", encoding="utf-8")
    rotation = _rotation(tmp_path, path)
    rc, receipt = _run(tmp_path, _install(tmp_path), rotation)
    assert rc == 3
    assert receipt["permiso"] is False
    assert receipt["resultado_rotacion"]["estado"] == "NO_VERIFICABLE"


def test_rotation_json_must_match_real_state(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    marker.write_text(
        json.dumps(
            {
                "incoming_task": "wrong",
                "outgoing_task": "out",
                "thread_id": "thread-1",
                "verified": True,
            }
        ),
        encoding="utf-8",
    )
    rotation = _rotation(tmp_path, rotation_json=str(marker))
    rc, _ = _run(tmp_path, _install(tmp_path), rotation)
    assert rc == 2


def test_rotation_json_positive_and_invalid_inputs(tmp_path: Path) -> None:
    marker = tmp_path / "marker-positive.json"
    marker.write_text(
        json.dumps(
            {
                "incoming_task": "in",
                "outgoing_task": "out",
                "thread_id": "thread-1",
                "verified": True,
            }
        ),
        encoding="utf-8",
    )
    rc, _ = _run(
        tmp_path,
        _install(tmp_path),
        _rotation(tmp_path, rotation_json=str(marker)),
    )
    assert rc == 0
    rc, _ = _run(tmp_path, _install(tmp_path), _rotation(tmp_path, rotation_json=123))
    assert rc == 2


def test_rotation_json_corrupt_is_unverifiable(tmp_path: Path) -> None:
    marker = tmp_path / "marker-corrupt.json"
    marker.write_text("not json", encoding="utf-8")
    rc, receipt = _run(
        tmp_path,
        _install(tmp_path),
        _rotation(tmp_path, rotation_json=str(marker)),
    )
    assert rc == 3
    assert receipt["resultado_rotacion"]["estado"] == "NO_VERIFICABLE"


def test_receipt_has_schema_and_no_secret_values(tmp_path: Path) -> None:
    rc, receipt = _run(tmp_path, _install(tmp_path), _rotation(tmp_path))
    assert rc == 0
    assert {
        "permiso",
        "actor",
        "timestamp",
        "mode",
        "integrated_head",
        "resultado_instalacion",
        "resultado_rotacion",
        "motivos",
    } <= receipt.keys()
    assert "https://" not in json.dumps(receipt)
    assert "secret" not in json.dumps(receipt).lower()


def test_documentation_has_separated_sections() -> None:
    doc = (ROOT / "docs" / "protocol" / "verify_watchdog_install.md").read_text(
        encoding="utf-8"
    )
    assert "## Procedimiento gated (accion humana)" in doc
    assert "## Verificacion read-only" in doc
    assert "no automatiza" in doc
    assert doc.index("## Procedimiento gated") < doc.index("## Verificacion read-only")
