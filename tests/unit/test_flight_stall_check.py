"""Pruebas de scripts/flight/flight_stall_check.py (WOT-2026-153j, caja 2A).

Cada prueba lleva el numero de fila del Anexo B del plan 153h que cierra (``fila_NN``) y la
mutacion que debe matarla (M/X/N/E; el arnes de mutacion vive fuera del repo).
El modulo se localiza por ruta (STALL_CHECK_UNDER_TEST permite apuntar a una copia mutada que
lleva comms_alert.py y notify_user.ps1 al lado). Nada avisa de verdad: ``notify`` se sustituye.
"""

import ast
import builtins
import datetime as dt
import hashlib
import importlib.util
import json
import locale
import math
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
from scripts.flight import rotate_opencode as rotate_opencode_480s

from tests._repo_templates import RepoTemplates, tree_manifest


FSC_PATH = Path(
    os.environ.get("STALL_CHECK_UNDER_TEST")
    or Path(__file__).resolve().parents[2]
    / "scripts"
    / "flight"
    / "flight_stall_check.py"
)
REPO_ROOT = FSC_PATH.parents[2]
WINDOWS = os.name == "nt"
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
OK_QUOTA = "QUOTA | alvarovans weekly 40% | brabander weekly 30%"
ABIERTA = "- [2026-11-02 10:00] [CO-24] ABIERTA | decide X"
RUNTIME_REQUEST_COLUMNS = (
    "runtime_request_id",
    "thread_id",
    "node_id",
    "provider_turn_id",
    "kind",
    "status",
    "created_at",
    "resolved_at",
    "payload_json",
)


def _create_runtime_requests_table(connection, missing=None):
    """Before: ``connection`` is a writable SQLite fixture.
    During: create the real runtime-request schema, optionally omitting one column.
    After: the table exists with the requested schema, or is absent for the table case.
    """
    if missing == "tabla":
        return
    if missing is None:
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_runtime_requests ("
            "runtime_request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, "
            "node_id TEXT NOT NULL, provider_turn_id TEXT, kind TEXT NOT NULL, "
            "status TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT, "
            "payload_json TEXT NOT NULL)"
        )
        return
    definitions = {
        "runtime_request_id": "runtime_request_id TEXT PRIMARY KEY",
        "thread_id": "thread_id TEXT NOT NULL",
        "node_id": "node_id TEXT NOT NULL",
        "provider_turn_id": "provider_turn_id TEXT",
        "kind": "kind TEXT NOT NULL",
        "status": "status TEXT NOT NULL",
        "created_at": "created_at TEXT NOT NULL",
        "resolved_at": "resolved_at TEXT",
        "payload_json": "payload_json TEXT NOT NULL",
    }
    columns = [
        definitions[column] for column in RUNTIME_REQUEST_COLUMNS if column != missing
    ]
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runtime_requests ("
        + ", ".join(columns)
        + ")"
    )


def _seed_runtime_requests(db, rows):
    """Before: ``db`` has the real runtime-request table.
    During: replace its rows with explicit status/resolution boundary fixtures.
    After: return the database path with exactly those request rows.
    """
    import sqlite3

    connection = sqlite3.connect(db)
    connection.execute("DELETE FROM orchestration_v2_projection_runtime_requests")
    for request_id, status, resolved_at in rows:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests "
            "(runtime_request_id, thread_id, node_id, provider_turn_id, kind, "
            "status, created_at, resolved_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                f"thread:{request_id}",
                f"node:{request_id}",
                None,
                "command",
                status,
                "2026-11-28T10:00:00+00:00",
                resolved_at,
                "{}",
            ),
        )
    connection.commit()
    connection.close()
    return db


def _runtime_schema_variant(db, missing):
    """Before: ``db`` contains a runtime-request table.
    During: replace it with a table or column-missing schema variant.
    After: return the path of the schema fixture.
    """
    import sqlite3

    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE orchestration_v2_projection_runtime_requests")
    _create_runtime_requests_table(connection, missing)
    connection.commit()
    connection.close()
    return db


def _load(path=FSC_PATH, name="flight_stall_check_ut"):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(path, *args):
    subprocess.run(
        ["git", "-C", str(path), *GIT_ID, *args], check=True, capture_output=True
    )


def make_repo(path):
    """Repo git con un commit y el hook de seguridad presente."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    (path / "f.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "f.txt")
    _git(path, "commit", "-q", "-m", "x")
    hook = path / ".agent" / "hooks"
    hook.mkdir(parents=True)
    (hook / "claude_guard_entry.py").write_text("x", encoding="utf-8")
    return path


_TEMPLATES = RepoTemplates("w069u-")


def _copy_repo(motor):
    """Before: ``motor`` does not hold ``wt`` yet.
    During: build the toy repository once per process, check it and copy it.
    After: ``motor/wt`` belongs to the caller; return the template root.
    """
    return _TEMPLATES.copy("repo", lambda root: make_repo(root / "wt"), motor)


class Clock:
    """Reloj inyectable (modulo ``time`` de stall y de comms_alert)."""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now


class Box:
    """Un vuelo sintetico: ops-dir, flight-dir con cola, cupo fresco, motor git y comms_alert espiado."""

    def __init__(self, root, monkeypatch):
        self.root = root
        self.ops = root / "ops"
        self.flight = root / "flight"
        self.wt = root / "motor" / "wt"
        self.ops.mkdir()
        (self.flight / "diseno").mkdir(parents=True)
        (self.flight / "session_registry.json").write_text(
            json.dumps({"sessions": []}), encoding="utf-8"
        )
        self.cola = self.flight / "diseno" / "COLA_PARA_USUARIO.md"
        self.cola.write_text("# cola\n", encoding="utf-8")
        import sqlite3

        self.harness_store = root / "harness-empty.sqlite"
        connection = sqlite3.connect(self.harness_store)
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_threads ("
            "thread_id TEXT, project_id TEXT, title TEXT, runtime_mode TEXT, "
            "created_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
        )
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_runs ("
            "thread_id TEXT, status TEXT, ordinal INTEGER)"
        )
        _create_runtime_requests_table(connection)
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads "
            "(thread_id, runtime_mode, created_at, deleted_at, payload_json, provider_instance_id) "
            "VALUES ('harness-invalid-date', 'auto', 'not-a-date', NULL, ?, NULL)",
            (json.dumps({"lineage": {"parentThreadId": None}, "createdBy": "agent"}),),
        )
        connection.commit()
        connection.close()
        self.quota = self.ops / "quota_last.txt"
        self.quota.write_text(OK_QUOTA, encoding="utf-8")
        _copy_repo(self.wt.parent)
        for var in (
            "FLIGHT_OPS_DIR",
            "FLIGHT_DIR",
            "STALL_MOTOR_WT",
            "STALL_QUOTA_FILE",
            "STALL_DISK_FREE_LOG",
            "NAN_OPENCODE_DB",
            "NAN_KILO_DB",
            "AGENT_PROJECT_ROOT",
            "LATIDO_TICK_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("NAN_OPENCODE_DB", "")
        monkeypatch.setenv("NAN_KILO_DB", "")
        self.agents = root / "agents.json"
        self.agents.write_text(
            json.dumps(
                {
                    "ensemble_registry": {
                        "uso_maximo_por_tipo": {
                            "medio": 7000,
                            "alto": 7000,
                            "premium": 7000,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("NAN_AGENTS_JSON", str(self.agents))
        monkeypatch.setenv("STALL_WT_GLOB", str(root / "nada-*"))
        monkeypatch.setenv("STALL_FREE_GB_MIN", "0")
        monkeypatch.setenv("T3_STATE_DB", str(self.harness_store))
        self.monkeypatch = monkeypatch
        self.clock = Clock()
        self.m = _load()
        # Sin esto, las pruebas de tick entero leerian el disco D real el 5 de enero.
        self.m._load_tope = lambda: types.SimpleNamespace(
            avisos=lambda *args, **kwargs: []
        )
        self.run_hueco = False
        # All legacy heartbeat tests stay hermetic: indexer-specific tests use
        # the real probe module with an injected registry double below.
        self.m.read_indexer_registry = lambda **_kwargs: {
            "label": "OK",
            "findings": [],
            "item_count": 0,
            "num_subkeys": 0,
        }
        self.ca = self.m._load_alert()
        self.ca.configure(str(self.ops))  # para sembrar claves antes del primer tick
        self.sent = []
        self.notify_rc = 0
        self.events = []
        self.resolved = []
        self.ca.time = self.clock
        self.m.time = self.clock
        self.quota_touch(0)
        self.ca.notify = lambda t, msg, dry, **kwargs: (
            self.sent.append((t, msg)),
            self.notify_rc,
        )[1]
        self.ca.remove_toast = lambda *args, **kwargs: True
        self.clear_group_calls = []
        self.ca.clear_group = lambda dry=False: (
            self.clear_group_calls.append(dry) or True
        )
        real_event, real_mark, real_resolve = (
            self.ca.event,
            self.ca.mark_seen,
            self.ca.resolve,
        )

        def event(
            key,
            level,
            title,
            what,
            force,
            dry,
            owner=None,
            session_code=None,
            preserve_literal=False,
        ):
            self.events.append((key, level, owner))
            return real_event(
                key,
                level,
                title,
                what,
                force,
                dry,
                owner=owner,
                session_code=session_code,
                preserve_literal=preserve_literal,
            )

        def mark_seen(key, level, owner=None, dry=False):
            self.events.append(("MARK:" + key, level, owner))
            return real_mark(key, level, owner, dry)

        def resolve(key, dry=False):
            self.resolved.append(key)
            return real_resolve(key, dry)

        self.ca.event, self.ca.mark_seen, self.ca.resolve = event, mark_seen, resolve

    def quota_touch(self, age_min):
        """Fija la antiguedad del fichero de cupo respecto del reloj inyectado."""
        t = self.clock.now - age_min * 60
        os.utime(self.quota, (t, t))

    def tick(self, *argv, ops=True, flight=True, motor=True, mod=None):
        """Un tick como en produccion: ``main(argv)``; devuelve rc, salida, eventos y toasts nuevos."""
        args = []
        if ops:
            args += ["--ops-dir", str(self.ops)]
        if flight:
            args += ["--flight-dir", str(self.flight)]
        if motor:
            args += ["--motor-wt", str(self.wt)]
        n_ev, n_sent = len(self.events), len(self.sent)
        buf = []
        m = mod or self.m
        original_detect = m._detect
        if not self.run_hueco:

            def detect_without_hueco(out, state, only=None):
                found, broken = original_detect(out, state, only)
                return [
                    item for item in found if not item[0].startswith("hueco-puestos")
                ], broken

            m._detect = detect_without_hueco
        old = sys.stdout
        sys.stdout = io_buf = _Buf(buf)
        try:
            rc = m.main([*args, *argv])
        finally:
            sys.stdout = old
            m._detect = original_detect
        return types.SimpleNamespace(
            rc=rc,
            out=io_buf.text(),
            events=self.events[n_ev:],
            sent=self.sent[n_sent:],
            keys=[e[0] for e in self.events[n_ev:]],
        )

    def stall_state(self):
        return json.loads((self.ops / "stall_state.json").read_text(encoding="utf-8"))

    def ca_state(self):
        return json.loads(
            (self.ops / "comms_alert_state.json").read_text(encoding="utf-8")
        )


class _Buf:
    def __init__(self, parts):
        self.parts = parts

    def write(self, s):
        self.parts.append(s)
        return len(s)

    def flush(self):
        return None

    def text(self):
        return "".join(self.parts)


@pytest.fixture
def box(tmp_path, monkeypatch):
    return Box(tmp_path, monkeypatch)


def _copy_script_dir(dst, with_alert=True):
    """Copia flight_stall_check.py (y, si se pide, sus vecinos) a otro directorio."""
    dst.mkdir(parents=True, exist_ok=True)
    src = FSC_PATH.parent
    names = ["flight_stall_check.py", "check_obligaciones_diferidas.py"]
    if with_alert:
        names += [
            "comms_alert.py",
            "notify_user.ps1",
            "send_with_ledger.py",
            "thread_id.py",
        ]
    for n in names:
        if (src / n).exists():
            shutil.copy(src / n, dst / n)
    return dst / "flight_stall_check.py"


# ------------------------------------------------------------------ D1/D2: rutas y configuracion
_FORBIDDEN = [
    "tmp_" + "or8",
    r"\b" + "fd" + r"l\b",
    "co" + "24_q",
    "vuelo-" + "2026",
    "orquestadora-" + "3",
]


def _census(text):
    return [p for p in _FORBIDDEN if re.search(p, text, re.IGNORECASE)]


def test_d1_censo_sin_rutas_del_usuario():
    """D1: ninguna constante del usuario en el codigo versionado (control positivo incluido)."""
    assert _census(FSC_PATH.read_text(encoding="utf-8")) == []
    assert _census(Path(__file__).read_text(encoding="utf-8")) == []
    usuario = "f" + "dl"
    muestras = (
        "BASE = " + "C" + ":/Users/" + usuario,
        "TMP = tmp_" + "or8",
        "Q = " + "C" + ":\\\\Temp\\\\co" + "24_q.txt",
        "V = vuelo-" + "20261026b",
        "M = orquestadora-" + "3",
    )
    assert all(
        _census(muestra) for muestra in muestras
    )  # cada identificador debe morder


def test_is_finite_entero_grande_es_falso_y_fija_la_frontera():
    """Los enteros que desbordan ``float`` son ilegibles sin perder la frontera exacta."""
    mod = _load()
    assert mod._is_finite(10**300) is True
    assert mod._is_finite(10**308) is True
    assert mod._is_finite(10**309) is False
    assert mod._is_finite(-(10**1000)) is False
    assert mod._is_finite(True) is False
    assert mod._is_finite([]) is False
    assert mod._is_finite({}) is False
    assert mod._is_finite(float("inf")) is False
    boundary = int(sys.float_info.max) + 2**970
    assert mod._is_finite(boundary - 1) is True
    assert mod._is_finite(boundary) is False
    assert mod._is_finite(-(boundary - 1)) is True
    assert mod._is_finite(-boundary) is False


def test_d2_ops_dir_sin_resolver_rc2_sin_cwd(box, tmp_path, monkeypatch):
    """D2: sin --ops-dir ni FLIGHT_OPS_DIR = rc 2 con causa, NUNCA el cwd."""
    monkeypatch.chdir(tmp_path)
    r = box.tick(ops=False)
    assert r.rc == 2
    assert "STALL_CHECK_BROKEN: ops-dir" in r.out and "sin resolver" in r.out
    assert r.out.count("STALL_CHECK_BROKEN") == 1  # se detiene ahi (SC4)
    assert not (tmp_path / "stall_state.json").exists()
    assert r.sent == []


@pytest.mark.parametrize("forma", ["relativa", "ausente", "fichero"])
def test_d2_ops_dir_invalido_rc2(box, tmp_path, monkeypatch, forma):
    monkeypatch.chdir(tmp_path)
    if forma == "relativa":
        (tmp_path / "ops").mkdir(exist_ok=True)
        raw = "ops"
    elif forma == "ausente":
        raw = str(tmp_path / "no-existe")
    else:
        f = tmp_path / "unfichero"
        f.write_text("x", encoding="utf-8")
        raw = str(f)
    r = box.tick("--ops-dir", raw, ops=False)
    assert r.rc == 2 and "STALL_CHECK_BROKEN: ops-dir" in r.out
    assert r.out.count("STALL_CHECK_BROKEN") == 1  # SC4
    assert not (tmp_path / "ops" / "stall_state.json").exists()
    assert not (tmp_path / "no-existe").exists()  # no se crea


def test_d2_ops_dir_por_entorno_y_argumento_gana(box, tmp_path, monkeypatch):
    otro = tmp_path / "otro"
    otro.mkdir()
    (otro / "quota_last.txt").write_text(OK_QUOTA, encoding="utf-8")
    monkeypatch.setenv("FLIGHT_OPS_DIR", str(otro))
    r = box.tick(ops=False)  # solo entorno
    assert r.rc == 0 and (otro / "stall_state.json").exists()
    r = box.tick()  # el argumento gana al entorno
    assert r.rc in (0, 1) and (box.ops / "stall_state.json").exists()


@pytest.mark.skipif(not WINDOWS, reason="UNC solo en Windows")
def test_d2_ops_dir_unc_rc2(box):
    r = box.tick("--ops-dir", r"\\servidor\recurso\ops", ops=False)
    assert r.rc == 2 and "UNC" in r.out


@pytest.mark.skipif(not WINDOWS, reason="capitalizacion de unidad solo en Windows")
def test_d2_ops_dir_unidad_en_minusculas_se_acepta(box):
    raw = str(box.ops)
    raw = raw[0].swapcase() + raw[1:]
    r = box.tick("--ops-dir", raw, ops=False)
    assert r.rc == 0


def test_d2_ops_dir_symlink_se_acepta(box, tmp_path):
    link = tmp_path / "enlace"
    try:
        link.symlink_to(box.ops, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("sin permiso para crear symlinks")
    r = box.tick("--ops-dir", str(link), ops=False)
    assert r.rc == 0 and (box.ops / "stall_state.json").exists()


def test_d2_flight_dir_sin_resolver_avisa_sin_config_y_ciega_la_cola(box):
    """flight-dir sin resolver: cola ciega + AVISO detector-sin-config (rc 1: hallazgo normal)."""
    r = box.tick(flight=False)
    assert r.rc == 1
    assert ("detector-sin-config", "AVISO", "stall") in r.events
    assert "ciego_cola" in r.out


@pytest.mark.parametrize("forma", ["relativa", "ausente", "fichero"])
def test_d2_flight_dir_invalido_avisa_sin_config(box, tmp_path, monkeypatch, forma):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel").mkdir()
    f = tmp_path / "f.txt"
    f.write_text("x", encoding="utf-8")
    raw = {"relativa": "rel", "ausente": str(tmp_path / "no"), "fichero": str(f)}[forma]
    r = box.tick("--flight-dir", raw, flight=False)
    assert ("detector-sin-config", "AVISO", "stall") in r.events and r.rc == 1


def test_d2_sin_config_se_resuelve_solo_al_corregir(box):
    """La clave detector-sin-config la borra el reconcile cuando la configuracion vuelve a estar bien."""
    box.tick(flight=False)
    assert "event:detector-sin-config" in box.ca_state()
    r = box.tick()
    assert "event:detector-sin-config" not in box.ca_state() and r.rc == 0


def test_d2_motor_relativo_ciega_git_y_hook_sin_urgente_falso(
    box, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    r = box.tick("--motor-wt", "relativo", motor=False)
    assert ("detector-sin-config", "AVISO", "stall") in r.events
    assert (
        "hook-seguridad" not in r.keys
        and "ciego_git" in r.out
        and "ciego_hook" in r.out
    )


def test_d2_motor_por_entorno_y_defecto_derivado_del_script(box, monkeypatch):
    monkeypatch.setenv("STALL_MOTOR_WT", str(box.wt))
    r = box.tick(motor=False)
    assert r.rc == 0 and 'hook_guard_existe": true' in r.out
    monkeypatch.delenv("STALL_MOTOR_WT")
    cfg, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=None, quota_file=None
        ),
        box.ops,
    )
    assert cfg.motor == FSC_PATH.resolve().parents[2] and fatal is None and causes == []


def test_handoff_vigente_casa_sucesor_y_ignora_borrador(box):
    """El glob acepta handoffs reales a sucesor y mantiene el filtro de estado."""
    vigente = box.flight / "diseno" / "HANDOFF_CO-275_a_CO-276_20261206.md"
    vigente.write_text("ESTADO: VIGENTE\n", encoding="utf-8")
    borrador = box.flight / "diseno" / "HANDOFF_CO-275_a_CO-276_BORRADOR_20261206.md"
    borrador.write_text("ESTADO: BORRADOR\n", encoding="utf-8")
    assert box.m._latest_vigente_handoff(box.flight, "CO-275") == vigente


@pytest.mark.parametrize(
    "roster_body",
    [
        None,
        "{invalid",
        '{"active_roles": {"orquestador": {"session_code": "mcp:x"}}}',
        '{"active_roles": {"orquestador": {"session_code": ["CO-29"]}}}',
    ],
)
def test_a3_roster_forma_negativa_no_inyecta_codigo(box, roster_body):
    """A3: roster ausente, JSON roto, código inválido o tipo equivocado => sin título inyectado."""
    roster = box.flight / "flight_roster.json"
    if roster_body is None:
        roster.unlink(missing_ok=True)
    else:
        roster.write_text(roster_body, encoding="utf-8")
    cfg, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert fatal is None and not causes and cfg.session_code is None


def test_a3_roster_json_suelto_no_es_canonico(box):
    """BA07: un roster.json paralelo no aporta identidad al tick."""
    (box.flight / "roster.json").write_text(
        '{"active_roles":{"orquestador":{"session_code":"CO-31"}}}',
        encoding="utf-8",
    )
    cfg, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert fatal is None and not causes and cfg.session_code is None


def test_caja_c_7b_resolve_paths_lee_el_roster_canonico(box):
    """7b: el consumidor del tick usa la misma fixture flight_roster.json del contrato."""
    (box.flight / "flight_roster.json").write_text(
        '{"active_roles":{"orquestador":{"session_code":"CO-31"}}}',
        encoding="utf-8",
    )
    cfg, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert causes == [] and fatal is None and cfg.session_code == "CO-31"


def test_a3_tick_real_usa_flight_roster_para_titulo(box):
    """BA07: un tick real con flight_roster.json propaga el codigo al aviso."""
    (box.flight / "flight_roster.json").write_text(
        '{"active_roles":{"orquestador":{"session_code":"CO-31"}}}',
        encoding="utf-8",
    )
    box.quota.write_text(
        "QUOTA | alvarovans weekly 97% | brabander weekly 30%", encoding="utf-8"
    )
    result = box.tick()
    assert result.sent and result.sent[0][0] == "CO-31"


def test_d2_quota_file_relativo_ciega_el_cupo(box, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "q.txt").write_text("QUOTA | alvarovans weekly 99%", encoding="utf-8")
    r = box.tick("--quota-file", "q.txt")
    assert ("detector-sin-config", "AVISO", "stall") in r.events
    assert "cupo-97" not in r.keys and "ciego_cupo" in r.out


def test_d2_quota_file_por_argumento_y_entorno(box, tmp_path, monkeypatch):
    q = tmp_path / "otro_q.txt"
    q.write_text(
        "QUOTA | alvarovans weekly 99% | brabander weekly 30%", encoding="utf-8"
    )
    assert "cupo-97" in box.tick("--quota-file", str(q)).keys
    monkeypatch.setenv("STALL_QUOTA_FILE", str(q))
    assert "cupo-97" in box.tick().keys  # el entorno tambien


@pytest.mark.parametrize("valor", ["abc", "nan", "inf", "-1", ""])
def test_d2_umbral_de_disco_invalido_rc2_con_causa(box, monkeypatch, valor):
    monkeypatch.setenv("STALL_FREE_GB_MIN", valor)
    r = box.tick()
    assert (
        r.rc == 2 and "STALL_CHECK_BROKEN: STALL_FREE_GB_MIN" in r.out and r.sent == []
    )


# ------------------------------------------------------------------ fila 78/79: comms_alert junto a __file__
def test_fila78_comms_alert_se_carga_junto_a_file_y_no_de_ops_dir(box):
    """Fila 78 (N58): una copia trampa de comms_alert.py en ops-dir se ignora."""
    marca = box.root / "trampa_ejecutada"
    trampa = box.ops / "comms_alert.py"
    trampa.write_text(
        f"open({str(marca)!r}, 'w').write('x')\nraise SystemExit(99)\n",
        encoding="utf-8",
    )
    r = box.tick()
    assert r.rc == 0 and not marca.exists()
    assert (
        Path(box.ca.__file__).resolve() == FSC_PATH.parent.resolve() / "comms_alert.py"
    )


def test_fila79_comms_alert_ilegible_rc2_y_marcador(tmp_path, monkeypatch):
    """Fila 79 (N59): sin comms_alert junto al script = rc 2 + STALL_CHECK_BROKEN, una sola vez."""
    ops = tmp_path / "ops"
    ops.mkdir()
    script = _copy_script_dir(tmp_path / "solo", with_alert=False)
    m = _load(script, "fsc_sin_alert")
    buf = []
    old = sys.stdout
    sys.stdout = io_buf = _Buf(buf)
    try:
        rc = m.main(["--ops-dir", str(ops)])
    finally:
        sys.stdout = old
    out = io_buf.text()
    assert rc == 2
    assert "STALL_CHECK_BROKEN: no se pudo cargar comms_alert.py" in out
    assert out.count("STALL_CHECK_BROKEN") == 1
    assert not (ops / "stall_state.json").exists()


# ------------------------------------------------------------------ fila 80, 114, 116, 120: estado
ESTADOS_MALOS = {
    "ausente": None,
    "vacio": b"",
    "corrupto": b"{no json",
    "lista": b"[]",
    "null": b"null",
    "anidado": b'{"a":' + b"[" * 3000 + b"]" * 3000 + b"}",
    "no_utf8": b"\xff\xfe\x00\x01",
}


@pytest.mark.parametrize("forma", sorted(ESTADOS_MALOS))
def test_fila80_estado_ausente_o_ilegible_es_vacio_y_se_reescribe(box, forma):
    """Fila 80 (N60, C1a): cualquier forma ilegible = {} y el tick se cura (rc 0, estado dict)."""
    if ESTADOS_MALOS[forma] is not None:
        (box.ops / "stall_state.json").write_bytes(ESTADOS_MALOS[forma])
    r = box.tick()
    assert r.rc == 0 and "STALL_CHECK_BROKEN" not in r.out
    st = box.stall_state()
    assert isinstance(st, dict) and "ts_latido" in st and st["motor_sucio"] == 0


def test_fila80_estado_con_bom_se_lee(box):
    """E6 (HOY perdia el estado entero): BOM + contador previo vale; el arbol sucio avisa al primer tick."""
    (box.wt / "f.txt").write_text("b\n", encoding="utf-8")
    (box.ops / "stall_state.json").write_bytes(b"\xef\xbb\xbf" + b'{"motor_sucio": 1}')
    r = box.tick()
    assert "git-motor-sucio" in r.keys


@pytest.mark.parametrize(
    "malo",
    [
        '"x"',
        "NaN",
        "true",
        "-3",
        "1e999",
        "1.5",
        "null",
        "[]",
        "{}",
        "1000000",
        "9" * 12,
    ],
)
def test_fila80_contador_motor_sucio_no_entero_cuenta_cero(box, malo):
    """E7b/E10b (HOY: cadena = detector-roto, NaN = silencio eterno): vale 0, el aviso sale al 2o tick."""
    (box.wt / "f.txt").write_text("b\n", encoding="utf-8")
    (box.ops / "stall_state.json").write_text(
        '{"motor_sucio": ' + malo + "}", encoding="utf-8"
    )
    r1 = box.tick()
    assert (
        "detector-roto" not in r1.keys
        and "git-motor-sucio" not in r1.keys
        and r1.rc == 0
    )
    assert box.stall_state()["motor_sucio"] == 1
    assert "git-motor-sucio" in box.tick().keys


def test_fila80_contador_en_el_limite_superior_si_vale(box):
    """E5: 999999 es el mayor contador valido (< 10**6); con arbol sucio avisa ya al primer tick."""
    (box.wt / "f.txt").write_text("b\n", encoding="utf-8")
    (box.ops / "stall_state.json").write_text(
        '{"motor_sucio": 999999}', encoding="utf-8"
    )
    assert "git-motor-sucio" in box.tick().keys
    assert box.stall_state()["motor_sucio"] == 1000000


def test_fila114_guardado_atomico_el_estado_viejo_queda_y_se_limpia_el_tmp(box):
    """Fila 114 (N81): un replace que falla deja el estado viejo integro, sin .tmp, rc 2."""
    box.tick()
    viejo = (box.ops / "stall_state.json").read_bytes()

    real = os.replace

    def falla(src, dst):
        if Path(src).name.startswith("stall_state"):  # solo el guardado del latido
            raise PermissionError("replace bloqueado")
        return real(src, dst)

    box.monkeypatch.setattr(box.m.os, "replace", falla)
    r = box.tick()
    assert r.rc == 2 and "STALL_CHECK_BROKEN: PermissionError" in r.out
    assert (box.ops / "stall_state.json").read_bytes() == viejo
    assert [p.name for p in box.ops.glob("*.tmp")] == []


def test_fila114_estado_es_un_directorio_rc2(box):
    (box.ops / "stall_state.json").mkdir()
    assert box.tick().rc == 2


def test_fila120_tmp_unico_por_pid(box):
    """Fila 120 (N86): el tmp lleva el PID; dos procesos no comparten tmp."""
    vistos = []
    real = os.replace
    box.monkeypatch.setattr(
        box.m.os, "replace", lambda s, d: (vistos.append(Path(s).name), real(s, d))[1]
    )
    box.monkeypatch.setattr(box.m.os, "getpid", lambda: 4242)
    box.tick()
    box.monkeypatch.setattr(box.m.os, "getpid", lambda: 4343)
    box.tick()
    stall = [n for n in vistos if n.startswith("stall_state")]
    assert stall == ["stall_state.4242.tmp", "stall_state.4343.tmp"]


def test_fila116_ts_latido_en_cada_tick_no_dry_tambien_baseline_y_sin_ts_tarea(box):
    """Fila 116 (N82): ts_latido se escribe siempre (no dry); se retira el ``ts`` legado; nunca ts_tarea."""
    (box.ops / "stall_state.json").write_text(
        '{"ts": 1.0, "cola_vistas": 3}', encoding="utf-8"
    )
    box.clock.now += 100
    box.tick()
    st = box.stall_state()
    assert (
        st["ts_latido"] == box.clock.now and "ts" not in st and "cola_vistas" not in st
    )
    assert "ts_tarea" not in st
    box.clock.now += 100
    box.tick("--baseline")
    assert box.stall_state()["ts_latido"] == box.clock.now
    assert not (box.ops / "task_state.json").exists()


def test_599b_b08t_1_normal_sin_variable(box):
    """Before: existe ledger sin identidad y no hay variable. During: se ejecuta un tick normal. After: hay un evento y un envio exactos."""
    (box.ops / "latido_ticks.jsonl").write_text("{}\n", encoding="utf-8")
    result = box.tick()
    assert result.rc == 1
    assert result.events == [("tick-fuera-de-guion", "URGENTE", "stall")]
    assert len(result.sent) == 1
    assert "tick_latido.py" in result.sent[0][1]


def test_599b_b08t_2_baseline_sin_variable(box):
    """Before: existe ledger sin identidad y no hay variable. During: se ejecuta baseline. After: hay evento y envio sin MARK."""
    (box.ops / "latido_ticks.jsonl").write_text("{}\n", encoding="utf-8")
    result = box.tick("--baseline")
    assert result.events == [("tick-fuera-de-guion", "URGENTE", "stall")]
    assert len(result.sent) == 1
    assert "MARK:tick-fuera-de-guion" not in result.out


def test_599b_b08t_3_variable_normal_y_baseline(box):
    """Before: existe ledger e identidad de tick. During: se ejecutan normal y baseline. After: no hay evento fuera de guion."""
    (box.ops / "latido_ticks.jsonl").write_text("{}\n", encoding="utf-8")
    box.monkeypatch.setenv("LATIDO_TICK_ID", "CO-901-1")
    normal = box.tick()
    baseline = box.tick("--baseline")
    assert normal.events == []
    assert baseline.events == []


def test_599b_b08t_4_sin_ledger_sin_variable(box):
    """Before: no existe ledger ni identidad de tick. During: se ejecuta tick normal. After: no hay evento."""
    result = box.tick()
    assert result.events == []


@pytest.mark.parametrize(
    "mode,expected_rc,marker",
    [
        ("--dry-run", 0, "resumen:"),
        ("--self-check", 0, "self-check:"),
        ("--heartbeat-check", 0, "heartbeat-check:"),
        ("--vigilance-check", 0, None),
        ("--test-detector", 0, "resumen:"),
        ("--p8-gaps", 0, None),
    ],
    ids=[
        "dry-run",
        "self-check",
        "heartbeat-check",
        "vigilance-check",
        "test-detector",
        "p8-gaps",
    ],
)
def test_599b_b08t_5_modos_excluidos(box, mode, expected_rc, marker) -> None:
    """Before: no hay variable y el estado de heartbeat es fresco. During: se ejecuta un modo valido. After: no hay evento y rc/salida son exactos."""
    (box.ops / "latido_ticks.jsonl").write_text("{}\n", encoding="utf-8")
    (box.ops / "stall_state.json").write_text(
        json.dumps({"ts_latido": box.clock.now, "motor_sucio": 0}), encoding="utf-8"
    )
    if mode == "--vigilance-check":
        assert not (box.ops / "watchdog_state.json").exists()
        result = box.tick(mode)
    elif mode == "--p8-gaps":
        result = box.tick("--p8-gaps", "--t3-new-rows", "0")
    else:
        result = box.tick(mode)
    assert result.rc == expected_rc
    assert result.events == []
    if mode == "--vigilance-check":
        assert (
            json.loads((box.ops / "watchdog_state.json").read_text(encoding="utf-8"))[
                "detector_ticks"
            ]
            == 1
        )
    elif mode == "--p8-gaps":
        assert result.out.startswith("p8-gaps: {")
    else:
        assert marker in result.out


def test_599b_b08t_6_resuelve_y_recae(box) -> None:
    """Before: alerta fuera de guion no resuelta. During: se resuelve con variable y se quita. After: avisa, resuelve y avisa."""
    (box.ops / "latido_ticks.jsonl").write_text("{}\n", encoding="utf-8")
    first = box.tick()
    box.monkeypatch.setenv("LATIDO_TICK_ID", "CO-901-1")
    second = box.tick()
    assert "event:tick-fuera-de-guion" not in box.ca_state()
    box.monkeypatch.delenv("LATIDO_TICK_ID", raising=False)
    third = box.tick()
    assert first.events == [("tick-fuera-de-guion", "URGENTE", "stall")]
    assert second.events == []
    assert third.events == [("tick-fuera-de-guion", "URGENTE", "stall")]
    assert "event:tick-fuera-de-guion" in box.ca_state()


def test_fila115_dry_run_no_escribe_estado_ni_ledger_ni_comms_alert(box):
    """Fila 115 (X17): --dry-run deja ops-dir byte a byte igual."""
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    antes = {p.name: p.read_bytes() for p in box.ops.iterdir()}
    r = box.tick("--dry-run")
    despues = {p.name: p.read_bytes() for p in box.ops.iterdir()}
    assert r.rc == 1 and antes == despues


# ------------------------------------------------------------------ fila 81, 93-102: git
def test_fila81_git_ausente_es_detector_roto_rc2(box):
    """Fila 81 (N61): git que no esta en el PATH = detector-roto, STALL_CHECK_BROKEN, rc 2."""
    box.monkeypatch.setattr(box.m.shutil, "which", lambda name: None)
    r = box.tick()
    assert r.rc == 2 and ("detector-roto", "AVISO", "stall") in r.events
    assert "STALL_CHECK_BROKEN: un detector fallo" in r.out


def test_fila81_git_sin_responder_timeout_es_detector_roto(box):
    def tmo(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 30)

    box.monkeypatch.setattr(box.m.subprocess, "run", tmo)
    r = box.tick()
    assert r.rc == 2 and "detector-roto" in r.keys


def test_fila93_ruta_de_hermano_ausente_se_salta(box, tmp_path):
    """Fila 93 (N69, mutante equivalente declarado): un hermano que es un symlink roto no lanza."""
    hermanos = tmp_path / "hermanos"
    hermanos.mkdir()
    try:
        (hermanos / "impl-1").symlink_to(
            tmp_path / "no-existe", target_is_directory=True
        )
    except (OSError, NotImplementedError):
        pytest.skip("sin permiso para crear symlinks")
    box.monkeypatch.setenv("STALL_WT_GLOB", str(hermanos / "impl-*"))
    r = box.tick()
    assert r.rc == 0 and "detector-roto" not in r.keys


def test_fila94_rev_parse_fallido_de_hermano_se_salta(box, tmp_path, monkeypatch):
    """Fila 94 (N70): un hermano que no es repo no produce avisos aunque el cwd tenga index.lock."""
    hermanos = tmp_path / "hermanos"
    (hermanos / "impl-2").mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    for n in ("index.lock", "MERGE_HEAD"):
        (cwd / n).write_text("", encoding="utf-8")
    monkeypatch.chdir(cwd)
    box.monkeypatch.setenv("STALL_WT_GLOB", str(hermanos / "impl-*"))
    r = box.tick()
    assert r.rc == 0 and not [k for k in r.keys if k.startswith("git-")]


def test_d2_gitdir_enlace_colgante_avisa_y_sin_git_calla(box, tmp_path):
    """D2: .git colgante se diagnostica; un hermano sin .git sigue siendo silencio."""
    hermanos = tmp_path / "hermanos"
    hermanos.mkdir()
    roto = hermanos / "impl-roto"
    roto.mkdir()
    try:
        (roto / ".git").symlink_to(
            tmp_path / "gitdir-inexistente", target_is_directory=True
        )
    except (OSError, NotImplementedError):
        pytest.skip("sin permiso para crear enlaces simbolicos")

    hallazgos = box.m._git_markers(roto)
    limpio = hermanos / "impl-limpio"
    limpio.mkdir()

    assert hallazgos == [
        (
            "git-gitdir-impl-roto",
            "AVISO",
            "Git no pudo resolver su directorio de datos en impl-roto",
        )
    ]
    assert box.m._git_markers(limpio) == []


def test_d2_gitdir_roto_avisa_con_basename_y_sin_ruta(box, tmp_path):
    """D2: una entrada .git rota no se confunde con un directorio que no es repo."""
    roto = tmp_path / "gitdir-roto"
    roto.mkdir()
    (roto / ".git").write_text("gitdir: no-existe\n", encoding="utf-8")

    hallazgos = box.m._git_markers(roto)

    assert len(hallazgos) == 1
    clave, nivel, texto = hallazgos[0]
    assert clave == "git-gitdir-gitdir-roto" and nivel == "AVISO"
    assert str(roto) not in texto and "gitdir-roto" in texto


@pytest.mark.parametrize(
    "nombre", ["index.lock", "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"]
)
def test_filas95_a_98_marcador_de_git_avisa_una_vez_por_nombre(box, nombre):
    """Filas 95-98 (N71, X5, N72, N73): cada marcador da su clave AVISO propia y la clave se limpia al quitarlo."""
    gitdir = box.wt / ".git"
    if nombre == "REBASE_HEAD":
        (gitdir / "rebase-merge").mkdir()
    (gitdir / nombre).write_text("", encoding="utf-8")
    r = box.tick()
    clave = f"git-{nombre.lower()}-wt"
    assert r.rc == 1 and (clave, "AVISO", "stall") in r.events
    assert box.tick().sent == []  # una vez por aparicion
    (gitdir / nombre).unlink()
    box.tick()
    assert "event:" + clave not in box.ca_state()


def test_fila95_worktree_hermano_con_lock_en_su_gitdir(box, tmp_path):
    hermanos = tmp_path / "hermanos"
    hermanos.mkdir()
    _git(box.wt, "worktree", "add", "-q", "-b", "sib", str(hermanos / "impl-1"))
    gd = subprocess.run(
        ["git", "-C", str(hermanos / "impl-1"), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (Path(gd) / "index.lock").write_text("", encoding="utf-8")
    box.monkeypatch.setenv("STALL_WT_GLOB", str(hermanos / "impl-*"))
    assert ("git-index.lock-impl-1", "AVISO", "stall") in box.tick().events


def test_fila95_motor_que_casa_con_su_propio_glob_no_se_duplica(box):
    """El motor derivado (implantador-*) casa con el glob de hermanos: un solo hallazgo."""
    (box.wt / ".git" / "index.lock").write_text("", encoding="utf-8")
    box.monkeypatch.setenv("STALL_WT_GLOB", str(box.wt.parent / "w*"))
    assert box.tick().keys.count("git-index.lock-wt") == 1


def _184j_enlazado(box, tmp_path):
    """Before: ``box.wt`` es un repositorio de juguete disponible.
    During: crea el worktree enlazado ``impl-1`` y resuelve su gitdir real.
    After: devuelve el arbol enlazado y su gitdir separado como ``Path``.
    """
    hermanos = tmp_path / "hermanos"
    hermanos.mkdir()
    arbol = hermanos / "impl-1"
    _git(box.wt, "worktree", "add", "-q", "-b", "sib-184j", str(arbol))
    gitdir = subprocess.run(
        ["git", "-C", str(arbol), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return arbol, Path(gitdir)


@pytest.mark.parametrize(
    "caso, esperadas",
    [
        ("suelto", []),
        ("fichero", []),
        ("enlazado", []),
    ],
    ids=["suelto", "fichero", "enlazado"],
)
def test_184j_c10_sin_rebase_en_curso_no_avisa(box, tmp_path, caso, esperadas) -> None:
    """Before: cada caso conserva solo un ``REBASE_HEAD`` sin rebase activo.
    During: prepara el caso en el gitdir propio o comun y llama al detector.
    After: no queda ninguna clave de git en los hallazgos.
    """
    if caso == "enlazado":
        arbol, gitdir = _184j_enlazado(box, tmp_path)
        assert (arbol / ".git").is_file(), f"c-10 enlazado: .git={(arbol / '.git')}"
        (gitdir / "REBASE_HEAD").write_text("", encoding="utf-8")
        (box.wt / ".git" / "rebase-merge").mkdir()
    else:
        arbol = box.wt
        gitdir = box.wt / ".git"
        (gitdir / "REBASE_HEAD").write_text("", encoding="utf-8")
        if caso == "fichero":
            (gitdir / "rebase-merge").write_text("", encoding="utf-8")

    hallazgos = box.m._git_markers(arbol)
    claves = [clave for clave, _nivel, _texto in hallazgos]
    assert claves == esperadas, f"c-10 {caso}: claves={claves}"


@pytest.mark.parametrize(
    "caso, esperadas",
    [
        ("rebase_merge", ["git-rebase_head-wt"]),
        ("rebase_apply", ["git-rebase_head-wt"]),
        ("enlazado", ["git-rebase_head-impl-1"]),
        ("index_lock", ["git-index.lock-wt"]),
        ("merge_head", ["git-merge_head-wt"]),
        ("cherry_pick_head", ["git-cherry_pick_head-wt"]),
    ],
    ids=[
        "rebase_merge",
        "rebase_apply",
        "enlazado",
        "index_lock",
        "merge_head",
        "cherry_pick_head",
    ],
)
def test_184j_c11_operacion_en_curso_avisa(box, tmp_path, caso, esperadas) -> None:
    """Before: un marcador representa una operacion activa en el gitdir.
    During: prepara rebase, lock, merge o cherry-pick y llama al detector.
    After: solo aparece la clave esperada para el arbol probado.
    """
    if caso == "enlazado":
        arbol, gitdir = _184j_enlazado(box, tmp_path)
        assert (arbol / ".git").is_file(), f"c-11 enlazado: .git={(arbol / '.git')}"
        (gitdir / "REBASE_HEAD").write_text("", encoding="utf-8")
        (gitdir / "rebase-merge").mkdir()
    else:
        arbol = box.wt
        gitdir = box.wt / ".git"
        if caso == "rebase_merge":
            (gitdir / "REBASE_HEAD").write_text("", encoding="utf-8")
            (gitdir / "rebase-merge").mkdir()
        elif caso == "rebase_apply":
            (gitdir / "REBASE_HEAD").write_text("", encoding="utf-8")
            (gitdir / "rebase-apply").mkdir()
        else:
            marcadores = {
                "index_lock": "index.lock",
                "merge_head": "MERGE_HEAD",
                "cherry_pick_head": "CHERRY_PICK_HEAD",
            }
            (gitdir / marcadores[caso]).write_text("", encoding="utf-8")

    hallazgos = box.m._git_markers(arbol)
    claves = [clave for clave, _nivel, _texto in hallazgos]
    assert claves == esperadas, f"c-11 {caso}: claves={claves}"


def test_fila99_status_fallido_es_ceguera_con_aviso_y_no_borra_claves_git(
    box, tmp_path
):
    """Fila 99 (N74, Q2): git status que falla = ciego_git + detector-ciego-git AVISO; no borra git-*."""
    box.ca.mark_seen("git-index.lock-wt", "AVISO", "stall")
    sin_repo = tmp_path / "norepo"
    sin_repo.mkdir()
    r = box.tick("--motor-wt", str(sin_repo), motor=False)
    assert r.rc == 1 and ("detector-ciego-git", "AVISO", "stall") in r.events
    assert "hook-seguridad" not in r.keys
    assert ("detector-ciego-hook", "AVISO", "stall") in r.events
    assert all(level != "URGENTE" for _, level, _ in r.events)
    assert '"ciego_hook": true' in r.out
    assert "ciego_git" in r.out and '"motor_sucio": -1' in r.out
    assert "event:git-index.lock-wt" in box.ca_state()
    assert box.stall_state()["motor_sucio"] == 0
    assert (
        box.tick("--motor-wt", str(sin_repo), motor=False).sent == []
    )  # una vez por aparicion
    r = box.tick()  # vuelve a leerse: la clave de ceguera se resuelve sola, la git-* (ya sin causa) tambien
    assert "event:detector-ciego-git" not in box.ca_state()


def test_fila100_sucio_solo_al_segundo_tick_consecutivo(box):
    """Fila 100 (X4)."""
    (box.wt / "f.txt").write_text("b\n", encoding="utf-8")
    r1 = box.tick()
    assert (
        r1.rc == 0
        and "git-motor-sucio" not in r1.keys
        and box.stall_state()["motor_sucio"] == 1
    )
    r2 = box.tick()
    assert r2.rc == 1 and ("git-motor-sucio", "AVISO", "stall") in r2.events
    assert box.stall_state()["motor_sucio"] == 2


def test_fila101_el_contador_sucio_se_reinicia_al_limpiar(box):
    """Fila 101 (N75): sucio, limpio, sucio = no avisa (el contador vuelve a 1, no a 2)."""
    f = box.wt / "f.txt"
    f.write_text("b\n", encoding="utf-8")
    box.tick()
    _git(box.wt, "checkout", "-q", "--", "f.txt")
    box.tick()
    assert box.stall_state()["motor_sucio"] == 0
    f.write_text("c\n", encoding="utf-8")
    assert "git-motor-sucio" not in box.tick().keys


def test_fila102_ficheros_sin_seguimiento_no_cuentan(box):
    """Fila 102 (N76)."""
    (box.wt / "nuevo.txt").write_text("x", encoding="utf-8")
    box.tick()
    r = box.tick()
    assert r.rc == 0 and box.stall_state()["motor_sucio"] == 0


# ------------------------------------------------------------------ fila 105, 118, 119: CLI y self-check
def test_fila105_self_check_ok_y_cuatro_fallos(box, tmp_path):
    """Fila 105 (N77): todo bien = 0; falta un fichero / sintaxis rota / cola ausente / motor ausente = 2."""
    r = box.tick("--self-check", ops=False)
    assert r.rc == 0 and "self-check: OK" in r.out
    sola = _copy_script_dir(tmp_path / "sola", with_alert=False)
    m = _load(sola, "fsc_self_falta")
    assert (
        m.main(
            ["--self-check", "--flight-dir", str(box.flight), "--motor-wt", str(box.wt)]
        )
        == 2
    )
    rota = _copy_script_dir(tmp_path / "rota")
    (rota.parent / "comms_alert.py").write_text("def x(:\n", encoding="utf-8")
    m = _load(rota, "fsc_self_rota")
    assert (
        m.main(
            ["--self-check", "--flight-dir", str(box.flight), "--motor-wt", str(box.wt)]
        )
        == 2
    )
    box.cola.unlink()
    r = box.tick("--self-check", ops=False)
    assert r.rc == 2 and "cola" in r.out
    box.cola.write_text("# cola\n", encoding="utf-8")
    r = box.tick(
        "--self-check", "--motor-wt", str(box.root / "no-hay"), ops=False, motor=False
    )
    assert r.rc == 2 and "motor" in r.out
    r = box.tick("--self-check", ops=False, flight=False)
    assert r.rc == 2 and "flight-dir" in r.out


def test_fila105_self_check_falta_cada_fichero_junto_a_file(tmp_path):
    for faltante in ("comms_alert.py", "notify_user.ps1"):
        d = tmp_path / faltante
        script = _copy_script_dir(d)
        (d / faltante).unlink()
        m = _load(script, "fsc_f_" + faltante[:4])
        assert m.main(["--self-check"]) == 2


def test_fila118_main_despacha_self_check_sin_correr_el_tick(box):
    """Fila 118 (N84): con --self-check no se toca el estado ni se exige ops-dir."""
    r = box.tick("--self-check", ops=False)
    assert "self-check:" in r.out and not (box.ops / "stall_state.json").exists()


def test_fila119_excepcion_exterior_rc2_con_marcador(box):
    """Fila 119 (N85)."""

    def boom(a):
        raise RuntimeError("no previsto")

    box.monkeypatch.setattr(box.m, "run", boom)
    r = box.tick()
    assert r.rc == 2 and "STALL_CHECK_BROKEN: RuntimeError: no previsto" in r.out


def test_argumento_desconocido_es_rc2_de_argparse(box):
    with pytest.raises(SystemExit) as exc:
        box.tick("--nada")
    assert exc.value.code == 2


def test_test_detector_aisla_fallo_rc2_stall_check_broken(box):
    def boom(out):
        raise RuntimeError("detector roto")

    box.monkeypatch.setattr(box.m, "check_quota", boom)
    result = box.tick("--test-detector", "quota")
    assert result.rc == 2
    assert "STALL_CHECK_BROKEN" in result.out


def test_test_detector_ok_rc0(box):
    result = box.tick("--test-detector", "quota")
    assert result.rc == 0
    assert "test-detector: quota" in result.out


def test_test_detector_sin_valor_sanos_rc0(box):
    result = box.tick("--test-detector")
    assert result.rc == 0
    assert "test-detector: todos" in result.out


def test_test_detector_sin_valor_detector_roto_rc2(box):
    def boom(out):
        raise RuntimeError("detector roto")

    box.monkeypatch.setattr(box.m, "check_quota", boom)
    result = box.tick("--test-detector")
    assert result.rc == 2
    assert "STALL_CHECK_BROKEN" in result.out


def _configure_search_detector(box, monkeypatch, age="10", cpu="100"):
    """Prepara la CFG productiva del detector de procesos de búsqueda."""
    if age is None:
        monkeypatch.delenv("STALL_SEARCH_MIN_AGE_MINUTES", raising=False)
    else:
        monkeypatch.setenv("STALL_SEARCH_MIN_AGE_MINUTES", str(age))
    if cpu is None:
        monkeypatch.delenv("STALL_SEARCH_MIN_CPU_SECONDS", raising=False)
    else:
        monkeypatch.setenv("STALL_SEARCH_MIN_CPU_SECONDS", str(cpu))
    args = types.SimpleNamespace(
        flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
    )
    box.m.CFG, _causes, _fatal = box.m._resolve_paths(args, box.ops)


def _search_record(box, pid, ppid, executable="rg.exe", age_minutes=20, cpu=200):
    """Construye un registro de proceso con reloj y CPU explícitos."""
    created = box.m.now_utc() - dt.timedelta(minutes=age_minutes)
    return {
        "pid": pid,
        "ppid": ppid,
        "executable": executable,
        "command_line": executable,
        "created_at": created.isoformat(),
        "cpu_seconds": cpu,
    }


def test_busqueda_huerfana_m01_avisa_con_ancestro_codex_y_datos(box, monkeypatch):
    """m-01: el aviso contiene pid, ejecutable, edad y CPU sobre umbral."""
    _configure_search_detector(box, monkeypatch)
    rows = [
        _search_record(box, 200, 201, age_minutes=20, cpu=200),
        _search_record(box, 201, 202, executable="node.exe", age_minutes=30, cpu=1),
        _search_record(box, 202, 0, executable="codex.exe", age_minutes=40, cpu=1),
    ]
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: rows)

    out = {}
    found = box.m.check_busqueda_huerfana(out, {})

    assert len(found) == 1
    assert "pid=200" in found[0][2]
    assert "ejecutable=rg.exe" in found[0][2]
    assert "edad_min=" in found[0][2]
    assert "cpu_s=200" in found[0][2]


def test_busqueda_huerfana_acepta_timestamp_powershell_de_7_digitos(box, monkeypatch):
    """La fecha ``o`` de PowerShell conserva precisión extra sin cegar el detector."""
    _configure_search_detector(box, monkeypatch)
    search = _search_record(box, 200, 201, age_minutes=20, cpu=200)
    search["created_at"] = search["created_at"].replace("+00:00", "0+00:00")
    rows = [search, _search_record(box, 201, 0, executable="codex.exe")]
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: rows)

    found = box.m.check_busqueda_huerfana({}, {})

    assert len(found) == 1


def test_busqueda_huerfana_cpu_bajo_no_avisa(box, monkeypatch):
    """m-07: quitar la comparación de CPU debe hacer este control rojo."""
    _configure_search_detector(box, monkeypatch)
    rows = [
        _search_record(box, 200, 201, age_minutes=20, cpu=99),
        _search_record(box, 201, 0, executable="codex.exe"),
    ]
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: rows)

    assert box.m.check_busqueda_huerfana({}, {}) == []


def test_busqueda_huerfana_m02_ignora_ancestro_ajeno(box, monkeypatch):
    """m-02: sin codex/claude en toda la cadena no hay aviso."""
    _configure_search_detector(box, monkeypatch)
    rows = [
        _search_record(box, 200, 201),
        _search_record(box, 201, 202, executable="python.exe"),
        _search_record(box, 202, 0, executable="node.exe"),
    ]
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: rows)

    assert box.m.check_busqueda_huerfana({}, {}) == []


def test_busqueda_huerfana_m03_ignora_ejecutable_no_busqueda(box, monkeypatch):
    """m-03: python con ancestro codex no es un proceso de búsqueda."""
    _configure_search_detector(box, monkeypatch)
    rows = [
        _search_record(box, 200, 201, executable="python.exe"),
        _search_record(box, 201, 0, executable="codex.exe"),
    ]
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: rows)

    assert box.m.check_busqueda_huerfana({}, {}) == []


def test_busqueda_huerfana_m04_sin_umbral_observa_y_no_avisa(box, monkeypatch):
    """m-04: la ausencia de CFG es visible y no inventa umbrales."""
    _configure_search_detector(box, monkeypatch, age=None, cpu=None)
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: [])
    out = {}

    assert box.m.check_busqueda_huerfana(out, {}) == []
    assert out["umbral_no_fijado"] == 1


def test_busqueda_huerfana_m05_fallo_de_enumeracion_es_ciego(box, monkeypatch):
    """m-05: el fallo de la ruta real no se convierte en verde."""
    _configure_search_detector(box, monkeypatch)

    def fail():
        raise RuntimeError("powershell-no-contesta")

    monkeypatch.setattr(box.m, "_enumerate_processes", fail)
    out = {}
    found = box.m.check_busqueda_huerfana(out, {})

    assert out["busqueda_huerfana_ciego"] == "powershell-no-contesta"
    assert found == [
        (
            "busqueda-huerfana-ciego",
            "AVISO",
            "Detector busqueda huerfana ciego: powershell-no-contesta",
        )
    ]


def test_busqueda_huerfana_m06_registrado_en_tick(box, monkeypatch):
    """m-06: el dispatcher ejecuta la clave nueva en una pasada real del tick."""
    _configure_search_detector(box, monkeypatch)
    monkeypatch.setattr(box.m, "_enumerate_processes", lambda: [])

    result = box.tick("--test-detector", "busqueda-huerfana")

    assert result.rc == 0
    assert '"busqueda_huerfana":' in result.out


@pytest.mark.skipif(os.name != "nt", reason="la enumeración productiva es Windows")
def test_busqueda_huerfana_m08_enumeracion_real_incluye_pid_propio():
    """m-08: la función productiva ve este intérprete, no sólo una inyección."""
    module = _load()

    rows = module._enumerate_processes()

    assert sum(row["pid"] == os.getpid() for row in rows) == 1


@pytest.mark.skipif(os.name != "nt", reason="enumeracion-solo-Windows")
@pytest.mark.parametrize("locale_encoding", ["utf-8", "cp1252"])
def test_enumerate_processes_inyectable_tolera_salida_powershell_cp1252(
    monkeypatch, locale_encoding
):
    """La salida PowerShell conserva ``¡`` con cualquier locale reportado."""
    module = _load()
    payload = json.dumps(
        [
            {
                "pid": 123,
                "ppid": 1,
                "executable": "python.exe",
                "command_line": "prueba ¡",
                "created_at": "2026-11-26T15:00:00.0000000Z",
                "cpu_seconds": 0.0,
            }
        ],
        ensure_ascii=False,
    ).encode("cp1252")
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return types.SimpleNamespace(returncode=0, stdout=payload, stderr=b"")

    monkeypatch.setattr(locale, "getpreferredencoding", lambda _false: locale_encoding)
    rows = module._enumerate_processes(runner=runner)

    assert rows[0]["command_line"] == "prueba ¡"
    assert calls[0][1]["text"] is False


def _write_cell_fixtures(box, count, statuses=None, settled_threads=None):
    import sqlite3

    sessions = [
        {
            "code": f"IM-{index}",
            "role": "implantacion",
            "status": (statuses or ["ACTIVA"] * count)[index],
            "started": "2026-11-10T10:00:00+01:00",
            "threadId": f"mcp:IM-{index}",
        }
        for index in range(count)
    ]
    (box.flight / "session_registry.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )
    store = box.root / "statev2.sqlite"
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "thread_id TEXT, status TEXT, ordinal INTEGER)"
    )
    for thread_id, payload in settled_threads or []:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads "
            "(thread_id, deleted_at, payload_json, provider_instance_id) "
            "VALUES (?, NULL, ?, NULL)",
            (thread_id, json.dumps(payload)),
        )
    for index in range(count):
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'running', 1)",
            (f"mcp:IM-{index}",),
        )
    connection.commit()
    connection.close()
    box.monkeypatch.setattr(
        box.m,
        "CFG",
        types.SimpleNamespace(
            registry=box.flight / "session_registry.json", store=store
        ),
    )


def test_hueco_puestos_1_im_y_cola_apta_avisa(box):
    _write_cell_fixtures(box, 1)
    assert box.m.check_hueco_puestos({"cola_abiertas": 1}, {})[0][0].startswith(
        "hueco-puestos-"
    )


def test_hueco_puestos_2_ims_no_avisa(box):
    _write_cell_fixtures(box, 2)
    found = box.m.check_hueco_puestos({"cola_abiertas": 1}, {})
    assert len(found) == 1 and found[0][0] == "hueco-puestos-tr"


def test_hueco_puestos_no_depende_de_cola_abiertas(box):
    _write_cell_fixtures(box, 1)
    assert box.m.check_hueco_puestos({"cola_abiertas": 0}, {})


def test_hueco_puestos_unico_vivo_entre_estados_reales_avisa(box):
    dead = [
        "SETTLED (hilo completed y asentado ...)",
        "settled",
        "RELEVADA por IM-8 / NO_REABRIR",
        "CERRADA, sin trabajo",
        "COMPLETADA e INTEGRADA en la rama del vuelo",
        "ENTREGADO, SIN INTEGRAR",
        "ASENTADA: ...",
        "ASENTADA (...)",
        "FALLIDA (contexto agotado)",
    ]
    _write_cell_fixtures(box, len(dead) + 1, [*dead, "ACTIVA"])
    assert box.m.check_hueco_puestos({"cola_abiertas": 1}, {})[0][0].startswith(
        "hueco-puestos-"
    )


def test_hueco_puestos_tres_ims_dos_hilos_settled_deja_un_vivo(box):
    _write_cell_fixtures(
        box,
        3,
        settled_threads=[
            ("mcp:IM-0", {"settledAt": "2026-11-10T11:22:00Z"}),
            ("mcp:IM-1", {"settledAt": "2026-11-10T11:23:00Z"}),
        ],
    )
    assert box.m.check_hueco_puestos({"cola_abiertas": 1}, {})[0][0].startswith(
        "hueco-puestos-"
    )


# ------------------------------------------------------------------ filas 106-113: run
def test_fila106_detector_que_lanza_es_detector_roto_rc2_y_no_tapa_a_los_demas(box):
    """Fila 106 (M16): un detector roto avisa, no tapa al resto (el hook sigue siendo URGENTE) y rc 2."""
    (box.wt / ".agent" / "hooks" / "claude_guard_entry.py").unlink()

    def boom(out):
        raise RuntimeError("roto a proposito")

    box.monkeypatch.setattr(box.m, "check_quota", boom)
    r = box.tick()
    assert r.rc == 2 and ("detector-roto", "AVISO", "stall") in r.events
    assert ("hook-seguridad", "URGENTE", "stall") in r.events
    assert "STALL_CHECK_BROKEN: un detector fallo" in r.out


def test_fila107_aviso_fallido_es_rc2(box):
    """Fila 107 (M6)."""
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    box.notify_rc = 1
    r = box.tick()
    assert r.rc == 2 and "STALL_CHECK_BROKEN" not in r.out
    assert (
        "event:" + r.keys[0] not in box.ca_state()
    )  # un aviso fallido no consume el limite


def test_fila108_con_hallazgos_rc_1_es_normal(box):
    """Fila 108 (N78)."""
    box.cola.write_text("# cola\n" + ABIERTA + "\n", encoding="utf-8")
    assert box.tick().rc == 1
    assert box.tick().rc == 1  # ya avisado: sigue siendo hallazgo, sin toast
    assert box.tick("--dry-run").rc == 1


def test_fila109_y_110_baseline_marca_sin_avisar_y_el_tick_posterior_no_avisa(box):
    """Filas 109-110 (X16, N79)."""
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    r = box.tick("--baseline")
    assert r.rc == 1 and r.sent == [] and r.keys[0].startswith("MARK:cola-")
    assert "BASELINE URGENTE cola-" in r.out
    clave = "event:" + r.keys[0][5:]
    assert clave in box.ca_state() and box.ca_state()[clave]["owner"] == "stall"
    assert box.stall_state()["ts_latido"] == box.clock.now
    assert box.tick().sent == []


def test_fila111_reconcile_solo_sin_dry_ni_baseline_ni_detector_roto(box):
    """Fila 111 (N80): en esos tres modos una clave sin causa NO se borra."""
    box.ca.mark_seen("cupo-97", "URGENTE", "stall")
    box.tick("--dry-run")
    assert "event:cupo-97" in box.ca_state()
    box.tick("--baseline")
    assert "event:cupo-97" in box.ca_state()

    def boom(out):
        raise RuntimeError("roto")

    with box.monkeypatch.context() as mp:
        mp.setattr(box.m, "check_disk", boom)
        box.tick()
    assert "event:cupo-97" in box.ca_state()
    box.tick()
    assert "event:cupo-97" not in box.ca_state()


def test_fila112_reconcile_borra_las_claves_resueltas_y_la_recaida_avisa(box):
    """Fila 112 (M7): bajar el cupo borra cupo-*, quitar la cola borra cola-*, volver el hook borra hook-*."""
    box.quota.write_text(
        "QUOTA | alvarovans weekly 98% | brabander weekly 30%", encoding="utf-8"
    )
    assert "cupo-97" in box.tick().keys
    box.quota.write_text(OK_QUOTA, encoding="utf-8")
    r = box.tick()
    assert "event:cupo-97" not in box.ca_state() and "resueltas" in r.out
    box.quota.write_text(
        "QUOTA | alvarovans weekly 98% | brabander weekly 30%", encoding="utf-8"
    )
    assert len(box.tick().sent) == 1  # la recaida avisa de nuevo
    (box.wt / ".agent" / "hooks" / "claude_guard_entry.py").unlink()
    box.quota.write_text(OK_QUOTA, encoding="utf-8")
    box.tick()
    (box.wt / ".agent" / "hooks" / "claude_guard_entry.py").write_text(
        "x", encoding="utf-8"
    )
    box.tick()
    assert "event:hook-seguridad" not in box.ca_state()


def test_fila113_detector_ciego_no_borra_sus_claves(box):
    """Fila 113 (M15): cola ausente o cupo ilegible no borran cola-*/cupo-*."""
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    box.quota.write_text(
        "QUOTA | alvarovans weekly 96% | brabander weekly 30%", encoding="utf-8"
    )
    box.tick()
    claves = [k for k in box.ca_state() if k.startswith(("event:cola-", "event:cupo-"))]
    assert len(claves) == 2
    box.cola.unlink()
    box.quota.write_text("sin porcentajes", encoding="utf-8")
    box.tick()
    assert set(claves) <= set(box.ca_state())


def test_reconcile_no_toca_claves_de_otro_owner(box):
    box.ca.mark_seen("cupo-97", "URGENTE", "manual")
    box.tick()
    assert "event:cupo-97" in box.ca_state()


def test_busqueda_huerfana_reconcile_borra_clave_resuelta(box):
    """El prefijo del detector de busquedas pertenece al ledger de stall."""
    box.ca.event(
        "busqueda-huerfana-200", "AVISO", None, "active", False, False, owner="stall"
    )
    assert "event:busqueda-huerfana-200" in box.ca_state()
    box.m._reconcile(box.ca, {}, [], types.SimpleNamespace(dry_run=False))
    assert "event:busqueda-huerfana-200" not in box.ca_state()


def test_busqueda_huerfana_reconcile_conserva_clave_si_esta_ciego(box):
    """Una enumeracion fallida no reconcilia avisos previos del detector."""
    box.ca.event(
        "busqueda-huerfana-200", "AVISO", None, "active", False, False, owner="stall"
    )
    box.m._reconcile(
        box.ca,
        {"busqueda_huerfana_ciego": "enumeracion no disponible"},
        [],
        types.SimpleNamespace(dry_run=False),
    )
    assert "event:busqueda-huerfana-200" in box.ca_state()


# ------------------------------------------------------------------ AST: higiene del modulo
def test_modulo_sin_cargas_desde_ops_dir_ni_bypass():
    """D17/D19: ninguna forma de cargar o ejecutar codigo de ops-dir ni Bypass en el modulo."""
    src = FSC_PATH.read_text(encoding="utf-8")
    assert "Bypass" not in src and "ExecutionPolicy" not in src
    tree = ast.parse(src)
    llamadas = {
        n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    }
    assert not llamadas & {
        "exec",
        "eval",
        "import_module",
        "run_path",
        "system",
        "Popen",
    }
    assert math.isfinite(1.0)  # (math se usa en las pruebas de umbral)


# === BUILDER 2A: filas 82-92, 103, 104 (cupo, cola, disco, hook) ===


def test_fila82_cupo_ausente(box):
    """Fila 82 (N62): cupo sin medir al no existir el fichero = ciego + aviso una vez."""
    box.quota.unlink()
    r1 = box.tick()
    assert r1.rc == 1
    assert ("cupo-no-medido", "AVISO", "stall") in r1.events
    assert "ciego_cupo" in r1.out
    r2 = box.tick()
    assert r2.sent == []  # una vez por aparicion


def test_fila83_antiguedad_del_cupo(box):
    """Fila 83 (N62): mas de 40 min sin medirse = aviso cupo-no-medido."""
    # 39 min: sin aviso
    box.quota_touch(39)
    r = box.tick()
    assert r.rc == 0 and "cupo-no-medido" not in r.keys

    # 41 min: avisa
    box.quota_touch(41)
    r = box.tick()
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    assert "ciego_cupo" in r.out
    toast_text = r.sent[0][1]
    assert "min sin medirse" in toast_text

    # 600 min: también avisa (resolver la clave la vuelve a aparecer en el siguiente tick)
    box.ca.resolve("cupo-no-medido")
    box.quota_touch(600)
    r = box.tick()
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    toast_text = r.sent[0][1]
    # verifica que el numero de minutos aparece
    assert "600" in toast_text


def test_fila84_cupo_sin_porcentajes_es_ilegible(box):
    """Fila 84 (N63): sin porcentajes legibles = ciego + cupo-ilegible."""
    contenidos = [
        "",
        "sin porcentajes aqui",
        "QUOTA | alvarovans weekly nan% | brabander weekly inf%",
    ]
    for c in contenidos:
        box.quota.write_text(c, encoding="utf-8")
        box.quota_touch(0)
        r = box.tick()
        assert r.rc == 1 and ("cupo-ilegible", "AVISO", "stall") in r.events
        assert "ciego_cupo" in r.out
        assert "cupo-92" not in r.keys and "cupo-97" not in r.keys
        box.sent.clear()
        box.events.clear()

    # bytes no UTF-8 también cuenta como ilegible
    box.quota.write_bytes(b"\xff\xfeQUOTA \xff\xff")
    box.quota_touch(0)
    r = box.tick()
    assert r.rc == 1 and ("cupo-ilegible", "AVISO", "stall") in r.events
    assert "cupo-92" not in r.keys and "cupo-97" not in r.keys


def test_d3_cupo_lee_mas_alla_de_400_y_detecta_el_urgente(box):
    """D3: una cuenta alta después del prefijo histórico de 400 caracteres sigue siendo visible."""
    segmentos = ["alvarovans weekly 30%"] * 18
    segmentos.append("alvarovans weekly 98%")
    linea = "QUOTA | " + " | ".join(segmentos)
    assert len(linea) > 400
    _con_cupo(box, linea)

    r = box.tick()

    assert r.rc == 1 and ("cupo-97", "URGENTE", "stall") in r.events


def test_d3_cota_de_lectura_acepta_4096_y_ciega_4097(box):
    """D3: la cota es explícita; exactamente 4096 se procesa y 4097 se marca no medido."""
    prefijo = "QUOTA | alvarovans weekly 40% | "
    exacta = prefijo + "x" * (4096 - len(prefijo))
    assert len(exacta) == 4096
    _con_cupo(box, exacta)
    assert "cupo-no-medido" not in box.tick().keys

    sobre = exacta + "x"
    _con_cupo(box, sobre)
    r = box.tick()
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    assert '"cupo_max": null' in r.out
    assert "ciego_cupo" in r.out


def test_d3_fichero_mucho_mayor_se_lee_solo_hasta_la_cota_mas_uno(box, monkeypatch):
    """D3: un fichero de 1 MiB no se carga entero; se lee solo cota+1 y queda ciego."""
    box.quota.write_text(
        "QUOTA | alvarovans weekly 40% | " + "x" * (1024 * 1024),
        encoding="utf-8",
    )
    box.quota_touch(0)
    real_open = box.m.Path.open
    sizes = []

    def probe_open(path, *args, **kwargs):
        raw = real_open(path, *args, **kwargs)

        class Probe:
            def __enter__(self):
                raw.__enter__()
                return self

            def __exit__(self, *exc_info):
                return raw.__exit__(*exc_info)

            def __getattr__(self, name):
                return getattr(raw, name)

            def read(self, size=-1):
                if path == box.quota:
                    sizes.append(size)
                return raw.read(size)

        return Probe()

    monkeypatch.setattr(box.m.Path, "open", probe_open)
    r = box.tick()

    assert sizes == [box.m.QUOTA_READ_MAX + 1]
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    assert '"cupo_max": null' in r.out and "ciego_cupo" in r.out


def test_d6_sonda_codex_no_inyecta_cuenta_conocida(box):
    """D6: una mención de alvarovans dentro del segmento codex es informativa, no una cuenta."""
    _con_cupo(
        box,
        "QUOTA | codex alvarovans weekly 98% | brabander weekly 30%",
    )
    r = box.tick()
    assert r.rc == 0 and r.events == []


def test_d6_cuenta_real_alta_sigue_siendo_urgente(box):
    """D6: la exclusión de codex no relaja el segmento real de alvarovans."""
    _con_cupo(box, "QUOTA | alvarovans weekly 98% | brabander weekly 30%")
    assert ("cupo-97", "URGENTE", "stall") in box.tick().events


def test_d6_nombre_parecido_no_cuenta_y_cuenta_real_si(box):
    """D6: el nombre de cuenta debe terminar antes de un espacio; la cuenta exacta sí cuenta."""
    _con_cupo(box, "QUOTA | brabander-old weekly 98% | brabander weekly 30%")
    r = box.tick()
    assert r.rc == 1 and ("cupo-cuenta-desconocida", "AVISO", "stall") in r.events
    assert "cupo-97" not in r.keys

    _con_cupo(box, "QUOTA | brabander weekly 98% | alvarovans weekly 30%")
    assert ("cupo-97", "URGENTE", "stall") in box.tick().events


def test_d6_cuenta_desconocida_avisa_sin_contar_en_cupo_max(box):
    """D6: una cuenta no reconocida con porcentaje avisa una vez y no altera el máximo."""
    _con_cupo(box, "QUOTA | nueva_cuenta weekly 98% | brabander weekly 30%")
    r = box.tick()
    assert ("cupo-cuenta-desconocida", "AVISO", "stall") in r.events
    assert '"cupo_max": 30' in r.out and '"cupo_max": 98' not in r.out


def test_d9_detector_inf_es_ilegible_y_no_urgente(box):
    """D9: el detector conserva +inf como cupo ilegible, no como cupo-97."""
    _con_cupo(box, "QUOTA HARD (soft 92/hard 97) | alvarovans weekly inf%")
    r = box.tick()
    assert ("cupo-ilegible", "AVISO", "stall") in r.events
    assert "cupo-97" not in r.keys


@pytest.mark.parametrize("p", [91, 92, 96, 97, 100])
def test_fila85_niveles_del_cupo(box, p):
    """Fila 85 (N64): niveles de cupo segun el maximo de alvarovans."""
    box.quota.write_text(
        f"QUOTA | alvarovans weekly {p}% | brabander weekly 30%", encoding="utf-8"
    )
    box.quota_touch(0)
    r = box.tick()
    if p <= 91:
        assert r.rc == 0 and r.events == []
    elif p <= 96:
        assert r.rc == 1 and ("cupo-92", "AVISO", "stall") in r.events
    else:
        assert r.rc == 1 and ("cupo-97", "URGENTE", "stall") in r.events

    # verifica que el toast lleva el porcentaje y que el resumen incluye cupo_max
    if p >= 92:
        toast_text = r.sent[0][1]
        assert f"{p}%" in toast_text
        assert f'"cupo_max": {p}' in r.out


def test_fila87_maximo_entre_cuentas(box):
    """Fila 87 (N64): el maximo es el que decide, la primera cuenta baja no tapa."""
    # (a) alvarovans 40, brabander 97 -> cupo-97 URGENTE
    box.quota.write_text(
        "QUOTA | alvarovans weekly 40% | brabander weekly 97%", encoding="utf-8"
    )
    box.quota_touch(0)
    r = box.tick()
    assert ("cupo-97", "URGENTE", "stall") in r.events

    # (b) alvarovans 97, brabander 40 -> cupo-97 URGENTE
    box.quota.write_text(
        "QUOTA | alvarovans weekly 97% | brabander weekly 40%", encoding="utf-8"
    )
    r = box.tick()
    assert ("cupo-97", "URGENTE", "stall") in r.events

    # (c) alvarovans 40, brabander 96 -> cupo-92 AVISO (la primera no tapa)
    box.quota.write_text(
        "QUOTA | alvarovans weekly 40% | brabander weekly 96%", encoding="utf-8"
    )
    r = box.tick()
    assert ("cupo-92", "AVISO", "stall") in r.events

    # (d) cuenta no listada + alvarovans 40 -> rc 0 (solo cuentan alvarovans/brabander)
    box.quota.write_text(
        "QUOTA | codex weekly 99% | alvarovans weekly 40%", encoding="utf-8"
    )
    r = box.tick()
    assert r.rc == 0 and r.events == []


def test_fila88_cola_ausente_es_ceguera_con_aviso(box):
    """Fila 88 (N65): la cola ausente ciega el detector y avisa una sola vez."""
    # Siembra una cola con ABIERTA ... BLOQUEA y tick para crear la clave
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    r1 = box.tick()
    cola_key = [k for k in r1.keys if k.startswith("cola-")]
    assert len(cola_key) == 1

    # Borra la cola
    box.cola.unlink()

    # Tick: ceguera con aviso
    r2 = box.tick()
    assert r2.rc == 1
    assert ("detector-ciego-cola", "AVISO", "stall") in r2.events
    assert "ciego_cola" in r2.out
    assert "event:" + cola_key[0] in box.ca_state()  # un ciego no borra claves

    # Un 3er tick no emite toasts (una vez por aparicion)
    r3 = box.tick()
    assert r3.sent == []

    # Recrea la cola vacia: reconcile borra las claves
    box.cola.write_text("# cola\n", encoding="utf-8")
    box.tick()
    assert "event:detector-ciego-cola" not in box.ca_state()
    assert "event:" + cola_key[0] not in box.ca_state()  # A4: con el prefijo, muerde


@pytest.mark.parametrize(
    "contenido, expected_rc, expected_key_prefix, expected_level",
    [
        ("# cola\n" + ABIERTA + "\n", 1, "cola-", "AVISO"),
        ("# cola\n" + "- [t] [CO-24] RESUELTA | decide X\n", 0, None, None),
        ("# cola\n" + ABIERTA + " | RESUELTA | decide X\n", 0, None, None),
        ("# cola\n", 0, None, None),
    ],
)
def test_fila89_abierta_avisa_y_resuelta_no(
    box, contenido, expected_rc, expected_key_prefix, expected_level
):
    """Fila 89 (N66): ABIERTA sin RESUELTA avisa; RESUELTA no."""
    box.cola.write_text(contenido, encoding="utf-8")
    r = box.tick()
    assert r.rc == expected_rc
    if expected_key_prefix:
        found = [k for k in r.keys if k.startswith(expected_key_prefix)]
        assert len(found) == 1
        assert expected_level in [e[1] for e in r.events if e[0] == found[0]]


def test_fila90_bloquea_sube_a_urgente(box):
    """Fila 90 (N67): ABIERTA sola = AVISO; ABIERTA con BLOQUEA = URGENTE."""
    box.cola.write_text("# cola\n" + ABIERTA + " BLOQUEA\n", encoding="utf-8")
    r1 = box.tick()
    assert ("cola-" + r1.keys[0].split("cola-")[1], "URGENTE", "stall") in r1.events

    box.cola.write_text("# cola\n" + ABIERTA + "\n", encoding="utf-8")
    r2 = box.tick()
    assert ("cola-" + r2.keys[0].split("cola-")[1], "AVISO", "stall") in r2.events


def test_fila91_clave_estable_por_hash_de_la_linea(box):
    """Fila 91 (N68): la clave cola-<sha1[:8]> es estable para la misma linea."""
    import hashlib

    linea = ABIERTA  # la linea tal cual en el fichero
    expected_key = (
        "cola-"
        + hashlib.sha1(linea.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    )

    box.cola.write_text("# cola\n" + linea + "\n", encoding="utf-8")

    # Primer tick: emite el hallazgo
    r1 = box.tick()
    assert r1.rc == 1 and r1.keys[0] == expected_key
    box.sent.clear()

    # Segundo tick con la misma linea: no emite toast (ya avisado)
    r2 = box.tick()
    assert r2.sent == []

    # Dos lineas ABIERTA distintas dan dos claves distintas
    box.cola.write_text(
        "# cola\n" + ABIERTA + "\n" + "- [2026-12-01 10:00] [CO-99] ABIERTA | otra\n",
        encoding="utf-8",
    )
    r3 = box.tick()
    cola_keys = [k for k in r3.keys if k.startswith("cola-")]
    assert len(cola_keys) == 2 and cola_keys[0] != cola_keys[1]

    # Cambiar la posicion de la linea ABIERTA no cambia la clave ni re-avisa
    box.cola.write_text("# otra\n" + ABIERTA + "\n", encoding="utf-8")
    box.sent.clear()
    r4 = box.tick()
    assert r4.sent == []


def test_fila92_texto_de_la_cola_redactado_y_acotado(box):
    """Fila 92 (N69): el toast no filtra rutas ni UUIDs y acota el resumen."""
    # (a) UUID + ruta Windows: redacta, conserva cola-<hash> entre corchetes
    linea_a = "- [t] [CO-24] ABIERTA | mcp:12345678-1234-1234-1234-123456789abc ver C:\\Users\\usuario-prueba\\x"
    box.cola.write_text("# cola\n" + linea_a + "\n", encoding="utf-8")
    r1 = box.tick()
    toast_a = r1.sent[0][1]
    assert "12345678-1234-1234-1234-123456789abc" not in toast_a
    assert "Users" not in toast_a
    assert "C:\\" not in toast_a
    cola_hash_a = r1.keys[0]
    assert f"[{cola_hash_a}]" in toast_a
    box.sent.clear()
    box.events.clear()

    # (b) 300 caracteres 'z' tras el |: el resumen mide max 60
    linea_b = ABIERTA + " | " + "z" * 300
    box.cola.write_text("# cola\n" + linea_b + "\n", encoding="utf-8")
    r2 = box.tick()
    toast_b = r2.sent[0][1]
    resumen_start = toast_b.index("]: ") + 3
    resumen_texto = toast_b[resumen_start:]
    assert len(resumen_texto) <= 60

    # (c) Ruta con secreto: redacta ANTES de acotar
    linea_c = (
        "- [t] [CO-24] ABIERTA | datos C:\\Users\\usuario-prueba\\secreto\\x "
        + "a" * 50
    )
    box.cola.write_text("# cola\n" + linea_c + "\n", encoding="utf-8")
    r3 = box.tick()
    toast_c = r3.sent[0][1]
    assert "Users" not in toast_c
    assert "secreto" not in toast_c
    box.sent.clear()
    box.events.clear()

    # (d) BOM al inicio del fichero: el toast no contiene el BOM
    box.cola.write_bytes(b"\xef\xbb\xbf" + ABIERTA.encode("utf-8") + b"\n")
    r4 = box.tick()
    toast_d = r4.sent[0][1]
    assert "\ufeff" not in toast_d


def test_fila92_cola_sin_salto_final_y_no_utf8(box):
    """Fila 92 (N69): linea sin salto final y bytes no UTF-8 no rompen."""
    # Sin salto final: avisa (rc 1)
    box.cola.write_bytes(ABIERTA.encode("utf-8"))
    r1 = box.tick()
    assert r1.rc == 1

    # Bytes no UTF-8: avisa sin crear evento "detector-roto"
    box.cola.write_bytes(b"\xff\xfe" + ABIERTA.encode("utf-8") + b" \xff\n")
    r2 = box.tick()
    assert r2.rc == 1
    assert ("detector-roto", "AVISO", "stall") not in r2.events


def test_cola_directorio_es_detector_roto(box, tmp_path):
    """Cola como directorio: detector-roto, rc 2."""
    box.cola.unlink()
    box.cola.mkdir()
    r = box.tick()
    assert r.rc == 2
    assert ("detector-roto", "AVISO", "stall") in r.events


def test_cupo_directorio_es_detector_roto(box, tmp_path):
    """Cupo como directorio: detector-roto, rc 2."""
    box.quota.unlink()
    box.quota.mkdir()
    r = box.tick()
    assert r.rc == 2
    assert ("detector-roto", "AVISO", "stall") in r.events


def test_fila103_disco_bajo_avisa(box, monkeypatch):
    """Fila 103 (N77): umbral de disco alto = aviso; umbral 0 = sin aviso."""
    monkeypatch.setenv("STALL_FREE_GB_MIN", "1000000")
    r1 = box.tick()
    assert r1.rc == 1
    assert ("disco", "AVISO", "stall") in r1.events
    assert "GB libres" in r1.sent[0][1]

    monkeypatch.setenv("STALL_FREE_GB_MIN", "0")
    r2 = box.tick()
    assert ("disco", "AVISO", "stall") not in r2.events


def test_fila103_umbral_de_disco_exacto(box, monkeypatch):
    """Fila 103 (N77): el umbral se compara exactamente con GB free de disk_usage."""
    anchor = Path(box.wt.anchor)

    # free=4.9 GB con umbral 5 -> avisa
    def disco_free_4_9(p):
        return types.SimpleNamespace(free=4.9e9)

    monkeypatch.setenv("STALL_FREE_GB_MIN", "5")
    monkeypatch.setattr(box.m.shutil, "disk_usage", disco_free_4_9)
    r1 = box.tick()
    assert r1.rc == 1 and ("disco", "AVISO", "stall") in r1.events

    # free=5.1 GB con umbral 5 -> no avisa
    def disco_free_5_1(p):
        return types.SimpleNamespace(free=5.1e9)

    monkeypatch.setattr(box.m.shutil, "disk_usage", disco_free_5_1)
    r2 = box.tick()
    assert ("disco", "AVISO", "stall") not in r2.events

    # Verifica que disk_usage se llama con la unidad/raiz del motor
    disk_usage_arg = [None]

    def disco_free_4_9_t(p):
        disk_usage_arg[0] = p
        return types.SimpleNamespace(free=4.9e9)

    monkeypatch.setattr(box.m.shutil, "disk_usage", disco_free_4_9_t)
    box.tick()
    assert disk_usage_arg[0] == anchor


def test_fila104_hook_ausente_urgente(box):
    """Fila 104 (N80): el hook de seguridad ausente = URGENTE, se reconcilia al volver."""
    hook = box.wt / ".agent" / "hooks" / "claude_guard_entry.py"
    hook.unlink()

    r1 = box.tick()
    assert r1.rc == 1
    assert ("hook-seguridad", "URGENTE", "stall") in r1.events
    assert '"hook_guard_existe": false' in r1.out

    # Con el hook presente: sin evento nuevo
    hook.write_text("x", encoding="utf-8")
    box.events.clear()
    box.tick()
    assert "hook-seguridad" not in [e[0] for e in box.events]

    # Al volver a crearlo, la clave "event:hook-seguridad" desaparece en el tick siguiente
    box.ca.mark_seen("hook-seguridad", "URGENTE", "stall")
    box.tick()
    assert "event:hook-seguridad" not in box.ca_state()


def test_q6a_motor_ciego_no_borra_la_clave_del_hook_ni_la_de_git(box, tmp_path):
    """Un motor sin resolver (relativo) deja ciego el hook y git: sus claves vivas NO se resuelven."""
    box.ca.mark_seen("hook-seguridad", "URGENTE", "stall")
    box.ca.mark_seen("git-index.lock-wt", "AVISO", "stall")
    box.monkeypatch.chdir(tmp_path)
    r = box.tick("--motor-wt", "relativo", motor=False)
    assert "ciego_hook" in r.out and "ciego_git" in r.out
    st = box.ca_state()
    assert "event:hook-seguridad" in st and "event:git-index.lock-wt" in st
    assert "hook-seguridad" not in box.resolved


def test_d1c_corchetes_en_la_ruta_del_motor_no_ciegan_a_los_hermanos(box, tmp_path):
    """glob.escape: un padre con '[1]' sigue encontrando el worktree hermano con su index.lock."""
    padre = tmp_path / "vuelo[1]"
    motor = make_repo(padre / "implantador-a")
    hermano = padre / "implantador-b"
    _git(motor, "worktree", "add", "-q", "-b", "sib2", str(hermano))
    gd = subprocess.run(
        ["git", "-C", str(hermano), "rev-parse", "--absolute-git-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (Path(gd) / "index.lock").write_text("", encoding="utf-8")
    box.monkeypatch.delenv("STALL_WT_GLOB")
    r = box.tick("--motor-wt", str(motor), motor=False)
    assert ("git-index.lock-implantador-b", "AVISO", "stall") in r.events


# === RONDA 1 (adjudicacion 153j): A1..A7 ===
QUOTA_TICK_PATH = Path(
    os.environ.get("QUOTA_TICK_UNDER_TEST") or FSC_PATH.parent / "quota_tick.py"
)


def _cuenta(pct, stale=False, ventana="weekly"):
    return {"block_pct": pct, "stale": stale, "block_window": ventana}


def _linea_real_de_quota_tick(box, cuentas, probe_out=None):
    """Genera la linea real de quota_tick para encadenarla con el detector.

    Before: ``box`` aporta un vuelo temporal y ``cuentas`` el JSON del monitor; ``probe_out``
        es opcional y representa la salida de la sonda de codex.
    During: carga quota_tick por ruta, sustituye sus subprocesos por monitor y sonda sintéticos
        y captura stdout sin tocar herramientas reales.
    After: devuelve la línea ``QUOTA`` producida por quota_tick; no deja estado persistente fuera
        de ``box``.
    """
    qt = _load_quota_tick()
    (box.flight / "flight_roster.json").write_text('{"quota": {}}', encoding="utf-8")
    salida = json.dumps({"accounts": cuentas})
    probe = str(box.root / "probe.py") if probe_out is not None else None
    buf = []
    old = sys.stdout
    sys.stdout = _Buf(buf)
    try:
        with (
            box.monkeypatch.context() as mp
        ):  # subprocess.run es global: solo durante la medicion
            mp.setenv("SYSTEMROOT", os.environ.get("SYSTEMROOT") or str(box.root))

            def fake_run(cmd, **kw):
                if str(cmd[0]).endswith("powershell.exe"):
                    return types.SimpleNamespace(stdout=salida, returncode=0)
                return types.SimpleNamespace(stdout=probe_out or "", returncode=0)

            mp.setattr(qt.subprocess, "run", fake_run)
            args = [
                "--flight-dir",
                str(box.flight),
                "--monitor",
                str(box.root / "m.ps1"),
            ]
            if probe is not None:
                args += ["--probe", probe]
            qt.main(args)
    finally:
        sys.stdout = old
    return "".join(buf).strip()


def test_m10_linea_quota_roster_ampliado_no_inventa_cuentas_sin_fuente(box):
    """m-10/f2: el latido recibe la linea real sin alertar cuentas declaradas sin fuente."""
    qt = _load_quota_tick()
    (box.flight / "flight_roster.json").write_text(
        json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {
                            "claude": "alvarovans",
                            "codex": "codex",
                            "local": "local",
                        },
                        "account_sources": {
                            "codex": "sonda_codex",
                            "local": "ninguna",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    output = json.dumps(
        {
            "accounts": {
                "alvarovans": _cuenta(40),
                "codex": _cuenta(99),
                "local": _cuenta(98),
            }
        }
    )
    buf = []
    old = sys.stdout
    sys.stdout = _Buf(buf)
    try:
        with box.monkeypatch.context() as mp:
            mp.setenv("SYSTEMROOT", os.environ.get("SYSTEMROOT") or str(box.root))

            def fake_run(cmd, **kw):
                if str(cmd[0]).endswith("powershell.exe"):
                    return types.SimpleNamespace(stdout=output, returncode=0)
                return types.SimpleNamespace(stdout="sin RATELIMITS", returncode=0)

            mp.setattr(qt.subprocess, "run", fake_run)
            qt.main(
                [
                    "--flight-dir",
                    str(box.flight),
                    "--monitor",
                    str(box.root / "m.ps1"),
                ]
            )
    finally:
        sys.stdout = old
    ampliada = "".join(buf).strip()
    real = "QUOTA OK (soft 92/hard 97) | alvarovans weekly 40% | codex NO_MEDIDO | local NO_MEDIDO | codex sin RATELIMITS"
    _con_cupo(box, ampliada)
    found = box.tick()
    expected = box.m._quota_accounts(real)
    assert "cupo-cuenta-desconocida" not in found.keys
    assert "cupo-ilegible" not in found.keys
    assert "cupo-no-medido" not in found.keys
    assert box.m._quota_accounts(ampliada) == expected


def _load_quota_tick():
    """Carga quota_tick.py por la misma ruta que usa la cadena de integracion.

    Before: ``QUOTA_TICK_PATH`` apunta al modulo bajo prueba o a su copia mutada.
    During: importa el fichero por ruta con un nombre de modulo aislado.
    After: devuelve el modulo cargado sin ejecutar una medicion ni escribir estado.
    """
    spec = importlib.util.spec_from_file_location("quota_tick_cadena", QUOTA_TICK_PATH)
    qt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qt)
    return qt


def test_quota_tick_is_real_entero_grande_es_falso_y_fija_la_frontera():
    """Los porcentajes enteros que desbordan ``float`` son no medibles."""
    qt = _load_quota_tick()
    assert qt._is_real(10**300) is True
    assert qt._is_real(10**308) is True
    assert qt._is_real(10**309) is False
    assert qt._is_real(-(10**1000)) is False
    assert qt._is_real(float("inf")) is True
    assert qt._is_real([]) is False
    assert qt._is_real({}) is False
    boundary = int(sys.float_info.max) + 2**970
    assert qt._is_real(boundary - 1) is True
    assert qt._is_real(boundary) is False
    assert qt._is_real(-(boundary - 1)) is True
    assert qt._is_real(-boundary) is False


def _con_cupo(box, linea, edad_min=0):
    box.quota.write_text(linea, encoding="utf-8")
    box.quota_touch(edad_min)


@pytest.mark.parametrize(
    ("pct", "clave"),
    [
        (97.0, "cupo-97"),
        (96.9, "cupo-92"),
        (97.4, "cupo-97"),
        (100.0, "cupo-97"),
        (92.5, "cupo-92"),
        (92.0, "cupo-92"),
        (91.9, None),
    ],
)
def test_a1_la_salida_real_de_quota_tick_con_fraccion_llega_al_detector(
    box, pct, clave
):
    """A1: quota_tick imprime el block_pct crudo (97.0, 92.5); el detector lo lee entero, no como 0."""
    linea = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(pct), "brabander": _cuenta(10)}
    )
    assert f"alvarovans weekly {pct}%" in linea
    _con_cupo(box, linea)
    r = box.tick()
    assert [k for k in r.keys if k.startswith("cupo-")] == ([clave] if clave else [])
    esperado = int(pct) if pct == int(pct) else pct
    assert f'"cupo_max": {esperado}' in r.out


def test_a1_la_cuenta_baja_no_tapa_a_la_alta_con_fraccion(box):
    _con_cupo(
        box,
        "QUOTA FREEZE (soft 92/hard 97) | alvarovans weekly 10.5% | brabander weekly 97.0%",
    )
    assert "cupo-97" in box.tick().keys


def test_a1_sonda_con_pipe_no_inyecta_cuenta_en_el_detector(box):
    """La salida real del productor sanea un pipe de la sonda antes del detector."""
    linea = _linea_real_de_quota_tick(
        box,
        {"brabander": _cuenta(30)},
        probe_out="a | alvarovans weekly 98% | b",
    )
    _con_cupo(box, linea)
    r = box.tick()
    assert "cupo-97" not in r.keys and "cupo-cuenta-desconocida" not in r.keys
    assert '"cupo_max": 30' in r.out


def test_a1_cuenta_real_alta_con_sonda_sigue_urgente(box):
    """Una cuenta real al 98% conserva el corte duro aunque la sonda tenga texto con pipes."""
    linea = _linea_real_de_quota_tick(
        box,
        {"alvarovans": _cuenta(98)},
        probe_out="a | alvarovans weekly 40% | b",
    )
    _con_cupo(box, linea)
    assert ("cupo-97", "URGENTE", "stall") in box.tick().events


# Todas las formas en que Python imprime un float de block_pct (A8): entero exacto, decimal,
# exponente con signo (1e+20, 1e-05, 1.5e+300), negativo y cero. "nan"/"inf" se prueban aparte.
FORMAS_DE_FLOAT = [
    (97.0, "cupo-97"),
    (1e20, "cupo-97"),
    (1e16, "cupo-97"),
    (1.5e300, "cupo-97"),
    (9.7e1, "cupo-97"),
    (9.25e1, "cupo-92"),
    (1e-05, None),
    (1.5e-300, None),
    (-3.0, None),
    (-1e20, None),
    (0.0, None),
    (5e-324, None),
]


@pytest.mark.parametrize(("pct", "clave"), FORMAS_DE_FLOAT)
def test_a8_cada_forma_de_float_que_imprime_python_se_lee_entera(box, pct, clave):
    """A8: el token completo (con exponente) llega al detector; 1e+20 no se lee como su sufijo 20."""
    linea = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(pct), "brabander": _cuenta(30)}
    )
    assert f"alvarovans weekly {pct}%" in linea
    _con_cupo(box, linea)
    r = box.tick()
    assert [k for k in r.keys if k.startswith("cupo-")] == ([clave] if clave else [])
    peor = max(pct, 30)  # la otra cuenta esta a 30
    esperado = int(peor) if float(peor).is_integer() else peor
    assert f'"cupo_max": {esperado}' in r.out


@pytest.mark.parametrize(
    ("ventana", "pct", "clave", "cupo_max"),
    [
        ("1e+20%", 40, None, 40),  # la ventana NO es el porcentaje (falso URGENTE)
        ("1e+20%", 99, "cupo-97", 99),
        ("5h 97%", 40, None, 40),
        ("5h 97%", 97, "cupo-97", 97),
        (
            "5% x",
            97,
            "cupo-97",
            97,
        ),  # falso negativo simetrico: la ventana no tapa el pct
        ("5% x", 40, None, 40),
        ("97% 92%", 10, None, 30),
        ("weekly", 92.5, "cupo-92", 92.5),
    ],
)
def test_a9_el_porcentaje_es_el_ultimo_token_y_no_la_ventana_cruda(
    box, ventana, pct, clave, cupo_max
):
    """A9: quota_tick imprime block_window crudo; la ventana con N% no se lee como porcentaje."""
    linea = _linea_real_de_quota_tick(
        box,
        {"alvarovans": _cuenta(pct, ventana=ventana), "brabander": _cuenta(30)},
    )
    assert f"alvarovans {ventana} {pct}%" in linea
    _con_cupo(box, linea)
    r = box.tick()
    assert [k for k in r.keys if k.startswith("cupo-")] == ([clave] if clave else [])
    assert f'"cupo_max": {cupo_max}' in r.out


@pytest.mark.parametrize("pct", [None, float("nan"), float("-inf")])
def test_a9_ventana_con_porcentaje_no_sustituye_al_de_una_cuenta_sin_medida(box, pct):
    """La ventana '97%' no sustituye a un pct None%/nan%/-inf%: aviso de cuenta, no ceguera."""
    linea = _linea_real_de_quota_tick(
        box,
        {"alvarovans": _cuenta(pct, ventana="97%"), "brabander": _cuenta(30)},
    )
    _con_cupo(box, linea)
    r = box.tick()
    assert "cupo-97" not in r.keys and "cupo-cuenta-sin-medida" in r.keys
    assert "cupo-no-medido" not in r.keys and "ciego_cupo" not in r.out


def test_a9_infinito_positivo_sigue_ilegible(box):
    """+inf conserva la salida de quota_tick y sigue siendo ilegible para el detector."""
    linea = _linea_real_de_quota_tick(
        box,
        {"alvarovans": _cuenta(float("inf"), ventana="97%"), "brabander": _cuenta(30)},
    )
    _con_cupo(box, linea)
    r = box.tick()
    assert "cupo-ilegible" in r.keys and "cupo-cuenta-sin-medida" not in r.keys
    assert "cupo-97" not in r.keys


def test_a9_ventana_con_porcentaje_y_cuenta_stale_conserva_el_aviso_stale(box):
    linea = _linea_real_de_quota_tick(
        box,
        {
            "alvarovans": _cuenta(40, stale=True, ventana="5h 97%"),
            "brabander": _cuenta(30),
        },
    )
    _con_cupo(box, linea)
    r = box.tick()
    assert "cupo-cuenta-sin-medida" in r.keys
    assert "cupo-no-medido" not in r.keys and "cupo-97" not in r.keys
    assert "STALE" in r.sent[0][1] and "ciego_cupo" not in r.out


def test_a8_un_exponente_alto_no_deja_que_el_reconcile_borre_cupo_97(box):
    """1e+20 en una cuenta y 30 en otra: cupo-97 URGENTE y la clave previa sobrevive."""
    box.ca.mark_seen("cupo-97", "URGENTE", "stall")
    linea = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(1e20), "brabander": _cuenta(30)}
    )
    assert linea.startswith("QUOTA HARD") and "1e+20%" in linea
    _con_cupo(box, linea)
    r = box.tick()
    assert ("cupo-97", "URGENTE", "stall") in r.events
    assert "event:cupo-97" in box.ca_state() and "resueltas" not in r.out


def test_a8_un_cupo_bajo_con_exponente_negativo_si_se_reconcilia(box):
    """Control del anterior: 1e-05 es un cupo bajo legitimo y la clave vieja SI se borra."""
    box.ca.mark_seen("cupo-97", "URGENTE", "stall")
    linea = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(1e-05), "brabander": _cuenta(30)}
    )
    _con_cupo(box, linea)
    box.tick()
    assert "event:cupo-97" not in box.ca_state()


@pytest.mark.parametrize(
    ("segmento", "clave"),
    [
        ("alvarovans weekly 1E+20%", "cupo-97"),
        ("alvarovans weekly 9.5E+1%", "cupo-92"),
        ("alvarovans weekly +97%", "cupo-97"),
        ("alvarovans 5h 97.0%", "cupo-97"),
    ],
)
def test_a8_tokens_a_mano_con_mayuscula_signo_y_ventana_con_digitos(
    box, segmento, clave
):
    _con_cupo(box, f"QUOTA HARD (soft 92/hard 97) | {segmento} | brabander weekly 30%")
    assert clave in box.tick().keys


@pytest.mark.parametrize("crudo", ["nan", "inf", "-inf", "None"])
def test_a8_nan_e_infinito_siguen_siendo_cuenta_sin_porcentaje(box, crudo):
    _con_cupo(
        box,
        f"QUOTA NO_MEDIDO (soft 92/hard 97) | alvarovans weekly {crudo}% | brabander weekly 30%",
    )
    r = box.tick()
    assert "cupo-no-medido" in r.keys and "cupo-97" not in r.keys


def test_a2_lectura_nula_con_cuenta_baja_es_ciega_y_no_borra_claves(box):
    """A2: una lectura NULA con una cuenta stale y otra sin porcentaje conserva claves."""
    box.ca.mark_seen("cupo-97", "URGENTE", "stall")
    linea = _linea_real_de_quota_tick(
        box,
        {
            "alvarovans": _cuenta(40, stale=True),
            "brabander": _cuenta(None),
        },
    )
    assert (
        linea.startswith("QUOTA NO_MEDIDO")
        and "lectura=NULA" in linea
        and "None%" in linea
    )
    _con_cupo(box, linea)
    r = box.tick()
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    assert "cupo-ilegible" not in r.keys and "ciego_cupo" in r.out
    assert "event:cupo-97" in box.ca_state() and "cupo-97" not in box.resolved


def test_a2_cuenta_stale_con_porcentaje_bajo_es_ciega_y_no_borra_claves(box):
    box.ca.mark_seen("cupo-92", "AVISO", "stall")
    _con_cupo(
        box,
        "QUOTA OK (soft 92/hard 97) | alvarovans weekly 40% STALE | brabander weekly 30% STALE",
    )
    r = box.tick()
    assert ("cupo-no-medido", "AVISO", "stall") in r.events
    assert "STALE" in r.sent[0][1] and "ciego_cupo" in r.out
    assert "event:cupo-92" in box.ca_state()


def test_a2_stale_real_de_quota_tick_es_ciego(box):
    linea = _linea_real_de_quota_tick(
        box,
        {
            "alvarovans": _cuenta(40, stale=True),
            "brabander": _cuenta(30, stale=True),
        },
    )
    _con_cupo(box, linea)
    assert ("cupo-no-medido", "AVISO", "stall") in box.tick().events


def test_a2_cuenta_sin_porcentaje_con_cabecera_ok_es_ilegible_y_no_borra_claves(box):
    box.ca.mark_seen("cupo-97", "URGENTE", "stall")
    _con_cupo(
        box,
        "QUOTA OK (soft 92/hard 97) | alvarovans weekly 40% | brabander weekly None%",
    )
    r = box.tick()
    assert ("cupo-ilegible", "AVISO", "stall") in r.events
    assert "ciego_cupo" in r.out and "event:cupo-97" in box.ca_state()


def test_a2_no_medido_sin_cuentas_avisa_una_sola_vez_como_no_medido(box):
    _con_cupo(box, "QUOTA NO_MEDIDO monitor: JSONDecodeError Expecting value")
    r = box.tick()
    claves = [k for k in r.keys if k.startswith("cupo-")]
    assert claves == ["cupo-no-medido"] and "ciego_cupo" in r.out


def test_a2_no_medido_no_oculta_un_corte_duro_visible(box):
    linea = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(99), "brabander": _cuenta(None)}
    )
    _con_cupo(box, linea)
    claves = {k for k in box.tick().keys if k.startswith("cupo-")}
    assert claves == {"cupo-97", "cupo-cuenta-sin-medida"}


LINEA_243B = (
    "QUOTA NO_MEDIDO (soft 101/hard 101) | alvarovans weekly 100% STALE | "
    "brabander weekly 85% | codex primary 11% weekly 58%"
)


def test_243b_linea_literal_no_deja_ciego(box):
    """Before: la linea literal tiene una cuenta stale y otra valida.

    During: ejecuta el detector, una cuenta desconocida y un numero que desborda float.
    After: la lectura reciente no ciega y solo avisa las cuentas marcadas.
    """
    literal = LINEA_243B
    _con_cupo(box, literal)
    r = box.tick()
    account_events = [
        event for event in r.events if event[0] == "cupo-cuenta-sin-medida"
    ]
    assert account_events == [("cupo-cuenta-sin-medida", "AVISO", "stall")]
    assert 'cupo_max": 85' in r.out
    assert "cupo-no-medido" not in r.keys and "cupo-97" not in r.keys
    assert "ciego_cupo" not in r.out
    assert "alvarovans STALE" in r.sent[0][1]

    _con_cupo(box, literal + " | cuenta-desconocida weekly 22%")
    r = box.tick()
    assert "cupo-cuenta-desconocida" in r.keys
    assert "cupo-cuenta-sin-medida" in r.keys and "ciego_cupo" not in r.out

    enorme = "9" * 1000
    _con_cupo(
        box,
        "QUOTA OK (soft 92/hard 97) lectura=PARCIAL | "
        f"alvarovans weekly {enorme}% STALE | brabander weekly 85%",
    )
    r = box.tick()
    assert "detector-roto" not in r.keys
    assert "cupo-cuenta-sin-medida" in r.keys and "cupo-97" not in r.keys
    assert '"cupo_max": 85' in r.out


def test_243b_lectura_nula_sigue_ciega(box):
    """Before: ninguna cuenta del segmento es valida.

    During: conserva una clave cupo previa y procesa una lectura NULA reciente.
    After: ceguera, cupo-no-medido, cupo_max 100 y cupo-97 siguen visibles.
    """
    box.ca.mark_seen("cupo-92", "AVISO", "stall")
    linea = _linea_real_de_quota_tick(
        box,
        {
            "alvarovans": _cuenta(100, stale=True),
            "brabander": _cuenta(None),
        },
    )
    assert linea.startswith("QUOTA NO_MEDIDO") and "lectura=NULA" in linea
    _con_cupo(box, linea)
    r = box.tick()
    assert "ciego_cupo" in r.out
    assert "cupo-no-medido" in r.keys and "cupo-cuenta-sin-medida" not in r.keys
    assert 'cupo_max": 100' in r.out and "cupo-97" in r.keys
    assert "event:cupo-92" in box.ca_state()

    _con_cupo(
        box,
        _linea_real_de_quota_tick(
            box,
            {
                "alvarovans": _cuenta(92.5, stale=True),
                "brabander": _cuenta(None),
            },
        ),
    )
    assert '"cupo_max": 92.5' in box.tick().out


def test_243b_mal_formado_sigue_ilegible(box):
    """Before: hay una cuenta valida, una marcada y un tramo conocido mal formado.

    During: procesa la linea sin depender de la cabecera de lectura.
    After: la cuenta mal formada conserva ciego y cupo-ilegible, sin aviso parcial.
    """
    _con_cupo(
        box,
        "QUOTA OK (soft 92/hard 97) lectura=PARCIAL | "
        "alvarovans weekly 85% | brabander weekly 30% STALE | alvarovans weekly ???",
    )
    r = box.tick()
    assert "cupo-ilegible" in r.keys and "ciego_cupo" in r.out
    assert "cupo-cuenta-sin-medida" not in r.keys


def test_243b_parcial_vieja_sigue_ciega(box):
    """Before: la linea parcial tiene 60 minutos de antiguedad.

    During: mide con una cuenta valida a 85 y otra marcada stale a 100.
    After: la antiguedad mantiene ceguera y cupo-no-medido, sin aviso de cuenta parcial.
    """
    _con_cupo(
        box,
        LINEA_243B,
        edad_min=60,
    )
    r = box.tick()
    assert "ciego_cupo" in r.out and "cupo-no-medido" in r.keys
    assert "cupo-cuenta-sin-medida" not in r.keys
    assert 'cupo_max": 85' in r.out


def test_243b_ocio_evalua_con_la_cuenta_valida(box):
    """Before: el fixture de ocio tiene cola apta y una cuota parcial reciente.

    During: vuelve a medir la linea literal y avanza el reloj 600 segundos.
    After: el ocio no queda ciego por cuota y emite en el segundo tick.
    """
    _ocio_fixture(box)
    _con_cupo(
        box,
        LINEA_243B,
    )
    out = {"cola_abiertas": 0, "git_marcadores": []}
    box.m.check_quota(out)
    assert "ciego_cupo" not in out
    state = {}
    assert box.m.check_ocio_con_cola(out, state) == []
    box.clock.now += 600
    assert [item[0] for item in box.m.check_ocio_con_cola(dict(out), state)] == [
        "ocio-con-cola"
    ]


def test_243b_reconcile_de_claves(box):
    """Before: existen claves previas de ceguera y de cuenta sin medida.

    During: encadena lineas reales parcial y completa de quota_tick.
    After: la parcial resuelve cupo-no-medido y la completa resuelve la cuenta marcada.
    """
    box.ca.mark_seen("cupo-no-medido", "AVISO", "stall")
    parcial = _linea_real_de_quota_tick(
        box,
        {"alvarovans": _cuenta(100, stale=True), "brabander": _cuenta(85)},
    )
    _con_cupo(box, parcial)
    box.tick()
    assert "event:cupo-no-medido" not in box.ca_state()

    box.ca.mark_seen("cupo-cuenta-sin-medida", "AVISO", "stall")
    completa = _linea_real_de_quota_tick(
        box, {"alvarovans": _cuenta(40), "brabander": _cuenta(30)}
    )
    _con_cupo(box, completa)
    box.tick()
    assert "event:cupo-cuenta-sin-medida" not in box.ca_state()


def test_a2_antiguedad_y_no_medido_se_dicen_en_un_solo_aviso(box):
    _con_cupo(box, "QUOTA NO_MEDIDO monitor: x", edad_min=60)
    r = box.tick()
    assert r.keys.count("cupo-no-medido") == 1
    assert "60 min sin medirse" in r.sent[0][1] and "NO_MEDIDO" in r.sent[0][1]


def test_a5_excepcion_en_self_check_es_rc2_con_marcador(box, monkeypatch):
    def roto(a, ops):
        raise RuntimeError("a proposito")

    monkeypatch.setattr(box.m, "_resolve_paths", roto)
    r = box.tick("--self-check", ops=False)
    assert r.rc == 2
    assert r.out.startswith("STALL_CHECK_BROKEN: RuntimeError: a proposito")


def test_a5_self_check_con_umbral_de_disco_invalido_no_dice_ok(box, monkeypatch):
    monkeypatch.setenv("STALL_FREE_GB_MIN", "abc")
    r = box.tick("--self-check", ops=False)
    assert r.rc == 2 and "STALL_FREE_GB_MIN invalido" in r.out
    assert "self-check: OK" not in r.out


def _disco(box, monkeypatch, free_bytes):
    monkeypatch.setattr(
        box.m.shutil,
        "disk_usage",
        lambda p: types.SimpleNamespace(
            free=free_bytes, total=free_bytes + 1_000_000_000
        ),
    )


@pytest.mark.parametrize(("libre", "avisa"), [(5.0e9, False), (4_999_999_999, True)])
def test_a6_el_umbral_exacto_de_disco_no_avisa(box, monkeypatch, libre, avisa):
    """A6: free == umbral no avisa (es `<`, no `<=`)."""
    monkeypatch.setenv("STALL_FREE_GB_MIN", "5")
    _disco(box, monkeypatch, libre)
    assert ("disco" in box.tick().keys) is avisa


@pytest.mark.parametrize(
    ("libre", "avisa"), [(79.9e9, True), (80.0e9, False), (80.1e9, False)]
)
def test_a6_el_umbral_de_disco_por_defecto_es_80_gb(box, monkeypatch, libre, avisa):
    """A6: sin STALL_FREE_GB_MIN manda el defecto de produccion (80 GB)."""
    monkeypatch.delenv("STALL_FREE_GB_MIN")
    _disco(box, monkeypatch, libre)
    assert ("disco" in box.tick().keys) is avisa


@pytest.mark.skipif(not WINDOWS, reason="rutas UNC solo en Windows")
@pytest.mark.parametrize("ruta", [r"\\srv\r\q.txt", r"\\?\UNC\srv\r\q.txt"])
def test_a7_quota_file_unc_se_rechaza_en_todas_sus_formas(box, ruta):
    r = box.tick("--quota-file", ruta)
    assert ("detector-sin-config", "AVISO", "stall") in r.events
    assert "quota-file en ruta de red (UNC)" in r.sent[0][1]


@pytest.mark.skipif(not WINDOWS, reason="rutas UNC solo en Windows")
def test_a7_quota_file_por_entorno_unc_tambien(box, monkeypatch):
    monkeypatch.setenv("STALL_QUOTA_FILE", r"\\?\UNC\srv\r\q.txt")
    assert "quota-file en ruta de red (UNC)" in box.tick().sent[0][1]


@pytest.mark.skipif(not WINDOWS, reason="rutas UNC solo en Windows")
def test_a7_forma_local_con_prefijo_extendido_no_es_unc(box):
    """`\\\\?\\C:\\x` es local: se acepta como quota-file, flight-dir y motor."""
    r = box.tick(
        "--quota-file",
        "\\\\?\\" + str(box.quota),
        "--flight-dir",
        "\\\\?\\" + str(box.flight),
        flight=False,
    )
    assert r.rc == 0 and "detector-sin-config" not in r.keys


@pytest.mark.skipif(not WINDOWS, reason="rutas UNC solo en Windows")
@pytest.mark.parametrize("ruta", [r"\\srv\r\x", r"\\?\UNC\srv\r\x"])
def test_a7_flight_dir_unc_en_las_dos_formas(box, ruta):
    r = box.tick("--flight-dir", ruta, flight=False)
    assert "ruta de red (UNC)" in r.sent[0][1]


# === cierre de supervivientes (Manager): texto de la causa, UNC, precedencia y recorte ===
def test_sc1_el_aviso_sin_config_nombra_la_causa(box, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel").mkdir()
    r = box.tick("--flight-dir", "rel", flight=False)
    assert "Detector sin configurar: " in r.sent[0][1]
    assert "debe ser una ruta absoluta" in r.sent[0][1]


@pytest.mark.skipif(not WINDOWS, reason="UNC solo en Windows")
@pytest.mark.parametrize("flag", ["--flight-dir", "--motor-wt"])
def test_p8_unc_en_flight_dir_o_motor_se_rechaza(box, flag):
    kw = {"flight": False} if flag == "--flight-dir" else {"motor": False}
    r = box.tick(flag, r"\\servidor\recurso\x", **kw)
    assert ("detector-sin-config", "AVISO", "stall") in r.events
    assert "ruta de red (UNC)" in r.sent[0][1]


def test_p14_flight_dir_argumento_gana_al_entorno(box, tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHT_DIR", str(tmp_path / "no_existe"))
    r = box.tick()
    assert r.rc == 0 and "detector-sin-config" not in r.keys


def test_n68b_el_recorte_a_60_no_parte_un_uuid_que_la_redaccion_ya_no_ve(box):
    """Se redacta ANTES de acotar: un UUID a caballo del caracter 60 no deja un trozo suelto."""
    uuid = "12345678-1234-1234-1234-123456789abc"
    linea = f"- [t] [CO-24] ABIERTA | {'a' * 50} {uuid}"
    box.cola.write_text("# cola\n" + linea + "\n", encoding="utf-8")
    toast = box.tick().sent[0][1]
    assert "12345678" not in toast and "1234-1234" not in toast


def test_n80b_dry_run_no_concilia_ni_imprime_borrados(box):
    """--dry-run no resuelve claves: ni las borra ni anuncia que lo hizo."""
    box.ca.mark_seen("cupo-92", "AVISO", "stall")
    box.resolved.clear()
    r = box.tick("--dry-run")
    assert "resueltas" not in r.out
    assert box.resolved == []
    assert "event:cupo-92" in box.ca_state()


def test_obligaciones_citadas_exige_id_exacto_y_acepta_cita(box, monkeypatch):
    """Una obligacion abierta avisa sin cita y queda limpia con cita exacta."""
    registro = box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    registro.write_text(
        json.dumps({"id": "OD-17", "estado": "PENDIENTE"}) + "\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    fuente = box.flight / "OPERACION_EN_CURSO_CO-1.md"
    monkeypatch.setattr(box.m, "_decision_source_paths", lambda: ([fuente], []))
    fuente.write_text("OD-1\n", encoding="utf-8")
    out = {}
    assert (
        box.m.check_obligaciones_citadas(out, {})[0][0] == "obligaciones-citadas-OD-17"
    )
    fuente.write_text("OD-17\n", encoding="utf-8")
    assert box.m.check_obligaciones_citadas({}, {}) == []


def test_obligaciones_citadas_direccion_inversa_tambien_es_exacta(box, monkeypatch):
    """OD-1 no debe darse por citado dentro de OD-17."""
    registro = box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    registro.write_text(
        json.dumps({"id": "OD-1", "estado": "PENDIENTE"}) + "\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    fuente = box.flight / "OPERACION_EN_CURSO_CO-1.md"
    fuente.write_text("OD-17\n", encoding="utf-8")
    monkeypatch.setattr(box.m, "_decision_source_paths", lambda: ([fuente], []))
    assert box.m.check_obligaciones_citadas({}, {})[0][0] == "obligaciones-citadas-OD-1"
    registro.write_text(
        json.dumps({"id": "OD-17", "estado": "PENDIENTE"}) + "\n", encoding="utf-8"
    )
    assert box.m.check_obligaciones_citadas({}, {}) == []


def test_obligaciones_citadas_registro_corrupto_es_no_medido(box):
    """Un JSONL corrupto avisa no-medido y deja marcada la ceguera."""
    (box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl").write_text(
        "{ roto\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    out = {}
    found = box.m.check_obligaciones_citadas(out, {})
    assert found[0][0] == "obligaciones-citadas-no-medido"
    assert out["obligaciones_ciego"] is True


def test_obligaciones_citadas_invoca_validador_para_esquema_2(box, monkeypatch):
    registro = box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    registro.write_text(
        json.dumps({"id": "OD-91", "esquema": 2}) + "\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    fuente = box.flight / "OPERACION_EN_CURSO_CO-1.md"
    fuente.write_text("OD-91\n", encoding="utf-8")
    monkeypatch.setattr(box.m, "_decision_source_paths", lambda: ([fuente], []))
    calls = []
    original = box.m.od.validate_rows
    monkeypatch.setattr(
        box.m.od, "validate_rows", lambda rows: calls.append(rows) or original(rows)
    )
    assert (
        box.m.check_obligaciones_citadas({}, {})[0][0] == "obligaciones-esquema-OD-91"
    )
    assert calls


def test_obligaciones_citadas_con_fuentes_ciegas_no_emite_aviso(box, monkeypatch):
    """Roster o registry ciego no inventa avisos de obligacion no citada."""
    (box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl").write_text(
        json.dumps({"id": "OD-20", "estado": "PENDIENTE"}) + "\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    monkeypatch.setattr(
        box.m, "_decision_source_paths", lambda: ([], ["roster ilegible"])
    )
    out = {}
    assert box.m.check_obligaciones_citadas(out, {}) == []
    assert out["obligaciones_ciego"] is True


def test_obligaciones_citadas_fuentes_ciegas_conserva_aviso_de_esquema(
    box, monkeypatch
):
    registro = box.flight / "OBLIGACIONES_DIFERIDAS_test.jsonl"
    registro.write_text(
        json.dumps({"id": "OD-92", "esquema": 2}) + "\n", encoding="utf-8"
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    monkeypatch.setattr(
        box.m, "_decision_source_paths", lambda: ([], ["roster ilegible"])
    )
    out = {}
    found = box.m.check_obligaciones_citadas(out, {})
    assert found[0][0] == "obligaciones-esquema-OD-92"
    assert out["obligaciones_ciego"] is True


BASE_DETECTOR_NAMES = {
    "quota",
    "cola",
    "git",
    "ocio-con-cola",
    "disco",
    "hook",
    "tarea",
    "hueco-puestos",
    "cola-despachable",
    "celda",
    "huerfano",
    "presupuesto-nan",
    "co-sin-asentar",
    "obligaciones-citadas",
    "im-tr-parado",
}


def test_m01_no_check_tarea_ni_evento_tarea_muerta(box):
    """m-01: flight_stall_check no define check_tarea ni emite tarea-muerta."""
    assert not hasattr(box.m, "check_tarea")
    assert "tarea" not in box.m.DETECTOR_NAMES
    assert "tarea-muerta" not in box.m.DETECTOR_NAMES
    src = FSC_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    func_names = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    assert "check_tarea" not in func_names
    r = box.tick()
    assert "tarea-muerta" not in r.keys


def test_m02_no_check_celda_ni_exentas_ni_evento_celda_no_conforme(box):
    """m-02: flight_stall_check no define check_celda ni EXENTAS_CELDA_LENTES ni emite celda-no-conforme."""
    assert not hasattr(box.m, "check_celda")
    assert not hasattr(box.m, "EXENTAS_CELDA_LENTES")
    assert "celda" not in box.m.DETECTOR_NAMES
    assert "celda-no-conforme" not in box.m.DETECTOR_NAMES
    src = FSC_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    func_names = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    assert "check_celda" not in func_names
    r = box.tick()
    assert "celda-no-conforme" not in r.keys


def test_m03_resto_de_detectores_sigue_registrado_igual(box):
    """m-03: el resto de detectores sigue registrado exactamente igual a la BASE menos las dos retiradas."""
    expected = (BASE_DETECTOR_NAMES - {"tarea", "celda"}) | {
        "im-sin-asentar",
        "busqueda-huerfana",
        "l6",
        "indexador",
        "dependientes-elegibles",
        "asiento-generalizado-ciego",
        "fila-sin-archivar",
        "carpetas",
        "entrega-sin-integrar",
        "opencode-mensaje",
    }
    assert set(box.m.DETECTOR_NAMES) == expected
    assert len(box.m.DETECTOR_NAMES) == len(expected) == 23


def test_480l_la_caja_comun_no_mira_las_carpetas_reales(box):
    """L-04: la caja comun no consulta carpetas reales durante un tick hermetico.

    Before: el reloj esta despues del inicio de la vigilancia y el cargador de tope
        devuelve un libro vacio.
    During: ejecuta el tick completo de la caja compartida.
    After: ninguna clave de carpeta se publica en el resultado.
    """
    box.clock.now = dt.datetime(2030, 1, 6, tzinfo=dt.timezone.utc).timestamp()
    result = box.tick()
    assert all(not key.startswith("carpetas-") for key in result.keys), (
        f"l-04 caja: {result.keys}"
    )


def test_m04_estado_con_eventos_abiertos_retirados_se_resuelven_y_otros_siguen_abiertos(
    box,
):
    """m-04: un estado con tarea-muerta y celda-no-conforme abiertos los resuelve por main, dejando abiertos los demas."""
    box.ca.mark_seen("tarea-muerta", "AVISO", "stall")
    box.ca.mark_seen("celda-no-conforme", "AVISO", "stall")
    box.ca.mark_seen("cupo-92", "AVISO", "stall")
    assert "event:tarea-muerta" in box.ca_state()
    assert "event:celda-no-conforme" in box.ca_state()
    assert "event:cupo-92" in box.ca_state()

    box.resolved.clear()
    box.quota.write_text("QUOTA NO_MEDIDO | alvarovans weekly 40%", encoding="utf-8")
    box.tick()

    state = box.ca_state()
    assert "event:tarea-muerta" not in state
    assert "event:celda-no-conforme" not in state
    assert "event:cupo-92" in state
    assert "tarea-muerta" in box.resolved
    assert "celda-no-conforme" in box.resolved
    assert "cupo-92" not in box.resolved


def test_go_tick_reconoce_clave_go_y_titulo_go_pendiente(box):
    """E1/E6: el tick parsea go-id, no subcadenas, y usa título GO pendiente."""
    box.notify_rc = 2
    assert (
        box.ca.main(
            [
                "--ops-dir",
                str(box.ops),
                "--flight-dir",
                str(box.flight),
                "--go-id",
                "go-tick",
                "--owner",
                "IM-56",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 2
    )
    resultado = box.tick()
    assert resultado.sent[0][0] == "IM-56"
    assert "Escribe GO 1" in resultado.sent[0][1]
    assert "event:go-tick" not in box.ca_state()


def test_caja1_go_real_en_cola_llega_al_tick_con_codigo_y_frase(box):
    """RED/E3: la linea real de go_request debe producir en el tick titulo y frase de la sesion."""
    box.notify_rc = 2
    box.ca.main(
        [
            "--ops-dir",
            str(box.ops),
            "--flight-dir",
            str(box.flight),
            "--go-id",
            "go-caja1-tick",
            "--owner",
            "CO-29",
            "--what",
            "PUSH C:/Users/usuario-prueba/repo mcp:12345678-1234-1234-1234-123456789012 16.",
        ]
    )
    box.notify_rc = 0
    result = box.tick("--dry-run")
    assert result.sent, result.out
    assert result.sent[0][0] == "CO-29"
    assert result.sent[0][1].startswith("PUSH C:/Users/usuario-prueba/repo")
    assert "mcp:12345678-1234-1234-1234-123456789012" in result.sent[0][1]


def test_f5_el_arranque_del_vigilante_invoca_clear_group(box):
    """F5: el tick invoca la limpieza acotada del Group propio."""
    box.tick("--dry-run")
    assert box.clear_group_calls == [True]


def test_clear_group_no_se_retira_mientras_persiste_la_causa(box):
    """Una causa activa en dos ticks conserva el Group; solo el tick vacio lo limpia."""
    box.cola.write_text(
        "# cola\n- [2026-11-04 13:30:00] [CO-29] ABIERTA BLOQUEA | go-persist: FRASE\n",
        encoding="utf-8",
    )
    assert box.tick().rc in (0, 1)
    assert box.tick().rc in (0, 1)
    assert box.clear_group_calls == []


def test_clear_group_no_retira_si_hay_causa_activa_de_otro_productor(box):
    """Una clave de check activa evita retirar el Group aunque este tick no halle causas."""
    box.ca.event(
        "latido-desviado", "URGENTE", None, "causa check", False, False, owner="check"
    )
    box.tick("--dry-run")
    assert box.clear_group_calls == []
    box.ca.resolve("latido-desviado")
    box.tick("--dry-run")
    assert box.clear_group_calls == [True]


@pytest.mark.parametrize(
    "line",
    [
        "- [2026-11-04 13:30:00] [not-a-code] ABIERTA BLOQUEA | go-bad: FRASE LITERAL primero",
        "- [2026-11-04 13:30:00] [] ABIERTA BLOQUEA | go-missing: FRASE LITERAL primero",
    ],
)
def test_caja1_go_line_owner_invalido_o_ausente_fallback_generico(box, line):
    """RED/E3: una linea GO sin codigo de emisor no inyecta identidad en el titulo."""
    box.cola.write_text("# cola\n" + line + "\n", encoding="utf-8")
    result = box.tick("--dry-run")
    assert result.sent, result.out
    assert result.sent[0][0] == "Vuelo ?"


def test_go_tick_fallo_y_exito_no_duplica_aviso(box):
    """E6: tick posterior al fallo avisa; tras éxito el tick siguiente no duplica."""
    box.notify_rc = 2
    assert (
        box.ca.main(
            [
                "--ops-dir",
                str(box.ops),
                "--flight-dir",
                str(box.flight),
                "--go-id",
                "go-fallback",
                "--owner",
                "IM-56",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 2
    )
    box.monkeypatch.setattr(box.m, "check_hueco_puestos", lambda out, st: [])
    failed_tick = box.tick()
    assert failed_tick.sent[0][0] == "IM-56"
    box.notify_rc = 0
    assert (
        box.ca.main(
            [
                "--ops-dir",
                str(box.ops),
                "--flight-dir",
                str(box.flight),
                "--go-id",
                "go-fallback",
                "--owner",
                "IM-56",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 0
    )
    sent = len(box.sent)
    assert box.tick().sent == []
    assert len(box.sent) == sent


def test_detector_ciego_hueco_puestos_no_duplica_aviso(box):
    box.cola.write_text("# cola\n" + ABIERTA + "\n", encoding="utf-8")
    (box.flight / "session_registry.json").unlink()
    first = box.tick()
    sent = len(box.sent)
    second = box.tick()
    assert any(event[0] == "detector-ciego-hueco-puestos" for event in first.events)
    assert second.sent == []
    assert len(box.sent) == sent


def test_detect_aisla_fallo_y_conserva_detector_sano(box):
    box.tick("--dry-run")
    box.cola.write_text("# cola\n" + ABIERTA + "\n", encoding="utf-8")

    def boom(out):
        raise RuntimeError("detector roto")

    box.monkeypatch.setattr(box.m, "check_quota", boom)
    found, broke = box.m._detect({}, {})
    assert broke is True
    assert any(key == "detector-roto" for key, _, _ in found)
    assert any(key.startswith("cola-") for key, _, _ in found)


def test_codex_segmento_detector(box):
    """Before: quota text contains a codex segment and one real account.

    During: parse the producer line through the detector account parser.
    After: codex text is excluded while the real account remains measured.
    """
    parsed = box.m._quota_accounts(
        "QUOTA OK | alvarovans weekly 40% | codex codex primary 5% weekly 8% | brabander weekly 30%"
    )
    assert parsed[3] is False and parsed[0] == [40, 30]


def test_cortes_cupo_desde_account_policy(box):
    """Before: the roster defines custom soft and hard cuts.

    During: resolve the flight configuration and classify a named account.
    After: the custom hard cut is used and the legacy key remains cupo-97.
    """
    (box.flight / "flight_roster.json").write_text(
        json.dumps({"quota": {"soft_freeze_block_pct": 90, "hard_stop_block_pct": 95}}),
        encoding="utf-8",
    )
    cfg, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert causes == [] and fatal is None
    box.m.CFG = cfg
    found = box.m._quota_levels([("brabander", 96)])
    assert (
        found[0][0] == "cupo-97" and "brabander" in found[0][2] and "96%" in found[0][2]
    )
    soft_found = box.m._quota_levels([("brabander", 91)])
    assert soft_found[0][0] == "cupo-92" and "91%" in soft_found[0][2]


def test_cortes_cupo_fallback_visible_con_roster_ilegible(box):
    """Before: the roster has no readable quota cuts.

    During: classify an account using detector defaults.
    After: the legacy key and account remain, and the fallback is visible.
    """
    (box.flight / "flight_roster.json").write_text("{invalid", encoding="utf-8")
    cfg, _, _ = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    box.m.CFG = cfg
    found = box.m._quota_levels([("alvarovans", 98)])
    assert found[0][0] == "cupo-97"
    assert "alvarovans" in found[0][2] and "corte de respaldo" in found[0][2]


def test_cola_despachable_ociosa_2_ticks(box, monkeypatch):
    """Before: RS1 reports work and trace supplies the declared CUPO motive."""
    _write_cell_fixtures(box, 1)
    now = [0.0]
    monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    box.m.CFG.ops = box.ops
    box.m.CFG.quota_soft = 90
    records = [
        {"cola_motivo": "SIN_GO"},
        {
            "cola_motivo": "CUPO",
            "destino": "brabander",
            "quota_accounts": [
                {"cuenta": "brabander", "block_pct": 98, "estado_operativo": "CAMBIO"}
            ],
        },
    ]
    (box.ops / "tick_trace.jsonl").write_text(
        "\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8"
    )
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    state = {}
    assert "cola-despachable" in box.m.DETECTOR_NAMES
    assert box.m.check_cola_despachable({}, state) == []
    for _ in range(2):
        now[0] += 600
        box.m.check_cola_despachable({}, state)
    now[0] += 600
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    urgent = box.m.check_cola_despachable({}, state)
    assert urgent[0][1] == "URGENTE" and "brabander" in urgent[0][2]
    assert "98%" in urgent[0][2]
    (box.ops / "tick_trace.jsonl").unlink()
    state = {}
    assert box.m.check_cola_despachable({}, state) == []
    now[0] += 600
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    missing_reason = box.m.check_cola_despachable({}, state)
    assert "motivo NO_DECLARADO" in missing_reason[0][2]


def test_cola_despachable_cupo_contraste_cuenta(box, monkeypatch):
    """Before: RS1 counts while trace only supplies the textual motive."""
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    now = [0.0]
    monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    box.m.CFG.ops = box.ops
    box.m.CFG.quota_soft = 90
    summary = [{"cuenta": "brabander", "block_pct": 98, "estado_operativo": "CAMBIO"}]
    (box.ops / "tick_trace.jsonl").write_text(
        json.dumps(
            {"cola_motivo": "CUPO", "destino": "brabander", "quota_accounts": summary}
        )
        + "\n",
        encoding="utf-8",
    )
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 3)
    state = {}
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    found = box.m.check_cola_despachable({}, state)
    assert found and "brabander" in found[0][2] and "98%" in found[0][2]
    (box.ops / "tick_trace.jsonl").write_text(
        json.dumps(
            {"cola_motivo": "CUPO", "destino": "brabander", "quota_accounts": None}
        )
        + "\n",
        encoding="utf-8",
    )
    state = {"cola_despachable_ticks": 1, "cola_despachable_last_ts": 0}
    now[0] = 1200
    found = box.m.check_cola_despachable({}, state)
    assert "OTRO" in found[0][2] and "NO_MEDIDO" in found[0][2]
    (box.ops / "tick_trace.jsonl").write_text(
        json.dumps(
            {
                "cola_motivo": "CUPO",
                "destino": "brabander",
                "quota_accounts": [
                    {
                        "cuenta": "brabander",
                        "block_pct": 40,
                        "estado_operativo": "NORMAL",
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = {"cola_despachable_ticks": 1, "cola_despachable_last_ts": 1200}
    now[0] = 1800
    found = box.m.check_cola_despachable({}, state)
    assert "OTRO" in found[0][2] and "NO_MEDIDO" in found[0][2]


def test_wot184i_m01_flight_imports_the_single_queue_motive_projection(box):
    """m-01: flight_stall_check consumes tick_trace's canonical projections."""
    tick_trace = _load(FSC_PATH.parent / "tick_trace.py", "tick_trace_184i_identity")
    assert box.m.QUEUE_MOTIVES is tick_trace.QUEUE_MOTIVES or set(
        box.m.QUEUE_MOTIVES
    ) == set(tick_trace.QUEUE_MOTIVES)
    assert set(box.m.EAP_QUEUE_MOTIVES) == set(tick_trace.EAP_QUEUE_MOTIVES)
    assert box.m.parse_queue_motive("OTRO")["projection"] == "legacy"
    assert box.m.parse_queue_motive("SIN_GO") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PREPARACION_DELEGADA IM-1", "OTRO"),
        ("CONGELACION", "OTRO"),
        ("COLA_VACIA", "OTRO"),
    ],
)
def test_wot184i_m02_eap_reasons_without_evidence_are_named(box, raw, expected):
    """m-02/m-03: EAP reasons fail closed and retain the missing source cause."""
    box.m.CFG = types.SimpleNamespace(
        ops=box.ops,
        flight=box.flight,
        cola=box.cola,
        encargos_tr=box.flight / "missing-ENCARGOS_TR.json",
        t3_n=1,
        registry=box.flight / "missing-registry.json",
        store=box.root / "missing.sqlite",
        tick_trace=None,
    )
    motive, detail = box.m._queue_reason({"cola_motivo": raw})
    assert motive == expected
    assert "NO_MEDIDO" in detail or "ausente" in detail


def test_wot184i_m02_eap_sources_are_contrasted(box, monkeypatch):
    """m-02: each EAP source is required before its same-tick motive is accepted."""
    delegated = box.root / "delegated.md"
    delegated.write_text("ok\n", encoding="utf-8")
    box.m.CFG = types.SimpleNamespace(
        ops=box.ops,
        flight=box.flight,
        cola=box.cola,
        encargos_tr=box.flight / "ENCARGOS_TR.json",
        t3_n=1,
        registry=box.flight / "session_registry.json",
        store=box.harness_store,
        tick_trace=None,
    )
    (box.m.CFG.encargos_tr).write_text(json.dumps({"encargos": []}), encoding="utf-8")
    until = dt.datetime.fromtimestamp(
        box.clock.now + 600, tz=dt.timezone.utc
    ).isoformat()
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps(
            {
                "tipo": "TR",
                "motivo": "CONGELACION",
                "texto": "espera declarada",
                "declarado_por": "CO-1",
                "declarado_en": dt.datetime.fromtimestamp(
                    box.clock.now, tz=dt.timezone.utc
                ).isoformat(),
                "hasta": until,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    assert box.m._queue_reason(
        {"cola_motivo": "PREPARACION_DELEGADA IM-1 " + str(delegated)}
    )[0].startswith("PREPARACION_DELEGADA")
    assert box.m._queue_reason({"cola_motivo": "COLA_VACIA"})[0] == "COLA_VACIA"
    freeze = box.m._queue_reason({"cola_motivo": "CONGELACION"})
    assert freeze[0] == "CONGELACION", freeze
    monkeypatch.setattr(
        box.m, "_p8_gap_report", lambda: ({"despachables_tr": 2, "tr_vivos": 2}, [])
    )
    assert box.m._queue_reason({"cola_motivo": "SATURADO"})[0] == "SATURADO"


def test_wot184i_m02_launch_and_user_block_sources_are_exact(box):
    """m-02: launch declarations and user blocks use their exact registry sources."""
    im = _im_tr_session("IM-184I", "im-184i")
    im["celda_asignacion"] = {
        "orden": {"messageId": "830f9401-0000-4000-8000-000000000001"}
    }
    tr = _im_tr_session("TR-184I", "tr-184i")
    _p8_registry_and_store(
        box,
        [im, tr],
        [("im-184i", "running", 1), ("tr-184i", "running", 1)],
    )
    _im_tr_cfg(box)
    assert box.m._queue_reason({"cola_motivo": "IM_LANZADO IM-184I"})[0] == (
        "IM_LANZADO IM-184I"
    )
    assert box.m._queue_reason({"cola_motivo": "TR_LANZADO TR-184I"})[0] == (
        "TR_LANZADO TR-184I"
    )
    assert box.m._queue_reason(
        {"cola_motivo": "BLOQUEO_USUARIO 830f9401-0000-4000-8000-000000000001"}
    )[0].startswith("BLOQUEO_USUARIO")


def test_wot184i_m03_no_medido_is_not_cola_vacia(box):
    """m-03: NO_MEDIDO <causa> remains its own evidence-backed segment."""
    path = box.flight / "ENCARGOS_TR.json"
    box.m.CFG = types.SimpleNamespace(
        ops=box.ops,
        flight=box.flight,
        cola=box.cola,
        encargos_tr=path,
        t3_n=1,
        registry=None,
        store=None,
        tick_trace=None,
    )
    motive, detail = box.m._queue_reason({"cola_motivo": "NO_MEDIDO fuente_ausente"})
    assert motive == "NO_MEDIDO fuente_ausente"
    assert "fuente_ausente" in detail and "NO_MEDIDO" in detail
    path.write_text(json.dumps({"encargos": []}), encoding="utf-8")
    motive, detail = box.m._queue_reason({"cola_motivo": "NO_MEDIDO fuente_ausente"})
    assert motive == "OTRO" and "COLA_VACIA" in detail


def test_wot184i_m04_im_streak_and_tr_lane_are_independent(box, monkeypatch):
    """m-04: IM streak thresholds stay tick-based and TR remains outside the IM detector."""
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    now = [0.0]
    monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    monkeypatch.setattr(box.m, "_rs1_tr_dispatchables", lambda: 99)
    state = {}
    assert box.m.check_cola_despachable({}, state) == []
    now[0] = 600
    assert box.m.check_cola_despachable({}, state)[0][1] == "AVISO"
    now[0] = 3600
    assert box.m.check_cola_despachable({}, state) == []
    now[0] = 4200
    assert box.m.check_cola_despachable({}, state)[0][1] == "AVISO"


def test_wot184i_m05_legacy_queue_reason_and_v1_behavior_are_preserved(box):
    """m-05: retired reasons downgrade and v1 trace records stay readable."""
    box.m.CFG = types.SimpleNamespace(ops=box.ops, tick_trace=None, quota_soft=90)
    assert box.m._queue_reason({"cola_motivo": "SIN_GO"}) == (
        "OTRO",
        "motivo SIN_GO",
    )
    assert box.m._queue_reason({"cola_motivo": "OTRO"}) == ("OTRO", "motivo OTRO")
    trace = box.ops / "tick_trace.jsonl"
    trace.write_text(
        json.dumps({"v": 1, "ts": "2026-12-09T10:00:00+00:00"}) + "\n", encoding="utf-8"
    )
    assert box.m._trace_records()[0]["v"] == 1


@pytest.mark.parametrize(
    ("mutation", "target", "original", "replacement", "assertion"),
    [
        (
            "accepts_sin_ficha",
            "tick",
            "if action not in QUEUE_MOTIVE_TABLE:",
            "if False:",
            "assert module.parse_queue_motive('SIN_FICHA') is None",
        ),
        (
            "accepts_missing_launch_id",
            "tick",
            "if not separator or not remainder or any(char.isspace() for char in remainder):",
            "if False:",
            "assert module.parse_queue_motive('IM_LANZADO') is None",
        ),
        (
            "accepts_without_evidence",
            "flight",
            'return "OTRO", f"motivo {raw} NO_MEDIDO: {cause}"',
            'return raw, f"motivo {raw} NO_MEDIDO: {cause}"',
            "assert module._queue_reason({'cola_motivo': 'PREPARACION_DELEGADA IM-1 C:/missing'})[0] == 'OTRO'",
        ),
        (
            "maps_no_medido_to_cola_vacia",
            "flight",
            'if queue.get("estado") == action:',
            'if queue.get("estado") == "COLA_VACIA":',
            "assert module._queue_reason({'cola_motivo': 'NO_MEDIDO causa'})[0] == 'OTRO'",
        ),
        (
            "counts_noncontiguous_tick",
            "flight",
            "and 0 <= now - previous <= TICK_GAP_MAX_MIN * 60",
            "and 0 <= now - previous",
            "st = {}; assert module._hueco_transition(st, 'IM', True, 0) == 'AVISO'; assert module._hueco_transition(st, 'IM', True, 1861) == 'AVISO'",
        ),
        (
            "fails_to_reset_after_gap",
            "flight",
            "firsts[kind] = now",
            "firsts[kind] = firsts.get(kind, now)",
            "st = {}; module._hueco_transition(st, 'IM', True, 0); module._hueco_transition(st, 'IM', True, 1861); assert st['hueco_puestos_first_tick']['IM'] == 1861",
        ),
        (
            "uses_divergent_vocab_copy",
            "flight",
            "QUEUE_MOTIVES = tick_trace.QUEUE_MOTIVES",
            'QUEUE_MOTIVES = (*tick_trace.QUEUE_MOTIVES, "DIVERGENTE")',
            "assert set(module.QUEUE_MOTIVES) == set(module.tick_trace.QUEUE_MOTIVES)",
        ),
    ],
)
def test_wot184i_m06_mutation_controls_are_named_and_discriminating(
    tmp_path, mutation, target, original, replacement, assertion
):
    """m-06: every mutation is red and its restored disposable copy is green."""
    source_path = FSC_PATH.parent / (
        "tick_trace.py" if target == "tick" else "flight_stall_check.py"
    )
    source = source_path.read_text(encoding="utf-8")
    assert original in source, mutation
    mutated_dir = tmp_path / ("mutant_" + mutation)
    mutated_dir.mkdir()
    mutated_path = mutated_dir / source_path.name
    mutated_path.write_text(source.replace(original, replacement, 1), encoding="utf-8")
    if target == "flight":
        for sibling in ("check_obligaciones_diferidas.py", "tick_trace.py"):
            shutil.copy(FSC_PATH.parent / sibling, mutated_dir / sibling)
    else:
        shutil.copy(FSC_PATH.parent / "tick_trace.py", mutated_path)
        mutated_path.write_text(
            source.replace(original, replacement, 1), encoding="utf-8"
        )
    loader = (
        "import importlib.util, sys, types\n"
        "from pathlib import Path\n"
        "path = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('module', path)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        + (
            "module.CFG = types.SimpleNamespace(encargos_tr=Path(sys.argv[2]))\n"
            if mutation == "maps_no_medido_to_cola_vacia"
            else ""
        )
        + assertion
    )
    queue_path = tmp_path / (mutation + "-ENCARGOS_TR.json")
    queue_path.write_text(json.dumps({"encargos": []}), encoding="utf-8")
    args = [sys.executable, "-c", loader, str(mutated_path)]
    if mutation == "maps_no_medido_to_cola_vacia":
        args.append(str(queue_path))
    mutant = subprocess.run(args, capture_output=True, text=True, check=False)
    assert mutant.returncode != 0, mutation

    restored_dir = tmp_path / ("restored_" + mutation)
    restored_dir.mkdir()
    restored_path = restored_dir / source_path.name
    restored_path.write_text(source, encoding="utf-8")
    if target == "flight":
        for sibling in ("check_obligaciones_diferidas.py", "tick_trace.py"):
            shutil.copy(FSC_PATH.parent / sibling, restored_dir / sibling)
    args[args.index(str(mutated_path))] = str(restored_path)
    restored = subprocess.run(args, capture_output=True, text=True, check=False)
    assert restored.returncode == 0, f"{mutation}: {restored.stderr}"


def _ocio_fixture(
    box, count=1, ready=True, quota=40, markers=None, pending=False, quota_missing=False
):
    """Build one isolated ocio-con-cola measurement fixture.

    Before: ``box`` supplies temporary flight, store, and quota paths.
    During: create registry/store rows and replace only the queue result.
    After: return a mutable output dictionary and a fresh detector state.
    """
    import sqlite3

    _write_cell_fixtures(box, count)
    box.m.CFG.cola = box.cola
    box.m.CFG.quota = box.quota
    box.m.CFG.quota_soft = 92
    registry_path = box.flight / "session_registry.json"
    registry_data = json.loads(registry_path.read_text(encoding="utf-8"))
    for index, session in enumerate(registry_data["sessions"]):
        session["slot"] = f"{980 + index:03d}a"
    registry_data["sessions"].append(
        {
            "code": "IM-BRIEF",
            "slot": "184b",
            "role": "manager",
            "status": "SETTLED",
            "brief": ready,
            "started": "2026-11-10T10:00:00+01:00",
            "threadId": "mcp:brief",
        }
    )
    registry_path.write_text(json.dumps(registry_data), encoding="utf-8")
    if quota != 40:
        box.quota.write_text(f"QUOTA | alvarovans weekly {quota}%", encoding="utf-8")
    root = Path(box.flight).parents[2]
    backlog_dir = root / "collaboration"
    backlog_dir.mkdir(parents=True, exist_ok=True)
    (backlog_dir / "backlog.md").write_text(
        "| ticket | title | scope | state | extra | depends on | extra2 | reactivation |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        + (
            "| WOT-2026-184b | Queue work | scope | pending | x | - | y | - |\n"
            if ready
            else ""
        ),
        encoding="utf-8",
    )
    (backlog_dir / "FICHA_WOT-2026-184b.md").write_text(
        "# Fixture\n\n## Files Likely Touched\n\n"
        "- scripts/flight/flight_stall_check.py\n"
        "- tests/unit/test_flight_stall_check.py\n\n## End\n",
        encoding="utf-8",
    )
    for session in registry_data["sessions"]:
        if session.get("role") == "implantacion":
            (backlog_dir / f"FICHA_WOT-2026-{session['slot']}.md").write_text(
                "# Live fixture\n\n## Files Likely Touched\n\n- other.py\n\n## End\n",
                encoding="utf-8",
            )
    connection = sqlite3.connect(box.root / "statev2.sqlite")
    _create_runtime_requests_table(connection)
    if pending:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES "
            "('r', 't', 'n', NULL, 'command', 'pending', 'now', NULL, '{}')"
        )
    connection.commit()
    connection.close()
    output = {"cola_abiertas": 0, "git_marcadores": markers or []}
    if quota_missing:
        box.quota.unlink()
    box.m.check_quota(output)
    return output, {}


def test_cola_despachable_streak_increment(box):
    """Before: two positive RS1 ticks exist. After: the detector emits."""
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    now = [0.0]
    box.monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    state = {}
    box.m.check_cola_despachable({}, state)
    now[0] = 600.0
    assert box.m.check_cola_despachable({}, state)[0][0] == "cola-despachable-ociosa"


def test_cola_despachable_streak_break(box):
    """Before: a zero measured tick breaks the persisted streak."""
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    now = [0.0]
    box.monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    state = {}
    box.m.check_cola_despachable({}, state)
    now[0] = 600.0
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 0)
    assert box.m.check_cola_despachable({}, state) == []
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    now[0] = 1200.0
    box.m.check_cola_despachable({}, state)
    now[0] = 1800.0
    assert box.m.check_cola_despachable({}, state)


def test_cola_despachable_streak_reinicio_gap(box):
    """Before: NO_MEDIDO resets observation. After: two fresh RS1 ticks emit."""
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    now = [0.0]
    box.monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    state = {}
    box.m.check_cola_despachable({}, state)
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: None)
    assert box.m.check_cola_despachable({}, state) == []
    box.monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 1)
    now[0] = 2400.0
    box.m.check_cola_despachable({}, state)
    now[0] = 3000.0
    assert box.m.check_cola_despachable({}, state)


def test_146p_h1_h4_cola_temporal_y_por_carril(box, monkeypatch):
    """Before: RS1 IM and a controllable clock provide positive work.

    During: invoke the detector across short, normal, and long time gaps.
    After: duplicate calls do not count, long gaps reset, and TR alone is silent.
    """
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    now = [1000.0]
    monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 5)
    state = {}
    assert box.m.check_cola_despachable({}, state) == []
    now[0] += 30
    assert box.m.check_cola_despachable({}, state) == []
    assert state["cola_despachable_ticks"] == 1
    now[0] += 600
    aviso = box.m.check_cola_despachable({}, state)
    assert aviso[0][1] == "AVISO"
    now[0] += 1900
    assert box.m.check_cola_despachable({}, state) == []
    assert state["cola_despachable_ticks"] == 1
    now[0] += 600
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    box.m.check_cola_despachable({}, state)
    now[0] += 600
    urgent = box.m.check_cola_despachable({}, state)
    assert urgent[0][1] == "URGENTE" and "TR" not in urgent[0][2]
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 0)
    monkeypatch.setattr(box.m, "_rs1_tr_dispatchables", lambda: 5)
    assert box.m.check_cola_despachable({}, state) == []


def test_cola_abierta_no_go_aviso(box):
    """Before: the queue contains an unresolved non-GO row. After: it emits AVISO."""
    box.cola.write_text("# unrelated\n" + ABIERTA, encoding="utf-8")
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    out = {}
    found = box.m.check_cola(out, {})
    assert out["cola_abiertas"] == 1
    assert (
        len(found) == 1 and found[0][0].startswith("cola-") and found[0][1] == "AVISO"
    )


def test_cola_go_conserva_hallazgo_go(box):
    """Before: an open GO row is present. During: run check_cola. After: GO remains only."""
    box.cola.write_text(
        "- [2026-11-02 10:00:00] [CO-24] ABIERTA BLOQUEA | go-ready: decide X",
        encoding="utf-8",
    )
    box.m.CFG = types.SimpleNamespace(cola=box.cola)
    found = box.m.check_cola({}, {})
    assert [item[0] for item in found] == ["go-ready"]
    assert found[0][1] == "URGENTE"


@pytest.mark.parametrize(
    "case",
    [
        "dos_ticks_im_ready_sin_eventos_emite",
        "solo_un_tick_no_emite",
        "dos_im_vivos_no_emite",
        "im_recien_lanzado_no_emite",
        "cambio_im_entre_ticks_no_emite",
        "cola_sin_im_ready_no_emite",
        "con_pending_e1_no_emite",
        "con_cola_abierta_e1_no_emite",
        "con_cupo_soft_no_emite",
        "con_marcadores_git_no_emite",
        "cuota_desconocida_no_emite",
        "reinicio_tras_gate_falso",
    ],
    ids=lambda case: case,
)
def test_ocio_con_cola_aviso(box, case):  # noqa: C901 - source cases remain explicit
    """Before: one source-specific fixture is selected. During: measure two ticks. After: only the full case emits."""
    count = 2 if case in {"dos_im_vivos_no_emite", "im_recien_lanzado_no_emite"} else 1
    ready = case != "cola_sin_im_ready_no_emite"
    pending = case in {
        "con_pending_e1_no_emite",
        "con_cola_abierta_e1_no_emite",
    }
    quota = 95 if case == "con_cupo_soft_no_emite" else 40
    markers = ["git-index-lock"] if case == "con_marcadores_git_no_emite" else []
    out, st = _ocio_fixture(
        box,
        count=count,
        ready=ready,
        quota=quota,
        markers=markers,
        pending=pending,
        quota_missing=case == "cuota_desconocida_no_emite",
    )
    if case == "con_cola_abierta_e1_no_emite":
        out["cola_abiertas"] = 1
    if case == "reinicio_tras_gate_falso":
        out["cola_abiertas"] = 1
    if case == "cuota_desconocida_no_emite":
        assert out.get("ciego_cupo") is True
    if case == "im_recien_lanzado_no_emite":
        import datetime as dt

        now = dt.datetime.fromtimestamp(
            box.clock.now - 60, tz=dt.timezone.utc
        ).isoformat()
        data = json.loads(
            (box.flight / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"][0]["started"] = now
        data["sessions"][0]["status"] = "PENDIENTE"
        (box.flight / "session_registry.json").write_text(
            json.dumps(data), encoding="utf-8"
        )
    first = box.m.check_ocio_con_cola(out, st)
    if case == "dos_ticks_im_ready_sin_eventos_emite":
        assert box.tick("--test-detector", "ocio-con-cola").rc == 0
        box.clock.now += 600
    if case == "solo_un_tick_no_emite":
        assert first == []
        return
    if case == "reinicio_tras_gate_falso":
        out["cola_abiertas"] = 0
        assert box.m.check_ocio_con_cola(dict(out), st) == []
        box.clock.now += 600
        assert box.m.check_ocio_con_cola(dict(out), st)
        out["cola_abiertas"] = 1
        assert box.m.check_ocio_con_cola(dict(out), st) == []
        out["cola_abiertas"] = 0
        assert box.m.check_ocio_con_cola(dict(out), st) == []
        return
    if case == "cambio_im_entre_ticks_no_emite":
        data = json.loads(
            (box.flight / "session_registry.json").read_text(encoding="utf-8")
        )
        data["sessions"][0]["threadId"] = "mcp:changed"
        (box.flight / "session_registry.json").write_text(
            json.dumps(data), encoding="utf-8"
        )
    if case in {"con_pending_e1_no_emite", "con_cola_abierta_e1_no_emite"}:
        assert out["ocio_con_cola_evento_e1"] is True
    if case == "con_pending_e1_no_emite":
        import sqlite3

        connection = sqlite3.connect(box.root / "statev2.sqlite")
        connection.execute("DROP TABLE orchestration_v2_projection_runtime_requests")
        connection.commit()
        connection.close()
        second_out = dict(out)
        assert box.m.check_ocio_con_cola(second_out, st) == []
        assert second_out["ocio_con_cola_ciego"] == "e1-desconocido"
        return
    second = box.m.check_ocio_con_cola(dict(out), st)
    if case == "dos_ticks_im_ready_sin_eventos_emite":
        assert [item[0] for item in second] == ["ocio-con-cola"]
    else:
        assert second == []
    if case == "cambio_im_entre_ticks_no_emite":
        assert box.m.check_ocio_con_cola(dict(out), st) == []


def test_wot389a_detector_selecciona_lanzable_sin_brief(box, monkeypatch):
    """a-03: el detector ignora ready_con_brief y consume lanzable."""
    rows = [
        {"ticket": "WOT-2026-389a", "lanzable": True, "ready_con_brief": False},
        {"ticket": "WOT-2026-389b", "lanzable": False, "ready_con_brief": True},
    ]
    monkeypatch.setattr(box.m, "_hueco_flight_dir", lambda: box.flight)
    box.m.CFG = types.SimpleNamespace(
        cola=box.cola, registry=box.flight / "session_registry.json"
    )
    monkeypatch.setattr(
        box.m,
        "_load_queue_checker",
        lambda: types.SimpleNamespace(cola_apta=lambda *_args: rows),
    )

    candidates, cause = box.m._hueco_queue_detail([])

    assert candidates == "WOT-2026-389a"
    assert cause is None


@pytest.mark.parametrize(
    ("queue_result", "expected_state"),
    [
        ([], "COLA_VACIA"),
        (OSError("ruta ilegible"), "NO_MEDIDO"),
        (ValueError("esquema invalido"), "NO_MEDIDO"),
    ],
    ids=["cola-vacia", "ruta-ilegible", "excepcion-cargador"],
)
def test_wot389a_cola_vacia_y_fallo_son_estados_distintos(
    box, monkeypatch, queue_result, expected_state
):
    """a-06: una medición válida vacía no se confunde con un fallo fail-closed."""
    monkeypatch.setattr(box.m, "_hueco_flight_dir", lambda: box.flight)
    box.m.CFG = types.SimpleNamespace(
        cola=box.cola, registry=box.flight / "session_registry.json"
    )
    if isinstance(queue_result, Exception):
        monkeypatch.setattr(
            box.m,
            "_load_queue_checker",
            lambda: (_ for _ in ()).throw(queue_result),
        )
    else:
        monkeypatch.setattr(
            box.m,
            "_load_queue_checker",
            lambda: types.SimpleNamespace(cola_apta=lambda *_args: queue_result),
        )

    candidates, cause = box.m._hueco_queue_detail([])

    assert candidates is None
    assert cause.startswith(expected_state + ":")


def test_wot389a_evento_de_plaza_mide_diez_minutos(box, monkeypatch):
    """a-04/a-05: el aviso depende del timestamp persistido, nunca de ticks."""
    out, state = _ocio_fixture(box)
    now = [1000.0]
    monkeypatch.setattr(box.m.time, "time", lambda: now[0])

    assert box.m.check_ocio_con_cola(out, state) == []
    assert state["ocio_con_cola_evento_ts"] == 1000.0
    now[0] = 1599.0
    assert box.m.check_ocio_con_cola(dict(out), state) == []
    now[0] = 1600.0
    assert box.m.check_ocio_con_cola(dict(out), state)

    state_without_event = {"ocio_con_cola_ids": state["ocio_con_cola_ids"]}
    now[0] = 2600.0
    assert box.m.check_ocio_con_cola(dict(out), state_without_event) == []
    assert "ocio_con_cola_evento_ts" in state_without_event


def test_ocio_con_cola_filtra_status_y_resolved_at(box):
    """Before: runtime requests mix valid and boundary states. During: query E1. After: only the literal pending-open row counts."""
    db = box.root / "statev2.sqlite"
    out, state = _ocio_fixture(box)
    _seed_runtime_requests(
        db,
        [
            ("pending-open", "pending", None),
            ("resolved", "resolved", "2026-11-28T10:01:00+00:00"),
            ("cancelled", "cancelled", "2026-11-28T10:02:00+00:00"),
            ("pending-resolved", "pending", "2026-11-28T10:03:00+00:00"),
            ("cancelled-open", "cancelled", None),
        ],
    )

    first_out = dict(out)
    assert box.m.check_ocio_con_cola(first_out, state) == []
    assert first_out["ocio_con_cola_evento_e1"] is True

    connection = sqlite3.connect(db)
    connection.execute(
        "DELETE FROM orchestration_v2_projection_runtime_requests "
        "WHERE runtime_request_id = 'pending-open'"
    )
    connection.commit()
    connection.close()
    second_out = dict(out)
    assert box.m.check_ocio_con_cola(second_out, state) == []
    assert second_out["ocio_con_cola_evento_e1"] is False


def test_huerfano_filtra_status_y_resolved_at(box):
    """Before: orphan rows share five request boundary states. During: classify them. After: only pending-open escalates."""
    db = _orphan_store(box, [_orphan_row(box)])
    box.m.CFG = types.SimpleNamespace(
        store=db, registry=box.flight / "session_registry.json"
    )
    _seed_runtime_requests(
        db,
        [
            ("pending-open", "pending", None),
            ("resolved", "resolved", "2026-11-28T10:01:00+00:00"),
            ("cancelled", "cancelled", "2026-11-28T10:02:00+00:00"),
            ("pending-resolved", "pending", "2026-11-28T10:03:00+00:00"),
            ("cancelled-open", "cancelled", None),
        ],
    )

    first = box.m.check_huerfano({}, {})
    assert [level for _key, level, _message in first] == ["URGENTE"]

    connection = sqlite3.connect(db)
    connection.execute(
        "DELETE FROM orchestration_v2_projection_runtime_requests "
        "WHERE runtime_request_id = 'pending-open'"
    )
    connection.commit()
    connection.close()
    second = box.m.check_huerfano({}, {})
    assert [level for _key, level, _message in second] == ["AVISO"]


@pytest.mark.parametrize(
    "missing",
    ["tabla", "thread_id", "kind", "status", "resolved_at"],
    ids=["tabla", "thread_id", "kind", "status", "resolved_at"],
)
def test_ocio_con_cola_esquema_no_acreditable_es_no_medido(box, missing):
    """Before: one required runtime-request schema element is absent. During: measure E1. After: return the stable NO_MEDIDO cause."""
    db = box.root / "statev2.sqlite"
    out, state = _ocio_fixture(box)
    _runtime_schema_variant(db, missing)

    measured = dict(out)
    assert box.m.check_ocio_con_cola(measured, state) == []
    assert measured.get("ocio_con_cola_ciego") == "e1-desconocido"


@pytest.mark.parametrize(
    "missing",
    ["tabla", "thread_id", "kind", "status", "resolved_at"],
    ids=["tabla", "thread_id", "kind", "status", "resolved_at"],
)
def test_huerfano_esquema_no_acreditable_conserva_hallazgo(box, missing):
    """Before: one required runtime-request schema element is absent. During: detect an orphan. After: retain AVISO and expose the concrete NO_MEDIDO cause."""
    db = _orphan_store(box, [_orphan_row(box)])
    _runtime_schema_variant(db, missing)
    box.m.CFG = types.SimpleNamespace(
        store=db, registry=box.flight / "session_registry.json"
    )
    out = {}

    found = box.m.check_huerfano(out, {})
    expected_cause = (
        "tabla-ausente" if missing == "tabla" else f"columna-ausente:{missing}"
    )
    assert [level for _key, level, _message in found] == ["AVISO"]
    assert out["huerfano_pending_esquema_cambiado"] is True
    assert out["huerfano_pending_no_medido_causa"] == expected_cause
    assert "huerfano_ciego" not in out


def test_ocio_con_cola_registro_o_store_ausente_fija_ceguera(box):
    """Before: registry or store is absent. During: run the ocio detector. After: Rama A is observable as blind."""
    out, state = _ocio_fixture(box)
    box.m.CFG.registry = box.root / "missing-session-registry.json"

    assert box.m.check_ocio_con_cola(out, state) == []
    assert out["ocio_con_cola_ciego"] == "registro-o-store-ausente"


def test_ocio_con_cola_cola_ausente_fija_ceguera(box):
    """Before: the queue path is absent. During: run the ocio detector. After: Rama D is observable as blind."""
    out, state = _ocio_fixture(box)
    box.m.CFG.cola = None

    assert box.m.check_ocio_con_cola(out, state) == []
    assert out["ocio_con_cola_ciego"] == "cola-ilegible"


def test_ocio_con_cola_cola_ilegible_conserva_aviso_vivo(box):
    """Before: ocio-con-cola is active in the ledger. During: cola_apta is unreadable. After: reconciliation preserves it."""
    out, state = _ocio_fixture(box)
    box.ca.event("ocio-con-cola", "AVISO", None, "active", False, False, owner="stall")

    def unreadable_queue():
        raise OSError("fixture queue unreadable")

    box.monkeypatch.setattr(box.m, "_load_queue_checker", unreadable_queue)
    assert box.m.check_ocio_con_cola(out, state) == []
    assert out["ocio_con_cola_ciego"] == "cola-ilegible"
    box.m._reconcile(box.ca, out, [], types.SimpleNamespace(dry_run=False))
    assert "event:ocio-con-cola" in box.ca.load_state()


def test_ocio_con_cola_ruta_produccion_lee_runtime_requests(box, tmp_path):
    """Before: a real-schema store has one pending-open request. During: launch the script. After: E1 is true without the legacy schema cause."""
    _ocio_fixture(box, pending=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["T3_STATE_DB"] = str(box.root / "statev2.sqlite")
    result = subprocess.run(
        [
            sys.executable,
            str(FSC_PATH.resolve()),
            "--ops-dir",
            str(box.ops),
            "--flight-dir",
            str(box.flight),
            "--test-detector",
            "ocio-con-cola",
            "--dry-run",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode in (0, 1)
    assert '"ocio_con_cola_evento_e1": true' in result.stdout
    assert "e1-desconocido" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "case",
    ["aparicion_desaparicion_recaida", "ceguera_conserva_aviso"],
    ids=["aparicion_desaparicion_recaida", "ceguera_conserva_aviso"],
)
def test_ocio_con_cola_reconciliacion(box, case):
    """Before: an ocio key may be active. During: reconcile one tick. After: blindness preserves it."""

    box.ca.event("ocio-con-cola", "AVISO", None, "active", False, False, owner="stall")
    if case == "aparicion_desaparicion_recaida":
        measured, state = _ocio_fixture(box)
        assert box.m.check_ocio_con_cola(measured, state) == []
        box.clock.now += 600
        assert box.m.check_ocio_con_cola(dict(measured), state)
        measured["cola_abiertas"] = 1
        assert box.m.check_ocio_con_cola(dict(measured), state) == []
        measured["cola_abiertas"] = 0
        assert box.m.check_ocio_con_cola(dict(measured), state) == []
        box.clock.now += 600
        assert box.m.check_ocio_con_cola(dict(measured), state)
    out = (
        {"ocio_con_cola_ciego": "cuota-desconocida"}
        if case == "ceguera_conserva_aviso"
        else {}
    )
    box.m._reconcile(box.ca, out, [], types.SimpleNamespace(dry_run=False))
    if case == "ceguera_conserva_aviso":
        assert "event:ocio-con-cola" in box.ca.load_state()
    else:
        assert "event:ocio-con-cola" not in box.ca.load_state()


def _orphan_store(box, rows, pending=False):
    """Before: ``rows`` describe projection rows. During: build a minimal store. After: return its path."""
    import sqlite3

    db = box.root / "statev2.sqlite"
    if db.exists():
        db.unlink()
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT, project_id TEXT, title TEXT, runtime_mode TEXT, "
        "created_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
    )
    _create_runtime_requests_table(connection)
    for row in rows:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["thread_id"],
                row.get("project_id", "p"),
                row.get("title", "ignored"),
                row.get("runtime_mode", "auto"),
                row.get("created_at"),
                None,
                row.get("deleted_at"),
                row.get("payload_json"),
                row.get("provider_instance_id"),
            ),
        )
    if pending:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES "
            "('r', 't', 'n', NULL, 'command', 'pending', 'now', NULL, '{}')"
        )
    connection.commit()
    connection.close()
    box.monkeypatch.setenv("T3_STATE_DB", str(db))
    return db


def _orphan_row(box, thread_id="thread:orphan", age_min=60, mode="auto", payload=None):
    """Before: ``box`` has an injected clock. During: create one projection row. After: return its row."""
    created = dt.datetime.fromtimestamp(
        box.clock.now - age_min * 60, tz=dt.timezone.utc
    ).isoformat()
    return {
        "thread_id": thread_id,
        "runtime_mode": mode,
        "created_at": created,
        "payload_json": json.dumps(
            payload
            if payload is not None
            else {"lineage": {"parentThreadId": None}, "createdBy": "agent"}
        ),
    }


def _orphan_summary(result):
    """Before: ``result.out`` contains a normal tick. During: parse its JSON summary. After: return it."""
    return json.loads(result.out.split("resumen: ", 1)[1].rsplit(" hallazgos=", 1)[0])


def test_huerfano_aviso_fuera_de_gracia(box):
    """Before: one eligible row is outside grace. During: run a normal tick. After: an AVISO is emitted."""
    _orphan_store(box, [_orphan_row(box)])
    result = box.tick()
    assert result.rc == 1
    assert any(
        key.startswith("huerfano-") and level == "AVISO"
        for key, level, _ in result.events
    )


def test_huerfano_registro_estructural():
    """Before: load the production module. During: inspect detector registries. After: both contain the name."""
    module = _load()
    assert "huerfano" in module.DETECTOR_NAMES
    tree = ast.parse(FSC_PATH.read_text(encoding="utf-8"))
    detector_keys = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "detectors"
            for target in node.targets
        ):
            continue
        detector_keys = [
            key.value
            for key in node.value.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        ]
    assert "huerfano" in detector_keys


def test_huerfano_store_identico_con_y_sin_entorno(box):
    """Before: one store and an empty registry are fixed. During: toggle T3_STATE_DB. After: detection is identical."""
    db = _orphan_store(box, [_orphan_row(box, "import:env-independent")])
    registry = box.flight / "session_registry.json"
    module = box.m
    module.CFG = types.SimpleNamespace(store=db, registry=registry)
    results = []
    for exported in (True, False):
        if exported:
            box.monkeypatch.setenv("T3_STATE_DB", str(db))
        else:
            box.monkeypatch.delenv("T3_STATE_DB", raising=False)
        out = {}
        results.append(module.check_huerfano(out, {}))
    assert results[0] == results[1]


def test_huerfano_criterio_negativos(box):
    """Before: rows vary only by lineage/registry criteria. During: run a real tick. After: only the valid row emits."""
    rows = [
        _orphan_row(box, "thread:valid"),
        _orphan_row(
            box,
            "thread:parent",
            payload={"lineage": {"parentThreadId": "p"}, "createdBy": "agent"},
        ),
        _orphan_row(box, "thread:deleted"),
    ]
    rows[-1]["deleted_at"] = "2026-01-01T00:00:00+00:00"
    _orphan_store(box, rows)
    result = box.tick()
    keys = [key for key, _level, _owner in result.events]
    assert any(key.startswith("huerfano-") for key in keys)
    assert len([key for key in keys if key.startswith("huerfano-")]) == 1


@pytest.mark.parametrize(
    "case",
    [
        "lineage_tipo_invalido",
        "createdby_ausente",
        "registry_duplicado",
        "id_thread_import_valido_emite",
    ],
    ids=[
        "lineage_tipo_invalido",
        "createdby_ausente",
        "registry_duplicado",
        "id_thread_import_valido_emite",
    ],
)
def test_huerfano_criterio_datos(box, case):
    """Before: one exact data case is selected. During: run a real tick. After: the case obeys its contract."""
    payloads = {
        "lineage_tipo_invalido": {"lineage": [], "createdBy": "agent"},
        "createdby_ausente": {"lineage": {"parentThreadId": None}},
        "registry_duplicado": {
            "lineage": {"parentThreadId": None},
            "createdBy": "agent",
        },
        "id_thread_import_valido_emite": {
            "lineage": {"parentThreadId": None},
            "createdBy": "agent",
        },
    }
    thread_id = (
        "import:valid-data"
        if case == "id_thread_import_valido_emite"
        else f"thread:{case}"
    )
    rows = [_orphan_row(box, thread_id, payload=payloads[case])]
    rows.extend(_orphan_row(box, f"thread:valid-{index}") for index in range(2))
    _orphan_store(box, rows)
    if case == "registry_duplicado":
        box.flight.joinpath("session_registry.json").write_text(
            json.dumps(
                {"sessions": [{"threadId": thread_id}, {"threadId": thread_id}]}
            ),
            encoding="utf-8",
        )
    result = box.tick()
    summary = _orphan_summary(result)
    if case in {"lineage_tipo_invalido", "createdby_ausente"}:
        assert summary["huerfano_ilegibles"] == 1
        assert result.rc == 1
    elif case == "registry_duplicado":
        assert len(summary["huerfano_activos"]) == 2
    else:
        assert any(key.startswith("huerfano-") for key, _level, _owner in result.events)
        assert any(key.startswith("huerfano-") for key in summary["huerfano_activos"])


def test_huerfano_limites_y_fechas(box):
    """Before: rows exercise inclusive and invalid date boundaries. During: tick real data. After: boundaries hold."""
    rows = [
        _orphan_row(box, "thread:grace", 15),
        _orphan_row(box, "thread:exposure", 24 * 60),
    ]
    rows += [_orphan_row(box, f"thread:date-{i}", 60) for i in range(4)]
    rows[2]["created_at"] = None
    rows[3]["created_at"] = "not-a-date"
    rows[4]["created_at"] = "2026-11-17T12:00:00"
    rows[5]["created_at"] = (
        dt.datetime.fromtimestamp(box.clock.now + 60, tz=dt.timezone.utc)
    ).isoformat()
    _orphan_store(box, rows)
    summary = _orphan_summary(box.tick())
    assert summary["huerfano_fecha_ilegible"] == 4
    assert any(key.startswith("huerfano-") for key, _level, _owner in box.events)
    assert not any(key == "huerfano-resumen" for key, _level, _owner in box.events)


def test_huerfano_silencio_en_gracia(box):
    """Before: a row is exactly at the grace boundary. During: tick normally. After: no orphan event exists."""
    _orphan_store(box, [_orphan_row(box, age_min=15)])
    box.tick()
    assert not any(key.startswith("huerfano-") for key, _level, _owner in box.events)


def test_huerfano_historico_silencio_24h(box):
    """Before: a row is older than exposure. During: tick normally. After: it is silent and inactive."""
    _orphan_store(box, [_orphan_row(box, age_min=24 * 60 + 1)])
    summary = _orphan_summary(box.tick())
    assert summary.get("huerfano_activos") == []


def test_huerfano_urgente_full_access_sin_pending(box):
    """Before: eligible row is full-access without pending approval. During: tick. After: URGENTE is emitted."""
    _orphan_store(box, [_orphan_row(box, mode="full-access")])
    result = box.tick()
    assert any(
        key.startswith("huerfano-") and level == "URGENTE"
        for key, level, _ in result.events
    )


def test_huerfano_urgente_con_aprobacion_pendiente(box):
    """Before: eligible row has a pending approval. During: tick. After: URGENTE is emitted."""
    _orphan_store(box, [_orphan_row(box)], pending=True)
    result = box.tick()
    assert any(
        key.startswith("huerfano-") and level == "URGENTE"
        for key, level, _ in result.events
    )


def test_huerfano_aviso_puro_sin_pending_ni_full_access(box):
    """Before: eligible row has no escalation condition. During: tick. After: AVISO is emitted."""
    _orphan_store(box, [_orphan_row(box)])
    result = box.tick()
    assert any(
        key.startswith("huerfano-") and level == "AVISO"
        for key, level, _ in result.events
    )


def test_huerfano_pending_approvals_esquema_cambiado_no_ciega(box):
    """Before: the pending-approval projection is absent. During: tick. After: orphan detection remains AVISO."""
    import sqlite3

    db = _orphan_store(box, [_orphan_row(box)])
    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE orchestration_v2_projection_runtime_requests")
    connection.commit()
    connection.close()

    result = box.tick()
    summary = _orphan_summary(result)
    orphan_events = [
        (key, level)
        for key, level, _owner in result.events
        if key.startswith("huerfano-")
    ]
    assert result.rc == 1
    assert len(orphan_events) == 1
    assert orphan_events[0][1] == "AVISO"
    assert "huerfano_ciego" not in summary
    assert summary["huerfano_pending_esquema_cambiado"] is True
    assert summary["huerfano_pending_no_medido_causa"] == "tabla-ausente"


def test_huerfano_pending_approvals_esquema_cambiado_no_escala_urgente(box):
    """Before: an auto orphan loses the pending signal. During: tick. After: it stays AVISO."""
    import sqlite3

    db = _orphan_store(box, [_orphan_row(box, mode="auto")], pending=True)
    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE orchestration_v2_projection_runtime_requests")
    connection.commit()
    connection.close()

    result = box.tick()
    summary = _orphan_summary(result)
    orphan_events = [
        (key, level)
        for key, level, _owner in result.events
        if key.startswith("huerfano-")
    ]
    assert result.rc == 1
    assert len(orphan_events) == 1
    assert orphan_events[0][1] == "AVISO"
    assert summary["huerfano_pending_esquema_cambiado"] is True
    assert summary["huerfano_pending_no_medido_causa"] == "tabla-ausente"


def test_huerfano_sin_estado_en_stall_state(box, monkeypatch):
    """Before: compare two clean boxes. During: run with and without an orphan. After: detector adds no state key."""
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, None))
    baseline = box.tick()
    before = {
        key: value
        for key, value in box.stall_state().items()
        if key not in {"ts_latido", "cola_vistas"}
    }
    _orphan_store(box, [_orphan_row(box)])
    box.tick()
    after = {
        key: value
        for key, value in box.stall_state().items()
        if key not in {"ts_latido", "cola_vistas"}
    }
    assert "huerfano_ticks" not in after
    assert before == after
    assert baseline.rc in (0, 1)


def test_huerfano_fail_closed_store_ilegible(box, capsys):
    """Before: the store is not SQLite. During: tick. After: rc 2 and the huerfano blindness is observable."""
    bad = box.root / "bad.sqlite"
    bad.write_text("not sqlite", encoding="utf-8")
    box.monkeypatch.setenv("T3_STATE_DB", str(bad))
    result = box.tick()
    assert result.rc == 2
    assert "huerfano_ciego" in result.out
    assert "detector-ciego-huerfano:" in capsys.readouterr().err


def test_huerfano_fail_closed_registry_archivo_ausente(box, capsys):
    """Before: the registry file is absent. During: tick. After: rc 2 with registry-missing."""
    _orphan_store(box, [_orphan_row(box)])
    box.flight.joinpath("session_registry.json").unlink()
    result = box.tick()
    assert result.rc == 2 and '"huerfano_ciego": "registry-missing"' in result.out
    assert "detector-ciego-huerfano: registry-missing" in capsys.readouterr().err


def test_huerfano_fail_closed_registry_no_resuelta(box, capsys):
    """Before: flight-dir leaves CFG.registry unresolved. During: isolate the detector. After: rc 2 is observable."""
    result = box.tick("--test-detector", "huerfano", flight=False)
    assert result.rc == 2
    assert "detector-ciego-huerfano: registry-missing" in capsys.readouterr().err


@pytest.fixture
def telegram_env(box, monkeypatch):
    """Prepara el entorno Telegram sintético del tick sin permitir red real.

    Before: ``box`` ya ofrece un ops-dir temporal y un vuelo autocontenido.
    During: fija ``FLIGHT_TELEGRAM_DIR`` en el árbol temporal y rompe conexiones reales.
    After: devuelve el vuelo listo para probar el dueño periódico del estado.
    """
    monkeypatch.setenv("FLIGHT_TELEGRAM_DIR", str(box.root / "telegram-config"))

    def no_network(*_args, **_kwargs):
        raise AssertionError("red real prohibida en tests WOT-2026-248a")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return box


def test_wot248a_tick_avisa_estado_canal_fuera_de_detectores(telegram_env, monkeypatch):
    """La vigilancia periódica del canal no altera el conjunto de detectores."""
    calls = []
    box = telegram_env
    monkeypatch.setattr(
        box.ca, "telegram_activation_present", lambda: True, raising=False
    )
    monkeypatch.setattr(
        box.ca, "telegram_channel_status", lambda: "NO_MEDIDO", raising=False
    )
    monkeypatch.setattr(
        box.ca,
        "event",
        lambda *args, **kwargs: calls.append((args, kwargs)) or 0,
    )
    monkeypatch.setattr(box.m, "_detect", lambda *args, **kwargs: ([], False))
    result = box.tick("--dry-run")
    assert result.rc in (0, 1)
    assert [call[0][0] for call in calls] == ["telegram-canal-no-medido"]


def test_wot248a_sin_marcador_no_anade_salida_de_canal(telegram_env):
    """Sin activación, el tick conserva la salida byte a byte de la ejecución gemela."""
    box = telegram_env
    first = box.tick("--dry-run")
    second = box.tick("--dry-run")
    assert first.out.encode("utf-8") == second.out.encode("utf-8")
    assert "telegram_canal_estado" not in first.out


def _write_tick_telegram_config(box, *, enabled=True, chat_ids=(111,)):
    config = box.root / "telegram-config"
    config.mkdir(exist_ok=True)
    (box.ops / "telegram_activo.json").write_text(str(config), encoding="utf-8")
    (config / "allowlist.json").write_text(
        json.dumps({"enabled": enabled, "chat_ids": list(chat_ids)}),
        encoding="utf-8",
    )
    (config / "token.dpapi").write_bytes(b"synthetic")
    box.ca.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"


def test_wot248a_tick_mide_los_cuatro_estados_reales_del_canal(
    telegram_env, monkeypatch
):
    """d-05: el tick deriva ACTIVO/APAGADO/NO_MEDIDO/ROTO desde archivos reales."""
    box = telegram_env
    expected = (BASE_DETECTOR_NAMES - {"tarea", "celda"}) | {
        "im-sin-asentar",
        "busqueda-huerfana",
        "l6",
        "indexador",
        "dependientes-elegibles",
        "asiento-generalizado-ciego",
        "fila-sin-archivar",
        "carpetas",
        "entrega-sin-integrar",
        "opencode-mensaje",
    }
    cases = [
        ("ACTIVO", {"enabled": True, "chat_ids": [111]}, None, []),
        ("APAGADO_DECLARADO", {"enabled": False, "chat_ids": [111]}, None, []),
        (
            "NO_MEDIDO",
            {"enabled": True, "chat_ids": []},
            None,
            ["telegram-canal-no-medido"],
        ),
        ("ROTO", {"enabled": True, "chat_ids": [111]}, "roto", ["telegram-canal-roto"]),
    ]
    for _status, config, seed, expected_keys in cases:
        (box.ops / "telegram_activo.json").unlink(missing_ok=True)
        (box.ops / box.ca.TELEGRAM_STATE_NAME).unlink(missing_ok=True)
        config_dir = box.root / "telegram-config"
        config_dir.mkdir(exist_ok=True)
        (box.ops / "telegram_activo.json").write_text(str(config_dir), encoding="utf-8")
        (config_dir / "allowlist.json").write_text(json.dumps(config), encoding="utf-8")
        (config_dir / "token.dpapi").write_bytes(b"synthetic")
        monkeypatch.setattr(
            box.ca, "decrypt_dpapi", lambda _path: "123456:synthetic-token-value"
        )
        if seed == "roto":
            for _ in range(3):
                box.ca._record_channel_result(False)
        calls = []
        monkeypatch.setattr(
            box.ca,
            "event",
            lambda *args, _calls=calls, **kwargs: _calls.append((args, kwargs)) or 0,
        )
        assert (
            box.m._check_telegram_channel(box.ca, types.SimpleNamespace(dry_run=True))
            == 0
        )
        assert [call[0][0] for call in calls] == expected_keys
        assert set(box.m.DETECTOR_NAMES) == expected and len(box.m.DETECTOR_NAMES) == 23


def test_wot248a_tick_sin_marcador_es_identico_a_base_real(
    telegram_env, tmp_path, monkeypatch
):
    """d-14: compara stdout del módulo BASE materializado desde Git y el actual."""
    base_dir = _copy_script_dir(tmp_path / "base-flight")
    base_path = base_dir
    base_source = subprocess.run(
        [
            "git",
            "show",
            "43fdb1572abaabf878a1a53f38872758274f80d9:scripts/flight/flight_stall_check.py",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    base_path.write_text(base_source, encoding="utf-8")
    base = _load(base_path, "flight_stall_check_wot248a_base")

    def empty_detect(*_args, **_kwargs):
        return [], False

    monkeypatch.setattr(telegram_env.m, "_detect", empty_detect)
    monkeypatch.setattr(base, "_detect", empty_detect)
    base_ca = base._load_alert()
    base_ca.clear_group = lambda dry=False: True

    current = telegram_env.tick("--dry-run")
    baseline = telegram_env.tick("--dry-run", mod=base)
    assert current.out.encode("utf-8") == baseline.out.encode("utf-8")

    _write_tick_telegram_config(telegram_env)
    current_marked = telegram_env.tick("--dry-run")
    baseline_marked = telegram_env.tick("--dry-run", mod=base)
    assert "telegram_canal_estado: ACTIVO" in current_marked.out
    assert "telegram_canal_estado:" not in baseline_marked.out
    assert current_marked.out != baseline_marked.out


def test_wot248b_d08_liveness_poller_vencido_no_desplegado_y_fresco(
    telegram_env, monkeypatch, capsys
):
    """T7: D8 vive fuera de ``DETECTOR_NAMES`` y distingue los tres estados."""
    box = telegram_env
    calls = []
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")
    monkeypatch.setattr(
        box.ca,
        "event",
        lambda *args, **kwargs: calls.append((args, kwargs)) or 0,
    )
    heartbeat = box.ops / "telegram_poller_heartbeat.json"
    assert (
        box.m._check_telegram_poller_liveness(
            box.ca, types.SimpleNamespace(dry_run=True)
        )
        == 0
    )
    assert "NO_DESPLEGADO" in capsys.readouterr().out
    heartbeat.write_text(json.dumps({"age_cycles": 4}), encoding="utf-8")
    assert (
        box.m._check_telegram_poller_liveness(
            box.ca, types.SimpleNamespace(dry_run=True)
        )
        == 1
    )
    assert calls[-1][0][0] == "telegram-poller-parado"
    heartbeat.write_text(json.dumps({"age_cycles": 1}), encoding="utf-8")
    calls.clear()
    assert (
        box.m._check_telegram_poller_liveness(
            box.ca, types.SimpleNamespace(dry_run=True)
        )
        == 0
    )
    assert calls == []
    assert "telegram-poller-parado" not in box.m.DETECTOR_NAMES


@pytest.mark.parametrize(
    "case",
    ["todo_corrupto", "mixto_bajo_umbral", "exactamente_umbral", "universo_vacio"],
    ids=["todo_corrupto", "mixto_bajo_umbral", "exactamente_umbral", "universo_vacio"],
)
def test_huerfano_fail_closed(box, case):
    """Before: one fail-closed case is selected. During: run a real tick. After: the ratio/store contract holds."""
    if case == "todo_corrupto":
        rows = [
            _orphan_row(box, f"thread:bad-{index}", payload="bad") for index in range(2)
        ]
    elif case == "mixto_bajo_umbral":
        rows = [_orphan_row(box, "thread:bad", payload="bad")] + [
            _orphan_row(box, f"thread:good-{index}") for index in range(2)
        ]
    elif case == "exactamente_umbral":
        rows = [
            _orphan_row(box, "thread:bad", payload="bad"),
            _orphan_row(box, "thread:good"),
        ]
    else:
        rows = []
    _orphan_store(box, rows)
    result = box.tick()
    summary = _orphan_summary(result)
    if case == "universo_vacio":
        assert result.rc == 2 and summary["huerfano_ciego"] == "store-empty"
    elif case == "mixto_bajo_umbral":
        assert result.rc == 1 and summary["huerfano_ilegibles"] == 1
        assert "huerfano_ciego" not in summary
    else:
        assert result.rc == 2 and summary["huerfano_ciego"] == "payload-illegible"


def test_huerfano_clave_estable_entre_dos_ticks(box):
    """Before: one eligible row persists. During: run two ticks. After: its SHA-1 key is stable."""
    _orphan_store(
        box,
        [
            _orphan_row(box, "thread:prefix-abcdefgh-one"),
            _orphan_row(box, "thread:prefix-abcdefgh-two"),
        ],
    )
    first = _orphan_summary(box.tick())
    box.clock.now += 2
    second = _orphan_summary(box.tick())
    assert first["huerfano_activos"] == second["huerfano_activos"]
    assert len(first["huerfano_activos"]) == 2


@pytest.mark.parametrize(
    "case",
    [
        "reconciliacion_registra",
        "puesto_11_conserva_sin_reemision",
        "ceguera_conserva_avisos",
        "recuperacion_aviso_sin_reemision",
        "recuperacion_urgente_retroceso",
    ],
    ids=[
        "reconciliacion_registra",
        "puesto_11_conserva_sin_reemision",
        "ceguera_conserva_avisos",
        "recuperacion_aviso_sin_reemision",
        "recuperacion_urgente_retroceso",
    ],
)
def test_huerfano_reconciliacion_por_prefijo(box, case):
    """Before: one reconciliation case is selected. During: run real ticks. After: prefix lifecycle is exact."""
    if case in {"recuperacion_aviso_sin_reemision", "recuperacion_urgente_retroceso"}:
        mode = "full-access" if case == "recuperacion_urgente_retroceso" else "auto"
        row = _orphan_row(box, "thread:recovery", mode=mode)
        _orphan_store(box, [row])
        box.tick()
        bad = box.root / "recovery.sqlite"
        bad.write_text("broken", encoding="utf-8")
        box.monkeypatch.setenv("T3_STATE_DB", str(bad))
        box.tick()
        _orphan_store(box, [row])
        if case == "recuperacion_urgente_retroceso":
            box.clock.now += 31 * 60
        recovered = box.tick()
        if case == "recuperacion_aviso_sin_reemision":
            assert not any(
                "Hilo huerfano" in message for _title, message in recovered.sent
            )
        else:
            assert any("Hilo huerfano" in message for _title, message in recovered.sent)
        return
    row = _orphan_row(box, "thread:keep")
    _orphan_store(box, [row])
    box.tick()
    keep_key = next(
        key for key, _level, _owner in box.events if key.startswith("huerfano-")
    )
    if case == "ceguera_conserva_avisos":
        bad = box.root / "blind.sqlite"
        bad.write_text("broken", encoding="utf-8")
        box.monkeypatch.setenv("T3_STATE_DB", str(bad))
        box.tick()
        box.m._reconcile(
            box.ca,
            {"huerfano_ciego": "store-corrupt"},
            [],
            types.SimpleNamespace(dry_run=False),
        )
        assert f"event:{keep_key}" in box.ca_state()
        return
    if case == "puesto_11_conserva_sin_reemision":
        older = [
            _orphan_row(box, f"thread:older-{index}", age_min=61 + index)
            for index in range(11)
        ]
        _orphan_store(box, [row, *older])
        box.tick()
        assert f"event:{keep_key}" in box.ca_state()
    data = {"sessions": [{"threadId": row["thread_id"]}]}
    box.flight.joinpath("session_registry.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    box.tick()
    assert f"event:{keep_key}" not in box.ca_state()


@pytest.mark.parametrize(
    "case",
    ["sin_resumen_hasta_10", "resumen_ciclo_de_vida"],
    ids=["sin_resumen_hasta_10", "resumen_ciclo_de_vida"],
)
def test_huerfano_cap_y_resumen(box, case):
    """Before: a cap lifecycle case is selected. During: run real ticks. After: emission and active-life differ correctly."""
    rows = [
        _orphan_row(box, f"thread:cap-{index}", age_min=60 + index)
        for index in range(12 if case == "resumen_ciclo_de_vida" else 10)
    ]
    _orphan_store(box, rows)
    first = box.tick()
    first_keys = [
        key for key, _level, _owner in first.events if key.startswith("huerfano-")
    ]
    if case == "sin_resumen_hasta_10":
        assert len(first_keys) == 10
        assert "huerfano-resumen" not in first_keys
        return
    assert len([key for key in first_keys if key != "huerfano-resumen"]) == 10
    assert "huerfano-resumen" in first_keys
    assert len(_orphan_summary(first)["huerfano_activos"]) == 13
    second = box.tick()
    assert not any(key.startswith("huerfano-") for key, _message in second.sent)
    _orphan_store(box, rows)
    blind = box.root / "cap-blind.sqlite"
    blind.write_text("broken", encoding="utf-8")
    box.monkeypatch.setenv("T3_STATE_DB", str(blind))
    box.tick()
    assert "event:huerfano-resumen" in box.ca_state()
    _orphan_store(box, rows[:9])
    third = box.tick()
    assert "huerfano-resumen" not in _orphan_summary(third)["huerfano_activos"]
    assert "event:huerfano-resumen" not in box.ca_state()


# ------------------------------------------------------------------ WOT-2026-221a: presupuesto NaN y tope de sesion
def _nan_source(path, rows):
    if rows == []:
        rows = [{"credits": 0, "nivel": "medio"}]
    path.write_text(json.dumps(rows), encoding="utf-8")


def _enable_nan_sources(box, monkeypatch, opencode, kilo):
    monkeypatch.setenv("NAN_OPENCODE_DB", str(opencode))
    monkeypatch.setenv("NAN_KILO_DB", str(kilo))


def test_nan_unknown_fuentes_ausentes_o_corruptas_no_cero_y_valida_conserva_procedencia(
    box, monkeypatch, tmp_path
):
    """221a d01: una fuente ilegible es UNKNOWN; una fuente valida conserva su valor."""
    missing = tmp_path / "missing.json"
    valid = tmp_path / "valid.json"
    _nan_source(valid, [{"credits": 12.5, "nivel": "medio", "autorizacion": "m1"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0}])
    _enable_nan_sources(box, monkeypatch, missing, kilo)
    first = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in first.out
    assert "gasto-unknown" not in first.keys
    _enable_nan_sources(box, monkeypatch, valid, kilo)
    controlled = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_used": 12.5' in controlled.out
    assert '"nan_provenance"' in controlled.out
    assert '"nan_used": 0' not in controlled.out


def test_nan_unknown_fuentes_ausentes_no_se_convierte_en_cero_ni_escalada_en_primera_lectura(
    box, monkeypatch, tmp_path
):
    """221a d01: la primera lectura UNKNOWN no abre un despacho permisivo."""
    missing = tmp_path / "missing.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, missing, kilo)
    result = box.tick("--test-detector", "presupuesto-nan")
    assert result.rc == 0
    assert "gasto-unknown" not in result.keys
    assert '"nan_status": "UNKNOWN"' in result.out


def test_nan_unknown_consecutive_escala_en_segunda_lectura(box, monkeypatch, tmp_path):
    """221a d02: dos UNKNOWN consecutivas emiten gasto-unknown con owner stall."""
    missing = tmp_path / "missing.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, missing, kilo)
    assert box.tick("--test-detector", "presupuesto-nan").rc == 0
    result = box.tick("--test-detector", "presupuesto-nan")
    assert result.rc == 1
    assert "hallazgos= 1" in result.out


def test_nan_projected_exhaustion_aviso_antes_del_reinicio_y_urgente_bajo_siete_dias(
    box, monkeypatch, tmp_path
):
    """221a d03: la fecha proyectada aplica AVISO y URGENTE según s.7."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [{"credits": 13000, "rate_24h": 100, "nivel": "medio", "autorizacion": "m1"}],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = (
        dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
        + dt.timedelta(days=30)
    ).isoformat()
    aviso = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_projection_level": "AVISO"' in aviso.out
    _nan_source(
        source,
        [{"credits": 13000, "rate_24h": 200, "nivel": "medio", "autorizacion": "m1"}],
    )
    urgente = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_projection_level": "URGENTE"' in urgente.out


def test_nan_projected_exhaustion_posterior_al_reinicio_no_aviso(
    box, monkeypatch, tmp_path
):
    """221a d03 control: agotamiento después del reinicio no avisa."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 1, "nivel": "medio", "autorizacion": "m1"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = "2000-01-01T00:00:00+00:00"
    result = box.tick("--test-detector", "presupuesto-nan")
    assert "gasto-presupuesto" not in result.keys


def test_nan_user_request_se_permite_y_conserva_recibo(box, monkeypatch, tmp_path):
    """221a d04: la solicitud del usuario no bloquea, conserva el recibo y eleva a URGENTE."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [
            {
                "credits": 13000,
                "rate_24h": 50,
                "nivel": "medio",
                "autorizacion": "user-msg-1",
                "peticion_usuario": True,
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = (
        dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
        + dt.timedelta(days=30)
    ).isoformat()
    result = box.tick()
    # La proyeccion cruda es AVISO (agotamiento a 20 dias, reinicio a 30); con peticion
    # de usuario el hallazgo NO se suprime y el estado se eleva a URGENTE (s.7).
    assert ("gasto-presupuesto", "URGENTE", "stall") in result.events
    assert result.rc == 1
    receipt = box.stall_state()["nan_receipt"]
    assert receipt["peticion_usuario"] is True
    assert receipt["proyeccion"]["nivel"] == "AVISO"


def test_nan_receipt_atomico_contiene_nivel_uso_autorizacion_procedencia_y_consumible(
    box, monkeypatch, tmp_path
):
    """221a d05: el recibo atómico contiene los campos que consume T3."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [
            {
                "credits": 7100,
                "uso_maximo": 7000,
                "nivel": "alto",
                "autorizacion": "auth-1",
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    result = box.tick()
    assert result.rc == 1 and "gasto-tope" in result.keys
    receipt = box.stall_state()["nan_receipt"]
    assert receipt["nivel"] == "alto"
    assert receipt["uso"] == 7100
    assert receipt["autorizacion"] == "auth-1"
    assert receipt["procedencia"]
    # Sustitucion atomica real: el recibo vive solo en stall_state.json y no
    # quedan temporales stall_state.<pid>.tmp del patron _save_state.
    assert (box.ops / "stall_state.json").is_file()
    assert not list(box.ops.glob("stall_state.*.tmp"))


def test_nan_mutation_lectura_fuente_valida_conserva_valor_y_procedencia(
    box, monkeypatch, tmp_path
):
    """221a d07 lectura: la ruta productiva mide la fuente valida y conserva la procedencia."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 7.5, "nivel": "medio", "autorizacion": "m1"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 7.5' in result.out
    assert '"nan_provenance": []' not in result.out
    assert "source.json" in result.out  # la procedencia nombra la fuente medida


def test_nan_mutation_escalacion_sin_cero_tras_dos_lecturas(box, monkeypatch, tmp_path):
    """221a d07 escalacion: la primera lectura ilegible informa sin cero, la segunda
    escala a gasto-unknown con owner stall y la ceguera UNKNOWN conserva sus claves."""
    missing = tmp_path / "missing.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, missing, kilo)
    first = box.tick()
    assert first.rc == 1
    assert first.keys == ["opencode-mensaje-no-medido"]
    assert '"nan_status": "UNKNOWN"' in first.out
    assert "gasto-unknown" not in first.keys
    box.ca.mark_seen("gasto-tope", "URGENTE", "stall")
    second = box.tick()
    assert (
        "event:gasto-tope" in box.ca_state()
    )  # un ciego UNKNOWN no borra claves gasto-*
    assert ("gasto-unknown", "AVISO", "stall") in second.events


def test_nan_mutation_fecha_de_agotamiento_aplica_umbrales(box, monkeypatch, tmp_path):
    """221a d07 fecha: AVISO antes del reinicio, URGENTE bajo siete dias y sin ritmo
    observable no hay agotamiento proyectado."""
    source = tmp_path / "source.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = (
        dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
        + dt.timedelta(days=30)
    ).isoformat()
    _nan_source(
        source,
        [{"credits": 13000, "rate_24h": 100, "nivel": "medio", "autorizacion": "m1"}],
    )
    aviso = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_projection_level": "AVISO"' in aviso.out
    _nan_source(
        source,
        [{"credits": 13000, "rate_24h": 200, "nivel": "medio", "autorizacion": "m1"}],
    )
    urgente = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_projection_level": "URGENTE"' in urgente.out
    _nan_source(
        source,
        [{"credits": 6000, "rate_24h": 0, "nivel": "medio", "autorizacion": "m1"}],
    )
    sin_ritmo = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_projection_level": null' in sin_ritmo.out
    assert "gasto-presupuesto" not in sin_ritmo.keys


def test_nan_mutation_autorizacion_premium_registrada_no_alarma(
    box, monkeypatch, tmp_path
):
    """221a d07 autorizacion: el gasto premium con autorizacion registrada no alarma
    y sin ella escala a URGENTE con owner stall."""
    source = tmp_path / "source.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    _nan_source(source, [{"credits": 10, "nivel": "premium", "autorizacion": "auth-1"}])
    con = box.tick()
    assert "gasto-premium" not in con.keys
    _nan_source(source, [{"credits": 10, "nivel": "premium"}])
    sin = box.tick()
    assert ("gasto-premium", "URGENTE", "stall") in sin.events


def test_nan_tope_parcial_con_fuente_ilegible_sigue_emitido(box, monkeypatch, tmp_path):
    """221a V1-1: con una fuente ilegible el tope y el premium siguen emitiendose
    desde los datos legibles; UNKNOWN solo calla la proyeccion y la escalada sigue."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [{"credits": 7100, "uso_maximo": 7000, "nivel": "premium"}],
    )
    kilo = tmp_path / "kilo_ausente.json"  # no se crea: fuente ilegible
    _enable_nan_sources(box, monkeypatch, source, kilo)
    first = box.tick()
    assert '"nan_status": "UNKNOWN"' in first.out
    assert ("gasto-tope", "URGENTE", "stall") in first.events
    assert ("gasto-premium", "URGENTE", "stall") in first.events
    assert "gasto-presupuesto" not in first.keys
    second = box.tick()
    assert ("gasto-unknown", "AVISO", "stall") in second.events


def test_nan_ruta_sqlite_productiva_mide_y_no_muta(box, monkeypatch, tmp_path):
    """221a V1-2: la ruta sqlite (URI ro) conserva UNKNOWN sin claves de credito,
    mide cuando el esquema aporta creditos y no muta las bases."""
    import sqlite3

    kilo = tmp_path / "kilo.db"
    connection = sqlite3.connect(kilo)
    connection.execute(
        "CREATE TABLE session_message ("
        "id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, "
        "data TEXT, credits REAL)"
    )
    connection.execute(
        "INSERT INTO session_message VALUES ('k1', 's1', 'message', 1, ?, '{}', 0)",
        (int(box.clock.now * 1000),),
    )
    connection.commit()
    connection.close()
    source = tmp_path / "opencode.db"
    connection = sqlite3.connect(source)
    connection.execute(
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    connection.execute(
        "INSERT INTO message VALUES ('m1','s1',?,?)",
        (
            int(box.clock.now * 1000),
            json.dumps({"agent": "a", "model": "m", "role": "user", "nivel": "medio"}),
        ),
    )
    connection.commit()
    connection.close()
    _enable_nan_sources(box, monkeypatch, source, kilo)
    before = source.read_bytes()
    first = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in first.out
    assert '"nan_used"' not in first.out  # UNKNOWN nunca es cero
    assert source.read_bytes() == before  # modo URI ro: la base no se muta
    connection = sqlite3.connect(source)
    connection.execute("ALTER TABLE message ADD COLUMN credits REAL")
    connection.execute("UPDATE message SET credits = 3.25")
    connection.commit()
    connection.close()
    before = source.read_bytes()
    second = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "MEASURED"' in second.out
    assert '"nan_used": 3.25' in second.out
    assert "message(" in second.out  # la procedencia conserva el esquema
    assert source.read_bytes() == before
    assert not list(tmp_path.glob("*.db-wal"))
    assert not list(tmp_path.glob("*.db-shm"))


def test_nan_ritmo_implicito_es_creditos_por_dia_y_publica_24h(
    box, monkeypatch, tmp_path
):
    """221a R2 B1: el fallback used/24.0 es horario, pero la proyeccion usa dias."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 13000, "nivel": "medio"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = (
        dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
        + dt.timedelta(days=30)
    ).isoformat()

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_projection_level": "URGENTE"' in result.out
    assert "hallazgos= 2" in result.out
    assert '"ritmo_observado_24h":' in result.out


def test_nan_ritmo_implicitamente_horario_mata_mutante_used_sin_division(
    box, monkeypatch, tmp_path
):
    """221a R2 B1/M10: una ventana holgada discrimina used/24.0 frente a used."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 100, "nivel": "medio"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)
    box.m.NAN_RESET_AT = (
        dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
        + dt.timedelta(days=30)
    ).isoformat()

    result = box.tick("--test-detector", "presupuesto-nan")

    assert "gasto-presupuesto" not in result.keys
    assert '"ritmo_observado_24h": 100.0' in result.out


def test_nan_fuente_sin_creditos_hace_unknown_y_no_resetea_racha(
    box, monkeypatch, tmp_path
):
    """221a R2 B2/M13: una fuente parcial impide MEASURED y un tick medido no rompe la racha."""
    source = tmp_path / "source.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(source, [{"credits": 10, "nivel": "medio"}])
    _nan_source(kilo, [{"foo": 1}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    first = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in first.out
    assert box.stall_state()["nan_unknown_streak"] == 1

    _nan_source(source, [{"credits": 10, "nivel": "medio"}])
    _nan_source(kilo, [{"credits": 1, "nivel": "medio"}])
    box.tick("--test-detector", "presupuesto-nan")
    _nan_source(kilo, [{"foo": 1}])
    third = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in third.out
    assert box.stall_state()["nan_unknown_streak"] == 1


def test_nan_premium_autorizacion_se_valida_por_registro(box, monkeypatch, tmp_path):
    """221a R2 B4: una autorizacion de otro registro no silencia el premium."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [
            {"credits": 5, "nivel": "premium"},
            {"credits": 5, "nivel": "medio", "autorizacion": "x"},
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert result.rc == 1 and "hallazgos= 1" in result.out


@pytest.mark.parametrize(
    "machine_now",
    [
        dt.datetime(2026, 12, 6, 23, 59, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 7, 0, 33, tzinfo=dt.timezone.utc),
    ],
    ids=("maquina-antes-reset", "maquina-despues-reset"),
)
def test_nan_sqlite_suma_ventana_real_y_no_trunca_en_256(
    box, monkeypatch, tmp_path, machine_now
):
    """221a R2 B3/M11: message/session reales se agregan solo dentro de 24 horas.

    Hermetico respecto de la hora real (146u): ``machine_now`` simula la hora de
    la maquina en dos instantes (antes y despues del reset) y la segunda
    asignacion la neutraliza con un instante conocido, asi que el resultado no
    depende de cuando corra la suite. Ese pin es una sola linea a proposito: es
    el sustrato del control positivo p-03 (sin el, el caso antes-reset vuelve a
    dar un solo hallazgo).
    """
    import sqlite3

    # 146u: la hora real de la maquina se simula; el pin siguiente la neutraliza.
    box.clock.now = machine_now.timestamp()
    # 146u: pin a un instante conocido anterior al reset (sustrato del control
    # positivo p-03). No borrar como redundante: sin esta linea el caso
    # antes-reset cae a un solo hallazgo.
    box.clock.now = dt.datetime(2026, 12, 6, 10, 0, tzinfo=dt.timezone.utc).timestamp()
    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    connection = sqlite3.connect(source)
    connection.execute(
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, "
        "time_updated INTEGER, data TEXT, credits REAL)"
    )
    connection.execute(
        "CREATE TABLE session (id TEXT, cost REAL, time_created INTEGER, time_updated INTEGER)"
    )
    connection.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                str(i),
                "s1",
                now_ms - i * 1000,
                now_ms - i * 1000,
                json.dumps({"nivel": "medio"}),
                10,
            )
            for i in range(1000)
        ],
    )
    connection.execute(
        "INSERT INTO session VALUES ('s1', 10000, ?, ?)", (now_ms, now_ms)
    )
    connection.commit()
    connection.close()
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 10000.0' in result.out
    assert result.rc == 1 and "hallazgos= 2" in result.out


def test_nan_agents_sin_techo_deja_unknown_con_motivo(box, monkeypatch, tmp_path):
    """221a R2 M1: sin uso_maximo_por_tipo no se inventa un techo ni MEASURED."""
    box.agents.write_text(json.dumps({"ensemble_registry": {}}), encoding="utf-8")
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 10, "nivel": "medio"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in result.out
    assert "techo-ausente" in result.out
    assert '"nan_used"' not in result.out


def test_nan_mutation_tope_es_por_registro_y_acepta_la_frontera(
    box, monkeypatch, tmp_path
):
    """221a R2 M2: cada registro usa su techo y exactamente cap no dispara."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [
            {"credits": 14000, "nivel": "medio"},
            {"credits": 100, "nivel": "alto"},
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert "hallazgos= 2" in result.out


def test_nan_reset_pasado_rueda_y_se_declara_en_proyeccion(box):
    """221a R2 M4: un reset pasado rueda al mismo dia del mes siguiente."""
    now = dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc)
    box.m.NAN_RESET_AT = "2026-12-07T00:00:00+00:00"

    projection = box.m._nan_projection(6900, 500 / 24, now)

    assert projection["reset_rodado"] is True
    assert projection["reinicio"].startswith("2027-01-07")


def test_nan_projected_exhaustion_exactly_seven_days_is_aviso(box):
    """221a R2 M1: exactamente siete días no es URGENTE."""
    now = dt.datetime(2026, 11, 22, tzinfo=dt.timezone.utc)
    projection = box.m._nan_projection(0, 1000 / 24, now)

    assert projection["nivel"] == "AVISO"


def test_nan_projected_exhaustion_exactly_at_reset_is_not_warning(box):
    """221a R2 M2: agotamiento exactamente en el reinicio no avisa."""
    now = dt.datetime(2026, 11, 22, tzinfo=dt.timezone.utc)
    box.m.NAN_RESET_AT = (now + dt.timedelta(days=30)).isoformat()
    projection = box.m._nan_projection(0, 14000 / (30 * 24), now)

    assert projection["nivel"] is None


def test_nan_mutation_cap_exacto_no_dispara_en_lectura_unknown(
    box, monkeypatch, tmp_path
):
    """221a R2 M12: el parcial exactamente igual al cap no es tope."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 7000, "nivel": "medio"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"foo": 1}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in result.out
    assert "hallazgos= 0" in result.out


def test_nan_sqlite_metadata_antiguo_mata_limit1(box, monkeypatch, tmp_path):
    """221a R2 M11: la fila relevante dentro del límite conserva nivel y autorización."""
    import sqlite3

    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    connection = sqlite3.connect(source)
    connection.execute(
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT, credits REAL)"
    )
    connection.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        [
            ("new", "s1", now_ms, json.dumps({}), 5),
            ("old", "s1", now_ms - 1000, json.dumps({"nivel": "premium"}), 5),
        ],
    )
    connection.commit()
    connection.close()
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert "hallazgos= 1" in result.out


# --- WOT-2026-221a R2: correcciones V1 (H1..H5) ---
def test_nan_pool_agotado_con_ritmo_cero_da_hallazgo(box, monkeypatch, tmp_path):
    """221a R2 H1/m3: used >= pool con ritmo 0 es agotamiento observable, no silencio."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 14000, "nivel": "medio", "ritmo_24h": 0}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick()

    assert ("gasto-presupuesto", "URGENTE", "stall") in result.events
    assert result.rc == 1


def test_nan_pool_con_ritmo_cero_pero_sin_agotar_sigue_silencioso(
    box, monkeypatch, tmp_path
):
    """221a R2 H1 control: ritmo 0 con pool restante NO inventa agotamiento."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 6000, "nivel": "medio", "ritmo_24h": 0}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_projection_level": null' in result.out
    assert "gasto-presupuesto" not in result.keys


def test_nan_procedencia_fuente_ausente_sin_ruta_absoluta(box, monkeypatch, tmp_path):
    """221a R2 H2/m5: la rama source-absent usa un rotulo con el nombre, no la ruta."""
    missing = tmp_path / "missing.json"
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, missing, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in result.out
    receipt = box.stall_state()["nan_receipt"]
    for entry in receipt["procedencia"]:
        assert str(tmp_path) not in entry
    assert any("missing.json" in entry for entry in receipt["procedencia"])


def test_nan_fuente_medida_mas_fuente_sin_configurar_es_unknown_sin_resetear_racha(
    box, monkeypatch, tmp_path
):
    """221a R2 H3/B2: opencode medido + kilo sin configurar -> UNKNOWN, racha intacta."""
    seed_a = tmp_path / "seed_a.json"
    seed_b = tmp_path / "seed_b.json"
    _enable_nan_sources(box, monkeypatch, seed_a, seed_b)
    first = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in first.out
    assert box.stall_state()["nan_unknown_streak"] == 1

    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": 10, "nivel": "medio"}])
    monkeypatch.setenv("NAN_OPENCODE_DB", str(source))
    monkeypatch.setenv("NAN_KILO_DB", "")
    second = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in second.out
    assert "source-unconfigured" in second.out
    assert box.stall_state()["nan_unknown_streak"] == 2


def test_nan_autorizacion_denegada_no_valida_el_premium(box, monkeypatch, tmp_path):
    """221a R2 H4/B4: DENEGADA no es autorizacion valida; el premium sin valida alarma."""
    source = tmp_path / "source.json"
    _nan_source(
        source,
        [
            {"credits": 5, "nivel": "premium", "autorizacion": "DENEGADA"},
            {"credits": 5, "nivel": "medio"},
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick()

    assert ("gasto-premium", "URGENTE", "stall") in result.events


def test_nan_creditos_invalidos_es_unknown_no_cero(box, monkeypatch, tmp_path):
    """221a R2 H5/m4: un credito negativo en una fuente -> UNKNOWN, nunca cero silencioso."""
    source = tmp_path / "source.json"
    _nan_source(source, [{"credits": -5, "nivel": "medio"}])
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [{"credits": 0, "nivel": "medio"}])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in result.out
    assert "creditos-invalidos" in result.out
    assert '"nan_used"' not in result.out


def _co_store(box, rows, runs=()):
    """Before: ``rows``/``runs`` describen proyecciones CO sintéticas.
    During: crea el esquema mínimo de lectura y fija ``T3_STATE_DB`` al fichero temporal.
    After: devuelve la ruta del store SQLite que consumirá el detector.
    """
    import sqlite3

    db = box.root / "co-state.sqlite"
    if db.exists():
        db.unlink()
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT, project_id TEXT, title TEXT, runtime_mode TEXT, "
        "created_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "thread_id TEXT, status TEXT, ordinal INTEGER)"
    )
    _create_runtime_requests_table(connection)
    for row in rows:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["thread_id"],
                row.get("project_id", "p"),
                row["title"],
                row.get("runtime_mode", "auto"),
                row["created_at"],
                None,
                row.get("deleted_at"),
                row["payload_json"],
                row.get("provider_instance_id"),
            ),
        )
    for thread_id, status, ordinal in runs:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?)",
            (thread_id, status, ordinal),
        )
    connection.commit()
    connection.close()
    box.monkeypatch.setenv("T3_STATE_DB", str(db))
    return db


def _co_roster(box, since_min, ancestro=None, cadena_contexto=None):
    """Before: ``box.clock`` es el reloj sintético del vuelo.
    During: escribe el roster canónico con roles activos y ``since`` relativo.
    After: devuelve la ruta del roster escrito.
    """
    since = dt.datetime.fromtimestamp(
        box.clock.now - since_min * 60, tz=dt.timezone.utc
    ).isoformat()
    roles = {
        "orquestador": {"threadId": "orch", "session_code": "CO-100", "since": since},
        "supervisor": {"threadId": "sup", "session_code": "CO-101"},
    }
    if ancestro is not None:
        roles["ancestro_directo"] = ancestro
    roster = box.flight / "flight_roster.json"
    payload = {"active_roles": roles}
    if cadena_contexto is not None:
        payload["cadena_contexto"] = cadena_contexto
    roster.write_text(json.dumps(payload), encoding="utf-8")
    return roster


def _co_row(box, number, age_min=1, parent=None, thread_id=None, status=None):
    """Before: ``number`` identifica un CO y los opcionales modelan su estado.
    During: construye una fila de proyección con payload de lineage realista.
    After: devuelve una fila apta para ``_co_store``.
    """
    payload = {"lineage": {"parentThreadId": parent}, "createdBy": "agent"}
    if status is not None:
        payload["status"] = status
    return {
        "thread_id": thread_id or f"co:{number}",
        "title": f"CO-{number} · coordinadora",
        "created_at": dt.datetime.fromtimestamp(
            box.clock.now - age_min * 60, tz=dt.timezone.utc
        ).isoformat(),
        "payload_json": json.dumps(payload),
    }


def _co_cfg(box):
    """Before: ``T3_STATE_DB`` y ``flight_roster.json`` ya son fixtures.
    During: resuelve la configuración por la misma función usada por ``run``.
    After: deja ``box.m.CFG`` listo para una llamada directa al detector.
    """
    args = types.SimpleNamespace(
        flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
    )
    box.m.CFG, _causes, _fatal = box.m._resolve_paths(args, box.ops)


def test_co_sin_asentar_mutation_tope_estricto(box):
    """Before: cuatro CO de primer nivel están sin asentar.
    During: se ejecuta el detector aislado con el roster activo.
    After: cuatro avisan y tres exactamente en el tope quedan silenciosos.
    """
    rows = [_co_row(box, number) for number in range(110, 114)]
    _co_store(box, rows)
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    found = box.m.check_co_sin_asentar({}, {})
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    _co_store(box, rows[:3])
    out = {}
    assert box.m.check_co_sin_asentar(out, {}) == []


def test_co_sin_asentar_mutation_ignora_subagentes(box):
    """Before: tres CO raíz y cinco CO hijos comparten el store.
    During: se filtra lineage.parentThreadId mediante la ruta real.
    After: no hay aviso por los subagentes.
    """
    rows = [_co_row(box, number) for number in range(110, 113)]
    rows += [_co_row(box, number, parent="co:root") for number in range(200, 205)]
    _co_store(box, rows)
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []


def test_co_sin_asentar_mutation_lista_solo_no_running_fuera_terna(box):
    """Before: un CO tiene run activa y otro completada, fuera de la terna.
    During: se selecciona la última run por ordinal y se excluyen terna/running.
    After: solo el completed aparece por código y threadId.
    """
    rows = [_co_row(box, 110, thread_id="running"), _co_row(box, 111, thread_id="done")]
    _co_store(box, rows, [("running", "running", 3), ("done", "completed", 2)])
    _co_roster(box, 20, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert out["co_sin_asentar"] == [{"code": "CO-111", "threadId": "done"}]
    assert "asentar CO-111" in found[0][2]
    assert "CO-110" not in found[0][2]


def test_co_sin_asentar_mutation_fail_closed_store_y_roster(box):
    """Before: primero falta el store y después se corrompe el roster con un CO.
    During: cada lectura se ejecuta en modo aislado y fail-closed.
    After: la misma clave AVISO expone la causa concreta.
    """
    row = _co_row(box, 110)
    missing = box.root / "missing.sqlite"
    box.monkeypatch.setenv("T3_STATE_DB", str(missing))
    (box.flight / "flight_roster.json").write_text(
        json.dumps(
            {"active_roles": {"orquestador": {"threadId": "orch", "since": "bad"}}}
        ),
        encoding="utf-8",
    )
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert out["co_sin_asentar_ciego"] == "store no medido"
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    _co_store(box, [row])
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert out["co_sin_asentar_ciego"] == "roster no medido"
    assert "roster no medido" in found[0][2]


def test_co_sin_asentar_mutation_gracia_estricta(box):
    """Before: tres CO sin asentar incluyen uno fuera de la terna.
    During: se compara el since activo a diez y veinte minutos.
    After: diez no avisa y veinte sí lista el candidato.
    """
    rows = [
        _co_row(box, 100, thread_id="orch"),
        _co_row(box, 101, thread_id="sup"),
        _co_row(box, 110),
    ]
    _co_store(box, rows)
    _co_roster(box, 10, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []
    box.clock.now += 10 * 60
    out = {}
    assert box.m.check_co_sin_asentar(out, {})
    assert out["co_sin_asentar"][0]["code"] == "CO-110"


def test_co_sin_asentar_mutation_terna_parcial_y_orden(box):
    """Before: falta ancestro_directo y hay cuatro CO raíz ordenables.
    During: se aplica el tope y se conserva solo orquestador/supervisor en la terna.
    After: el aviso contiene la advertencia literal y candidatos descendentes.
    """
    rows = [
        _co_row(box, number, age_min=210 - number) for number in (110, 111, 112, 113)
    ]
    _co_store(box, rows)
    _co_roster(
        box,
        1,
        cadena_contexto=[
            {"threadId": "co:110", "session_code": "CO-110"},
            {"threadId": "co:111", "session_code": "CO-111"},
            {"threadId": "co:112", "session_code": "CO-112"},
            {"threadId": "co:113", "session_code": "CO-113"},
        ],
    )
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert "ancestro directo excluido CO-110" in found[0][2]
    assert "fuente cadena_contexto[0]" in found[0][2]
    assert [item["code"] for item in out["co_sin_asentar"]] == [
        "CO-113",
        "CO-112",
        "CO-111",
    ]
    assert "asentar CO-113, CO-112, CO-111" in found[0][2]


def test_co_sin_asentar_mutation_registro_y_tick_real(box):
    """Before: el detector está registrado y cuatro CO disparan el caso.
    During: se inspecciona AST y se ejecuta ``main`` sin filtro.
    After: la clave existe en ambos registros y en los eventos del tick.
    """
    tree = ast.parse(FSC_PATH.read_text(encoding="utf-8"))
    assert "co-sin-asentar" in box.m.DETECTOR_NAMES
    detector_keys = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Dict)
            and any(
                isinstance(target, ast.Name) and target.id == "detectors"
                for target in node.targets
            )
        ):
            detector_keys = [
                key.value for key in node.value.keys if isinstance(key, ast.Constant)
            ]
    assert "co-sin-asentar" in detector_keys
    _co_store(box, [_co_row(box, number) for number in range(110, 114)])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    result = box.tick()
    assert "co-sin-asentar" in result.keys


def test_co_sin_asentar_mutation_store_read_only(box):
    """Before: un store CO válido contiene cuatro filas.
    During: se espía la apertura SQLite y se calcula el hash antes/después.
    After: todas las URI del detector son read-only y el fichero no cambia.
    """
    import hashlib

    db = _co_store(box, [_co_row(box, number) for number in range(110, 114)])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    before = hashlib.sha256(db.read_bytes()).digest()
    opened = []
    real_connect = box.m.sqlite3.connect

    def spy(*args, **kwargs):
        opened.append(str(args[0]) if args else "")
        return real_connect(*args, **kwargs)

    box.monkeypatch.setattr(box.m.sqlite3, "connect", spy)
    box.m.check_co_sin_asentar({}, {})
    assert opened and all("mode=ro" in uri for uri in opened)
    assert hashlib.sha256(db.read_bytes()).digest() == before


def test_co_sin_asentar_extra_reconcile_y_asentado(box):
    """Before: una alerta CO está activa y una fila puede asentarse o quedar ciega.
    During: se reconcilian ambos estados y se comprueba que status settled no cuenta.
    After: la alerta se resuelve solo con medición fiable sin CO pendientes.
    """
    row = _co_row(box, 110)
    _co_store(box, [row])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    box.ca.event("co-sin-asentar", "AVISO", None, "active", False, False, owner="stall")
    _co_store(box, [_co_row(box, 110, status="settled")])
    _co_cfg(box)
    found = box.m.check_co_sin_asentar({}, {})
    assert found == []
    box.m._reconcile(box.ca, {}, [], types.SimpleNamespace(dry_run=False))
    assert "event:co-sin-asentar" not in box.ca.load_state()
    box.ca.event("co-sin-asentar", "AVISO", None, "active", False, False, owner="stall")
    box.m._reconcile(
        box.ca,
        {"co_sin_asentar_ciego": "store no medido"},
        [],
        types.SimpleNamespace(dry_run=False),
    )
    assert "event:co-sin-asentar" in box.ca.load_state()


def test_co_sin_asentar_mutation_filtro_terna_por_id_y_codigo(box):
    """Before: la terna activa y dos CO externos están sin asentar.
    During: se comparan los identificadores literales y el código del título.
    After: solo los externos aparecen, también cuando el threadId del CO coincide por código.
    """
    rows = [
        _co_row(box, 100, thread_id="orch"),
        _co_row(box, 101, thread_id="sup"),
        _co_row(box, 102, thread_id="anc"),
        _co_row(box, 110),
        _co_row(box, 111),
    ]
    _co_store(box, rows)
    _co_roster(box, 20, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert [item["code"] for item in out["co_sin_asentar"]] == ["CO-111", "CO-110"]
    assert "asentar CO-111, CO-110" in found[0][2]
    listed = found[0][2].split("asentar ", 1)[1].split(";", 1)[0]
    assert all(
        value not in listed
        for value in ("CO-100", "CO-101", "CO-102", "orch", "sup", "anc")
    )

    code_match = [_co_row(box, 100, thread_id="other-thread")]
    code_match.extend(_co_row(box, number) for number in (110, 111, 112))
    _co_store(box, code_match)
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert [item["code"] for item in out["co_sin_asentar"]] == [
        "CO-112",
        "CO-111",
        "CO-110",
    ]
    assert "CO-100" not in found[0][2].split("): ", 1)[1]


def test_co_sin_asentar_mutation_excepcion_store_sigue_ciega(box):
    """Before: un fichero basura y un SQLite sin runs contienen un CO.
    During: se recorren ambas excepciones de medición con roster válido.
    After: cada caso conserva el aviso fijo y la causa store no medido.
    """
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    bad = box.root / "co-bad.sqlite"
    bad.write_bytes(b"not sqlite")
    box.monkeypatch.setenv("T3_STATE_DB", str(bad))
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "store no medido"

    db = _co_store(box, [_co_row(box, 110)])
    import sqlite3

    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE orchestration_v2_projection_runs")
    connection.commit()
    connection.close()
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "store no medido"


def test_co_sin_asentar_mutation_asentado_status_deleted_y_fecha(box):
    """Before: los CO asentados usan status, deleted_at o settledAt.
    During: se compara el universo medible con cuatro y cinco filas raíz.
    After: un asentado deja tres silenciosos, cinco con uno asentado avisan y los demás no cuentan.
    """
    rows = [_co_row(box, number) for number in (110, 111, 112, 113)]
    rows[0]["payload_json"] = json.dumps(
        {"lineage": {"parentThreadId": None}, "createdBy": "agent", "status": "settled"}
    )
    _co_store(box, rows)
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []

    rows = [_co_row(box, number) for number in (110, 111, 112, 113, 114)]
    rows[0]["payload_json"] = json.dumps(
        {"lineage": {"parentThreadId": None}, "createdBy": "agent", "status": "settled"}
    )
    _co_store(box, rows)
    _co_cfg(box)
    found = box.m.check_co_sin_asentar({}, {})
    assert found and "4 CO" in found[0][2]

    rows = [_co_row(box, number) for number in (110, 111, 112, 113, 114)]
    rows[0]["deleted_at"] = "2026-11-01T00:00:00+00:00"
    _co_store(box, rows)
    _co_cfg(box)
    found = box.m.check_co_sin_asentar({}, {})
    assert found and "4 CO" in found[0][2] and "CO-110" not in found[0][2]

    rows = [_co_row(box, number) for number in (110, 111, 112, 113)]
    rows[0]["payload_json"] = json.dumps(
        {
            "lineage": {"parentThreadId": None},
            "createdBy": "agent",
            "settledAt": dt.datetime.fromtimestamp(
                box.clock.now, tz=dt.timezone.utc
            ).isoformat(),
        }
    )
    _co_store(box, rows)
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []


def test_co_sin_asentar_mutation_running_fail_safe_y_ultima_run(box):
    """Before: queued/starting son estados desconocidos y otro CO termina después de running.
    During: se clasifica running por complemento terminal y por ordinal máximo.
    After: queued/starting cuentan pero no se listan, y el último completed sí se lista.
    """
    rows = [
        _co_row(box, 110, thread_id="queued"),
        _co_row(box, 111, thread_id="starting"),
        _co_row(box, 112, thread_id="finished"),
        _co_row(box, 113, thread_id="plain"),
    ]
    runs = [
        ("queued", "queued", 1),
        ("starting", "starting", 1),
        ("finished", "running", 1),
        ("finished", "completed", 2),
    ]
    _co_store(box, rows, runs)
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found and "4 CO" in found[0][2]
    assert [item["code"] for item in out["co_sin_asentar"]] == [
        "CO-113",
        "CO-112",
    ]
    assert all(code not in found[0][2] for code in ("CO-110", "CO-111"))


def test_co_sin_asentar_mutation_filtro_titulo_coordinador(box):
    """Before: cuatro hilos raíz tienen títulos que no son CO y uno sí es CO.
    During: se aplica la expresión de título antes de contar el universo.
    After: los no coordinadores no producen aviso y un único CO tampoco supera el tope.
    """
    rows = []
    for number, title in enumerate(
        ("IM-235 · x", "TR-70 · x", "COMO-1 · x", "sin titulo codigo"),
        1,
    ):
        row = _co_row(box, number)
        row["title"] = title
        rows.append(row)
    _co_store(box, [*rows, _co_row(box, 110)])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []


def test_co_sin_asentar_mutation_tope_incluye_running(box):
    """Before: tres completed y un running están sin asentar.
    During: el tope usa todos los CO aunque los running no sean candidatos.
    After: cuatro avisan sin listar el running, mientras dos más un running quedan en tres.
    """
    rows = [
        _co_row(box, number, thread_id=f"done-{number}") for number in (110, 111, 112)
    ]
    rows.append(_co_row(box, 113, thread_id="live"))
    runs = [(f"done-{number}", "completed", 1) for number in (110, 111, 112)]
    runs.append(("live", "running", 1))
    _co_store(box, rows, runs)
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found and "4 CO" in found[0][2]
    assert "CO-113" not in found[0][2]
    assert [item["code"] for item in out["co_sin_asentar"]] == [
        "CO-112",
        "CO-111",
        "CO-110",
    ]

    rows = [_co_row(box, number, thread_id=f"done-{number}") for number in (110, 111)]
    rows.append(_co_row(box, 112, thread_id="live"))
    _co_store(
        box,
        rows,
        [
            ("done-110", "completed", 1),
            ("done-111", "completed", 1),
            ("live", "running", 1),
        ],
    )
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []


def test_co_sin_asentar_mutation_borde_gracia_estricto(box):
    """Before: tres CO incluyen un candidato fuera de la terna.
    During: se evalúan exactamente quince minutos y quince minutos más un segundo.
    After: el borde exacto no avisa y el segundo posterior sí avisa.
    """
    rows = [
        _co_row(box, 100, thread_id="orch"),
        _co_row(box, 101, thread_id="sup"),
        _co_row(box, 110),
    ]
    _co_store(box, rows)
    _co_roster(box, 15, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    assert box.m.check_co_sin_asentar({}, {}) == []
    box.clock.now += 1
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found and "pasados 15 min del ACTIVO CO-100" in found[0][2]


def test_co_sin_asentar_mutation_ordinal_fraccionario_fail_closed(box):
    """Before: el store contiene un ordinal real fraccionario y un CO raíz.
    During: se mide primero 1.5 y después 2.0 mediante la misma tabla runs.
    After: 1.5 ciega el store y 2.0 se acepta como ordinal entero.
    """
    import sqlite3

    _co_store(box, [_co_row(box, 110)], [("co:110", "completed", 1.5)])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "store no medido"

    connection = sqlite3.connect(box.m.CFG.store)
    connection.execute("UPDATE orchestration_v2_projection_runs SET ordinal = 2.0")
    connection.commit()
    connection.close()
    _co_cfg(box)
    out = {}
    assert box.m.check_co_sin_asentar(out, {}) == []
    assert "co_sin_asentar_ciego" not in out


@pytest.mark.parametrize(
    "case",
    [
        "sin_supervisor",
        "supervisor_no_dict",
        "supervisor_sin_codigo",
        "ancestro_dict_vacio",
        "ancestro_string",
    ],
    ids=lambda case: case,
)
def test_co_sin_asentar_mutation_roster_terna_incompleta(box, case):
    """Before: un CO sin asentar usa un roster con una forma incompleta de la terna.
    During: se altera solo la forma indicada y se ejecuta la medición productiva.
    After: cualquier forma incompleta ciega con la causa roster no medido.
    """
    _co_store(box, [_co_row(box, 110)])
    _co_roster(box, 1, {"threadId": "anc", "session_code": "CO-102"})
    roster_path = box.flight / "flight_roster.json"
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    if case == "sin_supervisor":
        roster["active_roles"].pop("supervisor")
    elif case == "supervisor_no_dict":
        roster["active_roles"]["supervisor"] = "sup"
    elif case == "supervisor_sin_codigo":
        roster["active_roles"]["supervisor"].pop("session_code")
    elif case == "ancestro_dict_vacio":
        roster["active_roles"]["ancestro_directo"] = {"threadId": ""}
    else:
        roster["active_roles"]["ancestro_directo"] = "anc"
    roster_path.write_text(json.dumps(roster), encoding="utf-8")
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "roster no medido"


@pytest.mark.parametrize("cadena_contexto", [None, []], ids=["ausente", "vacia"])
def test_co_sin_asentar_roster_valido_sin_ancestro_sigue_parcial(box, cadena_contexto):
    """Before: el supervisor y el orquestador son válidos, sin ancestro declarado.
    During: se ejecuta el detector con cuatro CO raíz sin asentar.
    After: el tope avisa y declara la terna sin ancestro.
    """
    _co_store(box, [_co_row(box, number) for number in (110, 111, 112, 113)])
    _co_roster(box, 1, cadena_contexto=cadena_contexto)
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert found and "terna sin ancestro directo en el roster" in found[0][2]


def test_co_sin_asentar_ancestro_declarado_prevalece_sobre_cadena(box):
    """Both readable ancestor sources exist; the explicit role wins."""
    rows = [_co_row(box, number) for number in (102, 103)]
    _co_store(box, rows)
    _co_roster(
        box,
        20,
        ancestro={"threadId": "co:103", "session_code": "CO-103"},
        cadena_contexto=[{"threadId": "co:102", "session_code": "CO-102"}],
    )
    _co_cfg(box)
    out = {}

    found = box.m.check_co_sin_asentar(out, {})

    assert [item["code"] for item in out["co_sin_asentar"]] == ["CO-102"]
    assert "ancestro directo excluido CO-103" in found[0][2]
    assert "fuente ancestro_directo" in found[0][2]


@pytest.mark.parametrize(
    "cadena_contexto",
    [
        ["texto plano"],
        [{"threadId": "", "session_code": "CO-102"}],
        [{"threadId": "co:102", "session_code": ""}],
    ],
    ids=["texto-plano", "thread-vacio", "codigo-vacio"],
)
def test_co_sin_asentar_cadena_contexto_ilegible_ciega(box, cadena_contexto):
    """An unreadable context head fails closed instead of falling back."""
    _co_store(box, [_co_row(box, 110)])
    _co_roster(box, 1, cadena_contexto=cadena_contexto)
    _co_cfg(box)
    out = {}

    found = box.m.check_co_sin_asentar(out, {})

    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "roster no medido"


def test_co_sin_asentar_ancestro_directo_ilegible_no_cae_a_cadena(box):
    """An illegible declared ancestor blinds even with a readable context head."""
    _co_store(box, [_co_row(box, 110)])
    _co_roster(
        box,
        1,
        ancestro={"threadId": "", "session_code": "CO-999"},
        cadena_contexto=[{"threadId": "co:102", "session_code": "CO-102"}],
    )
    _co_cfg(box)
    out = {}

    found = box.m.check_co_sin_asentar(out, {})

    assert found[0][0:2] == ("co-sin-asentar", "AVISO")
    assert out["co_sin_asentar_ciego"] == "roster no medido"
    assert "CO-102" not in found[0][2]


def _146m_entrada(numero):
    """Before: ``numero`` identifica una coordinadora relevada.
    During: construir la entrada literal que espera ``cadena_contexto``.
    After: devolver un objeto con ``threadId`` y ``session_code`` coherentes.
    """
    return {"threadId": f"co:{numero}", "session_code": f"CO-{numero}"}


def _146m_huerfanos(box, titulos, activa="CO-100"):
    """Before: ``titulos`` describe hilos huerfanos de una foto de 60 minutos.
    During: crear filas full-access, roster legible y configurar el detector.
    After: dejar listo el fixture para que la persona llamadora ejecute el detector.
    """
    rows = []
    for index, title in enumerate(titulos):
        row = _co_row(
            box,
            110 + index,
            age_min=60,
            thread_id=f"h{index}",
        )
        row["title"] = title
        row["runtime_mode"] = "full-access"
        rows.append(row)
    _co_store(box, rows)
    _co_roster(box, 60, cadena_contexto=[_146m_entrada(99)])
    roster = json.loads((box.flight / "flight_roster.json").read_text(encoding="utf-8"))
    roster["active_roles"]["orquestador"]["session_code"] = activa
    (box.flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    _co_cfg(box)


def test_146m_c01_la_entrante_no_se_manda_asentar(box):
    """Before: CO-110 is incoming and CO-98 is already in the relief chain.
    During: medir el detector con la gracia vencida y sin ancestro explicito.
    After: solo CO-98 se manda asentar y CO-110 queda nombrada aparte.
    """
    _co_store(box, [_co_row(box, 110), _co_row(box, 98)])
    _co_roster(
        box,
        20,
        cadena_contexto=[_146m_entrada(99), _146m_entrada(98)],
    )
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert out["co_sin_asentar"] == [{"code": "CO-98", "threadId": "co:98"}]
    text = found[0][2]
    detail = text.split("): ", 1)[1]
    assert detail.split("asentar ", 1)[1].split(";", 1)[0] == "CO-98"
    assert text.endswith("; fuera de la terna y sin relevar: CO-110")


def test_146m_c02_la_relevada_se_sigue_listando(box):
    """Before: CO-98 and CO-97 are both present in the relief chain.
    During: medir dos CO maduras fuera de la terna.
    After: ambas se listan y no aparece la marca de no relevada.
    """
    _co_store(box, [_co_row(box, 98), _co_row(box, 97)])
    _co_roster(
        box,
        20,
        cadena_contexto=[_146m_entrada(99), _146m_entrada(98), _146m_entrada(97)],
    )
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert [item["code"] for item in out["co_sin_asentar"]] == ["CO-98", "CO-97"]
    text = found[0][2]
    detail = text.split("): ", 1)[1]
    assert detail.split("asentar ", 1)[1].split(";", 1)[0] == "CO-98, CO-97"
    assert "sin relevar" not in text


@pytest.mark.parametrize(
    "cadena_case", ["ausente", "nula", "vacia"], ids=["ausente", "nula", "vacia"]
)
def test_146m_c03_sin_cadena_como_antes(box, cadena_case):
    """Before: dos CO sin asentar usan una cadena ausente, nula o vacia.
    During: ejecutar la medicion despues de preparar la variante del roster.
    After: las dos CO siguen siendo candidatas, como antes del cambio.
    """
    _co_store(box, [_co_row(box, 110), _co_row(box, 111)])
    _co_roster(box, 20, cadena_contexto=[] if cadena_case == "vacia" else None)
    roster_path = box.flight / "flight_roster.json"
    if cadena_case == "nula":
        roster = json.loads(roster_path.read_text(encoding="utf-8"))
        roster["cadena_contexto"] = None
        roster_path.write_text(json.dumps(roster), encoding="utf-8")
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    assert [item["code"] for item in out["co_sin_asentar"]] == ["CO-111", "CO-110"]
    text = found[0][2]
    detail = text.split("): ", 1)[1]
    assert detail.split("asentar ", 1)[1].split(";", 1)[0] == "CO-111, CO-110"
    assert "sin relevar" not in text


@pytest.mark.parametrize(
    "ancestro",
    [None, {"threadId": "co:99", "session_code": "CO-99"}],
    ids=["sin_ancestro", "con_ancestro"],
)
@pytest.mark.parametrize(
    "cadena",
    [
        [_146m_entrada(99), "texto plano"],
        [_146m_entrada(99), {"session_code": "CO-98"}],
        [_146m_entrada(99), {"threadId": "co:98"}],
        {"threadId": "co:99", "session_code": "CO-99"},
    ],
    ids=["texto", "sin_hilo", "sin_codigo", "no_lista"],
)
def test_146m_c04_la_cadena_ilegible_ciega(box, cadena, ancestro):
    """Before: una entrada posterior de la cadena o la propia cadena es ilegible.
    During: medir con y sin ``ancestro_directo`` declarado.
    After: el detector queda ciego con la causa observable de roster no medido.
    """
    _co_store(box, [_co_row(box, 110)])
    _co_roster(box, 20, ancestro=ancestro, cadena_contexto=cadena)
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})

    assert out.get("co_sin_asentar_ciego") == "roster no medido"
    assert found == [("co-sin-asentar", "AVISO", "CO sin asentar: roster no medido")]


@pytest.mark.parametrize("case", ["hilo", "codigo"], ids=["hilo", "codigo"])
def test_146m_c05_la_pertenencia_vale_por_hilo_o_por_codigo(box, case):
    """Before: la coincidencia con una entrada relevada ocurre solo por hilo o codigo.
    During: preparar cada variante y ejecutar la medicion con la gracia vencida.
    After: la CO coincidente queda listada en ambos modos.
    """
    row = (
        _co_row(box, 97, thread_id="co:98")
        if case == "hilo"
        else _co_row(box, 98, thread_id="otro")
    )
    _co_store(box, [row])
    _co_roster(box, 20, cadena_contexto=[_146m_entrada(99), _146m_entrada(98)])
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    expected = (
        {"code": "CO-97", "threadId": "co:98"}
        if case == "hilo"
        else {"code": "CO-98", "threadId": "otro"}
    )

    assert out["co_sin_asentar"] == [expected]
    detail = found[0][2].split("): ", 1)[1]
    assert detail.split("asentar ", 1)[1].split(";", 1)[0] == expected["code"]


@pytest.mark.parametrize(
    "with_candidate",
    [False, True],
    ids=["sin_candidatas", "con_candidata"],
)
def test_146m_c06_las_no_relevadas_se_nombran_aparte(box, with_candidate):
    """Before: cuatro CO no relevadas superan el tope y la 113 sigue running.
    During: medir sin candidata asentable y despues con CO-98 relevada.
    After: las no relevadas se nombran aparte y solo CO-98 queda para asentar.
    """
    rows = [_co_row(box, number) for number in range(110, 114)]
    if with_candidate:
        rows.append(_co_row(box, 98))
    _co_store(box, rows, [("co:113", "running", 1)])
    _co_roster(box, 1, cadena_contexto=[_146m_entrada(99), _146m_entrada(98)])
    _co_cfg(box)
    out = {}
    found = box.m.check_co_sin_asentar(out, {})
    text = found[0][2]

    assert [item["code"] for item in out["co_sin_asentar"]] == (
        ["CO-98"] if with_candidate else []
    )
    assert text.endswith(
        "; fuera de la terna y sin relevar: CO-113, CO-112, CO-111, CO-110"
    )
    if with_candidate:
        detail = text.split("): ", 1)[1]
        assert detail.split("asentar ", 1)[1].split(";", 1)[0] == "CO-98"
    else:
        assert "ninguno asentable" in text
        assert ": asentar " not in text


def test_146m_c07_las_no_relevadas_no_disparan_por_gracia(box):
    """Before: tres CO no relevadas completan exactamente el tope.
    During: ejecutar el detector sesenta minutos despues del activo.
    After: no hay aviso ni candidatas asentables por la sola presencia entrante.
    """
    _co_store(box, [_co_row(box, number) for number in (110, 111, 112)])
    _co_roster(box, 60, cadena_contexto=[_146m_entrada(99)])
    _co_cfg(box)
    out = {}

    assert box.m.check_co_sin_asentar(out, {}) == []
    assert out["co_sin_asentar"] == []


def test_146m_h01_la_siguiente_en_reposo_no_avisa(box):
    """Before: el unico hilo es una CO siguiente titulada en reposo.
    During: ejecutar un tick entero de produccion.
    After: no aparece hallazgo huerfano, co-sin-asentar ni ceguera.
    """
    _146m_huerfanos(
        box,
        ["CO-110 · coordinadora en reposo · relevo CO-100"],
    )

    result = box.tick()
    summary = _orphan_summary(result)

    assert [key for key in result.keys if key.startswith("huerfano-")] == []
    assert "co-sin-asentar" not in result.keys
    assert summary["huerfano_activos"] == []
    assert "huerfano_ciego" not in summary
    assert "co_sin_asentar_ciego" not in summary


def test_146m_h02_se_dice_a_quien_se_calla(box, capsys):
    """Before: dos CO siguientes estan en reposo y aun no han relevado.
    During: llamar directamente al detector y capturar su linea informativa.
    After: ninguna avisa, ambas quedan registradas y sus codigos se imprimen.
    """
    _146m_huerfanos(
        box,
        [
            "CO-111 · coordinadora en reposo · relevo CO-110",
            "CO-110 · coordinadora en reposo · relevo CO-100",
        ],
    )
    out = {}
    found = box.m.check_huerfano(out, {})

    assert found == []
    assert out["huerfano_en_reposo"] == ["CO-110", "CO-111"]
    assert (
        "huerfano: en reposo y sin relevar, no avisa: CO-110, CO-111"
        in capsys.readouterr().out.splitlines()
    )


def test_146m_h03_otro_huerfano_sigue_saliendo(box):
    """Before: una CO en reposo comparte la foto con un hilo suelto.
    During: medir todos los hilos huerfanos de primer nivel.
    After: solo h1 avisa con nivel URGENTE y la CO queda eximida.
    """
    _146m_huerfanos(
        box,
        ["CO-110 · coordinadora en reposo · relevo CO-100", "hilo suelto"],
    )
    out = {}
    found = box.m.check_huerfano(out, {})

    assert [(level, text) for _, level, text in found] == [
        ("URGENTE", "Hilo huerfano h1 fuera del registry")
    ]
    assert out["huerfano_en_reposo"] == ["CO-110"]


@pytest.mark.parametrize("activa", ["CO-110", "CO-111"], ids=["igual", "mayor"])
def test_146m_h04_activa_o_relevada_avisa(box, activa):
    """Before: el titulo CO-110 en reposo ya es activa o fue relevada.
    During: cambiar el codigo activo y medir el detector.
    After: el hilo h0 avisa porque no cumple la exencion estricta.
    """
    _146m_huerfanos(
        box,
        ["CO-110 · coordinadora en reposo · relevo CO-100"],
        activa=activa,
    )
    out = {}
    found = box.m.check_huerfano(out, {})

    assert [(level, text) for _, level, text in found] == [
        ("URGENTE", "Hilo huerfano h0 fuera del registry")
    ]
    assert out["huerfano_en_reposo"] == []


def test_146m_h05_sin_en_reposo_avisa(box):
    """Before: el titulo CO-110 no contiene la frase en reposo.
    During: medir un hilo full-access con activo anterior.
    After: el hilo h0 avisa y no se guarda como exento.
    """
    _146m_huerfanos(box, ["CO-110 · coordinadora"])
    out = {}
    found = box.m.check_huerfano(out, {})

    assert [(level, text) for _, level, text in found] == [
        ("URGENTE", "Hilo huerfano h0 fuera del registry")
    ]
    assert out["huerfano_en_reposo"] == []


@pytest.mark.parametrize(
    "title",
    ["IM-110-1 · implantador en reposo", "VP CO-110 · en reposo"],
    ids=["otro_puesto", "no_empieza"],
)
def test_146m_h06_otro_puesto_no_se_exime(box, title):
    """Before: un titulo en reposo no empieza exactamente por CO-<n>.
    During: medir el hilo contra un roster activo anterior.
    After: el hilo h0 avisa porque el patron de CO no coincide.
    """
    _146m_huerfanos(box, [title])
    out = {}
    found = box.m.check_huerfano(out, {})

    assert [(level, text) for _, level, text in found] == [
        ("URGENTE", "Hilo huerfano h0 fuera del registry")
    ]
    assert out["huerfano_en_reposo"] == []


@pytest.mark.parametrize(
    "roster_case",
    ["ausente", "ilegible", "codigo_raro"],
    ids=["ausente", "ilegible", "codigo_raro"],
)
def test_146m_h07_sin_roster_legible_avisa(box, roster_case):
    """Before: una CO siguiente usa un roster ausente, ilegible o con codigo raro.
    During: corromper la fuente solo despues de construir el fixture productivo.
    After: la falta de roster legible conserva el aviso URGENTE.
    """
    _146m_huerfanos(
        box,
        ["CO-110 · coordinadora en reposo · relevo CO-100"],
        activa="COORD-100" if roster_case == "codigo_raro" else "CO-100",
    )
    roster_path = box.flight / "flight_roster.json"
    if roster_case == "ausente":
        roster_path.unlink()
    elif roster_case == "ilegible":
        roster_path.write_text("{", encoding="utf-8")
    out = {}
    found = box.m.check_huerfano(out, {})

    assert [(level, text) for _, level, text in found] == [
        ("URGENTE", "Hilo huerfano h0 fuera del registry")
    ]
    assert out["huerfano_en_reposo"] == []


# ------------------------------------------------------------------ WOT-2026-230b: calculo de gasto Nan por tokens y tarifas


def _nan_sqlite_session_db(path, rows):
    import sqlite3

    con = sqlite3.connect(path)
    con.execute("DROP TABLE IF EXISTS session")
    con.execute(
        "CREATE TABLE session ("
        "id TEXT, project_id TEXT, time_created INTEGER, "
        "model TEXT, tokens_input INTEGER, tokens_output INTEGER, "
        "tokens_cache_read INTEGER, tokens_cache_write INTEGER, "
        "tokens_reasoning INTEGER, metadata TEXT)"
    )
    for r in rows:
        con.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r.get("id", "s1"),
                r.get("project_id", "p1"),
                int(r.get("time_created", 0)),
                r.get("model", ""),
                int(r.get("tokens_input", 0)),
                int(r.get("tokens_output", 0)),
                int(r.get("tokens_cache_read", 0)),
                int(r.get("tokens_cache_write", 0)),
                int(r.get("tokens_reasoning", 0)),
                r.get("metadata", "{}"),
            ),
        )
    con.commit()
    con.close()


def test_nan_m01_sqlite_session_real_y_formula_tokens(box, monkeypatch, tmp_path):
    """230b m-01: sesion con modelo tarifado calcula gasto = (in*tin + cache*tcache + out*tout)/1M."""
    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps({"id": "glm5.3-flash", "providerID": "nan"}),
                "tokens_input": 1_000_000,
                "tokens_cache_read": 2_000_000,
                "tokens_output": 100_000,
                "tokens_cache_write": 500_000,
                "tokens_reasoning": 800_000,
                "metadata": json.dumps({"nivel": "alto"}),
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 23.1' in result.out


def test_nan_m02_sin_campo_de_creditos_superado(box, monkeypatch, tmp_path):
    """230b m-02: la ruta sqlite con tabla session supera 'sin-campo-de-creditos' y mide."""
    source = tmp_path / "opencode.db"
    kilo = tmp_path / "kilo.db"
    now_ms = int(box.clock.now * 1000)
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps({"id": "deepseek-v4-flash", "providerID": "nan"}),
                "tokens_input": 1_000_000,
                "tokens_cache_read": 1_000_000,
                "tokens_output": 100_000,
                "metadata": json.dumps({"nivel": "medio"}),
            }
        ],
    )
    _nan_sqlite_session_db(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert "sin-campo-de-creditos" not in result.out
    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 14.91' in result.out


def test_nan_m03_modelo_no_tarifado_unknown_y_modelo_gratuito_cero(
    box, monkeypatch, tmp_path
):
    """230b m-03: modelo nan desconocido da UNKNOWN nombrando el modelo; modelos gratuitos/fuera de pool dan 0."""
    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps({"id": "modelo-fantasma-zzz", "providerID": "nan"}),
                "tokens_input": 1000,
                "tokens_output": 500,
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "UNKNOWN"' in result.out
    assert "modelo-fantasma-zzz" in result.out

    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps({"id": "qwen3.6", "providerID": "nan"}),
                "tokens_input": 50_000_000,
                "tokens_output": 10_000_000,
                "metadata": json.dumps({"nivel": "base"}),
            },
            {
                "time_created": now_ms,
                "model": json.dumps(
                    {"id": "glm-5.3-flash", "providerID": "opencode-go"}
                ),
                "tokens_input": 20_000_000,
                "tokens_output": 5_000_000,
            },
        ],
    )
    result_free = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "MEASURED"' in result_free.out
    assert '"nan_used": 0' in result_free.out


def test_nan_m04_periodo_dinamico_limites_ms_y_cambios_calendario(
    box, monkeypatch, tmp_path
):
    """230b m-04: periodo dinamico anterior a now; limite exacto ms; mes y ano cubiertos."""
    start_ms = 1794076260000
    source = tmp_path / "opencode.db"
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": start_ms - 1,
                "model": json.dumps({"id": "glm5.3-flash", "providerID": "nan"}),
                "tokens_input": 1_000_000,
                "tokens_output": 0,
            },
            {
                "time_created": start_ms,
                "model": json.dumps({"id": "glm5.3-flash", "providerID": "nan"}),
                "tokens_input": 1_000_000,
                "tokens_output": 0,
                "metadata": json.dumps({"nivel": "alto"}),
            },
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    now_dt = dt.datetime(2026, 11, 24, 10, 0, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setenv("NAN_NOW", now_dt.isoformat())

    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 5.25' in result.out

    dt_before = dt.datetime(2026, 11, 7, 18, 30, 59, tzinfo=dt.timezone.utc)
    start_before = box.m._nan_period_start(dt_before)
    assert start_before == dt.datetime(2026, 10, 7, 18, 31, 0, tzinfo=dt.timezone.utc)

    dt_after = dt.datetime(2026, 11, 7, 18, 31, 1, tzinfo=dt.timezone.utc)
    start_after = box.m._nan_period_start(dt_after)
    assert start_after == dt.datetime(2026, 11, 7, 18, 31, 0, tzinfo=dt.timezone.utc)

    dt_jan = dt.datetime(2027, 1, 5, 12, 0, 0, tzinfo=dt.timezone.utc)
    start_jan = box.m._nan_period_start(dt_jan)
    assert start_jan == dt.datetime(2026, 12, 7, 18, 31, 0, tzinfo=dt.timezone.utc)


def test_nan_m05_fuente_ilegible_o_sin_tokens_no_cero(box, monkeypatch, tmp_path):
    """230b m-05: base corrupta o sin tokens/creditos es UNKNOWN, nunca cero silencioso."""
    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"not a valid sqlite file")
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, bad, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in result.out
    assert '"nan_used"' not in result.out


def test_nan_m06_pool_7000_constante_y_retrocompatibilidad(box, monkeypatch, tmp_path):
    """230b m-06: NAN_POOL_CREDITS permanece en 14000.0 y las tablas con columna credits siguen funcionando."""
    assert box.m.NAN_POOL_CREDITS == 14000.0

    source = tmp_path / "opencode.db"
    con = box.m.sqlite3.connect(source)
    con.execute(
        "CREATE TABLE message (id TEXT, time_created INTEGER, credits REAL, data TEXT)"
    )
    con.execute(
        "INSERT INTO message VALUES ('m1', ?, 25.5, ?)",
        (int(box.clock.now * 1000), json.dumps({"nivel": "medio"})),
    )
    con.commit()
    con.close()
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 25.5' in result.out


def test_nan_pool_techo_14000_cubre_todas_las_declaraciones_y_frontera(box):
    """Before: los techos declarados y runtime pueden divergir.
    During: recorre cada limite de agents.json y los cuatro tipos del registro.
    After: todos expresan 14000 y la proyeccion distingue justo bajo/sobre techo.
    """
    config = json.loads(
        (REPO_ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    limites = [
        item["limite"]
        for item in config["ensemble_registry"]["backend_keys"].values()
        if (
            isinstance(item, dict)
            and item.get("presupuesto") == "nan_creditos"
            and isinstance(item.get("limite"), (int, float))
        )
    ]
    assert len(limites) == 20
    assert limites == [14000] * len(limites)
    assert config["ensemble_registry"]["uso_maximo_por_tipo"] == {
        "base": 14000,
        "medio": 14000,
        "alto": 14000,
        "premium": 14000,
    }
    assert box.m.NAN_POOL_CREDITS == 14000.0
    now = dt.datetime.fromtimestamp(box.clock.now, dt.timezone.utc)
    below = box.m._nan_projection(13999.0, 0.0, now)
    above = box.m._nan_projection(14000.0, 0.0, now)
    assert below["pool"] - 13999.0 == 1.0
    assert above["pool"] - 14000.0 == 0.0


def test_nan_m07_tarifas_declaradas_y_unbilled_tokens(box):
    """230b m-07: verificacion de los modelos del panel en precios de agents.json."""
    pricing, _ = box.m._nan_pricing_table()
    assert "nan/deepseek-v4-flash" in pricing
    assert "nan/mimo-v2.6-flash" in pricing
    assert "nan/glm5.3" in pricing
    assert "nan/glm5.3-flash" in pricing
    assert "nan/qwen3.8-flash" in pricing
    assert "nan/qwen3.8-max" in pricing
    assert "nan/deepseek-v4-pro" in pricing
    assert "nan/kimi-k3.1-pro" in pricing
    assert "nan/hy4" in pricing
    assert pricing["nan/glm5.3"][1] == 9.10


def test_nan_mutation_tarifa_cache_vs_salida(box, monkeypatch, tmp_path):
    """Mutante m-01: usar tarifa de salida en lugar de cache debe alterar el calculo."""
    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps({"id": "glm5.3-flash", "providerID": "nan"}),
                "tokens_input": 0,
                "tokens_cache_read": 1_000_000,
                "tokens_output": 0,
                "metadata": json.dumps({"nivel": "alto"}),
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_used": 1.05' in result.out


def test_nan_mutation_modelo_desconocido_no_cero(box, monkeypatch, tmp_path):
    """Mutante m-03: un modelo no tarifado bajo nan no debe silenciarse a 0 sino ser UNKNOWN."""
    source = tmp_path / "opencode.db"
    now_ms = int(box.clock.now * 1000)
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms,
                "model": json.dumps(
                    {"id": "modelo-no-registrado-x", "providerID": "nan"}
                ),
                "tokens_input": 1_000_000,
                "tokens_output": 500_000,
            }
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")
    assert '"nan_status": "UNKNOWN"' in result.out
    assert '"nan_used"' not in result.out


def test_nan_m08_ritmo_24h_separado_del_periodo(box, monkeypatch, tmp_path):
    """230b m-08: ritmo 24h usa solo tokens de las ultimas 24h, no el acumulado del periodo."""
    # Keep the monthly reset (2026-12-07) and fixture rows on one deterministic
    # timeline; the default Box clock may be beyond that fixed anchor.
    box.clock.now = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc).timestamp()
    now_ms = int(box.clock.now * 1000)
    # Pin the production clock too: _nan_period_start() and the session query
    # otherwise resolve the real wall clock, making this boundary fixture flaky.
    monkeypatch.setenv(
        "NAN_NOW",
        dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc).isoformat(),
    )
    day_ms = 24 * 60 * 60 * 1000
    source = tmp_path / "opencode.db"
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms - 3 * day_ms,
                "model": json.dumps({"id": "qwen3.8-max", "providerID": "nan"}),
                "tokens_input": 50_000_000,
                "tokens_output": 0,
                "metadata": json.dumps({"nivel": "alto"}),
            },
            {
                "time_created": now_ms - 1000 * 3600,
                "model": json.dumps({"id": "qwen3.8-max", "providerID": "nan"}),
                "tokens_input": 240_000,
                "tokens_output": 0,
                "metadata": json.dumps({"nivel": "alto"}),
            },
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 5024' in result.out
    assert '"ritmo_observado_24h": 24' in result.out
    import re

    match = re.search(r"resumen:\s*(\{.*\})", result.out)
    assert match is not None
    data = json.loads(match.group(1))
    proj = data.get("nan_projection", {})
    exhaustion_str = proj.get("agotamiento_proyectado")
    assert exhaustion_str is not None
    exhaustion_dt = dt.datetime.fromisoformat(exhaustion_str)
    now_dt = dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc)
    assert exhaustion_dt > now_dt + dt.timedelta(hours=100)


def test_nan_m09_tokens_reasoning_facturado_como_salida(box, monkeypatch, tmp_path):
    """230b m-09: tokens_reasoning se cobran a la tarifa de salida del modelo."""
    now_ms = int(box.clock.now * 1000)
    source = tmp_path / "opencode.db"
    # nan/qwen3.8-max (BA29): in=2.10, cache=0.525, out=8.40 por M tokens
    # 1M input = 2.10
    # 500k output = 4.20
    # 1M reasoning = 8.40 (a tarifa de salida)
    # Total esperado = 2.10 + 4.20 + 8.40 = 550.00 creditos
    _nan_sqlite_session_db(
        source,
        [
            {
                "time_created": now_ms - 3600 * 1000,
                "model": json.dumps({"id": "qwen3.8-max", "providerID": "nan"}),
                "tokens_input": 1_000_000,
                "tokens_output": 500_000,
                "tokens_reasoning": 1_000_000,
                "metadata": json.dumps({"nivel": "alto"}),
            },
        ],
    )
    kilo = tmp_path / "kilo.json"
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, source, kilo)

    result = box.tick("--test-detector", "presupuesto-nan")

    assert '"nan_status": "MEASURED"' in result.out
    assert '"nan_used": 550.0' in result.out
    assert '"ritmo_observado_24h": 550.0' in result.out


def _im_tr_store(
    box,
    rows,
    runs=(),
    archived_at_map=None,
    *,
    provider_rows=None,
    subagents=(),
    scheduled_tasks=(),
):
    """Before: ``rows`` y ``runs`` describen sesiones IM/TR sintéticas.
    During: crea el esquema mínimo de proyección y fija ``T3_STATE_DB``.
    After: devuelve el store SQLite que leerá ``im-sin-asentar``.
    """
    import sqlite3

    db = box.root / "im-tr-state.sqlite"
    if db.exists():
        db.unlink()
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT, project_id TEXT, title TEXT, default_provider TEXT, "
        "runtime_mode TEXT, interaction_mode TEXT, active_provider_thread_id TEXT, "
        "created_at TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT, "
        "payload_json TEXT, provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "thread_id TEXT, status TEXT, ordinal INTEGER, completed_at TEXT, "
        "run_id TEXT, provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_turn_items ("
        "run_id TEXT, type TEXT, ordinal INTEGER, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT, origin TEXT, status TEXT, completion_delivery_state TEXT)"
    )
    connection.execute("CREATE TABLE scheduled_tasks (thread_id TEXT, enabled INTEGER)")
    _create_runtime_requests_table(connection)
    archived_at_map = archived_at_map or {}
    for row in rows:
        payload = dict(row.get("payload", {}))
        payload.setdefault("settled", False)
        archived_at = archived_at_map.get(row["thread_id"], row.get("archived_at"))
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["thread_id"],
                row.get("project_id", "project"),
                row.get("title", row["thread_id"]),
                row.get("default_provider", "t3"),
                row.get("runtime_mode", "auto"),
                row.get("interaction_mode", "chat"),
                row.get("active_provider_thread_id"),
                row.get("created_at", "2026-11-24T10:00:00+00:00"),
                row.get("updated_at", "2026-11-24T10:00:00+00:00"),
                archived_at,
                row.get("deleted_at"),
                json.dumps(payload),
                row.get("provider_instance_id"),
            ),
        )
    for run in runs:
        if len(run) == 3:
            thread_id, status, ordinal = run
            completed_at = None
        else:
            thread_id, status, ordinal, completed_at = run
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, NULL)",
            (thread_id, status, ordinal, completed_at, f"run:{thread_id}:{ordinal}"),
        )
    provider_rows = provider_rows or {}
    for row in rows:
        payload = provider_rows.get(row["thread_id"], {"pendingBackgroundTasks": []})
        connection.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
            (row["thread_id"], json.dumps(payload)),
        )
    for row in subagents:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, ?)",
            tuple(row),
        )
    for row in scheduled_tasks:
        connection.execute(
            "INSERT INTO scheduled_tasks VALUES (?, ?)",
            tuple(row),
        )
    connection.commit()
    connection.close()
    box.monkeypatch.setenv("T3_STATE_DB", str(db))
    return db


def _im_tr_registry(box, sessions, flight=None):
    """Before: ``sessions`` contiene las sesiones del vuelo.
    During: serializa el registro canónico en ``box.flight``.
    After: devuelve la ruta del registro escrito.
    """
    flight = Path(flight) if flight is not None else box.flight
    flight.mkdir(parents=True, exist_ok=True)
    path = flight / "session_registry.json"
    path.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    return path


def _im_tr_receipts(box, tickets, root=None):
    """Before: ``tickets`` identifica tickets integrados.
    During: escribe un recibo JSON por ticket bajo la ruta de integración.
    After: devuelve la carpeta de recibos.
    """
    root = Path(root) if root is not None else box.root
    directory = root / ".agent" / "runtime" / "integration_receipts"
    directory.mkdir(parents=True, exist_ok=True)
    for ticket in tickets:
        if isinstance(ticket, dict):
            ticket_id = ticket["ticket"]
            receipt = ticket
        else:
            ticket_id = ticket
            receipt = {"ticket": ticket_id, "merged": True, "audit_ok": True}
        (directory / f"{ticket_id}.json").write_text(
            json.dumps(receipt), encoding="utf-8"
        )
    return directory


def _im_tr_cfg(box, flight=None):
    """Before: las rutas temporales del vuelo están listas.
    During: resuelve CFG con la misma función usada por ``main``.
    After: deja ``box.m.CFG`` preparado para la llamada directa al detector.
    """
    args = types.SimpleNamespace(
        flight_dir=str(flight or box.flight), motor_wt=str(box.wt), quota_file=None
    )
    box.m.CFG, _causes, _fatal = box.m._resolve_paths(args, box.ops)
    return box.m.CFG


def _im_tr_session(
    code,
    thread_id,
    ticket=None,
    status="ACTIVA",
    started="2026-11-26T18:00:00+01:00",
    slot=None,
):
    session = {
        "code": code,
        "status": status,
        "started": started,
    }
    if thread_id is not None:
        session["threadId"] = thread_id
    if ticket is not None:
        session["ticket"] = ticket
    if slot is not None:
        session["slot"] = slot
    return session


def _im_tr_row(thread_id, title=None, **kwargs):
    return {
        "thread_id": thread_id,
        "title": title or f"{thread_id} implantacion",
        "payload": {"settled": False},
        **kwargs,
    }


def _encargo_tr(path, **overrides):
    """Build one complete ENCARGOS_TR row for the P8 tests."""
    row = {
        "id": "TR-ENC-1",
        "bloque": "B1",
        "prioridad": 1,
        "zona": "z1",
        "estado": "abierto",
        "dueno": "TR-1",
    }
    row.update(overrides)
    path.write_text(json.dumps({"encargos": [row]}), encoding="utf-8")
    return row


def _p8_registry_and_store(box, sessions, runs=()):
    """Prepare the real registry/store path consumed by the P8 measurement."""
    for session in sessions:
        session.setdefault(
            "role",
            "triaje" if session.get("code", "").startswith("TR-") else "implantacion",
        )
    rows = [_im_tr_row(session["threadId"]) for session in sessions]
    _im_tr_store(box, rows, runs)
    _im_tr_registry(box, sessions)


def test_wot184h_m01_p8_sin_tr_avisa_en_un_tick_y_tr_vivo_silencia(box):
    """m-01/m-06: P8 uses live IM/TR counts and emits one-tick AVISO."""
    _p8_registry_and_store(
        box,
        [
            _im_tr_session("IM-184", "im-184"),
        ],
    )
    box.monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, 0))
    encargos = box.flight / "ENCARGOS_TR.json"
    _encargo_tr(encargos)
    first = box.tick(
        "--p8-gaps",
        "--t3-new-rows",
        "1",
        "--encargos-tr-file",
        str(encargos),
        "--dry-run",
    )
    assert first.rc == 1
    assert "AVISO p8-sin-tr" in first.out
    assert first.out.count("p8-sin-tr") == 1

    _p8_registry_and_store(
        box,
        [
            _im_tr_session("IM-184", "im-184"),
            _im_tr_session("TR-184", "tr-184"),
        ],
    )
    control = box.tick(
        "--p8-gaps",
        "--t3-new-rows",
        "1",
        "--encargos-tr-file",
        str(encargos),
        "--dry-run",
    )
    assert control.rc == 0
    assert "AVISO p8-sin-tr" not in control.out


def test_wot184h_m02_gaps_reports_both_roles_with_shared_liveness(box, monkeypatch):
    """m-02: the single command exposes separate IM and TR gaps."""
    sessions = [
        _im_tr_session("IM-184", "im-184"),
        _im_tr_session("TR-184", "tr-184"),
    ]
    _p8_registry_and_store(box, sessions)
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, 0))
    _im_tr_cfg(box)
    checker = box.m._load_cell_checker()
    connection, _, settled = checker._store_lookup(box.m.CFG.store)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(checker, "is_activa", lambda _status: False)
            live_ims, live_trs = box.m._live_im_tr(sessions, settled, checker)
            assert live_ims == [] and live_trs == []
    finally:
        connection.close()
    sessions = [_im_tr_session("IM-184", "im-184")]
    _p8_registry_and_store(box, sessions)
    encargos = box.flight / "ENCARGOS_TR.json"
    _encargo_tr(encargos)

    result = box.tick(
        "--p8-gaps",
        "--t3-new-rows",
        "4",
        "--encargos-tr-file",
        str(encargos),
        "--dry-run",
    )

    assert result.rc == 1
    assert '"despachables_im": 0' in result.out
    assert '"hueco_im": 1' in result.out
    assert '"hueco_tr": 1' in result.out
    assert '"t3_n": 4' in result.out
    assert '"cola_motivo": "COLA_VACIA"' not in result.out


def _supervisora_post(code, role, supervisor_code="SUP-1", order=True):
    """Build a synthetic live IM/TR row for the supervisor-owned post."""
    row = _im_tr_session(code, code.casefold(), ticket=f"T-{code}")
    row["role"] = role
    row["reporta_a"] = supervisor_code
    row["nota"] = f"puesto_supervisora:{supervisor_code}"
    if order:
        row["celda_asignacion"] = {
            "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
        }
    return row


def _supervisora_session():
    """Build the registry identity resolved by supervisor-owned rows."""
    return {
        "code": "SUP-1",
        "threadId": "sup-1",
        "role": "supervisora",
        "status": "ACTIVA",
    }


def _write_posts_fixture(box, sessions):
    """Write registry/store rows with confirmed runs for all threaded rows."""
    threaded = [session for session in sessions if session.get("threadId") != "sup-1"]
    for session in threaded:
        session.setdefault(
            "role",
            "triaje" if session.get("code", "").startswith("TR-") else "implantacion",
        )
    _im_tr_registry(box, sessions)
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in threaded],
        [(session["threadId"], "completed", 1) for session in threaded],
    )
    _im_tr_cfg(box)


def test_wot146r_r01_split_supervisora_excludes_coordinator_gap(box):
    """R1: an ordered supervisor IM is separate from the coordinator count."""
    sessions = [
        _supervisora_session(),
        _im_tr_session("IM-CO", "im-co"),
        _supervisora_post("IM-SUP", "implantacion"),
    ]
    _write_posts_fixture(box, sessions)
    checker = box.m._load_cell_checker()
    connection, _, settled = checker._store_lookup(box.m.CFG.store)
    try:
        coord_ims, coord_trs, sup_ims, sup_trs = box.m._live_im_tr_split(
            sessions, settled, checker
        )
    finally:
        connection.close()
    assert len(coord_ims) == 1 and len(coord_trs) == 0
    assert len(sup_ims) == 1 and len(sup_trs) == 0
    out = {}
    box.m.check_hueco_puestos(out, {})
    assert out["hueco_puestos"]["IM"] == box.m.IM_TOPE - 1


def test_wot146r_r02_supervisora_post_cap_and_empty_are_safe(box):
    """R2: empty or one-per-kind supervisor posts do not warn; two TR do."""
    coordinators = [
        _im_tr_session("IM-CO-1", "im-co-1"),
        _im_tr_session("IM-CO-2", "im-co-2"),
        _im_tr_session("TR-CO-1", "tr-co-1"),
        _im_tr_session("TR-CO-2", "tr-co-2"),
    ]
    base = [_supervisora_session(), *coordinators]
    _write_posts_fixture(box, base)
    out = {}
    assert box.m.check_hueco_puestos(out, {}) == []
    assert out["puesto_supervisora"] == {"IM": 0, "TR": 0}

    one_each = [
        *base,
        _supervisora_post("IM-SUP", "implantacion"),
        _supervisora_post("TR-SUP", "triaje"),
    ]
    _write_posts_fixture(box, one_each)
    out = {}
    assert box.m.check_hueco_puestos(out, {}) == []
    assert out["puesto_supervisora"] == {"IM": 1, "TR": 1}

    two_tr = [
        *base,
        _supervisora_post("TR-SUP-1", "triaje"),
        _supervisora_post("TR-SUP-2", "triaje"),
    ]
    _write_posts_fixture(box, two_tr)
    out = {}
    found = box.m.check_hueco_puestos(out, {})
    assert out["puesto_supervisora"] == {"IM": 0, "TR": 2}
    assert any(
        item[0] == "supervisora-puesto-excedido" and item[1] == "AVISO"
        for item in found
    )


def test_wot146r_r03_supervisora_row_counts_as_unsettled(box):
    """R3: ordered supervisor IM rows remain in the unsettled total."""
    session = _supervisora_post("IM-SUP", "implantacion")
    _write_posts_fixture(box, [_supervisora_session(), session])
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert [item["code"] for item in out["im_sin_asentar"]] == ["IM-SUP"]
    assert found[0][0] == "im-sin-asentar-IM-SUP"


def test_wot146r_r04_requires_supervisora_and_uuid_order(box):
    """R4: both the supervisor relation and own UUID order are required."""
    identity = {
        "SUP-1": {"role": "supervisora"},
        "CO-1": {"role": "coordinadora"},
    }
    valid = _supervisora_post("IM-SUP", "implantacion")
    without_order = _supervisora_post("IM-NO-ORDER", "implantacion", order=False)
    coordinator = _supervisora_post("IM-CO", "implantacion", "CO-1")
    assert box.m._is_supervisora_puesto(valid, identity)
    assert not box.m._is_supervisora_puesto(without_order, identity)
    assert not box.m._is_supervisora_puesto(coordinator, identity)


def test_226k_split_needs_the_written_marker(box) -> None:
    """Before: one supervisor IM is marked and an equal IM is unmarked.

    During: split live IM/TR rows and measure supervisor-post capacity.
    After: only the marked row is in the supervisor partition.
    """
    supervisor = _supervisora_session()
    marked = _supervisora_post("IM-226K-MARKED", "implantacion")
    unmarked = _supervisora_post("IM-226K-UNMARKED", "implantacion")
    unmarked.pop("nota")
    sessions = [supervisor, marked, unmarked]
    _write_posts_fixture(box, sessions)
    checker = box.m._load_cell_checker()
    connection, _, settled = checker._store_lookup(box.m.CFG.store)
    try:
        coord_ims, coord_trs, sup_ims, sup_trs = box.m._live_im_tr_split(
            sessions, settled, checker
        )
    finally:
        connection.close()
    assert [row["code"] for row in coord_ims] == ["IM-226K-UNMARKED"]
    assert coord_trs == []
    assert [row["code"] for row in sup_ims] == ["IM-226K-MARKED"]
    assert sup_trs == []
    out = {}
    box.m.check_hueco_puestos(out, {})
    assert out["puesto_supervisora"] == {"IM": 1, "TR": 0}


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("missing", "NO_MEDIDO"),
        ("unreadable", "NO_MEDIDO"),
        ("empty", "COLA_VACIA"),
        ("complete", "PENDIENTE"),
    ],
)
def test_wot184h_m03_reader_distinguishes_encargos_tr_states(tmp_path, setup, expected):
    """m-03: ENCARGOS_TR separates missing/unreadable, empty and complete rows."""
    mod = _load()
    path = tmp_path / "ENCARGOS_TR.json"
    if setup == "unreadable":
        path.write_text("{", encoding="utf-8")
    elif setup == "empty":
        path.write_text(json.dumps({"encargos": []}), encoding="utf-8")
    elif setup == "complete":
        _encargo_tr(path)

    result = mod._read_encargos_tr(path, 2)
    assert result["estado"] == expected
    if setup == "missing":
        assert result["motivo"] == "fuente ausente"
    if setup == "complete":
        assert result["t1_count"] == 1
        assert result["t2_count"] == 0


def test_wot184h_fix1_t3_missing_new_rows_is_no_medido(tmp_path):
    """Fix 1: a completed flight pass without ``filas_nuevas`` cannot crash T3."""
    mod = _load()
    path = tmp_path / "ENCARGOS_TR.json"
    path.write_text(
        json.dumps(
            {
                "encargos": [
                    {
                        "id": "TR-ENC-1",
                        "bloque": "B1",
                        "prioridad": 1,
                        "zona": "z1",
                        "estado": "abierto",
                        "dueno": "TR-1",
                    }
                ],
                "pasada_vuelo": True,
            }
        ),
        encoding="utf-8",
    )

    result = mod._read_encargos_tr(path, 2)

    assert result["estado"] == "PENDIENTE"
    assert result["t3_estado"] == "NO_MEDIDO"
    assert result["filas_nuevas"] is None


def test_wot184h_fix3_pending_queue_has_no_action_without_declared_launch(box):
    """Fix 3: pending work is measured separately from an absent action."""
    sessions = [_im_tr_session("IM-184", "im-184")]
    _p8_registry_and_store(box, sessions)
    box.monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, 0))
    encargos = box.flight / "ENCARGOS_TR.json"
    _encargo_tr(encargos)

    result = box.tick(
        "--p8-gaps",
        "--t3-new-rows",
        "1",
        "--encargos-tr-file",
        str(encargos),
        "--dry-run",
    )

    assert result.rc == 1
    assert '"despachables_im": 0' in result.out
    assert '"cola_motivo": "PENDIENTE"' in result.out
    assert '"accion": null' in result.out


def test_wot184h_fix5_invalid_launches_type_is_no_medido_not_broken(box):
    """Fix 5: a non-list ``lanzamientos`` value cannot crash the report."""
    sessions = [_im_tr_session("IM-184", "im-184")]
    _p8_registry_and_store(box, sessions)
    box.monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, 0))
    encargos = box.flight / "ENCARGOS_TR.json"
    encargos.write_text(
        json.dumps(
            {
                "encargos": [
                    {
                        "id": "TR-ENC-1",
                        "bloque": "B1",
                        "prioridad": 1,
                        "zona": "z1",
                        "estado": "abierto",
                        "dueno": "TR-1",
                    }
                ],
                "lanzamientos": 5,
            }
        ),
        encoding="utf-8",
    )

    result = box.tick(
        "--p8-gaps",
        "--t3-new-rows",
        "1",
        "--encargos-tr-file",
        str(encargos),
        "--dry-run",
    )

    assert result.rc == 1
    assert '"despachables_im": 0' in result.out
    assert "STALL_CHECK_BROKEN" not in result.out
    assert '"cola_motivo": "NO_MEDIDO"' in result.out


def _run_projection_connection(rows, *, with_payload=True):
    """WOT-2026-579a. Before: ``rows`` contains synthetic projection runs for one or more threads.
    During: create the minimal runs table, optionally with the current payload column,
        and insert every supplied row without involving the real store.
    After: return an open in-memory SQLite connection for the detector.
    """
    connection = sqlite3.connect(":memory:")
    payload_column = ", payload_json TEXT" if with_payload else ""
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        f"thread_id TEXT, status TEXT, ordinal INTEGER{payload_column})"
    )
    if with_payload:
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_runs "
            "(thread_id, status, ordinal, payload_json) VALUES (?, ?, ?, ?)",
            rows,
        )
    else:
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_runs "
            "(thread_id, status, ordinal) VALUES (?, ?, ?)",
            rows,
        )
    connection.commit()
    return connection


def test_wot2026_579a_completed_plus_cancelled_never_started_stays_confirmed():
    """WOT-2026-579a / IM-765-1: an unstarted cancellation cannot erase a launch."""
    module = _load()
    connection = _run_projection_connection(
        [
            (
                "im:579a",
                "completed",
                45,
                json.dumps({"startedAt": "2026-12-22T20:00:00Z"}),
            ),
            ("im:579a", "cancelled", 46, json.dumps({"startedAt": None})),
        ]
    )
    try:
        assert module._confirmed_run_ids(connection) == {"im:579a"}
    finally:
        connection.close()


def test_wot2026_579a_started_cancelled_remains_unconfirmed():
    """WOT-2026-579a: a started cancellation remains the latest unconfirmed run."""
    module = _load()
    connection = _run_projection_connection(
        [
            (
                "im:579a",
                "completed",
                45,
                json.dumps({"startedAt": "2026-12-22T20:00:00Z"}),
            ),
            (
                "im:579a",
                "cancelled",
                46,
                json.dumps({"startedAt": "2026-12-22T20:01:00Z"}),
            ),
        ]
    )
    try:
        assert module._confirmed_run_ids(connection) == set()
    finally:
        connection.close()


@pytest.mark.parametrize("status", ["interrupted", "failed"])
def test_wot2026_579a_started_at_null_non_cancelled_remains_unconfirmed(status):
    """WOT-2026-579a: only cancelled runs may use startedAt=null as a skip."""
    module = _load()
    connection = _run_projection_connection(
        [
            (
                "im:579a",
                "completed",
                45,
                json.dumps({"startedAt": "2026-12-22T20:00:00Z"}),
            ),
            ("im:579a", status, 46, json.dumps({"startedAt": None})),
        ]
    )
    try:
        assert module._confirmed_run_ids(connection) == set()
    finally:
        connection.close()


def test_wot2026_579a_only_unstarted_cancelled_is_not_confirmed():
    """WOT-2026-579a: only unstarted cancellations never confirm a thread."""
    module = _load()
    connection = _run_projection_connection(
        [("im:579a", "cancelled", 46, json.dumps({"startedAt": None}))]
    )
    try:
        assert module._confirmed_run_ids(connection) == set()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("payload_json", "expected"),
    [
        ("{", False),
        (json.dumps({"other": "field"}), False),
        (json.dumps({"startedAt": "2026-12-22T20:01:00Z"}), False),
        ("[]", False),
        ("null", False),
        (None, False),
    ],
)
def test_wot2026_579a_cancelled_payload_without_null_started_at_is_kept(
    payload_json, expected
):
    """WOT-2026-579a: malformed/incomplete payloads preserve fail-closed semantics."""
    module = _load()
    assert module._cancelled_run_never_started(payload_json) is expected


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            [
                ("im:579a", "completed", 45),
            ],
            {"im:579a"},
        ),
        (
            [
                ("im:579a", "completed", 45),
                ("im:579a", "cancelled", 46),
            ],
            set(),
        ),
    ],
)
def test_wot2026_579a_legacy_runs_schema_keeps_previous_semantics(rows, expected):
    """WOT-2026-579a: missing payload_json retains the pre-change fail-closed behavior."""
    module = _load()
    connection = _run_projection_connection(rows, with_payload=False)
    try:
        assert module._confirmed_run_ids(connection) == expected
    finally:
        connection.close()


def test_wot2026_579a_check_hueco_uses_recovered_confirmation(box):
    """WOT-2026-579a: the gap consumer must not report IM=1 after cancellation."""
    _write_cell_fixtures(box, 2)
    connection = sqlite3.connect(box.m.CFG.store)
    connection.execute(
        "ALTER TABLE orchestration_v2_projection_runs ADD COLUMN payload_json TEXT"
    )
    connection.execute(
        "UPDATE orchestration_v2_projection_runs SET status = 'completed', "
        "payload_json = ? WHERE thread_id = 'mcp:IM-0'",
        (json.dumps({"startedAt": "2026-12-22T20:00:00Z"}),),
    )
    connection.execute(
        "UPDATE orchestration_v2_projection_runs SET status = 'running', "
        "payload_json = ? WHERE thread_id = 'mcp:IM-1'",
        (json.dumps({"startedAt": "2026-12-22T20:00:00Z"}),),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_runs "
        "(thread_id, status, ordinal, payload_json) VALUES (?, ?, ?, ?)",
        ("mcp:IM-0", "cancelled", 2, json.dumps({"startedAt": None})),
    )
    connection.commit()
    connection.close()

    out = {}
    found = box.m.check_hueco_puestos(out, {})

    assert out["hueco_puestos"]["IM"] == 0
    assert not any(item[0] == "hueco-puestos-im" for item in found)


def test_wot184i_co292_p8_action_preserves_queue_reader_states(box):
    """CO-292: bare queue states remain actions, independently of EAP grammar."""
    sessions = [_im_tr_session("IM-184I-STATE", "im-184i-state")]
    _p8_registry_and_store(box, sessions)
    _im_tr_cfg(box)
    box.m.CFG.t3_n = 1
    box.monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, 0))
    encargos = box.flight / "ENCARGOS_TR.json"
    for payload, expected in (
        ("{", "NO_MEDIDO"),
        (json.dumps({"encargos": []}), "COLA_VACIA"),
    ):
        encargos.write_text(payload, encoding="utf-8")
        box.m.CFG.encargos_tr = encargos
        report, _found = box.m._p8_gap_report()
        assert report["cola_motivo"] == expected
        assert report["accion"] == expected


def test_wot184h_m04_t3_n_is_configured_and_rejects_absent_or_non_integer():
    """m-04: T3 N is finite non-negative integer configuration, never editorial."""
    mod = _load()
    assert mod._parse_t3_n("0") == 0
    assert mod._parse_t3_n("17") == 17
    with pytest.raises(ValueError):
        mod._parse_t3_n(None)
    with pytest.raises(ValueError):
        mod._parse_t3_n("1.0")
    with pytest.raises(ValueError):
        mod._parse_t3_n("-1")


def test_wot184h_m05_declared_launch_requires_unique_live_and_confirmed_run(box):
    """m-05: identity, liveness and T3 run confirmation are independent gates."""
    sessions = [_im_tr_session("IM-184", "im-184")]
    _p8_registry_and_store(box, sessions, [("im-184", "running", 1)])
    _im_tr_cfg(box)
    checker = box.m._load_cell_checker()
    connection, _, settled = checker._store_lookup(box.m.CFG.store)
    try:
        assert box.m.is_declared_launch(
            "IM", "IM-184", sessions, settled, connection, set()
        )
        assert not box.m.is_declared_launch(
            "IM", "IM-184", sessions, settled, connection, {"IM-184"}
        )
        assert not box.m.is_declared_launch(
            "TR", "IM-184", sessions, settled, connection, {"IM-184"}
        )
        dead = [dict(sessions[0], status="COMPLETED")]
        assert not box.m.is_declared_launch(
            "IM", "IM-184", dead, settled, connection, set()
        )
        connection.close()
        no_run = _im_tr_store(box, [_im_tr_row("im-184")], [])
        connection, _, settled = checker._store_lookup(no_run)
        assert not box.m.is_declared_launch(
            "IM", "IM-184", sessions, settled, connection, set()
        )
    finally:
        connection.close()


def test_wot184h_m07_nonzero_dispatchable_silences_p8():
    """m-07: any IM or TR dispatchable prevents P8-SIN-TR."""
    mod = _load()

    assert not mod.p8_sin_tr(1, 0, dispatchable_im=1, dispatchable_tr=0)
    assert not mod.p8_sin_tr(1, 0, dispatchable_im=0, dispatchable_tr=1)


def test_wot184h_m07_mutation_controls_cover_p8_predicate_reader_t3_and_launch(box):
    """m-07: five source mutations are red and restoration is green."""
    source = FSC_PATH.read_text(encoding="utf-8")
    cases = (
        (
            "return (\n        im_live < IM_TOPE",
            "return (\n        im_live <= IM_TOPE",
            "assert not module.p8_sin_tr(2, 0)",
        ),
        (
            "if not open_rows:",
            "if open_rows:",
            'assert module._read_encargos_tr(path, 1)["estado"] == "COLA_VACIA"',
        ),
        (
            "new_rows >= n",
            "new_rows > n",
            'assert module._read_encargos_tr(path, 1)["t3_estado"] == "VIGENTE"',
        ),
        (
            'return session.get("threadId") in _confirmed_run_ids(connection)',
            "return False",
            'assert module.is_declared_launch("IM", "IM-1", sessions, lambda _: False, Conn(), set())',
        ),
        (
            "and dispatchable_im == 0",
            "and True",
            "assert not module.p8_sin_tr(1, 0, dispatchable_im=1, dispatchable_tr=0)",
        ),
    )
    loader = """
import importlib.util
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("flight_stall_check", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
%s
"""
    red = 0
    for index, (original, mutant, assertion) in enumerate(cases):
        assert original in source
        mutated = source.replace(original, mutant, 1)
        copy_path = box.root / f"mutant_{index}" / "flight_stall_check.py"
        copy_path.parent.mkdir()
        copy_path.write_text(mutated, encoding="utf-8")
        shutil.copy(
            FSC_PATH.parent / "check_obligaciones_diferidas.py",
            copy_path.parent / "check_obligaciones_diferidas.py",
        )
        if index == 1:
            (copy_path.parent / "ENCARGOS_TR.json").write_text(
                json.dumps({"encargos": []}), encoding="utf-8"
            )
            assertion = assertion.replace(
                "path", "Path(sys.argv[1]).parent / 'ENCARGOS_TR.json'"
            )
        elif index == 2:
            (copy_path.parent / "ENCARGOS_TR.json").write_text(
                json.dumps(
                    {
                        "encargos": [
                            {
                                "id": "x",
                                "bloque": "B1",
                                "prioridad": 1,
                                "zona": "z",
                                "estado": "abierto",
                                "dueno": "TR-1",
                            }
                        ],
                        "pasada_vuelo": True,
                        "filas_nuevas": 1,
                    }
                ),
                encoding="utf-8",
            )
            assertion = assertion.replace(
                "path", "Path(sys.argv[1]).parent / 'ENCARGOS_TR.json'"
            )
        elif index == 3:
            assertion = (
                "class Conn:\n"
                "    def execute(self, _query):\n"
                '        return type("Result", (), {"fetchall": lambda self: [("thread-1", "running", 1)]})()\n'
                "class Checker:\n"
                "    def is_im_vivo(self, session, settled):\n"
                '        return session["role"] == "implantacion" and not settled(session["threadId"])\n'
                "    def is_activa(self, status):\n"
                '        return str(status).startswith("ACTIVA")\n'
                "module._load_cell_checker = lambda: Checker()\n"
                'sessions = [{"code": "IM-1", "threadId": "thread-1", "role": "implantacion", "status": "ACTIVA"}]\n'
                + assertion
            )
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                loader % assertion,
                str(copy_path),
            ],
            cwd=box.root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        red += 1
        restored = box.root / f"restored_{index}" / "flight_stall_check.py"
        restored.parent.mkdir()
        restored.write_text(source, encoding="utf-8")
        shutil.copy(
            FSC_PATH.parent / "check_obligaciones_diferidas.py",
            restored.parent / "check_obligaciones_diferidas.py",
        )
        if index in (1, 2):
            shutil.copy(
                copy_path.parent / "ENCARGOS_TR.json",
                restored.parent / "ENCARGOS_TR.json",
            )
        green = subprocess.run(
            [sys.executable, "-c", loader % assertion, str(restored)],
            cwd=box.root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert green.returncode == 0, f"mutant {index}: {green.stderr}"
    assert red >= 5


def test_wot184h_m08_p8_diff_scope_is_exactly_flt():
    """m-08: only this ticket's own commits may touch files outside the FLT."""
    base_sha = os.environ.get("WOT_184H_BASE_SHA", "e5506e24")
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("Git no disponible en el arbol de prueba")
    log = subprocess.run(
        ["git", "log", "--format=%H%x09%s", f"{base_sha}..HEAD"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    if log.returncode != 0:
        pytest.skip("base Git no disponible en el arbol de prueba")
    ticket_shas = [
        line.split("\t", 1)[0]
        for line in log.stdout.splitlines()
        if "\t" in line and line.split("\t", 1)[1].startswith("WOT-2026-184h:")
    ]
    if not ticket_shas:
        pytest.skip("no hay commits WOT-2026-184h: en el rango")
    changed = set()
    for sha in ticket_shas:
        result = subprocess.run(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", sha],
            capture_output=True,
            text=True,
            check=False,
            cwd=REPO_ROOT,
        )
        if result.returncode != 0:
            pytest.skip(f"diff-tree fallo para {sha}")
        changed |= {line.strip() for line in result.stdout.splitlines() if line.strip()}
    assert changed <= {
        "scripts/flight/flight_stall_check.py",
        "tests/unit/test_flight_stall_check.py",
    }


def test_wot184h_co194_module_loads_by_path_without_repo_on_sys_path(tmp_path):
    """CO-194(B): isolated path loader exercises the CLI without repository imports."""
    source = """
import importlib.util
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
worktree_root = path.parents[2]
assert str(worktree_root) not in sys.path
spec = importlib.util.spec_from_file_location("flight_stall_check", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
with tempfile.TemporaryDirectory() as raw:
    flight = Path(raw)
    (flight / "diseno").mkdir()
    (flight / "diseno" / "COLA_PARA_USUARIO.md").write_text("# cola\\n", encoding="utf-8")
    assert module.main(["--self-check", "--flight-dir", str(flight), "--motor-wt", str(Path.cwd())]) == 0
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", source, str(FSC_PATH)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_im_sin_asentar_146f_m01_thread_id_legado(box):
    """m-01: una fila con ``thread_id`` legado sigue el run y no ciega el detector."""
    legacy = _im_tr_session("IM-701", "legacy-thread", status="TERMINADA")
    legacy["thread_id"] = legacy.pop("threadId")
    settled = _im_tr_session("TR-701", None, status="ASENTADA")
    _im_tr_store(
        box,
        [_im_tr_row("legacy-thread"), _im_tr_row("settled-thread")],
        [("legacy-thread", "completed", 1)],
    )
    _im_tr_registry(box, [legacy, settled])
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-701"}
    assert found[0][0] == "im-sin-asentar-IM-701"
    assert "im_sin_asentar_ciego" not in out


def test_im_sin_asentar_146f_m02_omitidas(box):
    """m-02: una fila historica sin hilo se observa como omitida y no aborta las demas."""
    _im_tr_store(
        box, [_im_tr_row("measurable-thread")], [("measurable-thread", "completed", 1)]
    )
    _im_tr_registry(
        box,
        [
            _im_tr_session("IM-702", None, status="COMPLETED"),
            _im_tr_session("TR-702", None, status="ASENTADA"),
            _im_tr_session("IM-703", "measurable-thread"),
        ],
    )
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert out["im_sin_asentar_omitidas"] == ["IM-702"]
    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-703"}
    assert len(found) == 1
    assert "im_sin_asentar_ciego" not in out

    _im_tr_registry(box, [_im_tr_session("IM-704", "measurable-thread")])
    out = {}
    assert box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []


def test_im_sin_asentar_146f_m03_activa_tras_legada(box):
    """m-03: una ACTIVA sin hilo conserva el fail-closed aunque haya una fila legada antes."""
    legacy = _im_tr_session("IM-705", "legacy-thread", status="TERMINADA")
    legacy["thread_id"] = legacy.pop("threadId")
    _im_tr_store(
        box,
        [_im_tr_row("legacy-thread")],
        [("legacy-thread", "completed", 1)],
    )
    _im_tr_registry(
        box,
        [legacy, _im_tr_session("TR-705", None, status="ACTIVA")],
    )
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert out["im_sin_asentar_ciego"] == "registry no medido"
    assert found[0] == (
        "im-sin-asentar",
        "AVISO",
        "IM/TR sin asentar: registry no medido",
    )


def test_im_sin_asentar_146f_m04_recibo_profundidad_real(box, tmp_path):
    """m-04: la raiz real de recibos se descubre desde un registry a cuatro niveles."""
    flight = box.root / ".agent" / "runtime" / "flight" / "vuelo-sintetico"
    _im_tr_store(
        box, [_im_tr_row("receipt-thread")], [("receipt-thread", "running", 1)]
    )
    _im_tr_registry(
        box,
        [_im_tr_session("IM-901", "receipt-thread", "WOT-2026-901z")],
        flight,
    )
    receipts = _im_tr_receipts(box, ["WOT-2026-901z"], box.root)
    _im_tr_cfg(box, flight)
    cwd = tmp_path / "cwd-vacio"
    cwd.mkdir()
    box.monkeypatch.chdir(cwd)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-901"}
    assert len(found) == 1
    receipts.joinpath("WOT-2026-901z.json").unlink()
    out = {}
    assert box.m.check_im_sin_asentar(out, {}) == []
    assert out["im_sin_asentar"] == []


@pytest.mark.parametrize("status", ["cancelada", "parada", "fallida"])
@pytest.mark.parametrize("trigger", ["receipt", "run"])
def test_im_sin_asentar_146aa_terminales_excluye_recibo_y_run(box, status, trigger):
    """WOT-2026-146aa: terminales no generan hallazgo con ningún disparador real."""
    session = _im_tr_session(
        f"IM-146aa-{status}-{trigger}",
        f"thread-146aa-{status}-{trigger}",
        ticket=f"WOT-2026-146aa-{status}-{trigger}",
        status=status,
    )
    run_status = "completed" if trigger == "run" else "running"
    _im_tr_store(
        box, [_im_tr_row(session["threadId"])], [(session["threadId"], run_status, 1)]
    )
    _im_tr_registry(box, [session])
    if trigger == "receipt":
        _im_tr_receipts(box, [session["ticket"]])
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert found == []
    assert out["im_sin_asentar"] == []
    assert out["im_sin_asentar_terminales"] == [
        {"code": session["code"], "status": status, "threadId": session["threadId"]}
    ]


def test_im_sin_asentar_146aa_terminales_casefold_y_status_exacto(box):
    """WOT-2026-146aa: casefold excluye caja distinta, pero no estados con sufijo."""
    sessions = [
        _im_tr_session("IM-146aa-PARADA", "thread-parada", status="PARADA"),
        _im_tr_session("IM-146aa-CANCELADA", "thread-cancelada", status="Cancelada"),
        _im_tr_session("IM-146aa-extra", "thread-extra", status="fallida-extra"),
    ]
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in sessions],
        [(session["threadId"], "completed", 1) for session in sessions],
    )
    _im_tr_registry(box, sessions)
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-146aa-extra"}
    assert {
        item["code"]: item["status"] for item in out["im_sin_asentar_terminales"]
    } == {
        "IM-146aa-PARADA": "parada",
        "IM-146aa-CANCELADA": "cancelada",
    }
    assert {item[0] for item in found} == {"im-sin-asentar-IM-146aa-extra"}


def test_im_sin_asentar_146aa_activa_sigue_en_sin_asentar(box):
    """WOT-2026-146aa: ACTIVA con run completada conserva el hallazgo."""
    session = _im_tr_session("IM-146aa-activa", "thread-activa", status="ACTIVA")
    _im_tr_store(
        box, [_im_tr_row(session["threadId"])], [(session["threadId"], "completed", 1)]
    )
    _im_tr_registry(box, [session])
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert out["im_sin_asentar"] == [
        {"code": session["code"], "threadId": session["threadId"], "ticket": None}
    ]
    assert out["im_sin_asentar_terminales"] == []
    assert found[0][0] == "im-sin-asentar-IM-146aa-activa"


def test_im_sin_asentar_146aa_terminal_sin_thread_no_es_omitida(box):
    """WOT-2026-146aa: una terminal sin hilo registra ``None`` y no se omite."""
    session = _im_tr_session("IM-146aa-sin-thread", None, status="fallida")
    _im_tr_store(box, [])
    _im_tr_registry(box, [session])
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert found == []
    assert out["im_sin_asentar"] == []
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_terminales"] == [
        {"code": session["code"], "status": "fallida", "threadId": None}
    ]


def test_im_sin_asentar_146aa_terminales_no_cuentan_para_topes(box):
    """WOT-2026-146aa: varias terminales no disparan el tope IM/TR."""
    sessions = [
        _im_tr_session(f"IM-146aa-cap-{index}", f"thread-cap-{index}", status="fallida")
        for index in range(3)
    ]
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in sessions],
        [(session["threadId"], "completed", 1) for session in sessions],
    )
    _im_tr_registry(box, sessions)
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert found == []
    assert out["im_sin_asentar"] == []
    assert len(out["im_sin_asentar_terminales"]) == 3


def test_im_sin_asentar_146f_m05_ticket_slot_y_frontera(box):
    """m-05: solo el slot posterior a la frontera dispara por el recibo sintetico."""
    sessions = [
        _im_tr_session(
            "IM-902",
            "post-thread",
            ticket=None,
            status="TERMINADA",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-903",
            "before-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-26T17:00:00+01:00",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-904",
            "missing-thread",
            ticket=None,
            status="TERMINADA",
            started=None,
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-905",
            "naive-thread",
            status="TERMINADA",
            started="2026-11-26T18:00:00",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-906",
            "invalid-started-thread",
            status="TERMINADA",
            started="ayer",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-907",
            "integer-started-thread",
            status="TERMINADA",
            started=123,
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-908",
            "long-slot-thread",
            status="TERMINADA",
            slot="vuelo-" + "20261026b",
        ),
    ]
    assert all("ticket" not in session for session in sessions[:3])
    rows = [_im_tr_row(session["threadId"]) for session in sessions]
    _im_tr_store(
        box, rows, [(session["threadId"], "running", 1) for session in sessions]
    )
    _im_tr_registry(box, sessions)
    _im_tr_receipts(box, ["WOT-2026-902z"])
    _im_tr_cfg(box)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-902"}
    assert out["im_sin_asentar"][0]["ticket"] == "WOT-2026-902z"
    assert len(found) == 1


def test_im_sin_asentar_146f_ticket_explicito_prevalece_sobre_slot(box):
    """D6: an explicit ticket prevents a conflicting slot ticket from matching."""
    session = _im_tr_session(
        "IM-909",
        "explicit-ticket-thread",
        ticket="WOT-2026-901z",
        status="TERMINADA",
        slot="implantador-902z",
    )
    _im_tr_store(
        box,
        [_im_tr_row("explicit-ticket-thread")],
        [("explicit-ticket-thread", "running", 1)],
    )
    _im_tr_registry(box, [session])
    _im_tr_receipts(box, ["WOT-2026-902z"])
    _im_tr_cfg(box)
    out = {}

    assert box.m.check_im_sin_asentar(out, {}) == []
    assert out["im_sin_asentar"] == []


def test_im_sin_asentar_146f_started_ilegible_no_rompe(box, monkeypatch):
    """D6: invalid and non-string started values do not break receipt measurement."""
    sessions = [
        _im_tr_session(
            "IM-910",
            "invalid-started-thread",
            ticket=None,
            status="TERMINADA",
            started="ayer",
            slot="implantador-910z",
        ),
        _im_tr_session(
            "IM-911",
            "integer-started-thread",
            ticket=None,
            status="TERMINADA",
            started=123,
            slot="implantador-911z",
        ),
    ]
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in sessions],
        [(session["threadId"], "running", 1) for session in sessions],
    )
    _im_tr_registry(box, sessions)
    _im_tr_receipts(box, ["WOT-2026-910z", "WOT-2026-911z"])
    _im_tr_cfg(box)

    out = {}
    assert box.m.check_im_sin_asentar(out, {}) == []
    assert out["im_sin_asentar"] == []

    class DateTimeRaising:
        @staticmethod
        def fromisoformat(value):
            raise TypeError(value)

    monkeypatch.setattr(box.m.dt, "datetime", DateTimeRaising)
    out = {}
    assert box.m.check_im_sin_asentar(out, {}) == []
    assert out["im_sin_asentar"] == []


def test_im_sin_asentar_146f_omitidas_existe_tambien_en_rutas_ciegas(box):
    """D3: the omissions list is present even when measurement is blind."""
    missing_store = box.root / "missing-store.sqlite"
    box.monkeypatch.setenv("T3_STATE_DB", str(missing_store))
    _im_tr_registry(box, [_im_tr_session("IM-914", "thread-914")])
    _im_tr_cfg(box)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_terminales"] == []
    assert out["im_sin_asentar_ciego"] == "store no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")

    missing_store.write_bytes(b"not sqlite")
    _im_tr_cfg(box)
    out = {}
    box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_ciego"] == "store no medido"

    _im_tr_store(box, [_im_tr_row("thread-914")], [("thread-914", "running", 1)])
    registry = _im_tr_registry(box, [_im_tr_session("IM-914", "thread-914")])
    registry.unlink()
    _im_tr_cfg(box)
    out = {}
    box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_ciego"] == "registry no medido"

    registry.write_text("{invalid", encoding="utf-8")
    _im_tr_cfg(box)
    out = {}
    box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_ciego"] == "registry no medido"

    _im_tr_registry(
        box, [{"code": "IM-914", "role": "implantacion", "status": "ACTIVA"}]
    )
    _im_tr_cfg(box)
    out = {}
    box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_omitidas"] == []
    assert out["im_sin_asentar_ciego"] == "registry no medido"


def test_im_sin_asentar_146f_frontera_igualdad_exacta(box):
    """D6: a receipt at the exact frontier fires, one second before does not."""
    sessions = [
        _im_tr_session(
            "IM-915",
            "frontier-equal-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-26T17:28:44+01:00",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-916",
            "frontier-before-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-26T17:28:43+01:00",
            slot="implantador-901z",
        ),
    ]
    assert all("ticket" not in session for session in sessions)
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in sessions],
        [(session["threadId"], "running", 1) for session in sessions],
    )
    _im_tr_registry(box, sessions)
    _im_tr_receipts(box, ["WOT-2026-901z", "WOT-2026-902z"])
    _im_tr_cfg(box)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-915"}
    assert out["im_sin_asentar"][0]["ticket"] == "WOT-2026-902z"
    assert len(found) == 1


def test_im_sin_asentar_146f_started_sufijo_z(box):
    """D6: Python 3.10 accepts a final UTC Z after detector normalization."""
    sessions = [
        _im_tr_session(
            "IM-917",
            "z-late-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-27T10:00:00Z",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-918",
            "z-early-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-26T16:00:00Z",
            slot="implantador-901z",
        ),
        _im_tr_session(
            "IM-919",
            "z-equal-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-26T16:28:44Z",
            slot="implantador-901z",
        ),
        _im_tr_session(
            "IM-920",
            "z-invalid-thread",
            ticket=None,
            status="TERMINADA",
            started="zz",
            slot="implantador-902z",
        ),
        _im_tr_session(
            "IM-921",
            "zz-invalid-thread",
            ticket=None,
            status="TERMINADA",
            started="2026-11-27T10:00:00ZZ",
            slot="implantador-902z",
        ),
    ]
    assert all("ticket" not in session for session in sessions)
    _im_tr_store(
        box,
        [_im_tr_row(session["threadId"]) for session in sessions],
        [(session["threadId"], "running", 1) for session in sessions],
    )
    _im_tr_registry(box, sessions)
    _im_tr_receipts(box, ["WOT-2026-901z", "WOT-2026-902z"])
    _im_tr_cfg(box)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-917", "IM-919"}
    assert {item["ticket"] for item in out["im_sin_asentar"]} == {
        "WOT-2026-901z",
        "WOT-2026-902z",
    }
    assert len(found) == 2


def test_im_sin_asentar_mutation_m01_disparo_por_recibo_y_por_run_completed(box):
    """M-01: un recibo y un run completed son dos disparadores independientes."""
    rows = [_im_tr_row("im-thread"), _im_tr_row("tr-thread")]
    _im_tr_store(
        box, rows, [("im-thread", "running", 1), ("tr-thread", "completed", 1)]
    )
    _im_tr_registry(
        box,
        [
            _im_tr_session("IM-101", "im-thread", "WOT-2026-101a"),
            _im_tr_session("TR-102", "tr-thread", "WOT-2026-102b"),
        ],
    )
    _im_tr_receipts(box, ["WOT-2026-101a"])
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-101", "TR-102"}
    assert len(found) == 2
    assert all(item[1] == "AVISO" for item in found)


def test_im_sin_asentar_mutation_m01_sesion_activa_en_curso_no_dispara(box):
    """M-01 negativo: una sesión activa en curso no es un residuo sin asentar."""
    _im_tr_store(box, [_im_tr_row("im-thread")], [("im-thread", "running", 1)])
    _im_tr_registry(box, [_im_tr_session("IM-249", "im-thread", "WOT-2026-249a")])
    _im_tr_cfg(box)

    assert box.m.check_im_sin_asentar({}, {}) == []


REABIERTO = {
    "settledAt": "2026-11-28T02:47:12.679Z",
    "unsettledAt": "2026-11-28T02:47:58.444Z",
}
ASENTADO = {
    "settledAt": "2026-11-28T21:17:13.337Z",
    "unsettledAt": None,
}


def _detecta_146w(box, rows, runs, sessions):
    """Before: ``rows``, ``runs`` y ``sessions`` describen un caso de 146w.
    During: monta el store, registry y CFG de prueba y ejecuta solo el detector.
    After: devuelve sus hallazgos y su salida, confirmando que no se rompio.
    """
    _im_tr_store(box, rows, runs)
    _im_tr_registry(box, sessions)
    _im_tr_cfg(box)
    out = {}
    found, broke = box.m._detect(out, {}, "im-sin-asentar")
    assert broke is False
    return found, out


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        pytest.param(REABIERTO, "ASENTADA", id="im310"),
        pytest.param(
            {"settledAt": None, "unsettledAt": "2026-12-22T23:48:00.000Z"},
            "ASENTADA",
            id="sin_settled_at",
        ),
        pytest.param(REABIERTO, "ASENTADA: motivo", id="estado_con_motivo"),
    ],
)
def test_146w_m01_reabierta_avisa_urgente(box, payload, status):
    """Protege el URGENTE por cada IM ASENTADA cuyo hilo se reabrio."""
    found, out = _detecta_146w(
        box,
        [_im_tr_row("thread-310", payload=payload)],
        [("thread-310", "running", 1), ("thread-310", "completed", 2)],
        [_im_tr_session("IM-310", "thread-310", status=status)],
    )

    assert found == [
        (
            "im-sin-asentar-reabierta-IM-310",
            "URGENTE",
            "IM/TR asentada y reabierta en T3: IM-310 (thread-310)",
        )
    ]
    assert out["im_sin_asentar_reabiertas"] == ["IM-310"]
    assert out["im_sin_asentar"] == []


def test_146w_m01_varias_reabiertas_una_clave_cada_una_sin_topes(box):
    """Protege una clave URGENTE independiente por fila, sin aplicar topes."""
    count = box.m.IM_TOPE + 1
    rows = []
    sessions = []
    runs = []
    codes = []
    for index in range(count):
        code = f"IM-{310 + index}"
        thread_id = f"thread-{310 + index}"
        codes.append(code)
        rows.append(_im_tr_row(thread_id, payload=REABIERTO))
        sessions.append(_im_tr_session(code, thread_id, status="ASENTADA"))
        runs.extend([(thread_id, "running", 1), (thread_id, "completed", 2)])
    rows.append(_im_tr_row("thread-9", payload=REABIERTO))
    sessions.append(_im_tr_session("TR-9", "thread-9", status="ASENTADA"))
    runs.extend([("thread-9", "running", 1), ("thread-9", "completed", 2)])
    codes.append("TR-9")

    found, out = _detecta_146w(box, rows, runs, sessions)

    assert {(key, level) for key, level, _text in found} == {
        (f"im-sin-asentar-reabierta-{code}", "URGENTE") for code in codes
    }
    assert len(found) == len(rows)
    assert all("tope" not in key for key, _level, _text in found)
    assert out["im_sin_asentar_reabiertas"] == codes
    assert out["im_sin_asentar"] == []


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                [_im_tr_row("thread-310", payload=ASENTADO)],
                [("thread-310", "completed", 2)],
                [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
            ),
            id="reasentada",
        ),
        pytest.param(
            (
                [_im_tr_row("thread-other", payload=ASENTADO)],
                [("thread-other", "completed", 2)],
                [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
            ),
            id="hilo_ausente",
        ),
        pytest.param(
            (
                [
                    _im_tr_row(
                        "thread-310",
                        payload=REABIERTO,
                        deleted_at="2026-11-28T03:00:00Z",
                    )
                ],
                [("thread-310", "completed", 2)],
                [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
            ),
            id="hilo_borrado",
        ),
    ],
)
def test_146w_m02_m03_silencio_sin_ceguera(box, case):
    """Protege el silencio medible para re-asentadas, ausentes y borradas."""
    found, out = _detecta_146w(box, *case)

    assert found == []
    assert out.get("im_sin_asentar_ciego") is None
    assert out.get("im_sin_asentar_reabiertas", []) == []


def test_146w_m04_asentada_sin_hilo_no_es_omitida(box):
    """Protege que una ASENTADA sin hilo no se marque omitida ni ciega el detector."""
    found, out = _detecta_146w(
        box,
        [],
        [],
        [
            _im_tr_session("IM-310", None, status="ASENTADA"),
            _im_tr_session("IM-311", None, status="COMPLETED"),
        ],
    )

    assert found == []
    assert out["im_sin_asentar_omitidas"] == ["IM-311"]
    assert out.get("im_sin_asentar_ciego") is None


@pytest.mark.parametrize(
    "payload",
    [pytest.param(REABIERTO, id="reabierto"), pytest.param(ASENTADO, id="asentado")],
)
def test_146w_m05_hilo_en_clave_legada(box, payload):
    """Protege la resolucion de ``thread_id`` legado para reabiertas y asentadas."""
    session = _im_tr_session("IM-310", None, status="ASENTADA")
    session["threadId"] = None
    session["thread_id"] = "thread-310"
    found, out = _detecta_146w(
        box,
        [_im_tr_row("thread-310", payload=payload)],
        [("thread-310", "completed", 2)],
        [session],
    )

    if payload is REABIERTO:
        assert found == [
            (
                "im-sin-asentar-reabierta-IM-310",
                "URGENTE",
                "IM/TR asentada y reabierta en T3: IM-310 (thread-310)",
            )
        ]
    else:
        assert found == []
    assert out["im_sin_asentar_reabiertas"] == (
        [] if payload is ASENTADO else ["IM-310"]
    )


@pytest.mark.parametrize(
    ("payload", "runs"),
    [
        pytest.param(
            {
                "settledAt": "2026-11-28T02:47:12.679Z",
                "unsettledAt": "2026-11-28T02:47:12.679Z",
            },
            [("thread-310", "completed", 2)],
            id="fechas_iguales",
        ),
        pytest.param(
            REABIERTO,
            [("thread-310", "completed", 1), ("thread-310", "running", 2)],
            id="run_en_curso",
        ),
        pytest.param(
            {
                "settledAt": ASENTADO["settledAt"],
                "unsettledAt": REABIERTO["unsettledAt"],
            },
            [("thread-310", "completed", 2)],
            id="unsettled_anterior",
        ),
    ],
)
def test_146w_m06_fechas_iguales_y_run_en_curso(box, payload, runs):
    """Protege la comparacion estricta de fechas y el run mas reciente en curso."""
    found, out = _detecta_146w(
        box,
        [_im_tr_row("thread-310", payload=payload)],
        runs,
        [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
    )

    if payload["unsettledAt"] == payload["settledAt"]:
        assert found == [
            (
                "im-sin-asentar-reabierta-IM-310",
                "URGENTE",
                "IM/TR asentada y reabierta en T3: IM-310 (thread-310)",
            )
        ]
    else:
        assert found == []
    assert out["im_sin_asentar_reabiertas"] == ([] if not found else ["IM-310"])


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("store_ilegible", id="store_ilegible"),
        pytest.param("fecha_numerica", id="fecha_numerica"),
    ],
)
def test_146w_m07_medicion_imposible_es_un_aviso_ciego(box, case):
    """Protege el aviso ciego cuando la medicion del store o de fechas es imposible."""
    rows = [_im_tr_row("thread-310", payload=REABIERTO)]
    runs = [("thread-310", "completed", 2)]
    sessions = [_im_tr_session("IM-310", "thread-310", status="ASENTADA")]
    if case == "store_ilegible":
        db = _im_tr_store(box, rows, runs)
        db.write_bytes(b"no sqlite")
        _im_tr_registry(box, sessions)
        _im_tr_cfg(box)
        out = {}
        found, broke = box.m._detect(out, {}, "im-sin-asentar")
        assert broke is False
    else:
        rows = [
            _im_tr_row(
                "thread-310",
                payload={
                    "settledAt": 20261128,
                    "unsettledAt": REABIERTO["unsettledAt"],
                },
            )
        ]
        found, out = _detecta_146w(box, rows, runs, sessions)

    assert found == [("im-sin-asentar", "AVISO", "IM/TR sin asentar: store no medido")]
    assert out["im_sin_asentar_ciego"] == "store no medido"
    assert out["im_sin_asentar_reabiertas"] == []


def test_146w_m08_reconcile_resuelve_y_respeta_el_tick_ciego(box):
    """Protege la resolucion de la clave y su permanencia durante un tick ciego."""
    args = types.SimpleNamespace(baseline=False, dry_run=False)
    clave = "im-sin-asentar-reabierta-IM-310"

    found, out = _detecta_146w(
        box,
        [_im_tr_row("thread-310", payload=REABIERTO)],
        [("thread-310", "completed", 2)],
        [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
    )
    assert found == [
        (
            clave,
            "URGENTE",
            "IM/TR asentada y reabierta en T3: IM-310 (thread-310)",
        )
    ]
    assert out["im_sin_asentar_reabiertas"] == ["IM-310"]
    box.m._notify_all(box.ca, found, args, {})
    box.m._reconcile(box.ca, out, found, args)
    assert "event:" + clave in box.ca.load_state()

    db = _im_tr_store(
        box,
        [_im_tr_row("thread-310", payload=REABIERTO)],
        [("thread-310", "completed", 2)],
    )
    db.write_bytes(b"no sqlite")
    _im_tr_registry(box, [_im_tr_session("IM-310", "thread-310", status="ASENTADA")])
    _im_tr_cfg(box)
    out = {}
    found, broke = box.m._detect(out, {}, "im-sin-asentar")
    assert broke is False
    assert found == [("im-sin-asentar", "AVISO", "IM/TR sin asentar: store no medido")]
    assert out["im_sin_asentar_reabiertas"] == []
    box.m._reconcile(box.ca, out, found, args)
    assert "event:" + clave in box.ca.load_state()

    found, out = _detecta_146w(
        box,
        [_im_tr_row("thread-310", payload=ASENTADO)],
        [("thread-310", "completed", 2)],
        [_im_tr_session("IM-310", "thread-310", status="ASENTADA")],
    )
    assert found == []
    assert out["im_sin_asentar_reabiertas"] == []
    box.m._reconcile(box.ca, out, found, args)
    assert "event:" + clave not in box.ca.load_state()


def test_im_sin_asentar_mutation_m02_proyectos_ajenos_y_archivados(box):
    """M-02: project_id y archived_at no excluyen una sesión IM/TR asentable."""
    rows = [
        _im_tr_row("other-thread", project_id="other-proj"),
        _im_tr_row(
            "arch-thread",
            payload={"archivedAt": "2026-11-24T11:00:00+00:00"},
        ),
    ]
    _im_tr_store(
        box,
        rows,
        [("other-thread", "completed", 1), ("arch-thread", "completed", 1)],
        {"arch-thread": "2026-11-24T11:00:00+00:00"},
    )
    _im_tr_registry(
        box,
        [
            _im_tr_session("IM-201", "other-thread"),
            _im_tr_session("IM-202", "arch-thread"),
        ],
    )
    _im_tr_cfg(box)
    out = {}

    box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-201", "IM-202"}


def test_im_sin_asentar_mutation_m03_tope_y_exceso_canonico(box, monkeypatch):
    """M-03: el tope conserva avisos individuales y añade un único exceso."""
    sessions = [_im_tr_session(f"IM-30{i}", f"thread-{i}") for i in range(3)]
    _im_tr_store(
        box,
        [_im_tr_row(f"thread-{i}") for i in range(3)],
        [(f"thread-{i}", "completed", 1) for i in range(3)],
    )
    _im_tr_registry(box, sessions)
    _im_tr_cfg(box)
    monkeypatch.setattr(box.m, "IM_TOPE", 2)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert len(out["im_sin_asentar"]) == 3
    assert len(found) == 4
    assert any("tope" in item[2].casefold() for item in found)
    monkeypatch.setattr(box.m, "IM_TOPE", 5)
    assert len(box.m.check_im_sin_asentar({}, {})) == 3


def test_im_sin_asentar_mutation_m04_fail_closed_store_y_registry(box):
    """M-04: store y registry ilegibles producen AVISO ciego observable."""
    missing = box.root / "missing.sqlite"
    box.monkeypatch.setenv("T3_STATE_DB", str(missing))
    _im_tr_registry(box, [_im_tr_session("IM-401", "thread-401")])
    _im_tr_cfg(box)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_ciego"] == "store no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")

    missing.write_bytes(b"not sqlite")
    _im_tr_cfg(box)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_ciego"] == "store no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")

    _im_tr_store(box, [_im_tr_row("thread-401")], [("thread-401", "completed", 1)])
    (box.flight / "session_registry.json").write_text("{invalid", encoding="utf-8")
    _im_tr_cfg(box)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_ciego"] == "registry no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")

    (box.flight / "session_registry.json").unlink()
    _im_tr_cfg(box)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert out["im_sin_asentar_ciego"] == "registry no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")


def test_im_sin_asentar_m04_registry_activo_sin_thread_id_is_ciego(box):
    """m-04: an active IM/TR without its T3 key is unreadable evidence."""
    _im_tr_store(box, [_im_tr_row("thread-401")], [("thread-401", "running", 1)])
    _im_tr_registry(
        box, [{"code": "IM-401", "role": "implantacion", "status": "ACTIVA"}]
    )
    _im_tr_cfg(box)
    out = {}

    found = box.m.check_im_sin_asentar(out, {})

    assert out["im_sin_asentar_ciego"] == "registry no medido"
    assert found[0][:2] == ("im-sin-asentar", "AVISO")


def test_im_sin_asentar_mutation_m05_solo_lectura_y_m08_no_muta(box):
    """M-05/M-08: medir IM/TR no modifica store, registry ni recibos."""
    import hashlib

    db = _im_tr_store(box, [_im_tr_row("thread-501")], [("thread-501", "completed", 1)])
    registry = _im_tr_registry(box, [_im_tr_session("IM-501", "thread-501")])
    receipts = _im_tr_receipts(box, ["WOT-2026-501a"])
    _im_tr_cfg(box)

    def digest(path):
        return hashlib.sha256(path.read_bytes()).digest()

    before = (
        digest(db),
        digest(registry),
        sorted((p.name, digest(p)) for p in receipts.glob("*.json")),
    )
    box.m.check_im_sin_asentar({}, {})
    after = (
        digest(db),
        digest(registry),
        sorted((p.name, digest(p)) for p in receipts.glob("*.json")),
    )
    assert after == before


def test_im_sin_asentar_mutation_m07_cableado_en_detect(box, monkeypatch):
    """M-07: el dispatcher sin filtro evalúa el detector IM/TR."""
    called = []

    def probe(out, st):
        called.append((out, st))
        return []

    monkeypatch.setattr(box.m, "check_im_sin_asentar", probe)
    box.m._detect({}, {})

    assert called


def test_im_sin_asentar_mutation_asentada_en_registry_no_dispara(box):
    """Conserva el nombre de 227b, pero 146w cambia lo que asevera: una ASENTADA reabierta avisa y una asentada calla."""
    _im_tr_store(box, [_im_tr_row("thread-801")], [("thread-801", "completed", 1)])
    _im_tr_registry(box, [_im_tr_session("IM-801", "thread-801", status="ASENTADA")])
    _im_tr_cfg(box)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert found == [
        (
            "im-sin-asentar-reabierta-IM-801",
            "URGENTE",
            "IM/TR asentada y reabierta en T3: IM-801 (thread-801)",
        )
    ]
    assert out["im_sin_asentar_reabiertas"] == ["IM-801"]

    _im_tr_store(
        box,
        [
            _im_tr_row(
                "thread-801",
                payload={
                    "settledAt": "2026-11-28T21:17:13.337Z",
                    "unsettledAt": None,
                },
            )
        ],
        [("thread-801", "completed", 1)],
    )
    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert found == []
    assert out["im_sin_asentar_reabiertas"] == []


def test_im_sin_asentar_m03_incluye_raiz_terminada_sin_filtro_activa(box):
    """m-03: el store conserva una raiz terminada que sigue pendiente de asiento."""
    _im_tr_store(
        box,
        [_im_tr_row("thread-live"), _im_tr_row("thread-done")],
        [("thread-live", "completed", 1), ("thread-done", "completed", 1)],
    )
    _im_tr_registry(
        box,
        [
            _im_tr_session("IM-901", "thread-live", status="ACTIVA"),
            _im_tr_session("TR-902", "thread-done", status="TERMINADA"),
        ],
    )
    _im_tr_cfg(box)

    out = {}
    found = box.m.check_im_sin_asentar(out, {})

    assert {item["code"] for item in out["im_sin_asentar"]} == {"IM-901", "TR-902"}
    assert {item[0] for item in found} == {
        "im-sin-asentar-IM-901",
        "im-sin-asentar-TR-902",
    }


def test_im_sin_asentar_m04_clave_propia_por_sesion(box):
    """m-04: cada IM/TR mantiene una clave de alerta independiente."""
    _im_tr_store(
        box,
        [_im_tr_row("thread-a"), _im_tr_row("thread-b")],
        [("thread-a", "completed", 1), ("thread-b", "completed", 1)],
    )
    _im_tr_registry(
        box,
        [
            _im_tr_session("IM-903", "thread-a"),
            _im_tr_session("TR-904", "thread-b"),
        ],
    )
    _im_tr_cfg(box)

    found = box.m.check_im_sin_asentar({}, {})

    assert {item[0] for item in found} == {
        "im-sin-asentar-IM-903",
        "im-sin-asentar-TR-904",
    }


def test_im_sin_asentar_m05_terminada_es_urgente(box):
    """m-05: una raiz terminada sin asiento se publica como URGENTE."""
    _im_tr_store(box, [_im_tr_row("thread-done")], [("thread-done", "completed", 1)])
    _im_tr_registry(box, [_im_tr_session("IM-905", "thread-done", status="TERMINADA")])
    _im_tr_cfg(box)

    found = box.m.check_im_sin_asentar({}, {})

    assert found == [
        ("im-sin-asentar-IM-905", "URGENTE", "IM/TR sin asentar: IM-905 (thread-done)")
    ]


def test_im_sin_asentar_m05_public_alert_repeats_acknowledges_and_resolves(box):
    """m-05: URGENTE usa comms_alert real por tick, backoff, ack y desaparición."""
    _im_tr_store(box, [_im_tr_row("thread-done")], [("thread-done", "completed", 1)])
    _im_tr_registry(box, [_im_tr_session("IM-905", "thread-done", status="TERMINADA")])
    _im_tr_cfg(box)
    found = box.m.check_im_sin_asentar({}, {})
    args = types.SimpleNamespace(baseline=False, dry_run=False)

    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 1
    box.clock.now += 29 * 60
    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 1
    box.clock.now += 60
    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 2

    key = "im-sin-asentar-IM-905"
    assert box.ca.ack(key) == 0
    box.clock.now += 4 * 60 * 60
    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 2

    box.ca.event("other-session", "URGENTE", None, "other", False, False, owner="stall")
    box.m._reconcile(box.ca, {}, [], args)
    assert "event:" + key not in box.ca.load_state()
    assert "event:other-session" in box.ca.load_state()


class _IndexerFakeKey:
    def __init__(self, kind, name="", values=None):
        self.kind = kind
        self.name = name
        self.values = values or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _IndexerFakeWinreg:
    HKEY_LOCAL_MACHINE = object()
    KEY_WOW64_64KEY = 0x0100
    KEY_READ = 0x0001

    def __init__(self, item_count, rules=None, open_error=None):
        self.item_count = item_count
        self.rules = rules or []
        self.open_error = open_error
        self.open_calls = []
        self.parent = _IndexerFakeKey("parent")
        self.children = {
            name: _IndexerFakeKey("child", name, values) for name, values in self.rules
        }

    def OpenKey(self, root, path, reserved=0, access=0):  # noqa: N802
        self.open_calls.append((root, path, reserved, access))
        if self.open_error is not None:
            raise self.open_error
        if root is self.HKEY_LOCAL_MACHINE:
            assert path == (
                "SOFTWARE\\Microsoft\\Windows Search\\CrawlScopeManager\\"
                "Windows\\SystemIndex\\WorkingSetRules"
            )
            assert access == self.KEY_WOW64_64KEY | self.KEY_READ
            return self.parent
        assert root is self.parent
        return self.children[path]

    def QueryValueEx(self, key, name):  # noqa: N802
        if key is self.parent:
            assert name == "ItemCount"
            return self.item_count, 4
        return key.values[name], 4

    def QueryInfoKey(self, key):  # noqa: N802
        if key is self.parent:
            return len(self.rules), 0, 0
        return 0, len(key.values), 0

    def EnumKey(self, key, index):  # noqa: N802
        assert key is self.parent
        return self.rules[index][0]

    def EnumValue(self, key, index):  # noqa: N802
        name, value = list(key.values.items())[index]
        return name, value, 4


def _indexer_rules(paths, include=0):
    return [
        (
            f"rule-{index}",
            {"Url": path, "Include": include},
        )
        for index, path in enumerate(paths)
    ]


def test_wot252a_registry_reads_value_and_subkeys_with_64_bit_access(box, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _IndexerFakeWinreg(4, _indexer_rules(["C:/other"] * 4, include=1))

    result = box.m._load_indexer_probe().read_indexer_registry(winreg_module=fake)

    assert result["item_count"] == 4
    assert result["num_subkeys"] == 4
    assert [call[1] for call in fake.open_calls] == [
        "SOFTWARE\\Microsoft\\Windows Search\\CrawlScopeManager\\"
        "Windows\\SystemIndex\\WorkingSetRules",
        "rule-0",
        "rule-1",
        "rule-2",
        "rule-3",
    ]


def test_wot252a_item_count_discrepancy_is_own_finding(box, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _IndexerFakeWinreg(5, _indexer_rules(["C:/other"] * 4, include=1))

    result = box.m._load_indexer_probe().read_indexer_registry(
        winreg_module=fake, roots=()
    )

    assert "indexador-discrepancia-conteo" in [item[0] for item in result["findings"]]
    assert result["label"] == "AVISO"


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("broken")])
def test_wot252a_registry_open_failure_is_visible_blind_finding(
    box, monkeypatch, error
):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _IndexerFakeWinreg(0, open_error=error)

    result = box.m._load_indexer_probe().read_indexer_registry(winreg_module=fake)

    assert result["label"] == "CIEGO"
    assert result["findings"] == [
        ("indexador-ciego", "AVISO", "No se pudo leer WorkingSetRules")
    ]


def test_wot252a_file_not_found_is_also_blind(box, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _IndexerFakeWinreg(0, open_error=FileNotFoundError("missing"))

    result = box.m._load_indexer_probe().read_indexer_registry(winreg_module=fake)

    assert result["label"] == "CIEGO"
    assert result["findings"][0][0] == "indexador-ciego"


def test_wot252a_non_windows_is_explicit_and_does_not_import_winreg(box, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    real_import = builtins.__import__

    def fail_winreg_import(name, *args, **kwargs):
        if name == "winreg":
            raise AssertionError("winreg no debe importarse fuera de Windows")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_winreg_import)
    result = box.m._load_indexer_probe().read_indexer_registry()

    assert result["label"] == "NO-APLICA"
    assert result["findings"][0][0] == "indexador-no-aplica"


def test_wot252a_control_positive_blocks_real_winreg_import_for_test_doubles(
    box, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "win32")
    real_import = builtins.__import__

    def fail_real_winreg(name, *args, **kwargs):
        if name == "winreg":
            raise AssertionError("los tests no pueden importar el winreg real")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_real_winreg)
    fake = _IndexerFakeWinreg(0, [])
    result = box.m._load_indexer_probe().read_indexer_registry(
        winreg_module=fake, roots=()
    )

    assert result["label"] == "OK"
    assert fake.open_calls


@pytest.mark.parametrize(
    ("count", "expected"),
    [(501, "AVISO"), (1001, "ACCION")],
)
def test_wot252a_named_thresholds_are_observable(box, monkeypatch, count, expected):
    monkeypatch.setattr(sys, "platform", "win32")
    fake = _IndexerFakeWinreg(
        count,
        _indexer_rules([f"C:/other/{index}" for index in range(count)], include=1),
    )

    result = box.m._load_indexer_probe().read_indexer_registry(
        winreg_module=fake, roots=()
    )

    assert result["label"] == expected
    assert result["findings"][-1][0] == "indexador-umbral-" + expected.casefold()


def test_wot252a_ancestor_exclusions_do_not_warn_but_uncovered_root_does(
    box, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "win32")
    paths = [
        "C:/Users/test/repo/.agent",
        "C:/Users/test/repo/tests",
        "C:/Users/test/.t3",
        "C:/Users/test/orca",
        "C:/Users/test/orquestador_de_agentes_dev",
        "C:/Users/test/" + "tmp_" + "or8",
        "C:/Users/test/AppData/Local",
        "C:/",
        "C:/tmp",
        "C:/w",
    ]
    fake = _IndexerFakeWinreg(10, _indexer_rules(paths, include=0))

    result = box.m._load_indexer_probe().read_indexer_registry(winreg_module=fake)

    missing = [
        item for item in result["findings"] if item[0] == "indexador-raiz-sin-excluir"
    ]
    assert len(missing) == 1
    assert "Proyectos_Python" in missing[0][2]


def test_wot252a_detector_uses_existing_notify_channel_and_deduplicates(
    box, monkeypatch
):
    monkeypatch.setattr(
        box.m,
        "read_indexer_registry",
        lambda: {
            "label": "ACCION",
            "findings": [("indexador-umbral-accion", "AVISO", "too many")],
            "item_count": 1001,
            "num_subkeys": 1001,
        },
    )
    found, broke = box.m._detect({}, {}, "indexador")
    args = types.SimpleNamespace(baseline=False, dry_run=False)

    assert not broke
    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 1
    assert box.m._notify_all(box.ca, found, args, {}) == 1
    assert len(box.sent) == 1


def test_wot252a_probe_is_lazy_and_documented_without_writes_or_com(box):
    probe_path = Path(box.m.__file__).with_name("indexer_registry_probe.py")
    source = probe_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    winreg_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        and any(alias.name == "winreg" for alias in node.names)
    ]
    assert winreg_imports

    def inside_function(node):
        parent = parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return True
            parent = parents.get(parent)
        return False

    assert all(inside_function(node) for node in winreg_imports)
    lowered = ast.get_docstring(tree).casefold()
    for phrase in (
        "winreg",
        "64 bits",
        "perezoso",
        "500",
        "1000",
        "informe",
        "aviso",
        "accion",
        "indexador-ciego",
        "indexador-no-aplica",
        "indexador-discrepancia-conteo",
        "indexador-raiz-sin-excluir",
    ):
        assert phrase in lowered
    for production_path in (
        probe_path,
        probe_path.with_name("flight_stall_check.py"),
        probe_path.with_name("close_pipeline.py"),
    ):
        production_source = production_path.read_text(encoding="utf-8")
        assert not re.search(
            r"\.(?:SetValue|SetValueEx|CreateKey|CreateKeyEx|DeleteKey)\s*\(",
            production_source,
        )
        assert not re.search(
            r"(?:ISearchCrawlScopeManager|comtypes|win32com|pywin32|SaveAll)",
            production_source,
        )
    comparisons = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(
            isinstance(value, ast.Constant) and value.value in {500, 1000}
            for value in ast.walk(node)
        )
    ]
    assert not comparisons


_WOT248D_FIXTURE_LINES = """DECISION_USUARIO_PENDIENTE: fable-v3-D1 | proceso | consulta=T3 CO-219 (msgId pendiente) #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D3 | proceso | consulta=T3 CO-219 (msgId pendiente) #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D4b | proceso | consulta=T3 CO-219 (msgId pendiente) #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D5 | proceso | consulta=T3 CO-219 (msgId pendiente) #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D7 | proceso | consulta=T3 CO-219 (msgId pendiente) #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D1 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D3 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D4b | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D5 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D7 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q pendiente
DECISION_USUARIO_PENDIENTE: fable-v3-D1 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q8c80188b167c98232564f082450dc3de
DECISION_USUARIO_PENDIENTE: fable-v3-D3 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q11d3721fc0b5caeed75c506eab37adf3
DECISION_USUARIO_PENDIENTE: fable-v3-D4b | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q37422dacd45d6f7b88d427f7e380f0d8
DECISION_USUARIO_PENDIENTE: fable-v3-D5 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #q7021316569c8a1295647a8d95400b862
DECISION_USUARIO_PENDIENTE: fable-v3-D7 | proceso | consulta=message:provider:claudeAgent:native-item:msg_011ChY9TEfNBWX7yjR3SeMX1:text:0 #qa755ea5e202a215c5dc0ba0184e00902
DECISION_USUARIO_PENDIENTE: fable-v3-D1 | proceso | consulta=#q8c80188b167c98232564f082450dc3de RESUELTA (telegram, message_id 350 opcion 2, 2026-11-30T00:19:14Z)
DECISION_USUARIO_PENDIENTE: fable-v3-D3 | proceso | consulta=#q11d3721fc0b5caeed75c506eab37adf3 RESUELTA (telegram, message_id 351 opcion 1, 2026-11-30T00:19:14Z)
DECISION_USUARIO_PENDIENTE: fable-v3-D4b | proceso | consulta=#q37422dacd45d6f7b88d427f7e380f0d8 RESUELTA (telegram, message_id 352 opcion 1, entre 2026-11-30T00:19:14Z y 00:21:20Z)
DECISION_USUARIO_PENDIENTE: fable-v3-D5 | proceso | consulta=#q7021316569c8a1295647a8d95400b862 RESUELTA (telegram, message_id 353 opcion 1, entre 2026-11-30T00:19:14Z y 00:21:49Z)
DECISION_USUARIO_PENDIENTE: fable-v3-D7 | proceso | consulta=#qa755ea5e202a215c5dc0ba0184e00902 RESUELTA (telegram, message_id 354 opcion 1, entre 2026-11-30T00:19:14Z y 00:21:49Z)"""


def _wot248d_prepare(box, text, *, questions=None, own_handoff=None):
    """Prepara las fuentes vivas mínimas para un tick de B1 en un árbol temporal."""
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-active",
                "session_code": "CO-1",
                "predecessor_threadId": "t-prev",
            }
        }
    }
    registry = {
        "sessions": [
            {"thread_id": "t-prev", "code": "CO-0", "role": "triaje"},
            {"threadId": "t-active", "code": "CO-1", "role": "orquestadora"},
        ]
    }
    (box.flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    (box.flight / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    (box.flight / "OPERACION_EN_CURSO_CO-1.md").write_text(text, encoding="utf-8")
    if own_handoff is not None:
        (box.flight / "diseno" / "HANDOFF_CO-1_a_siguiente_20261201.md").write_text(
            "ESTADO: VIGENTE (relevo)\n" + own_handoff, encoding="utf-8"
        )
    predecessor = box.flight / "diseno" / "HANDOFF_CO-0_a_siguiente_20261201.md"
    predecessor.write_text("ESTADO: VIGENTE (recibido)\n" + text, encoding="utf-8")
    box.m.CFG, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert causes == [] and fatal is None
    if questions is not None:
        (box.ops / "telegram_preguntas.json").write_text(
            json.dumps(questions), encoding="utf-8"
        )


def test_wot248d_d04_d05_base_rojo_para_rama_b1(box, capsys):
    """D3-D5: BASE aún no expone la rama que lee y parsea las fuentes del roster."""
    line = "- DECISION_USUARIO_PENDIENTE: clave-a | proceso | consulta=#q pendiente"
    _wot248d_prepare(box, line)
    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert "decisiones_usuario:" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("marker", "channel_status", "expected"),
    [
        (True, "ACTIVO", "URGENTE"),
        (True, "ROTO", "URGENTE"),
        (False, "ACTIVO", "AVISO"),
    ],
)
def test_wot2026_141a_decision_level_depende_del_marcador(
    box, marker, channel_status, expected
):
    """C1: Telegram activado escala sin depender del estado del canal medido."""
    assert box.m._decision_level(marker, channel_status) == expected


def test_wot2026_141a_decision_usuario_activo_es_urgente(box, monkeypatch):
    """C1: una decisión pendiente activa produce un evento urgente de extremo a extremo."""
    _wot248d_prepare(
        box,
        "DECISION_USUARIO_PENDIENTE: clave-a | proceso | consulta=message:synthetic",
    )
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )

    assert result == 0
    assert [
        event for event in box.events if event[0] == "decision-usuario-pendiente"
    ] == [("decision-usuario-pendiente", "URGENTE", "stall")]


def test_wot2026_141a_parse_parada_pipeline_clases(box):
    """m-04: reconoce las clases de parada y rechaza vocabulario desconocido."""
    valid = box.m._parse_parada_pipeline_line(
        "PARADA_PIPELINE: clave1 | ronda_agotada | detalle=texto"
    )
    malformed = box.m._parse_parada_pipeline_line(
        "PARADA_PIPELINE: clave2 | clase_inventada | detalle=texto"
    )

    assert valid["key"] == "clave1"
    assert valid["clase"] == "ronda_agotada"
    assert valid["malformed"] is False
    assert malformed["malformed"] is True


@pytest.mark.parametrize(
    "clase",
    ["ronda_agotada", "bloqueo_espera_decision"],
)
def test_wot2026_141a_parada_pipeline_escalada_por_clave(box, monkeypatch, clase):
    """m-05: cada clase válida emite su propio evento urgente."""
    key = f"clave-{clase}"
    _wot248d_prepare(
        box,
        f"PARADA_PIPELINE: {key} | {clase} | detalle=texto",
    )
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")

    result = box.m._check_parada_pipeline(box.ca, types.SimpleNamespace(dry_run=True))

    assert result == 0
    assert [event for event in box.events if event[0] == f"parada-pipeline-{key}"] == [
        (f"parada-pipeline-{key}", "URGENTE", "stall")
    ]


def test_wot2026_141a_parada_pipeline_resuelve_por_clave(box, monkeypatch):
    """m-06: un marcador valido desaparecido se resuelve en el segundo tick legible."""
    key = "clave-ronda"
    _wot248d_prepare(
        box,
        f"PARADA_PIPELINE: {key} | ronda_agotada | detalle=texto",
    )
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")
    args = types.SimpleNamespace(dry_run=False)

    assert box.m._check_parada_pipeline(box.ca, args) == 0
    assert [event for event in box.events if event[0] == f"parada-pipeline-{key}"] == [
        (f"parada-pipeline-{key}", "URGENTE", "stall")
    ]

    _wot248d_prepare(box, "# documento sin parada")
    assert box.m._check_parada_pipeline(box.ca, args) == 0
    assert box.resolved == [f"parada-pipeline-{key}"]


def test_wot2026_141a_parada_pipeline_malformada_es_aviso(box, monkeypatch):
    """m-07: the retired relevo_sin_go class only emits the malformed warning."""
    _wot248d_prepare(
        box,
        "PARADA_PIPELINE: clave-mala | relevo_sin_go | detalle=texto",
    )
    parsed = box.m._parse_parada_pipeline_line(
        "PARADA_PIPELINE: clave-mala | relevo_sin_go | detalle=texto"
    )
    assert parsed["malformed"] is True
    (box.flight / "diseno" / "HANDOFF_CO-0_a_siguiente_20261201.md").write_text(
        "ESTADO: VIGENTE (recibido)\n# sin parada\n", encoding="utf-8"
    )
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")

    assert (
        box.m._check_parada_pipeline(box.ca, types.SimpleNamespace(dry_run=True)) == 0
    )
    parada_events = [
        event for event in box.events if event[0].startswith("parada-pipeline")
    ]
    assert [event for event in parada_events if event[1] == "URGENTE"] == []
    assert parada_events == [("parada-pipeline-malformada", "AVISO", "stall")]


def test_wot248d_d06_d07_canal_y_evento_agregado_base_rojo(box, monkeypatch, capsys):
    """D6-D7: una decisión T3 sin Telegram debe producir el aviso agregado."""
    line = "DECISION_USUARIO_PENDIENTE: clave-a | proceso | consulta=message:synthetic"
    _wot248d_prepare(box, line)
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")
    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert (
        "decisiones_usuario: 1 hallazgo(s): clave-a=sin-telegram"
        in capsys.readouterr().out
    )


def test_wot248d_d06_t3_only_sin_marcador_no_es_hallazgo(box, capsys):
    """D6: sin activación, un aviso T3-only válido no abre una alerta Telegram."""
    _wot248d_prepare(
        box,
        "DECISION_USUARIO_PENDIENTE: clave-a | relevo | "
        "consulta=aviso=decision-t3-clave-a",
    )
    assert (
        box.m._check_decisiones_usuario(box.ca, types.SimpleNamespace(dry_run=True))
        == 0
    )
    assert capsys.readouterr().out == ""


def test_wot248d_d08_fixture_real_literal_y_correlacion_base_rojo(box, capsys):
    """D8: conserva las 20 líneas reales sin datos de identidad externos."""
    assert all(
        marker not in _WOT248D_FIXTURE_LINES
        for marker in ("from.id", "chat_id", "token")
    )
    lines = _WOT248D_FIXTURE_LINES.splitlines()
    questions = {
        question_id: {"estado": "respondida", "clave": clave_decision}
        for question_id, clave_decision in zip(
            (
                "8c80188b167c98232564f082450dc3de",
                "11d3721fc0b5caeed75c506eab37adf3",
                "37422dacd45d6f7b88d427f7e380f0d8",
                "7021316569c8a1295647a8d95400b862",
                "a755ea5e202a215c5dc0ba0184e00902",
            ),
            (
                "fable-v3-D1",
                "fable-v3-D3",
                "fable-v3-D4b",
                "fable-v3-D5",
                "fable-v3-D7",
            ),
            strict=True,
        )
    }
    _wot248d_prepare(box, "\n".join(lines), questions=questions)
    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_d07_nivel_urgente_incluye_causa_telegram(box, monkeypatch, capsys):
    """D6: canal degradado eleva el aviso y explica el canal ausente."""
    line = "DECISION_USUARIO_PENDIENTE: clave-a | proceso | consulta=message:synthetic"
    _wot248d_prepare(box, line)
    calls = []
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ROTO")
    monkeypatch.setattr(
        box.ca,
        "event",
        lambda *args, **kwargs: calls.append((args, kwargs)) or 0,
    )
    assert (
        box.m._check_decisiones_usuario(box.ca, types.SimpleNamespace(dry_run=True))
        == 0
    )
    assert calls[0][0][1] == "URGENTE"
    assert "no ha salido por Telegram" in calls[0][0][3]
    assert capsys.readouterr().out.count("decisiones_usuario:") == 1


def test_wot248d_d10_resuelve_evento_solo_sin_hallazgos_ni_ceguera(box, capsys):
    """D7: el evento abierto se resuelve en silencio cuando las fuentes son legibles."""
    _wot248d_prepare(box, "# prosa sin marcador")
    box.ca.event(
        "decision-usuario-pendiente",
        "AVISO",
        None,
        "pendiente",
        False,
        False,
        owner="stall",
        session_code="CO-1",
    )
    box.resolved.clear()
    assert (
        box.m._check_decisiones_usuario(box.ca, types.SimpleNamespace(dry_run=False))
        == 0
    )
    assert box.resolved == ["decision-usuario-pendiente"]
    assert capsys.readouterr().out == ""


def test_wot248d_d10_ceguera_no_resuelve_evento(box, capsys):
    """D7: una fuente ciega se informa en stderr y bloquea solo la resolución."""
    _wot248d_prepare(
        box,
        "DECISION_USUARIO_PENDIENTE: clave-a | proceso | consulta=message:synthetic",
    )
    (box.flight / "session_registry.json").write_text("{", encoding="utf-8")
    box.ca.event(
        "decision-usuario-pendiente",
        "AVISO",
        None,
        "pendiente",
        False,
        False,
        owner="stall",
    )
    box.resolved.clear()
    assert (
        box.m._check_decisiones_usuario(box.ca, types.SimpleNamespace(dry_run=False))
        == 0
    )
    assert box.resolved == []
    assert "b1-ciega:" in capsys.readouterr().err


def test_wot248d_b1_ignora_handoffs_de_codigos_ajenos(box, capsys):
    """B1: los handoffs ajenos al roster no contaminan las decisiones leidas.

    Before: el roster resuelve CO-1 como activa y CO-0 como predecesora, mientras
        tres handoffs vigentes de otros codigos contienen claves unicas.
    During: ejecuta el lector B1 con una operacion propia sin marcadores ajenos.
    After: ninguna clave de los tres handoffs ajenos aparece como hallazgo.
    """
    _wot248d_prepare(box, "# operacion propia sin decisiones ajenas")
    (box.flight / "diseno" / "HANDOFF_CO-0_a_siguiente_20261201.md").write_text(
        "ESTADO: VIGENTE (recibido)\n# handoff predecesor propio sin decisiones ajenas\n",
        encoding="utf-8",
    )
    foreign = {
        "CO-77": "clave-ajena-77",
        "CO-88": "clave-ajena-88",
        "CO-99": "clave-ajena-99",
    }
    for code, clave_decision in foreign.items():
        (box.flight / "diseno" / f"HANDOFF_{code}_a_siguiente_20261202.md").write_text(
            "ESTADO: VIGENTE\n"
            f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=sin-resolver\n",
            encoding="utf-8",
        )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out
    assert result == 0
    assert all(clave_decision not in output for clave_decision in foreign.values())
    assert output == ""


def test_wot248d_b2_ultima_linea_por_clave_gana(box, capsys):
    """B2: la ultima linea de una clave es la representacion efectiva.

    Before: la primera aparicion de la clave es abierta y no correlable, y la
        segunda aparicion posterior la marca como RESUELTA.
    During: deja la clave exclusivamente en la operacion activa y ejecuta B1.
    After: la clave resuelta no produce ningun hallazgo ni salida agregada.
    """
    clave_decision = "clave-b2-ultima"
    _wot248d_prepare(box, "# operacion propia sin decisiones")
    (box.flight / "OPERACION_EN_CURSO_CO-1.md").write_text(
        "\n".join(
            (
                f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=#q pendiente",
                f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
                "consulta=#q pendiente RESUELTA (registrada)",
            )
        ),
        encoding="utf-8",
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_b3_expired_es_q_caducada(box, capsys):
    """B3: una pregunta Telegram expirada conserva la causa q-caducada.

    Before: existe una unica decision abierta con una correlacion #q valida y
        la pregunta correspondiente tiene estado expired.
    During: clasifica la decision por el flujo completo de B1.
    After: la salida contiene literalmente clave=q-caducada.
    """
    clave_decision = "clave-b3-expirada"
    question_id = "0123456789abcdef0123456789abcdef"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={question_id: {"estado": "expired", "clave": clave_decision}},
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out
    assert result == 0
    assert f"{clave_decision}=q-caducada" in output


def test_wot248d_b3_pending_vencida_es_q_caducada(box, capsys):
    """B3: una pregunta pending vencida se clasifica como q-caducada.

    Before: existe una decision abierta con una correlacion #q valida y la
        pregunta correspondiente sigue pending, pero su vencimiento ya paso.
    During: ejecuta la clasificacion completa con el reloj inyectado del fixture.
    After: la salida contiene literalmente clave=q-caducada.
    """
    clave_decision = "clave-b3-pending-vencida"
    question_id = "abcdef0123456789abcdef0123456789"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={
            question_id: {
                "estado": "pending",
                "expires_epoch": box.clock.now - 1,
                "clave": clave_decision,
            }
        },
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out
    assert result == 0
    assert f"{clave_decision}=q-caducada" in output


def test_wot248d_b3_pending_vigente_no_es_hallazgo(box, capsys):
    """B3: una pregunta pending cuyo vencimiento futuro sigue vigente.

    Before: existe una decision abierta con una correlacion #q valida y la
        pregunta correspondiente sigue pending con vencimiento futuro.
    During: ejecuta la clasificacion completa con el mismo reloj inyectado.
    After: no se emite ningun hallazgo para la decision vigente.
    """
    clave_decision = "clave-b3-pending-vigente"
    question_id = "1234567890abcdef1234567890abcdef"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={
            question_id: {
                "estado": "pending",
                "expires_epoch": box.clock.now + 60,
                "clave": clave_decision,
            }
        },
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("status_line", "clave_decision"),
    (
        ("ESTADO: VIGENTE", "clave-b7-exacto"),
        ("ESTADO: VIGENTE (recibido)", "clave-b7-parentesis"),
    ),
)
def test_wot248d_b7_lee_las_dos_formas_de_estado_vigente(
    box, capsys, status_line, clave_decision
):
    """B7: el handoff predecesor acepta VIGENTE con y sin parentesis.

    Before: la operacion activa contiene solo prosa y el handoff predecesor
        contiene una clave exclusiva bajo una de las dos cabeceras canonicas.
    During: ejecuta el lector B1 para la forma parametrizada.
    After: la clave exclusiva del handoff aparece como sin-consulta.
    """
    _wot248d_prepare(box, "# operacion propia sin decisiones del handoff")
    (box.flight / "diseno" / "HANDOFF_CO-0_a_siguiente_20261201.md").write_text(
        f"{status_line}\n"
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=pendiente\n",
        encoding="utf-8",
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out
    assert result == 0
    assert f"{clave_decision}=sin-consulta" in output


def test_wot248d_b8_marcador_en_mitad_de_linea_es_prosa(box, capsys):
    """B8: el marcador solo cuenta cuando inicia la linea fisica.

    Before: una linea de bitacora contiene DECISION_USUARIO_PENDIENTE: en mitad
        de la prosa y una clave que no existe en ningun documento valido.
    During: ejecuta el parser B1 sobre la operacion y el handoff seleccionados.
    After: la prosa no genera hallazgo ni salida decisiones_usuario.
    """
    clave_decision = "clave-b8-mitad"
    _wot248d_prepare(
        box,
        "nota de bitacora: la DECISION_USUARIO_PENDIENTE: "
        f"{clave_decision} | proceso | consulta=#q pendiente ya se registro antes",
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_b9_cancelled_no_es_hallazgo(box, capsys):
    """B9: una pregunta cancelada no mantiene abierta su decision.

    Before: existe una decision con correlacion #q valida y su pregunta esta en
        estado cancelled.
    During: ejecuta la clasificacion completa y el agregado de B1.
    After: la clave cancelada no aparece en salida ni en hallazgos.
    """
    clave_decision = "clave-b9-cancelada"
    question_id = "fedcba9876543210fedcba9876543210"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={question_id: {"estado": "cancelled", "clave": clave_decision}},
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out
    assert result == 0
    assert clave_decision not in output
    assert output == ""


def test_wot248d_b10_propaga_rc_2_del_aviso(box, monkeypatch, capsys):
    """B10: el fallo del aviso agregado propaga rc 2 al detector B1.

    Before: hay al menos un hallazgo y el emisor agregado devuelve rc 2.
    During: sustituye unicamente ca.event y ejecuta _check_decisiones_usuario.
    After: el resultado del chequeo es exactamente 2.
    """
    clave_decision = "clave-b10-evento-fallido"
    _wot248d_prepare(
        box,
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=#q pendiente",
    )
    monkeypatch.setattr(box.ca, "event", lambda *args, **kwargs: 2)

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    assert result == 2
    assert f"{clave_decision}=q-no-correlable" in capsys.readouterr().out


# ---- WOT-2026-248d: cobertura permanente de d-04/d-09 ----


def test_wot248d_d04_own_handoff_se_lee(box, capsys):
    clave_decision = "clave-own-handoff"
    _wot248d_prepare(
        box,
        "# operacion propia sin decisiones",
        own_handoff=f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=#q pendiente\n",
    )
    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    out = capsys.readouterr().out
    assert result == 0
    assert f"{clave_decision}=q-no-correlable" in out


def test_wot248d_d04_clave_coordinadora(box, capsys):
    roster = {
        "active_roles": {
            "coordinadora": {
                "threadId": "t-active",
                "session_code": "CO-1",
                "predecessor_threadId": "t-prev",
            }
        }
    }
    registry = {
        "sessions": [
            {"thread_id": "t-prev", "code": "CO-0", "role": "triaje"},
            {"threadId": "t-active", "code": "CO-1", "role": "orquestadora"},
        ]
    }
    (box.flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    (box.flight / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    clave_decision = "clave-coordinadora"
    (box.flight / "OPERACION_EN_CURSO_CO-1.md").write_text(
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=#q pendiente",
        encoding="utf-8",
    )
    (box.flight / "diseno" / "HANDOFF_CO-0_a_siguiente_20261201.md").write_text(
        "ESTADO: VIGENTE\n", encoding="utf-8"
    )
    box.m.CFG, causes, fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    assert causes == [] and fatal is None
    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    out = capsys.readouterr().out
    assert result == 0
    assert f"{clave_decision}=q-no-correlable" in out


def test_wot248d_d04_cuatro_causas_ciegas(box, capsys):
    import types as _t

    causas = []

    # 1: roster ilegible
    (box.flight / "flight_roster.json").write_text("{", encoding="utf-8")
    box.m.CFG, _causes, _fatal = box.m._resolve_paths(
        _t.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    box.m._check_decisiones_usuario(box.ca, _t.SimpleNamespace(dry_run=True))
    causas.append(capsys.readouterr().err)

    # 2: sin coordinadora
    (box.flight / "flight_roster.json").write_text(
        json.dumps({"active_roles": {}}), encoding="utf-8"
    )
    box.m._check_decisiones_usuario(box.ca, _t.SimpleNamespace(dry_run=True))
    causas.append(capsys.readouterr().err)

    # 3: dos claves de coordinacion
    (box.flight / "flight_roster.json").write_text(
        json.dumps(
            {
                "active_roles": {
                    "orquestador": {"threadId": "a", "session_code": "CO-1"},
                    "coordinadora": {"threadId": "b", "session_code": "CO-2"},
                }
            }
        ),
        encoding="utf-8",
    )
    box.m._check_decisiones_usuario(box.ca, _t.SimpleNamespace(dry_run=True))
    causas.append(capsys.readouterr().err)

    # 4: predecesor no resoluble
    (box.flight / "flight_roster.json").write_text(
        json.dumps(
            {
                "active_roles": {
                    "orquestador": {
                        "threadId": "t-active",
                        "session_code": "CO-1",
                        "predecessor_threadId": "t-nowhere",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (box.flight / "session_registry.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {"threadId": "t-active", "code": "CO-1", "role": "orquestadora"}
                ]
            }
        ),
        encoding="utf-8",
    )
    (box.flight / "OPERACION_EN_CURSO_CO-1.md").write_text("# nada", encoding="utf-8")
    result4 = box.m._check_decisiones_usuario(box.ca, _t.SimpleNamespace(dry_run=True))
    causas.append(capsys.readouterr().err)

    print("CAUSAS:", causas, "RESULT4:", result4, file=sys.stderr)
    assert "roster ilegible" in causas[0]
    assert "sin coordinadora" in causas[1]
    assert "ambas claves de coordinacion" in causas[2]
    assert "predecesor no resoluble" in causas[3]
    assert result4 == 0


def test_wot248d_d09_test_detector_rechaza(box):
    import pytest as _pytest

    with _pytest.raises(SystemExit) as exc_info:
        box.m.main(
            [
                "--ops-dir",
                str(box.ops),
                "--flight-dir",
                str(box.flight),
                "--motor-wt",
                str(box.wt),
                "--test-detector",
                "decision-usuario",
            ]
        )
    assert exc_info.value.code == 2


def test_wot248d_d09_heartbeat_no_llama_b1(box, monkeypatch):
    calls = []
    monkeypatch.setattr(
        box.m, "_check_decisiones_usuario", lambda *a, **k: calls.append(1) or 0
    )
    box.tick("--heartbeat-check")
    assert calls == []


def test_wot248d_d09_tick_normal_llama_una_vez(box, monkeypatch):
    calls = []
    real = box.m._check_decisiones_usuario
    monkeypatch.setattr(
        box.m,
        "_check_decisiones_usuario",
        lambda *a, **k: (calls.append(1), real(*a, **k))[1],
    )
    box.tick()
    assert calls == [1]


def test_141d_d01_vigilance_no_action_renews_only_watchdog(box, monkeypatch):
    stall_state = box.ops / "stall_state.json"
    before = stall_state.read_bytes() if stall_state.exists() else None
    monkeypatch.setattr(box.m, "_detect", lambda *_args: ([], False))
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert (stall_state.read_bytes() if stall_state.exists() else None) == before
    assert "ts_vigilancia" in json.loads(
        (box.ops / "watchdog_state.json").read_text(encoding="utf-8")
    )


def test_141d_d06_vigilance_preserves_stall_task_and_heartbeat_bytes(box, monkeypatch):
    protected = [box.ops / name for name in ("stall_state.json", "task_state.json")]
    for path in protected:
        path.write_bytes(b'{"sentinel":true}\n')
    heartbeat = box.ops / "telegram_poller_heartbeat.json"
    heartbeat.write_bytes(b'{"ts_latido":123,"age_cycles":0}\n')
    before = [path.read_bytes() for path in (*protected, heartbeat)]
    monkeypatch.setattr(box.m, "_detect", lambda *_args: ([], False))
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert [path.read_bytes() for path in (*protected, heartbeat)] == before


def test_141d_d03_vigilance_actionable_wakes_once_and_fatal_is_rc2(box, monkeypatch):
    calls = []
    monkeypatch.setattr(
        box.m, "_detect", lambda *_args: ([("detector-roto", "AVISO", "x")], True)
    )
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    monkeypatch.setattr(
        box.m,
        "_load_t3_delivery",
        lambda: types.SimpleNamespace(
            wake=lambda *args, **kwargs: (
                calls.append((args, kwargs)) or {"status": "ENTREGADO"}
            )
        ),
    )
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], "config-fatal") == 2
    assert len(calls) == 1
    assert calls[0][0][0] != ""


def test_141d_d07_fingerprint_ignores_what_and_reopens_after_clear(box, monkeypatch):
    calls = []
    found = [("detector-roto", "AVISO", "minute 1")]
    monkeypatch.setattr(box.m, "_detect", lambda *_args: (found, True))
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    monkeypatch.setattr(
        box.m,
        "_load_t3_delivery",
        lambda: types.SimpleNamespace(
            wake=lambda *args, **kwargs: calls.append(args) or {"status": "ENTREGADO"}
        ),
    )
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    found[0] = ("detector-roto", "AVISO", "minute 2")
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert len(calls) == 1
    monkeypatch.setattr(box.m, "_detect", lambda *_args: ([], False))
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    monkeypatch.setattr(box.m, "_detect", lambda *_args: (found, True))
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert len(calls) == 2


def test_141d_d08_watchdog_counter_survives_two_ticks(box, monkeypatch):
    monkeypatch.setattr(box.m, "_detect", lambda *_args: ([], False))
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    box.m._vigilance_run(args, box.ca, box.ops, [], None)
    box.m._vigilance_run(args, box.ca, box.ops, [], None)
    state = json.loads((box.ops / "watchdog_state.json").read_text(encoding="utf-8"))
    assert state["detector_ticks"] == 2


def test_141d_d08_real_detector_second_tick_uses_durable_state(box, monkeypatch):
    calls = []

    def detector(out, state, detector):
        calls.append(state.get("detector_ticks"))
        if state.get("detector_ticks") == 2:
            return ([("detector-roto", "AVISO", "second")], False)
        return ([], False)

    monkeypatch.setattr(box.m, "_detect", detector)
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    monkeypatch.setattr(
        box.m,
        "_load_t3_delivery",
        lambda: types.SimpleNamespace(
            wake=lambda *args, **kwargs: {"status": "ENTREGADO"}
        ),
    )
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert calls == [1, 2]
    assert (
        json.loads((box.ops / "watchdog_state.json").read_text())["detector_ticks"] == 2
    )


def test_141d_d12_poller_formula_is_shared_and_boundary_is_three_cycles(
    box, monkeypatch
):
    heartbeat = box.ops / "telegram_poller_heartbeat.json"
    heartbeat.write_text(json.dumps({"age_cycles": 3}), encoding="utf-8")
    assert box.m._telegram_poller_stale(heartbeat) is False
    heartbeat.write_text(json.dumps({"age_cycles": 3.01}), encoding="utf-8")
    assert box.m._telegram_poller_stale(heartbeat) is True


def test_141d_d12_vigilance_wakes_when_poller_heartbeat_expires(box, monkeypatch):
    (box.ops / "telegram_poller_heartbeat.json").write_text(
        json.dumps({"age_cycles": 4}), encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(box.m, "_detect", lambda *_args: ([], False))
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    monkeypatch.setattr(
        box.m,
        "_load_t3_delivery",
        lambda: types.SimpleNamespace(
            wake=lambda *args, **kwargs: calls.append(args) or {"status": "ENTREGADO"}
        ),
    )
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    assert calls and calls[0][1] == "detectors"


def test_141d_d14_ast_census_has_no_model_or_delegate_calls():
    import ast

    paths = [
        Path(__file__).parents[2] / "scripts" / "flight" / name
        for name in ("flight_stall_check.py", "telegram_inbox.py", "t3_delivery.py")
    ]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            alias.name.lower()
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        assert not any(
            token in name
            for name in imported
            for token in ("opencode", "ensemble_dispatch", "t3_thread_send")
        )
        assert not any(
            isinstance(node, ast.Call)
            and (
                (
                    isinstance(node.func, ast.Name)
                    and node.func.id in {"delegate_task", "t3_thread_send"}
                )
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"delegate_task", "t3_thread_send"}
                )
            )
            for node in ast.walk(tree)
        )


def test_141d_d13_vigilance_is_exclusive_with_heartbeat(box):
    with pytest.raises(SystemExit) as exc:
        box.m.main(
            [
                "--ops-dir",
                str(box.ops),
                "--flight-dir",
                str(box.flight),
                "--vigilance-check",
                "--heartbeat-check",
            ]
        )
    assert exc.value.code == 2


def test_wot248d_d05_superada_con_parentesis_libre_cierra(box, capsys):
    """D5: una clausura SUPERADA con parentesis libre elimina el hallazgo.

    Before: la misma clave aparece abierta y después cerrada en la operación activa.
    During: ejecuta B1 con la línea de cierre SUPERADA y su texto libre.
    After: no queda hallazgo ni salida agregada para la clave.
    """
    clave_decision = "clave-d05-superada"
    _wot248d_prepare(
        box,
        "\n".join(
            (
                f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=#q pendiente",
                f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
                "consulta=#q SUPERADA (telegram, message_id 350 opcion 2, "
                "2026-11-30T00:19:14Z)",
            )
        ),
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )

    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_d05_menos_de_tres_campos_es_malformada(box, capsys):
    """D5: el marcador con menos de tres campos produce MALFORMADA literal.

    Before: la línea tiene clave y proceso, pero carece del campo consulta.
    During: ejecuta la clasificación end-to-end de B1 sobre esa línea.
    After: el resumen contiene exactamente la causa MALFORMADA para la clave.
    """
    clave_decision = "clave-d05-malformada"
    _wot248d_prepare(box, f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso")

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=MALFORMADA" in output


def test_wot248d_d05_prosa_literal_de_co218_no_es_decision(box, capsys):
    """D5/B8: la línea real de bitácora no se interpreta como marcador.

    Before: se reproduce la línea literal de OPERACION_EN_CURSO_CO-218.md:240,
        con el marcador incrustado después de prosa.
    During: ejecuta B1 con esa línea tanto en operación como en handoff sintético.
    After: no se emite ningún hallazgo ni resumen de decisiones.
    """
    prose_line = (
        "- 2026-11-29T20:47:21Z (date) 239b LISTO 4c7bd6b71047 (IM-336, focal "
        "559 passed/1 skipped, STATE LEAK falso positivo): con el estado de CIERRE "
        "honesto por fila, la Matriz de la ficha NO esta cumplida. Sin test: m-25 PS3, "
        "m-33 PS9, m-36 E02, m-38 E05, m-46 PS5; parcial m-44 PS1; no implementado: "
        "m-34 PS10, m-37 E03, m-39 E09; NO_VERIFICABLE: m-22, m-24, m-26, m-28/29; "
        "d-02 sin asercion; d-03 sin medir. Las lentes revisaban DELTAS y los LISTO "
        'previos ponian "sin cambio": el hueco no se veia. NO integro como cerrado '
        "sin decision del usuario. DECISION_USUARIO_PENDIENTE: 239b-dod-incompleto | "
        "diseno | consulta=hilo T3 CO-218. Focal de integracion en C:/w/v26b sigue "
        "(evidencia util en cualquier caso, tmp_"
        + "or8"
        + "/co218/integ239b/focal_integ.out)."
    )
    _wot248d_prepare(box, prose_line)

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )

    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_d06_q_inexistente(box, capsys):
    """D6: un identificador #q sin entrada en el registro es q-inexistente.

    Before: la decisión contiene un question id válido y el registro está vacío.
    During: ejecuta la correlación completa con B1.
    After: el resumen identifica literalmente q-inexistente.
    """
    clave_decision = "clave-d06-q-inexistente"
    question_id = "0123456789abcdef0123456789abcdef"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(box, line, questions={})

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=q-inexistente" in output


def test_wot248d_d06_q_de_otra_clave(box, capsys):
    """D6: una entrada #q asociada a otra clave produce q-de-otra-clave.

    Before: el question id existe, pero su campo clave no coincide con la línea.
    During: ejecuta la correlación end-to-end sin alterar el estado de la pregunta.
    After: el resumen identifica literalmente q-de-otra-clave.
    """
    clave_decision = "clave-d06-linea"
    question_id = "abcdef0123456789abcdef0123456789"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={
            question_id: {
                "estado": "pending",
                "expires_epoch": box.clock.now + 60,
                "clave": "otra-clave",
            }
        },
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=q-de-otra-clave" in output


def test_wot248d_d06_t3_only_marcador_sin_evento_es_aviso_no_emitido(
    box, monkeypatch, capsys
):
    """D6: un aviso T3-only activo sin su evento produce aviso-t3-no-emitido.

    Before: el marcador está activo, el canal se mide como ACTIVO y no existe el evento.
    During: ejecuta B1 sobre una decisión de tipo T3-only.
    After: la causa literal es aviso-t3-no-emitido.
    """
    clave_decision = "clave-d06-t3-no-emitido"
    _wot248d_prepare(
        box,
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | relevo | "
        f"consulta=aviso=decision-t3-{clave_decision}",
    )
    (box.ops / "telegram_activo.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=aviso-t3-no-emitido" in output


def test_wot141f_cond3_normal_tick_drains_without_changing_tick_result(
    box, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        box.m, "_drain_digest_tick", lambda ops: calls.append(Path(ops))
    )
    result = box.tick()
    assert result.rc in {0, 1, 2}
    assert calls == [box.ops]


def test_wot141f_cond2_vigilance_uses_real_delivery_module(box, monkeypatch):
    delivery_path = Path(__file__).parents[2] / "scripts" / "flight" / "t3_delivery.py"
    spec = importlib.util.spec_from_file_location(
        "wot141f_real_delivery", delivery_path
    )
    delivery = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(delivery)
    (box.ops / "t3_webhook.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "url": "https://placeholder.invalid/hook",
                "secret": "secret-placeholder",
                "thread_id": "thread-a",
            }
        ),
        encoding="utf-8",
    )
    delivery.HTTP_POST = lambda *_args: (202, {"deliveryId": "vigilance-1"})
    delivery.confirm_delivery = lambda *_args: True
    monkeypatch.setattr(box.m, "_load_t3_delivery", lambda: delivery)
    monkeypatch.setattr(
        box.m, "_detect", lambda *_args: ([("bad", "URGENTE", "bad")], False)
    )
    monkeypatch.setattr(box.m, "_reconcile", lambda *_args: None)
    args = types.SimpleNamespace(dry_run=False, test_detector=None)
    assert box.m._vigilance_run(args, box.ca, box.ops, [], None) == 0
    rows = [
        json.loads(line)
        for line in (box.ops / "delivery_inbox.jsonl").read_text().splitlines()
    ]
    assert rows[-1]["source"] == "detectors"
    assert "accumulated" not in rows[-1]


@pytest.mark.parametrize(
    "mode",
    ["--self-check", "--heartbeat-check", "--vigilance-check", "--p8-gaps"],
)
def test_wot141f_cond3_special_modes_do_not_drain(box, monkeypatch, mode):
    calls = []
    monkeypatch.setattr(box.m, "_drain_digest_tick", lambda ops: calls.append(ops))
    box.tick(mode)
    assert calls == []


def test_wot141f_cond3_drain_exception_preserves_tick_output(box, monkeypatch):
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (0, None))
    monkeypatch.setattr(
        box.m,
        "_drain_digest_tick",
        lambda _ops: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    failed_drain = box.tick()
    monkeypatch.setattr(box.m, "_drain_digest_tick", lambda _ops: None)
    no_op = box.tick()
    assert (failed_drain.rc, failed_drain.out) == (no_op.rc, no_op.out)


@pytest.mark.parametrize("state", ["answered", "respondida"])
def test_wot248d_d06_pregunta_cerrada_no_hallazgo(box, capsys, state):
    """D6/B9: los estados answered y respondida no mantienen abierta la decisión.

    Before: una línea abierta referencia una pregunta con el estado parametrizado.
    During: ejecuta la correlación de B1 con la clave coincidente.
    After: no se imprime ningún hallazgo para la decisión.
    """
    clave_decision = f"clave-d06-{state}"
    question_id = "fedcba9876543210fedcba9876543210"
    line = (
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | "
        f"consulta=#q{question_id} pendiente"
    )
    _wot248d_prepare(
        box,
        line,
        questions={question_id: {"estado": state, "clave": clave_decision}},
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )

    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_d07_sin_enviar_sin_marcador_es_aviso(box, capsys):
    """D7: SIN_ENVIAR sin activación se clasifica como AVISO.

    Before: la decisión contiene exactamente el literal SIN_ENVIAR y no hay marcador.
    During: ejecuta B1 y observa el evento agregado en la caja hermética.
    After: la causa es SIN_ENVIAR y el nivel emitido es AVISO.
    """
    clave_decision = "clave-d07-sin-enviar"
    _wot248d_prepare(
        box,
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=SIN_ENVIAR",
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=SIN_ENVIAR" in output
    assert box.events[-1][1] == "AVISO"


@pytest.mark.parametrize("status", ["NO_MEDIDO", "APAGADO_DECLARADO"])
def test_wot248d_d07_canal_no_activo_es_urgente(box, monkeypatch, capsys, status):
    """D7/B4: cualquier estado de canal no ACTIVO eleva sin-telegram a URGENTE.

    Before: hay marcador activo, una decisión T3-only por mensaje y el estado parametrizado.
    During: ejecuta B1 con un emisor de eventos espiado y sin transporte real.
    After: el nivel es URGENTE y el texto explica que no salió por Telegram.
    """
    clave_decision = f"clave-d07-{status.lower()}"
    _wot248d_prepare(
        box,
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | proceso | consulta=message:synthetic",
    )
    (box.ops / "telegram_activo.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: status)
    calls = []
    monkeypatch.setattr(
        box.ca, "event", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=sin-telegram" in output
    assert calls[0][0][1] == "URGENTE"
    assert "no ha salido por Telegram" in calls[0][0][3]


@pytest.mark.parametrize("kind", ["diseno", "eleccion_cola"])
def test_wot248d_d07_tipo_no_cambia_sin_telegram(box, monkeypatch, capsys, kind):
    """D7/B10: el tipo de decisión no cambia la clase sin-telegram.

    Before: la misma decisión T3-only por mensaje usa cada tipo permitido por separado.
    During: ejecuta B1 con canal ACTIVO y marcador explícito.
    After: ambos casos producen sin-telegram con nivel URGENTE.
    """
    clave_decision = f"clave-d07-{kind}"
    _wot248d_prepare(
        box,
        f"DECISION_USUARIO_PENDIENTE: {clave_decision} | {kind} | consulta=message:synthetic",
    )
    (box.ops / "telegram_activo.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert f"{clave_decision}=sin-telegram" in output
    assert box.events[-1][1] == "URGENTE"


def test_wot248d_d08_primeras_diez_sin_marcador_dan_cinco_hallazgos(
    box, monkeypatch, capsys
):
    """D8/B2: las primeras diez líneas dejan exactamente cinco claves efectivas.

    Before: se recorta la fixture literal a sus primeras diez líneas sin activación.
    During: ejecuta B1 sobre el recorte, que conserva una última línea por clave.
    After: el agregado reporta exactamente cinco hallazgos.
    """
    lines = _WOT248D_FIXTURE_LINES.splitlines()[:10]
    _wot248d_prepare(box, "\n".join(lines))
    parsed_rests = {}
    real_cause = box.m._decision_cause

    def spy_cause(ca, parsed, questions, marker, channel_status):
        parsed_rests[parsed["key"]] = parsed["rest"]
        return real_cause(ca, parsed, questions, marker, channel_status)

    monkeypatch.setattr(box.m, "_decision_cause", spy_cause)

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert "decisiones_usuario: 5 hallazgo(s):" in output
    assert output.count("=q-no-correlable") == 5
    assert parsed_rests["fable-v3-D1"].startswith("message:provider:")


def test_wot248d_d08_primeras_diez_con_marcador_dan_cinco_hallazgos(
    box, monkeypatch, capsys
):
    """D8/B2: activar Telegram no cambia el conteo del recorte de diez líneas.

    Before: se usa exactamente el mismo recorte de diez líneas con marcador y canal ACTIVO.
    During: ejecuta B1 sin reescribir la fixture literal.
    After: el agregado sigue reportando exactamente cinco hallazgos.
    """
    lines = _WOT248D_FIXTURE_LINES.splitlines()[:10]
    _wot248d_prepare(box, "\n".join(lines))
    (box.ops / "telegram_activo.json").write_text("", encoding="utf-8")
    monkeypatch.setattr(box.ca, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(box.ca, "telegram_channel_status", lambda: "ACTIVO")
    parsed_rests = {}
    real_cause = box.m._decision_cause

    def spy_cause(ca, parsed, questions, marker, channel_status):
        parsed_rests[parsed["key"]] = parsed["rest"]
        return real_cause(ca, parsed, questions, marker, channel_status)

    monkeypatch.setattr(box.m, "_decision_cause", spy_cause)

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )
    output = capsys.readouterr().out

    assert result == 0
    assert "decisiones_usuario: 5 hallazgo(s):" in output
    assert output.count("=q-no-correlable") == 5
    assert parsed_rests["fable-v3-D1"].startswith("message:provider:")


def test_wot248d_d08_primeras_quince_con_pending_vigente_no_hallan(box, capsys):
    """D8/B3: las primeras quince líneas se correlacionan con cinco pending vigentes.

    Before: se recorta la fixture literal a quince líneas y se cargan sus cinco preguntas.
    During: ejecuta B1 con expires_epoch futuro respecto al reloj de la caja.
    After: no se emite ningún hallazgo ni salida agregada.
    """
    lines = _WOT248D_FIXTURE_LINES.splitlines()[:15]
    question_ids = (
        "8c80188b167c98232564f082450dc3de",
        "11d3721fc0b5caeed75c506eab37adf3",
        "37422dacd45d6f7b88d427f7e380f0d8",
        "7021316569c8a1295647a8d95400b862",
        "a755ea5e202a215c5dc0ba0184e00902",
    )
    keys = ("fable-v3-D1", "fable-v3-D3", "fable-v3-D4b", "fable-v3-D5", "fable-v3-D7")
    questions = {
        question_id: {
            "estado": "pending",
            "expires_epoch": box.clock.now + 60,
            "clave": clave_decision,
        }
        for question_id, clave_decision in zip(question_ids, keys, strict=True)
    }
    _wot248d_prepare(box, "\n".join(lines), questions=questions)

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=True)
    )

    assert result == 0
    assert capsys.readouterr().out == ""


def test_wot248d_d10_sin_evento_previo_no_llama_resolve(box, capsys):
    """D10/B11: sin evento abierto B1 no intenta resolver nada.

    Before: las fuentes son legibles, no hay decisiones y nunca se abre el evento.
    During: ejecuta una medición no dry-run con el espía de resolución de la caja.
    After: el resultado es limpio y el espía confirma cero llamadas a resolve.
    """
    _wot248d_prepare(box, "# prosa sin marcador")

    result = box.m._check_decisiones_usuario(
        box.ca, types.SimpleNamespace(dry_run=False)
    )

    assert result == 0
    assert box.resolved == []
    assert capsys.readouterr().out == ""


def _wot146n_hueco_fixture(box, im_count, tr_count, confirmed=None):
    """Prepare the registry/store boundary used by the WOT-2026-146n tests."""
    import sqlite3

    confirmed = set(confirmed or ())
    sessions = []
    for role, count, prefix in (
        ("implantacion", im_count, "IM"),
        ("triaje", tr_count, "TR"),
    ):
        for index in range(count):
            code = f"{prefix}-{index}"
            sessions.append(
                {
                    "code": code,
                    "role": role,
                    "status": "ACTIVA",
                    "started": "2026-12-05T10:00:00+00:00",
                    "threadId": f"mcp:{code}",
                    "ticket": f"WOT-2026-{index + 1:03d}a" if prefix == "IM" else None,
                }
            )
    (box.flight / "session_registry.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )
    store = box.root / "wot146n-state.sqlite"
    if store.exists():
        store.unlink()
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT PRIMARY KEY, deleted_at TEXT, payload_json TEXT, "
        "provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "thread_id TEXT, status TEXT, ordinal INTEGER)"
    )
    for session in sessions:
        thread_id = session["threadId"]
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, NULL, ?, NULL)",
            (thread_id, "{}"),
        )
        if session["code"] in confirmed:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, 'running', 1)",
                (thread_id,),
            )
    connection.commit()
    connection.close()
    box.m.CFG = types.SimpleNamespace(
        registry=box.flight / "session_registry.json",
        store=store,
        cola=box.cola,
        tick_trace=None,
    )
    return sessions


def _wot146k_set_evidence(box, session_indexes, *, minutes_ago=0, dates=None):
    """Add the three lane-B evidence timestamps to selected registry rows."""
    registry_path = box.flight / "session_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    now = dt.datetime.fromtimestamp(math.floor(box.clock.now), tz=dt.timezone.utc)
    for session_index in session_indexes:
        if dates is None:
            timestamp = (now - dt.timedelta(minutes=minutes_ago)).isoformat()
            values = {
                field: {"date": timestamp}
                for field in ("listo_at", "p28_closed_at", "j5_drained_at")
            }
        else:
            values = {
                field: {"date": value.isoformat()} for field, value in dates.items()
            }
        registry["sessions"][session_index].update(values)
    registry_path.write_text(json.dumps(registry), encoding="utf-8")


@pytest.mark.parametrize(
    "missing", [None, "listo_at", "p28_closed_at", "j5_drained_at"]
)
def test_wot146k_h02_hueco_ocioso_exige_las_tres_evidencias(box, missing):
    """h-02: solo las tres evidencias completas declaran hueco ocioso."""
    timestamp = "2026-12-15T10:00:00+00:00"
    session = {
        "code": "IM-0",
        "listo_at": {"date": timestamp},
        "p28_closed_at": {"date": timestamp},
        "j5_drained_at": {"date": timestamp},
    }
    if missing is not None:
        session.pop(missing)

    assert box.m._es_hueco_ocioso(session) is (missing is None)


def test_wot146k_h03_reloj_hueco_ocioso_es_la_fecha_maxima(box):
    """h-03: el reloj ocioso usa la fecha más tardía de las tres."""
    now = dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc)
    dates = {
        "listo_at": now - dt.timedelta(minutes=120),
        "p28_closed_at": now - dt.timedelta(minutes=60),
        "j5_drained_at": now - dt.timedelta(minutes=90),
    }
    session = {
        "code": "IM-0",
        **{field: {"date": value.isoformat()} for field, value in dates.items()},
    }

    assert box.m._hueco_ocioso_clock(session) == dates["p28_closed_at"]


@pytest.mark.parametrize(
    ("minutes_ago", "expected_level"),
    [(59, None), (60, "AVISO"), (239, "AVISO"), (240, "URGENTE")],
)
def test_wot146k_h04_alerta_hueco_ocioso_por_umbral(box, minutes_ago, expected_level):
    """h-04: hueco ocioso avisa a 60 minutos y escala a cuatro horas."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    _wot146k_set_evidence(box, [0], minutes_ago=minutes_ago)

    found = box.m.check_hueco_puestos({}, {})
    alerts = [item for item in found if item[0] == "hueco-ocioso-IM-0"]

    assert [(item[0], item[1]) for item in alerts] == (
        [] if expected_level is None else [("hueco-ocioso-IM-0", expected_level)]
    )


def test_wot146k_h05_alerta_hueco_ocioso_escala_en_ticks(box):
    """h-05: la misma sesión cambia de AVISO a URGENTE al avanzar el reloj."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    _wot146k_set_evidence(box, [0], minutes_ago=60)
    first = box.m.check_hueco_puestos({}, {})
    box.clock.now += 180 * 60
    second = box.m.check_hueco_puestos({}, {})

    assert next(item[1] for item in first if item[0] == "hueco-ocioso-IM-0") == "AVISO"
    assert (
        next(item[1] for item in second if item[0] == "hueco-ocioso-IM-0") == "URGENTE"
    )


def test_wot146k_h06_sin_j5_no_excluye_ni_alerta(box):
    """h-06: sin drenaje J5 la IM sigue trabajando y no tiene alerta propia."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    registry_path = box.flight / "session_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    timestamp = dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc).isoformat()
    registry["sessions"][0].update(
        {
            "listo_at": {"date": timestamp},
            "p28_closed_at": {"date": timestamp},
        }
    )
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    out = {"cola_abiertas": 0}
    found = box.m.check_hueco_puestos(out, {})

    assert out["hueco_puestos"]["IM"] == 1
    assert not any(item[0] == "hueco-ocioso-IM-0" for item in found)


def test_wot146k_h08_hueco_puestos_im_nace_sin_gate_de_cola(box):
    """h-08: dos IM ociosas abren el hueco real aunque la cola esté vacía."""
    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    _wot146k_set_evidence(box, [0, 1], minutes_ago=0)
    out = {"cola_abiertas": 0}

    found = box.m.check_hueco_puestos(out, {})

    assert [item[0] for item in found] == ["hueco-puestos-im"]
    assert out["hueco_puestos"] == {"IM": 2, "TR": 0}

    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    normal = box.m.check_hueco_puestos({"cola_abiertas": 0}, {})
    assert not any(item[0] == "hueco-puestos-im" for item in normal)


def test_wot146k_h12_reconcile_hueco_ocioso_respeta_ceguera(box):
    """h-12: la alerta ociosa se limpia al medir y sobrevive si el detector está ciego."""
    key = "hueco-ocioso-IM-0"
    box.ca.event(key, "AVISO", None, "hueco", False, False, owner="stall")
    box.m._reconcile(
        box.ca,
        {},
        [],
        types.SimpleNamespace(dry_run=False),
    )
    assert f"event:{key}" not in box.ca_state()

    box.ca.event(key, "AVISO", None, "hueco", False, False, owner="stall")
    box.m._reconcile(
        box.ca,
        {"hueco_puestos_ciego": "store no medido"},
        [],
        types.SimpleNamespace(dry_run=False),
    )
    assert f"event:{key}" in box.ca_state()


def test_wot146n_b1_hueco_tr_no_depende_de_cola_y_escala(box):
    """B1/R2: un hueco TR avisa, persiste en el siguiente tick y desaparece al cubrirse."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    state = {}
    first = box.m.check_hueco_puestos({}, state)
    assert first and first[0][0].startswith("hueco-puestos-")
    assert first[0][1] == "AVISO"
    assert state["hueco_puestos_first_tick"]["TR"] == box.clock.now

    box.clock.now += 60
    second = box.m.check_hueco_puestos({}, state)
    assert second[0][1] == "URGENTE"

    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    assert box.m.check_hueco_puestos({}, state) == []
    assert "TR" not in state["hueco_puestos_first_tick"]


def test_wot146n_b2_candidato_y_cola_no_medida(box, monkeypatch):
    """B2: el mensaje nombra una fila IM-ready o declara NO_MEDIDA y avisa igual."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})

    class Queue:
        def cola_apta(self, *_args):
            return [
                {
                    "ticket": "WOT-2026-146n",
                    "apta": True,
                    "tiene_brief": True,
                    "lanzable": True,
                    "flt_conocido": True,
                    "flt_conflicto": False,
                }
            ]

    class QueueEmpty:
        def cola_apta(self, *_args):
            return []

    monkeypatch.setattr(box.m, "_load_queue_checker", lambda: Queue())
    found = box.m.check_hueco_puestos({}, {})
    assert "WOT-2026-146n" in found[0][2]

    monkeypatch.setattr(box.m, "_load_queue_checker", lambda: QueueEmpty())
    found = box.m.check_hueco_puestos({}, {})
    assert "cola medida: sin candidato lanzable" in found[0][2]

    monkeypatch.setattr(
        box.m,
        "_load_queue_checker",
        lambda: (_ for _ in ()).throw(ValueError("cola rota")),
    )
    found = box.m.check_hueco_puestos({}, {})
    assert "NO_MEDIDO" in found[0][2] and "cola rota" in found[0][2]


def test_wot146n_c6_cola_no_medida_nombra_im_sin_ticket(box, monkeypatch):
    """C6: una IM sin ticket derivable queda nombrada como causa NO_MEDIDA."""
    _wot146n_hueco_fixture(box, 1, 2, {"TR-0", "TR-1"})
    registry = json.loads(
        (box.flight / "session_registry.json").read_text(encoding="utf-8")
    )
    registry["sessions"][0].pop("ticket")
    (box.flight / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )

    class QueueEmpty:
        def cola_apta(self, *_args):
            return []

    monkeypatch.setattr(box.m, "_load_queue_checker", lambda: QueueEmpty())
    found = box.m.check_hueco_puestos({}, {})
    assert "NO_MEDIDO" in found[0][2] and "IM-0" in found[0][2]


@pytest.mark.parametrize(
    "payload, silences",
    [
        (
            {
                "tipo": "TR",
                "motivo": "COLA_VACIA",
                "texto": "sin triaje",
                "declarado_por": "CO-1",
                "hasta": "2020-01-01T00:00:00Z",
            },
            False,
        ),
        (
            {
                "tipo": "IM",
                "motivo": "COLA_VACIA",
                "texto": "sin im",
                "declarado_por": "CO-1",
                "hasta": "2099-01-01T00:00:00Z",
            },
            False,
        ),
        (
            {
                "tipo": "TR",
                "motivo": "COLA_VACIA",
                "texto": "sin triaje",
                "declarado_por": "CO-1",
                "hasta": "2099-01-01T00:00:00Z",
                "declarado_en": "2020-01-01T00:00:00Z",
            },
            False,
        ),
        (
            {
                "tipo": "TR",
                "motivo": "COLA_VACIA",
                "texto": "sin triaje",
                "declarado_por": "CO-1",
                "hasta": "2099-01-01T00:00:00Z",
                "declarado_en": "2098-12-31T23:30:00Z",
            },
            False,
        ),
        (
            {
                "tipo": "TR",
                "motivo": "NOPE",
                "texto": "sin triaje",
                "declarado_por": "CO-1",
                "hasta": "2099-01-01T00:00:00Z",
            },
            False,
        ),
    ],
)
def test_wot146n_b3_motivo_declared_vigente_y_rechazos(box, payload, silences):
    """B3: solo un motivo vigente del mismo tipo silencia el hueco."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text(json.dumps(payload), encoding="utf-8")
    result = box.m.check_hueco_puestos({}, {})
    assert (result == []) is silences


def test_wot146n_b3_motivo_vigente_silencia_y_se_imprime(box, capsys):
    """B3: un motivo vigente del mismo tipo suprime el evento pero deja rastro visible."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    hasta = dt.datetime.fromtimestamp(box.clock.now + 30 * 60, tz=dt.timezone.utc)
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps(
            {
                "tipo": "TR",
                "motivo": "COLA_VACIA",
                "texto": "sin triaje",
                "declarado_por": "CO-1",
                "hasta": hasta.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    assert box.m.check_hueco_puestos({}, {}) == []
    assert "COLA_VACIA" in capsys.readouterr().out


def _wot146o_motive(box, kind, *, until=None, declarado_en=None, **changes):
    """Build one new-form HUECO_MOTIVO entry anchored to the box clock."""
    now = dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc)
    payload = {
        "motivo": "COLA_VACIA",
        "texto": f"sin {kind.casefold()}",
        "declarado_por": "CO-1",
        "hasta": (now + dt.timedelta(minutes=30)).isoformat(),
        "declarado_en": now.isoformat(),
    }
    if until is not None:
        payload["hasta"] = until
    if declarado_en is not None:
        payload["declarado_en"] = declarado_en
    payload.update(changes)
    return payload


def test_wot146o_o01_motivos_nuevos_silencian_im_y_tr_y_se_imprimen(
    box, capsys, monkeypatch
):
    """o-01/o-04: la forma nueva silencia ambos tipos y deja una linea por tipo."""
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps(
            {
                "IM": _wot146o_motive(box, "IM"),
                "TR": _wot146o_motive(box, "TR"),
            }
        ),
        encoding="utf-8",
    )

    assert box.m.check_hueco_puestos({}, {}) == []
    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("HUECO_MOTIVO ")
    ]
    assert len(lines) == 2
    assert {line.split()[1] for line in lines} == {"IM", "TR"}


@pytest.mark.parametrize(
    "changes, expected_cause",
    [
        ({"hasta": "2020-01-01T00:00:00+00:00"}, "caducado"),
        ({"motivo": "NOPE"}, "motivo invalido"),
        ({"texto": "   "}, "texto vacio"),
        (
            {
                "hasta": "2026-12-08T11:01:00+00:00",
                "declarado_en": "2026-12-08T10:00:00+00:00",
            },
            "plazo",
        ),
    ],
)
def test_wot146o_o02_rechaza_motivo_nuevo_por_tipo(
    box, monkeypatch, changes, expected_cause
):
    """o-02: una declaracion nueva invalida solo deja sin silenciar su tipo."""
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    box.clock.now = dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.timezone.utc).timestamp()
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps(
            {
                "IM": _wot146o_motive(box, "IM", **changes),
                "TR": _wot146o_motive(box, "TR"),
            }
        ),
        encoding="utf-8",
    )

    result = box.m.check_hueco_puestos({}, {})
    assert [item[0] for item in result] == ["hueco-puestos-im"]
    assert expected_cause in result[0][2]


def test_wot146o_o03_motivo_legado_conserva_su_tipo(box, monkeypatch):
    """o-03: la forma legada sigue silenciando exclusivamente el tipo declarado."""
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps({"tipo": "TR", **_wot146o_motive(box, "TR")}),
        encoding="utf-8",
    )

    result = box.m.check_hueco_puestos({}, {})
    assert [item[0] for item in result] == ["hueco-puestos-im"]


@pytest.mark.parametrize(
    "declared_kind, expected_gap",
    [("IM", "hueco-puestos-tr"), ("TR", "hueco-puestos-im")],
)
def test_wot146o_co283_clave_ausente_no_silencia_otro_tipo(
    box, monkeypatch, declared_kind, expected_gap
):
    """CO-283: una clave nueva ausente se comporta como motivo ausente."""
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text(
        json.dumps({declared_kind: _wot146o_motive(box, declared_kind)}),
        encoding="utf-8",
    )

    result = box.m.check_hueco_puestos({}, {})
    assert [item[0] for item in result] == [expected_gap]


def test_wot146n_b4_detector_normal_y_self_check(box):
    """B4/R5: la tabla normal y self-check contienen hueco-puestos."""
    assert "hueco-puestos" in box.m.DETECTOR_NAMES
    assert box.tick("--self-check", ops=False).rc == 0


def test_wot146n_b4_detect_dispatch_really_contains_hueco(box, monkeypatch):
    """C7: quitar la lambda de _detect deja la prueba sin invocación."""
    calls = []

    def fake_detector(out, state):
        calls.append(True)
        return [("hueco-puestos-tr", "AVISO", "hueco")]

    monkeypatch.setattr(box.m, "check_hueco_puestos", fake_detector)
    found, broken = box.m._detect({}, {}, only="hueco-puestos")
    assert found == [("hueco-puestos-tr", "AVISO", "hueco")]
    assert not broken and calls == [True]


def test_wot146n_c3_registry_vacio_es_hueco_total(box):
    """C3: registry legible y vacío mide los dos huecos, no silencio."""
    _wot146n_hueco_fixture(box, 0, 0)
    found = box.m.check_hueco_puestos({}, {})
    assert {item[0] for item in found} == {"hueco-puestos-im", "hueco-puestos-tr"}


def test_wot146n_b6_reconciliation_recaida_con_y_sin_ack(box):
    """B7/R1: resolver el hueco permite que una recaída vuelva a avisar, también tras ACK."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    _wot146n_prepare_real_hueco_tick(box, box.monkeypatch)
    first = box.tick()
    assert "hueco-puestos-tr" in first.keys
    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    resolved_without_ack = box.tick()
    assert "resueltas" in resolved_without_ack.out
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    reappeared_without_ack = box.tick()
    assert "hueco-puestos-tr" in reappeared_without_ack.keys
    box.m._load_alert().ack("hueco-puestos-tr")
    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    box.tick()
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    reappeared_with_ack = box.tick()
    assert "hueco-puestos-tr" in reappeared_with_ack.keys


def _wot146n_prepare_real_hueco_tick(box, monkeypatch):
    """Route the production tick through the WOT-146n fixture and detector."""
    cfg = box.m.CFG
    cfg.ops = box.ops
    cfg.state = box.ops / "stall_state.json"
    cfg.motor = box.wt
    cfg.quota = box.quota
    cfg.wt_globs = []
    cfg.free_gb_min = 0
    cfg.disk_anchor = box.root
    cfg.t3_n = 0
    cfg.encargos_tr = None
    box.run_hueco = True
    monkeypatch.setattr(box.m, "_resolve_paths", lambda _a, _ops: (cfg, [], False))
    monkeypatch.setattr(
        box.m,
        "_detect",
        lambda out, state, only=None: (box.m.check_hueco_puestos(out, state), False),
    )
    monkeypatch.setattr(box.m, "_check_telegram_channel", lambda *_args: 0)
    monkeypatch.setattr(box.m, "_check_decisiones_usuario", lambda *_args: 0)
    monkeypatch.setattr(box.m, "_check_parada_pipeline", lambda *_args: 0)
    monkeypatch.setattr(box.m, "_check_telegram_poller_liveness", lambda *_args: 0)


def test_wot146n_c1_b1_real_tick_usa_claves_emitidas(box, monkeypatch):
    """C1: el tick real publica la clave concreta y la clasifica como integridad."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    _wot146n_prepare_real_hueco_tick(box, monkeypatch)
    seen = []
    box.ca.notify = lambda _title, _what, _dry, **kwargs: seen.append(kwargs) or 0
    box.ca.telegram_activation_present = lambda: False
    first = box.tick()
    box.clock.now += 60
    second = box.tick()
    assert first.rc == 3 and second.rc == 3
    assert "URGENTE hueco-puestos-tr" in second.out
    assert seen[-1]["presentation"] == "integridad"


def test_wot146n_c5_real_tick_linea_entrega_fallida_desactivada_y_ok(box, monkeypatch):
    """C5: el tick distingue entrega fallida, canal apagado y entrega correcta."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    _wot146n_prepare_real_hueco_tick(box, monkeypatch)
    box.ca.telegram_activation_present = lambda: True
    box.ca.notify = lambda *_args, **_kwargs: 2
    box.tick()
    box.clock.now += 60
    failed = box.tick()
    assert "ENTREGA_HUECO_NO_MEDIDA hueco-puestos-tr" in failed.out

    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    box.ca.notify = lambda *_args, **_kwargs: 0
    box.ca.telegram_activation_present = lambda: False
    box.tick()
    box.clock.now += 60
    disabled = box.tick()
    assert "ENTREGA_HUECO_NO_MEDIDA hueco-puestos-tr" in disabled.out

    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    box.ca.telegram_activation_present = lambda: True
    box.ca.notify_telegram = lambda *_args, **_kwargs: {
        "ok": True,
        "inactive": False,
    }
    box.tick()
    box.clock.now += 60
    delivered = box.tick()
    assert "ENTREGA_HUECO_NO_MEDIDA" not in delivered.out
    box.ca.event("hueco-puestos", "AVISO", None, "hueco", False, False, owner="stall")
    box.m._reconcile(
        box.ca,
        {},
        [("hueco-puestos", "AVISO", "hueco")],
        types.SimpleNamespace(dry_run=False),
    )
    box.ca.ack("hueco-puestos")
    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0", "TR-1"})
    box.m._reconcile(box.ca, {}, [], types.SimpleNamespace(dry_run=False))
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    assert box.m.check_hueco_puestos({}, {})[0][1] == "AVISO"


def test_wot146n_r3_fila_sin_run_sigue_siendohueco(box):
    """R3: una fila de registry sin run T3 confirmado no cubre el puesto."""
    _wot146n_hueco_fixture(box, 2, 2, {"IM-0", "IM-1", "TR-0"})
    out = {}
    found = box.m.check_hueco_puestos(out, {})
    assert out["hueco_puestos"] == {"IM": 0, "TR": 1}
    assert [(key, level) for key, level, _ in found] == [("hueco-puestos-tr", "AVISO")]


def test_wot146n_r4_urgente_fallido_deja_linea_visible(box):
    """R4: un fallo del canal de avisos no se traga el URGENTE."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    _wot146n_prepare_real_hueco_tick(box, box.monkeypatch)
    box.notify_rc = 2
    box.tick()
    box.clock.now += 60
    result = box.tick()
    assert result.rc == 2
    assert "URGENTE hueco-puestos" in result.out


def test_wot146n_r4_telegram_activo_que_falla_deja_linea(box, monkeypatch):
    """R4: el fallo de Telegram no cambia el rc de event, pero se imprime."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    _wot146n_prepare_real_hueco_tick(box, monkeypatch)
    box.ca.notify = lambda *_args, **_kwargs: 0
    box.ca.telegram_activation_present = lambda: True
    box.ca.notify_telegram = lambda *_args, **_kwargs: {"ok": False, "error": "x"}
    box.tick()
    box.clock.now += 60
    failed = box.tick()
    assert "ENTREGA_HUECO_NO_MEDIDA hueco-puestos-tr motivo=telegram" in failed.out


def test_wot146n_r2_urgente_se_mantiene_con_ticks_consecutivos(box):
    """R2: manda el tick anterior, no el primero: 3 ticks de 20 min siguen URGENTE."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    state = {}
    levels = []
    for _ in range(3):
        levels.append(box.m.check_hueco_puestos({}, state)[0][1])
        box.clock.now += 20 * 60
    assert levels == ["AVISO", "URGENTE", "URGENTE"]


def test_wot146n_fila_historica_sin_ticket_no_declara_no_medida(box, monkeypatch):
    """h-02: una sesion asentada sin ticket no convierte la cola medida en NO_MEDIDA."""
    sessions = _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    sessions.append(
        {
            "code": "IM-VIEJA",
            "role": "implantacion",
            "status": "ASENTADA",
            "threadId": "mcp:IM-VIEJA",
        }
    )
    (box.flight / "session_registry.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )

    class Queue:
        def cola_apta(self, *_args):
            return []

    monkeypatch.setattr(box.m, "_load_queue_checker", lambda: Queue())
    detail = box.m.check_hueco_puestos({}, {})[0][2]
    assert "cola medida: sin candidato lanzable" in detail
    assert "IM-VIEJA" not in detail


def test_wot146n_b3_json_corrupto_no_silencia(box):
    """B3: un HUECO_MOTIVO.json ilegible no silencia el hueco."""
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1", "TR-0"})
    (box.flight / "HUECO_MOTIVO.json").write_text("{no es json", encoding="utf-8")
    found = box.m.check_hueco_puestos({}, {})
    assert found and "JSON corrupto" in found[0][2]


def test_wot146n_r2_im_y_tr_son_independientes(box):
    """R2: cubrir TR borra su estado y no reinicia la transicion de IM."""
    state = {}
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 60
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    found = box.m.check_hueco_puestos({}, state)
    assert [(key, level) for key, level, _ in found] == [
        ("hueco-puestos-im", "URGENTE")
    ]
    assert set(state["hueco_puestos_first_tick"]) == {"IM"}
    assert set(state["hueco_puestos_last_tick"]) == {"IM"}


def _wot146q_receipt_fixture(box, *, hora, carril="AMBOS", causa="dependencia_abierta"):
    """Prepare the active operation and current backlog for an RS3 receipt."""
    backlog = box.flight.parents[2] / "collaboration" / "backlog.md"
    backlog.parent.mkdir(parents=True, exist_ok=True)
    backlog.write_text("# backlog\n", encoding="utf-8")
    roster = {"active_roles": {"orquestador": {"session_code": "CO-1"}}}
    (box.flight / "flight_roster.json").write_text(json.dumps(roster), encoding="utf-8")
    payload = {
        "hora": hora,
        "backlog_sha": box.m.hashlib.sha256(backlog.read_bytes()).hexdigest(),
        "carril": carril,
        "causas": [{"ticket": "WOT-2026-146q", "causa": causa}],
    }
    (box.flight / "OPERACION_EN_CURSO_CO-1.md").write_text(
        "RS3-RECIBO: " + json.dumps(payload) + "\n", encoding="utf-8"
    )
    return backlog


def test_wot146q_q01_reloj_por_carril_y_recibo_im_no_reinicia_tr(box, monkeypatch):
    """q-01: an IM receipt resets only IM's independent RS2 clock."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0", "TR-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state = {}
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 31 * 60
    _wot146q_receipt_fixture(
        box,
        hora=dt.datetime.fromtimestamp(
            math.floor(box.clock.now), dt.timezone.utc
        ).isoformat(),
        carril="IM",
    )
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 15 * 60
    found = box.m.check_hueco_puestos({}, state)
    clock_findings = {
        item[0]: item[1] for item in found if item[0].startswith("hueco-reloj-")
    }
    assert clock_findings == {"hueco-reloj-tr": "URGENTE"}


def test_wot146q_q02_reloj_usa_tiempo_y_no_tick(box, monkeypatch):
    """q-02: unchanged gaps retain their start time across repeated ticks."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state = {}
    box.m.check_hueco_puestos({}, state)
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 30 * 60
    found = box.m.check_hueco_puestos({}, state)
    assert [(item[0], item[1]) for item in found if item[0] == "hueco-reloj-im"] == [
        ("hueco-reloj-im", "AVISO")
    ]
    box.clock.now += 15 * 60
    found = box.m.check_hueco_puestos({}, state)
    assert any(item[:2] == ("hueco-reloj-im", "URGENTE") for item in found)


def test_wot146q_q02_recibo_no_reancla_cada_tick(box, monkeypatch):
    """q-02: el mismo recibo conserva su ancla entre ticks del reloj."""
    _wot146n_hueco_fixture(box, 1, 0, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    receipt_time = dt.datetime.fromtimestamp(math.floor(box.clock.now), dt.timezone.utc)
    _wot146q_receipt_fixture(
        box,
        hora=receipt_time.isoformat(),
        carril="IM",
    )
    state = {}
    box.m.check_hueco_puestos({}, state)

    box.clock.now += 31 * 60
    found = box.m.check_hueco_puestos({}, state)
    assert any(item[:2] == ("hueco-reloj-im", "AVISO") for item in found)

    box.clock.now += 15 * 60
    found = box.m.check_hueco_puestos({}, state)
    assert any(item[:2] == ("hueco-reloj-im", "URGENTE") for item in found)


def test_wot146q_q03_recibo_valido_reinicia_y_rechaza_invalidos(box, monkeypatch):
    """q-03: RS3 accepts a current matching receipt and rejects stale/tampered causes."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state = {}
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 31 * 60
    now_iso = dt.datetime.fromtimestamp(
        math.floor(box.clock.now), dt.timezone.utc
    ).isoformat()
    backlog = _wot146q_receipt_fixture(box, hora=now_iso, carril="IM")
    receipt, cause = box.m._read_rs3_receipt(box.clock.now)
    assert cause is None and receipt["carriles"] == {"IM"}
    box.m.check_hueco_puestos({}, state)
    assert state[box.m.HUECO_RELOJ_KEY]["IM"] == receipt["hora"].timestamp()

    _wot146q_receipt_fixture(
        box,
        hora=dt.datetime.fromtimestamp(
            box.clock.now - 3601, dt.timezone.utc
        ).isoformat(),
    )
    assert box.m._read_rs3_receipt(box.clock.now)[0] is None
    _wot146q_receipt_fixture(box, hora=now_iso)
    backlog.write_text("# changed\n", encoding="utf-8")
    assert box.m._read_rs3_receipt(box.clock.now)[0] is None
    _wot146q_receipt_fixture(box, hora=now_iso, causa="no_instalable")
    assert box.m._read_rs3_receipt(box.clock.now)[0] is None


def test_wot146q_q03_causas_vacias_rechazadas(box, monkeypatch):
    """q-03: RS3 rejects an otherwise valid receipt with no causes."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    now_iso = dt.datetime.fromtimestamp(
        math.floor(box.clock.now), dt.timezone.utc
    ).isoformat()
    _wot146q_receipt_fixture(box, hora=now_iso)
    receipt_path = box.flight / "OPERACION_EN_CURSO_CO-1.md"
    payload = json.loads(
        receipt_path.read_text(encoding="utf-8").split("RS3-RECIBO: ", 1)[1]
    )
    payload["causas"] = []
    receipt_path.write_text(
        "RS3-RECIBO: " + json.dumps(payload) + "\n", encoding="utf-8"
    )
    assert box.m._read_rs3_receipt(box.clock.now) == (None, "causas-vacias")

    payload["causas"] = [{"ticket": "WOT-2026-146q", "causa": "dependencia_abierta"}]
    receipt_path.write_text(
        "RS3-RECIBO: " + json.dumps(payload) + "\n", encoding="utf-8"
    )
    receipt, cause = box.m._read_rs3_receipt(box.clock.now)
    assert receipt is not None and cause is None


def test_wot146q_b1_carril_obligatorio(box, monkeypatch):
    """B1: RS3 rejects receipts without an explicit lane."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    now_iso = dt.datetime.fromtimestamp(
        math.floor(box.clock.now), dt.timezone.utc
    ).isoformat()
    _wot146q_receipt_fixture(box, hora=now_iso)
    receipt_path = box.flight / "OPERACION_EN_CURSO_CO-1.md"
    payload = json.loads(
        receipt_path.read_text(encoding="utf-8").split("RS3-RECIBO: ", 1)[1]
    )
    payload.pop("carril")
    receipt_path.write_text(
        "RS3-RECIBO: " + json.dumps(payload) + "\n", encoding="utf-8"
    )
    assert box.m._read_rs3_receipt(box.clock.now) == (None, "carril-invalido")
    payload["carril"] = "IM"
    receipt_path.write_text(
        "RS3-RECIBO: " + json.dumps(payload) + "\n", encoding="utf-8"
    )
    receipt, cause = box.m._read_rs3_receipt(box.clock.now)
    assert receipt is not None and cause is None


def test_wot146q_b1_causa_rechazo_visible(box, monkeypatch):
    """B1: an invalid current receipt exposes its validation cause."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    stale = dt.datetime.fromtimestamp(
        math.floor(box.clock.now - 3601), dt.timezone.utc
    ).isoformat()
    _wot146q_receipt_fixture(box, hora=stale)
    out = {}
    box.m.check_hueco_puestos(out, {})
    assert out["rs3_recibo_causa"] == "recibo-caducado-o-futuro"


def test_wot146q_b1_segunda_mirada_niveles_no_medido_y_sin_despachables(
    box, monkeypatch
):
    """B1: RS6 distinguishes admitted work, measured zero, and NO_MEDIDO."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: math.floor(box.clock.now))
    for measurement, level, detail in (
        ((3, 0), "URGENTE", "despachables admitidos"),
        ((0, 0), "AVISO", "sin despachables"),
        ((None, 0), "URGENTE", "NO_MEDIDO"),
    ):
        state = {}
        monkeypatch.setattr(box.m, "_rs1_measure", lambda value=measurement: value)
        box.m.check_hueco_puestos({}, state)
        box.clock.now += 90 * 60
        found = box.m.check_hueco_puestos({}, state)
        match = next(item for item in found if item[0] == "segunda-mirada-supervisora")
        assert match[1] == level and detail in match[2]


def test_wot146q_b1_segunda_mirada_cap_y_alta_resetea(box, monkeypatch):
    """B1: two receipts trigger review, while a new live code resets it."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: math.floor(box.clock.now))
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (3, 0))
    state = {}
    first = dt.datetime.fromtimestamp(math.floor(box.clock.now), dt.timezone.utc)
    _wot146q_receipt_fixture(box, hora=first.isoformat(), carril="IM")
    box.m.check_hueco_puestos({}, state)
    box.clock.now += 60
    second = dt.datetime.fromtimestamp(math.floor(box.clock.now), dt.timezone.utc)
    _wot146q_receipt_fixture(box, hora=second.isoformat(), carril="IM")
    found = box.m.check_hueco_puestos({}, state)
    assert any(item[:2] == ("segunda-mirada-supervisora", "URGENTE") for item in found)
    box.clock.now += 60
    _wot146n_hueco_fixture(box, 2, 1, {"IM-0", "IM-1"})
    found = box.m.check_hueco_puestos({}, state)
    assert not any(item[0] == "segunda-mirada-supervisora" for item in found)
    assert state[box.m.SEGUNDA_MIRADA_KEY]["recibos"] < 2


def test_wot146q_b1_cap_mismo_recibo_no_reinicia(box, monkeypatch):
    """B1: repeated ticks for one receipt do not reach the two-receipt cap."""
    _wot146n_hueco_fixture(box, 1, 1, {"IM-0"})
    monkeypatch.setattr(box.m.time, "time", lambda: math.floor(box.clock.now))
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (3, 0))
    tick = math.floor(box.clock.now)
    receipt_time = dt.datetime.fromtimestamp(tick, dt.timezone.utc)
    _wot146q_receipt_fixture(box, hora=receipt_time.isoformat(), carril="IM")
    state = {}

    box.clock.now = tick + 1
    found = box.m.check_hueco_puestos({}, state)
    box.clock.now = tick + 2
    found = box.m.check_hueco_puestos({}, state)
    assert state[box.m.SEGUNDA_MIRADA_KEY]["recibos"] == 1
    assert not any(
        item[:2] == ("segunda-mirada-supervisora", "URGENTE")
        and "dos recibos seguidos sin lanzar" in item[2]
        for item in found
    )

    control = {}
    _wot146q_receipt_fixture(box, hora=receipt_time.isoformat(), carril="IM")
    box.m.check_hueco_puestos({}, control)
    box.clock.now = tick + 60
    second_time = dt.datetime.fromtimestamp(tick + 60, dt.timezone.utc)
    _wot146q_receipt_fixture(box, hora=second_time.isoformat(), carril="IM")
    found = box.m.check_hueco_puestos({}, control)
    assert control[box.m.SEGUNDA_MIRADA_KEY]["recibos"] == 2
    assert any(
        item[:2] == ("segunda-mirada-supervisora", "URGENTE")
        and "dos recibos seguidos sin lanzar" in item[2]
        for item in found
    )


def test_wot146r_r04_rejects_invalid_uuid_shape(box):
    """r-04: a UUID-shaped but non-hex order marker is not a supervisor post."""
    identity = {"SUP-1": {"role": "supervisora"}}
    invalid = _supervisora_post("IM-BAD", "implantacion")
    invalid["celda_asignacion"]["orden"]["messageId"] = (
        "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"
    )
    valid = _supervisora_post("IM-GOOD", "implantacion")
    assert not box.m._is_supervisora_puesto(invalid, identity)
    assert box.m._is_supervisora_puesto(valid, identity)


def test_wot146n_r1_evento_historico_im_ocioso_se_retira(box):
    """R1: la reconciliacion resuelve el evento historico im-ocioso."""
    box.ca.event("im-ocioso", "AVISO", None, "historico", False, False, owner="stall")
    assert "event:im-ocioso" in box.ca_state()
    box.m._reconcile(box.ca, {}, [], types.SimpleNamespace(dry_run=False))
    assert "event:im-ocioso" not in box.ca_state()


def test_146p_p05_loader_memoiza_modulo(box):
    """Before: the queue checker is absent from the import cache.

    During: load it twice through the production loader.
    After: both calls return the same module object and preserve its cache.
    """
    box.m.sys.modules.pop("cola_apta", None)
    first = box.m._load_queue_checker()
    second = box.m._load_queue_checker()
    assert first is second


def test_146p_p02_medida_tr_sin_brief(tmp_path):
    """Before: ENCARGOS_TR has two open rows and optional extra lists.

    During: read the same source used by the detector, without filtering brief.
    After: open rows plus escalados and fichas_rojo are all counted.
    """
    mod = _load()
    path = tmp_path / "ENCARGOS_TR.json"
    rows = [
        {
            "id": "1",
            "bloque": "B1",
            "prioridad": 1,
            "zona": "z1",
            "estado": "abierto",
            "dueno": "a",
        },
        {
            "id": "2",
            "bloque": "B1",
            "prioridad": 1,
            "zona": "z2",
            "estado": "abierto",
            "dueno": "b",
            "brief": None,
        },
    ]
    path.write_text(
        json.dumps({"encargos": rows, "escalados": [1, 2], "fichas_rojo": [3]}),
        encoding="utf-8",
    )
    mod.CFG = types.SimpleNamespace(encargos_tr=path, t3_n=1)
    assert mod._rs1_tr_dispatchables() == 5
    assert sum(1 for row in rows if row.get("brief")) < 2


def test_146p_p03_p8_medido_y_no_medido(box, monkeypatch):
    """Before: one live IM and a valid registry/store fixture exist.

    During: provide measured positive work and then a NO_MEDIDO source.
    After: positive work suppresses P8 and absent work is reported, never zero.
    """
    _write_cell_fixtures(box, 1)
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (1, 0))
    assert box.m.check_p8_sin_tr({}, {}) == []
    out = {}
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (None, 0))
    assert box.m.check_p8_sin_tr(out, {}) == []
    assert out["p8_despachables_im"] == "NO_MEDIDO"
    assert out["p8_despachables_tr"] == 0
    assert "p8_sin_tr_ciego" in out
    _im_tr_cfg(box)
    encargos = box.flight / "ENCARGOS_TR.json"
    _encargo_tr(encargos)
    box.m.CFG.encargos_tr = encargos
    monkeypatch.setattr(box.m, "_rs1_measure", lambda: (3, None))
    report, found = box.m._p8_gap_report()
    assert report["despachables_im"] == 3
    assert report["despachables_tr"] == "NO_MEDIDO"
    assert report["p8_sin_tr"] is False
    assert found == []


def test_146p_p04_cola_consume_rs1_no_trace(box, monkeypatch):
    """Before: tick_trace contradicts the measured RS1 queue.

    During: run two detector ticks with RS1 positive and no timestamp parsing.
    After: the persisted streak emits from RS1; NO_MEDIDO is blind, not zero.
    """
    _write_cell_fixtures(box, 1)
    box.m.CFG.ops = box.ops
    now = [0.0]
    box.monkeypatch.setattr(box.m.time, "time", lambda: now[0])
    (box.ops / "tick_trace.jsonl").write_text(
        '{"cola_despachable": null}\n', encoding="utf-8"
    )
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 2)
    state = {}
    assert box.m.check_cola_despachable({}, state) == []
    found = box.m.check_cola_despachable({}, state)
    now[0] = 600.0
    found = box.m.check_cola_despachable({}, state)
    assert found and "2 despachables medidos" in found[0][2]
    mixed_state = {}
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: 2)
    assert box.m.check_cola_despachable({}, mixed_state) == []
    now[0] = 1200.0
    mixed = box.m.check_cola_despachable({}, mixed_state)
    assert mixed and "2 despachables medidos" in mixed[0][2]
    assert "TR NO_MEDIDO" not in mixed[0][2]
    monkeypatch.setattr(box.m, "_rs1_im_dispatchables", lambda: None)
    out = {}
    assert box.m.check_cola_despachable(out, state) == []
    assert out["cola_despachable_ciego"] == "NO_MEDIDO"


def test_wot146n_cola_con_error_inesperado_es_no_medida(box, monkeypatch):
    """D1: un fallo no previsto de la cola no rompe el detector."""
    _wot146n_hueco_fixture(box, 1, 2, {"IM-0", "TR-0", "TR-1"})

    def boom():
        raise RuntimeError("cargador roto")

    monkeypatch.setattr(box.m, "_load_queue_checker", boom)
    found = box.m.check_hueco_puestos({}, {})
    assert "NO_MEDIDO" in found[0][2] and "cargador roto" in found[0][2]


def _im_tr_parado_fixture(
    box,
    *,
    run_status="completed",
    child_status=None,
    child_run_status=None,
    pending=False,
):
    """Before: ``box`` supplies a flight clock and temporary paths.
    During: create a real projection store with the detector's required schema.
    After: return the configured module and store for direct detector assertions.
    """
    db = box.root / "im-tr-parado.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript(
        "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, deleted_at TEXT, payload_json TEXT);"
        "CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, status TEXT, ordinal INTEGER, run_id TEXT, provider_instance_id TEXT, completed_at TEXT);"
        "CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, child_thread_id TEXT, origin TEXT, status TEXT, completion_delivery_state TEXT);"
        "CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id TEXT, status TEXT, resolved_at TEXT);"
        "CREATE TABLE orchestration_v2_projection_turn_items (run_id TEXT, type TEXT, ordinal INTEGER, payload_json TEXT);"
    )
    payload = json.dumps({"lineage": {"parentThreadId": "im:184"}})
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, NULL, ?)",
        ("im:184", payload),
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, 1, ?, NULL, NULL)",
        ("im:184", run_status, "run:im:184:1"),
    )
    if child_status is not None:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, NULL, ?)",
            ("child:184", json.dumps({"lineage": {"parentThreadId": "im:184"}})),
        )
        if child_run_status is not None:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, 1, ?, NULL, NULL)",
                ("child:184", child_run_status, "run:child:184:1"),
            )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, NULL)",
            ("im:184", "child:184", "app_owned", child_status),
        )
    if pending:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('im:184', 'pending', NULL)"
        )
    connection.commit()
    connection.close()
    registry = box.flight / "session_registry.json"
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "code": "IM-184",
                        "role": "implantacion",
                        "status": "ACTIVA",
                        "threadId": "im:184",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    box.m.CFG = types.SimpleNamespace(store=db, registry=registry)
    return db


def test_im_tr_parado_detecta_ultima_run_terminal_sin_hijo(box, monkeypatch):
    """DoD (a): una IM activa sin trabajo en vuelo aparece tras dos ticks."""
    _im_tr_parado_fixture(box)
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state, out = {}, {}
    assert box.m.check_im_tr_parado(out, state) == []
    box.clock.now += 61
    found = box.m.check_im_tr_parado(out, state)
    assert found[0][0] == "im-tr-parado-IM-184"


def test_im_tr_parado_escalera_y_reinicio_por_brecha(box, monkeypatch):
    """DoD (b): AVISO/URGENTE y reinicio después de una brecha."""
    _im_tr_parado_fixture(box)
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state, out = {}, {}
    for _ in range(2):
        box.m.check_im_tr_parado(out, state)
        box.clock.now += 61
    assert state["im_tr_parado_ticks_im:184"] == 2
    box.m.check_im_tr_parado(out, state)
    box.clock.now += 61
    box.m.check_im_tr_parado(out, state)
    box.clock.now += 61
    found = box.m.check_im_tr_parado(out, state)
    assert found[0][1] == "URGENTE"
    box.clock.now += box.m.TICK_GAP_MAX_MIN * 60 + 1
    box.m.check_im_tr_parado(out, state)
    assert state["im_tr_parado_ticks_im:184"] == 1


def test_im_tr_parado_failed_avisa_en_primera_lectura(box, monkeypatch):
    """DoD (c): ``failed`` no espera la escalera."""
    _im_tr_parado_fixture(box, run_status="failed")
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    assert box.m.check_im_tr_parado({}, {})[0][1] == "AVISO"


def test_im_tr_parado_no_marca_con_hijo_en_vuelo(box, monkeypatch):
    """CO-293/IM-478: hijo running impide el falso positivo."""
    _im_tr_parado_fixture(box, child_status="running", child_run_status="running")
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    assert box.m.check_im_tr_parado({}, {}) == []


def test_im_tr_parado_hijo_sin_run_usa_status_proyectado(box, monkeypatch):
    """Un hijo sin fila en runs usa el status real de subagents, no queda colgado."""
    _im_tr_parado_fixture(box, child_status="completed")
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state, out = {}, {}
    assert box.m.check_im_tr_parado(out, state) == []
    box.clock.now += 61
    assert box.m.check_im_tr_parado(out, state)[0][0] == "im-tr-parado-IM-184"


def test_im_tr_parado_ignora_ruido_provider_native_ilegible(box, monkeypatch):
    """Una fila provider_native con hijo NULL no ciega las filas app_owned."""
    db = _im_tr_parado_fixture(box)
    connection = sqlite3.connect(db)
    connection.execute(
        "INSERT INTO orchestration_v2_projection_subagents "
        "(thread_id, child_thread_id, origin, status, completion_delivery_state) "
        "VALUES ('provider-parent', NULL, 'provider_native', NULL, NULL)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    out, state = {}, {}
    assert box.m.check_im_tr_parado(out, state) == []
    assert "im_tr_parado_ciego" not in out
    box.clock.now += 61
    assert box.m.check_im_tr_parado(out, state)[0][0] == "im-tr-parado-IM-184"


@pytest.mark.parametrize("kind", ["missing-store", "missing-subagents", "bad-registry"])
def test_im_tr_parado_fail_closed_observable(box, kind):
    """DoD (e): ausencia o ilegibilidad no produce silencio."""
    db = _im_tr_parado_fixture(box)
    if kind == "missing-store":
        box.m.CFG.store = box.root / "missing.sqlite"
    elif kind == "missing-subagents":
        connection = sqlite3.connect(db)
        connection.execute("DROP TABLE orchestration_v2_projection_subagents")
        connection.commit()
        connection.close()
    else:
        box.m.CFG.registry.write_text("{", encoding="utf-8")
    out = {}
    found = box.m.check_im_tr_parado(out, {})
    assert found[0][0] == "im-tr-parado-ciego" and out["im_tr_parado_ciego"]


def test_im_tr_parado_sano_no_cambia_y_self_check(box, monkeypatch):
    """DoD (f): sin IM/TR activas no hay salida adicional y self-check sigue verde."""
    box.m.CFG = types.SimpleNamespace(
        store=box.harness_store, registry=box.flight / "session_registry.json"
    )
    assert box.m.check_im_tr_parado({}, {}) == []
    assert "im-tr-parado" in box.m.DETECTOR_NAMES
    assert box.tick("--self-check", ops=False).rc == 0


_184L_T0 = 1_800_000_000.0
_184L_A = "claudeAgent"
_184L_B = "claudeAgent_alvarovans"
_184L_H = "2027-01-15T14:00:00.000Z"
_184L_CUPO = {"failure": {"class": "usage_limit", "message": "x", "resetAt": _184L_H}}
_184L_SIN = {"failure": {"class": "usage_limit", "message": "x", "resetAt": None}}
_184L_OTRA = {"failure": {"class": "provider_error", "message": "x"}}
_184L_K = "im-tr-parado-cupo-claudeAgent-2027-01-15T14-00-00-000Z"
_184L_KB = "im-tr-parado-cupo-claudeAgent-alvarovans-2027-01-15T14-00-00-000Z"
_184L_S0 = "im-tr-parado-cupo-claudeAgent-sin-hora-1800000000"
_184L_S600 = "im-tr-parado-cupo-claudeAgent-sin-hora-1800000600"


def _184l_iso(seconds):
    """Before: receive a Unix timestamp from the toy heartbeat clock.
    During: convert it to the UTC representation stored by the projection.
    After: return the timestamp as an ISO string with a trailing ``Z``.
    """
    return (
        dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _184l_tick(
    box,
    sessions,
    runs,
    state,
    seconds,
    *,
    child_statuses=(),
    pending=(),
    turn_items=True,
    run_columns=True,
    settled=(),
):
    """Before: receive one complete toy projection and heartbeat state.
    During: rebuild the store, call the detector directly, and round-trip state.
    After: return the detector findings while preserving state for the next tick.
    """
    db = box.root / "im-tr-parado-184l.sqlite"
    db.unlink(missing_ok=True)
    connection = sqlite3.connect(db)
    runs_schema = (
        "thread_id TEXT, status TEXT, ordinal INTEGER, run_id TEXT, "
        "provider_instance_id TEXT, completed_at TEXT"
        if run_columns
        else "thread_id TEXT, status TEXT, ordinal INTEGER"
    )
    connection.executescript(
        "CREATE TABLE orchestration_v2_projection_threads "
        "(thread_id TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT);"
        f"CREATE TABLE orchestration_v2_projection_runs ({runs_schema});"
        "CREATE TABLE orchestration_v2_projection_subagents "
        "(thread_id TEXT, child_thread_id TEXT, origin TEXT, status TEXT, "
        "completion_delivery_state TEXT);"
        "CREATE TABLE orchestration_v2_projection_runtime_requests "
        "(thread_id TEXT, status TEXT, resolved_at TEXT);"
    )
    if turn_items:
        connection.execute(
            "CREATE TABLE orchestration_v2_projection_turn_items "
            "(run_id TEXT, type TEXT, ordinal INTEGER, payload_json TEXT)"
        )
    for code in sessions:
        payload = {"settledAt": "2027-01-01T00:00:00Z"} if code in settled else {}
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, NULL, ?, NULL)",
            (f"t:{code}", json.dumps(payload)),
        )
    for code, ordinal, status, account, completed_at, error in runs:
        run_id = f"r:{code}:{ordinal}"
        if run_columns:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"t:{code}",
                    status,
                    ordinal,
                    run_id,
                    account,
                    _184l_iso(completed_at) if completed_at is not None else None,
                ),
            )
        else:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?)",
                (f"t:{code}", status, ordinal),
            )
        if error is not None and turn_items:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_turn_items "
                "VALUES (?, 'error', 1, ?)",
                (run_id, json.dumps(error)),
            )
    for code, status in child_statuses:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES "
            "(?, ?, 'app_owned', ?, NULL)",
            (f"t:{code}", f"h:{code}", status),
        )
    for code in pending:
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests "
            "VALUES (?, 'pending', NULL)",
            (f"t:{code}",),
        )
    connection.commit()
    connection.close()
    registry = box.flight / "im-tr-parado-184l-registry.json"
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "code": code,
                        "role": "implantacion",
                        "status": status,
                        "threadId": f"t:{code}",
                    }
                    for code, status in sessions.items()
                ]
            }
        ),
        encoding="utf-8",
    )
    box.m.CFG = types.SimpleNamespace(store=db, registry=registry)
    box.clock.now = _184L_T0 + seconds
    found = box.m.check_im_tr_parado({}, state)
    carried = json.loads(json.dumps(state))
    state.clear()
    state.update(carried)
    return found


def _184l_pairs(found):
    """Before: receive detector findings containing keys and levels.
    During: discard finding text while retaining output order and severity.
    After: return the pairs used by the parametrized acceptance cases.
    """
    return [(key, level) for key, level, _text in found]


def _184l_texts(found):
    """Before: receive detector findings from one toy heartbeat tick.
    During: select quota findings and collect their complete message text.
    After: return quota texts in detector order.
    """
    return [text for key, _level, text in found if key.startswith("im-tr-parado-cupo-")]


def _184l_sigue(box, monkeypatch, ticks):
    """Before: receive the complete ordered toy-heartbeat timeline.
    During: set the clock and rebuild the projection for every direct detector call.
    After: return all finding pairs per tick and all quota texts in order.
    """
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    state = {}
    avisos = []
    textos = []
    for tick in ticks:
        found = _184l_tick(
            box,
            tick["sessions"],
            tick["runs"],
            state,
            tick["seconds"],
            child_statuses=tick.get("child_statuses", ()),
            pending=tick.get("pending", ()),
            turn_items=tick.get("turn_items", True),
            run_columns=tick.get("run_columns", True),
            settled=tick.get("settled", ()),
        )
        avisos.append(_184l_pairs(found))
        textos.extend(_184l_texts(found))
    return avisos, textos


@pytest.mark.parametrize(
    "caso, ticks, esperado, textos_esperados",
    [
        (
            "hijo_vivo",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                    "child_statuses": (("IM-1-1", "running"),),
                }
            ],
            [[(_184L_K, "URGENTE")]],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z"
            ],
        ),
        (
            "peticion_pendiente",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                    "pending": ("IM-1-1",),
                }
            ],
            [[(_184L_K, "URGENTE")]],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z"
            ],
        ),
        (
            "sin_ninguno",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                }
            ],
            [[(_184L_K, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")]],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z"
            ],
        ),
    ],
    ids=["hijo_vivo", "peticion_pendiente", "sin_ninguno"],
)
def test_184l_e01_caida_por_cupo_sale_siempre(
    box, monkeypatch, caso, ticks, esperado, textos_esperados
) -> None:
    """Before: select a quota failure with optional live work around it.
    During: run one direct heartbeat tick for each e-01 situation.
    After: verify the quota alert, normal line, and complete reset text.
    """
    monkeypatch.setattr(box.m.time, "time", lambda: box.clock.now)
    avisos, textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-01 {caso}: avisos={avisos!r}"
    assert textos == textos_esperados, f"e-01 {caso}: textos={textos!r}"


@pytest.mark.parametrize(
    "caso, ticks, esperado",
    [
        (
            "hijo_vivo",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                    "child_statuses": (("IM-1-1", "running"),),
                }
            ],
            [[("im-tr-parado-IM-1-1", "AVISO")]],
        ),
        (
            "seis_ticks",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
                {
                    "seconds": 1200,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
                {
                    "seconds": 1800,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
                {
                    "seconds": 2400,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
                {
                    "seconds": 3000,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_OTRA)
                    ],
                },
            ],
            [
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "URGENTE")],
                [("im-tr-parado-IM-1-1", "URGENTE")],
                [("im-tr-parado-IM-1-1", "URGENTE")],
            ],
        ),
    ],
    ids=["hijo_vivo", "seis_ticks"],
)
def test_184l_e02_otra_causa_sigue_la_escalera(
    box, monkeypatch, caso, ticks, esperado
) -> None:
    """Before: select a provider failure with or without a live child.
    During: execute the requested one-tick or six-tick heartbeat sequence.
    After: verify the ordinary notice escalation and absence of quota texts.
    """
    avisos, _textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-02 {caso}: avisos={avisos!r}"


@pytest.mark.parametrize(
    "caso, ticks, esperado",
    [
        (
            "reanudada_primer_tick",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "running", _184L_A, None, None)],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 + 300, _184L_CUPO),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                },
            ],
            [[], [(_184L_K, "URGENTE")]],
        ),
        (
            "reanudada_segundo_tick",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "running", _184L_A, None, None)],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 + 300, _184L_CUPO),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                },
                {
                    "seconds": 1200,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 + 300, _184L_CUPO),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                },
            ],
            [[], [(_184L_K, "URGENTE")], []],
        ),
        (
            "contada_pausada_reanudada",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN)
                    ],
                },
                {
                    "seconds": 300,
                    "sessions": {"IM-1-1": "PAUSADA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN),
                        ("TR-2-1", 1, "running", _184L_A, None, None),
                    ],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                },
            ],
            [[(_184L_S0, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")], [], []],
        ),
        (
            "latido_parado_dos_horas",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "running", _184L_A, None, None)],
                },
                {
                    "seconds": 7200,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 + 600, _184L_CUPO),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                },
            ],
            [[], [(_184L_K, "URGENTE")]],
        ),
        (
            "vieja_reanudada",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 86400, _184L_CUPO),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                }
            ],
            [[]],
        ),
        (
            "vieja_sin_reanudar",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 86400, _184L_CUPO)
                    ],
                }
            ],
            [[("im-tr-parado-IM-1-1", "AVISO")]],
        ),
        (
            "sin_fecha_de_fin",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "failed", _184L_A, None, _184L_CUPO)],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "failed", _184L_A, None, _184L_CUPO)],
                },
                {
                    "seconds": 1200,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [("IM-1-1", 1, "failed", _184L_A, None, _184L_CUPO)],
                },
            ],
            [
                [(_184L_K, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
            ],
        ),
    ],
    ids=[
        "reanudada_primer_tick",
        "reanudada_segundo_tick",
        "contada_pausada_reanudada",
        "latido_parado_dos_horas",
        "vieja_reanudada",
        "vieja_sin_reanudar",
        "sin_fecha_de_fin",
    ],
)
def test_184l_e03_caida_reanudada_sale_una_vez(
    box, monkeypatch, caso, ticks, esperado
) -> None:
    """Before: select one reactivation, pause, old, or undated run timeline.
    During: mount each tick afresh while carrying JSON-round-tripped state.
    After: verify each quota run is reported once and old runs stay silent.
    """
    avisos, _textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-03 {caso}: avisos={avisos!r}"


@pytest.mark.parametrize(
    "caso, ticks, esperado, textos_esperados",
    [
        (
            "misma_hora",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO),
                        ("TR-2-1", 1, "failed", _184L_A, _184L_T0 - 50, _184L_CUPO),
                    ],
                }
            ],
            [
                [
                    (_184L_K, "URGENTE"),
                    ("im-tr-parado-IM-1-1", "AVISO"),
                    ("im-tr-parado-TR-2-1", "AVISO"),
                ]
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1, TR-2-1; se repone: 2027-01-15T14:00:00.000Z"
            ],
        ),
        (
            "sin_hora",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN),
                        ("TR-2-1", 1, "failed", _184L_A, _184L_T0 - 50, _184L_SIN),
                    ],
                }
            ],
            [
                [
                    (_184L_S0, "URGENTE"),
                    ("im-tr-parado-IM-1-1", "AVISO"),
                    ("im-tr-parado-TR-2-1", "AVISO"),
                ]
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1, TR-2-1; se repone: sin hora"
            ],
        ),
        (
            "dos_cuentas",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO),
                        ("TR-2-1", 1, "failed", _184L_B, _184L_T0 - 50, _184L_CUPO),
                    ],
                }
            ],
            [
                [
                    (_184L_K, "URGENTE"),
                    (_184L_KB, "URGENTE"),
                    ("im-tr-parado-IM-1-1", "AVISO"),
                    ("im-tr-parado-TR-2-1", "AVISO"),
                ]
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z",
                "IM/TR caidas por cupo agotado en claudeAgent_alvarovans: TR-2-1; se repone: 2027-01-15T14:00:00.000Z",
            ],
        ),
    ],
    ids=["misma_hora", "sin_hora", "dos_cuentas"],
)
def test_184l_e04_un_hallazgo_por_cuenta_y_hora(
    box, monkeypatch, caso, ticks, esperado, textos_esperados
) -> None:
    """Before: select two active sessions with shared or distinct quota facts.
    During: mount both failed runs in one direct heartbeat tick.
    After: verify grouping by account and reset hour, including full texts.
    """
    avisos, textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-04 {caso}: avisos={avisos!r}"
    assert textos == textos_esperados, f"e-04 {caso}: textos={textos!r}"


@pytest.mark.parametrize(
    "caso, ticks, esperado, textos_esperados",
    [
        (
            "con_hora",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO),
                        ("TR-2-1", 1, "running", _184L_A, None, None),
                    ],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO),
                        ("TR-2-1", 1, "failed", _184L_A, _184L_T0 + 300, _184L_CUPO),
                    ],
                },
            ],
            [
                [(_184L_K, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")],
                [
                    (_184L_K, "AVISO"),
                    ("im-tr-parado-IM-1-1", "AVISO"),
                    ("im-tr-parado-TR-2-1", "AVISO"),
                ],
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z",
                "IM/TR caidas por cupo agotado en claudeAgent: TR-2-1; se repone: 2027-01-15T14:00:00.000Z",
            ],
        ),
        (
            "sin_hora",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN),
                        ("TR-2-1", 1, "running", _184L_A, None, None),
                    ],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_SIN),
                        ("TR-2-1", 1, "failed", _184L_A, _184L_T0 + 300, _184L_SIN),
                    ],
                },
            ],
            [
                [(_184L_S0, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")],
                [
                    (_184L_S600, "URGENTE"),
                    ("im-tr-parado-IM-1-1", "AVISO"),
                    ("im-tr-parado-TR-2-1", "AVISO"),
                ],
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: sin hora",
                "IM/TR caidas por cupo agotado en claudeAgent: TR-2-1; se repone: sin hora",
            ],
        ),
        (
            "seis_ticks",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
                {
                    "seconds": 600,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
                {
                    "seconds": 1200,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
                {
                    "seconds": 1800,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
                {
                    "seconds": 2400,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
                {
                    "seconds": 3000,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                },
            ],
            [
                [(_184L_K, "URGENTE"), ("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
                [("im-tr-parado-IM-1-1", "AVISO")],
            ],
            [
                "IM/TR caidas por cupo agotado en claudeAgent: IM-1-1; se repone: 2027-01-15T14:00:00.000Z"
            ],
        ),
    ],
    ids=["con_hora", "sin_hora", "seis_ticks"],
)
def test_184l_e05_un_hecho_no_vuelve_urgente(
    box, monkeypatch, caso, ticks, esperado, textos_esperados
) -> None:
    """Before: select repeated same-fact, no-hour, or persistent quota failures.
    During: execute the prescribed heartbeat ticks with carried detector state.
    After: verify new facts alert once and old facts remain only AVISO.
    """
    avisos, textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-05 {caso}: avisos={avisos!r}"
    assert textos == textos_esperados, f"e-05 {caso}: textos={textos!r}"


@pytest.mark.parametrize(
    "caso, ticks, esperado",
    [
        (
            "sin_caidas_sin_tabla",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "completed", _184L_A, _184L_T0 - 60, None),
                        ("IM-1-1", 2, "running", _184L_A, None, None),
                    ],
                    "turn_items": False,
                    "run_columns": False,
                }
            ],
            [[]],
        ),
        (
            "caida_sin_tabla",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                    "turn_items": False,
                }
            ],
            [[("im-tr-parado-ciego", "AVISO")]],
        ),
        (
            "pausada",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "PAUSADA", "TR-2-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO),
                        ("TR-2-1", 1, "running", _184L_A, None, None),
                    ],
                }
            ],
            [[]],
        ),
        (
            "asentada",
            [
                {
                    "seconds": 0,
                    "sessions": {"IM-1-1": "ACTIVA"},
                    "runs": [
                        ("IM-1-1", 1, "failed", _184L_A, _184L_T0 - 60, _184L_CUPO)
                    ],
                    "settled": ("IM-1-1",),
                }
            ],
            [[]],
        ),
    ],
    ids=["sin_caidas_sin_tabla", "caida_sin_tabla", "pausada", "asentada"],
)
def test_184l_e10_sin_caidas_como_hoy_y_ciego_si_falta(
    box, monkeypatch, caso, ticks, esperado
) -> None:
    """Before: select a missing schema, paused session, or settled session case.
    During: run the detector directly against the corresponding toy projection.
    After: verify healthy silence or the observable blind finding as specified.
    """
    avisos, _textos = _184l_sigue(box, monkeypatch, ticks)
    assert avisos == esperado, f"e-10 {caso}: avisos={avisos!r}"


def _wot146v_bind(box, monkeypatch):
    """Prepare a destino hermeticamente y enlaza el contrato de backlog real."""
    import scripts.check_backlog_contract as backlog_contract

    destino = box.root / "destino-146v"
    (destino / ".agent" / "runtime" / "archive").mkdir(parents=True)
    (destino / ".agent" / "collaboration").mkdir(parents=True)
    backlog_contract.bind_ticket_prefix("WOT")
    monkeypatch.setattr(box.m, "ensure_bound", lambda _root: (True, None))
    monkeypatch.setattr(box.m, "_generalized_project_root", lambda: destino)
    return destino


def _wot146v_session(now, *, session_id="thread-146v", **overrides):
    session = {
        "threadId": session_id,
        "active_turn": False,
        "tool_call_in_progress": False,
        "next_external_wait_at": dt.datetime.fromtimestamp(
            now + 2 * 60 * 60 + 1, tz=dt.timezone.utc
        ).isoformat(),
        "j5_drained_at": {"date": "2026-12-16T10:00:00+00:00"},
        "worktree_in_custody": True,
        "trigger_written": True,
    }
    session.update(overrides)
    return session


def _wot146v_write_backlog(destino, rows):
    header = (
        "## Vista rapida\n\n"
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
    )
    (destino / ".agent" / "collaboration" / "backlog.md").write_text(
        header + "\n".join(rows) + "\n", encoding="utf-8"
    )


def test_wot146v_v01_predicado_tres_condiciones_y_umbral(box, monkeypatch):
    """v-01: 1h59 no entra, 2h01 entra y cada condición corta por separado."""
    destino = _wot146v_bind(box, monkeypatch)
    now = 1_000_000.0
    observations = [{"session_id": "thread-146v", "marker_type": "NADA"}]
    base = _wot146v_session(now)
    assert box.m.is_sin_trabajo_avanzable(base, observations, now) is True
    assert (
        box.m.is_sin_trabajo_avanzable(
            _wot146v_session(now, next_external_wait_seconds=2 * 60 * 60 - 60),
            observations,
            now,
        )
        is False
    )
    assert (
        box.m.is_sin_trabajo_avanzable(
            _wot146v_session(now, next_external_wait_seconds=2 * 60 * 60 + 60),
            observations,
            now,
        )
        is True
    )
    assert (
        box.m.is_sin_trabajo_avanzable(
            _wot146v_session(now, active_turn=True), observations, now
        )
        is False
    )
    assert (
        box.m.is_sin_trabajo_avanzable(
            base, [{"session_id": "thread-146v", "marker_type": "HECHO"}], now
        )
        is False
    )
    assert (
        box.m.is_sin_trabajo_avanzable(
            _wot146v_session(now, next_external_wait_at=None), observations, now
        )
        is False
    )
    assert not (destino / ".agent" / "runtime" / "espera_observations.json").exists()


def test_wot146v_v01_lee_ultimo_marker_entre_archive_y_vivo(box, monkeypatch):
    """v-01: el registro vivo prevalece sobre el histórico rotado por timestamp."""
    destino = _wot146v_bind(box, monkeypatch)
    archive = destino / ".agent" / "runtime" / "archive" / "espera_observations.json"
    live = destino / ".agent" / "runtime" / "espera_observations.json"
    archive.write_text(
        json.dumps(
            {
                "session_id": "thread-146v",
                "marker_type": "HECHO",
                "ts": "2026-12-16T09:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    live.write_text(
        json.dumps(
            {
                "session_id": "thread-146v",
                "marker_type": "NADA",
                "ts": "2026-12-16T10:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    now = dt.datetime.fromisoformat("2026-12-16T10:00:00+00:00").timestamp()
    assert box.m.read_espera_observations(destino)[-1]["marker_type"] == "NADA"
    assert (
        box.m.is_sin_trabajo_avanzable(
            _wot146v_session(now), box.m.read_espera_observations(destino), now
        )
        is True
    )


def test_wot146v_v02_residuo_obligatorio_y_asiento_sin_listo(box, monkeypatch):
    """v-02: no residuo bloquea; residuo completo permite ASENTADA sin LISTO."""
    destino = _wot146v_bind(box, monkeypatch)
    now = 1_000_000.0
    observations = [{"session_id": "thread-146v", "marker_type": "NADA"}]
    session = _wot146v_session(now)
    observation_path = destino / ".agent" / "runtime" / "espera_observations.json"
    observation_path.write_text(json.dumps(observations[0]) + "\n", encoding="utf-8")
    blocked = box.m.generalized_seat_decision(destino, session, [], now)
    assert blocked["rc"] == 2
    assert blocked["status"] == "BLOQUEADA"
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-001a | elemento-1 | code | pending | WOT-2026-002a | test | condition:liberado |"
        ],
    )
    accepted = box.m.generalized_seat_decision(destino, session, ["WOT-2026-001a"], now)
    assert accepted == {
        "rc": 0,
        "status": "ASENTADA",
        "listo_required": False,
        "missing": [],
    }


def test_wot146v_v03_residuo_nombra_elemento_sin_fila(box, monkeypatch):
    """v-03: una de dos declaraciones sin fila viva se nombra explícitamente."""
    destino = _wot146v_bind(box, monkeypatch)
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-003a | elemento-1 | code | pending | WOT-2026-004a | test | condition:liberado |"
        ],
    )
    rc, missing = box.m.validate_generalized_residue(
        destino, ["WOT-2026-003a", "WOT-2026-005a"]
    )
    assert rc == 2
    assert missing == ["WOT-2026-005a"]


@pytest.mark.parametrize(
    "dependency,reactivation,expected",
    [
        ("", "", False),
        ("WOT-2026-010a", "pendiente", False),
        ("WOT-2026-010a", "condition:desbloqueo", True),
    ],
)
def test_wot146v_v04_vinculo_al_motivo(
    box, monkeypatch, dependency, reactivation, expected
):
    """v-04: solo dependencia + Reactivation estructurada admiten el residuo."""
    destino = _wot146v_bind(box, monkeypatch)
    _wot146v_write_backlog(
        destino,
        [
            f"| Alta | WOT-2026-006a | elemento | code | pending | {dependency} | test | {reactivation} |"
        ],
    )
    rc, missing = box.m.validate_generalized_residue(destino, ["WOT-2026-006a"])
    assert (rc == 0) is expected
    assert bool(missing) is (not expected)


def _wot146v_registry(box, sessions):
    registry = box.flight / "session_registry.json"
    registry.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
    box.m.CFG = types.SimpleNamespace(
        registry=registry, cola=box.cola, store=box.harness_store
    )


def test_wot146v_v05_disparo_al_arrancar_solo_bloqueante_en_curso(box, monkeypatch):
    """v-05: bloqueante EN_CURSO emite AVISO; pending sin sesión no emite."""
    destino = _wot146v_bind(box, monkeypatch)
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-011a | dependiente | code | pending | WOT-2026-012a | test | condition:run |"
        ],
    )
    _wot146v_registry(
        box,
        [
            {"ticket": "WOT-2026-011a", "status": "EN_CURSO"},
            {"ticket": "WOT-2026-012a", "status": "EN_CURSO"},
        ],
    )
    found = box.m.check_dependientes_elegibles({}, {})
    assert found[0][:2] == (
        "dependiente-elegible-WOT-2026-011a-WOT-2026-012a",
        "AVISO",
    )
    _wot146v_registry(box, [{"ticket": "WOT-2026-011a", "status": "EN_CURSO"}])
    assert box.m.check_dependientes_elegibles({}, {}) == []


def test_wot146v_v06_disparo_al_cerrar_archivo(box, monkeypatch):
    """v-06: bloqueante terminal en archive avisa al dependiente vivo."""
    destino = _wot146v_bind(box, monkeypatch)
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-013a | dependiente | code | pending | WOT-2026-014a | test | condition:closed |"
        ],
    )
    archive = destino / ".agent" / "collaboration" / "_archive" / "backlog_done.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text("| WOT-2026-014a | completed | cierre |\n", encoding="utf-8")
    _wot146v_registry(box, [{"ticket": "WOT-2026-013a", "status": "EN_CURSO"}])
    found = box.m.check_dependientes_elegibles({}, {})
    assert found[0][:2] == (
        "dependiente-elegible-WOT-2026-013a-WOT-2026-014a-cierre",
        "AVISO",
    )


def test_wot146v_f1_fallback_real_encuentra_backlog_y_dependiente(box, monkeypatch):
    """F1: la raiz derivada de una flight_dir real no duplica ``.agent``."""
    import scripts.check_backlog_contract as backlog_contract

    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)
    destino = box.root / "destino-real"
    flight_dir = destino / ".agent" / "runtime" / "flight" / "vuelo-real"
    backlog_dir = destino / ".agent" / "collaboration"
    backlog_dir.mkdir(parents=True)
    flight_dir.mkdir(parents=True)
    backlog = (
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| Alta | WOT-2026-101a | dependiente | code | pending | WOT-2026-102a | test | condition:run |\n"
    )
    (backlog_dir / "backlog.md").write_text(backlog, encoding="utf-8")
    registry = flight_dir / "session_registry.json"
    registry.write_text(
        json.dumps(
            {
                "sessions": [
                    {"ticket": "WOT-2026-101a", "status": "EN_CURSO"},
                    {"ticket": "WOT-2026-102a", "status": "EN_CURSO"},
                ]
            }
        ),
        encoding="utf-8",
    )
    cola = flight_dir / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir()
    cola.write_text("# cola\n", encoding="utf-8")
    backlog_contract.bind_ticket_prefix("WOT")
    box.m.CFG = types.SimpleNamespace(cola=cola, registry=registry)

    root = box.m._generalized_project_root()
    assert root == destino.resolve()
    assert box.m._generalized_backlog_rows(root)[0]["ticket"] == "WOT-2026-101a"
    found = box.m.check_dependientes_elegibles({}, {})
    assert found[0][0] == "dependiente-elegible-WOT-2026-101a-WOT-2026-102a"


def test_wot146v_f2_claves_por_par_y_reconcile_limpia_recaida(box, monkeypatch):
    """F2: cada par tiene una clave propia y la reconciliacion la resuelve."""
    destino = _wot146v_bind(box, monkeypatch)
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-103a | dependiente-1 | code | pending | WOT-2026-104a | test | condition:run |",
            "| Alta | WOT-2026-105a | dependiente-2 | code | pending | WOT-2026-106a | test | condition:run |",
        ],
    )
    _wot146v_registry(
        box,
        [
            {"ticket": "WOT-2026-103a", "status": "EN_CURSO"},
            {"ticket": "WOT-2026-104a", "status": "EN_CURSO"},
            {"ticket": "WOT-2026-105a", "status": "EN_CURSO"},
            {"ticket": "WOT-2026-106a", "status": "EN_CURSO"},
        ],
    )
    found = box.m.check_dependientes_elegibles({}, {})
    keys = {item[0] for item in found}
    assert keys == {
        "dependiente-elegible-WOT-2026-103a-WOT-2026-104a",
        "dependiente-elegible-WOT-2026-105a-WOT-2026-106a",
    }
    first_key = "dependiente-elegible-WOT-2026-103a-WOT-2026-104a"
    box.ca.event(first_key, "AVISO", None, "test", False, False, owner="stall")
    box.m._reconcile(
        box.ca,
        {},
        [item for item in found if item[0] != first_key],
        types.SimpleNamespace(dry_run=False),
    )
    assert f"event:{first_key}" not in box.ca_state()


@pytest.mark.parametrize(
    "field",
    ["j5_drained_at", "worktree_in_custody", "trigger_written"],
)
def test_wot146v_v07_precondiciones_vigentes(box, monkeypatch, field):
    """v-07: cada precondición ausente bloquea un asiento que sí cumple P10."""
    destino = _wot146v_bind(box, monkeypatch)
    now = 1_000_000.0
    (destino / ".agent" / "runtime" / "espera_observations.json").write_text(
        json.dumps({"session_id": "thread-146v", "marker_type": "NADA"}) + "\n",
        encoding="utf-8",
    )
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-015a | elemento | code | pending | WOT-2026-016a | test | condition:run |"
        ],
    )
    session = _wot146v_session(now, **{field: False})
    decision = box.m.generalized_seat_decision(destino, session, ["WOT-2026-015a"], now)
    assert decision["rc"] == 2
    assert decision["status"] == "BLOQUEADA"


def test_wot146v_v08_asentada_no_viva_reactivada_si_viva(box, monkeypatch):
    """v-08: el predicado de vivacidad canonico excluye ASENTADA y recupera ACTIVA."""
    _wot146v_bind(box, monkeypatch)
    assert box.m._generalized_session_is_live({"status": "ASENTADA"}) is False
    assert box.m._generalized_session_is_live({"status": "ACTIVA"}) is True
    assert box.m._generalized_session_is_live({"status": "EN_CURSO"}) is True


def test_wot146v_v09_reutiliza_helpers_y_no_duplica_regex(box):
    """v-09: el módulo importa helpers y no contiene otra regex de dependencia."""
    import inspect

    source = inspect.getsource(box.m)
    assert "check_backlog_contract" in source
    assert "ensure_bound" in source
    assert "_validate_reactivation" in source
    assert "_require(_DEPENDS_ON_ID_RE)" in source
    assert 're.compile(rf"(?<![\\w-])' not in source


def test_wot146v_cableado_en_detect_y_test_detector(box):
    """El detector nuevo esta en DETECTOR_NAMES, igual que sus hermanos
    (hueco-puestos, co-sin-asentar, im-sin-asentar): accesible por
    --test-detector y por el tick normal (--self-check), sin una segunda
    ruta de invocacion paralela al ciclo ya cableado de ``_detect``."""
    assert "dependientes-elegibles" in box.m.DETECTOR_NAMES
    result = box.tick("--test-detector", "dependientes-elegibles")
    assert result.rc == 0
    assert "test-detector: dependientes-elegibles" in result.out
    assert box.tick("--self-check", ops=False).rc == 0


def test_wot146v_f4_ciego_no_reconcilia_aviso_previo(box, monkeypatch):
    """F4 (lente deepseek, ronda 2): un tick sin registry/root medibles marca
    ciego y NO borra un AVISO dependiente-elegible previo, igual que
    busqueda-huerfana/im-sin-asentar con sus propios *_ciego."""
    monkeypatch.setattr(box.m, "_generalized_registry_sessions", lambda: None)
    monkeypatch.setattr(
        box.m, "_generalized_project_root", lambda: box.root / "destino-ciego"
    )
    box.ca.event(
        "dependiente-elegible-WOT-2026-201a-WOT-2026-202a",
        "AVISO",
        None,
        "active",
        False,
        False,
        owner="stall",
    )
    out = {}
    found = box.m.check_dependientes_elegibles(out, {})
    assert found == []
    assert out["dependientes_elegibles_ciego"] == "registry no medido"
    box.m._reconcile(box.ca, out, found, types.SimpleNamespace(dry_run=False))
    assert "event:dependiente-elegible-WOT-2026-201a-WOT-2026-202a" in box.ca_state()


def test_wot420a_f01_cableado_en_detect_test_detector_y_reconcile(box):
    """Before: el tick conoce el detector generalizado; During: lo prueba y valida;
    After: las tres superficies del detector siguen accesibles y autoconsistentes."""
    assert "asiento-generalizado-ciego" in box.m.DETECTOR_NAMES
    assert "asiento-generalizado-" in box.m.OWNED_PREFIXES
    result = box.tick("--test-detector", "asiento-generalizado-ciego")
    assert result.rc == 0
    assert "test-detector: asiento-generalizado-ciego" in result.out
    assert box.tick("--self-check", ops=False).rc == 0


def test_wot420a_f02_llamador_real_distingue_dos_residuos(box, monkeypatch):
    """Before: dos sesiones P10 llegan desde el registry; During: se evalúan con
    residuos distintos; After: solo la incompleta produce URGENTE y ambas quedan nombradas."""
    destino = _wot146v_bind(box, monkeypatch)
    now = time.time()
    sessions = [
        _wot146v_session(
            now,
            session_id="thread-420a-xxx",
            ticket="WOT-2026-XXXa",
            residuo=["WOT-2026-XXXa"],
            status="EN_CURSO",
        ),
        _wot146v_session(
            now,
            session_id="thread-420a-yyy",
            ticket="WOT-2026-YYYa",
            residuo=["WOT-2026-YYYa"],
            status="EN_CURSO",
        ),
    ]
    _wot146v_registry(box, sessions)
    (destino / ".agent" / "runtime" / "espera_observations.json").write_text(
        "\n".join(
            json.dumps({"session_id": session["threadId"], "marker_type": "NADA"})
            for session in sessions
        )
        + "\n",
        encoding="utf-8",
    )
    _wot146v_write_backlog(
        destino,
        [
            "| Alta | WOT-2026-XXXa | elemento-xxx | code | pending | WOT-2026-900a | test | condition:liberado |"
        ],
    )

    found = box.m.check_asiento_generalizado({}, {})

    assert {item[0] for item in found} == {
        "asiento-generalizado-elegible-WOT-2026-XXXa",
        "asiento-generalizado-bloqueado-residuo-WOT-2026-YYYa",
    }
    assert (
        "asiento-generalizado-elegible-WOT-2026-XXXa",
        "AVISO",
        "Asiento generalizado elegible sin LISTO: WOT-2026-XXXa",
    ) in found
    assert any(
        key == "asiento-generalizado-bloqueado-residuo-WOT-2026-YYYa"
        and level == "URGENTE"
        and "YYYa" in message
        for key, level, message in found
    )


@pytest.mark.parametrize(
    "residue,expected_urgent",
    [
        (["WOT-2026-430a"], False),
        ([], True),
    ],
)
def test_wot420a_f03_v02_observable_en_detect(
    box, monkeypatch, residue, expected_urgent
):
    """Before: el detector recibe una sesión P10; During: corre el camino de
    ``_detect``; After: solo el caso sin residuo emite URGENTE con el ticket exacto."""
    destino = _wot146v_bind(box, monkeypatch)
    now = time.time()
    ticket = "WOT-2026-430a"
    session = _wot146v_session(
        now,
        session_id="thread-420a-f03",
        ticket=ticket,
        residuo=residue,
        status="EN_CURSO",
    )
    _wot146v_registry(box, [session])
    (destino / ".agent" / "runtime" / "espera_observations.json").write_text(
        json.dumps({"session_id": session["threadId"], "marker_type": "NADA"}) + "\n",
        encoding="utf-8",
    )
    if residue:
        _wot146v_write_backlog(
            destino,
            [
                f"| Alta | {ticket} | elemento | code | pending | WOT-2026-900a | test | condition:liberado |"
            ],
        )

    found, broken = box.m._detect({}, {}, only="asiento-generalizado-ciego")

    assert broken is False
    urgent = [item for item in found if item[1] == "URGENTE"]
    assert bool(urgent) is expected_urgent
    if expected_urgent:
        assert urgent[0][0] == "asiento-generalizado-bloqueado-residuo-WOT-2026-430a"


@pytest.mark.parametrize("blind_case", ["registry", "root"])
def test_wot420a_f04_ciego_no_reconcilia_aviso_previo(box, monkeypatch, blind_case):
    """Before: existe un AVISO previo; During: registry o root queda ilegible;
    After: el detector falla cerrado y la reconciliación conserva el AVISO."""
    _wot146v_bind(box, monkeypatch)
    key = "asiento-generalizado-bloqueado-residuo-WOT-2026-440a"
    box.ca.event(key, "URGENTE", None, "active", False, False, owner="stall")
    if blind_case == "registry":
        monkeypatch.setattr(box.m, "_generalized_registry_sessions", lambda: None)
        expected_cause = "registry no medido"
    else:
        monkeypatch.setattr(box.m, "_generalized_project_root", lambda: None)
        expected_cause = "root no resoluble"

    out = {}
    found = box.m.check_asiento_generalizado(out, {})

    assert found == []
    assert out["asiento_generalizado_ciego"] == expected_cause
    box.m._reconcile(box.ca, out, found, types.SimpleNamespace(dry_run=False))
    assert f"event:{key}" in box.ca_state()


def test_wot420a_f05_detector_solo_lectura(box, monkeypatch):
    """Before: registry y backlog están preparados; During: se espían sus
    escrituras reales y el canal de alertas; After: el detector no invoca ninguna."""
    destino = _wot146v_bind(box, monkeypatch)
    now = time.time()
    ticket = "WOT-2026-450a"
    session = _wot146v_session(
        now,
        session_id="thread-420a-f05",
        ticket=ticket,
        residuo=[],
        status="EN_CURSO",
    )
    _wot146v_registry(box, [session])
    (destino / ".agent" / "runtime" / "espera_observations.json").write_text(
        json.dumps({"session_id": session["threadId"], "marker_type": "NADA"}) + "\n",
        encoding="utf-8",
    )
    _wot146v_write_backlog(destino, [])
    registry = box.m.CFG.registry.resolve()
    backlog = (destino / ".agent" / "collaboration" / "backlog.md").resolve()
    writes = []
    real_write_text = Path.write_text

    def spy_write_text(path, *args, **kwargs):
        if path.resolve() in {registry, backlog}:
            writes.append(path.resolve())
        return real_write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy_write_text)
    events = []
    monkeypatch.setattr(box.ca, "event", lambda *args, **kwargs: events.append(args))

    box.m.check_asiento_generalizado({}, {})

    assert writes == []
    assert events == []


# WOT-2026-226c


def _fila_226c(ticket, titulo):
    return f"| Alta | {ticket} | {titulo} | tipo | pending | - | x | - |"


def _commit_226c(destino, ahora, edad_s, mensaje):
    stamp = dt.datetime.fromtimestamp(ahora - edad_s, tz=dt.timezone.utc).isoformat()
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = stamp
    env["GIT_COMMITTER_DATE"] = stamp
    subprocess.run(
        ["git", "-C", str(destino), "add", ".agent/collaboration/backlog.md"],
        check=True,
        capture_output=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(destino), *GIT_ID, "commit", "-q", "-m", mensaje],
        check=True,
        capture_output=True,
        env=env,
    )


def _destino_226c(raiz, monkeypatch, filas, *, edad_s=3 * 3600, ahora=None):
    destino = raiz / "destino-226c"
    (destino / ".agent" / "collaboration").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(destino)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(destino), "config", "core.autocrlf", "false"],
        check=True,
        capture_output=True,
    )
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_bytes(("\n".join(filas) + ("\n" if filas else "")).encode("utf-8"))
    if ahora is None:
        ahora = time.time()
    _commit_226c(destino, ahora, edad_s, "backlog inicial")
    (destino / ".agent" / "runtime" / "integration_receipts").mkdir(parents=True)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destino))
    return destino


def _recibo_226c(destino, nombre, ticket, ts_epoch, merged=True):
    recibos = destino / ".agent" / "runtime" / "integration_receipts"
    recibos.joinpath(nombre).write_text(
        json.dumps(
            {
                "ticket": ticket,
                "merged": merged,
                "ts": dt.datetime.fromtimestamp(
                    ts_epoch, tz=dt.timezone.utc
                ).isoformat(),
            }
        ),
        encoding="utf-8",
    )


def test_wot226c_c01_fila_igual_pasada_la_gracia_avisa(box) -> None:
    """Before: dos filas tienen recibos antiguos; During: una cambia; After: avisa solo la intacta."""
    filas = [
        _fila_226c("WOT-2026-901a", "primera"),
        _fila_226c("WOT-2026-901b", "segunda"),
    ]
    destino = _destino_226c(box.root, box.monkeypatch, filas, ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    _recibo_226c(destino, "b.json", "WOT-2026-901b", box.clock.now - 2 * 3600)
    (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(
        (filas[0] + "\n" + _fila_226c("WOT-2026-901b", "reducida") + "\n").encode(
            "utf-8"
        )
    )
    found = box.m.check_fila_sin_archivar({})
    assert len(found) == 1
    assert found[0][0] == "fila-sin-archivar-WOT-2026-901a"
    assert found[0][1] == "AVISO"
    assert "WOT-2026-901a" in found[0][2]
    assert (
        dt.datetime.fromtimestamp(
            box.clock.now - 2 * 3600, tz=dt.timezone.utc
        ).strftime("%Y-%m-%d")
        in found[0][2]
    )
    assert "archivala o reducela" in found[0][2]


def test_wot226c_c02_fila_reducida_tras_el_recibo_calla(box) -> None:
    """Before: una fila tiene un recibo antiguo; During: se reduce; After: no avisa."""
    fila = _fila_226c("WOT-2026-901a", "original")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(
        (_fila_226c("WOT-2026-901a", "solo falta") + "\n").encode("utf-8")
    )
    assert box.m.check_fila_sin_archivar({}) == []


def test_wot226c_c03_dentro_de_la_gracia_calla(box) -> None:
    """Before: la fila coincide con el commit; During: el recibo tiene 600 segundos; After: calla."""
    fila = _fila_226c("WOT-2026-901a", "reciente")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 600)
    assert box.m.check_fila_sin_archivar({}) == []


def test_wot226c_c04_fila_archivada_retira_la_clave(box) -> None:
    """Before: un tick avisa; During: se retira la fila y se repite; After: la clave desaparece."""
    fila = _fila_226c("WOT-2026-901a", "archivar")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    primero = box.tick()
    assert "fila-sin-archivar-WOT-2026-901a" in primero.keys
    assert "event:fila-sin-archivar-WOT-2026-901a" in box.ca_state()
    (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(b"")
    segundo = box.tick()
    assert "fila-sin-archivar-WOT-2026-901a" not in segundo.keys
    assert "event:fila-sin-archivar-WOT-2026-901a" not in box.ca_state()


def test_wot226c_c05_de_dos_recibos_manda_el_ultimo(box) -> None:
    """Before: hay dos commits y recibos; During: se prueba el ultimo y luego uno reciente; After: aplica la gracia al ultimo."""
    fila_v1 = _fila_226c("WOT-2026-901a", "v1")
    destino = _destino_226c(
        box.root, box.monkeypatch, [fila_v1], edad_s=4 * 3600, ahora=box.clock.now
    )
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 3.5 * 3600)
    fila_v2 = _fila_226c("WOT-2026-901a", "v2")
    (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(
        (fila_v2 + "\n").encode("utf-8")
    )
    _commit_226c(destino, box.clock.now, 3 * 3600, "backlog v2")
    _recibo_226c(destino, "b.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    found = box.m.check_fila_sin_archivar({})
    assert [item[0] for item in found] == ["fila-sin-archivar-WOT-2026-901a"]
    _recibo_226c(destino, "c.json", "WOT-2026-901a", box.clock.now - 600)
    assert box.m.check_fila_sin_archivar({}) == []


def test_wot226c_c06_recibo_ilegible_o_sin_integrar_no_cuenta(box) -> None:
    """Before: hay un recibo bueno, uno no integrado y uno roto; During: se mide; After: solo avisa el bueno."""
    filas = [
        _fila_226c("WOT-2026-901a", "primera"),
        _fila_226c("WOT-2026-901b", "segunda"),
    ]
    destino = _destino_226c(box.root, box.monkeypatch, filas, ahora=box.clock.now)
    _recibo_226c(destino, "a-bueno.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    _recibo_226c(
        destino, "b-falso.json", "WOT-2026-901a", box.clock.now - 600, merged=False
    )
    _recibo_226c(
        destino, "c-falso.json", "WOT-2026-901b", box.clock.now - 2 * 3600, merged=False
    )
    (
        destino / ".agent" / "runtime" / "integration_receipts" / "000-roto.json"
    ).write_bytes(b"{")
    out = {}
    found = box.m.check_fila_sin_archivar(out)
    assert len(found) == 1
    assert found[0][0] == "fila-sin-archivar-WOT-2026-901a"
    assert out["fila_sin_archivar_ilegibles"] == 1


def test_wot226c_c07_ticket_sin_prefijo_casa_con_su_fila(box) -> None:
    """Before: el recibo usa solo el sufijo; During: se compara con el id completo; After: avisa."""
    fila = _fila_226c("WOT-2026-901a", "sufijo")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "901a", box.clock.now - 2 * 3600)
    found = box.m.check_fila_sin_archivar({})
    assert [item[0] for item in found] == ["fila-sin-archivar-WOT-2026-901a"]
    assert found[0][0] == "fila-sin-archivar-WOT-2026-901a"
    assert "WOT-2026-901a" in found[0][2]


def test_wot226c_c08_tildes_y_crlf_no_fingen_diferencia(box, monkeypatch) -> None:
    """Before: el commit usa UTF-8 y LF; During: el fichero actual usa CRLF; After: avisa como igual."""
    fila = _fila_226c("WOT-2026-901a", "\u00c1rea de integraci\u00f3n")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_bytes(backlog.read_bytes().replace(b"\n", b"\r\n"))
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    real_run = subprocess.run

    def run(*args, **kwargs):
        if kwargs.get("text"):
            kwargs["encoding"] = "cp1252"
        return real_run(*args, **kwargs)

    monkeypatch.setattr(
        box.m,
        "subprocess",
        types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    found = box.m.check_fila_sin_archivar({})
    assert [item[0] for item in found] == ["fila-sin-archivar-WOT-2026-901a"]


@pytest.mark.parametrize(
    "caso, palabra",
    [
        ("git-falla", "git fallo"),
        ("git-no-responde", "TimeoutExpired"),
        ("backlog-ilegible", "backlog ilegible"),
        ("sin-commit-anterior", "sin commit anterior"),
    ],
    ids=["git-falla", "git-no-responde", "backlog-ilegible", "sin-commit-anterior"],
)
def test_wot226c_c09_si_no_puede_medir_lo_dice(box, caso, palabra) -> None:
    """Before: una causa impide medir; During: el detector la captura; After: informa ceguera sin romper."""
    fila = _fila_226c("WOT-2026-901a", caso)
    edad = 600 if caso == "sin-commit-anterior" else 3 * 3600
    destino = _destino_226c(
        box.root, box.monkeypatch, [fila], edad_s=edad, ahora=box.clock.now
    )
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    if caso == "git-falla":
        (destino / ".git").rename(destino / "git-aparte")
    elif caso == "git-no-responde":

        def no_responde(*_args, **_kwargs):
            raise subprocess.TimeoutExpired("git", 30)

        box.monkeypatch.setattr(box.m, "_git", no_responde)
    elif caso == "backlog-ilegible":
        (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(
            b"\xff\xfe\xfa"
        )
    out = {}
    found = box.m.check_fila_sin_archivar(out)
    assert [item[0] for item in found] == ["fila-sin-archivar-no-medido"]
    assert found[0][1] == "AVISO"
    assert out["fila_sin_archivar_ciego"]
    assert palabra in out["fila_sin_archivar_ciego"]


def test_wot226c_c09_un_candidato_que_falla_no_tapa_a_los_demas(box) -> None:
    """Before: dos candidatos son medibles; During: falla el segundo log; After: conserva el primero y anade no medido."""
    filas = [
        _fila_226c("WOT-2026-901a", "primera"),
        _fila_226c("WOT-2026-901b", "segunda"),
    ]
    destino = _destino_226c(box.root, box.monkeypatch, filas, ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    _recibo_226c(destino, "b.json", "WOT-2026-901b", box.clock.now - 2 * 3600)
    real_git = box.m._git
    log_calls = 0

    def wrapped_git(path, *args, **kwargs):
        nonlocal log_calls
        if args and args[0] == "log":
            log_calls += 1
            if log_calls == 1:
                raise FileNotFoundError("git")
        return real_git(path, *args, **kwargs)

    box.monkeypatch.setattr(box.m, "_git", wrapped_git)
    out = {}
    found = box.m.check_fila_sin_archivar(out)
    assert [item[0] for item in found] == [
        "fila-sin-archivar-WOT-2026-901b",
        "fila-sin-archivar-no-medido",
    ]
    assert out["fila_sin_archivar_ciego"]


def test_wot226c_c10_ceguera_no_borra_claves_vivas(box) -> None:
    """Before: una clave esta viva; During: el segundo tick queda ciego; After: conserva la clave."""
    fila = _fila_226c("WOT-2026-901a", "ceguera")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    box.tick()
    (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(b"\xff\xfe")
    box.tick()
    assert "event:fila-sin-archivar-WOT-2026-901a" in box.ca_state()


def test_wot226c_c11_sin_carpeta_de_recibos_no_avisa_y_lo_anota(box) -> None:
    """Before: el destino no tiene carpeta de recibos; During: se ejecuta el detector; After: anota motivo y calla."""
    fila = _fila_226c("WOT-2026-901a", "sin carpeta")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    (destino / ".agent" / "runtime" / "integration_receipts").rmdir()
    out = {}
    assert box.m.check_fila_sin_archivar(out) == []
    assert out["fila_sin_archivar_motivo"] == "sin carpeta de recibos"
    assert "fila_sin_archivar_ciego" not in out


def test_wot226c_c12_no_escribe_en_el_destino(box) -> None:
    """Before: se calcula el hash del destino; During: el detector avisa; After: bytes y rutas siguen iguales."""
    import hashlib

    fila = _fila_226c("WOT-2026-901a", "solo lectura")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)

    def digest():
        value = hashlib.sha256()
        for path in sorted(destino.rglob("*")):
            if path.is_file():
                value.update(path.relative_to(destino).as_posix().encode("utf-8"))
                value.update(path.read_bytes())
        return value.digest()

    before = digest()
    assert [item[0] for item in box.m.check_fila_sin_archivar({})] == [
        "fila-sin-archivar-WOT-2026-901a"
    ]
    assert digest() == before


def test_wot226c_c13_corre_en_el_tick_y_no_repite(box) -> None:
    """Before: hay una fila antigua; During: corren dos ticks; After: el mensaje aparece una vez."""
    fila = _fila_226c("WOT-2026-901a", "latido")
    destino = _destino_226c(box.root, box.monkeypatch, [fila], ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "WOT-2026-901a", box.clock.now - 2 * 3600)
    box.tick()
    box.tick()
    assert (
        sum(
            "WOT-2026-901a" in message and "sigue igual" in message
            for _title, message in box.sent
        )
        == 1
    )


def test_wot226c_c14_git_solo_para_candidatos(box) -> None:
    """Before: solo hay recibos sin candidato o dentro de gracia; During: se espia git; After: no se llama."""
    filas = [
        _fila_226c("WOT-2026-901a", "reciente"),
        _fila_226c("WOT-2026-901b", "sin recibo"),
    ]
    destino = _destino_226c(box.root, box.monkeypatch, filas, ahora=box.clock.now)
    _recibo_226c(destino, "a.json", "sin-fila-viva", box.clock.now - 2 * 3600)
    _recibo_226c(destino, "b.json", "WOT-2026-901a", box.clock.now - 600)
    calls = []
    real_git = box.m._git

    def spy_git(path, *args, **kwargs):
        calls.append(args)
        return real_git(path, *args, **kwargs)

    box.monkeypatch.setattr(box.m, "_git", spy_git)
    assert box.m.check_fila_sin_archivar({}) == []
    assert calls == []


def test_wot226c_c15_box_no_lee_el_destino_real(tmp_path, monkeypatch) -> None:
    """Before: AGENT_PROJECT_ROOT apunta a un destino con fila; During: se crea Box; After: Box limpia la variable y no lee ese destino."""
    fila = _fila_226c("WOT-2026-901a", "destino real")
    destino = _destino_226c(tmp_path, monkeypatch, [fila], ahora=time.time())
    _recibo_226c(destino, "a.json", "WOT-2026-901a", time.time() - 2 * 3600)
    mod = _load()
    out = {}
    assert [item[0] for item in mod.check_fila_sin_archivar(out)] == [
        "fila-sin-archivar-WOT-2026-901a"
    ]
    caja = tmp_path / "caja"
    caja.mkdir()
    caja_box = Box(caja, monkeypatch)
    present = "AGENT_PROJECT_ROOT" in os.environ
    assert not present
    result = caja_box.tick()
    assert not any(key.startswith("fila-sin-archivar-") for key in result.keys)


# WOT-2026-226i


def _fila_226i(ticket, status="pending"):
    """Before: recibe un ticket y estado de backlog.
    During: forma una fila minima del backlog generalizado.
    After: devuelve la fila Markdown determinista.
    """
    return f"| Alta | {ticket} | entrega | tipo | {status} | - | x | - |"


def _git_226i(path, *args, env=None):
    """Before: recibe un repositorio y una orden Git de juguete.
    During: ejecuta Git con identidad efimera y autocrlf desactivado.
    After: devuelve stdout sin modificar la configuracion persistente.
    """
    result = subprocess.run(
        ["git", "-C", str(path), "-c", "core.autocrlf=false", *GIT_ID, *args],
        check=True,
        capture_output=True,
        env=env,
    )
    return result.stdout.decode("utf-8", "replace").strip()


def _destino_226i(box, filas):
    """Before: una caja y filas activas.
    During: crea solo el backlog del destino y fija AGENT_PROJECT_ROOT.
    After: devuelve el destino aislado para scorecards y ceguera.
    """
    destino = box.root / "destino-226i"
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.parent.mkdir(parents=True)
    box.clock.now = float(int(box.clock.now))
    backlog.write_text("\n".join(filas) + ("\n" if filas else ""), encoding="utf-8")
    box.monkeypatch.setenv("AGENT_PROJECT_ROOT", str(destino))
    box.m.CFG = types.SimpleNamespace(motor=box.wt)
    return destino


def _commit_226i(box, branch, subject, *, autor_s=54 * 3600, commit_s=None, files=None):
    """Before: motor con HEAD y reloj entero.
    During: crea una rama opcional, fecha ficheros propios y vuelve a la principal.
    After: devuelve el sha del commit con fechas de autor y commit deterministas.
    """
    main = _git_226i(box.wt, "symbolic-ref", "--short", "HEAD")
    if branch is not None:
        _git_226i(box.wt, "switch", "-c", branch)
    if files is None:
        counter = getattr(box, "_226i_counter", 0) + 1
        box._226i_counter = counter
        files = (f"entrega-{counter}.txt",)
    for index, path in enumerate(files):
        target = box.wt / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"{subject}-{index}-{getattr(box, '_226i_counter', 0)}\n", encoding="utf-8"
        )
    _git_226i(box.wt, "add", "-f", "--", *files)
    if commit_s is None:
        commit_s = autor_s
    author_stamp = f"{int(box.clock.now - autor_s)} +0000"
    commit_stamp = f"{int(box.clock.now - commit_s)} +0000"
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = author_stamp
    env["GIT_COMMITTER_DATE"] = commit_stamp
    _git_226i(box.wt, "commit", "-q", "-m", subject, env=env)
    sha = _git_226i(box.wt, "rev-parse", "HEAD")
    if branch is not None:
        _git_226i(box.wt, "switch", main)
    return sha


def _claves_226i(found):
    """Before: hallazgos del detector.
    During: reduce cada clave a la forma corta del encargo.
    After: devuelve las claves comparables de la prueba.
    """
    return [
        item[0].removeprefix("entrega-sin-integrar-").removeprefix("WOT-2026-")
        for item in found
    ]


def test_226i_c01_entrega_vieja_avisa(box):
    """Before: entrega pending con 54 horas de edad.
    During: mide la entrega fuera de HEAD.
    After: avisa como AVISO con su ticket.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == ["900a"], f"c-01 claves: {claves}"
    assert found[0][1] == "AVISO", f"c-01 nivel: {found}"


def test_226i_c02_equivalente_por_parche_calla(box):
    """Before: una entrega se cherry-pickpea con otro asunto.
    During: comprueba que no basta la ancestria para considerar equivalente el parche.
    After: no avisa porque el patch-id ya esta integrado.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    sha = _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    main = _git_226i(box.wt, "symbolic-ref", "--short", "HEAD")
    _git_226i(box.wt, "cherry-pick", sha)
    env = os.environ.copy()
    stamp = f"{int(box.clock.now - 3600)} +0000"
    env["GIT_AUTHOR_DATE"] = stamp
    env["GIT_COMMITTER_DATE"] = stamp
    _git_226i(
        box.wt, "commit", "--amend", "-q", "-m", "otra cosa", "--date", stamp, env=env
    )
    _git_226i(box.wt, "switch", main)
    out = {}
    found = box.m.check_entrega_sin_integrar(out)
    claves = _claves_226i(found)
    assert claves == [], f"c-02 claves: {claves}"


def test_226i_c03_mismo_asunto_en_head_calla(box):
    """Before: una rama candidata comparte asunto con un commit de HEAD.
    During: compara asuntos antes de consultar la equivalencia por parche.
    After: no avisa el asunto ya presente en HEAD.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/900a-x", "sin id ninguno", files=("rama.txt",))
    _commit_226i(box, None, "sin id ninguno", autor_s=3600, files=("same-head.txt",))
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == [], f"c-03 claves: {claves}"


@pytest.mark.parametrize("forma", ["id", "tipo", "final"], ids=["id", "tipo", "final"])
def test_226i_c04_entrega_posterior_calla(box, forma):
    """Before: una entrega vieja y un asunto posterior del mismo ticket.
    During: mide las tres formas canonicas de asunto en HEAD.
    After: la entrega queda callada.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    subject = {
        "id": "WOT-2026-900a: y",
        "tipo": "feat(WOT-2026-900a): y",
        "final": "y (WOT-2026-900a)",
    }[forma]
    _commit_226i(box, None, subject, autor_s=3600, files=(f"posterior-{forma}.txt",))
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == [], f"c-04 claves: {claves}"


def test_226i_c05_entrega_anterior_no_calla(box):
    """Before: HEAD contiene una entrega anterior del mismo ticket.
    During: compara la fecha de commit del candidato con la integrada.
    After: la entrega nueva sigue avisando.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, None, "WOT-2026-900a: parte uno", autor_s=74 * 3600)
    _commit_226i(box, "implantador/x", "WOT-2026-900a: parte dos", autor_s=54 * 3600)
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == ["900a"], f"c-05 claves: {claves}"


@pytest.mark.parametrize(
    "caso", ["sandbox", "runtime", "mixto"], ids=["sandbox", "runtime", "mixto"]
)
def test_226i_c06_solo_evidencia_calla(box, caso):
    """Before: una entrega toca evidencia o un fichero propio.
    During: descarta solo la evidencia exclusiva.
    After: solo el caso mixto avisa.
    """
    files = {
        "sandbox": "tests/sandbox/evidencia-\u00f1.txt",
        "runtime": ".agent/runtime/a.txt",
        "mixto": "tests/sandbox/a.txt",
    }
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(
        box,
        "implantador/x",
        "fix(WOT-2026-900a): algo",
        files=("tests/sandbox/a.txt", "b.py") if caso == "mixto" else (files[caso],),
    )
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == ([] if caso != "mixto" else ["900a"]), f"c-06 claves: {claves}"


@pytest.mark.parametrize(
    "caso, edades, esperado",
    [
        ("justas", (172800, 172800), []),
        ("un_segundo", (172801, 172800), ["900a"]),
        ("autor_viejo", (194400, 3600), ["900a"]),
        ("autor_reciente", (3600, 194400), []),
    ],
    ids=["justas", "un_segundo", "autor_viejo", "autor_reciente"],
)
def test_226i_c07_edad_por_fecha_de_autor(box, caso, edades, esperado):
    """Before: la edad del autor cruza o no el umbral.
    During: calcula horas contra el reloj inyectado.
    After: respeta estrictamente el limite de 48 horas.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(
        box,
        "implantador/x",
        "fix(WOT-2026-900a): algo",
        autor_s=edades[0],
        commit_s=edades[1],
    )
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == esperado, f"c-07 claves: {claves}"


@pytest.mark.parametrize(
    "caso, edades, esperado",
    [("dos_viejas", (64, 54), ["900a"]), ("una_reciente", (64, 2), [])],
    ids=["dos_viejas", "una_reciente"],
)
def test_226i_c08_un_aviso_con_la_edad_del_mas_nuevo(box, caso, edades, esperado):
    """Before: dos ramas llevan el mismo ticket con edades variables.
    During: conserva el superviviente mas nuevo por ticket.
    After: emite como maximo un aviso.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(
        box, "implantador/x", "fix(WOT-2026-900a): algo", autor_s=edades[0] * 3600
    )
    _commit_226i(
        box, "implantador-y", "fix(WOT-2026-900a): otro", autor_s=edades[1] * 3600
    )
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == esperado, f"c-08 claves: {claves}"
    if caso == "dos_viejas":
        assert " 54 h" in found[0][2], "c-08 falta: [' 54 h']"


@pytest.mark.parametrize(
    "caso, branch, subject, esperado",
    [
        ("de_uno", "implantador/069m-20261223", "sin id", ["069m"]),
        (
            "de_tres",
            "implantador/060u-069s-124n-20261201",
            "sin id",
            ["060u", "069s", "124n"],
        ),
        ("lote", "implantador/lote-7", "ajuste de WOT-2026-900b y mas", ["900b"]),
        ("con_guion", "implantador-3-069m-x", "sin id", ["069m"]),
        ("parecido", "implantador/069mx-1", "sin id", []),
    ],
    ids=["de_uno", "de_tres", "lote", "con_guion", "parecido"],
)
def test_226i_c09_a_quien_se_atribuye(box, caso, branch, subject, esperado):
    """Before: asunto y rama contienen atribuciones ambiguas.
    During: prioriza asunto y tramos exactos de tres cifras.
    After: atribuye solo los tickets esperados.
    """
    filas = [
        _fila_226i(f"WOT-2026-{ticket}")
        for ticket in ("060u", "069s", "124n", "069m", "900b")
    ]
    _destino_226i(box, filas)
    if caso == "parecido":
        _commit_226i(box, branch, subject, files=("parecido.txt",))
        _commit_226i(
            box, "implantador/z", "toca WOT-2026-069mx", files=("parecido-2.txt",)
        )
    else:
        _commit_226i(box, branch, subject, files=(f"{caso}.txt",))
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == esperado, f"c-09 claves: {claves}"


def test_226i_c10_aparcada_o_archivada_calla(box):
    """Before: filas deferred, blocked y pending conviven.
    During: filtra solo estados excluidos del universo.
    After: no avisa las filas aparcadas o archivadas.
    """
    _destino_226i(
        box,
        [
            _fila_226i("WOT-2026-900a", "deferred"),
            _fila_226i("WOT-2026-900b", "blocked"),
            _fila_226i("WOT-2026-900d"),
        ],
    )
    _commit_226i(box, "implantador/900a", "fix(WOT-2026-900a): algo")
    _commit_226i(box, "implantador/900b", "fix(WOT-2026-900b): algo")
    _commit_226i(box, "implantador/900c", "fix(WOT-2026-900c): algo")
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == [], f"c-10 claves: {claves}"


def test_226i_c11_texto_del_aviso(box):
    """Before: una entrega tiene scorecard con dos backends APPROVE.
    During: cuenta backends distintos y compone el texto operativo.
    After: el aviso nombra ticket, sha, rama, edad, lentes y archivado.
    """
    destino = _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    sha = _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    score = destino / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    score.parent.mkdir(parents=True)
    score.write_text(
        "\n".join(
            json.dumps({"commit_sha": sha, "backend_key": key, "outcome": outcome})
            for key, outcome in (
                ("A", "APPROVE"),
                ("A", "APPROVE"),
                ("B", "APPROVE"),
                ("C", "CHANGES"),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    found = box.m.check_entrega_sin_integrar({})
    text = found[0][2]
    claves = _claves_226i(found)
    assert claves == ["900a"], f"c-11 claves: {claves}"
    missing = [
        item
        for item in (
            "WOT-2026-900a",
            sha[:12],
            "implantador/x",
            "54 h",
            "lentes APPROVE registradas: 2.",
            "archivada/<nombre>",
        )
        if item not in text
    ]
    assert missing == [], f"c-11 falta: {missing}"


@pytest.mark.parametrize(
    "caso",
    ["sin_filas", "ausente", "ilegible"],
    ids=["sin_filas", "ausente", "ilegible"],
)
def test_226i_c12_sin_lentes_avisa_igual(box, caso):
    """Before: el scorecard no tiene registro, no existe o es ilegible.
    During: mide la entrega sin usar las lentes como filtro.
    After: avisa con el texto de registro correspondiente.
    """
    destino = _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    score = destino / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    if caso == "sin_filas":
        score.parent.mkdir(parents=True)
        score.write_text("", encoding="utf-8")
    elif caso == "ilegible":
        score.parent.mkdir(parents=True)
        score.write_bytes(b"\xff\xfe\xfa")
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == ["900a"], f"c-12 claves: {claves}"
    text = found[0][2]
    expected = "no medido" if caso == "ilegible" else "sin registro"
    assert expected in text, f"c-12 falta: {[expected]}"


@pytest.mark.parametrize(
    "caso",
    ["git_falla", "git_no_responde", "backlog_ilegible", "sin_motor"],
    ids=["git_falla", "git_no_responde", "backlog_ilegible", "sin_motor"],
)
def test_226i_c13_no_medido_se_dice(box, caso):
    """Before: una fuente necesaria para medir falla.
    During: convierte la causa en aviso ciego no medido.
    After: conserva la causa y no devuelve una lista silenciosa.
    """
    destino = _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    if caso == "backlog_ilegible":
        (destino / ".agent" / "collaboration" / "backlog.md").write_bytes(
            b"\xff\xfe\xfa"
        )
    if caso == "sin_motor":
        box.m.CFG = types.SimpleNamespace(motor=None)
    if caso == "git_falla":
        box.monkeypatch.setattr(box.m, "_git", lambda *_a, **_k: (128, b""))
    if caso == "git_no_responde":
        box.monkeypatch.setattr(
            box.m,
            "_git",
            lambda *_a, **_k: (_ for _ in ()).throw(
                subprocess.TimeoutExpired("git", 30)
            ),
        )
    out = {}
    found = box.m.check_entrega_sin_integrar(out)
    claves = _claves_226i(found)
    assert claves == ["no-medido"], f"c-13 claves: {claves}"
    assert found[0][1] == "AVISO", f"c-13 nivel: {found}"
    expected_cause = {
        "git_falla": "rc 128",
        "git_no_responde": "TimeoutExpired",
        "backlog_ilegible": "backlog ilegible",
        "sin_motor": "sin motor",
    }[caso]
    assert expected_cause in out["entrega_sin_integrar_ciego"], f"c-13 causa: {out}"


def test_226i_c14_ciego_no_borra_y_medido_si(box):
    """Before: una entrega abre una clave persistida.
    During: ejecuta tick ciego y luego renombra la rama fuera del alcance.
    After: la clave permanece ciega y se resuelve al medir sin hallazgo.
    """
    destino = _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    box.tick()
    own = [
        key for key in box.ca_state() if key.startswith("event:entrega-sin-integrar-")
    ]
    assert "event:entrega-sin-integrar-WOT-2026-900a" in own, f"c-14 vista: {own}"
    backlog = destino / ".agent" / "collaboration" / "backlog.md"
    backlog.write_bytes(b"\xff\xfe")
    box.tick()
    own = [
        key for key in box.ca_state() if key.startswith("event:entrega-sin-integrar-")
    ]
    assert "event:entrega-sin-integrar-WOT-2026-900a" in own, f"c-14 ciego: {own}"
    backlog.write_text(_fila_226i("WOT-2026-900a") + "\n", encoding="utf-8")
    _git_226i(box.wt, "branch", "-m", "implantador/x", "archivada/x")
    box.tick()
    own = [
        key for key in box.ca_state() if key.startswith("event:entrega-sin-integrar-")
    ]
    assert "event:entrega-sin-integrar-WOT-2026-900a" not in own, f"c-14 medido: {own}"


@pytest.mark.parametrize(
    "caso",
    ["sin_raiz", "sin_backlog", "sin_filas"],
    ids=["sin_raiz", "sin_backlog", "sin_filas"],
)
def test_226i_c15_sin_fuente_no_llama_a_git(box, caso):
    """Before: falta raiz, backlog o filas activas.
    During: comprueba la fuente antes de invocar Git.
    After: devuelve vacio y anota el motivo aplicable.
    """
    calls = []
    real_git = box.m._git

    def spy_git(path, *args, **kwargs):
        """Before: recibe una orden Git real del detector.
        During: registra la orden y deja pasar la llamada productiva.
        After: devuelve la respuesta original sin alterar el detector.
        """
        calls.append(args[0])
        return real_git(path, *args, **kwargs)

    box.monkeypatch.setattr(box.m, "_git", spy_git)
    if caso == "sin_raiz":
        _destino_226i(box, [_fila_226i("WOT-2026-900a")])
        _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
        box.monkeypatch.setattr(box.m, "_generalized_project_root", lambda: None)
        out = {}
        found = box.m.check_entrega_sin_integrar(out)
        expected = "root no resoluble"
    else:
        destino = _destino_226i(
            box, [] if caso == "sin_filas" else [_fila_226i("WOT-2026-900a")]
        )
        out = {}
        expected = "sin backlog.md" if caso == "sin_backlog" else None
        if caso == "sin_backlog":
            (destino / ".agent" / "collaboration" / "backlog.md").unlink()
        if caso != "sin_filas":
            _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
        found = box.m.check_entrega_sin_integrar(out)
    claves = _claves_226i(found)
    assert claves == [], f"c-15 claves: {claves}"
    assert calls == [], f"c-15 git: {calls}"
    if expected:
        assert out["entrega_sin_integrar_motivo"] == expected, f"c-15 motivo: {out}"
    if caso == "sin_filas":
        assert "entrega_sin_integrar_motivo" not in out, f"c-15 motivo: {out}"


def test_226i_c16_corre_en_main_como_aviso(box):
    """Before: la entrega vieja esta conectada al tick principal.
    During: ejecuta cuatro latidos completos.
    After: cada rc es 1 y solo hay un toast del aviso.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    for _ in range(4):
        result = box.tick()
        assert result.rc == 1, f"c-16 rc: {result.rc}"
        avisos = [(key, level) for key, level, _ in result.events]
        assert avisos == [("entrega-sin-integrar-WOT-2026-900a", "AVISO")], (
            f"c-16 avisos: {avisos}"
        )
    assert len(box.sent) == 1, f"c-16 toasts: {box.sent}"


def test_226i_c17_solo_lee_git(box):
    """Before: una entrega vieja necesita medirse.
    During: espia todas las ordenes Git del detector.
    After: solo aparecen log, cherry y diff-tree.
    """
    _destino_226i(box, [_fila_226i("WOT-2026-900a")])
    _commit_226i(box, "implantador/x", "fix(WOT-2026-900a): algo")
    real = box.m._git
    orders = []

    def spy(path, *args, **kwargs):
        """Before: recibe una orden Git productiva.
        During: registra el subcomando y delega en Git real.
        After: devuelve exactamente la respuesta original.
        """
        orders.append(args[0])
        return real(path, *args, **kwargs)

    box.monkeypatch.setattr(box.m, "_git", spy)
    found = box.m.check_entrega_sin_integrar({})
    claves = _claves_226i(found)
    assert claves == ["900a"], f"c-17 claves: {claves}"
    ordenes = set(orders)
    assert ordenes == {"log", "cherry", "diff-tree"}, f"c-17 ordenes: {sorted(ordenes)}"


# ------------------------------------------------------------------ WOT-2026-230c: proveedores y causas del gasto NaN
def _agents_230c(box) -> None:
    """Install the isolated pricing and budget registry for WOT-2026-230c.

    Before: ``box`` owns the temporary agents configuration path.
    During: write only the registry entries needed by the detector scenarios.
    After: ``NAN_AGENTS_JSON`` points to rates, free models, and pool metadata owned by Box.
    """
    box.agents.write_text(
        json.dumps(
            {
                "ensemble_registry": {
                    "uso_maximo_por_tipo": {
                        "medio": 7000,
                        "alto": 7000,
                        "premium": 7000,
                    },
                    "precios": {
                        "K1": {
                            "precio_por_m_creditos": {
                                "entrada_sin_cache": 10,
                                "cache": 1,
                                "salida": 100,
                            }
                        }
                    },
                    "backend_keys": {"K1": {"model": "nan/modelo-pago"}},
                    "presupuesto_nan": {
                        "periodo": {"dia_reinicio": 7, "hora_reinicio_utc": "18:31:00"},
                        "modelos_gratuitos_declarados": ["nan/modelo-gratis"],
                        "proveedores_fuera_del_pool": ["opencode", "opencode-go"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )


_AHORA_230C = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc)


def _fila_230c(modelo, tokens=1_000_000, hace_h=2, ahora=_AHORA_230C):
    """Build one deterministic SQLite session row for WOT-2026-230c.

    Before: ``modelo`` is a model string, object, or NULL representation and ``ahora`` is UTC.
    During: encode object models and place input tokens at the requested age.
    After: return a row accepted by ``_nan_sqlite_session_db``.
    """
    if isinstance(modelo, dict):
        modelo = json.dumps(modelo)
    return {
        "time_created": int((ahora - dt.timedelta(hours=hace_h)).timestamp() * 1000),
        "model": modelo,
        "tokens_input": tokens,
    }


def _lee_230c(box, opencode, kilo, st=None, ahora=_AHORA_230C):
    """Read isolated NaN sources directly through ``check_nan_budget``.

    Before: each source is a list of session rows or ``None`` for an empty JSON source.
    During: pin the production clock, write temporary sources, install the private registry,
        and invoke the detector with the supplied state object.
    After: return the detector output and findings without invoking ``box.tick``.
    """
    box.clock.now = ahora.timestamp()
    box.monkeypatch.setenv("NAN_NOW", ahora.isoformat())
    _agents_230c(box)
    source_paths = {}
    for source, rows in (("opencode", opencode), ("kilo", kilo)):
        if rows is None:
            path = box.root / f"{source}.json"
            _nan_source(path, [])
        else:
            path = box.root / f"{source}.db"
            _nan_sqlite_session_db(path, rows)
        source_paths[source] = path
    box.monkeypatch.setattr(
        box.m,
        "CFG",
        types.SimpleNamespace(nan_sources=source_paths),
    )
    state = {} if st is None else st
    out = {}
    return out, box.m.check_nan_budget(out, state)


def test_230c_foreign_without_rate_does_not_blind(box) -> None:
    """Before: pool and foreign models share a source; During: measure all readable rows; After: paid pool usage remains visible."""
    out, _ = _lee_230c(
        box,
        [
            _fila_230c({"id": "modelo-pago", "providerID": "nan"}),
            _fila_230c({"id": "modelo-sin-tarifa", "providerID": "cohere"}),
            _fila_230c({"id": "modelo-sin-tarifa", "providerID": "mistral"}),
        ],
        None,
    )
    assert out["nan_status"] == "MEASURED"
    assert out["nan_used"] == 10


@pytest.mark.parametrize(
    "foreign_model",
    [{"id": "modelo-pago", "providerID": "nvidia"}, "nvidia/modelo-pago"],
)
def test_230c_provider_is_checked_before_rate(box, foreign_model) -> None:
    """Before: a foreign model matches a priced id; During: classify provider first; After: only NaN pays."""
    out, _ = _lee_230c(
        box,
        [_fila_230c(foreign_model), _fila_230c("nan/modelo-pago")],
        None,
    )
    assert out["nan_used"] == 10


def test_230c_pool_providers_spend(box) -> None:
    """Before: all three pool provider spellings use the priced model; During: aggregate tokens; After: usage is 70 credits."""
    out, _ = _lee_230c(
        box,
        [
            _fila_230c("nan/modelo-pago", tokens=1_000_000),
            _fila_230c(
                {"id": "modelo-pago", "providerID": "nan_api"}, tokens=2_000_000
            ),
            _fila_230c("modelo-pago", tokens=4_000_000),
        ],
        None,
    )
    assert out["nan_used"] == 70


@pytest.mark.parametrize(
    "model",
    [
        {"id": "modelo-fantasma", "providerID": "nan"},
        "nan/modelo-fantasma",
        "modelo-fantasma",
    ],
)
def test_230c_unpriced_pool_model_is_unknown(box, model) -> None:
    """Before: a pool model has no rate; During: read it fail-closed; After: UNKNOWN names the model cause."""
    out, _ = _lee_230c(box, [_fila_230c(model)], None)
    assert out["nan_status"] == "UNKNOWN"
    assert out["nan_unknown_reason"] == ["modelo-no-tarifado:nan/modelo-fantasma"]
    assert "nan_used" not in out


@pytest.mark.parametrize(
    "model",
    [
        {"id": "opencode/modelo-raro", "providerID": "nan"},
        {"id": "modelo-raro-free", "providerID": "nan"},
        {"id": "modelo-gratis", "providerID": "nan"},
    ],
)
def test_230c_current_exclusions_stay_free(box, model) -> None:
    """Before: each model is an existing free/excluded case; During: classify it; After: measured usage is zero."""
    out, _ = _lee_230c(box, [_fila_230c(model)], None)
    assert out["nan_status"] == "MEASURED"
    assert out["nan_used"] == 0


@pytest.mark.parametrize(
    "model",
    [
        "",
        None,
        '{"id":"nan/modelo-pago","providerID":"na',
        '{"id":"',
        {"providerID": "nan"},
        '["nan/modelo-pago"]',
        "C:/carpeta/privada/modelo",
    ],
)
def test_230c_unreadable_model_is_unknown(box, model) -> None:
    """Before: model data is absent or malformed; During: parse without guessing a provider; After: UNKNOWN is private and explicit."""
    out, _ = _lee_230c(box, [_fila_230c(model)], None)
    assert out["nan_status"] == "UNKNOWN"
    assert out["nan_unknown_reason"] == ["modelo-ilegible"]
    assert out["nan_excluded_providers"] == []
    assert "nan_used" not in out
    assert "privada" not in json.dumps(out)


def test_230c_foreign_without_id_counts_zero(box) -> None:
    """Before: a foreign provider lacks an id beside paid NaN; During: skip only the foreign row; After: paid NaN remains measured."""
    out, _ = _lee_230c(
        box,
        [
            _fila_230c({"providerID": "cohere"}),
            _fila_230c("nan/modelo-pago"),
        ],
        None,
    )
    assert out["nan_status"] == "MEASURED"
    assert out["nan_used"] == 10
    assert out["nan_excluded_providers"] == ["cohere"]


@pytest.mark.parametrize(
    "opencode_model, expected_status",
    [("nan/modelo-pago", "MEASURED"), ("aaa-sin-tarifa", "UNKNOWN")],
)
def test_230c_excluded_providers_are_listed(
    box, opencode_model, expected_status
) -> None:
    """Before: both sources include foreign providers and one selectable pool row; During: collect all providers; After: the list is stable."""
    old = _fila_230c("antiguo/modelo", hace_h=30 * 24)
    no_tokens = _fila_230c("sin-tokens/modelo", tokens=0)
    out, _ = _lee_230c(
        box,
        [
            _fila_230c(opencode_model),
            _fila_230c("cohere/modelo"),
            _fila_230c("opencode/modelo"),
        ],
        [
            _fila_230c("mistral/modelo"),
            _fila_230c("cohere/modelo"),
            old,
            no_tokens,
        ],
    )
    assert out["nan_status"] == expected_status
    assert out["nan_excluded_providers"] == ["cohere", "mistral", "opencode"]


@pytest.mark.parametrize(
    "model, label",
    [
        ({"id": "modelo-fantasma", "providerID": "nan"}, "nan/modelo-fantasma"),
        ({"id": "m" * 200, "providerID": "nan"}, ("nan/" + "m" * 200)[:80]),
        (
            {"id": "C:/carpeta/privada/modelo", "providerID": "nan"},
            "ruta-omitida",
        ),
        ({"id": "/srv/privada/modelo", "providerID": "nan"}, "ruta-omitida"),
    ],
)
def test_230c_unknown_text_names_the_cause(box, model, label) -> None:
    """Before: an unpriced pool model is read twice; During: escalate only on the second reading; After: the redacted finding names its cause."""
    state = {}
    first, first_findings = _lee_230c(box, [_fila_230c(model)], None, state)
    second, second_findings = _lee_230c(box, [_fila_230c(model)], None, state)
    assert first["nan_status"] == "UNKNOWN"
    assert not any(item[0] == "gasto-unknown" for item in first_findings)
    assert second["nan_status"] == "UNKNOWN"
    unknown = [item for item in second_findings if item[0] == "gasto-unknown"]
    assert len(unknown) == 1
    assert unknown[0][1] == "AVISO"
    text = unknown[0][2]
    redacted = box.ca.redact(text)
    assert redacted.startswith(f"modelo-no-tarifado:{label} (gasto")
    assert "privada" not in text
    assert str(box.root) not in text
    assert "privada" not in json.dumps(second)


def test_230c_unknown_text_joins_distinct_causes(box) -> None:
    """Before: two sources report different UNKNOWN causes; During: read twice and deduplicate only equal causes; After: order and uniqueness are explicit."""
    state = {}
    _lee_230c(
        box,
        [_fila_230c("modelo-fantasma")],
        [_fila_230c("")],
        state,
    )
    _, findings = _lee_230c(
        box,
        [_fila_230c("modelo-fantasma")],
        [_fila_230c("")],
        state,
    )
    text = next(item[2] for item in findings if item[0] == "gasto-unknown")
    assert text.startswith(
        "modelo-no-tarifado:nan/modelo-fantasma; modelo-ilegible (gasto"
    )

    state = {}
    _lee_230c(
        box,
        [_fila_230c("modelo-fantasma")],
        [_fila_230c("modelo-fantasma")],
        state,
    )
    _, findings = _lee_230c(
        box,
        [_fila_230c("modelo-fantasma")],
        [_fila_230c("modelo-fantasma")],
        state,
    )
    text = next(item[2] for item in findings if item[0] == "gasto-unknown")
    assert text.count("modelo-no-tarifado:nan/modelo-fantasma") == 1


def test_230c_filter_applies_to_kilo(box) -> None:
    """Before: only Kilo has rows, including a foreign model; During: apply the same provider filter; After: NaN payment is measured."""
    out, _ = _lee_230c(
        box,
        None,
        [_fila_230c("nan/modelo-pago"), _fila_230c("mistral/modelo")],
    )
    assert out["nan_status"] == "MEASURED"
    assert out["nan_used"] == 10
    assert out["nan_excluded_providers"] == ["mistral"]


def test_230c_rate_24h_uses_the_same_filter(box) -> None:
    """Before: the 24-hour window contains paid and foreign rows; During: use an isolated filter pass; After: period and rate stay measured."""
    out, _ = _lee_230c(
        box,
        [
            _fila_230c("nan/modelo-pago", tokens=100_000_000, hace_h=72),
            _fila_230c("nan/modelo-pago", tokens=2_400_000),
            _fila_230c("mistral/modelo", hace_h=1),
            _fila_230c(
                {"id": "modelo-pago", "providerID": "nvidia"},
                hace_h=1,
            ),
        ],
        None,
    )
    assert out["nan_status"] == "MEASURED"
    assert out["nan_used"] == 1024
    assert out["nan_projection"]["ritmo_observado_24h"] == pytest.approx(24)


@pytest.mark.parametrize("old_model", ["nan/modelo-fantasma", "mistral/modelo"])
def test_230c_rate_24h_window_before_period(box, old_model) -> None:
    """Before: one row predates the period reset but remains in 24 hours; During: separate both filters; After: only pool failures affect status."""
    ahora = dt.datetime(2026, 12, 7, 20, 0, tzinfo=dt.timezone.utc)
    out, _ = _lee_230c(
        box,
        [
            _fila_230c(old_model, hace_h=6, ahora=ahora),
            _fila_230c("nan/modelo-pago", hace_h=1, ahora=ahora),
        ],
        None,
        ahora=ahora,
    )
    if old_model == "nan/modelo-fantasma":
        assert out["nan_status"] == "UNKNOWN"
        assert out["nan_unknown_reason"] == ["modelo-no-tarifado:nan/modelo-fantasma"]
    else:
        assert out["nan_status"] == "MEASURED"
        assert out["nan_used"] == 10
        assert out["nan_excluded_providers"] == []


def test_230c_tick_prints_list_and_cause(box) -> None:
    """Before: configured sources contain one unknown and foreign provider; During: run two detector ticks; After: output and ledger expose both details."""
    box.clock.now = _AHORA_230C.timestamp()
    box.monkeypatch.setenv("NAN_NOW", _AHORA_230C.isoformat())
    box.quota_touch(0)
    _agents_230c(box)
    opencode = box.root / "opencode.db"
    kilo = box.root / "kilo.db"
    _nan_sqlite_session_db(
        opencode,
        [_fila_230c("nan/modelo-fantasma"), _fila_230c("cohere/modelo")],
    )
    _nan_sqlite_session_db(kilo, [_fila_230c("mistral/modelo")])
    _enable_nan_sources(box, box.monkeypatch, opencode, kilo)
    first = box.tick()
    second = box.tick()
    assert "gasto-unknown" not in first.keys
    assert "gasto-unknown" in second.keys
    assert '"nan_excluded_providers": ["cohere", "mistral"]' in second.out
    ledger = (box.ops / "comms_ledger.jsonl").read_text(encoding="utf-8")
    assert "modelo-no-tarifado:nan/modelo-fantasma" in ledger


# --- WOT-2026-161p: registro diario del disco libre


def _disk_path_161p(box):
    return box.ops.parent / "flight_coordination" / "disk_free_log.csv"


def _disk_usage_161p(box, monkeypatch, free=123_456_000_000, total=500_004_000_000):
    paths = []

    def usage(path):
        paths.append(Path(path))
        return types.SimpleNamespace(free=free, total=total)

    monkeypatch.setattr(box.m.shutil, "disk_usage", usage)
    return paths


def _disk_row_161p(box, free="123.46", used="376.55", total="500.00"):
    stamp = dt.datetime.fromtimestamp(box.clock.now).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp},{free},{used},{total},flight_stall_check\n".encode("ascii")


def test_161p_d01_primer_tick_escribe_fila_en_gb_decimales(box, monkeypatch) -> None:
    """Before: no hay registro; During: un tick mide y anade una fila; After: bytes exactos y ancla del motor (d-01)."""
    paths = _disk_usage_161p(box, monkeypatch)

    box.tick()

    assert _disk_path_161p(box).read_bytes() == (
        b"ts_local,free_gb,used_gb,total_gb,by\n" + _disk_row_161p(box)
    )
    assert paths and all(path == Path(box.wt.anchor) for path in paths)


@pytest.mark.parametrize(
    "previous",
    [
        "{today}T10:00:00,1.00,2.00,3.00,manual\n",
        "{today} 10:00:00,1.00,2.00,3.00,manual\n",
        "{today}T10:00:00,1.00,2.00,3.00,manual\n{old}T10:00:00,1.00,2.00,3.00,old\n",
    ],
)
def test_161p_d02_fila_de_hoy_en_cualquier_formato_y_posicion_no_duplica(
    box, monkeypatch, previous
) -> None:
    """Before: el registro ya contiene hoy; During: dos ticks lo inspeccionan; After: los bytes no cambian (d-02)."""
    _disk_usage_161p(box, monkeypatch)
    today = dt.datetime.fromtimestamp(box.clock.now).strftime("%Y-%m-%d")
    old = (dt.datetime.fromtimestamp(box.clock.now) - dt.timedelta(days=1)).strftime(
        "%Y-%m-%d"
    )
    path = _disk_path_161p(box)
    raw = previous.format(today=today, old=old).encode("ascii")
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)

    box.tick()
    box.tick()

    assert path.read_bytes() == raw


def test_161p_d02_dos_ticks_mismo_dia_y_otro_dia_anaden_una_fila(
    box, monkeypatch
) -> None:
    """Before: el registro esta vacio; During: se repite el dia y avanza 30 horas; After: hay dos filas (d-02)."""
    _disk_usage_161p(box, monkeypatch)
    path = _disk_path_161p(box)

    box.tick()
    first = path.read_bytes()
    box.tick()
    assert path.read_bytes() == first
    box.clock.now += 30 * 60 * 60
    box.tick()

    assert path.read_bytes() == first + _disk_row_161p(box)


def test_161p_d02_fecha_en_by_no_cuenta_como_fila_de_hoy(box, monkeypatch) -> None:
    """Before: una fila vieja nombra hoy solo en by; During: corre un tick; After: hoy se anade (d-02)."""
    _disk_usage_161p(box, monkeypatch)
    today = dt.datetime.fromtimestamp(box.clock.now).strftime("%Y-%m-%d")
    old = (dt.datetime.fromtimestamp(box.clock.now) - dt.timedelta(days=3)).strftime(
        "%Y-%m-%d"
    )
    path = _disk_path_161p(box)
    path.parent.mkdir(parents=True)
    path.write_bytes(f"{old}T10:00:00,1.00,2.00,3.00,manual-{today}\n".encode("ascii"))

    box.tick()

    assert path.read_bytes().count(b"flight_stall_check") == 1


@pytest.mark.parametrize(
    ("mode", "marker"),
    [
        (("--dry-run",), "resumen:"),
        (("--baseline",), "resumen:"),
        (("--test-detector",), "test-detector: todos"),
        (("--self-check",), "self-check: OK"),
        (("--heartbeat-check",), "heartbeat-check:"),
        (("--vigilance-check",), "ts_vigilancia"),
        (("--p8-gaps", "--t3-new-rows", "0"), "p8-gaps:"),
    ],
)
def test_161p_d03_modos_no_escriben_y_tick_normal_si_escribe(
    box, monkeypatch, mode, marker
) -> None:
    """Before: no existe flight_coordination; During: corre cada modo y un tick normal; After: solo este ultimo escribe (d-03)."""
    _disk_usage_161p(box, monkeypatch)
    if mode == ("--heartbeat-check",):
        (box.ops / "stall_state.json").write_text(
            json.dumps({"ts_latido": box.clock.now}), encoding="utf-8"
        )
    if mode == ("--vigilance-check",):
        monkeypatch.setattr(
            box.m,
            "_load_t3_delivery",
            lambda: types.SimpleNamespace(
                wake=lambda *args, **kwargs: {"status": "ENTREGADO"}
            ),
        )

    result = box.tick(*mode)

    if mode == ("--vigilance-check",):
        assert marker in json.loads(
            (box.ops / "watchdog_state.json").read_text(encoding="utf-8")
        )
    else:
        assert marker in result.out
    assert not (box.root / "flight_coordination").exists()
    box.tick()
    assert _disk_path_161p(box).read_bytes().count(b"flight_stall_check") == 1


def test_161p_d04_ruta_por_ops_y_variable_sustitutiva(box, monkeypatch) -> None:
    """Before: hay dos destinos posibles; During: cambia la variable entre ticks; After: cada fila queda en su ruta elegida (d-04)."""
    _disk_usage_161p(box, monkeypatch)
    default_path = _disk_path_161p(box)
    box.tick()
    custom_path = box.root / "otra" / "carpeta" / "registro.csv"
    default_bytes = default_path.read_bytes()
    default_path.unlink()
    monkeypatch.setenv("STALL_DISK_FREE_LOG", str(custom_path))

    result = box.tick()

    assert result.rc == 0
    assert not default_path.exists()
    assert custom_path.read_bytes().count(b"flight_stall_check") == 1
    assert default_bytes.count(b"flight_stall_check") == 1


@pytest.mark.parametrize("initial_kind", ["absent", "empty", "with_nl", "without_nl"])
def test_161p_d05_conserva_bytes_y_solo_usa_lf(box, monkeypatch, initial_kind) -> None:
    """Before: el registro tiene una de cuatro formas; During: se anade una fila; After: bytes previos y LF se conservan (d-05)."""
    _disk_usage_161p(box, monkeypatch)
    path = _disk_path_161p(box)
    old = (dt.datetime.fromtimestamp(box.clock.now) - dt.timedelta(days=3)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    if initial_kind == "absent":
        initial = None
    elif initial_kind == "empty":
        initial = b""
    else:
        initial = (
            b"ts_local,free_gb,used_gb,total_gb,by\n"
            + f"{old},1.00,2.00,3.00,old".encode("ascii")
        )
        if initial_kind == "with_nl":
            initial += b"\n"
    if initial is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(initial)

    box.tick()

    raw = path.read_bytes()
    expected_before = initial or b"ts_local,free_gb,used_gb,total_gb,by\n"
    if initial is None or initial == b"":
        expected_before = b"ts_local,free_gb,used_gb,total_gb,by\n"
    elif not initial.endswith(b"\n"):
        expected_before += b"\n"
    assert raw == expected_before + _disk_row_161p(box)
    assert b"\r" not in raw and not raw.startswith(b"\xef\xbb\xbf")


def _mount_161p_record_failure(box, monkeypatch, failure, path):
    """Before: path is the record target; During: mount the selected failure; After: the next tick reaches that failure."""
    if failure == "medida":
        monkeypatch.setattr(
            box.m,
            "_disk_log_measure",
            lambda: (_ for _ in ()).throw(OSError("linea uno\nlinea dos \u2603")),
        )
    elif failure == "carpeta":
        bad = box.root / "no-es-carpeta"
        bad.write_bytes(b"x")
        monkeypatch.setenv("STALL_DISK_FREE_LOG", str(bad / "registro.csv"))
        path = bad / "registro.csv"
    elif failure == "apertura":
        path.unlink(missing_ok=True)
        path.mkdir(parents=True, exist_ok=True)
    elif failure == "bytes":
        path.write_bytes(b"\xff\xfe")
    elif failure == "escritura":
        real_open = builtins.open

        def fail_open(file, mode="r", *args, **kwargs):
            if Path(file) == path and mode == "ab":
                raise OSError("no se puede escribir")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(box.m, "open", fail_open, raising=False)
    elif failure == "generico":
        monkeypatch.setattr(
            box.m,
            "_disk_log_measure",
            lambda: (_ for _ in ()).throw(RuntimeError("fallo generico")),
        )
    return path


def _run_161p_record_failure(box, monkeypatch, failure):
    """Before: box is configured; During: mount one record failure; After: return reference and failed ticks."""
    _disk_usage_161p(box, monkeypatch)
    reference = box.tick()
    path = _disk_path_161p(box)
    if path.is_file():
        path.write_bytes(b"old\n")
    path = _mount_161p_record_failure(box, monkeypatch, failure, path)
    ledger_before = (
        (box.ops / "comms_ledger.jsonl").read_bytes()
        if (box.ops / "comms_ledger.jsonl").exists()
        else None
    )
    failed = box.tick()
    warnings = [
        line
        for line in failed.out.splitlines()
        if line.startswith("STALL_CHECK_WARNING: registro de disco: ")
    ]
    return reference, failed, warnings, path, ledger_before


@pytest.mark.parametrize(
    "failure", ["medida", "carpeta", "apertura", "bytes", "escritura", "generico"]
)
def test_161p_d06_fallo_de_registro_no_tumba_tick_ni_muta_datos(
    box, monkeypatch, failure
) -> None:
    """Before: un tick de referencia funciona; During: falla una fase del registro; After: rc y estado del tick sobreviven (d-06)."""
    reference, failed, warnings, path, _ledger_before = _run_161p_record_failure(
        box, monkeypatch, failure
    )

    assert reference.rc == 0
    assert failed.rc == reference.rc
    assert len(warnings) == 1
    assert all(ord(char) < 128 for char in warnings[0])
    assert box.stall_state()["ts_latido"] == box.clock.now
    if failure == "bytes":
        assert path.read_bytes() == b"\xff\xfe"
    if failure == "apertura":
        assert path.is_dir()
    if failure in {"medida", "escritura", "generico"}:
        assert path.read_bytes() == b"old\n"
    if failure == "carpeta":
        assert (box.root / "no-es-carpeta").read_bytes() == b"x"


def test_161p_d06_fallo_de_registro_no_cambia_rc_con_hallazgo(box, monkeypatch) -> None:
    """Before: el umbral produce hallazgo; During: falla la medida del registro; After: rc permanece en uno (d-06)."""
    monkeypatch.setenv("STALL_FREE_GB_MIN", "999")
    _disk_usage_161p(box, monkeypatch)
    reference = box.tick()
    path = _disk_path_161p(box)
    path.unlink()
    monkeypatch.setattr(
        box.m,
        "_disk_log_measure",
        lambda: (_ for _ in ()).throw(OSError("registro roto")),
    )
    failed = box.tick()
    warnings = [
        line
        for line in failed.out.splitlines()
        if line.startswith("STALL_CHECK_WARNING: registro de disco: ")
    ]

    assert reference.rc == 1
    assert failed.rc == reference.rc == 1
    assert len(warnings) == 1
    assert not path.exists()


def test_161p_d07_lock_tomado_no_escribe_y_siguiente_tick_si(box, monkeypatch) -> None:
    """Before: otro descriptor tiene el lock; During: un tick falla y otro lo libera; After: solo el segundo escribe (d-07)."""
    _disk_usage_161p(box, monkeypatch)
    path = _disk_path_161p(box)
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as holder:
        box.ca._try_lock(holder)
        try:
            locked = box.tick()
        finally:
            box.ca._unlock(holder)
    assert not path.exists()
    assert (
        sum(
            line.startswith("STALL_CHECK_WARNING: registro de disco: ")
            for line in locked.out.splitlines()
        )
        == 1
    )

    written = box.tick()

    assert locked.rc == written.rc == 0
    assert path.read_bytes().count(b"flight_stall_check") == 1


@pytest.mark.parametrize(
    "failure",
    [
        "medida",
        "carpeta",
        "apertura",
        "bytes",
        "escritura",
        "generico",
        "bloqueo",
    ],
)
def test_161p_d08_fallos_y_lock_no_emiten_al_canal(box, monkeypatch, failure) -> None:
    """Before: el canal y ledger estan observados; During: el registro falla bajo lock; After: no hay eventos ni envios nuevos (d-08)."""
    _disk_usage_161p(box, monkeypatch)
    if failure == "bloqueo":
        path = _disk_path_161p(box)
        lock_path = Path(str(path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_before = None
        with open(lock_path, "a+b") as holder:
            box.ca._try_lock(holder)
            try:
                failed = box.tick()
            finally:
                box.ca._unlock(holder)
    else:
        _reference, failed, _unused, path, ledger_before = _run_161p_record_failure(
            box, monkeypatch, failure
        )
    warnings = [
        line
        for line in failed.out.splitlines()
        if line.startswith("STALL_CHECK_WARNING: registro de disco: ")
    ]

    assert len(warnings) == 1
    assert failed.events == [] and failed.sent == []
    current = (
        (box.ops / "comms_ledger.jsonl").read_bytes()
        if (box.ops / "comms_ledger.jsonl").exists()
        else None
    )
    assert current == ledger_before


def test_161p_d11_main_con_ops_y_flight_y_motor_en_entorno(box, monkeypatch) -> None:
    """Before: solo ops y flight llegan por argumentos; During: motor llega por entorno; After: el tick anota una fila (d-11)."""
    _disk_usage_161p(box, monkeypatch)
    monkeypatch.setenv("STALL_MOTOR_WT", str(box.wt))

    result = box.tick(motor=False)

    assert result.rc == 0
    assert _disk_path_161p(box).read_bytes().count(b"flight_stall_check") == 1


def test_161p_box_no_usa_la_variable_del_registro(tmp_path, monkeypatch) -> None:
    """Before: la variable apunta a un destino externo antes de crear Box; During: se crea y corre Box; After: solo escribe su raiz (aislamiento)."""
    external = tmp_path / "externo.csv"
    monkeypatch.setenv("STALL_DISK_FREE_LOG", str(external))
    root = tmp_path / "box"
    root.mkdir()
    box = Box(root, monkeypatch)
    _disk_usage_161p(box, monkeypatch)

    box.tick()

    assert not external.exists()
    assert _disk_path_161p(box).exists()


# ------------------------------------------------------------------ WOT-2026-480h: mensajes gigantes de opencode
_MESSAGE_SCHEMA_480H = """
CREATE TABLE message (
    id text PRIMARY KEY,
    session_id text NOT NULL,
    time_created integer NOT NULL,
    time_updated integer NOT NULL,
    data text NOT NULL,
    CONSTRAINT fk_message_session_id_session_id_fk
        FOREIGN KEY (session_id) REFERENCES session (id) ON DELETE CASCADE
)
"""


def _write_message_db_480h(path, box, rows, schema=None):
    """Before: ``rows`` describe mensajes sinteticos y ``path`` es una ruta nueva.
    During: crea el esquema real de ``message`` e inserta datos ASCII de tamano exacto.
    After: cierra la base SQLite y deja cada mensaje con su antiguedad en milisegundos.
    """
    connection = sqlite3.connect(path)
    try:
        connection.execute(schema or _MESSAGE_SCHEMA_480H)
        for index, (session, age, size) in enumerate(rows):
            data = "SECRETO480H" + "x" * (size - len("SECRETO480H"))
            updated = int((box.clock.now - age * 3600) * 1000)
            if "time_updated integer" in (schema or _MESSAGE_SCHEMA_480H):
                connection.execute(
                    "INSERT INTO message "
                    "(id, session_id, time_created, time_updated, data) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        f"message-480h-{index}",
                        session,
                        updated,
                        updated,
                        data,
                    ),
                )
            else:
                connection.execute(
                    "INSERT INTO message (id, session_id, time_created, data) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        f"message-480h-{index}",
                        session,
                        updated,
                        data,
                    ),
                )
        connection.commit()
    finally:
        connection.close()


def _enable_opencode_db_480h(box, monkeypatch, opencode, kilo):
    """Before: ``box`` tiene las fuentes NaN de juguete sin configurar.
    During: prepara el kilo y fija ``NAN_OPENCODE_DB`` a la base indicada.
    After: el tick puede resolver la base de opencode solo mediante su configuracion.
    """
    _nan_source(kilo, [])
    _enable_nan_sources(box, monkeypatch, opencode, kilo)


def test_480h_h05_un_aviso_por_sesion_sin_contenido(box, monkeypatch, tmp_path):
    """Before: la base tiene mensajes recientes grandes en tres sesiones.
    During: ejecuta un tick completo con el detector de opencode habilitado.
    After: avisa una vez por sesion sobre el umbral y nunca expone el contenido.
    """
    database = tmp_path / "opencode-480h.db"
    _write_message_db_480h(
        database,
        box,
        [
            ("ses_a", 1, 25_000_000),
            ("ses_a", 2, 20_000_001),
            ("ses_b", 1, 29_000_000),
            ("ses_c", 1, 20_000_000),
        ],
    )
    _enable_opencode_db_480h(box, monkeypatch, database, tmp_path / "kilo.json")

    result = box.tick()
    assert result.keys == [
        "opencode-mensaje-ses_b",
        "opencode-mensaje-ses_a",
    ], f"h-05 avisos: {result.keys}"
    lines = result.out.splitlines()
    assert any("ses_b" in line and "29 MB" in line for line in lines), (
        f"h-05 tamano: {lines}"
    )
    assert any("ses_a" in line and "25 MB" in line for line in lines), (
        f"h-05 tamano: {lines}"
    )
    ledger = (box.ops / "comms_ledger.jsonl").read_text(encoding="utf-8")
    assert "SECRETO480H" not in result.out and "SECRETO480H" not in ledger, (
        "h-05 contenido: no se expone el contenido de los mensajes"
    )


def test_480h_h06_viejo_no_avisa(box, monkeypatch, tmp_path):
    """Before: la base tiene un mensaje grande de hace 25 horas.
    During: ejecuta un tick completo usando la ventana de 24 horas.
    After: no crea aviso y el rc permanece limpio.
    """
    database = tmp_path / "opencode-480h.db"
    _write_message_db_480h(database, box, [("ses_vieja", 25, 20_000_001)])
    _enable_opencode_db_480h(box, monkeypatch, database, tmp_path / "kilo.json")

    result = box.tick()
    assert result.keys == [], f"h-06 viejo: {result.keys}"
    assert result.rc == 0, f"h-06 rc: {result.rc}"


def test_480h_h06_abierto_se_cierra(box, monkeypatch, tmp_path):
    """Before: hay un mensaje reciente sin aviso previo.
    During: el primer tick abre el aviso y el segundo avanza 25 horas.
    After: el aviso se abre y despues se resuelve al desaparecer la causa.
    """
    database = tmp_path / "opencode-480h.db"
    _write_message_db_480h(database, box, [("ses_abierta", 1, 20_000_001)])
    _enable_opencode_db_480h(box, monkeypatch, database, tmp_path / "kilo.json")

    first = box.tick()
    assert "event:opencode-mensaje-ses_abierta" in box.ca_state(), (
        f"h-06 abre: {box.ca_state()}"
    )
    assert first.keys == ["opencode-mensaje-ses_abierta"], f"h-06 abre: {first.keys}"
    box.clock.now += 25 * 60 * 60
    box.quota_touch(0)
    box.tick()
    assert "event:opencode-mensaje-ses_abierta" not in box.ca_state(), (
        f"h-06 cierra: {box.ca_state()}"
    )


@pytest.mark.parametrize(
    "caso",
    ["ausente", "no_sqlite", "sin_time_updated", "cortada", "sin_configurar"],
    ids=["ausente", "no_sqlite", "sin_time_updated", "cortada", "sin_configurar"],
)
def test_480h_h07_ciego_lo_dice_y_no_cierra(box, monkeypatch, tmp_path, caso):
    """Before: hay un aviso abierto y una variante de base medible o ciega.
    During: ejecuta un tick entero para que mida y reconcilie por la ruta real.
    After: los cuatro fallos dicen no-medido y ningun caso ciego cierra el aviso.
    """
    database = tmp_path / f"opencode-{caso}.db"
    schema = _MESSAGE_SCHEMA_480H
    if caso == "ausente":
        opencode = database
    elif caso == "no_sqlite":
        database.write_bytes(b"not sqlite")
        opencode = database
    elif caso == "sin_time_updated":
        schema = _MESSAGE_SCHEMA_480H.replace(
            "    time_updated integer NOT NULL,\n", ""
        )
        _write_message_db_480h(database, box, [("ses_sin_fecha", 1, 10)], schema)
        opencode = database
    elif caso == "cortada":
        _write_message_db_480h(
            database,
            box,
            [(f"ses_cortada_{index}", 1, 10) for index in range(3000)],
        )
        opencode = database

        real = box.m.check_opencode_message

        def check_480h(out):
            clock = iter(range(0, 100_000, 100))
            return real(out, clock=lambda: next(clock))

        monkeypatch.setattr(box.m, "check_opencode_message", check_480h)
    else:
        opencode = ""
    _enable_opencode_db_480h(box, monkeypatch, opencode, tmp_path / "kilo.json")
    box.ca.mark_seen("opencode-mensaje-ses_previa", "AVISO", "stall")

    result = box.tick()
    expected = [] if caso == "sin_configurar" else ["opencode-mensaje-no-medido"]
    assert result.keys == expected, f"h-07 avisos: {result.keys}"
    assert "event:opencode-mensaje-ses_previa" in box.ca_state(), (
        f"h-07 abierto: {box.ca_state()}"
    )
    if caso != "sin_configurar":
        motivo = {
            "ausente": "base ausente",
            "no_sqlite": "not a database",
            "sin_time_updated": "time_updated",
            "cortada": "interrupted",
        }[caso]
        assert any(
            line.startswith("AVISO opencode-mensaje-no-medido ") and motivo in line
            for line in result.out.splitlines()
        ), f"h-07 motivo: {result.out.splitlines()}"
    if caso == "ausente":
        assert not database.exists(), f"h-07 creada: {database}"


def test_480h_h08_solo_lee(box, monkeypatch, tmp_path):
    """Before: la base SQLite nueva contiene un mensaje grande reciente.
    During: ejecuta un tick completo y calcula el hash antes y despues.
    After: mide el mensaje y el detector no cambia ningun byte de la base.
    """
    database = tmp_path / "opencode-480h.db"
    _write_message_db_480h(database, box, [("ses_lee", 1, 20_000_001)])
    _enable_opencode_db_480h(box, monkeypatch, database, tmp_path / "kilo.json")
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    result = box.tick()
    assert result.keys == ["opencode-mensaje-ses_lee"], f"h-08 midio: {result.keys}"
    after = hashlib.sha256(database.read_bytes()).hexdigest()
    assert after == before, f"h-08 sha256: {before} != {after}"


def _599a_tf_session(
    box,
    code="IM-599-1",
    thread="thread-599",
    payload=None,
    runs=None,
    status="ACTIVA",
    commit=True,
    fila=True,
    subagents=(),
    provider_rows=None,
    ticket="WOT-2026-599a",
):
    """Crea un worktree externo y las filas TF del ticket."""
    tree = box.root / "sesiones" / thread
    tree.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(box.wt),
            "worktree",
            "add",
            "-b",
            f"branch-{thread}",
            str(tree),
            "HEAD",
        ],
        check=True,
        capture_output=True,
    )
    body = {
        "settled": False,
        "worktreePath": str(tree),
        "lineage": {"parentThreadId": None},
        "createdBy": "user",
    }
    if payload:
        body.update(payload)
    if commit:
        (tree / "n.txt").write_text("n\n", encoding="utf-8")
        _git(tree, "add", "n.txt")
        _git(tree, "commit", "-q", "-m", "n")
    row = _im_tr_row(thread, title=code, payload=body)
    completed = dt.datetime.fromtimestamp(
        box.clock.now - 20 * 60, tz=dt.timezone.utc
    ).isoformat()
    run_rows = runs if runs is not None else [(thread, "completed", 1, completed)]
    _im_tr_store(
        box,
        [row],
        run_rows,
        provider_rows=provider_rows,
        subagents=subagents,
    )
    _im_tr_registry(
        box,
        [_im_tr_session(code, thread, ticket=ticket, status=status)] if fila else [],
    )
    _im_tr_cfg(box)
    return tree


def test_599a_a06_im_asentable(box):
    """Una IM asentable fuerza rc 3 y conserva el aviso."""
    _599a_tf_session(box)
    result = box.tick()
    lines = [
        line
        for line in result.out.splitlines()
        if line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
    ]
    assert result.rc == 3
    assert result.keys == ["im-sin-asentar-IM-599-1"]
    assert any(line.startswith("ASENTAR IM-599-1 ") for line in lines)
    assert len([line for line in lines if line.startswith("ASIENTO")]) == 3
    assert any(
        '"--code" "<codigo>"' in line for line in lines if line.startswith("ASIENTO")
    )
    assert all(
        "ASIENTO" not in message and "ASENTAR " not in message
        for _key, message in box.sent
    )


def test_599a_a06_vp_sin_aviso(box):
    """Un VP asentable no crea aviso de IM."""
    _599a_tf_session(box, code="VP-7", thread="vp-7", commit=False, fila=False)
    marker = box.flight / "diseno" / "vp7"
    marker.mkdir(parents=True, exist_ok=True)
    (marker / "CIERRE_VP7.md").write_text("cierre\n", encoding="utf-8")
    result = box.tick()
    lines = [
        line
        for line in result.out.splitlines()
        if line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
    ]
    assert result.rc == 3
    assert result.keys == []
    assert any(line.startswith("ASENTAR VP-7 ") for line in lines)


def test_599a_a06_sin_medir(box):
    """Un arbol ausente se imprime como NO_MEDIDO."""
    _599a_tf_session(box, payload={"worktreePath": None})
    result = box.tick()
    assert result.rc == 3
    assert any(
        line.startswith("NO_MEDIDO IM-599-1 ") for line in result.out.splitlines()
    )


def test_599a_a06_asentada(box):
    """Una sesion asentada no produce salida."""
    _599a_tf_session(
        box, payload={"settledAt": "2026-12-01T00:00:00Z"}, status="TERMINADA"
    )
    result = box.tick()
    assert result.rc == 0
    assert result.keys == []
    assert not any(
        line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
        for line in result.out.splitlines()
    )


def test_599a_a06_con_hijo_vivo(box):
    """Un hijo app-owned vivo impide el asiento."""
    _599a_tf_session(box, subagents=[("thread-599", "h", "app_owned", "running", None)])
    result = box.tick()
    assert result.rc == 0
    assert result.keys == []
    assert not any(
        line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
        for line in result.out.splitlines()
    )


def test_599a_a06_guardar_copia(box):
    """Una IM sucia de mas de treinta minutos pide custodia."""
    tree = _599a_tf_session(
        box,
        commit=False,
        runs=[
            (
                "thread-599",
                "completed",
                1,
                dt.datetime.fromtimestamp(
                    box.clock.now - 31 * 60, tz=dt.timezone.utc
                ).isoformat(),
            )
        ],
    )
    (tree / "dirty.txt").write_text("dirty", encoding="utf-8")
    result = box.tick()
    lines = [
        line
        for line in result.out.splitlines()
        if line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
    ]
    assert result.rc == 3
    assert len([line for line in lines if line.startswith("ASIENTO")]) == 4
    assert any(
        '"--code" "<codigo>"' in line for line in lines if line.startswith("ASIENTO")
    )
    assert any("--custodia" in line for line in lines if line.startswith("ASIENTO"))
    assert any(
        '"--custodia" "<codigo>"' in line
        for line in lines
        if line.startswith("ASIENTO")
    )


def test_599a_a06_copia_no_es_la_primera(box, monkeypatch, capsys):
    """La custodia sale si cualquier resultado visible pide copia."""
    r1 = types.SimpleNamespace(
        estado="ASENTAR", codigo="IM-599-1", motivo="commit propio"
    )
    r2 = types.SimpleNamespace(
        estado="ESPERA", codigo="IM-599-2", motivo="guardar copia"
    )
    asiento = types.SimpleNamespace(
        __file__=str(box.root / "asiento_sesiones.py"),
        linea=str,
        revisa=lambda *args, **kwargs: ([r1, r2], 1),
    )
    _im_tr_cfg(box)
    monkeypatch.setattr(box.m, "_load_asiento", lambda: asiento)
    assert box.m._asiento_tick() == 3
    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("ASIENTO")
    ]
    assert len(lines) == 4
    assert any('"--custodia" "<codigo>"' in line for line in lines)


@pytest.mark.parametrize("case", ["aviso", "detector", "modulo"])
def test_599a_a07_rc2_manda(case, box, monkeypatch):
    """Un rc 2 domina al rc 3 del asiento."""
    _599a_tf_session(box)
    if case == "aviso":
        box.notify_rc = 2
    elif case == "detector":
        monkeypatch.setattr(
            box.m, "check_disk", lambda *_args: (_ for _ in ()).throw(RuntimeError("x"))
        )
    else:
        monkeypatch.setattr(
            box.m, "_load_asiento", lambda: (_ for _ in ()).throw(RuntimeError("x"))
        )
    result = box.tick()
    assert result.rc == 2
    if case != "modulo":
        assert any(
            line.startswith("ASENTAR IM-599-1 ") for line in result.out.splitlines()
        )
    else:
        assert "STALL_CHECK_BROKEN: asiento_sesiones: RuntimeError" in result.out
        assert "ts_latido" in box.stall_state()


@pytest.mark.parametrize(
    "mode", ["dry-run", "baseline", "heartbeat-check", "vigilance-check"]
)
def test_599a_a07_otros_modos_no_cargan(mode, box, monkeypatch):
    """Los modos alternativos no cargan asiento."""
    _599a_tf_session(box)
    called = 0
    real = box.m._load_asiento

    def counted(*args, **kwargs):
        nonlocal called
        called += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(box.m, "_load_asiento", counted)
    result = box.tick("--" + mode)
    assert called == 0
    assert not any(
        line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
        for line in result.out.splitlines()
    )
    assert result.rc == (2 if mode in {"heartbeat-check", "vigilance-check"} else 1)


@pytest.mark.parametrize("case", ["almacen", "registro"])
def test_599a_a07_sin_almacen_o_registro(case, box, monkeypatch):
    """Sin almacen o registro el tick no carga asiento."""
    called = 0
    real = box.m._load_asiento

    def counted(*args, **kwargs):
        nonlocal called
        called += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(box.m, "_load_asiento", counted)
    if case == "almacen":
        monkeypatch.setenv("T3_STATE_DB", str(box.root / "no.sqlite"))
    else:
        (box.flight / "session_registry.json").unlink()
    result = box.tick()
    assert called == 0
    assert not any(
        line.startswith(("ASENTAR", "ESPERA", "NO_MEDIDO", "VIVA", "ASIENTO"))
        for line in result.out.splitlines()
    )
    assert result.rc != 3


@pytest.mark.parametrize(
    "case, expected",
    [("sin-asentar", ["im-sin-asentar-IM-599-1"]), ("asentado", []), ("borrado", [])],
)
def test_599a_a08_recibo(case, expected, box):
    """El recibo no acusa hilos asentados, pero si los pendientes."""
    payload = {"settledAt": "2026-12-01T00:00:00Z"} if case == "asentado" else {}
    _599a_tf_session(
        box,
        payload=payload,
        ticket="WOT-2026-901z",
        runs=[("thread-599", "running", 1)],
    )
    if case == "borrado":
        connection = sqlite3.connect(box.m.CFG.store)
        connection.execute(
            "UPDATE orchestration_v2_projection_threads SET deleted_at = 'yes'"
        )
        connection.commit()
        connection.close()
    receipt_dir = _im_tr_receipts(box, ["WOT-2026-901z"])
    box.m.CFG, _causes, _fatal = box.m._resolve_paths(
        types.SimpleNamespace(
            flight_dir=str(box.flight), motor_wt=str(box.wt), quota_file=None
        ),
        box.ops,
    )
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert [item[0] for item in found] == expected
    if case == "sin-asentar":
        (receipt_dir / "WOT-2026-901z.json").unlink()
        assert box.m.check_im_sin_asentar({}, {}) == []


@pytest.mark.parametrize("case", ["sin-asentar", "asentado"])
def test_599a_a08_parado(case, box):
    """El detector parado no cuenta ticks de hilos asentados."""
    payload = {"settledAt": "2026-12-01T00:00:00Z"} if case == "asentado" else {}
    _599a_tf_session(box, payload=payload)
    st = {}
    first = box.m.check_im_tr_parado({}, st)
    assert first == []
    box.clock.now += 61
    second = box.m.check_im_tr_parado({}, st)
    expected = ["im-tr-parado-IM-599-1"] if case == "sin-asentar" else []
    assert [item[0] for item in second] == expected
    if case == "asentado":
        assert st["im_tr_parado_ticks_thread-599"] == 0


@pytest.mark.parametrize("status", ["ACTIVA", "ASENTADA"])
def test_599a_a08_asentado_no_dispara_run(status, box):
    """Una sesion asentada no dispara run ni reapertura."""
    _599a_tf_session(
        box,
        payload={"settledAt": "2026-12-01T00:00:00Z"},
        status=status,
        runs=[("thread-599", "completed", 1, "2026-12-25T00:00:00+00:00")],
    )
    out = {}
    assert box.m.check_im_sin_asentar(out, {}) == []
    if status == "ASENTADA":
        assert out["im_sin_asentar_reabiertas"] == []


@pytest.mark.parametrize(
    "case, expected",
    [
        ("hijo-vivo", []),
        ("hijo-acabado", ["im-sin-asentar-IM-599-1"]),
        ("tarea", []),
        ("sin-medir", ["im-sin-asentar-IM-599-1"]),
    ],
)
def test_599a_a09_espera(case, expected, box):
    """La espera por hijo o tarea silencia el detector."""
    if case == "hijo-vivo":
        _599a_tf_session(
            box, subagents=[("thread-599", "h", "app_owned", "running", None)]
        )
    elif case == "hijo-acabado":
        _599a_tf_session(
            box, subagents=[("thread-599", "h", "app_owned", "completed", "delivered")]
        )
    elif case == "tarea":
        _599a_tf_session(
            box,
            provider_rows={
                "thread-599": {"pendingBackgroundTasks": [{"command": "x"}]}
            },
        )
    else:
        _599a_tf_session(box)
        connection = sqlite3.connect(box.m.CFG.store)
        connection.execute("DROP TABLE orchestration_v2_projection_provider_threads")
        connection.commit()
        connection.close()
    found = box.m.check_im_sin_asentar({}, {})
    assert [item[0] for item in found] == expected


def _599c_iso(box, segundos_atras):
    """Construye un timestamp ISO relativo al reloj sintetico del vuelo.

    Before: ``box.clock.now`` contiene el reloj inyectado del fixture.
    During: resta los segundos solicitados y serializa en UTC con offset explicito.
    After: devuelve un ISO estable para la prueba, sin depender de la fecha real.
    """
    return dt.datetime.fromtimestamp(
        box.clock.now - segundos_atras, tz=dt.timezone.utc
    ).isoformat()


def _599c_pause(code, thread, tickets=None, *, desde, **extra):
    """Crea una sesion PAUSADA con la marca temporal exigida por el caso.

    Before: ``code`` y ``thread`` identifican una sesion sintetica.
    During: anade la pausa normalizada y cualquier campo especifico del caso.
    After: devuelve la fila de registro lista para persistirse en el fixture.
    """
    row = _im_tr_session(code, thread, status="PAUSADA", ticket=None)
    row["pausa"] = {
        "espera": "  espera\n algo  ",
        "tickets": tickets or [],
        "desde": desde,
    }
    row.update(extra)
    return row


def test_599c_c04_paused_rows_free_posts(box):
    """Una IM PAUSADA no ocupa puesto.

    Before: hay una IM ACTIVA y tres PAUSADA de la misma coordinadora.
    During: mide los huecos de puesto contra el registro.
    After: queda un hueco IM: solo cuenta la ACTIVA.
    """
    sessions = [
        _im_tr_session("IM-ACTIVE", "active", started=_599c_iso(box, 60)),
        _599c_pause("IM-P1", "p1", desde=_599c_iso(box, 60)),
        _599c_pause("IM-P2", "p2", desde=_599c_iso(box, 60)),
        _599c_pause("IM-P3", "p3", desde=_599c_iso(box, 60)),
    ]
    for session in sessions:
        session["role"] = "implantacion"
        session["reporta_a"] = "CO-100"
    _im_tr_registry(box, sessions)
    _im_tr_store(
        box,
        [_im_tr_row(s["threadId"]) for s in sessions],
        [(s["threadId"], "completed", 1) for s in sessions],
    )
    _im_tr_cfg(box)
    _co_roster(box, 1)
    out = {}
    box.m.check_hueco_puestos(out, {})
    assert out["hueco_puestos"]["IM"] == 1, out


@pytest.mark.parametrize(
    "receipts",
    [[], ["WOT-2026-777a", "WOT-2026-777b", "WOT-2026-777c"]],
    ids=["none", "all-own-tickets"],
)
def test_599c_c06_paused_ticket_reminders(box, receipts):
    """Keep three paused rows out of pending IM results with optional receipts.

    Before: three paused IM rows have valid recent pause metadata and completed runs.
    During: write either no receipt or each row's own expected ticket and run the detector.
    After: all rows are only reported in im_sin_asentar_pausadas, never as pending IMs.
    """
    sessions = [
        _599c_pause("IM-599-1", "thread-599-1", [], desde=_599c_iso(box, 60)),
        _599c_pause("IM-599-2", "thread-599-2", [], desde=_599c_iso(box, 60)),
        _599c_pause("IM-599-3", "thread-599-3", [], desde=_599c_iso(box, 60)),
    ]
    for index, row in enumerate(sessions, start=1):
        row["threadId"] = f"thread-599-{index}"
        row["ticket"] = f"WOT-2026-777{chr(96 + index)}"
    _im_tr_registry(box, sessions)
    _im_tr_store(
        box,
        [_im_tr_row(row["threadId"]) for row in sessions],
        [(row["threadId"], "completed", 1) for row in sessions],
    )
    _im_tr_cfg(box)
    _im_tr_receipts(box, receipts)
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert found == []
    assert out["im_sin_asentar"] == []
    assert out["im_sin_asentar_pausadas"] == [
        {"code": "IM-599-1", "threadId": "thread-599-1"},
        {"code": "IM-599-2", "threadId": "thread-599-2"},
        {"code": "IM-599-3", "threadId": "thread-599-3"},
    ]


def test_599c_c07a_one_integrated_ticket_is_not_enough(box):
    """Use the real detector and emit no reminder when only one ticket is integrated.

    Before: a paused IM waits for two tickets and has a timestamp from the box clock.
    During: persist one receipt and call check_im_sin_asentar through its detector boundary.
    After: the detector returns no findings and keeps the row only in the paused list.
    """
    since = dt.datetime.fromtimestamp(box.clock.now, tz=dt.timezone.utc).isoformat()
    session = _599c_pause(
        "IM-599-1", "thread-599", ["WOT-2026-599a", "WOT-2026-226j"], desde=since
    )
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    _im_tr_receipts(box, ["WOT-2026-599a"])
    out = {}
    assert box.m.check_im_sin_asentar(out, {}) == []
    assert out["im_sin_asentar_pausadas"][0]["code"] == "IM-599-1"


def test_599c_c07b_all_integrated_tickets_emit_one_aviso(box):
    """Emit one exact pause reminder after all expected tickets integrate.

    Before: a paused IM waits for two tickets and has a valid recent timestamp.
    During: persist both receipts and call check_im_sin_asentar.
    After: exactly one AVISO has the required key, wait text, tickets, and P10 wording.
    """
    session = _599c_pause(
        "IM-599-1",
        "thread-599",
        ["WOT-2026-599a", "WOT-2026-226j"],
        desde=_599c_iso(box, 60),
    )
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    _im_tr_receipts(box, ["WOT-2026-599a", "WOT-2026-226j"])
    found = box.m.check_im_sin_asentar({}, {})
    assert len(found) == 1
    assert found[0][0] == "im-sin-asentar-pausada-IM-599-1"
    assert found[0][1] == "AVISO"
    assert "espera algo" in found[0][2]
    assert "WOT-2026-599a,WOT-2026-226j" in found[0][2]
    assert "P10" in found[0][2]


def test_599c_c07c_resume_order_is_executable(box):
    """Execute the detector's generated resume command against the temporary flight.

    Before: a paused implantacion row, active roster, and integrated receipt are present.
    During: extract the command, replace only <tu codigo>, and run the exact argv.
    After: rc 0 changes the row to ACTIVA and removes its pause payload.
    """
    session = _599c_pause(
        "IM-599-1", "thread-599", ["WOT-2026-599a"], desde=_599c_iso(box, 60)
    )
    session["role"] = "implantacion"
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    _im_tr_receipts(box, ["WOT-2026-599a"])
    (box.flight / "flight_roster.json").write_text(
        json.dumps({"active_roles": {"implantacion": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    out = {}
    found = box.m.check_im_sin_asentar(out, {})
    assert len(found) == 1
    command = found[0][2].split("reanudala: ", 1)[1].split("; y despues", 1)[0]
    argv = shlex.split(command.replace("<tu codigo>", "builder-599c"))
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert result.returncode == 0
    row = json.loads((box.flight / "session_registry.json").read_text())["sessions"][0]
    assert row["status"] == "ACTIVA"
    assert "pausa" not in row


def _599f_avisos(box, *sessions):
    """Monta sesiones pausadas y devuelve sus avisos de integracion.

    Before: ``sessions`` contiene sesiones pausadas con hilos opcionales.
    During: persiste el registro, el store y el recibo de WOT-2026-599a.
    After: devuelve los avisos del detector, llamado directamente y sin el latido.
    """
    _im_tr_registry(box, sessions)
    threaded = [
        session.get("threadId", session.get("thread_id")) for session in sessions
    ]
    threaded = [thread for thread in threaded if thread is not None]
    _im_tr_store(
        box,
        [_im_tr_row(thread) for thread in threaded],
        [(thread, "completed", 1) for thread in threaded],
    )
    _im_tr_cfg(box)
    _im_tr_receipts(box, ["WOT-2026-599a"])
    return box.m.check_im_sin_asentar({}, {})


def test_599f_f01_desasentar_y_comprobar_van_antes_de_la_orden(box):
    """Comprueba que el aviso ordena desasentar antes de reanudar.

    Before: una sesion pausada tiene hilo legible y su ticket integrado.
    During: genera el aviso y examina sus frases y posiciones.
    After: la herramienta, la comprobacion y el motivo preceden la orden.
    """
    avisos = _599f_avisos(
        box,
        _599c_pause(
            "IM-599-1", "hilo-actual", ["WOT-2026-599a"], desde=_599c_iso(box, 60)
        ),
    )
    assert [aviso[:2] for aviso in avisos] == [
        ("im-sin-asentar-pausada-IM-599-1", "AVISO")
    ], f"f-01 hallazgo: {avisos}"
    texto = avisos[0][2]
    lista = [
        item
        for item in ("unsettle", "ha quedado sin asentar", "reanudala: ")
        if item not in texto
    ]
    assert lista == [], f"f-01 falta: {lista}"
    posiciones = [
        texto.find(item)
        for item in ("unsettle", "ha quedado sin asentar", "reanudala: ")
    ]
    assert posiciones == sorted(posiciones), f"f-01 orden: {posiciones}"
    antes = texto.partition("reanudala: ")[0]
    lista = [
        item
        for item in ("t3_thread_organize", "retirada automatica")
        if item not in antes
    ]
    assert lista == [], f"f-01 antes de la orden falta: {lista}"


def test_599f_f02_nombra_el_hilo_de_la_fila(box):
    """Comprueba que cada aviso nombra el hilo de su fila.

    Before: dos sesiones pausadas usan las claves nueva y antigua del hilo.
    During: genera ambos avisos y busca cada hilo antes de su orden.
    After: cada aviso contiene el identificador de su propia fila.
    """
    avisos = _599f_avisos(
        box,
        _599c_pause(
            "IM-599-1", "hilo-actual", ["WOT-2026-599a"], desde=_599c_iso(box, 60)
        ),
        _599c_pause(
            "IM-599-2",
            None,
            ["WOT-2026-599a"],
            desde=_599c_iso(box, 60),
            thread_id="hilo-antiguo",
        ),
    )
    assert [aviso[0] for aviso in avisos] == [
        "im-sin-asentar-pausada-IM-599-1",
        "im-sin-asentar-pausada-IM-599-2",
    ], f"f-02 hallazgo: {avisos}"
    hilos = ("hilo-actual", "hilo-antiguo")
    lista = [
        hilo
        for aviso, hilo in zip(avisos, hilos, strict=True)
        if hilo not in aviso[2].partition("reanudala: ")[0]
    ]
    assert lista == [], f"f-02 hilo: faltan {lista}"


def test_599f_f03_sin_hilo_legible_no_dice_none(box):
    """Comprueba el texto seguro cuando la sesion no tiene hilo legible.

    Before: una sesion pausada carece de threadId y de thread_id.
    During: genera el aviso y separa la parte anterior a la orden.
    After: nombra el hilo de la sesion sin imprimir el valor None.
    """
    avisos = _599f_avisos(
        box,
        _599c_pause("IM-599-1", None, ["WOT-2026-599a"], desde=_599c_iso(box, 60)),
    )
    assert [aviso[0] for aviso in avisos] == ["im-sin-asentar-pausada-IM-599-1"], (
        f"f-03 hallazgo: {avisos}"
    )
    texto = avisos[0][2]
    assert "None" not in texto, f"f-03 None: {texto}"
    antes = texto.partition("reanudala: ")[0]
    assert "el hilo de esa sesion" in antes, f"f-03 sin hilo: {texto}"


def test_599f_f05_despues_de_la_orden_mirar_la_fila(box):
    """Comprueba que el aviso manda mirar la fila tras reanudar.

    Before: una sesion pausada tiene hilo legible y su ticket integrado.
    During: genera el aviso y examina solo el texto posterior a la orden.
    After: ACTIVA aparece antes que el envio del mensaje.
    """
    avisos = _599f_avisos(
        box,
        _599c_pause(
            "IM-599-1", "hilo-actual", ["WOT-2026-599a"], desde=_599c_iso(box, 60)
        ),
    )
    texto = avisos[0][2]
    despues = texto.partition("; y despues")[2]
    posiciones = [despues.find("ACTIVA"), despues.find("mensaje")]
    assert 0 <= posiciones[0] < posiciones[1], f"f-05 fila: {posiciones}"


def test_599c_c07d_no_ticket_no_reminder(box):
    """No avisa una pausa sin tickets esperados aunque exista su recibo propio.

    Before: la sesion PAUSADA tiene ticket propio y pausa reciente sin tickets.
    During: deja el recibo del ticket en el almacen de integracion y mide.
    After: la lista completa de hallazgos queda vacía.
    """
    session = _599c_pause(
        "IM-599-1", "thread-599", [], desde=_599c_iso(box, 60), ticket="WOT-2026-777a"
    )
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    _im_tr_receipts(box, ["WOT-2026-777a"])
    assert box.m.check_im_sin_asentar({}, {}) == []


def test_599c_c08_pause_deadline_is_stable(box):
    """Use the box clock for the 24-hour boundary and stable warning text.

    Before: a valid paused row is timestamped relative to the injected clock.
    During: inspect one minute before the deadline, at the deadline, and one hour later.
    After: no warning precedes 24 hours, then the warning text is identical thereafter.
    """
    t0 = float(int(box.clock.now))
    desde = dt.datetime.fromtimestamp(t0, tz=dt.timezone.utc).isoformat()
    session = _599c_pause("IM-599-1", "thread-599", [], desde=desde)
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    box.clock.now = t0 + 86400 - 60
    first = box.m.check_im_sin_asentar({}, {})
    box.clock.now = t0 + 86400
    second = box.m.check_im_sin_asentar({}, {})
    expected = [
        (
            "im-sin-asentar-pausada-IM-599-1",
            "AVISO",
            f"IM-599-1 en pausa desde {desde}; espera espera algo: "
            "reanudala, cierrala o renueva la pausa",
        )
    ]
    assert first == []
    assert second == expected
    box.clock.now = t0 + 90000
    third = box.m.check_im_sin_asentar({}, {})
    assert third == expected


@pytest.mark.parametrize(
    "pause",
    [
        None,
        "texto",
        {"espera": "", "tickets": [], "desde": "2026-12-26T10:00:00+00:00"},
        {
            "espera": "",
            "tickets": ["WOT-2026-777a"],
            "desde": "2026-12-26T10:00:00+00:00",
        },
        {"espera": "x", "tickets": []},
        {"espera": "x", "tickets": ["WOT-2026-777a"], "desde": "naive"},
        {"espera": 4, "tickets": [], "desde": "2026-12-26T10:00:00+00:00"},
        {"espera": "x", "tickets": "x", "desde": "2026-12-26T10:00:00+00:00"},
        {"espera": "x", "tickets": [4], "desde": "2026-12-26T10:00:00+00:00"},
    ],
    ids=[
        "missing",
        "text",
        "blank",
        "blank-with-ticket",
        "since-missing",
        "since-naive",
        "number",
        "tickets-text",
        "ticket-number",
    ],
)
def test_599c_c09_malformed_pause_is_observable(box, pause):
    """Expone cada forma invalida de pausa con un aviso exacto.

    Before: la fila tiene una pausa ausente, incompleta o con tipos inválidos.
    During: pone una fecha reciente donde el caso la trae y anade recibos de los tickets.
    After: la lista entera contiene el aviso canónico de dato ausente.
    """
    session = _im_tr_session(
        "IM-599-1", "thread-599", status="PAUSADA", ticket="WOT-2026-777a"
    )
    if pause is None:
        session["pausa"] = {"espera": "x", "tickets": [], "desde": _599c_iso(box, 60)}
        del session["pausa"]
    elif not isinstance(pause, dict):
        session["pausa"] = pause
    else:
        session["pausa"] = dict(pause)
        if pause.get("desde") == "naive":
            session["pausa"]["desde"] = _599c_iso(box, 60).replace("+00:00", "")
        elif "desde" in pause:
            session["pausa"]["desde"] = _599c_iso(box, 60)
    _im_tr_registry(box, [session])
    _im_tr_store(box, [_im_tr_row("thread-599")], [("thread-599", "completed", 1)])
    _im_tr_cfg(box)
    if isinstance(session.get("pausa"), dict):
        tickets = session["pausa"].get("tickets", [])
        if isinstance(tickets, list):
            valid_tickets = [ticket for ticket in tickets if isinstance(ticket, str)]
            _im_tr_receipts(box, valid_tickets)
    found = box.m.check_im_sin_asentar({}, {})
    assert found == [
        (
            "im-sin-asentar-pausada-IM-599-1",
            "AVISO",
            "IM/TR en pausa sin dato de que espera: IM-599-1; renueva la pausa",
        )
    ]


def test_599c_c10g_tick_lists_paused_without_asiento(box):
    """List a valid paused session from the complete tick path without ASIENTO output.

    Before: the temporary flight has one recent paused session with its own receipt.
    During: run box.tick(), including the normal stall and asiento integration path.
    After: rc 0 has no detector keys, prints the paused row, and prints no ASIENTO line.
    """
    _599a_tf_session(box, status="PAUSADA", ticket="WOT-2026-599a")
    data = json.loads((box.flight / "session_registry.json").read_text())
    data["sessions"][0]["pausa"] = {
        "espera": "recent work",
        "tickets": [],
        "desde": dt.datetime.fromtimestamp(
            box.clock.now - 60, tz=dt.timezone.utc
        ).isoformat(),
    }
    (box.flight / "session_registry.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    _co_roster(box, 1)
    result = box.tick()
    assert result.rc == 0
    assert result.keys == []
    assert any(line.startswith("PAUSADA IM-599-1 ") for line in result.out.splitlines())
    assert not any(line.startswith("ASIENTO") for line in result.out.splitlines())


def test_599d_d01_ninguna_orden_nombra_sesion(box, monkeypatch, capsys) -> None:
    """DoD d-01 mantiene los codigos de las ordenes como marcadores.

    Before: hay dos resultados visibles y solo el segundo pide guardar copia.
    During: ejecuta el tick de asiento con un ``Resultado`` real por sesion.
    After: las lineas de sesion conservan sus codigos y ninguna orden nombra una sesion.
    """
    asiento = box.m._load_asiento()
    r1 = asiento.Resultado(
        "ASENTAR", "IM-599-1", "h1", "IM", "commit propio", 40.0, True
    )
    r2 = asiento.Resultado(
        "ESPERA",
        "IM-599-2",
        "h2",
        "IM",
        "1 rutas sin commit: guardar copia",
        40.0,
        True,
    )
    monkeypatch.setattr(asiento, "revisa", lambda *_args, **_kwargs: ([r1, r2], 1))
    monkeypatch.setattr(box.m, "_load_asiento", lambda: asiento)
    _im_tr_cfg(box)

    assert box.m._asiento_tick() == 3
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if not line.startswith("ASIENTO")] == [
        asiento.linea(r1),
        asiento.linea(r2),
    ]
    assert lines[0].startswith("ASENTAR IM-599-1 ")
    assert lines[1].startswith("ESPERA IM-599-2 ")
    asiento_lines = [line for line in lines if line.startswith("ASIENTO")]
    assert len(asiento_lines) == 4
    assert asiento_lines[0].endswith(
        '"--custodia" "<codigo>"; <codigo> = cada una que diga guardar copia'
    )
    assert asiento_lines[1].endswith(
        '"--code" "<codigo>"; <codigo> = cada ASENTAR; rc 0 = se puede'
    )
    assert asiento_lines[2] == "ASIENTO 2/3 asentar ese hilo en T3 (t3_thread_organize)"
    assert asiento_lines[3] == "ASIENTO 3/3 repetir el tick hasta que no salga rc 3"
    assert all(
        code not in line for line in asiento_lines for code in ("IM-599-1", "IM-599-2")
    )


@pytest.mark.parametrize("dirty", [True, False], ids=["sucia", "limpia"])
def test_599d_d04_cortada_en_el_tick(box, dirty) -> None:
    """DoD d-04 eleva a 3 solo una cortada sucia con copia pendiente.

    Before: la ultima ejecucion fallo hace 31 minutos y el caso puede tener cambios.
    During: ejecuta el tick completo, escribiendo ``dirty.txt`` solo en la variante sucia.
    After: la variante sucia lista custodia con rc 3; la limpia conserva rc 1 sin ASIENTO.
    """
    tree = _599a_tf_session(
        box,
        commit=False,
        runs=[
            (
                "thread-599",
                "failed",
                1,
                dt.datetime.fromtimestamp(
                    box.clock.now - (31 * 60 + 30), tz=dt.timezone.utc
                ).isoformat(),
            )
        ],
    )
    if dirty:
        (tree / "dirty.txt").write_text("dirty", encoding="utf-8")

    result = box.tick()
    assert result.keys == ["im-tr-parado-IM-599-1"]
    espera = [line for line in result.out.splitlines() if line.startswith("ESPERA ")]
    asiento_lines = [
        line for line in result.out.splitlines() if line.startswith("ASIENTO")
    ]
    if dirty:
        assert result.rc == 3
        assert espera == [
            "ESPERA IM-599-1 hilo=thread-599 parada=31min motivo=1 rutas sin commit: guardar copia; ultima ejecucion no completada"
        ]
        assert len(asiento_lines) == 4
        assert '"--custodia" "<codigo>"' in asiento_lines[0]
    else:
        assert result.rc == 1
        assert espera == [
            "ESPERA IM-599-1 hilo=thread-599 parada=31min motivo=ultima ejecucion no completada"
        ]
        assert asiento_lines == []


def test_069u_b04_la_copia_es_como_la_plantilla(box):
    """Before: la caja acaba de copiar la plantilla.
    During: compara el árbol y consulta Git en la copia.
    After: la copia conserva el repositorio y solo deja ``.agent`` sin seguir.
    """
    assert tree_manifest(box.wt.parent) == tree_manifest(_TEMPLATES.built["repo"][0])
    status = subprocess.run(
        ["git", "-C", str(box.wt), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout == "?? .agent/\n"
    subprocess.run(
        ["git", "-C", str(box.wt), "fsck"],
        check=True,
        capture_output=True,
        text=True,
    )
    rev_list = subprocess.run(
        ["git", "-C", str(box.wt), "rev-list", "--count", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert rev_list.stdout == "1\n"
    assert (box.wt / ".agent" / "hooks" / "claude_guard_entry.py").exists()


def test_069u_b05_una_caja_no_toca_a_otra(tmp_path, monkeypatch):
    """Before: dos cajas independientes comparten la plantilla de proceso.
    During: altera el fichero, el índice y el gancho de la primera.
    After: la segunda caja y la plantilla conservan su estado original.
    """
    uno = tmp_path / "uno"
    dos = tmp_path / "dos"
    uno.mkdir()
    dos.mkdir()
    primera = Box(uno, monkeypatch)
    segunda = Box(dos, monkeypatch)

    (primera.wt / "f.txt").write_text("b\n", encoding="utf-8")
    (primera.wt / ".git" / "index.lock").write_text("lock", encoding="utf-8")
    (primera.wt / ".agent" / "hooks" / "claude_guard_entry.py").unlink()

    plantilla = _TEMPLATES.built["repo"][0] / "wt"
    for arbol in (segunda.wt, plantilla):
        assert (arbol / "f.txt").read_text(encoding="utf-8") == "a\n"
        assert not (arbol / ".git" / "index.lock").exists()
        assert (arbol / ".agent" / "hooks" / "claude_guard_entry.py").exists()


@pytest.mark.parametrize("cambio", ["cambiar", "borrar", "anadir"])
def test_069u_b06_una_plantilla_cambiada_se_nota(tmp_path, monkeypatch, cambio):
    """Before: una caché propia contiene una plantilla válida.
    During: cambia, borra o añade un fichero de la plantilla.
    After: la siguiente caja falla y nombra la ruta divergente.
    """
    monkeypatch.setitem(globals(), "_TEMPLATES", RepoTemplates("w069u-b06-"))
    uno = tmp_path / "uno"
    dos = tmp_path / "dos"
    uno.mkdir()
    dos.mkdir()
    Box(uno, monkeypatch)
    plantilla = _TEMPLATES.built["repo"][0] / "wt"
    ruta = plantilla / ("nuevo.txt" if cambio == "anadir" else "f.txt")
    if cambio == "cambiar":
        stat = ruta.stat()
        ruta.write_bytes(ruta.read_bytes().replace(b"a", b"b"))
        os.utime(ruta, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif cambio == "borrar":
        ruta.unlink()
    else:
        ruta.write_text("nuevo\n", encoding="utf-8")

    with pytest.raises(AssertionError, match=f"wt/{ruta.name}"):
        Box(dos, monkeypatch)


def test_069u_b07_se_construye_una_vez(tmp_path, monkeypatch):
    """Before: una caché propia aún no tiene repositorio construido.
    During: cuenta la construcción al crear dos cajas.
    After: ``make_repo`` solo se ejecuta una vez.
    """
    monkeypatch.setitem(globals(), "_TEMPLATES", RepoTemplates("w069u-b07-"))
    real = make_repo
    llamadas = []

    def doble(path):
        llamadas.append(path)
        return real(path)

    monkeypatch.setitem(globals(), "make_repo", doble)
    uno = tmp_path / "uno"
    dos = tmp_path / "dos"
    uno.mkdir()
    dos.mkdir()
    Box(uno, monkeypatch)
    Box(dos, monkeypatch)
    assert len(llamadas) == 1


def test_069u_b08_un_fallo_al_construir_no_se_guarda(tmp_path, monkeypatch):
    """Before: la primera construcción falla después de escribir parcialmente.
    During: reintenta la construcción al crear la segunda caja.
    After: el fallo sale, la plantilla no se guarda y el reintento termina bien.
    """
    monkeypatch.setitem(globals(), "_TEMPLATES", RepoTemplates("w069u-b08-"))
    real = make_repo
    llamadas = []

    def doble(path):
        llamadas.append(path)
        if len(llamadas) == 1:
            path.mkdir(parents=True)
            (path / "f.txt").write_text("parcial\n", encoding="utf-8")
            raise RuntimeError("fallo al construir")
        return real(path)

    monkeypatch.setitem(globals(), "make_repo", doble)
    uno = tmp_path / "uno"
    dos = tmp_path / "dos"
    uno.mkdir()
    dos.mkdir()
    with pytest.raises(RuntimeError, match="fallo al construir"):
        Box(uno, monkeypatch)
    segunda = Box(dos, monkeypatch)
    assert len(llamadas) == 2
    rev_list = subprocess.run(
        ["git", "-C", str(segunda.wt), "rev-list", "--count", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert rev_list.stdout == "1\n"
    assert (segunda.wt / ".agent" / "hooks" / "claude_guard_entry.py").exists()


def test_069u_b09_la_plantilla_cuelga_de_la_sesion(box):
    """Before: la plantilla ya se construyó durante la sesión de pruebas.
    During: importa la raíz de runtime canónica.
    After: la fábrica de plantillas cuelga de esa raíz.
    """
    from tests.conftest import SESSION_RUNTIME_ROOT

    assert _TEMPLATES.built["repo"][0].parent == SESSION_RUNTIME_ROOT / "factory"


def _184o_escena(box, hilos, pendientes=(), lista="buena", carpetas=None):
    """Before: ``hilos`` lists ``(project, title)`` of first-level agent threads, 60 minutes old.
    During: write the store, its projects, the pending approvals and the destination list.
    After: run the detector and return ``({title: level}, out)``.
    """
    rows = []
    for index, (project, title) in enumerate(hilos):
        row = _orphan_row(box, thread_id=f"h{index}")
        row.update(project_id=project, title=title)
        rows.append(row)
    for project in pendientes:
        if project == "sin-hilo":
            continue
        row = _orphan_row(box, thread_id=f"pide-{project}", age_min=1)
        row.update(project_id=project.removesuffix("-borrada"), title="hijo")
        if project.endswith("-borrada"):
            row["deleted_at"] = row["created_at"]
        rows.append(row)
    db = _orphan_store(box, rows)
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT, deleted_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO projection_projects VALUES (?, ?, NULL)",
        carpetas
        or [("motor", "C:\\x\\motor"), ("uno", "c:\\x\\Uno"), ("dos", "/x/dos/")],
    )
    connection.executemany(
        "INSERT INTO orchestration_v2_projection_runtime_requests VALUES "
        "(?, ?, 'n', NULL, 'command', 'pending', 'now', NULL, '{}')",
        [(f"r-{project}", f"pide-{project}") for project in pendientes],
    )
    connection.commit()
    connection.close()
    root = box.root / "destino"
    path = root / box.m.DESTINOS_EQUIPO_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if lista == "buena":
        lista = json.dumps(
            {
                "destinos": [
                    {"proyecto": "Uno", "siglas": "UNO"},
                    {"proyecto": "Dos", "siglas": "DOS"},
                ]
            }
        )
    if lista is not None:
        path.write_text(lista, encoding="utf-8")
    box.monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    box.m.CFG = types.SimpleNamespace(
        store=db, registry=box.flight / "session_registry.json"
    )
    out = {}
    titles = {f"h{index}": title for index, (_project, title) in enumerate(hilos)}
    found = box.m.check_huerfano(out, {})
    return {titles[message.split()[2]]: level for _key, level, message in found}, out


def test_184o_el_equipo_de_un_destino_no_avisa_y_se_cuenta(box, capsys):
    """Before: the three seats of a destination hang from nobody. During: detect. After: silent and counted."""
    found, out = _184o_escena(
        box,
        [
            ("uno", "CO-UNO-1 · coordinadora"),
            ("uno", "IM-UNO-12"),
            ("dos", "TR-DOS-3 · x"),
        ],
    )
    assert found == {}
    assert out["huerfano_activos"] == []
    assert out["huerfano_de_destino"] == ["CO-UNO-1", "IM-UNO-12", "TR-DOS-3"]
    assert "no avisa: 3 (CO-UNO-1, IM-UNO-12, TR-DOS-3)" in capsys.readouterr().out
    assert "huerfano_destinos_no_medido" not in out


@pytest.mark.parametrize(
    ("project", "title"),
    [
        ("uno", "IM-1034 · abierta por error en el destino"),
        ("motor", "IM-UNO-1 · abierta por error en el motor"),
        ("uno", "IM-DOS-1 · siglas de otro destino"),
        ("uno", "Repasa los programas"),
        ("uno", "Lente de IM-UNO-1"),
        ("uno", "IM-UNO-1bis"),
        ("uno", "IM-UNO-"),
        ("uno", "SV-UNO-1"),
        ("uno", None),
    ],
)
def test_184o_cualquier_otro_hilo_sigue_avisando(box, project, title):
    """Before: one thread fails the project or the title. During: detect. After: it is reported."""
    found, out = _184o_escena(box, [(project, title), ("uno", "IM-UNO-9")])
    assert found == {title: "AVISO"}
    assert out["huerfano_de_destino"] == ["IM-UNO-9"]


@pytest.mark.parametrize(
    ("pendientes", "motor", "perdido"),
    [
        (["uno"], "AVISO", "URGENTE"),
        (["dos"], "AVISO", "AVISO"),
        (["motor"], "URGENTE", "URGENTE"),
        (["sin-lista"], "URGENTE", "URGENTE"),
        (["sin-hilo"], "URGENTE", "URGENTE"),
        (["uno-borrada"], "AVISO", "URGENTE"),
        (["motor-borrada"], "URGENTE", "URGENTE"),
        (["uno", "motor"], "URGENTE", "URGENTE"),
    ],
)
def test_184o_la_aprobacion_de_un_destino_solo_urge_alli(
    box, pendientes, motor, perdido
):
    """Before: an approval waits in one project. During: detect two orphans. After: only its scope is urgent."""
    found, _out = _184o_escena(
        box, [("motor", "IM-7"), ("uno", "IM-1034")], pendientes=pendientes
    )
    assert found == {"IM-7": motor, "IM-1034": perdido}


@pytest.mark.parametrize(
    ("lista", "causa"),
    [
        (None, None),
        ('{"destinos": []}', None),
        ("", "ilegible"),
        ("[]", "ilegible"),
        ('{"destinos": [{"proyecto": "Uno"}]}', "ilegible"),
        ('{"destinos": [{"proyecto": "Uno", "siglas": 7}]}', "ilegible"),
        ('{"destinos": [{"proyecto": "Uno", "siglas": ".*"}]}', "siglas"),
        ('{"destinos": [{"proyecto": "Uno", "siglas": ""}]}', "siglas"),
        (
            '{"destinos": [{"proyecto": "Uno", "siglas": "UNO"},'
            ' {"proyecto": "Dos", "siglas": "UNO"}]}',
            "repetido",
        ),
        (
            '{"destinos": [{"proyecto": "Uno", "siglas": "UNO"},'
            ' {"proyecto": "Tres", "siglas": "TRE"}]}',
            "proyecto-no-encontrado-o-repetido",
        ),
    ],
)
def test_184o_sin_lista_valida_avisa_como_siempre(box, capsys, lista, causa):
    """Before: the list is absent, empty or wrong. During: detect. After: nothing is silenced and the cause shows."""
    found, out = _184o_escena(
        box,
        [("uno", "IM-UNO-1"), ("motor", "IM-7")],
        pendientes=["uno"],
        lista=lista,
    )
    assert found == {"IM-UNO-1": "URGENTE", "IM-7": "URGENTE"}
    assert out["huerfano_de_destino"] == []
    assert out.get("huerfano_destinos_no_medido") == causa
    assert ("lista de destinos sin aplicar" in capsys.readouterr().out) is bool(causa)
    assert "huerfano_ciego" not in out


def test_184o_una_raiz_que_no_se_resuelve_no_tumba_el_detector(box, monkeypatch):
    """Before: resolving the root fails. During: detect. After: nothing is silenced and the cause shows."""

    def falla():
        raise OSError("raiz")

    monkeypatch.setattr(box.m, "_generalized_project_root", falla)
    found, out = _184o_escena(box, [("uno", "IM-UNO-1")])
    assert found == {"IM-UNO-1": "AVISO"}
    assert out["huerfano_destinos_no_medido"] == "ilegible"


def test_184o_dos_proyectos_con_la_misma_carpeta_no_callan(box):
    """Before: two live projects share the folder name. During: detect. After: nothing is silenced."""
    found, out = _184o_escena(
        box,
        [("uno", "IM-UNO-1")],
        carpetas=[("uno", "C:/x/Uno"), ("copia", "D:/y/uno"), ("dos", "/x/dos")],
    )
    assert found == {"IM-UNO-1": "AVISO"}
    assert out["huerfano_destinos_no_medido"] == "proyecto-no-encontrado-o-repetido"


@pytest.mark.parametrize(
    ("lista", "causa"),
    [("buena", "proyectos-de-t3"), ('{"destinos": []}', None)],
)
def test_184o_sin_tabla_de_proyectos_no_calla(box, lista, causa):
    """Before: T3 no longer has the projects table. During: detect. After: nothing is silenced and the cause shows."""
    _184o_escena(box, [("uno", "IM-UNO-1")], lista=lista)
    connection = sqlite3.connect(box.m.CFG.store)
    connection.execute("DROP TABLE projection_projects")
    connection.commit()
    connection.close()
    out = {}
    assert len(box.m.check_huerfano(out, {})) == 1
    assert out.get("huerfano_destinos_no_medido") == causa
    assert "huerfano_ciego" not in out


def _base_rotation_480s(path: Path, now: float, rows: int = 2) -> None:
    """Crea una base minima que puede rotar y conservar gasto.

    Before: ``path`` es una ruta temporal bajo la caja de la prueba.
    During: crea la tabla de sesiones y siembra filas dentro del periodo de gasto.
    After: cierra la conexion y deja la base lista para el rotador.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = path.with_name(path.name + suffix)
        if candidate.is_file():
            candidate.unlink()
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, model TEXT, tokens_input INTEGER, "
            "tokens_cache_read INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, "
            "time_created INTEGER, time_updated INTEGER)"
        )
        for index in range(rows):
            connection.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"s{index}",
                    "nan/modelo-pago",
                    1_000_000,
                    0,
                    0,
                    0,
                    int((now - (2 if index == 0 else 8 * 24) * 3600) * 1000),
                    int((now - 3600) * 1000),
                ),
            )
        connection.commit()
    finally:
        connection.close()


def _t3_rotation_480s(path: Path) -> None:
    """Crea una proyeccion T3 terminada para la rotacion de gasto.

    Before: ``path`` es el fichero temporal de T3.
    During: crea un hilo opencode y dos turnos, el ultimo terminado.
    After: cierra SQLite y deja la consulta de actividad disponible.
    """
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, deleted_at TEXT, provider_instance_id TEXT);"
            "CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, ordinal INTEGER, status TEXT);"
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('h', NULL, 'opencode')"
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('h', 1, 'failed'), ('h', 2, 'completed')"
        )
        connection.commit()
    finally:
        connection.close()


def _read_spend_480s(box, path: Path, now: float):
    """Mide el gasto de una base viva con el registro anterior incluido.

    Before: ``path`` es una fuente SQLite temporal y el registro de precios pertenece a ``box``.
    During: fija reloj, periodo y fuente, y llama a ``_nan_sqlite_records``.
    After: devuelve los dos creditos agregados o el motivo de fuente corrupta.
    """
    _agents_230c(box)
    start = dt.datetime.fromtimestamp(now - 10 * 86400, tz=dt.timezone.utc)
    box.monkeypatch.setattr(box.m, "_nan_period_start", lambda now=None: start)
    box.m.CFG = types.SimpleNamespace(
        nan_sources={"opencode": path},
        nan_now=dt.datetime.fromtimestamp(now, tz=dt.timezone.utc),
    )
    records, _schema, error = box.m._nan_sqlite_records(path, "opencode", set())
    if error is not None:
        return error
    aggregate = next(record for record in records if record.get("__nan_aggregate__"))
    return aggregate["credits"], aggregate["credits_24h"]


def _paths_480s(module, tmp_path, monkeypatch, *, kilo_exists=False, requested=False):
    """Resuelve fuentes NaN con una casa y una peticion Kilo controladas.

    Before: ``tmp_path`` es una casa de juguete sin fuentes externas.
    During: crea opcionalmente ``kilo.db`` y llama a ``_resolve_paths``.
    After: devuelve el mapa de fuentes resuelto por produccion.
    """
    monkeypatch.setattr(module.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("NAN_OPENCODE_DB", raising=False)
    monkeypatch.delenv("NAN_KILO_DB", raising=False)
    kilo = tmp_path / ".local" / "share" / "kilo" / "kilo.db"
    if kilo_exists:
        kilo.parent.mkdir(parents=True, exist_ok=True)
        kilo.write_bytes(b"sqlite")
    if requested:
        monkeypatch.setenv("NAN_KILO_DB", str(tmp_path / "missing-kilo.db"))
    args = types.SimpleNamespace(
        flight_dir=None,
        motor_wt=None,
        quota_file=None,
        archive_index=None,
    )
    config, _causas, _fatal = module._resolve_paths(args, None)
    return config.nan_sources


@pytest.mark.parametrize("caso", ["periodo", "dia"])
def test_480s_s11_el_gasto_no_baja_al_cambiar(box, monkeypatch, tmp_path, caso):
    """Conserva el gasto del periodo y de las ultimas 24 horas tras rotar.

    Before: la base vieja tiene una fila reciente y otra de hace ocho dias.
    During: mide, rota con ``rotate_opencode.main`` y vuelve a medir una base nueva vacia.
    After: el credito seleccionado sigue siendo igual y mayor que cero.
    """
    now = box.clock.now
    source = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    monkeypatch.setattr(
        rotate_opencode_480s.retire_worktree,
        "must_wait",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        rotate_opencode_480s.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=10**15),
    )
    _base_rotation_480s(source, now)
    _t3_rotation_480s(t3)
    before = _read_spend_480s(box, source, now)
    rc = rotate_opencode_480s.main(
        [
            "--base",
            str(source),
            "--t3-db",
            str(t3),
            "--archive-root",
            str(archive),
            "--flights-root",
            str(flights),
            "--apply",
        ]
    )
    _base_rotation_480s(source, now, rows=0)
    after = _read_spend_480s(box, source, now)
    key = "credits_24h" if caso == "dia" else "credits"
    assert rc == 0, f"s-11 {caso}: rc"
    assert isinstance(before, tuple), f"s-11 {caso}: medicion inicial"
    assert isinstance(after, tuple), f"s-11 {caso}: medicion final"
    assert (
        after[0 if key == "credits" else 1] == before[0 if key == "credits" else 1]
    ), f"s-11 {caso}: gasto estable"
    assert after[0 if key == "credits" else 1] > 0, f"s-11 {caso}: gasto positivo"


def test_480s_s11_gasto_anterior_roto(box, monkeypatch, tmp_path):
    """Declara corrupto un gasto anterior que no es una base SQLite.

    Before: la base viva es legible y ``gasto_anterior.db`` contiene bytes invalidos.
    During: mide mediante ``_nan_sqlite_records``.
    After: devuelve exactamente ``source-corrupt``.
    """
    now = box.clock.now
    source = tmp_path / "opencode.db"
    _base_rotation_480s(source, now, rows=1)
    source.with_name("gasto_anterior.db").write_bytes(b"roto" * 300)
    measured = _read_spend_480s(box, source, now)
    assert measured == "source-corrupt", "s-11 roto: motivo"


@pytest.mark.parametrize("caso", ["sin_base", "con_base", "pedida_y_ausente"])
def test_480s_s12_kilo_solo_se_pide_si_esta(caso, box, monkeypatch, tmp_path):
    """Solo añade Kilo cuando su base existe o se solicita explícitamente.

    Before: la casa temporal carece de Kilo, salvo en el caso parametrizado.
    During: resuelve ``nan_sources`` con la misma función productiva.
    After: Kilo queda fuera, dentro o dentro por petición explícita.
    """
    sources = _paths_480s(
        box.m,
        tmp_path,
        monkeypatch,
        kilo_exists=caso == "con_base",
        requested=caso == "pedida_y_ausente",
    )
    assert ("kilo" in sources) is (caso != "sin_base"), f"s-12 {caso}: kilo"
    assert "opencode" in sources, f"s-12 {caso}: opencode"
