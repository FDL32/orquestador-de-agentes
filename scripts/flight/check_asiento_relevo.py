#!/usr/bin/env python3
"""Mide sesiones que siguen sin asentar despues de un relevo.

Before: ``--flight-dir`` identifica un vuelo con registro, roster y libros
    legibles, y el almacen T3 contiene las proyecciones de sus hilos.
During: carga los medidores canonicos por ruta y solo realiza consultas de
    lectura, separando las sesiones que no se pueden medir.
After: devuelve rc 0, 1 o 2 y no escribe ningun estado, aviso ni libro.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


RC_OK = 0
RC_ATRASADAS = 1
RC_NO_MEDIDO = 2
PLAZO_S = 30 * 60
RETIENEN = ("orquestador", "supervisor", "ancestro_directo")
ACABADAS = frozenset(
    {
        "ASENTADA",
        "TERMINADA",
        "CERRADA",
        "COMPLETADA",
        "COMPLETED",
        "SETTLED",
        "CANCELADA",
        "PARADA",
        "FALLIDA",
        "FAILED",
        "RELEVADA",
    }
)
ENTREGADAS = frozenset({"ENTREGADA", "ENTREGADO"})
CALLADAS = frozenset({"LISTO_PENDIENTE_INTEGRAR", "PAUSADA"})
_HERMANOS = {}


class NoMedido(Exception):  # noqa: N818
    """Indica que no se pudo medir la base comun del vuelo."""


class SinMedir(Exception):  # noqa: N818
    """Indica que una sola sesion no permite sostener un veredicto."""


@dataclasses.dataclass(frozen=True)
class Atrasada:
    """Describe una sesion cuyo asentamiento ya corresponde."""

    codigo: str
    hilo: str
    clase: str
    motivo: str


@dataclasses.dataclass(frozen=True)
class Resultado:
    """Resultado publico de la medicion de relevo."""

    rc: int
    atrasadas: tuple[Atrasada, ...] = ()
    sin_medir: tuple[tuple[str, str], ...] = ()
    lineas: tuple[str, ...] = ()
    causa: str | None = None
    rechazo: str | None = None


@dataclasses.dataclass
class _Medida:
    """Contexto compartido de una pasada de medicion."""

    asiento: object
    drenaje: object
    connection: object
    settled: object
    store: Path
    flight_dir: Path
    registro_path: Path
    sesiones: list[dict]
    motor_root: Path
    receipts_dir: Path
    ops_dir: Path | None
    now: float
    codigo_activa: str
    recibos: dict[str, float] | None = None
    store_given: bool = False
    receipts_given: bool = False


def _hermano(nombre):
    """Carga un modulo hermano por ruta absoluta.

    Before: ``nombre`` identifica un script junto a este guion.
    During: registra el modulo antes de ejecutar su loader para soportar
        dataclasses y referencias internas.
    After: devuelve el modulo cargado o eleva ``ImportError``.
    """
    if nombre in _HERMANOS:
        return _HERMANOS[nombre]
    path = Path(__file__).resolve().with_name(nombre)
    spec = importlib.util.spec_from_file_location(
        f"check_asiento_relevo_{path.stem}", path
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _HERMANOS[nombre] = module
    return module


def _ascii(value):
    """Normaliza un texto para la salida CLI.

    Before: ``value`` es un texto producido por una medicion.
    During: aplana saltos y escapa caracteres no ASCII.
    After: devuelve una linea imprimible y estable.
    """
    return (
        " ".join(str(value).split()).encode("ascii", "backslashreplace").decode("ascii")
    )


def _read_json(path, label):
    """Lee un objeto JSON del vuelo.

    Before: ``path`` apunta a un fichero de configuracion del vuelo.
    During: valida UTF-8 y el tipo de objeto superior.
    After: devuelve un diccionario o eleva ``NoMedido``.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise NoMedido(label) from exc
    if not isinstance(value, dict):
        raise NoMedido(label)
    return value


