#!/usr/bin/env python3
r"""Barrera de EJECUCION del bucle de gobierno 1->9->2 (WOT-2026-040b).

El problema que cierra (medido DOS veces)
-----------------------------------------
El bucle adversarial `1->9->2` (CONTRACT_AUDIT, MANAGER_REVIEW, CLOSE) vivia SOLO
en un prompt (`orchestrator_autonomous_ticket_batch.md`): texto que el ejecutor
debe ACORDARSE de honrar. Medido 2026-07-23: un ejecutor commiteo DOS tickets sin
correr el bucle y NINGUN gate lo detuvo -- lo cazo el usuario. 2a ocurrencia
2026-07-24, PEOR: el bucle SI corrio pero DEGRADADO -- 8 instancias del MISMO
modelo en vez de 4 perfiles x 2 ramas. Cero rastro verificable. Es el patron que
AGENTS.md llama "barrera cableada vs norma": una norma depende de que alguien se
acuerde; una barrera corre sola.

Que verifica (y que NO)
-----------------------
Por cada `commit_sha` de ticket que se le pasa, este guard exige en el scorecard
`>=N` receipts de EJECUCION (`event=="ronda"`) de ese SHA con `backend_key`
DISTINTO, un `challenge_nonce` que fue EMITIDO FUERA del ejecutor
(`emitted_nonces.jsonl`) ANTES de la ronda, y CONTENIDO en la respuesta. `N` es
proporcional al `deliverable_type` (un typo/doc no exige 9 lentes).

CONTAR POR INSTANCIA (C', DEC-bucle-doc-001)
--------------------------------------------
"N lentes distintas" significa N lentes en la MISMA corrida. Las rondas validas
de un sha se agrupan por `challenge_nonce` (cada nonce emitido fuera identifica
UNA corrida); el commit pasa sii ALGUNA instancia alcanza N con lentes
sustantivas, y las instancias que no llegan se NOMBRAN en el veredicto
(`per_nonce`), como ya se hacia con las mudas. Defecto que cierra (medido
2026-09-07): L730/L731/L732 comparten `c54b9deb...` y su UNION sumaba `4/4` sin
que ninguna corrida llegara sola a N -- el guard fusionaba fan-outs distintos.
Ademas, una ronda cuyo nonce no fue emitido para este commit se reporta en
`fabricated_rounds` (antes se descartaba con un `continue` mudo), y `loop-round`
rechaza un nonce ya usado con otro sha u otro `loop_id` (los 3 casos sucios de
la DEC).

SUSTANCIA, no solo independencia (WOT-2026-043q)
------------------------------------------------
`WOT-2026-040b` cerro la INDEPENDENCIA (N `backend_key` distintos) pero no la
SUSTANCIA: una lente que NO RESPONDE y una que RESPONDE VACIO eran
INDISTINGUIBLES para esta barrera -- ninguna condicion exigia contenido, asi que
N backends devolviendo cero bytes contaban como bucle EJECUTADO y el guard daba
rc=0. Ahora una ronda muda no cuenta como lente (`is_substantive`) y ademas se
NOMBRA en la salida, distinguiendo TRANSPORTE (no hubo llamada) de BACKEND (hubo
llamada y respondio vacio), porque exigen accion distinta.

El caso real que lo origino: un `service_tier` global invalido mataba a codex-cli
SIN emitir veredicto y SIN consumir tokens -- no llegaba a haber llamada-- y el
bucle se contabilizaba igual.

Adjudicado por el propio bucle 1->9->2 sobre esta cuestion de diseño (Codex final,
2026-07-24):
- El vector que MUERDE de verdad es "bucle DEGRADADO" (N llamadas al mismo modelo):
  lo cierra el recuento de `backend_key` DISTINTOS, no el nonce. El nonce es
  SECUNDARIO -- fuerza una ceremonia previa auditable y evita que el scorecard
  parezca evidencia sin challenge emitido.
- La independencia es OPERACIONAL, no criptografica: en dogfooding el mismo agente
  puede emitir y ejecutar. Por eso NO probamos "otro actor"; probamos "paso previo
  separado, no derivable de los receipts". El `issuer_backend_key` del emisor NO
  cuenta como lente ejecutora para satisfacer N, y la emision debe ser ANTERIOR a
  los receipts (`issued_before_ts < receipt.ts`).
- Se EXIGE el join DUAL: nonce emitido fuera Y copiado dentro de cada receipt. Si
  viviera solo fuera, el join por commit probaria que hubo UN nonce, no que cada
  backend respondio a ESE challenge.

NON-GOALS (STOP de degeneracion, WOT-2026-024u/025c honrado en vivo)
--------------------------------------------------------------------
Este guard NO juzga la CALIDAD semantica del review (imposible sin oraculo, es
025f-shaped). NO descubre por su cuenta que commits pertenecen al vuelo ni deriva
N adivinando: recibe `commit_sha` y `min_distinct_backends` como ENTRADAS. NO
tokeniza prosa ni analiza invocaciones. Es un CONTADOR estructural con un join,
nada mas: por eso cabe entero y no degenera en un subsistema.

Rechazos explicitos (fail-closed)
---------------------------------
- Una fila con `event != "ronda"` (p.ej. `adjudicate`) NO cuenta como ejecucion:
  `adjudicate` appendea campos controlados por CLI (`--evidence`,
  `--adjudicator-backend`), es fabricable a mano. Solo `event=="ronda"` -- que
  escribe `_record_round` tras un `send_to_profile` real-- prueba ejecucion.
- Un receipt cuyo `challenge_nonce` no esta en `emitted_nonces.jsonl` (para ese
  commit+loop) se DESCARTA: es un nonce fabricado.
- Un receipt cuyo nonce se emitio DESPUES de la ronda se descarta (la ceremonia
  previa no ocurrio).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parent.parent
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))
if str(MOTOR_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT / "scripts"))

import ensemble_dispatch as _dispatch  # noqa: E402
from bus.ticket_id import TICKET_ID_PATTERN, TICKET_ID_RE  # noqa: E402
from ensemble_dispatch import (  # noqa: E402
    _read_scorecard,
    read_emitted_nonces,
    resolve_governed_commit_sha,
    selectable_profiles,
)
from scripts.flight.verify_user_authorization import (  # noqa: E402
    INTEGRATION_CUTOFF,
    LEVEL_GATE_VERSION as _LEVEL_GATE_VERSION,
)


def load_motor_config() -> dict:
    """Before: ``ensemble_dispatch`` is loaded, maybe with a test double in place.
    During: look the loader up at call time instead of keeping an import-time copy.
    After: return the config that ``ensemble_dispatch`` would return right now.
    """
    return _dispatch.load_motor_config()


# N minimo de lentes distintas por deliverable_type. El 1->9->2 canonico son 9
# lentes (4 perfiles x 2 ramas + 1 lector-FS) pero como MUCHO 6 backend_key
# DISTINTOS (BA01,BA05,BA10-13). Exigir 9 backends distintos parte de premisa
# falsa (solo hay 6): el minimo real de INDEPENDENCIA es "no todo el mismo
# modelo". Rigor proporcional: un typo no exige la ceremonia completa.
DEFAULT_MIN_DISTINCT_BACKENDS = {
    "code": 4,
    "mixed": 4,
    "analysis": 3,
    "research": 2,
    "documentation": 2,
}
# Fallback conservador cuando el deliverable_type es desconocido: el mas estricto.
FALLBACK_MIN_DISTINCT = 4
_LEVEL_ORDER = {"base": 0, "medio": 1, "alto": 2, "premium": 3}
LEVEL_GATE_VERSION = _LEVEL_GATE_VERSION
# Estos objetos quedan registrados, pero no acreditan el codigo. Es una tupla:
# con un conjunto, una fila corrupta con `objeto` no hasheable reventaria.
NON_ACCREDITING_ROUND_OBJECTS = ("ficha", "sin_ticket", "sin_commit", "retro")


def validate_level_receipt(row: dict) -> dict[str, object]:
    """Valida grandfather y autorizacion mínima de una fila de ronda."""
    marker = row.get("nivel_gate_version")
    raw_ts = row.get("ts")
    try:
        stamp = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return {"ok": False, "reason": "nivel-no-autorizado"}
    if not marker:
        if stamp < INTEGRATION_CUTOFF:
            return {"ok": True, "reason": "grandfather"}
        return {"ok": False, "reason": "nivel-no-autorizado"}
    maximum = row.get("nivel_max_uso")
    effective = row.get("nivel_clave")
    if _LEVEL_ORDER.get(str(effective), 3) > _LEVEL_ORDER.get(
        str(maximum), -1
    ) and not row.get("peticion"):
        return {"ok": False, "reason": "nivel-no-autorizado"}
    return {"ok": True, "reason": "nivel-gate"}


class FamilyResolutionError(ValueError):
    """Before: se recibe una pareja backend/modelo y un mapa de familias.

    During: resuelve la familia con las reglas exacta, mono-modelo y modelo
    normalizado, rechazando coincidencias ausentes o ambiguas.
    After: la familia queda determinada o se lanza este error fail-closed.
    """


def model_family(
    backend: str | None,
    model: str | None,
    family_map: dict[tuple[str, str | None], str] | None = None,
) -> str:
    """Resuelve una familia sin usar coincidencias parciales.

    Before: `backend` y `model` son los valores declarados por una lente;
        `family_map` opcional contiene claves `(backend, model)`.
    During: prueba la pareja exacta, la entrada mono-modelo del backend y un
        indice de modelos normalizados, detectando ambiguedad entre familias.
    After: devuelve una familia no vacia o lanza `FamilyResolutionError`.
    """
    if family_map is None:
        from ensemble_dispatch import MODEL_FAMILY_MAP

        family_map = MODEL_FAMILY_MAP
    if not isinstance(backend, str) or not backend:
        raise FamilyResolutionError(f"backend invalido: {backend!r}")
    exact = family_map.get((backend, model))
    if exact:
        return exact
    mono = family_map.get((backend, None))
    if mono:
        return mono
    if not isinstance(model, str) or not model:
        raise FamilyResolutionError(
            f"sin familia para backend/modelo {backend!r}/{model!r}"
        )
    normalized = model.split("/", 1)[-1].casefold()
    matches = _normalized_family_matches(model, family_map)
    if len(matches) > 1:
        raise FamilyResolutionError(
            f"modelo normalizado ambiguo {normalized!r}: {sorted(matches)}"
        )
    if matches:
        return next(iter(matches))
    raise FamilyResolutionError(
        f"sin familia para backend/modelo {backend!r}/{model!r}"
    )


def _normalized_family_matches(
    model: str, family_map: dict[tuple[str, str | None], str]
) -> set[str]:
    """Busca familias por modelo normalizado con igualdad exacta.

    Before: `model` es un modelo no vacio y `family_map` es el mapa de familias.
    During: elimina solo el prefijo de transporte y compara en `casefold`.
    After: devuelve todas las familias que casan exactamente; no hace I/O.
    """
    normalized = model.split("/", 1)[-1].casefold()
    return {
        family
        for (_mapped_backend, mapped_model), family in family_map.items()
        if isinstance(mapped_model, str)
        and family
        and mapped_model.split("/", 1)[-1].casefold() == normalized
    }


FORBIDDEN_WRITER_VARIANTS = frozenset({"sol"})  # cubre gpt-6.1-sol y gpt-6.2-sol


def _writer_model_variant(model: str) -> str:
    """Extrae la variante final del modelo del escritor.

    Before: ``model`` es una cadena de modelo, posiblemente con prefijo de
        proveedor o transporte separado por ``:`` o ``/``.
    During: conserva el ultimo segmento y devuelve el ultimo token separado por
        ``-``, normalizado con ``strip`` y ``casefold``.
    After: devuelve la variante comparable, sin realizar I/O.
    """
    segment = model.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    return segment.rsplit("-", 1)[-1].strip().casefold()


def _normalized_writer_model(model: str) -> str:
    """Normaliza un modelo completo para certificar paridad de despacho.

    Before: ``model`` es una cadena no vacia declarada o ejecutada.
    During: elimina prefijos de proveedor/transporte ``:`` y ``/`` y aplica
        ``strip``/``casefold`` para comparar la identidad declarada.
    After: devuelve una forma canonica estable, sin I/O.
    """
    return model.rsplit(":", 1)[-1].rsplit("/", 1)[-1].strip().casefold()


def validate_writer_model(model: str | None) -> dict[str, object]:
    """Valida que el modelo del escritor codex sea explicito y admisible.

    Before: ``model`` es el valor de ``target.model`` o ``None`` si no se
        declaro.
    During: rechaza valores ausentes y cualquier variante incluida en la lista
        de prohibiciones del escritor.
    After: devuelve ``ok`` y una razon determinista para admision o bloqueo.
    """
    if not isinstance(model, str) or not model.strip():
        return {
            "ok": False,
            "reason": "WOT-2026-266a: falta target.model explicito (el defecto del CLI es sol)",
        }
    if _writer_model_variant(model) in FORBIDDEN_WRITER_VARIANTS:
        return {
            "ok": False,
            "reason": (
                f"WOT-2026-266a: variante sol prohibida para escritor codex ({model})"
            ),
        }
    return {"ok": True, "reason": "modelo declarado valido"}


def check_writer_model_parity(
    declared: str | None, executed: str | None
) -> dict[str, object]:
    """Certifica que el modelo ejecutado coincide con el modelo declarado.

    Before: ``declared`` y ``executed`` son los valores registrados en LISTO,
        o ``None`` cuando falta una de las dos señales.
    During: normaliza ambas identidades y bloquea cualquier ausencia o
        divergencia.
    After: devuelve ``ok`` y una razon determinista para admision o bloqueo.
    """
    if (
        not isinstance(declared, str)
        or not declared.strip()
        or not isinstance(executed, str)
        or not executed.strip()
    ):
        return {
            "ok": False,
            "reason": (
                "WOT-2026-266a: declaredModel/executedModel ausente; "
                "divergencia no certificable"
            ),
        }
    if (
        _writer_model_variant(declared) in FORBIDDEN_WRITER_VARIANTS
        or _writer_model_variant(executed) in FORBIDDEN_WRITER_VARIANTS
    ):
        return {
            "ok": False,
            "reason": (
                "WOT-2026-266a: variante sol prohibida en declaredModel/executedModel"
            ),
        }
    declared_normalized = _normalized_writer_model(declared)
    executed_normalized = _normalized_writer_model(executed)
    if declared_normalized != executed_normalized:
        return {
            "ok": False,
            "reason": (
                "WOT-2026-266a: divergencia declaredModel="
                f"{declared} != executedModel={executed}; admision bloqueada"
            ),
        }
    return {"ok": True, "reason": "declaredModel == executedModel"}


def min_distinct_for(deliverable_type: str | None) -> int:
    """N minimo de backend_key distintos para un deliverable_type.

    Un tipo desconocido cae al fallback ESTRICTO (fail-closed): mejor exigir de
    mas y que el orquestador declare el tipo, que colar un bucle degradado.
    """
    if not deliverable_type:
        return FALLBACK_MIN_DISTINCT
    return DEFAULT_MIN_DISTINCT_BACKENDS.get(
        deliverable_type.strip().lower(), FALLBACK_MIN_DISTINCT
    )


# WOT-2026-143a (opcion B del usuario, 2026-10-30): el bucle se exige por TICKET
# sobre su ultimo commit (el escritor de objetivos emite solo ese). Estos 15 SHA
# son el ultimo commit de tickets del vuelo vuelo-20261026b que se integraron SIN
# bucle de >=N lentes: DEUDA HISTORICA declarada por SHA40 EXACTO (igualdad, nunca
# prefijo ni patron) con su ficha como criterio de salida (el valor). Un SHA que no
# este aqui y quede bajo el minimo sigue FALLANDO. Una entrada sale de aqui cuando
# su ficha la salda con un bucle real; reescribir historia invalida la entrada
# (remapear con scripts/remap_evidence_shas.py).
HISTORIC_LOOP_DEBT: dict[str, str] = {
    "10f1f2f69612445bcc1dbdcc403423844a01d126": "WOT-2026-143b",  # 125b
    "43f973f22c97ead0f725a91e2ec50c4d77659c05": "WOT-2026-143b",  # 125c
    "6e8d0e5c1a2049ba72e42874de65f9ba8912af25": "WOT-2026-143b",  # 129b
    "8c30c2c02131103fede8ef9347b9b91826a21663": "WOT-2026-143b",  # 129l
    "4979505062ff26f64ea70771510a69c2a1ce5460": "WOT-2026-143b",  # 129u
    "484f5bb1285c3c638ba0e5292bb93996320555d8": "WOT-2026-143b",  # 129y
    "024306127b2d8fa41d6c17e907a7130c95f565ae": "WOT-2026-143b",  # 131a
    "4760368e37c57d7e000f4a8309eeb3caece4d511": "WOT-2026-143b",  # 136a
    "c16cdb505ddb6013d40f9fce3be35f6974771731": "WOT-2026-143b",  # 136b
    "2785da27ada9e6c2db7b3b91753947cfb198c07c": "WOT-2026-143b",  # 136c
    "00a01d848ee2805ef0d9030395cef6f09ca55e45": "WOT-2026-143b",  # 136d
    "749e8eb8c16704006c7552fa8f484f36745afabb": "WOT-2026-143b",  # 136e
    "63ddd2a0484897cbe30e57f7c1c41f432452e1e8": "WOT-2026-143b",  # 136f
    "83cd618c378579a0d91fd901ab7137617193db6a": "WOT-2026-143b",  # 136g
    "bb9cb51890c6d3756f50010d50a7d280b93b2bc9": "WOT-2026-143b",  # 136j
}


def historic_debt_ficha(commit_sha: str) -> str | None:
    """Ficha de salida si `commit_sha` es deuda historica DECLARADA, si no None.

    Before: `commit_sha` es el sha tal cual lo declara el objetivo.
    During: igualdad EXACTA contra `HISTORIC_LOOP_DEBT` (un sha abreviado o con
        el mismo prefijo NO casa: fail-closed).
    After: el valor (ficha) o None. Sin I/O.
    """
    return HISTORIC_LOOP_DEBT.get(commit_sha)


# WOT-2026-129y: cobertura elegible DECLARADA (fuente unica, D1 del
# work_plan). La fuente es `agents.json::ensemble_registry.eligible_coverage`,
# campo versionado del motor, NO el roster del vuelo (externo no versionado;
# ver D1 por el motivo completo). El roster sigue siendo la expectativa de
# sesion; este gate no lo lee.
COVERAGE_POLICIES = frozenset({"declared", "strict"})
COVERAGE_SOURCE_LABEL = "agents.json::ensemble_registry.eligible_coverage"


def _coverage_key(phase: str | None, delivery_authority: str | None) -> str | None:
    """Clave ``"<PHASE>:<DELIVERY_AUTHORITY>"``; None => sin cobertura (legacy)."""
    if not phase or not delivery_authority:
        return None
    return f"{phase}:{delivery_authority}"


def _validate_coverage_keys(entry: dict, config: dict) -> str | None:
    """Parte de claves de ``validate_coverage_entry`` (backend_keys + excluded).

    Before: entry ya sabido que es dict.
    During: valida tipo/contenido de ``backend_keys`` (strings no vacios, sin
        duplicados, todas en ``ensemble_registry.backend_keys``) y la forma de
        ``excluded_backend_keys`` sin solape.
    After: reason ``invalid_coverage: ...`` o None.
    """
    backend_keys = entry.get("backend_keys")
    if not isinstance(backend_keys, list) or not backend_keys:
        return "invalid_coverage: backend_keys ausente o vacio"
    if any(not isinstance(k, str) or not k.strip() for k in backend_keys):
        return "invalid_coverage: backend_keys contiene valores que no son strings no vacios"
    if len(set(backend_keys)) != len(backend_keys):
        return "invalid_coverage: backend_keys con duplicados"
    registry = (config.get("ensemble_registry") or {}).get("backend_keys") or {}
    unknown = sorted(k for k in backend_keys if k not in registry)
    if unknown:
        return (
            "invalid_coverage: claves ausentes de "
            f"ensemble_registry.backend_keys: {unknown}"
        )
    excluded = entry.get("excluded_backend_keys") or []
    if not isinstance(excluded, list) or any(not isinstance(k, str) for k in excluded):
        return "invalid_coverage: excluded_backend_keys debe ser lista de strings"
    both = sorted(set(backend_keys) & set(excluded))
    if both:
        return f"invalid_coverage: claves a la vez elegibles y excluidas: {both}"
    return None


def validate_coverage_entry(entry: object, config: dict) -> str | None:
    """Valida la DECLARACION de una entrada de cobertura (D2, fail-closed).

    Before: ``entry`` es el valor declarado en
        ``ensemble_registry.eligible_coverage[key]``; ``config`` el motor
        config cargado (para contrastar con ``ensemble_registry.backend_keys``).
    During: valida las claves via ``_validate_coverage_keys`` y despues
        ``policy`` en {declared, strict} (default strict), ``min_distinct``
        entero en [2, len(backend_keys)] y ``exempt_tickets`` opcional de
        strings.
    After: None si la declaracion es valida; si no, un reason ``invalid_*``
        que el veredicto publica (nunca se degrada a legacy en silencio).
    """
    if not isinstance(entry, dict):
        return "invalid_coverage: la entrada no es un objeto JSON"
    keys_reason = _validate_coverage_keys(entry, config)
    if keys_reason is not None:
        return keys_reason
    policy = entry.get("policy", "strict")
    if policy not in COVERAGE_POLICIES:
        return f"invalid_coverage: policy {policy!r} fuera de declared|strict"
    min_distinct = entry.get("min_distinct")
    if isinstance(min_distinct, bool) or not isinstance(min_distinct, int):
        return "invalid_coverage: min_distinct debe ser un entero"
    backend_keys = entry.get("backend_keys") or []
    if min_distinct < 2 or min_distinct > len(backend_keys):
        return (
            f"invalid_coverage: min_distinct {min_distinct} fuera de "
            f"[2, {len(backend_keys)}]"
        )
    exempt = entry.get("exempt_tickets") or []
    if not isinstance(exempt, list) or any(not isinstance(t, str) for t in exempt):
        return "invalid_coverage: exempt_tickets debe ser lista de strings"
    return _validate_reserve_fields(entry, config)


def _validate_reserve_fields(entry: dict, config: dict) -> str | None:
    """Valida los campos OPCIONALES de reserva de una entrada (WOT-2026-152t).

    Before: ``entry`` es un dict que ya paso ``_validate_coverage_keys`` (sus
        ``backend_keys`` y ``excluded_backend_keys`` son validas).
    During: sin las claves ``reserve_backend_keys`` ni ``reserve_after_timeouts``
        no hay nada que validar (mecanismo APAGADO, camino legacy). Con la
        PRESENCIA de cualquiera de las dos (aunque valga null) exige AMBOS: lista no vacia, sin duplicados, de claves de
        ``ensemble_registry.backend_keys`` y disjunta de ``backend_keys`` y de
        ``excluded_backend_keys``; y ``reserve_after_timeouts`` entero >= 1
        (el N de la politica es DECLARADO, nunca un default implicito).
    After: reason ``invalid_coverage: ...`` o None. Una entrada con reserva
        invalida bloquea el veredicto (fail-closed), nunca se ignora.
    """
    if "reserve_backend_keys" not in entry and "reserve_after_timeouts" not in entry:
        return None
    # Un campo PRESENTE con valor null cuenta como DECLARADO (e invalido): solo la
    # AUSENCIA de ambas claves apaga el mecanismo.
    keys = entry.get("reserve_backend_keys")
    n = entry.get("reserve_after_timeouts")
    if not isinstance(keys, list) or not keys:
        return "invalid_coverage: reserve_backend_keys ausente o vacio"
    if any(not isinstance(k, str) or not k.strip() for k in keys):
        return "invalid_coverage: reserve_backend_keys contiene valores que no son strings no vacios"
    if len(set(keys)) != len(keys):
        return "invalid_coverage: reserve_backend_keys con duplicados"
    registry = (config.get("ensemble_registry") or {}).get("backend_keys") or {}
    unknown = sorted(k for k in keys if k not in registry)
    if unknown:
        return (
            "invalid_coverage: reserve_backend_keys ausentes de "
            f"ensemble_registry.backend_keys: {unknown}"
        )
    taken = set(entry.get("backend_keys") or []) | set(
        entry.get("excluded_backend_keys") or []
    )
    clash = sorted(set(keys) & taken)
    if clash:
        return (
            "invalid_coverage: reserve_backend_keys ya son elegibles o estan "
            f"excluidas: {clash}"
        )
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        return (
            "invalid_coverage: reserve_after_timeouts debe ser un entero >= 1 "
            "(obligatorio con reserva)"
        )
    return None


def load_eligible_coverage(
    config: dict, phase: str | None, delivery_authority: str | None
) -> tuple[dict | None, str | None, str | None]:
    """Carga y valida la entrada de cobertura para (fase, delivery_authority).

    Before: ``config`` ya cargado; phase/authority vienen del caller (CLI o
        audit; sin AMBOS no hay cobertura -> camino legacy intacto).
    During: busca ``ensemble_registry.eligible_coverage["<PHASE>:<AUTHORITY>"]``
        y lo pasa por ``validate_coverage_entry``.
    After: ``(entry, None, key)`` valida; ``(None, None, None)`` sin cobertura
        declarada (legacy); ``(None, reason, key)`` declarada pero INVALIDA
        (fail-closed: el veredicto publica el reason, no degrada).
    """
    key = _coverage_key(phase, delivery_authority)
    if key is None:
        return None, None, None
    registry = config.get("ensemble_registry") or {}
    coverage = registry.get("eligible_coverage")
    if not isinstance(coverage, dict) or key not in coverage:
        return None, None, None
    entry = coverage[key]
    reason = validate_coverage_entry(entry, config)
    if reason is not None:
        return None, reason, key
    return entry, None, key  # type: ignore[return-value]


def coverage_for_root(
    loaded: tuple[dict | None, str | None, str | None],
    project_root: Path | None,
    config: dict,
) -> tuple[dict | None, str | None, str | None]:
    """La cobertura tal como vale en ``project_root`` (WOT-2026-184s).

    Before: ``loaded`` es lo que devolvio ``load_eligible_coverage``; ``project_root``
        es el repo cuyas rondas se miran, o None si no se sabe.
    During: en un destino con equipo, cada clave de un modelo retirado alli deja su
        sitio a la de su sustituto; si el sustituto no tiene clave, no cuenta ninguna.
    After: ``loaded`` sin tocar en el motor y en los demas destinos. Si la lista de
        destinos o la tabla no se entienden, un motivo ``invalid_coverage``: bloquea.
    """
    entry, _reason, coverage_key = loaded
    if entry is None or project_root is None:
        return loaded
    from scripts.flight.resolver_asignacion import lentes_de_destino

    try:
        swaps = lentes_de_destino(project_root, config)
    except ValueError as exc:
        return None, f"invalid_coverage: {exc}", coverage_key
    if not swaps:
        return loaded
    keys = dict.fromkeys(swaps.get(key, key) for key in entry["backend_keys"])
    entry = {**entry, "backend_keys": [key for key in keys if key]}
    return entry, None, coverage_key


def effective_eligible(
    entry: dict, config: dict
) -> tuple[set[str], list[dict[str, str]]]:
    """Elegibles efectivos de una entrada VALIDA y las declaradas retiradas (D3).

    Before: ``entry`` paso ``validate_coverage_entry`` (D2 garantiza
        ``backend_keys`` disjuntas de ``excluded_backend_keys``).
    During: elegible = cada ``backend_keys`` cuyo registry ``status`` sea
        ``active``; una declaracion vencida (status deprecated/archived) NO
        cuenta aunque siga en la lista. Las ``excluded_backend_keys`` son
        disjuntas por validacion: su efecto es dar reason ``excluded`` a las
        RONDAS de esas claves (ver ``apply_eligible_reasons``), no remover
        declaradas.
    After: ``(elegibles, removed)`` con ``removed`` =
        ``[{backend_key, reason: retired(status=...)}]``.
    """
    registry = config["ensemble_registry"]["backend_keys"]
    eligible: set[str] = set()
    removed: list[dict[str, str]] = []
    for key in entry["backend_keys"]:
        status = (registry.get(key) or {}).get("status")
        if status != "active":
            removed.append({"backend_key": key, "reason": f"retired(status={status})"})
            continue
        eligible.add(key)
    return eligible, removed


def apply_eligible_reasons(
    entry: dict, removed: list[dict[str, str]]
) -> dict[str, str]:
    """Mapa backend_key -> reason para rondas que NO cuentan (D3).

    Before: entrada valida (disjuncion D2 ya garantizada) + ``removed`` de
        ``effective_eligible``.
    During: prioridad ``retired(status=...)`` (declarada vencida) sobre
        ``excluded`` (declarada prohibida para esta clave, p. ej. BA05 por
        WOT-2026-129r); lo demas cae a ``not_in_eligible_set`` en el caller.
    After: dict lookup por clave.
    """
    reasons = {r["backend_key"]: r["reason"] for r in removed}
    for key in entry.get("excluded_backend_keys") or []:
        reasons.setdefault(key, "excluded")
    return reasons


def apply_eligibility(
    verdict: dict,
    eligible: set[str],
    reason_map: dict[str, str],
    extra_by_nonce: dict[str, set[str]] | None = None,
) -> dict:
    """Filtra el veredicto a las claves ELEGIBLES (D3) sin tocar audit_commit.

    Before: ``verdict`` recien devuelto por ``audit_commit`` con
        ``min_distinct`` = minimo YA aplicado; ``eligible`` de
        ``effective_eligible``; ``reason_map`` de ``apply_eligible_reasons``.
    During: por cada instancia (nonce) separa backends elegibles de los que
        corrieron pero no cuentan (reason: ``reason_map`` si la conoce, si no
        ``not_in_eligible_set``); recalcula ``distinct`` e ``ok`` POR
        INSTANCIA (C' intacto) y la union diagnosticable. WOT-2026-152t:
        ``extra_by_nonce`` (opcional, de ``reserve_activation``) AMPLIA el
        conjunto elegible de ESA instancia con las reservas activadas; None o
        sin entrada para el nonce = comportamiento anterior byte a byte. El
        veto de ``level_failures`` del commit auditado se conserva al recalcular
        ``verdict["ok"]``.
    After: mismo dict mutado con ``distinct_backends`` filtrado,
        ``not_eligible_backends``, ``declared_removed`` y ``ok`` recalculado.
        ``ok`` permanece False si el veredicto tiene ``level_failures``.
    """
    seen: dict[str, str] = {}
    extra = extra_by_nonce or {}
    for entry in verdict.get("per_nonce", []):
        allowed = eligible | extra.get(entry.get("nonce"), set())
        keep: list[str] = []
        for bk in entry.get("backends", []):
            if bk in allowed:
                keep.append(bk)
            else:
                seen.setdefault(bk, reason_map.get(bk, "not_in_eligible_set"))
        entry["ineligible"] = [
            bk for bk in entry.get("backends", []) if bk not in allowed
        ]
        entry["backends"] = keep
        entry["distinct"] = len(keep)
        entry["ok"] = len(keep) >= verdict["min_distinct"]
    allowed_any = eligible.union(*extra.values()) if extra else eligible
    verdict["distinct_backends"] = [
        bk for bk in verdict.get("distinct_backends", []) if bk in allowed_any
    ]
    verdict["not_eligible_backends"] = [
        {"backend_key": k, "reason": r} for k, r in sorted(seen.items())
    ]
    verdict["ok"] = any(
        entry.get("ok") for entry in verdict.get("per_nonce", [])
    ) and not verdict.get("level_failures")
    return verdict


def _apply_declared_policy(
    plan: dict,
    entry: dict,
    min_distinct: int | None,
    coverage_key: str,
    *,
    phase: str | None,
    delivery_authority: str | None,
) -> None:
    """policy=declared: minimo aplicado = el declarado, con piso 2 (DoD 3).

    Before: plan/base ya inicializado; entry valida con policy declared.
    During: sin override -> aplica el declarado (origen eligible_coverage);
        override < declarado -> BLOQUEO (D5: no invalida el minimo derivado);
        override >= declarado -> se aplica (mas estricto, origen cli-override).
    After: plan mutado (applied_min, min_origen, block_reason).
    """
    declared_min = max(2, int(entry["min_distinct"]))
    if min_distinct is None:
        plan["applied_min"] = declared_min
        plan["min_origen"] = "eligible_coverage"
        return
    if min_distinct < declared_min:
        plan["applied_min"] = declared_min
        plan["min_origen"] = "eligible_coverage"
        plan["block_reason"] = (
            f"override_below_declared_min: --min-distinct {min_distinct} < "
            f"minimo declarado {declared_min} de {coverage_key} "
            f"({COVERAGE_SOURCE_LABEL}); el override no puede invalidar el "
            f"minimo derivado (fase={phase}, delivery_authority="
            f"{delivery_authority}, WOT-2026-129y D5)"
        )
        return
    plan["applied_min"] = min_distinct
    plan["min_origen"] = "cli-override"


def _apply_strict_policy(
    plan: dict,
    eligible: set[str],
    min_distinct: int | None,
    policy_min: int,
    coverage_key: str,
    *,
    phase: str | None,
    deliverable_type: str | None,
) -> None:
    """policy=strict: minimo = policy(deliverable); elegibles < policy -> DoD 2.

    Before: plan/base inicializado; eligible ya calculado.
    During: si la cobertura declarada tiene MENOS claves elegibles que las que
        el contrato exige -> ``contrato_inalcanzable`` ANTES de mirar rondas
        (fase, tipo, cobertura, elegibles y minimo nombrados; sin union de
        nonces ni precedentes: la unica exencion es la lista declarada).
    After: plan mutado (block_reason cuando el contrato es inalcanzable).
    """
    if len(eligible) < policy_min:
        plan["block_reason"] = (
            f"contrato_inalcanzable: fase={phase} "
            f"tipo={deliverable_type or 'desconocido'} "
            f"cobertura={COVERAGE_SOURCE_LABEL} clave={coverage_key} "
            f"elegibles={sorted(eligible)} minimo_exigido={policy_min}; "
            "el contrato exige mas claves que las elegibles (conteo por "
            "nonce/instancia, sin union ni reutilizacion de precedentes)"
        )


def _coverage_plan(
    *,
    coverage_entry: dict | None,
    coverage_reason: str | None,
    coverage_key: str | None,
    exempt: bool,
    cfg: dict | None,
    phase: str | None,
    delivery_authority: str | None,
    deliverable_type: str | None,
    min_distinct: int | None,
    policy_min: int,
) -> dict:
    """Resuelve el minimo a aplicar y el motivo de bloqueo de UN commit (D4-D6).

    Before: cobertura ya cargada (o None), exempt ya calculado por ticket,
        cfg cargado cuando hubo fase+authority.
    During: orden: declaracion invalida -> bloqueo; sin cobertura o ticket
        EXENTO -> plan legacy (policy/cli, piso absoluto 2, sin filtro);
        policy declared -> minimo declarado con reglas de override (D5);
        policy strict -> policy(deliverable) + DoD 2 si elegibles < policy.
    After: dict {applied_min, min_origen, block_reason, eligible, removed,
        override_below_policy}.
    """
    plan: dict = {
        "applied_min": min_distinct if min_distinct is not None else policy_min,
        "min_origen": "cli-override" if min_distinct is not None else "policy",
        "block_reason": None,
        "eligible": None,
        "removed": [],
        "override_below_policy": min_distinct is not None and min_distinct < policy_min,
    }
    if plan["applied_min"] < 2:
        # Piso absoluto de independencia (D5): el override nunca baja de 2.
        plan["applied_min"] = 2
    if coverage_reason is not None:
        plan["block_reason"] = coverage_reason
        return plan
    if coverage_entry is None or coverage_key is None or exempt or cfg is None:
        return plan
    eligible, removed = effective_eligible(coverage_entry, cfg)
    plan["eligible"] = eligible
    plan["removed"] = removed
    if coverage_entry.get("policy", "strict") == "declared":
        _apply_declared_policy(
            plan,
            coverage_entry,
            min_distinct,
            coverage_key,
            phase=phase,
            delivery_authority=delivery_authority,
        )
    else:
        _apply_strict_policy(
            plan,
            eligible,
            min_distinct,
            policy_min,
            coverage_key,
            phase=phase,
            deliverable_type=deliverable_type,
        )
    return plan


# Marcador que `_record_round` escribe en `evidencia` cuando el backend no
# devolvio texto. Es el observable HISTORICO de una ronda muda: existe en el
# scorecard desde antes de `output_chars`, y por eso el criterio lo acepta como
# senal equivalente en filas antiguas.
EMPTY_EVIDENCIA_MARKER = "(respuesta vacia)"

# Prefijo de `failure_mode` que escribe el watchdog de `loop-round`
# (WOT-2026-152s-1, `ensemble_dispatch._record_watchdog_timeout`): distingue el
# timeout de una ronda muda (sin failure_mode) y de un fallo de transporte
# (`transport_failed:`). Es una constante PROPIA y no un import de
# `ensemble_dispatch`: este modulo no depende de el para leer el scorecard.
TIMEOUT_FAILURE_PREFIX = "timeout:"

# WOT-2026-152t: segunda forma de "lente colgada" que HOY deja el scorecard: el
# timeout INTERNO del backend (`RuntimeError: backend CLI sin respuesta tras
# <N>s; ...`, `ensemble_dispatch.py`, redaccion de antes de 152s-2). Medido 2026-11-01: 30
# filas reales con esta forma y 0 con `timeout:` en el scorecard del workspace.
# Constante PROPIA (este modulo no importa el texto de `ensemble_dispatch`); un
# test-contrato lee el literal del fuente del emisor para que una deriva del
# mensaje ponga rojo. WOT-2026-152s-2: desde ese ticket el timeout interno escribe
# `timeout: RuntimeError: backend CLI sin respuesta tras ...` (el marcador sigue
# dentro) y `is_hang_row` cuenta UNA vez cada fila; las 30 filas historicas
# `unexpected: RuntimeError: ...` no se reclasifican y siguen contando como hoy.
INTERNAL_TIMEOUT_MARKER = "backend CLI sin respuesta tras"

# Invisibles Unicode que `str.strip()` NO elimina y que, solos, no son una
# aportacion: zero-width space/non-joiner/joiner, BOM/zero-width no-break y el
# espacio ideografico. No es un umbral de longitud (ver `is_substantive`): es la
# misma nocion de "vacio" que ya aplica `_record_round`, extendida a los
# caracteres que su `.strip()` deja pasar.
_INVISIBLE_CHARS = "".join(
    (
        # escapes, no literales: en el fuente son indistinguibles de un espacio
        # normal y ruff los marca como ambiguos (RUF001).
        chr(0x200B),  # zero-width space
        chr(0x200C),  # zero-width non-joiner
        chr(0x200D),  # zero-width joiner
        chr(0xFEFF),  # zero-width no-break space (BOM)
        chr(0x3000),  # ideographic space
        chr(0x00A0),  # no-break space
    )
)


def is_substantive(row: dict) -> bool:
    """True sii la ronda APORTO contenido. Falso sii corrio y callo.

    DESVIACION DECLARADA DEL DoD (b) de WOT-2026-043q. El DoD pedia "umbral =
    constante declarada, justificada con BARRIDO sobre el scorecard REAL,
    publicando AMBOS bordes de la meseta". **Aqui NO hay umbral de longitud, y la
    desviacion es deliberada**: el barrido se hizo y REFUTO la premisa del DoD.
    `evidencia` -- el unico campo de tamano que existia-- se guarda truncada a 500
    caracteres (249 de 472 rondas historicas caen EXACTAMENTE en el tope) y una
    respuesta sustantiva almacenada fuera de linea ocupa ~46 caracteres
    ("raw/router__lectura__dif__qwen3.6.json (2134c)"): cualquier umbral sobre ese
    campo marcaria muda una ronda de 2134 caracteres, un falso positivo POR
    CONSTRUCCION. Por eso se anadio `output_chars` (medida EXACTA) y el criterio
    es `== 0`, que es una MEDICION, no una constante ajustable a ojo.

    LIMITE CONOCIDO de esa decision (declarado, no descubierto luego): una
    respuesta de RUIDO no vacia ("ok", "si") cuenta como sustantiva. Filtrar eso
    es juzgar CALIDAD SEMANTICA, que es competencia del adjudicador
    (`failure_mode`, que este criterio ya respeta) y que en el gate reproduciria
    el muro de WOT-2026-025c. Si algun dia se quiere un `MIN_OUTPUT_CHARS`, ahora
    SI hay con que barrerlo: `output_chars` empieza a acumular datos desde este
    ticket -- antes no existia el dato, asi que el barrido pedido por el DoD era
    literalmente imposible sobre el historico.

    Criterio (fail-OPEN ante ausencia de dato, a proposito):
    - `output_chars == 0` -> muda.
    - `outcome == "no-aportacion"` -> muda (lo deriva `_record_round` desde el
      texto vacio, y tambien lo fija el filtro de lente).
    - `evidencia == "(respuesta vacia)"` -> muda.
    - Sin ninguna de esas senales -> SUSTANTIVA.

    La ultima clausula es el anti-falso-positivo: las filas anteriores a este
    ticket no llevan `output_chars`, y tratar "campo ausente" como muda
    invalidaria RETROACTIVAMENTE bucles ya corridos -- un gate que hace eso es
    inservible y se le rodea (leccion WOT-2026-042x). Medido sobre el scorecard
    real ANTES de endurecer: de 16 commits con fan-out, solo 2 pierden una lente
    (5990486: 5->4, ea02701: 7->6) y NINGUNO cae por debajo de su min_distinct.
    Por eso este ticket NO necesita constante de cutoff: no hay deuda historica
    que grandfatherear.
    """
    if row.get("output_chars") == 0:
        return False
    if row.get("outcome") == "no-aportacion":
        return False
    evidencia = row.get("evidencia") or ""
    if not isinstance(evidencia, str):
        # WOT-2026-152x: fila CORRUPTA (evidencia entera, lista, dict...): no se
        # puede leer como texto; se trata como ausente (fail-OPEN, igual que una
        # fila legacy) en vez de lanzar en la ruta del gate.
        evidencia = ""
    if evidencia.strip() == EMPTY_EVIDENCIA_MARKER:
        return False
    # Respuesta INVISIBLE: `_record_round` mide sobre `text.strip()`, que deja
    # fuera espacios y saltos (una respuesta de solo blancos ya llega con
    # output_chars=0), pero `str.strip()` NO quita los invisibles Unicode --
    # un zero-width space sigue midiendo 1. Sin esto, un backend que devuelve un
    # invisible cuenta como lente que aporta.
    #
    # Solo se aplica cuando la fila TIENE texto: una `evidencia` ausente o vacia
    # es una fila legacy sin ese campo, y tratarla como muda invertiria el
    # fail-OPEN de arriba (lo pinea `test_legacy_rows_without_output_chars_stay_substantive`).
    visible = evidencia.strip(_INVISIBLE_CHARS).strip()
    return bool(visible) or not evidencia.strip()


def _failure_mode_text(row: dict) -> str:
    """`failure_mode` de la fila como texto recortado; "" si falta o no es texto.

    Before: ``row`` es una fila del scorecard (posiblemente CORRUPTA).
    During: UNICA lectura de ``failure_mode`` que comparten ``diagnose_silence``,
        ``is_hang_row``, ``_reliability_category`` y la etiqueta TIMEOUT/MUDA de
        ``_print_verdict`` (WOT-2026-152s-2): antes cada una recortaba (o no) por su
        cuenta y la misma fila ``" timeout: ..."`` salia diagnosticada como
        watchdog y rotulada MUDA. Un valor no-str (entero, lista, dict) no se puede
        leer como texto: cuenta como ausente en vez de lanzar en la ruta del gate.
    After: ``str`` sin espacios en los extremos; sin I/O.
    """
    raw = row.get("failure_mode")
    return raw.strip() if isinstance(raw, str) else ""


def diagnose_silence(row: dict) -> str:
    """Por que callo esta ronda, y donde NO hay que buscar.

    ACTUALIZADO (WOT-2026-046h, 2026-09-27): la premisa original de esta
    funcion ("un fallo de transporte NO deja fila, `run_loop_round` no
    captura excepciones") DEJO DE SER CIERTA a proposito. Medido en vivo
    2026-09-26: 4 llamadas con HTTP 402 (cuota agotada) no dejaron NINGUNA
    fila -- indistinguible de "nadie lo intento" -- y ese hueco (real, no
    solo en `_cmd_loop_round`/WOT-2026-048x, sino tambien en la ruta Python
    directa que usan los bucles de gobierno por chat) se cerro: ahora
    `run_loop_round` registra ANTES de re-lanzar, con `failure_mode`
    clasificado (`transport_failed` vs `unexpected`, adjudicado en L1104).

    ALCANCE REAL, re-medido tras el fix: una ronda muda SIN `failure_mode` es
    "hubo llamada y la respuesta llego vacia" (la rama de abajo). Una ronda
    con `failure_mode` poblado por un fallo de TRANSPORTE ahora SI aparece
    aqui -- la rama `if failure_mode:` de mas abajo ya la cubre correctamente,
    porque esa rama nunca asumio nada sobre EL ORIGEN del failure_mode, solo
    que la adjudicacion (en sentido amplio: el propio registrador) ya
    clasifico la ronda. Lo que SIGUE sin dejar fila es `DispatchBlockedError`
    (el preflight de privacidad bloqueo ANTES de tocar red: no hubo ronda) --
    ese caso se observa en la AUSENCIA de fila, cosa del recuento de lentes
    (`min_distinct`), no de este diagnostico.
    """
    raw_mode = row.get("failure_mode")
    if raw_mode and not isinstance(raw_mode, str):
        # fila CORRUPTA (failure_mode entero, lista, dict...): no hay texto que
        # diagnosticar y NO debe tumbar el gate; se dice tal cual en vez de inventar
        # una causa (ni "vacia" ni "adjudicacion").
        return (
            f"fila con failure_mode no textual ({type(raw_mode).__name__}): "
            "no se puede diagnosticar"
        )
    failure_mode = _failure_mode_text(row)
    # WOT-2026-152s-1: `timeout:` lo escribe el watchdog de `loop-round`
    # (`--watchdog-s`) cuando la lente NO respondio dentro del limite y se INTENTO
    # matar su arbol de procesos. No es una lente muda (no devolvio vacio: no
    # devolvio NADA) ni un fallo de transporte (el backend no rechazo ni cayo): la
    # accion es distinta -- subir el limite o reservar otra lente, no revisar el
    # bundle. El texto NO afirma la muerte del arbol: la fila puede decir `kill NO
    # confirmado; ... puede seguir vivo`, y esa confirmacion (o su ausencia) viaja
    # en el Detalle, copiado del failure_mode.
    if failure_mode.startswith(TIMEOUT_FAILURE_PREFIX):
        return (
            "la lente NO respondio dentro del limite del watchdog de la invocacion; "
            "se intento matar su arbol de procesos y la fila dice si el kill se "
            "confirmo: no es una respuesta vacia ni un fallo de transporte. "
            f"Detalle: {failure_mode}"
        )
    if failure_mode:
        # La adjudicacion (o el registrador, tras WOT-2026-046h) ya clasifico
        # esta ronda; su etiqueta manda sobre cualquier inferencia nuestra.
        return f"respuesta descartada por la adjudicacion: {failure_mode}"
    return (
        "hubo llamada y la respuesta llego VACIA: revisa el BACKEND o el bundle "
        "enviado (tamano, formato). Un rechazo del preflight de privacidad "
        "(DispatchBlockedError) no deja fila: se manifiesta como lente "
        "AUSENTE del recuento, no como ronda muda"
    )


def _valid_nonces_for(
    emitted: list[dict], commit_sha: str, loop_id: str | None
) -> dict[str, str]:
    """nonce -> issued_before_ts, para las emisiones de este commit (y loop si se da).

    Solo las emisiones cuyo `commit_sha` casa cuentan: un nonce emitido para OTRO
    commit no autoriza este. Si se pasa `loop_id`, tambien debe casar (un nonce de
    L700 no vale para L800).

    WOT-2026-067i -- POR QUE NO SE FILTRA POR `resolved_against`, habiendolo:
    el ledger registra contra que raiz se resolvio el sha (motor o destino), y el
    DoD inicial de 067i pedia CONTRASTARLO aqui. Se implemento y se RETIRO al
    medir que no aporta: el casado es por **sha40**, que identifica un objeto git
    UNIVOCO. Si dos raices contienen ese mismo sha40 es el MISMO commit (historia
    compartida), asi que ninguna acreditacion cruzada es posible. El riesgo real
    era la ABREVIATURA que resuelve a objetos DISTINTOS en cada raiz, y esa la
    cierra `resolve_governed_commit_sha` en origen con su rama `AMBIGUO` -- antes
    de que ningun sha llegue al ledger. Filtrar aqui habria exigido propagar la
    raiz por CINCO firmas para una comprobacion vacua: es el STOP de degeneracion
    de AGENTS.md, no una omision. El campo se conserva como TRAZA auditable (que
    raiz acredito cada nonce), que es su valor real.
    """
    valid: dict[str, str] = {}
    for row in emitted:
        if row.get("commit_sha") != commit_sha:
            continue
        if loop_id is not None and row.get("loop_id") not in (None, loop_id):
            continue
        nonce = row.get("challenge_nonce")
        ts = row.get("issued_before_ts") or row.get("ts")
        if nonce and ts:
            # si el mismo nonce se emitio varias veces, quedarse con el mas TEMPRANO
            prev = valid.get(nonce)
            if prev is None or ts < prev:
                valid[nonce] = ts
    return valid


def _fallback_substitution_for_row(  # noqa: C901
    row: dict,
    *,
    fallback_events: list[dict] | None,
    config: dict | None,
) -> dict | None:
    """Deriva si una fila ejecutada sustituyo al perfil solicitado.

    Before: row es una ronda del scorecard; fallback_events es la fuente
        append-only ya leida y config puede contener los perfiles.
    During: casa primero el par (challenge_nonce, fallback_backend_key) del
        evento y, como respaldo, los campos requested_* de la propia fila.
        Conserva la identidad efectiva de la fila y anade misma_familia
        cuando la familia solicitada y ejecutada se puede resolver.
    After: devuelve una sustitucion trazable o None para una ronda normal;
        no escribe ni muta ninguna entrada.
    """
    if not isinstance(row, dict) or row.get("event", "ronda") != "ronda":
        return None
    profiles = (config or {}).get("ensemble_profiles") or {}
    if not isinstance(profiles, dict):
        profiles = {}
    executed_backend_key = row.get("backend_key")
    executed_profile = next(
        (
            name
            for name, profile in profiles.items()
            if isinstance(name, str)
            and isinstance(profile, dict)
            and profile.get("backend_key") == executed_backend_key
        ),
        None,
    )
    event_match = None
    for event in fallback_events or []:
        if not isinstance(event, dict):
            continue
        if event.get("fallback_backend_key") != executed_backend_key:
            continue
        if event.get("challenge_nonce") != row.get("challenge_nonce"):
            continue
        if event.get("challenge_nonce") is None:
            # Sin nonce, el ticket/loop son el unico acotador disponible; no
            # casar una fila de otro vuelo solo por backend_key.
            if event.get("ticket") and event.get("ticket") != row.get("ticket"):
                continue
            if event.get("loop_id") and event.get("loop_id") != row.get("loop_id"):
                continue
        event_match = event
        break

    requested_profile = row.get("requested_profile")
    requested_backend_key = row.get("requested_backend_key")
    fallback_profile = executed_profile
    failure_class = None
    if event_match is not None:
        requested_profile = requested_profile or event_match.get("failed_profile")
        if requested_backend_key is None and isinstance(requested_profile, str):
            requested_backend_key = (profiles.get(requested_profile) or {}).get(
                "backend_key"
            )
        fallback_profile = event_match.get("fallback_profile") or fallback_profile
        failure_class = event_match.get("failure_class")

    profile_mismatch = bool(
        requested_profile and fallback_profile and requested_profile != fallback_profile
    )
    backend_mismatch = bool(
        requested_backend_key and requested_backend_key != executed_backend_key
    )
    if event_match is None and not (profile_mismatch or backend_mismatch):
        return None
    if not requested_profile and not requested_backend_key:
        return None

    substitution = {
        "nonce": row.get("challenge_nonce"),
        "requested_profile": requested_profile,
        "requested_backend_key": requested_backend_key,
        "fallback_profile": fallback_profile,
        "fallback_backend_key": executed_backend_key,
        "failure_class": failure_class,
    }
    requested_cfg = profiles.get(requested_profile) or {}
    executed_cfg = profiles.get(fallback_profile) or {}
    requested_backend = requested_cfg.get("backend") or row.get("requested_backend")
    requested_model = requested_cfg.get("model") or row.get("requested_model")
    executed_backend = executed_cfg.get("backend") or row.get("backend")
    executed_model = executed_cfg.get("model") or row.get("model")
    registry = (config or {}).get("ensemble_registry") or {}
    registry_keys = registry.get("backend_keys") if isinstance(registry, dict) else {}
    requested_registry = (
        registry_keys.get(requested_backend_key)
        if isinstance(registry_keys, dict)
        else {}
    )
    executed_registry = (
        registry_keys.get(executed_backend_key)
        if isinstance(registry_keys, dict)
        else {}
    )
    requested_family = requested_cfg.get("family") or (
        requested_registry.get("family")
        if isinstance(requested_registry, dict)
        else None
    )
    executed_family = executed_cfg.get("family") or (
        executed_registry.get("family") if isinstance(executed_registry, dict) else None
    )
    try:
        requested_family = requested_family or model_family(
            requested_backend, requested_model
        )
        executed_family = executed_family or model_family(
            executed_backend, executed_model
        )
        if requested_family == executed_family:
            substitution["motivo"] = "misma_familia"
    except FamilyResolutionError:
        pass
    return substitution


def _fallback_substitutions_for_rows(
    rows: list[dict],
    *,
    fallback_events: list[dict] | None,
    config: dict | None,
) -> list[dict]:
    """Proyecta las sustituciones de unas filas sin duplicar pares identicos.

    Before: rows es una coleccion de scorecard ya acotada al commit.
    During: reutiliza la deteccion de una fila y ordena por nonce y backend
        efectivo para que el veredicto sea determinista.
    After: lista de dicts de sustitucion, sin efectos laterales.
    """
    found: dict[tuple[object, object, object], dict] = {}
    for row in rows:
        substitution = _fallback_substitution_for_row(
            row, fallback_events=fallback_events, config=config
        )
        if substitution is None:
            continue
        key = (
            substitution.get("nonce"),
            substitution.get("requested_backend_key"),
            substitution.get("fallback_backend_key"),
        )
        found[key] = substitution
    return [
        found[key]
        for key in sorted(
            found,
            key=lambda item: tuple(
                "" if value is None else str(value) for value in item
            ),
        )
    ]


def distinct_execution_backends(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
    fallback_events: list[dict] | None = None,
    config: dict | None = None,
) -> set[str]:
    """Conjunto de `backend_key` DISTINTOS que ejecutaron una ronda VALIDA de este
    commit. Una ronda es valida sii:

      - `event == "ronda"` (no `adjudicate` ni cualquier otro evento);
      - su `commit_sha` casa (el receipt declara para que commit corrio);
      - lleva un `backend_key` no vacio;
      - su `challenge_nonce` fue emitido FUERA para este commit (y loop, si se da);
      - la emision del nonce es ANTERIOR a la ronda (`issued_before_ts <= ronda.ts`).

    EXCLUSION DEL EMISOR (criterio adjudicado por Codex): el `issuer_backend_key`
    no cuenta como lente ejecutora para N. En dogfooding el mismo backend (BA01 =
    Claude) emite el nonce Y es la lente lector-FS -- SI ejecuta una ronda-- pero
    contarlo inflaria N con una independencia que no existe: quien conoce el
    challenge de antemano no es una lente ciega. Descontamos todos los emisores de
    este commit. Devolver el CONJUNTO (no el conteo) deja que el caller reporte
    QUIENES corrieron.
    """
    return {
        row.get("backend_key")
        for row in structurally_valid_rounds(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        )
        if is_substantive(row)
        and _fallback_substitution_for_row(
            row, fallback_events=fallback_events, config=config
        )
        is None
    }


def counted_lens_records(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Proyecta las lentes sustantivas y estructuralmente validas de un commit.

    Before: `scorecard_rows` y `emitted` son las lecturas del scorecard y del
        ledger; `commit_sha` identifica el candidato que se mide.
    During: reutiliza los filtros canonicos, conserva backend/model/backend_key,
        deduplica por terna y ordena de forma determinista.
    After: devuelve las lentes contadas; no escribe ni altera las entradas.
    """
    valid_rows = [
        row
        for row in structurally_valid_rounds(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        )
        if is_substantive(row)
    ]
    records: dict[tuple[object, object, object], set[str]] = {}
    for row in valid_rows:
        key = (row.get("backend"), row.get("model"), row.get("backend_key"))
        origin = row.get("equivalent_of")
        records.setdefault(key, set()).update(
            {origin} if isinstance(origin, str) and origin else set()
        )
    result: list[dict] = []
    for backend, model, backend_key in sorted(
        records,
        key=lambda item: tuple(
            (value is not None, value if isinstance(value, str) else "")
            for value in item
        ),
    ):
        record = {"backend": backend, "model": model, "backend_key": backend_key}
        origins = records[(backend, model, backend_key)]
        if origins and not any(
            not isinstance(row.get("equivalent_of"), str)
            for row in valid_rows
            if (row.get("backend"), row.get("model"), row.get("backend_key"))
            == (backend, model, backend_key)
        ):
            record["equivalent_of"] = sorted(origins)
        result.append(record)
    return result


# WOT-2026-246h (decision del usuario 74fcf4ab, 2026-12-26): unicos ficheros que
# pueden diferir entre un commit y su recolocacion. Ampliarla es otra decision suya.
RELOCATABLE_PATHS = frozenset({".agent/config/producer_registry.yaml"})


def _git_bytes(root: Path, args: list[str], stdin: bytes | None = None) -> bytes | None:
    """Ejecuta Git sin identidad de repositorio y devuelve stdout en bytes.

    Before: ``root`` es una raiz Git candidata y ``args`` no contiene opciones
        de shell.
    During: ejecuta una unica orden con timeout y el entorno de Git aislado.
    After: devuelve stdout solo con rc cero; cualquier fallo se representa con
        ``None`` y nunca escapa al auditor.
    """
    try:
        from scripts.prefix_resolver import _git_env_without_repo_identity

        completed = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "git",
                "-C",
                str(root),
                "--no-replace-objects",
                *args,
            ],
            input=stdin,
            capture_output=True,
            timeout=60,
            check=False,
            env=_git_env_without_repo_identity(),
        )
    except (ImportError, OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _batch_record(raw: bytes, offset: int) -> tuple[int, list[bytes], bytes] | None:
    """Consume un registro de ``cat-file --batch`` desde ``offset``.

    Before: ``raw`` contiene la salida batch y ``offset`` apunta a una cabecera.
    During: valida el tamano declarado y salta el separador del objeto.
    After: devuelve nuevo offset, cabecera y cuerpo, o ``None`` si esta truncado.
    """
    end = raw.find(b"\n", offset)
    if end < 0:
        return None
    header = raw[offset:end].split()
    offset = end + 1
    if len(header) < 3:
        return offset, header, b""
    try:
        size = int(header[2])
    except ValueError:
        return None
    if size < 0 or offset + size > len(raw):
        return None
    body_end = offset + size
    next_offset = body_end + (raw[body_end : body_end + 1] == b"\n")
    return next_offset, header, raw[offset:body_end]


def _read_commits(root: Path, shas: list[str]) -> dict[str, tuple[list[str], str]]:
    """Lee padres y asunto de varios commits con una sola lectura batch.

    Before: ``shas`` contiene referencias sin espacios y ``root`` es un repo.
    During: consume cada objeto ``cat-file --batch`` por el tamaño declarado y
        solo acepta objetos commit con cabecera y mensaje UTF-8 legibles.
    After: devuelve ``sha -> (padres, asunto)``; objetos ausentes o truncados
        quedan fuera sin lanzar.
    """
    if not shas:
        return {}
    payload = b"".join(f"{sha}\n".encode("ascii", errors="ignore") for sha in shas)
    raw = _git_bytes(root, ["cat-file", "--batch"], payload)
    if raw is None:
        return {}
    result: dict[str, tuple[list[str], str]] = {}
    offset = 0
    for requested in shas:
        record = _batch_record(raw, offset)
        if record is None:
            break
        offset, header, body = record
        if len(header) < 3 or header[1] != b"commit":
            continue
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            continue
        headers, separator, message = text.partition("\n\n")
        if not separator:
            continue
        parents = [
            line.split(" ", 1)[1]
            for line in headers.splitlines()
            if line.startswith("parent ") and len(line.split(" ", 1)[1]) == 40
        ]
        result[requested] = (parents, message.splitlines()[0] if message else "")
    return result


def _ancestor_subjects(root: Path, parent: str) -> list[str] | None:
    """Devuelve los asuntos de la historia empezando en ``parent``.

    Before: ``parent`` es un SHA40 de commit.
    During: ejecuta ``rev-list --format=%s`` y empareja cada cabecera commit con
        su linea de asunto, admitiendo asuntos vacios.
    After: lista ordenada de asuntos o ``None`` si la salida no es legible.
    """
    raw = _git_bytes(root, ["rev-list", "--format=%s", parent])
    if raw is None:
        return None
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    subjects: list[str] = []
    index = 0
    while index < len(lines):
        if not re.fullmatch(rb"commit [0-9a-f]{40}", lines[index]):
            return None
        if index + 1 >= len(lines):
            return None
        subjects.append(lines[index + 1].decode("utf-8", errors="replace"))
        index += 2
    return subjects


def _diff_signature(root: Path, parent: str, sha: str) -> bytes | None:
    """Obtiene la salida raw exacta del diff-tree de un commit.

    Before: ``parent`` y ``sha`` identifican commits en ``root``.
    During: ejecuta el formato de diff-tree fijado por el contrato, sin
        renombrados ni abreviaturas.
    After: devuelve bytes no vacios o ``None`` si Git falla o no hay cambios.
    """
    raw = _git_bytes(
        root,
        [
            "diff-tree",
            "--no-commit-id",
            "-r",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            parent,
            sha,
        ],
    )
    return raw if raw else None


def _raw_entries(signature: bytes) -> dict[bytes, tuple[bytes, ...]] | None:
    """Indexa una firma raw por ruta.

    Before: ``signature`` es la salida raw completa de Git.
    During: valida el separador, los cinco campos y las rutas sin duplicados.
    After: devuelve ``ruta -> (modo, modo, blob, blob, estado)`` o ``None``.
    """
    entries: dict[bytes, tuple[bytes, ...]] = {}
    for line in signature.splitlines():
        meta, separator, path = line.partition(b"\t")
        fields = tuple(meta.lstrip(b":").split(b" "))
        if not separator or len(fields) != 5 or path in entries:
            return None
        entries[path] = fields
    return entries


def _path_hunks(root: Path, parent: str, sha: str, path: str) -> bytes | None:
    """Devuelve el texto del cambio de una ruta sin sus numeros de linea.

    Before: ``parent`` y ``sha`` identifican una pareja padre/commit valida.
    During: pide a Git un diff de una sola ruta con contexto cero.
    After: devuelve bytes estables del parche o ``None`` si Git no responde.
    """
    raw = _git_bytes(
        root,
        [
            "diff-tree",
            "--no-commit-id",
            "-r",
            "-p",
            "-U0",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            parent,
            sha,
            "--",
            f":(top,literal){path}",
        ],
    )
    start = raw.find(b"\n@@ ") if raw else -1
    if start < 0:
        return None
    return re.sub(rb"(?m)^@@ [^@]* @@.*$", b"@@", raw[start + 1 :])


def _merge_blobs(root: Path, ours: bytes, base: bytes, theirs: bytes) -> bytes | None:
    """Fusiona tres contenidos en una carpeta temporal.

    Before: ``ours``, ``base`` y ``theirs`` son blobs leidos de Git.
    During: ejecuta ``git merge-file -p`` sobre temporales fuera del repositorio.
    After: devuelve el resultado solo con rc cero; conflicto o fallo devuelve ``None``.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="loop-reloc-") as folder:
            files = [Path(folder) / name for name in ("ours", "base", "theirs")]
            for path, content in zip(files, (ours, base, theirs), strict=True):
                path.write_bytes(content)
            return _git_bytes(root, ["merge-file", "-p", *map(str, files)])
    except OSError:
        return None


def _relocated_paths(
    root: Path, target: tuple[str, str], source: tuple[str, str]
) -> list[str] | None:
    """Compara dos commits (padre, sha) que solo cambian de sitio.

    Before: las dos parejas son commits de un solo padre en ``root``.
    During: exige las mismas rutas; una entrada raw distinta solo se admite en
        ``RELOCATABLE_PATHS``, modificada sin cambio de modo, con el mismo texto
        de cambio y si fusionar el cambio de S sobre la base de T da T.
    After: devuelve las rutas que difieren (vacia si la firma es identica) o
        ``None`` si no son el mismo cambio o Git no lo puede decir.
    """
    signatures = [_diff_signature(root, *pair) for pair in (target, source)]
    if None in signatures:
        return None
    if signatures[0] == signatures[1]:
        return []
    ours, theirs = (_raw_entries(signature) for signature in signatures)
    if ours is None or theirs is None or set(ours) != set(theirs):
        return None
    differing: list[str] = []
    for raw_path in sorted(ours):
        mine, other = ours[raw_path], theirs[raw_path]
        if mine == other:
            continue
        path = raw_path.decode("utf-8", errors="replace")
        if path not in RELOCATABLE_PATHS:
            return None
        if mine[4] != b"M" or other[4] != b"M" or len({*mine[:2], *other[:2]}) != 1:
            return None
        hunks = _path_hunks(root, *target, path)
        if hunks is None or hunks != _path_hunks(root, *source, path):
            return None
        blobs = [
            _git_bytes(root, ["cat-file", "blob", field.decode("ascii")])
            for field in (mine[2], other[2], other[3], mine[3])
        ]
        if None in blobs or _merge_blobs(root, *blobs[:3]) != blobs[3]:
            return None
        differing.append(path)
    return differing


def _commit_ticket(subject: str) -> str | None:
    """Extrae el ID del ticket que inicia exactamente un asunto de commit.

    Before: ``subject`` es la primera linea del mensaje de commit.
    During: aplica el patron canonico seguido de dos puntos y espacio.
    After: devuelve el ID original o ``None`` si el prefijo no casa.
    """
    match = re.match(rf"^({TICKET_ID_PATTERN}): ", subject)
    return match.group(1) if match else None


def _subject_mentions_ticket(subject: str, ticket_id: str) -> bool:
    """Comprueba un ID completo en el asunto, sin casar prefijos parciales.

    Before: ``subject`` es solo el asunto y ``ticket_id`` un ID canonico.
    During: extrae IDs con ``TICKET_ID_RE`` y compara en mayusculas.
    After: devuelve si aparece el ID completo, sin mirar el cuerpo.
    """
    return ticket_id.upper() in {
        value.upper() for value in TICKET_ID_RE.findall(subject.upper())
    }


def _commit_is_equivalent(
    root: Path,
    commits: dict[str, tuple[list[str], str]],
    sha: str,
    ticket_id: str,
    target: tuple[str, str],
) -> bool:
    """Comprueba la historia local y el diff de un candidato equivalente.

    Before: ``commits`` proviene de una lectura batch y ``target`` es la pareja
        (padre, sha) de T.
    During: valida ticket, padre, ancestros y equivalencia raw o recolocada de S.
    After: devuelve ``True`` solo si todas las condiciones son satisfechas.
    """
    parents, subject = commits.get(sha, ([], ""))
    if _commit_ticket(subject) != ticket_id or len(parents) != 1:
        return False
    parent_subjects = _ancestor_subjects(root, parents[0])
    if parent_subjects is None or not parent_subjects:
        return False
    if not TICKET_ID_RE.findall(parent_subjects[0]):
        return False
    if any(_subject_mentions_ticket(item, ticket_id) for item in parent_subjects):
        return False
    return _relocated_paths(root, target, (parents[0], sha)) is not None


def equivalent_commits(
    git_roots: tuple[Path, ...] | list[Path], commit_sha: str, candidates: list[str]
) -> list[str]:
    """Encuentra commits de otro checkout con el mismo cambio y ticket.

    Before: ``commit_sha`` y candidatos son referencias potenciales; las raices
        se prueban en orden y pueden ser el motor y el destino.
    During: resuelve objetos con una sola lectura batch por raiz, valida ticket,
        padres, historia no repetida y equivalencia raw o recolocada.
    After: devuelve candidatos equivalentes ordenados; ante cualquier duda,
        repositorio shallow o fallo de Git devuelve una lista vacia.
    """
    sha_re = re.compile(r"[0-9a-f]{40}")
    if not sha_re.fullmatch(commit_sha):
        return []
    clean = sorted(
        {candidate for candidate in candidates if sha_re.fullmatch(candidate)}
    )
    clean = [candidate for candidate in clean if candidate != commit_sha]
    if not clean:
        return []
    for root in git_roots:
        commits = _read_commits(root, [commit_sha, *clean])
        target = commits.get(commit_sha)
        if target is None:
            continue
        parents, subject = target
        ticket_id = _commit_ticket(subject)
        if ticket_id is None or len(parents) != 1:
            return []
        eligible_candidates = [
            candidate
            for candidate in clean
            if candidate in commits
            and _commit_ticket(commits[candidate][1]) == ticket_id
            and len(commits[candidate][0]) == 1
        ]
        if not eligible_candidates:
            return []
        if (
            _git_bytes(root, ["rev-parse", "--is-shallow-repository"]) or b""
        ).strip() != b"false":
            return []
        target_ancestors = _ancestor_subjects(root, parents[0])
        target_diff = _diff_signature(root, parents[0], commit_sha)
        if (
            target_ancestors is None
            or not target_ancestors
            or not TICKET_ID_RE.findall(target_ancestors[0])
            or any(
                _subject_mentions_ticket(item, ticket_id) for item in target_ancestors
            )
            or target_diff is None
        ):
            return []
        return [
            candidate
            for candidate in eligible_candidates
            if _commit_is_equivalent(
                root, commits, candidate, ticket_id, (parents[0], commit_sha)
            )
        ]
    return []


def relocated_paths(
    git_roots: tuple[Path, ...] | list[Path], commit_sha: str, source_sha: str
) -> list[str]:
    """Nombra las rutas que difieren entre T y un S ya aceptado.

    Before: ``git_roots`` puede contener motor y destino, y ambos SHA deben ser commits.
    During: relee las parejas padre/commit y vuelve a comprobar sus rutas diferenciadas.
    After: devuelve las rutas relocatables o una lista vacia si no puede verificarlas.
    """
    for root in git_roots:
        commits = _read_commits(root, [commit_sha, source_sha])
        if len(commits) == 2 and all(len(item[0]) == 1 for item in commits.values()):
            target, source = (
                (commits[sha][0][0], sha) for sha in (commit_sha, source_sha)
            )
            return _relocated_paths(root, target, source) or []
    return []


def _equivalent_evidence(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    git_roots: tuple[Path, ...] | list[Path],
    loop_id: str | None = None,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Proyecta evidencia de commits equivalentes sin mutar sus entradas.

    Before: filas y emisiones son lecturas append-only y ``commit_sha`` es T.
    During: valida colisiones de nonce, homogeneidad de loop cuando no se pasa
        ``loop_id`` y copia rondas/emisiones de cada S con ``equivalent_of``.
        Una emision huerfana se copia sin nonce para excluirla del recuento pero
        conservar su ``issuer_backend_key`` como emisor no elegible.
    After: devuelve solo filas, emisiones y mapa nonce->S anadidos; sin cambios
        en las listas recibidas ni en disco.
    """
    rows = [row for row in scorecard_rows if isinstance(row, dict)]
    emissions = [row for row in emitted if isinstance(row, dict)]
    candidates = [
        row.get("commit_sha")
        for row in [*rows, *emissions]
        if isinstance(row.get("commit_sha"), str)
    ]
    sources = equivalent_commits(git_roots, commit_sha, candidates)
    if not sources:
        return [], [], {}
    round_rows, source_nonces, own_nonces = _equivalence_nonce_sets(
        rows, emissions, sources, commit_sha
    )
    valid_sources = _non_colliding_sources(sources, source_nonces, own_nonces)
    if loop_id is None and not _single_loop(rows, sources, commit_sha):
        return [], [], {}
    if not any(round_rows[source] for source in valid_sources):
        return [], [], {}
    added_rows: list[dict] = []
    added_emissions: list[dict] = []
    nonce_sources: dict[str, str] = {}
    for source in valid_sources:
        rows_added, emissions_added, source_map = _project_source_evidence(
            source,
            round_rows[source],
            emissions,
            commit_sha,
        )
        added_rows.extend(rows_added)
        added_emissions.extend(emissions_added)
        nonce_sources.update(source_map)
    return added_rows, added_emissions, nonce_sources


def _equivalence_nonce_sets(
    rows: list[dict], emissions: list[dict], sources: list[str], commit_sha: str
) -> tuple[dict[str, list[dict]], dict[str, set[str]], set[str]]:
    """Agrupa rondas y nonces propios/de origen para detectar colisiones.

    Before: ``rows`` y ``emissions`` son lecturas filtradas a objetos dict.
    During: separa rondas por S y recoge nonces de S y de T.
    After: devuelve agrupaciones nuevas, sin mutar evidencia.
    """
    round_rows = {
        source: [
            row
            for row in rows
            if row.get("commit_sha") == source and row.get("event", "ronda") == "ronda"
        ]
        for source in sources
    }
    source_nonces = {
        source: {
            nonce
            for nonce in [
                *(row.get("challenge_nonce") for row in round_rows[source]),
                *(
                    row.get("challenge_nonce")
                    for row in emissions
                    if row.get("commit_sha") == source
                ),
            ]
            if isinstance(nonce, str) and nonce
        }
        for source in sources
    }
    own_nonces = {
        row.get("challenge_nonce")
        for row in [*rows, *emissions]
        if row.get("commit_sha") == commit_sha
        and isinstance(row.get("challenge_nonce"), str)
        and row.get("challenge_nonce")
    }
    return round_rows, source_nonces, own_nonces


def _non_colliding_sources(
    sources: list[str], source_nonces: dict[str, set[str]], own_nonces: set[str]
) -> list[str]:
    """Descarta fuentes con nonce propio o compartido con otra fuente.

    Before: los mapas de nonce estan agrupados por fuente equivalente.
    During: marca colisiones T-S y S-S de forma determinista.
    After: devuelve solo fuentes sin colision.
    """
    invalid = {source for source in sources if source_nonces[source] & own_nonces}
    for index, first in enumerate(sources):
        for second in sources[index + 1 :]:
            if source_nonces[first] & source_nonces[second]:
                invalid.update({first, second})
    return [source for source in sources if source not in invalid]


def _single_loop(rows: list[dict], sources: list[str], commit_sha: str) -> bool:
    """Comprueba que las rondas proyectables tienen un unico loop declarado.

    Before: ``rows`` contiene evidencia propia y candidata; ``sources`` son S.
    During: recoge los ``loop_id`` de rondas de T y de todas las S.
    After: devuelve ``True`` solo si hay un unico valor y ninguno falta.
    """
    loop_values = {
        row.get("loop_id")
        for row in rows
        if row.get("commit_sha") in {*sources, commit_sha}
        and row.get("event", "ronda") == "ronda"
    }
    return (
        not any(value in {None, ""} for value in loop_values) and len(loop_values) <= 1
    )


def _project_source_evidence(
    source: str,
    source_rounds: list[dict],
    emissions: list[dict],
    commit_sha: str,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Copia una fuente equivalente y conserva el veto de sus emisores.

    Before: ``source_rounds`` son las rondas de S y ``emissions`` su ledger.
    During: remapea filas, nonces validos y emisores huerfanos sobre T.
    After: devuelve copias nuevas y el mapa nonce->S, sin mutar las entradas.
    """
    added_rows = [
        {**row, "commit_sha": commit_sha, "equivalent_of": source}
        for row in source_rounds
    ]
    round_nonces = {
        row.get("challenge_nonce")
        for row in source_rounds
        if isinstance(row.get("challenge_nonce"), str) and row.get("challenge_nonce")
    }
    added_emissions: list[dict] = []
    for emission in emissions:
        if emission.get("commit_sha") != source:
            continue
        if emission.get("challenge_nonce") in round_nonces:
            added_emissions.append(
                {**emission, "commit_sha": commit_sha, "equivalent_of": source}
            )
        else:
            # El emisor huerfano no autoriza nonce, pero conserva su veto.
            added_emissions.append(
                {
                    **emission,
                    "commit_sha": commit_sha,
                    "challenge_nonce": None,
                    "equivalent_of": source,
                }
            )
    nonce_sources = {
        row["challenge_nonce"]: source
        for row in source_rounds
        if isinstance(row.get("challenge_nonce"), str) and row.get("challenge_nonce")
    }
    return added_rows, added_emissions, nonce_sources


def counted_lenses_for_commit(
    project_root: Path,
    commit_sha: str,
    loop_id: str | None = None,
    *,
    git_root: Path | None = None,
    equivalencias: bool = True,
) -> list[dict]:
    """Lee el scorecard real y devuelve las lentes contadas del commit.

    Before: `project_root` contiene los artefactos `.agent/runtime/ensemble`.
    During: lee scorecard y nonces con sus helpers estrictos y delega en el
        mismo recuento que usa la barrera de ejecucion.
    After: devuelve una lista deduplicada de registros de lentes sin escribir.
        Con ``equivalencias=False`` conserva el recuento exacto historico.
    """
    scorecard_rows, _sha = _read_scorecard(project_root)
    emitted = read_emitted_nonces(project_root)
    if equivalencias:
        roots = (git_root or MOTOR_ROOT, project_root)
        added_rows, added_emissions, _nonce_sources = _equivalent_evidence(
            scorecard_rows,
            emitted,
            commit_sha=commit_sha,
            git_roots=roots,
            loop_id=loop_id,
        )
        scorecard_rows = [*scorecard_rows, *added_rows]
        emitted = [*emitted, *added_emissions]
    return counted_lens_records(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )


def _filas_para_auditar(rows: list, incluir_retro: bool) -> list:
    """Prepara una vista de filas para una auditoria concreta.

    Before: ``rows`` contiene las filas leidas del scorecard, posiblemente con
        entradas corruptas que no son diccionarios.
    During: conserva la lista exacta sin la opcion; con ``incluir_retro`` copia
        solo los diccionarios cuyo objeto es ``retro`` y cambia esa copia a
        ``objeto=None``.
    After: devuelve una vista en memoria sin mutar ninguna fila de entrada.
    """
    if not incluir_retro:
        return rows
    return [
        {**row, "objeto": None}
        if isinstance(row, dict) and row.get("objeto") == "retro"
        else row
        for row in rows
    ]


def structurally_valid_rounds(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Rondas que pasan todos los filtros ESTRUCTURALES, sin mirar el contenido.

    Es la pasada UNICA que comparten el recuento de lentes y el listado de mudas
    (WOT-2026-043q): la sustancia es el ULTIMO filtro y el unico que las separa,
    asi que duplicar aqui la cadena de filtros haria que las dos vistas
    divergieran en cuanto alguien tocara una sola.
    """
    valid_nonces = _valid_nonces_for(emitted, commit_sha, loop_id)
    issuers = {
        row.get("issuer_backend_key")
        for row in emitted
        if row.get("commit_sha") == commit_sha and row.get("issuer_backend_key")
    }
    rounds: list[dict] = []
    for row in scorecard_rows:
        if row.get("event") != "ronda":
            continue
        # WOT-2026-055o: DEFENSA EN PROFUNDIDAD contra el trafico EXPLORATORIO
        # (smoke/preflight/llamadas ad-hoc), que a partir de este ticket SI
        # deja fila en el scorecard con event="ronda". El filtro de nonce de
        # abajo ya impide que una fila exploratoria NORMAL cuente (no lleva
        # `challenge_nonce`), pero solo eso dejaba el riesgo en cero por
        # AUSENCIA: si algun caller exploratorio reutilizara por error un
        # commit_sha+challenge_nonce de un bucle de gobierno real, la fila
        # SI colaria y contaria para la barrera de independencia. Aqui se
        # excluye POR TIPO, antes (no en vez de) del filtro de nonce.
        if row.get("task_type") == "exploracion":
            continue
        # Los objetos no acreditables se miran, no task_type, para conservar historicas.
        if row.get("objeto") in NON_ACCREDITING_ROUND_OBJECTS:
            continue
        if row.get("commit_sha") != commit_sha:
            continue
        bk = row.get("backend_key")
        nonce = row.get("challenge_nonce")
        if not bk or not nonce:
            continue
        if bk in issuers:
            continue  # el emisor no es una lente independiente del challenge
        emitted_ts = valid_nonces.get(nonce)
        if emitted_ts is None:
            continue  # nonce no emitido para este commit: fabricado
        row_ts = row.get("ts")
        if row_ts is not None and emitted_ts > row_ts:
            continue  # el nonce se emitio DESPUES de la ronda: sin ceremonia previa
        rounds.append(row)
    return rounds


def has_substantive_destination_lens(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> bool:
    """Indica si un commit tiene al menos una lente sustantiva de destino.

    Before: ``scorecard_rows`` y ``emitted`` son las lecturas del scorecard y del
        ledger; ``commit_sha`` identifica el commit auditado y ``loop_id`` limita
        opcionalmente la ronda acreditable.
    During: conserva solo rondas estructuralmente validas, exige exactamente
        ``lens_scope == "destino"``, un ``backend_key`` real, outcome distinto de
        ``no-aportacion``/``usage-error`` y evidencia u output positivo.
    After: devuelve ``True`` solo si existe una fila que satisface todo el
        contrato; ambito ausente o desconocido no cuenta. No escribe.
    """
    for row in structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    ):
        if row.get("lens_scope") != "destino":
            continue
        if row.get("outcome") in {"no-aportacion", "usage-error"}:
            continue
        if not is_substantive(row):
            continue
        output_chars = row.get("output_chars")
        has_output = (
            isinstance(output_chars, (int, float))
            and not isinstance(output_chars, bool)
            and output_chars > 0
        )
        evidencia = row.get("evidencia")
        has_evidence = (
            isinstance(evidencia, str)
            and bool(evidencia.strip())
            and evidencia.strip() != EMPTY_EVIDENCIA_MARKER
        )
        if has_output or has_evidence:
            return True
    return False


# WOT-2026-044l: el join commit+nonce+backend_key (arriba) prueba EJECUCION,
# no que la ronda auditara el bundle correcto -- un commit citado por bucles
# sobre OTRA cosa (medido 2026-08-11: 17 citas, 0 legitimas) pasaba esa barrera
# igual. Las dos funciones siguientes son ADITIVAS (diagnostico, no bloqueo):
# el guard de independencia (`distinct_execution_backends`) y sus NON-GOALS
# declarados ("no bloquear WOT-2026-044d con esto") no cambian.
def bundle_sha256_groups(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> dict[str | None, list[dict]]:
    """Agrupa las rondas ESTRUCTURALMENTE validas de `commit_sha` por `bundle_sha256`.

    WOT-2026-044l (DoD b): el guard que COMPARA `bundle_sha256`. Una ronda
    estructuralmente valida (nonce+commit+backend_key correctos) puede haber
    auditado un bundle DISTINTO si el commit_sha fue citado por error -- o por
    inercia -- desde OTRO bucle, sobre OTRO material. Agrupar por bundle_sha256
    separa esas citas ajenas del grupo que de verdad comparte bundle.

    Before: `scorecard_rows`/`emitted` son las filas ya leidas (`_read_scorecard`,
        `read_emitted_nonces`).
    During: reusa `structurally_valid_rounds` (MISMA pasada que el recuento de
        independencia, para no divergir si alguien toca un solo filtro) y agrupa
        por `row.get("bundle_sha256")`. Una fila sin el campo (legacy, o ronda
        que fallo antes de leer el bundle) agrupa bajo la clave `None`.
    After: mapa `bundle_sha256 -> [rows]`. El grupo con MAS filas es el
        candidato a "bucle legitimo sobre este commit"; los demas son citas que
        el join commit+nonce no puede distinguir por si solo.
    """
    rounds = structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    groups: dict[str | None, list[dict]] = {}
    for row in rounds:
        groups.setdefault(row.get("bundle_sha256"), []).append(row)
    return groups


def foreign_bundle_rounds(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Rondas estructuralmente validas de `commit_sha` que NO comparten el
    `bundle_sha256` mayoritario (WOT-2026-044l, DoD b/d).

    Una ronda aqui es indistinguible de una auditoria legitima por
    commit+nonce+backend_key, pero audito un CONTENIDO distinto -- la firma
    medida del caso real: tres bucles sobre OTRA cosa que pasaron el mismo
    `--commit-sha` por inercia, sin que nadie mirara el diff de ese commit.

    Before: igual que `bundle_sha256_groups`.
    During: el grupo con MAS filas se toma como el bundle legitimo (empate ->
        el primero por orden de aparicion, estable); el resto se reporta.
    After: lista de filas foraneas (vacia si todas comparten bundle, o si solo
        hay un grupo con hash). Filas sin `bundle_sha256` (`None`) NUNCA se
        reportan como foraneas: la AUSENCIA de dato no es evidencia de
        contenido distinto (fail-closed hacia el silencio, no hacia la
        acusacion).
    """
    groups = bundle_sha256_groups(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    populated = {k: v for k, v in groups.items() if k is not None}
    if len(populated) <= 1:
        return []
    majority_hash = max(populated, key=lambda h: len(populated[h]))
    return [row for h, rows in populated.items() if h != majority_hash for row in rows]


# WOT-2026-044l DoD (f): criterio DECLARADO EN CONTRATO (prompts/ensemble_loop.md
# Seccion 4) de que constituye "auditar" un commit -- distinto de "ejecutar una
# ronda estructuralmente valida" (arriba). Es el criterio que el propio AUDITADO
# eligio al reconstruir este ticket a mano; sin declararlo, un guard corregido
# seguiria dependiendo de que cada orquestador acierte con la definicion.
AUDIT_PHASES = frozenset({"CONTRACT_AUDIT", "MANAGER_REVIEW"})


def auditing_rounds_for_commit(
    scorecard_rows: list[dict],
    *,
    commit_sha: str,
    commit_owner_ticket: str,
) -> list[dict]:
    """Rondas que cumplen la definicion contractual de "auditar" un commit.

    Criterio (WOT-2026-044l DoD f): `ticket == dueno del commit` AND `phase in
    {CONTRACT_AUDIT, MANAGER_REVIEW}` AND `output_chars > 0`.

    Before: `scorecard_rows` ya leidas; `commit_owner_ticket` es el ticket DUENO
        del commit (quien lo genero), no necesariamente el de la fila.
    During: filtro puro de 3 condiciones sobre `event == "ronda"`. NO reusa
        `structurally_valid_rounds` (ese filtro certifica EJECUCION -- nonce,
        backend_key, commit -- no AUDITORIA del commit concreto; un bucle
        legitimo sobre OTRO objeto pasa esa barrera igual).
    After: lista de filas que cumplen el criterio; vacia si ninguna.
    """
    return [
        row
        for row in scorecard_rows
        if row.get("event") == "ronda"
        and row.get("commit_sha") == commit_sha
        and row.get("ticket") == commit_owner_ticket
        and str(row.get("phase") or "").upper().replace("-", "_") in AUDIT_PHASES
        and (row.get("output_chars") or 0) > 0
    ]


def silent_rounds(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Rondas estructuralmente validas que NO aportaron contenido: corrieron y callaron.

    Son exactamente las que `distinct_execution_backends` descarta por
    `is_substantive`. Se devuelven aparte para que el CLI pueda NOMBRARLAS: un gate
    que dice "4/4" sin decir quien callo obliga a re-medir a mano, y "conte a mano"
    no es barrera.
    """
    return [
        {
            "backend_key": row.get("backend_key"),
            "diagnosis": diagnose_silence(row),
            "outcome": row.get("outcome"),
            "failure_mode": row.get("failure_mode"),
            "output_chars": row.get("output_chars"),
        }
        for row in structurally_valid_rounds(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        )
        if not is_substantive(row)
    ]


def orphan_nonces(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Nonces emitted for this commit that have NO corresponding scorecard rounds.

    WOT-2026-044p (b): distinguishes "no nonce emitted" (no loop happened) from
    "nonce emitted without rounds" (loop happened and was lost). An orphan nonce
    means the loop was DECLARED but never ACCREDITED -- the worst case, because
    work was done and lost without detection.

    Returns a list of dicts with nonce, loop_id, and issued_before_ts for each
    orphan. Empty list means all emitted nonces have at least one round; una
    una ronda no acreditable del mismo commit y nonce es una excepcion no huerfana.
    """
    valid_nonces = _valid_nonces_for(emitted, commit_sha, loop_id)
    if not valid_nonces:
        return []

    # Collect all nonces that appear in structurally valid rounds
    rounds_with_nonce: set[str] = set()
    for row in structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    ):
        nonce = row.get("challenge_nonce")
        if nonce:
            rounds_with_nonce.add(nonce)

    excluded_nonces = {
        row.get("challenge_nonce")
        for row in scorecard_rows
        if (
            row.get("event") == "ronda"
            and row.get("commit_sha") == commit_sha
            and row.get("objeto") in NON_ACCREDITING_ROUND_OBJECTS
            and row.get("challenge_nonce")
        )
    }

    orphans = []
    for nonce, ts in valid_nonces.items():
        if nonce not in rounds_with_nonce and nonce not in excluded_nonces:
            # Find the loop_id from the emitted record
            emitted_loop = None
            for row in emitted:
                if row.get("challenge_nonce") == nonce:
                    emitted_loop = row.get("loop_id")
                    break
            orphans.append(
                {
                    "nonce": nonce,
                    "loop_id": emitted_loop,
                    "issued_before_ts": ts,
                    "diagnosis": (
                        "nonce emitido sin rondas: el bucle fue DECLARADO pero nunca "
                        "ACREDITADO -- el trabajo se perdio sin deteccion"
                    ),
                }
            )
    return orphans


def nonce_fanouts(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
    fallback_events: list[dict] | None = None,
    config: dict | None = None,
) -> dict[str, set[str]]:
    """nonce -> conjunto de `backend_key` sustantivos de ESA corrida (C').

    Cada nonce emitido fuera identifica UNA corrida del bucle; agrupar por el
    es lo que hace que "N lentes distintas" signifique N lentes en la MISMA
    corrida y no la suma de corridas distintas (DEC-bucle-doc-001). Solo
    participan las rondas estructuralmente validas y SUSTANTIVAS: es la misma
    poblacion que cuenta `distinct_execution_backends`, partiendola por
    instancia en vez de sumarla.
    """
    fanouts: dict[str, set[str]] = {}
    for row in structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    ):
        if not is_substantive(row) or _fallback_substitution_for_row(
            row, fallback_events=fallback_events, config=config
        ):
            continue
        # structurally_valid_rounds ya exige nonce y backend_key no vacios
        fanouts.setdefault(row["challenge_nonce"], set()).add(row["backend_key"])
    return fanouts


def fanout_composition(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
    fallback_events: list[dict] | None = None,
    config: dict | None = None,
) -> dict[str, dict]:
    """Describe requested, live, and lost lenses for each valid nonce.

    Before: ``scorecard_rows`` and ``emitted`` are the same inputs used by the
        execution guard; optional fallback events are the append-only H3 source.
    During: ``pedidas`` includes every structurally valid backend, while
        ``vivas`` reuses ``nonce_fanouts``. A lost backend receives a sealed
        ``failure_class`` only when its nonce and resolved profile match an H3
        fallback event exactly. ``selectable_profiles`` may fail while loading
        or filtering the configuration; that case falls back to ``{}`` and
        leaves all failure classes unresolved.
    After: returns deterministic nonce-keyed composition data without changing
        the execution verdict or any existing aggregate.
    """
    valid_rounds = structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    live = nonce_fanouts(
        scorecard_rows,
        emitted,
        commit_sha=commit_sha,
        loop_id=loop_id,
        fallback_events=fallback_events,
        config=config,
    )
    rows_by_nonce: dict[str, dict[str, dict]] = {}
    substitutions_by_nonce: dict[str, list[dict]] = {}
    for row in valid_rounds:
        nonce = row["challenge_nonce"]
        substitution = _fallback_substitution_for_row(
            row, fallback_events=fallback_events, config=config
        )
        if substitution is not None:
            substitutions_by_nonce.setdefault(nonce, []).append(substitution)
            continue
        rows_by_nonce.setdefault(nonce, {}).setdefault(row["backend_key"], row)

    try:
        profiles = selectable_profiles(
            config if config is not None else load_motor_config()
        )
    except Exception:
        profiles = {}
    profile_by_backend = {
        profile.get("backend_key"): name
        for name, profile in profiles.items()
        if isinstance(name, str)
        and isinstance(profile, dict)
        and isinstance(profile.get("backend_key"), str)
    }
    sealed_classes = {
        (event.get("challenge_nonce"), event.get("failed_profile")): event.get(
            "failure_class"
        )
        for event in (fallback_events or [])
        if isinstance(event, dict) and event.get("failed_profile") is not None
    }

    report: dict[str, dict] = {}
    for nonce in sorted(rows_by_nonce):
        requested = set(rows_by_nonce[nonce])
        alive = live.get(nonce, set())
        lost = sorted(requested - alive)
        report[nonce] = {
            "pedidas": sorted(requested),
            "vivas": sorted(alive),
            "sustituciones": substitutions_by_nonce.get(nonce, []),
            "perdidas": [
                {
                    "backend_key": backend_key,
                    "failure_mode": _failure_mode_text(
                        rows_by_nonce[nonce][backend_key]
                    ),
                    "failure_class": sealed_classes.get(
                        (nonce, profile_by_backend.get(backend_key))
                    ),
                }
                for backend_key in lost
            ],
            "completa": alive == requested,
        }
    return report


def backend_labs_from_config(config: dict | None = None) -> dict[str, str]:
    """Extrae el mapa estricto ``backend_key -> lab`` del registro del motor.

    Before: ``config`` es la configuracion del motor o ``None`` para cargarla.
    During: acepta solo entradas con ``lab`` string no vacio bajo
        ``ensemble_registry.backend_keys``; cualquier forma degenerada se
        omite sin inferir el laboratorio desde otra seccion.
    After: devuelve un mapa valido, o `{}` si la carga o la estructura falla.
    """
    try:
        source = config if config is not None else load_motor_config()
        registry = source.get("ensemble_registry")
        backend_keys = (
            registry.get("backend_keys") if isinstance(registry, dict) else None
        )
        if not isinstance(backend_keys, dict):
            return {}
        return {
            key: entry["lab"]
            for key, entry in backend_keys.items()
            if isinstance(key, str)
            and key
            and isinstance(entry, dict)
            and isinstance(entry.get("lab"), str)
            and entry["lab"].strip()
        }
    except Exception:
        return {}


def lab_independence_warnings(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    backend_labs: dict[str, str] | None,
    loop_id: str | None = None,
) -> list[dict]:
    """Nombra nonces cuya diversidad de laboratorios es menor que la de claves.

    Before: ``scorecard_rows`` y ``emitted`` son las entradas del mismo commit;
        ``backend_labs`` es el mapa validado por `backend_labs_from_config`.
    During: reutiliza ``nonce_fanouts`` y asigna a cada clave desconocida una
        identidad propia ``unknown:<backend_key>``; cada nonce se evalua aislado.
    After: devuelve una entrada por nonce con aviso, sin modificar el veredicto
        de ejecucion ni producir avisos cuando el mapa esta vacio.
    """
    if not backend_labs:
        return []
    warnings: list[dict] = []
    fanouts = nonce_fanouts(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    for nonce, backends in sorted(fanouts.items()):
        lab_ids = {
            backend_labs.get(backend_key) or f"unknown:{backend_key}"
            for backend_key in backends
        }
        if len(lab_ids) < len(backends):
            warnings.append(
                {
                    "nonce": nonce,
                    "backends": sorted(backends),
                    "labs": sorted(lab_ids),
                    "distinct_backends": len(backends),
                    "distinct_labs": len(lab_ids),
                }
            )
    return warnings


def fabricated_nonce_rounds(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> list[dict]:
    """Rondas que SOLO fallan por su nonce: no fue emitido para este commit.

    Hoy `structurally_valid_rounds` las descarta con un `continue` MUDO y el
    veredicto dice `0/4` sin decir por que. Se NOMBRAN (mismo criterio ya
    aplicado a las mudas en WOT-2026-043q): un contador sin nombres obliga a
    re-medir a mano. Un receipt cuyo nonce no esta en el ledger para este
    commit (y loop, si se da) es un nonce fabricado.

    WOT-2026-086f (correccion): filtra tambien las filas del scorecard por
    `loop_id` (no solo el ledger de `emitted_nonces`). Sin este filtro, rondas
    legitimas de OTRO bucle sobre el mismo sha salen marcadas FABRICADO (203 shas
    afectados medidos).
    """
    valid_nonces = _valid_nonces_for(emitted, commit_sha, loop_id)
    issuers = {
        row.get("issuer_backend_key")
        for row in emitted
        if row.get("commit_sha") == commit_sha and row.get("issuer_backend_key")
    }
    fabricated: list[dict] = []
    for row in scorecard_rows:
        if row.get("event") != "ronda":
            continue
        if row.get("commit_sha") != commit_sha:
            continue
        # WOT-2026-086f: filtrar por loop_id tambien en scorecard
        if loop_id is not None and row.get("loop_id") not in (None, loop_id):
            continue
        bk = row.get("backend_key")
        nonce = row.get("challenge_nonce")
        if not bk or not nonce or bk in issuers:
            continue  # esas exclusiones NO son por el nonce: no se reportan aqui
        if nonce in valid_nonces:
            continue
        fabricated.append(
            {
                "backend_key": bk,
                "nonce": nonce,
                "reason": (
                    "nonce no emitido para este commit (y loop, si se da): "
                    "receipt descartado como fabricado"
                ),
            }
        )
    return fabricated


def is_hang_row(row: dict) -> bool:
    """True sii la ronda dice que la lente NO respondio dentro de su limite.

    Before: ``row`` es una fila del scorecard.
    During: cuenta las DOS formas de timeout que deja el scorecard: la del
        watchdog de ``loop-round`` (``failure_mode`` que EMPIEZA por
        ``timeout:``, WOT-2026-152s-1) y la del timeout interno del backend
        (``failure_mode`` que CONTIENE ``INTERNAL_TIMEOUT_MARKER``). Un fallo de
        transporte, una ronda muda o un rechazo del preflight NO son colgado.
    After: bool. Sin I/O.
    """
    mode = _failure_mode_text(row)
    return mode.startswith(TIMEOUT_FAILURE_PREFIX) or INTERNAL_TIMEOUT_MARKER in mode


def _hang_counts_by_nonce(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None,
) -> dict[str, dict[str, list[str]]]:
    """nonce -> backend_key -> ``ts`` de sus filas de colgado (orden de aparicion).

    Solo cuentan las rondas que pasan ``structurally_valid_rounds``: ``event`` es
    ``ronda``, no exploratoria, ``commit_sha`` casa, con ``backend_key`` y
    ``challenge_nonce`` no vacios, la clave no es la del emisor del nonce y el
    nonce fue emitido para ese commit ANTES de la ronda. No garantiza nada mas
    (no valida el contenido ni el origen de la fila).
    """
    counts: dict[str, dict[str, list[str]]] = {}
    for row in structurally_valid_rounds(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    ):
        if is_hang_row(row):
            counts.setdefault(row["challenge_nonce"], {}).setdefault(
                row["backend_key"], []
            ).append(str(row.get("ts") or ""))
    return counts


def _effective_primaries(entry: dict, config: dict) -> list[str]:
    """Primarias EFECTIVAS de una entrada VALIDA: las que ``effective_eligible``
    deja elegibles, en orden declarado.

    Before: ``entry`` paso ``validate_coverage_entry``; ``config`` es el motor config.
    During: deriva de ``effective_eligible`` (UNICA fuente de la regla de estado):
        una primaria RETIRADA (status != active) no es efectiva, de modo que si
        se cuelga no sustituye ni agota nada.
    After: lista de ``backend_key`` en el orden de ``entry["backend_keys"]``.
    """
    eligible, _removed = effective_eligible(entry, config)
    return [k for k in entry["backend_keys"] if k in eligible]


def _activate_reserves_for_nonce(
    hangs: dict[str, list[str]],
    primary: list[str],
    reserves: list[str],
    n: int,
) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    """Reservas activadas, pares (sustituida, reserva) y colgadas sin reserva.

    Before: ``hangs`` clave -> ts de sus filas de colgado en el nonce; ``reserves``
        ya filtradas a las ``active`` y en orden declarado.
    During: una clave esta COLGADA si acumula >= ``n`` filas; solo cuentan las
        primarias y las reservas ya activadas. Cada activacion se EMPAREJA EN ESE
        MOMENTO con la primera colgada aun no sustituida, por (primer ts,
        clave): la relacion causal queda fijada al activar y no se recalcula
        despues. Una reserva activada que tambien se cuelga entra al conjunto de
        colgadas pendientes y pide la siguiente (aunque sus ts sean anteriores a
        los de la primaria que sustituyo).
    After: ``(activadas, pares, agotadas)``; ``agotadas`` = colgadas aun sin
        sustituir cuando ya no quedan reservas libres, por (primer ts, clave).
    """
    activated: list[str] = []
    pairs: list[tuple[str, str]] = []
    substituted: set[str] = set()
    while True:
        pending = sorted(
            (
                k
                for k in [*primary, *activated]
                if len(hangs.get(k, [])) >= n and k not in substituted
            ),
            key=lambda k: (min(hangs[k]), k),
        )
        if not pending or len(activated) >= len(reserves):
            return activated, pairs, pending
        reserve = reserves[len(activated)]
        activated.append(reserve)
        pairs.append((pending[0], reserve))
        substituted.add(pending[0])


def reserve_activation(
    scorecard_rows: list[dict],
    emitted: list[dict],
    entry: dict,
    config: dict,
    *,
    commit_sha: str,
    loop_id: str | None = None,
) -> dict:
    """POLITICA DE RESERVA DE LENTES (WOT-2026-152t, H131): cuando una lente se
    cuelga N veces en una instancia, la siguiente reserva declarada ocupa su sitio.

    Politica (snapshot fechado 2026-11-01, N=2 es propuesta con n pequeno, no
    tasa medida): por entrada de ``eligible_coverage`` se declaran
    ``reserve_backend_keys`` (ORDENADAS) y ``reserve_after_timeouts`` (N,
    obligatorio con reserva). Sin esos campos el mecanismo esta APAGADO.

    Before: ``entry`` es una entrada VALIDA (``validate_coverage_entry``) que
        declara reserva; ``scorecard_rows``/``emitted`` ya leidos; ``config`` es
        el motor config (estado ``active`` de cada reserva).
    During: por instancia (``challenge_nonce`` estructuralmente valido) cuenta
        las filas de colgado de cada clave (``is_hang_row``: ``timeout:`` del
        watchdog O timeout interno de 900 s). Una clave elegible (o reserva ya
        activada) con >= N filas esta colgada; cada reserva ``active`` (en
        orden declarado) se empareja al ACTIVARSE con la primera colgada aun no
        sustituida, por (primer ts, clave); una reserva que tambien se cuelga
        pide la siguiente.
        Ventana = la INSTANCIA, no el commit ni el BA entero: el veredicto debe
        ser reproducible (una ventana "ultimas rondas del BA" cambia al
        auditar el mismo commit mas tarde).
    After: dict ``{"by_nonce": nonce -> {reservas activadas},
        "substitutions": [{nonce, replaced_backend_key, reserve_backend_key,
        timeouts, n, window, evidence_ts}], "exhausted": [{nonce, backend_key,
        timeouts, n, reason}]}``. SOLO AMPLIA el conjunto elegible: nunca quita
        una lente que responde (una que colgo N veces y luego contesto sigue
        contando). Fail-closed sin reserva libre: la colgada queda en
        ``exhausted`` NOMBRADA y el recuento N sigue decidiendo ``ok``; jamas se
        da por cubierto lo que no llega a ``min_distinct``. Sin escritura.
        Solo las primarias ``active`` (las que ``effective_eligible`` deja
        elegibles) activan reserva: una primaria retirada colgada no sustituye
        ni agota nada.
    LIMITES conocidos: (1) una RESERVA que se cuelga sin que ninguna primaria se
        cuelgue no deja entrada en el registro (solo aparece como ``silent_round``
        en el veredicto); (2) el orden por (primer ts, clave) compara el TEXTO ISO
        de ``ts`` del scorecard (formato unico, UTC): un ``ts`` en otro formato
        ordenaria mal.
    """
    n = int(entry["reserve_after_timeouts"])
    registry = (config.get("ensemble_registry") or {}).get("backend_keys") or {}
    reserves = [
        k
        for k in entry["reserve_backend_keys"]
        if (registry.get(k) or {}).get("status") == "active"
    ]
    primary = _effective_primaries(entry, config)
    by_nonce: dict[str, set[str]] = {}
    substitutions: list[dict] = []
    exhausted: list[dict] = []
    counts = _hang_counts_by_nonce(
        scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    for nonce in sorted(counts):
        hangs = counts[nonce]
        activated, pairs, unserved = _activate_reserves_for_nonce(
            hangs, primary, reserves, n
        )
        if activated:
            by_nonce[nonce] = set(activated)
        substitutions.extend(
            {
                "nonce": nonce,
                "replaced_backend_key": key,
                "reserve_backend_key": reserve,
                "timeouts": len(hangs[key]),
                "n": n,
                "window": "nonce",
                "evidence_ts": sorted(hangs[key]),
            }
            for key, reserve in pairs
        )
        exhausted.extend(
            {
                "nonce": nonce,
                "backend_key": key,
                "timeouts": len(hangs[key]),
                "n": n,
                "reason": (
                    "sin lente de reserva elegible (no declarada, agotada o "
                    "retirada): la cobertura NO se da por cubierta"
                ),
            }
            for key in unserved
        )
    return {
        "by_nonce": by_nonce,
        "substitutions": substitutions,
        "exhausted": exhausted,
    }


def _reserve_reason_map(entry: dict, config: dict) -> dict[str, str]:
    """backend_key de reserva -> motivo por el que su ronda NO cuenta (aun).

    ``retired(status=...)`` si la reserva no esta ``active``; si no
    ``reserve_not_activated`` (existe pero ninguna colgada la activo).
    """
    registry = (config.get("ensemble_registry") or {}).get("backend_keys") or {}
    reasons: dict[str, str] = {}
    for key in entry.get("reserve_backend_keys") or []:
        status = (registry.get(key) or {}).get("status")
        reasons[key] = (
            "reserve_not_activated"
            if status == "active"
            else f"retired(status={status})"
        )
    return reasons


def _declares_reserve(entry: dict | None) -> bool:
    """True sii la entrada VALIDA declara politica de reserva (mecanismo encendido)."""
    return bool(entry) and "reserve_backend_keys" in entry


def _stamp_reserve(verdict: dict, entry: dict, reserve: dict) -> None:
    """Registra la politica y sus efectos en el veredicto (registro DERIVADO).

    Before: ``reserve`` viene de ``reserve_activation``; ``entry`` declara reserva.
    During: copia al veredicto la politica declarada y las sustituciones/
        agotamientos; no decide ``ok`` (lo decide el recuento N).
    After: ``verdict`` con ``reserve_policy``, ``reserve_substitutions`` y
        ``reserve_exhausted``. Las claves SOLO existen si la entrada declara reserva.
    """
    verdict["reserve_policy"] = {
        "reserve_backend_keys": list(entry["reserve_backend_keys"]),
        "reserve_after_timeouts": entry["reserve_after_timeouts"],
        "window": "nonce",
    }
    verdict["reserve_substitutions"] = reserve["substitutions"]
    verdict["reserve_exhausted"] = reserve["exhausted"]


LENS_RELIABILITY_BLIND_SPOTS = (
    "H145: solo se ve la raiz de scorecard leida; el scorecard esta fragmentado "
    "por raiz de invocacion (otras raices y sandboxes no cuentan)",
    "un lanzamiento que no termina SIN --watchdog-s (o sin timeout interno) no "
    "escribe fila: no entra en rondas ni en timeouts",
    "ventana temporal sobre las ultimas rondas de cada backend_key: DESCRIPTIVA, "
    "no reproducible al auditar mas tarde; NUNCA decide el gate ni ok",
    "las rondas exploratorias (task_type=exploracion) y las filas sin backend_key "
    "valido (no str o vacio) quedan fuera del denominador (ver denominator)",
    "ORDEN-TS: el orden por `ts` compara el TEXTO ISO y ASUME ts normalizado UTC "
    "(+00:00) como los escribe el motor; con offsets mezclados la ventana puede "
    "invertirse (no se parsean fechas)",
    "H148: arreglada hacia adelante (WOT-2026-152x): `_record_round` registra muda "
    "(output_chars 0 + no-aportacion) un stream de eventos SIN texto del modelo; las "
    "filas historicas ya registradas (p. ej. BA03, nonce eb8b902d, output_chars 778) "
    "siguen contando `ok`: `ok` SOBRESTIMA y `mudas` SUBESTIMA en esas filas; "
    "lens_reliability NO las reclasifica (no toca is_substantive)",
)

# Categorias de `lens_reliability`, EXCLUYENTES y exhaustivas, en este orden.
LENS_RELIABILITY_CATEGORIES = ("ok", "mudas", "timeouts", "transporte", "otras")


def _reliability_category(row: dict) -> str:
    """Categoria de UNA ronda para M3 (ver ``lens_reliability``).

    Before: ``row`` es una fila ``ronda`` del scorecard.
    During: un ``failure_mode`` no-str y no vacio (fila corrupta) es ``otras`` sin
        lanzar; despues ``timeouts`` (``is_hang_row``, ambas formas) > ``transporte``
        (``failure_mode`` que empieza por ``transport_failed``) > ``otras`` (cualquier
        otro ``failure_mode``: usage-error, preflight, missing-nonce...) > ``ok``
        (``is_substantive``) > ``mudas`` (sin ``failure_mode`` y no sustantiva).
    After: una de ``LENS_RELIABILITY_CATEGORIES``. Sin I/O; no cambia ``is_substantive``.
    """
    raw_mode = row.get("failure_mode")
    if raw_mode and not isinstance(raw_mode, str):
        # fila CORRUPTA (failure_mode entero, lista...): no se puede clasificar
        # por su texto y no debe tumbar el informe; cuenta como `otras`.
        return "otras"
    if is_hang_row(row):
        return "timeouts"
    mode = _failure_mode_text(row)
    if mode.startswith("transport_failed"):
        return "transporte"
    if mode:
        return "otras"
    return "ok" if is_substantive(row) else "mudas"


def _valid_backend_key(row: dict) -> bool:
    """True sii ``backend_key`` es un str no vacio (ni solo blancos).

    Una fila con ``backend_key`` lista, dict, int, bool... (corrupta) NO puede ser
    clave de un dict ni ordenarse junto a strs: se excluye del conteo por lente y
    se cuenta en ``excluded_without_backend_key`` en vez de lanzar.
    """
    key = row.get("backend_key")
    return isinstance(key, str) and bool(key.strip())


def lens_reliability(rows: list[dict], *, window: int = 5) -> dict:
    """M3 (WOT-2026-152t-2): fiabilidad de cada lente sobre sus ultimas rondas.

    Before: ``rows`` son filas del scorecard (``_read_scorecard``); ``window`` es
        un entero >= 1 (si no, ``ValueError``).
    During: toma solo ``event == "ronda"`` con ``backend_key`` VALIDO (str no
        vacio; si no, cuenta en ``excluded_without_backend_key``, nunca lanza) y SIN
        ``task_type == "exploracion"`` (el mismo criterio del gate), ordena por
        (``ts``, orden de aparicion) y, por CADA ``backend_key``, se queda con sus
        ultimas ``window`` rondas. Clasifica cada una con
        ``_reliability_category`` (``ok``, ``mudas``, ``timeouts``, ``transporte``,
        ``otras``). El DENOMINADOR queda declarado: filas leidas, rondas contadas,
        las excluidas por exploracion o sin ``backend_key`` valido y, por lente,
        ``rondas`` (en ventana) y ``rondas_totales`` (antes de la ventana).
    After: ``{"window", "denominator", "by_backend", "blind_spots"}``. Es una
        medicion DESCRIPTIVA y PURA: no escribe, no muta ``rows`` y NUNCA decide
        el gate ni ``ok`` (la ventana temporal no es reproducible). Una lente que
        cuelga sin watchdog no deja fila y no aparece (``blind_spots``).
    """
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError(f"window debe ser un entero >= 1 (recibido {window!r})")
    rondas = [
        (str(r.get("ts") or ""), i, r)
        for i, r in enumerate(rows)
        if isinstance(r, dict) and r.get("event") == "ronda"
    ]
    exploration = sum(1 for _ts, _i, r in rondas if r.get("task_type") == "exploracion")
    no_key = sum(
        1
        for _ts, _i, r in rondas
        if r.get("task_type") != "exploracion" and not _valid_backend_key(r)
    )
    per_key: dict[str, list[dict]] = {}
    for _ts, _i, r in sorted(rondas, key=lambda t: (t[0], t[1])):
        if r.get("task_type") == "exploracion" or not _valid_backend_key(r):
            continue
        per_key.setdefault(r["backend_key"], []).append(r)
    by_backend: dict[str, dict[str, int]] = {}
    for key in sorted(per_key):
        recent = per_key[key][-window:]
        entry = {cat: 0 for cat in LENS_RELIABILITY_CATEGORIES}
        for r in recent:
            entry[_reliability_category(r)] += 1
        entry["rondas"] = len(recent)
        entry["rondas_totales"] = len(per_key[key])
        by_backend[key] = entry
    return {
        "window": window,
        "denominator": {
            "rows_read": len(rows),
            "ronda_rows": len(rondas),
            "excluded_exploracion": exploration,
            "excluded_without_backend_key": no_key,
            "counted": sum(len(v) for v in per_key.values()),
            "backend_keys": len(per_key),
        },
        "by_backend": by_backend,
        "blind_spots": list(LENS_RELIABILITY_BLIND_SPOTS),
    }


def _run_lens_reliability(project_root: Path, window: int) -> int:
    """Flag ``--lens-reliability``: imprime M3 en SOLO LECTURA y sale 0.

    Before: ``project_root`` es la raiz de scorecard a leer (H145: solo esa).
    During: ``_read_scorecard`` + ``lens_reliability``; no llama a ``audit`` ni
        decide ningun veredicto.
    After: una linea JSON ``{"lens_reliability": ...}`` determinista; rc 0, o rc 1
        con un ERROR si ``window`` no es valido.
    """
    try:
        report = lens_reliability(_read_scorecard(project_root)[0], window=window)
    except ValueError as exc:
        print(f"[loop-exec] ERROR: {exc}")
        return 1
    print(json.dumps({"lens_reliability": report}, ensure_ascii=True, sort_keys=True))
    return 0


def audit_commit(
    scorecard_rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    min_distinct: int,
    loop_id: str | None = None,
    backend_labs: dict[str, str] | None = None,
    fallback_events: list[dict] | None = None,
    config: dict | None = None,
) -> dict:
    """Veredicto para UN commit: {commit_sha, distinct_backends, min_distinct, ok}.

    Before: ``scorecard_rows`` y ``emitted`` contienen las rondas y nonces
        disponibles; ``commit_sha`` es el SHA exacto del commit auditado.
    During: acredita instancias por nonce y evalua los recibos de nivel solo
        para filas cuyo ``commit_sha`` coincide exactamente con el auditado;
        las filas que ``is_hang_row`` reconoce como timeout no se consideran
        candidatas a fallo de recibo de nivel.
    After: devuelve un veredicto por commit; ``level_failures`` solo puede
        contener filas del commit solicitado y bloquea ``ok`` cuando existe.

    C' (DEC-bucle-doc-001): `ok` es True sii ALGUNA INSTANCIA (challenge_nonce)
    alcanza `min_distinct` con lentes sustantivas; las instancias que no llegan
    quedan nombradas en `per_nonce`. `distinct_backends` (la union) se sigue
    reportando para diagnostico, pero ya no decide: la union de dos corridas
    de 2 lentes no prueba independencia.

    El commit_sha se compara por prefijo NO: se exige match exacto del campo
    `commit_sha` que el receipt declara (la ENTRADA CLI se normaliza en
    `resolve_input_commit_sha`; S1B item 1). La equivalencia de un rebase se
    aplica fuera de esta funcion, proyectando copias sobre T antes de llamarla.
    """
    backends = distinct_execution_backends(
        scorecard_rows,
        emitted,
        commit_sha=commit_sha,
        loop_id=loop_id,
        fallback_events=fallback_events,
        config=config,
    )
    fanouts = nonce_fanouts(
        scorecard_rows,
        emitted,
        commit_sha=commit_sha,
        loop_id=loop_id,
        fallback_events=fallback_events,
        config=config,
    )
    per_nonce = [
        {
            "nonce": nonce,
            "backends": sorted(instancia),
            "distinct": len(instancia),
            "ok": len(instancia) >= min_distinct,
        }
        for nonce, instancia in sorted(fanouts.items())
    ]
    lab_warnings = lab_independence_warnings(
        scorecard_rows,
        emitted,
        commit_sha=commit_sha,
        backend_labs=backend_labs,
        loop_id=loop_id,
    )

    def is_level_candidate(row: dict) -> bool:
        if is_hang_row(row):
            return False
        if row.get("event", "ronda") != "ronda":
            return False
        if row.get("nivel_gate_version") or any(
            row.get(name) is not None
            for name in ("uso", "nivel_max_uso", "nivel_clave", "peticion", "techo")
        ):
            return True
        raw_ts = row.get("ts")
        try:
            stamp = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")).date()
        except (TypeError, ValueError):
            return False
        return stamp >= INTEGRATION_CUTOFF

    level_failures = [
        row
        for row in scorecard_rows
        if row.get("commit_sha") == commit_sha
        and is_level_candidate(row)
        and not validate_level_receipt(row)["ok"]
    ]
    substitutions = _fallback_substitutions_for_rows(
        [
            row
            for row in scorecard_rows
            if row.get("commit_sha") == commit_sha
            and row.get("event", "ronda") == "ronda"
        ],
        fallback_events=fallback_events,
        config=config,
    )
    result = {
        "commit_sha": commit_sha,
        "distinct_backends": sorted(backends),
        "min_distinct": min_distinct,
        # C' (DEC-bucle-doc-001): decide la INSTANCIA, no la union.
        "ok": any(entry["ok"] for entry in per_nonce) and not level_failures,
        # Instancias por nonce, con las que no llegan a N NOMBRADAS.
        "per_nonce": per_nonce,
        # WOT-2026-043q: rondas que corrieron y callaron. Se reportan SIEMPRE
        # (tambien en verde): una lente muda es una senal aunque el resto alcance
        # el minimo.
        "silent_rounds": silent_rounds(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        ),
        "composicion": fanout_composition(
            scorecard_rows,
            emitted,
            commit_sha=commit_sha,
            loop_id=loop_id,
            fallback_events=fallback_events,
            config=config,
        ),
        # WOT-2026-044p (b): nonces emitidos sin rondas (bucle declarado pero
        # no acreditado). Se reportan SIEMPRE: es la peor senal porque el
        # trabajo se perdio sin deteccion.
        "orphan_nonces": orphan_nonces(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        ),
        # C': rondas descartadas por nonce no emitido, antes mudas en el
        # `continue` de structurally_valid_rounds. Se NOMBRAN siempre.
        "fabricated_rounds": fabricated_nonce_rounds(
            scorecard_rows, emitted, commit_sha=commit_sha, loop_id=loop_id
        ),
    }
    if level_failures:
        result["level_failures"] = level_failures
    if substitutions:
        result["sustituciones"] = substitutions
    if lab_warnings:
        result["lab_warnings"] = lab_warnings
    return result


def summarize_loop_groups(
    commit_shas: list[str], per_commit_loop: dict[str, str]
) -> dict[str, list[str]]:
    """WOT-2026-055p: agrupa commits de `loop_execution_targets.txt` por su
    `loop=<id>` compartido, PARA REPORTAR -- nunca para decidir acreditacion.

    Historia (DESIGN_REVIEW, 2026-10-11): una v1 de este ticket proponia un
    nonce compartido que acreditara VARIOS commits con UNA sola ronda real,
    descartada tras bucle adversarial (Codex RECHAZA, qwen3.6 APRUEBA CON
    CAMBIOS) por permitir acreditar commits SIN que ninguna lente revisara su
    contenido -- el nonce compartido conectaba un commit revisado con otros
    que no lo estaban. El `loop_id` compartido en `_parse_loop_execution_targets`
    YA ACREDITA cada commit por separado (cada uno exige su propia ronda con
    `commit_sha` exacto, intacto en `structurally_valid_rounds`); esta funcion
    SOLO agrupa el TEXTO del reporte agregado para que un humano lea "grupo
    L800: 3 commits" en vez de 3 lineas sueltas sin relacion visible.

    Before: `commit_shas` es la lista en el orden del fichero de targets;
        `per_commit_loop` es el mapeo sha->loop_id de
        `_parse_loop_execution_targets` (puede faltar un sha si no declaro
        `loop=`).
    During: agrupa preservando el orden de PRIMERA aparicion, tanto de grupos
        como de commits dentro de cada grupo. Los commits SIN `loop_id`
        declarado van bajo la clave `None` (sin agrupar, cada uno solo).
    After: `{loop_id_o_None: [shas en orden]}`. No lee disco, no decide
        ok/not-ok de ningun commit -- es puro formateo de lo ya calculado por
        `_loop_accreditation_failures`.
    """
    groups: dict[str, list[str]] = {}
    for sha in commit_shas:
        key = per_commit_loop.get(sha) or ""
        groups.setdefault(key, []).append(sha)
    return groups


def _audit_verdict_with_rows(
    rows: list[dict],
    emitted: list[dict],
    *,
    commit_sha: str,
    loop_id: str | None,
    plan: dict,
    coverage_entry: dict | None,
    coverage_key: str | None,
    tickets: list[str],
    exempt: bool,
    policy_min: int,
    deliverable_type: str | None,
    min_distinct: int | None,
    phase: str | None,
    delivery_authority: str | None,
    backend_labs: dict[str, str],
    fallback_events: list[dict] | None,
    config: dict,
    require_destino_lens: bool,
) -> dict:
    """Calcula un veredicto con evidencia propia o proyectada.

    Before: ``rows`` y ``emitted`` son la evidencia a contar; ``plan`` y el
        resto de metadatos ya se calcularon exclusivamente desde T.
    During: ejecuta el pipeline canonico de auditoria, elegibilidad, reservas,
        ambito de destino y deuda.
    After: devuelve un veredicto sin escribir ni modificar las listas recibidas.
    """
    destination_lens_ok = has_substantive_destination_lens(
        rows, emitted, commit_sha=commit_sha, loop_id=loop_id
    )
    verdict = audit_commit(
        rows,
        emitted,
        commit_sha=commit_sha,
        min_distinct=plan["applied_min"],
        loop_id=loop_id,
        backend_labs=backend_labs,
        fallback_events=fallback_events,
        config=config,
    )
    if plan["eligible"] is not None:
        reason_map = apply_eligible_reasons(coverage_entry or {}, plan["removed"])
        reserve = None
        if _declares_reserve(coverage_entry):
            reserve = reserve_activation(
                rows,
                emitted,
                coverage_entry,
                config,
                commit_sha=commit_sha,
                loop_id=loop_id,
            )
            reason_map = {**_reserve_reason_map(coverage_entry, config), **reason_map}
        apply_eligibility(
            verdict,
            plan["eligible"],
            reason_map,
            reserve["by_nonce"] if reserve else None,
        )
        if reserve is not None:
            _stamp_reserve(verdict, coverage_entry, reserve)
    if plan["block_reason"] is not None:
        verdict["ok"] = False
        verdict["coverage_error"] = plan["block_reason"]
    if require_destino_lens and not destination_lens_ok:
        verdict["ok"] = False
    verdict.update(
        {
            "loop_id": loop_id,
            "deliverable_type": deliverable_type,
            "policy_min": policy_min,
            "min_aplicado": plan["applied_min"],
            "min_origen": plan["min_origen"],
            "coverage_key": coverage_key,
            "coverage_source": COVERAGE_SOURCE_LABEL if coverage_key else None,
            "eligible_declared": (
                sorted(coverage_entry["backend_keys"])
                if coverage_entry is not None
                else None
            ),
            "eligible_effective": (
                sorted(plan["eligible"]) if plan["eligible"] is not None else None
            ),
            "declared_removed": plan["removed"],
            "tickets": tickets,
            "exempt": exempt,
            "override": min_distinct,
            "override_below_policy": plan["override_below_policy"],
            "phase": phase,
            "delivery_authority": delivery_authority,
        }
    )
    # WOT-2026-143a: deuda historica declarada por SHA40 exacto. Solo levanta
    # un FALLO (nunca altera un OK) y queda NOMBRADA en el veredicto.
    debt = historic_debt_ficha(commit_sha)
    verdict["debt"] = debt
    verdict["debt_waived"] = debt is not None and not verdict["ok"]
    if verdict["debt_waived"]:
        verdict["ok"] = True
    return verdict


def _equivalence_records(verdict: dict, nonce_sources: dict[str, str]) -> list[dict]:
    """Resume las equivalencias cuyos backends sobrevivieron elegibilidad.

    Before: ``verdict`` ya paso ``apply_eligibility`` y el mapa nonce->S es local.
    During: conserva solo nonces con backend keys contadas.
    After: devuelve entradas ordenadas para recibo y salida, sin mutar el veredicto.
    """
    by_nonce = {
        entry.get("nonce"): entry
        for entry in verdict.get("per_nonce", [])
        if isinstance(entry, dict)
    }
    result: list[dict] = []
    for nonce, source in sorted(
        nonce_sources.items(), key=lambda item: (item[1], item[0])
    ):
        entry = by_nonce.get(nonce)
        backend_keys = sorted(entry.get("backends") or []) if entry else []
        if backend_keys:
            result.append(
                {"commit_sha": source, "nonce": nonce, "backend_keys": backend_keys}
            )
    return result


def audit(
    project_root: Path,
    *,
    commit_shas: list[str],
    deliverable_type: str | None = None,
    min_distinct: int | None = None,
    loop_id: str | None = None,
    phase: str | None = None,
    delivery_authority: str | None = None,
    config: dict | None = None,
    fallback_events: list[dict] | None = None,
    require_destino_lens: bool = False,
    git_root: Path | None = None,
    incluir_retro: bool = False,
) -> list[dict]:
    """Veredicto por cada commit del vuelo, leyendo scorecard + emitted del destino.

    Before: `project_root` es el destino-rol con `.agent/runtime/ensemble/`;
        `commit_shas` son los commits de ticket a verificar (entrada, NO descubierta
        aqui). `min_distinct` gana sobre `deliverable_type` si se pasa, pero con
        cobertura declarada NO puede bajar del minimo derivado (WOT-2026-129y D5).
        `phase`+`delivery_authority` JUNTOS activan la cobertura elegible
        declarada; sin ambos, el camino es byte-legacy (prepush/cierre no cambian).
        `require_destino_lens` activa explícitamente el gate de ámbito de destino;
        su default False conserva el veredicto heredado.
    During: lee scorecard y emitted_nonces (ambos estrictos-UTF8); por commit
        resuelve el minimo (cobertura/declared/strict/exento, D4-D6), cuenta con
        `audit_commit` y, si hay cobertura valida, filtra a las claves elegibles
        (`apply_eligibility`). Cada veredicto lleva el receipt DoD 6
        (min_aplicado/min_origen/eligible/tickets/override).
        La equivalencia de un rebase se intenta solo si el veredicto propio falla:
        se valida en Git y sus filas se proyectan en memoria sobre T antes de
        repetir el mismo pipeline.
    After: lista de veredictos por commit. NO imprime ni sale; el CLI formatea.
        Sin efectos de escritura. Con `incluir_retro=True`, las filas `retro`
        se proyectan en memoria a `objeto=None`, sin mutar el scorecard.
    """
    scorecard_rows, _sha = _read_scorecard(project_root)
    scorecard_rows = _filas_para_auditar(scorecard_rows, incluir_retro)
    emitted = read_emitted_nonces(project_root)
    coverage_entry: dict | None = None
    coverage_reason: str | None = None
    coverage_key: str | None = None
    cfg: dict | None = config
    if cfg is None:
        try:
            cfg = load_motor_config()
        except Exception:
            cfg = {}
    backend_labs = backend_labs_from_config(cfg)
    if phase is not None and delivery_authority is not None:
        coverage_entry, coverage_reason, coverage_key = coverage_for_root(
            load_eligible_coverage(cfg, phase, delivery_authority), project_root, cfg
        )
    verdicts: list[dict] = []
    for sha in commit_shas:
        policy_min = min_distinct_for(deliverable_type)
        own_rows = [
            r
            for r in scorecard_rows
            if isinstance(r, dict) and r.get("commit_sha") == sha
        ]
        tickets = sorted(
            {t for t in (r.get("ticket") for r in own_rows) if isinstance(t, str) and t}
        )
        exempt = bool(
            coverage_entry
            and (set(coverage_entry.get("exempt_tickets") or []) & set(tickets))
        )
        plan = _coverage_plan(
            coverage_entry=coverage_entry,
            coverage_reason=coverage_reason,
            coverage_key=coverage_key,
            exempt=exempt,
            cfg=cfg,
            phase=phase,
            delivery_authority=delivery_authority,
            deliverable_type=deliverable_type,
            min_distinct=min_distinct,
            policy_min=policy_min,
        )
        verdict = _audit_verdict_with_rows(
            scorecard_rows,
            emitted,
            commit_sha=sha,
            loop_id=loop_id,
            plan=plan,
            coverage_entry=coverage_entry,
            coverage_key=coverage_key,
            tickets=tickets,
            exempt=exempt,
            policy_min=policy_min,
            deliverable_type=deliverable_type,
            min_distinct=min_distinct,
            phase=phase,
            delivery_authority=delivery_authority,
            backend_labs=backend_labs,
            fallback_events=fallback_events,
            config=cfg,
            require_destino_lens=require_destino_lens,
        )
        nonce_sources: dict[str, str] = {}
        if not verdict["ok"]:
            added_rows, added_emissions, nonce_sources = _equivalent_evidence(
                scorecard_rows,
                emitted,
                commit_sha=sha,
                git_roots=(git_root or MOTOR_ROOT, project_root),
                loop_id=loop_id,
            )
            if added_rows:
                verdict = _audit_verdict_with_rows(
                    [*scorecard_rows, *added_rows],
                    [*emitted, *added_emissions],
                    commit_sha=sha,
                    loop_id=loop_id,
                    plan=plan,
                    coverage_entry=coverage_entry,
                    coverage_key=coverage_key,
                    tickets=tickets,
                    exempt=exempt,
                    policy_min=policy_min,
                    deliverable_type=deliverable_type,
                    min_distinct=min_distinct,
                    phase=phase,
                    delivery_authority=delivery_authority,
                    backend_labs=backend_labs,
                    fallback_events=fallback_events,
                    config=cfg,
                    require_destino_lens=require_destino_lens,
                )
        verdict["equivalentes"] = _equivalence_records(verdict, nonce_sources)
        for record in verdict["equivalentes"]:
            differing = relocated_paths(
                (git_root or MOTOR_ROOT, project_root), sha, record["commit_sha"]
            )
            if differing:
                record["difieren"] = differing
        verdicts.append(verdict)
    return verdicts


def _receipt_view(v: dict) -> dict:
    """Subconjunto determinista de un veredicto para el recibo DoD 6.

    Before: veredicto de `audit()` ya enriquecido.
    During: proyecta SOLO campos estables (sin dependencia de orden de claves
        de los diagnosticos) para que dos corridas identicas impriman el mismo
        recibo (test de determinismo).
    After: dict con ticket, commit_sha, loop_id, nonces, distinct_backends,
        elegibles declarada/efectiva, no_contadas (declaradas removidas +
        rondas fuera de cobertura), deliverable_type, policy_min,
        min_aplicado, min_origen, coverage_key, override y ok.
    """
    no_contadas: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for item in (
        *(v.get("declared_removed") or []),
        *(v.get("not_eligible_backends") or []),
    ):
        key = item.get("backend_key")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        no_contadas.append(item)
    receipt = {
        "ticket": v.get("tickets"),
        "commit_sha": v.get("commit_sha"),
        "loop_id": v.get("loop_id"),
        "nonces": [e.get("nonce") for e in v.get("per_nonce", [])],
        "distinct_backends": v.get("distinct_backends"),
        "eligible_declared": v.get("eligible_declared"),
        "eligible_effective": v.get("eligible_effective"),
        "no_contadas": no_contadas,
        "deliverable_type": v.get("deliverable_type"),
        "policy_min": v.get("policy_min"),
        "min_aplicado": v.get("min_aplicado"),
        "min_origen": v.get("min_origen"),
        "coverage_key": v.get("coverage_key"),
        "override": v.get("override"),
        "exempt": v.get("exempt"),
        "debt": v.get("debt"),
        "composicion": v.get("composicion"),
        "ok": v.get("ok"),
        "equivalentes": v.get("equivalentes", []),
    }
    if v.get("reserve_policy") is not None:
        # WOT-2026-152t: SOLO con reserva declarada (aditivo: sin ella el recibo
        # es byte-identico al anterior).
        receipt["reserve_policy"] = v["reserve_policy"]
        receipt["reserve_substitutions"] = v.get("reserve_substitutions")
        receipt["reserve_exhausted"] = v.get("reserve_exhausted")
    if v.get("sustituciones"):
        receipt["sustituciones"] = v["sustituciones"]
    return receipt


def equivalence_lines(commit_sha: str, equivalentes: list[dict]) -> list[str]:
    """Formatea las equivalencias de un veredicto sin duplicar claves.

    Before: ``equivalentes`` contiene entradas derivadas de la auditoria.
    During: valida tipos, ordena claves, emite recolocaciones y elimina duplicados.
    After: devuelve lineas estables sin efectos laterales.
    """
    lines: list[str] = []
    seen: set[str] = set()
    for entry in equivalentes:
        source = entry.get("commit_sha")
        nonce = entry.get("nonce")
        if not isinstance(source, str) or not isinstance(nonce, str):
            continue
        for backend_key in sorted(entry.get("backend_keys") or []):
            if not isinstance(backend_key, str):
                continue
            line = f"EQUIVALENCIA {commit_sha} <- {source}: {backend_key}"
            if line not in seen:
                seen.add(line)
                lines.append(line)
        for path in entry.get("difieren") or []:
            line = f"EQUIVALENCIA-RECOLOCADA {commit_sha} <- {source}: difiere {path}"
            if line not in seen:
                seen.add(line)
                lines.append(line)
    return lines


def resolve_input_commit_sha(project_root: Path, commit_sha: str) -> str:
    """Normaliza la ENTRADA CLI del --commit-sha a sha40 (S1B item 1).

    WOT-2026-067i: la resolucion ya NO vive aqui. Delega en
    `ensemble_dispatch.resolve_governed_commit_sha`, la MISMA funcion que usa el
    EMISOR (`emit-nonce`). Antes cada extremo tenia la suya y discrepaban: el
    lector aceptaba shas del destino y el emisor los bloqueaba, lo que hacia
    INSATISFACIBLE el cierre de todo ticket `delivery_authority: repo_destino`.
    Compartir funcion hace que ambos dominios sean el mismo POR CONSTRUCCION.

    Cambio de comportamiento heredado del helper compartido, deliberado: una
    abreviatura que resuelve a sha40 DISTINTOS en motor y destino ya NO se
    acepta en silencio (antes ganaba el motor) -- ahora es `ValueError`.

    Before: `project_root` resuelto; `commit_sha` la forma recibida (puede ser
        abreviada). `MOTOR_ROOT` es el motor de ESTE checkout.
    During: delega; sin escrituras.
    After: sha40 pleno. `ValueError` NOMBRANDO el sha si es ambiguo entre raices
        o si no resuelve en ninguna (fail-closed: el veredicto no se inventa).
    """
    sha40, _resolved_against = resolve_governed_commit_sha(
        MOTOR_ROOT, project_root, commit_sha
    )
    return sha40


def _resolvable_shas(root: Path, shas: list[str]) -> set[str]:
    """SHAs que resuelven a un COMMIT en `root` (resolucion en lote, D9).

    Predicado unico `<sha>^{commit}` (el mismo de resolve_governed_commit_sha):
    un abreviado que resuelve a un arbol o blob NO resuelve; `missing` y
    `ambiguous` tampoco. Se usa aqui a PROPOSITO (y no en el otro sentido):
    para la PISTA solo importa resoluble-si/no, y el peel convierte la
    ambiguedad en `missing`, que es exactamente "no resoluble".

    Before: `root` es una raiz git candidata; `shas` cadenas sin espacios.
    During: UNA lectura `git cat-file --batch-check` en BYTES (sin shell ni
        pipes: un pipe re-codifica). Sin escrituras.
    After: subconjunto resoluble. Ante git no ejecutable, rc != 0 o salida mas
        corta que la entrada devuelve set() (nada resoluble, sin excepcion).
    """
    clean = [s for s in shas if s and not any(c.isspace() for c in s)]
    if not clean or not root.is_dir():
        return set()
    payload = b"".join(f"{s}^{{commit}}\n".encode() for s in clean)
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), "cat-file", "--batch-check"],  # noqa: S607
            input=payload,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    if len(lines) < len(clean):
        return set()
    resolvable: set[str] = set()
    for sha, line in zip(clean, lines, strict=False):
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "commit":
            resolvable.add(sha)
    return resolvable


def _unresolvable_evidence_shas(project_root: Path) -> list[str]:
    """SHAs citados por la evidencia que no resuelven ni en motor ni destino.

    Conserva el orden de PRIMERA aparicion (scorecard primero, luego
    emitted_nonces) para que la pista de `_print_remap_hint` sea determinista.
    Un SHA resoluble en CUALQUIERA de las dos raices no es huerfano.
    """
    rows, _sha = _read_scorecard(project_root)
    emitted = read_emitted_nonces(project_root)
    ordered: list[str] = []
    seen: set[str] = set()
    for row in [*rows, *emitted]:
        sha = row.get("commit_sha") if isinstance(row, dict) else None
        if isinstance(sha, str) and sha and sha not in seen:
            seen.add(sha)
            ordered.append(sha)
    if not ordered:
        return []
    roots = [MOTOR_ROOT]
    if project_root.resolve() != MOTOR_ROOT.resolve():
        roots.append(project_root)
    resolvable: set[str] = set()
    for root in roots:
        resolvable |= _resolvable_shas(root, ordered)
    return [sha for sha in ordered if sha not in resolvable]


def _print_remap_hint(project_root: Path, affected: list[dict]) -> None:
    """Pista DIAGNOSTICA (nunca un veredicto) en la ruta de fallo (D9).

    Corre SOLO para commits del veredicto con 0 rondas (`per_nonce` vacio)
    cuando la evidencia contiene SHAs no resolubles. Nombra
    `scripts/remap_evidence_shas.py` y la regla (arbol Y patch-id identicos),
    con hasta 3 SHAs (orden de primera aparicion) y su total. Es GLOBAL y no
    afirma que esos SHAs pertenezcan al commit consultado. No cambia ningun
    veredicto ni exit code.
    """
    if not affected:
        return
    try:
        unresolvable = _unresolvable_evidence_shas(project_root)
    except (OSError, ValueError) as exc:
        print(f"[loop-exec]   PISTA no disponible: {exc}", file=sys.stderr)
        return
    if not unresolvable:
        return
    sample = ", ".join(unresolvable[:3])
    for verdict in affected:
        print(
            f"[loop-exec]   PISTA {verdict['commit_sha']}: 0 rondas; la "
            f"evidencia contiene {len(unresolvable)} SHA(s) no resolubles "
            f"(posible reescritura de historia): {sample}. Si reescribiste "
            f"historia, usa scripts/remap_evidence_shas.py: remapea solo "
            f"pares con arbol Y patch-id identicos (git patch-id --stable)."
        )


def _print_reserve(v: dict) -> None:
    """WOT-2026-152t: nombra la sustitucion de una lente colgada por su reserva
    (registro derivado del scorecard) y el agotamiento de la reserva.

    Before: ``v`` es un veredicto de ``audit``; sin reserva declarada no tiene las
        claves y no se imprime nada (salida byte-identica a la anterior).
    During/After: una linea ``RESERVA`` por sustitucion y una ``RESERVA-AGOTADA``
        por colgada sin reserva libre. Solo imprime.
    """
    for sub in v.get("reserve_substitutions") or []:
        print(
            f"[loop-exec]   RESERVA {sub['replaced_backend_key']} -> "
            f"{sub['reserve_backend_key']}: {sub['timeouts']} timeouts "
            f"(N={sub['n']}, ventana={sub['window']}, nonce "
            f"{str(sub['nonce'])[:12]}...)"
        )
    for ex in v.get("reserve_exhausted") or []:
        print(
            f"[loop-exec]   RESERVA-AGOTADA {ex['backend_key']}: {ex['timeouts']} "
            f"timeouts (N={ex['n']}, nonce {str(ex['nonce'])[:12]}...): {ex['reason']}"
        )


def _print_lab_warnings(v: dict) -> None:
    """Imprime una linea ``WARN-LAB`` por cada nonce con laboratorios repetidos.

    Before: ``v`` es un veredicto que puede contener ``lab_warnings``.
    During: recorre solo esas entradas y deja intactos el estado y el exit code.
    After: imprime una advertencia informativa por nonce, o nada si no existe.
    """
    for warning in v.get("lab_warnings") or []:
        print(
            f"[loop-exec]   WARN-LAB {warning['nonce'][:12]}...: "
            f"{warning['distinct_labs']}/{warning['distinct_backends']} "
            f"laboratorios distintos para {warning['backends']} "
            f"(labs={warning['labs']})"
        )


def _print_composition_warnings(v: dict) -> None:
    """Imprime las composiciones incompletas por nonce.

    Before: ``v`` es un veredicto que puede contener ``composicion``.
    During: recorre solo nonces con ``completa`` falsa y nombra las lentes
        perdidas, incluyendo su modo de fallo.
    After: deja una linea ``INCOMPLETA`` por nonce afectado, sin alterar el
        veredicto ni su codigo de salida.
    """
    for nonce, composition in (v.get("composicion") or {}).items():
        if composition.get("completa"):
            continue
        lost = [
            f"{item.get('backend_key')}:{item.get('failure_mode') or 'sin modo'}"
            for item in composition.get("perdidas") or []
        ]
        print(
            f"[loop-exec]   INCOMPLETA {nonce[:12]}...: "
            f"{len(composition.get('vivas') or [])}/"
            f"{len(composition.get('pedidas') or [])} lentes vivas; "
            f"perdidas={lost}"
        )


def _print_verdict(v: dict) -> None:  # noqa: C901
    """Imprime UN veredicto por-commit y sus senales, todas NOMBRADAS.

    Reparto de ciclomatica (el CLI supera C901 con el render inline). Criterio
    ya aplicado a las mudas (WOT-2026-043q): un contador sin nombres obliga a
    re-medir a mano.
    """
    status = "OK" if v["ok"] else "FAIL"
    print(
        f"[loop-exec] {status} {v['commit_sha']}: "
        f"{len(v['distinct_backends'])}/{v['min_distinct']} lentes distintas "
        f"{v['distinct_backends']}"
    )
    _print_lab_warnings(v)
    for sub in v.get("sustituciones") or []:
        motivo = f" ({sub['motivo']})" if sub.get("motivo") else ""
        print(
            f"[loop-exec]   SUSTITUCION {sub.get('requested_profile')} "
            f"[{sub.get('requested_backend_key')}] -> "
            f"{sub.get('fallback_profile')} [{sub.get('fallback_backend_key')}] "
            f"nonce={sub.get('nonce')}: "
            f"{sub.get('failure_class') or 'fallback'}{motivo}"
        )
    _print_composition_warnings(v)
    # WOT-2026-129y: bloqueos de cobertura NOMBRADOS (DoD 2) antes de senales.
    if v.get("coverage_error"):
        print(f"[loop-exec]   COBERTURA {v.get('coverage_key')}: {v['coverage_error']}")
    if v.get("exempt"):
        print(
            f"[loop-exec]   EXENTO: ticket {v.get('tickets')} en "
            f"{v.get('coverage_key')} (exempt_tickets); se evalua con la "
            f"politica estricta policy_min={v.get('policy_min')} "
            "(WOT-2026-129y DoD 5)"
        )
    # WOT-2026-129y: rondas que corrieron fuera de la cobertura declarada.
    for ne in v.get("not_eligible_backends") or []:
        print(
            f"[loop-exec]   NO-ELEGIBLE {ne['backend_key']}: {ne['reason']} "
            "(ronda fuera de la cobertura elegible; no cuenta para N)"
        )
    _print_reserve(v)
    # WOT-2026-143a: deuda historica declarada (SHA40 exacto), nunca silenciosa.
    if v.get("debt_waived"):
        print(
            f"[loop-exec]   DEUDA HISTORICA {v['commit_sha']}: bajo el minimo, "
            f"declarada en HISTORIC_LOOP_DEBT; criterio de salida {v['debt']}"
        )
    # WOT-2026-043q: nombrar a quien callo, en verde y en rojo.
    for s in v["silent_rounds"]:
        kind = (
            "TIMEOUT"
            if _failure_mode_text(s).startswith(TIMEOUT_FAILURE_PREFIX)
            else "MUDA"
        )
        print(
            f"[loop-exec]   {kind} {s['backend_key']}: {s['diagnosis']} "
            f"(output_chars={s['output_chars']})"
        )
    # C' (DEC-bucle-doc-001): las corridas que no llegan a N se NOMBRAN,
    # tambien en verde (una instancia por debajo del minimo es senal aunque
    # otra la alcance).
    for entry in v["per_nonce"]:
        if not entry["ok"]:
            print(
                f"[loop-exec]   NONCE {entry['nonce'][:12]}...: "
                f"{entry['distinct']}/{v['min_distinct']} lentes distintas "
                f"{entry['backends']} (esa corrida no llega a N)"
            )
    # C': receipts con nonce no emitido, antes un `continue` mudo.
    for f in v["fabricated_rounds"]:
        print(
            f"[loop-exec]   FABRICADO {f['backend_key']} (nonce "
            f"{f['nonce'][:12]}...): {f['reason']}"
        )
    # WOT-2026-044p (b): nonces emitidos sin rondas (bucle declarado pero
    # no acreditado). Se reportan SIEMPRE como ERROR porque es la peor senal.
    for o in v["orphan_nonces"]:
        print(
            f"[loop-exec]   HUERFANO {o['nonce'][:12]}... "
            f"(loop={o['loop_id']}): {o['diagnosis']}"
        )
    for line in equivalence_lines(v["commit_sha"], v.get("equivalentes", [])):
        print(f"[loop-exec]   {line}")


def _run_writer_model_mode(args: argparse.Namespace) -> int | None:
    """Ejecuta el modo CLI temprano de validacion del modelo del escritor.

    Before: ``args`` contiene las opciones parseadas por ``main``.
    During: valida el modelo o la paridad cuando se solicito uno de esos modos
        y emite un resultado determinista.
    After: devuelve el exit code del modo solicitado o ``None`` para continuar
        con la auditoria normal.
    """
    if args.writer_model is not None:
        res = validate_writer_model(args.writer_model)
    elif args.declared_model is not None or args.executed_model is not None:
        res = check_writer_model_parity(args.declared_model, args.executed_model)
    else:
        return None
    print(
        f"[loop-exec] {'OK' if res['ok'] else 'BLOQUEADO'} writer-model: "
        f"{res['reason']}"
    )
    return 0 if res["ok"] else 1


def _run_early_mode(args: argparse.Namespace) -> int | None:
    """Despacha los modos CLI que resuelven y salen antes de auditar.

    Before: ``args`` parseado por ``main``.
    During: si hay flags de modelo del escritor delega en
        ``_run_writer_model_mode``; si no, en ``_run_lens_reliability`` cuando se
        pidio; si no, no hay modo temprano.
    After: exit code del modo solicitado o ``None`` para seguir con ``audit``.
    """
    if (
        args.writer_model is not None
        or args.declared_model is not None
        or args.executed_model is not None
    ):
        return _run_writer_model_mode(args)
    if args.lens_reliability:
        return _run_lens_reliability(
            Path(args.project_root).resolve(), args.lens_window
        )
    return None


FALLBACK_EVENTS_REL = Path(".agent/runtime/ensemble/fallback_events.jsonl")


def _read_fallback_events(project_root: Path) -> list[dict]:
    """Lee fallback_events.jsonl con degradacion controlada.

    Before: project_root es la raiz del proyecto auditado.
    During: lee cada linea JSON; una ausencia, lectura fallida o linea corrupta
        devuelve una lista vacia y emite exactamente un WARN en stderr.
    After: devuelve solo objetos dict validos o una lista vacia; nunca propaga
        una excepcion del artefacto historico.
    """
    path = project_root / FALLBACK_EVENTS_REL
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        print(
            f"[loop-exec] WARN: no se pudo leer {FALLBACK_EVENTS_REL}: {exc}; "
            "se audita sin eventos de fallback.",
            file=sys.stderr,
        )
        return []
    events: list[dict] = []
    try:
        for line_number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError(f"linea {line_number} no contiene un objeto JSON")
            events.append(event)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        print(
            f"[loop-exec] WARN: {FALLBACK_EVENTS_REL} corrupto ({exc}); "
            "se audita sin eventos de fallback.",
            file=sys.stderr,
        )
        return []
    return events


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument(
        "--project-root",
        required=True,
        help=(
            "repo_destino / AGENT_PROJECT_ROOT -- NO el repo_motor en topologia "
            "motor+destino (code-only). Ahi vive .agent/runtime/ensemble/"
            "emitted_nonces.jsonl y scorecard.jsonl; pasar el repo_motor da "
            "silenciosamente 0 lentes sin ningun aviso."
        ),
    )
    ap.add_argument(
        "--commit-sha",
        action="append",
        default=[],
        help="commit de ticket a verificar (repetible)",
    )
    ap.add_argument("--deliverable-type", default=None)
    ap.add_argument(
        "--min-distinct",
        type=int,
        default=None,
        help=(
            "override del N minimo (WOT-2026-129y D5): con cobertura "
            "policy=declared NO puede bajar del minimo declarado (se rechaza); "
            "por debajo de policy avisa por stderr y queda en el recibo"
        ),
    )
    ap.add_argument("--loop-id", default=None)
    ap.add_argument(
        "--phase",
        default="MANAGER_REVIEW",
        help="fase para la clave de cobertura <PHASE>:<AUTHORITY> (default: MANAGER_REVIEW)",
    )
    ap.add_argument(
        "--delivery-authority",
        default=None,
        help=(
            "delivery_authority del ticket (p. ej. repo_motor); solo con este "
            "flag (y su clave declarada) se aplica la cobertura elegible "
            "WOT-2026-129y; sin el, camino legacy"
        ),
    )
    ap.add_argument(
        "--require-destino-lens",
        action="store_true",
        help=(
            "exige una ronda valida y sustantiva con lens_scope=destino "
            "(WOT-2026-055l); por defecto conserva la conducta heredada"
        ),
    )
    ap.add_argument(
        "--lens-reliability",
        action="store_true",
        help=(
            "M3 (WOT-2026-152t-2): imprime la fiabilidad de cada lente sobre sus "
            "ultimas rondas del scorecard leido y sale 0. SOLO LECTURA: no audita "
            "commits ni decide ningun veredicto"
        ),
    )
    ap.add_argument(
        "--lens-window",
        type=int,
        default=5,
        help="rondas por lente que mira --lens-reliability (default: 5)",
    )
    ap.add_argument("--writer-model", default=None)
    ap.add_argument("--declared-model", default=None)
    ap.add_argument("--executed-model", default=None)
    args = ap.parse_args(argv)

    early_rc = _run_early_mode(args)
    if early_rc is not None:
        return early_rc
    if not args.commit_sha:
        print("[loop-exec] SKIP: no --commit-sha dado (nada que verificar).")
        return 0

    project_root = Path(args.project_root).resolve()
    fallback_events = _read_fallback_events(project_root)
    # S1B item 1: normalizar la ENTRADA CLI (sha corto -> sha40) ANTES de
    # auditar. El join exacto de `audit_commit` queda intacto.
    resolved_shas: list[str] = []
    for sha in args.commit_sha:
        try:
            canonical = resolve_input_commit_sha(project_root, sha)
        except ValueError as exc:
            print(f"[loop-exec] ERROR: {exc}")
            return 1
        if canonical != sha:
            print(
                f"[loop-exec] sha normalizado: {sha} -> {canonical}",
                file=sys.stderr,
            )
        resolved_shas.append(canonical)
    verdicts = audit(
        project_root,
        commit_shas=resolved_shas,
        deliverable_type=args.deliverable_type,
        min_distinct=args.min_distinct,
        loop_id=args.loop_id,
        phase=args.phase,
        delivery_authority=args.delivery_authority,
        fallback_events=fallback_events,
        require_destino_lens=args.require_destino_lens,
    )
    failures = [v for v in verdicts if not v["ok"]]
    for v in verdicts:
        # WOT-2026-129y D5: un override por debajo de policy NO es silencioso.
        if v.get("override_below_policy"):
            print(
                f"[loop-exec] WARN: --min-distinct {v.get('override')} por debajo "
                f"de policy_min={v.get('policy_min')} (deliverable_type="
                f"{v.get('deliverable_type')}): se aplica por mandato CLI y queda "
                "registrado en el recibo; no lo uses para saltarte la politica.",
                file=sys.stderr,
            )
        _print_verdict(v)
        # WOT-2026-129y DoD 6: recibo reproducible por commit (JSON determinista).
        print(json.dumps({"loop_exec_receipt": _receipt_view(v)}, ensure_ascii=True))
        if v["orphan_nonces"] and v not in failures:
            failures.append(v)
    if failures:
        # WOT-2026-088b (D9): pista GLOBAL y solo diagnostica en la ruta de
        # fallo, para commits con 0 rondas; no altera veredictos ni exit code.
        _print_remap_hint(project_root, [v for v in failures if not v["per_nonce"]])
        print(
            "\n[loop-exec] ERROR: el bucle 1->9->2 NO corrio (o corrio DEGRADADO) "
            "para el/los commit(s) de arriba.\n"
            "  Cada commit de ticket exige >=N rondas de EJECUCION con backend_key\n"
            "  DISTINTO, un challenge_nonce emitido FUERA (emit-nonce) ANTES de la\n"
            "  ronda, y CONTENIDO en la respuesta: una lente que corre y CALLA no\n"
            "  aporta independencia (WOT-2026-043q). Las rondas MUDA de arriba, si\n"
            "  las hay, dicen si el fallo es de TRANSPORTE (no hubo llamada) o del\n"
            "  BACKEND (hubo llamada y respondio vacio). Corre el bucle de gobierno\n"
            "  de verdad -- no es una norma, es una barrera (WOT-2026-040b)."
        )
        return 1
    print("[loop-exec] OK: cada commit tiene el fan-out de gobierno ejecutado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
