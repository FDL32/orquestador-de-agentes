#!/usr/bin/env python3
"""Operaciones controladas sobre el registro de sesiones del vuelo.

Before: ``--registry`` apunta a un JSON legible con ``sessions`` como lista de
    diccionarios, y los subcomandos de escritura reciben ``--by`` y ``--reason``.
During: valida altas, asientos y notas en modo dry-run o, con ``--apply``, toma
    el lock del sistema, comprueba el roster dentro de la seccion critica,
    abre/normaliza el ledger, lee y muta, estampa ``actualizado``, escribe el
    ledger con flush pero sin fsync, rota backups y escribe el registry via temporal con fsync del fichero antes del replace,
    todo antes de liberar el lock. Ningun fsync cubre el directorio contenedor.
    Los locks usan ``msvcrt`` en
    Windows y ``fcntl`` en POSIX.
After: imprime un plan JSON o aplica una mutacion durable frente a un crash del
    proceso Python, pero no frente a un corte de energia durante ese intervalo.
    Los codigos son:
    0 = exito (incluido dry-run valido); 2 = entrada invalida o esquema roto;
    3 = gate operativo compartido por todo subcomando --apply;
    4 = conflicto de identidad; 5 = lock no disponible tras reintentos;
    6 = mutacion aplicada pero fallo un paso posterior al commit (cierre del ledger o liberacion del lock).
    Incluye el final del traspaso: soltar el marcador o el mutex del relevo con las filas ya escritas.
    7 = registro ocupado: no se pudo reemplazar tras reintentos; la fila quedo en el libro.

El snapshot de reconcile trae ``cuenta`` ya resuelta por quien lo genera (una
sesion con acceso MCP); registry_ops no hace esa resolucion, solo consume el
campo. La convencion externa es ``claudeAgent=brabander``,
``claudeAgent_alvarovans=alvarovans``, ``codex=plana`` y ``codex_e402540e=Gamsgo``.
``registry_changes.jsonl`` es el ledger propio de registry_ops (Alt2 de DD), distinto de
``roster_changes.jsonl`` del rotador: separar ambos evita acoplar operaciones
de identidad con el historial de rotacion. ``asiento`` y ``nota`` nunca tocan
``threadId``, ``started``, ``brief`` ni ``launched_by``; esa separacion de
responsabilidad entre alta/asiento/nota es deliberada.
"""

import argparse
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path


try:
    import msvcrt
except ImportError:
    msvcrt = None

try:
    import fcntl
except ImportError:
    fcntl = None


TR_THIRD_POST_CUTOFF = datetime.fromisoformat("2026-12-05T00:00:00+01:00")


