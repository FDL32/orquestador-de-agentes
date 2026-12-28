"""Acceptance tests for WOT-2026-370e runner/preflight wiring."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"


def _git(repo: Path, *args: str) -> str:
    """Run a deterministic Git fixture command and return stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def _load_runner_module(name: str):
    """Load the real runner source under an isolated module name."""
    spec = importlib.util.spec_from_file_location(name, RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _prepare_main(
    module,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    events: list[str] | None = None,
    *,
    dry_run: bool = True,
) -> Path:
    """Prepare a minimal real ``main`` invocation without running pytest."""
    runtime = root / ".agent" / "runtime" / "pytest-safe"
    run_dir = root / "run"
    runtime.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "PROJECT_ROOT", root)
    monkeypatch.setattr(module, "_PROJECT_ROOT", root)
    monkeypatch.setattr(module, "_PROJECT_ROOT_BOOTSTRAP", root)
    monkeypatch.setattr(module, "_AGENT_DIR", root / ".agent")
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(root))
    monkeypatch.setattr(module, "LAST_RUN_JSON", runtime / "last-run.json")
    monkeypatch.setattr(module, "LAST_RUN_LOG", runtime / "last-run.log")
    monkeypatch.setattr(module, "RUN_HISTORY_JSONL", runtime / "run_history.jsonl")
    monkeypatch.setattr(module, "make_run_dir", lambda: run_dir)
    monkeypatch.setattr(module, "resolve_test_interpreter", lambda: sys.executable)
    monkeypatch.setattr(module, "_delivery_head_sha", lambda: "abc123")
    monkeypatch.setattr(
        module, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    monkeypatch.setattr(module, "snapshot_canonical_state", lambda: {})
    monkeypatch.setattr(module, "check_canonical_state_leak", lambda snapshot: [])
    monkeypatch.setattr(
        module,
        "_invariant_capture_state",
        lambda *args, **kwargs: SimpleNamespace(
            head="abc123", status="", head_reflog_len=0
        ),
    )
    monkeypatch.setattr(
        module, "_invariant_verify_unchanged", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        module,
        "_start_clock_gap_monitor",
        lambda level: SimpleNamespace(stop=lambda: None),
    )
    monkeypatch.setattr(module, "_collect_environment", lambda: {})
    monkeypatch.setattr(module, "_apply_sleep_preflight", lambda *args: None)
    monkeypatch.setattr(module, "append_run_history", lambda summary: None)
    monkeypatch.setattr(module, "emit_suite_regression_report", lambda: None)
    monkeypatch.setattr(module, "release_cross_worktree_lock", lambda: None)
    monkeypatch.setattr(
        module,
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
        module,
        "select_test_runner",
        lambda interpreter, args, xdist, run_dir, test_dir: (["pytest"], "pytest"),
    )
    lock = {"pid": 0, "started_at": "2026-01-01T00:00:00+00:00", "cwd": str(root)}

    def _acquire(**kwargs):
        if events is not None:
            events.append("acquire_lock")
        return lock

    def _release() -> None:
        if events is not None:
            events.append("release_lock")

    monkeypatch.setattr(module, "acquire_lock", _acquire)
    monkeypatch.setattr(module, "release_lock", _release)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--level", "unit"]
        + (["--dry-run"] if dry_run else ["--", "tests/unit/test_run_pytest_safe.py"]),
    )
    return runtime / "last-run.json"


def _prepare_370m_canonical(
    module,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    rc: int,
) -> tuple[Path, list[list[str]]]:
    """Prepare canonical main with a recording pytest double for m-04 to m-08."""
    last_run = _prepare_main(module, root, monkeypatch, dry_run=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])
    import scripts.flight.suite_preflight as suite_preflight

    monkeypatch.setattr(
        suite_preflight, "run_preflight", lambda *args, **kwargs: {"verdict": "GREEN"}
    )
    calls: list[list[str]] = []

    def _stream(command: list[str]) -> tuple[int, list[str], list[str], bool]:
        calls.append(command)
        return rc, [], [], False

    monkeypatch.setattr(module, "stream_pytest", _stream)
    monkeypatch.setattr(module, "parse_run_metrics", lambda text: {})
    monkeypatch.setattr(
        module,
        "_parse_junit_report",
        lambda *args, **kwargs: {
            "failed_test_ids": [],
            "error_test_ids": [],
            "failure_details": {},
            "enumeration_status": "complete",
        },
    )
    monkeypatch.setattr(module, "_read_last_run_log_text", lambda: "1 passed")
    return last_run, calls


@pytest.mark.parametrize(
    ("argv", "dry_run"),
    [
        (
            ["--level", "unit", "--", "tests/unit/test_run_pytest_safe.py"],
            False,
        ),
        (["--level", "unit", "--dry-run"], True),
        (["--level", "all", "--", "tests/unit/test_run_pytest_safe.py"], False),
        (["--level", "all", "--dry-run"], True),
    ],
)
def test_370o_o01_without_gate_never_runs_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    dry_run: bool,
) -> None:
    """Non-gate runs keep both locks and never invoke informative preflight."""
    module = _load_runner_module("run_pytest_safe_wot_370o_o01")
    events: list[str] = []
    root = tmp_path / ("case-" + ("dry" if dry_run else "run"))
    last_run = _prepare_main(module, root, monkeypatch, events, dry_run=dry_run)
    cross_lock = (
        None,
        SimpleNamespace(
            acquired=True,
            holder=None,
            relevo_holder=None,
            forced_relevo_override=None,
        ),
    )

    def _acquire_cross(**kwargs):
        events.append("acquire_cross_worktree")
        return cross_lock

    def _release_cross() -> None:
        events.append("release_cross_worktree")

    monkeypatch.setattr(module, "ensure_cross_worktree_slot", _acquire_cross)
    monkeypatch.setattr(module, "release_cross_worktree_lock", _release_cross)
    import scripts.flight.suite_preflight as suite_preflight

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _run_preflight(*args, **kwargs):
        calls.append((args, kwargs))
        return {"verdict": "GREEN"}

    monkeypatch.setattr(suite_preflight, "run_preflight", _run_preflight)
    if not dry_run:
        monkeypatch.setattr(module, "stream_pytest", lambda command: (0, [], [], False))
        monkeypatch.setattr(module, "parse_run_metrics", lambda text: {})
        monkeypatch.setattr(
            module,
            "_parse_junit_report",
            lambda *args, **kwargs: {
                "failed_test_ids": [],
                "error_test_ids": [],
                "failure_details": {},
                "enumeration_status": "complete",
            },
        )
        monkeypatch.setattr(module, "_read_last_run_log_text", lambda: "1 passed")
    if argv[1] == "all":
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])

    rc = module.main()

    assert rc == 0
    assert events == [
        "acquire_cross_worktree",
        "acquire_lock",
        "release_lock",
        "release_cross_worktree",
    ]
    assert calls == []
    summary = json.loads(last_run.read_text(encoding="utf-8"))
    assert summary["suite_preflight"] == {
        "present": False,
        "info": "suite preflight no ejecutado: solo corre como puerta de la suite canonica; candidatos: python scripts/flight/suite_preflight.py --preflight --no-run",
    }


def test_default_behavior_is_identical_except_for_additive_preflight_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activating the reporter changes only the additive summary key."""
    active = _load_runner_module("run_pytest_safe_wot_370e_active")
    root = tmp_path / "same-root"
    active_last_run = _prepare_main(active, root, monkeypatch)
    monkeypatch.setattr(active, "iso_now", lambda: "2026-12-09T00:00:00+00:00")
    monkeypatch.setattr(
        active, "emit_suite_preflight_report", lambda: {"present": True, "info": "ok"}
    )
    active_out = io.StringIO()
    with contextlib.redirect_stdout(active_out):
        active_code = active.main()
    active_summary = json.loads(active_last_run.read_text(encoding="utf-8"))

    inactive = _load_runner_module("run_pytest_safe_wot_370e_inactive")
    inactive_last_run = _prepare_main(inactive, root, monkeypatch)
    monkeypatch.setattr(inactive, "iso_now", lambda: "2026-12-09T00:00:00+00:00")
    monkeypatch.setattr(inactive, "emit_suite_preflight_report", lambda: None)
    inactive_out = io.StringIO()
    with contextlib.redirect_stdout(inactive_out):
        inactive_code = inactive.main()
    inactive_summary = json.loads(inactive_last_run.read_text(encoding="utf-8"))

    assert active_code == inactive_code == 0
    assert active_out.getvalue() == inactive_out.getvalue()
    active_summary.pop("run_id", None)
    inactive_summary.pop("run_id", None)
    assert active_summary == {
        **inactive_summary,
        "suite_preflight": active_summary["suite_preflight"],
    }


def _make_real_fixture(
    tmp_path: Path, *, writes_marker: bool = False
) -> tuple[Path, Path]:
    """Create the isolated Git fixture used by the real-run checks."""
    repo = tmp_path / "fixture"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    marker = repo / "imported.marker"
    test_source = ""
    if writes_marker:
        test_source += f'from pathlib import Path\nPath({str(marker)!r}).write_text("imported", encoding="utf-8")\n\n'
    test_source += (
        "from src import calc\n\n\ndef test_add():\n    assert calc.add(2, 2) == 4\n"
    )
    (repo / "tests" / "test_calc.py").write_text(test_source, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    _git(repo, "add", "src/calc.py", "tests/test_calc.py")
    _git(repo, "commit", "-q", "-m", "initial")
    initial = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", initial)
    (repo / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    _git(repo, "add", "src/calc.py")
    _git(repo, "commit", "-q", "-m", "seed mutant")
    return repo, marker


def test_370o_o02_real_run_leaves_no_informative_trace(tmp_path: Path) -> None:
    """A real subset run keeps pytest's failure and leaves no preflight trace."""
    repo, _ = _make_real_fixture(tmp_path)

    env = os.environ.copy()
    env["AGENT_PROJECT_ROOT"] = str(repo)
    result = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--level",
            "unit",
            "--wait-lock",
            "60",
            "--",
            "tests/test_calc.py",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    last_run = repo / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    assert result.returncode == 1, result.stdout + result.stderr
    summary = json.loads(last_run.read_text(encoding="utf-8"))
    assert summary["suite_preflight"]["present"] is False
    assert not (
        repo / ".agent" / "runtime" / "pytest-safe" / "last-preflight.json"
    ).exists()


