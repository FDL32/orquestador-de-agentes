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
import json
import math
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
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


def main(argv=None):
    """Ejecuta la CLI y emite una única línea JSON.

    Before: los argumentos identifican cache, estado, roster y eventos externos.
    During: valida, decide y guarda solo cuando se solicita explícitamente.
    After: devuelve rc 0, 10 o 9; los eventos retirados terminan con argparse rc 2.
    """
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
