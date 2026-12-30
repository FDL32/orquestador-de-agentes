"""Census and behavior checks for Git repository-substituting environments.

Before: the tested scripts may inherit variables that redirect Git away from
their explicit repository paths.
During: the tests exercise real toy repositories and scan the approved source
tree for literal init/clone sites.
After: the repository identity is isolated, the static census is complete, and
the PowerShell launcher has matching removal and restoration guards.
"""

from __future__ import annotations

import ast
import importlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from scripts.prefix_resolver import (
    _GIT_REPO_SUBSTITUTING_ENV,
    _git_env_without_repo_identity,
)


_KNOWN_SITES = {
    ("scripts/flight/build_ticket.py", "_clone_at_tip"): (1, "g-01/g-02"),
    ("scripts/flight/start_ticket.py", "_clone_at_tip"): (1, "g-01/g-02"),
    ("scripts/flight/nightly_copy.py", "copia_repo"): (1, "480u; test_nightly_copy.py"),
    ("scripts/flight/nightly_copy.py", "recupera"): (1, "480u; test_nightly_copy.py"),
    ("scripts/probe_landed_guard_unpushed.py", "build_repo"): (2, "g-01"),
    (
        "scripts/probe_sandbox_git_ascension.py",
        "_build_parent",
    ): (1, "g-01"),
    (
        "scripts/probe_sandbox_git_ascension.py",
        "_build_fixture",
    ): (1, "g-01"),
    (
        "scripts/check_guard_denominator_policy.py",
        "_run_probe",
    ): (1, "201b; tests/unit/test_check_guard_denominator_policy.py"),
    ("scripts/sandbox_launcher.ps1", "Cmd-Clone"): (1, "g-04/g-06"),
}


def _run_git(
    arguments: list[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run Git with the repository-substituting environment removed.

    Before: arguments identify one operation on a toy repository.
    During: invokes Git with an explicit sanitized environment and captured text.
    After: returns the complete subprocess result without changing process env.
    """
    return subprocess.run(
        ["git", *arguments],
        cwd=str(cwd) if cwd is not None else None,
        env=_git_env_without_repo_identity(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _git_ok(arguments: list[str], cwd: Path | None = None) -> str:
    """Run Git and return stdout after requiring a successful toy operation.

    Before: arguments are a deterministic command used to build or inspect a toy repo.
    During: delegates to the sanitized Git runner and checks its return code.
    After: returns stripped stdout or raises an assertion with stderr.
    """
    result = _run_git(arguments, cwd)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_repo(root: Path, name: str) -> tuple[Path, str]:
    """Create a two-commit toy repository before any redirecting vars are set.

    Before: root is a pytest temporary directory and name is a local child name.
    During: initializes main and makes two commits with explicit Git identity.
    After: returns the repo path and its second commit hash.
    """
    repo = root / name
    repo.mkdir(parents=True)
    _git_ok(["init", "-b", "main"], repo)
    (repo / "one.txt").write_text("one\n", encoding="utf-8")
    _git_ok(["add", "-A"], repo)
    _git_ok(
        [
            "-c",
            "user.name=Toy User",
            "-c",
            "user.email=toy@example.com",
            "commit",
            "-m",
            "one",
        ],
        repo,
    )
    (repo / "two.txt").write_text("two\n", encoding="utf-8")
    _git_ok(["add", "-A"], repo)
    _git_ok(
        [
            "-c",
            "user.name=Toy User",
            "-c",
            "user.email=toy@example.com",
            "commit",
            "-m",
            "two",
        ],
        repo,
    )
    return repo, _git_ok(["rev-parse", "HEAD"], repo)


def _add_commit(repo: Path, name: str, content: str) -> str:
    """Add one explicitly identified commit to a toy repository.

    Before: repo is an existing toy checkout and name is a relative file name.
    During: writes, stages, and commits the requested content using -c identity.
    After: returns the new HEAD hash.
    """
    (repo / name).write_text(content, encoding="utf-8")
    _git_ok(["add", "-A"], repo)
    _git_ok(
        [
            "-c",
            "user.name=Toy User",
            "-c",
            "user.email=toy@example.com",
            "commit",
            "-m",
            name,
        ],
        repo,
    )
    return _git_ok(["rev-parse", "HEAD"], repo)


def _foreign_snapshot(repo: Path) -> dict[str, Any]:
    """Capture the foreign repository bytes and Git-visible state.

    Before: repo is a regular toy checkout with at least two commits.
    During: reads config and HEAD bytes and records rc/stdout for three Git views.
    After: returns a comparable immutable-state description for before/after checks.
    """
    commands = {
        "log": ["log", "--all", "--format=%H %s"],
        "refs": ["for-each-ref"],
        "index": ["ls-files", "-s"],
    }
    views: dict[str, tuple[int, str]] = {}
    for key, arguments in commands.items():
        result = _run_git(arguments, repo)
        views[key] = (result.returncode, result.stdout)
    return {
        "config": (repo / ".git" / "config").read_bytes(),
        "head": (repo / ".git" / "HEAD").read_bytes(),
        "views": views,
    }


def _set_redirecting_env(monkeypatch: pytest.MonkeyPatch, foreign: Path) -> None:
    """Point every repository-substituting variable at an existing toy repo.

    Before: foreign and its .git directory already exist, and no test repo is created later.
    During: sets exactly the ten redirecting names plus one retained Git marker and ceiling.
    After: the process environment contains the hostile-looking but test-local values.
    """
    values = {
        name: str(foreign / ".git" if name.endswith("_FILE") else foreign)
        for name in _GIT_REPO_SUBSTITUTING_ENV
    }
    values["GIT_DIR"] = str(foreign / ".git")
    values["GIT_INDEX_FILE"] = str(foreign / ".git" / "index")
    values["GIT_CONFIG"] = str(foreign / ".git" / "config")
    values["GIT_CEILING_DIRECTORIES"] = str(foreign.parent)
    values["GIT_REPO_INVENTED_FOR_201C"] = str(foreign)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def _import_modules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Import the four route-launched modules after isolating sys.path mutation.

    Before: monkeypatch is active and module imports have not been performed by this test.
    During: copies sys.path before importing modules that bootstrap their repository root.
    After: returns the four modules keyed by their source basename.
    """
    monkeypatch.setattr(sys, "path", list(sys.path))
    return {
        "build": importlib.import_module("scripts.flight.build_ticket"),
        "start": importlib.import_module("scripts.flight.start_ticket"),
        "landed": importlib.import_module("scripts.probe_landed_guard_unpushed"),
        "ascension": importlib.import_module("scripts.probe_sandbox_git_ascension"),
    }


def _fake_runner(calls: list[tuple[list[str], dict[str, str] | None]], tip: str):
    """Return a subprocess-compatible runner that records every environment.

    Before: calls is an empty recording list and tip is the desired fake HEAD.
    During: records argv and env and returns successful text output containing tip.
    After: returns the runner and leaves all process variables untouched.
    """

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(command), kwargs.get("env")))
        return subprocess.CompletedProcess(command, 0, stdout=f"{tip}\n", stderr="")

    return run