def test_370o_o03_real_dry_run_collects_nothing(tmp_path: Path) -> None:
    """A real dry run does not import the selected test module."""
    repo, marker = _make_real_fixture(tmp_path, writes_marker=True)
    env = os.environ.copy()
    env["AGENT_PROJECT_ROOT"] = str(repo)
    result = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--level",
            "unit",
            "--wait-lock",
            "60",
            "--dry-run",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()


def test_370o_o04_gate_report_is_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A canonical gate report is persisted with the additive gate fields."""
    module = _load_runner_module("run_pytest_safe_wot_370o_o04")
    root = tmp_path / "gate-root"
    last_run = _prepare_main(module, root, monkeypatch, dry_run=False)
    gate = {
        "is_gate": True,
        "blocked": False,
        "head": "abc123",
        "verdict": "PARCIAL",
        "blocking_reasons": [],
        "execution": {"status": "green"},
    }
    monkeypatch.setattr(module, "run_suite_preflight_gate", lambda: dict(gate))
    monkeypatch.setattr(
        module, "suite_preflight_evidence_current", lambda report: (True, "ok")
    )
    monkeypatch.setattr(module, "stream_pytest", lambda command: (0, [], [], False))
    monkeypatch.setattr(module, "parse_run_metrics", lambda text: {})
    monkeypatch.setattr(
        module,
        "_parse_junit_report",
        lambda *args, **kwargs: {
            "failed_test_ids": [],
            "error_test_ids": [],
            "failure_details": {},
            "enumeration_status": "complete",
        },
    )
    monkeypatch.setattr(module, "_read_last_run_log_text", lambda: "1 passed")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

    rc = module.main()

    assert rc == 0
    summary = json.loads(last_run.read_text(encoding="utf-8"))
    assert summary["suite_preflight"] == {
        **gate,
        "present": True,
        "info": "suite preflight gate informativo; la suite canonica continua",
    }


def test_370m_m01_gate_never_calls_run_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-01: the gate does not call the preflight launcher."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m01")
    import scripts.flight.suite_preflight as suite_preflight

    calls: list[object] = []
    monkeypatch.setattr(
        suite_preflight,
        "run_preflight",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"verdict": "GREEN"},
    )

    report = module.run_suite_preflight_gate()

    assert calls == []
    assert report["verdict"] == "NO MIRADO"


def test_370m_m02_report_is_not_looked_at_and_never_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-02: the gate returns the exact non-blocking sentinel shape."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m02")
    calls: list[object] = []
    import scripts.flight.suite_preflight as suite_preflight

    monkeypatch.setattr(
        suite_preflight,
        "run_preflight",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"verdict": "GREEN"},
    )

    report = module.run_suite_preflight_gate()

    assert set(report) == {"verdict", "blocked", "present", "reason", "info"}
    assert report["verdict"] == "NO MIRADO"
    assert report["blocked"] is False
    assert report["present"] is True
    assert calls == []


def test_370m_m03_reason_names_who_covers_it_and_how_to_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-03: the sentinel explains its coverage and inspection command."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m03")
    calls: list[object] = []
    import scripts.flight.suite_preflight as suite_preflight

    monkeypatch.setattr(
        suite_preflight,
        "run_preflight",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"verdict": "GREEN"},
    )
    reason = module.run_suite_preflight_gate()["reason"]

    assert "WOT-2026-428a" in reason
    assert "ensayo en paralelo" in reason
    assert "python scripts/flight/suite_preflight.py --preflight --no-run" in reason
    assert "\n" not in reason
    assert calls == []


def test_370m_m04_main_launches_the_suite_and_returns_its_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """m-04: a NO MIRADO gate still launches the canonical suite."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m04")
    last_run, calls = _prepare_370m_canonical(module, tmp_path / "m04", monkeypatch, 3)

    rc = module.main()

    assert len(calls) == 1
    assert rc == 3
    assert json.loads(last_run.read_text(encoding="utf-8"))["exit_code"] == 3


