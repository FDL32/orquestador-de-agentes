"""Pruebas reales del asiento de sesiones, sin dobles del almacen ni de git."""

import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest


AHORA = 1_800_000_000.0


def _load():
    """Carga el modulo bajo prueba por ruta productiva."""
    path = Path(__file__).parents[2] / "scripts" / "flight" / "asiento_sesiones.py"
    spec = importlib.util.spec_from_file_location("asiento_sesiones_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(path, *args):
    """Ejecuta git en un fixture temporal."""
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    )


class Mundo:
    """Arnes completo de SQLite, registro y worktrees git."""

    def __init__(self, tmp_path):
        self.module = _load()
        self.root = tmp_path
        self.motor = tmp_path / "motor"
        self.flight = tmp_path / "vuelo"
        self.receipts = tmp_path / "recibos"
        self.sessions = tmp_path / "sesiones"
        self.db = tmp_path / "state.sqlite"
        self._session_number = 0
        for path in (self.motor, self.flight, self.receipts, self.sessions):
            path.mkdir()
        _git(self.motor, "init", "-q")
        for key, value in (
            ("user.name", "Test"),
            ("user.email", "test@example.invalid"),
            ("commit.gpgsign", "false"),
            ("core.autocrlf", "false"),
        ):
            _git(self.motor, "config", key, value)
        (self.motor / "base.txt").write_text("base\n", encoding="utf-8")
        _git(self.motor, "add", ".")
        _git(self.motor, "commit", "-m", "base", "-q")
        self.connection = sqlite3.connect(self.db)
        self.connection.execute(
            "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, status TEXT, ordinal INTEGER, completed_at TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT, payload_json TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT, origin TEXT, status TEXT, completion_delivery_state TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id TEXT, resolved_at TEXT)"
        )
        self.connection.execute(
            "CREATE TABLE scheduled_tasks (thread_id TEXT, enabled INTEGER)"
        )
        self.registry = {"sessions": []}
        (self.flight / "session_registry.json").write_text(
            json.dumps(self.registry), encoding="utf-8"
        )

    def cerrar(self):
        """Cierra la conexion SQLite del arnes."""
        self.connection.close()

    def git_motor(self, *args):
        """Ejecuta git contra el motor del arnes."""
        return _git(self.motor, *args)

    def commit(self, arbol, nombre, texto):
        """Crea un fichero y devuelve el SHA de su commit."""
        arbol = Path(arbol)
        (arbol / nombre).write_text(texto, encoding="utf-8")
        _git(arbol, "add", nombre)
        _git(arbol, "commit", "-m", nombre, "-q")
        return _git(arbol, "rev-parse", "HEAD").stdout.strip()

    def sql(self, sentence, args=()):
        """Ejecuta SQL del fixture y confirma la transaccion."""
        result = self.connection.execute(sentence, args)
        self.connection.commit()
        return result

    def sesion(
        self,
        codigo="IM-599-1",
        minutos=20,
        commit=True,
        status_fila="ACTIVA",
        ticket="WOT-2026-599a",
        role="implantacion",
        titulo=None,
        fila=True,
        payload_extra=None,
    ):
        """Crea una sesion con worktree real, filas T3 y registro opcional."""
        self._session_number += 1
        index = self._session_number
        thread = f"thread-{index}"
        tree = self.sessions / f"tree-{index}"
        _git(self.motor, "worktree", "add", "-b", f"branch-{index}", str(tree), "HEAD")
        if commit:
            (tree / "change.txt").write_text("change\n", encoding="utf-8")
            _git(tree, "add", ".")
            _git(tree, "commit", "-m", "change", "-q")
        completed = (
            datetime.fromtimestamp(AHORA - minutos * 60, timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        payload = {
            "worktreePath": str(tree),
            "lineage": {"parentThreadId": None},
            "settled": False,
        }
        if payload_extra:
            payload.update(payload_extra)
        self.sql(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?, NULL)",
            (thread, titulo or codigo, json.dumps(payload)),
        )
        self.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'completed', 1, ?)",
            (thread, completed),
        )
        self.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            (thread, json.dumps({"pendingBackgroundTasks": []})),
        )
        if fila:
            self.registry["sessions"].append(
                {
                    "code": codigo,
                    "role": role,
                    "status": status_fila,
                    "threadId": thread,
                    "ticket": ticket,
                }
            )
        (self.flight / "session_registry.json").write_text(
            json.dumps(self.registry), encoding="utf-8"
        )
        return thread, tree

    def revisa(self, **kwargs):
        """Ejecuta revisa con los recursos del mundo."""
        values = {
            "flight_dir": self.flight,
            "store": self.db,
            "motor_root": self.motor,
            "receipts_dirs": [self.receipts],
            "ahora": AHORA,
        }
        values.update(kwargs)
        return self.module.revisa(**values)

    def cli(self, *args):
        """Ejecuta el CLI con el reloj fijo del contrato."""
        original = self.module.time.time
        self.module.time.time = lambda: AHORA
        try:
            return self.module.main(
                [
                    "--flight-dir",
                    str(self.flight),
                    "--motor-root",
                    str(self.motor),
                    "--store",
                    str(self.db),
                    "--receipts-dir",
                    str(self.receipts),
                    *args,
                ]
            )
        finally:
            self.module.time.time = original

    def una(self, **kwargs):
        """Exige exactamente una linea clasificada."""
        rows, rc = self.revisa(**kwargs)
        assert len(rows) == 1
        return rows[0], rc


@pytest.fixture
def mundo(tmp_path):
    """Entrega un mundo y cierra su conexion al terminar la prueba."""
    value = Mundo(tmp_path)
    try:
        yield value
    finally:
        value.cerrar()


def test_599a_a00_sana(mundo, tmp_path):
    """La sana queda ASENTAR y pendiente."""
    mundo.sesion()
    row, rc = mundo.una()
    assert row.estado == "ASENTAR"
    assert row.pendiente is True
    assert rc == 1
    assert mundo.cli("--code", "IM-599-1") == 0


