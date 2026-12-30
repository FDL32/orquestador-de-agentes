"""Proves the WOT-2026-160x suite gate is wired before every test path.

Companion to tests/unit/test_check_manager_role_for_suite.py, which tests the
pure evaluator. These tests remove the harness mark explicitly and verify that
only a concrete test file, the explicit exemption, or the non-empty manager
mark can pass the early gate.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"


def load_runner_module():
    spec = importlib.util.spec_from_file_location("run_pytest_safe", RUNNER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module._probe_cpu_load = lambda window_s=0.3: (None, [])
    module._probe_foreign_pytest = lambda: (None, [])
    module._probe_sleep_ac = lambda: (0, [])
    return module


def _write_turn(tmp_path: Path, role: str) -> None:
    turn_dir = tmp_path / ".agent" / "collaboration"
    turn_dir.mkdir(parents=True, exist_ok=True)
    (turn_dir / "TURN.md").write_text(
        f"| **ROL** | **{role}** |\n| **Plan ID** | WOT-2026-117a |\n",
        encoding="utf-8",
    )


def _stub_for_pass_through(mod, tmp_path: Path, monkeypatch) -> None:
    """Wire just enough so a run that passes the gate can reach dry-run exit 0."""
    base = tmp_path / ".agent" / "runtime" / "pytest-safe"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_PROJECT_ROOT_BOOTSTRAP", tmp_path)
    # Admission log and machine lock: never the real ones (WOT-2026-069k, k-11).
    monkeypatch.setattr(mod, "RUNTIME_DIR", base)
    monkeypatch.setattr(mod, "CROSS_WORKTREE_LOCK_DIR", tmp_path / "agent-runtime")
    monkeypatch.setattr(mod, "LAST_RUN_JSON", base / "last-run.json")
    monkeypatch.setattr(mod, "LAST_RUN_LOG", base / "last-run.log")
    monkeypatch.setattr(mod, "RUN_HISTORY_JSONL", base / "run_history.jsonl")
    monkeypatch.setattr(
        mod, "cleanup_known_temp_dirs", lambda: {"removed": [], "failed": []}
    )
    lock_obj = {
        "pid": 0,
        "started_at": "2026-01-01T00:00:00+00:00",
        "cwd": str(tmp_path),
    }
    monkeypatch.setattr(mod, "acquire_lock", lambda force_unlock=False: lock_obj)
    monkeypatch.setattr(mod, "release_lock", lambda: None)
    monkeypatch.setattr(
        mod,
        "select_test_runner",
        lambda interp, args, xdist, run_dir, test_dir: (["echo"], "pytest"),
    )
    monkeypatch.setattr(mod, "resolve_test_interpreter", lambda: sys.executable)


@pytest.mark.parametrize("blocked_role", ["BUILDER", "REVISOR"])
def test_level_all_is_blocked_before_any_other_work_when_role_is_not_manager(
    tmp_path: Path, monkeypatch, blocked_role: str
) -> None:
    """A non-Manager TURN.md blocks --level all with EX_ROLE_NOT_PERMITTED (77),
    without ever reaching lock acquisition (acquire_lock is never patched in,
    so a call to the real one would hit the repo's own lock -- it must not).
    """
    mod = load_runner_module()
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)
    _write_turn(tmp_path, blocked_role)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--level", "all"])

    def _fail_if_called(*args, **kwargs):
        raise AssertionError(
            "acquire_lock must not run: the role gate should short-circuit first"
        )

    monkeypatch.setattr(mod, "acquire_lock", _fail_if_called)

    code = mod.main()

    assert code == mod.EX_ROLE_NOT_PERMITTED
    assert code == 77


def test_level_all_is_blocked_when_role_is_manager_without_mark(
    tmp_path: Path, monkeypatch
) -> None:
    """TURN.md Manager no longer authorizes a run without the mark."""
    mod = load_runner_module()
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    _write_turn(tmp_path, "MANAGER")
    _stub_for_pass_through(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["run_pytest_safe.py", "--level", "all", "--dry-run"]
    )

    code = mod.main()

    assert code == mod.EX_ROLE_NOT_PERMITTED


def test_level_all_is_blocked_when_turn_file_absent_without_mark(
    tmp_path: Path, monkeypatch
) -> None:
    """TURN.md absent does not create an implicit authorization."""
    mod = load_runner_module()
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    _stub_for_pass_through(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["run_pytest_safe.py", "--level", "all", "--dry-run"]
    )

    code = mod.main()

    assert code == mod.EX_ROLE_NOT_PERMITTED


def test_level_unit_without_file_is_gated(tmp_path: Path, monkeypatch) -> None:
    """The gate covers a no-file unit invocation before the old selector check."""
    mod = load_runner_module()
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)
    _write_turn(tmp_path, "BUILDER")
    _stub_for_pass_through(mod, tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", "--dry-run"])

    code = mod.main()

    assert code == mod.EX_ROLE_NOT_PERMITTED


class _PassThrough160xError(Exception):
    """Stop a positive gate probe before it can execute a real test process."""


def _160x_main_until_runner(mod, tmp_path: Path, monkeypatch, argv: list[str]):
    """Run main until the first post-gate operation and translate that stop."""
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    try:
        return mod.main()
    except _PassThrough160xError:
        return "pasa"


def _160x_clear_authority(monkeypatch) -> None:
    """Remove both authorities before a case installs its own mark."""
    monkeypatch.delenv("RUN_PYTEST_SAFE_MANAGER", raising=False)
    monkeypatch.delenv("RUN_PYTEST_SAFE_SELFCHECK_EXEMPT", raising=False)


def _world_160x(tmp_path: Path, monkeypatch):
    """Build the isolated 160x world before the first call to ``main``.

    Before: a case has only its temporary root and the host process environment.
    During: install every runner seam, remove both authorities, and record any
        operation that must remain unreachable while the role gate is broken.
    After: return the loaded runner and the shared operation-call list.
    """
    _160x_clear_authority(monkeypatch)
    mod = load_runner_module()
    _stub_for_pass_through(mod, tmp_path, monkeypatch)
    (tmp_path / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    calls: list[str] = []

    original_acquire_lock = mod.acquire_lock
    original_ensure_cross_worktree_slot = mod.ensure_cross_worktree_slot

    def _acquire_lock(*args, **kwargs):
        calls.append("acquire_lock")
        return original_acquire_lock(*args, **kwargs)

    def _ensure_cross_worktree_slot(*args, **kwargs):
        calls.append("ensure_cross_worktree_slot")
        return original_ensure_cross_worktree_slot(*args, **kwargs)

    def _run_suite_preflight_gate(*args, **kwargs):
        calls.append("run_suite_preflight_gate")
        return {
            "verdict": "GREEN",
            "reason": "160x",
            "blocked": False,
            "blocking_reasons": [],
        }

    monkeypatch.setattr(mod, "acquire_lock", _acquire_lock)
    monkeypatch.setattr(mod, "ensure_cross_worktree_slot", _ensure_cross_worktree_slot)
    monkeypatch.setattr(mod, "run_suite_preflight_gate", _run_suite_preflight_gate)
    monkeypatch.setattr(
        mod,
        "_load_shard_acceptance_registry",
        lambda _path: (None, "ausente", tmp_path / "registro.json"),
    )
    monkeypatch.setattr(mod, "_run_parallel_rehearsal", lambda _args: "ensayo")
    monkeypatch.setattr(mod, "_run_shards_calibration", lambda _args: "calibra")
    monkeypatch.setattr(mod, "resolve_focal_args", lambda _raw: ([], "vacio"))
    monkeypatch.setattr(
        mod,
        "resolve_focal_args_from_range",
        lambda _value: ([], "vacio"),
    )
    monkeypatch.setattr(
        mod,
        "_abort_on_mismatch",
        lambda: (_ for _ in ()).throw(_PassThrough160xError()),
    )
    mod._world_160x_calls = calls
    return mod, calls


@pytest.mark.parametrize("caso", ["unit", "integration", "all"])
def test_160x_a1_without_file_needs_the_mark(
    caso: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: a whole level has no file. During: compare no mark and mark. After: only the mark passes."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    argv = ["--allow-full-unit", "m"] if caso == "unit" else ["--level", caso]

    assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
    assert "BLOQUEADO" in capsys.readouterr().out
    assert calls == []

    monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")
    assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == "pasa"


@pytest.mark.parametrize("caso", ["nodeid", "windows", "directorio", "k", "ignore"])
def test_160x_a2_only_a_test_file_is_concrete(
    caso: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: selectors mix files, directories and option values. During: apply the concrete-file rule. After: only test files pass."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    args_by_case = {
        "nodeid": ["--", "tests/unit/test_x.py::t"],
        "windows": ["--", r"tests\unit\test_x.py"],
        "directorio": ["--", "tests/unit"],
        "k": ["--", "-k", "x"],
        "ignore": ["--", "--ignore", "tests/unit/test_x.py"],
    }
    argv = ["--level", "integration", *args_by_case[caso]]
    if caso in {"nodeid", "windows"}:
        assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == "pasa"
    else:
        code = _160x_main_until_runner(mod, tmp_path, monkeypatch, argv)
        assert code == 77
        assert "BLOQUEADO" in capsys.readouterr().out
        assert calls == []


@pytest.mark.parametrize(
    "caso",
    ["calibracion", "calibracion_status", "ensayo", "ensayo_status", "ensayo_rango"],
)
def test_160x_a3_early_returns_are_gated(
    caso: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: an early calibration or rehearsal return is requested. During: gate it first. After: no mark is 77 and a mark reaches the stub."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    base = {
        "calibracion": ["--shards-calibration"],
        "calibracion_status": ["--shards-calibration", "--status"],
        "ensayo": ["--level", "all", "--parallel-rehearsal"],
        "ensayo_status": ["--level", "all", "--parallel-rehearsal", "--status"],
        "ensayo_rango": [
            "--level",
            "all",
            "--parallel-rehearsal",
            "--focal-range",
            "A..B",
        ],
    }
    argv = base[caso]
    monkeypatch.setattr(
        mod,
        "resolve_focal_args_from_range",
        lambda _value: (["tests/unit/test_x.py"], None),
    )
    assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
    assert "BLOQUEADO" in capsys.readouterr().out
    assert calls == []

    monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")
    monkeypatch.setattr(mod, "_run_shards_calibration", lambda _args: "calibra")
    monkeypatch.setattr(mod, "_run_parallel_rehearsal", lambda _args: "ensayo")
    expected = "calibra" if caso.startswith("calibracion") else "ensayo"
    assert mod.main() == expected


@pytest.mark.parametrize("caso", ["sin_marca", "con_marca", "con_fichero"])
def test_160x_a4_dry_run(caso: str, tmp_path: Path, monkeypatch, capsys) -> None:
    """Before: dry-run is selected with or without a file. During: apply the mark gate. After: only the expected forms pass."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    argv = ["--level", "all", "--dry-run"]
    if caso == "con_fichero":
        argv = ["--dry-run", "--", "tests/unit/test_x.py"]
    if caso == "sin_marca":
        assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
        assert "BLOQUEADO" in capsys.readouterr().out
        assert calls == []
        return
    if caso == "con_marca":
        monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")
    monkeypatch.setattr(mod, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    code = mod.main()
    assert code == 0
    if caso == "con_marca":
        assert (
            tmp_path
            / ".agent"
            / "runtime"
            / "pytest-safe"
            / "cross_worktree_admission.jsonl"
        ).is_file()


@pytest.mark.parametrize("caso", ["sin_marca", "con_marca", "con_fichero"])
def test_160x_a5_shards(caso: str, tmp_path: Path, monkeypatch, capsys) -> None:
    """Before: two shards are requested. During: check role before acceptance. After: no mark is 77 and accepted forms retain 79."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    argv = ["--shards", "2"]
    if caso == "con_fichero":
        argv += ["--", "tests/unit/test_x.py"]
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    if caso == "sin_marca":
        assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
        assert "BLOQUEADO" in capsys.readouterr().out
        assert calls == []
        return
    if caso == "con_marca":
        monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")
    assert mod.main() == 79


@pytest.mark.parametrize("caso", ["diff", "rango"])
def test_160x_a6_resolved_files_count_once(
    caso: str, tmp_path: Path, monkeypatch
) -> None:
    """Before: focal resolution returns one file. During: resolve once and reuse it. After: dry-run reaches the runner with that file."""
    mod, _world_calls = _world_160x(tmp_path, monkeypatch)
    calls = {"resolver": 0, "runner": []}
    if caso == "diff":
        monkeypatch.setattr(
            mod,
            "resolve_focal_args",
            lambda _raw: (
                calls.__setitem__("resolver", calls["resolver"] + 1)
                or (["tests/unit/test_x.py"], None)
            ),
        )
        argv = ["--dry-run", "--select-from-diff"]
    else:
        monkeypatch.setattr(
            mod,
            "resolve_focal_args_from_range",
            lambda _value: (
                calls.__setitem__("resolver", calls["resolver"] + 1)
                or (["tests/unit/test_x.py"], None)
            ),
        )
        argv = ["--dry-run", "--focal-range", "A..B"]

    def _runner(_interpreter, args, _xdist, _run_dir, test_dir=None):
        calls["runner"].append(list(args))
        return ["echo"], "pytest"

    monkeypatch.setattr(mod, "select_test_runner", _runner)
    monkeypatch.setattr(mod, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])

    assert mod.main() == 0
    assert calls["resolver"] == 1
    assert any("tests/unit/test_x.py" in args for args in calls["runner"])


@pytest.mark.parametrize("caso", ["diff", "rango"])
def test_160x_a6_empty_resolver_needs_the_mark(
    caso: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: focal resolution is empty. During: it falls back to full discovery for the gate. After: no mark is 77."""
    mod, world_calls = _world_160x(tmp_path, monkeypatch)
    calls = {"resolver": 0}

    def empty(_value):
        calls["resolver"] += 1
        return [], "vacio"

    if caso == "diff":
        monkeypatch.setattr(mod, "resolve_focal_args", empty)
        argv = ["--dry-run", "--select-from-diff"]
    else:
        monkeypatch.setattr(mod, "resolve_focal_args_from_range", empty)
        argv = ["--dry-run", "--focal-range", "A..B"]
    assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
    assert calls["resolver"] == 1
    assert "BLOQUEADO" in capsys.readouterr().out
    assert world_calls == []


def test_160x_a6_shard_inputs_reuse_the_resolution(tmp_path: Path, monkeypatch) -> None:
    """Before: calibration has a focal range. During: the cached tuple feeds shard preparation. After: one resolution carries the file."""
    mod, _world_calls = _world_160x(tmp_path, monkeypatch)
    monkeypatch.setenv("RUN_PYTEST_SAFE_MANAGER", "160x")
    calls = {"resolver": 0, "args": []}
    monkeypatch.setattr(
        mod,
        "resolve_focal_args_from_range",
        lambda _value: (
            calls.__setitem__("resolver", calls["resolver"] + 1)
            or (["tests/unit/test_x.py"], None)
        ),
    )

    def _calibration(args):
        calls["args"].append(mod._prepare_shard_inputs(args)[0])
        return 0

    monkeypatch.setattr(mod, "_run_shards_calibration", _calibration)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_pytest_safe.py", "--shards-calibration", "--focal-range", "A..B"],
    )

    assert mod.main() == 0
    assert calls["resolver"] == 1
    assert "tests/unit/test_x.py" in calls["args"][0]


@pytest.mark.parametrize("caso", ["status", "cleanup", "all_status", "all_cleanup"])
def test_160x_a7_status_and_cleanup_are_free(
    caso: str, tmp_path: Path, monkeypatch
) -> None:
    """Before: status or cleanup is requested. During: ensure focal resolution is never called. After: the free route returns zero."""
    mod, _world_calls = _world_160x(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "_abort_on_mismatch", lambda: None)
    monkeypatch.setattr(
        mod,
        "resolve_effective_focal_args",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("resolver llamado")),
    )
    monkeypatch.setattr(mod, "build_status_payload", lambda: {"ok": True})
    monkeypatch.setattr(mod, "print_status", lambda _payload: None)
    argv = {
        "status": ["--status"],
        "cleanup": ["--cleanup-only"],
        "all_status": ["--level", "all", "--status"],
        "all_cleanup": ["--level", "all", "--cleanup-only"],
    }[caso]
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])

    assert mod.main() == 0


