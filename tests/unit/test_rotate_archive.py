from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import types
from pathlib import Path

import pytest
from scripts.flight import p7_common, rotate_archive


AHORA = dt.datetime(2027, 6, 2, 12, tzinfo=dt.timezone.utc)
ROOT = Path(__file__).resolve().parents[2]
_LINKS: set[Path] = set()


@pytest.fixture(autouse=True)
def _reloj_y_raiz(tmp_path, monkeypatch):
    """Aisla reloj y rutas de cada prueba en ``tmp_path``.

    Before: la prueba recibe un directorio temporal nuevo.
    During: fija el reloj del rotador y verifica que las rutas de prueba son hijas.
    After: toda ruta productiva usada por la prueba queda bajo ``tmp_path``.
    """

    class Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return AHORA if tz is not None else AHORA.replace(tzinfo=None)

    monkeypatch.setattr(
        rotate_archive,
        "dt",
        types.SimpleNamespace(
            datetime=Frozen,
            timezone=dt.timezone,
            timedelta=dt.timedelta,
            date=dt.date,
        ),
    )

    def dentro(path: Path, etiqueta: str) -> None:
        assert path.absolute().is_relative_to(tmp_path.absolute()), (
            f"r-fixture: {etiqueta} fuera de tmp_path: {path}"
        )

    def acota_pasada(raiz, *args, **kwargs):
        dentro(Path(raiz), "pasada")
        return pasada(raiz, *args, **kwargs)

    def acota_borra(raiz, fam, path):
        dentro(Path(raiz), "borra-raiz")
        dentro(Path(path), "borra-unidad")
        return borra(raiz, fam, path)

    def acota_anota(libro, fila):
        dentro(Path(libro), "anota")
        return anota(libro, fila)

    pasada = rotate_archive.pasada
    borra = rotate_archive.borra
    anota = rotate_archive.anota
    monkeypatch.setattr(rotate_archive, "pasada", acota_pasada)
    monkeypatch.setattr(rotate_archive, "borra", acota_borra)
    monkeypatch.setattr(rotate_archive, "anota", acota_anota)
    try:
        yield
    finally:
        for link in list(_LINKS):
            if link.exists() or link.is_symlink():
                try:
                    link.unlink()
                except (OSError, PermissionError):
                    link.rmdir()
            _LINKS.discard(link)
        for path in sorted(
            tmp_path.rglob("*"), key=lambda item: len(item.parts), reverse=True
        ):
            with contextlib.suppress(OSError):
                path.chmod(path.stat().st_mode | stat.S_IWRITE)


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    """Construye raiz, vuelos y tabla desechables.

    Before: ``tmp_path`` es el espacio temporal de la prueba.
    During: copia la tabla y neutraliza suite y esperas externas.
    After: devuelve solo rutas bajo ``tmp_path``.
    """
    root = tmp_path / "d" / "arch"
    flights = tmp_path / "v"
    table_path = tmp_path / "archive_rotation.json"
    root.mkdir(parents=True, exist_ok=True)
    flights.mkdir(exist_ok=True)
    table = json.loads(
        (ROOT / ".agent" / "config" / "archive_rotation.json").read_text(
            encoding="utf-8"
        )
    )
    _write_table(table_path, table)
    monkeypatch.setattr(
        rotate_archive.retire_worktree, "_live_suite", lambda *a, **k: None
    )
    return root, flights, table_path, table


