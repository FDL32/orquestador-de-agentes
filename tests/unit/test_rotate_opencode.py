from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import time
import types
from pathlib import Path

import pytest
from scripts.flight import p7_common, rotate_opencode, tope_carpetas


CLAVE_480S = "clave-" + "de-mentira-" * 40


@pytest.fixture(autouse=True)
def _raices_480s(tmp_path, monkeypatch):
    """Aisla la base, T3, D: y vuelos de todas las llamadas a ``main``.

    Before: ``tmp_path`` es la unica raiz permitida para los escenarios.
    During: fija ``Path.home``, anula la suite viva, da sitio de sobra en los discos y
        valida las cuatro rutas recibidas.
    After: las llamadas productivas quedan restauradas por ``monkeypatch``.
    """
    monkeypatch.setattr(rotate_opencode.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(
        rotate_opencode.retire_worktree, "_live_suite", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        rotate_opencode.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=10**15),
    )
    real_pasada = rotate_opencode.pasada

    def comprobar(args, ahora):
        """Before: ``main`` acaba de construir sus cuatro rutas de entrada.

        During: comprueba que cada ruta pertenece al temporal de la prueba.
        After: delega en la pasada real sin cambiar su resultado.
        """
        for etiqueta, ruta in (
            ("base", args.base),
            ("t3", args.t3_db),
            ("archivo", args.archive_root),
            ("vuelos", args.flights_root),
        ):
            if not Path(ruta).absolute().is_relative_to(tmp_path.absolute()):
                raise AssertionError(
                    f"fixture 480s: {etiqueta} fuera de tmp_path: {ruta}"
                )
        return real_pasada(args, ahora)

    monkeypatch.setattr(rotate_opencode, "pasada", comprobar)


def _base_480s(
    path: Path, *, age_days=8, quiet_minutes=60, keys=None, now=None, rows=2, wal=True
):
    """Crea una base de juguete con conversaciones y las tablas de claves.

    Before: ``path`` es una ruta temporal y ``keys`` limita las tablas con datos.
    During: crea el esquema, siembra conversaciones y escribe cada clave dos veces.
    After: cierra SQLite y devuelve el marcador que se ha escrito.
    """
    now = time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "PRAGMA journal_mode=WAL" if wal else "PRAGMA journal_mode=DELETE"
        )
        connection.executescript(
            "CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, model TEXT, "
            "tokens_input INTEGER, tokens_cache_read INTEGER, tokens_output INTEGER, "
            "tokens_reasoning INTEGER, time_created INTEGER, time_updated INTEGER, metadata TEXT);"
            "CREATE TABLE credential (id TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE account (id TEXT PRIMARY KEY, access_token TEXT, refresh_token TEXT);"
            "CREATE TABLE account_state (id INTEGER PRIMARY KEY, valor TEXT);"
            "CREATE TABLE control_account (email TEXT, access_token TEXT);"
            "CREATE TABLE session_share (session_id TEXT, secret TEXT);"
        )
        created = int((now - age_days * 86400) * 1000)
        updated = int((now - quiet_minutes * 60) * 1000)
        for index in range(rows):
            connection.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"s{index}",
                    "title",
                    "nan/modelo-pago",
                    1_000_000,
                    0,
                    100_000,
                    0,
                    created if index == 0 else updated,
                    updated,
                    "{}",
                ),
            )
        selected = (
            set(keys)
            if keys is not None
            else {
                "credential",
                "account",
                "account_state",
                "control_account",
                "session_share",
            }
        )
        if "credential" in selected:
            connection.execute("INSERT INTO credential VALUES ('c', ?)", (CLAVE_480S,))
            connection.execute("UPDATE credential SET value=value||'2' WHERE id='c'")
        if "account" in selected:
            connection.execute(
                "INSERT INTO account VALUES ('a', ?, ?)", (CLAVE_480S, "refresh")
            )
            connection.execute(
                "UPDATE account SET access_token=access_token||'2' WHERE id='a'"
            )
        if "account_state" in selected:
            connection.execute("INSERT INTO account_state VALUES (1, ?)", (CLAVE_480S,))
            connection.execute("UPDATE account_state SET valor=valor||'2' WHERE id=1")
        if "control_account" in selected:
            connection.execute(
                "INSERT INTO control_account VALUES ('mail', ?)", (CLAVE_480S,)
            )
            connection.execute(
                "UPDATE control_account SET access_token=access_token||'2' WHERE email='mail'"
            )
        if "session_share" in selected:
            connection.execute(
                "INSERT INTO session_share VALUES ('s0', ?)", (CLAVE_480S,)
            )
            connection.execute(
                "UPDATE session_share SET secret=secret||'2' WHERE session_id='s0'"
            )
        connection.commit()
    finally:
        connection.close()
    return CLAVE_480S


