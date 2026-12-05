#!/usr/bin/env python3
"""Verifica una instalacion de watchdog sin producir efectos operativos.

Before: las especificaciones JSON describen una tarea y un almacen fixture.
During: se leen el XML y SQLite exclusivamente, y se contrasta su estado.
After: se emite un recibo JSON y se devuelve 0, 2 o 3 segun el resultado.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


EXIT_VERIFIED = 0
EXIT_REJECTED = 2
EXIT_UNVERIFIABLE = 3
ALLOWED_FLAGS = {
    "--heartbeat-check",
    "--vigilance-check",
    "--listen-task",
    "--ops-dir",
    "--flight-dir",
}
MODE_FLAG = {
    "Heartbeat": "--heartbeat-check",
    "Vigilance": "--vigilance-check",
    "Listen": "--listen-task",
}
MODE_SCRIPT = {
    "Heartbeat": "flight_stall_check.py",
    "Vigilance": "flight_stall_check.py",
    "Listen": "telegram_inbox.py",
}


def _result(state: str, reason: str = "") -> dict[str, Any]:
    """Before: state es un estado interno seguro.
    During: empaqueta estado y motivo sin incluir datos de entrada.
    After: devuelve un resultado serializable para el recibo.
    """
    return {"estado": state, "verificado": state == "VERIFICADO", "motivo": reason}


def _read_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Before: path apunta a una especificacion local.
    During: abre y decodifica JSON sin ejecutar su contenido.
    After: devuelve un objeto diccionario o un motivo de no verificabilidad.
    """
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "especificacion ausente o corrupta"
    if not isinstance(value, dict):
        return None, "la especificacion no es un objeto JSON"
    return value, None


def _xml_nodes(root: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    """Before: root es XML ya parseado.
    During: compara nombres locales para aceptar XML con o sin namespace.
    After: devuelve todos los nodos cuyo nombre local coincide.
    """
    return [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == name]


def _reject_install(reason: str, integrated: object) -> tuple[dict[str, Any], str, str]:
    """Before: reason describe una infraccion de instalacion.
    During: conserva el head sin exponer otros datos de entrada.
    After: devuelve un rechazo uniforme para el flujo principal.
    """
    return _result("RECHAZADO", reason), str(integrated), "RECHAZADO"


def _verify_install(spec: dict[str, Any]) -> tuple[dict[str, Any], str | None, str]:  # noqa: C901
    """Before: spec contiene el contrato de instalacion.
    During: valida modo, heads y los campos Exec del XML sin tocar el sistema.
    After: devuelve resultado, head integrado y estado de lectura.
    """
    mode = spec.get("mode")
    register = spec.get("register")
    integrated = spec.get("integrated_head", "")
    head = spec.get("head", "")
    if mode not in MODE_FLAG or not isinstance(register, bool):
        return _reject_install("modo o register invalido", integrated)
    if register and mode == "Heartbeat":
        return _reject_install("Heartbeat no admite register", integrated)
    if register and (not isinstance(integrated, str) or not integrated.strip()):
        return _reject_install("register exige integrated_head", integrated)
    if register and (not isinstance(head, str) or not head.strip()):
        return _reject_install("register exige head", integrated)
    if integrated and head and integrated != head:
        return _reject_install("head e integrated_head divergen", integrated)
    xml_value = spec.get("task_xml")
    if not isinstance(xml_value, str) or not xml_value:
        return (
            _result("NO_VERIFICABLE", "task_xml ausente"),
            str(integrated),
            "NO_VERIFICABLE",
        )
    try:
        root = ElementTree.parse(Path(xml_value)).getroot()  # noqa: S314
    except (OSError, ElementTree.ParseError, UnicodeError):
        return (
            _result("NO_VERIFICABLE", "XML ausente o corrupto"),
            str(integrated),
            "NO_VERIFICABLE",
        )
    commands = _xml_nodes(root, "Command")
    arguments = _xml_nodes(root, "Arguments")
    if len(commands) != 1 or len(arguments) != 1:
        return _result("RECHAZADO", "XML sin Exec unico"), str(integrated), "RECHAZADO"
    command = (commands[0].text or "").strip()
    args = (arguments[0].text or "").strip()
    if not command.lower().endswith("python.exe"):
        return (
            _result("RECHAZADO", "Command no termina en python.exe"),
            str(integrated),
            "RECHAZADO",
        )
    flags = set(re.findall(r"--[A-Za-z0-9_-]+", args))
    expected_flag = MODE_FLAG[mode]
    other_mode_flags = set(MODE_FLAG.values()) - {expected_flag}
    if (
        expected_flag not in flags
        or not flags <= ALLOWED_FLAGS
        or flags & other_mode_flags
    ):
        return (
            _result("RECHAZADO", "flags de Arguments invalidos"),
            str(integrated),
            "RECHAZADO",
        )
    if MODE_SCRIPT[mode] not in args:
        return (
            _result("RECHAZADO", "script incorrecto para el modo"),
            str(integrated),
            "RECHAZADO",
        )
    return _result("VERIFICADO"), str(integrated), "VERIFICADO"


def _open_read_only(path: Path) -> sqlite3.Connection:
    """Before: path identifica una copia SQLite de fixture.
    During: abre la base mediante URI mode=ro, sin crearla.
    After: devuelve una conexion que solo puede consultar el almacen.
    """
    return sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)


