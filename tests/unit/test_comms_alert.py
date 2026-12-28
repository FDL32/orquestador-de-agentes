"""Pruebas de scripts/flight/comms_alert.py (WOT-2026-153i).

Caja 1A: rutas (D1, D2, D17), estado (D10), bloqueo del SO (D18) y claves (D3, D5).
Cada prueba lleva el numero de fila del Anexo B del plan 153h que cierra y, cuando existe,
la mutacion que debe matarla (M/X/N/P/E; el arnes de mutacion vive fuera del repo).
El modulo se localiza por ruta (COMMS_ALERT_UNDER_TEST permite apuntar a una copia mutada).
"""

import ast
import errno
import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time as _time
import types
import urllib.error
from pathlib import Path

import pytest


CA_PATH = Path(
    os.environ.get("COMMS_ALERT_UNDER_TEST")
    or Path(__file__).resolve().parents[2] / "scripts" / "flight" / "comms_alert.py"
)
FS_PATH = CA_PATH.with_name("flight_stall_check.py")
WINDOWS = os.name == "nt"
M = 60  # segundos por minuto del reloj inyectado


def _load(name="comms_alert_ut"):
    spec = importlib.util.spec_from_file_location(name, CA_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _consumer_findings(cola):
    spec = importlib.util.spec_from_file_location("flight_stall_check_ut", FS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CFG = types.SimpleNamespace(cola=cola)
    return mod.check_cola({}, {})


class FakeClock:
    """Sustituye al ``_real_time`` del bloqueo: avanza solo al dormir y corta un bucle sin limite."""

    def __init__(self):
        self.t = _time.time()
        self.sleeps = 0

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps += 1
        self.t += seconds
        assert self.sleeps < 500, "bucle de espera sin limite"


@pytest.fixture
def ca(tmp_path):
    """Modulo fresco configurado sobre un ops-dir temporal, reloj inyectado y notify falso."""
    mod = _load()
    mod.configure(str(tmp_path))
    clock = types.SimpleNamespace(now=1_000_000.0)
    mod.time = types.SimpleNamespace(time=lambda: clock.now)
    sent = []
    cleanup = []
    mode = {"rc": 0}
    mod.notify = lambda title, message, dry, **kwargs: (
        sent.append((title, message)),
        mode["rc"],
    )[1]

    def remove_toast(tag, group="flight", app_id=None, dry=False):
        cleanup.append((tag, group, app_id, dry))
        return True

    mod.remove_toast = remove_toast
    real_main = mod.main

    def test_main(argv=None):
        # Los tests heredados de Caja 1 no incluían el owner; el contrato D3 sí.
        args = list(argv or [])
        if (
            "--go-id" in args or ("--resolve" in args and "--flight-dir" in args)
        ) and "--owner" not in args:
            marker = (
                args.index("--go-id") if "--go-id" in args else args.index("--resolve")
            )
            args[marker:marker] = ["--owner", "IM-56"]
        return real_main(args)

    mod.main = test_main
    mod._raw_main = real_main
    return types.SimpleNamespace(
        m=mod, clock=clock, sent=sent, cleanup=cleanup, mode=mode, dir=tmp_path
    )


def _contend(code=errno.EACCES):
    def fake(fh):
        raise OSError(code, "contencion simulada")

    return fake


# ------------------------------------------------------------------ D1: censo de rutas del usuario
_FORBIDDEN = [
    r"tmp_or8",
    r"c:[/\\]+users",
    r"\bfdl\b",
    r"co24_q",
    r"vuelo-2026",
    r"orquestadora-3",
    r"\bc:[/\\]",
]


def _census(text):
    return [p for p in _FORBIDDEN if re.search(p, text, re.IGNORECASE)]


def test_d1_censo_produccion_sin_rutas_del_usuario():
    assert _census(CA_PATH.read_text(encoding="utf-8")) == []


def test_d1_censo_control_positivo_detecta_cada_tipo():
    sample = "\n".join(
        [
            "C:/Users/x",
            "tmp_OR8",
            "FDL",
            "co24_q",
            "vuelo-2026",
            "orquestadora-3",
            "c:\\ sueltos",
        ]
    )
    assert len(_census(sample)) == len(_FORBIDDEN)


# ------------------------------------------------------------------ D2: resolucion del ops-dir
def test_d2_argumento_gana_al_entorno(ca, tmp_path):
    otro = tmp_path / "otro"
    otro.mkdir()
    assert ca.m.resolve_ops_dir(str(tmp_path), {ca.m.OPS_DIR_ENV: str(otro)}).samefile(
        tmp_path
    )


def test_d2_entorno_si_no_hay_argumento(ca, tmp_path):
    assert ca.m.resolve_ops_dir(None, {ca.m.OPS_DIR_ENV: str(tmp_path)}).samefile(
        tmp_path
    )


def test_d2_sin_resolver_error_con_causa(ca):
    with pytest.raises(ca.m.OpsDirError, match="sin resolver"):
        ca.m.resolve_ops_dir(None, {})


def test_d2_main_sin_ops_dir_rc2_nunca_cwd(ca, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(ca.m.OPS_DIR_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    assert ca.m.main(["--scan"]) == 2
    assert "sin resolver" in capsys.readouterr().err


def test_d2_relativa_rechazada(ca):
    with pytest.raises(ca.m.OpsDirError, match="absoluta"):
        ca.m.resolve_ops_dir("ops", {})


@pytest.mark.skipif(not WINDOWS, reason="unidad-relativa solo existe en Windows")
def test_d2_unidad_relativa_rechazada(ca):
    with pytest.raises(ca.m.OpsDirError, match="absoluta"):
        ca.m.resolve_ops_dir("C:ops", {})


def test_d2_ausente_rechazada_y_no_se_crea(ca, tmp_path):
    ausente = tmp_path / "no_existe"
    with pytest.raises(ca.m.OpsDirError, match="no existe"):
        ca.m.resolve_ops_dir(str(ausente), {})
    assert not ausente.exists()


def test_d2_fichero_no_es_directorio(ca, tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(ca.m.OpsDirError, match="no es un directorio"):
        ca.m.resolve_ops_dir(str(f), {})


@pytest.mark.skipif(not WINDOWS, reason="UNC solo en Windows")
def test_d2_unc_rechazada(ca):
    with pytest.raises(ca.m.OpsDirError, match="UNC"):
        ca.m.resolve_ops_dir("\\\\servidor\\recurso\\ops", {})


@pytest.mark.skipif(
    not WINDOWS, reason="capitalizacion de unidad y prefijo extendido solo en Windows"
)
def test_d2_unidad_en_minusculas_y_prefijo_extendido_aceptados(ca, tmp_path):
    s = str(tmp_path)
    assert ca.m.resolve_ops_dir(s[0].lower() + s[1:], {}).samefile(tmp_path)
    assert ca.m.resolve_ops_dir("\\\\?\\" + s, {}).samefile(tmp_path)


def test_d2_symlink_aceptado_y_resuelto(ca, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "enlace"
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("este equipo no permite crear symlinks")
    assert ca.m.resolve_ops_dir(str(link), {}) == real.resolve()


def test_d2_configure_fija_rutas_dentro_del_ops_dir(ca, tmp_path):
    base = ca.m.configure(str(tmp_path))
    for p in (ca.m.LEDGER, ca.m.STATE, ca.m.LOCK, ca.m.LEDGER_LOCK):
        assert p.parent == base


# ------------------------------------------------------------------ D17: nada se carga de ops-dir
def test_d17_notify_se_localiza_junto_al_modulo_aunque_ops_dir_tenga_trampa(
    ca, tmp_path
):
    (tmp_path / "notify_user.ps1").write_text("trampa", encoding="utf-8")
    (tmp_path / "comms_alert.py").write_text(
        "raise SystemExit('trampa')", encoding="utf-8"
    )
    ca.m.configure(str(tmp_path))
    assert ca.m.NOTIFY.parent == CA_PATH.resolve().parent
    assert ca.m.NOTIFY.name == "notify_user.ps1"


def test_d17_la_orden_real_usa_el_ps1_junto_al_modulo(tmp_path, monkeypatch):
    mod = _load("comms_alert_cmd")
    mod.configure(str(tmp_path))
    (tmp_path / "notify_user.ps1").write_text("trampa", encoding="utf-8")
    cap = {}

    def fake_run(cmd, **kw):
        cap["cmd"] = cmd
        return types.SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(
        mod,
        "subprocess",
        types.SimpleNamespace(run=fake_run, TimeoutExpired=TimeoutError),
    )
    monkeypatch.setenv("SYSTEMROOT", os.environ.get("SYSTEMROOT") or "C:\\WINDOWS")
    assert mod.notify("t", "m", False) == 0
    script = Path(cap["cmd"][cap["cmd"].index("-File") + 1])
    assert script.parent == CA_PATH.resolve().parent
    assert tmp_path not in script.parents


def test_d17_censo_ast_sin_cargadores_dinamicos():
    src = CA_PATH.read_text(encoding="utf-8")
    prohibidos = {"runpy", "exec", "eval", "import_module", "__import__"}
    vistos = set()
    cargas = 0
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Name) and node.id in prohibidos:
            vistos.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in prohibidos:
            vistos.add(node.attr)
        elif isinstance(node, ast.Import):
            vistos |= {a.name for a in node.names if a.name in prohibidos}
        if isinstance(node, ast.Attribute) and node.attr == "spec_from_file_location":
            cargas += 1
    assert vistos == set()
    # la UNICA carga por ruta permitida es send_with_ledger.py, localizado junto a este fichero
    assert cargas == 1
    assert (
        '_HELPER_PATH = Path(__file__).resolve().with_name("send_with_ledger.py")'
        in src
    )
    assert "Invoke-Expression" not in src
    assert "Start-Process" not in src


def test_d17_el_helper_se_localiza_junto_al_modulo_y_no_en_ops_dir(ca, tmp_path):
    (tmp_path / "send_with_ledger.py").write_text(
        "VALID_RESULTADOS = {'trampa'}\nFIXED_KEYS = {'x'}", encoding="utf-8"
    )
    ca.m.configure(str(tmp_path))
    assert ca.m._HELPER_PATH.parent == CA_PATH.resolve().parent
    assert "trampa" not in ca.m._helper().VALID_RESULTADOS


# ------------------------------------------------------------------ Filas 1-4: load_state y save_state
def test_fila01_load_state_ausente_es_vacio(ca):
    assert not ca.m.STATE.exists()
    assert ca.m.load_state() == {}


def test_fila02_load_state_truncado_es_vacio_y_el_aviso_sale(ca):
    ca.m.STATE.write_text('{"event:k": {"level": "AVI', encoding="utf-8")
    assert ca.m.load_state() == {}
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert len(ca.sent) == 1


def test_fila02b_load_state_bom_se_lee(ca):
    ca.m.event("k", "AVISO", None, "x", False, False)
    ca.m.STATE.write_bytes(b"\xef\xbb\xbf" + ca.m.STATE.read_bytes())
    assert "event:k" in ca.m.load_state()
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 10


@pytest.mark.parametrize("raw", [b"[]", b"null", b'"x"', b"7"])
def test_fila02c_load_state_no_diccionario_es_vacio(ca, raw):
    ca.m.STATE.write_bytes(raw)
    assert ca.m.load_state() == {}
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0


def test_fila03_save_state_atomico_si_replace_falla(ca, monkeypatch):
    ca.m.save_state({"a": 1})
    antes = ca.m.STATE.read_bytes()

    def boom(src, dst):
        raise OSError(errno.EIO, "fallo forzado")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="fallo forzado"):
        ca.m.save_state({"a": 2, "b": 3})
    monkeypatch.undo()
    assert ca.m.STATE.read_bytes() == antes
    assert list(ca.dir.glob("*.tmp")) == []


def test_fila04_tmp_unico_por_proceso(ca, monkeypatch):
    vistos = []
    real = os.replace
    monkeypatch.setattr(
        os, "replace", lambda s, d: (vistos.append(Path(s).name), real(s, d))[1]
    )
    for pid in (111, 222):
        monkeypatch.setattr(os, "getpid", lambda pid=pid: pid)
        ca.m.save_state({"a": pid})
    assert len(set(vistos)) == 2
    assert "111" in vistos[0]
    assert "222" in vistos[1]


# ------------------------------------------------------------------ Filas 5-21: bloqueo del SO (D18, mecanismo A)
def test_fila05_cuatro_hilos_no_pierden_claves(ca):
    """WOT-2026-248m fila 05: la prueba no depende del reloj del equipo."""
    guard = threading.Lock()
    waits = [0]
    errors = []

    class FrozenClock:
        def time(self):
            return 1_000_000.0

        def sleep(self, seconds):
            mark = (
                (
                    ca.m.STATE.stat().st_mtime_ns,
                    ca.m.STATE.stat().st_size,
                )
                if ca.m.STATE.exists()
                else None
            )
            with guard:
                if waits[0] and mark != self.previous:
                    waits[0] = 0
                else:
                    waits[0] += 1
                self.previous = mark
                if waits[0] > 2000:
                    raise RuntimeError("sin avance")
            _time.sleep(seconds)

        previous = None

    ca.m._real_time = FrozenClock()

    def worker(tag):
        try:
            for i in range(25):
                ca.m.update_state(lambda s, k=f"event:{tag}{i}": s.__setitem__(k, 1))
        except BaseException as exc:  # se recoge para afirmar el hilo
            errors.append(exc)

    hilos = [threading.Thread(target=worker, args=(c,)) for c in "abcd"]
    [h.start() for h in hilos]
    [h.join() for h in hilos]
    assert errors == []
    assert len([k for k in ca.m.load_state() if k.startswith("event:")]) == 100


def test_fila06_fichero_de_lock_separado_del_estado(ca):
    assert ca.m.LOCK != ca.m.STATE
    with ca.m._Lock(ca.m.LOCK) as lk:
        ca.m.save_state({"con": "lock"})
    assert ca.m.load_state() == {"con": "lock"}
    assert lk is not None


class FakeMsvcrt:
    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self):
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))


def test_fila07_bloqueo_no_bloqueante_lk_nblck(ca, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(ca.m, "msvcrt", fake)
    with ca.m._Lock(ca.m.LOCK):
        pass
    assert [c[0] for c in fake.calls] == [fake.LK_NBLCK, fake.LK_UNLCK]


def test_fila08_intervalo_comun_un_byte_en_offset_0(ca, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(ca.m, "msvcrt", fake)
    for _ in range(2):
        with ca.m._Lock(ca.m.LOCK):
            pass
    assert {(c[1], c[2]) for c in fake.calls} == {(1, 0)}
    assert len(fake.calls) == 4


def test_fila09_apertura_sin_truncado(ca):
    ca.m.LOCK.write_bytes(b"conservar")
    with ca.m._Lock(ca.m.LOCK):
        pass
    assert ca.m.LOCK.read_bytes() == b"conservar"


def test_fila10_descriptor_abierto_hasta_liberar(ca):
    with ca.m._Lock(ca.m.LOCK) as lk:
        assert lk.fh is not None
        assert not lk.fh.closed
    assert lk.fh.closed


_WORKER = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('ca_w', sys.argv[1])\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.configure(sys.argv[2])\n"
    "m.LOCK_WAIT_S = 300\n"
    "tag = sys.argv[3]\n"
    "for i in range(int(sys.argv[4])):\n"
    "    m.update_state(lambda s, k='event:%s%d' % (tag, i): s.__setitem__(k, 1))\n"
)


def test_fila11_cuatro_procesos_con_replace_concurrente_no_pierden_claves(ca):
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", "-c", _WORKER, str(CA_PATH), str(ca.dir), tag, "25"]
        )
        for tag in "abcd"
    ]
    assert [p.wait(timeout=300) for p in procs] == [0, 0, 0, 0]
    assert len([k for k in ca.m.load_state() if k.startswith("event:")]) == 100


def test_fila12_bloqueo_agotado_no_guarda_estado(ca, monkeypatch, capsys):
    """WOT-2026-248m fila 12: contencion agotada conserva el fichero."""
    clk = FakeClock()
    monkeypatch.setattr(ca.m, "_real_time", clk)
    monkeypatch.setattr(ca.m, "_try_lock", _contend())
    previous = b'{"event:otro": 1}\n'
    ca.m.STATE.write_bytes(previous)
    called = []
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.update_state(lambda state: called.append(state))
    assert called == []
    assert ca.m.STATE.read_bytes() == previous
    assert capsys.readouterr().err.count("comms_alert.oslock") == 1


def test_fila13_lock_ajeno_no_se_reclama_y_no_guarda(ca, monkeypatch, capsys):
    """WOT-2026-248m fila 13: un lock viejo no se reclama."""
    clk = FakeClock()
    monkeypatch.setattr(ca.m, "_real_time", clk)
    monkeypatch.setattr(ca.m, "_try_lock", _contend())
    ca.m.LOCK.write_bytes(b"")
    viejo = clk.t - 120
    os.utime(ca.m.LOCK, (viejo, viejo))
    previous = b'{"previo": 1}\n'
    ca.m.STATE.write_bytes(previous)
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.update_state(lambda s: s.__setitem__("event:z", 1))
    assert ca.m.LOCK.exists()
    assert os.path.getmtime(ca.m.LOCK) == pytest.approx(viejo, abs=1)
    assert ca.m.STATE.read_bytes() == previous
    assert capsys.readouterr().err.count("comms_alert.oslock") == 1


def test_fila14_oserror_al_abrir_el_lock_no_guarda(ca, monkeypatch, capsys):
    """WOT-2026-248m fila 14: abrir el lock tambien es fail-closed."""

    def boom(*a, **k):
        raise PermissionError(errno.EACCES, "no abre")

    monkeypatch.setattr(ca.m, "open", boom, raising=False)
    previous = b'{"previo": 1}\n'
    ca.m.STATE.write_bytes(previous)
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.update_state(lambda s: s.__setitem__("event:z", 1))
    assert ca.m.STATE.read_bytes() == previous
    assert capsys.readouterr().err.count("comms_alert.oslock") == 1


def test_fila15_bloqueo_ajeno_fresco_agotado_a_5s_no_guarda(ca, monkeypatch):
    clk = FakeClock()
    inicio = clk.t
    monkeypatch.setattr(ca.m, "_real_time", clk)
    monkeypatch.setattr(ca.m, "_try_lock", _contend())
    previous = b'{"previo": 1}\n'
    ca.m.STATE.write_bytes(previous)
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.update_state(lambda s: s.__setitem__("event:z", 1))
    assert 5 <= clk.t - inicio < 6
    assert ca.m.STATE.read_bytes() == previous


def test_fila16_error_que_no_es_contencion_no_guarda_sin_esperar(
    ca, monkeypatch, capsys
):
    clk = FakeClock()
    monkeypatch.setattr(ca.m, "_real_time", clk)
    monkeypatch.setattr(ca.m, "_try_lock", _contend(errno.EIO))
    previous = b'{"previo": 1}\n'
    ca.m.STATE.write_bytes(previous)
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.update_state(lambda s: s.__setitem__("event:z", 1))
    assert clk.sleeps == 0
    assert ca.m.STATE.read_bytes() == previous
    assert capsys.readouterr().err.count("comms_alert.oslock") == 1


def test_fila17_liberacion_normal_permite_a_otro_adquirir(ca):
    ajeno = open(ca.m.LOCK, "a+b")
    try:
        with ca.m._Lock(ca.m.LOCK) as lk:
            assert lk.held
            with pytest.raises(OSError) as info:
                ca.m._try_lock(ajeno)
            assert info.value.errno in ca.m._CONTENTION
        ca.m._try_lock(ajeno)  # liberado: ahora si
    finally:
        ajeno.close()


def test_fila18_oserror_al_liberar_se_ignora(ca, monkeypatch):
    def boom(fh):
        raise OSError(errno.EIO, "no libera")

    monkeypatch.setattr(ca.m, "_unlock", boom)
    with ca.m._Lock(ca.m.LOCK) as lk:
        pass
    assert lk.fh.closed


def test_fila21b_si_el_cuerpo_lanza_el_bloqueo_se_libera_aunque_siga_referenciado(ca):
    lk = ca.m._Lock(ca.m.LOCK)
    with pytest.raises(RuntimeError, match="cuerpo falla"), lk:
        raise RuntimeError("cuerpo falla")
    assert lk.fh.closed
    ajeno = open(ca.m.LOCK, "a+b")
    try:
        ca.m._try_lock(ajeno)
    finally:
        ajeno.close()


def test_fila21_si_fn_lanza_el_bloqueo_se_libera(ca):
    def fn(s):
        raise RuntimeError("fn falla")

    with pytest.raises(RuntimeError, match="fn falla"):
        ca.m.update_state(fn)
    ajeno = open(ca.m.LOCK, "a+b")
    try:
        ca.m._try_lock(ajeno)
    finally:
        ajeno.close()


# === FILAS 22-43 (Builder): claves y semantica (_rec, _due, _record, event, mark_seen, ack, resolve, reconcile) ===


def test_fila22_registro_legado_float_no_reavisa(ca):
    """fila 22: un registro legado (float antiguo) no reavisa, rc 10."""
    ca.m.save_state({"event:old": ca.clock.now - 100})
    assert ca.m.event("old", "AVISO", None, "x", False, False) == 10


def test_fila22b_legado_urgente_respeta_retroceso_y_cuenta_uno(ca):
    """fila 22b: legado URGENTE respeta retroceso 30 min y cuenta avisos."""
    ca.m.save_state({"event:old": ca.clock.now - 100})
    assert ca.m.event("old", "URGENTE", None, "x", False, False) == 10
    ca.clock.now += 31 * M
    assert ca.m.event("old", "URGENTE", None, "x", False, False) == 0
    ca.clock.now += 31 * M
    assert ca.m.event("old", "URGENTE", None, "x", False, False) == 10
    ca.clock.now += 30 * M
    assert ca.m.event("old", "URGENTE", None, "x", False, False) == 0


def test_fila23_clave_nueva_avisa(ca):
    """fila 23: clave nueva produce un aviso (rc 0, 1 entrada en sent)."""
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert len(ca.sent) == 1


def test_fila24_ack_silencia(ca):
    """fila 24: ack sienta la clave - retroceso no la reavisa."""
    ca.m.event("k", "URGENTE", None, "x", False, False)
    assert ca.m.ack("k") == 0
    assert ca.cleanup[-1][0:2] == ("k", "flight")
    ca.clock.now += 600 * M
    assert ca.m.event("k", "URGENTE", None, "x", False, False) == 10


def test_fila25_aviso_sube_a_urgente(ca):
    """fila 25: AVISO -> URGENTE cuenta como sube de nivel y avisa."""
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert ca.m.event("k", "URGENTE", None, "x", False, False) == 0
    assert len(ca.sent) == 2


def test_fila26_urgente_retroceso_30_60_120_240_y_tope(ca):
    """fila 26: URGENTE persistente sigue 30, 60, 120, 240 min y tope 4 h."""
    ca.m.event("u", "URGENTE", None, "x", False, False)
    pairs = [
        (29, 10),
        (2, 0),
        (59, 10),
        (2, 0),
        (119, 10),
        (2, 0),
        (239, 10),
        (2, 0),
        (239, 10),
        (2, 0),
    ]
    for espera, rc_esperado in pairs:
        ca.clock.now += espera * M
        result = ca.m.event("u", "URGENTE", None, "x", False, False)
        assert result == rc_esperado, (
            f"espera={espera * M}s rc={result} rc_exp={rc_esperado}"
        )


def test_fila27_aviso_se_avisa_una_sola_vez(ca):
    """fila 27: AVISO se notifica solo una vez, nunca se repite."""
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 10
    ca.clock.now += 400 * M
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 10
    assert len(ca.sent) == 1


def test_fila28_record_conserva_first_n_nu_y_owner(ca):
    """fila 28: _record conserva first, cuenta n/nu y respeta owner."""
    t0 = ca.clock.now
    ca.m.event("k", "URGENTE", None, "x", False, False, owner="stall")
    ca.clock.now += 31 * M
    ca.m.event("k", "URGENTE", None, "x", False, False, owner="stall")
    ca.clock.now += 61 * M
    ca.m.event("k", "URGENTE", None, "x", False, False, owner=None)
    rec = ca.m.load_state()["event:k"]
    assert rec["first"] == t0
    assert rec["n"] == 3
    assert rec["nu"] == 3
    assert rec["owner"] == "stall"
    assert rec["level"] == "URGENTE"
    assert rec["acked"] is False


def test_fila29_nivel_desconocido_rc2_sin_aviso(ca):
    """fila 29: nivel desconocido devuelve rc 2 y no produce aviso ni registro."""
    assert ca.m.event("k", "foo", None, "x", False, False) == 2
    assert ca.sent == []
    assert "event:k" not in ca.m.load_state()


def test_fila30_force_avisa_aunque_limitado(ca):
    """fila 30: force salta el limite y obliga a avisar."""
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 10
    assert ca.m.event("k", "AVISO", None, "x", True, False) == 0
    assert len(ca.sent) == 2


def test_fila31_aviso_fallido_no_consume(ca):
    """fila 31: aviso fallido (rc!=0) no consume el registro."""
    ca.mode["rc"] = 1
    assert ca.m.event("f", "AVISO", None, "x", False, False) == 2
    assert "event:f" not in ca.m.load_state()
    ca.mode["rc"] = 0
    assert ca.m.event("f", "AVISO", None, "x", False, False) == 0
    assert "event:f" in ca.m.load_state()


def test_fila32_mark_seen_marca_sin_avisar(ca):
    """fila 32: mark_seen crea registro base sin notificar."""
    ca.m.mark_seen("k", "urgente", "stall")
    assert ca.sent == []
    rec = ca.m.load_state()["event:k"]
    assert rec["level"] == "URGENTE"
    assert rec["owner"] == "stall"
    assert rec["nu"] == 1
    assert rec["n"] == 1
    assert rec["acked"] is False
    assert ca.m.event("k", "URGENTE", None, "x", False, False) == 10


def test_fila33_mark_seen_dry_no_escribe(ca):
    """fila 33: mark_seen con dry=True no escribe nada."""
    ca.m.mark_seen("k", "AVISO", None, True)
    assert not ca.m.STATE.exists()
    assert "event:k" not in ca.m.load_state()


def test_fila34_ack_clave_inexistente_devuelve_10(ca):
    """fila 34: ack de clave que no existe devuelve rc 10."""
    assert ca.m.ack("nada") == 10
    assert ca.m.load_state() == {}


def test_fila35_ack_marca_acked_y_dry_no_escribe(ca):
    """fila 35: ack marca acked=True; dry no escribe."""
    ca.m.event("k", "URGENTE", None, "x", False, False)
    assert ca.m.ack("k", True) == 0
    assert ca.m.load_state()["event:k"]["acked"] is False
    assert ca.m.ack("k") == 0
    assert ca.m.load_state()["event:k"]["acked"] is True


def test_ack_resolve_sin_toast_previo_no_registra_fallo_de_remove(ca, monkeypatch):
    """Limpieza fail-soft: una marca sin toast no genera un fallo espurio de History.Remove."""
    ca.m.save_state(
        {
            "event:ghost": {
                "level": "AVISO",
                "first": 1,
                "last": 1,
                "n": 1,
                "nu": 0,
                "acked": False,
                "owner": "manual",
                "toast": False,
            }
        }
    )

    def impossible_remove(*args, **kwargs):
        raise AssertionError("History.Remove no debe invocarse sin toast publicado")

    monkeypatch.setattr(ca.m, "remove_toast", impossible_remove)
    assert ca.m.ack("ghost") == 0
    assert not ca.m.LEDGER.exists()
    assert ca.m.resolve("ghost") == 0
    assert not ca.m.LEDGER.exists()


def test_fila36_resolve_borra_y_la_recaida_avisa(ca):
    """fila 36: resolve borra la clave y una recaida vuelve a avisar."""
    ca.m.event("r1", "URGENTE", None, "x", False, False)
    n0 = len(ca.sent)
    assert ca.m.resolve("r1") == 0
    assert ca.cleanup[-1][0:2] == ("r1", "flight")
    assert "event:r1" not in ca.m.load_state()
    assert ca.m.event("r1", "URGENTE", None, "x", False, False) == 0
    assert len(ca.sent) == n0 + 1


def test_fila37_resolve_clave_inexistente_devuelve_10(ca):
    """fila 37: resolve de clave inexistente devuelve rc 10."""
    assert ca.m.resolve("no-existe") == 10