@pytest.mark.parametrize(
    "second",
    [False, True],
    ids=["segunda-vacia-primera-tarea", "primera-vacia-segunda-tarea"],
)
def test_599a_a01_provider_rows(second, mundo, tmp_path, capsys):
    """Cualquier fila provider con tarea da VIVA."""
    thread, _tree = mundo.sesion()
    if second:
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            (thread, json.dumps({"pendingBackgroundTasks": [{"command": "hidden"}]})),
        )
    else:
        mundo.sql(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"pendingBackgroundTasks": [{"command": "hidden"}]}), thread),
        )
    row, rc = mundo.una()
    assert row.estado == "VIVA"
    assert rc == 0
    assert mundo.cli("--code", "IM-599-1") == 1
    assert "hidden" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "case",
    [
        "running-posterior",
        "queued-posterior",
        "running-anterior",
        "child-running",
        "child-run-running",
        "delivery-pending",
        "delivery-claimed",
        "request-open",
        "scheduled-on",
        "provider-ilegible-y-tarea",
        "child-done",
        "provider-native",
        "request-done",
        "scheduled-off",
        "scheduled-table-missing",
    ],
    ids=lambda value: value,
)
def test_599a_a02_signals_and_controls(case, mundo, tmp_path):
    """Las nueve senales y cuatro controles tienen estados exactos."""
    thread, _tree = mundo.sesion()
    if case in {"running-posterior", "queued-posterior", "running-anterior"}:
        ordinal = 2 if case != "running-anterior" else 0
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?)",
            (
                thread,
                "running" if case != "queued-posterior" else "queued",
                ordinal,
                None,
            ),
        )
    elif case in {
        "child-running",
        "child-run-running",
        "delivery-pending",
        "delivery-claimed",
        "child-done",
        "provider-native",
    }:
        origin = "provider_native" if case == "provider-native" else "app_owned"
        status = "running" if case == "child-running" else "completed"
        delivery = (
            "pending"
            if case == "delivery-pending"
            else "claimed"
            if case == "delivery-claimed"
            else "delivered"
        )
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, 'child', ?, ?, ?)",
            (thread, origin, status, delivery),
        )
        if case in {"child-run-running", "child-done"}:
            mundo.sql(
                "INSERT INTO orchestration_v2_projection_runs VALUES ('child', ?, 2, NULL)",
                ("running" if case == "child-run-running" else "completed",),
            )
    elif case == "request-open":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?, NULL)",
            (thread,),
        )
    elif case == "request-done":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?, 'done')",
            (thread,),
        )
    elif case in {"scheduled-on", "scheduled-off"}:
        mundo.sql(
            "INSERT INTO scheduled_tasks VALUES (?, ?)",
            (thread, 1 if case == "scheduled-on" else 0),
        )
    elif case == "scheduled-table-missing":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'running', 2, NULL)",
            (thread,),
        )
        mundo.sql("DROP TABLE scheduled_tasks")
    elif case == "provider-ilegible-y-tarea":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            (thread, "{"),
        )
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            (thread, json.dumps({"pendingBackgroundTasks": [{"command": "x"}]})),
        )
    expected = (
        "VIVA"
        if case
        in {
            "running-posterior",
            "queued-posterior",
            "running-anterior",
            "child-running",
            "child-run-running",
            "delivery-pending",
            "delivery-claimed",
            "request-open",
            "scheduled-on",
            "scheduled-table-missing",
            "provider-ilegible-y-tarea",
        }
        else "ASENTAR"
    )
    row, rc = mundo.una()
    assert row.estado == expected
    assert rc == (0 if expected == "VIVA" else 1)
    assert mundo.cli("--code", "IM-599-1") == (1 if expected == "VIVA" else 0)


@pytest.mark.parametrize(
    "case",
    [
        "runs",
        "provider",
        "subagents",
        "requests",
        "scheduled",
        "provider-no-thread",
        "pending-key",
        "pending-dict",
        "pending-null",
        "provider-json",
        "provider-zero",
        "delivery-unknown",
        "completed-at",
        "payload-worktree",
        "missing-worktree",
        "nested-repo",
        "bad-head",
        "active-missing",
    ],
    ids=lambda value: value,
)
def test_599a_a03_no_medido_cases(case, mundo, tmp_path):  # noqa: C901
    """Cada ceguera da NO_MEDIDO y rc 2."""
    thread, tree = mundo.sesion()
    if case in {"runs", "provider", "subagents", "requests", "scheduled"}:
        table = {
            "runs": "orchestration_v2_projection_runs",
            "provider": "orchestration_v2_projection_provider_threads",
            "subagents": "orchestration_v2_projection_subagents",
            "requests": "orchestration_v2_projection_runtime_requests",
            "scheduled": "scheduled_tasks",
        }[case]
        mundo.sql(f"DROP TABLE {table}")
    elif case == "provider-no-thread":
        mundo.sql("DROP TABLE orchestration_v2_projection_provider_threads")
        mundo.connection.execute(
            "CREATE TABLE orchestration_v2_projection_provider_threads (payload_json TEXT)"
        )
        mundo.connection.commit()
    elif case in {"pending-key", "pending-dict", "pending-null", "provider-json"}:
        raw = (
            "{"
            if case == "provider-json"
            else json.dumps(
                {"pendingBackgroundTasks": {}}
                if case == "pending-dict"
                else {"pendingBackgroundTasks": None}
                if case == "pending-null"
                else {}
            )
        )
        mundo.sql(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ? WHERE thread_id = ?",
            (raw, thread),
        )
    elif case == "provider-zero":
        mundo.sql("DELETE FROM orchestration_v2_projection_provider_threads")
    elif case == "delivery-unknown":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, 'child', 'app_owned', 'completed', 'delivering')",
            (thread,),
        )
    elif case == "completed-at":
        mundo.sql(
            "UPDATE orchestration_v2_projection_runs SET completed_at = NULL WHERE thread_id = ?",
            (thread,),
        )
    elif case == "payload-worktree":
        mundo.sql(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"lineage": {}}), thread),
        )
    elif case == "missing-worktree":
        mundo.sql(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            (
                json.dumps({"worktreePath": str(tmp_path / "gone"), "lineage": {}}),
                thread,
            ),
        )
    elif case == "nested-repo":
        nested = tree / "sub"
        nested.mkdir()
        mundo.sql(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ? WHERE thread_id = ?",
            (json.dumps({"worktreePath": str(nested), "lineage": {}}), thread),
        )
    elif case == "bad-head":
        gitdir = Path(_git(tree, "rev-parse", "--git-dir").stdout.strip())
        (gitdir / "HEAD").write_text("ref: refs/heads/nada\n", encoding="utf-8")
    elif case == "active-missing":
        mundo.sql(
            "DELETE FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (thread,),
        )
    row, rc = mundo.una()
    assert row.estado == "NO_MEDIDO"
    assert rc == 2
    assert mundo.cli("--code", "IM-599-1") == 2


def test_599a_a03_registry_and_store_global(mundo, tmp_path):
    """Registro roto y almacen no SQLite son globales; registro vacio es silencio."""
    mundo.sesion()
    (mundo.flight / "session_registry.json").write_text("{", encoding="utf-8")
    rows, rc = mundo.revisa()
    assert rows[0].codigo == "REGISTRO"
    assert rows[0].estado == "NO_MEDIDO"
    assert rc == 2
    (mundo.flight / "session_registry.json").write_text(
        json.dumps({"sessions": []}), encoding="utf-8"
    )
    rows, rc = mundo.revisa()
    assert rows == []
    assert rc == 0
    store = tmp_path / "not.sqlite"
    store.write_bytes(b"no sqlite")
    rows, rc = mundo.revisa(store=store)
    assert len(rows) == 1
    assert rows[0].codigo == "ALMACEN"
    assert rows[0].estado == "NO_MEDIDO"
    assert rc == 2
    mundo.sql("DROP TABLE orchestration_v2_projection_runs")
    mundo.sql("DROP TABLE orchestration_v2_projection_provider_threads")
    mundo.sql("DROP TABLE orchestration_v2_projection_subagents")
    mundo.sql("DROP TABLE orchestration_v2_projection_runtime_requests")
    mundo.sql("DROP TABLE scheduled_tasks")
    rows, rc = mundo.revisa()
    assert rows == []
    assert rc == 0


