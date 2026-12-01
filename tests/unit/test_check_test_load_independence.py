"""Tests for the AST guard that protects test load independence."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from scripts import check_test_load_independence as guard


def _write_fixture(tmp_path: Path, source: str, name: str = "test_fixture.py") -> Path:
    """Before: a synthetic Python source is supplied as text.

    During: write the source below a temporary test tree.

    After: return the path that the guard can scan without executing the fixture.
    """
    path = tmp_path / "tests" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return path


def _run(path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    """Before: a fixture path exists and the guard module is importable.

    During: run the production entry point against exactly that path.

    After: return the real return code and diagnostic lines for assertions.
    """
    rc = guard.main([str(path)])
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    return rc, lines


def test_w1_detects_direct_clock_delta(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """A direct clock delta in an assert is reported once."""
    path = _write_fixture(
        tmp_path,
        """
        import time

        def test_clock():
            assert time.perf_counter() - time.perf_counter() >= 0
        """,
    )

    rc, lines = _run(path, capsys)

    assert rc == 0
    assert len(lines) == 1
    assert "W1" in lines[0]
    assert path.name in lines[0]


def test_c1_direct_literal_detects_opencode_launcher(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """A literal opencode executable in a subprocess argv is reported once."""
    path = _write_fixture(
        tmp_path,
        """
        import subprocess

        def test_cli():
            subprocess.run(["opencode", "agent", "list"], check=True)
        """,
    )

    rc, lines = _run(path, capsys)

    assert rc == 0
    assert len(lines) == 1
    assert "C1-directa-AST-literal" in lines[0]
    assert path.name in lines[0]


@pytest.mark.parametrize(
    "source",
    [
        """
        import subprocess

        def test_git():
            subprocess.run(["git", "show", "HEAD:.opencode/opencode.json"])
        """,
        """
        import subprocess
        import sys

        def test_model_id():
            subprocess.run([sys.executable, "script.py", "--model", "opencode|nan/x"])
        """,
    ],
)
def test_c1_exact_executable_avoids_substring_false_positives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
):
    """Only argv position zero with the exact literal is a C1 direct hit."""
    path = _write_fixture(tmp_path, source)

    rc, lines = _run(path, capsys)

    assert rc == 0
    assert lines == []


def test_clock_measurement_without_assert_is_allowed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """Reading and recording elapsed time is not itself a violation."""
    path = _write_fixture(
        tmp_path,
        """
        import time

        def test_telemetry():
            start = time.time()
            elapsed = time.time() - start
            print(elapsed)
        """,
    )

    rc, lines = _run(path, capsys)

    assert rc == 0
    assert lines == []


def test_enforce_mode_changes_blockable_warning_to_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """The explicit environment flag is off by default and enables blocking."""
    path = _write_fixture(
        tmp_path,
        """
        import time

        def test_clock():
            assert time.perf_counter() - time.perf_counter() >= 0
        """,
    )

    rc_warn, warn_lines = _run(path, capsys)
    monkeypatch.setenv("TEST_LOAD_INDEPENDENCE_ENFORCE", "1")
    rc_error, error_lines = _run(path, capsys)

    assert rc_warn == 0
    assert warn_lines[0].startswith("[test-load-independence] WARN:")
    assert rc_error == 1
    assert error_lines[0].startswith("[test-load-independence] ERROR:")


def test_eval_marker_exempts_blockable_findings_in_both_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    """The AST decorator is the only permission for known eval-dependent tests."""
    path = _write_fixture(
        tmp_path,
        """
        import pytest
        import time

        @pytest.mark.eval
        def test_eval_clock():
            assert time.perf_counter() - time.perf_counter() >= 0
        """,
    )

    rc_warn, warn_lines = _run(path, capsys)
    monkeypatch.setenv("TEST_LOAD_INDEPENDENCE_ENFORCE", "1")
    rc_error, error_lines = _run(path, capsys)

    assert rc_warn == 0
    assert warn_lines == []
    assert rc_error == 0
    assert error_lines == []


def test_helper_warnings_are_emitted_per_call_site(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """Helper classification is permanent WARN and counts direct call-sites."""
    path = _write_fixture(
        tmp_path,
        """
        def test_helpers():
            cawe._agent_permission_rules()
            cawe._debug_agent()
        """,
    )

    rc, lines = _run(path, capsys)

    assert rc == 0
    assert len(lines) == 2
    assert all("C1-via-helper" in line for line in lines)


def test_hook_wiring_is_automatic_and_policy_has_no_manual_entry() -> None:
    """The new guard is wired automatically by its scoped pre-commit entry."""
    root = Path(__file__).resolve().parents[2]
    hook = (root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    policy = (root / "scripts" / "guard_wiring_policy.yaml").read_text(encoding="utf-8")

    assert "check-test-load-independence" in hook
    assert "files: '^tests/.*\\.py$'" in hook
    assert "entry: uv run python scripts/check_test_load_independence.py" in hook
    assert "check_test_load_independence:" not in policy
