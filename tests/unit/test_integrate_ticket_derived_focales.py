"""WOT-2026-428a: `integrate_ticket.integrate()` ejecuta como gate, antes de
`_finish`, los focales que `suite_preflight.py` deriva del diff del ticket
(tests del diff, importadores AST, consumo textual no-.py bajo `.agent/` y
citas del registro de productores) sobre el arbol RESULTANTE (ff: el
candidato; cherry-pick: HEAD con los commits aplicados), nunca sobre el HEAD
actual de `motor_root`.

Sin mocks de Git: repos reales por test (motor + worktree candidato +
destino), igual que `test_integrate_ticket.py`, de donde se reutilizan
`_world`/`_non_ff_world`/`_commit`/`_git`. Cubre K-233 (agents.json),
K-234 (importador/productor) y las filas i-01..i-05 de la matriz P29 de la
    ficha. La admision del turno compartido queda aislada por prueba y se cubren
    tambien las negativas, restauracion y retirada exigidas por i-07..i-21.
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(_MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOTOR_ROOT))

from scripts import run_pytest_safe as runner  # noqa: E402
from scripts.flight import (  # noqa: E402
    integrate_ticket as it,
    suite_preflight as sp,
    verify_user_authorization as vua,
)

from tests.unit.test_integrate_ticket import (  # noqa: E402
    TICKET,
    WRAPPER,
    _commit,
    _git,
    _non_ff_world,
    _write_default_gitleaks_config,
    _write_family_evidence,
)


_RUNNER_COORDINATION_GLOBALS = (
    "PROJECT_ROOT",
    "CROSS_WORKTREE_LOCK_FILE",
    "CROSS_WORKTREE_LOCK_DIR",
    "RELEVO_LOCK_FILE",
    "RELEVO_SUITE_MUTEX",
    "CROSS_WORKTREE_ADMISSION_JSONL",
)


def _agent_runtime(motor: Path) -> Path:
    """Create and return the isolated common coordination directory."""
    runtime = motor / ".git" / "agent-runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime


@pytest.fixture(autouse=True)
def _isolate_runner_coordination(tmp_path, monkeypatch):
    """Keep every derived-focal test away from real pytest coordination files."""
    isolated = tmp_path / "turno-aislado"
    isolated.mkdir(parents=True, exist_ok=True)
    values = {
        "PROJECT_ROOT": isolated,
        "CROSS_WORKTREE_LOCK_FILE": isolated / "pytest-canonical.lock",
        "CROSS_WORKTREE_LOCK_DIR": isolated,
        "RELEVO_LOCK_FILE": isolated / "relevo.lock",
        "RELEVO_SUITE_MUTEX": isolated / "relevo_suite.mutex",
        "CROSS_WORKTREE_ADMISSION_JSONL": isolated / "admission.jsonl",
    }
    for name in _RUNNER_COORDINATION_GLOBALS:
        monkeypatch.setattr(runner, name, values[name])


@pytest.fixture(autouse=True)
def _stub_ticket_gitleaks_for_derived_focales_tests(monkeypatch):
    """Aisla estos tests del binario y de la configuracion Gitleaks reales."""
    monkeypatch.setattr(
        it,
        "ticket_window_gitleaks_gate",
        lambda *_args, **_kwargs: vua.Decision(True, "gitleaks-clean"),
        raising=False,
    )


@pytest.fixture(autouse=True)
def _short_tempdir_for_resultant_tree_checkout(monkeypatch):
    """`tests/conftest.py::_project_temp_environment` redirige TEMP/TMP/TMPDIR y
    `tempfile.tempdir` a `tests/sandbox/test_runtime/session_<pid>` (hermetico,
    pero >53 chars) para TODA la sesion de pytest. `_resultant_tree_checkout`
    exige un checkout de prefijo corto (WOT-2026-109d); fuera de pytest (uso
    real, `integrate_ticket.py` como subproceso) `tempfile.gettempdir()` ya es
    corto. Restauramos ese valor real solo para la duracion de cada test de
    este fichero, sin tocar la sandboxing de los demas.
    """
    from tests.conftest import REAL_SYSTEM_TEMP

    real_temp = str(REAL_SYSTEM_TEMP)
    monkeypatch.setattr(tempfile, "tempdir", real_temp)
    monkeypatch.setenv("TEMP", real_temp)
    monkeypatch.setenv("TMP", real_temp)
    monkeypatch.setenv("TMPDIR", real_temp)


def _minimal_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "T")
    return repo


def _process_is_alive(pid: int) -> bool:
    """Probe a child process without sending a signal on Windows."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 259
    finally:
        kernel32.CloseHandle(handle)


