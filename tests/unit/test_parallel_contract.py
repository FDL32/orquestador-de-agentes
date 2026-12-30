"""The acceptance of the parallel suite expires with every change that decides it.

WOT-2026-370r. Each case edits a COPY of the real files, never a toy runner: a
name that is renamed or moved makes its case fail instead of passing unnoticed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from scripts import parallel_contract as contract, run_pytest_safe as rps


REPO = Path(__file__).resolve().parents[2]
RUNNER = contract.RUNNER
CONFTEST = "tests/conftest.py"
RESOLVER = "scripts/prefix_resolver.py"
LAMBDA = "(lambda *a, **k: (0, [], [], False))"

# id -> (file, text, replacement). ``None`` as text appends at the end.
EXPIRES = {
    # Which tests are chosen.
    "tests-marker": (
        RUNNER,
        '"-m", "not eval", *args',
        '"-m", "not eval and not slow", *args',
    ),
    "tests-default-args": (
        RUNNER,
        "DEFAULT_PYTEST_ARGS = [",
        'DEFAULT_PYTEST_ARGS = ["--deselect=tests/a.py", ',
    ),
    "tests-conftest-hook": (
        CONFTEST,
        None,
        "\n\ndef pytest_collection_modifyitems(items):\n    del items[:1]\n",
    ),
    "tests-pytest-ini": ("pytest.ini", "tests/debug", "tests/debug tests/integration"),
    "tests-nested-conftest": (
        "tests/unit/conftest.py",
        None,
        'collect_ignore_glob = ["test_a*.py"]',
    ),
    "tests-root-conftest": (
        "conftest.py",
        None,
        'collect_ignore_glob = ["tests/unit/*"]',
    ),
    "tests-pytest-toml": (
        "pytest.toml",
        None,
        '[pytest]\naddopts = ["--ignore=tests/unit"]\n',
    ),
    "tests-collector": ("scripts/suite_shard_plan.py", None, "\n\ncapture = None\n"),
    # Who runs them.
    "who-processes": (RUNNER, "PARALLEL_WORKERS = 8", "PARALLEL_WORKERS = 4"),
    "who-deal": (
        RUNNER,
        '["-n", str(PARALLEL_WORKERS), "--dist", "loadfile"],\n        run_dir',
        '["-n", str(PARALLEL_WORKERS), "--dist", "load"],\n        run_dir',
    ),
    "who-order": (
        RUNNER,
        '            *xdist_flags,\n            "--durations=0"',
        '            "--durations=0"',
    ),
    "who-interpreter": (
        RUNNER,
        "            return str(motor_venv)\n",
        "            return sys.executable\n",
    ),
    # With which environment.
    "env-inherits-all": (
        RUNNER,
        "env = _child_test_env()\n    if env_overrides",
        "env = dict(os.environ)\n    if env_overrides",
    ),
    "env-one-more-name": (
        RESOLVER,
        "PRE_COMMIT_HOME RUN",
        "PRE_COMMIT_HOME PYTEST_ADDOPTS RUN",
    ),
    "env-controls": (
        RUNNER,
        '    "PYTEST_ADDOPTS",\n    "PYTEST_PLUGINS",',
        '    "PYTEST_PLUGINS",',
    ),
    # How a pass is decided.
    "pass-ignores-leaks": (
        RUNNER,
        "return int(exit_code or (1 if leaks else 0))",
        "return int(exit_code)",
    ),
    "pass-seal-with-leaks": (
        RUNNER,
        "                result = (1, result[1], result[2], result[3])",
        "                pass",
    ),
    "pass-result-file": (
        RUNNER,
        '            state = "failed"',
        '            state = "passed"',
    ),
    "pass-census": ("scripts/parallel_contract.py", "if count > 1", "if count > 9"),
    "pass-comparison": (
        "scripts/compare_suite_measurements.py",
        None,
        "\n\ncompare_measurements = None\n",
    ),
    "pass-judge": (
        "scripts/suite_acceptance_registry.py",
        'if parallel.get("stamp_tree_dirty") is not False:',
        "if False:",
    ),
    "pass-guard": ("scripts/pre_handoff_guard.py", "if leaks", "if False and leaks"),
    # Code that changes another function without being named by it.
    "reach-rebinds": (RUNNER, None, f"\n\nstream_pytest = {LAMBDA}\n"),
    "reach-patches-module": (RUNNER, None, f"\n\nsubprocess.Popen = {LAMBDA}\n"),
    "reach-global": (
        RUNNER,
        None,
        "\n\ndef late():\n    global PARALLEL_WORKERS\n    PARALLEL_WORKERS = 2\n",
    ),
    "reach-setattr": (
        RUNNER,
        None,
        '\n\ndef late():\n    setattr(sys.modules[__name__], "stream_pytest", None)\n',
    ),
    "reach-environment": (
        RUNNER,
        None,
        '\n\ndef late():\n    os.environ["PATH"] = ""\n',
    ),
    "reach-appends": (
        RUNNER,
        None,
        '\n\ndef late():\n    DEFAULT_PYTEST_ARGS.append("--deselect=tests/a.py")\n',
    ),
    "reach-replaces-items": (
        RUNNER,
        None,
        "\n\ndef late():\n    DEFAULT_PYTEST_ARGS[:] = []\n",
    ),
    "reach-appends-from-main": (
        RUNNER,
        "    args = parse_args()",
        '    DEFAULT_PYTEST_ARGS.append("-x")\n    args = parse_args()',
    ),
    "reach-second-hop": ("scripts/check_handoff_committed.py", None, "\nX = 1\n"),
    "reach-from-main": (
        RUNNER,
        "    args = parse_args()",
        '    os.environ["PYTEST_SAFE_X"] = "1"\n    args = parse_args()',
    ),
    "reach-setattr-from-main": (
        RUNNER,
        "    args = parse_args()",
        '    setattr(sys.modules[__name__], "stream_pytest", None)\n    args = parse_args()',
    ),
}
KEEPS = {
    "comment": (RUNNER, None, "\n# a note\n"),
    "docstring": (
        RUNNER,
        '"""Drop the inherited verbosity flags',
        '"""Drop inherited verbosity flags',
    ),
    "lock": (RUNNER, "def acquire_lock(", "def acquire_lock_v2("),
    "telemetry": (RUNNER, "def append_run_history(", "def append_run_history_v2("),
    "main": (
        RUNNER,
        "    args = parse_args()",
        "    print('x')\n    args = parse_args()",
    ),
    "new-function": (RUNNER, None, "\n\ndef unrelated() -> int:\n    return 1\n"),
    "conftest-never-collected": ("tests/sandbox/conftest.py", None, "X = 1"),
}


