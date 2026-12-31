"""Pruebas del mundo de juguete para WOT-2026-232v, entrega E1.

Before: cada caso crea un vuelo aislado con roster, registro y HEAD medible.
During: la entrada normal ``paquete_relevo.main`` llama al ejecutor de hijos
    inyectado solo donde el caso no necesita un programa externo real.
After: cada caso comprueba rc y un efecto observable, y deja los mutantes
    fuera del vuelo de prueba.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from scripts.flight import paquete_relevo as pr

from tests._espera import TOPE_COLGADO_S, hasta
from tests._repo_templates import RepoTemplates


OUT = "CO-10"
IN = "CO-11"
ACTOR = "CO-9"
OUT_THREAD = "mcp:launch:" + "0" * 64
IN_THREAD = "mcp:launch:" + "1" * 64
ACTOR_THREAD = "mcp:launch:" + "2" * 64
HEAD = "a" * 40
REAL_REHEARSAL_OUTPUT = (
    "PARIDAD ARRANQUE: rc 0\n"
    "ESTADO FIRMADO: rc 0\n"
    "HANDOFF: ok\n"
    "ARRANQUE VALORES: ok\n"
    "TRAS FASE A guard acting=CO-11: rc 0 [roster-check] OK: roster y acting_thread coinciden\n"
    "TRAS FASE A guard acting=CO-10 (control: debe FALLAR, ya no es la coordinadora): rc 1\n"
    "TRAS FASE B guard acting=CO-11: rc 0 [roster-check] OK: roster y acting_thread coinciden\n"
    "roster final: orquestador CO-11 ACTIVO | supervisor CO-10 | cascada ['CO-9', 'CO-8']\n"
    "registro final: orquestador_activo CO-11 | autoridad intacta: True | cadena_consulta [(1, 'CO-10'), (2, 'CO-9')]\n"
    "CONTROL NEGATIVO (roster rotado, registro NO): rc 1 (debe ser 1) ch:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' |   - (e) supervisor 'mcp:launch:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' no coincide con el esperado 'mcp:launch:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' (predecesor del orquestador)\n"
    "FICHEROS REALES INTACTOS: True {'flight_roster.json': '08c0e3c5dffc', 'session_registry.json': '609f0f27aba6', 'roster_changes.jsonl': 'e3b0c44298fc'}\n"
)


class ToyExecutor:
    """Programa sustituto limitado a efectos observables del mundo de juguete."""

    def __init__(
        self,
        flight: Path,
        *,
        rehearsal: str = "ok",
        writes: str | None = None,
        rehearsal_output: str | None = None,
        phase_rc: int = 0,
        phase_journal: bool = True,
        phase_mutates_roster: bool = False,
        phase_mutates_registry: bool = False,
        phase_writes_changes: bool = False,
        fail_name: str | None = None,
        empty_name: str | None = None,
        empty_render: bool = False,
        rollback_journal: bool = True,
        ctx_outputs: list[str] | None = None,
        ctx_rc: int = 0,
    ):
        self.flight = flight
        self.rehearsal = rehearsal
        self.writes = writes
        self.rehearsal_output = rehearsal_output
        self.phase_rc = phase_rc
        self.phase_journal = phase_journal
        self.phase_mutates_roster = phase_mutates_roster
        self.phase_mutates_registry = phase_mutates_registry
        self.phase_writes_changes = phase_writes_changes
        self.fail_name = fail_name
        self.empty_name = empty_name
        self.empty_render = empty_render
        self.rollback_journal = rollback_journal
        self.ctx_outputs = list(ctx_outputs or [])
        self.ctx_rc = ctx_rc
        self.now = lambda: dt.datetime.now(dt.timezone.utc)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], _cwd: Path, _env: dict[str, str]):  # noqa: C901
        """Registra una llamada y reproduce solo la salida contratada del hijo."""
        self.calls.append(list(argv))
        name = Path(argv[1]).name
        if name == "ctx_tick.py":
            output = self.ctx_outputs.pop(0) if self.ctx_outputs else ""
            return self.ctx_rc, output, ""
        if name == "gen_brief_roles.py":
            if self.fail_name == name:
                return 1, "gen fallo\n", ""
            if "--comprobar" in argv:
                if self.empty_name == name:
                    return 0, "", ""
                return 0, "comprobado\n", ""
            self._write(argv, "--out", b"ARRANQUE de juguete\n")
            return 0, "", ""
        if name == "render_latido.py":
            if self.fail_name == name:
                return 1, "render fallo\n", ""
            if self.empty_render and "--from-template" in argv:
                self._write(argv, "--out", b"")
                return 0, "", ""
            if self.empty_name == name and "--from-template" in argv:
                return 0, "", ""
            self._write(argv, "--out", b"HANDOFF de juguete\n")
            return 0, "", ""
        if name == "check_latido_alert_wiring.py":
            if self.fail_name == name:
                return 1, "wiring fallo\n", ""
            if self.empty_name == name:
                return 0, "", ""
            return 0, "latido-check: OK\n", ""
        if name == "rotate_coordinator_real.py" and "--rehearsal" in argv:
            if self.writes:
                (self.flight / self.writes).write_bytes(b"mutado\n")
            output = self.rehearsal_output or REAL_REHEARSAL_OUTPUT
            if self.rehearsal != "ok":
                return 1, output, ""
            return 0, output, ""
        if name == "rotate_coordinator_real.py" and "--apply-phase" in argv:

            def value(flag: str) -> str:
                return argv[argv.index(flag) + 1]

            if self.phase_mutates_roster:
                self.flight.joinpath("flight_roster.json").write_text(
                    "{}\n", encoding="utf-8"
                )
            if self.phase_mutates_registry:
                self.flight.joinpath("session_registry.json").write_text(
                    "{}\n", encoding="utf-8"
                )
            if self.phase_writes_changes:
                with self.flight.joinpath("roster_changes.jsonl").open(
                    "a", encoding="utf-8", newline="\n"
                ) as handle:
                    handle.write('{"toy": true}\n')
                self.flight.joinpath("relevo_journal.json").write_text(
                    "{\n", encoding="utf-8"
                )
            if self.phase_journal:
                phase = value("--apply-phase")
                state = (
                    f"{phase}_DONE" if self.phase_rc == 0 or phase == "A" else "A_DONE"
                )
                self.flight.joinpath("relevo_journal.json").write_text(
                    json.dumps(
                        {
                            "relevo_id": "CO-10->CO-11:toy",
                            "out_code": value("--out-code"),
                            "out_thread": value("--out-thread"),
                            "in_code": value("--in-code"),
                            "in_thread": value("--in-thread"),
                            "actor_code": value("--actor"),
                            "actor_thread": value("--actor-thread"),
                            "phase_a_ts": self.now().isoformat(),
                            "ack_deadline": (
                                self.now() + dt.timedelta(seconds=900)
                            ).isoformat(),
                            "state": state,
                        }
                    ),
                    encoding="utf-8",
                )
            return self.phase_rc, "fase A juguete\n", ""
        if name == "rotate_coordinator_real.py" and "--rollback" in argv:
            if self.fail_name == name:
                return 1, "rollback fallo\n", ""
            _write(
                self.flight / "flight_roster.json",
                {
                    "flight_id": "vuelo-toy",
                    "active_roles": {
                        "orquestador": {"session_code": OUT, "threadId": OUT_THREAD},
                        "supervisor": {"session_code": ACTOR, "threadId": ACTOR_THREAD},
                    },
                },
            )
            if self.rollback_journal:
                _write(
                    self.flight / "relevo_journal.json",
                    {
                        "relevo_id": "CO-10->CO-11:toy",
                        "out_code": OUT,
                        "out_thread": OUT_THREAD,
                        "in_code": IN,
                        "in_thread": IN_THREAD,
                        "actor_code": ACTOR,
                        "actor_thread": ACTOR_THREAD,
                        "state": "RB_DONE",
                        "rollback_ts": self.now().isoformat(),
                    },
                )
            return 0, "rollback juguete\n", ""
        return 0, "", ""

    @staticmethod
    def _write(argv: list[str], option: str, data: bytes) -> None:
        """Escribe el destino declarado por la llamada normal del paquete."""
        path = Path(argv[argv.index(option) + 1])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _write(path: Path, value: object) -> None:
    """Escribe JSON UTF-8 con LF en la forma de los programas del motor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _git(cwd: Path, *args: str) -> str:
    """Ejecuta git con identidad efimera y hooks desactivados."""
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=toy",
            "-c",
            "user.email=toy@example.invalid",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stdout + result.stderr)
    return result.stdout.strip()


def _run_real(
    argv: list[object], cwd: Path, *, state_db: Path | None = None
) -> tuple[int, str]:
    """Llama a un programa real sin heredar rutas del entorno del IDE."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "AGENT_PROJECT_ROOT",
            "PYTHONPATH",
            "FLIGHT_ROSTER_PATH",
            "__PYVENV_LAUNCHER__",
        }
    }
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    if state_db is not None:
        env["T3_STATE_DB"] = str(state_db)
    result = subprocess.run(
        [str(value) for value in argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


def _real_world(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    """Monta repositorios y vuelo reales siguiendo el mundo de aceptacion."""
    source = Path(__file__).resolve().parents[2]
    motor = tmp_path / "motor"
    destino = tmp_path / "destino"
    files = subprocess.run(
        [
            "git",
            "ls-files",
            "-co",
            "--exclude-standard",
            "--",
            "scripts",
            "prompts",
            ".agent",
            "bus",
            "runtime",
        ],
        cwd=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.splitlines()
    for relative in files:
        origin = source / relative
        if origin.is_file():
            target = motor / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, target)
    motor.mkdir(exist_ok=True)
    destino.mkdir(exist_ok=True)
    _git(motor, "init", "-q", "-b", "vuelo")
    _git(motor, "config", "core.autocrlf", "false")
    _git(motor, "add", "-A", "-f")
    _git(motor, "commit", "-qm", "base", "--no-verify")
    flight = destino / ".agent" / "runtime" / "flight" / "vuelo-toy"
    (flight / "diseno").mkdir(parents=True)
    (destino / ".agent" / "collaboration").mkdir(parents=True)
    (destino / ".agent" / "collaboration" / "backlog.md").write_text(
        "| a |\n", encoding="utf-8"
    )
    ids = {
        "CO-10": OUT_THREAD,
        "CO-9": ACTOR_THREAD,
        "CO-8": "mcp:launch:" + "3" * 64,
        "CO-11": IN_THREAD,
    }

    def role(code: str, predecessor: str | None) -> dict[str, object]:
        return {
            "threadId": ids[code],
            "session_code": code,
            "since": "2026-12-26T06:00:00+01:00",
            "set_by": "toy",
            "predecessor_threadId": ids[predecessor] if predecessor else None,
            "version": 1,
            "status": "active",
        }

    _write(
        flight / "flight_roster.json",
        {
            "flight_id": flight.name,
            "active_roles": {
                "orquestador": {
                    **role("CO-10", "CO-9"),
                    "approved_by": "toy",
                    "estado": "ACTIVO",
                },
                "supervisor": role("CO-9", "CO-8"),
                "ancestro_directo": {"threadId": ids["CO-8"], "session_code": "CO-8"},
            },
            "cadena_contexto": [{"threadId": ids["CO-8"], "session_code": "CO-8"}],
        },
    )

    def session(code: str, role_name: str, status: str) -> dict[str, str]:
        return {
            "code": code,
            "role": role_name,
            "slot": "coordinadora-" + code[3:],
            "threadId": ids[code],
            "started": "2026-12-26T06:00:00+01:00",
            "status": status,
        }

    _write(
        flight / "session_registry.json",
        {
            "autoridad": {"owner": "toy"},
            "orquestador_activo": "CO-10",
            "cadena_consulta": {"desde_orquestador": []},
            "sessions": [
                session("CO-10", "orquestadora", "ACTIVA"),
                session("CO-9", "supervisora", "ACTIVA"),
                session("CO-8", "orquestadora", "CASCADA"),
                session("CO-11", "orquestadora", "PENDIENTE"),
            ],
        },
    )
    (flight / "roster_changes.jsonl").write_text("", encoding="utf-8", newline="\n")
    (destino / ".agent" / "collaboration" / "backlog.md").write_text(
        "| a |\n", encoding="utf-8", newline="\n"
    )
    (flight / "diseno" / "orden.md").write_text("x\n", encoding="utf-8", newline="\n")
    ops = tmp_path / "ops"
    codex = tmp_path / "codex"
    ops.mkdir()
    codex.mkdir()
    (tmp_path / "monitor.ps1").write_text("x\n", encoding="utf-8", newline="\n")
    (tmp_path / "probe.py").write_text("x\n", encoding="utf-8", newline="\n")
    rc, output = _run_real(
        [
            sys.executable,
            motor / "scripts/flight/sign_relevo_state.py",
            "--emit",
            "--out",
            flight / "diseno/ESTADO_RELEVO_VIGENTE.json",
            "--rol",
            "coordinadora",
            "--hilo",
            ids["CO-11"],
            "--runtime-mode",
            "engine-dev",
            "--delivery-authority",
            "toy",
            "--mensaje-id",
            "toy",
            "--comando",
            f'"{sys.executable}" "{motor}/scripts/flight/sign_relevo_state.py" --selfcheck',
        ],
        motor,
    )
    if rc != 0:
        raise RuntimeError(output)
    _git(destino, "init", "-q", "-b", "main")
    _git(destino, "add", "-A", "-f")
    _git(destino, "commit", "-qm", "base", "--no-verify")
    return motor, destino, flight, ops, ids


def _real_step(
    motor: Path,
    flight: Path,
    ops: Path,
    base: Path,
    *parts: object,
    interpreter: Path | None = None,
    in_code: str = IN,
    in_thread: str = IN_THREAD,
    monitor: Path | None = None,
    probe: Path | None = None,
    codex_home: Path | None = None,
) -> tuple[int, str]:
    """Ejecuta la entrada CLI real del paquete en el vuelo de juguete."""
    root = base.parent
    command = [
        interpreter or Path(sys.executable),
        "-B",
        motor / "scripts/flight/paquete_relevo.py",
        *parts,
        "--flight-dir",
        flight,
        "--motor-root",
        motor,
        "--ops-dir",
        ops,
        "--in-code",
        in_code,
        "--in-thread",
        in_thread,
        "--approved-by",
        "order:orden#e2e",
        "--monitor",
        monitor or root / "monitor.ps1",
        "--probe",
        probe or root / "probe.py",
        "--codex-home",
        codex_home or root / "codex",
    ]
    return _run_real(command, base, state_db=base / "t3.sqlite")


_PLANTILLAS = RepoTemplates("w601d-paquete-")


def _world(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Before: ``tmp_path`` no tiene ni motor ni destino.
    During: copia los dos, montados una vez por proceso.
    After: devuelve motor, destino y vuelo que solo son de esta prueba.
    """
    _PLANTILLAS.copy("world", _build_world, tmp_path)
    destino = tmp_path / "destino"
    return tmp_path / "motor", destino, destino / ".agent/runtime/flight/vuelo-toy"


