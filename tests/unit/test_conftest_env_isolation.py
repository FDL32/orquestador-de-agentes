"""Integration tests for the per-test ``AGENT_PROJECT_ROOT`` isolation fixture.

Before: each child pytest module fixes the environment state before fixture
setup, so the scenarios do not inherit an accidental launcher value.
During: one child test mutates the variable and the following child test
observes the state restored by the fixture teardown.
After: the child run must stay green, expose the leaking test nodeid in the
warning log, and never expose the route value itself.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHILD_TEST_DIR = PROJECT_ROOT / "tests" / "unit"


def _run_child_suite(case_name: str, source: str) -> tuple[str, str, int]:
    """Run a temporary child suite with a deliberately controlled environment.

    Before: ``source`` contains a two-test scenario and the parent environment
    may or may not contain ``AGENT_PROJECT_ROOT``.
    During: write the scenario below the real ``tests`` conftest, run pytest in
    a subprocess, and capture both output streams.
    After: remove the temporary source and return its nodeid suffix, output,
    and exit code for assertions in the parent test.
    """
    child_path = CHILD_TEST_DIR / (f"_tmp_env_isolation_{os.getpid()}_{case_name}.py")
    child_path.write_text(source, encoding="utf-8", newline="\n")
    child_env = os.environ.copy()
    child_env.pop("AGENT_PROJECT_ROOT", None)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(child_path),
                "-q",
                "-p",
                "no:cacheprovider",
                "-o",
                "log_cli=true",
                "--log-cli-level=WARNING",
            ],
            cwd=PROJECT_ROOT,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
    finally:
        with contextlib.suppress(FileNotFoundError):
            child_path.unlink()
    return (
        f"{child_path.name}::test_{case_name}_leaks",
        result.stdout + result.stderr,
        result.returncode,
    )


def test_absent_agent_project_root_is_restored_and_logged() -> None:
    """Verify an absent variable is restored after a leaking test.

    Before: the child module explicitly removes the variable before fixture
    setup.
    During: the first child test adds a route value and the second checks that
    teardown removed it.
    After: pytest succeeds and logs only the variable name plus the nodeid.
    """
    nodeid, output, exit_code = _run_child_suite(
        "absent",
        """
import os

os.environ.pop("AGENT_PROJECT_ROOT", None)


def test_absent_leaks():
    value = os.environ.get("AGENT_PROJECT_ROOT")
    assert value is None
    os.environ["AGENT_PROJECT_ROOT"] = "sensitive-route-value"


def test_absent_restored():
    value = os.environ.get("AGENT_PROJECT_ROOT")
    assert value is None
""",
    )

    assert exit_code == 0, output
    assert "AGENT_PROJECT_ROOT fuga detectada" in output
    assert nodeid in output
    assert "sensitive-route-value" not in output


def test_present_agent_project_root_is_restored_exactly() -> None:
    """Verify a present variable keeps its explicit initial value.

    Before: the child module explicitly sets the known initial value before
    fixture setup, independently of the launcher environment.
    During: the first child test changes that value and the second checks the
    exact original value after teardown.
    After: pytest succeeds and the leakage evidence still identifies the test.
    """
    nodeid, output, exit_code = _run_child_suite(
        "present",
        """
import os

os.environ["AGENT_PROJECT_ROOT"] = "explicit-initial-root"


def test_present_leaks():
    value = os.environ.get("AGENT_PROJECT_ROOT")
    assert value == "explicit-initial-root"
    os.environ["AGENT_PROJECT_ROOT"] = "sensitive-route-value"


def test_present_restored():
    value = os.environ.get("AGENT_PROJECT_ROOT")
    assert value == "explicit-initial-root"
""",
    )

    assert exit_code == 0, output
    assert "AGENT_PROJECT_ROOT fuga detectada" in output
    assert nodeid in output
    assert "sensitive-route-value" not in output