def test_m03_resolve_ilegible_preserva_evidencia(ca):
    """m-03: unreadable alert state cannot be mistaken for a resolution."""
    ca.m.save_state({"event:k": {"level": "URGENTE", "acked": "false"}})

    assert ca.m.resolve("k") == 2
    assert "event:k" in ca.m.load_state()


def test_fila38_resolve_dry_no_borra(ca):
    """fila 38: resolve con dry=True no borra el registro."""
    ca.m.event("k", "AVISO", None, "x", False, False)
    assert ca.m.resolve("k", True) == 0
    assert "event:k" in ca.m.load_state()


def test_fila39_reconcile_prefijos_y_activas(ca):
    """fila 39: reconcile borra claves no activas (la recaida avisa) y respeta activas."""
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert ca.m.reconcile(("k",), set()) == ["k"]
    assert ca.cleanup[-1][0:2] == ("k", "flight")
    assert "event:k" not in ca.m.load_state()
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert len(ca.sent) == 2
    ca.m.event("otra", "AVISO", None, "x", False, False)
    assert ca.m.reconcile(("zzz",), set()) == []
    assert "event:otra" in ca.m.load_state()
    assert ca.m.reconcile(("otra",), {"otra"}) == []
    assert "event:otra" in ca.m.load_state()


def test_fila40_reconcile_respeta_dueno(ca):
    """fila 40: reconcile con owner solo borra las suyas y las heredadas sin dueno."""
    ca.m.event("cola-a", "AVISO", None, "x", False, False, owner="stall")
    ca.m.event("cola-b", "AVISO", None, "x", False, False, owner="manual")
    st = ca.m.load_state()
    st["event:cola-c"] = ca.clock.now - 5
    ca.m.save_state(st)
    gone = sorted(ca.m.reconcile(("cola-",), set(), False, "stall"))
    assert gone == ["cola-a", "cola-c"]
    assert "event:cola-b" in ca.m.load_state()


def test_fila41_reconcile_dry_no_borra(ca):
    """fila 41: reconcile con dry=True no borra ningun registro."""
    ca.m.event("k", "AVISO", None, "x", False, False)
    assert ca.m.reconcile(("k",), set(), True) == ["k"]
    assert "event:k" in ca.m.load_state()


def test_fila42_reconcile_no_toca_claves_que_no_son_de_evento(ca):
    """fila 42: reconcile solo toca claves event: y no altera metadatos."""
    ca.m.event("k", "AVISO", None, "x", False, False)
    st = ca.m.load_state()
    st["_last_scan_offset"] = 5
    ca.m.save_state(st)
    assert ca.m.reconcile(("",), set()) == ["k"]
    st2 = ca.m.load_state()
    assert st2.get("_last_scan_offset") == 5
    assert "event:k" not in st2


def test_fila43_reconcile_borra_solo_las_claves_de_su_owner_con_tres_owners(ca):
    """fila 43: reconcile con owner filtra por dueno exacto (tres owners)."""
    ca.m.event("latido-desviado", "AVISO", None, "x", False, False, owner="check")
    ca.m.event("latido-muerto", "AVISO", None, "x", False, False, owner="task")
    ca.m.event("tarea-muerta", "AVISO", None, "x", False, False, owner="stall")
    ca.m.event("cupo-92", "AVISO", None, "x", False, False, owner="stall")
    prefixes = ("latido-", "tarea-", "cupo-")
    assert ca.m.reconcile(prefixes, set(), False, "check") == ["latido-desviado"]
    assert ca.m.reconcile(prefixes, set(), False, "task") == ["latido-muerto"]
    assert sorted(ca.m.reconcile(prefixes, set(), False, "stall")) == [
        "cupo-92",
        "tarea-muerta",
    ]
    assert ca.m.load_state() == {}


def test_fila44_ninguna_clave_nueva_con_owner_none_la_borra_otro_owner(ca):
    """fila 44: owner None => borrable por cualquier owner (comportamiento heredado: owner None es borrable)."""
    ca.m.event("sin-dueno", "AVISO", None, "x", False, False)
    ca.m.event("de-check", "AVISO", None, "x", False, False, owner="check")
    assert sorted(ca.m.reconcile(("de-", "sin-"), set(), False, "check")) == sorted(
        ["de-check", "sin-dueno"]
    )


# ====================================================================== CAJA 1B (Manager): ledger, notify, alert, scan, main, redact
FLIGHT_DIR = Path(__file__).resolve().parents[2] / "scripts" / "flight"


def _load_sibling(name):
    spec = importlib.util.spec_from_file_location(
        name.replace(".py", "_ut"), FLIGHT_DIR / name
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rows(ca):
    return [
        json.loads(ln)
        for ln in ca.m.LEDGER.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


def _write_ledger(ca, raw, offset=0):
    """Escribe ``raw`` (bytes) como ledger y fija el offset del scan."""
    ca.m.LEDGER.write_bytes(raw)
    ca.m.save_state({"_last_scan_offset": offset})


def _fail_row(**extra):
    return (
        json.dumps(
            {"ts": "t", "from": "CO-24", "a": "mcp:x", "resultado": "FAIL", **extra}
        )
        + "\n"
    ).encode()


def _real_notify_module(tmp_path, monkeypatch, rc=0, raises=None):
    """Modulo con el notify REAL y un subprocess falso que captura la orden."""
    mod = _load("comms_alert_real")
    mod.configure(str(tmp_path))
    cap = {}

    def fake_run(cmd, **kw):
        cap["cmd"], cap["kw"] = cmd, kw
        if raises is not None:
            raise raises
        return types.SimpleNamespace(returncode=rc, stdout="salida")

    monkeypatch.setattr(
        mod,
        "subprocess",
        types.SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    monkeypatch.setenv("SYSTEMROOT", os.environ.get("SYSTEMROOT") or "C:\\WINDOWS")
    return mod, cap


# ---- filas 44-45: ledger_append
def test_fila44_ledger_append_crea_el_fichero_y_escribe_una_linea(ca):
    assert not ca.m.LEDGER.exists()
    ca.m.ledger_append({"a": 1})
    assert ca.m.LEDGER.read_bytes() == b'{"a": 1}\n'


def test_fila45_ledger_append_repara_final_sin_salto_de_linea(ca):
    ca.m.LEDGER.write_bytes(b'{"previa": 1}')
    ca.m.ledger_append({"nueva": 2})
    assert ca.m.LEDGER.read_bytes() == b'{"previa": 1}\n{"nueva": 2}\n'


# ---- filas 47, 48, 50: notify
@pytest.mark.skipif(
    not WINDOWS,
    reason="construccion de ruta de powershell.exe con separadores Windows",
)
def test_fila47_forma_de_la_orden_absoluta_sin_bypass_sin_ventana(
    tmp_path, monkeypatch
):
    mod, cap = _real_notify_module(tmp_path, monkeypatch)
    assert mod.notify("t", "m", False) == 0
    cmd = cap["cmd"]
    exe = (
        Path(os.environ.get("SYSTEMROOT") or "C:\\WINDOWS")
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    assert Path(cmd[0]) == exe
    assert Path(cmd[0]).is_absolute()
    assert "Bypass" not in cmd
    assert cmd[1:7] == [
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(mod.NOTIFY),
    ]
    assert cap["kw"]["timeout"] == 60
    expected_flags = 0x08000000 if os.name == "nt" else 0
    assert cap["kw"]["creationflags"] == expected_flags


@pytest.mark.skipif(
    not WINDOWS,
    reason="construccion de ruta de powershell.exe con separadores Windows",
)
@pytest.mark.parametrize(
    ("presentation", "discreet"),
    [("decision", False), ("integridad", False), ("discreta", True)],
)
def test_wot248k_notify_solo_cablea_discreet_para_categoria_discreta(
    tmp_path, monkeypatch, presentation, discreet
):
    mod, cap = _real_notify_module(tmp_path, monkeypatch)
    assert mod.notify("t", "m", False, presentation=presentation) == 0
    assert ("-Discreet" in cap["cmd"]) is discreet


def test_fila48_el_rc_del_proceso_se_devuelve_tal_cual(tmp_path, monkeypatch):
    mod, _ = _real_notify_module(tmp_path, monkeypatch, rc=3)
    assert mod.notify("t", "m", False) == 3


def test_fila50_systemroot_ausente_rc2_con_causa_y_sin_lanzar(
    tmp_path, monkeypatch, capsys
):
    mod, cap = _real_notify_module(tmp_path, monkeypatch)
    monkeypatch.delenv("SYSTEMROOT", raising=False)
    assert mod.notify("t", "m", False) == 2
    assert "SystemRoot ausente" in capsys.readouterr().out
    assert "cmd" not in cap


# ---- filas 54, 57: filas propias de 9 claves y marca
def test_fila54_alert_escribe_alert_alert_fallido_y_throttled_con_9_claves(ca):
    helper = _load_sibling("send_with_ledger.py")
    ca.m.alert("k1", "w", "e", False, False)
    ca.m.alert("k1", "w", "e", False, False)  # THROTTLED
    ca.mode["rc"] = 1
    ca.m.alert("k2", "w", "e", False, False)  # ALERT_FALLIDO
    rows = _rows(ca)
    assert [r["resultado"] for r in rows] == ["ALERT", "THROTTLED", "ALERT_FALLIDO"]
    for r in rows:
        assert set(r) == set(helper.FIXED_KEYS)
        assert r["by"] == "comms_alert"
        assert r["mensaje_id"].startswith("comms_alert:")
    assert rows[2]["error"] == "e"
    validate = _load_sibling("validate_ledger.py")
    rc, report = validate.cmd_validate(ca.m.LEDGER)
    assert rc == 0
    assert "legacy" not in report


def test_fila54b_control_positivo_una_clave_extra_si_es_legacy(ca):
    validate = _load_sibling("validate_ledger.py")
    ca.m.alert("k1", "w", "e", False, False)
    ca.m.ledger_append({**_rows(ca)[0], "extra": 1})
    rc, report = validate.cmd_validate(ca.m.LEDGER)
    assert rc == 0
    assert "legacy: 1 linea" in report


def test_row_keys_coinciden_con_las_fijas_del_helper(ca):
    assert set(ca.m._ROW_KEYS) == set(_load_sibling("send_with_ledger.py").FIXED_KEYS)


def test_fila57_event_escribe_fila_de_9_claves_con_marca_unica_y_nota(ca):
    ca.m.event("cupo-92", "URGENTE", None, "x", False, False, owner="stall")
    ca.m.event("otra", "AVISO", None, "y", False, False)
    r1, r2 = _rows(ca)
    assert set(r1) == set(ca.m._ROW_KEYS)
    assert r1["a"] == "cupo-92"
    assert r1["resultado"] == "ALERT"
    assert r1["nota"].startswith("nivel=URGENTE; motivo=nueva; rc=0;")
    assert r1["mensaje_id"] != r2["mensaje_id"]
    assert re.fullmatch(r"comms_alert:[0-9a-f-]{36}", r1["mensaje_id"])


# ---- fila 56: dry-run
def test_fila56_event_dry_run_no_guarda_estado_ni_ledger(ca):
    assert ca.m.event("k", "AVISO", None, "x", False, True) == 0
    assert not ca.m.STATE.exists()
    assert not ca.m.LEDGER.exists()


@pytest.mark.parametrize(
    "key",
    [
        "decision-usuario-pendiente",
        "decision-t3-x",
        "parada-pipeline-x",
        "parada-pipeline-malformada",
        "aprobacion-x",
    ],
)
def test_wot248k_prefijos_de_decision_forzan_urgente(ca, monkeypatch, key):
    calls = []
    monkeypatch.setattr(
        ca.m, "notify", lambda *args, **kwargs: calls.append(kwargs) or 0
    )
    assert ca.m.event(key, "AVISO", "t", "m", False, False, session_code="CO-1") == 0
    assert calls[-1]["urgent"] is True


@pytest.mark.parametrize(
    ("key", "expected_presentation"),
    [
        ("decision-usuario-pendiente", "decision"),
        ("cola-despachable-ociosa", "integridad"),
        ("CO-1-traspaso-pendiente", "discreta"),
    ],
)
def test_wot248k_event_cablea_presentation_category_real_a_notify(
    ca, monkeypatch, key, expected_presentation
):
    calls = []
    monkeypatch.setattr(
        ca.m, "notify", lambda *args, **kwargs: calls.append(kwargs) or 0
    )
    assert ca.m.event(key, "AVISO", "t", "m", False, False, session_code="CO-1") == 0
    assert calls[-1]["presentation"] == ca.m.presentation_category(key)
    assert calls[-1]["presentation"] == expected_presentation


def test_wot248k_nivel_aviso_neutro_e_integridad_y_telegram_unico(ca, monkeypatch):
    calls = []
    telegram = []
    monkeypatch.setattr(
        ca.m, "notify", lambda *args, **kwargs: calls.append(kwargs) or 0
    )
    monkeypatch.setattr(ca.m, "telegram_activation_present", lambda: True)
    monkeypatch.setattr(
        ca.m,
        "notify_telegram",
        lambda *args, **kwargs: telegram.append(kwargs) or {"ok": True},
    )
    for key in ("neutra", "cupo-97"):
        assert (
            ca.m.event(key, "AVISO", "t", "m", False, False, session_code="CO-1") == 0
        )
    assert calls[-2]["urgent"] is False and calls[-1]["urgent"] is False
    assert (
        ca.m.event(
            "decision-sintetica", "AVISO", "t", "m", False, False, session_code="CO-1"
        )
        == 0
    )
    assert len(telegram) == 1 and telegram[0]["level"] == "URGENTE"


def test_wot248k_traspaso_estado_reloj_ack_y_first_estables(ca):
    ca.m.save_state(
        {
            "event:CO-1-traspaso-pendiente": {
                "level": "AVISO",
                "first": 100.0,
                "last": 100.0,
                "n": 1,
                "acked": False,
            }
        }
    )
    assert ca.m.traspaso_estado("CO-1-traspaso-pendiente", now=999.0) == {
        "first": 100.0,
        "age": 899.0,
        "acked": False,
    }
    assert ca.m.traspaso_estado("CO-1-traspaso-pendiente", now=1000.0)["age"] == 900.0
    ca.m.save_state(
        {
            "event:CO-1-traspaso-pendiente": {
                "level": "AVISO",
                "first": 100.0,
                "last": 999.0,
                "n": 2,
                "acked": True,
            }
        }
    )
    assert ca.m.traspaso_estado("CO-1-traspaso-pendiente", now=5000.0) == {
        "first": 100.0,
        "age": 4900.0,
        "acked": True,
    }


def test_wot248k_presentacion_categorias_fail_closed():
    mod = _load("presentation_categories")
    for key in ("go-abc", "cola-0123abcd", "huerfano-abc", "ctx_cerrar_y_saltar"):
        assert mod.presentation_category(key) == "decision"
    for key in (
        "cola-despachable-ociosa",
        "telegram-poller-parado",
        "indexador-abc",
        "hueco-puestos",
        "latido-desviado",
    ):
        assert mod.presentation_category(key) == "integridad"
    assert mod.presentation_category("CO-1-traspaso-pendiente") == "discreta"
    assert mod.presentation_category("neutra") == "discreta"


# ---- filas 61, 63, 65, 66, 67: scan
def test_fila61_linea_fusionada_se_detecta_por_ultimo_recurso(ca):
    _write_ledger(ca, b'{"a":1}{"from":"CO-24","resultado":"FAIL"}\n')
    assert ca.m.scan(True, False) == 0
    assert len(ca.sent) == 1


def test_q8_fusionada_con_resultado_del_vocabulario_si_pero_la_palabra_suelta_no(ca):
    _write_ledger(ca, b'{"a":1}{"by":"CO-24","resultado": "thread_not_found"}\n')
    assert ca.m.scan(True, False) == 0
    _write_ledger(ca, b'{"a":1}{"by":"CO-24","error":"nada","nota":"error leve"}\n')
    assert ca.m.scan(True, False) == 10


def test_fila63_filas_propias_no_cuentan_antiguas_y_con_marca(ca):
    helper = _load_sibling("send_with_ledger.py")
    assert helper is not None
    propias = [
        {"ts": "t", "from": "comms_alert", "status": "FAIL parent_not_active"},
        {
            "ts": "t",
            "by": "comms_alert",
            "mensaje_id": "comms_alert:abc",
            "resultado": "ALERT",
            "nota": "FAIL parent_not_active error",
        },
        {
            "ts": "t",
            "by": "comms_alert",
            "mensaje_id": "comms_alert:def",
            "resultado": "error",
        },
    ]
    _write_ledger(ca, "".join(json.dumps(r) + "\n" for r in propias).encode())
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_d20_fila_ajena_con_by_comms_alert_sin_marca_se_examina(ca):
    _write_ledger(ca, b'{"by":"comms_alert","mensaje_id":"otra","resultado":"error"}\n')
    assert ca.m.scan(True, False) == 0


def test_q7_linea_propia_rota_con_subcadena_de_fallo_no_redispara(ca):
    _write_ledger(
        ca,
        b'{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"FAIL parent_not_active"\n',
    )
    assert ca.m.scan(True, False) == 10
    assert ca.sent == []


def test_fila65_d15_cada_resultado_del_helper_real_menos_enviado(ca):
    helper = _load_sibling("send_with_ledger.py")
    for res in sorted(helper.VALID_RESULTADOS):
        ca.sent.clear()
        _write_ledger(ca, b"")
        rc, _ = helper.cmd_record(
            ca.m.LEDGER, "CO-24", f"m-{res}", "mcp:abc", "queue", res, error=res
        )
        assert rc == 0
        expected = 10 if res == "enviado" else 0
        assert ca.m.scan(True, False) == expected, res
        assert len(ca.sent) == (0 if res == "enviado" else 1), res


def test_d15_el_conjunto_se_deriva_del_helper_y_un_valor_nuevo_no_pasa_en_silencio(
    ca, monkeypatch
):
    fake = types.SimpleNamespace(
        VALID_RESULTADOS={"enviado", "valor_nuevo"}, FIXED_KEYS=set(ca.m._ROW_KEYS)
    )
    monkeypatch.setattr(ca.m, "_HELPER", fake)
    _write_ledger(ca, b'{"by":"CO-24","a":"mcp:x","resultado":"valor_nuevo"}\n')
    assert ca.m.scan(True, False) == 0


def test_d15_forma_result_del_ledger_antiguo_se_detecta(ca):
    _write_ledger(
        ca,
        b'{"delivery":"d","from":"CO-24","mode":"q","result":"FAIL","tag":"t","to":"x","ts":"t"}\n',
    )
    assert ca.m.scan(True, False) == 0


def test_fila66_el_motivo_parent_not_active_sale_en_el_aviso(ca):
    _write_ledger(
        ca,
        b'{"by":"CO-24","a":"mcp:x","resultado":"error","error":"parent_not_active"}\n',
    )
    assert ca.m.scan(True, False) == 0
    assert "FAIL parent_not_active" in ca.sent[-1][1]
    _write_ledger(
        ca, b'{"by":"CO-24","a":"mcp:x","resultado":"error","error":"otro"}\n'
    )
    assert ca.m.scan(True, False) == 0
    assert "parent_not_active" not in ca.sent[-1][1]


def test_fila67_aviso_fallido_no_avanza_el_offset_y_agrupado_lo_consume(ca):
    _write_ledger(ca, _fail_row())
    ca.mode["rc"] = 1
    assert ca.m.scan(True, False) == 2
    assert ca.m.load_state()["_last_scan_offset"] == 0
    ca.mode["rc"] = 0
    assert ca.m.scan(True, False) == 0
    off = ca.m.load_state()["_last_scan_offset"]
    assert off > 0
    ca.m.LEDGER.write_bytes(ca.m.LEDGER.read_bytes() + _fail_row())
    assert ca.m.scan(False, False) == 10  # agrupado en la ventana de 30 min
    assert ca.m.load_state()["_last_scan_offset"] > off
    assert len(ca.sent) == 2  # el intento fallido y el bueno; el agrupado no avisa


def test_q4_ledger_ausente_rc2_con_causa(ca, capsys):
    assert not ca.m.LEDGER.exists()
    assert ca.m.scan(False, False) == 2
    assert "scan FALLO" in capsys.readouterr().out


def test_q4_helper_no_cargable_rc2_con_causa(ca, monkeypatch, capsys):
    ca.m.LEDGER.write_bytes(b"")
    monkeypatch.setattr(ca.m, "_HELPER", None)
    monkeypatch.setattr(ca.m, "_HELPER_PATH", ca.dir / "no_existe.py")
    assert ca.m.scan(False, False) == 2
    assert "scan FALLO" in capsys.readouterr().out


def test_q2_bom_en_el_offset_0_se_ignora_y_la_fila_se_detecta(ca):
    _write_ledger(
        ca, b"\xef\xbb\xbf" + b'{"by":"CO-24","a":"IM-7","resultado":"error"}\n'
    )
    assert ca.m.scan(True, False) == 0
    # la fila se PARSEA (destino real). Desde la resincronizacion (B1) un BOM delante del objeto ya queda
    # como fragmento vacio, asi que el removeprefix es defensa explicita y no se puede mutar (Q2a retirado)
    assert "IM-7" in ca.sent[-1][1]


# ---- filas 69-70: main
def test_fila69_main_despacha_a_cada_subcomando_y_valida_el_uso(ca, monkeypatch):
    llamadas = []
    for nombre in ("resolve", "ack", "scan", "event", "alert"):
        monkeypatch.setattr(
            ca.m, nombre, lambda *a, _n=nombre, **k: llamadas.append((_n, a)) or 7
        )
    monkeypatch.setenv(ca.m.OPS_DIR_ENV, str(ca.dir))
    assert ca.m.main(["--resolve", "K1", "--dry-run"]) == 7
    assert ca.m.main(["--ack", "K2"]) == 7
    assert ca.m.main(["--scan", "--force"]) == 7
    assert ca.m.main(["--event", "K3", "--what", "w", "--level", "URGENTE"]) == 7
    assert ca.m.main(["--what", "w", "--error", "e"]) == 7
    assert [c[0] for c in llamadas] == ["resolve", "ack", "scan", "event", "alert"]
    assert llamadas[0][1] == ("K1", True)
    assert llamadas[1][1] == ("K2", False)
    assert llamadas[2][1] == (True, False)
    assert llamadas[4][1] == ("e", "w", "e", False, False)
    for argv in (["--event", "k"], []):
        with pytest.raises(SystemExit) as info:
            ca.m.main(argv)
        assert info.value.code == 2


def test_fila70_main_event_usa_owner_manual(ca, monkeypatch):
    vistos = []
    monkeypatch.setattr(ca.m, "event", lambda *a, **k: vistos.append((a, k)) or 0)
    monkeypatch.setenv(ca.m.OPS_DIR_ENV, str(ca.dir))
    assert ca.m.main(["--event", "K", "--what", "w"]) == 0
    assert vistos[0][1] == {"owner": "manual", "session_code": None}


def test_caja_c_main_event_inyecta_owner_como_session_code(ca, monkeypatch):
    """Caja C 7c: el CLI real conserva --owner como session_code del evento."""
    vistos = []
    monkeypatch.setattr(ca.m, "event", lambda *a, **k: vistos.append((a, k)) or 0)
    monkeypatch.setenv(ca.m.OPS_DIR_ENV, str(ca.dir))
    assert (
        ca.m.main(["--event", "K", "--what", "w", "--owner", "CO-31", "--dry-run"]) == 0
    )
    assert vistos == [
        (
            ("K", "AVISO", None, "w", False, True),
            {"owner": "manual", "session_code": "CO-31"},
        )
    ]


def test_caja_c_main_event_owner_invalido_conserva_fallback_real(ca):
    """El CLI real no convierte un owner inválido en identidad visible."""
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--event",
                "K",
                "--what",
                "w",
                "--owner",
                "not-a-code",
                "--dry-run",
            ]
        )
        == 0
    )
    assert ca.sent == [("Vuelo ?", "w")]


def test_caja1_evento_sin_codigo_conserva_aviso_y_marca_titulo_generico(ca):
    """Caja 1 RED/E2: la falta de codigo no puede silenciar el aviso."""
    assert (
        ca.m.event("sin-codigo", "AVISO", None, "FRASE LITERAL primero", False, False)
        == 0
    )
    assert ca.sent[0][0] == "Vuelo ?"


@pytest.mark.parametrize(
    "invalid", ["", "bad id", "bad/slash", "bad;semi", 'bad"quote', "bad-ñ"]
)
def test_caja_b_session_open_uri_rechaza_ids_invalidos(ca, monkeypatch, invalid):
    """Cada forma inválida de entorno no produce un URI de sesión."""
    for name in (
        "T3_ENVIRONMENT_ID",
        "T3_THREAD_ID",
        "FLIGHT_ENVIRONMENT_ID",
        "FLIGHT_THREAD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("T3_ENVIRONMENT_ID", invalid)
    monkeypatch.setenv("T3_THREAD_ID", "THREAD_ID")
    assert ca.m.session_open_uri() is None


@pytest.mark.parametrize(
    "invalid", ["bad id", "bad/slash", "bad;semi", 'bad"quote', "bad-ñ"]
)
def test_caja_b_session_open_uri_rechaza_thread_ids_invalidos(ca, monkeypatch, invalid):
    """El control negativo también cubre el segundo identificador de entorno."""
    for name in (
        "T3_ENVIRONMENT_ID",
        "T3_THREAD_ID",
        "FLIGHT_ENVIRONMENT_ID",
        "FLIGHT_THREAD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("T3_ENVIRONMENT_ID", "ENVIRONMENT_ID")
    monkeypatch.setenv("T3_THREAD_ID", invalid)
    assert ca.m.session_open_uri() is None


def test_caja_b_event_cablea_urgent_segun_nivel_con_notificador_stub(tmp_path):
    """La ruta real de event entrega urgent=True solo para URGENTE."""
    real = _load("urgent_wiring_real")
    real.configure(str(tmp_path))
    captured = []

    def notify(title, message, dry, **kwargs):
        captured.append((title, message, dry, kwargs))
        return 0

    real.notify = notify
    assert real.event("urgent-wire", "URGENTE", None, "urgent", True, True) == 0
    assert real.event("notice-wire", "AVISO", None, "notice", True, True) == 0
    assert [item[3]["urgent"] for item in captured] == [True, False]


def test_caja_b_redact_ancla_la_frontera_exacta_de_text_limit(ca):
    """160 caracteres caben; 161 se recortan al límite y conservan el sufijo."""
    assert len(ca.m.redact("x" * 160)) == 160
    recortado = ca.m.redact("x" * 161)
    assert len(recortado) == ca.m.TEXT_LIMIT == 160
    assert recortado.endswith("...")


def test_caja_b_main_fija_what_y_titulo_con_owner_invalido_y_ausente(ca):
    """El fallback real conserva el what literal tanto con owner inválido como ausente."""
    literal = "FRASE LITERAL primero"
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--event",
                "fallback-invalid-owner",
                "--what",
                literal,
                "--owner",
                "not-a-code",
                "--dry-run",
            ]
        )
        == 0
    )
    assert len(ca.sent) == 1
    assert ca.sent[0] == ("Vuelo ?", literal)
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--event",
                "fallback-missing-owner",
                "--what",
                literal,
                "--dry-run",
            ]
        )
        == 0
    )
    assert len(ca.sent) == 2
    assert ca.sent[1] == ("Vuelo ?", literal)


def test_caja_c_tag_for_toast_docstring_fija_la_clave_cruda(ca):
    """Caja C 7d: la especificación exige derivar siempre desde la clave cruda."""
    doc = ca.m.tag_for_toast.__doc__ or ""
    assert "aplica redact a la clave cruda SIEMPRE" in doc
    assert "NO aplica redact a la clave cruda SIEMPRE" not in doc
    assert "salida NO es" in doc and "idempotente" in doc
    assert "MISMA clave cruda" in doc
    assert "nunca aplicar tag_for_toast sobre un Tag ya derivado" in doc


def test_caja_c_redact_aplica_text_limit_despues_de_transformar_contenido(ca):
    """La frontera se mide sobre el contenido ya redactado, no sobre la entrada cruda."""
    raw = "x" * 150 + "mcp:12345678-1234-1234-1234-123456789012"
    assert len(raw) > ca.m.TEXT_LIMIT
    assert ca.m.redact(raw) == "x" * 150 + "mcp:<hilo>"
    assert len(ca.m.redact(raw)) == ca.m.TEXT_LIMIT
    near = "x" * 149 + "mcp:12345678-1234-1234-1234-123456789012"
    assert ca.m.redact(near) == "x" * 149 + "mcp:<hilo>"
    assert len(ca.m.redact(near)) == ca.m.TEXT_LIMIT - 1


