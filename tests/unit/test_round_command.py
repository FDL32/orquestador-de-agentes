"""Pruebas del envoltorio fino de rondas de ensemble."""

from __future__ import annotations

from pathlib import Path

import pytest


def _args(tmp_path: Path, **overrides: str) -> list[str]:
    values = {
        "--project-root": str(tmp_path),
        "--commit-sha": "a" * 40,
        "--task-type": "code-review",
        "--loop-id": "L700",
        "--phase": "MANAGER_REVIEW",
        "--ticket": "WOT-2026-259a",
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
        lambda **kwargs: order.append((kwargs["commit_sha"], kwargs["nonce"])) or 0,
    )
    monkeypatch.setattr(round_command, "_run_check", lambda root, sha: 0)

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
    monkeypatch.setattr(round_command, "_run_check", lambda root, sha: check_rc)
    monkeypatch.setattr(
        round_command,
        "_launch_lens",
        lambda **kwargs: launched.append(kwargs) if launched is not None else 0,
    )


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
    assert len(launched) == 2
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
