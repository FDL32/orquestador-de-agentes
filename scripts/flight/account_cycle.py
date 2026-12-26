#!/usr/bin/env python3
"""Guard puro del ciclo de cuentas de los workers IM/TR.

Before: la coordinadora recibe una cache validada, un roster opcional y un estado v2.
During: aplica eventos, conserva la lectura y decide el movimiento de los workers.
After: devuelve un estado nuevo y una acción serializable; solo ``--guardar`` persiste.
"""

import argparse
import contextlib
import copy
import hashlib
import importlib.util
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


PREFERIDA = "alvarovans"
REFUGIO = "brabander"
ESTADO_INICIAL = {
    "version": 2,
    "sujeto": "workers_im_tr",
    "ejecutor": "coordinadora",
    "workers_en_refugio": False,
    "parados_pendientes": False,
    "agotada": None,
    "despertar_en": None,
    "reintentos": 0,
    "lecturas": [],
    "roster_sha12": None,
    "cycle_id": None,
    "tasa_razon": None,
    "motivo": None,
    "revisor_im_en_refugio": False,
    "revisor_im_cuenta": None,
    "revisor_im_fase": None,
    "revisor_im_relevo": None,
    "revisor_im_retorno": None,
}
ACCIONES_VALIDAS = {
    "NONE",
    "ESPERAR",
    "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR",
    "REINTENTAR_DESPERTAR",
    "AVISAR_RESET_NO_OBSERVADO",
    "MOVE_WORKERS_PREFERIDA",
    "REVIVIR_WORKERS_PARADOS",
    "REFUGIO_AGOTADO_CON_WORKERS",
    "AMBAS_AGOTADAS",
    "DESPERTAR_NO_EJECUTADO",
    "ABORTAR_CICLO_Y_AVISAR",
}
_REANUDAR_ACCIONES = {
    "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR",
    "MOVE_WORKERS_PREFERIDA",
    "REVIVIR_WORKERS_PARADOS",
}


def _action(tipo="NONE", ejecutor=None, wake_at=None):
    """Construye la forma cerrada de una acción v2.

    Before: ``tipo`` identifica una transición y ``wake_at`` puede ser un epoch.
    During: normaliza el ejecutor a la coordinadora para toda acción operativa.
    After: devuelve las cuatro claves públicas, incluida ``reanudar_parados``.
    """
    ejecutor = None if tipo in {"NONE", "ESPERAR"} else "coordinadora"
    return {
        "tipo": tipo,
        "ejecutor": ejecutor,
        "wake_at": wake_at,
        "reanudar_parados": tipo in _REANUDAR_ACCIONES,
    }


def _numeric(value):
    """Comprueba que un valor sea un número finito y no un booleano.

    Before: el valor puede proceder de JSON o de una llamada interna.
    During: descarta booleanos, texto, ``None``, NaN e infinitos.
    After: devuelve un booleano sin lanzar excepciones.
    """
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _reset_for(state, readings):
    """Resuelve el reset de la ventana agotada.

    Before: el estado puede marcar la ventana de cinco horas o la semanal.
    During: selecciona únicamente el reset correspondiente a esa marca.
    After: devuelve un epoch o ``None`` si la cache no lo observó.
    """
    return (
        readings.get("weekly_resets")
        if state.get("agotada") == "semanal"
        else readings.get("resets")
    )


def _tasa(historial, lecturas):
    """Calcula la última tasa válida de consumo y su motivo.

    Before: ``historial`` contiene lecturas previas y ``lecturas`` la actual.
    During: acepta pares crecientes separados al menos 60 segundos y compatibles.
    After: devuelve ``(tasa, motivo)`` para persistir una explicación estable.
    """
    candidates = [
        *historial,
        {
            "ts": lecturas["checked_at"],
            "pct": lecturas["pct"],
            "reset": lecturas.get("resets"),
            "ventana": lecturas.get("ventana"),
        },
    ]
    latest = None
    for index in range(len(candidates) - 1):
        older, newer = candidates[index : index + 2]
        if not (
            _numeric(older.get("ts"))
            and _numeric(newer.get("ts"))
            and newer["ts"] > older["ts"]
            and newer["ts"] - older["ts"] >= 60
            and _numeric(older.get("pct"))
            and _numeric(newer.get("pct"))
            and not (
                older.get("ventana") is not None
                and newer.get("ventana") is not None
                and older.get("ventana") != newer.get("ventana")
            )
            and not (
                older.get("reset") is not None
                and newer.get("reset") is not None
                and older.get("reset") != newer.get("reset")
            )
        ):
            continue
        latest = (older, newer)
    if latest is None:
        return 1.0, "suelo-1pt-min"
    older, newer = latest
    rate = (newer["pct"] - older["pct"]) / ((newer["ts"] - older["ts"]) / 60)
    if rate <= 0:
        return 0, "pareja-valida-tasa-no-positiva"
    return rate, "pareja-valida"


