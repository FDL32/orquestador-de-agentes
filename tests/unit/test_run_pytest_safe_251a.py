"""Deterministic runner checks for WOT-2026-251a."""

from __future__ import annotations

import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import run_pytest_safe as rps


def test_all_excludes_eval_without_changing_explicit_marker_mode():
    """The all-level default excludes opt-in eval tests, explicit markers win."""
    assert rps.normalize_pytest_args([], "all") == [
        "-m",
        "not eval",
        *rps.DEFAULT_PYTEST_ARGS,
    ]
    assert rps.normalize_pytest_args(["-m", "eval"], "all") == ["-m", "eval"]
    assert rps.pytest_args_mode([]) == rps.DEFAULT_ARGS_MODE


def test_parse_args_keeps_passed_explanation_out_of_pytest_remainder(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--passed-explanation", "texto de cierre"],
    )

    args = rps.parse_args()

    assert args.passed_explanation == "texto de cierre"
    assert args.pytest_args == []


def test_append_run_history_omits_explanation_when_absent(tmp_path, monkeypatch):
    history = tmp_path / "run_history.jsonl"
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)

    rps.append_run_history({"passed": 3, "exit_code": 0})
    rps.append_run_history({"passed": 4, "exit_code": 0, "explanation": "explicado"})

    rows = [
        json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()
    ]
    assert "explanation" not in rows[0]
    assert rows[1]["explanation"] == "explicado"


def test_dry_run_writes_explanation_to_seal_and_history(tmp_path, monkeypatch):
    """The runner flag reaches both durable artifacts without launching pytest."""
    agent_dir = tmp_path / ".agent"
    runtime_dir = agent_dir / "runtime" / "pytest-safe"
    runtime_dir.mkdir(parents=True)
    last_run = runtime_dir / "last-run.json"
    history = runtime_dir / "run_history.jsonl"
    lock_file = runtime_dir / "pytest.lock"
    cross_dir = runtime_dir / "cross"

    monkeypatch.setattr(rps, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(rps, "_AGENT_DIR", agent_dir)
    monkeypatch.setattr(rps, "_detect_mismatched_agent_dir", lambda: None)
    monkeypatch.setattr(rps, "RUNTIME_DIR", runtime_dir)
    monkeypatch.setattr(rps, "LAST_RUN_JSON", last_run)
    monkeypatch.setattr(rps, "LAST_RUN_LOG", runtime_dir / "last-run.log")
    monkeypatch.setattr(rps, "RUN_HISTORY_JSONL", history)
    monkeypatch.setattr(rps, "LOCK_FILE", lock_file)
    monkeypatch.setattr(rps, "CROSS_WORKTREE_LOCK_DIR", cross_dir)
    monkeypatch.setattr(rps, "CROSS_WORKTREE_LOCK_FILE", cross_dir / "pytest.lock")
    monkeypatch.setattr(rps, "_delivery_repo_root", lambda: tmp_path)
    monkeypatch.setattr(rps, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(
        rps,
        "select_test_runner",
        lambda *_args, **_kwargs: (["pytest", "tests/"], "pytest"),
    )
    monkeypatch.setattr(rps, "_collect_environment", lambda: {})
    monkeypatch.setattr(rps, "_emit_env_preflight", lambda _summary: None)
    monkeypatch.setattr(rps, "_invariant_capture_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        rps,
        "ensure_cross_worktree_slot",
        lambda **_kwargs: (None, rps.CrossWorktreeLockResult(acquired=False)),
    )
    monkeypatch.setattr(rps, "release_cross_worktree_lock", lambda: None)

    class _ClockMonitor:
        def stop(self):
            return None

    monkeypatch.setattr(rps, "_start_clock_gap_monitor", lambda _level: _ClockMonitor())
    monkeypatch.setattr(
        rps,
        "parse_args",
        lambda: Namespace(
            cleanup_only=False,
            status=False,
            force_unlock=False,
            force_parallel=False,
            force_relevo=None,
            wait_lock=None,
            dry_run=True,
            allow_env=False,
            level="unit",
            select_from_diff=False,
            focal_range=None,
            xdist_workers=None,
            baseline_base=None,
            shards=1,
            shard_acceptance_registry=None,
            passed_explanation="WOT-2026-251a",
            pytest_args=[],
        ),
    )

    assert rps.main() == 0

    seal = json.loads(last_run.read_text(encoding="utf-8"))
    row = json.loads(history.read_text(encoding="utf-8").splitlines()[-1])
    assert seal["explanation"] == "WOT-2026-251a"
    assert row["explanation"] == "WOT-2026-251a"
    assert "--passed-explanation" not in " ".join(seal["pytest_args"])


# WOT-2026-251c
def _251c_write_synthetic(path: Path) -> None:
    """Before: path is a temporary Python test file.
    During: writes marked and unmarked tests for runner selection checks.
    After: path contains the requested synthetic pytest module.
    """
    path.write_text(
        "import pytest\n\n"
        "def test_normal():\n"
        "    pass\n\n"
        "@pytest.mark.eval\n"
        "def test_eval():\n"
        "    pass\n\n"
        "@pytest.mark.integration\n"
        "def test_integration():\n"
        "    pass\n\n"
        "@pytest.mark.eval\n"
        "@pytest.mark.integration\n"
        "def test_ambas():\n"
        "    pass\n",
        encoding="utf-8",
    )


def _251c_run_child(
    extra: list[str], args: list[str]
) -> subprocess.CompletedProcess[str]:
    """Before: extra and args are prepared pytest arguments.
    During: launches pytest from the motor root without its cache provider.
    After: returns the child process result with captured text output.
    """
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *extra, *args],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )


def _251c_write_eval_synthetic(path: Path, include_normal: bool) -> None:
    """Before: path is a temporary Python test file.
    During: writes only eval tests and an optional normal test.
    After: path contains the focused c-05 pytest module.
    """
    normal = "def test_normal():\n    pass\n\n" if include_normal else ""
    path.write_text(
        f"import pytest\n\n{normal}@pytest.mark.eval\ndef test_eval():\n    pass\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("mode", ["unit", "con_m_eval"], ids=["unit", "con_m_eval"])
def test_251c_c01_unit_solo_recoge_lo_que_no_lleva_marca(tmp_path, mode):
    """Before: a synthetic module contains normal, eval, integration tests.
    During: collects it with the unit default or an explicit eval marker.
    After: the collected names match the selected marker contract.
    """
    test_file = tmp_path / "test_251c_c01.py"
    _251c_write_synthetic(test_file)
    raw_args = [str(test_file)] if mode == "unit" else ["-m", "eval", str(test_file)]
    args = rps.normalize_pytest_args(raw_args, "unit")
    result = _251c_run_child(["--collect-only", "-q"], args)
    nombres = sorted(
        line.rsplit("::", 1)[1].strip()
        for line in result.stdout.splitlines()
        if "::" in line
    )
    esperado = ["test_normal"] if mode == "unit" else ["test_ambas", "test_eval"]
    assert nombres == esperado, f"c-01 recogidas: {nombres}"


@pytest.mark.parametrize(
    ("raw_args", "esperado"),
    [
        (
            ["-m", "eval", "tests/x.py"],
            ["-m", "eval", "tests/x.py"],
        ),
        (["-meval", "tests/x.py"], ["-meval", "tests/x.py"]),
        (
            ["--", "-m", "eval", "tests/x.py"],
            ["-m", "eval", "tests/x.py"],
        ),
    ],
    ids=["suelto", "pegado", "tras_separador"],
)
def test_251c_c02_un_m_explicito_manda_en_unit(raw_args, esperado):
    """Before: raw args contain an explicit pytest marker expression.
    During: normalizes them for the unit level.
    After: the explicit marker arguments remain authoritative.
    """
    args = rps.normalize_pytest_args(raw_args, "unit")
    assert args == esperado, f"c-02 args: {args}"


def test_251c_c02_sin_m_unit_pone_el_filtro():
    """Before: raw args contain only a test path.
    During: normalizes them for the unit level without an explicit marker.
    After: the unit exclusion expression precedes the test path.
    """
    args = rps.normalize_pytest_args(["tests/x.py"], "unit")
    assert args == ["-m", "not integration and not eval", "tests/x.py"], (
        f"c-02 args: {args}"
    )


@pytest.mark.parametrize("level", ["integration", "all"], ids=["integration", "all"])
def test_251c_c03_integration_y_all_no_cambian(level):
    """Before: the integration or all level has no explicit marker.
    During: normalizes empty pytest arguments for that level.
    After: the expected level-specific literal remains unchanged.
    """
    args = rps.normalize_pytest_args([], level)
    esperado = (
        ["-m", "integration", "tests", "-q", "-p", "no:cacheprovider"]
        if level == "integration"
        else ["-m", "not eval", "tests", "-q", "-p", "no:cacheprovider"]
    )
    assert args == esperado, f"c-03 args: {args}"


def test_251c_c03_los_tres_niveles_filtran_distinto():
    """Before: unit, integration, and all are available runner levels.
    During: normalizes empty arguments for each level.
    After: each level has a distinct marker expression.
    """
    expresiones = [
        rps.normalize_pytest_args([], level)[1]
        for level in ["unit", "integration", "all"]
    ]
    assert len(set(expresiones)) == 3, f"c-03 expresiones: {expresiones}"


@pytest.mark.parametrize(
    "mode",
    ["solo_eval", "con_m_eval", "mezcla"],
    ids=["solo_eval", "con_m_eval", "mezcla"],
)
def test_251c_c05_pedir_solo_eval_en_unit_no_da_verde(tmp_path, mode):
    """Before: a synthetic module contains eval tests, optionally a normal one.
    During: runs unit selection with or without an explicit eval marker.
    After: pytest reports the expected no-test, pass, or deselection result.
    """
    test_file = tmp_path / "test_251c_c05.py"
    _251c_write_eval_synthetic(test_file, include_normal=mode == "mezcla")
    raw_args = [str(test_file)]
    if mode == "con_m_eval":
        raw_args = ["-m", "eval", str(test_file)]
    args = rps.normalize_pytest_args(raw_args, "unit")
    result = _251c_run_child(["-q"], args)
    if mode == "solo_eval":
        assert result.returncode == 5, f"c-05 rc: {result.returncode}"
        assert "1 deselected" in result.stdout, f"c-05 salida: {result.stdout!r}"
    elif mode == "con_m_eval":
        assert result.returncode == 0, f"c-05 rc: {result.returncode}"
        assert "1 passed" in result.stdout, f"c-05 salida: {result.stdout!r}"
    else:
        assert result.returncode == 0, f"c-05 rc: {result.returncode}"
        assert "1 passed, 1 deselected" in result.stdout, (
            f"c-05 salida: {result.stdout!r}"
        )