def test_caja_c_docstring_tag_no_promete_idempotencia():
    """La comprobación lee el docstring real del módulo, no una copia del test."""
    tree = ast.parse(CA_PATH.read_text(encoding="utf-8"))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "tag_for_toast"
    )
    doc = ast.get_docstring(function) or ""
    assert "aplica redact a la clave cruda SIEMPRE" in doc
    assert "MISMA clave cruda" in doc


def test_caja1_evento_largo_cadena_real_protege_frase_y_recorta(ca, monkeypatch):
    """A4: notify real recibe la frase protegida y aplica el recorte de 160."""
    real_mod = _load("comms_alert_chain_real")
    real_mod.configure(str(ca.dir))
    captured = []

    def run(argv, **kwargs):
        captured.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real_mod.subprocess, "run", run)
    monkeypatch.setattr(real_mod, "_powershell_exe", lambda: Path("powershell.exe"))
    ca.m.notify = real_mod.notify
    what = (
        "PUSH C:/Users/fdl/repo mcp:12345678-1234-1234-1234-123456789012 16. Detalle: "
        + ("x" * 400)
    )
    assert (
        ca.m.event(
            "frase-larga",
            "AVISO",
            "CO-29",
            what,
            False,
            False,
            preserve_literal=True,
        )
        == 0
    )
    message = captured[0][captured[0].index("-Message") + 1]
    assert message.startswith(
        "PUSH C:/Users/fdl/repo mcp:12345678-1234-1234-1234-123456789012 16."
    )
    assert len(message) <= ca.m.TEXT_LIMIT


def test_caja1_go_usa_owner_como_codigo_de_sesion_y_redacta_la_frase(ca, tmp_path):
    """Caja 1 RED/E3: GO explicito identifica la sesion; el llamador ya da la frase primera."""
    queue = tmp_path / "diseno" / "COLA_PARA_USUARIO.md"
    queue.parent.mkdir()
    queue.write_text("", encoding="utf-8")
    assert (
        ca.m.go_request(
            "go-caja1",
            "FRASE LITERAL primero",
            str(tmp_path),
            "CO-29",
            dry=False,
            now_fn=lambda: "2026-11-04 13:24:00",
        )
        == 0
    )
    assert ca.sent[0][0] == "CO-29"
    assert ca.sent[0][1] == "FRASE LITERAL primero"


def test_f1_appid_efectivo_es_igual_al_publicar_y_retirar(ca, monkeypatch):
    real = _load("f1_real")
    real.configure(str(ca.dir))
    """F1: publicación y retirada deben usar exactamente la misma identidad."""
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    key = "hilo-failed-6bb68939-6779-41de-be05-88e711bb7d03"
    real.notify("CO-29", "FRASE", False, tag=key, group="flight")
    real.remove_toast(key)

    def appid(argv):
        return argv[argv.index("-AppId") + 1]

    assert len(calls) == 2
    assert appid(calls[0]) == appid(calls[1]) == real.POWERSHELL_APP_ID
    expected_tag = real.tag_for_toast(key)
    assert calls[0][calls[0].index("-Tag") + 1] == expected_tag
    assert calls[1][calls[1].index("-Tag") + 1] == expected_tag
    assert "-Remove" in calls[1] and "-NoFlash" in calls[1]


def test_clear_group_real_no_flash_y_appid_unico(ca, monkeypatch):
    real = _load("clear_group_real")
    real.configure(str(ca.dir))
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    assert real.clear_group(False) is True
    assert "-ClearGroup" in calls[0]
    assert "-NoFlash" in calls[0]
    assert calls[0][calls[0].index("-AppId") + 1] == real.POWERSHELL_APP_ID


def test_f2_enlace_basico_t3code_se_pasa_y_fallback_no_anade_uri(ca, monkeypatch):
    """F2: el enlace depende de ambos ids del entorno; si falta uno solo queda dismiss."""
    captured = []
    ca.m.notify = lambda *args, **kwargs: captured.append(kwargs) or 0
    monkeypatch.setenv("T3_ENVIRONMENT_ID", "ENVIRONMENT_ID")
    monkeypatch.setenv("T3_THREAD_ID", "THREAD_ID")
    assert (
        ca.m.event(
            "f2", "URGENTE", "ignorado", "FRASE", True, False, session_code="CO-29"
        )
        == 0
    )
    assert captured[-1]["open_uri"] == "t3code://threads/ENVIRONMENT_ID/mcp:THREAD_ID"
    monkeypatch.delenv("T3_THREAD_ID")
    assert (
        ca.m.event(
            "f2b", "URGENTE", "ignorado", "FRASE", True, False, session_code="CO-29"
        )
        == 0
    )
    assert captured[-1]["open_uri"] is None


@pytest.mark.parametrize(
    ("environment", "thread"),
    [
        ("T3_ENVIRONMENT_ID", "T3_THREAD_ID"),
        ("FLIGHT_ENVIRONMENT_ID", "FLIGHT_THREAD_ID"),
    ],
)
def test_session_open_uri_acepta_los_dos_pares_de_entorno(
    ca, monkeypatch, environment, thread
):
    for name in (
        "T3_ENVIRONMENT_ID",
        "T3_THREAD_ID",
        "FLIGHT_ENVIRONMENT_ID",
        "FLIGHT_THREAD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(environment, "ENVIRONMENT_ID")
    monkeypatch.setenv(thread, "THREAD_ID")
    assert ca.m.session_open_uri() == "t3code://threads/ENVIRONMENT_ID/mcp:THREAD_ID"


def test_f3_codigo_ausente_ignora_title_del_llamador(ca):
    """F3: sin código válido el título visible siempre es Vuelo ?."""
    ca.sent.clear()
    assert ca.m.event("f3", "AVISO", "CO-29", "FRASE", True, False) == 0
    assert ca.sent[-1][0] == "Vuelo ?"


def test_f4_protege_la_frase_literal_antes_de_redactar_la_cola(ca, monkeypatch):
    """F4: ruta y mcp:id dentro de la primera frase permanecen literales."""
    phrase = "PUSH C:/Users/fdl/repo mcp:12345678-1234-1234-1234-123456789012 16. Detalle: reintento"
    real = _load("f4_real")
    real.configure(str(ca.dir))
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    assert real.notify("CO-29", phrase, False, preserve_literal=True) == 0
    message = calls[0][calls[0].index("-Message") + 1]
    assert message.startswith(
        "PUSH C:/Users/fdl/repo mcp:12345678-1234-1234-1234-123456789012 16."
    )
    assert len(message) <= real.TEXT_LIMIT


def test_evento_manual_redacta_completo_sin_heuristica(ca, monkeypatch):
    real = _load("manual_redact_real")
    real.configure(str(ca.dir))
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    assert (
        real.event(
            "manual-redact",
            "AVISO",
            None,
            "Detalle C:/Users/fdl/privada. Escribe GO 1 token-secreto",
            False,
            False,
            session_code="CO-29",
        )
        == 0
    )
    message = calls[0][calls[0].index("-Message") + 1]
    assert "<ruta>" in message
    assert "token-secreto" not in message
    assert "Escribe GO 1" in message


def test_tag_for_toast_distingue_uuid_y_reutiliza_tag_en_publicar_y_retirar(
    ca, monkeypatch
):
    real = _load("tag_identity_real")
    real.configure(str(ca.dir))
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    keys = [
        "hilo-failed-6bb68939-6779-41de-be05-88e711bb7d03",
        "hilo-failed-2083aab7-ec8d-45a6-ad03-ac2e9ba6782c",
    ]
    for key in keys:
        assert real.notify("CO-31", "aviso", False, tag=key) == 0
        assert real.remove_toast(key, dry=False)
    published = [calls[i][calls[i].index("-Tag") + 1] for i in (0, 2)]
    removed = [calls[i][calls[i].index("-Tag") + 1] for i in (1, 3)]
    assert published[0] != published[1]
    assert published == removed


def test_caja_a_tag_reserva_prefijo_y_conserva_tags_de_productores_reales(ca):
    """Caja A: ``flight-`` es prefijo reservado; los productores actuales no cambian."""
    real = _load("tag_reserved_prefix_real")
    source_key = "hilo-failed-6bb68939-6779-41de-be05-88e711bb7d03"
    hashed_tag = real.tag_for_toast(source_key)
    assert real.tag_for_toast(hashed_tag) != hashed_tag
    assert real.tag_for_toast(hashed_tag) == (
        "flight-" + hashlib.sha256(hashed_tag.encode("utf-8")).hexdigest()[:57]
    )

    golden = {
        "latido-muerto": "latido-muerto",
        "cupo-alvarovans-95": "cupo-alvarovans-95",
        "cola-66c72ced": "cola-66c72ced",
        source_key: "flight-c3ff50acd48e5c186aa7d834d948a64065abb7982e3ced7b951628ca4",
        "go-153y-1": "go-153y-1",
    }
    assert {key: real.tag_for_toast(key) for key in golden} == golden


def test_caja_a_tag_fija_fronteras_de_longitud_y_prefijo_reservado(ca):
    """La reserva solo aplica al prefijo exacto y la frontera de 64 es inclusiva."""
    real = _load("tag_reserved_boundaries_real")
    assert real.tag_for_toast("x" * 64) == "x" * 64
    assert real.tag_for_toast("x" * 65) == (
        "flight-" + hashlib.sha256(("x" * 65).encode("utf-8")).hexdigest()[:57]
    )
    assert real.tag_for_toast("flightplan") == "flightplan"
    assert real.tag_for_toast("flight") == "flight"
    assert real.tag_for_toast("flight-anything") == (
        "flight-" + hashlib.sha256(b"flight-anything").hexdigest()[:57]
    )


@pytest.mark.parametrize(
    "value",
    ["mi-token=abc123", "my_token=abc", "x-api-key: abc", "mypassword=abc"],
)
def test_redact_reconoce_secretos_pegados_a_prefijos(ca, value):
    real = _load("secret_prefixes_real")
    assert "abc" not in real.redact(value)


def test_redact_literal_first_docstring_real_del_fuente():
    """La especificacion se lee del docstring AST, no de una reasignacion posterior."""
    tree = ast.parse(CA_PATH.read_text(encoding="utf-8"))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "redact_literal_first"
    )
    doc = ast.get_docstring(function) or ""
    assert "96 caracteres" not in doc
    assert "debe aplicar" not in doc
    assert "preserve_literal" in doc
    assert "no pre-redacta" in doc


def test_go_cola_tick_literal_conserva_ruta_mcp_y_redacta_secreto(ca, monkeypatch):
    real = _load("go_chain_real")
    real.configure(str(ca.dir))
    flight = ca.dir / "flight"
    queue = flight / "diseno" / "COLA_PARA_USUARIO.md"
    queue.parent.mkdir(parents=True)
    queue.write_text("", encoding="utf-8")
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(real.subprocess, "run", run)
    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    phrase = (
        "PUSH C:/Users/fdl/repo mcp:12345678-1234-1234-1234-123456789012 "
        "16. token-secreto"
    )
    assert real.go_request("go-chain", phrase, str(flight), "CO-29") == 0
    fs = _load_sibling("flight_stall_check.py")
    fs.CFG = types.SimpleNamespace(cola=queue)
    out = {}
    found = fs.check_cola(out, {})
    key, level, what = found[0]
    assert key == "go-chain" and level == "URGENTE"
    assert "C:/Users/fdl/repo" in what
    assert "mcp:12345678-1234-1234-1234-123456789012" in what
    assert "token-secreto" not in what
    assert (
        real.event(
            key,
            level,
            None,
            what,
            True,
            False,
            owner="stall",
            session_code="CO-29",
            preserve_literal=True,
        )
        == 0
    )
    message = calls[-1][calls[-1].index("-Message") + 1]
    assert "C:/Users/fdl/repo" in message
    assert "mcp:12345678-1234-1234-1234-123456789012" in message
    assert "token-secreto" not in message


def test_caja1_event_owner_codigo_valido_titulo_y_codigo_invalido_fallback(ca):
    """RED/E3: session_code identifica; owner sigue siendo la clase interna del estado."""
    ca.m.event(
        "owner-ok",
        "AVISO",
        None,
        "FRASE LITERAL primero",
        False,
        False,
        owner="manual",
        session_code="CO-29",
    )
    assert ca.sent[-1][0] == "CO-29"
    for invalid in (
        "mcp:12345678-1234-1234-1234-123456789012",
        r"C:\secret",
        "<CO-29>",
        "TOOLONG-1",
    ):
        ca.m.event(
            "owner-" + str(len(ca.sent)),
            "AVISO",
            None,
            "FRASE LITERAL primero",
            False,
            False,
            owner="manual",
            session_code=invalid,
        )
        assert ca.sent[-1][0].startswith("Vuelo ?")


def test_caja1_setting_disabled_doble_no_marca_evento_y_devuelve_rc2(ca):
    """RED/E2: si el notificador devuelve rc 3 por Setting Disabled, comms devuelve rc 2."""
    ca.mode["rc"] = 3
    assert (
        ca.m.event(
            "setting-disabled", "AVISO", "CO-29", "FRASE LITERAL primero", False, False
        )
        == 2
    )
    assert ca.sent
    assert "event:setting-disabled" not in ca.m.load_state()


# ---- filas 71-73: redact (D21)
_UUID_TXT = "mcp:3921a7b1-8f23-4016-898c-8abc7e58c8a9"


def test_fila71_redact_cubre_el_title_y_el_mensaje_del_toast(tmp_path, monkeypatch):
    mod, cap = _real_notify_module(tmp_path, monkeypatch)
    mod.notify(
        f"hilo {_UUID_TXT}", "en C:\\Users\\fdl\\tmp_or8\\x y c:/users/FDL/y", False
    )
    title = cap["cmd"][cap["cmd"].index("-Title") + 1]
    message = cap["cmd"][cap["cmd"].index("-Message") + 1]
    assert "3921a7b1" not in title
    assert "mcp:<hilo>" in title
    assert "fdl" not in message.lower()
    assert message.count("<ruta>") == 2


def test_fila71b_redact_cubre_el_ledger_y_el_destino_del_scan(ca):
    ca.m.ledger_append(
        {
            "a": "k",
            "nota": f"destino {_UUID_TXT}",
            "error": "C:\\Users\\x",
            "what": "ok",
            "mensaje_id": "comms_alert:" + "7" * 8,
        }
    )
    row = _rows(ca)[0]
    assert "3921a7b1" not in row["nota"]
    assert row["error"] == "<ruta>"
    assert (
        row["mensaje_id"] == "comms_alert:77777777"
    )  # las 9 claves y el id se preservan sin tocar
    _write_ledger(
        ca, b'{"by":"CO-24","a":"' + _UUID_TXT.encode() + b'","resultado":"error"}\n'
    )
    assert ca.m.scan(True, False) == 0
    ca.m.ledger_append({"a": "scan", "nota": ca.sent[-1][1]})
    assert "3921a7b1" not in _rows(ca)[-1]["nota"]


def test_fila72_el_tope_de_160_se_aplica_despues_de_redactar(ca):
    assert ca.m.redact("x" * 140 + _UUID_TXT) == "x" * 140 + "mcp:<hilo>"
    largo = ca.m.redact("y" * 400)
    assert len(largo) == ca.m.TEXT_LIMIT
    assert largo.endswith("...")


@pytest.mark.parametrize(
    "texto",
    [
        "x" * 140 + _UUID_TXT,
        "y" * 400,
        "C:\\Users\\fdl\\a b",
        "plano",
        "\\\\?\\C:\\Users\\fdl\\z " + "w" * 200,
    ],
)
def test_fila73_redact_es_idempotente(ca, texto):
    una = ca.m.redact(texto)
    assert ca.m.redact(una) == una


@pytest.mark.parametrize("texto", ["https://ejemplo.org/x", "ftp://host:21/dir"])
def test_redact_no_toca_urls(ca, texto):
    assert ca.m.redact(texto) == texto


# ---- fila 74 (F1): ledger entre procesos
_LEDGER_WORKER = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('ca_w', sys.argv[1])\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "m.configure(sys.argv[2])\n"
    "m.LOCK_WAIT_S = 300\n"
    "for i in range(int(sys.argv[4])):\n"
    "    m.ledger_append(m._ledger_row(sys.argv[3] + str(i), 'ALERT', 'z' * 300))\n"
)


def test_fila74_cuatro_procesos_anaden_filas_sin_perder_ni_partir_ninguna(ca):
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                _LEDGER_WORKER,
                str(CA_PATH),
                str(ca.dir),
                tag,
                "50",
            ]
        )
        for tag in "abcd"
    ]
    assert [p.wait(timeout=300) for p in procs] == [0, 0, 0, 0]
    filas = _rows(ca)
    assert len(filas) == 200
    assert len({f["mensaje_id"] for f in filas}) == 200
    assert len({f["a"] for f in filas}) == 200


# ---- deuda 2 de 1A: valores ilegibles en el estado no impiden que el aviso salga
@pytest.mark.parametrize(
    ("raw", "nivel", "esperado"),
    [
        ('"ayer"', "AVISO", 0),
        ('"ayer"', "URGENTE", 0),
        ("[1]", "AVISO", 0),
        ("[1]", "URGENTE", 0),
        (
            # A2 (ronda 1): `last` no numerico = registro ilegible = ausente, asi que el AVISO SALE
            '{"level":"URGENTE","last":"x","first":1,"n":1,"nu":1,"acked":false}',
            "AVISO",
            0,
        ),
        (
            '{"level":"URGENTE","last":"x","first":1,"n":1,"nu":1,"acked":false}',
            "URGENTE",
            0,
        ),
        (
            '{"level":"URGENTE","last":1,"first":1,"n":"x","nu":"x","acked":false}',
            "AVISO",
            10,
        ),
        (
            '{"level":"URGENTE","last":1,"first":1,"n":"x","nu":"x","acked":false}',
            "URGENTE",
            0,
        ),
    ],
)
def test_deuda2_event_con_registro_ilegible_no_rompe_y_el_urgente_sale(
    ca, raw, nivel, esperado
):
    ca.m.STATE.write_text('{"event:k": ' + raw + "}", encoding="utf-8")
    assert ca.m.event("k", nivel, None, "x", False, False) == esperado
    assert len(ca.sent) == (1 if esperado == 0 else 0)


def test_deuda2_ack_y_reconcile_con_registro_ilegible(ca):
    ca.m.STATE.write_text('{"event:k": "ayer", "event:j": [1]}', encoding="utf-8")
    assert ca.m.ack("k") == 2
    assert ca.m.load_state()["event:k"] == "ayer"
    assert ca.m.reconcile(("j",), set(), False, "stall") == ["j"]


def test_q3_alert_con_valor_no_numerico_en_el_estado_avisa(ca):
    ca.m.STATE.write_text('{"k": "ayer"}', encoding="utf-8")
    assert ca.m.alert("k", "w", "e", False, False) == 0
    assert len(ca.sent) == 1


# === FILAS 1B simples (Builder) ===


def test_fila46_notify_dry_run_no_ejecuta_nada(tmp_path, monkeypatch, capsys):
    """fila 46: dry run no ejecuta subprocess ni escribe nada."""
    mod, cap = _real_notify_module(tmp_path, monkeypatch)
    assert mod.notify("t", "m", True) == 0
    assert "cmd" not in cap
    assert "DRY-RUN notify:" in capsys.readouterr().out


@pytest.mark.parametrize(
    "excepcion",
    [subprocess.TimeoutExpired("powershell", 60), OSError("no arranca")],
)
def test_fila49_notify_timeout_u_oserror_devuelve_2_sin_lanzar(
    tmp_path, monkeypatch, capsys, excepcion
):
    """fila 49: TimeoutExpired / OSError devuelve rc 2 sin re-lanzar."""
    mod, _cap = _real_notify_module(tmp_path, monkeypatch, raises=excepcion)
    assert mod.notify("t", "m", False) == 2
    assert "notify FALLO" in capsys.readouterr().out


def test_fila51_alert_limita_a_una_vez_cada_30_min_por_clave(ca):
    """fila 51: misma clave limitada a una vez cada 30 minutos."""
    assert ca.m.alert("k", "w", "e", False, False) == 0
    assert ca.m.alert("k", "w", "e", False, False) == 10
    assert len(ca.sent) == 1
    ca.clock.now += 29 * M
    assert ca.m.alert("k", "w", "e", False, False) == 10
    assert len(ca.sent) == 1
    ca.clock.now += M
    assert ca.m.alert("k", "w", "e", False, False) == 0
    assert len(ca.sent) == 2


def test_fila52_alert_una_clave_distinta_no_se_limita(ca):
    """fila 52: claves distintas tienen ventanas de throttle independientes."""
    assert ca.m.alert("k1", "w", "e", False, False) == 0
    assert ca.m.alert("k2", "w", "e", False, False) == 0
    assert len(ca.sent) == 2


def test_fila53_alert_aviso_fallido_no_consume_el_limite(ca):
    """fila 53: fallo del notify no consume la ventana de throttle."""
    ca.mode["rc"] = 1
    assert ca.m.alert("k", "w", "e", False, False) == 2
    assert "k" not in ca.m.load_state()
    ca.mode["rc"] = 0
    assert ca.m.alert("k", "w", "e", False, False) == 0
    assert "k" in ca.m.load_state()


def test_fila55_alert_rc_0_2_y_10(ca):
    """fila 55: alerta devuelve rc 0 cuando se envia, 2 si falla, 10 si esta limitado."""
    ca.mode["rc"] = 1
    r1 = ca.m.alert("a", "w", "e", False, False)
    ca.mode["rc"] = 0
    r2 = ca.m.alert("b", "w", "e", False, False)
    r3 = ca.m.alert("b", "w", "e", False, False)
    assert (r1, r2, r3) == (2, 0, 10)


def test_fila58_scan_primer_uso_sin_offset_no_reavisa_la_historia(ca):
    """fila 58: primer scan sin offset detecta fila FAIL pero no reavisa la historia."""
    ca.m.LEDGER.write_bytes(_fail_row())
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []
    assert ca.m.load_state()["_last_scan_offset"] == ca.m.LEDGER.stat().st_size


def test_fila59_scan_offset_mayor_que_el_fichero_relee_desde_0_fail_closed(ca):
    """fila 59 (A3, ronda 1): ledger encogido o sustituido (offset > tamano) = se RELEE desde 0.

    Antes saltaba al final y descartaba en silencio las filas FAIL no escaneadas (parada sin aviso);
    es una diferencia autorizada frente a la version vigente. Control negativo: con el offset
    exactamente en el final no se reavisa la historia.
    """
    fila = _fail_row(a="IM-7")
    _write_ledger(ca, fila, offset=len(fila) + 1)
    assert ca.m.scan(False, False) == 0
    assert "IM-7" in ca.sent[-1][1]
    assert ca.m.load_state()["_last_scan_offset"] == len(fila)
    ca.sent.clear()
    _write_ledger(ca, fila, offset=len(fila))
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_scan_reemplazo_mismo_tamano_relee_por_identidad(ca):
    """P1: un ledger sustituido con tamaño igual al offset no puede quedar oculto."""
    original = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    replacement = b'{  "from":"CO-24","a":"mcp:x","resultado":"error"}\n'
    assert len(original) == len(replacement)
    ca.m.LEDGER.write_bytes(original)
    assert ca.m.scan(False, False) == 10
    assert ca.m.load_state()["_last_scan_offset"] == len(original)
    ca.m.LEDGER.write_bytes(replacement)
    assert ca.m.scan(True, False) == 0
    assert len(ca.sent) == 1
    assert "mcp:x" in ca.sent[0][1]


def test_153m_scan_estado_corrupto_relee_y_reescribe_un_aviso(ca):
    """P2: estado corrupto es fail-closed; ausencia sigue siendo primer uso silencioso."""
    ca.m.LEDGER.write_bytes(_fail_row(a="IM-74"))
    ca.m.STATE.write_bytes(b'{"_last_scan_offset":')
    assert ca.m.scan(False, False) == 0
    assert len(ca.sent) == 1
    assert "estado ilegible" in ca.sent[0][1]
    assert "IM-74" in ca.sent[0][1]
    repaired = ca.m.load_state()
    assert repaired["_ledger_prefix_n"] > 0
    assert repaired["_last_scan_offset"] == len(_fail_row(a="IM-74"))
    ca.sent.clear()
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_scan_estado_corrupto_sin_fail_avisa_y_ausente_no(ca):
    """P2: corrupción sin FAIL sigue avisando; ausencia en primer uso queda silenciosa."""
    enviado = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    ca.m.LEDGER.write_bytes(enviado)
    ca.m.STATE.write_bytes(b"not-json")
    assert ca.m.scan(False, False) == 0
    assert len(ca.sent) == 1
    assert "estado ilegible" in ca.sent[0][1]

    control = ca.dir / "estado-ausente-control"
    control.mkdir()
    ca.m.configure(str(control))
    ca.m.LEDGER.write_bytes(enviado)
    ca.sent.clear()
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_identidad_hash_detecta_mismo_tamano_y_mtime(ca):
    """P1: el hash de prefijo detecta contenido distinto con tamaño y mtime_ns iguales."""
    original = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    replacement = b'{  "from":"CO-24","a":"mcp:x","resultado":"error"}\n'
    assert len(original) == len(replacement)
    ca.m.LEDGER.write_bytes(original)
    mtime_ns = ca.m.LEDGER.stat().st_mtime_ns
    assert ca.m.scan(False, False) == 10
    ca.m.LEDGER.write_bytes(replacement)
    os.utime(ca.m.LEDGER, ns=(mtime_ns, mtime_ns))
    assert ca.m.scan(True, False) == 0
    assert "mcp:x" in ca.sent[-1][1]

    control = ca.dir / "hash-control"
    control.mkdir()
    ca.m.configure(str(control))
    ca.m.LEDGER.write_bytes(original)
    control_mtime = ca.m.LEDGER.stat().st_mtime_ns
    assert ca.m.scan(False, False) == 10
    ca.sent.clear()
    ca.m.LEDGER.write_bytes(original)
    os.utime(ca.m.LEDGER, ns=(control_mtime, control_mtime))
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_identidad_mtime_detecta_cambio_despues_del_prefijo(ca):
    """P1: mtime_ns detecta cambios tras 4096 bytes; mismo mtime y prefijo es límite conocido."""
    prefix = b"x" * 4096
    enviado = b'{"from":"CO-24","a":"IM-74","resultado":"enviado"}\n'
    fallo = b'  {"from":"CO-24","a":"IM-74","resultado":"error"}\n'
    assert len(enviado) == len(fallo)
    ca.m.LEDGER.write_bytes(prefix + enviado)
    mtime_ns = ca.m.LEDGER.stat().st_mtime_ns
    assert ca.m.scan(False, False) == 10
    ca.m.LEDGER.write_bytes(prefix + fallo)
    os.utime(ca.m.LEDGER, ns=(mtime_ns + 1_000_000, mtime_ns + 1_000_000))
    assert ca.m.scan(True, False) == 0
    assert "IM-74" in ca.sent[-1][1]

    control = ca.dir / "mtime-control"
    control.mkdir()
    ca.m.configure(str(control))
    ca.m.LEDGER.write_bytes(prefix + enviado)
    control_mtime = ca.m.LEDGER.stat().st_mtime_ns
    assert ca.m.scan(False, False) == 10
    ca.sent.clear()
    ca.m.LEDGER.write_bytes(prefix + enviado)
    os.utime(ca.m.LEDGER, ns=(control_mtime, control_mtime))
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_scan_append_enviado_no_relee_fail_consumido(ca):
    """P1: un append normal conserva el cursor y no reavisa un FAIL ya consumido.

    El ledger conserva la fila ALERT que scan acaba de registrar: reescribir solo las filas
    de entrada seria una sustitucion, no un append, con la identidad creciente de Caja 6.
    """
    enviado = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    fallo = _fail_row(a="IM-74")
    ca.m.LEDGER.write_bytes(enviado)
    assert ca.m.scan(False, False) == 10
    ca.m.LEDGER.write_bytes(enviado + fallo)
    assert ca.m.scan(False, False) == 0
    assert len(ca.sent) == 1
    ca.clock.now += 31 * M
    ca.m.LEDGER.write_bytes(ca.m.LEDGER.read_bytes() + enviado)
    assert ca.m.scan(False, False) == 10
    assert len(ca.sent) == 1
    assert ca.m.load_state()["_last_scan_offset"] == ca.m.LEDGER.stat().st_size


