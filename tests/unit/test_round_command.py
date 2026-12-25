"""Pruebas del envoltorio fino de rondas de ensemble."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _args(tmp_path: Path, **overrides: str) -> list[str]:
    values = {
        "--project-root": str(tmp_path),
        "--commit-sha": "a" * 40,
        "--task-type": "code-review",
        "--loop-id": "L700",
        "--phase": "MANAGER_REVIEW",
        "--ticket": "WOT-2026-259a",
        "--autor-familia": "codex",
        "--revisor-familia": "glm",
        "--exploration-profile": "p1",
        "--data-sensitivity": "public",
        "--delivery-authority": "repo_motor",
    }
    values.update(overrides)
    result: list[str] = []
    for key, value in values.items():
        result.extend((key, value))
    return result


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--commit-sha", "", "commit-sha"),
        ("--task-type", "desconocido", "task-type"),
        ("--loop-id", "ZZZ-9", "loop-id"),
        ("--phase", "NO_PHASE", "phase"),
    ],
)
def test_rechaza_argumentos_de_identidad(
    tmp_path, monkeypatch, flag, value, message, capsys
):
    from scripts.flight import round_command

    _patch_execution(monkeypatch, round_command)
    args = _args(tmp_path)
    args[args.index(flag) + 1] = value
    assert round_command.main(args) != 0
    assert message in capsys.readouterr().err


def test_emite_nonce_antes_de_lanzar_y_comparte_sha_nonce(tmp_path, monkeypatch):
    from scripts.flight import round_command

    order: list[str] = []

    monkeypatch.setattr(
        round_command,
        "load_motor_config",
        lambda: {
            "ensemble_profiles": {
                "p1": {"backend_key": "BA01"},
                "p2": {"backend_key": "BA02"},
            },
            "ensemble_registry": {"loop_shapes": {"L700": {"status": "active"}}},
        },
    )
    monkeypatch.setattr(
        round_command,
        "emit_nonce",
        lambda *args, **kwargs: (
            order.append("nonce") or "nonce-1",
            tmp_path / "nonce",
        ),
    )
    monkeypatch.setattr(
        round_command,
        "read_emitted_nonces",
        lambda root: [{"challenge_nonce": "nonce-1"}],
    )
    monkeypatch.setattr(
        round_command,
        "_launch_lens",
        lambda **kwargs: (
            order.append((kwargs["commit_sha"], kwargs["challenge_nonce"])) or 0
        ),
    )
    monkeypatch.setattr(
        round_command,
        "_run_check",
        lambda root, sha, phase, delivery_authority: 0,
    )
    monkeypatch.setattr(
        round_command,
        "load_declaration",
        lambda: ({"ensemble_registry": {"backend_keys": {}}}, {}),
    )
    monkeypatch.setattr(
        round_command,
        "resolve_panel_lentes_p34",
        lambda *args, **kwargs: {
            "revision_1": {
                "info": {
                    "backend_key": "BA01",
                    "backend": "b1",
                    "model": "m1",
                    "familia": "qwen",
                    "status": "active",
                }
            },
            "revision_2": {
                "info": {
                    "backend_key": "BA02",
                    "backend": "b2",
                    "model": "m2",
                    "familia": "deepseek",
                    "status": "active",
                }
            },
        },
    )

    assert round_command.main(_args(tmp_path)) == 0
    assert order[0] == "nonce"
    assert order[1:] == [("a" * 40, "nonce-1"), ("a" * 40, "nonce-1")]


def _patch_execution(monkeypatch, round_command, check_rc=0, launched=None):
    monkeypatch.setattr(
        round_command,
        "load_motor_config",
        lambda: {
            "ensemble_profiles": {
                "p1": {"backend_key": "BA01"},
                "p2": {"backend_key": "BA02"},
            },
            "ensemble_registry": {
                "loop_shapes": {
                    "L700": {"status": "active"},
                    "CHA-1": {"status": "active"},
                }
            },
        },
    )
    monkeypatch.setattr(
        round_command, "emit_nonce", lambda *a, **k: ("nonce-1", Path("nonce"))
    )
    monkeypatch.setattr(
        round_command,
        "read_emitted_nonces",
        lambda root: [{"challenge_nonce": "nonce-1"}],
    )
    monkeypatch.setattr(
        round_command,
        "_run_check",
        lambda root, sha, phase, delivery_authority: check_rc,
    )
    monkeypatch.setattr(
        round_command,
        "load_declaration",
        lambda: ({"ensemble_registry": {"backend_keys": {}}}, {}),
    )
    monkeypatch.setattr(
        round_command,
        "resolve_panel_lentes_p34",
        lambda *args, **kwargs: {
            "revision_1": {
                "info": {
                    "backend_key": "BA01",
                    "backend": "b1",
                    "model": "m1",
                    "familia": "qwen",
                    "status": "active",
                }
            },
            "revision_2": {
                "info": {
                    "backend_key": "BA02",
                    "backend": "b2",
                    "model": "m2",
                    "familia": "deepseek",
                    "status": "active",
                }
            },
        },
    )
    monkeypatch.setattr(
        round_command,
        "_launch_lens",
        lambda **kwargs: (
            (launched.append(kwargs) if launched is not None else None) or 0
        ),
    )


def test_t1_resolvedor_real_excluye_familias_y_usa_lentes_activas(tmp_path):
    from scripts.flight import round_command

    args = round_command._parser().parse_args(_args(tmp_path))
    config = round_command.load_motor_config()
    resolved = round_command._profiles(config, args)
    assert len(resolved) == 2
    assert len({profile["backend_key"] for _, profile in resolved}) == 2
    assert all(profile.get("status") == "active" for _, profile in resolved)
    assert all(
        profile.get("familia") not in {"codex", "glm"} for _, profile in resolved
    )


def test_t2_fallo_de_lente_es_fail_closed_y_no_lanza_la_segunda(
    tmp_path, monkeypatch, capsys
):
    from scripts.flight import round_command

    launched = []
    _patch_execution(monkeypatch, round_command, launched=launched)
    monkeypatch.setattr(
        round_command,
        "_launch_lens",
        lambda **kwargs: (
            launched.append(kwargs)
            or SimpleNamespace(
                returncode=3, stdout="salida lente", stderr="error lente"
            )
        ),
    )
    assert round_command.main(_args(tmp_path)) == 3
    assert len(launched) == 1
    assert "p1" in capsys.readouterr().err
    output = (
        tmp_path
        / ".agent"
        / "runtime"
        / "ensemble"
        / "round-bundles"
        / "WOT-2026-259a-nonce-1-lente-1.out"
    )
    assert output.read_text(encoding="utf-8") == "salida lenteerror lente"


def test_t3_argv_loop_round_usa_parser_real_y_t4_propaga_sensibilidad(
    tmp_path, monkeypatch
):
    from scripts.flight import round_command

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(round_command.subprocess, "run", fake_run)
    round_command._launch_lens(
        profile="p1",
        bundle=tmp_path / "bundle.txt",
        ticket="WOT-2026-259a",
        task_type="code-review",
        phase="MANAGER_REVIEW",
        loop_id="L700",
        backend_key="BA01",
        project_root=tmp_path,
        commit_sha="a" * 40,
        challenge_nonce="nonce-1",
        data_sensitivity="secret",
    )
    command = captured["command"]
    assert command[2:4] == ["loop-round", "--profile"]
    assert "--challenge-nonce" in command
    assert command[command.index("--data-sensitivity") + 1] == "secret"
    monkeypatch.undo()
    probe_args = command[2:].copy()
    nonce_index = probe_args.index("--challenge-nonce") + 1
    probe_args[nonce_index] = "FABRICADO-PROBE"
    # El nonce fabricado se rechaza antes del envio: esta prueba no hace red
    # ni escribe filas, porque la puerta fail-closed detiene loop-round primero.
    nonce_probe = subprocess.run(
        [
            sys.executable,
            str(round_command.MOTOR_ROOT / "scripts" / "ensemble_dispatch.py"),
            *probe_args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert nonce_probe.returncode == 4
    assert "usage:" not in nonce_probe.stderr
    parser_help = subprocess.run(
        [
            sys.executable,
            str(round_command.MOTOR_ROOT / "scripts" / "ensemble_dispatch.py"),
            "loop-round",
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert parser_help.returncode == 0
    assert "--data-sensitivity" in parser_help.stdout


def test_c15_guard_real_declara_phase_y_delivery_authority(tmp_path, monkeypatch):
    from scripts.flight import round_command

    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(round_command.subprocess, "run", fake_run)
    assert (
        round_command._run_check(tmp_path, "a" * 40, "MANAGER_REVIEW", "repo_motor")
        == 0
    )
    command = captured["command"]
    assert command[command.index("--phase") + 1] == "MANAGER_REVIEW"
    assert command[command.index("--delivery-authority") + 1] == "repo_motor"
    monkeypatch.undo()
    help_result = subprocess.run(
        [
            sys.executable,
            str(round_command.MOTOR_ROOT / "scripts" / "check_loop_execution.py"),
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_result.returncode == 0
    assert "--phase" in help_result.stdout
    assert "--delivery-authority" in help_result.stdout


def test_wrapper_no_escribe_scorecard(tmp_path, monkeypatch):
    from scripts.flight import round_command

    _patch_execution(monkeypatch, round_command)
    assert round_command.main(_args(tmp_path)) == 0
    scorecard = tmp_path / ".agent" / "runtime" / "ensemble" / "scorecard.jsonl"
    assert not scorecard.exists()


def test_bundle_grande_se_pasa_como_fichero(tmp_path, monkeypatch):
    from scripts.flight import round_command

    launched = []
    _patch_execution(monkeypatch, round_command, launched=launched)
    material = tmp_path / "material.txt"
    material.write_text("x" * 16000, encoding="utf-8")
    assert (
        round_command.main(_args(tmp_path, **{"--material-file": str(material)})) == 0
    )
    assert launched and launched[0]["bundle"].is_file()
    assert launched[0]["bundle"].stat().st_size > 15 * 1024
    assert all("content" not in item for item in launched)


def test_exploracion_no_emite_ni_pasa_nonce(tmp_path, monkeypatch):
    from scripts.flight import round_command

    launched = []
    _patch_execution(monkeypatch, round_command, launched=launched)
    monkeypatch.setattr(
        round_command, "emit_nonce", lambda: pytest.fail("nonce inesperado")
    )
    monkeypatch.setattr(
        round_command,
        "read_emitted_nonces",
        lambda root: pytest.fail("lectura inesperada"),
    )
    args = _args(tmp_path, **{"--task-type": "exploracion"})
    assert round_command.main(args) == 0
    assert len(launched) == 1
    assert all(item["challenge_nonce"] is None for item in launched)


@pytest.mark.parametrize("check_rc", [0, 7])
def test_propaga_rc_del_guard(tmp_path, monkeypatch, check_rc):
    from scripts.flight import round_command

    _patch_execution(monkeypatch, round_command, check_rc=check_rc)
    assert round_command.main(_args(tmp_path)) == check_rc


def test_capabilities_una_vez_por_sesion(tmp_path, monkeypatch, capsys):
    from scripts.flight import round_command

    _patch_execution(monkeypatch, round_command)
    args = _args(tmp_path, **{"--session-id": "s1"})
    assert round_command.main(args) == 0
    snapshot = (
        tmp_path
        / ".agent"
        / "runtime"
        / "ensemble"
        / "sessions"
        / "s1"
        / "capabilities.json"
    )
    first = snapshot.read_text(encoding="utf-8")
    assert round_command.main(args) == 0
    assert snapshot.read_text(encoding="utf-8") == first
    assert "limite capabilities" in capsys.readouterr().err
    assert round_command.main(_args(tmp_path, **{"--session-id": "s2"})) == 0
    assert (snapshot.parent.parent / "s2" / "capabilities.json").is_file()
    payload = __import__("json").loads(first)
    assert set(payload) == {"session_id", "profiles"}
    assert all(set(item) == {"name", "backend_key"} for item in payload["profiles"])
    assert not any(
        word in first.lower() for word in ("token", "password", "secret", "prompt")
    )


@pytest.mark.parametrize("round_number", [1, 2, 3])
def test_rondas_validas_y_cuarta_rechazada(tmp_path, monkeypatch, round_number):
    from scripts.flight import round_command

    _patch_execution(monkeypatch, round_command)
    assert round_command.main(_args(tmp_path, **{"--round": str(round_number)})) == 0
    assert round_command.main(_args(tmp_path, **{"--round": "4"})) == 2


def test_200b_g11b_modelos_validan_familia_y_llegan_a_loop_round(tmp_path, monkeypatch):
    """Before: la CLI declara familias y modelos compatibles.
    During: valida antes del nonce y construye la orden de loop-round.
    After: los flags de modelo llegan solo cuando fueron declarados.
    """
    from scripts.flight import round_command

    args = round_command._parser().parse_args(
        _args(
            tmp_path,
            **{
                "--autor-modelo": "codex|gpt-5.6-luna",
                "--revisor-modelo": "claude|claude-opus-5-6",
                "--revisor-familia": "claude",
            },
        )
    )
    config = {"ensemble_registry": {"loop_shapes": {"L700": {"status": "active"}}}}
    round_command._validate(args, config)
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(round_command.subprocess, "run", fake_run)
    round_command._launch_lens(
        profile="p1",
        backend_key="BA01",
        bundle=tmp_path / "bundle",
        ticket="T",
        task_type="code-review",
        phase="MANAGER_REVIEW",
        loop_id="L700",
        project_root=tmp_path,
        commit_sha="a" * 40,
        challenge_nonce=None,
        autor_modelo=args.autor_modelo,
        revisor_modelo=args.revisor_modelo,
        data_sensitivity="public",
    )
    assert "--author-model" in seen["command"]
    assert "codex|gpt-5.6-luna" in seen["command"]
    assert "--reviewer-model" in seen["command"]
    assert "claude|claude-opus-5-6" in seen["command"]
    invalid = round_command._parser().parse_args(
        _args(tmp_path, **{"--autor-modelo": "claude|claude-opus-5-6"})
    )
    with pytest.raises(round_command.RoundInputError):
        round_command._validate(invalid, config)


def test_200b_g11b_resolvedor_real_y_flags_por_cada_lente(tmp_path, monkeypatch):
    """El resolvedor real conserva los modelos solo cuando la ficha los declara."""
    from scripts.flight import resolver_asignacion as resolver, round_command

    from tests.unit.test_resolver_asignacion import panel_con_sonnet_200b

    document, assignments = resolver.load_declaration(resolver.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    assignments = document["asignaciones"]
    monkeypatch.setattr(
        round_command,
        "load_declaration",
        lambda: (document, assignments),
    )
    config = {
        "ensemble_registry": {
            "backend_keys": document["ensemble_registry"]["backend_keys"],
            "loop_shapes": {"L700": {"status": "active"}},
        },
        "ensemble_profiles": {},
    }
    panel = resolver.resolve_panel_lentes_p34(
        assignments,
        config["ensemble_registry"]["backend_keys"],
        "codex",
        "claude",
        autor_modelo="gpt-5.6-luna",
        revisor_modelo="claude-opus-5-6",
    )
    for role in ("revision_1", "revision_2"):
        info = panel[role]["info"]
        config["ensemble_profiles"][f"p-{role}"] = {
            "backend_key": info["backend_key"],
            "backend": info["backend"],
            "model": info["model"],
        }
    deepseek = config["ensemble_registry"]["backend_keys"]["BA256"]
    config["ensemble_profiles"]["p-deepseek"] = {
        "backend_key": "BA256",
        "backend": deepseek["backend"],
        "model": deepseek["model"],
    }
    args = round_command._parser().parse_args(
        _args(
            tmp_path,
            **{
                "--autor-modelo": "codex|gpt-5.6-luna",
                "--revisor-modelo": "claude|claude-opus-5-6",
                "--revisor-familia": "claude",
            },
        )
    )
    profiles = round_command._profiles(config, args)
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(round_command.subprocess, "run", fake_run)
    for name, profile in profiles:
        round_command._launch_lens(
            profile=name,
            backend_key=profile["backend_key"],
            bundle=tmp_path / "bundle",
            ticket="T",
            task_type="code-review",
            phase="MANAGER_REVIEW",
            loop_id="L700",
            project_root=tmp_path,
            commit_sha="a" * 40,
            challenge_nonce=None,
            autor_modelo=args.autor_modelo,
            revisor_modelo=args.revisor_modelo,
            data_sensitivity="public",
        )
    assert len(seen) == 2
    assert all(
        "--author-model" in command and "--reviewer-model" in command
        for command in seen
    )

    args.autor_modelo = None
    args.revisor_modelo = None
    plain_profiles = round_command._profiles(config, args)
    assert [profile["model"] for _name, profile in plain_profiles] == [
        "nan/qwen4-35b-a3b",
        "nan/deepseek-v4-flash",
    ]
    seen.clear()
    for name, profile in plain_profiles:
        round_command._launch_lens(
            profile=name,
            backend_key=profile["backend_key"],
            bundle=tmp_path / "bundle",
            ticket="T",
            task_type="code-review",
            phase="MANAGER_REVIEW",
            loop_id="L700",
            project_root=tmp_path,
            commit_sha="a" * 40,
            challenge_nonce=None,
            autor_modelo=None,
            revisor_modelo=None,
            data_sensitivity="public",
        )
    assert all(
        "--author-model" not in command and "--reviewer-model" not in command
        for command in seen
    )


def test_200b_g11b_main_real_resolver_no_lanza_con_identidad_invalida(
    tmp_path, monkeypatch
):
    from scripts.flight import resolver_asignacion as resolver, round_command

    from tests.unit.test_resolver_asignacion import panel_con_sonnet_200b

    document, _assignments = resolver.load_declaration(resolver.DEFAULT_AGENTS_JSON)
    document = panel_con_sonnet_200b(document)
    assignments = document["asignaciones"]
    panel = resolver.resolve_panel_lentes_p34(
        assignments,
        document["ensemble_registry"]["backend_keys"],
        "codex",
        "claude",
        autor_modelo="gpt-5.6-luna",
        revisor_modelo="claude-opus-5-6",
    )
    profiles = {}
    for role in ("revision_1", "revision_2"):
        info = panel[role]["info"]
        profiles[f"p-{role}"] = {
            "backend_key": info["backend_key"],
            "backend": info["backend"],
            "model": info["model"],
        }
    deepseek = document["ensemble_registry"]["backend_keys"]["BA256"]
    profiles["p-deepseek"] = {
        "backend_key": "BA256",
        "backend": deepseek["backend"],
        "model": deepseek["model"],
    }
    config = {
        "ensemble_registry": {
            "backend_keys": document["ensemble_registry"]["backend_keys"],
            "loop_shapes": {"L700": {"status": "active"}},
        },
        "ensemble_profiles": profiles,
    }
    monkeypatch.setattr(round_command, "load_motor_config", lambda: config)
    monkeypatch.setattr(
        round_command, "load_declaration", lambda: (document, assignments)
    )
    nonce_calls = []

    def fake_nonce(*args, **kwargs):
        nonce_calls.append((args, kwargs))
        return "nonce-200b", tmp_path / "nonce"

    monkeypatch.setattr(round_command, "emit_nonce", fake_nonce)
    monkeypatch.setattr(
        round_command,
        "read_emitted_nonces",
        lambda root: [{"challenge_nonce": "nonce-200b"}],
    )
    monkeypatch.setattr(round_command, "_run_check", lambda *args: 0)
    launched = []

    def fake_launch(**kwargs):
        launched.append(kwargs)
        return 0

    monkeypatch.setattr(round_command, "_launch_lens", fake_launch)
    valid = _args(
        tmp_path,
        **{
            "--autor-modelo": "codex|gpt-5.6-luna",
            "--revisor-modelo": "claude|claude-opus-5-6",
            "--revisor-familia": "claude",
        },
    )
    assert round_command.main(valid) == 0
    assert len(launched) == 2
    assert {item["backend_key"] for item in launched} == {
        panel["revision_1"]["info"]["backend_key"],
        panel["revision_2"]["info"]["backend_key"],
    }
    assert {
        config["ensemble_profiles"][item["profile"]]["model"] for item in launched
    } == {
        "nan/qwen4-35b-a3b",
        "claude-sonnet-5-6",
    }
    assert all(item["autor_modelo"] and item["revisor_modelo"] for item in launched)
    assert len(nonce_calls) == 1
    launched.clear()
    nonce_calls.clear()
    plain = _args(tmp_path, **{"--revisor-familia": "claude"})
    assert round_command.main(plain) == 0
    assert len(launched) == 2
    assert {item["backend_key"] for item in launched} == {
        profiles["p-revision_1"]["backend_key"],
        "BA256",
    }
    assert {
        config["ensemble_profiles"][item["profile"]]["model"] for item in launched
    } == {
        "nan/qwen4-35b-a3b",
        "nan/deepseek-v4-flash",
    }
    assert all(
        item["autor_modelo"] is None and item["revisor_modelo"] is None
        for item in launched
    )
    for bad in (
        {"--autor-modelo": "claude|claude-opus-5-6"},
        {"--autor-modelo": "codex|"},
        {"--revisor-modelo": "codex|gpt-5.6-luna"},
    ):
        launched.clear()
        nonce_calls.clear()
        assert round_command.main(_args(tmp_path, **bad)) == 2
        assert not launched
        assert not nonce_calls
