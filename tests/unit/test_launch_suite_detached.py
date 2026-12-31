"""Behavioral tests for the detached suite launcher."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from scripts.flight import launch_suite_detached as launcher


win = pytest.mark.skipif(
    os.name != "nt", reason="requires Windows process identity APIs"
)


def _hasta(condition, tope: float = 300):
    """Poll a condition for at most ``tope`` seconds.

    Before: ``condition`` is a zero-argument callable.
    During: polls every tenth of a second and remembers the latest value.
    After: returns the first truthy value or the final observed value.
    """
    deadline = time.monotonic() + tope
    last = condition()
    while not last and time.monotonic() < deadline:
        time.sleep(0.1)
        last = condition()
    return last


def _kill_pid(pid: int, tree: bool = True) -> None:
    """Kill a Windows process with the requested tree scope.

    Before: ``pid`` is an integer process id.
    During: invokes taskkill with or without ``/T``.
    After: returns after taskkill has attempted the termination.
    """
    command = ["taskkill", "/F", "/PID", str(pid)]
    if tree:
        command.insert(1, "/T")
    subprocess.run(command, capture_output=True, check=False)


@pytest.fixture
def limpieza():
    """Clean launcher state and only processes owned by the current test.

    Before: tests register output bases and Popen objects.
    During: on teardown, probes registered and state identities before taskkill and reaps owned Popen.
    After: temporary process trees and launcher children are gone when measurable.
    """
    bases = []
    owned_lists = []
    identity_lists = []

    def register(base: Path, processes=(), identities=()):
        """Register one output base, owned Popen processes, and live identities."""
        bases.append(base)
        owned_lists.append(processes)
        identity_lists.append(identities)

    yield register
    if os.name == "nt":
        for base, registered_identities in zip(bases, identity_lists, strict=True):
            state = launcher._read_json(launcher._json_path(base, ".state.json"))
            identities = list(registered_identities)
            if isinstance(state, dict):
                identities.extend(
                    (
                        (state.get("pid"), state.get("creation_filetime")),
                        (state.get("child_pid"), state.get("child_creation_filetime")),
                    )
                )
            for pid, creation in identities:
                if (
                    launcher._valid_identity(pid, creation)
                    and launcher._probe(pid, creation) == "vivo"
                ):
                    _kill_pid(pid)
    for processes in owned_lists:
        for process in processes:
            if process.poll() is None:
                _kill_pid(process.pid)
            process.wait(timeout=10)


def popen_creador(monkeypatch, owned=None):
    """Replace WMI creation with a real Popen while recording argv.

    Before: ``monkeypatch`` controls the launcher module and ``owned`` is optional.
    During: starts each detached argv in its requested cwd with no-window flags.
    After: returns the call log and Popen objects used by the test.
    """
    calls = []
    processes = [] if owned is None else owned

    def create(argv, cwd):
        """Create one real detached test process."""
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            creationflags=launcher.CREATE_NO_WINDOW,
        )
        calls.append((list(argv), Path(cwd), process))
        processes.append(process)
        return process.pid

    monkeypatch.setattr(launcher, "_create_detached", create)
    return calls, processes


def _write_json(path: Path, value: dict) -> None:
    """Write a fixture through the production atomic JSON path.

    Before: ``path.parent`` exists and ``value`` is a dictionary.
    During: calls the launcher writer with a short retry window.
    After: the JSON is readable from its final path.
    """
    launcher._write_json_atomic(path, value, 1)


def _launch_meta(clone: Path, run_id: str = "run-a") -> dict:
    """Build deterministic launch metadata for state-machine fixtures.

    Before: ``clone`` is a real temporary directory.
    During: uses a second-boundary launch timestamp and a future deadline.
    After: returns the fields accepted by evaluate and _supervise.
    """
    return {
        "run_id": run_id,
        "launched_at": "2026-12-23T12:00:00.900000+00:00",
        "deadline_epoch": time.time() + 60,
        "clone": str(clone),
        "cmd": [sys.executable, "-c", "pass"],
        "path": os.environ.get("PATH", "") or ".",
    }


def _write_pair(base: Path, launch: dict, state: dict) -> None:
    """Write launch and state companion fixtures.

    Before: ``base.parent`` exists.
    During: writes both production JSON companions atomically.
    After: evaluate can read the pair.
    """
    _write_json(launcher._json_path(base, ".launch.json"), launch)
    _write_json(launcher._json_path(base, ".state.json"), state)


def _wait_state(base: Path) -> dict:
    """Wait until a state object contains a child identity.

    Before: a real supervisor has been started.
    During: polls state JSON through the launcher reader.
    After: returns state with child_pid or the final incomplete state.
    """

    def state_with_child():
        """Return state only after the supervisor recorded a child identity."""
        state = launcher._read_json(launcher._json_path(base, ".state.json"))
        return state if isinstance(state, dict) and state.get("child_pid") else False

    return _hasta(state_with_child)


def _sleep_command(seconds: int = 600) -> list[str]:
    """Return an inocuous Python child command with bounded lifetime.

    Before: ``seconds`` is a bounded child lifetime chosen by the test.
    During: builds a stdlib-only sleep command.
    After: returns argv without spawning a process.
    """
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def _launch_fake(
    base: Path, clone: Path, command: list[str], start_timeout: float = 30
) -> int:
    """Launch one command using the already installed Popen creator.

    Before: the test has patched _create_detached with popen_creador.
    During: invokes the public launch CLI path.
    After: returns the public launch rc.
    """
    return launcher.main(
        [
            "launch",
            "--clone",
            str(clone),
            "--out-base",
            str(base),
            "--start-timeout",
            str(start_timeout),
            "--",
            *command,
        ]
    )


@win
def test_s01_wmi_survives_launcher_tree(tmp_path, limpieza):
    """S-01 keeps the WMI supervisor after taskkill of the wrapper tree.

    Before: wrapper, control child, supervisor child, and marker paths are temporary.
    During: wrapper launches the real WMI supervisor then is killed as a tree.
    After: suite marker exists and the normal control child marker does not.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    marker = tmp_path / "marca.txt"
    control = tmp_path / "control.txt"
    control_vivo = tmp_path / "control.txt.vivo"
    ready = tmp_path / "listo.txt"
    permiso = tmp_path / "permiso.txt"
    espera = tmp_path / "espera.py"
    envoltorio = tmp_path / "envoltorio.py"
    espera.write_text(
        """import sys
import time
from pathlib import Path

permiso = Path(sys.argv[1])
marca = Path(sys.argv[2])
marca.with_name(marca.name + ".vivo").write_text("vivo", encoding="ascii")
limite = time.monotonic() + 600
while not permiso.exists() and time.monotonic() < limite:
    time.sleep(0.1)
if not permiso.exists():
    raise SystemExit(9)
marca.write_text("ok", encoding="ascii")
""",
        encoding="utf-8",
    )
    envoltorio.write_text(
        """import subprocess
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
clone = Path(sys.argv[2])
base = Path(sys.argv[3])
espera = Path(sys.argv[4])
permiso = Path(sys.argv[5])
marca = Path(sys.argv[6])
control = Path(sys.argv[7])
listo = Path(sys.argv[8])
sys.path.insert(0, str(root))
from scripts.flight import launch_suite_detached as launcher

control_process = subprocess.Popen([sys.executable, str(espera), str(permiso), str(control)])
try:
    rc = launcher.main(
        [
            "launch",
            "--clone",
            str(clone),
            "--out-base",
            str(base),
            "--",
            sys.executable,
            str(espera),
            str(permiso),
            str(marca),
        ]
    )
    if rc == 0:
        listo.write_text("listo", encoding="ascii")
    time.sleep(600)
except BaseException:
    control_process.kill()
    raise
""",
        encoding="utf-8",
    )
    compile_dir = tmp_path / "compile"
    compile_dir.mkdir()
    compile_copies = []
    for source in (espera, envoltorio):
        target = compile_dir / source.name
        shutil.copyfile(source, target)
        compile_copies.append(str(target))
    subprocess.run(
        [sys.executable, "-m", "py_compile", *compile_copies],
        capture_output=True,
        check=True,
    )
    wrapper = subprocess.Popen(
        [
            sys.executable,
            str(envoltorio),
            str(Path(__file__).parents[2]),
            str(clone),
            str(base),
            str(espera),
            str(permiso),
            str(marker),
            str(control),
            str(ready),
        ],
        cwd=str(clone),
    )
    limpieza(base, (wrapper,))
    assert _hasta(ready.exists)
    assert control_vivo.exists()
    assert wrapper.poll() is None
    _kill_pid(wrapper.pid)
    wrapper.wait(timeout=10)
    permiso.write_text("go", encoding="ascii")
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 10)
    time.sleep(1)
    assert _hasta(marker.exists)
    assert not control.exists()


