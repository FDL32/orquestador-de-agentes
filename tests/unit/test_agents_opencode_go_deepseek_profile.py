"""Contrato focal del perfil OpenCode Go para DeepSeek Flash."""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.check_loop_execution import model_family
from scripts.ensemble_dispatch import selectable_profiles


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = PROJECT_ROOT / ".agent" / "config" / "agents.json"
PROFILE_NAME = "challenger_opencode_deepseek_flash_go"
MODEL = "opencode-go/deepseek-v4.1-flash"


def _load_config() -> dict:
    """Carga el agents.json real del motor.

    Before: el test necesita la configuracion viva del checkout, sin mocks.
    During: lee y decodifica el fichero canonico, convirtiendo errores de I/O o
        JSON en un fallo de test explicito.
    After: devuelve la configuracion como un diccionario mutable.
    """
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssertionError(f"no se pudo leer {CONFIG_PATH}") from exc


def test_opencode_go_deepseek_profile_has_exact_contract_and_scope():
    """Verifica el perfil BA276, su registro y su exclusion de auto-seleccion.

    Before: el checkout contiene el agents.json real y el mapa productivo de
        familias.
    During: compara los 11 campos, recorre la escalera de candidatos y llama a
        los selectores productivos sin mutar la configuracion.
    After: el perfil queda disponible por nombre, fuera de la seleccion
        automatica y coherente con BA276/deepseek.
    """
    config = _load_config()
    profiles = config["ensemble_profiles"]
    assert PROFILE_NAME in profiles

    profile = profiles[PROFILE_NAME]
    assert profile == {
        "backend": "opencode",
        "lens_class": "verificadora",
        "readonly_agent": "verificador",
        "channel": "agent",
        "model": MODEL,
        "context": "diff-o-artefacto-publico",
        "write": False,
        "data_sensitivity": "public",
        "backend_key": "BA276",
        "repo_scope": "destino",
        "auto_select": False,
    }
    assert re.fullmatch(r"challenger_opencode_deepseek(?:_[a-z]+)+", PROFILE_NAME)
    assert all(token not in PROFILE_NAME for token in ("v4", "4.1", "41"))

    backend_key = config["ensemble_registry"]["backend_keys"]["BA276"]
    assert backend_key["backend"] == "opencode"
    assert backend_key["model"] == MODEL

    candidates = config["asignaciones"]["lentes_p34"]["candidatos"]
    assert all(candidate.get("backend_key") != "BA276" for candidate in candidates)
    assert model_family("opencode", MODEL) == "deepseek"

    assert PROFILE_NAME not in selectable_profiles(config)
    assert PROFILE_NAME in profiles