def _build_world(tmp_path: Path) -> None:
    """Monta motor, destino y vuelo efimeros con las identidades del relevo."""
    motor = tmp_path / "motor"
    flight = tmp_path / "destino" / ".agent" / "runtime" / "flight" / "vuelo-toy"
    destino = flight.parents[3]
    for path in (
        motor,
        flight / "diseno",
        flight / "ops",
        flight / "monitor",
        flight / "probe",
        flight / "codex",
    ):
        path.mkdir(parents=True, exist_ok=True)
    _write(
        flight / "flight_roster.json",
        {
            "flight_id": "vuelo-toy",
            "active_roles": {
                "orquestador": {"session_code": OUT, "threadId": OUT_THREAD},
                "supervisor": {"session_code": ACTOR, "threadId": ACTOR_THREAD},
            },
        },
    )
    _write(flight / "session_registry.json", {"sessions": []})
    (flight / "roster_changes.jsonl").write_text("", encoding="utf-8", newline="\n")
    (motor / "base.txt").write_text("base\n", encoding="utf-8", newline="\n")
    _git(motor, "init", "-q", "-b", "vuelo")
    _git(motor, "add", "-A", "-f")
    _git(motor, "commit", "-qm", "base", "--no-verify")
    _git(destino, "init", "-q", "-b", "main")
    _git(destino, "add", "-A", "-f")
    _git(destino, "commit", "-qm", "base", "--no-verify")


def _invoke(
    monkeypatch,
    flight: Path,
    motor: Path,
    executor: ToyExecutor,
    *parts: str,
    sleep=None,
    now=None,
    **extra: str,
) -> int:
    """Llama a la entrada normal con reloj, HEAD y dependencias de juguete."""
    argv = [
        parts[0],
        *parts[1:],
        "--flight-dir",
        str(flight),
        "--motor-root",
        str(motor),
        "--ops-dir",
        str(flight / "ops"),
        "--in-code",
        IN,
        "--in-thread",
        IN_THREAD,
        "--monitor",
        str(flight / "monitor"),
        "--probe",
        str(flight / "probe"),
        "--codex-home",
        str(flight / "codex"),
        "--approved-by",
        "order:toy#case",
    ]
    for key, value in extra.items():
        argv.extend((f"--{key.replace('_', '-')}", value))
    raw_sleep = sleep or (lambda _seconds: None)
    sleep_calls = 0

    def bounded_sleep(seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 50:
            raise AssertionError("espera sin fin")
        raw_sleep(seconds)

    env = pr.Entorno(
        ahora=now or (lambda: dt.datetime.now(dt.timezone.utc)),
        dormir=bounded_sleep,
        ejecuta=executor,
    )
    executor.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
    return pr.main(argv, env)


def _prepare(monkeypatch, flight: Path, motor: Path, executor: ToyExecutor) -> int:
    """Ejecuta preparar por la entrada normal."""
    return _invoke(monkeypatch, flight, motor, executor, "preparar")


def _rehearse(monkeypatch, flight: Path, motor: Path, executor: ToyExecutor) -> int:
    """Deja ARRANQUE/HANDOFF y ejecuta ensayar."""
    if (
        not list((flight / "diseno").glob("ARRANQUE_*.md"))
        and _prepare(monkeypatch, flight, motor, executor) != 0
    ):
        return 2
    return _invoke(monkeypatch, flight, motor, executor, "ensayar")


def test_232v_v01_dia_preparar_ensayar(tmp_path: Path, monkeypatch) -> None:
    """Los tres pasos reales dejan documentos y tres recibos."""
    motor, destino, flight, ops, ids = _real_world(tmp_path)
    common = ["--in-code", "CO-11", "--in-thread", ids["CO-11"]]
    cupo = [
        "--monitor",
        tmp_path / "monitor.ps1",
        "--probe",
        tmp_path / "probe.py",
        "--codex-home",
        tmp_path / "codex",
    ]
    assert _real_step(motor, flight, ops, destino, "dia")[0] == 0
    assert _real_step(motor, flight, ops, destino, "preparar", *common, *cupo)[0] == 0
    assert (
        _real_step(
            motor,
            flight,
            ops,
            destino,
            "ensayar",
            *common,
            "--approved-by",
            "order:orden#ancla",
        )[0]
        == 0
    )
    records = [
        json.loads(line)
        for line in (ops / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(records) == 3
    head = _git(motor, "rev-parse", "HEAD")
    assert all(record["head"] == head for record in records)
    assert records[1]["sha12"]["arranque"] and records[1]["sha12"]["handoff"]
    assert records[2]["sha12"]["arranque"] and records[2]["sha12"]["handoff"]
    assert records[0]["sha12"]["manifiesto"]
    assert "sha12_escrito" not in records[0]
    assert "sha12_ensayado" not in records[0]
    assert list((flight / "diseno").glob("ARRANQUE_*.md"))
    assert (flight / "diseno" / "HANDOFF_CO-11.md").is_file()


def test_232v_v01b_preparar_no_mueve_documentos(tmp_path: Path, monkeypatch) -> None:
    """Preparar conserva documentos ajenos y solo anade sus dos salidas."""
    motor, _destino, flight = _world(tmp_path)
    old = {
        name: flight / "diseno" / name
        for name in (
            "ARRANQUE_CO-7_20261225.md",
            "HANDOFF_CO-7.md",
            "HANDOFF_CO-10_BORRADOR_x.md",
        )
    }
    for path in old.values():
        path.write_bytes(b"centinela\n")
    before = {
        path.relative_to(flight / "diseno").as_posix()
        for path in (flight / "diseno").rglob("*")
        if path.is_file()
    }
    assert _prepare(monkeypatch, flight, motor, ToyExecutor(flight)) == 0
    assert all(path.read_bytes() == b"centinela\n" for path in old.values())
    after = {
        path.relative_to(flight / "diseno").as_posix()
        for path in (flight / "diseno").rglob("*")
        if path.is_file()
    }
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    assert after - before == {
        f"ARRANQUE_{IN}_{today}.md",
        f"HANDOFF_{IN}.md",
    }
    assert not any(
        "centinela" in path.read_text(encoding="utf-8")
        for path in (flight / "diseno").rglob("*")
        if path.is_file() and path not in old.values()
    )


def test_232v_v02_guard_co7_rechaza(tmp_path: Path, monkeypatch) -> None:
    """co7 produce rc 2 sin llamar programas."""
    motor, _destino, flight = _world(tmp_path)
    path = flight / "diseno" / "co7" / "monitor"
    path.mkdir(parents=True)
    executor = ToyExecutor(flight)
    assert (
        _invoke(monkeypatch, flight, motor, executor, "preparar", monitor=str(path))
        == 2
    )
    assert executor.calls == []


def test_232v_v02_guard_co9_actor_pasa(tmp_path: Path, monkeypatch) -> None:
    """co9 del actor pasa la guarda."""
    motor, _destino, flight = _world(tmp_path)
    path = flight / "diseno" / "co9" / "monitor"
    path.mkdir(parents=True)
    executor = ToyExecutor(flight)
    assert (
        _invoke(monkeypatch, flight, motor, executor, "preparar", monitor=str(path))
        == 0
    )
    assert len(executor.calls) == 2


def test_232v_v02_guard_copias_no_es_sesion(tmp_path: Path, monkeypatch) -> None:
    """copias no se confunde con una sesion co numerica."""
    motor, _destino, flight = _world(tmp_path)
    path = flight / "diseno" / "copias" / "monitor"
    path.mkdir(parents=True)
    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            ToyExecutor(flight),
            "preparar",
            monitor=str(path),
        )
        == 0
    )


@pytest.mark.parametrize(
    "paso, subpaso",
    [("ack", None), ("fase", "B"), ("volver", None)],
    ids=["ack", "fase-B", "volver"],
)
def test_232v_v02c_guard_usa_actor_del_diario(
    tmp_path: Path, monkeypatch, capsys, paso: str, subpaso: str | None
) -> None:
    """Tras rotar, las rutas del actor pasan y las de la saliente fallan."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="A_DONE")
    if paso == "ack":
        database = tmp_path / "statev2.sqlite"
        _create_ack_store(database)
        monkeypatch.setenv("T3_STATE_DB", str(database))
    elif paso == "fase":
        journal_path = flight / "relevo_journal.json"
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        journal["ack_deadline"] = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)
        ).isoformat()
        _write(journal_path, journal)
    actor_ops = flight / "diseno" / "co9" / "ops"
    old_ops = flight / "diseno" / "co10" / "ops"
    actor_ops.mkdir(parents=True)
    old_ops.mkdir(parents=True)
    source_log = flight / "ops" / "relevo_pasos.jsonl"
    shutil.copy2(source_log, actor_ops / source_log.name)
    shutil.copy2(source_log, old_ops / source_log.name)
    parts = (paso,) if subpaso is None else (paso, subpaso)
    actor_rc = _invoke(
        monkeypatch,
        flight,
        motor,
        executor,
        *parts,
        ops_dir=str(actor_ops),
    )
    actor_output = capsys.readouterr().out
    assert actor_rc == 0, actor_output
    capsys.readouterr()
    assert (
        _invoke(monkeypatch, flight, motor, executor, *parts, ops_dir=str(old_ops)) == 2
    )
    assert "ops-dir cae en la sesion de otra persona" in capsys.readouterr().out


@pytest.mark.parametrize(
    "state,actor_dir,expected",
    [
        ("A_DONE", "co9", 0),
        ("A_DONE", "co10", 2),
        ("B_DONE", "co9", 0),
        ("B_DONE", "co10", 0),
        ("B_DONE", "co8", 2),
    ],
    ids=["A-actor", "A-saliente", "B-actor", "B-roster", "B-tercera"],
)
def test_232v_v02e_guard_estado_diario_y_roster(
    tmp_path: Path, monkeypatch, capsys, state: str, actor_dir: str, expected: int
) -> None:
    """estado acepta las sesiones autorizadas por el diario y el roster."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight, state=state)
    ops_dir = flight / "diseno" / actor_dir / "ops"
    ops_dir.mkdir(parents=True)
    result = _invoke(
        monkeypatch, flight, motor, ToyExecutor(flight), "estado", ops_dir=str(ops_dir)
    )
    assert result == expected
    output = capsys.readouterr().out
    if expected == 2:
        assert "ops-dir cae en la sesion de otra persona" in output


def test_232v_v03b_ensayar_head_nuevo(tmp_path: Path, monkeypatch, capsys) -> None:
    """Un commit nuevo real manda repetir preparar y no rota."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    (motor / "nuevo.txt").write_text("nuevo\n", encoding="utf-8", newline="\n")
    _git(motor, "add", "nuevo.txt")
    _git(motor, "commit", "-qm", "nuevo", "--no-verify")
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
    assert "repetir preparar" in capsys.readouterr().out
    assert not any("rotate_coordinator_real.py" in call[1] for call in executor.calls)


def test_232v_v04a_ensayo_backups_fuera(tmp_path: Path, monkeypatch) -> None:
    """Ensayar queda fuera del vuelo y conserva copias previas de fase A."""
    motor, _destino, flight = _world(tmp_path)
    copies = flight / "diseno" / "co9" / "relevo_copias"
    copies.mkdir(parents=True)
    previous = {
        name: copies / name for name in ("flight_roster.json", "session_registry.json")
    }
    for index, path in enumerate(previous.values()):
        path.write_bytes(f"anterior-{index}\n".encode())
    before = {path: path.read_bytes() for path in previous.values()}
    executor = ToyExecutor(flight)
    assert _rehearse(monkeypatch, flight, motor, executor) == 0
    rehearsal = next(call for call in executor.calls if "--rehearsal" in call)
    backup = Path(rehearsal[rehearsal.index("--backups-dir") + 1])
    assert not backup.is_relative_to(flight)
    assert {path: path.read_bytes() for path in previous.values()} == before


@pytest.mark.parametrize(
    "writes",
    [
        "flight_roster.json",
        "session_registry.json",
        "relevo_journal.json",
        "roster_changes.jsonl",
    ],
    ids=["roster", "registro", "diario", "cambios"],
)
def test_232v_v04b_rehearsal_escritura(
    tmp_path: Path, monkeypatch, capsys, writes: str
) -> None:
    """Cada escritura protegida da rc 2 y nombra su fichero."""
    motor, _destino, flight = _world(tmp_path)
    assert (
        _rehearse(monkeypatch, flight, motor, ToyExecutor(flight, writes=writes)) == 2
    )
    output = capsys.readouterr().out
    assert writes in output
    assert "modifico el vuelo" in output


def test_232v_v04d_ensayar_rc1(tmp_path: Path, monkeypatch, capsys) -> None:
    """salida buena con rc 1 no se acepta como ensayo."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, rehearsal="PARIDAD ARRANQUE: rc 0\n")
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
    assert "rc 1" in capsys.readouterr().out


class Executor232z(ToyExecutor):
    """
    Before: recibe una excepcion, una retencion o una entrada en la copia temporal.
    During: registra la carpeta, escribe la copia, entra si se pide y delega.
    After: conserva la copia abierta solo cuando el caso 232z lo solicita.
    """

    def __init__(
        self, flight: Path, *, lanza=None, retiene: bool = False, entra=None, **kwargs
    ):
        super().__init__(flight, **kwargs)
        self.lanza = lanza
        self.retiene = retiene
        self.entra = entra
        self.backup: Path | None = None
        self.backup_was_dir = False
        self.backup_contents: tuple[Path, ...] = ()
        self.opened = None

    def __call__(self, argv: list[str], cwd: Path, env: dict[str, str]):
        if Path(argv[1]).name == "rotate_coordinator_real.py" and "--rehearsal" in argv:
            self.backup = Path(argv[argv.index("--backups-dir") + 1])
            self.backup_was_dir = self.backup.is_dir()
            if self.backup_was_dir:
                self.backup_contents = tuple(self.backup.iterdir())
            (self.backup / "flight_roster.json.pre").write_bytes(b"copia\n")
            nested = self.backup / "anidada_232z"
            nested.mkdir()
            (nested / "otro.txt").write_bytes(b"otro\n")
            if self.entra is not None:
                self.entra(self.backup)
            if self.retiene:
                self.opened = (self.backup / "flight_roster.json.pre").open("rb")
            if self.lanza is not None:
                raise self.lanza
        return super().__call__(argv, cwd, env)


def _temporal_232z(tmp_path: Path, monkeypatch) -> Path:
    """
    Before: el modulo puede elegir una carpeta temporal del sistema.
    During: se prepara una carpeta ajena y se sustituye tempfile.tempdir.
    After: devuelve la carpeta cuyo contenido debe sobrevivir al ensayo.
    """

    temporal = tmp_path / "temporal"
    ajena = temporal / "relevo_ensayo_ajena"
    ajena.mkdir(parents=True)
    (ajena / "conocido.txt").write_bytes(b"contenido conocido\n")
    monkeypatch.setattr(pr.tempfile, "tempdir", str(temporal))
    return temporal


def _foto_232z(temporal: Path) -> dict[Path, bytes | None]:
    """
    Before: temporal contiene carpetas y ficheros del ensayo.
    During: recorre todo el arbol y guarda bytes o None para cada ruta relativa.
    After: devuelve una foto completa que tambien distingue carpetas vacias.
    """

    return {
        path.relative_to(temporal): path.read_bytes() if path.is_file() else None
        for path in temporal.rglob("*")
    }


def test_232z_z01_ensayo_bueno_borra_su_carpeta(tmp_path: Path, monkeypatch) -> None:
    """
    Before: existe una carpeta ajena fuera del vuelo de juguete.
    During: preparar y ensayar usan un ejecutor que escribe en la copia recibida.
    After: la copia propia desaparece y la foto de la carpeta ajena no cambia.
    """

    motor, _destino, flight = _world(tmp_path)
    temporal = _temporal_232z(tmp_path, monkeypatch)
    before = _foto_232z(temporal)
    executor = Executor232z(flight)
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    rc = _invoke(monkeypatch, flight, motor, executor, "ensayar")
    assert rc == 0, f"z-01 rc: {rc}"
    assert (
        executor.backup_was_dir
        and executor.backup_contents == ()
        and executor.backup is not None
        and executor.backup.parent == temporal
        and executor.backup.name.startswith("relevo_ensayo_")
    ), f"z-01 al llamar: {executor.backup!r}, {executor.backup_contents!r}"
    assert not executor.backup.exists(), f"z-01 carpeta: {executor.backup!r}"
    after = _foto_232z(temporal)
    assert after == before, f"z-03 ajena: {after!r}"


@pytest.mark.parametrize(
    "caso",
    ["rotador-rc1", "sin-handoff", "no-arranca"],
    ids=["rotador-rc1", "sin-handoff", "no-arranca"],
)
def test_232z_z02_ensayo_que_falla_borra_su_carpeta(
    tmp_path: Path, monkeypatch, capsys, caso: str
) -> None:
    """
    Before: se prepara el vuelo y una carpeta ajena con contenido conocido.
    During: se inyecta un rc, una salida incompleta o una excepcion del rotador.
    After: ensayar devuelve rc 2, imprime su mensaje y limpia solo su copia.
    """

    motor, _destino, flight = _world(tmp_path)
    temporal = _temporal_232z(tmp_path, monkeypatch)
    before = _foto_232z(temporal)
    if caso == "rotador-rc1":
        executor = Executor232z(flight, rehearsal="falla")
        expected = "ensayo termino rc 1"
    elif caso == "sin-handoff":
        output = REAL_REHEARSAL_OUTPUT.replace("HANDOFF: ok\n", "")
        executor = Executor232z(flight, rehearsal_output=output)
        expected = "NO_MEDIDO ensayo: handoff ausente, ambiguo o con rc incorrecto"
    else:
        executor = Executor232z(flight, lanza=OSError("la orden no arranca"))
        expected = "la orden no arranca"
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    rc = _invoke(monkeypatch, flight, motor, executor, "ensayar")
    output = capsys.readouterr().out.splitlines()
    assert rc == 2, f"z-02 rc: {rc}"
    assert expected in output, f"z-02 mensaje: {output!r}"
    assert (
        executor.backup_was_dir
        and executor.backup_contents == ()
        and executor.backup is not None
        and executor.backup.parent == temporal
        and executor.backup.name.startswith("relevo_ensayo_")
    ), f"z-02 al llamar: {executor.backup!r}, {executor.backup_contents!r}"
    assert not executor.backup.exists(), f"z-02 carpeta: {executor.backup!r}"
    after = _foto_232z(temporal)
    assert after == before, f"z-03 ajena: {after!r}"


def test_232z_z04_no_poder_borrar_no_para_el_relevo(
    tmp_path: Path, monkeypatch
) -> None:
    """
    Before: la copia temporal contiene un fichero que puede quedar retenido.
    During: Windows lo mantiene abierto o el unlink sustituido rechaza borrarlo.
    After: ensayar termina con rc 0 y la copia retenida sigue en disco.
    """

    motor, _destino, flight = _world(tmp_path)
    _temporal_232z(tmp_path, monkeypatch)
    unlink_calls = []
    original_unlink = os.unlink

    def unlink_232z(path, *args, **kwargs):
        if Path(path).name == "flight_roster.json.pre":
            unlink_calls.append(path)
            raise PermissionError("copia retenida")
        return original_unlink(path, *args, **kwargs)

    if os.name != "nt":
        monkeypatch.setattr(os, "unlink", unlink_232z)
    executor = Executor232z(flight, retiene=os.name == "nt")
    try:
        assert _prepare(monkeypatch, flight, motor, executor) == 0
        rc = _invoke(monkeypatch, flight, motor, executor, "ensayar")
        assert rc == 0, f"z-04 rc: {rc}"
        assert (
            executor.backup is not None
            and (executor.backup / "flight_roster.json.pre").exists()
        ), f"z-04 retenida: {executor.backup!r}"
        if os.name != "nt":
            assert unlink_calls, f"z-04 retenida: {unlink_calls!r}"
    finally:
        if executor.opened is not None:
            executor.opened.close()


def test_232z_z04b_carpeta_retenida_no_para_el_relevo(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """
    Before: la copia temporal contiene una carpeta que puede quedar retenida.
    During: el ejecutor entra en la carpeta mientras el ensayo intenta borrarla.
    After: ensayar termina con rc 0 y Windows conserva la carpeta retenida.
    """

    motor, _destino, flight = _world(tmp_path)
    _temporal_232z(tmp_path, monkeypatch)
    executor = Executor232z(flight, entra=monkeypatch.chdir)
    try:
        assert _prepare(monkeypatch, flight, motor, executor) == 0
        rc = _invoke(monkeypatch, flight, motor, executor, "ensayar")
        lineas = [line for line in capsys.readouterr().out.splitlines() if line]
        assert rc == 0, f"z-04b rc: {rc} {lineas[-1]}"
        if os.name == "nt":
            assert executor.backup is not None and executor.backup.exists(), (
                f"z-04b retenida: {executor.backup!r}"
            )
    finally:
        monkeypatch.chdir(tmp_path)


def test_232v_v14_dia_mueve_solo_manifiesto(tmp_path: Path, monkeypatch) -> None:
    """Dia real mueve solo el manifiesto viejo y no el resto."""
    motor, destino, flight, ops, _ids = _real_world(tmp_path)
    old = flight / "diseno" / "MANIFIESTO_ARRANQUE_ROLES_20200101.md"
    other = flight / "diseno" / "otro_20200101.md"
    old.write_bytes(b"old\n")
    other.write_bytes(b"other\n")
    assert _real_step(motor, flight, ops, destino, "dia")[0] == 0
    assert not old.exists()
    assert other.read_bytes() == b"other\n"
    assert (
        flight / "diseno" / "co9" / "relevo_copias" / old.name
    ).read_bytes() == b"old\n"


def test_232v_v14b_dia_hoy_existente_conserva(tmp_path: Path, monkeypatch) -> None:
    """Dia real conserva el manifiesto de hoy existente."""
    motor, destino, flight, ops, _ids = _real_world(tmp_path)
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    target = flight / "diseno" / f"MANIFIESTO_ARRANQUE_ROLES_{today}.md"
    target.write_bytes(b"today\n")
    assert _real_step(motor, flight, ops, destino, "dia")[0] == 0
    assert target.read_bytes() == b"today\n"
    assert [path.name for path in (flight / "diseno").glob("MANIFIESTO_*.md")] == [
        target.name
    ]


def test_232v_v14c_copia_existente_conserva_ambos(tmp_path: Path, monkeypatch) -> None:
    """Dia real conserva dos contenidos con el mismo nombre."""
    motor, destino, flight, ops, _ids = _real_world(tmp_path)
    source = flight / "diseno" / "MANIFIESTO_ARRANQUE_ROLES_20200101.md"
    copy = flight / "diseno" / "co9" / "relevo_copias" / source.name
    copy.parent.mkdir(parents=True)
    source.write_bytes(b"source\n")
    copy.write_bytes(b"copy\n")
    assert _real_step(motor, flight, ops, destino, "dia")[0] == 0
    assert not source.exists()
    assert copy.read_bytes() == b"copy\n"
    assert (copy.parent / f"{source.name}.1").read_bytes() == b"source\n"


def test_232v_v14d_dia_estado(tmp_path: Path, monkeypatch, capsys) -> None:
    """Estado usa el diario A_DONE y devuelve mensaje A tras dia."""
    motor, destino, flight, ops, ids = _real_world(tmp_path)
    assert _real_step(motor, flight, ops, destino, "dia")[0] == 0
    _write(
        flight / "relevo_journal.json",
        {
            "relevo_id": "CO-10->CO-11:toy",
            "out_code": "CO-10",
            "out_thread": ids["CO-10"],
            "in_code": "CO-11",
            "in_thread": ids["CO-11"],
            "actor_code": "CO-9",
            "actor_thread": ids["CO-9"],
            "state": "A_DONE",
        },
    )
    rc, output = _real_step(motor, flight, ops, destino, "estado")
    assert rc == 0
    state = json.loads(output)
    assert state["siguiente"] == "mensaje A"


def test_232v_v04e_rechazo_deja_recibo(tmp_path: Path, monkeypatch) -> None:
    """Un rotador rc 1 deja un recibo ensayar rc 2 y no uno correcto."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, rehearsal="rc1")
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
    records = [
        json.loads(line)
        for line in (flight / "ops" / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    ensayos = [record for record in records if record["paso"] == "ensayar"]
    assert ensayos[-1]["rc"] == 2
    assert "rc 1" in ensayos[-1]["causa"]
    assert not any(record["rc"] == 0 for record in ensayos)


def test_232v_v04f_control_negativo_sin_detalle(tmp_path: Path, monkeypatch) -> None:
    """El control negativo pasa aunque no traiga detalle despues de su rc."""
    motor, _destino, flight = _world(tmp_path)
    shortened = REAL_REHEARSAL_OUTPUT.split(
        "CONTROL NEGATIVO (roster rotado, registro NO): rc 1 (debe ser 1)", 1
    )[0]
    shortened += "CONTROL NEGATIVO (roster rotado, registro NO): rc 1 (debe ser 1)\n"
    shortened += "FICHEROS REALES INTACTOS: True\n"
    executor = ToyExecutor(flight, rehearsal_output=shortened)
    assert _rehearse(monkeypatch, flight, motor, executor) == 0


def _phase_ready(
    monkeypatch,
    flight: Path,
    motor: Path,
    executor: ToyExecutor,
    *,
    limit_entry: dict[str, object] | None = None,
) -> None:
    """Prepare and rehearse one toy relevo before an injected phase-A call."""
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    assert _rehearse(monkeypatch, flight, motor, executor) == 0
    if limit_entry is not None:
        state = (
            limit_entry
            if "sessions" in limit_entry
            else {"sessions": {OUT: limit_entry}}
        )
        _write(
            flight / "ops" / "ctx_tick_state.json",
            state,
        )


def _phase_a(
    monkeypatch,
    flight: Path,
    motor: Path,
    executor: ToyExecutor,
    sleep=None,
    now=None,
    **extra: str,
) -> int:
    """Call fase A through the normal package entry point."""
    return _invoke(
        monkeypatch,
        flight,
        motor,
        executor,
        "fase",
        "A",
        sleep=sleep,
        now=now,
        **extra,
    )


def _e3_ready(monkeypatch, flight: Path, motor: Path, executor: ToyExecutor) -> None:
    """Prepare E3 with the real persisted LIMITE required for a successful A."""
    _phase_ready(
        monkeypatch,
        flight,
        motor,
        executor,
        limit_entry={
            "pico": 503421,
            "limite_persistido": {"generacion": "toy", "motivo": "umbral_hito"},
        },
    )


def _canonical_lock(motor: Path, *, payload: dict[str, object] | None = None) -> Path:
    """Create the real runner lock path in the temporary motor checkout."""
    runner = importlib.import_module("scripts.run_pytest_safe")
    path = runner.resolve_coordination_paths(motor).cross_worktree_lock
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {
        "pid": os.getpid(),
        "started_at": "2026-12-26T06:00:00+00:00",
        "worktree": str(motor),
        "cwd": str(motor),
        "level": "unit",
    }
    if payload is not None:
        value = dict(payload)
    path.write_text(json.dumps(value), encoding="utf-8", newline="\n")
    return path


def _queue_holder(motor: Path, tmp_path: Path):
    """Hold the real queue byte lock from a child process until released."""
    ready = tmp_path / "queue-ready"
    release = tmp_path / "queue-release"
    code = (
        "from pathlib import Path\n"
        "import sys, time\n"
        "from scripts.flight.cola_pytest import CerrojoCola\n"
        "with CerrojoCola(Path(sys.argv[1])):\n"
        "    Path(sys.argv[2]).write_text('ready')\n"
        "    started = time.monotonic()\n"
        "    while not Path(sys.argv[3]).exists() and time.monotonic() - started < 300:\n"
        "        time.sleep(0.01)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(motor), str(ready), str(release)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        hasta(ready.exists, vivo=process)
    except AssertionError as exc:
        process.kill()
        process.wait(timeout=TOPE_COLGADO_S)
        raise AssertionError("el hijo no tomo el cerrojo real de cola") from exc
    return process, release


def _create_ack_store(
    path: Path,
    *,
    valid: bool = True,
    now: dt.datetime | None = None,
    actor_thread: str = ACTOR_THREAD,
    in_thread: str = IN_THREAD,
) -> None:
    """Copy the measured T3 projection shape with one agent ACK message."""
    measured = (
        now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if now is not None
        else "2026-12-26T06:05:00.000Z"
    )
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT, thread_id TEXT, created_at TEXT, updated_at TEXT,
            streaming INTEGER, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        (actor_thread, measured, measured, None),
    )
    payload = {
        "createdBy": "agent",
        "creationSource": "provider",
        "senderThreadId": in_thread,
        "text": f"ACK {IN}",
    }
    if not valid:
        payload["senderThreadId"] = "wrong-thread"
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
        (
            "33333333-3333-4333-8333-333333333333",
            actor_thread,
            measured,
            measured,
            0,
            json.dumps(payload),
        ),
    )
    connection.commit()
    connection.close()


def _rotated_journal(flight: Path, *, state: str = "A_DONE") -> None:
    """Leave the toy flight in the post-A rotated shape written by phase A."""
    _write(
        flight / "flight_roster.json",
        {
            "flight_id": "vuelo-toy",
            "active_roles": {
                "orquestador": {"session_code": IN, "threadId": IN_THREAD},
                "supervisor": {"session_code": OUT, "threadId": OUT_THREAD},
            },
        },
    )
    _write(
        flight / "relevo_journal.json",
        {
            "relevo_id": "CO-10->CO-11:toy",
            "out_code": OUT,
            "out_thread": OUT_THREAD,
            "in_code": IN,
            "in_thread": IN_THREAD,
            "actor_code": ACTOR,
            "actor_thread": ACTOR_THREAD,
            "state": state,
            "phase_a_ts": "2026-12-26T06:00:00+00:00",
            "ack_deadline": "2026-12-26T06:15:00+00:00",
        },
    )


def _b_ready(monkeypatch, flight: Path, motor: Path, executor: ToyExecutor) -> None:
    """Prepare, rehearse, rotate, and create the valid B ACK receipt."""
    _e3_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight)
    _write(
        flight / "diseno" / f"RECIBO_ACK_{IN}.json",
        {"relevo_id": "CO-10->CO-11:toy"},
    )


@pytest.mark.parametrize(
    "missing",
    [
        "paridad",
        "estado firmado",
        "handoff",
        "valores de arranque",
        "guarda entrante A",
        "guarda saliente A",
        "guarda entrante B",
        "control negativo",
        "ficheros intactos",
    ],
    ids=[
        "paridad",
        "estado",
        "handoff",
        "valores",
        "entrante-A",
        "saliente-A",
        "entrante-B",
        "control",
        "intactos",
    ],
)
def test_232v_v04c_ensayo_linea_ausente(
    tmp_path: Path, monkeypatch, capsys, missing: str
) -> None:
    """Cada una de las nueve lineas ausentes deja el ensayo no medido."""
    motor, _destino, flight = _world(tmp_path)
    tokens = {
        "paridad": "PARIDAD ARRANQUE",
        "estado firmado": "ESTADO FIRMADO",
        "handoff": "HANDOFF",
        "valores de arranque": "ARRANQUE VALORES",
        "guarda entrante A": "TRAS FASE A guard acting=CO-11:",
        "guarda saliente A": "TRAS FASE A guard acting=CO-10",
        "guarda entrante B": "TRAS FASE B guard acting=CO-11:",
        "control negativo": "CONTROL NEGATIVO",
        "ficheros intactos": "FICHEROS REALES INTACTOS",
    }
    output = (
        "\n".join(
            line
            for line in REAL_REHEARSAL_OUTPUT.splitlines()
            if tokens[missing] not in line
        )
        + "\n"
    )
    executor = ToyExecutor(flight, rehearsal_output=output)

    assert _rehearse(monkeypatch, flight, motor, executor) == 2
    assert missing.lower() in capsys.readouterr().out.lower()
    assert not any("--apply-phase" in call for call in executor.calls)


@pytest.mark.parametrize(
    "mutation",
    [
        "entrante-rc",
        "saliente-rc",
        "control-rc",
        "intactos",
        "paridad-rc",
        "estado-rc",
        "handoff-falta",
        "valores-falta",
        "entrante-b-rc",
    ],
    ids=[
        "entrante-rc",
        "saliente-rc",
        "control-rc",
        "intactos",
        "paridad-rc",
        "estado-rc",
        "handoff-falta",
        "valores-falta",
        "entrante-b-rc",
    ],
)
def test_232v_v04c_mal_estado_de_linea(
    tmp_path: Path, monkeypatch, capsys, mutation: str
) -> None:
    """Un rc o estado contractual incorrecto deja el ensayo en rc 2."""
    motor, _destino, flight = _world(tmp_path)
    output = REAL_REHEARSAL_OUTPUT
    replacements = {
        "entrante-rc": (
            "TRAS FASE A guard acting=CO-11: rc 0",
            "TRAS FASE A guard acting=CO-11: rc 1",
        ),
        "saliente-rc": (
            "TRAS FASE A guard acting=CO-10 (control: debe FALLAR, ya no es la coordinadora): rc 1",
            "TRAS FASE A guard acting=CO-10 (control: debe FALLAR, ya no es la coordinadora): rc 0",
        ),
        "control-rc": (
            "CONTROL NEGATIVO (roster rotado, registro NO): rc 1 (debe ser 1)",
            "CONTROL NEGATIVO (roster rotado, registro NO): rc 12 (debe ser 1)",
        ),
        "intactos": (
            "FICHEROS REALES INTACTOS: True",
            "FICHEROS REALES INTACTOS: False",
        ),
        "paridad-rc": ("PARIDAD ARRANQUE: rc 0", "PARIDAD ARRANQUE: rc 1"),
        "estado-rc": ("ESTADO FIRMADO: rc 0", "ESTADO FIRMADO: rc 1"),
        "handoff-falta": ("HANDOFF: ok", "HANDOFF: falta"),
        "valores-falta": ("ARRANQUE VALORES: ok", "ARRANQUE VALORES: falta"),
        "entrante-b-rc": (
            "TRAS FASE B guard acting=CO-11: rc 0",
            "TRAS FASE B guard acting=CO-11: rc 1",
        ),
    }
    old, new = replacements[mutation]
    replaced = output.replace(old, new)
    assert old != new and old in output and replaced != output
    executor = ToyExecutor(flight, rehearsal_output=replaced)

    assert _rehearse(monkeypatch, flight, motor, executor) == 2
    assert "NO_MEDIDO ensayo" in capsys.readouterr().out
    assert not any("--apply-phase" in call for call in executor.calls)


def test_232v_v04d_guard_saliente_acepta_cualquier_rc_no_cero(
    tmp_path: Path, monkeypatch
) -> None:
    """La guarda saliente de ensayo acepta rc 2 como fallo esperado."""
    motor, _destino, flight = _world(tmp_path)
    output = REAL_REHEARSAL_OUTPUT.replace(
        "TRAS FASE A guard acting=CO-10 (control: debe FALLAR, ya no es la coordinadora): rc 1",
        "TRAS FASE A guard acting=CO-10 (control: debe FALLAR, ya no es la coordinadora): rc 2",
    )
    assert (
        _rehearse(
            monkeypatch, flight, motor, ToyExecutor(flight, rehearsal_output=output)
        )
        == 0
    )


@pytest.mark.parametrize(
    "stale",
    ["control", "ensayar", "head", "arranque", "handoff", "preparado"],
    ids=["control", "sin-ensayar", "head", "arranque", "handoff", "preparado-otra-vez"],
)
def test_232v_v03_fase_a_rechaza_ensayo_no_vigente(
    tmp_path: Path, monkeypatch, capsys, stale: str
) -> None:
    """Fase A rechaza cualquier ensayo que ya no sea el ultimo estado valido."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(
        monkeypatch,
        flight,
        motor,
        executor,
        limit_entry={"pico": 503421, "limite_persistido": {"motivo": "umbral_hito"}},
    )
    if stale == "control":
        assert _phase_a(monkeypatch, flight, motor, executor) == 0
        assert any("--apply-phase" in call for call in executor.calls)
        return
    if stale == "ensayar":
        log = flight / "ops" / "relevo_pasos.jsonl"
        rows = [
            line
            for line in log.read_text(encoding="utf-8").splitlines()
            if '"paso":"ensayar"' not in line
        ]
        log.write_text("\n".join(rows) + "\n", encoding="utf-8")
    elif stale == "head":
        (motor / "nuevo.txt").write_text("nuevo\n", encoding="utf-8")
        _git(motor, "add", "nuevo.txt")
        _git(motor, "commit", "-qm", "nuevo", "--no-verify")
    elif stale == "preparado":
        (motor / "nuevo.txt").write_text("nuevo\n", encoding="utf-8")
        _git(motor, "add", "nuevo.txt")
        _git(motor, "commit", "-qm", "nuevo", "--no-verify")
        assert _prepare(monkeypatch, flight, motor, executor) == 0
    else:
        routes = sorted((flight / "diseno").glob("ARRANQUE_*.md"))
        path = (
            routes[0] if stale == "arranque" else flight / "diseno" / "HANDOFF_CO-11.md"
        )
        path.write_text(path.read_text(encoding="utf-8") + "x", encoding="utf-8")

    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    cause = capsys.readouterr().out
    expected = {
        "ensayar": "no consta ensayo",
        "head": "HEAD cambio",
        "arranque": "ARRANQUE o HANDOFF",
        "handoff": "ARRANQUE o HANDOFF",
        "preparado": "ensayo no corresponde",
    }
    assert expected[stale] in cause
    assert not any("--apply-phase" in call for call in executor.calls)


def test_232v_v03c_ultimo_ensayo_rc2_invalida_fase_a(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un segundo ensayo fallido prevalece sobre el primero correcto."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _prepare(monkeypatch, flight, motor, executor)
    assert _rehearse(monkeypatch, flight, motor, executor) == 0
    executor.rehearsal = "rc1"
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
    _write(
        flight / "ops" / "ctx_tick_state.json",
        {
            "sessions": {
                OUT: {"pico": 503421, "limite_persistido": {"motivo": "umbral_hito"}}
            }
        },
    )
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    assert "ultimo ensayo de este relevo no fue correcto" in capsys.readouterr().out
    assert not any("--apply-phase" in call for call in executor.calls)


@pytest.mark.parametrize(
    "motivo,expected",
    [("umbral_hito", 0), ("sin_transcript", 2), ("marker_degradado", 2)],
    ids=["umbral-hito", "sin-transcript", "marker-degradado"],
)
def test_232v_v09a_limite_motivo(
    motivo, expected, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Solo umbral_hito habilita fase A sin declaracion alternativa."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(
        monkeypatch,
        flight,
        motor,
        executor,
        limit_entry={"pico": "pico-1", "limite_persistido": {"motivo": motivo}},
    )
    result = _phase_a(monkeypatch, flight, motor, executor)
    assert result == expected
    if expected == 0:
        phase_call = next(call for call in executor.calls if "--apply-phase" in call)
        assert "tramo pico-1" in phase_call[phase_call.index("--reason") + 1]
    else:
        assert motivo in capsys.readouterr().out
        assert not any("--apply-phase" in call for call in executor.calls)


def test_232v_v09a_n_limite_de_otra_sesion_no_habilita(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un LIMITE persistido de otra sesion no sirve para la saliente."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(
        monkeypatch,
        flight,
        motor,
        executor,
        limit_entry={
            "sessions": {"CO-OTRA": {"limite_persistido": {"motivo": "umbral_hito"}}}
        },
    )
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    assert "sesion CO-10 ausente" in capsys.readouterr().out
    assert not any("--apply-phase" in call for call in executor.calls)


@pytest.mark.parametrize(
    "state,needle",
    [
        ("missing", "ctx_tick_state"),
        ("unreadable", "ctx_tick_state"),
        ("without-limit", "NO_MEDIDO LIMITE"),
    ],
    ids=["ausente", "ilegible", "sin-limite-persistido"],
)
def test_232v_v09_limite_no_medido_no_llama_rotador(
    tmp_path: Path, monkeypatch, capsys, state: str, needle: str
) -> None:
    """Falta de medicion documentada detiene fase A antes del rotador."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(monkeypatch, flight, motor, executor)
    context = flight / "ops" / "ctx_tick_state.json"
    if state == "unreadable":
        context.write_text("{", encoding="utf-8", newline="\n")
    elif state == "without-limit":
        _write(context, {"sessions": {OUT: {"pico": 503421}}})
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    assert not any("--apply-phase" in call for call in executor.calls)
    assert needle in capsys.readouterr().out


@pytest.mark.parametrize(
    "limite_declarado,user_reason",
    [
        ("compactacion", None),
        ("compactacion", "motivo usuario"),
        ("transcript", None),
        ("transcript", "motivo usuario"),
        ("no-medido", None),
        ("no-medido", "motivo usuario"),
    ],
    ids=[
        "compactacion-default",
        "compactacion-explicito",
        "transcript-default",
        "transcript-explicito",
        "no-medido-default",
        "no-medido-explicito",
    ],
)
def test_232v_v09b_limite_declarado_va_a_recibo_y_reason(
    tmp_path: Path,
    monkeypatch,
    limite_declarado: str,
    user_reason: str | None,
) -> None:
    """Una excepcion declarada deja tipo, prueba y motivo en ambas superficies."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(monkeypatch, flight, motor, executor)
    extra = {"limite_declarado": limite_declarado, "prueba": "texto"}
    if user_reason is not None:
        extra["reason"] = user_reason
    assert _phase_a(monkeypatch, flight, motor, executor, **extra) == 0
    record = json.loads(
        (flight / "ops" / "relevo_pasos.jsonl").read_text().splitlines()[-1]
    )
    phase_call = next(call for call in executor.calls if "--apply-phase" in call)
    assert record["limite"] == {"tipo": limite_declarado, "prueba": "texto"}
    reason = phase_call[phase_call.index("--reason") + 1]
    assert limite_declarado in reason
    assert "texto" in reason
    if user_reason is not None:
        assert reason.startswith(user_reason + ";")


def test_232v_v09c_limite_declarado_sin_prueba_rechaza(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Una declaracion sin prueba es rc 2 y no aplica fase A."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(monkeypatch, flight, motor, executor)
    assert (
        _phase_a(monkeypatch, flight, motor, executor, limite_declarado="compactacion")
        == 2
    )
    assert "requiere --prueba" in capsys.readouterr().out
    assert not any("--apply-phase" in call for call in executor.calls)


@pytest.mark.parametrize(
    "extra,needle",
    [
        ({"prueba": "texto"}, "requiere --limite-declarado"),
        (
            {
                "limite_declarado": "compactacion",
                "prueba": "texto",
                "orden_usuario": "x",
            },
            "son excluyentes",
        ),
    ],
    ids=["prueba-sola", "declarado-y-orden"],
)
def test_232v_v09c_opciones_de_limite_excluyentes(
    tmp_path: Path, monkeypatch, capsys, extra: dict[str, str], needle: str
) -> None:
    """Una prueba sola y dos vias simultaneas son errores rc 2."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _phase_ready(monkeypatch, flight, motor, executor)
    assert _phase_a(monkeypatch, flight, motor, executor, **extra) == 2
    assert needle in capsys.readouterr().out
    assert not any("--apply-phase" in call for call in executor.calls)


def _user_store(path: Path, *, created_by: str) -> str:
    """Create the minimal real T3 projection and return its message id."""
    message_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_messages (
          message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT,
          node_id TEXT, role TEXT NOT NULL, streaming INTEGER NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL);
        CREATE TABLE orchestration_v2_projection_threads (
          thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
          default_provider TEXT NOT NULL, runtime_mode TEXT NOT NULL,
          interaction_mode TEXT NOT NULL, active_provider_thread_id TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
          deleted_at TEXT, payload_json TEXT NOT NULL, provider_instance_id TEXT);
        CREATE INDEX orchestration_v2_projection_messages_thread_created_idx
          ON orchestration_v2_projection_messages(thread_id, created_at, message_id);
        CREATE INDEX orchestration_v2_projection_messages_run_idx
          ON orchestration_v2_projection_messages(run_id);
        CREATE INDEX orchestration_v2_projection_threads_project_updated_idx
          ON orchestration_v2_projection_threads(project_id, updated_at);
        """
    )
    payload = json.dumps(
        {"createdBy": created_by, "creationSource": "web", "text": "orden"}
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?,?,?)",
        (
            message_id,
            "thread",
            "run",
            "node",
            "user",
            0,
            "2026-01-01T00:00:00.000Z",
            "2026-01-01T00:00:00.000Z",
            payload,
        ),
    )
    connection.commit()
    connection.close()
    return message_id


@pytest.mark.parametrize(
    "created_by,candidate,expected,needle",
    [
        ("user", "valid", 0, ""),
        ("assistant", "valid", 2, "not-user"),
        ("user", "missing", 2, "message-missing"),
        ("user", "bad-format", 2, "bad-format"),
    ],
    ids=["usuario", "agente", "inexistente", "uuid-invalido"],
)
def test_232v_v09d_orden_usuario_valida_con_store_real(
    tmp_path: Path,
    monkeypatch,
    capsys,
    created_by: str,
    candidate: str,
    expected: int,
    needle: str,
) -> None:
    """Orden de usuario usa el validador real y rechaza mensajes de agente."""
    motor, _destino, flight = _world(tmp_path)
    store = tmp_path / "statev2.sqlite"
    message_id = _user_store(store, created_by=created_by)
    monkeypatch.setenv("T3_STATE_DB", str(store))
    executor = ToyExecutor(flight)
    _phase_ready(monkeypatch, flight, motor, executor)
    candidates = {
        "valid": message_id,
        "missing": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "bad-format": "not-a-uuid",
    }
    selected = candidates[candidate]
    result = _phase_a(monkeypatch, flight, motor, executor, orden_usuario=selected)
    assert result == expected
    if expected:
        assert needle in capsys.readouterr().out
        assert not any("--apply-phase" in call for call in executor.calls)
    else:
        record = json.loads(
            (flight / "ops" / "relevo_pasos.jsonl").read_text().splitlines()[-1]
        )
        assert record["limite"]["tipo"] == "orden-usuario"
        assert (
            selected
            in next(call for call in executor.calls if "--apply-phase" in call)[
                next(call for call in executor.calls if "--apply-phase" in call).index(
                    "--reason"
                )
                + 1
            ]
        )


def test_586e_e01_cola_viva_no_frena_la_fase_a(tmp_path: Path, monkeypatch) -> None:
    """Una cola viva no retrasa la fase A.

    Before: una cola externa mantiene su cerrojo real.
    During: fase A se ejecuta sin dormir y mide el proceso hijo.
    After: el rotador aplica y el hijo sigue vivo hasta el finally.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    child, release = _queue_holder(motor, tmp_path)
    sleeps: list[float] = []
    try:
        rc = _phase_a(monkeypatch, flight, motor, executor, sleep=sleeps.append)
        visto = (
            rc,
            len(sleeps),
            sum("--apply-phase" in call for call in executor.calls),
            child.poll() is None,
        )
        assert visto == (0, 0, 1, True), f"e-01 cola viva: {visto}"
    finally:
        release.write_text("release", encoding="utf-8")
        child.wait(timeout=TOPE_COLGADO_S)


@pytest.mark.parametrize(
    "phase,level",
    [("A", "unit"), ("A", "all"), ("B", "unit"), ("B", "all")],
    ids=["A-unit", "A-all", "B-unit", "B-all"],
)
def test_586e_e02_pytest_vivo_no_frena_la_fase(
    tmp_path: Path, monkeypatch, phase: str, level: str
) -> None:
    """Un cerrojo vivo no retrasa ninguna fase.

    Before: un cerrojo real del motor declara pytest vivo.
    During: la fase se ejecuta con el cerrojo presente y sin dormir.
    After: la rotacion termina y el cerrojo conserva exactamente sus bytes.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    if phase == "A":
        _e3_ready(monkeypatch, flight, motor, executor)
    else:
        _b_ready(monkeypatch, flight, motor, executor)
    lock = _canonical_lock(
        motor,
        payload={
            "pid": os.getpid(),
            "started_at": "2026-12-26T06:00:00+00:00",
            "worktree": "C:/otro",
            "cwd": "C:/otro",
            "level": level,
        },
    )
    before = lock.read_bytes()
    sleeps: list[float] = []

    def now() -> dt.datetime:
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    try:
        rc = _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "fase",
            phase,
            sleep=sleeps.append,
            now=now,
        )
        visto = (
            rc,
            len(sleeps),
            sum("--apply-phase" in call for call in executor.calls),
            lock.exists() and lock.read_bytes() == before,
        )
        assert visto == (0, 0, 1, True), f"e-02 {phase} {level}: {visto}"
    finally:
        lock.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "case", ["A", "B", "volver", "ensayo"], ids=["A", "B", "volver", "ensayo"]
)
def test_586e_e03_opcion_que_recibe_el_rotador(
    tmp_path: Path, monkeypatch, case: str
) -> None:
    """Las fases pasan al rotador la opcion de salida prevista.

    Before: cada caso parte del estado normal que necesita su paso.
    During: se ejecuta la entrada normal y se inspecciona su llamada marcada.
    After: solo las rotaciones reales llevan la opcion y su motivo literal.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)

    def now():
        return dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)

    if case == "A":
        _e3_ready(monkeypatch, flight, motor, executor)
        rc = _phase_a(monkeypatch, flight, motor, executor)
        marker = "--apply-phase"
    elif case == "B":
        _b_ready(monkeypatch, flight, motor, executor)

        def now():
            return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

        rc = _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now)
        marker = "--apply-phase"
    elif case == "volver":
        _b_ready(monkeypatch, flight, motor, executor)
        rc = _invoke(monkeypatch, flight, motor, executor, "volver", now=now)
        marker = "--rollback"
    else:
        rc = _rehearse(monkeypatch, flight, motor, executor)
        marker = "--rehearsal"
    calls = [call for call in executor.calls if marker in call]
    values = []
    for call in calls:
        if "--force-rotacion-con-suite-viva" in call:
            index = call.index("--force-rotacion-con-suite-viva")
            values.append(call[index + 1 : index + 2])
        else:
            values.append([])
    esperado = (
        [["el relevo solo depende del limite de contexto"]]
        if case != "ensayo"
        else [[]]
    )
    visto = (rc, values)
    assert visto == (0, esperado), f"e-03 {case}: {visto}"


@pytest.mark.parametrize(
    "motive",
    [None, "el relevo solo depende del limite de contexto"],
    ids=["sin-motivo", "con-motivo"],
)
def test_586e_e04_el_rotador_respeta_la_salida(
    tmp_path: Path, motive: str | None
) -> None:
    """El rotador exige motivo para atravesar una suite viva.

    Before: una suite all viva protege el cerrojo del destino.
    During: el coordinador intenta iniciar el relevo con o sin motivo.
    After: la salida y el cerrojo prueban rechazo o entrada coherentes.
    """
    from types import SimpleNamespace

    _motor, destino, flight = _world(tmp_path)
    module = importlib.import_module("scripts.flight.rotate_coordinator_real")
    lock = _canonical_lock(
        destino,
        payload={
            "pid": os.getpid(),
            "started_at": "2026-12-26T06:00:00+00:00",
            "worktree": "C:/otro",
            "cwd": "C:/otro",
            "level": "all",
        },
    )
    before = lock.read_bytes()
    args = SimpleNamespace(
        force_rotacion_con_suite_viva=motive,
        out_code=OUT,
        in_code=IN,
    )
    resultado = None
    nota = None
    paths = None
    try:
        try:
            paths, override = module._start_relevo(flight, "A", ACTOR, args)
            resultado = "entra"
            nota = override.get("motivo") if override is not None else None
        except module.RotationRejectedError as exc:
            resultado = (
                "suite canonica viva" if "suite canonica viva" in str(exc) else str(exc)
            )
        visto = (resultado, nota, lock.exists() and lock.read_bytes() == before)
        esperado = (
            ("suite canonica viva", None, True)
            if motive is None
            else ("entra", motive, True)
        )
        assert visto == esperado, (
            f"e-04 {'sin-motivo' if motive is None else 'con-motivo'}: {visto}"
        )
    finally:
        if paths is not None:
            module._finish_relevo(paths)
        lock.unlink(missing_ok=True)


def test_232v_v06d_registro_cambia_esperando_y_rotador_restaurado(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un registro cambiado antes de la fase A no se toma por una fase sin restaurar.

    Before: el registro cambia tras el ensayo y antes de la fase A.
    During: el rotador falla sin escribir diario y no hay espera intermedia.
    After: la fase informa que queda restaurada y se intento una rotacion.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, phase_rc=1, phase_journal=False)
    _e3_ready(monkeypatch, flight, motor, executor)
    _write(flight / "session_registry.json", {"cambio": "antes-de-la-fase"})
    rc = _phase_a(monkeypatch, flight, motor, executor)
    visto = (
        rc,
        sum("--apply-phase" in call for call in executor.calls),
        "FASE A fallida y restaurada" in capsys.readouterr().out,
    )
    assert visto == (2, 1, True), f"v06d restaurada: {visto}"


@pytest.mark.parametrize(
    "change,needle",
    [
        ("commit", "HEAD cambio"),
        ("supervisor", "roster cambio"),
        ("arranque", "ARRANQUE o HANDOFF"),
        ("limite", "NO_MEDIDO LIMITE motivo"),
        ("journal", "fase A ya hecha"),
    ],
    ids=["commit", "supervisor", "arranque", "limite", "journal"],
)
def test_232v_v18c_cambio_durante_espera_invalida_fase_a(
    tmp_path: Path, monkeypatch, capsys, change: str, needle: str
) -> None:
    """La fase A rechaza cambios observados antes de su ejecucion.

    Before: los datos cambian antes de invocar la fase A.
    During: el snapshot comprueba el estado cambiado sin esperar.
    After: la fase rechaza el cambio sin llamar al rotador.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    if change == "commit":
        (motor / "nuevo.txt").write_text("nuevo\n", encoding="utf-8")
        _git(motor, "add", "nuevo.txt")
        _git(motor, "commit", "-qm", "antes", "--no-verify")
    elif change == "supervisor":
        original = pr._actor_and_incoming

        def wrapped(args):
            value = original(args)
            roster = json.loads((flight / "flight_roster.json").read_text())
            roster["active_roles"]["supervisor"]["threadId"] = "cambio"
            _write(flight / "flight_roster.json", roster)
            return value

        monkeypatch.setattr(pr, "_actor_and_incoming", wrapped)
    elif change == "arranque":
        route = next((flight / "diseno").glob("ARRANQUE_*.md"))
        route.write_text(route.read_text(encoding="utf-8") + "x", encoding="utf-8")
    elif change == "limite":
        _write(
            flight / "ops" / "ctx_tick_state.json",
            {
                "sessions": {
                    OUT: {
                        "pico": 503421,
                        "limite_persistido": {"motivo": "marker_degradado"},
                    }
                }
            },
        )
    else:
        _write(
            flight / "relevo_journal.json",
            {
                "relevo_id": "CO-10->CO-11:toy",
                "out_code": OUT,
                "out_thread": OUT_THREAD,
                "in_code": IN,
                "in_thread": IN_THREAD,
                "actor_code": ACTOR,
                "actor_thread": ACTOR_THREAD,
                "state": "A_DONE",
            },
        )
    result = _phase_a(monkeypatch, flight, motor, executor)
    visto = (
        result,
        sum("--apply-phase" in call for call in executor.calls),
        needle in capsys.readouterr().out,
    )
    assert visto == (2, 0, True), f"e-06 {change}: {visto}"


@pytest.mark.parametrize("receipt", [True, False], ids=["con-recibo", "sin-recibo"])
def test_232v_v05a_fase_a_ya_hecha_no_repite(
    tmp_path: Path, monkeypatch, capsys, receipt: bool
) -> None:
    """Una fase A ya hecha no vuelve a llamar al rotador."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    assert _phase_a(monkeypatch, flight, motor, executor) == 0
    if not receipt:
        (flight / "ops" / "relevo_pasos.jsonl").unlink(missing_ok=True)
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    assert "fase A ya hecha" in capsys.readouterr().out
    assert sum("--apply-phase" in call for call in executor.calls) == 1


def test_232v_v05b_rotador_rc0_sin_cambios_se_puede_repetir(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un rotador rc 0 sin diario ni cambios deja la fase repetible."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, phase_journal=False, phase_writes_changes=True)
    _e3_ready(monkeypatch, flight, motor, executor)
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    assert "se puede repetir" in capsys.readouterr().out
    assert sum("--apply-phase" in call for call in executor.calls) == 1
    assert (
        (flight / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .endswith('{"toy": true}\n')
    )


@pytest.mark.parametrize("changed", ["roster", "registry"], ids=["roster", "registro"])
def test_232v_v05f_rotador_rc1_cambio_aislado_da_copias(
    tmp_path: Path, monkeypatch, capsys, changed: str
) -> None:
    """Cada cambio aislado de fase A informa ambas copias previas."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(
        flight,
        phase_rc=1,
        phase_journal=False,
        phase_mutates_roster=changed == "roster",
        phase_mutates_registry=changed == "registry",
    )
    _e3_ready(monkeypatch, flight, motor, executor)
    assert _phase_a(monkeypatch, flight, motor, executor) == 2
    output = capsys.readouterr().out
    assert "flight_roster.json.pre_rotacion_co11" in output
    assert "session_registry.json.pre_rotacion_co11" in output


def test_232v_v05g_rotador_rc1_con_diario_done_conserva_resultado(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un rc 1 con A_DONE es un resultado durable y se informa."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, phase_rc=1)
    _e3_ready(monkeypatch, flight, motor, executor)
    assert _phase_a(monkeypatch, flight, motor, executor) == 0
    assert "diario A_DONE; el rotador termino rc 1" in capsys.readouterr().out
    assert sum("--apply-phase" in call for call in executor.calls) == 1


def test_232v_v13a_ack_escribe_recibo_con_mensaje_t3(
    tmp_path: Path, monkeypatch
) -> None:
    """ACK valido se proyecta en recibo con la identidad observada."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight)
    database = tmp_path / "statev2.sqlite"
    _create_ack_store(database)
    monkeypatch.setenv("T3_STATE_DB", str(database))

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "ack", now=now) == 0
    receipt = json.loads(
        (flight / "diseno" / f"RECIBO_ACK_{IN}.json").read_text(encoding="utf-8")
    )
    assert receipt["ack_ts"] == "2026-12-26T06:05:00+00:00"
    assert receipt["relevo_id"] == "CO-10->CO-11:toy"
    assert receipt["out_code"] == OUT
    assert receipt["out_thread"] == OUT_THREAD
    assert receipt["in_code"] == IN
    assert receipt["in_thread"] == IN_THREAD
    assert receipt["actor_code"] == ACTOR
    assert receipt["actor_thread"] == ACTOR_THREAD
    assert receipt["by"] == "CO-9:33333333-3333-4333-8333-333333333333"
    record = json.loads(
        (flight / "ops" / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[-1]
    )
    assert (
        record["sha12"]["ack"]
        == hashlib.sha256(
            (flight / "diseno" / f"RECIBO_ACK_{IN}.json").read_bytes()
        ).hexdigest()[:12]
    )
    assert "sha12_escrito" not in record
    assert "sha12_ensayado" not in record


@pytest.mark.parametrize(
    "kind", ["missing", "unreadable"], ids=["sin-mensaje", "db-ilegible"]
)
def test_232v_v13b_ack_no_escribe_si_t3_no_esta_disponible(
    tmp_path: Path, monkeypatch, capsys, kind: str
) -> None:
    """La ausencia o ilegibilidad del almacen no deja recibo provisional."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight)
    database = tmp_path / "statev2.sqlite"
    if kind == "missing":
        _create_ack_store(database, valid=False)
    else:
        database.mkdir()
    monkeypatch.setenv("T3_STATE_DB", str(database))
    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "ack") == 2
    assert not (flight / "diseno" / f"RECIBO_ACK_{IN}.json").exists()
    assert not list((flight / "diseno").glob("*.validating"))
    assert (
        "no consta ACK en T3" if kind == "missing" else "T3 ilegible"
    ) in capsys.readouterr().out


def test_232v_v13c_ack_invalido_conserva_recibo_previo(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Un rechazo de nonces no sustituye el recibo durable anterior."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight)
    _write(
        flight / "relevo_journal.json",
        {
            **json.loads((flight / "relevo_journal.json").read_text()),
            "nonce_history": 7,
        },
    )
    previous = flight / "diseno" / f"RECIBO_ACK_{IN}.json"
    previous.write_bytes(b"recibo-anterior\n")
    database = tmp_path / "statev2.sqlite"
    _create_ack_store(database)
    monkeypatch.setenv("T3_STATE_DB", str(database))
    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "ack") == 2
    assert previous.read_bytes() == b"recibo-anterior\n"
    assert not list((flight / "diseno").glob("*.validating"))
    assert "registro de nonces ilegible" in capsys.readouterr().out


def test_232v_v13d_ack_valido_conserva_copias_previas(
    tmp_path: Path, monkeypatch
) -> None:
    """Un ACK nuevo conserva el recibo y todas sus copias anteriores."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight)
    previous = flight / "diseno" / f"RECIBO_ACK_{IN}.json"
    previous.write_bytes(b"recibo-viejo\n")
    copies = flight / "diseno" / "co9" / "relevo_copias"
    copies.mkdir(parents=True)
    (copies / f"{previous.name}.previo").write_bytes(b"copia-0\n")
    database = tmp_path / "statev2.sqlite"
    _create_ack_store(database)
    monkeypatch.setenv("T3_STATE_DB", str(database))

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "ack", now=now) == 0
    assert (copies / f"{previous.name}.previo").read_bytes() == b"copia-0\n"
    assert (copies / f"{previous.name}.previo.1").read_bytes() == b"recibo-viejo\n"


@pytest.mark.parametrize("state", ["B_DONE", "RB_DONE"], ids=["B-DONE", "RB-DONE"])
def test_232v_v05d_fase_b_no_repite_estado_terminal(
    tmp_path: Path, monkeypatch, capsys, state: str
) -> None:
    """B no vuelve a llamar al rotador desde un estado terminal."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state=state)

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 2
    assert not any("--apply-phase" in call for call in executor.calls)
    assert (
        "fase B ya hecha" if state == "B_DONE" else "fase B requiere A_DONE o B_INTENT"
    ) in capsys.readouterr().out


