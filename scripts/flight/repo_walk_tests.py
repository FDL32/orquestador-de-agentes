"""Detect repository-walking tests from Python source trees.

Before: Read tracked motor files and candidate test files as Python ASTs.
During: Infer repository traversal, fixture, and unittest relationships.
After: Return matching test identifiers, or raise RuntimeError for unavailable
       or unreadable required repository data.
"""

import ast
import collections
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path


# Methods that can walk directories.
WALK_METHODS = {"rglob", "glob", "iterdir", "walk", "scandir"}
# Project-local walking helpers.
LOCAL_WALKERS = {"_safe_walk", "_iter_rglob_tolerant"}
# Git subcommands that imply repository inspection.
GIT_COMMANDS = {"ls-files", "ls-tree", "grep"}
# Names commonly used for project roots.
ROOT_NAME_PATTERN = re.compile(r"^_?(MOTOR|PROJECT|REPO)?_?ROOT$|^_?(motor|repo)_root$")
# File-copy functions that can duplicate a repository tree.
COPY_FUNCTIONS = {"copy", "copy2", "copyfile", "copytree"}
# Fixture names that provide temporary directories.
TEMPORARY_FIXTURES = {
    "tmp_path",
    "tmp_path_factory",
    "tmpdir",
    "TemporaryDirectory",
    "mkdtemp",
}
# Synchronous and asynchronous function nodes.
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
# Syntax nodes that can contain nested tests.
BLOCK_NODE_TYPES = tuple(
    node
    for node in (
        ast.If,
        ast.Try,
        getattr(ast, "TryStar", None),
        ast.For,
        ast.While,
        ast.With,
        getattr(ast, "AsyncWith", None),
        getattr(ast, "Match", None),
    )
    if node is not None
)
# Fixture and unittest setup method names.
SETUP_NAMES = {
    "setUp",
    "setUpClass",
    "setup_method",
    "setup_class",
    "setup_module",
    "setup_function",
}


