#!/usr/bin/env python3
"""Call loose test cases without pytest, for the rehearsal of a queue batch.

Uso: ``llama_pruebas.py --raiz ARBOL FICHERO::caso ...`` (rc 0/1/2). Escribe en
stdout un JSON ``{caso: [estado, motivo]}``; la salida de las pruebas se calla.

Before: ``--raiz`` is the tree of the delivery and every case is one node id.
During: import that file and call each case with its real ids, the module
    fixtures and the common ones. Its folders live INSIDE the tree, where
    ``tests/conftest.py`` puts them: a box outside hides what depends on it.
After: print one state per case. It is a rehearsal: the conftest fixtures that
    are not named by the test do not run, and it is never evidence of a batch.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import inspect
import io
import itertools
import json
import os
import shutil
import sys
import tempfile
import traceback
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def _cases(function: Any, nodeid: str) -> dict[str, dict[str, Any]]:
    """Before: function may carry parametrize marks. During: ask pytest for its ids.
    After: return ``{suffix: arguments}``; one empty suffix without marks.
    """
    from _pytest.mark.structures import ParameterSet
    from _pytest.python import IdMaker

    found: list[tuple[list[str], dict[str, Any]]] = [([], {})]
    for mark in getattr(function, "pytestmark", []):
        if mark.name != "parametrize":
            continue
        if mark.kwargs.get("indirect"):
            return {}  # the value goes to a fixture: not known here
        names, values = mark.args[:2]
        if isinstance(names, str):
            names = [name.strip() for name in names.split(",") if name.strip()]
        single = len(names) == 1
        sets = [
            ParameterSet.extract_from(value, force_tuple=single) for value in values
        ]
        given = mark.kwargs.get("ids")
        maker = IdMaker(
            names,
            sets,
            given if callable(given) else None,
            None if callable(given) or given is None else list(given),
            None,
            nodeid,
            function.__name__,
        )
        found = [
            ([*ids, own], {**known, **dict(zip(names, item.values, strict=True))})
            for ids, known in found
            for own, item in zip(
                maker.make_unique_parameterset_ids(), sets, strict=True
            )
        ]
    return {f"[{'-'.join(ids)}]" if ids else "": known for ids, known in found}


def _load(root: Path, relative: str) -> Any:
    """Before: relative is a test file of root. During: import it once, with the
    asserts rewritten by pytest, so a failure reads as it will in the batch.
    After: return the module.
    """
    from _pytest.assertion.rewrite import rewrite_asserts

    name = relative[:-3].replace("/", ".")
    if name not in sys.modules:
        path = root / relative
        source = path.read_bytes()
        tree = ast.parse(source)
        rewrite_asserts(tree, source, str(path))
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None:
            raise ImportError(relative)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        code = compile(tree, str(path), "exec", dont_inherit=True)
        exec(code, vars(sys.modules[name]))  # noqa: S102
    return sys.modules[name]


def _reason(error: BaseException, path: Path) -> str:
    """Before: a case raised error. During: find its last line inside path.
    After: text shaped like pytest's: that line and the error, one ``E`` per line.
    """
    lines = traceback.extract_tb(error.__traceback__)
    own = [item for item in lines if Path(item.filename).name == path.name] or lines
    text = f"{type(error).__name__}: {error}"
    return "\n".join([f"> {own[-1].line}", *(f"E {x}" for x in text.splitlines())])


class _SinFixtureError(Exception):
    """Before: a case names a fixture. During: nobody here can build it.
    After: the case is missing: neither red nor green.
    """


_Captured = namedtuple("_Captured", "out err")


class _Case:
    """Before: module and its folder exist. During: build fixtures on demand.
    After: ``close`` ends the generators in reverse order.
    """

    def __init__(self, module: Any, box: Path, patch: Any, node: Any) -> None:
        self.module, self.box, self.open = module, box, []
        self.out, self.err = io.StringIO(), io.StringIO()
        self.count = itertools.count()
        self.ready: dict[str, Any] = {
            "monkeypatch": patch,
            "request": SimpleNamespace(
                node=node, module=module, getfixturevalue=self.get
            ),
            "tmp_path_factory": SimpleNamespace(mktemp=self.folder),
            "capsys": SimpleNamespace(readouterr=self.captured),
        }

    def folder(self, name: str, numbered: bool = True) -> Path:
        """Before: name is any label. During: create a folder. After: return it."""
        path = self.box / f"{name[:8]}{next(self.count):04d}"
        path.mkdir(parents=True)
        return path

    def captured(self) -> Any:
        """Before: the case printed. During: take and empty. After: like capsys."""
        result = _Captured(self.out.getvalue(), self.err.getvalue())
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate()
        return result

    def get(self, name: str) -> Any:
        """Before: name is a fixture. During: build it once. After: its value."""
        if name not in self.ready:
            if name == "tmp_path":
                self.ready[name] = self.folder("caso")
                return self.ready[name]
            marked = getattr(self.module, name, None) or getattr(
                sys.modules["tests.conftest"], name, None
            )
            if marked is None:
                raise _SinFixtureError(name)
            function = getattr(marked, "_fixture_function", None) or inspect.unwrap(
                marked
            )
            value = function(**self.arguments(function))
            if inspect.isgenerator(value):
                self.open.append(value)
                value = next(value)
            self.ready[name] = value
        return self.ready[name]

    def arguments(self, function: Any, known: Any = ()) -> dict[str, Any]:
        """Before: function names fixtures. During: build them. After: its kwargs."""
        names = inspect.signature(function).parameters
        return {n: self.get(n) for n in names if n not in known and n != "self"}

    def autouse(self) -> None:
        """Before: nothing ran. During: run the autouse ones of this module.
        After: they are open.
        """
        for name, value in vars(self.module).items():
            marker = getattr(value, "_fixture_function_marker", None)
            if getattr(marker, "autouse", False):
                self.get(name)

    def close(self) -> None:
        """Before: the case ended. During: finish generators. After: none is open."""
        for generator in reversed(self.open):
            next(generator, None)


def _call(module: Any, path: Path, name: str, box: Path) -> list[str]:
    """Before: name is the node id without its file. During: call it once.
    After: return ``[passed|failed|skipped|missing, reason]``.
    """
    import pytest

    plain, _, _suffix = name.partition("[")
    owner, _, last = plain.rpartition("::")
    holder = getattr(module, owner, None) if owner else module
    function = getattr(holder, last, None)
    known = _cases(function, name) if inspect.isfunction(function) else {}
    if inspect.iscoroutinefunction(function):
        return ["missing", "asincrona"]  # calling it would run nothing
    if name[len(plain) :] not in known:
        return ["missing", "no existe"]
    marks = []
    for owner_of_marks in (function, holder, module):
        found = getattr(owner_of_marks, "pytestmark", [])
        marks += found if isinstance(found, list) else [found]
    if any(m.name == "skip" or (m.name == "skipif" and m.args[0]) for m in marks):
        return ["skipped", "skip"]
    node = SimpleNamespace(
        name=name,
        nodeid=name,
        get_closest_marker=lambda q: next((m for m in marks if m.name == q), None),
    )
    start = Path.cwd()
    with pytest.MonkeyPatch.context() as patch:
        case = _Case(module, box, patch, node)
        try:
            with (
                contextlib.redirect_stdout(case.out),
                contextlib.redirect_stderr(case.err),
            ):
                case.autouse()
                given = known[name[len(plain) :]]
                bound = getattr(holder(), last) if owner else function
                bound(**given, **case.arguments(function, given))
            return ["passed", ""]
        except _SinFixtureError as exc:
            return ["missing", f"no se sabe dar la fixture {exc}"]
        except pytest.skip.Exception as exc:
            return ["skipped", str(exc)]
        except (Exception, SystemExit, pytest.fail.Exception) as exc:
            return ["failed", _reason(exc, path)]
        finally:
            os.chdir(start)
            case.close()


def main(argv: list[str] | None = None) -> int:
    """Before: argv names one tree and cases of it. During: call them in order.
    After: 0 all passed, 1 some did not, 2 the file could not be imported.
    """
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--raiz", type=Path, required=True)
    parser.add_argument("casos", nargs="+")
    args = parser.parse_args(argv)
    root = args.raiz.resolve()
    home = root / "tests" / "sandbox"
    home.mkdir(parents=True, exist_ok=True)
    box = Path(tempfile.mkdtemp(prefix="llama_", dir=home))
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(box)
    tempfile.tempdir = str(box)
    os.environ["GIT_CEILING_DIRECTORIES"] = str(home)
    os.chdir(root)
    sys.path[:0] = [str(root)]
    results: dict[str, list[str]] = {}
    try:
        importlib.import_module("runtime.project_root")  # before conftest adds .agent
        importlib.import_module("tests.conftest")
        for case in args.casos:
            relative, _, name = case.partition("::")
            results[case] = _call(_load(root, relative), root / relative, name, box)
    except Exception as exc:
        print(f"no se puede importar: {exc!r}", file=sys.stderr)
        return 2
    finally:
        os.chdir(root)
        shutil.rmtree(box, ignore_errors=True)
    print()  # a child of a case may have left a line without its end
    print(json.dumps(results, ensure_ascii=True))
    return 0 if all(state == "passed" for state, _why in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
