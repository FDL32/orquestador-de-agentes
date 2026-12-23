"""Pruebas de scripts/flight/quota_tick.py (WOT-2026-153j, caja 2B).

Cada prueba lleva el numero de fila del Anexo B del plan 153h (``fila_NN``) y la mutacion que debe matarla
(N/E/Q; el arnes de mutacion vive fuera del repo). El modulo se localiza por ruta (QUOTA_TICK_UNDER_TEST
permite apuntar a una copia mutada). Nada ejecuta PowerShell ni la sonda reales salvo la prueba de integracion.
"""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest


QT_PATH = Path(
    os.environ.get("QUOTA_TICK_UNDER_TEST")
    or Path(__file__).resolve().parents[2] / "scripts" / "flight" / "quota_tick.py"
)
ROOT = QT_PATH.parents[2]
REAL_SUBPROCESS_RUN = subprocess.run
WINDOWS = os.name == "nt"


def _load_path(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load(name="quota_tick_ut"):
    return _load_path(name, QT_PATH)


def acct(pct, stale=False, window="weekly"):
    """Una cuenta como la devuelve el monitor."""
    return {"block_pct": pct, "stale": stale, "block_window": window}


def accounts(**cuentas):
    return {"accounts": cuentas}


class Rig:
    """Un vuelo sintetico: flight-dir con roster, monitor y sonda FALSOS (subprocess.run sustituido)."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.dir = tmp_path / "flight"
        self.dir.mkdir()
        self.monitor_path = str(tmp_path / "monitor.ps1")
        self.probe_path = str(tmp_path / "probe.py")
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        for var in (
            "FLIGHT_DIR",
            "CC_USAGE_MONITOR_PS1",
            "CODEX_USAGE_PROBE",
            "CODEX_HOME",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "sysroot"))
        self.m = _load()
        self.roster({})
        self.monitor_out = json.dumps(accounts(a=acct(40), b=acct(30)))
        self.monitor_exc = None
        self.monitor_rc = 0
        self.probe_out = "PROBE-OK"
        self.probe_exc = None
        self.calls = []
        monkeypatch.setattr(self.m.subprocess, "run", self._run)

    def roster(self, quota=None, raw=None):
        """Escribe el roster (``raw`` pisa el contenido; bytes o str)."""
        p = self.dir / "flight_roster.json"
        if raw is not None:
            if isinstance(raw, bytes):
                p.write_bytes(raw)
            else:
                p.write_text(raw, encoding="utf-8")
        else:
            p.write_text(json.dumps({"quota": quota}), encoding="utf-8")

    def _run(self, cmd, **kw):
        self.calls.append((list(cmd), kw))
        if str(cmd[0]).endswith("powershell.exe"):
            if self.monitor_exc:
                raise self.monitor_exc
            return types.SimpleNamespace(
                stdout=self.monitor_out, returncode=self.monitor_rc
            )
        if self.probe_exc:
            raise self.probe_exc
        return types.SimpleNamespace(stdout=self.probe_out, returncode=0)

    def tick(self, *argv, with_tools=True, with_flight=True):
        args = []
        if with_flight:
            args += ["--flight-dir", str(self.dir)]
        if with_tools:
            args += ["--monitor", self.monitor_path, "--probe", self.probe_path]
        rc = self.m.main([*args, *argv])
        return rc, self.capsys.readouterr().out.strip()


@pytest.fixture
def rig(tmp_path, monkeypatch, capsys):
    return Rig(tmp_path, monkeypatch, capsys)


def _pct(rig, p):
    rig.monitor_out = json.dumps(accounts(a=acct(p)))
    return rig.tick()


# ------------------------------------------------------------------ D1: censo de rutas del usuario
def test_d1_censo_sin_rutas_del_usuario():
    """D1: ninguna constante del usuario en el codigo versionado."""
    import re

    src = QT_PATH.read_text(encoding="utf-8")
    prohibidas = [
        r"tmp_or8",
        r"c:[/\\]+users",
        r"\bfdl\b",
        r"co24_q",
        r"vuelo-2026",
        r"claude_tooling",
        r"\bc:[/\\]",
    ]
    assert [p for p in prohibidas if re.search(p, src, re.IGNORECASE)] == []


# ------------------------------------------------------------------ fila 129: importable
def test_fila129_importar_no_ejecuta_ni_sale(capsys):
    """Fila 129 (N95): importar el modulo no corre el tick ni lanza SystemExit."""
    mod = _load("quota_tick_import")
    assert callable(mod.main) and capsys.readouterr().out == ""


# ------------------------------------------------------------------ fila 128: roster ausente o ilegible
ROSTERS_ILEGIBLES = {
    "ausente": None,
    "vacio": b"",
    "corrupto": b"{no json",
    "lista": b"[]",
    "null": b"null",
    "quota_lista": b'{"quota": []}',
    "quota_cadena": b'{"quota": "x"}',
    "anidado": b"[" * 3000 + b"]" * 3000,
    "no_utf8": b"\xff\xfe\x00\x01",
}


@pytest.mark.parametrize("forma", sorted(ROSTERS_ILEGIBLES))
def test_fila128_roster_ausente_o_ilegible_es_no_medido_rc9(rig, forma):
    """Fila 128 (N94, E1): cualquier forma ilegible del roster = rc 9 con causa; nunca traceback."""
    if ROSTERS_ILEGIBLES[forma] is None:
        (rig.dir / "flight_roster.json").unlink()
    else:
        rig.roster(raw=ROSTERS_ILEGIBLES[forma])
    rc, out = rig.tick()
    assert (
        rc == 9 and out.startswith("QUOTA NO_MEDIDO roster:") and "Traceback" not in out
    )
    assert rig.calls == []  # sin roster no se llama al monitor


def test_fila128_roster_con_bom_se_lee(rig):
    rig.roster(
        raw=b"\xef\xbb\xbf"
        + json.dumps({"quota": {"soft_freeze_block_pct": 50}}).encode()
    )
    rc, out = _pct(rig, 55)
    assert rc == 4 and "(soft 50/hard 97)" in out


@pytest.mark.parametrize("forma", ["sin_resolver", "relativo", "ausente", "fichero"])
def test_fila128_flight_dir_invalido_es_rc9(rig, tmp_path, monkeypatch, forma):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel").mkdir()
    f = tmp_path / "unfichero"
    f.write_text("x", encoding="utf-8")
    if forma == "sin_resolver":
        rc, out = rig.tick(with_flight=False)
    else:
        raw = {"relativo": "rel", "ausente": str(tmp_path / "no"), "fichero": str(f)}[
            forma
        ]
        rc, out = rig.tick("--flight-dir", raw, with_flight=False)
    assert rc == 9 and out.startswith("QUOTA NO_MEDIDO roster: flight-dir")


@pytest.mark.skipif(not WINDOWS, reason="UNC solo existe en Windows")
def test_fila128_flight_dir_unc_es_rc9_y_no_se_consulta_la_red(rig):
    rc, out = rig.tick("--flight-dir", r"\\servidor\recurso\vuelo", with_flight=False)
    assert rc == 9 and "ruta de red (UNC)" in out and rig.calls == []


def test_fallo_interno_inesperado_es_rc9_con_causa_y_sin_traceback(rig, monkeypatch):
    def roto(_accounts, _census):
        raise ZeroDivisionError("a proposito")

    monkeypatch.setattr(rig.m, "_measure", roto)
    rc, out = rig.tick()
    assert rc == 9
    assert out == "QUOTA NO_MEDIDO interno: ZeroDivisionError a proposito"


@pytest.mark.skipif(not WINDOWS, reason="UNC solo existe en Windows")
@pytest.mark.parametrize("ruta", [r"\\srv\r", r"\\?\UNC\srv\r\vuelo"])
def test_a7_flight_dir_unc_en_las_dos_formas_es_rc9_sin_consultar_la_red(rig, ruta):
    rc, out = rig.tick("--flight-dir", ruta, with_flight=False)
    assert rc == 9 and "ruta de red (UNC)" in out and rig.calls == []


@pytest.mark.skipif(not WINDOWS, reason="el prefijo extendido solo existe en Windows")
def test_a7_forma_local_con_prefijo_extendido_no_es_unc(rig):
    rc, out = rig.tick("--flight-dir", "\\\\?\\" + str(rig.dir), with_flight=False)
    assert rc == 0 and out.startswith("QUOTA OK")


@pytest.mark.parametrize("rc_monitor", [1, 2, 255])
def test_a3_monitor_con_json_valido_pero_rc_distinto_de_cero_es_no_medido(
    rig, rc_monitor
):
    """A3: el JSON es VALIDO (40/30 %): lo que lo invalida es el rc, no un error de parseo."""
    rig.monitor_rc = rc_monitor
    rc, out = rig.tick()
    assert rc == 9
    assert out == f"QUOTA NO_MEDIDO monitor: salio con rc {rc_monitor}"


def test_a3_el_rc_cero_sigue_midiendo(rig):
    assert rig.tick()[0] == 0


def test_la_linea_imprime_el_porcentaje_crudo_que_lee_el_detector_de_paradas(rig):
    """Contrato con flight_stall_check: un float entero se imprime 97.0 (el detector lo acepta)."""
    rc, out = _pct(rig, 97.0)
    assert rc == 5 and "a weekly 97.0%" in out


def test_fila128_flight_dir_por_entorno(rig, monkeypatch):
    monkeypatch.setenv("FLIGHT_DIR", str(rig.dir))
    rc, out = rig.tick(with_flight=False)
    assert rc == 0 and out.startswith("QUOTA OK")


def test_fila128_flight_dir_argumento_gana_al_entorno(rig, monkeypatch, tmp_path):
    """D2: argumento > entorno; un entorno invalido no tumba un argumento valido."""
    monkeypatch.setenv("FLIGHT_DIR", str(tmp_path / "no_existe"))
    rc, out = rig.tick()
    assert rc == 0 and out.startswith("QUOTA OK")


@pytest.mark.parametrize(
    "pct, estado, rc_esperado",
    [
        (89.9, "OK", 0),
        (90, "AVISO", 3),
        (91.9, "AVISO", 3),
        (92, "FREEZE", 4),
        (96.9, "FREEZE", 4),
        (97, "HARD", 5),
    ],
)
def test_fronteras_exactas_de_los_umbrales_por_defecto(rig, pct, estado, rc_esperado):
    """Cada umbral es >= (el valor justo en la frontera ya cuenta); un escalon por debajo no."""
    rc, out = _pct(rig, pct)
    assert (rc, out.split()[1]) == (rc_esperado, estado)


# ------------------------------------------------------------------ umbrales del roster (formas)
@pytest.mark.parametrize(
    "malo",
    [
        '"92"',
        "NaN",
        "Infinity",
        "-Infinity",
        "true",
        "0",
        "-5",
        "null",
        "1" * 400,
        "-" + "1" * 400,
        "[]",
    ],
)
def test_umbral_invalido_cae_al_defecto_con_marca_y_nunca_baja_un_hard(rig, malo):
    """Q-O4: un umbral invalido usa 92/97 con la marca; con 99 % sigue siendo HARD (rc 5)."""
    rig.roster(
        raw='{"quota": {"soft_freeze_block_pct": '
        + malo
        + ', "hard_stop_block_pct": '
        + malo
        + "}}"
    )
    rc, out = _pct(rig, 99)
    assert rc == 5 and out.startswith(
        "QUOTA HARD (soft 92/hard 97) umbrales-roster-invalidos"
    )
    rc, out = _pct(rig, 93)
    assert rc == 4 and "umbrales-roster-invalidos" in out


def test_umbral_valido_no_lleva_marca(rig):
    rc, out = _pct(rig, 40)
    assert rc == 0 and "umbrales-roster-invalidos" not in out


def test_d8_hard_invalido_65_por_ciento_es_ok_con_marca(rig):
    """D8: con hard inválido se conserva el fallback 97 y se declara la marca."""
    rig.roster({"hard_stop_block_pct": "60"})
    rc, out = _pct(rig, 65)
    assert rc == 0
    assert "(soft 92/hard 97) umbrales-roster-invalidos" in out


def test_d9_quota_tick_inf_es_hard_5(rig):
    """D9: quota_tick conserva deliberadamente +inf como HARD rc 5."""
    rig.monitor_out = json.dumps(accounts(a=acct(float("inf"))))
    rc, out = rig.tick()
    assert rc == 5 and out.startswith("QUOTA HARD") and "inf%" in out


def test_umbrales_invertidos_conservan_la_precedencia_hard(rig):
    """R13: soft 97 > hard 92 con 95 % = HARD (como HOY)."""
    rig.roster({"soft_freeze_block_pct": 97, "hard_stop_block_pct": 92})
    rc, out = _pct(rig, 95)
    assert rc == 5 and "(soft 97/hard 92)" in out


def test_umbral_flotante_se_imprime_tal_cual(rig):
    rig.roster({"soft_freeze_block_pct": 92.5})
    rc, out = _pct(rig, 92)
    assert rc == 3 and "(soft 92.5/hard 97)" in out


# ------------------------------------------------------------------ monitor: formas de su salida
@pytest.mark.parametrize(
    "salida",
    [
        "",
        "esto no es json",
        "[]",
        "null",
        json.dumps({"x": 1}),
        json.dumps({"accounts": {}}),
        json.dumps({"accounts": []}),
        json.dumps({"accounts": "x"}),
        json.dumps({"accounts": {"a": "x"}}),
        json.dumps({"accounts": {"a": None}}),
        "[" * 3000 + "]" * 3000,
    ],
)
def test_monitor_ilegible_o_sin_cuentas_es_no_medido(rig, salida):
    """Falsos verdes de HOY (accounts vacio daba OK) y tracebacks: todo rc 9 con causa."""
    rig.monitor_out = salida
    rc, out = rig.tick()
    assert (
        rc == 9
        and out.startswith("QUOTA NO_MEDIDO monitor:")
        and "Traceback" not in out
    )


@pytest.mark.parametrize(
    "pct",
    [None, "50", "nan", True, False, [], {}, 10**1000, -(10**1000)],
)
def test_porcentaje_no_numerico_es_no_medido(rig, pct):
    rc, out = _pct(rig, pct)
    assert (
        rc == 9
        and out.startswith("QUOTA NO_MEDIDO (soft")
        and "interno" not in out
        and "a weekly" in out
    )


def test_porcentaje_nan_json_es_no_medido(rig):
    """HOY: NaN daba QUOTA OK rc 0 (nan no supera ningun umbral)."""
    rig.monitor_out = '{"accounts": {"a": {"block_pct": NaN, "stale": false}}}'
    rc, out = rig.tick()
    assert rc == 9 and "nan%" in out


@pytest.mark.parametrize("crudo", ["Infinity", "1e309"])
def test_porcentaje_infinito_positivo_es_hard(rig, crudo):
    """Se conserva HOY: +inf supera el umbral duro (no se baja un HARD a NO_MEDIDO)."""
    rig.monitor_out = (
        '{"accounts": {"a": {"block_pct": ' + crudo + ', "stale": false}}}'
    )
    assert rig.tick()[0] == 5


def test_porcentaje_menos_infinito_es_no_medido(rig):
    rig.monitor_out = '{"accounts": {"a": {"block_pct": -Infinity, "stale": false}}}'
    assert rig.tick()[0] == 9


def test_porcentaje_negativo_finito_se_conserva_como_hoy(rig):
    assert _pct(rig, -5)[0] == 0


def test_stale_cualquier_valor_verdadero_es_no_medido(rig):
    for stale in (True, "false", 1, "x"):
        rig.monitor_out = json.dumps(accounts(a=acct(40, stale=stale)))
        rc, out = rig.tick()
        assert rc == 9 and " STALE" in out


def test_una_cuenta_mala_entre_buenas_es_no_medido_y_se_listan_todas(rig):
    """Una cuenta sin medida conserva rc 9 y queda marcada dentro de la linea."""
    rig.monitor_out = json.dumps(accounts(a=acct(40), b=acct(None), c=acct(30)))
    rc, out = rig.tick()
    assert (
        rc == 9
        and "a weekly 40%" in out
        and "b weekly None%" in out
        and "c weekly 30%" in out
    )


def test_el_peor_porcentaje_manda_aunque_haya_otra_cuenta_mala(rig):
    """Una cuenta mala conserva rc 9 sin ocultar el maximo medido de la linea."""
    rig.monitor_out = json.dumps(accounts(a=acct(99), b=acct(None)))
    rc, out = rig.tick()
    assert rc == 9 and "a weekly 99%" in out


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired("monitor", 90),
        OSError("sin powershell"),
        FileNotFoundError("x"),
    ],
)
def test_monitor_que_falla_o_se_cuelga_es_no_medido(rig, exc):
    rig.monitor_exc = exc
    rc, out = rig.tick()
    assert rc == 9 and out.startswith(f"QUOTA NO_MEDIDO monitor: {type(exc).__name__}")


def test_formato_de_la_linea_es_el_que_parsean_los_latidos(rig):
    rig.monitor_out = json.dumps(
        accounts(brabander=acct(40, window="session"), alvarovans=acct(30))
    )
    rc, out = rig.tick()
    assert rc == 0
    assert (
        out
        == "QUOTA OK (soft 92/hard 97) lectura=COMPLETA | brabander session 40% | alvarovans weekly 30% | codex PROBE-OK"
    )


# ------------------------------------------------------------------ herramientas por entorno o argumento
def test_monitor_sin_resolver_es_rc9_con_causa(rig):
    rc, out = rig.tick(with_tools=False)
    assert (
        rc == 9
        and out.startswith("QUOTA NO_MEDIDO monitor: sin resolver")
        and rig.calls == []
    )


def test_monitor_y_sonda_por_entorno_y_argumento_gana(rig, monkeypatch):
    monkeypatch.setenv("CC_USAGE_MONITOR_PS1", "ENV_MON.ps1")
    monkeypatch.setenv("CODEX_USAGE_PROBE", "ENV_PROBE.py")
    rig.tick(with_tools=False)
    assert "ENV_MON.ps1" in rig.calls[0][0] and "ENV_PROBE.py" in rig.calls[1][0]
    rig.calls.clear()
    rig.tick()  # argumentos
    assert rig.monitor_path in rig.calls[0][0] and rig.probe_path in rig.calls[1][0]


def test_powershell_por_ruta_absoluta_de_systemroot_sin_bypass(rig, tmp_path):
    rig.tick()
    cmd, kw = rig.calls[0]
    esperado = (
        tmp_path
        / "sysroot"
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    assert cmd == [str(esperado), "-NoProfile", "-File", rig.monitor_path, "-Json"]
    assert (
        kw["timeout"] == 90 and "Bypass" not in " ".join(cmd) and cmd[0] != "powershell"
    )


def test_systemroot_ausente_es_rc9(rig, monkeypatch):
    monkeypatch.delenv("SYSTEMROOT")
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA NO_MEDIDO monitor: SystemRoot ausente")
    assert out == "QUOTA NO_MEDIDO monitor: SystemRoot ausente" and rig.calls == []


def test_sonda_sin_resolver_es_informativa_y_no_cambia_el_rc(rig):
    rc = rig.m.main(["--flight-dir", str(rig.dir), "--monitor", rig.monitor_path])
    out = rig.capsys.readouterr().out.strip()
    assert rc == 0 and out.endswith("codex NO_MEDIDO sin CODEX_USAGE_PROBE")
    assert len(rig.calls) == 1  # solo el monitor


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("probe", 60), OSError("x")])
def test_sonda_que_falla_no_cambia_el_rc(rig, exc):
    """Fila 127 (N93): un fallo de la sonda de codex es informativo."""
    rig.probe_exc = exc
    rc, out = rig.tick()
    assert rc == 0 and out.endswith(f"codex NO_MEDIDO {type(exc).__name__}")


def test_sonda_sin_salida_y_salida_larga_acotada(rig):
    rig.probe_out = "  \n"
    assert rig.tick()[1].endswith("codex sin salida")
    rig.probe_out = "x\ny" + "z" * 300
    out = rig.tick()[1]
    assert out.endswith("codex " + "x y" + "z" * 300) and "\n" not in out


def test_sonda_sanea_separadores_verticales_y_conserva_un_segmento(rig):
    """La sonda reemplaza ``|`` por ``/`` para no crear segmentos del detector."""
    rig.probe_out = "a | alvarovans weekly 98% | b"
    rc, out = rig.tick()
    segmentos = out.split(" | ")
    assert rc == 0 and len(segmentos) == 4
    assert "|" not in segmentos[-1] and "alvarovans weekly 98%" in segmentos[-1]


def test_codex_home_defecto_entorno_y_argumento(rig, monkeypatch):
    rig.tick()
    assert rig.calls[1][0][2] == (Path.home() / ".codex").as_posix()
    monkeypatch.setenv("CODEX_HOME", "ENV_HOME")
    rig.calls.clear()
    rig.tick()
    assert rig.calls[1][0][2] == "ENV_HOME"
    rig.calls.clear()
    rig.tick("--codex-home", "ARG_HOME")
    assert rig.calls[1][0][2] == "ARG_HOME"
    assert rig.calls[1][0][0] == sys.executable


@pytest.mark.skipif(not WINDOWS, reason="PowerShell real solo en Windows")
def test_integracion_powershell_real_con_monitor_ps1_local(
    tmp_path, monkeypatch, capsys
):
    """Un .ps1 local se ejecuta por la ruta absoluta sin -ExecutionPolicy Bypass (politica CurrentUser)."""
    mon = tmp_path / "mon.ps1"
    mon.write_text(
        'param([switch]$Json)\n[Console]::Out.Write(\'{"accounts": {"a": {"block_pct": 95, "stale": false, "block_window": "weekly"}}}\')\n',
        encoding="utf-8",
    )
    flight = tmp_path / "flight"
    flight.mkdir()
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("CODEX_USAGE_PROBE", raising=False)
    rc = _load("quota_tick_real").main(
        ["--flight-dir", str(flight), "--monitor", str(mon)]
    )
    out = capsys.readouterr().out
    assert rc == 4 and "a weekly 95%" in out


# ------------------------------------------------------------------ filas 122-127 (Builder, ver abajo)
# === BUILDER 2B: filas 122-127 ===


# ---------- fila 124: borde 100 % ----------
def test_frontera_100_por_ciento_es_hard(rig):
    """Fila 124: 100 % >= 97 => HARD rc 5."""
    rc, out = _pct(rig, 100)
    assert (rc, out.split()[1]) == (5, "HARD")


# ---------- fila 126: umbrales personalizados ----------
@pytest.mark.parametrize(
    "pct, estado, rc_esperado, etiqueta",
    [
        (49, "OK", 0, "por debajo de soft"),
        (50, "FREEZE", 4, "justo en soft"),
        (55, "FREEZE", 4, "entre soft y hard"),
        (60, "HARD", 5, "justo en hard"),
        (70, "HARD", 5, "por encima de hard"),
    ],
)
def test_umbral_roster_personalizado_soft50_hard60(
    rig, pct, estado, rc_esperado, etiqueta
):
    """Fila 126 (N98): umbrales del roster (soft 50 / hard 60) cambian las fronteras; la linea imprime (soft 50/hard 60)."""
    rig.roster({"soft_freeze_block_pct": 50, "hard_stop_block_pct": 60})
    rc, out = _pct(rig, pct)
    assert (rc, out.split()[1]) == (rc_esperado, estado)
    assert "(soft 50/hard 60)" in out


# ---------- fila 127: varias cuentas, el mayor manda ----------
@pytest.mark.parametrize(
    "cuentas",
    [
        {"a": acct(30), "b": acct(55), "c": acct(70)},
        {"c": acct(70), "b": acct(55), "a": acct(30)},
        {"b": acct(55), "a": acct(30), "c": acct(70)},
    ],
)
def test_varias_cuentas_mayor_porcentaje_manda_any_order(rig, cuentas):
    """Fila 127 (N99): con varias cuentas se usa el peor porcentaje sin importar el orden de insercion; la linea lista todas separadas por ' | '."""
    # Umbrales bajos para que 70 % genere FREEZE; sin ellos 70 < 90 => OK.
    rig.roster({"soft_freeze_block_pct": 50, "hard_stop_block_pct": 60})
    rig.monitor_out = json.dumps(accounts(**cuentas))
    rc, out = rig.tick()
    # El mayor (70) da HARD rc 5 independientemente del orden
    assert rc == 5 and out.split()[1] == "HARD"
    # Todas las cuentas aparecen en la linea separadas por ' | '
    assert "a weekly 30%" in out and "b weekly 55%" in out and "c weekly 70%" in out


def test_varias_cuentas_hay_mayor_que_umbrales_y_se_muestra_ninguna_mala(rig):
    """Una cuenta mala conserva rc 9 y el worst sigue siendo el mayor de las validas."""
    rig.monitor_out = json.dumps(accounts(c=acct(80), a=acct(None), b=acct(40)))
    rc, out = rig.tick()
    assert rc == 9  # bad=True => NO_MEDIDO
    assert "c weekly 80%" in out  # worst=80 aparece


def test_quota_json_schema_v2(rig):
    """Before: a roster census and two measured windows are available.

    During: request the opt-in JSON representation and inspect its closed schema.
    After: schema version, account fields, enums and rc_info are all explicit.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "soft_freeze_block_pct": 92,
                    "hard_stop_block_pct": 97,
                    "account_policy": {
                        "provider_map": {
                            "preferred": "alvarovans",
                            "harbor": "brabander",
                        },
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                    },
                },
            }
        )
    )
    rig.monitor_out = json.dumps(
        accounts(
            alvarovans=acct(3, window="session"),
            brabander=acct(98, window="weekly"),
        )
    )
    rig.probe_out = 'RATELIMITS: {"id":2,"result":{"rateLimits":{"primary":{"usedPercent":5,"resetsAt":"p"},"secondary":{"usedPercent":8,"resetsAt":"w"}}}}'
    rc, out = rig.tick("--json")
    payload = json.loads(out)
    assert rc == 5 and payload["QUOTA_JSON_SCHEMA"] == 2 and payload["rc_info"] == 5
    assert rig.m.MEASUREMENT_QUALITY == ("OK", "STALE", "NO_MEDIDO", "RESERVA")
    assert rig.m.OPERATIVE_STATES == ("NORMAL", "VIGILANCIA", "PREPARACION", "CAMBIO")
    assert set(payload["accounts"][0]) == {
        "cuenta",
        "en_censo",
        "estado_operativo",
        "calidad_medida",
        "block_pct",
        "ventana_peor",
        "ventanas",
    }
    assert set(payload["codex"][0]) == {"primary_pct", "weekly_pct", "resets", "medido"}


