from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
UUID36 = "12345678-1234-4234-8234-123456789012"


def _tree(
    tmp_path: Path,
    *,
    levels: list[str],
    access: str = "cuenta_propia",
    model: str = "gpt-5.6-luna",
    backend: str = "codex",
    assignments: dict | None = None,
    extra_entries: dict | None = None,
) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "uso_maximo_por_tipo": {"medio": 7000},
            "backend_keys": {
                "BA05": {
                    "backend": backend,
                    "model": model,
                    "status": "active",
                    "niveles": levels,
                    "acceso": access,
                    "familia": "codex" if backend == "codex" else backend,
                }
            },
        },
        "asignaciones": assignments or {},
    }
    config["ensemble_registry"]["backend_keys"].update(extra_entries or {})
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tmp_path


def _shim_command(tool_name: str = "mcp__t3-code__delegate_task") -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == tool_name:
            return group["hooks"][0]["command"]
    raise AssertionError(f"{tool_name} matcher missing")


def _run(payload: dict, cwd: Path):
    env = None
    marker = cwd / ".test_flight_dir"
    if marker.is_file():
        env = {
            **os.environ,
            "FLIGHT_DIR": marker.read_text(encoding="utf-8"),
            "AGENT_MOTOR_ROOT": str(ROOT),
            "PYTHONPATH": str(ROOT),
        }
    return subprocess.run(  # noqa: S602
        _shim_command(),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        shell=True,
    )


def _payload(*, model="gpt-5.6-luna", provider="codex_x", request=None):
    tool_input = {"target": {"providerInstanceId": provider, "model": model}}
    if request is not None:
        tool_input["peticion_usuario"] = request
    return {"tool_name": "mcp__t3-code__delegate_task", "tool_input": tool_input}


