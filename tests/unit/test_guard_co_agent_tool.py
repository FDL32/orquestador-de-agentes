"""Hermetic acceptance tests for the active-coordinator Agent/Task guard."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
THREAD = "mcp:launch:" + "a" * 64
SESSION = "11111111-2222-4333-8444-555555555555"
ACTIVE_CODE = "CO-1"
PANEL_ORDER = "22222222-3333-4444-8555-666666666666"
OWN_ORDER = "33333333-4444-4555-8666-777777777777"
EXPECTED_PANEL = (
    "deepseek nan/deepseek-v4-flash (orden 33333333-4444-4555-8666-777777777777); "
    "codex gpt-5.6-luna (orden 22222222-3333-4444-8555-666666666666)"
)


def _env(home: Path) -> dict[str, str]:
    """Build the isolated subprocess environment for one synthetic flight.

    Before: the parent environment may contain live T3 topology markers.
    During: those markers are removed and the provider home is redirected to
        the temporary fixture, with the Python directory first on PATH.
    After: the returned environment can resolve only the synthetic provider log.
    """
    env = os.environ.copy()
    for key in ("T3_THREAD_ID", "FLIGHT_DIR", "AGENT_PROJECT_ROOT"):
        env.pop(key, None)
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    return env


def _project(
    tmp_path: Path,
    *,
    status: str = "ACTIVA (test)",
    role: str = "orquestadora",
    active_code: str = ACTIVE_CODE,
    thread: str = THREAD,
) -> tuple[Path, Path]:
    """Create a toy project, registry, and provider log for one caller.

    Before: a test needs one active flight session without reading real T3 state.
    During: a project marker, registry, and valid launch log are written under
        ``tmp_path`` and the caller's session is linked to ``thread``.
    After: ``(project_root, home_root)`` identifies the complete fixture.
    """
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    registry_dir = project / ".agent" / "runtime" / "flight" / "v"
    registry_dir.mkdir(parents=True)
    (registry_dir / "session_registry.json").write_text(
        json.dumps(
            {
                "orquestador_activo": active_code,
                "sessions": [
                    {
                        "code": ACTIVE_CODE,
                        "role": role,
                        "status": status,
                        "threadId": thread,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    logs = home / ".t3" / "userdata" / "logs" / "provider"
    logs.mkdir(parents=True)
    (logs / f"events.mcp-launch-{'a' * 64}.log").write_text(
        json.dumps({"session_id": SESSION}), encoding="utf-8"
    )
    return project, home


def _payload(
    project: Path,
    *,
    tool: str = "Agent",
    tool_input: object | None = None,
    session: str = SESSION,
) -> dict[str, object]:
    """Build a production-shaped native subagent event.

    Before: the subprocess boundary requires a JSON PreToolUse object.
    During: the requested tool and input are combined with the toy project and
        provider session identifiers.
    After: the event is ready for either the literal settings command or hook
        process used by the tests.
    """
    return {
        "tool_name": tool,
        "tool_input": tool_input if tool_input is not None else {"prompt": "hola"},
        "cwd": str(project),
        "session_id": session,
    }


def _settings_command() -> str:
    """Read the exact guard command tracked in the motor settings.

    Before: settings contains the production PreToolUse entries.
    During: the unique entry mentioning the new guard is selected and its
        command field is extracted.
    After: the returned shell command is the same command used by Claude Code.
    """
    settings = json.loads(
        (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    matches = [
        entry
        for entry in settings["hooks"]["PreToolUse"]
        if "guard_co_agent_tool.py" in json.dumps(entry)
    ]
    assert len(matches) == 1
    return matches[0]["hooks"][0]["command"]


def _run_literal(
    payload: dict[str, object] | str, home: Path
) -> subprocess.CompletedProcess[str]:
    """Run the literal settings command through its shell boundary.

    Before: ``payload`` and the toy project represent one isolated launch.
    During: the settings command runs with the repository cwd, a 60-second
        timeout, and the synthetic provider home.
    After: the completed process exposes the production rc and output streams.
    """
    return subprocess.run(  # noqa: S602 - literal settings command is production path
        _settings_command(),
        shell=True,
        cwd=ROOT,
        input=payload if isinstance(payload, str) else json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=_env(home),
        timeout=60,
        check=False,
    )


def _hook_module(path: Path):
    """Load a hook copy for direct candidate-list assertions.

    Before: a toy motor contains the same hook source as the motor under test.
    During: importlib loads that source without changing the import path.
    After: the module's pure candidate formatter can be called with the toy root.
    """
    spec = importlib.util.spec_from_file_location("toy_guard_co_agent_tool", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _toy_motor(tmp_path: Path) -> Path:
    """Copy the hook's declared panel dependencies into a toy motor.

    Before: candidate rendering must be tested against an isolated motor.
    During: the hook, triaje hook, renderer, resolver, and complete agents.json
        are copied, then the toy panel is reduced to two reordered candidates.
    After: the returned motor has no dependency on live flight files.
    """
    motor = tmp_path / "motor"
    for relative in (
        ".agent/hooks/guard_co_agent_tool.py",
        ".agent/hooks/pretooluse_triaje_notice.py",
        "scripts/flight/render_asignaciones.py",
        "scripts/flight/resolver_asignacion.py",
        ".agent/config/agents.json",
    ):
        target = motor / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    agents_path = motor / ".agent" / "config" / "agents.json"
    agents = json.loads(agents_path.read_text(encoding="utf-8"))
    agents["asignaciones"]["co_subagentes"]["candidatos"] = [
        {"backend_key": "BA256", "orden": {"messageId": OWN_ORDER}},
        {"backend_key": "BA05", "cuenta": "gamsgo"},
    ]
    agents["asignaciones"]["co_subagentes"]["orden"] = {"messageId": PANEL_ORDER}
    agents_path.write_text(json.dumps(agents), encoding="utf-8")
    return motor


def _run_copy(
    hook: Path, payload: dict[str, object], home: Path
) -> subprocess.CompletedProcess[str]:
    """Run a copied hook directly against one synthetic provider home.

    Before: ``hook`` belongs to an isolated motor and ``payload`` names a toy
        project registry.
    During: the hook process receives JSON on stdin with the normal Python -B
        invocation and no inherited topology variables.
    After: its rc and streams are available for the fail-open or denial check.
    """
    return subprocess.run(
        [sys.executable, "-B", str(hook)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=hook.parents[2],
        env=_env(home),
        timeout=60,
        check=False,
    )


def _set_registry_value(project: Path, field: str, value: str) -> None:
    """Change one discriminator in the synthetic session registry.

    Before: the toy registry contains one active coordinator session.
    During: one requested top-level or session field is replaced and the JSON
        registry is rewritten in the temporary project.
    After: all other registry fields remain unchanged for the c-04 case.
    """
    path = project / ".agent/runtime/flight/v/session_registry.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if field == "orquestador_activo":
        data[field] = value
    else:
        data["sessions"][0][field] = value
    path.write_text(json.dumps(data), encoding="utf-8")


def _assert_denied(result: subprocess.CompletedProcess[str], tool: str) -> None:
    """Assert the complete fail-closed denial contract for one native tool.

    Before: ``result`` came from the literal settings command or a copied hook.
    During: rc, stdout, prefix, route, and exact native tool wording are checked.
    After: a passing result proves the hook actually denied the requested tool.
    """
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("WOT-2026-425a:")
    assert "delegate_task" in result.stderr
    assert f"herramienta nativa {tool}." in result.stderr


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("Agent", {"prompt": "hola"}),
        ("Task", {"prompt": "hola"}),
        ("Agent", {"subagent_type": "general-purpose"}),
        ("Agent", {"subagent_type": ["web-fetch"]}),
    ],
    ids=["agent_sin_tipo", "task", "general_purpose", "tipo_lista"],
)
def test_425a_c01_active_coordinator_is_denied(
    tmp_path: Path, tool: str, tool_input: object
) -> None:
    """c-01: an active coordinator is denied for Agent and Task launches.

    Before: the toy registry identifies the caller as the active coordinator.
    During: each payload is sent through the literal settings command.
    After: rc 2 has empty stdout and a WOT-2026-425a message naming the native
        tool and the delegate_task route.
    """
    project, home = _project(tmp_path)
    result = _run_literal(_payload(project, tool=tool, tool_input=tool_input), home)
    _assert_denied(result, tool)


def test_425a_c02_web_fetch_is_allowed(tmp_path: Path) -> None:
    """c-02: web-fetch remains allowed while another type is denied.

    Before: both events use the same active coordinator and toy flight.
    During: web-fetch and general-purpose are submitted through settings.
    After: web-fetch is silent rc 0, while general-purpose is denied rc 2.
    """
    project, home = _project(tmp_path)
    allowed = _run_literal(
        _payload(project, tool_input={"subagent_type": "web-fetch"}), home
    )
    denied = _run_literal(
        _payload(project, tool_input={"subagent_type": "general-purpose"}),
        home,
    )
    assert (allowed.returncode, allowed.stdout, allowed.stderr) == (0, "", "")
    _assert_denied(denied, "Agent")


def test_425a_c03_candidates_come_from_the_panel(tmp_path: Path) -> None:
    """c-03: candidate text comes from the two-entry toy assignment panel.

    Before: a copied motor has two reordered candidates and explicit toy orders.
    During: the copied hook renders the panel using its resolver and renderer.
    After: the complete hand-written string preserves candidate order and both
        effective orders.
    """
    motor = _toy_motor(tmp_path)
    hook = _hook_module(motor / ".agent" / "hooks" / "guard_co_agent_tool.py")
    assert hook._candidates(motor) == EXPECTED_PANEL


def test_425a_c03_denial_uses_the_panel_of_its_own_motor(tmp_path: Path) -> None:
    """c-03: a copied hook reports its own motor's panel.

    Before: the copied motor contains the two-entry toy panel and a toy project
        provides the active coordinator identity.
    During: the copied hook process evaluates a native Agent launch.
    After: rc 2 stderr ends in the exact panel string rendered by that motor.
    """
    motor = _toy_motor(tmp_path)
    project, home = _project(tmp_path / "flight")
    hook = motor / ".agent" / "hooks" / "guard_co_agent_tool.py"
    payload = _payload(project)
    result = _run_copy(hook, payload, home)
    _assert_denied(result, "Agent")
    assert result.stderr.endswith("en orden: " + EXPECTED_PANEL + "\n")


@pytest.mark.parametrize(
    "panel_state",
    ["json_roto", "sin_fichero", "sin_puesto"],
    ids=["json_roto", "sin_fichero", "sin_puesto"],
)
def test_425a_c03_unreadable_panel_still_denies(
    tmp_path: Path, panel_state: str
) -> None:
    """c-03: an unreadable panel still denies and explains the safe route.

    Before: the active coordinator fixture is valid while the toy agents panel
        is broken, absent, or missing ``co_subagentes``.
    During: the copied hook evaluates the native launch and catches panel-read
        failures at the denial boundary.
    After: rc 2 names delegate_task and ``no legibles`` without a traceback.
    """
    motor = _toy_motor(tmp_path)
    agents_path = motor / ".agent" / "config" / "agents.json"
    if panel_state == "json_roto":
        agents_path.write_text("{", encoding="utf-8")
    elif panel_state == "sin_fichero":
        agents_path.unlink()
    else:
        agents = json.loads(agents_path.read_text(encoding="utf-8"))
        del agents["asignaciones"]["co_subagentes"]
        agents_path.write_text(json.dumps(agents), encoding="utf-8")
    project, home = _project(tmp_path / "flight")
    result = _run_copy(
        motor / ".agent" / "hooks" / "guard_co_agent_tool.py", _payload(project), home
    )
    _assert_denied(result, "Agent")
    assert "no legibles" in result.stderr
    assert "agents.json" in result.stderr and "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "case",
    [
        "otra_sesion",
        "inactiva",
        "otro_rol",
        "codigo_no_activo",
        "otro_hilo",
        "sin_registro",
        "json_roto",
        "json_lista",
        "delegate_task",
    ],
    ids=[
        "otra_sesion",
        "inactiva",
        "otro_rol",
        "codigo_no_activo",
        "otro_hilo",
        "sin_registro",
        "json_roto",
        "json_lista",
        "delegate_task",
    ],
)
def test_425a_c04_nobody_else_is_blocked(tmp_path: Path, case: str) -> None:
    """c-04: no non-coordinator caller is blocked by the new guard.

    Before: the control fixture is a valid active coordinator and is checked
        first for every case except malformed stdin payloads.
    During: exactly one discriminator is changed for each parametrized case.
    After: every non-coordinator event returns rc 0 with both streams empty.
    """
    project, home = _project(tmp_path)
    base = _payload(project)
    if case not in {"json_roto", "json_lista"}:
        control = _run_literal(base, home)
        _assert_denied(control, "Agent")
    if case == "otra_sesion":
        base["session_id"] = "99999999-2222-4333-8444-555555555555"
    elif case == "inactiva":
        _set_registry_value(project, "status", "INACTIVA")
    elif case == "otro_rol":
        _set_registry_value(project, "role", "supervisora")
    elif case == "codigo_no_activo":
        _set_registry_value(project, "orquestador_activo", "CO-2")
    elif case == "otro_hilo":
        _set_registry_value(project, "threadId", "mcp:launch:" + "b" * 64)
    elif case == "sin_registro":
        (project / ".agent/runtime/flight/v/session_registry.json").unlink()
    elif case in {"json_roto", "json_lista"}:
        result = _run_literal("{" if case == "json_roto" else "[]", home)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        return
    else:
        base["tool_name"] = "mcp__t3-code__delegate_task"
    result = _run_literal(base, home)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_425a_c05_settings_entry_is_unique_last_and_canonical() -> None:
    """c-05: settings wires one canonical guard entry at the end.

    Before: the tracked settings file contains all PreToolUse hook entries.
    During: the new entry is compared with claude_guard_entry's canonical
        command and all other hook sections are searched for duplicates.
    After: exactly one final Agent|Task entry remains with no duplicate mention.
    """
    settings = json.loads(
        (ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    entries = settings["hooks"]["PreToolUse"]
    matches = [
        entry for entry in entries if "guard_co_agent_tool.py" in json.dumps(entry)
    ]
    assert len(matches) == 1
    entry = matches[0]
    entrypoint = ROOT / ".agent/hooks/claude_guard_entry.py"
    spec = importlib.util.spec_from_file_location(
        "claude_guard_entry_for_425a", entrypoint
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    expected = {
        "matcher": "Agent|Task",
        "hooks": [
            {
                "type": "command",
                "command": module.canonical_command_for("guard_co_agent_tool.py"),
            }
        ],
    }
    assert entries[-1] == expected
    assert entry == expected
    assert (
        sum(
            "guard_co_agent_tool.py" in json.dumps(value)
            for value in settings["hooks"].values()
        )
        == 1
    )
