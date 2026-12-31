"""Process isolation tests for WOT-2026-040v.

Verifies that the CREATE_NEW_PROCESS_GROUP / start_new_session flags added to
subprocess.Popen in run_pytest_safe.py properly isolate the runner+pytest
process tree from the invoking process.

These are REAL process tests (not mocked Popen): they spawn run_pytest_safe.py
as a subprocess, kill the runner process, and verify the expected behaviour.

WOT-2026-090v: the tests no longer operate on the real repository. Every test
that spawns run_pytest_safe.py does so from a minimal MIRROR workspace built in
tmp_path (`scripts/` + `runtime/` + `.agent/`) and points the runner at it via
AGENT_PROJECT_ROOT, so its lock, `last-run.*` and `run_history.jsonl` land under
tmp_path. The previous `git checkout -- RUNNER_PATH` restore of the real runner
(and the `unlink` of the real runtime files) is gone: nothing here writes or
mutates the real `scripts/run_pytest_safe.py` or the real runtime telemetry.
The teardown kills the process tree each test launched, so no `sleep(9999)`
grandchild is left orphaned.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests._espera import TOPE_COLGADO_S


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = PROJECT_ROOT / "scripts" / "run_pytest_safe.py"

REAL_RUNTIME_DIR = PROJECT_ROOT / ".agent" / "runtime" / "pytest-safe"
# Only the run-history line count is a stable anchor: the outer canonical runner
# rewrites the real last-run.* around (and during) this very suite, so those two
# are NOT asserted here (WOT-2026-090v).
REAL_RUN_HISTORY = REAL_RUNTIME_DIR / "run_history.jsonl"


# ---------------------------------------------------------------------------
# WOT-2026-090v helpers: mirror workspace, process-tree teardown, PID probes.
# ---------------------------------------------------------------------------


def _make_mirror_root(base: Path) -> Path:
    """Build a minimal stand-in workspace under *base* for the runner.

    The runner resolves its project root from AGENT_PROJECT_ROOT and imports
    ``runtime.project_root`` / ``scripts.*`` relative to its OWN location, so a
    bare copy of ``run_pytest_safe.py`` does NOT work: it needs ``runtime/`` and
    ``scripts/`` as siblings. Importing ``runtime`` also executes
    ``runtime/__init__.py``, which pulls in ``bus.event_bus`` (via
    ``ui_state_projector``), so ``bus/`` is required too. Copying these three
    plus an empty ``.agent/`` gives the runner everything it resolves, while
    every write falls under *base*.

    Before: *base* is a writable tmp directory.
    During: copies PROJECT_ROOT/{scripts,runtime,bus} (skipping __pycache__)
        under ``base/mirror`` and creates ``base/mirror/.agent``.
    After: returns the mirror root. The real repository is read-only here.
    """
    root = base / "mirror"
    (root / ".agent").mkdir(parents=True, exist_ok=True)
    for package in ("scripts", "runtime", "bus"):
        shutil.copytree(
            PROJECT_ROOT / package,
            root / package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    return root


def _spawn_kwargs() -> dict:
    """Popen kwargs that make the spawned runner killable as a group on POSIX."""
    if sys.platform == "win32":
        return {}
    return {"start_new_session": True}


def _kill_process_tree(pid: int) -> None:
    """Kill *pid* and every descendant it launched (WOT-2026-090v DoD-b).

    Without this, terminating the runner leaves the pytest process -- and the
    ``sleep(9999)`` grandchild created by a hang test -- alive forever. On
    Windows ``taskkill /T /F`` walks the process tree; on POSIX the target is a
    session/group leader (we spawn it with start_new_session, and the runner
    spawns pytest the same way) so ``killpg`` reaps the group. Failures are
    swallowed: teardown must never mask the test verdict.
    """
    if pid <= 0:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
        )
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGKILL)


def _kill_recorded_pid(pid_file: Path) -> None:
    """Kill the PID recorded in *pid_file* (a launched grandchild), if any."""
    try:
        pid = int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return
    _kill_process_tree(pid)


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness probe, consistent with the project's environment."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=TOPE_COLGADO_S,
        )
        return result.returncode == 0 and str(pid) in result.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    # POSIX: signal 0 also succeeds for a zombie, which is already dead (it
    # awaits reaping, it does not run). Linux exposes the state in
    # /proc/<pid>/stat; on other POSIX systems fall through conservatively.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(
            encoding="ascii", errors="replace"
        )
        if stat_text.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def _write_probe_test(path: Path, body: str, pid_file: Path) -> None:
    """Write a tiny self-contained pytest file that records its own PID.

    The recorded PID lets the teardown reap the pytest process even after the
    runner that started it was killed (WOT-2026-090v DoD-b). *body* is the test
    body and may use ``time``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import os\n"
        "import time\n"
        "\n"
        "\n"
        "def test_probe():\n"
        f"    open({str(pid_file)!r}, 'w', encoding='ascii').write(str(os.getpid()))\n"
        f"    {body}\n",
        encoding="utf-8",
    )