def test_599a_a03_one_bad_one_sane(mundo, tmp_path):
    """Una sesion ilegible no ciega a su hermana sana."""
    mundo.sesion(codigo="IM-599-1")
    mundo.sesion(codigo="IM-599-2", payload_extra={"worktreePath": None})
    rows, rc = mundo.revisa()
    assert [row.estado for row in rows] == ["ASENTAR", "NO_MEDIDO"]
    assert rc == 2


def test_599a_a03_interrupted_without_date_is_wait(mundo, tmp_path):
    """Una ejecucion interrupted sin fecha sigue siendo ESPERA."""
    thread, _tree = mundo.sesion()
    mundo.sql(
        "UPDATE orchestration_v2_projection_runs SET status = 'interrupted', completed_at = NULL WHERE thread_id = ?",
        (thread,),
    )
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.minutos is None
    assert rc == 0


@pytest.mark.parametrize(
    "case, expected, rc",
    [
        ("commit", "ASENTAR", 1),
        ("no-commit", "ESPERA", 0),
        ("receipt", "ASENTAR", 1),
        ("other-receipt", "ESPERA", 0),
        ("detached", "ASENTAR", 1),
        ("tr-listo", "ASENTAR", 1),
        ("tr-no-listo", "ESPERA", 0),
    ],
    ids=lambda value: str(value),
)
def test_599a_a04_class_conditions(case, expected, rc, mundo, tmp_path):
    """IM, TR y VP aplican su condicion exacta de integracion."""
    code = (
        "TR-897-1"
        if case.startswith("tr-")
        else "VP-7"
        if case.startswith("vp-")
        else "IM-599-1"
    )
    role = "triaje" if code.startswith("TR") else "implantacion"
    commit = case not in {
        "no-commit",
        "receipt",
        "other-receipt",
        "tr-listo",
        "tr-no-listo",
    }
    _thread, tree = mundo.sesion(codigo=code, role=role, titulo=code, commit=commit)
    if case == "detached":
        _git(tree, "checkout", "--detach", "HEAD")
    if case == "receipt":
        (mundo.receipts / "receipt.json").write_text(
            json.dumps({"ticket": "WOT-2026-599a"}), encoding="utf-8"
        )
    if case == "other-receipt":
        (mundo.receipts / "receipt.json").write_text(
            json.dumps({"ticket": "WOT-2026-111a"}), encoding="utf-8"
        )
    if case == "tr-listo":
        marker = mundo.flight / "diseno" / "tr897"
        marker.mkdir(parents=True)
        (marker / "LISTO_TR897.md").write_text("ok", encoding="utf-8")
    row, got = mundo.una()
    assert row.estado == expected
    assert got == rc
    reasons = {
        "commit": "commit propio",
        "no-commit": "sin commit propio",
        "receipt": "recibo de integracion",
        "other-receipt": "sin commit propio",
        "detached": "commit propio",
        "tr-listo": "LISTO",
        "tr-no-listo": "sin LISTO",
    }
    assert reasons[case] in row.motivo


@pytest.mark.parametrize(
    "minutes, expected, rc",
    [(9, "ESPERA", 0), (11, "ASENTAR", 1), (10, "ASENTAR", 1)],
    ids=["9", "11", "600"],
)
def test_599a_a05_quiet_window(minutes, expected, rc, mundo, tmp_path):
    """El plazo usa exactamente 600 segundos."""
    mundo.sesion(minutos=minutes)
    row, got = mundo.una()
    assert row.estado == expected
    assert got == rc


@pytest.mark.parametrize(
    "case",
    ["settled", "unsettled-later", "archived", "unknown", "vp-settled"],
    ids=lambda value: value,
)
def test_599a_a08b_settlement(case, mundo, tmp_path):
    """Asentadas y archivadas no aparecen y los codigos fallan cerrado."""
    code = "VP-7" if case == "vp-settled" else "IM-599-1"
    thread, _tree = mundo.sesion(
        codigo=code,
        titulo=code,
        fila=case != "vp-settled",
        payload_extra=(
            {"settledAt": "2026-12-01T00:00:00Z"}
            if case in {"settled", "vp-settled"}
            else {
                "settledAt": "2026-12-01T00:00:00Z",
                "unsettledAt": "2026-12-02T00:00:00Z",
            }
            if case == "unsettled-later"
            else None
        ),
    )
    if case == "archived":
        mundo.sql(
            "UPDATE orchestration_v2_projection_threads SET archived_at = 'yes' WHERE thread_id = ?",
            (thread,),
        )
    if case == "unknown":
        assert mundo.cli("--code", "IM-999-1") == 2
    else:
        rows, rc = mundo.revisa()
        expected_state = "ASENTAR" if case == "unsettled-later" else ""
        assert (rows[0].estado if rows else "") == expected_state
        assert rc == (1 if case == "unsettled-later" else 0)
        assert mundo.cli("--code", code) == (0 if case == "unsettled-later" else 3)


def test_599a_a10_copia_fiel(mundo, tmp_path):
    """Custodia todos los cambios y conserva indice y estado."""
    for name, text in (
        ("borrar.txt", "borrar\n"),
        ("viejo.txt", "viejo\n"),
        (".gitignore", "*.ign\n"),
    ):
        (mundo.motor / name).write_text(text, encoding="utf-8")
    mundo.git_motor("add", ".")
    mundo.git_motor("commit", "-m", "base2", "-q")
    _thread, tree = mundo.sesion(commit=False, minutos=2)
    (tree / "base.txt").write_text("modificado\n", encoding="utf-8")
    (tree / "carpeta nueva").mkdir()
    (tree / "carpeta nueva" / "a\u00f1o.txt").write_text("nuevo\n", encoding="utf-8")
    (tree / "borrar.txt").unlink()
    (tree / "bin.dat").write_bytes(bytes(range(256)))
    (tree / "viejo.txt").rename(tree / "nuevo.txt")
    (tree / "x.ign").write_text("ignorado\n", encoding="utf-8")
    index = _git(tree, "rev-parse", "--absolute-git-dir").stdout.strip()
    index_path = Path(index) / "index"
    before_index = index_path.read_bytes()
    before_status = _git(tree, "status", "--porcelain").stdout
    assert mundo.cli("--custodia", "IM-599-1") == 0
    custody = mundo.flight / "diseno" / "custodia"
    folders = list(custody.glob("IM-599-1_*"))
    assert len(folders) == 1
    assert len(list(custody.iterdir())) == 1
    manifest = json.loads((folders[0] / "MANIFIESTO.json").read_text(encoding="utf-8"))
    paths = {item["ruta"] for item in manifest["rutas"]}
    assert paths == {
        "base.txt",
        "carpeta nueva/a\u00f1o.txt",
        "borrar.txt",
        "bin.dat",
        "viejo.txt",
        "nuevo.txt",
    }
    assert {item["ruta"] for item in manifest["rutas"] if item["borrado"]} == {
        "borrar.txt",
        "viejo.txt",
    }
    for item in manifest["rutas"]:
        if not item["borrado"]:
            copied = folders[0] / "arbol" / item["ruta"]
            assert copied.read_bytes() == (tree / item["ruta"]).read_bytes()
            assert mundo.module._sha256(copied) == item["sha256"]
    assert {
        path.relative_to(folders[0] / "arbol").as_posix()
        for path in (folders[0] / "arbol").rglob("*")
        if path.is_file()
    } == {"base.txt", "carpeta nueva/a\u00f1o.txt", "bin.dat", "nuevo.txt"}
    assert index_path.read_bytes() == before_index
    assert _git(tree, "status", "--porcelain").stdout == before_status


