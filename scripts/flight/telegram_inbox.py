#!/usr/bin/env python3
"""Poller único y buzón durable para las respuestas de Telegram.

Before: ``comms_alert.py`` vive junto a este script y el vuelo aporta un ops-dir
    configurado por ``--ops-dir``. El marcador Telegram y la allowlist se leen
    únicamente después de configurar ese directorio.
During: toma una lease exclusiva, consume ``getUpdates`` mediante una costura
    inyectable, persiste el buzón antes del offset y resuelve callbacks C-8/C-10
    bajo el lock compartido del emisor.
After: cada ciclo deja heartbeat y offset coherentes; ningún dato de usuario,
    token o autorización de push se escribe en claro.
"""

import argparse
import contextlib
import importlib.util
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path


def _load_comms_alert():
    """Carga el módulo emisor desde la ruta hermana en frío.

    Before: el script se ejecuta desde cualquier cwd y ``comms_alert.py`` está junto a él.
    During: intenta el paquete normal y después carga la ruta absoluta del módulo hermano.
    After: devuelve el módulo emisor sin importar módulos del ops-dir.
    """
    try:
        from scripts.flight import comms_alert as module

        return module
    except (ImportError, ModuleNotFoundError):
        path = Path(__file__).resolve().with_name("comms_alert.py")
        spec = importlib.util.spec_from_file_location(
            "telegram_inbox_comms_alert", path
        )
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar comms_alert.py") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def _load_p7_common():
    """Carga ``p7_common`` desde la ruta hermana, como ``_load_comms_alert``.

    Before: ``p7_common.py`` esta junto a este script y solo usa la biblioteca estandar.
    During: intenta el paquete normal y despues la ruta absoluta del modulo hermano.
    After: devuelve el modulo; ImportError si no se puede cargar.
    """
    try:
        from scripts.flight import p7_common as module

        return module
    except (ImportError, ModuleNotFoundError):
        path = Path(__file__).resolve().with_name("p7_common.py")
        spec = importlib.util.spec_from_file_location("telegram_inbox_p7_common", path)
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar p7_common.py") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


ca = _load_comms_alert()
p7_common = _load_p7_common()

OFFSET_NAME = "telegram_offset.json"
LEASE_NAME = "telegram_poller.lease"
HEARTBEAT_NAME = "telegram_poller_heartbeat.json"
MAILBOX_NAME = "respuestas_usuario_telegram.jsonl"
ORDERS_NAME = "ordenes_usuario_telegram.jsonl"
QUESTIONS_NAME = ca.TELEGRAM_QUESTIONS_NAME
LEASE_TTL_S = 120.0
MAX_AGE_S = 24 * 60 * 60
UUID36_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
CALLBACK_RE = re.compile(r"^q1:([^:]+):([0-9]+)$")
ROLE_ALIASES = {
    "co": "coordinadora",
    "coordinadora": "coordinadora",
    "sup": "supervisora",
    "supervisora": "supervisora",
}
AFFIRMATIVE = {"si", "sí", "vale", "ok", "confirmo", "de acuerdo"}
API_TRANSPORT = None
GET_UPDATES = None
LISTEN_TASK_MODE = False
LISTEN_RETRY_NAME = "listen_t3_retry.json"
LISTEN_RETRY_LIMIT = 3
LISTEN_RETRY_DELAY_S = 1.0


def _wake_delivery_row(ops_dir, row):
    """Despierta T3 para una fila durable, sin releer el texto del POST.

    Before: ``row`` procede del buzón Telegram o del buzón de entrega.
    During: carga el texto local y ejecuta el camino único de ``t3_delivery``.
    After: devuelve ``True`` solo si la confirmación del hilo fue positiva.
    """
    path = Path(__file__).with_name("t3_delivery.py")
    spec = importlib.util.spec_from_file_location("telegram_t3_delivery", path)
    if spec is None or spec.loader is None:
        return False
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        result = module.wake(
            str(row.get("ref") or row.get("delivery_id")),
            "telegram",
            str(row.get("texto") or row.get("summary") or "update Telegram"),
            ops_dir=ops_dir,
        )
    except Exception:
        return False
    return result.get("status") == "ENTREGADO"


def _listen_retry_state(ops_dir):
    state = _read_json(_ops_path(ops_dir, LISTEN_RETRY_NAME), {})
    return state if isinstance(state, dict) else {}


def _record_listen_retry(ops_dir, ref, delivered):
    """Persiste reintentos acotados sin duplicar filas del buzón.

    Before: ``ref`` identifica una fila de ``delivery_inbox.jsonl``.
    During: incrementa el intento fallido o elimina el pendiente confirmado.
    After: el siguiente ciclo puede reintentar hasta el límite configurado.
    """
    path = _ops_path(ops_dir, LISTEN_RETRY_NAME)
    state = _listen_retry_state(ops_dir)
    refs = state.get("refs") if isinstance(state.get("refs"), dict) else {}
    if delivered:
        refs.pop(ref, None)
    else:
        current = refs.get(ref) if isinstance(refs.get(ref), dict) else {}
        attempts = int(current.get("attempts", 0) or 0) + 1
        refs[ref] = {
            "attempts": attempts,
            "next_retry_at": _now() + LISTEN_RETRY_DELAY_S,
        }
    _atomic_write(path, {"refs": refs})


def _retry_listen_wakes(ops_dir):
    """Reintenta pendientes Telegram ya persistidos antes de consumir updates.

    Before: ``delivery_inbox.jsonl`` puede contener entregas no confirmadas.
    During: reintenta cada referencia elegible y respeta el tope por episodio.
    After: no crea una segunda fila para la misma referencia.
    """
    rows = _read_lines(_ops_path(ops_dir, "delivery_inbox.jsonl"))
    state = _listen_retry_state(ops_dir)
    refs = state.get("refs") if isinstance(state.get("refs"), dict) else {}
    for row in rows:
        ref = str(row.get("ref", ""))
        if row.get("source") != "telegram" or not ref or row.get("confirmed"):
            continue
        current = refs.get(ref) if isinstance(refs.get(ref), dict) else {}
        if int(current.get("attempts", 0) or 0) >= LISTEN_RETRY_LIMIT:
            continue
        if float(current.get("next_retry_at", 0) or 0) > _now():
            continue
        delivered = _wake_delivery_row(ops_dir, row)
        _record_listen_retry(ops_dir, ref, delivered)


