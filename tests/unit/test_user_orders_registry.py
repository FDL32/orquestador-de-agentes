"""Pruebas del registro de ordenes de usuario de WOT-2026-369g.

Before: cada caso usa un almacen SQLite sintetico y un vuelo temporal.
During: las ordenes se anotan por la CLI del modulo y se inspeccionan sus bytes.
After: se comprueban las barreras de autoria, lectura, retirada y escritura.
"""

from __future__ import annotations

import io
import json
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.flight import check_producer_registry, user_orders_registry as uor


ROOT = Path(__file__).resolve().parents[2]
VERIFIER = uor.user_msgs._load_verifier()
IDS = {
    "A": "00000000-0000-4000-8000-000000000001",
    "B": "00000000-0000-4000-8000-000000000002",
    "Z": "00000000-0000-4000-8000-000000000003",
    "N": "00000000-0000-4000-8000-000000000004",
}


def _world(tmp_path: Path) -> tuple[Path, Path, sqlite3.Connection]:
    db = tmp_path / "state.sqlite"
    flight = tmp_path / "flight"
    flight.mkdir()
    connection = sqlite3.connect(db)
    connection.execute(
        f"create table {VERIFIER.SCHEMA_MESSAGES} "
        "(message_id text, thread_id text, created_at text, updated_at text, "
        "streaming int, payload_json text)"
    )
    connection.execute(
        f"create table {VERIFIER.SCHEMA_THREADS} "
        "(thread_id text, created_at text, updated_at text, deleted_at text)"
    )
    connection.execute(
        f"insert into {VERIFIER.SCHEMA_THREADS} values (?, ?, ?, ?)",  # noqa: S608
        ("thread-1", "2026-12-01T10:00:00.000Z", "2026-12-01T10:00:00.000Z", None),
    )
    connection.commit()
    return db, flight, connection


def _message(
    connection: sqlite3.Connection,
    message_id: str,
    day: int,
    text: str = "Objetivo 3 3 3 vp",
    *,
    created_by: str = "user",
    source: str = "web",
    sender: str | None = None,
) -> None:
    payload = {
        "createdBy": created_by,
        "creationSource": source,
        "text": text,
    }
    if sender is not None:
        payload["senderThreadId"] = sender
    stamp = f"2026-12-{day:02d}T10:00:00.000Z"
    connection.execute(
        f"insert into {VERIFIER.SCHEMA_MESSAGES} values (?, ?, ?, ?, ?, ?)",  # noqa: S608
        (message_id, "thread-1", stamp, stamp, 0, json.dumps(payload)),
    )
    connection.commit()


def _run(
    capsys, flight: Path, db: Path, command: str, *args: str
) -> tuple[int, str, str]:
    """Ejecuta la CLI y pasa ``--db`` solo a anotar o retirar.

    Before: ``command`` es una operacion de la CLI del registro.
    During: se captura la salida sin anadir opciones a aplicar o listar.
    After: se devuelven rc, stdout y stderr del proceso de juguete.
    """
    argv = [command, "--flight-dir", str(flight), *args]
    if command in ("anotar", "retirar"):
        argv.extend(("--db", str(db)))
    try:
        rc = uor.main(argv)
    except SystemExit as exc:
        rc = int(exc.code)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _annotate(
    capsys, flight: Path, db: Path, message_id: str, summary: str = "resumen"
) -> tuple[int, str, str]:
    return _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        message_id,
        "--resumen",
        summary,
        "--por",
        "CO-1",
        "--sin-pendientes",
    )


def _path(flight: Path) -> Path:
    return flight / uor.FILE_NAME


def test_369g_o01_texto_del_almacen(tmp_path: Path, capsys) -> None:
    """o-01 conserva el texto literal del almacen, no el resumen.

    Before: el mensaje tiene salto de linea y U+2028 en un almacen sintetico.
    During: se anota con un resumen distinto y se consulta el registro.
    After: la fila copia texto, fecha, hilo y autoria, y listar funciona.
    """
    db, flight, connection = _world(tmp_path)
    text = "Objetivo 3 3 3 vp\ncon salto\u2028raro  "
    _message(connection, IDS["A"], 3, text)
    rc, _, _ = _annotate(capsys, flight, db, IDS["A"], "otro resumen")
    assert rc == 0, "o-01 rc"
    rows = [
        json.loads(line)
        for line in _path(flight).read_text(encoding="utf-8").split("\n")
        if line
    ]
    assert len(rows) == 1, "o-01 filas"
    row = rows[0]
    assert row["texto"] == text, (
        f"o-01 texto {list(map(ord, row['texto']))} != {list(map(ord, text))}"
    )
    assert (
        row["fecha"],
        row["hilo"],
        row["resumen"],
        row["anotada_por"],
    ) == ("2026-12-03T10:00:00.000Z", "thread-1", "otro resumen", "CO-1"), "o-01 campos"
    rc, _, _ = _run(capsys, flight, db, "listar")
    assert rc == 0, "o-01 listar"


