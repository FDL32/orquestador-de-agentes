"""Pruebas de la copia nocturna sin depender de un disco de archivo real."""

from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import types
import zipfile
import zlib
from pathlib import Path

import pytest
from scripts.flight import nightly_copy, p7_common, rotate_archive


MARCA = "Zx9" * 8
REAL_DATETIME = dt.datetime


class FrozenDateTime:
    """Reloj controlado para las pruebas de la fecha local y UTC."""

    actual = REAL_DATETIME(2027, 6, 2, 12, tzinfo=dt.timezone.utc)

    @classmethod
    def now(cls, tz=None):
        value = (
            cls.actual.astimezone(tz)
            if tz is not None
            else cls.actual.astimezone().replace(tzinfo=None)
        )
        return value

    @classmethod
    def fromtimestamp(cls, *args, **kwargs):
        return REAL_DATETIME.fromtimestamp(*args, **kwargs)

    @classmethod
    def strptime(cls, *args, **kwargs):
        return REAL_DATETIME.strptime(*args, **kwargs)


@pytest.fixture
def reloj(monkeypatch):
    """Before: el programa usa el reloj real.
    During: instala un reloj UTC parado que se puede adelantar sin esperar.
    After: devuelve el modulo de fecha original mediante ``monkeypatch``.
    """
    FrozenDateTime.actual = REAL_DATETIME(2027, 6, 2, 12, tzinfo=dt.timezone.utc)
    fake = types.SimpleNamespace(datetime=FrozenDateTime, timezone=dt.timezone)
    monkeypatch.setattr(nightly_copy, "dt", fake)
    return FrozenDateTime


def _git(repo: Path, *args: str) -> str:
    """Before: ``repo`` es un repositorio de juguete.
    During: ejecuta Git con identidad local en la orden.
    After: devuelve stdout sin espacios finales.
    """
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def entorno(tmp_path, monkeypatch, reloj):
    """Before: no existe una carpeta de archivo ni un repositorio de prueba.
    During: crea vuelos, papeles y dos commits con referencias ancladas.
    After: deja todos los artefactos bajo ``tmp_path`` para que el limpiador los retire.
    """
    del reloj
    root = tmp_path / "d"
    flights = tmp_path / "v"
    repo = tmp_path / "g"
    root.mkdir()
    (flights / "v1" / "diseno").mkdir(parents=True)
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("uno", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "uno")
    _git(repo, "tag", "e1")
    _git(repo, "update-ref", "refs/retired/x", "HEAD")
    _git(repo, "update-ref", "refs/respaldo/y", "HEAD")
    _git(repo, "update-ref", "refs/t3/c", "HEAD")
    _git(repo, "checkout", "-qb", "otra")
    (repo / "a.txt").write_text("dos", encoding="utf-8")
    _git(repo, "commit", "-qam", "dos")
    (flights / "v1" / "diseno" / "papel.md").write_text("hola ñ", encoding="utf-8")
    (flights / "v1" / "roster.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(nightly_copy, "MINIMO_LIBRE", 0)
    monkeypatch.setattr(nightly_copy.retire_worktree, "_live_suite", lambda raiz: None)
    return types.SimpleNamespace(root=root, flights=flights, repo=repo, tmp=tmp_path)


@pytest.fixture(autouse=True)
def rutas_seguras(tmp_path, monkeypatch):
    """Before: las funciones de escritura pueden recibir cualquier ruta.
    During: exige que ``copia`` y ``anota`` escriban dentro de ``tmp_path``.
    After: quita enlaces de prueba y devuelve permisos de escritura al arbol.
    """
    original_copia = nightly_copy.copia
    original_anota = nightly_copy.anota
    base = tmp_path.resolve()

    def verifica(ruta):
        if not Path(ruta).resolve().is_relative_to(base):
            raise AssertionError(f"ruta fuera de tmp_path: {ruta}")

    def copia_segura(raiz, *args, **kwargs):
        verifica(raiz)
        return original_copia(raiz, *args, **kwargs)

    def anota_segura(libro, *args, **kwargs):
        verifica(libro)
        return original_anota(libro, *args, **kwargs)

    monkeypatch.setattr(nightly_copy, "copia", copia_segura)
    monkeypatch.setattr(nightly_copy, "anota", anota_segura)
    yield
    for path in sorted(
        tmp_path.rglob("*"), key=lambda item: len(item.parts), reverse=True
    ):
        try:
            if os.path.islink(path) or p7_common.is_reparse_or_link(path):
                if path.is_dir() and not os.path.islink(path):
                    os.rmdir(path)
                else:
                    path.unlink()
                continue
            os.chmod(path, 0o700)
        except OSError:
            continue


def _ejecuta(entorno, *args):
    """Before: ``args`` es una orden de ``nightly_copy.main``.
    During: captura stdout y normaliza ``SystemExit`` como código de retorno.
    After: devuelve rc y salida textual de la orden.
    """
    salida = io.StringIO()
    orden = [
        "--archive-root",
        str(entorno.root),
        "--flights-root",
        str(entorno.flights),
        "--repo",
        f"motor={entorno.repo}",
        *args,
    ]
    with contextlib.redirect_stdout(salida):
        try:
            rc = nightly_copy.main(orden)
        except SystemExit as exc:
            rc = 1 if isinstance(exc.code, str) else (exc.code or 0)
            if isinstance(exc.code, str):
                salida.write(exc.code)
    return rc, salida.getvalue()


def _recupera(entorno, ruta: str, destino: Path, *args):
    """Before: ``ruta`` es una ruta de papeles y ``destino`` no existe.
    During: llama al modo de recuperación sin pasar fuentes de la copia.
    After: devuelve rc y salida de ``main``.
    """
    salida = io.StringIO()
    orden = [
        "--archive-root",
        str(entorno.root),
        "--restaura",
        ruta,
        "--a",
        str(destino),
        *args,
    ]
    with contextlib.redirect_stdout(salida):
        try:
            rc = nightly_copy.main(orden)
        except SystemExit as exc:
            rc = 1 if isinstance(exc.code, str) else (exc.code or 0)
            if isinstance(exc.code, str):
                salida.write(exc.code)
    return rc, salida.getvalue()


def _filas(entorno):
    """Before: el libro puede existir en la raiz temporal.
    During: carga sus lineas JSON en orden.
    After: devuelve una lista de filas o una lista vacia.
    """
    libro = entorno.root / "copias.jsonl"
    return (
        [json.loads(line) for line in libro.read_text(encoding="utf-8").splitlines()]
        if libro.exists()
        else []
    )


def _rehace(entorno, nombre: str, destino: Path, *args):
    """Before: ``nombre`` identifica un bundle y ``destino`` no existe.
    During: llama al modo de rehacer sin pasar fuentes de la copia.
    After: devuelve rc y salida de ``main``.
    """
    salida = io.StringIO()
    orden = [
        "--archive-root",
        str(entorno.root),
        "--rehace",
        nombre,
        "--a",
        str(destino),
        *args,
    ]
    with contextlib.redirect_stdout(salida):
        try:
            rc = nightly_copy.main(orden)
        except SystemExit as exc:
            rc = 1 if isinstance(exc.code, str) else (exc.code or 0)
            if isinstance(exc.code, str):
                salida.write(exc.code)
    return rc, salida.getvalue()


def _copia(entorno):
    """Before: ``entorno`` tiene fuentes validas.
    During: ejecuta una copia aplicada y localiza su carpeta final.
    After: devuelve la carpeta y la salida.
    """
    rc, salida = _ejecuta(entorno, "--apply")
    copias = sorted((entorno.root / "copias").glob("*Z"))
    return copias[-1] if rc == 0 and copias else None, salida


def _lista(copia):
    """Before: ``copia`` contiene ``papeles.zip``.
    During: lee la lista declarada dentro del zip.
    After: devuelve su objeto JSON.
    """
    with zipfile.ZipFile(copia / "papeles.zip") as z:
        return json.loads(z.read("LISTA.json"))


def _refs(repo):
    """Before: ``repo`` es un repositorio Git.
    During: recoge referencias y añade el HEAD suelto como referencia explícita.
    After: devuelve pares ``(objeto, nombre)`` ordenables.
    """
    rows = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)").splitlines()
    rows.append(f"{_git(repo, 'rev-parse', 'HEAD')} HEAD")
    return sorted(tuple(row.split(" ", 1)) for row in rows)


