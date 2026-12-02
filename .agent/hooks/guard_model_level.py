#!/usr/bin/env python3
"""PreToolUse gate for model dispatches (WOT-2026-221f).

Before: receive one of the project dispatch payloads and its project root.
During: validate the payload, registry, table authorization, and model policy.
After: return 0 for an accepted or unverified dispatch, otherwise return 2.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


EXPECTED_MATCHERS = {
    "mcp__t3-code__delegate_task",
    "mcp__t3-code__t3_thread_launch",
    "mcp__t3-code__t3_thread_configure",
}
STRICT_FAMILIES = {"nan", "opencode", "opencode-go"}
LEVEL_ORDER = {"base": 0, "medio": 1, "alto": 2, "premium": 3}
UUID36_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _root_from_cwd() -> Path:
    """Resolve the nearest project root.

    Before: start at the current directory and its parents.
    During: choose the first directory containing the project marker.
    After: return a usable root even when no marker exists.
    """
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".claude").is_dir():
            return candidate
    return current


def _inactive(reason: str) -> int:
    """Report that the hook cannot verify the dispatch.

    Before: receive a diagnostic describing the unavailable verification path.
    During: emit the diagnostic through both hook output channels.
    After: return the fail-closed inactive status used by the project shim.
    """
    message = f"HOOK INACTIVE: {reason}"
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _reject(reason: str) -> int:
    """Reject a dispatch that violates the model policy.

    Before: receive the policy reason that caused rejection.
    During: emit a retry instruction without trusting caller-supplied metadata.
    After: return the hook rejection status.
    """
    instruction = (
        "Revalida con una asignacion autorizada y repite el dispatch; "
        "el hook no verifica el almacen de mensajes."
    )
    message = f"nivel-no-autorizado: {reason}. {instruction}"
    print(json.dumps({"additionalContext": message}))
    print(message, file=sys.stderr)
    return 2


def _settings_active(root: Path, tool_name: str) -> bool:
    """Check the exact project hook matcher for the received tool.

    Before: receive a project root and one recognized matcher name.
    During: inspect only the matching PreToolUse group and its commands.
    After: return whether that exact matcher invokes this guard.
    """
    try:
        data = json.loads(
            (root / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        groups = (data.get("hooks") or {}).get("PreToolUse", [])
        if not isinstance(groups, list):
            return False
        for group in groups:
            if not isinstance(group, dict) or group.get("matcher") != tool_name:
                continue
            hooks = group.get("hooks", [])
            if not isinstance(hooks, list):
                continue
            if any(
                isinstance(hook, dict)
                and "guard_model_level.py" in str(hook.get("command", ""))
                for hook in hooks
            ):
                return True
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError):
        return False
    return False


def family(model: str) -> str:
    """Return the normalized model family prefix.

    Before: receive a non-empty model string.
    During: strip surrounding whitespace and split at the first slash.
    After: return the case-folded family token.
    """
    return model.strip().split("/", 1)[0].casefold()


def extract_target(tool_name: str, tool_input: object) -> dict | None:
    """Extract a validated model target from the tool-specific payload.

    Before: receive a recognized tool name and an untrusted tool input object.
    During: read ``target`` for delegate_task or ``modelSelection`` for the two
    thread tools, rejecting malformed container or model types as unverified.
    After: return a target containing a non-empty string model, or ``None``.
    """
    if not isinstance(tool_input, dict):
        return None
    if tool_name == "mcp__t3-code__delegate_task":
        target = tool_input.get("target")
    elif tool_name in {
        "mcp__t3-code__t3_thread_launch",
        "mcp__t3-code__t3_thread_configure",
    }:
        model_selection = tool_input.get("modelSelection")
        if not isinstance(model_selection, dict):
            return None
        target = {
            "providerInstanceId": model_selection.get("instanceId")
            or model_selection.get("provider"),
            "model": model_selection.get("model"),
        }
    else:
        return None
    if not isinstance(target, dict):
        return None
    model = target.get("model")
    if not isinstance(model, str) or not model.strip():
        return None
    return target


def matching_entries(backend_keys: dict, model: str) -> list[dict]:
    """Find every active registry entry whose model exactly matches.

    Before: receive the validated backend-key mapping and model string.
    During: ignore provider instance and retain active entries by model only.
    After: return all matching entry dictionaries for policy aggregation.
    """
    return [
        entry
        for entry in backend_keys.values()
        if isinstance(entry, dict)
        and entry.get("status") == "active"
        and entry.get("model") == model
    ]


def worst_level(entries: list[dict]) -> str | None:
    """Return the most restrictive known level among matching entries.

    Before: receive the active entries for one model.
    During: flatten ``niveles`` or the legacy ``nivel`` and rank known values.
    After: return the highest known level, or ``None`` when none is known.
    """
    levels = []
    for entry in entries:
        values = entry.get("niveles") or [entry.get("nivel")]
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            levels.extend(level for level in values if level in LEVEL_ORDER)
    return max(levels, key=LEVEL_ORDER.get) if levels else None


def table_authorizes(asignaciones: dict, entry_codes: set[str]) -> bool:
    """Check for a candidate linked to a matching entry by its own UUID36.

    Before: receive assignments and the active registry codes for one model.
    During: inspect both candidate code fields and require an ordered UUID36.
    After: return true only for a valid table authorization.
    """
    for puesto in asignaciones.values():
        if not isinstance(puesto, dict):
            continue
        candidates = puesto.get("candidatos", [])
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            code = candidate.get("backend_key") or candidate.get("registro_backend_key")
            if code not in entry_codes:
                continue
            order = candidate.get("orden") or {}
            if not isinstance(order, dict):
                continue
            message_id = order.get("messageId")
            if isinstance(message_id, str) and UUID36_RE.fullmatch(message_id):
                return True
    return False


def _load_registry(root: Path) -> tuple[dict, dict] | None:
    """Load the minimal registry surfaces required by this guard.

    Before: receive the resolved project root.
    During: load agents.json and validate a non-empty backend-key mapping.
    After: return backend keys and assignments, or ``None`` on invalid input.
    """
    try:
        config = json.loads(
            (root / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
        )
        registry = config.get("ensemble_registry")
        backend_keys = (
            registry.get("backend_keys") if isinstance(registry, dict) else None
        )
        asignaciones = config.get("asignaciones", {})
        if not isinstance(backend_keys, dict) or not backend_keys:
            return None
        if not isinstance(asignaciones, dict):
            return None
        return backend_keys, asignaciones
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        return None


def main() -> int:
    """Run the fail-closed model dispatch policy.

    Before: receive the Claude PreToolUse JSON payload on standard input.
    During: validate the matching tool, target, registry, model level, table
    authorization, and same-provider paid-access rule.
    After: return 0 for accepted or unverified inputs and 2 for rejection.
    """
    root = _root_from_cwd()
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError, UnicodeError):
        return _inactive("entrada JSON ilegible")
    if not isinstance(payload, dict):
        return _inactive("entrada JSON no es un objeto")
    tool_name = payload.get("tool_name")
    if tool_name not in EXPECTED_MATCHERS:
        return _inactive("matcher no reconocido")
    if not _settings_active(root, tool_name):
        return _inactive("settings.json ausente, invalido o matcher mutado")
    target = extract_target(tool_name, payload.get("tool_input"))
    if target is None:
        print(
            json.dumps(
                {
                    "additionalContext": "NO VERIFICADO: destino no explicito; se permite."
                }
            )
        )
        return 0
    loaded = _load_registry(root)
    if loaded is None:
        return _inactive("agents.json no carga")
    backend_keys, asignaciones = loaded
    model = target["model"]
    entries = matching_entries(backend_keys, model)
    entry_codes = {code for code, entry in backend_keys.items() if entry in entries}
    authorized = table_authorizes(asignaciones, entry_codes)
    if family(model) in STRICT_FAMILIES:
        level = worst_level(entries)
        if level not in {"base", "medio"} and not authorized:
            return _reject("nivel no autorizado")
    provider_instance = target.get("providerInstanceId")
    backend = (
        provider_instance.split("_", 1)[0] if isinstance(provider_instance, str) else ""
    )
    if (
        any(
            entry.get("backend") == backend and entry.get("acceso") == "externo_pago"
            for entry in entries
        )
        and not authorized
    ):
        return _reject("acceso-externo-pago")
    print(json.dumps({"additionalContext": "nivel autorizado"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