@win
def test_s02_wmi_exit_codes_and_invalid_states(tmp_path, limpieza, monkeypatch, capsys):
    """S-02 records integer exit codes and rejects malformed code values.

    Before: one WMI launch exits 3 and one Popen-created supervisor exits 0.
    During: checks both terminal paths and then writes malformed state variants.
    After: codes are 11 and 10; malformed values are 40 and missing dead state is 20.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    red = tmp_path / "red"
    green = tmp_path / "green"
    limpieza(red)
    limpieza(green)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(red),
                "--",
                sys.executable,
                "-c",
                "raise SystemExit(3)",
            ]
        )
        == 0
    )
    assert _hasta(lambda: launcher.evaluate(red)["rc"] == 11)
    red_state = launcher._read_json(launcher._json_path(red, ".state.json"))
    assert type(red_state["exit_code"]) is int and red_state["exit_code"] == 3
    popen_creador(monkeypatch)
    assert _launch_fake(green, clone, [sys.executable, "-c", "pass"]) == 0
    assert _hasta(lambda: launcher.evaluate(green)["rc"] == 10)
    green_state = launcher._read_json(launcher._json_path(green, ".state.json"))
    assert type(green_state["exit_code"]) is int and green_state["exit_code"] == 0
    capsys.readouterr()
    assert launcher.main(["check", "--out-base", str(green)]) == 10
    assert capsys.readouterr().out.startswith("TERMINADA_OK run_id=")


def test_s02_state_table_universal(tmp_path, monkeypatch):
    """S-02 state values reject bool, strings, floats, and missing codes everywhere."""
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "states"
    launch = _launch_meta(clone)
    for value in ("", None, True, "0", 0.0):
        _write_pair(base, launch, {"run_id": "run-a", "exit_code": value})
        assert launcher.evaluate(base)["rc"] == 40
    _write_pair(base, launch, {"run_id": "run-a"})
    monkeypatch.setattr(launcher, "_probe", lambda _pid, _stamp: "muerto")
    assert launcher.evaluate(base)["rc"] == 20


@win
def test_s03_killed_supervisor_reports_live_child(
    tmp_path, monkeypatch, limpieza, capsys
):
    """S-03 detects a live child after only the supervisor is killed.

    Before: Popen creator starts a real supervisor and a 600-second child.
    During: taskkill removes only state.pid, leaving the child tree untouched.
    After: evaluate and check return 20 with child_status vivo and the pid.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    calls, processes = popen_creador(monkeypatch)
    limpieza(base, processes)
    assert _launch_fake(base, clone, _sleep_command()) == 0
    state = _wait_state(base)
    assert state.get("child_pid")
    _kill_pid(state["pid"], tree=False)
    result = _hasta(
        lambda: (
            launcher.evaluate(base) if launcher.evaluate(base)["rc"] == 20 else False
        )
    )
    assert result["rc"] == 20
    assert result["child_status"] == "vivo"
    assert str(state["child_pid"]) in result["detalle"]
    assert launcher.main(["check", "--out-base", str(base)]) == 20
    assert str(state["child_pid"]) in capsys.readouterr().out
    assert calls


@win
def test_s04_killed_children_use_cut_evidence(tmp_path, monkeypatch, limpieza):
    """S-04 separates cut red evidence from a normal red exit.

    Before: two real children start, only one writes last-run started metadata.
    During: taskkill terminates both child processes while supervisors remain.
    After: the marked run is 20 and the unmarked run is 11, never 0.
    """
    marked_clone = tmp_path / "marked-clone"
    plain_clone = tmp_path / "plain-clone"
    marked_clone.mkdir()
    plain_clone.mkdir()
    marked = tmp_path / "marked"
    plain = tmp_path / "plain"
    _calls, processes = popen_creador(monkeypatch)
    limpieza(marked, processes)
    limpieza(plain, processes)
    marker = marked_clone / ".agent" / "runtime" / "pytest-safe"
    marker.mkdir(parents=True)
    code = (
        "from datetime import datetime,timezone; import json,time; from pathlib import Path; "
        f"p=Path({str(marker / 'last-run.json')!r}); "
        "p.write_text(json.dumps({'status':'started','started_at':datetime.now(timezone.utc).replace(microsecond=0).isoformat()})); "
        "time.sleep(600)"
    )
    assert _launch_fake(marked, marked_clone, [sys.executable, "-c", code]) == 0
    assert _launch_fake(plain, plain_clone, _sleep_command()) == 0
    marked_state = _wait_state(marked)
    plain_state = _wait_state(plain)
    assert _hasta((marker / "last-run.json").exists)
    _kill_pid(marked_state["child_pid"])
    _kill_pid(plain_state["child_pid"])
    marked_result = _hasta(
        lambda: (
            launcher.evaluate(marked)
            if launcher.evaluate(marked)["rc"] == 20
            else False
        )
    )
    plain_result = _hasta(
        lambda: (
            launcher.evaluate(plain) if launcher.evaluate(plain)["rc"] == 11 else False
        )
    )
    assert marked_result["rc"] == 20
    assert plain_result["rc"] == 11