def _wake_summary(row):
    """Resumen inequívoco de una fila del buzón para el wake de T3.

    Before: ``row`` puede ser una nota C-9 libre o una respuesta a botones C-8/C-10;
        el texto crudo (``texto``/``motivo``) es, para un callback, la pregunta del
        bot, no lo que el usuario eligió.
    During: si la fila trae ``resuelta_opcion`` antepone qué opción eligió el
        usuario (``si``/``no`` con su ``question_id`` en orden_autoridad; el número
        de opción con su ``question_id`` en cualquier otra pregunta C-8) al texto
        original, sin tocar lo que ya se escribió en ``ORDERS_NAME``.
    After: devuelve el texto que ``t3_delivery.wake`` persistirá como motivo.
    """
    base = str(row.get("texto") or row.get("motivo") or "")
    opcion = row.get("resuelta_opcion")
    if opcion is None:
        return base
    question_id = row.get("question_id")
    if row.get("tipo") == "orden_autoridad":
        elegido = "si" if opcion == 1 else "no"
        return f"respuesta orden_autoridad={elegido} question_id={question_id}: {base}"
    return f"respuesta pregunta opcion={opcion} question_id={question_id}: {base}"


def _wake_listen_update(ops_dir, update_id):
    """Before: el update ya fue persistido en el buzón Telegram.
    During: relee la fila durable, carga ``t3_delivery`` y despierta por su ref.
    After: devuelve ``True`` si la entrega confirmada fue aceptada.
    """
    if not LISTEN_TASK_MODE:
        return True
    rows = _read_lines(_ops_path(ops_dir, MAILBOX_NAME))
    row = next(
        (item for item in reversed(rows) if item.get("update_id") == update_id), None
    )
    if row is None:
        return False
    delivered = _wake_delivery_row(
        ops_dir,
        {
            "ref": str(row.get("delivery_id") or f"telegram:{update_id}"),
            "texto": _wake_summary(row),
        },
    )
    _record_listen_retry(
        ops_dir, str(row.get("delivery_id") or f"telegram:{update_id}"), delivered
    )
    return delivered


def _watchdog_alarm_if_stale(ops_dir):  # noqa: C901
    """Before: ops_dir puede contener ``watchdog_state.json`` del detector.
    During: comprueba la fórmula de dos periodos y pide una alarma confirmada.
    After: devuelve true si no hay alarma pendiente o el envío fue confirmado.
    """
    watchdog_path = _ops_path(ops_dir, "watchdog_state.json")
    alert_path = _ops_path(ops_dir, "listen_watchdog_alert.json")
    alert_state = _read_json(alert_path, {})
    if not isinstance(alert_state, dict):
        alert_state = {}
    started_at = float(alert_state.get("started_at", 0) or 0)
    if not started_at:
        started_at = _now()
        alert_state["started_at"] = started_at
        _atomic_write(alert_path, alert_state)
    if not watchdog_path.exists():
        stale = _now() - started_at > 2 * 10 * 60
    else:
        state = _read_json(watchdog_path, {})
        if not state.get("ts_vigilancia"):
            stale = _now() - started_at > 2 * 10 * 60
        else:
            try:
                stale = _now() - float(state.get("ts_vigilancia", 0)) > 2 * 10 * 60
            except (TypeError, ValueError):
                stale = True
    refs = alert_state.get("refs") if isinstance(alert_state.get("refs"), dict) else {}
    episode = refs.get("watchdog") if isinstance(refs.get("watchdog"), dict) else {}
    if not stale:
        refs.pop("watchdog", None)
        alert_state["refs"] = refs
        _atomic_write(alert_path, alert_state)
        return True
    if episode.get("alerted") is True:
        return True
    if float(episode.get("next_retry_at", 0) or 0) > _now():
        return True
    attempts = int(episode.get("attempts", 0) or 0)
    if attempts < LISTEN_RETRY_LIMIT:
        try:
            result = ca.notify_telegram("vigilancia del vuelo no responde")
            ok = isinstance(result, dict) and result.get("ok") is True
        except Exception:
            ok = False
        refs["watchdog"] = {
            "attempts": attempts + 1,
            "alerted": ok,
            "next_retry_at": 0 if ok else _now() + LISTEN_RETRY_DELAY_S,
        }
        alert_state["refs"] = refs
        _atomic_write(alert_path, alert_state)
    return True


def _now():
    """Devuelve la hora inyectable del proceso."""
    return time.time()


def _ops_path(ops_dir, name):
    """Deriva una ruta de estado bajo el ops-dir validado."""
    return Path(ops_dir).resolve() / name


