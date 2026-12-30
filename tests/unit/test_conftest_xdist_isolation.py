"""Measured controls for conftest isolation under xdist workers."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import run_pytest_safe as runner


ROOT = Path(__file__).resolve().parents[2]
CONFTEST = ROOT / "tests" / "conftest.py"


def _load_conftest():
    for module in sys.modules.values():
        if getattr(module, "__file__", None) == str(CONFTEST):
            return module
    spec = importlib.util.spec_from_file_location(
        "conftest_isolation_under_test", CONFTEST
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


conftest = _load_conftest()


def test_state_report_path_separates_controller_and_workers(tmp_path: Path) -> None:
    base = tmp_path / "state.json"

    controller = conftest._state_report_path(
        base, process_role="controller", worker_id=None, pid=101
    )
    worker = conftest._state_report_path(
        base, process_role="worker", worker_id="gw0", pid=202
    )
    serial = conftest._state_report_path(
        base, process_role="process", worker_id=None, pid=303
    )

    assert controller == str(tmp_path / "state-controller-101.json")
    assert worker == str(tmp_path / "state-gw0-202.json")
    assert serial == str(base)
    assert controller != worker


def test_nested_subprocess_environment_has_no_xdist_markers() -> None:
    environment = {
        "PYTEST_XDIST_WORKER": "gw1",
        "PYTEST_XDIST_WORKER_COUNT": "4",
        "KEEP_ME": "yes",
    }

    scrubbed = conftest._without_pytest_xdist_environment(environment)

    assert scrubbed == {"KEEP_ME": "yes"}
    assert environment["PYTEST_XDIST_WORKER"] == "gw1"


def test_bus_restore_keeps_foreign_concurrent_event(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    before = b'{"event_id":"base"}\n'
    events.write_bytes(before + b'{"event_id":"owned"}\n' + b'{"event_id":"foreign"}\n')

    changed = conftest._restore_motor_bus_if_changed(events, before, {"owned"})

    assert changed is True
    payload = events.read_text(encoding="utf-8")
    assert '"event_id":"owned"' not in payload
    assert '"event_id":"foreign"' in payload


def test_bus_restore_does_not_restore_unattributed_foreign_change(
    tmp_path: Path,
) -> None:
    events = tmp_path / "events.jsonl"
    before = b'{"event_id":"base"}\n'
    events.write_bytes(before + b'{"event_id":"foreign"}\n')

    conftest._restore_motor_bus_if_changed(events, before, {"owned"})

    assert events.read_bytes() == before + b'{"event_id":"foreign"}\n'


def test_git_identity_restore_positive_and_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[tuple[str, str | None]] = []
    state = [
        ("after@example.com", "After"),
        ("after@example.com", "After"),
        ("after@example.com", "After"),
        ("after@example.com", "After"),
    ]

    monkeypatch.setattr(conftest, "_read_motor_git_identity", lambda: state.pop(0))
    monkeypatch.setattr(
        conftest,
        "_write_motor_git_identity_key",
        lambda key, value: writes.append((key, value)),
    )

    assert conftest._restore_motor_git_identity_if_changed(
        ("before@example.com", "Before")
    )
    assert writes == [
        ("user.email", "before@example.com"),
        ("user.name", "Before"),
    ]

    writes.clear()
    monkeypatch.setattr(
        conftest,
        "_read_motor_git_identity",
        lambda: ("before@example.com", "Before"),
    )
    assert not conftest._restore_motor_git_identity_if_changed(
        ("before@example.com", "Before")
    )
    assert writes == []


@pytest.mark.parametrize("parallel", [True, False])
def test_state_report_uses_the_regime_fixed_at_import(
    parallel: bool, tmp_path: Path, monkeypatch
) -> None:
    """The report follows the import-time regime, not the current environment."""
    report = tmp_path / "state.json"
    monkeypatch.setattr(conftest, "_PARALLEL_ISOLATION", parallel)
    monkeypatch.setattr(conftest, "_SHARD_STATE_REPORT", str(report))
    monkeypatch.setattr(conftest, "_SHARD_PROCESS_ROLE", "worker")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    monkeypatch.setattr(conftest, "_SHARD_STATE_RECORDS", [])

    conftest._write_shard_state_report()

    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["worker_id"] == "gw2"
    assert payload["pid"] == os.getpid()
    # The worker variable is set in both cases; only the regime may add fields.
    extended = {
        "process_role",
        "runtime_root",
        "xdist_inherit_attempts",
        "sys_path_restored",
    }
    assert extended & payload.keys() == (extended if parallel else set())
    if parallel:
        assert payload["process_role"] == "worker"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (["git", "config", "--local", "user.email", "x@y"], ("user.email",)),
        (["git", "config", "user.name", "x"], ("user.name",)),
        (["git", "config", "set", "user.name", "x"], ("user.name",)),
        (["git", "config", "--unset", "user.email"], ("user.email",)),
        ("git config user.email x@y", ("user.email",)),
        (["git", "-C", str(ROOT), "config", "user.email", "x"], ("user.email",)),
        (["git", "config", "--local", "user.email"], ()),
        (["git", "config", "--get", "user.email", "x"], ()),
        (["git", "config", "--global", "user.email", "x"], ()),
        (["git", "-c", "user.email=x", "commit", "-m", "config"], ()),
        (["git", "-C", "{tmp}", "config", "user.email", "x"], ()),
    ],
)
def test_git_identity_writes_are_recognized(command, expected, tmp_path: Path) -> None:
    """Writes to the motor count; reads, other files and other repos do not."""
    (tmp_path / ".git").mkdir()
    if isinstance(command, list):
        command = [part.replace("{tmp}", str(tmp_path)) for part in command]

    assert conftest._git_identity_write_keys(command, ROOT) == expected


# ---------------------------------------------------------------------------
# Real child sessions over an isolated copy of the motor. The copy has its own
# bus and its own git identity, so the controls may really mutate them.
# ---------------------------------------------------------------------------

_HELPERS = """
import os, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
MEET = Path(os.environ["CONTROL_MEET"])

