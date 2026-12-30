"""Discover and optionally run a bounded suite preflight without touching seals."""

from __future__ import annotations

import argparse
import ast
import builtins
import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext, suppress
from pathlib import Path

import yaml


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from scripts.flight.repo_walk_tests import find_repo_walking_tests  # noqa: E402


SCHEMA_VERSION = 1
CMDLINE_BUDGET = 28000
SECOND_TRANCHE_BUDGET_SECONDS = 600
# WOT-2026-428m: 20 of the 148 deliveries of 25 to 29 December added more than
# this, and they add up to two thirds of the seconds added by all of them.
NEW_TESTS_MAX_SECONDS = 30
COST_BASE_ENV = "COSTE_PRUEBAS_BASE"
COST_OUTPUT_ENV = "COSTE_PRUEBAS_SALIDA"
_COST_TRAILER = re.compile(r"^ *Pruebas-coste: *\S", re.MULTILINE)
DEFAULT_HISTORY = Path(".agent/runtime/pytest-safe/run_history.jsonl")
DEFAULT_OUTPUT = Path(".agent/runtime/pytest-safe/last-preflight.json")
DEFAULT_LAST_RUN = Path(".agent/runtime/pytest-safe/last-run.json")
EXCLUDED_TEST_DIRECTORIES = frozenset({"sandbox", "debug", "deprecated"})
_PRODUCER_CITATION = re.compile(r"^(?P<path>.+):(?P<line>[1-9][0-9]*)$")
_BLOCK_TYPES = (
    ast.If,
    ast.For,
    ast.While,
    ast.With,
    ast.Match,
    ast.Try,
    getattr(ast, "TryStar", ast.Try),
)