def _atomic_write(path, value):
    """Escribe JSON mediante temporal y reemplazo atómico.

    Before: ``path`` está bajo un ops-dir y ``value`` es serializable.
    During: materializa un temporal con pid y ejecuta ``os.replace``.
    After: el destino contiene un JSON completo o no se modifica ante un fallo.
    """
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _read_json(path, default):
    """Lee un JSON tolerando ausencia y corrupción como valor por defecto."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return default


def lease_path(ops_dir):
    """Devuelve la ruta de la lease exclusiva del poller.

    Before: ``ops_dir`` identifica el directorio de estado del vuelo.
    During: combina el directorio con el nombre fijo de la lease.
    After: devuelve una ruta absoluta sin crear ni modificar ficheros.
    """
    return _ops_path(ops_dir, LEASE_NAME)


def _pid_alive(pid):
    """Pregunta si un pid vive, sin mandarle ninguna señal en Windows.

    Before: ``pid`` viene de un fichero y puede no ser un número.
    During: reutiliza ``p7_common._pid_alive``; en Windows ``os.kill(pid, 0)`` manda
        Ctrl+C o termina el proceso (WOT-2026-248p).
    After: ``False`` si no es un pid o ha muerto; ante la duda, vivo.
    """
    try:
        pid = int(pid)
    except (OverflowError, ValueError, TypeError):
        return False
    return pid == os.getpid() or p7_common._pid_alive(pid)


def _lease_bytes(path):
    """Lee los bytes actuales de una lease sin convertir un fallo en cambio.

    Before: ``path`` identifica la lease compartida que se va a comparar.
    During: lee los bytes una vez y transforma cualquier ``OSError`` en ``None``.
    After: devuelve los bytes observados o ``None`` si no pudo observarlos.
    """
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _lease_data(raw):
    """Decodifica una instantanea de lease, devolviendo un objeto seguro.

    Before: ``raw`` es la instantanea de bytes obtenida de la lease o ``None``.
    During: decodifica JSON con BOM y absorbe datos invalidos o recursivos.
    After: devuelve los datos de la lease o ``{}`` si no son utilizables.
    """
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _lease_expires(data):
    """Convierte el plazo sin impedir que el pid decida la lease.

    Before: ``data`` contiene el JSON de una lease y su plazo puede ser ilegible.
    During: convierte el plazo a ``float`` y usa infinito si no se puede convertir.
    After: devuelve un plazo numerico, sin tratar un dato ilegible como caducado.
    """
    try:
        return float(data.get("expires_epoch", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return float("inf")


def _acquire_lease(ops_dir):
    """Toma la lease o devuelve ``None`` si otro poller sigue vivo.

    Before: ``ops_dir`` es un directorio existente y compartido por el vuelo.
    During: primero comprueba la caducidad, consulta el pid solo si sigue vigente;
        con un plazo ilegible decide el pid, relee y no borra si ha cambiado;
        el plazo cuenta desde que se crea.
    After: devuelve el path tomado; ``None`` significa que no se debe llamar a ``getUpdates``.
    """
    path = lease_path(ops_dir)
    for _attempt in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raw = _lease_bytes(path)
            current = _lease_data(raw)
            expires = _lease_expires(current)
            live = expires > _now() and _pid_alive(current.get("pid"))
            if live:
                return None
            if _lease_bytes(path) == raw:
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        except OSError:
            return None
        try:
            payload = {
                "pid": os.getpid(),
                "expires_epoch": _now() + LEASE_TTL_S,
            }
            os.write(fd, json.dumps(payload).encode("utf-8"))
        finally:
            os.close(fd)
        return path
    return None


def _release_lease(path):
    """Libera solo la lease creada por este proceso."""
    data = _read_json(path, {})
    if data.get("pid") == os.getpid():
        with contextlib.suppress(OSError):
            Path(path).unlink()


def _heartbeat(ops_dir):
    """Incrementa el heartbeat durable del poller en cada ciclo."""
    path = _ops_path(ops_dir, HEARTBEAT_NAME)
    old = _read_json(path, {})
    try:
        cycle = int(old.get("cycle", 0)) + 1
    except (TypeError, ValueError):
        cycle = 1
    stamp = _now()
    _atomic_write(
        path, {"pid": os.getpid(), "cycle": cycle, "ts": stamp, "updated_at": stamp}
    )


def _offset(ops_dir):
    """Lee el siguiente offset sin aceptar valores negativos."""
    data = _read_json(_ops_path(ops_dir, OFFSET_NAME), {})
    try:
        return max(0, int(data.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


def _save_offset(ops_dir, offset):
    """Persiste el siguiente offset de Telegram."""
    _atomic_write(_ops_path(ops_dir, OFFSET_NAME), {"offset": int(offset)})


def chat_hash(chat_id):
    """Hashea un chat id para que pueda persistirse sin reversibilidad.

    Before: ``chat_id`` es el valor recibido del transporte.
    During: delega en la función de hash/redacción versionada del emisor.
    After: devuelve el digest persistible y no conserva el id en claro.
    """
    return ca._telegram_hash(str(chat_id))


def _config():
    """Carga configuración Telegram desde el marker ya configurado."""
    return ca._load_telegram_config()


def _api_call(method, payload, config=None):
    """Ejecuta una operación Bot API por la costura de transporte o HTTPS.

    Before: ``method`` y ``payload`` no contienen token; ``config`` puede estar normalizada.
    During: usa el transporte de pruebas, el lote de updates o urllib HTTPS con timeout.
    After: devuelve el JSON del Bot API; errores de transporte se convierten en ``RuntimeError``.
    """
    if method == "getUpdates" and GET_UPDATES is not None:
        result = list(GET_UPDATES)
        if isinstance(GET_UPDATES, list):
            GET_UPDATES.clear()
        return {"ok": True, "result": result}
    if API_TRANSPORT is not None:
        try:
            result = API_TRANSPORT(method, payload)
        except TypeError:
            result = API_TRANSPORT(method=method, payload=payload)
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}
    config = config or _config()
    url = (
        "https://api.telegram.org/bot"
        + urllib.parse.quote(config["token"], safe=":_-")
        + "/"
        + method
    )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - esquema HTTPS fijado arriba
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=ca.TELEGRAM_TIMEOUT_S) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        raise RuntimeError("fallo de transporte Telegram") from exc


def _chat_ids(config):
    """Normaliza la allowlist visible a ids de texto."""
    return {str(value) for value in config.get("chat_ids", [])}


def _allowed(update, config):
    """Aplica allowlist de remitente/chat y chat privado."""
    item = update.get("callback_query") or update.get("message") or {}
    sender = item.get("from") or {}
    chat = (item.get("message") or item).get("chat") or {}
    ids = _chat_ids(config)
    return (
        str(sender.get("id")) in ids
        and str(chat.get("id")) in ids
        and chat.get("type") == "private"
    )


def _message(update):
    """Extrae mensaje, callback y texto en una forma común."""
    callback = update.get("callback_query")
    if callback:
        message = callback.get("message") or {}
        return message, callback.get("data", ""), callback
    return (
        update.get("message") or {},
        (update.get("message") or {}).get("text", ""),
        None,
    )


def _stale(message):
    """Indica si un mensaje supera la ventana de 24 horas."""
    try:
        return _now() - float(message.get("date", _now())) > MAX_AGE_S
    except (TypeError, ValueError):
        return True


def _load_sources():
    """Lee roster y registry declarados por el entorno, sin inventar identidad."""

    def one(name, fallback):
        value = os.environ.get(name)
        return _read_json(value, fallback) if value else fallback

    return one("FLIGHT_ROSTER_PATH", {"active_roles": {}}), one(
        "SESSION_REGISTRY_PATH", {"sessions": []}
    )


def _identity_rows(roster, registry):
    """Normaliza roster y registry conservando la cadena de relevo."""
    rows = []
    for key, value in (
        (roster.get("active_roles") or {}).items() if isinstance(roster, dict) else ()
    ):
        if not isinstance(value, dict):
            continue
        rows.append(
            {
                "role_key": key,
                "thread_id": value.get("threadId") or value.get("thread_id", ""),
                "code": value.get("session_code") or value.get("code", ""),
                "role": value.get("role") or key,
                "status": value.get("status", "ACTIVA"),
                "supersedes": value.get("supersedes"),
            }
        )
    for value in registry.get("sessions", []) if isinstance(registry, dict) else ():
        if not isinstance(value, dict):
            continue
        status = str(value.get("status", ""))
        rows.append(
            {
                "role_key": value.get("role", ""),
                "thread_id": value.get("threadId") or value.get("thread_id", ""),
                "code": value.get("session_code") or value.get("code", ""),
                "role": value.get("role", ""),
                "status": status,
                "supersedes": value.get("supersedes"),
            }
        )
    return rows


def _active_rows(roster, registry):
    """Devuelve sesiones activas sin aceptar estados superseded."""
    return [
        row
        for row in _identity_rows(roster, registry)
        if re.match(r"^ACTIVA(?:\s|$)", str(row.get("status", "")), re.IGNORECASE)
    ]


def _same_role_prefix(left, right):
    """Comprueba que un relevo conserva el prefijo CO/IM/TR."""
    left_prefix = re.match(r"^(CO|IM|TR)-", str(left or ""), re.IGNORECASE)
    right_prefix = re.match(r"^(CO|IM|TR)-", str(right or ""), re.IGNORECASE)
    return bool(
        left_prefix
        and right_prefix
        and left_prefix.group(1).upper() == right_prefix.group(1).upper()
    )


def _resolve_relay(seed, rows):
    """Sigue una cadena de ``supersedes`` hasta su cabeza activa o devuelve None."""
    current = seed
    seen = set()
    for _ in range(50):
        identity = (current.get("code"), current.get("thread_id"))
        if identity in seen:
            return None
        seen.add(identity)
        successors = [
            row
            for row in rows
            if row is not current
            and row.get("supersedes") in {current.get("code"), current.get("thread_id")}
        ]
        if len(successors) != 1:
            return current if _active_rows({}, {"sessions": [current]}) else None
        successor = successors[0]
        if not _same_role_prefix(current.get("code"), successor.get("code")):
            return None
        current = successor
    return None


def _normalize(text):
    """Normaliza tildes y case para detectar prefijos de rol."""
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", str(text))
        if not unicodedata.combining(char)
    ).lower()


def resolve_destination(text, reply_message_id, sent_rows, roster, registry):
    """Resuelve C-9 de forma pura contra identidad y recibos de fixture.

    Before: ``text`` es texto del usuario, ``sent_rows`` contiene recibos previos y las fuentes
        de identidad tienen forma de roster/registry del vuelo.
    During: prioriza reply, después prefijo de rol y por último la coordinadora activa.
    After: devuelve ``code``, ``thread_id``, ``role`` y el texto sin prefijo reconocido.
    """
    rows = _active_rows(roster, registry)
    all_rows = _identity_rows(roster, registry)
    coordinator = next(
        (
            row
            for row in rows
            if row["role_key"] in {"orquestador", "coordinadora"}
            or _normalize(row["role"]) == "coordinadora"
        ),
        None,
    )
    chosen = None
    clean_text = str(text or "")
    if reply_message_id is not None:
        previous = next(
            (
                row
                for row in sent_rows
                if str(row.get("message_id")) == str(reply_message_id)
            ),
            None,
        )
        if previous:
            seed = next(
                (
                    row
                    for row in all_rows
                    if row["thread_id"] == previous.get("thread_id")
                    or row["code"] == previous.get("code")
                ),
                None,
            )
            chosen = _resolve_relay(seed, all_rows) if seed else None
    match = re.match(r"^@?([^\s:]+):?\s*(.*)$", clean_text)
    if chosen is None and match:
        alias = ROLE_ALIASES.get(_normalize(match.group(1)))
        if alias:
            chosen = next(
                (
                    row
                    for row in rows
                    if _normalize(row["role"]) == alias
                    or row["role_key"]
                    == ("orquestador" if alias == "coordinadora" else "supervisor")
                ),
                None,
            )
            clean_text = match.group(2)
    if chosen is None and clean_text.startswith("@"):
        code = clean_text.split(maxsplit=1)[0][1:].rstrip(":")
        chosen = next((row for row in rows if row["code"] == code), None)
        if chosen is None:
            return {
                "code": "",
                "thread_id": "",
                "role": "",
                "text": clean_text,
                "unknown_code": True,
            }
    chosen = (
        chosen or coordinator or {"code": "", "thread_id": "", "role": "coordinadora"}
    )
    return {
        "code": chosen.get("code", ""),
        "thread_id": chosen.get("thread_id", ""),
        "role": chosen.get("role", ""),
        "text": clean_text,
        "unknown_code": False,
    }


def build_mailbox_row(update_id, message, destination):
    """Construye una fila C-9 sin guardar ids de chat en claro.

    Before: ``message`` proviene de un update privado autorizado y ``destination`` ya fue
        resuelto contra el roster.
    During: copia el texto limitado, hashes de identidad y metadatos de origen Telegram.
    After: devuelve una fila en estado ``recibida`` sin abrir ninguna autoridad.
    """
    chat = (message.get("chat") or {}).get("id")
    sender = (message.get("from") or {}).get("id")
    return {
        "update_id": int(update_id),
        "delivery_id": f"telegram:{update_id}",
        "chat_sha": chat_hash(chat),
        "from_sha": chat_hash(sender),
        "message_id": message.get("message_id"),
        "reply_to_message_id": (message.get("reply_to_message") or {}).get(
            "message_id"
        ),
        "texto": str(message.get("text") or message.get("caption") or "")[:4096],
        "destino": destination,
        "creationSource": "telegram",
        "canal": "telegram",
        "createdBy": "telegram-inbox",
        "estado": "recibida",
        "intentos": 0,
    }


def classify_authority(row, text):
    """Marca notas con frases versionadas de autoridad y decide si hay advertencia.

    Before: ``row`` es una fila de buzón y ``text`` el contenido libre recibido.
    During: usa los patrones importados desde ``comms_alert`` sin copiarlos.
    After: devuelve una copia segura y ``True`` solo cuando debe enviarse advertencia con sonido.
    """
    marked = dict(row)
    if any(pattern.search(str(text or "")) for pattern in ca.AUTHORITY_PHRASE_PATTERNS):
        marked["rechazado_autoridad"] = True
        return marked, True
    return marked, False


def _read_lines(path):
    """Lee JSONL válido conservando orden."""
    try:
        return [
            json.loads(line)
            for line in Path(path).read_text(encoding="utf-8-sig").splitlines()
            if line.strip()
        ]
    except (OSError, ValueError, RecursionError):
        return []


def _write_lines(path, rows):
    """Persiste JSONL atómicamente."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def load_questions(ops_dir):
    """Lee preguntas y presenta ``respondida`` legacy como ``answered``.

    Before: ``ops_dir`` contiene, o puede no contener, el registro de preguntas.
    During: lee el JSON y adapta solo la vista en memoria del formato legacy.
    After: devuelve un mapping seguro sin escribir ni cambiar el registro original.
    """
    data = _read_json(_ops_path(ops_dir, QUESTIONS_NAME), {})
    if not isinstance(data, dict):
        return {}
    normalized = {}
    for key, value in data.items():
        row = dict(value) if isinstance(value, dict) else {}
        if row.get("estado") == "respondida":
            row.setdefault("resuelta_canal", row.get("canal_respuesta"))
            row.setdefault("resuelta_opcion", row.get("respuesta"))
            row.setdefault("resuelta_utc", row.get("respuesta_ts"))
            row["estado"] = "answered"
        normalized[key] = row
    return normalized