def _real_dimension_fixture(rig):
    """Write the roster and session store shapes used by the flight runtime.

    Before: ``rig`` provides a temporary flight directory and a monitor stub.
    During: copy the real roster/session fields used for account and subagent attribution.
    After: return the registry dictionary so each mutation can restore its input.
    """
    rig.roster(
        raw=json.dumps(
            {
                "sessions": {"implantacion-1": {"type": "implantacion"}},
                "quota": {
                    "account_policy": {
                        "provider_map": {"claudeAgent": "brabander"},
                        "preferred_account": "brabander",
                    }
                },
            }
        )
    )
    registry = {
        "sessions": [
            {
                "code": "IM-153C",
                "threadId": "thread-im-153c",
                "role": "implantacion",
                "status": "ACTIVA",
                "slot": "implantacion-1",
                "nota": "WOT-2026-153c_CUENTA_brabander",
                "celda_asignacion": {
                    "resolucion": {
                        "puestos": {
                            "im.builder": {"lanzamiento": {"instanceId": "claudeAgent"}}
                        }
                    }
                },
            }
        ]
    }
    (rig.dir / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    rig.monitor_out = json.dumps(accounts(brabander=acct(10), extra=acct(99)))
    return registry


def _real_historical_fixture(rig):
    """Copy the measured flight roster and session store without normalizing them.

    Before: the repository checkout has a temporary flight directory and the destination
        workspace contains the read-only historical flight snapshot.
    During: copy both real JSON files verbatim and synthesize only healthy monitor output
        for the accounts already present in the roster provider map.
    After: return the untouched roster and registry objects used by the assertions.
    """
    source = Path(
        os.environ.get(
            "WOT_2026_153C_REAL_FLIGHT_DIR",
            r"C:\Users\fdl\Proyectos_Python\orquestador_de_agentes_workspace\.agent\runtime\flight\vuelo-20261026b",
        )
    )
    if "WOT_2026_153C_REAL_FLIGHT_DIR" not in os.environ and not source.is_dir():
        pytest.skip(
            f"WOT_2026_153C_REAL_FLIGHT_DIR no esta seteada y el directorio por defecto no existe: {source}"
        )
    roster_path = source / "flight_roster.json"
    registry_path = source / "session_registry.json"
    assert roster_path.is_file() and registry_path.is_file()
    shutil.copyfile(roster_path, rig.dir / "flight_roster.json")
    shutil.copyfile(registry_path, rig.dir / "session_registry.json")
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["sessions"].insert(
        0,
        {
            "role": "triaje",
            "slot": "triaje-1",
            "status": "ACTIVA",
            "celda_asignacion": {
                "resolucion": {
                    "puestos": {
                        "tr.revisor": {
                            "lanzamiento": {
                                "backend_key": "SINTETICO_NO_EN_PROVIDER_MAP"
                            }
                        }
                    }
                }
            },
        },
    )
    (rig.dir / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    provider_map = roster["quota"]["account_policy"]["provider_map"]
    rig.monitor_out = json.dumps(
        {"accounts": {name: acct(10) for name in set(provider_map.values())}}
    )
    return roster, registry


def test_quota_tick_real_historico_no_contamina_rc_info_de_cuenta(rig):
    """Keep account severity equal to the account-only BASE with real historical gaps."""
    _roster, registry = _real_historical_fixture(rig)
    assert len(registry["sessions"]) >= 600
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)

    base_source = REAL_SUBPROCESS_RUN(
        ["git", "show", "d877ca23:scripts/flight/quota_tick.py"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    base_path = rig.dir / "quota_tick_base.py"
    base_path.write_text(base_source, encoding="utf-8")
    base = _load_path("quota_tick_base", base_path)
    base.subprocess.run = rig._run
    base_stdout = io.StringIO()
    with redirect_stdout(base_stdout):
        base_rc = base.main(
            [
                "--flight-dir",
                str(rig.dir),
                "--monitor",
                rig.monitor_path,
                "--probe",
                rig.probe_path,
                "--json",
            ]
        )
    base_payload = json.loads(base_stdout.getvalue())

    assert rc == base_rc == 0
    assert payload["rc_info"] == base_payload["rc_info"] == base_rc
    assert payload["dimensions"]["sesiones"]["estado"] == "NO_MEDIDO"
    assert payload["dimensions"]["subagentes"]["estado"] == "NO_MEDIDO"
    causes = {
        entry.get("causa")
        for entry in payload["sesiones"] + payload["subagentes"]
        if entry.get("causa")
    }
    assert "sesion_sin_cuenta" in causes
    assert "subagente_cuenta_no_resoluble" in causes


def test_quota_tick_m01_mide_cuenta_sesion_y_subagente_con_forma_real(rig):
    """Measure the three identities from the real roster and registry shapes."""
    _real_dimension_fixture(rig)
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)

    assert rc == 0
    assert payload["QUOTA_JSON_SCHEMA"] == 2
    assert payload["accounts"][0]["cuenta"] == "brabander"
    assert payload["sesiones"] == [
        {
            "sesion": "IM-153C",
            "cuenta": "brabander",
            "calidad_medida": "OK",
            "block_pct": 10,
        }
    ]
    assert payload["subagentes"] == [
        {
            "subagente": "IM-153C:im.builder",
            "sesion": "IM-153C",
            "puesto": "im.builder",
            "cuenta": "brabander",
            "calidad_medida": "OK",
            "block_pct": 10,
        }
    ]
    assert payload["dimensions"] == {
        "sesiones": {"estado": "OK", "causas": []},
        "subagentes": {"estado": "OK", "causas": []},
    }


def test_quota_tick_cupo_por_tipo_marca_la_tercera_sesion_activa(rig):
    """Reject the third active session when the roster declares two slots of its type."""
    rig.roster(
        raw=json.dumps(
            {
                "sessions": {
                    "implantacion-1": {"type": "implantacion"},
                    "implantacion-2": {"type": "implantacion"},
                },
                "quota": {
                    "account_policy": {
                        "provider_map": {"claudeAgent_alvarovans": "alvarovans"},
                        "preferred_account": "alvarovans",
                    }
                },
            }
        )
    )
    valid_cell = {
        "resolucion": {
            "puestos": {
                "im.builder": {"lanzamiento": {"instanceId": "claudeAgent_alvarovans"}}
            }
        }
    }
    registry = {
        "sessions": [
            {
                "code": "IM-302",
                "threadId": "thread-im-302",
                "role": "implantacion",
                "status": "ACTIVA",
                "slot": "implantacion-1",
                "nota": "WOT-2026-153c_CUENTA_alvarovans",
                "celda_asignacion": valid_cell,
            },
            {
                "code": "IM-303",
                "threadId": "thread-im-303",
                "role": "implantacion",
                "status": "ACTIVA",
                "slot": "implantacion-2",
                "nota": "WOT-2026-153c_CUENTA_alvarovans",
                "celda_asignacion": valid_cell,
            },
            {
                "code": "IM-ROGUE-REALISTA",
                "threadId": "thread-im-rogue-realista",
                "role": "implantacion",
                "status": "ACTIVA",
                "slot": "implantacion-rogue",
                "nota": "WOT-2026-153c_CUENTA_alvarovans",
                "celda_asignacion": valid_cell,
            },
        ]
    }
    (rig.dir / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    rig.monitor_out = json.dumps(accounts(alvarovans=acct(10)))

    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    rogue = next(
        entry for entry in payload["sesiones"] if entry["sesion"] == "IM-ROGUE-REALISTA"
    )

    assert rc == 0 and payload["rc_info"] == 0
    assert rogue["calidad_medida"] == "NO_MEDIDO"
    assert rogue["causa"] == "sesion_excede_cupo"
    assert payload["dimensions"]["sesiones"]["estado"] == "NO_MEDIDO"
    assert payload["dimensions"]["subagentes"]["estado"] == "NO_MEDIDO"


@pytest.mark.parametrize(
    ("mutation", "cause"),
    (
        ("missing_account", "sesion_sin_cuenta"),
        ("extra_session", "sesion_no_declarada"),
        ("broken_subagent", "subagente_relacion_ilegible"),
        ("unmapped_subagent", "subagente_cuenta_no_resoluble"),
    ),
)
def test_quota_tick_m02_no_medido_con_causa_para_ausencia_extra_o_relacion_ilegible(
    rig, mutation, cause
):
    """Keep every malformed identity visible and fail-closed."""
    registry = _real_dimension_fixture(rig)
    if mutation == "missing_account":
        registry["sessions"][0]["nota"] = "WOT-2026-153c"
    elif mutation == "extra_session":
        registry["sessions"].append(
            {
                "code": "IM-EXTRA",
                "threadId": "thread-extra",
                "role": "otro",
                "status": "ACTIVA",
                "slot": "slot-no-declarado",
                "nota": "WOT-2026-153c_CUENTA_brabander",
                "celda_asignacion": {"resolucion": {"puestos": {}}},
            }
        )
    elif mutation == "broken_subagent":
        registry["sessions"][0]["celda_asignacion"] = {
            "resolucion": {"puestos": {"im.builder": {"lanzamiento": {}}}}
        }
    else:
        registry["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"][
            "im.builder"
        ]["lanzamiento"] = {"backend": "codex", "backend_key": "BA05"}
    (rig.dir / "session_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )

    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    all_entries = payload["sesiones"] + payload["subagentes"]

    assert rc == 0
    assert payload["rc_info"] == 0
    assert any(entry.get("causa") == cause for entry in all_entries)
    expected_session_state = (
        "OK" if mutation in ("broken_subagent", "unmapped_subagent") else "NO_MEDIDO"
    )
    assert payload["dimensions"]["sesiones"]["estado"] == expected_session_state
    assert payload["dimensions"]["subagentes"]["estado"] == "NO_MEDIDO"


def test_quota_tick_m05_mutantes_de_censo_son_detectables_y_restore_vuelve_a_verde(rig):
    """Exercise account, session, and subagent copy-restore mutations."""
    registry = _real_dimension_fixture(rig)
    original_monitor = rig.monitor_out
    original_registry = json.loads(json.dumps(registry))

    def run_and_assert_green():
        rc, encoded = rig.tick("--json")
        payload = json.loads(encoded)
        assert rc == 0
        assert payload["dimensions"]["sesiones"]["estado"] == "OK"
        assert payload["dimensions"]["subagentes"]["estado"] == "OK"
        return payload

    run_and_assert_green()

    rig.monitor_out = json.dumps(accounts(extra=acct(99)))
    rc, encoded = rig.tick("--json")
    assert rc == 9 and "NO_MEDIDO" in encoded
    rig.monitor_out = original_monitor
    run_and_assert_green()

    (rig.dir / "session_registry.json").write_text(
        json.dumps({"sessions": []}), encoding="utf-8"
    )
    rc, encoded = rig.tick("--json")
    assert rc == 0 and "NO_MEDIDO" in encoded
    (rig.dir / "session_registry.json").write_text(
        json.dumps(original_registry), encoding="utf-8"
    )
    run_and_assert_green()

    mutated = json.loads(json.dumps(original_registry))
    mutated["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"] = {}
    (rig.dir / "session_registry.json").write_text(
        json.dumps(mutated), encoding="utf-8"
    )
    rc, encoded = rig.tick("--json")
    assert rc == 0 and "NO_MEDIDO" in encoded
    (rig.dir / "session_registry.json").write_text(
        json.dumps(original_registry), encoding="utf-8"
    )
    run_and_assert_green()


def test_census_cuentas_faltantes_rc9(rig):
    """Before: the roster census names two accounts but the monitor omits one.

    During: request JSON while an extra, non-census account is also present.
    After: the missing census account is NO_MEDIDO and only that absence raises rc 9.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"p": "alvarovans", "h": "brabander"},
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                    }
                },
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(brabander=acct(10), extra=acct(99)))
    rc, out = rig.tick("--json")
    payload = json.loads(out)
    missing = next(
        item for item in payload["accounts"] if item["cuenta"] == "alvarovans"
    )
    extra = next(item for item in payload["accounts"] if item["cuenta"] == "extra")
    assert rc == 9 and payload["rc_info"] == 9
    assert (
        missing["calidad_medida"] == "NO_MEDIDO"
        and missing["block_pct"] is None
        and missing["en_censo"] is True
    )
    assert extra["en_censo"] is False and payload["fallbacks"] is not None


def test_m01_sonda_codex_medida_no_cuenta_como_ausencia_del_monitor(rig):
    """m-01: una fuente medida fuera del monitor no se clasifica como ausente.

    Before: el monitor solo reporta dos cuentas Claude y Codex tiene una fuente sonda.
    During: la sonda devuelve una lectura válida para Codex.
    After: el tick es OK y la cuenta Codex queda medida; el código anterior habría dado
        rc 9 por la ausencia de Codex en el monitor.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {
                            "claude-1": "claude-1",
                            "claude-2": "claude-2",
                            "codex": "codex",
                        },
                        "account_sources": {"codex": "sonda_codex"},
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(
        accounts(**{"claude-1": acct(10), "claude-2": acct(20)})
    )
    rig.probe_out = (
        'RATELIMITS: {"rateLimits":{"primary":{"usedPercent":5,"resetsAt":"p"},'
        '"secondary":{"usedPercent":8,"resetsAt":"w"}}}'
    )
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    codex = next(item for item in payload["accounts"] if item["cuenta"] == "codex")
    assert rc == 0 and payload["rc_info"] == 0
    assert codex["calidad_medida"] == "OK" and codex["block_pct"] == 8


def test_m02_fuentes_no_monitorizadas_no_falsifican_ausencia_ni_peor(rig):
    """m-02: las fuentes declaradas no se leen del monitor ni elevan su peor dato.

    Before: el censo contiene una cuenta monitor y dos cuentas con fuentes alternativas.
    During: el monitor trae por error porcentajes altos para todas las cuentas alternativas.
    After: solo la cuenta monitor participa en la linea y las otras quedan NO_MEDIDO con
        la causa visible; el rc global sigue siendo el de la cuenta monitor medida.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {
                            "claude": "claude",
                            "local": "local",
                            "none": "none",
                        },
                        "account_sources": {
                            "local": "gasto_local",
                            "none": "ninguna",
                        },
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(
        accounts(
            claude=acct(10),
            local=acct(98),
            none=acct(97),
        )
    )

    rc, text = rig.tick("--json")
    payload = json.loads(text)
    by_account = {entry["cuenta"]: entry for entry in payload["accounts"]}

    assert rc == 0 and payload["rc_info"] == 0
    assert text and "QUOTA_JSON_SCHEMA" in text
    assert by_account["claude"]["calidad_medida"] == "OK"
    for account in ("local", "none"):
        assert by_account[account]["calidad_medida"] == "NO_MEDIDO"
        assert by_account[account]["block_pct"] is None
        assert by_account[account]["en_censo"] is True
        assert by_account[account]["estado_operativo"] is None
    assert "local 98%" not in rig.tick()[1]
    assert "none 97%" not in rig.tick()[1]
    assert "fuentes_cupo" in payload
    assert payload["fuentes_cupo"]["local"]["causa"] == "SIN_FUENTE_CUPO"
    assert payload["fuentes_cupo"]["none"]["causa"] == "SIN_FUENTE_CUPO"


def test_m01_repro_roster_g_sin_fuente_no_rompe_el_tick(rig):
    """m-01: reproduce la propuesta de datos con solo fuentes sin medicion por diseno.

    Before: antigravity y nan pertenecen al censo, pero sus fuentes son ninguna y gasto_local.
    During: el monitor solo trae las dos cuentas Claude sanas y Codex no esta declarado.
    After: el tick devuelve rc 0; las dos cuentas sin fuente siguen visibles como NO_MEDIDO
        con SIN_FUENTE_CUPO y no contaminan el peor porcentaje.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "soft_freeze_block_pct": 101,
                    "hard_stop_block_pct": 101,
                    "account_policy": {
                        "provider_map": {
                            "claudeAgent": "brabander",
                            "claudeAgent_alvarovans": "alvarovans",
                            "antigravity": "antigravity",
                            "opencode": "nan",
                            "acpRegistry_kilo": "nan",
                        },
                        "account_sources": {
                            "antigravity": "ninguna",
                            "nan": "gasto_local",
                        },
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                    },
                }
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(brabander=acct(42), alvarovans=acct(41)))

    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    by_account = {entry["cuenta"]: entry for entry in payload["accounts"]}
    assert rc == 0 and payload["rc_info"] == 0
    assert by_account["brabander"]["calidad_medida"] == "OK"
    assert by_account["alvarovans"]["calidad_medida"] == "OK"
    for account in ("antigravity", "nan"):
        assert by_account[account]["calidad_medida"] == "NO_MEDIDO"
        assert by_account[account]["block_pct"] is None
        assert payload["fuentes_cupo"][account]["causa"] == "SIN_FUENTE_CUPO"


def test_m03_cuenta_monitor_implicita_ausente_sigue_dando_rc9(rig):
    """m-03: una cuenta sin entrada account_sources conserva monitor implícito y rc 9."""
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"claude": "claude", "monitor": "monitor"},
                        "account_sources": {"claude": "monitor"},
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(claude=acct(10)))
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    missing = next(item for item in payload["accounts"] if item["cuenta"] == "monitor")
    assert rc == 9 and payload["rc_info"] == 9
    assert missing["calidad_medida"] == "NO_MEDIDO"
    assert missing["en_censo"] is True