@contextmanager
def _live_holder():
    """Yield a real sleeping process and always terminate and reap it."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def _write_holder_lock(
    motor: Path,
    process: subprocess.Popen,
    *,
    worktree: Path,
    level="all",
) -> Path:
    """Write a canonical lock payload owned by a live process."""
    lock = _agent_runtime(motor) / "pytest-canonical.lock"
    resolved_worktree = str(worktree.resolve())
    lock.write_text(
        json.dumps(
            {
                "pid": process.pid,
                "started_at": "2026-12-24T00:00:00+00:00",
                "cwd": resolved_worktree,
                "worktree": resolved_worktree,
                "level": level,
                "mode": "unit",
            }
        ),
        encoding="utf-8",
    )
    return lock


def _spy_run_candidates(monkeypatch, calls, result=None):
    """Spy on candidate execution while returning a structured runner result."""
    original_result = result or {"status": "green", "first_red": None}

    def _capture(_root, candidates, **_kwargs):
        calls.append(list(candidates))
        return original_result

    monkeypatch.setattr(sp, "_run_candidates", _capture)
    return _capture


def _candidate_test(content: str | None = None):
    """Return the standard green test-file candidate change for D3."""
    body = content or "def test_sentinel():\n    assert True\n"
    return ("tests/unit/test_diff_428a.py", body, f"{TICKET}: test nuevo verde")


def _world_after_file_change(
    tmp_path: Path,
    *,
    extra_base_files: dict[str, str],
    old_path: str,
    new_path: str | None = None,
) -> object:
    """Create a non-fast-forward fixture and commit a delete or rename.

    Before: the base fixture tracks ``extra_base_files`` and the candidate has
        the ordinary two ticket commits with family evidence for its tip.
    During: delete ``old_path`` or move it to ``new_path`` in the candidate,
        commit with the ticket subject, and refresh evidence for that tip.
    After: return the fixture world with ``tip`` set to the history-changing
        candidate commit and the motor branch untouched.
    """
    world = _non_ff_world(tmp_path, extra_base_files=extra_base_files)
    if new_path is None:
        _git(world.cand, "rm", "--", old_path)
    else:
        _git(world.cand, "mv", "--", old_path, new_path)
    _git(world.cand, "commit", "-q", "-m", f"{TICKET}: cambia {old_path}")
    world.tip = _git(world.cand, "rev-parse", "HEAD")
    _write_family_evidence(
        world.destino,
        world.tip,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )
    return world


def _assert_only_fixture_worktrees(repo: Path) -> None:
    """Assert that only the repository and its candidate fixture are linked.

    Before: the test repository has one candidate worktree in addition to its
    main checkout.
    During: inspect porcelain worktree records and count their entries.
    After: fail unless exactly those two fixture worktrees are present.
    """
    porcelain = _git(repo, "worktree", "list", "--porcelain")
    entries = [line for line in porcelain.splitlines() if line.startswith("worktree ")]
    assert len(entries) == 2, entries


def _assert_nothing_integrated(w, head_before: str) -> None:
    """Assert that a blocked integration changed neither Git nor receipts."""
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


class _Clock586d:
    """Injected clock for the runner's turn wait; no test really sleeps.

    Before: installed as ``runner.time`` with no wait recorded.
    During: a wait of one second or more is recorded, moves ``monotonic`` by
        that much and calls ``on_wait``; the mutex's short retries cost nothing.
    After: ``waits`` holds every long wait; anything else is the real ``time``.
    """

    def __init__(self, on_wait=None) -> None:
        self.now = 100.0
        self.waits: list[float] = []
        self._on_wait = on_wait

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if seconds < 1.0:
            return
        self.waits.append(seconds)
        self.now += seconds
        if self._on_wait is not None:
            self._on_wait()


def _wait_586d(monkeypatch, on_wait=None) -> _Clock586d:
    """Give the gate a 15-second turn wait measured by an injected clock."""
    clock = _Clock586d(on_wait)
    monkeypatch.setattr(it, "DERIVED_FOCALES_TURN_WAIT_SECONDS", 15)
    monkeypatch.setattr(runner, "time", clock)
    return clock


@contextmanager
def _releasing_holder(signal_path: Path, lock_path: Path, released_path: Path):
    """Yield a real process that releases its own lock after a signal."""
    code = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "signal_path, lock_path, released_path = map(Path, sys.argv[1:])\n"
        "while not signal_path.exists():\n"
        "    time.sleep(0.05)\n"
        "time.sleep(1)\n"
        "lock_path.unlink()\n"
        "tmp_path = released_path.with_name(released_path.name + '.tmp')\n"
        "tmp_path.write_text(str(time.time()), encoding='ascii')\n"
        "os.replace(tmp_path, released_path)\n"
        "time.sleep(120)\n"
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(signal_path),
            str(lock_path),
            str(released_path),
        ]
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


# --- i-01/i-02/i-05: fuente diff (test nuevo en el diff) ------------------


def test_t01_diff_source_green_candidate_allows_integrate(tmp_path):
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_diff_428a.py",
            "def test_sentinel():\n    assert True\n",
            f"{TICKET}: test nuevo verde",
        ),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert any("tests/unit/test_diff_428a.py::test_sentinel" in line for line in lines)
    assert _git(w.motor, "rev-parse", "HEAD") == w.tip
    _assert_only_fixture_worktrees(w.motor)


def test_t02_diff_source_red_candidate_blocks_without_merge_or_receipt(tmp_path):
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_diff_428a.py",
            "def test_sentinel():\n    assert False\n",
            f"{TICKET}: test nuevo rojo",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert any("focal" in line.lower() for line in lines), lines
    assert any("tests/unit/test_diff_428a.py::test_sentinel" in line for line in lines)
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


# --- i-03: K-233, consumo textual de un no-.py (agents.json) --------------


def test_t03_non_py_consumer_green_allows_integrate(tmp_path):
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            ".agent/config/agents.json": '{"k": 1}\n',
            "tests/unit/test_agents_428a.py": (
                "# consumo textual: agents.json\n"
                "def test_consumer():\n    assert True\n"
            ),
        },
        candidate_change=(
            ".agent/config/agents.json",
            '{"k": 2}\n',
            f"{TICKET}: cambia agents.json (consumidor verde)",
        ),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    _assert_only_fixture_worktrees(w.motor)


def test_t04_non_py_consumer_red_blocks_integrate_k233(tmp_path):
    """Reproduce la clase de 4f20d812d -> 3d8546c27 (K-233, BITACORA:1393)."""
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            ".agent/config/agents.json": '{"k": 1}\n',
            "tests/unit/test_agents_428a.py": (
                "# consumo textual: agents.json\n"
                "def test_consumer():\n    assert False\n"
            ),
        },
        candidate_change=(
            ".agent/config/agents.json",
            '{"k": 2}\n',
            f"{TICKET}: cambia agents.json (consumidor rojo)",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


# --- i-04: importadores AST (K-234) ---------------------------------------


def test_t05_importer_red_blocks_integrate_and_proves_resultant_tree_k234(tmp_path):
    """Si el gate probase el HEAD en vez del candidato, `doble` seguiria
    siendo correcto y esto pasaria en verde por error: prueba la ventana
    RESULTANTE (ff), no solo la deteccion de importadores."""
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "tests/unit/test_importer_428a.py": (
                "from lib.calc import doble\n\n\n"
                "def test_doble():\n    assert doble(2) == 4\n"
            ),
        },
        candidate_change=(
            "lib/calc.py",
            "def doble(x):\n    return x * 3\n",
            f"{TICKET}: rompe doble",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


def test_t14_gate_executes_exactly_derived_candidates_not_entire_suite(
    tmp_path, monkeypatch
):
    captured: list[str] = []

    def _capture(_root, candidates, **_kwargs):
        captured.extend(candidates)
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _capture)
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "tests/unit/test_importer_428a.py": (
                "from lib.calc import doble\n\n\n"
                "def test_doble():\n    assert doble(2) == 4\n"
            ),
            "tests/unit/test_unrelated_428a.py": (
                "def test_unrelated():\n    assert True\n"
            ),
        },
        candidate_change=(
            "lib/calc.py",
            "def doble(x):\n    return x * 3\n",
            f"{TICKET}: mide solo focal derivado",
        ),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert captured == ["tests/unit/test_importer_428a.py::test_doble"]


def _popen_waiting_for_child(
    pid_path: Path, received: list[float | None]
) -> type[subprocess.Popen]:
    """Build a Popen whose focal deadline starts once the child has spoken.

    Before: ``pid_path`` names the file the candidate writes with its child's
        pid, and ``received`` is an empty list for the budget it is given.
    During: subclass the ``subprocess.Popen`` in force, so the isolation that
        ``conftest.py`` installs in a parallel run stays in place. Only the
        process running ``test_timeout_428a.py`` waits, in its first
        ``communicate``, until that file exists; it fails at once if the
        process dies or came without a budget of at most two seconds.
    After: the real ``communicate`` runs with the budget the program passed, so
        a slow start of the machine no longer counts against it.
    """

    class _ChildSpokeFirst(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            command = " ".join(map(str, self.args))
            if not received and "test_timeout_428a.py" in command:
                received.append(timeout)
                assert timeout is not None and timeout <= 2, f"tope recibido: {timeout}"
                limit = time.monotonic() + 300
                while not pid_path.exists():
                    assert self.poll() is None, "el candidato acabo antes de hablar"
                    assert time.monotonic() < limit, "el candidato no hablo en 300 s"
                    time.sleep(0.01)
            return super().communicate(input, timeout)

    return _ChildSpokeFirst


def test_t15_timeout_kills_focal_process_descendants_and_names_unfinished(
    tmp_path, monkeypatch
):
    """The deadline kills the whole focal tree, however loaded the machine is.

    Before: the candidate starts a child that would write ``acabo`` in 120 s.
    During: the two-second budget starts counting once the child's pid is known.
    After: rc 2, the unfinished focal is named, there is no receipt, the child
        is dead and it never got to write ``acabo``.
    """
    child_pid_path = tmp_path / "focal-child.pid"
    finished_path = tmp_path / "acabo"
    monkeypatch.setenv("WOT428A_CHILD_PID", str(child_pid_path))
    monkeypatch.setenv("WOT428A_CHILD_DONE", str(finished_path))
    monkeypatch.setattr(it, "DERIVED_FOCALES_TIMEOUT_SECONDS", 2.0)
    received: list[float | None] = []
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_timeout_428a.py",
            (
                "import os\n"
                "import subprocess\n"
                "import sys\n"
                "import time\n"
                "from pathlib import Path\n\n\n"
                "def test_timeout_tree():\n"
                "    child = subprocess.Popen([sys.executable, '-c', "
                "'import os, pathlib, time; time.sleep(120); "
                'pathlib.Path(os.environ["WOT428A_CHILD_DONE"]).touch()\'])\n'
                "    pid_path = Path(os.environ['WOT428A_CHILD_PID'])\n"
                "    partial = pid_path.with_suffix('.parcial')\n"
                "    partial.write_text(str(child.pid), encoding='ascii')\n"
                "    os.replace(partial, pid_path)\n"
                "    time.sleep(120)\n"
            ),
            f"{TICKET}: limita el arbol de procesos del gate",
        ),
    )
    monkeypatch.setattr(
        subprocess, "Popen", _popen_waiting_for_child(child_pid_path, received)
    )
    child_pid = None
    try:
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2, lines
        assert any("Focales sin terminar" in line for line in lines), lines
        assert len(received) == 1, received
        child_pid = int(child_pid_path.read_text(encoding="ascii"))
        assert not _process_is_alive(child_pid), (
            "el mutante que solo mata el proceso directo deja vivo al descendiente"
        )
        assert not finished_path.exists(), "la puerta espero a que el hijo acabara"
        assert not (w.destino / it.RECEIPTS_REL).exists()
    finally:
        if child_pid is None and child_pid_path.exists():
            child_pid = int(child_pid_path.read_text(encoding="ascii"))
        if child_pid is not None and _process_is_alive(child_pid):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(child_pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                os.kill(child_pid, signal.SIGKILL)


def test_t06_producer_citation_red_blocks_integrate_k234(tmp_path):
    registry = (
        "productores:\n"
        '  - ruta_o_patron: "herramienta/productor.py"\n'
        '    script_linea: "tests/unit/test_check_producer_registry.py:1"\n'
    )
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            ".agent/config/producer_registry.yaml": registry,
            "herramienta/productor.py": "VALOR = 1\n",
            "tests/unit/test_check_producer_registry.py": (
                "def test_registro():\n    assert False\n"
            ),
        },
        candidate_change=(
            "herramienta/productor.py",
            "VALOR = 2\n",
            f"{TICKET}: cambia productor citado",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 1, lines
    assert any("test_check_producer_registry" in line for line in lines), lines
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


# --- i-05: union vacia y fuente obligatoria ilegible ----------------------


def test_t07_empty_union_integrates_without_invoking_pytest(tmp_path, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("pytest no debe invocarse con 0 focales derivados")

    monkeypatch.setattr(sp, "_run_candidates", _boom)
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "docs/fuente.md",
            "# fuente cambiada sin focales\n",
            f"{TICKET}: cambio sin focales derivados",
        ),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    assert any("0 focales derivados" in line for line in lines), lines
    _assert_only_fixture_worktrees(w.motor)


def test_t13_worktree_cleanup_survives_an_unexpected_exception_mid_gate(
    tmp_path, monkeypatch
):
    """ "se interrumpe": una excepcion inesperada DENTRO del gate (no un rojo
    de pytest, sino un fallo del propio mecanismo) no debe dejar el worktree
    temporal registrado; el `finally` de `_ticket_window_focales_gate` debe
    limpiar incluso cuando la excepcion se propaga hacia integrate()."""

    def _boom(*_args, **_kwargs):
        raise RuntimeError("interrupcion simulada durante la ejecucion de focales")

    monkeypatch.setattr(sp, "_run_candidates", _boom)
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_diff_428a.py",
            "def test_sentinel():\n    assert True\n",
            f"{TICKET}: fuerza candidatos no vacios",
        ),
    )
    with pytest.raises(RuntimeError, match="interrupcion simulada"):
        it.integrate(TICKET, "candidate", w.destino, w.motor)
    _assert_only_fixture_worktrees(w.motor)
    assert not (w.destino / it.RECEIPTS_REL).exists()


def test_t08_illegible_producer_registry_is_no_verificable_fail_closed(tmp_path):
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            ".agent/config/producer_registry.yaml",
            "productores: 5\n",
            f"{TICKET}: corrompe el registro de productores",
        ),
    )
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2, lines
    assert any("NO VERIFICABLE" in line for line in lines), lines
    assert _git(w.motor, "rev-parse", "HEAD") == head_before
    assert not (w.destino / it.RECEIPTS_REL).exists()
    _assert_only_fixture_worktrees(w.motor)


# --- AGENT_PROJECT_ROOT no debe filtrarse al subproceso de pytest ---------


def test_t12_agent_project_root_env_does_not_leak_into_derived_focal_run(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(tmp_path / "ruta-ajena-sin-relacion"))
    w = _non_ff_world(
        tmp_path,
        candidate_change=(
            "tests/unit/test_diff_428a.py",
            (
                "import os\n\n\n"
                "def test_no_agent_project_root():\n"
                "    assert os.environ.get('AGENT_PROJECT_ROOT') is None\n"
            ),
            f"{TICKET}: detecta fuga de AGENT_PROJECT_ROOT",
        ),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    _assert_only_fixture_worktrees(w.motor)


# --- `_resultant_tree_checkout`: arbol RESULTANTE, nunca el HEAD en vivo --


def test_t09_resultant_tree_checkout_ff_uses_candidate_not_head(tmp_path):
    repo = _minimal_repo(tmp_path)
    _commit(repo, "marker.txt", "head\n", "base")
    head = _git(repo, "rev-parse", "HEAD")
    cand_wt = tmp_path / "cand"
    _git(repo, "worktree", "add", "-q", "-b", "candidate", str(cand_wt))
    cand = _commit(cand_wt, "marker.txt", "cand\n", "candidate change")

    path, lines = it._resultant_tree_checkout(repo, "integrate", head, cand, None)
    try:
        assert path is not None, lines
        assert (path / "marker.txt").read_text(encoding="utf-8") == "cand\n"
    finally:
        if path is not None:
            _git(repo, "worktree", "remove", "--force", str(path))


def test_t10_resultant_tree_checkout_cherry_pick_applies_onto_head(tmp_path):
    repo = _minimal_repo(tmp_path)
    _commit(repo, "base.txt", "base\n", "base")
    merge_base = _git(repo, "rev-parse", "HEAD")
    cand_wt = tmp_path / "cand"
    _git(repo, "worktree", "add", "-q", "-b", "candidate", str(cand_wt))
    cand = _commit(cand_wt, "cand_only.txt", "candidate\n", "candidate change")
    head = _commit(repo, "flight_only.txt", "present\n", "flight-only change")

    path, lines = it._resultant_tree_checkout(
        repo, "cherry-pick", head, cand, merge_base
    )
    try:
        assert path is not None, lines
        assert (path / "flight_only.txt").read_text(encoding="utf-8") == "present\n"
        assert (path / "cand_only.txt").read_text(encoding="utf-8") == "candidate\n"
    finally:
        if path is not None:
            _git(repo, "worktree", "remove", "--force", str(path))


def test_t11_resultant_tree_checkout_cherry_pick_conflict_returns_none_and_cleans_up(
    tmp_path,
):
    repo = _minimal_repo(tmp_path)
    _commit(repo, "shared.txt", "linea 1\nlinea 2\nlinea 3\n", "base")
    merge_base = _git(repo, "rev-parse", "HEAD")
    cand_wt = tmp_path / "cand"
    _git(repo, "worktree", "add", "-q", "-b", "candidate", str(cand_wt))
    cand = _commit(
        cand_wt, "shared.txt", "linea 1\nCANDIDATO\nlinea 3\n", "candidate change"
    )
    head = _commit(
        repo, "shared.txt", "linea 1\nVUELO\nlinea 3\n", "flight change conflictivo"
    )

    path, lines = it._resultant_tree_checkout(
        repo, "cherry-pick", head, cand, merge_base
    )
    assert path is None
    assert lines and lines[0].startswith("FAIL"), lines
    _assert_only_fixture_worktrees(repo)


@pytest.mark.parametrize("limit, expected_rc", [(4, 1), (5, 0)], ids=["rojo", "verde"])
def test_i01_cherry_pick_runs_on_resultant_tree(
    tmp_path, monkeypatch, limit, expected_rc
):
    """i-01 ejecuta el cherry-pick sobre el arbol resultante, no sobre HEAD."""
    test_body = (
        "from lib.a import A\n"
        "from lib.b import B\n\n"
        "def test_resultant_sum():\n"
        "    assert A + B < int(__import__('os').environ['WOT428A_LIMIT'])\n"
    )
    w = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/a.py": "A = 1\n",
            "lib/b.py": "B = 1\n",
            "tests/unit/test_resultant_428a.py": test_body,
        },
        candidate_change=("lib/b.py", "B = 2\n", f"{TICKET}: cambia b"),
        flight_change=("lib/a.py", "A = 2\n", "cambia a en el vuelo"),
    )
    monkeypatch.setenv("WOT428A_LIMIT", str(limit))
    head_before = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, cherry_pick=True)
    assert rc == expected_rc, lines
    if expected_rc == 1:
        _assert_nothing_integrated(w, head_before)
    else:
        assert _git(w.motor, "rev-parse", "HEAD") != head_before
        assert (w.destino / it.RECEIPTS_REL).exists()


def test_i06_attest_skips_gate_and_turn(tmp_path, monkeypatch):
    """i-06 attest no ejecuta la puerta focal ni solicita turno."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    _git(w.motor, "merge", "--ff-only", "candidate")
    gate_calls = []
    turn_calls = []
    monkeypatch.setattr(
        it, "_ticket_window_focales_gate", lambda *a: gate_calls.append(a)
    )
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda *a, **k: turn_calls.append((a, k)),
    )
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor, attest=True)
    assert rc == 0, lines
    assert gate_calls == []
    assert turn_calls == []