def _verify_rotation(spec: dict[str, Any]) -> dict[str, Any]:
    """Before: spec contiene ids opacos y una ruta de SQLite fixture.
    During: consulta scheduled_tasks en modo SQLite read-only.
    After: informa si la tarea entrante habilitada y ligada reemplaza a la saliente.
    """
    required = ("db", "incoming_task", "outgoing_task", "incoming_thread")
    if any(not isinstance(spec.get(key), str) or not spec[key] for key in required):
        return _result("RECHAZADO", "faltan campos de rotacion")
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_read_only(Path(spec["db"]))
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
        }
        if not {"task_id", "thread_id", "enabled"} <= columns:
            return _result("NO_VERIFICABLE", "esquema de tareas ilegible")
        incoming = connection.execute(
            "SELECT task_id, thread_id, enabled FROM scheduled_tasks WHERE task_id = ?",
            (spec["incoming_task"],),
        ).fetchone()
        outgoing = connection.execute(
            "SELECT 1 FROM scheduled_tasks WHERE task_id = ?", (spec["outgoing_task"],)
        ).fetchone()
    except (OSError, sqlite3.Error):
        return _result("NO_VERIFICABLE", "almacen SQLite ilegible")
    finally:
        if connection is not None:
            connection.close()
    good = (
        incoming is not None
        and bool(incoming[2])
        and incoming[1] == spec["incoming_thread"]
        and outgoing is None
    )
    result = _result(
        "VERIFICADO" if good else "RECHAZADO",
        "" if good else "estado de rotacion no coincide",
    )
    if "rotation_json" in spec and not isinstance(spec["rotation_json"], str):
        return _result("RECHAZADO", "rotation_json invalido")
    marker = spec.get("rotation_json")
    if marker:
        try:
            marker_data = json.loads(Path(marker).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return _result("NO_VERIFICABLE", "rotation_json ausente o corrupto")
        expected = {
            "incoming_task": spec["incoming_task"],
            "outgoing_task": spec["outgoing_task"],
            "thread_id": spec["incoming_thread"],
            "verified": good,
        }
        if marker_data != expected:
            return _result("RECHAZADO", "rotation_json no coincide con el almacen")
    return result


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    """Before: receipt contiene solo estados y metadatos no sensibles.
    During: escribe el unico artefacto permitido por el verificador.
    After: deja un JSON UTF-8 legible en path.
    """
    path.write_text(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    """Before: argv contiene rutas a specs y al recibo.
    During: verifica cada spec y consolida el resultado fail-closed.
    After: devuelve 0 si todo verifica, 2 si se rechaza o 3 si no se puede leer.
    """
    parser = argparse.ArgumentParser(description="Verificador read-only de watchdog")
    parser.add_argument("--install-spec", type=Path)
    parser.add_argument("--rotation-spec", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.install_spec is None and args.rotation_spec is None:
        parser.error("se requiere install-spec o rotation-spec")
    install = _result("NO_APLICA")
    rotation = _result("NO_APLICA")
    integrated = ""
    reasons: list[str] = []
    status = EXIT_VERIFIED
    for path, kind in (
        (args.install_spec, "install"),
        (args.rotation_spec, "rotation"),
    ):
        if path is None:
            continue
        data, error = _read_json(path)
        if error:
            result = _result("NO_VERIFICABLE", error)
            if kind == "install":
                install = result
            else:
                rotation = result
            reasons.append(error)
            status = max(status, EXIT_UNVERIFIABLE)
            continue
        if kind == "install":
            install, integrated, install_status = _verify_install(data)
            if install_status != "VERIFICADO":
                reasons.append(install["motivo"])
                status = max(
                    status,
                    EXIT_UNVERIFIABLE
                    if install_status == "NO_VERIFICABLE"
                    else EXIT_REJECTED,
                )
        else:
            rotation = _verify_rotation(data)
            if rotation["estado"] != "VERIFICADO":
                reasons.append(rotation["motivo"])
                status = max(
                    status,
                    EXIT_UNVERIFIABLE
                    if rotation["estado"] == "NO_VERIFICABLE"
                    else EXIT_REJECTED,
                )
    receipt = {
        "permiso": status == EXIT_VERIFIED,
        "actor": "verificador_read_only",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": "read-only",
        "integrated_head": integrated,
        "resultado_instalacion": install,
        "resultado_rotacion": rotation,
        "motivos": reasons,
    }
    try:
        _write_receipt(args.out, receipt)
    except (OSError, UnicodeError):
        return EXIT_UNVERIFIABLE
    return status


if __name__ == "__main__":
    raise SystemExit(main())