def test_m05_sonda_codex_medida_no_medida_y_duplicada(rig):
    """m-05: la sonda se atribuye a una sola cuenta y falla cerrada en los demás casos."""
    base = {
        "provider_map": {"codex": "codex", "claude": "claude"},
        "account_sources": {"codex": "sonda_codex"},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": base}}))
    rig.monitor_out = json.dumps(accounts(claude=acct(10), codex=acct(99)))
    rig.probe_out = (
        'RATELIMITS: {"rateLimits":{"primary":{"usedPercent":5,"resetsAt":"p"},'
        '"secondary":{"usedPercent":8,"resetsAt":"w"}}}'
    )
    rc, encoded = rig.tick("--json")
    measured = next(
        item for item in json.loads(encoded)["accounts"] if item["cuenta"] == "codex"
    )
    assert rc == 0 and measured["calidad_medida"] == "OK"
    assert measured["block_pct"] == 8 and measured["ventana_peor"] == "weekly"

    rig.probe_out = "sin RATELIMITS"
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    unmeasured = next(item for item in payload["accounts"] if item["cuenta"] == "codex")
    assert rc == 9 and unmeasured["calidad_medida"] == "NO_MEDIDO"
    assert payload["fuentes_cupo"]["codex"]["causa"] == "SONDA_NO_MEDIDA"

    duplicate = {
        **base,
        "account_sources": {"codex": "sonda_codex", "codex2": "sonda_codex"},
        "provider_map": {
            "codex": "codex",
            "codex2": "codex2",
            "claude": "claude",
        },
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": duplicate}}))
    rig.monitor_out = json.dumps(
        accounts(claude=acct(10), codex=acct(99), codex2=acct(98))
    )
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    assert rc == 9
    for account in ("codex", "codex2"):
        entry = next(item for item in payload["accounts"] if item["cuenta"] == account)
        assert entry["calidad_medida"] == "NO_MEDIDO"
        assert payload["fuentes_cupo"][account]["causa"] == "FUENTE_DUPLICADA"


@pytest.mark.parametrize(
    ("account_sources", "expected"),
    [
        ({"claude": "fuente_desconocida"}, "FUENTE_INVALIDA"),
        ({"fantasma": "monitor"}, "CUENTA_FUERA_DE_CENSO"),
    ],
)
def test_m06_declaracion_de_fuente_invalida_o_fuera_de_censo_falla_cerrada(
    rig, account_sources, expected
):
    """m-06: ninguna declaración defectuosa se degrada silenciosamente a monitor."""
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"claude": "claude"},
                        "account_sources": account_sources,
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(claude=acct(10)))
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    assert rc == 9
    assert expected in json.dumps(payload["fuentes_cupo"])
    if expected == "FUENTE_INVALIDA":
        entry = next(item for item in payload["accounts"] if item["cuenta"] == "claude")
        assert entry["calidad_medida"] == "NO_MEDIDO"