def test_i07_no_candidates_never_asks_for_turn(tmp_path, monkeypatch):
    """i-07 no solicita turno ni ejecuta pytest cuando solo cambia documentación."""
    w = _non_ff_world(
        tmp_path,
        candidate_change=("docs/fuente.md", "# solo docs\n", f"{TICKET}: docs"),
    )
    other = tmp_path / "otro-arbol"
    other.mkdir()
    with _live_holder() as holder:
        lock = _write_holder_lock(w.motor, holder, worktree=other)
        before = lock.read_bytes()
        ensure_calls = []
        run_calls = []
        monkeypatch.setattr(
            runner,
            "ensure_cross_worktree_slot",
            lambda *a, **k: ensure_calls.append((a, k)),
        )
        _spy_run_candidates(monkeypatch, run_calls)
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 0, lines
        assert lines.count("OK 0 focales derivados") == 1
        assert ensure_calls == []
        assert run_calls == []
        assert lock.read_bytes() == before
        lock.unlink(missing_ok=True)


def test_i09_foreign_holder_timeout_blocks(tmp_path, monkeypatch):
    """i-09 un titular ajeno vivo y timeout bloquea sin lanzar focales."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    other = tmp_path / "otro-arbol"
    other.mkdir()
    monkeypatch.setattr(it, "DERIVED_FOCALES_TURN_WAIT_SECONDS", 2)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    with _live_holder() as holder:
        lock = _write_holder_lock(w.motor, holder, worktree=other, level="all")
        before = lock.read_bytes()
        head = _git(w.motor, "rev-parse", "HEAD")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2
        assert lines[0] == (
            f"NO VERIFICABLE turno de pytest no concedido en 2s: titular "
            f"pid={holder.pid} arbol={other.resolve()} nivel=all"
        )
        assert calls == []
        _assert_nothing_integrated(w, head)
        assert lock.read_bytes() == before
        lock.unlink(missing_ok=True)


def test_i10_holder_in_flight_tree_also_waits(tmp_path, monkeypatch):
    """i-10 un titular que declara el motor también es ajeno al checkout temporal."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    monkeypatch.setattr(it, "DERIVED_FOCALES_TURN_WAIT_SECONDS", 2)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    with _live_holder() as holder:
        lock = _write_holder_lock(w.motor, holder, worktree=w.motor, level="all")
        before = lock.read_bytes()
        head = _git(w.motor, "rev-parse", "HEAD")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2
        assert lines[0] == (
            f"NO VERIFICABLE turno de pytest no concedido en 2s: titular "
            f"pid={holder.pid} arbol={w.motor.resolve()} nivel=all"
        )
        assert calls == []
        _assert_nothing_integrated(w, head)
        assert lock.read_bytes() == before
        lock.unlink(missing_ok=True)


def test_i11_holder_releases_in_time(tmp_path, monkeypatch):
    """i-11 espera a que el titular suelte y ejecuta después de su liberación."""
    signal_path = tmp_path / "release.signal"
    released_path = tmp_path / "released.at"
    observed_path = tmp_path / "observed.at"
    body = (
        "import os, time\n"
        "from pathlib import Path\n"
        "Path(os.environ['WOT428A_OBSERVED']).write_text(str(time.time()), encoding='ascii')\n"
        "def test_after_release():\n    assert True\n"
    )
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test(body))
    monkeypatch.setenv("WOT428A_OBSERVED", str(observed_path))
    monkeypatch.setattr(it, "DERIVED_FOCALES_TURN_WAIT_SECONDS", 6)
    lock = _agent_runtime(w.motor) / "pytest-canonical.lock"
    original = runner.ensure_cross_worktree_slot

    def _signal_then_ensure(*args, **kwargs):
        signal_path.write_text("go", encoding="ascii")
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, "ensure_cross_worktree_slot", _signal_then_ensure)
    with _releasing_holder(signal_path, lock, released_path) as holder:
        _write_holder_lock(w.motor, holder, worktree=tmp_path / "otro-arbol")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert holder.poll() is None
    assert rc == 0, lines
    assert observed_path.exists() and released_path.exists()
    assert float(observed_path.read_text()) > float(released_path.read_text())
    assert (w.destino / it.RECEIPTS_REL).exists()


def test_i12_relevo_in_progress_blocks(tmp_path, monkeypatch):
    """i-12 un relevo de coordinadora que no acaba en plazo bloquea sin ejecutar."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    clock = _wait_586d(monkeypatch)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    with _live_holder() as holder:
        relevo = _agent_runtime(w.motor) / "relevo.lock"
        relevo.write_text(
            json.dumps(
                {
                    "pid": holder.pid,
                    "started_at": "2026-12-24T00:00:00+00:00",
                    "phase": "traspaso",
                }
            ),
            encoding="utf-8",
        )
        head = _git(w.motor, "rev-parse", "HEAD")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2
        assert lines[0] == (
            "NO VERIFICABLE turno de pytest no concedido: relevo de coordinadora "
            f"en curso (pid={holder.pid} fase=traspaso)"
        )
        assert clock.waits == [10.0, 5.0]
        assert calls == []
        _assert_nothing_integrated(w, head)
        assert relevo.exists()
        relevo.unlink(missing_ok=True)


def test_586d_gate_goes_on_when_the_handoff_ends_in_time(tmp_path, monkeypatch):
    """The gate waits for a handoff and integrates once it is over.

    Before: a live process holds the handoff marker of the toy motor.
    During: the injected clock removes the marker in the first wait, inside the
        15-second limit, and the gate asks for its turn again.
    After: rc 0 after exactly one wait; the candidates ran once, without the
        marker, and the receipt exists.
    """
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    relevo = _agent_runtime(w.motor) / "relevo.lock"
    clock = _wait_586d(monkeypatch, on_wait=relevo.unlink)
    marker_seen = []

    def _run(_root, _candidates, **_kwargs):
        marker_seen.append(relevo.exists())
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _run)
    with _live_holder() as holder:
        relevo.write_text(
            json.dumps(
                {
                    "pid": holder.pid,
                    "started_at": "2026-12-24T00:00:00+00:00",
                    "phase": "traspaso",
                }
            ),
            encoding="utf-8",
        )
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert holder.poll() is None
    assert clock.waits == [10.0], lines
    assert rc == 0, lines
    assert marker_seen == [False]
    assert (w.destino / it.RECEIPTS_REL).exists()


def test_i13_busy_mutex_blocks(tmp_path, monkeypatch):
    """i-13 un mutex ocupado todo el plazo bloquea sin borrar el mutex ajeno."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    clock = _wait_586d(monkeypatch)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    with _live_holder() as holder:
        mutex = _agent_runtime(w.motor) / "relevo_suite.mutex"
        mutex.write_text(
            json.dumps({"pid": holder.pid, "started_at": "2026-12-24T00:00:00+00:00"}),
            encoding="utf-8",
        )
        head = _git(w.motor, "rev-parse", "HEAD")
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == 2
        assert lines[0] == (
            "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado"
        )
        assert clock.waits == [10.0, 5.0]
        assert calls == []
        _assert_nothing_integrated(w, head)
        assert mutex.exists()
        mutex.unlink(missing_ok=True)


def test_i13_rc_none_without_acquired_blocks(tmp_path, monkeypatch):
    """i-13 solo acquired=True concede el turno aunque rc sea None."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda *args, **kwargs: (
            None,
            runner.CrossWorktreeLockResult(acquired=False),
        ),
    )
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert lines[0] == (
        "NO VERIFICABLE turno de pytest no concedido: respuesta sin turno (rc=None)"
    )
    assert calls == []
    _assert_nothing_integrated(w, head)


@pytest.mark.parametrize(
    "kind, expected_rc",
    [("verde", 0), ("rojo", 1), ("timeout", 2), ("excepcion", None)],
    ids=["verde", "rojo", "timeout", "excepcion"],
)
def test_i14_own_turn_is_always_released(tmp_path, monkeypatch, kind, expected_rc):
    """i-14 libera el turno propio en verde, rojo, timeout y excepción."""
    results = {
        "verde": {"status": "green", "first_red": None},
        "rojo": {"status": "red", "first_red": "x"},
        "timeout": {
            "status": "timeout",
            "first_red": None,
            "budget_exceeded_after": [],
        },
    }
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    seen = []

    def _run(_root, _candidates, **_kwargs):
        lock = w.motor / ".git" / "agent-runtime" / "pytest-canonical.lock"
        assert lock.exists()
        seen.append(True)
        if kind == "excepcion":
            raise RuntimeError("i14")
        return results[kind]

    monkeypatch.setattr(sp, "_run_candidates", _run)
    if kind == "excepcion":
        with pytest.raises(RuntimeError, match="i14"):
            it.integrate(TICKET, "candidate", w.destino, w.motor)
    else:
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        assert rc == expected_rc, lines
    assert seen == [True]
    assert not (w.motor / ".git" / "agent-runtime" / "pytest-canonical.lock").exists()


def test_i15_turn_lives_in_motor_repo(tmp_path, monkeypatch):
    """i-15 guarda turno y admisión en el motor aunque AGENT_PROJECT_ROOT sea otro."""
    other = _minimal_repo(tmp_path)
    _commit(other, "README.md", "other\n", "other init")
    copied = tmp_path / "copied-lock.json"
    own_root = tmp_path / "own-root.txt"
    body = (
        "import json, os, subprocess\n"
        "from pathlib import Path\n"
        "common = subprocess.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], capture_output=True, text=True, check=True).stdout.strip()\n"
        "lock = Path(common) / 'agent-runtime' / 'pytest-canonical.lock'\n"
        "Path(os.environ['WOT428A_COPIED']).write_text(lock.read_text(), encoding='utf-8')\n"
        "Path(os.environ['WOT428A_ROOT']).write_text(str(Path.cwd().resolve()), encoding='utf-8')\n"
        "def test_turn_location():\n    assert True\n"
    )
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test(body))
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(other))
    monkeypatch.setenv("WOT428A_COPIED", str(copied))
    monkeypatch.setenv("WOT428A_ROOT", str(own_root))
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 0, lines
    payload = json.loads(copied.read_text(encoding="utf-8"))
    assert payload["worktree"] == own_root.read_text(encoding="utf-8")
    assert payload["level"] == "unit"
    assert payload["pid"] == os.getpid()
    admissions = (
        w.motor
        / ".agent"
        / "runtime"
        / "pytest-safe"
        / "cross_worktree_admission.jsonl"
    )
    rows = [json.loads(line) for line in admissions.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["outcome"] == "adquirido"
    forbidden = {
        "agent-runtime",
        "pytest-canonical.lock",
        "relevo.lock",
        "relevo_suite.mutex",
        "cross_worktree_admission.jsonl",
    }
    assert not any(path.name in forbidden for path in other.rglob("*"))
    isolated = tmp_path / "turno-aislado"
    assert list(isolated.rglob("*")) == []


@pytest.mark.parametrize(
    "kind", ["verde", "rechazo", "excepcion"], ids=["verde", "rechazo", "excepcion"]
)
def test_i16_globals_are_restored(tmp_path, monkeypatch, kind):
    """i-16 restaura por identidad las seis globales tras cada salida."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    before = {name: getattr(runner, name) for name in _RUNNER_COORDINATION_GLOBALS}
    process = None
    relevo = _agent_runtime(w.motor) / "relevo.lock"
    try:
        if kind == "rechazo":
            clock = _wait_586d(monkeypatch)
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(120)"]
            )
            relevo.write_text(
                json.dumps(
                    {
                        "pid": process.pid,
                        "started_at": "2026-12-24T00:00:00+00:00",
                        "phase": "traspaso",
                    }
                ),
                encoding="utf-8",
            )
        elif kind == "excepcion":
            monkeypatch.setattr(
                sp,
                "_run_candidates",
                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("i16")),
            )
        if kind == "excepcion":
            with pytest.raises(RuntimeError, match="i16"):
                it.integrate(TICKET, "candidate", w.destino, w.motor)
        else:
            rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
            if kind == "verde":
                assert rc == 0, lines
            else:
                assert rc == 2, lines
                assert clock.waits == [10.0, 5.0]
    finally:
        if process is not None:
            process.kill()
            process.wait()
        relevo.unlink(missing_ok=True)
    for name, value in before.items():
        assert getattr(runner, name) is value


