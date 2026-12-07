#!/usr/bin/env python3
"""Lint de clasificacion de endpoints de ensemble (WOT-2026-221b, schema v2).

Cada endpoint `active` de `.agent/config/agents.json::ensemble_registry.
backend_keys` declara identidad historica y los siete campos v2. Este modulo es
la UNICA capa que valida esa clasificacion.

Esquema CONGELADO Y VERSIONADO (`ensemble_registry.classification.schema_version`):
la version 2 fija los campos requeridos, los tiers historicos, los niveles y un
suelo de laboratorios (ver `FROZEN`). La version 1 se conserva para fixtures y
lectores historicos, pero el registro real debe estar en v2.
Los dependientes (089i, 089j, 089k) lo citan como
`classification schema v<N> @ <SHA del commit 089h-1>`.

Reglas de identidad historica:
  - `lab`: quien entreno los pesos (no quien los sirve), de la tabla cerrada
    `classification.labs`. Un laboratorio nuevo = ampliar la tabla = decision
    humana.
  - `family`: una palabra en minusculas, sin version ni tamano.
  - `tier`: etiqueta historica conservada; no decide ningun gate v2.
  - `generation`: entero >= 1, ordinal dentro de (family, tier); lo asigna una
    persona y no se recalcula al leer. Sin version comparable (alias) = 1.
  - `variant`: cadena libre no vacia, opcional.

Este lint NO enruta ni cuenta independencia (089i) y solo mira el agents.json
del MOTOR; no se invoca desde `load_agents_config` para no volver ilegible el
config de un destino desfasado.

Ademas de la clasificacion v1/v2 (WOT-2026-221b), este lint valida (WOT-2026-088l):
  - l-01/l-04 (defensa, el filtro real vive en `resolver_asignacion.resolve`):
    solo cuenta como activa una clave con `status: active` explicito.
  - l-02: toda clave de registro `active` y todo perfil de `ensemble_profiles`
    que la usa declaran un `backend` presente en el `backends` del MISMO
    `config` (si `config` no declara `backends`, este eje se omite: no hay
    universo contra el que comprobar).
  - l-03: `backend_keys` es append-only contra `git show HEAD:<ruta>` cuando
    `path` vive bajo un `.git` localizable; sin ese `.git`, el eje se omite
    (fixture sintetica fuera de cualquier repo); con `.git` pero HEAD no
    legible, es "no verificable", nunca OK.

Exit codes: 0 (ok), 1 (hallazgos), 2 (no verificable: config ilegible, sin
endpoints, o HEAD no legible para el eje append-only; nunca se imprime OK sin
haber comprobado ninguno).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = MOTOR_ROOT / ".agent" / "config" / "agents.json"

FROZEN: dict[str, dict[str, tuple[str, ...]]] = {
    "1": {
        "required_fields": ("lab", "family", "tier", "generation"),
        "tiers": ("full", "flash"),
        "labs_floor": (
            "Alibaba",
            "Anthropic",
            "Cohere",
            "DeepSeek",
            "Google",
            "MiniMax",
            "Mistral AI",
            "Moonshot",
            "NVIDIA",
            "OpenAI",
            "Xiaomi",
            "Zhipu",
        ),
    },
    "2": {
        "required_fields": (
            "lab",
            "family",
            "tier",
            "generation",
            "nivel",
            "esfuerzo",
            "acceso",
            "presupuesto",
            "limite",
            "uso_maximo",
            "nivel_decidido_por",
        ),
        "tiers": ("full", "flash"),
        "labs_floor": (
            "Alibaba",
            "Anthropic",
            "Cohere",
            "DeepSeek",
            "Google",
            "MiniMax",
            "Mistral AI",
            "Moonshot",
            "NVIDIA",
            "OpenAI",
            "Xiaomi",
            "Zhipu",
        ),
    },
}
OPTIONAL_FIELDS = ("variant",)
_FAMILY_RE = re.compile(r"^[a-z][a-z0-9]*$")
TIER_FLASH_MARKERS = frozenset({"flash", "mini", "haiku", "lite", "nano"})
LEVELS = ("base", "medio", "alto", "premium")
# "medio" admitido por orden del usuario (2026-12-07): DeepSeek flash a medium por consumo de NaN.
EFFORTS = ("medio", "alto", "maximo")
ACCESS = ("cuenta_propia", "gratuito", "externo_pago")
BUDGETS = (
    "nan_creditos",
    "gratuito_limite",
    "suscripcion_claude",
    "suscripcion_codex",
    "externo_pago",
)

# DoD (c): pares (backend, model) que MODEL_FAMILY_MAP conoce y el registro no
# clasifica. Delta EXPLICITO y exacto (snapshot 2026-11-01): un par nuevo en el
# mapa sin endpoint clasificado FALLA hasta que se declare aqui o se clasifique.
HISTORIC_MAP_ONLY = {
    ("opencode", "opencode-go/glm-5.2"),  # 384 filas de scorecard (decision 2026-09-29)
    ("codex", None),
    ("codex", "gpt-5.4"),
    ("codex", "gpt-5.4-mini"),
    ("codex", "gpt-5.5"),
    ("codex", "gpt-6-astra"),
    # Celda opencode por API directa (commit 8647f553, orden 7922c951).
    ("opencode", "anthropic/claude-sonnet-5"),
    # WOT-2026-143e: el índice normalizado conserva la pareja gemini/model
    # como map-only; la pareja de registro antigravity/model está declarada en
    # REGISTRY_V2_ONLY_PAIRS porque no tiene entrada exacta en el mapa.
    ("gemini", "gemini-3.8-flash-high"),
}
# Par con endpoint en el registro pero SIN clasificar: lab desconocido (stealth).
REGISTRY_UNCLASSIFIED_PAIRS = {("openrouter_api", "stealth/space-bunny-alpha")}
REGISTRY_V2_ONLY_PAIRS = {
    ("claude", "claude-sonnet-5"),
    ("antigravity", "gemini-3.8-flash-high"),
}


def derived_family_map(config: dict) -> dict[tuple, str]:
    """Deriva el mapa `(backend, model) -> family` desde el registro.

    Before: `config` es un `agents.json` parseado.
    During: recoge solo endpoints con los cuatro campos de identidad y pares
        hashables; los datos mal formados se dejan al lint estructural.
    After: devuelve el mapa derivado sin modificar `config`.
    """
    out: dict[tuple, str] = {}
    registry = config.get("ensemble_registry", {})
    keys = registry.get("backend_keys", {}) if isinstance(registry, dict) else {}
    for ent in keys.values() if isinstance(keys, dict) else ():
        if not isinstance(ent, dict) or not all(
            field in ent for field in ("lab", "family", "tier", "generation")
        ):
            continue
        backend, model, family = ent.get("backend"), ent.get("model"), ent.get("family")
        if all(value is None or isinstance(value, str) for value in (backend, model)):
            out[(backend, model)] = family
    return out


def family_map_findings(config: dict, mapping: dict) -> list[str]:
    """Compara el mapa derivado del registro con `MODEL_FAMILY_MAP`.

    Before: `config` es el registro y `mapping` el mapa productivo importado.
    During: aplica solo los tres deltas cerrados del contrato y exige que un
        endpoint incompleto tenga un par explícitamente permitido.
    After: devuelve hallazgos deterministas; una lista vacía significa
        equivalencia exacta según esos deltas.

    Límite motivado: `REGISTRY_V2_ONLY_PAIRS` es una excepción declarada sin
        comprobación inversa porque esos pares no tienen entrada exacta en el mapa.
    """
    derived = derived_family_map(config)
    registry = config.get("ensemble_registry", {})
    keys = registry.get("backend_keys") if isinstance(registry, dict) else None
    if not isinstance(keys, dict) or not keys:
        # Si el registro no es utilizable, el eje estructural lo reporta y el
        # eje del mapa se abstiene: no fabrica 81 hallazgos solo-mapa.
        return []
    key_by_pair = {
        (ent.get("backend"), ent.get("model")): key
        for key, ent in keys.items()
        if isinstance(ent, dict)
        and all(field in ent for field in ("lab", "family", "tier", "generation"))
        and all(
            value is None or isinstance(value, str)
            for value in (ent.get("backend"), ent.get("model"))
        )
    }
    findings = [
        f"{key_by_pair.get(pair, pair)}: {pair}: registro={fam!r} mapa={mapping.get(pair)!r}"
        for pair, fam in sorted(derived.items(), key=str)
        if mapping.get(pair) != fam and pair not in REGISTRY_V2_ONLY_PAIRS
    ]
    for key, ent in keys.items():
        if not isinstance(ent, dict):
            continue
        pair = (ent.get("backend"), ent.get("model"))
        pair_hashable = all(value is None or isinstance(value, str) for value in pair)
        missing = [
            field
            for field in ("lab", "family", "tier", "generation")
            if field not in ent
        ]
        if missing and not (pair_hashable and pair in REGISTRY_UNCLASSIFIED_PAIRS):
            findings.append(
                f"{key}: clasificación incompleta ({missing}) para par {pair}; "
                "no está declarado en REGISTRY_UNCLASSIFIED_PAIRS"
            )
    map_only = set(mapping) - set(derived)
    expected = HISTORIC_MAP_ONLY | REGISTRY_UNCLASSIFIED_PAIRS
    findings += [
        f"solo-mapa no declarado: {p}" for p in sorted(map_only - expected, key=str)
    ]
    findings += [
        f"delta declarado ya no existe en el mapa: {p}"
        for p in sorted(expected - map_only, key=str)
    ]
    return findings


def _model_family_map() -> dict | None:
    """Importa perezosamente el mapa sin dejar estado global mutado.

    Before: `MOTOR_ROOT` apunta a la raíz del motor y el proceso puede tener
        `.agent` en `sys.path`.
    During: guarda `sys.path`; mientras dura el import coloca temporalmente
        `MOTOR_ROOT`, `MOTOR_ROOT/"scripts"` y `MOTOR_ROOT/".agent"` al frente,
        en ese orden, para que `ensemble_dispatch` y `runtime` resuelvan el
        árbol del MOTOR y nunca `.agent/runtime`; importa el mapa y restaura
        la lista original en `finally`, sin mutar `sys.modules`.
    After: devuelve `MODEL_FAMILY_MAP` o `None` si el módulo no es importable;
        no cambia `sys.path` ni `sys.modules` del proceso llamador.
    """
    original_path = list(sys.path)
    try:
        for candidate in (MOTOR_ROOT, MOTOR_ROOT / "scripts", MOTOR_ROOT / ".agent"):
            if str(candidate) not in sys.path:
                sys.path.append(str(candidate))
        # The host may already expose `.agent` before these appended paths.
        preferred = [
            str(MOTOR_ROOT),
            str(MOTOR_ROOT / "scripts"),
            str(MOTOR_ROOT / ".agent"),
        ]
        sys.path[:] = preferred + [
            entry for entry in sys.path if entry not in preferred
        ]
        from ensemble_dispatch import MODEL_FAMILY_MAP
    except (ImportError, AttributeError):
        return None
    finally:
        sys.path[:] = original_path
    return MODEL_FAMILY_MAP


def tier_by_rule(model: object) -> str:
    """Tier que dicta la regla mecanica para un id de modelo (v1).

    Before: `model` es el id del registro (cadena) o None (backend sin modelo).
    During: parte el id en tokens alfanumericos (`minimax` y `gemini` NO son el
        token `mini`; `north-mini-code` si) y busca un marcador de pequeno/rapido.
    After: `flash` si algun token es marcador; `full` en otro caso (incluido None).
    """
    if not isinstance(model, str):
        return "full"
    tokens = set(re.split(r"[^a-z0-9]+", model.lower()))
    return "flash" if tokens & TIER_FLASH_MARKERS else "full"


def _lint_block(block: object) -> tuple[dict | None, list[str]]:
    """Valida el bloque `classification`; devuelve (bloque util, errores)."""
    if not isinstance(block, dict):
        return None, ["ensemble_registry.classification ausente o no es un objeto"]
    version = block.get("schema_version")
    if not isinstance(version, str) or version not in FROZEN:
        return None, [
            f"classification.schema_version {version!r} desconocida; "
            f"versiones congeladas: {sorted(FROZEN)}"
        ]
    frozen = FROZEN[version]
    errors: list[str] = []
    if block.get("required_fields") != list(frozen["required_fields"]):
        errors.append(
            f"classification.required_fields {block.get('required_fields')!r} "
            f"difiere del esquema congelado v{version} "
            f"{list(frozen['required_fields'])}: un cambio incompatible exige "
            "subir schema_version"
        )
    if block.get("tiers") != list(frozen["tiers"]):
        errors.append(
            f"classification.tiers {block.get('tiers')!r} difiere del esquema "
            f"congelado v{version} {list(frozen['tiers'])}"
        )
    labs = block.get("labs")
    if (
        not isinstance(labs, list)
        or any(not isinstance(x, str) or not x.strip() for x in labs)
        or len(set(labs)) != len(labs)
    ):
        errors.append("classification.labs debe ser una lista de cadenas unicas")
    else:
        lost = sorted(set(frozen["labs_floor"]) - set(labs))
        if lost:
            errors.append(
                f"classification.labs perdio laboratorios del suelo v{version}: {lost}"
            )
    status_rule = block.get("required_for_status")
    if not isinstance(status_rule, list) or "active" not in status_rule:
        errors.append("classification.required_for_status debe incluir 'active'")
    return block, errors


def _lint_usage_table(registry: dict) -> list[str]:
    """Valida la tabla plana de techos consumida por T1.

    Before: `registry` es el bloque `ensemble_registry` del registro v2.
    During: comprueba que cada nivel tenga un techo numerico, finito y no negativo.
    After: devuelve hallazgos explicables sin modificar el registro.

    Nota WOT-2026-221b (registrada y aceptada por CO-160): la ficha describe
    esta tabla "indexada por tipo de uso y FASE"; la dimension "fase" NO
    resuelve como dimension de uso en DISENO_NIVELES_MODELO_20261115.md (las
    unicas apariciones de "FASE" alli son fases del ciclo de cuentas B y C, no
    una dimension de la tabla de techos) ni en el consumidor ya integrado
    `scripts/flight/flight_stall_check.py::_nan_agents_registry`, que exige un
    dict plano {nivel: techo}. Se implementa el dict plano por nivel (unico
    compatible con T1 sin tocarlo) y la "fase" queda NO VERIFICADA hasta
    decision posterior.
    """
    import math

    table = registry.get("uso_maximo_por_tipo")
    if not isinstance(table, dict):
        return ["ensemble_registry.uso_maximo_por_tipo ausente o no es un objeto"]
    errors: list[str] = []
    for level in LEVELS:
        value = table.get(level)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            errors.append(f"uso_maximo_por_tipo.{level} debe ser un numero finito >= 0")
    return errors


def _lint_endpoint(key: str, ent: dict, block: dict) -> list[str]:  # noqa: C901
    """Valida los campos de UN endpoint contra el bloque; mensajes por campo."""
    status = ent.get("status")
    must = status in block["required_for_status"]
    present = [field for field in block["required_fields"] if field in ent]
    legacy_partial = block.get("schema_version") == "1" and not must and bool(present)
    required = block["required_fields"] if must or legacy_partial else ()
    errors: list[str] = []
    for field in ("backend", "model"):
        value = ent.get(field)
        if value is not None and not isinstance(value, str):
            errors.append(f"{key}: campo '{field}' debe ser una cadena")
    for field in required:
        if field not in ent:
            why = f"status={status}" if must else "clasificacion parcial"
            errors.append(f"{key}: campo '{field}' ausente ({why})")
    labs = block["labs"] if isinstance(block.get("labs"), list) else []
    lab = ent.get("lab")
    if "lab" in ent and lab not in labs:
        errors.append(
            f"{key}: campo 'lab' = {lab!r} fuera de la tabla cerrada classification.labs"
        )
    family = ent.get("family")
    if "family" in ent and not (isinstance(family, str) and _FAMILY_RE.match(family)):
        errors.append(
            f"{key}: campo 'family' = {family!r} debe ser una palabra en minusculas"
        )
    if "tier" in ent and ent.get("tier") not in block["tiers"]:
        errors.append(
            f"{key}: campo 'tier' = {ent.get('tier')!r} fuera de {block['tiers']}"
        )
    gen = ent.get("generation")
    if "generation" in ent and (
        isinstance(gen, bool) or not isinstance(gen, int) or gen < 1
    ):
        errors.append(f"{key}: campo 'generation' = {gen!r} debe ser un entero >= 1")
    if "variant" in ent and not (
        isinstance(ent["variant"], str) and ent["variant"].strip()
    ):
        errors.append(f"{key}: campo 'variant' debe ser una cadena no vacia")
    if block.get("schema_version") == "2" and must:
        if ent.get("nivel") not in LEVELS:
            errors.append(f"{key}: campo 'nivel' fuera de {list(LEVELS)}")
        levels = ent.get("niveles", [ent.get("nivel")])
        levels = levels if isinstance(levels, list) else []
        if not levels or any(level not in LEVELS for level in levels):
            errors.append(
                f"{key}: campo 'niveles' debe ser una lista de niveles validos"
            )
        if ent.get("nivel_max") not in LEVELS or ent.get("nivel_max") not in levels:
            errors.append(f"{key}: campo 'nivel_max' no pertenece a 'niveles'")
        if ent.get("esfuerzo") not in EFFORTS:
            errors.append(f"{key}: campo 'esfuerzo' fuera de {list(EFFORTS)}")
        if ent.get("acceso") not in ACCESS:
            errors.append(f"{key}: campo 'acceso' fuera de {list(ACCESS)}")
        if ent.get("presupuesto") not in BUDGETS:
            errors.append(f"{key}: campo 'presupuesto' fuera del enum v2")
        limit = ent.get("limite")
        import math

        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or not math.isfinite(limit)
            or limit < 0
        ):
            errors.append(f"{key}: campo 'limite' debe ser null o numero finito >= 0")
        usage = ent.get("uso_maximo")
        if not isinstance(usage, str) or usage not in LEVELS:
            errors.append(f"{key}: campo 'uso_maximo' debe referenciar un nivel valido")
        decision = ent.get("nivel_decidido_por")
        if not isinstance(decision, str) or not decision.strip():
            errors.append(
                f"{key}: campo 'nivel_decidido_por' debe documentar la decision"
            )
    return errors


def lint_registry(config: dict) -> list[str]:
    """Lista los hallazgos de clasificacion del registro; vacia = coherente.

    Before: `config` es el dict de un agents.json; se espera
        `ensemble_registry.backend_keys` (dict BAxx -> entrada) y el bloque
        `ensemble_registry.classification`.
    During: valida el bloque contra `FROZEN`, cada endpoint contra el bloque
        (obligatoria si su status esta en `required_for_status`; un endpoint
        no obligatorio con clasificacion parcial tambien falla), que los
        endpoints con el mismo par (backend, model) compartan clasificacion y
        que una `family` pertenezca a un solo `lab`. Solo lee.
    After: devuelve mensajes que nombran endpoint y campo; no lanza por datos
        mal formados (los reporta como hallazgo).
    """
    registry = config.get("ensemble_registry") if isinstance(config, dict) else None
    if not isinstance(registry, dict) or not isinstance(
        registry.get("backend_keys"), dict
    ):
        return ["ensemble_registry.backend_keys ausente o no es un objeto"]
    block, errors = _lint_block(registry.get("classification"))
    if block is None:
        return errors
    frozen = FROZEN[block["schema_version"]]
    if block["schema_version"] == "2":
        errors.extend(_lint_usage_table(registry))
    labs = block.get("labs")
    status_rule = block.get("required_for_status")
    # Un bloque mal formado ya dio su hallazgo: los endpoints se miden contra el
    # esquema congelado (no contra lo que el bloque dice) para no fabricar ruido.
    effective = {
        "required_fields": list(frozen["required_fields"]),
        "tiers": list(frozen["tiers"]),
        "labs": labs if isinstance(labs, list) else [],
        "required_for_status": status_rule
        if isinstance(status_rule, list)
        else ["active"],
    }
    effective["schema_version"] = block["schema_version"]
    errors = errors + _lint_endpoints(registry, effective)
    keys = registry["backend_keys"]
    errors += _lint_backend_references(config, keys)
    errors += _lint_panel_candidates(config, keys)
    return errors


def _lint_backend_references(config: dict, keys: dict) -> list[str]:  # noqa: C901
    """l-02: toda clave activa y todo perfil que la usa declaran un backend conocido.

    Before: `keys` es `ensemble_registry.backend_keys` ya validado como objeto.
    During: si `config['backends']` no es un objeto, no hay universo contra el
        que comprobar y la funcion no publica hallazgos (fixtures sinteticas
        que no declaran `backends` quedan fuera de este eje, igual que otros
        bloques opcionales de este modulo). Si lo es, por cada clave `active`
        exige que su `backend` este en `backends`; por cada perfil de
        `ensemble_profiles` cuyo `backend_key` referencia una clave `active`,
        exige que el `backend` propio del perfil tambien lo este (una clave
        sin `status` no cuenta como activa, igual que l-01/l-04).
    After: hallazgos que nombran la clave o el perfil; lista vacia = conforme.
    """
    declared = config.get("backends") if isinstance(config, dict) else None
    if not isinstance(declared, dict):
        return []
    errors: list[str] = []
    for key, ent in keys.items():
        if not isinstance(ent, dict) or ent.get("status") != "active":
            continue
        backend = ent.get("backend")
        if not isinstance(backend, str):
            continue
        elif backend not in declared:
            errors.append(f"{key}: backend {backend!r} no esta declarado en 'backends'")
    profiles = config.get("ensemble_profiles")
    profiles = profiles if isinstance(profiles, dict) else {}
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        profile_key = profile.get("backend_key")
        ent = keys.get(profile_key) if isinstance(profile_key, str) else None
        if not isinstance(ent, dict) or ent.get("status") != "active":
            continue
        backend = profile.get("backend")
        if not isinstance(backend, str):
            if backend is not None:
                errors.append(f"{name}: campo 'backend' debe ser una cadena")
        elif backend not in declared:
            errors.append(
                f"{name}: perfil usa clave activa {profile_key!r} pero su backend "
                f"{backend!r} no esta declarado en 'backends'"
            )
    return errors


def _lint_panel_candidates(config: dict, keys: dict) -> list[str]:  # noqa: C901
    """l-04: ningun candidato de `asignaciones` referencia una clave no activa.

    Before: `keys` es `ensemble_registry.backend_keys` ya validado como objeto.
    During: si `config['asignaciones']` no es un objeto, no hay panel que
        medir y la funcion no publica hallazgos. Si lo es, por cada candidato
        con `backend_key` o (t3_session con) `registro_backend_key`, exige que
        la clave referenciada este `active` (ausente o no objeto == no activa,
        igual que l-01). Un candidato sin clave de registro (invocacion legacy
        por nombre) no se ve afectado.
    After: hallazgos que nombran el puesto y la clave; lista vacia = conforme.
    """
    asignaciones = config.get("asignaciones") if isinstance(config, dict) else None
    if not isinstance(asignaciones, dict):
        return []
    errors: list[str] = []
    for puesto, data in asignaciones.items():
        if not isinstance(data, dict):
            continue
        candidatos = data.get("candidatos")
        if not isinstance(candidatos, list):
            continue
        for candidate in candidatos:
            if not isinstance(candidate, dict):
                continue
            key = candidate.get("backend_key")
            if key is None and candidate.get("tipo") == "t3_session":
                key = candidate.get("registro_backend_key")
            if key is None:
                continue
            if not isinstance(key, str):
                errors.append(
                    f"asignaciones.{puesto}: campo 'backend_key' = {key!r} "
                    "debe ser una cadena"
                )
                continue
            ent = keys.get(key)
            status = ent.get("status") if isinstance(ent, dict) else None
            if status != "active":
                errors.append(
                    f"asignaciones.{puesto}: candidato referencia clave {key!r} "
                    f"no activa (status={status!r})"
                )
    return errors


def _lint_endpoints(registry: dict, block: dict) -> list[str]:
    errors: list[str] = []
    by_pair: dict[tuple, tuple[str, dict]] = {}
    lab_of_family: dict[str, tuple[str, str]] = {}
    for key, ent in registry["backend_keys"].items():
        if not isinstance(ent, dict):
            errors.append(f"{key}: la entrada del registro no es un objeto")
            continue
        errors.extend(_lint_endpoint(key, ent, block))
        if ent.get("status") in block["required_for_status"] and not all(
            f in ent for f in block["required_fields"]
        ):
            continue
        signature_fields = {
            field for field in (*block["required_fields"], "variant") if field in ent
        }
        sig = {field: ent.get(field) for field in signature_fields}
        backend, model = ent.get("backend"), ent.get("model")
        pair = (backend, model)
        if all(value is None or isinstance(value, str) for value in pair):
            previous = by_pair.get(pair)
            if previous is not None:
                previous_sig = previous[1]
                common = set(previous_sig) & set(sig)
                if any(previous_sig[field] != sig[field] for field in common):
                    errors.append(
                        f"{key}: clasificacion distinta de {previous[0]} para el "
                        f"mismo par (backend, model) = {pair}"
                    )
            by_pair.setdefault(pair, (key, sig))
        fam, lab = ent.get("family"), ent.get("lab")
        if isinstance(fam, str) and isinstance(lab, str):
            if fam in lab_of_family and lab_of_family[fam][0] != lab:
                errors.append(
                    f"{key}: la family {fam!r} ya pertenece a lab "
                    f"{lab_of_family[fam][0]!r} ({lab_of_family[fam][1]}), no a {lab!r}"
                )
            lab_of_family.setdefault(fam, (lab, key))
    return errors


_AGENTS_JSON_SUFFIX = Path(".agent") / "config" / "agents.json"


def _git_root_for_agents_json(path: Path) -> Path | None:
    """Raiz con `.git` SOLO si `path` es literalmente un `.agent/config/agents.json`.

    Before: `path` es el fichero que el llamador quiere verificar.
    During: exige que `path` termine exactamente en `.agent/config/agents.json`
        (la forma que este lint declara que mira, segun su propio docstring:
        "solo mira el agents.json del MOTOR") y que la raiz tres niveles
        arriba tenga su PROPIO `.git`. Un `tmp_path` de pytest que ESTE
        anidado dentro del arbol del motor (este repo redirige `tmp_path` a
        `tests/sandbox/test_runtime/...`) no cuenta: ese directorio no tiene
        `.git` propio, solo el repo real lo tiene varios niveles mas arriba, y
        comparar esa ruta efimera contra el HEAD del motor real dio un falso
        "borrado" (medido: WOT-2026-088l, el agents.json sintetico de un test
        "existe en disco, pero no en HEAD").
    After: la raiz del repo si el patron encaja; `None` si no (el eje
        append-only se omite entonces, igual que una fixture sin `.git`).
    """
    resolved = path.resolve()
    if len(resolved.parents) < 3:
        return None
    candidate_root = resolved.parents[2]
    if resolved != candidate_root / _AGENTS_JSON_SUFFIX:
        return None
    if not (candidate_root / ".git").exists():
        return None
    return candidate_root


def _read_head_backend_keys(
    git_root: Path, rel_path: str
) -> tuple[dict | None, str | None]:
    """`backend_keys` tal como los tenia HEAD (l-03), sin mutar nada.

    Before: `git_root` tiene un `.git`; `rel_path` es la ruta del agents.json
        relativa a `git_root`.
    During: ejecuta `git show HEAD:<rel_path>` y parsea su JSON.
    After: `(backend_keys de HEAD, None)` si todo fue legible; `(None, motivo)`
        si git fallo, el JSON es invalido o HEAD no declara ese bloque -- nunca
        lanza (el llamador decide si eso es "no verificable").
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "show", f"HEAD:{rel_path}"],  # noqa: S607
            cwd=git_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except OSError as exc:
        return None, f"git no ejecutable: {exc}"
    if result.returncode != 0:
        detail = result.stderr.strip() or f"rc={result.returncode}"
        return None, f"git show HEAD:{rel_path} fallo: {detail}"
    try:
        head_config = json.loads(result.stdout)
    except ValueError as exc:
        return None, f"HEAD:{rel_path} no es JSON valido: {exc}"
    head_keys = (head_config.get("ensemble_registry") or {}).get("backend_keys")
    if not isinstance(head_keys, dict):
        return None, f"HEAD:{rel_path} sin ensemble_registry.backend_keys"
    return head_keys, None