def _normalise_path(value: str) -> str:
    """Return a stable repository-relative spelling for a Git path.

    Before: a path may use Windows or POSIX separators and an optional ``./``.
    During: separators are normalised and the harmless prefix is removed.
    After: return the path in the spelling used by pytest node-ids.
    """
    path = value.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _run_git(project_root: Path, *args: str, raw: bool = False) -> str:
    """Run a read-only Git command and return stdout or raise a clear error.

    Before: ``project_root`` is a Git repository and ``args`` is a fixed
        read-only query supplied by this module.
    During: execute Git without a shell and capture its textual result.
    After: return stdout, optionally preserving its delimiters and whitespace;
        a non-zero command raises ``RuntimeError``.
    """
    result = subprocess.run(  # noqa: S603 - fixed read-only Git command
        ["git", *args],  # noqa: S607
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git fallo rc={result.returncode}: {detail}")
    return result.stdout if raw else result.stdout.strip()


def _working_tree_entries(project_root: Path) -> list[tuple[str, str]]:
    """Return Git's staged, unstaged, deleted and untracked paths.

    Before: ``project_root`` is the repository whose delivery tree is being
        measured.
    During: read porcelain status with NUL separators and retain the status
        code plus the path, including untracked files.
    After: return deterministic path entries suitable for selection and a
        content fingerprint; Git failures remain explicit.
    """
    raw = _run_git(
        project_root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        raw=True,
    )
    # Preserve spaces in the first status record: an unstaged-only entry starts
    # with a literal space.  Only the NUL terminator of the complete output is
    # discarded, never whitespace from a path or status code.
    records = [record for record in raw.rstrip("\x00").split("\x00") if record]
    entries: list[tuple[str, str]] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        status = record[:2]
        path = _normalise_path(record[3:])
        entries.append((status, path))
        if status[0] in {"R", "C"} and index < len(records):
            # Porcelain v1 -z emits the rename/copy origin as a bare second
            # token, without another XY status prefix.
            index += 1
    return sorted(set(entries))


def _working_tree_files(project_root: Path) -> list[str]:
    """Return all paths changed in the working tree, including new files."""
    return sorted({path for _status, path in _working_tree_entries(project_root)})


def capture_tree_fingerprint(project_root: Path) -> str:
    """Hash staged, unstaged and untracked tree state for gate freshness.

    Before: ``project_root`` is readable and is a Git repository.
    During: hash status, normalized path names and current file bytes; deleted
        paths contribute an explicit deletion marker.
    After: return a SHA-256 digest that changes when any measured tree entry
        or its content changes.
    """
    digest = hashlib.sha256()
    for status, relative in _working_tree_entries(project_root):
        path = project_root / Path(relative)
        try:
            content = path.read_bytes() if path.is_file() else b"<deleted>"
        except OSError as exc:
            raise RuntimeError(f"huella ilegible para {relative}: {exc}") from exc
        digest.update(status.encode("utf-8"))
        digest.update(b"\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).digest())
        digest.update(b"\0")
    return digest.hexdigest()


def evidence_is_current(project_root: Path, report: dict) -> tuple[bool, str]:
    """Check that a gate report still describes the current delivery tree.

    Before: ``report`` is a gate report containing a full ``head`` and tree
        fingerprint.
    During: resolve HEAD and recompute the fingerprint without mutating files.
    After: return ``(True, reason)`` only when both values match; any read or
        resolution failure is a blocking, explicit reason.
    """
    expected_head = report.get("head")
    expected_fingerprint = report.get("tree_fingerprint")
    if not isinstance(expected_head, str) or not expected_head:
        return False, "evidencia sin SHA completo"
    if not isinstance(expected_fingerprint, str) or not expected_fingerprint:
        return False, "evidencia sin huella del arbol"
    try:
        actual_head = _run_git(project_root, "rev-parse", "HEAD")
        actual_fingerprint = capture_tree_fingerprint(project_root)
    except (OSError, RuntimeError) as exc:
        return False, f"evidencia no evaluable al entrar: {exc}"
    if actual_head != expected_head:
        return False, f"SHA cambio: evidencia={expected_head}, actual={actual_head}"
    if actual_fingerprint != expected_fingerprint:
        return False, "la huella del arbol cambio desde la puerta"
    return True, "SHA y huella siguen vigentes"


def _is_test_file(path: str) -> bool:
    """Return whether a relative path is a live pytest test file candidate.

    Before: ``path`` is a repository-relative path from Git or a fixture.
    During: require a ``tests/`` path named ``test_*.py`` and exclude pytest's
        sandbox, debug and deprecated trees.
    After: return a pure boolean without reading or writing the filesystem.
    """
    normalised = _normalise_path(path)
    parts = normalised.split("/")
    return (
        normalised.startswith("tests/")
        and normalised.endswith(".py")
        and Path(normalised).name.startswith("test_")
        and not EXCLUDED_TEST_DIRECTORIES.intersection(parts)
    )


def _test_files(project_root: Path) -> list[str]:
    """Return tracked live test files in deterministic order.

    Before: ``project_root`` may contain thousands of files but only tracked
        pytest test files are part of the preflight universe.
    During: ask Git for the test globs and filter the same excluded trees as the
        suite census.
    After: return unique sorted relative paths; a Git failure is explicit.
    """
    output = _run_git(
        project_root,
        "ls-files",
        "--",
        "tests/**/test_*.py",
        "tests/test_*.py",
    )
    return sorted(
        {_normalise_path(line) for line in output.splitlines() if _is_test_file(line)}
    )


def _nodeids_for_file(project_root: Path, relative_path: str) -> list[str]:
    """Enumerate pytest node-ids, or the whole file when collection is uncertain.

    Before: ``relative_path`` names a Python test file.
    During: parse its AST, inspect ordinary definitions beginning with ``test_``
        and return the whole file when an AST construct could make pytest
        collect something the explicit enumeration cannot name safely.
    After: return sorted node-ids, or the file path when collection is
        unreadable, empty or potentially incomplete; running the whole file
        never runs fewer tests.
    """
    path = project_root / Path(relative_path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeError, SyntaxError):
        return [relative_path]

    if _has_unenumerated_collectable(tree):
        return [relative_path]

    nodeids: list[str] = []
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            nodeids.append(f"{relative_path}::{node.name}")
        elif isinstance(node, ast.ClassDef):
            nodeids.extend(
                f"{relative_path}::{node.name}::{child.name}"
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name.startswith("test_")
            )
    return sorted(nodeids) or [relative_path]


def _strip_subscripts(node: ast.AST) -> ast.AST:
    """Remove subscription syntax from a class base expression."""
    while isinstance(node, ast.Subscript):
        node = node.value
    return node


def _binding_names(target: ast.AST) -> list[str]:
    """Return names bound by an assignment target, including unpacking."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for child in target.elts for name in _binding_names(child)]
    if isinstance(target, ast.Starred):
        return _binding_names(target.value)
    return []


def _class_names_and_unittest_bindings(  # noqa: C901
    tree: ast.Module,
) -> tuple[set[str], set[str], set[str]]:
    """Collect local class names and safe unittest bindings outside functions."""
    class_names: set[str] = set()
    unittest_modules: set[str] = set()
    unittest_names: set[str] = set()

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "unittest":
                    unittest_modules.add(alias.asname or "unittest")
        elif isinstance(node, ast.ImportFrom) and node.module == "unittest":
            for alias in node.names:
                if (
                    alias.name in {"TestCase", "IsolatedAsyncioTestCase"}
                    and not alias.asname
                ):
                    unittest_names.add(alias.name)

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                class_names.add(node.name)
                visit(node.body)
            elif isinstance(node, _BLOCK_TYPES):
                for child in _block_children(node):
                    visit(child)

    visit(tree.body)
    return class_names, unittest_modules, unittest_names


def _block_children(node: ast.AST) -> list[list[ast.stmt]]:
    """Return statement branches belonging to one supported block."""
    if isinstance(node, ast.With):
        return [node.body]
    if isinstance(node, (ast.If, ast.For, ast.While)):
        return [node.body, node.orelse]
    if isinstance(node, ast.Match):
        return [case.body for case in node.cases]
    if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
        branches = [node.body, node.orelse, node.finalbody]
        branches.extend(handler.body for handler in node.handlers)
        return branches
    return []


def _is_collectable_name(name: str) -> bool:
    """Return whether pytest's conventional test-name prefix can collect it."""
    return name.startswith("test") or name.startswith("Test")


def _import_binds_collectable(node: ast.Import | ast.ImportFrom) -> bool:
    """Return whether an import binds a conventional collectable name."""
    if isinstance(node, ast.Import):
        return any(
            _is_collectable_name(alias.asname or alias.name.split(".", 1)[0])
            for alias in node.names
        )
    return any(
        alias.name == "*" or _is_collectable_name(alias.asname or alias.name)
        for alias in node.names
    )


def _dubious_class_base(
    base: ast.expr,
    class_names: set[str],
    unittest_modules: set[str],
    unittest_names: set[str],
) -> bool:
    """Return whether a class base cannot be proven safe to enumerate."""
    base = _strip_subscripts(base)
    if isinstance(base, ast.Name):
        if base.id in class_names:
            return True
        return base.id not in dir(builtins) and base.id not in unittest_names
    if isinstance(base, ast.Attribute):
        if base.attr in dir(builtins):
            return False
        return not (
            isinstance(base.value, ast.Name)
            and base.value.id in unittest_modules
            and base.attr in {"TestCase", "IsolatedAsyncioTestCase"}
        )
    return True


def _has_unenumerated_collectable(tree: ast.Module) -> bool:  # noqa: C901
    """Detect collection shapes that the ordinary AST node-id walk cannot name."""
    class_names, unittest_modules, unittest_names = _class_names_and_unittest_bindings(
        tree
    )

    def scan(  # noqa: C901
        statements: list[ast.stmt], *, in_class: bool, in_block: bool
    ) -> bool:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                if any(
                    _dubious_class_base(
                        base, class_names, unittest_modules, unittest_names
                    )
                    for base in node.bases
                ):
                    return True
                if in_block or (
                    in_class and (node.name.startswith("Test") or node.bases)
                ):
                    return True
                if scan(node.body, in_class=True, in_block=False):
                    return True
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test") and (
                    in_block or not node.name.startswith("test_")
                ):
                    return True
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if any(
                    _is_collectable_name(name)
                    for target in targets
                    for name in _binding_names(target)
                ):
                    return True
                continue
            if isinstance(
                node, (ast.Import, ast.ImportFrom)
            ) and _import_binds_collectable(node):
                return True
            if isinstance(node, _BLOCK_TYPES):
                if isinstance(node, (ast.For, ast.With)):
                    target = node.target if isinstance(node, ast.For) else None
                    if target is not None and any(
                        _is_collectable_name(name) for name in _binding_names(target)
                    ):
                        return True
                    if isinstance(node, ast.With) and any(
                        item.optional_vars is not None
                        and any(
                            _is_collectable_name(name)
                            for name in _binding_names(item.optional_vars)
                        )
                        for item in node.items
                    ):
                        return True
                if any(
                    scan(branch, in_class=in_class, in_block=True)
                    for branch in _block_children(node)
                ):
                    return True
                continue
        return False

    return scan(tree.body, in_class=False, in_block=False)


def _repeated_test_aliases(  # noqa: C901
    project_root: Path, relative_path: str
) -> list[str]:
    """Return repeated module-level aliases of uniquely defined test functions.

    Before: ``relative_path`` names a Python test file whose aliases must be
        reported without executing it.
    During: parse only the module body, retain assignments whose value is a
        uniquely defined ``test_`` function and whose direct targets begin
        with ``test``.
    After: return aliases in source order, or an empty list for unreadable or
        ambiguous files.
    """
    path = project_root / Path(relative_path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeError, SyntaxError):
        return []

    definitions: dict[str, int] = {}
    assigned: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions[node.name] = definitions.get(node.name, 0) + 1
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                assigned.update(_binding_names(target))
        elif isinstance(node, ast.AnnAssign):
            assigned.update(_binding_names(node.target))
        elif isinstance(node, ast.Import):
            assigned.update(
                alias.asname or alias.name.split(".", 1)[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            assigned.update(
                alias.asname or alias.name for alias in node.names if alias.name != "*"
            )

    aliases: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        else:
            continue
        if not isinstance(value, ast.Name):
            continue
        source = value.id
        if (
            not source.startswith("test_")
            or definitions.get(source) != 1
            or source in assigned
        ):
            continue
        aliases.extend(
            f"{target.id} = {source}"
            for target in targets
            if isinstance(target, ast.Name) and target.id.startswith("test")
        )
    return aliases


def _module_variants(relative_path: str) -> set[str]:
    """Return import names that can statically refer to one source file.

    Before: ``relative_path`` is a Python source path from the Git diff.
    During: derive package-qualified names, plus script-directory or ``.agent``
        compatibility names.
    After: return a finite set used only for exact AST import-token matching.
    """
    path = _normalise_path(relative_path)
    if not path.endswith(".py"):
        return set()
    parts = path[:-3].split("/")
    variants = {".".join(parts)}
    if parts and parts[0] == "scripts":
        variants.add(".".join(parts[1:]))
        variants.add(parts[-1])
    if parts and parts[0] == ".agent":
        variants.add(".".join(parts[1:]))
        variants.add(parts[-1])
    return {variant for variant in variants if variant}


def _ast_imports(tree: ast.AST) -> set[str]:
    """Extract exact absolute import paths from an already parsed AST.

    Before: ``tree`` is a syntactically valid Python module AST.
    During: inspect ``Import`` and absolute ``ImportFrom`` nodes only.
    After: return import paths without evaluating code or following subprocesses.
    """
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.add(node.module)
            imports.update(
                f"{node.module}.{alias.name}"
                for alias in node.names
                if alias.name != "*"
            )
    return imports


def find_static_importers(
    project_root: Path,
    changed_files: Sequence[str],
) -> list[str]:
    """Find test files that statically import changed Python sources.

    Before: ``changed_files`` is the same normalized Git diff used by the
        preflight; test files themselves are ignored as importer targets.
    During: parse every live test AST and compare exact import paths against
        module variants derived from changed source filenames.
    After: return sorted unique importer test paths; subprocess-only reachability
        is deliberately not treated as an import.
    """
    source_files = {
        _normalise_path(path)
        for path in changed_files
        if path.endswith(".py") and not _is_test_file(path)
    }
    variants = set().union(*(_module_variants(path) for path in source_files))
    if not variants:
        return []

    importers: set[str] = set()
    for test_file in _test_files(project_root):
        path = project_root / Path(test_file)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, UnicodeError, SyntaxError):
            continue
        if _ast_imports(tree) & variants:
            importers.add(test_file)
    return sorted(importers)


def find_related_tests_for_barrier(
    project_root: Path,
    changed_files: Sequence[str],
) -> list[str]:
    """Find live tests that import or textually invoke changed scripts.

    Before: ``changed_files`` contains repository-relative source paths and
        ``project_root`` is the repository whose tracked tests are inspected.
    During: union the existing AST importer selector with a plain-text scan
        for each changed script filename, then remove ``tests/evals`` as an
        explicit barrier-only post-filter.
    After: return sorted, unique live test paths without changing the shared
        ``_test_files`` or ``find_static_importers`` behaviour.

    Known limits: dynamic imports by module name (``importlib.import_module``
        or ``importlib.util.spec_from_file_location``) are outside this
        selector; it sees static ``import``/``from`` edges or a literal ``.py``
        filename only.
    """
    source_files = {
        _normalise_path(path)
        for path in changed_files
        if _normalise_path(path).startswith("scripts/")
        and _normalise_path(path).endswith(".py")
        and not _is_test_file(path)
    }
    if not source_files:
        return []

    related = set(find_static_importers(project_root, sorted(source_files)))
    script_names = {Path(path).name for path in source_files}
    for test_file in _test_files(project_root):
        path = project_root / Path(test_file)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if any(script_name in text for script_name in script_names):
            related.add(test_file)

    return sorted(
        test_file
        for test_file in related
        if "evals" not in _normalise_path(test_file).split("/")
    )


NON_PY_RUNTIME_SUFFIXES = frozenset({".md", ".yaml", ".yml", ".json"})


def find_runtime_text_consumers(
    project_root: Path,
    changed_files: Sequence[str],
) -> list[str]:
    """Find live tests that open a changed non-Python ``.agent/`` file by name.

    Before: ``changed_files`` is the same normalized Git diff used by the
        preflight; only ``.md``/``.yaml``/``.yml``/``.json`` paths under
        ``.agent/`` are candidates, since those files have no AST to import.
    During: scan every live test file's text for the changed path or its bare
        file name as a literal substring; no YAML/Markdown parser is used.
    After: return sorted unique test paths. A changed path referenced only via
        a runtime-built variable (not a literal) is a declared limit, not a
        bug: this mirrors the known textual-scan limit already declared for
        ``find_related_tests_for_barrier``.

    Known limits: matching a bare file name can over-include a test that only
        builds an unrelated LOCAL fixture sharing that same generic name (for
        example a test writing its own throwaway ``agents.json``). This is
        the accepted direction for a non-gating discovery signal: an extra
        candidate costs one additional focal run, while a missed real
        importer (the defect WOT-2026-370d corrects) costs a late red in the
        canonical suite.
    """
    source_files = {
        _normalise_path(path)
        for path in changed_files
        if _normalise_path(path).startswith(".agent/")
        and Path(_normalise_path(path)).suffix in NON_PY_RUNTIME_SUFFIXES
    }
    if not source_files:
        return []

    needles = source_files | {Path(path).name for path in source_files}
    consumers: set[str] = set()
    for test_file in _test_files(project_root):
        path = project_root / Path(test_file)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if any(needle in text for needle in needles):
            consumers.add(test_file)
    return sorted(consumers)


def _source_non_py_consumers(changed_files: list[str], project_root: Path) -> dict:
    """Build the non-Python ``.agent/`` runtime-text source and its fallback.

    Additive to ``find_static_importers`` (WOT-2026-370d item 3): its result
    is unioned into the final candidates, never replacing the AST importer
    source.
    """
    consumer_files = find_runtime_text_consumers(project_root, changed_files)
    tests = sorted(
        {
            nodeid
            for path in consumer_files
            for nodeid in _nodeids_for_file(project_root, path)
        }
    )
    if tests:
        return {
            "status": "included",
            "tests": tests,
            "files": consumer_files,
            "cause": "consumo textual de fichero no-.py bajo .agent/ detectado",
        }
    return {
        "status": "partial",
        "tests": [],
        "files": [],
        "cause": (
            "ningún test abre por ruta literal un fichero no-.py bajo .agent/ del diff"
        ),
    }


def _latest_failure_source(history_path: Path) -> dict:
    """Read the newest finished full-suite failure source by ``finished_at``.

    Before: ``history_path`` may be absent, malformed, unordered, aborted or
        missing failed ids.
    During: select only ``status=finished`` and ``level=all`` rows, then choose
        the greatest timestamp rather than the last physical JSONL line.
    After: return ``status=included`` with failed ids or ``status=partial`` with
        a textual cause; missing evidence never becomes green.
    """
    if not history_path.exists():
        return {
            "status": "partial",
            "reason": "history_missing",
            "tests": [],
            "cause": f"fuente de fallos previos ausente: {history_path}",
        }
    try:
        lines = history_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {
            "status": "partial",
            "reason": "history_unreadable",
            "tests": [],
            "cause": f"fuente de fallos previos ilegible: {exc}",
        }

    full_runs: list[dict] = []
    aborted_seen = False
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("status") in {"aborted", "timeout"}:
            aborted_seen = True
        if row.get("status") == "finished" and row.get("level") == "all":
            full_runs.append(row)
    if not full_runs:
        cause = (
            "última corrida completa aborted/no finished"
            if aborted_seen
            else "fuente de fallos previos sin corrida finished level=all"
        )
        reason = "history_aborted_only" if aborted_seen else "history_without_full_run"
        return {"status": "partial", "reason": reason, "tests": [], "cause": cause}

    latest = max(full_runs, key=lambda row: str(row.get("finished_at") or ""))
    failed = sorted(
        {
            _normalise_path(value)
            for value in (latest.get("failed_test_ids") or [])
            if isinstance(value, str) and value
        }
    )
    if not failed:
        return {
            "status": "partial",
            "reason": "history_present_without_ids",
            "tests": [],
            "cause": "última corrida completa sin fallos registrados",
        }
    return {
        "status": "included",
        "reason": "included",
        "tests": failed,
        "cause": f"última corrida completa elegida por finished_at={latest.get('finished_at')!r}",
    }


def _load_producer_registry(path: Path) -> tuple[list | None, str | None]:
    """Load the producer registry and return entries or a descriptive gap.

    Before: ``path`` names the versioned producer registry of a project.
    During: read UTF-8 YAML and require a mapping with a list-valued
        ``productores`` field.
    After: return ``(entries, None)`` on valid structure, or ``(None, cause)``
        when the file is absent, unreadable or structurally invalid.
    """
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return None, f"registro de productores ilegible: {path}: {exc}"
    if not isinstance(value, dict):
        return None, "registro de productores debe ser un objeto YAML"
    entries = value.get("productores")
    if not isinstance(entries, list):
        return None, "registro de productores: productores debe ser una lista"
    return entries, None


def _producer_citation_path(value: object) -> str | None:
    """Return the normalized path component of a valid producer citation.

    Before: ``value`` may be any YAML value from a registry citation field.
    During: match the local ``path:positive-line`` citation contract.
    After: return the normalized path, or ``None`` for an invalid value.
    """
    if not isinstance(value, str):
        return None
    match = _PRODUCER_CITATION.fullmatch(value)
    if match is None:
        return None
    return _normalise_path(match.group("path"))


def _parse_producer_citations(entries: list) -> tuple[set[str], list[str]] | None:
    """Parse all producer citations and split patterns into glob alternatives.

    Before: ``entries`` is the list returned by ``_load_producer_registry``.
    During: validate every entry and every ``path:line`` citation with the
        local producer-registry citation contract.
    After: return literal cited paths and all non-empty glob alternatives, or
        ``None`` when any entry/citation cannot be parsed safely.
    """
    literal_paths: set[str] = set()
    glob_alternatives: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        pattern = entry.get("ruta_o_patron")
        if not isinstance(pattern, str) or not pattern.strip():
            return None
        alternatives = [alternative.strip() for alternative in pattern.split("|")]
        if any(not alternative for alternative in alternatives):
            return None
        glob_alternatives.extend(
            _normalise_path(alternative) for alternative in alternatives
        )

        citation_values = [entry.get("script_linea")]
        rotation = entry.get("rotacion")
        if rotation is not None:
            if not isinstance(rotation, dict):
                return None
            if "herramienta_linea" in rotation:
                citation_values.append(rotation.get("herramienta_linea"))
        for citation in citation_values:
            citation_path = _producer_citation_path(citation)
            if citation_path is None:
                return None
            literal_paths.add(citation_path)
    return literal_paths, glob_alternatives


def _source_producer_citations(
    changed_files: list[str], deleted_files: list[str], project_root: Path
) -> dict:
    """Select the registry guard when a cited producer changed or was deleted.

    Before: ``changed_files`` and ``deleted_files`` are repository-relative
        paths from the preflight diff; the registry is under ``project_root``.
    During: load and validate every registry citation, then match exact cited
        paths and ``fnmatchcase`` glob alternatives against the union of both
        diff sets.
    After: return an informational source with stable status/tests/files/cause
        keys; this source never becomes a gate by itself.
    Known limits: ``fnmatch.fnmatchcase`` requires an intermediate directory
        for the literal ``.../flight/**/LATIDO*`` shape; it misses direct children.
    """
    registry_path = project_root / ".agent" / "config" / "producer_registry.yaml"
    entries, load_cause = _load_producer_registry(registry_path)
    if load_cause is not None or entries is None:
        return {
            "status": "partial",
            "tests": [],
            "files": [],
            "cause": load_cause or "registro de productores no cargado",
        }
    parsed = _parse_producer_citations(entries)
    if parsed is None:
        return {
            "status": "partial",
            "tests": [],
            "files": [],
            "cause": "registro de productores con una cita no parseable",
        }

    literal_paths, glob_alternatives = parsed
    all_changed = {
        _normalise_path(path) for path in set(changed_files) | set(deleted_files)
    }
    literal_matches = sorted(literal_paths & all_changed)
    glob_matches = sorted(
        (alternative, path)
        for alternative in glob_alternatives
        for path in all_changed
        if fnmatch.fnmatchcase(path, alternative)
    )
    if not literal_matches and not glob_matches:
        return {
            "status": "empty",
            "tests": [],
            "files": [],
            "cause": "ningún patrón ni cita del registro de productores coincide con el diff",
        }

    reasons = [f"cita literal {path}" for path in literal_matches]
    reasons.extend(
        f"patrón {alternative} -> {path}" for alternative, path in glob_matches
    )
    test_file = "tests/unit/test_check_producer_registry.py"
    return {
        "status": "included",
        "tests": _nodeids_for_file(project_root, test_file),
        "files": [test_file],
        "cause": "coincidencia del registro de productores: " + "; ".join(reasons),
    }


def _diff_files(
    project_root: Path, base: str, head_ref: str, *, diff_filter: str = "ACMR"
) -> list[str]:
    """Return changed paths in the explicit ``base..head`` range.

    Before: ``base`` and ``head_ref`` are Git revisions in the same repository.
    During: query names only with a read-only diff, disable rename folding so
        old and new names remain visible, and normalize paths.
    After: return sorted unique changed paths selected by ``diff_filter``.
    """
    output = _run_git(
        project_root,
        "diff",
        "--name-only",
        "--no-renames",
        f"--diff-filter={diff_filter}",
        base,
        head_ref,
    )
    return sorted({_normalise_path(line) for line in output.splitlines() if line})


def _resolve_default_base(project_root: Path, head_ref: str) -> str | None:
    """Resolve the requested default merge-base without fabricating a SHA."""
    try:
        return _run_git(project_root, "merge-base", "origin/main", head_ref) or None
    except RuntimeError:
        return None


def _source_diff(changed_files: list[str], project_root: Path) -> dict:
    """Build the diff source result and enumerate changed test node-ids."""
    test_files = sorted(path for path in changed_files if _is_test_file(path))
    tests = sorted(
        {
            nodeid
            for path in test_files
            for nodeid in _nodeids_for_file(project_root, path)
        }
    )
    if tests:
        return {
            "status": "included",
            "tests": tests,
            "files": test_files,
            "cause": "ficheros de test presentes en el diff",
        }
    return {
        "status": "partial",
        "tests": [],
        "files": test_files,
        "cause": "diff sin ficheros de test modificados",
    }


def _module_names_for_paths(
    changed_files: list[str], deleted_files: list[str]
) -> dict[str, set[str]]:
    """Map production Python module stems to their ticket paths.

    Before: ``changed_files`` and ``deleted_files`` contain repository paths.
    During: ignore test paths and group Python paths by basename stem.
    After: return a deterministic stem-to-path mapping for name matching.
    """
    modules: dict[str, set[str]] = {}
    for path in [*changed_files, *deleted_files]:
        normalised = _normalise_path(path)
        if normalised.endswith(".py") and not _is_test_file(normalised):
            modules.setdefault(Path(normalised).stem, set()).add(normalised)
    return modules


def _is_module_named_test(test_file: str, module_names: set[str]) -> bool:
    """Return whether a test filename follows a changed Python module name.

    Before: ``test_file`` is a candidate test path and ``module_names`` contains
        production Python module stems from the ticket.
    During: compare the test basename with every supplied module stem.
    After: return whether the conventional ``test_<module>[_suffix].py`` rule
        matches, without reading the filesystem.
    """
    filename = Path(_normalise_path(test_file)).name
    return any(
        filename == f"test_{module}.py"
        or (filename.startswith(f"test_{module}_") and filename.endswith(".py"))
        for module in module_names
    )


def _consumer_strings(tree: ast.AST) -> set[str]:
    """Extract normalized non-docstring string constants from a test AST.

    Before: ``tree`` is a syntactically valid test AST.
    During: collect ordinary and f-string literal pieces, excluding module,
        class, function, and async-function docstrings.
    After: return normalized strings with leading separators removed.
    """
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstring_nodes.add(id(first.value))
    return {
        _normalise_path(node.value).lstrip("/")
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstring_nodes
    }


def _consumer_needles(
    source_path: str, name_counts: dict[str, int]
) -> tuple[str, set[str], set[str]]:
    """Prepare exact route, name, and module needles for one source path.

    Before: ``source_path`` is normalized and ``name_counts`` covers tracked
        paths plus deleted paths.
    During: derive route finals with at least one directory and dotted module
        variants once, before scanning tests.
    After: return the basename, route needles, and dotted module variants.
    """
    parts = source_path.split("/")
    route_needles = {"/".join(parts[index:]) for index in range(len(parts) - 1)}
    if name_counts.get(parts[-1]) == 1:
        route_needles.add(parts[-1])
    variants = {variant for variant in _module_variants(source_path) if "." in variant}
    return parts[-1], route_needles, variants


def _consumer_matches(
    strings: set[str],
    source_path: str,
    name: str,
    route_needles: set[str],
    variants: set[str],
) -> bool:
    """Return whether normalized test strings consume one source path.

    Before: ``strings`` and all needles are normalized without a leading slash.
    During: apply exact full-route, folder-qualified, unique-name, ambiguous
        folder-component, and dotted-module rules.
    After: return one boolean without reading or mutating state.
    """
    if source_path in strings or route_needles.intersection(strings):
        return True
    if name in strings:
        parent = source_path.rsplit("/", 1)[0].rsplit("/", 1)[-1]
        if any(
            value.rstrip("/").split("/")[-1] == parent for value in strings if value
        ):
            return True
    return bool(variants.intersection(strings))


def _scan_consumer_test(
    project_root: Path,
    test_file: str,
    paths: list[str],
    prepared: dict[str, tuple[str, set[str], set[str]]],
) -> set[str]:
    """Scan one test once and return its path matches and covered sources.

    Before: ``test_file`` is tracked and ``prepared`` contains exact needles
        for every changed or deleted non-test path.
    During: parse UTF-8 AST strings or use the required replacement-text
        fallback, evaluating every source independently.
    After: return whether this test matched and the exact covered source paths.
    """
    data = (project_root / Path(test_file)).read_bytes()
    try:
        tree = ast.parse(data.decode("utf-8"), filename=str(project_root / test_file))
    except (UnicodeDecodeError, SyntaxError, ValueError):
        text = data.decode("utf-8", errors="replace")
        covered = {
            source_path
            for source_path in paths
            if any(
                needle in text
                for needle in (
                    source_path,
                    prepared[source_path][0],
                    *prepared[source_path][1],
                    *prepared[source_path][2],
                )
            )
        }
        return covered
    strings = _consumer_strings(tree)
    covered = {
        source_path
        for source_path in paths
        if _consumer_matches(strings, source_path, *prepared[source_path])
    }
    return covered


def _uncovered_consumer_paths(
    paths: list[str], covered_paths: set[str], project_root: Path
) -> list[str]:
    """Return changed paths not covered by any consumer or existing source.

    Before: ``paths`` is the normalized ticket set and ``covered_paths`` is the
        path/name coverage found by the new source.
    During: reuse static-import and runtime-text consumer finders for each gap.
    After: return unique uncovered paths in ticket order.
    """
    return [
        source_path
        for source_path in paths
        if source_path not in covered_paths
        and not find_static_importers(project_root, [source_path])
        and not find_runtime_text_consumers(project_root, [source_path])
    ]


def _source_path_consumers(
    changed_files: list[str], deleted_files: list[str], project_root: Path
) -> dict:
    """Find tests that consume changed or deleted paths by exact AST strings.

    Before: ``changed_files`` and ``deleted_files`` describe the ticket window
        and ``project_root`` is the resultant Git tree.
    During: inspect each live test once, excluding ``tests/evals``; use strings
        outside docstrings, text fallback for unreadable Python, and filename
        conventions for changed production modules.
    After: return the path-consumer source, its node-ids, matched test files,
        second-tranche files, and uncovered ticket paths in deterministic order.
    """
    paths = sorted(
        {
            _normalise_path(path)
            for path in [*changed_files, *deleted_files]
            if not _is_test_file(path)
        }
    )
    tracked = {
        _normalise_path(path)
        for path in _run_git(project_root, "ls-files", "-z", raw=True).split("\0")
        if path
    }
    all_paths = tracked | set(paths)
    name_counts: dict[str, int] = {}
    for path in all_paths:
        name = Path(path).name
        name_counts[name] = name_counts.get(name, 0) + 1

    test_files = [
        path
        for path in _test_files(project_root)
        if "evals" not in _normalise_path(path).split("/")
    ]
    path_matched_files: set[str] = set()
    covered_paths: set[str] = set()
    prepared = {
        source_path: _consumer_needles(source_path, name_counts)
        for source_path in paths
    }
    for test_file in test_files:
        covered = _scan_consumer_test(project_root, test_file, paths, prepared)
        if covered:
            path_matched_files.add(test_file)
            covered_paths.update(covered)

    module_paths = _module_names_for_paths(
        [
            path
            for path in changed_files
            if not _normalise_path(path).startswith("tests/")
        ],
        [
            path
            for path in deleted_files
            if not _normalise_path(path).startswith("tests/")
        ],
    )
    named_files = {
        test_file
        for test_file in test_files
        if _is_module_named_test(test_file, set(module_paths))
    }
    for module_name, module_paths_for_name in module_paths.items():
        if any(
            _is_module_named_test(test_file, {module_name}) for test_file in named_files
        ):
            covered_paths.update(module_paths_for_name)
    tests = sorted(
        {
            nodeid
            for test_file in named_files
            for nodeid in _nodeids_for_file(project_root, test_file)
        }
    )
    files = sorted(path_matched_files)
    uncovered = _uncovered_consumer_paths(paths, covered_paths, project_root)
    if not tests and not files:
        status = "partial"
        cause = "ninguna prueba consume por ruta un fichero del diff"
    else:
        status = "included"
        cause = "consumo por ruta, cadena AST o nombre de prueba detectado"
    return {
        "status": status,
        "tests": tests,
        "files": files,
        "cause": cause,
        "second": files,
        "uncovered": uncovered,
    }


def _source_importers(changed_files: list[str], project_root: Path) -> dict:
    """Build the AST importer source and its explicit partial fallback."""
    import_files = find_static_importers(project_root, changed_files)
    tests = sorted(
        {
            nodeid
            for path in import_files
            for nodeid in _nodeids_for_file(project_root, path)
        }
    )
    if tests:
        return {
            "status": "included",
            "tests": tests,
            "files": import_files,
            "cause": "importación estática AST detectada",
        }
    return {
        "status": "partial",
        "tests": [],
        "files": [],
        "cause": (
            "no se detectó importación estática AST; la alcanzabilidad puede ser "
            "solo por invocación por subprocess"
        ),
    }


def _source_repo_walkers(project_root: Path) -> dict:
    """Build the AST source for tests that walk the real repository tree.

    Before: ``project_root`` is the resultant Git checkout used by the gate.
    During: enumerate live test files and delegate read-only AST recognition to
        ``repo_walk_tests``; every exception is retained as a partial source.
    After: return the standard source shape with included, empty or partial
        status and the recognized node-ids.
    """
    try:
        test_files = _test_files(project_root)
        tests = find_repo_walking_tests(project_root, test_files)
    except Exception as exc:
        return {
            "status": "partial",
            "tests": [],
            "files": [],
            "cause": f"no se pudo reconocer pruebas que recorren el repo: {exc}",
        }
    files = sorted({candidate.split("::", 1)[0] for candidate in tests})
    if tests:
        return {
            "status": "included",
            "tests": tests,
            "files": files,
            "cause": "pruebas que recorren el arbol real detectadas por AST",
        }
    return {
        "status": "empty",
        "tests": [],
        "files": [],
        "cause": "no se detectaron pruebas que recorran el arbol real",
    }


def _group_candidates_by_file(candidates: list[str]) -> dict[str, list[str]]:
    """Group candidate node-ids by their file, keeping first-seen file order.

    Before: ``candidates`` are pytest node-ids or bare file paths.
    During: split each candidate on its first ``::`` to recover the file.
    After: return an ordered mapping of file path to its candidate node-ids.
    """
    groups: dict[str, list[str]] = {}
    for candidate in candidates:
        file_path = candidate.split("::", 1)[0]
        groups.setdefault(file_path, []).append(candidate)
    return groups


def _order_focal_candidates(
    candidates: set[str],
    changed_files: list[str],
    deleted_files: list[str],
    repo_walkers: set[str] | None = None,
) -> list[str]:
    """Order focal candidates by diff priority and then by file and node-id.

    Before: ``candidates`` is the exact union of focal node-ids and paths from
        the current sources; changed and deleted paths describe the ticket.
    During: classify each candidate by its file path, prioritizing changed
        tests, tests named after changed or deleted non-test Python modules,
        and finally all remaining candidates.
    After: return every candidate exactly once. Remove ordered node-ids whose
        file is a whole-file repo-walker result, then append new walker results
        while suppressing ids whose file is whole in either remaining source.
    """
    changed = {_normalise_path(path) for path in changed_files}

    module_names = set(_module_names_for_paths(changed_files, deleted_files))

    def _group(candidate: str) -> int:
        file_path = _normalise_path(candidate.split("::", 1)[0])
        if file_path in changed:
            return 0
        if _is_module_named_test(file_path, module_names):
            return 1
        return 2

    ordered = sorted(
        candidates,
        key=lambda candidate: (
            _group(candidate),
            _normalise_path(candidate.split("::", 1)[0]),
            candidate,
        ),
    )
    if not repo_walkers:
        return ordered
    walker_whole_files = {
        _normalise_path(candidate)
        for candidate in repo_walkers
        if "::" not in candidate
    }
    candidate_whole_files = {
        _normalise_path(candidate) for candidate in candidates if "::" not in candidate
    }
    without_walker_nodes = [
        candidate
        for candidate in ordered
        if _normalise_path(candidate.split("::", 1)[0]) not in walker_whole_files
    ]
    whole_files = walker_whole_files | candidate_whole_files
    return without_walker_nodes + sorted(
        {
            candidate
            for candidate in repo_walkers
            if candidate not in without_walker_nodes
            and (
                "::" not in candidate
                or _normalise_path(candidate.split("::", 1)[0]) not in whole_files
            )
        }
    )


def _kill_process_tree(process: subprocess.Popen[str]) -> None:
    """Terminate a pytest process and every child it spawned.

    Before: ``process`` is the bounded focal pytest process, possibly with
        descendants still alive after its timeout.
    During: kill the process group on POSIX or ask Windows ``taskkill`` to
        recurse through the process tree, then fall back to the direct handle.
    After: the process tree has been asked to terminate and the caller can
        reap the root process without leaving focal descendants behind.
    """
    if os.name == "nt":
        subprocess.run(  # noqa: S603 - fixed Windows process-tree cleanup command
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    if process.poll() is None:
        process.kill()


def _blob(root: Path, commit: str, path: str) -> bytes:
    """Return the bytes of one versioned file; raise if git cannot read it."""
    return subprocess.run(  # noqa: S603 - fixed read-only Git command
        ["git", "show", f"{commit}:{path}"],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout


def _tests(path: str, source: bytes) -> dict[tuple[str, str], tuple[str, str]]:
    """Map each collected ``(path, Class::test_*)`` to its name and code.

    Before: ``source`` is a Python test module.
    During: visit only ``Test*`` classes and ``test_*`` functions, matching the
        repository's pytest collection pattern.
    After: return each collected node id and its AST representation.
    """
    found: dict[tuple[str, str], tuple[str, str]] = {}
    pending: list[tuple[str, ast.AST]] = [("", ast.parse(source))]
    while pending:
        prefix, parent = pending.pop()
        for node in ast.iter_child_nodes(parent):
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                pending.append((f"{prefix}{node.name}::", node))
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name.startswith("test_"):
                name = f"{prefix}{node.name}"
                found[path, name] = (name, ast.dump(node))
    return found


def changed_tests(root: Path, base: str) -> tuple[set[str], set[str]]:
    """Return the test functions that ``root`` adds to and removes from ``base``.

    Before: ``base`` resolves in the repository of ``root``.
    During: compare all the changed test files together, so moving a test as it
        is to another file neither adds nor removes it. With other code it is
        another test: one more and one less.
    After: return two sets of ``path::name``. Raise if git or a module cannot be
        read. Only ``test_*.py`` paths are collected, and a new parameter of an
        old function is not a new function.
    """
    listed = _run_git(
        root, "diff", "--name-status", "--no-renames", base, "--", "tests"
    )
    old: dict[tuple[str, str], tuple[str, str]] = {}
    new: dict[tuple[str, str], tuple[str, str]] = {}
    for line in listed.splitlines():
        status, path = line.split("\t", 1)
        if not Path(path).match("test_*.py"):
            continue
        if status != "A":
            old.update(_tests(path, _blob(root, base, path)))
        if status != "D":
            new.update(_tests(path, (root / path).read_bytes()))

    def only_in(side: dict, other: dict) -> set[str]:
        elsewhere = set(other.values())
        return {
            "::".join(key)
            for key, code in side.items()
            if key not in other and code not in elsewhere
        }

    return only_in(new, old), only_in(old, new)


def removed_tests_problem(removed: set[str], message: str) -> str | None:
    """Return why the delivery cannot drop tests in silence, or ``None``.

    The message must name each one, or its file basename: what covers it now,
    or why nothing has to. Whether that is true is for the reviewer.
    """
    silent = sorted(
        nodeid
        for nodeid in removed
        if not re.search(rf"\b{nodeid.split('::')[-1]}\b", message)
        and not re.search(
            rf"\b{re.escape(Path(nodeid.split('::')[0]).name)}\b", message
        )
    )
    if not silent:
        return None
    return (
        f"FAIL la entrega quita {len(silent)} prueba(s) y ningun mensaje de commit las nombra: "
        f"{', '.join(silent[:10])}. Escribe en el mensaje el nombre de cada una, o su fichero, y cual la cubre o por que ya no hace falta"
    )


def new_tests_cost(
    new: set[str], measured: dict[str, list[float]], message: str
) -> tuple[str, bool]:
    """Return the cost line of a delivery and whether it needs a reason.

    Before: ``measured`` maps each new case to its seconds and repositories.
    After: the second value is true when the new tests take longer than
        ``NEW_TESTS_MAX_SECONDS`` and the message has no ``Pruebas-coste:`` line.
    """
    seconds = sum(cost[0] for cost in measured.values())
    repositories = int(sum(cost[1] for cost in measured.values()))
    seen = {nodeid.split("[", 1)[0] for nodeid in measured}
    line = (
        f"COSTE pruebas nuevas: {len(new)} funciones, {len(measured)} casos, "
        f"{seconds:.0f} s, {repositories} repositorios creados"
    )
    if new - seen:
        line += f"; {len(new - seen)} sin medir"
    return line, seconds > NEW_TESTS_MAX_SECONDS and not _COST_TRAILER.search(message)


# Plugin hooks: ``pytest -p scripts.flight.suite_preflight`` with COST_BASE_ENV set.
_cost: dict = {}


def _creates_repository(command: object) -> bool:
    """Return whether one ``Popen`` command is ``git init`` or ``git clone``.

    Before: ``command`` is a string or argv passed to ``Popen``.
    During: consume global Git options that take a value before looking at the
        subcommand.
    After: return true only for ``init`` or ``clone`` after those options.
    """
    tokens = command.split() if isinstance(command, str) else command
    if not isinstance(tokens, (list, tuple)) or not tokens:
        return False
    if Path(str(tokens[0])).stem.lower() != "git":
        return False
    words = [str(token) for token in tokens[1:]]
    while words and words[0].startswith("-"):
        del words[
            : 2
            if words[0] in {"-c", "-C", "--git-dir", "--work-tree", "--namespace"}
            else 1
        ]  # global options
    return bool(words) and words[0] in {"init", "clone"}


def pytest_configure(config) -> None:
    """Start measuring new tests; inert without a base.

    Both variables are removed so that no pytest launched by a test inherits them.
    """
    base = os.environ.pop(COST_BASE_ENV, None)
    output = os.environ.pop(COST_OUTPUT_ENV, None)
    if not base:
        return
    root = Path(config.rootpath)
    if not (root / ".git").exists():
        raise RuntimeError(f"{COST_BASE_ENV}: {root} is not the top of a repository")
    original = subprocess.Popen.__init__
    new, _removed = changed_tests(root, base)
    _cost.update(new=new, output=output, cases={}, nodeid="", original=original)

    def counted(self, *args, **kwargs):
        case = _cost["cases"].get(_cost["nodeid"])
        if case and _creates_repository(args[0] if args else kwargs.get("args")):
            case[1] += 1
        return original(self, *args, **kwargs)

    subprocess.Popen.__init__ = counted


def pytest_runtest_logstart(nodeid: str) -> None:
    """Open the account of a new case; ignore every other test."""
    if _cost:
        _cost["nodeid"] = nodeid
        if nodeid.split("[", 1)[0] in _cost["new"]:
            _cost["cases"][nodeid] = [0.0, 0]


def pytest_runtest_logreport(report) -> None:
    """Add the setup, call and teardown seconds of a new case."""
    if _cost and report.nodeid in _cost["cases"]:
        _cost["cases"][report.nodeid][0] += report.duration


def pytest_unconfigure() -> None:
    """Restore ``Popen`` and hand the measured cases over."""
    if not _cost:
        return
    subprocess.Popen.__init__ = _cost["original"]
    if _cost["output"]:
        path = Path(_cost["output"]) / f"{os.getpid()}.json"
        path.write_text(json.dumps(_cost["cases"]), encoding="utf-8")
    else:
        print(new_tests_cost(_cost["new"], _cost["cases"], "")[0])
    _cost.clear()


def _run_candidate_with_tree_timeout(
    command: list[str], run_kwargs: dict[str, object], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run one focal command with timeout cleanup for its whole process tree.

    Before: ``command`` is the fixed pytest argv and ``run_kwargs`` contains
        the cwd, capture, text and optional environment used by the gate.
    During: launch a new process group, wait up to ``timeout``, and terminate
        the complete tree when the budget expires.
    After: return a completed process or raise ``TimeoutExpired`` after the
        descendants have been terminated and the root has been reaped.
    """
    popen_kwargs = dict(run_kwargs)
    popen_kwargs.pop("check", None)
    popen_kwargs.pop("timeout", None)
    if popen_kwargs.pop("capture_output", False):
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(  # noqa: S603 - fixed pytest command
        command, **popen_kwargs
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        raise subprocess.TimeoutExpired(
            command, timeout, output=stdout, stderr=stderr
        ) from exc
    except BaseException:
        _kill_process_tree(process)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _run_files_together(  # noqa: C901
    project_root: Path,
    candidates: list[str],
    *,
    budget_seconds: float | None,
    env: dict[str, str] | None,
    kill_process_tree: bool,
    report_files: bool,
    processes: int,
) -> dict:
    """Run whole files concurrently while isolating red-file repetitions.

    Before: ``candidates`` contains the ordered node-ids for a tranche and
        ``processes`` is greater than one.
    During: group complete files, run at most ``processes`` files concurrently
        under one deadline; after the first non-green result, start no more
        files and wait for the live files, then repeat each red file alone
        before launching any later file.
    After: return the normal execution result, preserving input order for
        unfinished candidates and reporting only files that launched pytest.
        A red is always the one seen alone; in a timeout, ``first_red`` is the
        accompanied red that could not be repeated to completion, or ``None``.
    """
    groups = list(_group_candidates_by_file(list(dict.fromkeys(candidates))).items())
    started = time.monotonic()
    next_group = 0
    green_files: set[str] = set()
    launched_files: set[str] = set()

    def _remaining_budget() -> float | None:
        if budget_seconds is None:
            return None
        return budget_seconds - (time.monotonic() - started)

    def _run_file(entry: tuple[str, list[str]]) -> dict:
        return _run_candidates(
            project_root,
            entry[1],
            budget_seconds=_remaining_budget(),
            env=env,
            kill_process_tree=kill_process_tree,
            report_files=report_files,
        )

    def _record_launch(file_path: str, result: dict) -> None:
        if result.get("status") == "command_too_long":
            return
        if result.get("status") != "timeout" or file_path in result.get(
            "budget_exceeded_after", []
        ):
            launched_files.add(file_path)

    def _unfinished(results: dict[str, dict]) -> list[str]:
        return [
            nodeid
            for file_path, nodeids in groups
            if file_path not in green_files
            for nodeid in results.get(file_path, {}).get(
                "unfinished_candidates", nodeids
            )
        ]

    with ThreadPoolExecutor(max_workers=processes) as executor:
        while next_group < len(groups):
            live = {}
            round_results: dict[str, dict] = {}
            stop_starting = False
            while live or (not stop_starting and next_group < len(groups)):
                while (
                    not stop_starting
                    and next_group < len(groups)
                    and len(live) < processes
                ):
                    entry = groups[next_group]
                    next_group += 1
                    live[executor.submit(_run_file, entry)] = entry
                if not live:
                    break
                finished, _ = wait(live, return_when=FIRST_COMPLETED)
                for future in finished:
                    file_path, _nodeids = live.pop(future)
                    result = future.result()
                    round_results[file_path] = result
                    _record_launch(file_path, result)
                    if result.get("status") != "green":
                        stop_starting = True
                if stop_starting:
                    continue

            ordered_results = {
                file_path: round_results[file_path]
                for file_path, _nodeids in groups
                if file_path in round_results
            }
            timed_out = False
            unconfirmed_red: dict | None = None
            for file_path, nodeids in groups:
                result = ordered_results.get(file_path)
                if result is None or result.get("status") == "green":
                    if result is not None:
                        green_files.add(file_path)
                    continue
                if result.get("status") == "command_too_long":
                    return result
                if result.get("status") == "red":
                    repeated = _run_file((file_path, nodeids))
                    _record_launch(file_path, repeated)
                    ordered_results[file_path] = repeated
                    if repeated.get("status") == "command_too_long":
                        return repeated
                    if repeated.get("status") == "red":
                        return repeated
                    if repeated.get("status") == "green":
                        green_files.add(file_path)
                        print(
                            "[suite-preflight] AVISO roja acompanada y verde sola: "
                            f"{file_path}. Queda como ROJA CON CARGA: abre ahora la ficha que la arregla",
                            file=sys.stderr,
                        )
                    else:
                        timed_out = True
                        if unconfirmed_red is None:
                            unconfirmed_red = result.get("first_red")
                else:
                    timed_out = True
            if timed_out:
                return {
                    "status": "timeout",
                    "first_red": unconfirmed_red,
                    "budget_exceeded_after": [
                        file_path
                        for file_path, _nodeids in groups
                        if file_path in launched_files
                    ],
                    "unfinished_candidates": _unfinished(ordered_results),
                }
    return {"status": "green", "first_red": None}


def _run_candidates(  # noqa: C901
    project_root: Path,
    candidates: list[str],
    *,
    budget_seconds: float | None = None,
    env: dict[str, str] | None = None,
    kill_process_tree: bool = False,
    report_files: bool = False,
    processes: int = 1,
) -> dict:
    """Run candidates in bounded, contiguous pytest chunks per file.

    Before: ``candidates`` may repeat a file across several node-ids.
    During: serialize the complete fixed pytest argv, greedily partition each
        file's node-ids into contiguous budget-compliant chunks, and stop at
        the first red, timeout, OS error, or unrepresentable node-id.
    After: return a structured result without raising for execution failures;
        the default ``None`` budget preserves unbounded execution behavior.
        When ``report_files`` is enabled, emit one stderr timing line for each
        file that actually launches at least one chunk.
        ``env`` defaults to ``None``, which keeps inheriting the caller's
        environment unchanged (``run_preflight``'s existing semantics); a
        caller testing a different tree (e.g. a resultant-tree checkout) may
        pass an explicit filtered mapping instead.
        ``processes`` controls whole-file concurrency; values above one use
        the shared-deadline file scheduler.
    """
    if processes > 1 and len(_group_candidates_by_file(candidates)) > 1:
        return _run_files_together(
            project_root,
            candidates,
            budget_seconds=budget_seconds,
            env=env,
            kill_process_tree=kill_process_tree,
            report_files=report_files,
            processes=processes,
        )
    pytest_prefix = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--maxfail=1",
    ]
    if env and COST_BASE_ENV in env:
        pytest_prefix += ["-p", "scripts.flight.suite_preflight"]
    started = time.monotonic()
    ordered_candidates = (
        list(dict.fromkeys(candidates)) if kill_process_tree else list(candidates)
    )
    groups = list(_group_candidates_by_file(ordered_candidates).items())
    executed_files: list[str] = []
    for group_index, (file_path, nodeids) in enumerate(groups):
        file_elapsed = 0.0
        file_started = False
        chunks: list[list[str]] = []
        chunk: list[str] = []
        for nodeid in nodeids:
            single_length = len(subprocess.list2cmdline([*pytest_prefix, nodeid]))
            if single_length > CMDLINE_BUDGET:
                return {
                    "status": "command_too_long",
                    "first_red": None,
                    "candidate": file_path,
                    "nodeid": nodeid,
                    "length": single_length,
                    "budget": CMDLINE_BUDGET,
                }
            proposed = [*chunk, nodeid]
            if (
                chunk
                and len(subprocess.list2cmdline([*pytest_prefix, *proposed]))
                > CMDLINE_BUDGET
            ):
                chunks.append(chunk)
                chunk = [nodeid]
            else:
                chunk = proposed
        if chunk:
            chunks.append(chunk)

        run_kwargs: dict[str, object] = {
            "cwd": project_root,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        if env is not None:
            run_kwargs["env"] = env

        for chunk in chunks:
            if budget_seconds is not None:
                remaining = budget_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    result = {
                        "status": "timeout",
                        "first_red": None,
                        "budget_exceeded_after": executed_files,
                    }
                    if kill_process_tree:
                        unfinished = list(chunk)
                        if chunk:
                            unfinished.extend(nodeids[nodeids.index(chunk[-1]) + 1 :])
                        else:
                            unfinished.extend(nodeids)
                        unfinished.extend(
                            candidate
                            for _path, later_nodes in groups[group_index + 1 :]
                            for candidate in later_nodes
                        )
                        result["unfinished_candidates"] = unfinished
                    if report_files and file_started:
                        print(
                            f"[suite-preflight] {file_path} {file_elapsed:.1f}s sin terminar",
                            file=sys.stderr,
                        )
                    return result
                run_kwargs["timeout"] = remaining
            if file_path not in executed_files:
                executed_files.append(file_path)
                file_started = True
            command = [*pytest_prefix, *chunk]
            launch_started = time.monotonic() if report_files else None
            try:
                result = (
                    _run_candidate_with_tree_timeout(command, run_kwargs, remaining)
                    if kill_process_tree
                    else subprocess.run(  # noqa: S603 - fixed pytest invocation
                        command,
                        **run_kwargs,
                    )
                )
            except subprocess.TimeoutExpired:
                if report_files:
                    file_elapsed += time.monotonic() - launch_started
                print(f"[suite-preflight] TIMEOUT: {file_path}")
                if report_files:
                    print(
                        f"[suite-preflight] {file_path} {file_elapsed:.1f}s sin terminar",
                        file=sys.stderr,
                    )
                timeout_result = {
                    "status": "timeout",
                    "first_red": None,
                    "budget_exceeded_after": executed_files,
                }
                if kill_process_tree:
                    unfinished = list(chunk)
                    if chunk:
                        unfinished.extend(nodeids[nodeids.index(chunk[-1]) + 1 :])
                    else:
                        unfinished.extend(nodeids)
                    unfinished.extend(
                        candidate
                        for _path, later_nodes in groups[group_index + 1 :]
                        for candidate in later_nodes
                    )
                    timeout_result["unfinished_candidates"] = unfinished
                return timeout_result
            except OSError as exc:
                if report_files:
                    file_elapsed += time.monotonic() - launch_started
                error_code = getattr(exc, "winerror", None)
                if not isinstance(error_code, int):
                    error_code = getattr(exc, "errno", None)
                if not isinstance(error_code, int):
                    error_code = 1
                message = str(exc).splitlines()[-10:]
                if not message:
                    message = [repr(exc)]
                first_red = {
                    "candidate": file_path,
                    "exit_code": error_code,
                    "output_tail": message,
                }
                print(f"[suite-preflight] PRIMER ROJO: {file_path}")
                if report_files:
                    print(
                        f"[suite-preflight] {file_path} {file_elapsed:.1f}s rojo",
                        file=sys.stderr,
                    )
                return {"status": "red", "first_red": first_red}
            if report_files:
                file_elapsed += time.monotonic() - launch_started
            if result.returncode:
                first_red = {
                    "candidate": file_path,
                    "exit_code": result.returncode,
                    "output_tail": result.stdout.splitlines()[-10:]
                    + result.stderr.splitlines()[-10:],
                }
                print(f"[suite-preflight] PRIMER ROJO: {file_path}")
                if report_files:
                    print(
                        f"[suite-preflight] {file_path} {file_elapsed:.1f}s rojo",
                        file=sys.stderr,
                    )
                return {"status": "red", "first_red": first_red}
        if report_files and file_started:
            print(
                f"[suite-preflight] {file_path} {file_elapsed:.1f}s verde",
                file=sys.stderr,
            )
    return {"status": "green", "first_red": None}


def derive_ticket_focales(
    project_root: Path,
    changed_files: list[str],
    deleted_files: list[str],
) -> dict:
    """Derive ticket focal candidates without running any test.

    Before: ``project_root`` is the tree to inspect and the two file lists are
        the ticket diff window.
    During: call the six canonical source readers; deleted names join the
        importer and non-Python consumer sources but never the diff source.
        Producer citations and repository-walker recognition can report a
        genuine read failure. A genuine failure is
        fail-closed before any candidate runs. Order candidates as changed
        tests, module-named tests, remaining candidates, and repository-walking
        tests last.
    After: return ``unverifiable``, ``empty`` or ``derived`` with exactly the
        source and candidate information needed by a caller that may execute.
        A ``derived`` result may have an empty ``candidates`` list when only
        the second tranche exists; that tranche travels in
        ``sources["path_consumers"]["second"]``.
    """
    diff_source = _source_diff(changed_files, project_root)
    source_files = sorted(set(changed_files) | set(deleted_files))
    importers = _source_importers(source_files, project_root)
    non_py_consumers = _source_non_py_consumers(source_files, project_root)
    path_consumers = _source_path_consumers(changed_files, deleted_files, project_root)
    producer_citations = _source_producer_citations(
        changed_files, deleted_files, project_root
    )
    repo_walkers = _source_repo_walkers(project_root)
    sources = {
        "diff": diff_source,
        "importers": importers,
        "non_py_consumers": non_py_consumers,
        "path_consumers": path_consumers,
        "producer_citations": producer_citations,
        "repo_walkers": repo_walkers,
    }
    if producer_citations["status"] == "partial" or repo_walkers["status"] == "partial":
        cause = (
            producer_citations["cause"]
            if producer_citations["status"] == "partial"
            else repo_walkers["cause"]
        )
        return {
            "status": "unverifiable",
            "candidates": [],
            "sources": sources,
            "cause": cause,
        }
    today_candidates = {
        *diff_source["tests"],
        *importers["tests"],
        *non_py_consumers["tests"],
        *path_consumers["tests"],
        *producer_citations["tests"],
    }
    first_files = {candidate.split("::", 1)[0] for candidate in today_candidates}
    second_files = [
        path for path in path_consumers.get("files", []) if path not in first_files
    ]
    second_files.sort(
        key=lambda path: ((project_root / Path(path)).stat().st_size, path)
    )
    path_consumers["second"] = second_files
    candidates = _order_focal_candidates(
        today_candidates,
        changed_files,
        deleted_files,
        set(repo_walkers["tests"]),
    )
    if not candidates and not second_files:
        return {"status": "empty", "candidates": [], "sources": sources}
    return {"status": "derived", "candidates": candidates, "sources": sources}


def derive_and_run_ticket_focales(
    project_root: Path,
    changed_files: list[str],
    deleted_files: list[str],
    *,
    budget_seconds: float | None = None,
    env: dict[str, str] | None = None,
    turn: Callable[[], object] | None = None,
    processes: int = 1,
) -> dict:
    """Derive and run prioritized focal candidates with per-file reporting.

    Before: ``project_root`` is the tree to TEST (a resultant-tree checkout
        for ``integrate_ticket.py``'s pre-merge gate, never a live HEAD that a
        caller is about to mutate); ``changed_files``/``deleted_files`` are the
        ticket window's diff (``ACMR``/``D``), never the suite-wide
        ``previous_failures``/``tests_since_green`` sources that ``run_preflight``
        also unions for its own informational gate.
    During: derive the first tranche and the ordered second-tranche files with
        ``derive_ticket_focales``; acquire one shared turn and run the first
        tranche with its existing budget, then run ``second_candidates`` with a
        600-second total budget when the first tranche is green or empty.
        ``processes`` is forwarded to both execution tranches.
    After: return ``{"status": ..., "candidates": [...],
        "second_candidates": [...], "unfinished_files": [...], ...}``; a
        timeout in the second tranche becomes ``green`` with unfinished files
        only when no red file remains pending repetition; otherwise it remains
        ``timeout``,
        while a first-tranche timeout remains ``timeout``. The shared turn
        context must yield ``None`` before any candidate runs. Empty and
        unverifiable derivations return without requesting the turn or invoking
        pytest. Otherwise ``status`` is ``no_turn`` when the turn is refused,
        or the execution status (``green``, ``red``, ``timeout`` or
        ``command_too_long``), with the full execution under ``execution``.
    """
    derived = derive_ticket_focales(project_root, changed_files, deleted_files)
    if derived["status"] != "derived":
        return {**derived, "second_candidates": [], "unfinished_files": []}
    candidates = derived["candidates"]
    sources = derived["sources"]
    second_candidates = [
        nodeid
        for path in sources["path_consumers"].get("second", [])
        for nodeid in _nodeids_for_file(project_root, path)
    ]
    context = nullcontext() if turn is None else turn()
    with context as cause:
        if cause is not None:
            return {
                "status": "no_turn",
                "candidates": candidates,
                "second_candidates": second_candidates,
                "sources": sources,
                "unfinished_files": [],
                "cause": cause,
            }
        execution = None
        if candidates:
            execution = _run_candidates(
                project_root,
                candidates,
                budget_seconds=budget_seconds,
                env=env,
                kill_process_tree=budget_seconds is not None,
                report_files=True,
                processes=processes,
            )
        if execution is not None and execution["status"] != "green":
            return {
                "status": execution["status"],
                "candidates": candidates,
                "second_candidates": second_candidates,
                "sources": sources,
                "execution": execution,
                "unfinished_files": [],
            }
        if not second_candidates:
            return {
                "status": "green",
                "candidates": candidates,
                "second_candidates": [],
                "sources": sources,
                "execution": execution or {"status": "green", "first_red": None},
                "unfinished_files": [],
            }
        second_execution = _run_candidates(
            project_root,
            second_candidates,
            budget_seconds=SECOND_TRANCHE_BUDGET_SECONDS,
            env=env,
            kill_process_tree=True,
            report_files=True,
            processes=processes,
        )
    unfinished_candidates = second_execution.get("unfinished_candidates", [])
    unfinished_files = list(
        dict.fromkeys(
            candidate.split("::", 1)[0] for candidate in unfinished_candidates
        )
    )
    # A timeout may leave an accompanied red unconfirmed because its repeat ran out of time.
    status = (
        "green"
        if (
            second_execution["status"] == "timeout"
            and second_execution.get("first_red") is None
        )
        else second_execution["status"]
    )
    return {
        "status": status,
        "candidates": candidates,
        "second_candidates": second_candidates,
        "sources": sources,
        "execution": second_execution,
        "unfinished_files": unfinished_files,
    }


def focal_gate_env(tree: Path) -> dict[str, str]:
    """Build the hermetic environment used by the derived focal gate.

    Before: ``tree`` is the resultant repository tree that the focal tests will
        execute, and the current process environment may contain project or
        pytest control variables.
    During: copy the Git-sanitized environment, remove only the five variables
        that can redirect project or pytest selection, and prepend ``tree/.agent``
        to ``PYTHONPATH``.
    After: return a new environment mapping without mutating ``os.environ``;
        unrelated variables, including temporary and WOT coordination names,
        remain available to child processes.
    """
    from scripts.prefix_resolver import _git_env_without_repo_identity

    environment = _git_env_without_repo_identity()
    for name in (
        "AGENT_PROJECT_ROOT",
        "PYTHONUTF8",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        environment.pop(name, None)
    agent_path = str(tree / ".agent")
    previous_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        f"{agent_path}{os.pathsep}{previous_pythonpath}"
        if previous_pythonpath
        else agent_path
    )
    return environment


def _write_report(report: dict, output_path: Path) -> None:
    """Write only the preflight artifact in canonical JSON form."""
    resolved_output = output_path.resolve()
    if resolved_output.name in {"last-run.json", "last-run.log", "run_history.jsonl"}:
        raise ValueError(
            f"preflight output forbidden: canonical runner artifact {resolved_output.name}"
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _is_ancestor(project_root: Path, candidate: str, ref: str) -> bool | None:
    """Return True/False for Git ancestry, or None when a SHA does not resolve."""
    result = subprocess.run(  # noqa: S603 - fixed read-only Git command
        ["git", "merge-base", "--is-ancestor", candidate, ref],  # noqa: S607
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    return None


def _latest_green_commit(  # noqa: C901
    last_run_path: Path, history_path: Path
) -> tuple[str | None, str]:
    """Resolve the newest full-suite green ``tested_commit_sha``.

    Deuda declarada (WOT-2026-393n): replica a mano el predicado de verde de
    ``check_suite_freshness.py`` (inline en su ``main()``, no importable sin
    efectos laterales). Si ese predicado cambia alli, sincronizar aqui.
    """

    def _is_green_row(row: dict) -> bool:
        if row.get("status") != "finished" or row.get("exit_code") != 0:
            return False
        if row.get("level") != "all" or row.get("args_mode") != "default_discovery":
            return False
        return bool(row.get("tested_commit_sha"))

    try:
        data = json.loads(last_run_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and _is_green_row(data):
        return str(data["tested_commit_sha"]), f"verde en {last_run_path}"

    if not history_path.exists():
        return (
            None,
            f"sin verde: {last_run_path} ausente/no verde y {history_path} ausente",
        )
    try:
        lines = history_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, f"sin verde: {history_path} ilegible"
    green_rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(row, dict) and _is_green_row(row):
            green_rows.append(row)
    if not green_rows:
        return (
            None,
            f"sin verde: ninguna fila finished/exit0/level=all/default_discovery con sha en {history_path}",
        )
    latest = max(green_rows, key=lambda row: str(row.get("finished_at") or ""))
    return str(
        latest["tested_commit_sha"]
    ), f"verde en {history_path} (fallback de run_history)"


def _source_tests_since_green(
    project_root: Path,
    head_ref: str,
    history_path: Path,
    last_run_path: Path,
    working_tree_files: Sequence[str] | None = None,
) -> dict:
    """Report test files touched since the latest green ``tested_commit_sha``."""
    green_sha, cause = _latest_green_commit(last_run_path, history_path)
    if green_sha is None:
        return {
            "status": "partial",
            "tests": [],
            "files": [],
            "cause": cause,
            "sha": None,
        }
    ancestor = _is_ancestor(project_root, green_sha, head_ref)
    if ancestor is not True:
        return {
            "status": "partial",
            "tests": [],
            "files": [],
            "sha": None,
            "cause": f"sha verde {green_sha} no resuelve o no es ancestro de {head_ref}",
        }
    head_sha = _run_git(project_root, "rev-parse", head_ref)
    working_files = {_normalise_path(path) for path in (working_tree_files or ())}
    if green_sha == head_sha and not working_files:
        return {
            "status": "empty",
            "tests": [],
            "files": [],
            "sha": green_sha,
            "cause": "verde == HEAD: sin tests cambiados",
        }
    changed = set(_diff_files(project_root, green_sha, head_ref)) | working_files
    test_files = sorted(path for path in changed if _is_test_file(path))
    if not test_files:
        return {
            "status": "empty",
            "tests": [],
            "files": test_files,
            "sha": green_sha,
            "cause": "verde existe; diff sin ficheros de test modificados",
        }
    tests = sorted(
        {
            nodeid
            for path in test_files
            for nodeid in _nodeids_for_file(project_root, path)
        }
    )
    return {
        "status": "included",
        "tests": tests,
        "files": test_files,
        "sha": green_sha,
        "cause": "ficheros de test modificados desde el ultimo verde",
    }


def _gate_source_metadata(source: dict, *, mandatory_partial: bool) -> dict:
    """Add gate applicability metadata without changing legacy source fields."""
    enriched = dict(source)
    status = source.get("status")
    if status == "included":
        applicability = "applicable"
        mandatory = True
    elif status == "empty":
        applicability = "not_applicable"
        mandatory = False
    else:
        applicability = "partial"
        mandatory = mandatory_partial
    enriched["applicability"] = applicability
    enriched["mandatory"] = mandatory
    return enriched


def _gate_blocking_reasons(_sources: dict[str, dict], execution: dict) -> list[str]:
    """Return stable reasons that prevent the canonical suite from starting."""
    reasons: list[str] = []
    execution_status = execution.get("status")
    if execution_status == "red":
        first_red = execution.get("first_red") or {}
        reasons.append(
            "consumidor rojo: "
            f"{first_red.get('candidate', 'desconocido')} "
            f"rc={first_red.get('exit_code', 'desconocido')}"
        )
    elif execution_status == "command_too_long":
        reasons.append(f"command_too_long: {execution.get('candidate', 'desconocido')}")
    elif execution_status == "tree_changed":
        reasons.append(
            str(execution.get("cause") or "el arbol cambio durante la puerta")
        )
    return reasons


def run_preflight(  # noqa: C901
    project_root: Path,
    *,
    base: str | None = None,
    head_ref: str | None = None,
    history_path: Path | None = None,
    last_run_path: Path | None = None,
    output_path: Path | None = None,
    changed_files: Sequence[str] | None = None,
    execute: bool = True,
    budget_seconds: float | None = None,
    gate: bool = False,
) -> dict:
    """Build and persist a preflight report, optionally as a suite gate.

    Before: ``project_root`` identifies the repository; optional paths and
        ``changed_files`` provide hermetic fixtures. Canonical runner seals are
        never opened for writing and are not dependencies of this function.
    During: union previous failures, changed-test node-ids and AST importers;
        optionally run candidates with ``--maxfail=1`` and the supplied
        execution budget.
    After: write only ``last-preflight.json`` (or ``output_path``) and return
        the report. The legacy default remains informative; ``gate=True`` adds
        applicability, SHA/fingerprint freshness and blocking verdict fields.
    """
    root = project_root.resolve()
    gate_started = time.monotonic() if gate else None
    head = head_ref or "HEAD"
    history = history_path or root / DEFAULT_HISTORY
    last_run = last_run_path if last_run_path is not None else root / DEFAULT_LAST_RUN
    output = output_path or root / DEFAULT_OUTPUT
    working_tree_files: list[str] = []
    tree_fingerprint: str | None = None
    gate_setup_cause: str | None = None
    if gate:
        try:
            head = _run_git(root, "rev-parse", head)
            tree_fingerprint = capture_tree_fingerprint(root)
            working_tree_files = _working_tree_files(root)
        except (OSError, RuntimeError) as exc:
            gate_setup_cause = f"puerta no evaluable al iniciar: {exc}"

    def _budget_expired() -> bool:
        return bool(
            gate
            and budget_seconds is not None
            and gate_started is not None
            and time.monotonic() - gate_started >= budget_seconds
        )

    if changed_files is None:
        resolved_base = base or _resolve_default_base(root, head)
        if resolved_base is None:
            changed = []
            deleted = []
            diff_cause = "base no resolvible: merge-base(origin/main, HEAD)"
        else:
            changed = _diff_files(root, resolved_base, head)
            deleted = _diff_files(root, resolved_base, head, diff_filter="D")
            diff_cause = None
        if gate and gate_setup_cause is not None:
            diff_cause = gate_setup_cause
        if gate and _budget_expired() and diff_cause is None:
            diff_cause = "presupuesto agotado durante resolucion de base/huella"
    else:
        resolved_base = base
        changed = sorted({_normalise_path(path) for path in changed_files})
        deleted = []
        diff_cause = None
    if gate and gate_setup_cause is not None and diff_cause is None:
        diff_cause = gate_setup_cause
    if gate:
        changed = sorted(set(changed) | set(working_tree_files))
        if _budget_expired() and diff_cause is None:
            diff_cause = "presupuesto agotado durante seleccion"

    previous = _latest_failure_source(history)
    diff_source = _source_diff(changed, root)
    if diff_cause is not None:
        diff_source = {
            "status": "partial",
            "tests": [],
            "files": [],
            "cause": diff_cause,
        }
    importers = _source_importers(changed, root)
    non_py_consumers = _source_non_py_consumers(changed, root)
    producer_citations = _source_producer_citations(changed, deleted, root)
    tests_since_green = _source_tests_since_green(
        root, head, history, last_run, working_tree_files
    )
    candidates = sorted(
        set(previous["tests"])
        | set(diff_source["tests"])
        | set(importers["tests"])
        | set(non_py_consumers["tests"])
        | set(producer_citations["tests"])
        | set(tests_since_green["tests"])
    )
    if gate and _budget_expired():
        execution = {
            "status": "selection_timeout",
            "first_red": None,
            "cause": "presupuesto agotado durante resolucion de base/huella/seleccion",
        }
    elif execute and candidates:
        remaining_budget = budget_seconds
        if gate and budget_seconds is not None and gate_started is not None:
            remaining_budget = max(
                0.0, budget_seconds - (time.monotonic() - gate_started)
            )
        execution = _run_candidates(root, candidates, budget_seconds=remaining_budget)
    else:
        execution = {"status": "not_run", "first_red": None}
    partial = execution.get("status") in {
        "timeout",
        "selection_timeout",
        "command_too_long",
    } or any(
        source["status"] == "partial"
        for source in (
            previous,
            diff_source,
            importers,
            non_py_consumers,
            producer_citations,
            tests_since_green,
        )
    )
    report = {
        "schema_version": SCHEMA_VERSION,
        "is_gate": gate,
        "verdict": "PARCIAL" if partial else "VERDE",
        "base": resolved_base,
        "head": head,
        "sources": {
            "previous_failures": previous,
            "diff": diff_source,
            "importers": importers,
            "non_py_consumers": non_py_consumers,
            "producer_citations": producer_citations,
            "tests_since_green": tests_since_green,
        },
        "candidates": candidates,
        "execution": execution,
    }
    if gate:
        gate_sources = {
            "previous_failures": _gate_source_metadata(
                previous, mandatory_partial=False
            ),
            "diff": _gate_source_metadata(
                diff_source, mandatory_partial=diff_cause is not None
            ),
            "importers": _gate_source_metadata(importers, mandatory_partial=False),
            "non_py_consumers": _gate_source_metadata(
                non_py_consumers, mandatory_partial=False
            ),
            "producer_citations": _gate_source_metadata(
                producer_citations, mandatory_partial=True
            ),
            "tests_since_green": _gate_source_metadata(
                tests_since_green, mandatory_partial=True
            ),
        }
        report["sources"] = gate_sources
        if tree_fingerprint is not None:
            report["tree_fingerprint"] = tree_fingerprint
        report["selection_started_at_monotonic"] = gate_started
        report["selection_elapsed_s"] = (
            time.monotonic() - gate_started if gate_started is not None else None
        )
        report["head_ref"] = head_ref or "HEAD"
        report["blocking_reasons"] = _gate_blocking_reasons(gate_sources, execution)
        if tree_fingerprint is not None:
            try:
                current_head = _run_git(root, "rev-parse", "HEAD")
                current_fingerprint = capture_tree_fingerprint(root)
            except (OSError, RuntimeError) as exc:
                execution["status"] = "tree_changed"
                execution["cause"] = f"evidencia final no evaluable: {exc}"
                report["blocking_reasons"] = _gate_blocking_reasons(
                    gate_sources, execution
                )
            else:
                if current_head != head:
                    execution["status"] = "tree_changed"
                    execution["cause"] = (
                        f"SHA cambio durante la puerta: evidencia={head}, "
                        f"actual={current_head}"
                    )
                    report["blocking_reasons"] = _gate_blocking_reasons(
                        gate_sources, execution
                    )
                elif current_fingerprint != tree_fingerprint:
                    execution["status"] = "tree_changed"
                    execution["cause"] = "el arbol cambio durante la puerta"
                    report["blocking_reasons"] = _gate_blocking_reasons(
                        gate_sources, execution
                    )
        report["blocked"] = bool(report["blocking_reasons"])
        report["verdict"] = "PARCIAL" if partial or report["blocked"] else "VERDE"
    _write_report(report, output)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    """Run the explicit ``--preflight`` CLI and print its non-gating verdict."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true", required=True)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", type=str)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--no-run",
        action="store_true",
        help="solo descubre candidatos; no ejecuta pytest",
    )
    args = parser.parse_args(argv)
    root = args.project_root.resolve()
    history = args.history
    output = args.output
    if history is not None and not history.is_absolute():
        history = root / history
    if output is not None and not output.is_absolute():
        output = root / output
    report = run_preflight(
        root,
        base=args.base,
        history_path=history,
        output_path=output,
        execute=not args.no_run,
    )
    print("[suite-preflight] NO ES GATE: no sustituye la suite canonica")
    print(f"[suite-preflight] VEREDICTO: {report['verdict']}")
    for name, source in report["sources"].items():
        print(
            f"[suite-preflight] {name}: {source['status'].upper()} - {source['cause']}"
        )
    if report["execution"]["first_red"] is None:
        print(f"[suite-preflight] candidatos: {len(report['candidates'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