@pytest.mark.parametrize("modo", ["rama", "suelto"], ids=["rama", "suelto"])
def test_q01_se_recupera(entorno, reloj, modo):
    """Q-01: lo copiado se recupera igual.

    Before: el repositorio tiene referencias publicadas y el vuelo tiene papeles.
    During: copia, elimina los vuelos y recupera un fichero y el repositorio.
    After: bytes, referencias y commit recuperado coinciden con el origen.
    """
    if modo == "suelto":
        _git(entorno.repo, "checkout", "-q", "--detach")
        (entorno.repo / "a.txt").write_text("tres", encoding="utf-8")
        _git(entorno.repo, "commit", "-qam", "tres")
    origen_refs = sorted(
        x for x in _refs(entorno.repo) if x[1] != "HEAD" and "refs/t3" not in x[1]
    )
    head = _git(entorno.repo, "rev-parse", "HEAD")
    esperados = (entorno.flights / "v1/diseno/papel.md").read_bytes()
    copia, _ = _copia(entorno)
    del copia
    shutil.rmtree(entorno.flights)
    destino_fichero = entorno.tmp / "rf"
    rc_fichero, _ = _recupera(entorno, "v1/diseno/papel.md", destino_fichero)
    destino_repo = entorno.tmp / "rr"
    rc_repo, _ = _rehace(entorno, "motor", destino_repo)
    try:
        refs = sorted(
            tuple(row.split(" ", 1))
            for row in _git(
                destino_repo, "for-each-ref", "--format=%(objectname) %(refname)"
            ).splitlines()
        )
    except (OSError, subprocess.CalledProcessError):
        refs = []
    assert (rc_fichero, rc_repo) == (0, 0), f"q-01 {modo}: rc: {(rc_fichero, rc_repo)}"
    recuperado = (destino_fichero / "v1/diseno/papel.md").read_bytes()
    assert recuperado == esperados, f"q-01 {modo}: fichero: {recuperado!r}"
    assert refs == sorted([*origen_refs, (head, "refs/copia/HEAD")]), (
        f"q-01 {modo}: refs: {refs}"
    )
    assert _git(destino_repo, "rev-parse", "HEAD") == head and (
        destino_repo / "a.txt"
    ).read_text(encoding="utf-8") == ("tres" if modo == "suelto" else "dos"), (
        f"q-01 {modo}: commit: {head}"
    )


def _bytes_de(raiz: Path) -> dict[str, bytes]:
    """Before: ``raiz`` es un repositorio de juguete en reposo.
    During: lee todos sus ficheros, tambien los de ``.git``.
    After: devuelve sus bytes por ruta relativa.
    """
    return {
        f.relative_to(raiz).as_posix(): f.read_bytes()
        for f in raiz.rglob("*")
        if f.is_file()
    }