def _lint_append_only(current_keys: dict, head_keys: dict) -> list[str]:
    """l-03: una clave presente en HEAD no se borra ni cambia backend/modelo.

    Before: `current_keys` es la copia de trabajo de `backend_keys`; `head_keys`
        es la misma seccion leida de HEAD.
    During: por cada clave de HEAD, exige que siga presente en `current_keys`
        y que `backend`/`model` no hayan cambiado sin clave nueva; `status` SI
        puede cambiar (esa es la baja legitima, l-01) y no se comprueba aqui.
    After: hallazgos que nombran la clave; lista vacia = append-only conforme.
    """
    errors: list[str] = []
    for key, head_ent in head_keys.items():
        if not isinstance(head_ent, dict):
            continue
        current_ent = current_keys.get(key)
        if current_ent is None:
            errors.append(f"{key}: clave presente en HEAD fue borrada (append-only)")
            continue
        if not isinstance(current_ent, dict):
            errors.append(f"{key}: clave presente en HEAD ya no es un objeto")
            continue
        errors.extend(
            f"{key}: campo '{field}' cambio de {head_ent.get(field)!r} a "
            f"{current_ent.get(field)!r} sin clave nueva (append-only)"
            for field in ("backend", "model")
            if field in head_ent and current_ent.get(field) != head_ent.get(field)
        )
    return errors


