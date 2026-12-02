from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
AGENTS = ROOT / ".agent" / "config" / "agents.json"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
DELEGATE = "mcp__t3-code__delegate_task"
LAUNCH = "mcp__t3-code__t3_thread_launch"


def _command(tool_name: str) -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == tool_name:
            return group["hooks"][0]["command"]
    raise AssertionError(f"missing matcher: {tool_name}")


def _run(payload: dict, cwd: Path, tool_name: str):
    return subprocess.run(  # noqa: S602
        _command(tool_name),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        shell=True,
    )


def _candidate_payload(candidate: dict, backend_keys: dict) -> tuple[str, dict]:
    code = candidate.get("backend_key") or candidate.get("registro_backend_key")
    entry = backend_keys.get(code) if code else None
    model = candidate.get("model") or (entry or {}).get("model")
    instance = (
        candidate.get("providerInstanceId")
        or candidate.get("instanceId")
        or ((entry or {}).get("backend") + "_roster" if entry else "")
    )
    assert isinstance(model, str) and model
    if candidate.get("tipo") == "t3_session":
        return LAUNCH, {
            "tool_name": LAUNCH,
            "tool_input": {"modelSelection": {"instanceId": instance, "model": model}},
        }
    return DELEGATE, {
        "tool_name": DELEGATE,
        "tool_input": {"target": {"providerInstanceId": instance, "model": model}},
    }


def test_roster_candidates_all_pass_real_hook():
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    backend_keys = config["ensemble_registry"]["backend_keys"]
    results = []
    for puesto in config["asignaciones"].values():
        for candidate in puesto["candidatos"]:
            tool_name, payload = _candidate_payload(candidate, backend_keys)
            result = _run(payload, ROOT, tool_name)
            results.append((candidate, result))
    rejected = [
        (candidate, result.returncode, result.stdout, result.stderr)
        for candidate, result in results
        if result.returncode != 0
    ]
    assert rejected == []


def test_roster_control_positive_rejects_premium_without_order(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    config = {
        "ensemble_registry": {
            "backend_keys": {
                "BA_POS": {
                    "backend": "kilo",
                    "model": "nan/glm5.3",
                    "status": "active",
                    "nivel": "premium",
                }
            }
        }
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    payload = {
        "tool_name": DELEGATE,
        "tool_input": {
            "target": {"providerInstanceId": "kilo_roster", "model": "nan/glm5.3"}
        },
    }
    result = _run(payload, tmp_path, DELEGATE)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr
