"""Pure contract tests for the parallel rehearsal runner."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import run_pytest_safe as runner

from tests.conftest import REAL_SYSTEM_TEMP


def _args(**overrides):
    values = {
        "level": "all",
        "shards": 1,
        "xdist_workers": None,
        "pytest_args": [],
        "wait_lock": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_rehearsal_rejects_incompatible_flags_before_admission(monkeypatch) -> None:
    """The incompatible path must not inspect or create a lock."""
    monkeypatch.setattr(
        runner,
        "_wait_for_rehearsal_admission",
        lambda _wait: (_ for _ in ()).throw(AssertionError("admission touched")),
    )

    assert runner._run_parallel_rehearsal(_args(xdist_workers="2")) == 2
    assert runner._run_parallel_rehearsal(_args(pytest_args=["tests/unit"])) == 2


def test_rehearsal_requires_all_level() -> None:
    assert runner._run_parallel_rehearsal(_args(level="unit")) == 2


def _patch_rehearsal(
    monkeypatch, tmp_path: Path, during: Callable[[Path], None] = lambda _runtime: None
) -> tuple[Path, list[Path]]:
    """Replace only the pytest child of a rehearsal rooted at ``tmp_path``.

    ``during`` runs where the child would, with the canonical runtime directory.
    After: return that directory, already populated, and the sandbox roots seen.
    """
    runtime = tmp_path / ".agent" / "runtime" / "pytest-safe"
    (runtime / "telemetry" / "sha").mkdir(parents=True)
    for name in ("last-run.json", "run_history.jsonl", "telemetry/sha/t.json"):
        (runtime / name).write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(runner, "RUNTIME_DIR", runtime)
    # A serial session redirects TEMP into its in-repository sandbox.
    monkeypatch.setenv("TEMP", str(REAL_SYSTEM_TEMP))
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner, "PARALLEL_WORKERS", 1)  # the only one that reports
    monkeypatch.setattr(runner, "_wait_for_rehearsal_admission", lambda _wait: None)
    monkeypatch.setattr(runner, "resolve_test_interpreter", lambda: "python-test")
    monkeypatch.setattr(
        runner,
        "_capture_shard_collection",
        lambda *_args, **_kwargs: {
            "head_sha": "abc123",
            "nodeids": ["tests/test_x.py::test_x"],
            "pytest_args": ["-m", "not eval", "tests"],
            "command": ["python-test", "-m", "pytest"],
            "collection_hash": runner.collection_hash(["tests/test_x.py::test_x"]),
        },
    )
    real_select = runner.select_test_runner
    monkeypatch.setattr(
        runner,
        "select_test_runner",
        lambda interpreter, args, flags, run_dir: real_select(
            interpreter, args, flags, run_dir, _probe=True
        ),
    )
    sandbox_roots: list[Path] = []

    def fake_stream(command, *, log_path, env_overrides, terminate_tree):
        assert terminate_tree is True
        assert env_overrides["PYTEST_SAFE_PROCESS_ROLE"] == "controller"
        sandbox_roots.append(Path(env_overrides["PYTEST_SAFE_REHEARSAL_ROOT"]))
        assert sandbox_roots[0].is_dir()
        # pytest empties --basetemp on start: evidence must not live there.
        basetemp = Path(command[-1].removeprefix("--basetemp="))
        assert sandbox_roots[0] in basetemp.parents
        assert basetemp not in log_path.parents
        log_path.write_text("1 passed in 0.1s\n", encoding="utf-8")
        evidence = {
            "runtime_root": str(sandbox_roots[0] / "sandbox" / "test_runtime"),
        }
        attempt = {"nodeid": "tests/test_x.py::test_x", "variables": ["PYTEST_XDIST_"]}
        for role, attempts in (("controller", []), ("worker", [attempt])):
            (log_path.parent / f"state-{role}-1.json").write_text(
                json.dumps(
                    {
                        **evidence,
                        "process_role": role,
                        "worker_id": "gw0" if attempts else "controller",
                        "tests": [{"nodeid": attempt["nodeid"]}] if attempts else [],
                        "xdist_inherit_attempts": attempts,
                        "sys_path_restored": [{"nodeid": "tests/test_x.py::test_x"}]
                        if attempts
                        else [],
                    }
                ),
                encoding="utf-8",
            )
        during(runtime)
        return 0, [], [], False

    monkeypatch.setattr(runner, "stream_pytest", fake_stream)
    monkeypatch.setattr(
        runner,
        "_sanitized_junit_payload",
        lambda *_args, **_kwargs: (
            b"<testsuites />",
            ["tests/test_x.py::test_x"],
            {"tests/test_x.py::test_x": "passed"},
        ),
    )
    monkeypatch.setattr(runner, "classify_interpreter_kind", lambda *_: "venv-local")
    return runtime, sandbox_roots


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_rehearsal_persists_only_private_artifacts(monkeypatch, tmp_path: Path) -> None:
    runtime, sandbox_roots = _patch_rehearsal(monkeypatch, tmp_path)
    before = _tree(runtime)

    assert runner._run_parallel_rehearsal(_args()) == 0

    assert _tree(runtime) == before
    rehearsal_runs = list((runtime.parent / "pytest-rehearsal").iterdir())
    assert len(rehearsal_runs) == 1
    measurement = json.loads(
        (rehearsal_runs[0] / "measurement.json").read_text(encoding="utf-8")
    )
    assert measurement["xdist"] == {
        "requested": True,
        "requested_value": str(runner.PARALLEL_WORKERS),
        "enabled": False,  # one process is not a parallel run
        "workers": runner.PARALLEL_WORKERS,
        "dist": "loadfile",
    }
    assert measurement["nodeids"] == ["tests/test_x.py::test_x"]
    assert measurement["leaks"] == []
    assert measurement["workers_observed"] == {"gw0": 1}
    assert measurement["stamp_tree_dirty"] is None, "without git nobody knows"
    # A cut inheritance is exposed as attributed evidence, not as a leak.
    attempts = json.loads(
        (rehearsal_runs[0] / "intentos-herencia-xdist.json").read_text("utf-8")
    )
    assert attempts == measurement["xdist_inherit_attempts"]
    assert measurement["sys_path_restored_total"] == 1
    assert measurement["sys_path_restored"] == [
        {"report": "state-worker-1.json", "nodeid": "tests/test_x.py::test_x"}
    ]
    assert attempts == [
        {
            "report": "state-worker-1.json",
            "nodeid": "tests/test_x.py::test_x",
            "variables": ["PYTEST_XDIST_"],
        }
    ]
    # The sandbox root is private to the run, outside the repo, and removed.
    assert runner._PROJECT_ROOT not in sandbox_roots[0].parents
    assert not sandbox_roots[0].exists()


@pytest.mark.parametrize(
    ("before", "during", "dirty"),
    [(None, None, False), ("x", None, True), (None, "x", True), ("x", "", True)],
    ids=["clean", "dirty", "touched_meanwhile", "cleaned_meanwhile"],
)
def test_370r_the_measurement_says_if_the_tree_was_the_commit(
    monkeypatch, tmp_path: Path, before: str | None, during: str | None, dirty: bool
) -> None:
    """Before: a real repository, clean or not. During: rehearse, and change it or
    not in the middle. After: only a tree that was clean all the time is clean.
    """
    code = tmp_path / "code.py"

    def write(text: str | None) -> None:
        if text is not None:
            code.write_text(text, encoding="utf-8")

    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path, lambda _r: write(during))
    write("")
    (tmp_path / ".gitignore").write_text(".agent/\n", encoding="utf-8")
    for order in (
        ["init", "-q"],
        ["config", "core.autocrlf", "false"],
        ["add", "-A"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "t",
        ],
    ):
        subprocess.run(["git", *order], cwd=tmp_path, check=True, capture_output=True)
    write(before)
    assert runner._run_parallel_rehearsal(_args()) == 0
    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    measurement = json.loads((run / "measurement.json").read_text("utf-8"))
    assert measurement["stamp_tree_dirty"] is dirty


@pytest.mark.parametrize("present", [False, True], ids=["missing", "present"])
def test_rehearsal_measurement_records_huellas(
    monkeypatch, tmp_path: Path, present: bool
) -> None:
    """m-06: normal rehearsal evidence always carries the source fingerprints."""
    runner_name = "scripts/run_pytest_safe.py"
    if present:
        (tmp_path / "tests").mkdir()
        (tmp_path / "scripts").mkdir()
        (tmp_path / "tests" / "conftest.py").write_bytes(b"conftest")
        (tmp_path / "scripts" / "run_pytest_safe.py").write_bytes(b"runner")
        monkeypatch.setattr(
            runner,
            "_decisive_fingerprint",
            lambda root: hashlib.sha256((root / runner_name).read_bytes()).hexdigest(),
        )
    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path)
    assert runner._run_parallel_rehearsal(_args()) == 0, "m-06 rehearsal succeeds"
    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    measurement = json.loads((run / "measurement.json").read_text("utf-8"))
    assert set(measurement["huellas"]) == set(runner._TREE_FINGERPRINT_KEYS), (
        "m-06 rehearsal fingerprint keys"
    )
    if not present:
        assert measurement["huellas"]["tests/conftest.py"] is None, (
            "m-06 missing conftest fingerprint"
        )
        assert measurement["huellas"]["parallel_contract"] is None, (
            "m-06 missing runner fingerprint"
        )
    else:
        assert (
            measurement["huellas"]["tests/conftest.py"]
            == hashlib.sha256(b"conftest").hexdigest()
        ), "m-06 rehearsal conftest fingerprint"
        assert (
            measurement["huellas"]["parallel_contract"]
            == hashlib.sha256(b"runner").hexdigest()
        ), "m-06 rehearsal runner fingerprint"


def test_rehearsal_abort_measurement_retains_huellas(
    monkeypatch, tmp_path: Path
) -> None:
    """m-06: an aborted rehearsal still records the measured fingerprints."""
    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path)
    monkeypatch.setattr(
        runner,
        "_capture_shard_collection",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("synthetic abort")),
    )
    assert runner._run_parallel_rehearsal(_args()) == 1, "m-06 aborted rehearsal rc"
    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    measurement = json.loads((run / "measurement.json").read_text("utf-8"))
    assert set(measurement["huellas"]) == set(runner._TREE_FINGERPRINT_KEYS), (
        "m-06 aborted fingerprint keys"
    )


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("heartbeat-worker-7.jsonl", "{}"),  # new file
        ("live_state_guard/worker-master-7.json", "{}"),  # new nested file
        ("run_history.jsonl", "{}\n{}\n"),  # append to an existing one
        ("telemetry/sha/t.json", None),  # deletion
    ],
)
def test_rehearsal_fails_on_any_canonical_write(
    name: str, content: str | None, monkeypatch, tmp_path: Path
) -> None:
    """A child that escapes to pytest-safe is caught whatever file it touches."""

    def escape(runtime: Path) -> None:
        target = runtime / name
        if content is None:
            target.unlink()
            return
        target.parent.mkdir(exist_ok=True)
        target.write_text(content, encoding="utf-8")

    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path, escape)

    assert runner._run_parallel_rehearsal(_args()) == 1

    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    assert json.loads((run / "fugas.json").read_text("utf-8")) == [
        {"kind": "canonical_runtime_write", "path": name}
    ]


def test_rehearsal_evidence_is_ignored_by_the_versioned_rule(
    monkeypatch, tmp_path: Path
) -> None:
    """Every file a rehearsal leaves in the repository must be gitignored."""
    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path)
    assert runner._run_parallel_rehearsal(_args()) == 0
    evidence = [
        path.relative_to(tmp_path).as_posix()
        for path in (runtime.parent / "pytest-rehearsal").rglob("*")
        if path.is_file()
    ]
    assert evidence

    result = subprocess.run(
        ["git", "check-ignore", "-v", "--no-index", "--", *evidence],
        cwd=runner._PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    matched = dict(reversed(line.split("\t", 1)) for line in result.stdout.splitlines())
    assert matched.keys() == set(evidence), result.stdout + result.stderr
    # The rule of the repository, not a local info/exclude.
    assert all(
        rule.startswith(".gitignore:") and rule.endswith("/pytest-rehearsal/")
        for rule in matched.values()
    ), matched


def test_state_report_without_xdist_evidence_is_a_leak(tmp_path: Path) -> None:
    """A process that does not say what it cut cannot support the rehearsal."""
    for role, extra in (("controller", {"xdist_inherit_attempts": []}), ("worker", {})):
        (tmp_path / f"state-{role}-1.json").write_text(
            json.dumps({"process_role": role, "tests": [], **extra}), encoding="utf-8"
        )

    assert runner._rehearsal_leaks(tmp_path) == [
        {"report": "state-worker-1.json", "kind": "missing_xdist_evidence"}
    ]


def test_measured_regime_comes_from_the_launched_command() -> None:
    """A command without ``-n`` is serial, whatever the rehearsal asked for."""
    measured = runner._xdist_measurement_from_command

    assert measured(["py", "-m", "pytest", "-n", "2", "--dist=load"]) == {
        "requested": True,
        "requested_value": "2",
        "enabled": True,
        "workers": 2,
        "dist": "load",
    }
    assert measured(["py", "-m", "pytest"])["enabled"] is False


def test_sandbox_outside_the_rehearsal_root_is_reported(tmp_path: Path) -> None:
    """A worker that fell back to the serial sandbox invalidates the evidence."""
    root = tmp_path / "root"
    good = str(root / "sandbox" / "test_runtime")
    serial = str(runner._PROJECT_ROOT / "tests" / "sandbox" / "test_runtime")
    for name, used in (("gw0", good), ("gw1", serial)):
        (tmp_path / f"state-{name}-1.json").write_text(
            json.dumps({"process_role": "worker", "runtime_root": used, "tests": []}),
            encoding="utf-8",
        )
    (tmp_path / "state-gw2-1.json").write_text('{"tests": []}', encoding="utf-8")

    found = runner._rehearsal_sandbox_mismatches(tmp_path, root)

    assert [(item["report"], item["observed"]) for item in found] == [
        ("state-gw1-1.json", serial),
        ("state-gw2-1.json", None),
    ]


def test_rehearsal_reads_the_nodeids_of_a_real_collection(
    monkeypatch, tmp_path: Path
) -> None:
    """The default arguments already carry -q; a second one hides the nodeids."""
    real_capture = runner._capture_shard_collection
    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "_capture_shard_collection", real_capture)
    monkeypatch.setattr(runner, "resolve_test_interpreter", lambda: sys.executable)
    assert "-q" in runner.normalize_pytest_args([], "all")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers = eval: slow\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "def test_a(): pass\n\n\ndef test_b(): pass\n", encoding="utf-8"
    )
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for command in (["init", "-q"], [*identity, "commit", "-qm", "x", "--allow-empty"]):
        subprocess.run(["git", *command], cwd=tmp_path, check=True, capture_output=True)

    assert runner._run_parallel_rehearsal(_args()) == 0

    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    measurement = json.loads((run / "measurement.json").read_text("utf-8"))
    assert measurement["nodeids"] == [
        "tests/test_x.py::test_a",
        "tests/test_x.py::test_b",
    ]


def test_red_tests_are_named_although_the_stream_does_not_list_them(
    monkeypatch, tmp_path: Path
) -> None:
    """An empty failed list next to a red run would read as nothing failed."""
    runtime, _roots = _patch_rehearsal(monkeypatch, tmp_path)
    green_stream = runner.stream_pytest
    monkeypatch.setattr(
        runner,
        "stream_pytest",
        lambda *args, **kwargs: (1, *green_stream(*args, **kwargs)[1:]),
    )
    states = {"t.py::red": "failed", "t.py::broken": "error", "t.py::ok": "passed"}
    monkeypatch.setattr(
        runner, "_sanitized_junit_payload", lambda *_: (None, list(states), states)
    )

    assert runner._run_parallel_rehearsal(_args()) == 1

    (run,) = (runtime.parent / "pytest-rehearsal").iterdir()
    measurement = json.loads((run / "measurement.json").read_text("utf-8"))
    assert measurement["failed_test_ids"] == ["t.py::red"]
    assert measurement["error_test_ids"] == ["t.py::broken"]


def test_every_capture_drops_the_inherited_verbosity() -> None:
    """Shards and calibration share the defect, so they share the only door."""
    tree = ast.parse(Path(runner.__file__).read_text(encoding="utf-8"))
    callers = [
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_capture_shard_collection"
    ]

    assert callers == ["_capture_collection"]


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (["-m", "not eval", "tests", "-q"], ["-m", "not eval", "tests"]),
        (["-qq", "-v", "-vq", "--quiet", "--verbose", "tests"], ["tests"]),
        (["--verbosity", "2", "--verbosity=-1", "tests"], ["tests"]),
        (
            ["-k", "v", "-p", "no:x", "--tb=short"],
            ["-k", "v", "-p", "no:x", "--tb=short"],
        ),
    ],
)
def test_only_verbosity_is_dropped(inherited: list[str], expected: list[str]) -> None:
    assert runner._without_verbosity(inherited) == expected