def _text(value):
    """Devuelve texto no vacio o ``None``.

    Before: ``value`` procede de JSON no confiable.
    During: exige una cadena con contenido.
    After: devuelve la cadena recortada o ``None``.
    """
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_word(value):
    """Extrae la primera palabra de un estado.

    Before: ``value`` puede ser cualquier valor del registro.
    During: toma solo letras ASCII y guion bajo iniciales.
    After: devuelve el token en mayusculas o una cadena vacia.
    """
    match = re.match(r"[A-Za-z_]+", value if isinstance(value, str) else "")
    return match.group(0).upper() if match else ""


def _entry_code(entry):
    """Obtiene el codigo de una entrada de cadena o roster.

    Before: ``entry`` es un diccionario de sesion.
    During: acepta los nombres canonico y de compatibilidad.
    After: devuelve un codigo textual o ``None``.
    """
    if not isinstance(entry, dict):
        return None
    for key in ("session_code", "code", "codigo"):
        value = _text(entry.get(key))
        if value is not None:
            return value
    return None


def _entry_thread(entry):
    """Obtiene un threadId textual de una entrada.

    Before: ``entry`` es un diccionario de sesion.
    During: acepta la clave nueva y la legacy.
    After: devuelve el hilo o ``None``.
    """
    if not isinstance(entry, dict):
        return None
    for key in ("threadId", "thread_id", "thread"):
        value = _text(entry.get(key))
        if value is not None:
            return value
    return None


def _quote(value):
    """Cita una ruta o argumento para una orden pegable.

    Before: ``value`` es un escalar de la orden de diagnostico.
    During: normaliza separadores y escapa comillas dobles.
    After: devuelve el argumento entre comillas dobles.
    """
    text = str(value).replace("\\", "/").replace('"', '\\"')
    return f'"{text}"'


def _load_roster(flight_dir):
    """Lee el roster y resuelve la entrada del orquestador.

    Before: ``flight_dir`` contiene ``flight_roster.json``.
    During: carga ``orchestrator_entry`` y comprueba sus identificadores.
    After: devuelve roster, active_roles y orquestador validos.
    """
    roster = _read_json(flight_dir / "flight_roster.json", "roster no medido")
    active_roles = roster.get("active_roles")
    if not isinstance(active_roles, dict):
        raise NoMedido("roster no medido")
    roles = _hermano("roster_role_key.py")
    try:
        orquestador = roles.orchestrator_entry(active_roles)
    except Exception as exc:
        raise NoMedido(f"roster no medido: {exc}") from exc
    if not isinstance(orquestador, dict):
        raise NoMedido("orquestador no medido")
    if (
        _text(orquestador.get("session_code")) is None
        or _text(orquestador.get("threadId")) is None
    ):
        raise NoMedido("orquestador no medido")
    return roster, active_roles, orquestador


def _retenciones(flight_dir, activa, active_roles, orquestador):
    """Lee y clasifica las retenciones opcionales del vuelo.

    Before: ``activa`` y ``active_roles`` proceden del roster validado.
    During: comprueba campos textuales y la identidad de la CO activa.
    After: devuelve las lineas y los codigos retenidos, o eleva ``NoMedido`` si
        existe un fichero mal formado.
    """
    path = flight_dir / "retenciones_asiento.json"
    if not path.exists():
        return [], set()
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise NoMedido("retenciones no medibles") from exc
    if not isinstance(values, list):
        raise NoMedido("retenciones no medibles")
    lines = []
    retained = set()
    for value in values:
        if not isinstance(value, dict):
            raise NoMedido("retenciones no medibles")
        if any(_text(value.get(key)) is None for key in ("code", "motivo", "retiene")):
            raise NoMedido("retenciones no medibles")
        if _text(value.get("co_activa")) is None:
            raise NoMedido("retenciones no medibles")
        retencion = value
        rol = retencion["retiene"]
        if rol == "orquestador":
            rol_existe = isinstance(orquestador, dict)
        else:
            rol_existe = isinstance(active_roles.get(rol), dict)
        vale = rol in RETIENEN and rol_existe and retencion["co_activa"] == activa
        state = "aplicada" if vale else "caducada"
        if vale:
            retained.add(value["code"])
        lines.append(
            f"retencion {state}: {value['code']} motivo={value['motivo']} "
            f"retiene={rol} co_activa={retencion['co_activa']}"
        )
    return lines, retained