def _is_fixture(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Identify a pytest fixture function.

    Before: Receive an AST function node with decorators.
    During: Compare each decorator expression with the fixture decorators.
    After: Return whether the function is decorated as a fixture.
    """
    return any(
        ast.unparse(decorator.func if isinstance(decorator, ast.Call) else decorator)
        in ("pytest.fixture", "fixture")
        for decorator in function.decorator_list
    )


def _is_autouse_fixture(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Identify a fixture configured with autouse=True.

    Before: Receive an AST function node with decorators.
    During: Inspect fixture call keywords for a literal true autouse value.
    After: Return whether the function is an autouse fixture.
    """
    return any(
        isinstance(decorator, ast.Call)
        and ast.unparse(decorator.func) in ("pytest.fixture", "fixture")
        and any(
            keyword.arg == "autouse"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in decorator.keywords
        )
        for decorator in function.decorator_list
    )


def _used_fixture_names(decorators: list[ast.expr]) -> set[str]:
    """Extract fixture names from usefixtures decorators.

    Before: Receive a sequence of AST decorators.
    During: Read literal arguments of pytest.mark.usefixtures calls.
    After: Return the referenced fixture names.
    """
    return {
        argument.value
        for expression in decorators
        for decorator in (
            expression.elts
            if isinstance(expression, (ast.List, ast.Tuple))
            else [expression]
        )
        if isinstance(decorator, ast.Call)
        and ast.unparse(decorator.func) == "pytest.mark.usefixtures"
        for argument in decorator.args
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    }


def _is_working_directory(expression: ast.AST) -> bool:
    """Identify expressions that resolve the current working directory.

    Before: Receive an AST expression.
    During: Match Path.cwd, os.getcwd, Path(), and Path(".").
    After: Return whether the expression is a working-directory constructor.
    """
    if not isinstance(expression, ast.Call):
        return False
    function_name = ast.unparse(expression.func)
    return function_name in ("Path.cwd", "os.getcwd") or (
        function_name in ("Path", "pathlib.Path")
        and (
            not expression.args
            or (
                len(expression.args) == 1
                and isinstance(expression.args[0], ast.Constant)
                and expression.args[0].value == "."
            )
        )
    )


def _is_glob_module_call(call: ast.Call) -> bool:
    """Identify a glob module traversal call.

    Before: Receive an AST call node.
    During: Unparse its callable expression.
    After: Return whether it calls glob.glob or glob.iglob.
    """
    return isinstance(call.func, ast.Attribute) and ast.unparse(call.func) in (
        "glob.glob",
        "glob.iglob",
    )


def _is_unittest_class(
    node: ast.ClassDef,
    classes: dict[str, ast.ClassDef] | None = None,
    seen: frozenset[str] = frozenset(),
) -> bool:
    """Identify a class inheriting from unittest.TestCase.

    Before: Receive an AST class node.
    During: Follow direct base names and same-file class inheritance.
    After: Return whether a base is named TestCase.
    """
    if not isinstance(node, ast.ClassDef):
        return False
    if node.name in seen:
        return False
    next_seen = seen | {node.name}
    return any(
        (isinstance(base, ast.Name) and base.id == "TestCase")
        or (isinstance(base, ast.Attribute) and base.attr == "TestCase")
        or (
            classes is not None
            and isinstance(base, ast.Name)
            and base.id in classes
            and _is_unittest_class(classes[base.id], classes, next_seen)
        )
        for base in node.bases
    )


@dataclass
class Catalog:
    """Index motor source files and memoized traversal results."""

    sources: dict[str, list[Path]] = field(default_factory=dict)
    memo: dict[str, set[str]] = field(default_factory=dict)


@dataclass
class TestSource:
    """Collected AST facts used while analyzing one test source file."""

    tree: ast.Module  # Parsed source tree.
    nodes: list[ast.AST]  # All nodes in the source tree.
    depth: int  # Relative path depth used for __file__ ancestry.
    scopes: dict[ast.AST, ast.AST | None]  # Containing function for each node.
    functions: dict[
        str, list[ast.FunctionDef | ast.AsyncFunctionDef]
    ]  # Function definitions by name.
    local_names: dict[ast.AST, set[str]]  # Names local to each function scope.
    modules: dict[str, str | None]  # Local module names and their motor modules.
    imported_names: dict[str, str]  # Local imported names and their real names.
    cited_scripts: set[str]  # Motor module stems cited as .py strings.
    derived: set[tuple[ast.AST | None, str]]  # Names derived from repository roots.
    exact_roots: set[tuple[ast.AST | None, str]]  # Names known to be exact roots.
    module_values: dict[
        str, list[ast.stmt]
    ]  # Module variables and defining statements.
    descendants: dict[ast.AST, tuple[ast.AST, ...]]  # Cached AST descendant walks.
    assigned_values: dict[
        tuple[ast.AST | None, str], list[ast.AST]
    ]  # Assigned expressions by scope and name.
    owner_class: dict[
        ast.FunctionDef | ast.AsyncFunctionDef, ast.ClassDef
    ]  # Direct class owner of each method.
    class_attributes: dict[
        tuple[ast.ClassDef, str], list[tuple[ast.AST, ast.AST | None]]
    ]  # Class-root values and the scope where each value was assigned.
    class_attribute_checks: set[tuple[ast.ClassDef, str]]  # Active resolutions.


@dataclass
class Marks:
    """Record repository-related behavior found in a test source."""

    walks: set[str]  # Tests that enumerate repository data.
    controls: set[str]  # Tests that launch or call a control with a root.
    controls_by_cwd: set[str]  # Tests that launch a control with root cwd.
    tree_copies: set[str]  # Tests that copy a repository tree.
    file_copies: set[str]  # Tests that copy repository files.


Checker = Callable[[ast.AST, ast.AST | None, TestSource], bool]


def _descendants(node: ast.AST, source: TestSource) -> tuple[ast.AST, ...]:
    """Return and cache the AST descendants of a source node.

    Before: Receive an AST node and its loaded source state.
    During: Reuse an existing walk or compute it once with ast.walk.
    After: Return the stable descendant tuple for repeated analysis passes.
    """
    if node not in source.descendants:
        source.descendants[node] = tuple(ast.walk(node))
    return source.descendants[node]


def _expression_values(
    expression: ast.AST,
    scope: ast.AST | None,
    source: TestSource,
    seen: frozenset[tuple[ast.AST | None, str]] = frozenset(),
) -> tuple[ast.AST, ...]:
    """Resolve a name to its scoped assigned expressions recursively.

    Before: Receive an expression, its scope, source bindings, and visited names.
    During: Resolve local names first, then module names only when the name is
        not local, while avoiding cycles.
    After: Return the original name followed by any assigned expressions.
    """
    if not isinstance(expression, ast.Name):
        return (expression,)
    key = (scope, expression.id)
    values = source.assigned_values.get(key)
    if (
        values is None
        and scope is not None
        and expression.id not in source.local_names.get(scope, ())
    ):
        values = source.assigned_values.get((None, expression.id))
    if not values or key in seen:
        return (expression,)
    next_seen = seen | {key}
    resolved = tuple(
        value
        for assigned in values
        for value in _expression_values(assigned, scope, source, next_seen)
    )
    return (expression, *resolved)


def _class_attribute_values(
    expression: ast.AST, scope: ast.AST | None, source: TestSource
) -> tuple[tuple[ast.AST, ast.AST | None], ...]:
    """Find values assigned to self/cls or class attributes in one class.

    Before: Receive an attribute expression, its scope, and source facts.
    During: Read the precomputed class attribute values for the owning method.
    After: Return matching assigned expressions, or an empty tuple.
    """
    if not isinstance(expression, ast.Attribute) or not isinstance(
        expression.value, ast.Name
    ):
        return ()
    if expression.value.id not in {"self", "cls"}:
        return ()
    class_node = (
        source.owner_class.get(scope)
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
        else None
    )
    if class_node is None:
        return ()
    return tuple(source.class_attributes.get((class_node, expression.attr), []))


def _called_functions(
    call: ast.Call, scope: ast.AST | None, source: TestSource
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]:
    """Resolve local functions or methods invoked by a call.

    Before: Receive a call, its scope, and source function indexes.
    During: Match direct names or methods on the containing class.
    After: Return candidate definitions receiving call arguments.
    """
    if isinstance(call.func, ast.Name):
        return tuple(source.functions.get(call.func.id, ()))
    if not isinstance(call.func, ast.Attribute):
        return ()
    if not isinstance(call.func.value, ast.Name) or call.func.value.id not in {
        "self",
        "cls",
    }:
        return ()
    class_node = (
        source.owner_class.get(scope)
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
        else None
    )
    if class_node is None:
        return ()
    return tuple(
        method
        for method in class_node.body
        if isinstance(method, FUNCTION_NODES) and method.name == call.func.attr
    )


def _is_control_module(module_name: str | None) -> bool:
    """Identify a motor module that exposes a control entry point.

    Before: Receive an optional motor module stem.
    During: Check whether its name uses the control-module prefix.
    After: Return whether the module is a control module.
    """
    return bool(module_name) and module_name.startswith("check_")


def _transitive_closure(seed_names: set[str], usage: dict[str, set[str]]) -> set[str]:
    """Expand names through their transitive usage dependencies.

    Before: Receive seed names and a name-to-used-names graph.
    During: Repeatedly add graph nodes that depend on the current closure.
    After: Return the stable dependency closure.
    """
    closure = set(seed_names)
    while True:
        additions = {
            name
            for name, dependencies in usage.items()
            if name not in closure and dependencies & closure
        }
        if not additions:
            return closure
        closure |= additions


def _ast_names(node: ast.AST) -> set[str]:
    """Collect identifier and attribute names from an AST subtree.

    Before: Receive an AST node.
    During: Walk the subtree and collect Name ids and Attribute attrs.
    After: Return the combined set of names.
    """
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        if isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def _read_motor_tree(path: Path) -> ast.Module:
    """Parse one motor source file with a stable runtime error.

    Before: Receive a motor Python path.
    During: Read bytes and parse the source as an AST.
    After: Return the parsed module or raise RuntimeError with the path.
    """
    try:
        return ast.parse(path.read_bytes())
    except (OSError, SyntaxError, UnicodeError) as exc:
        raise RuntimeError(f"cannot analyze motor module: {path}") from exc


def _read_motor_module(
    path: Path,
) -> tuple[list[tuple[str, str, str]], dict[str, set[str]], set[str]]:
    """Read one motor module's imports, uses, and traversal seeds.

    Before: Receive a tracked motor Python path.
    During: Parse its AST and inspect imports, function uses, walks, and git literals.
    After: Return import edges, function-use sets, and local traversal seeds.
    """
    tree = _read_motor_tree(path)
    imports: list[tuple[str, str, str]] = []
    uses: dict[str, set[str]] = {}
    seeds = set(LOCAL_WALKERS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            target = node.module.split(".")[-1]
            imports.extend(
                (target, item.name, item.asname or item.name) for item in node.names
            )
        if isinstance(node, FUNCTION_NODES):
            uses.setdefault(node.name, set()).update(_ast_names(node))
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in WALK_METHODS
                    and ast.unparse(child.func) != "ast.walk"
                ) or (
                    isinstance(child, ast.Constant)
                    and isinstance(child.value, str)
                    and child.value in GIT_COMMANDS
                ):
                    seeds.add(node.name)
    return imports, uses, seeds


def _resolve_motor_marks(
    modules: set[str],
    imports: dict[str, list[tuple[str, str, str]]],
    marks: dict[str, set[str]],
    uses_by_module: dict[str, dict[str, set[str]]],
) -> None:
    """Resolve motor traversal marks across reachable import edges.

    Before: Receive reachable modules and their collected edges, marks, and uses.
    During: Propagate aliases and transitive local uses until stable.
    After: Mutate marks with the complete reachable fixed point.
    """
    changed = True
    while changed:
        changed = False
        for current in modules:
            for target, name, alias in imports[current]:
                if name in marks.get(target, set()) and alias not in marks[current]:
                    marks[current].add(alias)
                    changed = True
            expanded = _transitive_closure(marks[current], uses_by_module[current])
            if expanded != marks[current]:
                marks[current] = expanded
                changed = True


def _resolve_traversal_functions(module_name: str, catalog: Catalog) -> set[str]:
    """Resolve traversal functions reachable from one motor module.

    Before: Receive a module stem and motor catalog.
    During: Read reachable modules and resolve their traversal marks to a fixed point.
    After: Return marked function names for the requested module.
    """
    if module_name in catalog.memo:
        return catalog.memo[module_name]
    pending = [module_name]
    modules: set[str] = set()
    imports: dict[str, list[tuple[str, str, str]]] = collections.defaultdict(list)
    marks: dict[str, set[str]] = {}
    uses_by_module: dict[str, dict[str, set[str]]] = {}
    while pending:
        current = pending.pop()
        if current in modules or current not in catalog.sources:
            continue
        modules.add(current)
        local_imports: list[tuple[str, str, str]] = []
        local_uses: dict[str, set[str]] = {}
        seeds = set(LOCAL_WALKERS)
        for path in catalog.sources[current]:
            module_imports, module_uses, module_seeds = _read_motor_module(path)
            local_imports.extend(module_imports)
            for name, uses in module_uses.items():
                local_uses.setdefault(name, set()).update(uses)
            seeds.update(module_seeds)
        imports[current].extend(local_imports)
        pending.extend(target for target, _, _ in local_imports)
        marks[current] = _transitive_closure(seeds, local_uses)
        uses_by_module[current] = local_uses
    _resolve_motor_marks(modules, imports, marks, uses_by_module)
    catalog.memo.update(marks)
    return catalog.memo.get(module_name, set())


def _ascends_to_root(expression: ast.AST, depth: int) -> bool:
    """Check whether an expression ascends from __file__ to the project root.

    Before: Receive an AST expression and relative path depth.
    During: Follow parent, parents, resolve/absolute, and Path wrappers.
    After: Return whether the ancestry reaches __file__ at the requested depth.
    """
    parent_levels = 0
    while True:
        if isinstance(expression, ast.Attribute) and expression.attr == "parent":
            parent_levels += 1
            expression = expression.value
        elif (
            isinstance(expression, ast.Subscript)
            and isinstance(expression.value, ast.Attribute)
            and expression.value.attr == "parents"
            and isinstance(expression.slice, ast.Constant)
        ):
            parent_levels += expression.slice.value + 1
            expression = expression.value.value
        elif (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Attribute)
            and expression.func.attr in ("resolve", "absolute")
        ):
            expression = expression.func.value
        elif (
            isinstance(expression, ast.Call)
            and ast.unparse(expression.func) in ("Path", "pathlib.Path")
            and expression.args
        ):
            expression = expression.args[0]
        else:
            return (
                isinstance(expression, ast.Name)
                and expression.id == "__file__"
                and parent_levels == depth
            )


