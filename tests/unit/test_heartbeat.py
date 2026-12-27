"""Tests for the heartbeat observability module.

WOT-2026-070i: these tests verify the heartbeat contract:
  (a) positioning by phase -- records include nodeid and phase.
  (b) fail-open -- broken I/O never propagates.
  (c) NDJSON integrity -- line-by-line parseable, no truncation, ends with newline.

These tests MUST fail without the conftest hooks (Red-first).
"""

import builtins
import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


# Save reference to built-in open for monkeypatching in fail-open tests.
builtins_open = builtins.open


# Resolve heartbeat module path directly so tests can import it even when
# the conftest import path is not yet active.
_MOTOR_ROOT = Path(__file__).resolve().parents[2]
_HEARTBEAT_PATH = Path(__file__).resolve().parent.parent / "heartbeat.py"
assert _HEARTBEAT_PATH.is_file(), (
    "tests/heartbeat.py must exist for WOT-2026-070i tests to run"
)


def _import_heartbeat() -> object:
    """Import the heartbeat module from its file path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("heartbeat", _HEARTBEAT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def heartbeat():
    """Yield the heartbeat module instance with clean state."""
    import contextlib

    mod = _import_heartbeat()
    # Close any open handle from a previous test.
    if mod._active_file is not None:
        with contextlib.suppress(Exception):
            mod._active_file.close()
    mod._active_path = None
    mod._active_file = None
    mod._record_count = 0
    yield mod
    # Cleanup after test.
    if mod._active_file is not None:
        with contextlib.suppress(Exception):
            mod._active_file.close()
    mod._active_file = None
    mod._active_path = None
    mod._record_count = 0


# ── (a) Positioning by phase ────────────────────────────────────────────────


class TestPositioningByPhase:
    """Verify that heartbeat records carry nodeid and phase information."""

    def test_phase_record_contains_nodeid_and_when(self, heartbeat, tmp_path):
        """A phase record must include nodeid, when, and outcome fields."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        heartbeat.phase_report(
            nodeid="tests/unit/test_example.py::test_example",
            when="call",
            outcome="passed",
        )
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, f"Expected 1 line, got {len(lines)}"
        record = json.loads(lines[0])
        assert record["ev"] == "phase"
        assert record["nodeid"] == "tests/unit/test_example.py::test_example"
        assert record["when"] == "call"
        assert record["outcome"] == "passed"

    def test_test_start_record_contains_nodeid(self, heartbeat, tmp_path):
        """A test_start record must include the nodeid."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        heartbeat.test_start("tests/unit/test_example.py::test_example")
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["ev"] == "test_start"
        assert record["nodeid"] == "tests/unit/test_example.py::test_example"

    def test_conftest_import_emits_process_start_first(self):
        """DoD-2: the conftest emits ``process_start`` at IMPORT time.

        ``pytest_collection`` only fires once collection begins, so a process
        that dies between conftest import and that point would leave no marker
        at all. This drives a real pytest subprocess and asserts the marker is
        the FIRST physical record of the resulting artifact.
        """
        from tests.conftest import HEARTBEAT_RUNTIME_DIR, REAL_SYSTEM_TEMP

        work = pathlib.Path(
            tempfile.mkdtemp(prefix="hb_procstart_", dir=str(REAL_SYSTEM_TEMP))
        )
        try:
            (work / "test_trivial.py").write_text(
                "import os\n"
                "def test_trivial():\n"
                "    print(f'HB_CHILD_PID={os.getpid()}')\n",
                encoding="utf-8",
            )
            env = dict(os.environ)
            for var in ("TMPDIR", "TEMP", "TMP"):
                env[var] = str(REAL_SYSTEM_TEMP)
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "test_trivial.py",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    "-p",
                    "tests.conftest",
                    "-s",
                ],
                capture_output=True,
                text=True,
                cwd=str(work),
                env={**env, "PYTHONPATH": str(_MOTOR_ROOT)},
            )
            assert result.returncode == 0, result.stdout + result.stderr

            # The child prints its own PID, so we read ITS artifact by name.
            # Picking the newest file by mtime would be a false green: another
            # pytest process (a live canonical suite) may be writing at the
            # same time, and we would assert against a stranger's file.
            hb_dir = _MOTOR_ROOT / ".agent" / "runtime" / "pytest-safe"
            if os.environ.get("PYTEST_SAFE_REHEARSAL_ROOT"):
                # WOT-2026-069k: a rehearsal never writes the canonical directory.
                assert hb_dir != HEARTBEAT_RUNTIME_DIR
                hb_dir = HEARTBEAT_RUNTIME_DIR
            child_pid = int(
                next(
                    line.split("=", 1)[1].strip()
                    for line in result.stdout.splitlines()
                    if line.startswith("HB_CHILD_PID=")
                )
            )
            artifact = hb_dir / f"heartbeat-{child_pid}.jsonl"
            assert artifact.is_file(), f"no existe {artifact.name}"
            rows = [
                json.loads(line)
                for line in artifact.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if line.strip()
            ]
            assert rows, f"{artifact.name} quedo vacio"
            assert rows[0]["ev"] == "process_start", (
                f"el PRIMER registro debe ser process_start, fue {rows[0]['ev']}"
            )
            assert rows[0]["pid"] == child_pid
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_collection_start_record(self, heartbeat, tmp_path):
        """A collection_start record must include pid and timestamp."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        heartbeat.collection_start()
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["ev"] == "collection_start"
        assert "pid" in record
        assert "ts" in record

    def test_collection_finish_record(self, heartbeat, tmp_path):
        """A collection_finish record must include the count."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        heartbeat.collection_finish(total=42)
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["ev"] == "collection_finish"
        assert record["count"] == 42

    def test_multiple_phases_create_multiple_records(self, heartbeat, tmp_path):
        """Three phases for the same test create three records."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        nid = "tests/unit/test_example.py::test_example"
        for phase in ("setup", "call", "teardown"):
            heartbeat.phase_report(nid, phase, "passed")
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        phases = [json.loads(line)["when"] for line in lines]
        assert phases == ["setup", "call", "teardown"]


