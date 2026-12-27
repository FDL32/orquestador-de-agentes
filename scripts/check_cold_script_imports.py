#!/usr/bin/env python3
"""Guard for ``scripts.*`` imports in scripts executed by absolute path.

Before: receive either the motor tree or the staged script paths supplied by
        pre-commit.
During: collect reachable imports with AST exclusions, execute each module body
        in an isolated subprocess, and resolve deferred imports with
        ``importlib.util.find_spec``.
After: return one for every undeclared cold-import finding, or zero when the
       complete selected surface resolves (including an explicit staged skip).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path


_MOTOR_ROOT = Path(__file__).resolve().parent.parent
_RESULT_MARKER = "__COLD_SCRIPT_RESULT__"
# cuatro sondas a la vez; ocho apenas gana y carga el doble la maquina.
_WORKERS = 4
_PROBE = r"""
import importlib.util
import json
from pathlib import Path
import runpy
import sys

script = Path(sys.argv[1]).resolve()
function_modules = sys.argv[2:]
sys.path[0] = str(script.parent)
result = {"module_error": None, "unresolved": []}
try:
    runpy.run_path(str(script), run_name="__cold_script_probe__")
except BaseException as exc:
    result["module_error"] = f"{type(exc).__name__}: {exc}"
else:
    for module_name in function_modules:
        try:
            spec = importlib.util.find_spec(module_name)
        except BaseException as exc:
            result["unresolved"].append(
                {"module": module_name, "error": f"{type(exc).__name__}: {exc}"}
            )
        else:
            if spec is None:
                result["unresolved"].append(
                    {"module": module_name, "error": "find_spec returned None"}
                )
print("__COLD_SCRIPT_RESULT__" + json.dumps(result, ensure_ascii=False))
"""


@dataclass(frozen=True)
class ImportRecord:
    """One reachable absolute ``scripts.*`` import found in a script."""

    module: str
    line: int
    kind: str
    function: ast.FunctionDef | ast.AsyncFunctionDef | None
    module_dir: Path | None


@dataclass(frozen=True)
class Finding:
    """One cold execution finding before optional debt suppression."""

    kind: str
    script: str
    module: str
    line: int
    detail: str


def _dotted_name(node: ast.AST) -> str:
    """Before: receive a Name or Attribute expression.
    During: reconstruct its dotted spelling without evaluating user code.
    After: return an empty string for expressions that are not dotted names.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else ""
    return ""


def _is_type_checking(test: ast.AST) -> bool:
    """Before: inspect an if-test that may guard type-only imports.
    During: accept both ``TYPE_CHECKING`` and ``typing.TYPE_CHECKING`` forms.
    After: return whether the test denotes the type-checking branch.
    """
    return _dotted_name(test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}


def _is_main_guard(test: ast.AST) -> bool:
    """Before: inspect an if-test from a module.
    During: match the canonical ``__name__ == "__main__"`` expression in either
        operand order.
    After: return whether the body is the script's runtime entrypoint branch.
    """
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq) or len(test.comparators) != 1:
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    """Before: receive one except handler from a try statement.
    During: recognize the import-related and broad exception handlers allowed by
        R2, including a bare handler.
    After: return whether imports in that try body are optional by contract.
    """
    if handler.type is None:
        return True
    names: set[str] = set()
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for node in nodes:
        name = _dotted_name(node)
        names.add(name.rsplit(".", 1)[-1])
    return bool(names & {"ImportError", "ModuleNotFoundError", "Exception"})


def _sibling_module_names(tree: ast.Try, script_dir: Path) -> set[str]:
    """Before: receive a try block and the directory of its script.
    During: find bare imports whose top-level sibling module exists beside it.
    After: return the names that authorize the R2b dual-import exclusion.
    """
    names: set[str] = set()
    for node in ast.walk(ast.Module(body=tree.body, type_ignores=[])):
        if isinstance(node, ast.Import):
            candidates = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            candidates = [node.module]
        else:
            continue
        for candidate in candidates:
            if candidate.startswith("scripts"):
                continue
            top = candidate.split(".", 1)[0]
            if (script_dir / f"{top}.py").is_file() or (
                script_dir / top / "__init__.py"
            ).is_file():
                names.add(top)
    return names


