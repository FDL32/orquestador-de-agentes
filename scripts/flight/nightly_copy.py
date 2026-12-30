"""Copia nocturna en D: los repositorios y los papeles del vuelo que Git no guarda.

Before: ``--archive-root`` es la raiz montada; ``--repo nombre=ruta`` y ``--flights-root`` existen.
During: en seco por defecto; con ``--apply`` escribe en ``copias/<UTC>.tmp``, lo rehace o lo
    relee entero, y solo si todo cuadra lo renombra a ``copias/<UTC>`` con su sello.
    No borra ninguna copia: eso es de ``rotate_archive.py``.
After: rc 0, copia hecha (o ya habia una de hoy); 1, copia mala, no se publica; 2, orden
    mal; 4, sin disco o sin sitio. Cada pasada con ``--apply`` deja su linea en
    ``copias.jsonl``; sin disco no hay libro, y el tick avisa igual.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
from scripts import classify_publication as cp  # noqa: E402
from scripts.flight import p7_common, retire_worktree  # noqa: E402
from scripts.prefix_resolver import _git_env_without_repo_identity  # noqa: E402


REFS = (
    "HEAD",
    "--branches",
    "--tags",
    "--glob=refs/retired/*",
    "--glob=refs/respaldo/*",
)
TRAE = ("refs/*:refs/*", "HEAD:refs/copia/HEAD")
LIBRO = "copias.jsonl"
FILAS = 400
MINIMO_LIBRE = 20 * 10**9
CARPETAS_FUERA = {
    ".git",
    ".venv",
    "venv",
    "env",
    ".tox",
    "node_modules",
    "__pycache__",
    "privada",
    "private",
}
NOMBRES_FUERA = re.compile(
    r"^(privada|private|\.env.*|id_rsa.*|id_ed25519.*|\.netrc|auth\.json|\.?credentials.*|.*\.(pem|p8|key|pfx|p12|db|sqlite3?|sqlite3?-(wal|shm)))$",
    re.I,
)
# Quita la comilla que cierra un nombre de campo JSON, tambien escapada.
COMILLAS = re.compile(r"\\{0,8}[\"'](\s*:\s*)\\{0,8}")
PROPIO = re.compile(r"\d{8}T\d{6}Z\.tmp")


def git(repo: Path, *args: str, entrada: str | None = None) -> str:
    """Before: ``repo`` es un repositorio y ``args`` una orden de Git.
    During: ejecuta Git en ``repo``, sin locks opcionales ni variables que lo lleven a otro,
        y captura su salida.
    After: devuelve stdout o lanza ``ArchiveError`` con el rc y stderr.
    """
    env = {**_git_env_without_repo_identity(), "GIT_OPTIONAL_LOCKS": "0"}
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        input=entrada,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if r.returncode:
        raise p7_common.ArchiveError(
            f"git {args[0]} rc {r.returncode}: {r.stderr[:200]}"
        )
    return r.stdout


def nombres(repo: Path) -> set[str]:
    """Before: ``repo`` es un repositorio Git legible.
    During: consulta sus ramas, etiquetas y referencias ancladas.
    After: devuelve los nombres de referencia encontrados.
    """
    return set(
        git(
            repo,
            "for-each-ref",
            "--format=%(refname)",
            "refs/heads",
            "refs/tags",
            "refs/retired",
            "refs/respaldo",
        ).split()
    )


def copia_repo(repo: Path, destino: Path) -> dict:
    """Bundle con ramas, etiquetas y lo anclado; se rehace en un repositorio vacio y se compara.

    Before: ``repo`` es el repositorio origen y ``destino`` es el bundle nuevo.
    During: crea el bundle, lo importa en un repositorio bare temporal y compara todas las referencias.
    After: devuelve las referencias y el HEAD comprobados, o lanza ``ArchiveError``.
    """
    antes = nombres(repo)
    git(repo, "bundle", "create", "-q", str(destino), *REFS)
    cabezas = {
        tuple(x.split(" ", 1))
        for x in git(repo, "bundle", "list-heads", str(destino)).splitlines()
    }
    if falta := (antes & nombres(repo)) - {r for _, r in cabezas}:
        raise p7_common.ArchiveError(
            f"al bundle de {repo.name} le faltan {len(falta)} referencias: {sorted(falta)[:3]}"
        )
    prueba = destino.with_suffix(".prueba")
    subprocess.run(  # noqa: S603
        ["git", "init", "-q", "--bare", str(prueba)],  # noqa: S607
        check=True,
        capture_output=True,
        env=_git_env_without_repo_identity(),
    )
    git(prueba, "-c", "gc.auto=0", "fetch", "-q", "--no-tags", str(destino), *TRAE)
    git(prueba, "fsck", "--connectivity-only", "--no-dangling")
    hay = {
        tuple(x.split(" ", 1))
        for x in git(
            prueba, "for-each-ref", "--format=%(objectname) %(refname)"
        ).splitlines()
    }
    if not hay or hay != {
        (s, "refs/copia/HEAD" if r == "HEAD" else r) for s, r in cabezas
    }:
        raise p7_common.ArchiveError(
            f"el bundle de {repo.name} no trae lo mismo: {len(hay)} de {len(cabezas)}"
        )
    shutil.rmtree(prueba, onerror=_escribible)
    return {"referencias": len(hay), "head": next(s for s, r in cabezas if r == "HEAD")}


def _escribible(funcion, ruta, _info) -> None:
    """Before: ``funcion`` debe retirar ``ruta`` y puede fallar por permisos.
    During: da permiso de escritura a la ruta y reintenta la funcion.
    After: la funcion ha recibido la ruta con permisos ajustados.
    """
    os.chmod(ruta, 0o700)
    funcion(ruta)


def motivo_fuera(nombre: str, datos: bytes) -> str | None:
    """Por que no entra un fichero ya leido; se mira ANTES de escribir nada en D:.

    Before: ``nombre`` y ``datos`` son el nombre y los bytes ya leidos.
    During: descomprime y decodifica los formatos de texto para buscar valores delicados.
    After: devuelve el motivo literal de exclusion o ``None`` si el contenido entra.
    """
    if nombre.lower().endswith(".gz"):
        try:
            datos = gzip.decompress(datos)
        except (OSError, EOFError, ValueError, zlib.error):
            return "gz ilegible"
    if datos[:2] in (b"\xff\xfe", b"\xfe\xff"):
        texto = datos.decode("utf-16", "replace")
    elif b"\0" in datos[:8192]:
        return "no es texto"
    else:
        texto = datos.decode("utf-8", "replace")
    if "\0" in texto:
        return "no es texto"
    texto = cp._scrub_by_design_values(texto)
    texto += "\n" + COMILLAS.sub(r"\1", texto)
    return "forma de clave" if any(p.search(texto) for p in cp.SECRET_PATTERNS) else None  # fmt: skip


def lee(ruta: Path) -> tuple[bytes, os.stat_result, bool]:
    """Lee de una vez; si cambia mientras, lo intenta otra vez y dice si seguia cambiando.

    Before: ``ruta`` es un fichero legible.
    During: compara sus metadatos antes y despues de cada lectura y repite una vez si cambia.
    After: devuelve bytes, stat final y si aun estaba cambiando.
    """
    for vuelta in (0, 1):
        antes = ruta.stat()
        datos = ruta.read_bytes()
        despues = ruta.stat()
        quieto = (antes.st_size, antes.st_mtime_ns) == (
            despues.st_size,
            despues.st_mtime_ns,
        ) and len(datos) == despues.st_size
        if quieto or vuelta:
            break
    return datos, despues, not quieto


def copia_papeles(origen: Path, destino: Path) -> dict:  # noqa: C901
    """Zip de los papeles, y su lista dentro. Despues lo relee entero contra la lista.

    Before: ``origen`` es la raiz de papeles y ``destino`` el zip temporal.
    During: filtra nombres, enlaces, repositorios y contenido delicado, y relee cada fichero publicado.
    After: devuelve los contadores de la lista o lanza si el zip no es verificable o queda vacio.
    """
    lista, fuera, moviendose = [], [], []

    def ciega(exc: OSError) -> None:
        fuera.append(
            [
                Path(exc.filename).relative_to(origen).as_posix(),
                f"no se deja leer: {type(exc).__name__}",
            ]
        )

    with zipfile.ZipFile(destino, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for raiz, carpetas, nombres in os.walk(origen, onerror=ciega):
            aqui = Path(raiz)
            rel = aqui.relative_to(origen).as_posix()
            if {"HEAD", "objects", "refs"} <= {*carpetas, *nombres} or ".git" in {
                *carpetas,
                *nombres,
            }:
                fuera.append([rel, "repositorio"])
                carpetas[:] = []
                continue
            for c in sorted(carpetas):
                if c.lower() in CARPETAS_FUERA or p7_common.is_reparse_or_link(
                    aqui / c
                ):
                    fuera.append(
                        [
                            (aqui / c).relative_to(origen).as_posix(),
                            "carpeta excluida o enlace",
                        ]
                    )
                    carpetas.remove(c)
            for n in sorted(nombres):
                f = aqui / n
                r = f.relative_to(origen).as_posix()
                try:
                    if NOMBRES_FUERA.match(n) or p7_common.is_reparse_or_link(f):
                        fuera.append([r, "nombre delicado, base o enlace"])
                        continue
                    datos, st, movido = lee(f)
                except FileNotFoundError:
                    fuera.append([r, "ha desaparecido mientras se copiaba"])
                    continue
                except OSError as exc:
                    fuera.append([r, f"no se deja leer: {type(exc).__name__}"])
                    continue
                if motivo := motivo_fuera(n, datos):
                    fuera.append([r, motivo])
                    continue
                if movido:
                    moviendose.append(r)
                z.writestr(
                    zipfile.ZipInfo(
                        r,
                        dt.datetime.fromtimestamp(
                            max(st.st_mtime, 315619200)
                        ).timetuple()[:6],
                    ),
                    datos,
                    zipfile.ZIP_DEFLATED,
                )
                lista.append(
                    {
                        "rel": r,
                        "bytes": len(datos),
                        "mtime_ns": st.st_mtime_ns,
                        "sha256": hashlib.sha256(datos).hexdigest(),
                    }
                )
        z.writestr(
            "LISTA.json",
            json.dumps(
                {"ficheros": lista, "fuera": fuera, "cambiaban": moviendose},
                ensure_ascii=False,
            ),
        )
    with zipfile.ZipFile(destino) as z:
        for x in lista:
            if hashlib.sha256(z.read(x["rel"])).hexdigest() != x["sha256"]:
                raise p7_common.ArchiveError(f"no se relee igual: {x['rel']}")
    if not lista:
        raise p7_common.ArchiveError("la copia de papeles sale vacia")
    ciegos = [r for r, m in fuera if m.startswith("no se deja leer")]
    return {
        "ficheros": len(lista),
        "fuera": len(fuera),
        "cambiaban": len(moviendose),
        "sin_leer": ciegos[:20],
    }


def _con_enlaces(carpeta: Path) -> bool:
    """Before: ``carpeta`` es un temporal que se va a revisar.
    During: busca enlaces o puntos de reparseo en la carpeta y sus descendientes.
    After: devuelve si la carpeta o alguno de sus elementos es un enlace.
    """
    return p7_common.is_reparse_or_link(carpeta) or any(
        p7_common.is_reparse_or_link(Path(raiz) / n)
        for raiz, carpetas, nombres in os.walk(carpeta)
        for n in (*carpetas, *nombres)
    )


def copia(
    raiz: Path, repos: dict[str, Path], papeles: Path, ahora: dt.datetime
) -> tuple[Path, dict]:
    """Before: ``raiz``, repositorios y papeles son fuentes legibles.
    During: crea una copia temporal, verifica bundles y zip, escribe el sello y la publica de una vez.
    After: devuelve la carpeta final y su sello; los restos temporales no cuentan como copia.
    """
    copias = raiz / "copias"
    if copias.exists() and p7_common.is_reparse_or_link(copias):
        raise p7_common.ArchiveError(f"es un enlace: {copias}")
    copias.mkdir(exist_ok=True)
    ajenos = []
    for resto in sorted(copias.glob("*.tmp")):
        if PROPIO.fullmatch(resto.name) and not _con_enlaces(resto):
            shutil.rmtree(resto, onerror=_escribible)
        else:
            print(f"NO ES SUYO, SE QUEDA: {resto}")
            ajenos.append(resto.name)
    final = copias / ahora.strftime("%Y%m%dT%H%M%SZ")
    tmp = final.with_name(final.name + ".tmp")
    tmp.mkdir()
    datos = {n: copia_repo(r, tmp / f"{n}.bundle") for n, r in repos.items()}
    datos["papeles"] = copia_papeles(papeles, tmp / "papeles.zip")
    datos["ajenos"] = ajenos
    fs = {
        f.name: {"bytes": f.stat().st_size, "sha256": p7_common.sha256_file(f)}
        for f in sorted(tmp.iterdir())
    }
    sello = {"ts": ahora.isoformat(), "rehecha": True, "ficheros": fs, "datos": datos}
    (tmp / "copia.json").write_text(
        json.dumps(sello, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n"
    )
    os.replace(tmp, final)
    return final, sello


def danado(copia: Path) -> str | None:
    """El primer fichero que ya no es el de su sello, o nada si esta entera.

    Before: ``copia`` contiene un sello y sus ficheros.
    During: carga ``copia.json`` y compara cada huella declarada.
    After: devuelve el primer nombre dañado o un motivo de sello ilegible.
    """
    try:
        sello = json.loads((copia / "copia.json").read_text(encoding="utf-8"))
        return next(
            (
                n
                for n, d in sello["ficheros"].items()
                if p7_common.sha256_file(copia / n) != d["sha256"]
            ),
            None,
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        p7_common.ArchiveError,
    ) as exc:
        return f"copia.json o un fichero ({type(exc).__name__})"


def elige(raiz: Path, cual: str | None) -> Path:
    """Before: ``raiz`` contiene la carpeta de copias.
    During: selecciona la copia pedida o la mas reciente y comprueba su sello.
    After: devuelve una copia sana o termina con un mensaje de parada.
    """
    hay = sorted(
        p for p in (raiz / "copias").glob("*Z") if (p / "copia.json").is_file()
    )
    if cual:
        hay = [p for p in hay if p.name == cual]
    if not hay:
        raise SystemExit("PARA: no hay esa copia")
    if n := danado(hay[-1]):
        raise SystemExit(
            f"PARA: la copia {hay[-1].name} esta danada en {n}: prueba otra con --copia"
        )
    return hay[-1]


def recupera(raiz: Path, args: argparse.Namespace) -> int:
    """Un fichero, una carpeta de papeles o un repositorio, siempre en una carpeta nueva.

    Before: ``args`` pide un repositorio o una ruta de papeles y una carpeta de destino inexistente.
    During: valida el sello, rehace el repositorio o extrae los ficheros solicitados y sus fechas.
    After: devuelve 0 si recupero algo, 1 si la ruta no existe o esta dañada y 2 ante una orden invalida.
    """
    a = args.a
    if a is None or a.exists():
        print("PARA: --a tiene que ser una carpeta que no exista")
        return 2
    c = elige(raiz, args.copia)
    if args.rehace:
        if not (c / f"{args.rehace}.bundle").is_file():
            print("PARA: esa copia no trae ese repositorio")
            return 2
        head = json.loads((c / "copia.json").read_text(encoding="utf-8"))["datos"][
            args.rehace
        ]["head"]
        subprocess.run(  # noqa: S603
            ["git", "init", "-q", str(a)],  # noqa: S607
            check=True,
            env=_git_env_without_repo_identity(),
        )
        git(
            a,
            "fetch",
            "-q",
            "--no-tags",
            "--update-head-ok",
            str(c / f"{args.rehace}.bundle"),
            *TRAE,
        )
        git(a, "checkout", "-q", "--detach", head)
        print(f"REHECHO {args.rehace} en {a}, commit {head[:12]}, de la copia {c.name}")
        return 0
    n = 0
    with zipfile.ZipFile(c / "papeles.zip") as z:
        pide = args.restaura.rstrip("/")
        lista = json.loads(z.read("LISTA.json"))
        for r, m in lista["fuera"]:
            if f"{r}/".startswith(f"{pide}/") or f"{pide}/".startswith(f"{r}/"):
                print(f"NO ESTA EN LA COPIA: {r}: {m}")
        for x in lista["ficheros"]:
            if x["rel"] == args.restaura or x["rel"].startswith(
                args.restaura.rstrip("/") + "/"
            ):
                destino = a / x["rel"]
                destino.parent.mkdir(parents=True, exist_ok=True)
                destino.write_bytes(z.read(x["rel"]))
                os.utime(destino, ns=(x["mtime_ns"], x["mtime_ns"]))
                if p7_common.sha256_file(destino) != x["sha256"]:
                    raise SystemExit(f"PARA: distinto {x['rel']}")
                n += 1
    print(f"RECUPERADOS {n} de la copia {c.name} en {a}")
    return 0 if n else 1


def anota(libro: Path, fila: dict) -> None:
    """Before: ``libro`` es el JSONL de pasadas y ``fila`` el resultado actual.
    During: conserva solo las ultimas ``FILAS`` lineas mediante un fichero temporal.
    After: reemplaza el libro de forma atomica con la fila nueva al final.
    """
    viejas = (
        libro.read_text(encoding="utf-8").splitlines()[-(FILAS - 1) :]
        if libro.exists()
        else []
    )
    tmp = libro.with_suffix(".tmp")
    tmp.write_text(
        "\n".join([*viejas, json.dumps(fila, ensure_ascii=False)]) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, libro)


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """Before: ``argv`` contiene la orden de copia o recuperación.
    During: valida argumentos, espera cuando corresponde y ejecuta la operación solicitada.
    After: imprime la fila de resultado y devuelve el código de la operación.
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--archive-root", type=Path, required=True)
    ap.add_argument("--flights-root", type=Path)
    ap.add_argument("--repo", action="append", default=[], metavar="nombre=ruta")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restaura", metavar="RUTA")
    ap.add_argument("--rehace", metavar="NOMBRE")
    ap.add_argument("--copia", metavar="UTC")
    ap.add_argument("--a", type=Path, metavar="CARPETA")
    args = ap.parse_args(argv)
    raiz = args.archive_root
    if args.restaura or args.rehace:
        return recupera(raiz, args)
    repos = {n: Path(r) for n, _, r in (x.partition("=") for x in args.repo)}
    if (
        not repos
        or not all(re.fullmatch(r"[a-z_]+", n) and r.is_dir() for n, r in repos.items())
        or not (args.flights_root and args.flights_root.is_dir())
    ):
        print("PARA: faltan --repo nombre=ruta o --flights-root")
        return 2
    ahora = dt.datetime.now(dt.timezone.utc)
    fila = {"ts": ahora.isoformat(), "aplicado": args.apply, "rc": 0, "motivo": ""}
    try:
        if not raiz.is_dir():
            raise FileNotFoundError(f"no esta {raiz}: ¿disco sin conectar?")
        hoy = dt.datetime.now().date()
        hechas = [
            p for p in (raiz / "copias").glob("*Z") if (p / "copia.json").is_file()
        ]
        if any(
            dt.datetime.strptime(p.name, "%Y%m%dT%H%M%SZ")
            .replace(tzinfo=dt.timezone.utc)
            .astimezone()
            .date()
            == hoy
            and not danado(p)
            for p in hechas
        ):
            print("ya hay copia de hoy")
            return 0
        if motivo := retire_worktree.must_wait(
            raiz, MOTOR_ROOT, args.flights_root, first=False
        ):
            fila.update(aplicado=False, motivo=motivo)
        elif shutil.disk_usage(raiz).free < MINIMO_LIBRE:
            raise OSError(f"quedan menos de {MINIMO_LIBRE // 10**9} GB en {raiz}")
        elif not args.apply:
            fila["motivo"] = (
                f"en seco: copiaria {', '.join(repos)} y los papeles de {args.flights_root}"
            )
        else:
            cerrojo = raiz / ".p7.lock"
            p7_common.acquire_lock(cerrojo, pid=os.getpid(), cwd=os.getcwd())
            try:
                final, sello = copia(raiz, repos, args.flights_root, ahora)
                fila.update(
                    copia=final.name,
                    bytes=sum(x["bytes"] for x in sello["ficheros"].values()),
                    datos=sello["datos"],
                )
                if n := len(sello["datos"]["papeles"]["sin_leer"]):
                    fila["motivo"] = (
                        f"copia hecha, pero al menos {n} rutas no se han dejado leer"
                    )
            finally:
                p7_common.release_lock(cerrojo)
    except (p7_common.ArchiveError, zipfile.BadZipFile, zlib.error, ValueError) as exc:
        fila.update(rc=1, motivo=str(exc))
    except (OSError, subprocess.SubprocessError) as exc:
        fila.update(rc=4, motivo=str(exc))
    if args.apply and raiz.is_dir():
        anota(raiz / LIBRO, fila)
    print(json.dumps(fila, ensure_ascii=False, indent=1))
    return fila["rc"]


if __name__ == "__main__":
    raise SystemExit(main())
