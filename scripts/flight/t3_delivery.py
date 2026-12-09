#!/usr/bin/env python3
"""Entrega sin modelo mediante webhook, buzón durable y confirmación del hilo.

Before: ``ops_dir`` identifica un directorio de operación y la configuración contiene
    un webhook; el transporte HTTP y la lectura del almacén son costuras inyectables.
During: escribe el motivo en ``delivery_inbox.jsonl``, firma y publica el aviso, y
    confirma el ``deliveryId`` leyendo únicamente el almacén SQLite en modo ro.
After: devuelve ``ENTREGADO`` solo cuando la confirmación del hilo es positiva; los
    fallos devuelven ``NO_ENTREGADO`` y solicitan una alarma Telegram confirmada.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import importlib.util
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


INBOX_NAME = "delivery_inbox.jsonl"
ROTATION_NAME = "webhook_rotation.json"
CONFIG_NAME = "t3_webhook.json"
STATE_DB_ENV = "T3_STATE_DB"
URL_ENV = "FLIGHT_T3_WEBHOOK_URL"
SECRET_ENV = "FLIGHT_T3_WEBHOOK_SECRET"  # noqa: S105
DIGEST_WINDOW_ENV = "FLIGHT_T3_DIGEST_WINDOW_S"
PERIOD_S = 10 * 60
HTTP_POST: Callable[..., Any] | None = None
NOW: Callable[[], float] = time.time
CONFIRM_SLEEP: Callable[[float], None] = time.sleep
CONFIRM_INTERVAL_S = 1.0
ALARM_STATE_NAME = "delivery_alarm_state.json"
ALARM_RETRY_LIMIT = 3
CLOCK_MARGIN_S = 2.0
DIGEST_WINDOW_DEFAULT_S = 300.0
DIGEST_WINDOW_MIN_S = 1.0
DIGEST_WINDOW_MAX_S = 600.0


def _redact(value: object) -> str:
    """Before: value puede contener una respuesta HTTP desconocida.
    During: conserva solo un diagnóstico sin URL, secreto ni cuerpo remoto.
    After: devuelve texto seguro para stderr y logs.
    """
    return type(value).__name__


def _load_sibling(name: str):
    """Before: name identifica un módulo hermano de este script.
    During: lo carga por ruta absoluta para funcionar fuera del package root.
    After: devuelve el módulo cargado sin depender de ``sys.path`` del llamador.
    """
    path = Path(__file__).with_name(f"{name}.py")
    module_name = f"flight_t3_{name}_{os.getpid()}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _config(ops_dir: Path) -> dict[str, Any]:
    """Before: ops_dir es el directorio de operación elegido por el vuelo.
    During: lee el fichero local o los tres placeholders de entorno.
    After: devuelve configuración mínima sin imprimir ni persistir secretos.
    """
    data: dict[str, Any] = {}
    path = ops_dir / CONFIG_NAME
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
    url = str(data.get("url") or os.environ.get(URL_ENV) or "")
    secret = str(data.get("secret") or os.environ.get(SECRET_ENV) or "")
    raw_window = data.get("digest_window_s", os.environ.get(DIGEST_WINDOW_ENV))
    try:
        digest_window_s = float(
            DIGEST_WINDOW_DEFAULT_S if raw_window is None else raw_window
        )
    except (TypeError, ValueError):
        digest_window_s = DIGEST_WINDOW_DEFAULT_S
    digest_window_s = max(
        DIGEST_WINDOW_MIN_S, min(DIGEST_WINDOW_MAX_S, digest_window_s)
    )
    return {
        "enabled": str(data.get("enabled", True)).lower(),
        "url": url,
        "secret": secret,
        "thread_id": str(data.get("thread_id") or ""),
        "digest_window_s": digest_window_s,
    }


def _append_inbox(ops_dir: Path, ref: str, source: str, summary: str) -> dict[str, str]:
    """Before: ref/source/summary son datos del evento, no credenciales.
    During: añade una línea JSON durable antes de cualquier POST.
    After: devuelve exactamente el registro escrito.
    """
    existing = read_inbox(ops_dir, ref)
    if existing is not None and not existing.get("delivery_id"):
        return existing
    row = {
        "ref": str(ref),
        "source": str(source),
        "summary": str(summary),
        "created_at": NOW(),
    }
    path = ops_dir / INBOX_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return row


def read_inbox(ops_dir: str | Path, ref: str) -> dict[str, Any] | None:
    """Before: el buzón contiene JSONL escrito por ``wake``.
    During: busca la última fila con la referencia indicada sin abrir ningún POST.
    After: devuelve el motivo durable o ``None`` si no existe.
    """
    try:
        rows = (Path(ops_dir) / INBOX_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(rows):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("ref") == ref:
            return row
    return None


def _update_inbox_row(ops_dir: Path, ref: str, patch: dict[str, Any]) -> None:
    """Before: ``ref`` ya tiene una línea durable en el buzón.
    During: fusiona ``patch`` en esa misma línea sin añadir un segundo registro.
    After: la referencia conserva su único registro con los campos actualizados.
    """
    path = ops_dir / INBOX_NAME
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for index in range(len(lines) - 1, -1, -1):
        try:
            row = json.loads(lines[index])
        except ValueError:
            continue
        if row.get("ref") != ref:
            continue
        row.update(patch)
        lines[index] = json.dumps(row, ensure_ascii=False, sort_keys=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        return


def _mark_posted(ops_dir: Path, ref: str, delivery_id: str, posted_at: float) -> None:
    """Before: el POST acaba de ser aceptado con un ``deliveryId``.
    During: guarda el id y el instante exacto del POST en la fila existente.
    After: una llamada posterior puede recomprobar ese mismo ``deliveryId``
        filtrando desde ``posted_at``, sin repetir el POST dentro de la ventana.
    """
    _update_inbox_row(
        ops_dir, ref, {"delivery_id": delivery_id, "posted_at": posted_at}
    )


def _mark_confirmed(ops_dir: Path, ref: str) -> None:
    """Before: el ``deliveryId`` de la fila fue confirmado en el hilo.
    During: marca la fila como confirmada sin tocar ``posted_at``.
    After: el episodio confirmado puede reconocerse dentro de ``PERIOD_S``
        sin reabrir el POST ni la confirmación.
    """
    _update_inbox_row(ops_dir, ref, {"confirmed": True, "confirmed_at": NOW()})


def _post(
    url: str, body: bytes, headers: dict[str, str], timeout: float
) -> tuple[int, dict[str, Any]]:
    """Before: url/body/header son valores ya preparados en memoria.
    During: ejecuta el transporte inyectado o urllib sin volcar datos sensibles.
    After: devuelve status y solo el JSON necesario del relay.
    """
    if HTTP_POST is not None:
        result = HTTP_POST(url, body, headers, timeout)
        if isinstance(result, tuple):
            return int(result[0]), dict(result[1] or {})
        return int(getattr(result, "status", 0)), dict(
            getattr(result, "json", {}) or {}
        )
    request = urllib.request.Request(  # noqa: S310
        url, data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            payload = response.read(64 * 1024)
            return int(response.status), json.loads(payload or b"{}")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise RuntimeError(_redact(exc)) from exc


def _open_store(path: Path) -> sqlite3.Connection:
    """Before: path apunta al almacén T3 de una fixture o instalación válida.
    During: abre SQLite con URI ``mode=ro`` y no ejecuta escrituras.
    After: devuelve una conexión de solo lectura.
    """
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def confirm_delivery(
    db: str | Path | None,
    delivery_id: str,
    thread_id: str,
    since: str = "0000-00-00T00:00:00.000Z",
) -> bool:
    """Before: recibe identificadores opacos y un almacén opcional.
    During: delega en la lectura canónica y convierte cualquier fallo de esquema en no confirmado.
    After: devuelve solo ``True`` para un mensaje agent/mcp materializado.
    """
    try:
        return _confirm_delivery(db, delivery_id, thread_id, since)
    except (
        AttributeError,
        ImportError,
        OSError,
        TypeError,
        ValueError,
        sqlite3.Error,
        RuntimeError,
    ):
        return False


def _confirm_delivery(
    db: str | Path | None,
    delivery_id: str,
    thread_id: str,
    since: str = "0000-00-00T00:00:00.000Z",
) -> bool:
    """Before: delivery_id/thread_id son identificadores opacos.
    During: busca un mensaje del hilo creado por agent/mcp cuyo id contiene el delivery.
    After: devuelve true solo para una confirmación materializada en proyección.
    """
    user_msgs = _load_sibling("user_msgs")
    verifier = user_msgs._load_verifier()
    connection = verifier.open_store_ro(user_msgs._database_path(db))
    try:
        verifier.check_schema(connection)
        for row in verifier._iter_thread_messages(connection, thread_id, since, ""):
            record = verifier._row_to_record(row)
            if (
                delivery_id in record.message_id
                and record.created_by == "agent"
                and record.creation_source == "mcp"
            ):
                return True
        return False
    finally:
        connection.close()


def _alarm(message: str, ops_dir: Path) -> bool:
    """Before: message no contiene credenciales.
    During: solicita la alarma Telegram a comms_alert y exige ``ok=True``.
    After: devuelve si el envío remoto fue confirmado.
    """
    try:
        comms_alert = _load_sibling("comms_alert")
        comms_alert.configure(str(ops_dir))
        result = comms_alert.notify_telegram(message)
        return bool(isinstance(result, dict) and result.get("ok") is True)
    except Exception:
        return False


def _alarm_once(ops_dir: Path, ref: str) -> bool:
    """Before: ref identifica un episodio fallido.
    During: reintenta hasta un tope y solo fija el episodio cuando Telegram confirma.
    After: el estado de alarma no contiene URL, secreto ni texto de usuario.
    """
    path = ops_dir / ALARM_STATE_NAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    refs = state.get("refs") if isinstance(state.get("refs"), dict) else {}
    episode = refs.get(ref) if isinstance(refs.get(ref), dict) else {}
    if episode.get("alerted") is True:
        return True
    attempts = int(episode.get("attempts", 0) or 0)
    if attempts >= ALARM_RETRY_LIMIT:
        return False
    now = NOW()
    if float(episode.get("next_retry_at", 0) or 0) > now:
        return False
    ok = _alarm("t3 delivery no confirmado", ops_dir)
    refs[ref] = {
        "attempts": attempts + 1,
        "alerted": bool(ok),
        "next_retry_at": now + PERIOD_S if not ok else 0,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"refs": refs}, sort_keys=True),
        encoding="utf-8",
        newline="\n",
    )
    return bool(ok)


def _clear_alarm(ops_dir: Path, ref: str) -> None:
    """Before: un ref acaba de confirmarse.
    During: limpia únicamente el episodio que coincide.
    After: una recaída posterior puede generar una alarma nueva.
    """
    path = ops_dir / ALARM_STATE_NAME
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    refs = state.get("refs") if isinstance(state.get("refs"), dict) else {}
    if ref in refs:
        refs.pop(ref, None)
        path.write_text(
            json.dumps({"refs": refs}, sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )


def _elapsed_since(row: dict[str, Any], *keys: str) -> float:
    """Before: row puede traer ``confirmed_at``/``posted_at``/``created_at``.
    During: usa el primer campo presente, en ese orden de preferencia.
    After: devuelve segundos transcurridos, o infinito si ninguno existe.
    """
    for key in keys:
        value = row.get(key)
        if value:
            return NOW() - float(value)
    return float("inf")


def _since_iso(ts: float) -> str:
    """Before: ts es un instante en epoch, ya con el margen de reloj aplicado.
    During: lo formatea como el ISO-8601 UTC que exige la verificación del hilo.
    After: devuelve el filtro ``since`` para ``confirm_delivery``.
    """
    return (
        datetime.fromtimestamp(max(ts, 0), timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _confirm_loop(
    checker: Callable[[str, str], bool],
    delivery_id: str,
    thread_id: str,
    deadline: float,
) -> bool:
    """Before: checker confirma un deliveryId concreto contra el hilo.
    During: reintenta hasta deadline sin repetir ningún POST.
    After: devuelve True solo con confirmación positiva dentro del plazo.
    """
    while True:
        if checker(delivery_id, thread_id):
            return True
        remaining = deadline - NOW()
        if remaining <= 0:
            return False
        CONFIRM_SLEEP(min(CONFIRM_INTERVAL_S, remaining))


def _post_and_confirm(
    root: Path,
    cfg: dict[str, Any],
    row: dict[str, Any],
    ref: str,
    timeout: float,
    db: str | Path | None,
    confirm: Callable[[str, str], bool] | None,
    deadline_span: float,
) -> dict[str, Any]:
    """Before: row es la fila durable (nueva o reutilizada) para este episodio.
    During: firma HMAC, publica el aviso y confirma el deliveryId en el hilo.
    After: devuelve ENTREGADO/NO_ENTREGADO; alarma confirmada en cualquier fallo.
    """
    if (
        cfg["enabled"] not in {"true", "1", "yes"}
        or not cfg["url"]
        or not cfg["secret"]
        or not cfg["thread_id"]
    ):
        _alarm_once(root, ref)
        return {"status": "NO_ENTREGADO", "rc": 2}
    payload = json.dumps(
        {"ref": row["ref"], "source": row["source"]},
        ensure_ascii=False,
    ).encode()
    signature = hmac.new(cfg["secret"].encode(), payload, hashlib.sha256).hexdigest()
    try:
        posted_at = NOW()
        status, response = _post(
            cfg["url"],
            payload,
            {
                "Content-Type": "application/json",
                "X-Flight-Signature": f"sha256={signature}",
            },
            timeout,
        )
        delivery_id = response.get("deliveryId") or response.get("delivery_id")
        if not (200 <= status < 300 and delivery_id):
            raise RuntimeError("relay no acepto el aviso")
        delivery_id = str(delivery_id)
        _mark_posted(root, ref, delivery_id, posted_at)
        since = _since_iso(posted_at)
        checker = confirm or (lambda did, tid: confirm_delivery(db, did, tid, since))
        if _confirm_loop(checker, delivery_id, cfg["thread_id"], NOW() + deadline_span):
            _mark_confirmed(root, ref)
            _clear_alarm(root, ref)
            return {"status": "ENTREGADO", "rc": 0, "delivery_id": delivery_id}
    except (OSError, RuntimeError, TypeError, ValueError, urllib.error.URLError):
        pass
    _alarm_once(root, ref)
    return {"status": "NO_ENTREGADO", "rc": 2}


def wake(
    ref: str,
    source: str,
    summary: str,
    timeout: float = 10.0,
    *,
    ops_dir: str | Path | None = None,
    db: str | Path | None = None,
    confirm: Callable[[str, str], bool] | None = None,
    confirm_timeout: float | None = None,
) -> dict[str, Any]:
    """Before: ref identifica el evento y ops_dir/db pueden ser fixtures.
    During: deduplica por ref y ventana (``PERIOD_S``): una ref ya confirmada dentro
        de la ventana no genera ni fila ni POST nuevos; una ref con ``deliveryId``
        pendiente dentro de la ventana solo recomprueba ESE id, filtrando desde su
        ``posted_at`` original con margen de reloj, sin repetir el POST; solo pasada
        la ventana se repite el POST (confirmada+vencida abre episodio nuevo con fila
        y POST nuevos; pendiente+vencida reutiliza la misma fila).
    After: devuelve status ENTREGADO/NO_ENTREGADO, rc 0/2 y nunca incluye secretos.
    """
    root = Path(ops_dir or os.environ.get("FLIGHT_OPS_DIR", ".")).resolve()
    cfg = _config(root)
    existing = read_inbox(root, ref)
    deadline_span = confirm_timeout if confirm_timeout is not None else timeout

    if not _is_immediate_wake(ref, source, summary):
        if existing is None:
            row = _append_inbox(root, ref, source, summary)
            _update_inbox_row(root, ref, {"accumulated": True})
        return {"status": "ACUMULADO", "rc": 0}

    if existing is not None and existing.get("confirmed") is True:
        if (
            _elapsed_since(existing, "confirmed_at", "posted_at", "created_at")
            < PERIOD_S
        ):
            return {
                "status": "ENTREGADO",
                "rc": 0,
                "delivery_id": existing.get("delivery_id"),
            }
    elif existing is not None and existing.get("delivery_id"):
        if _elapsed_since(existing, "posted_at", "created_at") < PERIOD_S:
            delivery_id = str(existing["delivery_id"])
            since = _since_iso(float(existing.get("posted_at", 0)) - CLOCK_MARGIN_S)
            checker = confirm or (
                lambda did, tid: confirm_delivery(db, did, tid, since)
            )
            deadline = NOW() + deadline_span
            if _confirm_loop(checker, delivery_id, cfg["thread_id"], deadline):
                _mark_confirmed(root, ref)
                _clear_alarm(root, ref)
                return {"status": "ENTREGADO", "rc": 0, "delivery_id": delivery_id}
            _alarm_once(root, ref)
            return {"status": "NO_ENTREGADO", "rc": 2}
        return _post_and_confirm(
            root, cfg, existing, ref, timeout, db, confirm, deadline_span
        )

    row = _append_inbox(root, ref, source, summary)
    return _post_and_confirm(root, cfg, row, ref, timeout, db, confirm, deadline_span)


def verify_rotation(
    incoming_task: str,
    outgoing_task: str,
    incoming_thread: str,
    *,
    db: str | Path | None = None,
    ops_dir: str | Path,
) -> bool:
    """Before: db es un almacén T3 de solo lectura y los ids son opacos.
    During: verifica tarea entrante habilitada, hilo correcto y ausencia de saliente.
    After: escribe el artefacto de rotación solo cuando las tres condiciones pasan.
    """
    marker = Path(ops_dir) / ROTATION_NAME
    marker.unlink(missing_ok=True)
    user_msgs = _load_sibling("user_msgs")
    connection = _open_store(user_msgs._database_path(db))
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
        }
        if not {"task_id", "thread_id", "enabled"} <= columns:
            return False
        incoming = connection.execute(
            "SELECT task_id, thread_id, enabled FROM scheduled_tasks WHERE task_id = ?",
            (incoming_task,),
        ).fetchone()
        outgoing = connection.execute(
            "SELECT 1 FROM scheduled_tasks WHERE task_id = ?", (outgoing_task,)
        ).fetchone()
        good = (
            incoming is not None
            and bool(incoming[2])
            and incoming[1] == incoming_thread
            and outgoing is None
        )
    finally:
        connection.close()
    if good:
        path = Path(ops_dir) / ROTATION_NAME
        path.write_text(
            json.dumps(
                {
                    "incoming_task": incoming_task,
                    "outgoing_task": outgoing_task,
                    "thread_id": incoming_thread,
                    "verified": True,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
    return good


def main(argv: list[str] | None = None) -> int:
    """Before: argv contiene solo la verificación opcional de relevo.
    During: lee el almacén en modo ro y materializa el resultado positivo.
    After: devuelve 0 si el relevo es válido y 2 en cualquier rechazo.
    """
    parser = argparse.ArgumentParser(
        description="Verificación read-only del webhook T3"
    )
    parser.add_argument("--verify-rotation", action="store_true")
    parser.add_argument("--incoming-task")
    parser.add_argument("--outgoing-task")
    parser.add_argument("--incoming-thread")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--ops-dir", type=Path)
    args = parser.parse_args(argv)
    if not args.verify_rotation:
        parser.error("--verify-rotation es obligatorio")
    if not all(
        (
            args.incoming_task,
            args.outgoing_task,
            args.incoming_thread,
            args.ops_dir,
        )
    ):
        parser.error("faltan parámetros de rotación")
    return (
        0
        if verify_rotation(
            args.incoming_task,
            args.outgoing_task,
            args.incoming_thread,
            db=args.db,
            ops_dir=args.ops_dir,
        )
        else 2
    )


DIGEST_BUDGET_S = 3.0
DIGEST_POST_TIMEOUT_S = 1.0


def _is_immediate_wake(ref: str, source: str, summary: str) -> bool:
    """Before: ref/source/summary describen un aviso de vuelo.
    During: clasifica fuentes operativas y marcadores de excepcion.
    After: devuelve si el aviso debe publicarse inmediatamente.
    """
    if source in {"detectors", "telegram", "digest"}:
        return True
    text = f"{ref} {summary}".upper()
    if "BLOQUEO" in text or "BLOCKED" in text or "CONSULTA_SEGUIR_PARAR" in text:
        return True
    if "LISTO_PARA_INTEGRAR" in text:
        return not any(marker in text for marker in ("MERGED", "MERGEADO", "MERGEADA"))
    return False


def _digest_rows(root: Path) -> list[dict[str, Any]]:
    """Before: root contiene un buzon JSONL local.
    During: lee solo filas acumuladas aun no digeridas y excluye digestes.
    After: devuelve las filas elegibles sin modificar el buzon.
    """
    try:
        lines = (root / INBOX_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(row, dict)
            and bool(row.get("ref"))
            and row.get("accumulated") is True
            and "digested" not in row
            and row.get("source") != "digest"
        ):
            rows.append(row)
    return rows


def drain_digest(
    ops_dir: str | Path,
    *,
    db: str | Path | None = None,
    budget_s: float = DIGEST_BUDGET_S,
) -> int:
    """Before: root contiene avisos acumulados y una configuracion T3.
    During: agrupa por hilo y tipo, publica cada digest dentro del presupuesto y marca
        solo sus componentes confirmados.
    After: devuelve el numero de grupos entregados y nunca propaga excepciones.
    """
    try:
        root = Path(ops_dir).resolve()
        cfg = _config(root)
        if (
            cfg["enabled"] not in {"true", "1", "yes"}
            or not cfg["url"]
            or not cfg["secret"]
            or not cfg["thread_id"]
        ):
            return 0
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in _digest_rows(root):
            key = (str(row.get("thread_id") or cfg["thread_id"]), str(row["source"]))
            grouped.setdefault(key, []).append(row)
        window_s = float(cfg.get("digest_window_s", DIGEST_WINDOW_DEFAULT_S))
        delivered = 0
        started = NOW()
        for (thread_id, kind), group in grouped.items():
            created_at = [
                float(row["created_at"])
                for row in group
                if isinstance(row.get("created_at"), (int, float))
            ]
            if created_at and NOW() - min(created_at) < window_s:
                continue
            remaining = budget_s - (NOW() - started)
            if remaining <= 0:
                break
            refs = sorted(str(row["ref"]) for row in group)
            digest_ref = (
                "digest-"
                + hashlib.sha256(
                    (thread_id + "|" + kind + "|" + "|".join(refs)).encode()
                ).hexdigest()[:16]
            )
            ordered_group = sorted(
                group,
                key=lambda row: (
                    float(row["created_at"])
                    if isinstance(row.get("created_at"), (int, float))
                    else float("inf")
                ),
            )
            payload = {
                "thread_id": thread_id,
                "type": kind,
                "count": len(ordered_group),
                "notices": [
                    {
                        "ref": row.get("ref"),
                        "source": row.get("source"),
                        "created_at": row.get("created_at"),
                        "summary": row.get("summary", ""),
                        "confirmed": row.get("confirmed", False),
                    }
                    for row in ordered_group
                ],
            }
            result = wake(
                digest_ref,
                "digest",
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                timeout=min(remaining, DIGEST_POST_TIMEOUT_S),
                ops_dir=root,
                db=db,
                confirm_timeout=min(remaining, budget_s),
            )
            if result.get("status") != "ENTREGADO":
                continue
            for row in group:
                _update_inbox_row(
                    root,
                    str(row["ref"]),
                    {"digested": True, "digest_ref": digest_ref},
                )
            delivered += 1
        return delivered
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
