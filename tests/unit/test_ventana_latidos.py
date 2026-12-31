"""Prueba la ventana de P43: que etapa es, que latidos tocan y quien avisa al cerrar."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
VUELO = "vuelo-j"


def _carga(nombre: str):
    """Before: el guion existe. During: lo carga por ruta. After: devuelve el modulo."""
    ruta = ROOT / "scripts" / "flight" / f"{nombre}.py"
    spec = importlib.util.spec_from_file_location(f"{nombre}_236d", ruta)
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


ventana = _carga("ventana_latidos")


class Cierre:
    """Motor y destino de verdad, con lo publicado un commit por detras del corte."""

    def __init__(self, root: Path) -> None:
        """Before: root esta vacio. During: crea los dos repositorios y el roster. After: nada fijado."""
        self.motor, self.destino = root / "motor", root / "destino"
        self.shas = {}
        for repo in (self.motor, self.destino):
            repo.mkdir(parents=True)
            self.git(repo, "init", "-q", "-b", "main")
            self.commit(repo)
            self.publica(repo)
            self.shas[repo] = self.commit(repo)
        self.flight = self.destino / ".agent/runtime/flight" / VUELO
        self.corte = self.flight / "diseno/tr1/corte/corte_sha.txt"
        self.corte.parent.mkdir(parents=True)
        self.estado = (
            self.destino / f".agent/runtime/pipeline_close/{VUELO}-a/state.json"
        )
        self.sello = self.motor / ".agent/runtime/pytest-safe/last-run.json"
        activos = {
            "orquestador": {"threadId": "h1", "session_code": "CO-2"},
            "supervisor": {"threadId": "h2", "session_code": "CO-1"},
        }
        (self.flight / "flight_roster.json").write_text(
            json.dumps({"active_roles": activos}), encoding="utf-8"
        )
        self.db = root / "t3.sqlite"
        with sqlite3.connect(self.db) as conexion:
            conexion.execute(
                "CREATE TABLE scheduled_tasks (task_id TEXT, thread_id TEXT,"
                " prompt TEXT, enabled INTEGER, schedule_json TEXT)"
            )
        conexion.close()

    @staticmethod
    def git(repo: Path, *orden: str) -> str:
        """Before: repo existe. During: corre git sin la configuracion ajena. After: su salida."""
        limpio = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        base = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        return subprocess.run(
            [*base, *orden], check=True, capture_output=True, text=True, env=limpio
        ).stdout.strip()

    def commit(self, repo: Path) -> str:
        """Before: repo iniciado. During: anade un commit vacio. After: su sha."""
        self.git(repo, "commit", "-q", "--allow-empty", "--no-verify", "-m", "x")
        return self.git(repo, "rev-parse", "HEAD")

    def publica(self, repo: Path) -> None:
        """Before: hay un commit. During: mueve la referencia, como hace git push. After: publicado."""
        self.git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def fija(self) -> None:
        """Before: los dos arboles en el corte. During: escribe lo que la hoja. After: hay corte."""
        self.corte.write_text(
            f"{self.shas[self.motor]} {self.shas[self.destino]}\n", encoding="utf-8"
        )

    def cierra(self, **fases: str) -> None:
        """Before: hay corte. During: escribe el state.json. After: esas fases, con su color."""
        self.estado.parent.mkdir(parents=True, exist_ok=True)
        datos = {
            "created_at": "2026-12-31T06:00:00+00:00",
            "updated_at": "2026-12-31T08:00:00+00:00",
            "motor_root": str(self.motor),
            "sha_by_repo": {
                "motor": self.shas[self.motor],
                "destino": self.shas[self.destino],
            },
            "phases": {fase: {"verdict": color} for fase, color in fases.items()},
        }
        self.estado.write_text(json.dumps(datos), encoding="utf-8")

    def sella(self, **cambios: object) -> None:
        """Before: hay state.json. During: escribe el sello de una suite roja. After: con los cambios."""
        self.sello.parent.mkdir(parents=True, exist_ok=True)
        datos = {
            "status": "finished",
            "level": "all",
            "exit_code": 1,
            "tested_commit_sha": self.shas[self.motor],
            "started_at": "2026-12-31T06:05:00+00:00",
            "finished_at": "2026-12-31T07:30:00+00:00",
            **cambios,
        }
        self.sello.write_text(json.dumps(datos), encoding="utf-8")

    def tarea(self, hilo: str, puesto: str, encendida: int) -> None:
        """Before: base creada. During: anade un latido. After: con id ``t-<hilo>``."""
        with sqlite3.connect(self.db) as conexion:
            conexion.execute(
                "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
                (
                    f"t-{hilo}",
                    hilo,
                    f"Latido de {puesto} del vuelo {VUELO}.",
                    encendida,
                    '{"type":"interval","everyMs":1800000}',
                ),
            )
        conexion.close()

    def etapa(self) -> str:
        """Before: el mundo esta puesto. During: mide. After: devuelve la etapa."""
        return ventana.mira(self.flight, self.motor).etapa


def test_236d_un_cierre_entero_paso_a_paso(tmp_path) -> None:
    """Before: nada fijado. During: recorre un cierre bueno. After: cada paso da su etapa."""
    mundo = Cierre(tmp_path)
    assert mundo.etapa() == "cerrada"
    mundo.fija()
    assert mundo.etapa() == "ensayo"
    mundo.cierra(PS="GREEN", S="FAIL")
    assert mundo.etapa() == "suite"
    mundo.sella(status="started", exit_code=None)
    assert mundo.etapa() == "suite"
    mundo.sella(exit_code=0)
    assert mundo.etapa() == "suite"
    mundo.cierra(PS="GREEN", S="GREEN")
    assert mundo.etapa() == "suite"
    mundo.cierra(PS="GREEN", S="GREEN", PP="GREEN", P="FAIL")
    assert mundo.etapa() == "espera"
    fijado = mundo.shas[mundo.destino]
    mundo.shas[mundo.destino] = mundo.commit(mundo.destino)
    mundo.fija()
    assert mundo.etapa() == "suite"
    mundo.shas[mundo.destino] = fijado
    mundo.fija()
    assert mundo.etapa() == "espera"
    mundo.publica(mundo.motor)
    assert mundo.etapa() == "espera"
    mundo.publica(mundo.destino)
    medida = ventana.mira(mundo.flight, mundo.motor)
    assert medida == ("cerrada", 1798704000.0, "")
    mundo.commit(mundo.destino)
    assert mundo.etapa() == "cerrada"


def test_236d_la_suite_roja_cierra_la_ventana(tmp_path) -> None:
    """Before: suite en marcha. During: acaba roja y luego se arregla el motor. After: roja y cerrada."""
    mundo = Cierre(tmp_path)
    mundo.fija()
    mundo.cierra(S="FAIL")
    mundo.sella()
    assert ventana.mira(mundo.flight, mundo.motor) == ("roja", 1798702200.0, "")
    mundo.commit(mundo.motor)
    assert mundo.etapa() == "cerrada"


@pytest.mark.parametrize(
    "cambio",
    [
        {"level": "unit"},
        {"tested_commit_sha": "0" * 40},
        {"started_at": "2026-12-31T05:00:00+00:00"},
    ],
    ids=["una-tanda", "otro-commit", "el-ensayo-de-antes"],
)
def test_236d_otra_roja_no_es_la_de_la_suite(tmp_path, cambio) -> None:
    """Before: suite en marcha. During: el sello rojo es de otra corrida. After: sigue abierta."""
    mundo = Cierre(tmp_path)
    mundo.fija()
    mundo.cierra(S="FAIL")
    mundo.sella(**cambio)
    assert mundo.etapa() == "suite"


def test_236d_manda_el_ultimo_corte(tmp_path) -> None:
    """Before: un corte viejo y otro nuevo. During: mide. After: manda la fecha, no el nombre."""
    mundo = Cierre(tmp_path)
    mundo.fija()
    viejo = mundo.flight / "diseno/tr9/corte/corte_sha.txt"
    viejo.parent.mkdir(parents=True)
    viejo.write_text(f"{'1' * 40} {'2' * 40}\n", encoding="utf-8")
    os.utime(viejo, (1, 1))
    assert mundo.etapa() == "ensayo"


@pytest.mark.parametrize("caso", ["corte", "estado", "sin-origin", "sin-git"])
def test_236d_si_no_se_puede_medir_lo_dice(tmp_path, caso) -> None:
    """Before: un corte fijado. During: rompe una fuente. After: no-medida, con motivo."""
    mundo = Cierre(tmp_path)
    mundo.fija()
    motor = mundo.motor
    if caso == "corte":
        mundo.corte.write_text("a medias", encoding="utf-8")
    elif caso == "estado":
        mundo.cierra(S="FAIL")
        mundo.estado.write_text("{", encoding="utf-8")
    elif caso == "sin-origin":
        mundo.git(mundo.destino, "update-ref", "-d", "refs/remotes/origin/main")
    else:
        motor = tmp_path / "no-existe"
    medida = ventana.mira(mundo.flight, motor)
    assert medida.etapa == "no-medida"
    assert medida.motivo


@pytest.mark.parametrize(
    "etapa,coordinadora,supervisora",
    [
        ("cerrada", 15, 20),
        ("roja", 15, 20),
        ("no-medida", 15, 20),
        ("ensayo", 30, None),
        ("suite", 30, None),
        ("espera", None, None),
    ],
)
def test_236d_que_toca_en_cada_etapa(etapa, coordinadora, supervisora) -> None:
    """Before: cadencias de 15 y 20. During: aplica P43. After: lo que manda la norma."""
    assert ventana.cadencia(etapa, "coordinadora", 15) == coordinadora
    assert ventana.cadencia(etapa, "supervisora", 20) == supervisora


def test_236d_al_acabar_el_cierre_nombra_los_que_siguen_en_pausa(
    tmp_path, monkeypatch, capsys
) -> None:
    """Before: los dos en pausa y ningun tick vivo. During: acaba el cierre. After: dos avisos con su orden; encendidos, calla."""
    mundo = Cierre(tmp_path)
    monkeypatch.setenv("T3_STATE_DB", str(mundo.db))
    mundo.tarea("h1", "CO-2, coordinadora", 0)
    mundo.tarea("h2", "CO-1, supervisora", 0)
    cierre = _carga("close_pipeline")
    hecho = cierre.PipelineResult(0, mundo.estado, {})
    monkeypatch.setattr(cierre, "resume_pipeline", lambda **_: hecho)
    orden = ["--project-root", str(mundo.destino), "--motor-root", str(mundo.motor)]
    orden += ["--pipeline", f"{VUELO}-a"]

    assert cierre.main([*orden, "--cierre-vuelo", "resume"]) == 0
    avisos = capsys.readouterr().err.splitlines()
    assert [linea.split(":")[0] for linea in avisos] == [
        "AVISO latido-en-pausa CO-2 (coordinadora)",
        "AVISO latido-en-pausa CO-1 (supervisora)",
    ]
    assert 'schedule_task {"scheduledTaskId": "t-h1", "enabled": true}' in avisos[0]

    assert cierre.main([*orden, "resume"]) == 0
    assert capsys.readouterr().err == ""

    for rc, estado in ((1, "BLOCKED"), (cierre.SUITE_RUNNING_RC, "S_RUNNING")):
        hecho = cierre.PipelineResult(rc, mundo.estado, {"current_phase": "S"})
        assert cierre.main([*orden, "--cierre-vuelo", "resume"]) == rc
        parado = capsys.readouterr().err
        assert f"RESUME {estado}" in parado
        assert "latido-en-pausa" not in parado
    hecho = cierre.PipelineResult(0, mundo.estado, {})

    with sqlite3.connect(mundo.db) as conexion:
        conexion.execute("UPDATE scheduled_tasks SET enabled=1")
    conexion.close()
    assert cierre.main([*orden, "--cierre-vuelo", "resume"]) == 0
    assert capsys.readouterr().err == ""

    with sqlite3.connect(mundo.db) as conexion:
        conexion.execute("DELETE FROM scheduled_tasks WHERE thread_id='h2'")
    conexion.close()
    assert cierre.main([*orden, "--cierre-vuelo", "resume"]) == 0
    assert "CO-1 (supervisora): no tiene ninguno" in capsys.readouterr().err

    monkeypatch.setenv("T3_STATE_DB", str(tmp_path / "no.sqlite"))
    assert cierre.main([*orden, "--cierre-vuelo", "resume"]) == 0
    assert "NO_MEDIDO latido-en-pausa" in capsys.readouterr().err


def test_236d_a_mano_dice_la_etapa_y_lo_que_toca(tmp_path, monkeypatch, capsys) -> None:
    """Before: corte fijado y luego publicado. During: corre el guion. After: rc 0 dentro; 1 si queda uno en pausa."""
    mundo = Cierre(tmp_path)
    monkeypatch.setenv("T3_STATE_DB", str(mundo.db))
    mundo.tarea("h1", "CO-2, coordinadora", 1)
    mundo.tarea("h2", "CO-1, supervisora", 0)
    mundo.fija()
    orden = ["--flight-dir", str(mundo.flight), "--motor-root", str(mundo.motor)]
    assert ventana.main(orden) == 0
    assert capsys.readouterr().out.splitlines() == [
        "P43 ensayo",
        "coordinadora: cada 30 min",
        "supervisora: en pausa",
    ]
    mundo.publica(mundo.motor)
    mundo.publica(mundo.destino)
    assert ventana.main(orden) == 1
    salida = capsys.readouterr().out
    assert "latido-en-pausa CO-1" in salida
    assert "CO-2" not in salida