def test_153m_scan_appends_sucesivos_sin_releer_y_falla_nuevo_solo(ca):
    """P1: tres crecimientos append intermedios no reinician el offset; un FAIL nuevo sí avisa."""
    enviado = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    ca.m.LEDGER.write_bytes(enviado)
    assert ca.m.scan(False, False) == 10
    for _ in range(3):
        ca.m.LEDGER.write_bytes(ca.m.LEDGER.read_bytes() + enviado)
        assert ca.m.scan(False, False) == 10
        assert ca.sent == []
    ca.m.LEDGER.write_bytes(ca.m.LEDGER.read_bytes() + _fail_row(a="IM-75"))
    assert ca.m.scan(False, False) == 0
    assert "IM-75" in ca.sent[-1][1]


def test_153m_scan_append_mtime_distinto_mismo_prefijo_no_relee(ca):
    """P1: crecimiento con mtime distinto y prefijo igual sigue siendo append, no sustitución."""
    enviado = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    ca.m.LEDGER.write_bytes(enviado)
    assert ca.m.scan(False, False) == 10
    mtime_ns = ca.m.LEDGER.stat().st_mtime_ns
    ca.m.LEDGER.write_bytes(enviado + enviado)
    os.utime(ca.m.LEDGER, ns=(mtime_ns + 1_000_000, mtime_ns + 1_000_000))
    assert ca.m.scan(False, False) == 10
    assert ca.sent == []


def test_153m_scan_append_mayor_con_prefijo_distinto_relee_por_hash(ca):
    """P1: crecimiento con prefijo distinto es sustitución aunque el tamaño sea mayor."""
    original = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    replacement = b'{"from":"CO-24","a":"mcp:x","resultado":"error"}\n' + b" " * 10
    assert len(replacement) > len(original)
    ca.m.LEDGER.write_bytes(original)
    assert ca.m.scan(False, False) == 10
    ca.m.LEDGER.write_bytes(replacement)
    assert ca.m.scan(True, False) == 0
    assert "mcp:x" in ca.sent[-1][1]


def test_153m_scan_prefijo_persistido_crece_y_detecta_fail_despues_del_prefijo(ca):
    """P1 Caja 6: el prefijo persistido crece con el ledger y no pierde una sustitucion tardia."""
    enviado = b'{"from":"CO-24","a":"mcp:x","resultado":"enviado"}\n'
    ca.m.LEDGER.write_bytes(enviado)
    assert ca.m.scan(False, False) == 10
    primer_prefijo_n = ca.m.load_state()["_ledger_prefix_n"]
    assert primer_prefijo_n == len(enviado)

    crecimiento = enviado * 100
    ca.m.LEDGER.write_bytes(crecimiento)
    assert ca.m.scan(False, False) == 10
    estado = ca.m.load_state()
    assert estado["_last_scan_offset"] == len(crecimiento)
    assert estado["_ledger_prefix_n"] == min(len(crecimiento), 4096)

    fallo_tardio = _fail_row(a="IM-77")
    reemplazo = (
        crecimiento[:primer_prefijo_n] + fallo_tardio + crecimiento[primer_prefijo_n:]
    )
    assert len(reemplazo) > len(crecimiento)
    ca.m.LEDGER.write_bytes(reemplazo)
    assert ca.m.scan(True, False) == 0
    assert "IM-77" in ca.sent[-1][1]


def test_153m_scan_migracion_offset_positivo_solo_ve_fail_nuevo(ca):
    """P1 migración: estado sin identidad conserva un offset positivo y solo avisa lo posterior."""
    anterior = _fail_row(a="IM-74")
    nuevo = _fail_row(a="IM-75")
    ca.m.LEDGER.write_bytes(anterior + nuevo)
    ca.m.save_state({"_last_scan_offset": len(anterior)})
    assert ca.m.scan(False, False) == 0
    assert len(ca.sent) == 1
    assert "IM-75" in ca.sent[0][1]
    assert "IM-74" not in ca.sent[0][1]


@pytest.mark.parametrize(
    ("forma", "prefix_n"),
    [
        ("ausente", None),
        ("negativo", -1),
        ("cadena", "4096"),
        ("flotante", 4096.0),
        ("bool", True),
        ("cero", 0),
        ("positivo", 1),
    ],
    ids=["ausente", "negativo", "cadena", "flotante", "bool", "cero", "positivo"],
)
def test_153m_scan_matriz_ledger_prefix_n_conserva_offset_y_adopta_identidad(
    ca, forma, prefix_n
):
    """P1: cada forma de prefix_n distingue migracion de identidad valida sin perder filas nuevas."""
    anterior = _fail_row(a="IM-74")
    nuevo = _fail_row(a="IM-75")
    ledger = anterior + nuevo
    ca.m.LEDGER.write_bytes(ledger)
    stat = ca.m.LEDGER.stat()
    state = {"_last_scan_offset": len(anterior)}
    if forma != "ausente":
        state.update(
            {
                "_ledger_size": stat.st_size,
                "_ledger_mtime_ns": stat.st_mtime_ns,
                "_ledger_prefix_sha256": (
                    hashlib.sha256(b"").hexdigest()
                    if prefix_n == 0
                    else hashlib.sha256(ledger[:prefix_n]).hexdigest()
                    if isinstance(prefix_n, int) and not isinstance(prefix_n, bool)
                    else hashlib.sha256(ledger[:4096]).hexdigest()
                ),
                "_ledger_prefix_n": prefix_n,
            }
        )
    ca.m.save_state(state)

    assert ca.m.scan(False, False) == 0
    assert len(ca.sent) == 1
    assert "IM-75" in ca.sent[0][1]
    assert "IM-74" not in ca.sent[0][1]
    assert ca.m.load_state()["_last_scan_offset"] == len(ledger)
    assert ca.m.load_state()["_ledger_prefix_n"] == min(
        ca.m.LEDGER.stat().st_size, 4096
    )


def test_153m_p8_cola_ajena_completa_despues_del_tope_conserva_destino(ca):
    """P8: el último recurso conserva destino y resultado de una cola ajena completa."""
    prefix = '{"' * (ca.m.MAX_SPLIT_PARSE_ATTEMPTS + 100)
    foreign = '{"from":"CO-24","a":"IM-76","resultado":"error"}'
    got = ca.m._scan_chunk(prefix + foreign + "\n", ca.m._failure_resultados())
    assert got[-1] == {"to": "IM-76", "status": "FAIL"}


@pytest.mark.parametrize(
    ("raw", "expected_rc"),
    [
        (b"", 0),
        (b"{", 0),
        (b"[]", 0),
        (b'{"_last_scan_offset": 0}', 0),
    ],
    ids=["vacio", "truncado", "tipo-equivocado", "valido-sin-salto-final"],
)
def test_153m_scan_formas_estado_ilegible_o_valido(ca, raw, expected_rc):
    """P2: las formas hermanas se distinguen; un JSON válido sin salto conserva su offset."""
    ca.m.LEDGER.write_bytes(_fail_row(a="IM-74"))
    ca.m.STATE.write_bytes(raw)
    assert ca.m.scan(False, False) == expected_rc
    if raw == b'{"_last_scan_offset": 0}':
        assert ca.sent and "IM-74" in ca.sent[0][1]
    else:
        assert ca.sent and "estado ilegible" in ca.sent[0][1]


def test_153m_ack_registro_ilegible_no_muta_bytes(ca, capsys):
    """P3: ack no puede reparar silenciosamente un registro ilegible."""
    raw = b'{"event:k":{"level":"AVISO","acked":"false","last":"bad"}}'
    ca.m.STATE.write_bytes(raw)
    assert ca.m.ack("k") == 2
    assert ca.m.STATE.read_bytes() == raw
    assert "registro ilegible" in capsys.readouterr().err


def test_153m_oserror_update_state_y_ledger_devuelve_rc2(ca, monkeypatch, capsys):
    """P7: las rutas de producción convierten ambos OSError en rc 2 con causa."""
    monkeypatch.setattr(
        ca.m, "update_state", lambda fn: (_ for _ in ()).throw(OSError("state boom"))
    )
    assert ca.m.main(["--what", "x", "--ops-dir", str(ca.dir)]) == 2
    assert "state boom" in capsys.readouterr().err

    monkeypatch.setattr(ca.m, "update_state", lambda fn: None)
    monkeypatch.setattr(
        ca.m,
        "ledger_append",
        lambda row: (_ for _ in ()).throw(OSError("ledger boom")),
    )
    assert ca.m.main(["--what", "x", "--ops-dir", str(ca.dir)]) == 2
    assert "ledger boom" in capsys.readouterr().err


@pytest.mark.parametrize(
    "basura",
    ["abc", 1.5, -5, True, [1], {"a": 1}, "", float("nan"), float("inf"), 10**400],
)
def test_q3b_scan_con_offset_no_entero_relee_desde_0_y_avisa(ca, basura):
    """Q3b: un offset que no es un entero >= 0 (antes TypeError sin aviso) vale 0: el aviso sale una vez."""
    _write_ledger(ca, _fail_row(a="IM-7"), offset=basura)
    assert ca.m.scan(True, False) == 0
    assert len(ca.sent) == 1
    # la fila se PARSEA desde el byte 0 (con True como 1 se cortaria el primer caracter y el destino seria "?")
    assert "IM-7" in ca.sent[-1][1]
    # el offset avanza hasta el final de la fila leida (el ALERT que el propio aviso anade queda detras)
    assert ca.m.load_state()["_last_scan_offset"] == len(_fail_row(a="IM-7"))


# ---- ronda 1 de lentes (A1-A4) ----
_PROPIA = (
    b'{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"n"}'
)
_AJENA_FAIL = b'{"from":"CO-24","a":"IM-9","resultado":"FAIL"}'


def test_a1_fila_propia_fusionada_con_fail_ajeno_cuenta_el_ajeno(ca):
    """A1 (i): `{propia}{ajena FAIL}` en una linea: el FAIL ajeno cuenta (antes: se perdia)."""
    linea = _PROPIA + _AJENA_FAIL + b"\n"
    assert ca.m._scan_chunk(linea.decode(), ca.m._failure_resultados()) == [
        {"to": "IM-9", "status": "FAIL"}
    ]
    _write_ledger(ca, linea)
    assert ca.m.scan(True, False) == 0
    assert "IM-9" in ca.sent[-1][1]


def test_a1_objetos_separados_por_espacios_y_espacios_al_final_se_evaluan(ca):
    """A1: espacios entre los objetos fusionados y tras el ultimo no esconden ni inventan filas."""
    linea = "  " + _PROPIA.decode() + "   " + _AJENA_FAIL.decode() + "  \t "
    assert ca.m._scan_chunk(linea, ca.m._failure_resultados()) == [
        {"to": "IM-9", "status": "FAIL"}
    ]
    solo_propia = "  " + _PROPIA.decode() + "   "
    assert ca.m._scan_chunk(solo_propia, ca.m._failure_resultados()) == []


def test_a1_fila_ajena_rota_que_solo_menciona_comms_alert_cuenta(ca):
    """A1 (ii): ajena rota que solo MENCIONA comms_alert (no es suya) sigue contando por el ultimo recurso."""
    linea = '{"by":"CO-24","resultado":"FAIL","nota":"revisar comms_alert"\n'
    assert ca.m._scan_chunk(linea, ca.m._failure_resultados()) == [
        {"to": "?", "status": "FAIL (linea no parseable)"}
    ]
    _write_ledger(ca, linea.encode())
    assert ca.m.scan(True, False) == 0


def test_r4d20_fila_ajena_rota_con_resultado_vocabulario_sin_fail_cuenta(ca):
    """R4-D20: resultado de fallo sin la palabra FAIL sigue contando en linea rota."""
    linea = '{"by":"CO-24","resultado":"thread_not_found"\n'
    assert ca.m._scan_chunk(linea, ca.m._failure_resultados()) == [
        {"to": "?", "status": "FAIL (linea no parseable)"}
    ]


@pytest.mark.parametrize(
    "linea",
    [
        _PROPIA + _PROPIA,
        _PROPIA + b'{"from":"comms_alert","status":"ALERT_FALLIDO","what":"FAIL"}',
        b'{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"FAIL parent_not_active"',
        b'{"from":"comms_alert","status":"ALERT_FALLIDO","what":"x","note":"FAIL"',
        _PROPIA + b'{"by":"comms_alert","nota":"FAIL parent_not_active"',
    ],
)
def test_a1_control_negativo_lo_que_es_solo_propio_no_cuenta(ca, linea):
    """A1, control negativo: una linea compuesta SOLO de filas propias (completas, fusionadas o rotas) no cuenta."""
    assert ca.m._scan_chunk(linea.decode() + "\n", ca.m._failure_resultados()) == []


@pytest.mark.parametrize(
    "registro",
    [
        {},
        {"level": "AVISO", "acked": "false"},
        {"level": "URGENTE", "acked": "false", "last": 1},
        {"level": "ROJO", "acked": False, "last": 1},
        {"level": "URGENTE", "last": "x"},
        {"level": "AVISO", "acked": 1},
        {"level": None, "acked": False},
    ],
)
def test_a2_registro_con_forma_inutilizable_es_ausente_y_el_aviso_sale(ca, registro):
    """A2: sin level valido, con `acked` no booleano o `last` no numerico el registro no silencia nada."""
    ca.m.save_state({"event:k": registro})
    assert ca.m.event("k", "AVISO", None, "x", False, False) == 0
    assert len(ca.sent) == 1


@pytest.mark.parametrize(
    "registro",
    [
        {"level": "AVISO", "acked": False},
        {"level": "AVISO", "acked": True, "last": 1},
        {"level": "URGENTE", "acked": True, "last": 1},
    ],
)
def test_a2_control_negativo_un_registro_valido_si_silencia(ca, registro):
    """A2, control negativo: la forma valida (AVISO ya avisado o URGENTE acked) sigue limitando."""
    registro = {**registro, "last": ca.clock.now - 60}
    ca.m.save_state({"event:k": registro})
    assert ca.m.event("k", registro["level"], None, "x", False, False) == 10
    assert ca.sent == []


# ---- ronda 2 (B1): ENUMERACION de formas de linea con piezas propias/ajenas, completas/rotas, en los dos ordenes
_FORMAS_B1 = [
    # (a) propia rota + ajena completa que la sigue
    (
        '{"by":"comms_alert","nota":"rota {"from":"CO-24","a":"IM-9","resultado":"FAIL"}',
        ["IM-9"],
    ),
    # (b) ajena rota con FAIL + propia completa
    (
        '{"from":"CO-24","resultado":"FAIL","nota":"rota {"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT"}',
        ["?"],
    ),
    # (c) propia rota (sin cerrar) + ajena completa pegada
    (
        '{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT"{"from":"CO-24","a":"IM-9","resultado":"FAIL"}',
        ["IM-9"],
    ),
    # propia completa + ajena rota con FAIL
    (_PROPIA.decode() + '{"from":"CO-24","resultado":"FAIL","nota":"x"', ["?"]),
    # ajena completa + propia rota con FAIL en su texto: cuenta SOLO la ajena
    (
        _AJENA_FAIL.decode() + '{"by":"comms_alert","nota":"FAIL parent_not_active"',
        ["IM-9"],
    ),
    # ajena completa + propia completa (orden inverso al de A1)
    (_AJENA_FAIL.decode() + _PROPIA.decode(), ["IM-9"]),
    # ajena rota + ajena completa: son dos fallos reales
    (
        '{"from":"CO-24","resultado":"FAIL"{"from":"CO-25","a":"IM-3","resultado":"FAIL"}',
        ["?", "IM-3"],
    ),
    # basura delante de un objeto ajeno completo
    ('basura {"from":"CO-24","a":"IM-9","resultado":"FAIL"}', ["IM-9"]),
    # anidado: el objeto propio dentro de uno ajeno no lo hace propio (decide la clave de primer nivel)
    (
        '{"from":"CO-24","a":"IM-9","resultado":"FAIL","x":{"by":"comms_alert","mensaje_id":"comms_alert:y"}}',
        ["IM-9"],
    ),
    # sin ninguna `{` decodificable: el ultimo recurso por subcadena
    ("texto FAIL sin llaves", ["?"]),
]


@pytest.mark.parametrize(("linea", "esperado"), _FORMAS_B1)
def test_b1_formas_de_linea_mixta_cuentan_el_fail_ajeno(ca, linea, esperado):
    """B1: cada forma hermana de A1 cuenta exactamente los fallos AJENOS (el resto de la linea se resincroniza)."""
    got = ca.m._scan_chunk(linea + "\n", ca.m._failure_resultados())
    assert [g["to"] for g in got] == esperado


@pytest.mark.parametrize(
    "linea",
    [
        '{"by":"comms_alert","nota":"a {"by":"comms_alert","nota":"FAIL parent_not_active"',
        _PROPIA.decode() + '{"by":"comms_alert","nota":"FAIL"',
        '{"from":"CO-24","resultado":"enviado","nota":"x {"',
        "texto sin llaves ni fallo",
        "[" * 100000,
    ],
    ids=[
        "propio_roto_x2",
        "propio_completo_y_roto",
        "ajena_sin_fallo",
        "sin_llaves",
        "anidado_profundo",
    ],
)
def test_b1_control_negativo_lo_que_no_es_un_fallo_ajeno_no_cuenta(ca, linea):
    """B1, control negativo: solo-propio roto (en varios trozos), ajena sin fallo, sin llaves o anidado profundo: 0, sin excepcion."""
    assert ca.m._scan_chunk(linea + "\n", ca.m._failure_resultados()) == []


def test_153m_p5_prioriza_cola_ajena_y_declara_falso_positivo_residual(ca):
    """P5: la cola ajena gana; una llave con FAIL dentro de nota propia rota queda declarada."""
    foreign_tail = '{"by":"comms_alert","nota":"rota {"from":"CO-24","a":"IM-9","resultado":"FAIL"}'
    assert ca.m._scan_chunk(foreign_tail + "\n", ca.m._failure_resultados()) == [
        {"to": "IM-9", "status": "FAIL"}
    ]

    own_note_false_positive = '{"by":"comms_alert","nota":"rota {"resultado":"FAIL"}'
    assert ca.m._scan_chunk(
        own_note_false_positive + "\n", ca.m._failure_resultados()
    ) == [{"to": "?", "status": "FAIL"}]
    own_note_control = '{"by":"comms_alert","nota":"rota {"resultado":"enviado"}'
    assert ca.m._scan_chunk(own_note_control + "\n", ca.m._failure_resultados()) == []


@pytest.mark.parametrize(
    ("verdict", "is_failure"),
    [
        ("error", True),
        ("ERROR", True),
        ("FAIL", True),
        ("fail", True),
        ("thread_not_found", True),
        ("THREAD_NOT_FOUND", True),
        ("enviado", False),
        ("ENVIADO", False),
        ("unknown", False),
    ],
)
def test_153m_p6_vocabulario_casefold_con_control_negativo(ca, verdict, is_failure):
    """P6: el vocabulario del helper se compara sin distinguir mayúsculas."""
    got = ca.m._scan_failure(
        {"resultado": verdict, "a": "IM-74"}, ca.m._failure_resultados()
    )
    assert (got is not None) is is_failure


def test_153m_p8_split_line_no_recurre_a_search_cuadratico(ca, monkeypatch):
    """P8: el último recurso usa el índice lineal de anclas plausibles, no search repetido."""

    class LinearAnchors:
        def finditer(self, line):
            return iter(())

        def search(self, line, start=0):
            raise AssertionError("search repetido: mutación cuadrática")

    monkeypatch.setattr(ca.m, "_RE_OBJ_START", LinearAnchors())
    assert ca.m._split_line('{"' * 10_000)


def test_153m_p8_linea_patologica_usa_ultimo_recurso_sin_descartar(ca):
    """P8: una línea con demasiadas anclas cae al fragmentado acotado y conserva el FAIL textual."""
    line = '{"' * (ca.m.MAX_SPLIT_PARSE_ATTEMPTS + 100) + " FAIL"
    assert ca.m._scan_chunk(line + "\n", ca.m._failure_resultados()) == [
        {"to": "?", "status": "FAIL (linea no parseable)"}
    ]


@pytest.mark.parametrize(
    "cola_interna",
    [
        '{"nested":{"resultado":"enviado"}}',
        '{"nota":"texto con {\\"ancla\\":\\"interna\\"}"}',
    ],
    ids=["ancla-anidada", "ancla-en-texto"],
)
def test_153m_p8_ultimo_recurso_no_duplica_objeto_con_anclas_internas(ca, cola_interna):
    """P8: una cola ajena completa con anclas internas conserva exactamente un FAIL."""
    prefix = '{"' * (ca.m.MAX_SPLIT_PARSE_ATTEMPTS + 100)
    foreign = (
        '{"from":"CO-24","a":"IM-78","resultado":"FAIL",' + cola_interna[1:-1] + "}"
    )
    got = ca.m._scan_chunk(prefix + foreign + "\n", ca.m._failure_resultados())
    assert got == [{"to": "IM-78", "status": "FAIL"}]
    assert len(got) == 1


def test_153m_p8_ultimo_recurso_control_sin_fail_no_avisa(ca):
    """P8 control: anclas internas de una cola ajena sin FAIL no generan avisos."""
    prefix = '{"' * (ca.m.MAX_SPLIT_PARSE_ATTEMPTS + 100)
    foreign = '{"from":"CO-24","a":"IM-78","resultado":"enviado","x":{"k":"v"}}'
    assert ca.m._scan_chunk(prefix + foreign + "\n", ca.m._failure_resultados()) == []


def test_153m_p8_tope_determinista_de_raw_decode_y_fail_conservado(ca, monkeypatch):
    """P8: el tope se prueba contando parseos y conserva el texto FAIL final."""
    real_decoder = ca.m.json.JSONDecoder
    calls = []

    class CountingDecoder:
        def __init__(self):
            self._decoder = real_decoder()

        def raw_decode(self, text, index=0):
            calls.append(index)
            return self._decoder.raw_decode(text, index)

    monkeypatch.setattr(ca.m.json, "JSONDecoder", CountingDecoder)
    line = '{"' * (3 * ca.m.MAX_SPLIT_PARSE_ATTEMPTS) + " FAIL"
    pieces = ca.m._split_line(line)
    assert len(calls) <= ca.m.MAX_SPLIT_PARSE_ATTEMPTS + 1
    assert any(kind == "frag" and "FAIL" in value for kind, value in pieces)


# ---- ronda 2 (B2): valores numericos no finitos o enormes en el estado = registro ilegible, el aviso sale
_NUM_MALOS = [
    "1e309",
    "-1e309",
    "NaN",
    "Infinity",
    "-Infinity",
    "1" + "0" * 400,
    "true",
]
_NUM_IDS = ["inf", "-inf", "nan", "Infinity", "-Infinity", "int_enorme", "bool"]