def test_s05_last_run_second_boundary_and_unreadable(tmp_path):
    """S-05 applies inclusive second precision and unknown unreadable evidence.

    Before: launch time contains microseconds and state exits 0 or 3.
    During: varies started timestamps and malformed last-run content.
    After: same-second is cut, older is not, and unreadable follows 40/11 rules.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    launch = _launch_meta(clone)
    state = {"run_id": "run-a", "exit_code": 3}
    marker = clone / ".agent" / "runtime" / "pytest-safe"
    marker.mkdir(parents=True)
    path = marker / "last-run.json"
    _write_pair(base, launch, state)
    path.write_text(
        '{"status":"started","started_at":"2026-12-23T12:00:00+00:00"}',
        encoding="utf-8",
    )
    assert launcher.evaluate(base)["rc"] == 20
    path.write_text(
        '{"status":"started","started_at":"2026-12-23T11:59:59+00:00"}',
        encoding="utf-8",
    )
    assert launcher.evaluate(base)["rc"] == 11
    path.write_text("not-json", encoding="utf-8")
    _write_pair(base, launch, {"run_id": "run-a", "exit_code": 0})
    assert launcher.evaluate(base)["rc"] == 40
    _write_pair(base, launch, {"run_id": "run-a", "exit_code": 3})
    assert launcher.evaluate(base)["rc"] == 11
    path.write_text(
        '{"status":"finished","started_at":"2026-12-23T12:00:00+00:00"}',
        encoding="utf-8",
    )
    _write_pair(base, launch, {"run_id": "run-a", "exit_code": 0})
    assert launcher.evaluate(base)["rc"] == 10


@win
def test_s06_relaunch_deadline_and_stale_supervisor(tmp_path, monkeypatch, limpieza):
    """S-06 replaces finished runs but protects incomplete live windows.

    Before: a finished run, a no-op creator, and stale metadata are prepared.
    During: exercises relaunch, startup timeout, deadline grace, and stale supervisors.
    After: run ids change only after accepted replacement and stale paths do no work.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    _calls, processes = popen_creador(monkeypatch)
    limpieza(base, processes)
    assert _launch_fake(base, clone, [sys.executable, "-c", "pass"]) == 0
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 10)
    old = launcher._read_json(launcher._json_path(base, ".launch.json"))
    assert _launch_fake(base, clone, [sys.executable, "-c", "raise SystemExit(3)"]) == 0
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 11)
    new = launcher._read_json(launcher._json_path(base, ".launch.json"))
    assert new["run_id"] != old["run_id"]
    monkeypatch.setattr(launcher, "_create_detached", lambda _argv, _cwd: 999999)
    assert _launch_fake(base, clone, [sys.executable, "-c", "pass"], 0.2) == 1
    assert launcher.evaluate(base)["rc"] == 40
    failed = launcher._read_json(launcher._json_path(base, ".launch.json"))
    calls_before = len(processes)
    failed["deadline_epoch"] = time.time() + 60
    _write_json(launcher._json_path(base, ".launch.json"), failed)
    assert _launch_fake(base, clone, [sys.executable, "-c", "pass"], 0.2) == 2
    assert len(processes) == calls_before
    failed["deadline_epoch"] = time.time() - 10
    _write_json(launcher._json_path(base, ".launch.json"), failed)
    assert _launch_fake(base, clone, [sys.executable, "-c", "pass"], 0.2) == 1
    stale = tmp_path / "stale"
    stale_launch = _launch_meta(clone, "stale-run")
    stale_launch["deadline_epoch"] = time.time() - 1
    _write_json(launcher._json_path(stale, ".launch.json"), stale_launch)
    assert (
        launcher.main(["_supervise", "--out-base", str(stale), "--run-id", "stale-run"])
        == 3
    )
    assert not launcher._json_path(stale, ".state.json").exists()
    marker = tmp_path / "stale-marker"
    current = _launch_meta(clone, "current-run")
    current["cmd"] = [
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
    ]
    _write_json(launcher._json_path(stale, ".launch.json"), current)
    assert (
        launcher.main(["_supervise", "--out-base", str(stale), "--run-id", "other-run"])
        == 3
    )
    assert not launcher._json_path(stale, ".state.json").exists()
    current["deadline_epoch"] = time.time() - 10
    _write_json(launcher._json_path(stale, ".launch.json"), current)
    assert (
        launcher.main(
            ["_supervise", "--out-base", str(stale), "--run-id", "current-run"]
        )
        == 3
    )
    assert not launcher._json_path(stale, ".state.json").exists()
    assert not marker.exists()
    other = tmp_path / "other"
    other_launch = _launch_meta(clone, "launch-run")
    other_launch["deadline_epoch"] = time.time() - 10
    _write_pair(other, other_launch, {"run_id": "other-run"})
    assert launcher._replace_allowed(other)[0]
    other_launch["deadline_epoch"] = time.time() + 60
    _write_pair(other, other_launch, {"run_id": "other-run"})
    assert not launcher._replace_allowed(other)[0]
    unread = tmp_path / "unread"
    unread_launch = _launch_meta(clone)
    unread_launch["deadline_epoch"] = time.time() - 10
    _write_json(launcher._json_path(unread, ".launch.json"), unread_launch)
    launcher._json_path(unread, ".state.json").write_text("no-json", encoding="utf-8")
    assert not launcher._replace_allowed(unread)[0]
    missing_launch = tmp_path / "missing-launch"
    _write_json(launcher._json_path(missing_launch, ".state.json"), {"run_id": "x"})
    assert not launcher._replace_allowed(missing_launch)[0]


@win
def test_s07_real_identity_and_fail_closed(monkeypatch, tmp_path, limpieza):
    """S-07 validates exact FILETIME identity for live and dead processes.

    Before: a real 600-second Popen process supplies a measurable identity.
    During: alters FILETIME, terminates the process, and tests a failed probe.
    After: only the exact live identity is vivo; evaluate is 20 or 40 as required.
    """
    process = subprocess.Popen(
        _sleep_command(), creationflags=launcher.CREATE_NO_WINDOW
    )
    base = tmp_path / "suite"
    limpieza(base, (process,))
    creation = _hasta(lambda: launcher._creation_filetime(process.pid))
    assert launcher._probe(process.pid, creation) == "vivo"
    assert launcher._probe(process.pid, creation + 1) == "muerto"
    assert launcher._probe(process.pid, creation - 1) == "muerto"
    _kill_pid(process.pid)
    process.wait(timeout=10)
    assert launcher._probe(process.pid, creation) == "muerto"
    clone = tmp_path / "clone"
    clone.mkdir()
    launch = _launch_meta(clone)
    _write_pair(
        base,
        launch,
        {"run_id": "run-a", "pid": process.pid, "creation_filetime": creation + 1},
    )
    assert launcher.evaluate(base)["rc"] == 20
    monkeypatch.setattr(launcher, "_probe", lambda _pid, _stamp: "no_medido")
    assert launcher.evaluate(base)["rc"] == 40
    monkeypatch.undo()
    assert launcher._probe(4, 12345) != "vivo"


