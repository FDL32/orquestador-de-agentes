"""Barreras de la retirada de BA258 de la cadena ejecutable P34."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from scripts.flight import resolver_asignacion as resolver


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".agent" / "config" / "agents.json"
GENERATED_SURFACES = (
    ROOT / "docs" / "protocol" / "sistema_agnostico_celdas_y_lentes.md",
    ROOT / ".agent" / "hooks" / "session_start_hook.py",
    ROOT / "scripts" / "memory_context.py",
)
TARGET_POSTS = (
    "lentes_p34",
    "im.v1",
    "tr.revisor",
    "tr.subagentes",
    "lente_de_cierre",
    "bucle_retro",
)


def _config() -> dict:
    """Before: existe la declaracion JSON del motor.
    During: carga una copia aislada de la configuracion.
    After: devuelve el documento mutable de la prueba.
    """
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _generated_block(path: Path) -> str:
    """Before: ``path`` contiene marcadores de asignaciones.
    During: acota el texto entre BEGIN y END.
    After: devuelve solo el bloque generado.
    """
    text = path.read_text(encoding="utf-8")
    begin = text.index("ASIGNACIONES:BEGIN")
    end = text.index("ASIGNACIONES:END", begin)
    return text[begin:end]


def _assert_p34_contract(config, blocks, lector_order=None):
    """Before: config, bloques y tupla representan una declaracion P34.
    During: comprueba la ausencia ejecutable de BA258 en cada superficie.
    After: cualquier reintroduccion de BA258 deja la barrera en rojo.
    """
    lector_order = (
        lector_order or config["asignaciones"]["lentes_p34"]["papeles"]["lector"]
    )
    assert tuple(lector_order) == ("BA273", "BA257", "BA259")
    for post in TARGET_POSTS:
        keys = [
            candidate.get("backend_key")
            for candidate in config["asignaciones"][post]["candidatos"]
        ]
        assert "BA258" not in keys, f"BA258 sigue declarado en {post}"
    eligible = config["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["backend_keys"]
    assert "BA258" not in eligible
    for block in blocks:
        assert "BA258" not in block
        assert "qwen3.6" not in block


def test_lector_orden_resuelve_qwen4_y_reservas_mimo_y_gemma_sin_qwen36():
    """Before: BA273, BA257 y BA259 son las entradas del lector.
    During: resuelve con todas activas y las va dejando inactivas en orden.
    After: devuelve BA273, BA257, BA259 y despues falla cerrado sin probar
        BA258.
    """
    config = _config()
    backend_keys = copy.deepcopy(config["ensemble_registry"]["backend_keys"])

    assert tuple(config["asignaciones"]["lentes_p34"]["papeles"]["lector"]) == (
        "BA273",
        "BA257",
        "BA259",
    )
    panel = resolver.resolve_panel_lentes_p34(
        config["asignaciones"], backend_keys, "codex", "claude", celda="im"
    )
    assert panel["revision_1"]["info"]["backend_key"] == "BA273"
    assert panel["revision_1"]["info"]["familia"] == "qwen"

    backend_keys["BA273"]["niveles"] = ["premium"]
    panel = resolver.resolve_panel_lentes_p34(
        config["asignaciones"], backend_keys, "codex", "claude", celda="im"
    )
    assert panel["revision_1"]["info"]["backend_key"] == "BA257"
    assert panel["revision_1"]["info"]["familia"] == "mimo"

    backend_keys["BA257"]["niveles"] = ["premium"]
    panel = resolver.resolve_panel_lentes_p34(
        config["asignaciones"], backend_keys, "codex", "claude", celda="im"
    )
    assert panel["revision_1"]["info"]["backend_key"] == "BA259"
    assert panel["revision_1"]["info"]["familia"] == "gemma"

    backend_keys["BA259"]["niveles"] = ["premium"]
    with pytest.raises(resolver.SinCandidatoError):
        resolver.resolve_panel_lentes_p34(
            config["asignaciones"], backend_keys, "codex", "claude", celda="im"
        )


def test_eligible_coverage_matches_derived_view_and_generated_blocks_are_clean():
    """Before: la cobertura y las tres vistas son artefactos derivados.
    During: compara la vista materializada y acota cada bloque generado.
    After: la cobertura coincide con ``derive_eligible`` y no cita qwen3.6.
    """
    config = _config()
    assignments = config["asignaciones"]
    declared = config["ensemble_registry"]["eligible_coverage"][
        "MANAGER_REVIEW:repo_motor"
    ]["backend_keys"]
    assert declared == resolver.derive_eligible(assignments, config)
    _assert_p34_contract(
        config, [_generated_block(path) for path in GENERATED_SURFACES]
    )


@pytest.mark.parametrize("mutant", ("chain", "tuple", "generated"))
def test_f01_copy_mutants_reinserted_ba258_are_rejected(mutant):
    """Before: la declaracion real cumple el contrato.
    During: aplica un unico mutante en una copia en memoria y lo valida.
    After: la barrera rechaza BA258 en cadena, tupla o bloque generado sin
        modificar ningun fichero del worktree.
    """
    config = _config()
    blocks = [_generated_block(path) for path in GENERATED_SURFACES]
    lector_order = config["asignaciones"]["lentes_p34"]["papeles"]["lector"]

    if mutant == "chain":
        config["asignaciones"]["lentes_p34"]["candidatos"].append(
            {"backend_key": "BA258"}
        )
    elif mutant == "tuple":
        lector_order = ("BA273", "BA257", "BA259", "BA258")
    else:
        blocks[0] += "BA258 qwen3.6"

    with pytest.raises(AssertionError):
        _assert_p34_contract(config, blocks, lector_order)


def test_ba258_identity_remains_active_in_backend_registry():
    """Before: BA258 es una identidad registrada del motor.
    During: inspecciona el registro sin consultar las cadenas ejecutables.
    After: BA258 sigue activo y no se marca como reemplazado.
    """
    entry = _config()["ensemble_registry"]["backend_keys"]["BA258"]
    assert entry["status"] == "active"
    assert entry["model"] == "nan/qwen3.6"
    assert "replaced_by" not in entry