@pytest.mark.parametrize(
    "caso",
    [
        "deselect_con_fichero",
        "ignore",
        "ignore_glob",
        "deselect",
        "junitxml",
        "k_fichero",
        "directorio_y_fichero",
    ],
)
def test_160x_a8_option_values_are_not_files(
    caso: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Before: option values resemble files. During: classify only positional targets. After: one real file passes and the rest block."""
    mod, calls = _world_160x(tmp_path, monkeypatch)
    args_by_case = {
        "deselect_con_fichero": [
            "tests/unit/test_x.py",
            "--deselect=tests/unit/test_y.py",
        ],
        "ignore": ["--ignore=tests/unit/test_x.py"],
        "ignore_glob": ["--ignore-glob=test_*.py"],
        "deselect": ["--deselect=tests/unit/test_x.py"],
        "junitxml": ["--junitxml", "out.py"],
        "k_fichero": ["-k", "test_x.py"],
        "directorio_y_fichero": ["tests/", "tests/unit/test_x.py"],
    }
    argv = ["--level", "integration", "--", *args_by_case[caso]]
    monkeypatch.setattr(sys, "argv", ["run_pytest_safe.py", *argv])
    if caso == "deselect_con_fichero":
        assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == "pasa"
    else:
        assert _160x_main_until_runner(mod, tmp_path, monkeypatch, argv) == 77
        assert "BLOQUEADO" in capsys.readouterr().out
        assert calls == []


def test_160x_d_workflow_carries_the_mark(tmp_path: Path, monkeypatch) -> None:
    """Before: CI launches the runner three times. During: parse the real workflow. After: every runner step inherits a non-empty mark."""
    data = yaml.safe_load(
        (PROJECT_ROOT / ".github" / "workflows" / "quality-gates.yml").read_text(
            encoding="utf-8"
        )
    )
    job = data["jobs"]["quality-gates"]
    steps = [
        step for step in job["steps"] if "run_pytest_safe.py" in step.get("run", "")
    ]

    assert len(steps) == 3
    assert (job.get("env") or {}).get("RUN_PYTEST_SAFE_MANAGER") or ""