def _requires_tr_escritor(started):
    """Before: started puede ser ISO aware, invalido o ausente.
    During: parsea el timestamp y compara la frontera inclusiva.
    After: devuelve si la alta TR debe incluir escritor.
    """
    if not isinstance(started, str) or not started.strip():
        return False
    try:
        parsed = datetime.fromisoformat(started.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed >= TR_THIRD_POST_CUTOFF


def _load_coordination_module():
    """Load runner coordination helpers without introducing an import cycle."""
    try:
        from scripts import run_pytest_safe

        return run_pytest_safe
    except (ImportError, ModuleNotFoundError):
        path = Path(__file__).resolve().parents[1] / "run_pytest_safe.py"
        project_root = Path(__file__).resolve().parents[2]
        if str(project_root) not in sys.path:
            sys.path.insert(0, str(project_root))
        spec = importlib.util.spec_from_file_location(
            "_registry_coordination_run_pytest_safe", path
        )
        if spec is None or spec.loader is None:
            raise ImportError("no se pudo cargar run_pytest_safe.py") from None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


_coordination = _load_coordination_module()


RC_OK = 0
RC_INVALID = 2
RC_ROSTER_GATE = 3
RC_CONFLICT = 4
RC_LOCK = 5
RC_LOCK_RELEASE = 6
RC_REPLACE_BUSY = 7
CUTOFF_DATE = "2026-11-10"  # espejo de check_cell_conformance.CUTOFF_DATE
# Entrada en vigor del recibo; no es espejo de ninguna otra fecha.
RECIBO_CUTOFF = "2027-01-10"
CANONICAL_ROLES = ("implantacion", "triaje", "orquestadora", "supervisora")
TICKET_RE = re.compile(r"(?:WOT|WT)-\d{4}-\d+[a-z]{0,2}", re.IGNORECASE)
PAUSE_TICKET_RE = re.compile(r"WOT-\d{4}-\d+[a-z]?")
BRIEF_TICKET_RE = re.compile(
    r"BRIEF_IM\d+_(?:(?:WOT|WT)-\d{4}-)?(\d+[a-z]{0,2})_", re.IGNORECASE
)
NON_CANONICAL_CLOSURE_PREFIXES = (
    "settled",
    "completed",
    "completada",
    "terminada",
)
_CELL_CHECKER = None
_ASSIGNMENT_RESOLVER = None
_PREFLIGHT_BRIEF = None
_ASIENTO_RELEVO = None
LOCK_ATTEMPTS = 20
LOCK_DELAY_S = 0.05
REPLACE_ATTEMPTS = 10
REPLACE_DELAY_S = 0.05
MUTABLE_FIELDS = (
    "status",
    "role",
    "slot",
    "supersedes",
    "reporta_a",
    "worktree",
    "generation",
    "lentes",
    "listo_at",
    "p28_closed_at",
    "j5_drained_at",
    "disparador_integracion",
    "disparador_cumplido_at",
)
EVIDENCIA_OCIOSO_FIELDS = (
    "listo_at",
    "p28_closed_at",
    "j5_drained_at",
    "disparador_integracion",
    "disparador_cumplido_at",
)
SNAPSHOT_FIELDS = ("threadId", "settled", "status", "updatedAt", "modelo", "cuenta")
RECONCILE_FIELDS = ("settled", "status", "updatedAt", "modelo", "cuenta")
T3_OVERLAY_FIELDS = {field: "t3_" + field for field in RECONCILE_FIELDS}


def _non_empty_motive(value):
    """Argparse converter enforcing the mandatory override motive."""
    if not value.strip():
        raise argparse.ArgumentTypeError("el motivo no puede estar vacio")
    return value


def _validate_ticket(value):
    """Validate the canonical ticket identifier carried by an IM registry row.

    Before: ``value`` is an optional CLI string from ``alta``.
    During: accept the canonical WOT/legacy-compatible ticket grammar without
        normalizing or consulting the backlog.
    After: return the stripped ticket or raise ``RegistryError`` before I/O.
    """
    if not isinstance(value, str) or not TICKET_RE.fullmatch(value.strip()):
        raise RegistryError("--ticket invalido: se espera WOT-YYYY-NNNx", RC_INVALID)
    return value.strip()


OPTIONAL_FIELDS = (
    "nota",
    "started_nota",
    "supersedes",
    "reporta_a",
    "brief",
    "ticket",
    "generation",
    "claim_expires_at",
    "launched_by",
    "worktree",
    "celda",
)


def _load_cell_checker():
    """Load the canonical cell checker from the neighboring script.

    Before: the checker script exists next to this module and can be loaded by
        its filesystem path.
    During: imports the checker once and caches the resulting module.
    After: returns the cached checker module or raises ``RuntimeError`` when it
        cannot be loaded.
    """
    global _CELL_CHECKER
    if _CELL_CHECKER is not None:
        return _CELL_CHECKER
    path = Path(__file__).resolve().with_name("check_cell_conformance.py")
    spec = importlib.util.spec_from_file_location("check_cell_conformance", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _CELL_CHECKER = module
    return module


def _load_assignment_resolver():
    """Carga el resolvedor productivo de asignaciones.

    Before: el modulo vecino contiene la declaracion y sus invariantes.
    During: importa ese modulo por ruta y conserva una unica instancia.
    After: devuelve el API de resolucion o eleva ``RuntimeError``.
    """
    global _ASSIGNMENT_RESOLVER
    if _ASSIGNMENT_RESOLVER is not None:
        return _ASSIGNMENT_RESOLVER
    path = Path(__file__).resolve().with_name("resolver_asignacion.py")
    spec = importlib.util.spec_from_file_location("resolver_asignacion", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _ASSIGNMENT_RESOLVER = module
    return module


def _load_preflight_brief():
    """Carga el validador de recibos solo cuando una alta lo necesita.

    Before: ``preflight_brief.py`` vive junto a este modulo y expone
        ``validar_recibo``.
    During: importa el archivo por ruta y conserva una unica instancia.
    After: devuelve el modulo cargado o eleva ``RuntimeError``.
    """
    global _PREFLIGHT_BRIEF
    if _PREFLIGHT_BRIEF is not None:
        return _PREFLIGHT_BRIEF
    path = Path(__file__).resolve().with_name("preflight_brief.py")
    spec = importlib.util.spec_from_file_location("preflight_brief", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _PREFLIGHT_BRIEF = module
    return module


def _load_asiento_relevo():
    """Carga el medidor de sesiones relevadas solo cuando una alta lo exige.

    Before: ``check_asiento_relevo.py`` vive junto a este modulo.
    During: importa por ruta y conserva una instancia cacheada.
    After: devuelve el modulo medidor o eleva ``RuntimeError``.
    """
    global _ASIENTO_RELEVO
    if _ASIENTO_RELEVO is not None:
        return _ASIENTO_RELEVO
    path = Path(__file__).resolve().with_name("check_asiento_relevo.py")
    spec = importlib.util.spec_from_file_location("check_asiento_relevo", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _ASIENTO_RELEVO = module
    return module


_IS_ACTIVA = _load_cell_checker().is_activa


def _check_activa_status(status):
    """Validate statuses that claim the active lifecycle state.

    Before: ``status`` is the projected session status, which may be any JSON
        value accepted by the registry CLI.
    During: checks only string values beginning with ``ACTIVA`` against the
        canonical ``is_activa`` predicate.
    After: returns ``None`` for unrelated values or raises rc 2 for an invalid
        ``ACTIVA``-prefixed status.
    """
    if not isinstance(status, str) or not status.startswith("ACTIVA"):
        return
    if not _IS_ACTIVA(status):
        raise RegistryError(
            f"status invalido: {status!r} empieza por ACTIVA y no casa el "
            "predicado ^ACTIVA(\\s|$) de is_activa (check_cell_conformance); "
            "usa ACTIVA o 'ACTIVA (detalle)'",
            RC_INVALID,
        )


def _validate_role(role):
    """Valida el vocabulario cerrado de roles de registry_ops.

    Before: ``role`` es el valor recibido por alta o asiento.
    During: compara literalmente contra los cuatro roles canonicos, sin alias.
    After: retorna ``None`` si es valido o lanza ``RegistryError`` rc 2.
    """
    if role in CANONICAL_ROLES:
        return
    suggestion = "; sugiere implantacion" if role == "implantador" else ""
    admitted = ", ".join(CANONICAL_ROLES)
    raise RegistryError(
        f"role invalido: {role!r}; roles admitidos: {admitted}{suggestion}",
        RC_INVALID,
    )


def _before_cutoff(started):
    """Determina si una fecha textual conserva la exencion pre-corte.

    Before: ``started`` puede ser cualquier valor del registry.
    During: parsea fechas ISO como el predicado historico de ASENTADA.
    After: retorna ``True`` solo para una fecha valida anterior al corte.
    """
    if not isinstance(started, str) or not started.strip():
        return False
    try:
        return (
            datetime.fromisoformat(started.strip().replace("Z", "+00:00"))
            .date()
            .isoformat()
            < CUTOFF_DATE
        )
    except ValueError:
        return False


def _recibo_en_vigor(started):
    """Determina si una fecha textual activa el recibo de preflight.

    Before: ``started`` puede ser un timestamp del registro o un valor ilegible.
    During: compara solo la fecha escrita, sin convertir zonas horarias.
    After: retorna ``True`` desde ``RECIBO_CUTOFF`` o ante una fecha ilegible.
    """
    try:
        written = started.strip().replace("Z", "+00:00")
        parsed_date = datetime.fromisoformat(written).date().isoformat()
    except (AttributeError, TypeError, ValueError):
        return True
    return parsed_date >= RECIBO_CUTOFF


def _recibo_exigido(role, started, data):
    """Decide si una alta de IM o TR debe llevar recibo.

    Before: ``data`` es el registro leido y ``started`` conserva su texto.
    During: aplica la fecha de entrada en vigor o la primera fila ya recibida.
    After: retorna ``True`` solo para implantacion o triaje exigibles.
    """
    if role not in ("implantacion", "triaje"):
        return False
    if _recibo_en_vigor(started):
        return True
    return any(
        isinstance(row, dict)
        and row.get("role") in ("implantacion", "triaje")
        and _recibo_en_vigor(row.get("started"))
        and "recibo_preflight" in row
        for row in data.get("sessions", [])
    )


def _preflight_order(args):
    """Before: ``args`` contiene la identidad de una alta IM o TR.
    During: compone la orden autocontenida para producir el recibo.
    After: devuelve texto de ayuda sin escribir ni validar rutas.
    """

    def marker(value, fallback):
        return value.strip() if isinstance(value, str) and value.strip() else fallback

    ticket_value = getattr(args, "ticket", None)
    ticket = f" --ticket {marker(ticket_value, '<TICKET>')}" if ticket_value else ""
    return (
        "python scripts/flight/preflight_brief.py --rol "
        f"{args.role} --brief {marker(getattr(args, 'brief', None), '<ENCARGO>')} "
        f"--documento {marker(getattr(args, 'documento', None), '<DOCUMENTO>')}"
        f"{ticket} --reporta-a "
        f"{marker(getattr(args, 'reporta_a', None), '<COORDINADORA>')} "
        f"--thread-id {args.thread_id} --out <RECIBO>"
    )


def _preflight_failure(args, message):
    """Before: ``message`` nombra un fallo del recibo o sus entradas.
    During: anade la orden de preflight y la renuncia documentada.
    After: devuelve un RegistryError rc 2 autocontenido.
    """
    return RegistryError(
        f"{message}; ejecuta: {_preflight_order(args)}; "
        'si el generador o el preflight fallan, usa --recibo-preflight-waiver "<motivo>"',
        RC_INVALID,
    )


def _validate_preflight_waiver(args, waiver, receipt, exigido):
    """Before: la renuncia y su exigibilidad ya fueron identificadas.
    During: valida el motivo, las opciones minimas y hash del encargo.
    After: devuelve la renuncia hashada o lanza rc 2 sin cargar preflight.
    """
    if not isinstance(waiver, str) or not waiver.strip():
        raise RegistryError(
            "--recibo-preflight-waiver no puede estar vacio", RC_INVALID
        )
    if receipt is not None:
        raise RegistryError(
            "--recibo-preflight-waiver no se puede combinar con --recibo-preflight",
            RC_INVALID,
        )
    if not exigido:
        raise RegistryError(
            "--recibo-preflight-waiver solo procede cuando el recibo es exigible",
            RC_INVALID,
        )
    brief = getattr(args, "brief", None)
    reporta_a = getattr(args, "reporta_a", None)
    if not isinstance(brief, str) or not brief.strip():
        raise RegistryError("--recibo-preflight-waiver exige --brief", RC_INVALID)
    if not isinstance(reporta_a, str) or not reporta_a.strip():
        raise RegistryError("--recibo-preflight-waiver exige --reporta-a", RC_INVALID)
    try:
        encargo_sha256 = hashlib.sha256(Path(brief).read_bytes()).hexdigest()
    except (OSError, UnicodeError) as exc:
        raise RegistryError(
            f"--brief no se puede leer para la renuncia: {exc}", RC_INVALID
        ) from exc
    return {"waiver": waiver.strip(), "encargo_sha256": encargo_sha256}


def _validate_preflight_receipt(args, item, receipt):
    """Before: hay un recibo y la alta declara sus entradas vinculadas.
    During: carga el validador por ruta y compara el recibo con el estado vivo.
    After: devuelve la identidad validada o eleva RegistryError rc 2.
    """
    brief = getattr(args, "brief", None)
    documento = getattr(args, "documento", None)
    reporta_a = getattr(args, "reporta_a", None)
    for option, value in (
        ("--brief", brief),
        ("--documento", documento),
        ("--reporta-a", reporta_a),
    ):
        if not isinstance(value, str) or not value.strip():
            raise _preflight_failure(
                args, f"{option} es obligatorio con --recibo-preflight"
            )
    try:
        resolver = _load_assignment_resolver()
        agents_json = getattr(args, "agents_json", None) or resolver.DEFAULT_AGENTS_JSON
        module = _load_preflight_brief()
    except (ImportError, OSError, RuntimeError, SyntaxError) as exc:
        raise _preflight_failure(args, f"no se pudo cargar preflight: {exc}") from exc
    try:
        return module.validar_recibo(
            receipt,
            rol=item["role"],
            ticket=item.get("ticket"),
            thread_id=item["threadId"],
            reporta_a=item["reporta_a"],
            brief=brief,
            documento=documento,
            agents_json=agents_json,
        )
    except (module.PreflightError, OSError, ValueError) as exc:
        message = str(exc) or "recibo-preflight no conforme"
        raise _preflight_failure(args, message) from exc


def _validate_recibo_preflight(args, item, data):
    """Valida el recibo o la renuncia de preflight dentro de cada alta.

    Before: ``item`` ya paso los controles ordinarios y ``data`` es el registro.
    During: exige el recibo segun el corte, valida sus huellas o registra una
        renuncia explicita sin cargar el generador.
    After: devuelve la fila ``recibo_preflight`` o ``None``; los fallos son rc 2.
    """
    role = item["role"]
    receipt = getattr(args, "recibo_preflight", None)
    waiver = getattr(args, "recibo_preflight_waiver", None)
    exigido = _recibo_exigido(role, item.get("started"), data)
    if waiver is not None:
        return _validate_preflight_waiver(args, waiver, receipt, exigido)
    if receipt is None:
        if not exigido:
            return None
        raise _preflight_failure(args, "falta --recibo-preflight")
    return _validate_preflight_receipt(args, item, receipt)


def _check_cierre_no_canonico(role, status, started):
    """Rechaza cierres con entrega no canonicos para IM/TR nuevos.

    Before: ``role``, ``status`` y ``started`` son los valores proyectados.
    During: aplica el corte y compara el status normalizado contra los prefijos
        de cierre historico que no acreditan la entrega canonica.
    After: retorna ``None`` o lanza ``RegistryError`` rc 2 sin mutar datos.
    """
    normalized_status = status.strip().casefold() if isinstance(status, str) else ""
    if (
        role in ("implantacion", "triaje")
        and not _before_cutoff(started)
        and normalized_status.startswith(NON_CANONICAL_CLOSURE_PREFIXES)
    ):
        raise RegistryError(
            f"cierre no canonico: status recibido {status!r}; el cierre CON "
            "ENTREGA es ASENTADA (exige dos veredictos de lentes y T3 asentado); "
            "un cierre SIN entrega usa un estado de no entrega (ejemplo: "
            "FALLIDA, CANCELADA o PARADA); una pausa es PAUSADA con --espera",
            RC_INVALID,
        )


def _t3_settled(thread_id):
    """Read the canonical T3 settlement decision for one thread.

    Before: ``thread_id`` identifies an IM/TR row and the configured state DB is
        the same store used by the flight detectors.
    During: open the store through the canonical read-only checker, resolve the
        row by its primary ``thread_id`` and evaluate its settlement predicate.
    After: return ``True`` only when T3 proves the thread settled; convert every
        unreadable store into a fail-closed ``RegistryError``.
    """
    checker = _load_cell_checker()
    store = Path(
        os.environ.get(
            "T3_STATE_DB", Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        )
    )
    connection = None
    try:
        connection, row, settled = checker._store_lookup(store)
        if row(thread_id) is None:
            raise checker.MeasurementError("threadId ausente en T3")
        if not settled(thread_id):
            raise checker.MeasurementError("threadId no asentado en T3")
        return True
    except checker.MeasurementError as exc:
        message = str(exc)
        if any(
            marker in message.casefold()
            for marker in ("almacen t3 ilegible", "tabla t3", "abridor t3 ilegible")
        ):
            raise SettlementMeasurementError(
                f"T3 ausente/corrupto/ilegible para {thread_id}: {exc}", RC_INVALID
            ) from exc
        raise RegistryError(
            f"T3 ilegible o no asentado para {thread_id}: {exc}", RC_INVALID
        ) from exc
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
        raise SettlementMeasurementError(
            f"T3 ausente/corrupto/ilegible para {thread_id}: {exc}", RC_INVALID
        ) from exc
    finally:
        if connection is not None:
            connection.close()


class RegistryError(Exception):
    """Error operativo con un codigo de salida del contrato."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class SettlementMeasurementError(RegistryError):
    """T3 no permite medir el asiento y puede usar el escape explícito."""


class LockUnavailableError(RegistryError):
    """El lock del registry no se obtuvo dentro del limite."""

    def __init__(self, path):
        super().__init__(f"bloqueo no disponible tras reintentos: {path}", RC_LOCK)


class LockReleaseError(RegistryError):
    """La mutacion se aplico pero fallo la liberacion del lock."""

    def __init__(self, path, reason):
        detail = f"{type(reason).__name__}: {reason}".rstrip()
        super().__init__(
            f"la mutacion SE APLICO y el registry quedo escrito, pero fallo la liberacion del lock: {path} ({detail})",
            RC_LOCK_RELEASE,
        )


class RelevoFinishError(RegistryError):
    """El cierre del relevo fallo en uno o mas ficheros concretos.

    Before: el traspaso ya termino o fallo y ``paths`` identifica su marcador
        y mutex de coordinacion.
    During: conserva todos los fallos de lectura, borrado y liberacion.
    After: expone rc 6 y un diagnostico completo sin perder la primera causa.
    """

    def __init__(self, failures):
        self.failures = list(failures)
        detail = "; ".join(f"{name}: {error}" for name, error in failures)
        super().__init__(f"fallo al cerrar el relevo: {detail}", RC_LOCK_RELEASE)


class CommitFinalizeError(RegistryError):
    """La mutacion se aplico pero fallo un paso posterior al commit.

    Before: el registry ya fue reemplazado y ``lock.committed`` es ``True``.
    During: falla un paso posterior al commit (p.ej. el cierre del ledger); el
        mensaje nombra el paso y la causa para no perder diagnosticabilidad.
    After: retorna rc 6 con el mensaje que explicita que la mutacion SI se
        aplico y el registry quedo escrito.
    """

    def __init__(self, step, path, reason):
        detail = f"{type(reason).__name__}: {reason}".rstrip()
        super().__init__(
            f"la mutacion SE APLICO y el registry quedo escrito, pero fallo el "
            f"{step}: {path} ({detail})",
            RC_LOCK_RELEASE,
        )


class RegistryReplaceError(RegistryError):
    """El registry no pudo reemplazarse tras agotar los reintentos.

    Before: el temporal contiene el registry nuevo y el reemplazo del destino
        puede fallar por un ``PermissionError`` transitorio.
    During: se agotan los intentos de reemplazo sin reescribir el temporal.
    After: retorna rc 7 y deja claro que la fila y la rotacion ya quedaron
        escritas, mientras el registry no cambio y repetir es seguro.
    """

    def __init__(self, path, attempts, reason):
        super().__init__(
            f"el registro no se pudo reemplazar tras {attempts} intentos: {path} "
            f"({type(reason).__name__}: {reason}); la fila quedo en el libro, "
            "el registro no cambio y repetir es seguro: dejara una segunda fila",
            RC_REPLACE_BUSY,
        )


def _now():
    """Devuelve un timestamp local con offset.

    Before: el proceso puede consultar el reloj local.
    During: obtiene ``datetime.now().astimezone()`` y lo serializa ISO-8601.
    After: retorna una cadena con el offset local; no realiza I/O.
    """
    return datetime.now().astimezone().isoformat()


def _parse_claim_expires_at(value):
    """Parsea la frontera de expiracion opcional de un claim de alta.

    Before: ``value`` es ``None`` o una fecha ISO-8601 con zona horaria.
    During: normaliza ``Z`` a ``+00:00`` y rechaza fechas ambiguas o ilegibles.
    After: retorna un ``datetime`` aware o ``None``; los errores son rc 2 y no
        permiten que un claim con expiracion indeterminada bloquee o se consuma.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(
            "claim_expires_at debe ser una fecha ISO8601 timezone-aware",
            RC_INVALID,
        )
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RegistryError(
            "claim_expires_at debe ser una fecha ISO8601 timezone-aware",
            RC_INVALID,
        ) from exc
    if parsed.tzinfo is None:
        raise RegistryError(
            "claim_expires_at debe ser una fecha ISO8601 timezone-aware",
            RC_INVALID,
        )
    return parsed


def _claim_now():
    """Obtiene el instante de evaluacion del claim desde el reloj central.

    Before: ``_now`` devuelve el timestamp productivo o un reloj de fixture.
    During: parsea el timestamp con zona horaria para compararlo con la
        expiracion del claim.
    After: retorna un ``datetime`` aware sin dormir ni mutar estado.
    """
    try:
        parsed = datetime.fromisoformat(_now().replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise RegistryError("reloj invalido para evaluar claim", RC_INVALID) from exc
    if parsed.tzinfo is None:
        raise RegistryError("reloj invalido para evaluar claim", RC_INVALID)
    return parsed


def _claim_is_active(item, now=None):
    """Decide si una fila conserva el bloqueo de su claim de alta.

    Before: ``item`` es una sesion y ``now`` es opcionalmente el instante ya
        medido para una validacion completa del registry.
    During: aplica el predicado canonico de activa y libera el claim en la
        frontera inclusiva ``now >= claim_expires_at``.
    After: retorna ``True`` solo si la fila bloquea una nueva alta; nunca
        elimina ni modifica la evidencia historica.
    """
    if not _IS_ACTIVA(item.get("status")):
        return False
    expiry = _parse_claim_expires_at(item.get("claim_expires_at"))
    if expiry is None:
        return True
    return (now or _claim_now()) < expiry


def _claim_key(item):
    """Construye la identidad minima declarada de un claim de alta."""
    ticket = item.get("ticket")
    return (
        ticket.casefold() if isinstance(ticket, str) else ticket,
        item.get("role"),
        item.get("threadId"),
        item.get("generation"),
    )


def _validate_active_claims(data):
    """Rechaza duplicados activos de ticket/rol en el registry existente.

    Before: ``data`` tiene ``sessions`` y cada fila ya paso la forma comun.
    During: cuenta solo filas con ticket, rol valido y claim no expirado.
    After: retorna ``None`` si cada ticket/rol activo es unico; un duplicado
        visible produce rc 2 con un mensaje claro y conserva el fichero intacto.
    """
    now = _claim_now()
    seen = {}
    for item in data["sessions"]:
        ticket = item.get("ticket")
        role = item.get("role")
        if not isinstance(ticket, str) or not ticket.strip() or not role:
            continue
        if not _claim_is_active(item, now):
            continue
        key = (ticket.casefold(), role)
        previous = seen.get(key)
        if previous is not None:
            raise RegistryError(
                "registry invalido: ticket/rol duplicado="
                f"{ticket}/{role} (codes={previous['code']},{item['code']})",
                RC_INVALID,
            )
        seen[key] = item


def _validate_alta_claim(data, item):
    """Reserva la identidad de una alta contra el snapshot leido bajo lock.

    Before: ``data`` es el registry que se va a escribir y ``item`` ya tiene
        ticket, rol, threadId y generacion normalizados.
    During: rechaza threadId repetido y cualquier ticket/rol activo incompatible;
        la identidad completa se mantiene en los campos existentes, sin crear
        un segundo identificador de sesion.
    After: retorna ``None`` cuando la reserva es valida; un rechazo no muta
        ``data`` y deja observable si el claim ya fue consumido o esta ocupado.
    """
    claim = _claim_key(item)
    thread_id = claim[2]
    for existing in data["sessions"]:
        if existing.get("threadId") == thread_id:
            raise RegistryError(
                "claim ya consumido: "
                f"ticket={claim[0]} role={claim[1]} threadId={claim[2]} "
                f"generation={claim[3]}",
                RC_CONFLICT,
            )

    ticket, role = claim[:2]
    if not isinstance(ticket, str) or not ticket.strip():
        return
    now = _claim_now()
    for existing in data["sessions"]:
        existing_ticket = existing.get("ticket")
        if (
            not isinstance(existing_ticket, str)
            or existing_ticket.casefold() != ticket.casefold()
            or existing.get("role") != role
            or not _claim_is_active(existing, now)
        ):
            continue
        raise RegistryError(
            "claim activo incompatible: "
            f"ticket={ticket} role={role} "
            f"threadId={existing.get('threadId')} "
            f"generation={existing.get('generation')}",
            RC_CONFLICT,
        )


def _lock_try(handle):
    """Intenta bloquear el byte cero sin bloquear el proceso.

    Before: ``handle`` esta abierto en binario y su descriptor es valido.
    During: ancla la posicion en cero y usa la primitiva del sistema disponible.
    After: retorna al tomar el lock o propaga ``OSError`` si hay contencion/fallo.
    """
    handle.seek(0)
    if msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise OSError(errno.ENOSYS, "sin backend de lock")


def _lock_release(handle):
    """Libera el byte cero tomado por ``_lock_try``.

    Before: ``handle`` conserva un lock tomado sobre el byte cero.
    During: reposiciona el descriptor y usa la primitiva de desbloqueo.
    After: el descriptor queda desbloqueado; propaga errores del sistema.
    """
    handle.seek(0)
    if msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    elif fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _RegistryLock:
    """Lock acotado del fichero ``<registry>.lock``.

    Before: ``path`` identifica el lock separado del registry.
    During: abre/crea el lock y reintenta hasta 20 veces con backoff corto.
    After: mantiene el lock hasta salir del contexto o lanza ``LockUnavailableError``;
        no degrada a escritura sin lock: la contencion bloquea con rc 5. Siempre
        cierra el descriptor y libera el lock en ``finally``.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.handle = None
        self.held = False
        self.committed = False

    def __enter__(self):
        try:
            self.handle = self.path.open("a+b")
        except OSError as exc:
            raise LockUnavailableError(self.path) from exc
        try:
            for attempt in range(LOCK_ATTEMPTS):
                try:
                    _lock_try(self.handle)
                    self.held = True
                    return self
                except OSError:  # noqa: PERF203 - cada intento requiere una captura independiente
                    if attempt + 1 < LOCK_ATTEMPTS:
                        time.sleep(LOCK_DELAY_S)
            raise LockUnavailableError(self.path)
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        release_error = None
        try:
            if self.held:
                _lock_release(self.handle)
        except Exception as exc:
            release_error = exc
        finally:
            if self.handle is not None:
                with contextlib.suppress(OSError):
                    self.handle.close()
                self.handle = None
                self.held = False
        if release_error is None:
            return None
        if exc_type is not None:
            # hay otra excepcion en vuelo (p.ej. fallo de escritura): no la enmascaramos
            return None
        if self.committed:
            raise LockReleaseError(self.path, release_error) from release_error
        raise release_error


def _read_registry(path):
    """Lee y valida la estructura comun del registry.

    Before: ``path`` debe ser un fichero JSON candidato.
    During: lee UTF-8, parsea JSON y comprueba que ``sessions`` sea lista, que
        cada entrada sea diccionario con ``code``, y que los claims activos no
        dupliquen threadId o el par ticket/rol.
    After: retorna el diccionario validado; cualquier fallo se convierte en rc 2.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RegistryError(
            f"registry ilegible o JSON invalido: {path}", RC_INVALID
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        raise RegistryError(
            "registry invalido: sessions debe ser una lista", RC_INVALID
        )
    if any(
        not isinstance(item, dict) or not item.get("code") for item in data["sessions"]
    ):
        raise RegistryError("registry invalido: cada sesion requiere code", RC_INVALID)
    seen_codes = set()
    seen_threads = set()
    for item in data["sessions"]:
        code = item["code"]
        if code in seen_codes:
            raise RegistryError(f"registry invalido: code duplicado={code}", RC_INVALID)
        seen_codes.add(code)
        thread_id = item.get("threadId")
        if thread_id not in (None, ""):
            if thread_id in seen_threads:
                raise RegistryError(
                    f"registry invalido: threadId duplicado={thread_id}", RC_INVALID
                )
            seen_threads.add(thread_id)
    _validate_active_claims(data)
    return data


def _read_traspaso_comms_ledger(path, strict):
    """Lee las filas JSONL de avisos R6 para un traspaso.

    Before: ``path`` es la ruta opcional al ledger de comunicaciones y
        ``strict`` indica si el modo es ``--apply``.
    During: parsea todas las lineas y comprueba que cada una sea un objeto JSON.
    After: retorna las filas validas; en modo estricto convierte cualquier
        ausencia, error de lectura o linea invalida en ``RegistryError``.
        En dry-run, un ledger ausente o invalido se trata como sin avisos para
        poder reportar ``FALTA`` sin escribir nada.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        if strict:
            raise RegistryError(f"comms ledger ilegible: {path}", RC_INVALID) from exc
        return []

    rows = []
    invalid_lines = []
    for line_number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            invalid_lines.append(line_number)
            continue
        if not isinstance(row, dict):
            invalid_lines.append(line_number)
            continue
        rows.append(row)
    if strict and invalid_lines:
        joined = ", ".join(str(line) for line in invalid_lines)
        raise RegistryError(
            f"comms ledger ilegible: {path}; lineas invalidas={joined}", RC_INVALID
        )
    return rows


def _traspaso_aviso_states(candidates, incoming, comms_ledger, sin_aviso, apply):  # noqa: C901
    """Calcula el estado R6 de cada candidato y valida las exenciones.

    Before: ``candidates`` son filas ACTIVA o PAUSADA seleccionadas por
        ``_live_transfer_sessions``.
    During: aplica el predicado de ``post_relevo_check`` para cada aviso y
        comprueba exenciones nominales y no repetidas; PAUSADA va exenta sin aviso.
    After: retorna un mapa ``code -> ok|FALTA|EXENTO`` o eleva rc 2 antes de
        cualquier mutacion.
    """
    candidate_codes = {item["code"] for item in candidates}
    seen = set()
    for code in sin_aviso:
        if code in seen:
            raise RegistryError(f"--sin-aviso repetido: {code}", RC_INVALID)
        seen.add(code)
        if code not in candidate_codes:
            raise RegistryError(
                f"--sin-aviso no es candidato de traspaso: {code}", RC_INVALID
            )

    active_candidates = [item for item in candidates if item.get("status") != "PAUSADA"]
    if apply and active_candidates and comms_ledger is None:
        missing_ids = ", ".join(
            f"{item['code']} (traspaso-{item['code']}-{incoming})"
            for item in active_candidates
            if item["code"] not in seen
        )
        suffix = f": {missing_ids}" if missing_ids else ""
        raise RegistryError(
            "traspaso --apply con candidatos exige --comms-ledger" + suffix,
            RC_INVALID,
        )

    rows = []
    if comms_ledger is not None:
        rows = _read_traspaso_comms_ledger(comms_ledger, strict=apply)

    states = {}
    missing = []
    for item in candidates:
        code = item["code"]
        message_id = f"traspaso-{code}-{incoming}"
        if item.get("status") == "PAUSADA" and code not in seen:
            states[code] = "EXENTO"
            continue
        if code in seen:
            states[code] = "EXENTO"
            continue
        valid = any(
            row.get("resultado") == "enviado"
            and row.get("mensaje_id") == message_id
            and row.get("a") == item.get("threadId")
            for row in rows
        )
        states[code] = "ok" if valid else "FALTA"
        if not valid:
            missing.append(f"{code} ({message_id})")
    if apply and missing:
        raise RegistryError(
            "faltan avisos R6 en comms ledger: " + ", ".join(missing), RC_INVALID
        )
    return states


def _find_session(data, code):
    """Busca una sesion por codigo.

    Before: ``data`` ha pasado ``_read_registry`` y ``code`` es texto.
    During: recorre la lista de sesiones una vez.
    After: retorna la sesion encontrada o ``None`` sin mutar datos.
    """
    return next((item for item in data["sessions"] if item["code"] == code), None)


def _require_session(data, code):
    """Obtiene una sesion existente o eleva el conflicto de identidad.

    Before: ``data`` es un registry validado.
    During: delega la busqueda por ``code``.
    After: retorna el diccionario existente o lanza rc 4 con diagnostico claro.
    """
    item = _find_session(data, code)
    if item is None:
        raise RegistryError(f"sesion no encontrada: code={code}", RC_CONFLICT)
    return item


def _live_transfer_sessions(data, outgoing):
    """Select live IM/TR rows reporting to one outgoing coordinator.

    Before: ``data`` is a validated registry and ``outgoing`` is a coordinator
        code, never a thread identifier.
    During: select ACTIVA or PAUSADA worker rows and compare their ``reporta_a``
        value literally; PAUSADA also participates without an aviso.
    After: return the matching row dictionaries in registry order without
        mutating the registry.
    """
    return [
        item
        for item in data["sessions"]
        if item.get("role") in ("implantacion", "triaje")
        and (_IS_ACTIVA(item.get("status")) or item.get("status") == "PAUSADA")
        and item.get("reporta_a") == outgoing
    ]


_TRASPASO_ROLES = {"IM": "implantacion", "TR": "triaje"}


def _transfer_code_reason(item, outgoing, incoming):
    """Determina por que un codigo no puede participar en el traspaso.

    Before: ``item`` es la fila encontrada o ``None`` y los coordinadores son
        los codigos de salida y entrada solicitados.
    During: comprueba identidad, rol, actividad o PAUSADA y relacion de coordinacion en
        el orden canonico sin mutar la fila.
    After: retorna el texto de la primera razon aplicable o ``None`` si la fila
        es un candidato valido.
    """
    if item is None:
        return "no existe"
    role = item.get("role")
    if role not in _TRASPASO_ROLES.values():
        return f"no es IM ni TR (role={role})"
    status = item.get("status")
    if not (_IS_ACTIVA(status) or status == "PAUSADA"):
        return f"no esta viva (status={status})"
    reporta_a = item.get("reporta_a")
    if reporta_a == incoming:
        return f"ya esta traspasada a {incoming}"
    if reporta_a != outgoing:
        if reporta_a is None:
            return "no tiene reporta_a"
        return f"reporta a {reporta_a}"
    return None


def _select_transfer_sessions(data, outgoing, incoming, puestos=None, codigos=None):
    """Selecciona las filas vivas que se pueden traspasar.

    Before: ``data`` es un registry validado y los filtros contienen puestos o
        codigos del traspaso solicitado.
    During: valida todos los codigos pedidos y filtra por rol, estado ACTIVA o
        PAUSADA y coordinador saliente sin mutar el registry; PAUSADA va sin aviso.
    After: retorna las filas seleccionadas en el orden del registry o eleva un
        unico ``RegistryError`` rc 2 con todos los codigos invalidos.
    """
    if puestos is None and codigos is None:
        return _live_transfer_sessions(data, outgoing)

    if codigos is not None:
        counts = {code: codigos.count(code) for code in set(codigos)}
        invalid = []
        for code in dict.fromkeys(codigos):
            reasons = []
            if counts[code] > 1:
                reasons.append("repetido")
            item = _find_session(data, code)
            reason = _transfer_code_reason(item, outgoing, incoming)
            if reason is not None:
                reasons.append(reason)
            if reasons:
                invalid.append((code, ", ".join(reasons)))
        if invalid:
            raise RegistryError(
                "codigos invalidos: "
                + "; ".join(f"{code}: {reason}" for code, reason in invalid),
                RC_INVALID,
            )
        requested = set(codigos)
        return [item for item in data["sessions"] if item.get("code") in requested]

    roles = {_TRASPASO_ROLES[puesto] for puesto in puestos}
    return [
        item
        for item in _live_transfer_sessions(data, outgoing)
        if item.get("role") in roles
    ]


def _reject_live_reporta_a(item, changes):
    """Reject ``asiento --reporta-a`` when the row is a live IM/TR.

    Before: ``item`` is the current registry row and ``changes`` contains the
        requested mutable fields.
    During: guard the reassignment route using the same active predicate as
        ``traspaso``; historical rows remain eligible for the legacy command.
    After: return silently for allowed rows or raise rc 2 with the dedicated
        migration instruction before any write occurs.
    """
    if (
        "reporta_a" in changes
        and item.get("role") in ("implantacion", "triaje")
        and _IS_ACTIVA(item.get("status"))
    ):
        raise RegistryError(
            "asiento --reporta-a rechaza IM/TR viva; use el subcomando traspaso",
            RC_INVALID,
        )


def _check_roster_gate(roster_path):
    """Comprueba el estado operativo de todos los roles activos.

    Before: ``roster_path`` apunta al JSON del roster y el gate solo se invoca
        para una escritura real.
    During: lee ``active_roles`` y examina ``estado`` (con fallback ``ACTIVO``),
        ignorando claves cuyo nombre empieza por ``_``.
    After: retorna ``None`` si todos estan activos; lanza rc 2 ante roster
        ilegible/esquema invalido y rc 3 ante cualquier estado no ACTIVO.
        ``rotate_coordinator.py:426`` lee ``current_orchestrator.get("estado")``
        y ``rotate_coordinator.py:441`` escribe literalmente ``estado`` con
        ``PENDIENTE_ACK``; este gate consume ese mismo disyunto del rotador.
    """
    try:
        roster = json.loads(Path(roster_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RegistryError(f"roster ilegible: {roster_path}", RC_INVALID) from exc
    if not isinstance(roster, dict) or not isinstance(roster.get("active_roles"), dict):
        raise RegistryError(f"roster ilegible: {roster_path}", RC_INVALID)
    for role, entry in roster["active_roles"].items():
        if role.startswith("_"):
            continue
        if not isinstance(entry, dict):
            raise RegistryError(f"roster ilegible: active_roles.{role}", RC_INVALID)
        state = entry.get("estado", "ACTIVO")
        if state != "ACTIVO":
            raise RegistryError(f"active_roles.{role}.estado={state}", RC_ROSTER_GATE)


def _open_ledger(path):
    """Abre el ledger y corrige inmediatamente una newline final ausente.

    Before: ``path`` es el destino del ledger propio de registry_ops.
    During: abre en append-binary, inspecciona el ultimo byte y deja el handle
        posicionado al final para la fila que se escribe antes del reemplazo
        del registry.
    After: retorna un handle abierto; cualquier error de apertura se propaga sin
        tocar el registry, backups ni su contenido.
    """
    handle = path.open("a+b")
    try:
        handle.seek(0, 2)
        if handle.tell():
            handle.seek(-1, 2)
            if handle.read(1) != b"\n":
                handle.seek(0, 2)
                handle.write(b"\n")
        handle.seek(0, 2)
        return handle
    except Exception:
        handle.close()
        raise


def _append_ledger_handle(handle, by, change, detail, reason, metadata=None):
    """Escribe una fila en un handle de ledger ya abierto bajo el lock.

    Before: ``handle`` procede de ``_open_ledger`` y esta al final del fichero.
    During: serializa el esquema exacto con timestamp local y escribe una fila.
    After: la fila queda append-only y el handle permanece abierto para el cierre
        de la seccion critica.
    """
    row = {"ts": _now(), "by": by, "change": change, "detail": detail, "reason": reason}
    if metadata:
        row.update(metadata)
    handle.seek(0, 2)
    handle.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    handle.flush()


def _rotate_backups(path, current):
    """Rota tres generaciones y guarda el contenido previo en bak1.

    Before: ``path`` existe y ``current`` son sus bytes pre-escritura.
    During: mueve bak2 a bak3, bak1 a bak2 y escribe bak1.
    After: bak1 contiene exactamente ``current`` y las generaciones anteriores
        han avanzado una posicion; los errores de I/O se propagan.
    """
    bak1 = path.with_name(path.name + ".bak1")
    bak2 = path.with_name(path.name + ".bak2")
    bak3 = path.with_name(path.name + ".bak3")
    if bak2.exists():
        bak3.unlink(missing_ok=True)
        bak2.replace(bak3)
    if bak1.exists():
        bak2.unlink(missing_ok=True)
        bak1.replace(bak2)
    bak1.write_bytes(current)


def _write_registry(path, data):
    """Escribe el registry mediante temporal y reemplazo atomico.

    Before: ``data`` es un diccionario serializable y ``path`` es el destino.
    During: escribe ``<suffix>.tmp`` con JSON UTF-8 y newline LF, hace flush y
        fsync del fichero temporal, y reintenta el reemplazo ante
        ``PermissionError``.
    After: ``path`` contiene el JSON nuevo; limpia el temporal si falla I/O.
        Si se agotan los reintentos, retorna rc 7 y el temporal se limpia. El
        fsync cubre solo el fichero, no el directorio contenedor.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                tmp.replace(path)
                break
            except PermissionError as exc:
                if attempt + 1 == REPLACE_ATTEMPTS:
                    raise RegistryReplaceError(path, REPLACE_ATTEMPTS, exc) from exc
                time.sleep(REPLACE_DELAY_S)
    except RegistryReplaceError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _apply_change(
    path, ledger, roster, by, reason, change, detail, mutate, metadata=None
):
    """Ejecuta una mutacion bajo lock, backup, escritura y ledger.

    Before: ``path`` existe, ``roster`` identifica el gate y ``mutate`` puede
        modificar un registry validado; ``change/detail`` describen la fila de
        ledger.
    During: adquiere primero el lock y aplica el gate dentro de esa seccion,
        abre/normaliza el ledger, lee+valida+muta, estampa ``actualizado``,
        escribe la fila real del ledger con flush, rota backups y despues escribe
        atomicamente el registry, manteniendo el mismo handle hasta liberar el
        lock.
    After: el registry se escribe via temporal con fsync del fichero antes del
        replace; el ledger queda enviado al sistema operativo con flush, pero
        sin fsync. Ningun fsync cubre el directorio contenedor. Esto garantiza
        frente a un crash del proceso Python, no frente a un corte de energia
        durante ese intervalo. Si falla el append, no se toca registry ni
        backups (ningun bak nuevo); el ledger puede crearse o normalizar su
        newline antes de que falle la validacion.
        Si falla _write_registry despues del append y la rotacion, queda la fila
        y la rotacion sin escritura final correspondiente (sobre-auditoria doble,
        direccion segura, preferible a escribir sin rastro). Un
        ``PermissionError`` del replace se reintenta; al agotarse, retorna rc 7
        y conserva la fila y la rotacion con el registry sin cambiar.
        Tras ``lock.committed`` cualquier fallo (cierre del ledger o liberacion
        del lock) retorna rc 6 con mensaje que nombra el paso y la causa, porque
        la mutacion SI se aplico. Los fallos anteriores al commit conservan su
        codigo propio. Los errores de adquisicion del lock retornan rc 5.
    """
    lock_path = path.with_name(path.name + ".lock")
    with _RegistryLock(lock_path) as lock:
        _check_roster_gate(roster)
        ledger_handle = _open_ledger(ledger)
        try:
            data = _read_registry(path)
            current = path.read_bytes()
            mutate(data)
            data["actualizado"] = _now()
            actual_detail = detail(data) if callable(detail) else detail
            details = (
                actual_detail
                if isinstance(actual_detail, (list, tuple))
                else [actual_detail]
            )
            for row_detail in details:
                _append_ledger_handle(
                    ledger_handle, by, change, row_detail, reason, metadata
                )
            _rotate_backups(path, current)
            _write_registry(path, data)
            lock.committed = True
        finally:
            try:
                ledger_handle.close()
            except Exception as exc:
                if lock.committed:
                    raise CommitFinalizeError("cierre del ledger", ledger, exc) from exc
                raise


def _session_for_alta(args, data):  # noqa: C901
    """Construye y valida la nueva sesion de alta.

    Before: ``args`` contiene los seis campos obligatorios y ``data`` es valido.
    During: rechaza code/threadId y claims activos duplicados, conserva opcionales
        explicitamente dados y aplica los recibos de quota_gate y preflight; IM y
        TR bloquean rc 4, 5 y 9 sin waiver; rc 3 se admite.
    After: retorna el diccionario listo para anadir o lanza rc 2/4. Dry-run y
        apply comparten esta validacion; el campo es opcional para otros roles.
    """
    _validate_role(args.role)
    if _find_session(data, args.code) is not None:
        raise RegistryError(
            f"claim ya consumido: sesion duplicada: code={args.code} ya existe",
            RC_CONFLICT,
        )
    item = {
        "code": args.code,
        "role": args.role,
        "slot": args.slot,
        "threadId": args.thread_id,
        "started": args.started,
        "status": args.status,
    }
    _check_cierre_no_canonico(item["role"], item["status"], item["started"])
    for field in OPTIONAL_FIELDS:
        value = getattr(args, field, None)
        if value is not None:
            if field == "celda":
                value = _parse_json_field(value, field, dict)
            item[field] = value
    ticket = item.get("ticket")
    if args.role == "implantacion" and ticket is None:
        raise RegistryError("alta de implantacion exige --ticket", RC_INVALID)
    if ticket is not None:
        item["ticket"] = _validate_ticket(ticket)
        brief = item.get("brief")
        brief_tickets = (
            {found.casefold() for found in BRIEF_TICKET_RE.findall(brief)}
            if isinstance(brief, str)
            else set()
        )
        short = item["ticket"].rsplit("-", 1)[-1].casefold()
        if brief_tickets and short not in brief_tickets:
            raise RegistryError(
                "--ticket no coincide con el ticket declarado en --brief", RC_INVALID
            )
    _parse_claim_expires_at(item.get("claim_expires_at"))
    _validate_alta_claim(data, item)
    celda_de = getattr(args, "celda_de", None)
    if celda_de is not None and args.celda is not None:
        raise RegistryError(
            "--celda y --celda-de son mutuamente excluyentes", RC_INVALID
        )
    if (
        args.role == "triaje"
        and celda_de != "tr"
        and (celda_de is not None or args.celda is not None)
        and not _before_cutoff(args.started)
    ):
        raise RegistryError(
            "alta de triaje exige --celda-de tr: --celda solo vale antes del corte",
            RC_INVALID,
        )
    order_id = getattr(args, "orden_message_id", None)
    if order_id is not None and celda_de is None:
        raise RegistryError(_M8_ORDER_EXCEPTION_UNAVAILABLE, RC_INVALID)
    if celda_de is not None:
        agents_json = getattr(args, "agents_json", None)
        motivo = getattr(args, "motivo", None)
        builder_thread = getattr(args, "builder_thread_id", None)
        resolver = _load_assignment_resolver()
        agents_json = agents_json or resolver.DEFAULT_AGENTS_JSON
        if not resolver.UUID_RE.fullmatch(order_id or ""):
            raise RegistryError(
                "--orden-message-id debe ser un UUID valido", RC_INVALID
            )
        if celda_de != "im" and builder_thread is not None:
            raise RegistryError(
                "--builder-thread-id solo se admite con --celda-de im", RC_INVALID
            )
        if not isinstance(motivo, str) or not motivo.strip():
            raise RegistryError(
                "--celda-de exige --orden-message-id y --motivo",
                RC_INVALID,
            )
        try:
            item["celda"], item["celda_asignacion"] = _hashed_cell(
                agents_json, celda_de, order_id, motivo, builder_thread, args.started
            )
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise RegistryError(
                f"no se pudo resolver --celda-de: {exc}", RC_INVALID
            ) from exc
    elif args.celda is not None:
        print("registry_ops: DEPRECADO --celda", file=sys.stderr)
    quota_gate_rc = getattr(args, "quota_gate_rc", None)
    quota_gate_waiver = getattr(args, "quota_gate_waiver", None)
    if quota_gate_waiver is not None:
        if not quota_gate_waiver.strip():
            raise RegistryError("quota-gate-waiver no puede estar vacio", RC_INVALID)
        if quota_gate_rc is None:
            raise RegistryError("quota-gate-waiver exige --quota-gate-rc", RC_INVALID)
    if quota_gate_rc is not None:
        receipt = {"rc": quota_gate_rc}
        if quota_gate_waiver is not None:
            receipt["waiver"] = quota_gate_waiver
        item["quota_gate_receipt"] = receipt
        if (
            quota_gate_rc not in (0, 3)
            and args.role in ("implantacion", "triaje")
            and quota_gate_waiver is None
        ):
            raise RegistryError(
                f"alta de IM/TR con quota-gate-rc={quota_gate_rc} exige --quota-gate-waiver",
                RC_INVALID,
            )
    elif args.role in ("implantacion", "triaje"):
        item["quota_gate_receipt"] = "ausente"
    _validate_cell_requirements(item, require_cell=True)
    lentes_previstas = _validate_lentes_previstas(
        args.role,
        args.started,
        getattr(args, "lentes_previstas", None),
        item=item,
        agents_json=getattr(args, "agents_json", None),
        skip_reason=getattr(args, "lentes_previstas_motivo", None),
    )
    if lentes_previstas is not None:
        item["lentes_previstas"] = lentes_previstas
    recibo = _validate_recibo_preflight(args, item, data)
    if recibo is not None:
        item["recibo_preflight"] = recibo
    return item


def _parse_json_field(value, field, expected):
    """Parsea un campo JSON declarado por CLI.

    Before: ``value`` es texto de argparse y ``expected`` es el tipo contractual.
    During: decodifica JSON y valida el tipo sin efectos de escritura.
    After: devuelve el valor tipado o lanza ``RegistryError`` rc 2.
    """
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RegistryError(f"{field} no es JSON valido", RC_INVALID) from exc
    if not isinstance(parsed, expected):
        raise RegistryError(f"{field} debe ser {expected.__name__}", RC_INVALID)
    return parsed


def _validate_evidencia_ocioso(field, payload):
    """Valida la fecha y la fuente de una evidencia de hueco ocioso.

    Before: ``payload`` es el objeto JSON de una de las cinco evidencias
        mutables de ``asiento``.
    During: exige una fecha ISO8601 timezone-aware y una fuente textual no vacia.
    After: retorna el payload original o lanza ``RegistryError`` rc 2 sin I/O.
    """
    date_value = payload.get("date")
    if not isinstance(date_value, str) or not date_value.strip():
        raise RegistryError(
            f"{field}.date debe ser una fecha ISO8601 timezone-aware",
            RC_INVALID,
        )
    try:
        parsed = datetime.fromisoformat(date_value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RegistryError(
            f"{field}.date debe ser una fecha ISO8601 en UTC (offset +00:00 o 'Z')",
            RC_INVALID,
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise RegistryError(
            f"{field}.date debe ser una fecha ISO8601 en UTC (offset +00:00 o 'Z')",
            RC_INVALID,
        )
    source = payload.get("fuente")
    if not isinstance(source, str) or not source.strip():
        raise RegistryError(
            f"{field}.fuente debe ser texto no vacio",
            RC_INVALID,
        )
    return payload


_LENTES_PREVISTAS_ERROR = (
    "--lentes-previstas debe contener al menos dos textos no vacios y distintos "
    "tras strip().casefold(); una tarea sin lentes va a un subagente por "
    "delegate_task y no entra en el registry. Ejemplo valido: "
    '--lentes-previstas \'["<backend>|<modelo-1>",'
    '"<backend>|<modelo-2>"]\''
)
_LENTES_PREVISTAS_SKIP_REASONS = frozenset(
    {"sin_cupo", "caida", "gate", "familia_autor"}
)
_M8_ORDER_EXCEPTION_UNAVAILABLE = (
    "excepcion M8 no disponible: el registro de ordenes del usuario no declara "
    "alcance; para otras lentes, cambia su fila del panel de asignaciones"
)


def _familia_autor(item, role):
    """Resuelve la familia del autor desde el recibo de celda congelado.

    Before: ``item`` es una alta IM/TR ya validada y puede tener una celda
        legacy sin ``celda_asignacion``.
    During: lee solo el puesto autor de la resolucion persistida; TR usa
        ``tr.escritor`` cuando existe y ``tr.triador`` en caso contrario.
    After: devuelve ``(familia, None)`` o ``(None, motivo_no_verificable)``.
    """
    resolution = item.get("celda_asignacion", {}).get("resolucion", {})
    posts = resolution.get("puestos", {})
    if role == "implantacion":
        post = "im.builder"
    elif role == "triaje":
        post = "tr.escritor" if "tr.escritor" in posts else "tr.triador"
    else:
        return None, "rol sin familia de autor"
    family = posts.get(post, {}).get("familia")
    if isinstance(family, str) and family.strip():
        return family.strip(), None
    return None, "celda legacy o ausencia de resolucion canonica"


def _panel_context(item, role):
    """Extrae familias, modelos y celda congelados para resolver el panel.

    Before: ``item`` es una alta IM/TR con ``celda_asignacion`` persistida.
    During: selecciona los puestos autor y revisor de la celda y valida sus
        familias sin confiar en la lista plana de lentes.
    After: devuelve ``(familia_autor, modelo_autor, familia_revisor,
        modelo_revisor, celda)`` o lanza
        ``RegistryError`` si la identidad no es verificable.
    """
    cell_by_role = {
        "implantacion": ("im", "im.builder", "im.revisor"),
        "triaje": ("tr", "tr.escritor", "tr.revisor"),
    }
    cell, author_post, reviewer_post = cell_by_role.get(role, (None, None, None))
    if cell is None:
        raise RegistryError("rol sin celda P34 verificable", RC_INVALID)
    resolution = item.get("celda_asignacion", {}).get("resolucion", {})
    posts = resolution.get("puestos", {})
    if role == "triaje" and author_post not in posts:
        author_post = "tr.triador"
    author_data = posts.get(author_post, {})
    reviewer_data = posts.get(reviewer_post, {})
    author = author_data.get("familia")
    reviewer = reviewer_data.get("familia")
    if not isinstance(author, str) or not author.strip():
        raise RegistryError(
            "familia de autor no verificable: celda legacy o resolucion incompleta",
            RC_INVALID,
        )
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise RegistryError(
            "familia de revisor no verificable: celda legacy o resolucion incompleta",
            RC_INVALID,
        )
    author_model = author_data.get("model")
    reviewer_model = reviewer_data.get("model")
    author_model = (
        author_model.strip()
        if isinstance(author_model, str) and author_model.strip()
        else None
    )
    reviewer_model = (
        reviewer_model.strip()
        if isinstance(reviewer_model, str) and reviewer_model.strip()
        else None
    )
    return author.strip(), author_model, reviewer.strip(), reviewer_model, cell


def _eligible_lens_specs(agents_json, author_family):
    """Deriva el universo de reservas de lentes desde la config vigente.

    Before: ``agents_json`` identifica un agents.json valido y ``author_family``
        es la familia del autor o ``None`` cuando no es verificable.
    During: usa ``derive_eligible`` y ``candidate_info`` en modo solo lectura,
        y resuelve cada familia con ``model_family``.
    After: devuelve los candidatos seleccionables en orden de escalera; no
        decide la pareja del panel.
    """
    resolver = _load_assignment_resolver()
    document, assignments = resolver.load_declaration(agents_json)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    from scripts.check_loop_execution import model_family

    all_specs = []
    seen_keys = set()
    for key in resolver.derive_eligible(assignments, document):
        if key in seen_keys:
            continue
        info = resolver.candidate_info({"backend_key": key}, backend_keys)
        family = model_family(info["backend"], info["model"])
        all_specs.append(
            {
                "backend_key": key,
                "backend": info["backend"],
                "model": info["model"],
                "family": family,
                "label": f"{info['backend']}|{info['model']}",
            }
        )
        seen_keys.add(key)

    selected = []
    seen_families = set()
    author_key = author_family.casefold() if author_family else None
    for spec in all_specs:
        family_key = spec["family"].casefold()
        if author_key is not None and family_key == author_key:
            continue
        if family_key in seen_families:
            continue
        selected.append(spec)
        seen_families.add(family_key)
    return selected


def _resolve_lens_panel(agents_json, item, role):
    """Resuelve la pareja P34 con la misma regla que consume el guard.

    Before: ``item`` es una alta IM/TR y ``agents_json`` es la declaracion
        vigente.
    During: obtiene familias y celda de la resolucion congelada y delega la
        eleccion al resolvedor canonico.
    After: devuelve ``(document, assignments, panel, options)`` para validar
        la pareja y los dos papeles con motivo.
    """
    resolver = _load_assignment_resolver()
    document, assignments = resolver.load_declaration(agents_json)
    author, author_model, reviewer, reviewer_model, cell = _panel_context(item, role)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    panel = resolver.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        author,
        reviewer,
        celda=cell,
        autor_modelo=author_model,
        revisor_modelo=reviewer_model,
    )
    options = _panel_paper_options(
        resolver,
        document,
        assignments,
        backend_keys,
        author,
        author_model,
        reviewer,
        reviewer_model,
        cell,
    )
    return document, assignments, panel, options


def _panel_paper_options(
    resolver,
    document,
    assignments,
    backend_keys,
    author,
    author_model,
    reviewer,
    reviewer_model,
    cell,
):
    """Resolve eligible labels independently for each declared panel paper.

    Before: the live declaration contains ``papeles`` and frozen author/reviewer
        families for one IM/TR cell.
    During: resolve each declared backend key in isolation, excluding the two
        cell families, without consulting the flat reserve universe.
    After: return reader/verifier label metadata for closed-motive jumps.
    """
    orders = resolver._panel_orders(assignments, cell, backend_keys)
    declared = {
        candidate.get("backend_key"): candidate
        for candidate in assignments["lentes_p34"].get("candidatos", [])
        if isinstance(candidate, dict) and isinstance(candidate.get("backend_key"), str)
    }
    options = {"lector": [], "verificador": []}
    for paper, keys in orders.items():
        for key in keys:
            candidate = declared.get(key)
            if candidate is None:
                continue
            isolated = dict(assignments)
            panel_data = dict(assignments["lentes_p34"])
            panel_data["candidatos"] = [candidate]
            isolated["lentes_p34"] = panel_data
            try:
                resolved = resolver.resolve(
                    isolated,
                    "lentes_p34",
                    backend_keys,
                )
            except (resolver.AsignacionError, resolver.SinCandidatoError):
                continue
            info = resolved["info"]
            if (
                resolver.relacion_modelos(
                    (info["familia"], info.get("model")), (author, author_model)
                )
                != "distinto"
            ):
                continue
            if (
                resolver.relacion_modelos(
                    (info["familia"], info.get("model")), (reviewer, reviewer_model)
                )
                != "distinto"
            ):
                continue
            options[paper].append(
                {
                    "backend_key": key,
                    "label": f"{info['backend']}|{info['model']}",
                    "family": info["familia"].casefold(),
                    "model": info.get("model"),
                }
            )
    return options


def _validate_lentes_against_assignment(
    planned, *, role, item, agents_json, skip_reason
):
    """Comprueba la lista prevista contra la escalera y la familia autora.

    Before: ``planned`` tiene la forma basica valida y la alta es IM/TR
        post-corte.
    During: deriva la pareja del panel y conserva la lista plana solo para
        saltos con recibo y motivo cerrado.
    After: retorna la pareja calculada o ``None`` sin mutar configuracion.
    """
    if skip_reason is not None and skip_reason not in _LENTES_PREVISTAS_SKIP_REASONS:
        raise RegistryError(
            "--lentes-previstas-motivo debe ser uno de: "
            + ", ".join(sorted(_LENTES_PREVISTAS_SKIP_REASONS)),
            RC_INVALID,
        )
    try:
        (
            _document,
            _assignments,
            panel,
            options,
        ) = _resolve_lens_panel(
            agents_json or _load_assignment_resolver().DEFAULT_AGENTS_JSON,
            item or {},
            role,
        )
    except RegistryError:
        if item is not None:
            item["familia_autor"] = "NO VERIFICABLE"
        raise
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        ImportError,
    ) as exc:
        raise RegistryError(
            f"no se pudo resolver panel P34 para --lentes-previstas: {exc}",
            RC_INVALID,
        ) from exc
    expected = [
        panel[role_name]["info"]["backend"] + "|" + panel[role_name]["info"]["model"]
        for role_name in ("revision_1", "revision_2")
    ]
    if planned is None:
        return expected
    _validate_lentes_selection(planned, options, skip_reason, expected)
    return planned


def _validate_lentes_selection(planned, options, skip_reason, expected):
    """Valida posiciones, orden y motivo de los candidatos declarados.

    Before: ``options`` contiene las dos escaleras declaradas por papel y
        ``expected`` la pareja del panel ya resuelta.
    During: compara el conjunto exacto sin motivo; con motivo cerrado exige una
        lente de cada papel, sin consultar la lista plana.
    After: retorna ``None`` o lanza ``RegistryError`` sin mutar entradas.
    """
    expected = [label.casefold() for label in expected]
    normalized_planned = [lens.strip().casefold() for lens in planned]
    if len(planned) != 2:
        raise RegistryError(
            "--lentes-previstas debe declarar la pareja del panel: "
            + json.dumps(expected, ensure_ascii=True),
            RC_INVALID,
        )
    if skip_reason is None and set(normalized_planned) != set(expected):
        raise RegistryError(
            "--lentes-previstas debe declarar la pareja del panel (dos primeras elegibles): "
            + json.dumps(expected, ensure_ascii=True),
            RC_INVALID,
        )
    if skip_reason is None:
        return
    reader = {option["label"].casefold(): option for option in options["lector"]}
    verifier = {option["label"].casefold(): option for option in options["verificador"]}
    reader_hits = [reader[label] for label in normalized_planned if label in reader]
    verifier_hits = [
        verifier[label] for label in normalized_planned if label in verifier
    ]
    if len(reader_hits) != 1 or len(verifier_hits) != 1:
        raise RegistryError(
            "--lentes-previstas debe contener una lente de lector y una de verificador",
            RC_INVALID,
        )
    resolver = _load_assignment_resolver()
    if (
        resolver.relacion_modelos(
            (reader_hits[0]["family"], reader_hits[0].get("model")),
            (verifier_hits[0]["family"], verifier_hits[0].get("model")),
        )
        != "distinto"
    ):
        raise RegistryError(
            "--lentes-previstas debe contener modelos distintos",
            RC_INVALID,
        )


def _validate_legacy_lentes(planned, *, agents_json, skip_reason):
    """Valida la escalera plana que conserva el modo ``--celda`` legacy.

    Before: la alta legacy ya declaro dos textos de lente, pero no tiene una
        familia de autor ni una celda canonica con la que resolver un panel.
    During: comprueba solo la escalera historica y permite saltos con motivo
        cerrado, sin calcular la pareja P34.
    After: acepta una pareja valida o lanza ``RegistryError`` antes de escribir.
    """
    selectable = _eligible_lens_specs(
        agents_json or _load_assignment_resolver().DEFAULT_AGENTS_JSON,
        None,
    )
    if len(selectable) < 2:
        raise RegistryError(
            "--lentes-previstas no tiene dos elegibles verificables en la escalera",
            RC_INVALID,
        )
    labels = [spec["label"].casefold() for spec in selectable]
    expected = labels[:2]
    normalized = [lens.strip().casefold() for lens in planned]
    if len(planned) != 2 or any(label not in labels for label in normalized):
        raise RegistryError(
            "--lentes-previstas debe declarar las dos primeras elegibles: "
            + json.dumps([spec["label"] for spec in selectable[:2]], ensure_ascii=True),
            RC_INVALID,
        )
    positions = [labels.index(label) for label in normalized]
    if len(set(positions)) != 2 or positions != sorted(positions):
        if skip_reason is not None:
            raise RegistryError(
                "--lentes-previstas debe conservar el orden de la escalera",
                RC_INVALID,
            )
        raise RegistryError(
            "--lentes-previstas debe declarar las dos primeras elegibles: "
            + json.dumps([spec["label"] for spec in selectable[:2]], ensure_ascii=True),
            RC_INVALID,
        )
    if normalized == expected and skip_reason is not None:
        raise RegistryError(
            "--lentes-previstas-motivo solo aplica al saltar una elegible anterior",
            RC_INVALID,
        )
    if normalized != expected and skip_reason is None:
        raise RegistryError(
            "--lentes-previstas debe declarar las dos primeras elegibles: "
            + json.dumps([spec["label"] for spec in selectable[:2]], ensure_ascii=True),
            RC_INVALID,
        )


def _validate_lentes_previstas(  # noqa: C901
    role,
    started,
    raw_value,
    *,
    item=None,
    agents_json=None,
    skip_reason=None,
):
    """Parsea y valida la declaracion de lentes prevista del alta.

    Before: ``raw_value`` es el JSON opcional recibido por ``alta`` y ``role``
        y ``started`` son los campos de la fila que aun no se ha escrito.
    During: usa ``_before_cutoff`` como unica fuente de la exencion; para IM/TR
        post-corte calcula la pareja si no se declara y valida saltos con motivo.
    After: retorna la lista declarada o la pareja calculada sin mutaciones.
    """
    if raw_value is None:
        planned = None
    else:
        try:
            planned = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RegistryError(
                "--lentes-previstas no es JSON valido; " + _LENTES_PREVISTAS_ERROR,
                RC_INVALID,
            ) from exc
        if not isinstance(planned, list) or any(
            not isinstance(lens, str) for lens in planned
        ):
            raise RegistryError(_LENTES_PREVISTAS_ERROR, RC_INVALID)

    requires_declaration = role in ("implantacion", "triaje") and not _before_cutoff(
        started
    )
    if requires_declaration:
        if planned is None:
            _author_family, author_reason = _familia_autor(item or {}, role)
            if author_reason is not None:
                if item is not None:
                    item["familia_autor"] = "NO VERIFICABLE"
                print(
                    "registry_ops: familia_autor NO VERIFICABLE ("
                    + author_reason
                    + ")",
                    file=sys.stderr,
                )
                raise RegistryError(_LENTES_PREVISTAS_ERROR, RC_INVALID)
            if skip_reason is not None:
                raise RegistryError(
                    "--lentes-previstas-motivo solo aplica al saltar una pareja declarada",
                    RC_INVALID,
                )
            return _validate_lentes_against_assignment(
                None,
                role=role,
                item=item,
                agents_json=agents_json,
                skip_reason=skip_reason,
            )
        normalized = [lens.strip().casefold() for lens in planned]
        if (
            len(planned) < 2
            or any(not lens.strip() for lens in planned)
            or len(set(normalized)) != len(normalized)
        ):
            raise RegistryError(_LENTES_PREVISTAS_ERROR, RC_INVALID)
        _author_family, author_reason = _familia_autor(item or {}, role)
        if author_reason is not None:
            if item is not None:
                item["familia_autor"] = "NO VERIFICABLE"
            print(
                "registry_ops: familia_autor NO VERIFICABLE (" + author_reason + ")",
                file=sys.stderr,
            )
            _validate_legacy_lentes(
                planned, agents_json=agents_json, skip_reason=skip_reason
            )
            return planned
        return _validate_lentes_against_assignment(
            planned,
            role=role,
            item=item,
            agents_json=agents_json,
            skip_reason=skip_reason,
        )
    return planned


def _has_veredicto(lens):
    """Indica si la lente declara un veredicto textual no vacio.

    Before: ``lens`` es una entrada de ``lentes`` sin validar.
    During: exige ``dict`` con ``veredicto`` que sea ``str`` y tenga contenido
        tras ``strip``; ``None``, numeros, objetos y solo-espacios no son
        veredicto (c-06, CO-69 ronda 7: ``str(None)`` daba "None" y pasaba).
    After: True solo con un veredicto textual util; no muta nada.
    """
    if not isinstance(lens, dict):
        return False
    veredicto = lens.get("veredicto")
    return isinstance(veredicto, str) and bool(veredicto.strip())


_CANONICAL_LENS_RE = re.compile(r"^[^|\s]+\|[^|\s]+$")
_IDENTITY_RIVAL_KEYS = ("modelo", "backend", "backend_key", "familia")
_LENS_EXAMPLE = (
    '[{"lente": "<backend>|<modelo-1>", '
    '"veredicto": "APPROVE", "fuente": "ruta/al/veredicto.md"}, '
    '{"lente": "<backend>|<modelo-2>", "veredicto": "APPROVE", '
    '"fuente": "ruta/al/veredicto2.md"}]'
)


def _identity_defect(lenses):
    """Devuelve el primer defecto de identidad canonica de las lentes.

    Before: ``lenses`` es la lista proyectada que ya contiene dos veredictos.
    During: aplica D4, D1 y D3 por elemento y despues D2 sobre todas las claves.
    After: devuelve un defecto autocontenido con indice o ``None``.
    """
    if not isinstance(lenses, list):
        return "lista de lentes invalida"
    for index, lens in enumerate(lenses):
        if not isinstance(lens, dict):
            return f"elemento {index}: debe ser un objeto"
        rival = next((key for key in _IDENTITY_RIVAL_KEYS if key in lens), None)
        if rival is not None:
            return f"elemento {index}: clave rival no permitida {rival!r}"
    normalized = []
    for index, lens in enumerate(lenses):
        value = lens.get("lente")
        if not isinstance(value, str) or not _CANONICAL_LENS_RE.fullmatch(value):
            return f"elemento {index}: lente debe tener forma backend|modelo"
        normalized.append(value.strip().casefold())
    for index, lens in enumerate(lenses):
        source = lens.get("fuente")
        if not isinstance(source, str) or not source.strip():
            return f"elemento {index}: fuente debe ser texto no vacio"
    if len(set(normalized)) < 2:
        return "elemento 1: lente duplicada; se requieren al menos dos lentes distintas"
    return None


def _identity_transition(changes, previous_status):
    """Indica si el asiento entra en el alcance de identidad de lentes.

    Before: ``changes`` contiene solo campos mutables y ``previous_status`` es
        el status de la fila leida por la proyeccion actual.
    During: detecta escritura de lentes, cambio de role o transicion a ASENTADA.
    After: devuelve ``True`` solo para las transiciones D5 exigibles.
    """
    if "lentes" in changes or "role" in changes:
        return True
    if "status" not in changes:
        return False
    previous = (
        previous_status.strip().casefold() if isinstance(previous_status, str) else ""
    )
    new_status = changes["status"]
    new = new_status.strip().casefold() if isinstance(new_status, str) else ""
    return not previous.startswith("asentada") and new.startswith("asentada")


def _validate_cell_requirements(  # noqa: C901 - cell, lens and T3 gates are one contract
    item, *, require_cell=False, settle_no_medido_motivo=None, check_identity=False
):
    """Aplica las obligaciones de celda y lentes de una sesion proyectada.

    Before: ``item`` es la sesion actual o resultante, sin mutar el registry.
    During: exige celda en IM/TR solo cuando ``require_cell`` es verdadero;
        TR altas usan los modelos y regex del checker canonico, and exige dos
        veredictos al pasar a ASENTADA en cualquier proyeccion.
    After: retorna ``None`` si conforme o lanza ``RegistryError`` rc 2.
    """
    _check_activa_status(item.get("status"))
    if require_cell and item.get("role") in ("implantacion", "triaje"):
        cell = item.get("celda")
        if not isinstance(cell, dict) or not cell:
            raise RegistryError("alta de IM/TR exige celda", RC_INVALID)
        if item.get("role") == "triaje" and "celda_asignacion" not in item:
            checker = _load_cell_checker()
            triador = cell.get("triador")
            revisor = cell.get("revisor")
            if (
                not isinstance(triador, str)
                or not triador.strip()
                or not checker.RE_TRIADOR.search(triador.casefold())
                or not isinstance(revisor, str)
                or not revisor.strip()
                or not checker.RE_REVISOR_TR.search(revisor.casefold())
            ):
                raise RegistryError(
                    "alta de triaje exige celda canonica triador/revisor", RC_INVALID
                )
    role_requires_lenses = item.get("role") in ("implantacion", "triaje")
    status = str(item.get("status", "")).strip().casefold()
    started = item.get("started")
    # CO-69 ronda 8: un `started` no textual no concede la exencion de fecha.
    before_cutoff = _before_cutoff(started)
    if role_requires_lenses and status.startswith("asentada") and not before_cutoff:
        lenses = item.get("lentes")
        if (
            not isinstance(lenses, list)
            or len(lenses) < 2
            or any(not _has_veredicto(lens) for lens in lenses)
        ):
            raise RegistryError("ASENTADA exige dos veredictos de lentes", RC_INVALID)
        if check_identity:
            defect = _identity_defect(lenses)
            if defect is not None:
                raise RegistryError(
                    "ASENTADA exige identidad canonica de lentes: "
                    f"{defect}. Ejemplo: --lentes {_LENS_EXAMPLE}",
                    RC_INVALID,
                )
        thread_id = item.get("threadId")
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise RegistryError("ASENTADA exige threadId para verificar T3", RC_INVALID)
        try:
            _t3_settled(thread_id)
            if settle_no_medido_motivo is not None:
                raise RegistryError(
                    "--settle-no-medido-motivo solo aplica si T3 no es medible",
                    RC_INVALID,
                )
        except SettlementMeasurementError:
            if (
                not isinstance(settle_no_medido_motivo, str)
                or not settle_no_medido_motivo.strip()
            ):
                raise RegistryError(
                    "T3 ilegible/no medido exige --settle-no-medido-motivo no vacio",
                    RC_INVALID,
                ) from None
            return


def _hashed_cell(
    agents_json, kind, order_id, reason, builder_thread=None, started=None
):
    """Deriva una celda y su recibo desde ``asignaciones``.

    Before: ``agents_json`` es una declaracion validada y ``kind`` es IM o TR.
    During: resuelve los puestos sin consultar ``celdas`` y congela parametros.
    After: devuelve la celda materializada y el recibo hashado de la resolucion.
    """
    resolver = _load_assignment_resolver()
    document, assignments = resolver.load_declaration(agents_json)
    backend_keys = document["ensemble_registry"]["backend_keys"]
    posts = {
        "im": ("im.builder", "im.revisor", "im.v1"),
        "tr": (
            ("tr.triador", "tr.escritor", "tr.revisor")
            if _requires_tr_escritor(started)
            else ("tr.triador", "tr.revisor")
        ),
    }[kind]
    resolved = [resolver.resolve(assignments, post, backend_keys) for post in posts]

    def label(result):
        info = result["info"]
        return f"{info['familia']} {info['model']}"

    resolution = {
        post: {
            "familia": result["info"]["familia"],
            "model": result["info"]["model"],
            "nivel": result["nivel_puesto"],
            "esfuerzo": result["info"]["esfuerzo"],
            "lanzamiento": result["info"]["lanzamiento"],
            "orden": result["orden"],
        }
        for post, result in zip(posts, resolved, strict=True)
    }
    if kind == "im":
        legacy = document["celdas"]["im"]
        revisor = resolved[1]
        nivel = revisor["nivel_puesto"]
        esfuerzo = resolver.normalize_effort(revisor["info"]["esfuerzo"])
        builder = {"name": label(resolved[0])}
        if builder_thread is not None:
            builder["threadId"] = builder_thread
        cell = {
            "builder": builder,
            "revisor": label(resolved[1]),
            "v1": label(resolved[2]),
            "nivel": nivel,
            "esfuerzo": esfuerzo,
            "cuenta": legacy["cuenta"],
            "fase": legacy["fase_aplicable"],
        }
        parameters = {
            "nivel": nivel,
            "esfuerzo": esfuerzo,
            "cuenta": legacy["cuenta"],
            "fase": legacy["fase_aplicable"],
        }
    else:
        legacy = document["celdas"]["tr"]
        cell = {
            "triador": label(resolved[0]),
            "revisor": label(resolved[-1]),
        }
        if _requires_tr_escritor(started):
            cell["escritor"] = label(resolved[1])
        parameters = {}
    receipt = {
        "hash": resolver.short_hash(assignments),
        "resolucion": {"puestos": resolution, "parametros": parameters},
        "orden": {"messageId": order_id},
        "motivo": reason,
    }
    return cell, receipt


_ESTADOS_RELEVABLES = ("ACTIVA", "PARADA", "PAUSADA", "RELEVADA", "FALLIDA")


def _alta_que_releva(data, item):
    """Decide si una alta IM/TR releva una generacion anterior.

    Before: ``data`` es el registro actual y ``item`` la nueva fila candidata.
    During: busca la predecesora inmediata, valida rol, ticket y estado
        relevable, y permite cualquier generacion desde la segunda.
    After: devuelve ``True`` solo cuando la exencion de relevo es aplicable.
    """
    code = item.get("code")
    match = re.match(r"^(IM|TR)-(\d+)-(\d+)$", code or "")
    if match is None:
        return False
    prefijo, numero, generacion_texto = match.groups()
    generacion = int(generacion_texto)
    if generacion < 2:
        return False
    predecessor = f"{prefijo}-{numero}-{generacion - 1}"
    previous = next(
        (
            row
            for row in data.get("sessions", [])
            if isinstance(row, dict) and row.get("code") == predecessor
        ),
        None,
    )
    if previous is None or previous.get("role") != item.get("role"):
        return False
    old_ticket = previous.get("ticket")
    new_ticket = item.get("ticket")
    if old_ticket is not None and new_ticket is not None:
        if not isinstance(old_ticket, str) or not isinstance(new_ticket, str):
            return False
        if old_ticket.casefold() != new_ticket.casefold():
            return False
    state_match = re.match(r"[A-Za-z_]+", str(previous.get("status", "")))
    state = state_match.group(0).upper() if state_match else ""
    return state in _ESTADOS_RELEVABLES


def _exige_asiento(path, data, item, avisos):
    """Before: alta validada y registro disponible.
    During: mide sesiones sin asentar y conserva el flujo ante ceguera.
    After: rechaza solo una atrasada y avisa una sola vez por alta si no mide.
    """
    if item["role"] not in ("implantacion", "triaje"):
        return
    if _alta_que_releva(data, item):
        return
    rechazo = causa = None
    try:
        guion = _load_asiento_relevo()
        resultado = guion.revisa(
            path.parent,
            motor_root=Path(__file__).resolve().parents[2],
            registro=data,
        )
        rechazo, causa = resultado.rechazo, resultado.causa
    except Exception as exc:
        causa = f"{type(exc).__name__}: {exc}"
    if rechazo is not None:
        raise RegistryError(rechazo, RC_INVALID)
    if causa is not None and not avisos:
        avisos.append(" ".join(causa.split()))
        print(
            "registry_ops: sesiones sin asentar NO MEDIDAS, el alta sigue: "
            + avisos[0],
            file=sys.stderr,
        )


def _handle_alta(args):
    """Valida o aplica una alta, incluyendo el gate de asentamiento.

    Before: argparse ha validado los argumentos obligatorios.
    During: genera el plan sin escribir o ejecuta la mutacion bajo lock. En
        implantacion y triaje con quota-gate-rc 3, con renuncia o sin ella,
        escribe UNA linea de AVISO en stderr por invocacion, en simulacion y
        con --apply; y con renuncia de recibo avisa una vez por invocacion;
        stdout no cambia.
    After: imprime el dict de alta o retorna rc 0; los errores usan el contrato.
        ``cadena_consulta``, ``protocolo`` y ``autoridad`` son top-level del
        registry y no se crean por sesion desde alta; asiento y reconcile los
        preservan (nunca los tocan) y close_relief.py (WOT-2026-160f, fuera de
        alcance) es quien los escribira.
    """
    if isinstance(args.status, str) and args.status.strip().casefold().startswith(
        "pausada"
    ):
        raise RegistryError(
            "alta no admite PAUSADA; usa asiento --espera sobre una fila ACTIVA",
            RC_INVALID,
        )
    path = Path(args.registry)
    registro = _read_registry(path)
    item = _session_for_alta(args, registro)
    _load_cell_checker().check_alta_cuenta(
        item,
        getattr(args, "agents_json", None),
        output=lambda message: print(message, file=sys.stderr),
    )
    avisos = []
    _exige_asiento(path, registro, item, avisos)
    if getattr(args, "quota_gate_rc", None) == 3 and args.role in (
        "implantacion",
        "triaje",
    ):
        print(
            "registry_ops: AVISO quota-gate-rc=3: cuota al 90 % o mas; "
            "el alta sigue sin renuncia obligatoria",
            file=sys.stderr,
        )
    preflight_receipt = item.get("recibo_preflight")
    waiver = (
        preflight_receipt.get("waiver") if isinstance(preflight_receipt, dict) else None
    )
    if waiver is not None:
        print(
            "registry_ops: AVISO recibo-preflight-waiver: alta sin recibo del "
            f"encargo; motivo: {' '.join(waiver.splitlines())}",
            file=sys.stderr,
        )
    if not args.apply:
        print(json.dumps(item, ensure_ascii=False, indent=2))
        return RC_OK

    def mutate(data):
        nueva = _session_for_alta(args, data)
        _exige_asiento(path, data, nueva, avisos)
        data["sessions"].append(nueva)

    _apply_change(
        path,
        Path(args.ledger),
        Path(args.roster),
        args.by,
        args.reason,
        "alta",
        f"code={args.code}",
        mutate,
        metadata=({"recibo_preflight_waiver": waiver} if waiver is not None else None),
    )
    return RC_OK


def _apply_pausa_projection(before, projected, espera, espera_tickets):  # noqa: C901
    """Decide the pause field for one projected registry row.

    Before: ``before`` is the row read before the requested transition and
        ``projected`` contains the mutable fields already projected.
    During: validates the exact PAUSADA state, role, origin, wait text, and
        ticket grammar, then writes or removes the complete pause object.
    After: returns ``projected`` with a preserved, renewed, or absent pause;
        invalid transitions raise ``RegistryError`` rc 2 without I/O.
    """
    tickets = list(espera_tickets or [])
    if tickets and espera is None:
        raise RegistryError("--espera-ticket exige --espera", RC_INVALID)
    for ticket in tickets:
        if not isinstance(ticket, str) or PAUSE_TICKET_RE.fullmatch(ticket) is None:
            raise RegistryError(f"--espera-ticket invalido: {ticket!r}", RC_INVALID)
    if espera is not None and (not isinstance(espera, str) or not espera.strip()):
        raise RegistryError("--espera no puede estar vacio", RC_INVALID)

    status = projected.get("status")
    normalized = status.strip().casefold() if isinstance(status, str) else ""
    if normalized.startswith("pausada"):
        if status != "PAUSADA":
            raise RegistryError("PAUSADA debe ser exactamente PAUSADA", RC_INVALID)
        if projected.get("role") not in ("implantacion", "triaje"):
            raise RegistryError("PAUSADA exige role implantacion o triaje", RC_INVALID)
        old_status = before.get("status")
        old_exact = old_status if isinstance(old_status, str) else ""
        if not (
            _IS_ACTIVA(old_status) or old_exact == "PARADA" or old_exact == "PAUSADA"
        ):
            raise RegistryError(
                "PAUSADA solo puede venir de ACTIVA, PARADA o PAUSADA", RC_INVALID
            )
        if espera is None:
            if old_exact != "PAUSADA":
                raise RegistryError("PAUSADA exige --espera", RC_INVALID)
            return projected
        projected["pausa"] = {
            "espera": espera.strip(),
            "tickets": tickets,
            "desde": _now(),
        }
        return projected
    if espera is not None:
        raise RegistryError("--espera solo puede usarse con PAUSADA", RC_INVALID)
    projected.pop("pausa", None)
    return projected


def _handle_asiento(args):  # noqa: C901 - valida la proyeccion dry-run y apply
    """Valida o aplica cambios de transicion permitidos.

    Before: ``args`` identifica un code y puede contener campos mutables.
    During: exige primero al menos un campo mutable; por tanto, si faltan ambos
        campos y el code tampoco existe, prevalece rc 2 sobre rc 4. Luego calcula
        pares viejo/nuevo o modifica solo los campos permitidos.
    After: imprime el plan o deja registry/ledger consistentes bajo lock.
    """
    changes = {
        field: getattr(args, field)
        for field in MUTABLE_FIELDS
        if getattr(args, field) is not None
    }
    if "role" in changes:
        _validate_role(changes["role"])
    if not changes and args.espera is None and not args.espera_ticket:
        raise RegistryError("asiento sin campos a cambiar", RC_INVALID)
    if args.status == "PAUSADA" and args.espera is None:
        raise RegistryError("PAUSADA exige --espera", RC_INVALID)

    def project(before):
        """Project mutable asiento fields and apply the pause decision.

        Before: ``before`` is the row read for this asiento projection.
        During: copy only requested mutable fields, validate their typed values,
            then decide the complete ``pausa`` field.
        After: return the projected row without mutating ``before``.
        """
        projected = dict(before)
        for field, value in changes.items():
            if field == "lentes":
                value = _parse_json_field(value, field, list)
            elif field in EVIDENCIA_OCIOSO_FIELDS:
                value = _parse_json_field(value, field, dict)
                _validate_evidencia_ocioso(field, value)
            projected[field] = value
        _apply_pausa_projection(before, projected, args.espera, args.espera_ticket)
        return projected

    path = Path(args.registry)
    if not args.apply:
        item = _require_session(_read_registry(path), args.code)
        _reject_live_reporta_a(item, changes)
        projected = project(item)
        if "status" in changes:
            _check_cierre_no_canonico(
                projected["role"], changes["status"], projected.get("started")
            )
        _validate_cell_requirements(
            projected,
            settle_no_medido_motivo=args.settle_no_medido_motivo,
            check_identity=_identity_transition(changes, item.get("status")),
        )
        plan = {
            "code": args.code,
            "cambios": {
                field: [item.get(field), value] for field, value in changes.items()
            },
        }
        if item.get("pausa") != projected.get("pausa"):
            plan["cambios"]["pausa"] = [
                item.get("pausa"),
                projected.get("pausa"),
            ]
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return RC_OK

    item = _require_session(_read_registry(path), args.code)
    _reject_live_reporta_a(item, changes)
    projected = project(item)
    if "status" in changes:
        _check_cierre_no_canonico(
            projected["role"], changes["status"], projected.get("started")
        )
    _validate_cell_requirements(
        projected,
        settle_no_medido_motivo=args.settle_no_medido_motivo,
        check_identity=_identity_transition(changes, item.get("status")),
    )

    def mutate(data):
        item = _require_session(data, args.code)
        _reject_live_reporta_a(item, changes)
        projected = project(item)
        if "status" in changes:
            _check_cierre_no_canonico(
                projected["role"], changes["status"], projected.get("started")
            )
        _validate_cell_requirements(
            projected,
            settle_no_medido_motivo=args.settle_no_medido_motivo,
            check_identity=_identity_transition(changes, item.get("status")),
        )
        for field, value in projected.items():
            if field in changes:
                item[field] = value
        if "pausa" in projected:
            item["pausa"] = projected["pausa"]
        elif "pausa" in item:
            del item["pausa"]

    detail = f"code={args.code} campos={sorted(changes)}"
    if args.espera is not None:
        detail = f"code={args.code} campos={sorted(set(changes) | {'pausa'})}"
        pause = projected.get("pausa", {})
        tickets = ",".join(pause.get("tickets", [])) or "-"
        detail += (
            f" espera={json.dumps(pause.get('espera'), ensure_ascii=False)}"
            f" tickets={tickets}"
        )
    if args.settle_no_medido_motivo is not None:
        detail += (
            f" escape=settle-no-medido-motivo:{args.settle_no_medido_motivo.strip()}"
        )
    _apply_change(
        path,
        Path(args.ledger),
        Path(args.roster),
        args.by,
        args.reason,
        "asiento",
        detail,
        mutate,
    )
    return RC_OK


def _validated_suite_motive(args):
    """Return the non-empty suite override motive from argparse."""
    motive = getattr(args, "force_rotacion_con_suite_viva", None)
    if motive is None:
        return None
    if not motive.strip():
        raise RegistryError(
            "--force-rotacion-con-suite-viva requiere un motivo no vacio",
            RC_INVALID,
        )
    return motive.strip()


def _start_relevo(args):
    """Atomically gate R6 and write the handoff marker for apply mode."""
    try:
        paths = _coordination.resolve_flight_coordination_paths(
            Path(args.registry).parent
        )
    except _coordination.CoordinationUnresolvedError as exc:
        raise RegistryError(str(exc), RC_LOCK) from exc
    if not _coordination.acquire_relevo_suite_mutex(paths.relevo_suite_mutex):
        raise RegistryError("mutex de coordinacion no disponible", RC_LOCK)
    try:
        holder = _coordination.read_live_cross_worktree_holder(
            paths.cross_worktree_lock
        )
        override = None
        if (
            holder is not None
            and holder.worktree != str(paths.worktree_root)
            and _coordination.is_suite_lock_blocking(holder)
        ):
            motive = _validated_suite_motive(args)
            if motive is None:
                raise RegistryError(
                    "suite canonica viva: "
                    f"pid={holder.pid}, worktree={holder.worktree}",
                    RC_LOCK,
                )
            override = _coordination.build_override(motive, args.by)
        existing = _coordination.read_live_relevo_holder(paths.relevo_lock)
        if existing is not None and existing.pid != os.getpid():
            raise RegistryError(
                f"relevo ya en curso: pid={existing.pid}, fase={existing.phase}",
                RC_LOCK,
            )
        paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
        paths.relevo_lock.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_at": _now(),
                    "phase": "traspaso",
                    "operation": "registry_ops.traspaso",
                    "worktree": str(paths.worktree_root),
                    "actor": args.by,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return paths, override
    finally:
        _coordination.release_relevo_suite_mutex(paths.relevo_suite_mutex)


def _finish_relevo(paths):
    """Remove this process's handoff marker and report every close failure.

    Before: ``paths`` contains the suite mutex and handoff marker paths.
    During: acquire the mutex, inspect/delete the owned marker, and always try
        to release the mutex while accumulating OSError paths.
    After: return normally on success or an unavailable mutex; otherwise raise
        ``RelevoFinishError`` with every observed failure.
    """
    try:
        acquired = _coordination.acquire_relevo_suite_mutex(paths.relevo_suite_mutex)
    except OSError as exc:
        raise RelevoFinishError([(str(paths.relevo_suite_mutex), str(exc))]) from exc
    if not acquired:
        print(
            f"no se pudo tomar el mutex final; queda el marcador {paths.relevo_lock}",
            file=sys.stderr,
        )
        return
    failures = []
    try:
        try:
            holder = _coordination.read_live_relevo_holder(paths.relevo_lock)
            if holder is not None and holder.pid == os.getpid():
                try:
                    paths.relevo_lock.unlink(missing_ok=True)
                except OSError as exc:
                    failures.append((str(paths.relevo_lock), str(exc)))
        except OSError as exc:
            failures.append((str(paths.relevo_lock), str(exc)))
    finally:
        try:
            _coordination.release_relevo_suite_mutex(paths.relevo_suite_mutex)
        except OSError as exc:
            failures.append((str(paths.relevo_suite_mutex), str(exc)))
    if failures:
        raise RelevoFinishError(failures)


def _handle_traspaso(args, forced_suite_override=None, written=None):  # noqa: C901
    """Inventory or atomically reassign selected live IM/TR rows.

    Before: ``args`` names two distinct CO codes, a registry, and audit
        metadata; apply mode also supplies a roster that can pass the common
        operational gate.
    During: select canonical ACTIVA/PAUSADA IM/TR rows reporting to ``--de``, optionally
        filtered by puesto or codigo. A dry-run prints a tabular inventory;
        apply mutates every selected row in one registry write and emits one
        registry ledger line per row.
        PAUSADA sessions are exempt from avisos and marked in their transfer detail.
    After: dry-run leaves every byte untouched; apply stores ``--a`` as a CO
        code (never a threadId), preserving settled and foreign rows.
    """
    if (
        not isinstance(args.de, str)
        or not args.de.startswith("CO-")
        or not isinstance(args.a, str)
        or not args.a.startswith("CO-")
        or args.de == args.a
    ):
        raise RegistryError(
            "traspaso exige dos codigos CO distintos en --de y --a",
            RC_INVALID,
        )
    path = Path(args.registry)
    data = _read_registry(path)
    candidates = _select_transfer_sessions(
        data, args.de, args.a, args.puesto, args.codigo
    )
    aviso_states = _traspaso_aviso_states(
        candidates,
        args.a,
        Path(args.comms_ledger) if args.comms_ledger is not None else None,
        args.sin_aviso,
        args.apply,
    )
    if not args.apply:
        columns = ["codigo", "threadId", "reporta_a", "status", "mensaje_id"]
        if args.comms_ledger is not None:
            columns.append("aviso")
        print("\t".join(columns))
        for item in candidates:
            row = [
                str(item.get("code", "")),
                str(item.get("threadId", "")),
                str(item.get("reporta_a", "")),
                str(item.get("status", "")),
                f"traspaso-{item['code']}-{args.a}",
            ]
            if args.comms_ledger is not None:
                row.append(aviso_states[item["code"]])
            print("\t".join(row))
        return RC_OK
    if not candidates:
        puestos = set(args.puesto or ())
        label = next(iter(puestos)) if puestos in ({"IM"}, {"TR"}) else "IM/TR"
        print(f"traspaso: no hay {label} vivas que reporten a {args.de}")
        return RC_OK

    details = []

    def mutate(registry):
        for code, state in aviso_states.items():
            if state == "EXENTO" and code not in args.sin_aviso:
                current_item = _find_session(registry, code)
                if current_item is None or current_item.get("status") != "PAUSADA":
                    raise RegistryError(
                        f"traspaso: {code} ya no esta PAUSADA", RC_INVALID
                    )
        current = _select_transfer_sessions(
            registry, args.de, args.a, args.puesto, args.codigo
        )
        for item in current:
            code = item["code"]
            item["reporta_a"] = args.a
            detail = (
                f"code={code} reporta_a {args.de} -> {args.a} "
                f"mensaje_id=traspaso-{code}-{args.a}"
            )
            if item.get("status") == "PAUSADA" or aviso_states.get(code) == "EXENTO":
                detail += " aviso=EXENTO"
            details.append(detail)

    _apply_change(
        path,
        Path(args.ledger),
        Path(args.roster),
        args.by,
        args.reason,
        "traspaso",
        lambda _data: details,
        mutate,
        metadata=(
            {"forced_suite_override": forced_suite_override}
            if forced_suite_override is not None
            else None
        ),
    )
    if written is not None:
        written.extend(details)
    return RC_OK


def _run_traspaso_apply(args):
    """Run apply mode while preserving the original error over finalization.

    Before: ``args`` has passed parser and path-collision validation.
    During: run the transfer, then finalize the relevo marker independently;
        distinguish written rows from an empty candidate set.
    After: return the transfer rc, or raise the transfer/finalization error
        according to the registry_ops rc-6 contract.
    """
    paths, override = _start_relevo(args)
    written = []
    operation_error = None
    result = RC_OK
    try:
        result = _handle_traspaso(args, override, written=written)
    except BaseException as exc:
        operation_error = exc
    finally_error = None
    try:
        _finish_relevo(paths)
    except Exception as exc:
        finally_error = exc
    if operation_error is not None:
        if finally_error is not None:
            print(f"fallo al finalizar el traspaso: {finally_error}", file=sys.stderr)
        raise operation_error
    if finally_error is not None:
        if written:
            failures = (
                finally_error.failures
                if isinstance(finally_error, RelevoFinishError)
                else [("cierre del relevo", str(finally_error))]
            )
            detail = "; ".join(f"{filename}: {cause}" for filename, cause in failures)
            raise RegistryError(
                f"el traspaso ESTA ESCRITO en {Path(args.registry)}, no lo repitas; "
                f"fallo el cierre: {detail}; mira si queda ese fichero y si su pid sigue vivo",
                RC_LOCK_RELEASE,
            ) from finally_error
        print(
            f"traspaso sin candidatas; fallo al finalizar: {finally_error}",
            file=sys.stderr,
        )
    return result


def _handle_nota(args):
    """Valida o aplica una nota reemplazando o concatenando su valor.

    Before: exactamente uno de ``nota`` y ``started_nota`` esta presente.
    During: determina el campo y calcula el valor nuevo con el separador literal.
    After: imprime el plan o persiste solo el campo de nota seleccionado.
    """
    selected = [
        (field, getattr(args, field))
        for field in ("nota", "started_nota")
        if getattr(args, field) is not None
    ]
    if len(selected) != 1:
        raise RegistryError(
            "nota exige exactamente uno de --nota o --started-nota", RC_INVALID
        )
    field, value = selected[0]
    path = Path(args.registry)
    if not args.apply:
        item = _require_session(_read_registry(path), args.code)
        old = item.get(field)
        new = value if old is None or not args.append else f"{old} | {value}"
        print(
            json.dumps(
                {
                    "code": args.code,
                    "campo": field,
                    "valor_viejo": old,
                    "valor_nuevo": new,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return RC_OK

    def mutate(data):
        item = _require_session(data, args.code)
        old = item.get(field)
        item[field] = value if old is None or not args.append else f"{old} | {value}"

    detail = (
        f"code={args.code} campo={field} modo={'append' if args.append else 'replace'}"
    )
    _apply_change(
        path,
        Path(args.ledger),
        Path(args.roster),
        args.by,
        args.reason,
        "nota",
        detail,
        mutate,
    )
    return RC_OK


def _read_snapshot(path):
    """Lee y valida el snapshot T3 de reconcile.

    Before: ``path`` apunta a un JSON candidato a snapshot.
    During: exige una lista de diccionarios con los seis campos obligatorios y
        rechaza ``threadId`` duplicados dentro del propio snapshot.
    After: retorna la lista validada; JSON ilegible, forma incorrecta, campo
        ausente o duplicado producen rc 2. El rechazo de duplicados es una
        decision de ambiguedad del snapshot, no un requisito literal del DoD.
    """
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RegistryError(f"snapshot ilegible: {path}", RC_INVALID) from exc
    if not isinstance(snapshot, list):
        raise RegistryError("snapshot invalido: debe ser una lista", RC_INVALID)
    seen = []
    for entry in snapshot:
        if not isinstance(entry, dict) or any(
            field not in entry for field in SNAPSHOT_FIELDS
        ):
            raise RegistryError(
                "snapshot invalido: faltan campos obligatorios", RC_INVALID
            )
        if entry["threadId"] is None or entry["threadId"] == "":
            raise RegistryError("snapshot invalido: threadId nulo o vacio", RC_INVALID)
        if entry["threadId"] in seen:
            raise RegistryError(
                f"snapshot invalido: threadId duplicado={entry['threadId']}", RC_INVALID
            )
        seen.append(entry["threadId"])
    return snapshot


def _validate_reconcile_registry(data):
    """Rechaza threadId no nulos duplicados antes del emparejamiento.

    Before: ``data`` es un registry validado por ``_read_registry``.
    During: recorre las sesiones y cuenta solo ``threadId`` presentes; un
        duplicado vuelve ambiguo el emparejamiento por diccionario.
    After: retorna ``None`` si es univoco o lanza rc 2 con el ``threadId``
        repetido.
    """
    seen_threads = set()
    for item in data["sessions"]:
        thread_id = item.get("threadId")
        if thread_id is None:
            continue
        if thread_id in seen_threads:
            raise RegistryError(
                f"registry invalido: threadId duplicado={thread_id}", RC_INVALID
            )
        seen_threads.add(thread_id)


def _reconcile_plan(data, snapshot):
    """Calcula el plan de reconcile sin mutar el registry.

    Before: ``data`` y ``snapshot`` han pasado sus validadores respectivos.
    During: empareja por ``threadId``; compara ``status`` contra el status
        anotado y los otros cuatro campos contra su clave overlay ``t3_<campo>``.
        ``status`` se reporta, pero nunca se escribe, y el apply proyecta el
        snapshot al overlay con prefijo ``t3_``.
    After: retorna actualizaciones y las dos listas de no-emparejados, sin crear
        sesiones ni descartar campos desconocidos; los nombres de los cambios
        siguen siendo los nombres del snapshot.
    """
    sessions_by_thread = {
        item.get("threadId"): item for item in data["sessions"] if item.get("threadId")
    }
    snapshot_by_thread = {entry["threadId"]: entry for entry in snapshot}
    updates = []
    for entry in snapshot:
        item = sessions_by_thread.get(entry["threadId"])
        if item is None:
            continue

        def current_value(field, item=item):
            """Valor del registry contra el que se compara cada campo del snapshot.

            Before: ``item`` es una sesion emparejada y ``field`` un nombre de
                snapshot en ``RECONCILE_FIELDS``.
            During: ``status`` se compara contra el status anotado de la sesion;
                los otros cuatro campos contra su clave overlay ``t3_<campo>``
                que es quien aplica el reconcile.
            After: retorna el valor actual sin mutar nada.
            """
            if field == "status":
                return item.get("status")
            return item.get(T3_OVERLAY_FIELDS[field])

        changes = {}
        for field in RECONCILE_FIELDS:
            actual = current_value(field)
            if actual != entry[field]:
                changes[field] = [actual, entry[field]]
        updates.append(
            {
                "code": item["code"],
                "threadId": entry["threadId"],
                "cambios": changes,
            }
        )
    return {
        "actualizaciones": updates,
        "snapshot_sin_match": [
            entry["threadId"]
            for entry in snapshot
            if entry["threadId"] not in sessions_by_thread
        ],
        "registry_sin_actualizar": [
            item["code"]
            for item in data["sessions"]
            if item.get("threadId") not in snapshot_by_thread
        ],
    }


def _handle_reconcile(args):
    """Valida o aplica reconcile contra un snapshot T3.

    Before: ``args`` contiene registry, snapshot, metadatos y, para apply,
        roster. Dry-run no lee ni valida el roster.
    During: construye un plan por ``threadId`` o aplica los cinco campos del
        snapshot al overlay con prefijo ``t3_`` bajo el pipeline comun de gate,
        ledger, lock, backups y escritura atomica; ``status`` se reporta como
        discrepancia pero el status anotado nunca se escribe.
        Un snapshot invalido se valida antes del gate de roster, por lo que
        snapshot invalido + roster bloqueado devuelve rc 2.
    After: imprime el plan en dry-run o persiste el resultado con rc 0; los
        errores de snapshot, roster, lock o I/O usan el contrato global.
        ``actualizadas`` cuenta todas las sesiones emparejadas, incluso cuando
        sus cinco valores ya coinciden y ``cambios`` queda vacio.
    """
    path = Path(args.registry)
    if not args.apply:
        data = _read_registry(path)
        _validate_reconcile_registry(data)
        snapshot = _read_snapshot(args.snapshot)
        print(json.dumps(_reconcile_plan(data, snapshot), ensure_ascii=False, indent=2))
        return RC_OK

    snapshot = _read_snapshot(args.snapshot)
    counts = {
        "actualizadas": 0,
        "sin_match": 0,
        "sin_actualizar": 0,
        "status_discrepancias": 0,
    }

    def mutate(data):
        _validate_reconcile_registry(data)
        plan = _reconcile_plan(data, snapshot)
        counts["actualizadas"] = len(plan["actualizaciones"])
        counts["sin_match"] = len(plan["snapshot_sin_match"])
        counts["sin_actualizar"] = len(plan["registry_sin_actualizar"])
        by_thread = {entry["threadId"]: entry for entry in snapshot}
        for update in plan["actualizaciones"]:
            item = _find_session(data, update["code"])
            entry = by_thread[update["threadId"]]
            if item.get("status") != entry["status"]:
                counts["status_discrepancias"] += 1
            for field in RECONCILE_FIELDS:
                item[T3_OVERLAY_FIELDS[field]] = entry[field]

    def detail(_data):
        return (
            f"actualizadas={counts['actualizadas']} snapshot={args.snapshot} "
            f"sin_match={counts['sin_match']} sin_actualizar={counts['sin_actualizar']} "
            f"status_discrepancias={counts['status_discrepancias']}"
        )

    _apply_change(
        path,
        Path(args.ledger),
        Path(args.roster),
        args.by,
        args.reason,
        "reconcile",
        detail,
        mutate,
    )
    return RC_OK


def _add_common(parser, writes=True):
    """Anade opciones comunes del CLI.

    Before: ``parser`` es un subparser de argparse.
    During: registra rutas y metadatos de mutacion.
    After: retorna ``parser`` para facilitar la construccion del parser.
    """
    parser.add_argument("--registry", required=True)
    parser.add_argument("--ledger", default=None)
    parser.add_argument("--roster", default=None)
    if writes:
        parser.add_argument("--by", required=True)
        parser.add_argument("--reason", required=True)
        parser.add_argument(
            "--force-rotacion-con-suite-viva",
            type=_non_empty_motive,
            metavar="MOTIVO",
            default=None,
            help="Permite operar con suite viva registrando el motivo.",
        )
    parser.add_argument("--apply", action="store_true")
    return parser


def _parser():
    """Construye el parser de los cinco subcomandos del CLI.

    Before: no requiere estado externo.
    During: registra flags obligatorios, opcionales y campos mutables.
    After: retorna un ``ArgumentParser`` listo para parsear.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    alta = _add_common(commands.add_parser("alta"))
    alta.add_argument("--code", required=True)
    alta.add_argument("--role", required=True)
    alta.add_argument("--slot", required=True)
    alta.add_argument("--thread-id", dest="thread_id", required=True)
    alta.add_argument("--started", required=True)
    alta.add_argument("--status", required=True)
    alta.add_argument("--agents-json", dest="agents_json", default=None)
    alta.add_argument("--recibo-preflight", dest="recibo_preflight", default=None)
    alta.add_argument("--documento", dest="documento", default=None)
    alta.add_argument(
        "--recibo-preflight-waiver",
        dest="recibo_preflight_waiver",
        default=None,
    )
    alta.add_argument("--celda-de", choices=("im", "tr"), default=None)
    alta.add_argument("--orden-message-id", dest="orden_message_id", default=None)
    alta.add_argument("--motivo", default=None)
    alta.add_argument("--builder-thread-id", dest="builder_thread_id", default=None)
    alta.add_argument("--lentes-previstas", dest="lentes_previstas", default=None)
    alta.add_argument(
        "--lentes-previstas-motivo",
        dest="lentes_previstas_motivo",
        choices=tuple(sorted(_LENTES_PREVISTAS_SKIP_REASONS)),
        default=None,
    )
    alta.add_argument(
        "--quota-gate-rc",
        dest="quota_gate_rc",
        type=int,
        choices=(0, 3, 4, 5, 9),
        default=None,
    )
    alta.add_argument("--quota-gate-waiver", dest="quota_gate_waiver", default=None)
    for flag in OPTIONAL_FIELDS:
        alta.add_argument("--" + flag.replace("_", "-"), dest=flag, default=None)
    asiento = _add_common(commands.add_parser("asiento"))
    asiento.add_argument("--code", required=True)
    for field in MUTABLE_FIELDS:
        asiento.add_argument("--" + field.replace("_", "-"), dest=field, default=None)
    asiento.add_argument("--espera", default=None)
    asiento.add_argument("--espera-ticket", action="append", default=None)
    asiento.add_argument("--settle-no-medido-motivo", default=None)
    traspaso = _add_common(commands.add_parser("traspaso"))
    traspaso.add_argument("--de", required=True)
    traspaso.add_argument("--a", required=True)
    selector = traspaso.add_mutually_exclusive_group()
    selector.add_argument(
        "--puesto",
        action="append",
        choices=("IM", "TR"),
        default=None,
        help="filtra por puesto IM o TR",
    )
    selector.add_argument(
        "--codigo",
        action="append",
        default=None,
        help="selecciona codigos concretos",
    )
    traspaso.add_argument("--comms-ledger", default=None)
    traspaso.add_argument("--sin-aviso", action="append", default=[])
    nota = _add_common(commands.add_parser("nota"))
    nota.add_argument("--code", required=True)
    nota.add_argument("--nota", default=None)
    nota.add_argument("--started-nota", dest="started_nota", default=None)
    nota.add_argument("--append", action="store_true")
    reconcile = _add_common(commands.add_parser("reconcile"))
    reconcile.add_argument("--snapshot", required=True)
    return parser


def _check_path_collisions(args):
    """Rechaza rutas efectivas que apuntan al mismo fichero.

    Before: ``args`` contiene las rutas ya resueltas por ``main`` y el
        subcomando seleccionado.
    During: incluye ``--roster`` siempre que se aporte (con o sin ``--apply``),
        compara rutas normalizadas y, cuando ambas existen, confirma la
        identidad física con ``samefile``.
    After: retorna ``None`` si no hay colisiones o lanza ``RegistryError``
        con ``RC_INVALID`` nombrando ambos flags y sus rutas.
    """
    paths = [("--registry", args.registry), ("--ledger", args.ledger)]
    if args.roster is not None:
        paths.append(("--roster", args.roster))
    if args.command == "reconcile":
        paths.append(("--snapshot", args.snapshot))

    def collides(left, right):
        left_path = Path(left)
        right_path = Path(right)
        if os.path.normcase(str(left_path.resolve())) == os.path.normcase(
            str(right_path.resolve())
        ):
            return True
        if left_path.exists() and right_path.exists():
            try:
                return os.path.samefile(left_path, right_path)
            except OSError:
                return False
        return False

    for index, (left_flag, left_path) in enumerate(paths):
        for right_flag, right_path in paths[index + 1 :]:
            if collides(left_path, right_path):
                raise RegistryError(
                    f"rutas en colision: {left_flag}={left_path} y "
                    f"{right_flag}={right_path}",
                    RC_INVALID,
                )


def main(argv=None):
    """Parsea y ejecuta una operacion de registry_ops.

    Before: ``argv`` contiene un subcomando y ``--registry`` explicito.
    During: exige roster para apply, resuelve el ledger por defecto y despacha
        alta, asiento, nota o reconcile.
    After: retorna exactamente uno de los siete codigos documentados; imprime
        los errores operativos en stderr. Args malformados para argparse terminan
        en SystemExit(2) emitido por argparse mismo, antes de este contrato; no
        es uno de los siete codigos de arriba. El codigo 6 indica que la mutacion
        se aplico y el registry quedo escrito, pero fallo un paso posterior al
        commit (cierre del ledger o liberacion del lock), nombrado en stderr.
        Incluye el final del traspaso: soltar el marcador o el mutex del relevo
        con las filas ya escritas.
        El codigo 7 indica que el registry no cambio tras agotar reintentos de
        reemplazo; la fila quedo en el libro y repetir es seguro.
    """
    args = _parser().parse_args(argv)
    if args.apply and not args.roster:
        print("registry_ops: --apply requiere --roster", file=sys.stderr)
        return RC_INVALID
    args.ledger = args.ledger or str(
        Path(args.registry).parent / "registry_changes.jsonl"
    )
    try:
        _check_path_collisions(args)
        if args.command == "alta":
            return _handle_alta(args)
        if args.command == "asiento":
            return _handle_asiento(args)
        if args.command == "traspaso":
            if not args.apply:
                return _handle_traspaso(args)
            return _run_traspaso_apply(args)
        if args.command == "nota":
            return _handle_nota(args)
        return _handle_reconcile(args)
    except RegistryError as exc:
        print(f"registry_ops: {exc}", file=sys.stderr)
        return exc.code
    except (OSError, TypeError, ValueError) as exc:
        print(f"registry_ops: I/O: {exc}", file=sys.stderr)
        return RC_INVALID


if __name__ == "__main__":
    sys.exit(main())
