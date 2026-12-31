"""Pruebas del medidor de sesiones pendientes despues de un relevo."""

import importlib.util
import json
import shlex
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "check_asiento_relevo.py"
_SPEC = importlib.util.spec_from_file_location("check_asiento_relevo_test", SCRIPT)
_CHECK_ASIENTO_RELEVO_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _CHECK_ASIENTO_RELEVO_MODULE
_SPEC.loader.exec_module(_CHECK_ASIENTO_RELEVO_MODULE)


def _iso(epoch):
    """Devuelve un timestamp UTC para una epoca de fixture."""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _git(path):
    """Ejecuta git con identidad efimera y sin escribir configuracion global."""
    command = [
        "git",
        "-C",
        str(path),
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
    ]
    return command


def _repo(path):
    """Crea un repositorio git minimo para los casos que lo requieren."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run([*_git(path), "add", "."], check=True)
    subprocess.run([*_git(path), "commit", "-qm", "base"], check=True)
    return path


def _worktree(world, name, *, own=False, dirty=False):
    """Crea un arbol git de juguete con el estado que pide el clasificador.

    Before: ``world`` contiene un repositorio motor aislado.
    During: crea un worktree separado y, si se solicita, un commit propio o un
        fichero sin guardar.
    After: devuelve la ruta absoluta del worktree.
    """
    path = world["tmp"] / name
    subprocess.run(
        [*_git(world["motor"]), "worktree", "add", "--detach", "-q", str(path)],
        check=True,
        capture_output=True,
    )
    if own:
        (path / "own.txt").write_text(name, encoding="utf-8")
        subprocess.run([*_git(path), "add", "."], check=True, capture_output=True)
        subprocess.run(
            [*_git(path), "commit", "-qm", name], check=True, capture_output=True
        )
    if dirty:
        (path / "dirty.txt").write_text(name, encoding="utf-8")
    return path


def _schema(connection):
    """Crea las tablas de proyeccion usadas por los medidores canonicos."""
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT, title TEXT, payload_json TEXT, archived_at TEXT,
            deleted_at TEXT, provider_instance_id TEXT
        );
        CREATE TABLE orchestration_v2_projection_runs (
            thread_id TEXT, status, ordinal INTEGER, completed_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            thread_id TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_subagents (
            thread_id TEXT, child_thread_id TEXT, origin TEXT, status TEXT,
            completion_delivery_state TEXT
        );
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            thread_id TEXT, resolved_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_messages (
            thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT
        );
        CREATE TABLE scheduled_tasks (thread_id TEXT, enabled INTEGER);
        """
    )


def _thread_row(connection, thread_id, payload=None):
    """Inserta una proyeccion raiz con una senal de proveedor vacia."""
    payload = payload or {}
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?)",
        (thread_id, thread_id, json.dumps(payload), "provider"),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?)",
        (thread_id, "completed", 1, _iso(time.time() - 7200)),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
        (thread_id, json.dumps({"pendingBackgroundTasks": []})),
    )