@pytest.mark.parametrize("puestas", ["GIT_DIR", "GIT_DIR GIT_WORK_TREE"])
@pytest.mark.parametrize("modo", ["copia", "rehace"])
def test_480u_git_apuntando_a_otro_repositorio(
    entorno, reloj, modo, puestas, monkeypatch
):
    """480u: con GIT_DIR, sola o con GIT_WORK_TREE, en otro repositorio, ni se lee ni se toca.

    Before: hay un repositorio ajeno con su commit y, para rehacer, una copia sana.
    During: hace la copia o la rehace con esas variables puestas y apunta cada orden de Git.
    After: el ajeno conserva todos sus bytes y lo copiado o rehecho es el repositorio pedido.
    """
    ajeno = entorno.tmp / "ajeno"
    ajeno.mkdir()
    _git(ajeno, "init", "-q")
    (ajeno / "suyo.txt").write_text("ajeno", encoding="utf-8")
    _git(ajeno, "add", ".")
    _git(ajeno, "commit", "-qm", "ajeno")
    head = _git(entorno.repo, "rev-parse", "HEAD")
    destino = entorno.tmp / "rr"
    if modo == "rehace":
        assert _copia(entorno)[0]
    antes = _bytes_de(ajeno)
    ordenes = []
    real = subprocess.run

    def apunta(orden, *args, **kwargs):
        ordenes.append((orden, kwargs.get("env")))
        return real(orden, *args, **kwargs)

    with monkeypatch.context() as m:
        m.delenv("GIT_OPTIONAL_LOCKS", raising=False)
        m.setenv("GIT_DIR", str(ajeno / ".git"))
        if "GIT_WORK_TREE" in puestas:
            m.setenv("GIT_WORK_TREE", str(ajeno))
        m.setattr(nightly_copy.subprocess, "run", apunta)
        try:
            if modo == "copia":
                hecha, salida = _copia(entorno)
            else:
                hecha, salida = _rehace(entorno, "motor", destino)
        except (subprocess.CalledProcessError, p7_common.ArchiveError) as exc:
            hecha, salida = None, str(exc)
    assert _bytes_de(ajeno) == antes, f"480u {modo}: el ajeno ha cambiado: {salida}"
    if modo == "copia":
        assert hecha, f"480u copia: {salida}"
        sello = json.loads((hecha / "copia.json").read_text(encoding="utf-8"))
        assert sello["datos"]["motor"]["head"] == head, f"480u copia: {sello['datos']}"
    else:
        assert hecha == 0, f"480u rehace: {salida}"
        assert _git(destino, "rev-parse", "HEAD") == head
        assert (destino / "a.txt").read_text(encoding="utf-8") == "dos"
    de_git = [(o, env) for o, env in ordenes if o[0] == "git"]
    assert de_git, f"480u {modo}: no se ha visto ninguna orden de Git"
    for orden, env in de_git:
        assert env is not None and not {"GIT_DIR", "GIT_WORK_TREE"} & set(env), orden
        assert orden[1] == "init" or env["GIT_OPTIONAL_LOCKS"] == "0", orden


def test_q01_restaura_carpeta(entorno, reloj):
    """Q-01c: restaurar una carpeta no arrastra a sus hermanas.

    Before: hay dos carpetas de papeles y el fichero principal tiene una fecha vieja.
    During: copia y restaura solo ``v1/diseno``.
    After: entra solo el fichero pedido y conserva su mtime.
    """
    otro = entorno.flights / "v1/diseno2/otro.md"
    otro.parent.mkdir(parents=True)
    otro.write_text("otro", encoding="utf-8")
    viejo = 1_600_000_000_000_000_000
    papel = entorno.flights / "v1/diseno/papel.md"
    os.utime(papel, ns=(viejo, viejo))
    _copia(entorno)
    destino = entorno.tmp / "rc"
    rc, _ = _recupera(entorno, "v1/diseno", destino)
    encontrados = sorted(
        p.relative_to(destino).as_posix() for p in destino.rglob("*") if p.is_file()
    )
    assert rc == 0, f"q-01c: rc: {rc}"
    assert encontrados == ["v1/diseno/papel.md"], f"q-01c: justo: {encontrados}"
    assert (destino / "v1/diseno/papel.md").stat().st_mtime_ns == viejo, (
        f"q-01c: fecha: {destino}"
    )


def test_q01_el_sello_vale_para_rotar(entorno, reloj):
    """Q-01s: el sello de una copia sirve para la rotacion.

    Before: se crea una copia completa con nombre UTC.
    During: se valida con la comprobacion profunda de rotacion.
    After: la copia es sana y su nombre casa con la familia declarada.
    """
    copia, _ = _copia(entorno)
    tabla = json.loads(
        (
            Path(__file__).resolve().parents[2] / ".agent/config/archive_rotation.json"
        ).read_text(encoding="utf-8")
    )
    fam = next(item for item in tabla["familias"] if item["nombre"] == "copia nocturna")
    assert rotate_archive.sana(copia, a_fondo=True), f"q-01s: sana: {copia}"
    assert re.fullmatch(fam["unidad"], copia.name), f"q-01s: nombre: {copia.name}"


@pytest.mark.parametrize(
    "caso",
    ["otras_refs", "falta_etiqueta", "zip_distinto", "zip_roto"],
    ids=["otras_refs", "falta_etiqueta", "zip_distinto", "zip_roto"],
)
def test_q02_sin_rehacer_no_hay_copia(entorno, caso, monkeypatch):
    """Q-02: una copia que no se verifica no se publica.

    Before: se prepara una mutacion de referencias o de lectura del zip.
    During: ejecuta una pasada aplicada con la mutacion activa.
    After: rc 1, sin carpeta final y con la fila fallida en el libro.
    """
    if caso == "otras_refs":
        real = nightly_copy.git

        def fake(repo, *args, **kwargs):
            if repo.name.endswith(".prueba") and args and args[0] == "for-each-ref":
                return ""
            return real(repo, *args, **kwargs)

        monkeypatch.setattr(nightly_copy, "git", fake)
    elif caso == "falta_etiqueta":
        monkeypatch.setattr(
            nightly_copy, "REFS", tuple(x for x in nightly_copy.REFS if x != "--tags")
        )
    else:
        real_read = nightly_copy.zipfile.ZipFile.read

        def bad_read(z, name, *args):
            if caso == "zip_roto" and str(name).endswith(".md"):
                raise zipfile.BadZipFile("roto")
            data = real_read(z, name, *args)
            return data + b"!" if str(name).endswith(".md") else data

        monkeypatch.setattr(nightly_copy.zipfile.ZipFile, "read", bad_read)
    rc, _ = _ejecuta(entorno, "--apply")
    directas = list((entorno.root / "copias").iterdir())
    filas = _filas(entorno)
    assert rc == 1, f"q-02 {caso}: rc: {rc}"
    assert all(p.name.endswith(".tmp") for p in directas), (
        f"q-02 {caso}: publicada: {directas}"
    )
    assert filas[-1]["rc"] == 1 and filas[-1]["aplicado"] is True, (
        f"q-02 {caso}: libro: {filas[-1]}"
    )