def _remember(state, readings):
    """Añade la lectura actual y limita el historial.

    Before: el estado puede traer lecturas repetidas o más de cinco entradas.
    During: deduplica por timestamp y conserva solo las cinco más recientes.
    After: el estado representa la lectura actual como máximo una vez.
    """
    items = [
        item
        for item in state.get("lecturas", [])
        if item.get("ts") != readings["checked_at"]
    ]
    items.append(
        {
            "ts": readings["checked_at"],
            "pct": readings["pct"],
            "reset": readings.get("resets"),
            "ventana": readings.get("ventana"),
        }
    )
    state["lecturas"] = items[-5:]
    return state


def _cuenta_agotada(pct, weekly):
    """Identifica agotamiento solo en el límite terminal.

    Before: una cuenta puede tener porcentajes ausentes o numéricos.
    During: compara ambas ventanas con el 100 por ciento terminal.
    After: devuelve ``True`` únicamente si alguna ventana está agotada.
    """
    return (_numeric(pct) and pct >= 100) or (_numeric(weekly) and weekly >= 100)


def subagentes_largos_claude_permitidos(fase):
    """Aplica la restricción existente de subagentes largos.

    Before: ``fase`` es una fase externa que puede faltar o ser inválida.
    During: permite solo A, C y D, manteniendo la interfaz de 241a.
    After: devuelve ``True`` para A/C/D y ``False`` para cualquier otro valor.
    """
    return isinstance(fase, str) and fase in {"A", "C", "D"}


def _apply_event(state, event, readings, ahora):  # noqa: C901
    """Aplica un evento v2 al estado sin decidir todavía una acción.

    Before: ``state`` es una copia y ``event`` pertenece al vocabulario aceptado.
    During: proyecta la transición de workers, agotamiento o revisor IM.
    After: devuelve el estado actualizado o levanta ``ValueError`` para v1.
    """
    if event == "limite":
        state["agotada"] = "5h"
    elif event == "limite_semanal":
        state["agotada"] = "semanal"
    elif event == "worker_parado":
        state["parados_pendientes"] = True
        if state.get("agotada") is None:
            state["agotada"] = (
                "semanal" if readings.get("weekly_pct", 0) >= 100 else "5h"
            )
    elif event == "workers_en_refugio":
        state["workers_en_refugio"] = True
        if state.get("agotada") and state.get("despertar_en") is None:
            reset = _reset_for(state, readings)
            if _numeric(reset):
                state["despertar_en"] = reset + 60
    elif event == "workers_reanudados":
        state["parados_pendientes"] = False
    elif event == "workers_en_preferida":
        state.update(
            {
                "workers_en_refugio": False,
                "agotada": None,
                "despertar_en": None,
                "reintentos": 0,
                "motivo": None,
            }
        )
    elif event == "revisor_im_en_refugio":
        state.update(
            {
                "revisor_im_en_refugio": True,
                "revisor_im_cuenta": REFUGIO,
                "revisor_im_relevo": datetime.fromtimestamp(
                    ahora, tz=timezone.utc
                ).isoformat(),
            }
        )
    elif event == "revisor_im_en_preferida":
        state.update(
            {
                "revisor_im_en_refugio": False,
                "revisor_im_cuenta": PREFERIDA,
                "revisor_im_retorno": datetime.fromtimestamp(
                    ahora, tz=timezone.utc
                ).isoformat(),
            }
        )
    elif event in {
        "revisor_im_fase_a",
        "revisor_im_fase_b",
        "revisor_im_fase_c",
        "revisor_im_fase_d",
    }:
        state["revisor_im_fase"] = event.rsplit("_", 1)[-1].upper()
    else:
        raise ValueError(f"evento desconocido: {event}")
    return state