def _t3_480s(path: Path, *, status="completed", provider="opencode", empty=False):
    """Crea una proyeccion T3 minima y cierra su conexion.

    Before: ``path`` pertenece al temporal de la prueba.
    During: crea los dos esquemas de proyeccion y, salvo ``empty``, un hilo con dos turnos.
    After: deja una base legible para ``turno_vivo``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            "CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, deleted_at TEXT, provider_instance_id TEXT);"
            "CREATE TABLE orchestration_v2_projection_runs (thread_id TEXT, ordinal INTEGER, status TEXT);"
        )
        if not empty:
            connection.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES ('h', NULL, ?)",
                (provider,),
            )
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES ('h', 1, 'failed')"
            )
            connection.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES ('h', 2, ?)",
                (status,),
            )
        connection.commit()
    finally:
        connection.close()


def _run_480s(base: Path, t3: Path, archive: Path, flights: Path, *, apply=True):
    """Ejecuta ``main`` con las cuatro rutas temporales y decodifica su fila.

    Before: las rutas existen bajo el temporal de la prueba.
    During: captura la salida JSON de una llamada productiva a ``main``.
    After: devuelve ``(rc, fila)`` sin dejar conexiones abiertas.
    """
    output = io.StringIO()
    argv = [
        "--base",
        str(base),
        "--t3-db",
        str(t3),
        "--archive-root",
        str(archive),
        "--flights-root",
        str(flights),
    ]
    if apply:
        argv.append("--apply")
    with contextlib.redirect_stdout(output):
        rc = rotate_opencode.main(argv)
    text = output.getvalue()
    return rc, json.loads(text[text.index("{") :]) if "{" in text else {}


def _files_bytes_480s(*roots: Path) -> bytes:
    """Lee todos los ficheros de las raices temporales para buscar un marcador.

    Before: ``roots`` son carpetas temporales de C: o D:.
    During: recorre solo ficheros regulares y concatena sus bytes.
    After: devuelve el material completo inspeccionado.
    """
    chunks = []
    for root in roots:
        if root.exists():
            chunks.extend(
                path.read_bytes() for path in root.rglob("*") if path.is_file()
            )
    return b"".join(chunks)


def _cut_journal_480s(base: Path, now: float):
    """Prepara una carpeta ``rotada_*`` copiando una transaccion SQLite abierta.

    Before: ``base`` es una base temporal en modo DELETE con una clave sembrada.
    During: cambia muchas filas, copia la base y su diario no vacio y revierte el original.
    After: devuelve la carpeta apartada y los bytes del diario copiado.
    """
    _base_480s(base, now=now, wal=False, rows=400, keys={"credential"})
    connection = sqlite3.connect(base)
    try:
        connection.execute("PRAGMA cache_size=1")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE credential SET value=? WHERE id='c'", ("corto",))
        for index in range(400):
            connection.execute(
                "UPDATE session SET title=? WHERE id=?",
                (f"cambio-{index}", f"s{index}"),
            )
        journal = base.with_name(base.name + "-journal")
        if not journal.is_file() or journal.stat().st_size == 0:
            raise AssertionError("s-05 compactando: el diario no tiene bytes")
        apartada = base.parent / "rotada_20270201T000000Z"
        apartada.mkdir()
        shutil.copy2(base, apartada / base.name)
        shutil.copy2(journal, apartada / journal.name)
        journal_bytes = (apartada / journal.name).read_bytes()
    finally:
        connection.rollback()
        connection.close()
    base.unlink()
    return apartada, journal_bytes


def test_480s_s01_cambia_copia_y_borra(tmp_path):
    """Cambia una base vieja, valida la copia y borra solo la base validada.

    Before: C: tiene una base WAL de ocho dias y T3 esta terminado.
    During: ejecuta una pasada aplicada y relee la copia sellada.
    After: queda una sola copia con las conversaciones y solo el gasto anterior en C:.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base)
    _t3_480s(t3)
    rc, row = _run_480s(base, t3, archive, flights)
    copies = sorted((archive / "opencode").iterdir())
    assert rc == 0, "s-01: rc: la pasada debe terminar bien"
    assert row["aplicado"] is True, "s-01: rc: la fila debe marcar la pasada aplicada"
    assert len(copies) == 1, "s-01: rc: debe quedar una copia"
    assert sorted(path.name for path in copies[0].iterdir()) == [
        "HUELLAS.json",
        "opencode.db",
    ], "s-01: rc: la copia solo lleva sello y base"
    assert not base.exists(), "s-01: rc: la base vieja debe desaparecer de C:"
    assert not list(base.parent.glob("rotada_*")), (
        "s-01: rc: no queda una carpeta apartada"
    )
    assert (base.parent / "gasto_anterior.db").is_file(), (
        "s-01: rc: queda el gasto anterior"
    )
    copied = copies[0] / "opencode.db"
    seal = json.loads((copies[0] / "HUELLAS.json").read_text(encoding="utf-8"))[
        "opencode.db"
    ]
    assert seal == [p7_common.sha256_file(copied), copied.stat().st_size], (
        "s-01: rc: la huella debe cuadrar"
    )
    connection = sqlite3.connect(copied)
    try:
        conversations = connection.execute("SELECT count(*) FROM session").fetchone()[0]
    finally:
        connection.close()
    assert conversations == 2, "s-01: rc: conserva las dos conversaciones"


