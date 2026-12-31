"""Tests for the safe pytest runner argument contract."""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest

from tests._process_probe import consulta_de_pid_sin_prisa


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"
SELECTION_PATH = PROJECT_ROOT / "scripts" / "test_selection.py"


def _make_dangling_directory_link(link: Path, target: Path) -> bool:
    """Create a directory link, leaving the caller to remove its target.

    Before: ``target`` exists and ``link`` does not.
    During: create a real directory symlink, or a Windows junction fallback.
    After: return whether the link was created successfully.
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    result = subprocess.run(
        [os.environ["COMSPEC"], "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _remove_directory_link(link: Path) -> None:
    """Remove a directory symlink or junction created by the fixture."""
    if os.name == "nt":
        subprocess.run(
            [os.environ["COMSPEC"], "/c", "rmdir", str(link)],
            capture_output=True,
            check=False,
        )
    else:
        link.unlink(missing_ok=True)


def _load_conftest():
    """Load tests/conftest.py as a module to reuse REAL_SYSTEM_TEMP.

    pytest loads conftest as a plugin but not under an importable ``conftest``
    name from a sibling package, so resolve it by path (reusing an
    already-loaded instance from sys.modules when present).
    """
    for mod in sys.modules.values():
        if getattr(mod, "__file__", None) == str(
            PROJECT_ROOT / "tests" / "conftest.py"
        ):
            return mod
    spec = importlib.util.spec_from_file_location(
        "_conftest_under_test", PROJECT_ROOT / "tests" / "conftest.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_conftest_import_removes_repo_identity_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """c-02: importing conftest removes only repo-substituting variables."""
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_IMPLICIT_WORK_TREE",
    ):
        monkeypatch.setenv(name, "foreign-repository")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "ceiling")

    spec = importlib.util.spec_from_file_location(
        "_conftest_sanitization_under_test",
        PROJECT_ROOT / "tests" / "conftest.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_IMPLICIT_WORK_TREE",
    ):
        present = name in os.environ
        assert not present, name
    assert os.environ["GIT_CONFIG_COUNT"] == "1"
    assert os.environ["GIT_CONFIG_KEY_0"] == "core.bare"
    assert os.environ["GIT_CONFIG_VALUE_0"] == "true"
    assert os.environ["GIT_CEILING_DIRECTORIES"] == "ceiling"


# WOT-2026-022g: every runner instance loaded during the test session gets its
# write-path constants redirected to a per-session tmp dir by the autouse fixture
# below. This registry lets the fixture reach instances created AFTER it ran
# (load_runner_module is called inside test bodies, not at collection time).
_LOADED_RUNNERS: list = []
_RUN_HISTORY_REDIRECT: dict = {}


def load_runner_module():
    spec = importlib.util.spec_from_file_location("run_pytest_safe", RUNNER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # WOT-2026 (coordinacion cross-worktree): register before exec, same reason
    # as load_selection_module: the runner now declares @dataclass classes
    # (CrossWorktreeHolder / CrossWorktreeLockResult) under
    # `from __future__ import annotations`, and CPython 3.10's dataclasses
    # resolves string annotations via sys.modules.get(cls.__module__) --
    # without the entry the class creation crashes with
    # AttributeError: 'NoneType' object has no attribute '__dict__'.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # WOT-2026-109a: the two machine-contention probes (a 0.3 s CPU window and a
    # PowerShell process listing, ~0.9 s together) ran inside every in-process
    # main() harness below -- about 10 s added to a suite this family exists to
    # shorten. These harnesses test orchestration, not the probes, so they get
    # inert probes; the REAL probes are exercised (no mocks) by
    # test_run_pytest_safe_telemetry_109a.py, which imports the module directly.
    module._probe_cpu_load = lambda window_s=0.3: (None, [])
    module._probe_foreign_pytest = lambda: (None, [])
    module._probe_sleep_ac = lambda: (0, [])
    # Existing main() harnesses exercise post-suite bookkeeping with synthetic
    # non-Git roots. The mandatory gate has dedicated tests below; keep these
    # legacy harnesses focused by disabling only the lane predicate here.
    module._canonical_suite_gate_applies = lambda args: False
    # Legacy main() harnesses must not execute the informative preflight's
    # nested pytest discovery. Dedicated preflight tests override this seam
    # explicitly when they exercise the report itself.
    module.emit_suite_preflight_report = lambda *_a, **_k: {
        "present": False,
        "info": "preflight informativo desactivado en el harness de main() (WOT-2026-370h)",
    }
    # WOT-2026-022g: structural anti-contamination. If the autouse fixture has
    # installed a redirect, EVERY freshly loaded runner points its run-history /
    # last-run write paths at the per-test tmp. A new harness that calls main()
    # and forgets to monkeypatch RUN_HISTORY_JSONL no longer pollutes the real
    # runtime file: the default is already isolated.
    if _RUN_HISTORY_REDIRECT:
        module.RUN_HISTORY_JSONL = _RUN_HISTORY_REDIRECT["run_history"]
        module.LAST_RUN_JSON = _RUN_HISTORY_REDIRECT["last_run_json"]
        module.LAST_RUN_LOG = _RUN_HISTORY_REDIRECT["last_run_log"]
        # WOT-2026 (coordinacion cross-worktree): same structural barrier,
        # same reason. Without this redirect, EVERY in-process main() harness
        # would try to acquire the REAL shared lock under the repo's git
        # common dir -- and while another session's canonical suite is in
        # flight, the fail-closed default would make those harnesses exit 75
        # instead of testing anything (contamination + false-red on a live
        # sibling). Freshly loaded runners point the cross-worktree lock at
        # the per-session tmp like the telemetry paths.
        module.CROSS_WORKTREE_LOCK_DIR = _RUN_HISTORY_REDIRECT["cross_lock_dir"]
        module.CROSS_WORKTREE_LOCK_FILE = _RUN_HISTORY_REDIRECT["cross_lock_file"]
        module.RELEVO_LOCK_FILE = _RUN_HISTORY_REDIRECT["relevo_lock_file"]
        module.RELEVO_SUITE_MUTEX = _RUN_HISTORY_REDIRECT["relevo_suite_mutex"]
        module.CROSS_WORKTREE_ADMISSION_JSONL = _RUN_HISTORY_REDIRECT["cross_admission"]
        # WOT-2026-370i: same structural barrier for the new telemetry tree
        # (persist_run_telemetry writes junit.xml/telemetry.json under
        # TELEMETRY_DIR from main()'s finally block). Without this, a
        # harness that runs a real pytest subprocess with run_dir populated
        # persists telemetry under the REAL repo runtime even though the
        # other write paths above are already isolated.
        module.TELEMETRY_DIR = _RUN_HISTORY_REDIRECT["telemetry_dir"]
    _LOADED_RUNNERS.append(module)
    return module


@pytest.fixture(autouse=True)
def _isolate_run_history(tmp_path):
    """WOT-2026-022g: redirect RUN_HISTORY_JSONL / LAST_RUN_JSON / LAST_RUN_LOG of
    EVERY runner instance to a per-test tmp dir, so no main() can write the real
    runtime telemetry file even if its harness forgets the manual monkeypatch.

    This turns the anti-contamination invariant from DISCIPLINE (5 scattered
    manual patches) into a STRUCTURAL BARRIER. Tests may still override these
    paths explicitly; this only changes the DEFAULT from "the real file" to "an
    isolated tmp".
    """
    base = tmp_path / "_run_history_isolation" / ".agent" / "runtime" / "pytest-safe"
    base.mkdir(parents=True, exist_ok=True)
    _RUN_HISTORY_REDIRECT.clear()
    _RUN_HISTORY_REDIRECT.update(
        {
            "run_history": base / "run_history.jsonl",
            "last_run_json": base / "last-run.json",
            "last_run_log": base / "last-run.log",
            # WOT-2026 (coordinacion cross-worktree): isolate the shared lock
            # too (see load_runner_module for the reason). acquire_cross_worktree_lock
            # creates the dir itself, so it does not need to pre-exist here.
            "cross_lock_dir": base / "agent-runtime",
            "cross_lock_file": base / "agent-runtime" / "pytest-canonical.lock",
            "relevo_lock_file": base / "agent-runtime" / "relevo.lock",
            "relevo_suite_mutex": base / "agent-runtime" / "relevo_suite.mutex",
            "cross_admission": base / "cross_worktree_admission.jsonl",
            # WOT-2026-370i: isolate the telemetry tree persist_run_telemetry
            # writes to from main()'s finally block (see load_runner_module).
            "telemetry_dir": base / "telemetry",
        }
    )
    # Redirect any runner already loaded during THIS test (rare: load happens in
    # the body, but be safe).
    for mod in _LOADED_RUNNERS:
        mod.RUN_HISTORY_JSONL = _RUN_HISTORY_REDIRECT["run_history"]
        mod.LAST_RUN_JSON = _RUN_HISTORY_REDIRECT["last_run_json"]
        mod.LAST_RUN_LOG = _RUN_HISTORY_REDIRECT["last_run_log"]
        mod.CROSS_WORKTREE_LOCK_DIR = _RUN_HISTORY_REDIRECT["cross_lock_dir"]
        mod.CROSS_WORKTREE_LOCK_FILE = _RUN_HISTORY_REDIRECT["cross_lock_file"]
        mod.RELEVO_LOCK_FILE = _RUN_HISTORY_REDIRECT["relevo_lock_file"]
        mod.RELEVO_SUITE_MUTEX = _RUN_HISTORY_REDIRECT["relevo_suite_mutex"]
        mod.CROSS_WORKTREE_ADMISSION_JSONL = _RUN_HISTORY_REDIRECT["cross_admission"]
        mod.TELEMETRY_DIR = _RUN_HISTORY_REDIRECT["telemetry_dir"]
    yield
    _LOADED_RUNNERS.clear()
    _RUN_HISTORY_REDIRECT.clear()


def load_selection_module():
    spec = importlib.util.spec_from_file_location("test_selection", SELECTION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass can resolve cls.__module__.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_default_args_are_reported_as_default_discovery() -> None:
    runner = load_runner_module()

    assert runner.pytest_args_mode([]) == runner.DEFAULT_ARGS_MODE
    assert runner.pytest_args_mode(["--"]) == runner.DEFAULT_ARGS_MODE
    assert runner.default_test_target() == "tests/"


def test_default_pytest_args_keep_quiet_for_canonical_xml_output() -> None:
    """The canonical ``-q`` suppresses pytest's generated-XML announcement."""
    runner = load_runner_module()

    assert "-q" in runner.DEFAULT_PYTEST_ARGS


def test_explicit_args_are_not_reported_as_default_discovery() -> None:
    runner = load_runner_module()

    assert runner.pytest_args_mode(["--", "tests"]) == runner.EXPLICIT_ARGS_MODE
    assert runner.pytest_args_mode(["tests/unit"]) == runner.EXPLICIT_ARGS_MODE


def test_canonical_suite_warning_covers_close_order_and_state_leak_triage() -> None:
    runner = load_runner_module()

    warning = runner.canonical_suite_warning("all", runner.DEFAULT_ARGS_MODE)

    assert warning is not None
    assert warning.count("AVISO") == 1
    assert "K -> L1 -> PS -> S" in warning
    assert "close_pipeline.py" in warning
    assert "bisec" in warning.lower()
    assert "sospechoso-previo + afectado" in warning
    assert "antes de relanzar" in warning
    assert all(
        term not in warning.lower() for term in ("carga", "cpu", "antivirus", "memoria")
    )


@pytest.mark.parametrize(
    ("level", "args_mode"),
    [("unit", "default_discovery"), ("all", "explicit_args")],
)
def test_noncanonical_lanes_receive_no_suite_warning(
    level: str, args_mode: str
) -> None:
    runner = load_runner_module()

    assert runner.canonical_suite_warning(level, args_mode) is None


def test_main_keeps_real_pytest_rc_when_warning_helper_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = load_runner_module()

    def fail_while_building_warning(level: str, args_mode: str) -> str:
        raise RuntimeError("synthetic warning construction failure")

    monkeypatch.setattr(runner, "canonical_suite_warning", fail_while_building_warning)
    harness = TestFailedTestIdsInSummary()
    data = harness._stub_main(
        runner,
        tmp_path,
        monkeypatch,
        stream_return=(1, ["tests/test_red.py::test_red"], [], False),
    )

    captured = capsys.readouterr()
    assert data["exit_code"] == 1
    assert "NO_VERIFICABLE" in captured.err


def test_canonical_suite_warning_does_not_change_success_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = load_runner_module()
    harness = TestFailedTestIdsInSummary()

    data = harness._stub_main(
        runner,
        tmp_path,
        monkeypatch,
        stream_return=(0, [], [], False),
    )

    capsys.readouterr()
    assert data["exit_code"] == 0
    assert data["status"] == "finished"
    assert data["tested_commit_sha"] == "abc123"


def test_main_prints_canonical_suite_warning_on_default_discovery_all_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mutant that silences the print call must fail this test (b-05)."""
    runner = load_runner_module()
    harness = TestFailedTestIdsInSummary()

    harness._stub_main(
        runner,
        tmp_path,
        monkeypatch,
        stream_return=(0, [], [], False),
        argv=["run_pytest_safe.py", "--level", "all"],
    )

    captured = capsys.readouterr()
    assert "K -> L1 -> PS -> S" in captured.err
    assert "[pytest-safe] AVISO" in captured.err


def _write_junit_xml(path: Path, cases: str, *, failures: int, errors: int) -> None:
    path.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="synthetic" tests="4" failures="{failures}" errors="{errors}">
{cases}
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )


def test_junit_parser_reconstructs_all_supported_node_ids(tmp_path: Path) -> None:
    """The XML parser preserves class boundaries and parameter dots."""
    runner = load_runner_module()
    for relative in (
        "tests/test_functions.py",
        "tests/test_class_and_param.py",
        "tests/test_collect_error.py",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    cases = """
    <testcase classname="tests.test_functions" name="test_call_fails">
      <failure message="assert 1 == 2">E   AssertionError: assert 1 == 2</failure>
    </testcase>
    <testcase classname="tests.test_class_and_param.TestFoo" name="test_method_fails">
      <error message="RuntimeError: setup boom">E   RuntimeError: setup boom</error>
    </testcase>
    <testcase classname="tests.test_functions" name="test_param_fails[a.b.c]">
      <failure message="assert False">E   AssertionError: assert False</failure>
    </testcase>
    <testcase classname="" name="tests.test_collect_error">
      <error message="collection failure">E   ModuleNotFoundError: No module named 'missing'</error>
    </testcase>
"""
    report = tmp_path / "junit.xml"
    _write_junit_xml(report, cases, failures=2, errors=2)

    result = runner._parse_junit_report(
        report,
        project_root=tmp_path,
        failed_count=2,
        errors=2,
    )

    assert result["failed_test_ids"] == [
        "tests/test_functions.py::test_call_fails",
        "tests/test_functions.py::test_param_fails[a.b.c]",
    ]
    assert result["error_test_ids"] == [
        "tests/test_class_and_param.py::TestFoo::test_method_fails",
        "tests/test_collect_error.py",
    ]
    assert result["failure_details"] == {
        "tests/test_functions.py::test_call_fails": {
            "tipo": "AssertionError",
            "firma": "assert 1 == 2",
        },
        "tests/test_functions.py::test_param_fails[a.b.c]": {
            "tipo": "AssertionError",
            "firma": "assert False",
        },
        "tests/test_class_and_param.py::TestFoo::test_method_fails": {
            "tipo": "RuntimeError",
            "firma": "setup boom",
        },
        "tests/test_collect_error.py": {
            "tipo": "ModuleNotFoundError",
            "firma": "No module named 'missing'",
        },
    }
    assert result["enumeration_status"] == "complete"


def test_370t_a_red_case_is_not_hidden_by_another_with_other_bars(
    tmp_path: Path,
) -> None:
    """Before: two cases of one test differ only in their bars; the first fails.
    During: read their results for the seal and for the list of red tests.
    After: both keep their result, and the red one has the same name in both.
    """
    runner = load_runner_module()
    target = tmp_path / "tests" / "test_bars.py"
    target.parent.mkdir()
    target.write_text("", encoding="utf-8")
    report = tmp_path / "junit.xml"
    cases = """
    <testcase classname="tests.test_bars" name="test_t[reports\\\\]">
      <failure message="assert 0">E   AssertionError: assert 0</failure>
    </testcase>
    <testcase classname="tests.test_bars" name="test_t[reports//]" />
"""
    _write_junit_xml(report, cases, failures=1, errors=0)

    _xml, names, statuses = runner._sanitized_junit_payload(report, tmp_path)
    red = runner._parse_junit_report(
        report, project_root=tmp_path, failed_count=1, errors=0
    )["failed_test_ids"]

    assert red == ["tests/test_bars.py::test_t[reports\\\\]"]
    assert statuses == {
        red[0]: "failed",
        "tests/test_bars.py::test_t[reports//]": "passed",
    }
    assert names == sorted(statuses)


@pytest.mark.parametrize("contents", ["", "<testsuites><testsuite>"])
def test_junit_parser_is_fail_closed_for_missing_or_truncated_xml(
    tmp_path: Path, contents: str
) -> None:
    """A missing or malformed report cannot produce an apparently complete run."""
    runner = load_runner_module()
    report = tmp_path / "junit.xml"
    if contents:
        report.write_text(contents, encoding="utf-8")

    result = runner._parse_junit_report(
        report,
        project_root=tmp_path,
        failed_count=1,
        errors=1,
    )

    assert result["enumeration_status"] == "incomplete"
    assert result["failed_test_ids"] == []
    assert result["error_test_ids"] == []
    assert result["failure_details"] == {}


def test_junit_parser_is_fail_closed_when_valid_xml_underenumerates(
    tmp_path: Path,
) -> None:
    """A parseable report with too few results still fails closed."""
    runner = load_runner_module()
    test_file = tmp_path / "tests" / "test_underenumerated.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("", encoding="utf-8")
    report = tmp_path / "junit.xml"
    _write_junit_xml(
        report,
        """
    <testcase classname="tests.test_underenumerated" name="test_one">
      <failure message="AssertionError: one">E   AssertionError: one</failure>
    </testcase>
""",
        failures=1,
        errors=0,
    )

    result = runner._parse_junit_report(
        report,
        project_root=tmp_path,
        failed_count=2,
        errors=0,
    )

    assert result["enumeration_status"] == "incomplete"
    assert result["failed_test_ids"] == []
    assert result["error_test_ids"] == []
    assert result["failure_details"] == {}


def test_junit_parser_re_reads_type_for_each_run(tmp_path: Path) -> None:
    """The same node-id gets details from the XML of the current run."""
    runner = load_runner_module()
    test_file = tmp_path / "tests" / "test_same_id.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("", encoding="utf-8")
    report = tmp_path / "junit.xml"

    for exception_type in ("AssertionError", "TypeError"):
        _write_junit_xml(
            report,
            f'''\n    <testcase classname="tests.test_same_id" name="test_same_id">
      <failure message="{exception_type}: changed">E   {exception_type}: changed</failure>
    </testcase>\n''',
            failures=1,
            errors=0,
        )
        result = runner._parse_junit_report(
            report,
            project_root=tmp_path,
            failed_count=1,
            errors=0,
        )
        assert (
            result["failure_details"]["tests/test_same_id.py::test_same_id"]["tipo"]
            == exception_type
        )


def test_select_test_runner_injects_junit_xml_without_changing_pytest_args(
    tmp_path: Path,
) -> None:
    """The XML flags belong to the final command, not normalized user args."""
    runner = load_runner_module()
    pytest_args = ["tests", "-q", "-p", "no:cacheprovider"]

    command, selected_runner = runner.select_test_runner(
        sys.executable,
        pytest_args,
        [],
        tmp_path / "run",
        _probe=True,
    )

    assert selected_runner == "pytest"
    assert pytest_args == ["tests", "-q", "-p", "no:cacheprovider"]
    assert f"--junitxml={tmp_path / 'run' / 'junit.xml'}" in command
    assert "--override-ini=junit_family=legacy" in command


@pytest.mark.parametrize(
    (
        "case_name",
        "source",
        "expected_failed",
        "expected_errors",
        "expected_type",
        "expected_node_id",
    ),
    [
        (
            "call",
            "def test_call_fails():\n    assert 1 == 2\n",
            1,
            0,
            "AssertionError",
            "tests/test_call.py::test_call_fails",
        ),
        (
            "setup",
            """import pytest

@pytest.fixture
def boom():
    raise RuntimeError("setup boom")

def test_setup(boom):
    pass
""",
            0,
            1,
            "RuntimeError",
            "tests/test_setup.py::test_setup",
        ),
        (
            "teardown",
            """import pytest

@pytest.fixture
def boom():
    yield
    raise RuntimeError("teardown boom")

def test_teardown(boom):
    pass
""",
            0,
            1,
            "RuntimeError",
            "tests/test_teardown.py::test_teardown",
        ),
        (
            "collect",
            "import missing_module_for_junit_parser\n",
            0,
            1,
            "ModuleNotFoundError",
            "tests/test_collect.py",
        ),
    ],
)
def test_real_pytest_junit_results_are_enumerated(
    tmp_path: Path,
    monkeypatch,
    case_name: str,
    source: str,
    expected_failed: int,
    expected_errors: int,
    expected_type: str,
    expected_node_id: str,
) -> None:
    """Real pytest output supplies each failure phase and its exception type."""
    runner = load_runner_module()
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p no:cacheprovider -rs\n",
        encoding="utf-8",
    )
    test_file = tests_dir / f"test_{case_name}.py"
    test_file.write_text(source, encoding="utf-8")
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setattr(
        runner,
        "LAST_RUN_LOG",
        tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.log",
    )
    runner.LAST_RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
    run_dir = tmp_path / "run"
    command, selected_runner = runner.select_test_runner(
        sys.executable,
        ["tests", "-q", "-p", "no:cacheprovider"],
        [],
        run_dir,
        _probe=True,
    )
    assert selected_runner == "pytest"

    exit_code, _stream_failed, _stream_errors, timed_out = runner.stream_pytest(command)
    assert exit_code != 0
    assert timed_out is False
    result = runner._parse_junit_report(
        run_dir / "junit.xml",
        project_root=tmp_path,
        failed_count=expected_failed,
        errors=expected_errors,
    )

    assert result["enumeration_status"] == "complete"
    assert len(result["failed_test_ids"]) == expected_failed
    assert len(result["error_test_ids"]) == expected_errors
    ids = result["failed_test_ids"] + result["error_test_ids"]
    assert ids == [expected_node_id]
    assert result["failure_details"][ids[0]]["tipo"] == expected_type
    log_lines = runner.LAST_RUN_LOG.read_text(encoding="utf-8").splitlines()
    assert "generated xml file:" not in "\n".join(log_lines)
    assert not any(line.startswith(("FAILED ", "ERROR ")) for line in log_lines)


def test_explicit_pytest_xml_adds_only_generated_file_line(
    tmp_path: Path, monkeypatch
) -> None:
    """Explicit args expose pytest's one XML announcement without -q."""
    runner = load_runner_module()
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -p no:cacheprovider -rs\n",
        encoding="utf-8",
    )
    (tests_dir / "test_ok.py").write_text(
        "def test_ok():\n    pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setattr(
        runner,
        "LAST_RUN_LOG",
        tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.log",
    )
    runner.LAST_RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
    command, selected_runner = runner.select_test_runner(
        sys.executable,
        ["tests"],
        [],
        tmp_path / "run",
        _probe=True,
    )

    exit_code, _failed, _errors, timed_out = runner.stream_pytest(command)
    log_lines = runner.LAST_RUN_LOG.read_text(encoding="utf-8").splitlines()

    assert selected_runner == "pytest"
    assert exit_code == 0
    assert timed_out is False
    assert sum("generated xml file:" in line for line in log_lines) == 1
    assert not any(line.startswith(("FAILED ", "ERROR ")) for line in log_lines)


def test_main_persists_xml_ids_instead_of_stream_ids(
    tmp_path: Path, monkeypatch
) -> None:
    """The main path uses this run's XML and keeps details dict-shaped."""
    runner = load_runner_module()
    agent_dir = tmp_path / ".agent"
    last_run_json = agent_dir / "runtime" / "pytest-safe" / "last-run.json"
    last_run_log = agent_dir / "runtime" / "pytest-safe" / "last-run.log"
    run_dir = tmp_path / "run"
    test_file = tmp_path / "tests" / "test_from_xml.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(runner, "_AGENT_DIR", agent_dir)
    monkeypatch.setattr(runner, "LAST_RUN_JSON", last_run_json)
    monkeypatch.setattr(runner, "LAST_RUN_LOG", last_run_log)
    monkeypatch.setattr(runner, "RUN_HISTORY_JSONL", agent_dir / "history.jsonl")
    monkeypatch.setattr(runner, "make_run_dir", lambda: run_dir)
    monkeypatch.setattr(runner, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(runner, "_delivery_head_sha", lambda: "abc123")
    monkeypatch.setattr(runner, "acquire_lock", lambda force_unlock=False: {})
    monkeypatch.setattr(runner, "release_lock", lambda: None)
    monkeypatch.setattr(runner, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda force_parallel, wait_lock, **kwargs: (
            None,
            runner.CrossWorktreeLockResult(acquired=True),
        ),
    )
    monkeypatch.setattr(
        runner, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(runner, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(runner, "check_canonical_state_leak", lambda snapshot: [])
    state = SimpleNamespace(head="abc123", status="", head_reflog_len=0)
    monkeypatch.setattr(runner, "_invariant_capture_state", lambda *a, **k: state)
    monkeypatch.setattr(runner, "_invariant_verify_unchanged", lambda *a, **k: None)
    monkeypatch.setattr(
        runner,
        "_start_clock_gap_monitor",
        lambda level: SimpleNamespace(stop=lambda: None),
    )
    monkeypatch.setattr(runner, "append_run_history", lambda summary: None)
    monkeypatch.setattr(runner, "emit_suite_regression_report", lambda: None)

    def fake_stream(command):
        xml_path = Path(
            next(
                arg.split("=", 1)[1] for arg in command if arg.startswith("--junitxml=")
            )
        )
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        _write_junit_xml(
            xml_path,
            """
    <testcase classname="tests.test_from_xml" name="test_from_xml">
      <failure message="AssertionError: from xml">E   AssertionError: from xml</failure>
    </testcase>
""",
            failures=1,
            errors=0,
        )
        last_run_log.parent.mkdir(parents=True, exist_ok=True)
        last_run_log.write_text("1 failed in 0.1s\n", encoding="utf-8")
        return 1, ["tests/wrong.py::stream_id"], [], False

    monkeypatch.setattr(runner, "stream_pytest", fake_stream)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--allow-full-unit",
            "legacy XML harness",
            "--",
            "tests",
        ],
    )

    assert runner.main() == 1
    result = json.loads(last_run_json.read_text(encoding="utf-8"))
    assert result["failed_test_ids"] == ["tests/test_from_xml.py::test_from_xml"]
    assert result["error_test_ids"] == []
    assert result["failure_details"] == {
        "tests/test_from_xml.py::test_from_xml": {
            "tipo": "AssertionError",
            "firma": "from xml",
        }
    }
    assert result["enumeration_status"] == "complete"


# WOT-2026-010l: focal diff-driven test selector barriers.


def _make_run_fn(porcelain_z: str | None):
    """Return a fake subprocess.run yielding the given porcelain -z stdout.

    Passing ``None`` simulates ``git`` not being available (FileNotFoundError),
    which is how the scope-gate seam signals "diff cannot be read".
    """

    def run_fn(cmd, **kwargs):
        if porcelain_z is None:
            raise FileNotFoundError("git")

        class _Result:
            stdout = porcelain_z

        return _Result()

    return run_fn


def _porcelain(*paths: str) -> str:
    # ``git status --porcelain -z`` separates entries with NUL; each entry is
    # "XY <path>" and the stream is NUL-terminated.
    return "".join(f" M {p}\0" for p in paths)


def _repo_with_git(tmp_path: Path) -> Path:
    repo = tmp_path / "motor"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "test_run_pytest_safe.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "test_pre_handoff_guard.py").write_text(
        "def test_y():\n    assert True\n", encoding="utf-8"
    )
    (repo / "scripts").mkdir()
    return repo


def test_selector_git_failure_falls_open(tmp_path: Path) -> None:
    """Barrier: git diff fails -> fallback to canonical suite, auditable reason."""
    sel = load_selection_module()
    repo = _repo_with_git(tmp_path)
    result = sel.select_focal_tests(
        project_root=repo, motor_root=repo, run_fn=_make_run_fn(None)
    )
    assert result.is_fallback
    assert result.reason.startswith("no_diff_available")
    assert result.tests == []


@pytest.mark.parametrize("structural", ["pyproject.toml", "pytest.ini", ".agent/x.py"])
def test_selector_structural_change_falls_open(tmp_path: Path, structural: str) -> None:
    """Barrier: a structural file change -> fallback to canonical suite."""
    sel = load_selection_module()
    repo = _repo_with_git(tmp_path)
    run_fn = _make_run_fn(_porcelain(structural))
    result = sel.select_focal_tests(project_root=repo, motor_root=repo, run_fn=run_fn)
    assert result.is_fallback
    assert result.reason.startswith("structural_change")


def test_selector_unmapped_change_falls_open(tmp_path: Path) -> None:
    """Barrier: a change with no safe test mapping -> fallback."""
    sel = load_selection_module()
    repo = _repo_with_git(tmp_path)
    # A scripts module whose stem matches no test file under tests/.
    run_fn = _make_run_fn(_porcelain("scripts/nonexistent_module.py"))
    result = sel.select_focal_tests(project_root=repo, motor_root=repo, run_fn=run_fn)
    assert result.is_fallback
    assert result.reason.startswith("no_safe_mapping")


def test_selector_empty_diff_falls_open(tmp_path: Path) -> None:
    """Barrier: empty diff -> fallback to canonical suite."""
    sel = load_selection_module()
    repo = _repo_with_git(tmp_path)
    result = sel.select_focal_tests(
        project_root=repo, motor_root=repo, run_fn=_make_run_fn("")
    )
    assert result.is_fallback
    assert result.reason.startswith("empty_diff")


def test_selector_safe_subset_is_reproducible(tmp_path: Path) -> None:
    """Positive: a changed test file and a scripts/<name>.py map to a subset."""
    sel = load_selection_module()
    repo = _repo_with_git(tmp_path)
    run_fn = _make_run_fn(
        _porcelain(
            "tests/test_pre_handoff_guard.py",
            "scripts/run_pytest_safe.py",
        )
    )
    result = sel.select_focal_tests(project_root=repo, motor_root=repo, run_fn=run_fn)
    assert result.is_subset
    # Reproducible (sorted) and includes both the changed test and the
    # name-mapped test for scripts/run_pytest_safe.py.
    assert result.tests == sorted(result.tests)
    assert "tests/test_pre_handoff_guard.py" in result.tests
    assert "tests/unit/test_run_pytest_safe.py" in result.tests
    # Re-running yields the identical subset.
    again = sel.select_focal_tests(project_root=repo, motor_root=repo, run_fn=run_fn)
    assert again.tests == result.tests


def test_runner_resolve_focal_args_uses_real_selector() -> None:
    """resolve_focal_args wires the real selector against the live repo diff.

    It must return a (list, reason) tuple and never raise; whatever the live
    working tree looks like, an unsafe/empty resolution falls open (empty list
    + reason) rather than pass-opening silently.
    """
    runner = load_runner_module()
    extra, reason = runner.resolve_focal_args([])
    assert isinstance(extra, list)
    # Invariant: a subset (non-empty extra, reason None) XOR a fallback
    # (empty extra, reason set). Never both empty-and-no-reason (silent
    # pass-open) nor both populated.
    if extra:
        assert reason is None
    else:
        assert reason is not None


def test_unit_selector_contract_recognizes_only_focal_targets() -> None:
    """WOT-2026-505: classify real selectors, not arbitrary pytest flags."""
    runner = load_runner_module()

    assert runner.has_valid_test_selector(["--", "tests/unit/test_run_pytest_safe.py"])
    assert runner.has_valid_test_selector(
        ["--", "tests/unit/test_run_pytest_safe.py::test_name"]
    )
    assert runner.has_valid_test_selector(["--", "tests/unit"])
    assert runner.has_valid_test_selector(["--", "-k", "selector expression"])
    assert runner.has_valid_test_selector(["--", "-kselector"])

    for args in ([], ["-q"], ["--tb=short"], ["tests"], ["tests/"]):
        assert not runner.has_valid_test_selector(["--", *args])


