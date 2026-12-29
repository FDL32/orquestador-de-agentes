"""WOT-2026-428m: the gate says what new tests cost and stops the expensive ones."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.flight import integrate_ticket as it, suite_preflight as sp


ROOT = Path(__file__).resolve().parents[2]
OLD = "def test_kept():\n    pass\n\n\nclass TestBox:\n    def test_gone(self):\n        pass\n"
NEW = """import os
import subprocess

import pytest


def test_kept():
    pass


@pytest.mark.parametrize("name", ["a", "b"])
def test_added(name, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
    subprocess.run(["git", "check-ref-format", "--branch", "init"], check=True)
    leftovers = sorted(k for k in os.environ if k.startswith("COSTE_PRUEBAS"))
    assert not leftovers, f"quedan variables COSTE_PRUEBAS: {', '.join(leftovers)}"
    subprocess.run(
        [
            "git",
            "--git-dir",
            "init",
            "--work-tree",
            "init",
            "--namespace",
            "init",
            "version",
        ],
        check=True,
    )
"""

# From MOVED to HERE: one test travels as it is, another one keeps only its name,
# and a third one repeats the name of a new test of the other file.
MOVED = "def test_travels():\n    pass\n\n\ndef test_other():\n    assert not 0\n"
HERE = "def test_travels():\n    pass\n\n\ndef test_other():\n    pass\n\n\n"
HERE += "def test_added():\n    pass\n"
HERE += "\n\ndef testing():\n    pass\n\n\nclass Helper:\n    def test_ignored(self):\n        pass\n"
HELPER = "def test_ignored():\n    pass\n"
CONFTEST = """import subprocess

import pytest


ORIGINAL = subprocess.Popen.__init__


@pytest.hookimpl(trylast=True)
def pytest_unconfigure():
    assert subprocess.Popen.__init__ is ORIGINAL
"""


@pytest.fixture(scope="module")
def delivery(tmp_path_factory) -> SimpleNamespace:
    """Return the only repository of this file: a base commit and a change."""
    root = tmp_path_factory.mktemp("coste") / "r"
    tests = root / "tests"
    tests.mkdir(parents=True)

    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        return subprocess.run(
            ["git", *identity, *args],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    # The box lives inside the motor: without its own file, pytest takes that root.
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tests / "test_a.py").write_text(OLD, encoding="utf-8")
    (tests / "test_moved.py").write_text(MOVED, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tests / "test_a.py").write_text(NEW, encoding="utf-8")
    (tests / "test_moved.py").unlink()
    # Bytes that the console code page of Windows cannot decode.
    (tests / "test_b.py").write_text("# Á\n" + HERE, "utf-8")
    (tests / "helper.py").write_text(HELPER, "utf-8")
    (tests / "conftest.py").write_text(CONFTEST, "utf-8")
    git("add", "-A")
    git("commit", "-qm", "change")
    return SimpleNamespace(root=root, base=base)


def test_moving_a_test_neither_adds_nor_removes_it(delivery) -> None:
    assert sp.changed_tests(delivery.root, delivery.base) == (
        {
            "tests/test_a.py::test_added",
            "tests/test_b.py::test_added",
            "tests/test_b.py::test_other",
        },
        {"tests/test_a.py::TestBox::test_gone", "tests/test_moved.py::test_other"},
    )


def test_a_wrong_root_stops_the_run(delivery, monkeypatch) -> None:
    """Measuring from another folder would call every new test «sin medir»."""
    monkeypatch.setenv(sp.COST_BASE_ENV, delivery.base)
    with pytest.raises(RuntimeError, match="top of a repository"):
        sp.pytest_configure(SimpleNamespace(rootpath=delivery.root / "tests"))


def test_a_real_run_measures_only_the_new_cases(delivery, tmp_path: Path) -> None:
    """The plugin counts seconds and repositories, and leaves no variable behind."""
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")},
        "PYTHONPATH": str(ROOT),
        sp.COST_BASE_ENV: delivery.base,
        sp.COST_OUTPUT_ENV: str(tmp_path),
    }
    plugin = ["-p", "scripts.flight.suite_preflight", "-p", "no:cacheprovider"]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *plugin, "tests"],
        cwd=delivery.root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    (report,) = tmp_path.glob("*.json")
    cases = json.loads(report.read_text(encoding="utf-8"))
    assert {nodeid: cost[1] for nodeid, cost in cases.items()} == {
        "tests/test_a.py::test_added[a]": 1,
        "tests/test_a.py::test_added[b]": 1,
        "tests/test_b.py::test_added": 0,
        "tests/test_b.py::test_other": 0,
    }
    assert all(cost[0] > 0 for cost in cases.values())


@pytest.mark.parametrize(
    ("seconds", "message", "needs_reason"),
    [
        (30, "", False),
        (31, "", True),
        (31, "x\n\nPruebas-coste:  \n", True),
        (31, "x\n\n  Pruebas-coste: git real\n", False),
    ],
)
def test_only_expensive_tests_need_a_reason(seconds, message, needs_reason) -> None:
    line, needs = sp.new_tests_cost(
        {"t.py::a", "t.py::b"}, {"t.py::a[1]": [seconds, 2]}, message
    )

    assert needs is needs_reason
    assert "2 funciones, 1 casos" in line
    assert line.endswith("2 repositorios creados; 1 sin medir")


@pytest.mark.parametrize(
    "message", ["test_gone: la cubre test_x", "tests/t.py sobra", "t.py sobra"]
)
def test_a_removed_test_must_be_named(message: str) -> None:
    removed = {"tests/t.py::TestBox::test_gone"}

    for silent in ("limpieza", "test_gone_too se queda", "test_t.py sobra"):
        assert "test_gone" in sp.removed_tests_problem(removed, silent)
    assert sp.removed_tests_problem(removed, message) is None
    assert sp.removed_tests_problem(set(), "limpieza") is None


@pytest.mark.parametrize(
    ("seconds", "removed", "rc", "first", "scenario"),
    [
        (1, set(), 0, "OK 1 focal(es)", "cheap"),
        (99, set(), 1, "FAIL las pruebas nuevas pasan de", "expensive"),
        (
            1,
            {"tests/t.py::test_gone"},
            1,
            "FAIL la entrega quita 1 prueba(s)",
            "silent_removal",
        ),
        (99, {"tests/t.py::test_gone"}, 0, "OK 1 focal(es)", "unreadable_log"),
        (1, set(), 0, "OK 1 focal(es)", "unreadable_report"),
        (1, set(), 0, "OK 1 focal(es)", "unreadable_module"),
    ],
    ids=[
        "cheap",
        "expensive",
        "silent_removal",
        "unreadable_log",
        "unreadable_report",
        "unreadable_module",
    ],
)
def test_the_gate_applies_both_rules(  # noqa: C901
    seconds,
    removed,
    rc,
    first,
    scenario,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The gate asks for the measure against HEAD and integrates only if it is fine."""
    tree = tmp_path / "tree"
    (tree / "scripts/flight").mkdir(parents=True)
    (tree / "scripts/flight/suite_preflight.py").touch()
    asked: list[str | None] = []

    def run(root, changed, deleted, *, env, **_kwargs):
        asked.append(env.get(sp.COST_BASE_ENV))
        if scenario == "unreadable_module":
            return {"status": "green", "candidates": ["tests/t.py"]}
        for name, cost in (("1", seconds + 50), ("2", seconds)):  # repeated alone
            report = Path(env[sp.COST_OUTPUT_ENV]) / f"{name}.json"
            report.write_text(json.dumps({"tests/t.py::test_new": [cost, 3]}), "utf-8")
        if scenario == "unreadable_report":
            (Path(env[sp.COST_OUTPUT_ENV]) / "3.json").write_text("{", "utf-8")
        return {"status": "green", "candidates": ["tests/t.py"]}

    def changed(*_args):
        if scenario == "unreadable_module":
            raise ValueError("modulo roto")
        return {"tests/t.py::test_new"}, removed

    def git(*_args):
        return (1, "") if scenario == "unreadable_log" else (0, "sin explicar")

    for name, value in {
        "_diff_files": lambda *a, **k: ["tests/t.py"],
        "_resultant_tree_checkout": lambda *a: (tree, []),
        "check_pilares_views": lambda *a, **k: (0, []),
        "changed_tests": changed,
        "_git": git,
        "derive_and_run_ticket_focales": run,
        "_remove_resultant_tree": lambda *a: [],
    }.items():
        monkeypatch.setattr(it, name, value)

    got, lines = it._ticket_window_focales_gate(
        tmp_path, "cherry-pick", "HEAD40", "CAND", "MERGEBASE"
    )

    assert (got, lines[0].startswith(first)) == (rc, True), lines
    expected_asked = (
        []
        if scenario == "silent_removal"
        else [None if scenario == "unreadable_module" else "HEAD40"]
    )
    assert asked == expected_asked
    if scenario in {"cheap", "expensive", "unreadable_log", "unreadable_report"}:
        assert f"1 casos, {seconds} s, 3 repositorios" in "\n".join(lines)
    if scenario == "unreadable_log":
        assert any(
            line.startswith(
                "AVISO mensajes de la entrega ilegibles: no se juzga lo que quita ni lo que cuesta"
            )
            for line in lines
        )
    elif scenario == "unreadable_report":
        assert any(
            line.startswith("AVISO informe de coste ilegible: ") for line in lines
        )
    elif scenario == "unreadable_module":
        assert any(
            line.startswith("AVISO coste de las pruebas nuevas no medible: ")
            and "modulo roto" in line
            for line in lines
        )
        assert not any(line.startswith("COSTE") for line in lines)
    else:
        assert not any(line.startswith("AVISO") for line in lines)
