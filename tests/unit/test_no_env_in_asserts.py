"""WOT-2026-265d: a failing test must not write the whole environment.

pytest prints the ``repr`` of every operand of a failing ``assert``. When an operand is
``os.environ``, or a copy of it, the API keys of the machine end up in the log.

Safe forms: compute first and assert on the result (``present = "X" in os.environ`` and
``assert not present``), or index one variable (``env["X"]``). Messages carry names,
never the mapping.

Names are followed function by function: one assigned in the module or in an enclosing
function counts inside; the same name in another function does not.

Not seen by the rule: a parameter or a fixture that receives the environment, a copy
unpacked from a tuple, a container that holds the mapping, and a copy returned by a
function, also when the call is an argument inside the ``assert``. Two real cases, fixed
by hand: ``assert _import_value(path, _clean_env(env)) == "True"`` and
``assert _run(payload, env=_real_env(flight)).returncode == 2``. Call first, then assert.
"""

from __future__ import annotations

import ast
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest


TESTS_ROOT = Path(__file__).resolve().parents[1]
_SKIPPED_DIRS = {"sandbox", "fixtures"}
_MAP_ATTRIBUTES = {"environ", "env"}
_MAP_KEYS = {"env", "environ", "child_env"}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _is_map(node: ast.AST, names: set[str]) -> bool:
    """Say whether an expression is an environment mapping.

    Before: ``names`` are the variables known to hold one. During: looks at the shape
    only. After: true for ``x.environ``, ``x.env``, ``environ``, ``y["env"]`` and names.
    """
    if isinstance(node, ast.Attribute):
        return node.attr in _MAP_ATTRIBUTES
    if isinstance(node, ast.Name):
        return node.id == "environ" or node.id in names
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value in _MAP_KEYS
    return False