def _payload_sin_asentar(m, hilo):
    """Devuelve el payload de un hilo aun no asentado.

    Before: ``m.connection`` esta en la transaccion de solo lectura.
    During: descarta filas archivadas, asentadas y descendientes.
    After: devuelve el payload raiz o ``None`` si ya no corresponde medirlo.
    """
    fila = m.connection.execute(
        "SELECT payload_json, archived_at FROM orchestration_v2_projection_threads "
        "WHERE thread_id = ?",
        (hilo,),
    ).fetchone()
    if fila is None:
        raise SinMedir("hilo ausente del almacen")
    if fila[1] is not None or m.settled(hilo):
        return None
    payload = m.asiento._parse_json(fila[0], "payload hilo ilegible")
    lineage = payload.get("lineage")
    if isinstance(lineage, dict) and lineage.get("parentThreadId") is not None:
        return None
    return payload


def _usuario_reciente(m, hilo):
    """Comprueba si el usuario escribio en los ultimos treinta minutos.

    Before: ``hilo`` existe en el almacen y la conexion es de lectura.
    During: inspecciona mensajes de usuario cuyo payload declara ``user``.
    After: devuelve ``True`` si existe un mensaje reciente y eleva ``SinMedir``
        cuando una fecha o payload no se puede leer.
    """
    rows = m.connection.execute(
        "SELECT created_at, payload_json FROM orchestration_v2_projection_messages "
        "WHERE thread_id = ? AND role = 'user'",
        (hilo,),
    ).fetchall()
    for creado, raw in rows:
        payload = m.asiento._parse_json(raw, "payload de mensaje ilegible")
        if payload.get("createdBy") != "user":
            continue
        if m.now - m.asiento._iso_seconds(creado) < PLAZO_S:
            return True
    return False


def _run_viejo(m, hilo):
    """Comprueba que la ultima ejecucion terminal sea antigua.

    Before: ``hilo`` identifica una proyeccion con tabla de runs.
    During: selecciona por ordinal y valida estado y fecha.
    After: devuelve ``True`` solo ante un run de ``asiento.FIN`` con mas de
        treinta minutos.
    """
    rows = m.connection.execute(
        "SELECT status, ordinal, completed_at FROM "
        "orchestration_v2_projection_runs WHERE thread_id = ? ORDER BY ordinal DESC",
        (hilo,),
    ).fetchall()
    if not rows:
        return False
    status, _ordinal, acabado = rows[0]
    if not isinstance(status, str):
        raise SinMedir("estado de ejecucion no textual")
    if status.casefold() not in m.asiento.FIN:
        return False
    return m.now - m.asiento._iso_seconds(acabado) > PLAZO_S


def _recibo_posterior(m, sesion):
    """Comprueba si el ticket tiene un recibo posterior a ``started``.

    Before: ``sesion`` contiene un ticket o slot y un ``started`` textual.
    During: carga cada JSON legible una sola vez y conserva el timestamp mas
        reciente por ticket.
    After: devuelve si el recibo mas reciente es posterior; recibos ilegibles
        no se cuentan.
    """
    if m.recibos is None:
        m.recibos = {}
        try:
            paths = m.receipts_dir.glob("*.json") if m.receipts_dir.is_dir() else ()
        except OSError:
            paths = ()
        for path in paths:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                ticket = value.get("ticket") if isinstance(value, dict) else None
                if not isinstance(ticket, str) or not ticket.strip():
                    continue
                ts = m.asiento._iso_seconds(value.get("ts"))
                m.recibos[ticket] = max(m.recibos.get(ticket, float("-inf")), ts)
            except (
                OSError,
                UnicodeError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
                m.asiento.MeasurementError,
            ):
                continue
    ticket = m.asiento._ticket(sesion)
    recibido = m.recibos.get(ticket) if ticket is not None else None
    if recibido is None:
        return False
    return recibido > m.asiento._iso_seconds(sesion.get("started"))