@pytest.mark.parametrize(
    "case",
    [
        "agente",
        "mcp",
        "remitente",
        "prefijo",
        "inexistente",
        "sin_texto",
        "resumen_vacio",
    ],
    ids=[
        "agente",
        "mcp",
        "remitente",
        "prefijo",
        "inexistente",
        "sin_texto",
        "resumen_vacio",
    ],
)
def test_369g_o02_solo_cuenta_el_usuario(tmp_path: Path, capsys, case: str) -> None:
    """o-02 solo admite mensajes escritos por el usuario a mano.

    Before: se prepara un candidato que falla una barrera concreta de autoria o texto.
    During: se intenta anotar sin modificar el fichero existente.
    After: rc 1 y bytes identicos prueban el rechazo fail-closed.
    """
    db, flight, connection = _world(tmp_path)
    good = IDS["A"]
    _message(connection, good, 3)
    _annotate(capsys, flight, db, good)
    before = _path(flight).read_bytes()
    candidate = str(uuid.uuid5(uuid.NAMESPACE_URL, f"wot-369g-{case}"))
    summary = "  " if case == "resumen_vacio" else "nuevo"
    if case == "agente":
        _message(connection, candidate, 4, created_by="agent")
    elif case == "mcp":
        _message(connection, candidate, 4, source="mcp")
    elif case == "remitente":
        _message(connection, candidate, 4, sender="x")
    elif case == "prefijo":
        candidate = "message:mcp:1"
        _message(connection, candidate, 4)
    elif case == "sin_texto":
        _message(connection, candidate, 4, text="  ")
    elif case != "inexistente":
        _message(connection, candidate, 4)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        candidate,
        "--resumen",
        summary,
        "--por",
        "CO-1",
        "--sin-pendientes",
    )
    assert rc == 1, "o-02 rc"
    assert _path(flight).read_bytes() == before, "o-02 bytes"


def test_369g_o03_repetir_no_duplica(tmp_path: Path, capsys) -> None:
    """o-03 hace idempotente la anotacion de una misma orden.

    Before: una orden valida ya esta anotada.
    During: se repite exactamente la misma orden.
    After: rc 0 y los bytes no cambian.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _annotate(capsys, flight, db, IDS["A"])
    before = _path(flight).read_bytes()
    rc, _, _ = _annotate(capsys, flight, db, IDS["A"])
    assert rc == 0, "o-03 rc"
    assert _path(flight).read_bytes() == before, "o-03 bytes"


@pytest.mark.parametrize(
    "case",
    ["anterior", "inexistente", "ya_retirada"],
    ids=["anterior", "inexistente", "ya_retirada"],
)
def test_369g_o04_retirada_rechazada(tmp_path: Path, capsys, case: str) -> None:
    """o-04 rechaza retiradas no posteriores o no vigentes.

    Before: la orden B esta anotada y el candidato depende del caso.
    During: se intenta retirar B.
    After: rc 1 y el registro conserva exactamente sus bytes.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["B"], 2)
    _annotate(capsys, flight, db, IDS["B"])
    if case == "anterior":
        candidate = IDS["A"]
        _message(connection, candidate, 1)
    elif case == "inexistente":
        candidate = IDS["Z"]
        _message(connection, candidate, 4)
    else:
        _message(connection, IDS["Z"], 3)
        _run(
            capsys,
            flight,
            db,
            "retirar",
            "--message-id",
            IDS["Z"],
            "--orden",
            IDS["B"],
            "--resumen",
            "retirada",
            "--por",
            "CO-2",
        )
        candidate = IDS["N"]
        _message(connection, candidate, 4)
    before = _path(flight).read_bytes()
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        candidate,
        "--orden",
        IDS["N"] if case == "inexistente" else IDS["B"],
        "--resumen",
        "retirada",
        "--por",
        "CO-2",
    )
    assert rc == 1, "o-04 rc"
    assert _path(flight).read_bytes() == before, "o-04 bytes"


def test_369g_o04_retirada_valida(tmp_path: Path, capsys) -> None:
    """o-04 retira una orden solo con un mensaje posterior.

    Before: A y B son ordenes vigentes anotadas.
    During: Z, posterior, retira B.
    After: A sigue vigente, B esta retirada y las filas anteriores permanecen.
    """
    db, flight, connection = _world(tmp_path)
    for key, day in (("A", 1), ("B", 2)):
        _message(connection, IDS[key], day)
        _annotate(capsys, flight, db, IDS[key])
    before = _path(flight).read_bytes()
    _message(connection, IDS["Z"], 3)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["B"],
        "--resumen",
        "retirada B",
        "--por",
        "CO-2",
    )
    assert rc == 0, "o-04 rc"
    live, gone = uor.split_rows(uor.read_rows(_path(flight)))
    assert [row["messageId"] for row in live] == [IDS["A"]], "o-04 vigentes"
    assert [row["messageId"] for row in gone] == [IDS["B"]], "o-04 retiradas"
    after = _path(flight).read_bytes()
    assert after.startswith(before) and len(after) > len(before), "o-04 bytes"