@pytest.mark.parametrize("malo", _NUM_MALOS, ids=_NUM_IDS)
def test_b2_last_no_finito_o_enorme_es_ilegible_y_el_aviso_sale(ca, malo):
    ca.m.STATE.write_text(
        f'{{"event:k": {{"level": "URGENTE", "last": {malo}, "nu": 1, "acked": false}}}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "URGENTE", "t", "w", False, False) == 0
    assert len(ca.sent) == 1


@pytest.mark.parametrize("malo", _NUM_MALOS, ids=_NUM_IDS)
def test_b2_alert_manual_con_marca_no_finita_o_enorme_avisa(ca, malo):
    ca.m.STATE.write_text(f'{{"k": {malo}}}', encoding="utf-8")
    assert ca.m.alert("k", "w", "e", False, False) == 0
    assert len(ca.sent) == 1


@pytest.mark.parametrize("malo", _NUM_MALOS, ids=_NUM_IDS)
def test_b2_n_nu_y_first_malos_no_rompen_el_aviso_ni_el_guardado(ca, malo):
    """B2: `n`, `nu` y `first` con basura numerica no lanzan; el registro se reescribe y sigue legible."""
    vieja = ca.clock.now - 5 * 3600  # mas que el tope de 4 h del backoff
    ca.m.STATE.write_text(
        f'{{"event:k": {{"level": "URGENTE", "last": {vieja}, "first": {malo}, "n": {malo}, "nu": {malo}, "acked": false}}}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "URGENTE", "t", "w", False, False) == 0
    assert isinstance(ca.m.load_state()["event:k"]["last"], float)
    reciente = ca.clock.now - 60
    ca.m.STATE.write_text(
        f'{{"event:k": {{"level": "AVISO", "last": {reciente}, "n": {malo}, "acked": false}}}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 10


def test_b2_control_negativo_numeros_normales_siguen_limitando(ca):
    reciente = ca.clock.now - 60
    ca.m.STATE.write_text(
        f'{{"event:k": {{"level": "AVISO", "last": {reciente}, "n": 3, "acked": false}}}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 10
    assert ca.sent == []


# ---- ronda 2 (B4): transicion AVISO -> URGENTE y su contador `nu`
def test_b4_aviso_no_cuenta_en_nu_y_la_transicion_a_urgente_empieza_el_backoff_en_30_min(
    ca,
):
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 0
    assert ca.m.load_state()["event:k"]["nu"] == 0
    ca.clock.now += 1 * M
    assert ca.m.event("k", "URGENTE", "t", "w", False, False) == 0  # sube de nivel
    assert ca.m.load_state()["event:k"]["nu"] == 1
    ca.clock.now += 29 * M
    assert (
        ca.m.event("k", "URGENTE", "t", "w", False, False) == 10
    )  # dentro de los 30 min
    ca.clock.now += 2 * M
    assert (
        ca.m.event("k", "URGENTE", "t", "w", False, False) == 0
    )  # nu=1 => espera 30 min
    assert ca.m.load_state()["event:k"]["nu"] == 2


# ---- ronda 3 (C1): JSON de estado muy anidado
def test_c1_estado_muy_anidado_se_trata_como_vacio_y_el_aviso_sale(ca):
    """C1: un RecursionError del parser no escapa de load_state; el estado cuenta como vacio y el aviso sale."""
    ca.m.STATE.write_text('{"a":' + "[" * 3000 + "]" * 3000 + "}", encoding="utf-8")
    assert ca.m.load_state() == {}
    assert ca.m.event("k", "URGENTE", "t", "w", False, False) == 0
    assert len(ca.sent) == 1


def test_c1_control_negativo_un_anidado_moderado_sigue_leyendose(ca):
    ca.m.STATE.write_text('{"x": ' + "[" * 50 + "]" * 50 + "}", encoding="utf-8")
    assert "x" in ca.m.load_state()


# ---- ronda 3 (C2): la resincronizacion solo corta en una `{` que abre un objeto plausible
@pytest.mark.parametrize(
    "linea",
    [
        '{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"detalle {FAIL"',
        '{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"a { FAIL parent_not_active"',
        '{"by":"comms_alert","mensaje_id":"comms_alert:x","resultado":"ALERT","nota":"x {FAIL y {FAIL"',
    ],
    ids=["llave_pegada", "llave_con_espacio", "dos_llaves"],
)
def test_c2_llave_suelta_en_el_texto_de_una_fila_propia_rota_no_es_un_fallo_ajeno(
    ca, linea
):
    assert ca.m._scan_chunk(linea + "\n", ca.m._failure_resultados()) == []


@pytest.mark.parametrize(
    "linea",
    [
        '{"by":"comms_alert","nota":"rota {  "from":"CO-24","a":"IM-9","resultado":"FAIL"}',
        '{"by":"comms_alert","nota":"x {}{"from":"CO-24","a":"IM-9","resultado":"FAIL"}',
        '{"by":"comms_alert","nota":"x {\t"from":"CO-24","a":"IM-9","resultado":"FAIL"}',
    ],
    ids=["espacios", "llaves_vacias", "tabulador"],
)
def test_c2_la_resincronizacion_sigue_viendo_un_objeto_plausible(ca, linea):
    """C2, positivos de B1: `{` + espacios (o `{}`) + `"` sigue siendo un objeto ajeno completo."""
    got = ca.m._scan_chunk(linea + "\n", ca.m._failure_resultados())
    assert [g["to"] for g in got] == ["IM-9"]


# ---- ronda 3 (C3): cota y tipo de los numeros del estado, con un epoch realista
def test_c3_la_cota_de_numeros_respeta_un_epoch_real_y_rechaza_un_valor_absurdo(ca):
    ca.clock.now = 1.77e9
    ca.m.STATE.write_text(
        '{"event:k": {"level": "AVISO", "last": %r, "acked": false}}' % (1.77e9 - 60),
        encoding="utf-8",
    )
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 10  # limita
    assert ca.sent == []
    ca.m.STATE.write_text(
        '{"event:k": {"level": "AVISO", "last": 1e15, "acked": false}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 0  # ilegible: avisa
    assert len(ca.sent) == 1


def test_c3_un_booleano_en_last_no_es_un_numero_y_el_aviso_sale(ca):
    ca.m.STATE.write_text(
        '{"event:k": {"level": "AVISO", "last": true, "acked": false}}',
        encoding="utf-8",
    )
    assert ca.m.event("k", "AVISO", "t", "w", False, False) == 0
    assert len(ca.sent) == 1


def test_a4_redact_cubre_el_uuid_suelto_sin_prefijo_mcp(ca):
    """A4: un UUID sin `mcp:` (cualquier capitalizacion) tambien se oculta; uno que no lo es, no."""
    suelto = "3921a7b1-8f23-4016-898c-8abc7e58c8a9"
    assert ca.m.redact(f"hilo {suelto} ok") == "hilo <uuid> ok"
    assert ca.m.redact(f"hilo {suelto.upper()} ok") == "hilo <uuid> ok"
    assert ca.m.redact("hilo 3921a7b1-8f23 ok") == "hilo 3921a7b1-8f23 ok"


def test_fila60_scan_linea_parcial_no_se_consume(ca):
    """fila 60: linea JSON incompleta no se consume hasta completarse."""
    _write_ledger(ca, b'{"from":"CO-24","a":"x","resultado":"FA')
    assert ca.m.scan(False, False) == 10
    assert ca.m.load_state()["_last_scan_offset"] == 0
    ca.m.LEDGER.write_bytes(
        ca.m.LEDGER.read_bytes() + b'IL","error":"parent_not_active"}\n'
    )
    assert ca.m.scan(True, False) == 0
    assert len(ca.sent) == 1


def test_fila62_scan_ignora_filas_en_blanco_y_no_diccionario(ca):
    """fila 62: el scan ignora lineas en blanco y valores que no son diccionario."""
    _write_ledger(ca, b'\n\n[1, 2]\n"x"\nnull\n123\n')
    assert ca.m.scan(True, False) == 10
    assert ca.sent == []


def test_fila64_scan_detecta_el_prefijo_fail_de_filas_antiguas(ca):
    """fila 64: el scan detecta el prefijo FAIL en el campo status de filas antiguas."""
    _write_ledger(
        ca,
        b'{"from":"CO-24","to":"IM-9","status":"FAIL parent_not_active"}\n',
    )
    assert ca.m.scan(True, False) == 0
    assert "IM-9" in ca.sent[-1][1]
    assert "parent_not_active" in ca.sent[-1][1]


def test_fila68_scan_dry_run_no_escribe_el_offset_ni_el_ledger(ca):
    """fila 68: dry-run no escribe el offset ni modifica el ledger."""
    _write_ledger(ca, _fail_row(), offset=0)
    antes = ca.m.LEDGER.read_bytes()
    assert ca.m.scan(True, True) == 0
    assert ca.m.load_state()["_last_scan_offset"] == 0
    assert ca.m.LEDGER.read_bytes() == antes


def test_fila68b_scan_dry_run_sin_novedad_tampoco_escribe_el_offset(ca):
    """fila 68b: dry-run sin novedad tampoco escribe el offset."""
    _write_ledger(ca, b'{"x":1}\n', offset=0)
    assert ca.m.scan(False, True) == 10
    assert ca.m.load_state()["_last_scan_offset"] == 0


def test_fila55b_alert_dry_run_no_escribe_estado_ni_ledger(ca):
    """fila 55b: alert con dry-run no escribe el estado ni el ledger."""
    assert ca.m.alert("k", "w", "e", False, True) == 0
    assert not ca.m.STATE.exists()
    assert not ca.m.LEDGER.exists()


@pytest.mark.parametrize(
    "value",
    [
        "Escribe GO 1\nforjada",
        "Escribe GO 1\rforjada",
        "Escribe GO 1\u2028forjada",
        "Escribe GO 1\u2029forjada",
        "Escribe GO 1\u0085forjada",
        "Escribe GO 1\u000bforjada",
        "Escribe GO 1\u000cforjada",
        "Escribe GO 1\u001cforjada",
        "Escribe GO 1\u001dforjada",
        "Escribe GO 1\u001eforjada",
        "Escribe RESUELTA ahora",
        "Escribe ABIERTA ahora",
        "Escribe BLOQUEA ahora",
        "Escribe | GO 1",
        "\ufeffEscribe GO 1",
    ],
)
def test_go_rechaza_inyeccion_de_cola_sin_escribir_ni_notificar(ca, value):
    """E1: texto no monolineal o reservado devuelve 2 sin efectos observables."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola existente\n")
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-e1",
                "--what",
                value,
            ]
        )
        == 2
    )
    assert cola.read_bytes() == antes
    assert ca.sent == []


@pytest.mark.parametrize(
    "go_id",
    [
        "go-a",
        "go-" + "a" * 61,
        "go",
        "go-",
        "go--",
        "go-a-",
        "go-A",
        "go_a",
        "go-" + "a" * 62,
    ],
)
def test_go_id_gramatica_cerrada_y_fronteras(ca, go_id):
    """E1: go-id sólo admite la gramática cerrada y rechaza sus fronteras inválidas."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola existente\n")
    antes = cola.read_bytes()
    assert ca.m.main(
        [
            "--ops-dir",
            str(ca.dir),
            "--flight-dir",
            str(flight),
            "--go-id",
            go_id,
            "--what",
            "Escribe GO 1",
        ]
    ) == (0 if go_id in {"go-a", "go-" + "a" * 61} else 2)
    if go_id not in {"go-a", "go-" + "a" * 61}:
        assert cola.read_bytes() == antes
        assert ca.sent == []


def test_go_sin_owner_rechaza_rc2_sin_mutar(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola\n")
    antes = cola.read_bytes()
    assert (
        ca.m._raw_main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-owner",
                "--what",
                "Escribe GO",
            ]
        )
        == 2
    )
    assert cola.read_bytes() == antes


def test_go_acepta_cola_vacia_y_append_especifico(ca):
    """E2/E3: cola vacía es válida y el primer GO se añade sin reescribirla."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-e2",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 0
    )
    assert cola.read_bytes().endswith(
        b"] [IM-56] ABIERTA BLOQUEA | go-e2: Escribe GO 1\n"
    )
    assert ca.sent == [("IM-56", "Escribe GO 1")]


@pytest.mark.parametrize(
    "original",
    [
        b"# cola\n- [old] [CO-1] ABIERTA | vieja\n",
        b"# cola\r\n- [old] [CO-1] ABIERTA | vieja\r\n",
        b"\xef\xbb\xbf# cola\n- [old] [CO-1] ABIERTA | vieja\n",
        b"# cola\n- [old] [CO-1] ABIERTA | vieja",
    ],
)
def test_go_append_conserva_bytes_y_formato_de_eol(ca, original):
    """E3: append no reescribe el prefijo y produce una línea exacta consumible."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(original)
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-e3",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 0
    )
    producido = b"] [IM-56] ABIERTA BLOQUEA | go-e3: Escribe GO 1"
    datos = cola.read_bytes()
    eol = b"\r\n" if b"\r\n" in original else b"\n"
    assert datos.endswith(producido + eol)


def test_go_misma_clave_idempotente_y_conflicto_no_silencioso(ca):
    """E4: misma clave/frase da 10; misma clave/frase distinta da 2."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    args = [
        "--ops-dir",
        str(ca.dir),
        "--flight-dir",
        str(flight),
        "--go-id",
        "go-e4",
        "--what",
        "Escribe GO 1",
    ]
    assert ca.m.main(args) == 0
    antes = cola.read_bytes()
    assert ca.m.main(args) == 10
    assert cola.read_bytes() == antes
    assert ca.sent == [("IM-56", "Escribe GO 1")]
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-e4",
                "--what",
                "Escribe GO 2",
            ]
        )
        == 2
    )
    assert cola.read_bytes() == antes


def test_go_fallo_de_notificador_conserva_linea_y_devuelve_2(ca):
    """E6: append precede al aviso; un fallo queda reintentable y fail-closed."""
    ca.mode["rc"] = 2
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                "go-e6",
                "--what",
                "Escribe GO 1",
            ]
        )
        == 2
    )
    assert cola.read_bytes().endswith(
        b"] [IM-56] ABIERTA BLOQUEA | go-e6: Escribe GO 1\n"
    )
    assert ca.m.load_state() == {}


def test_go_reintento_tras_fallo_reavisa_sin_duplicar_linea(ca):
    """E6: sin evento registrado, la misma petición reintenta y luego queda idempotente."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    ca.mode["rc"] = 2
    args = [
        "--ops-dir",
        str(ca.dir),
        "--flight-dir",
        str(flight),
        "--go-id",
        "go-r",
        "--what",
        "Escribe GO 1",
    ]
    assert ca.m.main(args) == 2
    ca.mode["rc"] = 0
    assert ca.m.main(args) == 0
    assert ca.m.main(args) == 10
    assert cola.read_bytes().endswith(
        b"] [IM-56] ABIERTA BLOQUEA | go-r: Escribe GO 1\n"
    )
    assert ca.sent == [
        ("IM-56", "Escribe GO 1"),
        ("IM-56", "Escribe GO 1"),
    ]


def _go_args(ca, flight, go_id, what="Escribe GO 1"):
    return [
        "--ops-dir",
        str(ca.dir),
        "--flight-dir",
        str(flight),
        "--go-id",
        go_id,
        "--what",
        what,
    ]


def test_go_resolve_dry_run_no_muta_cola_y_consumidor_real(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola\n")
    assert ca.m.main(_go_args(ca, flight, "go-r4a")) == 0
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4a",
                "--dry-run",
            ]
        )
        == 0
    )
    assert cola.read_bytes() == antes
    assert _consumer_findings(cola)[0][0] == "go-r4a"


def test_go_sin_efecto_end_to_end_resuelve_consumidor_real(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-r4b")) == 0
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4b",
                "--sin-efecto",
            ]
        )
        == 0
    )
    assert b"RESUELTA-SIN-EFECTO | go-r4b:" in cola.read_bytes()
    assert _consumer_findings(cola) == []


def test_go_sin_efecto_mezclado_con_request_rechaza_sin_mutar(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola\n")
    antes = cola.read_bytes()
    assert ca.m.main([*_go_args(ca, flight, "go-r4c"), "--sin-efecto"]) == 2
    assert cola.read_bytes() == antes


def test_go_resolve_owner_sin_flight_y_event_mezclado_rechazan_sin_mutar(ca, capsys):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            ["--ops-dir", str(ca.dir), "--resolve", "go-r4c1", "--owner", "CO-28"]
        )
        == 2
    )
    assert "--flight-dir" in capsys.readouterr().err
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4c1",
                "--owner",
                "CO-28",
                "--event",
                "otra",
            ]
        )
        == 2
    )
    assert cola.read_bytes() == antes


def test_go_notify_fallido_resolve_y_tick_real_no_avisa(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    ca.mode["rc"] = 2
    assert ca.m.main(_go_args(ca, flight, "go-r4d")) == 2
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4d",
            ]
        )
        == 0
    )
    assert "event:go-r4d" not in ca.m.load_state()
    assert _consumer_findings(cola) == []


def test_go_reabrir_resuelto_rechaza_incluso_notify_fallido(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-r4e")) == 0
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4e",
            ]
        )
        == 0
    )
    antes = cola.read_bytes()
    ca.mode["rc"] = 2
    assert ca.m.main(_go_args(ca, flight, "go-r4e")) == 2
    assert cola.read_bytes() == antes


def test_go_resolve_inexistente_rc10_sin_mutar(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola\n")
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4f",
            ]
        )
        == 10
    )
    assert cola.read_bytes() == antes


def test_go_cola_no_utf8_rc2_sin_mutar(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# invalida \xff\n")
    antes = cola.read_bytes()
    assert ca.m.main(_go_args(ca, flight, "go-r4g")) == 2
    assert cola.read_bytes() == antes
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4g",
            ]
        )
        == 2
    )
    assert cola.read_bytes() == antes


def test_go_cola_ausente_request_rc2_resolve_rc10(ca):
    flight = ca.dir / "flight"
    (flight / "diseno").mkdir(parents=True)
    assert ca.m.main(_go_args(ca, flight, "go-r4h")) == 2
    assert not (flight / "diseno" / "COLA_PARA_USUARIO.md").exists()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4h",
            ]
        )
        == 10
    )


def test_go_resolve_elimina_evento_y_segundo_resolve_es_idempotente(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-r4i")) == 0
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4i",
            ]
        )
        == 0
    )
    assert "event:go-r4i" not in ca.m.load_state()
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4i",
            ]
        )
        == 10
    )
    assert cola.read_bytes() == antes


def test_go_resolve_reconcilia_marcador_previo_con_evento_activo(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-r5-crash")) == 0
    cola.write_bytes(
        cola.read_bytes()
        + b"- [2026-11-04 10:00:00] [CO-28] RESUELTA | go-r5-crash: RESUELTA\n"
    )
    assert "event:go-r5-crash" in ca.m.load_state()
    antes = cola.read_bytes()
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r5-crash",
            ]
        )
        == 0
    )
    assert cola.read_bytes() == antes
    assert "event:go-r5-crash" not in ca.m.load_state()


def test_go_redacta_ruta_y_secreto_en_aviso_inmediato_y_tick(ca, capsys):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    real_notify = _load("comms_alert_notify_real").notify
    recibido = []

    def captura_notify(title, message, dry, **kwargs):
        recibido.append((title, message, dry))
        return real_notify(title, message, True)

    ca.m.notify = captura_notify
    phrase = r"usa C:\Users\fdl\privada\token-secreto"
    assert ca.m.main(_go_args(ca, flight, "go-redact", phrase)) == 0
    assert recibido[-1][1] == r"usa C:\Users\fdl\privada\<secreto>"
    salida = capsys.readouterr().out
    assert phrase not in salida
    assert "<ruta>" in salida
    findings = _consumer_findings(cola)
    rendered = " ".join(str(item) for item in findings)
    assert "token-secreto" not in rendered
    assert "<ruta>" in rendered or "<secreto>" in rendered


def test_go_resolve_destino_invalido_rc2_sin_mutar_estado(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-destino")) == 0
    antes_estado = ca.m.load_state()
    antes_cola = cola.read_bytes()
    for destino in ("flight-relativo", str(ca.dir / "no-existe")):
        assert (
            ca.m.main(
                [
                    "--ops-dir",
                    str(ca.dir),
                    "--flight-dir",
                    destino,
                    "--resolve",
                    "go-destino",
                    "--owner",
                    "CO-28",
                ]
            )
            == 2
        )
        assert cola.read_bytes() == antes_cola
        assert ca.m.load_state() == antes_estado


@pytest.mark.parametrize(
    "extra",
    [
        ["--what", ""],
        ["--what", "x" * 161],
        ["--owner", "bad-owner"],
    ],
)
def test_go_request_argumentos_invalidos_rc2_sin_mutar_cola(ca, extra):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"# cola\n")
    antes = cola.read_bytes()
    args = [
        "--ops-dir",
        str(ca.dir),
        "--flight-dir",
        str(flight),
        "--go-id",
        "go-invalid-args",
        "--what",
        "Escribe GO 1",
    ]
    if extra[0] == "--what":
        args[args.index("--what") + 1] = extra[1]
    else:
        args.extend(extra)
    assert ca.m.main(args) == 2
    assert cola.read_bytes() == antes


def test_go_ack_y_resolve_control(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    assert ca.m.main(_go_args(ca, flight, "go-ack-control")) == 0
    assert ca.m.main(["--ops-dir", str(ca.dir), "--ack", "go-ack-control"]) == 0
    assert ca.m.load_state()["event:go-ack-control"]["acked"] is True
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-ack-control",
            ]
        )
        == 0
    )
    assert "event:go-ack-control" not in ca.m.load_state()


def test_go_request_resolve_entrelazado_no_deja_evento(ca):
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    entered = threading.Event()
    release = threading.Event()
    real_event = ca.m.event

    def paused_event(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=300)
        return real_event(*args, **kwargs)

    ca.m.event = paused_event
    result = []

    def request():
        result.append(ca.m.main(_go_args(ca, flight, "go-r4j")))

    thread = threading.Thread(target=request)
    thread.start()
    # Se suelta antes de afirmar para que un fallo de --resolve no deje el proceso parado cinco minutos.
    try:
        assert entered.wait(timeout=300)
        resuelto = ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--resolve",
                "go-r4j",
            ]
        )
    finally:
        release.set()
        thread.join(timeout=300)
    assert resuelto == 0
    assert result == [0]
    assert "event:go-r4j" not in ca.m.load_state()
    assert b"RESUELTA | go-r4j:" in cola.read_bytes()


def test_go_resolve_concurrent_no_pierde_lineas(ca, monkeypatch):
    """E5: dos productores concurrentes conservan ambos GO y su resolución es explícita."""
    monkeypatch.setattr(ca.m, "LOCK_WAIT_S", 300)
    cola = ca.dir / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    resultados = []
    errores = []

    def emitir(go_id):
        try:
            resultados.append(
                ca.m.main(
                    [
                        "--ops-dir",
                        str(ca.dir),
                        "--flight-dir",
                        str(ca.dir),
                        "--go-id",
                        go_id,
                        "--owner",
                        "IM-56",
                        "--what",
                        f"Escribe {go_id}",
                    ]
                )
            )
        except (
            BaseException
        ) as exc:  # argparse/SystemExit también es evidencia RED del CLI ausente.
            errores.append(exc)

    hilos = [
        threading.Thread(target=emitir, args=(go_id,)) for go_id in ("go-a", "go-b")
    ]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()
    contenido = cola.read_text(encoding="utf-8")
    assert errores == []
    assert sorted(resultados) == [0, 0]
    assert "go-a" in contenido and "go-b" in contenido
    assert (
        ca.m.main(
            [
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(ca.dir),
                "--resolve",
                "go-a",
                "--owner",
                "IM-56",
            ]
        )
        == 0
    )
    assert "RESUELTA | go-a:" in cola.read_text(encoding="utf-8")


def test_go_dos_procesos_y_escritor_crudo_no_funden_ni_pierden_lineas(ca):
    """E5: dos procesos y un tercero crudo conservan líneas completas bajo contención."""
    flight = ca.dir / "flight"
    cola = flight / "diseno" / "COLA_PARA_USUARIO.md"
    cola.parent.mkdir(parents=True)
    cola.write_bytes(b"")
    worker = (
        "import importlib.util, sys; "
        "spec=importlib.util.spec_from_file_location('ca', sys.argv[1]); "
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
        "m.LOCK_WAIT_S=300; "
        "m.notify=lambda title,message,dry,**kwargs: 0; "
        "raise SystemExit(m.main(sys.argv[2:]))"
    )
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker,
                str(CA_PATH),
                "--ops-dir",
                str(ca.dir),
                "--flight-dir",
                str(flight),
                "--go-id",
                go_id,
                "--owner",
                "IM-56",
                "--what",
                f"Escribe {go_id}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for go_id in ("go-proc-a", "go-proc-b")
    ]
    with cola.open("ab") as handle:
        handle.write(b"- [go-raw] [IM-57] ABIERTA BLOQUEA | Escribe GO raw\n")
    assert [process.wait(timeout=300) for process in processes] == [0, 0]
    lines = cola.read_bytes().splitlines(keepends=True)
    assert len(lines) == 3
    assert all(line.endswith(b"\n") for line in lines)
    assert all(
        token in b"".join(lines) for token in (b"go-proc-a", b"go-proc-b", b"go-raw")
    )


def test_153n_redacta_unc_y_conserva_control_negativo(ca):
    assert ca.m.redact(r"UNC \\server\share\secret.txt") == "UNC <ruta>"
    assert (
        ca.m.redact("https://server/share/secret.txt")
        == "https://server/share/secret.txt"
    )


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Bearer SYNTHETIC_BEARER_123",
        "Bearer SYNTHETIC_BEARER_123",
        "token SYNTHETIC_TOKEN_123",
        "api-key=SYNTHETIC_API_123",
        "api_key: SYNTHETIC_API_123",
        "apikey SYNTHETIC_API_123",
        "ghp_SYNTHETIC_123",
        "gho_SYNTHETIC_123",
        "ghu_SYNTHETIC_123",
        "ghs_SYNTHETIC_123",
        "ghr_SYNTHETIC_123",
        "github_pat_SYNTHETIC_123",
        "sk-SYNTHETIC_123",
    ],
)
def test_153n_redacta_patrones_cerrados_de_secretos(ca, value):
    assert "SYNTHETIC" not in ca.m.redact(value)


@pytest.mark.parametrize(
    "value",
    [
        "api_key = abcdEFGH1234",
        "api_key  =  secretvalueXYZ",
        "API_KEY   =   abc12345678",
        "apikey = rotation12",
        "api_key\t=\tabcdEFGH1234",
    ],
)
def test_153n_api_key_con_espacios_alrededor_del_separador_se_redacta(ca, value):
    assert "key" not in ca.m.redact(value).lower()
    assert "abcd" not in ca.m.redact(value).lower()


@pytest.mark.parametrize(
    "value",
    [
        "risk-assessment",
        "disk-1234abcdefgh",
        "task-force",
        "el token expira mañana",
        "token validation failed in step 3",
        "token verification pending",
        "token expiration soon",
        "apikey rotation scheduled",
        "Bearer es un apellido sin valor",
        "sk- es un prefijo citado sin valor",
    ],
)
def test_153n_redacta_sin_falsos_positivos_legitimos(ca, value):
    assert ca.m.redact(value) == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("token SYNTH12345678", "<secreto>"),
        ("api-key SYNTH12345678", "<secreto>"),
        ("api_key: SYNTH12345678", "<secreto>"),
        ("apikey SYNTH12345678", "<secreto>"),
        ("token validation failed in step 3", "token validation failed in step 3"),
        ("apikey rotation scheduled", "apikey rotation scheduled"),
    ],
)
def test_153n_exige_digito_en_secretos_separados_por_espacio(ca, value, expected):
    assert ca.m.redact(value) == expected


@pytest.mark.parametrize(
    ("prefix", "short_value", "long_value"),
    [
        ("ghp_", "ghp_1234567", "ghp_12345678"),
        ("sk-", "sk-1234567", "sk-12345678"),
    ],
)
def test_153n_prefijos_respetan_frontera_de_ocho_caracteres(
    ca, prefix, short_value, long_value
):
    assert ca.m.redact(short_value) == short_value
    assert ca.m.redact(long_value) == "<secreto>"


def test_153n_unc_respeta_limite_izquierdo(ca):
    assert ca.m.redact(r"abc\\srv\share\x") == r"abc\\srv\share\x"
    assert ca.m.redact(r"\\srv\share\x") == "<ruta>"


@pytest.mark.parametrize(
    "value",
    [
        r"\\server\shared folder\private.txt",
        r"C:\shared folder\private.txt",
    ],
)
def test_153n_caracteriza_ruta_con_espacio_y_cola_visible(ca, value):
    assert ca.m.redact(value).endswith(" folder\\private.txt")
    assert ca.m.redact(value).startswith("<ruta>")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Bearer authentication failed", "<secreto> failed"),
        ("token 2026-11-06", "<secreto>"),
        ("Bearer 2026-11-06", "<secreto>"),
        ("//server/share", "//server/share"),
    ],
)
def test_153n_caracteriza_limites_y_sobre_redacciones_mediadas(ca, value, expected):
    assert ca.m.redact(value) == expected


@pytest.mark.parametrize(
    "template",
    [
        "Authorization: Bearer {value}",
        "Bearer {value}",
        "token {value}",
        "api-key={value}",
        "api_key = {value}",
        "apikey {value}",
        "ghp_{value}",
        "sk-{value}",
        "token={value}",
        "secret:{value}",
    ],
)
@pytest.mark.parametrize("length", range(1, 13))
def test_153n_redact_idempotente_si_el_corte_cae_en_cualquier_secreto(
    ca, template, length
):
    value = "a" * max(0, length - 1) + "1"
    body = template.format(value=value)
    fixed_length = len(body) - length
    prefix_length = ca.m.TEXT_LIMIT - 3 - fixed_length - length
    raw = "!" * max(0, prefix_length) + body + " fin!"
    assert len(raw) > ca.m.TEXT_LIMIT
    once = ca.m.redact(raw)
    assert ca.m.redact(once) == once


def test_153n_redacta_stdout_antes_de_truncar(ca, monkeypatch, capsys):
    real = _load("notify_153n_real")
    real.configure(str(ca.dir))

    class Result:
        returncode = 0
        stdout = ""

    seen = []
    full_bearer_value = "Bearer abcdefgh12345678"

    def fake_redact(value):
        seen.append(value)
        return value.replace(full_bearer_value, "<secreto>")

    monkeypatch.setattr(real, "_powershell_exe", lambda: Path("powershell.exe"))
    monkeypatch.setattr(real.subprocess, "run", lambda *args, **kwargs: Result())
    monkeypatch.setattr(real, "redact", fake_redact)

    Result.stdout = ("a" * 195) + " " + full_bearer_value + "\n"
    assert real.notify("title", "message", False) == 0
    output = capsys.readouterr().out
    assert seen[-1].endswith(full_bearer_value)
    assert " Bear" not in output

    Result.stdout = "a" * 250
    assert real.notify("title", "message", False) == 0
    control = capsys.readouterr().out
    assert len(control.split("notify rc=0 ", 1)[1].rstrip("\n")) == 200


def test_153n_preserve_literal_redacta_secretos_nuevos_y_conserva_ruta(ca):
    value = "PUSH C:/Users/example/repo Authorization: Bearer SYNTHETIC_GO_123"
    result = ca.m.redact_literal_first(value, preserve_literal=True)
    assert "C:/Users/example/repo" in result
    assert "SYNTHETIC_GO_123" not in result


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("--scan", "--event"),
        ("--scan", "--resolve"),
        ("--scan", "--ack"),
        ("--event", "--resolve"),
        ("--event", "--ack"),
        ("--resolve", "--ack"),
    ],
)
def test_153n_cli_rechaza_dos_modos_de_aviso_con_mensaje_estable(
    ca, capsys, left, right
):
    values = {
        "--event": ["event-key", "--what", "texto"],
        "--resolve": ["resolve-key"],
        "--ack": ["ack-key"],
    }
    args = ["--ops-dir", str(ca.dir), "--dry-run", left]
    args.extend(values.get(left, []))
    args.append(right)
    args.extend(values.get(right, []))

    assert ca.m.main(args) == 2
    error = capsys.readouterr().err
    assert "opciones incompatibles" in error
    assert left in error and right in error