def meet(name, other):
    (MEET / name).touch()
    deadline = time.monotonic() + 60
    while not (MEET / other).exists():
        assert time.monotonic() < deadline, "no overlap"
        time.sleep(0.02)

def emit(actor):
    from bus.event_bus import EventBus
    record = EventBus(ROOT / ".agent" / "runtime" / "events").emit(
        "CONTROL", ticket_id="WOT-2026-001a", actor=actor
    )
    assert record is not None

def identity(key, value):
    # git serializes writers with config.lock and does not wait for it.
    for _ in range(100):
        if not subprocess.run(["git", "config", key, value], cwd=ROOT).returncode:
            return
        time.sleep(0.05)
    raise AssertionError("git config never succeeded")
"""


@pytest.fixture
def motor_copy(tmp_path: Path):
    """Return a runner of child sessions over a disposable copy of the motor."""
    motor = tmp_path / "m"
    ignore = shutil.ignore_patterns("__pycache__", "*.jsonl", "*.lock", "worktrees")
    for name in ("bus", "runtime", "scripts"):
        shutil.copytree(ROOT / name, motor / name, ignore=ignore)
    (motor / ".agent").mkdir()
    for path in (ROOT / ".agent").glob("*.py"):
        shutil.copy2(path, motor / ".agent")
    shutil.copytree(ROOT / ".agent" / "config", motor / ".agent" / "config")
    (motor / ".agent" / "runtime" / "events").mkdir(parents=True)
    (motor / "tests").mkdir()
    for name in ("__init__.py", "conftest.py", "heartbeat.py"):
        shutil.copy2(ROOT / "tests" / name, motor / "tests")
    shutil.copy2(ROOT / "pytest.ini", motor)
    (motor / "tests" / "helpers.py").write_text(_HELPERS, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=motor, check=True)
    for key, value in (("user.email", "base@example.invalid"), ("user.name", "Base")):
        subprocess.run(["git", "config", key, value], cwd=motor, check=True)
    (tmp_path / "meet").mkdir()
    external = conftest.REAL_SYSTEM_TEMP / f"orq-ctl-{os.getpid()}-{tmp_path.name}"

    def run(
        files: dict[str, str], *, parallel: bool, **variables: str
    ) -> subprocess.CompletedProcess:
        for name, body in files.items():
            (motor / "tests" / name).write_text(
                "from tests.helpers import *\n" + body, encoding="utf-8"
            )
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("PYTEST_", "AGENT_PROJECT_ROOT"))
        }
        env["PYTHONPATH"] = os.pathsep.join([str(motor), str(motor / ".agent")])
        env.update(variables)
        env["CONTROL_MEET"] = str(tmp_path / "meet")
        flags: list[str] = []
        if parallel:
            external.mkdir()
            env["PYTEST_SAFE_REHEARSAL_ROOT"] = str(external)
            flags = ["-n", "2", "--dist", "loadfile"]
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rfE", *flags, "tests"],
            cwd=motor,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=180,
        )

    run.motor = motor
    run.external = external
    yield run
    if external.exists():
        conftest._rmtree_robust(external)


def _identity(motor: Path) -> list[str]:
    return [
        subprocess.run(
            ["git", "config", "--local", key],
            cwd=motor,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        for key in ("user.email", "user.name")
    ]


def _problems(output: str) -> set[str]:
    """Return the ``FAILED``/``ERROR`` test names of a pytest summary."""
    return {
        line.split("::", 1)[1].split(" ", 1)[0]
        for line in output.splitlines()
        if line.startswith(("FAILED ", "ERROR ")) and "::" in line
    }


def test_concurrent_mutations_are_attributed_to_their_own_test(motor_copy) -> None:
    """Two overlapping writers of the bus and of the identity: each blames itself.

    The innocent test of each worker must not be accused, nested processes must
    not see the worker identity, and the motor must end as it started.
    """
    body = """