@pytest.mark.parametrize("wrong", [False, True], ids=["sin-recibo", "otro-relevo"])
def test_232v_v05c_fase_b_exige_recibo_correcto(
    tmp_path: Path, monkeypatch, capsys, wrong: bool
) -> None:
    """B no ejecuta si falta el recibo o pertenece a otro relevo."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight)
    receipt = flight / "diseno" / f"RECIBO_ACK_{IN}.json"
    if wrong:
        receipt.write_text(json.dumps({"relevo_id": "otro"}), encoding="utf-8")
    else:
        receipt.unlink()

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 2
    assert not any("--apply-phase" in call for call in executor.calls)
    assert (
        "recibo ACK de otro relevo" if wrong else "recibo ACK"
    ) in capsys.readouterr().out


@pytest.mark.parametrize("step", ["B", "volver"], ids=["fase-B", "volver"])
def test_232v_v05e_diario_b_ilegible_no_ejecuta(
    tmp_path: Path, monkeypatch, capsys, step: str
) -> None:
    """Un diario ilegible bloquea B y rollback antes de tocar el rotador."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    (flight / "relevo_journal.json").write_text("{", encoding="utf-8")

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert (
        _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 2
        if step == "B"
        else _invoke(monkeypatch, flight, motor, executor, "volver", now=now) == 2
    )
    assert not any(
        "--apply-phase" in call or "--rollback" in call for call in executor.calls
    )
    assert "diario ilegible" in capsys.readouterr().out


def test_232v_v05h_fase_b_rc1_y_reintento_durable(tmp_path: Path, monkeypatch) -> None:
    """Un rc1 sin B_DONE permite repetir y el segundo intento cierra B."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, phase_rc=1)
    _b_ready(monkeypatch, flight, motor, executor)

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 2
    executor.phase_rc = 0
    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 0
    assert sum("--apply-phase" in call for call in executor.calls) == 2


def test_232v_v05j_fase_b_rc0_sin_b_done_rechaza(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """rc0 sin la transicion durable B_DONE no se acepta."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, phase_journal=False)
    _b_ready(monkeypatch, flight, motor, executor)

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 2
    assert any("--apply-phase" in call for call in executor.calls)
    assert "el diario no dice B_DONE" in capsys.readouterr().out


def _b_with_clock(
    tmp_path: Path, monkeypatch, *, release_at: int | None, start_minute: int = 14
):
    """Prepare B and return a clock/sleep pair for the three timeout variants."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    lock = _canonical_lock(motor)
    current = [dt.datetime(2026, 12, 26, 6, start_minute, tzinfo=dt.timezone.utc)]
    sleeps: list[int] = []

    def now():
        return current[0]

    def sleep(seconds: int):
        sleeps.append(seconds)
        current[0] += dt.timedelta(seconds=seconds)
        if release_at is not None and len(sleeps) == release_at:
            lock.unlink(missing_ok=True)

    return motor, flight, executor, now, sleep, sleeps


def test_232v_v08c_fase_b_ya_pasada_no_duerme(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Con el plazo vencido B no duerme ni llama al rotador."""
    motor, flight, executor, now, sleep, sleeps = _b_with_clock(
        tmp_path, monkeypatch, release_at=None, start_minute=16
    )
    assert (
        _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now, sleep=sleep)
        == 2
    )
    assert sleeps == []
    assert not any("--apply-phase" in call for call in executor.calls)
    assert "plazo de fase B vencido" in capsys.readouterr().out


def test_232v_v08b_b_intent_hace_irreversible_la_fase(
    tmp_path: Path, monkeypatch
) -> None:
    """B_INTENT permite terminar la fase aunque el plazo anterior haya vencido."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    journal = json.loads((flight / "relevo_journal.json").read_text(encoding="utf-8"))
    journal["state"] = "B_INTENT"
    _write(flight / "relevo_journal.json", journal)

    def now():
        return dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 0
    assert sum("--apply-phase" in call for call in executor.calls) == 1


def test_232v_v18d_fase_b_no_mira_la_cola_viva(tmp_path: Path, monkeypatch) -> None:
    """La cola viva no anade espera a la fase B."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    child, release = _queue_holder(motor, tmp_path)
    sleeps: list[int] = []

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    try:
        assert (
            _invoke(
                monkeypatch,
                flight,
                motor,
                executor,
                "fase",
                "B",
                sleep=sleeps.append,
                now=now,
            )
            == 0
        )
    finally:
        release.write_text("release", encoding="utf-8")
        child.wait(timeout=TOPE_COLGADO_S)
    assert sleeps == []


@pytest.mark.parametrize(
    "phase,expected", [("A", False), ("B", True)], ids=["fase-A", "fase-B"]
)
def test_232v_v18e_recordatorio_de_cola_solo_despues_de_b(
    tmp_path: Path, monkeypatch, capsys, phase: str, expected: bool
) -> None:
    """La pausa de cola solo imprime recordatorio tras fase B."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    if phase == "A":
        _e3_ready(monkeypatch, flight, motor, executor)
    else:
        _b_ready(monkeypatch, flight, motor, executor)
    pause = flight / "cola_pytest" / "pausa.json"
    pause.parent.mkdir(parents=True)
    pause.write_text("{}\n", encoding="utf-8", newline="\n")

    def now():
        return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "fase", phase, now=now) == 0
    output = capsys.readouterr().out
    assert ("recuerda reanudar la cola" in output) is expected


@pytest.mark.parametrize("step", ["B", "volver"], ids=["fase-B", "volver"])
def test_232v_v10_usa_identidades_del_diario_y_copias_del_actor(
    tmp_path: Path, monkeypatch, step: str
) -> None:
    """B y rollback pasan todas las identidades y el backup del actor diario."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    if step == "volver":
        journal = json.loads(
            (flight / "relevo_journal.json").read_text(encoding="utf-8")
        )
        journal["ack_deadline"] = "2026-12-26T05:00:00+00:00"
        _write(flight / "relevo_journal.json", journal)

    def now():
        return dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)

    if step == "B":

        def now():
            return dt.datetime(2026, 12, 26, 6, 9, tzinfo=dt.timezone.utc)

        assert _invoke(monkeypatch, flight, motor, executor, "fase", "B", now=now) == 0
    else:
        assert _invoke(monkeypatch, flight, motor, executor, "volver", now=now) == 0
    call = next(
        call
        for call in executor.calls
        if "--apply-phase" in call or "--rollback" in call
    )
    assert call[call.index("--out-code") + 1] == OUT
    assert call[call.index("--out-thread") + 1] == OUT_THREAD
    assert call[call.index("--in-code") + 1] == IN
    assert call[call.index("--in-thread") + 1] == IN_THREAD
    assert call[call.index("--actor") + 1] == ACTOR
    assert call[call.index("--actor-thread") + 1] == ACTOR_THREAD
    assert Path(call[call.index("--backups-dir") + 1]).name == "relevo_copias"
    assert "co9" in call[call.index("--backups-dir") + 1]


@pytest.mark.parametrize(
    "state,late,expected,rotations",
    [
        ("A_DONE", False, 2, 0),
        ("A_DONE", True, 0, 1),
        ("RB_INTENT", False, 2, 0),
        ("B_DONE", True, 2, 0),
    ],
    ids=["A-antes", "A-despues", "RB-intent", "B-done"],
)
def test_232v_v05k_volver_estados_y_plazo(
    tmp_path: Path,
    monkeypatch,
    capsys,
    state: str,
    late: bool,
    expected: int,
    rotations: int,
) -> None:
    """Rollback solo procede despues del plazo; RB_INTENT tambien respeta el plazo."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state=state)
    now = dt.datetime(2026, 12, 26, 6, 30 if late else 6, tzinfo=dt.timezone.utc)
    assert (
        _invoke(monkeypatch, flight, motor, executor, "volver", now=lambda: now)
        == expected
    )
    assert sum("--rollback" in call for call in executor.calls) == rotations
    output = capsys.readouterr().out
    if state == "A_DONE" and not late:
        assert "ACK aun dentro del plazo" in output
    if state == "B_DONE":
        assert "volver requiere A_DONE o RB_INTENT" in output


@pytest.mark.parametrize(
    "late,rotations", [(False, 0), (True, 1)], ids=["antes", "despues"]
)
def test_232v_v08e_rb_intent_respeta_ack_deadline(
    tmp_path: Path, monkeypatch, capsys, late: bool, rotations: int
) -> None:
    """RB_INTENT tambien espera a que venza ack_deadline."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="RB_INTENT")
    now = dt.datetime(2026, 12, 26, 6, 30 if late else 6, tzinfo=dt.timezone.utc)
    assert _invoke(monkeypatch, flight, motor, executor, "volver", now=lambda: now) == (
        0 if late else 2
    )
    assert sum("--rollback" in call for call in executor.calls) == rotations
    if not late:
        assert "ACK aun dentro del plazo" in capsys.readouterr().out


def test_232v_v08d_volver_rc0_sin_rb_done(tmp_path: Path, monkeypatch, capsys) -> None:
    """Rollback rc0 sin RB_DONE se rechaza y conserva la causa."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, rollback_journal=False)
    _b_ready(monkeypatch, flight, motor, executor)
    journal = json.loads((flight / "relevo_journal.json").read_text(encoding="utf-8"))
    journal["ack_deadline"] = "2026-12-26T05:00:00+00:00"
    _write(flight / "relevo_journal.json", journal)

    def now():
        return dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)

    assert _invoke(monkeypatch, flight, motor, executor, "volver", now=now) == 2
    assert "sin RB_DONE" in capsys.readouterr().out


def test_232v_v05i_volver_deja_fase_a_repetible(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Tras rollback, el ensayo vuelve a ser requisito antes de fase A."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    assert _prepare(monkeypatch, flight, motor, executor) == 0
    _write(
        flight / "ops" / "ctx_tick_state.json",
        {
            "sessions": {
                OUT: {"pico": 503421, "limite_persistido": {"motivo": "umbral_hito"}}
            }
        },
    )
    now_value = [dt.datetime(2026, 12, 26, 5, 50, tzinfo=dt.timezone.utc)]

    def now():
        return now_value[0]

    assert _invoke(monkeypatch, flight, motor, executor, "ensayar", now=now) == 0
    now_value[0] = dt.datetime(2026, 12, 26, 6, 0, tzinfo=dt.timezone.utc)
    assert _phase_a(monkeypatch, flight, motor, executor, now=now) == 0
    now_value[0] = dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)
    assert _invoke(monkeypatch, flight, motor, executor, "volver", now=now) == 0
    now_value[0] = dt.datetime(2099, 12, 31, 23, 59, tzinfo=dt.timezone.utc)
    assert _phase_a(monkeypatch, flight, motor, executor, now=now) == 2
    assert "ensayo no es posterior al rollback" in capsys.readouterr().out
    now_value[0] = dt.datetime(2026, 12, 26, 6, 32, tzinfo=dt.timezone.utc)
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar", now=now) == 0
    now_value[0] = dt.datetime(2026, 12, 26, 6, 33, tzinfo=dt.timezone.utc)
    assert _phase_a(monkeypatch, flight, motor, executor, now=now) == 0


@pytest.mark.parametrize(
    "name, expected",
    [("LATIDO_CO-11_v7.6_20261226.md", 7), ("LATIDO_CO-10_v6.9.1_20261226.md", 6)],
)
def test_232v_v11_version_cuenta_parte_entera(name: str, expected: int) -> None:
    """Las versiones compuestas conservan solo su parte entera para incrementar."""
    assert pr._heartbeat_version(Path(name)) == expected


def test_232v_v11a_latidos_requiere_b_done(tmp_path: Path, monkeypatch, capsys) -> None:
    """A_DONE no escribe latidos."""
    motor, _destino, flight = _world(tmp_path)
    _rotated_journal(flight, state="A_DONE")
    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "latidos") == 2
    assert "latidos requiere B_DONE" in capsys.readouterr().out
    assert not list((flight / "diseno").glob("LATIDO_*.md"))


def test_232v_v11b_latidos_incrementa_version(tmp_path: Path, monkeypatch) -> None:
    """Un latido v7.6 produce v8 y post-relevo lo selecciona como vigente."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    old = flight / "diseno" / f"LATIDO_CO-11_v7.6_{day}.md"
    old.write_text("old\n", encoding="utf-8")

    def now():
        return dt.datetime.now(dt.timezone.utc)

    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "latidos",
            now=now,
            backlog=str(flight / "backlog.md"),
        )
        == 0
    )
    winner = flight / "diseno" / f"LATIDO_CO-11_v8_{day}.md"
    assert winner.is_file()
    renders = [
        call
        for call in executor.calls
        if Path(call[1]).name == "render_latido.py" and "--from-template" in call
    ]
    assert len(renders) == 2
    rendered = {
        call[call.index("--rol") + 1]: Path(call[call.index("--out") + 1]).name
        for call in renders
    }
    assert rendered == {
        "coordinadora": f"LATIDO_CO-11_v8_{day}.md",
        "supervisora": f"LATIDO_CO-10_sup_v1_{day}.md",
    }
    source = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "flight"
        / "post_relevo_check.py"
    )
    spec = importlib.util.spec_from_file_location("post_relevo_check_232v", source)
    assert spec is not None and spec.loader is not None
    post = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = post
    spec.loader.exec_module(post)
    calls: list[list[str]] = []

    def parity(*args, **kwargs):
        calls.append(list(args[0]))
        return subprocess.CompletedProcess(args[0], 0, "paridad ok\n", "")

    monkeypatch.setattr(post.subprocess, "run", parity)
    assert post._post_relevo_latido_check(flight, IN) is None
    assert str(winner.resolve()) in " ".join(calls[0])


def test_232v_v17a_latidos_roles_y_salidas_v1(tmp_path: Path, monkeypatch) -> None:
    """Una generacion nueva asigna cada salida al rol correcto."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "latidos",
            backlog=str(flight / "backlog.md"),
        )
        == 0
    )
    renders = [
        call
        for call in executor.calls
        if Path(call[1]).name == "render_latido.py" and "--from-template" in call
    ]
    rendered = {
        call[call.index("--rol") + 1]: Path(call[call.index("--out") + 1]).name
        for call in renders
    }
    assert rendered == {
        "coordinadora": f"LATIDO_CO-11_v1_{day}.md",
        "supervisora": f"LATIDO_CO-10_sup_v1_{day}.md",
    }


def test_232v_v11c_latidos_wiring_rc1_no_recibo(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Fallo de wiring no deja un recibo de latidos correcto."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, fail_name="check_latido_alert_wiring.py")
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "latidos",
            backlog=str(flight / "backlog.md"),
        )
        == 2
    )
    assert "wiring fallo" in capsys.readouterr().out
    records = [
        json.loads(line)
        for line in (flight / "ops" / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert not any(
        record.get("paso") == "latidos" and record.get("rc") == 0 for record in records
    )


@pytest.mark.parametrize(
    "fail_name",
    ["gen_brief_roles.py", "render_latido.py"],
    ids=["gen", "handoff"],
)
def test_232v_v12_preparar_rc1_no_siguiente(
    tmp_path: Path, monkeypatch, capsys, fail_name: str
) -> None:
    """Un hijo rc1 detiene preparar y conserva su salida."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, fail_name=fail_name)
    assert _prepare(monkeypatch, flight, motor, executor) == 2
    assert "fallo" in capsys.readouterr().out
    assert (
        len(executor.calls) == 1
        if fail_name == "gen_brief_roles.py"
        else len(executor.calls) == 2
    )