@win
def test_s07_access_denied_is_not_dead(monkeypatch):
    """S-07 distinguishes denied process access from an absent process.

    Before: the Win32 double reports OpenProcess failure and two error codes.
    During: probes the same valid identity twice.
    After: access denied is unknown and invalid-handle is dead.
    """
    errors = iter((5, 87))

    class CtypesDouble:
        """Expose the two Win32 last-error values used by the probe."""

        @staticmethod
        def get_last_error():
            """Return the next configured Win32 error."""
            return next(errors)

    class KernelDouble:
        """Make every process open fail without granting a false identity."""

        @staticmethod
        def OpenProcess(_access, _inherit, _pid):  # noqa: N802
            """Return the Win32 null handle."""
            return 0

    monkeypatch.setattr(
        launcher, "_process_api", lambda: (CtypesDouble, KernelDouble, object)
    )
    assert launcher._probe(1234, 5678) == "no_medido"
    assert launcher._probe(1234, 5678) == "muerto"


@win
def test_s08_rejects_live_child_lock_and_unmeasured_child(
    tmp_path, monkeypatch, limpieza, capsys
):
    """S-08 rejects active, child-live, lock-held, and child-unmeasured relaunches.

    Before: real Popen supervisors and a separate lock-holder process are available.
    During: repeats launches, kills supervisors, and corrupts only child identity.
    After: every unsafe replacement is rc 2; a released lock permits rc 0.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    calls, processes = popen_creador(monkeypatch)
    identities = []
    limpieza(base, processes, identities)
    assert _launch_fake(base, clone, _sleep_command()) == 0
    assert _launch_fake(base, clone, _sleep_command()) == 2
    assert len(calls) == 1
    state = _wait_state(base)
    identities.append((state["child_pid"], state["child_creation_filetime"]))
    _kill_pid(state["pid"], tree=False)
    assert _hasta(
        lambda: (
            launcher.evaluate(base) if launcher.evaluate(base)["rc"] == 20 else False
        )
    )
    capsys.readouterr()
    assert _launch_fake(base, clone, _sleep_command()) == 2
    assert str(state["child_pid"]) in capsys.readouterr().err
    state = launcher._read_json(launcher._json_path(base, ".state.json"))
    child_pid = state["child_pid"]
    child_creation = state["child_creation_filetime"]
    state["child_creation_filetime"] = True
    _write_json(launcher._json_path(base, ".state.json"), state)
    _kill_pid(child_pid)
    assert _hasta(lambda: launcher._probe(child_pid, child_creation) == "muerto")
    assert _launch_fake(base, clone, _sleep_command()) == 2
    lock_base = tmp_path / "locked"
    holder_code = "import sys,time; from pathlib import Path; sys.path.insert(0,sys.argv[1]); from scripts.flight import launch_suite_detached as l; h=l._open_lock(Path(sys.argv[2])); Path(sys.argv[3]).write_text('ready') if h is not None else None; time.sleep(600)"
    ready = tmp_path / "lock-ready"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            holder_code,
            str(Path(__file__).parents[2]),
            str(launcher._json_path(lock_base, ".lock")),
            str(ready),
        ]
    )
    limpieza(lock_base, (holder,))
    assert _hasta(ready.exists)
    assert _launch_fake(lock_base, clone, [sys.executable, "-c", "pass"]) == 2
    _kill_pid(holder.pid)
    holder.wait(timeout=10)
    assert launcher._json_path(lock_base, ".lock").exists()
    assert _launch_fake(lock_base, clone, [sys.executable, "-c", "pass"]) == 0


@win
def test_s09_path_environment_window_and_bare_command(tmp_path, monkeypatch, limpieza):
    """S-09 WMI preserves caller PATH and starts without a visible window.

    Before: WMI receives a PATH sentinel and a child probe writes Win32 window data.
    During: waits for a complete terminal state and reads the child's probe JSON.
    After: PATH matches exactly, no visible window exists, and launch JSON is minimal.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    probe = clone / "probe.json"
    sentinel_dir = tmp_path / "sentinel"
    sentinel_dir.mkdir()
    sentinel_path = str(sentinel_dir) + os.pathsep + os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", sentinel_path)
    monkeypatch.setenv("LAUNCH_SENTINEL", "secret-value")
    probe_code = (
        "import ctypes,json,os; from pathlib import Path; console=ctypes.windll.kernel32.GetConsoleWindow(); "
        "visible=bool(ctypes.windll.user32.IsWindowVisible(console)) if console else False; "
        f"Path({str(probe)!r}).write_text(json.dumps({{'path':os.environ.get('PATH'),'console':console,'visible':visible}}))"
    )
    wmi_base = tmp_path / "wmi"
    limpieza(wmi_base)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(wmi_base),
                "--",
                sys.executable,
                "-c",
                probe_code,
            ]
        )
        == 0
    )
    assert _hasta(lambda: launcher.evaluate(wmi_base)["rc"] == 10)
    probe_data = json.loads(probe.read_text(encoding="utf-8"))
    assert probe_data["path"] == sentinel_path
    assert probe_data["console"] == 0
    assert probe_data["visible"] is False
    launch_json = launcher._json_path(wmi_base, ".launch.json")
    launch_text = launch_json.read_text(encoding="utf-8")
    assert set(json.loads(launch_text)) == {
        "run_id",
        "launched_at",
        "deadline_epoch",
        "clone",
        "cmd",
        "path",
        "run_pytest_safe_manager",
    }
    assert "secret-value" not in launch_text


