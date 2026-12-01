#!/usr/bin/env python3
"""Detect new test dependence on wall-clock timing or real OpenCode launches.

Before: receive changed Python test paths, or discover all Python files below
``tests/`` when invoked without paths.

During: classify direct AST evidence for real clock assertions and literal
OpenCode subprocess launches, while reporting known helper call-sites as a
permanent informational warning.

After: print one diagnostic per finding and return non-zero only for blockable
findings when ``TEST_LOAD_INDEPENDENCE_ENFORCE=1`` is explicitly set.
"""

from __future__ import annotations

import ast
import os
import sys
from dataclasses import dataclass
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parent.parent
TEST_ROOT = MOTOR_ROOT / "tests"
CLOCK_FUNCS = frozenset({"monotonic", "perf_counter", "time"})
SUBPROCESS_FUNCS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
HELPER_NAMES = frozenset(
    {
        "_opencode_bin",
        "_require_opencode",
        "_run_opencode",
        "_agent_permission_rules",
        "_list_agents",
        "_agent_permission",
        "_debug_agent",
        "_debug_json",
    }
)
ENFORCE_ENV = "TEST_LOAD_INDEPENDENCE_ENFORCE"


@dataclass(frozen=True)
class Finding:
    """Before: a classified AST call-site or assertion is available.

    During: preserve its public class, source line and blocking policy.

    After: allow the CLI to render the finding without reinterpreting the AST.
    """

    kind: str
    line: int
    blockable: bool


def _function_name(node: ast.AST) -> str | None:
    """Before: an AST expression may represent a dotted function call.

    During: extract only the final identifier used by the prototype classifier.

    After: return the short function name, or ``None`` for non-name expressions.
    """
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _is_clock_call(
    node: ast.AST, time_aliases: set[str], clock_aliases: set[str]
) -> bool:
    """Before: inspect one AST expression and the import aliases in its file.

    During: recognize ``time.<clock>()`` and direct imports of clock functions.

    After: return whether the expression itself is a real-clock call.
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr in CLOCK_FUNCS
            and isinstance(func.value, ast.Name)
            and func.value.id in time_aliases
        )
    return isinstance(func, ast.Name) and func.id in clock_aliases


def _references_clock(
    node: ast.AST, clock_vars: set[str], time_aliases: set[str], clock_aliases: set[str]
) -> bool:
    """Before: receive a comparison operand that may contain a clock read.

    During: walk nested expressions to find a direct clock call or known clock
    variable, as required for a delta represented by a ``BinOp``.

    After: return whether the operand depends on the real clock.
    """
    return any(
        _is_clock_call(child, time_aliases, clock_aliases)
        or (isinstance(child, ast.Name) and child.id in clock_vars)
        for child in ast.walk(node)
    )


def _decorator_parts(node: ast.AST) -> list[str]:
    """Before: receive one function decorator expression.

    During: unwrap a decorator call and collect its dotted name from right to
    left.

    After: return the qualified-name components in source order.
    """
    if isinstance(node, ast.Call):
        node = node.func
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return list(reversed(parts))


def _has_eval_marker(decorators: list[ast.expr]) -> bool:
    """Before: receive a function's decorator list.

    During: inspect AST names rather than importing pytest or executing code.

    After: return true only for the canonical ``@pytest.mark.eval`` marker.
    """
    return any(
        _decorator_parts(dec)[-3:] == ["pytest", "mark", "eval"] for dec in decorators
    )


def _literal_executable(node: ast.Call) -> str | None:
    """Before: receive a subprocess-like call.

    During: inspect only a literal list/tuple and its position-zero string.

    After: return that exact executable string, or ``None`` for dynamic argv.
    """
    if not node.args or not isinstance(node.args[0], (ast.List, ast.Tuple)):
        return None
    elements = node.args[0].elts
    if not elements or not isinstance(elements[0], ast.Constant):
        return None
    return elements[0].value if isinstance(elements[0].value, str) else None


class FileAnalyzer(ast.NodeVisitor):
    """Before: parse one Python test file into an AST.

    During: collect aliases and direct assignments, then classify assertions,
    literal subprocess argv and helper call-sites.

    After: expose findings in source traversal order for deterministic output.
    """

    def __init__(self) -> None:
        self.time_aliases = {"time"}
        self.clock_aliases: set[str] = set()
        self.clock_vars: set[str] = set()
        self.findings: list[Finding] = []
        self._test_depth = 0
        self._eval_test_depth = 0

    def analyze(self, tree: ast.AST) -> list[Finding]:
        """Before: receive a parsed test module.

        During: discover clock definitions before visiting the executable AST.

        After: return all findings, including permanent helper warnings.
        """
        self._collect_import_aliases(tree)
        self._collect_clock_vars(tree)
        self.visit(tree)
        return self.findings

    def _collect_import_aliases(self, tree: ast.AST) -> None:
        """Before: the module AST has not yet supplied import aliases.

        During: inspect all imports without executing the module.

        After: store aliases used by clock-call recognition.
        """
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "time":
                        self.time_aliases.add(alias.asname or "time")
            elif isinstance(node, ast.ImportFrom) and node.module == "time":
                for alias in node.names:
                    if alias.name in CLOCK_FUNCS:
                        self.clock_aliases.add(alias.asname or alias.name)

    def _collect_clock_vars(self, tree: ast.AST) -> None:
        """Before: import aliases are known and assignments are still unclassified.

        During: recognize direct clock assignments and derived binary expressions.

        After: populate ``clock_vars`` for assert-operand classification.
        """
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                value: ast.AST | None = None
                targets: list[ast.AST] = []
                if isinstance(node, ast.Assign):
                    value = node.value
                    targets = node.targets
                elif isinstance(node, ast.AnnAssign):
                    value = node.value
                    targets = [node.target]
                if value is None or not any(
                    isinstance(target, ast.Name) for target in targets
                ):
                    continue
                is_clock_value = _is_clock_call(
                    value, self.time_aliases, self.clock_aliases
                ) or (
                    isinstance(value, ast.BinOp)
                    and _references_clock(
                        value,
                        self.clock_vars,
                        self.time_aliases,
                        self.clock_aliases,
                    )
                )
                if is_clock_value:
                    before = len(self.clock_vars)
                    self.clock_vars.update(
                        target.id for target in targets if isinstance(target, ast.Name)
                    )
                    changed = changed or len(self.clock_vars) != before

    def _record_blockable(self, kind: str, line: int) -> None:
        """Before: a W1 or C1 direct site has been classified.

        During: suppress only sites inside a canonical eval-marked test.

        After: append a blockable finding when the marker does not grant an
        exception.
        """
        if self._eval_test_depth == 0:
            self.findings.append(Finding(kind, line, True))

    def visit_Assert(self, node: ast.Assert) -> None:
        """Before: an assert node is being visited.

        During: inspect only direct operands of an ``ast.Compare``.

        After: record one W1 finding when a direct operand depends on the clock.
        """
        if isinstance(node.test, ast.Compare):
            operands = [node.test.left, *node.test.comparators]
            for operand in operands:
                is_clock_operand = (
                    _is_clock_call(operand, self.time_aliases, self.clock_aliases)
                    or (isinstance(operand, ast.Name) and operand.id in self.clock_vars)
                    or (
                        isinstance(operand, ast.BinOp)
                        and _references_clock(
                            operand,
                            self.clock_vars,
                            self.time_aliases,
                            self.clock_aliases,
                        )
                    )
                )
                if is_clock_operand:
                    self._record_blockable("W1", node.lineno)
                    break
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Before: a call node is being visited.

        During: classify direct helper call-sites and exact literal OpenCode
        argv without resolving imports or monkeypatches.

        After: append the appropriate permanent or blockable finding.
        """
        function_name = _function_name(node.func)
        if self._test_depth and function_name in HELPER_NAMES:
            self.findings.append(Finding("C1-via-helper", node.lineno, False))
        if (
            function_name in SUBPROCESS_FUNCS
            and _literal_executable(node) == "opencode"
        ):
            self._record_blockable("C1-directa-AST-literal", node.lineno)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Before: a function body and decorators are available.

        During: track test and eval context while traversing its body.

        After: restore the enclosing context after all nested expressions visit.
        """
        is_test = node.name.startswith("test_")
        is_eval = is_test and _has_eval_marker(node.decorator_list)
        if is_test:
            self._test_depth += 1
            if is_eval:
                self._eval_test_depth += 1
        self.generic_visit(node)
        if is_test:
            if is_eval:
                self._eval_test_depth -= 1
            self._test_depth -= 1

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Before: an async test function has the same AST contract.

        During: delegate context tracking to the synchronous implementation.

        After: restore the same enclosing traversal state as a regular function.
        """
        self.visit_FunctionDef(node)


