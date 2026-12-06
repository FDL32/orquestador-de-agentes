"""Block complete environment dumps submitted to the Bash hook.

Before: receive one Claude ``PreToolUse`` JSON payload on standard input.
During: validate the payload and inspect only its command string for complete
environment-dump forms, while allowing explicit name-only filters.
After: return zero for an allowed call, or exit two with one fixed diagnostic
that never contains the command or any environment value.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any


_PYTHON_DENY_PATTERNS = (
    re.compile(r"\bprint\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\bdict\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\bos\.environ\s*\.\s*(?:items|values|copy)\s*\("),
    re.compile(r"\{\s*\*\*\s*os\.environ\s*\}"),
    re.compile(r"\bjson\.dumps\s*\(\s*dict\s*\(\s*os\.environ\s*\)"),
)


def _fail(pattern: str) -> int:
    """Return the stable fail-closed result without exposing input data.

    Before: ``pattern`` is a fixed detector label selected by this module.
    During: write one constant-shaped diagnostic to standard error.
    After: raise ``SystemExit(2)`` so direct and subprocess callers agree.
    """
    print(f"guard_bash_env_dump: blocked env dump ({pattern})", file=sys.stderr)
    raise SystemExit(2)


def _read_payload() -> dict[str, Any]:
    """Read and validate the Claude hook payload, failing closed on shape errors.

    Before: standard input contains JSON from a PreToolUse invocation.
    During: decode it and require a non-empty ``tool_input.command`` string.
    After: return the validated mapping without reading any filesystem input.
    """
    try:
        raw = (
            sys.stdin.buffer.read()
            if hasattr(sys.stdin, "buffer")
            else sys.stdin.read()
        )
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return _fail("invalid payload")
    if not isinstance(data, dict):
        return _fail("invalid payload")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return _fail("invalid payload")
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return _fail("invalid payload")
    return data


def _split_commands(command: str) -> list[str]:  # noqa: C901
    """Split shell command lists outside quoted strings.

    Before: ``command`` is the unmodified Bash/PowerShell command text.
    During: track shell quotes and split only at command-list operators.
    After: return simple-command fragments suitable for conservative matching.
    """
    result: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
            index += 1
            continue
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if command.startswith("&&", index) or command.startswith("||", index):
            result.append(command[start:index])
            index += 2
            start = index
            continue
        if char in ";\n":
            result.append(command[start:index])
            index += 1
            start = index
            continue
        index += 1
    result.append(command[start:])
    return result


def _split_pipeline(fragment: str) -> list[str]:  # noqa: C901
    """Split one command list fragment at single pipeline operators.

    Before: ``fragment`` contains one command-list item.
    During: preserve quoted pipes and ignore ``||`` as a pipeline boundary.
    After: return the pipeline stages in their original text form.
    """
    result: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    for index, char in enumerate(fragment):
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
            continue
        if quote == "'":
            if char == "'":
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "|":
            previous = fragment[index - 1] if index else ""
            following = fragment[index + 1] if index + 1 < len(fragment) else ""
            if previous != "|" and following != "|":
                result.append(fragment[start:index])
                start = index + 1
    result.append(fragment[start:])
    return result


def _is_name_filter(stage: str) -> bool:
    """Recognize a pipeline stage that projects environment names only.

    Before: ``stage`` is one pipeline stage after a dump command.
    During: match ``cut -d= -f1`` or PowerShell ``Select-Object Name`` forms.
    After: return whether the stage removes every environment value.
    """
    normalized = stage.strip()
    if re.search(
        r"\bcut\s+[^|]*-d\s*['\"]?\s*=\s*['\"]?\s+"
        r"[^|]*-f\s*(?:=\s*)?1(?:\s|$)",
        normalized,
    ):
        return True
    return bool(
        re.search(
            r"\b(?:Select-Object|select)\s+(?:-ExpandProperty\s+)?Name(?:\s|$)",
            normalized,
            re.IGNORECASE,
        )
    )


def _has_redirect(text: str) -> bool:
    """Detect shell redirection in a producer stage.

    Before: ``text`` is one unquoted pipeline stage containing a dump source.
    During: match output redirects without interpreting or opening their target.
    After: return true for ``>``, ``>>``, ``1>`` or ``2>`` sinks.
    """
    return bool(re.search(r"(?<![<])(?:>>|(?<!\d)>|[12]>)", text))


def _allows_name_filter(stages: list[str], index: int) -> bool:
    """Allow a dump only when every downstream stage projects names only.

    Before: ``stages`` is one shell pipeline and ``index`` is its dump source.
    During: reject redirects and every downstream consumer except known name
    filters, so ``tee`` and ``Out-File`` cannot preserve values.
    After: return true only for an explicit names-only pipeline.
    """
    if _has_redirect(stages[index]):
        return False
    downstream = stages[index + 1 :]
    return bool(downstream) and all(_is_name_filter(stage) for stage in downstream)


def _python_dump(code: str) -> bool:
    """Detect complete ``os.environ`` materialization in Python ``-c`` code.

    Before: ``code`` is the argument supplied to a Python ``-c`` invocation.
    During: inspect deny-listed complete-materialization expressions only.
    After: return true for a dump form and never execute or import the code.
    """
    return any(pattern.search(code) for pattern in _PYTHON_DENY_PATTERNS)


def _detect(command: str) -> str | None:  # noqa: C901
    """Find one blocked environment-dump pattern in a shell command.

    Before: ``command`` is a validated non-empty string.
    During: inspect command-list and pipeline stages, applying name-only
    exceptions locally to the stage that produces environment data.
    After: return a fixed diagnostic label or ``None`` when the call is safe.
    """
    for fragment in _split_commands(command):
        stages = _split_pipeline(fragment)
        for index, stage in enumerate(stages):
            text = stage.strip()
            if re.match(
                r"^(?:command\s+)?printenv(?:\s|$)", text
            ) and not _allows_name_filter(stages, index):
                return "printenv"
            if re.match(r"^(?:command\s+)?set\s*(?:>>|[12]?>)", text):
                return "set"
            if re.match(r"^(?:command\s+)?set\s*$", text) and not _allows_name_filter(
                stages, index
            ):
                return "set"
            if re.match(r"^(?:command\s+)?env\s*(?:>>|[12]?>)", text):
                return "env"
            if re.match(r"^(?:command\s+)?env\s+(?:-0|--null)\s*$", text):
                return "env"
            if re.match(r"^(?:command\s+)?env\s*$", text) and not _allows_name_filter(
                stages, index
            ):
                return "env"
            if re.match(
                r"^Get-ChildItem\s+Env:\s*$", text, re.IGNORECASE
            ) and not _allows_name_filter(stages, index):
                return "Get-ChildItem Env:"
            if re.match(r"^Get-ChildItem\s+Env:\s*(?:>>|[12]?>)", text, re.IGNORECASE):
                return "Get-ChildItem Env:"
            python_match = re.search(
                r"\b(?:python(?:\d+(?:\.\d+)?)?(?:\.exe)?|py)\b[^|;&]*?\s-c\s+([\"'])(.*?)\1",
                text,
                re.IGNORECASE,
            )
            if python_match and _python_dump(python_match.group(2)):
                return "python os.environ"
    return None


def main(argv: list[str] | None = None) -> int:
    """Apply the Bash environment-dump policy to one PreToolUse payload.

    Before: stdin supplies the Claude hook JSON object.
    During: validate it, ignore non-Bash tools, and inspect only the command.
    After: return zero for allowed commands or fail closed with exit two.
    """
    del argv
    data = _read_payload()
    if data.get("tool_name") != "Bash":
        return 0
    pattern = _detect(data["tool_input"]["command"])
    return _fail(pattern) if pattern else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(2) from None