@pytest.mark.parametrize("caso", ["zip", "repositorio"], ids=["zip", "repositorio"])
def test_q03_la_siguiente_limpia(entorno, reloj, caso, monkeypatch):
    """Q-03: una noche cortada se limpia antes de la siguiente.

    Before: una pasada deja un temporal, y en el caso de repositorio también un bare de prueba.
    During: retira la mutacion, adelanta el reloj una hora y repite la copia.
    After: solo queda una carpeta final y la nueva copia es buena.
    """
    with monkeypatch.context() as m:
        if caso == "zip":
            real_read = nightly_copy.zipfile.ZipFile.read

            def bad_read(z, name, *args):
                data = real_read(z, name, *args)
                return data + b"!" if str(name).endswith(".md") else data

            m.setattr(nightly_copy.zipfile.ZipFile, "read", bad_read)
        else:
            real = nightly_copy.git

            def fake(repo, *args, **kwargs):
                if repo.name.endswith(".prueba") and args and args[0] == "for-each-ref":
                    return ""
                return real(repo, *args, **kwargs)

            m.setattr(nightly_copy, "git", fake)
        rc_roto, _ = _ejecuta(entorno, "--apply")
    restos = [p for p in (entorno.root / "copias").rglob("*") if p.is_file()]
    if caso == "repositorio":
        restos = [p for p in restos if ".prueba" in p.as_posix()]
        restos = [p for p in restos if not p.stat().st_mode & stat.S_IWRITE]
    assert restos, f"q-03 {caso}: resto: {restos}"
    reloj.actual += dt.timedelta(hours=1)
    rc, salida = _ejecuta(entorno, "--apply")
    copias = sorted(p.name for p in (entorno.root / "copias").glob("*Z"))
    entradas = sorted(p.name for p in (entorno.root / "copias").iterdir())
    assert rc_roto == 1, f"q-03 {caso}: rc: {rc_roto}"
    assert rc == 0, f"q-03 {caso}: rc: {rc}; salida: {salida}"
    assert entradas == copias, f"q-03 {caso}: una: {entradas}"


@pytest.mark.parametrize(
    "caso",
    ["otro_nombre", "enlace_dentro", "es_enlace"],
    ids=["otro_nombre", "enlace_dentro", "es_enlace"],
)
def test_q03_lo_ajeno_se_queda(entorno, caso):
    """Q-03a: un temporal ajeno no se borra.

    Before: ``copias`` tiene un temporal con nombre ajeno o con un enlace.
    During: ejecuta una copia aplicada que debe conservar ese temporal.
    After: el temporal y sus datos siguen, y el sello nombra el resto ajeno.
    """
    copias = entorno.root / "copias"
    copias.mkdir()
    exterior = entorno.tmp / "exterior"
    exterior.mkdir()
    temporal = copias / (
        "guardar.tmp" if caso == "otro_nombre" else "20270601T000000Z.tmp"
    )
    if caso == "otro_nombre":
        temporal.mkdir()
        (temporal / "x.md").write_text("x", encoding="utf-8")
    elif caso == "enlace_dentro":
        temporal.mkdir()
        (exterior / "f.md").write_text("f", encoding="utf-8")
        _enlaza(exterior, temporal / "enl")
    else:
        (exterior / "f.md").write_text("f", encoding="utf-8")
        _enlaza(exterior, temporal)
    rc, salida = _ejecuta(entorno, "--apply")
    # Por su ruta: rglob entra en una junction de Windows y no en un enlace de Linux.
    sigue = {
        "otro_nombre": temporal / "x.md",
        "enlace_dentro": temporal / "enl" / "f.md",
        "es_enlace": temporal / "f.md",
    }[caso]
    assert rc == 0, f"q-03a {caso}: rc: {rc}"
    assert sigue.is_file(), f"q-03a {caso}: sigue: {list(copias.iterdir())}"
    if caso != "otro_nombre":
        assert p7_common.is_reparse_or_link(sigue.parent) and sigue.samefile(
            exterior / "f.md"
        ), f"q-03a {caso}: sigue el enlace: {sigue.parent}"
    assert f"NO ES SUYO, SE QUEDA: {temporal}" in salida and _filas(entorno)[-1][
        "datos"
    ]["ajenos"] == [temporal.name], f"q-03a {caso}: nombra: {salida}"
    assert len(list(copias.glob("*Z"))) == 1, (
        f"q-03a {caso}: una: {list(copias.iterdir())}"
    )


def test_q03_copias_es_un_enlace(entorno):
    """Q-03e: una carpeta ``copias`` enlazada bloquea la pasada.

    Before: ``copias`` apunta a una carpeta externa con un temporal.
    During: ejecuta una copia aplicada.
    After: rc 1 y el temporal externo queda intacto.
    """
    exterior = entorno.tmp / "copias_fuera"
    temporal = exterior / "20270601T000000Z.tmp"
    temporal.mkdir(parents=True)
    (temporal / "x.md").write_text("x", encoding="utf-8")
    _enlaza(exterior, entorno.root / "copias")
    rc, _ = _ejecuta(entorno, "--apply")
    assert rc == 1, f"q-03e: rc: {rc}"
    assert (temporal / "x.md").read_text(encoding="utf-8") == "x", (
        f"q-03e: fuera: {temporal}"
    )