@pytest.mark.parametrize(
    ("report", "expected_reason"),
    [
        ({"verdict": "PARCIAL", "blocked": False}, "evidencia sin SHA completo"),
        (
            {
                "verdict": "NO MIRADO",
                "blocked": True,
                "blocking_reasons": ["bloqueo de prueba"],
            },
            "bloqueo de prueba",
        ),
    ],
    ids=["sin-sha", "no-mirado-bloqueado"],
)
def test_370m_m05_other_reports_are_still_checked(
    report: dict[str, object],
    expected_reason: str,
) -> None:
    """m-05: blocked and non-sentinel reports retain evidence validation."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m05")

    current, reason = module.suite_preflight_evidence_current(report)

    assert current is False
    assert reason == expected_reason


def test_370m_m06_screen_says_it_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """m-06: the applicable gate is announced once on screen."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m06_screen")
    _last_run, _calls = _prepare_370m_canonical(
        module, tmp_path / "m06-screen", monkeypatch, 0
    )

    assert module.main() == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    lines = [line for line in output.splitlines() if "NO MIRADO" in line]
    assert len(lines) == 1
    assert "python scripts/flight/suite_preflight.py --preflight --no-run" in lines[0]


@pytest.mark.parametrize(
    "argv",
    [
        ["--level", "all", "--dry-run"],
        ["--level", "all", "--status"],
        ["--level", "all", "--cleanup-only"],
        ["--level", "all", "--", "tests/unit/test_run_pytest_safe.py"],
    ],
    ids=["dry-run", "status", "cleanup-only", "ficheros"],
)
def test_370m_m06_silent_when_the_gate_does_not_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """m-06: non-canonical lanes do not print the gate sentinel."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m06_silent")
    _prepare_main(module, tmp_path / "m06-silent", monkeypatch, dry_run=True)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    monkeypatch.setattr(module, "stream_pytest", lambda command: (0, [], [], False))

    assert module.main() == 0
    captured = capsys.readouterr()
    assert "NO MIRADO" not in captured.out + captured.err


def test_370m_m07_last_run_json_keeps_the_gate_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """m-07: last-run.json retains the informational gate report."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m07")
    last_run, _calls = _prepare_370m_canonical(module, tmp_path / "m07", monkeypatch, 0)

    assert module.main() == 0
    report = json.loads(last_run.read_text(encoding="utf-8"))["suite_preflight"]
    assert report["verdict"] == "NO MIRADO"
    assert report["present"] is True
    assert (
        "python scripts/flight/suite_preflight.py --preflight --no-run"
        in report["reason"]
    )


@pytest.mark.parametrize(
    "case", ["main", "informe-sin-info"], ids=["main", "informe-sin-info"]
)
def test_370m_m08_info_never_says_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """m-08: persisted informational text never claims execution."""
    module = _load_runner_module("run_pytest_safe_wot_370m_m08")
    if case == "main":
        last_run, _calls = _prepare_370m_canonical(
            module, tmp_path / "m08", monkeypatch, 0
        )
        assert module.main() == 0
        info = json.loads(last_run.read_text(encoding="utf-8"))["suite_preflight"][
            "info"
        ]
    else:
        info = module.emit_suite_preflight_report(
            {"verdict": "PARCIAL", "blocked": False}
        )["info"]
    assert isinstance(info, str) and info
    assert "ejecutado" not in info


def test_370m_m09_registry_citation_is_unique_and_does_not_block() -> None:
    """m-09: the producer registry cites the unique fsync write."""
    from scripts.flight.check_producer_registry import (
        load_registry,
        resolve_registry_citations,
    )

    registry_path = PROJECT_ROOT / ".agent" / "config" / "producer_registry.yaml"
    registry = load_registry(registry_path)
    blocking, _warnings = resolve_registry_citations(registry, PROJECT_ROOT)
    entry = next(
        item
        for item in registry["productores"]
        if item["ruta_o_patron"] == ".agent/runtime/pytest-safe/last-run.*"
    )
    script_text = entry["script_contiene"]
    lines = RUNNER_PATH.read_text(encoding="utf-8").splitlines()

    assert blocking == []
    assert sum(script_text in line for line in lines) == 1