def write_question(ops_dir, question_id, question):
    """Escribe una pregunta de fixture usando la frontera atómica del módulo.

    Before: ``question_id`` y ``question`` son datos serializables del fixture.
    During: fusiona el registro existente y reemplaza el JSON con una escritura atómica.
    After: la entrada queda disponible para el siguiente ciclo del poller.
    """
    data = _read_json(_ops_path(ops_dir, QUESTIONS_NAME), {})
    if not isinstance(data, dict):
        data = {}
    data[str(question_id)] = question
    _atomic_write(_ops_path(ops_dir, QUESTIONS_NAME), data)


def build_order_row(question_id, callback, text):
    """Construye el registro de autoridad con hashes de identidad.

    Before: ``callback`` es un callback autorizado y ``text`` es la orden persistida.
    During: copia metadatos Telegram y hashea el remitente.
    After: devuelve una fila de origen Telegram sin id de usuario en claro.
    """
    sender = callback.get("from") or {}
    message = callback.get("message") or {}
    return {
        "question_id": str(question_id),
        "texto": str(text),
        "update_id": None,
        "message_id": message.get("message_id"),
        "callback_query_id": callback.get("id"),
        "from_sha": chat_hash(sender.get("id")),
        "fecha_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_now())),
        "creationSource": "telegram",
        "createdBy": "telegram-inbox",
        "canal": "telegram",
    }