def decide(lecturas, estado, ahora, eventos):  # noqa: C901
    """Elige la acción v2 según el orden cerrado de la ficha.

    Before: ``lecturas`` es un mapa externo y ``estado`` una instantánea v2.
    During: aplica eventos, lectura, roster, terminales, agotamiento, wake y retorno.
    After: devuelve una pareja independiente ``(estado_nuevo, accion)``.
    """
    nuevo = copy.deepcopy(estado)
    for evento in eventos:
        _apply_event(nuevo, evento, lecturas, ahora)

    if not (_numeric(lecturas.get("pct")) and _numeric(lecturas.get("weekly_pct"))):
        return nuevo, _action()
    if nuevo.get("roster_sha12") is not None and nuevo.get(
        "roster_sha12"
    ) != lecturas.get("roster_sha12"):
        return nuevo, _action("ABORTAR_CICLO_Y_AVISAR")

    _remember(nuevo, lecturas)
    _tasa_valor, tasa_razon = _tasa(nuevo["lecturas"][:-1], lecturas)
    nuevo["tasa_razon"] = tasa_razon
    preferida_agotada = bool(nuevo.get("agotada")) or _cuenta_agotada(
        lecturas["pct"], lecturas["weekly_pct"]
    )
    refugio_agotado = _cuenta_agotada(
        lecturas.get("refugio_pct"), lecturas.get("refugio_weekly_pct")
    )
    if preferida_agotada and refugio_agotado:
        return nuevo, _action("AMBAS_AGOTADAS")
    if nuevo.get("workers_en_refugio") and refugio_agotado:
        return nuevo, _action("REFUGIO_AGOTADO_CON_WORKERS")

    if (
        nuevo.get("workers_en_refugio")
        and nuevo.get("agotada") == "5h"
        and _numeric(lecturas.get("weekly_pct"))
        and lecturas["weekly_pct"] >= 100
    ):
        nuevo["agotada"] = "semanal"
        nuevo["reintentos"] = 0
        reset = lecturas.get("weekly_resets")
        if not _numeric(reset):
            return nuevo, _action("AVISAR_RESET_NO_OBSERVADO")
        nuevo["despertar_en"] = reset + 60

    if not nuevo.get("workers_en_refugio") and preferida_agotada:
        cuota = (
            "semanal"
            if lecturas["weekly_pct"] >= 100 or nuevo.get("agotada") == "semanal"
            else "5h"
        )
        nuevo["agotada"] = cuota
        reset = (
            lecturas.get("weekly_resets")
            if cuota == "semanal"
            else lecturas.get("resets")
        )
        if not _numeric(reset):
            return nuevo, _action("AVISAR_RESET_NO_OBSERVADO")
        nuevo["despertar_en"] = reset + 60
        return nuevo, _action(
            "MOVE_WORKERS_REFUGE_Y_PROGRAMAR_DESPERTAR", wake_at=reset + 60
        )

    if nuevo.get("workers_en_refugio") and nuevo.get("parados_pendientes"):
        return nuevo, _action("REVIVIR_WORKERS_PARADOS")

    if nuevo.get("despertar_en") is not None:
        wake = nuevo["despertar_en"]
        if not _numeric(wake):
            return nuevo, _action("AVISAR_RESET_NO_OBSERVADO")
        if ahora < wake:
            return nuevo, _action("ESPERAR")
        quota = (
            lecturas["weekly_pct"]
            if nuevo.get("agotada") == "semanal"
            else lecturas["pct"]
        )
        if quota >= 85:
            if nuevo.get("workers_en_refugio") and ahora > wake + 600:
                return nuevo, _action("DESPERTAR_NO_EJECUTADO")
            if nuevo.get("reintentos", 0) < 5:
                nuevo["reintentos"] += 1
                nuevo["despertar_en"] = wake + 120
                return nuevo, _action("REINTENTAR_DESPERTAR", wake_at=wake + 120)
            return nuevo, _action("AVISAR_RESET_NO_OBSERVADO")

        weekly_latch = (
            nuevo.get("agotada") == "semanal"
            and 100 - lecturas["weekly_pct"] < 5
            and (
                lecturas.get("weekly_resets") is None
                or ahora < lecturas["weekly_resets"]
            )
        )
        if weekly_latch:
            if lecturas.get("weekly_resets") is None:
                return nuevo, _action("AVISAR_RESET_NO_OBSERVADO")
            return nuevo, _action("ESPERAR")
        if nuevo.get("workers_en_refugio") and ahora > wake + 600:
            nuevo["motivo"] = "retorno-tardio"
        return nuevo, _action("MOVE_WORKERS_PREFERIDA")

    if (
        nuevo.get("workers_en_refugio")
        and nuevo.get("agotada") is None
        and lecturas["pct"] < 85
        and lecturas["weekly_pct"] < 100
    ):
        return nuevo, _action("MOVE_WORKERS_PREFERIDA")
    return nuevo, _action()


def _parse_iso(value):
    """Parsea timestamps ISO con ``Z`` y fracciones largas.

    Before: ``value`` procede de una cache JSON.
    During: normaliza UTC y trunca fracciones a la precisión de Python 3.10.
    After: devuelve un epoch aware o levanta ``ValueError``.
    """
    if not isinstance(value, str):
        raise ValueError("timestamp no es texto")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    if "." in text:
        head, tail = text.split(".", 1)
        offset = ""
        for marker in ("+", "-"):
            position = tail.find(marker)
            if position > 0:
                tail, offset = tail[:position], tail[position:]
                break
        text = f"{head}.{tail[:6]}{offset}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp sin zona horaria")
    return parsed.timestamp()