def _write_table(path: Path, table: dict) -> Path:
    path.write_text(
        json.dumps(table, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _run(root: Path, flights: Path, table: Path, *, apply=False, now=AHORA):
    """Ejecuta siempre ``main`` sobre rutas temporales.

    Before: las tres rutas pertenecen al arbol temporal.
    During: captura la salida JSON del rotador.
    After: devuelve rc, fila y salida textual.
    """
    out = io.StringIO()

    class Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    old_dt = rotate_archive.dt
    rotate_archive.dt = types.SimpleNamespace(
        datetime=Frozen,
        timezone=dt.timezone,
        timedelta=dt.timedelta,
        date=dt.date,
    )
    args = [
        "--archive-root",
        str(root),
        "--flights-root",
        str(flights),
        "--tabla",
        str(table),
    ]
    if apply:
        args.append("--apply")
    try:
        with contextlib.redirect_stdout(out):
            rc = rotate_archive.main(args)
    finally:
        rotate_archive.dt = old_dt
    salida = out.getvalue()
    inicio = salida.find("{\n")
    fila = json.loads(salida[inicio:]) if inicio >= 0 else {}
    return rc, fila, salida


def _stamp(day: dt.datetime) -> str:
    return day.strftime("%Y%m%dT%H%M%SZ")


def _plazo(table: dict, nombre: str, ajuste: int) -> dt.datetime:
    """Before: ``table`` contiene la familia nombrada.
    During: calcula un dia a partir de su plazo y ``ajuste``.
    After: devuelve una fecha caducada o reciente, segun el ajuste.
    """
    familia = next(fam for fam in table["familias"] if fam["nombre"] == nombre)
    return AHORA - dt.timedelta(days=familia["dias"] + ajuste)


def _copy(
    root: Path, day: dt.datetime, *, rehecha=True, content: bytes | None = None
) -> Path:
    """Crea una copia nocturna con sello coherente.

    Before: ``day`` identifica el nombre de la copia.
    During: escribe ``a.zip`` y ``copia.json`` con bytes y huella.
    After: devuelve la carpeta de copia creada.
    """
    stamp = _stamp(day)
    data = content if content is not None else stamp.encode()
    path = root / "copias" / stamp
    path.mkdir(parents=True, exist_ok=True)
    (path / "a.zip").write_bytes(data)
    (path / "copia.json").write_text(
        json.dumps(
            {
                "rehecha": rehecha,
                "ficheros": {
                    "a.zip": {
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _worktree(root: Path, day: dt.datetime, status="RETIRADO", name="x") -> Path:
    """Crea una carpeta retirada y su ultima fila de indice.

    Before: ``day`` y ``status`` representan el estado archivado.
    During: escribe una unidad fechada y la fila JSONL correspondiente.
    After: devuelve la unidad creada.
    """
    path = root / "worktrees" / f"{name}_{_stamp(day)}"
    path.mkdir(parents=True, exist_ok=True)
    (path / "z.zip").write_bytes(b"z")
    index = root / "worktrees" / "index.jsonl"
    with index.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"family": path.name, "status": status}) + "\n")
    return path


def _table(
    tmp_path: Path, base: dict, family: int | None = None, *, total=None
) -> Path:
    """Escribe una variante local de la tabla.

    Before: ``base`` es la copia de configuracion de la prueba.
    During: cambia solo el tope indicado.
    After: devuelve la tabla temporal.
    """
    table = json.loads(json.dumps(base))
    if family is not None:
        table["familias"][family]["tope_gb"] = 1e-9
    if total is not None:
        table["tope_gb"] = 1e-9
    return _write_table(tmp_path / "tabla.json", table)


def _link(link: Path, target: Path) -> None:
    """Crea un enlace de carpeta sin salir del arbol temporal.

    Before: ``target`` existe fuera de la unidad que se inspecciona.
    During: crea junction en Windows o symlink en otros sistemas.
    After: ``link`` es un enlace detectable por el rotador.
    """
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    _LINKS.add(link)


def _json_line(text: str, key: str):
    return [
        json.loads(line)
        for line in text.splitlines()
        if line.strip() and key in json.loads(line)
    ]


def test_r01_quedan_7_y_4(entorno):
    """r-01: conserva siete diarias y cuatro semanales.

    Before: hay 121 copias buenas consecutivas.
    During: ejecuta una pasada aplicada tras cada copia.
    After: nunca supera once y conserva las diarias y semanas exigidas.
    """
    root, flights, table_path, table = entorno
    table["familias"][0]["conserva"] = {"diarias": 7, "semanales": 4}
    _write_table(table_path, table)
    ini = AHORA - dt.timedelta(days=120)
    for i in range(121):
        day = ini + dt.timedelta(days=i)
        _copy(root, day)
        rc, _fila, salida = _run(
            root, flights, table_path, apply=True, now=day + dt.timedelta(hours=1)
        )
        assert rc == 0, f"r-01: rc: {salida}"
        copies = sorted((root / "copias").iterdir())
        assert len(copies) <= 11, f"r-01: cuenta: {salida}"
        latest = {
            _stamp(ini + dt.timedelta(days=x)) for x in range(max(0, i - 6), i + 1)
        }
        assert latest <= {p.name for p in copies}, f"r-01: ultimas: {salida}"
        if i >= 40:
            oldest = min(rotate_archive.fecha(p.name).date() for p in copies)
            assert (day.date() - oldest).days >= 21, f"r-01: vieja: {salida}"
    exact = {_stamp(AHORA - dt.timedelta(days=x)) for x in range(7)}
    exact |= {_stamp(AHORA - dt.timedelta(days=x)) for x in (9, 16, 23, 30)}
    assert {p.name for p in (root / "copias").iterdir()} == exact, (
        f"r-01: exactas: {salida}"
    )


@pytest.mark.parametrize(
    "caso",
    ["vieja", "huella", "sin_rehacer", "a_medias"],
    ids=["vieja", "huella", "sin_rehacer", "a_medias"],
)
def test_r02_copias(entorno, caso):
    """r-02: no borra si la copia buena reciente falta o falla.

    Before: hay treinta copias con una variacion insegura.
    During: aplica la rotacion de copias.
    After: la mala queda y el aviso nombra el caso.
    """
    root, flights, table_path, _table = entorno
    mala = None
    if caso == "vieja":
        for i in range(30):
            _copy(root, AHORA - dt.timedelta(days=i + 2))
    else:
        for i in range(30):
            _copy(
                root,
                AHORA - dt.timedelta(days=i),
                rehecha=not (caso == "sin_rehacer" and i == 0),
            )
        if caso == "huella":
            mala = root / "copias" / _stamp(AHORA)
            (mala / "a.zip").write_bytes(b"x" * 16)
        if caso == "a_medias":
            mala = root / "copias" / _stamp(AHORA - dt.timedelta(days=3))
            (mala / "a.zip").write_bytes(b"x")
        if caso == "sin_rehacer":
            mala = root / "copias" / _stamp(AHORA)
    rc, fila, salida = _run(root, flights, table_path, apply=True)
    copias = list((root / "copias").iterdir())
    if caso in {"sin_rehacer", "a_medias"}:
        assert mala is not None and mala.exists(), f"r-02 {caso}: mala: {salida}"
        assert len(copias) < 30, f"r-02 {caso}: sobran: {salida}"
    else:
        assert len(copias) >= 30, f"r-02 {caso}: quedan: {salida}"
    assert rc == 1, f"r-02 {caso}: rc: {salida}"
    if caso in {"sin_rehacer", "a_medias"}:
        assert mala is not None, f"r-02 {caso}: mala no preparada: {salida}"
        avisos = "\n".join(fila["avisos"])
        assert mala.name in avisos, f"r-02 {caso}: nombra: {fila['avisos']}"


@pytest.mark.parametrize(
    "caso",
    ["worktrees", "restaurada", "borradores", "puntos_t3", "tanda"],
    ids=["worktrees", "restaurada", "borradores", "puntos_t3", "tanda"],
)
def test_r03_plazos(entorno, caso):
    """r-03: elimina solo lo que supera el plazo de su familia.

    Before: hay una unidad caducada y otra reciente.
    During: aplica la tabla temporal.
    After: la caducada desaparece y la reciente permanece.
    """
    root, flights, table_path, table = entorno
    if caso in {"worktrees", "restaurada"}:
        old = _worktree(
            root,
            _plazo(table, "carpetas de trabajo retiradas", 1),
            "RESTAURADO" if caso == "restaurada" else "RETIRADO",
            "old",
        )
        recent = _worktree(
            root, _plazo(table, "carpetas de trabajo retiradas", -1), "RETIRADO", "new"
        )
    elif caso == "borradores":
        old = (
            root
            / "borradores"
            / f"x_{_plazo(table, 'borradores y rescates', 1).strftime('%Y%m%d')}.zip"
        )
        recent = (
            root
            / "borradores"
            / f"x_{_plazo(table, 'borradores y rescates', -1).strftime('%Y%m%d')}.zip"
        )
        old.parent.mkdir(parents=True)
        old.write_bytes(b"x")
        recent.write_bytes(b"x")
    elif caso == "puntos_t3":
        old = root / "puntos_t3" / _stamp(_plazo(table, "puntos de control de T3", 1))
        recent = (
            root / "puntos_t3" / _stamp(_plazo(table, "puntos de control de T3", -1))
        )
        old.mkdir(parents=True)
        recent.mkdir(parents=True)
        (old / "x").write_bytes(b"x")
        (recent / "x").write_bytes(b"x")
    else:
        old = root / "reports"
        recent = root / "worktrees_20270601"
        old.mkdir()
        (old / "x").write_bytes(b"x")
        recent.mkdir()
        (recent / "x").write_bytes(b"x")
        data = json.loads(table_path.read_text(encoding="utf-8"))
        data["familias"][1]["enteras"] = {
            "reports": "2026-11-10",
            "worktrees_20270601": "2027-06-01",
        }
        _write_table(table_path, data)
        old_mtime = dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc).timestamp()
        os.utime(old / "x", (old_mtime, old_mtime))
    index = root / "worktrees" / "index.jsonl"
    before = index.read_bytes() if index.exists() else None
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    assert not old.exists(), f"r-03 {caso}: caducada: {salida}"
    assert recent.exists(), f"r-03 {caso}: reciente: {salida}"
    assert rc == 0, f"r-03 {caso}: rc: {salida}"
    if before is not None:
        assert index.read_bytes() == before, f"r-03 {caso}: indice: {salida}"


@pytest.mark.parametrize(
    "caso",
    [
        "en_curso",
        "parcial",
        "sin_fila",
        "raro_con_indice",
        "raro_sin_indice",
        "borrando_ajeno",
        "suelta",
    ],
    ids=[
        "en_curso",
        "parcial",
        "sin_fila",
        "raro_con_indice",
        "raro_sin_indice",
        "borrando_ajeno",
        "suelta",
    ],
)
def test_r04_desconocido(entorno, caso):
    """r-04: deja intacto lo que no conoce o no puede cerrar.

    Before: el caso introduce una unidad ajena o sin cierre.
    During: ejecuta una pasada aplicada.
    After: la ruta sigue y aparece en los avisos.
    """
    root, flights, table_path, table = entorno
    if caso in {"en_curso", "parcial"}:
        path = _worktree(
            root, _plazo(table, "carpetas de trabajo retiradas", 1), "RETIRADO"
        )
        with (root / "worktrees" / "index.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "family": path.name,
                        "status": "EN CURSO" if caso == "en_curso" else "PARCIAL",
                    }
                )
                + "\n"
            )
    elif caso == "sin_fila":
        path = (
            root
            / "worktrees"
            / f"nofila_{_stamp(_plazo(table, 'carpetas de trabajo retiradas', 1))}"
        )
        path.mkdir(parents=True)
        other = _worktree(
            root, _plazo(table, "carpetas de trabajo retiradas", -1), name="other"
        )
        (root / "worktrees" / "index.jsonl").write_text(
            json.dumps({"family": other.name, "status": "RETIRADO"}) + "\n",
            encoding="utf-8",
        )
    elif caso == "raro_con_indice":
        path = root / "worktrees" / "raro"
        path.mkdir(parents=True)
        (root / "worktrees" / "index.jsonl").write_text("{}\n", encoding="utf-8")
    elif caso == "raro_sin_indice":
        path = root / "borradores" / "notas"
        path.mkdir(parents=True)
    elif caso == "borrando_ajeno":
        path = root / "worktrees" / "notas.borrando"
        path.mkdir(parents=True)
    else:
        path = root / "suelta"
        path.write_bytes(b"x" * 60)
    rc, fila, salida = _run(root, flights, table_path, apply=True)
    assert path.exists(), f"r-04 {caso}: sigue: {salida}"
    assert rc == 1, f"r-04 {caso}: rc: {salida}"
    avisos = "\n".join(fila["avisos"])
    assert path.name in avisos, f"r-04 {caso}: nombra: {fila['avisos']}"


@pytest.mark.parametrize("caso", ["worktrees", "copias"], ids=["worktrees", "copias"])
def test_r04_cerrojo_retirada(entorno, caso):
    """r-04c: en seco no se toma ningun cerrojo de clase.

    Before: hay un fichero ``.p7.lock`` dentro de una clase.
    During: ejecuta la pasada sin ``--apply``.
    After: worktrees lo ignora; copias lo nombra; el fichero queda byte a byte igual.
    """
    root, flights, table_path, _table = entorno
    folder = root / caso
    folder.mkdir()
    lock = folder / ".p7.lock"
    lock.write_text("x", encoding="utf-8")
    before = lock.read_bytes()
    rc, _fila, salida = _run(root, flights, table_path)
    expected = 0 if caso == "worktrees" else 1
    assert rc == expected, f"r-04c {caso}: rc: {salida}"
    assert lock.exists() and lock.read_bytes() == before, (
        f"r-04c {caso}: sigue: {salida}"
    )


@pytest.mark.parametrize(
    "caso",
    ["dentro", "como_copia", "dentro_de_copia"],
    ids=["dentro", "como_copia", "dentro_de_copia"],
)
def test_r05_enlaces(entorno, caso):
    """r-05: un enlace no se sigue ni cuenta como copia.

    Before: hay un enlace a contenido externo en una unidad caducada.
    During: ejecuta la rotacion aplicada para ambas formas.
    After: la unidad y el contenido externo permanecen y se nombran.
    """
    root, flights, table_path, table = entorno
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"x")
    copy_bytes = _stamp(AHORA).encode()
    (outside / "a.zip").write_bytes(copy_bytes)
    (outside / "copia.json").write_text(
        json.dumps(
            {
                "rehecha": True,
                "ficheros": {
                    "a.zip": {
                        "bytes": len(copy_bytes),
                        "sha256": hashlib.sha256(copy_bytes).hexdigest(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    if caso == "dentro":
        old = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
        link = old / "j"
        _link(link, outside)
    elif caso == "como_copia":
        for i in range(2, 32):
            _copy(root, AHORA - dt.timedelta(days=i))
        old = root / "copias" / _stamp(AHORA)
        _link(old, outside)
    else:
        for i in range(2, 32):
            _copy(root, AHORA - dt.timedelta(days=i))
        old = root / "copias" / _stamp(AHORA)
        old.mkdir(parents=True)
        _link(old / "j", outside)
        (old / "copia.json").write_text(
            json.dumps(
                {
                    "rehecha": True,
                    "ficheros": {
                        "j/a.zip": {
                            "bytes": len(copy_bytes),
                            "sha256": hashlib.sha256(copy_bytes).hexdigest(),
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
    rc, fila, salida = _run(root, flights, table_path, apply=True)
    assert (
        old.exists()
        and (outside / "x").exists()
        and (caso == "dentro" or len(list((root / "copias").iterdir())) == 31)
    ), f"r-05 {caso}: sigue: {salida}"
    assert rc == 1, f"r-05 {caso}: rc: {salida}"
    avisos = "\n".join(fila["avisos"])
    assert old.name in avisos, f"r-05 {caso}: nombra: {fila['avisos']}"


@pytest.mark.parametrize("caso", ["clase", "total"], ids=["clase", "total"])
def test_r06_tope(entorno, caso):
    """r-06: superar un tope avisa y no borra lo reciente.

    Before: una superficie reciente ocupa mas que el tope elegido.
    During: aplica una tabla con tope minimo.
    After: la superficie sigue y el resultado avisa.
    """
    root, flights, _table_path, base = entorno
    _copy(root, AHORA)
    if caso == "clase":
        path = _worktree(root, AHORA - dt.timedelta(days=1))
        (path / "z.zip").write_bytes(b"z" * 60)
        tabla = _table(root.parent, base, 1)
    else:
        path = root / "rotacion.jsonl"
        path.write_bytes(b"x" * 60)
        tabla = _table(root.parent, base, total=True)
    rc, fila, salida = _run(root, flights, tabla, apply=True)
    assert path.exists(), f"r-06 {caso}: sigue: {salida}"
    assert rc == 1, f"r-06 {caso}: rc: {salida}"
    assert "tope" in "\n".join(fila["avisos"]), f"r-06 {caso}: nombra: {fila['avisos']}"


@pytest.mark.parametrize(
    "caso", ["parar", "en_puerta", "cerrojo"], ids=["parar", "en_puerta", "cerrojo"]
)
def test_r07_espera(entorno, caso):
    """r-07: espera ante parada, puerta o cerrojo vivo.

    Before: hay una unidad caducada y una causa de espera.
    During: ejecuta una pasada aplicada.
    After: no borra la unidad y devuelve el rc del caso.
    """
    root, flights, table_path, table = entorno
    path = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    if caso == "parar":
        (root / "PARAR").write_text("stop\n", encoding="utf-8")
        expected = 0
    elif caso == "en_puerta":
        entry = flights / "a" / "cola_pytest" / "1.json"
        entry.parent.mkdir(parents=True)
        entry.write_text(json.dumps({"estado": "en_puerta"}), encoding="utf-8")
        expected = 0
    else:
        (root / ".p7.lock").write_text(
            json.dumps({"pid": os.getpid(), "cwd": str(ROOT)}), encoding="utf-8"
        )
        expected = 4
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    assert path.exists(), f"r-07 {caso}: sigue: {salida}"
    assert rc == expected, f"r-07 {caso}: rc: {salida}"


def test_r07_para_a_medias(entorno, monkeypatch):
    """r-07m: una parada entre unidades deja la pasada incompleta.

    Before: hay tres unidades caducadas.
    During: la espera cambia a PARAR despues de una unidad.
    After: solo una desaparece y la fila aplicada es falsa.
    """
    root, flights, table_path, table = entorno
    paths = [
        _worktree(
            root,
            _plazo(table, "carpetas de trabajo retiradas", 1 + i),
            name=f"x{i}",
        )
        for i in range(3)
    ]
    calls = iter([None, None, "PARAR"])
    monkeypatch.setattr(
        rotate_archive.retire_worktree,
        "must_wait",
        lambda *a, **k: next(calls, "PARAR"),
    )
    _rc, _fila, salida = _run(root, flights, table_path, apply=True)
    rows = _json_line((root / "rotacion.jsonl").read_text(encoding="utf-8"), "aplicado")
    assert sum(path.exists() for path in paths) == 2, f"r-07m: una: {salida}"
    assert rows[-1]["aplicado"] is False, f"r-07m: aplicado: {salida}"
    assert not (root / ".p7.lock").exists(), f"r-07m: cerrojo: {salida}"


@pytest.mark.parametrize(
    "caso", ["vivo", "libre", "falla"], ids=["vivo", "libre", "falla"]
)
def test_r07_cerrojo_retirada(entorno, caso, monkeypatch):
    """r-07c: la clase worktrees coordina su cerrojo con la retirada.

    Before: hay una unidad cerrada y el cerrojo puede estar vivo, libre o fallar.
    During: ejecuta una rotacion aplicada y observa el cerrojo durante rmtree.
    After: espera sin tocar, o toma y suelta el cerrojo antes de continuar.
    """
    root, flights, table_path, table = entorno
    path = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    lock = root / "worktrees" / rotate_archive.CERROJO
    if caso == "vivo":
        lock.write_text(
            json.dumps({"pid": os.getpid(), "cwd": str(ROOT)}), encoding="utf-8"
        )
        before = lock.read_bytes()
        rc, _fila, salida = _run(root, flights, table_path, apply=True)
        rows = _json_line(
            (root / "rotacion.jsonl").read_text(encoding="utf-8"), "aplicado"
        )
        assert path.exists(), f"r-07c vivo: sigue: {salida}"
        assert rows[-1]["aplicado"] is False, f"r-07c vivo: aplicado: {salida}"
        assert rc == 0, f"r-07c vivo: rc: {salida}"
        assert lock.read_bytes() == before, f"r-07c vivo: cerrojo: {salida}"
        return

    original = rotate_archive.shutil.rmtree
    observados = []

    def observa(path_arg, **kwargs):
        observados.append(
            lock.is_file()
            and json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
        )
        if caso == "falla":
            raise OSError("corte")
        return original(path_arg, **kwargs)

    monkeypatch.setattr(rotate_archive.shutil, "rmtree", observa)
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    assert observados == [True], f"r-07c {caso}: toma: {salida}"
    assert not lock.exists(), f"r-07c {caso}: suelta: {salida}"
    assert rc == (0 if caso == "libre" else 1), f"r-07c {caso}: rc: {salida}"


def test_r08_en_seco(entorno):
    """r-08: el modo por defecto no escribe ni borra.

    Before: hay caducadas de varias clases.
    During: ejecuta ``main`` sin ``--apply``.
    After: el listado con bytes y fechas es identico.
    """
    root, flights, table_path, table = entorno
    _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    for i in range(30):
        _copy(root, AHORA - dt.timedelta(days=i))
    borrador = (
        root
        / "borradores"
        / f"x_{_plazo(table, 'borradores y rescates', 1):%Y%m%d}.zip"
    )
    borrador.parent.mkdir()
    borrador.write_bytes(b"x")
    punto = root / "puntos_t3" / _stamp(_plazo(table, "puntos de control de T3", 1))
    punto.mkdir(parents=True)
    (punto / "x").write_bytes(b"x")
    before = sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
    )
    rc, _fila, salida = _run(root, flights, table_path)
    after = sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
    )
    assert before == after, f"r-08: igual: {salida}"
    assert rc == 0, f"r-08: rc: {salida}"
    for familia in (
        "copia nocturna",
        "carpetas de trabajo retiradas",
        "borradores y rescates",
        "puntos de control de T3",
    ):
        assert f"BORRARIA {familia}" in salida, f"r-08: borraria {familia}: {salida}"


@pytest.mark.parametrize(
    "caso", ["carpeta", "copia", "tanda"], ids=["carpeta", "copia", "tanda"]
)
def test_r09_cortada(entorno, caso, monkeypatch):
    """r-09: una pasada cortada deja un resto terminable.

    Before: hay una unidad que se va a borrar.
    During: la primera eliminacion falla tras apartarla.
    After: la primera rc es uno y la segunda termina el resto.
    """
    root, flights, table_path, table = entorno
    if caso == "carpeta":
        path = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    elif caso == "copia":
        table["familias"][0]["conserva"] = {"diarias": 7, "semanales": 4}
        _write_table(table_path, table)
        for i in range(1, 10):
            _copy(root, AHORA - dt.timedelta(days=i))
        path = root / "copias" / _stamp(AHORA - dt.timedelta(days=8))
    else:
        path = root / "reports"
        path.mkdir()
        (path / "x").write_bytes(b"x")
        data = json.loads(table_path.read_text(encoding="utf-8"))
        data["familias"][1]["enteras"] = {"reports": "2026-11-10"}
        _write_table(table_path, data)
        old_mtime = dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc).timestamp()
        os.utime(path / "x", (old_mtime, old_mtime))
    original = rotate_archive.shutil.rmtree
    state = {"first": True}

    def broken(path_arg, **kwargs):
        if state["first"]:
            state["first"] = False
            if caso == "copia":
                (Path(path_arg) / "a.zip").unlink()
            raise OSError("corte")
        return original(path_arg, **kwargs)

    monkeypatch.setattr(rotate_archive.shutil, "rmtree", broken)
    rc1, _fila1, salida1 = _run(root, flights, table_path, apply=True)
    resto = path.with_name(path.name + rotate_archive.RESTO)
    assert resto.exists() and not path.exists(), f"r-09 {caso}: apartada: {salida1}"
    rc2, _fila2, salida2 = _run(root, flights, table_path, apply=True)
    assert not list(root.rglob(f"*{rotate_archive.RESTO}")), (
        f"r-09 {caso}: acaba: {salida2}"
    )
    if caso == "copia":
        assert len(list((root / "copias").iterdir())) == 8, (
            f"r-09 {caso}: copias: {salida2}"
        )
    assert rc1 == 1 and rc2 == 0, f"r-09 {caso}: rc: {salida1} {salida2}"


@pytest.mark.parametrize("caso", ["carpeta", "fichero"], ids=["carpeta", "fichero"])
def test_r09_solo_lectura(entorno, caso):
    """r-09l: una unidad caducada de solo lectura se puede terminar.

    Before: una unidad caducada y otra reciente tienen permisos de lectura.
    During: aplica la rotacion.
    After: solo la caducada se va y la reciente mantiene el atributo.
    """
    root, flights, table_path, table = entorno
    if caso == "carpeta":
        old = _worktree(
            root, _plazo(table, "carpetas de trabajo retiradas", 1), name="old"
        )
        recent = _worktree(root, AHORA - dt.timedelta(days=1), name="new")
        old_file = old / "z.zip"
        recent_file = recent / "z.zip"
    else:
        old_file = (
            root
            / "borradores"
            / f"x_{_plazo(table, 'borradores y rescates', 1).strftime('%Y%m%d')}.zip"
        )
        recent_file = (
            root
            / "borradores"
            / f"x_{_plazo(table, 'borradores y rescates', -1).strftime('%Y%m%d')}.zip"
        )
        old_file.parent.mkdir()
        old_file.write_bytes(b"x")
        recent_file.write_bytes(b"x")
        old_unit = old_file
    if caso == "carpeta":
        old_unit = old
    old_file.chmod(stat.S_IREAD)
    recent_file.chmod(stat.S_IREAD)
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    assert (
        not old_unit.exists()
        and not old_unit.with_name(old_unit.name + ".borrando").exists()
    ), f"r-09l {caso}: se_va: {salida}"
    assert rc == 0, f"r-09l {caso}: rc: {salida}"
    assert recent_file.exists() and not (recent_file.stat().st_mode & stat.S_IWRITE), (
        f"r-09l {caso}: vecina: {salida}"
    )


@pytest.mark.parametrize(
    "caso", ["fuera", "enlace", "otro_fallo"], ids=["fuera", "enlace", "otro_fallo"]
)
def test_r09_no_toca_atributo(entorno, caso):
    """r-09a: el reintento de permisos es cerrado por ruta y tipo de fallo.

    Before: se prepara un fichero, enlace o error fuera de las condiciones.
    During: llama directamente a ``_escribible``.
    After: lanza y no cambia el atributo protegido.
    """
    root, _, _, _ = entorno
    if caso == "fuera":
        path = root / "x"
        path.write_bytes(b"x")
        path.chmod(stat.S_IREAD)
        info = (PermissionError, PermissionError("x"), None)
        protected = path
    elif caso == "enlace":
        target = root.parent / "fuera"
        target.mkdir()
        target.chmod(stat.S_IREAD | stat.S_IEXEC)
        path = root / "x.borrando"
        path.mkdir()
        link = path / "j"
        _link(link, target)
        path = link
        info = (PermissionError, PermissionError("x"), None)
        protected = target
    else:
        path = root / "x.borrando"
        path.write_bytes(b"x")
        path.chmod(stat.S_IREAD)
        info = (OSError, OSError("x"), None)
        protected = path
    before = protected.stat().st_mode
    try:
        rotate_archive._escribible(os.unlink, path, info)
    except (PermissionError, OSError):
        raised = True
    else:
        raised = False
    assert raised, f"r-09a {caso}: para: no lanzo"
    assert path.exists(), f"r-09a {caso}: queda: {path}"
    assert protected.stat().st_mode == before, f"r-09a {caso}: atributo: {path}"


def test_r09_atascada(entorno, monkeypatch):
    """r-09s: una unidad atascada no impide continuar con la siguiente.

    Before: hay dos carpetas retiradas caducadas.
    During: solo la mas vieja falla al eliminarse.
    After: la otra desaparece y la atascada queda nombrada.
    """
    root, flights, table_path, table = entorno
    old = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 2), name="aaa")
    new = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1), name="zzz")
    original = rotate_archive.shutil.rmtree
    monkeypatch.setattr(
        rotate_archive.shutil,
        "rmtree",
        lambda p, **kw: (
            (_ for _ in ()).throw(OSError("atascada"))
            if "aaa" in Path(p).name
            else original(p, **kw)
        ),
    )
    rc, fila, salida = _run(root, flights, table_path, apply=True)
    assert not new.exists() and old.with_name(old.name + ".borrando").exists(), (
        f"r-09s: siguiente: {salida}"
    )
    assert rc == 1, f"r-09s: rc: {salida}"
    assert "aaa" in "\n".join(fila["avisos"]), f"r-09s: nombra: {fila['avisos']}"


@pytest.mark.parametrize(
    "caso",
    ["fecha_futura", "indice_roto", "tanda_nueva", "sin_disco"],
    ids=["fecha_futura", "indice_roto", "tanda_nueva", "sin_disco"],
)
def test_r10_dato(entorno, caso):
    """r-10: ante datos imposibles no borra ni crea sustitutos.

    Before: se prepara una fecha futura, indice roto, tanda nueva o raiz ausente.
    During: ejecuta ``main`` en apply.
    After: la salida conserva los datos y da el rc contratado.
    """
    root, flights, table_path, table = entorno
    path = (
        None
        if caso == "fecha_futura"
        else _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    )
    if caso == "fecha_futura":
        for i in range(30):
            _copy(root, AHORA - dt.timedelta(days=i))
        _copy(root, AHORA + dt.timedelta(days=3))
    elif caso == "indice_roto":
        with (root / "worktrees" / "index.jsonl").open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            handle.write("{roto\n")
    elif caso == "tanda_nueva":
        path = root / "reports"
        path.mkdir()
        child = path / "x"
        child.write_bytes(b"x")
        future = dt.datetime(2027, 6, 1, tzinfo=dt.timezone.utc).timestamp()
        os.utime(child, (future, future))
        data = json.loads(table_path.read_text(encoding="utf-8"))
        data["familias"][1]["enteras"] = {"reports": "2026-11-10"}
        _write_table(table_path, data)
    else:
        shutil.rmtree(root)
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    if caso == "sin_disco":
        assert not root.exists(), f"r-10 sin_disco: no_crea: {salida}"
        assert rc == 4, f"r-10 sin_disco: rc: {salida}"
    elif caso == "fecha_futura":
        assert len(list((root / "copias").iterdir())) == 31, (
            f"r-10 {caso}: sigue: {salida}"
        )
        assert rc == 1, f"r-10 {caso}: rc: {salida}"
    else:
        assert path.exists(), f"r-10 {caso}: sigue: {salida}"
        assert rc == 1, f"r-10 {caso}: rc: {salida}"


@pytest.mark.parametrize(
    "caso",
    [
        "rota",
        "punto",
        "dos_puntos",
        "cero_dias",
        "otra_clave",
        "tope_cero",
        "tanda_sin_fecha",
    ],
    ids=[
        "rota",
        "punto",
        "dos_puntos",
        "cero_dias",
        "otra_clave",
        "tope_cero",
        "tanda_sin_fecha",
    ],
)
def test_r10_tabla(entorno, caso):
    """r-10t: una tabla invalida aborta antes de tocar una caducada.

    Before: hay una unidad caducada cerrada.
    During: cambia una propiedad de la tabla.
    After: devuelve rc 2 y conserva la unidad.
    """
    root, flights, table_path, table = entorno
    old = _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    data = json.loads(table_path.read_text(encoding="utf-8"))
    if caso == "rota":
        table_path.write_text("{", encoding="utf-8")
    elif caso == "punto":
        data["familias"].append(
            {
                "nombre": "extra",
                "carpeta": ".",
                "unidad": "^(nada)$",
                "fijos": [],
                "dias": 1,
                "tope_gb": 1,
            }
        )
        _write_table(table_path, data)
    elif caso == "dos_puntos":
        data["familias"].append(
            {
                "nombre": "extra",
                "carpeta": "..",
                "unidad": "^(nada)$",
                "fijos": [],
                "dias": 1,
                "tope_gb": 1,
            }
        )
        _write_table(table_path, data)
    elif caso == "cero_dias":
        data["familias"][1]["dias"] = 0
        _write_table(table_path, data)
    elif caso == "otra_clave":
        data["familias"][0]["conserva"] = {"dia": 7, "semanales": 4}
        _write_table(table_path, data)
    elif caso == "tope_cero":
        data["familias"][1]["tope_gb"] = 0
        _write_table(table_path, data)
    else:
        data["familias"][1]["enteras"] = {"x": "ayer"}
        _write_table(table_path, data)
    rc, _fila, salida = _run(root, flights, table_path, apply=True)
    assert rc == 2, f"r-10t {caso}: rc: {salida}"
    assert old.exists(), f"r-10t {caso}: sigue: {salida}"


def test_r11_filas(entorno):
    """r-11: cada unidad borrada deja una fila BORRADO unica.

    Before: hay veinte copias buenas diarias.
    During: aplica una pasada.
    After: las filas BORRADO coinciden con las unidades que desaparecieron.
    """
    root, flights, table_path, _table = entorno
    for i in range(20):
        _copy(root, AHORA - dt.timedelta(days=i))
    before = {_stamp(AHORA - dt.timedelta(days=i)) for i in range(20)}
    _rc, _fila, salida = _run(root, flights, table_path, apply=True)
    rows = _json_line((root / "purgas.jsonl").read_text(encoding="utf-8"), "hecho")
    gone = before - {p.name for p in (root / "copias").iterdir()}
    done = [row["unidad"].split("/")[-1] for row in rows if row["hecho"] == "BORRADO"]
    assert done == sorted(gone), f"r-11: filas: {salida}"
    assert done, f"r-11: filas: {salida}"


def test_r11_se_anota_antes(entorno, monkeypatch):
    """r-11a: la intencion se registra antes del fallo de borrado.

    Before: hay una carpeta retirada caducada.
    During: rmtree falla despues de la anotacion previa.
    After: purgas.jsonl solo contiene VA A BORRARSE.
    """
    root, flights, table_path, table = entorno
    _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    monkeypatch.setattr(
        rotate_archive.shutil,
        "rmtree",
        lambda p, **kw: (_ for _ in ()).throw(OSError("corte")),
    )
    _run(root, flights, table_path, apply=True)
    try:
        rows = _json_line((root / "purgas.jsonl").read_text(encoding="utf-8"), "hecho")
    except FileNotFoundError as exc:
        raise AssertionError(f"r-11a: antes: falta purgas: {exc}") from exc
    assert [row["hecho"] for row in rows] == ["VA A BORRARSE"], f"r-11a: antes: {rows}"


@pytest.mark.parametrize("libro", ["rotacion", "purgas"], ids=["rotacion", "purgas"])
def test_r11_libros(entorno, libro):
    """r-11l: ambos libros respetan su limite.

    Before: el libro seleccionado tiene mas lineas que su limite.
    During: ejecuta una pasada aplicada.
    After: quedan exactamente las ultimas FILAS configuradas.
    """
    root, flights, table_path, table = entorno
    _worktree(root, _plazo(table, "carpetas de trabajo retiradas", 1))
    path = root / ("rotacion.jsonl" if libro == "rotacion" else "purgas.jsonl")
    count = rotate_archive.FILAS[path.name] + 5
    path.write_text("{}\n" * count, encoding="utf-8")
    _run(root, flights, table_path, apply=True)
    actual = len(path.read_text(encoding="utf-8").splitlines())
    limite = rotate_archive.FILAS[path.name]
    assert actual == limite, f"r-11l {libro}: limite: {actual} != {limite}"


def test_r13_la_orden_de_m13(entorno):
    """r-13: la orden documentada llama a las opciones reales.

    Before: m-13 contiene una orden con rutas entre comillas.
    During: extrae sus opciones y cambia solo las rutas por temporales.
    After: la orden sin apply no devuelve rc 2.
    """
    root, flights, _, _ = entorno
    doc = (ROOT / "docs" / "protocol" / "rotacion_disco_vuelo.md").read_text(
        encoding="utf-8"
    )
    lines = [
        line for line in doc.splitlines() if 'rotate_archive.py" --archive-root' in line
    ]
    assert len(lines) == 1, f"r-13: falta: {lines!r}"
    parts = shlex.split(lines[0])
    script = next(
        i for i, part in enumerate(parts) if part.endswith("rotate_archive.py")
    )
    args = parts[script + 1 :]
    args[args.index("--archive-root") + 1] = str(root)
    args[args.index("--flights-root") + 1] = str(flights)
    rc = rotate_archive.main([arg for arg in args if arg != "--apply"])
    assert rc != 2, f"r-13: rc: {rc}"


def _copy_opencode_480s(
    root: Path,
    day: dt.datetime,
    *,
    sealed=True,
    name=None,
    content: bytes | None = None,
) -> Path:
    """Crea una unidad temporal de la familia opencode.

    Before: ``day`` determina el sello UTC de la unidad.
    During: escribe ``opencode.db`` y, si corresponde, ``HUELLAS.json``.
    After: devuelve la carpeta creada bajo ``root/opencode``.
    """
    stamp = name or _stamp(day)
    path = root / "opencode" / stamp
    path.mkdir(parents=True, exist_ok=True)
    (path / "opencode.db").write_bytes(
        content if content is not None else stamp.encode() * 40
    )
    if sealed:
        (path / "HUELLAS.json").write_text("{}", encoding="utf-8")
    return path


def test_480s_s08_en_d_un_mes(entorno):
    """Borra la copia de opencode con 31 dias y conserva la de 29.

    Before: D: contiene dos copias selladas de la clase opencode.
    During: ejecuta la rotacion aplicada con la tabla de verdad.
    After: solo desaparece la unidad que supera los 30 dias.
    """
    root, flights, table_path, _table = entorno
    vieja = _copy_opencode_480s(root, AHORA - dt.timedelta(days=31))
    reciente = _copy_opencode_480s(root, AHORA - dt.timedelta(days=29))
    rc, _fila, _salida = _run(root, flights, table_path, apply=True)
    assert rc == 0, "s-08: rc"
    assert not vieja.exists(), "s-08: se va la de 31 dias"
    assert reciente.exists(), "s-08: sigue la de 29 dias"


def test_480s_s08_sin_sello_no_se_borra(entorno):
    """Nombra y conserva una copia caducada sin HUELLAS.json.

    Before: D: contiene una copia opencode de 33 dias sin sello.
    During: ejecuta la rotacion aplicada.
    After: rc 1 avisa y deja la carpeta intacta.
    """
    root, flights, table_path, _table = entorno
    copia = _copy_opencode_480s(root, AHORA - dt.timedelta(days=33), sealed=False)
    rc, fila, _salida = _run(root, flights, table_path, apply=True)
    assert rc == 1, "s-08 sin sello: rc: aviso"
    assert copia.exists(), "s-08 sin sello: sigue la copia"
    assert any(
        "HUELLAS.json" in aviso and copia.name in aviso for aviso in fila["avisos"]
    ), "s-08 sin sello: aviso nombrado"


def test_480s_s09_la_grande_no_cuenta(entorno):
    """Excluye la copia grande del 30-dic del calculo de topes.

    Before: existe una copia reciente y la unidad especial ``20261230``.
    During: mide la ocupacion de la clase antes y despues de anadir la grande.
    After: la ocupacion de la clase no cambia y la grande permanece.
    """
    root, flights, table_path, table = entorno
    ahora = dt.datetime(2027, 1, 1, 12, tzinfo=dt.timezone.utc)
    _copy_opencode_480s(root, ahora - dt.timedelta(days=1))
    _rc1, first, _out1 = _run(root, flights, table_path, apply=True, now=ahora)
    grande = _copy_opencode_480s(root, ahora, name="20261230", content=b"x" * 100_000)
    _rc2, second, _out2 = _run(root, flights, table_path, apply=True, now=ahora)
    assert (
        abs(first["ocupa"]["base de opencode"] - second["ocupa"]["base de opencode"])
        < 500
    ), "s-09: ocupa: la grande no cuenta"
    assert grande.exists(), "s-09: ocupa: la grande sigue"
    assert table["familias"][-1]["no_cuenta"] == ["20261230"], "s-09: ocupa: tabla"


@pytest.mark.parametrize("caso", ["d29", "d31"])
def test_480s_s09_la_grande_caduca(entorno, caso):
    """Aplica la fecha de caducidad de la copia grande.

    Before: ``20261230`` tiene sello y se prueba a los 29 o 31 dias.
    During: consulta directamente las candidatas de la familia opencode.
    After: a los 29 dias sigue y a los 31 dias caduca.
    """
    root, _flights, _table_path, table = entorno
    grande = _copy_opencode_480s(
        root, dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc), name="20261230"
    )
    familia = table["familias"][-1]
    ahora = dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc) + dt.timedelta(
        days=29 if caso == "d29" else 31
    )
    viejas = rotate_archive.caducadas(
        root,
        familia,
        [(dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc), grande)],
        ahora,
        [],
    )
    assert (len(viejas) == 0) is (caso == "d29"), f"s-09 {caso}: fecha"
    assert grande.exists(), f"s-09 {caso}: no borra caducadas aqui"


def test_480s_s10_copia_y_rotacion_no_se_pisan(entorno):
    """Hace esperar la rotacion cuando la copia opencode tiene el cerrojo.

    Before: el cerrojo ``opencode/.p7.lock`` pertenece a este proceso.
    During: intenta retirar una copia de 31 dias.
    After: rc 0 marca espera y la copia sigue intacta.
    """
    root, flights, table_path, _table = entorno
    copia = _copy_opencode_480s(root, AHORA - dt.timedelta(days=31))
    lock = root / "opencode" / ".p7.lock"
    p7_common.acquire_lock(lock, pid=os.getpid(), cwd=os.getcwd())
    try:
        rc, fila, _salida = _run(root, flights, table_path, apply=True)
    finally:
        p7_common.release_lock(lock)
    assert rc == 0, "s-10: rc"
    assert fila["aplicado"] is False, "s-10: aplicado falso"
    assert copia.exists(), "s-10: copia intacta"