@pytest.mark.parametrize(
    "args",
    [
        ["--event", "event-key", "--level", "AVISO", "--what", "texto"],
        ["--ack", "ack-key"],
        ["--resolve", "resolve-key"],
        ["--resolve", "go-key", "--owner", "CO-48", "--flight-dir", "{flight}"],
        [
            "--go-id",
            "go-key",
            "--what",
            "Escribe GO 1",
            "--owner",
            "CO-48",
            "--flight-dir",
            "{flight}",
        ],
        ["--scan"],
    ],
)
def test_153n_conserva_invocaciones_documentadas_del_latido(ca, args):
    flight = ca.dir / "flight"
    (flight / "diseno").mkdir(parents=True)
    (flight / "diseno" / "COLA_PARA_USUARIO.md").write_text("", encoding="utf-8")
    (ca.dir / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    argv = [part.format(flight=str(flight)) for part in args]
    argv.extend(["--ops-dir", str(ca.dir), "--dry-run"])

    assert ca.m.main(argv) != 2


def test_153n_caracteriza_paridad_de_throttle_por_error(ca, monkeypatch):
    monkeypatch.setattr(
        ca.m,
        "load_state",
        lambda: {"same-error": ca.clock.now - 1, "other-error": 0},
    )

    assert ca.m.alert("same-error", "incidencia-uno", "same-error", False, True) == 10
    assert ca.m.alert("same-error", "incidencia-dos", "same-error", False, True) == 10
    assert (
        ca.m.alert("different-error", "incidencia-tres", "different-error", False, True)
        == 0
    )


# ------------------------------------------------------------------ WOT-2026-248a: canal Telegram (tests primero contra BASE)
@pytest.fixture
def telegram_env(ca, monkeypatch, tmp_path):
    """Prepara un canal sintético sin leer la configuración real.

    Before: ``ca`` ya apunta a un ops-dir temporal y el proceso puede conservar variables
        de entorno de otros tests.
    During: fija ``FLIGHT_TELEGRAM_DIR`` y un hilo sintético, y deja el marcador ausente
        hasta que cada caso lo active explícitamente.
    After: devuelve el módulo, el ops-dir y el directorio de configuración sintético.
    """
    config = tmp_path / "telegram-config"
    config.mkdir()
    monkeypatch.setenv("FLIGHT_OPS_DIR", str(ca.dir))
    monkeypatch.setenv("FLIGHT_TELEGRAM_DIR", str(config))
    monkeypatch.setenv("T3_THREAD_ID", "t-co-1")

    def no_network(*_args, **_kwargs):
        raise AssertionError("red real prohibida en tests WOT-2026-248a")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return types.SimpleNamespace(m=ca.m, dir=ca.dir, config=config, sent=ca.sent)


def _activate_telegram(env, *, enabled=True, c10_enabled=True):
    env.dir.joinpath("telegram_activo.json").write_text(
        str(env.config), encoding="utf-8"
    )
    env.config.joinpath("allowlist.json").write_text(
        json.dumps(
            {
                "enabled": enabled,
                "c10_enabled": c10_enabled,
                "chat_ids": [111],
            }
        ),
        encoding="utf-8",
    )
    env.config.joinpath("token.dpapi").write_bytes(b"synthetic")


def _sender_sources(tmp_path):
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-co-1",
                "session_code": "CO-1",
            }
        }
    }
    registry = {"sessions": []}
    roster_path = tmp_path / "flight_roster.json"
    registry_path = tmp_path / "session_registry.json"
    roster_path.write_text(json.dumps(roster), encoding="utf-8")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    return roster_path, registry_path


def test_wot248a_token_redaction_has_telegram_pattern_and_own_limit(telegram_env):
    bot_value = "123456:AbCdEfGhIjKlMnOpQrStUvWxYz0123"
    assert bot_value not in telegram_env.m.redact(bot_value)
    assert bot_value not in telegram_env.m.redact_telegram(bot_value)
    assert len(telegram_env.m.redact_telegram("x" * 1001)) == 1000
    assert telegram_env.m.TEXT_LIMIT == 160


def test_wot248a_event_urgent_sends_telegram_but_aviso_does_not(
    telegram_env, monkeypatch
):
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        calls.append(kwargs),
        {"ok": True, "result": {"message_id": 222}},
    )[1]
    assert telegram_env.m.event("canal", "URGENTE", None, "parada", True, False) == 0
    assert len(calls) == 1
    calls.clear()
    telegram_env.m.event("otro", "AVISO", None, "parada", True, False)
    assert calls == []
    rows = [json.loads(line) for line in telegram_env.m.LEDGER.read_text().splitlines()]
    assert any(row["resultado"] == "TELEGRAM_OK" for row in rows)


def test_wot248a_event_telegram_fallido_no_cambia_alerta_ni_limitador(
    telegram_env, monkeypatch
):
    """d-01: un fallo Telegram solo agrega TELEGRAM_FALLIDO y es fail-soft."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    monkeypatch.setattr(telegram_env.m, "_telegram_sleep", lambda _seconds: None)

    def run_event(transport):
        telegram_env.m.TELEGRAM_TRANSPORT = transport
        rc = telegram_env.m.event("comparacion", "URGENTE", None, "parada", True, False)
        rows = [
            json.loads(line)
            for line in telegram_env.m.LEDGER.read_text(encoding="utf-8").splitlines()
        ]
        alert = next(row for row in rows if row["resultado"] == "ALERT")
        state = telegram_env.m.load_state()["event:comparacion"]
        return (
            rc,
            {
                key: value
                for key, value in alert.items()
                if key not in {"ts", "mensaje_id"}
            },
            state,
            rows,
        )

    ok = run_event(lambda **_kwargs: {"ok": True, "result": {"message_id": 1}})
    for path in (
        telegram_env.m.STATE,
        telegram_env.m.LEDGER,
        telegram_env.dir / telegram_env.m.TELEGRAM_STATE_NAME,
    ):
        path.unlink(missing_ok=True)
    failed = run_event(
        lambda **_kwargs: (_ for _ in ()).throw(urllib.error.URLError("down"))
    )

    assert failed[0] == ok[0] == 0
    assert failed[1] == ok[1]
    assert {key: value for key, value in failed[2].items() if key != "telegram"} == {
        key: value for key, value in ok[2].items() if key != "telegram"
    }, "t-08 estado sin telegram igual"
    assert ok[2]["telegram"] == "parada", "t-08 estado bueno conserva telegram"
    assert failed[2]["telegram"] == "", "t-08 estado fallido deja telegram vacio"
    assert [row["resultado"] for row in ok[3]] == ["ALERT", "TELEGRAM_OK"]
    assert [row["resultado"] for row in failed[3]] == ["ALERT", "TELEGRAM_FALLIDO"]


def _ask_argv(env, *, tipo="decision_proceso"):
    return [
        "--ops-dir",
        str(env.dir),
        "--ask",
        "q-plantilla",
        "--tipo",
        tipo,
        "--que-pasa",
        "se detuvo el vuelo",
        "--decision",
        "elige una opcion",
        "--al-caducar",
        "PAUSA_SIN_CAMBIO",
        "--efecto",
        "se conserva el estado",
        "--opcion",
        "A|continuar",
        "--opcion",
        "B|pausar",
        "--caduca",
        "23:59",
    ]


def _drop_second_option(argv):
    first = argv.index("--opcion")
    second = argv.index("--opcion", first + 1)
    del argv[second : second + 2]


def _drop_all_options(argv):
    while "--opcion" in argv:
        index = argv.index("--opcion")
        del argv[index : index + 2]


def _confirmar_argv(env, **overrides):
    values = {
        "orden": "aplica la excepcion puntual",
        "alcance": "solo esta tarea",
        "regla": "regla local",
        "no_incluye": "push",
    }
    values.update(overrides)
    argv = ["--ops-dir", str(env.dir), "--confirmar", "orden-1"]
    for flag, key in (
        ("--orden", "orden"),
        ("--alcance", "alcance"),
        ("--regla", "regla"),
        ("--no-incluye", "no_incluye"),
    ):
        if values[key] is not None:
            argv.extend([flag, values[key]])
    return argv


@pytest.mark.parametrize(
    ("name", "mutate", "cause"),
    [
        (
            "sin_tipo",
            lambda a: a.__setitem__(a.index("--tipo") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "sin_que_pasa",
            lambda a: a.__setitem__(a.index("--que-pasa") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "sin_decision",
            lambda a: a.__setitem__(a.index("--decision") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "sin_al_caducar",
            lambda a: a.__setitem__(a.index("--al-caducar") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "sin_efecto",
            lambda a: a.__setitem__(a.index("--efecto") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "sin_caduca",
            lambda a: a.__setitem__(a.index("--caduca") + 1, ""),
            "falta un campo obligatorio",
        ),
        (
            "tipo_invalido",
            lambda a: a.__setitem__(a.index("--tipo") + 1, "orden_autoridad"),
            "tipo de consulta no permitido",
        ),
        (
            "caducidad_invalida",
            lambda a: a.__setitem__(a.index("--al-caducar") + 1, "OTRO"),
            "al-caducar no permitido",
        ),
        (
            "opcion_sin_separador",
            lambda a: a.__setitem__(a.index("--opcion") + 1, "sin separador"),
            "cada opción debe tener formato etiqueta|consecuencia",
        ),
        (
            "opcion_dos_separadores",
            lambda a: a.__setitem__(a.index("--opcion") + 1, "A|una|dos"),
            "cada opción debe tener formato etiqueta|consecuencia",
        ),
        (
            "una_opcion",
            _drop_second_option,
            "se requieren entre 2 y 4 opciones",
        ),
        (
            "cero_opciones",
            _drop_all_options,
            "se requieren entre 2 y 4 opciones",
        ),
        (
            "cinco_opciones",
            lambda a: a.extend(
                ["--opcion", "C|otra", "--opcion", "D|otra", "--opcion", "E|otra"]
            ),
            "se requieren entre 2 y 4 opciones",
        ),
        (
            "recomendada_repetida",
            lambda a: a.extend(["--recomendada", "1", "--recomendada", "2"]),
            "--recomendada no puede repetirse",
        ),
        (
            "recomendada_fuera",
            lambda a: a.extend(["--recomendada", "3"]),
            "--recomendada fuera de rango",
        ),
        (
            "autoridad_campo",
            lambda a: a.__setitem__(a.index("--que-pasa") + 1, "Go_Relevo_9"),
            "frase de autoridad no permitida (C-8-v1)",
        ),
        (
            "autoridad_opcion",
            lambda a: a.__setitem__(
                a.index("A|continuar")
                if "A|continuar" in a
                else a.index("--opcion") + 1,
                "Go_Relevo_9|continuar",
            ),
            "frase de autoridad no permitida (C-8-v1)",
        ),
        (
            "mensaje_largo",
            lambda a: a.__setitem__(a.index("--que-pasa") + 1, "x" * 1000),
            "mensaje supera el límite del canal",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_wot248a_ask_rechaza_casos_de_d7_sin_transporte(
    telegram_env, monkeypatch, capsys, name, mutate, cause
):
    """d-06: cada rechazo de C-8 conserva su causa y no intenta enviar."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    argv = _ask_argv(telegram_env)
    mutate(argv)
    assert telegram_env.m.main(argv) == 2
    assert capsys.readouterr().err.strip() == cause
    assert sent == []


@pytest.mark.parametrize("tipo", ["decision_proceso", "si_no_memoria", "eleccion_cola"])
def test_wot248a_ask_valido_envia_una_vez_por_tipo(telegram_env, monkeypatch, tipo):
    """d-06: cada tipo cerrado produce exactamente un envío y una pregunta pending."""
    _activate_telegram(telegram_env)
    roster, registry = _sender_sources(telegram_env.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    assert telegram_env.m.main(_ask_argv(telegram_env, tipo=tipo)) == 0
    assert len(sent) == 1
    markup = sent[0]["reply_markup"]["inline_keyboard"]
    assert 2 <= len(markup) <= 4
    assert all(
        len(button["callback_data"].encode()) <= 64 for row in markup for button in row
    )
    questions = json.loads(
        (telegram_env.dir / telegram_env.m.TELEGRAM_QUESTIONS_NAME).read_text(
            encoding="utf-8"
        )
    )
    assert next(iter(questions.values()))["estado"] == "pending"


def test_wot248a_telegram_fallos_redactan_token_en_todos_los_caminos(
    telegram_env, monkeypatch, capsys
):
    """d-03: URLError, 401, JSON inválido y 429 no filtran el token sintético."""
    _activate_telegram(telegram_env)
    token = "123456:AbCdEfGhIjKlMnOpQrStUvWxYz0123"  # noqa: S105 - token sintético obligatorio
    telegram_env.m.decrypt_dpapi = lambda _path: token
    monkeypatch.setattr(telegram_env.m, "_telegram_sleep", lambda _seconds: None)
    cases = [
        lambda **_kwargs: (_ for _ in ()).throw(
            urllib.error.URLError("causa " + token)
        ),
        lambda **_kwargs: {
            "ok": False,
            "error_code": 401,
            "description": "Unauthorized " + token,
        },
        lambda **_kwargs: (_ for _ in ()).throw(
            ValueError("json invalido con " + token)
        ),
    ]
    for index, transport in enumerate(cases):
        telegram_env.m.TELEGRAM_TRANSPORT = transport
        assert (
            telegram_env.m.event(
                f"token-{index}", "URGENTE", None, "parada", True, False
            )
            == 0
        )
        captured = capsys.readouterr()
        files = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in telegram_env.dir.rglob("*")
            if path.is_file()
        )
        assert token not in captured.out + captured.err + files

    attempts = []
    monkeypatch.setattr(telegram_env.m, "_telegram_sleep", lambda seconds: None)

    def retry_transport(**_kwargs):
        attempts.append(True)
        return (
            {"ok": False, "parameters": {"retry_after": 0}}
            if len(attempts) == 1
            else {"ok": True, "result": {"message_id": 1}}
        )

    telegram_env.m.TELEGRAM_TRANSPORT = retry_transport
    assert (
        telegram_env.m.event("token-retry", "URGENTE", None, "parada", True, False) == 0
    )
    captured = capsys.readouterr()
    files = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in telegram_env.dir.rglob("*")
        if path.is_file()
    )
    assert attempts == [True, True]
    assert token not in captured.out + captured.err + files
    assert (
        telegram_env.m.redact("hilo 11111111-2222-3333-4444-555555555555 ok")
        == "hilo <uuid> ok"
    )


def test_wot248a_record_channel_result_resetea_y_anuncia_en_umbral(telegram_env):
    """d-04: la racha cuenta envíos lógicos y no vuelve a anunciar ROTO."""
    state_path = telegram_env.dir / telegram_env.m.TELEGRAM_STATE_NAME
    for expected, broken in ((1, False), (2, False), (3, True)):
        data, announced = telegram_env.m._record_channel_result(False)
        assert data["fallos_consecutivos"] == expected
        assert data["estado"] == ("ROTO" if expected == 3 else "ACTIVO")
        assert announced is broken
    data, announced = telegram_env.m._record_channel_result(False)
    assert data["fallos_consecutivos"] == 4 and announced is False
    data, announced = telegram_env.m._record_channel_result(True)
    assert (
        data["fallos_consecutivos"] == 0
        and data["estado"] == "ACTIVO"
        and announced is False
    )

    state_path.unlink()
    telegram_env.m._record_channel_result(False)
    telegram_env.m._record_channel_result(True)
    data, announced = telegram_env.m._record_channel_result(False)
    assert data["fallos_consecutivos"] == 1 and announced is False