def _visit_scopes(
    node: ast.AST,
    scope: ast.AST | None,
    scopes: dict[ast.AST, ast.AST | None],
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> None:
    """Collect containing scopes and function definitions.

    Before: Receive an AST node and empty scope indexes.
    During: Visit descendants and assign each node its containing function.
    After: Populate both indexes in source traversal order.
    """
    for child in ast.iter_child_nodes(node):
        scopes[child] = scope
        if isinstance(child, FUNCTION_NODES):
            functions[child.name].append(child)
            _visit_scopes(child, child, scopes, functions)
        else:
            _visit_scopes(child, scope, scopes, functions)


def _collect_local_names(
    nodes: list[ast.AST],
    scopes: dict[ast.AST, ast.AST | None],
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> dict[ast.AST, set[str]]:
    """Collect function arguments and assignments local to each scope.

    Before: Receive AST nodes, scope assignments, and function definitions.
    During: Seed arguments and add stored names to their containing functions.
    After: Return the local-name index used by root propagation.
    """
    local_names = {
        function: {
            argument.arg
            for argument in (
                function.args.posonlyargs
                + function.args.args
                + function.args.kwonlyargs
            )
        }
        for definitions in functions.values()
        for function in definitions
    }
    for node in nodes:
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store)
            and scopes.get(node) is not None
        ):
            local_names[scopes[node]].add(node.id)
    return local_names


def _collect_imports(
    nodes: list[ast.AST], catalog: Catalog
) -> tuple[dict[str, str | None], dict[str, str]]:
    """Collect motor imports and imported root names.

    Before: Receive source AST nodes and the motor catalog.
    During: Resolve direct and from-import aliases against catalog modules.
    After: Return local module bindings and their imported real names.
    """
    modules: dict[str, str | None] = {}
    imported_names: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] in catalog.sources:
                    modules[alias.asname or alias.name.split(".")[0]] = (
                        alias.name.split(".")[-1]
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            module_name = node.module.split(".")[-1]
            for alias in node.names:
                local_name = alias.asname or alias.name
                if alias.name in catalog.sources and module_name not in catalog.sources:
                    modules[local_name] = alias.name
                elif module_name in catalog.sources:
                    modules[local_name] = module_name
                    imported_names[local_name] = alias.name
    return modules, imported_names


def _collect_loaded_modules(
    nodes: list[ast.AST], modules: dict[str, str | None]
) -> None:
    """Add variables loaded dynamically by import helpers.

    Before: Receive AST nodes and the current module binding index.
    During: Inspect assignments calling import_module or module loaders.
    After: Mutate the index with loaded module names or unknown bindings.
    """
    for node in nodes:
        if not (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and re.search(
                r"module_from_spec|import_module|_load", ast.unparse(node.value.func)
            )
        ):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if (
                ast.unparse(node.value.func) == "importlib.import_module"
                and node.value.args
                and isinstance(node.value.args[0], ast.Constant)
                and isinstance(node.value.args[0].value, str)
            ):
                modules[target.id] = node.value.args[0].value.split(".")[-1]
            else:
                modules.setdefault(target.id, None)


def _collect_cited_scripts(nodes: list[ast.AST], catalog: Catalog) -> set[str]:
    """Collect motor module stems cited by literal Python filenames.

    Before: Receive AST nodes and the motor catalog.
    During: Filter single-line .py string literals to catalog modules.
    After: Return the matching module stems.
    """
    return {
        Path(node.value).stem
        for node in nodes
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.endswith(".py")
        and "\n" not in node.value
        and Path(node.value).stem in catalog.sources
    }


def _collect_module_values(tree: ast.Module) -> dict[str, list[ast.stmt]]:
    """Collect assignments that define module-level variables.

    Before: Receive a parsed test module.
    During: Walk top-level assignment and loop statements for stored names.
    After: Return each module variable with its defining statements.
    """
    module_values: dict[str, list[ast.stmt]] = {}
    for statement in tree.body:
        if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.For, ast.AugAssign)):
            for node in ast.walk(statement):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    module_values.setdefault(node.id, []).append(statement)
    return module_values


def _collect_assigned_values(
    nodes: list[ast.AST], scopes: dict[ast.AST, ast.AST | None]
) -> dict[tuple[ast.AST | None, str], list[ast.AST]]:
    """Collect expressions assigned to names in each scope.

    Before: Receive AST nodes and their containing-function scope index.
    During: Record simple assignments and augmented assignments by target name.
    After: Return scoped expression bindings for command-list resolution.
    """
    assigned: dict[tuple[ast.AST | None, str], list[ast.AST]] = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
            value = node.value
        else:
            continue
        if value is None:
            continue
        scope = scopes.get(node)
        for target in targets:
            for child in ast.walk(target):
                if isinstance(child, ast.Name):
                    assigned.setdefault((scope, child.id), []).append(value)
    return assigned


def _assignment_parts(
    statement: ast.stmt,
) -> tuple[list[ast.AST], ast.AST | None] | None:
    """Return assignment targets and value for supported assignment nodes.

    Before: Receive one class or method statement.
    During: Normalize simple, annotated, and augmented assignments.
    After: Return targets/value or None for non-assignment statements.
    """
    if isinstance(statement, ast.Assign):
        return statement.targets, statement.value
    if isinstance(statement, (ast.AnnAssign, ast.AugAssign)):
        return [statement.target], statement.value
    return None


