"""Launch a detached suite and expose a small, checkable state machine.

Before: the caller has a valid clone, an output base, and a command to run.
During: launch writes launch metadata, starts a supervisor outside the caller
tree, records process identity, and optionally starts a death watcher.
After: ``check`` returns 0/10/11/20/40 for live, green, red, dead, or unknown;
``launch`` returns 0/1/2 and ``watch`` returns 10/11/20/40.

Example (markers from the sealed ticket):
    <python> scripts/flight/launch_suite_detached.py launch --clone <clone>
    --out-base <out-base> --ops-dir <flight-dir> -- <command>
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _datetime
import json
import math
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path


try:
    import msvcrt
except ImportError:  # pragma: no cover - platform dependent
    msvcrt = None


CREATE_NO_WINDOW = 0x08000000
_REPLACE_RETRY = 0.05
_READ_RETRY = 0.5
STATE_GRACE_SECONDS = 2.0


class DetachedError(Exception):
    """The detached process could not be created."""


def _say(message: str, error: bool = False) -> None:
    """Emit one ASCII line without assuming pythonw has a standard stream.

    Before: ``message`` is a single-line diagnostic.
    During: selects stdout or stderr only when that stream exists.
    After: emits the line when the selected stream is usable.
    """
    safe_message = message.encode("ascii", "backslashreplace").decode("ascii")
    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        print(safe_message, file=stream, flush=True)


def _utc_now() -> str:
    """Return the current UTC time with microseconds.

    Before: no input is required.
    During: obtains the clock in UTC.
    After: returns an ISO timestamp with an explicit UTC offset.
    """
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


def _json_path(out_base: Path, suffix: str) -> Path:
    """Append a launcher suffix without changing dotted output names.

    Before: ``out_base`` is the caller's extensionless base and ``suffix`` is
        one of the launcher suffixes.
    During: concatenates their textual forms.
    After: returns the exact companion path.
    """
    return Path(str(out_base) + suffix)


def _write_json_atomic(path: Path, data: dict, retry_seconds: float) -> None:
    """Write JSON through a same-directory temporary and replace with retries.

    Before: ``path.parent`` exists and ``data`` is JSON serializable.
    During: writes one temporary file and retries only Windows sharing errors.
    After: ``path`` contains the complete JSON or the original error is raised.
    """
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    deadline = time.monotonic() + retry_seconds
    try:
        payload = json.dumps(data, ensure_ascii=True, sort_keys=True) + "\n"
        temporary.write_text(payload, encoding="utf-8", newline="\n")
        while True:
            try:
                os.replace(temporary, path)
                return
            except PermissionError:  # noqa: PERF203
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_REPLACE_RETRY)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


MANAGER_MARK_ENV = "RUN_PYTEST_SAFE_MANAGER"


def _read_json(path: Path) -> dict | None:
    """Read a JSON object, tolerating a short Windows sharing window.

    Before: ``path`` may be absent, locked, malformed, or non-object JSON.
    During: retries sharing failures for at most about half a second.
    After: returns a dictionary or ``None`` for every unusable input.
    """
    deadline = time.monotonic() + _READ_RETRY
    while True:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if time.monotonic() >= deadline:
                return None
            time.sleep(_REPLACE_RETRY)
            continue
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
            return None
        return value if isinstance(value, dict) else None


def _process_api():
    """Build the Win32 process API bindings lazily.

    Before: the caller is running on Windows.
    During: imports ctypes inside the platform-specific function and sets all
        argument and result types needed by process identity probes.
    After: returns ``(ctypes, kernel32, FILETIME)``.
    """
    import ctypes

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_uint32),
            ("dwHighDateTime", ctypes.c_uint32),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return ctypes, kernel32, FILETIME


def _valid_identity(pid: object, filetime: object) -> bool:
    """Validate the two positive integer parts of a process identity.

    Before: values came from JSON or a caller.
    During: rejects booleans and non-positive values.
    After: returns whether both values are usable by the Win32 probe.
    """
    return (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and isinstance(filetime, int)
        and not isinstance(filetime, bool)
        and filetime > 0
    )


def _filetime_value(value) -> int:
    """Convert a FILETIME structure to its unsigned 100 ns integer.

    Before: ``value`` is a Win32 FILETIME structure.
    During: joins its high and low DWORD fields.
    After: returns the integer identity used in launcher state.
    """
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _creation_filetime(pid: object) -> int | None:
    """Read a process creation FILETIME, or return None on any probe failure.

    Before: ``pid`` is a candidate process id.
    During: opens with query access and reads creation time through Win32.
    After: returns the exact FILETIME integer, never a rounded timestamp.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or os.name != "nt":
        return None
    ctypes, kernel32, filetime_type = _process_api()
    handle = kernel32.OpenProcess(0x1000, 0, pid)
    if not handle:
        return None
    created = filetime_type()
    kernel = filetime_type()
    user = filetime_type()
    try:
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(kernel),
            ctypes.byref(user),
            ctypes.byref(user),
        )
        return _filetime_value(created) if ok else None
    finally:
        kernel32.CloseHandle(handle)