def _append_row(path, row):
    """Añade una fila JSONL con dedupe por ``delivery_id`` o ``question_id``."""
    rows = _read_lines(path)
    key = row.get("delivery_id") or row.get("question_id")
    if key and any(
        (item.get("delivery_id") or item.get("question_id")) == key for item in rows
    ):
        return False
    rows.append(row)
    _write_lines(path, rows)
    return True


def _sent_rows(ops_dir):
    """Lee el mapa de mensajes emitidos por comms_alert."""
    return _read_lines(_ops_path(ops_dir, ca.TELEGRAM_SENT_NAME))


def _chat_id_for_hash(config, digest):
    """Re-deriva un chat id solo de la allowlist activa."""
    return next(
        (
            str(value)
            for value in config.get("chat_ids", [])
            if chat_hash(value) == digest
        ),
        None,
    )


def send_message(ops_dir, text, *, disable_notification=True, chat_id=None):
    """Envía un mensaje propio con acuse silencioso por defecto.

    Before: ``ops_dir`` está configurado y ``text`` ya está redactado.
    During: envía a un chat específico o a la allowlist, fijando el sonido solicitado.
    After: devuelve ``True`` únicamente si todos los envíos aceptados responden OK.
    """
    ca.configure(str(ops_dir))
    config = _config()
    targets = (
        [str(chat_id)]
        if chat_id is not None
        else [str(value) for value in config.get("chat_ids", [])]
    )
    if not targets:
        return False
    ok = True
    for target in targets:
        result = _api_call(
            "sendMessage",
            {
                "chat_id": target,
                "text": ca.redact_telegram(text),
                "disable_notification": bool(disable_notification),
            },
            config,
        )
        ok = ok and result.get("ok") is True
    return ok


def _answer_callback(ops_dir, callback_id, text):
    """Responde un callback sin notificación push."""
    try:
        result = _api_call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text[:200], "show_alert": False},
        )
        return result.get("ok") is True
    except RuntimeError:
        return False


def _mailbox_row_for(update_id, message, destination, text=None):
    """Construye fila y aplica marca de autoridad al texto libre."""
    row = build_mailbox_row(update_id, message, destination)
    if text is not None:
        row["texto"] = text[:4096]
    return classify_authority(row, row["texto"])[0]


def _question_transition(  # noqa: C901 - transiciones C-8/C-10 bajo un único lock
    ops_dir, question_id, callback, option, update_id, config=None
):
    """Procesa callback C-8/C-10 bajo el lock fail-closed del emisor."""
    ca.configure(str(ops_dir))
    with ca._Lock(ca.LOCK) as lock:
        if not lock.held:
            return "retry"
        raw = _read_json(_ops_path(ops_dir, QUESTIONS_NAME), {})
        questions = raw if isinstance(raw, dict) else {}
        question = questions.get(question_id)
        if not isinstance(question, dict):
            return "c10-id-no-emitido"
        state = question.get("estado", "")
        legacy_answered = state == "respondida"
        callback_date = (callback.get("message") or {}).get("date")
        created_epoch = question.get("created_epoch")
        try:
            if (
                callback_date is not None
                and created_epoch is not None
                and float(callback_date) < float(created_epoch)
            ):
                return "c10-callback-anterior"
        except (TypeError, ValueError, OverflowError):
            return "c10-callback-malformado"
        expires = question.get("expires_epoch")
        if state == "pending" and expires is not None and _now() >= float(expires):
            question["estado"] = "expired"
            questions[question_id] = question
            ca._write_json_atomic(_ops_path(ops_dir, QUESTIONS_NAME), questions)
            return "c10-caducada"
        if state not in {"pending"}:
            old = question.get("resuelta_opcion", question.get("respuesta"))
            if legacy_answered:
                return "legacy-late"
            if old is not None and int(old) == option:
                return "same-answer"
            return "late-different" if old is not None else "respuesta_tardia"
        if question.get("tipo") == "orden_autoridad":
            if config is not None and not config.get("c10_enabled", True):
                return "c10-deshabilitada"
            if option not in {0, 1}:
                return "c10-callback-malformado"
            orders = _read_lines(_ops_path(ops_dir, ORDERS_NAME))
            if any(str(row.get("question_id")) == question_id for row in orders):
                return "c10-ya-usada"
            if option == 1:
                callback_copy = dict(callback)
                callback_copy["id"] = callback.get("id")
                order = build_order_row(
                    question_id, callback, question.get("orden", "")
                )
                order.update(
                    {
                        "alcance": question.get("alcance", ""),
                        "regla": question.get("regla", ""),
                        "no_incluye": question.get("no_incluye", ""),
                        "update_id": update_id,
                        "cita": f"telegram:#{question_id}",
                    }
                )
                _append_row(_ops_path(ops_dir, ORDERS_NAME), order)
                question["estado"] = "answered"
            else:
                question["estado"] = "cancelled"
            question.update(
                {
                    "resuelta_canal": "telegram",
                    "resuelta_id": {
                        "update_id": update_id,
                        "callback_query_id": callback.get("id"),
                    },
                    "resuelta_opcion": option,
                    "resuelta_utc": _now(),
                }
            )
            questions[question_id] = question
            ca._write_json_atomic(_ops_path(ops_dir, QUESTIONS_NAME), questions)
            return "accepted"
        question.update(
            {
                "estado": "answered",
                "resuelta_canal": "telegram",
                "resuelta_id": {
                    "update_id": update_id,
                    "callback_query_id": callback.get("id"),
                },
                "resuelta_opcion": option,
                "resuelta_utc": _now(),
            }
        )
        questions[question_id] = question
        ca._write_json_atomic(_ops_path(ops_dir, QUESTIONS_NAME), questions)
        return "accepted-c8"