def test_232v_v12b_comprobar_vacio_rechaza(tmp_path: Path, monkeypatch, capsys) -> None:
    """gen --comprobar rc0 vacio no permite ensayar."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, empty_name="gen_brief_roles.py")
    _prepare(monkeypatch, flight, motor, executor)
    assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
    assert "no produjo confirmacion" in capsys.readouterr().out


def test_232v_v12b_wiring_vacio_rechaza(tmp_path: Path, monkeypatch, capsys) -> None:
    """check wiring rc0 vacio no permite latidos."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight, empty_name="check_latido_alert_wiring.py")
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "latidos",
            backlog=str(flight / "backlog.md"),
        )
        == 2
    )
    assert "no produjo confirmacion" in capsys.readouterr().out
    records = [
        json.loads(line)
        for line in (flight / "ops" / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert not any(
        record.get("paso") == "latidos" and record.get("rc") == 0 for record in records
    )


@pytest.mark.parametrize("empty_file", [False, True], ids=["sin-fichero", "vacio"])
def test_232v_v12b_render_vacio_rechaza(
    tmp_path: Path, monkeypatch, capsys, empty_file: bool
) -> None:
    """render desde plantilla exige fichero y bytes no vacios."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(
        flight, empty_name="render_latido.py", empty_render=empty_file
    )
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
    assert (
        _invoke(
            monkeypatch,
            flight,
            motor,
            executor,
            "latidos",
            backlog=str(flight / "backlog.md"),
        )
        == 2
    )
    assert "render_latido.py no produjo un latido no vacio" in capsys.readouterr().out
    records = [
        json.loads(line)
        for line in (flight / "ops" / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert not any(
        record.get("paso") == "latidos" and record.get("rc") == 0 for record in records
    )


@pytest.mark.parametrize(
    "failure",
    ["comprobar", "render", "volver"],
    ids=["comprobar-rc1", "render-rc1", "volver-rc1"],
)
def test_232v_v12_rc1_no_deja_paso_siguiente(
    tmp_path: Path, monkeypatch, capsys, failure: str
) -> None:
    """Cada rc1 de un hijo se convierte en rc2 sin ejecutar el paso siguiente."""
    motor, _destino, flight = _world(tmp_path)
    if failure == "comprobar":
        executor = ToyExecutor(flight)
        _prepare(monkeypatch, flight, motor, executor)
        executor.fail_name = "gen_brief_roles.py"
        assert _invoke(monkeypatch, flight, motor, executor, "ensayar") == 2
        assert not any(
            "rotate_coordinator_real.py" in call[1] for call in executor.calls
        )
    elif failure == "render":
        executor = ToyExecutor(flight)
        _b_ready(monkeypatch, flight, motor, executor)
        executor.fail_name = "render_latido.py"
        _rotated_journal(flight, state="B_DONE")
        (flight / "backlog.md").write_text("backlog\n", encoding="utf-8")
        assert (
            _invoke(
                monkeypatch,
                flight,
                motor,
                executor,
                "latidos",
                backlog=str(flight / "backlog.md"),
            )
            == 2
        )
        assert not any(
            "check_latido_alert_wiring.py" in call[1] for call in executor.calls
        )
    else:
        executor = ToyExecutor(flight)
        _e3_ready(monkeypatch, flight, motor, executor)
        _rotated_journal(flight, state="A_DONE")
        executor.fail_name = "rotate_coordinator_real.py"

        def now():
            return dt.datetime(2026, 12, 26, 6, 30, tzinfo=dt.timezone.utc)

        assert _invoke(monkeypatch, flight, motor, executor, "volver", now=now) == 2
        assert sum("--rollback" in call for call in executor.calls) == 1
    output = capsys.readouterr().out
    assert "fallo" in output or "rc 1" in output


def test_232v_vhelp_opciones_y_pasos_tienen_texto_real() -> None:
    """La ayuda real no deja acciones sin explicacion."""
    help_text = pr._parser().format_help()
    assert "usage:" in help_text
    assert all(action.help for action in pr._parser()._actions)


@pytest.mark.parametrize(
    "with_draft", [False, True], ids=["sin-borrador", "con-borrador"]
)
def test_232v_vma_mensaje_a(
    tmp_path: Path, monkeypatch, capsys, with_draft: bool
) -> None:
    """Mensaje A coincide exactamente con las once lineas del contrato."""
    motor, destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="A_DONE")
    capsys.readouterr()
    if with_draft:
        (flight / "diseno" / "HANDOFF_CO-10_BORRADOR_toy.md").write_text(
            "borrador\n", encoding="utf-8", newline="\n"
        )
    arranque = next((flight / "diseno").glob("ARRANQUE_*.md"))
    handoff = flight / "diseno" / "HANDOFF_CO-11.md"
    draft = next((flight / "diseno").glob("HANDOFF_CO-10_BORRADOR_*.md"), None)

    def sha12(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]

    def head(root: Path) -> str:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()[:12]

    def git_root(root: Path) -> str:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    expected = [
        f"FASE A APLICADA. Te escribe {ACTOR} ({ACTOR_THREAD}), que ejecuta el relevo. Eres {IN}, la coordinadora ENTRANTE; la saliente es {OUT}.",
        "Lee enteros y en este orden:",
        f'1. ARRANQUE "{arranque}" {sha12(arranque)}',
        f'2. HANDOFF "{handoff}" {sha12(handoff)}',
        f'3. BORRADOR "{draft}" {sha12(draft)}' if draft else "3. BORRADOR no consta",
        "4. ORDENES DEL USUARIO: NO MEDIDO (FileNotFoundError: ordenes_usuario.jsonl)",
        "El resumen es lectura de quien anoto; manda el texto. Leelo, y anota o retira ordenes, con: "
        f'"{sys.executable}" "{motor / "scripts" / "flight" / "user_orders_registry.py"}" '
        f'listar|anotar|aplicar|retirar --flight-dir "{flight}"',
        f'Mide git rev-parse HEAD en "{motor}" y en "{git_root(destino)}".',
        f"Medido por el actor: HEAD {head(motor)}, D {head(destino)}",
        f"Envia a {ACTOR_THREAD}, antes de 2026-12-26T06:15:00+00:00, exactamente: ACK {IN}: HEAD <sha12>, D <sha12>",
        "No lances nada ni toques el registro hasta recibir FASE B.",
    ]
    assert _invoke(monkeypatch, flight, motor, executor, "mensaje", "A") == 0
    out = capsys.readouterr().out
    assert out.splitlines() == expected, repr((out.splitlines(), expected))


def _message_b_lines(
    tmp_path: Path, monkeypatch, capsys
) -> tuple[list[str], Path, Path, Path, Path]:
    """Construye un relevo B realista y devuelve sus diez lineas.

    Before: el mundo de juguete esta limpio y tiene un motor y destino Git.
    During: registra dos latidos distintos y llama a ``mensaje B`` por CLI.
    After: devuelve la salida literal, tras comprobar que el paso termina bien.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    coord = flight / "diseno" / "LATIDO_CO-11_v1_toy.md"
    sup = flight / "diseno" / "LATIDO_CO-10_sup_v1_toy.md"
    coord.write_text("coordinadora\n", encoding="utf-8", newline="\n")
    sup.write_text("supervisora\n", encoding="utf-8", newline="\n")
    record = {
        "paso": "latidos",
        "rc": 0,
        "saliente": {"codigo": OUT, "hilo": OUT_THREAD},
        "entrante": {"codigo": IN, "hilo": IN_THREAD},
        "rutas": {"coordinadora": str(coord), "supervisora": str(sup)},
    }
    with (flight / "ops" / "relevo_pasos.jsonl").open(
        "a", encoding="utf-8", newline="\n"
    ) as handle:
        handle.write(json.dumps(record) + "\n")
    capsys.readouterr()
    result = _invoke(monkeypatch, flight, motor, executor, "mensaje", "B")
    captured = capsys.readouterr().out
    assert result == 0, captured
    return captured.splitlines(), motor, flight, coord, sup


def test_232v_vmb_mensaje_b(tmp_path: Path, monkeypatch, capsys) -> None:
    """Mensaje B imprime latidos distintos y los dos traspasos exactos."""
    out, motor, flight, coord, sup = _message_b_lines(tmp_path, monkeypatch, capsys)

    def sha12(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]

    tick = motor / "scripts" / "flight" / "tick_latido.py"
    registry = motor / "scripts" / "flight" / "registry_ops.py"
    session_registry = flight / "session_registry.json"
    ledger = flight / "registry_changes.jsonl"
    roster = flight / "flight_roster.json"
    comms = flight / "ops" / "comms_ledger.jsonl"
    expected = [
        f"FASE B APLICADA. {IN} ({IN_THREAD}) es la coordinadora activa. La supervisora es {OUT} ({OUT_THREAD}); {ACTOR} pasa a cascada.",
        f'LATIDO coordinadora "{coord}" {sha12(coord)}',
        f'"{sys.executable}" "{tick}" --latido "{coord}" --rol coordinadora --programar',
        "Si termina con rc 0 y no imprime nada, NO se ha programado: avisa a la supervisora.",
        f'LATIDO supervisora "{sup}" {sha12(sup)}',
        f'"{sys.executable}" "{tick}" --latido "{sup}" --rol supervisora --programar',
        "Si termina con rc 0 y no imprime nada, NO se ha programado: avisa a la supervisora.",
        "Traspasos, en seco (sin --apply):",
        f'"{sys.executable}" "{registry}" traspaso --de {OUT} --a {IN} --registry "{session_registry}" --ledger "{ledger}" --roster "{roster}" --by {ACTOR} --reason "relevo {OUT} -> {IN}" --comms-ledger "{comms}"',
        f'"{sys.executable}" "{registry}" traspaso --de {ACTOR} --a {OUT} --registry "{session_registry}" --ledger "{ledger}" --roster "{roster}" --by {ACTOR} --reason "relevo {OUT} -> {IN}" --comms-ledger "{comms}"',
    ]
    assert out == expected


def test_232v_vmb_ordenes_existen(tmp_path: Path, monkeypatch, capsys) -> None:
    """Cada orden B solo usa opciones existentes y conserva reason como argumento."""
    out, _motor, _flight, _coord, _sup = _message_b_lines(tmp_path, monkeypatch, capsys)
    root = Path(__file__).resolve().parents[2]

    def help_options(script: str, *parts: str) -> set[str]:
        command = (
            [
                sys.executable,
                "-c",
                "from scripts.flight.tick_latido import main; main(['--help'])",
            ]
            if script.endswith("tick_latido.py")
            else [sys.executable, "-B", str(root / script), *parts, "--help"]
        )
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            cwd=root,
        )
        assert result.returncode == 0
        return set(re.findall(r"--[a-z0-9-]+", result.stdout + result.stderr))

    tick_options = help_options("scripts/flight/tick_latido.py")
    registry_options = help_options("scripts/flight/registry_ops.py", "traspaso")
    commands = [
        line for line in out if "tick_latido.py" in line or "registry_ops.py" in line
    ]
    assert len(commands) == 4
    for line in commands:
        tokens = shlex.split(line.replace("\\", "/"))
        options = tick_options if "tick_latido.py" in line else registry_options
        assert set(token for token in tokens if token.startswith("--")) <= options, (
            repr((tokens, options))
        )
        if "registry_ops.py" in line:
            reason = tokens.index("--reason")
            assert tokens[reason + 1] == "relevo CO-10 -> CO-11"


@pytest.mark.parametrize(
    "other_relay",
    [False, True],
    ids=["sin-recibo", "otro-relevo"],
)
def test_232v_vmb_sin_latidos(
    tmp_path: Path, monkeypatch, capsys, other_relay: bool
) -> None:
    """Mensaje B rechaza ausencia y recibo rc0 de otro relevo sin imprimirlo."""
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _b_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="B_DONE")
    if other_relay:
        with (flight / "ops" / "relevo_pasos.jsonl").open(
            "a", encoding="utf-8", newline="\n"
        ) as handle:
            handle.write(
                json.dumps(
                    {
                        "paso": "latidos",
                        "rc": 0,
                        "saliente": {"codigo": IN, "hilo": IN_THREAD},
                        "entrante": {"codigo": "CO-12", "hilo": "thread-12"},
                        "rutas": {},
                    }
                )
                + "\n"
            )
    capsys.readouterr()
    assert _invoke(monkeypatch, flight, motor, executor, "mensaje", "B") == 2
    out = capsys.readouterr().out
    assert "mensaje B requiere un recibo latidos rc 0" in out
    assert not any(line.startswith("FASE B APLICADA") for line in out.splitlines())


VES_CASES = [
    ("1-rb-intent", "RB_INTENT", ["volver"], "volver", None),
    ("2-b-intent", "B_INTENT", [], "fase B", None),
    ("3-a-done", "A_DONE", [], "mensaje A", None),
    ("4-a-mensaje", "A_DONE", ["mensaje A"], "ack", None),
    ("5-a-ack", "A_DONE", ["mensaje A", "ack"], "fase B", None),
    ("6-b-latidos", "B_DONE", [], "dia", None),
    ("7-b-mensaje", "B_DONE", ["latidos"], "mensaje B", None),
    (
        "8a-b-done",
        "B_DONE",
        [
            "dia",
            "preparar",
            "ensayar",
            "espera",
            "fase A",
            "mensaje A",
            "ack",
            "fase B",
            "latidos",
            "mensaje B",
        ],
        "dia",
        None,
    ),
    ("8b-sin-diario", None, ["mensaje B", "dia"], "preparar", None),
    (
        "8c-b-otro-relevo",
        "B_DONE",
        ["latidos", "mensaje B", "preparar"],
        "ensayar",
        "otro",
    ),
    ("8c-rb-done", "RB_DONE", ["volver", "preparar"], "ensayar", "actual"),
    (
        "8d-sin-diario",
        None,
        ["mensaje B", "dia", "preparar", "ensayar"],
        "fase A",
        None,
    ),
    ("9a-ajeno-al-guion", "B_DONE", ["dia"], "preparar", "otro"),
    (
        "9b-nuevo-ensayar",
        "B_DONE",
        ["latidos", "preparar", "ensayar"],
        "fase A",
        "otro",
    ),
    ("9c-b-sin-mensaje", "B_DONE", ["mensaje A", "ack", "fase B"], "latidos", None),
]