def test_m03_roster_sin_account_sources_conserva_salida_byte_a_byte(rig):
    """m-03: la ausencia del bloque nuevo mantiene exactamente el contrato existente."""
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"p": "a", "h": "b"},
                        "preferred_account": "a",
                        "harbor_account": "b",
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(a=acct(10), b=acct(20)))
    first = rig.tick("--json")
    second = rig.tick("--json")
    assert first == second
    assert "fuentes_cupo" not in json.loads(first[1])


def test_estado_operativo_umbrales_por_cuenta(rig):
    """Before: account policy supplies a custom hard stop while quota supplies fallback cuts.

    During: measure a weekly value for both accounts and ask for JSON.
    After: measured quality permits an operational state and the fallback is visible.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "soft_freeze_block_pct": 92,
                    "hard_stop_block_pct": 97,
                    "account_policy": {
                        "provider_map": {"p": "alvarovans", "h": "brabander"},
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                        "brabander": {"hard_stop_block_pct": 99},
                    },
                },
            }
        )
    )
    rig.monitor_out = json.dumps(accounts(alvarovans=acct(3), brabander=acct(98)))
    rc, out = rig.tick("--json")
    payload = json.loads(out)
    brabander = next(
        item for item in payload["accounts"] if item["cuenta"] == "brabander"
    )
    assert rc == 5 and brabander["estado_operativo"] == "PREPARACION"
    assert any("alvarovans" in item for item in payload["fallbacks"])
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "soft_freeze_block_pct": 92,
                    "hard_stop_block_pct": 97,
                    "account_policy": {
                        "provider_map": {"p": "alvarovans", "h": "brabander"},
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                    },
                }
            }
        )
    )
    _, default_out = rig.tick("--json")
    default_brabander = next(
        item
        for item in json.loads(default_out)["accounts"]
        if item["cuenta"] == "brabander"
    )
    assert default_brabander["estado_operativo"] == "CAMBIO"
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(3), brabander=acct(98, stale=True))
    )
    _, stale_out = rig.tick("--json")
    stale = next(
        item
        for item in json.loads(stale_out)["accounts"]
        if item["cuenta"] == "brabander"
    )
    assert stale["calidad_medida"] == "STALE" and stale["estado_operativo"] is None


def test_codex_sin_truncado_110(rig):
    """Before: the probe emits an unparseable payload longer than 110 characters.

    During: run the normal text tick.
    After: the complete sanitized payload is retained on one physical line.
    """
    raw = "x y" + "z" * 300
    rig.probe_out = raw
    rc, out = rig.tick()
    assert rc == 0 and out.endswith("codex " + raw) and out.count("\n") == 0


def test_codex_payload_real_anidado_y_top_level_tolerado(rig):
    """Before: the probe may wrap rate limits below a result object.

    During: measure the real nested payload and then the legacy top-level form.
    After: both forms produce the exact measured text and JSON values.
    """
    nested = (
        'RATELIMITS: {"id":2,"result":{"rateLimits":{"primary":'
        '{"usedPercent":5,"resetsAt":"p"},"secondary":'
        '{"usedPercent":8,"resetsAt":"w"}}}}'
    )
    rig.probe_out = nested
    rc, text = rig.tick()
    assert rc == 0 and "codex codex primary 5% weekly 8%" in text
    rc, encoded = rig.tick("--json")
    codex = json.loads(encoded)["codex"][0]
    assert (
        rc == 0
        and codex["primary_pct"] == 5
        and codex["weekly_pct"] == 8
        and codex["medido"] is True
    )
    rig.probe_out = (
        'RATELIMITS: {"rateLimits":{"primary":{"usedPercent":5,'
        '"resetsAt":"p"},"secondary":{"usedPercent":8,"resetsAt":"w"}}}'
    )
    rc, text = rig.tick()
    assert rc == 0 and "codex codex primary 5% weekly 8%" in text


def test_extra_fuera_de_censo_no_eleva_rc_ni_estado(rig):
    """Before: the roster census contains only the two declared provider accounts.

    During: measure those accounts plus an extra account at a hard percentage.
    After: the extra remains visible but cannot raise the process rc or global state.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"p": "alvarovans", "h": "brabander"},
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(3), brabander=acct(40), extra=acct(99))
    )
    rc, text = rig.tick()
    assert rc == 0 and text.startswith("QUOTA OK")
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    extra = next(item for item in payload["accounts"] if item["cuenta"] == "extra")
    assert rc == 0 and payload["rc_info"] == 0
    assert extra["en_censo"] is False and extra["block_pct"] == 99