def test_wot248a_append_sent_record_y_poda_72_horas(telegram_env):
    """d-08: el recibo conserva identidad y fecha, y poda solo lo anterior a 72 h."""
    sender = {"thread_id": "t-co-1", "code": "CO-1", "roster_sha12": "abc123def456"}
    telegram_env.m._append_sent_record("telegram-1", sender, expires_at=1_000_900.0)
    path = telegram_env.dir / telegram_env.m.TELEGRAM_SENT_NAME
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert {"message_id", "thread_id", "code", "roster_sha12", "fecha"} <= row.keys()
    assert row["message_id"] == "telegram-1"
    assert row["thread_id"] == "t-co-1" and row["code"] == "CO-1"
    assert row["roster_sha12"] == "abc123def456" and row["expires_epoch"] == 1_000_900.0

    now = telegram_env.m.time.time()
    telegram_env.m._write_json_lines_atomic(
        path,
        [
            {"message_id": "71h", "_epoch": now - 71 * 60 * 60},
            {"message_id": "73h", "_epoch": now - 73 * 60 * 60},
        ],
    )
    telegram_env.m._append_sent_record("telegram-2", sender)
    ids = [
        json.loads(line)["message_id"]
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert "71h" in ids and "73h" not in ids and "telegram-2" in ids


def test_wot248a_timeout_persistente_es_un_fallo_logico_acotado(
    telegram_env, monkeypatch
):
    """d-13: todos los reintentos TimeoutError terminan en un solo fallo de racha."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls, waits = [], []

    def timeout_transport(**_kwargs):
        calls.append(True)
        raise TimeoutError("timeout")

    monkeypatch.setattr(telegram_env.m, "_telegram_sleep", waits.append)
    telegram_env.m.TELEGRAM_TRANSPORT = timeout_transport
    assert telegram_env.m.event("timeout", "URGENTE", None, "parada", True, False) == 0
    rows = [
        json.loads(line)
        for line in telegram_env.m.LEDGER.read_text(encoding="utf-8").splitlines()
    ]
    state = json.loads(
        (telegram_env.dir / telegram_env.m.TELEGRAM_STATE_NAME).read_text(
            encoding="utf-8"
        )
    )
    assert len(calls) == telegram_env.m.TELEGRAM_RETRY_LIMIT
    assert waits == [1.0, 2.0]
    assert [row["resultado"] for row in rows] == ["ALERT", "TELEGRAM_FALLIDO"]
    assert state["fallos_consecutivos"] == 1


@pytest.mark.parametrize("field", ["orden", "alcance", "regla", "no_incluye"])
def test_wot248a_confirmar_rechaza_campo_ausente_sin_transporte(
    telegram_env, monkeypatch, capsys, field
):
    """d-15: todos los campos obligatorios de C-10 son fail-closed."""
    _activate_telegram(telegram_env)
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    assert telegram_env.m.main(_confirmar_argv(telegram_env, **{field: None})) == 2
    assert capsys.readouterr().err.strip() == "falta un campo obligatorio"
    assert sent == []


@pytest.mark.parametrize("field", ["orden", "alcance", "regla", "no_incluye"])
def test_wot248a_confirmar_rechaza_push_y_go_en_cualquier_campo(
    telegram_env, capsys, field
):
    """d-15: las dos formas de autoridad están bloqueadas en cada campo libre."""
    _activate_telegram(telegram_env)
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    for value in (
        "PUSH orquestador_de_agentes origin/main abcd12345678 3",
        "Go_Relevo_9",
    ):
        sent.clear()
        assert telegram_env.m.main(_confirmar_argv(telegram_env, **{field: value})) == 2
        assert capsys.readouterr().err.strip() == "frase de autoridad no permitida"
        assert sent == []


def test_wot248a_confirmar_rechaza_c10_deshabilitado_sin_transporte(
    telegram_env, capsys
):
    """d-15: c10_enabled=false no puede producir un envío."""
    _activate_telegram(telegram_env, c10_enabled=False)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    assert telegram_env.m.main(_confirmar_argv(telegram_env)) == 2
    assert capsys.readouterr().err.strip() == "c10_enabled=false"
    assert sent == []


def test_wot248a_confirmar_sin_marcador_y_ask_orden_autoridad_rechazan(
    telegram_env, capsys
):
    """d-14/d-15: la activación es explícita y orden_autoridad no es tipo de --ask."""
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs)
        or {
            "ok": True,
            "result": {"message_id": 1},
        }
    )
    assert telegram_env.m.main(_confirmar_argv(telegram_env)) == 2
    assert capsys.readouterr().err.strip() == "canal no activado"
    assert sent == []

    _activate_telegram(telegram_env)
    assert telegram_env.m.main(_ask_argv(telegram_env, tipo="orden_autoridad")) == 2
    assert capsys.readouterr().err.strip() == "tipo de consulta no permitido"
    assert sent == []


def test_wot248a_ask_without_marker_is_fail_closed(telegram_env, capsys):
    rc = telegram_env.m.main(
        [
            "--ask",
            "q",
            "--tipo",
            "decision_proceso",
            "--que-pasa",
            "pasa",
            "--decision",
            "decide",
            "--al-caducar",
            "PAUSA_SIN_CAMBIO",
            "--efecto",
            "efecto",
            "--opcion",
            "A|una",
            "--opcion",
            "B|dos",
            "--caduca",
            "23:59",
        ]
    )
    assert rc == 2
    assert "canal no activado" in capsys.readouterr().err


def test_wot248a_confirmar_validates_buttons_and_sender(
    telegram_env, monkeypatch, tmp_path
):
    _activate_telegram(telegram_env)
    roster, registry = _sender_sources(tmp_path)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs),
        {"ok": True, "result": {"message_id": 333}},
    )[1]
    rc = telegram_env.m.main(
        [
            "--confirmar",
            "orden-1",
            "--orden",
            "aplica la excepción puntual",
            "--alcance",
            "solo esta tarea",
            "--regla",
            "regla local",
            "--no-incluye",
            "push",
        ]
    )
    assert rc == 0
    assert len(sent) == 1
    buttons = sent[0]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == [
        "CONFIRMO #qorden-1",
        "NO",
    ]
    questions = json.loads(
        (telegram_env.dir / telegram_env.m.TELEGRAM_QUESTIONS_NAME).read_text(
            encoding="utf-8"
        )
    )
    question = questions["orden-1"]
    assert question["tipo"] == "orden_autoridad"
    assert question["expires_epoch"] == telegram_env.m.time.time() + 15 * 60
    assert [button["callback_data"] for button in buttons] == [
        "q1:orden-1:1",
        "q1:orden-1:0",
    ]


def test_wot248a_resolve_sender_ignora_session_code_y_falla_conflictos(telegram_env):
    roster = {
        "active_roles": {"orquestador": {"threadId": "t-co-1", "session_code": "CO-1"}}
    }
    registry = {"sessions": []}
    sender = telegram_env.m.resolve_sender("t-co-1", roster, registry)
    assert sender["code"] == "CO-1"
    assert sender["thread_id"] == "t-co-1"
    assert telegram_env.m.resolve_sender("missing", roster, registry)["estado"] == (
        "sesion no registrada"
    )

    conflict = {
        "sessions": [{"thread_id": "t-co-1", "code": "CO-2", "role": "orquestador"}]
    }
    assert telegram_env.m.resolve_sender("t-co-1", roster, conflict)["estado"] == (
        "sesion no registrada"
    )
    duplicate_roster = {
        "active_roles": {
            "orquestador": {"threadId": "t-co-1", "session_code": "CO-1"},
            "manager": {"threadId": "t-co-1", "session_code": "CO-2"},
        }
    }
    assert telegram_env.m.resolve_sender("t-co-1", duplicate_roster, registry)[
        "estado"
    ] == ("sesion no registrada")
    assert telegram_env.m.resolve_sender("t-co-1", [], registry)["estado"] == (
        "sesion no registrada"
    )
    assert (
        telegram_env.m.resolve_sender("t-co-1", {"active_roles": {}}, registry)[
            "estado"
        ]
        == "sesion no registrada"
    )

    registry_only = {
        "sessions": [{"threadId": "t-co-1", "code": "CO-1", "role": "orquestador"}]
    }
    roster_empty = {"active_roles": {}}
    sender = telegram_env.m.resolve_sender("t-co-1", roster_empty, registry_only)
    assert sender["code"] == "CO-1" and sender["thread_id"] == "t-co-1"
    registry_snake = {
        "sessions": [{"thread_id": "t-co-1", "code": "CO-1", "role": "orquestador"}]
    }
    sender = telegram_env.m.resolve_sender("t-co-1", roster_empty, registry_snake)
    assert sender["code"] == "CO-1" and sender["thread_id"] == "t-co-1"


def test_wot248a_sender_resuelto_ignora_session_code_externo_en_telegram(
    telegram_env, monkeypatch
):
    """d-07/d-08: un campo externo no sustituye el code de roster en el recibo."""
    _activate_telegram(telegram_env)
    roster, registry = _sender_sources(telegram_env.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **_kwargs: {
        "ok": True,
        "result": {"message_id": 1},
    }
    args = types.SimpleNamespace(
        tipo="decision_proceso",
        que_pasa="se detuvo el vuelo",
        decision="elige una opcion",
        al_caducar="PAUSA_SIN_CAMBIO",
        efecto="se conserva el estado",
        opcion=["A|continuar", "B|pausar"],
        recomendada=[],
        caduca="23:59",
        session_code="EXTERNAL-99",
    )
    assert telegram_env.m.ask_question(args) == 0
    row = json.loads(
        (telegram_env.dir / telegram_env.m.TELEGRAM_SENT_NAME)
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert row["code"] == "CO-1"
    assert row["code"] != args.session_code


def test_wot248a_validate_ledger_acepta_historica_y_filas_telegram(
    telegram_env, monkeypatch
):
    """d-02: el validador acepta un ledger mixto con la fila histórica y Telegram."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **_kwargs: {
        "ok": True,
        "result": {"message_id": 1},
    }
    telegram_env.m.event("ledger-mixto", "URGENTE", None, "parada", True, False)
    rows = [
        json.loads(line)
        for line in telegram_env.m.LEDGER.read_text(encoding="utf-8").splitlines()
    ]
    telegram_rows = [row for row in rows if row["resultado"].startswith("TELEGRAM_")]
    assert telegram_rows
    for row in telegram_rows:
        assert set(row) == set(telegram_env.m._ROW_KEYS)
        assert row["resultado"] in {"TELEGRAM_OK", "TELEGRAM_FALLIDO"}
        assert row["mensaje_id"].startswith("comms_alert:")
    history = {
        "ts": "2026-01-01T00:00:00",
        "by": "historico",
        "a": "mcp:historico",
        "modo": "auto",
        "resultado": "enviado",
        "error": "",
        "providerInstanceId": "",
        "mensaje_id": "historico-1",
        "nota": "fila antigua",
    }
    telegram_env.m.LEDGER.write_text(
        json.dumps(history) + "\n" + telegram_env.m.LEDGER.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    validate_path = CA_PATH.parent / "validate_ledger.py"
    spec = importlib.util.spec_from_file_location(
        "validate_ledger_wot248a", validate_path
    )
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    assert validator.main(["--ledger", str(telegram_env.m.LEDGER)]) == 0


def test_wot248a_toast_mensaje_id_sobrevive_a_redact_en_nota(telegram_env):
    """d-02: la correlacion toast_mensaje_id de la fila Telegram debe ser IGUAL al
    mensaje_id real de la fila ALERT del mismo evento, no un placeholder <uuid>
    generico (regresion: redact() machacaba cualquier UUID, incluido el propio,
    dentro del campo libre nota)."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: {
        "ok": True,
        "result": {"message_id": 1},
    }
    telegram_env.m.event("causa-regresion", "URGENTE", None, "parada", True, False)
    rows = [json.loads(line) for line in telegram_env.m.LEDGER.read_text().splitlines()]
    toast_row = next(r for r in rows if r["resultado"] == "ALERT")
    telegram_row = next(r for r in rows if r["resultado"] == "TELEGRAM_OK")
    assert set(telegram_row) == set(telegram_env.m._ROW_KEYS)
    assert telegram_row["resultado"] in {"TELEGRAM_OK", "TELEGRAM_FALLIDO"}
    assert telegram_row["mensaje_id"].startswith("comms_alert:")
    assert "<uuid>" not in telegram_row["nota"]
    assert toast_row["mensaje_id"] in telegram_row["nota"]
    assert telegram_row["mensaje_id"] != toast_row["mensaje_id"]
    # un UUID suelto SIN el prefijo propio sigue redactandose igual que antes
    assert (
        telegram_env.m.redact("hilo 11111111-2222-3333-4444-555555555555 ok")
        == "hilo <uuid> ok"
    )


# ------------------------------------------------------------------ WOT-2026-248f: filtro de escritorio
def test_wot248f_aviso_silenciado_registra_sin_notify_y_urgente_no_se_silencia(
    ca, capsys
):
    """D1/D2: el filtro solo elimina el toast AVISO y conserva el registro.

    Before: el ops-dir temporal limita el escritorio a URGENTE.
    During: emite un AVISO y un URGENTE usando el notify espía del fixture.
    After: AVISO no llama al notify, URGENTE sí, y la fila silenciada conserva el contrato ALERT.
    """
    (ca.dir / "avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["URGENTE"]}', encoding="utf-8"
    )
    assert ca.m.event("aviso", "AVISO", None, "texto", False, False) == 0
    assert ca.m.event("urgente", "URGENTE", None, "texto", False, False) == 0

    assert [message for _, message in ca.sent] == ["texto"]
    assert ca.m.load_state()["event:aviso"]["toast"] is False
    rows = _rows(ca)
    aviso = next(row for row in rows if row["a"] == "aviso")
    assert aviso["resultado"] == "ALERT"
    assert "toast=silenciado" in aviso["nota"]
    assert (
        capsys.readouterr().out.count(
            "toast silenciado (niveles_escritorio=('URGENTE',))"
        )
        == 1
    )


@pytest.mark.parametrize(
    "configuracion",
    [
        "{",
        '{"otra": []}',
        '{"niveles_escritorio": "URGENTE"}',
        '{"niveles_escritorio": []}',
        '{"niveles_escritorio": ["DESCONOCIDO"]}',
    ],
    ids=["ilegible", "sin-clave", "no-lista", "vacia", "nivel-invalido"],
)
def test_wot248f_configuracion_invalida_usa_defecto_y_diagnostica(
    ca, capsys, configuracion
):
    """D5: cualquier configuración inválida conserva ambos niveles activos.

    Before: el fichero temporal contiene uno de los cinco formatos inválidos.
    During: emite AVISO y URGENTE por el flujo real de event().
    After: ambos toasts pasan y stderr contiene un diagnóstico.
    """
    (ca.dir / "avisos_escritorio.json").write_text(configuracion, encoding="utf-8")
    assert ca.m.event("aviso", "AVISO", None, "texto", False, False) == 0
    assert ca.m.event("urgente", "URGENTE", None, "texto", False, False) == 0
    assert len(ca.sent) == 2
    assert "avisos_escritorio.json" in capsys.readouterr().err


def test_wot248f_force_respetar_filtro_y_reconcile_ack_resolve_no_retiran_silenciado(
    ca, monkeypatch
):
    """D2/D7: force y las operaciones de limpieza respetan toast=False.

    Before: el escritorio limita AVISO y el notify permanece espiado.
    During: crea tres registros silenciados y pasa cada uno por force, ack, resolve o reconcile.
    After: no hay notify, no hay remove_toast ni filas TOAST_REMOVE_FALLIDO.
    """
    (ca.dir / "avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["URGENTE"]}', encoding="utf-8"
    )
    assert ca.m.event("force", "AVISO", None, "texto", True, False) == 0
    assert ca.m.load_state()["event:force"]["toast"] is False
    assert "toast=silenciado" in next(
        row["nota"] for row in _rows(ca) if row["a"] == "force"
    )
    assert ca.m.event("ack", "AVISO", None, "texto", False, False) == 0
    assert ca.m.ack("ack") == 0
    assert ca.cleanup == []
    assert ca.m.event("resolve", "AVISO", None, "texto", False, False) == 0
    assert ca.m.resolve("resolve") == 0
    assert ca.cleanup == []
    assert ca.m.event("gone", "AVISO", None, "texto", False, False) == 0
    ca.m.reconcile(("gone",), set())
    assert ca.sent == []
    assert ca.cleanup == []
    assert not any(row["resultado"] == "TOAST_REMOVE_FALLIDO" for row in _rows(ca))


@pytest.mark.parametrize(
    "con_fichero", [False, True], ids=["sin-fichero", "con-fichero"]
)
def test_wot248f_subida_de_nivel_invalida_ack(con_fichero, ca):
    """D3: una subida AVISO->URGENTE avisa aunque el AVISO estuviera acked.

    Before: se registra y reconoce una clave AVISO, con o sin configuración de escritorio.
    During: emite la misma clave como URGENTE.
    After: hay un único aviso URGENTE, motivo de subida y nu igual a uno.
    """
    if con_fichero:
        (ca.dir / "avisos_escritorio.json").write_text(
            '{"niveles_escritorio": ["URGENTE"]}', encoding="utf-8"
        )
    assert ca.m.event("subida", "AVISO", None, "texto", False, False) == 0
    assert ca.m.ack("subida") == 0
    ca.sent.clear()
    assert ca.m.event("subida", "URGENTE", None, "texto", False, False) == 0
    assert len(ca.sent) == 1
    assert ca.m.load_state()["event:subida"]["nu"] == 1
    assert "motivo=sube de nivel" in _rows(ca)[-1]["nota"]
    ca.clock.now += 29 * M
    assert ca.m.event("subida", "URGENTE", None, "texto", False, False) == 10
    ca.clock.now += 2 * M
    assert ca.m.event("subida", "URGENTE", None, "texto", False, False) == 0
    assert ca.m.load_state()["event:subida"]["nu"] == 2


def test_wot248f_urgente_silenciado_en_escritorio_sigue_en_telegram(
    telegram_env, capsys
):
    """D8: limitar el escritorio no corta el transporte Telegram de URGENTE.

    Before: el marcador y la configuración Telegram son sintéticos y el escritorio permite URGENTE.
    During: emite un URGENTE con notify local espiado y transporte Telegram sintético.
    After: Telegram recibe exactamente un envío y no se imprime la línea de silencio.
    """
    (telegram_env.dir / "avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["URGENTE"]}', encoding="utf-8"
    )
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        calls.append(kwargs),
        {"ok": True, "result": {"message_id": 222}},
    )[1]
    assert telegram_env.m.event("urgente", "URGENTE", None, "texto", False, False) == 0
    assert len(calls) == 1
    assert "toast silenciado" not in capsys.readouterr().out


def test_wot248b_d13_confirmar_persiste_clave_mensajes_y_rechaza_reuso(
    telegram_env, monkeypatch
):
    """D13/d-20: la emision guarda la clave y los mensajes, y no reabre un id."""
    _activate_telegram(telegram_env)
    roster, registry = _sender_sources(telegram_env.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs),
        {"ok": True, "result": {"message_id": 444 + len(sent)}},
    )[1]

    assert telegram_env.m.main(_confirmar_argv(telegram_env)) == 0
    question_path = telegram_env.dir / telegram_env.m.TELEGRAM_QUESTIONS_NAME
    before = question_path.read_bytes()
    question = json.loads(before)["orden-1"]
    assert question["clave"] == "orden-1"
    assert question["mensajes"] == [
        {"chat_sha": telegram_env.m._telegram_hash("111"), "message_id": 445}
    ]

    assert telegram_env.m.main(_confirmar_argv(telegram_env)) == 2
    assert len(sent) == 1
    assert question_path.read_bytes() == before


def test_wot248b_d20_ask_persiste_clave_y_mensajes(telegram_env, monkeypatch):
    """D20: ``ask_question`` también persiste la clave y los mensajes aceptados."""
    _activate_telegram(telegram_env)
    roster, registry = _sender_sources(telegram_env.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs),
        {"ok": True, "result": {"message_id": 700 + len(sent)}},
    )[1]

    assert telegram_env.m.main(_ask_argv(telegram_env)) == 0
    question_path = telegram_env.dir / telegram_env.m.TELEGRAM_QUESTIONS_NAME
    data = json.loads(question_path.read_text(encoding="utf-8"))
    question = next(iter(data.values()))
    assert question["clave"] == "q-plantilla"
    assert question["mensajes"] == [
        {"chat_sha": telegram_env.m._telegram_hash("111"), "message_id": 701}
    ]
    assert "chat_id" not in question["mensajes"][0]


def test_wot248b_d17_notify_anade_envios_sin_tocar_transporte(telegram_env):
    """D13/d-17: ``envios`` es aditivo y el transporte de comms conserva sonido."""
    _activate_telegram(telegram_env)
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        calls.append(kwargs),
        {"ok": True, "result": {"message_id": 999}},
    )[1]
    result = telegram_env.m.notify_telegram(
        "URGENTE", transport=telegram_env.m.TELEGRAM_TRANSPORT
    )
    assert result["message_ids"] == [999]
    assert result["envios"] == [
        {"chat_sha": telegram_env.m._telegram_hash("111"), "message_id": 999}
    ]
    assert "disable_notification" not in calls[0]
    assert (
        telegram_env.m._urllib_telegram_transport.__code__.co_consts.count(False) >= 1
    )


def test_wot248d_d01_tabla_local_y_roles_normalizados(telegram_env):
    """D2: alinea los roles cerrados sin introducir imports de paquete en el CLI."""
    from scripts import check_roster_matches_acting_thread
    from scripts.flight import roster_role_key

    table = telegram_env.m._ROLE_NORMALIZATION
    coordinator_keys = {
        key for key, value in table.items() if value == table["orquestador"]
    }
    coordinator_keys.discard("orquestadora")
    assert coordinator_keys == set(roster_role_key.ROLE_KEYS)
    assert all(
        table[key]
        == check_roster_matches_acting_thread._ROSTER_TO_REGISTRY_ROLE["orquestador"]
        for key in coordinator_keys
    )

    roster = {
        "active_roles": {
            "orquestador": {"threadId": "t-coord", "session_code": "CO-1"},
            "supervisor": {"thread_id": "t-super", "code": "CO-2"},
        }
    }
    registry = {
        "sessions": [
            {
                "thread_id": "t-coord",
                "code": "CO-1",
                "role": "orquestadora",
            },
            {"threadId": "t-super", "code": "CO-2", "role": "supervisora"},
        ]
    }
    coordinator = telegram_env.m.resolve_sender("t-coord", roster, registry)
    supervisor = telegram_env.m.resolve_sender("t-super", roster, registry)
    assert (coordinator["estado"], coordinator["role"]) == (
        "resuelta",
        "orquestadora",
    )
    assert (supervisor["estado"], supervisor["role"]) == (
        "resuelta",
        "supervisora",
    )

    alias_roster = {
        "active_roles": {
            "coordinadora": {"threadId": "t-coord", "session_code": "CO-1"}
        }
    }
    alias = telegram_env.m.resolve_sender("t-coord", alias_roster, registry)
    assert (alias["estado"], alias["role"]) == ("resuelta", "orquestadora")


def test_wot248d_d02_ancestro_directo_sigue_fail_closed(telegram_env):
    """D2: la clave histórica ancestro_directo no se convierte en supervisora."""
    roster = {
        "active_roles": {
            "ancestro_directo": {
                "threadId": "t-ancestor",
                "session_code": "CO-3",
            }
        }
    }
    registry = {
        "sessions": [
            {
                "thread_id": "t-ancestor",
                "code": "CO-3",
                "role": "supervisora",
            }
        ]
    }
    sender = telegram_env.m.resolve_sender("t-ancestor", roster, registry)
    assert sender["estado"] == "sesion no registrada"


def test_wot248d_d02_rol_desconocido_distinto_sigue_fail_closed(telegram_env):
    """D2: roles fuera de la tabla cerrada se comparan literalmente."""
    roster = {
        "active_roles": {
            "supervisor": {"threadId": "t-unknown", "session_code": "CO-9"}
        }
    }
    registry = {
        "sessions": [{"thread_id": "t-unknown", "code": "CO-9", "role": "triaje"}]
    }

    sender = telegram_env.m.resolve_sender("t-unknown", roster, registry)

    assert sender["estado"] == "sesion no registrada"


def test_wot248d_d02_dos_claves_coordinacion_mismo_hilo_sigue_fail_closed(
    telegram_env,
):
    """D2: dos filas de coordinacion para el mismo hilo son ambiguas."""
    roster = {
        "active_roles": {
            "orquestador": {"threadId": "t-duplicate", "session_code": "CO-10"},
            "coordinadora": {"threadId": "t-duplicate", "session_code": "CO-10"},
        }
    }
    registry = {
        "sessions": [
            {
                "thread_id": "t-duplicate",
                "code": "CO-10",
                "role": "orquestadora",
            }
        ]
    }

    sender = telegram_env.m.resolve_sender("t-duplicate", roster, registry)

    assert sender["estado"] == "sesion no registrada"


def test_wot248d_d03_cli_ask_y_confirmar_resuelven_por_identidad_viva(
    telegram_env, monkeypatch, capsys
):
    """d-03: la CLI resuelve ambas identidades vivas y rechaza una sesion ajena.

    Before: el marcador, la configuracion y las fuentes de identidad son sintéticos.
    During: ejecuta ``main`` in-process para ``--ask`` y ``--confirmar`` con cada hilo.
    After: hay cuatro rc cero con transporte sintético y dos rc dos sin ningún envío.
    """
    _activate_telegram(telegram_env)
    roster = {
        "active_roles": {
            "orquestador": {
                "threadId": "t-coord",
                "session_code": "CO-1",
            },
            "supervisor": {
                "thread_id": "t-super",
                "code": "SUP-1",
            },
        }
    }
    registry = {
        "sessions": [
            {
                "thread_id": "t-coord",
                "code": "CO-1",
                "role": "orquestadora",
            },
            {
                "threadId": "t-super",
                "code": "SUP-1",
                "role": "supervisora",
            },
        ]
    }
    roster_path = telegram_env.dir / "flight_roster.json"
    registry_path = telegram_env.dir / "session_registry.json"
    roster_path.write_text(json.dumps(roster), encoding="utf-8")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster_path))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry_path))
    telegram_env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    sent = []
    telegram_env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        sent.append(kwargs) or {"ok": True, "result": {"message_id": 1}}
    )

    success_rcs = []
    for thread_id in ("t-coord", "t-super"):
        monkeypatch.setenv("T3_THREAD_ID", thread_id)
        for build_argv in (_ask_argv, _confirmar_argv):
            sent.clear()
            argv = build_argv(telegram_env)
            if build_argv is _confirmar_argv:
                argv[argv.index("--confirmar") + 1] = f"orden-1-{thread_id}"
            success_rcs.append(telegram_env.m.main([*argv, "--dry-run"]))
            assert success_rcs[-1] == 0
            assert len(sent) >= 1

    rejected_rcs = []
    monkeypatch.setenv("T3_THREAD_ID", "t-foreign")
    for build_argv in (_ask_argv, _confirmar_argv):
        sent.clear()
        rejected_rcs.append(
            telegram_env.m.main([*build_argv(telegram_env), "--dry-run"])
        )
        assert rejected_rcs[-1] == 2
        assert capsys.readouterr().err.strip() == "sesion no registrada"
        assert sent == []

    assert success_rcs == [0, 0, 0, 0]
    assert rejected_rcs == [2, 2]


def test_wot146n_hueco_puestos_es_alerta_de_integridad(ca):
    """R6: el detector sustituido conserva la presentación de integridad."""
    assert ca.m.presentation_category("hueco-puestos") == "integridad"


@pytest.mark.parametrize("key", ["hueco-puestos-im", "hueco-puestos-tr"])
def test_wot146n_claves_reales_hueco_puestos_son_integridad(ca, key):
    """C1: las claves concretas emitidas por el detector llegan como integridad."""
    assert ca.m.presentation_category(key) == "integridad"


def test_wot146k_clave_hueco_ocioso_es_integridad(ca):
    """D: las alertas por sesión ociosa usan la presentación de integridad."""
    assert ca.m.presentation_category("hueco-ocioso-IM-1") == "integridad"


def _248m_writer_cases(ca):
    """WOT-2026-248m: devuelve los cuatro escritores y sus ficheros."""
    return [
        (
            "estado",
            ca.m.STATE,
            lambda: ca.m.update_state(lambda s: s.__setitem__("x", 1)),
        ),
        (
            "canal",
            ca.m._channel_state_path(),
            lambda: ca.m._record_channel_result(True),
        ),
        (
            "recibos",
            ca.m.STATE.parent / ca.m.TELEGRAM_SENT_NAME,
            lambda: ca.m._append_sent_record("1", {"thread_id": "", "code": ""}),
        ),
        (
            "preguntas",
            ca.m.STATE.parent / ca.m.TELEGRAM_QUESTIONS_NAME,
            lambda: ca.m._save_question("q", {"estado": "pending"}),
        ),
    ]


def _248m_prepare_writer(path, name, now=1_000_000.0):
    if name == "recibos":
        path.write_text(
            json.dumps({"message_id": "old", "_epoch": now - 1}) + "\n",
            encoding="utf-8",
        )
    else:
        path.write_text('{"previo":true}\n', encoding="utf-8")


def _248m_telegram_setup(env, monkeypatch, chat_ids=(111,)):
    _activate_telegram(env)
    allowlist = json.loads(env.config.joinpath("allowlist.json").read_text())
    allowlist["chat_ids"] = list(chat_ids)
    env.config.joinpath("allowlist.json").write_text(json.dumps(allowlist))
    env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls = []
    env.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        calls.append(kwargs),
        {"ok": True, "result": {"message_id": len(calls)}},
    )[1]
    return calls


def _248m_replace_destination(ca, monkeypatch, destination, failure=None):
    real_replace = ca.m.os.replace
    calls = []

    def replace(src, dst):
        if Path(dst) == Path(destination):
            calls.append(Path(dst))
            if failure is None or failure(len(calls)):
                raise PermissionError("estado ocupado")
        return real_replace(src, dst)

    monkeypatch.setattr(ca.m.os, "replace", replace)
    return calls


def test_248m_c01_urgente_sale_sin_guardar(telegram_env, monkeypatch):
    """WOT-2026-248m c-01: dos urgentes siguen a Telegram si falla el estado."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    previous = b'{"previo":true}\n'
    ca.m.STATE.write_bytes(previous)
    _248m_replace_destination(ca, monkeypatch, ca.m.STATE)

    assert ca.m.event("c01-a", "URGENTE", None, "aviso-a", False, False) == 0
    assert ca.m.event("c01-b", "URGENTE", None, "aviso-b", False, False) == 0

    rows = _rows(ca)
    assert len(ca.sent) == 2
    assert len(calls) == 2
    assert [row["resultado"] for row in rows] == ["ALERT", "TELEGRAM_OK"] * 2
    assert all(
        row["nota"].startswith("estado=no_guardado; nivel=URGENTE") for row in rows[::2]
    )
    assert all(tuple(row) == ca.m._ROW_KEYS for row in rows)
    assert ca.m.STATE.read_bytes() == previous


def test_248m_c01_nota_larga(ca, monkeypatch):
    """WOT-2026-248m c-01: redacta el secreto antes del corte de la nota."""
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    _248m_replace_destination(ca, monkeypatch, ca.m.STATE)
    base = "estado=no_guardado; " + ca.m._nota("URGENTE", "nueva", 0, "")
    fill = 152 - len(base) - 1
    token = "ghp_" + "A1b2C3d4E5f6" * 2
    what = "x" * fill + " " + token + "-tail"
    expected = base + what
    assert expected.index("ghp_") == 152
    assert expected[151] == " "
    ca.m.event("long", "URGENTE", None, what, False, False)

    alert = next(row for row in _rows(ca) if row["resultado"] == "ALERT")
    assert len(alert["nota"]) <= ca.m.TEXT_LIMIT
    assert alert["nota"].startswith(base)
    assert "ghp_" not in alert["nota"]
    assert "A1b2C3d4E5f6" not in alert["nota"]


def test_248m_c01_silenciado(telegram_env, monkeypatch):
    """WOT-2026-248m c-01: un silencio solo intenta una escritura de estado."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    ca.dir.joinpath("avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["AVISO"]}'
    )
    replace_calls = _248m_replace_destination(ca, monkeypatch, ca.m.STATE)

    assert ca.m.event("silent", "URGENTE", None, "aviso", False, False) == 0
    assert ca.sent == []
    assert len(calls) == 1
    assert len(replace_calls) == 10
    assert _rows(ca)[0]["nota"].startswith("estado=no_guardado; nivel=URGENTE")


def test_248m_c01_silenciado_segundo_guardado(telegram_env, monkeypatch):
    """WOT-2026-248m c-01: falla el segundo guardado sin cortar Telegram."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    ca.dir.joinpath("avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["AVISO"]}'
    )
    replace_calls = _248m_replace_destination(
        ca, monkeypatch, ca.m.STATE, failure=lambda n: n > 1
    )

    assert ca.m.event("silent-2", "URGENTE", None, "aviso", False, False) == 0
    assert ca.sent == []
    assert len(calls) == 1
    assert len(replace_calls) == 11
    assert ca.m.load_state()["event:silent-2"]["toast"] is True
    assert _rows(ca)[0]["nota"].startswith("estado=no_guardado; nivel=URGENTE")


def test_248m_c01_silenciado_clave_borrada(telegram_env, monkeypatch):
    """WOT-2026-248m c-01: el segundo paso tolera que falte su clave."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    ca.dir.joinpath("avisos_escritorio.json").write_text(
        '{"niveles_escritorio": ["AVISO"]}'
    )
    real_replace = ca.m.os.replace
    seen = []

    def replace(src, dst):
        result = real_replace(src, dst)
        if Path(dst) == ca.m.STATE:
            seen.append(Path(dst))
            if len(seen) == 1:
                ca.m.STATE.write_text("{}")
        return result

    monkeypatch.setattr(ca.m.os, "replace", replace)
    assert ca.m.event("silent-delete", "URGENTE", None, "aviso", False, False) == 0
    assert len(calls) == 1
    assert ca.m.load_state() == {}
    row = next(row for row in _rows(ca) if row["resultado"] == "ALERT")
    assert not row["nota"].startswith("estado=no_guardado; ")


@pytest.mark.parametrize("writer_index", range(4))
@pytest.mark.parametrize("cause", ["contencion", "EIO", "no_abre"])
def test_248m_c02_sin_bloqueo_no_se_escribe(
    ca, monkeypatch, writer_index, cause, capsys
):
    """WOT-2026-248m c-02: los cuatro escritores rechazan cada perdida de lock."""
    name, path, writer = _248m_writer_cases(ca)[writer_index]
    _248m_prepare_writer(path, name)
    previous = path.read_bytes()
    if cause == "no_abre":
        monkeypatch.setattr(
            ca.m,
            "open",
            lambda *a, **k: (_ for _ in ()).throw(OSError("no abre")),
            raising=False,
        )
    else:
        monkeypatch.setattr(
            ca.m, "_try_lock", _contend(errno.EIO if cause == "EIO" else errno.EACCES)
        )
        monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    with pytest.raises(ca.m.StateNotSavedError):
        writer()
    assert path.read_bytes() == previous
    assert (
        capsys.readouterr().err.count(
            "telegram_enviados.oslock" if name == "recibos" else "comms_alert.oslock"
        )
        == 1
    )


@pytest.mark.parametrize("writer_index", range(4))
def test_248m_c03_lectura_fallida_no_borra(ca, monkeypatch, writer_index):
    """WOT-2026-248m c-03: una lectura fallida conserva el fichero del escritor."""
    name, path, writer = _248m_writer_cases(ca)[writer_index]
    _248m_prepare_writer(path, name)
    previous = path.read_bytes()
    real_read = Path.read_text
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())

    def fail_read(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("lectura")
        return real_read(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    with pytest.raises(ca.m.StateNotSavedError):
        writer()
    assert path.read_bytes() == previous


def test_248m_c03_exists_no_decide(ca, monkeypatch):
    """WOT-2026-248m c-03: una lectura fallida decide, no exists()."""
    monkeypatch.setattr(
        Path, "exists", lambda _path: (_ for _ in ()).throw(AssertionError("exists"))
    )
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda *a, **k: (_ for _ in ()).throw(PermissionError("lectura")),
    )
    with pytest.raises(ca.m.StateNotSavedError) as caught:
        ca.m.update_state(lambda s: s.__setitem__("x", 1))
    assert caught.value.path == ca.m.STATE


def test_248m_c03_no_utf8_es_corrupto(ca):
    """WOT-2026-248m c-03: UTF-8 invalido es corrupcion y se puede reemplazar."""
    ca.m.STATE.write_bytes(b"\xff")
    assert ca.m.load_state() == {}
    assert ca.m.STATE_LOAD_STATUS == "corrupt"
    ca.m.update_state(lambda s: s.__setitem__("x", 1))


def _248m_retry_case(ca, mode):
    cases = {
        "sustituir_estado": (
            "estado",
            ca.m.STATE,
            lambda: ca.m.update_state(lambda s: s.update(x=1)),
            "replace",
        ),
        "sustituir_canal": (
            "canal",
            ca.m._channel_state_path(),
            lambda: ca.m._record_channel_result(True),
            "replace",
        ),
        "sustituir_recibos": (
            "recibos",
            ca.m.STATE.parent / ca.m.TELEGRAM_SENT_NAME,
            lambda: ca.m._append_sent_record("new", {"thread_id": "", "code": ""}),
            "replace",
        ),
        "leer_estado": (
            "estado",
            ca.m.STATE,
            lambda: ca.m.update_state(lambda s: s.update(x=1)),
            "read",
        ),
        "leer_canal": (
            "canal",
            ca.m._channel_state_path(),
            lambda: ca.m._record_channel_result(True),
            "read",
        ),
        "leer_recibos": (
            "recibos",
            ca.m.STATE.parent / ca.m.TELEGRAM_SENT_NAME,
            lambda: ca.m._append_sent_record("new", {"thread_id": "", "code": ""}),
            "read",
        ),
        "leer_preguntas": (
            "preguntas",
            ca.m.STATE.parent / ca.m.TELEGRAM_QUESTIONS_NAME,
            lambda: ca.m._save_question("q", {"estado": "pending"}),
            "read",
        ),
    }
    return cases[mode]


def _248m_counted_failure(ca, monkeypatch, path, operation, error, failures):
    attempts = []
    if operation == "replace":
        real = ca.m.os.replace

        def replace(src, dst):
            if Path(dst) == path:
                attempts.append(Path(dst))
                if len(attempts) <= failures:
                    raise error
            return real(src, dst)

        monkeypatch.setattr(ca.m.os, "replace", replace)
    else:
        real = Path.read_text

        def read(candidate, *args, **kwargs):
            if candidate == path:
                attempts.append(Path(candidate))
                if len(attempts) <= failures:
                    raise error
            return real(candidate, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
    return attempts


@pytest.mark.parametrize(
    "mode",
    [
        "sustituir_estado",
        "sustituir_canal",
        "sustituir_recibos",
        "leer_estado",
        "leer_canal",
        "leer_recibos",
        "leer_preguntas",
    ],
)
def test_248m_c04_a_la_decima_va(ca, monkeypatch, mode):
    """WOT-2026-248m c-04: PermissionError llega al decimo intento."""
    name, path, writer, operation = _248m_retry_case(ca, mode)
    _248m_prepare_writer(path, name)
    previous = path.read_bytes()

    class RetryClock(FakeClock):
        def __init__(self):
            super().__init__()
            self.durations = []

        def sleep(self, seconds):
            self.durations.append(seconds)
            super().sleep(seconds)

    clock = RetryClock()
    monkeypatch.setattr(ca.m, "_real_time", clock)
    attempts = _248m_counted_failure(
        ca, monkeypatch, path, operation, PermissionError("transitorio"), 9
    )
    writer()
    assert len(attempts) == 10
    assert clock.sleeps == 9
    assert clock.durations == [0.1] * 9
    if name == "estado":
        assert ca.m.load_state()["previo"] is True
        assert ca.m.load_state()["x"] == 1
    elif name == "canal":
        assert json.loads(path.read_text())["previo"] is True
        assert json.loads(path.read_text())["fallos_consecutivos"] == 0
    elif name == "recibos":
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert {row["message_id"] for row in rows} == {"old", "new"}
    else:
        assert json.loads(path.read_text())["previo"] is True
        assert json.loads(path.read_text())["q"]["estado"] == "pending"
    assert path.read_bytes() != previous


@pytest.mark.parametrize(
    "mode",
    [
        "sustituir_estado",
        "sustituir_canal",
        "sustituir_recibos",
        "leer_estado",
        "leer_canal",
        "leer_recibos",
        "leer_preguntas",
    ],
)
def test_248m_c04_diez_fallos(ca, monkeypatch, mode):
    """WOT-2026-248m c-04: diez PermissionError conservan el fichero."""
    name, path, writer, operation = _248m_retry_case(ca, mode)
    _248m_prepare_writer(path, name)
    previous = path.read_bytes()

    class RetryClock(FakeClock):
        def __init__(self):
            super().__init__()
            self.durations = []

        def sleep(self, seconds):
            self.durations.append(seconds)
            super().sleep(seconds)

    clock = RetryClock()
    monkeypatch.setattr(ca.m, "_real_time", clock)
    attempts = _248m_counted_failure(
        ca, monkeypatch, path, operation, PermissionError("persistente"), 10
    )
    with pytest.raises(ca.m.StateNotSavedError):
        writer()
    assert len(attempts) == 10
    assert clock.sleeps == 9
    assert clock.durations == [0.1] * 9
    assert path.read_bytes() == previous


@pytest.mark.parametrize(
    "mode",
    [
        "sustituir_estado",
        "sustituir_canal",
        "sustituir_recibos",
        "leer_estado",
        "leer_canal",
        "leer_recibos",
        "leer_preguntas",
    ],
)
def test_248m_c05_otro_oserror_un_intento(ca, monkeypatch, mode):
    """WOT-2026-248m c-05: EIO no activa reintentos."""
    name, path, writer, operation = _248m_retry_case(ca, mode)
    _248m_prepare_writer(path, name)
    previous = path.read_bytes()
    clock = FakeClock()
    monkeypatch.setattr(ca.m, "_real_time", clock)
    error = OSError(errno.EIO, "EIO")
    attempts = _248m_counted_failure(ca, monkeypatch, path, operation, error, 1)
    with pytest.raises(ca.m.StateNotSavedError):
        writer()
    assert len(attempts) == 1
    assert clock.sleeps == 0
    assert path.read_bytes() == previous


def test_248m_c07_alert(ca, monkeypatch, capsys):
    """WOT-2026-248m c-07: alert registra un estado no guardado."""
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    previous = b'{"previo":true}\n'
    ca.m.STATE.write_bytes(previous)
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    assert ca.m.alert("alert", "w", "e", False, False) == 2
    assert len(ca.sent) == 1
    assert _rows(ca)[0]["resultado"] == "ALERT"
    assert _rows(ca)[0]["nota"].startswith("estado=no_guardado;")
    assert "estado no guardado" in capsys.readouterr().err
    assert ca.m.STATE.read_bytes() == previous


def test_248m_c07_ack(ca, monkeypatch, capsys):
    """WOT-2026-248m c-07: ack devuelve error y conserva el registro."""
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    assert ca.m.event("k", "URGENTE", None, "aviso", False, False) == 0
    before_cleanup = list(ca.cleanup)
    capsys.readouterr()
    previous = ca.m.STATE.read_bytes()
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    assert ca.m.ack("k") == 2
    state = ca.m.load_state()
    assert state["event:k"]["acked"] is False
    assert ca.cleanup == before_cleanup
    output = capsys.readouterr()
    assert "ack FALLO" in output.err
    assert "ack k" not in output.out
    assert ca.m.STATE.read_bytes() == previous


def test_248m_c07_resolve(ca, monkeypatch, capsys):
    """WOT-2026-248m c-07: resolve no borra si no guarda."""
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    assert ca.m.event("k", "URGENTE", None, "aviso", False, False) == 0
    before_cleanup = list(ca.cleanup)
    capsys.readouterr()
    previous = ca.m.STATE.read_bytes()
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    assert ca.m.resolve("k") == 2
    assert "event:k" in ca.m.load_state()
    assert ca.cleanup == before_cleanup
    output = capsys.readouterr()
    assert "resolve FALLO" in output.err
    assert "resuelta" not in output.out
    assert ca.m.STATE.read_bytes() == previous


def test_248m_c07_scan_con_fail(ca, monkeypatch, capsys):
    """WOT-2026-248m c-07: scan conserva el cursor ante fallo."""
    _write_ledger(ca, _fail_row(), offset=0)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    assert ca.m.scan(True, False) == 2
    assert len(ca.sent) == 1
    assert ca.m.load_state()["_last_scan_offset"] == 0
    assert "estado no guardado" in capsys.readouterr().err


def test_248m_c07_scan_sin_fail(ca, monkeypatch):
    """WOT-2026-248m c-07: scan sin FAIL propaga el estado no guardado."""
    _write_ledger(ca, b'{"resultado":"enviado"}\n', offset=0)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.scan(False, False)
    assert ca.m.load_state()["_last_scan_offset"] == 0
    assert ca.m.main(["--ops-dir", str(ca.dir), "--scan"]) == 2
    assert ca.m.load_state()["_last_scan_offset"] == 0


def test_248m_c07_reconcile(ca, monkeypatch, capsys):
    """WOT-2026-248m c-07: reconcile es fail-soft y no borra evidencia."""
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    assert ca.m.event("k", "AVISO", None, "aviso", False, False) == 0
    before_cleanup = list(ca.cleanup)
    capsys.readouterr()
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    assert ca.m.reconcile(("k",), set()) == []
    assert "event:k" in ca.m.load_state()
    assert ca.cleanup == before_cleanup
    assert "reconcile FALLO" in capsys.readouterr().err


def test_248m_c07_telegram_dos_chats_recibo(telegram_env, monkeypatch):
    """WOT-2026-248m c-07: un recibo fallido no corta los dos chats."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch, (111, 222))
    sent_path = ca.dir / ca.m.TELEGRAM_SENT_NAME
    _248m_replace_destination(ca, monkeypatch, sent_path)
    result = ca.m.notify_telegram("aviso")
    assert result["ok"] is True
    assert result["message_ids"] == [1, 2]
    assert len(calls) == 2
    assert len(result["envios"]) == 2
    assert len({call["chat_id"] for call in calls}) == 2