def test_369g_o04_retirar_sin_orden(tmp_path: Path, capsys) -> None:
    """o-04 rechaza retirar una orden vacia sin modificar el registro.

    Before: B esta anotada y Z es un mensaje posterior del usuario.
    During: se intenta retirar con --orden vacio.
    After: rc 1, stderr explica que no es una orden vigente y los bytes no cambian.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["B"], 2)
    _annotate(capsys, flight, db, IDS["B"])
    _message(connection, IDS["Z"], 3)
    before = _path(flight).read_bytes()
    rc, _, err = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        "",
        "--resumen",
        "retirada vacia",
        "--por",
        "CO-2",
    )
    assert rc == 1, "o-04 vacia rc"
    assert "no es una orden vigente" in err, "o-04 vacia motivo"
    assert _path(flight).read_bytes() == before, "o-04 vacia bytes"


def test_369g_o05_listar_separa(tmp_path: Path, capsys) -> None:
    """o-05 separa vigentes y retiradas y muestra sus datos literales.

    Before: A y B tienen textos, resumenes y autores diferentes.
    During: B se retira y se imprime la lista completa.
    After: cada seccion contiene solo la orden que le corresponde.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 1, "texto A")
    _annotate(capsys, flight, db, IDS["A"], "resumen A")
    _message(connection, IDS["B"], 2, "texto B")
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["B"],
        "--resumen",
        "resumen B",
        "--por",
        "CO-2",
        "--sin-pendientes",
    )
    _message(connection, IDS["Z"], 3)
    _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["B"],
        "--resumen",
        "retirada",
        "--por",
        "CO-3",
    )
    rc, out, _ = _run(capsys, flight, db, "listar")
    assert rc == 0, "o-05 rc"
    vigente, retirada = out.split("RETIRADAS: 1", 1)
    assert (
        "VIGENTES: 1" in vigente
        and IDS["A"] in vigente
        and "resumen de CO-1: resumen A" in vigente
        and 'manda el texto: "texto A"' in vigente
        and IDS["B"] not in vigente
    ), "o-05 vigentes"
    assert (
        IDS["B"] in retirada
        and "resumen de CO-2: resumen B" in retirada
        and 'manda el texto: "texto B"' in retirada
        and IDS["A"] not in retirada
    ), "o-05 retiradas"


@pytest.mark.parametrize(
    "case",
    ["cortada", "lista", "tipo", "no_utf8", "vacio"],
    ids=["cortada", "lista", "tipo", "no_utf8", "vacio"],
)
def test_369g_o06_ilegible(tmp_path: Path, capsys, case: str) -> None:
    """o-06 no silencia ninguna forma de registro ilegible.

    Before: el registro se corrompe en una variante concreta.
    During: se intenta listar y anotar una orden nueva.
    After: ambos rc son 2, los bytes son estables y el resumen dice NO MEDIDO.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _annotate(capsys, flight, db, IDS["A"])
    _message(connection, IDS["B"], 4)
    _annotate(capsys, flight, db, IDS["B"])
    path = _path(flight)
    valid = path.read_bytes()
    if case == "cortada":
        path.write_bytes(valid[:-20])
    elif case == "lista":
        path.write_bytes(valid + b"[]\n")
    elif case == "tipo":
        path.write_bytes(valid.replace(b'"tipo": "orden"', b'"tipo": "nada"', 1))
    elif case == "no_utf8":
        path.write_bytes(
            valid.replace(b'"resumen": "resumen"', b'"resumen": "bad \xff"', 1)
        )
    else:
        path.write_bytes(b"")
    before = path.read_bytes()
    rc, _, _ = _run(capsys, flight, db, "listar")
    assert rc == 2, "o-06 listar rc"
    _message(connection, IDS["Z"], 4)
    rc, _, _ = _annotate(capsys, flight, db, IDS["Z"])
    assert rc == 2, "o-06 anotar rc"
    assert path.read_bytes() == before, "o-06 bytes"
    assert "NO MEDIDO" in uor.summary_lines(path)[0], "o-06 resumen"


def test_369g_o06_ausente(tmp_path: Path, capsys) -> None:
    """o-06 distingue un registro ausente de un registro vacio.

    Before: el vuelo no tiene ordenes_usuario.jsonl.
    During: se lista y luego se anota una orden valida.
    After: listar da 2 sin crear, y anotar crea el fichero con rc 0.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    path = _path(flight)
    rc, _, _ = _run(capsys, flight, db, "listar")
    assert rc == 2, "o-06 listar rc"
    assert not path.exists(), "o-06 no lo crea"
    assert "NO MEDIDO" in uor.summary_lines(path)[0], "o-06 resumen"
    rc, _, _ = _annotate(capsys, flight, db, IDS["A"])
    assert rc == 0 and path.exists(), "o-06 anotar crea"