def _collect_class_body_attributes(
    class_node: ast.ClassDef,
    attributes: dict[tuple[ast.ClassDef, str], list[tuple[ast.AST, ast.AST | None]]],
) -> None:
    """Record names assigned directly in one class body.

    Before: Receive a class and the destination attribute index.
    During: Inspect only direct class-body assignments.
    After: Add each named value with module scope as its assignment scope.
    """
    for statement in class_node.body:
        parts = _assignment_parts(statement)
        if parts is None:
            continue
        targets, value = parts
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                attributes.setdefault((class_node, target.id), []).append((value, None))


def _collect_method_attributes(
    class_node: ast.ClassDef,
    method: ast.FunctionDef | ast.AsyncFunctionDef,
    scopes: dict[ast.AST, ast.AST | None],
    attributes: dict[tuple[ast.ClassDef, str], list[tuple[ast.AST, ast.AST | None]]],
) -> None:
    """Record self/cls attributes assigned directly in one method.

    Before: Receive a method, its class, scopes, and destination index.
    During: Ignore nested functions and ordinary local-name assignments.
    After: Add self/cls values with the method as assignment scope.
    """
    for node in ast.walk(method):
        parts = _assignment_parts(node) if isinstance(node, ast.stmt) else None
        if parts is None or scopes.get(node) is not method:
            continue
        targets, value = parts
        if value is None:
            continue
        for target in targets:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in {"self", "cls"}
            ):
                attributes.setdefault((class_node, target.attr), []).append(
                    (value, method)
                )


def _collect_class_attributes(
    tree: ast.Module, scopes: dict[ast.AST, ast.AST | None]
) -> tuple[
    dict[ast.FunctionDef | ast.AsyncFunctionDef, ast.ClassDef],
    dict[tuple[ast.ClassDef, str], list[tuple[ast.AST, ast.AST | None]]],
]:
    """Index direct method owners and repository-root class assignments.

    Before: Receive a parsed module and its containing-function scope index.
    During: Record class-body names and self/cls attributes once, preserving
        the scope where each value was assigned.
    After: Return constant-time owner and class-attribute indexes.
    """
    owner_class: dict[ast.FunctionDef | ast.AsyncFunctionDef, ast.ClassDef] = {}
    attributes: dict[
        tuple[ast.ClassDef, str], list[tuple[ast.AST, ast.AST | None]]
    ] = {}
    for class_node in (node for node in tree.body if isinstance(node, ast.ClassDef)):
        methods = [
            member for member in class_node.body if isinstance(member, FUNCTION_NODES)
        ]
        owner_class.update({method: class_node for method in methods})
        _collect_class_body_attributes(class_node, attributes)
        for method in methods:
            _collect_method_attributes(class_node, method, scopes, attributes)
    return owner_class, attributes


def _load_test_source(
    source: str | bytes, relative: str, catalog: Catalog
) -> TestSource:
    """Parse a test source and collect all facts needed by analysis.

    Before: Receive source text, its relative path, and the motor catalog.
    During: Build AST, scope, import, root, citation, and module-value indexes.
    After: Return one typed TestSource containing the complete analysis state.
    """
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    scopes: dict[ast.AST, ast.AST | None] = {}
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = (
        collections.defaultdict(list)
    )
    _visit_scopes(tree, None, scopes, functions)
    owner_class, class_attributes = _collect_class_attributes(tree, scopes)
    modules, imported_names = _collect_imports(nodes, catalog)
    _collect_loaded_modules(nodes, modules)
    derived = {(None, "__file__")}
    exact_roots: set[tuple[ast.AST | None, str]] = set()
    for local_name, real_name in imported_names.items():
        if ROOT_NAME_PATTERN.search(real_name):
            derived.add((None, local_name))
            exact_roots.add((None, local_name))
    return TestSource(
        tree=tree,
        nodes=nodes,
        depth=len(Path(relative).parts),
        scopes=scopes,
        functions=functions,
        local_names=_collect_local_names(nodes, scopes, functions),
        modules=modules,
        imported_names=imported_names,
        cited_scripts=_collect_cited_scripts(nodes, catalog),
        derived=derived,
        exact_roots=exact_roots,
        module_values=_collect_module_values(tree),
        descendants={},
        assigned_values=_collect_assigned_values(nodes, scopes),
        owner_class=owner_class,
        class_attributes=class_attributes,
        class_attribute_checks=set(),
    )


def _foreign_root(expression: ast.AST, source: TestSource) -> bool:
    """Check whether an expression accesses a root imported from motor code.

    Before: Receive an AST expression and collected test-source facts.
    During: Match root-like attributes on known imported module bindings.
    After: Return whether the expression denotes a foreign root.
    """
    return (
        isinstance(expression, ast.Attribute)
        and ROOT_NAME_PATTERN.search(expression.attr) is not None
        and isinstance(expression.value, ast.Name)
        and expression.value.id in source.modules
    )


def _is_known_name(
    roots: set[tuple[ast.AST | None, str]],
    name: str,
    scope: ast.AST | None,
    source: TestSource,
) -> bool:
    """Check whether a name is known in its current or module scope.

    Before: Receive a root set, name, scope, and collected source facts.
    During: Account for local shadowing when checking module-scope roots.
    After: Return whether the scoped name belongs to the root set.
    """
    return (scope, name) in roots or (
        (None, name) in roots and name not in source.local_names.get(scope, ())
    )


def _class_attribute_is_derived(
    expression: ast.AST, scope: ast.AST | None, source: TestSource
) -> bool:
    """Resolve class attributes to derived roots with cycle protection.

    Before: Receive an attribute expression, its scope, and source facts.
    During: Resolve assigned class values while guarding recursive attributes.
    After: Return whether a class attribute derives from a repository root.
    """
    values = _class_attribute_values(expression, scope, source)
    class_node = (
        source.owner_class.get(scope)
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
        else None
    )
    if not values or class_node is None or not isinstance(expression, ast.Attribute):
        return False
    key = (class_node, expression.attr)
    if key in source.class_attribute_checks:
        return False
    source.class_attribute_checks.add(key)
    try:
        return any(
            _is_derived(value, assignment_scope, source)
            for value, assignment_scope in values
        )
    finally:
        source.class_attribute_checks.remove(key)


def _class_attribute_is_exact_root(
    expression: ast.AST, scope: ast.AST | None, source: TestSource
) -> bool:
    """Resolve class attributes to exact roots with cycle protection.

    Before: Receive an attribute expression, its scope, and source facts.
    During: Resolve class assignments through the exact-root predicate safely.
    After: Return whether the class attribute is an exact root.
    """
    values = _class_attribute_values(expression, scope, source)
    class_node = (
        source.owner_class.get(scope)
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
        else None
    )
    if not values or class_node is None or not isinstance(expression, ast.Attribute):
        return False
    key = (class_node, expression.attr)
    if key in source.class_attribute_checks:
        return False
    source.class_attribute_checks.add(key)
    try:
        return any(
            _is_exact_root(value, assignment_scope, source)
            for value, assignment_scope in values
        )
    finally:
        source.class_attribute_checks.remove(key)