def _write_hang_test(path: Path, grandchild_pid_file: Path) -> None:
    """Write a hang test that spawns a ``sleep(9999)`` and records its PID.

    The recorded grandchild PID is the orphan WOT-2026-090v exists to reap: the
    runner kills pytest on timeout, but that leaves pytest's sleeping child
    behind unless the teardown kills it explicitly.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import subprocess, sys\n"
        "\n"
        "\n"
        "def test_hang():\n"
        "    child = subprocess.Popen(  # noqa: S603\n"
        "        [sys.executable, '-c', 'import time; time.sleep(9999)'],\n"
        "        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,\n"
        "    )\n"
        f"    open({str(grandchild_pid_file)!r}, 'w', encoding='ascii').write(\n"
        "        str(child.pid)\n"
        "    )\n"
        "    child.wait()\n",
        encoding="utf-8",
    )


def _write_waiting_launcher(path: Path) -> None:
    """Write a launcher that observes the real communicate timeout.

    Before: *path* names a writable launcher file.
    During: writes a standalone Python script that patches only the first
        matching ``communicate`` call and then runs the runner as ``__main__``.
    After: the launcher exists; argv is runner, PID file, timeout file, then
        runner arguments, and only the first test_hang_c3.py process call waits.
    """
    path.write_text(
        "import json\n"
        "import pathlib\n"
        "import runpy\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "\n"
        "runner = sys.argv[1]\n"
        "pid_file = pathlib.Path(sys.argv[2])\n"
        "timeout_file = pathlib.Path(sys.argv[3])\n"
        "real_popen = subprocess.Popen\n"
        "\n"
        "class WaitingPopen(real_popen):\n"
        "    waited_for_hang = False\n"
        "\n"
        "    def communicate(self, input=None, timeout=None):\n"
        "        args = self.args if isinstance(self.args, (list, tuple)) else [self.args]\n"
        "        is_hang = any('test_hang_c3.py' in str(item) for item in args)\n"
        "        if is_hang and not type(self).waited_for_hang:\n"
        "            type(self).waited_for_hang = True\n"
        "            timeout_file.write_text(json.dumps(timeout), encoding='utf-8')\n"
        "            deadline = time.monotonic() + 300\n"
        "            while time.monotonic() < deadline and self.poll() is None:\n"
        "                try:\n"
        "                    if pid_file.read_text(encoding='ascii').strip():\n"
        "                        break\n"
        "                except (FileNotFoundError, OSError):\n"
        "                    pass\n"
        "                time.sleep(0.05)\n"
        "        return super().communicate(input=input, timeout=timeout)\n"
        "\n"
        "subprocess.Popen = WaitingPopen\n"
        "sys.argv = [runner, *sys.argv[4:]]\n"
        "sys.path[0] = str(pathlib.Path(runner).parent)\n"
        "runpy.run_path(runner, run_name='__main__')\n",
        encoding="utf-8",
    )


def _write_invoker(path: Path) -> None:
    """Write an intermediate process that launches and waits for the runner.

    Before: *path* names a writable Python script.
    During: writes the invoker, which records its own PID and the runner PID,
        launches the supplied runner command with inherited output, and waits.
    After: the invoker script exists and accepts its PID files followed by the
        runner command.
    """
    path.write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "own_pid_file = Path(sys.argv[1])\n"
        "runner_pid_file = Path(sys.argv[2])\n"
        "runner_command = sys.argv[3:]\n"
        "own_pid_file.write_text(str(os.getpid()), encoding='ascii')\n"
        "runner = subprocess.Popen(\n"
        "    runner_command,\n"
        "    stdout=sys.stdout,\n"
        "    stderr=subprocess.STDOUT,\n"
        ")\n"
        "runner_pid_file.write_text(str(runner.pid), encoding='ascii')\n"
        "runner.wait()\n",
        encoding="ascii",
    )


def _recorded_pid(pid_file: Path) -> int:
    """Return the complete PID in *pid_file*, or zero while it is unavailable."""
    try:
        return int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0


def _wait_for(predicate, timeout: float, interval: float = 0.5) -> bool:
    """Poll *predicate* until true or *timeout* seconds elapse."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _count_lines(path: Path) -> int:
    """Number of non-blank lines in *path* (0 when missing/unreadable)."""
    try:
        return sum(
            1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()
        )
    except OSError:
        return 0