def _flight(tree: Path, *, registered: bool = False) -> None:
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    if registered:
        (flight / "session_registry.json").write_text(
            json.dumps(
                {
                    "sessions": [
                        {
                            "role": "implantacion",
                            "status": "ACTIVA",
                            "worktree": str(tree.resolve()),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
    (tree / ".test_flight_dir").write_text(str(flight), encoding="utf-8")


def test_hook_d3_ba05_passes_with_an_eligible_declared_level(tmp_path):
    tree = _tree(tmp_path, levels=["medio", "alto"])
    result = _run(_payload(), tree)
    assert result.returncode == 0, result.stderr


def test_hook_rejects_premium_without_request_and_accepts_uuid36_format(tmp_path):
    tree = _tree(tmp_path, levels=["premium"])
    for request in (None, UUID36):
        accepted = _run(_payload(request=request), tree)
        assert accepted.returncode == 0, accepted.stderr


def test_hook_rejects_external_paid_even_with_request(tmp_path):
    tree = _tree(tmp_path, levels=["medio"], access="externo_pago")
    result = _run(_payload(request=UUID36), tree)
    assert result.returncode == 2
    assert "acceso-externo-pago" in result.stdout + result.stderr


def test_hook_missing_file_is_inactive_via_real_settings_shim(tmp_path):
    tree = _tree(tmp_path, levels=["medio"])
    (tree / ".agent" / "hooks" / "guard_model_level.py").unlink()
    result = _run(_payload(), tree)
    assert result.returncode == 2
    assert "HOOK INACTIVE" in result.stdout + result.stderr


def test_hook_load_failure_is_normalized_to_inactive_rc2(tmp_path):
    tree = _tree(tmp_path, levels=["medio"])
    (tree / ".agent" / "hooks" / "guard_model_level.py").write_text(
        "def broken(:\n", encoding="utf-8"
    )
    result = _run(_payload(), tree)
    assert result.returncode == 2
    assert "HOOK INACTIVE" in result.stdout + result.stderr


def test_hook_mutated_matcher_is_inactive(tmp_path):
    tree = _tree(tmp_path, levels=["medio"])
    settings = json.loads((tree / ".claude" / "settings.json").read_text())
    for group in settings["hooks"]["PreToolUse"]:
        if group.get("matcher") == "mcp__t3-code__delegate_task":
            group["matcher"] = "mcp__other__delegate_task"
    (tree / ".claude" / "settings.json").write_text(json.dumps(settings))
    result = _run(_payload(), tree)
    assert result.returncode == 2
    assert "HOOK INACTIVE" in result.stdout + result.stderr


def test_delegate_strict_high_without_table_is_rejected(tmp_path):
    model = "nan/high-model"
    tree = _tree(tmp_path, levels=["alto"], model=model, assignments={})
    result = _run(_payload(model=model, provider="kilo_x"), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


@pytest.mark.parametrize("level", ["base", "medio"])
def test_delegate_strict_nan_literal_levels_are_allowed(tmp_path, level):
    tree = _tree(
        tmp_path,
        levels=[level],
        model=f"nan/test-{level}",
        assignments={},
    )
    result = _run(
        _payload(model=f"nan/test-{level}", provider="kilo_x"),
        tree,
    )
    assert result.returncode == 0, result.stderr


def test_delegate_uses_most_restrictive_active_entry_for_model(tmp_path):
    model = "nan/shared-model"
    tree = _tree(
        tmp_path,
        levels=["base"],
        model=model,
        backend="kilo",
        extra_entries={
            "BA_HIGH": {
                "backend": "opencode",
                "model": model,
                "status": "active",
                "nivel": "alto",
                "acceso": "cuenta_propia",
            }
        },
    )
    result = _run(_payload(model=model, provider="kilo_x"), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


def test_delegate_unknown_strict_model_is_rejected(tmp_path):
    tree = _tree(tmp_path, levels=["base"], model="nan/registered")
    result = _run(_payload(model="nan/modelo-inexistente-xyz"), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("message_id", "expected"),
    [(UUID36, 0), (None, 2), ("si", 2)],
)
def test_delegate_table_authorization_requires_own_uuid36(
    tmp_path, message_id, expected
):
    candidate = {"backend_key": "BA05"}
    if message_id is not None:
        candidate["orden"] = {"messageId": message_id}
    tree = _tree(
        tmp_path,
        levels=["premium"],
        model="nan/table-model",
        assignments={"puesto": {"candidatos": [candidate]}},
    )
    result = _run(_payload(model="nan/table-model", provider="codex_x"), tree)
    assert result.returncode == expected, result.stderr


def test_delegate_does_not_require_roles_or_usage_limits(tmp_path):
    tree = _tree(tmp_path, levels=["base"])
    config = json.loads((tree / ".agent" / "config" / "agents.json").read_text())
    config["ensemble_registry"].pop("roles")
    config["ensemble_registry"].pop("uso_maximo_por_tipo")
    (tree / ".agent" / "config" / "agents.json").write_text(json.dumps(config))
    result = _run(_payload(), tree)
    assert result.returncode == 0, result.stderr


def test_delegate_reads_cell_header_from_task_inside_flight(tmp_path):
    model = "gpt-5.6-luna"
    tree = _tree(
        tmp_path,
        levels=["base"],
        model=model,
        assignments={"im.revisor": {"candidatos": [{"backend_key": "BA05"}]}},
    )
    _flight(tree, registered=True)
    without_header = _run(_payload(model=model), tree)
    assert without_header.returncode == 2
    with_header = _payload(model=model)
    with_header["tool_input"]["task"] = "CELDA puesto=im.revisor familia_autor=claude"
    accepted = _run(with_header, tree)
    assert accepted.returncode == 0, accepted.stderr


def test_delegate_from_unregistered_flight_session_keeps_legacy_gap(tmp_path):
    tree = _tree(tmp_path, levels=["base"])
    _flight(tree)
    result = _run(_payload(), tree)
    assert result.returncode == 0, result.stderr


def test_cell_delegate_outside_builder_ladder_has_no_receipt_remedy(tmp_path):
    assignment = {"im.builder": {"candidatos": [{"backend_key": "BA05"}]}}
    tree = _tree(
        tmp_path,
        levels=["medio", "alto"],
        assignments=assignment,
        extra_entries={
            "BA05": {
                "backend": "codex",
                "model": "gpt-5.6-luna",
                "status": "active",
                "niveles": ["medio", "alto"],
                "esfuerzo": "alto",
                "acceso": "cuenta_propia",
                "familia": "codex",
            }
        },
    )
    _flight(tree, registered=True)
    payload = _payload(model="claude-sonnet-5", provider="claude_x")
    payload["tool_input"]["task"] = "CELDA puesto=im.builder familia_autor=codex"
    result = _run(payload, tree)
    output = result.stdout + result.stderr
    assert result.returncode == 2
    assert "fuera de la escalera" in output or "no pertenece a la escalera" in output
    assert "im.builder" in output
    assert "gpt-5.6-luna" in output
    assert "No existe una via de excepcion sancionada" in output
    assert "Produce el recibo con" not in output


def test_cell_delegate_ladder_candidate_not_expected_keeps_receipt_remedy(tmp_path):
    assignment = {
        "im.builder": {"candidatos": [{"backend_key": "BA05"}, {"backend_key": "BA06"}]}
    }
    tree = _tree(
        tmp_path,
        levels=["medio", "alto"],
        assignments=assignment,
        extra_entries={
            "BA06": {
                "backend": "codex",
                "model": "gpt-5.6-mini",
                "status": "active",
                "niveles": ["medio", "alto"],
                "esfuerzo": "alto",
                "acceso": "cuenta_propia",
                "familia": "codex",
            }
        },
    )
    _flight(tree, registered=True)
    payload = _payload(model="gpt-5.6-mini", provider="codex_x")
    payload["tool_input"]["task"] = "CELDA puesto=im.builder familia_autor=codex"
    result = _run(payload, tree)
    output = result.stdout + result.stderr
    assert result.returncode == 2
    assert "Produce el recibo con" in output
