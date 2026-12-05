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
        ("--loop-id", "no-loop", "loop-id"),
        ("--phase", "NO_PHASE", "phase"),
    ],
)
def test_rechaza_argumentos_de_identidad(tmp_path, flag, value, message, capsys):
    from scripts.flight import round_command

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
        round_command, "append_scorecard", lambda root, row: order.append("score")
    )
    monkeypatch.setattr(
        round_command,
        "_launch_lens",
        lambda **kwargs: order.append((kwargs["commit_sha"], kwargs["nonce"])) or 0,
    )
    monkeypatch.setattr(round_command, "_run_check", lambda root, sha: 0)

    assert round_command.main(_args(tmp_path)) == 0
    assert order[0] == "nonce"
    assert order[1:] == [("a" * 40, "nonce-1"), "score", ("a" * 40, "nonce-1"), "score"]
