"""What the acceptance of the parallel suite depends on (WOT-2026-370r).

The acceptance registry says that three closings gave the same result in series
and in parallel. It must expire when something that decides that result changes:
which tests are chosen, who runs them, with which environment, or how a pass is
decided. It must not expire when a lock or a telemetry field changes. Selection
configuration files are included as well.

``ROOTS`` names the functions of ``scripts/run_pytest_safe.py`` that decide it.
``decisive_fingerprint`` hashes them with everything they use. What stays outside
cannot decide: ``noncanonical_command`` rebuilds the order before launching it,
``worker_census`` counts who ran each test, and ``seal_problem`` compares the seal
with the result written next to the evidence.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path


RUNNER = "scripts/run_pytest_safe.py"
# It judges every trial and writes the registry; the runner does not import it.
JUDGE = "scripts/suite_acceptance_registry.py"
ROOTS = (
    "_run_parallel_rehearsal",
    "_stream_canonical_parallel",
    "_load_shard_acceptance_registry",
    "_tree_fingerprints",
)
_REPO_PACKAGES = ("scripts", "runtime", "bus", "tests")
# Both copy pytest.ini's norecursedirs; changing pytest.ini expires the fingerprint.
_NEVER_ENTERED = (
    ".runtime",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".agent",
    ".tmp",
)
_NEVER_COLLECTED = ("sandbox", "deprecated", "debug")
# Code that can change what another function does or sees without naming it.
_REACH_CALLS = {"globals", "vars", "setattr", "delattr", "exec", "eval", "putenv"}
# Methods that change a list, a set or a dictionary where it is.
_CHANGES = {"add", "append", "clear", "discard", "extend", "insert", "pop"} | {
    "popitem",
    "remove",
    "reverse",
    "setdefault",
    "sort",
    "update",
}
_SIMPLE = (ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)


def _strip_docstrings(node: ast.AST) -> ast.AST:
    """Drop docstrings in place. Before: parsed node. During: walk. After: same node."""
    for item in ast.walk(node):
        body = getattr(item, "body", None)
        if (
            isinstance(
                item, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            item.body = body[1:] or [ast.Pass()]
    return node


def _names(node: ast.AST) -> set[str]:
    """Read names. Before: any node. During: walk. After: every name it mentions."""
    return {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}


def _reaches_others(node: ast.AST) -> bool:
    """Tell whether a statement can alter code or state it does not own.

    Before: ``node`` is a top-level statement of the runner.
    During: look for reflective calls, writes to an attribute of an imported
        module, and changes of ``os.environ``, ``sys.path`` or the directory.
    After: return True for any of them; the caller hashes the whole statement.
    """
    for item in ast.walk(node):
        if isinstance(item, ast.Call):
            called = ast.unparse(item.func)
            if called.rsplit(".", 1)[-1] in _REACH_CALLS or called == "os.chdir":
                return True
            if re.fullmatch(
                r"(os\.environ|sys\.path|sys\.modules)\.(?!get$|items$|copy$)\w+",
                called,
            ):
                return True
        targets = getattr(item, "targets", None) or [getattr(item, "target", None)]
        if isinstance(item, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            for target in targets:
                if isinstance(target, (ast.Attribute, ast.Subscript)) and re.match(
                    r"(os|sys|subprocess|shutil|json|Path|ast|re)\b",
                    ast.unparse(target),
                ):
                    return True
    return False


def _is_main_guard(node: ast.stmt) -> bool:
    """Spot ``if __name__ == "__main__"``. Before/During: compare. After: boolean."""
    return isinstance(node, ast.If) and "__name__" in _names(node.test)


def _statements(nodes: list[ast.stmt]) -> list[ast.stmt]:
    """List the simple statements inside. Before: nodes. During: walk. After: list."""
    kinds = (*_SIMPLE, ast.Global)
    return [i for node in nodes for i in ast.walk(node) if isinstance(i, kinds)]


def _index(tree: ast.Module) -> tuple[dict[str, list[ast.stmt]], list[ast.stmt]]:
    """Split a module into named definitions and statements that always count.

    Before: ``tree`` has no docstrings. During: file each statement under every
        name it binds; a loose statement, or one that reaches others, always counts.
    After: return both; a name bound twice keeps all its definitions.
    """
    named: dict[str, list[ast.stmt]] = {}
    always: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound = [(a.asname or a.name).split(".")[0] for a in node.names]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = getattr(node, "targets", None) or [node.target]
            bound = [t.id for t in targets if isinstance(t, ast.Name)]
        else:
            bound = []
        for name in bound:
            named.setdefault(name, []).append(node)
        loose = not bound and not _is_main_guard(node)
        entry_point = isinstance(node, ast.FunctionDef) and node.name == "main"
        if entry_point:
            # Only what it does to others: the rest cannot change the order.
            always += [item for item in _statements([node]) if _reaches_others(item)]
        elif loose or _reaches_others(node):
            always.append(node)
    return named, always


def _alters(node: ast.AST, names: Iterable[str]) -> bool:
    """Tell if a piece of code changes one of ``names``, all of the module.

    Before: ``names`` already decide. During: look for ``global``, a method that
        changes the value where it is, and a write to one of its items.
    After: return True for any of them. A local with the same name counts too:
        it is one more function in the fingerprint, never one less.
    """
    known = set(names)

    def owner(item: ast.AST | None) -> bool:
        while isinstance(item, (ast.Attribute, ast.Subscript)):
            item = item.value
        return isinstance(item, ast.Name) and item.id in known

    for item in ast.walk(node):
        if isinstance(item, ast.Global) and known & set(item.names):
            return True
        if (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Attribute)
            and item.func.attr in _CHANGES
            and owner(item.func.value)
        ):
            return True
        targets = getattr(item, "targets", None) or [getattr(item, "target", None)]
        if any(
            isinstance(t, (ast.Attribute, ast.Subscript)) and owner(t) for t in targets
        ):
            return True
    return False


def _repo_files(root: Path, node: ast.AST) -> set[str]:
    """Resolve imports of this repository. Before: node. During: map. After: paths."""
    found: set[str] = set()
    for item in ast.walk(node):
        modules: list[str] = []
        if isinstance(item, ast.ImportFrom) and item.module:
            modules = [item.module, *(f"{item.module}.{a.name}" for a in item.names)]
        elif isinstance(item, ast.Import):
            modules = [a.name for a in item.names]
        for module in modules:
            path = module.replace(".", "/") + ".py"
            if module.split(".")[0] in _REPO_PACKAGES and (root / path).is_file():
                found.add(path)
    return found


def _selection_files(root: Path) -> set[str]:
    """Find files that can alter test selection.

    Before: ``root`` is the repository whose collection rules are measured.
    During: include root-level configuration and walk ``tests`` while pruning
        ``_NEVER_ENTERED`` folders everywhere and ``_NEVER_COLLECTED`` folders
        at its root.
    After: return slash-normalized relative paths, except ``tests/conftest.py``.
    """
    found = {
        name
        for name in ("conftest.py", "pytest.toml", ".pytest.toml")
        if (root / name).is_file()
    }
    tests = root / "tests"
    for folder, folders, names in os.walk(tests):
        folders[:] = [
            name
            for name in folders
            if name not in _NEVER_ENTERED
            and not (Path(folder) == tests and name in _NEVER_COLLECTED)
        ]
        for name in names:
            if name == "conftest.py":
                relative = (Path(folder) / name).relative_to(root).as_posix()
                if relative != "tests/conftest.py":
                    found.add(relative)
    return found


def decisive_parts(root: Path) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Collect what decides a parallel run.

    Before: ``root`` holds the runner. During: follow every name from ``ROOTS``
        until nothing new appears; add who rebinds one of them with ``global``
        and files that can change test selection.
    After: return ``{name: [code]}`` and ``{repository file: sha256}``. A missing
        root raises ``ValueError``: it must never look like an unchanged one.
    """
    tree = _strip_docstrings(ast.parse((root / RUNNER).read_text(encoding="utf-8")))
    named, always = _index(tree)
    absent = [name for name in ROOTS if name not in named]
    if absent:
        raise ValueError(f"faltan raices en {RUNNER}: {absent}")
    parts: dict[str, list[str]] = {"": [ast.dump(node) for node in always]}
    nodes = list(always)
    pending = {*ROOTS, *(name for node in always for name in _names(node))}
    while pending := {name for name in pending if name in named and name not in parts}:
        found = [node for name in pending for node in named[name]]
        parts.update({n: [ast.dump(node) for node in named[n]] for n in pending})
        nodes.extend(found)
        pending = {name for node in found for name in _names(node)}
        pending |= {
            name
            for name, found in named.items()
            if name != "main" and any(_alters(node, parts) for node in found)
        }
    # ``main`` is not in: only what it changes of the rest.
    altered = [n for n in _statements(named.get("main", [])) if _alters(n, parts)]
    parts["main()"] = [ast.dump(node) for node in altered]
    files = {path for node in nodes for path in _repo_files(root, node)}
    files |= {"scripts/parallel_contract.py", JUDGE}
    pending = set(files)
    while pending:  # what those files import, too
        path = root / pending.pop()
        new = _repo_files(root, ast.parse(path.read_text(encoding="utf-8"))) - files
        new.discard(RUNNER)  # it counts by its parts, not whole
        files |= new
        pending |= new
    files |= _selection_files(root)
    return parts, {
        path: hashlib.sha256((root / path).read_bytes()).hexdigest()
        for path in sorted(files)
    }