def _constant_strings(node: ast.AST) -> list[str]:
    """Collect string constants below one AST expression.

    Before: node is an AST expression from a Python source file.
    During: recursively visits child expressions and records exact string constants.
    After: returns all discovered strings in source order.
    """
    return [
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]


def _first_is_git(node: ast.AST) -> bool:
    """Return whether an argv expression denotes a Git executable.

    Before: node is the first element of a list or tuple literal.
    During: accepts Git names, Git-ending paths, Git-containing names, and a literal git expression.
    After: returns true only for the executable forms covered by the census contract.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        value = node.value.replace("\\", "/").lower()
        return (
            value in {"git", "git.exe"}
            or value.endswith("/git")
            or value.endswith("/git.exe")
        )
    if isinstance(node, (ast.Name, ast.Attribute)):
        return "git" in ast.unparse(node).lower()
    return "git" in _constant_strings(node)


def _has_exact_init_clone(node: ast.AST) -> bool:
    """Return whether an AST subtree has an exact init or clone constant.

    Before: node is an expression or call argument under census.
    During: recursively follows only AST children, including list and tuple contents.
    After: returns true for exact string constants and false for messages or partial words.
    """
    return any(value in {"init", "clone"} for value in _constant_strings(node))


def _call_name(node: ast.Call) -> str | None:
    """Return the called name or attribute text for a Git-call census check.

    Before: node is an AST call.
    During: extracts the direct function or method spelling without evaluating it.
    After: returns lowercase searchable text or None for indirect calls.
    """
    if isinstance(node.func, ast.Name):
        return node.func.id.lower()
    if isinstance(node.func, ast.Attribute):
        return node.func.attr.lower()
    return None


class _GitAstVisitor(ast.NodeVisitor):
    """Collect literal Git init/clone sites and their containing function."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.findings: set[tuple[str, str, int]] = set()
        self._classes: list[str] = []
        self._functions: list[str] = []
        self._suppress_literals = 0

    def _function(self) -> str:
        if not self._functions:
            return "<module>"
        if self._classes:
            return f"{'.'.join(self._classes)}.{self._functions[-1]}"
        return self._functions[-1]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._classes.append(node.name)
        self.generic_visit(node)
        self._classes.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _record(self, node: ast.AST) -> None:
        self.findings.add((self.path, self._function(), node.lineno))

    def visit_List(self, node: ast.List) -> None:
        if self._suppress_literals == 0 and (
            node.elts
            and _first_is_git(node.elts[0])
            and any(_has_exact_init_clone(item) for item in node.elts[1:])
        ):
            self._record(node)
        self.generic_visit(node)

    def visit_Tuple(self, node: ast.Tuple) -> None:
        if self._suppress_literals == 0 and (
            node.elts
            and _first_is_git(node.elts[0])
            and any(_has_exact_init_clone(item) for item in node.elts[1:])
        ):
            self._record(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        registered = (
            name
            and "git" in name
            and any(
                _has_exact_init_clone(argument)
                for argument in [
                    *node.args,
                    *(keyword.value for keyword in node.keywords),
                ]
            )
        )
        if registered:
            self._record(node)
        self._suppress_literals += int(bool(registered))
        self.generic_visit(node)
        self._suppress_literals -= int(bool(registered))


def _ps_clean_source(text: str) -> str:  # noqa: C901
    """Mask PowerShell comments and here-strings in one stateful character pass.

    Before: text is an unexecuted PowerShell source string.
    During: tracks code, comments, block comments, simple/double strings, and here-strings.
    After: returns source with non-code characters blanked and all line breaks preserved.
    """
    output: list[str] = []
    state = "code"
    quote = ""
    line_prefix = True
    i = 0
    while i < len(text):
        char = text[i]
        next_char = text[i + 1] if i + 1 < len(text) else ""
        if state == "line_comment":
            if char == "\n":
                output.append(char)
                state = "code"
                line_prefix = True
            else:
                output.append(" ")
            i += 1
            continue
        if state == "block_comment":
            if char == "#" and next_char == ">":
                output.extend((" ", " "))
                state = "code"
                i += 2
            elif char == "\n":
                output.append(char)
                line_prefix = True
                i += 1
            else:
                output.append(" ")
                i += 1
            continue
        if state in {"here_single", "here_double"}:
            if (i == 0 or text[i - 1] == "\n") and text.startswith(
                "'@" if state == "here_single" else '"@', i
            ):
                output.extend((" ", " "))
                state = "code"
                line_prefix = False
                i += 2
            elif char == "\n":
                output.append(char)
                line_prefix = True
                i += 1
            else:
                output.append(" ")
                line_prefix = line_prefix and char.isspace()
                i += 1
            continue
        if state in {"single", "double"}:
            output.append(char)
            if state == "double" and char == "`" and next_char:
                output.append(next_char)
                i += 2
                continue
            if char == "\n":
                line_prefix = True
            elif char == quote and next_char == quote:
                output.append(next_char)
                i += 2
                continue
            elif char == quote:
                state = "code"
            i += 1
            continue
        if char == "\n":
            output.append(char)
            line_prefix = True
            i += 1
            continue
        if line_prefix and char.isspace():
            output.append(char)
            i += 1
            continue
        if char == "@" and next_char in "'\"":
            line_end = text.find("\n", i + 2)
            if line_end < 0:
                line_end = len(text)
            if text[i + 2 : line_end].strip():
                output.append(char)
                line_prefix = False
                i += 1
                continue
            output.extend((" ", " "))
            state = "here_single" if next_char == "'" else "here_double"
            line_prefix = False
            i += 2
            continue
        if char == "<" and next_char == "#":
            output.extend((" ", " "))
            state = "block_comment"
            line_prefix = False
            i += 2
            continue
        if char in "'\"":
            output.append(char)
            state = "single" if char == "'" else "double"
            quote = char
            line_prefix = False
            i += 1
            continue
        if char == "`" and next_char:
            output.extend((char, next_char))
            i += 2
            line_prefix = False
            continue
        previous = text[i - 1] if i else ""
        if char == "#" and (
            line_prefix or previous.isspace() or previous in ";{}()|=&"
        ):
            output.append(" ")
            state = "line_comment"
            line_prefix = False
            i += 1
            continue
        output.append(char)
        line_prefix = False
        i += 1
    return "".join(output)


def _strip_ps_comments(text: str) -> str:
    """Remove PowerShell comments and here-strings using the shared state pass.

    Before: text is a PowerShell source string.
    During: delegates all lexical state transitions to the character scanner.
    After: returns code with non-code regions masked and line breaks preserved.
    """
    return _ps_clean_source(text)


def _ps_logical_lines(text: str) -> list[tuple[int, str]]:  # noqa: C901
    """Join PowerShell backtick continuations and retain first line numbers.

    Before: text has comments and here-strings possibly mixed with commands.
    During: strips non-code regions and joins lines ending in a continuation accent.
    After: returns one logical line and source line number per command region.
    """
    clean = _strip_ps_comments(text)
    result: list[tuple[int, str]] = []
    current: list[str] = []
    first_line = 1
    quote = ""
    line = 1
    i = 0
    while i < len(clean):
        char = clean[i]
        next_char = clean[i + 1] if i + 1 < len(clean) else ""
        if not quote and char == "\n":
            if current and "".join(current).rstrip().endswith("`"):
                current = list("".join(current).rstrip()[:-1])
                current.append(" ")
            else:
                joined = "".join(current).strip()
                if joined:
                    result.append((first_line, joined))
                current = []
                first_line = line + 1
            line += 1
            i += 1
            continue
        if quote:
            if char == "\n":
                current.append(" ")
                line += 1
                i += 1
                continue
            if quote == '"' and char == "`" and next_char:
                current.extend((char, next_char))
                i += 2
                continue
            current.append(char)
            if char == quote and next_char == quote:
                current.append(next_char)
                i += 2
                continue
            if char == quote:
                quote = ""
            i += 1
            continue
        current.append(char)
        if char in "'\"":
            quote = char
        i += 1
    joined = "".join(current).strip()
    if joined:
        result.append((first_line, joined))
    return result


def _ps_quote_end(line: str, start: int) -> tuple[str, int]:
    """Read one PowerShell quoted token with doubled-quote and escape handling.

    Before: line[start] is a single or double quote.
    During: walks the quoted token without treating escaped characters as delimiters.
    After: returns token content and the first index after its closing quote.
    """
    quote = line[start]
    chars: list[str] = []
    i = start + 1
    while i < len(line):
        char = line[i]
        next_char = line[i + 1] if i + 1 < len(line) else ""
        if quote == '"' and char == "`" and next_char:
            chars.append(next_char)
            i += 2
        elif char == quote and next_char == quote:
            chars.append(quote)
            i += 2
        elif char == quote:
            return "".join(chars), i + 1
        else:
            chars.append(char)
            i += 1
    return "".join(chars), len(line)


def _ps_command_candidates(line: str) -> list[tuple[int, int, str]]:  # noqa: C901
    """Find Git command tokens at PowerShell command boundaries in one character pass.

    Before: line has comments and here-strings already masked by the shared scanner.
    During: walks delimiters, call operators, strings, variables, and Invoke-Git names.
    After: returns token spans and names without searching inside message strings.
    """
    candidates: list[tuple[int, int, str]] = []
    order_start = 0
    i = 0
    while i < len(line):
        char = line[i]
        if char in "'\"":
            value, end = _ps_quote_end(line, i)
            prefix = line[order_start:i].strip()
            if prefix in {"&", ".", "return &", "return ."} and (
                value.lower().endswith("/git")
                or value.lower().endswith("/git.exe")
                or value.lower().endswith("\\git")
                or value.lower().endswith("\\git.exe")
            ):
                candidates.append((i, end, value))
            i = end
            continue
        if char in ";{}()|=":
            order_start = i + 1
            i += 1
            continue
        if line.startswith("&&", i) or line.startswith("||", i):
            order_start = i + 2
            i += 2
            continue
        if char.isspace():
            i += 1
            continue
        end = i
        while (
            end < len(line)
            and not line[end].isspace()
            and line[end] not in ";{}()|='\""
        ):
            end += 1
        token = line[i:end]
        prefix = line[order_start:i].strip()
        if token.lower() in {"&", "."}:
            i = end
            continue
        if prefix not in {"", "&", ".", "return", "return &", "return ."}:
            i = end
            continue
        lower = token.lower()
        call_operator = prefix in {"&", ".", "return &", "return ."}
        if (
            lower in {"git", "git.exe"}
            or (call_operator and lower.startswith("$") and "git" in lower)
            or re.fullmatch(r"[a-z]+-\w*git\w*", lower)
        ):
            candidates.append((i, end, token))
        i = end
    return candidates


def _ps_has_git_verb(line: str, start: int) -> bool:  # noqa: C901
    """Find an exact init or clone token until the current PowerShell order ends.

    Before: line[start:] is the argument text after a candidate Git command.
    During: ignores spaced message strings and follows list/tuple-like delimiters.
    After: returns true only for an exact init or clone argument in this order.
    """
    depth = 0
    i = start
    while i < len(line):
        char = line[i]
        if char in "'\"":
            value, i = _ps_quote_end(line, i)
            if " " not in value and value.lower() in {"init", "clone"}:
                return True
            continue
        if char == "`" and i + 1 < len(line):
            i += 2
            continue
        if char in "([":
            depth += 1
            i += 1
            continue
        if char in ")]":
            if depth == 0:
                return False
            depth -= 1
            i += 1
            continue
        if depth == 0 and char in ";|{}":
            return False
        if char.isspace() or char in ",@":
            i += 1
            continue
        end = i
        while (
            end < len(line)
            and not line[end].isspace()
            and line[end] not in ",;|{}()[]@"
        ):
            end += 1
        if line[i:end].lower() in {"init", "clone"}:
            return True
        i = end
    return False


def _ps_invocation(line: str) -> bool:
    """Return whether one logical PowerShell line invokes Git with init or clone.

    Before: line is comment-free and contains one logical command region.
    During: uses the character-pass candidate and argument scanners for all supported forms.
    After: returns false for messages and comments and true only for an init/clone argument.
    """
    return any(
        _ps_has_git_verb(line, end)
        for _start, end, _name in _ps_command_candidates(line)
    )


def _ps_any_git_invocation(line: str) -> bool:
    """Return whether one logical PowerShell line invokes a Git command.

    Before: line is comment-free and contains one logical command region.
    During: uses the shared character-pass command candidate scanner.
    After: returns true for both clone and archive calls used by launcher guards.
    """
    return any(
        not name.lower().startswith(("remove-gitrepoenv", "restore-gitrepoenv"))
        for _start, _end, name in _ps_command_candidates(line)
    )


def _scan_ps1(path: Path, root: Path) -> list[tuple[str, str, int]]:
    """Scan one PowerShell file for literal Git init/clone invocations.

    Before: path is an ASCII PowerShell source file below root.
    During: tracks the last function declaration and applies logical-line invocation parsing.
    After: returns relative POSIX path, function, and first source line for each finding.
    """
    findings: list[tuple[str, str, int]] = []
    current_function = "<module>"
    for line_number, line in _ps_logical_lines(path.read_text(encoding="utf-8-sig")):
        declaration = re.search(r"\bfunction\s+([A-Za-z_][\w-]*)", line, re.IGNORECASE)
        if declaration:
            current_function = declaration.group(1)
        if _ps_invocation(line):
            findings.append(
                (path.relative_to(root).as_posix(), current_function, line_number)
            )
    return findings


def _scan(root: Path) -> list[tuple[str, str, int]]:
    """Census Git init/clone literals in scripts, bus, and non-runtime agent files.

    Before: root is the repository under test.
    During: walks approved directories, parses Python with AST, and reads PowerShell as UTF-8-sig.
    After: returns every finding or raises when a source file cannot be read or parsed.
    """
    findings: list[tuple[str, str, int]] = []
    for directory_name in ("scripts", "bus", ".agent"):
        directory = root / directory_name
        for current, directories, files in os.walk(directory):
            current_path = Path(current)
            directories[:] = [
                name
                for name in directories
                if name != "__pycache__"
                and not (current_path == root / ".agent" and name == "runtime")
            ]
            for filename in files:
                path = current_path / filename
                relative = path.relative_to(root).as_posix()
                try:
                    if path.suffix == ".py":
                        tree = ast.parse(
                            path.read_text(encoding="utf-8-sig"), filename=str(path)
                        )
                    elif path.suffix == ".ps1":
                        findings.extend(_scan_ps1(path, root))
                        continue
                    else:
                        continue
                except (OSError, UnicodeError, SyntaxError) as exc:
                    raise AssertionError(
                        f"no se pudo analizar {relative}: {exc}"
                    ) from exc
                visitor = _GitAstVisitor(relative)
                visitor.visit(tree)
                findings.extend(visitor.findings)
    return sorted(findings, key=lambda item: (item[0], item[2], item[1]))


def _launcher_problems(text: str) -> list[str]:  # noqa: C901
    """Validate the PowerShell launcher Git environment guard by source reading.

    Before: text is the launcher source and has not been executed.
    During: checks the variable tuple, helper bodies, and immediate try/finally wrappers.
    After: returns an empty list only when both Git calls are correctly guarded.
    """
    problems: list[str] = []
    if not text.isascii():
        problems.append("el lanzador no es ASCII")
    names = re.findall(
        r"(?m)^\s*'([^']+)'\s*,?\s*$",
        text[
            text.find("$GitRepoSubstitutingEnv = @(") : text.find(
                ")", text.find("$GitRepoSubstitutingEnv = @(")
            )
        ],
    )
    if len(names) != len(set(names)) or set(names) != set(_GIT_REPO_SUBSTITUTING_ENV):
        problems.append("la lista GitRepoSubstitutingEnv no coincide")
    remove_match = re.search(
        r"function\s+Remove-GitRepoEnv\b(?P<body>.*?)(?=\nfunction\s+|\Z)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    remove_body = remove_match.group("body") if remove_match else ""
    if not re.search(
        r"foreach\s*\([^)]*\$GitRepoSubstitutingEnv", remove_body, re.IGNORECASE
    ):
        problems.append("Remove no recorre la lista")
    if not re.search(
        r"GetEnvironmentVariable\([^)]*'Process'", remove_body, re.IGNORECASE
    ):
        problems.append("Remove no lee el entorno de proceso")
    if not re.search(
        r"SetEnvironmentVariable\([^,]+,\s*\$null,\s*'Process'",
        remove_body,
        re.IGNORECASE,
    ):
        problems.append("Remove no quita el entorno de proceso")
    if "$saved[$name] = $value" not in remove_body:
        problems.append("Remove no guarda el valor")
    if not re.search(r"\breturn\s+\$saved\b", remove_body, re.IGNORECASE):
        problems.append("Remove no devuelve la tabla")
    restore_match = re.search(
        r"function\s+Restore-GitRepoEnv\b(?P<body>.*?)(?=\nfunction\s+|\Z)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    restore_body = restore_match.group("body") if restore_match else ""
    if not re.search(r"foreach\s*\([^)]*\$saved\.Keys", restore_body, re.IGNORECASE):
        problems.append("Restore no recorre lo guardado")
    if not re.search(
        r"SetEnvironmentVariable\([^,]+,\s*\$saved\[", restore_body, re.IGNORECASE
    ):
        problems.append("Restore no repone el entorno")
    logical = _ps_logical_lines(text)
    calls = [
        (index, line, function)
        for index, (number, line) in enumerate(logical)
        for function in [
            next(
                (
                    re.search(
                        r"\bfunction\s+([A-Za-z_][\w-]*)", prior, re.IGNORECASE
                    ).group(1)
                    for _, prior in reversed(logical[: index + 1])
                    if re.search(
                        r"\bfunction\s+([A-Za-z_][\w-]*)", prior, re.IGNORECASE
                    )
                ),
                "<module>",
            )
        ]
        if _ps_any_git_invocation(line)
    ]
    if len(calls) != 2 or {item[2] for item in calls} != {"Cmd-Clone", "Cmd-Snapshot"}:
        problems.append(
            "no hay exactamente dos invocaciones en Cmd-Clone y Cmd-Snapshot"
        )
    for index, _line, _function in calls:
        before = [
            logical[position][1].strip() for position in range(max(0, index - 2), index)
        ]
        after = [
            logical[position][1].strip()
            for position in range(index + 1, min(len(logical), index + 3))
        ]
        if (
            len(before) != 2
            or before[0] != "$savedGitEnv = Remove-GitRepoEnv"
            or not re.fullmatch(r"try\s*\{", before[1], re.IGNORECASE)
        ):
            problems.append("invocacion sin retirada inmediata y try")
        if (
            len(after) != 2
            or not re.fullmatch(r"\}\s*finally\s*\{", after[0], re.IGNORECASE)
            or after[1] != "Restore-GitRepoEnv $savedGitEnv"
        ):
            problems.append("invocacion sin finally y reposicion inmediata")
    return problems


def _set_two_redirecting_vars(monkeypatch: pytest.MonkeyPatch, foreign: Path) -> None:
    """Set only GIT_DIR and GIT_INDEX_FILE after the foreign repo exists.

    Before: foreign is a complete toy repository and no variables were needed to create it.
    During: points the two dangerous variables at foreign and its index.
    After: later subprocess calls can prove that the scripts remove both names.
    """
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign / ".git" / "index"))


@pytest.mark.parametrize(
    "site",
    ["build_clone", "start_clone", "build_repo", "build_parent", "build_fixture"],
    ids=["build_clone", "start_clone", "build_repo", "build_parent", "build_fixture"],
)
def test_201c_g01_foreign_repository_is_unchanged(
    site: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove each Python site creates or uses its requested repo, not the foreign one.

    Before: two complete toy repos are created before GIT_DIR and GIT_INDEX_FILE are set.
    During: invokes the selected production helper and compares the foreign state snapshot.
    After: the foreign repo is byte/state-identical and the requested result has its own Git state.
    """
    modules = _import_modules(monkeypatch)
    foreign, _ = _make_repo(tmp_path, "foreign")
    source, tip = _make_repo(tmp_path, "source")
    before = _foreign_snapshot(foreign)
    _set_two_redirecting_vars(monkeypatch, foreign)
    if site == "build_clone":
        clone = tmp_path / "build-clone"
        modules["build"]._clone_at_tip(subprocess.run, source, clone, tip)
        assert (clone / ".git").is_dir()
        assert _git_ok(["rev-parse", "HEAD"], clone) == tip
    elif site == "start_clone":
        clone = tmp_path / "start-clone"
        modules["start"]._clone_at_tip(subprocess.run, source, clone, tip)
        assert (clone / ".git").is_dir()
        assert _git_ok(["rev-parse", "HEAD"], clone) == tip
    elif site == "build_repo":
        repo, sha = modules["landed"].build_repo(tmp_path / "landed")
        assert (repo / ".git").is_dir()
        assert _git_ok(["cat-file", "-e", f"{sha}^{{commit}}"], repo) == ""
        assert _git_ok(
            ["show-ref", "--verify", "refs/heads/main"], repo.parent / "origin.git"
        )
    elif site == "build_parent":
        motor, dev = modules["ascension"]._build_parent(tmp_path / "parent")
        assert (motor / ".git").is_dir() and (dev / ".git").is_file()
        assert _git_ok(["rev-parse", "HEAD"], motor) == _git_ok(
            ["rev-parse", "HEAD"], dev
        )
    else:
        motor, dev = modules["ascension"]._build_parent(tmp_path / "fixture-parent")
        fixture = modules["ascension"]._build_fixture(dev, "none")
        assert (motor / ".git").is_dir() and (dev / ".git").is_file()
        assert (fixture / ".git").is_dir()
        assert (
            Path(_git_ok(["rev-parse", "--show-toplevel"], fixture)).resolve()
            == fixture.resolve()
        )
    assert _foreign_snapshot(foreign) == before


def test_201c_g02_existing_clones_are_refreshed_without_foreign_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove both clone helpers refresh an existing checkout under hostile vars.

    Before: source and foreign repos plus an old-tip clone are complete before env mutation.
    During: adds a source tip, invokes both production clone helpers on existing directories.
    After: both clones point to the new tip and the foreign snapshot is unchanged.
    """
    modules = _import_modules(monkeypatch)
    foreign, _ = _make_repo(tmp_path, "foreign")
    source, _ = _make_repo(tmp_path, "source")
    old_clone_build = tmp_path / "old-build"
    old_clone_start = tmp_path / "old-start"
    _git_ok(["clone", "--no-hardlinks", str(source), str(old_clone_build)])
    _git_ok(["clone", "--no-hardlinks", str(source), str(old_clone_start)])
    tip = _add_commit(source, "three.txt", "three\n")
    before = _foreign_snapshot(foreign)
    _set_two_redirecting_vars(monkeypatch, foreign)
    modules["build"]._clone_at_tip(subprocess.run, source, old_clone_build, tip)
    modules["start"]._clone_at_tip(subprocess.run, source, old_clone_start, tip)
    assert _git_ok(["rev-parse", "HEAD"], old_clone_build) == tip
    assert _git_ok(["rev-parse", "HEAD"], old_clone_start) == tip
    assert _foreign_snapshot(foreign) == before


def test_201c_g03_only_the_ten_repo_substituting_names_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove every routed subprocess receives exactly the intended env difference.

    Before: a foreign toy repo and all fake-runner directories exist before ten vars are set.
    During: records both clone modes, a non-Git start command, and both probe entry points.
    After: every env equals os.environ minus the ten names and os.environ itself is unchanged.
    """
    modules = _import_modules(monkeypatch)
    foreign, tip = _make_repo(tmp_path, "foreign")
    _set_redirecting_env(monkeypatch, foreign)
    expected = dict(os.environ)
    for name in _GIT_REPO_SUBSTITUTING_ENV:
        expected.pop(name, None)
    new_build_calls: list[tuple[list[str], dict[str, str] | None]] = []
    new_start_calls: list[tuple[list[str], dict[str, str] | None]] = []
    existing_build_calls: list[tuple[list[str], dict[str, str] | None]] = []
    existing_start_calls: list[tuple[list[str], dict[str, str] | None]] = []
    start_calls: list[tuple[list[str], dict[str, str] | None]] = []
    probe_calls: list[tuple[list[str], dict[str, str] | None]] = []
    before_env = dict(os.environ)
    modules["build"]._clone_at_tip(
        _fake_runner(new_build_calls, tip), foreign, tmp_path / "build-new", tip
    )
    modules["start"]._clone_at_tip(
        _fake_runner(new_start_calls, tip), foreign, tmp_path / "start-new", tip
    )
    (tmp_path / "build-existing").mkdir()
    (tmp_path / "start-existing").mkdir()
    modules["build"]._clone_at_tip(
        _fake_runner(existing_build_calls, tip),
        foreign,
        tmp_path / "build-existing",
        tip,
    )
    modules["start"]._clone_at_tip(
        _fake_runner(existing_start_calls, tip),
        foreign,
        tmp_path / "start-existing",
        tip,
    )
    modules["start"]._run(
        _fake_runner(start_calls, tip), ["echo", "marker"], cwd=tmp_path
    )
    monkeypatch.setattr(
        modules["landed"].subprocess, "run", _fake_runner(probe_calls, tip)
    )
    modules["landed"].run(["echo", "marker"])
    modules["ascension"]._git("status", cwd=tmp_path)
    expected_commands = {
        "build-new": [
            [
                "git",
                "clone",
                "--no-hardlinks",
                str(foreign),
                str(tmp_path / "build-new"),
            ],
            ["git", "-C", str(tmp_path / "build-new"), "fetch", str(foreign)],
            ["git", "-C", str(tmp_path / "build-new"), "checkout", "--detach", tip],
            ["git", "-C", str(tmp_path / "build-new"), "rev-parse", "HEAD"],
        ],
        "start-new": [
            [
                "git",
                "clone",
                "--no-hardlinks",
                str(foreign),
                str(tmp_path / "start-new"),
            ],
            ["git", "-C", str(tmp_path / "start-new"), "checkout", "--detach", tip],
            ["git", "-C", str(tmp_path / "start-new"), "rev-parse", "HEAD"],
        ],
        "build-existing": [
            ["git", "-C", str(tmp_path / "build-existing"), "fetch", str(foreign)],
            [
                "git",
                "-C",
                str(tmp_path / "build-existing"),
                "checkout",
                "--detach",
                tip,
            ],
            ["git", "-C", str(tmp_path / "build-existing"), "rev-parse", "HEAD"],
        ],
        "start-existing": [
            ["git", "-C", str(tmp_path / "start-existing"), "fetch", str(foreign)],
            [
                "git",
                "-C",
                str(tmp_path / "start-existing"),
                "checkout",
                "--detach",
                tip,
            ],
            ["git", "-C", str(tmp_path / "start-existing"), "rev-parse", "HEAD"],
        ],
    }
    recorded = {
        "build-new": new_build_calls,
        "start-new": new_start_calls,
        "build-existing": existing_build_calls,
        "start-existing": existing_start_calls,
    }
    # Los asserts no reciben entornos porque pytest los imprimiria con sus claves.
    for label, entries in recorded.items():
        commands = [command for command, _env in entries]
        expected_order = expected_commands[label]
        assert commands == expected_order, f"orden que falla: {label}"
    start_commands = [command for command, _env in start_calls]
    probe_commands = [command for command, _env in probe_calls]
    assert start_commands == [["echo", "marker"]], "orden que falla: start no-git"
    assert len(probe_commands) == 2, "orden que falla: probes"
    assert probe_commands[0] == ["echo", "marker"], "orden que falla: landed.run"
    assert probe_commands[1][-1] == "status", "orden que falla: ascension._git"
    all_calls = [
        *new_build_calls,
        *new_start_calls,
        *existing_build_calls,
        *existing_start_calls,
        *start_calls,
        *probe_calls,
    ]
    anotadas = len(all_calls)
    assert anotadas > 0, "no se anoto ninguna orden"
    for label, (command, env) in enumerate(all_calls):
        recibido = env is not None
        distintas = sorted(
            name
            for name in set(env or {}) | set(expected)
            if (env or {}).get(name) != expected.get(name)
        )
        igual = recibido and env == expected
        marcada = recibido and "GIT_REPO_INVENTED_FOR_201C" in env
        assert recibido, f"env ausente: orden {label}: {command}"
        assert igual, (
            f"env que falla: orden {label}: {command}; variables distintas (solo nombres): {distintas}"
        )
        assert marcada, f"marca ausente: orden {label}"
    intacto = dict(os.environ) == before_env
    assert intacto, "la prueba cambio os.environ"


def test_201c_g04_synthetic_static_census_finds_all_supported_forms(
    tmp_path: Path,
) -> None:
    """Prove the static scanner recognizes covered Python and PowerShell forms only.

    Before: tmp_path contains one source file per positive or negative syntax form.
    During: scans scripts, bus, and agent directories while excluding only agent runtime.
    After: the findings equal the positive fixture set and exclude generic, textual, and runtime cases.
    """
    (tmp_path / "scripts").mkdir()
    (tmp_path / "bus").mkdir()
    (tmp_path / ".agent" / "hooks").mkdir(parents=True)
    (tmp_path / ".agent" / "runtime").mkdir()
    forms: dict[str, tuple[str, set[tuple[str, int]]]] = {
        "scripts/list.py": ('["git", "init"]\n', {("<module>", 1)}),
        "scripts/star.py": ('[git_exe, value, *args, "clone"]\n', {("<module>", 1)}),
        "scripts/which.py": (
            '[shutil.which("git") or "git", "clone"]\n',
            {("<module>", 1)},
        ),
        "scripts/helper.py": ('def f():\n    _git("init", path)\n', {("f", 2)}),
        "scripts/method.py": (
            'class X:\n    def f(self):\n        self.run_git(["clone", path])\n',
            {("X.f", 3)},
        ),
        "scripts/run_git.py": ('run_git(args=["clone", x])\n', {("<module>", 1)}),
        "scripts/tuple.py": ('("git", "clone", x)\n', {("<module>", 1)}),
        "scripts/multiline.py": (
            'def multi():\n    _run_git(\n        ["git", "clone", x]\n    )\n',
            {("multi", 2)},
        ),
        "bus/helper.py": ('run(["git.exe", "init"])\n', {("<module>", 1)}),
        ".agent/hooks/helper.py": (
            'run([r"C:\\tools\\git.exe", "clone"])\n',
            {("<module>", 1)},
        ),
        ".agent/hooks/runtime/x.py": ('["git", "init"]\n', {("<module>", 1)}),
        "scripts/ps_01.ps1": ("$x = & git clone $a\n", {("<module>", 1)}),
        "scripts/ps_02.ps1": ("$x = git init $a\n", {("<module>", 1)}),
        "scripts/ps_03.ps1": ("$null = & git clone $x 2>&1\n", {("<module>", 1)}),
        "scripts/ps_04.ps1": ("if (git clone $a) { }\n", {("<module>", 1)}),
        "scripts/ps_05.ps1": ("$a | git clone $b\n", {("<module>", 1)}),
        "scripts/ps_06.ps1": ("cd $x && git clone $y\n", {("<module>", 1)}),
        "scripts/ps_07.ps1": ("& $git clone $x\n", {("<module>", 1)}),
        "scripts/ps_08.ps1": ("Invoke-GitCommand clone $x\n", {("<module>", 1)}),
        "scripts/ps_09.ps1": ("Run-Git init $x\n", {("<module>", 1)}),
        "scripts/ps_10.ps1": (
            "[void](Invoke-Git @('-C', $m, 'clone'))\n",
            {("<module>", 1)},
        ),
        "scripts/ps_11.ps1": ("git -c a=b clone $x\n", {("<module>", 1)}),
        "scripts/ps_12.ps1": (
            "& 'C:\\Program Files\\Git\\cmd\\git.exe' clone $x\n",
            {("<module>", 1)},
        ),
        "scripts/ps_13.ps1": ("try { git clone $x } catch { }\n", {("<module>", 1)}),
        "scripts/ps_14.ps1": ("Say a#b; git clone $x\n", {("<module>", 1)}),
        "scripts/ps_15.ps1": ("git 'init' $x\n", {("<module>", 1)}),
        "scripts/ps_16.ps1": ("& git `\n  clone $x\n", {("<module>", 1)}),
        "scripts/ps_17.ps1": ("function A { git init $x }\n", {("A", 1)}),
        "scripts/ps_18.ps1": ("function R { return & git clone $x }\n", {("R", 1)}),
        "scripts/ps_19.ps1": ("Say 'usa <# aqui'\ngit clone $x\n", {("<module>", 2)}),
        "scripts/ps_20.ps1": ("# marca <# rara\ngit clone $x\n", {("<module>", 2)}),
        "scripts/ps_21.ps1": ("Say 'it''s'\ngit clone $x\n", {("<module>", 2)}),
        "scripts/ps_22.ps1": ("Say 'a`'\ngit clone $x\n", {("<module>", 2)}),
        "scripts/ps_23.ps1": (
            "$t = @'\nuna ' comilla\n'@ | Out-Null\ngit clone $x\n",
            {("<module>", 4)},
        ),
        "scripts/ps_24.ps1": (
            'f @"\ntexto\n"@ -x 1\ngit clone $x\n',
            {("<module>", 4)},
        ),
        "scripts/ps_25.ps1": (
            "f @'\n  '@ no cierra\n'@\ngit clone $x\n",
            {("<module>", 4)},
        ),
        "scripts/ps_26.ps1": ('Say "uno\ndos"\ngit clone $x\n', {("<module>", 3)}),
        "scripts/ps_27.ps1": ("<#\ngit init\n#>\ngit clone $x\n", {("<module>", 4)}),
        "scripts/no_01.ps1": ("throw 'git clone fallo'\n", set()),
        "scripts/no_02.ps1": ('throw "no; git init $x"\n', set()),
        "scripts/no_03.ps1": ('Say "haz; git clone de $x"\n', set()),
        "scripts/no_04.ps1": ("git commit -m 'antes de init aqui'\n", set()),
        "scripts/no_05.ps1": ("git status; Say clone\n", set()),
        "scripts/no_06.ps1": ("git log | Select clone\n", set()),
        "scripts/no_07.ps1": ("git status # luego clone x\n", set()),
        "scripts/no_08.ps1": ("# git init\n", set()),
        "scripts/no_09.ps1": ("<#\ngit clone x\n#>\n", set()),
        "scripts/no_10.ps1": ("$t = @'\ngit clone x\n'@\n", set()),
        "scripts/no_11.ps1": ('Say "uno\ngit clone x\n"\n', set()),
        "scripts/negative.py": (
            '["git", "-C", x, *args]\n["npm", "init"]\n',
            set(),
        ),
    }
    expected: set[tuple[str, str, int]] = set()
    for relative, (content, cases) in forms.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        expected.update((relative, function, line) for function, line in cases)
    (tmp_path / ".agent" / "runtime" / "ignored.py").write_text(
        '["git", "init"]\n', encoding="utf-8"
    )
    found = _scan(tmp_path)
    assert set(found) == expected
    broken_root = tmp_path / "broken"
    (broken_root / "scripts").mkdir(parents=True)
    (broken_root / "scripts" / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        _scan(broken_root)


def test_201c_g05_real_static_census_matches_known_sites() -> None:
    """Prove every real static finding is represented in the review table.

    Before: the repository contains the production scripts and declared protected 201b site.
    During: scans the real root and compares grouped counts with _KNOWN_SITES.
    After: there are no unlisted findings and no stale table entries.
    """
    root = Path(__file__).resolve().parents[2]
    findings = _scan(root)
    grouped: dict[tuple[str, str], int] = {}
    for path, function, _line in findings:
        key = (path, function)
        grouped[key] = grouped.get(key, 0) + 1
    expected = {key: value[0] for key, value in _KNOWN_SITES.items()}
    assert grouped == expected, (
        f"mas={set(grouped) - set(expected)} menos={set(expected) - set(grouped)}"
    )


def _replace_nth(text: str, old: str, new: str, occurrence: int) -> str:
    """Replace one selected occurrence in an in-memory launcher mutation.

    Before: text contains the exact source fragment at least occurrence + 1 times.
    During: replaces only the selected occurrence without writing a file.
    After: returns a distinct mutated source string or raises an assertion.
    """
    start = 0
    for _index in range(occurrence + 1):
        position = text.find(old, start)
        assert position >= 0
        start = position + len(old)
    return text[:position] + new + text[position + len(old) :]


@pytest.mark.parametrize(
    "mutation",
    [
        "no_remove_clone",
        "no_remove_snapshot",
        "no_restore_clone",
        "no_restore_snapshot",
        "remove_no_delete",
        "remove_no_save",
        "remove_no_return",
        "restore_no_restore",
    ],
    ids=[
        "no_remove_clone",
        "no_remove_snapshot",
        "no_restore_clone",
        "no_restore_snapshot",
        "remove_no_delete",
        "remove_no_save",
        "remove_no_return",
        "restore_no_restore",
    ],
)
def test_201c_g06_real_launcher_has_two_guarded_git_calls(mutation: str) -> None:
    """Prove the real launcher guard and its mutation controls are effective.

    Before: the launcher is read as ASCII source and never executed.
    During: checks the real text and removes one selected guard component in memory.
    After: the real source passes and the selected mutation produces a problem.
    """
    path = Path(__file__).resolve().parents[2] / "scripts" / "sandbox_launcher.ps1"
    text = path.read_text(encoding="utf-8-sig")
    assert _launcher_problems(text) == []
    if mutation == "no_remove_clone":
        mutated = _replace_nth(text, "$savedGitEnv = Remove-GitRepoEnv", "", 0)
    elif mutation == "no_remove_snapshot":
        mutated = _replace_nth(text, "$savedGitEnv = Remove-GitRepoEnv", "", 1)
    elif mutation == "no_restore_clone":
        mutated = _replace_nth(text, "Restore-GitRepoEnv $savedGitEnv", "", 0)
    elif mutation == "no_restore_snapshot":
        mutated = _replace_nth(text, "Restore-GitRepoEnv $savedGitEnv", "", 1)
    elif mutation == "remove_no_delete":
        mutated = text.replace(
            "[Environment]::SetEnvironmentVariable($name, $null, 'Process')",
            "$value = $value",
            1,
        )
    elif mutation == "remove_no_save":
        mutated = text.replace("$saved[$name] = $value", "$value = $value", 1)
    elif mutation == "remove_no_return":
        mutated = text.replace("  return $saved\n", "", 1)
    else:
        mutated = text.replace(
            "[Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')",
            "$value = $value",
            1,
        )
    assert mutated != text
    assert _launcher_problems(mutated)


def test_201c_g07_launcher_variable_tuple_matches_prefix_resolver() -> None:
    """Prove the PowerShell tuple has exactly the Python resolver names.

    Before: both source files are read without launching PowerShell or changing env.
    During: compares the real set and two mutated in-memory copies.
    After: the real tuple passes and missing or invented names fail closed.
    """
    root = Path(__file__).resolve().parents[2]
    text = (root / "scripts" / "sandbox_launcher.ps1").read_text(encoding="utf-8-sig")
    assert _launcher_problems(text) == []
    marker = "  'GIT_PREFIX',\n"
    missing = text.replace(marker, "", 1)
    invented = text.replace(marker, "  'GIT_INVENTED_FOR_201C',\n", 1)
    assert missing != text and invented != text
    assert _launcher_problems(missing)
    assert _launcher_problems(invented)