def _is_derived(expression: ast.AST, scope: ast.AST | None, source: TestSource) -> bool:
    """Check whether an expression derives from a repository location.

    Before: Receive an expression, its scope, and collected source facts.
    During: Walk descendants for file, foreign-root, working-directory, or known names.
    After: Return whether any descendant is repository-derived.
    """
    return any(
        (isinstance(node, ast.Attribute) and node.attr == "__file__")
        or _foreign_root(node, source)
        or _class_attribute_is_derived(node, scope, source)
        or (isinstance(node, ast.Call) and _is_working_directory(node))
        or (
            isinstance(node, ast.Name)
            and _is_known_name(source.derived, node.id, scope, source)
        )
        for node in _descendants(expression, source)
    )


def _is_exact_root(
    expression: ast.AST, scope: ast.AST | None, source: TestSource
) -> bool:
    """Check whether an expression denotes an exact repository root.

    Before: Receive an expression, its scope, and collected source facts.
    During: Resolve names, foreign roots, root constructors, wrappers, and ancestry.
    After: Return whether the expression is an exact repository root.
    """
    if isinstance(expression, ast.Name):
        return _is_known_name(source.exact_roots, expression.id, scope, source)
    if _foreign_root(expression, source):
        return True
    if _class_attribute_is_exact_root(expression, scope, source):
        return True
    if isinstance(expression, ast.Call):
        function_name = ast.unparse(expression.func)
        if _is_working_directory(expression):
            return True
        if (
            function_name in ("str", "Path", "os.fspath")
            and len(expression.args) == 1
            and _is_exact_root(expression.args[0], scope, source)
        ):
            return True
        if (
            isinstance(expression.func, ast.Attribute)
            and expression.func.attr in ("resolve", "as_posix", "absolute")
            and _is_exact_root(expression.func.value, scope, source)
        ):
            return True
        if (
            isinstance(expression.func, ast.Name)
            and (
                None,
                expression.func.id + "()",
            )
            in source.exact_roots
        ):
            return True
    return _ascends_to_root(expression, source.depth)


def _contains_root(
    expression: ast.AST, scope: ast.AST | None, source: TestSource
) -> bool:
    """Check whether a compound expression contains an exact root.

    Before: Receive an expression, its scope, and collected source facts.
    During: Recurse through list, tuple, and starred elements.
    After: Return whether the expression or one nested element is a root.
    """
    return (
        _is_exact_root(expression, scope, source)
        or (
            isinstance(expression, (ast.List, ast.Tuple))
            and any(
                _contains_root(element, scope, source) for element in expression.elts
            )
        )
        or (
            isinstance(expression, ast.Starred)
            and _contains_root(expression.value, scope, source)
        )
    )


def _propagate_assignments(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate repository roots through assignments and walrus targets.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Add assigned names whose values are recognized by the checker.
    After: Mutate the root set with assignment-derived names.
    """
    for node in nodes:
        scope = source.scopes.get(node)
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            if checker(node.value, scope, source):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    values = (
                        _descendants(target, source)
                        if roots is source.derived
                        else (target,)
                    )
                    for child in values:
                        if isinstance(child, ast.Name):
                            roots.add((scope, child.id))
        elif isinstance(node, ast.NamedExpr) and checker(node.value, scope, source):
            for child in _descendants(node.target, source):
                if isinstance(child, ast.Name):
                    roots.add((scope, child.id))


def _propagate_with(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate derived roots through with-statement bindings.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Inspect derived context expressions and optional target bindings.
    After: Mutate the root set with names bound by matching with statements.
    """
    if roots is not source.derived:
        return
    for node in nodes:
        if not isinstance(node, ast.With):
            continue
        scope = source.scopes.get(node)
        for item in node.items:
            if (
                checker(item.context_expr, scope, source)
                and item.optional_vars is not None
            ):
                for child in _descendants(item.optional_vars, source):
                    if isinstance(child, ast.Name):
                        roots.add((scope, child.id))


def _propagate_loops(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate derived roots through for loops and comprehensions.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Match derived iterables and bind names from their targets.
    After: Mutate the root set with loop target names.
    """
    if roots is not source.derived:
        return
    for node in nodes:
        if not isinstance(node, (ast.For, ast.comprehension)):
            continue
        scope = source.scopes.get(node)
        if checker(node.iter, scope, source):
            roots.update(
                (scope, child.id)
                for child in _descendants(node.target, source)
                if isinstance(child, ast.Name)
            )


def _propagate_returns(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate roots returned by functions to their callable names.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Check return expressions inside known function scopes.
    After: Mutate the root set with callable names whose return is derived.
    """
    for node in nodes:
        scope = source.scopes.get(node)
        if (
            isinstance(node, ast.Return)
            and node.value is not None
            and scope is not None
            and checker(node.value, scope, source)
        ):
            roots.add(
                (None, scope.name + ("()" if roots is source.exact_roots else ""))
            )


def _propagate_defaults(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate roots from function default arguments to parameters.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Check positional and keyword-only default expressions.
    After: Mutate the root set with parameters receiving derived defaults.
    """
    for node in nodes:
        if not isinstance(node, FUNCTION_NODES):
            continue
        positional = node.args.posonlyargs + node.args.args
        defaults = [
            *zip(
                positional[len(positional) - len(node.args.defaults) :],
                node.args.defaults,
                strict=False,
            ),
            *zip(node.args.kwonlyargs, node.args.kw_defaults, strict=False),
        ]
        for parameter, value in defaults:
            if value is not None and checker(value, None, source):
                roots.add((node, parameter.arg))


def _propagate_call_arguments(
    nodes: list[ast.AST],
    source: TestSource,
    roots: set[tuple[ast.AST | None, str]],
    checker: Checker,
) -> None:
    """Propagate roots from calls into matching local function parameters.

    Before: Receive AST nodes, source facts, a root set, and its checker.
    During: Match positional and named arguments to local function definitions.
    After: Mutate the root set with parameters receiving derived arguments.
    """
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        scope = source.scopes.get(node)
        for function in _called_functions(node, scope, source):
            positional_parameters = function.args.posonlyargs + function.args.args
            is_staticmethod = any(
                (isinstance(decorator, ast.Name) and decorator.id == "staticmethod")
                or (
                    isinstance(decorator, ast.Attribute)
                    and decorator.attr == "staticmethod"
                )
                for decorator in function.decorator_list
            )
            if (
                isinstance(node.func, ast.Attribute)
                and positional_parameters
                and not is_staticmethod
            ):
                positional_parameters = positional_parameters[1:]
            arguments = [
                *zip(
                    [argument.arg for argument in positional_parameters],
                    node.args,
                    strict=False,
                ),
                *(
                    (keyword.arg, keyword.value)
                    for keyword in node.keywords
                    if keyword.arg
                ),
            ]
            for parameter, value in arguments:
                if checker(value, scope, source):
                    roots.add((function, parameter))


def _propagate_until_stable(source: TestSource) -> None:
    """Propagate derived and exact roots until no new fact appears.

    Before: Receive a loaded test source with initial root facts.
    During: Run each node-kind propagation pass for both root categories.
    After: Leave source root sets at their fixed point.
    """
    propagators = (
        _propagate_assignments,
        _propagate_with,
        _propagate_loops,
        _propagate_returns,
        _propagate_defaults,
        _propagate_call_arguments,
    )
    while True:
        size = len(source.derived) + len(source.exact_roots)
        for roots, checker in (
            (source.derived, _is_derived),
            (source.exact_roots, _is_exact_root),
        ):
            for propagator in propagators:
                propagator(source.nodes, source, roots, checker)
        if len(source.derived) + len(source.exact_roots) == size:
            return


def _add_pytestmark_usage(
    usage: dict[str, set[str]], source: TestSource, fixture_names: set[str]
) -> None:
    """Add module pytestmark fixture dependencies.

    Before: Receive the usage graph, source facts, and fixture names.
    During: Inspect pytestmark assignments for literal fixture references.
    After: Mutate usage for all test functions affected by those fixtures.
    """
    for statement in source.tree.body:
        if isinstance(statement, ast.Assign):
            targets = {
                target.id
                for target in statement.targets
                if isinstance(target, ast.Name)
            }
            if "pytestmark" in targets:
                for node in ast.walk(statement.value):
                    if isinstance(node, ast.Constant) and node.value in fixture_names:
                        for name in source.functions:
                            if name.startswith("test_"):
                                usage[name].add(node.value)


def _add_module_implicit_usage(
    usage: dict[str, set[str]], source: TestSource, fixture_names: set[str]
) -> None:
    """Add module setup and autouse fixture dependencies.

    Before: Receive the usage graph, source facts, and fixture names.
    During: Inspect setup functions and module-level autouse fixtures.
    After: Mutate usage for every affected test function.
    """
    for statement in source.tree.body:
        if isinstance(statement, FUNCTION_NODES) and statement.name in {
            "setup_module",
            "setup_function",
        }:
            for name in source.functions:
                if name.startswith("test_"):
                    usage[name].add(statement.name)
        if (
            isinstance(statement, FUNCTION_NODES)
            and statement.name in fixture_names
            and _is_autouse_fixture(statement)
        ):
            for test_name in source.functions:
                if test_name.startswith("test_"):
                    usage[test_name].add(statement.name)


def _add_global_fixture_usage(
    usage: dict[str, set[str]], source: TestSource, fixture_names: set[str]
) -> None:
    """Add module-level fixture decorator and implicit dependencies.

    Before: Receive the usage graph, source facts, and fixture names.
    During: Collect fixture decorators and pytestmark relationships.
    After: Mutate usage and fixture_names with module-level dependencies.
    """
    for name, functions in source.functions.items():
        for function in functions:
            if _is_fixture(function):
                fixture_names.add(name)
            usage[name].update(_used_fixture_names(function.decorator_list))
    _add_pytestmark_usage(usage, source, fixture_names)


def _add_class_fixture_usage(usage: dict[str, set[str]], source: TestSource) -> None:
    """Add class-level fixture, setup, and autouse usage.

    Before: Receive the usage graph and loaded source facts.
    During: Scan class decorators and methods for implicit test dependencies.
    After: Mutate usage with class-level dependencies.
    """
    for statement in source.tree.body:
        if not isinstance(statement, ast.ClassDef):
            continue
        methods = {
            method.name: method
            for method in statement.body
            if isinstance(method, FUNCTION_NODES)
        }
        class_fixtures = _used_fixture_names(statement.decorator_list)
        class_fixtures.update(
            fixture_name
            for member in statement.body
            if isinstance(member, ast.Assign)
            for target in member.targets
            if isinstance(target, ast.Name) and target.id == "pytestmark"
            for fixture_name in _used_fixture_names([member.value])
        )
        for name in methods:
            if name.startswith("test_"):
                usage[name].update(class_fixtures | (set(methods) & SETUP_NAMES))
        for name, method in methods.items():
            if _is_autouse_fixture(method):
                for test_name in methods:
                    if test_name.startswith("test_"):
                        usage[test_name].add(name)


def _add_fixture_usage(
    usage: dict[str, set[str]], source: TestSource, fixture_names: set[str]
) -> set[str]:
    """Add fixture, pytestmark, autouse, and setup dependencies.

    Before: Receive the usage graph, source facts, and fixture function names.
    During: Add decorator, module-mark, setup, and autouse relationships.
    After: Mutate usage so closures include all implicit fixture dependencies.
    """
    _add_global_fixture_usage(usage, source, fixture_names)
    temporary_names = _transitive_closure(TEMPORARY_FIXTURES, usage)
    _add_module_implicit_usage(usage, source, fixture_names)
    _add_class_fixture_usage(usage, source)
    return temporary_names


def _build_usage(
    source: TestSource,
) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Build the name dependency graph for a test source.

    Before: Receive a loaded test source.
    During: Combine module/function names with implicit fixture dependencies.
    After: Return the usage graph and discovered fixture names.
    """
    usage = {
        name: set().union(*map(_ast_names, statements))
        for name, statements in source.module_values.items()
    }
    for name, functions in source.functions.items():
        usage[name] = set().union(
            *(
                _ast_names(function)
                | {
                    argument.arg
                    for argument in function.args.args + function.args.kwonlyargs
                }
                for function in functions
            )
        )
    fixture_names: set[str] = set()
    temporary_names = _add_fixture_usage(usage, source, fixture_names)
    return usage, fixture_names, temporary_names


def _call_sites(call: ast.Call, scope: ast.AST | None, source: TestSource) -> set[str]:
    """Find test names or module variables containing a call.

    Before: Receive a call, its containing scope, and source facts.
    During: Resolve function scope or module assignment statements.
    After: Return names whose behavior is affected by the call.
    """
    if scope is not None:
        return {scope.name}
    return {
        name
        for name, statements in source.module_values.items()
        if any(
            statement.lineno <= call.lineno <= statement.end_lineno
            for statement in statements
        )
    }


def _mark_tree_copy(
    call: ast.Call, scope: ast.AST | None, source: TestSource, marks: Marks
) -> None:
    """Mark calls that copy repository files or trees.

    Before: Receive a call, scope, source facts, and mutable marks.
    During: Match shutil copy functions whose source is repository-derived.
    After: Add affected names to tree_copies or file_copies.
    """
    function = call.func
    name = (
        function.attr
        if isinstance(function, ast.Attribute)
        else getattr(function, "id", "")
    )
    text = ast.unparse(function)
    if (
        name in COPY_FUNCTIONS
        and text.startswith("shutil.")
        and call.args
        and _is_derived(call.args[0], scope, source)
    ):
        target = marks.tree_copies if name == "copytree" else marks.file_copies
        target.update(_call_sites(call, scope, source))


def _mark_tree_walk(
    call: ast.Call, scope: ast.AST | None, source: TestSource, marks: Marks
) -> None:
    """Mark calls that enumerate repository data.

    Before: Receive a call, scope, source facts, and mutable marks.
    During: Match walking methods, glob helpers, local walkers, and git commands.
    After: Add affected names to marks.walks when they inspect a derived root.
    """
    function = call.func
    name = (
        function.attr
        if isinstance(function, ast.Attribute)
        else getattr(function, "id", "")
    )
    text = ast.unparse(function)
    sites = _call_sites(call, scope, source)
    if (
        name in WALK_METHODS
        and isinstance(function, ast.Attribute)
        and text != "ast.walk"
        and not _is_glob_module_call(call)
    ):
        expression = (
            call.args[0]
            if name in ("walk", "scandir") and call.args
            else next(
                (
                    keyword.value
                    for keyword in call.keywords
                    if keyword.arg in {"top", "path"}
                ),
                function.value,
            )
        )
        if _is_derived(expression, scope, source):
            marks.walks.update(sites)
    elif (
        (
            _is_glob_module_call(call)
            and call.args
            and _is_derived(call.args[0], scope, source)
        )
        or (
            name in LOCAL_WALKERS
            and call.args
            and _is_derived(call.args[0], scope, source)
        )
        or _is_git_walk_call(call, scope, source)
    ):
        marks.walks.update(sites)


def _is_git_walk_call(
    call: ast.Call, scope: ast.AST | None, source: TestSource
) -> bool:
    """Check whether a call inspects a derived root through a Git command.

    Before: Receive a call and its source-analysis context.
    During: Resolve command-list names and inspect Git literals and root values.
    After: Return whether the call is a repository walk through Git.
    """
    arguments = [
        value
        for argument in call.args
        for value in _expression_values(argument, scope, source)
    ]
    has_git_command = any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in GIT_COMMANDS
        for argument in arguments
        for node in ast.walk(argument)
    )
    has_derived_argument = any(
        _is_derived(argument, scope, source)
        for original in [*call.args, *(keyword.value for keyword in call.keywords)]
        for argument in _expression_values(original, scope, source)
    )
    return has_git_command and has_derived_argument


def _mark_subprocess_control(
    call: ast.Call,
    scope: ast.AST | None,
    source: TestSource,
    catalog: Catalog,
    marks: Marks,
) -> None:
    """Mark subprocess controls that receive a root or root cwd.

    Before: Receive a subprocess call and analysis context.
    During: Find referenced control scripts and inspect root arguments/cwd.
    After: Add affected names to controls or controls_by_cwd.
    """
    function = call.func
    if not ast.unparse(function).startswith("subprocess."):
        return
    scopes = [scope or source.tree]
    scopes.extend(
        statement
        for name in _ast_names(scopes[0]) & source.module_values.keys()
        for statement in source.module_values[name]
    )
    scripts = {
        Path(node.value).stem
        for tree in scopes
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.endswith(".py")
        and "\n" not in node.value
    }
    if not any(
        _is_control_module(script) and _resolve_traversal_functions(script, catalog)
        for script in scripts
    ):
        return
    sites = _call_sites(call, scope, source)
    if any(
        _contains_root(value, scope, source)
        for argument in call.args
        for value in _expression_values(argument, scope, source)
    ):
        marks.controls.update(sites)
    elif any(
        keyword.arg == "cwd" and _is_exact_root(keyword.value, scope, source)
        for keyword in call.keywords
    ):
        marks.controls_by_cwd.update(sites)


def _mark_imported_control(
    call: ast.Call,
    scope: ast.AST | None,
    source: TestSource,
    catalog: Catalog,
    marks: Marks,
) -> None:
    """Mark imported control calls that receive a root or root cwd.

    Before: Receive a call and analysis context.
    During: Resolve imported control names and inspect arguments and cwd.
    After: Add affected names to controls or controls_by_cwd.
    """
    function = call.func
    base = function
    while isinstance(base, ast.Attribute):
        base = base.value
    if not isinstance(base, ast.Name) or base.id not in source.modules:
        return
    name = (
        source.imported_names.get(base.id, getattr(function, "id", ""))
        if isinstance(function, ast.Name)
        else function.attr
    )
    module = source.modules[base.id]
    candidates = (
        _resolve_traversal_functions(module, catalog)
        if _is_control_module(module)
        or (module and _is_control_module(name.lstrip("_")))
        else set().union(
            *(
                _resolve_traversal_functions(script, catalog)
                for script in filter(_is_control_module, source.cited_scripts)
            ),
            set(),
        )
        if module is None
        else set()
    )
    if name not in candidates:
        return
    sites = _call_sites(call, scope, source)
    if any(
        _contains_root(argument, scope, source)
        for original in [*call.args, *(keyword.value for keyword in call.keywords)]
        for argument in _expression_values(original, scope, source)
    ):
        marks.controls.update(sites)
    elif (
        (name == "main" or isinstance(function, ast.Name))
        and not call.args
        and not call.keywords
    ):
        marks.controls_by_cwd.update(sites)


def _collect_marks(source: TestSource, catalog: Catalog) -> Marks:
    """Collect all repository-related marks from calls in a test source.

    Before: Receive a loaded test source and motor catalog.
    During: Ask one marker about copies, walks, subprocesses, and imports.
    After: Return categorized marks for final test selection.
    """
    marks = Marks(set(), set(), set(), set(), set())
    for node in source.nodes:
        if not isinstance(node, ast.Call):
            continue
        scope = source.scopes.get(node)
        _mark_tree_copy(node, scope, source, marks)
        _mark_tree_walk(node, scope, source, marks)
        _mark_subprocess_control(node, scope, source, catalog, marks)
        _mark_imported_control(node, scope, source, catalog, marks)
    return marks


def _select_marked_tests(
    marks: Marks,
    usage: dict[str, set[str]],
    temporary_names: set[str],
    functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> set[str]:
    """Apply dependency closures and exclusions to marked test names.

    Before: Receive categorized marks, usage dependencies, temporary names, and functions.
    During: Exclude copied helpers and retain closures of all relevant marks.
    After: Return selected test function names after dependency and exclusion rules.
    """
    excluded = _transitive_closure(
        marks.tree_copies
        | {
            name
            for name in marks.file_copies & marks.walks
            if not name.startswith("test")
        },
        usage,
    )
    selected = set().union(
        _transitive_closure(marks.walks, usage),
        _transitive_closure(marks.controls, usage),
        # A cwd control in a temporary test is redirected away from the real root.
        _transitive_closure(marks.controls_by_cwd, usage) - temporary_names,
    )
    return {
        name
        for name in selected
        if name.startswith("test") and name in functions and name not in excluded
    }


def _analyze_test_source(source: bytes, relative: str, catalog: Catalog) -> set[str]:
    """Analyze one test source and return selected function names.

    Before: Receive source bytes, its relative path, and the motor catalog.
    During: Load source facts, propagate roots, build usage, and collect marks.
    After: Return selected test function names for id generation.
    """
    loaded_source = _load_test_source(source, relative, catalog)
    _propagate_until_stable(loaded_source)
    usage, _, temporary_names = _build_usage(loaded_source)
    marks = _collect_marks(loaded_source, catalog)
    return _select_marked_tests(marks, usage, temporary_names, loaded_source.functions)


def _load_motor_catalog(project_root: Path) -> Catalog:
    """Load tracked motor Python files into a catalog.

    Before: Receive the destination project root.
    During: Run git ls-files for the motor directories and index Python paths.
    After: Return a catalog, or raise RuntimeError when git cannot list files.
    """
    git_executable = shutil.which("git")
    if git_executable is None:
        raise RuntimeError("git executable is not available")
    try:
        result = subprocess.run(  # noqa: S603
            [
                git_executable,
                "-C",
                str(project_root),
                "ls-files",
                "-z",
                "--",
                "scripts",
                "bus",
                ".agent",
                "agent_system",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise RuntimeError(
            f"cannot list motor files with git: {detail.strip()}"
        ) from exc
    catalog = Catalog()
    for relative_path in sorted(
        path_text
        for path_text in result.stdout.split("\0")
        if path_text.endswith(".py")
    ):
        catalog.sources.setdefault(Path(relative_path).stem, []).append(
            project_root / relative_path
        )
    return catalog


def _class_test_enabled(
    node: ast.ClassDef,
    classes: dict[str, ast.ClassDef],
    seen: frozenset[str] = frozenset(),
) -> bool:
    """Resolve inherited pytest ``__test__`` values in nearest-first order.

    Before: Receive a class and same-file class index.
    During: Use the class value when present, otherwise follow its bases.
    After: Return whether pytest should collect the class.
    """
    if node.name in seen:
        return True
    next_seen = seen | {node.name}
    for statement in node.body:
        targets: list[ast.AST] = []
        value: ast.AST | None = None
        if isinstance(statement, ast.Assign):
            targets = statement.targets
            value = statement.value
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
            value = statement.value
        if value is not None and any(
            isinstance(target, ast.Name) and target.id == "__test__"
            for target in targets
        ):
            if isinstance(value, ast.Constant) and isinstance(value.value, bool):
                return value.value
            return True
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id in classes:
            return _class_test_enabled(classes[base.id], classes, next_seen)
    return True


def _class_has_init(
    node: ast.ClassDef,
    classes: dict[str, ast.ClassDef],
    seen: frozenset[str] = frozenset(),
) -> bool:
    """Check for an own or same-file inherited constructor without cycles.

    Before: Receive a class and same-file class index.
    During: Search the class body and recursively inspect named bases.
    After: Return whether pytest would reject the class for an ``__init__``.
    """
    if node.name in seen:
        return False
    next_seen = seen | {node.name}
    if any(
        isinstance(item, FUNCTION_NODES) and item.name == "__init__"
        for item in node.body
    ):
        return True
    return any(
        isinstance(base, ast.Name)
        and base.id in classes
        and _class_has_init(classes[base.id], classes, next_seen)
        for base in node.bases
    )


def _pytest_classes(tree: ast.Module) -> dict[str, ast.ClassDef]:
    """Collect top-level classes pytest can collect as test classes.

    Before: Receive a parsed test module.
    During: Exclude classes with constructors and retain Test*/TestCase classes.
    After: Return collectible classes by name.
    """
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    return {
        node.name: node
        for node in classes.values()
        if (_is_unittest_class(node, classes) or not _class_has_init(node, classes))
        and _class_test_enabled(node, classes)
        and (node.name.startswith("Test") or _is_unittest_class(node, classes))
    }


def _contains_selected_function(node: ast.AST, selected: set[str]) -> bool:
    """Check whether an AST subtree contains a selected function.

    Before: Receive an AST subtree and selected function names.
    During: Walk descendants and compare function definitions by name.
    After: Return whether the subtree contains a selected function.
    """
    return any(
        isinstance(child, FUNCTION_NODES) and child.name in selected
        for child in ast.walk(node)
    )


def _inherits_from(
    class_node: ast.ClassDef,
    base_name: str,
    classes: dict[str, ast.ClassDef],
    seen: frozenset[str] = frozenset(),
) -> bool:
    """Check whether a same-file class inherits from a named base.

    Before: Receive a class, target base name, class index, and visited names.
    During: Follow direct same-file bases recursively without cycles.
    After: Return whether the target base occurs in the inheritance chain.
    """
    if class_node.name in seen:
        return False
    next_seen = seen | {class_node.name}
    return any(
        isinstance(base, ast.Name)
        and (
            base.id == base_name
            or (
                base.id in classes
                and _inherits_from(classes[base.id], base_name, classes, next_seen)
            )
        )
        for base in class_node.bases
    )


def _class_test_members(
    class_node: ast.ClassDef, classes: dict[str, ast.ClassDef]
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return a class's own and inherited method definitions without duplicates.

    Before: Receive a same-file class and class index.
    During: Follow base classes while letting subclass methods override names.
    After: Return method definitions visible on the class in pytest order.
    """
    members: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    seen_names: set[str] = set()
    seen_classes: set[str] = set()
    pending = [class_node]
    while pending:
        current = pending.pop(0)
        if current.name in seen_classes:
            continue
        seen_classes.add(current.name)
        for member in current.body:
            if isinstance(member, FUNCTION_NODES) and member.name not in seen_names:
                members.append(member)
                seen_names.add(member.name)
        pending.extend(
            classes[base.id]
            for base in current.bases
            if isinstance(base, ast.Name) and base.id in classes
        )
    return members


def _has_unsafe_test_location(
    tree: ast.Module,
    classes: dict[str, ast.ClassDef],
    collected: set[str],
    selected: set[str],
) -> bool:
    """Identify selected tests whose source id cannot be safely narrowed.

    Before: Receive a test tree, all classes, collectible classes, and selected names.
    During: Check inherited, block-contained, and nested selected functions.
    After: Return whether the whole file must be returned instead of individual ids.
    """
    inherited = any(
        name not in collected
        and _contains_selected_function(cls, selected)
        and any(
            _inherits_from(child, name, classes)
            for child in classes.values()
            if child.name in collected
        )
        for name, cls in classes.items()
    )
    in_block = any(
        isinstance(node, BLOCK_NODE_TYPES)
        and _contains_selected_function(node, selected)
        for node in tree.body
    )
    nested = any(
        isinstance(node, ast.ClassDef)
        and node.name in collected
        and any(
            isinstance(child, ast.ClassDef)
            and _contains_selected_function(child, selected)
            for child in node.body
        )
        for node in tree.body
    )
    return inherited or in_block or nested


def _test_file_ids(relative: str, tree: ast.Module, selected: set[str]) -> list[str]:
    """Convert selected test functions in one tree to safe pytest ids.

    Before: Receive a relative test path, parsed tree, and selected function names.
    During: Apply pytest collection rules and reject unsafe nested locations.
    After: Return individual ids or the whole file path when narrowing is unsafe.
    """
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    collected = set(_pytest_classes(tree))
    if _has_unsafe_test_location(tree, classes, collected, selected):
        return [relative]
    ids: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            members = [("", node, None)]
        elif isinstance(node, ast.ClassDef):
            members = [
                (f"{node.name}::", member, node)
                for member in _class_test_members(node, classes)
            ]
        else:
            members = []
        for prefix, function, owner in members:
            valid_name = function.name.startswith("test_") or (
                owner is not None
                and _is_unittest_class(owner, classes)
                and function.name.startswith("test")
            )
            if (
                function.name in selected
                and not _is_fixture(function)
                and valid_name
                and (owner is None or owner.name in collected)
            ):
                if any(
                    isinstance(child, ast.ClassDef)
                    and child is not node
                    and _contains_selected_function(child, selected)
                    for child in ast.walk(node)
                ):
                    return [relative]
                ids.append(f"{relative}::{prefix}{function.name}")
    return ids


def find_repo_walking_tests(project_root: Path, test_files: Sequence[str]) -> list[str]:
    """Find repository-walking pytest ids in candidate test files.

    Before: Receive a project root and relative candidate test paths.
    During: Load the motor catalog, analyze valid files, and apply collection rules.
    After: Return sorted unique pytest ids, or file paths for unsafe locations.
    """
    catalog = _load_motor_catalog(project_root)
    result: list[str] = []
    for relative in test_files:
        if {"evals", "fixtures"} & set(relative.split("/")):
            continue
        try:
            source = (project_root / relative).read_bytes()
            tree = ast.parse(source)
        except (OSError, SyntaxError, UnicodeError):
            result.append(relative)
            continue
        selected = _analyze_test_source(source, relative, catalog)
        result.extend(_test_file_ids(relative, tree, selected))
    return sorted(set(result))
