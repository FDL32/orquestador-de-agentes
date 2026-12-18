"""Pruebas hermeticas del healthcheck del registro ensemble (WOT-2026-550)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_ROOT / "scripts"))

import check_ensemble_health as health  # noqa: E402
import ensemble_dispatch as ed  # noqa: E402


def _config(*profiles: tuple[str, str, str, str, bool], backends=None) -> dict:
    """Construye un registro minimo valido para una prueba hermetica."""
    ensemble_profiles = {}
    backend_keys = {}
    for name, backend, model, key, auto_select in profiles:
        ensemble_profiles[name] = {
            "backend": backend,
            "model": model,
            "channel": "api",
            "api_base_url": f"https://{backend}.example/v1/chat/completions",
            "api_key_env": f"{backend.upper()}_API_KEY",
            "backend_key": key,
            "auto_select": auto_select,
        }
        backend_keys[key] = {"status": "active", "backend": backend}
    return {
        "ensemble_profiles": ensemble_profiles,
        "ensemble_registry": {"backend_keys": backend_keys},
        "backends": backends or {backend: {} for _, backend, *_ in profiles},
    }


def _models_fetcher(calls, models_by_backend=None):
    """Devuelve un hook de catalogo con la firma de `_fetch_models_by_backend`."""
    models_by_backend = models_by_backend or {}

    def fetch(names, *, config, timeout):
        backend = config["ensemble_profiles"][names[0]]["backend"]
        calls[backend] = calls.get(backend, 0) + 1
        return set(
            models_by_backend.get(
                backend, {config["ensemble_profiles"][name]["model"] for name in names}
            )
        )

    return fetch


def _transport_error(status, body):
    return ed.TransportError("probe failed", status=status, body=body)


def test_d01_d02_classify_retired_and_model_unavailable():
    config = _config(
        ("kimi", "nvidia_api", "moonshotai/kimi-k3", "BA23", True),
        ("nemotron", "nvidia_api", "nvidia/nemotron-3-super-120b-a12b", "BA24", True),
        ("minimax", "llm7_api", "minimax-m2.7", "BA172", True),
    )

    def transport(profile, _backend_cfg, _messages, _timeout):
        if profile["model"] in {
            "moonshotai/kimi-k3",
            "nvidia/nemotron-3-super-120b-a12b",
        }:
            raise _transport_error(410, "The model has reached its end of life")
        raise _transport_error(400, "code: model_unavailable; model unavailable")

    result = health.run_healthcheck(
        config, models_fetcher=_models_fetcher({}), transport=transport
    )

    assert {row["profile"] for row in result["muertos"]} == {
        "kimi",
        "nemotron",
        "minimax",
    }
    assert {row["profile"]: row["clasificacion"] for row in result["muertos"]} == {
        "kimi": "retirado",
        "nemotron": "retirado",
        "minimax": "no_disponible",
    }


def test_d03_cli_rc_matrix(monkeypatch, capsys):
    healthy = _config(("healthy", "provider", "model-ok", "BA1", True))
    dead = _config(("dead", "provider", "model-dead", "BA1", True))
    monkeypatch.setattr(
        health._dispatch,
        "_fetch_models_for_group",
        lambda names, *, config, timeout: {
            config["ensemble_profiles"][name]["model"] for name in names
        },
    )
    monkeypatch.setattr(health, "load_motor_config", lambda: healthy)
    monkeypatch.setattr(
        health,
        "_default_transport",
        lambda: lambda *_args: "ok",
    )
    assert health.main([]) == 0
    capsys.readouterr()

    monkeypatch.setattr(health, "load_motor_config", lambda: dead)

    def unavailable(*_args):
        raise _transport_error(410, "end of life")

    monkeypatch.setattr(health, "_default_transport", lambda: unavailable)
    assert health.main([]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["muertos"][0]["clasificacion"] == "retirado"


def test_d04_counts_partition_and_excludes_agent_channel():
    config = _config(("api", "provider", "model", "BA1", True))
    config["ensemble_profiles"]["agent"] = {
        "backend": "agent_backend",
        "model": "agent-model",
        "channel": "agent",
        "backend_key": "BA2",
    }
    config["ensemble_registry"]["backend_keys"]["BA2"] = {"status": "active"}
    config["backends"]["agent_backend"] = {}

    result = health.run_healthcheck(
        config,
        models_fetcher=_models_fetcher({}),
        transport=lambda *_args: "ok",
    )

    assert result["denominador"] == 2
    assert result["inspeccionados"] == 1
    assert len(result["vivos"]) + len(result["muertos"]) == 1
    assert result["inspeccionados"] + len(result["saltados"]) == 2
    assert result["saltados"] == [{"profile": "agent", "motivo": "canal_no_api"}]


def test_d05_provider_down_makes_every_profile_error_never_retired():
    config = _config(
        ("one", "down", "model-one", "BA1", True),
        ("two", "down", "model-two", "BA2", True),
    )

    def failed_fetch(_names, *, config, timeout):
        raise _transport_error(503, "provider unavailable")

    transport_calls = []
    result = health.run_healthcheck(
        config,
        models_fetcher=failed_fetch,
        transport=lambda *args: transport_calls.append(args),
    )

    assert transport_calls == []
    assert [row["clasificacion"] for row in result["muertos"]] == ["error", "error"]
    assert not any(row["clasificacion"] == "retirado" for row in result["muertos"])
    assert all(
        "provider unavailable" in row["evidencia"]["detail"]
        for row in result["muertos"]
    )


def test_d06_fetches_one_models_catalog_per_provider():
    config = _config(
        ("one", "shared", "model-one", "BA1", True),
        ("two", "shared", "model-two", "BA2", True),
    )
    calls = {}

    result = health.run_healthcheck(
        config,
        models_fetcher=_models_fetcher(calls),
        transport=lambda *_args: "ok",
    )

    assert calls == {"shared": 1}
    assert len(result["vivos"]) == 2


def test_d07_default_is_read_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ensemble_dir = Path(".agent") / "runtime" / "ensemble"
    ensemble_dir.mkdir(parents=True)
    scorecard = ensemble_dir / "scorecard.jsonl"
    backend_status = ensemble_dir / "backend_status.json"
    scorecard.write_text('{"existing": true}\n', encoding="utf-8")
    backend_status.write_text('{"existing": true}\n', encoding="utf-8")
    before = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (scorecard, backend_status)
    }
    config = _config(("healthy", "provider", "model", "BA1", True))

    first = health.run_healthcheck(
        config, models_fetcher=_models_fetcher({}), transport=lambda *_args: "ok"
    )
    second = health.run_healthcheck(
        config, models_fetcher=_models_fetcher({}), transport=lambda *_args: "ok"
    )

    assert first == second
    assert before == {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (scorecard, backend_status)
    }


def test_d08_unreadable_registry_returns_rc2(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        health,
        "load_motor_config",
        lambda: (_ for _ in ()).throw(json.JSONDecodeError("truncated", "{", 1)),
    )

    assert health.main([]) == 2
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(health, "load_motor_config", lambda: {"ensemble_profiles": []})
    assert health.main([]) == 2
    assert capsys.readouterr().out == ""

    missing_registry = tmp_path / "missing" / "agents.json"
    assert not missing_registry.exists()

    def load_missing_registry():
        raise FileNotFoundError(2, "No such file or directory", str(missing_registry))

    monkeypatch.setattr(health, "load_motor_config", load_missing_registry)
    assert health.main([]) == 2
    assert capsys.readouterr().out == ""


def test_auth_without_environment_key_is_error_not_retired(monkeypatch):
    config = _config(("auth", "provider", "model", "BA1", True))

    def missing_key(_api_key_env, _api_base_url, _timeout):
        raise RuntimeError("auth por-invocacion: variable ausente")

    monkeypatch.setattr(health._dispatch, "fetch_provider_models", missing_key)
    result = health.run_healthcheck(config, transport=lambda *_args: "ok")

    assert result["muertos"][0]["clasificacion"] == "error"
    assert result["muertos"][0]["evidencia"]["detail"].startswith("/v1/models:")


def test_d09_output_is_optional_identical_and_write_errors_are_rc2(
    monkeypatch, capsys, tmp_path
):
    config = _config(("healthy", "provider", "model", "BA1", True))
    monkeypatch.setattr(health, "load_motor_config", lambda: config)
    monkeypatch.setattr(
        health._dispatch,
        "_fetch_models_for_group",
        lambda names, *, config, timeout: {
            config["ensemble_profiles"][name]["model"] for name in names
        },
    )
    monkeypatch.setattr(health, "_default_transport", lambda: lambda *_args: "ok")
    monkeypatch.chdir(tmp_path)

    assert health.main([]) == 0
    stdout_payload = capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []

    output = tmp_path / "health.json"
    assert health.main(["--output", str(output)]) == 0
    output_payload = output.read_text(encoding="utf-8")
    capsys.readouterr()
    assert json.loads(output_payload) == json.loads(stdout_payload)

    bad_output = tmp_path / "missing" / "health.json"
    assert health.main(["--output", str(bad_output)]) == 2


def test_d10_auto_select_false_is_outside_universe_and_not_probed():
    config = _config(
        ("selected", "provider", "model-selected", "BA1", True),
        ("challenger_subq_savant", "hidden", "model-hidden", "BA2", False),
    )
    calls = {}

    result = health.run_healthcheck(
        config,
        models_fetcher=_models_fetcher(calls),
        transport=lambda *_args: "ok",
    )

    assert result["denominador"] == 1
    assert result["inspeccionados"] == 1
    assert calls == {"provider": 1}
    assert "challenger_subq_savant" not in json.dumps(result)


def test_active_profile_missing_probe_data_is_skipped_not_dead():
    config = _config(("incomplete", "provider", "model", "BA1", True))
    del config["ensemble_profiles"]["incomplete"]["api_base_url"]

    result = health.run_healthcheck(
        config,
        models_fetcher=_models_fetcher({}),
        transport=lambda *_args: "ok",
    )

    assert result["inspeccionados"] == 0
    assert result["saltados"] == [{"profile": "incomplete", "motivo": "no_resoluble"}]
