"""Pruebas del alta de qwen4 como lector P34 (WOT-2026-088w)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from scripts import ensemble_dispatch as dispatch
from scripts.flight import resolver_asignacion as resolver


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".agent" / "config" / "agents.json"
ORDER_ID = "4a247aef-2cd5-4f7f-b9dc-8d6f2d9035b7"
# Orden 728cf95e (2026-12-22): qwen4 sube al segundo puesto de lentes_p34.
ORDER_ID_LENTES_P34 = "728cf95e-4e18-489b-8676-d41ef9529e6d"
TARGET_POSTS = (
    "lentes_p34",
    "im.v1",
    "tr.revisor",
    "tr.subagentes",
    "lente_de_cierre",
    "bucle_retro",
)


def _config() -> dict:
    """Before: existe la declaracion del motor.
    During: carga el JSON canonico en cada prueba.
    After: devuelve una copia mutable aislada.
    """
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def test_ba273_registry_and_profile_have_exact_contract():
    """Before: BA273 y su perfil aun no existen en la base.
    During: inspecciona registro y perfil con sus campos operativos.
    After: exige el contrato completo del alta qwen4.
    """
    config = _config()
    registry = config["ensemble_registry"]["backend_keys"]
    profile = config["ensemble_profiles"]["challenger_opencode_qwen_moe"]

    assert registry["BA273"] == {
        "backend": "opencode",
        "lens_class": "verificadora",
        "model": "nan/qwen4-35b-a3b",
        "backend_version": None,
        "status": "active",
        "lab": "Alibaba",
        "family": "qwen",
        "tier": "full",
        "generation": 3,
        "nivel": "base",
        "esfuerzo": "maximo",
        "acceso": "cuenta_propia",
        "presupuesto": "nan_creditos",
        "limite": 14000,
        "uso_maximo": "base",
        "nivel_decidido_por": (
            "orden 4a247aef-2cd5-4f7f-b9dc-8d6f2d9035b7; paridad con BA258"
        ),
        "niveles": ["base"],
        "nivel_max": "base",
    }
    assert profile == {
        "backend": "opencode",
        "lens_class": "verificadora",
        "readonly_agent": "verificador",
        "channel": "agent",
        "model": "nan/qwen4-35b-a3b",
        "context": "diff-o-artefacto-publico",
        "write": False,
        "data_sensitivity": "public",
        "backend_key": "BA273",
        "repo_scope": "destino",
    }
    assert "qwen4" not in "challenger_opencode_qwen_moe"
    assert "35b" not in "challenger_opencode_qwen_moe"
    assert "a3b" not in "challenger_opencode_qwen_moe"


def test_qwen4_family_quota_and_free_pool_are_declared():
    """Before: qwen4 no aparece en los mapas de familia ni de cupo.
    During: consulta las constantes productivas y el registro de presupuesto.
    After: las tres fuentes declaran el mismo modelo y familia.
    """
    config = _config()
    assert dispatch.MODEL_FAMILY_MAP[("opencode", "nan/qwen4-35b-a3b")] == "qwen"
    assert dispatch._NAN_QUOTA_LIMITS["qwen4-35b-a3b"] is None
    assert (
        "nan/qwen4-35b-a3b"
        in config["ensemble_registry"]["presupuesto_nan"][
            "modelos_gratuitos_declarados"
        ]
    )


def test_ba258_is_absent_and_each_post_has_the_expected_last_candidate():
    """Before: cada puesto conserva su cadena de candidatos materializada.
    During: comprueba la ausencia de BA258 y el nuevo ultimo candidato.
    After: BA258 no aparece en ningun puesto y cada cola termina en su reserva
    vigente.
    """
    assignments = _config()["asignaciones"]
    expected_last = {
        # Orden a6fd33ea (2026-12-22): BA281 es la ultima reserva.
        "lentes_p34": "BA281",
        "im.v1": "BA261",
        "tr.revisor": "BA261",
        "tr.subagentes": "BA273",
        "lente_de_cierre": "BA281",
        "bucle_retro": "BA261",
    }
    for post in TARGET_POSTS:
        candidates = assignments[post]["candidatos"]
        keys = [
            candidate.get("backend_key") or candidate.get("registro_backend_key")
            for candidate in candidates
        ]
        ba273_index = keys.index("BA273")
        expected_order = ORDER_ID_LENTES_P34 if post == "lentes_p34" else ORDER_ID
        assert candidates[ba273_index]["orden"]["messageId"] == expected_order
        assert "BA258" not in keys
        assert keys[-1] == expected_last[post]


@pytest.mark.parametrize(
    ("without", "expected"),
    [
        ((), "BA273"),
        (("BA273",), "BA257"),
        (("BA273", "BA257"), "BA259"),
        (("BA273", "BA257", "BA259"), None),
    ],
)
def test_reader_fallback_chain_stops_after_ba259(without, expected):
    """Before: el panel tiene la cadena qwen4/mimo/gemma4.
    During: fuerza caidas de nivel en una copia del registro.
    After: el lector sigue BA273, BA257 y BA259, y falla sin los tres.
    """
    config = _config()
    backend_keys = copy.deepcopy(config["ensemble_registry"]["backend_keys"])
    for key in without:
        backend_keys[key]["niveles"] = ["premium"]

    if expected is None:
        with pytest.raises(resolver.SinCandidatoError):
            resolver.resolve_panel_lentes_p34(
                config["asignaciones"], backend_keys, "codex", "claude", celda="im"
            )
        return
    panel = resolver.resolve_panel_lentes_p34(
        config["asignaciones"], backend_keys, "codex", "claude", celda="im"
    )
    assert panel["revision_1"]["info"]["backend_key"] == expected


def test_ba258_remains_active_but_is_not_dispatched():
    """Before: qwen3.6 conserva su identidad de registro.
    During: inspecciona estado y todas las listas ejecutables del alcance.
    After: BA258 sigue activo, no se usa como candidato y no tiene reemplazo.
    """
    config = _config()
    entry = config["ensemble_registry"]["backend_keys"]["BA258"]
    assert entry["status"] == "active"
    assert "replaced_by" not in entry
    for post in TARGET_POSTS:
        assert all(
            candidate.get("backend_key") != "BA258"
            for candidate in config["asignaciones"][post]["candidatos"]
        )
    assert (
        "BA258"
        not in config["ensemble_registry"]["eligible_coverage"][
            "MANAGER_REVIEW:repo_motor"
        ]["backend_keys"]
    )