def _copy(tmp_path: Path) -> Path:
    """Copy the files the fingerprint reads. After: a root equal to the real one."""
    root = tmp_path / "motor"
    files = {RUNNER, CONFTEST, "pytest.ini", "pyproject.toml"}
    files |= {name for name, _old, _new in EXPIRES.values() if (REPO / name).is_file()}
    for relative in files | set(contract.decisive_parts(REPO)[1]):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / relative, root / relative)
    return root


def _edit(root: Path, case: tuple[str, str | None, str]) -> None:
    """Apply one change. An anchor that is not there is an error, not a pass."""
    relative, old, new = case
    path = root / relative
    if old is None:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        text += new
    else:
        text = path.read_text(encoding="utf-8")
        assert old in text, (relative, old)
        text = text.replace(old, new, 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _registry(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Return the fingerprint part of a registry that is valid for ``root``."""
    monkeypatch.setattr(rps, "PROJECT_ROOT", root)
    empty = hashlib.sha256(b"[]").hexdigest()
    return {
        "lista_serie": [],
        "huellas": {**rps._tree_fingerprints(), "lista_serie": empty},
    }


@pytest.mark.parametrize("case", EXPIRES.values(), ids=EXPIRES)
def test_a_change_that_decides_expires_the_acceptance(case, tmp_path, monkeypatch):
    root = _copy(tmp_path)
    registry = _registry(root, monkeypatch)
    assert rps._validate_current_extended_fingerprints(registry) is None
    _edit(root, case)
    reason = rps._validate_current_extended_fingerprints(registry)
    assert reason is not None and reason.startswith("huella divergente: ")


@pytest.mark.parametrize("case", KEEPS.values(), ids=KEEPS)
def test_a_change_that_decides_nothing_keeps_it(case, tmp_path, monkeypatch):
    root = _copy(tmp_path)
    registry = _registry(root, monkeypatch)
    _edit(root, case)
    assert rps._validate_current_extended_fingerprints(registry) is None


@pytest.mark.parametrize(
    "relative",
    [
        "conftest.py",
        "pytest.toml",
        ".pytest.toml",
        "tests/integration/deep/conftest.py",
    ],
)
def test_a_selection_file_counts_when_it_changes_or_disappears(
    relative, tmp_path, monkeypatch
):
    """Before: a selection file is absent. During: add, change, then remove it.
    After: each change expires the acceptance through the parallel contract.
    """
    root = _copy(tmp_path)
    _edit(root, (relative, None, "# one\n"))
    registry = _registry(root, monkeypatch)
    assert rps._validate_current_extended_fingerprints(registry) is None

    _edit(root, (relative, None, "# two\n"))
    assert (
        rps._validate_current_extended_fingerprints(registry)
        == "huella divergente: parallel_contract"
    ), "a changed selection file keeps the acceptance"

    (root / relative).unlink()
    assert (
        rps._validate_current_extended_fingerprints(registry)
        == "huella divergente: parallel_contract"
    ), "a removed selection file keeps the acceptance"


def test_every_decisive_definition_counts(tmp_path):
    """Not a sample: breaking ANY function of the closure changes the fingerprint."""
    root = _copy(tmp_path)
    before = contract.decisive_fingerprint(root)
    source = (root / RUNNER).read_text(encoding="utf-8")
    functions = [
        name for name in contract.decisive_parts(root)[0] if f"\ndef {name}(" in source
    ]
    assert set(contract.ROOTS) <= set(functions)
    for name in functions:
        broken = source + f"\n\ndef {name}(*args, **kwargs):\n    return None\n"
        (root / RUNNER).write_text(broken, encoding="utf-8", newline="\n")
        assert contract.decisive_fingerprint(root) != before, name


def test_a_missing_root_is_an_error_and_not_a_match(tmp_path, monkeypatch):
    root = _copy(tmp_path)
    registry = _registry(root, monkeypatch)
    _edit(root, (RUNNER, "def _stream_canonical_parallel(", "def _renamed("))
    with pytest.raises(ValueError, match="_stream_canonical_parallel"):
        contract.decisive_fingerprint(root)
    assert (
        rps._validate_current_extended_fingerprints(registry)
        == "huella ilegible: parallel_contract"
    )


def test_a_registry_of_the_previous_format_is_rejected():
    old = {
        "modo": "loadfile",
        "procesos": 8,
        "lista_serie": [],
        "huellas": {
            CONFTEST: "a" * 64,
            RUNNER: "b" * 64,
            "lista_serie": "c" * 64,
            "pytest_xdist_version": "3.8.0",
        },
        "medido_en": {"sha": "d" * 40, "fecha": "2026-12-30"},
        "ensayos": [
            {"id": f"old-{n}", "ruta": f"ensayo-{n}.json", "sha256": "e" * 64}
            for n in range(3)
        ],
    }
    ok, reason = rps._validate_extended_acceptance_registry(old)
    assert ok is False, "an old registry is accepted"
    assert reason == "huella sha256 invalida: pytest.ini"


def test_versions_are_unknown_when_another_interpreter_runs_pytest(tmp_path):
    other = tmp_path / "python.exe"
    other.write_bytes(b"")
    mine, foreign = (
        rps._tree_fingerprints(sys.executable),
        rps._tree_fingerprints(str(other)),
    )
    versions = ("python_version", "pytest_version", "pytest_xdist_version")
    assert all(mine[key] for key in versions)
    assert [foreign[key] for key in versions] == [None, None, None]


def _canonical(run_dir: Path) -> list[str]:
    """Return the order ``main`` builds today for the whole suite in parallel."""
    return rps.select_test_runner(
        sys.executable,
        rps.normalize_pytest_args([], "all"),
        ["-n", str(rps.PARALLEL_WORKERS), "--dist", "loadfile"],
        run_dir,
        _probe=True,
    )[0]


@pytest.mark.parametrize(
    "change",
    [
        lambda c: [*c[:-1], "--deselect=tests/unit/test_x.py", c[-1]],
        lambda c: ["not eval and not slow" if a == "not eval" else a for a in c],
        lambda c: ["4" if a == str(rps.PARALLEL_WORKERS) else a for a in c],
        lambda c: ["load" if a == "loadfile" else a for a in c],
        lambda c: [a for a in c if not a.startswith("--basetemp=")],
        lambda c: [str(REPO / "pytest.ini"), *c[1:]],
    ],
    ids=["deselects", "marker", "processes", "deal", "no-basetemp", "interpreter"],
)
def test_the_caller_cannot_change_the_order(change, tmp_path, monkeypatch):
    """What ``main`` does to the order is outside the fingerprint, and harmless."""
    launched = []
    monkeypatch.setattr(
        rps,
        "stream_pytest",
        lambda *a, **k: (launched.append(a), (0, [], [], False))[1],
    )
    summary: dict[str, object] = {}
    result = rps._stream_canonical_parallel(change(_canonical(tmp_path)), summary)
    assert launched == [], "an order nobody rebuilt was launched"
    assert result == (1, [], [], False)
    assert [leak["kind"] for leak in summary["leaks"]] == ["noncanonical_command"]


def _report(directory: Path, worker: str, nodeids: list[str], pid: int = 1) -> None:
    payload = {
        "process_role": "worker",
        "worker_id": worker,
        "tests": [{"nodeid": item} for item in nodeids],
    }
    path = directory / f"state-{worker}-{pid}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_the_census_accepts_a_whole_run(tmp_path):
    _report(tmp_path, "gw0", ["t/a.py::x", "t/a.py::y[p\\q]"])
    _report(tmp_path, "gw1", ["t/b.py::z"])
    tests = ["t/a.py::x", "t/a.py::y[p/q]", "t/b.py::z"]
    assert contract.worker_census(tmp_path, 2, tests) == ({"gw0": 2, "gw1": 1}, [])


@pytest.mark.parametrize(
    ("reports", "tests", "kinds"),
    [
        ([("gw0", ["a", "b"])], "ab", ["workers_missing"]),
        (
            [("gw0", ["a"]), ("gw1", ["b"]), ("gw2", ["c"])],
            "abc",
            ["workers_unexpected"],
        ),
        ([("gw0", ["a", "b"]), ("gw1", [])], "ab", ["workers_idle"]),
        ([("gw0", ["a"]), ("gw1", ["b"])], "abc", ["tests_without_evidence"]),
        ([("gw0", ["a"]), ("gw1", ["b", "c"])], "ab", ["tests_without_result"]),
        ([("gw0", ["a", "b"]), ("gw1", ["b"])], "ab", ["tests_twice"]),
        ([("gw0", ["a", "a"]), ("gw1", ["b"])], "ab", ["tests_twice"]),
        (
            [("gw0", ["a"]), ("gw0", ["b"]), ("gw1", ["c"])],
            "abc",
            ["workers_unexpected"],
        ),
    ],
)
def test_the_census_names_what_does_not_add_up(reports, tests, kinds, tmp_path):
    for pid, (worker, nodeids) in enumerate(reports):
        _report(tmp_path, worker, nodeids, pid)
    _census, leaks = contract.worker_census(tmp_path, 2, list(tests))
    assert [leak["kind"] for leak in leaks] == kinds


GOOD_SEAL = {
    "xdist": {"enabled": True, "workers": 2},
    "exit_code": 0,
    "passed": 5,
    "parallel_result": {
        "exit_code": 0,
        "tests": 6,
        "passed": 5,
        "workers": {"gw0": 3, "gw1": 3},
    },
}


def test_the_seal_agrees_with_its_evidence():
    assert contract.seal_problem(GOOD_SEAL) is None
    assert contract.seal_problem({"xdist": {"enabled": False}}) is None


@pytest.mark.parametrize(
    "change",
    [
        {"parallel_result": None},
        {"parallel_result": {**GOOD_SEAL["parallel_result"], "exit_code": 1}},
        {"passed": 6},
        {"passed": None},
        {"parallel_result": {**GOOD_SEAL["parallel_result"], "workers": {"gw0": 6}}},
        {
            "parallel_result": {
                **GOOD_SEAL["parallel_result"],
                "workers": dict(a=1, b=1),
            }
        },
        {"xdist": {"enabled": False}},
    ],
    ids=[
        "absent",
        "red-turned-green",
        "more-passed",
        "no-count",
        "one-process",
        "few-tests",
        "said-serial",
    ],
)
def test_the_seal_cannot_say_more_than_its_evidence(change):
    assert contract.seal_problem({**GOOD_SEAL, **change}) is not None


def test_the_child_receives_no_invented_credential(monkeypatch, tmp_path):
    names = ("ACME_API_KEY", "ACME_PAT", "ACCESO_PROVEEDOR")
    for name in names:
        monkeypatch.setenv(name, "invented")
    order = [sys.executable, "-c", "import os; print(sorted(os.environ))"]
    log = tmp_path / "child.log"
    assert rps.stream_pytest(order, log_path=log, cwd=tmp_path)[0] == 0
    seen = log.read_text(encoding="utf-8")
    assert "PATH" in seen and not [name for name in names if name in seen]
    assert os.environ["ACME_PAT"] == "invented"