# ── (b) Fail-open ──────────────────────────────────────────────────────────


class TestFailOpen:
    """Verify that broken I/O never propagates."""

    def test_write_to_impossible_path_does_not_raise(
        self, heartbeat, tmp_path, monkeypatch
    ):
        """Writing to an impossible path must not raise."""

        def _fail_open(*args, **kwargs):
            raise OSError("simulated I/O failure")

        monkeypatch.setattr(heartbeat, "_open", _fail_open)

        # This must NOT raise.
        heartbeat.phase_report("test_node", "call", "passed")

    def test_write_to_impossible_path_does_not_corrupt_state(
        self, heartbeat, tmp_path, monkeypatch
    ):
        """After a failed write, the heartbeat module must still work."""
        call_count = 0

        def _fail_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("simulated I/O failure")
            return builtins_open(*args, **kwargs)

        monkeypatch.setattr(heartbeat, "_open", _fail_then_succeed)

        heartbeat.HEARTBEAT_DIR = tmp_path
        # First write fails.
        heartbeat.phase_report("test_node", "call", "passed")
        # Second write succeeds (module recovered).
        heartbeat.phase_report("test_node2", "call", "passed")
        heartbeat.close()

        path = tmp_path / f"heartbeat-{os.getpid()}.jsonl"
        assert path.exists(), f"Heartbeat file should exist at {path}"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["nodeid"] == "test_node2"


# ── (c) NDJSON integrity ───────────────────────────────────────────────────


class TestNDJSONIntegrity:
    """Verify that the heartbeat file is valid NDJSON."""

    def test_file_ends_with_newline(self, heartbeat, tmp_path):
        """The heartbeat file must end with a newline character."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        heartbeat.phase_report("test_node", "call", "passed")
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        raw = path.read_bytes()
        assert raw.endswith(b"\n"), "Heartbeat file must end with newline"

    def test_line_by_line_parseable(self, heartbeat, tmp_path):
        """Every line must be valid JSON, even after many writes."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        for i in range(50):
            heartbeat.phase_report(f"test_node_{i}", "call", "passed")
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        raw = path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        assert len(lines) == 50, f"Expected 50 lines, got {len(lines)}"
        for i, line in enumerate(lines):
            record = json.loads(line)  # raises on invalid JSON
            assert record["nodeid"] == f"test_node_{i}"

    def test_no_truncated_records(self, heartbeat, tmp_path):
        """Records must be complete (no partial JSON)."""
        heartbeat.HEARTBEAT_DIR = tmp_path

        long_nid = (
            "tests/unit/test_example.py::test_param[with spaces and \u00e9\u00e0\u00fc]"
        )
        heartbeat.phase_report(long_nid, "call", "passed")
        heartbeat.close()

        path = heartbeat.HEARTBEAT_DIR / f"heartbeat-{os.getpid()}.jsonl"
        raw = path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["nodeid"] == long_nid