def _libros(m):
    """Devuelve los libros de salida existentes sin duplicar rutas.

    Before: ``m`` contiene las rutas del vuelo y de operaciones.
    During: inspecciona cada carpeta en el orden canonico.
    After: devuelve cada ``comms_ledger.jsonl`` existente una sola vez.
    """
    libros = []
    vistos = set()
    for carpeta in (m.flight_dir, m.ops_dir):
        if carpeta is None:
            continue
        path = (carpeta / "comms_ledger.jsonl").resolve()
        if path.is_file() and path not in vistos:
            vistos.add(path)
            libros.append(path)
    return libros


def _drenada(m, codigo):
    """Exige drenaje rc 0 en todos los libros disponibles.

    Before: ``codigo`` es una CO y los libros son fuentes de solo lectura.
    During: delega cada libro en ``drenaje_saliente.evaluate`` con el registro
        del vuelo y el reloj comun.
    After: devuelve ``True`` si todos dan rc 0; rc 1 devuelve ``False`` y rc 2
        eleva ``SinMedir``.
    """
    libros = _libros(m)
    if not libros:
        raise SinMedir("sin libro de envios")
    error = None
    now = datetime.fromtimestamp(m.now, timezone.utc).isoformat()
    for libro in libros:
        result = m.drenaje.evaluate(
            codigo,
            libro,
            m.store,
            registry=m.registro_path,
            now=now,
        )
        if result.rc == 1:
            return False
        if result.rc == 2:
            error = result.message
    if error is not None:
        raise SinMedir(error)
    return True


def _mira_co(m, codigo, hilo):
    """Mide una coordinadora relevada, drenada y sin trabajo vivo."""
    if _payload_sin_asentar(m, hilo) is None:
        return None
    vivo, _senal = m.asiento._signal_state(m.connection, hilo)
    if vivo:
        return None
    if _usuario_reciente(m, hilo):
        return None
    if not _drenada(m, codigo):
        return None
    return Atrasada(codigo, hilo, "CO", "relevada, drenada y sin trabajo en marcha")


def _mira_sesion(m, sesion, codigo, hilo):  # noqa: C901
    """Mide una IM o TR usando el clasificador canonico final."""
    clase = m.asiento._session_class(codigo, sesion.get("role"))
    estado = _first_word(sesion.get("status"))
    if estado in CALLADAS:
        return None
    payload = _payload_sin_asentar(m, hilo)
    if payload is None:
        return None
    if estado in ACABADAS:
        pide_recibo = False
    elif estado in ENTREGADAS:
        pide_recibo = clase == "IM"
    elif estado == "ACTIVA":
        if clase != "IM":
            return None
        pide_recibo = True
    else:
        raise SinMedir("estado no reconocido")
    if _usuario_reciente(m, hilo):
        return None
    if not _run_viejo(m, hilo):
        return None
    if pide_recibo and not _recibo_posterior(m, sesion):
        return None
    item = {
        "codigo": codigo,
        "clase": clase,
        "session": sesion,
        "thread": hilo,
        "payload": payload,
    }
    juicio = m.asiento._classify_one(
        item, m.connection, m.motor_root, [m.receipts_dir], m.now, m.flight_dir
    )
    if juicio.estado == "NO_MEDIDO":
        raise SinMedir(juicio.motivo)
    if juicio.estado != "ASENTAR":
        return None
    return Atrasada(codigo, hilo, clase, juicio.motivo)