def monta_vuelo(tmp_path, *, co9_asentada=False):
    """Monta un vuelo aislado con CO-9 como candidata atrasada."""
    now = time.time()
    flight = tmp_path / ".agent" / "runtime" / "flight" / "v"
    flight.mkdir(parents=True)
    active_roles = {
        "orquestador": {
            "estado": "ACTIVO",
            "session_code": "CO-12",
            "threadId": "h12",
        },
        "supervisor": {"session_code": "CO-11", "threadId": "h11"},
        "ancestro_directo": {"session_code": "CO-10", "threadId": "h10"},
    }
    roster = {
        "active_roles": active_roles,
        "cadena_contexto": [
            {"session_code": "CO-10", "threadId": "h10"},
            {"session_code": "CO-9", "threadId": "h9"},
        ],
    }
    (flight / "flight_roster.json").write_text(
        json.dumps(roster) + "\n", encoding="utf-8"
    )
    sessions = [
        {
            "code": "CO-12",
            "role": "orquestadora",
            "threadId": "h12",
            "status": "ACTIVA",
            "activo_ts": _iso(now - 7200),
            "post_relevo_plazo": _iso(now - 7200),
        },
        {"code": "CO-11", "role": "supervisora", "threadId": "h11", "status": "ACTIVA"},
        {
            "code": "CO-10",
            "role": "orquestadora",
            "threadId": "h10",
            "status": "ACTIVA",
        },
        {
            "code": "CO-9",
            "role": "orquestadora",
            "threadId": "h9",
            "status": "RELEVADA",
        },
    ]
    (flight / "session_registry.json").write_text(
        json.dumps({"sessions": sessions}) + "\n", encoding="utf-8"
    )
    (flight / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    db = tmp_path / "flight_state.sqlite"
    connection = sqlite3.connect(db)
    _schema(connection)
    for thread in ("h12", "h11", "h10", "h9"):
        _thread_row(connection, thread)
    if co9_asentada:
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET archived_at = ? WHERE thread_id = ?",
            (_iso(now - 1), "h9"),
        )
    connection.commit()
    connection.close()
    receipts = tmp_path / ".agent" / "runtime" / "integration_receipts"
    receipts.mkdir(parents=True)
    motor = _repo(tmp_path / "motor")
    return {
        "tmp": tmp_path,
        "flight": flight,
        "db": db,
        "receipts": receipts,
        "motor": motor,
        "now": now,
        "sessions": sessions,
        "roster": active_roles,
    }


def _revisa(world, **changes):
    """Invoca el medidor con el reloj congelado del mundo."""
    options = {
        "store": world["db"],
        "receipts_dir": world["receipts"],
        "motor_root": world["motor"],
        "now": world["now"],
    }
    options.update(changes)
    return _CHECK_ASIENTO_RELEVO_MODULE.revisa(world["flight"], **options)


def _add_session(world, row):
    """Anade una fila al registro y sus proyecciones T3."""
    path = world["flight"] / "session_registry.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["sessions"].append(row)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    connection = sqlite3.connect(world["db"])
    _thread_row(connection, row["threadId"])
    connection.commit()
    connection.close()


def _session_with_tree(world, row, *, own=False, dirty=False):
    """Anade una sesion cuyo payload apunta a un worktree real del juguete.

    Before: ``row`` identifica una IM o TR y tiene ``threadId``.
    During: registra la fila, crea el arbol y actualiza solo su payload.
    After: devuelve la ruta del arbol de trabajo.
    """
    _add_session(world, row)
    tree = _worktree(world, row["threadId"], own=own, dirty=dirty)
    connection = sqlite3.connect(world["db"])
    connection.execute(
        "UPDATE orchestration_v2_projection_threads SET payload_json = ? "
        "WHERE thread_id = ?",
        (json.dumps({"worktreePath": str(tree)}), row["threadId"]),
    )
    connection.commit()
    connection.close()
    return tree


def _patch_judge(monkeypatch, state="ASENTAR"):
    """Dobla el clasificador final para aislar las condiciones del contrato."""
    result = type("Juicio", (), {"estado": state, "motivo": "fixture"})()
    asiento = _CHECK_ASIENTO_RELEVO_MODULE._hermano("asiento_sesiones.py")
    monkeypatch.setattr(asiento, "_classify_one", lambda *args: result)
    return asiento


