#!/usr/bin/env python3
"""Dice si el cierre del vuelo esta en la ventana de P43 y que latidos sobran o faltan.

Before: la hoja del corte deja ``diseno/<carpeta>/corte/corte_sha.txt`` con los dos
    commits fijados, y ``close_pipeline.py`` guarda ``state.json`` de cada cierre.
During: solo lee: esos dos ficheros, el sello de la suite, las referencias de git y las
    tareas de T3. No guarda ningun estado propio.
After: devuelve la etapa y, por cada latido fuera de sitio, la llamada literal que lo
    arregla. Un programa no puede tocar las tareas de T3: la hace quien lee el aviso.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple


ESPACIADO_MIN = 30
ABIERTAS = ("ensayo", "suite", "espera")
PUBLICADO = "refs/remotes/origin/main"


class Ventana(NamedTuple):
    """Etapa del cierre, desde cuando y, si no se pudo medir, por que."""

    etapa: str
    desde: float = 0.0
    motivo: str = ""


Corre = Callable[[Path, list[str]], tuple[int | None, str]]


def corre_git(raiz: Path, orden: list[str]) -> tuple[int | None, str]:
    """Hace una lectura de git con tope de tiempo.

    Before: ``orden`` no escribe en el repositorio.
    During: captura la salida; git ausente o colgado no lanza.
    After: devuelve ``(rc, salida)``; ``None`` si no se pudo ejecutar.
    """
    try:
        hecho = subprocess.run(  # noqa: S603
            ["git", "-C", str(raiz), *orden],  # noqa: S607
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__
    return hecho.returncode, hecho.stdout.strip()


def _epoca(texto: object) -> float:
    """Pasa una fecha ISO con zona a segundos.

    Before: ``texto`` viene de ``state.json`` o del sello.
    During: exige la zona, para no comparar horas de dos relojes.
    After: devuelve los segundos o lanza ``ValueError``.
    """
    fecha = dt.datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    if fecha.tzinfo is None:
        raise ValueError(f"fecha sin zona: {texto}")
    return fecha.timestamp()


def _corte(flight_dir: Path) -> tuple[str, str, float] | None:
    """Lee el ultimo corte fijado.

    Before: cada hoja del corte escribe su ``corte_sha.txt`` al fijarlo.
    During: toma el mas reciente y exige dos sha de 40.
    After: devuelve ``(motor, destino, hora)``, ``None`` si no hay ninguno, o lanza
        ``ValueError`` si no se entiende.
    """
    ficheros = [
        (ruta.stat().st_mtime, ruta)
        for ruta in Path(flight_dir).glob("diseno/*/corte/corte_sha.txt")
    ]
    if not ficheros:
        return None
    hora, ruta = max(ficheros)
    shas = ruta.read_text(encoding="utf-8").split()
    if len(shas) != 2 or any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in shas):
        raise ValueError(f"corte ilegible: {ruta}")
    return shas[0], shas[1], hora


def _cierre(flight_dir: Path, motor: str) -> dict[str, Any] | None:
    """Busca el cierre de ese corte.

    Before: ``flight_dir`` es ``<destino>/.agent/runtime/flight/<vuelo>``.
    During: mira los ``state.json`` de los cierres de este vuelo.
    After: devuelve el mas nuevo de ese commit del motor, o ``None``.
    """
    flight = Path(flight_dir).absolute()
    raiz = flight.parents[1] / "pipeline_close"
    vistos = []
    for ruta in raiz.glob(f"{flight.name}-*/state.json"):
        estado = json.loads(ruta.read_text(encoding="utf-8"))
        if estado["sha_by_repo"]["motor"] == motor:
            vistos.append((_epoca(estado["created_at"]), estado))
    return max(vistos, key=lambda visto: visto[0])[1] if vistos else None


def _verde(estado: dict[str, Any], fase: str) -> bool:
    """Dice si una fase del cierre acabo en verde.

    Before: ``estado`` es un ``state.json``.
    During: mira solo el veredicto de la fase.
    After: devuelve falso tambien si la fase aun no ha corrido.
    """
    return (estado["phases"].get(fase) or {}).get("verdict") == "GREEN"


def _suite_roja(estado: dict[str, Any], motor: str) -> float | None:
    """Mira si la suite de este cierre acabo mal.

    Before: ``estado`` nombra el arbol donde corre la suite.
    During: lee su sello; solo cuenta una suite entera, de ese commit y posterior al
        ``run`` del cierre: el ensayo en paralelo es anterior.
    After: devuelve la hora en que acabo, o ``None`` si no hay roja.
    """
    ruta = Path(estado["motor_root"]) / ".agent/runtime/pytest-safe/last-run.json"
    if not ruta.is_file():
        return None
    sello = json.loads(ruta.read_text(encoding="utf-8"))
    if (
        sello.get("status") != "finished"
        or sello.get("level") != "all"
        or sello.get("exit_code") == 0
        or sello.get("tested_commit_sha") != motor
        or _epoca(sello["started_at"]) < _epoca(estado["created_at"])
    ):
        return None
    return _epoca(sello["finished_at"])


def _publicado(raiz: Path, sha: str, corre: Corre) -> bool:
    """Dice si un commit del corte ya esta en GitHub.

    Before: git mueve ``refs/remotes/origin/main`` al publicar.
    During: mira si el commit esta dentro de esa referencia, sin fetch.
    After: devuelve si lo esta, o lanza ``ValueError`` si no se puede comparar.
    """
    rc, _ = corre(raiz, ["merge-base", "--is-ancestor", sha, PUBLICADO])
    if rc not in (0, 1):
        raise ValueError(f"no se compara {sha[:12]} con {PUBLICADO} en {raiz}")
    return rc == 0


def mira(flight_dir: Path, motor_root: Path, corre: Corre = corre_git) -> Ventana:
    """Dice en que etapa de la ventana de P43 esta el vuelo.

    Before: ``motor_root`` es el motor del vuelo o el arbol donde se cierra.
    During: la ventana existe mientras el motor siga en el corte y falte publicar
        alguno de los dos commits. Dentro, manda ``state.json``.
    After: ``ensayo``, ``suite`` o ``espera`` (abierta); ``roja`` o ``cerrada``; o
        ``no-medida`` con su motivo, que se trata como cerrada.
    """
    try:
        corte = _corte(flight_dir)
        if corte is None:
            return Ventana("cerrada")
        motor, destino, hora = corte
        rc, cabeza = corre(motor_root, ["rev-parse", "HEAD"])
        if rc != 0:
            raise ValueError(f"no se lee HEAD de {motor_root}")
        estado = _cierre(flight_dir, motor)
        cambio = _epoca(estado["updated_at"]) if estado else 0.0
        if cabeza != motor:
            return Ventana("cerrada", cambio)
        commits = ((motor_root, motor), (flight_dir, destino))
        if all([_publicado(raiz, sha, corre) for raiz, sha in commits]):
            return Ventana("cerrada", cambio)
        if estado is None:
            return Ventana("ensayo", hora)
        # Otro corte con el mismo motor: lo verde del cierre viejo no vale.
        if (
            _verde(estado, "S")
            and _verde(estado, "PP")
            and estado["sha_by_repo"].get("destino") == destino
        ):
            return Ventana("espera", cambio)
        roja = _suite_roja(estado, motor)
        if roja is not None:
            return Ventana("roja", roja)
        return Ventana("suite", _epoca(estado["created_at"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return Ventana("no-medida", 0.0, f"{type(exc).__name__}: {exc}")


def cadencia(etapa: str, rol: str, habitual: int) -> int | None:
    """Dice cada cuantos minutos toca el latido de un puesto.

    Before: ``habitual`` es la cadencia que trae su fichero de latido.
    During: aplica P43; con la ventana cerrada, o sin medir, no cambia nada.
    After: devuelve los minutos, o ``None`` si toca tenerlo en pausa.
    """
    if etapa not in ABIERTAS:
        return habitual
    if etapa == "espera" or rol != "coordinadora":
        return None
    return max(habitual, ESPACIADO_MIN)


def es_latido(texto: str, vuelo: str) -> bool:
    """Dice si una tarea es un latido de este vuelo.

    Before: ``texto`` es el de la tarea y ``vuelo``, el nombre de la carpeta del vuelo.
    During: pide la palabra latido y el nombre entero: ``vuelo-1`` no sale en ``vuelo-12``.
    After: devuelve falso para una tarea que solo menciona el vuelo.
    """
    entero = rf"(?<![\w-]){re.escape(vuelo)}(?![\w-])"
    return "latido" in texto.lower() and re.search(entero, texto) is not None


def tareas(db: Path) -> list[dict[str, Any]]:
    """Lee las tareas de intervalo, tambien las que estan en pausa.

    Before: ``db`` es la base de T3.
    During: consulta en solo lectura y salta los planes que no son de intervalo.
    After: devuelve las tareas, la ultima creada al final; lanza ``sqlite3.Error``.
    """
    conexion = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    try:
        filas = conexion.execute(
            "SELECT task_id,thread_id,prompt,enabled,schedule_json"
            " FROM scheduled_tasks ORDER BY rowid"
        ).fetchall()
    finally:
        conexion.close()
    halladas = []
    for task_id, hilo, texto, encendida, plan in filas:
        try:
            datos = json.loads(plan)
        except (TypeError, ValueError):
            continue
        if isinstance(datos, dict) and datos.get("type") == "interval":
            halladas.append(
                {
                    "id": task_id,
                    "hilo": hilo,
                    "texto": str(texto),
                    "encendida": bool(encendida),
                }
            )
    return halladas


def orden(task_id: str, minutos: int | None) -> str:
    """Escribe la llamada literal que pone un latido en su sitio.

    Before: ``task_id`` es el de T3.
    During: sin minutos, pausa sin borrar; con ellos, enciende con ese intervalo; con 0,
        enciende con el que ya tenia.
    After: devuelve el nombre de la herramienta y sus argumentos en JSON.
    """
    datos: dict[str, Any] = {"scheduledTaskId": task_id, "enabled": minutos is not None}
    if minutos:
        datos["schedule"] = {"type": "interval", "everyMs": minutos * 60000}
    return f"schedule_task {json.dumps(datos)}"


def base_t3() -> Path:
    """Dice donde esta la base de T3.

    Before: ``T3_STATE_DB`` puede sustituir a la de la maquina.
    During: no comprueba que exista.
    After: devuelve la ruta.
    """
    valor = os.environ.get("T3_STATE_DB")
    return Path(valor) if valor else Path.home() / ".t3/userdata/statev2.sqlite"


def en_pausa(flight_dir: Path, db: Path) -> list[str]:
    """Nombra los latidos de los dos puestos activos que no estan encendidos.

    Before: la ventana esta cerrada y el roster dice quien ocupa cada puesto.
    During: por puesto, busca su latido encendido; si no hay, el ultimo en pausa.
    After: una linea por latido, con su dueno y la llamada que lo reactiva.
    """
    activos = json.loads(
        (Path(flight_dir) / "flight_roster.json").read_text(encoding="utf-8")
    )["active_roles"]
    puestos = {
        "coordinadora": activos.get("orquestador", activos.get("coordinadora")),
        "supervisora": activos["supervisor"],
    }
    todas = tareas(db)
    lineas = []
    for rol, puesto in puestos.items():
        codigo = puesto["session_code"]
        suyas = [
            tarea
            for tarea in todas
            if tarea["hilo"] == puesto["threadId"]
            and tarea["texto"].startswith(f"Latido de {codigo}, {rol} ")
        ]
        if any(tarea["encendida"] for tarea in suyas):
            continue
        lineas.append(
            f"AVISO latido-en-pausa {codigo} ({rol}): "
            + (
                f"reactivalo con {orden(suyas[-1]['id'], 0)}"
                if suyas
                else "no tiene ninguno; crealo con tick_latido.py --programar"
            )
        )
    return lineas


def tras_cierre(project_root: Path, pipeline_id: str) -> list[str]:
    """Avisa, al acabar un cierre de vuelo, de los latidos que siguen en pausa.

    Before: el cierre ha llegado a CERRADO; con todos en pausa no hay tick que lo diga.
    During: halla la carpeta del vuelo por el nombre del cierre y no lanza nunca.
    After: devuelve las lineas; vacio si no es un vuelo o esta todo encendido.
    """
    try:
        raiz = Path(project_root) / ".agent" / "runtime" / "flight"
        for roster in raiz.glob("*/flight_roster.json"):
            if pipeline_id.startswith(f"{roster.parent.name}-"):
                return en_pausa(roster.parent, base_t3())
        return []
    except Exception as exc:
        return [f"NO_MEDIDO latido-en-pausa: {type(exc).__name__}: {exc}"]


def main(argv: list[str] | None = None) -> int:
    """Dice la etapa a mano, sin esperar al tick.

    Before: ``argv`` da la carpeta del vuelo y, si no es el propio, el motor.
    During: mide la ventana y, si esta cerrada, los latidos en pausa.
    After: imprime y devuelve 0; 1 si queda alguno en pausa; 2 si no se pudo medir.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flight-dir", type=Path, required=True)
    parser.add_argument(
        "--motor-root", type=Path, default=Path(__file__).resolve().parents[2]
    )
    args = parser.parse_args(argv)
    ventana = mira(args.flight_dir, args.motor_root)
    print(f"P43 {ventana.etapa} {ventana.motivo}".rstrip())
    if ventana.etapa == "no-medida":
        return 2
    if ventana.etapa in ABIERTAS:
        for rol in ("coordinadora", "supervisora"):
            minutos = cadencia(ventana.etapa, rol, ESPACIADO_MIN)
            print(f"{rol}: {'en pausa' if minutos is None else f'cada {minutos} min'}")
        return 0
    try:
        lineas = en_pausa(args.flight_dir, base_t3())
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f"NO_MEDIDO latido-en-pausa: {type(exc).__name__}: {exc}")
        return 2
    print("\n".join(lineas) or "latidos encendidos")
    return 1 if lineas else 0


if __name__ == "__main__":
    sys.exit(main())