def test_599a_a10_relee_la_copia(mundo, tmp_path, monkeypatch):
    """Una copia alterada durante la escritura se rechaza."""
    _thread, tree = mundo.sesion(commit=False)
    (tree / "new.txt").write_text("nuevo", encoding="utf-8")
    real = mundo.module.shutil.copyfile

    def corrupt(source, target, *args, **kwargs):
        result = real(source, target, *args, **kwargs)
        Path(target).write_bytes(Path(target).read_bytes() + b"x")
        return result

    monkeypatch.setattr(mundo.module.shutil, "copyfile", corrupt)
    assert mundo.cli("--custodia", "IM-599-1") == 2
    assert list((mundo.flight / "diseno" / "custodia").iterdir()) == []


def test_599a_a10_arbol_cambia_durante_la_copia(mundo, tmp_path, monkeypatch):
    """Un intruso nuevo durante la copia invalida el inventario."""
    _thread, tree = mundo.sesion(commit=False)
    (tree / "new.txt").write_text("nuevo", encoding="utf-8")
    real = mundo.module.shutil.copyfile

    def intruso(source, target, *args, **kwargs):
        result = real(source, target, *args, **kwargs)
        (tree / "intruso.txt").write_text("intruso", encoding="utf-8")
        return result

    monkeypatch.setattr(mundo.module.shutil, "copyfile", intruso)
    assert mundo.cli("--custodia", "IM-599-1") == 2
    assert list((mundo.flight / "diseno" / "custodia").iterdir()) == []


@pytest.mark.parametrize("case", ["viva", "limpia", "sin-medir"])
def test_599a_a10_se_niega(case, mundo, tmp_path):
    """La custodia se niega ante viva, limpia o sin medicion."""
    thread, tree = mundo.sesion(commit=False)
    if case != "limpia":
        (tree / "new.txt").write_text("nuevo", encoding="utf-8")
    if case == "viva":
        mundo.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'running', 2, NULL)",
            (thread,),
        )
    if case == "sin-medir":
        mundo.sql("DROP TABLE scheduled_tasks")
    assert mundo.cli("--custodia", "IM-599-1") == (1 if case != "sin-medir" else 2)
    assert list((mundo.flight / "diseno" / "custodia").glob("IM-*_*")) == []


def test_599a_a08b_vp_exact_code(mundo, tmp_path):
    """El codigo VP exacto no confunde VP-7 con VP-70."""
    mundo.sesion(
        codigo="VP-7",
        titulo="VP-7 a",
        fila=False,
        payload_extra={"settledAt": "2026-12-01T00:00:00Z"},
    )
    mundo.sesion(
        codigo="VP-7",
        titulo="VP-7 b",
        fila=False,
        payload_extra={"settledAt": "2026-12-01T00:00:00Z"},
    )
    mundo.sesion(codigo="VP-70", titulo="VP-70 c", fila=False)
    assert mundo.cli("--code", "VP-7") == 3


@pytest.mark.parametrize(
    "case",
    ["content", "new", "deleted-copy", "byte", "new-commit"],
    ids=lambda value: value,
)
def test_599a_a11_custody_expires(case, mundo, tmp_path):
    """Cada cambio posterior invalida la custodia."""
    _thread, tree = mundo.sesion()
    (tree / "later.txt").write_text("later", encoding="utf-8")
    assert mundo.cli("--custodia", "IM-599-1") == 0
    row, rc = mundo.una()
    assert row.estado == "ASENTAR"
    assert "custodia vigente" in row.motivo
    assert rc == 1
    assert mundo.cli("--code", "IM-599-1") == 0
    copies = list((mundo.flight / "diseno" / "custodia").glob("IM-599-1_*/arbol/*"))
    assert len(copies) == 1
    if case == "content":
        (tree / "later.txt").write_text("bad", encoding="utf-8")
    elif case == "new":
        (tree / "otro.txt").write_text("otro", encoding="utf-8")
    elif case == "deleted-copy":
        copies[0].unlink()
    elif case == "byte":
        copies[0].write_bytes(copies[0].read_bytes() + b"x")
    elif case == "new-commit":
        _git(tree, "add", "later.txt")
        _git(tree, "commit", "-m", "later", "-q")
        (tree / "otro.txt").write_text("otro", encoding="utf-8")
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert "guardar copia" in row.motivo
    assert rc == 0


def test_599a_a11_vigente_and_viva(mundo, tmp_path):
    """La custodia vigente asienta y una ejecucion nueva da VIVA."""
    thread, tree = mundo.sesion()
    (tree / "later.txt").write_text("later", encoding="utf-8")
    assert mundo.cli("--custodia", "IM-599-1") == 0
    row, rc = mundo.una()
    assert row.estado == "ASENTAR"
    assert rc == 1
    mundo.sql(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'running', 2, NULL)",
        (thread,),
    )
    row, rc = mundo.una()
    assert row.estado == "VIVA"
    assert rc == 0


@pytest.mark.parametrize(
    "codigo, puesto, minutos, filas, esperado",
    [
        ("TR-897-1", "supervisora", 15, 1, 1),
        ("TR-897-1", "coordinadora", 15, 0, 0),
        ("TR-897-1", "supervisora", 31, 1, 1),
        ("TR-897-1", "coordinadora", 31, 1, 1),
        ("IM-599-1", "coordinadora", 15, 1, 1),
        ("IM-599-1", "supervisora", 15, 0, 0),
        ("IM-599-1", "coordinadora", 31, 1, 1),
        ("IM-599-1", "supervisora", 31, 1, 1),
    ],
    ids=lambda value: str(value),
)
def test_599a_a12_puestos(codigo, puesto, minutos, filas, esperado, mundo, tmp_path):
    """Cada puesto ve su clase y lo viejo cruza ambos puestos."""
    mundo.sesion(
        codigo=codigo,
        role="triaje" if codigo.startswith("TR") else "implantacion",
        titulo=codigo,
        minutos=minutos,
    )
    if codigo.startswith("TR"):
        marker = mundo.flight / "diseno" / "tr897"
        marker.mkdir(parents=True)
        (marker / "LISTO_TR897.md").write_text("ok", encoding="utf-8")
    rows, rc = mundo.revisa(puesto=puesto)
    assert rc == esperado
    assert len(rows) == filas
    if codigo.startswith("TR") and puesto == "supervisora" and minutos == 15:
        (mundo.flight / "diseno" / "tr897" / "LISTO_TR897.md").unlink()
        rows, rc = mundo.revisa(puesto=puesto)
        assert rows[0].motivo == "sin LISTO"
        assert rc == 0