@pytest.mark.parametrize("book", ["vuelo", "libro_en_ops"])
def test_227e_a01_co_atrasada_se_nombra(tmp_path, book):
    """Una CO de la cadena se acusa cuando ambas fuentes drenan."""
    world = monta_vuelo(tmp_path)
    if book == "libro_en_ops":
        ops = tmp_path / "ops"
        ops.mkdir()
        (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
        result = _revisa(world, ops_dir=ops)
    else:
        result = _revisa(world)
    assert result.rc == 1
    assert [(item.codigo, item.hilo) for item in result.atrasadas] == [("CO-9", "h9")]


def test_227e_a02_la_entrante_no_se_nombra(tmp_path):
    """Una CO fuera de la cadena no entra en el conjunto de candidatas."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    _add_session(
        world,
        {
            "code": "CO-13",
            "role": "orquestadora",
            "threadId": "h13",
            "status": "RELEVADA",
        },
    )
    result = _revisa(world)
    assert result.rc == 0
    assert all(item.codigo != "CO-13" for item in result.atrasadas)
    assert all(code != "CO-13" for code, _ in result.sin_medir)


@pytest.mark.parametrize(
    "variant",
    ["indice_0", "activa", "supervisora", "ancestro", "siguiente", "solo_codigo"],
)
def test_227e_a03_la_terna_no_se_nombra(tmp_path, variant):
    """La terna queda fuera por hilo o por codigo, incluido el indice cero."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    path = world["flight"] / "flight_roster.json"
    roster = json.loads(path.read_text(encoding="utf-8"))
    if variant == "indice_0":
        roster["cadena_contexto"] = [
            {"session_code": "CO-10", "threadId": "h10"},
            {"session_code": "CO-9", "threadId": "h9"},
        ]
        del roster["active_roles"]["ancestro_directo"]
    elif variant == "activa":
        roster["cadena_contexto"] = [
            {"session_code": "CO-12", "threadId": "h12"},
            {"session_code": "CO-12", "threadId": "h12"},
        ]
    elif variant == "supervisora":
        roster["cadena_contexto"] = [
            {"session_code": "CO-10", "threadId": "h10"},
            {"session_code": "CO-11", "threadId": "h11"},
        ]
    elif variant == "ancestro":
        roster["cadena_contexto"] = [
            {"session_code": "CO-10", "threadId": "h10"},
            {"session_code": "CO-10", "threadId": "h10"},
        ]
    elif variant == "siguiente":
        roster["cadena_contexto"] = [
            {"session_code": "CO-7", "threadId": "h7"},
            {"session_code": "CO-8", "threadId": "h8"},
        ]
        roster["relevo"] = {"siguiente": {"session_code": "CO-8", "threadId": "h8"}}
        connection = sqlite3.connect(world["db"])
        _thread_row(connection, "h7")
        _thread_row(connection, "h8")
        connection.commit()
        connection.close()
    else:
        roster["cadena_contexto"] = [
            {"session_code": "CO-10", "threadId": "h10"},
            {"session_code": "CO-11", "threadId": "other"},
        ]
        connection = sqlite3.connect(world["db"])
        _thread_row(connection, "other")
        connection.commit()
        connection.close()
    path.write_text(json.dumps(roster) + "\n", encoding="utf-8")
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas
    assert not result.sin_medir


@pytest.mark.parametrize(
    "condition",
    [
        "run",
        "segundo_plano",
        "hijo",
        "peticion",
        "programada",
        "usuario",
        "drenaje",
        "archivado",
        "asentado",
    ],
)
def test_227e_a04_condicion_no_cumplida_no_acusa(tmp_path, condition):
    """Cada condicion que impide el veredicto evita acusar a la CO."""
    world = monta_vuelo(tmp_path)
    connection = sqlite3.connect(world["db"])
    if condition == "run":
        connection.execute(
            "UPDATE orchestration_v2_projection_runs SET status = ? WHERE thread_id = ?",
            ("running", "h9"),
        )
    elif condition == "segundo_plano":
        connection.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"pendingBackgroundTasks": [1]}), "h9"),
        )
    elif condition == "hijo":
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, ?)",
            ("h9", "child", "app_owned", "running", "pending"),
        )
    elif condition == "peticion":
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?, NULL)",
            ("h9",),
        )
    elif condition == "programada":
        connection.execute("INSERT INTO scheduled_tasks VALUES (?, 1)", ("h9",))
    elif condition == "usuario":
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?)",
            ("h9", "user", _iso(world["now"] - 300), json.dumps({"createdBy": "user"})),
        )
    elif condition == "drenaje":
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL, NULL, ?)",
            ("him", "him", json.dumps({}), "provider"),
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?)",
            ("him", "completed", 1, _iso(world["now"] - 7200)),
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            ("him", json.dumps({"pendingBackgroundTasks": []})),
        )
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? "
            "WHERE thread_id = ?",
            (json.dumps({"lineage": {"parentThreadId": "h9"}}), "him"),
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?)",
            (
                "h9",
                "user",
                _iso(world["now"] - 300),
                json.dumps({"senderThreadId": "him"}),
            ),
        )
        data = json.loads(
            (world["flight"] / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"].append(
            {
                "code": "IM-1",
                "role": "implantacion",
                "threadId": "him",
                "status": "PARADA",
                "ticket": "WOT-2026-001a",
                "started": _iso(world["now"] - 7200),
            }
        )
        (world["flight"] / "session_registry.json").write_text(
            json.dumps(data) + "\n", encoding="utf-8"
        )
    elif condition == "archivado":
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET archived_at = ? WHERE thread_id = ?",
            (_iso(world["now"] - 100), "h9"),
        )
    elif condition == "asentado":
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"settledAt": _iso(world["now"] - 100)}), "h9"),
        )
    connection.commit()
    connection.close()
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas
    assert not result.sin_medir