@win
def test_s09_environment_capture(monkeypatch, tmp_path):
    """S-09 captures child environment and creation flags through real logic.

    Before: Popen is replaced only to inspect the production arguments.
    During: _run_child receives a real launch command and writes final state.
    After: PATH is saved, three variables are absent, and no-window is selected.
    """
    captured = {}

    class FakeChild:
        """Provide a deterministic captured child."""

        pid = 123

        def wait(self):
            """Return an inocuous exit code."""
            return 0

    def fake_popen(command, **kwargs):
        """Capture production Popen parameters."""
        captured.update(kwargs)
        captured["command"] = command
        return FakeChild()

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(launcher, "_creation_filetime", lambda _pid: 456)
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "captured"
    launch = _launch_meta(clone)
    launch["cmd"] = [sys.executable, "-c", "pass"]
    state = {"run_id": "run-a", "pid": 1, "creation_filetime": 2}
    _write_json(launcher._json_path(base, ".state.json"), state)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", "sentinel")
    monkeypatch.setenv("PYTHONIOENCODING", "sentinel")
    monkeypatch.setenv("PYTHONUTF8", "sentinel")
    launcher._run_child(base, launch, state)
    assert captured["env"]["PATH"] == launch["path"]
    leaked = [
        name
        for name in ("AGENT_PROJECT_ROOT", "PYTHONIOENCODING", "PYTHONUTF8")
        if name in captured["env"]
    ]
    assert not leaked
    assert captured["creationflags"] == launcher.CREATE_NO_WINDOW


@win
def test_s09_bare_command_uses_saved_path(tmp_path, monkeypatch):
    """S-09 resolves a command found only in the saved caller PATH.

    Before: a temporary cmd file is outside the process current directory.
    During: _supervise resolves it through launch metadata and runs it real.
    After: supervisor exits 0, state code is 7, and check is 11.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    cmd_dir = tmp_path / "cmd"
    cmd_dir.mkdir()
    cmd_path = cmd_dir / "only-on-path.cmd"
    cmd_path.write_text("@echo off\r\nexit /b 7\r\n", encoding="ascii")
    base = tmp_path / "bare"
    launch = _launch_meta(clone, "bare-run")
    launch["cmd"] = [cmd_path.name]
    launch["path"] = str(cmd_dir)
    _write_json(launcher._json_path(base, ".launch.json"), launch)
    assert (
        launcher.main(["_supervise", "--out-base", str(base), "--run-id", "bare-run"])
        == 0
    )
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 11)
    state = launcher._read_json(launcher._json_path(base, ".state.json"))
    assert state["exit_code"] == 7
    assert launcher.main(["check", "--out-base", str(base)]) == 11


@win
def test_s10_wmi_handles_spaces_quotes_and_dots(tmp_path, limpieza):
    """S-10 keeps dotted output names under a quoted space path.

    Before: clone and output parent include spaces and a single quote.
    During: WMI launches a child that records its working directory.
    After: check is 10 and all companion names retain suite.v1.2 exactly.
    """
    root = tmp_path / "dir con 'espacio"
    clone = root / "clone"
    clone.mkdir(parents=True)
    base = root / "suite.v1.2"
    cwd_file = clone / "cwd.json"
    code = (
        f"from pathlib import Path; Path({str(cwd_file)!r}).write_text(str(Path.cwd()))"
    )
    limpieza(base)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(base),
                "--",
                sys.executable,
                "-c",
                code,
            ]
        )
        == 0
    )
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 10)
    assert (
        json.loads(
            launcher._json_path(base, ".state.json").read_text(encoding="utf-8")
        )["exit_code"]
        == 0
    )
    assert launcher._json_path(base, ".state.json").name == "suite.v1.2.state.json"
    assert launcher._json_path(base, ".launch.json").exists()
    assert cwd_file.exists()
    assert cwd_file.read_text(encoding="utf-8") == str(clone.resolve())


def test_s11_watch_alerts_once_and_resets_unknown(monkeypatch, tmp_path, capsys):
    """S-11 alerts once, keys runs uniquely, and resets unknown counts.

    Before: evaluate and alert invocation are replaced with deterministic sequences.
    During: calls watch repeatedly across terminal and unknown result sequences.
    After: only rc 20 invokes once, 40 needs three consecutive readings, and keys differ.
    """
    calls = []
    monkeypatch.setattr(
        launcher, "_invoke_alert", lambda argv: calls.append(argv) or (0, "", "")
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
    base = tmp_path / "suite"
    result = {
        "run_id": "abcdef123456",
        "rc": 20,
        "detalle": "hijo vivo pid=9",
        "child_status": "vivo",
        "child_pid": 9,
    }
    monkeypatch.setattr(launcher, "evaluate", lambda _base: result)
    args = type(
        "Args", (), {"interval": 0.01, "ops_dir": str(tmp_path), "out_base": str(base)}
    )()
    assert launcher._watch(args) == 20
    assert launcher._watch(args) == 20
    assert len(calls) == 1
    assert "su proceso hijo sigue vivo (pid 9)" in calls[0][-1]
    for code in (10, 11):
        terminal_base = tmp_path / f"terminal-{code}"
        monkeypatch.setattr(
            launcher,
            "evaluate",
            lambda _base, code=code: {"rc": code, "run_id": "x", "detalle": ""},
        )
        terminal_args = type(
            "Args",
            (),
            {
                "interval": 0.01,
                "ops_dir": str(tmp_path),
                "out_base": str(terminal_base),
            },
        )()
        assert launcher._watch(terminal_args) == code
    no_ops_args = type(
        "Args",
        (),
        {"interval": 0.01, "ops_dir": None, "out_base": str(tmp_path / "no-ops")},
    )()
    monkeypatch.setattr(launcher, "evaluate", lambda _base: result)
    assert launcher._watch(no_ops_args) == 20
    assert len(calls) == 1
    alert_base = tmp_path / "permission-alert"
    alert_path = launcher._json_path(alert_base, ".alert")
    original_open = Path.open

    def fail_alert_open(path, *args, **kwargs):
        """Fail only exclusive creation of the selected alert file."""
        if path == alert_path:
            raise PermissionError("blocked")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_alert_open)
    assert capsys.readouterr().err == ""
    launcher._record_alert(alert_base, result, tmp_path)
    assert len(calls) == 2
    assert "AVISO no se pudo crear alert" in capsys.readouterr().err
    sequence = iter([40, 40, 0, 40, 40, 10])
    monkeypatch.setattr(
        launcher,
        "evaluate",
        lambda _base: {"rc": next(sequence), "run_id": "x", "detalle": ""},
    )
    assert (
        launcher._watch(
            type(
                "Args",
                (),
                {"interval": 0.01, "ops_dir": None, "out_base": str(tmp_path / "seq")},
            )()
        )
        == 10
    )
    sequence = iter([40, 40, 40])
    monkeypatch.setattr(
        launcher,
        "evaluate",
        lambda _base: {"rc": next(sequence), "run_id": "x", "detalle": ""},
    )
    assert (
        launcher._watch(
            type(
                "Args",
                (),
                {"interval": 0.01, "ops_dir": None, "out_base": str(tmp_path / "seq2")},
            )()
        )
        == 40
    )
    first = launcher._alert_argv("aaaaaaaa1111", tmp_path, result)
    second = launcher._alert_argv("bbbbbbbb2222", tmp_path, result)
    assert first[first.index("--event") + 1] != second[second.index("--event") + 1]
    assert capsys.readouterr().err == launcher.UNWATCHED_NOTICE + "\n"


@win
def test_s11_launch_creates_watcher_after_state(
    monkeypatch, tmp_path, limpieza, capsys
):
    """S-11 creates watcher only after matching state and tolerates watcher failure.

    Before: fake creator starts the supervisor and records its calls.
    During: launches with ops-dir, then tests a watcher creation error and no ops-dir.
    After: watcher argv is correct, failure is rc 0 with visible stderr, and no-ops-dir is one call.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "suite"
    calls = []
    processes = []

    def create(argv, cwd):
        """Start supervisors but only record watcher argv after state exists."""
        if len(argv) > 2 and argv[2] == "watch":
            state = launcher._read_json(
                launcher._json_path(Path(argv[4]), ".state.json")
            )
            launch = launcher._read_json(
                launcher._json_path(Path(argv[4]), ".launch.json")
            )
            assert isinstance(state, dict) and state.get("run_id") == launch.get(
                "run_id"
            )
            calls.append((list(argv), Path(cwd), None))
            return 999999
        process = subprocess.Popen(
            argv, cwd=str(cwd), creationflags=launcher.CREATE_NO_WINDOW
        )
        processes.append(process)
        calls.append((list(argv), Path(cwd), process))
        return process.pid

    monkeypatch.setattr(launcher, "_create_detached", create)
    limpieza(base, processes)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(base),
                "--ops-dir",
                str(tmp_path),
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        == 0
    )
    assert len(calls) == 2
    assert calls[1][0] == launcher._watch_argv(base.resolve(), tmp_path.resolve())
    assert "VIGILANTE si" in capsys.readouterr().out
    plain_base = tmp_path / "watcher-none"
    limpieza(plain_base, processes)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(plain_base),
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        == 0
    )
    assert len(calls) == 3
    creator = launcher._create_detached
    count = [0]

    def fail_watcher(argv, cwd):
        """Start the supervisor and fail only the watcher creation."""
        count[0] += 1
        if count[0] == 2:
            raise launcher.DetachedError("blocked")
        return creator(argv, cwd)

    monkeypatch.setattr(
        launcher,
        "_create_detached",
        fail_watcher,
    )
    failed_base = tmp_path / "watcher-failed"
    limpieza(failed_base)
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(failed_base),
                "--ops-dir",
                str(tmp_path),
                "--",
                sys.executable,
                "-c",
                "pass",
            ]
        )
        == 0
    )
    output = capsys.readouterr()
    assert "VIGILANTE NO CREADO" in output.err
    assert "VIGILANTE no" in output.out