def _orden_antes(m, item, libro=None):
    """Construye la orden diagnostica previa al asentamiento.

    Before: ``item`` es una atrasada y ``m`` conserva las rutas explicitas.
    During: cita el script hermano y sus opciones literales.
    After: devuelve una orden completa en una sola linea.
    """
    executable = _quote(sys.executable)
    if item.clase == "CO":
        script = Path(__file__).resolve().with_name("drenaje_saliente.py")
        values = [
            executable,
            _quote(script),
            "--saliente",
            _quote(item.codigo),
            "--ledger",
            _quote(libro or (m.flight_dir / "comms_ledger.jsonl")),
            "--store",
            _quote(m.store),
            "--registry",
            _quote(m.registro_path),
        ]
    else:
        script = Path(__file__).resolve().with_name("asiento_sesiones.py")
        # fmt: off
        values = [
            executable,
            _quote(script),
            "--flight-dir",
            _quote(m.flight_dir),
            "--motor-root", m.motor_root,
            "--code",
            _quote(item.codigo),
        ]
        # fmt: on
        if m.store_given:
            values.extend(("--store", _quote(m.store)))
        if m.receipts_given:
            values.extend(("--receipts-dir", _quote(m.receipts_dir)))
    return " ".join(
        _quote(value) if isinstance(value, Path) else str(value) for value in values
    )


def _rechazo(atrasadas, m, sin_medir):
    """Redacta el rechazo accionable sin ejecutar ningun asentamiento.

    Before: ``atrasadas`` ya fueron medidas y ``sin_medir`` conserva las ciegas.
    During: incluye orden previa, organizacion y la forma de retener.
    After: devuelve un texto ASCII que el operador puede pegar y revisar.
    """
    rows = []
    for item in atrasadas:
        rows.append(f"- {item.codigo} hilo={item.hilo} motivo={_ascii(item.motivo)}")
        if item.clase == "CO":
            rows.extend(
                f"  antes: {_orden_antes(m, item, libro)}" for libro in _libros(m)
            )
        else:
            rows.append(f"  antes: {_orden_antes(m, item)}")
        rows.append("  asentar: t3_thread_organize sobre ese hilo (settle)")
    retention = m.flight_dir / "retenciones_asiento.json"
    rows.extend(
        (
            "  retener: anade a "
            f'{_quote(retention)} un objeto {{"code":"<codigo>",'
            f'"motivo":"<motivo>","retiene":"orquestador",'
            f'"co_activa":"{m.codigo_activa}"}}',
            "  este guion no asienta; solo mide y rechaza el alta.",
        )
    )
    rows.extend(f"  SIN_MEDIR {code}: {_ascii(motive)}" for code, motive in sin_medir)
    return "\n".join(rows)


def _candidate_measure(m, candidate, sin_medir, atrasadas):
    """Mide una candidata aislando su excepcion.

    Before: ``candidate`` tiene codigo, hilo y tipo reconocibles.
    During: llama al medidor CO o IM/TR y captura solo errores de esa sesion.
    After: agrega una atrasada o una entrada unica de ``sin_medir``.
    """
    codigo = candidate["codigo"]
    hilo = candidate["hilo"]
    try:
        if candidate["clase"] == "CO":
            item = _mira_co(m, codigo, hilo)
        else:
            item = _mira_sesion(m, candidate["sesion"], codigo, hilo)
    except Exception as exc:
        motivo = f"{type(exc).__name__}: {exc}"
        if (codigo, motivo) not in sin_medir:
            sin_medir.append((codigo, motivo))
        return
    if item is not None:
        atrasadas.append(item)


