"""Rota D:/flight_archive con una sola tabla: borra lo caducado, avisa de lo demas.

Before: ``--archive-root`` es la raiz montada y la tabla dice cada clase, quien la
    escribe, cuanto se conserva y su tope.
During: en seco por defecto; con ``--apply`` anota, borra solo unidades caducadas de
    clases de la tabla y anota otra vez. La fecha del disco solo sirve para no borrar.
After: rc 0, bien; 1, hay un aviso que mirar; 2, orden o tabla mal; 4, sin disco o
    cerrojo ajeno. Toda pasada con ``--apply`` deja su linea en ``rotacion.jsonl``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
from scripts.flight import p7_common, retire_worktree  # noqa: E402


TABLA = MOTOR_ROOT / ".agent" / "config" / "archive_rotation.json"
LIBRO = "rotacion.jsonl"
PURGAS = "purgas.jsonl"
FILAS = {LIBRO: 400, PURGAS: 20000}
RESTO = ".borrando"
MARGEN = dt.timedelta(days=31)
HORAS_COPIA = 36
CERRADAS = {"RETIRADO", "RESTAURADO"}
CERROJO = ".p7.lock"


def fecha(texto: str) -> dt.datetime | None:
    """Before: ``texto`` puede contener una fecha de unidad.
    During: prueba los formatos de fecha admitidos en UTC.
    After: devuelve la fecha o ``None`` si no reconoce el texto.
    """
    for forma in ("%Y%m%dT%H%M%SZ", "%Y%m%d", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(texto, forma).replace(tzinfo=dt.timezone.utc)
        except ValueError:  # noqa: PERF203
            continue
    return None


def ficheros(unidad: Path) -> list[Path]:
    """Before: ``unidad`` es una unidad que se va a revisar.
    During: rechaza enlaces y recorre solo ficheros regulares.
    After: devuelve los ficheros o lanza ``ArchiveError``.
    """
    if p7_common.is_reparse_or_link(unidad):
        raise p7_common.ArchiveError(f"es un enlace: {unidad}")
    if unidad.is_file():
        return [unidad]
    for raiz, carpetas, nombres in os.walk(unidad):
        for nombre in (*carpetas, *nombres):
            if p7_common.is_reparse_or_link(Path(raiz) / nombre):
                raise p7_common.ArchiveError(f"enlace dentro de {unidad}: {nombre}")
    return p7_common.walk_files_no_links(unidad)


def con_fecha(fam: dict, nombre: str) -> dt.datetime | None:
    """Before: ``fam`` contiene la expresion de fecha de una clase.
    During: busca la fecha capturada en ``nombre``.
    After: devuelve la fecha encontrada o ``None``.
    """
    m = re.search(fam["unidad"], nombre)
    return fecha(m.group(1)) if m else None


def sana(copia: Path, *, a_fondo: bool = False) -> bool:
    """Before: ``copia`` es una unidad de la clase de copias.
    During: comprueba sello, nombres, tamanos y, a fondo, huellas.
    After: devuelve si la copia es util para rotacion.
    """
    try:
        ficheros(copia)
        sello = json.loads((copia / "copia.json").read_text(encoding="utf-8"))
        if sello["rehecha"] is not True or not sello["ficheros"]:
            return False
        for nombre, dato in sello["ficheros"].items():
            f = copia / nombre
            if f.stat().st_size != dato["bytes"]:
                return False
            if a_fondo and p7_common.sha256_file(f) != dato["sha256"]:
                return False
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        p7_common.ArchiveError,
    ):
        return False
    return True


def se_quedan(
    copias: list[tuple[dt.datetime, Path]], diarias: int, semanales: int
) -> set[Path]:
    """Before: ``copias`` son copias validas ordenables por fecha.
    During: selecciona las diarias recientes y una copia de cada semana.
    After: devuelve las rutas que se conservan.
    """
    dias: dict[dt.date, Path] = {}
    semanas: dict[tuple[int, int], Path] = {}
    for f, p in sorted(copias):
        dias[f.date()] = p
        semanas.setdefault(tuple(f.isocalendar()[:2]), p)
    quedan = {dias[d] for d in sorted(dias)[-diarias:]}
    resto = [semanas[s] for s in sorted(semanas) if semanas[s] not in quedan]
    return quedan | set(resto[-semanales:])


def unidades(raiz: Path, fam: dict, raros: list[str]) -> list[tuple[dt.datetime, Path]]:
    """Before: ``fam`` describe una clase dentro de ``raiz``.
    During: reconoce unidades fechadas y marca lo desconocido.
    After: devuelve las unidades fechadas o registra las inseguras.
    """
    salida = []
    carpeta = raiz / fam["carpeta"]
    if carpeta.is_dir():
        if p7_common.is_reparse_or_link(carpeta):
            raise p7_common.ArchiveError(f"es un enlace: {carpeta}")
        for p in sorted(carpeta.iterdir()):
            f = con_fecha(fam, p.name.removesuffix(RESTO))
            if p.name in fam["fijos"] or (f and p.name.endswith(RESTO)):
                continue
            if f is None:
                raros.append(str(p))
            else:
                salida.append((f, p))
    for nombre, dia in fam.get("enteras", {}).items():
        p = raiz / nombre
        if not p.is_dir():
            continue
        limite = (fecha(dia) + MARGEN).timestamp()
        if any(f.stat().st_mtime > limite for f in p7_common.walk_files_no_links(p)):
            raros.append(f"{p} (tiene algo mas nuevo que su fecha)")
        else:
            salida.append((fecha(dia), p))
    return salida


def restos(raiz: Path, fam: dict) -> list[Path]:
    """Before: ``raiz`` puede contener unidades apartadas por una pasada cortada.
    During: localiza restos fechados de la clase.
    After: devuelve los restos que se pueden terminar.
    """
    carpeta = raiz / fam["carpeta"]
    dentro = (
        [
            p
            for p in sorted(carpeta.glob(f"*{RESTO}"))
            if con_fecha(fam, p.name.removesuffix(RESTO))
        ]
        if carpeta.is_dir()
        else []
    )
    return dentro + [
        p for n in fam.get("enteras", {}) if (p := raiz / (n + RESTO)).exists()
    ]


def con_sello(fam: dict, viejas: list[Path], avisos: list[str]) -> list[Path]:
    """Before: ``viejas`` son unidades caducadas; ``exige`` nombra el fichero de sello.
    During: aparta y nombra las que no lo llevan dentro.
    After: devuelve las que se pueden borrar; todas, si la clase no exige sello.
    """
    if "exige" not in fam:
        return viejas
    sin = [p.name for p in viejas if not (p / fam["exige"]).is_file()]
    if sin:
        avisos.append(
            f"{fam['nombre']}: {len(sin)} caducadas sin {fam['exige']}; se quedan: {', '.join(sin[:5])}"
        )
    return [p for p in viejas if p.name not in sin]


def caducadas(
    raiz: Path, fam: dict, us: list, ahora: dt.datetime, avisos: list[str]
) -> list[Path]:
    """Before: ``us`` contiene unidades reconocidas de una clase.
    During: aplica edad, salud de copias e indice de cierre.
    After: devuelve solo unidades caducadas y seguras para borrar.
    """
    if any(f > ahora + dt.timedelta(hours=3) for f, _ in us):
        avisos.append(
            f"{fam['nombre']}: hay una fecha futura; no se borra nada de esta clase"
        )
        return []
    if "conserva" in fam:
        buenas = sorted((f, p) for f, p in us if sana(p))
        if len(buenas) < len(us):
            malas = [p.name for _, p in us if p not in {b for _, b in buenas}]
            avisos.append(
                f"{fam['nombre']}: {len(malas)} copias malas o a medias; se quedan: {', '.join(malas[:5])}"
            )
        quedan = se_quedan(buenas, **fam["conserva"])
        sobran = [p for _, p in buenas if p not in quedan]
        if not us:
            return []
        if not buenas or ahora - buenas[-1][0] > dt.timedelta(hours=HORAS_COPIA):
            avisos.append(
                f"{fam['nombre']}: no hay copia buena reciente; no se borra ninguna"
            )
            return []
        if sobran and not sana(buenas[-1][1], a_fondo=True):
            avisos.append(
                f"{fam['nombre']}: la ultima copia no coincide con su sello; no se borra ninguna"
            )
            return []
        return sobran
    viejas = [p for f, p in us if ahora - f > dt.timedelta(days=fam["dias"])]
    if "indice" in fam:
        ultima = {}
        for fila in p7_common.load_jsonl_index(raiz / fam["carpeta"] / fam["indice"]):
            ultima[str(fila.get("family"))] = fila.get("status")
        enteras = {raiz / n for n in fam.get("enteras", {})}
        dudosas = [
            p for p in viejas if p not in enteras and ultima.get(p.name) not in CERRADAS
        ]
        if dudosas:
            avisos.append(
                f"{fam['nombre']}: {len(dudosas)} caducadas sin cerrar en el indice; se quedan: {', '.join(p.name for p in dudosas[:5])}"
            )
        viejas = [p for p in viejas if p not in dudosas]
    return con_sello(fam, viejas, avisos)


def _escribible(funcion, ruta, info) -> None:
    """Before: ``ruta`` fallo al borrarse y ``info`` contiene la excepcion.
    During: valida el resto y el enlace antes de cambiar permisos, luego reintenta.
    After: ejecuta ``funcion`` con el permiso recuperado o propaga el fallo.
    """
    if (
        not issubclass(info[0], PermissionError)
        or not any(x.endswith(RESTO) for x in Path(ruta).parts)
        or p7_common.is_reparse_or_link(Path(ruta))
    ):
        raise info[1]
    os.chmod(ruta, stat.S_IRWXU)
    funcion(ruta)


def borra(raiz: Path, fam: dict, p: Path) -> int:
    """Before: ``p`` es una unidad caducada dentro de ``raiz``.
    During: anota, aparta y borra la unidad sin seguir enlaces.
    After: anota el borrado y devuelve sus bytes, o propaga el fallo.
    """
    fs = ficheros(p)
    if not p.resolve().is_relative_to(raiz.resolve()) or p.resolve() == raiz.resolve():
        raise p7_common.ArchiveError(f"fuera de la raiz: {p}")
    lista = [
        {"rel": f.relative_to(raiz).as_posix(), "bytes": f.stat().st_size} for f in fs
    ]
    fila = {
        "ts": sello_hora(),
        "clase": fam["nombre"],
        "unidad": p.relative_to(raiz).as_posix(),
        "bytes": sum(x["bytes"] for x in lista),
    }
    anota(
        raiz / PURGAS,
        {**fila, "hecho": "VA A BORRARSE", "ficheros": lista[:50], "n": len(lista)},
    )
    if not p.name.endswith(RESTO):
        p = p.rename(p.with_name(p.name + RESTO))
    if p.is_dir():
        shutil.rmtree(p, onerror=_escribible)
    else:
        try:
            p.unlink()
        except PermissionError:
            _escribible(os.unlink, p, sys.exc_info())
    anota(raiz / PURGAS, {**fila, "hecho": "BORRADO"})
    return fila["bytes"]


def anota(libro: Path, fila: dict) -> None:
    """Before: ``libro`` es un JSONL de rotacion o purgas.
    During: anade la fila y recorta al limite de su libro.
    After: deja el libro actualizado de forma atomica.
    """
    viejas = libro.read_text(encoding="utf-8").splitlines() if libro.exists() else []
    filas = [*viejas, json.dumps(fila, ensure_ascii=False)][-FILAS[libro.name] :]
    tmp = libro.with_suffix(".tmp")
    tmp.write_text("\n".join(filas) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, libro)


def sello_hora() -> str:
    """Before: la pasada necesita una marca UTC.
    During: consulta el reloj UTC del proceso.
    After: devuelve la marca ISO de la hora actual.
    """
    return dt.datetime.now(dt.timezone.utc).isoformat()


@contextlib.contextmanager
def cerrojo_de_clase(raiz: Path, fam: dict, aplica: bool):
    """Before: ``raiz`` y ``fam`` describen una clase que puede rotarse.
    During: toma el cerrojo de ``worktrees`` cuando la retirada y la rotacion compiten.
    After: cede el cerrojo y devuelve el motivo de espera, si lo hubo.
    """
    llave = raiz / fam["carpeta"] / CERROJO
    carpeta = llave.parent
    motivo = None
    if (
        not aplica
        or CERROJO not in fam["fijos"]
        or not carpeta.is_dir()
        or p7_common.is_reparse_or_link(carpeta)
    ):
        yield motivo
        return
    try:
        p7_common.acquire_lock(llave, pid=os.getpid(), cwd=os.getcwd())
    except p7_common.ArchiveError:
        if not p7_common.lock_is_held(llave):
            raise
        motivo = f"{fam['nombre']}: otro programa la esta usando"
    if motivo:
        yield motivo
        return
    try:
        yield motivo
    finally:
        p7_common.release_lock(llave)


def pasada(raiz: Path, tabla: dict, ahora: dt.datetime, aplica: bool, espera) -> dict:
    """Before: ``raiz`` y ``tabla`` son validas y la pasada puede ejecutarse.
    During: revisa familias, borra caducadas y acumula avisos y tamanos.
    After: devuelve la fila de resultado, incluso con fallos recuperables.
    """
    fila = {
        "ts": ahora.isoformat(),
        "aplicado": aplica,
        "rc": 0,
        "borradas": 0,
        "bytes": 0,
        "ocupa": {},
        "avisos": [],
    }
    raros: list[str] = []
    conocidas = {*tabla["fijos"]}
    total = sum(p.stat().st_size for p in raiz.iterdir() if p.is_file())
    for fam in tabla["familias"]:
        conocidas |= {
            fam["carpeta"],
            *fam.get("enteras", {}),
            *(n + RESTO for n in fam.get("enteras", {})),
        }
        try:
            with cerrojo_de_clase(raiz, fam, aplica) as motivo_clase:
                if motivo_clase:
                    motivo = motivo_clase
                    fila.update(corte=motivo, aplicado=False)
                    return fila
                us = unidades(raiz, fam, raros)
                viejas = restos(raiz, fam) + caducadas(
                    raiz, fam, us, ahora, fila["avisos"]
                )
                for p in viejas:
                    if aplica and (motivo := espera()):
                        fila.update(aplicado=False, corte=motivo)
                        return fila
                    print("BORRA" if aplica else "BORRARIA", fam["nombre"], p)
                    try:
                        n = (
                            borra(raiz, fam, p)
                            if aplica
                            else sum(f.stat().st_size for f in ficheros(p))
                        )
                    except (OSError, p7_common.ArchiveError) as exc:
                        fila["avisos"].append(
                            f"{fam['nombre']}: {p.name}: {exc}; se queda"
                        )
                        continue
                    fila["borradas"] += 1
                    fila["bytes"] += n
                sueltos = raiz / fam["carpeta"]
                ocupa = sum(
                    f.stat().st_size
                    for d in (sueltos, *(raiz / n for n in fam.get("enteras", {})))
                    for f in p7_common.walk_files_no_links(d)
                    if not {*f.relative_to(d).parts[:1]} & {*fam.get("no_cuenta", ())}
                )
        except (OSError, p7_common.ArchiveError) as exc:
            fila["avisos"].append(
                f"{fam['nombre']}: {exc}; su tamaño no cuenta en el total"
            )
            continue
        total += ocupa
        fila["ocupa"][fam["nombre"]] = ocupa
        if ocupa > fam["tope_gb"] * 1e9:
            fila["avisos"].append(
                f"{fam['nombre']}: ocupa {ocupa / 1e9:.1f} GB y su tope es {fam['tope_gb']}"
            )
    raros += [str(p) for p in sorted(raiz.iterdir()) if p.name not in conocidas]
    if total > tabla["tope_gb"] * 1e9:
        fila["avisos"].append(
            f"en total {total / 1e9:.1f} GB y el tope es {tabla['tope_gb']}"
        )
    if raros:
        fila["avisos"].append(
            f"{len(raros)} cosas que no estan en la tabla; se quedan: {', '.join(raros[:5])}"
        )
    fila["rc"] = 1 if fila["avisos"] else 0
    return fila


def comprueba(tabla: dict) -> None:
    """Before: ``tabla`` contiene la configuracion JSON de rotacion.
    During: valida expresiones, nombres, plazos, conservas y fechas enteras.
    After: no devuelve nada o lanza ``ValueError`` ante una tabla invalida.
    """
    for fam in tabla["familias"]:
        re.compile(fam["unidad"])
        conserva = fam.get("conserva", {"diarias": 1, "semanales": 1})
        if ("dias" in fam) == ("conserva" in fam) or not fam["tope_gb"] > 0:
            raise ValueError(f"{fam['nombre']}: un plazo y un tope, los dos")
        for n in (fam["carpeta"], *fam.get("enteras", {})):
            if Path(n).name != n or n in ("", ".."):
                raise ValueError(f"no es el nombre de una carpeta: {n!r}")
        if set(conserva) != {"diarias", "semanales"}:
            raise ValueError(f"{fam['nombre']}: conserva lleva diarias y semanales")
        if fam.get("dias", 1) < 1 or any(n < 1 for n in conserva.values()):
            raise ValueError(f"{fam['nombre']}: un plazo es de 1 o mas")
        if not all(fecha(d) for d in fam.get("enteras", {}).values()):
            raise ValueError(f"{fam['nombre']}: una tanda sin fecha")


def main(argv: list[str] | None = None) -> int:
    """Before: ``argv`` contiene las opciones del rotador.
    During: valida la tabla, respeta espera y cerrojo, y ejecuta una pasada.
    After: devuelve el codigo de resultado y registra la pasada aplicada.
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--archive-root", type=Path, required=True)
    ap.add_argument("--flights-root", type=Path, required=True)
    ap.add_argument("--tabla", type=Path, default=TABLA)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    raiz = args.archive_root
    try:
        tabla = json.loads(args.tabla.read_text(encoding="utf-8"))
        comprueba(tabla)
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        print(f"PARA: tabla mal: {exc!r}")
        return 2
    if not raiz.is_dir():
        print(f"PARA: no esta {raiz}: ¿disco sin conectar?")
        return 4

    def espera():
        return retire_worktree.must_wait(
            raiz, MOTOR_ROOT, args.flights_root, first=False
        )

    ahora = dt.datetime.now(dt.timezone.utc)
    cerrojo = raiz / ".p7.lock"
    if motivo := espera():
        fila = {
            "ts": ahora.isoformat(),
            "aplicado": False,
            "rc": 0,
            "corte": motivo,
            "avisos": [],
        }
    else:
        try:
            if args.apply:
                p7_common.acquire_lock(cerrojo, pid=os.getpid(), cwd=os.getcwd())
            try:
                fila = pasada(raiz, tabla, ahora, args.apply, espera)
            finally:
                if args.apply:
                    p7_common.release_lock(cerrojo)
        except (OSError, p7_common.ArchiveError) as exc:
            fila = {
                "ts": ahora.isoformat(),
                "aplicado": args.apply,
                "rc": 4,
                "avisos": [str(exc)],
            }
    if args.apply:
        anota(raiz / LIBRO, fila)
    print(json.dumps(fila, ensure_ascii=False, indent=1))
    return fila["rc"]


if __name__ == "__main__":
    raise SystemExit(main())
