"""Tests for the preflight stdout contract between its emitter and consumer.

Before: the real prepush emitter and closeout consumer are importable from the
repository root, and the test constructs real ``CheckResult`` values.
During: each case captures stdout emitted by the preflight functions and feeds
that exact output to the real closeout parser or step.
After: the stable rows, diagnostics, degradation banner, and verdict semantics
remain coupled without hand-written stdout fixtures.
"""

from __future__ import annotations

import inspect
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import prepush_check  # noqa: E402
from prepush_check import CheckResult  # noqa: E402
from scripts.closeout_steps.gates import (  # noqa: E402
    _DEGRADED_PREFLIGHT_BANNER,
    _PREFLIGHT_FAIL_PREFIX,
    _extract_degraded_prepush_failures,
    step_prepush_check,
)
from scripts.session_closeout import StepResult  # noqa: E402


def _emit_report(
    *results: CheckResult, verdict: tuple[bool, bool] | None = None
) -> str:
    """Capture the real preflight report and optional verdict.

    Before: ``results`` contains real preflight ``CheckResult`` instances.
    During: invokes the production report/verdict emitters under stdout capture.
    After: returns exactly the text produced by those emitters.
    """
    stream = io.StringIO()
    with redirect_stdout(stream):
        prepush_check._print_preflight_report(list(results))
        if verdict is not None:
            prepush_check._print_preflight_verdict(*verdict)
    return stream.getvalue()


def _completed_process(stdout: str) -> CompletedProcess[str]:
    """Build the subprocess result expected by ``step_prepush_check``.

    Before: ``stdout`` is emitted by the real preflight functions.
    During: creates a successful completed-process value without changing it.
    After: returns a zero-exit result carrying that exact stdout.
    """
    return CompletedProcess(
        args=["prepush_check.py"], returncode=0, stdout=stdout, stderr=""
    )


def _run_step(stdout: str) -> StepResult:
    """Run the real closeout step against captured preflight stdout.

    Before: ``stdout`` is a report emitted by ``prepush_check``.
    During: supplies only the script runner and diagnostic callback seams.
    After: returns the real ``StepResult`` produced by ``step_prepush_check``.
    """
    return step_prepush_check(
        PROJECT_ROOT,
        dry_run=False,
        run_script_fn=lambda *_args, **_kwargs: _completed_process(stdout),
        process_diagnostic_fn=lambda _result: "unused",
        step_result_cls=StepResult,
        skip_gates=True,
    )


def test_module_docstring_declares_the_stable_stdout_contract() -> None:
    """The emitter header declares all anchors consumed during closeout.

    Before: the module docstring is the public declaration surface.
    During: checks the required literals and the skip-gates explanation.
    After: all five stdout anchors and the unique consumer are documented.
    """
    docstring = prepush_check.__doc__ or ""
    required_anchors = (
        "[OK]",
        "[FAIL]",
        "[WARN]",
        " (informacional)",
        "PREFLIGHT CON FALLOS pero --skip-gates activo",
    )

    assert all(anchor in docstring for anchor in required_anchors)
    assert "scripts/closeout_steps/gates.py" in docstring
    assert "--skip-gates" in docstring
    assert "exit code 0" in docstring


def test_blocking_failure_row_is_parseable_by_the_real_consumer() -> None:
    """A blocking failure is emitted at column zero and parsed by name.

    Before: a real blocking ``CheckResult`` is supplied to the emitter.
    During: captures the report and passes it to the real degradation parser.
    After: one failure tuple names ``Ruff Check`` and its diagnostic context.
    """
    stdout = _emit_report(
        CheckResult(
            name="Ruff Check",
            passed=False,
            output="scripts/x.py:1:1: E501",
            is_blocking=True,
        )
    )

    assert "[FAIL] Ruff Check" in stdout.splitlines()
    assert _extract_degraded_prepush_failures(stdout) == [
        ("Ruff Check", ["scripts/x.py:1:1: E501"])
    ]


def test_consumer_anchors_are_substrings_of_real_degraded_stdout() -> None:
    """The consumer's failure and banner anchors are emitted literally.

    Before: the real emitter receives a blocking failure and skip-gates verdict.
    During: captures both report and verdict output.
    After: both consumer constants and the exact degradation line are present.
    """
    stdout = _emit_report(
        CheckResult("Ruff Check", False, "failure", True),
        verdict=(True, True),
    )

    assert _PREFLIGHT_FAIL_PREFIX in stdout
    assert _DEGRADED_PREFLIGHT_BANNER in stdout
    assert (
        "PREFLIGHT CON FALLOS pero --skip-gates activo: cierre NO bloqueado" in stdout
    )


