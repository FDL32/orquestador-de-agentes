#!/usr/bin/env python3
"""Healthcheck read-only del registro activo de perfiles ensemble.

Before: recibe la configuracion validada del motor y sondas inyectables en
        tests, sin asumir un destino-rol ni un fichero de scorecard.
During: cruza `selectable_profiles` con `ensemble_registry.backend_keys`, pide
        un catalogo por proveedor y ejecuta un POST minimo solo para modelos
        presentes en ese catalogo.
After: devuelve un informe determinista y un codigo de gate sin escribir
       scorecard, `backend_status` ni cuarentena por defecto.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any


if __package__ in {None, ""}:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    _MOTOR_ROOT = _SCRIPT_DIR.parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    if str(_MOTOR_ROOT) not in sys.path:
        sys.path.insert(0, str(_MOTOR_ROOT))

import ensemble_dispatch as _dispatch


DEFAULT_TIMEOUT = 15
_MISSING = object()


class HealthConfigError(ValueError):
    """Indica que el registro no tiene una forma utilizable.

    Before: se recibe una config ausente, truncada o con secciones de registro
        incompatibles con el contrato del healthcheck.
    During: se propaga hasta el CLI sin iniciar sondas ni escribir artefactos.
    After: el caller puede convertir el error en rc 2 de entrada invalida.
    """


def load_motor_config() -> dict[str, Any]:
    """Carga el `agents.json` del repo_motor.

    Before: el modulo `ensemble_dispatch` esta disponible desde el script.
    During: delega la resolucion motor-explicita al loader existente.
    After: devuelve la config validada o propaga su error de lectura.
    """
    return _dispatch.load_motor_config()


def _default_transport():
    """Devuelve el transporte API productivo para el POST minimo.

    Before: el healthcheck necesita una funcion con la firma de `_transport_api`.
    During: devuelve la implementacion existente, sin envolverla ni duplicarla.
    After: el caller puede sustituirla por un stub hermetico.
    """
    return _dispatch._transport_api


def _validate_config(config: dict[str, Any]) -> tuple[dict, dict]:
    """Valida las secciones que el healthcheck necesita leer.

    Before: `config` puede venir del loader o de un fixture unitario.
    During: comprueba tipos estructurales antes de llamar a helpers de seleccion.
    After: devuelve claves de registro y backends como mapas.
    """
    if not isinstance(config, dict):
        raise HealthConfigError("la configuracion no es un objeto JSON")
    profiles = config.get("ensemble_profiles")
    registry = config.get("ensemble_registry")
    backends = config.get("backends")
    if not isinstance(profiles, dict):
        raise HealthConfigError("ensemble_profiles no es un objeto")
    if not isinstance(registry, dict):
        raise HealthConfigError("ensemble_registry no es un objeto")
    backend_keys = registry.get("backend_keys")
    if not isinstance(backend_keys, dict):
        raise HealthConfigError("ensemble_registry.backend_keys no es un objeto")
    if not isinstance(backends, dict):
        raise HealthConfigError("backends no es un objeto")
    return backend_keys, backends


def _active_registry_key(profile: dict, backend_keys: dict) -> str | None:
    """Devuelve la clave activa del registro o `None` si no lo esta.

    Before: `profile` y `backend_keys` ya pasaron la validacion estructural.
    During: exige una clave string cuyo registro declare exactamente `active`.
    After: retorna la clave apta para sondeo o `None` para clasificar saltado.
    """
    key = profile.get("backend_key")
    entry = backend_keys.get(key) if isinstance(key, str) else None
    if isinstance(entry, dict) and entry.get("status") == "active":
        return key
    return None


def _probe_fields(profile: dict, backends: dict) -> tuple[str, str] | None:
    """Resuelve backend y modelo requeridos por una sonda API.

    Before: `profile` pertenece al universo seleccionable y su clave esta activa.
    During: exige los cuatro campos de sonda y un backend declarado en config.
    After: devuelve `(backend, model)` o `None` para el motivo `no_resoluble`.
    """
    backend = profile.get("backend")
    model = profile.get("model")
    api_base_url = profile.get("api_base_url")
    api_key_env = profile.get("api_key_env")
    if not all(
        isinstance(value, str) and value
        for value in (
            backend,
            model,
            api_base_url,
            api_key_env,
        )
    ):
        return None
    if not isinstance(backends.get(backend), dict):
        return None
    return backend, model


def _error_evidence(exc: Exception, *, prefix: str = "") -> dict[str, Any]:
    """Convierte un fallo de sonda en evidencia JSON sin guardar objetos vivos.

    Before: `exc` puede ser `TransportError`, auth, timeout o un stub de test.
    During: conserva solo tipo, mensaje saneado y status HTTP si existe.
    After: devuelve un mapa serializable apto para el informe.
    """
    detail = f"{prefix}{type(exc).__name__}: {exc}"
    body = getattr(exc, "body", None)
    if body:
        detail = f"{detail}; body={body}"
    evidence: dict[str, Any] = {"detail": detail[:500]}
    status = getattr(exc, "status", getattr(exc, "code", None))
    if isinstance(status, int):
        evidence["status"] = status
    return evidence


def _is_retired(exc: Exception) -> bool:
    """Reconoce HTTP 410 o el marcador textual de fin de vida.

    Before: se recibe la excepcion de chat-completions, no una respuesta de
        catalogo `/v1/models`.
    During: combina status/code y cuerpo saneado de la excepcion.
    After: retorna `True` solo para la regla propia de retirado del ticket.
    """
    status = getattr(exc, "status", getattr(exc, "code", None))
    text = f"{exc} {getattr(exc, 'body', '')}".lower()
    return status == 410 or "end of life" in text


def _is_model_unavailable(exc: Exception, failure_class: str) -> bool:
    """Reconoce la familia de modelo no disponible en chat-completions.

    Before: `failure_class` proviene de `_classify_transport_failure`.
    During: acepta su clase canónica y los marcadores medidos del HTTP 400.
    After: retorna si el perfil debe ir a `no_disponible`, nunca por status 400
        aislado.
    """
    if failure_class == _dispatch._FAILURE_CLASS_MODEL_UNAVAILABLE:
        return True
    status = getattr(exc, "status", getattr(exc, "code", None))
    text = f"{exc} {getattr(exc, 'body', '')}".lower()
    markers = ("model_unavailable", "model unavailable", "currently unavailable")
    return status == 400 and any(marker in text for marker in markers)


def _result_row(name: str, *, classification: str, evidence: dict[str, Any]) -> dict:
    """Construye una entrada de `muertos` con el schema público minimo.

    Before: `name`, `classification` y evidencia ya fueron decididos.
    During: materializa claves estables y serializables.
    After: devuelve una fila que pertenece exclusivamente a `muertos`.
    """
    return {
        "profile": name,
        "clasificacion": classification,
        "evidencia": evidence,
    }


def _select_profiles(
    config: dict[str, Any],
) -> tuple[dict[str, dict], list[str], list[dict[str, str]], dict]:
    """Separa el universo en sondeables y saltados.

    Before: `config` contiene las secciones ya validadas por `_validate_config`.
    During: usa exclusivamente `selectable_profiles` y aplica canal, clave
        activa y resolubilidad en ese orden.
    After: devuelve perfiles seleccionables, nombres inspeccionables, skips y
        backends declarados.
    """
    backend_keys, backends = _validate_config(config)
    try:
        selectable = _dispatch.selectable_profiles(config)
    except (AttributeError, TypeError) as exc:
        raise HealthConfigError(f"ensemble_profiles invalido: {exc}") from exc
    if not isinstance(selectable, dict):
        raise HealthConfigError("selectable_profiles no devolvio un objeto")
    saltados: list[dict[str, str]] = []
    inspectable_names: list[str] = []
    for name, profile in selectable.items():
        if not isinstance(profile, dict):
            raise HealthConfigError(f"perfil invalido: {name}")
        if profile.get("channel") != "api":
            saltados.append({"profile": name, "motivo": "canal_no_api"})
        elif _active_registry_key(profile, backend_keys) is None:
            saltados.append({"profile": name, "motivo": "backend_key_no_activo"})
        elif _probe_fields(profile, backends) is None:
            saltados.append({"profile": name, "motivo": "no_resoluble"})
        else:
            inspectable_names.append(name)
    return selectable, inspectable_names, saltados, backends


def _probe_profile(
    name: str,
    profile: dict,
    catalog: set[str] | list[str] | tuple[str, ...] | None,
    *,
    backends: dict,
    transport: Callable,
    timeout: int,
    catalog_evidence: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Sondea un perfil cuyo catálogo ya fue obtenido.

    Before: `profile` es resoluble, `catalog` pertenece a su proveedor y el
        transporte tiene firma compatible con `_transport_api`.
    During: evita el POST si el modelo falta y clasifica excepciones de API.
    After: devuelve `(True, fila_vivo)` o `(False, fila_muerto)`.
    """
    backend = profile["backend"]
    model = profile["model"]
    if catalog is None or not catalog:
        return False, _result_row(
            name,
            classification="error",
            evidence=catalog_evidence
            or {"detail": f"/v1/models no verificable para proveedor '{backend}'"},
        )
    if model not in catalog:
        return False, _result_row(
            name,
            classification="no_disponible",
            evidence={
                "detail": (
                    f"modelo '{model}' ausente de /v1/models del proveedor '{backend}'"
                )
            },
        )
    backend_cfg = {**backends[backend], "max_tokens": 1}
    messages = [{"role": "user", "content": "Reply with exactly: ok"}]
    try:
        reply = transport(profile, backend_cfg, messages, timeout)
        if not isinstance(reply, str) or not reply.strip():
            raise RuntimeError("respuesta chat-completions vacia o invalida")
    except Exception as exc:
        failure_class = _dispatch._classify_transport_failure(exc)
        if _is_retired(exc):
            classification = "retirado"
        elif _is_model_unavailable(exc, failure_class):
            classification = "no_disponible"
        else:
            classification = "error"
        return False, _result_row(
            name,
            classification=classification,
            evidence=_error_evidence(exc),
        )
    return True, {
        "profile": name,
        "evidencia": {"detail": "chat-completions respondio"},
    }