def _watch_239c(monkeypatch, tmp_path, readings, ops_dir, alert_rc=0):
    """Run _watch with deterministic c-13/c-14 collaborators.

    Before: ``readings`` contains the exact rc and run_id sequence to consume.
    During: replaces evaluation, sleeping, and alert invocation, then calls _watch.
    After: returns the watcher rc and every alert argv that was attempted.
    """
    calls = []
    sequence = iter(readings)
    monkeypatch.setattr(
        launcher,
        "evaluate",
        lambda _base: {
            "rc": (item := next(sequence))[0],
            "run_id": item[1],
            "detalle": "",
        },
    )
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        launcher,
        "_invoke_alert",
        lambda argv: calls.append(argv) or (alert_rc, "", ""),
    )
    args = type(
        "Args",
        (),
        {
            "interval": 0.01,
            "ops_dir": str(ops_dir) if ops_dir is not None else None,
            "out_base": str(tmp_path / "suite-239c"),
        },
    )()
    return launcher._watch(args), calls, Path(args.out_base)


def test_239c_c13_avisa_una_vez(monkeypatch, tmp_path, capsys):
    """c-13 emits one urgent unwatched alert and keeps the alert record absent.

    Before: three unknown readings include one valid run identifier.
    During: the watcher records the unwatched alert invocation.
    After: the exact event, level, phrase, absence of .alert, and rc are verified.
    """
    rc, calls, base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "abcdef123456"), (40, "abcdef123456"), (40, None)],
        tmp_path,
    )
    assert len(calls) == 1, f"c-13 cuantos avisos: {calls!r}"
    assert calls[0][calls[0].index("--event") + 1] == (
        "parada-suite-sin-vigilar-abcdef12"
    ), f"c-13 evento: {calls[0]!r}"
    assert calls[0][calls[0].index("--level") + 1] == "URGENTE", (
        f"c-13 nivel: {calls[0]!r}"
    )
    phrase = calls[0][calls[0].index("--what") + 1]
    assert phrase == "No puedo medir la suite desacoplada: dejo de vigilarla", (
        f"c-13 frase: {phrase!r}"
    )
    assert phrase.isascii() and "/" not in phrase and "\\" not in phrase, (
        f"c-13 frase ASCII sin rutas: {phrase!r}"
    )
    assert not launcher._json_path(base, ".alert").exists(), f"c-13 .alert: {base!r}"
    assert rc == 40, f"c-13 rc: {rc!r}"
    assert capsys.readouterr().err == "", "c-13 stderr: unexpected output"


def test_239c_c13_comms_alert_real(monkeypatch, tmp_path):
    """c-13 builds an unwatched alert accepted by real comms_alert.

    Before: three unknown readings produce one captured unwatched argv.
    During: executes that argv through the real helper in dry-run mode.
    After: the helper returns zero and exactly one alert was attempted.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "abcdef123456"), (40, "abcdef123456"), (40, None)],
        tmp_path,
    )
    assert len(calls) == 1, f"c-13 aviso real: {calls!r}"
    completed = subprocess.run(
        [sys.executable, *calls[0][1:], "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, f"c-13 comms_alert rc: {completed.returncode!r}"
    assert rc == 40, f"c-13 rc: {rc!r}"


def test_239c_c13_sin_run_id(monkeypatch, tmp_path):
    """c-13 uses the watcher pid when no non-empty run id was observed.

    Before: unknown readings carry None, an empty string, and a non-string value.
    During: the watcher reaches its third unknown reading.
    After: the event uses the current process pid as its stable key.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, None), (40, ""), (40, 7)],
        tmp_path,
    )
    event = calls[0][calls[0].index("--event") + 1]
    assert event == f"parada-suite-sin-vigilar-pid{os.getpid()}", (
        f"c-13 evento sin run_id: {event!r}"
    )
    assert rc == 40, f"c-13 rc sin run_id: {rc!r}"