@pytest.mark.parametrize(
    "caso",
    [
        "clave_texto",
        "clave_gz",
        "clave_utf16",
        "env",
        "private_fichero",
        "base",
        "credenciales",
        "binario",
        "privada_carpeta",
        "clon",
        "desnudo",
        "enlace",
        "enlace_fichero",
        "gz_roto",
        "utf32",
        "clave_json",
        "clave_json_escapada",
    ],
    ids=[
        "clave_texto",
        "clave_gz",
        "clave_utf16",
        "env",
        "private_fichero",
        "base",
        "credenciales",
        "binario",
        "privada_carpeta",
        "clon",
        "desnudo",
        "enlace",
        "enlace_fichero",
        "gz_roto",
        "utf32",
        "clave_json",
        "clave_json_escapada",
    ],
)
def test_q04_nada_delicado(entorno, caso, monkeypatch):  # noqa: C901
    """Q-04: nada delicado llega al zip.

    Before: se añade una sola clase de contenido delicado al vuelo.
    During: copia y examina ``LISTA.json``, los nombres y todos los bytes publicados.
    After: el elemento queda fuera con el motivo exacto y la marca no se filtra.
    """
    root = entorno.flights / "v1"
    clave = "api_" + 'key = "' + MARCA + '"'
    esperado = None
    if caso == "clave_texto":
        (root / "n.md").write_text(clave, encoding="utf-8")
        esperado = ("v1/n.md", "forma de clave")
    elif caso == "clave_gz":
        with gzip.open(root / "n.gz", "wb") as handle:
            handle.write(clave.encode())
        esperado = ("v1/n.gz", "forma de clave")
    elif caso == "clave_utf16":
        (root / "n.txt").write_text(clave, encoding="utf-16")
        esperado = ("v1/n.txt", "forma de clave")
    elif caso == "env":
        (root / ".ENV").write_text(MARCA)
        esperado = ("v1/.ENV", "nombre delicado, base o enlace")
    elif caso == "private_fichero":
        (root / "Private").write_text(MARCA)
        esperado = ("v1/Private", "nombre delicado, base o enlace")
    elif caso == "base":
        (root / "b.sqlite").write_text(MARCA)
        esperado = ("v1/b.sqlite", "nombre delicado, base o enlace")
    elif caso == "credenciales":
        (root / ".credentials.json").write_text(MARCA)
        esperado = ("v1/.credentials.json", "nombre delicado, base o enlace")
    elif caso == "binario":
        (root / "bin").write_bytes(b"a\0b")
        esperado = ("v1/bin", "no es texto")
    elif caso == "privada_carpeta":
        (root / "Privada").mkdir()
        (root / "Privada/s.md").write_text(MARCA)
        esperado = ("v1/Privada", "carpeta excluida o enlace")
    elif caso == "clon":
        (root / "clon/.git").mkdir(parents=True)
        (root / "clon/x.md").write_text(MARCA)
        esperado = ("v1/clon", "repositorio")
    elif caso == "desnudo":
        (root / "desnudo/objects").mkdir(parents=True)
        (root / "desnudo/refs").mkdir()
        (root / "desnudo/HEAD").write_text(MARCA)
        esperado = ("v1/desnudo", "repositorio")
    elif caso == "enlace":
        exterior = entorno.tmp / "fuera"
        exterior.mkdir()
        (exterior / "f.md").write_text(MARCA)
        _enlaza(exterior, root / "enl")
        esperado = ("v1/enl", "carpeta excluida o enlace")
    elif caso == "enlace_fichero":
        (root / "e.md").write_text(MARCA)
        original = nightly_copy.p7_common.is_reparse_or_link
        monkeypatch.setattr(
            nightly_copy.p7_common,
            "is_reparse_or_link",
            lambda path: path.name == "e.md" or original(path),
        )
        esperado = ("v1/e.md", "nombre delicado, base o enlace")
    elif caso == "gz_roto":
        datos = bytearray(gzip.compress(MARCA.encode("utf-8")))
        datos[10] ^= 0xFF
        (root / "r.gz").write_bytes(datos)
        try:
            gzip.decompress(bytes(datos))
        except zlib.error:
            lanza = True
        else:
            lanza = False
        assert lanza, f"q-04 {caso}: lanza: {lanza}"
        esperado = ("v1/r.gz", "gz ilegible")
    else:
        if caso == "utf32":
            (root / "u.txt").write_bytes(clave.encode("utf-32"))
            esperado = ("v1/u.txt", "no es texto")
        elif caso == "clave_json":
            (root / "n.json").write_text(json.dumps({"token": MARCA}), encoding="utf-8")
            esperado = ("v1/n.json", "forma de clave")
        else:
            (root / "n.jsonl").write_text(
                json.dumps(json.dumps({"token": MARCA})) + "\n", encoding="utf-8"
            )
            esperado = ("v1/n.jsonl", "forma de clave")
    rc, salida = _ejecuta(entorno, "--apply")
    copias = sorted((entorno.root / "copias").glob("*Z"))
    assert rc == 0, f"q-04 {caso}: rc: {rc}"
    copia = copias[-1]
    lista = _lista(copia)
    with zipfile.ZipFile(copia / "papeles.zip") as z:
        contenido = b"".join(z.read(name) for name in z.namelist())
    libro = (entorno.root / "copias.jsonl").read_bytes()
    sello = (copia / "copia.json").read_bytes()
    assert lista["fuera"] == [list(esperado)], f"q-04 {caso}: fuera: {lista['fuera']}"
    with zipfile.ZipFile(copia / "papeles.zip") as z:
        names = sorted(z.namelist())
    assert names == ["LISTA.json", "v1/diseno/papel.md", "v1/roster.json"], (
        f"q-04 {caso}: dentro: {copia}"
    )
    sitios = {
        "zip": contenido,
        "libro": libro,
        "sello": sello,
        "salida": salida.encode(),
    }
    con_valor = [sitio for sitio, datos in sitios.items() if MARCA.encode() in datos]
    assert con_valor == [], f"q-04 {caso}: valor: ha salido en {con_valor}"


@pytest.mark.parametrize(
    "caso", ["gz", "utf16", "json_vacio"], ids=["gz", "utf16", "json_vacio"]
)
def test_q04_lo_limpio_entra(entorno, caso):
    """Q-04l: un gzip y un UTF-16 sin clave entran sin cambiar sus bytes.

    Before: se añade un fichero limpio al vuelo.
    During: copia y lee su entrada del zip.
    After: rc 0 y los bytes son exactamente los del original.
    """
    path = (
        entorno.flights
        / "v1"
        / (
            "bien.gz"
            if caso == "gz"
            else "bien.txt"
            if caso == "utf16"
            else "bien.json"
        )
    )
    if caso == "gz":
        with gzip.open(path, "wb") as handle:
            handle.write(b"hola")
    elif caso == "utf16":
        path.write_text("hola", encoding="utf-16")
    else:
        path.write_text(
            '{"token": null}\n{"token": "<token>"}\n"token": ""\nun_identificador_largo_sin_nada\n',
            encoding="utf-8",
        )
    original = path.read_bytes()
    rc, _ = _ejecuta(entorno, "--apply")
    copia = sorted((entorno.root / "copias").glob("*Z"))[-1]
    with zipfile.ZipFile(copia / "papeles.zip") as z:
        names = z.namelist()
        dentro = z.read(f"v1/{path.name}") if f"v1/{path.name}" in names else None
    assert rc == 0, f"q-04l {caso}: rc: {rc}"
    assert dentro is not None, f"q-04l {caso}: entra: {names}"
    assert dentro == original, f"q-04l {caso}: entra: {dentro}"