@pytest.mark.parametrize(
    "caso",
    ["credential", "account", "account_state", "control_account", "session_share"],
)
def test_480s_s02_ninguna_clave_sale(caso, tmp_path):
    """Comprueba que cada tabla de credenciales queda fuera de C: y D:.

    Before: solo ``caso`` contiene dos escrituras del marcador de clave.
    During: cambia la base y busca el marcador en todos los ficheros resultantes.
    After: el marcador no aparece ni en la copia ni en el gasto anterior.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, keys={caso})
    _t3_480s(t3)
    before = base.read_bytes() + b"".join(
        path.read_bytes()
        for path in base.parent.glob("opencode.db-*")
        if path.is_file()
    )
    assert CLAVE_480S.encode() in before, (
        f"s-02 {caso}: la clave esta en la copia: control"
    )
    rc, row = _run_480s(base, t3, archive, flights)
    hay = _files_bytes_480s(archive, base.parent)
    assert CLAVE_480S.encode() not in hay, (
        f"s-02 {caso}: la clave esta en la copia: no sale en C ni D"
    )
    assert rc == 0, f"s-02 {caso}: la clave esta en la copia: rc"
    assert row["copias"][0]["claves_vaciadas"] == 1, (
        f"s-02 {caso}: la clave esta en la copia: cuenta"
    )


def test_480s_s02_dice_cuantas_vacio(tmp_path):
    """Registra una fila vaciada en cada una de las cinco tablas de claves.

    Before: las cinco tablas tienen una fila con el marcador.
    During: aplica la rotacion y lee la fila del libro.
    After: ``claves_vaciadas`` informa cinco filas.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base)
    _t3_480s(t3)
    rc, row = _run_480s(base, t3, archive, flights)
    assert rc == 0, "s-02: vaciadas: rc"
    assert row["copias"][0]["claves_vaciadas"] == 5, "s-02: vaciadas: cinco tablas"