def test_i17_unresolved_common_dir_blocks(tmp_path, monkeypatch):
    """i-17 prueba el cerrojo de cola y luego la puerta de turno."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    ensure_calls = []
    monkeypatch.setattr(
        runner,
        "_resolve_coordination_git_root",
        lambda root: (None, Path(root).resolve()),
    )
    monkeypatch.setattr(
        runner,
        "ensure_cross_worktree_slot",
        lambda *a, **k: ensure_calls.append((a, k)),
    )
    head = _git(w.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert lines[0] == (
        "NO VERIFICABLE cerrojo de la cola de pytest no comprobable: carpeta comun de Git no resuelta"
    )
    assert calls == []
    assert ensure_calls == []
    _assert_nothing_integrated(w, head)

    monkeypatch.setattr(it, "_queue_refusal", lambda *a: None)
    rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
    assert rc == 2
    assert lines[0].startswith(
        "NO VERIFICABLE turno de pytest no pedido: carpeta comun de git no resuelta para "
    )
    assert calls == []
    assert ensure_calls == []
    _assert_nothing_integrated(w, head)


@pytest.mark.parametrize("variant", ["head-ff", "head-cherry-pick", "arbol-sucio"])
def test_i18_motor_changed_during_gate_blocks(tmp_path, monkeypatch, variant):
    """i-18 un HEAD o arbol cambiado durante la puerta bloquea la integración."""
    w = _non_ff_world(
        tmp_path,
        candidate_change=_candidate_test(),
        flight_change=("flight.txt", "flight\n", "cambio del vuelo")
        if variant == "head-cherry-pick"
        else None,
    )
    mode_cherry = variant == "head-cherry-pick"
    left_head = []

    def _move_motor(_root, _candidates, **_kwargs):
        if variant == "arbol-sucio":
            (w.motor / "README.md").write_text("dirty\n", encoding="utf-8")
        else:
            _commit(w.motor, "during.txt", "during\n", "movimiento durante gate")
        left_head.append(_git(w.motor, "rev-parse", "HEAD"))
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _move_motor)
    rc, lines = it.integrate(
        TICKET, "candidate", w.destino, w.motor, cherry_pick=mode_cherry
    )
    assert rc == 2
    if variant == "arbol-sucio":
        assert lines[0].startswith(
            "NO VERIFICABLE el arbol del motor cambio durante la puerta de focales: "
        )
    else:
        assert lines[0].startswith(
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: "
        )
    assert left_head and _git(w.motor, "rev-parse", "HEAD") == left_head[0]
    assert not (w.destino / it.RECEIPTS_REL).exists()


def test_i19_same_candidate_gets_two_checkouts(tmp_path):
    """i-19 dos integraciones simultáneas reciben carpetas temporales distintas."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    head = _git(w.motor, "rev-parse", "HEAD")
    first, first_lines = it._resultant_tree_checkout(
        w.motor, "integrate", head, w.tip, None
    )
    second, second_lines = it._resultant_tree_checkout(
        w.motor, "integrate", head, w.tip, None
    )
    try:
        assert first is not None, first_lines
        assert second is not None, second_lines
        assert first != second
        assert first.exists() and second.exists()
        assert first.name.startswith("i428-") and second.name.startswith("i428-")
        assert len(str(first)) <= 53 and len(str(second)) <= 53
    finally:
        assert it._remove_resultant_tree(w.motor, first) == []
        assert it._remove_resultant_tree(w.motor, second) == []


def test_i20_unremovable_checkout_is_reported(tmp_path, monkeypatch):
    """i-20 avisa cuando el checkout temporal no puede retirarse."""
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test())
    original_git = it._git
    created = []
    original_mkdtemp = it.tempfile.mkdtemp

    def _mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    def _git_remove_fails(repo, *args):
        if args[:2] == ("worktree", "remove"):
            return 1, ""
        return original_git(repo, *args)

    monkeypatch.setattr(it.tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(it, "_git", _git_remove_fails)
    monkeypatch.setattr(it.shutil, "rmtree", lambda *_a, **_k: None)
    try:
        rc, lines = it.integrate(TICKET, "candidate", w.destino, w.motor)
        warnings = [
            line
            for line in lines
            if line.startswith("AVISO checkout temporal no retirado: ")
        ]
        assert rc == 0
        assert len(warnings) == 1
        path = Path(warnings[0].split(": ", 1)[1])
        assert created and path == created[0]
        assert path.exists()
    finally:
        monkeypatch.undo()
        if created:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(w.motor),
                    "worktree",
                    "remove",
                    "--force",
                    str(created[0]),
                ],
                capture_output=True,
                check=False,
            )


@pytest.mark.parametrize(
    "variant", ["ruta-larga", "add-fallido"], ids=["ruta-larga", "add-fallido"]
)
def test_i20_early_exit_removes_or_reports(tmp_path, monkeypatch, variant):
    """i-20 retira el directorio incluso en las cuatro salidas tempranas."""
    repo = _minimal_repo(tmp_path)
    _commit(repo, "README.md", "base\n", "base")
    head = _git(repo, "rev-parse", "HEAD")
    created = []
    original_mkdtemp = it.tempfile.mkdtemp

    def _mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(it.tempfile, "mkdtemp", _mkdtemp)
    if variant == "ruta-larga":
        monkeypatch.setattr(it, "_RESULTANT_TREE_CHECKOUT_MAX_CHARS", 1)
    else:
        original_git = it._git

        def _add_fails(root, *args):
            if args[:2] == ("worktree", "add"):
                return 1, "fallo"
            return original_git(root, *args)

        monkeypatch.setattr(it, "_git", _add_fails)
    path, lines = it._resultant_tree_checkout(repo, "integrate", head, head, None)
    assert path is None
    assert lines
    assert created and not created[0].exists()


def test_i21_cli_first_stdout_line_is_contract_after_waiting(tmp_path):
    """i-21 la espera queda en stderr y stdout conserva el contrato CLI."""
    signal_path = tmp_path / "cli.signal"
    released_path = tmp_path / "cli.released"
    body = "def test_cli_candidate():\n    assert True\n"
    w = _non_ff_world(tmp_path, candidate_change=_candidate_test(body))
    _write_default_gitleaks_config(w.motor)
    stdout_path = tmp_path / "stdout.txt"
    stderr_path = tmp_path / "stderr.txt"
    process = None
    out_handle = stdout_path.open("w", encoding="utf-8")
    err_handle = stderr_path.open("w", encoding="utf-8")
    try:
        with _releasing_holder(
            signal_path,
            _agent_runtime(w.motor) / "pytest-canonical.lock",
            released_path,
        ) as holder:
            _write_holder_lock(w.motor, holder, worktree=tmp_path / "otro-arbol")
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(WRAPPER),
                    "--ticket",
                    TICKET,
                    "--candidate",
                    "candidate",
                    "--project-root",
                    str(w.destino),
                ],
                cwd=w.motor,
                env=env,
                stdout=out_handle,
                stderr=err_handle,
            )
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                out_handle.flush()
                err_handle.flush()
                text = stdout_path.read_text(encoding="utf-8") + stderr_path.read_text(
                    encoding="utf-8"
                )
                if "Esperando lock cross-worktree" in text:
                    signal_path.write_text("go", encoding="ascii")
                    break
                time.sleep(0.05)
            process.wait(timeout=120)
            assert holder.poll() is None
            stdout = stdout_path.read_text(encoding="utf-8")
            stderr = stderr_path.read_text(encoding="utf-8")
            assert process.returncode == 0, stdout + stderr
            assert stdout.splitlines()[0].startswith("OK integrate")
            assert "Esperando lock cross-worktree" in stderr
            assert "Esperando lock cross-worktree" not in stdout
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        out_handle.close()
        err_handle.close()


def test_428c_deleted_module_blocks_integration(tmp_path: Path) -> None:
    """Derive an importer when its imported module is deleted.

    Before: a green test imports ``lib.calc`` from a committed base module.
    During: delete that module in the candidate and run the integration gate.
    After: integration is blocked, the importer is named, and motor HEAD is
        unchanged.
    """
    world = _world_after_file_change(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "tests/unit/test_deleted_module_428c.py": (
                "from lib.calc import doble\n\n\n"
                "def test_doble():\n    assert doble(2) == 4\n"
            ),
        },
        old_path="lib/calc.py",
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 1, lines
    assert any(
        "tests/unit/test_deleted_module_428c.py::test_doble" in line for line in lines
    )
    _assert_nothing_integrated(world, head_before)


