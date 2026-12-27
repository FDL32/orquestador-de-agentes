#!/usr/bin/env python3
"""Deny the native Agent/Task tools to the active coordinator (WOT-2026-425a).

Before: a PreToolUse payload arrives on stdin.
During: the shared coordinator predicate decides; ``web-fetch`` is let through
because a coordinator session has no other way to read a web page.
After: rc 2 with the current ``co_subagentes`` candidates on stderr when the
caller is the active coordinator; rc 0 and no output otherwise.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


DENIED_TOOLS = {"Agent", "Task"}
ALLOWED_SUBAGENTS = {"web-fetch"}
MOTOR_ROOT = Path(__file__).resolve().parents[2]


def _load(path: Path, name: str):
    """Load one sibling motor module from an explicit filesystem path.

    Before: ``path`` names a module needed to render the current assignment panel.
    During: importlib creates and executes an isolated module specification.
    After: the loaded module is returned, or the import exception reaches the
        caller's fail-open boundary.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _candidates(motor_root: Path) -> str:
    """List the current co_subagentes panel in declaration order.

    Before: ``motor_root`` identifies the motor whose assignments are active.
    During: the renderer and resolver load agents.json and compute each
        candidate description plus its effective user order.
    After: one complete semicolon-separated panel string is returned; any
        unreadable panel becomes a concise diagnostic instead of an exception.
    """
    try:
        flight = motor_root / "scripts" / "flight"
        render = _load(flight / "render_asignaciones.py", "render_for_co_agent")
        resolver = _load(flight / "resolver_asignacion.py", "resolver_for_co_agent")
        document, posts = resolver.load_declaration(
            motor_root / ".agent" / "config" / "agents.json"
        )
        keys = document["ensemble_registry"]["backend_keys"]
        post = posts["co_subagentes"]
        return "; ".join(
            f"{render._description(item, keys, resolver)} "
            f"(orden {resolver.effective_orden(post, item)})"
            for item in post["candidatos"]
        )
    except Exception as exc:
        return f"no legibles ({type(exc).__name__}); lee co_subagentes en agents.json"


def main() -> int:
    """Read one PreToolUse payload and fail-open outside the active coordinator.

    Before: stdin may contain malformed data or a tool unrelated to Agent/Task.
    During: the active-coordinator predicate and the panel are evaluated only
        for a native subagent launch; ``web-fetch`` remains the sole exception.
    After: rc 2 names the delegate_task route and panel candidates for a denied
        launch. Broken payloads deliberately return rc 0 with empty stdout and
        stderr so sessions the hook cannot understand are not stranded.
    """
    try:
        payload = json.load(sys.stdin)
        if (
            not isinstance(payload, dict)
            or payload.get("tool_name") not in DENIED_TOOLS
        ):
            return 0
        tool_input = payload.get("tool_input")
        kind = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
        if isinstance(kind, str) and kind in ALLOWED_SUBAGENTS:
            return 0
        notice = _load(
            Path(__file__).with_name("pretooluse_triaje_notice.py"),
            "notice_for_co_agent",
        )
        if not notice._is_active_coordinator(payload):
            return 0
    except Exception:
        return 0
    print(
        "WOT-2026-425a: la coordinadora activa no usa la herramienta nativa "
        f"{payload['tool_name']}. Lanza el subagente con delegate_task. "
        f"Candidatos de co_subagentes, en orden: {_candidates(MOTOR_ROOT)}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
