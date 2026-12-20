"""Tests for the canonical effective context jump resolver."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
JUMP_AT_PATH = ROOT / "scripts" / "flight" / "jump_at.py"


def _load_jump_at():
    """Before: the resolver path exists. During: load it as an isolated module. After: return its public API."""
    spec = importlib.util.spec_from_file_location("jump_at_under_test", JUMP_AT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo cargar {JUMP_AT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FIXTURE_WITH_CONTEXT = {
    "ensemble_registry": {
        "backend_keys": {
            "BA901": {
                "contexto": {"ventana": 200000, "salto": 170000, "salida_max": 32000}
            },
            "BA902": {"contexto": {"ventana": 200000}},
            "BA903": {"contexto": {"ventana": 200000, "salida_max": 32000}},
        }
    }
}
FIXTURE_SIN_CONTEXTO = json.loads(json.dumps(FIXTURE_WITH_CONTEXT))
for _entry in FIXTURE_SIN_CONTEXTO["ensemble_registry"]["backend_keys"].values():
    _entry.pop("contexto", None)


def test_effective_jump_at_uses_contexto_salto_not_ventana():
    """Before: BA999 has distinct ventana and salto. During: resolve it. After: only salto is returned."""
    jump_at = _load_jump_at()
    config = {
        "ensemble_registry": {
            "backend_keys": {
                "BA999": {
                    "contexto": {
                        "ventana": 200000,
                        "salto": 170000,
                        "salida_max": 32000,
                    }
                }
            }
        }
    }
    assert jump_at.effective_jump_at(config, "BA999") == 170000
    assert jump_at.effective_jump_at(config, "BA999") != 250000
    assert jump_at.effective_jump_at(config, "BA999") != 200000


@pytest.mark.parametrize("backend_key", ["BA901", "BA902", "BA903"])
def test_effective_jump_at_without_contexto_uses_literal_generic(backend_key):
    """Before: the deterministic fixture has no contexto. During: resolve each entry. After: every result is 250000."""
    jump_at = _load_jump_at()
    assert jump_at.effective_jump_at(FIXTURE_SIN_CONTEXTO, backend_key) == 250000


@pytest.mark.parametrize(
    "config,backend_key",
    [
        (FIXTURE_WITH_CONTEXT, "BA902"),
        (FIXTURE_WITH_CONTEXT, "missing"),
        ({}, "BA901"),
        ({"ensemble_registry": {"backend_keys": []}}, "BA901"),
    ],
)
def test_effective_jump_at_missing_candidate_data_uses_literal_generic(
    config, backend_key
):
    """Before: candidate data is absent or lacks salto. During: resolve safely. After: return literal 250000."""
    jump_at = _load_jump_at()
    assert jump_at.effective_jump_at(config, backend_key) == 250000


def _run_cli(*args):
    """Before: args describe the public resolver CLI. During: run the real script. After: return captured process output."""
    return subprocess.run(
        [sys.executable, str(JUMP_AT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_prints_only_effective_integer_and_returns_zero(tmp_path):
    """Before: temporary JSON has a configured and an unconfigured candidate. During: invoke the CLI. After: stdout is one integer line and rc is zero."""
    configured = tmp_path / "configured.json"
    configured.write_text(json.dumps(FIXTURE_WITH_CONTEXT), encoding="utf-8")
    result = _run_cli("--candidate", "BA901", "--agents-json", str(configured))
    assert result.returncode == 0
    assert result.stdout == "170000\n"
    assert result.stderr == ""

    result = _run_cli("--candidate", "BA902", "--agents-json", str(configured))
    assert result.returncode == 0
    assert result.stdout == "250000\n"
    assert result.stderr == ""


@pytest.mark.parametrize("kind", ["missing", "invalid"])
def test_cli_bad_config_returns_two_with_empty_stdout(tmp_path, kind):
    """Before: the selected config is unreadable or invalid JSON. During: invoke the CLI. After: rc 2 and stdout remains empty."""
    if kind == "missing":
        path = tmp_path / "missing.json"
    else:
        path = tmp_path / "invalid.json"
        path.write_text("{", encoding="utf-8")
    result = _run_cli("--candidate", "BA901", "--agents-json", str(path))
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr


def test_cli_requires_candidate(tmp_path):
    """Before: the CLI receives no candidate. During: argparse validates the invocation. After: it returns rc 2 without stdout."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps(FIXTURE_SIN_CONTEXTO), encoding="utf-8")
    result = _run_cli("--agents-json", str(config))
    assert result.returncode == 2
    assert result.stdout == ""


def test_real_assignment_ladder_matches_independent_oracle():
    """Before: load the real read-only assignment ladder. During: compare each candidate with a local oracle. After: every effective threshold agrees."""
    jump_at = _load_jump_at()
    config = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    backend_keys = config.get("ensemble_registry", {}).get("backend_keys", {})
    candidates = config["asignaciones"]["lentes_p34"]["candidatos"]
    checked = 0
    for candidate in candidates:
        backend_key = candidate.get("backend_key")
        if not isinstance(backend_key, str):
            continue
        entry = backend_keys.get(backend_key, {})
        contexto = entry.get("contexto") if isinstance(entry, dict) else None
        salto = contexto.get("salto") if isinstance(contexto, dict) else None
        expected = (
            salto
            if isinstance(salto, int) and not isinstance(salto, bool) and salto > 0
            else 250000
        )
        assert jump_at.effective_jump_at(config, backend_key) == expected
        checked += 1
    assert checked > 0