def test_428c_renamed_module_old_name_blocks_integration(tmp_path: Path) -> None:
    """Keep the old importer visible when Git would otherwise fold a rename.

    Before: a green test imports the original ``lib.calc`` module.
    During: enable Git rename detection and rename the module in the candidate.
    After: the old name still derives the importer, which blocks integration
        and leaves motor HEAD unchanged.
    """
    world = _world_after_file_change(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def doble(x):\n    return x * 2\n",
            "tests/unit/test_renamed_module_428c.py": (
                "from lib.calc import doble\n\n\n"
                "def test_doble():\n    assert doble(2) == 4\n"
            ),
        },
        old_path="lib/calc.py",
        new_path="lib/calc_nuevo.py",
    )
    _git(world.motor, "config", "diff.renames", "true")
    head_before = _git(world.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 1, lines
    assert any(
        "tests/unit/test_renamed_module_428c.py::test_doble" in line for line in lines
    )
    _assert_nothing_integrated(world, head_before)


def test_428c_deleted_agent_data_file_derives_its_consumer(tmp_path: Path) -> None:
    """Derive a textual consumer when an ``.agent`` data file is deleted.

    Before: a committed test names and checks a JSON file under ``.agent``.
    During: delete that JSON file in the candidate and run integration.
    After: the consumer is selected and its missing-file failure blocks the
        integration without changing motor HEAD.
    """
    world = _world_after_file_change(
        tmp_path,
        extra_base_files={
            ".agent/config/datos_428c.json": '{"ok": true}\n',
            "tests/unit/test_deleted_agent_data_428c.py": (
                "from pathlib import Path\n\n\n"
                "def test_agent_data_exists():\n"
                "    path = Path(__file__).parents[2] / '.agent' / 'config' / "
                "'datos_428c.json'\n"
                "    assert path.exists()\n"
            ),
        },
        old_path=".agent/config/datos_428c.json",
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 1, lines
    assert any(
        "tests/unit/test_deleted_agent_data_428c.py::test_agent_data_exists" in line
        for line in lines
    )
    _assert_nothing_integrated(world, head_before)


def test_428c_deleted_test_file_is_not_run(tmp_path: Path) -> None:
    """Exclude a deleted test from the derived focal execution.

    Before: the base tree tracks a green test named ``test_doomed_428c``.
    During: delete that test file in the candidate and run the integration gate.
    After: integration succeeds without naming or executing the deleted test.
    """
    world = _world_after_file_change(
        tmp_path,
        extra_base_files={
            "tests/unit/test_doomed_428c.py": (
                "def test_doomed_428c():\n    assert True\n"
            )
        },
        old_path="tests/unit/test_doomed_428c.py",
    )

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 0, lines
    assert all("test_doomed_428c" not in line for line in lines)


def test_428c_child_process_sees_agent_modules(tmp_path: Path) -> None:
    """Expose the resultant tree's ``.agent`` modules to focal child processes.

    Before: the candidate tree contains a module directly under ``.agent``.
    During: run a changed test that imports that module in a subprocess.
    After: the real derived focal runs green and names the test in its output.
    """
    world = _non_ff_world(
        tmp_path,
        extra_base_files={".agent/mod_hijo_428c.py": "VALUE = 1\n"},
        candidate_change=(
            "tests/unit/test_child_agent_428c.py",
            (
                "import subprocess\nimport sys\n\n\n"
                "def test_child_sees_agent_module():\n"
                "    result = subprocess.run([sys.executable, '-c', "
                "'import mod_hijo_428c'], capture_output=True, text=True)\n"
                "    assert result.returncode == 0, result.stderr\n"
            ),
            f"{TICKET}: comprueba modulo hijo de agent",
        ),
    )

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 0, lines
    assert any(
        "tests/unit/test_child_agent_428c.py::test_child_sees_agent_module" in line
        for line in lines
    )


def test_428c_gate_uses_the_clean_environment(tmp_path: Path, monkeypatch) -> None:
    """Strip pytest controls and target the resultant tree before focal runs.

    Before: ``PYTEST_ADDOPTS`` requests a selection unrelated to the candidate.
    During: replace only the focal runner with a capture of its root and
        environment that returns green.
    After: integration succeeds, the environment has no ``PYTEST_ADDOPTS``
        entry, and its first Python path segment is the temporary tree's
        ``.agent`` directory rather than the motor.
    """
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nada_428c")
    captured_root = None
    captured_env: dict[str, str] = {}

    def _capture(root, _candidates, **kwargs):
        nonlocal captured_root
        captured_root = root
        captured_env.update(kwargs["env"])
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _capture)
    world = _non_ff_world(tmp_path, candidate_change=_candidate_test())

    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)

    assert rc == 0, lines
    assert captured_root is not None
    assert captured_root != world.motor
    assert captured_env
    assert captured_env["PYTHONPATH"].split(os.pathsep)[0] == str(
        captured_root / ".agent"
    )
    assert "PYTEST_ADDOPTS" not in captured_env


def test_428d_gate_runs_the_diff_test_first_and_stops_on_red(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a changed diff test sorts after an importer test.

    During: integrate a ticket while the tree-timeout launcher returns red for
        the changed diff test and green for every other candidate.
    After: only the diff test launches, integration is unchanged, and stderr
        reports that file as red.
    """
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "def value():\n    return 1\n",
            "tests/unit/test_aaa_importer_428d.py": (
                "from lib.calc import value\n\n\n"
                "def test_importer():\n    assert value() == 1\n"
            ),
            "tests/unit/test_zzz_diff_428d.py": ("def test_diff():\n    assert True\n"),
        },
    )
    _commit(
        world.cand,
        "lib/calc.py",
        "def value():\n    return 2\n",
        f"{TICKET}: change module",
    )
    world.tip = _commit(
        world.cand,
        "tests/unit/test_zzz_diff_428d.py",
        "def test_diff():\n    assert False\n",
        f"{TICKET}: change diff test",
    )
    _write_family_evidence(
        world.destino,
        world.tip,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    calls: list[list[str]] = []

    def _run_tree(
        command: list[str], _run_kwargs: dict[str, object], _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        exit_code = (
            1
            if any(
                argument.startswith("tests/unit/test_zzz_diff_428d.py")
                for argument in command
            )
            else 0
        )
        return subprocess.CompletedProcess(command, exit_code, "", "")

    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", _run_tree)
    monkeypatch.setattr(it, "FOCAL_PROCESSES", 1)
    monkeypatch.setattr(sp.time, "monotonic", lambda: 0.0)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    stderr = capsys.readouterr().err

    assert rc == 1, lines
    assert len(calls) == 1
    assert "tests/unit/test_zzz_diff_428d.py::test_diff" in calls[0]
    status_lines = [
        line
        for line in stderr.splitlines()
        if line.endswith((" verde", " rojo", " sin terminar"))
    ]
    assert status_lines == [
        "[suite-preflight] tests/unit/test_zzz_diff_428d.py 0.0s rojo"
    ]
    _assert_nothing_integrated(world, head_before)


def _428e_refresh_tip(world) -> None:
    """Refresh candidate evidence after adding a second fixture commit."""
    world.tip = _git(world.cand, "rev-parse", "HEAD")
    _write_family_evidence(
        world.destino,
        world.tip,
        [("nan_api", "deepseek-v4-flash"), ("kilo", "nan/glm5.3-flash")],
    )


def _428e_reloj(monkeypatch, duraciones: dict[str, float], rojos=()):
    """Inject the bounded focal clock and record every production launch."""
    monkeypatch.setattr(it, "FOCAL_PROCESSES", 1)
    reloj = [0.0]
    llamadas = []
    rojos = set(rojos)

    def monotonic():
        return reloj[0]

    def run_candidate(command, _run_kwargs, timeout):
        fichero = next(
            argument.split("::", 1)[0]
            for argument in command
            if argument.startswith("tests/")
        )
        llamadas.append((fichero, timeout))
        duracion = duraciones[fichero]
        if duracion > timeout:
            reloj[0] += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        reloj[0] += duracion
        return subprocess.CompletedProcess(
            command, 1 if fichero in rojos else 0, "", ""
        )

    monkeypatch.setattr(sp.time, "monotonic", monotonic)
    monkeypatch.setattr(sp, "_run_candidate_with_tree_timeout", run_candidate)
    return llamadas


def _428e_reader_body(path: str, expected: str = "old\n") -> str:
    """Build a real test that reads one resultant-tree path."""
    return (
        "from pathlib import Path\n\n\n"
        "def test_reader_428e():\n"
        f"    assert Path({path!r}).read_text() == {expected!r}\n"
    )


def _428e_reader_world(
    tmp_path: Path,
    source: str,
    reader: str,
    *,
    new_content: str = "new\n",
    reader_body: str | None = None,
    extra: dict[str, str] | None = None,
):
    """Create a real non-FF integration fixture with one source reader."""
    files = {source: "old\n", reader: reader_body or _428e_reader_body(source)}
    files.update(extra or {})
    world = _non_ff_world(
        tmp_path,
        extra_base_files=files,
        candidate_change=(source, new_content, f"{TICKET}: cambia {source}"),
    )
    return world


def _428e_integrate_reader(
    tmp_path: Path,
    source: str,
    reader: str,
    *,
    new_content: str = "new\n",
    reader_body: str | None = None,
    extra: dict[str, str] | None = None,
):
    """Create and integrate a real non-FF fixture with one source reader."""
    world = _428e_reader_world(
        tmp_path,
        source,
        reader,
        new_content=new_content,
        reader_body=reader_body,
        extra=extra,
    )
    return world, it.integrate(TICKET, "candidate", world.destino, world.motor)


def _428e_integrate_reader_checked(
    tmp_path: Path,
    source: str,
    reader: str,
    **kwargs,
):
    """Integrate a fixture and return its pre-gate HEAD for no-integration checks."""
    world = _428e_reader_world(tmp_path, source, reader, **kwargs)
    head_before = _git(world.motor, "rev-parse", "HEAD")
    return (
        world,
        head_before,
        it.integrate(TICKET, "candidate", world.destino, world.motor),
    )


def test_428e_d_01_route_loaded_module_blocks(tmp_path: Path) -> None:
    """A broken module loaded by file route blocks the real integration."""
    world, head_before, result = _428e_integrate_reader_checked(
        tmp_path,
        "scripts/flight/flight_stall_check.py",
        "tests/unit/test_flight_stall_check.py",
        new_content="VALUE = 2\n",
        reader_body=(
            "import importlib.util\n"
            "from pathlib import Path\n\n\n"
            "def test_loaded():\n"
            "    path = Path('scripts/flight/flight_stall_check.py')\n"
            "    spec = importlib.util.spec_from_file_location('stall', path)\n"
            "    module = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(module)\n"
            "    assert module.VALUE == 1\n"
        ),
    )
    rc, lines = result
    assert rc == 1
    assert "test_flight_stall_check.py" in lines[0]
    _assert_nothing_integrated(world, head_before)


def _428e_outside_case(tmp_path: Path, source: str, monkeypatch):
    """Run an outside-root integration with stale-view isolation only here."""
    reader = f"tests/unit/test_{Path(source).stem}_428e.py"
    monkeypatch.setattr(it, "check_pilares_views", lambda *_args, **_kwargs: (0, []))
    world, head_before, result = _428e_integrate_reader_checked(
        tmp_path, source, reader
    )
    _assert_nothing_integrated(world, head_before)
    return result


@pytest.mark.parametrize(
    ("source", "needle"),
    [
        ("prompts/x.md", "test_x_428e"),
        ("skills/a/SKILL.md", "test_SKILL_428e"),
        ("docs/y.md", "test_y_428e"),
        ("AGENTS.md", "test_AGENTS_428e"),
    ],
    ids=["a", "b", "c", "d"],
)
def test_428e_d_03a_outside_root_readers_block(
    tmp_path: Path, monkeypatch, source: str, needle: str
) -> None:
    """Each outside-root reader is run by real integration and blocks."""
    result = _428e_outside_case(tmp_path, source, monkeypatch)
    rc, lines = result
    assert rc == 1
    assert needle in lines[0]


def test_428e_d_06_deleted_reader_blocks(tmp_path: Path) -> None:
    """A deleted prompt reader blocks before the motor HEAD can move."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "prompts/x.md": "old\n",
            "tests/unit/test_deleted_428e.py": _428e_reader_body("prompts/x.md"),
        },
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    _git(world.cand, "rm", "prompts/x.md")
    _git(world.cand, "commit", "-q", "-m", f"{TICKET}: borra prompts/x.md")
    _428e_refresh_tip(world)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert "test_deleted_428e" in lines[0]
    _assert_nothing_integrated(world, head_before)