def test_599a_a12_cli_puesto(mundo, tmp_path):
    """El CLI aplica el puesto coordinadora al TR joven."""
    mundo.sesion(codigo="TR-897-1", role="triaje", titulo="TR-897-1", minutos=15)
    assert mundo.cli("--puesto", "coordinadora") == 0
    marker = mundo.flight / "diseno" / "tr897"
    marker.mkdir(parents=True)
    (marker / "LISTO_TR897.md").write_text("ok", encoding="utf-8")
    assert mundo.cli("--puesto", "coordinadora") == 0
    assert mundo.cli("--puesto", "supervisora") == 1


@pytest.mark.parametrize("minutes, expected", [(29, 0), (30, 1)], ids=["29", "30"])
def test_599a_a12_dirty_threshold(minutes, expected, mundo, tmp_path):
    """Los cambios sin commit cruzan el umbral en 30 minutos."""
    _thread, tree = mundo.sesion(minutos=minutes)
    (tree / "dirty.txt").write_text("dirty", encoding="utf-8")
    rows, rc = mundo.revisa()
    assert rows[0].estado == "ESPERA"
    assert rc == expected


def test_599a_a13b_invalid_actions(mundo, tmp_path):
    """El parser rechaza code y custodia juntos."""
    mundo.sesion()
    with pytest.raises(SystemExit) as error:
        mundo.cli("--code", "IM-599-1", "--custodia", "IM-599-1")
    assert error.value.code == 2


def test_599a_a04_im_por_cherry_pick(mundo, tmp_path):
    """Un cherry-pick propio exige recibo de integracion."""
    _thread, tree = mundo.sesion(commit=True)
    sha = _git(tree, "rev-parse", "HEAD").stdout.strip()
    mundo.commit(mundo.motor, "otro.txt", "otro")
    _git(mundo.motor, "cherry-pick", sha)
    cherry = _git(mundo.motor, "cherry", "HEAD", sha).stdout.splitlines()
    assert len(cherry) == 1
    assert cherry[0].startswith("-")
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert "sin commit propio" in row.motivo
    assert rc == 0
    (mundo.receipts / "receipt.json").write_text(
        json.dumps({"ticket": "WOT-2026-599a"}), encoding="utf-8"
    )
    row, rc = mundo.una()
    assert row.estado == "ASENTAR"
    assert "recibo de integracion" in row.motivo
    assert rc == 1


def _cierra_vp(mundo, carpeta="vp7", nombre="CIERRE_VP7.md"):
    """Before: el vuelo aun no tiene el cierre de la VP.
    During: escribe el marcador solicitado bajo el diseno del vuelo.
    After: el marcador queda disponible para la clasificacion.
    """
    destino = mundo.flight / "diseno" / carpeta
    destino.mkdir(parents=True, exist_ok=True)
    (destino / nombre).write_text("cierre\n", encoding="utf-8")


@pytest.mark.parametrize("case", ["una-de-dos", "las-dos", "avance-rapido"])
def test_599a_a04_vp(case, mundo, tmp_path):
    """VP requiere todos sus commits integrados o una antepasada."""
    _cierra_vp(mundo)
    _thread, tree = mundo.sesion(
        codigo="VP-7", titulo="VP-7 algo", fila=False, commit=False
    )
    first = mundo.commit(tree, "uno.txt", "uno")
    second = mundo.commit(tree, "dos.txt", "dos")
    if case == "avance-rapido":
        _git(mundo.motor, "merge", "--ff-only", "branch-1")
        expected, reason = "ASENTAR", "antepasada del motor"
    else:
        mundo.commit(mundo.motor, "motor.txt", "motor")
        _git(mundo.motor, "cherry-pick", first)
        if case == "las-dos":
            _git(mundo.motor, "cherry-pick", second)
            expected, reason = "ASENTAR", "todo integrado"
        else:
            expected, reason = "ESPERA", "1 commits sin integrar"
    row, rc = mundo.una()
    assert row.codigo == "VP-7"
    assert row.clase == "VP"
    assert row.estado == expected
    assert reason in row.motivo, row.motivo
    assert rc == (1 if expected == "ASENTAR" else 0)


@pytest.mark.parametrize("case", ["todo", "antepasada", "custodia"])
def test_599g_g01_vp_sin_cierre_espera(case, mundo):
    """Before: una VP tiene una entrega propia y aun no tiene cierre.
    During: prepara integracion, antepasada o custodia y clasifica la VP.
    After: sin su cierre espera; con el cierre propio se puede asentar.
    """
    _thread, tree = mundo.sesion(
        codigo="VP-7", titulo="VP-7 algo", fila=False, commit=True
    )
    propio = _git(tree, "rev-parse", "HEAD").stdout.strip()
    if case == "todo":
        mundo.commit(mundo.motor, "motor.txt", "motor")
        _git(mundo.motor, "cherry-pick", propio)
        reason = "todo integrado"
    elif case == "antepasada":
        _git(mundo.motor, "merge", "--ff-only", "branch-1")
        reason = "antepasada del motor"
    else:
        (tree / "sin-commit.txt").write_text("sin commit\n", encoding="utf-8")
        assert mundo.cli("--custodia", "VP-7") == 0
        reason = "custodia vigente"

    row, rc = mundo.una()
    assert (row.estado, rc) == ("ESPERA", 0)
    assert row.motivo == f"{reason}; sin CIERRE_VP7.md"
    assert mundo.cli("--code", "VP-7") == 1
    _cierra_vp(mundo, "vp70", "CIERRE_VP70.md")
    assert mundo.una()[0].estado == "ESPERA"
    _cierra_vp(mundo)
    row, rc = mundo.una()
    assert (row.estado, row.motivo, rc) == ("ASENTAR", reason, 1)
    assert mundo.cli("--code", "VP-7") == 0


def test_599g_g03_el_cierre_no_tapa_un_commit_sin_integrar(mundo):
    """Before: una VP conserva un commit propio no integrado.
    During: declara el cierre y vuelve a medir el arbol contra el motor.
    After: sigue en ESPERA con el motivo del commit pendiente.
    """
    _thread, _tree = mundo.sesion(
        codigo="VP-7", titulo="VP-7 algo", fila=False, commit=True
    )
    mundo.commit(mundo.motor, "motor.txt", "motor")
    _cierra_vp(mundo)
    row, rc = mundo.una()
    assert (row.estado, rc) == ("ESPERA", 0)
    assert row.motivo == "1 commits sin integrar"