def test_239c_c13_lecturas_intercaladas(monkeypatch, tmp_path):
    """c-13 resets unknown readings after a measurable result.

    Before: the sequence has two unknown readings, a live-suite result, then two unknowns.
    During: _watch consumes the sequence without reaching three consecutive unknowns.
    After: no unwatched alert is emitted and the terminal rc is returned.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "x"), (40, "x"), (0, "x"), (40, "x"), (40, "x"), (10, "x")],
        tmp_path,
    )
    assert len(calls) == 0, f"c-13 avisos intercalados: {calls!r}"
    assert rc == 10, f"c-13 rc intercalado: {rc!r}"


def test_239c_c13_muerta_solo_su_aviso(monkeypatch, tmp_path):
    """c-13 keeps the dead-suite alert distinct from the unwatched alert.

    Before: two unknown readings are followed by a dead-suite terminal result.
    During: _watch invokes the existing dead-run alert path once.
    After: only the dead-suite event appears and its terminal rc is preserved.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "abcdef123456"), (40, "abcdef123456"), (20, "abcdef123456")],
        tmp_path,
    )
    assert len(calls) == 1, f"c-13 aviso de muerta: {calls!r}"
    event = calls[0][calls[0].index("--event") + 1]
    assert event == "parada-suite-muerta-abcdef12", f"c-13 evento muerta: {event!r}"
    assert rc == 20, f"c-13 rc muerta: {rc!r}"


