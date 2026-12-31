"""Emit an informational notice before a covered memory write.

Before: Claude Code supplies a JSON PreToolUse envelope and this hook must
    remain independent of the memory contents and of hook configuration.
During: candidate paths are normalized, covered destinations are identified,
    and the single receipt extension point is consulted.
After: a missing receipt yields one informational notice; every other case is
    silent and successful.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


SUPPORTED_TOOLS = {"Write", "Edit", "MultiEdit"}
NOTICE = (
    "Aviso informativo: antes de guardar un aprendizaje, lee el procedimiento "
    "prompts/memory_upload.md del motor. Este aviso no bloquea la operacion."
)
CHECK_TIMEOUT_S = 10


def _normalize_path(value: object, cwd: object = None) -> Path | None:
    """Normalize an absolute path or a relative path with an absolute cwd.

    Before: value may be any JSON value and cwd may be absent or malformed.
    During: absolute values are retained and relative values use only an
        absolute textual cwd, then Path.resolve(strict=False) is applied.
    After: a normalized Path is returned, or None for invalid input/errors.
    """
    if not isinstance(value, (str, Path)) or not value:
        return None
    try:
        candidate = Path(value)
        if not candidate.is_absolute():
            if not isinstance(cwd, str) or not cwd or not Path(cwd).is_absolute():
                return None
            candidate = Path(cwd) / candidate
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _candidate_paths(tool_input: dict[str, Any], payload: dict[str, Any]) -> list[Path]:
    """Extract and normalize all route candidates from a tool input object.

    Before: payload contains a validated dictionary and tool_input is an object.
    During: file_path, path, and MultiEdit file_path entries are considered in
        their contract order, with invalid entries skipped.
    After: only successfully normalized paths are returned.
    """
    values: list[object] = []
    for key in ("file_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            values.append(value)
            break
    else:
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            values.extend(
                edit["file_path"]
                for edit in edits
                if isinstance(edit, dict)
                and isinstance(edit.get("file_path"), str)
                and edit["file_path"]
            )
    cwd = payload.get("cwd")
    result: list[Path] = []
    for value in values:
        normalized: Path | None = None
        try:
            normalized = _normalize_path(value, cwd)
        except Exception:
            normalized = None
        if normalized is not None:
            result.append(normalized)
    return result


def _is_private_memory(file_path: Path) -> bool:
    """Check whether a path is private memory in the active Claude config.

    Before: file_path is already normalized and may belong to any project.
    During: the resolved projects root and file path are compared by relative
        components, requiring a project, memory component, and child path.
    After: true only for the configured private-memory layout.
    """
    try:
        config_value = os.environ.get("CLAUDE_CONFIG_DIR")
        config = Path(config_value) if config_value else Path.home() / ".claude"
        projects = config.joinpath("projects").resolve(strict=False)
        relative = file_path.relative_to(projects)
        parts = relative.parts
        return len(parts) >= 3 and Path(parts[1]) == Path("memory")
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def _is_portable_memory(file_path: Path) -> bool:
    """Check the two portable observation layouts at any filesystem root.

    Before: file_path is a resolved candidate path.
    During: exact path components identify the live observations file or its
        archive, whose filename is checked with the archive pattern.
    After: true only for the declared portable-memory observation destinations.
    """
    try:
        parts = file_path.parts
        if len(parts) >= 4 and Path(*parts[-4:]) == Path(
            ".agent/runtime/memory/observations.jsonl"
        ):
            return True
        return (
            len(parts) >= 5
            and Path(*parts[-5:-1]) == Path(".agent/runtime/memory/archive")
            and fnmatch.fnmatch(parts[-1], "observations.*.jsonl")
        )
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def receipt_present(repo_root: Path, file_path: Path, payload: dict) -> bool:
    """Return whether the checker accepts the matching route receipt.

    Before: repo_root, file_path, and the complete decoded envelope are given.
    During: an existing receipt is checked in a bounded subprocess using the
        decoded envelope reserialized as JSON; every failure is fail-open for
        the write notice.
    After: true only when the checker exits zero, and this hook never raises.
    """
    try:
        normalized = _normalize_path(file_path)
        if normalized is None:
            return False
        digest = hashlib.sha256(str(normalized).encode("utf-8")).hexdigest()[:16]
        receipt = (
            repo_root / ".agent" / "runtime" / "memory" / "receipts" / f"{digest}.json"
        )
        if not receipt.is_file():
            return False
        checker = (
            Path(__file__).resolve().parents[2]
            / "scripts"
            / "check_memory_admission.py"
        )
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(checker),
                "--check",
                "--repo-root",
                str(repo_root),
                "--file-path",
                str(normalized),
            ],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def notice_for_payload(data: bytes, repo_root: Path) -> str | None:
    """Calculate one preventive notice for a PreToolUse envelope.

    Before: data is the raw JSON envelope and repo_root owns the receipt tree.
    During: supported tools and all route candidates are checked fail-open;
        receipt_present is the sole receipt call site and receives the envelope.
    After: the notice text is returned for one uncovered route, otherwise None.
    """
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            return None
        if payload.get("tool_name") not in SUPPORTED_TOOLS:
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None
        for file_path in _candidate_paths(tool_input, payload):
            covered = False
            has_receipt = False
            try:
                covered = _is_private_memory(file_path) or _is_portable_memory(
                    file_path
                )
                if covered:
                    has_receipt = receipt_present(repo_root, file_path, payload)
            except Exception:
                covered = False
            if covered and not has_receipt:
                return NOTICE
    except Exception:
        return None
    return None


def main() -> int:
    """Read one envelope and emit the compact informational hook response.

    Before: stdin may be empty, malformed, or unavailable.
    During: input, route calculation, and output are contained in a fail-open
        boundary using the current working directory as repo_root.
    After: the process returns zero and prints either nothing or one JSON object.
    """
    try:
        data = sys.stdin.buffer.read()
        notice = notice_for_payload(data, Path.cwd())
        if notice is None:
            return 0
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "additionalContext": notice,
                    }
                },
                ensure_ascii=True,
                separators=(",", ":"),
            )
        )
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
