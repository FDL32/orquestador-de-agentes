from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
TOOL = "mcp__t3-code__t3_thread_configure"


def _tree(
    tmp_path: Path, *, model: str, levels: list[str], backend: str = "opencode"
) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    (tmp_path / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "registry_ops.py",
        tmp_path / "scripts" / "flight" / "registry_ops.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "flight" / "check_cell_conformance.py",
        tmp_path / "scripts" / "flight" / "check_cell_conformance.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "run_pytest_safe.py",
        tmp_path / "scripts" / "run_pytest_safe.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "check_manager_role_for_suite.py",
        tmp_path / "scripts" / "check_manager_role_for_suite.py",
    )
    shutil.copytree(ROOT / "runtime", tmp_path / "runtime")
    shutil.copytree(ROOT / "bus", tmp_path / "bus")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": {
                "BA_TEST": {
                    "backend": backend,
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
    raise AssertionError("t3_thread_configure matcher missing")


def _run(payload: dict, cwd: Path):
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "AGENT_MOTOR_ROOT": str(ROOT),
    }
    marker = cwd / ".test_flight_dir"
    if marker.is_file():
        env["FLIGHT_DIR"] = marker.read_text(encoding="utf-8")
    return subprocess.run(  # noqa: S602
        _shim_command(),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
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


def test_configure_corrupt_flight_registry_is_inactive(tmp_path):
    tree = _tree(tmp_path, model="opencode-go/base-model", levels=["base"])
    _flight(tree, "{corrupt")
    result = _run(_payload("opencode-go/base-model"), tree)
    assert result.returncode == 2
    assert "registro de alta ilegible" in result.stdout + result.stderr


def test_configure_missing_flight_registry_is_ordinary_allow(tmp_path):
    tree = _tree(tmp_path, model="opencode-go/base-model", levels=["base"])
    _flight(tree)
    result = _run(_payload("opencode-go/base-model"), tree)
    assert result.returncode == 0


def _configure_alta(
    tree: Path, *, family_marker: object = "opencode", role: str = "implantacion"
) -> None:
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["BA_TEST"]["familia"] = (
        "codex"
        if config["ensemble_registry"]["backend_keys"]["BA_TEST"]["backend"] == "codex"
        else "opencode"
    )
    post = {
        "implantacion": "im.revisor",
        "triaje": "tr.revisor",
        "supervisora": "supervisora",
        "orquestadora": "co",
    }[role]
    config["asignaciones"] = {post: {"candidatos": [{"backend_key": "BA_TEST"}]}}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    registry = flight / "session_registry.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    roster = flight / "flight_roster.json"
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    args = [
        sys.executable,
        str(ROOT / "scripts" / "flight" / "registry_ops.py"),
        "alta",
        "--registry",
        str(registry),
        "--code",
        "R-CONFIG-183L",
        "--ticket",
        "WOT-2026-183l",
        "--role",
        role,
        "--slot",
        role,
        "--thread-id",
        "thread-configure-183l",
        "--started",
        "2026-11-24T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test-183l",
        "--reason",
        "configure hook test",
        "--agents-json",
        str(ROOT / ".agent" / "config" / "agents.json"),
        "--apply",
        "--roster",
        str(roster),
    ]
    if role in {"implantacion", "triaje"}:
        args.extend(
            [
                "--celda-de",
                "im" if role == "implantacion" else "tr",
                "--orden-message-id",
                "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
                "--motivo",
                "configure hook test",
                "--lentes-previstas",
                '["opencode|nan/deepseek-v4-flash", "opencode|nan/mimo-v2.6-flash"]',
            ]
        )
    result = subprocess.run(
        args,
        cwd=tree,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    if family_marker is None and role in {"implantacion", "triaje"}:
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"][
            "im.builder" if role == "implantacion" else "tr.escritor"
        ].pop("familia", None)
        registry.write_text(json.dumps(data), encoding="utf-8")


def test_configure_rejects_author_self_review(tmp_path):
    tree = _tree(tmp_path, model="gpt-5.6-luna", levels=["base"], backend="codex")
    _flight(tree)
    _configure_alta(tree)
    payload = _payload("gpt-5.6-luna")
    payload["tool_input"]["modelSelection"]["provider"] = "codex"
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "modelo no elegible" in result.stdout + result.stderr


def test_configure_rejects_registered_alta_without_author_family(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None)
    payload = _payload("opencode/base-model")
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "familia de autor no verificable" in result.stdout + result.stderr


def test_configure_without_model_and_without_author_family_keeps_legacy_allow(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None)
    payload = {
        "tool_name": TOOL,
        "tool_input": {"threadId": "thread-configure-183l"},
    }
    result = _run(payload, tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("role", ["supervisora", "orquestadora"])
def test_configure_non_reviewer_without_author_family_allows_model(tmp_path, role):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None, role=role)
    payload = _payload("opencode/base-model")
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 0, result.stderr