def _is_dual_script_import(module: str, sibling_names: set[str]) -> bool:
    """Before: receive a scripts module and R2b sibling names.
    During: compare the first module component after the scripts package.
    After: return whether the handler import is the accepted dual form.
    """
    if not module.startswith("scripts."):
        return False
    remainder = module.removeprefix("scripts.")
    return remainder.split(".", 1)[0] in sibling_names


class _ImportCollector(ast.NodeVisitor):
    """Collect reachable scripts imports while preserving function context."""

    def __init__(self, script_dir: Path, root: Path) -> None:
        self.script_dir = script_dir
        self.root = root.resolve()
        self.records: list[ImportRecord] = []
        self.module_helpers: set[str] = set()
        self._functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        self._suppressed = False
        self._dual_siblings: set[str] = set()

    def collect(self, tree: ast.Module) -> tuple[list[ImportRecord], set[str]]:
        """Before: receive a parsed script module.
        During: visit all executable branches except excluded AST regions.
        After: return imports and module-level bootstrap helper names.
        """
        for node in tree.body:
            self.visit(node)
        for node in tree.body:
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and _has_path_mutation(node):
                self.module_helpers.add(node.name)
        return self.records, self.module_helpers

    def _visit_block(
        self,
        body: Iterable[ast.stmt],
        *,
        suppressed: bool | None = None,
        dual_siblings: set[str] | None = None,
    ) -> None:
        old_suppressed = self._suppressed
        old_dual = self._dual_siblings
        if suppressed is not None:
            self._suppressed = suppressed
        if dual_siblings is not None:
            self._dual_siblings = dual_siblings
        for node in body:
            self.visit(node)
        self._suppressed = old_suppressed
        self._dual_siblings = old_dual

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._functions.append(node)
        self._visit_block(node.body)
        self._functions.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._functions.append(node)
        self._visit_block(node.body)
        self._functions.pop()

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking(node.test) or _is_main_guard(node.test):
            self._visit_block(node.orelse)
            return
        self.visit(node.test)
        self._visit_block(node.body)
        self._visit_block(node.orelse)

    def visit_Try(self, node: ast.Try) -> None:
        suppress_body = any(
            _handler_catches_import_error(handler) for handler in node.handlers
        )
        dual_siblings = _sibling_module_names(node, self.script_dir)
        self._visit_block(node.body, suppressed=self._suppressed or suppress_body)
        for handler in node.handlers:
            self._visit_block(handler.body, dual_siblings=dual_siblings)
        self._visit_block(node.orelse)
        self._visit_block(node.finalbody)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            module_dir = self._module_dir(alias.name)
            if (
                alias.name.startswith("scripts") or module_dir is not None
            ) and not self._excluded(alias.name):
                self._record(alias.name, node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if (
            node.level == 0
            and node.module
            and (
                node.module.startswith("scripts")
                or self._module_dir(node.module) is not None
            )
            and not self._excluded(node.module)
        ):
            self._record(node.module, node)

    def _excluded(self, module: str) -> bool:
        return self._suppressed or _is_dual_script_import(module, self._dual_siblings)

    def _record(self, module: str, node: ast.AST) -> None:
        module_dir = self._module_dir(module)
        self.records.append(
            ImportRecord(
                module=module,
                line=getattr(node, "lineno", 0),
                kind="FUNCION" if self._functions else "MODULO",
                function=self._functions[-1] if self._functions else None,
                module_dir=module_dir,
            )
        )

    def _module_dir(self, module: str) -> Path | None:
        """Before: receive an absolute import spelling.
        During: retain the existing ``scripts`` class and detect only motor
            modules outside the script directory.
        After: return the module directory or ``None`` for out-of-scope names.
        """
        if module.startswith("scripts"):
            return None
        top = module.split(".", 1)[0]
        if top in sys.stdlib_module_names or top in {"scripts", "__future__"}:
            return None
        if (self.script_dir / f"{top}.py").is_file() or (
            self.script_dir / top
        ).is_dir():
            return None
        root_module = self.root / top
        agent_module = self.root / ".agent" / top
        if (
            root_module.with_suffix(".py").is_file()
            or (root_module / "__init__.py").is_file()
        ):
            return self.root
        if (
            agent_module.with_suffix(".py").is_file()
            or (agent_module / "__init__.py").is_file()
        ):
            return self.root / ".agent"
        return None


def _path_mutation_call(node: ast.AST) -> str | None:
    """Before: inspect one AST node for a sys.path mutation call.
    During: distinguish insert from append without executing the expression.
    After: return the operation name or None.
    """
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    if _dotted_name(node.func.value) != "sys.path":
        return None
    return node.func.attr if node.func.attr in {"insert", "append"} else None


def _has_path_mutation(node: ast.AST) -> bool:
    """Before: receive a module-level helper definition.
    During: inspect its body for either accepted path mutation operation.
    After: return whether R3g may treat calls to this helper as bootstrap calls.
    """
    return any(_path_mutation_call(candidate) for candidate in ast.walk(node))


def _iter_function_nodes(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> Iterable[ast.AST]:
    """Before: receive a function whose direct execution order matters.
    During: yield descendants in source order while not entering nested defs.
    After: callers can inspect only operations that can precede the import.
    """
    pending = list(reversed(function.body))
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        children = list(ast.iter_child_nodes(node))
        pending.extend(reversed(children))


def _static_path(  # noqa: C901
    node: ast.AST,
    script: Path,
    aliases: dict[str, Path],
    *,
    allow_division: bool = False,
) -> Path | None:
    """Before: evaluate only the closed R3f Path expression grammar.
    During: resolve ``__file__``, Path, resolve, parent, parents[n], str, and
        simple aliases without calling arbitrary code.
    After: return a resolved path or None when static evaluation is impossible.
    """
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return script.resolve()
        return aliases.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        path = Path(node.value)
        return path.resolve() if path.is_absolute() else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in {"str", "Path"} and len(node.args) == 1:
            return _static_path(
                node.args[0], script, aliases, allow_division=allow_division
            )
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "resolve" and len(node.args) == 0:
            return _static_path(
                node.func.value, script, aliases, allow_division=allow_division
            )
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _static_path(node.value, script, aliases, allow_division=allow_division)
        return base.parent if base is not None else None
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
        if node.value.attr != "parents":
            return None
        base = _static_path(
            node.value.value, script, aliases, allow_division=allow_division
        )
        index = node.slice
        if (
            base is None
            or not isinstance(index, ast.Constant)
            or not isinstance(index.value, int)
        ):
            return None
        try:
            return base.parents[index.value]
        except IndexError:
            return None
    if (
        allow_division
        and isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and isinstance(node.right.value, str)
    ):
        base = _static_path(node.left, script, aliases, allow_division=True)
        return base / node.right.value if base is not None else None
    return None


def _function_bootstraps(  # noqa: C901
    record: ImportRecord,
    script: Path,
    root: Path,
    module_helpers: set[str],
) -> bool:
    """Before: receive a deferred import and its containing function.
    During: apply R3f static evaluation and R3g local-helper detection only to
        statements preceding the import.
    After: return whether the import is intentionally excluded from resolution.
    """
    function = record.function
    if function is None:
        return False
    aliases: dict[str, Path] = {}
    nodes = sorted(
        _iter_function_nodes(function),
        key=lambda candidate: (
            getattr(candidate, "lineno", 0),
            getattr(candidate, "col_offset", 0),
        ),
    )
    for node in nodes:
        line = getattr(node, "lineno", 0)
        if line >= record.line:
            continue
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                value = _static_path(
                    node.value,
                    script,
                    aliases,
                    allow_division=record.module_dir is not None,
                )
                if value is not None:
                    aliases[target.id] = value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            value = (
                _static_path(
                    node.value,
                    script,
                    aliases,
                    allow_division=record.module_dir is not None,
                )
                if node.value
                else None
            )
            if value is not None:
                aliases[node.target.id] = value
        elif isinstance(node, ast.Call):
            operation = _path_mutation_call(node)
            if operation:
                argument = (
                    node.args[1]
                    if operation == "insert" and len(node.args) > 1
                    else (node.args[0] if operation == "append" and node.args else None)
                )
                if argument is not None:
                    expected = record.module_dir or root.resolve()
                    evaluated = _static_path(
                        argument,
                        script,
                        aliases,
                        allow_division=record.module_dir is not None,
                    )
                    if evaluated == expected or (
                        record.module_dir is not None and evaluated is None
                    ):
                        return True
            if isinstance(node.func, ast.Name) and node.func.id in module_helpers:
                return True
    return False


def _has_main_block(tree: ast.Module) -> bool:
    """Before: receive a parsed script.
    During: look for the canonical main guard anywhere in the module AST.
    After: return whether the file is a script in this guard's denominator.
    """
    return any(
        isinstance(node, ast.If) and _is_main_guard(node.test)
        for node in ast.walk(tree)
    )


def _relative_script(root: Path, script: Path) -> str:
    """Before: receive a motor root and an in-tree script path.
    During: normalize the path to stable POSIX debt/output spelling.
    After: return the root-relative path with forward slashes.
    """
    try:
        return script.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return script.resolve().as_posix()


def _cold_probe(
    script: Path, function_modules: list[str]
) -> tuple[str | None, dict[str, str]]:
    """Before: receive a script and deferred modules to resolve.
    During: launch an isolated ``-I`` child with the script directory restored as
        ``sys.path[0]`` and run only the module body.
    After: return a module error and per-module resolution errors.
    """
    environment = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONSAFEPATH", "PYTHONHOME"):
        environment.pop(name, None)
    environment["PYTHONIOENCODING"] = "utf-8"
    with tempfile.TemporaryDirectory(prefix="cold-script-") as cwd:
        try:
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-I", "-c", _PROBE, str(script), *function_modules],
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"{type(exc).__name__}: {exc}", {}
    marker = _RESULT_MARKER
    payload = None
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(marker):
            try:
                payload = json.loads(line.removeprefix(marker))
            except json.JSONDecodeError:
                payload = None
            break
    if not isinstance(payload, dict):
        detail = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"child rc={result.returncode}"
        )
        return detail, {}
    module_error = payload.get("module_error")
    unresolved = {
        item.get("module", ""): item.get("error", "find_spec failed")
        for item in payload.get("unresolved", [])
        if isinstance(item, dict) and item.get("module")
    }
    return module_error, unresolved


def _load_debt(path: Path | None) -> list[dict[str, str]]:
    """Before: receive an optional test debt JSON path.
    During: parse a list of route/module/kind/owner mappings fail-closed.
    After: return normalized debt rows, or raise a controlled ValueError.
    """
    if path is None:
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"debt file unreadable: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError("debt file must contain a list")
    rows: list[dict[str, str]] = []
    for row in raw:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) and row.get(key)
            for key in ("script", "module", "owner")
        ):
            raise ValueError("debt rows require script, module and owner")
        normalized = {
            key: str(value) for key, value in row.items() if isinstance(value, str)
        }
        rows.append(normalized)
    return rows