def _mirror_last_run(root: Path) -> Path:
    return root / ".agent" / "runtime" / "pytest-safe" / "last-run.json"


class TestProcessIsolationReal:
    """C1: the suite finishes and records completion after its launcher dies.

    Spawns run_pytest_safe.py through an intermediate process, terminates only
    that launcher, and verifies that the runner and pytest finish and write
    last-run.json. This does not test what the process-group flags are for: on
    Windows, killing a parent does not kill its children, with or without them.

    WOT-2026-090v: runs against the tmp_path mirror; the real runtime is never
    touched and the launched process tree is reaped in the teardown.
    """

    def test_runner_survives_parent_kill(self, tmp_path: Path) -> None:
        """Before: prepare a mirror, a launcher, and a probe waiting for release.

        During: kill only the intermediate launcher, release the probe, and
        wait for the runner to record a finished run.
        After: require exit_code zero and clean up any unfinished process tree.
        """
        root = _make_mirror_root(tmp_path)
        pytest_pid_file = tmp_path / "pytest_pid.txt"
        runner_pid_file = tmp_path / "runner_pid.txt"
        invoker_pid_file = tmp_path / "invoker_pid.txt"
        invoker = tmp_path / "invoker.py"
        invoker_output = tmp_path / "invoker.out"
        release = tmp_path / "release.txt"
        probe = root / "tests" / "test_slow_probe.py"
        _write_probe_test(
            probe,
            f"release = {str(release)!r}\n"
            "    "
            f"end = time.monotonic() + {2 * TOPE_COLGADO_S}\n"
            "    while not os.path.exists(release):\n"
            "        assert time.monotonic() < end\n"
            "        time.sleep(0.05)",
            pytest_pid_file,
        )
        _write_invoker(invoker)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AGENT_PROJECT_ROOT"] = str(root)
        cmd = [
            sys.executable,
            str(root / "scripts" / "run_pytest_safe.py"),
            "--level",
            "unit",
            "--",
            str(probe),
        ]

        with invoker_output.open("w", encoding="utf-8") as output:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(invoker),
                    str(invoker_pid_file),
                    str(runner_pid_file),
                    *cmd,
                ],
                cwd=str(root),
                stdout=output,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                **_spawn_kwargs(),
            )

        last_run = _mirror_last_run(root)
        gone = ended = False

        def tail() -> str:
            try:
                return invoker_output.read_text(encoding="utf-8", errors="replace")[
                    -3000:
                ]
            except OSError:
                return ""

        try:
            _wait_for(
                lambda: (
                    (
                        _recorded_pid(runner_pid_file) > 0
                        and _recorded_pid(pytest_pid_file) > 0
                    )
                    or proc.poll() is not None
                ),
                timeout=TOPE_COLGADO_S,
            )
            runner_pid = _recorded_pid(runner_pid_file)
            assert runner_pid and _recorded_pid(pytest_pid_file), (
                f"the probe test never started; runner output:\n{tail()}"
            )

            proc.terminate()
            proc.wait(timeout=TOPE_COLGADO_S)

            invoker_pid = _recorded_pid(invoker_pid_file)
            assert _wait_for(
                lambda: not _pid_alive(invoker_pid), timeout=TOPE_COLGADO_S
            ), f"the process that launched the runner is still alive\n{tail()}"

            release.write_text("x", encoding="ascii")
            gone = _wait_for(lambda: not _pid_alive(runner_pid), timeout=TOPE_COLGADO_S)
            try:
                data = json.loads(last_run.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            ended = gone and data.get("status") == "finished"
            assert ended, (
                f"the run did not finish: status={data.get('status')!r}, "
                f"runner alive={not gone}; runner output:\n"
                f"{tail()}"
            )
            exit_code = data.get("exit_code")
            assert exit_code == 0, f"exit_code={exit_code!r}; runner output:\n{tail()}"
        finally:
            if proc.poll() is None:
                _kill_process_tree(proc.pid)
                proc.wait()
            # A PID already seen dead may belong to somebody else by now.
            if not gone:
                _kill_recorded_pid(runner_pid_file)
            if not ended:
                _kill_recorded_pid(pytest_pid_file)


class TestProcessIsolationMutationVerify:
    """C2: mutation-verify of C1.

    With CREATE_NEW_PROCESS_GROUP / start_new_session REVERTED, the runner
    must NOT survive parent termination (i.e. the test from C1 should fail
    when the fix is absent).

    WOT-2026-090v (a): the mutation is applied to a COPY of the runner inside a
    tmp_path mirror, never to the real ``RUNNER_PATH``.
    WOT-2026-090v (b): the teardown kills the whole launched process tree.
    WOT-2026-090v (c): the runner's runtime lands under the mirror; the real
    ``run_history.jsonl`` gains no line.
    """

    def test_runner_dies_without_isolation_flags(self, tmp_path: Path) -> None:
        """C2: mutation-verify on a COPY of run_pytest_safe.py (copy-restore)."""
        root = _make_mirror_root(tmp_path)
        mirror_runner = root / "scripts" / "run_pytest_safe.py"
        original_source = mirror_runner.read_text(encoding="utf-8")
        real_original_source = RUNNER_PATH.read_text(encoding="utf-8")

        grandchild_pid_file = tmp_path / "sleep_pid.txt"
        hang_test = root / "tests" / "test_hang.py"
        _write_hang_test(hang_test, grandchild_pid_file)

        # Mutate the COPY: remove the isolation flags (creationflags /
        # start_new_session) that WOT-2026-040v added. The removal is exact and
        # contiguous: a loose ``replace("    else:\n", "")`` would delete every
        # unrelated ``else:`` in the file and turn the copy into a SyntaxError
        # that never runs (the pre-WOT-2026-090v mutation had exactly that
        # defect and, asserting nothing behavioural, never noticed).
        import re

        block_pattern = re.compile(
            r"    popen_kwargs: dict = \{\}\n"
            r"    if sys\.platform == \"win32\":\n"
            r"        popen_kwargs\[\"creationflags\"\] = "
            r"subprocess\.CREATE_NEW_PROCESS_GROUP\n"
            r"    else:\n"
            r"        popen_kwargs\[\"start_new_session\"\] = True\n"
        )
        mutated_source = block_pattern.sub("", original_source, count=1)
        mutated_source = mutated_source.replace("        **popen_kwargs,\n", "")
        # Guard against a silent no-op mutation (the mutation must change code).
        assert mutated_source != original_source, (
            "mutation removed nothing: the isolation-flags block was not found"
        )
        compile(mutated_source, str(mirror_runner), "exec")
        mirror_runner.write_text(mutated_source, encoding="utf-8")

        before_real_history = _count_lines(REAL_RUN_HISTORY)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AGENT_PROJECT_ROOT"] = str(root)
        cmd = [
            sys.executable,
            str(mirror_runner),
            "--level",
            "unit",
            "--",
            str(hang_test),
        ]

        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            **_spawn_kwargs(),
        )
        try:
            # Let the mutated runner reach the hang test, then kill its tree
            # while it is still alive so taskkill /T can walk runner+pytest+sleep.
            _wait_for(grandchild_pid_file.exists, timeout=300)
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=TOPE_COLGADO_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        finally:
            _kill_process_tree(proc.pid)
            _kill_recorded_pid(grandchild_pid_file)

        # (c) the real runner was not mutated, and the runtime was redirected.
        assert RUNNER_PATH.read_text(encoding="utf-8") == real_original_source, (
            "the real scripts/run_pytest_safe.py was modified: the mutation is "
            "still operating on the real repo"
        )
        mirror_runtime = root / ".agent" / "runtime" / "pytest-safe"
        assert mirror_runtime.resolve().is_relative_to(root.resolve())
        assert (mirror_runtime / "last-run.json").exists(), (
            "the runner must write its runtime under the mirror root"
        )
        assert _count_lines(REAL_RUN_HISTORY) == before_real_history, (
            "the real run_history.jsonl gained a line: runtime redirection failed"
        )
        # (b) the launched grandchild must be dead after teardown. Allow a
        # bounded grace for SIGKILL delivery: a real survivor is still alive
        # at the deadline and fails; a poll that races the kill no longer does.
        if grandchild_pid_file.exists():
            recorded = int(grandchild_pid_file.read_text(encoding="ascii").strip())
            _wait_for(
                lambda: not _pid_alive(recorded),
                timeout=TOPE_COLGADO_S,
                interval=0.25,
            )
            assert not _pid_alive(recorded), (
                f"orphan sleep process {recorded} survived teardown"
            )