@pytest.mark.parametrize(
    "bad",
    [
        "mensajes",
        "runs",
        "segundo_plano",
        "hilo_ausente",
        "arbol",
        "sin_libro",
        "libro_ilegible",
    ],
)
def test_227e_a05_sin_leer_no_acusa_y_se_dice(tmp_path, bad):
    """Una fuente ilegible se nombra sin convertir la ceguera en atraso."""
    world = monta_vuelo(tmp_path, co9_asentada=bad == "arbol")
    connection = sqlite3.connect(world["db"])
    code = "CO-9"
    if bad == "mensajes":
        connection.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?)",
            ("h9", "user", "roto", json.dumps({"createdBy": "user"})),
        )
    elif bad == "runs":
        connection.execute(
            "UPDATE orchestration_v2_projection_runs SET status = ? WHERE thread_id = ?",
            (1, "h9"),
        )
    elif bad == "segundo_plano":
        connection.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({}), "h9"),
        )
    elif bad == "hilo_ausente":
        connection.execute(
            "DELETE FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            ("h9",),
        )
    elif bad == "arbol":
        code = "IM-1"
        _add_session(
            world,
            {
                "code": code,
                "role": "implantacion",
                "threadId": "him",
                "status": "PARADA",
                "ticket": "WOT-2026-001a",
                "started": _iso(world["now"] - 7200),
            },
        )
        connection.close()
        connection = sqlite3.connect(world["db"])
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"worktreePath": str(tmp_path / "no-existe")}), "him"),
        )
    connection.commit()
    connection.close()
    if bad == "sin_libro":
        (world["flight"] / "comms_ledger.jsonl").unlink()
    elif bad == "libro_ilegible":
        (world["flight"] / "comms_ledger.jsonl").write_text("{roto\n", encoding="utf-8")
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas
    assert any(item_code == code for item_code, _ in result.sin_medir)


def test_227e_a05_una_ciega_no_tapa_a_la_atrasada(tmp_path):
    """Una CO ciega no tapa a la CO atrasada que si se puede medir."""
    world = monta_vuelo(tmp_path)
    path = world["flight"] / "flight_roster.json"
    roster = json.loads(path.read_text(encoding="utf-8"))
    roster["cadena_contexto"].append({"session_code": "CO-8", "threadId": "h8"})
    path.write_text(json.dumps(roster) + "\n", encoding="utf-8")
    connection = sqlite3.connect(world["db"])
    _thread_row(connection, "h8")
    connection.execute(
        "UPDATE orchestration_v2_projection_runs SET status = ? WHERE thread_id = ?",
        (1, "h8"),
    )
    connection.commit()
    connection.close()
    result = _revisa(world)
    assert result.rc == 1
    assert [item.codigo for item in result.atrasadas] == ["CO-9"]
    assert [code for code, _ in result.sin_medir] == ["CO-8"]