@pytest.mark.parametrize(
    "operation",
    ["anotar", "retirar", "aplicar"],
    ids=["anotar", "retirar", "aplicar"],
)
def test_369g_o07_fallo_de_escritura(
    tmp_path: Path, capsys, monkeypatch, operation: str
) -> None:
    """o-07 libera el cerrojo y el temporal si falla el replace.

    Before: existe una orden con la parte uno y bytes conocidos.
    During: os.replace falla solo durante la escritura solicitada.
    After: rc 2, bytes iguales y no quedan temporales ni cerrojo.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _annotate(capsys, flight, db, IDS["A"])
    path = _path(flight)
    row = json.loads(path.read_text(encoding="utf-8"))
    row["pendientes"] = ["uno"]
    path.write_text(
        json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    before = path.read_bytes()
    _message(connection, IDS["Z"], 4)

    def fail_replace(*_args, **_kwargs):
        raise OSError("replace fallido")

    monkeypatch.setattr(uor.registrar_od.os, "replace", fail_replace)
    if operation == "anotar":
        rc, _, err = _run(
            capsys,
            flight,
            db,
            "anotar",
            "--message-id",
            IDS["Z"],
            "--resumen",
            "nueva",
            "--por",
            "CO-1",
            "--sin-pendientes",
        )
    elif operation == "retirar":
        rc, _, err = _run(
            capsys,
            flight,
            db,
            "retirar",
            "--message-id",
            IDS["Z"],
            "--orden",
            IDS["A"],
            "--resumen",
            "retirada",
            "--por",
            "CO-1",
        )
    else:
        rc, _, err = _run(
            capsys,
            flight,
            db,
            "aplicar",
            "--orden",
            IDS["A"],
            "--parte",
            "uno",
            "--evidencia",
            "e-1",
            "--por",
            "CO-1",
        )
    assert rc == 2, "o-07 rc"
    assert "replace fallido" in err, f"o-07 motivo: {err}"
    assert path.read_bytes() == before, "o-07 bytes"
    assert not any(item.name.startswith(".") for item in flight.iterdir()), (
        "o-07 temporal"
    )
    assert not (flight / f"{uor.FILE_NAME}.lock").exists(), "o-07 cerrojo"


@pytest.mark.parametrize("count", [26, 20], ids=["veintiseis", "veinte"])
def test_369g_o08_resumen_acotado(tmp_path: Path, capsys, count: int) -> None:
    """o-08 limita el resumen a las veinte ordenes mas nuevas.

    Before: se anotan veinte o veintiseis ordenes con fechas distintas.
    During: se genera summary_lines.
    After: la lista coincide entera con el limite y su contador.
    """
    db, flight, connection = _world(tmp_path)
    for index in range(count):
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"wot-369g-o08-{index}"))
        _message(connection, message_id, index + 1)
        _annotate(capsys, flight, db, message_id, f"resumen {index}")
    lines = uor.summary_lines(_path(flight))
    expected = [
        f"ORDENES DEL USUARIO: 0 partes SIN APLICAR, {count} vigentes, 0 retiradas",
        *[
            f"- 2026-12-{index + 1:02d} {uuid.uuid5(uuid.NAMESPACE_URL, f'wot-369g-o08-{index}')!s} resumen {index}"
            for index in range(count - 1, max(-1, count - 21), -1)
        ],
    ]
    if count == 26:
        expected.append("- y 6 mas antiguas: usa listar")
    assert lines == expected, "o-08 lineas"


def test_369g_o20_registro_de_productores(tmp_path: Path) -> None:
    """o-20 resuelve la cita del registro de productores sin bloqueos.

    Before: el registro real y el arbol del motor estan disponibles.
    During: se carga y se resuelven todas sus citas.
    After: la entrada de ordenes_usuario existe y no genera findings.
    """
    registry = check_producer_registry.load_registry(
        ROOT / ".agent" / "config" / "producer_registry.yaml"
    )
    entries = [
        (index, item)
        for index, item in enumerate(registry["productores"])
        if "ordenes_usuario.jsonl" in item["ruta_o_patron"]
    ]
    assert len(entries) == 1, "o-20 entrada"
    index, _entry = entries[0]
    blocking, warnings = check_producer_registry.resolve_registry_citations(
        registry, ROOT
    )
    label = f"productores[{index}]"
    assert not [x for x in blocking if f"{label}.script_linea" in x], (
        f"o-20 bloqueo: {blocking}"
    )
    assert not [x for x in warnings if f"{label}.script_linea" in x], (
        f"o-20 aviso: {warnings}"
    )


def test_369g_o11_sin_decir_que_falta(tmp_path: Path, capsys) -> None:
    """o-11 exige declarar pendientes o declarar que no existen.

    Before: el almacen contiene un mensaje de usuario valido y no hay registro.
    During: anotar se invoca sin ninguna de las dos opciones de partes.
    After: rc 2 y no se crea el registro.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "resumen",
        "--por",
        "CO-1",
    )
    assert rc == 2, "o-11 rc"
    assert not _path(flight).exists(), "o-11 fichero"