def test_599a_a04_vp_con_padre_no_sale(mundo, tmp_path):
    """Un VP con padre no entra en la lista operativa."""
    mundo.sesion(
        codigo="VP-8",
        titulo="VP-8 lente",
        fila=False,
        payload_extra={"lineage": {"parentThreadId": "x"}},
    )
    rows, rc = mundo.revisa()
    assert rows == []
    assert rc == 0


@pytest.mark.parametrize("caso", ["con-variable", "sin-variable"])
def test_599a_store_por_defecto(caso, tmp_path, monkeypatch):
    """El parser usa la ruta canonica del almacen de T3."""
    if caso == "con-variable":
        esperado = tmp_path / "custom.sqlite"
        monkeypatch.setenv("T3_STATE_DB", str(esperado))
    else:
        monkeypatch.delenv("T3_STATE_DB", raising=False)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        esperado = tmp_path / ".t3" / "userdata" / "statev2.sqlite"
    valor = (
        _load()
        ._arg_parser()
        .parse_args(["--flight-dir", "x", "--motor-root", "y"])
        .store
    )
    igual = Path(valor) == esperado
    assert igual


def _599c_set_pause(mundo, code="IM-599-1", **pause):
    """Set a paused row in the isolated session registry fixture.

    Before: the fixture contains a session selected by code.
    During: replace its status and pause metadata in the temporary registry.
    After: the production reader can observe the requested paused payload.
    """
    data = json.loads((mundo.flight / "session_registry.json").read_text())
    row = next(item for item in data["sessions"] if item["code"] == code)
    row["status"] = "PAUSADA"
    row["pausa"] = pause
    (mundo.flight / "session_registry.json").write_text(
        json.dumps(data), encoding="utf-8"
    )