@pytest.mark.parametrize("kind", ["activo", "run"])
def test_227e_a06_antes_de_30_minutos_no_se_acusa(tmp_path, kind):
    """Un plazo reciente evita el atraso de CO o TR."""
    world = monta_vuelo(tmp_path, co9_asentada=kind == "run")
    if kind == "activo":
        path = world["flight"] / "session_registry.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sessions"][0]["activo_ts"] = _iso(world["now"] - 1200)
        data["sessions"][0]["post_relevo_plazo"] = _iso(world["now"] - 1200)
        path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    else:
        _session_with_tree(
            world,
            {
                "code": "TR-2-1",
                "role": "triaje",
                "threadId": "ht",
                "status": "PARADA",
                "started": _iso(world["now"] - 7200),
            },
        )
        marker = world["flight"] / "diseno" / "tr2" / "LISTO_TR2.md"
        marker.parent.mkdir(parents=True)
        marker.write_text("listo", encoding="utf-8")
        connection = sqlite3.connect(world["db"])
        connection.execute(
            "UPDATE orchestration_v2_projection_runs SET completed_at = ? WHERE thread_id = ?",
            (_iso(world["now"] - 1200), "ht"),
        )
        connection.commit()
        connection.close()
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas


@pytest.mark.parametrize(
    "kind",
    [
        "sin_recibo",
        "anterior",
        "posterior",
        "sucio",
        "parada_propio",
        "activa_posterior",
        "activa_sin_recibo",
    ],
)
def test_227e_a07_im_espera_su_integracion(tmp_path, kind):
    """La IM solo sobra con recibo posterior y clasificacion ASENTAR."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    status = "ENTREGADA"
    if kind.startswith("parada"):
        status = "PARADA"
    if kind.startswith("activa"):
        status = "ACTIVA"
    started = world["now"] - 3600
    _session_with_tree(
        world,
        {
            "code": "IM-1",
            "role": "implantacion",
            "threadId": "him",
            "status": status,
            "ticket": "WOT-2026-001a",
            "started": _iso(started),
        },
        own=kind in {"sin_recibo", "anterior", "activa_sin_recibo", "parada_propio"},
        dirty=kind == "sucio",
    )
    if kind in {"anterior", "posterior", "sucio", "activa_posterior"}:
        ts = started - 10 if kind == "anterior" else world["now"] - 100
        (world["receipts"] / "receipt.json").write_text(
            json.dumps({"ticket": "WOT-2026-001a", "ts": _iso(ts)}), encoding="utf-8"
        )
    result = _revisa(world)
    expected = kind in {"posterior", "parada_propio", "activa_posterior"}
    assert (result.rc == 1) is expected
    assert ("IM-1" in [item.codigo for item in result.atrasadas]) is expected


@pytest.mark.parametrize(
    ("role,status,expected,needs_measure"),
    [
        ("implantacion", "ASENTADA", 1, False),
        ("implantacion", "TERMINADA", 1, False),
        ("implantacion", "CERRADA", 1, False),
        ("implantacion", "COMPLETADA", 1, False),
        ("implantacion", "COMPLETED", 1, False),
        ("implantacion", "SETTLED", 1, False),
        ("implantacion", "CANCELADA", 1, False),
        ("implantacion", "PARADA", 1, False),
        ("implantacion", "FALLIDA", 1, False),
        ("implantacion", "FAILED", 1, False),
        ("implantacion", "RELEVADA", 1, False),
        ("implantacion", "ENTREGADA", 0, False),
        ("implantacion", "ENTREGADO", 0, False),
        ("implantacion", "ACTIVA", 0, False),
        ("implantacion", "LISTO_PENDIENTE_INTEGRAR", 0, False),
        ("implantacion", "PAUSADA", 0, False),
        ("implantacion", "INVENTADO", 0, True),
        ("implantacion", "terminada (ok)", 1, False),
        ("triaje", "ASENTADA", 1, False),
        ("triaje", "TERMINADA", 1, False),
        ("triaje", "CERRADA", 1, False),
        ("triaje", "COMPLETADA", 1, False),
        ("triaje", "COMPLETED", 1, False),
        ("triaje", "SETTLED", 1, False),
        ("triaje", "CANCELADA", 1, False),
        ("triaje", "PARADA", 1, False),
        ("triaje", "FALLIDA", 1, False),
        ("triaje", "FAILED", 1, False),
        ("triaje", "RELEVADA", 1, False),
        ("triaje", "ENTREGADA", 1, False),
        ("triaje", "ENTREGADO", 1, False),
        ("triaje", "ACTIVA", 0, False),
        ("triaje", "LISTO_PENDIENTE_INTEGRAR", 0, False),
        ("triaje", "PAUSADA", 0, False),
        ("triaje", "INVENTADO", 0, True),
        ("triaje", "terminada (ok)", 1, False),
    ],
)
def test_227e_a08_cada_estado_cae_donde_dice(
    tmp_path, monkeypatch, role, status, expected, needs_measure
):
    """La primera palabra del estado sigue la tabla de la ficha."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    code = "IM-1" if role == "implantacion" else "TR-1"
    row = {
        "code": code,
        "role": role,
        "threadId": "hworker",
        "status": status,
        "started": _iso(world["now"] - 7200),
        "ticket": "WOT-2026-001a",
    }
    _add_session(world, row)
    _CHECK_ASIENTO_RELEVO_MODULE._HERMANOS.clear()
    _patch_judge(monkeypatch)
    result = _revisa(world)
    assert result.rc == expected
    assert [item.codigo for item in result.atrasadas] == [code] * expected
    assert [item_code for item_code, _ in result.sin_medir] == [code] * needs_measure
    assert all("estado no reconocido" in motive for _, motive in result.sin_medir)