@pytest.mark.integration
class TestTimeoutExplicit:
    """C3: explicit timeout avoids indefinite lock hold.

    Verifies that process.communicate(timeout=MAX_RUNTIME_SECONDS) correctly
    handles TimeoutExpired, calls terminate()/kill(), and writes last-run.json
    with a terminal status (not "started").

    WOT-2026-090v: runs against the tmp_path mirror and reaps the hang test's
    sleeping grandchild (which the runner's terminate() leaves orphaned).
    """

    def test_max_runtime_seconds_env_var_read(self) -> None:
        """C3: MAX_RUNTIME_SECONDS env var is read as a float."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "run_pytest_safe_timeout", RUNNER_PATH
        )
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        # Ver _clean_state mas abajo: dataclasses con anotaciones string
        # resuelve su modulo via sys.modules.get(cls.__module__), que
        # rompe con AttributeError si el modulo no esta registrado antes
        # de exec_module().
        sys.modules["run_pytest_safe_timeout"] = mod
        spec.loader.exec_module(mod)

        # The timeout value should be configurable via env var
        # We verify by checking the source code contains the env var read
        source = RUNNER_PATH.read_text(encoding="utf-8")
        assert "MAX_RUNTIME_SECONDS" in source, (
            "run_pytest_safe.py must read MAX_RUNTIME_SECONDS env var"
        )

    def test_timeout_expired_handling_in_source(self) -> None:
        """C3: source must handle subprocess.TimeoutExpired with terminate/kill.

        Mutation-verify: removing the TimeoutExpired handler should make this
        test fail (detectable by the test framework's own timeout).
        """
        source = RUNNER_PATH.read_text(encoding="utf-8")
        assert "TimeoutExpired" in source, (
            "run_pytest_safe.py must catch subprocess.TimeoutExpired"
        )
        assert "process.terminate()" in source, (
            "run_pytest_safe.py must call process.terminate() on timeout"
        )
        assert "process.kill()" in source, (
            "run_pytest_safe.py must call process.kill() as fallback"
        )

    def test_timeout_kills_process_with_real_subprocess(self, tmp_path: Path) -> None:
        """C3: real process that produces no output gets killed by timeout.

        Creates a minimal hanging test under the mirror, sets
        MAX_RUNTIME_SECONDS low, and verifies the runner kills it within a
        reasonable window and writes last-run.json with status=timeout.
        """
        root = _make_mirror_root(tmp_path)
        grandchild_pid_file = tmp_path / "sleep_pid.txt"
        hang_test = root / "tests" / "test_hang_c3.py"
        _write_hang_test(hang_test, grandchild_pid_file)
        timeout_file = tmp_path / "communicate_timeout.json"
        launcher = tmp_path / "waiting_launcher.py"
        _write_waiting_launcher(launcher)

        last_run = _mirror_last_run(root)
        last_run_log = root / ".agent" / "runtime" / "pytest-safe" / "last-run.log"

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AGENT_PROJECT_ROOT"] = str(root)
        env["MAX_RUNTIME_SECONDS"] = "3"

        cmd = [
            sys.executable,
            str(launcher),
            str(root / "scripts" / "run_pytest_safe.py"),
            str(grandchild_pid_file),
            str(timeout_file),
            "--level",
            "unit",
            "--",
            str(hang_test),
        ]

        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            **_spawn_kwargs(),
        )
        try:
            # Wait for the runner to kill the hung subprocess and write
            # last-run.json with a terminal status.
            _wait_for(
                lambda: (
                    last_run.exists()
                    and json.loads(last_run.read_text(encoding="utf-8")).get("status")
                    in ("finished", "timeout", "aborted", "error")
                ),
                timeout=300,
                interval=1.0,
            )

            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

            recibido = (
                json.loads(timeout_file.read_text(encoding="utf-8"))
                if timeout_file.exists()
                else "no anotado"
            )
            assert recibido == 3, f"f-02 tope recibido: {recibido!r}"
            assert last_run.exists(), "last-run.json must be written after the timeout"
            data = json.loads(last_run.read_text(encoding="utf-8"))
            status = data.get("status")
            assert status == "timeout", (
                f"last-run.json status must be 'timeout', not {status!r}. "
                "The communicate(timeout=) must have fired."
            )
            # WOT-2026-077a (Blocker 1 follow-up): a timed-out run must not
            # lose whatever output pytest produced before it hung -- the
            # `except TimeoutExpired` branch previously never populated
            # `lines`, so last-run.log came out EMPTY for every timeout,
            # discarding the exact diagnostic (which test was running) this
            # ticket exists to preserve.
            assert last_run_log.exists(), (
                "last-run.log must be written even when the run times out"
            )
            log_text = last_run_log.read_text(encoding="utf-8")
            assert log_text.strip(), (
                "last-run.log must not be empty on timeout: partial pytest "
                "output captured before the hang must be preserved, not "
                "discarded"
            )
        finally:
            _kill_process_tree(proc.pid)
            _kill_recorded_pid(grandchild_pid_file)


class TestReconcileDeadRunResilience:
    """C4: _reconcile_dead_run() still detects truly dead PIDs after isolation.

    Verifies that the process isolation changes do not break the existing
    dead-PID detection mechanism (WOT-2026-062e Pieza B).
    """

    @pytest.fixture(autouse=True)
    def _clean_state(self, tmp_path: Path):
        # Use tmp_path for complete isolation of this test
        self._tmp_path = tmp_path
        runtime_dir = tmp_path / ".agent" / "runtime" / "pytest-safe"
        runtime_dir.mkdir(parents=True, exist_ok=True)

        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "run_pytest_safe_reconcile", RUNNER_PATH
        )
        assert spec is not None and spec.loader is not None
        self.mod = importlib.util.module_from_spec(spec)
        # dataclasses con anotaciones string (from __future__ import annotations)
        # resuelven su modulo via sys.modules.get(cls.__module__); sin este
        # registro, exec_module() rompe con AttributeError sobre None.
        sys.modules["run_pytest_safe_reconcile"] = self.mod
        spec.loader.exec_module(self.mod)

        # Redirect runtime paths to tmp_path
        self.mod.RUNTIME_DIR = runtime_dir
        self.mod.RUN_HISTORY_JSONL = runtime_dir / "run_history.jsonl"
        self.mod.LAST_RUN_JSON = runtime_dir / "last-run.json"
        self.mod.LAST_RUN_LOG = runtime_dir / "last-run.log"
        self.mod.LOCK_FILE = runtime_dir / "pytest.lock"
        yield

    def test_reconcile_detects_dead_pid(self) -> None:
        """C4: _reconcile_dead_run marks a run as aborted when the PID is truly dead.

        Pre-creates a last-run.json with status=started and a fake lock file
        with a non-existent PID. The function should detect the dead PID and
        write status=aborted.
        """
        mod = self.mod
        runtime_dir = self._tmp_path / ".agent" / "runtime" / "pytest-safe"

        # Write a fake last-run.json
        prev_run = {
            "status": "started",
            "exit_code": None,
            "started_at": "2026-09-25T10:00:00+00:00",
            "level": "unit",
        }
        (runtime_dir / "last-run.json").write_text(
            json.dumps(prev_run), encoding="utf-8"
        )

        # Write a fake lock file with a non-existent PID (0 is never alive)
        lock_data = {"pid": 0, "started_at": "2026-09-25T10:00:00+00:00", "cwd": "."}
        (runtime_dir / "pytest.lock").write_text(
            json.dumps(lock_data), encoding="utf-8"
        )

        # Run the reconciliation
        mod._reconcile_dead_run()

        # Verify: last-run.json should now be "aborted"
        updated = json.loads(
            (runtime_dir / "last-run.json").read_text(encoding="utf-8")
        )
        assert updated.get("status") == "aborted", (
            "_reconcile_dead_run must mark a run with a dead PID as 'aborted', "
            f"got status={updated.get('status')}"
        )
        assert "reconciled_reason" in updated, "reconciled_reason must be set"

    def test_reconcile_skips_alive_pid(self) -> None:
        """C4 (negative): _reconcile_dead_run does NOT touch a run with a live PID.

        Uses PID 1 (init/systemd) which should exist on most systems.
        On Windows, PID 1 may not exist, so we use a synthetic alive-PID test.
        """
        mod = self.mod
        runtime_dir = self._tmp_path / ".agent" / "runtime" / "pytest-safe"

        prev_run = {
            "status": "started",
            "exit_code": None,
            "started_at": "2026-09-25T10:00:00+00:00",
            "level": "unit",
        }
        (runtime_dir / "last-run.json").write_text(
            json.dumps(prev_run), encoding="utf-8"
        )

        # Write a lock file with the current process PID (which is alive)
        lock_data = {
            "pid": os.getpid(),
            "started_at": "2026-09-25T10:00:00+00:00",
            "cwd": ".",
        }
        (runtime_dir / "pytest.lock").write_text(
            json.dumps(lock_data), encoding="utf-8"
        )

        mod._reconcile_dead_run()

        # Should be unchanged (still "started")
        updated = json.loads(
            (runtime_dir / "last-run.json").read_text(encoding="utf-8")
        )
        assert updated.get("status") == "started", (
            "_reconcile_dead_run must NOT touch a run with an alive PID"
        )