def test_unit_barrier_rejects_non_selectors_before_lock(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """WOT-2026-505: invalid unit invocations cannot touch shared state."""
    runner = load_runner_module()
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(runner, "PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", root)
    monkeypatch.setattr(runner, "_AGENT_DIR", root / ".agent")
    base = root / ".agent" / "runtime" / "pytest-safe"
    last_run = base / "last-run.json"
    history = base / "run_history.jsonl"
    calls: list[str] = []
    monkeypatch.setattr(runner, "LAST_RUN_JSON", last_run)
    monkeypatch.setattr(runner, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(
        runner, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(
        runner, "ensure_cross_worktree_slot", lambda **_: calls.append("cross")
    )
    monkeypatch.setattr(runner, "acquire_lock", lambda **_: calls.append("lock"))
    monkeypatch.setattr(runner, "make_run_dir", lambda: calls.append("run_dir"))

    for extra in ([], ["-q"], ["--tb=short"], ["tests"], ["tests/"]):
        calls.clear()
        monkeypatch.setattr(
            sys, "argv", ["run_pytest_safe.py", "--level", "unit", "--", *extra]
        )
        assert runner.main() == 2
        assert calls == []
        assert not last_run.exists()
        assert not history.exists()

    error_output = capsys.readouterr().err
    assert "-- <ficheros de test>" in error_output
    assert "--allow-full-unit <MOTIVO>" in error_output

    monkeypatch.setattr(runner, "resolve_focal_args", lambda _: ([], "diff fallback"))
    monkeypatch.setattr(
        sys, "argv", ["run_pytest_safe.py", "--level", "unit", "--select-from-diff"]
    )
    calls.clear()
    assert runner.main() == 2
    assert calls == []

    monkeypatch.setattr(
        runner,
        "resolve_focal_args_from_range",
        lambda _: ([], "range fallback"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit", "--focal-range", "HEAD~1..HEAD"],
    )
    calls.clear()
    assert runner.main() == 2
    assert calls == []


def test_focal_resolution_result_controls_unit_barrier(
    tmp_path: Path, monkeypatch
) -> None:
    """WOT-2026-505: diff/range fallback is not a selector, subset is."""
    runner = load_runner_module()
    raw = ["--", "-q"]
    monkeypatch.setattr(runner, "resolve_focal_args", lambda _: ([], "fallback"))
    assert runner.resolve_effective_focal_args(
        raw, select_from_diff=True, focal_range=None
    ) == (
        raw,
        "fallback",
    )
    monkeypatch.setattr(
        runner,
        "resolve_focal_args",
        lambda _: (["tests/unit/test_run_pytest_safe.py"], None),
    )
    selected, reason = runner.resolve_effective_focal_args(
        raw, select_from_diff=True, focal_range=None
    )
    assert reason is None
    assert "tests/unit/test_run_pytest_safe.py" in selected

    monkeypatch.setattr(
        runner,
        "resolve_focal_args_from_range",
        lambda _: ([], "range fallback"),
    )
    selected, reason = runner.resolve_effective_focal_args(
        raw, select_from_diff=False, focal_range="HEAD~1..HEAD"
    )
    assert selected == raw
    assert reason == "range fallback"


def test_allow_full_unit_reason_is_recorded_and_empty_reason_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    """WOT-2026-505: explicit full-unit exceptions are auditable and non-empty."""
    runner = load_runner_module()
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(runner, "PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", root)
    monkeypatch.setattr(runner, "_AGENT_DIR", root / ".agent")
    base = root / ".agent" / "runtime" / "pytest-safe"
    monkeypatch.setattr(runner, "LAST_RUN_JSON", base / "last-run.json")
    monkeypatch.setattr(runner, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
    monkeypatch.setattr(
        runner, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda **_: (
            None,
            SimpleNamespace(
                acquired=True,
                holder=None,
                relevo_holder=None,
                forced_relevo_override=None,
            ),
        ),
    )
    monkeypatch.setattr(runner, "acquire_lock", lambda **_: {"pid": 1})
    monkeypatch.setattr(runner, "release_lock", lambda: None)
    monkeypatch.setattr(runner, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(runner, "make_run_dir", lambda: tmp_path / "run-not-created")
    monkeypatch.setattr(runner, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        runner, "select_test_runner", lambda *args, **kwargs: (["fake"], "unittest")
    )
    monkeypatch.setattr(runner, "stream_pytest", lambda _: (0, [], [], False))
    monkeypatch.setattr(runner, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(runner, "check_canonical_state_leak", lambda _: [])
    monkeypatch.setattr(runner, "_delivery_head_sha", lambda: "sha505")
    monkeypatch.setattr(runner, "_collect_environment", lambda: {})
    monkeypatch.setattr(runner, "_apply_sleep_preflight", lambda *args: None)
    monkeypatch.setattr(runner, "append_run_history", lambda _: None)
    monkeypatch.setattr(runner, "emit_suite_regression_report", lambda: None)
    monkeypatch.setattr(runner, "emit_suite_preflight_report", lambda *_: None)
    monkeypatch.setattr(
        runner, "_invariant_capture_state", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner,
        "persist_run_telemetry",
        lambda *args, **kwargs: {"telemetry_status": "unavailable"},
    )

    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit", "--allow-full-unit", "  motivo  "],
    )
    assert runner.main() == 0
    summary = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
    assert summary["allow_full_unit_reason"] == "motivo"

    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit", "--allow-full-unit", "   "],
    )
    assert runner.main() == 2


def test_unit_dry_run_is_exempt_from_selector_barrier(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """WOT-2026-505 delta: dry-run bypasses selector rejection only."""
    runner = load_runner_module()
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(runner, "PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT", root)
    monkeypatch.setattr(runner, "_PROJECT_ROOT_BOOTSTRAP", root)
    monkeypatch.setattr(runner, "_AGENT_DIR", root / ".agent")
    base = root / ".agent" / "runtime" / "pytest-safe"
    monkeypatch.setattr(runner, "LAST_RUN_JSON", base / "last-run.json")
    monkeypatch.setattr(runner, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
    monkeypatch.setattr(
        runner, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda **_: (
            None,
            SimpleNamespace(
                acquired=True,
                holder=None,
                relevo_holder=None,
                forced_relevo_override=None,
            ),
        ),
    )
    monkeypatch.setattr(runner, "acquire_lock", lambda **_: {"pid": 1})
    monkeypatch.setattr(runner, "release_lock", lambda: None)
    monkeypatch.setattr(runner, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(runner, "make_run_dir", lambda: tmp_path / "run-not-created")
    monkeypatch.setattr(runner, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        runner, "select_test_runner", lambda *args, **kwargs: (["fake"], "unittest")
    )
    monkeypatch.setattr(runner, "stream_pytest", lambda _: (0, [], [], False))
    monkeypatch.setattr(runner, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(runner, "check_canonical_state_leak", lambda _: [])
    monkeypatch.setattr(runner, "_delivery_head_sha", lambda: "sha505-dry-run")
    monkeypatch.setattr(runner, "_collect_environment", lambda: {})
    monkeypatch.setattr(runner, "_apply_sleep_preflight", lambda *args: None)
    monkeypatch.setattr(runner, "append_run_history", lambda _: None)
    monkeypatch.setattr(runner, "emit_suite_regression_report", lambda: None)
    monkeypatch.setattr(runner, "emit_suite_preflight_report", lambda *_: None)
    monkeypatch.setattr(
        runner, "_invariant_capture_state", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        runner,
        "persist_run_telemetry",
        lambda *args, **kwargs: {"telemetry_status": "unavailable"},
    )

    monkeypatch.setattr(
        sys, "argv", ["run_pytest_safe.py", "--level", "unit", "--dry-run"]
    )
    assert runner.main() != 2
    assert "BLOQUEADO (exit 2)" not in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "unit"])
    assert runner.main() == 2


def test_selection_module_uses_scope_gate_seam_not_parallel_parser() -> None:
    """Anti-pattern guard: the selector must reuse get_changed_files, not a new
    git parser. It must not shell out to git directly."""
    source = SELECTION_PATH.read_text(encoding="utf-8")
    assert "scope_gate.get_changed_files" in source
    assert "subprocess" not in source
    assert '"git"' not in source


# WOT-2026-011e: opt-in xdist for an explicit unit subset, auditable fallback.


def test_xdist_enabled_for_explicit_unit_subset() -> None:
    """xdist runs only for level=unit + default discovery; reports workers."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("auto", "unit", mod.DEFAULT_ARGS_MODE)
    assert workers is not None and workers >= 2
    assert meta["enabled"] is True
    assert meta["workers"] == workers
    assert meta["fallback_reason"] is None


def test_xdist_explicit_worker_count() -> None:
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("4", "unit", mod.DEFAULT_ARGS_MODE)
    assert workers == 4
    assert meta["enabled"] is True


def test_xdist_not_requested_is_serial_backward_compat() -> None:
    """No flag -> serial, no xdist, backward compatible."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist(None, "unit", mod.DEFAULT_ARGS_MODE)
    assert workers is None
    assert meta["enabled"] is False
    assert meta["requested"] is False
    assert meta["fallback_reason"] == "not_requested"


def test_xdist_falls_back_to_serial_on_level_all() -> None:
    """The canonical close path (level=all) must NEVER parallelize."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("auto", "all", mod.DEFAULT_ARGS_MODE)
    assert workers is None
    assert meta["enabled"] is False
    assert "level=unit" in meta["fallback_reason"]


def test_xdist_loadfile_is_enabled_for_all_only_with_current_lane(
    tmp_path: Path,
) -> None:
    """k-d: explicit all-level files inside the lane enable loadfile."""
    mod = load_runner_module()
    path = tmp_path / "acceptance.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "protocol": "aligerado",
                "status": "accepted",
                "guarantees": {
                    "parallel_pass_repeated": {"passed": True, "runs": 2},
                    "serial_closing_suite": {"passed": True},
                    "collection_hash_matches_serial": {"passed": True},
                    "per_test_comparison": {"passed": True},
                    "worker_state_leak_detector": {"passed": True},
                    "worker_session_tmp_isolation": {"passed": True},
                },
                "parallel_lane": ["tests/unit/test_heavy.py"],
            }
        ),
        encoding="utf-8",
    )
    registry = mod.load_shard_acceptance_registry(path)
    workers, meta = mod.resolve_xdist(
        "2",
        "all",
        mod.EXPLICIT_ARGS_MODE,
        acceptance=registry,
        requested_files=["tests/unit/test_heavy.py"],
    )
    assert workers == 2
    assert meta["enabled"] is True
    assert meta["dist"] == "loadfile"
    assert meta["parallel_files"] == ["tests/unit/test_heavy.py"]


def test_xdist_loadfile_registered_default_discovery_stays_serial(
    tmp_path: Path,
) -> None:
    """k-f: all-level default discovery is always the serial close path."""
    mod = load_runner_module()
    path = tmp_path / "acceptance.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "protocol": "aligerado",
                "status": "accepted",
                "guarantees": {
                    "parallel_pass_repeated": {"passed": True, "runs": 2},
                    "serial_closing_suite": {"passed": True},
                    "collection_hash_matches_serial": {"passed": True},
                    "per_test_comparison": {"passed": True},
                    "worker_state_leak_detector": {"passed": True},
                    "worker_session_tmp_isolation": {"passed": True},
                },
                "parallel_lane": ["tests/unit/test_heavy.py"],
            }
        ),
        encoding="utf-8",
    )
    registry = mod.load_shard_acceptance_registry(path)
    workers, meta = mod.resolve_xdist(
        "2",
        "all",
        mod.DEFAULT_ARGS_MODE,
        acceptance=registry,
    )
    assert workers is None
    assert meta["enabled"] is False
    assert "default_discovery" in meta["fallback_reason"]


def test_xdist_loadfile_without_acceptance_registry_stays_serial() -> None:
    """k-f/d: the canonical all-level path remains serial by default."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("2", "all", mod.DEFAULT_ARGS_MODE)
    assert workers is None
    assert meta["enabled"] is False
    assert "level=unit" in meta["fallback_reason"]


def test_xdist_falls_back_on_non_default_discovery() -> None:
    """Explicit/focal args are not the unit subset -> serial fallback."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("auto", "unit", "explicit_args")
    assert workers is None
    assert meta["enabled"] is False
    assert "default-discovery" in meta["fallback_reason"]


def test_xdist_falls_back_on_invalid_value() -> None:
    """A bad worker value falls back to serial with an auditable reason, never crashes."""
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("abc", "unit", mod.DEFAULT_ARGS_MODE)
    assert workers is None
    assert meta["enabled"] is False
    assert "invalid" in meta["fallback_reason"]


def test_xdist_falls_back_on_too_few_workers() -> None:
    mod = load_runner_module()
    workers, meta = mod.resolve_xdist("1", "unit", mod.DEFAULT_ARGS_MODE)
    assert workers is None
    assert "needs >=2" in meta["fallback_reason"]


# CTL-2026-007b (Fase 2.4): the canonical suite must run with the delivery
# repo's interpreter so the destination's deps are present. These barriers fail
# under the pre-fix behavior (command always used sys.executable).


def _make_venv(root: Path) -> Path:
    """Create a fake Windows-layout venv python under root; return its path."""
    scripts = root / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    py = scripts / "python.exe"
    py.write_text("", encoding="utf-8")
    return py


def test_venv_python_finds_windows_layout(tmp_path: Path) -> None:
    mod = load_runner_module()
    py = _make_venv(tmp_path)
    assert mod._venv_python(tmp_path) == py


def test_venv_python_finds_posix_layout(tmp_path: Path) -> None:
    mod = load_runner_module()
    binp = tmp_path / ".venv" / "bin"
    binp.mkdir(parents=True)
    py = binp / "python"
    py.write_text("", encoding="utf-8")
    assert mod._venv_python(tmp_path) == py


def test_venv_python_absent_returns_none(tmp_path: Path) -> None:
    mod = load_runner_module()
    assert mod._venv_python(tmp_path) is None


def test_resolve_test_interpreter_prefers_destination_venv(tmp_path: Path) -> None:
    """When active root != motor and has a .venv, use the destination venv.

    Pre-fix the command always used sys.executable; this asserts the new
    selection so a regression back to sys.executable fails here.
    """
    mod = load_runner_module()
    destino = tmp_path / "destino"
    motor = tmp_path / "motor"
    destino.mkdir()
    motor.mkdir()
    venv_py = _make_venv(destino)

    mod._PROJECT_ROOT = destino
    mod._PROJECT_ROOT_BOOTSTRAP = motor
    assert mod.resolve_test_interpreter() == str(venv_py)
    assert mod.resolve_test_interpreter() != sys.executable


def test_resolve_test_interpreter_falls_back_to_sys_executable_for_motor(
    tmp_path: Path,
) -> None:
    """Single-repo/motor case (active == motor): keep sys.executable."""
    mod = load_runner_module()
    motor = tmp_path / "motor"
    motor.mkdir()
    mod._PROJECT_ROOT = motor
    mod._PROJECT_ROOT_BOOTSTRAP = motor
    assert mod.resolve_test_interpreter() == sys.executable


def test_resolve_test_interpreter_falls_back_when_destination_has_no_venv(
    tmp_path: Path,
) -> None:
    """Destination without a .venv falls back to sys.executable (legacy)."""
    mod = load_runner_module()
    destino = tmp_path / "destino"
    motor = tmp_path / "motor"
    destino.mkdir()
    motor.mkdir()
    mod._PROJECT_ROOT = destino
    mod._PROJECT_ROOT_BOOTSTRAP = motor
    assert mod.resolve_test_interpreter() == sys.executable


# =============================================================================
# WOT-2026-041h: the runner must DIAGNOSE an incomplete interpreter.
#
# Two branches of the same resolve_test_interpreter:
#   RAMA 1 (destination): interpreter without pytest -> "NO TESTS RAN" named the
#     SYMPTOM and hid the CAUSE. Fails closed (exit 5), so it stops the chain.
#   RAMA 2 (motor): `if active != motor` means the motor case falls to
#     sys.executable (:187), which may be the SYSTEM python without deps. Does
#     NOT fail closed -- measured cost ~1h with exit_code None / finished_at
#     None (= never finished, which is not the same as failed).
# =============================================================================


def test_041h_missing_pytest_diagnostic_names_interpreter_and_remedy(
    tmp_path: Path,
) -> None:
    """(a) RAMA 1: the message must name the interpreter, the cause and the fix.

    DoD is explicit: the output contains the interpreter PATH and the word
    pytest -- not just "NO TESTS RAN", which describes the symptom and lets an
    operator conclude "this repo has no tests" instead of "this env is
    incomplete".
    """
    mod = load_runner_module()
    fake_interpreter = str(tmp_path / "no_pytest" / "python.exe")
    diagnostic = mod.incomplete_interpreter_diagnostic(fake_interpreter)
    assert fake_interpreter in diagnostic, (
        "the diagnostic must NAME the resolved interpreter, else the operator "
        "cannot tell WHICH environment is incomplete"
    )
    assert "pytest" in diagnostic.lower(), "it must name the missing package"
    assert any(
        hint in diagnostic.lower() for hint in ("install", "instal", "uv ", "pip ")
    ), "a self-service gate must say HOW to fix it, not just what broke"


def test_041h_unittest_fallback_still_returns_nonzero(tmp_path: Path) -> None:
    """(b) No regression: the fallback path must keep failing closed.

    The ticket REFUTED its own initial suspicion (a misleading exit 0): the
    probe measured EXIT_CODE=5 and closeout_steps/gates.py:55 demands
    returncode == 0, so the chain already fails closed. This pins that.
    """
    mod = load_runner_module()
    command, runner = mod.select_test_runner(
        sys.executable, [], [], tmp_path, _probe=False
    )
    assert runner == "unittest", "no pytest -> unittest discover fallback"
    assert "unittest" in command


def test_041h_warns_when_motor_interpreter_is_not_the_venv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """(d) RAMA 2: motor case + sys.executable != root .venv -> WARN naming BOTH.

    This is the branch that cost ~1h: it does NOT fail closed, it just runs with
    the wrong interpreter and dies by timeout leaving exit_code None.
    """
    mod = load_runner_module()
    motor = tmp_path / "motor"
    motor.mkdir()
    venv_py = _make_venv(motor)  # a .venv EXISTS...
    mod._PROJECT_ROOT = motor
    mod._PROJECT_ROOT_BOOTSTRAP = motor  # ...and this is the motor case

    resolved = mod.resolve_test_interpreter()
    captured = capsys.readouterr()
    warning = captured.out + captured.err

    assert resolved == sys.executable, (
        "(e) behavior is unchanged -- this is a WARN, never a redirect"
    )
    assert "WARN" in warning.upper(), "an undiagnosed mismatch is what cost ~1h"
    assert str(venv_py) in warning, "the WARN must name the venv NOT being used"
    assert sys.executable in warning, "and the interpreter actually in use"


def test_041h_no_warn_when_motor_runs_from_its_own_venv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """(f) MUTATION half: with the CORRECT venv there must be SILENCE.

    Without this, the WARN could degrade into always-on noise and still pass
    the test above.
    """
    mod = load_runner_module()
    motor = tmp_path / "motor"
    motor.mkdir()
    mod._PROJECT_ROOT = motor
    mod._PROJECT_ROOT_BOOTSTRAP = motor
    # No .venv under motor -> nothing to compare against -> nothing to warn about.
    resolved = mod.resolve_test_interpreter()
    warning = (lambda c: c.out + c.err)(capsys.readouterr())

    assert resolved == sys.executable
    assert "WARN" not in warning.upper(), (
        "no .venv means no mismatch; warning here would be false noise"
    )


def test_041h_warn_is_not_fail_closed(tmp_path: Path) -> None:
    """(e) The WARN must NOT raise: CI, tox, uv run and pipx are legitimate
    cases where sys.executable is not the root .venv. Blocking them would be
    worse than the failure being diagnosed."""
    mod = load_runner_module()
    motor = tmp_path / "motor"
    motor.mkdir()
    _make_venv(motor)
    mod._PROJECT_ROOT = motor
    mod._PROJECT_ROOT_BOOTSTRAP = motor
    assert mod.resolve_test_interpreter() == sys.executable  # returns, never raises


# =============================================================================
# WOT-2026-017a: failed_test_ids field in last-run.json (G4)
# =============================================================================


def _parse_failed_ids_from_lines(lines: list[str]) -> list[str]:
    """Replicate the FAILED-line parser from stream_pytest for isolated testing.

    stream_pytest builds the failed_ids list from lines using a regex.
    We replicate the same contract here so we can test the parser without
    invoking pytest or a subprocess.
    """
    import re

    _failed_re = re.compile(r"^FAILED\s+(\S+)")
    result = []
    for line in lines:
        m = _failed_re.match(line.rstrip())
        if m:
            result.append(m.group(1))
    return result


class TestFailedTestIdsParsing:
    """G4: unit tests for the FAILED-line parser added by WOT-2026-017a.

    Tests feed example lines directly to the parser without invoking pytest,
    so they run in milliseconds and never spawn a subprocess.
    """

    def test_single_failed_line_parsed_correctly(self) -> None:
        """A single FAILED line yields the correct node-id."""
        lines = ["FAILED tests/foo/test_bar.py::TestFoo::test_one - AssertionError\n"]
        result = _parse_failed_ids_from_lines(lines)
        assert result == ["tests/foo/test_bar.py::TestFoo::test_one"]

    def test_multiple_failed_lines_parsed_in_order(self) -> None:
        """Multiple FAILED lines yield all node-ids in order."""
        lines = [
            "FAILED tests/foo/test_bar.py::TestFoo::test_one - AssertionError\n",
            "FAILED tests/foo/test_bar.py::TestFoo::test_two - ValueError\n",
            "FAILED tests/other/test_baz.py::test_top_level - RuntimeError\n",
        ]
        result = _parse_failed_ids_from_lines(lines)
        assert result == [
            "tests/foo/test_bar.py::TestFoo::test_one",
            "tests/foo/test_bar.py::TestFoo::test_two",
            "tests/other/test_baz.py::test_top_level",
        ]

    def test_non_failed_lines_are_ignored(self) -> None:
        """Lines that do not start with FAILED are ignored."""
        lines = [
            "PASSED tests/foo/test_bar.py::TestFoo::test_ok\n",
            "ERROR tests/foo/test_bar.py::TestFoo::test_err\n",
            "tests/foo/test_bar.py::TestFoo::test_ok PASSED\n",
            " FAILED tests/foo/test_bar.py::leading_space - note leading space\n",
            "FAILED tests/foo/test_bar.py::TestFoo::test_real - AssertionError\n",
        ]
        result = _parse_failed_ids_from_lines(lines)
        assert result == ["tests/foo/test_bar.py::TestFoo::test_real"]

    def test_empty_stream_yields_empty_list(self) -> None:
        """An empty stream (no lines) yields an empty list."""
        assert _parse_failed_ids_from_lines([]) == []

    def test_green_stream_yields_empty_list(self) -> None:
        """A fully green stream (no FAILED lines) yields an empty list."""
        lines = [
            "PASSED tests/foo/test_bar.py::TestFoo::test_ok\n",
            "1 passed in 0.12s\n",
        ]
        assert _parse_failed_ids_from_lines(lines) == []

    def test_node_id_without_class_parsed_correctly(self) -> None:
        """A top-level test (no class) is captured correctly."""
        lines = ["FAILED tests/test_simple.py::test_func - AssertionError\n"]
        result = _parse_failed_ids_from_lines(lines)
        assert result == ["tests/test_simple.py::test_func"]

    def test_first_token_only_captures_node_id_not_error_text(self) -> None:
        """Only the first token after FAILED is the node-id; remainder is ignored."""
        lines = [
            "FAILED tests/foo/test_bar.py::TestFoo::test_one"
            " - assert False != True (extra text here)\n"
        ]
        result = _parse_failed_ids_from_lines(lines)
        assert result == ["tests/foo/test_bar.py::TestFoo::test_one"]


class TestFailedTestIdsInSummary:
    """G4: integration-level checks for failed_test_ids field in last-run.json.

    These tests verify the contract without invoking the real pytest subprocess.
    They patch stream_pytest to return controlled (returncode, failed_ids) tuples
    and check that main() writes the expected fields to last-run.json.
    """

    def _stub_main(
        self,
        mod,
        tmp_path: Path,
        monkeypatch,
        stream_return: tuple,
        previous_payload: dict | None = None,
        argv: list[str] | None = None,
    ) -> dict:
        """Wire a tmp_path-isolated environment into the module and call main()."""
        import json as _json

        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        last_run_json = (
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        )
        last_run_log = tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.log"
        last_run_json.parent.mkdir(parents=True, exist_ok=True)
        if previous_payload is not None:
            last_run_json.write_text(_json.dumps(previous_payload), encoding="utf-8")
        monkeypatch.setattr(mod, "LAST_RUN_JSON", last_run_json)
        monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)
        # WOT-2026-021w: main() ahora hace append_run_history; sin aislar
        # RUN_HISTORY_JSONL estos harnesses contaminarian el jsonl REAL del
        # runtime con entradas sinteticas (tested_commit_sha=abc123).
        monkeypatch.setattr(
            mod,
            "RUN_HISTORY_JSONL",
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl",
        )

        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: stream_return)
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        lock_obj = {
            "pid": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "cwd": str(tmp_path),
        }
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "unittest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(
            sys,
            "argv",
            argv or ["run_pytest_safe.py", "--level", "all"],
        )

        mod.main()
        return _json.loads(last_run_json.read_text(encoding="utf-8"))

    def test_failed_test_ids_empty_when_exit_code_zero(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """When exit_code==0, failed_test_ids must be [] in last-run.json."""
        mod = load_runner_module()
        data = self._stub_main(
            mod, tmp_path, monkeypatch, stream_return=(0, [], [], False)
        )
        assert data.get("exit_code") == 0
        assert data.get("failed_test_ids") == [], (
            "failed_test_ids must be [] when exit_code==0"
        )

    def test_failed_test_ids_list_when_exit_code_nonzero(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """When exit_code!=0, failed_test_ids must contain the parsed node-ids."""
        mod = load_runner_module()
        failing_ids = [
            "tests/foo/test_bar.py::TestFoo::test_one",
            "tests/foo/test_bar.py::TestFoo::test_two",
        ]
        data = self._stub_main(
            mod, tmp_path, monkeypatch, stream_return=(1, failing_ids, [], False)
        )
        assert data.get("exit_code") == 1
        assert data.get("failed_test_ids") == failing_ids, (
            "failed_test_ids must contain the node-ids returned by stream_pytest"
        )

    def test_baseline_carry_forward_from_previous_run(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """baseline_failed_test_ids is read from the PREVIOUS last-run.json.

        Pre-populates last-run.json with failed_test_ids=[A, B], then calls
        main() with a green run (exit_code=0, failed_ids=[]). Verifies that
        the NEW last-run.json written by main() contains
        baseline_failed_test_ids == [A, B], proving the carry-forward mechanism.
        """
        import json as _json

        mod = load_runner_module()

        # Wire isolated paths.
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        last_run_json = (
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        )
        last_run_log = tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.log"
        last_run_json.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", last_run_json)
        monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)
        # WOT-2026-021w: aislar RUN_HISTORY_JSONL para no contaminar el jsonl real.
        monkeypatch.setattr(
            mod,
            "RUN_HISTORY_JSONL",
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl",
        )

        # Pre-populate last-run.json with a previous red run.
        prev_failed = [
            "tests/foo/test_bar.py::TestFoo::test_a",
            "tests/foo/test_bar.py::TestFoo::test_b",
        ]
        last_run_json.write_text(
            _json.dumps(
                {
                    "status": "finished",
                    "exit_code": 1,
                    "failed_test_ids": prev_failed,
                    "baseline_commit": "abc123",
                    "baseline_failed_test_ids": prev_failed,
                }
            ),
            encoding="utf-8",
        )

        # Stub helpers so main() runs without a real repo. Green run this time.
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        lock_obj = {
            "pid": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "cwd": str(tmp_path),
        }
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "unittest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()

        data = _json.loads(last_run_json.read_text(encoding="utf-8"))
        assert data.get("exit_code") == 0
        assert data.get("failed_test_ids") == [], (
            "green run must write empty failed_test_ids"
        )
        assert data.get("baseline_failed_test_ids") == prev_failed, (
            "baseline_failed_test_ids must carry-forward the failed_test_ids "
            "from the previous last-run.json"
        )
        assert data.get("baseline_commit") == "abc123"

    def test_baseline_resets_when_previous_anchor_differs(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A different previous baseline commit resets inherited failures."""
        mod = load_runner_module()
        data = self._stub_main(
            mod,
            tmp_path,
            monkeypatch,
            (0, [], [], False),
            previous_payload={
                "status": "finished",
                "baseline_commit": "fff0000000000000000000000000000000000000",
                "baseline_failed_test_ids": ["A", "B"],
                "failed_test_ids": ["A", "B"],
            },
        )
        assert data["baseline_failed_test_ids"] == []
        assert data["baseline_commit"] == "abc123"
        assert data["baseline_declared"] is False

    def test_baseline_declared_from_explicit_base(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """An explicit base inherits measured failures and declares the anchor."""
        mod = load_runner_module()
        base = "bbb2222222222222222222222222222222222222"
        data = self._stub_main(
            mod,
            tmp_path,
            monkeypatch,
            (0, [], [], False),
            previous_payload={
                "status": "finished",
                "tested_commit_sha": base,
                "failed_test_ids": ["F"],
            },
            argv=["run_pytest_safe.py", "--baseline-base", base, "--level", "all"],
        )
        assert data["baseline_failed_test_ids"] == ["F"]
        assert data["baseline_commit"] == base
        assert data["baseline_declared"] is True

    @pytest.mark.parametrize(
        ("previous", "expected"),
        [
            pytest.param({"xdist": True, "leaks": [{"kind": "env"}]}, [], id="fugas"),
            pytest.param({"xdist": True}, [], id="sin_campo"),
            pytest.param({"xdist": True, "leaks": None}, [], id="null"),
            pytest.param({"xdist": True, "leaks": []}, ["F"], id="paralela_limpia"),
            pytest.param({"xdist": False}, ["F"], id="serie"),
            pytest.param({"xdist": True, "level": "unit"}, ["F"], id="parcial"),
        ],
    )
    def test_baseline_ignores_a_parallel_run_with_leaks(
        self, tmp_path: Path, monkeypatch, capsys, previous: dict, expected: list
    ) -> None:
        """Before: the previous run tested the declared base and one test failed.

        During: declare that commit as the baseline.
        After: its failures are inherited only if that run is known leak-free.
        """
        mod = load_runner_module()
        base = "bbb2222222222222222222222222222222222222"
        data = self._stub_main(
            mod,
            tmp_path,
            monkeypatch,
            (0, [], [], False),
            previous_payload={
                "status": "finished",
                "tested_commit_sha": base,
                "failed_test_ids": ["F"],
                "level": "all",
                "args_mode": mod.DEFAULT_ARGS_MODE,
                **previous,
                "xdist": {"enabled": previous["xdist"], "workers": 4},
            },
            argv=["run_pytest_safe.py", "--baseline-base", base, "--level", "all"],
        )
        assert data["baseline_failed_test_ids"] == expected, "linea base con fugas"
        assert ("fugas" in capsys.readouterr().out) is (expected == [])

    def test_baseline_resets_without_previous_anchor(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        """A legacy previous payload without an anchor fails closed."""
        mod = load_runner_module()
        data = self._stub_main(
            mod,
            tmp_path,
            monkeypatch,
            (0, [], [], False),
            previous_payload={"status": "finished", "failed_test_ids": ["A"]},
        )
        assert data["baseline_failed_test_ids"] == []
        assert data["baseline_commit"] == "abc123"
        output = capsys.readouterr().out
        assert "baseline reset" in output
        assert "ausente" in output

    def test_baseline_resets_for_invalid_previous_anchor(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A non-empty but invalid previous anchor fails closed."""
        mod = load_runner_module()
        data = self._stub_main(
            mod,
            tmp_path,
            monkeypatch,
            (0, [], [], False),
            previous_payload={
                "status": "finished",
                "baseline_commit": "no-es-un-sha",
                "baseline_failed_test_ids": ["A"],
            },
        )
        assert data["baseline_failed_test_ids"] == []


# =============================================================================
# WOT-2026-016k: error_test_ids field in last-run.json (separate from failed)
# =============================================================================


def _parse_test_ids_from_lines(lines: list[str]) -> tuple[list[str], list[str]]:
    """Replicate the FAILED+ERROR parser from stream_pytest for isolated testing.

    stream_pytest builds failed_ids and error_ids from lines using two regexes.
    We replicate the same contract here so we can test both parsers without
    invoking pytest or a subprocess.
    """
    import re

    _failed_re = re.compile(r"^FAILED\s+(\S+)")
    _error_re = re.compile(r"^ERROR\s+(\S+)")
    failed_result: list[str] = []
    error_result: list[str] = []
    for line in lines:
        m = _failed_re.match(line.rstrip())
        if m:
            failed_result.append(m.group(1))
        m = _error_re.match(line.rstrip())
        if m:
            error_result.append(m.group(1))
    return failed_result, error_result


class TestErrorTestIdsParsing:
    """G4: unit tests for the ERROR-line parser added by WOT-2026-016k.

    Tests feed example lines directly to the parser without invoking pytest,
    so they run in milliseconds and never spawn a subprocess.
    """

    def test_single_error_line_parsed_correctly(self) -> None:
        """A single ERROR line yields the correct node-id."""
        lines = ["ERROR tests/foo/test_bar.py::TestFoo::test_err -- AttributeError\n"]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == []
        assert errors == ["tests/foo/test_bar.py::TestFoo::test_err"]

    def test_multiple_error_lines_parsed_in_order(self) -> None:
        """Multiple ERROR lines yield all node-ids in order."""
        lines = [
            "ERROR tests/foo/test_bar.py::TestFoo::test_one -- AttributeError\n",
            "ERROR tests/foo/test_bar.py::TestFoo::test_two -- RuntimeError\n",
            "ERROR tests/other/test_baz.py::test_top_level -- ValueError\n",
        ]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == []
        assert errors == [
            "tests/foo/test_bar.py::TestFoo::test_one",
            "tests/foo/test_bar.py::TestFoo::test_two",
            "tests/other/test_baz.py::test_top_level",
        ]

    def test_mixed_failed_and_error_separated(self) -> None:
        """FAILED goes to failed_ids, ERROR goes to error_ids, never mixed."""
        lines = [
            "PASSED tests/foo/test_bar.py::TestFoo::test_ok\n",
            "FAILED tests/foo/test_bar.py::TestFoo::test_fail - AssertionError\n",
            "ERROR tests/foo/test_bar.py::TestFoo::test_err -- AttributeError\n",
            "FAILED tests/other/test_baz.py::test_other - ValueError\n",
            "ERROR tests/other/test_baz.py::test_err2 -- RuntimeError\n",
        ]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == [
            "tests/foo/test_bar.py::TestFoo::test_fail",
            "tests/other/test_baz.py::test_other",
        ]
        assert errors == [
            "tests/foo/test_bar.py::TestFoo::test_err",
            "tests/other/test_baz.py::test_err2",
        ]

    def test_empty_stream_yields_empty_lists(self) -> None:
        """An empty stream yields empty lists for both."""
        failed, errors = _parse_test_ids_from_lines([])
        assert failed == []
        assert errors == []

    def test_green_stream_yields_empty_lists(self) -> None:
        """A fully green stream yields empty lists."""
        lines = [
            "PASSED tests/foo/test_bar.py::TestFoo::test_ok\n",
            "1 passed in 0.12s\n",
        ]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == []
        assert errors == []

    def test_error_only_stream(self) -> None:
        """ERROR lines only: failed_ids must be empty, error_ids populated."""
        lines = [
            "ERROR tests/fake.py::test_teardown_error -- AttributeError\n",
        ]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == []
        assert errors == ["tests/fake.py::test_teardown_error"]

    def test_first_token_only_captures_node_id_not_error_text(self) -> None:
        """Only the first token after ERROR is the node-id; remainder is ignored."""
        lines = [
            "ERROR tests/foo/test_bar.py::TestFoo::test_one"
            " -- assert x == y (extra text here)\n"
        ]
        failed, errors = _parse_test_ids_from_lines(lines)
        assert failed == []
        assert errors == ["tests/foo/test_bar.py::TestFoo::test_one"]


class TestErrorTestIdsInSummary:
    """G4: integration-level checks for error_test_ids field in last-run.json.

    These tests verify the contract without invoking the real pytest subprocess.
    They patch stream_pytest to return controlled (returncode, failed_ids,
    error_ids) tuples and check that main() writes the expected fields to
    last-run.json.
    """

    def _stub_main(
        self, mod, tmp_path: Path, monkeypatch, stream_return: tuple
    ) -> None:
        """Wire a tmp_path-isolated environment into the module and call main()."""
        import json as _json

        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        last_run_json = (
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
        )
        last_run_log = tmp_path / ".agent" / "runtime" / "pytest-safe" / "last-run.log"
        last_run_json.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", last_run_json)
        monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)
        # WOT-2026-021w: main() ahora hace append_run_history; sin aislar
        # RUN_HISTORY_JSONL estos harnesses contaminarian el jsonl REAL del
        # runtime con entradas sinteticas (tested_commit_sha=abc123).
        monkeypatch.setattr(
            mod,
            "RUN_HISTORY_JSONL",
            tmp_path / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl",
        )

        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: stream_return)
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        lock_obj = {
            "pid": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "cwd": str(tmp_path),
        }
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "unittest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()
        return _json.loads(last_run_json.read_text(encoding="utf-8"))

    def test_error_test_ids_in_summary_on_teardown_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """When stream_pytest returns ERROR ids, they appear in error_test_ids."""
        mod = load_runner_module()
        error_ids = ["tests/fake.py::test_teardown_error"]
        data = self._stub_main(
            mod, tmp_path, monkeypatch, stream_return=(1, [], error_ids, False)
        )
        assert data.get("exit_code") == 1
        assert data.get("failed_test_ids") == []
        assert data.get("error_test_ids") == error_ids, (
            "error_test_ids must contain the node-ids returned by stream_pytest"
        )

    def test_error_and_failed_separated_in_summary(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """FAILED and ERROR stay in separate fields in last-run.json."""
        mod = load_runner_module()
        failing_ids = [
            "tests/foo/test_bar.py::TestFoo::test_one",
        ]
        error_ids = [
            "tests/foo/test_bar.py::TestFoo::test_err",
        ]
        data = self._stub_main(
            mod, tmp_path, monkeypatch, stream_return=(1, failing_ids, error_ids, False)
        )
        assert data.get("exit_code") == 1
        assert data.get("failed_test_ids") == failing_ids
        assert data.get("error_test_ids") == error_ids
        # They must not be mixed: failed_test_ids must NOT contain error ids
        for eid in error_ids:
            assert eid not in data.get("failed_test_ids", []), (
                "error ids must not leak into failed_test_ids"
            )
        # and error_test_ids must NOT contain failed ids
        for fid in failing_ids:
            assert fid not in data.get("error_test_ids", []), (
                "failed ids must not leak into error_test_ids"
            )

    def test_error_test_ids_empty_when_green(self, tmp_path: Path, monkeypatch) -> None:
        """Green run: both failed_test_ids and error_test_ids are []."""
        mod = load_runner_module()
        data = self._stub_main(
            mod, tmp_path, monkeypatch, stream_return=(0, [], [], False)
        )
        assert data.get("exit_code") == 0
        assert data.get("failed_test_ids") == []
        assert data.get("error_test_ids") == []

    def test_stream_pytest_real_error_re_with_mocked_subprocess(  # noqa: C901
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Exercise the REAL _error_re in stream_pytest via subprocess mock.

        This is the mutation-verify-critical test: it calls stream_pytest
        with a mocked Popen that produces ERROR lines, so the _error_re
        compiled regex inside stream_pytest (NOT the replica) must match them.
        If someone removes _error_re or breaks the regex, this test fails.
        """
        mod = load_runner_module()

        class _Capture:
            call_args: list | None = None

        class _MockProcess:
            returncode = 1

            def __init__(self, *a, **kw):
                self._idx = 0
                self._stdout_lines = [
                    "============================= test session starts =============================\n",
                    "platform win32 -- Python 3.10.19, pytest-9.0.3\n",
                    "collected 3 items\n\n",
                    "tests/unit/test_a.py::test_pass PASSED                             [ 33%]\n",
                    "tests/unit/test_a.py::test_fail FAILED                             [ 66%]\n",
                    "ERROR tests/unit/test_b.py::test_teardown_err -- AttributeError: 'NoneType'\n",
                    "\n=========================== short test summary ===========================\n",
                    "FAILED tests/unit/test_a.py::test_fail - AssertionError: assert False\n",
                    "1 failed, 1 passed, 1 error in 0.12s\n",
                ]

            @property
            def stdout(self):
                return self

            def __iter__(self):
                return self

            def __next__(self):
                if self._idx >= len(self._stdout_lines):
                    raise StopIteration
                line = self._stdout_lines[self._idx]
                self._idx += 1
                return line

            def wait(self):
                return self.returncode

            def communicate(self, timeout=None):
                lines = self._stdout_lines[self._idx :]
                self._idx = len(self._stdout_lines)
                return "".join(lines), None

            def terminate(self):
                pass

            def kill(self):
                pass

            def poll(self):
                return 1

        cap = _Capture()

        def mock_popen(command, *a, **kw):
            cap.call_args = command
            return _MockProcess()

        monkeypatch.setattr(mod.subprocess, "Popen", mock_popen)

        # Call the REAL stream_pytest (not a replica)
        returncode, failed_ids, error_ids, timed_out = mod.stream_pytest(
            ["pytest", "tests/"]
        )

        assert returncode == 1
        assert failed_ids == ["tests/unit/test_a.py::test_fail"]
        assert error_ids == ["tests/unit/test_b.py::test_teardown_err"]
        assert timed_out is False
        # Critical: must not be empty - if _error_re is broken/removed, this fails
        assert len(error_ids) > 0, (
            "stream_pytest must capture ERROR lines via _error_re; "
            "if _error_re is removed or broken, error_ids stays empty"
        )

    def test_stream_pytest_pops_pythonutf8_but_keeps_pythonioencoding(  # noqa: C901
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Regression test for the UNI-7 governance-loop fix (2026-10-21).

        PYTHONUTF8=1 inherited from the parent forces UTF-8 as the default
        text encoding for every subprocess the pytest child spawns (e.g. a
        test decoding tasklist/PowerShell OEM-codepage output without an
        explicit encoding), producing spurious UnicodeDecodeError failures
        unrelated to the code under test (measured: 9 failing -> 0 once
        PYTHONUTF8 is absent, same HEAD). stream_pytest must pop it from the
        env it builds for the pytest subprocess.

        PYTHONIOENCODING must be left untouched: two independent
        governance-loop lenses (UNI-7) flagged that blindly stripping it too
        could mask a legitimately-set UTF-8 declaration, and that narrower
        claim was never isolated by measurement -- so the fix stays scoped
        to PYTHONUTF8 only.

        Mutation: removing `env.pop("PYTHONUTF8", None)` goes RED.
        """
        mod = load_runner_module()
        monkeypatch.setenv("PYTHONUTF8", "1")
        monkeypatch.setenv("PYTHONIOENCODING", "utf-8")

        class _Capture:
            env: dict | None = None

        class _MockProcess:
            returncode = 0

            def __init__(self, *a, **kw):
                pass

            @property
            def stdout(self):
                return self

            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

            def wait(self):
                return self.returncode

            def communicate(self, timeout=None):
                return "", None

            def terminate(self):
                pass

            def kill(self):
                pass

            def poll(self):
                return 0

        cap = _Capture()

        def mock_popen(command, *a, **kw):
            cap.env = kw.get("env")
            return _MockProcess()

        monkeypatch.setattr(mod.subprocess, "Popen", mock_popen)

        mod.stream_pytest(["pytest", "tests/"])

        assert cap.env is not None, "Popen must be called with an env= kwarg"
        utf8_inherited = "PYTHONUTF8" in cap.env
        assert not utf8_inherited, (
            "stream_pytest must pop PYTHONUTF8 from the pytest subprocess env"
        )
        io_encoding = cap.env.get("PYTHONIOENCODING")
        assert io_encoding == "utf-8", (
            "stream_pytest must NOT touch PYTHONIOENCODING (UNI-7 scope)"
        )

    def test_stream_pytest_sanitizes_repo_identity_without_changing_locale(  # noqa: C901
        self, monkeypatch
    ) -> None:
        """c-02: the pytest child loses repo identity but keeps config metadata."""
        mod = load_runner_module()
        for name in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_PREFIX",
            "GIT_CONFIG",
            "GIT_IMPLICIT_WORK_TREE",
        ):
            monkeypatch.setenv(name, "foreign-repository")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "ceiling")
        monkeypatch.setenv("LC_ALL", "es_ES")

        class _MockProcess:
            returncode = 0

            @property
            def stdout(self):
                return self

            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

            def communicate(self, timeout=None):
                return "", None

            def terminate(self):
                pass

            def kill(self):
                pass

            def poll(self):
                return 0

        captured: dict = {}

        def mock_popen(command, *args, **kwargs):
            captured["env"] = kwargs["env"]
            return _MockProcess()

        monkeypatch.setattr(mod.subprocess, "Popen", mock_popen)
        mod.stream_pytest(["pytest", "tests/"])

        child_env = captured["env"]
        for name in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_PREFIX",
            "GIT_CONFIG",
            "GIT_IMPLICIT_WORK_TREE",
        ):
            inherited = name in child_env
            assert not inherited, name
        assert child_env["GIT_CONFIG_COUNT"] == "1"
        assert child_env["GIT_CONFIG_KEY_0"] == "core.bare"
        assert child_env["GIT_CONFIG_VALUE_0"] == "true"
        assert child_env["GIT_CEILING_DIRECTORIES"] == "ceiling"
        assert child_env["LC_ALL"] == "es_ES"

    def test_stream_pytest_writes_last_run_log_with_real_newlines(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Regression test for WOT-2026-077a follow-up (2026-09-26..28):
        stream_pytest's communicate() branch used `stdout_output.splitlines()`
        (which strips line terminators) but then wrote LAST_RUN_LOG via
        `"".join(lines)` -- no separator reintroduced. Every real `--level all`
        run since commit c41430c collapsed last-run.log into ONE physical
        line (measured: 10241 bytes, 0 newlines), which made
        parse_run_metrics's `_parse_durations_table` (line-based parsing)
        return an empty `top_slowest` on every completed run since then --
        silently breaking the suite_optimization.md protocol and the
        WOT-2026-025w disparador that both depend on that field.

        Mutation: revert LAST_RUN_LOG.write_text to `"".join(lines)` -> this
        goes RED (no newline between the two stdout lines below).
        """
        mod = load_runner_module()

        class _MockProcess:
            returncode = 0

            def __init__(self, *a, **kw):
                pass

            @property
            def stdout(self):
                return self

            def communicate(self, timeout=None):
                return (
                    "1.23s call     tests/unit/test_a.py::test_one\n"
                    "4.56s call     tests/unit/test_b.py::test_two\n",
                    None,
                )

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return self.returncode

        monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **kw: _MockProcess())

        last_run_log = tmp_path / "last-run.log"
        monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)

        mod.stream_pytest(["pytest", "tests/"])

        written = last_run_log.read_text(encoding="utf-8")
        assert "\n" in written, (
            "LAST_RUN_LOG must preserve real newlines between stdout lines; "
            f"got a single physical line: {written!r}"
        )
        lines = written.splitlines()
        assert lines == [
            "1.23s call     tests/unit/test_a.py::test_one",
            "4.56s call     tests/unit/test_b.py::test_two",
        ]


# =============================================================================
# WOT-2026-091a: state_leak extends to runtime/ top-level files
# =============================================================================


class TestStateLeakRuntimeFiles:
    """WOT-2026-091a: check_canonical_state_leak must detect write/create/delete
    of regular files at the top-level of _AGENT_DIR/runtime/.

    The defekt (WOT-2026-091a) was that ``snapshot_canonical_state`` only
    checked ``.agent/collaboration/`` while the suite writes fixtures into
    ``.agent/runtime/`` (builder_session.json, circuit_breaker.json).

    The runner's own artefacts under ``pytest-safe/`` are excluded via
    ``_RUNTIME_SNAPSHOT_EXCLUDED_DIRS`` so they never trigger false leaks.
    """

    def test_runtime_file_content_change_detected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Write a runtime fixture, snapshot, mutate, detect."""
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        fixture = runtime_dir / "builder_session.json"
        fixture.write_text('{"ticket_id": "WT-2026-240a"}', encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()
        assert "runtime/builder_session.json" in snapshot

        fixture.write_text('{"ticket_id": "WT-2026-999z"}', encoding="utf-8")
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "runtime/builder_session.json" in leaked

    def test_runtime_new_file_created_detected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A test that creates a new file in runtime/ during the suite is detected."""
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()
        # 4 canonical collaboration keys present only if files exist on disk;
        # missing files are NOT tracked (H5 sentinel: missing=missing is no
        # change, so absent files are omitted from the snapshot).
        assert len(snapshot) == 0

        # Simulate a test writer creating a new fixture
        new_file = runtime_dir / "circuit_breaker.json"
        new_file.write_text('{"last_ticket": "WOT-2026-999z"}', encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert "runtime/circuit_breaker.json" in leaked

    def test_runtime_file_deletion_detected(self, tmp_path: Path, monkeypatch) -> None:
        """A runtime fixture that exists before the suite and is deleted during it."""
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        fixture = runtime_dir / "circuit_breaker.json"
        fixture.write_text('{"last_ticket": "WOT-2026-001a"}', encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()
        assert "runtime/circuit_breaker.json" in snapshot

        fixture.unlink()
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "runtime/circuit_breaker.json" in leaked

    def test_runner_own_artifact_not_flagged(self, tmp_path: Path, monkeypatch) -> None:
        """Artefacts under pytest-safe/ are excluded by _RUNTIME_SNAPSHOT_EXCLUDED_DIRS.

        Mutate the runner's own last-run.json and last-run.log (written to
        runtime/pytest-safe/) during the "suite" and verify they are NOT
        reported as leaks (they are not in the snapshot, and the dir is
        excluded from the new-file detection too).
        """
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        pytest_safe = runtime_dir / "pytest-safe"
        pytest_safe.mkdir(parents=True)

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        # The pytest-safe dir is excluded from both snapshot and new-file check.
        snapshot = mod.snapshot_canonical_state()
        # 4 canonical collaboration keys present only if files exist on disk;
        # missing files are NOT tracked (H5 sentinel).
        assert len(snapshot) == 0

        # Mutate runner artefacts (these would be written by the runner itself)
        last_run = pytest_safe / "last-run.json"
        last_run.write_text('{"status": "finished"}', encoding="utf-8")
        run_hist = pytest_safe / "run_history.jsonl"
        run_hist.write_text('{"passed": 100}\n', encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert leaked == [], f"pytest-safe artefacts must not leak, got: {leaked}"

    def test_no_runtime_files_no_leak(self, tmp_path: Path, monkeypatch) -> None:
        """No runtime files -> no leak (the green-path baseline)."""
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        # No files, only the dir.

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()
        # 4 canonical collaboration keys present only if files exist on disk;
        # missing files are NOT tracked (H5 sentinel).
        assert len(snapshot) == 0

        leaked = mod.check_canonical_state_leak(snapshot)
        assert leaked == []


class TestStateLeakSessionHookFiles:
    """WOT-2026-091h: live session hook sentinels are not suite leaks."""

    _HOOK_FILES = (
        "verification_mode.json",
        "espera_checklist_mode.json",
        "espera_observations.json",
        "verification_observations.json",
    )

    def test_existing_hook_files_can_change_without_leak(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        for name in self._HOOK_FILES:
            (runtime_dir / name).write_text("before", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()
        for name in self._HOOK_FILES:
            (runtime_dir / name).write_text("after", encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert not any(f"runtime/{name}" in leaked for name in self._HOOK_FILES)

    def test_new_hook_files_are_not_reported_as_leaks(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()

        for name in self._HOOK_FILES:
            (runtime_dir / name).write_text("created by stop hook", encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert not any(f"runtime/{name}" in leaked for name in self._HOOK_FILES)

    def test_non_hook_runtime_file_remains_a_positive_control(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)
        fixture = runtime_dir / "builder_session.json"
        fixture.write_text("before", encoding="utf-8")
        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()

        fixture.write_text("after", encoding="utf-8")
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "runtime/builder_session.json" in leaked

    def test_session_hook_file_constant_is_unique_and_complete(self) -> None:
        """WOT-2026-091h: assert the evaluated constant, not a substring of the
        comment above it (a substring check on source text is satisfied by the
        comment even if a name is dropped from the actual frozenset)."""
        mod = load_runner_module()
        assert frozenset(self._HOOK_FILES) == mod._RUNTIME_SNAPSHOT_SESSION_HOOK_FILES

        constant_name = "_RUNTIME_SNAPSHOT_SESSION_HOOK_FILES"
        lines = RUNNER_PATH.read_text(encoding="utf-8").splitlines()
        definitions = [ln for ln in lines if ln.startswith(constant_name)]
        assert len(definitions) == 1
        assert ".agent/hooks/native_stop_hook.py" in "\n".join(lines)


class TestStateLeakWotFiles:
    """WOT-2026-020f: check_canonical_state_leak must detect deletion of
    *_WOT-*.md files (AUDIT_WOT-*, PLAN_WOT-*), not just the 4 canonical files."""

    def test_wot_file_deletion_detected(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        wot_file = collab / "AUDIT_WOT-2026-020f.md"
        wot_file.write_text("audit content", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()
        assert "collaboration/AUDIT_WOT-2026-020f.md" in snapshot

        wot_file.unlink()
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/AUDIT_WOT-2026-020f.md" in leaked

    def test_wot_file_content_change_detected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        wot_file = collab / "PLAN_WOT-2026-999z.md"
        wot_file.write_text("original", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        wot_file.write_text("modified", encoding="utf-8")
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/PLAN_WOT-2026-999z.md" in leaked

    def test_no_wot_files_no_leak(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()
        leaked = mod.check_canonical_state_leak(snapshot)
        assert leaked == []

    def test_archived_wot_files_not_false_leak(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """CTL-2026-012j: archived WOT files under _archive/ must NOT be a false leak.

        Regression barrier for the false-positive that turned a green suite
        (0 failed) into exit 1: the snapshot keyed archived files by basename,
        but the check looked them up at the collab root (where they do not
        exist), so every unchanged archived file was reported as a leak. With
        the relative-path key, archived files are found at their real path and
        an unchanged tree reports no leak.
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        archive_dir = collab / "_archive" / "plan_audit"
        archive_dir.mkdir(parents=True)
        archived = archive_dir / "AUDIT_WOT-2026-015l.md"
        archived.write_text("archived audit content", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()
        # The archived file is keyed by "collaboration/" + its path relative to collab,
        # not just the relative path or basename.
        assert "collaboration/_archive/plan_audit/AUDIT_WOT-2026-015l.md" in snapshot
        assert "_archive/plan_audit/AUDIT_WOT-2026-015l.md" not in snapshot
        assert "AUDIT_WOT-2026-015l.md" not in snapshot

        # No change during the "run" -> no leak (the pre-fix bug reported this).
        leaked = mod.check_canonical_state_leak(snapshot)
        assert leaked == [], (
            f"FALSE POSITIVE: unchanged archived WOT file reported as leak: {leaked}"
        )

    def test_archived_wot_file_change_detected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """CTL-2026-012j: a real mutation of an archived WOT file IS detected.

        The relative-path key must not weaken the barrier: changing an archived
        file's content during the run is still a leak (named by its relative path).
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        archive_dir = collab / "_archive" / "plan_audit"
        archive_dir.mkdir(parents=True)
        archived = archive_dir / "PLAN_WOT-2026-016b.md"
        archived.write_text("original archived", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        archived.write_text("mutated archived", encoding="utf-8")
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/_archive/plan_audit/PLAN_WOT-2026-016b.md" in leaked, (
            f"Expected archived WOT mutation to be detected, got: {leaked}"
        )

    def test_state_leak_message_includes_root_path(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-070g (Eje 3): el mensaje STATE LEAK declara la raiz.

        El mensaje debe incluir la ruta de _AGENT_DIR para desambiguar
        entre dos raices (motor vs destino).
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        wot_file = collab / "STATE_WOT-2026-070g.md"
        wot_file.write_text("original", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        wot_file.write_text("mutated", encoding="utf-8")
        leaked = mod.check_canonical_state_leak(snapshot)
        assert len(leaked) > 0, "Expected leak to be detected"
        # Verificar que el path de _AGENT_DIR se usa para desambiguar
        assert tmp_path / ".agent" == mod._AGENT_DIR
        # Con el nuevo esquema de claves, la clave tiene prefijo "collaboration/"
        assert any(k.startswith("collaboration/") for k in leaked), (
            f"Expected collaboration-prefixed keys, got: {leaked}"
        )

    def test_collaboration_top_level_new_wot_file_detected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-091a H4: a new *_WOT-*.md file created at the top-level
        of collaboration/ during the run is detected as a leak."""
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        # Create a new WOT file at the top-level (not under _archive/)
        new_wot = collab / "AUDIT_WOT-2026-999z.md"
        new_wot.write_text("new audit", encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/AUDIT_WOT-2026-999z.md" in leaked

    def test_collaboration_top_level_non_wot_files_not_false_leak(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-100k: pre-existing top-level files (backlog.md,
        notifications.md) must NOT be reported as false leaks.

        The snapshot must include ALL regular files at the top-level of
        collaboration/, not just the 4 canonical and *_WOT-*.md files.
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        # Create pre-existing files BEFORE the snapshot
        backlog = collab / "backlog.md"
        backlog.write_text("backlog content", encoding="utf-8")
        notifications = collab / "notifications.md"
        notifications.write_text("notifications content", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        # Pre-existing files must be in the snapshot
        assert "collaboration/backlog.md" in snapshot
        assert "collaboration/notifications.md" in snapshot

        # No change during the "run" -> no leak
        leaked = mod.check_canonical_state_leak(snapshot)
        assert leaked == [], (
            f"FALSE POSITIVE: pre-existing top-level files reported as leak: {leaked}"
        )

    def test_collaboration_top_level_non_wot_false_leak_with_fix(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-100k: verify that the fix resolves the H4 false positive.

        This test demonstrates the bug BEFORE the fix (fails) and passes
        AFTER the fix is applied -- paired with the true-positive test
        above to confirm the barrier is not relaxed.
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        # Create pre-existing files BEFORE the snapshot
        backlog = collab / "backlog.md"
        backlog.write_text("backlog content", encoding="utf-8")
        notifications = collab / "notifications.md"
        notifications.write_text("notifications content", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()

        # Pre-existing files MUST be in the snapshot (the fix adds them)
        assert "collaboration/backlog.md" in snapshot
        assert "collaboration/notifications.md" in snapshot

        # Without the fix, these would appear as leaked
        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/backlog.md" not in leaked, (
            f"backlog.md should NOT be a leak after fix, got: {leaked}"
        )
        assert "collaboration/notifications.md" not in leaked, (
            f"notifications.md should NOT be a leak after fix, got: {leaked}"
        )


class TestStateLeakEmptyFile:
    """WOT-2026-091a H5: file deletion and new 0-byte file detection.

    Uses a None sentinel (not empty-string truthiness) so that:
    - a file deleted during the run (None != "") is always leaked
    - a new 0-byte file (key not in snapshot) is always leaked
    - "" content that stays "" is NOT leaked (no false positive).
    """

    def test_zero_byte_runtime_file_detected(self, tmp_path: Path, monkeypatch) -> None:
        """A newly created 0-byte file in runtime/ is a leak."""
        mod = load_runner_module()
        agent_dir = tmp_path / ".agent"
        runtime_dir = agent_dir / "runtime"
        runtime_dir.mkdir(parents=True)

        monkeypatch.setattr(mod, "_AGENT_DIR", agent_dir)
        snapshot = mod.snapshot_canonical_state()

        # Create a 0-byte file
        empty_file = runtime_dir / "empty_fixture.json"
        empty_file.write_text("", encoding="utf-8")

        leaked = mod.check_canonical_state_leak(snapshot)
        assert "runtime/empty_fixture.json" in leaked

    def test_deleted_empty_file_detected(self, tmp_path: Path, monkeypatch) -> None:
        """A file that existed with empty content before the run and is
        deleted during the run is detected as a leak (None != "").
        """
        mod = load_runner_module()
        collab = tmp_path / ".agent" / "collaboration"
        collab.mkdir(parents=True)
        # Create a file with empty content (snapshot will record "")
        empty_plan = collab / "PLAN_WOT-2026-001z.md"
        empty_plan.write_text("", encoding="utf-8")

        monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
        snapshot = mod.snapshot_canonical_state()
        assert "collaboration/PLAN_WOT-2026-001z.md" in snapshot
        assert snapshot["collaboration/PLAN_WOT-2026-001z.md"] == ""

        # Delete the file
        empty_plan.unlink()

        leaked = mod.check_canonical_state_leak(snapshot)
        assert "collaboration/PLAN_WOT-2026-001z.md" in leaked


class TestBasetempOutsideRepo:
    """WOT-2026-020f: make_run_dir must place basetemp OUTSIDE the repo motor
    so staged changes in the motor are not visible to resolve_evidence when
    project_root=tmp_path.

    NOTE: conftest hijacks tempfile.tempdir to a path inside the repo for test
    sandboxing. These tests restore tempfile.tempdir to REAL_SYSTEM_TEMP, the
    real system temp captured by tests/conftest.py at import-time (before the
    session-scoped fixture hijacks os.environ), to validate production
    behavior (run_pytest_safe.py runs as a script, before pytest/conftest load).
    """

    @pytest.fixture(autouse=True)
    def _restore_real_tempdir(self, monkeypatch):
        import tempfile

        conftest = _load_conftest()
        monkeypatch.setattr(tempfile, "tempdir", str(conftest.REAL_SYSTEM_TEMP))
        yield

    def test_make_run_dir_outside_runtime_dir(self) -> None:
        """basetemp must NOT be under RUNTIME_DIR (the old in-repo location).

        WOT-2026-020f: previously make_run_dir returned RUNTIME_DIR/run-*,
        placing basetemp inside the repo motor -> staged changes visible to
        resolve_evidence. Now it uses tempfile.gettempdir() as base.
        """
        mod = load_runner_module()
        run_dir = mod.make_run_dir()
        runtime_dir = mod.RUNTIME_DIR.resolve()
        assert not run_dir.is_relative_to(runtime_dir), (
            f"basetemp {run_dir} must not be under RUNTIME_DIR {runtime_dir}"
        )

    def test_make_run_dir_in_tempdir(self) -> None:
        import tempfile

        mod = load_runner_module()
        run_dir = mod.make_run_dir()
        temp_base = Path(tempfile.gettempdir()).resolve()
        assert run_dir.is_relative_to(temp_base), (
            f"basetemp {run_dir} must be under tempfile.gettempdir() {temp_base}"
        )
        # WOT-2026-021b: non-tautological check against the real DoD invariant
        # from 020f ("basetemp outside the repo motor"), independent of
        # whatever tempfile.tempdir was restored to above.
        assert not run_dir.is_relative_to(PROJECT_ROOT), (
            f"basetemp {run_dir} must not be under the repo motor {PROJECT_ROOT}"
        )


# =============================================================================
# WOT-2026-021w: run-history telemetry (parse_run_metrics + append_run_history)
# =============================================================================

_REAL_SUMMARY_LOG = """\
============================= slowest 25 durations =============================
7.58s teardown tests/unit/test_work_plan_schema.py::test_deliverable_type_extra
2.27s call     tests/test_check_publication_gate.py::test_dirty_sibling_blocks
0.03s setup    tests/unit/test_foo.py::test_bar
==================== 3757 passed, 47 skipped in 219.73s (0:03:39) ==============
"""


class TestParseRunMetrics:
    """Pure-function parser: counts + duration + top-slowest from log text."""

    def test_parses_passed_skipped_duration(self) -> None:
        mod = load_runner_module()
        m = mod.parse_run_metrics(_REAL_SUMMARY_LOG)
        assert m["passed"] == 3757
        assert m["skipped"] == 47
        assert m["failed_count"] is None  # no "failed" token in this summary
        assert m["duration_s"] == 219.73

    def test_parses_top_slowest_table(self) -> None:
        mod = load_runner_module()
        m = mod.parse_run_metrics(_REAL_SUMMARY_LOG)
        assert len(m["top_slowest"]) == 3
        first = m["top_slowest"][0]
        assert first["seconds"] == 7.58
        assert first["phase"] == "teardown"
        assert first["nodeid"].endswith("::test_deliverable_type_extra")

    def test_parses_failed_and_errors(self) -> None:
        mod = load_runner_module()
        m = mod.parse_run_metrics("==== 1 failed, 2 passed, 3 errors in 4.20s ====")
        assert m["failed_count"] == 1
        assert m["passed"] == 2
        assert m["errors"] == 3
        assert m["duration_s"] == 4.20

    def test_empty_log_returns_all_none(self) -> None:
        mod = load_runner_module()
        m = mod.parse_run_metrics("")
        assert m["passed"] is None
        assert m["skipped"] is None
        assert m["failed_count"] is None
        assert m["duration_s"] is None
        assert m["top_slowest"] == []

    def test_malformed_log_does_not_raise(self) -> None:
        mod = load_runner_module()
        # garbage without a summary line or a durations table -> all defaults
        m = mod.parse_run_metrics("random noise\nno summary here\n123 not-a-count\n")
        assert m["passed"] is None
        assert m["top_slowest"] == []

    def test_durations_table_without_summary_line(self) -> None:
        """A partial log (aborted before the summary) still yields the table."""
        mod = load_runner_module()
        log = (
            "===== slowest 3 durations =====\n"
            "1.11s call tests/x.py::test_a\n"
            "0.50s setup tests/x.py::test_b\n"
        )
        m = mod.parse_run_metrics(log)
        assert m["passed"] is None
        assert len(m["top_slowest"]) == 2

    def test_parametrized_nodeid_with_space_is_not_truncated(self) -> None:
        """A parametrized nodeid containing a space must be captured whole, not
        truncated at the first space (regression pin for the \\S.* nodeid group)."""
        mod = load_runner_module()
        log = (
            "===== slowest 1 durations =====\n"
            "2.00s call tests/x.py::test_a[param with space]\n"
        )
        m = mod.parse_run_metrics(log)
        assert len(m["top_slowest"]) == 1
        assert m["top_slowest"][0]["nodeid"] == "tests/x.py::test_a[param with space]"


class TestTelemetrySanityWarning:
    """WOT-2026-022h: main() must emit a sanity signal when the suite finishes
    green (exit_code == 0) but parse_run_metrics found no 'passed' count -- the
    symptom of a pytest summary-line format change that would silently degrade
    run-history telemetry to counts=None.
    """

    def _run_main_with_log(self, tmp_path, monkeypatch, capsys, log_text):
        mod = load_runner_module()
        base = Path(mod.LAST_RUN_JSON).parent
        base.mkdir(parents=True, exist_ok=True)
        # The log parse_run_metrics reads is LAST_RUN_LOG; write our text there.
        Path(mod.LAST_RUN_LOG).write_text(log_text, encoding="utf-8")

        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        # exit_code 0, and stream_pytest must NOT overwrite our log.
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "sha0")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])
        mod.main()
        # Read the persisted summary from last-run.json.
        summary = json.loads(Path(mod.LAST_RUN_JSON).read_text(encoding="utf-8"))
        return summary, capsys.readouterr()

    def test_green_run_without_summary_line_warns(self, tmp_path, monkeypatch, capsys):
        """exit 0 + no 'passed' count -> sanity warning present.

        Mutation: drop the `if exit_code == 0 and _metrics.get("passed") is None`
        branch in main() and this fails (no warning emitted).
        """
        log = "collected 0 items\nno summary line here at all\n"
        summary, captured = self._run_main_with_log(tmp_path, monkeypatch, capsys, log)
        assert summary.get("telemetry_sanity_warning"), (
            "a green run whose log has no 'passed' count must carry a "
            "telemetry_sanity_warning in the summary"
        )
        assert "telemetria vacia inesperada" in captured.err

    def test_green_run_with_normal_summary_does_not_warn(
        self, tmp_path, monkeypatch, capsys
    ):
        """exit 0 + a real 'N passed' line -> no sanity warning (no false alarm)."""
        log = "===== 5 passed in 1.23s =====\n"
        summary, captured = self._run_main_with_log(tmp_path, monkeypatch, capsys, log)
        assert "telemetry_sanity_warning" not in summary
        assert "telemetria vacia inesperada" not in captured.err


class TestAppendRunHistory:
    """append_run_history: append-only jsonl, tail-cap, fail-open."""

    def _wire_history(self, mod, tmp_path: Path, monkeypatch) -> Path:
        hist = tmp_path / ".agent" / "runtime" / "pytest-safe" / "run_history.jsonl"
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", hist)
        return hist

    def test_appends_one_json_line(self, tmp_path: Path, monkeypatch) -> None:
        import json as _json

        mod = load_runner_module()
        hist = self._wire_history(mod, tmp_path, monkeypatch)
        summary = {
            "finished_at": "2026-07-11T03:00:00+00:00",
            "level": "all",
            "status": "finished",
            "exit_code": 0,
            "passed": 3757,
            "skipped": 47,
            "duration_s": 219.73,
            "top_slowest": [{"seconds": 7.58, "phase": "teardown", "nodeid": "x::y"}],
            "tested_commit_sha": "abc123",
        }
        mod.append_run_history(summary)
        lines = [ln for ln in hist.read_text(encoding="utf-8").splitlines() if ln]
        assert len(lines) == 1
        rec = _json.loads(lines[0])
        assert rec["passed"] == 3757
        assert rec["tested_commit_sha"] == "abc123"
        assert rec["level"] == "all"

    def test_appends_are_cumulative(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        hist = self._wire_history(mod, tmp_path, monkeypatch)
        for i in range(3):
            mod.append_run_history({"exit_code": i})
        lines = [ln for ln in hist.read_text(encoding="utf-8").splitlines() if ln]
        assert len(lines) == 3

    def test_tail_cap_bounds_growth(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        hist = self._wire_history(mod, tmp_path, monkeypatch)
        monkeypatch.setattr(mod, "RUN_HISTORY_MAX", 5)
        for i in range(12):
            mod.append_run_history({"exit_code": i})
        import json as _json

        lines = [ln for ln in hist.read_text(encoding="utf-8").splitlines() if ln]
        assert len(lines) == 5, "history must be tail-capped to RUN_HISTORY_MAX"
        # the retained records must be the MOST RECENT (7..11), not the oldest
        exit_codes = [_json.loads(ln)["exit_code"] for ln in lines]
        assert exit_codes == [7, 8, 9, 10, 11]

    def test_fail_open_never_raises(self, tmp_path: Path, monkeypatch) -> None:
        """A tracker failure must be swallowed, never propagated to the run."""
        mod = load_runner_module()

        # Point RUN_HISTORY_JSONL at a path whose parent cannot be created
        # (a file used as a directory) to force an OSError inside the writer.
        bad_parent = tmp_path / "afile"
        bad_parent.write_text("x", encoding="utf-8")
        bad_path = bad_parent / "sub" / "run_history.jsonl"
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", bad_path)

        # Must return None without raising even though the write is impossible.
        assert mod.append_run_history({"exit_code": 0}) is None


class TestRunHistoryInSummary:
    """Integration: main() enriches last-run.json with metrics AND writes a
    run_history line, using the _stub_main harness."""

    def _stub_main_with_log(
        self,
        mod,
        tmp_path: Path,
        monkeypatch,
        log_text: str,
        history_records: list[dict] | None = None,
    ) -> tuple:
        """Wire a tmp_path env; stub stream_pytest to WRITE the log then return
        (0, [], []) so main()'s parse-enrich path reads real metrics."""
        import json as _json

        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        last_run_json = base / "last-run.json"
        last_run_log = base / "last-run.log"
        history = base / "run_history.jsonl"
        monkeypatch.setattr(mod, "LAST_RUN_JSON", last_run_json)
        monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", history)
        if history_records is not None:
            history.write_text(
                "".join(json.dumps(record) + "\n" for record in history_records),
                encoding="utf-8",
            )

        def _fake_stream(cmd):
            last_run_log.write_text(log_text, encoding="utf-8")
            return (0, [], [], False)

        monkeypatch.setattr(mod, "stream_pytest", _fake_stream)
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "deadbeef")
        lock_obj = {"pid": 0, "started_at": "2026-01-01T00:00:00+00:00", "cwd": "x"}
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()
        summary = _json.loads(last_run_json.read_text(encoding="utf-8"))
        hist_lines = [
            ln for ln in history.read_text(encoding="utf-8").splitlines() if ln
        ]
        return summary, hist_lines

    def test_metrics_land_in_last_run_json(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        summary, _ = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert summary["passed"] == 3757
        assert summary["skipped"] == 47
        assert summary["duration_s"] == 219.73
        assert len(summary["top_slowest"]) == 3

    def test_run_dir_absent_from_summary_when_directory_never_materialized(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """i-10: ``run_dir`` must never enter the summary as a phantom path.

        The stubbed harness never runs real pytest, so the ``run_dir``
        ``make_run_dir()`` returns is never created on disk -- exactly the
        real-world case of a run that dies before writing to its basetemp.
        """
        mod = load_runner_module()
        summary, _ = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert "run_dir" not in summary

    def test_run_dir_published_and_cleaned_up_when_directory_exists(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """i-10: an existing ``run_dir`` is published in the summary, then
        removed (never left behind as leaked state)."""
        mod = load_runner_module()
        existing_run_dir = tmp_path / "existing-run"
        existing_run_dir.mkdir(parents=True)
        monkeypatch.setattr(mod, "make_run_dir", lambda: existing_run_dir)
        summary, _ = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert summary.get("run_dir") == str(existing_run_dir)
        assert not existing_run_dir.exists()

    @staticmethod
    def _regression_history(durations: list[float]) -> list[dict]:
        return [
            {
                "level": "all",
                "args_mode": "default_discovery",
                "status": "finished",
                "failed_count": 0,
                "errors": 0,
                "duration_s": duration,
                "top_slowest": [],
                "tested_commit_sha": f"baseline-{index}",
            }
            for index, duration in enumerate(durations)
        ]

    def test_suite_regression_warn_is_persisted_by_real_run_path(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-01: a real history fixture leaves the WARN in last-run.json."""
        mod = load_runner_module()
        summary, _ = self._stub_main_with_log(
            mod,
            tmp_path,
            monkeypatch,
            "===== 5 passed in 30.00s =====\n",
            history_records=self._regression_history([10.0, 10.0, 10.0]),
        )

        regression = summary["suite_regression"]
        assert regression["present"] is True
        assert regression["verdict"] == "WARN"
        assert regression["warnings"]
        assert "regresion" in regression["info"]

    def test_suite_regression_clean_run_is_persisted_as_ok(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-01: a current run without regression persists an OK verdict."""
        mod = load_runner_module()
        summary, _ = self._stub_main_with_log(
            mod,
            tmp_path,
            monkeypatch,
            "===== 5 passed in 11.00s =====\n",
            history_records=self._regression_history([10.0, 10.0, 10.0]),
        )

        regression = summary["suite_regression"]
        assert regression["present"] is False
        assert regression["warnings"] == []
        assert regression["verdict"] == "OK"
        assert "sin regresion" in regression["info"]

    def test_suite_regression_field_is_additive_to_existing_summary_keys(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-02: the new field does not rename or remove legacy keys.

        WOT-2026-370e: ``suite_preflight`` is a second additive key wired
        the same way (``emit_suite_preflight_report`` -> unconditional
        ``summary["suite_preflight"] = ...`` once it is a dict); it lands
        in every real run alongside ``suite_regression`` and must be
        excluded here too, or this closed-set assertion breaks for any
        future additive key.
        """
        mod = load_runner_module()
        summary, _ = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )

        assert "suite_regression" in summary
        assert "suite_preflight" in summary
        existing_keys = set(summary) - {
            "suite_regression",
            "suite_preflight",
            "huellas",
        }
        assert existing_keys == {
            "started_at",
            "interpreter_kind",
            "delivery_authority",
            "delivery_authority_reason",
            "lock",
            "cross_worktree",
            "relevo_lock",
            "level",
            "args_mode",
            "default_discovery_target",
            "pytest_args",
            "focal_selection",
            "xdist",
            "command",
            "cleanup_before",
            "run_id",
            "tested_commit_sha",
            "stamp_scope",
            "audit_state_pre",
            "runner",
            "status",
            "environment_at_start",
            "finished_at",
            "exit_code",
            "cpu_load_run_avg_pct",
            "foreign_pytest_at_end",
            "passed",
            "skipped",
            "failed_count",
            "errors",
            "duration_s",
            "top_slowest",
            "top_files",
            "durations_rows",
            "durations_covered_s",
            "durations_hidden",
            "failed_test_ids",
            "error_test_ids",
            "failure_details",
            "enumeration_status",
            "baseline_failed_test_ids",
            "baseline_commit",
            "baseline_declared",
            "cleanup_after",
            "clock_gap",
        }

    def test_history_line_written_on_run(self, tmp_path: Path, monkeypatch) -> None:
        import json as _json

        mod = load_runner_module()
        _, hist_lines = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert len(hist_lines) == 1
        rec = _json.loads(hist_lines[0])
        assert rec["passed"] == 3757
        assert rec["tested_commit_sha"] == "deadbeef"
        assert rec["level"] == "all"

    def test_clock_gap_reaches_the_history_line(self, tmp_path, monkeypatch) -> None:
        """A monitor verdict reaches the same history row as the run."""
        rps = load_runner_module()

        class FakeMonitor:
            def stop(self):
                return {"detected": True, "max_gap_s": 3641.0, "threshold_s": 30.0}

        monkeypatch.setattr(
            rps, "_start_clock_gap_monitor", lambda level: FakeMonitor()
        )
        _, lines = self._stub_main_with_log(
            rps, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert json.loads(lines[0])["clock_gap"]["detected"] is True

    def test_sleep_ac_field_reaches_the_history_line(
        self, tmp_path, monkeypatch
    ) -> None:
        """The startup sleep field is preserved by append_run_history."""
        rps = load_runner_module()
        _, lines = self._stub_main_with_log(
            rps, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert json.loads(lines[0])["environment_at_start"]["sleep_ac_seconds"] == 0

    def test_clock_gap_is_none_when_monitor_fails(self, tmp_path, monkeypatch) -> None:
        """A failing monitor cannot suppress the run or its history row."""
        rps = load_runner_module()

        class FailingMonitor:
            def stop(self):
                raise RuntimeError("clock failed")

        monkeypatch.setattr(
            rps, "_start_clock_gap_monitor", lambda level: FailingMonitor()
        )
        _, lines = self._stub_main_with_log(
            rps, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert json.loads(lines[0])["clock_gap"] is None

    def test_contention_fields_reach_the_history_line(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-109a: per-file time, run-average load and foreign pytest
        sessions are persisted, derived from the SAME sources main() reads.

        Mutations that must turn this red: dropping any new key from the
        whitelist in append_run_history; computing the load from the wrong pair
        of samples (start twice instead of start/end); not slicing
        top_slowest to 25 while top_files still sees every row.
        """
        import json as _json

        mod = load_runner_module()
        samples = iter([(100, 1000), (150, 2000)])  # start, end -> 95.0 %
        # The start-of-run environment probe also reads counters: park it so the
        # iterator below only feeds the run-window pair main() takes itself.
        monkeypatch.setattr(mod, "_probe_cpu_load", lambda window_s=0.3: (12.0, []))
        monkeypatch.setattr(mod, "_read_cpu_counters", lambda: next(samples))
        monkeypatch.setattr(
            mod,
            "_probe_foreign_pytest",
            lambda: ({"sessions": 2, "matched_procs": 5}, []),
        )
        rows = "\n".join(
            f"{0.5 + i / 100:.2f}s call     tests/unit/test_{'a' if i % 2 else 'b'}.py::t{i}"
            for i in range(40)
        )
        log = (
            "============ slowest durations ============\n"
            f"{rows}\n"
            "(7 durations < 0.005s hidden.  Use -vv to show these durations.)\n"
            "==================== 40 passed in 30.00s ====================\n"
        )
        _, hist_lines = self._stub_main_with_log(mod, tmp_path, monkeypatch, log)
        rec = _json.loads(hist_lines[0])
        assert rec["cpu_load_run_avg_pct"] == 95.0
        assert rec["foreign_pytest_at_end"] == {"sessions": 2, "matched_procs": 5}
        assert len(rec["top_slowest"]) == 25, "top_slowest stays bounded"
        assert rec["durations_rows"] == 40
        assert rec["durations_hidden"] == 7
        assert {f["file"] for f in rec["top_files"]} == {
            "tests/unit/test_a.py",
            "tests/unit/test_b.py",
        }
        # top_files sums EVERY row, not only the 25 kept in top_slowest.
        assert sum(f["rows"] for f in rec["top_files"]) == 40
        assert rec["durations_covered_s"] == round(
            sum(0.5 + i / 100 for i in range(40)), 2
        )

    def test_probe_failures_never_abort_the_run(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-109a fail-open: a raising probe leaves the run and its
        history line intact, with the contention fields at None."""
        import json as _json

        mod = load_runner_module()

        def _boom(*_a, **_k):
            raise OSError("probe exploded")

        monkeypatch.setattr(mod, "_read_cpu_counters", _boom)
        monkeypatch.setattr(mod, "_probe_foreign_pytest", _boom)
        summary, hist_lines = self._stub_main_with_log(
            mod, tmp_path, monkeypatch, _REAL_SUMMARY_LOG
        )
        assert summary["status"] == "finished"
        assert summary["exit_code"] == 0
        rec = _json.loads(hist_lines[0])
        assert rec["passed"] == 3757
        assert rec["cpu_load_run_avg_pct"] is None
        assert rec["foreign_pytest_at_end"] is None


class TestRunHistoryTestIsolation:
    """WOT-2026-021w barrera anti-contaminacion: ningun harness que llame main()
    debe escribir en el run_history.jsonl REAL del runtime.

    Origen (2026-07-11): desde 021w, main() llama append_run_history; los
    harnesses _stub_main PRE-EXISTENTES (TestFailedTestIdsInSummary /
    TestErrorTestIdsInSummary / test_baseline_carry_forward) parcheaban
    LAST_RUN_JSON/LOG pero NO RUN_HISTORY_JSONL -> contaminaron el jsonl real con
    entradas sinteticas (tested_commit_sha=abc123). Este guard lo caza en el
    futuro: si un main() de test escribe en el RUN_HISTORY_JSONL real, falla.
    """

    def test_main_does_not_write_the_real_run_history(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()

        # Sentinel: apunta el RUN_HISTORY_JSONL REAL del modulo a un fichero
        # centinela FUERA de cualquier tmp que un harness pudiera parchear, y
        # afirmalo intacto tras un main() que -bien aislado- debe escribir en
        # OTRO sitio (el tmp del harness), nunca aqui.
        sentinel = tmp_path / "REAL_runtime" / "run_history.jsonl"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("SENTINEL-UNTOUCHED\n", encoding="utf-8")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", sentinel)

        # Un harness BIEN aislado re-parchea RUN_HISTORY_JSONL a su propio tmp
        # (como hace _stub_main_with_log). Simulamos ese contrato: el harness
        # aislado escribe en harness_hist, NO en el sentinel.
        harness_hist = tmp_path / "harness" / "run_history.jsonl"
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", harness_hist)  # aislado
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "sha0")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()

        # El sentinel (que representa el run_history REAL cuando el harness lo
        # deja sin re-parchear) permanece intacto; el write fue al tmp aislado.
        assert sentinel.read_text(encoding="utf-8") == "SENTINEL-UNTOUCHED\n", (
            "un main() de test escribio en el RUN_HISTORY_JSONL no-aislado: "
            "el harness debe parchear RUN_HISTORY_JSONL a tmp_path"
        )
        assert harness_hist.exists(), "el harness aislado debe escribir en su tmp"

    def test_forgetful_harness_still_cannot_touch_real_run_history(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-022g: the STRUCTURAL barrier. A harness that calls main() and
        FORGETS to monkeypatch RUN_HISTORY_JSONL still does not pollute the real
        runtime telemetry, because the autouse fixture already redirected the
        default write path to a per-test tmp.

        This is what TestRunHistoryTestIsolation's single-body test could not
        guarantee: it only proved its OWN body was isolated. Here we deliberately
        OMIT the RUN_HISTORY_JSONL patch and rely on the structural default.

        Mutation: clear _RUN_HISTORY_REDIRECT in load_runner_module (disable the
        structural redirect) and this test RED-flags, because main() would write
        the real (module-default) run_history path.
        """
        mod = load_runner_module()

        # The default RUN_HISTORY_JSONL is ALREADY inside the per-test tmp thanks
        # to the autouse fixture. Capture it and assert main() writes THERE, never
        # under the real repo runtime dir.
        default_hist = Path(mod.RUN_HISTORY_JSONL)
        assert default_hist.is_relative_to(tmp_path), (
            "the autouse fixture must redirect RUN_HISTORY_JSONL into the test tmp"
        )
        assert not default_hist.is_relative_to(
            PROJECT_ROOT / ".agent" / "runtime" / "pytest-safe"
        ), "RUN_HISTORY_JSONL must NOT default to the real runtime dir under test"

        # A forgetful harness: patches only stream/lock, NOT RUN_HISTORY_JSONL.
        base = Path(mod.LAST_RUN_JSON).parent
        base.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "sha0")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()

        # main() wrote (if anything) to the isolated default path, inside tmp.
        assert default_hist.is_relative_to(tmp_path)


# =============================================================================
# WOT-2026-022i: Windows-safe PID liveness (SystemError no propaga, fail-safe)
# =============================================================================


class TestIsPidRunningWindowsSafe:
    """WOT-2026-022i: is_pid_running must never let os.kill's SystemError
    (Windows, foreign live pid) crash acquire_lock.

    Fail-safe conservative: on doubt treat the PID as alive so an active lock is
    never broken or released. Only an unambiguously-dead PID returns False.
    """

    def test_non_positive_pid_is_false(self) -> None:
        """pid <= 0 is never a live process (DoD invariant, unchanged)."""
        mod = load_runner_module()
        assert mod.is_pid_running(0) is False
        assert mod.is_pid_running(-1) is False

    def test_os_kill_systemerror_treated_as_alive(self, monkeypatch) -> None:
        """Mutation-critical: os.kill raising SystemError (Windows foreign live
        pid) must return True, not propagate.

        Restoring the pre-fix `os.kill(pid, 0)` with only `except OSError` lets
        SystemError escape (it is NOT an OSError) -> this test fails.
        """
        import os
        import shutil

        mod = load_runner_module()
        # Force the os.kill fallback (tasklist unavailable) so the SystemError
        # seam is exercised regardless of the host platform.
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)

        def _boom(pid: int, sig: int) -> None:
            raise SystemError("windows foreign live pid probe")

        monkeypatch.setattr(os, "kill", _boom)
        assert mod.is_pid_running(12345) is True

    def test_os_kill_process_lookup_error_is_dead(self, monkeypatch) -> None:
        """Unambiguously-dead PID (ProcessLookupError) stays False."""
        import os
        import shutil

        mod = load_runner_module()
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)

        def _dead(pid: int, sig: int) -> None:
            raise ProcessLookupError(3, "No such process")

        monkeypatch.setattr(os, "kill", _dead)
        assert mod.is_pid_running(99999) is False

    def test_os_kill_other_oserror_is_alive(self, monkeypatch) -> None:
        """A non-ProcessLookupError OSError (e.g. PermissionError) is
        inconclusive -> conservative alive (do not break a foreign lock)."""
        import os
        import shutil

        mod = load_runner_module()
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)

        def _denied(pid: int, sig: int) -> None:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(os, "kill", _denied)
        assert mod.is_pid_running(12345) is True

    @staticmethod
    def _force_windows_tasklist_branch(monkeypatch, shutil_mod) -> None:
        """Make the Windows `tasklist` branch of is_pid_running REACHABLE.

        is_pid_running gates that branch on ``os.name == "nt"``. Without forcing
        os.name, the branch is DEAD CODE on Linux: mocking shutil.which and
        subprocess.run has no effect because control never reaches them, and the
        call falls through to os.kill instead.

        That is what broke CI (Linux) while the suite was green on Windows: the
        tests passed locally by accident of the host platform, not because the
        seam worked. Forcing os.name exercises the branch on EVERY platform --
        the same approach the os.kill tests in this class already take
        ("the seam is exercised regardless of the host platform").
        """
        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setattr(
            shutil_mod,
            "which",
            lambda name, *a, **k: (
                "C:/fake/tasklist.EXE" if name == "tasklist" else None
            ),
        )

    def test_tasklist_miss_is_dead(self, monkeypatch) -> None:
        """Windows tasklist reports the PID absent -> unambiguously dead."""
        import shutil
        import subprocess

        mod = load_runner_module()
        self._force_windows_tasklist_branch(monkeypatch, shutil)

        class _Result:
            returncode = 0
            stdout = "INFO: No tasks are running which match the specified criteria.\n"

        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Result())
        assert mod.is_pid_running(99999) is False

    def test_tasklist_hit_is_alive(self, monkeypatch) -> None:
        """Windows tasklist reports the PID present -> alive."""
        import shutil
        import subprocess

        mod = load_runner_module()
        self._force_windows_tasklist_branch(monkeypatch, shutil)

        class _Result:
            returncode = 0
            stdout = "python.exe                  12345 Console                    1     60,000 K\n"

        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Result())
        assert mod.is_pid_running(12345) is True

    def test_tasklist_probe_error_is_alive(self, monkeypatch) -> None:
        """Any tasklist probe error (timeout / OSError) -> conservative alive."""
        import shutil
        import subprocess

        mod = load_runner_module()
        self._force_windows_tasklist_branch(monkeypatch, shutil)

        def _timeout(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 5)

        monkeypatch.setattr(subprocess, "run", _timeout)
        assert mod.is_pid_running(12345) is True

    def test_acquire_lock_problematic_pid_reports_active_not_crash(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """acquire_lock with a lock whose PID triggers the Windows-problematic
        SystemError must raise RuntimeError (lock activo), not crash.

        End-to-end: acquire_lock -> is_pid_running(lock_pid) -> SystemError is
        swallowed conservatively (alive) -> stale=False -> RuntimeError.
        """
        import json as _json
        import os
        import shutil

        mod = load_runner_module()
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        lock_file = runtime / "pytest.lock"
        monkeypatch.setattr(mod, "RUNTIME_DIR", runtime)
        monkeypatch.setattr(mod, "LOCK_FILE", lock_file)
        lock_file.write_text(
            _json.dumps(
                {
                    "pid": 12345,
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "cwd": str(tmp_path),
                }
            ),
            encoding="utf-8",
        )
        # Force the os.kill fallback to raise SystemError (the Windows bug).
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)

        def _boom(pid: int, sig: int) -> None:
            raise SystemError("windows foreign live pid probe")

        monkeypatch.setattr(os, "kill", _boom)
        with pytest.raises(RuntimeError):
            mod.acquire_lock(force_unlock=False)


class TestSuiteRegressionReportWiring:
    """WOT-2026-031a: the suite performance regression REPORT is wired post-suite.

    The reporter (scripts/suite_regression_report.py, WOT-2026-022q) existed and
    was tested but nobody invoked it. These tests prove: (1) main() actually
    invokes it after append_run_history, and (2) it is STRICTLY INFORMATIVE --
    a reporter that BLOWS UP must NEVER change main()'s exit_code.
    """

    def _run_main(
        self, mod, tmp_path: Path, monkeypatch, stream_return: tuple
    ) -> tuple[int, str]:
        """Run main() in a tmp-isolated env; return (exit_code, captured stdout)."""
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")

        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: stream_return)
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        lock_obj = {
            "pid": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "cwd": str(tmp_path),
        }
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mod.main()
        return code, buf.getvalue()

    def test_reporter_is_invoked_post_suite(self, tmp_path: Path, monkeypatch) -> None:
        """main() prints an [suite-regression] line -> the reporter IS wired.

        Without the WOT-2026-031a wiring, nothing invokes the reporter and the
        '[suite-regression]' marker never appears in main()'s stdout.
        """
        mod = load_runner_module()
        code, out = self._run_main(
            mod, tmp_path, monkeypatch, stream_return=(0, [], [], False)
        )
        assert code == 0
        assert "[suite-regression]" in out, (
            "main() must invoke suite_regression_report post-suite "
            "(no '[suite-regression]' marker -> reporter not wired)"
        )

    def test_reporter_exception_does_not_change_exit_code(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """MUTATION WITH TEETH: if the reporter RAISES, exit_code is unchanged.

        This isolates the 'never affects rc' invariant: we monkeypatch the
        reporter's analyze() to raise, and assert main() still returns the
        pytest exit_code (0). If the wiring were NOT fail-open (e.g. the call
        sat outside a try/except, or propagated the exception), main() would
        crash or return a non-zero code -- this test would then fail.
        """
        mod = load_runner_module()

        scripts_dir = str(PROJECT_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import suite_regression_report as srr

        def _boom(*a, **k):
            raise RuntimeError("reporter blew up mid-analysis")

        monkeypatch.setattr(srr, "analyze", _boom)

        code, _out = self._run_main(
            mod, tmp_path, monkeypatch, stream_return=(0, [], [], False)
        )
        assert code == 0, (
            "a reporter that raises must NOT change main()'s exit_code: "
            "the post-suite report is strictly informative and fail-open"
        )

    def test_reporter_nonzero_would_not_break_rc_on_red_suite(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """On a RED suite, exit_code stays the pytest code, unaffected by the report.

        The reporter never returns rc to main() (main ignores its return), but
        this guards the pairing: a failing pytest run keeps its own exit_code 1
        with the reporter wired in, and the report does not mask/alter it.
        """
        mod = load_runner_module()
        failing = ["tests/foo/test_bar.py::test_x"]
        code, out = self._run_main(
            mod, tmp_path, monkeypatch, stream_return=(1, failing, [], False)
        )
        assert code == 1, "red suite must keep exit_code 1 with the reporter wired"
        assert "[suite-regression]" in out


class TestEmitFailureFooter:
    """WOT-2026-017d: print a final, fail-open summary only for red runs."""

    def _prepare_main(
        self, mod, tmp_path: Path, monkeypatch, *, mock_reporter: bool = True
    ) -> None:
        """Isolate main() while keeping its real pytest subprocess path."""
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(mod, "release_cross_worktree_lock", lambda: None)
        monkeypatch.setattr(
            mod,
            "ensure_cross_worktree_slot",
            lambda **kwargs: (
                None,
                SimpleNamespace(
                    acquired=True,
                    holder=None,
                    relevo_holder=None,
                    forced_relevo_override=None,
                ),
            ),
        )
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        if mock_reporter:
            monkeypatch.setattr(mod, "emit_suite_regression_report", lambda: None)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "run_pytest_safe.py",
                "--level",
                "unit",
                "--allow-full-unit",
                "legacy footer harness",
                "--",
                "tests",
            ],
        )

    def _run_real_main(
        self, mod, tmp_path: Path, monkeypatch, *, mock_reporter: bool = True
    ) -> tuple[int, str]:
        """Run main() with stream_pytest and test discovery left real."""
        self._prepare_main(mod, tmp_path, monkeypatch, mock_reporter=mock_reporter)
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mod.main()
        return code, buf.getvalue()

    def test_real_red_run_emits_ids_as_last_line(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-01/m-06: two real failures produce the final footer with both ids."""
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_red.py").write_text(
            "def test_first():\n    assert False\n\ndef test_second():\n    assert False\n",
            encoding="utf-8",
        )
        mod = load_runner_module()
        code, out = self._run_real_main(mod, tmp_path, monkeypatch)
        lines = out.strip().splitlines()
        assert code == 1
        assert lines[-1].startswith("[pytest-safe] FALLO:")
        assert "2 fallidos" in lines[-1]
        assert "tests/test_red.py::test_first" in lines[-1]
        assert "tests/test_red.py::test_second" in lines[-1]

    def test_red_code_and_history_keys_match_without_footer(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-03/m-04: disabling only the footer preserves rc and JSONL schema."""

        def _make_red_fixture(root: Path) -> None:
            (root / "tests").mkdir(parents=True)
            (root / "tests" / "test_red.py").write_text(
                "def test_first():\n    assert False\n\ndef test_second():\n    assert False\n",
                encoding="utf-8",
            )

        without_root = tmp_path / "without_footer"
        with_root = tmp_path / "with_footer"
        _make_red_fixture(without_root)
        _make_red_fixture(with_root)

        without_mod = load_runner_module()
        monkeypatch.setattr(without_mod, "emit_failure_footer", lambda summary: None)
        without_code, _ = self._run_real_main(without_mod, without_root, monkeypatch)
        without_keys = set(
            json.loads(
                without_mod.RUN_HISTORY_JSONL.read_text(encoding="utf-8").splitlines()[
                    -1
                ]
            )
        )

        with_mod = load_runner_module()
        with_code, _ = self._run_real_main(with_mod, with_root, monkeypatch)
        with_keys = set(
            json.loads(
                with_mod.RUN_HISTORY_JSONL.read_text(encoding="utf-8").splitlines()[-1]
            )
        )

        assert without_code == with_code == 1
        assert without_keys == with_keys

    def test_footer_is_after_suite_regression_report(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-06: the real regression reporter precedes the final footer."""
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_red.py").write_text(
            "def test_first():\n    assert False\n\ndef test_second():\n    assert False\n",
            encoding="utf-8",
        )
        mod = load_runner_module()
        code, out = self._run_real_main(mod, tmp_path, monkeypatch, mock_reporter=False)
        lines = out.strip().splitlines()
        assert code == 1
        assert "[suite-regression]" in out
        assert lines[-1].startswith("[pytest-safe] FALLO:")

    def test_real_green_run_has_no_failure_footer(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """m-02: a real passing test does not emit a failure footer."""
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_green.py").write_text(
            "def test_green():\n    assert True\n", encoding="utf-8"
        )
        mod = load_runner_module()
        code, out = self._run_real_main(mod, tmp_path, monkeypatch)
        assert code == 0
        assert "[pytest-safe] FALLO:" not in out

    def test_incomplete_enumeration_is_fail_open(self, capsys) -> None:
        """m-07: incomplete enumeration still reports counts and JSON path."""
        mod = load_runner_module()
        mod.emit_failure_footer(
            {
                "status": "finished",
                "failed_count": 1,
                "errors": 0,
                "enumeration_status": "incomplete",
            }
        )
        line = capsys.readouterr().out.strip()
        assert "1 fallidos, 0 errores" in line
        assert "enumeracion incompleta" in line
        assert str(mod.LAST_RUN_JSON) in line

    def test_footer_exception_does_not_escape(self) -> None:
        """m-05: even a summary accessor failure is swallowed by the emitter."""
        mod = load_runner_module()

        class BrokenSummary(dict):
            def get(self, key, default=None):
                raise RuntimeError(key)

        mod.emit_failure_footer(BrokenSummary())


class TestStampSurvivesMutatingHooks:
    """WOT-2026-040n: the stamp is re-resolved when the measurement window
    CLOSES, and that re-stamp is strictly conditioned on the 040t invariant.

    The point of this class is the ASYMMETRY, because without it the fix reads
    like a bypass of WOT-2026-040t:

      * tree only REFORMATTED by the mutating pre-commit hooks (after the
        window) -> the run stays valid and the stamp follows the delivery HEAD,
        so pre_handoff_guard stops firing `stale_run` on legitimate work.
      * tree MOVED DURING the suite (stash/reset/checkout) -> 040t invalidates
        the run and the stamp must NOT be refreshed; re-stamping there would
        launder exactly the contaminated run 040t exists to catch.
      * window NOT VERIFIABLE (no pre-snapshot) -> also no re-stamp: absence of
        a violation is not proof of stability.

    [NON-REVERSE-CLASSICAL: fija la asimetria de un reordenamiento; el rojo
    previo lo da el probe de DoD del vuelo, no un bug con node-id.]
    """

    def _run_main(
        self,
        mod,
        tmp_path: Path,
        monkeypatch,
        *,
        head_seq: list[str],
        invariant_raises: BaseException | None = None,
        capture_raises: BaseException | None = None,
        post_status: str = "",
        stream_pytest_override=None,
        recorded: list | None = None,
        seal_dir: Path | None = None,
    ) -> dict:
        """Drive main() with a delivery HEAD that CHANGES between the run-start
        stamp and the window close (that is what the mutating hooks do).

        ``head_seq`` is consumed one value per _delivery_head_sha() call, so the
        first call (run start) and the last (re-stamp) can differ.
        """
        base = seal_dir or tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
        if recorded is None:
            recorded = []
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")

        pending = list(head_seq)

        def _fake_head() -> str:
            return pending.pop(0) if len(pending) > 1 else pending[0]

        monkeypatch.setattr(mod, "_delivery_head_sha", _fake_head)

        if capture_raises is not None:

            def _raise_capture(_root, **_kw):
                recorded.append(("capture", _kw.get("ignore_paths")))
                raise capture_raises

            monkeypatch.setattr(mod, "_invariant_capture_state", _raise_capture)
        else:
            # A REAL WorktreeState: main() reads .head/.status/.head_reflog_len
            # to build audit_state_pre. A bare object() would raise there and
            # silently route this harness down the "unverifiable window" path --
            # i.e. the stable-window test would pass for the wrong reason.
            from scripts.worktree_audit_invariant import WorktreeState

            # First call = pre-snapshot (clean). Later calls = the post-window
            # capture the re-stamp makes, which may report a DIRTY tree.
            _captures = {"n": 0}

            def _capture(_root, **_kw):
                recorded.append(("capture", _kw.get("ignore_paths")))
                _captures["n"] += 1
                status = post_status if _captures["n"] > 1 else ""
                return WorktreeState(head="h", status=status, head_reflog_len=1)

            monkeypatch.setattr(mod, "_invariant_capture_state", _capture)

        def _verify(_root, _pre, **_kw):
            recorded.append(("verify", _kw.get("ignore_paths")))
            if invariant_raises is not None:
                raise invariant_raises
            return None

        monkeypatch.setattr(mod, "_invariant_verify_unchanged", _verify)

        monkeypatch.setattr(
            mod,
            "stream_pytest",
            stream_pytest_override or (lambda cmd: (0, [], [], False)),
        )
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        mod.main()
        return json.loads((base / "last-run.json").read_text(encoding="utf-8"))

    def test_stamp_follows_head_when_only_hooks_rewrote_the_tree(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The defect being closed: hooks rewrite the tree AFTER the window, so
        the commit lands on a new HEAD. The stamp must describe the tree that
        was actually measured, not the pre-hook HEAD.

        Mutation: delete the re-stamp block in main() and this goes RED
        (tested_commit_sha stays at the run-start value 'pre_hooks').
        """
        mod = load_runner_module()
        data = self._run_main(
            mod, tmp_path, monkeypatch, head_seq=["pre_hooks", "post_hooks"]
        )
        assert data.get("audit_window_invalidated") is None
        assert data["tested_commit_sha"] == "post_hooks", (
            "with a stable measurement window the stamp must be re-resolved at "
            "window close, so the handoff gate stops seeing a false stale_run"
        )

    def test_audit_window_calls_ignore_the_runner_own_seal_and_log(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-073e (Pieza b): the three audit-window calls (pre-snapshot,
        verify, re-stamp capture) receive the SAME ignore set, with the seal and
        its log relative to the delivery root and '/'-separated.

        WOT-2026-079c: the ignore set also includes the full LIVE_SURFACES_REL
        from pre_handoff_guard (work_plan.md, TURN.md, STATE.md, execution_log.md,
        notifications.md, review_queue.md, backlog.md, archive/, _archive/, and
        all runtime surfaces) so the seal survives session-close writes.

        Mutation: drop `ignore_paths=` from any of the three calls, or the
        `.replace("\\\\", "/")`, and this goes RED.
        """
        from scripts.pre_handoff_guard import LIVE_SURFACES_REL

        mod = load_runner_module()
        recorded: list = []
        self._run_main(
            mod,
            tmp_path,
            monkeypatch,
            head_seq=["pre_hooks", "post_hooks"],
            recorded=recorded,
        )
        expected = frozenset(
            [
                ".agent/runtime/pytest-safe/last-run.json",
                ".agent/runtime/pytest-safe/last-run.log",
                *sorted(LIVE_SURFACES_REL),
            ]
        )
        assert [kind for kind, _ in recorded] == ["capture", "verify", "capture"], (
            recorded
        )
        for _kind, paths in recorded:
            assert paths == expected, (
                f"ignore_paths debe incluir el sello + LIVE_SURFACES_REL; "
                f"kind={_kind}, diff_extra={set(paths) - set(expected)}, "
                f"diff_missing={set(expected) - set(paths)}"
            )

    def test_audit_window_ignore_set_is_empty_when_seal_is_outside_repo(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-073e (Pieza b): a seal outside the delivery repo cannot
        alter its porcelain, so it is not added to the ignore set.

        WOT-2026-079c: the live surfaces from pre_handoff_guard::LIVE_SURFACES_REL
        ALWAYS enter ignore_paths (independent of the seal location), so the set
        is never empty -- only the seal paths change.
        """
        from scripts.pre_handoff_guard import LIVE_SURFACES_REL

        mod = load_runner_module()
        recorded: list = []
        repo = tmp_path / "repo"
        repo.mkdir()
        self._run_main(
            mod,
            repo,
            monkeypatch,
            head_seq=["pre_hooks", "post_hooks"],
            recorded=recorded,
            seal_dir=tmp_path / "outside" / "pytest-safe",
        )
        assert recorded, "the audit window must still be captured"
        # seal files absent (outside repo), but LIVE_SURFACES_REL always present
        viva = set(LIVE_SURFACES_REL)
        for _kind, paths in recorded:
            assert set(paths) == viva, (
                f"ignore_paths debe ser EXACTAMENTE LIVE_SURFACES_REL (sin sello); "
                f"kind={_kind}, diff_extra={set(paths) - viva}, diff_missing={viva - set(paths)}"
            )

    def test_viva_surfaces_in_ignore_paths(self, tmp_path: Path, monkeypatch):
        """WOT-2026-079c: the audit window ignore set must include the full
        LIVE_SURFACES_REL from pre_handoff_guard so a session-close that writes
        any tracked surface (e.g. _archive/backlog_done.md, archive/) during the
        measurement window does NOT invalidate the seal.

        The full ignore set = seal files + LIVE_SURFACES_REL.

        MUTATION (DoD): drop a surface from LIVE_SURFACES_REL in the import
        -> that surface appears in porcelain post -> verify_unchanged sees it
        -> raises. Test goes RED.
        """
        from scripts.pre_handoff_guard import LIVE_SURFACES_REL

        mod = load_runner_module()
        recorded: list = []
        self._run_main(
            mod,
            tmp_path,
            monkeypatch,
            head_seq=["h0", "h0"],
            recorded=recorded,
        )
        # The full ignore set = seal files + LIVE_SURFACES_REL.
        seal_files = frozenset(
            [
                ".agent/runtime/pytest-safe/last-run.json",
                ".agent/runtime/pytest-safe/last-run.log",
            ]
        )
        expected = seal_files | set(LIVE_SURFACES_REL)
        for _kind, paths in recorded:
            assert set(paths) == expected, (
                f"ignore_paths debe ser seal + LIVE_SURFACES_REL; "
                f"kind={_kind}, diff_extra={set(paths) - expected}, "
                f"diff_missing={expected - set(paths)}"
            )

    def test_e2e_simulated_close_touches_viva_surfaces_seal_survives(  # noqa: C901
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-079c r2: e2e simulated session-close that writes live
        surfaces + the seal survives despite those writes (because the ignore
        set covers LIVE_SURFACES_REL).

        Simulates a close that touches _archive/backlog_done.md, archive/,
        work_plan.md, execution_log.md, TURN.md, STATE.md, backlog.md and
        last-run.json (the seal). The pytest-safe seal must NOT invalidate
        because all those paths are in the ignore set.

        MUTATION (DoD): eliminar _archive/backlog_done.md de
        LIVE_SURFACES_REL -> la escritura del close genera diff post ->
        verify_unchanged raise -> seal invalida. Test ROJO.
        """
        import json as _json

        from scripts.pre_handoff_guard import LIVE_SURFACES_REL

        mod = load_runner_module()

        # 1. Set up a git repo with tracked files that simulate live surfaces.
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".agent").mkdir()
        collab = repo / ".agent" / "collaboration"
        collab.mkdir()
        runtime = repo / ".agent" / "runtime"
        runtime.mkdir()
        pytest_safe = runtime / "pytest-safe"
        pytest_safe.mkdir()
        archive_collab = collab / "_archive"
        archive_collab.mkdir()
        archive_collab_archive = collab / "archive"
        archive_collab_archive.mkdir()

        # Git-init so the invariant has a real repo.
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # Create tracked files that simulate what session-close writes.
        # Some LIVE_SURFACES_REL entries end with '/' (directories): skip them
        # for write_text -- the ignore_paths set covers the directory prefix so
        # any file under it is already excluded.
        tracked_files: dict[str, str] = {}
        viva_paths_in_repo: list[str] = []
        for rel in LIVE_SURFACES_REL:
            if rel.endswith("/"):
                continue
            fpath = repo / rel
            fpath.parent.mkdir(parents=True, exist_ok=True)
            try:
                content = f"content-{rel}"
                fpath.write_text(content, encoding="utf-8")
                tracked_files[rel] = content
                viva_paths_in_repo.append(rel)
            except (PermissionError, OSError):
                # Some paths may be reserved or protected on this platform.
                pass

        # Also create the seal file (last-run.json).
        seal_content = {
            "tested_commit_sha": "a" * 40,
            "last_run": {"exit_code": 0, "timestamp": "2026-01-01T00:00:00Z"},
        }
        last_run_json = pytest_safe / "last-run.json"
        last_run_json.write_text(_json.dumps(seal_content), encoding="utf-8")

        # Commit everything.
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        # 2. Monkeypatch: the simulated close modifies viva surfaces DURING
        # the pytest run window (between capture and verify).
        modified_files: dict[str, str] = {}

        def _simulate_close_during_window():
            """Called between capture and verify to simulate session-close."""
            for rel, content in tracked_files.items():
                fpath = repo / rel
                fpath.write_text(content + "-modified", encoding="utf-8")
                modified_files[rel] = content + "-modified"

        # We need to hook into the audit window between capture and verify.
        # The harness _run_main patches capture_state and verify_unchanged;
        # we add a between-hook.
        recorded: list = []
        between_call = {"fired": False}

        orig_capture = mod._invariant_capture_state

        def _patched_capture(root, **kw):
            ignore = kw.get("ignore_paths", set())
            result = orig_capture(root, **kw)
            recorded.append(("capture", ignore))
            return result

        def _patched_verify(root, pre, **kw):
            ignore = kw.get("ignore_paths", set())
            recorded.append(("verify", ignore))
            # Simulate: between capture and verify, a close modifies files.
            if not between_call["fired"]:
                between_call["fired"] = True
                _simulate_close_during_window()
            return mod._invariant_verify_unchanged(root, pre, **kw)

        monkeypatch.setattr(mod, "_invariant_capture_state", _patched_capture)
        monkeypatch.setattr(mod, "_invariant_verify_unchanged", _patched_verify)

        # Setup pytest-safe environment.
        base = pytest_safe
        monkeypatch.setattr(mod, "PROJECT_ROOT", repo)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", repo)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", repo)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")

        pending = ["head_start", "head_start"]

        def _fake_head() -> str:
            return pending.pop(0) if len(pending) > 1 else pending[0]

        monkeypatch.setattr(mod, "_delivery_head_sha", _fake_head)
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        lock_obj = {
            "pid": 0,
            "started_at": "2026-01-01T00:00:00+00:00",
            "cwd": str(repo),
        }
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = mod.main()

        # Verify: seal did NOT invalidate (ignore_paths covers LIVE_SURFACES_REL).
        assert code == 0, (
            f"seal should survive live-surface writes; exit_code={code}, "
            f"modified={list(modified_files.keys())}"
        )
        # Verify the ignore set covered every live surface.
        viva_set = set(LIVE_SURFACES_REL)
        for _kind, paths in recorded:
            assert viva_set.issubset(set(paths)), (
                f"ignore_paths must include LIVE_SURFACES_REL; "
                f"kind={_kind}, missing={viva_set - set(paths)}"
            )
        assert between_call["fired"], "the between-hook must have fired"

    def test_stamp_is_not_refreshed_when_tree_moved_during_the_run(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The other half of the asymmetry -- this is what keeps the fix from
        being a bypass of WOT-2026-040t.

        Mutation: drop the `audit_window_invalidated` condition from the
        re-stamp guard and this goes RED, because a contaminated run would then
        get a stamp matching the delivery HEAD and look handoff-ready.
        """
        mod = load_runner_module()
        violation = mod._AuditInvariantViolation("MEDICION INVALIDADA: test")
        data = self._run_main(
            mod,
            tmp_path,
            monkeypatch,
            head_seq=["pre_hooks", "post_hooks"],
            invariant_raises=violation,
        )
        assert data.get("audit_window_invalidated"), "040t must invalidate this run"
        assert data["tested_commit_sha"] == "pre_hooks", (
            "a run whose tree moved DURING the suite must NOT be re-stamped: "
            "that would launder the contaminated run 040t exists to catch"
        )
        assert data["exit_code"] == 1, "an invalidated window must not stay green"

    def test_crash_persists_a_stamp_marked_provisional(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-040n review A-1 (negative case). The re-stamp lives inside
        the `try`; a crash jumps to the `finally`, which persists the summary
        with the RUN-START sha. That stale stamp must not be indistinguishable
        from a validated one.

        Mutation: delete the "provisional_at_run_start" stamp_scope seed and
        this goes RED -- last-run.json would carry a stale SHA with no field
        saying so.
        """
        mod = load_runner_module()
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)

        def _boom(_cmd):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            self._run_main(
                mod,
                tmp_path,
                monkeypatch,
                head_seq=["pre_hooks", "post_hooks"],
                stream_pytest_override=_boom,
            )

        data = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
        assert data["tested_commit_sha"] == "pre_hooks", (
            "the finally persists the run-start sha after a crash"
        )
        assert data["stamp_scope"] == "provisional_at_run_start", (
            "a stamp persisted by the crash path must declare itself "
            "provisional; otherwise it reads as validated"
        )

    def test_revalidated_stamp_records_tree_dirtiness(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WOT-2026-040n review A-2. A re-stamp over a DIRTY tree still names a
        commit the working tree does not match, so the stamp must say so.

        Mutation: drop the stamp_tree_dirty capture and this goes RED.
        """
        mod = load_runner_module()
        data = self._run_main(
            mod,
            tmp_path,
            monkeypatch,
            head_seq=["pre_hooks", "post_hooks"],
            post_status=" M scripts/run_pytest_safe.py\n",
        )
        assert data["tested_commit_sha"] == "post_hooks"
        assert data["stamp_scope"] == "revalidated_at_window_close"
        assert data["stamp_tree_dirty"] is True, (
            "a re-stamp over a dirty tree must record that the tree does not "
            "match the commit it names"
        )
        assert data["stamp_status_entries"] == 1

    def test_stamp_is_not_refreshed_when_window_is_unverifiable(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """No pre-snapshot => the window is 'not verified', never 'verified
        stable'. Absence of a violation is not proof of stability.

        Mutation: weaken the guard to `not summary.get(...)` alone (dropping the
        `_audit_state_pre is not None` requirement) and this goes RED.
        """
        mod = load_runner_module()
        data = self._run_main(
            mod,
            tmp_path,
            monkeypatch,
            head_seq=["pre_hooks", "post_hooks"],
            capture_raises=RuntimeError("git unavailable"),
        )
        assert data["tested_commit_sha"] == "pre_hooks", (
            "an unverifiable window must not be re-stamped: that would assert a "
            "stability nobody measured"
        )


# ---------------- WOT-2026-055j: exit 5 (no tests collected) no acredita ---------
def test_exit_5_marks_last_run_as_no_tests_collected():
    """WOT-2026-055j (b): `exit_code: 5` (pytest: ningun test recolectado) deja el
    status en `no-tests-collected`, NO en `finished`, y anade la marca explicita.

    Medido 2026-08-12: un last-run.json del DESTINO con exit_code 5 y 1 segundo de
    duracion acreditaba `status: finished` para cualquier lector -- indistinguible
    de una corrida legitima -- y una lente con repo_root=destino emitio un BLOCKER
    falso. Sin esta marca, el artefacto miente sobre si midio algo.

    MUTACION QUE LA MATA: revertir la rama `exit_code == 5` -> este test cae.
    """
    rps = load_runner_module()
    summary = {"status": "finished", "exit_code": 5}
    rps._mark_no_tests_collected(5, summary)

    assert summary["status"] == "no-tests-collected", summary
    assert summary["no_tests_collected"] is True, summary
    assert summary["exit_code"] == 5, "conserva el 5: ningun gate verde lo acepta"


def test_non_zero_non_five_status_unchanged_by_marker():
    """WOT-2026-055j (d) CONTROL NEGATIVO: los demas exit codes no se tocan; una
    corrida legitima (exit 0) queda `finished` sin marca de no-acreditacion."""
    rps = load_runner_module()
    for code in (0, 1, 2):
        summary = {"status": "finished", "exit_code": code}
        rps._mark_no_tests_collected(code, summary)
        assert summary["status"] == "finished", f"exit {code}"
        assert "no_tests_collected" not in summary, f"exit {code}"


# ---------------------------------------------------------------------------
# WOT-2026-062e: environment probes, dead-run reconciliation, preflight
# ---------------------------------------------------------------------------


class TestCollectEnvironment:
    """WOT-2026-062e (Pieza A): _collect_environment returns expected keys."""

    def test_returns_all_required_keys(self, monkeypatch) -> None:
        """_collect_environment returns a dict with all required keys."""
        rps = load_runner_module()
        # Mock _get_wmi_attribute to return predictable values
        monkeypatch.setattr(
            rps,
            "_get_wmi_attribute",
            lambda attr: (
                "1000" if "Memory" in attr else "50" if "Load" in attr else None
            ),
        )
        monkeypatch.setattr(
            rps, "_run_cmd", lambda cmd, timeout=10.0: _fake_run_cmd(cmd)
        )

        env = rps._collect_environment()

        required_keys = [
            "ram_free_mb",
            "ram_used_pct",
            "process_count",
            "cpu_load_pct",
            "spawn_ms_mean",
            "probe_cost_s",
            "probe_errors",
            "verdict_env",
        ]
        for key in required_keys:
            assert key in env, f"falta clave {key}"
        assert "core_longpaths" in env["verdict_env"]

    def test_unconfigured_core_longpaths_is_declared_as_none(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """An absent local/global Git setting is explicit and never raises."""
        rps = load_runner_module()
        monkeypatch.setattr(rps, "PROJECT_ROOT", tmp_path)
        empty_global_config = tmp_path / "empty_gitconfig"
        empty_global_config.write_text("", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_global_config))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

        verdict_env = rps._collect_verdict_env()

        assert verdict_env["core_longpaths"] is None

    def test_global_core_longpaths_is_ignored_when_global_config_is_isolated(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A true host-like global setting cannot leak into the isolated probe."""
        rps = load_runner_module()
        monkeypatch.setattr(rps, "PROJECT_ROOT", tmp_path)

        host_global_config = tmp_path / "host_global_gitconfig"
        host_global_config.write_text("[core]\n\tlongpaths = true\n", encoding="utf-8")
        # Simulate an already-inherited GIT_CONFIG_GLOBAL pointing at a
        # true-declaring file (stand-in for a real ~/.gitconfig with
        # core.longpaths=true), then apply the isolation override on top of
        # it: deleting the two lines below must make this test see True
        # instead of None, so the override is exercised, not merely present.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_global_config))
        empty_global_config = tmp_path / "empty_gitconfig"
        empty_global_config.write_text("", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_global_config))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

        verdict_env = rps._collect_verdict_env()

        assert verdict_env["core_longpaths"] is None

    def test_global_core_longpaths_leaks_without_isolation(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The unisolated global value is the defect the regression test prevents."""
        rps = load_runner_module()
        monkeypatch.setattr(rps, "PROJECT_ROOT", tmp_path)

        global_config = tmp_path / "global_gitconfig"
        global_config.write_text("[core]\n\tlongpaths = true\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
        monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)

        assert rps._probe_git_core_longpaths() is True

    def test_local_longpaths_routes_share_commit_and_separate_outcomes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """b-01/b-05: compare two seal runs from one commit using local config.

        This chooses the reproducible local-configuration alternative allowed
        by WOT-2026-100h instead of creating a real cwd at the Windows
        MAX_PATH boundary. The fixture has one commit; changing only its local
        ``core.longpaths`` value models the long-route risk (false, rc 1) and
        the short-route green case (true, rc 0). The runner's actual seal
        output supplies the compared output, and traced commands prove that no
        ``git config --global`` invocation is involved.
        """
        rps = load_runner_module()
        repo = tmp_path / "longpaths-fixture"
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "--local", "user.email", "test@example.invalid"],
            cwd=repo,
            check=True,
        )
        subprocess.run(
            ["git", "config", "--local", "user.name", "pytest fixture"],
            cwd=repo,
            check=True,
        )
        (repo / "marker.txt").write_text("same commit\n", encoding="utf-8")
        subprocess.run(["git", "add", "marker.txt"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "--quiet", "-m", "fixture"], cwd=repo, check=True
        )

        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
            "from pathlib import Path\n"
            "from scripts import run_pytest_safe as rps\n"
            "rps.PROJECT_ROOT = Path.cwd()\n"
            "seal = rps._collect_verdict_env()\n"
            "print(json.dumps(seal, sort_keys=True))\n"
            "raise SystemExit(0 if seal['core_longpaths'] else 1)\n"
        )

        def run_route(value: str) -> tuple[str, str, int]:
            subprocess.run(
                ["git", "config", "--local", "core.longpaths", value],
                cwd=repo,
                check=True,
            )
            result = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=repo,
                check=False,
                capture_output=True,
                text=True,
            )
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            return commit, result.stdout.strip(), result.returncode

        long_route = run_route("false")
        short_route = run_route("true")

        assert long_route[0] == short_route[0]
        assert long_route[1] != short_route[1]
        assert long_route[2] == 1
        assert short_route[2] == 0

        calls: list[list[str]] = []
        real_run_cmd = rps._run_cmd

        def traced_run_cmd(cmd, timeout=10.0, env=None):
            calls.append(list(cmd))
            return real_run_cmd(cmd, timeout=timeout, env=env)

        monkeypatch.setattr(rps, "_run_cmd", traced_run_cmd)
        monkeypatch.setattr(rps, "PROJECT_ROOT", repo)
        assert rps._probe_git_core_longpaths() is True
        config_calls = [call for call in calls if "core.longpaths" in call]
        assert config_calls
        assert all("--global" not in call for call in config_calls)

    def test_probe_errors_empty_on_success(self, monkeypatch) -> None:
        """When all probes succeed, probe_errors is empty.

        WOT-2026-070n: este test parcheaba `_run_cmd` (que ya simula tasklist
        via `_fake_run_cmd`) pero NO `shutil.which`. En Windows daba igual
        porque `tasklist` existe de verdad; en el runner Linux de CI
        `_probe_process_count` sale por su rama de guarda
        (`run_pytest_safe.py:464-467`) y anade "tasklist: not found" ANTES de
        llegar a `_run_cmd`, asi que el mock nunca se ejercitaba. Mock drift
        del libro: el patch apunta a `_run_cmd` y el codigo consulta `which`.

        El fallo estaba en el TEST, no en el codigo: `_probe_process_count`
        degrada correctamente cuando la herramienta no existe. Lo que el test
        quiere afirmar es "con todas las sondas disponibles y funcionando, no
        hay errores", y para eso la disponibilidad tambien hay que simularla.
        """
        rps = load_runner_module()
        monkeypatch.setattr(
            rps,
            "_get_wmi_attribute",
            lambda attr: (
                "1000" if "Memory" in attr else "50" if "Load" in attr else None
            ),
        )
        monkeypatch.setattr(
            rps, "_run_cmd", lambda cmd, timeout=10.0: _fake_run_cmd(cmd)
        )
        # La sonda resuelve la herramienta ANTES de invocarla: sin esto el test
        # mide la ausencia de tasklist en el SO, no el camino de exito.
        monkeypatch.setattr(
            rps.shutil, "which", lambda name: f"/usr/bin/{name}", raising=True
        )

        env = rps._collect_environment()

        assert env["probe_errors"] == [], (
            f"probe_errors no vacio: {env['probe_errors']}"
        )

    def test_probe_errors_on_failure(self, monkeypatch) -> None:
        """When probes fail, probe_errors lists the failures."""
        rps = load_runner_module()
        monkeypatch.setattr(
            rps, "_get_wmi_attribute", lambda attr: None
        )  # all WMI fails
        monkeypatch.setattr(
            rps, "_run_cmd", lambda cmd, timeout=10.0: None
        )  # all cmds fail

        env = rps._collect_environment()

        assert len(env["probe_errors"]) > 0, "probe_errors deberia tener fallos"


class TestWriteJsonFsync:
    """WOT-2026-062e (Pieza A): write_json with fsync persists data."""

    def test_write_json_without_fsync(self, tmp_path: Path) -> None:
        """write_json without fsync does NOT call os.fsync."""
        rps = load_runner_module()
        test_file = tmp_path / "test.json"
        with patch.object(rps, "os", autospec=True) as mock_os:
            rps.write_json(test_file, {"key": "value"})
            mock_os.open.assert_not_called()
            mock_os.fsync.assert_not_called()

    def test_write_json_with_fsync(self, tmp_path: Path) -> None:
        """write_json with fsync=True calls os.fsync on the file descriptor."""
        rps = load_runner_module()
        test_file = tmp_path / "test_fsync.json"
        with patch.object(rps, "os", autospec=True) as mock_os:
            rps.write_json(test_file, {"key": "value"}, fsync=True)
            assert mock_os.open.called, (
                "fsync=True debe llamar os.open para obtener el fd"
            )
            assert mock_os.fsync.called, "fsync=True debe llamar os.fsync con el fd"
            # Verificar que os.fsync se llamó con el fd devuelto por os.open
            fd_returned = mock_os.open.return_value
            fsync_arg = mock_os.fsync.call_args[0][0]
            assert fsync_arg is fd_returned, (
                "os.fsync debe recibir el fd devuelto por os.open"
            )


class TestReconcileDeadRun:
    """WOT-2026-062e (Pieza B): dead-run reconciliation."""

    def test_no_reconcile_when_no_last_run(self, tmp_path: Path, monkeypatch) -> None:
        """When last-run.json does not exist, nothing happens."""
        rps = load_runner_module()
        monkeypatch.setattr(rps, "LAST_RUN_JSON", tmp_path / "last-run.json")
        monkeypatch.setattr(rps, "LOCK_FILE", tmp_path / "pytest.lock")
        # No last-run.json created
        rps._reconcile_dead_run()
        # No crash, no side effects
        assert not (tmp_path / "last-run.json").exists()

    def test_no_reconcile_when_status_finished(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """When last-run.json has status=finished, nothing happens."""
        rps = load_runner_module()
        last_run = tmp_path / "last-run.json"
        last_run.write_text(
            json.dumps({"status": "finished", "exit_code": 0}), encoding="utf-8"
        )
        monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
        monkeypatch.setattr(rps, "LOCK_FILE", tmp_path / "pytest.lock")
        monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", tmp_path / "run_history.jsonl")
        monkeypatch.setattr(rps, "is_pid_running", lambda pid: False)

        rps._reconcile_dead_run()

        # last-run.json unchanged
        data = json.loads(last_run.read_text(encoding="utf-8"))
        assert data["status"] == "finished"

    def test_reconcile_dead_run_appends_aborted(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A dead run (status=started, dead PID) is reconciled as aborted."""
        rps = load_runner_module()
        last_run = tmp_path / "last-run.json"
        last_run.write_text(
            json.dumps(
                {
                    "status": "started",
                    "exit_code": None,
                    "started_at": "2026-01-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        lock_file = tmp_path / "pytest.lock"
        lock_file.write_text(json.dumps({"pid": 99999}), encoding="utf-8")
        monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
        monkeypatch.setattr(rps, "LOCK_FILE", lock_file)
        monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", tmp_path / "run_history.jsonl")
        # PID 99999 is dead
        monkeypatch.setattr(rps, "is_pid_running", lambda pid: False)

        rps._reconcile_dead_run()

        # last-run.json now shows aborted
        data = json.loads(last_run.read_text(encoding="utf-8"))
        assert data["status"] == "aborted", f"expected aborted, got {data['status']}"
        assert "reconciled_at" in data

        # run_history.jsonl has an aborted record
        history = tmp_path / "run_history.jsonl"
        assert history.exists()
        lines = [
            line
            for line in history.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) >= 1
        last_line = json.loads(lines[-1])
        assert last_line["status"] == "aborted"


class TestEmitEnvPreflight:
    """WOT-2026-062e (Pieza C): preflight RAM warning (non-blocking)."""

    def test_warning_when_ram_low(self, monkeypatch, capsys) -> None:
        """When ram_free_mb < 2048, a WARN is printed."""
        rps = load_runner_module()
        env = {"ram_free_mb": 1024.0, "ram_used_pct": 96.0}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" in captured.out, "debe imprimir WARN cuando RAM es baja"
        assert "1024" in captured.out

    def test_no_warning_when_ram_sufficient(self, monkeypatch, capsys) -> None:
        """When ram_free_mb >= 2048, no WARN is printed."""
        rps = load_runner_module()
        env = {"ram_free_mb": 4096.0, "ram_used_pct": 80.0}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" not in captured.out, (
            "no debe imprimir WARN cuando RAM es suficiente"
        )

    def test_no_warning_when_ram_missing(self, monkeypatch, capsys) -> None:
        """When ram_free_mb is missing, no crash and no WARN."""
        rps = load_runner_module()
        env: dict = {}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" not in captured.out

    def test_warn_when_tmp_path_base_too_long(self, capsys) -> None:
        """A long tmp_path base emits a non-blocking MAX_PATH warning."""
        rps = load_runner_module()
        rps._emit_env_preflight({"tmp_base_chars": 131})
        captured = capsys.readouterr()
        assert "WARN" in captured.err
        assert "131" in captured.err
        assert "tmp_path" in captured.err

    def test_no_warning_when_tmp_path_base_is_short(self, capsys) -> None:
        """A short tmp_path base stays silent."""
        rps = load_runner_module()
        rps._emit_env_preflight({"tmp_base_chars": 130})
        captured = capsys.readouterr()
        assert "WARN" not in captured.err


def test_sleep_preflight_warns_and_records_when_ac_nonzero(capsys) -> None:
    """An active AC timeout is visible and remains non-blocking."""
    rps = load_runner_module()
    env = {"probe_errors": []}
    rps._apply_sleep_preflight("all", env, probe=lambda: (1800, []))
    output = capsys.readouterr().out
    assert "1800" in output
    assert "powercfg /change standby-timeout-ac 0" in output
    assert env["sleep_ac_seconds"] == 1800


def test_sleep_preflight_silent_and_records_zero_when_ac_zero(capsys) -> None:
    """A measured zero timeout records zero without a warning or skip."""
    rps = load_runner_module()
    env = {"probe_errors": []}
    rps._apply_sleep_preflight("all", env, probe=lambda: (0, []))
    output = capsys.readouterr().out
    assert "WARN" not in output
    assert "SKIP" not in output
    assert env["sleep_ac_seconds"] == 0


def test_sleep_preflight_does_nothing_when_not_level_all(capsys) -> None:
    """Non-canonical levels do not consult or add the sleep field."""
    rps = load_runner_module()
    called = False

    def probe():
        nonlocal called
        called = True
        return 1800, []

    env = {"probe_errors": []}
    rps._apply_sleep_preflight("unit", env, probe=probe)
    assert called is False
    assert "sleep_ac_seconds" not in env
    assert capsys.readouterr().out == ""


def test_sleep_preflight_skip_declares_reason(capsys) -> None:
    """A missing powercfg probe is explicitly recorded as unverified."""
    rps = load_runner_module()
    env = {"probe_errors": []}
    rps._apply_sleep_preflight(
        "all", env, probe=lambda: (None, ["sleep_ac: powercfg no encontrado"])
    )
    output = capsys.readouterr().out
    assert "SKIP" in output
    assert "sleep_ac: powercfg no encontrado" in output
    assert env["sleep_ac_seconds"] is None
    assert env["probe_errors"][-1] == "sleep_ac: powercfg no encontrado"


def test_sleep_preflight_fail_open_when_probe_raises(capsys) -> None:
    """A raising sleep probe leaves a None field and an explicit SKIP."""
    rps = load_runner_module()

    def probe():
        raise RuntimeError("probe exploded")

    env = {"probe_errors": []}
    rps._apply_sleep_preflight("all", env, probe=probe)
    output = capsys.readouterr().out
    assert "SKIP" in output
    assert "sleep_ac: RuntimeError" in output
    assert env["sleep_ac_seconds"] is None
    assert env["probe_errors"][-1] == "sleep_ac: RuntimeError"


def test_append_run_history_carries_clock_gap(tmp_path, monkeypatch) -> None:
    """The clock-gap field is whitelisted and absent summaries become None."""
    rps = load_runner_module()
    history = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    rps.append_run_history(
        {
            "clock_gap": {
                "detected": True,
                "max_gap_s": 3641.0,
                "threshold_s": 30.0,
            }
        }
    )
    rps.append_run_history({})
    rows = [json.loads(line) for line in history.read_text().splitlines()]
    assert rows[0]["clock_gap"]["detected"] is True
    assert rows[1]["clock_gap"] is None


class TestEmitCwdMaxpathWarn:
    """WOT-2026-100h: cwd prefix MAX_PATH warning (non-blocking)."""

    def test_warn_when_cwd_prefix_too_long(self, monkeypatch, capsys) -> None:
        """When cwd_chars=95, WARN appears on stderr and stamp is NOT written."""
        rps = load_runner_module()
        calls: list = []
        monkeypatch.setattr(rps, "write_json", lambda *a, **k: calls.append(a))
        env = {"cwd_chars": 95}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" in captured.err
        assert "95" in captured.err
        assert "94" in captured.err
        assert "MAX_PATH" in captured.err
        assert calls == []

    def test_no_warn_when_cwd_prefix_at_threshold(self, monkeypatch, capsys) -> None:
        """When cwd_chars=53 (exact green frontier), no WARN."""
        rps = load_runner_module()
        env = {"cwd_chars": 53}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" not in captured.err

    def test_warn_when_cwd_prefix_is_between_frontiers(self, capsys) -> None:
        """When cwd_chars=54, the intermediate risk band emits a WARN."""
        rps = load_runner_module()
        rps._emit_env_preflight({"cwd_chars": 54})
        captured = capsys.readouterr()
        assert "WARN" in captured.err
        assert "54" in captured.err

    def test_warn_message_names_cause_and_remedy(self, monkeypatch, capsys) -> None:
        """WARN message mentions MAX_PATH, cause, and remedy."""
        rps = load_runner_module()
        env = {"cwd_chars": 95}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "MAX_PATH" in captured.err
        assert "prefijo corto" in captured.err

    def test_no_crash_when_cwd_chars_missing(self, monkeypatch, capsys) -> None:
        """When cwd_chars is missing, no crash and no WARN."""
        rps = load_runner_module()
        env: dict = {}
        rps._emit_env_preflight(env)
        captured = capsys.readouterr()
        assert "WARN" not in captured.err


def _fake_run_cmd(
    cmd: list[str], timeout: float = 10.0
) -> subprocess.CompletedProcess[str] | None:
    """Fake subprocess.run that returns a successful result for tasklist."""

    class Result:
        stdout: str
        returncode: int

        def __init__(self, stdout: str, returncode: int = 0):
            self.stdout = stdout
            self.returncode = returncode

    if "tasklist" in str(cmd):
        # Return 3 processes (header + 3 lines)
        return Result(
            "Image Name                     PID Session Name        Mem Size\npython.exe                 1234 Console              102400\ncode.exe                  5678 Console              204800\nchrome.exe                9012 Console             512000\n",
            0,
        )
    # Default: successful empty command
    return Result("", 0)


# =============================================================================
# WOT-2026-055t: mismatched .agent/ detection (cwd != project_root)
# =============================================================================


def test_055t_abort_when_cwd_has_different_agent_dir(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """DoD-1: cwd con .agent/ distinto al del project_root -> abort (exit 1).

    WOT-2026-109c: `_detect_mismatched_agent_dir` devuelve None sin abortar
    cuando `AGENT_PROJECT_ROOT` ya esta exportada (comportamiento deliberado
    del guard de produccion, no se toca). Si el shell que lanza esta suite
    ya la tiene exportada, el test heredaba ese valor ambiente y
    `pytest.raises(SystemExit)` nunca veia la excepcion -> falso rojo
    condicional al entorno. `delenv` aisla el test de ese ambiente.

    Mutation: eliminar la deteccion -> este test da exit 0 (no aborta).
    Mutation (hermeticidad): quitar el `delenv` y correr con
    `AGENT_PROJECT_ROOT` exportada en el shell -> este test vuelve a fallar.
    """
    import pathlib

    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)

    fake_dest = tmp_path / "fake_dest"
    fake_dest.mkdir()
    (fake_dest / ".agent").mkdir()

    mod = load_runner_module()

    with pytest.raises(SystemExit) as exc_info:
        monkeypatch.setattr(pathlib.Path, "cwd", lambda: fake_dest)
        mod._abort_on_mismatch()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "AGENT_PROJECT_ROOT" in captured.err


def test_055t_no_abort_when_cwd_agent_matches_project_root(
    tmp_path: Path, monkeypatch
) -> None:
    """Control positivo: cwd = motor (sin AGENT_PROJECT_ROOT) -> no abort.

    WOT-2026-109c: `delenv` explicito por la misma razon que el test
    hermano -- este caso en concreto ya era inmune de carambola (el guard
    tambien devuelve None con AGENT_PROJECT_ROOT ambiente), pero dejarlo
    implicito oculta esa coincidencia al siguiente lector.

    Mutation: si el guard se vuelve demasiado amplio y aborta tambien en el
    motor, este test va RED.
    """
    import pathlib

    monkeypatch.delenv("AGENT_PROJECT_ROOT", raising=False)

    motor = tmp_path / "motor"
    motor.mkdir()
    (motor / ".agent").mkdir()

    mod = load_runner_module()

    monkeypatch.setattr(pathlib.Path, "cwd", lambda: motor)
    monkeypatch.setattr(mod, "_PROJECT_ROOT", motor)
    monkeypatch.setattr(mod, "_AGENT_DIR", motor / ".agent")

    mod._abort_on_mismatch()  # no debe levantar


def test_055t_no_abort_when_agent_project_root_is_set(
    tmp_path: Path, monkeypatch
) -> None:
    """Si AGENT_PROJECT_ROOT ya esta exportada, no aborta aunque el .agent/
    del cwd sea distinto: la eleccion fue explicita.

    Mutation: si la guarda no verifica AGENT_PROJECT_ROOT, este test va RED.
    """
    import pathlib

    fake_dest = tmp_path / "fake_dest"
    fake_dest.mkdir()
    (fake_dest / ".agent").mkdir()

    mod = load_runner_module()

    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(fake_dest))
    monkeypatch.setattr(pathlib.Path, "cwd", lambda: fake_dest)

    mod._abort_on_mismatch()  # no debe levantar


# =============================================================================
# WOT-2026-040v: process isolation + timeout (Fase 2 unit tests)
# =============================================================================


def test_max_runtime_seconds_env_var_default(monkeypatch) -> None:
    """C3 unit: default MAX_RUNTIME_SECONDS is 14400 (4h)."""
    monkeypatch.delenv("MAX_RUNTIME_SECONDS", raising=False)
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "MAX_RUNTIME_SECONDS" in source
    assert "14400" in source


def test_max_runtime_seconds_custom_value(monkeypatch) -> None:
    """C3 unit: custom MAX_RUNTIME_SECONDS env var is honoured."""
    monkeypatch.setenv("MAX_RUNTIME_SECONDS", "300")
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "os.environ.get" in source


def test_timeout_expired_handling_present(monkeypatch) -> None:
    """C3 unit: source must catch TimeoutExpired and call terminate/kill.

    Mutation-verify: removing the TimeoutExpired handler means the test
    detects the absence (source check).
    """
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "TimeoutExpired" in source
    assert "process.terminate()" in source
    assert "process.kill()" in source


def test_no_detached_process_flag(monkeypatch) -> None:
    """C5: DETACHED_PROCESS must NOT be present without CONTRACT_GAP."""
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "DETACHED_PROCESS" not in source, (
        "DETACHED_PROCESS must not be added without explicit CONTRACT_GAP"
    )


def test_creationflags_or_start_new_session_present(monkeypatch) -> None:
    """C1 unit: source must use CREATE_NEW_PROCESS_GROUP or start_new_session."""
    source = RUNNER_PATH.read_text(encoding="utf-8")
    has_isolation = (
        "CREATE_NEW_PROCESS_GROUP" in source or "start_new_session" in source
    )
    assert has_isolation, (
        "run_pytest_safe.py must use CREATE_NEW_PROCESS_GROUP or start_new_session"
    )


def test_popen_has_isolation_kwargs_injected(monkeypatch) -> None:
    """C1 unit: subprocess.Popen receives **popen_kwargs with isolation flags."""
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "**popen_kwargs" in source
    assert "popen_kwargs: dict = {}" in source or "popen_kwargs={}" in source


class _MockProcessWithWaitCapture:
    """Mock process that captures wait() call kwargs for behavioral verification."""

    returncode = 1
    wait_calls: ClassVar[list[dict]] = []

    def __init__(self, *a, **kw):
        self._idx = 0
        self._stdout_lines = [
            "============================= test session starts =============================\n",
            "platform win32 -- Python 3.10.19, pytest-9.0.3\n",
            "collected 3 items\n\n",
            "tests/unit/test_a.py::test_pass PASSED                             [ 33%]\n",
            "tests/unit/test_b.py::test_fail FAILED                             [ 66%]\n",
            "\n=========================== short test summary ===========================\n",
            "FAILED tests/unit/test_b.py::test_fail - AssertionError: assert False\n",
            "1 failed, 1 passed in 0.12s\n",
        ]
        _MockProcessWithWaitCapture.wait_calls = []

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        if self._idx >= len(self._stdout_lines):
            raise StopIteration
        line = self._stdout_lines[self._idx]
        self._idx += 1
        return line

    def wait(self, timeout=None):
        kwargs = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _MockProcessWithWaitCapture.wait_calls.append(kwargs)
        return self.returncode

    def communicate(self, timeout=None):
        raise subprocess.TimeoutExpired(
            cmd=["pytest", "tests/"],
            output="".join(self._stdout_lines[self._idx :]),
            timeout=timeout,
        )

    def terminate(self):
        pass

    def kill(self):
        pass


class _MockProcessWithWaitCaptureNormal:
    """Mock process for normal completion (no TimeoutExpired) - also captures wait() kwargs."""

    returncode = 0
    wait_calls: ClassVar[list[dict]] = []

    def __init__(self, *a, **kw):
        self._idx = 0
        self._stdout_lines = [
            "============================= test session starts =============================\n",
            "platform win32 -- Python 3.10.19, pytest-9.0.3\n",
            "collected 1 item\n\n",
            "tests/unit/test_a.py::test_pass PASSED                             [100%]\n",
            "\n============================== 1 passed in 0.01s ==============================\n",
        ]
        _MockProcessWithWaitCaptureNormal.wait_calls = []

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        if self._idx >= len(self._stdout_lines):
            raise StopIteration
        line = self._stdout_lines[self._idx]
        self._idx += 1
        return line

    def wait(self, timeout=None):
        kwargs = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _MockProcessWithWaitCaptureNormal.wait_calls.append(kwargs)
        return self.returncode

    def communicate(self, timeout=None):
        lines = self._stdout_lines[self._idx :]
        self._idx = len(self._stdout_lines)
        return "".join(lines), None

    def terminate(self):
        pass

    def kill(self):
        pass

    def poll(self):
        return 0


class _HungProcessMock:
    """Simulates a process that ignores terminate/kill: communicate and wait(timeout=N)
    both raise TimeoutExpired, forcing the code to reach kill() -> wait()."""

    returncode = 1
    wait_calls: ClassVar[list[dict]] = []
    call_count: int = 0

    def __init__(self, *a, **kw):
        self._idx = 0
        self._stdout_lines = [
            "============================= test session starts =============================\n",
            "collected 1 item\n\n",
            "tests/unit/test_a.py::test_pass PASSED                             [100%]\n",
        ]
        _HungProcessMock.wait_calls = []
        _HungProcessMock.call_count = 0

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        if self._idx >= len(self._stdout_lines):
            raise StopIteration
        line = self._stdout_lines[self._idx]
        self._idx += 1
        return line

    def wait(self, timeout=None):
        kwargs = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        _HungProcessMock.wait_calls.append(kwargs)
        # First wait() call (at L1083, wait(timeout=10)): raise TimeoutExpired
        # to force the kill() path. Second wait() call (after kill at L1086):
        # returns normally (but the fix must still pass timeout=).
        _HungProcessMock.call_count += 1
        if _HungProcessMock.call_count == 1:
            raise subprocess.TimeoutExpired(cmd=["pytest", "tests/"], timeout=timeout)
        return self.returncode

    def communicate(self, timeout=None):
        raise subprocess.TimeoutExpired(
            cmd=["pytest", "tests/"],
            output="".join(self._stdout_lines),
            timeout=timeout,
        )

    def terminate(self):
        pass

    def kill(self):
        pass


def test_timeout_expired_uses_wait_with_timeout_after_kill(
    tmp_path: Path, monkeypatch
) -> None:
    """BEHAVIORAL: After communicate() raises TimeoutExpired, the cleanup wait()
    after kill() must be called WITH a timeout argument.

    This is the core test for WOT-2026-T-A1 (VUELO6 "Fiabilidad del sello"):
    without timeout=, process.wait() blocks indefinitely when the child
    process ignores terminate()/kill(). This test mocks Popen so that
    communicate(timeout=...) raises subprocess.TimeoutExpired, and wait(timeout=10)
    ALSO raises TimeoutExpired (simulating a hung process that doesn't die from
    terminate()), forcing the code down the kill() -> wait() path at L1086.
    The test verifies that wait() after kill() is invoked with a timeout argument.

    ROJO: against the unpatched code, wait() is called without timeout -> FAIL.
    VERDE: after the fix, wait(timeout=...) is used -> PASS.
    MUTATION: removing the timeout= reverts to ROJO.
    """
    mod = load_runner_module()

    def mock_popen(command, *a, **kw):
        return _HungProcessMock()

    monkeypatch.setattr(mod.subprocess, "Popen", mock_popen)

    last_run_log = tmp_path / "last-run.log"
    monkeypatch.setattr(mod, "LAST_RUN_LOG", last_run_log)

    mod.stream_pytest(["pytest", "tests/"])

    wait_kws = _HungProcessMock.wait_calls
    assert len(wait_kws) >= 2, (
        f"stream_pytest must call process.wait() at least twice "
        f"(once for wait(timeout=10), once for wait after kill()); "
        f"got {len(wait_kws)} calls: {wait_kws}"
    )
    for call_idx, kwargs in enumerate(wait_kws):
        assert "timeout" in kwargs, (
            f"process.wait() call #{call_idx} must include a timeout= argument "
            f"to avoid blocking indefinitely on hung processes; "
            f"got kwargs={kwargs}"
        )


# WOT-2026 (coordinacion cross-worktree): contrato de
# `.agent/planning/agents_md_optimization/propuesta_coordinacion_suites_crossworktree.md`
# Fase C, puntos 1-7. Punto 7: los PIDs se combinan REALES (procesos hijos
# reales spawneados) con mocks de `is_pid_running()` para los casos
# stale/ambiguo no deterministas solo con procesos reales.


@contextlib.contextmanager
def _live_foreign_pid():
    """Yield a REAL, distinct, unambiguously-live PID (a spawned sleeper).

    Punto 7 (integracion): la liveness se comprueba con la implementacion
    REAL de `is_pid_running` (tasklist en Windows), sin mocks.
    """
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=15)


def _dead_pid_after_exit() -> int:
    """Spawn a short-lived real process and return its PID once it exited."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def _wire_cross_lock(mod, monkeypatch, tmp_path: Path) -> Path:
    """Point the cross-worktree lock at tmp_path and make PROJECT_ROOT the
    own worktree. Returns the lock FILE path."""
    worktree = tmp_path / "checkout-own"
    worktree.mkdir(parents=True, exist_ok=True)
    lock_dir = tmp_path / "shared" / "agent-runtime"
    lock_file = lock_dir / "pytest-canonical.lock"
    monkeypatch.setattr(mod, "PROJECT_ROOT", worktree)
    monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_DIR", lock_dir)
    monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_FILE", lock_file)
    monkeypatch.setattr(mod, "RELEVO_LOCK_FILE", lock_dir / "relevo.lock")
    monkeypatch.setattr(mod, "RELEVO_SUITE_MUTEX", lock_dir / "relevo_suite.mutex")
    mod.RELEVO_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    return lock_file


def _write_lock(
    lock_file: Path,
    pid: int,
    worktree: str,
    *,
    level: str | None = "all",
) -> None:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(
        json.dumps(
            {
                "pid": pid,
                "started_at": "2026-10-19T00:00:00+00:00",
                "cwd": worktree,
                "worktree": worktree,
                **({"level": level} if level is not None else {}),
            }
        ),
        encoding="utf-8",
    )


class TestCrossWorktreeCoordination:
    """Contrato de coordinacion cross-worktree (puntos 1-7 de la Fase C)."""

    # --- punto 1: resultado estructurado, payload con worktree normalizado ---

    def test_clean_acquire_returns_structured_result_with_normalized_worktree(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)

        result = mod.acquire_cross_worktree_lock()

        assert isinstance(result, mod.CrossWorktreeLockResult)
        assert result.acquired is True
        assert result.holder is None
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
        # punto 4: worktree es ruta absoluta NORMALIZADA, no el string crudo.
        assert payload["worktree"] == str(
            Path(str(tmp_path / "checkout-own")).resolve()
        )
        assert payload["started_at"]

    def test_acquire_records_requested_level(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)

        result = mod.acquire_cross_worktree_lock(level="integration")

        assert result.acquired is True
        assert (
            json.loads(lock_file.read_text(encoding="utf-8"))["level"] == "integration"
        )

    def test_holder_mode_records_effective_mode_and_old_payload_is_compatible(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)

        result = mod.acquire_cross_worktree_lock(level="unit")

        assert result.mode == "focal"
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["level"] == "unit"
        assert payload["mode"] == "focal"

        _write_lock(lock_file, os.getpid(), str(tmp_path / "old"), level="unit")
        old_holder = mod._read_cross_worktree_holder(lock_file)
        assert old_holder.level == "unit"
        assert old_holder.mode is None

    def test_conflicting_attempt_exposes_pending_mode(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        _write_lock(lock_file, 424242, str(tmp_path / "other"), level="unit")

        result = mod.acquire_cross_worktree_lock(level="unit")

        assert result.acquired is False
        assert result.mode == "pendiente"

    def test_relevo_suite_mutex_recovers_dead_owner(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        _wire_cross_lock(mod, monkeypatch, tmp_path)
        mutex = mod.RELEVO_SUITE_MUTEX
        mutex.parent.mkdir(parents=True, exist_ok=True)
        mutex.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: False)

        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert json.loads(mutex.read_text(encoding="utf-8"))["pid"] == os.getpid()
        mod.release_relevo_suite_mutex(mutex)
        assert not mutex.exists()

    def test_malformed_lock_file_degrades_to_stale_and_is_replaced(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """read_json() -> {} -> pid 0 -> is_pid_running(0) is False -> cleaned.

        A corrupt payload must never crash the runner nor hang the lock forever.
        """
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("{{{no-json", encoding="utf-8")

        result = mod.acquire_cross_worktree_lock()

        assert result.acquired is True
        assert json.loads(lock_file.read_text(encoding="utf-8"))["pid"] == os.getpid()

    # --- puntos 1+4+7: conflicto real con PID vivo de OTRO worktree ---

    def test_foreign_live_real_pid_reports_holder_and_never_writes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        with _live_foreign_pid() as foreign_pid:
            # liveness REAL, sin mock (integracion punto 7)
            assert mod.is_pid_running(foreign_pid) is True
            other = str(tmp_path / "otro-worktree")
            _write_lock(lock_file, foreign_pid, other)
            before = lock_file.read_bytes()

            result = mod.acquire_cross_worktree_lock()

            assert result.acquired is False
            assert result.holder is not None
            assert result.holder.pid == foreign_pid
            assert result.holder.worktree == other
            assert lock_file.read_bytes() == before, (
                "un lock vivo de otro worktree no se toca ni se reescribe"
            )

    def test_same_worktree_live_lock_is_not_a_cross_conflict(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """punto 4 (codex, gemma4): dos sesiones en el MISMO worktree no es
        colision cross-worktree; la gobierna el lock intra-checkout."""
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        own = str(Path(str(tmp_path / "checkout-own")).resolve())
        _write_lock(lock_file, os.getpid(), own)

        result = mod.acquire_cross_worktree_lock()

        assert result.acquired is True
        assert json.loads(lock_file.read_text(encoding="utf-8"))["worktree"] == own

    def test_ambiguous_pid_is_treated_alive_and_lock_survives(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Fail-safe conservador heredado: ante cualquier duda, vivo.

        Mock de is_pid_running=True con worktree ajeno: debe reportar
        conflicto y NO borrar el lock (criterio identico al lock
        intra-checkout, punto: 'la misma disciplina, nunca una mas debil').
        """
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        other = str(tmp_path / "otro-worktree")
        _write_lock(lock_file, 424242, other)
        before = lock_file.read_bytes()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        result = mod.acquire_cross_worktree_lock()

        assert result.acquired is False
        assert result.holder is not None and result.holder.pid == 424242
        assert lock_file.read_bytes() == before

    def test_unambiguously_dead_pid_lock_is_cleaned_and_acquired(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        consulta_de_pid_sin_prisa(monkeypatch)
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        # PID real muerto (punto 7: spawn real + exit) + liveness REAL.
        dead = _dead_pid_after_exit()
        assert mod.is_pid_running(dead) is False
        _write_lock(lock_file, dead, str(tmp_path / "otro-worktree"))

        result = mod.acquire_cross_worktree_lock()

        assert result.acquired is True
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()

    def test_missing_level_is_fail_closed_for_suite_readers(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        _write_lock(lock_file, os.getpid(), str(tmp_path / "otro"), level=None)

        holder = mod._read_cross_worktree_holder(lock_file)

        assert holder is not None
        assert holder.level is None
        assert mod.is_suite_lock_blocking(holder) is True

    def test_stale_cleanup_path_with_mocked_dead_pid(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Mismo caso con mock (punto 7: los stale se hacen deterministas)."""
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        _write_lock(lock_file, 999999, str(tmp_path / "otro"))
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: False)

        result = mod.acquire_cross_worktree_lock()

        assert result.acquired is True

    # --- punto 3: release solo borra el lock PROPIO ---

    def test_release_removes_own_lock_by_pid_ownership(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        _write_lock(lock_file, os.getpid(), str(tmp_path / "checkout-own"))

        mod.release_cross_worktree_lock()

        assert not lock_file.exists()

    def test_release_never_touches_foreign_lock(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """punto 3 (codex): una carrera o un --force-unlock no borran el lock
        de OTRA sesion: el pid registrado no coincide -> no-op."""
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        with _live_foreign_pid() as foreign_pid:
            _write_lock(lock_file, foreign_pid, str(tmp_path / "otro-worktree"))
            before = lock_file.read_bytes()

            mod.release_cross_worktree_lock()

            assert lock_file.exists(), "el lock ajeno queda INTACTO"
            assert lock_file.read_bytes() == before

    def test_release_missing_lock_is_noop(self, tmp_path: Path, monkeypatch) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        assert not lock_file.exists()
        mod.release_cross_worktree_lock()  # no crash

    # --- punto 2: UX del slot -- default fail-closed, flags explícitos ---

    def test_ex_tempfail_is_the_distinguishable_code(self) -> None:
        mod = load_runner_module()
        assert mod.EX_TEMPFAIL == 75

    def test_slot_fail_closed_by_default_returns_ex_tempfail(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        mod = load_runner_module()
        _wire_cross_lock(mod, monkeypatch, tmp_path)
        holder = mod.CrossWorktreeHolder(
            pid=31548,
            started_at="2026-10-19T13:31:55+00:00",
            worktree="C:/otro/worktree",
            cwd="C:/otro/worktree",
        )
        monkeypatch.setattr(
            mod,
            "acquire_cross_worktree_lock",
            lambda: mod.CrossWorktreeLockResult(acquired=False, holder=holder),
        )

        exit_code, result = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=None
        )

        assert exit_code == mod.EX_TEMPFAIL
        assert result.acquired is False
        err = capsys.readouterr().err
        # gate self-service: el fallo explica como continuar sin escalar (los
        # dos escape valves y el holder con el que coordinar).
        assert "--wait-lock" in err
        assert "--force-parallel" in err
        assert "31548" in err

    def test_slot_force_parallel_continues_without_touching_foreign_lock(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        with _live_foreign_pid() as foreign_pid:
            other = str(tmp_path / "otro-worktree")
            _write_lock(lock_file, foreign_pid, other)
            before = lock_file.read_bytes()

            exit_code, result = mod.ensure_cross_worktree_slot(
                force_parallel=True, wait_lock=None
            )

            assert exit_code is None
            assert result.acquired is False  # nunca sostiene el lock ajeno
            assert lock_file.read_bytes() == before
            out = capsys.readouterr().out
            assert "--force-parallel" in out
            assert "AVISO" in out

    def test_slot_wait_lock_retries_until_the_slot_frees(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        _wire_cross_lock(mod, monkeypatch, tmp_path)
        holder = mod.CrossWorktreeHolder(
            pid=99, started_at="x", worktree="otro", cwd="otro"
        )
        calls: list[int] = []

        def acquire_once():
            calls.append(1)
            if len(calls) == 1:
                return mod.CrossWorktreeLockResult(acquired=False, holder=holder)
            return mod.CrossWorktreeLockResult(acquired=True)

        clock_now = {"t": 100.0}

        class _FakeTime:
            @staticmethod
            def monotonic() -> float:
                return clock_now["t"]

            @staticmethod
            def sleep(seconds: float) -> None:
                clock_now["t"] += seconds

        monkeypatch.setattr(mod, "acquire_cross_worktree_lock", acquire_once)
        monkeypatch.setattr(mod, "time", _FakeTime)

        exit_code, result = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=30
        )

        assert exit_code is None
        assert result.acquired is True
        assert len(calls) == 2
        assert clock_now["t"] == 110.0  # un reintento, sin sleep real

    def test_slot_wait_lock_timeout_fails_closed(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        _wire_cross_lock(mod, monkeypatch, tmp_path)
        holder = mod.CrossWorktreeHolder(
            pid=99, started_at="x", worktree="otro", cwd="otro"
        )
        calls: list[int] = []

        def acquire_always_conflict() -> object:
            calls.append(1)
            return mod.CrossWorktreeLockResult(acquired=False, holder=holder)

        clock_now = {"t": 0.0}

        class _FakeTime:
            @staticmethod
            def monotonic() -> float:
                return clock_now["t"]

            @staticmethod
            def sleep(seconds: float) -> None:
                clock_now["t"] += seconds

        monkeypatch.setattr(mod, "acquire_cross_worktree_lock", acquire_always_conflict)
        monkeypatch.setattr(mod, "time", _FakeTime)

        exit_code, _ = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=15
        )

        assert exit_code == mod.EX_TEMPFAIL
        assert len(calls) == 3  # poll cada <=10s hasta agotar los 15s

    def test_conflict_message_names_pytest_run_and_holder_level(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        focal = mod.CrossWorktreeHolder(
            pid=1, started_at="x", worktree="other", cwd="other", level="unit"
        )
        all_suite = dataclasses.replace(focal, level="all")

        focal_message = mod._describe_cross_worktree_conflict(focal)
        suite_message = mod._describe_cross_worktree_conflict(all_suite)

        assert "corrida pytest" in focal_message
        assert "unit" in focal_message
        assert "Suite canonica" not in focal_message
        assert "corrida pytest" in suite_message
        assert "all" in suite_message
        assert "Suite canonica" in suite_message
        assert "--wait-lock" in focal_message
        assert "--force-parallel" in focal_message

    def test_admission_registry_records_acquired_override_and_timeout(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)

        exit_code, result = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=None, level="unit"
        )
        assert exit_code is None and result.acquired is True

        with _live_foreign_pid() as foreign_pid:
            mod.release_cross_worktree_lock()
            _write_lock(lock_file, foreign_pid, str(tmp_path / "other"), level="all")
            exit_code, result = mod.ensure_cross_worktree_slot(
                force_parallel=True, wait_lock=None, level="unit"
            )
            assert exit_code is None and result.acquired is False

        holder = mod.CrossWorktreeHolder(
            pid=9, started_at="x", worktree="other", cwd="other", level="all"
        )
        clock = {"now": 0.0}

        class FakeTime:
            @staticmethod
            def monotonic() -> float:
                return clock["now"]

            @staticmethod
            def sleep(seconds: float) -> None:
                clock["now"] += seconds

        monkeypatch.setattr(
            mod,
            "acquire_cross_worktree_lock",
            lambda **_kwargs: mod.CrossWorktreeLockResult(
                acquired=False, holder=holder
            ),
        )
        monkeypatch.setattr(mod, "time", FakeTime)
        exit_code, _ = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=1, level="unit"
        )
        assert exit_code == mod.EX_TEMPFAIL

        rows = [
            json.loads(line)
            for line in mod.CROSS_WORKTREE_ADMISSION_JSONL.read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        assert [row["outcome"] for row in rows] == [
            "adquirido",
            "override",
            "timeout",
        ]
        assert all(isinstance(row["wait_s"], (int, float)) for row in rows)
        assert all(row["force_parallel"] is False for row in rows[:1])
        assert rows[1]["force_parallel"] is True
        assert rows[1]["holder_level"] == "all"
        assert rows[2]["holder_level"] == "all"
        assert all(row["level"] == "unit" for row in rows)
        assert all(row["mode"] in {"pendiente", "focal", "suite"} for row in rows)
        assert not mod.RUN_HISTORY_JSONL.exists()

        serialized = mod.CROSS_WORKTREE_ADMISSION_JSONL.read_text(encoding="utf-8")
        assert str(tmp_path) not in serialized
        assert "argv" not in serialized
        assert "pytest" not in serialized

    def test_foreign_pytest_states_are_separated_and_unmeasurable_is_none(
        self,
    ) -> None:
        mod = load_runner_module()
        rows = [
            (10, 1, "python.exe runner.py"),
            (20, 1, "python.exe scripts/run_pytest_safe.py --wait-lock 120"),
            (21, 20, "python.exe -m pytest tests -q"),
            (30, 1, "python.exe scripts/run_pytest_safe.py --cleanup-only"),
        ]

        counts = mod._count_foreign_pytest(rows, own_pid=10)

        assert counts["sessions"] == 2
        assert counts["matched_procs"] == 3
        assert counts["wrapper_waiting_lock"] == 1
        assert counts["pytest_child_active"] == 1
        assert counts["cleanup_reconciliation"] == 1
        assert mod._count_foreign_pytest(rows[1:], own_pid=10) is None

    def test_isolated_pytest_child_exposes_all_foreign_state_counts(self) -> None:
        mod = load_runner_module()
        rows = [
            (10, 1, "python.exe runner.py"),
            (21, 1, "python.exe -m pytest tests -q"),
        ]

        counts = mod._count_foreign_pytest(rows, own_pid=10)

        assert counts["pytest_child_active"] == 1
        assert counts["wrapper_waiting_lock"] == 0
        assert counts["cleanup_reconciliation"] == 0

    def test_focal_and_canonical_levels_keep_existing_exclusion_semantics(
        self,
    ) -> None:
        mod = load_runner_module()
        focal = mod.CrossWorktreeHolder(1, "x", "other", "other", level="unit")
        suite = dataclasses.replace(focal, level="all")

        assert mod.is_suite_lock_blocking(focal) is False
        assert mod.is_suite_lock_blocking(suite) is True

    def test_live_relevo_blocks_slot_with_dedicated_rc(
        self, tmp_path: Path, monkeypatch
    ):
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        mod.RELEVO_LOCK_FILE.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_at": "2026-12-01T10:00:00+00:00",
                    "phase": "A",
                }
            ),
            encoding="utf-8",
        )

        exit_code, result = mod.ensure_cross_worktree_slot(
            force_parallel=False, wait_lock=None, level="unit"
        )

        assert exit_code == mod.EX_RELEVO_IN_PROGRESS
        assert result.relevo_holder is not None
        assert result.relevo_holder.phase == "A"
        assert not lock_file.exists()

    def test_force_relevo_requires_and_records_motive(
        self, tmp_path: Path, monkeypatch
    ):
        mod = load_runner_module()
        lock_file = _wire_cross_lock(mod, monkeypatch, tmp_path)
        mod.RELEVO_LOCK_FILE.write_text(
            json.dumps({"pid": os.getpid(), "phase": "B"}), encoding="utf-8"
        )

        exit_code, result = mod.ensure_cross_worktree_slot(
            force_parallel=False,
            wait_lock=None,
            level="unit",
            force_relevo="motivo de prueba",
        )

        assert exit_code is None
        assert result.acquired is True
        assert result.forced_relevo_override["motivo"] == "motivo de prueba"
        assert json.loads(lock_file.read_text(encoding="utf-8"))["level"] == "unit"


class TestCrossWorktreeCliWiring:
    """Flags nuevos parseables y marcador de override en el summary."""

    def test_parse_args_accepts_new_flags(self, monkeypatch) -> None:
        mod = load_runner_module()
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "run_pytest_safe.py",
                "--level",
                "all",
                "--force-parallel",
                "--wait-lock",
                "60",
            ],
        )
        args = mod.parse_args()
        assert args.force_parallel is True
        assert args.wait_lock == 60

    def test_parse_args_defaults_leave_coordination_on(self, monkeypatch) -> None:
        mod = load_runner_module()
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py"])
        args = mod.parse_args()
        assert args.force_parallel is False
        assert args.wait_lock is None

    def test_force_relevo_requires_non_empty_motive(self, monkeypatch) -> None:
        mod = load_runner_module()
        monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--force-relevo", "  "])

        with pytest.raises(SystemExit) as exc_info:
            mod.parse_args()

        assert exc_info.value.code == 2

    def test_main_records_forced_parallel_override_in_summary(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """punto 2: el bypass --force-parallel deja un marcador de override
        SEPARADO del lock ajeno en el summary por corrida, y la corrida
        end-to-end con main() nunca escribe ni borra el lock de otra sesion."""
        mod = load_runner_module()
        worktree = tmp_path / "checkout-own"
        worktree.mkdir(parents=True, exist_ok=True)
        lock_dir = tmp_path / "shared" / "agent-runtime"
        lock_file = lock_dir / "pytest-canonical.lock"
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(mod, "PROJECT_ROOT", worktree)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", worktree)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", worktree)
        monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_DIR", lock_dir)
        monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_FILE", lock_file)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod,
            "cleanup_known_temp_dirs",
            lambda: {"removed": [], "failed": []},
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(
            sys, "argv", ["run_pytest_safe.py", "--level", "all", "--force-parallel"]
        )

        with _live_foreign_pid() as foreign_pid:
            other = str(tmp_path / "otro-worktree")
            _write_lock(lock_file, foreign_pid, other)
            before = lock_file.read_bytes()

            rc = mod.main()

            assert rc == 0
            summary = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
            cross = summary["cross_worktree"]
            assert cross["acquired"] is False
            assert cross["forced_parallel_override"] is True
            assert cross["conflict_holder"]["pid"] == foreign_pid
            assert cross["conflict_holder"]["worktree"] == other
            # el marcador es SEPARADO: el lock ajeno sigue en disco, intacto,
            # incluso tras el release del finally de main() (ownership check).
            assert lock_file.read_bytes() == before

    def test_main_records_forced_relevo_override_with_motive(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = load_runner_module()
        worktree = tmp_path / "checkout-own"
        worktree.mkdir(parents=True, exist_ok=True)
        base = tmp_path / ".agent" / "runtime" / "pytest-safe"
        base.mkdir(parents=True, exist_ok=True)
        cross_dir = tmp_path / "shared" / "agent-runtime"
        cross_file = cross_dir / "pytest-canonical.lock"
        relevo_file = cross_dir / "relevo.lock"
        mutex_file = cross_dir / "relevo_suite.mutex"
        relevo_file.parent.mkdir(parents=True, exist_ok=True)
        relevo_file.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_at": "2026-12-01T10:00:00+00:00",
                    "phase": "A",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "PROJECT_ROOT", worktree)
        monkeypatch.setattr(mod, "_PROJECT_ROOT", worktree)
        monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", worktree)
        monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_DIR", cross_dir)
        monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_FILE", cross_file)
        monkeypatch.setattr(mod, "RELEVO_LOCK_FILE", relevo_file)
        monkeypatch.setattr(mod, "RELEVO_SUITE_MUTEX", mutex_file)
        monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
        monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
        monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
        monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (0, [], [], False))
        monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "abc123")
        monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
        monkeypatch.setattr(mod, "release_lock", lambda: None)
        monkeypatch.setattr(
            mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
        )
        monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
        monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
        monkeypatch.setattr(
            mod,
            "select_test_runner",
            lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
        )
        monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "run_pytest_safe.py",
                "--allow-full-unit",
                "legacy relevo harness",
                "--force-relevo",
                "motivo runner",
            ],
        )

        assert mod.main() == 0
        summary = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
        override = summary["relevo_lock"]["forced_relevo_override"]
        assert summary["relevo_lock"]["acquired"] is True
        assert summary["relevo_lock"]["conflict_holder"]["phase"] == "A"
        assert override["motivo"] == "motivo runner"
        assert override["actor"]
        assert override["ts"]


# ---------------------------------------------------------------------------
# WOT-2026-199a: la rama unittest con CERO tests no acredita
# (exit 5 + stamp no-tests-collected + motivo del fallback ruidoso)
# ---------------------------------------------------------------------------

_UNITTEST_EMPTY_LOG_199A = (
    "----------------------------------------------------------------------\n"
    "Ran 0 tests in 0.000s\n"
    "\n"
    "OK\n"
)
_UNITTEST_ONE_TEST_LOG_199A = (
    "----------------------------------------------------------------------\n"
    "Ran 1 tests in 0.001s\n"
    "\n"
    "OK\n"
)


def _run_main_199a(
    tmp_path: Path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
    *,
    runner: str,
    interpreter: str,
    log_text: str,
    returncode: int,
) -> tuple[int, dict, pytest.CaptureFixture[str]]:
    """Drive main() with a SIMULATED runner branch plus its captured log.

    WOT-2026-199a. Before: caller supplies the branch the runner must take
        (pytest/unittest), the interpreter the resolution seam must return, the
        exact last-run.log text the subprocess would have produced, and that
        subprocess' return code.
    During: every write path (last-run.json / last-run.log / run_history /
        cross lock) is redirected under tmp_path, stream_pytest is stubbed so
        it NEVER overwrites the simulated log, and main() runs in-process with
        the default CLI (level unit, the same shape as the real reproduction).
    After: returns (the exit code main() returned, the persisted last-run.json
        as a dict, the captured stdout/stderr). Never touches the real motor
        runtime (state-leak guards of this file: autouse redirect + explicit
        patching below).
    """
    mod = load_runner_module()
    base = tmp_path / "runtime" / ".agent" / "runtime" / "pytest-safe"
    base.mkdir(parents=True, exist_ok=True)
    (base / "last-run.log").write_text(log_text, encoding="utf-8")

    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
    monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
    monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
    # stream_pytest must NOT rewrite the simulated log we just planted.
    monkeypatch.setattr(mod, "stream_pytest", lambda cmd: (returncode, [], [], False))
    monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "sha199a")
    monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
    monkeypatch.setattr(mod, "release_lock", lambda: None)
    monkeypatch.setattr(
        mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(mod, "check_canonical_state_leak", lambda snap: [])
    monkeypatch.setattr(mod, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(
        mod,
        "select_test_runner",
        lambda interp, args, xdist, run_dir, test_dir: (["echo"], runner),
    )
    monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: interpreter)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_pytest_safe.py",
            "--allow-full-unit",
            "legacy unittest harness",
        ],
    )

    rc = mod.main()
    summary = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
    return rc, summary, capsys.readouterr()


def test_199a_m01_unittest_cero_tests_sale_con_exit_5(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-01: en la rama unittest, 'Ran 0 tests' con rc 0 sale con exit 5.

    Medido 2026-11-19 por la ruta real (ficha s.1): un destino con .venv sin
    pytest ejecuta `unittest discover` sobre tests/ vacio, imprime "Ran 0
    tests / OK" y el proceso sale con 0 -- un artefacto que acredita igual que
    una corrida verde. Ni el proceso ni el sello pueden decir "finished" sin
    haber medido nada.

    ROJO EN EL HEAD BASE: main() devuelve 0 (reproducida en la rama base
    da2831fe). CONTROL POSITIVO: revertido el cambio en run_pytest_safe.py el
    asert falla con exit 0.

    MUTANTE QUE LA MATA: elevar a 5 sin mirar el resumen ('Ran 1 tests' o un
    rc != 0) -- la mata el test hermano m-03/m-04, esta queda verde.
    """
    interpreter = str(tmp_path / "venv-ut" / "Scripts" / "python.exe")
    rc, summary, _ = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="unittest",
        interpreter=interpreter,
        log_text=_UNITTEST_EMPTY_LOG_199A,
        returncode=0,
    )
    assert rc == 5, f"rc del proceso: se esperaba 5, llego {rc}"
    assert summary["exit_code"] == 5, summary


def test_199a_m02_unittest_cero_tests_estampa_no_tests_collected(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-02: ESE sello es no-tests-collected (exit 5), nunca finished/0.

    Tres aserciones sobre el mismo last-run.json: status, exit_code y la marca
    explicita no_tests_collected. Sin la marca, cualquier lector de
    last-run.json acredita la corrida igual que una legitima (el defecto
    medido por CO-131 con una lente que emitio BLOCKER falso).

    MUTANTE QUE LA MATA: no llamar a _mark_no_tests_collected en esta rama
    (status se queda 'finished') -- las tres aserciones caen.
    """
    interpreter = str(tmp_path / "venv-ut" / "Scripts" / "python.exe")
    _, summary, _ = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="unittest",
        interpreter=interpreter,
        log_text=_UNITTEST_EMPTY_LOG_199A,
        returncode=0,
    )
    assert summary["status"] == "no-tests-collected", summary
    assert summary["exit_code"] == 5, summary
    assert summary["no_tests_collected"] is True, summary


def test_199a_m03_unittest_con_tests_reales_no_cambia(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-03: con al menos UN test ejecutado el exit y el stamp NO cambian.

    'Ran 1 tests' + rc 0 sigue siendo exit 0 y status finished: el fix solo
    castiga el vacio, no al fallback unittest en si (un destino sin pytest
    PUEDE tener tests validos y debe acreditar).

    ROJO EN EL HEAD BASE: por el runner_reason ausente (el resto del contrato
    ya se cumplia en base; este test declara la rama unittest completa: su
    motivo ruidoso existe tambien cuando la corrida trae tests).

    MUTANTE QUE LA MATA: elevar a 5 siempre que el runner sea unittest -- aqui
    rc pasaria a 5 y status a no-tests-collected.
    """
    interpreter = str(tmp_path / "venv-ut" / "Scripts" / "python.exe")
    rc, summary, _ = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="unittest",
        interpreter=interpreter,
        log_text=_UNITTEST_ONE_TEST_LOG_199A,
        returncode=0,
    )
    assert rc == 0, f"rc del proceso: se esperaba 0, llego {rc}"
    assert summary["status"] == "finished", summary
    assert "no_tests_collected" not in summary, summary
    assert summary.get("runner_reason") == f"pytest ausente en {interpreter}", summary


def test_199a_m04_unittest_rc_distinto_no_se_enmascara(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-04: un rc distinto de 0 y de 5 NO se enmascara.

    'Ran 0 tests' con rc 1 (resumen mentiroso o fallo real) conserva exit 1:
    la elevacion a 5 solo esta justificada cuando el proceso dijo exito sin
    ejecutar nada. Enmascarar aqui ocultaria fallos reales detras del sello
    no-acreditante.

    ROJO EN EL HEAD BASE: por el runner_reason ausente (el rc ya salia 1).

    MUTANTE QUE LA MATA: elevar a 5 sin mirar el rc -- rc pasa a 1 -> 5.
    """
    interpreter = str(tmp_path / "venv-ut" / "Scripts" / "python.exe")
    rc, summary, _ = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="unittest",
        interpreter=interpreter,
        log_text=_UNITTEST_EMPTY_LOG_199A,
        returncode=1,
    )
    assert rc == 1, f"rc del proceso: se esperaba 1, llego {rc}"
    assert summary["exit_code"] == 1, summary
    assert summary["status"] == "finished", summary
    assert "no_tests_collected" not in summary, summary
    assert summary.get("runner_reason") == f"pytest ausente en {interpreter}", summary


def test_199a_m05_motivo_del_fallback_solo_en_rama_unittest(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-05: las DOS ramas -- el motivo sale en stdout y en runner_reason SOLO
    en la rama unittest; la rama pytest no lo lleva.

    Literal exigido por la ficha: 'pytest ausente en <ruta del interprete>'.
    En stdout, porque un operador que mira la consola ve el sintoma ("Ran 0
    tests") y no la causa; en last-run.json, porque el lector del sello no
    ve stdout. Solo en la rama unittest: en la rama pytest el interprete SIEMPRE
    tiene pytest, asi que declararlo ahi seria mentira ruidosa.

    ROJO EN EL HEAD BASE: ni la linea de stdout ni el campo existen.

    MUTANTE QUE LA MATA: publicar runner_reason tambien en la rama pytest --
    la asercion de ausencia cae.
    """
    interp_ut = str(tmp_path / "venv-ut" / "Scripts" / "python.exe")
    _, sum_ut, cap_ut = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="unittest",
        interpreter=interp_ut,
        log_text=_UNITTEST_EMPTY_LOG_199A,
        returncode=0,
    )
    motivo = f"pytest ausente en {interp_ut}"
    assert motivo in cap_ut.out, f"stdout de la rama unittest: {cap_ut.out!r}"
    assert sum_ut.get("runner_reason") == motivo, sum_ut

    interp_pt = str(tmp_path / "venv-pt" / "Scripts" / "python.exe")
    _, sum_pt, cap_pt = _run_main_199a(
        tmp_path,
        monkeypatch,
        capsys,
        runner="pytest",
        interpreter=interp_pt,
        log_text="===== 5 passed in 1.23s =====\n",
        returncode=0,
    )
    assert f"pytest ausente en {interp_pt}" not in cap_pt.out, cap_pt.out
    assert "runner_reason" not in sum_pt, sum_pt


# WOT-2026-191a: pre-suite sentinel tests.  These tests deliberately use the
# real sentinel CLI through a delegated recorder to avoid a second protocol.
def _load_espera_cli_for_191a(root: Path):
    spec = importlib.util.spec_from_file_location(
        "espera_checklist_mode_191a", root / "scripts" / "espera_checklist_mode.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _recorder_191a(mod, root: Path, monkeypatch, calls: list):
    import io

    cli = _load_espera_cli_for_191a(PROJECT_ROOT)

    def run(argv):
        calls.append(tuple(argv))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(argv)
        return rc, out.getvalue()

    monkeypatch.setattr(mod, "_espera_cli", run)


def _harness_191a(
    tmp_path, monkeypatch, capsys, argv, stream=None, snapshot=None, leak=None
):
    mod = load_runner_module()
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    base = tmp_path / ".agent" / "runtime" / "pytest-safe"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
    monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
    monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
    monkeypatch.setattr(mod, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(mod, "_delivery_head_sha", lambda: "sha191a")
    monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: {"pid": 0})
    monkeypatch.setattr(mod, "release_lock", lambda: None)
    monkeypatch.setattr(mod, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(
        mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(
        mod,
        "ensure_cross_worktree_slot",
        lambda **kwargs: (None, type("L", (), {"acquired": True, "holder": None})()),
    )
    monkeypatch.setattr(mod, "make_run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        mod, "select_test_runner", lambda *args, **kwargs: (["echo"], "pytest")
    )
    monkeypatch.setattr(
        mod,
        "_start_clock_gap_monitor",
        lambda level: type("C", (), {"stop": lambda self: None})(),
    )
    monkeypatch.setattr(mod, "_apply_sleep_preflight", lambda *args: None)
    monkeypatch.setattr(mod, "_invariant_capture_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        mod, "_invariant_verify_unchanged", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(mod, "_delivery_repo_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "snapshot_canonical_state", snapshot or (lambda: {}))
    monkeypatch.setattr(mod, "check_canonical_state_leak", leak or (lambda snap: []))
    monkeypatch.setattr(
        mod, "stream_pytest", stream or (lambda cmd: (0, [], [], False))
    )
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    return mod, base


def test_191a_p3_01_off_antes_del_snapshot_y_durante_la_suite(
    tmp_path, monkeypatch, capsys
):
    cli = _load_espera_cli_for_191a(PROJECT_ROOT)
    cli.main(["on", "--mode", "observe", "--root", str(tmp_path)])
    calls = []

    def real_snapshot():
        calls.append(("snapshot",))
        return {}

    def stream(cmd):
        calls.append(("stream",))
        data = json.loads(
            (tmp_path / ".agent/runtime/espera_checklist_mode.json").read_text()
        )
        assert data["mode"] == "off"
        return 0, [], [], False

    mod, _ = _harness_191a(
        tmp_path, monkeypatch, capsys, ["--level", "all"], stream, real_snapshot
    )
    _recorder_191a(mod, tmp_path, monkeypatch, calls)
    mod.main()
    assert calls[0][0] == "status"
    assert calls[1][0] == "off"
    assert calls.index(("off", "--root", str(tmp_path))) < calls.index(("snapshot",))
    assert calls.index(("snapshot",)) < calls.index(("stream",))


@pytest.mark.parametrize("kind", ["exit0", "exit1", "exc_stream", "exc_snapshot"])
def test_191a_p3_02_restaura_on_en_finally_cada_salida(
    tmp_path, monkeypatch, capsys, kind
):
    cli = _load_espera_cli_for_191a(PROJECT_ROOT)
    cli.main(["on", "--mode", "observe", "--root", str(tmp_path)])
    calls = []

    def leak(snap):
        calls.append(("leak",))
        return []

    def stream(cmd):
        if kind == "exc_stream":
            raise RuntimeError("stream")
        return (1 if kind == "exit1" else 0), [], [], False

    def snapshot():
        if kind == "exc_snapshot":
            raise RuntimeError("snapshot")
        return {}

    mod, _ = _harness_191a(
        tmp_path, monkeypatch, capsys, ["--level", "all"], stream, snapshot, leak
    )
    _recorder_191a(mod, tmp_path, monkeypatch, calls)
    if kind.startswith("exc"):
        with pytest.raises(RuntimeError):
            mod.main()
    else:
        mod.main()
    assert ("on", "--mode", "observe", "--root", str(tmp_path)) in calls
    if kind in {"exit0", "exit1"}:
        assert calls.index(
            ("on", "--mode", "observe", "--root", str(tmp_path))
        ) > calls.index(("leak",))
    assert (
        json.loads(
            (tmp_path / ".agent/runtime/espera_checklist_mode.json").read_text()
        )["mode"]
        == "observe"
    )


@pytest.mark.parametrize(
    "state", ["ausente", "off", "caducado", "vacio", "ilegible", "activo"]
)
def test_191a_p3_03_solo_actua_si_estaba_activo(tmp_path, monkeypatch, capsys, state):
    cli = _load_espera_cli_for_191a(PROJECT_ROOT)
    target = tmp_path / ".agent/runtime/espera_checklist_mode.json"
    if state == "off":
        cli.main(["off", "--root", str(tmp_path)])
    elif state == "caducado":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            '{"mode":"observe","activated_at":"2020-01-01T00:00:00+00:00"}'
        )
    elif state == "vacio":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}")
    elif state == "ilegible":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("esto no es json")
    elif state == "activo":
        cli.main(["on", "--mode", "observe", "--root", str(tmp_path)])
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    _recorder_191a(mod, tmp_path, monkeypatch, calls)
    mod.main()
    actions = [c[0] for c in calls]
    assert actions == (["status", "off", "on"] if state == "activo" else ["status"])


def test_191a_p3_04a_cli_ausente_fail_open_una_linea(tmp_path, monkeypatch, capsys):
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    real = mod._espera_cli

    def counted(argv):
        calls.append(tuple(argv))
        return real(argv)

    monkeypatch.setattr(mod, "_espera_cli", counted)
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert sum("centinela de espera" in line for line in out.splitlines()) == 1
    assert calls == [("status", "--root", str(tmp_path))]
    assert not (tmp_path / ".agent/runtime/espera_checklist_mode.json").exists()


def test_191a_p3_04b_off_rc1_fail_open_sin_restore(tmp_path, monkeypatch, capsys):
    import io

    cli = _load_espera_cli_for_191a(PROJECT_ROOT)
    cli.main(["on", "--mode", "observe", "--root", str(tmp_path)])
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    cli_real = _load_espera_cli_for_191a(PROJECT_ROOT)

    def failing(argv):
        calls.append(tuple(argv))
        if argv[0] == "off":
            return 1, "boom"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_real.main(argv)
        return rc, buf.getvalue()

    monkeypatch.setattr(mod, "_espera_cli", failing)
    assert mod.main() == 0
    assert [c[0] for c in calls] == ["status", "off"]
    assert not any(c[0] == "on" for c in calls)
    assert (
        sum(
            "centinela de espera" in line
            for line in capsys.readouterr().out.splitlines()
        )
        == 1
    )
    data = json.loads(
        (tmp_path / ".agent/runtime/espera_checklist_mode.json").read_text()
    )
    assert data["mode"] == "observe"


@pytest.mark.parametrize(
    "argv",
    [
        ["--level", "all", "--dry-run"],
        ["--level", "all", "--status"],
        ["--level", "all", "--cleanup-only"],
        [],
    ],
)
def test_191a_p3_05_modos_sin_ciclo_cli(tmp_path, monkeypatch, capsys, argv):
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, argv)
    _recorder_191a(mod, tmp_path, monkeypatch, calls)
    mod.main()
    assert calls == []


@pytest.mark.parametrize("mode", ["observe", "off"])
def test_191a_p3_06_lector_con_cli_real(tmp_path, monkeypatch, mode):
    mod = load_runner_module()
    if mode == "observe":
        mod._espera_cli(["on", "--mode", "observe", "--root", str(tmp_path)])
        assert mod._espera_read_mode(tmp_path) == "observe"
    else:
        mod._espera_cli(["off", "--root", str(tmp_path)])
        assert mod._espera_read_mode(tmp_path) is None


@pytest.mark.parametrize("value", ["utf-8", ""])
def test_191a_p2_01_bloqueo_rc78_antes_de_locks_y_suite(
    tmp_path, monkeypatch, capsys, value
):
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    monkeypatch.setenv("PYTHONIOENCODING", value)
    for name in (
        "cleanup_known_temp_dirs",
        "ensure_cross_worktree_slot",
        "acquire_lock",
        "make_run_dir",
        "stream_pytest",
    ):
        monkeypatch.setattr(
            mod,
            name,
            lambda *a, _name=name, **k: (
                calls.append(_name) or (_ for _ in ()).throw(AssertionError(_name))
            ),
        )
    assert mod.main() == 78
    out = capsys.readouterr().out
    assert "env_inherited:PYTHONIOENCODING" in out
    assert "desdefinirla" in out and "--allow-env" in out
    assert calls == []


def test_191a_p2_02_stamp_bloqueado_6_claves_exactas(tmp_path, monkeypatch, capsys):
    from datetime import datetime

    mod, base = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    assert mod.main() == 78
    data = json.loads((base / "last-run.json").read_text())
    assert set(data) == {
        "status",
        "exit_code",
        "level",
        "started_at",
        "finished_at",
        "pre_suite",
    }
    assert isinstance(data["status"], str) and data["status"] == "pre_suite_blocked"
    assert isinstance(data["exit_code"], int) and data["exit_code"] == 78
    assert isinstance(data["level"], str) and data["level"] == "all"
    datetime.fromisoformat(data["started_at"])
    datetime.fromisoformat(data["finished_at"])
    assert data["pre_suite"] == {
        "blocked": True,
        "reason": "env_inherited:PYTHONIOENCODING",
        "allow_env": False,
    }
    assert data["status"] != "finished" and data["exit_code"] != 0


def test_191a_p2_03_allow_env_escapa_y_se_registra(tmp_path, monkeypatch, capsys):
    mod, base = _harness_191a(
        tmp_path, monkeypatch, capsys, ["--level", "all", "--allow-env"]
    )
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    seen = []
    monkeypatch.setattr(
        mod, "stream_pytest", lambda cmd: seen.append(True) or (0, [], [], False)
    )
    assert mod.main() == 0
    data = json.loads((base / "last-run.json").read_text())
    assert seen and data["pre_suite"] == {
        "blocked": False,
        "allow_env": True,
        "env_inherited": ["PYTHONIOENCODING"],
    }


@pytest.mark.parametrize(
    "case", ["ausente_all", "dry_run", "status", "cleanup_only", "level_unit"]
)
def test_191a_p2_04_sin_variable_ni_otros_modos_bloquean(
    tmp_path, monkeypatch, capsys, case
):
    argv = {
        "ausente_all": ["--level", "all"],
        "dry_run": ["--level", "all", "--dry-run"],
        "status": ["--level", "all", "--status"],
        "cleanup_only": ["--level", "all", "--cleanup-only"],
        "level_unit": [],
    }[case]
    mod, base = _harness_191a(tmp_path, monkeypatch, capsys, argv)
    if case != "ausente_all":
        monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    assert mod.main() != 78
    if case == "ausente_all":
        data = json.loads((base / "last-run.json").read_text())
        assert "pre_suite" not in data


def test_191a_p2_05a_rol_77_gana_a_78(tmp_path, monkeypatch, capsys):
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    turn = tmp_path / ".agent/collaboration/TURN.md"
    turn.parent.mkdir(parents=True, exist_ok=True)
    turn.write_text("| **ROL** | **BUILDER** |\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    assert mod.main() == 77


def test_191a_p2_05b_bloqueo_no_toca_el_centinela(tmp_path, monkeypatch, capsys):
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    calls = []
    _recorder_191a(mod, tmp_path, monkeypatch, calls)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    assert mod.main() == 78 and calls == []


def test_191a_p2_06_hijo_herda_ioenc_sin_utf8(tmp_path, monkeypatch):
    mod = load_runner_module()
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PYTHONUTF8", "1")
    captured = {}

    class Process(_MockProcessWithWaitCaptureNormal):
        pass

    def popen(command, *args, **kwargs):
        captured["env"] = kwargs["env"]
        return Process()

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    mod.stream_pytest(["cmd"])
    assert captured["env"]["PYTHONIOENCODING"] == "utf-8"
    present = "PYTHONUTF8" in captured["env"]
    assert not present


def _run_stream_pytest_child_370p(
    mod,
    tmp_path: Path,
    names: list[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, str | None]:
    """Run a real child and return only the requested environment values.

    Before: ``names`` identifies the environment keys the child may inspect.
    During: launch ``sys.executable -c`` through ``stream_pytest`` and write
        only those requested keys to a JSON file in ``tmp_path``.
    After: return the child's JSON mapping after a successful exit.
    """
    output_path = tmp_path / "child-environment.json"
    child_code = (
        "import json, os, pathlib, sys; "
        "names = json.loads(sys.argv[1]); "
        "pathlib.Path(sys.argv[2]).write_text("
        "json.dumps({name: os.environ.get(name) for name in names}), "
        "encoding='utf-8')"
    )
    returncode, _, _, _ = mod.stream_pytest(
        [sys.executable, "-c", child_code, json.dumps(names), str(output_path)],
        log_path=tmp_path / "stream-pytest-370p.log",
        env_overrides=env_overrides,
    )
    assert returncode == 0
    return json.loads(output_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "name",
    ["PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"],
    ids=["addopts", "plugins", "autoload"],
)
def test_stream_pytest_child_never_gets_pytest_control_variables(
    name, tmp_path: Path, monkeypatch
):
    """Before: one pytest control variable is present in the runner.
    During: run a real child through stream_pytest after clearing the controls.
    After: the child sees the requested control variable as absent.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    monkeypatch.setenv(name, f"value-370p-{name.lower()}")
    mod = load_runner_module()
    seen = _run_stream_pytest_child_370p(mod, tmp_path, [name])
    assert seen == {name: None}


@pytest.mark.parametrize(
    "present",
    [
        ("PYTEST_ADDOPTS",),
        ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"),
    ],
    ids=["one", "three"],
)
def test_stream_pytest_names_removed_variables_in_one_line(
    present, tmp_path: Path, monkeypatch, capsys
):
    """Before: one or all pytest control variables have private values.
    During: stream a silent child while the runner reports removed names.
    After: exactly one value-free line names exactly the variables removed.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    values = {name: f"value-370p-{name.lower()}" for name in present}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    mod = load_runner_module()
    _run_stream_pytest_child_370p(mod, tmp_path, list(present))
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert {
        name
        for name in (
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        )
        if name in lines[0]
    } == set(present)
    assert all(value not in lines[0] for value in values.values())


def test_stream_pytest_is_silent_without_control_variables(
    tmp_path: Path, monkeypatch, capsys
):
    """Before: no pytest control variables exist in the runner environment.
    During: launch the real child through stream_pytest.
    After: stream_pytest emits no control-variable notice.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    mod = load_runner_module()
    _run_stream_pytest_child_370p(mod, tmp_path, [])
    output = capsys.readouterr().out
    assert output == ""


def test_stream_pytest_removes_control_variables_from_overrides(
    tmp_path: Path, monkeypatch
):
    """Before: the override mapping supplies a pytest control variable.
    During: pass that mapping to stream_pytest and inspect a real child.
    After: the override variable is absent from the child environment.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    mod = load_runner_module()
    seen = _run_stream_pytest_child_370p(
        mod,
        tmp_path,
        ["PYTEST_ADDOPTS"],
        env_overrides={"PYTEST_ADDOPTS": "override-value-370p"},
    )
    assert seen == {"PYTEST_ADDOPTS": None}


def test_stream_pytest_passes_only_listed_variables(tmp_path: Path, monkeypatch):
    """Before: unlisted variables, a caller PYTHONPATH and TEMP are present.
    During: inspect those keys in a real stream_pytest child.
    After: only the listed ones arrive (WOT-2026-370r), and the runner prepends
        its .agent path.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    foreign_value = "foreign-value-370p"
    pytest_adjacent_value = "adjacent-value-370p"
    pythonpath_value = "caller-pythonpath-370p"
    monkeypatch.setenv("AJENA_370P", foreign_value)
    monkeypatch.setenv("PYTEST_AJENA_370P", pytest_adjacent_value)
    monkeypatch.setenv("PYTHONPATH", pythonpath_value)
    mod = load_runner_module()
    seen = _run_stream_pytest_child_370p(
        mod,
        tmp_path,
        ["AJENA_370P", "PYTEST_AJENA_370P", "PYTHONPATH", "PATH"],
    )
    assert seen == {
        "AJENA_370P": None,
        "PYTEST_AJENA_370P": None,
        "PATH": os.environ["PATH"],
        "PYTHONPATH": f"{mod._PROJECT_ROOT_BOOTSTRAP / '.agent'}{os.pathsep}{pythonpath_value}",
    }


def test_stream_pytest_leaves_runner_environment_untouched(tmp_path: Path, monkeypatch):
    """Before: the runner process has a pytest control variable set.
    During: stream a real child that requests that variable.
    After: the parent os.environ value remains unchanged.
    """
    for control in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        monkeypatch.delenv(control, raising=False)
    value = "runner-value-370p"
    monkeypatch.setenv("PYTEST_ADDOPTS", value)
    mod = load_runner_module()
    _run_stream_pytest_child_370p(mod, tmp_path, ["PYTEST_ADDOPTS"])
    observed = os.environ.get("PYTEST_ADDOPTS")
    assert observed == value


def test_191a_p2_07_constante_78_distinta():
    mod = load_runner_module()
    assert mod.EX_PRE_SUITE_BLOCKED == 78
    assert mod.EX_PRE_SUITE_BLOCKED not in {
        0,
        1,
        2,
        5,
        mod.EX_TEMPFAIL,
        mod.EX_ROLE_NOT_PERMITTED,
    }


@pytest.fixture(autouse=True)
def _191a_clear_inherited_ioencoding(monkeypatch):
    """Keep legacy in-process all-level harnesses independent of parent env."""
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)


def test_resolve_focal_args_from_range_uses_explicit_git_range(tmp_path, monkeypatch):
    """Before: a commit range changes a helper consumed by an unrelated test name.
    During: resolve the focal subset using the documented filename heuristic.
    After: no consumer is falsely selected; the result is explicitly informative.
    """
    from scripts import run_pytest_safe as runner

    test_file = tmp_path / "tests" / "unit" / "test_feature_x.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_widget(): pass\n", encoding="utf-8")

    class Result:
        returncode = 0
        stdout = "scripts/shared_helper.py\n"
        stderr = ""

    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: Result())

    selected, reason = runner.resolve_focal_args_from_range(
        "origin/main..HEAD", project_root=tmp_path
    )

    assert selected == []
    assert reason == "range_no_safe_mapping: no consumer test resolved"


def test_range_selection_skips_dangling_directory_link_and_keeps_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: tests/ contains a readable test and a dangling directory link.
    During: resolve the focal selection from a synthetic scripts/ change.
    After: return the readable test and expose the skipped link audit record.
    """
    from scripts import run_pytest_safe as runner

    tests_dir = tmp_path / "tests"
    scripts_dir = tmp_path / "scripts"
    tests_dir.mkdir()
    scripts_dir.mkdir()
    test_file = tests_dir / "test_feature_x.py"
    test_file.write_text("def test_widget(): pass\n", encoding="utf-8")
    dangling_target = tmp_path / "dangling-target"
    dangling_link = tests_dir / "dangling-link"

    class Result:
        returncode = 0
        stdout = "scripts/feature_x.py\n"
        stderr = ""

    with monkeypatch.context() as patch:
        patch.setattr(runner.subprocess, "run", lambda *args, **kwargs: Result())
        baseline_selected, baseline_reason = runner.resolve_focal_args_from_range(
            "origin/main..HEAD", project_root=tmp_path
        )
    assert baseline_selected == ["tests/test_feature_x.py"]
    assert baseline_reason is None
    assert runner.get_recursive_scan_omissions() == ()

    dangling_target.mkdir()
    if not _make_dangling_directory_link(dangling_link, dangling_target):
        pytest.skip("cannot create a directory symlink or junction here")
    dangling_target.rmdir()

    try:
        monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: Result())
        selected, reason = runner.resolve_focal_args_from_range(
            "origin/main..HEAD", project_root=tmp_path
        )
    finally:
        _remove_directory_link(dangling_link)

    assert selected == ["tests/test_feature_x.py"]
    assert reason is None
    omissions = runner.get_recursive_scan_omissions()
    assert len(omissions) == 1
    assert omissions[0]["path"].endswith("tests/dangling-link")
    assert omissions[0]["scan"] == "resolve_focal_args_from_range"


def test_snapshot_skips_dangling_directory_link_without_losing_wot_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: collaboration/ has readable WOT files and a dangling link.
    During: snapshot the isolated .agent tree.
    After: readable files match the healthy baseline and the omission is audited.
    """
    from scripts import run_pytest_safe as runner

    agent_dir = tmp_path / ".agent"
    collab = agent_dir / "collaboration"
    archive = collab / "_archive" / "plan_audit"
    archive.mkdir(parents=True)
    readable = collab / "PLAN_WOT-2026-393m.md"
    archived = archive / "AUDIT_WOT-2026-393m.md"
    readable.write_text("plan", encoding="utf-8")
    archived.write_text("audit", encoding="utf-8")
    dangling_target = tmp_path / "collaboration-target"
    dangling_link = collab / "dangling-link"

    monkeypatch.setattr(runner, "_AGENT_DIR", agent_dir)
    healthy_snapshot = runner.snapshot_canonical_state()
    assert healthy_snapshot == {
        "collaboration/PLAN_WOT-2026-393m.md": "plan",
        "collaboration/_archive/plan_audit/AUDIT_WOT-2026-393m.md": "audit",
    }
    assert runner.get_recursive_scan_omissions() == ()

    dangling_target.mkdir()
    if not _make_dangling_directory_link(dangling_link, dangling_target):
        pytest.skip("cannot create a directory symlink or junction here")
    dangling_target.rmdir()

    try:
        snapshot = runner.snapshot_canonical_state()
    finally:
        _remove_directory_link(dangling_link)

    assert snapshot == healthy_snapshot
    omissions = runner.get_recursive_scan_omissions()
    assert len(omissions) == 1
    assert omissions[0]["path"].endswith("collaboration/dangling-link")
    assert omissions[0]["scan"] == "snapshot_canonical_state"


def test_tolerant_scan_matches_rglob_for_live_directory_symlink(
    tmp_path: Path,
) -> None:
    """Before: tests/ contains a readable file and a live directory symlink.
    During: compare tolerant traversal with pathlib's healthy-tree traversal.
    After: both traversals select the same files without recording an omission.
    """
    from scripts import run_pytest_safe as runner

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_local.py").write_text("local", encoding="utf-8")
    target = tmp_path / "live-target"
    target.mkdir()
    (target / "test_linked.py").write_text("linked", encoding="utf-8")
    live_link = tests_dir / "live-link"

    try:
        os.symlink(target, live_link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a live directory symlink here")

    runner._RECURSIVE_SCAN_OMISSIONS.clear()
    try:
        expected = sorted(
            path.relative_to(tests_dir).as_posix()
            for path in tests_dir.rglob("test_*.py")
        )
        actual = sorted(
            path.relative_to(tests_dir).as_posix()
            for path in runner._iter_rglob_tolerant(
                tests_dir, "test_*.py", scan="live_symlink_parity"
            )
        )
    finally:
        _remove_directory_link(live_link)

    assert actual == expected
    assert runner.get_recursive_scan_omissions() == ()


def test_370f_gate_runs_before_canonical_pytest_and_keeps_gate_evidence(
    tmp_path, monkeypatch, capsys
):
    """The productive canonical lane invokes the consumer gate first."""
    calls = []
    mod, _ = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    monkeypatch.setattr(mod, "_canonical_suite_gate_applies", lambda args: True)
    monkeypatch.setattr(
        mod,
        "run_suite_preflight_gate",
        lambda: (
            calls.append("gate")
            or {
                "is_gate": True,
                "blocked": False,
                "head": "sha191a",
                "tree_fingerprint": "fingerprint",
                "blocking_reasons": [],
                "execution": {"status": "green", "first_red": None},
            }
        ),
    )
    monkeypatch.setattr(
        mod,
        "suite_preflight_evidence_current",
        lambda report: calls.append("entry-check") or (True, "fresh"),
    )
    monkeypatch.setattr(
        mod,
        "stream_pytest",
        lambda command: calls.append("suite") or (0, [], [], False),
    )
    assert mod.main() == 0
    assert calls.index("gate") < calls.index("entry-check") < calls.index("suite")


def test_370f_blocked_gate_writes_no_execution_sentinel(tmp_path, monkeypatch, capsys):
    """A red gate preserves its cause and prevents any canonical invocation."""
    calls = []
    mod, base = _harness_191a(tmp_path, monkeypatch, capsys, ["--level", "all"])
    monkeypatch.setattr(mod, "_canonical_suite_gate_applies", lambda args: True)
    monkeypatch.setattr(
        mod,
        "run_suite_preflight_gate",
        lambda: {
            "is_gate": True,
            "blocked": True,
            "blocking_reasons": ["consumidor rojo: tests/unit/test_record.py rc=1"],
            "execution": {
                "status": "red",
                "first_red": {"candidate": "tests/unit/test_record.py", "exit_code": 1},
            },
        },
    )
    monkeypatch.setattr(
        mod,
        "stream_pytest",
        lambda command: calls.append("suite") or (0, [], [], False),
    )
    assert mod.main() == mod.EX_PRE_SUITE_BLOCKED
    assert calls == []
    stamp = json.loads((base / "last-run.json").read_text(encoding="utf-8"))
    assert stamp["status"] == "pre_suite_blocked"
    assert "consumidor rojo" in stamp["pre_suite"]["reason"]


def test_370f_green_gate_without_serial_seal_does_not_close(tmp_path: Path):
    """The real handoff consumer rejects a gate report without last-run seal."""
    from scripts.pre_handoff_guard import assert_canonical_suite_green

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "source.py").write_text("VALUE = 1\n", encoding="utf-8")

    def git(*args: str) -> str:
        """Run one isolated Git fixture command and return its stdout."""
        result = subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "WOT test")
    git("add", "source.py")
    git("commit", "-q", "-m", "initial")
    head = git("rev-parse", "HEAD")
    seal = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    seal.parent.mkdir(parents=True)
    seal.write_text(
        json.dumps(
            {
                "suite_preflight": {
                    "is_gate": True,
                    "verdict": "VERDE",
                    "head": head,
                    "tree_fingerprint": "fingerprint",
                }
            }
        ),
        encoding="utf-8",
    )
    accepted, diagnosis = assert_canonical_suite_green(repo, "code")
    assert accepted is False
    assert diagnosis["reason"] == "status_not_finished (None)"


class TestRelevoSuiteMutex136r:
    def test_136r_r01_single_open_permission_failure_recovers(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the mutex is absent. During: the first open is denied. After: acquisition succeeds."""
        mod = load_runner_module()
        mutex = (tmp_path / "r01.mutex").resolve()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        real_open = mod.os.open
        calls = 0

        def flaky_open(path, flags, *args, **kwargs):
            nonlocal calls
            if Path(path).resolve() == mutex and calls == 0:
                calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(mutex))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(mod.os, "open", flaky_open)
        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert calls == 1
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_r02_permanent_open_permission_failure_raises(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the mutex cannot be opened. During: all twenty opens fail. After: the last PermissionError escapes."""
        mod = load_runner_module()
        mutex = (tmp_path / "r02.mutex").resolve()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        real_open = mod.os.open
        calls = 0

        def denied_open(path, flags, *args, **kwargs):
            nonlocal calls
            if Path(path).resolve() == mutex:
                calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(mutex))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(mod.os, "open", denied_open)
        with pytest.raises(PermissionError) as raised:
            mod.acquire_relevo_suite_mutex(mutex)
        assert raised.value.errno == errno.EACCES
        assert raised.value.filename == str(mutex)
        assert calls == 20

    def test_136r_r03_permission_streak_resets_and_raises_at_ten(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a live owner exists. During: permission streaks are split or reach ten. After: outcomes follow the boundary."""
        mod = load_runner_module()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        real_open = mod.os.open

        nine_mutex = (tmp_path / "r03-nine.mutex").resolve()
        nine_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        nine_calls = 0
        nine_denied = 0

        def nine_open(path, flags, *args, **kwargs):
            nonlocal nine_calls, nine_denied
            if Path(path).resolve() == nine_mutex:
                nine_calls += 1
                if nine_calls <= 10 or nine_calls >= 12:
                    nine_denied += 1
                    raise PermissionError(errno.EACCES, "denegado", str(nine_mutex))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(mod.os, "open", nine_open)
        assert mod.acquire_relevo_suite_mutex(nine_mutex) is False
        assert nine_calls == 20
        assert nine_denied == 19

        ten_mutex = (tmp_path / "r03-ten.mutex").resolve()
        ten_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        ten_calls = 0
        ten_denied = 0

        def ten_open(path, flags, *args, **kwargs):
            nonlocal ten_calls, ten_denied
            if Path(path).resolve() == ten_mutex:
                ten_calls += 1
                if ten_calls > 10:
                    ten_denied += 1
                    raise PermissionError(errno.EACCES, "denegado", str(ten_mutex))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(mod.os, "open", ten_open)
        with pytest.raises(PermissionError) as raised:
            mod.acquire_relevo_suite_mutex(ten_mutex)
        assert raised.value.errno == errno.EACCES
        assert raised.value.filename == str(ten_mutex)
        assert ten_calls == 20
        assert ten_denied == 10

    def test_136r_r04_dead_owner_unlink_retries_and_raises_when_permanent(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead owner is recorded. During: unlink fails once or always. After: recovery or PermissionError is explicit."""
        mod = load_runner_module()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: False)
        real_unlink = Path.unlink

        once_mutex = (tmp_path / "r04-once.mutex").resolve()
        once_mutex.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        unlink_calls = 0

        def once_unlink(path, *args, **kwargs):
            nonlocal unlink_calls
            if Path(path).resolve() == once_mutex and unlink_calls == 0:
                unlink_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(once_mutex))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", once_unlink)
        assert mod.acquire_relevo_suite_mutex(once_mutex) is True
        assert unlink_calls == 1
        assert json.loads(once_mutex.read_bytes())["pid"] == os.getpid()

        always_mutex = (tmp_path / "r04-always.mutex").resolve()
        always_mutex.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        always_calls = 0

        def always_unlink(path, *args, **kwargs):
            nonlocal always_calls
            if Path(path).resolve() == always_mutex:
                always_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(always_mutex))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", always_unlink)
        with pytest.raises(PermissionError):
            mod.acquire_relevo_suite_mutex(always_mutex)
        assert always_calls == 20
        assert always_mutex.exists()

    def test_136r_r05_release_retries_read_and_unlink_once(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: this process owns the mutex. During: read or unlink fails once. After: release removes it."""
        mod = load_runner_module()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        read_mutex = (tmp_path / "r05-read.mutex").resolve()
        read_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        real_read_text = Path.read_text
        read_calls = 0

        def flaky_read(path, *args, **kwargs):
            nonlocal read_calls
            if Path(path).resolve() == read_mutex and read_calls == 0:
                read_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(read_mutex))
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read)
        mod.release_relevo_suite_mutex(read_mutex)
        assert read_calls == 1
        assert not read_mutex.exists()

        unlink_mutex = (tmp_path / "r05-unlink.mutex").resolve()
        unlink_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        real_unlink = Path.unlink
        unlink_calls = 0

        def flaky_unlink(path, *args, **kwargs):
            nonlocal unlink_calls
            if Path(path).resolve() == unlink_mutex and unlink_calls == 0:
                unlink_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(unlink_mutex))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        mod.release_relevo_suite_mutex(unlink_mutex)
        assert unlink_calls == 1
        assert not unlink_mutex.exists()

    def test_136r_r06_release_permission_failure_is_raised(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: release owns a mutex. During: read or unlink always fails. After: PermissionError and file remain."""
        mod = load_runner_module()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        read_mutex = (tmp_path / "r06-read.mutex").resolve()
        read_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        real_read_text = Path.read_text
        read_calls = 0

        def denied_read(path, *args, **kwargs):
            nonlocal read_calls
            if Path(path).resolve() == read_mutex:
                read_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(read_mutex))
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied_read)
        with pytest.raises(PermissionError):
            mod.release_relevo_suite_mutex(read_mutex)
        assert read_calls == 20
        assert read_mutex.exists()

        unlink_mutex = (tmp_path / "r06-unlink.mutex").resolve()
        unlink_mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        real_unlink = Path.unlink
        unlink_calls = 0

        def denied_unlink(path, *args, **kwargs):
            nonlocal unlink_calls
            if Path(path).resolve() == unlink_mutex:
                unlink_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(unlink_mutex))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", denied_unlink)
        with pytest.raises(PermissionError):
            mod.release_relevo_suite_mutex(unlink_mutex)
        assert unlink_calls == 20
        assert unlink_mutex.exists()

    def test_136r_r07_blank_live_owner_is_not_recovered(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a writer left an empty marker. During: it writes on the ninth wait. After: the live owner remains."""
        mod = load_runner_module()
        mutex = (tmp_path / "r07.mutex").resolve()
        mutex.write_bytes(b"")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        sleep_calls = 0

        def counted_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 9:
                mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")

        monkeypatch.setattr(mod.time, "sleep", counted_sleep)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert sleep_calls >= 9
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_r08_persistent_blank_marker_is_recovered(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the marker is persistently empty. During: ten blank reads form a streak. After: acquisition succeeds."""
        mod = load_runner_module()
        mutex = (tmp_path / "r08.mutex").resolve()
        mutex.write_bytes(b"")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_r09_changed_dead_owner_is_not_unlinked(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead PID is recorded. During: the PID probe replaces it with a live owner. After: the new marker remains."""
        mod = load_runner_module()
        mutex = (tmp_path / "r09.mutex").resolve()
        mutex.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        probe_calls = 0

        def replace_with_live(pid):
            nonlocal probe_calls
            probe_calls += 1
            if pid == 999999:
                mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
                return False
            return True

        monkeypatch.setattr(mod, "is_pid_running", replace_with_live)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert probe_calls >= 2
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_r12_missing_first_read_does_not_delete_new_owner(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the marker exists. During: the first read reports disappearance after a new owner writes. After: the new owner remains."""
        mod = load_runner_module()
        mutex = (tmp_path / "r12.mutex").resolve()
        mutex.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        real_read_text = Path.read_text
        read_calls = 0
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        def vanishing_read(path, *args, **kwargs):
            nonlocal read_calls
            if Path(path).resolve() == mutex and read_calls == 0:
                read_calls += 1
                mutex.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
                raise FileNotFoundError(str(mutex))
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", vanishing_read)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert read_calls == 1
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_r12_un_fichero_dado_por_ido_no_se_borra_nunca(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a live owner has a marker. During: every read says it vanished. After: the marker stays unchanged."""
        mod = load_runner_module()
        mutex = (tmp_path / "r12-always-missing.mutex").resolve()
        original = json.dumps({"pid": os.getpid()})
        mutex.write_text(original, encoding="utf-8")
        real_read_text = Path.read_text
        read_calls = 0
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        def always_missing_read(path, *args, **kwargs):
            nonlocal read_calls
            if Path(path).resolve() == mutex:
                read_calls += 1
                raise FileNotFoundError(str(mutex))
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", always_missing_read)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert read_calls == 20
        assert mutex.read_bytes().decode("utf-8") == original

    @pytest.mark.parametrize(
        "raw",
        [b"", b"{{{", b"[1]", b'{"pid": "x"}', b'{"pid": 0}', b"\xff\xfe"],
        ids=["empty", "broken-json", "array", "string-pid", "zero-pid", "bad-utf8"],
    )
    def test_136r_contenido_sin_pid_se_recupera(
        self, raw: bytes, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the marker has no valid PID. During: the invalid streak reaches ten. After: acquisition succeeds."""
        mod = load_runner_module()
        mutex = (tmp_path / "invalid.mutex").resolve()
        mutex.write_bytes(raw)
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()

    def test_136r_lectura_denegada_suelta_no_rompe_la_toma(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a live owner has a valid marker. During: its first read is denied. After: acquisition reports contention."""
        mod = load_runner_module()
        mutex = (tmp_path / "read-denied.mutex").resolve()
        original = json.dumps({"pid": os.getpid()})
        mutex.write_text(original, encoding="utf-8")
        real_read_text = Path.read_text
        read_calls = 0
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)

        def first_denied_read(path, *args, **kwargs):
            nonlocal read_calls
            if Path(path).resolve() == mutex and read_calls == 0:
                read_calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(mutex))
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", first_denied_read)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert read_calls == 1
        assert mutex.read_bytes().decode("utf-8") == original

    @pytest.mark.parametrize(
        "kind",
        ["other-pid", "broken-json", "bad-utf8", "missing"],
        ids=["other-pid", "broken-json", "bad-utf8", "missing"],
    )
    def test_136r_soltar_no_toca_lo_ajeno(
        self, kind: str, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: release sees a foreign, invalid, unreadable, or absent marker. During: it validates without unlinking. After: bytes stay unchanged."""
        mod = load_runner_module()
        mutex = (tmp_path / "foreign.mutex").resolve()
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: True)
        if kind == "other-pid":
            original = json.dumps({"pid": os.getpid() + 1}).encode("utf-8")
            mutex.write_bytes(original)
        elif kind == "broken-json":
            original = b"{{{"
            mutex.write_bytes(original)
        elif kind == "bad-utf8":
            original = b"\xff\xfe"
            mutex.write_bytes(original)
        else:
            original = None

        mod.release_relevo_suite_mutex(mutex)
        if original is None:
            assert not mutex.exists()
        else:
            assert mutex.read_bytes() == original


def _harness_199b(tmp_path, monkeypatch, argv):
    """Build the real-lock harness for WOT-2026-199b pre-suite probes."""
    mod = load_runner_module()
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True, exist_ok=True)
    lock_dir = tmp_path / "shared" / "agent-runtime"
    monkeypatch.setattr(mod, "_AGENT_DIR", tmp_path / ".agent")
    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    monkeypatch.setattr(mod, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(mod, "LOCK_FILE", runtime / "pytest.lock")
    monkeypatch.setattr(mod, "LAST_RUN_JSON", runtime / "last-run.json")
    monkeypatch.setattr(mod, "LAST_RUN_LOG", runtime / "last-run.log")
    monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", runtime / "run_history.jsonl")
    monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_DIR", lock_dir)
    monkeypatch.setattr(
        mod, "CROSS_WORKTREE_LOCK_FILE", lock_dir / "pytest-canonical.lock"
    )
    monkeypatch.setattr(mod, "RELEVO_LOCK_FILE", lock_dir / "relevo.lock")
    monkeypatch.setattr(mod, "RELEVO_SUITE_MUTEX", lock_dir / "relevo_suite.mutex")
    monkeypatch.setattr(
        mod,
        "CROSS_WORKTREE_ADMISSION_JSONL",
        runtime / "cross_worktree_admission.jsonl",
    )
    monkeypatch.setattr(mod, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(
        mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)
    stream_calls = []
    monkeypatch.setattr(
        mod,
        "stream_pytest",
        lambda *args, **kwargs: (
            stream_calls.append((args, kwargs)) or (0, [], [], False)
        ),
    )
    real_run = mod.subprocess.run
    probe_locks = []

    def probe_or_real(*args, **kwargs):
        command = args[0]
        if "-c" in command:
            code = command[command.index("-c") + 1]
            if "import pytest" in code:
                probe_locks.append(
                    (
                        Path(mod.LOCK_FILE).exists(),
                        Path(mod.CROSS_WORKTREE_LOCK_FILE).exists(),
                    )
                )
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", probe_or_real)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    return mod, stream_calls, probe_locks


@pytest.mark.parametrize(
    "extra",
    ["", "--dry-run"],
    ids=["normal", "dry_run"],
)
def test_199b_b05_sin_confirmar_no_prueba_nada(
    tmp_path, monkeypatch, capsys, extra
) -> None:
    """WOT-2026-199b b-05: an unconfirmed probe blocks before the suite.

    Before: the real local and cross-worktree locks are available to main.
    During: both probe attempts time out while the locks are held.
    After: main writes the blocking seal, releases both locks, and never streams.
    """
    argv = ["--level", "unit", "--allow-full-unit", "199b"]
    if extra:
        argv.append(extra)
    mod, stream_calls, probe_locks = _harness_199b(tmp_path, monkeypatch, argv)

    assert mod.main() == mod.EX_PRE_SUITE_BLOCKED == 78
    assert stream_calls == []
    assert probe_locks == [(True, True), (True, True)]
    seal = json.loads(Path(mod.LAST_RUN_JSON).read_text(encoding="utf-8"))
    assert seal["status"] == "pre_suite_blocked"
    assert seal["exit_code"] == 78
    assert seal["pre_suite"]["reason"].startswith("probe_pytest: ")
    assert "5 y 60 segundos" in seal["pre_suite"]["reason"]
    assert not Path(mod.LOCK_FILE).exists()
    assert not Path(mod.CROSS_WORKTREE_LOCK_FILE).exists()
    stderr = capsys.readouterr().err
    assert "repite la corrida" in stderr
    assert seal["pre_suite"]["reason"] in stderr
    assert not Path(mod.RUN_HISTORY_JSONL).exists()


@pytest.mark.parametrize(
    "failure", ["sello", "cerrojo_local"], ids=["sello", "cerrojo_local"]
)
def test_199b_b05_cerrojos_libres_aunque_falle(tmp_path, monkeypatch, failure) -> None:
    """WOT-2026-199b b-05: seal and release failures remain fail-closed.

    Before: the real runner has acquired both locks.
    During: either the seal write or local release is forced to fail.
    After: the expected error is exposed and the cross-worktree lock is free.
    """
    mod, _stream_calls, _probe_locks = _harness_199b(
        tmp_path, monkeypatch, ["--level", "unit", "--allow-full-unit", "199b"]
    )
    if failure == "sello":
        real_write_json = mod.write_json

        def fail_seal(path, payload, fsync=False):
            if Path(path) == Path(mod.LAST_RUN_JSON):
                raise OSError("sello 199b")
            return real_write_json(path, payload, fsync=fsync)

        monkeypatch.setattr(mod, "write_json", fail_seal)
        assert mod.main() == 78
        assert not Path(mod.LOCK_FILE).exists()
        assert not Path(mod.CROSS_WORKTREE_LOCK_FILE).exists()
    else:

        def fail_local_release():
            raise PermissionError("cerrojo local 199b")

        monkeypatch.setattr(mod, "release_lock", fail_local_release)
        with pytest.raises(PermissionError, match="cerrojo local 199b"):
            mod.main()
        assert not Path(mod.CROSS_WORKTREE_LOCK_FILE).exists()


def test_199b_b06_un_verde_anterior_no_sobrevive(tmp_path, monkeypatch) -> None:
    """WOT-2026-199b b-06: an older green seal is replaced by the block.

    Before: last-run.json contains a finished green run with a tested SHA.
    During: the next invocation cannot confirm the pytest interpreter.
    After: the new seal is blocked and contains no stale tested commit SHA.
    """
    mod, _stream_calls, _probe_locks = _harness_199b(
        tmp_path, monkeypatch, ["--level", "unit", "--allow-full-unit", "199b"]
    )
    mod.LAST_RUN_JSON.parent.mkdir(parents=True, exist_ok=True)
    mod.LAST_RUN_JSON.write_text(
        json.dumps({"status": "finished", "exit_code": 0, "tested_commit_sha": "old"}),
        encoding="utf-8",
    )

    assert mod.main() == 78
    seal = json.loads(mod.LAST_RUN_JSON.read_text(encoding="utf-8"))
    assert seal["status"] == "pre_suite_blocked"
    assert seal["exit_code"] == 78
    assert "tested_commit_sha" not in seal


def test_199b_ensayo_en_paralelo_falla_con_el_detalle(
    tmp_path, monkeypatch, capsys
) -> None:
    """WOT-2026-199b b-05: rehearsal records the probe diagnostic.

    Before: rehearsal dependencies are redirected to a private runtime root.
    During: the real runner probe times out twice before stream_pytest.
    After: measurement is aborted with the timeout detail, not the unittest text.
    """
    mod = load_runner_module()
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    runtime.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_wait_for_rehearsal_admission", lambda _wait: None)
    monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: "python-test")
    monkeypatch.setenv("TEMP", str(_load_conftest().REAL_SYSTEM_TEMP))
    monkeypatch.setattr(
        mod,
        "_capture_collection",
        lambda *_args, **_kwargs: {
            "head_sha": "abc123",
            "nodeids": ["tests/test_x.py::test_x"],
            "collection_hash": mod.collection_hash(["tests/test_x.py::test_x"]),
        },
    )
    stream_calls = []
    monkeypatch.setattr(
        mod,
        "stream_pytest",
        lambda *args, **kwargs: (
            stream_calls.append((args, kwargs)) or (0, [], [], False)
        ),
    )
    real_run = mod.subprocess.run

    def timeout_probe(*args, **kwargs):
        command = args[0]
        if "-c" in command and "import pytest" in command[command.index("-c") + 1]:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", timeout_probe)
    args = SimpleNamespace(
        level="all", shards=1, xdist_workers=None, pytest_args=[], wait_lock=None
    )

    assert mod._run_parallel_rehearsal(args) == 1
    assert stream_calls == []
    run_dir = next((runtime.parent / "pytest-rehearsal").iterdir())
    measurement = json.loads((run_dir / "measurement.json").read_text(encoding="utf-8"))
    assert measurement["status"] == "aborted"
    assert "vencieron los topes configurados de 5 y 60 segundos" in measurement["error"]
    assert "requires pytest, not unittest" not in measurement["error"]
    assert "requires pytest, not unittest" not in capsys.readouterr().err


@contextlib.contextmanager
def _hold_recovery_lock(path: Path):
    """Hold a recovery lock with a separate file handle.

    Before: ``path`` identifies the permanent recovery marker.
    During: take byte zero with the platform primitive directly.
    After: release the lock and close the separate handle.
    """
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            handle.seek(0)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                handle.seek(0)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


class TestRelevoSuiteMutex136s:
    """Before: recovery can race. During: exercise the permanent lock. After: ownership is single and cleanup is safe."""

    def test_136s_s01_two_recoverers_have_at_most_one_winner(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker is shared. During: two recoverers overlap. After: exactly one acquires it."""
        mod = load_runner_module()
        mutex = (tmp_path / "s01.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        mutex.write_bytes(b'{"pid": 999999}')
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_unlink = Path.unlink
        a_parado = threading.Event()
        soltar_a = threading.Event()
        resultados = {}
        unlink_calls = 0

        def delayed_unlink(path, *args, **kwargs):
            nonlocal unlink_calls
            if (
                Path(path).resolve() == mutex
                and threading.current_thread().name == "136s-s01-A"
                and unlink_calls == 0
            ):
                unlink_calls += 1
                a_parado.set()
                assert soltar_a.wait(15)
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", delayed_unlink)

        def run(name):
            try:
                resultados[name] = mod.acquire_relevo_suite_mutex(mutex)
            except BaseException as exc:
                resultados[name] = exc

        hilo_a = threading.Thread(
            target=run, args=("A",), name="136s-s01-A", daemon=True
        )
        hilo_b = threading.Thread(
            target=run, args=("B",), name="136s-s01-B", daemon=True
        )
        try:
            hilo_a.start()
            assert a_parado.wait(15)
            hilo_b.start()
            hilo_b.join(15)
            assert not hilo_b.is_alive()
            soltar_a.set()
            hilo_a.join(15)
            assert not hilo_a.is_alive()
        finally:
            soltar_a.set()
            hilo_a.join(15)
            hilo_b.join(15)
        assert not isinstance(resultados["A"], BaseException)
        assert not isinstance(resultados["B"], BaseException)
        assert [resultados["A"], resultados["B"]].count(True) == 1
        assert resultados["A"] is True
        assert resultados["B"] is False
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()
        mod.release_relevo_suite_mutex(mutex)
        assert neighbor.exists()

    def test_136s_s02_late_recoverer_rereads_under_the_lock(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker is shared. During: the first lock attempt is paused. After: the late reader preserves the winner."""
        mod = load_runner_module()
        mutex = (tmp_path / "s02.mutex").resolve()
        mutex.write_bytes(b'{"pid": 999999}')
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_try = mod._lock_recovery_try
        a_entra = threading.Event()
        soltar_a = threading.Event()
        resultados = {}
        primera = True

        def delayed_try(handle):
            nonlocal primera
            if threading.current_thread().name == "136s-s02-A" and primera:
                primera = False
                a_entra.set()
                assert soltar_a.wait(15)
            return real_try(handle)

        monkeypatch.setattr(mod, "_lock_recovery_try", delayed_try)

        def run(name):
            try:
                resultados[name] = mod.acquire_relevo_suite_mutex(mutex)
            except BaseException as exc:
                resultados[name] = exc

        hilo_a = threading.Thread(
            target=run, args=("A",), name="136s-s02-A", daemon=True
        )
        hilo_b = threading.Thread(
            target=run, args=("B",), name="136s-s02-B", daemon=True
        )
        try:
            hilo_a.start()
            assert a_entra.wait(15)
            hilo_b.start()
            hilo_b.join(15)
            assert not hilo_b.is_alive()
            assert resultados["B"] is True
            guardado = mutex.read_bytes()
            soltar_a.set()
            hilo_a.join(15)
            assert not hilo_a.is_alive()
        finally:
            soltar_a.set()
            hilo_a.join(15)
            hilo_b.join(15)
        assert not isinstance(resultados["A"], BaseException)
        assert resultados["A"] is False
        assert mutex.read_bytes() == guardado
        mod.release_relevo_suite_mutex(mutex)

    def test_136s_s03_busy_lock_is_a_failed_attempt(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker has a held recovery lock. During: acquisition retries. After: it fails without changing bytes."""
        mod = load_runner_module()
        mutex = (tmp_path / "s03.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        original = b'{"pid": 999999}'
        mutex.write_bytes(original)
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_open = mod.os.open
        calls = 0

        def counted_open(path, flags, *args, **kwargs):
            nonlocal calls
            if Path(path).resolve() == mutex:
                calls += 1
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(mod.os, "open", counted_open)
        with _hold_recovery_lock(neighbor):
            assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert mutex.read_bytes() == original
        assert calls == 20

    def test_136s_s04_does_not_wait_for_the_lock(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker has a held recovery lock. During: acquisition runs concurrently. After: it returns while the lock remains held."""
        mod = load_runner_module()
        mutex = (tmp_path / "s04.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        mutex.write_bytes(b'{"pid": 999999}')
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        resultado = {}

        def run():
            try:
                resultado["value"] = mod.acquire_relevo_suite_mutex(mutex)
            except BaseException as exc:
                resultado["error"] = exc

        hilo = threading.Thread(target=run, name="136s-s04", daemon=True)
        try:
            with _hold_recovery_lock(neighbor):
                hilo.start()
                hilo.join(15)
                assert not hilo.is_alive()
                assert resultado.get("value") is False
                assert "error" not in resultado
        finally:
            hilo.join(30)
        assert mutex.read_bytes() == b'{"pid": 999999}'

    def test_136s_s05_neighbor_file_remains(self, tmp_path: Path, monkeypatch) -> None:
        """Before: the recovery neighbor may exist or not. During: acquire and release use it. After: it remains unchanged or is created."""
        mod = load_runner_module()
        mutex = (tmp_path / "s05.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        neighbor.write_bytes(b"previo")
        mutex.write_bytes(b'{"pid": 999999}')
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert neighbor.read_bytes() == b"previo"
        mod.release_relevo_suite_mutex(mutex)
        assert not mutex.exists()
        assert neighbor.exists()
        assert neighbor.read_bytes() == b"previo"
        second = (tmp_path / "s05-second.mutex").resolve()
        second_neighbor = second.with_name(second.name + ".recover")
        assert not second_neighbor.exists()
        second.write_bytes(b'{"pid": 999999}')
        assert mod.acquire_relevo_suite_mutex(second) is True
        assert second_neighbor.exists()
        mod.release_relevo_suite_mutex(second)
        assert second_neighbor.exists()

    def test_136s_busy_keeps_the_blank_streak(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the marker is empty. During: the first recovery lock is busy. After: the blank streak is preserved and acquisition succeeds."""
        mod = load_runner_module()
        mutex = (tmp_path / "s06.mutex").resolve()
        mutex.write_bytes(b"")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_try = mod._lock_recovery_try
        calls = 0

        def busy_once(handle):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise PermissionError(errno.EACCES, "ocupado")
            return real_try(handle)

        monkeypatch.setattr(mod, "_lock_recovery_try", busy_once)
        assert mod.acquire_relevo_suite_mutex(mutex) is True
        assert calls == 2
        assert json.loads(mutex.read_bytes())["pid"] == os.getpid()
        mod.release_relevo_suite_mutex(mutex)

    def test_136s_blank_marker_changed_under_the_lock_is_kept(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: the marker is empty. During: recovery observes a new owner under lock. After: the new marker remains unchanged."""
        mod = load_runner_module()
        mutex = (tmp_path / "s06-changed.mutex").resolve()
        mutex.write_bytes(b"")
        vivo = json.dumps({"pid": os.getpid()}).encode("utf-8")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_try = mod._lock_recovery_try
        calls = 0

        def change_once(handle):
            nonlocal calls
            calls += 1
            if calls == 1:
                mutex.write_bytes(vivo)
            return real_try(handle)

        monkeypatch.setattr(mod, "_lock_recovery_try", change_once)
        assert mod.acquire_relevo_suite_mutex(mutex) is False
        assert mutex.read_bytes() == vivo
        assert calls == 1

    def test_136s_denied_neighbor_open_counts_as_permission_failure(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker exists. During: opening its neighbor is denied. After: the permission failure is raised after twenty attempts."""
        mod = load_runner_module()
        mutex = (tmp_path / "s07.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        original = b'{"pid": 999999}'
        mutex.write_bytes(original)
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_open = Path.open
        calls = 0

        def denied_open(path, *args, **kwargs):
            nonlocal calls
            if Path(path).resolve() == neighbor:
                calls += 1
                raise PermissionError(errno.EACCES, "denegado", str(neighbor))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied_open)
        with pytest.raises(PermissionError) as raised:
            mod.acquire_relevo_suite_mutex(mutex)
        assert raised.value.filename == str(neighbor)
        assert calls == 20
        assert mutex.read_bytes() == original

    def test_136s_lock_is_free_after_an_unexpected_unlink_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker is recoverable. During: unlink raises an unexpected error. After: the recovery lock is released."""
        mod = load_runner_module()
        mutex = (tmp_path / "s08.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        original = b'{"pid": 999999}'
        mutex.write_bytes(original)
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
        real_unlink = Path.unlink

        def failed_unlink(path, *args, **kwargs):
            if Path(path).resolve() == mutex:
                raise OSError(errno.EIO, "fallo", str(mutex))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", failed_unlink)
        with pytest.raises(OSError) as raised:
            mod.acquire_relevo_suite_mutex(mutex)
        assert raised.value.errno == errno.EIO
        with _hold_recovery_lock(neighbor):
            pass
        assert mutex.read_bytes() == original

    def test_136s_lock_is_never_held_while_sleeping(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Before: a dead marker cannot be unlinked. During: each retry probes the neighbor. After: sleeps never occur under the recovery lock."""
        mod = load_runner_module()
        mutex = (tmp_path / "s09.mutex").resolve()
        neighbor = mutex.with_name(mutex.name + ".recover")
        mutex.write_bytes(b'{"pid": 999999}')
        neighbor.write_bytes(b"")
        monkeypatch.setattr(mod, "is_pid_running", lambda pid: pid != 999999)
        real_sleep = mod.time.sleep
        real_unlink = Path.unlink
        sleep_calls = 0

        def denied_unlink(path, *args, **kwargs):
            if Path(path).resolve() == mutex:
                raise PermissionError(errno.EACCES, "denegado", str(mutex))
            return real_unlink(path, *args, **kwargs)

        def checked_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            with _hold_recovery_lock(neighbor):
                pass
            real_sleep(0)

        monkeypatch.setattr(Path, "unlink", denied_unlink)
        monkeypatch.setattr(mod.time, "sleep", checked_sleep)
        with pytest.raises(PermissionError) as raised:
            mod.acquire_relevo_suite_mutex(mutex)
        assert raised.value.filename == str(mutex)
        assert sleep_calls > 20


def _git_init_586d(path: Path) -> None:
    """Create one isolated toy repository for WOT-2026-586d.

    Before: ``path`` is an empty temporary directory.
    During: initialize Git using the directory as the process cwd.
    After: leave a repository whose common directory can be resolved safely.
    """
    path.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "init", "-q"], cwd=path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def _write_link_586d(dest: Path, motor: Path, *, bom: bool = False, **values) -> None:
    """Write the destination-to-motor link used by the coordination resolver.

    Before: ``dest`` is the toy destination and ``motor`` is the toy motor.
    During: serialize explicit link fields, optionally with a UTF-8 BOM.
    After: ``motor_destination_link.json`` contains exactly the requested link.
    """
    link = {"motor_checkout": str(motor), "motor_root": str(motor)}
    link.update(values)
    data = json.dumps(link).encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    target = dest / ".agent" / "config" / "motor_destination_link.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _world_586d(tmp_path: Path, *, init_dest: bool = True, link: dict | None = None):
    """Build the two-repository WOT-2026-586d coordination world.

    Before: ``tmp_path`` is an empty pytest temporary root.
    During: create motor, destination, flight, and an optional link without using
        any repository outside the temporary root.
    After: return ``(motor, dest, flight)`` with the requested topology.
    """
    motor = tmp_path / "motor"
    dest = tmp_path / "dest"
    _git_init_586d(motor)
    dest.mkdir()
    if init_dest:
        _git_init_586d(dest)
    flight = dest / ".agent" / "runtime" / "flight" / "v1"
    flight.mkdir(parents=True)
    if link is not None:
        target = dest / ".agent" / "config" / "motor_destination_link.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(link), encoding="utf-8")
    return motor, dest, flight


def _wire_cross_lock_586d(module, motor: Path, monkeypatch):
    """Point a freshly loaded runner at one toy motor lock directory.

    Before: ``module`` has the production defaults and ``motor`` is a toy Git repo.
    During: redirect every coordination global used by the acquisition path.
    After: return the motor ``agent-runtime`` directory for fixture writes.
    """
    lock_dir = motor / ".git" / "agent-runtime"
    monkeypatch.setattr(module, "PROJECT_ROOT", motor)
    monkeypatch.setattr(module, "CROSS_WORKTREE_LOCK_DIR", lock_dir)
    monkeypatch.setattr(
        module, "CROSS_WORKTREE_LOCK_FILE", lock_dir / "pytest-canonical.lock"
    )
    monkeypatch.setattr(module, "RELEVO_LOCK_FILE", lock_dir / "relevo.lock")
    monkeypatch.setattr(module, "RELEVO_SUITE_MUTEX", lock_dir / "relevo_suite.mutex")
    return lock_dir


def _write_lock_586d(path: Path, payload: dict) -> None:
    """Write one live coordination payload for a WOT-2026-586d case.

    Before: ``path`` is inside the temporary toy motor.
    During: create its parent and serialize the supplied holder payload.
    After: the lock can be read by the production coordination functions.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("case", ["checkout", "motor_root", "bom", "sin_git"])
def test_586d_a_real_flight_uses_the_motor_locks(case, tmp_path) -> None:
    """A real flight shares all three coordination locks with its motor.

    Before: two toy repositories are independent and the destination link varies
        across checkout, fallback, BOM, and destination-without-Git cases.
    During: resolve the flight coordination paths and compare every lock to the
        motor's manually computed ``.git/agent-runtime`` directory.
    After: the destination worktree identity is retained and no destination lock
        directory is created.
    """
    module = load_runner_module()
    motor, dest, flight = _world_586d(tmp_path, init_dest=case != "sin_git")
    if case == "checkout":
        _write_link_586d(dest, motor, motor_root=str(tmp_path / "missing"))
    elif case == "motor_root":
        _write_link_586d(dest, motor, motor_checkout=str(tmp_path / "missing"))
    else:
        _write_link_586d(dest, motor, bom=case == "bom")
    paths = module.resolve_flight_coordination_paths(flight)
    expected = motor / ".git" / "agent-runtime"
    assert paths.cross_worktree_lock == expected / "pytest-canonical.lock"
    assert paths.relevo_lock == expected / "relevo.lock"
    assert paths.relevo_suite_mutex == expected / "relevo_suite.mutex"
    assert paths.worktree_root == dest.resolve()
    assert not (dest / ".git" / "agent-runtime").exists()


@pytest.mark.parametrize("case", ["suelta", "sin_enlace", "copia"])
def test_586d_any_other_folder_keeps_its_own_locks(case, tmp_path) -> None:
    """Non-flight folders retain their own coordination location.

    Before: a loose folder, a real flight without a link, or a copy below
        ``diseno`` is selected.
    During: resolve paths through the production resolver.
    After: the expected local ``agent-runtime`` directory is returned and no
        motor lock is selected.
    """
    module = load_runner_module()
    motor, dest, flight = _world_586d(tmp_path)
    if case == "suelta":
        folder = tmp_path / "suelta"
        folder.mkdir()
        expected = folder / "agent-runtime"
    elif case == "sin_enlace":
        folder = flight
        expected = dest / ".git" / "agent-runtime"
    else:
        _write_link_586d(dest, motor)
        folder = flight / "diseno" / "copia"
        folder.mkdir(parents=True)
        expected = dest / ".git" / "agent-runtime"
    paths = module.resolve_flight_coordination_paths(folder)
    assert paths.cross_worktree_lock.parent == expected
    assert paths.relevo_lock.parent == expected
    assert paths.relevo_suite_mutex.parent == expected
    assert paths.worktree_root == (dest if case != "suelta" else folder).resolve()
    assert paths.cross_worktree_lock.parent != motor / ".git" / "agent-runtime"


@pytest.mark.parametrize("case", ["ilegible", "sin_motor", "no_git"])
def test_586d_a_broken_link_is_an_error(case, tmp_path) -> None:
    """A present but unusable motor link fails closed without writing locks.

    Before: the real-flight link is malformed, empty, or points only to a
        non-repository directory.
    During: resolve the flight paths and require the documented unresolved error.
    After: no ``agent-runtime`` directory exists in either Git directory or the
        flight tree.
    """
    module = load_runner_module()
    motor, dest, flight = _world_586d(tmp_path)
    target = dest / ".agent" / "config" / "motor_destination_link.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if case == "ilegible":
        target.write_bytes(b"{roto")
    else:
        link = (
            {}
            if case == "sin_motor"
            else {
                "motor_checkout": str(tmp_path / "not-a-repository"),
                "motor_root": str(tmp_path / "not-a-repository"),
            }
        )
        if case == "no_git":
            (tmp_path / "not-a-repository").mkdir()
        target.write_text(json.dumps(link), encoding="utf-8")
    with pytest.raises(
        module.CoordinationUnresolvedError, match="cerrojos del motor sin resolver"
    ):
        module.resolve_flight_coordination_paths(flight)
    assert not (motor / ".git" / "agent-runtime").exists()
    assert not (dest / ".git" / "agent-runtime").exists()
    assert not (flight / "agent-runtime").exists()


@pytest.mark.parametrize("case", ["relevo", "mutex"])
def test_586d_wait_lock_waits_for_the_handoff(case, tmp_path, monkeypatch) -> None:
    """The wait option retries after a live handoff or short mutex.

    Before: the toy motor contains the selected live handoff marker.
    During: use a monotonic clock that releases the marker on the first ten
        second wait and call ``ensure_cross_worktree_slot`` with 30 seconds.
    After: the slot is acquired, rc is ``None``, and only one wait of 10 seconds
        or more was requested.
    """
    module = load_runner_module()
    motor, _dest, _flight = _world_586d(tmp_path)
    lock_dir = _wire_cross_lock_586d(module, motor, monkeypatch)
    if case == "relevo":
        relevo_path = lock_dir / "relevo.lock"
        _write_lock_586d(relevo_path, {"pid": os.getpid(), "phase": "A"})
    else:
        relevo_path = lock_dir / "relevo_suite.mutex"
        _write_lock_586d(relevo_path, {"pid": os.getpid()})
    clock = [100.0]
    sleeps = []

    def monotonic():
        return clock[0]

    def sleep(seconds):
        if seconds >= 1.0:
            sleeps.append(seconds)
            clock[0] += seconds
            relevo_path.unlink(missing_ok=True)

    monkeypatch.setattr(module.time, "monotonic", monotonic)
    monkeypatch.setattr(module.time, "sleep", sleep)
    rc, result = module.ensure_cross_worktree_slot(False, 30, level="unit")
    assert rc is None
    assert result.acquired is True
    assert sleeps == [10.0]
    module.release_cross_worktree_lock()


def test_586d_wait_lock_gives_up_on_time(tmp_path, monkeypatch) -> None:
    """The wait option returns rc 76 when the handoff never releases.

    Before: a live handoff marker remains in the toy motor for the whole wait.
    During: inject a monotonic clock and record the two bounded sleeps for a
        15-second deadline.
    After: rc is ``EX_RELEVO_IN_PROGRESS``, the marker remains, and no suite lock
        was acquired.
    """
    module = load_runner_module()
    motor, _dest, _flight = _world_586d(tmp_path)
    lock_dir = _wire_cross_lock_586d(module, motor, monkeypatch)
    marker = lock_dir / "relevo.lock"
    _write_lock_586d(marker, {"pid": os.getpid(), "phase": "A"})
    clock = [100.0]
    sleeps = []

    def monotonic():
        return clock[0]

    def sleep(seconds):
        if seconds >= 1.0:
            sleeps.append(seconds)
            clock[0] += seconds

    monkeypatch.setattr(module.time, "monotonic", monotonic)
    monkeypatch.setattr(module.time, "sleep", sleep)
    rc, result = module.ensure_cross_worktree_slot(False, 15, level="unit")
    assert rc == module.EX_RELEVO_IN_PROGRESS
    assert result.acquired is False
    assert sleeps == [10.0, 5.0]
    assert marker.exists()
    assert not (lock_dir / "pytest-canonical.lock").exists()
