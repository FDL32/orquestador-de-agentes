"""Carga y resuelve la declaracion de asignaciones del vuelo.

``PUESTOS`` conserva ``tr.escritor`` como alias de ``tr.triador`` para
compatibilidad historica; ambos nombres se resuelven desde la entrada canonica.
"""

import argparse
import copy
import datetime
import functools
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path


NIVELES = ("base", "medio", "alto", "premium")
EFFORT_NORMALIZADO = {
    "low": "bajo",
    "medium": "medio",
    "high": "alto",
    "xhigh": "maximo",
    "max": "maximo",
}
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
# ``tr.triador`` es la identidad canonica; ``tr.escritor`` conserva el nombre
# historico como alias de compatibilidad para recibos y celdas ya emitidos.
PUESTO_ALIASES = {"tr.escritor": "tr.triador"}
PUESTOS = (
    "co",
    "co_destino",
    "co_subagentes",
    "supervisora",
    "im.builder",
    "im.revisor",
    "im.subagentes",
    "tr.triador",
    "tr.escritor",
    "tr.revisor",
    "tr.subagentes",
    "lentes_p34",
    "bucle_retro",
    "analisis",
    "bucle_consulta",
)
# Sus candidatos valen todos por igual: el primero no es preferente.
PUESTOS_SIN_ORDEN = frozenset({"bucle_consulta"})
# Puestos que ya no existen y que usar en su lugar; guard_model_level lleva copia.
PUESTOS_RETIRADOS = {
    "im.v1": (
        "im.v1 esta retirado: el diff previo al commit lo revisa im.revisor, "
        "y una lente se lanza con puesto=lentes_p34"
    ),
    "lente_de_cierre": (
        "lente_de_cierre esta retirado: una lente se lanza con puesto=lentes_p34"
    ),
}
CLAVES_NO_DERIVADAS = {
    "role_models.REVISOR": "mimo lo fija test_agents_json_model_levels y role_mapping.revisor lo ata (test_loop_registry_coherence) y luna chocaria con check_role_models_distinct",
    "role_models.MANAGER": "null por contrato 098b / sin puesto equivalente",
    "role_assignments.MANAGER": "null por contrato 098b / sin puesto equivalente",
    "role_assignments.SUPERVISOR": "default es un centinela",
}
RAIZ_MOTOR = Path(__file__).resolve().parents[2]
DEFAULT_AGENTS_JSON = RAIZ_MOTOR / ".agent" / "config" / "agents.json"
ROTACION_DUENA = "coordinadora del vuelo"
PANEL_RESERVE_CHAINS = tuple(
    f"{celda}.{papel}" for celda in ("im", "tr") for papel in ("lector", "verificador")
)
MODEL_LAUNCH_OPTIONS_PATH = (
    Path(__file__).resolve().parents[2]
    / ".agent"
    / "config"
    / "model_launch_options.json"
)
# Orden de esfuerzo medido por los proveedores (WOT-2026-390a); el registro
# traduce a este vocabulario via REGISTRO_A_TOPE antes de buscar en el snapshot.
EFFORT_RANK = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
REGISTRO_A_TOPE = {"bajo": "low", "medio": "medium", "alto": "high", "maximo": "max"}
CADUCIDAD_RECIBO_S = 7200
MOTIVOS_RECIBO = frozenset({"sin_cupo", "caida", "gate", "familia_autor"})
# Se sube cuando cambia como se deriva un recibo sin cambiar el panel.
REGLA_RESOLUCION = 2
LINEAS_POR_FAMILIA = {
    "claude": ("sonnet", "opus", "haiku", "fable"),
}


def linea_modelo(familia, modelo):
    """Before: familia y modelo proceden del registro de identidades.
    During: normaliza un prefijo de transporte y casa el nombre completo contra
        la tabla cerrada de lineas, admitiendo solo sufijos numericos.
    After: devuelve ``""`` para una familia sin tabla, la linea canonica para
        un modelo conocido o ``None`` cuando la linea no se puede identificar.
    """
    lineas = LINEAS_POR_FAMILIA.get(
        familia.casefold() if isinstance(familia, str) else ""
    )
    if lineas is None:
        return ""
    if not isinstance(modelo, str) or not modelo.strip():
        return None
    nombre = modelo.strip().split("/", 1)[-1].casefold()
    patron = rf"(?:claude-)?({'|'.join(lineas)})(?:-\d+)*"
    match = re.fullmatch(patron, nombre)
    return match.group(1) if match else None


def relacion_modelos(a, b):
    """Before: ``a`` y ``b`` son parejas ``(familia, modelo)``.
    During: compara primero familias y despues la linea declarada, sin usar
        subcadenas ni el backend de transporte.
    After: devuelve ``distinto``, ``mismo`` o ``no_verificable``.
    """
    familia_a = a[0].casefold() if isinstance(a[0], str) else ""
    familia_b = b[0].casefold() if isinstance(b[0], str) else ""
    if familia_a != familia_b:
        return "distinto"
    linea_a = linea_modelo(familia_a, a[1])
    linea_b = linea_modelo(familia_b, b[1])
    if linea_a is None or linea_b is None:
        return "no_verificable"
    return "mismo" if linea_a == linea_b else "distinto"


def laboratorio(familia, backend_keys):
    """Before: ``backend_keys`` contiene el registro de backends.
    During: recoge los laboratorios declarados para una familia normalizada.
    After: devuelve el laboratorio unico o ``None`` si falta o es ambiguo.
    """
    wanted = familia.casefold() if isinstance(familia, str) else ""
    labs = {
        entry.get("lab")
        for entry in backend_keys.values()
        if isinstance(entry, dict)
        and isinstance(entry.get("family"), str)
        and entry["family"].casefold() == wanted
        and isinstance(entry.get("lab"), str)
        and entry["lab"].strip()
    }
    return next(iter(labs)) if len(labs) == 1 else None


def normalize_effort(value):
    """Before: ``value`` es el esfuerzo de un candidato. During: traduce alias del proveedor. After: devuelve vocabulario de registro o el valor original."""
    if not isinstance(value, str):
        return value
    return EFFORT_NORMALIZADO.get(value.casefold(), value)


