"""WOT-2026-089h-1: lint de clasificacion de endpoints de ensemble (fase F0).

Cubre el DoD (a)-(e) de la ficha sobre el registro REAL del motor
(`.agent/config/agents.json`) y sobre copias mutadas: cada rama del DoD tiene
una mutacion que la pone en rojo. Los numeros (44 active, 6 pares historicos)
son evidencia fechada; el criterio es el invariante (todo active clasificado,
mapa derivado == MODEL_FAMILY_MAP salvo un delta declarado y exacto).
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest


MOTOR_ROOT = Path(__file__).resolve().parents[2]
for _p in (MOTOR_ROOT / "scripts", MOTOR_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import check_ensemble_registry_classification as cec  # noqa: E402
import ensemble_dispatch as ed  # noqa: E402
import validate_agent_config as vac  # noqa: E402
from check_ensemble_registry_classification import (  # noqa: E402
    HISTORIC_MAP_ONLY,
    REGISTRY_UNCLASSIFIED_PAIRS,
    REGISTRY_V2_ONLY_PAIRS,
    derived_family_map,
    family_map_findings,
)


REAL_PATH = MOTOR_ROOT / ".agent" / "config" / "agents.json"
FIELDS = ("lab", "family", "tier", "generation")


# DoD (c): pares (backend, model) que MODEL_FAMILY_MAP conoce y el registro no
# clasifica. Delta EXPLICITO y exacto (snapshot 2026-11-01): un par nuevo en el
# mapa sin endpoint clasificado FALLA hasta que se declare aqui o se clasifique.
def _real() -> dict:
    return json.loads(REAL_PATH.read_text(encoding="utf-8"))


def _good() -> dict:
    """Registro sintetico minimo y coherente (control positivo de las mutaciones)."""
    block = {
        "schema_version": "1",
        "required_fields": list(cec.FROZEN["1"]["required_fields"]),
        "tiers": list(cec.FROZEN["1"]["tiers"]),
        "labs": list(cec.FROZEN["1"]["labs_floor"]),
        "required_for_status": ["active"],
    }
    keys = {
        "BA01": {
            "backend": "p_api",
            "model": "zhi-x-flash",
            "status": "active",
            "lab": "Zhipu",
            "family": "glm",
            "tier": "flash",
            "generation": 1,
        },
        "BA02": {
            "backend": "q_api",
            "model": "zhi-x-flash",
            "status": "deprecated",
            "lab": "Zhipu",
            "family": "glm",
            "tier": "flash",
            "generation": 1,
        },
        "BA03": {"backend": "r_api", "model": "old", "status": "archived"},
    }
    return {"ensemble_registry": {"classification": block, "backend_keys": keys}}


def _active_keys(cfg: dict) -> list[str]:
    return [
        k
        for k, v in cfg["ensemble_registry"]["backend_keys"].items()
        if v.get("status") == "active"
    ]


# --- (a) todo endpoint active clasificado, sobre el registro REAL ----------


@pytest.mark.parametrize(
    ("field", "value"),
    [("family", []), ("family", {}), ("backend", []), ("model", {}), ("lab", [])],
)
def test_malformed_hash_fields_are_reported_without_crashing(field, value):
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA01"][field] = value
    errors = cec.lint_registry(cfg)
    assert any("BA01" in error and field in error for error in errors), errors


def test_malformed_panel_backend_key_is_reported_without_crashing():
    cfg = _real()
    cfg["asignaciones"]["lentes_p34"]["candidatos"].append({"backend_key": []})
    errors = cec.lint_registry(cfg)
    assert any("backend_key" in error and "[]" in error for error in errors), errors


def test_real_registry_is_clean_and_every_active_endpoint_is_classified():
    cfg = _real()
    assert cec.lint_registry(cfg) == []
    active = _active_keys(cfg)
    assert active, "denominador 0: el registro real no tiene endpoints active"
    for key in active:
        ent = cfg["ensemble_registry"]["backend_keys"][key]
        missing = [f for f in FIELDS if f not in ent]
        assert not missing, f"{key} sin {missing}"


@pytest.mark.parametrize("field", FIELDS)
def test_a_real_active_endpoint_missing_a_field_names_endpoint_and_field(field):
    cfg = _real()
    key = _active_keys(cfg)[0]
    del cfg["ensemble_registry"]["backend_keys"][key][field]
    errors = cec.lint_registry(cfg)
    assert any(f"{key}: campo '{field}' ausente" in e for e in errors), errors


def test_a_paso0_new_active_endpoint_without_fields_is_red():
    """El ROJO de la ficha: BA999 active sin clasificar pasaba todos los gates."""
    cfg = _real()
    cfg["ensemble_registry"]["backend_keys"]["BA999"] = {
        "backend": "zz_api",
        "model": "zz/modelo-sin-clasificar",
        "backend_version": None,
        "status": "active",
    }
    errors = cec.lint_registry(cfg)
    assert all(
        any(f"campo '{field}' ausente" in error for error in errors)
        for field in cec.FROZEN["2"]["required_fields"]
    ), errors


def test_a_non_active_may_be_unclassified_but_not_partially_classified():
    cfg = _good()
    assert cec.lint_registry(cfg) == []  # BA03 archived sin campos: valido
    cfg["ensemble_registry"]["backend_keys"]["BA03"]["lab"] = "Zhipu"
    errors = cec.lint_registry(cfg)
    assert any(
        "BA03: campo 'family' ausente (clasificacion parcial)" in e for e in errors
    )


# --- (b) lab de tabla cerrada y valores de campo ----------------------------


def test_b_lab_outside_closed_table_is_red_on_real_and_synthetic():
    for cfg in (_real(), _good()):
        key = _active_keys(cfg)[0]
        cfg["ensemble_registry"]["backend_keys"][key]["lab"] = "Meta"
        errors = cec.lint_registry(cfg)
        assert any(
            f"{key}: campo 'lab' = 'Meta' fuera de la tabla cerrada" in e
            for e in errors
        )


def test_b_lab_in_table_but_wrong_case_is_red():
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA01"]["lab"] = "zhipu"
    assert any("fuera de la tabla cerrada" in e for e in cec.lint_registry(cfg))


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("family", "GLM", "debe ser una palabra en minusculas"),
        ("family", "glm-5", "debe ser una palabra en minusculas"),
        ("family", "", "debe ser una palabra en minusculas"),
        ("family", None, "debe ser una palabra en minusculas"),
        ("tier", "pro", "fuera de ['full', 'flash']"),
        ("generation", 0, "debe ser un entero >= 1"),
        ("generation", True, "debe ser un entero >= 1"),
        ("generation", "1", "debe ser un entero >= 1"),
        ("generation", 1.5, "debe ser un entero >= 1"),
        ("variant", "", "debe ser una cadena no vacia"),
        ("variant", 3, "debe ser una cadena no vacia"),
    ],
)
def test_b_invalid_field_values_are_red(field, value, fragment):
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA01"][field] = value
    errors = cec.lint_registry(cfg)
    assert any(e.startswith("BA01:") and fragment in e for e in errors), errors


def test_b_variant_is_optional_and_accepted_when_valid():
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA01"]["variant"] = "27b"
    cfg["ensemble_registry"]["backend_keys"]["BA02"]["variant"] = "27b"
    assert cec.lint_registry(cfg) == []


# --- regla de tier (mecanica, por tokens) -----------------------------------


@pytest.mark.parametrize(
    ("model", "tier"),
    [
        ("nan/qwen3.8-flash", "flash"),
        ("GLM-5.3-Flash", "flash"),
        ("cohere/north-mini-code:free", "flash"),
        ("claude-haiku-5-5", "flash"),
        ("minimax-m2.7", "full"),  # `minimax` no es el token `mini`
        ("gemini-3.8-flash", "flash"),
        ("gpt-5.6-luna", "full"),
        ("qwen/qwen3.8-27b", "full"),
        ("sonnet", "full"),
        (None, "full"),
    ],
)
def test_tier_rule_is_token_based(model, tier):
    assert cec.tier_by_rule(model) == tier


def test_tier_is_historical_and_does_not_decide_v2():
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA01"]["tier"] = "full"  # *-flash
    cfg["ensemble_registry"]["backend_keys"]["BA02"]["tier"] = "full"
    errors = cec.lint_registry(cfg)
    assert not any("contradice la regla de tier" in e for e in errors)
    cfg = _good()
    for key in ("BA01", "BA02"):
        cfg["ensemble_registry"]["backend_keys"][key].update(
            model="minimax-m2.7", tier="full"
        )
    assert cec.lint_registry(cfg) == []


def test_tier_rule_holds_on_every_real_classified_endpoint():
    cfg = _real()
    for key, ent in cfg["ensemble_registry"]["backend_keys"].items():
        if "tier" in ent:
            assert ent["tier"] == cec.tier_by_rule(ent["model"]), key


# --- consistencia entre endpoints -------------------------------------------


def test_same_backend_model_pair_must_share_classification():
    cfg = _real()
    bk = cfg["ensemble_registry"]["backend_keys"]
    assert bk["BA17"]["model"] == bk["BA20"]["model"]  # control: par duplicado real
    bk["BA20"]["generation"] = bk["BA17"]["generation"] + 1
    errors = cec.lint_registry(cfg)
    assert any(e.startswith("BA20: clasificacion distinta de BA17") for e in errors), (
        errors
    )


def test_a_family_belongs_to_a_single_lab():
    cfg = _good()
    bk = cfg["ensemble_registry"]["backend_keys"]
    bk["BA02"].update(model="otro", lab="Alibaba")
    errors = cec.lint_registry(cfg)
    assert any(
        "BA02: la family 'glm' ya pertenece a lab 'Zhipu'" in e for e in errors
    ), errors


# --- l-02: clave activa y perfil que la usa declaran un backend conocido ----


def test_l02_real_active_key_names_the_orphaned_key_when_backend_is_removed():
    """Control positivo literal de la ficha ("quitar backends.antigravity produce
    fallo que nombra BA270"), adaptado a la clave activa real: BA270 ya quedo
    `deprecated` (reemplazada por BA271) antes de esta implantacion, asi que la
    clave activa que usa `antigravity` hoy es BA271.
    """
    cfg = _real()
    del cfg["backends"]["antigravity"]
    errors = cec.lint_registry(cfg)
    assert any("BA271: backend 'antigravity' no esta declarado" in e for e in errors), (
        errors
    )
    assert cec.lint_registry(_real()) == []


def test_l02_profile_using_active_key_with_undeclared_backend_names_the_profile():
    cfg = _good()
    cfg["backends"] = {"p_api": {}}
    cfg["ensemble_profiles"] = {
        "sonda_deprecated": {"backend": "q_api", "backend_key": "BA02"},
        "sonda_activa": {"backend": "r_api", "backend_key": "BA01"},
    }
    errors = cec.lint_registry(cfg)
    assert any(
        "sonda_activa: perfil usa clave activa 'BA01' pero su backend 'r_api' "
        "no esta declarado" in e
        for e in errors
    ), errors
    assert not any("sonda_deprecated" in e for e in errors), errors


def test_l02_without_backends_declared_this_axis_publishes_no_findings():
    """Fixtures sinteticas sin 'backends' (la mayoria de este fichero) quedan
    fuera de este eje: no hay universo contra el que comprobar."""
    assert cec.lint_registry(_good()) == []


# --- l-04: el panel 'asignaciones' solo puede referenciar claves activas ----


def test_l04_real_panel_has_zero_non_active_references():
    assert not any(e.startswith("asignaciones.") for e in cec.lint_registry(_real()))


def test_l04_panel_candidate_pointing_to_deprecated_key_is_named_and_removing_it_clears():
    cfg = _real()
    assert cfg["ensemble_registry"]["backend_keys"]["BA270"]["status"] == "deprecated"
    cfg["asignaciones"]["lentes_p34"]["candidatos"].append({"backend_key": "BA270"})
    errors = cec.lint_registry(cfg)
    assert any(
        "asignaciones.lentes_p34: candidato referencia clave 'BA270' no activa" in e
        for e in errors
    ), errors
    cfg["asignaciones"]["lentes_p34"]["candidatos"].pop()
    assert not any(e.startswith("asignaciones.") for e in cec.lint_registry(cfg))


def test_l04_candidate_without_registry_key_is_unaffected():
    cfg = _real()
    cfg["asignaciones"]["lentes_p34"]["candidatos"].append(
        {
            "tipo": "t3_session",
            "familia": "claude",
            "nivel": "medio",
            "instanceId": "claudeAgent",
            "model": "claude-sonnet-5",
            "effort": "high",
        }
    )
    assert not any(e.startswith("asignaciones.") for e in cec.lint_registry(cfg))


# --- l-03: backend_keys es append-only contra HEAD --------------------------


def _git_repo_with_config(tmp_path: Path, config: dict, *, commit: bool = True) -> Path:
    """Repo git real con `.agent/config/agents.json`, commiteado o no (l-03)."""
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    cfg_dir = tmp_path / ".agent" / "config"
    cfg_dir.mkdir(parents=True)
    cfg_path = cfg_dir / "agents.json"
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    if commit:
        subprocess.run(
            ["git", "add", "."], cwd=tmp_path, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    return cfg_path


def test_l03_unchanged_registry_has_no_append_only_finding(tmp_path):
    cfg_path = _git_repo_with_config(tmp_path, _good())
    assert cec.lint_config_file(cfg_path) == []


def test_l03_deleting_a_head_key_is_red(tmp_path):
    cfg_path = _git_repo_with_config(tmp_path, _good())
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    del config["ensemble_registry"]["backend_keys"]["BA03"]
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    errors = cec.lint_config_file(cfg_path)
    assert any("BA03: clave presente en HEAD fue borrada" in e for e in errors), errors


@pytest.mark.parametrize(
    "field,new_value", [("backend", "otro_api"), ("model", "otro-modelo")]
)
def test_l03_reassigning_backend_or_model_without_new_key_is_red(
    tmp_path, field, new_value
):
    cfg_path = _git_repo_with_config(tmp_path, _good())
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["BA03"][field] = new_value
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    errors = cec.lint_config_file(cfg_path)
    assert any(
        f"BA03: campo '{field}' cambio" in e and "sin clave nueva" in e for e in errors
    ), errors


def test_l03_status_change_alone_is_not_an_append_only_violation(tmp_path):
    """La baja legitima (l-01) cambia 'status'; eso NO es una violacion append-only."""
    cfg_path = _git_repo_with_config(tmp_path, _good())
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["BA01"]["status"] = "deprecated"
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    assert cec.lint_config_file(cfg_path) == []


def test_l03_no_head_is_no_verificable_rc2_in_lint_cli_and_rc1_via_validate_agent_config(
    tmp_path, monkeypatch, capsys
):
    """CO-259 (correccion de FASE 0): sin HEAD legible, probar los DOS puntos de
    entrada -- rc=2 en el CLI del lint, rc=1 con ese mensaje via
    validate_agent_config.py -- nunca OK en ninguno de los dos.
    """
    cfg_path = _git_repo_with_config(tmp_path, _good(), commit=False)
    assert cec.main(["--config", str(cfg_path)]) == 2
    assert "NO VERIFICABLE" in capsys.readouterr().out
    errors = cec.lint_config_file(cfg_path)
    assert any(e.startswith("no verificable:") for e in errors), errors

    _isolate_main(monkeypatch, vac)
    monkeypatch.setattr(vac, "MOTOR_ROOT", tmp_path)
    assert vac.main() == 1


# --- (c) mapa derivado del registro == MODEL_FAMILY_MAP ---------------------


def test_c_derived_family_map_equals_model_family_map_with_declared_delta():
    cfg = _real()
    assert family_map_findings(cfg, ed.MODEL_FAMILY_MAP) == []
    assert len(derived_family_map(cfg)) >= len(_active_keys(cfg)) - 6  # denominador


def test_c_changing_a_registry_family_is_red():
    cfg = _real()
    bk = cfg["ensemble_registry"]["backend_keys"]
    key = _active_keys(cfg)[0]
    bk[key]["family"] = "otrafamilia"
    assert any(
        key in f or "registro=" in f
        for f in family_map_findings(cfg, ed.MODEL_FAMILY_MAP)
    )


def test_c_new_map_entry_without_classified_endpoint_is_red():
    mapping = dict(ed.MODEL_FAMILY_MAP)
    mapping[("nuevo_api", "modelo-sin-endpoint")] = "glm"
    findings = family_map_findings(_real(), mapping)
    assert findings == ["solo-mapa no declarado: ('nuevo_api', 'modelo-sin-endpoint')"]


def test_c_delta_entry_removed_from_map_is_red():
    mapping = dict(ed.MODEL_FAMILY_MAP)
    del mapping[("codex", "gpt-5.5")]
    findings = family_map_findings(_real(), mapping)
    assert findings == ["delta declarado ya no existe en el mapa: ('codex', 'gpt-5.5')"]


def test_c_independent_oracle_recomputes_real_map_against_production_map():
    """Los deltas son declaraciones; lo independiente es el mapa derivado."""
    cfg = _real()
    independent = {
        (ent["backend"], ent["model"]): ent["family"]
        for ent in cfg["ensemble_registry"]["backend_keys"].values()
        if isinstance(ent, dict) and all(field in ent for field in FIELDS)
    }
    assert all(
        ed.MODEL_FAMILY_MAP.get(pair) == family or pair in REGISTRY_V2_ONLY_PAIRS
        for pair, family in independent.items()
    )
    assert set(ed.MODEL_FAMILY_MAP) - set(independent) == (
        HISTORIC_MAP_ONLY | REGISTRY_UNCLASSIFIED_PAIRS
    )


def test_c_unclassified_endpoint_not_declared_is_red():
    cfg = _real()
    cfg["ensemble_registry"]["backend_keys"]["BA998"] = {
        "backend": "zz_api",
        "model": "zz/x",
        "status": "archived",
    }
    findings = family_map_findings(cfg, ed.MODEL_FAMILY_MAP)
    assert any(
        "BA998" in finding and "REGISTRY_UNCLASSIFIED_PAIRS" in finding
        for finding in findings
    ), findings
    assert not any(
        "BA998" in finding
        for finding in family_map_findings(_real(), ed.MODEL_FAMILY_MAP)
    )


def test_family_map_findings_does_not_crash_on_unhashable_pair():
    cfg = _real()
    cfg["ensemble_registry"]["backend_keys"]["BA997"] = {
        "backend": [],
        "model": [],
        "status": "archived",
    }
    findings = family_map_findings(cfg, ed.MODEL_FAMILY_MAP)
    assert any("BA997" in finding for finding in findings), findings


@pytest.mark.parametrize("backend_keys", [[], "x", None])
def test_family_map_findings_tolerates_non_dict_backend_keys(backend_keys):
    cfg = {"ensemble_registry": {"backend_keys": backend_keys}}
    assert family_map_findings(cfg, ed.MODEL_FAMILY_MAP) == []


def test_evaluate_reports_non_dict_registry_without_crashing(tmp_path):
    for value in ([], "x"):
        path = tmp_path / f"agents-{len(str(value))}.json"
        path.write_text(json.dumps({"ensemble_registry": value}), encoding="utf-8")
        assert cec.lint_config_file(path) == [
            "no verificable: ensemble_registry.backend_keys vacio o ausente"
        ]
        assert cec.main(["--config", str(path)]) == 2


@pytest.mark.parametrize("niveles", [None, 7])
def test_lint_registry_tolerates_non_list_niveles(niveles):
    cfg = _real()
    key = next(key for key in _active_keys(cfg))
    cfg["ensemble_registry"]["backend_keys"][key]["niveles"] = niveles
    errors = cec.lint_registry(cfg)
    assert any(key in error and "campo 'niveles'" in error for error in errors), errors


def test_d_ba52_is_the_exact_declared_unclassified_pair():
    cfg = _real()
    ba52 = cfg["ensemble_registry"]["backend_keys"]["BA52"]
    assert {
        (
            ba52["backend"],
            ba52["model"],
        )
    } == REGISTRY_UNCLASSIFIED_PAIRS
    assert len(REGISTRY_UNCLASSIFIED_PAIRS) == 1


def test_equivalence_fails_closed_when_model_family_map_is_not_importable(monkeypatch):
    monkeypatch.setattr(cec, "_model_family_map", lambda: None)
    errors = cec.lint_config_file(REAL_PATH)
    assert any(
        error
        == "no verificable: MODEL_FAMILY_MAP no importable desde ensemble_dispatch"
        for error in errors
    ), errors


def test_lint_config_file_does_not_mutate_import_state():
    before = list(sys.path)
    module = sys.modules.get("ensemble_dispatch")
    assert cec.lint_config_file(REAL_PATH) == []
    assert sys.path == before
    assert sys.modules.get("ensemble_dispatch") is module


# --- (d)/(e) esquema congelado y versionado ---------------------------------


def test_schema_v1_is_frozen_literal():
    assert cec.FROZEN["1"]["required_fields"] == ("lab", "family", "tier", "generation")
    assert cec.FROZEN["1"]["tiers"] == ("full", "flash")
    assert set(cec.FROZEN["1"]["labs_floor"]) == {
        "Alibaba", "Anthropic", "Cohere", "DeepSeek", "Google", "MiniMax",
        "Mistral AI", "Moonshot", "NVIDIA", "OpenAI", "Xiaomi", "Zhipu",
    }  # fmt: skip
    assert cec.OPTIONAL_FIELDS == ("variant",)
    assert {"flash", "mini", "haiku", "lite", "nano"} == cec.TIER_FLASH_MARKERS
    assert _real()["ensemble_registry"]["classification"]["schema_version"] == "2"


def test_changing_required_fields_without_bumping_schema_version_is_red():
    cfg = _real()
    cfg["ensemble_registry"]["classification"]["required_fields"].append("data_policy")
    errors = cec.lint_registry(cfg)
    assert any(
        "required_fields" in e and "subir schema_version" in e for e in errors
    ), errors


def test_changing_tiers_or_dropping_a_floor_lab_is_red():
    cfg = _real()
    cfg["ensemble_registry"]["classification"]["tiers"] = ["full", "flash", "pro"]
    assert any("classification.tiers" in e for e in cec.lint_registry(cfg))
    cfg = _real()
    cfg["ensemble_registry"]["classification"]["labs"].remove("Zhipu")
    errors = cec.lint_registry(cfg)
    assert any("perdio laboratorios del suelo v2: ['Zhipu']" in e for e in errors), (
        errors
    )


def test_extending_the_lab_table_is_allowed_without_bumping_the_version():
    cfg = _real()
    cfg["ensemble_registry"]["classification"]["labs"].append("Meta")
    assert cec.lint_registry(cfg) == []


def test_unknown_or_missing_schema_version_is_red():
    cfg = _real()
    cfg["ensemble_registry"]["classification"]["schema_version"] = "3"
    assert any("schema_version '3' desconocida" in e for e in cec.lint_registry(cfg))
    del cfg["ensemble_registry"]["classification"]
    assert any("classification ausente" in e for e in cec.lint_registry(cfg))


def test_malformed_block_does_not_crash_and_is_reported():
    cfg = _good()
    cfg["ensemble_registry"]["classification"]["required_for_status"] = "active"
    cfg["ensemble_registry"]["classification"]["labs"] = "x"
    errors = cec.lint_registry(cfg)
    assert any("required_for_status" in e for e in errors)
    assert any("classification.labs" in e for e in errors)


def test_non_dict_registry_entry_and_missing_registry_are_reported():
    cfg = _good()
    cfg["ensemble_registry"]["backend_keys"]["BA09"] = "texto"
    assert any(e.startswith("BA09:") for e in cec.lint_registry(cfg))
    assert cec.lint_registry({}) == [
        "ensemble_registry.backend_keys ausente o no es un objeto"
    ]


# --- CLI y cableado ----------------------------------------------------------


def _write(tmp_path: Path, cfg: dict) -> Path:
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def test_cli_exit_codes_and_no_vacuous_ok(tmp_path, capsys):
    assert cec.main(["--config", str(_write(tmp_path, _good()))]) == 0
    assert "OK: 3 endpoints revisados (1 active)" in capsys.readouterr().out
    bad = _good()
    bad["ensemble_registry"]["backend_keys"]["BA01"].pop("lab")
    assert cec.main(["--config", str(_write(tmp_path, bad))]) == 1
    assert "BA01: campo 'lab' ausente" in capsys.readouterr().out
    empty = {"ensemble_registry": {"backend_keys": {}}}
    assert cec.main(["--config", str(_write(tmp_path, empty))]) == 2
    assert cec.main(["--config", str(tmp_path / "no_existe.json")]) == 2
    assert "OK" not in capsys.readouterr().out


def test_lint_config_file_reports_unreadable_and_empty_as_findings(tmp_path):
    assert cec.lint_config_file(tmp_path / "no_existe.json")[0].startswith(
        "no verificable"
    )
    empty = _write(tmp_path, {"ensemble_registry": {"backend_keys": {}}})
    assert cec.lint_config_file(empty)[0].startswith("no verificable")


def _isolate_main(monkeypatch, vac_module):
    monkeypatch.setattr(vac_module, "validate_trigger_uniqueness", lambda: [])
    monkeypatch.setattr(vac_module, "validate_skill_frontmatter", lambda: [])
    monkeypatch.setattr(vac_module, "validate_motor_agents_config", lambda: None)


def test_wiring_validate_agent_config_fails_on_unclassified_active_endpoint(
    tmp_path, monkeypatch, capsys
):
    """El cableado: validate_agent_config (hook pre-commit always_run) corre el lint."""
    _isolate_main(monkeypatch, vac)
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    bad = _real()
    bad["ensemble_registry"]["backend_keys"]["BA999"] = {
        "backend": "zz_api",
        "model": "zz/x",
        "status": "active",
    }
    cfg_path = tmp_path / ".agent" / "config" / "agents.json"
    cfg_path.write_text(json.dumps(bad), encoding="utf-8")
    monkeypatch.setattr(vac, "MOTOR_ROOT", tmp_path)
    assert vac.main() == 1
    out = capsys.readouterr().out
    assert "BA999: campo 'lab' ausente" in out
    # control positivo: el mismo motor sin BA999 pasa
    del bad["ensemble_registry"]["backend_keys"]["BA999"]
    cfg_path.write_text(json.dumps(bad), encoding="utf-8")
    assert vac.main() == 0


def test_wiring_main_calls_the_classification_gate(monkeypatch):
    _isolate_main(monkeypatch, vac)
    monkeypatch.setattr(vac, "validate_ensemble_registry_classification", lambda: ["x"])
    assert vac.main() == 1


def test_real_motor_passes_validate_agent_config_gate():
    assert vac.validate_ensemble_registry_classification() == []


def test_wiring_default_config_runs_map_equivalence_and_control_passes(
    tmp_path, monkeypatch
):
    cfg = _real()
    cfg_path = tmp_path / ".agent" / "config" / "agents.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(cec, "DEFAULT_CONFIG", cfg_path)
    monkeypatch.setattr(vac, "MOTOR_ROOT", tmp_path)
    _isolate_main(monkeypatch, vac)
    assert cec.lint_config_file(cfg_path) == []
    key = next(
        key
        for key in _active_keys(cfg)
        if (
            cfg["ensemble_registry"]["backend_keys"][key]["backend"],
            cfg["ensemble_registry"]["backend_keys"][key]["model"],
        )
        not in REGISTRY_V2_ONLY_PAIRS
    )
    cfg["ensemble_registry"]["backend_keys"][key]["family"] = "mutada"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    errors = cec.lint_config_file(cfg_path)
    assert any(key in error and "registro=" in error for error in errors), errors
    assert vac.main() == 1


def test_lint_and_main_read_config_once(monkeypatch, capsys):
    original = Path.read_text
    calls = []

    def counted(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    assert cec.lint_config_file(REAL_PATH) == []
    assert len(calls) == 1
    calls.clear()
    assert cec.main(["--config", str(REAL_PATH)]) == 0
    capsys.readouterr()
    assert len(calls) == 1


def test_main_prints_single_no_verificable_prefix(tmp_path, capsys):
    cfg_path = _git_repo_with_config(tmp_path, _good(), commit=False)
    assert cec.main(["--config", str(cfg_path)]) == 2
    output = capsys.readouterr().out
    assert output.count("NO VERIFICABLE:") == 1
    assert "no verificable: no verificable" not in output


@pytest.mark.eval
def test_lint_is_fast_enough_for_an_always_run_hook():
    cfg = _real()
    start = time.perf_counter()
    for _ in range(20):
        cec.lint_registry(cfg)
    assert (time.perf_counter() - start) / 20 < 0.1


def test_lint_is_stable_in_the_default_suite():
    """The default suite exercises the hook and checks its domain result."""
    cfg = _real()
    results = [cec.lint_registry(cfg) for _ in range(20)]

    assert all(result == results[0] for result in results)
    assert results[0] == []


def test_lint_does_not_mutate_its_input():
    cfg = _real()
    snapshot = copy.deepcopy(cfg)
    cec.lint_registry(cfg)
    assert cfg == snapshot