_428I_Z = "tests/unit/test_reader_z_428i.py"
_428I_M = "tests/unit/test_reader_m_428i.py"
_428I_A = "tests/unit/test_reader_a_428i.py"
_428I_FIRST = "tests/unit/test_first_428i.py"


def _428i_world(tmp_path: Path, readers: tuple[str, ...], *, first: bool = False):
    """Create a world whose second tranche is ``readers``, in z, m, a order.

    Before: ``readers`` names some of the three reader files above; ``first``
        asks for a changed test, which is the whole first tranche.
    During: give each reader a different size, because size orders the tranche;
        the ``m`` reader holds two tests, so a file can appear twice by node.
    After: return the world and the motor HEAD before the gate.
    """
    body = _428e_reader_body("docs/y.md")
    bodies = {
        _428I_Z: body,
        _428I_M: body + "\n\ndef test_second_reader():\n    assert True\n",
        _428I_A: body + "# a\n" * 30,
    }
    files = {"docs/y.md": "old\n", **{name: bodies[name] for name in readers}}
    world = _non_ff_world(tmp_path, extra_base_files=files)
    if first:
        _commit(
            world.cand,
            _428I_FIRST,
            "def test_first():\n    assert True\n",
            f"{TICKET}: first",
        )
    _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: cambia docs/y.md")
    _428e_refresh_tip(world)
    return world, _git(world.motor, "rev-parse", "HEAD")


def _428i_not_run(lines: list[str]) -> list[str]:
    """Return only the warning lines that name focales left without running."""
    return [line for line in lines if line.startswith("AVISO focales sin correr")]


def test_428i_i01_long_gate_finishes_and_names_all(tmp_path: Path, monkeypatch) -> None:
    """i-01: a second tranche of 1800 s runs whole and is reported whole.

    Before: two second-tranche readers take 900 s each on the injected clock.
    During: integrate through the real gate.
    After: both are launched, counted and named, and the candidate integrates.
    """
    world, _head = _428i_world(tmp_path, (_428I_Z, _428I_A))
    calls = _428e_reloj(monkeypatch, {_428I_Z: 900, _428I_A: 900})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert calls == [(_428I_Z, 3600), (_428I_A, 2700)], f"i-01 lanzadas: {calls}"
    assert rc == 0, lines
    assert (
        f"OK 2 focal(es) derivados en verde: {_428I_Z}::test_reader_428e, "
        f"{_428I_A}::test_reader_428e"
    ) in lines, lines
    assert _428i_not_run(lines) == []
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


@pytest.mark.parametrize("cut", ["ultimo", "primero"])
def test_428i_i02_second_timeout_does_not_integrate(
    tmp_path: Path, monkeypatch, cut: str
) -> None:
    """i-02: a second tranche cut by its deadline is never a green gate.

    Before: three readers; the last or the first one outlasts the 3600 s.
    During: integrate through the real gate.
    After: rc 2, the warning names each unfinished file once and no finished
        one, and neither Git nor the receipts change.
    """
    world, head_before = _428i_world(tmp_path, (_428I_Z, _428I_M, _428I_A))
    slow = _428I_A if cut == "ultimo" else _428I_Z
    durations = {_428I_Z: 100, _428I_M: 100, _428I_A: 100, slow: 4000}
    calls = _428e_reloj(monkeypatch, durations)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2, f"i-02 rc: {rc} {lines}"
    assert lines[0] == (
        "NO VERIFICABLE ejecucion de focales derivados: timeout (3600s)"
    ), f"i-02 primera linea: {lines}"
    expected = [_428I_A] if cut == "ultimo" else [_428I_Z, _428I_M, _428I_A]
    assert _428i_not_run(lines) == [
        f"AVISO focales sin correr ({len(expected)}): " + ", ".join(expected)
    ], f"i-02 aviso: {lines}"
    assert calls == (
        [(_428I_Z, 3600), (_428I_M, 3500), (_428I_A, 3400)]
        if cut == "ultimo"
        else [(_428I_Z, 3600)]
    ), f"i-02 lanzadas: {calls}"
    _assert_nothing_integrated(world, head_before)


def test_428i_i03_each_tranche_has_its_own_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    """i-03: what the first tranche spends is not taken from the second.

    Before: one focal per tranche, 3500 s each on the injected clock.
    During: integrate through the real gate.
    After: the second is launched with the full 3600 s and all integrates.
    """
    world, _head = _428i_world(tmp_path, (_428I_Z,), first=True)
    calls = _428e_reloj(monkeypatch, {_428I_FIRST: 3500, _428I_Z: 3500})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert calls == [(_428I_FIRST, 3600), (_428I_Z, 3600)], f"i-03 lanzadas: {calls}"
    assert rc == 0, lines
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


def test_428i_i04_slow_red_is_red(tmp_path: Path, monkeypatch) -> None:
    """i-04: a second-tranche red that takes 700 s still blocks as a red.

    Before: one reader that turns red after 700 s on the injected clock.
    During: integrate through the real gate.
    After: rc 1 naming the reader, with Git and receipts untouched.
    """
    world, head_before = _428i_world(tmp_path, (_428I_Z,))
    _428e_reloj(monkeypatch, {_428I_Z: 700}, rojos={_428I_Z})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1, f"i-04 rc: {rc} {lines}"
    assert lines[0].startswith("FAIL focal derivado en rojo"), lines
    assert _428I_Z in lines[0], lines
    _assert_nothing_integrated(world, head_before)


def test_428i_i05_first_timeout_names_the_whole_second(
    tmp_path: Path, monkeypatch
) -> None:
    """i-05: a first tranche cut by its deadline leaves all the second to run.

    Before: a first-tranche focal outlasts 3600 s; two readers wait behind it.
    During: integrate through the real gate.
    After: rc 2, no reader is launched, the warning names both and the derived
        count includes the two tranches.
    """
    world, head_before = _428i_world(tmp_path, (_428I_Z, _428I_A), first=True)
    calls = _428e_reloj(monkeypatch, {_428I_FIRST: 4000})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2, lines
    assert calls == [(_428I_FIRST, 3600)], f"i-05 lanzadas: {calls}"
    assert _428i_not_run(lines) == [
        f"AVISO focales sin correr (2): {_428I_Z}, {_428I_A}"
    ], f"i-05 aviso: {lines}"
    assert lines[1] == (
        f"Focales derivados (3): {_428I_FIRST}::test_first, "
        f"{_428I_Z}::test_reader_428e, {_428I_A}::test_reader_428e"
    ), f"i-05 derivados: {lines}"
    _assert_nothing_integrated(world, head_before)


def test_428i_i06_green_with_something_pending_does_not_integrate(
    tmp_path: Path, monkeypatch
) -> None:
    """i-06: the second barrier bites alone when a timeout is painted green.

    Before: the runner returns its real result, with its ``execution``.
    During: repaint only ``status`` and ``unfinished_files`` before the gate
        reads them.
    After: exactly rc 2, the pending file is named and nothing integrates.
    """
    world, head_before = _428i_world(tmp_path, (_428I_Z,))
    _428e_reloj(monkeypatch, {_428I_Z: 1})
    real = it.derive_and_run_ticket_focales

    def painted(*args, **kwargs):
        result = real(*args, **kwargs)
        assert "execution" in result
        return {**result, "status": "green", "unfinished_files": [_428I_Z]}

    monkeypatch.setattr(it, "derive_and_run_ticket_focales", painted)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2, f"i-06 rc: {rc} {lines}"
    assert lines[0].startswith("NO VERIFICABLE ejecucion de focales derivados"), lines
    assert _428i_not_run(lines) == [f"AVISO focales sin correr (1): {_428I_Z}"], lines
    _assert_nothing_integrated(world, head_before)


def test_428e_r_07b_second_red_stops_before_c(tmp_path: Path, monkeypatch) -> None:
    """A red second-tranche focal blocks and leaves the motor untouched."""
    files = {
        "docs/y.md": "old\n",
        "tests/unit/test_reader_z_428e.py": _428e_reader_body("docs/y.md"),
        "tests/unit/test_reader_m_428e.py": _428e_reader_body("docs/y.md")
        + "\n\ndef test_second_reader():\n    assert True\n",
        "tests/unit/test_reader_a_428e.py": _428e_reader_body("docs/y.md")
        + "# a\n" * 30,
    }
    world = _non_ff_world(tmp_path, extra_base_files=files)
    head_before = _git(world.motor, "rev-parse", "HEAD")
    _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: cambia docs/y.md")
    _428e_refresh_tip(world)
    calls = _428e_reloj(
        monkeypatch,
        {name: 100 for name in files if name.startswith("tests/")},
        rojos={"tests/unit/test_reader_m_428e.py"},
    )
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert "test_reader_m_428e.py" in lines[0]
    assert calls == [
        ("tests/unit/test_reader_z_428e.py", 3600),
        ("tests/unit/test_reader_m_428e.py", 3500),
    ]
    _assert_nothing_integrated(world, head_before)


def test_428e_r_07c_second_command_too_long(tmp_path: Path, monkeypatch) -> None:
    """A command-length failure is unverifiable and does not integrate."""
    world = _428e_reader_world(tmp_path, "docs/y.md", "tests/unit/test_only_428e.py")
    head_before = _git(world.motor, "rev-parse", "HEAD")
    monkeypatch.setattr(sp, "CMDLINE_BUDGET", 1)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE ejecucion de focales derivados")
    _assert_nothing_integrated(world, head_before)


def test_428e_r_07d_first_red_skips_second(tmp_path: Path, monkeypatch) -> None:
    """A first-tranche red stops execution and preserves the motor HEAD."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/y.md": "old\n",
            "tests/unit/test_reader_428e.py": _428e_reader_body("docs/y.md"),
        },
        candidate_change=(
            "tests/unit/test_first_428e.py",
            "def test_first():\n    assert True\n",
            f"{TICKET}: first",
        ),
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: docs")
    _428e_refresh_tip(world)
    calls = _428e_reloj(
        monkeypatch,
        {"tests/unit/test_first_428e.py": 1},
        rojos={"tests/unit/test_first_428e.py"},
    )
    rc, _ = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1
    assert calls == [("tests/unit/test_first_428e.py", 3600)]
    _assert_nothing_integrated(world, head_before)


def test_428e_r_07e_first_timeout_warns_second(tmp_path: Path, monkeypatch) -> None:
    """A first-tranche timeout warns about the unstarted second tranche."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/y.md": "old\n",
            "tests/unit/test_reader_428e.py": _428e_reader_body("docs/y.md"),
        },
        candidate_change=(
            "tests/unit/test_first_428e.py",
            "def test_first():\n    assert True\n",
            f"{TICKET}: first",
        ),
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: docs")
    _428e_refresh_tip(world)
    calls = _428e_reloj(monkeypatch, {"tests/unit/test_first_428e.py": 4000})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    assert "AVISO focales sin correr (1): tests/unit/test_reader_428e.py" in lines
    assert calls == [("tests/unit/test_first_428e.py", 3600)]
    _assert_nothing_integrated(world, head_before)