def _apply_debt(
    findings: list[Finding],
    debt: list[dict[str, str]],
) -> tuple[list[Finding], list[dict[str, str]]]:
    """Before: receive findings and declared debt rows.
    During: suppress exact live rows and retain unused rows as stale debt.
    After: return unsuppressed findings and stale declarations.
    """
    remaining = list(debt)
    active: list[Finding] = []
    for finding in findings:
        match = next(
            (
                row
                for row in remaining
                if row["script"] == finding.script
                and row["module"] == finding.module
                and row.get("kind", finding.kind) == finding.kind
            ),
            None,
        )
        if match is None:
            active.append(finding)
        else:
            remaining.remove(match)
            print(
                f"[check-cold] DEUDA suprimida {finding.script}:{finding.line} "
                f"{finding.module} owner={match['owner']}"
            )
    return active, remaining


def _collect_scripts(root: Path, staged: list[str] | None) -> list[Path]:
    """Before: receive the motor root and optional pre-commit file list.
    During: select only staged paths or all Python scripts below ``scripts/``.
    After: return a sorted, existing path list without silently widening scope.
    """
    if staged is None:
        return sorted(
            path for path in (root / "scripts").rglob("*.py") if path.is_file()
        )
    paths: list[Path] = []
    for raw in staged:
        candidate = Path(raw)
        path = candidate if candidate.is_absolute() else root / candidate
        path = path.resolve()
        if not path.is_file():
            raise ValueError(f"staged file not found: {raw}")
        paths.append(path)
    return sorted(set(paths))