@pytest.mark.parametrize("alert_rc", (2, 127), ids=("2", "127"))
def test_239c_c14_rc_del_aviso(monkeypatch, tmp_path, alert_rc):
    """c-14 preserves rc 40 when alert delivery fails.

    Before: each case returns a non-zero alert rc from the invocation stub.
    During: _watch reaches three unknown readings and reports the delivery failure.
    After: both alert failures leave the watcher result at rc 40.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "abcdef123456"), (40, "abcdef123456"), (40, None)],
        tmp_path,
        alert_rc,
    )
    assert len(calls) == 1, f"c-14 avisos rc {alert_rc}: {calls!r}"
    assert rc == 40, f"c-14 rc watcher con aviso {alert_rc}: {rc!r}"


def test_239c_c14_sin_ops_dir(monkeypatch, tmp_path, capsys):
    """c-14 reports one local notice when no ops directory exists.

    Before: three unknown readings are watched without an ops directory.
    During: _watch uses the local no-measurement notice path.
    After: no alert is invoked, stderr is exactly one notice line, and rc is 40.
    """
    rc, calls, _base = _watch_239c(
        monkeypatch,
        tmp_path,
        [(40, "abcdef123456"), (40, "abcdef123456"), (40, None)],
        None,
    )
    assert len(calls) == 0, f"c-14 avisos sin ops-dir: {calls!r}"
    stderr_239c = capsys.readouterr().err
    assert stderr_239c == launcher.UNWATCHED_NOTICE + "\n", (
        "c-14 stderr sin ops-dir esperado: "
        + repr(launcher.UNWATCHED_NOTICE + "\n")
        + " visto: "
        + repr(stderr_239c)
    )
    assert rc == 40, f"c-14 rc sin ops-dir: {rc!r}"


def test_s12_alert_argv_real_dry_run(tmp_path):
    """S-12 validates the generated alert line against real comms_alert.

    Before: result carries a live child identity and a temporary ops directory.
    During: extracts the event from argv and executes the helper with dry-run.
    After: rc is 0, category is decision, and the phrase is ASCII and path-free.
    """
    from scripts.flight.comms_alert import presentation_category

    result = {"run_id": "12345678abcd", "child_status": "vivo", "child_pid": 9}
    argv = launcher._alert_argv(result["run_id"], tmp_path, result)
    event = argv[argv.index("--event") + 1]
    phrase = argv[argv.index("--what") + 1]
    assert presentation_category(event) == "decision"
    assert phrase.isascii() and len(phrase) < 160
    assert "/" not in phrase and "\\" not in phrase
    completed = subprocess.run(
        [sys.executable, *argv[1:], "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0


def test_s13_registry_real_citation(tmp_path):
    """S-13 verifies producer detection and exact citation resolution.

    Before: an untracked copy of the launcher is placed in a temporary git root.
    During: checks the real registry, removes the row, and resolves the remaining citation.
    After: registered detection is empty, removed detection finds the script, and citation is clean.
    """
    from scripts.flight.check_producer_registry import (
        detect_new_producers,
        load_registry,
        resolve_registry_citations,
    )

    motor = Path(__file__).parents[2]
    root = tmp_path / "repo"
    target = root / "scripts" / "flight"
    target.mkdir(parents=True)
    source = motor / "scripts" / "flight" / "launch_suite_detached.py"
    (target / source.name).write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    registry = load_registry(motor / ".agent" / "config" / "producer_registry.yaml")
    assert detect_new_producers(root, "HEAD", registry) == []
    entry = next(
        item
        for item in registry["productores"]
        if item.get("dueno") == "launch_suite_detached.py (WOT-2026-584a)"
    )
    assert resolve_registry_citations({"productores": [entry]}, motor) == ([], [])
    reduced = copy.deepcopy(registry)
    reduced["productores"] = [
        item for item in reduced["productores"] if item.get("dueno") != entry["dueno"]
    ]
    assert detect_new_producers(root, "HEAD", reduced) == [
        "productor nuevo sin registro: scripts/flight/launch_suite_detached.py"
    ]
    # git diff HEAD may fail before the first commit; ls-files --others still covers untracked files.


def test_extra_atomic_write(tmp_path, monkeypatch):
    """Extra atomic writes retry sharing failures and leave no temporary files."""
    path = tmp_path / "atomic.json"
    real_replace = os.replace
    count = [0]

    def replace_once(source, target):
        """Fail two replacements before delegating to the real atomic primitive."""
        count[0] += 1
        if count[0] < 3:
            raise PermissionError("busy")
        real_replace(source, target)

    monkeypatch.setattr(launcher.os, "replace", replace_once)
    launcher._write_json_atomic(path, {"ok": 1}, 1)
    assert count[0] == 3 and json.loads(path.read_text(encoding="utf-8")) == {"ok": 1}
    assert not list(tmp_path.glob(".*.tmp"))
    monkeypatch.setattr(launcher.os, "replace", real_replace)
    held = tmp_path / "held.json"
    held.write_text('{"old":1}', encoding="utf-8")
    holder = held.open("r", encoding="utf-8")
    release = threading.Timer(0.5, holder.close)
    release.start()
    launcher._write_json_atomic(held, {"new": 2}, 300)
    release.join(timeout=3)
    assert json.loads(held.read_text(encoding="utf-8")) == {"new": 2}


@win
def test_extra_missing_command(tmp_path, monkeypatch, limpieza):
    """Extra missing commands become exit_code 127 and check 11."""
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / "missing"
    calls, processes = popen_creador(monkeypatch)
    limpieza(base, processes)
    assert _launch_fake(base, clone, ["missing-command.exe"]) == 0
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 11)
    state = launcher._read_json(launcher._json_path(base, ".state.json"))
    assert state["exit_code"] == 127
    assert "cmd inexistente" in launcher._json_path(base, ".err").read_text(
        encoding="utf-8"
    )
    assert len(calls) == 1


@win
def test_extra_invalid_ops_dirs(tmp_path, monkeypatch):
    """Extra invalid ops directories reject before creator invocation."""
    clone = tmp_path / "clone"
    clone.mkdir()
    calls = []
    monkeypatch.setattr(
        launcher, "_create_detached", lambda argv, cwd: calls.append(argv) or 999999
    )
    for bad in ("relative", str(tmp_path / "absent"), r"\\server\share"):
        assert (
            launcher.main(
                [
                    "launch",
                    "--clone",
                    str(clone),
                    "--out-base",
                    str(tmp_path / "bad"),
                    "--ops-dir",
                    bad,
                    "--",
                    sys.executable,
                    "-c",
                    "pass",
                ]
            )
            == 2
        )
    assert calls == []


def test_extra_say_ascii(monkeypatch):
    """Extra _say escapes non-ASCII text for a cp1252-like stream."""

    class LatinStream:
        """Capture ASCII-safe output under a cp1252-like stream."""

        encoding = "cp1252"

        def __init__(self):
            self.value = ""

        def write(self, text):
            self.value += text.encode(self.encoding).decode(self.encoding)
            return len(text)

        def flush(self):
            return None

    stream = LatinStream()
    monkeypatch.setattr(launcher.sys, "stdout", stream)
    launcher._say("linea " + chr(0xF1))
    assert "\\xf1" in stream.value


@win
@pytest.mark.parametrize("caso", ["con_marca", "sin_marca"])
def test_160x_g1_wmi_carries_the_mark(caso, tmp_path, monkeypatch, capsys, limpieza):
    """G1 transports the caller mark through a real WMI launch.

    Before: WMI launches a harmless child with the mark present or absent in the caller.
    During: waits for the child JSON and reads the launch metadata.
    After: the child and launch file agree on the caller mark in both cases.
    """
    from scripts.check_manager_role_for_suite import MANAGER_MARK_ENV as GATE_MARK_ENV

    assert launcher.MANAGER_MARK_ENV == GATE_MARK_ENV == "RUN_PYTEST_SAFE_MANAGER"
    clone = tmp_path / "clone"
    clone.mkdir()
    probe = clone / "probe.json"
    base = tmp_path / "g1"
    limpieza(base)
    if caso == "con_marca":
        monkeypatch.setenv(launcher.MANAGER_MARK_ENV, "corte de prueba")
    else:
        monkeypatch.delenv(launcher.MANAGER_MARK_ENV, raising=False)
    probe_code = (
        "import json,os; from pathlib import Path; "
        f"Path({str(probe)!r}).write_text(json.dumps({{"
        f"'present': {launcher.MANAGER_MARK_ENV!r} in os.environ, "
        f"'value': os.environ.get({launcher.MANAGER_MARK_ENV!r})"
        "}), encoding='utf-8')"
    )
    assert (
        launcher.main(
            [
                "launch",
                "--clone",
                str(clone),
                "--out-base",
                str(base),
                "--",
                sys.executable,
                "-c",
                probe_code,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert _hasta(lambda: probe.exists())
    assert _hasta(lambda: launcher.evaluate(base)["rc"] == 10)
    probe_data = json.loads(probe.read_text(encoding="utf-8"))
    launch = launcher._read_json(launcher._json_path(base, ".launch.json"))
    assert isinstance(launch, dict)
    if caso == "con_marca":
        assert probe_data.get("present") is True
        assert probe_data.get("value") == "corte de prueba"
        assert launch.get("run_pytest_safe_manager") == "corte de prueba"
    else:
        assert probe_data.get("present") is False
        assert probe_data.get("value") is None
        assert launch.get("run_pytest_safe_manager") == ""


@pytest.mark.parametrize(
    "caso", ["gana_la_guardada", "vacia", "espacios", "no_texto", "sin_clave"]
)
def test_160x_g2_child_env(caso, monkeypatch):
    """G2 restores only a meaningful saved manager mark.

    Before: the supervisor has its own mark and launch metadata covers each saved value.
    During: builds the child environment through the production helper.
    After: the saved nonblank text wins and all other cases omit the mark.
    """
    monkeypatch.setenv(launcher.MANAGER_MARK_ENV, "del supervisor")
    launch = {"path": os.environ.get("PATH", "")}
    if caso == "gana_la_guardada":
        launch["run_pytest_safe_manager"] = " corte 1 "
    elif caso == "vacia":
        launch["run_pytest_safe_manager"] = ""
    elif caso == "espacios":
        launch["run_pytest_safe_manager"] = "   "
    elif caso == "no_texto":
        launch["run_pytest_safe_manager"] = 5
    environment = launcher._child_env(launch)
    mark = environment.get(launcher.MANAGER_MARK_ENV)
    if caso == "gana_la_guardada":
        assert mark == " corte 1 "
    else:
        assert mark is None


@win
@pytest.mark.parametrize("caso", ["sin_clave", "sin_path"])
def test_160x_g3_old_launch_file(caso, tmp_path, monkeypatch, capsys):
    """G3 keeps old launch files valid while retaining path validation.

    Before: a launch file contains a command that exits 7, with one legacy variant.
    During: _supervise validates and runs the launch metadata.
    After: the legacy file records 7, while a file without PATH is rejected at rc 3.
    """
    clone = tmp_path / "clone"
    clone.mkdir()
    base = tmp_path / f"g3-{caso}"
    launch = _launch_meta(clone, f"g3-{caso}")
    launch["cmd"] = [sys.executable, "-c", "raise SystemExit(7)"]
    monkeypatch.setenv(launcher.MANAGER_MARK_ENV, "del supervisor")
    if caso == "sin_clave":
        launch.pop("run_pytest_safe_manager", None)
        expected = 0
    else:
        launch.pop("path")
        launch["run_pytest_safe_manager"] = "corte de prueba"
        expected = 3
    _write_json(launcher._json_path(base, ".launch.json"), launch)
    assert launcher._supervisor_launch_valid(launch, launch.get("run_id")) is (
        caso == "sin_clave"
    )
    assert (
        launcher.main(
            ["_supervise", "--out-base", str(base), "--run-id", launch["run_id"]]
        )
        == expected
    )
    capsys.readouterr()
    if caso == "sin_clave":
        state = launcher._read_json(launcher._json_path(base, ".state.json"))
        assert isinstance(state, dict)
        assert state.get("exit_code") == 7
    else:
        assert not launcher._json_path(base, ".state.json").exists()