@pytest.mark.parametrize("marker", ["sin_listo", "con_listo"])
def test_227e_a08_tr_parada_sin_listo(tmp_path, marker):
    """TR PARADA solo se asienta si existe su marca LISTO."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    _session_with_tree(
        world,
        {
            "code": "TR-2-1",
            "role": "triaje",
            "threadId": "htr",
            "status": "PARADA",
            "started": _iso(world["now"] - 7200),
        },
    )
    marker_path = world["flight"] / "diseno" / "tr2" / "LISTO_TR2.md"
    if marker == "con_listo":
        marker_path.parent.mkdir(parents=True)
        marker_path.write_text("listo", encoding="utf-8")
    result = _revisa(world)
    assert result.rc == (1 if marker == "con_listo" else 0)


@pytest.mark.parametrize(
    "kind", ["vigente", "activa_vieja", "rol_ausente", "rol_inventado", "roto"]
)
def test_227e_a13_la_excepcion_caduca(tmp_path, kind):
    """Las retenciones solo valen para la CO activa y un rol existente."""
    world = monta_vuelo(tmp_path)
    path = world["flight"] / "retenciones_asiento.json"
    if kind == "roto":
        path.write_text("{roto", encoding="utf-8")
    else:
        role = "orquestador"
        co_active = "CO-12"
        if kind == "rol_ausente":
            role = "ancestro_directo"
            roster_path = world["flight"] / "flight_roster.json"
            roster = json.loads(roster_path.read_text(encoding="utf-8"))
            del roster["active_roles"][role]
            roster_path.write_text(json.dumps(roster), encoding="utf-8")
        if kind == "rol_inventado":
            role = "inventado"
        if kind == "activa_vieja":
            co_active = "CO-11"
        path.write_text(
            json.dumps(
                [
                    {
                        "code": "CO-9",
                        "motivo": "esperar",
                        "retiene": role,
                        "co_activa": co_active,
                    }
                ]
            ),
            encoding="utf-8",
        )
    result = _revisa(world)
    expected = {
        "vigente": 0,
        "activa_vieja": 1,
        "rol_ausente": 1,
        "rol_inventado": 1,
        "roto": 2,
    }[kind]
    assert result.rc == expected
    if kind != "roto":
        expected_word = "aplicada" if kind == "vigente" else "caducada"
        assert any(expected_word in line for line in result.lineas)


def test_227e_a14_no_escribe_ni_asienta(tmp_path, capsys):
    """La medicion completa deja bytes y listado intactos, y se puede copiar."""
    world = monta_vuelo(tmp_path)
    roster_path = world["flight"] / "flight_roster.json"
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    roster["cadena_contexto"].append({"session_code": "CO-8", "threadId": "ausente"})
    roster_path.write_text(json.dumps(roster) + "\n", encoding="utf-8")
    _session_with_tree(
        world,
        {
            "code": "IM-1",
            "role": "implantacion",
            "threadId": "him",
            "status": "PARADA",
            "started": _iso(world["now"] - 7200),
            "ticket": "WOT-2026-001a",
        },
        own=True,
    )
    (world["flight"] / "retenciones_asiento.json").write_text(
        json.dumps(
            [
                {
                    "code": "CO-9",
                    "motivo": "caducada",
                    "retiene": "orquestador",
                    "co_activa": "CO-11",
                }
            ]
        ),
        encoding="utf-8",
    )
    tracked = [
        world["flight"] / name
        for name in (
            "session_registry.json",
            "flight_roster.json",
            "comms_ledger.jsonl",
            "retenciones_asiento.json",
        )
    ]
    tracked.append(world["db"])
    before = {path: path.read_bytes() for path in tracked}
    files_before = sorted(
        path.relative_to(world["flight"]).as_posix()
        for path in world["flight"].rglob("*")
    )
    result = _CHECK_ASIENTO_RELEVO_MODULE.main(
        [
            "--flight-dir",
            str(world["flight"]),
            "--store",
            str(world["db"]),
            "--motor-root",
            str(world["motor"]),
            "--now",
            _iso(world["now"]),
        ]
    )
    captured = capsys.readouterr()
    assert result == 1
    lines = captured.out.splitlines()
    assert [line.split()[1] for line in lines if line.startswith("- ")] == [
        "CO-9",
        "IM-1",
    ]
    assert sum(line.startswith("  antes: ") for line in lines) == 2
    assert captured.out.count("SIN_MEDIR CO-8") == 1
    assert {path: path.read_bytes() for path in tracked} == before
    assert (
        sorted(
            path.relative_to(world["flight"]).as_posix()
            for path in world["flight"].rglob("*")
        )
        == files_before
    )


def test_227e_a15_el_rechazo_dice_como_salir(tmp_path, monkeypatch):
    """El rechazo nombra las dos rutas de salida y la retencion."""
    world = monta_vuelo(tmp_path)
    _add_session(
        world,
        {
            "code": "TR-1",
            "role": "triaje",
            "threadId": "htr",
            "status": "PARADA",
            "started": _iso(world["now"] - 7200),
        },
    )
    _patch_judge(monkeypatch)
    ops = tmp_path / "ops"
    ops.mkdir()
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    result = _revisa(world, ops_dir=ops)
    assert result.rc == 1
    text = result.rechazo or ""
    assert "CO-9" in text and "h9" in text and "TR-1" in text and "htr" in text
    assert "drenaje_saliente.py" in text and "--saliente" in text
    assert text.count("  antes:") == 3
    assert "asiento_sesiones.py" in text and "--code" in text
    assert "t3_thread_organize" in text
    assert "retener: anade a" in text and "retenciones_asiento.json" in text
    assert all(
        field in text for field in ('"code"', '"motivo"', '"retiene"', '"co_activa"')
    )
    assert '"co_activa":"CO-12"' in text
    assert "no asienta" in text


@pytest.mark.parametrize("mode", ["sin_opciones", "con_opciones"])
def test_227e_a15_la_orden_se_puede_pegar(tmp_path, monkeypatch, mode):
    """La orden IM del rechazo se puede pegar y devuelve ASENTAR."""
    world = monta_vuelo(tmp_path)
    _session_with_tree(
        world,
        {
            "code": "IM-1",
            "role": "implantacion",
            "threadId": "him",
            "status": "ENTREGADA",
            "started": _iso(world["now"] - 3600),
            "ticket": "WOT-2026-001a",
        },
        own=True,
    )
    (world["receipts"] / "receipt.json").write_text(
        json.dumps({"ticket": "WOT-2026-001a", "ts": _iso(world["now"] - 100)}),
        encoding="utf-8",
    )
    if mode == "con_opciones":
        result = _revisa(world, motor_root=world["motor"])
    else:
        monkeypatch.setenv("T3_STATE_DB", str(world["db"]))
        result = _CHECK_ASIENTO_RELEVO_MODULE.revisa(
            world["flight"], motor_root=world["motor"], now=world["now"]
        )
    assert result.rc == 1
    line = next(
        line
        for line in (result.rechazo or "").splitlines()
        if line.startswith("  antes:") and "asiento_sesiones.py" in line
    )
    argv = shlex.split(line.removeprefix("  antes: "))
    completed = subprocess.run(
        argv, capture_output=True, text=True, check=False, cwd=ROOT
    )
    assert completed.returncode == 0
    assert completed.stdout.startswith("ASENTAR")
    if mode == "con_opciones":
        assert "--store" in argv and "--receipts-dir" in argv
    else:
        assert "--store" not in argv and "--receipts-dir" not in argv


@pytest.mark.parametrize(
    "bad", ["registro", "roster", "sin_marca", "almacen", "cadena"]
)
def test_227e_no_medido_es_rc_2(tmp_path, bad, capsys):
    """Cada fuente base ilegible devuelve rc 2 con causa."""
    world = monta_vuelo(tmp_path)
    flight = world["flight"]
    if bad == "registro":
        (flight / "session_registry.json").write_text("{roto", encoding="utf-8")
    elif bad == "roster":
        (flight / "flight_roster.json").write_text("{roto", encoding="utf-8")
    elif bad == "sin_marca":
        data = json.loads(
            (flight / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"][0].pop("activo_ts")
        data["sessions"][0].pop("post_relevo_plazo")
        data["sessions"][0]["status"] = "ACTIVA"
        (flight / "session_registry.json").write_text(
            json.dumps(data), encoding="utf-8"
        )
    elif bad == "almacen":
        world["db"].write_bytes(b"not sqlite")
    else:
        data = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
        data["cadena_contexto"] = "roto"
        (flight / "flight_roster.json").write_text(json.dumps(data), encoding="utf-8")
    result = _revisa(world)
    assert result.rc == 2
    assert result.causa
    assert not result.atrasadas
    stdout_rc = _CHECK_ASIENTO_RELEVO_MODULE.main(
        ["--flight-dir", str(flight), "--store", str(world["db"])]
    )
    captured = capsys.readouterr()
    assert stdout_rc == 2
    assert captured.out.startswith("NO_MEDIDO")


def test_227e_relevo_en_curso_no_se_mira(tmp_path):
    """Un orquestador que aun no esta ACTIVO no abre el almacen."""
    world = monta_vuelo(tmp_path)
    roster = json.loads(
        (world["flight"] / "flight_roster.json").read_text(encoding="utf-8")
    )
    roster["active_roles"]["orquestador"]["estado"] = "PENDIENTE_ACK"
    (world["flight"] / "flight_roster.json").write_text(
        json.dumps(roster), encoding="utf-8"
    )
    world["db"].write_bytes(b"no hace falta abrirlo")
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas


def test_227e_la_ultima_fila_del_hilo_manda(tmp_path):
    """La fila mas reciente del mismo hilo decide la clase y el estado."""
    world = monta_vuelo(tmp_path, co9_asentada=True)
    _session_with_tree(
        world,
        {
            "code": "TR-2-1",
            "role": "triaje",
            "threadId": "hlast",
            "status": "PARADA",
            "started": _iso(world["now"] - 7200),
        },
    )
    path = world["flight"] / "session_registry.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["sessions"].append(
        {
            "code": "TR-2-2",
            "role": "triaje",
            "threadId": "hlast",
            "status": "ACTIVA",
            "started": _iso(world["now"] - 7200),
        }
    )
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    marker = world["flight"] / "diseno" / "tr2" / "LISTO_TR2.md"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("listo", encoding="utf-8")
    result = _revisa(world)
    assert result.rc == 0
    assert not result.atrasadas