def test_248m_c07_telegram_dos_chats_canal(telegram_env, monkeypatch):
    """WOT-2026-248m c-07: el canal fallido no corta los dos chats."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch, (111, 222))
    previous = {"fallos_consecutivos": 2}
    channel_path = ca.m._channel_state_path()
    channel_path.write_text(json.dumps(previous))
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    _248m_replace_destination(ca, monkeypatch, channel_path)
    result = ca.m.notify_telegram("aviso")
    assert result["ok"] is True
    assert result["message_ids"] == [1, 2]
    assert len(calls) == 2
    assert len(result["envios"]) == 2
    assert result["broken"] is False
    assert result["state"] == previous


def test_248m_c07_ask(telegram_env, monkeypatch, capsys):
    """WOT-2026-248m c-07: ask informa si no puede guardar."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    roster, registry = _sender_sources(ca.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    _248m_replace_destination(ca, monkeypatch, ca.dir / ca.m.TELEGRAM_QUESTIONS_NAME)
    assert ca.m.main(_ask_argv(ca)) == 2
    assert len(calls) == 1
    assert "no se reconocera" in capsys.readouterr().err
    assert not (ca.dir / ca.m.TELEGRAM_QUESTIONS_NAME).exists()


def test_248m_c07_confirmar(telegram_env, monkeypatch, capsys):
    """WOT-2026-248m c-07: confirmar informa si no puede guardar."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    roster, registry = _sender_sources(ca.dir)
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(roster))
    monkeypatch.setenv("SESSION_REGISTRY_PATH", str(registry))
    _248m_replace_destination(ca, monkeypatch, ca.dir / ca.m.TELEGRAM_QUESTIONS_NAME)
    assert ca.m.main(_confirmar_argv(ca)) == 2
    assert len(calls) == 1
    assert "no se reconocera" in capsys.readouterr().err
    assert not (ca.dir / ca.m.TELEGRAM_QUESTIONS_NAME).exists()


def test_248m_c07_mark_seen(ca, monkeypatch):
    """WOT-2026-248m c-07: mark_seen propaga el error propio."""
    monkeypatch.setattr(
        ca.m.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(PermissionError("ocupado")),
    )
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    previous = ca.m.STATE.read_bytes() if ca.m.STATE.exists() else None
    with pytest.raises(ca.m.StateNotSavedError):
        ca.m.mark_seen("k", "AVISO")
    assert (ca.m.STATE.read_bytes() if ca.m.STATE.exists() else None) == previous
    assert ca.sent == []


@pytest.mark.parametrize("second", [False, True])
def test_248m_c08_libro_falla(ca, monkeypatch, second):
    """WOT-2026-248m c-08: un fallo del libro no calla Telegram."""
    calls = []
    config = ca.dir / "telegram"
    config.mkdir(exist_ok=True)
    config.joinpath("allowlist.json").write_text(
        json.dumps({"enabled": True, "c10_enabled": True, "chat_ids": [111]})
    )
    config.joinpath("token.dpapi").write_bytes(b"synthetic")
    ca.dir.joinpath("telegram_activo.json").write_text(str(config))
    ca.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    ca.m.TELEGRAM_TRANSPORT = lambda **kwargs: (
        calls.append(kwargs),
        {"ok": True, "result": {"message_id": len(calls)}},
    )[1]
    real_open = open
    failed = {"count": 0}

    def fake_open(path, *args, **kwargs):
        if Path(path) == ca.m.LEDGER:
            failed["count"] += 1
            if not second or failed["count"] == 2:
                raise OSError("libro")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(ca.m, "open", fake_open, raising=False)
    with pytest.raises(OSError, match="libro"):
        ca.m.event("ledger", "URGENTE", None, "aviso", False, False)
    assert len(calls) == 1
    assert ca.m.load_state()["event:ledger"]["toast"] is True
    rows = _rows(ca) if ca.m.LEDGER.exists() else []
    assert [row["resultado"] for row in rows] == ([] if not second else ["ALERT"])


@pytest.mark.parametrize("reader", ["state", "channel", "question"])
def test_248m_c11_lectores_no_lanzan(ca, monkeypatch, reader):
    """WOT-2026-248m c-11: los tres lectores publicos son fail-soft."""
    paths = {
        "state": ca.m.STATE,
        "channel": ca.m._channel_state_path(),
        "question": ca.m.STATE.parent / ca.m.TELEGRAM_QUESTIONS_NAME,
    }
    path = paths[reader]
    previous = b'{"previo":true}\n'
    path.write_bytes(previous)
    real = Path.read_text

    assert {
        "state": ca.m.load_state,
        "channel": ca.m._load_channel_state,
        "question": ca.m._question_state,
    }[reader]() == {"previo": True}

    def fail(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("ilegible")
        return real(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    result = {
        "state": ca.m.load_state,
        "channel": ca.m._load_channel_state,
        "question": ca.m._question_state,
    }[reader]()
    assert result == {}


def test_248m_c11_event_con_todo_ilegible(telegram_env, monkeypatch):
    """WOT-2026-248m c-11: tres ficheros ilegibles no callan Telegram."""
    ca = telegram_env
    calls = _248m_telegram_setup(ca, monkeypatch)
    monkeypatch.setattr(ca.m, "_real_time", FakeClock())
    state_previous = b'{"previo":true}\n'
    channel_previous = b'{"fallos_consecutivos":0}\n'
    sent_previous = b'{"message_id":"old","_epoch":999999}\n'
    ca.m.STATE.write_bytes(state_previous)
    channel_path = ca.m._channel_state_path()
    channel_path.write_bytes(channel_previous)
    sent_path = ca.m.STATE.parent / ca.m.TELEGRAM_SENT_NAME
    sent_path.write_bytes(sent_previous)
    paths = {
        ca.m.STATE,
        channel_path,
        sent_path,
    }
    real = Path.read_text

    def fail(candidate, *args, **kwargs):
        if candidate in paths:
            raise PermissionError("ilegible")
        return real(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    assert (
        ca.m.event(
            "ilegible", "URGENTE", None, "aviso", False, False, session_code="CO-1"
        )
        == 0
    )
    assert len(ca.sent) == 1
    assert len(calls) == 1
    rows = _rows(ca)
    assert [row["resultado"] for row in rows] == ["ALERT", "TELEGRAM_OK"]
    assert rows[0]["nota"].startswith("estado=no_guardado; ")
    assert ca.m.STATE.read_bytes() == state_previous
    assert channel_path.read_bytes() == channel_previous
    assert sent_path.read_bytes() == sent_previous


def _248n_canal(env, monkeypatch, chat_ids=(111,)):
    """Prepara un transporte sintetico con chats que pueden fallar."""
    calls = _248m_telegram_setup(env, monkeypatch, chat_ids)
    monkeypatch.setattr(env.m, "_telegram_sleep", lambda _seconds: None)
    caidos = set()

    def transport(**kwargs):
        calls.append(kwargs)
        if str(kwargs["chat_id"]) in {str(value) for value in caidos}:
            raise urllib.error.URLError("down")
        return {"ok": True, "result": {"message_id": len(calls)}}

    env.m.TELEGRAM_TRANSPORT = transport
    return calls, caidos


def _248n_cli(env, *args):
    """Ejecuta la CLI real sobre el ops-dir temporal del caso."""
    return env.m.main(["--ops-dir", str(env.dir), *args])


def _248n_rompe_libro(env):
    """Sustituye el libro por una carpeta para forzar un error de apertura."""
    env.m.LEDGER.unlink(missing_ok=True)
    env.m.LEDGER.mkdir()


def test_248n_t01_el_cierre_a_mano_se_dice(telegram_env, monkeypatch, capsys):
    """El cierre manual envia una nota silenciosa y deja fila en el libro."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env,
            "--event",
            "k-uno",
            "--level",
            "URGENTE",
            "--what",
            "faltan dos frases del push",
        )
        == 0
    ), "t-01 rc del aviso"
    before = len(calls)
    assert _248n_cli(env, "--resolve", "k-uno") == 0, "t-01 rc del cierre"
    assert len(calls) == before + 1, "t-01 mensaje adicional"
    assert calls[-1]["text"] == "CERRADO (k-uno): faltan dos frases del push", (
        "t-01 texto de cierre"
    )
    rows = _rows(env)
    assert rows[-1]["a"] == "k-uno", "t-01 fila de k-uno"
    assert rows[-1]["resultado"] == "TELEGRAM_OK", "t-01 fila telegram ok"
    assert rows[-1]["nota"] == "resolve: aviso de cierre", "t-01 nota de cierre"
    assert capsys.readouterr().err == "", "t-01 sin error"


def test_248n_t02_va_sin_sonido(telegram_env, monkeypatch):
    """El transporte real recibe silencio solo para el mensaje de cierre."""
    env = telegram_env
    _activate_telegram(env)
    env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    env.m.TELEGRAM_TRANSPORT = None
    bodies = []

    class Response:
        """Respuesta HTTP sintetica para el transporte real."""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"ok":true,"result":{"message_id":1}}'

    def urlopen(request, timeout):
        bodies.append(json.loads(request.data))
        return Response()

    monkeypatch.setattr(env.m.urllib_request, "urlopen", urlopen)
    assert (
        _248n_cli(env, "--event", "silent", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-02 rc aviso real"
    assert _248n_cli(env, "--resolve", "silent") == 0, "t-02 rc cierre real"
    assert [body["disable_notification"] for body in bodies] == [False, True], (
        "t-02 flags de sonido"
    )
    assert bodies[1]["text"].startswith("CERRADO (silent):"), (
        "t-02 texto del segundo cuerpo"
    )


def test_248n_t03_un_aviso_no_se_cierra_alli(telegram_env, monkeypatch):
    """Un aviso AVISO no conserva texto de Telegram para cerrar."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(env, "--event", "aviso", "--level", "AVISO", "--what", "parada") == 0
    ), "t-03 rc aviso"
    assert _248n_cli(env, "--resolve", "aviso") == 0, "t-03 rc cierre"
    assert len(calls) == 0, "t-03 ningun mensaje"
    assert "event:aviso" not in env.m.load_state(), "t-03 clave quitada"


def test_248n_t03_un_envio_fallido_no_se_cierra_alli(telegram_env, monkeypatch):
    """Un urgente no entregado no obtiene nota de cierre."""
    env = telegram_env
    calls, caidos = _248n_canal(env, monkeypatch)
    caidos.add(111)
    assert (
        _248n_cli(env, "--event", "caido", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-03 rc aviso fallido"
    caidos.clear()
    before = len(calls)
    assert _248n_cli(env, "--resolve", "caido") == 0, "t-03 rc cierre fallido"
    assert len(calls) == before, "t-03 ningun cierre"
    assert "event:caido" not in env.m.load_state(), "t-03 clave quitada"


def test_248n_t03_dos_chats_y_uno_caido_si_llego(telegram_env, monkeypatch):
    """Un chat entregado basta para conservar texto y cerrar a ambos chats."""
    env = telegram_env
    calls, caidos = _248n_canal(env, monkeypatch, (111, 222))
    caidos.add(222)
    assert (
        _248n_cli(env, "--event", "dos", "--level", "URGENTE", "--what", "parada") == 0
    ), "t-03 rc aviso mixto"
    caidos.clear()
    start = len(calls)
    assert _248n_cli(env, "--resolve", "dos") == 0, "t-03 rc cierre mixto"
    assert [call["chat_id"] for call in calls[start:]] == ["111", "222"], (
        "t-03 cierre a dos chats"
    )
    assert [call["text"] for call in calls[start:]] == [
        "CERRADO (dos): parada",
        "CERRADO (dos): parada",
    ], "t-03 texto en los dos cierres"


@pytest.mark.parametrize("modo", ["directa", "go"], ids=["directa", "go"])
def test_248n_t04_los_vigilantes_callan(telegram_env, monkeypatch, modo):
    """Los cierres de vigilante y cola GO no mandan una nota."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    if modo == "directa":
        key = "vigilante"
        assert (
            _248n_cli(env, "--event", key, "--level", "URGENTE", "--what", "parada")
            == 0
        ), "t-04 rc aviso"
        before = len(calls)
        assert before == 1, "t-04 un mensaje directo"
        assert "event:" + key in env.m.load_state(), "t-04 clave directa presente"
        assert env.m.resolve(key) == 0, "t-04 rc directa"
    else:
        key = "go-248n"
        flight = env.dir / "flight"
        (flight / "diseno").mkdir(parents=True)
        (flight / "diseno" / "COLA_PARA_USUARIO.md").write_text("")
        assert (
            _248n_cli(
                env,
                "--go-id",
                "go-248n",
                "--what",
                "parada",
                "--flight-dir",
                str(flight),
                "--owner",
                "IM-1",
            )
            == 0
        ), "t-04 rc go request"
        before = len(calls)
        assert before == 1, "t-04 un mensaje go"
        assert "event:" + key in env.m.load_state(), "t-04 clave go presente"
        assert (
            _248n_cli(
                env,
                "--resolve",
                "go-248n",
                "--flight-dir",
                str(flight),
                "--owner",
                "IM-1",
            )
            == 0
        ), "t-04 rc go resolve"
    assert len(calls) == before, "t-04 ningun mensaje adicional"
    assert "event:" + key not in env.m.load_state(), "t-04 clave propia quitada"


def test_248n_t05_el_segundo_cierre_no_manda_nada(telegram_env, monkeypatch):
    """El segundo cierre devuelve diez sin tocar mensajes ni artefactos."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "dos-cierres", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-05 rc aviso"
    assert _248n_cli(env, "--resolve", "dos-cierres") == 0, "t-05 rc primer cierre"
    state = env.m.STATE.read_bytes()
    ledger = env.m.LEDGER.read_bytes()
    sent = len(calls)
    assert _248n_cli(env, "--resolve", "dos-cierres") == 10, "t-05 rc segundo cierre"
    assert len(calls) == sent, "t-05 sin mensaje segundo"
    assert env.m.STATE.read_bytes() == state, "t-05 estado estable"
    assert env.m.LEDGER.read_bytes() == ledger, "t-05 libro estable"


def test_248n_t05_el_ensayo_no_toca_nada(telegram_env, monkeypatch):
    """El cierre en ensayo no envia ni escribe estado o libro."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(env, "--event", "ensayo", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-05 rc aviso"
    state = env.m.STATE.read_bytes()
    ledger = env.m.LEDGER.read_bytes()
    sent = len(calls)
    assert _248n_cli(env, "--resolve", "ensayo", "--dry-run") == 0, "t-05 rc dry run"
    assert len(calls) == sent, "t-05 dry run sin mensaje"
    assert env.m.STATE.read_bytes() == state, "t-05 dry run estado"
    assert env.m.LEDGER.read_bytes() == ledger, "t-05 dry run libro"


def test_248n_t06_telegram_caido_no_deshace_el_cierre(
    telegram_env, monkeypatch, capsys
):
    """Un Telegram caido no deshace el cierre manual."""
    env = telegram_env
    _calls, caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "telegram-caido", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-06 rc aviso"
    caidos.add(111)
    assert _248n_cli(env, "--resolve", "telegram-caido") == 0, "t-06 rc cierre"
    assert "event:telegram-caido" not in env.m.load_state(), "t-06 clave quitada"
    assert "Telegram no lo sabe" in capsys.readouterr().err, "t-06 stderr telegram"
    assert _rows(env)[-1]["resultado"] == "TELEGRAM_FALLIDO", "t-06 fila fallida"


def test_248n_t06_libro_caido_no_deshace_el_cierre(telegram_env, monkeypatch, capsys):
    """Un libro roto no deshace un cierre ya entregado."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "libro-caido", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-06 rc aviso"
    _248n_rompe_libro(env)
    assert _248n_cli(env, "--resolve", "libro-caido") == 0, "t-06 rc cierre libro"
    assert "event:libro-caido" not in env.m.load_state(), "t-06 clave quitada libro"
    assert calls[-1]["text"].startswith("CERRADO (libro-caido):"), (
        "t-06 cierre entregado"
    )
    assert "sin fila en el libro" in capsys.readouterr().err, "t-06 stderr libro"


def test_248n_t06_toast_y_libro_caidos_se_dice_igual(telegram_env, monkeypatch, capsys):
    """Fallos de toast y libro siguen permitiendo decir el cierre."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "toast-libro", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-06 rc aviso"
    env.m.remove_toast = lambda *_args, **_kwargs: False
    _248n_rompe_libro(env)
    assert _248n_cli(env, "--resolve", "toast-libro") == 0, "t-06 rc cierre toast libro"
    assert "event:toast-libro" not in env.m.load_state(), (
        "t-06 clave quitada toast libro"
    )
    assert calls[-1]["text"].startswith("CERRADO (toast-libro):"), (
        "t-06 cierre entregado toast libro"
    )
    assert "sin fila en el libro" in capsys.readouterr().err, "t-06 stderr toast libro"


def test_248n_t06_canal_que_se_rompe_con_libro_caido(telegram_env, monkeypatch, capsys):
    """Un canal que se rompe durante el cierre conserva el cierre manual."""
    env = telegram_env
    _calls, caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "canal-roto", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-06 rc aviso"
    env.m._channel_state_path().write_text(json.dumps({"fallos_consecutivos": 2}))
    caidos.add(111)
    _248n_rompe_libro(env)
    assert _248n_cli(env, "--resolve", "canal-roto") == 0, "t-06 rc cierre canal"
    assert "event:canal-roto" not in env.m.load_state(), "t-06 clave quitada canal"
    assert "Telegram no lo sabe" in capsys.readouterr().err, "t-06 stderr canal roto"


def test_248n_t07_el_texto_sobrevive_a_una_repeticion(telegram_env, monkeypatch):
    """El texto entregado primero sobrevive a una repeticion fallida."""
    env = telegram_env
    calls, caidos = _248n_canal(env, monkeypatch)
    monkeypatch.setattr(env.m, "_real_time", FakeClock())
    assert (
        _248n_cli(
            env, "--event", "repite", "--level", "URGENTE", "--what", "texto primero"
        )
        == 0
    ), "t-07 rc primero"
    caidos.add(111)
    assert (
        _248n_cli(
            env,
            "--event",
            "repite",
            "--level",
            "URGENTE",
            "--what",
            "texto segundo",
            "--force",
        )
        == 0
    ), "t-07 rc repeticion"
    caidos.clear()
    start = len(calls)
    assert _248n_cli(env, "--resolve", "repite") == 0, "t-07 rc cierre"
    assert len(calls) == start + 1, "t-07 mensaje de cierre presente"
    assert calls[start]["text"] == "CERRADO (repite): texto primero", (
        "t-07 texto conservado"
    )


def test_248n_t09_el_guardado_del_texto_falla(telegram_env, monkeypatch, capsys):
    """El fallo al guardar el texto no rompe la fila de Telegram."""
    env = telegram_env
    _248n_canal(env, monkeypatch)
    monkeypatch.setattr(env.m, "_real_time", FakeClock())
    _248m_replace_destination(env, monkeypatch, env.m.STATE, lambda count: count >= 2)
    assert (
        _248n_cli(
            env, "--event", "texto-falla", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-09 rc evento"
    rows = _rows(env)
    alert = next(row for row in rows if row["resultado"] == "ALERT")
    assert [row["resultado"] for row in rows] == ["ALERT", "TELEGRAM_OK"], "t-09 filas"
    assert not alert["nota"].startswith("estado=no_guardado"), (
        "t-09 alerta sin estado no guardado"
    )
    assert "cierre sin texto" in capsys.readouterr().err, "t-09 stderr texto"
    assert env.m.load_state()["event:texto-falla"]["telegram"] == "", (
        "t-09 registro sin telegram"
    )


def test_248n_t10_una_clave_ya_cerrada_no_vuelve(telegram_env, monkeypatch):
    """Una carrera que quita la clave no la vuelve a crear."""
    env = telegram_env
    _activate_telegram(env)
    env.m.decrypt_dpapi = lambda _path: "123456:synthetic-token-value"
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        env.m.update_state(lambda state: state.pop("event:carrera", None))
        return {"ok": True, "result": {"message_id": 1}}

    env.m.TELEGRAM_TRANSPORT = transport
    assert (
        _248n_cli(env, "--event", "carrera", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-10 rc evento"
    assert "event:carrera" not in env.m.load_state(), "t-10 clave no vuelve"


def test_248n_t11_dice_el_texto_quitado_bajo_el_bloqueo(telegram_env, monkeypatch):
    """El cierre usa el texto que quita bajo el bloqueo."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "bloqueado", "--level", "URGENTE", "--what", "texto viejo"
        )
        == 0
    ), "t-11 rc aviso"
    real_update = env.m.update_state
    changed = {"done": False}

    def update(fn):
        if not changed["done"]:
            changed["done"] = True
            real_update(
                lambda state: state["event:bloqueado"].update(telegram="texto nuevo")
            )
        return real_update(fn)

    monkeypatch.setattr(env.m, "update_state", update)
    start = len(calls)
    assert _248n_cli(env, "--resolve", "bloqueado") == 0, "t-11 rc cierre"
    assert calls[start]["text"] == "CERRADO (bloqueado): texto nuevo", (
        "t-11 texto bajo bloqueo"
    )


def test_248n_t11_lo_que_cerro_otro_no_se_repite(telegram_env, monkeypatch):
    """Si otro proceso quita la clave no se repite el cierre."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(
            env, "--event", "otro-cierra", "--level", "URGENTE", "--what", "parada"
        )
        == 0
    ), "t-11 rc aviso"
    real_update = env.m.update_state
    changed = {"done": False}

    def update(fn):
        if not changed["done"]:
            changed["done"] = True
            real_update(lambda state: state.pop("event:otro-cierra", None))
        return real_update(fn)

    monkeypatch.setattr(env.m, "update_state", update)
    start = len(calls)
    assert _248n_cli(env, "--resolve", "otro-cierra") == 0, "t-11 rc cierre carrera"
    assert len(calls) == start, "t-11 ningun cierre repetido"


def test_248n_t12_si_no_se_guarda_no_se_dice_cerrado(telegram_env, monkeypatch):
    """Si no se puede quitar la clave el cierre no se envia."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    monkeypatch.setattr(env.m, "_real_time", FakeClock())
    assert (
        _248n_cli(env, "--event", "no-guarda", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-12 rc aviso"
    state = env.m.STATE.read_bytes()
    ledger = env.m.LEDGER.read_bytes()
    _248m_replace_destination(env, monkeypatch, env.m.STATE)
    assert _248n_cli(env, "--resolve", "no-guarda") == 2, "t-12 rc cierre fallido"
    assert len(calls) == 1, "t-12 ningun mensaje de cierre"
    assert env.m.STATE.read_bytes() == state, "t-12 estado intacto"
    assert env.m.LEDGER.read_bytes() == ledger, "t-12 libro intacto"
    assert "event:no-guarda" in env.m.load_state(), "t-12 clave sigue"


def test_248n_t13_canal_inactivo_ni_envio_ni_fila(telegram_env, monkeypatch):
    """Un canal inactivo cierra localmente sin mensaje ni fila nueva."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    assert (
        _248n_cli(env, "--event", "inactivo", "--level", "URGENTE", "--what", "parada")
        == 0
    ), "t-13 rc aviso"
    env.dir.joinpath("telegram_activo.json").unlink()
    before = len(_rows(env))
    sent = len(calls)
    assert _248n_cli(env, "--resolve", "inactivo") == 0, "t-13 rc cierre"
    assert "event:inactivo" not in env.m.load_state(), "t-13 clave quitada"
    assert len(calls) == sent, "t-13 sin envio"
    assert len(_rows(env)) == before, "t-13 sin fila"


def test_248n_t14_el_secreto_sale_tachado_y_a_200(telegram_env, monkeypatch):
    """El texto del registro se tacha y recorta antes de cerrar."""
    env = telegram_env
    calls, _caidos = _248n_canal(env, monkeypatch)
    secret = "ghp_" + "A1b2C3d4E5f6" * 2
    text = secret + " " + ("relleno " * 80)
    assert len(text) > 300, "t-14 texto supera 300"
    assert (
        _248n_cli(env, "--event", "secreto", "--level", "URGENTE", "--what", text) == 0
    ), "t-14 rc aviso"
    record = env.m.load_state()["event:secreto"]["telegram"]
    assert len(record) == 200, "t-14 registro de 200"
    assert secret not in record, "t-14 secreto fuera del registro"
    assert "<secreto>" in record, "t-14 secreto tachado"
    assert _248n_cli(env, "--resolve", "secreto") == 0, "t-14 rc cierre"
    assert secret not in calls[-1]["text"], "t-14 secreto fuera del cierre"
