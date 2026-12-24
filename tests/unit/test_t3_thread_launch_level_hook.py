from __future__ import annotations

import datetime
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
TOOL = "mcp__t3-code__t3_thread_launch"


def _tree(
    tmp_path: Path,
    *,
    model: str,
    levels: list[str],
    backend: str = "opencode",
    access: str = "cuenta_propia",
    assignments: dict | None = None,
    extra_entries: dict | None = None,
) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    backend_keys = {
        "BA_TEST": {
            "backend": backend,
            "model": model,
            "status": "active",
            "niveles": levels,
            "acceso": access,
            "familia": backend,
        }
    }
    backend_keys.update(extra_entries or {})
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": backend_keys,
        },
        "asignaciones": assignments or {},
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tmp_path


def _flight(tree: Path, registry: str | None = None) -> None:
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    if registry is not None:
        (flight / "session_registry.json").write_text(registry, encoding="utf-8")
    (tree / ".test_flight_dir").write_text(str(flight), encoding="utf-8")


def _shim_command() -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == TOOL:
            return group["hooks"][0]["command"]
    raise AssertionError("t3_thread_launch matcher missing")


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


def _payload(*, model: str, instance: str = "opencode_x", **extra) -> dict:
    model_selection = {"instanceId": instance, "model": model}
    model_selection.update(extra)
    return {"tool_name": TOOL, "tool_input": {"modelSelection": model_selection}}


def test_cell_launch_requires_header_and_accepts_matching_header(tmp_path):
    model = "opencode/cell-model"
    assignment = {"im.revisor": {"candidatos": [{"backend_key": "BA_TEST"}]}}
    tree = _tree(tmp_path, model=model, levels=["base"], assignments=assignment)
    _flight(tree)
    rejected = _run(_payload(model=model), tree)
    assert rejected.returncode == 2
    payload = _payload(model=model)
    payload["tool_input"]["title"] = "CELDA puesto=im.revisor familia_autor=claude"
    accepted = _run(payload, tree)
    assert accepted.returncode == 0, accepted.stderr