def test_599c_c10a_paused_rows_show_wait_and_since(mundo):
    """Show normalized wait text and the pause timestamp for two rows.

    Before: two measured sessions are prepared, one dirty and one clean.
    During: both rows are marked PAUSADA and reviewed through revisa.
    After: rc 0 returns both rows with PAUSADA and their wait/since details.
    """
    _thread_1, tree_1 = mundo.sesion(minutos=60, commit=False)
    (tree_1 / "dirty.txt").write_text("dirty", encoding="ascii")
    _thread_2, _tree_2 = mundo.sesion(codigo="IM-599-2", minutos=60, commit=True)
    _599c_set_pause(
        mundo,
        espera=" espera\n dirty wait ",
        tickets=["WOT-2026-599a"],
        desde="2026-12-26T08:00:00+01:00",
    )
    data = json.loads((mundo.flight / "session_registry.json").read_text())
    data["sessions"][1]["status"] = "PAUSADA"
    data["sessions"][1]["pausa"] = {
        "espera": "clean wait",
        "tickets": [],
        "desde": "2026-12-26T09:00:00+01:00",
    }
    (mundo.flight / "session_registry.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    rows, rc = mundo.revisa()
    assert rc == 0
    assert [row.estado for row in rows] == ["PAUSADA", "PAUSADA"]
    assert rows[0].pendiente is False
    assert rows[1].pendiente is False
    assert mundo.module.linea(rows[0]).startswith("PAUSADA IM-599-1 ")
    assert "dirty wait" in mundo.module.linea(rows[0])
    assert "2026-12-26T08:00:00+01:00" in mundo.module.linea(rows[0])
    assert mundo.module.linea(rows[1]).startswith("PAUSADA IM-599-2 ")
    assert "clean wait" in mundo.module.linea(rows[1])
    assert "2026-12-26T09:00:00+01:00" in mundo.module.linea(rows[1])


@pytest.mark.parametrize("code", ["IM-599-1", "IM-599-2"])
def test_599c_c10b_code_paused_returns_one(mundo, code, capsys):
    """Return rc 1 and print a paused row for the code filter.

    Before: IM-599-1 has an uncommitted file and IM-599-2 a clean own commit.
    During: invoke the public --code CLI path for the paused row.
    After: the command returns one and prints the PAUSADA line of that code.
    """
    dirty = code == "IM-599-1"
    _thread, tree = mundo.sesion(codigo=code, minutos=60, commit=not dirty)
    if dirty:
        (tree / "dirty.txt").write_text("dirty", encoding="ascii")
    _599c_set_pause(
        mundo, code=code, espera="ticket", tickets=[], desde="2026-12-26T08:00:00+01:00"
    )
    rc = mundo.cli("--code", code)
    output = capsys.readouterr().out
    assert rc == 1
    assert output.startswith(f"PAUSADA {code} ")


def test_599c_c10c_paused_only_own_post_even_without_minutes(mundo):
    """Filter paused rows by their own post even when minutes differ.

    Before: two IM rows are paused, one stopped 60 minutes ago and one without runs.
    During: review once as supervisora and once as coordinadora.
    After: supervisora sees none and coordinadora sees both.
    """
    mundo.sesion(codigo="IM-599-1", minutos=60)
    mundo.sesion(codigo="IM-599-2", minutos=60)
    mundo.sql(
        "DELETE FROM orchestration_v2_projection_runs WHERE thread_id = ?",
        ("thread-2",),
    )
    data = json.loads((mundo.flight / "session_registry.json").read_text())
    for row in data["sessions"]:
        row["status"] = "PAUSADA"
        row["pausa"] = {
            "espera": "x",
            "tickets": [],
            "desde": "2026-12-26T08:00:00+01:00",
        }
    (mundo.flight / "session_registry.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    supervisora, _rc = mundo.revisa(puesto="supervisora")
    coordinadora, _rc = mundo.revisa(puesto="coordinadora")
    assert supervisora == []
    assert [row.codigo for row in coordinadora] == ["IM-599-1", "IM-599-2"]
    assert coordinadora[1].minutos is None


def test_599c_c10d_child_alive_stays_viva(mundo):
    """Preserve VIVA when a paused row has a live child projection.

    Before: a paused session with a finished run has a running app-owned child.
    During: classify it through the public single-row review path.
    After: the result remains VIVA.
    """
    thread, _tree = mundo.sesion(minutos=60)
    _599c_set_pause(
        mundo, espera="child", tickets=[], desde="2026-12-26T08:00:00+01:00"
    )
    mundo.sql(
        "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, ?)",
        (thread, "child-thread", "app_owned", "running", None),
    )
    row, rc = mundo.una()
    assert row.estado == "VIVA"
    assert rc == 0


def test_599c_c10e_missing_tree_stays_no_medido(mundo):
    """Keep NO_MEDIDO when a paused row has no measurable worktree.

    Before: the session payload has no worktree path.
    During: review the row through the public CLI-backed helper.
    After: the row is NO_MEDIDO and rc 2.
    """
    mundo.sesion(minutos=60, payload_extra={"worktreePath": None})
    _599c_set_pause(mundo, espera="tree", tickets=[], desde="2026-12-26T08:00:00+01:00")
    row, rc = mundo.una()
    assert row.estado == "NO_MEDIDO" and rc == 2


@pytest.mark.parametrize(
    "pause",
    [
        {},
        {"espera": "", "tickets": [], "desde": "2026-12-26T08:00:00+01:00"},
        {"espera": 4, "tickets": [], "desde": "2026-12-26T08:00:00+01:00"},
        {"espera": "x", "tickets": "x", "desde": "2026-12-26T08:00:00+01:00"},
        {"espera": "x", "tickets": [4], "desde": "2026-12-26T08:00:00+01:00"},
        {"espera": "x", "tickets": [], "desde": 4},
    ],
    ids=["missing", "blank", "number", "tickets-text", "ticket-number", "since-number"],
)
def test_599c_c10f_bad_pause_has_wait_diagnostic(mundo, pause):
    """Diagnose malformed pause metadata without raising.

    Before: a paused row receives one malformed pause shape.
    During: classify it through the public single-row review path.
    After: the result remains PAUSADA with the missing-wait diagnostic.
    """
    mundo.sesion(minutos=60)
    _599c_set_pause(mundo, **pause)
    row, _rc = mundo.una()
    assert row.estado == "PAUSADA" and row.motivo == "sin dato de que espera"


_599D_MOTIVO = "ultima ejecucion no completada"
_599D_COPIA = "1 rutas sin commit: guardar copia; ultima ejecucion no completada"


def _599d_cortada(mundo, status="failed", minutos=31, sucia=True, **kwargs):
    """Prepara una sesion cortada para WOT-2026-599d.

    Before: ``mundo`` ofrece una sesion y un arbol git aislados.
    During: cambia el estado de la ultima ejecucion y agrega un cambio opcional.
    After: devuelve el hilo y el arbol de la sesion cortada.
    """
    thread, tree = mundo.sesion(minutos=minutos, commit=False, **kwargs)
    mundo.sql(
        "UPDATE orchestration_v2_projection_runs SET status = ? WHERE thread_id = ?",
        (status, thread),
    )
    if sucia:
        (tree / "dirty.txt").write_text("dirty", encoding="ascii")
    return thread, tree


@pytest.mark.parametrize("orden", ["--code", "--custodia"], ids=["code", "custodia"])
def test_599d_d02_sin_rellenar(orden, mundo) -> None:
    """D02 rechaza una orden sin codigo y no crea custodia.

    Before: existe una sesion cortada con cambios sin guardar.
    During: ejecuta cada orden con el literal ``<codigo>``.
    After: ambas ordenes devuelven 2 y no existe la carpeta de custodia.
    """
    _599d_cortada(mundo)
    assert mundo.cli(orden, "<codigo>") == 2
    assert (mundo.flight / "diseno" / "custodia").exists() is False


@pytest.mark.parametrize(
    "status,minutos",
    [
        (status, minutos)
        for status in ["failed", "interrupted", "cancelled", "rolled_back"]
        for minutos in [29, 30]
    ],
    ids=lambda value: str(value),
)
def test_599d_d03_plazo(status, minutos, mundo) -> None:
    """D03 aplica el plazo de treinta minutos a toda cortada terminal.

    Before: la sesion tiene el estado terminal indicado y un cambio sin commit.
    During: clasifica la lista, la orden de lista y la orden ``--code``.
    After: el motivo, minutos, pendiente y rc coinciden con el umbral exacto.
    """
    _599d_cortada(mundo, status=status, minutos=minutos)
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.motivo == _599D_COPIA
    assert row.minutos == minutos
    assert row.pendiente == (minutos == 30)
    assert rc == (1 if minutos == 30 else 0)
    assert mundo.cli() == rc
    assert mundo.cli("--code", "IM-599-1") == 1


def test_599d_d04_limpia(mundo) -> None:
    """D04 mantiene en espera una cortada cuyo arbol esta limpio.

    Before: la ultima ejecucion esta cortada hace 31 minutos y el arbol no cambia.
    During: clasifica la sesion y la consulta por ``--code``.
    After: no se pide copia y ambas rutas conservan el rc esperado.
    """
    _599d_cortada(mundo, sucia=False)
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.motivo == _599D_MOTIVO
    assert row.minutos == 31
    assert row.pendiente is False
    assert rc == 0
    assert mundo.cli("--code", "IM-599-1") == 1


def test_599d_d05_con_copia(mundo, capsys) -> None:
    """D05 hace vigente la custodia sin convertir la cortada en ASENTAR.

    Before: una sesion cortada tiene cambios y supera el plazo.
    During: crea custodia, lista, consulta por codigo y cambia el arbol.
    After: la custodia elimina la pendiente hasta que aparece otro cambio.
    """
    _thread, tree = _599d_cortada(mundo)
    capsys.readouterr()
    assert mundo.cli("--custodia", "IM-599-1") == 0
    created = capsys.readouterr().out
    assert created.startswith("ESPERA IM-599-1 ")
    assert created.endswith(
        "motivo=custodia creada; ultima ejecucion no completada; custodia vigente\n"
    )
    capsys.readouterr()
    assert mundo.cli() == 0
    listed = capsys.readouterr().out
    assert listed.startswith("ESPERA IM-599-1 ")
    capsys.readouterr()
    assert mundo.cli("--code", "IM-599-1") == 1
    coded = capsys.readouterr().out
    assert coded.startswith("ESPERA IM-599-1 ")
    assert coded.endswith("motivo=ultima ejecucion no completada; custodia vigente\n")
    row, _rc = mundo.una()
    assert row.motivo == "ultima ejecucion no completada; custodia vigente"
    (tree / "otro.txt").write_text("otro", encoding="ascii")
    capsys.readouterr()
    assert mundo.cli() == 1
    row, _rc = mundo.una()
    assert (
        row.motivo
        == "2 rutas sin commit: guardar copia; ultima ejecucion no completada"
    )


@pytest.mark.parametrize("vigente", [False, True], ids=["recien-hecha", "ya-vigente"])
def test_599d_d05_arbol_cambia_tras_la_copia(
    vigente, mundo, monkeypatch, capsys
) -> None:
    """D05 invalida la copia si el arbol cambia durante la reclasificacion.

    Before: la sesion cortada tiene un cambio, con custodia opcional ya vigente.
    During: la reclasificacion inserta un fichero intruso antes de medir.
    After: ``--custodia`` devuelve 1 con las dos rutas sin commit exactas.
    """
    _thread, tree = _599d_cortada(mundo)
    if vigente:
        capsys.readouterr()
        assert mundo.cli("--custodia", "IM-599-1") == 0
        capsys.readouterr()
    real = mundo.module._classify_one

    def intruso(item, connection, motor_root, receipt_dirs, now, flight):
        (tree / "intruso.txt").write_text("intruso", encoding="ascii")
        return real(item, connection, motor_root, receipt_dirs, now, flight)

    monkeypatch.setattr(mundo.module, "_classify_one", intruso)
    capsys.readouterr()
    assert mundo.cli("--custodia", "IM-599-1") == 1
    output = capsys.readouterr().out
    assert output == (
        "ESPERA IM-599-1 hilo=thread-1 parada=31min "
        "motivo=2 rutas sin commit: guardar copia; ultima ejecucion no completada\n"
    )


@pytest.mark.parametrize(
    "caso,esperado,code_rc,minutos",
    [
        ("cortada", "ESPERA", 1, 31),
        ("terminada-2", "ESPERA", 1, 2),
        ("terminada-31", "ASENTAR", 0, 31),
    ],
    ids=lambda value: str(value),
)
@pytest.mark.parametrize("vigente", [False, True], ids=["recien-hecha", "ya-vigente"])
def test_599d_d06_mismo_estado(
    caso, esperado, code_rc, minutos, vigente, mundo, capsys
) -> None:
    """D06 hace coincidir ``--custodia`` y ``--code`` en cada estado.

    Before: se prepara una cortada o una terminada con cambios sin commit.
    During: crea la custodia y, si procede, repite la accion ya vigente.
    After: ambas lineas comparten estado y la custodia creada solo antepone su motivo.
    """
    if caso == "cortada":
        _599d_cortada(mundo, minutos=minutos)
    else:
        _thread, tree = mundo.sesion(minutos=minutos, commit=False)
        (tree / "dirty.txt").write_text("dirty", encoding="ascii")
    capsys.readouterr()
    assert mundo.cli("--custodia", "IM-599-1") == 0
    first = capsys.readouterr().out
    if vigente:
        capsys.readouterr()
        assert mundo.cli("--custodia", "IM-599-1") == 0
        first = capsys.readouterr().out
    capsys.readouterr()
    assert mundo.cli("--code", "IM-599-1") == code_rc
    second = capsys.readouterr().out
    assert first.split()[0] == esperado
    assert second.split()[0] == esperado
    if vigente:
        assert first == second
    else:
        assert first == second.replace("motivo=", "motivo=custodia creada; ", 1)


def test_599d_d06_pausada(mundo, capsys) -> None:
    """D06 conserva PAUSADA al crear custodia sobre una cortada.

    Before: la cortada sucia esta pausada con espera y fecha validas.
    During: ejecuta custodia y consulta la misma sesion por codigo.
    After: ambas rutas devuelven PAUSADA con sus rc respectivos.
    """
    _599d_cortada(mundo)
    _599c_set_pause(
        mundo, espera="ticket", tickets=[], desde="2026-12-26T08:00:00+01:00"
    )
    capsys.readouterr()
    assert mundo.cli("--custodia", "IM-599-1") == 0
    first = capsys.readouterr().out
    capsys.readouterr()
    assert mundo.cli("--code", "IM-599-1") == 1
    second = capsys.readouterr().out
    assert first.split()[0] == "PAUSADA"
    assert second.split()[0] == "PAUSADA"


@pytest.mark.parametrize("completed_at", [None, "no-es-fecha"], ids=["null", "texto"])
def test_599d_d07_sin_fecha(completed_at, mundo) -> None:
    """D07 conserva la salida de espera cuando falta la fecha de fin.

    Before: una cortada sucia tiene ``completed_at`` nulo o ilegible.
    During: clasifica la fila y la consulta con ``--code``.
    After: no mide minutos ni marca pendiente y devuelve rc 0 en lista.
    """
    thread, _tree = _599d_cortada(mundo)
    mundo.sql(
        "UPDATE orchestration_v2_projection_runs SET completed_at = ? WHERE thread_id = ?",
        (completed_at, thread),
    )
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.motivo == _599D_MOTIVO
    assert row.minutos is None
    assert row.pendiente is False
    assert rc == 0
    assert mundo.cli("--code", "IM-599-1") == 1


def test_599d_d07_sin_medir(mundo) -> None:
    """D07 distingue un arbol apuntado que ya no existe.

    Before: una cortada apunta a un worktree que se elimina por completo.
    During: comprueba la ausencia y clasifica la sesion.
    After: devuelve NO_MEDIDO, diagnostico de arbol y rc 2 en ambas rutas.
    """
    _thread, tree = _599d_cortada(mundo)
    shutil.rmtree(tree)
    assert tree.exists() is False
    row, rc = mundo.una()
    assert row.estado == "NO_MEDIDO"
    assert row.motivo == "arbol no medido"
    assert row.minutos == 31
    assert rc == 2
    assert mundo.cli("--code", "IM-599-1") == 2


def test_599d_d07_sin_arbol_apuntado(mundo) -> None:
    """D07 deja en espera una cortada sin worktree apuntado.

    Before: el payload de la sesion no contiene ruta de arbol.
    During: clasifica la ejecucion cortada de 31 minutos.
    After: devuelve ESPERA sin motivo de copia y rc 0.
    """
    _599d_cortada(mundo, payload_extra={"worktreePath": None})
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.motivo == _599D_MOTIVO
    assert row.minutos == 31
    assert row.pendiente is False
    assert rc == 0
    assert mundo.cli("--code", "IM-599-1") == 1


@pytest.mark.parametrize("minutos", [9, 10], ids=["nueve", "diez"])
def test_599d_d08_recien_cortada(minutos, mundo) -> None:
    """D08 no solicita custodia antes de los diez minutos.

    Before: una cortada sucia tiene nueve o diez minutos de antiguedad.
    During: clasifica la lista y consulta sus campos exactos.
    After: ambas son ESPERA sin pendiente, con copia solo a los diez minutos.
    """
    _599d_cortada(mundo, minutos=minutos)
    row, rc = mundo.una()
    assert row.estado == "ESPERA"
    assert row.motivo == (_599D_MOTIVO if minutos == 9 else _599D_COPIA)
    assert row.minutos == minutos
    assert row.pendiente is False
    assert rc == 0


@pytest.mark.parametrize("minutos", [31, 5], ids=["treinta-y-uno", "cinco"])
def test_599d_d09_pausada(minutos, mundo) -> None:
    """D09 mantiene PAUSADA aunque la cortada tenga cambios.

    Before: una cortada sucia se pausa con metadata valida.
    During: clasifica la sesion a los dos tiempos indicados.
    After: devuelve PAUSADA no pendiente con el motivo canonico de pausa.
    """
    _599d_cortada(mundo, minutos=minutos)
    _599c_set_pause(
        mundo, espera="ticket", tickets=[], desde="2026-12-26T08:00:00+01:00"
    )
    row, rc = mundo.una()
    assert row.estado == "PAUSADA"
    assert row.pendiente is False
    assert rc == 0
    assert row.motivo == "espera ticket; desde 2026-12-26T08:00:00+01:00"


def test_599d_d09_pausada_sin_arbol(mundo) -> None:
    """D09 prioriza NO_MEDIDO si la pausa pierde su arbol.

    Before: una cortada pausada apunta a un worktree que se elimina.
    During: borra el arbol y clasifica la sesion pausada.
    After: devuelve NO_MEDIDO, arbol no medido y rc 2.
    """
    _thread, tree = _599d_cortada(mundo)
    _599c_set_pause(
        mundo, espera="ticket", tickets=[], desde="2026-12-26T08:00:00+01:00"
    )
    shutil.rmtree(tree)
    assert tree.exists() is False
    row, rc = mundo.una()
    assert row.estado == "NO_MEDIDO"
    assert row.motivo == "arbol no medido"
    assert rc == 2