def test_369g_o11_dos_partes(tmp_path: Path, capsys) -> None:
    """o-11 conserva dos partes pendientes en el orden recibido.

    Before: existe un mensaje de usuario valido.
    During: anotar recibe dos opciones --pendiente repetibles.
    After: rc 0 y pending devuelve ambas partes en orden.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "resumen",
        "--por",
        "CO-1",
        "--pendiente",
        "alta uno",
        "--pendiente",
        "alta dos",
    )
    assert rc == 0, "o-11 rc"
    pendientes = [
        (order["messageId"], part)
        for order, part in uor.pending(uor.read_rows(_path(flight)))
    ]
    assert pendientes == [(IDS["A"], "alta uno"), (IDS["A"], "alta dos")], "o-11 partes"


def test_369g_o12_aplicar_solo_esa_parte(tmp_path: Path, capsys) -> None:
    """o-12 aplica una parte sin cerrar la orden ni afectar a otra.

    Before: A tiene dos partes y B tiene una parte pendiente.
    During: se aplica solo la primera parte de A con evidencia y autor.
    After: ambas ordenes siguen vigentes, quedan dos partes y se registra la aplicacion.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "A uno",
        "--pendiente",
        "A dos",
    )
    _message(connection, IDS["B"], 4)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["B"],
        "--resumen",
        "B",
        "--por",
        "CO-2",
        "--pendiente",
        "B uno",
    )
    before = _path(flight).read_bytes()
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        IDS["A"],
        "--parte",
        "A uno",
        "--evidencia",
        "commit-1",
        "--por",
        "CO-9",
    )
    assert rc == 0, "o-12 rc"
    live, _gone = uor.split_rows(uor.read_rows(_path(flight)))
    assert {row["messageId"] for row in live} == {IDS["A"], IDS["B"]}, "o-12 vigente"
    pendientes = [
        (order["messageId"], part)
        for order, part in uor.pending(uor.read_rows(_path(flight)))
    ]
    assert pendientes == [(IDS["A"], "A dos"), (IDS["B"], "B uno")], "o-12 partes"
    after = _path(flight).read_bytes()
    assert after.startswith(before) and len(after) > len(before), "o-12 bytes"
    row = json.loads(after.splitlines()[-1])
    assert (
        row["orden"],
        row["parte"],
        row["evidencia"],
        row["anotada_por"],
    ) == (IDS["A"], "A uno", "commit-1", "CO-9"), "o-12 fila"


@pytest.mark.parametrize(
    "case",
    [
        "ya_aplicada",
        "texto_distinto",
        "orden_inexistente",
        "evidencia_vacia",
        "autor_vacio",
    ],
    ids=[
        "ya_aplicada",
        "texto_distinto",
        "orden_inexistente",
        "evidencia_vacia",
        "autor_vacio",
    ],
)
def test_369g_o13_aplicar_rechazado(tmp_path: Path, capsys, case: str) -> None:
    """o-13 rechaza cualquier aplicacion que no cumpla su contrato.

    Before: A tiene dos partes y la primera ya consta como aplicada.
    During: se intenta aplicar una variante invalida.
    After: rc 1 y el registro conserva exactamente sus bytes.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "uno",
        "--pendiente",
        "dos",
    )
    _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        IDS["A"],
        "--parte",
        "uno",
        "--evidencia",
        "e-1",
        "--por",
        "CO-1",
    )
    before = _path(flight).read_bytes()
    order = IDS["N"] if case == "orden_inexistente" else IDS["A"]
    part = (
        "uno"
        if case == "ya_aplicada"
        else "distinta"
        if case == "texto_distinto"
        else "dos"
    )
    evidence = "  " if case == "evidencia_vacia" else "e-2"
    author = "  " if case == "autor_vacio" else "CO-2"
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        order,
        "--parte",
        part,
        "--evidencia",
        evidence,
        "--por",
        author,
    )
    assert rc == 1, "o-13 rc"
    assert _path(flight).read_bytes() == before, "o-13 bytes"


def test_369g_o13_sin_registro(tmp_path: Path, capsys) -> None:
    """o-13 no crea el registro al aplicar sin fichero.

    Before: el vuelo no tiene ordenes_usuario.jsonl.
    During: se pide aplicar una parte inexistente.
    After: rc 2 y el fichero sigue ausente.
    """
    db, flight, _connection = _world(tmp_path)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        IDS["A"],
        "--parte",
        "uno",
        "--evidencia",
        "e-1",
        "--por",
        "CO-1",
    )
    assert rc == 2, "o-13 rc"
    assert not _path(flight).exists(), "o-13 crea"


def test_369g_o14_mismas_partes(tmp_path: Path, capsys) -> None:
    """o-14 hace idempotente la repeticion de todas las partes.

    Before: A esta anotada con uno y dos.
    During: se repite con ambas partes y luego solo con dos.
    After: ambas llamadas dan rc 0 y los bytes permanecen iguales.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    args = [
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "uno",
        "--pendiente",
        "dos",
    ]
    _run(capsys, flight, db, "anotar", *args)
    before = _path(flight).read_bytes()
    rc, _, _ = _run(capsys, flight, db, "anotar", *args)
    assert rc == 0, "o-14 rc"
    second_args = [*args[:6], "--pendiente", "dos"]
    rc, _, _ = _run(capsys, flight, db, "anotar", *second_args)
    assert rc == 0, "o-14 rc"
    assert _path(flight).read_bytes() == before, "o-14 bytes"