def _read_cache(path, estado=None, ahora=None):  # noqa: C901
    """Lee y valida la cache con la tolerancia acotada de fase C v2.

    Before: ``path`` identifica una cache y ``estado`` puede declarar fase C completa.
    During: valida preferida normalmente o tolera sus resets/frescura solo con workers refugiados,
        agotada semanal y wake futuro; brabander mantiene datos y frescura obligatorios.
    After: devuelve lecturas normalizadas o levanta ``ValueError`` fail-closed.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        entry = data[PREFERIDA]
        checked = entry.get("checked_at")
        checked_at = checked if _numeric(checked) else _parse_iso(checked)
        ahora = time.time() if ahora is None else ahora
        phase_c_tolerance = (
            isinstance(estado, dict)
            and estado.get("workers_en_refugio") is True
            and estado.get("agotada") == "semanal"
            and _numeric(estado.get("despertar_en"))
            and ahora < estado["despertar_en"]
        )
        readings = {
            key: entry.get(key)
            for key in ("pct", "weekly_pct", "resets", "weekly_resets")
        }
        window = entry.get("ventana", entry.get("window"))
        windows = entry.get("windows")
        if window is None and isinstance(windows, list) and len(windows) == 1:
            only_window = windows[0]
            if isinstance(only_window, dict):
                window = only_window.get("id", only_window.get("label"))
        if window is not None and not isinstance(window, (str, int)):
            raise ValueError("ventana no numerica o textual")
        readings["ventana"] = window
        readings["checked_at"] = checked_at
        for key in ("pct", "weekly_pct"):
            if not _numeric(readings[key]):
                raise ValueError(f"{key} no numerico")
            if readings[key] < 0:
                raise ValueError(f"{key} negativo")
        for key in ("resets", "weekly_resets"):
            if isinstance(readings[key], str):
                readings[key] = _parse_iso(readings[key])
            if not _numeric(readings[key]):
                if not phase_c_tolerance:
                    raise ValueError(f"{key} no numerico")
                continue
            if not phase_c_tolerance and not (
                checked_at - 86400 <= readings[key] <= checked_at + 8 * 86400
            ):
                raise ValueError(f"{key} fuera de rango")

        refuge = data.get(REFUGIO)
        if phase_c_tolerance:
            if not isinstance(refuge, dict):
                raise ValueError("cuenta refugio ausente")
            refuge_checked = refuge.get("checked_at")
            refuge_checked_at = (
                refuge_checked
                if _numeric(refuge_checked)
                else _parse_iso(refuge_checked)
            )
            for key in ("pct", "weekly_pct"):
                if not _numeric(refuge.get(key)):
                    raise ValueError(f"refugio_{key} no numerico")
                if refuge[key] < 0:
                    raise ValueError(f"refugio_{key} negativo")
            for key in ("resets", "weekly_resets"):
                refuge_reset = refuge.get(key)
                if isinstance(refuge_reset, str):
                    refuge_reset = _parse_iso(refuge_reset)
                if not _numeric(refuge_reset):
                    raise ValueError(f"refugio_{key} no numerico")
                if (
                    not refuge_checked_at - 86400
                    <= refuge_reset
                    <= refuge_checked_at + 8 * 86400
                ):
                    raise ValueError(f"refugio_{key} fuera de rango")
            if abs(ahora - refuge_checked_at) > 1200:
                raise ValueError("cache refugio vieja o futura")

        if isinstance(refuge, dict):
            refuge_pct = refuge.get("pct")
            refuge_weekly = refuge.get("weekly_pct")
            readings["refugio_pct"] = refuge_pct if _numeric(refuge_pct) else None
            readings["refugio_weekly_pct"] = (
                refuge_weekly if _numeric(refuge_weekly) else None
            )
            if readings["refugio_pct"] is not None and readings["refugio_pct"] < 0:
                raise ValueError("refugio_pct negativo")
            if (
                readings["refugio_weekly_pct"] is not None
                and readings["refugio_weekly_pct"] < 0
            ):
                raise ValueError("refugio_weekly_pct negativo")
        else:
            readings["refugio_pct"] = None
            readings["refugio_weekly_pct"] = None
        if (checked_at - ahora > 1200) or (
            not phase_c_tolerance and abs(ahora - checked_at) > 1200
        ):
            raise ValueError("cache vieja o futura")
        return readings
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"cache no medible: {type(exc).__name__} {exc}") from exc


def _roster_sha12(path):
    """Calcula la identidad corta del roster.

    Before: ``path`` apunta a un roster suministrado por el caller.
    During: elimina BOM UTF-8 y calcula SHA-256 sobre los bytes restantes.
    After: devuelve los primeros doce dígitos hexadecimales o un error legible.
    """
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        return hashlib.sha256(raw).hexdigest()[:12]
    except OSError as exc:
        raise ValueError(f"roster ilegible: {type(exc).__name__} {exc}") from exc


def _read_state(path):
    """Lee un estado v2 o construye el inicial.

    Before: ``path`` puede no existir o contener JSON de un ciclo anterior.
    During: rechaza explícitamente el estado v1 sin migrarlo y completa defaults v2.
    After: devuelve una instantánea v2 o levanta un ``ValueError`` fail-closed.
    """
    if path is None or not path.exists():
        return copy.deepcopy(ESTADO_INICIAL)
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict) or value.get("version") != 2:
            if isinstance(value, dict) and value.get("version") == 1:
                raise ValueError("estado v1 madre/hija retirado")
            raise ValueError("estado sin version v2")
        defaults = copy.deepcopy(ESTADO_INICIAL)
        defaults.update(value)
        return defaults
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"estado ilegible: {type(exc).__name__} {exc}") from exc


def _save_state(path, state):
    """Reemplaza atómicamente el estado en su directorio destino.

    Before: ``path`` es escribible y ``state`` es serializable como JSON estricto.
    During: escribe un temporal en el mismo directorio y usa ``os.replace``.
    After: el destino contiene el estado y un error elimina el temporal residual.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(
                state, stream, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            )
            stream.write("\n")
        os.replace(temp, path)
    except (OSError, TypeError, ValueError):
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def _reset_watch_parse(argv):
    """Parse reset-watch and return ``(args, now, wake)``.

    Before: ``argv`` contains only arguments after the literal subcommand.
    During: enforce explicit cache/thread inputs and paired, zoned timestamps.
    After: return ``(args, now, wake)``; an empty thread returns
    ``(args, None, None)``.
    """
    parser = argparse.ArgumentParser(
        description="Observa el siguiente latido de reset", allow_abbrev=False
    )
    parser.add_argument("--cache", required=True)
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--store")
    parser.add_argument("--panel")
    parser.add_argument("--disparo", choices=("5h", "semanal"))
    parser.add_argument("--despertar")
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    if (args.disparo is None) != (args.despertar is None):
        parser.error("--disparo y --despertar deben ir juntos")
    try:
        now = (
            _reset_watch_timestamp(args.now)
            if args.now is not None
            else datetime.now(timezone.utc)
        )
        wake = (
            _reset_watch_timestamp(args.despertar)
            if args.despertar is not None
            else None
        )
    except (ValueError, OverflowError) as exc:
        parser.error(str(exc))
    if not args.thread_id.strip():
        return args, None, None
    return args, now, wake