def _load_config(path: Path) -> tuple[dict | None, str | None]:
    """Lee y parsea una configuración exactamente una vez.

    Before: `path` apunta a un JSON.
    During: ejecuta una única llamada a `read_text` y parsea su contenido.
    After: devuelve `(config, None)` o `(None, motivo)` sin lanzar.
    """
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{path}: {exc}"
    if not isinstance(config, dict):
        return None, f"{path}: la raiz JSON no es un objeto"
    return config, None


def _evaluate(path: Path) -> tuple[dict | None, list[str]]:
    """Evalúa una configuración cargada y sus ejes de producción.

    Before: `path` es el fichero a evaluar.
    During: comparte carga, lint estructural, append-only y equivalencia del
        mapa; esta última solo se cablea para `DEFAULT_CONFIG` resuelto.
    After: devuelve la configuración y todos los hallazgos, sin releerla.
    """
    config, reason = _load_config(path)
    if config is None:
        return None, [f"no verificable: {reason}"]
    registry = config.get("ensemble_registry")
    keys = registry.get("backend_keys") if isinstance(registry, dict) else None
    if not isinstance(keys, dict) or not keys:
        return None, ["no verificable: ensemble_registry.backend_keys vacio o ausente"]
    errors = lint_registry(config)
    root = _git_root_for_agents_json(path)
    if root is not None:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        head_keys, reason = _read_head_backend_keys(root, rel)
        if head_keys is None:
            errors.append(f"no verificable: {reason}")
        else:
            errors.extend(_lint_append_only(keys, head_keys))
    if path.resolve() == DEFAULT_CONFIG.resolve():
        mapping = _model_family_map()
        if mapping is None:
            errors.append(
                "no verificable: MODEL_FAMILY_MAP no importable desde ensemble_dispatch"
            )
        else:
            errors.extend(family_map_findings(config, mapping))
    return config, errors


