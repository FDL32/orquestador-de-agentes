"""Block complete environment dumps submitted to the Bash hook.

Before: receive one Claude ``PreToolUse`` JSON payload on standard input.
During: validate the payload and inspect only its command string for complete
environment-dump forms, while allowing explicit name-only filters.
After: return zero for an allowed call, or exit two with one fixed diagnostic
that never contains the command or any environment value.

The guard also expands literal Python aliases, checks f-string/percent/format
materialization, recognizes Perl/Ruby/Node dump forms, unwraps common sudo and
xargs options, and normalizes absolute paths for known dump commands. Files and
heredocs remain outside this regex-only inspection surface. The
non-serializable ``json.dumps(os.environ)`` form is not treated as a leak.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from typing import Any


_PYTHON_DENY_PATTERNS = (
    re.compile(r"\bprint\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\b(?:str|repr)\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\bdict\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\bos\.environ\s*\.\s*(?:items|values|copy)\s*\("),
    re.compile(r"\{\s*\*\*\s*os\.environ\s*\}"),
    re.compile(r"\bjson\.dumps\s*\(\s*dict\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\{\s*os\.environ\s*\}"),
    re.compile(r"%\s*os\.environ(?!\s*[.\[])\b"),
    re.compile(r"\.format\s*\(\s*os\.environ\s*\)"),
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
    if re.search(
        r"\bawk\s+[^|]*-F\s*=?\s*['\"]?=\s*['\"]?[^|]*"
        r"\{\s*print\s+\$1\s*\}",
        normalized,
        re.IGNORECASE,
    ):
        return True
    if re.search(r"\bsed\s+['\"]?s/=\.\*//['\"]?(?:\s|$)", normalized):
        return True
    if re.search(
        r"\bgrep\s+[^|]*-o\s+['\"]?\^\[\^=\]\*['\"]?(?:\s|$)",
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


def _is_value_sink(stage: str) -> bool:
    """Detect pipeline consumers that preserve complete environment values.

    Before: ``stage`` is a pipeline stage before the first names-only filter.
    During: match known file/tee sinks without executing their arguments.
    After: return true only for a value-preserving sink.
    """
    return bool(
        re.search(r"\b(?:tee|Out-File|Set-Content|Add-Content)\b", stage, re.IGNORECASE)
    )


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
    for offset, stage in enumerate(downstream):
        if _is_name_filter(stage):
            return not any(
                _has_redirect(previous) or _is_value_sink(previous)
                for previous in downstream[:offset]
            )
    return False


def _normalize_stage(stage: str) -> str:
    """Remove harmless shell prefixes and one complete grouping wrapper.

    Before: ``stage`` is a shell stage that may have ``time``, ``exec``,
    ``command``, assignments, or a parenthesized command prefix.
    During: repeatedly remove only syntactic wrappers and assignments.
    After: return the command form used by the detector; no shell runs.
    """
    normalized = stage.strip()
    changed = True
    while changed:
        changed = False
        if normalized.startswith("(") and normalized.endswith(")"):
            normalized = normalized[1:-1].strip()
            changed = True
            continue
        prefix = re.match(r"^(?:time|exec|command)\s+", normalized, re.IGNORECASE)
        if prefix:
            normalized = normalized[prefix.end() :].lstrip()
            changed = True
            continue
        assignment = re.match(
            r"^[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|[^\s]+)\s+",
            normalized,
        )
        if assignment:
            normalized = normalized[assignment.end() :].lstrip()
            changed = True
    return normalized


def _wrapper_payload(command: str) -> str | None:
    """Extract a quoted payload from a shell-command wrapper.

    Before: ``command`` is one normalized stage.
    During: recognize Bash/sh/zsh, PowerShell and cmd payload switches.
    After: return the quoted payload or ``None`` without interpreting it.
    """
    for pattern in (
        r"(?:^|\s)(?:bash|sh|zsh)\s+-[A-Za-z]*c\s+(['\"])(.*?)\1",
        r"(?:^|\s)(?:pwsh|powershell)\s+-(?:command|c)\s+(['\"])(.*?)\1",
        r"(?:^|\s)cmd\s+/c\s+(['\"])(.*?)\1",
    ):
        match = re.search(pattern, command, re.IGNORECASE)
        if match:
            return match.group(2)
    for pattern in (
        r"(?:^|\s)(?:bash|sh|zsh)\s+-[A-Za-z]*c\s+(.+)$",
        r"(?:^|\s)(?:pwsh|powershell)\s+-(?:command|c)\s+(.+)$",
        r"(?:^|\s)cmd\s+/c\s+(.+)$",
    ):
        match = re.search(pattern, command, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    prefix = re.match(r"^(?:eval|sudo|xargs)\s+(.+)$", command, re.IGNORECASE)
    if prefix:
        payload = prefix.group(1).strip()
        wrapper = command.split(None, 1)[0].lower()
        if wrapper in {"sudo", "xargs"}:
            payload = _unwrap_wrapper_command(payload, wrapper)
            if payload is None:
                return None
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in "'\"":
            return payload[1:-1]
        return payload
    return None


def _substitution_payloads(command: str) -> list[str]:
    """Extract simple ``$(...)`` and backtick command substitutions.

    Before: ``command`` is shell text that is never executed by this guard.
    During: scan balanced dollar-parentheses and backtick pairs.
    After: return nested command payloads for recursive inspection.
    """
    payloads: list[str] = []
    index = 0
    while index < len(command):
        if command.startswith("$(", index):
            depth = 1
            cursor = index + 2
            while cursor < len(command) and depth:
                if command.startswith("$(", cursor):
                    depth += 1
                    cursor += 2
                    continue
                if command[cursor] == ")":
                    depth -= 1
                cursor += 1
            if depth == 0:
                payloads.append(command[index + 2 : cursor - 1])
                index = cursor
                continue
        if command[index] == "`":
            end = command.find("`", index + 1)
            if end >= 0:
                payloads.append(command[index + 1 : end])
                index = end + 1
                continue
        index += 1
    return payloads


def _env_option_dump(text: str) -> bool:
    """Detect env option forms that dump after changing the child environment.

    Before: ``text`` starts with ``env`` and may contain unset/chdir options.
    During: tokenize only the option prefix and require no command afterward.
    After: return true for dump-only forms; command-bearing forms are allowed.
    """
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        tokens = text.split()
    if not tokens or tokens[0].lower() not in {"env", "command"}:
        return False
    if tokens[0].lower() == "command":
        tokens = tokens[1:]
    if not tokens or tokens[0].lower() != "env":
        return False
    index = 1
    saw_option = False
    while index < len(tokens):
        token = tokens[index]
        if token in {"-u", "--unset", "-C", "--chdir"}:
            saw_option = True
            index += 2
            continue
        if re.match(r"^(?:-u|--unset=|-C|--chdir=)", token):
            saw_option = True
            index += 1
            continue
        break
    return saw_option and index == len(tokens)


def _python_dump(code: str) -> bool:
    """Detect complete ``os.environ`` materialization in Python ``-c`` code.

    Before: ``code`` is the argument supplied to a Python ``-c`` invocation.
    During: inspect deny-listed complete-materialization expressions only.
    After: return true for a dump form and never execute or import the code.
    """
    expanded = _expand_python_aliases(code)
    return any(pattern.search(expanded) for pattern in _PYTHON_DENY_PATTERNS)


def _expand_python_aliases(code: str) -> str:
    """Expand literal ``IDENT = os.environ`` aliases for Python matching.

    Before: ``code`` is a Python ``-c`` body that may assign an environment
    mapping to a simple identifier.
    During: replace only whole-word uses after each literal assignment.
    After: return matching-oriented text without executing or reading it.
    """
    expanded = code
    assignment = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*os\.environ(?!\s*[.\[])\b")
    offset = 0
    while True:
        match = assignment.search(expanded, offset)
        if not match:
            break
        alias = match.group(1)
        suffix_start = match.end()
        suffix = re.sub(
            rf"\b{re.escape(alias)}\b", "os.environ", expanded[suffix_start:]
        )
        expanded = expanded[:suffix_start] + suffix
        offset = suffix_start
    return expanded


def _interpreter_code(text: str, interpreter: str) -> str | None:
    """Extract one quoted ``-e`` body for a supported interpreter."""
    match = re.search(
        rf"\b{interpreter}(?:\.exe)?\b[^|;&]*?\s-e\s+(['\"])(.*?)\1",
        text,
        re.IGNORECASE,
    )
    return match.group(2) if match else None


def _split_interpreter_statements(code: str) -> list[str]:  # noqa: C901
    """Split interpreter code at top-level semicolons and newlines.

    Before: ``code`` is the quoted ``-e`` or ``-c`` body of Perl, Ruby, or
    Node, and may contain quoted strings or nested expressions.
    During: track quote state and balanced parentheses, brackets, and braces;
    split only on separators outside all of those constructs.
    After: return non-empty statement fragments for independent matching.
    """
    statements: list[str] = []
    start = 0
    quote: str | None = None
    escaped = False
    nesting: list[str] = []
    closing = {
        ")": "(",
        "]": "[",
        "}": "{",
    }
    for index, char in enumerate(code):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char in "([{":
            nesting.append(char)
            continue
        if char in ")]}":
            if nesting and nesting[-1] == closing[char]:
                nesting.pop()
            continue
        if char in ";\n" and not nesting:
            statements.append(code[start:index])
            start = index + 1
    statements.append(code[start:])
    return [statement for statement in statements if statement.strip()]


def _perl_dump(code: str) -> bool:
    """Detect Perl environment dumps while allowing ``keys %ENV``.

    Before: ``code`` is a Perl ``-e`` body that may contain several
    semicolon- or newline-separated statements.
    During: inspect each statement independently so a names-only statement
    cannot mask a value-dumping statement elsewhere in the body.
    After: return true only when one statement materializes ``%ENV``.
    """
    return any(
        re.search(r"%ENV\b", statement) and not re.search(r"\bkeys\s+%ENV\b", statement)
        for statement in _split_interpreter_statements(code)
    )


def _ruby_dump(code: str) -> bool:
    """Detect Ruby environment materialization while allowing ``ENV.keys``.

    Before: ``code`` is a Ruby ``-e`` body that may contain several
    semicolon- or newline-separated statements.
    During: inspect each statement independently so a names-only statement
    cannot mask a value-dumping statement elsewhere in the body.
    After: return true only when one statement materializes ``ENV``.
    """
    return any(
        not re.search(r"\bENV\.keys\b", statement)
        and (
            re.search(r"\b(?:puts|p|pp)\s+ENV(?!\s*[.\[])\b", statement)
            or re.search(r"\bENV\.to_h\b", statement)
        )
        for statement in _split_interpreter_statements(code)
    )


def _node_dump(code: str) -> bool:
    """Detect Node environment serialization while allowing object keys.

    Before: ``code`` is a Node ``-e`` body that may contain several
    semicolon- or newline-separated statements.
    During: inspect each statement independently so a names-only statement
    cannot mask a value-dumping statement elsewhere in the body.
    After: return true only when one statement materializes ``process.env``.
    """
    return any(
        not re.search(r"\bObject\.keys\s*\(\s*process\.env\s*\)", statement)
        and (
            re.search(r"\bconsole\.\w+\s*\(\s*process\.env\s*\)", statement)
            or re.search(r"\bJSON\.stringify\s*\(\s*process\.env\s*\)", statement)
        )
        for statement in _split_interpreter_statements(code)
    )


def _unwrap_wrapper_command(payload: str, wrapper: str) -> str | None:
    """Skip known wrapper options and return the wrapped command text."""
    try:
        tokens = shlex.split(payload, posix=True)
    except ValueError:
        tokens = payload.split()
    if not tokens:
        return None
    with_argument = {
        "sudo": {"-u", "--user", "-g", "--group", "-C", "--chdir", "-R", "--chroot"},
        "xargs": {
            "-E",
            "--eof",
            "-I",
            "--replace",
            "-L",
            "--max-lines",
            "-n",
            "--max-args",
        },
    }[wrapper]
    index = 0
    while index < len(tokens):
        item = tokens[index]
        if item == "--":
            index += 1
            break
        if not item.startswith("-") or item == "-":
            break
        if item in with_argument:
            index += 2
            continue
        if any(item.startswith(option + "=") for option in with_argument):
            index += 1
            continue
        index += 1
    return shlex.join(tokens[index:]) if index < len(tokens) else None


def _normalize_command_path(text: str) -> str:
    """Reduce absolute paths of recognized commands to their basenames."""
    return re.sub(
        r"^(?P<prefix>(?:command\s+)*)/(?:[^/\s]+/)*(?P<name>printenv|env|perl|ruby|node)\b",
        r"\g<prefix>\g<name>",
        text,
        flags=re.IGNORECASE,
    )


def _detect(command: str, depth: int = 0) -> str | None:  # noqa: C901
    """Find one blocked environment-dump pattern in a shell command.

    Before: ``command`` is a validated non-empty string.
    During: inspect command-list and pipeline stages, applying name-only
    exceptions locally to the stage that produces environment data.
    After: return a fixed diagnostic label or ``None`` when the call is safe.
    """
    if depth > 3:
        return None
    for nested in _substitution_payloads(command):
        if _detect(nested, depth + 1):
            return "nested command"
    for fragment in _split_commands(command):
        stages = _split_pipeline(fragment)
        for index, stage in enumerate(stages):
            text = _normalize_stage(stage)
            text = _normalize_command_path(text)
            payload = _wrapper_payload(text)
            if (
                payload
                and _detect(payload, depth + 1)
                and not _allows_name_filter(stages, index)
            ):
                return "shell wrapper"
            if re.match(r"^(?:declare\s+-p|export\s+-p)(?:\s|$|[12]?>)", text):
                return "shell environment options"
            if re.match(
                r"^(?:command\s+)?printenv(?:\s|$|[12]?>)", text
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
            if _env_option_dump(text):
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
            perl_code = _interpreter_code(text, "perl")
            if perl_code is not None and _perl_dump(perl_code):
                return "perl %ENV"
            ruby_code = _interpreter_code(text, "ruby")
            if ruby_code is not None and _ruby_dump(ruby_code):
                return "ruby ENV"
            node_code = _interpreter_code(text, "node")
            if node_code is not None and _node_dump(node_code):
                return "node process.env"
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