def test_bus_{me}():
    meet("b{me}", "b{other}")
    emit("{me}")
    meet("c{me}", "c{other}")

def test_git_{me}():
    meet("g{me}", "g{other}")
    identity("{key}", "leak-{me}")
    meet("h{me}", "h{other}")

def test_innocent_{me}(tmp_path):
    assert os.environ["PYTEST_XDIST_WORKER"]
    assert ROOT not in tmp_path.parents
    code = "import os; print([n for n in os.environ if n.startswith('PYTEST_XDIST_')])"
    child = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert child.stdout.strip() == "[]", child.stdout + child.stderr
    from tests import conftest
    attempt = conftest._PYTEST_XDIST_INHERIT_ATTEMPTS[-1]
    assert attempt["nodeid"].endswith("::test_innocent_{me}")
"""
    result = motor_copy(
        {
            "test_a.py": body.format(me="a", other="b", key="user.email"),
            "test_b.py": body.format(me="b", other="a", key="user.name"),
        },
        parallel=True,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert _problems(output) == {
        "test_bus_a",
        "test_bus_b",
        "test_git_a",
        "test_git_b",
    }, output
    assert "6 passed" in output, output
    assert _identity(motor_copy.motor) == ["base@example.invalid", "Base"]
    events = motor_copy.motor / ".agent" / "runtime" / "events" / "events.jsonl"
    assert not events.exists() or events.read_bytes() == b""


def test_guard_survives_a_test_that_forbids_file_access(motor_copy) -> None:
    """The guard closes after the patches of the test, not under them."""
    body = """
import pytest

@pytest.mark.parametrize("name", ["read_bytes", "write_text", "unlink", "mkdir"])
def test_forbids_{me}(name, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("forbidden by the test")

    monkeypatch.setattr(Path, name, forbidden)
"""
    result = motor_copy(
        {"test_a.py": body.format(me="a"), "test_b.py": body.format(me="b")},
        parallel=True,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "8 passed" in output, output


def test_parallel_run_fails_on_a_mutation_nobody_owned(motor_copy) -> None:
    """A write from a grandchild escapes attribution, never detection."""
    result = motor_copy(
        {
            "test_a.py": """
def test_hidden_writer():
    code = (
        "import subprocess; from tests.helpers import emit; emit('hidden');"
        "subprocess.run(['git', 'config', 'user.name', 'hidden'], check=True)"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)
""",
            "test_b.py": "def test_other():\n    pass\n",
        },
        parallel=True,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "no test can be proven responsible" in output, output
    assert "git identity ['user.name']" in output, output
    assert "event bus, new events" in output, output
    assert _identity(motor_copy.motor) == ["base@example.invalid", "Base"]


def test_serial_run_keeps_the_historical_barriers(motor_copy) -> None:
    """Without rehearsal or xdist both base barriers bite and paths are the old ones."""
    result = motor_copy(
        {
            "test_a.py": """
def test_bus():
    code = "from tests.helpers import emit; emit('hidden')"
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)