def test_428h_walker_regression_blocks_integration(
    tmp_path: Path,
) -> None:
    """A base-green repository walker turns red and blocks integration.

    Before: the base test rejects a prohibited word in ``scripts/**`` without
        naming the candidate script.
    During: add that word in the candidate script and run ``it.integrate``.
    After: return rc 1, name the walker test, and leave Git and receipts intact.
    """
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "scripts/base_428h.py": 'VALUE = "clean_428h"\n',
            "tests/unit/test_repo_walk_guard_428h.py": (
                "from pathlib import Path\n\n"
                "def test_repo_marker_428h():\n"
                "    root = Path(__file__).resolve().parents[2]\n"
                '    prohibited = "WOT428H_PROHIBITED_MARKER"\n'
                '    assert all(prohibited not in path.read_text() for path in (root / "scripts").rglob("*.py"))\n'
            ),
        },
        candidate_change=(
            "scripts/ajeno.py",
            'VALUE = "WOT428H_PROHIBITED_MARKER"\n',
            f"{TICKET}: add prohibited marker",
        ),
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 1, lines
    assert any("test_repo_marker_428h" in line for line in lines), lines
    _assert_nothing_integrated(world, head_before)


def test_428h_walker_timeout_is_unverifiable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repository-walker focal that exceeds its first-tranche budget blocks.

    Before: create a real walker test over a changed non-test file.
    During: make its bounded runner exceed the 3600-second first-tranche budget.
    After: return rc 2 with ``NO VERIFICABLE`` and preserve the fixture world.
    """
    reader = "tests/unit/test_repo_walk_timeout_428h.py"
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/walker_428h.md": "old\n",
            reader: (
                "from pathlib import Path\n\n"
                "def test_repo_walk_timeout_428h():\n"
                "    root = Path(__file__).resolve().parents[2]\n"
                '    assert list((root / "scripts").rglob("*.py"))\n'
            ),
        },
        candidate_change=(
            "docs/walker_428h.md",
            "new\n",
            f"{TICKET}: walker timeout",
        ),
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    calls = _428e_reloj(monkeypatch, {reader: 4000})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2, lines
    assert any("NO VERIFICABLE" in line for line in lines), lines
    assert calls == [(reader, 3600)]
    _assert_nothing_integrated(world, head_before)


def test_428h_recognizer_failure_is_unverifiable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recognizer RuntimeError fails closed through the real integration gate.

    Before: patch only the public recognizer to raise its Git cause.
    During: integrate a real candidate through ``it.integrate``.
    After: return rc 2 with the cause and no integration side effects.
    """

    def fail(_root: Path, _test_files: list[str]) -> list[str]:
        raise RuntimeError("git ls-files fallo en repo_walk_tests")

    monkeypatch.setattr(sp, "find_repo_walking_tests", fail)
    world = _non_ff_world(
        tmp_path,
        candidate_change=(
            "docs/fuente-428h.md",
            "nuevo\n",
            f"{TICKET}: walker source failure",
        ),
    )
    head_before = _git(world.motor, "rev-parse", "HEAD")
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2, lines
    assert any("git ls-files fallo en repo_walk_tests" in line for line in lines), lines
    _assert_nothing_integrated(world, head_before)