def _analyze_script(root: Path, script: Path) -> tuple[list[Finding], int, int]:
    """Before: receive one candidate Python script.
    During: parse imports, run the cold module probe, and apply D2's short circuit.
    After: return every raw finding for this script.
    """
    try:
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    except (OSError, SyntaxError) as exc:
        return (
            [Finding("AST_ERROR", _relative_script(root, script), "", 0, str(exc))],
            0,
            0,
        )
    if not _has_main_block(tree):
        return [], 0, 0
    collector = _ImportCollector(script.parent, root)
    records, helpers = collector.collect(tree)
    scripts_sites = sum(record.module.startswith("scripts") for record in records)
    motor_sites = sum(record.module_dir is not None for record in records)
    records = [
        record
        for record in records
        if record.kind == "MODULO"
        or not _function_bootstraps(record, script, root, helpers)
    ]
    module_records = [record for record in records if record.kind == "MODULO"]
    function_records = [record for record in records if record.kind == "FUNCION"]
    module_error, unresolved = _cold_probe(
        script,
        sorted({record.module for record in function_records}),
    )
    relative = _relative_script(root, script)
    if module_error is not None:
        return (
            [
                Finding(
                    "MODULO_ROTO", relative, record.module, record.line, module_error
                )
                for record in (module_records or function_records)
            ],
            scripts_sites,
            motor_sites,
        )
    return (
        [
            Finding(
                "NO_RESUELVE",
                relative,
                record.module,
                record.line,
                unresolved[record.module],
            )
            for record in function_records
            if record.module in unresolved
        ],
        scripts_sites,
        motor_sites,
    )


