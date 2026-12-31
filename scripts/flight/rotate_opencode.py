"""Cada semana, la base de opencode se cambia por una nueva y la vieja va a D:.

Before: ``--base`` es la base viva de opencode y ``--archive-root`` la raiz de D:.
During: en seco por defecto. Con ``--apply``, si ninguna conversacion esta en marcha,
    aparta la base, vacia sus credenciales, apunta el gasto, la copia y la relee.
After: borra la de C: solo si la copia de D: coincide. Nada de D: se borra aqui: eso
    es de ``rotate_archive.py``. rc 0, bien o espera; 1, mirar; 4, falta algo.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
from scripts.flight import p7_common, retire_worktree  # noqa: E402


CLASE = "opencode"
LIBRO = "opencode.jsonl"
FILAS = 2000
HUELLAS = "HUELLAS.json"
GASTO = "gasto_anterior.db"
APARTADA = "rotada_"
DIAS = 7
DIAS_GASTO = 62
QUIETA_MIN = 30
LIBRE_GB = 20
TERMINADO = {"completed", "interrupted", "failed", "cancelled", "rolled_back"}
CON_CLAVES = (
    "account_state",
    "account",
    "control_account",
    "credential",
    "session_share",
)
CAMPOS = "id, model, tokens_input, tokens_cache_read, tokens_output, tokens_reasoning, time_created"


class EsperaError(Exception):
    """Before: la pasada encontro una condicion transitoria o protectora.

    During: conserva el motivo para que ``main`` lo registre como espera.
    After: el llamador puede reintentar sin tratarlo como un fallo destructivo.
    """


def abre(base: Path) -> sqlite3.Connection:
    """Before: ``base`` apunta a una base existente que solo se debe leer.

    During: abre SQLite en modo de solo lectura con un tiempo de espera acotado.
    After: devuelve la conexion; el llamador debe cerrarla.
    """
    return sqlite3.connect(f"{base.resolve().as_uri()}?mode=ro", uri=True, timeout=5)


def turno_vivo(t3: Path) -> str | None:
    """Before: ``t3`` contiene las proyecciones de hilos y turnos de T3.

    During: busca hilos de opencode cuyo ultimo turno no tiene estado terminal.
    After: devuelve el identificador que protege la pasada, o ``None`` si todos terminaron.
    """
    pre = "orchestration_v2_projection_"
    con = abre(t3)
    try:
        if not con.execute(f"SELECT 1 FROM {pre}threads LIMIT 1").fetchone():  # noqa: S608
            raise OSError("la base de T3 no tiene conversaciones: no es la buena")
        filas = con.execute(
            f"SELECT r.thread_id, r.status, max(r.ordinal) FROM {pre}runs r "  # noqa: S608
            f"JOIN {pre}threads t ON t.thread_id = r.thread_id "
            "WHERE t.deleted_at IS NULL AND t.provider_instance_id LIKE 'opencode%' "
            "GROUP BY r.thread_id"
        ).fetchall()
    finally:
        con.close()
    return next((h for h, estado, _ in filas if estado not in TERMINADO), None)


def toca(base: Path, ahora: float) -> str | None:
    """Before: ``base`` existe y contiene la tabla ``session``.

    During: mide la antiguedad de la conversacion mas vieja y la quietud de la base.
    After: devuelve el motivo para no rotar, ``None`` si toca, o eleva espera si esta activa.
    """
    con = abre(base)
    try:
        vieja, ultima = con.execute(
            "SELECT min(time_created), max(time_updated) FROM session"
        ).fetchone()
    finally:
        con.close()
    if vieja is None or ahora - vieja / 1000 < DIAS * 86400:
        return "la base tiene menos de una semana"
    if ahora - ultima / 1000 < QUIETA_MIN * 60:
        raise EsperaError("hay una conversacion de opencode de hace un momento")
    return None


def aparta(base: Path, sello: str) -> Path:
    """Before: ``base`` esta lista para retirarse y ``sello`` identifica la pasada UTC.

    During: cierra auxiliares, crea la carpeta de corte y renombra la base en un solo paso.
    After: devuelve la carpeta apartada o eleva ``EsperaError`` si la base sigue abierta.
    """
    con = sqlite3.connect(base, timeout=0, isolation_level=None)
    try:
        con.execute("PRAGMA journal_mode=DELETE").fetchone()
    except sqlite3.OperationalError as exc:
        raise EsperaError(f"otro programa tiene abierta la base ({exc})") from exc
    finally:
        con.close()
    if any(base.with_name(base.name + s).exists() for s in ("-wal", "-journal")):
        raise EsperaError("la base sigue teniendo auxiliares: la ha abierto otro")
    carpeta = base.parent / f"{APARTADA}{sello}"
    carpeta.mkdir()
    try:
        os.rename(base, carpeta / base.name)
    except OSError as exc:
        carpeta.rmdir()
        raise EsperaError(f"otro programa tiene abierta la base ({exc})") from exc
    return carpeta


def limpia_y_apunta(db: Path, gasto: Path, ahora: float) -> int:
    """Before: ``db`` es una copia apartada y ``gasto`` es el destino temporal del gasto.

    During: vacia las tablas con claves, compacta la base y guarda los numeros del gasto.
    After: devuelve cuantas filas de claves vacio, sin leer sus valores.
    """
    vaciadas = 0
    con = sqlite3.connect(db, timeout=5, isolation_level=None)
    try:
        hay = {
            n
            for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for tabla in CON_CLAVES:
            if tabla in hay:
                vaciadas += con.execute(f'DELETE FROM "{tabla}"').rowcount  # noqa: S608
        # VACUUM elimina tambien restos de paginas ya libres antes de copiar.
        con.execute("VACUUM")
        con.execute("ATTACH ? AS g", (str(gasto),))
        con.execute(
            "CREATE TABLE IF NOT EXISTS g.session (id TEXT PRIMARY KEY, model TEXT, "
            "tokens_input INTEGER, tokens_cache_read INTEGER, tokens_output INTEGER, "
            "tokens_reasoning INTEGER, time_created INTEGER)"
        )
        desde = int((ahora - DIAS_GASTO * 86400) * 1000)
        con.execute(
            f"INSERT OR REPLACE INTO g.session SELECT {CAMPOS} FROM main.session "  # noqa: S608
            "WHERE time_created >= ?",
            (desde,),
        )
        con.execute("DELETE FROM g.session WHERE time_created < ?", (desde,))
    finally:
        con.close()
    return vaciadas


def copia(origen: Path, destino: Path) -> list:
    """Before: ``origen`` es el fichero que se copiara y ``destino`` aun no existe.

    During: copia por bloques, fuerza los bytes al disco y calcula su SHA-256.
    After: devuelve ``[huella, bytes]`` de los bytes copiados.
    """
    h, n = hashlib.sha256(), 0
    with origen.open("rb") as f, destino.open("wb") as o:
        while trozo := f.read(8 << 20):
            h.update(trozo)
            n += len(trozo)
            o.write(trozo)
        o.flush()
        os.fsync(o.fileno())
    return [h.hexdigest(), n]


def termina(carpeta: Path, clase: Path, gasto: Path, ahora: float) -> dict:
    """Before: ``carpeta`` contiene una base apartada que puede tener una pasada incompleta.

    During: limpia, apunta, copia, sella y relee la copia antes de borrar la base de C:.
    After: devuelve la fila de la copia o deja la base intacta si algo no coincide.
    """
    db = carpeta / "opencode.db"
    sello = carpeta.name.removeprefix(APARTADA)
    final = clase / sello
    tmp = clase / f"{sello}.tmp"
    vaciadas = 0
    if not final.exists():
        vaciadas = limpia_y_apunta(db, gasto, ahora)
        if shutil.disk_usage(clase).free < db.stat().st_size + LIBRE_GB * 10**9:
            raise OSError("no cabe en D:")
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir()
        dato = copia(db, tmp / db.name)
        (tmp / HUELLAS).write_text(
            json.dumps({db.name: dato}, indent=1), encoding="utf-8"
        )
        os.rename(tmp, final)
    dato = json.loads((final / HUELLAS).read_text(encoding="utf-8"))[db.name]
    for f in (final / db.name, db):
        if [p7_common.sha256_file(f), f.stat().st_size] != dato:
            raise ValueError(f"{f} no coincide con {final / HUELLAS}: no se borra nada")
    db.unlink()
    carpeta.rmdir()
    return {
        "copia": sello,
        "bytes": dato[1],
        "sha256": dato[0],
        "claves_vaciadas": vaciadas,
    }


def a_medias(datos: Path, aplica: bool) -> list[Path]:
    """Before: ``datos`` es la carpeta de la base viva y puede contener cortes de pasadas.

    During: selecciona solo carpetas ``rotada_<UTC>`` con base, y quita las vacias al aplicar.
    After: devuelve las carpetas apartadas que faltan por llevar a D:.
    """
    salen = []
    for p in sorted(datos.glob(f"{APARTADA}*")):
        if not re.fullmatch(APARTADA + r"\d{8}T\d{6}Z", p.name) or not p.is_dir():
            continue
        if (p / "opencode.db").is_file():
            salen.append(p)
        elif any(p.iterdir()):
            raise ValueError(f"{p}: no tiene opencode.db y no esta vacia: mirala")
        elif aplica:
            p.rmdir()
    return salen


def pasada(args: argparse.Namespace, ahora: float) -> dict:  # noqa: C901
    """Before: ``args`` contiene rutas temporales o productivas y el modo de la pasada.

    During: termina cortes, mira primero la edad y despues las guardas antes de cambiar la base.
    After: devuelve el resultado de una pasada completa, una espera o una simulacion.
    """
    raiz, base = args.archive_root, args.base
    medias = a_medias(base.parent, args.apply)
    if not medias and base.is_file():  # noqa: SIM102
        if motivo := toca(base, ahora):
            return {"hecho": motivo}
    if motivo := retire_worktree.must_wait(
        raiz, MOTOR_ROOT, args.flights_root, first=False
    ):
        raise EsperaError(motivo)
    if not medias:
        if not base.is_file():
            return {"hecho": "no hay base: opencode no se ha usado"}
        if hilo := turno_vivo(args.t3_db):
            raise EsperaError(f"opencode esta trabajando en T3 ({hilo})")
        if shutil.disk_usage(raiz).free < base.stat().st_size + LIBRE_GB * 10**9:
            raise OSError("no cabe en D:")
        if shutil.disk_usage(base.parent).free < 2 * base.stat().st_size:
            raise OSError("no cabe en C: para compactarla")
    if not args.apply:
        return {"hecho": f"cambiaria la base ({len(medias)} a medias)"}
    clase = raiz / CLASE
    clase.mkdir(exist_ok=True)
    llave = clase / ".p7.lock"
    try:
        p7_common.acquire_lock(llave, pid=os.getpid(), cwd=os.getcwd())
    except p7_common.ArchiveError as exc:
        raise EsperaError(str(exc)) from exc
    try:
        if not medias:
            sello = dt.datetime.fromtimestamp(ahora, dt.timezone.utc).strftime(
                "%Y%m%dT%H%M%SZ"
            )
            medias = [aparta(base, sello)]
        hechas = [termina(c, clase, base.parent / GASTO, ahora) for c in medias]
    finally:
        p7_common.release_lock(llave)
    return {"hecho": "base cambiada", "copias": hechas}


def main(argv: list[str] | None = None) -> int:
    """Before: ``argv`` contiene las rutas acotadas y el modo de ejecucion solicitado.

    During: ejecuta una pasada, registra el resultado y captura esperas o fallos conocidos.
    After: imprime una fila JSON y devuelve rc 0, 1 o 4 segun el resultado.
    """
    ap = argparse.ArgumentParser(description=__doc__)
    casa = Path.home()
    ap.add_argument(
        "--base", type=Path, default=casa / ".local/share/opencode/opencode.db"
    )
    ap.add_argument("--t3-db", type=Path, default=casa / ".t3/userdata/statev2.sqlite")
    ap.add_argument("--archive-root", type=Path, required=True)
    ap.add_argument("--flights-root", type=Path, required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if not args.archive_root.is_dir():
        print(f"PARA: no esta {args.archive_root}: ¿disco sin conectar?")
        return 4
    ahora = time.time()
    fila = {
        "ts": dt.datetime.fromtimestamp(ahora, dt.timezone.utc).isoformat(),
        "aplicado": args.apply,
        "rc": 0,
    }
    try:
        fila.update(pasada(args, ahora))
    except EsperaError as exc:
        fila.update(aplicado=False, corte=str(exc))
    except ValueError as exc:
        fila.update(rc=1, error=str(exc))
    except (
        OSError,
        sqlite3.Error,
        p7_common.ArchiveError,
        retire_worktree.RetirementError,
    ) as exc:
        fila.update(rc=4, error=f"{type(exc).__name__}: {exc}")
    if args.apply:
        libro = args.archive_root / LIBRO
        viejas = (
            libro.read_text(encoding="utf-8").splitlines() if libro.exists() else []
        )
        nuevas = [*viejas, json.dumps(fila, ensure_ascii=False)][-FILAS:]
        tmp = libro.with_suffix(".tmp")
        tmp.write_text("\n".join(nuevas) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, libro)
    print(json.dumps(fila, ensure_ascii=False, indent=1))
    return fila["rc"]


if __name__ == "__main__":
    raise SystemExit(main())