def test_paths(tmp_path):
    from tests import conftest, heartbeat
    root = ROOT / "tests" / "sandbox" / "test_runtime"
    assert root == conftest.TEST_RUNTIME_ROOT and root in tmp_path.parents
    assert heartbeat.HEARTBEAT_PATTERN == "heartbeat-{pid}.jsonl"
    assert heartbeat.HEARTBEAT_DIR == ROOT / ".agent" / "runtime" / "pytest-safe"
    assert subprocess.Popen.__name__ == "Popen"

def test_git():
    identity("user.name", "leak")
"""
        },
        parallel=False,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "Test mutated the real motor event bus" in output, output
    assert "::test_bus. Patch agent_controller.event_bus" in output, output
    assert "some test mutated the motor git identity" in output, output
    assert "3 passed, 2 errors" in output, output
    assert _identity(motor_copy.motor) == ["base@example.invalid", "Base"]


def test_leak_detector_ignores_state_that_fixtures_restore(motor_copy) -> None:
    """In a worker only what outlives the teardown of the test is a leak."""
    evidence = motor_copy.motor.parent / "evidence"
    evidence.mkdir()
    result = motor_copy(
        {
            "test_a.py": """
def test_restored(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COVERAGE_FILE", "x")

def test_leaking():
    os.environ["PYTHONPATH_WAS"] = os.environ.pop("PYTHONPATH", "")
""",
            "test_b.py": """
def test_other():
    subprocess.run([sys.executable, "-c", ""], check=True)
""",
        },
        parallel=True,
        PYTEST_SAFE_STATE_REPORT=str(evidence / "state.json"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    reports = [json.loads(p.read_text("utf-8")) for p in evidence.glob("state-*.json")]
    assert [r["process_role"] for r in reports] == ["worker", "worker"]
    records = [test for report in reports for test in report["tests"]]
    assert len(records) == 3
    assert [
        (record["nodeid"], leak["kind"])
        for record in records
        for leak in record["leaks"]
    ] == [("tests/test_a.py::test_leaking", "environment")]
    # The cut inheritance is evidence with its nodeid, and never a leak.
    (attempt,) = runner._rehearsal_evidence(evidence, "xdist_inherit_attempts")
    assert attempt["nodeid"] == "tests/test_b.py::test_other"
    assert "PYTEST_XDIST_WORKER" in attempt["variables"]
    assert attempt["report"].startswith("state-gw")


_POLLUTER = """
def test_starts_clean():
    assert str(ROOT / "leaked") not in sys.path

def test_pollutes():
    sys.path.insert(0, str(ROOT / "leaked"))

def test_same_file_still_sees_it():
    assert str(ROOT / "leaked") in sys.path
"""


@pytest.mark.parametrize("restores", [True, False], ids=["restored", "seeded"])
def test_sys_path_never_crosses_files_or_it_is_a_leak(motor_copy, restores) -> None:
    """Four polluters, two workers: some worker runs two of the files.

    ``seeded`` removes the restoration from the copy: the pollution then does
    reach the next file and has to be a leak, not evidence.
    """
    if not restores:
        conf = motor_copy.motor / "tests" / "conftest.py"
        source = conf.read_text(encoding="utf-8")
        line = "    sys.path[:] = _SESSION_SYS_PATH\n"
        assert source.count(line) == 1
        conf.write_text(source.replace(line, "    pass\n"), encoding="utf-8")
    evidence = motor_copy.motor.parent / "evidence"
    evidence.mkdir()
    result = motor_copy(
        {f"test_{name}.py": _POLLUTER for name in "abcd"},
        parallel=True,
        PYTEST_SAFE_STATE_REPORT=str(evidence / "state.json"),
    )

    output = result.stdout + result.stderr
    kinds = [leak["kind"] for leak in runner._rehearsal_leaks(evidence)]
    restored = runner._rehearsal_evidence(evidence, "sys_path_restored")
    if restores:
        assert result.returncode == 0, output
        assert "sys.path" not in kinds
        # ``leaked`` stays until the end of its file, so two tests see no change.
        assert {r["nodeid"].split("::")[1] for r in restored} == {"test_pollutes"}
        assert len(restored) == 4
    else:
        assert result.returncode == 1, output
        assert "sys.path" in kinds


def test_children_of_a_parallel_run_never_write_the_canonical_runtime(
    motor_copy,
) -> None:
    """A child that lost its heartbeat variables stays out of pytest-safe.

    The serial run of the same files is the positive control: there the same
    child does write in the canonical directory.
    """
    body = """
def test_child_{me}():
    env = {{
        name: value
        for name, value in os.environ.items()
        if name == "PYTEST_SAFE_REHEARSAL_ROOT" or not name.startswith("PYTEST_")
    }}
    code = "import os, tests.conftest; print(os.getpid())"
    child = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert child.returncode == 0, child.stderr
    (MEET / ("child-" + child.stdout.strip())).touch()
"""
    files = {f"test_{me}.py": body.format(me=me) for me in ("a", "b")}
    canonical = motor_copy.motor / ".agent" / "runtime" / "pytest-safe"
    meet = motor_copy.motor.parent / "meet"

    def children() -> set[str]:
        return {p.name.removeprefix("child-") for p in meet.glob("child-*")}

    result = motor_copy(files, parallel=True)
    assert result.returncode == 0, result.stdout + result.stderr
    in_parallel = children()
    assert len(in_parallel) == 2
    private = motor_copy.external / "heartbeats"
    assert {f"heartbeat-{pid}.jsonl" for pid in in_parallel} <= {
        path.name for path in private.iterdir()
    }
    assert [p for p in canonical.rglob("*") if p.is_file()] == []

    result = motor_copy(files, parallel=False)
    assert result.returncode == 0, result.stdout + result.stderr
    in_serial = children() - in_parallel
    assert in_serial
    assert all((canonical / f"heartbeat-{pid}.jsonl").is_file() for pid in in_serial)


@pytest.fixture
def outside():
    """Return a disposable directory outside the repository (serial tmp is not)."""
    path = Path(tempfile.mkdtemp(prefix="orq-ctl-", dir=conftest.REAL_SYSTEM_TEMP))
    yield path
    conftest._rmtree_robust(path)


def _import_conftest(code: str, **variables: str) -> subprocess.CompletedProcess:
    """Import conftest in a fresh process whose variables are set from inside.

    Under xdist the parent's own isolation would strip them from the environment.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PYTEST_")
    }
    # A serial session redirects TEMP into its in-repository sandbox.
    environment["TEMP"] = str(conftest.REAL_SYSTEM_TEMP)
    preamble = f"import os; os.environ.update({variables!r}); "
    return subprocess.run(
        [sys.executable, "-c", preamble + "import tests.conftest as c; " + code],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_worker_probe_without_heartbeat_dir_stays_private(outside: Path) -> None:
    """``PYTEST_XDIST_WORKER`` alone must not resolve the canonical directory."""
    result = _import_conftest(
        "print(c.heartbeat._active_path); print(c._LIVE_STATE_GUARD_OUTPUT_DIR)",
        PYTEST_XDIST_WORKER="gw0",
        PYTEST_SAFE_SYSTEM_TEMP=str(outside),
    )

    assert result.returncode == 0, result.stderr
    written, guard_dir = map(Path, result.stdout.split("\n")[:2])
    base = outside.resolve() / f"orquestador-test-runtime-{conftest._PROJECT_KEY}"
    assert written.parent == base / "heartbeats"
    assert written.is_file()
    assert guard_dir == base / "live-state-guard"


def test_real_system_temp_prefers_the_value_of_the_shard_coordinator(
    outside: Path,
) -> None:
    """A shard child has TEMP redirected; a blank handover keeps using TEMP."""
    private, real = outside / "private", outside / "real"

    def captured(handover: str) -> Path:
        result = _import_conftest(
            "print(c.REAL_SYSTEM_TEMP)",
            TEMP=str(private),
            PYTEST_SAFE_SYSTEM_TEMP=handover,
            PYTEST_XDIST_WORKER="gw0",
        )
        assert result.returncode == 0, result.stderr
        return Path(result.stdout.strip())

    assert captured(str(real)) == real.resolve()
    assert captured("") == private.resolve()


@pytest.mark.parametrize(
    "root",
    ["", "relative/root", str(ROOT / "inside")],
    ids=["empty", "relative", "in_repository"],
)
def test_unusable_rehearsal_root_fails_instead_of_running_serial(root: str) -> None:
    """A blank, relative or in-repository root must abort, not fall back."""
    result = _import_conftest("pass", PYTEST_SAFE_REHEARSAL_ROOT=root)

    assert result.returncode != 0
    assert "RuntimeError: " in result.stderr, result.stderr


def test_m09_collect_ids_are_path_independent_in_a_clean_subprocess(
    outside: Path,
) -> None:
    """m-09: fixed ids collect without leaking the clone or heartbeat writes."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }
    environment["TEMP"] = str(conftest.REAL_SYSTEM_TEMP)
    environment["PYTEST_SAFE_REHEARSAL_ROOT"] = str(outside)
    canonical_heartbeats = ROOT / ".agent" / "runtime" / "pytest-safe"
    before_heartbeats = (
        {
            path.name: path.stat().st_mtime_ns
            for path in canonical_heartbeats.glob("heartbeat-*.jsonl")
        }
        if canonical_heartbeats.exists()
        else {}
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            str(Path(__file__)),
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, "m-09 clean collection rc: " + result.stderr
    output = result.stdout + result.stderr
    outside_heartbeats = list((outside / "heartbeats").glob("heartbeat-*.jsonl"))
    assert outside_heartbeats, "m-09 rehearsal root receives a heartbeat"
    after_heartbeats = {
        path.name: (canonical_heartbeats / path.name).stat().st_mtime_ns
        for path in outside_heartbeats
        if (canonical_heartbeats / path.name).exists()
    }
    assert set(after_heartbeats) <= set(before_heartbeats), (
        "m-09 the child heartbeat is not written in pytest-safe"
    )
    assert all(
        before_heartbeats[name] == mtime for name, mtime in after_heartbeats.items()
    ), "m-09 the child heartbeat kept its canonical mtime"
    expected = (
        "test_unusable_rehearsal_root_fails_instead_of_running_serial[empty]",
        "test_unusable_rehearsal_root_fails_instead_of_running_serial[relative]",
        "test_unusable_rehearsal_root_fails_instead_of_running_serial[in_repository]",
    )
    nodeid_lines = [line for line in output.splitlines() if "::" in line]
    for nodeid in expected:
        assert any(nodeid in line for line in nodeid_lines), (
            "m-09 fixed id missing: " + output
        )
    for form in (
        str(ROOT),
        str(ROOT).replace("\\", "/"),
        str(ROOT).replace("\\", "\\\\"),
    ):
        assert all(form not in line for line in nodeid_lines), (
            "m-09 clone path leaked: " + form
        )


def test_run_guard_token_is_shared_within_a_run_and_never_reused(
    outside: Path,
) -> None:
    """Workers of one run agree on the token; an undeclared run gets a new one."""

    def token(**extra: str) -> str:
        result = _import_conftest(
            "print(c._RUN_GUARD_TOKEN)",
            PYTEST_XDIST_WORKER="gw0",
            PYTEST_SAFE_SYSTEM_TEMP=str(outside),
            **extra,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    assert token(PYTEST_XDIST_TESTRUNUID="r1") == token(PYTEST_XDIST_TESTRUNUID="r1")
    assert token(PYTEST_XDIST_TESTRUNUID="r1") != token(PYTEST_XDIST_TESTRUNUID="r2")
    assert token() != token()


# WOT-2026-069y: one process of a parallel run, driven through the real session
# fixture. The bus and the identity are private, so no repository is needed.
_FINISHING_PROCESS = """
import inspect, time
from pathlib import Path

root, me, other, role = Path({root!r}), {me!r}, {other!r}, {role!r}
c._MOTOR_EVENTS_FILE = root / "events.jsonl"
c._read_motor_git_identity = lambda: ("base@example.invalid", "Base")
look, check = c._live_run_guard_siblings, c._enforce_parallel_run_isolation

def wait(ready, seconds):
    limit = time.monotonic() + seconds
    while not ready() and time.monotonic() < limit:
        time.sleep(0.01)
    return ready()

def slow_look(kind):
    (root / ("looks-" + me)).touch()
    if role == "dies":
        os._exit(9)
    # The race: nobody looks until both have withdrawn. If the other one cannot
    # withdraw meanwhile, the wait runs out; that never turns the test red.
    wait(lambda: not any(c._RUN_GUARD_ROOT.glob("session-*.marker")), 3)
    return look(kind)

def counted_check(baseline):
    (root / ("checks-" + me)).touch()
    if role == "alone":
        # Room for the late process to open the run in the middle of this check.
        wait(lambda: any(c._RUN_GUARD_ROOT.glob("session-*.marker")), 1)
        wait((root / ("ready-" + other)).exists, 1)
    check(baseline)

if role == "late":
    assert wait((root / ("checks-" + other)).exists, 60)
guard = inspect.unwrap(c._isolate_motor_git_identity_session)()
next(guard)
c._live_run_guard_siblings = slow_look
c._enforce_parallel_run_isolation = counted_check
if me == "a":
    c._MOTOR_EVENTS_FILE.write_bytes(b'{{"event_id":"leak"}}\\n')
(root / ("ready-" + me)).touch()
if role in ("races", "dies", "follows"):
    assert wait((root / ("ready-" + other)).exists, 60)
if role == "follows":
    assert wait((root / ("looks-" + other)).exists, 60)
if role == "late":
    assert wait(lambda: not c._MOTOR_EVENTS_FILE.exists(), 60)
next(guard, None)
"""


@pytest.mark.parametrize(
    ("roles", "exits", "checks"),
    [
        (("races", "races"), [0, 1], 1),
        (("dies", "follows"), [1, 9], 1),
        (("alone", "late"), [0, 1], 2),
    ],
    ids=["both_finish_together", "the_first_dies_inside", "one_starts_during_check"],
)
def test_processes_of_a_parallel_run_never_check_at_the_same_time(
    roles: tuple[str, str], exits: list[int], checks: int, outside: Path
) -> None:
    """The leak is reported once and removed, whatever the other process does."""

    def finish(index: int) -> subprocess.CompletedProcess:
        code = _FINISHING_PROCESS.format(
            root=str(outside), me="ab"[index], other="ba"[index], role=roles[index]
        )
        return _import_conftest(
            "\n" + code,
            PYTEST_XDIST_WORKER=f"gw{index}",
            PYTEST_XDIST_TESTRUNUID="race",
            PYTEST_SAFE_REHEARSAL_ROOT=str(outside / "run"),
        )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(finish, range(2)))

    errors = "".join(result.stderr for result in results)
    assert len(list(outside.glob("checks-*"))) == checks, errors
    assert sorted(result.returncode for result in results) == exits, errors
    assert errors.count("event bus, new events ['leak']") == 1, errors
    assert not (outside / "events.jsonl").exists()


@pytest.fixture
def worker_teardown(monkeypatch, tmp_path):
    """Drive the real teardown hook as a worker of a parallel run would.

    Before: the module keeps its own state. During: give it a private one.
    After: ``run(node, next_node, body, fixtures)`` returns the record it filed.
    """
    start = os.getcwd()
    monkeypatch.setattr(conftest, "_SHARD_STATE_REPORT", str(tmp_path / "state.json"))
    monkeypatch.setattr(conftest, "_PARALLEL_RUN_MEMBER", True)
    monkeypatch.setattr(conftest, "_SESSION_CWD", start, raising=False)
    for name in ("_SHARD_STATE_RECORDS", "_SYS_PATH_RESTORED"):
        monkeypatch.setattr(conftest, name, [])
    monkeypatch.setattr(conftest, "_SHARD_STATE_BASELINES", {})
    monkeypatch.setattr(sys, "path", list(sys.path))

    def run(node, next_node, body=lambda: None, fixtures=lambda: None):
        item = SimpleNamespace(nodeid=node)
        following = SimpleNamespace(nodeid=next_node) if next_node else None
        conftest._SHARD_STATE_BASELINES[node] = conftest._shard_state_snapshot()
        body()
        records = conftest._SHARD_STATE_RECORDS
        hook = conftest.pytest_runtest_teardown(item, following)
        next(hook)
        fixtures()
        next(hook, None)
        return records

    yield run
    os.chdir(start)


def test_370s_a_fixture_that_moves_the_directory_is_caught_when_the_file_ends(
    worker_teardown, tmp_path
) -> None:
    """Before: a module fixture changes directory in its own teardown, after both
    photos of the test were equal. During: end a test inside the file, then the last.
    After: only the last one is a leak, and the next file starts where it should.
    """
    start = os.getcwd()
    [inside] = worker_teardown(
        "a.py::one", "a.py::two", fixtures=lambda: os.chdir(tmp_path)
    )
    assert inside["leaks"] == [], "inside its own file it may depend on that"
    assert Path.cwd() == tmp_path
    records = worker_teardown("a.py::two", "b.py::one")
    [leak] = records[-1]["leaks"]
    assert leak == {"kind": "cwd_at_file_end", "before": start, "after": str(tmp_path)}
    assert os.getcwd() == start


def test_370s_a_test_cannot_take_its_own_record_away(
    worker_teardown, monkeypatch
) -> None:
    """Before: a test replaces the list of records, as one of this file does.
    During: its fixtures give the list back. After: its record is in the real one.
    """
    real = conftest._SHARD_STATE_RECORDS
    worker_teardown(
        "a.py::one",
        "a.py::two",
        body=lambda: monkeypatch.setattr(conftest, "_SHARD_STATE_RECORDS", []),
        fixtures=lambda: monkeypatch.setattr(conftest, "_SHARD_STATE_RECORDS", real),
    )
    assert [record["nodeid"] for record in real] == ["a.py::one"]


@pytest.mark.parametrize(
    ("change", "seen"),
    [
        (lambda _p: sys.path.append("added"), True),
        (lambda _p: sys.path.insert(1, sys.path.pop()), True),
        (lambda _p: sys.path.__setitem__(-1, sys.path[-1] + os.sep), False),
        (lambda p: (sys.path.append(""), os.chdir(p)), False),
    ],
    ids=["added", "reordered", "same_folder", "empty_and_moved"],
)
def test_370s_the_cheap_photo_sees_what_the_dear_one_saw(
    worker_teardown, tmp_path, change, seen
) -> None:
    """Before: ``sys.path`` is copied as it is. During: change it, or only how one
    entry is written. After: a real difference is evidence and a spelling is not.
    """
    start = os.getcwd()
    worker_teardown(
        "a.py::one", "a.py::two", lambda: change(tmp_path), lambda: os.chdir(start)
    )
    assert bool(conftest._SYS_PATH_RESTORED) is seen
    photo = {"cwd": str(tmp_path), "sys_path": ["own"]}
    assert conftest._resolved_sys_path(photo) == [str(tmp_path / "own")]


def test_370s_the_photo_is_taken_once_before_and_once_after(
    worker_teardown, monkeypatch
) -> None:
    """Before: the baseline of the test exists. During: count the photos of its
    teardown. After: one; the second one would only be thrown away.
    """
    photos = []
    real = conftest._shard_state_snapshot
    monkeypatch.setattr(
        conftest, "_shard_state_snapshot", lambda: photos.append(1) or real()
    )
    worker_teardown("a.py::one", "a.py::two")
    assert len(photos) == 2, "one for the baseline that the driver takes, one more"


def test_370s_another_spelling_of_the_directory_is_not_a_leak(worker_teardown) -> None:
    """Before: the session starts in one spelling of its directory.
    During: a fixture changes only that spelling before the file ends. After: the
    record is clean and the process returns to the session spelling.
    """
    start = os.getcwd()
    records = worker_teardown(
        "a.py::one",
        "b.py::one",
        fixtures=lambda: (
            os.chdir(start.swapcase()) if os.name == "nt" else os.chdir(start)
        ),
    )
    assert records[0]["leaks"] == [], "two spellings of one folder"
    assert os.getcwd() == start, "the next file starts where the session did"


def test_370s_a_serial_run_saves_what_it_always_saved(
    worker_teardown, monkeypatch, tmp_path
) -> None:
    """Before: a serial test adds relative and absolute-looking path entries.
    During: run the real teardown hook in serial mode. After: both saved photos
    contain the resolved paths that serial runs have always recorded.
    """
    sys.path.append("own")
    sys.path.append(os.getcwd() + os.sep + "tests" + os.sep + "..")
    # Mandatory scope: restore parallel mode before this test returns.
    with monkeypatch.context() as serial:
        serial.setattr(conftest, "_PARALLEL_RUN_MEMBER", False)
        worker_teardown("a.py::one", "a.py::two")

    payload = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(payload["tests"]) == 1
    expected = [str(Path(value).resolve()) for value in sys.path if value]
    for name in ("baseline", "observed"):
        assert payload["tests"][0][name]["sys_path"] == expected, (
            "a serial run saves resolved paths"
        )