def _process_callback(ops_dir, update_id, callback, config):  # noqa: C901
    """Procesa un callback autorizado y devuelve ``True`` si el offset puede avanzar."""
    data = str(callback.get("data", ""))
    match = CALLBACK_RE.fullmatch(data)
    if not match:
        row = build_mailbox_row(
            update_id,
            callback.get("message", {}),
            {"code": "", "thread_id": "", "role": "", "text": ""},
        )
        _append_row(
            _ops_path(ops_dir, MAILBOX_NAME),
            {**row, "estado": "rechazada", "motivo": "c10-callback-malformado"},
        )
        _answer_callback(ops_dir, callback.get("id", ""), "c10-callback-malformado")
        return True
    question_id = match.group(1)
    try:
        option = int(match.group(2))
    except ValueError:
        return True
    if option < 0:
        row = build_mailbox_row(
            update_id,
            callback.get("message", {}),
            {"code": "", "thread_id": "", "role": "", "text": ""},
        )
        _append_row(
            _ops_path(ops_dir, MAILBOX_NAME),
            {**row, "estado": "rechazada", "motivo": "c10-callback-malformado"},
        )
        _answer_callback(ops_dir, callback.get("id", ""), "c10-callback-malformado")
        return True
    result = _question_transition(
        ops_dir, question_id, callback, option, update_id, config
    )
    if result == "retry":
        return False
    if result == "accepted":
        _answer_callback(ops_dir, callback.get("id", ""), "Recibido")
        destination = resolve_destination(
            "", None, _sent_rows(ops_dir), *_load_sources()
        )
        row = build_mailbox_row(update_id, callback.get("message", {}), destination)
        row["resuelta_opcion"] = option
        row["tipo"] = "orden_autoridad"
        row["question_id"] = question_id
        row["estado"] = "entregada"
        _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
    elif result == "accepted-c8":
        _answer_callback(ops_dir, callback.get("id", ""), "Recibido")
        message, _data, _ = ({"message": callback.get("message", {})}, "", None)
        destination = resolve_destination(
            "", None, _sent_rows(ops_dir), *_load_sources()
        )
        row = build_mailbox_row(update_id, message["message"], destination)
        row["resuelta_opcion"] = option
        row["question_id"] = question_id
        _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
    elif result == "late-different":
        destination = resolve_destination(
            "", None, _sent_rows(ops_dir), *_load_sources()
        )
        row = build_mailbox_row(update_id, callback.get("message", {}), destination)
        row.update(
            {
                "respuesta_tardia_distinta": True,
                "abrir_consulta_nueva": True,
                "resuelta_opcion_tardia": option,
            }
        )
        _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
        _answer_callback(ops_dir, callback.get("id", ""), "respuesta_tardia_distinta")
    elif result == "legacy-late":
        destination = resolve_destination(
            "", None, _sent_rows(ops_dir), *_load_sources()
        )
        row = build_mailbox_row(update_id, callback.get("message", {}), destination)
        row.update({"respuesta_tardia": True, "resuelta_opcion_tardia": option})
        _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
        _answer_callback(ops_dir, callback.get("id", ""), "respuesta_tardia")
    elif result == "same-answer":
        row = build_mailbox_row(
            update_id,
            callback.get("message", {}),
            {"code": "", "thread_id": "", "role": "", "text": ""},
        )
        _append_row(
            _ops_path(ops_dir, MAILBOX_NAME),
            {**row, "estado": "rechazada", "motivo": "c10-ya-usada"},
        )
        _answer_callback(ops_dir, callback.get("id", ""), "c10-ya-usada")
    elif result == 0:
        _answer_callback(ops_dir, callback.get("id", ""), "ya resuelta")
    else:
        row = build_mailbox_row(
            update_id,
            callback.get("message", {}),
            {"code": "", "thread_id": "", "role": "", "text": ""},
        )
        _append_row(
            _ops_path(ops_dir, MAILBOX_NAME),
            {**row, "estado": "rechazada", "motivo": result},
        )
        _answer_callback(ops_dir, callback.get("id", ""), result)
    return True


def _process_message(ops_dir, update_id, message, config):
    """Persiste una nota C-9 antes del acuse."""
    roster, registry = _load_sources()
    reply = (message.get("reply_to_message") or {}).get("message_id")
    text = str(message.get("text") or message.get("caption") or "")
    normalized = _normalize(text).strip()
    pending = load_questions(ops_dir)
    chat_digest = chat_hash((message.get("chat") or {}).get("id"))
    pending_authority = next(
        (
            question
            for question in pending.values()
            if question.get("tipo") == "orden_autoridad"
            and question.get("estado") == "pending"
            and any(
                item.get("chat_sha") == chat_digest
                for item in question.get("mensajes", []) or []
            )
        ),
        None,
    )
    text_attempt = (
        normalized in AFFIRMATIVE
        or normalized.startswith("confirmo")
        or "#q" in normalized
        or reply is not None
    )
    if pending_authority is not None and text_attempt:
        destination = resolve_destination(
            text, reply, _sent_rows(ops_dir), roster, registry
        )
        row = _mailbox_row_for(update_id, message, destination, text)
        row.update(
            {"estado": "entregada", "c10_rechazada": True, "motivo": "c10-texto-libre"}
        )
        _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
        send_message(ops_dir, "c10-texto-libre", disable_notification=False)
        return True
    destination = resolve_destination(
        text, reply, _sent_rows(ops_dir), roster, registry
    )
    row = _mailbox_row_for(update_id, message, destination, text)
    if destination.get("unknown_code"):
        _append_row(
            _ops_path(ops_dir, MAILBOX_NAME),
            {**row, "estado": "rechazada", "motivo": "codigo-desconocido"},
        )
        send_message(
            ops_dir, "codigo de sesion desconocido", disable_notification=False
        )
        return True
    inserted = _append_row(_ops_path(ops_dir, MAILBOX_NAME), row)
    if inserted:
        send_message(
            ops_dir,
            f"Recibido, para {destination.get('code', '')}",
            disable_notification=True,
        )
        if row.get("rechazado_autoridad"):
            send_message(
                ops_dir,
                "La parte de push o GO solo vale en T3",
                disable_notification=False,
            )
    return True


def _updates(config, ops_dir):
    """Obtiene una página de updates desde el transporte."""
    result = _api_call(
        "getUpdates",
        {
            "offset": _offset(ops_dir),
            "timeout": 0,
            "allowed_updates": ["message", "callback_query"],
        },
        config,
    )
    if not result.get("ok"):
        raise RuntimeError("getUpdates no disponible")
    return result.get("result") if isinstance(result.get("result"), list) else []