@pytest.mark.parametrize(
    "case",
    VES_CASES,
    ids=[item[0] for item in VES_CASES],
)
def test_232v_ves_estado(tmp_path: Path, monkeypatch, capsys, case: tuple) -> None:
    """estado recorre cada fila y no modifica bytes del vuelo."""
    _case_id, state, steps, expected, relay = case
    motor, _destino, flight = _world(tmp_path)
    if state is not None:
        _write(
            flight / "relevo_journal.json",
            {
                "state": state,
                "out_code": OUT,
                "out_thread": OUT_THREAD,
                "in_code": IN,
                "in_thread": IN_THREAD,
            },
        )
    records = []
    for step in steps:
        if relay == "otro" and step in {"preparar", "ensayar", "dia"}:
            outgoing = {"codigo": IN, "hilo": IN_THREAD}
            incoming = {"codigo": "CO-12", "hilo": "thread-12"}
        else:
            outgoing = {"codigo": OUT, "hilo": OUT_THREAD}
            incoming = {"codigo": IN, "hilo": IN_THREAD}
        records.append(
            {
                "paso": step,
                "rc": 0,
                "saliente": outgoing,
                "entrante": incoming,
            }
        )
    if records:
        (flight / "ops" / "relevo_pasos.jsonl").write_text(
            "\n".join(json.dumps(item) for item in records) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def file_bytes() -> dict[str, bytes]:
        return {
            path.relative_to(flight).as_posix(): path.read_bytes()
            for path in flight.rglob("*")
            if path.is_file()
        }

    before = file_bytes()
    capsys.readouterr()
    assert _invoke(monkeypatch, flight, motor, ToyExecutor(flight), "estado") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["siguiente"] == expected, repr((out, expected, records))
    assert file_bytes() == before


@pytest.mark.parametrize(
    "outputs, rc, expected, sleeps, cause",
    [
        (
            [
                "CTX_LECTURA code=CO-10 estado=OK tramo=400000 acumulado=400000 compactaciones=1 motivo=umbral_hito aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
                "CTX_LECTURA code=CO-10 estado=OK tramo=500000 acumulado=500000 compactaciones=1 motivo=umbral_hito aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
            ],
            0,
            0,
            1,
            "",
        ),
        (
            [
                "CTX_LECTURA code=CO-10 estado=OK tramo=400000 acumulado=400000 compactaciones=1 motivo=umbral_hito aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
                "CTX_LECTURA code=CO-10 estado=OK tramo=400000 acumulado=400000 compactaciones=1 motivo=umbral_hito aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
            ],
            0,
            2,
            2,
            "CTX_LECTURA code=CO-10 estado=OK tramo=400000 acumulado=400000 compactaciones=1 motivo=umbral_hito aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0",
        ),
        (
            [
                "CTX_LECTURA code=CO-10 estado=NO_MEDIDO tramo=900000 acumulado=900000 compactaciones=1 motivo=sin_transcript aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
                "CTX_LECTURA code=CO-10 estado=NO_MEDIDO tramo=900000 acumulado=900000 compactaciones=1 motivo=sin_transcript aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0\n",
            ],
            0,
            2,
            2,
            "CTX_LECTURA code=CO-10 estado=NO_MEDIDO tramo=900000 acumulado=900000 compactaciones=1 motivo=sin_transcript aviso=NO fuente=ctx_acumulado native_id=toy edad_verificacion=0 edad_ultimo_usage=0",
        ),
        (["fallo ctx\n"], 1, 2, 0, "fallo ctx"),
    ],
    ids=["umbral-segunda", "tope", "no-medido", "rc1"],
)
def test_232v_vep_espera_lecturas_reales(
    tmp_path: Path,
    monkeypatch,
    capsys,
    outputs: list[str],
    rc: int,
    expected: int,
    sleeps: int,
    cause: str,
) -> None:
    """Espera interpreta CTX_LECTURA, duerme o informa su ultima lectura."""
    motor, _destino, flight = _world(tmp_path)
    current = [dt.datetime.now(dt.timezone.utc)]
    sleep_count = [0]
    executor = ToyExecutor(flight, ctx_outputs=outputs, ctx_rc=rc)

    def now():
        return current[0]

    def sleep(seconds: int):
        sleep_count[0] += 1
        current[0] += dt.timedelta(seconds=seconds)

    result = _invoke(
        monkeypatch,
        flight,
        motor,
        executor,
        "espera",
        now=now,
        sleep=sleep,
        umbral="500000",
        tope_min="2",
    )
    output = capsys.readouterr().out
    assert result == expected, output
    assert sleep_count[0] == sleeps
    assert cause in output
    if expected == 2 and rc == 0:
        assert "ultima lectura literal" in output


@pytest.mark.skipif(os.name != "nt", reason="wiring-powershell-solo-windows")
def test_232v_v02d_ve2e_rutas_del_actor(tmp_path: Path) -> None:
    """La serie completa se monta y se ejecuta en procesos aislados.

    Before: ``_real_world`` crea dos repositorios temporales y un vuelo vacio.
    During: instala un interprete de juguete dentro del motor y lanza cada paso.
    After: verifica recibos, identidad del actor, roster final y estado sin escritura.
    """
    motor, destino, flight, _ops, ids = _real_world(tmp_path)
    _git(motor, "config", "core.autocrlf", "false")
    venv = motor / ".venv"
    scripts = venv / "Scripts"
    site = venv / "Lib" / "site-packages"
    scripts.mkdir(parents=True)
    site.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(
        "home = " + str(Path(sys.base_prefix)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    shutil.copy2(sys.executable, scripts / "python.exe")
    (site / "real.pth").write_text(
        str(Path(sys.executable).parent.parent / "Lib" / "site-packages") + "\n",
        encoding="utf-8",
        newline="\n",
    )
    interpreter = scripts / "python.exe"
    actor_dir = flight / "diseno" / "co9"
    actor_dir.mkdir(parents=True, exist_ok=True)
    actor_ops = actor_dir / "ops"
    actor_ops.mkdir()
    actor_monitor = actor_dir / "monitor.ps1"
    actor_probe = actor_dir / "probe.py"
    actor_codex = actor_dir / "codex"
    actor_monitor.write_text("x\n", encoding="utf-8", newline="\n")
    actor_probe.write_text("x\n", encoding="utf-8", newline="\n")
    actor_codex.mkdir()
    outputs: list[str] = []

    def step(*parts: object) -> str:
        rc, output = _real_step(
            motor,
            flight,
            actor_ops,
            destino,
            *parts,
            interpreter=interpreter,
            in_code="CO-11",
            in_thread=ids["CO-11"],
            monitor=actor_monitor,
            probe=actor_probe,
            codex_home=actor_codex,
        )
        assert rc == 0, output
        assert output.strip()
        outputs.append(output)
        return output

    step("dia")
    step("preparar")
    step("ensayar")
    _write(
        actor_ops / "ctx_tick_state.json",
        {
            "sessions": {
                "CO-10": {
                    "pico": 503421,
                    "limite_persistido": {
                        "generacion": "toy",
                        "motivo": "umbral_hito",
                    },
                }
            }
        },
    )
    step("fase", "A")
    step("mensaje", "A")
    _create_ack_store(
        destino / "t3.sqlite",
        now=dt.datetime.fromtimestamp(time.time(), dt.timezone.utc),
        actor_thread=ids["CO-9"],
        in_thread=ids["CO-11"],
    )
    step("ack")
    step("fase", "B")
    step("latidos")
    step("mensaje", "B")
    state_output = step("estado")

    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    active = roster["active_roles"]
    assert active["orquestador"]["session_code"] == "CO-11"
    assert active["supervisor"]["session_code"] == "CO-10"
    changes = [
        json.loads(line)
        for line in (flight / "roster_changes.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    actor = [item for item in changes if item.get("change") == "actor_identity"]
    assert actor and isinstance(actor[-1].get("paso_id"), str) and actor[-1]["paso_id"]
    receipts = [
        json.loads(line)
        for line in (actor_ops / "relevo_pasos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    expected_steps = {
        "dia",
        "preparar",
        "ensayar",
        "fase A",
        "mensaje A",
        "ack",
        "fase B",
        "latidos",
        "mensaje B",
    }
    assert all(
        any(item.get("paso") == name and item.get("rc") == 0 for item in receipts)
        for name in expected_steps
    )
    assert not any(item.get("paso") == "estado" for item in receipts)
    assert len(outputs) == 10
    assert json.loads(state_output)["siguiente"] == "dia"


def test_232v_v17a_norma_coincide_con_help_real() -> None:
    """La norma y las opciones del proceso real mantienen el mismo contrato.

    Before: la norma enumera los pasos y opciones del relevo.
    During: ejecuta ``paquete_relevo.py --help`` como proceso y compara ambos.
    After: todos los pasos y opciones normativos existen literalmente en help.
    """
    root = Path(__file__).resolve().parents[2]
    norma_path = root / ".agent/rules/common/arranque_coordinadora_agnostica.md"
    norma = norma_path.read_text(encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", "scripts/flight/paquete_relevo.py", "--help"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    help_text = result.stdout + result.stderr
    assert result.returncode == 0, help_text
    usage_match = re.search(r"\{(dia,[^}]+)\}", help_text)
    assert usage_match is not None
    help_steps = set(usage_match.group(1).split(","))
    section_start = norma.index(
        "## Monitorizacion de contexto y planificacion del relevo"
    )
    section_end = len(norma)
    for marker in ("\n## ", "\n<!-- ANCLAS_REMOTAS_TRANSITORIAS"):
        position = norma.find(marker, section_start + 1)
        if position != -1:
            section_end = min(section_end, position)
    section = norma[section_start:section_end]
    section_lines = section.splitlines()
    bullet_start = next(
        index
        for index, line in enumerate(section_lines)
        if line.startswith("- El relevo lo hace la supervisora con")
    )
    bullet_end = next(
        (
            index
            for index in range(bullet_start + 1, len(section_lines))
            if section_lines[index].startswith("-")
        ),
        len(section_lines),
    )
    bullet = "\n".join(section_lines[bullet_start:bullet_end])
    quoted = {
        item
        for item in re.findall(r"`([^`]+)`", bullet)
        if not item.startswith("scripts/flight/")
    }
    compound_steps = {"fase A", "fase B", "mensaje A", "mensaje B"}
    assert compound_steps <= quoted
    norma_steps = {
        item.split()[0] if item in compound_steps else item for item in quoted
    }
    assert norma_steps == help_steps
    named_options = set(re.findall(r"--[A-Za-z0-9-]+", section))
    help_options = set(re.findall(r"--[A-Za-z0-9-]+", help_text))
    assert named_options
    assert named_options <= help_options


def test_369g_o21_mensaje_a_cp1252(tmp_path: Path, monkeypatch) -> None:
    """o-21 hace imprimible el mensaje A cuando stdout es cp1252.

    Before: el vuelo rotado contiene una orden con parte y resumen Unicode.
    During: mensaje A se ejecuta con stdout reemplazado por un buffer cp1252.
    After: rc 0, la parte contiene el escape de flecha y el mensaje termina entero.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="A_DONE")
    orders = flight / "ordenes_usuario.jsonl"
    row = {
        "tipo": "orden",
        "messageId": "00000000-0000-4000-8000-000000000001",
        "fecha": "2026-12-01T10:00:00.000Z",
        "hilo": "h1",
        "texto": "texto \u2192 \U0001f680",
        "resumen": "resumen \u2192 \U0001f680",
        "anotada_por": "CO-1",
        "pendientes": ["parte \u2192 \U0001f680"],
    }
    orders.write_text(
        json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    buffer = io.BytesIO()
    wrapper = io.TextIOWrapper(buffer, encoding="cp1252")
    original = sys.stdout
    sys.stdout = wrapper
    try:
        rc = _invoke(monkeypatch, flight, motor, executor, "mensaje", "A")
    finally:
        wrapper.flush()
        sys.stdout = original
    output = buffer.getvalue().decode("cp1252").splitlines()
    assert rc == 0, "o-21 rc"
    part_line = next(line for line in output if line.startswith("- SIN APLICAR"))
    assert part_line == (
        "- SIN APLICAR 2026-12-01 00000000-0000-4000-8000-000000000001 "
        "parte \\u2192 \\U0001f680"
    ), "o-21 parte"
    assert output[-1] == "No lances nada ni toques el registro hasta recibir FASE B.", (
        "o-21 entero"
    )


@pytest.mark.parametrize(
    "case", ["lista", "objeto", "anidada"], ids=["lista", "objeto", "anidada"]
)
def test_369g_o22_mensaje_a_entero(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """o-22 mantiene entero el mensaje A ante una linea rara del registro.

    Before: el vuelo rotado contiene una orden valida y una linea ilegible.
    During: mensaje A genera el relevo sin leer parcialmente el registro.
    After: rc 0, la linea 4 es NO MEDIDO y el mensaje conserva su ultima linea.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="A_DONE")
    orders = flight / "ordenes_usuario.jsonl"
    row = {
        "tipo": "orden",
        "messageId": "00000000-0000-4000-8000-000000000001",
        "fecha": "2026-12-01T10:00:00.000Z",
        "hilo": "h1",
        "texto": "texto",
        "resumen": "resumen",
        "anotada_por": "CO-1",
        "pendientes": [],
    }
    rare = (
        b'{"tipo": []}\n'
        if case == "lista"
        else b'{"tipo": {}}\n'
        if case == "objeto"
        else b"[" * 100000
    )
    orders.write_bytes((json.dumps(row) + "\n").encode("utf-8") + rare)
    capsys.readouterr()
    rc = _invoke(monkeypatch, flight, motor, executor, "mensaje", "A")
    captured = capsys.readouterr()
    output = captured.out.splitlines()
    assert rc == 0, f"o-22 rc: {rc} {output[-1:]}"
    draft_index = next(
        index for index, line in enumerate(output) if line.startswith("3. BORRADOR")
    )
    assert (
        output[draft_index + 1].startswith("4. ")
        and "NO MEDIDO" in output[draft_index + 1]
    ), "o-22 linea 4"
    assert output[-1] == "No lances nada ni toques el registro hasta recibir FASE B.", (
        "o-22 entero"
    )


@pytest.mark.parametrize(
    "case",
    ["con_fichero", "sin_fichero", "roto"],
    ids=["con_fichero", "sin_fichero", "roto"],
)
def test_369g_o09_mensaje_a_lleva_ordenes(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    """o-09 entrega a la entrante las ordenes y el uso del registro.

    Before: el vuelo esta rotado y puede tener un registro valido, ausente o roto.
    During: se genera mensaje A mediante el mundo ToyExecutor canonico.
    After: rc 0 conserva el mensaje entero y muestra la linea de ordenes esperada.
    """
    motor, _destino, flight = _world(tmp_path)
    executor = ToyExecutor(flight)
    _e3_ready(monkeypatch, flight, motor, executor)
    _rotated_journal(flight, state="A_DONE")
    orders = flight / "ordenes_usuario.jsonl"
    if case == "con_fichero":
        rows = [
            {
                "tipo": "orden",
                "messageId": "00000000-0000-4000-8000-000000000001",
                "fecha": "2026-12-01T10:00:00.000Z",
                "hilo": "h1",
                "texto": "texto viejo",
                "resumen": "vieja",
                "anotada_por": "CO-1",
                "pendientes": ["parte uno"],
            },
            {
                "tipo": "orden",
                "messageId": "00000000-0000-4000-8000-000000000002",
                "fecha": "2026-12-02T10:00:00.000Z",
                "hilo": "h1",
                "texto": "texto nueva",
                "resumen": "nueva",
                "anotada_por": "CO-2",
                "pendientes": [],
            },
            {
                "tipo": "orden",
                "messageId": "00000000-0000-4000-8000-000000000003",
                "fecha": "2026-12-03T10:00:00.000Z",
                "hilo": "h1",
                "texto": "texto retirada",
                "resumen": "retirada",
                "anotada_por": "CO-3",
                "pendientes": [],
            },
            {
                "tipo": "retirada",
                "messageId": "00000000-0000-4000-8000-000000000004",
                "fecha": "2026-12-04T10:00:00.000Z",
                "hilo": "h1",
                "texto": "texto retirada Z",
                "resumen": "retira C",
                "anotada_por": "CO-4",
                "orden": "00000000-0000-4000-8000-000000000003",
                "pendientes": [],
            },
        ]
        orders.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
            newline="\n",
        )
    elif case == "roto":
        orders.write_text('{"tipo":"orden"\n', encoding="utf-8", newline="\n")
    capsys.readouterr()
    rc = _invoke(monkeypatch, flight, motor, executor, "mensaje", "A")
    out = capsys.readouterr().out.splitlines()
    assert rc == 0, "o-09 rc"
    draft_index = next(
        index for index, line in enumerate(out) if line.startswith("3. BORRADOR")
    )
    line_four = out[draft_index + 1]
    if case == "con_fichero":
        assert (
            line_four
            == "4. ORDENES DEL USUARIO: 1 partes SIN APLICAR, 2 vigentes, 1 retiradas"
        ), "o-09 linea 4"
        assert out[draft_index + 2 : draft_index + 5] == [
            "- SIN APLICAR 2026-12-01 00000000-0000-4000-8000-000000000001 parte uno",
            "- 2026-12-02 00000000-0000-4000-8000-000000000002 nueva",
            "- 2026-12-01 00000000-0000-4000-8000-000000000001 vieja",
        ], "o-09 ordenes"
        usage = out[draft_index + 5]
        assert (
            "user_orders_registry.py" in usage
            and "listar|anotar|aplicar|retirar" in usage
            and str(flight) in usage
        ), "o-09 orden de uso"
        assert (
            out[-1] == "No lances nada ni toques el registro hasta recibir FASE B."
        ), "o-09 entero"
    else:
        cause = "FileNotFoundError" if case == "sin_fichero" else "JSONDecodeError"
        assert "NO MEDIDO" in line_four and cause in line_four, "o-09 linea 4"
        assert (
            out[-1] == "No lances nada ni toques el registro hasta recibir FASE B."
        ), "o-09 entero"