def _reset_watch_timestamp(value):
    """Parse one required ISO timestamp with an explicit timezone.

    Before: ``value`` is a user-provided ISO string.
    During: accept ``Z`` or an explicit numeric offset and normalize to UTC.
    After: return an aware UTC datetime or raise ``ValueError``.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("instante ISO invalido")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("instante sin zona horaria")
    return parsed.astimezone(timezone.utc)


def _reset_watch_iso(value):
    """Format one UTC datetime with the contract's ``Z`` suffix."""
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _reset_watch_emit(payload):
    """Emit one compact ASCII JSON line for reset-watch."""
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))


def _reset_watch_panel(path):
    """Resolve the preferred account from the two required panel positions.

    Before: ``path`` points to the panel JSON or is absent for the engine panel.
    During: read UTF-8 with BOM tolerance and find the first Claude candidate.
    After: return the shared non-empty account or raise a typed panel failure.
    """
    panel_path = (
        Path(path)
        if path
        else Path(__file__).resolve().parents[2] / ".agent" / "config" / "agents.json"
    )
    try:
        panel = json.loads(panel_path.read_text(encoding="utf-8-sig"))
        assignments = panel["asignaciones"]
        accounts = []
        for position in ("tr.triador", "im.revisor"):
            candidates = assignments[position]["candidatos"]
            candidate = next(
                candidate
                for candidate in candidates
                if isinstance(candidate, dict) and candidate.get("familia") == "claude"
            )
            account = candidate.get("cuenta")
            if not isinstance(account, str) or not account.strip():
                raise ValueError("cuenta_panel_no_resuelta")
            accounts.append(account)
        if accounts[0] != accounts[1]:
            raise ValueError("cuenta_panel_no_resuelta")
        return accounts[0]
    except (
        OSError,
        UnicodeError,
        KeyError,
        TypeError,
        ValueError,
        StopIteration,
        json.JSONDecodeError,
        RecursionError,
    ) as exc:
        raise ValueError("cuenta_panel_no_resuelta") from exc


def _reset_watch_measure(account, cache, now, flag):
    """Load and invoke the sibling reset meter inside the new command branch.

    Before: ``account``, cache, time, and return hint are validated inputs.
    During: import the sibling by file location and call its canonical measure.
    After: return the meter's structured result, or a typed cache failure.
    """
    meter_path = Path(__file__).resolve().with_name("next_reset_runat.py")
    try:
        spec = importlib.util.spec_from_file_location("reset_watch_meter", meter_path)
        if spec is None or spec.loader is None:
            raise OSError("medidor no cargable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.measure(
            account, cache, now=now, retorno_ventana_agotada_antes=flag
        )
    except (OSError, ValueError, OverflowError):
        return {"medida": "NO_MEDIDO", "causa": "cache_ilegible", "checked_at": None}