def run_once(ops_dir):  # noqa: C901
    """Ejecuta un ciclo productivo con lease, buzón, offset y heartbeat.

    Before: ``ops_dir`` existe y el canal está activado; los transportes pueden ser inyectados.
    During: configura comms_alert, toma la lease, filtra updates y avanza el offset tras persistir.
    After: devuelve 0 en ciclo sano, 75 por lease viva y 2 ante fallo de transporte o escritura.
    """
    ops_dir = ca.configure(str(ops_dir))
    try:
        config = _config()
    except Exception as exc:
        print(ca.redact_telegram(str(exc)), file=sys.stderr)
        return 2
    if ca.telegram_channel_status() != "ACTIVO":
        return 0
    if LISTEN_TASK_MODE and not _watchdog_alarm_if_stale(ops_dir):
        return 2
    lease = _acquire_lease(ops_dir)
    if lease is None:
        print("telegram-poller: lease viva", file=sys.stderr)
        return 75
    try:
        _heartbeat(ops_dir)
        _retry_t3_effects(ops_dir, config)
        if LISTEN_TASK_MODE:
            _retry_listen_wakes(ops_dir)
        updates = _updates(config, ops_dir)
        current = _offset(ops_dir)
        known = {
            row.get("update_id")
            for row in _read_lines(_ops_path(ops_dir, MAILBOX_NAME))
        }
        for update in sorted(updates, key=lambda item: int(item.get("update_id", 0))):
            update_id = int(update.get("update_id", 0))
            if update_id in known:
                current = max(current, update_id + 1)
                continue
            message, _text, callback = _message(update)
            if _stale(message) or not _allowed(update, config):
                current = max(current, update_id + 1)
                continue
            accepted = (
                _process_callback(ops_dir, update_id, callback, config)
                if callback
                else _process_message(ops_dir, update_id, message, config)
            )
            if not accepted:
                return 75
            _wake_listen_update(ops_dir, update_id)
            current = max(current, update_id + 1)
        _save_offset(ops_dir, current)
        return 0
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        print(ca.redact_telegram(str(exc)), file=sys.stderr)
        return 2
    finally:
        _release_lease(lease)


def whoami(ops_dir):
    """Imprime candidatos ``/start`` sin escribir offset, lease, buzón ni heartbeat.

    Before: el canal está configurado y el transporte es de lectura.
    During: obtiene una sola página y filtra chats privados autorizados.
    After: imprime ids de candidato y no modifica ningún artefacto operativo.
    """
    ca.configure(str(ops_dir))
    config = _config()
    updates = _updates(config, ops_dir)
    for update in updates:
        message, text, callback = _message(update)
        if callback or text != "/start" or not _allowed(update, config):
            continue
        print(
            f"from.id={message.get('from', {}).get('id')} chat.id={message.get('chat', {}).get('id')}"
        )
    if not updates:
        print("0 updates")
    return 0


def mark_delivered(ops_dir, delivery_id):
    """Marca una entrega recibida como entregada y repite el acuse solo una vez.

    Before: ``delivery_id`` puede identificar una fila recibida del buzón.
    During: cambia solo la primera transición pendiente y persiste el JSONL completo.
    After: devuelve 0 y no vuelve a enviar acuse en llamadas idempotentes.
    """
    ops_dir = Path(ops_dir)
    path = _ops_path(ops_dir, MAILBOX_NAME)
    rows = _read_lines(path)
    changed = False
    target = None
    for row in rows:
        if row.get("delivery_id") == delivery_id and row.get("estado") == "recibida":
            row["estado"] = "entregada"
            row["intentos"] = int(row.get("intentos", 0)) + 1
            target = row
            changed = True
    if changed:
        _write_lines(path, rows)
        send_message(
            ops_dir,
            f"Entregado a {target.get('destino', {}).get('code', '')} como nota; no es orden de autoridad",
            disable_notification=True,
        )
    return 0


def _edit_markup(ops_dir, question, config):
    """Retira botones de mensajes persistidos, derivando el chat desde su hash."""
    ok = True
    for message in question.get("mensajes", []) or []:
        chat_id = _chat_id_for_hash(config, message.get("chat_sha"))
        if chat_id is None:
            continue
        try:
            result = _api_call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message.get("message_id"),
                    "reply_markup": {"inline_keyboard": []},
                },
                config,
            )
        except (RuntimeError, OSError, TypeError, ValueError):
            result = {"ok": False}
        ok = ok and result.get("ok") is True
    return ok


def _save_effect_markers(ops_dir, question_id, **markers):
    """Guarda el progreso de los efectos cosmeticos bajo el lock compartido.

    Before: ``question_id`` identifica una entrada ya resuelta y ``markers`` solo contiene
        estados de botones o espejo.
    During: relee el registro, fusiona las marcas y escribe atomically con la primitiva del
        emisor; si el lock no se obtiene conserva el estado para el siguiente ciclo.
    After: devuelve ``True`` cuando la marca queda persistida y ``False`` en fallo cerrado.
    """
    with ca._Lock(ca.LOCK) as lock:
        if not lock.held:
            return False
        path = _ops_path(ops_dir, QUESTIONS_NAME)
        questions = _read_json(path, {})
        if not isinstance(questions, dict) or question_id not in questions:
            return False
        row = questions[question_id]
        if not isinstance(row, dict):
            return False
        row.update(markers)
        questions[question_id] = row
        ca._write_json_atomic(path, questions)
        return True


def _complete_t3_effects(ops_dir, question, config):
    """Completa o reintenta botones y espejo de un cierre ganado por T3.

    Before: ``question`` está en estado ``answered`` con ``resuelta_canal=t3``.
    During: edita botones pendientes y envía el espejo silencioso, marcando cada efecto solo
        después de que el transporte confirme éxito.
    After: deja marcas durables para que un ciclo posterior reintente únicamente lo pendiente.
    """
    qid = str(question.get("id", ""))
    messages = question.get("mensajes", []) or []
    buttons_done = question.get("botones_cerrados") in {True, "no_aplica"}
    if not buttons_done:
        buttons_done = _edit_markup(ops_dir, question, config)
        _save_effect_markers(
            ops_dir,
            qid,
            botones_cerrados=buttons_done if messages else "no_aplica",
        )
    if question.get("espejo_enviado") is not True:
        sent = send_message(
            ops_dir,
            f"#q{qid} respondida en T3: {question.get('resuelta_opcion')}",
            disable_notification=True,
        )
        if sent:
            _save_effect_markers(ops_dir, qid, espejo_enviado=True)