def _build_candidates(m, roster, active_roles, orquestador):  # noqa: C901
    """Selecciona CO, IM y TR que no pertenecen a la terna.

    Before: ``roster`` y ``m.sesiones`` estan validados.
    During: separa la terna, conserva el indice real de la cadena y selecciona
        la ultima fila por hilo.
    After: devuelve candidatas y una lista inicial de sesiones sin medir.
    """
    cadena = roster.get("cadena_contexto", [])
    relevo = roster.get("relevo")
    if not isinstance(cadena, list):
        raise NoMedido("cadena_contexto no medible")
    candidatas = cadena[1:]
    hilos_terna = set()
    codigos_terna = set()
    terna = [
        orquestador,
        active_roles.get("supervisor"),
        active_roles.get("ancestro_directo"),
    ]
    if isinstance(relevo, dict) and isinstance(relevo.get("siguiente"), dict):
        terna.append(relevo["siguiente"])
    for entry in terna:
        if isinstance(entry, dict):
            code = _entry_code(entry)
            hilo = _entry_thread(entry)
            if code:
                codigos_terna.add(code)
            if hilo:
                hilos_terna.add(hilo)
    selected = []
    sin_medir = []
    seen = set()
    for indice, entry in enumerate(candidatas, start=1):
        codigo = _entry_code(entry)
        hilo = _entry_thread(entry)
        if codigo is None or hilo is None:
            sin_medir.append((f"cadena_contexto[{indice}]", "identificador no textual"))
            continue
        if hilo in hilos_terna or codigo in codigos_terna:
            continue
        if hilo in seen:
            continue
        seen.add(hilo)
        selected.append({"codigo": codigo, "hilo": hilo, "clase": "CO"})
    por_hilo = {}
    for sesion in m.sesiones:
        code = _text(sesion.get("code"))
        role = sesion.get("role")
        if role not in ("implantacion", "triaje") and not (
            code and code.startswith(("IM-", "TR-"))
        ):
            continue
        hilo = _entry_thread(sesion)
        if hilo is None:
            checker = _hermano("check_cell_conformance.py")
            if checker.is_activa(sesion.get("status")):
                fallback = code or (
                    "IM-UNKNOWN" if role == "implantacion" else "TR-UNKNOWN"
                )
                sin_medir.append((fallback, "hilo activo ausente"))
            continue
        por_hilo[hilo] = sesion
    for hilo, sesion in por_hilo.items():
        code = _text(sesion.get("code"))
        role = sesion.get("role")
        code = code or ("IM-UNKNOWN" if role == "implantacion" else "TR-UNKNOWN")
        if hilo in seen:
            continue
        seen.add(hilo)
        selected.append(
            {
                "codigo": code,
                "hilo": hilo,
                "clase": m.asiento._session_class(code, role),
                "sesion": sesion,
            }
        )
    return selected, sin_medir