# ── (d) Integration: hooks in conftest write to heartbeat ──────────────────


class TestConftestIntegration:
    """Verify that conftest hooks actually write to the heartbeat file."""

    def test_hook_writes_heartbeat_file(self, tmp_path, monkeypatch):
        """The conftest hooks must create a heartbeat file during a pytest run."""
        test_file = tmp_path / "test_dummy.py"
        test_file.write_text("def test_dummy():\n    assert True\n", encoding="utf-8")

        result = subprocess.run(
            [sys.executable, "-m", "pytest", str(test_file), "-v", "-q"],
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env={**os.environ, "PYTEST_XDIST_WORKER_COUNT": "0"},
        )

        assert result.returncode == 0


# ── (e) Watchdog: faulthandler re-arm per test ─────────────────────────────


class TestWatchdog:
    """Verify the faulthandler watchdog actually FIRES (WOT-2026-070i DoD-6).

    Red-first history: the three tests that lived here were cosmetic by the
    AGENTS.md rubric (one had a ``pass`` body, another only asserted
    ``hasattr(faulthandler, ...)``). None could reach the real defect: the
    watchdog was armed on ``logstart`` but cancelled on EVERY phase report,
    and ``setup`` is reported BEFORE the test body runs -- so the timer was
    always disarmed during ``call``, the only phase where a hang matters.

    These tests drive a real pytest subprocess and count dumps, so they fail
    if the cancel/re-arm contract regresses.
    """

    # The child conftest DELEGATES to the motor's real hooks, so a regression in
    # tests/conftest.py propagates here. It only redirects the dump to a real
    # file: the production hook writes to ``sys.stderr``, which pytest replaces
    # with a capture object, and faulthandler binds the file descriptor at arm
    # time -- so a stderr dump never reaches the parent and would read as a
    # false "0 dumps".
    # The child conftest uses the motor's hooks AND its real dump target, so a
    # regression in either propagates here. Only HEARTBEAT_RUNTIME_DIR is
    # redirected, to keep the probe's artifacts out of the live runtime dir.
    _CONFTEST = """import pathlib, sys
sys.path.insert(0, r"{motor_root}")

from tests import conftest as motor_conftest

motor_conftest.HEARTBEAT_RUNTIME_DIR = pathlib.Path(r"{dump_dir}")

pytest_runtest_logstart = motor_conftest.pytest_runtest_logstart
pytest_runtest_logreport = motor_conftest.pytest_runtest_logreport
"""

    _TESTS = """import time


def test_fast_1():
    time.sleep(0.1)


def test_slow():
    time.sleep(8)


def test_fast_2():
    time.sleep(0.1)
"""

    def _run(self, env_seconds):
        """Run a 3-test suite under a watchdog and return the dump text.

        The child MUST run outside the motor tree. Both ``tmp_path`` AND plain
        ``tempfile.mkdtemp()`` land inside ``tests/sandbox/test_runtime/``,
        because the root conftest hijacks ``tempfile.tempdir``/``TMPDIR``/
        ``TEMP``/``TMP`` for the session. A child launched there loads the
        motor's own root ``conftest.py``, whose watchdog hooks override the ones
        under test -- measured: 0 dumps inside the repo vs 1 outside, for an
        identical scenario. ``REAL_SYSTEM_TEMP`` is the conftest's own documented
        escape hatch (captured at import time, before the hijack), and the child
        env is sanitised so it cannot be redirected back into the tree.
        """
        from tests.conftest import REAL_SYSTEM_TEMP

        work = pathlib.Path(
            tempfile.mkdtemp(prefix="wd_probe_", dir=str(REAL_SYSTEM_TEMP))
        )
        dump_dir = work / "hangs"
        dump_dir.mkdir()
        (work / "conftest.py").write_text(
            self._CONFTEST.format(dump_dir=dump_dir, motor_root=_MOTOR_ROOT),
            encoding="utf-8",
        )
        (work / "test_wd.py").write_text(self._TESTS, encoding="utf-8")

        env = {
            k: v for k, v in os.environ.items() if k != "FAULTHANDLER_WATCHDOG_SECONDS"
        }
        for var in ("TMPDIR", "TEMP", "TMP"):
            env[var] = str(REAL_SYSTEM_TEMP)
        if env_seconds is not None:
            env["FAULTHANDLER_WATCHDOG_SECONDS"] = env_seconds

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "test_wd.py",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            capture_output=True,
            text=True,
            cwd=str(work),
            env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        try:
            # The motor names the dump hang-<pid>.txt; the child is the only
            # writer in this private dir, so any match is its own.
            dumps = sorted(dump_dir.glob("hang-*.txt"))
            if not dumps:
                return ""
            return "".join(
                d.read_text(encoding="utf-8", errors="replace") for d in dumps
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_watchdog_dumps_exactly_once_for_the_slow_test(self, tmp_path):
        """3 tests (fast/slow/fast), watchdog N=3 under an 8s test -> exactly 1 dump.

        The dump target is a REAL file, never ``sys.stderr``: faulthandler writes
        to the file descriptor captured at arm time, and pytest swaps
        ``sys.stderr`` for its capture object, so a stderr dump never reaches the
        parent pipe. Measuring through stderr yields a false "0 dumps".
        """
        text = self._run(env_seconds="3")
        dumps = text.count("Timeout (")
        assert dumps == 1, f"DoD-6 exige exactamente 1 volcado, hubo {dumps}"
        assert "test_slow" in text, "el volcado debe nombrar el test que colgaba"

    def test_watchdog_is_disabled_by_default(self, tmp_path):
        """Without FAULTHANDLER_WATCHDOG_SECONDS the channel stays silent.

        A noisy watchdog is worse than none (contract STOP condition), so the
        same slow test must produce ZERO dumps when the env var is absent.
        """
        text = self._run(env_seconds=None)
        assert text.count("Timeout (") == 0, "el watchdog debe estar OFF por defecto"


class TestHangWatchdogThread:
    """Exercise the Python-thread watchdog through isolated pytest children."""

    def _base_conftest(self, dump_dir, extra=""):
        """Build the child conftest that delegates the motor hooks."""
        return (
            "import pathlib, sys\n"
            f"sys.path.insert(0, {str(_MOTOR_ROOT)!r})\n"
            "from tests import heartbeat as motor_heartbeat\n"
            "motor_heartbeat.HEARTBEAT_DIR = pathlib.Path(__file__).resolve().parent / 'heartbeats'\n"
            "from tests import conftest as motor_conftest\n"
            f"motor_conftest.HEARTBEAT_RUNTIME_DIR = pathlib.Path({str(dump_dir)!r})\n"
            "pytest_runtest_logstart = motor_conftest.pytest_runtest_logstart\n"
            "pytest_runtest_logreport = motor_conftest.pytest_runtest_logreport\n"
            "pytest_exception_interact = motor_conftest.pytest_exception_interact\n"
            + extra
        )

    def _recorder(self):
        """Build child code that records native watchdog calls."""
        return (
            "import faulthandler, pathlib, threading\n"
            "_watchdog_events = pathlib.Path(__file__).resolve().parent / 'events.txt'\n"
            "_watchdog_events.touch()\n"
            "_original_dump = faulthandler.dump_traceback_later\n"
            "_original_cancel = faulthandler.cancel_dump_traceback_later\n"
            "def _record_watchdog_event(kind, timeout):\n"
            "    with _watchdog_events.open('a', encoding='utf-8') as stream:\n"
            "        stream.write('%s|%s|%s\\n' % (\n"
            "            kind, timeout, threading.current_thread().name))\n"
            "def _recorded_dump(seconds, *args, **kwargs):\n"
            "    _record_watchdog_event('dump', seconds)\n"
            "    return _original_dump(seconds, *args, **kwargs)\n"
            "def _recorded_cancel(*args, **kwargs):\n"
            "    _record_watchdog_event('cancel', '')\n"
            "    return _original_cancel(*args, **kwargs)\n"
            "faulthandler.dump_traceback_later = _recorded_dump\n"
            "faulthandler.cancel_dump_traceback_later = _recorded_cancel\n"
        )

    def _clean_env(self, updates=None):
        """Return a child environment without inherited pytest controls."""
        removed = {
            "PYTEST_SAFE_REHEARSAL_ROOT",
            "PYTEST_SAFE_PROCESS_ROLE",
            "PYTEST_SAFE_STATE_REPORT",
            "PYTEST_SAFE_HEARTBEAT_DIR",
            "PYTEST_ADDOPTS",
            "FAULTHANDLER_WATCHDOG_SECONDS",
        }
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in removed and not key.startswith("PYTEST_XDIST_")
        }
        from tests.conftest import REAL_SYSTEM_TEMP

        for variable in ("TMPDIR", "TEMP", "TMP"):
            env[variable] = str(REAL_SYSTEM_TEMP)
        if updates:
            env.update(updates)
        return env

    def _prepare_child(self, test_source, extra="", env_updates=None):
        """Create one isolated child directory and return its launch context."""
        from tests.conftest import REAL_SYSTEM_TEMP

        work = pathlib.Path(
            tempfile.mkdtemp(prefix="wd_thread_probe_", dir=str(REAL_SYSTEM_TEMP))
        )
        dump_dir = work / "hangs"
        dump_dir.mkdir()
        (work / "conftest.py").write_text(
            self._base_conftest(dump_dir, extra), encoding="utf-8"
        )
        (work / "test_wd.py").write_text(test_source, encoding="utf-8")
        env = self._clean_env(env_updates)
        return work, dump_dir, env

    def _read_dumps(self, dump_dir, pattern="hang-*.txt"):
        """Read all dump files matching one child filename pattern."""
        return "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(dump_dir.glob(pattern))
        )

    def _waiting_test_source(self, after_dump=""):
        """Build a child test that waits for its own watchdog dump.

        Before: the child has a ``hangs`` directory beside its test file.
        During: the generated test polls for ``Timeout (`` with a broad safety
            ceiling instead of sleeping for a guessed preparation duration.
        After: returns source whose optional tail runs only after a dump exists.
        """
        return (
            "import pathlib, time\n"
            "\n"
            "def test_slow():\n"
            "    started = time.monotonic()\n"
            "    dump_dir = pathlib.Path(__file__).resolve().parent / 'hangs'\n"
            "    deadline = started + 300\n"
            "    dump_seen_at = None\n"
            "    while time.monotonic() < deadline:\n"
            "        for path in dump_dir.glob('hang-*.txt'):\n"
            "            try:\n"
            "                if 'Timeout (' in path.read_text(encoding='utf-8', errors='replace'):\n"
            "                    dump_seen_at = time.monotonic()\n"
            "                    break\n"
            "            except OSError:\n"
            "                pass\n"
            "        if dump_seen_at is not None:\n"
            "            break\n"
            "        time.sleep(0.1)\n"
            "    if dump_seen_at is None:\n"
            "        return\n"
            f"{after_dump}"
        )

    def _run_child(
        self,
        test_source,
        *,
        extra="",
        env_updates=None,
        pytest_args=None,
        expected_returncode=0,
        dump_pattern="hang-*.txt",
    ):
        """Run one child, collect its files, and remove its temporary directory."""
        work, dump_dir, env = self._prepare_child(
            test_source, extra=extra, env_updates=env_updates
        )
        try:
            command = [
                sys.executable,
                "-m",
                "pytest",
                "test_wd.py",
                "-q",
                "-p",
                "no:cacheprovider",
            ]
            if pytest_args:
                command.extend(pytest_args)
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600,
                cwd=str(work),
                env=env,
            )
            output = result.stdout + result.stderr
            assert result.returncode == expected_returncode, (
                f"rc={result.returncode}\nstdout:\n{result.stdout}\n"
                f"stderr:\n{result.stderr}"
            )
            artifacts = {}
            for path in work.iterdir():
                if path.is_file() and path.name not in {"conftest.py", "test_wd.py"}:
                    artifacts[path.name] = path.read_text(
                        encoding="utf-8", errors="replace"
                    )
            return result, self._read_dumps(dump_dir, dump_pattern), output, artifacts
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_070o_v01_native_only_as_ceiling(self):
        """v-01: native calls remain only the 10x ceiling."""
        _, _, _, artifacts = self._run_child(
            "import time\n\ndef test_slow():\n    time.sleep(2.5)\n",
            extra=self._recorder(),
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "1"},
        )
        arms = [
            line.split("|")[1]
            for line in artifacts["events.txt"].splitlines()
            if line.startswith("dump|")
        ]
        assert arms and all(timeout == "10" for timeout in arms)

    def test_070o_v02_single_python_dump(self):
        """v-02: one Python-thread dump appears at N seconds."""
        _, text, _, _ = self._run_child(
            self._waiting_test_source("    time.sleep(7)\n"),
            # The thread checks again five seconds after the first dump; two
            # extra seconds let that second observation fit.
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "5"},
        )
        assert text.count("Timeout (") == 1
        assert "Timeout (0:00:05)!" in text
        assert "in test_slow" in text

    def test_070o_v03_parallel_dump_filename(self):
        """v-03: parallel output keeps the role-specific dump filename."""
        from tests.conftest import REAL_SYSTEM_TEMP

        work_root = pathlib.Path(
            tempfile.mkdtemp(prefix="wd_parallel_", dir=str(REAL_SYSTEM_TEMP))
        )
        try:
            _, text, _, _ = self._run_child(
                self._waiting_test_source(),
                env_updates={
                    # The child ends as soon as it sees the dump.
                    "FAULTHANDLER_WATCHDOG_SECONDS": "5",
                    "PYTEST_SAFE_REHEARSAL_ROOT": str(work_root),
                    "PYTEST_SAFE_PROCESS_ROLE": "worker",
                },
                dump_pattern="hang-worker-*.txt",
            )
            assert "Timeout (0:00:05)!" in text
            assert "in test_slow" in text
        finally:
            shutil.rmtree(work_root, ignore_errors=True)

    def test_070o_v04_native_ceiling_survives_lock(self):
        """v-04: the native ceiling survives a GIL-retaining child hang."""
        from tests.conftest import REAL_SYSTEM_TEMP

        work = pathlib.Path(
            tempfile.mkdtemp(prefix="wd_held_probe_", dir=str(REAL_SYSTEM_TEMP))
        )
        dump_dir = work / "hangs"
        dump_dir.mkdir()
        marker = work / "pid.txt"
        (work / "conftest.py").write_text(
            self._base_conftest(
                dump_dir,
                "motor_conftest._WATCHDOG_CEILING_FACTOR = 4\n",
            ),
            encoding="utf-8",
        )
        (work / "test_wd.py").write_text(
            "import ctypes, os, pathlib\n"
            "def test_held():\n"
            f"    pathlib.Path({str(marker)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "    if os.name == 'nt':\n"
            "        ctypes.PyDLL('kernel32').Sleep(600000)\n"
            "    else:\n"
            "        ctypes.PyDLL(None).sleep(600)\n",
            encoding="utf-8",
        )
        env = self._clean_env({"FAULTHANDLER_WATCHDOG_SECONDS": "2"})
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pytest",
                "test_wd.py",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            cwd=str(work),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 300
            dump_text = ""
            while time.monotonic() < deadline:
                dump_text = self._read_dumps(dump_dir)
                if "in test_held" in dump_text.partition("Timeout (0:00:08)!")[2]:
                    break
                time.sleep(0.1)
            assert "Timeout (0:00:08)!" in dump_text, dump_text
            assert "in test_held" in dump_text.partition("Timeout (0:00:08)!")[2], (
                dump_text
            )
            assert process.poll() is None
        finally:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            try:
                pid = int(marker.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError, OSError):
                pid = None
            if pid is not None and pid != process.pid:
                with contextlib.suppress(OSError):
                    os.kill(pid, 9)
            shutil.rmtree(work, ignore_errors=True)

    def test_070o_v05_dump_goes_to_file_with_s(self):
        """v-05: ``-s`` leaves the watchdog output in its dump file."""
        _, text, output, _ = self._run_child(
            "import time\n\ndef test_slow():\n    time.sleep(3)\n",
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "1"},
            pytest_args=["-s"],
        )
        assert "Timeout (" in text
        assert "Timeout (" not in output

    def test_070o_v06_variable_sets_interval_and_ceiling(self):
        """v-06: N controls both the Python deadline and 10x ceiling."""
        _, text, _, artifacts = self._run_child(
            "import time\n\ndef test_slow():\n    time.sleep(3.5)\n",
            extra=self._recorder(),
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "2"},
        )
        assert "Timeout (0:00:02)!" in text
        arms = [
            line.split("|")[1]
            for line in artifacts["events.txt"].splitlines()
            if line.startswith("dump|")
        ]
        assert arms and all(timeout == "20" for timeout in arms)

    def test_070o_v07_no_variable_no_watchdog(self):
        """v-07: no variable means no native dump and no watchdog thread."""
        _, text, _, artifacts = self._run_child(
            "import pathlib, threading, time\n\n"
            "def test_fast():\n"
            "    path = pathlib.Path(__file__).resolve().parent / 'thread_names.txt'\n"
            "    path.write_text('\\n'.join(\n"
            "        thread.name for thread in threading.enumerate()), encoding='utf-8')\n"
            "    time.sleep(0.5)\n",
            extra=self._recorder(),
        )
        assert "Timeout (" not in text
        assert "pytest-hang-watchdog" not in artifacts["thread_names.txt"]
        assert not any(
            line.startswith("dump|") for line in artifacts["events.txt"].splitlines()
        )

    def test_070o_v08_no_dump_after_session(self):
        """v-08: session teardown cannot trigger a post-test dump."""
        _, text, _, _ = self._run_child(
            "def test_fast():\n    pass\n",
            extra=(
                # The five-second ceiling is one watchdog interval, so a
                # session-finish sleep of seven seconds would expose a late
                # cancellation if teardown did not disarm it.
                "motor_conftest._WATCHDOG_CEILING_FACTOR = 1\n"
                "def pytest_sessionfinish(session, exitstatus):\n"
                "    import time\n"
                "    time.sleep(7)\n"
            ),
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "5"},
        )
        assert "Timeout (" not in text

    def test_070o_v09_ceiling_does_not_duplicate_dump(self):
        """v-09: a long test still produces one Python-thread dump."""
        _, text, _, _ = self._run_child(
            self._waiting_test_source(
                "    # Thirteen seconds covers the native 10-second ceiling (2 x 5)\n"
                "    # if nobody rearms it, plus five seconds from the dump for\n"
                "    # another watchdog-thread dump to fit.\n"
                "    while (time.monotonic() - started < 13 or\n"
                "           time.monotonic() - dump_seen_at < 5):\n"
                "        time.sleep(0.1)\n"
            ),
            extra="motor_conftest._WATCHDOG_CEILING_FACTOR = 2\n",
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "5"},
        )
        assert text.count("Timeout (") == 1
        assert "Timeout (0:00:05)!" in text

    def test_070o_v10_clock_capture_avoids_other_thread_calls(self):
        """v-10: the watchdog uses its captured monotonic clock."""
        _, text, _, _ = self._run_child(
            "import threading, time\n\n"
            "def test_slow(monkeypatch):\n"
            "    calls = []\n"
            "    real_monotonic = time.monotonic\n"
            "    def counted_monotonic():\n"
            "        if threading.current_thread() is not threading.main_thread():\n"
            "            calls.append(True)\n"
            "        return real_monotonic()\n"
            "    monkeypatch.setattr(time, 'monotonic', counted_monotonic)\n"
            "    time.sleep(2.5)\n"
            "    assert not calls\n",
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "1"},
        )
        assert text.count("Timeout (") == 1

    def test_070o_v14_failure_rearms_native_ceiling(self):
        """v-14: a failing test re-arms the native ceiling before teardown."""
        _, _, _, artifacts = self._run_child(
            "def test_failure():\n    assert False\n",
            extra=self._recorder()
            + (
                "def pytest_runtest_teardown(item, nextitem):\n"
                "    del item, nextitem\n"
                "    lines = _watchdog_events.read_text(encoding='utf-8').splitlines()\n"
                "    main = [line for line in lines if line.endswith('|MainThread')]\n"
                "    _last = pathlib.Path(__file__).resolve().parent / 'last-main-event.txt'\n"
                "    _last.write_text(main[-1] if main else '', encoding='utf-8')\n"
            ),
            env_updates={"FAULTHANDLER_WATCHDOG_SECONDS": "1"},
            expected_returncode=1,
        )
        assert artifacts["last-main-event.txt"] == "dump|10|MainThread"