def lint_config_file(path: Path) -> list[str]:
    """Lee un agents.json y devuelve los hallazgos de todos los ejes.

    Before: `path` apunta al agents.json a revisar (normalmente el del motor).
    During: lee y parsea el JSON (solo lectura); si `path` es literalmente un
        `.agent/config/agents.json` con `.git` propio tres niveles arriba,
        compara `backend_keys` contra HEAD (l-03, append-only). Sin ese patron
        exacto, el eje se omite (fixtures sinteticas, o un `tmp_path` anidado
        dentro de OTRO repo). Con el patron pero HEAD no legible, publica "no
        verificable" en vez de OK (M1: un rc fallido no es "no hallazgos").
    Nota: si `path.resolve() == DEFAULT_CONFIG.resolve()`, cablea la
        equivalencia registro-mapa productiva para que el hook always_run la
        ejecute. El doble acceso del hook (load_agents_config abre el fichero y
        este lint lo lee una vez) queda fuera de este ticket: arreglarlo exige
        `scripts/validate_agent_config.py` y `.agent/agents_config.py`.
    After: lista de hallazgos; un fichero ilegible o un registro sin endpoints se
        devuelve como hallazgo (nunca como lista vacia: no hay OK vacuo).
    """
    return _evaluate(path)[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    config, errors = _evaluate(args.config)
    if config is None:
        reason = errors[0].removeprefix("no verificable: ")
        print(f"[classification] NO VERIFICABLE: {reason}")
        return 2
    if any(error.startswith("no verificable:") for error in errors):
        for error in errors:
            reason = error.removeprefix("no verificable: ")
            print(f"[classification] NO VERIFICABLE: {reason}")
        return 2
    if errors:
        print("[classification] FAIL:")
        for err in errors:
            print(f"  - {err}")
        return 1
    keys = config["ensemble_registry"]["backend_keys"]
    active = sum(
        1 for e in keys.values() if isinstance(e, dict) and e.get("status") == "active"
    )
    print(f"[classification] OK: {len(keys)} endpoints revisados ({active} active)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