def _retry_t3_effects(ops_dir, config):
    """Reintenta efectos de cierres T3 incompletos sin reabrir preguntas.

    Before: el registro puede contener cierres T3 con marcas parciales.
    During: selecciona solo entradas ``answered`` de T3 que aún tienen un efecto pendiente.
    After: cada candidato queda completo o conserva una marca falsa para otro ciclo.
    """
    questions = load_questions(ops_dir)
    for row in questions.values():
        if (
            isinstance(row, dict)
            and row.get("estado") == "answered"
            and row.get("resuelta_canal") == "t3"
            and (
                row.get("botones_cerrados") not in {True, "no_aplica"}
                or row.get("espejo_enviado") is not True
            )
        ):
            _complete_t3_effects(ops_dir, row, config)


def close_by_t3(  # noqa: C901 - arbitraje y migración legacy bajo un único lock
    ops_dir, *, question_id=None, key=None, response_id=None, option=None
):
    """Hace ganar T3 a una pregunta pending y espeja el resultado de forma idempotente.

    Before: se aporta id o una clave única, ``response_id`` es UUID36 y ``option`` es entero.
    During: caduca antes de ganar, transiciona bajo lock y ejecuta edición/espejo con reintento.
    After: devuelve 0 en cierre/idempotencia, 2 en rechazo o 3 en respuesta tardía distinta.
    """
    if (
        not response_id
        or not UUID36_RE.fullmatch(str(response_id))
        or option not in {0, 1}
    ):
        return 2
    ops_dir = ca.configure(str(ops_dir))
    config = _config()
    retry_question = None
    with ca._Lock(ca.LOCK) as lock:
        if not lock.held:
            return 2
        raw = _read_json(_ops_path(ops_dir, QUESTIONS_NAME), {})
        questions = raw if isinstance(raw, dict) else {}
        for legacy_id, legacy_row in list(questions.items()):
            if (
                isinstance(legacy_row, dict)
                and legacy_row.get("estado") == "respondida"
            ):
                migrated = dict(legacy_row)
                migrated.update(
                    {
                        "estado": "answered",
                        "resuelta_canal": migrated.get("canal_respuesta"),
                        "resuelta_opcion": migrated.get("respuesta"),
                        "resuelta_utc": migrated.get("respuesta_ts"),
                    }
                )
                questions[legacy_id] = migrated
        candidates = [
            row
            for row in questions.values()
            if isinstance(row, dict)
            and (
                (question_id is None or row.get("id") == question_id)
                and (key is None or row.get("clave") == key)
            )
        ]
        pending = [row for row in candidates if row.get("estado") == "pending"]
        if len(pending) != 1:
            if (
                candidates
                and candidates[0].get("estado") == "answered"
                and candidates[0].get("resuelta_opcion") != option
            ):
                return 3
            if (
                candidates
                and candidates[0].get("estado") == "answered"
                and candidates[0].get("resuelta_opcion") == option
            ):
                if candidates[0].get("resuelta_canal") == "t3":
                    retry_question = dict(candidates[0])
                else:
                    return 0
            elif candidates and candidates[0].get("resuelta_canal") == "t3":
                return 0
            if retry_question is not None:
                pass
            else:
                return 2
        else:
            question = pending[0]
            if question.get("expires_epoch") is not None and _now() >= float(
                question["expires_epoch"]
            ):
                question["estado"] = "expired"
                ca._write_json_atomic(_ops_path(ops_dir, QUESTIONS_NAME), questions)
                return 2
            qid = str(question.get("id") or question_id)
            question.update(
                {
                    "estado": "answered",
                    "resuelta_canal": "t3",
                    "resuelta_id": response_id,
                    "resuelta_opcion": option,
                    "resuelta_utc": _now(),
                    "botones_cerrados": False,
                    "espejo_enviado": False,
                }
            )
            questions[qid] = question
            ca._write_json_atomic(_ops_path(ops_dir, QUESTIONS_NAME), questions)
            retry_question = dict(question)
    _complete_t3_effects(ops_dir, retry_question, config)
    return 0


def main(argv=None):  # noqa: C901 - CLI con modos mutuamente excluyentes
    """CLI del poller y del drenaje del buzón.

    Before: ``argv`` contiene un modo válido y, cuando aplica, un ops-dir existente.
    During: despacha lectura, consumo, entrega o cierre según el submodo solicitado.
    After: devuelve el código operativo sin imprimir secretos ni modificar otros repositorios.
    """
    parser = argparse.ArgumentParser(description="Poller Telegram del vuelo")
    parser.add_argument("--ops-dir")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--listen-task", action="store_true")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--whoami", action="store_true")
    parser.add_argument("--pendientes", action="store_true")
    parser.add_argument("--marcar-entregada")
    parser.add_argument("--cerrar-por-t3", action="store_true")
    parser.add_argument("--id")
    parser.add_argument("--clave")
    parser.add_argument("--respuesta-t3")
    parser.add_argument("--opcion", type=int)
    args = parser.parse_args(argv)
    if not any(
        (
            args.once,
            args.loop,
            args.listen_task,
            args.whoami,
            args.pendientes,
            args.marcar_entregada,
            args.cerrar_por_t3,
        )
    ):
        return 0
    if not args.ops_dir:
        parser.error("--ops-dir es obligatorio")
    if args.whoami:
        return whoami(args.ops_dir)
    if args.pendientes:
        roster, registry = _load_sources()
        for row in sorted(
            (
                row
                for row in _read_lines(_ops_path(args.ops_dir, MAILBOX_NAME))
                if row.get("estado") == "recibida"
            ),
            key=lambda item: item.get("update_id", 0),
        ):
            current = dict(row)
            if (
                current.get("creationSource") in {"web", "mobile"}
                or current.get("canal") != "telegram"
            ):
                current.update(
                    {
                        "estado": "rechazada",
                        "motivo": "fuente-no-telegram",
                    }
                )
                print(json.dumps(current, ensure_ascii=False))
                continue
            current["destino"] = resolve_destination(
                row.get("texto", ""),
                row.get("reply_to_message_id"),
                _sent_rows(args.ops_dir),
                roster,
                registry,
            )
            print(json.dumps(current, ensure_ascii=False))
        return 0
    if args.marcar_entregada:
        return mark_delivered(args.ops_dir, args.marcar_entregada)
    if args.cerrar_por_t3:
        return close_by_t3(
            args.ops_dir,
            question_id=args.id,
            key=args.clave,
            response_id=args.respuesta_t3,
            option=args.opcion,
        )
    if args.loop or args.listen_task:
        global LISTEN_TASK_MODE
        LISTEN_TASK_MODE = bool(args.listen_task)
        while True:
            result = run_once(args.ops_dir)
            if result not in {0, 75}:
                return result
            time.sleep(max(0.0, args.timeout))
    return run_once(args.ops_dir)


if __name__ == "__main__":
    raise SystemExit(main())