def test_369g_o14_parte_nueva(tmp_path: Path, capsys) -> None:
    """o-14 anade solo la parte olvidada y conserva una sola orden.

    Before: A esta anotada con uno y dos.
    During: se repite con dos y una parte nueva olvidada.
    After: la nueva fila solo lleva olvidada, A aparece una vez y pending contiene tres partes.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "uno",
        "--pendiente",
        "dos",
    )
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A nueva",
        "--por",
        "CO-2",
        "--pendiente",
        "dos",
        "--pendiente",
        "olvidada",
    )
    assert rc == 0, "o-14 rc"
    rows = uor.read_rows(_path(flight))
    live, _gone = uor.split_rows(rows)
    assert [row["messageId"] for row in live] == [IDS["A"]], "o-14 una vez"
    assert [(order["messageId"], part) for order, part in uor.pending(rows)] == [
        (IDS["A"], "uno"),
        (IDS["A"], "dos"),
        (IDS["A"], "olvidada"),
    ], "o-14 partes"
    assert rows[-1]["pendientes"] == ["olvidada"], "o-14 solo esa"


def test_369g_o15_partes_primero(tmp_path: Path, capsys) -> None:
    """o-15 muestra todas las partes antes del resumen de ordenes.

    Before: 28 ordenes vigentes, tres anotadas con partes y en orden de alta distinto.
    During: se genera summary_lines.
    After: las tres partes salen primero, de la mas vieja a la mas nueva.
    """
    db, flight, connection = _world(tmp_path)
    ids = [
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"wot-369g-o15-{index}"))
        for index in range(28)
    ]
    for index, message_id in enumerate(ids, 1):
        _message(connection, message_id, index)
    for index in range(27, 0, -13):
        _run(
            capsys,
            flight,
            db,
            "anotar",
            "--message-id",
            ids[index - 1],
            "--resumen",
            f"orden {index}",
            "--por",
            "CO-1",
            "--pendiente",
            f"parte {index}",
        )
    for index in range(1, 29):
        if index in (1, 14, 27):
            continue
        _run(
            capsys,
            flight,
            db,
            "anotar",
            "--message-id",
            ids[index - 1],
            "--resumen",
            f"orden {index}",
            "--por",
            "CO-1",
            "--sin-pendientes",
        )
    lines = uor.summary_lines(_path(flight))
    assert (
        lines[0]
        == "ORDENES DEL USUARIO: 3 partes SIN APLICAR, 28 vigentes, 0 retiradas"
    ), "o-15 cabecera"
    assert lines[1:4] == [
        f"- SIN APLICAR 2026-12-01 {ids[0]} parte 1",
        f"- SIN APLICAR 2026-12-14 {ids[13]} parte 14",
        f"- SIN APLICAR 2026-12-27 {ids[26]} parte 27",
    ], "o-15 orden"
    assert all("SIN APLICAR" not in line for line in lines[4:]), "o-15 resto"


def test_369g_o15_mas_de_veinte_partes(tmp_path: Path, capsys) -> None:
    """o-15 no recorta la lista de partes pendientes.

    Before: una orden tiene 23 partes distintas.
    During: se genera summary_lines.
    After: aparecen las 23 partes en el mismo orden.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    parts = [f"parte {index}" for index in range(23)]
    argv = ["--message-id", IDS["A"], "--resumen", "A", "--por", "CO-1"]
    for part in parts:
        argv.extend(("--pendiente", part))
    _run(capsys, flight, db, "anotar", *argv)
    lines = uor.summary_lines(_path(flight))
    assert lines[1:24] == [
        f"- SIN APLICAR 2026-12-03 {IDS['A']} {part}" for part in parts
    ], "o-15 todas"


def test_369g_o15_retirar_quita_las_suyas(tmp_path: Path, capsys) -> None:
    """o-15 quita del pendiente las partes de una orden retirada.

    Before: A y B tienen una parte pendiente.
    During: se retira A con un mensaje posterior.
    After: pending solo conserva la parte de B.
    """
    db, flight, connection = _world(tmp_path)
    for key, day in (("A", 1), ("B", 2)):
        _message(connection, IDS[key], day)
        _run(
            capsys,
            flight,
            db,
            "anotar",
            "--message-id",
            IDS[key],
            "--resumen",
            key,
            "--por",
            "CO-1",
            "--pendiente",
            f"parte {key}",
        )
    _message(connection, IDS["Z"], 3)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["A"],
        "--resumen",
        "retira A",
        "--por",
        "CO-2",
    )
    assert rc == 0, "o-15 rc"
    assert [
        (order["messageId"], part)
        for order, part in uor.pending(uor.read_rows(_path(flight)))
    ] == [(IDS["B"], "parte B")], "o-15 retirada"