def revisa(  # noqa: C901
    flight_dir,
    *,
    store=None,
    receipts_dir=None,
    ops_dir=None,
    motor_root=None,
    now=None,
    registro=None,
):
    """Mide el relevo y devuelve un resultado sin efectos laterales.

    Before: ``flight_dir`` apunta al vuelo y ``registro`` es opcionalmente el
        JSON ya validado por el llamador.
    During: comprueba roster, marca, retenciones, almacen y candidatas en ese
        orden, cerrando siempre la conexion de solo lectura.
    After: devuelve ``Resultado`` incluso ante ``NoMedido``; nunca lanza por
        falta de medida.
    """
    flight = Path(flight_dir).resolve()
    registro_path = (flight / "session_registry.json").resolve()
    connection = None
    try:
        if registro is None:
            registro = _read_json(registro_path, "registro no medido")
        if not isinstance(registro, dict) or not isinstance(
            registro.get("sessions"), list
        ):
            raise NoMedido("registro no medido")
        if not all(isinstance(item, dict) for item in registro["sessions"]):
            raise NoMedido("registro no medido")
        roster, active_roles, orquestador = _load_roster(flight)
        if orquestador.get("estado") != "ACTIVO":
            return Resultado(RC_OK)
        codigo_activa = _text(orquestador.get("session_code"))
        fila_activa = next(
            (
                item
                for item in registro["sessions"]
                if item.get("code") == codigo_activa
            ),
            None,
        )
        if fila_activa is None:
            raise NoMedido("fila activa ausente")
        post = _hermano("post_relevo_check.py")
        marca = post._active_marker(fila_activa)[0]
        if marca is None:
            raise NoMedido("marca activa ausente")
        ahora = time.time() if now is None else float(now)
        if ahora - marca.timestamp() < PLAZO_S:
            return Resultado(RC_OK)
        lineas, valid_retained = _retenciones(
            flight, codigo_activa, active_roles, orquestador
        )
        if store is None:
            store_path = Path(
                _hermano("asiento_sesiones.py")._default_store()
            ).resolve()
            store_given = False
        else:
            store_path = Path(store).resolve()
            store_given = True
        connection, _row, settled = _hermano("asiento_sesiones.py")._store_lookup(
            store_path
        )
        asiento = _hermano("asiento_sesiones.py")
        drenaje = _hermano("drenaje_saliente.py")
        receipts = (
            Path(receipts_dir).resolve()
            if receipts_dir is not None
            else (flight / ".." / ".." / "integration_receipts").resolve()
        )
        ops = Path(ops_dir).resolve() if ops_dir is not None else None
        if ops is None:
            env_ops = os.environ.get("FLIGHT_OPS_DIR")
            if env_ops:
                ops = Path(env_ops).resolve()
        m = _Medida(
            asiento=asiento,
            drenaje=drenaje,
            connection=connection,
            settled=settled,
            store=store_path,
            flight_dir=flight,
            registro_path=registro_path,
            sesiones=registro["sessions"],
            motor_root=Path(motor_root).resolve()
            if motor_root is not None
            else Path(__file__).resolve().parents[2],
            receipts_dir=receipts,
            ops_dir=ops,
            now=ahora,
            codigo_activa=codigo_activa,
            store_given=store_given,
            receipts_given=receipts_dir is not None,
        )
        selected, sin_medir = _build_candidates(m, roster, active_roles, orquestador)
        atrasadas = []
        for candidate in selected:
            _candidate_measure(m, candidate, sin_medir, atrasadas)
        remaining = tuple(
            item for item in atrasadas if item.codigo not in valid_retained
        )
        if remaining:
            rechazo = _rechazo(remaining, m, sin_medir)
            return Resultado(
                RC_ATRASADAS,
                remaining,
                tuple(sin_medir),
                tuple(lineas),
                rechazo=rechazo,
            )
        return Resultado(RC_OK, (), tuple(sin_medir), tuple(lineas))
    except NoMedido as exc:
        return Resultado(RC_NO_MEDIDO, causa=_ascii(exc))
    except Exception as exc:
        return Resultado(RC_NO_MEDIDO, causa=_ascii(f"{type(exc).__name__}: {exc}"))
    finally:
        if connection is not None:
            connection.close()


def main(argv=None):
    """Ejecuta la medicion desde la linea de comandos.

    Before: argparse recibe un ``--flight-dir`` obligatorio y rutas opcionales.
    During: convierte ``--now`` a epoch y delega en ``revisa``.
    After: imprime un diagnostico ASCII y devuelve el rc del resultado.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--flight-dir", required=True)
    parser.add_argument("--store")
    parser.add_argument("--receipts-dir")
    parser.add_argument("--ops-dir")
    parser.add_argument("--motor-root")
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    now = None
    if args.now is not None:
        try:
            parsed = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            now = parsed.replace(
                tzinfo=timezone.utc if parsed.tzinfo is None else parsed.tzinfo
            ).timestamp()
        except (TypeError, ValueError):
            print("NO_MEDIDO: --now ilegible")
            return RC_NO_MEDIDO
    result = revisa(
        args.flight_dir,
        store=args.store,
        receipts_dir=args.receipts_dir,
        ops_dir=args.ops_dir,
        motor_root=args.motor_root,
        now=now,
    )
    for line in result.lineas:
        print(_ascii(line))
    if result.rc != RC_ATRASADAS:  # el rechazo ya las nombra
        for code, motive in result.sin_medir:
            print(f"SIN_MEDIR {code}: {_ascii(motive)}")
    if result.rc == RC_NO_MEDIDO:
        print(f"NO_MEDIDO: {_ascii(result.causa or 'sin causa')}")
    elif result.rc == RC_ATRASADAS:
        # linea a linea: _ascii aplana los saltos y las ordenes no se podrian copiar
        for line in (result.rechazo or "").splitlines():
            print(line.encode("ascii", "backslashreplace").decode("ascii"))
    else:
        print("OK: nada atrasado")
    return result.rc


if __name__ == "__main__":
    raise SystemExit(main())