@pytest.mark.parametrize("caso", ["una_vez", "siempre"], ids=["una_vez", "siempre"])
def test_q05_lo_que_cambia(entorno, caso, monkeypatch):
    """Q-05: un fichero que cambia se lee de nuevo.

    Before: ``roster.json`` puede cambiar después de una lectura.
    During: envuelve ``Path.read_bytes`` y ejecuta una copia.
    After: el zip contiene la lectura correcta y marca un cambio persistente.
    """
    real = Path.read_bytes
    lecturas = [0]

    def mueve(path):
        data = real(path)
        if path.name == "roster.json":
            lecturas[0] += 1
            if (caso == "una_vez" and lecturas[0] == 1) or caso == "siempre":
                path.write_text(
                    '{"a":1}' if lecturas[0] == 1 else '{"b":222}', encoding="utf-8"
                )
        return data

    monkeypatch.setattr(Path, "read_bytes", mueve)
    rc, _ = _ejecuta(entorno, "--apply")
    copia = sorted((entorno.root / "copias").glob("*Z"))[-1]
    with zipfile.ZipFile(copia / "papeles.zip") as z:
        roster = z.read("v1/roster.json")
        cambiaban = json.loads(z.read("LISTA.json"))["cambiaban"]
    assert rc == 0, f"q-05 {caso}: rc: {rc}"
    assert roster == b'{"a":1}', f"q-05 {caso}: ultimo: {roster}"
    assert cambiaban == ([] if caso == "una_vez" else ["v1/roster.json"]), (
        f"q-05 {caso}: cambiaban: {cambiaban}"
    )


@pytest.mark.parametrize(
    "caso",
    ["desaparece", "carpeta_ciega", "fichero_negado"],
    ids=["desaparece", "carpeta_ciega", "fichero_negado"],
)
def test_q05_lo_que_no_se_lee(entorno, caso, monkeypatch):
    """Q-05n: lo que no se puede leer queda apuntado.

    Before: desaparece un fichero, falla una carpeta o se niega un fichero.
    During: activa la falla correspondiente durante el recorrido.
    After: la lista lleva la ruta y el libro explica los casos sin lectura.
    """
    if caso == "desaparece":
        original = nightly_copy.lee

        def desaparece(path):
            if path.name == "roster.json":
                raise FileNotFoundError(path)
            return original(path)

        monkeypatch.setattr(nightly_copy, "lee", desaparece)
        esperado = ["v1/roster.json", "ha desaparecido mientras se copiaba"]
    elif caso == "fichero_negado":
        original = nightly_copy.lee

        def negado(path):
            if path.name == "roster.json":
                raise PermissionError(path)
            return original(path)

        monkeypatch.setattr(nightly_copy, "lee", negado)
        esperado = ["v1/roster.json", "no se deja leer: PermissionError"]
    else:
        carpeta = entorno.flights / "v1/ciega"
        carpeta.mkdir()
        original_scandir = nightly_copy.os.scandir

        def ciega(path):
            if str(path).endswith("ciega"):
                raise PermissionError(13, "no", str(path))
            return original_scandir(path)

        monkeypatch.setattr(nightly_copy.os, "scandir", ciega)
        esperado = ["v1/ciega", "no se deja leer: PermissionError"]
    rc, _ = _ejecuta(entorno, "--apply")
    copia = sorted((entorno.root / "copias").glob("*Z"))[-1]
    lista = _lista(copia)
    motivo = _filas(entorno)[-1]["motivo"]
    assert rc == 0, f"q-05n {caso}: rc: {rc}"
    assert lista["fuera"] == [esperado], f"q-05n {caso}: fuera: {lista['fuera']}"
    assert motivo == (
        ""
        if caso == "desaparece"
        else "copia hecha, pero al menos 1 rutas no se han dejado leer"
    ), f"q-05n {caso}: motivo: {motivo}"


@pytest.mark.parametrize(
    "caso", ["sana", "danada", "otro_dia"], ids=["sana", "danada", "otro_dia"]
)
def test_q06_una_al_dia(entorno, reloj, caso):
    """Q-06: hay una copia al dia y otra si la actual esta dañada.

    Before: se crea una primera copia con el reloj controlado.
    During: repite el tick tras una hora, un daño o un día completo.
    After: la cantidad de carpetas es la esperada para el caso.
    """
    _copia(entorno)
    if caso == "danada":
        z = sorted((entorno.root / "copias").glob("*Z"))[-1] / "papeles.zip"
        data = z.read_bytes()
        z.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        reloj.actual += dt.timedelta(hours=1)
    elif caso == "otro_dia":
        reloj.actual += dt.timedelta(days=1)
    else:
        reloj.actual += dt.timedelta(hours=1)
    rc, _ = _ejecuta(entorno, "--apply")
    quedan = len(list((entorno.root / "copias").glob("*Z")))
    esperado = {"sana": 1, "danada": 2, "otro_dia": 2}[caso]
    assert rc == 0, f"q-06 {caso}: rc: {rc}"
    assert quedan == esperado, f"q-06 {caso}: quedan: {quedan}"


def test_q06_en_seco(entorno):
    """Q-06s: el modo en seco no escribe.

    Before: la raiz temporal contiene solo las fuentes de prueba.
    During: ejecuta la orden sin ``--apply``.
    After: el listado recursivo no cambia y rc es cero.
    """
    antes = sorted(
        p.relative_to(entorno.tmp).as_posix() for p in entorno.tmp.rglob("*")
    )
    rc, _ = _ejecuta(entorno)
    despues = sorted(
        p.relative_to(entorno.tmp).as_posix() for p in entorno.tmp.rglob("*")
    )
    assert antes == despues, f"q-06s: igual: {(antes, despues)}"
    assert rc == 0, f"q-06s: rc: {rc}"