@pytest.mark.parametrize("caso", ["sustituida", "borradas"])
def test_480s_s02_ni_restos_de_claves_viejas(caso, tmp_path):
    """Demuestra que VACUUM elimina restos de claves sustituidas o borradas.

    Before: SQLite tiene ``secure_delete`` desactivado y conserva páginas libres.
    During: sustituye una clave grande o borra 199 de 200 claves y rota la base.
    After: no queda el marcador en ningún fichero de C: ni D:.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, wal=False, keys={"credential"})
    connection = sqlite3.connect(base)
    try:
        connection.execute("PRAGMA secure_delete=OFF")
        if caso == "sustituida":
            connection.execute("UPDATE credential SET value=?", (CLAVE_480S * 25,))
            connection.commit()
            connection.execute("UPDATE credential SET value='corto'")
        else:
            connection.execute("DELETE FROM credential")
            for index in range(200):
                connection.execute(
                    "INSERT INTO credential VALUES (?, ?)",
                    (str(index), CLAVE_480S + str(index)),
                )
            connection.commit()
            connection.execute("DELETE FROM credential WHERE id <> '0'")
        connection.commit()
        freelist = connection.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        connection.close()
    assert freelist > 0, f"s-02 {caso}: quedan restos: control de freelist"
    assert CLAVE_480S.encode() in base.read_bytes(), (
        f"s-02 {caso}: quedan restos: la clave esta en C"
    )
    _t3_480s(t3)
    rc, _row = _run_480s(base, t3, archive, flights)
    hay = _files_bytes_480s(archive, base.parent)
    assert CLAVE_480S.encode() not in hay, f"s-02 {caso}: quedan restos: VACUUM limpio"
    assert rc == 0, f"s-02 {caso}: quedan restos: rc"


@pytest.mark.parametrize(
    "caso",
    [
        "turno_vivo",
        "estado_desconocido",
        "conversacion_reciente",
        "base_abierta",
        "parar",
        "cerrojo",
    ],
)
def test_480s_s03_con_algo_en_marcha_espera(caso, tmp_path):
    """No cambia la base cuando hay una actividad protectora.

    Before: la base es vieja y el caso introduce una actividad viva o un cerrojo.
    During: ejecuta ``main`` con esa actividad presente.
    After: rc 0 marca espera y conserva la base sin copias.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, quiet_minutes=1 if caso == "conversacion_reciente" else 60)
    _t3_480s(
        t3,
        status="running"
        if caso == "turno_vivo"
        else ("rarisimo" if caso == "estado_desconocido" else "completed"),
    )
    connection = None
    if caso == "parar":
        (archive / "PARAR").write_text("x", encoding="utf-8")
    elif caso == "cerrojo":
        (archive / "opencode").mkdir()
        p7_common.acquire_lock(
            archive / "opencode" / ".p7.lock", pid=os.getpid(), cwd=os.getcwd()
        )
    elif caso == "base_abierta":
        connection = sqlite3.connect(base)
        connection.execute("SELECT 1 FROM session").fetchone()
    try:
        rc, row = _run_480s(base, t3, archive, flights)
    finally:
        if connection:
            connection.close()
    assert rc == 0, f"s-03 {caso}: rc: espera rc 0"
    assert row["aplicado"] is False, f"s-03 {caso}: aplicado falso"
    assert base.exists(), f"s-03 {caso}: la base sigue"
    assert not list(archive.glob("opencode/*/opencode.db")), (
        f"s-03 {caso}: no hay copia"
    )