def _reset_watch_store_rows(path, thread_id):
    """Read the selected store rows with a read-only SQLite connection.

    Before: ``path`` and ``thread_id`` identify the state database and owner.
    During: enforce the scheduled-task schema and query only the requested thread.
    After: return raw rows, or a typed store failure string.
    """
    if not path:
        path = os.environ.get("T3_STATE_DB") or str(
            Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        )
    connection = None
    try:
        database = Path(path).resolve()
        uri = database.as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only=ON")
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
        }
        required = {"task_id", "title", "enabled", "schedule_json", "thread_id"}
        if not required.issubset(columns):
            return None, "store_sin_esquema"
        rows = list(
            connection.execute(
                "SELECT task_id, title, enabled, schedule_json FROM scheduled_tasks WHERE thread_id = ?",
                (thread_id,),
            )
        )
        return rows, None
    except (OSError, sqlite3.Error):
        return None, "store_no_medido"
    finally:
        if connection is not None:
            connection.close()


def _reset_watch_task(row):
    """Validate one own once task row and normalize its public fields.

    Before: ``row`` may be any selected store row; this function filters the
    ``latido-reset`` title prefix itself.
    During: parse only the once schedule and enforce its timestamp and enabled flag.
    After: return a normalized task, ``None`` for another schedule type, or fail.
    """
    task_id, title, enabled, schedule_json = row
    if not isinstance(title, str) or not title.startswith("latido-reset"):
        return None
    try:
        schedule = json.loads(schedule_json)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("tarea_ilegible") from exc
    if not isinstance(schedule, dict):
        raise ValueError("tarea_ilegible")
    if schedule.get("type") != "once":
        return None
    try:
        run_at = _reset_watch_timestamp(schedule.get("runAt"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("tarea_ilegible") from exc
    if enabled not in (0, 1):
        raise ValueError("tarea_ilegible")
    return {"task_id": task_id, "run_at": run_at, "enabled": bool(enabled)}


def _reset_watch_store(path, thread_id):
    """Read own once tasks from the T3 store without permitting writes.

    Before: ``path`` identifies a SQLite state database and ``thread_id`` is exact.
    During: open read-only, assert the schema, filter SQL by thread, and validate JSON.
    After: return all valid own once tasks plus the selected task, or a store failure.
    """
    rows, store_error = _reset_watch_store_rows(path, thread_id)
    if store_error:
        return [], None, store_error
    try:
        tasks = [task for row in rows if (task := _reset_watch_task(row)) is not None]
        selected = sorted(
            tasks,
            key=lambda item: (
                -item["enabled"],
                -item["run_at"].timestamp(),
                item["task_id"],
            ),
        )
        return tasks, selected[0] if selected else None, None
    except ValueError as exc:
        return [], None, str(exc)


def _reset_watch_payload(**values):
    """Build the fixed reset-watch JSON payload.

    Before: callers provide normalized values for the thirteen public fields.
    During: preserve key order and serialize timestamps separately upstream.
    After: return the JSON-compatible ordered mapping.
    """
    names = (
        "resolucion",
        "medida",
        "causa",
        "cuenta",
        "ventana_agotada",
        "reset_esperado_utc",
        "wake_at_utc",
        "run_at_propuesto_utc",
        "ventana_disparo",
        "once",
        "lectura_fresca",
        "checked_at_utc",
        "rc",
    )
    return {name: values.get(name) for name in names}


def _reset_watch_prepare(measured, account, now):
    """Prepare the common measured fields and clock boundaries.

    Before: ``measured`` is the sibling meter result and ``now`` is UTC.
    During: apply the 1200-second action freshness rule and derive reset/wake.
    After: return the payload base, validity, clock, run-at, and reset datetimes.
    """
    checked_at = measured.get("checked_at")
    checked_dt = None
    if checked_at:
        try:
            checked_dt = _reset_watch_timestamp(checked_at)
        except ValueError:
            measured = {
                "medida": "NO_MEDIDO",
                "causa": "cache_ilegible",
                "checked_at": None,
            }
    fresh = checked_dt is not None and now - checked_dt <= timedelta(seconds=1200)
    if measured.get("medida") == "MEDIDO" and not fresh:
        measured = dict(measured)
        measured.update({"medida": "NO_MEDIDO", "causa": "cache_vieja_para_actuar"})
    base = _reset_watch_payload(
        resolucion="NO_MEDIDO",
        medida=measured.get("medida"),
        causa=measured.get("causa"),
        cuenta=account,
        lectura_fresca=fresh,
        checked_at_utc=measured.get("checked_at"),
        rc=9,
    )
    if measured.get("medida") != "MEDIDO" or not fresh:
        return base, False, None, None, None, measured
    clock = measured["reloj_ventana"]
    run_at = _reset_watch_timestamp(measured["runAt_utc"])
    reset = None if clock == "sonda" else run_at - timedelta(seconds=30)
    wake = run_at if reset is None else reset + timedelta(seconds=60)
    base.update(
        {
            "reset_esperado_utc": None if reset is None else _reset_watch_iso(reset),
            "wake_at_utc": _reset_watch_iso(wake),
            "ventana_agotada": "semanal"
            if measured.get("causa") == "semanal_agotada"
            else "5h"
            if measured.get("causa") == "sesion_agotada"
            else None,
        }
    )
    return base, True, clock, run_at, reset, measured


def _reset_watch_interval(now, run_at, reset, clock):
    """Return the task interval shared by both resolution modes."""
    if clock == "sonda":
        return now, run_at, False
    return reset + timedelta(seconds=60), reset + timedelta(seconds=120), True


def _reset_watch_valid_task(tasks, now, run_at, reset, clock):
    """Tell whether an enabled task falls in the current reset interval.

    Before: ``tasks`` contains validated own tasks and the meter clock is known.
    During: derive the interval once; with ``sonda`` the start is exclusive,
    otherwise both reset boundaries are inclusive.
    After: return whether at least one enabled task is actionable.
    """
    start, end, inclusive_start = _reset_watch_interval(now, run_at, reset, clock)
    return any(
        task["enabled"]
        and (start <= task["run_at"] if inclusive_start else start < task["run_at"])
        and task["run_at"] <= end
        for task in tasks
    )


def _reset_watch_resolve(args, now, wake, measured, tasks, clock, run_at, reset):
    """Apply tick or explicit-dispatch interval rules.

    Before: the meter clock and validated own tasks are available.
    During: choose pending, valid, rearm, arm, or move according to the contract.
    After: return resolution and cause without mutating external state.
    """
    if args.disparo:
        eligible = bool(measured.get("elegible_retorno")) or (
            args.disparo == "5h" and clock == "sonda"
        )
        if now >= wake and eligible:
            return "MOVER", measured.get("causa")
        valid = _reset_watch_valid_task(tasks, now, run_at, reset, clock)
        return ("NINGUNA" if valid else "REARMAR" if tasks else "ARMAR"), measured.get(
            "causa"
        )
    pending = any(
        task["enabled"]
        and now - timedelta(seconds=600)
        <= task["run_at"]
        <= now + timedelta(seconds=300)
        for task in tasks
    )
    valid = _reset_watch_valid_task(tasks, now, run_at, reset, clock)
    if pending:
        return "NINGUNA", "disparo_pendiente"
    if valid:
        return "NINGUNA", measured.get("causa")
    return ("REARMAR" if tasks else "ARMAR"), measured.get("causa")


def _reset_watch_main(argv):
    """Execute reset-watch and emit its one-line, side-effect-free decision.

    Before: ``argv`` begins after the literal reset-watch selector.
    During: resolve panel, measure, inspect store, apply interval rules, and choose rc.
    After: print exactly one ASCII-safe JSON payload and return its process code.
    """
    args, now, wake = _reset_watch_parse(argv)
    if now is None:
        payload = _reset_watch_payload(
            resolucion="NO_MEDIDO",
            medida="NO_MEDIDO",
            causa="thread_ausente",
            cuenta=None,
            lectura_fresca=False,
            checked_at_utc=None,
            rc=9,
        )
        _reset_watch_emit(payload)
        return 9
    try:
        account = _reset_watch_panel(args.panel)
    except ValueError:
        payload = _reset_watch_payload(
            resolucion="NO_MEDIDO",
            medida="NO_MEDIDO",
            causa="cuenta_panel_no_resuelta",
            cuenta=None,
            lectura_fresca=False,
            checked_at_utc=None,
            rc=9,
        )
        _reset_watch_emit(payload)
        return 9
    measured = _reset_watch_measure(
        account,
        args.cache,
        now,
        "weekly" if args.disparo == "semanal" else "session",
    )
    base, measured_ok, clock, run_at, reset, measured = _reset_watch_prepare(
        measured, account, now
    )
    if not measured_ok:
        if args.disparo:
            base["run_at_propuesto_utc"] = _reset_watch_iso(
                now + timedelta(seconds=300)
            )
            base["ventana_disparo"] = args.disparo
        _reset_watch_emit(base)
        return 9
    tasks, selected, store_error = _reset_watch_store(args.store, args.thread_id)
    if store_error:
        base["causa"] = store_error
        _reset_watch_emit(base)
        return 9
    base["once"] = (
        None
        if selected is None
        else {
            "task_id": selected["task_id"],
            "run_at_utc": _reset_watch_iso(selected["run_at"]),
            "enabled": selected["enabled"],
        }
    )
    resolution, cause = _reset_watch_resolve(
        args, now, wake, measured, tasks, clock, run_at, reset
    )
    wake_dt = _reset_watch_timestamp(base["wake_at_utc"])
    base.update(
        {
            "resolucion": resolution,
            "causa": cause,
            "rc": 0 if resolution == "NINGUNA" else 10,
            "run_at_propuesto_utc": _reset_watch_iso(wake_dt)
            if resolution in {"ARMAR", "REARMAR", "MOVER"}
            else None,
            "ventana_disparo": (
                "5h"
                if resolution == "MOVER"
                else "semanal"
                if (args.disparo == "semanal" or clock == "semanal")
                else "5h"
            )
            if resolution in {"ARMAR", "REARMAR", "MOVER"}
            else None,
        }
    )
    _reset_watch_emit(base)
    return base["rc"]


def main(argv=None):
    """Ejecuta la CLI y emite una única línea JSON.

    Before: los argumentos identifican cache, estado, roster y eventos externos.
    During: valida, decide y guarda solo cuando se solicita explícitamente.
    After: devuelve rc 0, 10 o 9; los eventos retirados terminan con argparse rc 2.
    """
    effective_argv = sys.argv[1:] if argv is None else argv
    if effective_argv and effective_argv[0] == "reset-watch":
        return _reset_watch_main(effective_argv[1:])
    parser = argparse.ArgumentParser(description="Guard del ciclo de workers IM/TR")
    parser.add_argument("--cache", default=os.environ.get("CC_USAGE_CACHE"))
    parser.add_argument("--estado", default=os.environ.get("ACCOUNT_CYCLE_STATE"))
    parser.add_argument(
        "--roster-path",
        dest="roster_path",
        default=os.environ.get("FLIGHT_ROSTER_PATH") or os.environ.get("FLIGHT_ROSTER"),
    )
    parser.add_argument("--evento", action="append", default=[])
    parser.add_argument("--guardar", action="store_true")
    allowed_events = {
        "limite",
        "limite_semanal",
        "worker_parado",
        "workers_en_refugio",
        "workers_reanudados",
        "workers_en_preferida",
        "revisor_im_en_refugio",
        "revisor_im_en_preferida",
        "revisor_im_fase_a",
        "revisor_im_fase_b",
        "revisor_im_fase_c",
        "revisor_im_fase_d",
    }
    args = parser.parse_args(argv)
    unknown = [event for event in args.evento if event not in allowed_events]
    if unknown:
        parser.error(f"evento desconocido: {unknown[0]}")
    state_path = Path(args.estado) if args.estado else None
    try:
        ahora = time.time()
        current = _read_state(state_path)
        readings = (
            _read_cache(Path(args.cache), current, ahora)
            if args.cache
            else (_ for _ in ()).throw(ValueError("cache no medible: ruta ausente"))
        )
        readings["roster_sha12"] = (
            _roster_sha12(Path(args.roster_path)) if args.roster_path else None
        )
        if current.get("roster_sha12") is None and readings["roster_sha12"] is not None:
            current["roster_sha12"] = readings["roster_sha12"]
            current["cycle_id"] = uuid.uuid4().hex
        if args.guardar and state_path is None:
            raise ValueError("estado no resoluble para guardar")
        updated, action = decide(readings, current, ahora, args.evento)
        if action["tipo"] not in ACCIONES_VALIDAS:
            raise ValueError(f"accion desconocida: {action['tipo']}")
        code = 0 if action["tipo"] in {"NONE", "ESPERAR"} else 10
        if args.guardar:
            _save_state(state_path, updated)
        payload = {
            "accion": action["tipo"],
            "ejecutor": action["ejecutor"],
            "wake_at": action["wake_at"],
            "reanudar_parados": action["reanudar_parados"],
            "rc": code,
            "motivo": updated.get("motivo") or "",
            "estado": updated,
        }
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        payload = {
            "accion": "NONE",
            "ejecutor": None,
            "wake_at": None,
            "reanudar_parados": False,
            "rc": 9,
            "motivo": reason,
            "estado": copy.deepcopy(ESTADO_INICIAL),
        }
        if state_path is not None and state_path.exists():
            with contextlib.suppress(ValueError):
                payload["estado"] = _read_state(state_path)
        code = 9
    try:
        encoded = json.dumps(
            payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError) as exc:
        encoded = json.dumps(
            {
                "accion": "NONE",
                "ejecutor": None,
                "wake_at": None,
                "reanudar_parados": False,
                "rc": 9,
                "motivo": str(exc) or type(exc).__name__,
                "estado": copy.deepcopy(ESTADO_INICIAL),
            },
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )
        code = 9
    print(encoded)
    return code


if __name__ == "__main__":
    sys.exit(main())