def _load_model_launch_options(path=MODEL_LAUNCH_OPTIONS_PATH):
    """Before: path apunta al snapshot offline de opciones de esfuerzo. During: lo carga sin tocar red. After: devuelve dict o None si falta o es ilegible."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _snapshot_is_stale(measured_at, stale_after_days, now=None):
    """Before: measured_at y stale_after_days vienen del snapshot. During: compara contra la fecha actual. After: True si caduco o los datos son invalidos."""
    if not isinstance(measured_at, str) or not isinstance(
        stale_after_days, (int, float)
    ):
        return True
    try:
        measured = datetime.datetime.fromisoformat(measured_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    reference = now or datetime.datetime.now(datetime.timezone.utc)
    if measured.tzinfo is None:
        measured = measured.replace(tzinfo=datetime.timezone.utc)
    return (reference - measured) > datetime.timedelta(days=stale_after_days)


def derive_effort_option(effort_registro, backend, model, snapshot=None, now=None):
    """Before: un candidato backend_key declara esfuerzo de registro, backend y model. During: busca la entrada del snapshot offline y deriva la opcion efectiva sin superar el esfuerzo pedido. After: devuelve {'estado': 'fijable', 'id':.., 'value':..} o {'estado': 'esfuerzo_no_fijable'|'esfuerzo_no_medido', 'motivo':..}."""
    if snapshot is None:
        snapshot = _load_model_launch_options()
    if not isinstance(snapshot, dict):
        return {"estado": "esfuerzo_no_medido", "motivo": "snapshot_ilegible"}
    if _snapshot_is_stale(
        snapshot.get("measured_at"), snapshot.get("stale_after_days"), now
    ):
        return {"estado": "esfuerzo_no_medido", "motivo": "snapshot_caducado"}
    entries = snapshot.get("entries")
    entry = (
        entries.get(backend, {}).get(model)
        if isinstance(entries, dict) and isinstance(entries.get(backend), dict)
        else None
    )
    if not isinstance(entry, dict):
        return {"estado": "esfuerzo_no_medido", "motivo": "modelo_ausente_del_snapshot"}
    option_id = entry.get("option_id")
    values = entry.get("values")
    if not option_id or not isinstance(values, list) or not values:
        return {
            "estado": "esfuerzo_no_fijable",
            "motivo": "proveedor_sin_opcion_de_esfuerzo",
        }
    tope = REGISTRO_A_TOPE.get(effort_registro)
    if tope is None or tope not in EFFORT_RANK:
        return {
            "estado": "esfuerzo_no_fijable",
            "motivo": f"esfuerzo_de_registro_desconocido:{effort_registro}",
        }
    tope_rank = EFFORT_RANK.index(tope)
    candidatos = [
        valor
        for valor in values
        if valor in EFFORT_RANK and EFFORT_RANK.index(valor) <= tope_rank
    ]
    if not candidatos:
        return {
            "estado": "esfuerzo_no_fijable",
            "motivo": "ningun_valor_medido_por_debajo_del_tope",
        }
    mejor = max(candidatos, key=EFFORT_RANK.index)
    return {"estado": "fijable", "id": option_id, "value": mejor}


class AsignacionError(ValueError):
    """Before: una entrada de asignaciones puede ser invalida. During: se expresa el fallo. After: el llamador recibe un ValueError."""


class SinCandidatoError(AsignacionError):
    """Before: ningun candidato pasa los filtros. During: conserva los descartes. After: expone saltados al llamador."""

    def __init__(self, message, saltados):
        """Before: recibe un mensaje y descartes. During: inicializa la excepcion. After: saltados queda disponible."""
        super().__init__(message)
        self.saltados = saltados


def _require(condition, message):
    """Before: condition representa una invariante. During: la comprueba. After: falla de forma explicita si no se cumple."""
    if not condition:
        raise AsignacionError(message)


def _validate_alias_consistency(asignaciones):
    """Comprueba que cada alias declarado conserva la identidad canonica.

    Before: ``asignaciones`` contiene las entradas del panel, posiblemente
        mutadas por un consumidor antes de resolverlas.
    During: compara candidatos y orden entre cada alias y su puesto canonico.
    After: retorna ``None`` cuando la simetria es exacta o falla cerrado.
    """
    for alias, canonical in PUESTO_ALIASES.items():
        alias_data = asignaciones.get(alias)
        canonical_data = asignaciones.get(canonical)
        if alias_data is None or canonical_data is None:
            continue
        if alias_data.get("candidatos") != canonical_data.get(
            "candidatos"
        ) or alias_data.get("orden") != canonical_data.get("orden"):
            raise AsignacionError(
                f"alias divergente: {alias} debe coincidir con {canonical}"
            )


def _canonical_post(puesto):
    """Devuelve la fuente canonica de un puesto, conservando el nombre pedido."""
    return PUESTO_ALIASES.get(puesto, puesto)


def sincroniza_alias(asignaciones):
    """Before: panel leido con alias posiblemente atrasado. During: copia candidatos y orden del canonico a cada alias. After: devuelve los alias cambiados."""
    cambiados = []
    for alias, canonical in PUESTO_ALIASES.items():
        alias_data, data = asignaciones.get(alias), asignaciones.get(canonical)
        if not isinstance(alias_data, dict) or not isinstance(data, dict):
            continue
        distinto = False
        for campo in ("candidatos", "orden"):
            if alias_data.get(campo) == data.get(campo):
                continue
            distinto = True
            if campo in data:
                alias_data[campo] = copy.deepcopy(data[campo])
            else:
                alias_data.pop(campo, None)
        if distinto:
            cambiados.append(alias)
    return cambiados


def load_declaration(path=DEFAULT_AGENTS_JSON, al_sincronizar=None):
    """Before: path apunta a un agents.json. During: lee y valida su declaracion. After: devuelve documento y asignaciones."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        raise AsignacionError(f"declaracion ilegible: {path}") from exc
    _require(isinstance(document, dict), "agents.json no es un objeto")
    assignments = document.get("asignaciones")
    _require(isinstance(assignments, dict), "falta asignaciones")
    if al_sincronizar is not None:
        al_sincronizar(sincroniza_alias(assignments))
    _validate_alias_consistency(assignments)
    claude_accounts = document.get("cuentas_claude")
    _require(
        set(assignments) == set(PUESTOS),
        "asignaciones debe contener exactamente los puestos declarados",
    )
    for post in PUESTOS:
        data = assignments[post]
        _require(isinstance(data, dict), f"puesto invalido: {post}")
        _require(
            isinstance(data.get("candidatos"), list) and data["candidatos"],
            f"candidatos invalidos: {post}",
        )
        _require(data.get("nivel") in NIVELES, f"nivel invalido: {post}")
        refuge = data.get("refugio")
        _require(isinstance(refuge, list), f"refugio invalido: {post}")
        for item in refuge:
            _require(
                isinstance(item, dict)
                and isinstance(item.get("backend_key"), str)
                and isinstance(item.get("cuenta"), str),
                f"refugio invalido: {post}",
            )
        _require(
            isinstance(data.get("orden"), dict) and "messageId" in data["orden"],
            f"orden invalida: {post}",
        )
        for candidate in data["candidatos"]:
            if not (
                isinstance(candidate, dict)
                and candidate.get("tipo") == "t3_session"
                and candidate.get("familia") == "claude"
            ):
                continue
            _require(
                isinstance(claude_accounts, dict),
                "cuentas_claude ausente para candidato Claude",
            )
            instance_id = candidate.get("instanceId")
            account = candidate.get("cuenta")
            _require(
                isinstance(instance_id, str) and isinstance(account, str),
                f"cuenta Claude ausente: {post}",
            )
            _require(
                claude_accounts.get(instance_id) == account,
                f"cuenta Claude incoherente para {instance_id}: {account}",
            )
            _require(
                not (
                    post in {"co", "co_destino", "supervisora"}
                    and (
                        account.casefold() == "alvarovans"
                        or instance_id == "claudeAgent_alvarovans"
                    )
                ),
                f"cuenta alvarovans no permitida para {post}",
            )
    return document, assignments