def _probe(pid: object, filetime: object) -> str:
    """Probe liveness and identity using PID plus exact creation FILETIME.

    Before: ``pid`` and ``filetime`` identify a process from state JSON.
    During: distinguishes access failure, PID recycling, exit, and liveness.
    After: returns exactly ``vivo``, ``muerto``, or ``no_medido``.
    """
    if not _valid_identity(pid, filetime) or os.name != "nt":
        return "no_medido"
    ctypes, kernel32, filetime_type = _process_api()
    handle = kernel32.OpenProcess(0x1000, 0, pid)
    if not handle:
        return "muerto" if ctypes.get_last_error() == 87 else "no_medido"
    created = filetime_type()
    kernel = filetime_type()
    user = filetime_type()
    exit_code = ctypes.c_uint32()
    try:
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(kernel),
            ctypes.byref(user),
            ctypes.byref(user),
        ):
            return "no_medido"
        if _filetime_value(created) != filetime:
            return "muerto"
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return "no_medido"
        return "vivo" if exit_code.value == 259 else "muerto"
    finally:
        kernel32.CloseHandle(handle)


def _parse_time(value: object) -> _datetime.datetime | None:
    """Parse an ISO timestamp and normalize it to UTC.

    Before: ``value`` may be an ISO string or malformed data.
    During: accepts a trailing Z and supplies UTC to a naive value.
    After: returns an aware UTC datetime or None.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = _datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_datetime.timezone.utc)
    return parsed.astimezone(_datetime.timezone.utc)


def _run_start(launch: dict) -> _datetime.datetime | None:
    """Return launch time truncated to the comparison precision.

    Before: ``launch`` is the decoded launch metadata.
    During: parses ``launched_at`` and drops microseconds.
    After: returns an aware UTC second boundary or None.
    """
    parsed = _parse_time(launch.get("launched_at"))
    return parsed.replace(microsecond=0) if parsed else None


def _cut_run(launch: dict) -> bool | None:
    """Determine whether the clone records a suite cut during this launch.

    Before: ``launch`` contains the clone and launch timestamp.
    During: reads last-run metadata and compares started time at second precision.
    After: returns True, False, or None for cut, not cut, or unreadable evidence.
    """
    clone = launch.get("clone")
    started_path = (
        Path(str(clone)) / ".agent" / "runtime" / "pytest-safe" / "last-run.json"
    )
    if not started_path.exists():
        return False
    record = _read_json(started_path)
    if record is None:
        return None
    if record.get("status") != "started":
        return False
    started = _parse_time(record.get("started_at"))
    launched = _run_start(launch)
    if started is None or launched is None:
        return None
    return started.replace(microsecond=0) >= launched


def _valid_exit(state: dict) -> tuple[bool, bool, int | None]:
    """Classify the optional exit_code field without coercing bad values.

    Before: ``state`` is decoded state JSON.
    During: keeps bool, null, and strings invalid when the key is present.
    After: returns ``(present, valid, integer_or_none)``.
    """
    if "exit_code" not in state:
        return False, True, None
    value = state.get("exit_code")
    valid = isinstance(value, int) and not isinstance(value, bool)
    return True, valid, value if valid else None


def _result(
    rc: int,
    verdict: str,
    run_id: object,
    detail: str,
    state: dict | None = None,
    child_status: str | None = None,
) -> dict:
    """Build the stable result object shared by check, launch, and watch.

    Before: the caller has already selected a return code and explanation.
    During: copies child identity fields when state has them.
    After: returns a complete result dictionary with rc, verdict, run id, and detail.
    """
    state = state or {}
    if child_status is None and "child_pid" in state:
        child_status = _child_status(state)
    return {
        "rc": rc,
        "veredicto": verdict,
        "run_id": run_id,
        "detalle": detail,
        "state": state,
        "child_pid": state.get("child_pid"),
        "child_creation_filetime": state.get("child_creation_filetime"),
        "child_status": child_status,
    }


def _child_detail(state: dict) -> str:
    """Describe the child identity after a dead supervisor.

    Before: ``state`` may contain child pid and creation FILETIME.
    During: probes the child only when both identity fields are valid.
    After: returns the required one-line child status.
    """
    pid = state.get("child_pid")
    status = _child_status(state)
    if pid is None:
        return "hijo sin registrar"
    if status == "vivo":
        return f"hijo vivo pid={pid}"
    if status == "no_medido":
        return f"hijo no medido pid={pid}"
    return "hijo muerto"


def _child_status(state: dict) -> str | None:
    """Probe a child identity while preserving missing and invalid states.

    Before: ``state`` may contain child pid and creation FILETIME.
    During: returns no status without a pid and no_medido for an incomplete identity.
    After: returns ``vivo``, ``muerto``, ``no_medido``, or None.
    """
    if "child_pid" not in state:
        return None
    pid = state.get("child_pid")
    creation = state.get("child_creation_filetime")
    if not _valid_identity(pid, creation):
        return "no_medido"
    return _probe(pid, creation)


def _evaluate_exit(launch: dict, state: dict, run_id: str) -> dict:
    """Evaluate a state containing an exit_code according to cut evidence.

    Before: launch and state share ``run_id`` and state has an exit_code key.
    During: validates the code, then consults last-run only for cut semantics.
    After: returns 10, 11, 20, or 40 with the required verdict.
    """
    present, valid, code = _valid_exit(state)
    if not present or not valid:
        return _result(40, "NO_MEDIDO", run_id, "exit_code invalido", state)
    cut = _cut_run(launch)
    if cut is None:
        rc = 11 if code != 0 else 40
        verdict = "TERMINADA_ROJA" if rc == 11 else "NO_MEDIDO"
        return _result(rc, verdict, run_id, "corrida cortada no determinable", state)
    if cut:
        rc = 20 if code != 0 else 40
        verdict = "MUERTA" if code != 0 else "NO_MEDIDO"
        return _result(rc, verdict, run_id, "corrida cortada", state)
    if code == 0:
        return _result(10, "TERMINADA_OK", run_id, "terminada correctamente", state)
    return _result(11, "TERMINADA_ROJA", run_id, f"exit_code={code}", state)


def evaluate(out_base: Path | str) -> dict:
    """Evaluate launch metadata and process state in the sealed order.

    Before: ``out_base`` names the companion launch and state files.
    During: checks metadata, exit code, then supervisor identity and child state.
    After: returns a result with rc, verdict, run id, detail, and child fields.
    """
    base = Path(out_base)
    launch = _read_json(_json_path(base, ".launch.json"))
    state = _read_json(_json_path(base, ".state.json"))
    if launch is None:
        return _result(40, "NO_MEDIDO", None, "launch o state ilegible", state)
    if state is None:
        return _result(
            40, "NO_MEDIDO", launch.get("run_id"), "launch o state ilegible", state
        )
    run_id = launch.get("run_id")
    if not isinstance(run_id, str) or state.get("run_id") != run_id:
        return _result(40, "NO_MEDIDO", run_id, "run_id no coincide", state)
    present, _, _ = _valid_exit(state)
    if present:
        return _evaluate_exit(launch, state, run_id)
    supervisor = _probe(state.get("pid"), state.get("creation_filetime"))
    if supervisor == "vivo":
        return _result(
            0, "VIVA", run_id, f"supervisor vivo pid={state.get('pid')}", state
        )
    if supervisor == "no_medido":
        return _result(40, "NO_MEDIDO", run_id, "supervisor no medido", state)
    refreshed = _read_json(_json_path(base, ".state.json"))
    if isinstance(refreshed, dict) and refreshed.get("run_id") == run_id:
        present, _, _ = _valid_exit(refreshed)
        if present:
            return _evaluate_exit(launch, refreshed, run_id)
        state = refreshed
    return _result(20, "MUERTA", run_id, _child_detail(state), state)


def _resolve_ops_dir(value: str | None) -> Path | None:
    """Resolve an ops directory through the canonical alert helper.

    Before: ``value`` is the optional CLI argument.
    During: imports comms_alert lazily from the motor root and delegates all checks.
    After: returns a canonical directory or raises a user-facing error.
    """
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from scripts.flight.comms_alert import OpsDirError, resolve_ops_dir

        return resolve_ops_dir(value, environ={})
    except (ImportError, OpsDirError, OSError, ValueError) as exc:
        raise DetachedError(str(exc)) from exc


def _open_lock(path: Path):
    """Open and take the byte-zero OS lock without truncating the lock file.

    Before: ``path`` is the companion lock path.
    During: opens without truncation and takes an exclusive non-blocking lock.
    After: returns an open handle, or None when another launch owns the lock.
    """
    if msvcrt is None:
        return None
    handle = None
    try:
        handle = path.open("a+b")
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        if handle is not None:
            handle.close()
        return None


def _close_lock(handle) -> None:
    """Release and close a launch lock handle.

    Before: ``handle`` was returned by ``_open_lock``.
    During: seeks to byte zero, unlocks, and closes while tolerating cleanup errors.
    After: the lock is no longer held by this process.
    """
    if handle is None:
        return
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        handle.close()


def _start_expired(launch: dict) -> bool:
    """Return whether a launch deadline passed its startup grace period.

    Before: ``launch`` may contain a numeric deadline.
    During: validates finiteness and compares wall time plus the shared grace.
    After: returns True only when replacement is permitted by elapsed startup time.
    """
    deadline = launch.get("deadline_epoch")
    return (
        isinstance(deadline, (int, float))
        and not isinstance(deadline, bool)
        and math.isfinite(deadline)
        and time.time() > deadline + STATE_GRACE_SECONDS
    )


def _replace_allowed(base: Path) -> tuple[bool, str]:
    """Decide whether old launcher artifacts may be replaced.

    Before: ``base`` is protected by its OS lock.
    During: distinguishes active, unknown, dead-with-child, and finished runs.
    After: returns ``(allowed, reason)`` without deleting any artifact.
    """
    launch_path = _json_path(base, ".launch.json")
    state_path = _json_path(base, ".state.json")
    launch_exists = launch_path.exists()
    state_exists = state_path.exists()
    if not launch_exists and not state_exists:
        return True, "sin corrida previa"
    if not launch_exists and state_exists:
        return False, "launch ausente con state presente"
    launch = _read_json(launch_path)
    if launch is None:
        return False, "corrida previa no medible"
    if not state_exists:
        return (
            (True, "plazo vencido sin estado")
            if _start_expired(launch)
            else (False, "corrida previa no medible")
        )
    state = _read_json(state_path)
    if state is None:
        return False, "state previo ilegible"
    if state.get("run_id") != launch.get("run_id"):
        return (
            (True, "state previo de otra corrida y plazo vencido")
            if _start_expired(launch)
            else (False, "run_id previo distinto")
        )
    result = evaluate(base)
    if result["rc"] == 0 or result["rc"] == 40:
        return False, "corrida previa activa o no medible"
    if result["rc"] == 20 and result.get("child_status") in {"vivo", "no_medido"}:
        return False, result["detalle"]
    return True, "corrida previa terminada"


def _remove_old_artifacts(base: Path) -> None:
    """Remove replaceable transient artifacts in the mandated order.

    Before: the launch lock is held and replacement has been accepted.
    During: removes state first, then alert, stdout, and stderr files.
    After: raises the first deletion error, leaving launch metadata untouched.
    """
    for suffix in (".state.json", ".alert", ".out", ".err"):
        path = _json_path(base, suffix)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def _pythonw_path() -> Path:
    """Return the pythonw sibling of the interpreter running this module.

    Before: the current interpreter path is available.
    During: replaces only the filename while preserving its directory.
    After: returns the detached interpreter path.
    """
    return Path(sys.executable).with_name("pythonw.exe")


def _create_detached(argv: list[str], cwd: Path) -> int:
    """Create a process with Win32_Process.Create and return its WMI pid.

    Before: ``argv`` is a complete command and ``cwd`` is an existing directory.
    During: passes command and directory as per-process environment data to a
        constant PowerShell command, without inheriting a console window.
    After: returns the WMI process id or raises ``DetachedError``.
    """
    if os.name != "nt":
        raise DetachedError("solo Windows admite Win32_Process.Create")
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    powershell = (
        Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    command = (
        "$ErrorActionPreference='Stop';"
        "$line=[Environment]::GetEnvironmentVariable('DETACHED_CREATE_LINE','Process');"
        "$dir=[Environment]::GetEnvironmentVariable('DETACHED_CREATE_DIR','Process');"
        "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{CommandLine=$line;CurrentDirectory=$dir};"
        "[Console]::Out.WriteLine([string]$r.ProcessId);"
        "[Console]::Out.WriteLine([string]$r.ReturnValue)"
    )
    environment = os.environ.copy()
    environment["DETACHED_CREATE_LINE"] = subprocess.list2cmdline(
        [str(item) for item in argv]
    )
    environment["DETACHED_CREATE_DIR"] = str(cwd)
    try:
        completed = subprocess.run(  # noqa: S603
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
            creationflags=CREATE_NO_WINDOW,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DetachedError(str(exc)) from exc
    error_tail = (completed.stderr or "")[-200:]
    if completed.returncode != 0:
        raise DetachedError(f"powershell rc={completed.returncode}: {error_tail}")
    values = completed.stdout.splitlines()
    try:
        pid = int(values[0].strip())
        return_value = int(values[1].strip())
    except (IndexError, ValueError) as exc:
        raise DetachedError(f"salida WMI ilegible: {error_tail}") from exc
    if pid <= 0 or return_value != 0:
        raise DetachedError(f"Win32_Process.Create ReturnValue={return_value}")
    return pid


def _default_command(clone: Path) -> list[str]:
    """Build the documented default suite command for a clone.

    Before: ``clone`` is an absolute clone directory.
    During: points at the clone virtualenv and safe runner.
    After: returns the command list without invoking it.
    """
    return [
        str(clone / ".venv" / "Scripts" / "python.exe"),
        "scripts/run_pytest_safe.py",
        "--level",
        "all",
    ]


def _wait_for_state(base: Path, run_id: str, deadline: float) -> dict | None:
    """Wait for a matching initial state until the launch grace period ends.

    Before: the supervisor has been requested and ``deadline`` is its start limit.
    During: polls every 100 ms through deadline plus two seconds.
    After: returns matching state JSON or None when it never appeared.
    """
    while time.time() <= deadline + STATE_GRACE_SECONDS:
        state = _read_json(_json_path(base, ".state.json"))
        if isinstance(state, dict) and state.get("run_id") == run_id:
            return state
        time.sleep(0.1)
    return None


def _watch_argv(base: Path, ops_dir: Path) -> list[str]:
    """Build the detached watcher command for a launch.

    Before: ``base`` and ``ops_dir`` are absolute paths.
    During: uses the sibling pythonw and this script in watch mode.
    After: returns the exact argv passed to the detached creator.
    """
    return [
        str(_pythonw_path()),
        str(Path(__file__).resolve()),
        "watch",
        "--out-base",
        str(base),
        "--ops-dir",
        str(ops_dir),
    ]


def _launch(args: argparse.Namespace) -> int:
    """Validate, lock, and start one detached supervisor.

    Before: argparse has supplied launch options and the command remainder.
    During: serializes replacement, waits for initial state, and optionally creates watch.
    After: returns 0 for launched, 1 for startup failure, or 2 for rejection/use.
    """
    if os.name != "nt":
        _say("launch requiere Windows", True)
        return 2
    if not math.isfinite(args.start_timeout) or args.start_timeout <= 0:
        _say("start-timeout debe ser finito y mayor que cero", True)
        return 2
    clone = Path(args.clone).resolve()
    base = Path(args.out_base).resolve()
    if not clone.is_dir() or not base.parent.is_dir():
        _say("clone u out-base no existe", True)
        return 2
    command = args.command or _default_command(clone)
    if not command:
        _say("cmd vacio", True)
        return 2
    try:
        ops_dir = _resolve_ops_dir(args.ops_dir) if args.ops_dir else None
    except DetachedError as exc:
        _say(f"ops-dir invalido: {exc}", True)
        return 2
    lock = _open_lock(_json_path(base, ".lock"))
    if lock is None:
        _say("out-base ocupado", True)
        return 2
    try:
        allowed, reason = _replace_allowed(base)
        if not allowed:
            _say(f"rechazado: {reason}", True)
            return 2
        return _launch_locked(base, clone, command, ops_dir, args.start_timeout)
    finally:
        _close_lock(lock)


def _launch_locked(
    base: Path,
    clone: Path,
    command: list[str],
    ops_dir: Path | None,
    timeout: float,
) -> int:
    """Perform the mutating part of launch while its lock is held.

    Before: validation and replacement decision already succeeded.
    During: clears old outputs, writes launch metadata, starts and confirms supervisor.
    After: returns the launch result and leaves artifacts for check/watch.
    """
    try:
        _remove_old_artifacts(base)
    except OSError as exc:
        _say(f"no se pueden borrar artefactos: {exc}", True)
        return 2
    run_id = uuid.uuid4().hex
    launch = {
        "run_id": run_id,
        "launched_at": _utc_now(),
        "deadline_epoch": time.time() + timeout,
        "clone": str(clone),
        "cmd": command,
        "path": os.environ.get("PATH", ""),
        "run_pytest_safe_manager": os.environ.get(MANAGER_MARK_ENV, ""),
    }
    launch_path = _json_path(base, ".launch.json")
    try:
        _write_json_atomic(launch_path, launch, 10)
        supervisor_argv = [
            str(_pythonw_path()),
            str(Path(__file__).resolve()),
            "_supervise",
            "--out-base",
            str(base),
            "--run-id",
            run_id,
        ]
        supervisor_pid = _create_detached(supervisor_argv, clone)
    except (DetachedError, OSError) as exc:
        _say(f"no se pudo crear supervisor: {exc}", True)
        return 1
    state = _wait_for_state(base, run_id, launch["deadline_epoch"])
    if state is None:
        _say(f"NO ARRANCO run_id={run_id} base={base}", True)
        return 1
    watcher = "no"
    if ops_dir is not None:
        try:
            _create_detached(_watch_argv(base, ops_dir), clone)
            watcher = "si"
        except (DetachedError, OSError) as exc:
            _say(f"VIGILANTE NO CREADO: {exc}", True)
    _say(f"LANZADA run_id={run_id}")
    _say(f"SUPERVISOR pid={supervisor_pid}")
    _say(f"BASE {base}")
    _say(f"VIGILANTE {watcher}")
    _say(f"COMANDO check --out-base {base}")
    return 0


def _supervise(args: argparse.Namespace) -> int:
    """Run the detached supervisor and persist the child result.

    Before: launch JSON identifies this supervisor and has not expired.
    During: records supervisor and child identities, redirects output, and waits.
    After: writes an integer exit_code and returns 0; stale launches return 3.
    """
    base = Path(args.out_base)
    launch = _read_json(_json_path(base, ".launch.json"))
    if not _supervisor_launch_valid(launch, args.run_id):
        return 3
    creation_filetime = _creation_filetime(os.getpid())
    if creation_filetime is None:
        return 3
    state = {
        "run_id": args.run_id,
        "pid": os.getpid(),
        "creation_filetime": creation_filetime,
    }
    try:
        _write_json_atomic(_json_path(base, ".state.json"), state, 10)
    except OSError:
        return 3
    return _run_child(base, launch, state)


def _supervisor_launch_valid(launch: dict | None, run_id: str) -> bool:
    """Check launch identity and deadline before a supervisor does any work.

    Before: ``launch`` is decoded metadata or None.
    During: verifies run id, clone, command, path, and strict deadline.
    After: returns whether launching the child is permitted.
    """
    if not isinstance(launch, dict) or launch.get("run_id") != run_id:
        return False
    deadline = launch.get("deadline_epoch")
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(deadline)
        or time.time() > deadline
    ):
        return False
    return (
        isinstance(launch.get("clone"), str)
        and isinstance(launch.get("cmd"), list)
        and isinstance(launch.get("path"), str)
    )


def _child_command(launch: dict) -> list[str] | None:
    """Resolve a bare child executable using the caller's saved PATH.

    Before: launch metadata has a list command and saved PATH.
    During: resolves only a command without a directory component.
    After: returns a runnable list or None when no executable is discoverable.
    """
    command = launch.get("cmd")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) for item in command)
    ):
        return None
    resolved = list(command)
    if not os.path.dirname(resolved[0]):
        found = shutil.which(resolved[0], path=launch.get("path"))
        if found is None:
            return None
        resolved[0] = found
    return resolved


def _child_env(launch: dict) -> dict[str, str]:
    """Build the child environment with saved PATH and manager mark.

    Before: launch metadata has a saved PATH and may have a saved manager mark.
    During: copies the environment, removes session-only variables and the
        inherited manager mark, then restores only the saved mark when nonblank.
    After: returns an environment suitable for the inocuous detached child.
    """
    environment = os.environ.copy()
    environment["PATH"] = str(launch.get("path", ""))
    for name in ("AGENT_PROJECT_ROOT", "PYTHONIOENCODING", "PYTHONUTF8"):
        environment.pop(name, None)
    environment.pop(MANAGER_MARK_ENV, None)
    saved_mark = launch.get("run_pytest_safe_manager")
    if isinstance(saved_mark, str) and saved_mark.strip():
        environment[MANAGER_MARK_ENV] = saved_mark
    return environment


def _finish_state(base: Path, state: dict, code: int) -> None:
    """Persist the final integer exit code and finish time.

    Before: ``state`` is the current supervisor state.
    During: adds only completion fields and uses the atomic state writer.
    After: final state is written or the write error propagates.
    """
    state["exit_code"] = int(code)
    state["finished_at"] = _utc_now()
    _write_json_atomic(_json_path(base, ".state.json"), state, 60)


def _write_child_error(base: Path, message: str) -> None:
    """Best-effort write a child startup cause to the stderr companion.

    Before: child creation failed and ``message`` is a short exception string.
    During: writes UTF-8 bytes when the companion can be opened.
    After: never raises because the final state is more important than diagnostics.
    """
    with contextlib.suppress(OSError):
        _json_path(base, ".err").write_text(message + "\n", encoding="utf-8")


def _run_child(base: Path, launch: dict, state: dict) -> int:
    """Create, wait for, and finalize the detached child process.

    Before: initial supervisor state is already atomic on disk.
    During: opens output files, starts the command with no console, and waits.
    After: records exit_code 127 on startup failure or the child's real code.
    """
    command = _child_command(launch)
    if command is None:
        _write_child_error(base, "cmd inexistente")
        _finish_state(base, state, 127)
        return 0
    out_path = _json_path(base, ".out")
    err_path = _json_path(base, ".err")
    try:
        with out_path.open("wb") as out, err_path.open("wb") as err:
            child = subprocess.Popen(  # noqa: S603
                command,
                cwd=launch["clone"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                shell=False,
                env=_child_env(launch),
                creationflags=CREATE_NO_WINDOW,
            )
            state["child_pid"] = child.pid
            state["child_creation_filetime"] = _creation_filetime(child.pid)
            with contextlib.suppress(OSError):
                _write_json_atomic(_json_path(base, ".state.json"), state, 10)
            code = child.wait()
    except (OSError, ValueError) as exc:
        _write_child_error(base, str(exc))
        code = 127
    _finish_state(base, state, code)
    return 0


def _alert_argv(run_id: str, ops_dir: Path, result: dict) -> list[str]:
    """Build the unique comms_alert invocation for one dead run.

    Before: ``run_id`` identifies the run, ``ops_dir`` is canonical, and result
        contains the child detail.
    During: creates the parada key and an ASCII phrase without paths.
    After: returns a complete argv accepted by comms_alert.py.
    """
    child_status = result.get("child_status")
    child_pid = result.get("child_pid")
    if child_status == "vivo" and isinstance(child_pid, int):
        phrase = (
            "La suite desacoplada murio sin terminar; su proceso hijo sigue vivo "
            f"(pid {child_pid})"
        )
    else:
        phrase = "La suite desacoplada murio sin terminar"
    return [
        str(Path(sys.executable).with_name("python.exe")),
        str(Path(__file__).resolve().with_name("comms_alert.py")),
        "--ops-dir",
        str(ops_dir),
        "--event",
        f"parada-suite-muerta-{run_id[:8]}",
        "--level",
        "URGENTE",
        "--what",
        phrase[:159],
    ]


def _invoke_alert(argv: list[str]) -> tuple[int, str, str]:
    """Invoke comms_alert with bounded lifetime and captured output.

    Before: ``argv`` came from ``_alert_argv``.
    During: runs the alert helper without a console window and handles timeout.
    After: returns ``(rc, stdout, stderr)`` even when invocation fails.
    """
    try:
        completed = subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        return 124, str(exc.stdout or ""), str(exc.stderr or "")
    except OSError as exc:
        return 127, "", str(exc)


def _record_alert(base: Path, result: dict, ops_dir: Path) -> None:
    """Create at most one alert record for a dead run.

    Before: watch has a result with rc 20 and a validated ops directory.
    During: claims the alert path exclusively, invokes comms_alert once, and
        records command outputs including failures.
    After: an existing alert prevents all future invocations.
    """
    run_id = result.get("run_id")
    argv = _alert_argv(str(run_id), ops_dir, result)
    alert_path = _json_path(base, ".alert")
    try:
        with alert_path.open("x", encoding="utf-8"):
            pass
    except FileExistsError:
        return
    except OSError as exc:
        _invoke_alert(argv)
        _say(f"AVISO no se pudo crear alert: {exc}", True)
        return
    code, stdout, stderr = _invoke_alert(argv)
    payload = {
        "run_id": run_id,
        "argv": argv,
        "rc": code,
        "stdout": stdout,
        "stderr": stderr,
    }
    with contextlib.suppress(OSError):
        alert_path.write_text(
            json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n",
            encoding="utf-8",
        )


UNWATCHED_NOTICE = (
    "NO_MEDIDO: dejo de vigilar la suite desacoplada; no hay ops-dir para avisar"
)


def _unwatched_argv(run_id: str | None, ops_dir: Path) -> list[str]:
    """Build the comms_alert invocation for an unwatched suite.

    Before: ``run_id`` may identify the last observed run and ``ops_dir`` is canonical.
    During: starts from the standard alert arguments and replaces event and message.
    After: returns one urgent, path-free invocation for the unwatched condition.
    """
    argv = _alert_argv("", ops_dir, {})
    key = run_id[:8] if run_id else f"pid{os.getpid()}"
    argv[argv.index("--event") + 1] = f"parada-suite-sin-vigilar-{key}"
    argv[argv.index("--what") + 1] = (
        "No puedo medir la suite desacoplada: dejo de vigilarla"
    )
    return argv


def _warn_unwatched(run_id: str | None, ops_dir: Path | None) -> None:
    """Warn once when the watcher cannot measure the detached suite.

    Before: the watcher has reached three consecutive unknown readings.
    During: reports locally without an ops directory or invokes the alert helper once.
    After: the warning is emitted and no alert record is created.
    """
    if ops_dir is None:
        _say(UNWATCHED_NOTICE, True)
        return
    code, _stdout, _stderr = _invoke_alert(_unwatched_argv(run_id, ops_dir))
    if code != 0:
        _say(f"AVISO no se pudo enviar alerta sin vigilar: rc {code}", True)


def _watch(args: argparse.Namespace) -> int:
    """Poll evaluate until a terminal verdict or three unknown readings.

    Before: argparse supplied a positive interval and output base.
    During: polls terminal states, suppresses repeated unknowns, and alerts on death or no measurement.
    After: returns 10, 11, 20, or 40 according to the observed state.
    """
    if not math.isfinite(args.interval) or args.interval <= 0:
        _say("interval debe ser finito y mayor que cero", True)
        return 2
    try:
        ops_dir = _resolve_ops_dir(args.ops_dir) if args.ops_dir else None
    except DetachedError as exc:
        _say(f"ops-dir invalido: {exc}", True)
        return 2
    unknown = 0
    last_run_id: str | None = None
    while True:
        result = evaluate(Path(args.out_base))
        rc = result["rc"]
        if isinstance(result.get("run_id"), str) and result["run_id"]:
            last_run_id = result["run_id"]
        if rc in (10, 11, 20):
            if rc == 20 and ops_dir is not None:
                _record_alert(Path(args.out_base), result, ops_dir)
            return rc
        if rc == 40:
            unknown += 1
            if unknown >= 3:
                _warn_unwatched(last_run_id, ops_dir)
                return 40
        else:
            unknown = 0
        time.sleep(args.interval)


def _parser(command: str) -> argparse.ArgumentParser:
    """Create the parser for one launcher subcommand.

    Before: ``command`` is one supported command name.
    During: declares only options valid for that command.
    After: returns an argparse parser whose usage errors exit with code 2.
    """
    parser = argparse.ArgumentParser(prog=f"launch_suite_detached.py {command}")
    if command == "launch":
        parser.add_argument("--clone", required=True)
        parser.add_argument("--out-base", required=True)
        parser.add_argument("--ops-dir")
        parser.add_argument("--start-timeout", type=float, default=60.0)
    elif command == "check":
        parser.add_argument("--out-base", required=True)
    elif command == "watch":
        parser.add_argument("--out-base", required=True)
        parser.add_argument("--interval", type=float, default=30.0)
        parser.add_argument("--ops-dir")
    else:
        parser.add_argument("--out-base", required=True)
        parser.add_argument("--run-id", required=True)
    return parser


def _parse_main(argv: list[str]) -> tuple[str, argparse.Namespace]:
    """Split the first command separator before argparse sees arguments.

    Before: ``argv`` starts with launch, check, watch, or _supervise.
    During: removes the first ``--`` and stores its remainder as launch command.
    After: returns command name and parsed namespace.
    """
    if not argv or argv[0] not in {"launch", "check", "watch", "_supervise"}:
        _parser("launch").error("subcomando requerido")
    command = argv[0]
    separator = argv.index("--") if "--" in argv else len(argv)
    parser = _parser(command)
    args = parser.parse_args(argv[1:separator])
    args.command = argv[separator + 1 :] if command == "launch" else []
    return command, args


def main(argv: list[str] | None = None) -> int:
    """Dispatch the CLI without importing platform-specific modules eagerly.

    Before: ``argv`` is optional command-line data.
    During: parses the first separator and invokes the selected operation.
    After: returns the operation's integer rc, while argparse owns usage errors.
    """
    command, args = _parse_main(list(sys.argv[1:] if argv is None else argv))
    if command == "launch":
        return _launch(args)
    if command == "check":
        result = evaluate(Path(args.out_base))
        _say(f"{result['veredicto']} run_id={result.get('run_id')} {result['detalle']}")
        return result["rc"]
    if command == "watch":
        return _watch(args)
    return _supervise(args)


if __name__ == "__main__":
    raise SystemExit(main())