def test_diagnostics_are_indented_truncated_and_parsed_in_order() -> None:
    """The emitter truncates diagnostics and the parser keeps the first three.

    Before: the blocking check has twelve distinct diagnostic lines.
    During: captures the real report and parses its emitted indentation.
    After: ten lines plus the truncation marker are emitted, with three parsed.
    """
    diagnostics = [f"linea-{index}" for index in range(1, 13)]
    stdout = _emit_report(
        CheckResult("Ruff Check", False, "\n".join(diagnostics), True)
    )
    indented = [line for line in stdout.splitlines() if line.startswith("      ")]

    assert len(indented) == 11
    assert indented[:10] == [f"      {line}" for line in diagnostics[:10]]
    assert indented[10] == "      ... y 2 lineas mas"
    assert _extract_degraded_prepush_failures(stdout) == [
        ("Ruff Check", diagnostics[:3])
    ]


def test_ok_and_informational_warn_rows_are_not_failures() -> None:
    """Successful and informational rows do not trigger degraded parsing.

    Before: the report contains one OK and one non-blocking failed check.
    During: captures the real row labels and parses the captured stdout.
    After: both rows are visible and the parser returns no blocking failures.
    """
    stdout = _emit_report(
        CheckResult("Clean Check", True, "", True),
        CheckResult("Advisory Check", False, "advisory", False),
    )

    assert "[OK] Clean Check" in stdout.splitlines()
    assert "[WARN] Advisory Check (informacional)" in stdout.splitlines()
    assert _extract_degraded_prepush_failures(stdout) == []


def test_nested_fail_line_is_not_parsed_as_a_second_check() -> None:
    """An indented nested ``[FAIL]`` remains diagnostic context only.

    Before: a blocking check output contains a nested failure-looking line.
    During: emits and parses the real report.
    After: exactly the outer check is returned by the parser.
    """
    stdout = _emit_report(
        CheckResult("Outer Check", False, "[FAIL] interno\ncontexto", True)
    )
    failures = _extract_degraded_prepush_failures(stdout)

    assert "      [FAIL] interno" in stdout.splitlines()
    assert failures == [("Outer Check", ["[FAIL] interno", "contexto"])]


def test_closeout_step_distinguishes_emitted_degraded_and_clean_stdout() -> None:
    """The real closeout step distinguishes degraded and clean emitted output.

    Before: creates one degraded and one clean stdout stream from the emitter.
    During: feeds each stream through a false subprocess runner.
    After: degraded output is WARN/non-blocking and clean output is PASS/blocking.
    """
    degraded_stdout = _emit_report(
        CheckResult("Ruff Check", False, "failure", True),
        verdict=(True, True),
    )
    clean_stdout = _emit_report(
        CheckResult("Ruff Check", True, "", True),
        verdict=(False, False),
    )

    degraded = _run_step(degraded_stdout)
    clean = step_prepush_check(
        PROJECT_ROOT,
        dry_run=False,
        run_script_fn=lambda *_args, **_kwargs: _completed_process(clean_stdout),
        process_diagnostic_fn=lambda _result: "unused",
        step_result_cls=StepResult,
        skip_gates=False,
    )

    assert degraded.status == "WARN"
    assert degraded.blocking is False
    assert "Ruff Check" in degraded.detail
    assert "All blocking quality checks passed" not in degraded.detail
    assert clean.status == "PASS"
    assert clean.blocking is True
    assert clean.detail == "All blocking quality checks passed"


@pytest.mark.parametrize(
    ("blocking_failed", "skip_gates", "expected"),
    [
        (
            True,
            True,
            "PREFLIGHT CON FALLOS pero --skip-gates activo: cierre NO bloqueado",
        ),
        (True, False, "PREFLIGHT BLOQUEADO: corrija los problemas antes de push"),
        (False, False, "PREFLIGHT EXITOSO: arbol listo para push"),
    ],
)
def test_preflight_verdict_banners_and_return_order(
    blocking_failed: bool, skip_gates: bool, expected: str
) -> None:
    """The three verdict banners and skip-gates return order stay exact.

    Before: receives each supported verdict combination.
    During: captures the real verdict and inspects the production return block.
    After: the exact banner is emitted and skip-gates returns before blocking.
    """
    stream = io.StringIO()
    with redirect_stdout(stream):
        prepush_check._print_preflight_verdict(blocking_failed, skip_gates)

    assert expected in stream.getvalue().splitlines()
    source = inspect.getsource(prepush_check.run_preflight_check)
    assert (
        "if skip_gates:\n        return 0\n    return 0 if not blocking_failed else 1"
        in source
    )