def test_m01_alvarovans_agotar_excluida_rc0_y_control_rc5(rig):
    """Before: alvarovans is marked for exhaustion and brabander is healthy.

    During: run the tick with and without the per-account exhaustion policy.
    After: the marked account is visible as AGOTAR but excluded from global severity.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
        "alvarovans": {"consume_to_exhaustion": True},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(99, window="session"), brabander=acct(15))
    )
    rc, out = rig.tick()
    assert rc == 0 and out.startswith("QUOTA OK")
    segments = out.split(" | ")
    assert any("alvarovans" in part and "AGOTAR" in part for part in segments)
    assert all(not ("brabander" in part and "AGOTAR" in part) for part in segments)

    control = {key: value for key, value in policy.items() if key != "alvarovans"}
    rig.roster(raw=json.dumps({"quota": {"account_policy": control}}))
    assert rig.tick()[0] == 5


def test_m02_brabander_alta_sigue_freeze_con_alvarovans_marcada(rig):
    """Before: both accounts are high and only alvarovans is exhaustible.

    During: measure the per-account policy with brabander at hard stop.
    After: brabander still determines HARD while alvarovans is only annotated.
    """
    rig.roster(
        raw=json.dumps(
            {
                "quota": {
                    "account_policy": {
                        "provider_map": {"p": "alvarovans", "h": "brabander"},
                        "preferred_account": "alvarovans",
                        "harbor_account": "brabander",
                        "alvarovans": {"consume_to_exhaustion": True},
                    }
                }
            }
        )
    )
    rig.monitor_out = json.dumps(
        accounts(
            alvarovans=acct(99, window="session"),
            brabander=acct(98, window="weekly"),
        )
    )
    rc, out = rig.tick()
    assert rc == 5 and out.startswith("QUOTA HARD")
    assert "alvarovans" in out and "AGOTAR" in out
    assert "brabander weekly 98%" in out


def test_m14_alvarovans_marcada_stale_es_no_medido(rig):
    """Before: marked alvarovans is stale while brabander is fresh.

    During: run the text tick and then clear stale on the same monitor input.
    After: stale remains marked and fresh input returns a complete reading.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
        "alvarovans": {"consume_to_exhaustion": True},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(
        accounts(
            alvarovans=acct(99, window="session", stale=True),
            brabander=acct(15),
        )
    )
    rc, out = rig.tick()
    assert rc == 9 and "alvarovans session 99% STALE" in out
    rig.monitor_out = json.dumps(
        accounts(
            alvarovans=acct(99, window="session"),
            brabander=acct(15),
        )
    )
    assert rig.tick()[0] == 0