def decisive_fingerprint(root: Path) -> str:
    """Hash the decisive parts. Before: root. During: collect. After: sha256 hex."""
    payload = json.dumps(decisive_parts(Path(root)), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def noncanonical_command(command: list[str], expected: list[str]) -> str | None:
    """Compare the order about to run with the one rebuilt from the contract.

    Before: ``expected`` was built inside the fingerprinted code.
    During: compare the interpreter by file and the rest literally, in order.
    After: return None, or the first difference. Nothing has run yet.
    """
    if not command or not expected:
        return "orden vacia"
    left, right = (
        os.path.normcase(os.path.realpath(order[0])) for order in (command, expected)
    )
    if left != right:
        return f"otro interprete: {command[0]}"
    if command[1:] != expected[1:]:
        extra = [a for a in command[1:] if a not in expected]
        lost = [a for a in expected[1:] if a not in command]
        return f"orden distinta de la canonica: sobra {extra}, falta {lost}"
    return None


def worker_census(
    directory: Path, workers: int, tests: Iterable[str]
) -> tuple[dict[str, int], list[dict[str, object]]]:
    """Count which processes delivered evidence, and of which tests.

    Before: the run is over; ``tests`` are the ids that have a result.
    During: read the report of every worker. Ids are compared with ``/`` for
        ``\\\\``, which is how the result file writes them.
    After: return ``{worker: tests}`` and one leak per kind of mismatch: a worker
        missing or not asked for, one without tests, and tests with a result and
        no evidence, evidence and no result, or evidence twice.
    """
    census: dict[str, int] = {}
    seen: Counter[str] = Counter()
    repeated: list[str] = []
    for path in sorted(Path(directory).glob("state-*.json")):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if report["process_role"] != "worker":
                continue
            name = str(report["worker_id"])
            ids = [str(t["nodeid"]).replace("\\", "/") for t in report["tests"]]
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            continue  # already reported as unreadable by _rehearsal_leaks
        if name in census:
            repeated.append(name)
        census[name] = census.get(name, 0) + len(ids)
        seen.update(ids)
    asked = {f"gw{index}" for index in range(workers)}
    results = {str(item).replace("\\", "/") for item in tests}
    problems = {
        "workers_missing": sorted(asked - set(census)),
        "workers_unexpected": sorted({*(set(census) - asked), *repeated}),
        "workers_idle": sorted(name for name, count in census.items() if not count),
        "tests_without_evidence": sorted(results - set(seen)),
        "tests_without_result": sorted(set(seen) - results),
        "tests_twice": sorted(name for name, count in seen.items() if count > 1),
    }
    return census, [
        {"kind": kind, "count": len(found), "examples": found[:3]}
        for kind, found in problems.items()
        if found
    ]


def seal_problem(seal: Mapping[str, object]) -> str | None:
    """Contrast a parallel seal with the result its own evidence recorded.

    Before: ``seal`` is a finished ``last-run.json`` of the whole suite.
    During: serial seals are left alone. A parallel one needs
        ``parallel_result``, written by the fingerprinted code.
    After: return None when they agree, otherwise why the seal is not evidence.
    """
    xdist, result = seal.get("xdist"), seal.get("parallel_result")
    if not isinstance(xdist, Mapping) or xdist.get("enabled") is not True:
        return None if result is None else "sello en serie con parallel_result"
    if not isinstance(result, Mapping):
        return "sello en paralelo sin parallel_result"
    if seal.get("exit_code") == 0 and result.get("exit_code") != 0:
        return f"sello verde, pero la corrida dio {result.get('exit_code')!r}"
    claimed, proved = seal.get("passed"), result.get("passed")
    if not isinstance(claimed, int) or not isinstance(proved, int) or claimed > proved:
        return f"el sello dice {claimed!r} aprobadas y la corrida {proved!r}"
    census = result.get("workers")
    if not isinstance(census, Mapping) or len(census) != xdist.get("workers"):
        return "los procesos contados no son los pedidos"
    if sum(census.values()) < claimed:
        return f"{claimed} aprobadas y evidencia de {sum(census.values())}"
    return None