def test_q06_el_libro_tiene_fin(entorno):
    """Q-06l: el libro conserva un limite de 400 filas.

    Before: el libro tiene mas filas que el limite.
    During: ejecuta una copia aplicada.
    After: quedan exactamente 400 filas y la ultima es la pasada nueva.
    """
    libro = entorno.root / "copias.jsonl"
    libro.write_text("{}\n" * (nightly_copy.FILAS + 5), encoding="utf-8")
    _copia(entorno)
    lineas = libro.read_text(encoding="utf-8").splitlines()
    assert len(lineas) == nightly_copy.FILAS, f"q-06l: limite: {len(lineas)}"
    assert json.loads(lineas[-1])["rc"] == 0, f"q-06l: ultima: {lineas[-1]}"


@pytest.mark.parametrize(
    "caso", ["parar", "en_puerta", "cerrojo"], ids=["parar", "en_puerta", "cerrojo"]
)
def test_q07_espera(entorno, caso):
    """Q-07: espera ante parada, puerta o cerrojo.

    Before: se instala una condición de espera concreta.
    During: ejecuta una pasada aplicada.
    After: no publica cuando corresponde y el libro distingue espera de cerrojo.
    """
    if caso == "parar":
        (entorno.root / "PARAR").write_text("", encoding="utf-8")
    elif caso == "en_puerta":
        puerta = entorno.flights / "a/cola_pytest/1.json"
        puerta.parent.mkdir(parents=True)
        puerta.write_text('{"estado":"en_puerta"}', encoding="utf-8")
    else:
        (entorno.root / ".p7.lock").write_text(
            json.dumps({"pid": os.getpid(), "cwd": str(entorno.tmp)}), encoding="utf-8"
        )
    rc, salida = _ejecuta(entorno, "--apply")
    filas = _filas(entorno)
    assert not list((entorno.root / "copias").glob("*Z")), (
        f"q-07 {caso}: sin_copia: {salida}"
    )
    assert rc == ({"parar": 0, "en_puerta": 0, "cerrojo": 1}[caso]), (
        f"q-07 {caso}: rc: {rc}"
    )
    assert (
        filas[-1]["aplicado"]
        is ({"parar": False, "en_puerta": False, "cerrojo": True}[caso])
    ), f"q-07 {caso}: aplicado: {filas[-1]}"
    if caso == "cerrojo":
        assert (entorno.root / ".p7.lock").read_text(encoding="utf-8") == json.dumps(
            {"pid": os.getpid(), "cwd": str(entorno.tmp)}
        ), f"q-07 {caso}: cerrojo: {salida}"


@pytest.mark.parametrize("caso", ["bien", "falla"], ids=["bien", "falla"])
def test_q07_cerrojo(entorno, caso, monkeypatch):
    """Q-07c: el cerrojo se toma y se suelta incluso ante error.

    Before: se envuelve ``copia`` para observar el cerrojo.
    During: fuerza una copia correcta o un ``ArchiveError``.
    After: el cerrojo estaba durante la copia y no queda al terminar.
    """
    observaciones = []
    original = nightly_copy.copia

    def envuelta(*args, **kwargs):
        llave = entorno.root / ".p7.lock"
        dueno = json.loads(llave.read_text("utf-8"))["pid"] if llave.exists() else None
        observaciones.append(dueno)
        if caso == "falla":
            raise p7_common.ArchiveError("falla de prueba")
        return original(*args, **kwargs)

    monkeypatch.setattr(nightly_copy, "copia", envuelta)
    rc, _ = _ejecuta(entorno, "--apply")
    assert observaciones == [os.getpid()], f"q-07c {caso}: toma: {observaciones}"
    assert not (entorno.root / ".p7.lock").exists(), (
        f"q-07c {caso}: suelta: {entorno.root}"
    )
    assert rc == (0 if caso == "bien" else 1), f"q-07c {caso}: rc: {rc}"


@pytest.mark.parametrize(
    "caso", ["sin_disco", "sin_sitio"], ids=["sin_disco", "sin_sitio"]
)
def test_q08_sin_disco_o_sin_sitio(entorno, caso, monkeypatch):
    """Q-08: sin disco o sin sitio no se crea una raiz.

    Before: la raiz falta o el espacio libre requerido es imposible.
    During: ejecuta la copia aplicada.
    After: rc 4 y no aparece una raiz o carpeta de copias nueva.
    """
    if caso == "sin_disco":
        shutil.rmtree(entorno.root)
    else:
        monkeypatch.setattr(nightly_copy, "MINIMO_LIBRE", 10**18)
    rc, salida = _ejecuta(entorno, "--apply")
    assert (
        not entorno.root.exists()
        if caso == "sin_disco"
        else not (entorno.root / "copias").exists()
    ), f"q-08 {caso}: no_crea: {salida}"
    assert rc == 4, f"q-08 {caso}: rc: {rc}"


@pytest.mark.parametrize(
    "caso",
    ["existe", "no_esta", "danada", "bundle_danado", "sin_repositorio"],
    ids=["existe", "no_esta", "danada", "bundle_danado", "sin_repositorio"],
)
def test_q09_recuperar_no_engana(entorno, caso):
    """Q-09: recuperar no pisa ni engaña.

    Before: se prepara una carpeta existente, una ruta ausente o una copia dañada.
    During: ejecuta la recuperación solicitada.
    After: devuelve el rc contractual y no escribe un destino inválido.
    """
    copia, _ = _copia(entorno)
    destino = entorno.tmp / "dest"
    if caso == "existe":
        destino.mkdir()
        (destino / "x").write_text("x")
        antes = sorted(p.relative_to(destino).as_posix() for p in destino.rglob("*"))
        rc, _ = _recupera(entorno, "v1/diseno/papel.md", destino)
    elif caso == "no_esta":
        rc, _ = _recupera(entorno, "v1/no", destino)
        antes = []
    elif caso == "danada":
        path = copia / "papeles.zip"
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        rc, _ = _recupera(entorno, "v1/diseno/papel.md", destino)
        antes = []
    elif caso == "bundle_danado":
        sello = copia / "copia.json"
        data = json.loads(sello.read_text(encoding="utf-8"))
        data["ficheros"]["motor.bundle"]["sha256"] = "0" * 64
        sello.write_text(json.dumps(data), encoding="utf-8")
        rc, _ = _rehace(entorno, "motor", destino)
        antes = []
    else:
        rc, _ = _rehace(entorno, "otro", destino)
        antes = []
    despues = (
        sorted(p.relative_to(destino).as_posix() for p in destino.rglob("*"))
        if destino.exists()
        else []
    )
    esperado = {
        "existe": 2,
        "no_esta": 1,
        "danada": 1,
        "bundle_danado": 1,
        "sin_repositorio": 2,
    }[caso]
    assert rc == esperado, f"q-09 {caso}: rc: {rc}"
    assert despues == antes, f"q-09 {caso}: sin_escribir: {despues}"