@pytest.mark.parametrize(
    "case",
    ["misma_hora", "antes", "sin_mmmz"],
    ids=["misma_hora", "antes", "sin_mmmz"],
)
def test_369g_o16_retirada_no_posterior(tmp_path: Path, capsys, case: str) -> None:
    """o-16 rechaza retiradas no posteriores o con fecha no canonica.

    Before: la orden B tiene fecha 2026-12-02T10:00:00.000Z.
    During: se intenta retirar con hora igual, anterior o sin .mmmZ.
    After: rc 1 y bytes identicos.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["B"], 2)
    _annotate(capsys, flight, db, IDS["B"])
    if case == "misma_hora":
        _message(connection, IDS["Z"], 2)
    elif case == "antes":
        _message(connection, IDS["Z"], 1)
    else:
        stamp = "2026-12-02T11:30:00+01:00"
        connection.execute(
            f"insert into {VERIFIER.SCHEMA_MESSAGES} values (?, ?, ?, ?, ?, ?)",  # noqa: S608
            (
                IDS["Z"],
                "thread-1",
                stamp,
                stamp,
                0,
                json.dumps({"createdBy": "user", "creationSource": "web", "text": "Z"}),
            ),
        )
        connection.commit()
    before = _path(flight).read_bytes()
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["B"],
        "--resumen",
        "retira",
        "--por",
        "CO-2",
    )
    assert rc == 1, "o-16 rc"
    assert _path(flight).read_bytes() == before, "o-16 bytes"


def test_369g_o16_un_milisegundo_despues(tmp_path: Path, capsys) -> None:
    """o-16 admite una retirada un milisegundo posterior.

    Before: B esta anotada a las 10:00:00.000Z.
    During: Z se inserta a las 10:00:00.001Z y retira B.
    After: rc 0 y B aparece entre las retiradas.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["B"], 2)
    _annotate(capsys, flight, db, IDS["B"])
    stamp = "2026-12-02T10:00:00.001Z"
    connection.execute(
        f"insert into {VERIFIER.SCHEMA_MESSAGES} values (?, ?, ?, ?, ?, ?)",  # noqa: S608
        (
            IDS["Z"],
            "thread-1",
            stamp,
            stamp,
            0,
            json.dumps({"createdBy": "user", "creationSource": "web", "text": "Z"}),
        ),
    )
    connection.commit()
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["B"],
        "--resumen",
        "retira",
        "--por",
        "CO-2",
    )
    assert rc == 0, "o-16 rc"
    _live, gone = uor.split_rows(uor.read_rows(_path(flight)))
    assert [row["messageId"] for row in gone] == [IDS["B"]], "o-16 retirada"


def test_369g_o17_falla_la_segunda_lectura(tmp_path: Path, capsys, monkeypatch) -> None:
    """o-17 convierte un fallo de la segunda lectura en rc 2 sin escribir.

    Before: una orden valida esta en un registro y el almacen sintetico contiene Z.
    During: el primer cargador devuelve el verificador real y el segundo rompe _row_to_record.
    After: rc 2, dos llamadas al cargador y bytes intactos.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _annotate(capsys, flight, db, IDS["A"])
    _message(connection, IDS["Z"], 4)
    before = _path(flight).read_bytes()
    real = uor.user_msgs._load_verifier()
    calls = []

    class Proxy:
        def __getattr__(self, name):
            if name == "_row_to_record":

                def broken(_row):
                    raise KeyError("roto")

                return broken
            return getattr(real, name)

    def loader():
        calls.append(True)
        return (
            real
            if len(calls) == 1
            else SimpleNamespace(
                **{
                    name: getattr(Proxy(), name)
                    for name in dir(real)
                    if not name.startswith("__")
                }
            )
        )

    monkeypatch.setattr(uor.user_msgs, "_load_verifier", loader)
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["Z"],
        "--resumen",
        "Z",
        "--por",
        "CO-1",
        "--sin-pendientes",
    )
    assert rc == 2, "o-17 rc"
    assert len(calls) == 2, "o-17 llamadas"
    assert _path(flight).read_bytes() == before, "o-17 bytes"


@pytest.mark.parametrize(
    "case", ["parte_nueva", "repetida"], ids=["parte_nueva", "repetida"]
)
def test_369g_o18_orden_retirada(tmp_path: Path, capsys, case: str) -> None:
    """o-18 no permite anadir partes a una orden retirada y repite sin escribir.

    Before: A tiene una parte y despues se retira.
    During: se anota una parte nueva o la misma parte ya conocida.
    After: el rc depende del caso y los bytes quedan iguales.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 1)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "uno",
    )
    _message(connection, IDS["Z"], 2)
    _run(
        capsys,
        flight,
        db,
        "retirar",
        "--message-id",
        IDS["Z"],
        "--orden",
        IDS["A"],
        "--resumen",
        "retira",
        "--por",
        "CO-2",
    )
    before = _path(flight).read_bytes()
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "repite",
        "--por",
        "CO-1",
        "--pendiente",
        "tarde" if case == "parte_nueva" else "uno",
    )
    assert rc == (1 if case == "parte_nueva" else 0), "o-18 rc"
    assert _path(flight).read_bytes() == before, "o-18 bytes"