def main(argv: list[str] | None = None) -> int:
    """Before: receive the complete guard CLI, including optional staged files.
    During: analyze up to four selected scripts at once when there is more than
        one script, suppress only live declared debt, and publish deterministic
        findings in the input order.
    After: return zero for a clean selected surface or explicit staged skip.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--motor-root", type=Path, default=_MOTOR_ROOT)
    parser.add_argument("--staged", nargs="*", default=None)
    parser.add_argument("--debt-file", type=Path, default=None)
    args = parser.parse_args(argv)
    root = args.motor_root.resolve()
    if args.staged is not None and not args.staged:
        print("[check-cold] SKIP EXPLICITO N=0 hallazgos=0")
        return 0
    try:
        scripts = _collect_scripts(root, args.staged)
        debt = _load_debt(args.debt_file)
        if len(scripts) > 1:
            with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
                analyzed = list(pool.map(partial(_analyze_script, root), scripts))
        else:
            analyzed = [_analyze_script(root, script) for script in scripts]
        findings = [finding for rows, _, _ in analyzed for finding in rows]
        scripts_sites = sum(scripts_count for _, scripts_count, _ in analyzed)
        motor_sites = sum(motor_count for _, _, motor_count in analyzed)
        findings, stale = _apply_debt(findings, debt)
    except ValueError as exc:
        print(f"[check-cold] ERROR: {exc}", file=sys.stderr)
        return 1
    for row in stale:
        print(
            f"[check-cold] STALE deuda {row['script']} {row['module']} "
            f"owner={row['owner']}"
        )
    for finding in findings:
        print(
            f"[check-cold] {finding.kind} {finding.script}:{finding.line} "
            f"{finding.module} {finding.detail}"
        )
    print(f"[check-cold] sitios scripts={scripts_sites} motor={motor_sites}")
    print(f"[check-cold] N={len(scripts)} hallazgos={len(findings) + len(stale)}")
    return int(bool(findings or stale))


if __name__ == "__main__":
    raise SystemExit(main())