def test_header_without_detected_flight_keeps_legacy_result(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    without_header = _run(_payload(model="opencode/base-model"), tree)
    with_header = _payload(model="opencode/base-model")
    with_header["tool_input"]["title"] = "CELDA puesto=im.revisor familia_autor=claude"
    with_header_result = _run(with_header, tree)
    assert with_header_result.returncode == without_header.returncode == 0
    assert "traceback" not in with_header_result.stderr.casefold()


def test_cell_gate_exception_is_rejected_without_traceback(tmp_path):
    assignment = {"im.revisor": {"candidatos": [{"backend_key": ["bad"]}]}}
    tree = _tree(
        tmp_path,
        model="opencode/base-model",
        levels=["base"],
        assignments=assignment,
    )
    _flight(tree)
    payload = _payload(model="opencode/base-model")
    payload["tool_input"]["title"] = "CELDA puesto=im.revisor familia_autor=claude"
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "verificacion de celda fallo" in result.stdout + result.stderr
    assert "traceback" not in result.stderr.casefold()


@pytest.mark.parametrize("receipt_post, expected", [("im", 2), ("co", 0)])
def test_receipt_must_match_cell_post_exactly(tmp_path, receipt_post, expected):
    model = "opencode/failed-co-model"
    tree = _tree(
        tmp_path,
        model="opencode/first-co-model",
        levels=["base"],
        assignments={"co": {"candidatos": [{"backend_key": "BA_TEST"}]}},
        extra_entries={
            "BA_FAILED": {
                "backend": "opencode",
                "model": model,
                "status": "active",
                "niveles": ["base"],
                "acceso": "cuenta_propia",
                "familia": "opencode",
            }
        },
    )
    _flight(tree)
    now = (
        datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )
    (
        tree / ".agent" / "runtime" / "flight" / "f1" / "reserve-receipts.jsonl"
    ).write_text(
        json.dumps(
            {
                "puesto": receipt_post,
                "motivo": "caida",
                "rc": 0,
                "hora": now,
                "fallido": [model],
            }
        ),
        encoding="utf-8",
    )
    payload = _payload(model=model)
    payload["tool_input"]["title"] = "CELDA puesto=co familia_autor=ninguna"
    result = _run(payload, tree)
    assert result.returncode == expected, result.stderr


def test_thread_launch_without_model_inside_flight_is_a_cell(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    result = _run(
        {"tool_name": "mcp__t3-code__t3_thread_launch", "tool_input": {}}, tree
    )
    assert result.returncode == 2
    assert "CELDA puesto=<tu-puesto> familia_autor=<tu-familia>" in (
        result.stdout + result.stderr
    )


@pytest.mark.parametrize(
    ("receipt_update", "expected"),
    [
        ({}, 0),
        ({"hora": "2020-01-01T00:00:00Z"}, 2),
        ({"rc": 1}, 2),
    ],
)
def test_cell_launch_receipt_controls_probe_skip(tmp_path, receipt_update, expected):
    model = "opencode/failed-model"
    assignment = {"im.revisor": {"candidatos": [{"backend_key": "BA_TEST"}]}}
    tree = _tree(
        tmp_path,
        model="opencode/first-model",
        levels=["base"],
        assignments=assignment,
        extra_entries={
            "BA_FAILED": {
                "backend": "opencode",
                "model": model,
                "status": "active",
                "niveles": ["base"],
                "acceso": "cuenta_propia",
            }
        },
    )
    _flight(tree)
    now = (
        datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )
    receipt = {
        "puesto": "im.revisor",
        "motivo": "gate",
        "rc": 0,
        "hora": now,
        "fallido": [model],
    }
    receipt.update(receipt_update)
    (
        tree / ".agent" / "runtime" / "flight" / "f1" / "reserve-receipts.jsonl"
    ).write_text(json.dumps(receipt), encoding="utf-8")
    payload = _payload(model=model)
    payload["tool_input"]["title"] = "CELDA puesto=im.revisor familia_autor=claude"
    result = _run(payload, tree)
    assert result.returncode == expected, result.stderr


def test_launch_strict_high_without_table_is_rejected(tmp_path):
    model = "opencode/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    result = _run(_payload(model=model), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


def test_launch_reads_model_selection_not_target(tmp_path):
    model = "opencode/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    wrong_shape = {"tool_name": TOOL, "tool_input": {"target": {"model": model}}}
    rejected_wrong_shape = _run(wrong_shape, tree)
    assert rejected_wrong_shape.returncode == 2
    assert "modelo explicito ausente" in (
        rejected_wrong_shape.stdout + rejected_wrong_shape.stderr
    )
    rejected = _run(_payload(model=model), tree)
    assert rejected.returncode == 2


@pytest.mark.parametrize("level", ["base", "medio"])
def test_launch_strict_opencode_literal_levels_are_allowed(tmp_path, level):
    model = f"opencode/test-{level}"
    tree = _tree(tmp_path, model=model, levels=[level])
    result = _run(_payload(model=model), tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5"])
def test_launch_claude_agent_does_not_cross_anthropic_paid_entry(tmp_path, model):
    tree = _tree(
        tmp_path,
        model=model,
        levels=["alto"],
        backend="anthropic_api",
        access="externo_pago",
    )
    result = _run(_payload(model=model, instance="claudeAgent"), tree)
    assert result.returncode == 0, result.stderr


def test_launch_external_paid_roster_candidate_is_exempt_with_own_uuid(tmp_path):
    model = "gemini-3.8-flash-high"
    tree = _tree(
        tmp_path,
        model=model,
        levels=["medio"],
        backend="antigravity",
        access="externo_pago",
        assignments={
            "lentes_p34": {
                "candidatos": [
                    {
                        "registro_backend_key": "BA_TEST",
                        "orden": {"messageId": UUID36},
                    }
                ]
            }
        },
    )
    result = _run(_payload(model=model, instance="antigravity"), tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": TOOL, "tool_input": {"modelSelection": []}},
        {"tool_name": TOOL, "tool_input": {"modelSelection": {"model": 7}}},
    ],
)
def test_launch_malformed_model_selection_is_rejected(tmp_path, payload):
    tree = _tree(tmp_path, model="opencode/high-model", levels=["alto"])
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "modelo explicito ausente" in result.stdout + result.stderr