def test_369g_o19_listar_texto_entero(tmp_path: Path, capsys) -> None:
    """o-19 lista el texto completo sin recortarlo ni escapar UTF-8.

    Before: la orden contiene 900 letras y un final con flecha y emoji.
    During: se anota y se lista bajo stdout UTF-8.
    After: el texto completo, el final literal y la indicacion de autoridad aparecen.
    """
    db, flight, connection = _world(tmp_path)
    text = "a" * 900 + " fin \u2192 \U0001f680"
    _message(connection, IDS["A"], 3, text)
    _annotate(capsys, flight, db, IDS["A"], "resumen")
    rc, out, _ = _run(capsys, flight, db, "listar")
    assert rc == 0, "o-19 rc"
    assert "a" * 900 + " fin" in out, "o-19 entero"
    assert "fin \u2192 \U0001f680" in out, "o-19 tal cual"
    assert "manda el texto" in out, "o-19 manda"


def test_369g_o21_listar_cp1252(tmp_path: Path, capsys, monkeypatch) -> None:
    """o-21 hace imprimible una lista con caracteres no representables.

    Before: la orden tiene flecha, emoji y una parte pendiente.
    During: stdout se sustituye por un TextIOWrapper cp1252 durante listar.
    After: rc 0, la flecha se escapa y la salida llega a RETIRADAS: 0.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3, "texto \u2192 \U0001f680")
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "resumen \u2192 \U0001f680",
        "--por",
        "CO-1",
        "--pendiente",
        "parte \u2192 \U0001f680",
    )
    buffer = io.BytesIO()
    wrapper = io.TextIOWrapper(buffer, encoding="cp1252")
    original = uor.sys.stdout
    uor.sys.stdout = wrapper
    try:
        rc = uor.main(["listar", "--flight-dir", str(flight)])
    finally:
        wrapper.flush()
        uor.sys.stdout = original
    output = buffer.getvalue().decode("cp1252")
    assert rc == 0, "o-21 rc"
    lines = output.splitlines()
    assert lines[0] == (
        f"SIN APLICAR 2026-12-03 {IDS['A']} parte \\u2192 \\U0001f680"
    ), "o-21 parte"
    assert lines[-1] == "RETIRADAS: 0", "o-21 entera"


@pytest.mark.parametrize(
    "case", ["lista", "objeto", "anidada"], ids=["lista", "objeto", "anidada"]
)
def test_369g_o22_linea_rara(tmp_path: Path, capsys, case: str) -> None:
    """o-22 rechaza lineas JSON raras sin modificar el registro.

    Before: existe una orden valida y se anade una linea lista, objeto o JSON profundo.
    During: se lista y se intenta anotar otra orden.
    After: ambos rc son 2 y los bytes no cambian.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _annotate(capsys, flight, db, IDS["A"])
    path = _path(flight)
    valid = path.read_bytes()
    rare = (
        b'{"tipo": []}\n'
        if case == "lista"
        else b'{"tipo": {}}\n'
        if case == "objeto"
        else (b"[" * 100000)
    )
    path.write_bytes(valid + rare)
    before = path.read_bytes()
    rc, _, _ = _run(capsys, flight, db, "listar")
    assert rc == 2, "o-22 listar rc"
    _message(connection, IDS["Z"], 4)
    rc, _, _ = _annotate(capsys, flight, db, IDS["Z"])
    assert rc == 2, "o-22 anotar rc"
    assert path.read_bytes() == before, "o-22 bytes"


def test_369g_o23_tal_como_se_anoto(tmp_path: Path, capsys) -> None:
    """o-23 aplica una parte con espacios y salto tal como fue anotada.

    Before: la parte conserva dobles espacios y salto de linea.
    During: aplicar recibe exactamente ese mismo texto.
    After: rc 0 y no quedan pendientes.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    part = "a  b\nc"
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        part,
    )
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        IDS["A"],
        "--parte",
        part,
        "--evidencia",
        "e-1",
        "--por",
        "CO-1",
    )
    assert rc == 0, "o-23 rc"
    assert uor.pending(uor.read_rows(_path(flight))) == [], "o-23 pendientes"


def test_369g_o23_copiada_del_mensaje(tmp_path: Path, capsys) -> None:
    """o-23 permite aplicar la parte copiada de summary_lines.

    Before: la orden tiene una parte con espacios y salto de linea normalizados.
    During: se extrae la parte de la linea SIN APLICAR y se aplica.
    After: rc 0 y pending queda vacio.
    """
    db, flight, connection = _world(tmp_path)
    _message(connection, IDS["A"], 3)
    _run(
        capsys,
        flight,
        db,
        "anotar",
        "--message-id",
        IDS["A"],
        "--resumen",
        "A",
        "--por",
        "CO-1",
        "--pendiente",
        "a  b\nc",
    )
    line = uor.summary_lines(_path(flight))[1]
    part = line.split(f"{IDS['A']} ", 1)[1]
    rc, _, _ = _run(
        capsys,
        flight,
        db,
        "aplicar",
        "--orden",
        IDS["A"],
        "--parte",
        part,
        "--evidencia",
        "e-1",
        "--por",
        "CO-1",
    )
    assert rc == 0, "o-23 rc"
    assert uor.pending(uor.read_rows(_path(flight))) == [], "o-23 pendientes"