def _display_path(path: Path) -> str:
    """Before: receive a filesystem path from pre-commit or a test.

    During: prefer a portable path relative to the motor root.

    After: return a stable slash-separated diagnostic path.
    """
    resolved = path.resolve()
    try:
        return resolved.relative_to(MOTOR_ROOT.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _paths_from_args(argv: list[str], root: Path) -> list[Path]:
    """Before: receive optional pre-commit file arguments.

    During: expand directories, retain Python files below ``tests/`` and dedupe.

    After: return sorted paths ready for AST parsing.
    """
    candidates: list[Path] = []
    if not argv:
        candidates = list(root.rglob("*.py")) if root.exists() else []
    else:
        for raw in argv:
            path = Path(raw)
            if not path.is_absolute():
                path = Path.cwd() / path
            if path.is_dir():
                candidates.extend(path.rglob("*.py"))
            elif path.suffix == ".py":
                candidates.append(path)
    unique = {
        path.resolve() for path in candidates if path.exists() and path.suffix == ".py"
    }
    return sorted(unique, key=lambda path: path.as_posix())


def _scan_file(path: Path) -> list[Finding]:
    """Before: receive one existing Python file.

    During: decode and parse it, then run the AST classifier.

    After: return findings or raise a parse/decode exception to the CLI.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    return FileAnalyzer().analyze(tree)


def _render(path: Path, finding: Finding, enforce: bool) -> str:
    """Before: receive one classified finding and the activation state.

    During: choose ERROR only for blockable findings in enforce mode.

    After: return the contract-shaped diagnostic line.
    """
    level = "ERROR" if enforce and finding.blockable else "WARN"
    return (
        f"[test-load-independence] {level}: {finding.kind} "
        f"nueva/no declarada en {_display_path(path)}:{finding.line}"
    )


def main(argv: list[str] | None = None) -> int:
    """Before: receive CLI paths or default to the live ``tests/`` tree.

    During: scan every selected file and emit one line per classified finding.

    After: return 1 only when explicit enforcement sees a blockable finding.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    paths = _paths_from_args(args, TEST_ROOT)
    enforce = os.environ.get(ENFORCE_ENV) == "1"
    blocking = False
    for path in paths:
        try:
            findings = _scan_file(path)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            print(f"[test-load-independence] ERROR: cannot parse {path}: {exc}")
            blocking = True
            continue
        for finding in findings:
            print(_render(path, finding, enforce))
            blocking = blocking or (enforce and finding.blockable)
    return 1 if blocking else 0


if __name__ == "__main__":
    raise SystemExit(main())