def run_healthcheck(
    config: dict[str, Any],
    *,
    models_fetcher: Callable | None = None,
    transport: Callable | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Sondea el universo seleccionable y devuelve el informe sin escribir.

    Before: `config` contiene perfiles, registro y backends; los hooks opcionales
        tienen las firmas de `_fetch_models_for_group` y `_transport_api`.
    During: excluye canales no API/no activos/no resolubles, deduplica `/models`,
        evita POST para modelos ausentes y clasifica cada perfil una sola vez.
    After: devuelve `denominador`, `inspeccionados`, `vivos`, `muertos` y
        `saltados`, sin tocar archivos del motor ni del destino.
    """
    selectable, inspectable_names, saltados, backends = _select_profiles(config)

    groups = _dispatch._group_by_backend(inspectable_names, selectable)
    if models_fetcher is None:
        models_fetcher = _dispatch._fetch_models_for_group
    catalog_evidence: dict[str, dict[str, Any]] = {}

    def fetch_catalog(names, *, config, timeout):
        """Captura evidencia de fallo y conserva el contrato del helper.

        Before: recibe un grupo de perfiles y la config del helper de catálogo.
        During: delega la llamada y guarda el fallo saneado por proveedor.
        After: retorna el catálogo o relanza la excepción para que el helper
            compartido degrade ese proveedor a `None`.
        """
        backend = config["ensemble_profiles"][names[0]]["backend"]
        try:
            return models_fetcher(names, config=config, timeout=timeout)
        except Exception as exc:
            catalog_evidence[backend] = _error_evidence(exc, prefix="/v1/models: ")
            raise

    models_by_backend = _dispatch._fetch_models_by_backend(
        groups,
        config=config,
        timeout=timeout,
        models_fetcher=fetch_catalog,
    )
    probe_transport = transport or _default_transport()
    vivos: list[dict[str, Any]] = []
    muertos: list[dict[str, Any]] = []
    for name in inspectable_names:
        profile = selectable[name]
        catalog = models_by_backend.get(profile["backend"], _MISSING)
        alive, row = _probe_profile(
            name,
            profile,
            None if catalog is _MISSING else catalog,
            backends=backends,
            transport=probe_transport,
            timeout=timeout,
            catalog_evidence=catalog_evidence.get(profile["backend"]),
        )
        (vivos if alive else muertos).append(row)

    return {
        "denominador": len(selectable),
        "inspeccionados": len(inspectable_names),
        "vivos": vivos,
        "muertos": muertos,
        "saltados": saltados,
    }


def _exit_code(report: dict[str, Any]) -> int:
    """Calcula el rc de gate desde las clasificaciones del informe.

    Before: `report` es un resultado producido por `run_healthcheck`.
    During: busca exclusivamente `retirado` y `no_disponible`.
    After: devuelve 1 si hay un muerto accionable y 0 en cualquier otro caso.
    """
    if any(
        row.get("clasificacion") in {"retirado", "no_disponible"}
        for row in report["muertos"]
    ):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Ejecuta el CLI, imprime JSON y escribe solo `--output` si se solicita.

    Before: `argv` contiene opcionalmente la ruta de salida.
    During: carga el registro, ejecuta el healthcheck y serializa una vez.
    After: devuelve rc 0/1 de salud, o rc 2 para registro/salida ilegibles.
    """
    parser = argparse.ArgumentParser(description="Healthcheck read-only del ensemble")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        report = run_healthcheck(load_motor_config())
        serialized = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        if args.output is not None:
            args.output.write_text(serialized, encoding="utf-8")
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(serialized)
    return _exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
