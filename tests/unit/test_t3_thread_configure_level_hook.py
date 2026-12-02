from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
TOOL = "mcp__t3-code__t3_thread_configure"


def _tree(tmp_path: Path, *, model: str, levels: list[str]) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": {
                "BA_TEST": {
                    "backend": "opencode",
                    "model": model,
                    "status": "active",
                    "niveles": levels,
                    "acceso": "cuenta_propia",
                }
            },
        }
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tmp_path


def _shim_command() -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == TOOL:
            return group["hooks"][0]["command"]
    raise AssertionError("t3_thread_configure matcher missing")


def _run(payload: dict, cwd: Path):
    return subprocess.run(  # noqa: S602
        _shim_command(),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        shell=True,
    )


def _payload(model: str) -> dict:
    return {
        "tool_name": TOOL,
        "tool_input": {"modelSelection": {"provider": "opencode_x", "model": model}},
    }


def test_configure_strict_high_without_table_is_rejected(tmp_path):
    model = "opencode-go/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    result = _run(_payload(model), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


def test_configure_reads_model_selection_not_target(tmp_path):
    model = "opencode-go/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    wrong_shape = {"tool_name": TOOL, "tool_input": {"target": {"model": model}}}
    not_verified = _run(wrong_shape, tree)
    assert not_verified.returncode == 0
    rejected = _run(_payload(model), tree)
    assert rejected.returncode == 2


@pytest.mark.parametrize("level", ["base", "medio"])
def test_configure_strict_opencode_go_literal_levels_are_allowed(tmp_path, level):
    model = f"opencode-go/test-{level}"
    tree = _tree(tmp_path, model=model, levels=[level])
    result = _run(_payload(model), tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": TOOL, "tool_input": {"modelSelection": "bad"}},
        {"tool_name": TOOL, "tool_input": {"modelSelection": {"model": ""}}},
    ],
)
def test_configure_malformed_model_selection_is_not_verified(tmp_path, payload):
    tree = _tree(tmp_path, model="opencode-go/high-model", levels=["alto"])
    result = _run(payload, tree)
    assert result.returncode == 0