def test_480s_s03_otro_proveedor_no_frena(tmp_path):
    """Un turno vivo de otro proveedor no bloquea la rotacion de opencode.

    Before: T3 tiene un turno ``running`` de codex y la base tiene ocho dias.
    During: ejecuta la pasada aplicada.
    After: la base cambia y aparece una copia sellada.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base)
    _t3_480s(t3, status="running", provider="codex")
    rc, row = _run_480s(base, t3, archive, flights)
    assert rc == 0, "s-03 otro proveedor: rc"
    assert row["aplicado"] is True, "s-03 otro proveedor: aplicado"
    assert len(list((archive / "opencode").iterdir())) == 1, (
        "s-03 otro proveedor: copia"
    )


@pytest.mark.parametrize("caso", ["seis_dias", "en_seco"])
def test_480s_s04_solo_cada_semana(caso, tmp_path):
    """Respeta la semana minima y no escribe en modo seco.

    Before: ``seis_dias`` es joven y ``en_seco`` es vieja sin ``--apply``.
    During: ejecuta la pasada correspondiente.
    After: la base permanece y solo la primera cuenta como pasada aplicada.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, age_days=6 if caso == "seis_dias" else 8)
    _t3_480s(t3)
    before = {
        str(path.relative_to(tmp_path)): path.stat().st_size
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    rc, row = _run_480s(base, t3, archive, flights, apply=caso != "en_seco")
    after = {
        str(path.relative_to(tmp_path)): path.stat().st_size
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert rc == 0, f"s-04 {caso}: rc"
    assert row["aplicado"] is (caso == "seis_dias"), f"s-04 {caso}: aplicado"
    assert base.exists(), f"s-04 {caso}: base"
    assert not (archive / "opencode").exists(), f"s-04 {caso}: no copia"
    if caso == "en_seco":
        stable_after = {
            name: size
            for name, size in after.items()
            if not name.endswith(("-shm", "-wal"))
        }
        stable_before = {
            name: size
            for name, size in before.items()
            if not name.endswith(("-shm", "-wal"))
        }
        assert stable_after == stable_before, "s-04 en_seco: no escribe"


def test_480s_s04_antes_de_la_semana_no_mira_nada_mas(tmp_path, monkeypatch):
    """Sale por edad antes de consultar esperas, T3 o espacio.

    Before: la base tiene seis dias y T3 no existe.
    During: hace fallar cualquier llamada posterior a ``toca``.
    After: la pasada aplicada termina sin llamar a esas guardas.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "missing.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, age_days=6)
    called = []

    def forbidden(*_args, **_kwargs):
        called.append(True)
        raise AssertionError("s-04 antes: se llamo una guarda posterior")

    monkeypatch.setattr(rotate_opencode.retire_worktree, "must_wait", forbidden)
    monkeypatch.setattr(rotate_opencode.shutil, "disk_usage", forbidden)
    rc, row = _run_480s(base, t3, archive, flights)
    assert rc == 0, "s-04 antes: rc: la pasada termina"
    assert row["aplicado"] is True, "s-04 antes: aplicado"
    assert called == [], "s-04 antes: no se miro nada mas"


def _corta_480s(caso, nested):
    """Hace fallar un solo paso de la pasada, como un corte.

    Before: ``nested`` es un ``monkeypatch`` que se deshace al acabar la primera pasada.
    During: cambia la copia, el borrado de la base o el de su carpeta por un ``OSError``.
    After: los demas borrados siguen siendo los de verdad.
    """
    unlink, rmdir = Path.unlink, Path.rmdir

    def copia(_origen, destino):
        """Before: recibe el destino temporal. During: deja medio fichero. After: falla."""
        destino.write_bytes(b"medio")
        raise OSError("corte")

    def borrado(self, *args, **kwargs):
        """Before: recibe un fichero. During: falla si es la base. After: borra los demas."""
        if self.name == "opencode.db":
            raise OSError("corte")
        return unlink(self, *args, **kwargs)

    def carpeta(self):
        """Before: recibe una carpeta. During: falla si es la apartada. After: quita las demas."""
        if self.name.startswith("rotada_"):
            raise OSError("corte")
        return rmdir(self)

    donde, nombre, doble = {
        "copia": (rotate_opencode, "copia", copia),
        "borrado": (Path, "unlink", borrado),
        "carpeta": (Path, "rmdir", carpeta),
    }[caso]
    nested.setattr(donde, nombre, doble)


@pytest.mark.parametrize("caso", ["copia", "borrado", "carpeta", "compactando"])
def test_480s_s05_una_pasada_cortada_se_termina(caso, tmp_path, monkeypatch):
    """Reintenta una pasada cortada y conserva la base nueva.

    Before: la copia puede fallar en un paso distinto o existir como corte real con diario.
    During: ejecuta la primera pasada y vuelve a ejecutarla tras preparar una base nueva.
    After: queda una copia completa, sin carpeta apartada y sin claves fuera de C: o D:.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _t3_480s(t3)
    if caso == "compactando":
        _apartada, journal = _cut_journal_480s(base, time.time())
        assert CLAVE_480S.encode() in journal, "s-05 compactando: control: diario"
    else:
        _base_480s(base)
        with monkeypatch.context() as nested:
            _corta_480s(caso, nested)
            first_rc, _first_row = _run_480s(base, t3, archive, flights)
        assert first_rc == 4, f"s-05 {caso}: primer rc"
    _base_480s(base, age_days=0.1, keys=set(), wal=False)
    second_rc, second_row = _run_480s(base, t3, archive, flights)
    assert second_rc == 0, f"s-05 {caso}: segundo rc"
    copies = (
        list((archive / "opencode").iterdir())
        if (archive / "opencode").is_dir()
        else []
    )
    assert len(copies) == 1, f"s-05 {caso}: una copia"
    assert sorted(p.name for p in copies[0].iterdir()) == [
        "HUELLAS.json",
        "opencode.db",
    ], f"s-05 {caso}: la copia solo lleva sello y base"
    assert not list(base.parent.glob("rotada_*")), f"s-05 {caso}: no quedan cortes"
    assert not [
        p.name
        for p in base.parent.rglob("*")
        if p.name.endswith(("-wal", "-shm", "-journal"))
    ], f"s-05 {caso}: no quedan diarios en C:"
    assert base.exists(), f"s-05 {caso}: la base nueva sigue"
    connection = sqlite3.connect(base)
    try:
        count = connection.execute("SELECT count(*) FROM session").fetchone()[0]
    finally:
        connection.close()
    assert count == 2, f"s-05 {caso}: conversaciones intactas"
    assert CLAVE_480S.encode() not in _files_bytes_480s(archive, base.parent), (
        f"s-05 {caso}: sin clave"
    )
    if caso != "carpeta":
        assert second_row.get("copias"), f"s-05 {caso}: registro"


@pytest.mark.parametrize("caso", ["ajena", "sin_base"])
def test_480s_s05_lo_ajeno_no_se_toca(caso, tmp_path):
    """Ignora una carpeta ajena y nombra una carpeta propia sin base.

    Before: hay una carpeta no canonica o una ``rotada_<UTC>`` incompleta.
    During: ejecuta ``main`` sobre una base de un dia.
    After: lo ajeno sigue entero y el caso propio devuelve el rc de aviso.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, age_days=1, keys=set())
    _t3_480s(t3)
    if caso == "ajena":
        folder = base.parent / "rotada_mia"
        folder.mkdir()
        (folder / "x").write_text("x", encoding="utf-8")
        rc, _row = _run_480s(base, t3, archive, flights)
        assert rc == 0, "s-05 ajena: rc: carpeta ignorada"
    else:
        folder = base.parent / "rotada_20260101T000000Z"
        folder.mkdir()
        (folder / "x").write_text("x", encoding="utf-8")
        rc, _row = _run_480s(base, t3, archive, flights)
        assert rc == 1, "s-05 sin_base: rc: carpeta nombrada"
    assert (folder / "x").read_text(encoding="utf-8") == "x", (
        f"s-05 {caso}: rc: contenido intacto"
    )


def test_480s_s06_sin_copia_igual_no_se_borra(tmp_path, monkeypatch):
    """No borra C: si tres bytes cambian en D: tras copiar.

    Before: la base vieja esta lista para rotar.
    During: modifica la copia temporal despues de calcular su huella.
    After: devuelve rc 1 y conserva la base apartada en C:.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base)
    _t3_480s(t3)
    real_copy = rotate_opencode.copia

    def torcida(origen, destino):
        """Before: recibe la copia que acaba de sellarse.

        During: cambia tres bytes del destino despues del hash original.
        After: devuelve el hash viejo para forzar la comprobacion de divergencia.
        """
        result = real_copy(origen, destino)
        with destino.open("r+b") as handle:
            handle.seek(200)
            handle.write(b"\xff\xfe\xfd")
        return result

    monkeypatch.setattr(rotate_opencode, "copia", torcida)
    rc, _row = _run_480s(base, t3, archive, flights)
    assert rc == 1, "s-06: rc: copia distinta"
    assert list(base.parent.glob("rotada_*/opencode.db")), (
        "s-06: rc: base apartada sigue"
    )
    assert base.exists() is False, (
        "s-06: rc: base original ya esta apartada, no borrada"
    )


@pytest.mark.parametrize(
    "caso", ["sin_disco", "sin_sitio_en_d", "sin_sitio_en_c", "t3_vacia", "sin_t3"]
)
def test_480s_s07_si_no_se_sabe_no_se_toca(caso, tmp_path, monkeypatch):
    """Devuelve rc 4 y deja C: intacto cuando falta una precondicion.

    Before: falta el disco, espacio, una T3 legible o una conversacion T3.
    During: ejecuta la pasada con la precondicion seleccionada.
    After: la base sigue y el programa no crea una copia.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base)
    _t3_480s(t3, empty=caso == "t3_vacia")
    if caso == "sin_disco":
        shutil.rmtree(archive)
    elif caso == "sin_sitio_en_d":
        monkeypatch.setattr(
            rotate_opencode.shutil,
            "disk_usage",
            lambda path: types.SimpleNamespace(
                free=19 * 10**9 if Path(path).is_relative_to(archive) else 10**15
            ),
        )
    elif caso == "sin_sitio_en_c":

        def usage(path):
            """Before: recibe una de las dos unidades de la pasada.

            During: deja un byte menos del doble de la base solo en C:.
            After: devuelve espacio suficiente para D: y escaso para compactar C:.
            """
            if Path(path) == base.parent:
                return types.SimpleNamespace(free=2 * base.stat().st_size - 1)
            return types.SimpleNamespace(free=10**15)

        monkeypatch.setattr(rotate_opencode.shutil, "disk_usage", usage)
    elif caso == "sin_t3":
        t3.unlink()
    rc, _row = _run_480s(base, t3, archive, flights)
    assert rc == 4, f"s-07 {caso}: rc"
    assert base.exists(), f"s-07 {caso}: base intacta"
    assert not (archive / "opencode").exists(), f"s-07 {caso}: sin copia"
    if caso == "sin_disco":
        assert not archive.exists(), "s-07 sin_disco: raiz no creada"


@pytest.mark.parametrize("caso", ["h47", "h49"])
def test_480s_s13_sin_hueco_avisa(caso, tmp_path, monkeypatch):
    """Avisa solo tras 48 horas sin una pasada buena.

    Before: T0 deja una pasada buena y despues T3 mantiene un turno vivo.
    During: ejecuta dos esperas, a T0+24h y a T0+{caso}, y consulta el tick en la segunda.
    After: solo h49 emite ``archivo-opencode``.
    """
    t0 = dt.datetime(2027, 2, 1, tzinfo=dt.timezone.utc).timestamp()
    current = [t0]
    monkeypatch.setattr(
        rotate_opencode, "time", types.SimpleNamespace(time=lambda: current[0])
    )
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    git_common = tmp_path / "git"
    archive.mkdir()
    flights.mkdir()
    (git_common / "worktrees").mkdir(parents=True)
    (archive / "worktrees").mkdir(parents=True)
    _base_480s(base, age_days=6.9, now=t0)
    _t3_480s(t3)
    rc0, _row0 = _run_480s(base, t3, archive, flights)
    _t3_480s(t3, status="running")
    esperas = []
    for horas in (24, 47 if caso == "h47" else 49):
        current[0] = t0 + horas * 3600
        rc, row = _run_480s(base, t3, archive, flights)
        esperas.append((rc, row.get("aplicado")))
    found = tope_carpetas.avisos(
        git_common,
        dt.datetime.fromtimestamp(current[0], tz=dt.timezone.utc),
        archive / "worktrees" / "barridos.jsonl",
        archive / "worktrees" / "borradores.jsonl",
    )
    actual = [item for item in found if item[0] == "archivo-opencode"]
    assert rc0 == 0, f"s-13 sin hueco {caso}: pasada inicial"
    assert esperas == [(0, False)] * 2, f"s-13 sin hueco {caso}: las dos esperan"
    assert [(item[0], item[1]) for item in actual] == (
        [] if caso == "h47" else [("archivo-opencode", "AVISO")]
    ), f"s-13 sin hueco {caso}: aviso"


def test_480s_el_libro_guarda_dos_mil(tmp_path):
    """Recorta el libro conservando dos mil lineas y la nueva al final.

    Before: el libro tiene 2.000 filas antiguas y la base joven cuenta como pasada buena.
    During: ejecuta ``main`` en modo aplicado.
    After: quedan 2.000 filas, desaparece la primera antigua y la ultima es la nueva.
    """
    base = tmp_path / "c" / "opencode" / "opencode.db"
    archive = tmp_path / "d"
    flights = tmp_path / "flights"
    t3 = tmp_path / "t3.sqlite"
    archive.mkdir()
    flights.mkdir()
    _base_480s(base, age_days=6)
    _t3_480s(t3)
    book = archive / "opencode.jsonl"
    book.write_text(
        "".join(json.dumps({"i": index}) + "\n" for index in range(2000)),
        encoding="utf-8",
    )
    rc, _row = _run_480s(base, t3, archive, flights)
    lines = book.read_text(encoding="utf-8").splitlines()
    assert rc == 0, "libro: rc"
    assert len(lines) == 2000, "libro: lineas"
    assert json.loads(lines[0])["i"] == 1, "libro: primera"
    assert json.loads(lines[-1])["aplicado"] is True, "libro: ultima"