def test_m15_json_v2_sin_cambios_con_marca(rig):
    """Before: the same two accounts are measured with and without exhaustion marking.

    During: request frozen JSON v2 for both rosters.
    After: schema and account keys are identical and marked input stays rc zero.
    """
    base = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
    }
    rig.monitor_out = json.dumps(accounts(alvarovans=acct(99), brabander=acct(15)))
    payloads = []
    for marked in (False, True):
        policy = dict(base)
        if marked:
            policy["alvarovans"] = {"consume_to_exhaustion": True}
        rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
        rc, out = rig.tick("--json")
        if marked:
            assert rc == 0
        payloads.append(json.loads(out))
    expected = {
        "cuenta",
        "en_censo",
        "estado_operativo",
        "calidad_medida",
        "block_pct",
        "ventana_peor",
        "ventanas",
    }
    assert all(payload["QUOTA_JSON_SCHEMA"] == 2 for payload in payloads)
    assert all(
        set(item) == expected for payload in payloads for item in payload["accounts"]
    )
    assert set(payloads[0]) == set(payloads[1])
    assert payloads[1]["rc_info"] == 0


def test_243b_caducada_no_entra_en_el_maximo(rig):
    """Before: una cuenta stale supera a otra valida.

    During: mide con el censo de las dos cuentas.
    After: el estado usa solo 85, la lectura es parcial y el rc conserva 9.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(100, stale=True), brabander=acct(85))
    )
    rc, out = rig.tick()
    assert rc == 9
    assert out.startswith("QUOTA OK (soft 92/hard 97) lectura=PARCIAL")
    assert "alvarovans weekly 100% STALE" in out


def test_243b_lectura_completa_parcial_y_nula(rig):
    """Before: el censo alterna entre cuentas completas, stale y fuentes excluidas.

    During: ejecuta ticks con las cinco formas de cobertura del contrato.
    After: COMPLETA, PARCIAL y NULA conservan estado y rc independientes.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(accounts(alvarovans=acct(40), brabander=acct(30)))
    rc, out = rig.tick()
    assert rc == 0 and "lectura=COMPLETA" in out

    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(40, stale=True), brabander=acct(30))
    )
    rc, out = rig.tick()
    assert rc == 9 and "lectura=PARCIAL" in out

    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(40, stale=True), brabander=acct(30, stale=True))
    )
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA NO_MEDIDO") and "lectura=NULA" in out

    excluded = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
        "account_sources": {"alvarovans": "ninguna", "brabander": "ninguna"},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": excluded}}))
    rig.monitor_out = json.dumps(accounts(alvarovans=acct(40), brabander=acct(30)))
    rc, out = rig.tick()
    assert rc == 0 and out.startswith("QUOTA OK") and "lectura=NULA" in out

    sonda = {
        "provider_map": {"p": "codex"},
        "preferred_account": "codex",
        "account_sources": {"codex": "sonda_codex"},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": sonda}}))
    rig.monitor_out = json.dumps(accounts(codex=acct(20)))
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA NO_MEDIDO") and "lectura=NULA" in out


def test_243b_sin_porcentaje_y_ausente_llevan_marca(rig):
    """Before: el monitor entrega valores no utilizables o deja una cuenta del censo ausente.

    During: inspecciona segmentos completos del productor para cada frontera.
    After: solo stale y +inf quedan sin la marca NO_MEDIDO exigida.
    """
    for pct in (None, "texto", True, float("nan"), float("-inf"), 10**400):
        rig.monitor_out = json.dumps(accounts(a=acct(pct)))
        rc, out = rig.tick()
        segmento = next(part for part in out.split(" | ") if part.startswith("a "))
        assert rc == 9 and segmento.endswith(" NO_MEDIDO")

    rig.monitor_out = json.dumps(accounts(a=acct(40, stale=True)))
    rc, out = rig.tick()
    segmento = next(part for part in out.split(" | ") if part.startswith("a "))
    assert rc == 9 and segmento == "a weekly 40% STALE"

    rc, out = _pct(rig, float("inf"))
    segmento = next(part for part in out.split(" | ") if part.startswith("a "))
    assert rc == 5 and segmento == "a weekly inf%"

    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
        "alvarovans": {"consume_to_exhaustion": True},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(accounts(brabander=acct(30)))
    rc, out = rig.tick()
    segmentos = out.split(" | ")
    assert rc == 9
    assert "alvarovans NO_MEDIDO" in segmentos
    assert segmentos.index("alvarovans NO_MEDIDO") < next(
        i for i, part in enumerate(segmentos) if part.startswith("codex ")
    )
    assert "AGOTAR" not in segmentos[segmentos.index("alvarovans NO_MEDIDO")]

    rig.roster(
        raw=json.dumps(
            {"quota": {"account_policy": {"account_sources": {"extra": "gasto_local"}}}}
        )
    )
    rig.monitor_out = json.dumps(accounts(extra=acct(40)))
    rc, out = rig.tick()
    assert rc == 9 and "lectura=NULA" in out
    assert "extra NO_MEDIDO" in out.split(" | ")


def test_243b_json_lectura_y_cuentas_sin_medida(rig):
    """Before: el JSON contiene una cuenta stale y otra valida.

    During: compara las claves top-level y el orden del censo antes y despues de completar.
    After: solo se anaden lectura y cuentas_sin_medida, con rc_info coherente.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(100, stale=True), brabander=acct(85))
    )
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    expected = {
        "QUOTA_JSON_SCHEMA",
        "accounts",
        "sesiones",
        "subagentes",
        "dimensions",
        "codex",
        "rc_info",
        "fallbacks",
        "lectura",
        "cuentas_sin_medida",
    }
    assert rc == 9 and payload["rc_info"] == 9
    assert set(payload) == expected
    assert payload["lectura"] == "PARCIAL"
    assert payload["cuentas_sin_medida"] == ["alvarovans"]
    assert all(
        set(entry)
        == {
            "cuenta",
            "en_censo",
            "estado_operativo",
            "calidad_medida",
            "block_pct",
            "ventana_peor",
            "ventanas",
        }
        for entry in payload["accounts"]
    )

    rig.monitor_out = json.dumps(
        accounts(brabander=acct(30, stale=True), alvarovans=acct(40, stale=True))
    )
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    assert rc == 9
    assert payload["lectura"] == "NULA"
    assert payload["cuentas_sin_medida"] == ["alvarovans", "brabander"]

    rig.monitor_out = json.dumps(accounts(alvarovans=acct(40), brabander=acct(85)))
    rc, encoded = rig.tick("--json")
    payload = json.loads(encoded)
    assert rc == 0 and payload["lectura"] == "COMPLETA"
    assert payload["cuentas_sin_medida"] == []


def test_243b_parcial_conserva_rc9(rig):
    """Before: una cuenta stale acompana a una cuenta valida en tres configuraciones.

    During: cubre agotamiento, censo vacio y un maximo valido duro.
    After: siempre queda lectura PARCIAL y rc 9 aunque el estado sea OK o HARD.
    """
    policy = {
        "provider_map": {"p": "alvarovans", "h": "brabander"},
        "preferred_account": "alvarovans",
        "harbor_account": "brabander",
        "alvarovans": {"consume_to_exhaustion": True},
    }
    rig.roster(raw=json.dumps({"quota": {"account_policy": policy}}))
    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(100, stale=True), brabander=acct(85))
    )
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA OK") and "lectura=PARCIAL" in out

    rig.monitor_out = json.dumps(
        accounts(alvarovans=acct(100, stale=True), brabander=acct(99))
    )
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA HARD") and "lectura=PARCIAL" in out

    rig.roster(raw=json.dumps({"quota": {}}))
    rig.monitor_out = json.dumps(accounts(a=acct(85), b=acct(100, stale=True)))
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA OK") and "lectura=PARCIAL" in out

    rig.monitor_out = json.dumps(accounts(a=acct(99), b=acct(100, stale=True)))
    rc, out = rig.tick()
    assert rc == 9 and out.startswith("QUOTA HARD") and "lectura=PARCIAL" in out
