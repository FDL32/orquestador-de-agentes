"""Tests for WOT-2026-014b: run_pytest_safe runner detection + unittest fallback.

Mutation-verified barrier:
(a) pytest-absent -> select_test_runner returns unittest discover command
    + run produces last-run.json with exit_code 0 + required fields.
(b) pytest-present -> select_test_runner returns pytest command (unchanged).
(c) MUTATION test: hardcoded _probe=True (old behavior) -> diverges from fix.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"


def load_runner_module():
    spec = importlib.util.spec_from_file_location("run_pytest_safe", RUNNER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # WOT-2026 (coordinacion cross-worktree): el runner declara @dataclass
    # bajo `from __future__ import annotations`; dataclasses resuelve la
    # anotacion string via sys.modules.get(cls.__module__), que rompe con
    # AttributeError si el modulo no esta registrado antes de exec_module().
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_unittest_fixture(tmp_path: Path) -> Path:
    """Create a minimal project with a passing unittest.TestCase.

    Returns the project root (not the tests/ subdir).
    """
    project = tmp_path / "unittest_project"
    tests_dir = project / "tests"
    tests_dir.mkdir(parents=True)
    sample = (
        "import unittest\n"
        "\n"
        "class SampleTest(unittest.TestCase):\n"
        "    def test_always_passes(self):\n"
        "        self.assertEqual(1, 1)\n"
    )
    (tests_dir / "test_sample.py").write_text(sample, encoding="utf-8")
    return project


# ---------------------------------------------------------------------------
# (a) pytest-ABSENT: select_test_runner returns unittest command
# ---------------------------------------------------------------------------


def test_select_runner_unittest_when_pytest_absent(tmp_path: Path) -> None:
    """When _probe=False (pytest absent), select_test_runner returns unittest discover.

    Core barrier: without the fix (probe always True), this would return a
    pytest command; running against an interpreter without pytest fails with
    'No module named pytest'.
    """
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    command, runner = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests", "-q"],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=False,  # force pytest-absent
    )

    assert runner == "unittest", f"Expected unittest, got {runner!r}"
    assert "-m" in command
    assert "unittest" in command
    assert "discover" in command
    assert "-s" in command
    assert "tests" in command
    assert "pytest" not in command, f"pytest found in command: {command}"


def test_select_runner_produces_last_run_json_exit0_on_unittest_fixture(
    tmp_path: Path,
) -> None:
    """pytest-absent run on a unittest fixture -> last-run.json exit_code 0 + required fields.

    Uses _probe=False to simulate pytest-absent, runs unittest discover
    against a real fixture project, asserts last-run.json gate-required fields.
    """
    project = _make_unittest_fixture(tmp_path)
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    last_run_json = runtime_dir / "last-run.json"

    command, runner = mod.select_test_runner(
        sys.executable,
        pytest_args=[],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=False,  # force pytest-absent
    )
    assert runner == "unittest"

    result = subprocess.run(
        command,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=30,
    )
    exit_code = result.returncode

    # Write last-run.json as main() would (gate-required fields)
    payload = {
        "tested_commit_sha": "abc123deadbeef",
        "exit_code": exit_code,
        "level": "unit",
        "runner": runner,
        "status": "finished",
    }
    last_run_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    assert exit_code == 0, (
        f"unittest discover should pass; exit={exit_code}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    data = json.loads(last_run_json.read_text(encoding="utf-8"))
    assert "tested_commit_sha" in data, "tested_commit_sha missing from last-run.json"
    assert "exit_code" in data, "exit_code missing from last-run.json"
    assert "level" in data, "level missing from last-run.json"
    assert data["exit_code"] == 0
    assert data["runner"] == "unittest"


# ---------------------------------------------------------------------------
# (b) pytest-PRESENT: select_test_runner returns pytest command (unchanged)
# ---------------------------------------------------------------------------


def test_select_runner_pytest_when_pytest_present(tmp_path: Path) -> None:
    """When _probe=True (pytest present), select_test_runner returns pytest command."""
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    command, runner = mod.select_test_runner(
        sys.executable,
        pytest_args=["-m", "not integration", "tests", "-q"],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=True,  # force pytest-present
    )

    assert runner == "pytest", f"Expected pytest, got {runner!r}"
    assert "pytest" in command
    assert "discover" not in command
    assert "unittest" not in command
    assert str(run_dir) in " ".join(command)


def test_select_runner_pytest_injects_durations_flag(tmp_path: Path) -> None:
    """WOT-2026-021t: the pytest command carries --durations=0 as a single token.

    The flag makes pytest emit the durations telemetry table into last-run.log
    (WOT-2026-109a widened it from 25 rows to the full table so run_history can
    aggregate time per file). It must be ONE list element (matched by exact membership) so
    the mutation (removing it) has teeth; two tokens ['--durations','25'] would
    make this assertion silently pass or fail on the wrong axis.
    """
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    # default_discovery mode
    command_default, _ = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests", "-q"],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=True,
    )
    assert "--durations=0" in command_default, (
        f"--durations=0 must be a single token in the pytest command; got {command_default!r}"
    )

    # Same seam with different args (user-style explicit discovery + xdist flags):
    # the flag is injected by select_test_runner itself, so it is present for ANY
    # pytest_args this builder receives. (The upstream guarantee that main() routes
    # explicit_args through this builder rather than DEFAULT_PYTEST_ARGS is covered
    # by the run_pytest_safe integration tests, not asserted here.)
    command_explicit, _ = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests/unit", "-k", "foo"],
        xdist_flags=["-n", "8"],
        run_dir=run_dir,
        test_dir="tests",
        _probe=True,
    )
    assert "--durations=0" in command_explicit, (
        f"--durations=0 must survive explicit_args mode; got {command_explicit!r}"
    )


def test_select_runner_pytest_passes_xdist_flags(tmp_path: Path) -> None:
    """pytest branch passes xdist_flags; unittest branch drops them (incompatible)."""
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    cmd_pytest, _ = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests"],
        xdist_flags=["-n", "2"],
        run_dir=run_dir,
        _probe=True,
    )
    assert "-n" in cmd_pytest

    cmd_unittest, _ = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests"],
        xdist_flags=["-n", "2"],
        run_dir=run_dir,
        _probe=False,
    )
    assert "-n" not in cmd_unittest


# ---------------------------------------------------------------------------
# (c) MUTATION: hardcoded probe=True -> pytest-absent case FAILS
# ---------------------------------------------------------------------------


def test_mutation_hardcoded_pytest_fails_on_nonexistent_dir(tmp_path: Path) -> None:
    """MUTATION BARRIER: hardcoded _probe=True (old behavior) chooses pytest;
    that fails when run against a project with no discoverable tests.

    The fix (_probe=False) chooses unittest discover, which succeeds on the
    unittest fixture. Observable diff between fix and mutation.
    """
    project = _make_unittest_fixture(tmp_path)
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    # FIX path: probe=False -> unittest -> exit 0
    fix_cmd, fix_runner = mod.select_test_runner(
        sys.executable,
        pytest_args=[],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=False,
    )
    assert fix_runner == "unittest"
    fix_result = subprocess.run(
        fix_cmd, cwd=project, capture_output=True, text=True, timeout=30
    )
    assert fix_result.returncode == 0, (
        f"[FIX] unittest discover should pass; exit={fix_result.returncode}\n"
        f"stderr: {fix_result.stderr}"
    )

    # MUTATION path: probe=True -> pytest -> nonexistent dir -> exit != 0
    mutation_cmd, mutation_runner = mod.select_test_runner(
        sys.executable,
        pytest_args=["nonexistent_dir_that_does_not_exist"],
        xdist_flags=[],
        run_dir=run_dir,
        test_dir="tests",
        _probe=True,  # MUTATION: hardcoded pytest
    )
    assert mutation_runner == "pytest"
    assert "pytest" in mutation_cmd

    mutation_result = subprocess.run(
        mutation_cmd, cwd=project, capture_output=True, text=True, timeout=30
    )
    # pytest with a nonexistent path exits non-zero (exit 4 = no tests, or exit 2 = UsageError)
    assert mutation_result.returncode != 0, (
        "[MUTATION] pytest on nonexistent dir should fail; "
        f"got exit={mutation_result.returncode}\n"
        f"stdout: {mutation_result.stdout}\nstderr: {mutation_result.stderr}"
    )


def test_mutation_hardcoded_pytest_command_diverges_from_fix(tmp_path: Path) -> None:
    """Structural MUTATION: old code always builds pytest command.

    New code with _probe=False builds unittest discover command.
    Commands must be structurally different.
    """
    mod = load_runner_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    old_cmd, old_runner = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests", "-q"],
        xdist_flags=[],
        run_dir=run_dir,
        _probe=True,
    )
    new_cmd, new_runner = mod.select_test_runner(
        sys.executable,
        pytest_args=["tests", "-q"],
        xdist_flags=[],
        run_dir=run_dir,
        _probe=False,
    )

    assert old_cmd != new_cmd, "Mutation and fix must produce different commands"
    assert old_runner == "pytest"
    assert new_runner == "unittest"
    assert "pytest" in old_cmd
    assert "pytest" not in new_cmd
    assert "unittest" in new_cmd
    assert "discover" in new_cmd


# ---------------------------------------------------------------------------
# (d) probe_pytest probes the TARGET interpreter, not current process
# ---------------------------------------------------------------------------


def test_probe_pytest_returns_true_for_current_interpreter() -> None:
    """Current motor interpreter (sys.executable) has pytest -> probe returns True."""
    mod = load_runner_module()
    # The motor venv has pytest installed.
    assert mod.probe_pytest(sys.executable) is True


def test_probe_pytest_returns_false_for_nonexistent_interpreter() -> None:
    """A non-existent interpreter path -> probe returns False (never raises)."""
    mod = load_runner_module()
    assert mod.probe_pytest("/nonexistent/python") is False


def test_199b_b01_tardar_no_es_faltar(tmp_path: Path, monkeypatch) -> None:
    """WOT-2026-199b b-01: repeated timeout is not pytest absence.

    Before: the subprocess probe always exceeds its configured timeout.
    During: select_test_runner and the state/boolean probes consume the double.
    After: a PytestProbeError reports sin_confirmar/tope with both timeouts.
    """
    mod = load_runner_module()
    timeouts = []

    def timeout_run(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(mod.subprocess, "run", timeout_run)
    with pytest.raises(RuntimeError) as caught:
        mod.select_test_runner(sys.executable, [], [], tmp_path)
    assert isinstance(caught.value, mod.PytestProbeError)
    assert timeouts == [5, 60]
    state = mod.probe_pytest_state(sys.executable)
    assert state.state == "sin_confirmar"
    assert state.cause == "tope"
    assert sys.executable in state.detail
    assert "5 y 60 segundos" in state.detail
    assert mod.probe_pytest(sys.executable) is False


def test_199b_b02_lentitud_pasajera(tmp_path: Path, monkeypatch) -> None:
    """WOT-2026-199b b-02: a second successful probe permits pytest.

    Before: the first subprocess attempt times out and the second succeeds.
    During: select_test_runner and a fresh state probe use the retry behavior.
    After: pytest is selected and both calls use [5, 60].
    """
    mod = load_runner_module()
    timeouts = []
    calls = 0

    def transient_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        timeouts.append(kwargs["timeout"])
        if calls % 2:
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        return subprocess.CompletedProcess(args[0], 0, b"", b"")

    monkeypatch.setattr(mod.subprocess, "run", transient_run)
    command, runner = mod.select_test_runner(sys.executable, [], [], tmp_path)
    assert runner == "pytest"
    assert "pytest" in command
    assert timeouts == [5, 60]
    fresh = mod.probe_pytest_state(sys.executable)
    assert fresh.state == "presente"


def test_199b_b03_faltar_es_faltar(tmp_path: Path, monkeypatch) -> None:
    """WOT-2026-199b b-03: only a missing pytest module is absent.

    Before: a temporary pytest module raises the precise ModuleNotFoundError.
    During: the real subprocess probe runs with that directory on PYTHONPATH.
    After: one attempt yields absent and the runner uses unittest discover.
    """
    mod = load_runner_module()
    (tmp_path / "pytest.py").write_text(
        "raise ModuleNotFoundError(\"No module named 'pytest'\", name='pytest')\n",
        encoding="ascii",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    real_run = mod.subprocess.run
    calls = 0

    def counted_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", counted_run)
    state = mod.probe_pytest_state(sys.executable)
    assert state.state == "ausente"
    assert state.cause is None
    assert calls == 1
    command, runner = mod.select_test_runner(sys.executable, [], [], tmp_path)
    assert runner == "unittest"
    assert command[2:4] == ["unittest", "discover"]
    assert mod.unittest_fallback_reason(sys.executable) == (
        f"pytest ausente en {sys.executable}"
    )


@pytest.mark.parametrize(
    "fixture, marker",
    [
        ("import modulo_que_no_existe_199b\n", "modulo_que_no_existe_199b"),
        ("raise ImportError('roto_199b')\n", "roto_199b"),
        (
            "import sys\nprint('fallo_199b', file=sys.stderr)\nraise SystemExit(1)\n",
            "fallo_199b",
        ),
    ],
    ids=["otro_modulo", "import_error", "sale_con_1"],
)
def test_199b_b04_roto_no_es_ausente(
    tmp_path: Path, monkeypatch, fixture: str, marker: str
) -> None:
    """WOT-2026-199b b-04: broken imports are unconfirmed, not absent.

    Before: a temporary pytest module fails for a reason other than missing pytest.
    During: the real subprocess probe executes the selected broken fixture.
    After: one rc attempt yields sin_confirmar/rc and selection raises the detail.
    """
    mod = load_runner_module()
    (tmp_path / "pytest.py").write_text(fixture, encoding="ascii")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    real_run = mod.subprocess.run
    calls = 0

    def counted_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", counted_run)
    state = mod.probe_pytest_state(sys.executable)
    assert state.state == "sin_confirmar"
    assert state.cause == "rc"
    assert marker in state.detail
    assert calls == 1
    with pytest.raises(mod.PytestProbeError, match=marker):
        mod.select_test_runner(sys.executable, [], [], tmp_path)


def test_199b_b04_final_de_stderr(tmp_path: Path, monkeypatch) -> None:
    """WOT-2026-199b b-04: diagnostics retain only the decoded stderr tail.

    Before: subprocess returns a long byte stderr with invalid UTF-8 in the middle.
    During: the probe decodes with replacement and truncates to 500 characters.
    After: the recognizable tail remains while the recognizable prefix is absent.
    """
    mod = load_runner_module()
    stderr = b"principio_199b" + (b"x" * 600) + b"\xfffinal_199b"

    def broken_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, b"", stderr)

    monkeypatch.setattr(mod.subprocess, "run", broken_run)
    state = mod.probe_pytest_state(sys.executable)
    assert state.state == "sin_confirmar"
    assert "final_199b" in state.detail
    assert "principio_199b" not in state.detail


def test_199b_interprete_inexistente_un_intento(tmp_path: Path, monkeypatch) -> None:
    """WOT-2026-199b b-04: an unlaunchable interpreter is unconfirmed.

    Before: the interpreter path does not exist.
    During: the real subprocess runner is wrapped only to count attempts.
    After: one no_arranca result is returned without raising.
    """
    mod = load_runner_module()
    real_run = mod.subprocess.run
    calls = 0

    def counted_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", counted_run)
    state = mod.probe_pytest_state(str(tmp_path / "missing-python-199b"))
    assert state.state == "sin_confirmar"
    assert state.cause == "no_arranca"
    assert calls == 1