def subtree_hash(asignaciones):
    """Before: asignaciones es un objeto serializable. During: serializa la regla y el panel canonicamente y calcula SHA-256. After: devuelve el hash hexadecimal completo."""
    payload = json.dumps(
        {"regla": REGLA_RESOLUCION, "asignaciones": asignaciones},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def short_hash(asignaciones):
    """Before: existe una declaracion. During: calcula su hash canonico. After: devuelve sus primeros 16 caracteres."""
    return subtree_hash(asignaciones)[:16]


def _nonempty_string(value, field):
    """Before: value procede de un candidato t3_session. During: valida texto no vacio. After: devuelve value."""
    _require(isinstance(value, str) and bool(value), f"campo invalido: {field}")
    return value


def _has_explicit_lens_coverage(candidate):
    """Before: candidate es una entrada de ``lentes_p34``.

    During: valida, si esta presente, la orden explicita que permite contar una
        lente manual en la cobertura sin habilitar su seleccion automatica.
    After: devuelve True solo para un marcador valido; un marcador corrupto
        lanza ``AsignacionError``.
    """
    _require(isinstance(candidate, dict), "candidato invalido")
    if "cuenta_como_lente" not in candidate:
        return False
    marker = candidate["cuenta_como_lente"]
    _require(
        isinstance(marker, dict)
        and isinstance(marker.get("messageId"), str)
        and bool(marker["messageId"]),
        "campo invalido: cuenta_como_lente",
    )
    return True


def candidate_info(candidate, backend_keys):
    """Before: candidate es backend_key o t3_session. During: conserva esfuerzo y nivel declarados por t3_session con registro y deriva identidad y capacidad del registro. After: devuelve metadatos publicos."""
    _require(isinstance(candidate, dict), "candidato invalido")
    if "backend_key" in candidate:
        key = candidate["backend_key"]
        entry = backend_keys.get(key) if isinstance(backend_keys, dict) else None
        _require(isinstance(entry, dict), f"backend_key desconocido: {key}")
        family = _nonempty_string(entry.get("family"), "family")
        levels = entry.get("niveles", [entry.get("nivel")])
        _require(
            isinstance(levels, list)
            and levels
            and all(level in NIVELES for level in levels),
            f"niveles invalidos: {key}",
        )
        effort = _nonempty_string(entry.get("esfuerzo"), "esfuerzo")
        model = _nonempty_string(entry.get("model"), "model")
        return {
            "tipo": "backend_key",
            "familia": family,
            "nivel_min": min(levels, key=NIVELES.index),
            "niveles": list(levels),
            "esfuerzo": effort,
            "model": model,
            "backend_key": key,
            "backend": _nonempty_string(entry.get("backend"), "backend"),
            "status": entry.get("status"),
            "instanceId": None,
            "lanzamiento": {
                "backend_key": key,
                "backend": entry["backend"],
                "model": model,
            },
            # Hermano de "lanzamiento", NUNCA anidado dentro: check_cell_conformance.py
            # compara "lanzamiento" por igualdad EXACTA contra recibos ya emitidos
            # (WOT-2026-390a); anidar aqui rompe esa comparacion para todo recibo
            # anterior a este ticket. Ver derive_effort_option().
            "esfuerzo_efectivo": derive_effort_option(effort, entry["backend"], model),
        }
    _require(candidate.get("tipo") == "t3_session", "tipo de candidato invalido")
    family = _nonempty_string(candidate.get("familia"), "familia")
    level = _nonempty_string(candidate.get("nivel"), "nivel")
    _require(level in NIVELES, "nivel invalido")
    instance = _nonempty_string(candidate.get("instanceId"), "instanceId")
    model = _nonempty_string(candidate.get("model"), "model")
    effort = _nonempty_string(candidate.get("effort"), "effort")
    registration_key = candidate.get("registro_backend_key")
    if registration_key is not None:
        entry = (
            backend_keys.get(registration_key)
            if isinstance(backend_keys, dict)
            else None
        )
        _require(
            isinstance(entry, dict),
            f"registro_backend_key desconocida: {registration_key}",
        )
        family = _nonempty_string(entry.get("family"), "family")
        levels = entry.get("niveles", [entry.get("nivel")])
        _require(
            isinstance(levels, list)
            and levels
            and all(item in NIVELES for item in levels),
            f"niveles invalidos: {registration_key}",
        )
        _nonempty_string(entry.get("esfuerzo"), "esfuerzo")
        model = _nonempty_string(entry.get("model"), "model")
        backend = _nonempty_string(entry.get("backend"), "backend")
        return {
            "tipo": "t3_session",
            "familia": family,
            "nivel_min": level,
            "niveles": list(levels),
            "esfuerzo": effort,
            "model": model,
            "backend_key": registration_key,
            "backend": backend,
            "status": entry.get("status"),
            "instanceId": instance,
            "lanzamiento": {
                "instanceId": instance,
                "model": model,
                "effort": candidate["effort"],
            },
        }
    return {
        "tipo": "t3_session",
        "familia": family,
        "nivel_min": level,
        "niveles": [level],
        "esfuerzo": effort,
        "model": model,
        "backend_key": None,
        "backend": None,
        "status": None,
        "instanceId": instance,
        "lanzamiento": {"instanceId": instance, "model": model, "effort": effort},
    }


def effective_orden(puesto_data, candidate):
    """Before: puesto_data y candidate forman una asignacion. During: aplica la precedencia de orden. After: devuelve UUID valido o None."""
    value = (
        candidate.get("orden", puesto_data["orden"]).get("messageId")
        if isinstance(candidate.get("orden", puesto_data["orden"]), dict)
        else None
    )
    return value if isinstance(value, str) and UUID_RE.fullmatch(value) else None


def is_pendiente(puesto_data, candidate):
    """Before: existe una orden efectiva potencial. During: la valida. After: indica si requiere confirmacion."""
    return effective_orden(puesto_data, candidate) is None


def _level_allowed(candidate, info, allowed):
    """Before: candidate/info estan validados y allowed es el techo del puesto.
    During: acepta el nivel ordinario o una excepcion de nivel propia y valida.
    After: devuelve si el candidato puede superar el techo sin relajar el filtro.
    """
    if any(NIVELES.index(item) <= NIVELES.index(allowed) for item in info["niveles"]):
        return True
    exception = candidate.get("excepcion_nivel")
    if not isinstance(exception, dict):
        return False
    message_id = exception.get("messageId")
    until = exception.get("hasta")
    if not (
        isinstance(message_id, str)
        and UUID_RE.fullmatch(message_id)
        and isinstance(until, str)
        and until in NIVELES
    ):
        return False
    highest = max(info["niveles"], key=NIVELES.index)
    return NIVELES.index(highest) <= NIVELES.index(until)


def resolve(
    asignaciones,
    puesto,
    backend_keys,
    excluir_familias=(),
    nivel=None,
    cuenta=None,
    cuentas_agotadas=(),
):
    """Resuelve un puesto respetando filtros de cuenta, saldo y status (l-01).

    Before: ``asignaciones`` y el registro de backends estan disponibles.
    During: filtra candidatos en orden; un candidato con clave de registro
        (``backend_key`` o ``registro_backend_key``) cuyo ``status`` no sea
        ``active`` se salta con motivo ``status_no_activo`` (una entrada sin
        ``status`` tampoco cuenta como activa); candidatos sin clave de
        registro (invocacion legacy por nombre) no se ven afectados. ``cuenta``
        conserva su filtro exacto historico y ``cuentas_agotadas`` es un
        conjunto separado que salta candidatos con motivo ``cuenta_agotada``.
    After: devuelve la primera resolucion valida o sus descartes detallados.
    """
    _require(
        puesto in PUESTOS and puesto in asignaciones,
        PUESTOS_RETIRADOS.get(puesto, f"puesto desconocido: {puesto}"),
    )
    _validate_alias_consistency(asignaciones)
    data = asignaciones[_canonical_post(puesto)]
    allowed = (
        min((data["nivel"], nivel), key=NIVELES.index)
        if nivel is not None
        else data["nivel"]
    )
    excluded = {family.casefold() for family in excluir_familias}
    exhausted = {
        item.casefold()
        for item in (
            cuentas_agotadas.split(",")
            if isinstance(cuentas_agotadas, str)
            else cuentas_agotadas
        )
        if isinstance(item, str) and item.strip()
    }
    skipped = []
    for candidate in data["candidatos"]:
        info = candidate_info(candidate, backend_keys)
        motivo = _candidate_skip_reason(
            data, candidate, info, excluded, allowed, cuenta, exhausted
        )
        if motivo is not None:
            skipped.append({"candidato": candidate, "motivo": motivo})
            continue
        return {
            "puesto": puesto,
            "candidato": candidate,
            "info": info,
            "orden": effective_orden(data, candidate),
            "nivel_puesto": data["nivel"],
            "refugio": data["refugio"],
            "saltados": skipped,
            "rotacion_duena": ROTACION_DUENA,
        }
    motivos = ", ".join(item["motivo"] for item in skipped)
    raise SinCandidatoError(f"sin candidato valido para {puesto}: {motivos}", skipped)


def _candidate_skip_reason(data, candidate, info, excluded, allowed, cuenta, exhausted):
    """Before: candidato e info estan normalizados y los filtros preparados.
    During: aplica los filtros de ``resolve`` en su orden canonico.
    After: devuelve el primer motivo de descarte o ``None`` si es elegible.
    """
    if candidate.get("auto_select") is False:
        return "auto_select"
    if info["backend_key"] is not None and info.get("status") != "active":
        return "status_no_activo"
    if info["familia"].casefold() in excluded:
        return "familia"
    if not _level_allowed(candidate, info, allowed):
        return "nivel"
    if is_pendiente(data, candidate):
        return "pendiente_confirmacion"
    candidate_account = candidate.get("cuenta")
    if isinstance(candidate_account, str) and candidate_account.casefold() in exhausted:
        return "cuenta_agotada"
    if (
        cuenta is not None
        and candidate.get("cuenta") is not None
        and candidate.get("cuenta") != cuenta
    ):
        return "cuenta"
    return None


def candidatos_elegibles(asignaciones, puesto, backend_keys):
    """Before: recibe declaración y registro cargados.
    During: aplica a cada candidato los filtros de ``resolve``, sin preferencia.
    After: devuelve la información de todos los candidatos elegibles.
    """
    data = asignaciones.get(_canonical_post(puesto))
    if not isinstance(data, dict):
        return []
    result = []
    for candidate in data["candidatos"]:
        order = candidate.get("orden")
        if not isinstance(order, dict) or not order.get("messageId"):
            continue
        info = candidate_info(candidate, backend_keys)
        if (
            _candidate_skip_reason(
                data, candidate, info, set(), data["nivel"], None, set()
            )
            is None
        ):
            result.append(info)
    return result


def _build_pool(data, backend_keys, selected, excluded, allowed, cuenta, exhausted):
    """Before: ``data`` y filtros son los usados por ``resolve``.
    During: clasifica cada candidato sin cambiar la resolución.
    After: devuelve el pool declarado, con elegido, reserva o descarte.
    """
    pool = []
    for candidate in data["candidatos"]:
        info = candidate_info(candidate, backend_keys)
        motivo = _candidate_skip_reason(
            data, candidate, info, excluded, allowed, cuenta, exhausted
        )
        elegido = candidate is selected
        pool.append(
            {
                "candidato": candidate.get("backend_key", candidate.get("instanceId")),
                "estado": "elegido" if elegido else "saltado" if motivo else "reserva",
                "motivo": motivo,
            }
        )
    return pool


def _pool_for_result(assignments, backend_keys, args, result):
    """Before: CLI args y una resolución válida están disponibles.
    During: prepara los mismos filtros y clasifica el puesto resuelto, sobre
        la entrada CANONICA (igual que ``resolve``): un alias (``tr.escritor``)
        nunca debe producir un pool distinto del de su canonico.
    After: devuelve el pool ordenado sin modificar la resolución.
    """
    data = assignments[_canonical_post(args.puesto)]
    allowed = (
        min((data["nivel"], args.nivel), key=NIVELES.index)
        if args.nivel is not None
        else data["nivel"]
    )
    excluded = {family.casefold() for family in args.excluir_familia}
    exhausted = {
        item.casefold()
        for item in args.cuentas_agotadas.split(",")
        if isinstance(item, str) and item.strip()
    }
    return _build_pool(
        data,
        backend_keys,
        result["candidato"],
        excluded,
        allowed,
        args.cuenta,
        exhausted,
    )


def _emit_resolution(output, args):
    """Before: ``output`` es una resolución CLI y args ya están parseados.
    During: serializa JSON o texto, incluyendo pool solo si se pidió.
    After: imprime exactamente una representación de la resolución.
    """
    if args.json:
        print(json.dumps(output, ensure_ascii=True, sort_keys=True))
        return
    print(
        f"{output['puesto']}: {output['familia']} {output['nivel']} ({output['orden']})"
    )
    if args.pool:
        for item in output["pool"]:
            detail = item["motivo"] or item["estado"]
            print(f"{item['candidato']}: {item['estado']} ({detail})")


def derive_eligible(asignaciones, config):
    """Before: config contiene perfiles y cobertura. During: filtra lentes_p34 por nivel, perfil y exclusiones. After: devuelve backend_key unicos en orden."""
    backend_keys = config.get("ensemble_registry", {}).get("backend_keys", {})
    profiles = config.get("ensemble_profiles", {})
    profile_keys = {
        item.get("backend_key") for item in profiles.values() if isinstance(item, dict)
    }
    coverage = (
        config.get("ensemble_registry", {})
        .get("eligible_coverage", {})
        .get("MANAGER_REVIEW:repo_motor", {})
    )
    excluded = set(coverage.get("excluded_backend_keys", []))
    allowed = asignaciones["lentes_p34"]["nivel"]
    result = []
    for candidate in asignaciones["lentes_p34"]["candidatos"]:
        explicit_coverage = _has_explicit_lens_coverage(candidate)
        if candidate.get("auto_select") is False and not explicit_coverage:
            continue
        key = candidate.get("backend_key")
        if not key and candidate.get("tipo") == "t3_session":
            key = candidate.get("registro_backend_key")
        if not key or key in result or key in excluded:
            continue
        registered_t3 = (
            isinstance(backend_keys.get(key), dict)
            and backend_keys[key].get("canal") == "t3_session"
        )
        if key not in profile_keys and not (
            registered_t3
            or (
                candidate.get("tipo") == "t3_session"
                and candidate.get("registro_backend_key") == key
            )
        ):
            continue
        info = candidate_info(candidate, backend_keys)
        if explicit_coverage or any(
            NIVELES.index(level) <= NIVELES.index(allowed) for level in info["niveles"]
        ):
            result.append(key)
    return result


@functools.lru_cache(maxsize=1)
def _control_de_modelos():
    """Before: el control de modelos vive en ``.agent/hooks`` de este motor.
    During: lo carga por ruta, sin tocar ``sys.path``.
    After: devuelve el modulo, que sabe que destinos tienen equipo y que tabla usan.
    """
    ruta = Path(__file__).resolve().parents[2] / ".agent/hooks/guard_model_level.py"
    spec = importlib.util.spec_from_file_location("control_de_modelos", ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def lentes_de_destino(raiz, config):
    """Before: ``raiz`` es el repositorio cuyas lentes se registran o se cuentan y
        ``config`` el agents.json del motor.
    During: si ``raiz`` es de un destino con equipo, busca, para cada lente del panel
        con un modelo retirado alli, la clave activa de su sustituto por el mismo canal.
    After: devuelve ``{clave retirada: clave sustituta}``, con ``None`` si no hay una y
        solo una. Vacio en el motor, en su repo de trabajo (el que guarda la lista) y en
        un destino sin equipo. Lista o tabla que no se entiende: ``AsignacionError``.
    """
    control, raiz = _control_de_modelos(), Path(raiz)
    if (raiz / control.DESTINOS_EQUIPO_RELPATH).is_file():
        return {}
    registro = config["ensemble_registry"]["backend_keys"]
    try:
        if control.destino_con_equipo(raiz) is None:
            return {}
        cambios = control.modelos_en_destinos(RAIZ_MOTOR, registro)
    except ValueError as exc:
        raise AsignacionError(
            f"no se sabe que lentes van en este destino: {exc}"
        ) from exc
    claves = {}
    for candidato in config["asignaciones"]["lentes_p34"]["candidatos"]:
        clave = candidato.get("backend_key") or candidato.get("registro_backend_key")
        entrada = registro.get(clave, {})
        if entrada.get("model") not in cambios:
            continue
        iguales = [
            otra
            for otra, datos in registro.items()
            if datos.get("status") == "active"
            and datos.get("model") == cambios[entrada["model"]]
            and datos.get("backend") == entrada.get("backend")
        ]
        claves[clave] = iguales[0] if len(iguales) == 1 else None
    return claves


def resolve_panel_lentes_p34(  # noqa: C901
    asignaciones,
    backend_keys,
    autor_familia,
    revisor_familia,
    celda="im",
    autor_modelo=None,
    revisor_modelo=None,
    otros_revisores=(),
):
    """Resuelve el panel P34 por el orden declarado en ``papeles``.

    Before: ``asignaciones`` declara ``lentes_p34`` y ``backend_keys`` contiene
        el registro de identidad; las familias de autor y revisor son texto.
    During: valida ``asignaciones.lentes_p34.papeles`` y recorre el orden del
        lector y del verificador declarado para la celda, reutilizando los
        filtros y la forma de ``resolve``.
    During: cada ``otros_revisores`` con familia ``None`` se expande a todas
        las familias que tienen tabla en ``LINEAS_POR_FAMILIA``; no se inventa
        la familia primaria ni se usa como sustituto silencioso.
    After: devuelve dos resoluciones con las claves ``revision_1`` y
        ``revision_2`` o lanza ``AsignacionError``/``SinCandidatoError`` sin
        aplicar un valor por defecto silencioso.
    """
    _require(celda in {"im", "tr"}, f"celda desconocida: {celda}")
    _require(
        isinstance(autor_familia, str) and autor_familia.strip(),
        "familia de autor no verificable",
    )
    _require(
        isinstance(revisor_familia, str) and revisor_familia.strip(),
        "familia de revisor no verificable",
    )
    panel_orders = _panel_orders(asignaciones, celda, backend_keys)
    reviewer_pairs = [(revisor_familia, revisor_modelo)]
    for family, model in otros_revisores:
        if family is None:
            reviewer_pairs.extend(
                (table_family, model) for table_family in LINEAS_POR_FAMILIA
            )
        else:
            reviewer_pairs.append((family, model))
    author_pair = (autor_familia, autor_modelo)
    author_lab = laboratorio(autor_familia, backend_keys)
    primary_reviewer_lab = laboratorio(revisor_familia, backend_keys)
    other_reviewer_labs = {
        lab
        for family, _model in reviewer_pairs[1:]
        if (lab := laboratorio(family, backend_keys)) is not None
    }
    lab_condition_known = author_lab is not None and primary_reviewer_lab is not None
    forbidden_labs = (
        {author_lab, primary_reviewer_lab, *other_reviewer_labs}
        if lab_condition_known
        else set()
    )

    def rejection_reason(candidate_pair, used_pairs):
        """Return the first independence collision for one candidate."""
        for other in (author_pair, *reviewer_pairs, *used_pairs):
            relation = relacion_modelos(candidate_pair, other)
            if relation != "distinto":
                return "modelo" if relation == "mismo" else "familia"
        return None

    def is_other_lab(info):
        """Return whether a candidate has a known external laboratory."""
        lab = laboratorio(info["familia"], backend_keys)
        return lab is not None and lab not in forbidden_labs

    def resolve_role(role, candidates, used_pairs=(), require_other_lab=False):
        """Before: candidates está ordenado por preferencia.
        During: restringe el panel y delega todos los filtros a ``resolve``.
        After: devuelve la primera resolución válida o conserva los descartes.
        """
        skipped = []
        for backend_key in candidates:
            candidate = next(
                (
                    item
                    for item in asignaciones["lentes_p34"].get("candidatos", [])
                    if item.get("backend_key") == backend_key
                ),
                None,
            )
            if candidate is None:
                skipped.append({"candidato": backend_key, "motivo": "ausente"})
                continue
            panel = dict(asignaciones)
            data = dict(asignaciones["lentes_p34"])
            data["candidatos"] = [
                candidate
                for candidate in data["candidatos"]
                if candidate.get("backend_key") == backend_key
            ]
            panel["lentes_p34"] = data
            try:
                resolved = resolve(
                    panel,
                    "lentes_p34",
                    backend_keys,
                )
            except SinCandidatoError as exc:
                skipped.extend(exc.saltados)
                continue
            except AsignacionError as exc:
                skipped.append({"candidato": backend_key, "motivo": str(exc)})
                continue
            info = resolved["info"]
            candidate_pair = (info["familia"], info.get("model"))
            reason = rejection_reason(candidate_pair, used_pairs)
            if reason is not None:
                skipped.append({"candidato": candidate, "motivo": reason})
                continue
            if require_other_lab and not is_other_lab(info):
                skipped.append({"candidato": candidate, "motivo": "laboratorio"})
                continue
            return resolved
        raise SinCandidatoError(f"sin candidato valido para papel {role}", skipped)

    revision_1 = resolve_role("lector", panel_orders["lector"])
    first_is_other_lab = lab_condition_known and is_other_lab(revision_1["info"])
    revision_2 = resolve_role(
        "verificador",
        panel_orders["verificador"],
        ((revision_1["info"]["familia"], revision_1["info"].get("model")),),
        require_other_lab=lab_condition_known and not first_is_other_lab,
    )
    return {"revision_1": revision_1, "revision_2": revision_2}


def _valida_papeles(data, papeles, backend_keys):
    """Before: P34 y registro. During: valida todas las listas declaradas. After: no devuelve nada o lanza AsignacionError."""
    candidatos = data.get("candidatos", [])
    candidatos_lista = candidatos if isinstance(candidatos, list) else []
    declared = {
        candidate.get("backend_key")
        for candidate in candidatos_lista
        if isinstance(candidate, dict) and isinstance(candidate.get("backend_key"), str)
    }
    listas = {}
    for papel, valor in papeles.items():
        if isinstance(valor, dict):
            listas.update({f"{papel}.{celda}": lista for celda, lista in valor.items()})
        else:
            listas[papel] = valor
    for nombre, lista in listas.items():
        field = f"asignaciones.lentes_p34.papeles.{nombre}"
        _require(
            isinstance(lista, list)
            and lista
            and all(isinstance(item, str) and item.strip() for item in lista),
            f"{field} debe ser una lista no vacia de backend_key",
        )
        for key in lista:
            _require(
                key in declared,
                f"clave {key!r} de {field} no existe en asignaciones.lentes_p34.candidatos",
            )
            _require(
                isinstance(backend_keys.get(key), dict),
                f"clave {key!r} de {field} no existe en ensemble_registry.backend_keys",
            )


def _panel_orders(asignaciones, celda, backend_keys):
    """Valida y devuelve el orden de cada papel de P34.

    Before: ``asignaciones`` contiene la declaracion de P34 y ``celda`` es
        ``im`` o ``tr``.
    During: exige el bloque ``papeles`` y listas de backend_key no vacias,
        sin inventar una cadena alternativa.
    After: devuelve ``{"lector": [...], "verificador": [...]}`` en el orden
        declarado o lanza ``AsignacionError`` con el campo defectuoso.
    """
    data = asignaciones.get("lentes_p34") if isinstance(asignaciones, dict) else None
    _require(isinstance(data, dict), "falta asignaciones.lentes_p34")
    papeles = data.get("papeles")
    _require(
        isinstance(papeles, dict),
        "falta asignaciones.lentes_p34.papeles; actualiza la rama antes de continuar",
    )
    _valida_papeles(data, papeles, backend_keys)
    lector = papeles.get("lector")
    verificador = papeles.get("verificador")
    _require(
        isinstance(lector, list) and lector,
        "asignaciones.lentes_p34.papeles.lector debe ser una lista no vacia",
    )
    _require(
        isinstance(verificador, dict),
        "asignaciones.lentes_p34.papeles.verificador debe ser un objeto",
    )
    verifier_order = verificador.get(celda)

    def validate_order(value, field):
        """Valida una lista de backend_key declarada en el panel."""
        _require(
            isinstance(value, list)
            and value
            and all(isinstance(item, str) and item.strip() for item in value),
            f"{field} debe ser una lista no vacia de backend_key",
        )
        _require(
            len(set(value)) == len(value),
            f"{field} no puede repetir backend_key",
        )
        return tuple(value)

    orders = {
        "lector": validate_order(lector, "asignaciones.lentes_p34.papeles.lector"),
        "verificador": validate_order(
            verifier_order,
            f"asignaciones.lentes_p34.papeles.verificador.{celda}",
        ),
    }
    return orders


def _reserve_chain(asignaciones, cadena, backend_keys):
    """Before: ``cadena`` identifica un papel/celda P34 o el riesgo global.
    During: lee el orden de ``papeles``; no mantiene una escalera paralela.
    After: devuelve las claves declaradas para ese papel en orden de reserva.
    """
    if cadena == "riesgo":
        data = asignaciones["lentes_p34"]
        order = (data.get("papeles") or {}).get("riesgo")
        _require(order is not None, "falta asignaciones.lentes_p34.papeles.riesgo")
        _valida_papeles(data, data["papeles"], backend_keys)
    else:
        _require(cadena in PANEL_RESERVE_CHAINS, f"cadena desconocida: {cadena}")
        celda, papel = cadena.split(".", 1)
        order = _panel_orders(asignaciones, celda, backend_keys)[papel]
    declared = {
        candidate.get("backend_key"): candidate
        for candidate in asignaciones["lentes_p34"]["candidatos"]
        if isinstance(candidate, dict) and isinstance(candidate.get("backend_key"), str)
    }
    return [(key, declared[key]) for key in order if key in declared]


def next_reserve(
    asignaciones,
    backend_keys,
    cadena,
    fallidos=(),
    excluir_familias=(),
    nivel=None,
):
    """Sugiere la siguiente reserva sin lanzarla ni mutar la declaracion.

    Before: ``asignaciones`` contiene la secuencia P34 y ``fallidos`` son
        claves ya intentadas.
    During: recorre el orden declarado, aplica familia, nivel y autorizacion
        manual; una excepcion de nivel valida permite superar el techo.
    After: devuelve la primera sugerencia elegible o lanza
        ``SinCandidatoError`` sin producir efectos externos.
    """
    data = asignaciones["lentes_p34"]
    allowed = (
        min((data["nivel"], nivel), key=NIVELES.index)
        if nivel is not None
        else data["nivel"]
    )
    failed = {
        item.strip().casefold()
        for item in (fallidos.split(",") if isinstance(fallidos, str) else fallidos)
        if isinstance(item, str) and item.strip()
    }
    excluded_families = {item.casefold() for item in excluir_familias}
    skipped = []
    for key, candidate in _reserve_chain(asignaciones, cadena, backend_keys):
        if key.casefold() in failed:
            skipped.append({"candidato": candidate, "motivo": "ya_fallido"})
            continue
        info = candidate_info(candidate, backend_keys)
        if info["familia"].casefold() in excluded_families:
            skipped.append({"candidato": candidate, "motivo": "familia"})
            continue
        manual = candidate.get("auto_select") is False
        authorized = effective_orden(data, candidate) is not None if manual else True
        if not authorized:
            skipped.append({"candidato": candidate, "motivo": "orden"})
            continue
        if not _level_allowed(candidate, info, allowed) and not manual:
            skipped.append({"candidato": candidate, "motivo": "nivel"})
            continue
        return {
            "cadena": cadena,
            "candidato": candidate,
            "info": info,
            "orden": effective_orden(data, candidate),
            "manual": manual,
            "fallidos": sorted(failed),
            "saltados": skipped,
        }
    motivos = ", ".join(item["motivo"] for item in skipped)
    raise SinCandidatoError(f"sin reserva elegible para {cadena}: {motivos}", skipped)


def append_reserve_receipt(path, result, motivo, puesto=None, fallido=None):
    """Before: ``path`` es el ledger indicado y ``result`` una sugerencia.
    During: anade exactamente un objeto JSON serializado en una linea.
    After: la constancia queda persistida y devuelve su objeto serializado.
    """
    if motivo not in MOTIVOS_RECIBO:
        raise AsignacionError(
            "motivo de recibo invalido: " + ", ".join(sorted(MOTIVOS_RECIBO))
        )
    failed = fallido if fallido is not None else result.get("fallidos", [])
    if isinstance(failed, str):
        failed = [failed]
    receipt = {
        "evento": "sugerencia_reserva",
        "cadena": result["cadena"],
        "puesto": puesto or result.get("puesto") or result["cadena"],
        "backend_key": result["candidato"]["backend_key"],
        "fallidos": result["fallidos"],
        "fallido": list(failed),
        "modelo_fallido": result.get("modelo_fallido"),
        "manual": result["manual"],
        "orden": result["orden"],
        "motivo": motivo,
        "rc": 0,
        "hora": datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    line = json.dumps(receipt, ensure_ascii=True, sort_keys=True)
    try:
        needs_separator = path.exists() and path.stat().st_size > 0
        if needs_separator:
            with path.open("rb") as stream:
                stream.seek(-1, 2)
                needs_separator = stream.read(1) != b"\n"
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            if needs_separator:
                stream.write("\n")
            stream.write(line + "\n")
    except OSError as exc:
        raise AsignacionError(f"no se pudo escribir constancia: {path}") from exc
    return receipt


def append_probe_receipt(path, puesto, candidate, motivo, probe_rc, evidence_path):
    """Registra el resultado declarado de una sonda con digest de evidencia.

    Before: ``candidate`` pertenece a la escalera declarada de ``puesto`` y
    ``evidence_path`` apunta a un fichero existente. During: calcula SHA-256 y
    escribe una linea JSONL compatible con ``guard_model_level``. After: el
    recibo queda persistido. El digest acredita el fichero registrado, no que
    la sonda se ejecutara realmente; esa es una limitacion conocida.
    """
    try:
        evidence = Path(evidence_path)
        digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    except (OSError, TypeError, ValueError) as exc:
        raise AsignacionError("la evidencia no existe o no se puede leer") from exc
    receipt = {
        "evento": "sonda_celda",
        "puesto": puesto,
        "candidato": candidate,
        "fallido": [candidate["selector"]],
        "modelo_fallido": [candidate["model"]],
        "backend_key": candidate.get("backend_key"),
        "instanceId": candidate.get("instanceId"),
        "motivo": motivo,
        "rc": probe_rc,
        "hora": datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "evidencia": {"ruta": str(evidence), "sha256": digest},
    }
    try:
        needs_separator = path.exists() and path.stat().st_size > 0
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            if needs_separator:
                stream.write("\n")
            stream.write(json.dumps(receipt, ensure_ascii=True, sort_keys=True) + "\n")
    except OSError as exc:
        raise AsignacionError(f"no se pudo escribir constancia: {path}") from exc
    return receipt


def _probe_candidate(assignments, backend_keys, puesto, selector):
    """Resolve a skipped candidate by backend key, model, or instanceId."""
    if puesto not in PUESTOS or puesto not in assignments:
        raise AsignacionError(
            PUESTOS_RETIRADOS.get(puesto, f"puesto desconocido: {puesto}")
        )
    for candidate in assignments[_canonical_post(puesto)]["candidatos"]:
        info = candidate_info(candidate, backend_keys)
        values = {
            candidate.get("backend_key"),
            candidate.get("model"),
            candidate.get("instanceId"),
            info.get("backend_key"),
            info.get("model"),
            info.get("instanceId"),
        }
        if selector in values:
            return {
                "selector": selector,
                "backend_key": info.get("backend_key"),
                "model": info["model"],
                "instanceId": info.get("instanceId"),
            }
    raise AsignacionError(
        f"candidato no pertenece a la escalera de {puesto}: {selector}"
    )


def derive_role_models_builder(asignaciones, backend_keys):
    """Before: im.builder tiene candidatos. During: resuelve el primero valido. After: devuelve su modelo."""
    return resolve(asignaciones, "im.builder", backend_keys)["info"]["model"]


def derive_role_assignments_builder(asignaciones, backend_keys):
    """Before: im.builder tiene candidatos backend. During: resuelve el primero valido. After: devuelve su backend."""
    return resolve(asignaciones, "im.builder", backend_keys)["info"]["backend"]


def _puesto_cli(value):
    """Before: value es el puesto escrito en la CLI. During: lo busca entre los retirados. After: lo devuelve o rechaza diciendo que usar."""
    if value in PUESTOS_RETIRADOS:
        raise argparse.ArgumentTypeError(PUESTOS_RETIRADOS[value])
    return value


def _parser():
    """Before: se invoca desde main. During: declara argumentos CLI. After: devuelve el parser configurado."""
    parser = argparse.ArgumentParser()
    parser.add_argument("puesto", type=_puesto_cli, choices=PUESTOS, nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--siguiente-reserva",
        "--reserva",
        choices=(*PANEL_RESERVE_CHAINS, "riesgo"),
        dest="cadena_reserva",
    )
    mode.add_argument(
        "--cadena-riesgo",
        action="store_const",
        const="riesgo",
        dest="cadena_reserva",
    )
    parser.add_argument("--excluir-familia", action="append", default=[])
    parser.add_argument("--nivel", choices=NIVELES)
    parser.add_argument("--cuenta")
    parser.add_argument("--cuentas-agotadas", default="")
    parser.add_argument("--fallido", "--fallidos", action="append", default=[])
    parser.add_argument("--constancia", type=Path)
    parser.add_argument("--puesto")
    parser.add_argument("--motivo", choices=tuple(sorted(MOTIVOS_RECIBO)))
    parser.add_argument("--agents-json", type=Path, default=DEFAULT_AGENTS_JSON)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--pool", action="store_true")
    return parser


def _probe_receipt_parser():
    """Parser aislado del subcomando ``recibo``; no comparte destinos."""
    parser = argparse.ArgumentParser(prog="resolver_asignacion.py recibo")
    parser.add_argument("--puesto", required=True)
    parser.add_argument("--candidato", required=True)
    parser.add_argument(
        "--motivo", required=True, choices=tuple(sorted(MOTIVOS_RECIBO))
    )
    parser.add_argument(
        "--rc",
        required=True,
        type=int,
        help="rc de la verificacion del candidato que autorizas, no del candidato que fallo",
    )
    parser.add_argument("--evidencia", required=True, type=Path)
    parser.add_argument("--constancia", required=True, type=Path)
    parser.add_argument("--agents-json", type=Path, default=DEFAULT_AGENTS_JSON)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv=None):  # noqa: C901
    """Before: recibe argumentos de resolucion. During: carga, resuelve y presenta el resultado. After: devuelve el codigo CLI."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "recibo":
        args = _probe_receipt_parser().parse_args(argv[1:])
        try:
            document, assignments = load_declaration(args.agents_json)
            backend_keys = document["ensemble_registry"]["backend_keys"]
            candidate = _probe_candidate(
                assignments, backend_keys, args.puesto, args.candidato
            )
            receipt = append_probe_receipt(
                args.constancia,
                args.puesto,
                candidate,
                args.motivo,
                args.rc,
                args.evidencia,
            )
        except (AsignacionError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(receipt, ensure_ascii=True, sort_keys=True))
        return 0
    args = _parser().parse_args(argv)
    try:
        document, assignments = load_declaration(args.agents_json)
        backend_keys = document["ensemble_registry"]["backend_keys"]
        if args.cadena_reserva is not None:
            if args.constancia is None:
                print("--constancia es obligatoria para una reserva", file=sys.stderr)
                return 2
            if args.motivo is None:
                print("--motivo es obligatorio para una reserva", file=sys.stderr)
                return 2
            result = next_reserve(
                assignments,
                backend_keys,
                args.cadena_reserva,
                args.fallido,
                args.excluir_familia,
                args.nivel,
            )
            result["modelo_fallido"] = [
                backend_keys[key]["model"]
                for key in args.fallido
                if key in backend_keys and isinstance(backend_keys[key], dict)
            ]
            receipt = append_reserve_receipt(
                args.constancia,
                result,
                args.motivo,
                puesto=args.puesto,
                fallido=args.fallido,
            )
            output = {
                "cadena": result["cadena"],
                "candidato": result["candidato"],
                "constancia": receipt,
                "familia": result["info"]["familia"],
                "nivel": result["info"]["nivel_min"],
                "orden": result["orden"],
                "saltados": result["saltados"],
            }
            if args.json:
                print(json.dumps(output, ensure_ascii=True, sort_keys=True))
            else:
                print(
                    f"{output['cadena']}: {output['candidato']['backend_key']} "
                    f"{output['familia']} {output['nivel']} ({output['orden']})"
                )
            return 0
        if args.puesto is None:
            print("puesto o --siguiente-reserva es obligatorio", file=sys.stderr)
            return 2
        result = resolve(
            assignments,
            args.puesto,
            backend_keys,
            args.excluir_familia,
            args.nivel,
            args.cuenta,
            args.cuentas_agotadas,
        )
    except SinCandidatoError as exc:
        print("; ".join(item["motivo"] for item in exc.saltados), file=sys.stderr)
        return 2
    except (AsignacionError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 3
    output = {
        "puesto": result["puesto"],
        "candidato": result["candidato"],
        "familia": result["info"]["familia"],
        "nivel": result["info"]["nivel_min"],
        "lanzamiento": result["info"]["lanzamiento"],
        "orden": result["orden"],
        "refugio": result["refugio"],
        "saltados": result["saltados"],
        "rotacion_duena": result["rotacion_duena"],
    }
    output = (
        {**output, "pool": _pool_for_result(assignments, backend_keys, args, result)}
        if args.pool
        else output
    )
    _emit_resolution(output, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