def _yields_map(value: ast.AST | None, names: set[str]) -> bool:
    """Say whether assigning ``value`` leaves a mapping in the target.

    Before: ``value`` is the right side of an assignment. During: accepts the mapping
    itself, ``m.copy()``, ``dict(m)``, ``{**m}`` and ``x.get("env")``. After: a boolean.
    """
    if value is None:
        return False
    if _is_map(value, names):
        return True
    if isinstance(value, ast.Dict):
        pairs = zip(value.keys, value.values, strict=True)
        return any(key is None and _is_map(item, names) for key, item in pairs)
    if not isinstance(value, ast.Call):
        return False
    function = value.func
    if isinstance(function, ast.Name) and function.id == "dict":
        return any(_is_map(item, names) for item in value.args)
    if isinstance(function, ast.Attribute) and function.attr == "copy":
        return _is_map(function.value, names)
    if isinstance(function, ast.Attribute) and function.attr == "get" and value.args:
        key = value.args[0]
        return isinstance(key, ast.Constant) and key.value in _MAP_KEYS
    return False


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Walk a scope without entering the functions it contains.

    Before: ``scope`` is a module or a function. During: yields each inner function but
    not its body. After: every node of the scope has been yielded once.
    """
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            pending.extend(ast.iter_child_nodes(node))


def _assignments(nodes: list[ast.AST]) -> Iterator[tuple[str, ast.AST | None]]:
    """Yield each ``name = value`` of a scope, annotated and ``:=`` ones included.

    Before: ``nodes`` belong to one scope. During: keeps plain names only.
    After: every pair has been yielded.
    """
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                yield target.id, node.value


def _scope_names(scope: ast.AST, nodes: list[ast.AST], inherited: set[str]) -> set[str]:
    """Return the names that hold a mapping inside one scope.

    Before: ``inherited`` comes from the enclosing scopes. During: a parameter or a name
    assigned here hides the outer one; then follows assignments until nothing changes.
    After: the same name in another function does not count.
    """
    bound = {
        node.id
        for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    if isinstance(scope, _FUNCTIONS):
        bound |= {
            node.arg for node in ast.walk(scope.args) if isinstance(node, ast.arg)
        }
    names = inherited - bound
    pairs = list(_assignments(nodes))
    while True:
        found = {name for name, value in pairs if _yields_map(value, names)}
        if found <= names:
            return names
        names |= found


def _printed(node: ast.AST) -> list[ast.AST]:
    """Return the expressions a statement would write when a test fails.

    Before: any node. During: knows ``assert``, ``fail``, ``print`` and ``raise``.
    After: condition, message and arguments, also the ones given by name.
    """
    if isinstance(node, ast.Assert):
        return [node.test] if node.msg is None else [node.test, node.msg]
    call = None
    if isinstance(node, ast.Raise):
        call = node.exc
    elif isinstance(node, ast.Call):
        function = node.func
        name = getattr(function, "attr", None) or getattr(function, "id", None)
        call = node if name in {"fail", "print"} else None
    if not isinstance(call, ast.Call):
        return []
    return [*call.args, *(keyword.value for keyword in call.keywords)]


def _exposes_map(expression: ast.AST, names: set[str]) -> bool:
    """Say whether a printed expression mentions a mapping in an unsafe place.

    Before: ``expression`` would be written on failure. During: forgives the base of an
    index and ``mapping is not None``, which holds ``None`` when it fails.
    After: true if any other mention remains.
    """
    safe = set()
    for node in ast.walk(expression):
        if isinstance(node, ast.Subscript):
            safe.add(id(node.value))
        elif isinstance(node, ast.Compare) and len(node.ops) == 1:
            other = node.comparators[0]
            is_none = isinstance(other, ast.Constant) and other.value is None
            if isinstance(node.ops[0], ast.IsNot) and is_none:
                safe.add(id(node.left))
    return any(
        _is_map(node, names) and id(node) not in safe for node in ast.walk(expression)
    )


def _scan(scope: ast.AST, inherited: set[str]) -> Iterator[int]:
    """Yield the line of every unsafe expression of a scope and of its functions.

    Before: ``inherited`` are the mapping names of the enclosing scopes. During: applies
    the rule and goes down into each function. After: lines may come repeated.
    """
    nodes = list(_own_nodes(scope))
    names = _scope_names(scope, nodes, inherited)
    for node in nodes:
        for expression in _printed(node):
            if _exposes_map(expression, names):
                yield expression.lineno
        if isinstance(node, _FUNCTIONS):
            yield from _scan(node, names)


def _sites(source: str) -> list[int]:
    """Return the unsafe lines of a source, in order and without repeats.

    Before: ``source`` is Python text. During: parses it, never runs it.
    After: an empty list means the rule holds.
    """
    return sorted(set(_scan(ast.parse(source), set())))


def _tree_sites(root: Path) -> list[str]:
    """Return ``path:line`` of every unsafe expression under a tests folder.

    Before: ``root`` holds Python files. During: skips sandbox and fixtures before
    entering them, and only reads code. After: paths are relative; no value of the
    environment is read.
    """

    def raise_walk_error(error: OSError) -> None:
        """Propagate an error reported while walking a directory.

        Before: ``os.walk`` has encountered an unreadable directory. During: raises
        the original error. After: the caller cannot mistake the walk for success.
        """
        raise error

    paths = []
    for folder, dirnames, filenames in os.walk(root, onerror=raise_walk_error):
        dirnames[:] = sorted(
            dirname for dirname in dirnames if dirname not in _SKIPPED_DIRS
        )
        paths.extend(
            Path(folder) / filename
            for filename in sorted(filenames)
            if filename.endswith(".py")
        )
    found = []
    for path in sorted(paths):
        relative = path.relative_to(root)
        source = path.read_text(encoding="utf-8-sig")
        found += [f"{relative.as_posix()}:{line}" for line in _sites(source)]
    return found


def test_265d_no_test_writes_the_environment_when_it_fails() -> None:
    """Before: the real tests folder. During: applies the rule to every file.
    After: there are no sites; if this fails, use a safe form of the module docstring.
    """
    sites = _tree_sites(TESTS_ROOT)
    assert sites == [], "compute first and assert on the result: " + ", ".join(sites)


_UNSAFE = {
    "attribute_environ": 'assert "X" not in os.environ',
    "attribute_env": 'assert "X" not in cap.env',
    "bare_environ": 'assert "X" not in environ',
    "key_env": 'assert "X" not in seen["env"]',
    "key_environ": 'assert "X" not in seen["environ"]',
    "key_child_env": 'assert "X" not in seen["child_env"]',
    "name": 'm = os.environ\nassert "X" not in m',
    "name_copy": 'm = os.environ.copy()\nassert "X" not in m',
    "name_dict": 'm = dict(os.environ)\nassert "X" not in m',
    "name_unpacked": 'm = {**os.environ, "Y": "1"}\nassert "X" not in m',
    "name_get": 'm = kwargs.get("env")\nassert "X" not in m',
    "name_of_name": 'n = m\nm = dict(os.environ)\nassert "X" not in n',
    "name_annotated": 'm: dict = dict(os.environ)\nassert "X" not in m',
    "name_walrus": 'use(m := dict(os.environ))\nassert "X" not in m',
    "name_from_module": 'm = dict(os.environ)\ndef f():\n    assert "X" not in m',
    "name_from_outer_function": (
        "def f():\n    m = dict(os.environ)\n    def g():\n        assert 'X' not in m"
    ),
    "get": 'assert os.environ.get("X") is None',
    "is_none": 'assert seen["env"] is None',
    "message": "assert ok, f\"missing in {seen['env']}\"",
    "fail": "pytest.fail(str(os.environ))",
    "fail_by_name": "pytest.fail(reason=str(os.environ))",
    "print": "print(os.environ)",
    "print_by_name": "print(sep=os.environ)",
    "raise": "raise ValueError(os.environ)",
    "raise_by_name": "raise Problem(detail=os.environ)",
}


@pytest.mark.parametrize("source", _UNSAFE.values(), ids=_UNSAFE.keys())
def test_265d_each_unsafe_form_is_flagged(source: str) -> None:
    """Before: one source per kind of mapping, place and assignment. During: applies
    the rule. After: exactly its last line is flagged.
    """
    assert _sites(source) == [len(source.splitlines())]


_SAFE = {
    "computed_presence": 'present = "X" in os.environ\nassert not present',
    "computed_value": 'value = os.environ.get("X")\nassert value == "1"',
    "computed_names": 'leaked = [n for n in names if n in seen["env"]]\nassert not leaked',
    "getenv": 'assert os.getenv("X") is None',
    "index": 'm = dict(os.environ)\nassert m["X"] == os.environ["X"]',
    "is_not_none": 'assert seen["env"] is not None',
    "message_with_names": 'assert ok, f"missing {name}"',
    "other_function": (
        "def f():\n    m = dict(os.environ)\ndef g():\n    m = files()\n    assert m == {}"
    ),
    "hidden_by_parameter": "m = dict(os.environ)\ndef f(m):\n    assert m == {}",
    "hidden_by_assignment": "m = dict(os.environ)\ndef f():\n    m = 1\n    assert m == 1",
}


@pytest.mark.parametrize("source", _SAFE.values(), ids=_SAFE.keys())
def test_265d_safe_forms_are_not_flagged(source: str) -> None:
    """Before: one source per safe form and per reuse of a name. During: applies the
    rule. After: nothing is flagged.
    """
    assert _sites(source) == []


def test_265d_the_tree_walk_names_the_place_and_skips_what_is_not_a_test(
    tmp_path: Path,
) -> None:
    """Before: the same unsafe file in a test folder, in sandbox and in fixtures, the
    first one with a BOM. During: walks the folder. After: only the test is named.
    """
    for folder in ("unit", "sandbox", "fixtures"):
        path = tmp_path / folder / "test_x.py"
        path.parent.mkdir()
        path.write_text('\nassert "X" not in os.environ\n', encoding="utf-8-sig")
    assert _tree_sites(tmp_path) == ["unit/test_x.py:2"]


def _create_broken_directory_link(link: Path, target: Path) -> None:
    """Create a directory link whose target is removed before returning.

    Before: ``link`` is unused and ``target`` names a new directory. During: creates a
    junction on Windows or a directory symlink elsewhere, then removes the target.
    After: ``link`` remains as a broken directory link.
    """
    target.mkdir()
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    target.rmdir()


def test_265d_the_tree_walk_does_not_enter_a_skipped_folder(tmp_path: Path) -> None:
    """Before: a skipped folder contains a broken directory link and a test file.
    During: walks the folder while pruning skipped directories. After: only the test
    file outside the skipped folder is reported.
    """
    repo = tmp_path / "sandbox" / "repo"
    repo.mkdir(parents=True)
    _create_broken_directory_link(repo / ".git", tmp_path / "git-target")
    test_file = tmp_path / "unit" / "test_x.py"
    test_file.parent.mkdir()
    test_file.write_text('assert "X" not in os.environ\n')

    assert _tree_sites(tmp_path) == ["unit/test_x.py:1"]


@pytest.mark.skipif(
    sys.platform != "win32" or sys.version_info >= (3, 12),
    reason="only Windows before Python 3.12 walks into a junction",
)
def test_265d_an_unreadable_folder_is_not_ignored(tmp_path: Path) -> None:
    """Before: a unit folder contains a broken directory link. During: walks it with
    errors enabled. After: the broken folder raises ``FileNotFoundError``.
    """
    unit = tmp_path / "unit"
    unit.mkdir()
    _create_broken_directory_link(unit / ".git", tmp_path / "git-target")

    with pytest.raises(FileNotFoundError):
        _tree_sites(tmp_path)