def test_428e_r_08_named_first_uses_3600(tmp_path: Path, monkeypatch) -> None:
    """A module-named focal remains in the first tranche with a 3600s budget."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "lib/calc.py": "old\n",
            "tests/unit/test_calc.py": "def test_calc():\n    assert True\n",
        },
        candidate_change=("lib/calc.py", "new\n", f"{TICKET}: calc"),
    )
    calls = _428e_reloj(monkeypatch, {"tests/unit/test_calc.py": 700})
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert not any(line.startswith("AVISO focales sin correr") for line in lines)
    assert calls == [("tests/unit/test_calc.py", 3600)]
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


@pytest.mark.parametrize("kind", ["second", "both"], ids=["second", "both"])
def test_428e_t_01_one_turn_wraps_all_tranches(
    tmp_path: Path, monkeypatch, kind: str
) -> None:
    """One turn encloses either one or both tranche executions."""
    extra = {
        "docs/y.md": "old\n",
        "tests/unit/test_reader_428e.py": _428e_reader_body("docs/y.md", "new\n"),
    }
    if kind == "both":
        candidate_change = (
            "tests/unit/test_first_428e.py",
            "def test_first():\n    assert True\n",
            f"{TICKET}: first",
        )
    else:
        candidate_change = ("docs/y.md", "new\n", f"{TICKET}: docs")
    world = _non_ff_world(
        tmp_path, extra_base_files=extra, candidate_change=candidate_change
    )
    if kind == "both":
        _commit(world.cand, "docs/y.md", "new\n", f"{TICKET}: docs")
    _428e_refresh_tip(world)
    events = []

    @contextmanager
    def turn():
        events.append("enter")
        yield None
        events.append("exit")

    monkeypatch.setattr(it, "_pytest_turn", lambda *_args: turn())

    def run(_root, candidates, **_kwargs):
        events.append(list(candidates))
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", run)
    rc, _lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    expected = (
        [
            "enter",
            ["tests/unit/test_reader_428e.py::test_reader_428e"],
            "exit",
        ]
        if kind == "second"
        else [
            "enter",
            ["tests/unit/test_first_428e.py::test_first"],
            ["tests/unit/test_reader_428e.py::test_reader_428e"],
            "exit",
        ]
    )
    assert events == expected


def test_428e_t_02_turn_refusal_reports_second_ids(tmp_path: Path, monkeypatch) -> None:
    """A refused turn reports second-tranche ids without integrating."""
    world = _428e_reader_world(tmp_path, "docs/y.md", "tests/unit/test_reader_428e.py")
    head_before = _git(world.motor, "rev-parse", "HEAD")

    @contextmanager
    def refused():
        yield "turno ocupado"

    monkeypatch.setattr(it, "_pytest_turn", lambda *_args: refused())
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    assert lines == [
        "turno ocupado",
        "Focales derivados (1): tests/unit/test_reader_428e.py::test_reader_428e",
        "AVISO sin prueba que lo lea: src/a.py",
        "AVISO sin prueba que lo lea: src/b.py",
    ]
    _assert_nothing_integrated(world, head_before)


def test_428e_d_09_uncovered_source_reports_full_warning_list(tmp_path: Path) -> None:
    """The integration gate reports every uncovered changed path."""
    world, result = _428e_integrate_reader(
        tmp_path,
        "docs/z.md",
        "tests/unit/test_unrelated_428e.py",
        reader_body="def test_unrelated():\n    assert True\n",
    )
    rc, lines = result
    assert rc == 0
    assert lines.count("OK 0 focales derivados") == 1
    assert [line for line in lines if line.startswith("AVISO sin prueba")] == [
        "AVISO sin prueba que lo lea: docs/z.md",
        "AVISO sin prueba que lo lea: src/a.py",
        "AVISO sin prueba que lo lea: src/b.py",
    ]
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


def test_428e_d_09b_registry_and_comment_do_not_hide_sources(
    tmp_path: Path, monkeypatch
) -> None:
    """Registry citations and comments do not hide importer or source gaps."""
    registry = (
        "productores:\n"
        '  - ruta_o_patron: "herramienta/productor.py"\n'
        '    script_linea: "tests/unit/test_check_producer_registry.py:1"\n'
    )
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            ".agent/config/producer_registry.yaml": registry,
            ".agent/config/extra_428e.json": "old\n",
            "herramienta/productor.py": "old\n",
            "lib/calc.py": "def value():\n    return 1\n",
            "tests/unit/test_check_producer_registry.py": "def test_registry():\n    assert True\n",
            "tests/unit/test_comment_428e.py": (
                "# .agent/config/extra_428e.json\n"
                "def test_comment():\n"
                "    assert True\n"
            ),
            "tests/unit/test_importer_428e.py": "from lib.calc import value\n\n\ndef test_importer():\n    assert value() == 2\n",
        },
        candidate_change=(
            "herramienta/productor.py",
            "new\n",
            f"{TICKET}: productor",
        ),
    )
    _commit(
        world.cand, "lib/calc.py", "def value():\n    return 2\n", f"{TICKET}: calc"
    )
    _commit(world.cand, ".agent/config/extra_428e.json", "new\n", f"{TICKET}: data")
    _428e_refresh_tip(world)
    monkeypatch.setattr(
        it, "_candidate_citations_gate", lambda *_args, **_kwargs: (0, [])
    )
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert [line for line in lines if line.startswith("AVISO sin prueba")] == [
        "AVISO sin prueba que lo lea: herramienta/productor.py",
        "AVISO sin prueba que lo lea: src/a.py",
        "AVISO sin prueba que lo lea: src/b.py",
    ]
    assert _git(world.motor, "rev-parse", "HEAD") == world.tip


def test_428e_d_09d_covered_and_uncovered_docs_are_distinguished(
    tmp_path: Path,
) -> None:
    """A covered document is omitted while an uncovered document is warned."""
    world = _non_ff_world(
        tmp_path,
        extra_base_files={
            "docs/y.md": "old\n",
            "docs/z.md": "old\n",
            "tests/unit/test_docs_428e.py": _428e_reader_body("docs/y.md", "new\n"),
        },
        candidate_change=("docs/y.md", "new\n", f"{TICKET}: docs y"),
    )
    _commit(world.cand, "docs/z.md", "new\n", f"{TICKET}: docs z")
    _428e_refresh_tip(world)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0
    assert [line for line in lines if line.startswith("AVISO sin prueba")] == [
        "AVISO sin prueba que lo lea: docs/z.md",
        "AVISO sin prueba que lo lea: src/a.py",
        "AVISO sin prueba que lo lea: src/b.py",
    ]


def test_428e_d_10_invalid_syntax_falls_back_to_text(tmp_path: Path) -> None:
    """A syntax-invalid reader is retained by the replacement-text fallback."""
    world, head_before, result = _428e_integrate_reader_checked(
        tmp_path,
        "docs/y.md",
        "tests/unit/test_broken_428e.py",
        reader_body="def test_broken(:\n    # docs/y.md\n",
    )
    rc, lines = result
    assert rc == 1
    assert "test_broken_428e.py" in lines[0]
    _assert_nothing_integrated(world, head_before)


def test_428j_p08_la_puerta_pide_dos_en_los_dos_tramos(
    tmp_path: Path, monkeypatch
) -> None:
    """p-08 proves the integration gate requests two processes per tranche.

    Before: the fixture has one first-tranche test and one second-tranche reader.
    During: integrate through one shared turn while spying both runner calls.
    After: candidates, process count, and turn enclosure match the gate contract.
    """
    world = _428e_reader_world(
        tmp_path,
        "docs/y.md",
        "tests/unit/test_reader_428j.py",
        extra={
            "tests/unit/test_first_428j.py": "def test_first():\n    assert False\n"
        },
    )
    _commit(
        world.cand,
        "tests/unit/test_first_428j.py",
        "def test_first():\n    assert True\n",
        f"{TICKET}: first",
    )
    _428e_refresh_tip(world)
    events = []

    @contextmanager
    def turn():
        events.append("enter")
        yield None
        events.append("exit")

    monkeypatch.setattr(it, "_pytest_turn", lambda *_args: turn())

    def _run(_root, candidates, **kwargs):
        events.append((list(candidates), kwargs))
        return {"status": "green", "first_red": None}

    monkeypatch.setattr(sp, "_run_candidates", _run)
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 0, lines
    assert events[0] == "enter"
    assert events[-1] == "exit"
    assert events[1][0] == ["tests/unit/test_first_428j.py::test_first"]
    assert events[2][0] == ["tests/unit/test_reader_428j.py::test_reader_428e"]
    assert events[1][1]["processes"] == 2
    assert events[2][1]["processes"] == 2


def test_428j_rojo_sin_aclarar_no_integra(tmp_path: Path, monkeypatch) -> None:
    """Section 2.3: a second-tranche red left unconfirmed by the deadline never integrates.

    Before: the real reader world derives its reader as a second-tranche focal.
    During: return a timeout carrying that reader's first red through integration.
    After: integration returns rc 2 and leaves Git and receipts unchanged.
    """
    world = _428e_reader_world(tmp_path, "docs/y.md", "tests/unit/test_reader_428j.py")
    head_before = _git(world.motor, "rev-parse", "HEAD")
    monkeypatch.setattr(
        sp,
        "_run_candidates",
        lambda *_args, **_kwargs: {
            "status": "timeout",
            "first_red": {
                "candidate": "tests/unit/test_reader_428j.py",
                "exit_code": 1,
            },
            "unfinished_candidates": [
                "tests/unit/test_reader_428j.py::test_reader_428e"
            ],
        },
    )
    rc, lines = it.integrate(TICKET, "candidate", world.destino, world.motor)
    assert rc == 2
    assert lines[0].startswith("NO VERIFICABLE")
    assert any("test_reader_428j.py" in line for line in lines)
    _assert_nothing_integrated(world, head_before)


def _428k_world(tmp_path: Path):
    """Create the shared released-file fixture for WOT-2026-428k.

    Before: the base has an unrelated test file and the candidate has a new
        two-node test file.
    During: delegates fixture construction to the established real Git helper.
    After: returns a world whose candidate tip changes only the diff fixture.
    """
    diff = "tests/unit/test_diff_428a.py"
    return _non_ff_world(
        tmp_path,
        extra_base_files={
            "tests/unit/test_lejos_428k.py": "def test_lejos():\n    assert True\n"
        },
        candidate_change=(
            diff,
            "def test_uno():\n    assert True\n\n\ndef test_dos():\n    assert True\n",
            f"{TICKET}: test diff 428k",
        ),
    )


def _428k_head_and_receipt(world):
    """Return the motor head and expected receipt path before integration.

    Before: ``world`` is an untouched non-fast-forward integration fixture.
    During: reads only the production Git head and receipt location.
    After: returns immutable values for no-integration assertions.
    """
    return _git(world.motor, "rev-parse", "HEAD"), world.destino / it.RECEIPTS_REL


@pytest.mark.parametrize("repeat", [False, True], ids=["junta", "repetida"])
def test_428k_k01_released_and_not_run_blocks(
    tmp_path: Path, monkeypatch, capsys, repeat: bool
) -> None:
    """A released file absent from the first tranche blocks before execution.

    Before: the candidate changes DIFF while LEJOS is unrelated to the ticket.
    During: invokes the public main entry point with one or repeated options.
    After: no focal launches or integration occur and stdout names only LEJOS.
    """
    world = _428k_world(tmp_path)
    head_before, receipt = _428k_head_and_receipt(world)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    released = ["tests/unit/test_lejos_428k.py", "tests/unit/test_diff_428a.py"]
    option = (
        ["--soltadas", *released]
        if not repeat
        else [
            "--soltadas",
            released[0],
            "--soltadas",
            released[1],
        ]
    )
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(world.destino),
            "--motor-root",
            str(world.motor),
            *option,
        ]
    )
    stdout = capsys.readouterr().out.splitlines()
    assert calls == [], f"k-01 lanzadas: {calls}"
    assert rc == 1, f"k-01 rc: {rc} {stdout}"
    assert stdout[0] == (
        "FAIL la tanda solto pruebas que la puerta no corre: "
        "tests/unit/test_lejos_428k.py"
    ), f"k-01 mensaje: {stdout}"
    assert _git(world.motor, "rev-parse", "HEAD") == head_before, (
        f"k-01 head: {_git(world.motor, 'rev-parse', 'HEAD')}"
    )
    assert not receipt.exists(), f"k-01 recibo: {receipt}"


@pytest.mark.parametrize("kind", ["parcial", "vacia"], ids=["parcial", "vacia"])
def test_428k_k02_what_ran_decides(tmp_path: Path, monkeypatch, kind: str) -> None:
    """The second derivation decides whether released tests actually ran.

    Before: DIFF has two real test nodes and is released by the preceding run.
    During: preserves the first derivation and alters only the execution-time
        derivation according to the parametrized case.
    After: integration is blocked, the derivation runs twice, and no receipt is
        written.
    """
    world = _428k_world(tmp_path)
    head_before, receipt = _428k_head_and_receipt(world)
    original = sp.derive_ticket_focales
    derivations = []

    def derive(*args, **kwargs):
        result = original(*args, **kwargs)
        derivations.append(result)
        if len(derivations) == 2:
            result = dict(result)
            result["candidates"] = (
                ["tests/unit/test_diff_428a.py::test_uno"] if kind == "parcial" else []
            )
            if kind == "vacia":
                result["status"] = "empty"
        return result

    monkeypatch.setattr(sp, "derive_ticket_focales", derive)
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    rc, lines = it.integrate(
        TICKET,
        "candidate",
        world.destino,
        world.motor,
        soltadas=["tests/unit/test_diff_428a.py"],
    )
    assert rc == 1, f"k-02 rc: {rc} {lines}"
    assert lines[0] == (
        "FAIL la tanda solto pruebas que la puerta no corre: "
        "tests/unit/test_diff_428a.py"
    ), f"k-02 mensaje: {lines}"
    assert len(derivations) == 2, f"k-02 derivaciones: {len(derivations)}"
    expected_calls = (
        [["tests/unit/test_diff_428a.py::test_uno"]] if kind == "parcial" else []
    )
    assert calls == expected_calls, f"k-02 lanzadas: {calls}"
    assert _git(world.motor, "rev-parse", "HEAD") == head_before, (
        f"k-02 head: {_git(world.motor, 'rev-parse', 'HEAD')}"
    )
    assert not receipt.exists(), f"k-02 recibo: {receipt}"


@pytest.mark.parametrize("duration", [1, 900], ids=["verde", "cortada"])
def test_428k_k03_the_second_part_does_not_count(
    tmp_path: Path, monkeypatch, duration: float
) -> None:
    """A released reader in the second tranche is never accepted as first-tranche work.

    Before: the changed source is read only by a real second-tranche test.
    During: runs the same integration with either a completing or cut clock.
    After: the released reader blocks and the production runner records no run.
    """
    reader = "tests/unit/test_reader_428k.py"
    world = _428e_reader_world(tmp_path, "docs/y.md", reader)
    head_before, receipt = _428k_head_and_receipt(world)
    calls = _428e_reloj(monkeypatch, {reader: duration})
    rc, lines = it.integrate(
        TICKET, "candidate", world.destino, world.motor, soltadas=[reader]
    )
    assert rc == 1, f"k-03 rc: {rc} {lines}"
    assert lines[0] == (
        "FAIL la tanda solto pruebas que la puerta no corre: " + reader
    ), f"k-03 mensaje: {lines}"
    assert calls == [], f"k-03 lanzadas: {calls}"
    assert _git(world.motor, "rev-parse", "HEAD") == head_before, (
        f"k-03 head: {_git(world.motor, 'rev-parse', 'HEAD')}"
    )
    assert not receipt.exists(), f"k-03 recibo: {receipt}"


@pytest.mark.parametrize(
    "kind, expected_rc",
    [("todas", 0), ("entera", 0), ("menos_una", 1), ("no_existe", 1)],
    ids=["todas", "entera", "menos_una", "no_existe"],
)
def test_428k_k04_the_whole_file_must_run(
    tmp_path: Path, monkeypatch, kind: str, expected_rc: int
) -> None:
    """A released file is covered only by all its first-tranche nodes.

    Before: DIFF has two nodes, with optional derived-candidate substitutions.
    During: integrates under each whole-file coverage scenario.
    After: only complete coverage integrates; failures name the missing release.
    """
    world = _428k_world(tmp_path)
    head_before, receipt = _428k_head_and_receipt(world)
    diff = "tests/unit/test_diff_428a.py"
    if kind in {"entera", "menos_una"}:
        original = sp.derive_ticket_focales

        def derive(*args, **kwargs):
            result = dict(original(*args, **kwargs))
            result["candidates"] = [diff] if kind == "entera" else [f"{diff}::test_uno"]
            return result

        monkeypatch.setattr(sp, "derive_ticket_focales", derive)
    released = [diff]
    if kind == "no_existe":
        released.append("tests/unit/test_no_existe_428k.py")
    calls = []
    _spy_run_candidates(monkeypatch, calls)
    rc, lines = it.integrate(
        TICKET, "candidate", world.destino, world.motor, soltadas=released
    )
    assert rc == expected_rc, f"k-04 rc: {rc} {lines}"
    if expected_rc == 0:
        assert lines[0].startswith("OK"), f"k-04 mensaje: {lines}"
        assert _git(world.motor, "rev-parse", "HEAD") == world.tip, (
            f"k-04 head: {_git(world.motor, 'rev-parse', 'HEAD')}"
        )
    else:
        missing = diff if kind == "menos_una" else released[-1]
        assert lines[0] == (
            "FAIL la tanda solto pruebas que la puerta no corre: " + missing
        ), f"k-04 mensaje: {lines}"
        assert _git(world.motor, "rev-parse", "HEAD") == head_before, (
            f"k-04 head: {_git(world.motor, 'rev-parse', 'HEAD')}"
        )
    assert receipt.exists() if expected_rc == 0 else not receipt.exists(), (
        f"k-04 recibo: {receipt}"
    )


@pytest.mark.parametrize(
    "kind",
    ["argumentos", "attest", "check_family"],
    ids=["argumentos", "attest", "check_family"],
)
def test_428k_k05_without_released_as_today(
    tmp_path: Path, monkeypatch, capsys, kind: str
) -> None:
    """The legacy call shape remains unchanged and soltadas is integration-only.

    Before: a normal candidate is ready for the public main entry point.
    During: spies on the focal gate for the no-option call and checks both veto
        branches for attest and check-family.
    After: the legacy gate receives five positional arguments and the vetoes
        return rc 2 with the exact contract line.
    """
    world = _428k_world(tmp_path)
    if kind == "argumentos":
        head_before = _git(world.motor, "rev-parse", "HEAD")
        captured = []
        calls = []
        _spy_run_candidates(monkeypatch, calls)
        original_gate = it._ticket_window_focales_gate

        def gate(*args, **kwargs):
            captured.append((list(args), kwargs))
            return original_gate(*args, **kwargs)

        monkeypatch.setattr(it, "_ticket_window_focales_gate", gate)
    option = (
        []
        if kind == "argumentos"
        else [
            "--soltadas",
            "tests/unit/test_diff_428a.py",
            "--attest" if kind == "attest" else "--check-family",
        ]
    )
    rc = it.main(
        [
            "--ticket",
            TICKET,
            "--candidate",
            "candidate",
            "--project-root",
            str(world.destino),
            "--motor-root",
            str(world.motor),
            *option,
        ]
    )
    stdout = capsys.readouterr().out.splitlines()
    if kind == "argumentos":
        assert len(captured) == 1, f"k-05 argumentos: {captured}"
        assert captured[0] == (
            [world.motor.resolve(), "integrate", head_before, world.tip, None],
            {},
        ), f"k-05 argumentos: {captured}"
        assert rc == 0, f"k-05 rc: {rc} {stdout}"
        assert any(
            line.startswith("OK 2 focal(es) derivados en verde: ") for line in stdout
        ), f"k-05 salida: {stdout}"
        assert calls == [
            [
                "tests/unit/test_diff_428a.py::test_dos",
                "tests/unit/test_diff_428a.py::test_uno",
            ]
        ], f"k-05 lanzadas: {calls}"
    else:
        assert stdout[0] == "NO VERIFICABLE --soltadas solo vale al integrar", (
            f"k-05 mensaje: {stdout}"
        )
        assert rc == 2, f"k-05 rc: {rc} {stdout}"