@pytest.mark.parametrize("caso", ["ultima", "pedida"], ids=["ultima", "pedida"])
def test_q09_elige_copia(entorno, reloj, caso):
    """Q-09e: se elige la copia ultima o la pedida.

    Before: existen dos copias de dias consecutivos con distinto papel.
    During: restaura la copia seleccionada explícita o implícitamente.
    After: el contenido corresponde a la copia que toca.
    """
    primera, _ = _copia(entorno)
    papel = entorno.flights / "v1/diseno/papel.md"
    papel.write_text("segundo", encoding="utf-8")
    reloj.actual += dt.timedelta(days=1)
    segunda, _ = _copia(entorno)
    destino = entorno.tmp / "elige"
    extra = [] if caso == "ultima" else ["--copia", primera.name]
    rc, _ = _recupera(entorno, "v1/diseno/papel.md", destino, *extra)
    contenido = (
        (destino / "v1/diseno/papel.md").read_text(encoding="utf-8")
        if destino.exists()
        else ""
    )
    esperado = "segundo" if caso == "ultima" else "hola ñ"
    assert rc == 0, f"q-09e {caso}: rc: {rc}"
    assert contenido == esperado, (
        f"q-09e {caso}: cual: {segunda if caso == 'ultima' else primera}"
    )


@pytest.mark.parametrize(
    "caso",
    ["fichero", "carpeta", "dentro_de_excluida"],
    ids=["fichero", "carpeta", "dentro_de_excluida"],
)
def test_q09_dice_lo_que_falta(entorno, caso):
    """Q-09f: al recuperar se dice qué quedó fuera.

    Before: una clave y una carpeta privada quedan excluidas de la lista.
    During: pide un fichero, una carpeta o un fichero dentro de la excluida.
    After: la salida nombra ruta y motivo sin filtrar la marca.
    """
    clave = "api_" + 'key = "' + MARCA + '"'
    (entorno.flights / "v1/diseno/n.md").write_text(clave, encoding="utf-8")
    (entorno.flights / "v1/Privada").mkdir()
    (entorno.flights / "v1/Privada/s.md").write_text(MARCA, encoding="utf-8")
    _copia(entorno)
    pedido = {
        "fichero": "v1/diseno/n.md",
        "carpeta": "v1/diseno",
        "dentro_de_excluida": "v1/Privada/s.md",
    }[caso]
    destino = entorno.tmp / f"falta_{caso}"
    rc, salida = _recupera(entorno, pedido, destino)
    expected = (
        "NO ESTA EN LA COPIA: v1/Privada: carpeta excluida o enlace"
        if caso == "dentro_de_excluida"
        else "NO ESTA EN LA COPIA: v1/diseno/n.md: forma de clave"
    )
    assert expected in salida.splitlines(), f"q-09f {caso}: dice: {rc}"
    assert MARCA not in salida, f"q-09f {caso}: valor: ha salido la clave"
    assert rc == {"fichero": 1, "carpeta": 0, "dentro_de_excluida": 1}[caso], (
        f"q-09f {caso}: rc: {rc}"
    )


@pytest.mark.parametrize(
    "caso", ["copia", "restaura", "rehace"], ids=["copia", "restaura", "rehace"]
)
def test_q11_las_ordenes_de_m13(entorno, caso):
    """Q-11: las tres ordenes escritas en m-13 son ejecutables.

    Before: m-13 contiene una copia y dos ordenes de recuperación.
    During: extrae la forma de la orden y ejecuta su equivalente temporal.
    After: la linea existe, la copia aplica y las recuperaciones no dan rc 2.
    """
    doc = (
        Path(__file__).resolve().parents[2] / "docs/protocol/rotacion_disco_vuelo.md"
    ).read_text(encoding="utf-8")
    bloque = doc[doc.index("### m-13 ") : doc.index("### d-01 ")]
    lineas = [line for line in bloque.splitlines() if "nightly_copy.py" in line]
    clases = {
        "copia": [line for line in lineas if "--apply" in line],
        "restaura": [line for line in lineas if "--restaura" in line],
        "rehace": [line for line in lineas if "--rehace" in line],
    }
    assert len(clases[caso]) == 1, f"q-11 {caso}: falta: {clases[caso]}"
    linea = clases[caso][0].replace("\\", "/")
    tokens = shlex.split(linea, posix=True)
    inicio = next(
        i for i, token in enumerate(tokens) if token.endswith("nightly_copy.py")
    )
    tokens = tokens[inicio + 1 :]
    valores_repo = iter([f"motor={entorno.repo}", f"destino={entorno.repo}"])
    opciones = []
    i = 0
    while i < len(tokens):
        opcion = tokens[i]
        if opcion == "--apply":
            i += 1
            continue
        opciones.append(opcion)
        if opcion in {
            "--archive-root",
            "--flights-root",
            "--repo",
            "--restaura",
            "--a",
        }:
            i += 1
            valor = next(valores_repo) if opcion == "--repo" else tokens[i]
            if opcion == "--archive-root":
                valor = str(entorno.root)
            elif opcion == "--flights-root":
                valor = str(entorno.flights)
            elif opcion == "--restaura":
                valor = "v1/diseno/papel.md"
            elif opcion == "--a":
                valor = str(entorno.tmp / f"m13_{caso}")
            opciones.append(valor)
        i += 1
    if caso in {"restaura", "rehace"}:
        copia, _ = _copia(entorno)
        del copia
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        try:
            rc = nightly_copy.main(opciones)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    assert rc != 2, f"q-11 {caso}: rc: {rc}"


def _enlaza(destino: Path, enlace: Path) -> None:
    """Before: ``destino`` es una carpeta temporal y ``enlace`` no existe.
    During: crea el unico tipo de enlace admitido por el sistema.
    After: ``enlace`` apunta a ``destino``.
    """
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(destino), str(enlace))
    else:
        os.symlink(destino, enlace, target_is_directory=destino.is_dir())
