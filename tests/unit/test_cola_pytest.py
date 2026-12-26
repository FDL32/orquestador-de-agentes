"""Complete queue contract cases for WOT-2026-440g.

Before: each case creates temporary Git repositories only.
During: fake scripts and gates exercise the queue without running pytest.
After: each case checks state, calls and boundary behavior.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from scripts.flight import cola_pytest as cola, integrate_ticket as it


@pytest.fixture(autouse=True)
def _clean_queue_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: the host may contain queue variables. During: remove them.
    After: every child environment starts without queue context.
    """
    monkeypatch.delenv("COLA_PYTEST_PASE", raising=False)
    monkeypatch.delenv("COLA_PYTEST_FLIGHT_DIR", raising=False)


def _git(repo: Path, *args: str) -> str:
    """Before: repo is a temporary Git repository. During: run Git.
    After: return stdout without its final newline.
    """
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _commit(repo: Path, relative: str, content: str, message: str) -> str:
    """Before: relative is inside repo. During: write and commit one file.
    After: return the new HEAD SHA.
    """
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", relative)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Mundo:
    """Before: root is empty. During: create motor, worktrees, roster and fakes.
    After: expose deterministic queue operations for every test case.
    """

    root: Path
    motor: Path = field(init=False)
    flight: Path = field(init=False)
    destino: Path = field(init=False)
    base: str = field(init=False)
    arboles: dict[str, tuple[Path, str]] = field(default_factory=dict)
    guiones: dict[str, Any] = field(default_factory=dict)
    puertas: list[Any] = field(default_factory=list)
    codigos: dict[str, list[int]] = field(default_factory=dict)
    avance: dict[str, timedelta] = field(default_factory=dict)
    suenos: int = 0
    llamadas: list[dict[str, Any]] = field(default_factory=list)
    reloj: datetime = field(
        default_factory=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc)
    )
    al_dormir: Any = None
    paso_actual: str = ""

    def __post_init__(self) -> None:
        """Before: root is isolated. During: initialize all fixture files.
        After: motor HEAD and its first candidate are clean commits.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        self.motor = self.root / "motor"
        self.motor.mkdir()
        _git(self.motor, "init", "-q", "-b", "vuelo")
        _git(self.motor, "config", "core.autocrlf", "false")
        _git(self.motor, "config", "user.email", "test@example.invalid")
        _git(self.motor, "config", "user.name", "Test")
        for relative, content in {
            "README.md": "base\n",
            "tests/unit/test_x.py": "def test_x():\n    assert True\n",
            "tests/unit/test_rojo.py": "def test_rojo():\n    assert False\n",
            "scripts/run_pytest_safe.py": (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "root = Path(__file__).resolve().parents[2]\n"
                "log = root / 'llamadas.jsonl'\n"
                "row = {'quien': 'corredor', 'argv': sys.argv[1:], "
                "'cola': any(k.startswith('COLA_PYTEST_') for k in os.environ), "
                "'agent': 'AGENT_PROJECT_ROOT' in os.environ}\n"
                "with log.open('a', encoding='utf-8') as handle:\n"
                "    handle.write(json.dumps(row) + '\\n')\n"
                "raise SystemExit(1 if any('test_rojo' in x for x in sys.argv) else 0)\n"
            ),
            "scripts/flight/integrate_ticket.py": (
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "root = Path(__file__).resolve().parents[2]\n"
                "log = root.parent / 'llamadas.jsonl'\n"
                "row = {'quien': 'puerta', 'argv': sys.argv[1:], "
                "'cola': any(k.startswith('COLA_PYTEST_') for k in os.environ), "
                "'agent': 'AGENT_PROJECT_ROOT' in os.environ}\n"
                "with log.open('a', encoding='utf-8') as handle:\n"
                "    handle.write(json.dumps(row) + '\\n')\n"
            ),
        }.items():
            target = self.motor / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.base = _commit(self.motor, "README.md", "base\n", "base")
        _git(self.motor, "add", "-A")
        _git(self.motor, "commit", "-q", "--amend", "--no-edit")
        self.base = _git(self.motor, "rev-parse", "HEAD")
        self.flight = self.root / "flight"
        self.flight.mkdir()
        self.roster("CO-1", "hilo-1")
        self.destino = self.root / "destino"
        self.destino.mkdir()
        self.guion_dir = self.root / "guiones"
        self.guion_dir.mkdir()
        self.bash = self.root / "bash.py"
        self.bash.write_text("# fake bash\n", encoding="utf-8")

    def roster(self, code: str, thread: str) -> None:
        """Before: code and thread describe a coordinator. During: write roster JSON.
        After: apuntar sees exactly that active role.
        """
        (self.flight / "flight_roster.json").write_text(
            json.dumps(
                {
                    "active_roles": {
                        "orquestador": {"session_code": code, "threadId": thread}
                    }
                }
            ),
            encoding="utf-8",
        )

    def arbol(self, ticket: str) -> tuple[Path, str]:
        """Before: ticket is a unique branch name. During: add a worktree and source commit.
        After: return path and SHA40.
        """
        if ticket in self.arboles:
            return self.arboles[ticket]
        path = self.root / f"a_{ticket}"
        _git(self.motor, "worktree", "add", "-q", "-b", ticket, str(path), self.base)
        sha = _commit(path, f"src/{ticket}.py", "VALUE = 1\n", f"{ticket}: change")
        self.arboles[ticket] = (path, sha)
        return path, sha

    def apunta(self, ticket: str, **changes: Any) -> int:
        """Before: ticket has a candidate worktree. During: call apuntar.
        After: return its rc.
        """
        tree, commit = self.arbol(ticket)
        script = self.guion_dir / f"{ticket}.py"
        script.write_text("# external script\n", encoding="utf-8")
        solo = bool(changes.pop("solo", False))
        steps = changes.pop("pasos", "nuevas=verde,m1=rojo")
        args = [
            "apuntar",
            "--flight-dir",
            str(self.flight),
            "--motor-root",
            str(self.motor),
            "--ticket",
            ticket,
            "--arbol",
            str(changes.pop("arbol", tree)),
            "--commit",
            changes.pop("commit", commit),
            "--guion",
            str(changes.pop("guion", script)),
            "--minutos",
            str(changes.pop("minutos", 10)),
            "--plazo",
            str(changes.pop("plazo", 60)),
            "--autoriza",
            changes.pop("autoriza", "CO-1"),
            "--hilo",
            changes.pop("hilo", "hilo-1"),
        ]
        if steps is not None:
            args.extend(["--pasos", steps])
        if solo:
            args.append("--solo-tanda")
        else:
            args.extend(["--modo", changes.pop("modo", "cherry-pick")])
        if changes.pop("bloquea", False):
            args.append("--bloquea-si-roja")
        return cola.main(args, self.entorno())

    def entrada(self, ticket: str) -> dict[str, Any]:
        """Before: ticket has one valid entry. During: read queue JSON.
        After: return that entry.
        """
        for path in cola._entry_paths(self.flight):
            value = cola._entry(path)
            if value is not None and value.get("ticket") == ticket:
                return value
        raise AssertionError(ticket)

    def ahora(self) -> datetime:
        """Before: the clock is aware. During: return it unchanged.
        After: no system clock is read.
        """
        return self.reloj

    def dormir(self, seconds: float) -> None:
        """Before: seconds is simulated. During: advance and run callback.
        After: no real sleep occurs.
        """
        self.suenos += 1
        if self.suenos >= 500:
            raise AssertionError("demasiados suenos")
        self.reloj += timedelta(seconds=seconds)
        if self.al_dormir is not None:
            self.al_dormir(seconds)

    def entorno(self) -> cola.Entorno:
        """Before: this world owns time and processes. During: inject both.
        After: queue operations are deterministic.
        """
        return cola.Entorno(self.ahora, self.dormir, self.ejecuta)

    def _script(self, ticket: str) -> int:
        """Before: a fake bash starts ticket. During: call each declared step.
        After: return zero while step rc values remain recorded in entries.
        """
        entry = self.entrada(ticket)
        callback = self.guiones.get(ticket)
        if callback is not None:
            return callback(self, entry)
        order = [name for name in ("nuevas", "m1") if name in entry["pasos_declarados"]]
        order.extend(name for name in entry["pasos_declarados"] if name not in order)
        for name in order:
            self.paso_actual = name
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(self.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    name,
                    "--",
                    "tests/unit/test_x.py",
                ],
                self.entorno(),
            )
        return 0

    def _door_default(self, argv: list[str], output: Path) -> int:
        """Before: argv identifies a candidate gate. During: apply it and write receipt.
        After: motor and destination record a valid fake receipt.
        """
        ticket = argv[argv.index("--ticket") + 1]
        candidate = argv[argv.index("--candidate") + 1]
        cherry = "--cherry-pick" in argv
        base = _git(self.motor, "rev-parse", "HEAD")
        if cherry:
            merge_base = _git(self.motor, "merge-base", base, candidate)
            _git(self.motor, "cherry-pick", f"{merge_base}..{candidate}")
            head = _git(self.motor, "rev-parse", "HEAD")
        else:
            merge_base = base
            _git(self.motor, "merge", "--ff-only", candidate)
            head = candidate
        receipt = {
            "schema": 1,
            "tip": head if cherry else candidate,
            "ticket": ticket,
            "mode": "cherry-pick" if cherry else "integrate",
            "audit_ok": True,
            "head_after": head,
            "audited_tip": candidate,
            "merge_base": merge_base,
            "blobs": {},
        }
        it.write_receipt(self.destino, receipt)
        output.write_text("OK fake gate\n", encoding="utf-8")
        return 0

    def ejecuta(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        salida: Path,
        errores: Path | None,
    ) -> int:
        """Before: argv is a child queue process. During: dispatch fake script, runner or gate.
        After: record call metadata and return the configured code.
        """
        kind = "otro"
        if len(argv) > 1 and argv[1].endswith("run_pytest_safe.py"):
            kind = "corredor"
        elif len(argv) > 1 and argv[1].endswith("integrate_ticket.py"):
            kind = "puerta"
        elif argv and argv[0] == str(self.bash):
            kind = "guion"
        self.llamadas.append(
            {
                "tipo": kind,
                "argv": list(argv),
                "env_keys": set(env),
                "pase": env.get(cola.PASE_ENV),
                "paso": self.paso_actual if kind == "corredor" else None,
            }
        )
        salida.parent.mkdir(parents=True, exist_ok=True)
        salida.write_text("", encoding="utf-8")
        if errores is not None:
            errores.parent.mkdir(parents=True, exist_ok=True)
            errores.write_text("", encoding="utf-8")
        if kind == "guion":
            ticket = Path(argv[1]).stem
            return self._script(ticket)
        if kind == "corredor":
            values = self.codigos.setdefault(self.paso_actual, [0])
            rc = values.pop(0) if len(values) > 1 else values[0]
            self.reloj += self.avance.get(self.paso_actual, timedelta())
            if rc not in {0, 75, 76}:
                salida.write_text("FAILED tests/unit/test_x.py\n", encoding="utf-8")
            return rc
        if kind == "puerta":
            if self.puertas:
                return self.puertas.pop(0)(self, argv, env, salida)
            return self._door_default(argv, salida)
        return 0

    def corre(self, hasta: str = "2030-01-01T23:00:00+00:00") -> int:
        """Before: entries are pointed. During: run the queue with fake bash.
        After: return cola.main rc.
        """
        return cola.main(
            [
                "correr",
                "--flight-dir",
                str(self.flight),
                "--project-root",
                str(self.destino),
                "--motor-root",
                str(self.motor),
                "--hasta",
                hasta,
                "--bash",
                str(self.bash),
            ],
            self.entorno(),
        )


def _new(tmp_path: Path, name: str) -> Mundo:
    """Before: tmp_path is a test root. During: create one isolated world.
    After: return Mundo.
    """
    return Mundo(tmp_path / name)


@pytest.fixture
def mundo(tmp_path: Path) -> Mundo:
    """Before: a temporary root is available. During: build the fixture world.
    After: return it.
    """
    return Mundo(tmp_path / "world")


def _state(world: Mundo, ticket: str) -> str:
    """Before: ticket is queued. During: read its state.
    After: return the literal state.
    """
    return world.entrada(ticket)["estado"]


def test_440g_q01_only_the_queued_commit(tmp_path: Path) -> None:
    """Before: cover wrong HEAD, cherry, ff, changed tree, branch and clone.
    During: run each isolated variant. After: only the pointed SHA is eligible.
    """
    world = _new(tmp_path, "q01a")
    assert world.apunta("WOT-2026-440g") == 0
    tree, _ = world.arbol("WOT-2026-440g")
    _commit(tree, "late.txt", "late\n", "late")
    world.corre()
    assert _state(world, "WOT-2026-440g") == "no_verificable"
    assert len([c for c in world.llamadas if c["tipo"] == "puerta"]) == 0
    for mode in ("cherry-pick", "ff"):
        world = _new(tmp_path, f"q01-{mode}")
        assert world.apunta("WOT-2026-440g", modo=mode) == 0
        world.codigos["m1"] = [1]
        world.corre()
        assert _state(world, "WOT-2026-440g") == "integrada"
        call = next(c for c in world.llamadas if c["tipo"] == "puerta")
        candidate = call["argv"][call["argv"].index("--candidate") + 1]
        assert candidate == world.entrada("WOT-2026-440g")["commit"]
        assert ("--cherry-pick" in call["argv"]) is (mode == "cherry-pick")
        assert call["argv"][call["argv"].index("--project-root") + 1] == str(
            world.destino.resolve()
        )
        assert call["argv"][call["argv"].index("--motor-root") + 1] == str(
            world.motor.resolve()
        )
    world = _new(tmp_path, "q01c")
    world.apunta("WOT-2026-440g", pasos="nuevas=verde,m1=rojo")

    def candidate_moves(
        w: Mundo, argv: list[str], _env: dict[str, str], out: Path
    ) -> int:
        tree, _ = w.arbol("WOT-2026-440g")
        _commit(tree, "late-during-door.txt", "late\n", "late during door")
        out.write_text(
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y\n",
            encoding="utf-8",
        )
        return 2

    world.puertas = [candidate_moves]
    world.codigos["m1"] = [1]
    world.corre()
    assert _state(world, "WOT-2026-440g") == "no_verificable", world.entrada(
        "WOT-2026-440g"
    )
    assert len([c for c in world.llamadas if c["tipo"] == "puerta"]) == 1
    assert world.entrada("WOT-2026-440g")["detalle"].startswith("HEAD del arbol no es")

    world = _new(tmp_path, "q01d")
    assert world.apunta("WOT-2026-440g", commit="WOT-2026-440g") == 2
    assert not list((world.flight / "cola_pytest").glob("*.json"))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(world.motor), str(clone))
    assert world.apunta("WOT-2026-440b", arbol=clone) == 2
    assert not list((world.flight / "cola_pytest").glob("*.json"))


def test_440g_q02_dirty_tree_before_and_after(tmp_path: Path) -> None:
    """Before: dirty the tree before and after pointing. During: run both variants.
    After: no dirty candidate runs.
    """
    world = _new(tmp_path, "q02a")
    tree, _ = world.arbol("WOT-2026-440g")
    (tree / "before.txt").write_text("dirty\n", encoding="utf-8")
    assert world.apunta("WOT-2026-440g") == 2
    assert not list((world.flight / "cola_pytest").glob("*.json"))
    world = _new(tmp_path, "q02b")
    assert world.apunta("WOT-2026-440g") == 0
    tree, _ = world.arbol("WOT-2026-440g")
    (tree / "after.txt").write_text("dirty\n", encoding="utf-8")
    world.corre()
    assert _state(world, "WOT-2026-440g") == "no_verificable"
    assert "after.txt" in world.entrada("WOT-2026-440g")["detalle"]
    assert not [c for c in world.llamadas if c["tipo"] == "guion"]


def test_440g_q03_changed_script_does_not_run(mundo: Mundo) -> None:
    """Before: point a clean candidate. During: edit its script. After: no script runs."""
    assert mundo.apunta("WOT-2026-440g") == 0
    next(mundo.guion_dir.glob("*.py")).write_text("changed\n", encoding="utf-8")
    mundo.corre()
    assert _state(mundo, "WOT-2026-440g") == "no_verificable"
    assert not [c for c in mundo.llamadas if c["tipo"] == "guion"]


def test_440g_q04_surviving_mutant_is_red(mundo: Mundo) -> None:
    """Before: m1 returns zero. During: run the tanda. After: roja_tanda precedes gate."""
    mundo.codigos["m1"] = [0]
    assert mundo.apunta("WOT-2026-440g") == 0
    mundo.corre()
    assert _state(mundo, "WOT-2026-440g") == "roja_tanda"
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]
    assert "m1" in mundo.entrada("WOT-2026-440g")["detalle"]


@pytest.mark.parametrize("code", [2, 5, 3221225477])
def test_440g_q05_non_mutant_red_codes(code: int, mundo: Mundo) -> None:
    """Before: m1 returns code. During: run. After: exact code is stored as red."""
    mundo.codigos["m1"] = [code]
    assert mundo.apunta("WOT-2026-440g") == 0
    mundo.corre()
    assert mundo.entrada("WOT-2026-440g")["pasos"]["m1"]["rc"] == code
    assert _state(mundo, "WOT-2026-440g") == "roja_tanda"
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]


def test_440g_q06_steps_and_colors(tmp_path: Path) -> None:
    """Before: cover missing, duplicate, one-color and invalid declarations.
    During: also call a forged step and a valid solo step. After: only solo is accepted.
    """
    bad = [None, "", "a=verde,a=rojo", "a=verde,b=verde", "a=rojo", "a=azul,b=rojo"]
    for index, value in enumerate(bad):
        world = _new(tmp_path, f"q06-{index}")
        changes = {"pasos": None} if value is None else {"pasos": value}
        assert world.apunta("WOT-2026-440g", **changes) == 2
        assert not list((world.flight / "cola_pytest").glob("*.json"))
    world = _new(tmp_path, "q06good")
    assert world.apunta("WOT-2026-440g", solo=True, pasos="a=verde") == 0

    for name, setup in (("q06a", "script-only"), ("q06c", "red")):
        world = _new(tmp_path, name)
        assert world.apunta("WOT-2026-440g", pasos="nuevas=verde,m1=rojo") == 0
        if setup == "red":
            world.codigos["nuevas"] = [1]
        else:
            world.guiones["WOT-2026-440g"] = lambda *_: 0
        world.corre()
        assert _state(world, "WOT-2026-440g") == "roja_tanda"
        assert not [c for c in world.llamadas if c["tipo"] == "puerta"]

    world = _new(tmp_path, "q06b")
    assert world.apunta("WOT-2026-440g", pasos="nuevas=verde,m1=rojo") == 0

    def forged(w: Mundo, entry: dict[str, Any]) -> int:
        w.paso_actual = "nuevas"
        assert (
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(w.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    "nuevas",
                    "--",
                    "tests/unit/test_x.py",
                ],
                w.entorno(),
            )
            == 0
        )
        assert (
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(w.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    "fantasma",
                    "--",
                    "tests/unit/test_x.py",
                ],
                w.entorno(),
            )
            == 2
        )
        w.paso_actual = "m1"
        assert (
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(w.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    "m1",
                    "--color",
                    "verde",
                    "--",
                    "tests/unit/test_x.py",
                ],
                w.entorno(),
            )
            == 2
        )
        assert not [
            c for c in w.llamadas if c["tipo"] == "corredor" and c["paso"] == "m1"
        ]
        assert "m1" not in w.entrada("WOT-2026-440g")["pasos"]
        assert (
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(w.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    "nuevas",
                    "--",
                    "tests/unit/test_x.py",
                ],
                w.entorno(),
            )
            == 2
        )
        return 0

    world.guiones["WOT-2026-440g"] = forged
    world.corre()
    assert _state(world, "WOT-2026-440g") == "roja_tanda"


def test_440g_q07_retry_timeout_and_shared_deadline(tmp_path: Path) -> None:
    """Before: cover 76/75 retries, timeout, withdrawal and shared deadline.
    During: use fake time and runner codes. After: exact final states are written.
    """
    world = _new(tmp_path, "q07a")
    world.codigos["nuevas"] = [76, 76, 75, 0]
    world.codigos["m1"] = [1]
    world.apunta("WOT-2026-440g")
    world.corre()
    assert _state(world, "WOT-2026-440g") == "integrada"
    assert len([c for c in world.llamadas if c["tipo"] == "corredor"]) == 5
    assert len([c for c in world.llamadas if c["paso"] == "nuevas"]) == 4
    assert len([c for c in world.llamadas if c["paso"] == "m1"]) == 1
    world = _new(tmp_path, "q07b")
    world.codigos["nuevas"] = [75]
    world.avance["nuevas"] = timedelta(minutes=10)
    world.apunta("WOT-2026-440g", bloquea=True)
    world.corre()
    assert _state(world, "WOT-2026-440g") == "sin_turno"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    world = _new(tmp_path, "q07c")
    world.apunta("WOT-2026-440g", bloquea=True)
    entry = world.entrada("WOT-2026-440g")
    assert (
        cola.main(
            ["retirar", "--flight-dir", str(world.flight), "--entrada", entry["id"]],
            world.entorno(),
        )
        == 0
    )
    world.corre()
    assert _state(world, "WOT-2026-440g") == "retirada"
    assert not (world.flight / "cola_pytest" / "pausa.json").exists()
    world = _new(tmp_path, "q07d")
    world.codigos["nuevas"] = [0]
    world.codigos["m1"] = [75]
    world.avance["nuevas"] = timedelta(minutes=50)
    world.avance["m1"] = timedelta(minutes=11)
    world.apunta("WOT-2026-440g", pasos="nuevas=verde,m1=rojo")
    world.corre()
    assert _state(world, "WOT-2026-440g") == "sin_turno"
    m1_calls = [c for c in world.llamadas if c["paso"] == "m1"]
    assert len(m1_calls) == 1


def test_440g_q08_gate_decides_and_next_runs(tmp_path: Path) -> None:
    """Before: A has five gate paths and B follows. During: run all paths.
    After: retries, pauses, withdrawal and B integration match the contract.
    """

    def scenario(
        name: str, responses: list[Any], expected: str, door_count: int
    ) -> tuple[Mundo, list[dict[str, Any]]]:
        world = _new(tmp_path, name)
        world.apunta("WOT-2026-440a", minutos=1)
        world.apunta("WOT-2026-440b", minutos=20)
        world.codigos["m1"] = [1]
        world.puertas = list(responses)
        world.corre()
        assert _state(world, "WOT-2026-440a") == expected
        assert _state(world, "WOT-2026-440b") == "integrada"
        doors = [
            call
            for call in world.llamadas
            if call["tipo"] == "puerta"
            and call["argv"][call["argv"].index("--ticket") + 1] == "WOT-2026-440a"
        ]
        assert len(doors) == door_count
        assert (
            len(
                [
                    call
                    for call in world.llamadas
                    if call["tipo"] == "guion"
                    and Path(call["argv"][1]).stem == "WOT-2026-440a"
                ]
            )
            == 1
        )
        return world, doors

    def red(w: Mundo, a: list[str], e: dict[str, str], o: Path) -> int:
        o.write_text("FAIL gate\n", encoding="utf-8")
        return 1

    def moved(w: Mundo, a: list[str], e: dict[str, str], o: Path) -> int:
        if len([c for c in w.llamadas if c["tipo"] == "puerta"]) == 1:
            o.write_text(
                "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y\n",
                encoding="utf-8",
            )
            return 2
        return w._door_default(a, o)

    def turn(w: Mundo, a: list[str], e: dict[str, str], o: Path) -> int:
        o.write_text(
            "NO VERIFICABLE turno de pytest no concedido en 3600s: titular pid=1\n",
            encoding="utf-8",
        )
        return 2

    def error(w: Mundo, a: list[str], e: dict[str, str], o: Path) -> int:
        o.write_text("NO VERIFICABLE gate de gitleaks\n", encoding="utf-8")
        return 2

    scenario("q08a", [red], "roja_puerta", 1)
    _world_b, moved_doors = scenario("q08b", [moved, moved], "integrada", 2)
    assert moved_doors[0]["pase"] and moved_doors[1]["pase"]
    assert moved_doors[0]["pase"] != moved_doors[1]["pase"]
    scenario("q08c", [turn, turn], "no_verificable", 2)
    scenario("q08d", [error], "no_verificable", 1)
    world = _new(tmp_path, "q08e")
    world.apunta("WOT-2026-440a", minutos=1)
    world.apunta("WOT-2026-440b", minutos=20)
    world.codigos["m1"] = [1]

    def revoke(w: Mundo, a: list[str], e: dict[str, str], o: Path) -> int:
        paths = cola._runner_paths(w.motor)
        paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
        paths.relevo_lock.write_text(
            json.dumps({"pid": os.getpid(), "phase": "x"}), encoding="utf-8"
        )
        o.write_text(
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y\n",
            encoding="utf-8",
        )

        def withdraw_and_release(seconds: float) -> None:
            sleeps.append(seconds)
            assert (
                cola.main(
                    [
                        "retirar",
                        "--flight-dir",
                        str(w.flight),
                        "--entrada",
                        w.entrada("WOT-2026-440a")["id"],
                    ],
                    w.entorno(),
                )
                == 0
            )
            paths.relevo_lock.unlink(missing_ok=True)

        w.al_dormir = withdraw_and_release
        return 2

    world.puertas = [revoke]
    sleeps: list[float] = []
    world.al_dormir = lambda seconds: sleeps.append(seconds)
    world.corre()
    assert _state(world, "WOT-2026-440a") == "retirada"
    assert _state(world, "WOT-2026-440b") == "integrada"
    assert sleeps and all(seconds > 0 for seconds in sleeps)
    assert (
        len(
            [
                c
                for c in world.llamadas
                if c["tipo"] == "puerta"
                and c["argv"][c["argv"].index("--ticket") + 1] == "WOT-2026-440a"
            ]
        )
        == 1
    )


def test_440g_q09_roster_only_at_pointing(tmp_path: Path) -> None:
    """Before: exercise six roster failures then change coordinator after pointing.
    During: submit and run. After: only active-pointing authorization matters.
    """
    for index, changes in enumerate(
        (
            {"autoriza": "CO-2"},
            {"hilo": "otro"},
            {"roster": "{"},
            {"missing": True},
            {"autoriza": ""},
            {"hilo": ""},
        )
    ):
        world = _new(tmp_path, f"q09bad-{index}")
        if changes.pop("roster", None):
            (world.flight / "flight_roster.json").write_text("{", encoding="utf-8")
        if changes.pop("missing", False):
            (world.flight / "flight_roster.json").unlink()
        assert world.apunta("WOT-2026-440g", **changes) == 2
        assert not list((world.flight / "cola_pytest").glob("*.json"))
    world = _new(tmp_path, "q09ok")
    world.apunta("WOT-2026-440g")
    world.codigos["m1"] = [1]
    world.roster("CO-2", "hilo-2")
    world.corre()
    assert _state(world, "WOT-2026-440g") == "integrada"

    for missing in ("--autoriza", "--hilo"):
        world = _new(tmp_path, f"q09missing-{missing[-1]}")
        tree, commit = world.arbol("WOT-2026-440g")
        script = world.guion_dir / "WOT-2026-440g.py"
        args = [
            "apuntar",
            "--flight-dir",
            str(world.flight),
            "--motor-root",
            str(world.motor),
            "--ticket",
            "WOT-2026-440g",
            "--arbol",
            str(tree),
            "--commit",
            commit,
            "--guion",
            str(script),
            "--minutos",
            "10",
            "--plazo",
            "60",
            "--autoriza",
            "CO-1",
            "--hilo",
            "hilo-1",
            "--modo",
            "cherry-pick",
        ]
        args.remove(missing)
        args.remove("CO-1" if missing == "--autoriza" else "hilo-1")
        assert cola.main(args, world.entorno()) == 2
        assert not list((world.flight / "cola_pytest").glob("*.json"))


def test_440g_rejections_say_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: submit dirty, unauthorized, duplicate and undeclared requests.
    During: capture each rejection. After: every rc2 names its concrete cause.
    """
    world = _new(tmp_path, "reject-dirty")
    tree, _ = world.arbol("WOT-2026-440g")
    (tree / "dirty-reason.txt").write_text("dirty\n", encoding="utf-8")
    assert world.apunta("WOT-2026-440g") == 2
    assert "dirty-reason.txt" in capsys.readouterr().out

    world = _new(tmp_path, "reject-roster")
    assert world.apunta("WOT-2026-440g", autoriza="CO-2") == 2
    assert "CO-2" in capsys.readouterr().out

    world = _new(tmp_path, "reject-duplicate")
    assert world.apunta("WOT-2026-440g") == 0
    assert world.apunta("WOT-2026-440g") == 2
    assert world.entrada("WOT-2026-440g")["id"] in capsys.readouterr().out

    world = _new(tmp_path, "reject-step")
    assert world.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde") == 0
    entry = world.entrada("WOT-2026-440g")
    cola._transition(
        world.flight, entry["id"], {"apuntada"}, "en_tanda", "", world.ahora()
    )
    assert (
        cola.main(
            [
                "paso",
                "--flight-dir",
                str(world.flight),
                "--entrada",
                entry["id"],
                "--nombre",
                "fantasma",
                "--",
                "tests/unit/test_x.py",
            ],
            world.entorno(),
        )
        == 2
    )
    assert "fantasma" in capsys.readouterr().out


def test_440g_q10_real_lock_and_stale_file(mundo: Mundo) -> None:
    """Before: a real process holds CerrojoCola. During: run while held and after release.
    After: rc3 while live and stale unlocked files do not block.
    """
    mundo.apunta("WOT-2026-440g")
    code = "from pathlib import Path; import sys; sys.path.insert(0,sys.argv[2]); from scripts.flight.cola_pytest import CerrojoCola;\nwith CerrojoCola(Path(sys.argv[1])): print('LISTO',flush=True); sys.stdin.read()"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(mundo.motor),
            str(Path(__file__).resolve().parents[2]),
        ],
        cwd=mundo.motor,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None and process.stdout.readline().strip() == "LISTO"
    assert mundo.corre() == 3
    assert process.stdin is not None
    process.stdin.close()
    process.wait(timeout=10)
    assert mundo.corre() == 0
    stale = _new(mundo.root.parent, "q10-stale")
    stale.apunta("WOT-2026-440g")
    stale_path = (
        cola._runner_paths(stale.motor).cross_worktree_lock.parent / "cola_pytest.lock"
    )
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_bytes(b"\0" + json.dumps({"pid": os.getpid()}).encode())
    stale.codigos["m1"] = [1]
    assert stale.corre() == 0
    assert _state(stale, "WOT-2026-440g") == "integrada"


def test_440g_q11_reconcile_states(tmp_path: Path) -> None:
    """Before: seed each of the six startup reconciliation outcomes.
    During: vary applied commit, receipt, current tree and tanda state.
    After: only a matching receipt is integrated; all ambiguous histories stop safely.
    """

    def seed(world: Mundo, ticket: str, state: str = "en_puerta") -> dict[str, Any]:
        path = next(p for p in cola._entry_paths(world.flight) if ticket in p.name)
        data = cola._entry(path)
        data["estado"] = state
        data["head_m"] = world.base
        cola._atomic_write(path, data)
        return data

    world = _new(tmp_path, "q11a")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    _git(world.motor, "merge", "--ff-only", data["commit"])
    it.write_receipt(
        world.destino,
        {
            "schema": 1,
            "tip": data["commit"],
            "ticket": data["ticket"],
            "mode": "cherry-pick",
            "audit_ok": True,
            "head_after": data["commit"],
            "audited_tip": data["commit"],
            "blobs": {},
        },
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11b")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    it.write_receipt(
        world.destino,
        {
            "schema": 1,
            "tip": world.base,
            "mode": "integrate",
            "audit_ok": True,
            "head_after": world.base,
        },
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "interrumpida"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11c")
    world.apunta("WOT-2026-440a")
    seed(world, "WOT-2026-440a")
    world.corre()
    assert _state(world, "WOT-2026-440a") == "interrumpida"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11d")
    world.apunta("WOT-2026-440a")
    world.apunta("WOT-2026-440b")
    data = seed(world, "WOT-2026-440a")
    _git(world.motor, "merge", "--ff-only", data["commit"])
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada_sin_recibo"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    assert _state(world, "WOT-2026-440b") == "apuntada"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11e")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    _git(world.motor, "merge", "--ff-only", data["commit"])
    it.write_receipt(
        world.destino,
        {
            "schema": 1,
            "tip": world.base,
            "mode": "integrate",
            "audit_ok": True,
            "head_after": world.base,
        },
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada_sin_recibo"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11f")
    world.apunta("WOT-2026-440a")
    seed(world, "WOT-2026-440a", state="en_tanda")
    world.corre()
    assert _state(world, "WOT-2026-440a") == "interrumpida"
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]

    world = _new(tmp_path, "q11g")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    data["head_m"] = ""
    cola._atomic_write(
        next(p for p in cola._entry_paths(world.flight) if "440a" in p.name), data
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "interrumpida"
    assert not (world.flight / "cola_pytest" / "pausa.json").exists()

    world = _new(tmp_path, "q11i")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    _git(world.motor, "merge", "--ff-only", data["commit"])
    data["head_m"] = ""
    cola._atomic_write(
        next(p for p in cola._entry_paths(world.flight) if "440a" in p.name), data
    )
    it.write_receipt(
        world.destino,
        {
            "schema": 1,
            "tip": data["commit"],
            "ticket": data["ticket"],
            "mode": "integrate",
            "audit_ok": True,
            "head_after": data["commit"],
            "audited_tip": data["commit"],
            "blobs": {},
        },
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada"
    assert not (world.flight / "cola_pytest" / "pausa.json").exists()

    world = _new(tmp_path, "q11j")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    _git(world.motor, "merge", "--ff-only", data["commit"])
    data["head_m"] = ""
    cola._atomic_write(
        next(p for p in cola._entry_paths(world.flight) if "440a" in p.name), data
    )
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada_sin_recibo"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    assert "no apuntado" in world.entrada("WOT-2026-440a")["detalle"]

    world = _new(tmp_path, "q11h")
    world.apunta("WOT-2026-440a")
    data = seed(world, "WOT-2026-440a")
    _commit(world.motor, "ajeno.txt", "ajeno\n", "ajeno antes del ticket")
    _git(world.motor, "cherry-pick", data["commit"])
    world.corre()
    detail = world.entrada("WOT-2026-440a")["detalle"]
    assert _state(world, "WOT-2026-440a") == "integrada_sin_recibo"
    assert "ajeno antes del ticket" in detail
    assert "WOT-2026-440a: change" in detail
    assert not [c for c in world.llamadas if c["tipo"] in {"guion", "puerta"}]


def test_440g_q12_order_and_advance(mundo: Mundo) -> None:
    """Before: four solo entries have 55, 11, 11, 11 minutes.
    During: run the queue. After: all four run and tie-breaking is by sequence.
    """
    for index, minutes in enumerate((55, 11, 11, 11), start=1):
        mundo.apunta(
            f"WOT-2026-40{index}a", solo=True, minutos=minutes, pasos="nuevas=verde"
        )
    mundo.corre()
    order = [
        Path(call["argv"][1]).stem for call in mundo.llamadas if call["tipo"] == "guion"
    ]
    assert order == [
        "WOT-2026-402a",
        "WOT-2026-403a",
        "WOT-2026-401a",
        "WOT-2026-404a",
    ]


def test_440g_q13_suite_relevo_hour_and_pause(tmp_path: Path) -> None:
    """Before: exercise all five suite, relevo, deadline and pause paths.
    During: vary holder level, marker removal and the injected clock.
    After: only blocking holders sleep, deadlines select the short entry, and pause
    preserves the second entry until an explicit resume.
    """
    world = _new(tmp_path, "q13a")
    paths = cola._runner_paths(world.motor)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "level": "all",
                "started_at": world.ahora().isoformat(),
                "worktree": str(world.motor),
                "cwd": str(world.motor),
            }
        ),
        encoding="utf-8",
    )
    world.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde")
    slept = []
    world.al_dormir = lambda seconds: (
        slept.append(seconds),
        paths.cross_worktree_lock.unlink(missing_ok=True),
    )
    world.corre()
    assert slept and _state(world, "WOT-2026-440g") == "verde_sin_puerta"

    world = _new(tmp_path, "q13b")
    paths = cola._runner_paths(world.motor)
    paths.cross_worktree_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.cross_worktree_lock.write_text(
        json.dumps({"pid": os.getpid(), "level": "unit"}), encoding="utf-8"
    )
    world.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde")

    def no_sleep(_seconds: float) -> None:
        raise AssertionError("no deberia dormir")

    world.al_dormir = no_sleep
    world.corre()
    assert world.reloj == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert _state(world, "WOT-2026-440g") == "verde_sin_puerta"

    world = _new(tmp_path, "q13c")
    paths = cola._runner_paths(world.motor)
    paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
    paths.relevo_lock.write_text(
        json.dumps({"pid": os.getpid(), "phase": "handoff"}), encoding="utf-8"
    )
    world.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde")
    world.al_dormir = lambda seconds: paths.relevo_lock.unlink(missing_ok=True)
    world.corre()
    assert _state(world, "WOT-2026-440g") == "verde_sin_puerta"

    world = _new(tmp_path, "q13d")
    world.apunta("WOT-2026-440a", minutos=55, solo=True, pasos="nuevas=verde")
    world.apunta("WOT-2026-440b", minutos=11, solo=True, pasos="nuevas=verde")
    world.corre("2030-01-01T00:30:00+00:00")
    assert _state(world, "WOT-2026-440a") == "apuntada"
    assert _state(world, "WOT-2026-440b") == "verde_sin_puerta"

    world = _new(tmp_path, "q13e")
    world.apunta("WOT-2026-440a", pasos="nuevas=verde,m1=rojo")
    world.apunta("WOT-2026-440b", pasos="nuevas=verde,m1=rojo")
    world.codigos["m1"] = [1]

    def pause_from_script(w: Mundo, _entry: dict[str, Any]) -> int:
        for name in ("nuevas", "m1"):
            w.paso_actual = name
            assert (
                cola.main(
                    [
                        "paso",
                        "--flight-dir",
                        str(w.flight),
                        "--entrada",
                        w.entrada("WOT-2026-440a")["id"],
                        "--nombre",
                        name,
                        "--",
                        "tests/unit/test_x.py",
                    ],
                    w.entorno(),
                )
                == 0
            )
        assert (
            cola.main(
                ["pausar", "--flight-dir", str(w.flight), "--motivo", "ensayo"],
                w.entorno(),
            )
            == 0
        )
        return 0

    world.guiones["WOT-2026-440a"] = pause_from_script
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada"
    assert _state(world, "WOT-2026-440b") == "apuntada"
    assert (
        cola.main(["reanudar", "--flight-dir", str(world.flight)], world.entorno()) == 0
    )
    assert world.corre() == 0
    assert _state(world, "WOT-2026-440b") == "integrada"


def test_440g_q14_forbidden_objectives(mundo: Mundo) -> None:
    """Before: move one entry into en_tanda. During: submit five invalid forms.
    After: each returns rc2 and no runner call occurs.
    """
    mundo.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde")
    entry = mundo.entrada("WOT-2026-440g")
    cola._transition(
        mundo.flight, entry["id"], {"apuntada"}, "en_tanda", "", mundo.ahora()
    )
    forms = [[], ["--level", "all"], ["--force-parallel"], ["tests/unit"], ["-x"]]
    for form in forms:
        assert (
            cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(mundo.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    "nuevas",
                    "--",
                    *form,
                ],
                mundo.entorno(),
            )
            == 2
        )
    assert (
        cola.main(
            [
                "paso",
                "--flight-dir",
                str(mundo.flight),
                "--entrada",
                entry["id"],
                "--nombre",
                "nuevas",
                "--level",
                "all",
                "--",
                "tests/unit/test_x.py",
            ],
            mundo.entorno(),
        )
        == 2
    )
    assert not [c for c in mundo.llamadas if c["tipo"] == "corredor"]


def test_440g_q15_lost_minutes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: write exact q15 events. During: compute loss to 11:20.
    After: return 17.0 waiting and 35.0 empty minutes.
    """
    queue = tmp_path / "flight" / "cola_pytest"
    queue.mkdir(parents=True)
    rows = [
        ("10:00", "A", "apuntada"),
        ("10:12", "A", "en_tanda"),
        ("10:20", "A", "en_puerta"),
        ("10:30", "A", "integrada"),
        ("10:45", "B", "apuntada"),
        ("10:50", "B", "en_tanda"),
        ("11:00", "B", "verde_sin_puerta"),
    ]
    (queue / "eventos.jsonl").write_text(
        "".join(
            json.dumps({"ts": f"2030-01-01T{h}:00+00:00", "entrada": e, "estado": s})
            + "\n"
            for h, e, s in rows
        ),
        encoding="utf-8",
    )
    world = _new(tmp_path, "q15-world")
    world.flight = queue.parent
    world.reloj = datetime(2030, 1, 1, 11, 20, tzinfo=timezone.utc)
    assert (
        cola.main(
            ["estado", "--flight-dir", str(queue.parent), "--json"], world.entorno()
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["minutos_sin_correr_con_algo_apuntado"] == 17.0
    assert result["minutos_sin_correr_sin_nada_apuntado"] == 35.0


def test_440g_q16_unreadable_entry_does_not_block(
    mundo: Mundo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: create a cut JSON plus healthy B. During: run queue and inspect bytes.
    After: A remains unreadable and B integrates.
    """
    mundo.apunta("WOT-2026-440b", pasos="nuevas=verde,m1=rojo")
    mundo.codigos["m1"] = [1]
    bad = mundo.flight / "cola_pytest" / "0000-WOT-2026-440a.json"
    bad.write_bytes(b'{"estado":"apuntada"')
    raw = bad.read_bytes()
    mundo.corre()
    assert bad.read_bytes() == raw
    assert _state(mundo, "WOT-2026-440b") == "integrada"
    capsys.readouterr()
    cola.main(["estado", "--flight-dir", str(mundo.flight), "--json"], mundo.entorno())
    assert json.loads(capsys.readouterr().out)["ilegibles"] == [bad.name]
    assert len([c for c in mundo.llamadas if c["tipo"] == "puerta"]) == 1


def test_440g_q17_mutated_tree_stops_same_tree(mundo: Mundo) -> None:
    """Before: a script mutates a tracked file after steps. During: run it.
    After: no_verificable names the file and no gate runs.
    """
    mundo.apunta("WOT-2026-440a", solo=True, pasos="nuevas=verde,m1=rojo")
    tree, _ = mundo.arbol("WOT-2026-440a")
    mundo.apunta(
        "WOT-2026-440b",
        solo=True,
        arbol=tree,
        commit=mundo.entrada("WOT-2026-440a")["commit"],
        minutos=20,
        pasos="nuevas=verde",
    )

    def mutate(w: Mundo, entry: dict[str, Any]) -> int:
        for name in ("nuevas", "m1"):
            w.paso_actual = name
            assert (
                cola.main(
                    [
                        "paso",
                        "--flight-dir",
                        str(w.flight),
                        "--entrada",
                        entry["id"],
                        "--nombre",
                        name,
                        "--",
                        "tests/unit/test_x.py",
                    ],
                    w.entorno(),
                )
                == 0
            )
        target = tree / "src/WOT-2026-440a.py"
        target.write_text("mutated\n", encoding="utf-8")
        return 0

    mundo.codigos["m1"] = [1]
    mundo.guiones["WOT-2026-440a"] = mutate
    mundo.corre()
    assert _state(mundo, "WOT-2026-440a") == "no_verificable"
    assert _state(mundo, "WOT-2026-440b") == "no_verificable"
    assert len([c for c in mundo.llamadas if c["tipo"] == "guion"]) == 1
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]
    assert "src/WOT-2026-440a.py" in mundo.entrada("WOT-2026-440a")["detalle"]
    assert (tree / "src/WOT-2026-440a.py").read_text(encoding="utf-8") == "mutated\n"


def test_440g_q19_withdrawal_timing(mundo: Mundo) -> None:
    """Before: withdraw at each of the three contract timing points.
    During: use the real paso and retirar commands with a fake runner and door.
    After: the first two retire without a door, while door withdrawal is rejected.
    """
    mundo.apunta("WOT-2026-440a")

    def between_steps(w: Mundo, entry: dict[str, Any]) -> int:
        for name in ("nuevas", "m1"):
            w.paso_actual = name
            rc = cola.main(
                [
                    "paso",
                    "--flight-dir",
                    str(w.flight),
                    "--entrada",
                    entry["id"],
                    "--nombre",
                    name,
                    "--",
                    "tests/unit/test_x.py",
                ],
                w.entorno(),
            )
            if name == "nuevas":
                assert (
                    cola.main(
                        [
                            "retirar",
                            "--flight-dir",
                            str(w.flight),
                            "--entrada",
                            entry["id"],
                        ],
                        w.entorno(),
                    )
                    == 0
                )
            else:
                assert rc == 2
        return 0

    mundo.codigos["m1"] = [1]
    mundo.guiones["WOT-2026-440a"] = between_steps
    mundo.corre()
    assert _state(mundo, "WOT-2026-440a") == "retirada"
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]

    mundo = _new(mundo.root.parent, "q19b")
    mundo.apunta("WOT-2026-440a")

    def after_steps(w: Mundo, entry: dict[str, Any]) -> int:
        for name in ("nuevas", "m1"):
            w.paso_actual = name
            assert (
                cola.main(
                    [
                        "paso",
                        "--flight-dir",
                        str(w.flight),
                        "--entrada",
                        entry["id"],
                        "--nombre",
                        name,
                        "--",
                        "tests/unit/test_x.py",
                    ],
                    w.entorno(),
                )
                == 0
            )
        assert (
            cola.main(
                ["retirar", "--flight-dir", str(w.flight), "--entrada", entry["id"]],
                w.entorno(),
            )
            == 0
        )
        return 0

    mundo.codigos["m1"] = [1]
    mundo.guiones["WOT-2026-440a"] = after_steps
    mundo.corre()
    assert _state(mundo, "WOT-2026-440a") == "retirada"
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]

    mundo = _new(mundo.root.parent, "q19c")
    mundo.apunta("WOT-2026-440a")
    mundo.codigos["m1"] = [1]
    door_rc: list[int] = []

    def door_withdraw(
        w: Mundo, argv: list[str], _env: dict[str, str], out: Path
    ) -> int:
        entry = w.entrada("WOT-2026-440a")
        door_rc.append(
            cola.main(
                ["retirar", "--flight-dir", str(w.flight), "--entrada", entry["id"]],
                w.entorno(),
            )
        )
        return w._door_default(argv, out)

    mundo.puertas = [door_withdraw]
    mundo.corre()
    assert door_rc == [2]
    assert _state(mundo, "WOT-2026-440a") == "integrada"


def test_440g_q20_solo_tanda(mundo: Mundo) -> None:
    """Before: point green solo tanda. During: run it. After: M is untouched and no gate runs."""
    head = _git(mundo.motor, "rev-parse", "HEAD")
    mundo.apunta("WOT-2026-440g", solo=True, pasos="nuevas=verde,m1=verde")
    mundo.corre()
    assert _state(mundo, "WOT-2026-440g") == "verde_sin_puerta"
    assert _git(mundo.motor, "rev-parse", "HEAD") == head
    assert not [c for c in mundo.llamadas if c["tipo"] == "puerta"]


@pytest.mark.parametrize("mode", ["ff", "cherry-pick"])
@pytest.mark.parametrize(
    "text",
    [
        "NO VERIFICABLE recibo no escrito (x); el HEAD ya avanzo",
        "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y",
    ],
)
def test_440g_q21_reconcile_applied_without_receipt(
    mode: str, text: str, tmp_path: Path
) -> None:
    """Before: fake gate applies A then returns rc2 without receipt. During: run both modes/texts.
    After: A is integrated_sin_recibo and B remains pointed.
    """
    world = _new(tmp_path, f"q21-{mode}-{text[:2]}")
    world.apunta("WOT-2026-440a", modo=mode)
    world.apunta("WOT-2026-440b", modo=mode)
    world.codigos["m1"] = [1]

    def gate(w: Mundo, argv: list[str], env: dict[str, str], out: Path) -> int:
        candidate = argv[argv.index("--candidate") + 1]
        if mode == "cherry-pick":
            mb = _git(w.motor, "merge-base", "HEAD", candidate)
            _git(w.motor, "cherry-pick", f"{mb}..{candidate}")
        else:
            _git(w.motor, "merge", "--ff-only", candidate)
        out.write_text(text + "\n", encoding="utf-8")
        return 2

    world.puertas = [gate]
    world.corre()
    assert _state(world, "WOT-2026-440a") == "integrada_sin_recibo"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    assert _state(world, "WOT-2026-440b") == "apuntada"


def test_440g_q21_conflict_and_partial(tmp_path: Path) -> None:
    """Before: gate returns conflict and partial-history failures. During: reconcile.
    After: both outcomes are no_verificable and pause.
    """
    world = _new(tmp_path, "q21conflict")
    world.apunta("WOT-2026-440a", modo="cherry-pick")
    world.codigos["m1"] = [1]
    _commit(
        world.motor,
        "src/WOT-2026-440a.py",
        "motor version\n",
        "motor conflict",
    )

    def conflict(w: Mundo, argv: list[str], env: dict[str, str], out: Path) -> int:
        candidate = argv[argv.index("--candidate") + 1]
        merge_base = _git(w.motor, "merge-base", "HEAD", candidate)
        subprocess.run(
            ["git", "cherry-pick", f"{merge_base}..{candidate}"],
            cwd=w.motor,
            check=False,
            capture_output=True,
            text=True,
        )
        out.write_text("FAIL conflict\n", encoding="utf-8")
        return 1

    world.puertas = [conflict]
    world.corre()
    assert _state(world, "WOT-2026-440a") == "no_verificable"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    assert (
        len(
            [
                c
                for c in world.llamadas
                if c["tipo"] == "puerta"
                and c["argv"][c["argv"].index("--ticket") + 1] == "WOT-2026-440a"
            ]
        )
        == 1
    )

    world = _new(tmp_path, "q21partial")
    world.apunta("WOT-2026-440a", modo="cherry-pick")
    world.codigos["m1"] = [1]
    tree, _first = world.arbol("WOT-2026-440a")
    second = _commit(tree, "src/second.py", "second\n", "second window commit")
    _commit(
        world.motor,
        "src/WOT-2026-440a.py",
        "VALUE = 1\n",
        "previo equivalente al primer commit",
    )
    path = next(p for p in cola._entry_paths(world.flight) if "440a" in p.name)
    data = cola._entry(path)
    data["commit"] = second
    cola._atomic_write(path, data)

    def partial(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        out.write_text("FAIL partial history\n", encoding="utf-8")
        return 1

    world.puertas = [partial]
    world.corre()
    assert _state(world, "WOT-2026-440a") == "no_verificable"
    assert (world.flight / "cola_pytest" / "pausa.json").exists()
    assert len([c for c in world.llamadas if c["tipo"] == "puerta"]) == 1

    world = _new(tmp_path, "q21-foreign-red")
    world.apunta("WOT-2026-440a")
    world.apunta("WOT-2026-440b")
    world.codigos["m1"] = [1]

    def foreign_red(w: Mundo, _argv: list[str], _env: dict[str, str], out: Path) -> int:
        _commit(w.motor, "ajeno.txt", "ajeno\n", "foreign change")
        out.write_text("FAIL x\n", encoding="utf-8")
        return 1

    world.puertas = [foreign_red]
    world.corre()
    assert _state(world, "WOT-2026-440a") == "roja_puerta"
    assert not (world.flight / "cola_pytest" / "pausa.json").exists()
    assert _state(world, "WOT-2026-440b") == "integrada"
    assert (
        len(
            [
                c
                for c in world.llamadas
                if c["tipo"] == "puerta"
                and c["argv"][c["argv"].index("--ticket") + 1] == "WOT-2026-440a"
            ]
        )
        == 1
    )


def test_440g_q23_relevo_and_mutex(tmp_path: Path) -> None:
    """Before: exercise real relevo markers, an exhausted handoff and mutex text.
    During: remove relevo only on the third injected sleep and retry doors.
    After: two waits lead to a third green call, an endless wait reaches sin_turno,
    and mutex text follows the same sleep path.
    """
    world = _new(tmp_path, "q23-relevo")
    world.apunta("WOT-2026-440g")
    world.codigos["m1"] = [1]
    paths = cola._runner_paths(world.motor)
    count = {"n": 0, "sleep": 0}
    lock_seen: list[bool] = []

    def relevo_gate(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        lock_seen.append(paths.relevo_lock.exists())
        count["n"] += 1
        if count["n"] < 3:
            paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
            paths.relevo_lock.write_text(
                json.dumps({"pid": os.getpid(), "phase": "x"}), encoding="utf-8"
            )
            out.write_text(
                "NO VERIFICABLE turno de pytest no concedido: relevo de coordinadora en curso (pid=1 fase=x\n",
                encoding="utf-8",
            )
            return 2
        return w._door_default(argv, out)

    def sleep_relevo(seconds: float) -> None:
        count["sleep"] += 1
        world.reloj += timedelta(seconds=seconds)
        if count["sleep"] % 3 == 0:
            paths.relevo_lock.unlink(missing_ok=True)

    world.al_dormir = sleep_relevo
    world.puertas = [relevo_gate, relevo_gate, relevo_gate]
    world.corre()
    assert _state(world, "WOT-2026-440g") == "integrada"
    assert count["n"] == 3 and not any(lock_seen)

    world = _new(tmp_path, "q23-timeout")
    world.apunta("WOT-2026-440g", plazo=1)
    world.codigos["m1"] = [1]
    paths = cola._runner_paths(world.motor)
    calls = {"n": 0}

    def never_relevo(
        w: Mundo, _argv: list[str], _env: dict[str, str], out: Path
    ) -> int:
        calls["n"] += 1
        paths.relevo_lock.parent.mkdir(parents=True, exist_ok=True)
        paths.relevo_lock.write_text(
            json.dumps({"pid": os.getpid(), "phase": "x"}), encoding="utf-8"
        )
        out.write_text(
            "NO VERIFICABLE turno de pytest no concedido: relevo de coordinadora en curso (pid=1 fase=x\n",
            encoding="utf-8",
        )
        return 2

    world.puertas = [never_relevo]
    world.corre()
    assert calls["n"] == 1
    assert _state(world, "WOT-2026-440g") == "sin_turno"
    assert world.reloj >= datetime(2030, 1, 1, 0, 1, tzinfo=timezone.utc)

    world = _new(tmp_path, "q23-mutex")
    world.apunta("WOT-2026-440g")
    world.codigos["m1"] = [1]
    count = {"n": 0}

    def mutex_gate(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        count["n"] += 1
        if count["n"] < 3:
            out.write_text(
                "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado\n",
                encoding="utf-8",
            )
            return 2
        return w._door_default(argv, out)

    world.puertas = [mutex_gate, mutex_gate, mutex_gate]
    world.corre()
    assert count["n"] == 3
    assert _state(world, "WOT-2026-440g") == "integrada"

    world = _new(tmp_path, "q23-mutex-timeout")
    world.apunta("WOT-2026-440g", plazo=1)
    world.codigos["m1"] = [1]
    count = {"n": 0}

    def always_mutex(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        count["n"] += 1
        out.write_text(
            "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado\n",
            encoding="utf-8",
        )
        return 2

    sleeps: list[float] = []
    world.al_dormir = lambda seconds: sleeps.append(seconds)
    world.puertas = [always_mutex] * 10
    world.corre()
    assert _state(world, "WOT-2026-440g") == "sin_turno"
    assert _state(world, "WOT-2026-440g") not in cola.LIVE_STATES
    assert sleeps and all(seconds > 0 for seconds in sleeps)

    world = _new(tmp_path, "q23-mutex-past")
    world.apunta("WOT-2026-440g", plazo=1)
    world.codigos["m1"] = [1]
    count = {"n": 0}

    def past_mutex(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        count["n"] += 1
        w.reloj += timedelta(minutes=2)
        out.write_text(
            "NO VERIFICABLE turno de pytest no concedido: mutex de coordinacion ocupado\n",
            encoding="utf-8",
        )
        return 2

    sleeps = []
    world.al_dormir = lambda seconds: sleeps.append(seconds)
    world.puertas = [past_mutex]
    world.corre()
    assert _state(world, "WOT-2026-440g") == "sin_turno"
    assert count["n"] == 1
    assert sleeps == []


def test_440g_pass_is_revoked_when_the_gate_returns(mundo: Mundo) -> None:
    """Before: A and B share one held queue lock.
    During: A checks its pass inside the gate and B checks it after the gate returns.
    After: the pass is accepted only inside A's door call and revoked for B.
    """
    mundo.apunta("WOT-2026-440g")
    mundo.apunta("WOT-2026-440a")
    mundo.codigos["m1"] = [1]
    seen: list[tuple[str | None, str | None]] = []
    token_after: list[str] = []

    def gate(w: Mundo, argv: list[str], env: dict[str, str], out: Path) -> int:
        token = env.get(cola.PASE_ENV)
        token_after.append(token or "")
        seen.append(
            (
                token,
                cola.rechazo_de_cola(
                    w.motor,
                    "WOT-2026-440g",
                    w.entrada("WOT-2026-440g")["commit"],
                    token,
                ),
            )
        )
        return w._door_default(argv, out)

    def second_script(w: Mundo, entry: dict[str, Any]) -> int:
        for name in ("nuevas", "m1"):
            w.paso_actual = name
            assert (
                cola.main(
                    [
                        "paso",
                        "--flight-dir",
                        str(w.flight),
                        "--entrada",
                        entry["id"],
                        "--nombre",
                        name,
                        "--",
                        "tests/unit/test_x.py",
                    ],
                    w.entorno(),
                )
                == 0
            )
            if name == "nuevas":
                seen.append(
                    (
                        token_after[0],
                        cola.rechazo_de_cola(
                            w.motor,
                            "WOT-2026-440g",
                            mundo.entrada("WOT-2026-440g")["commit"],
                            token_after[0],
                        ),
                    )
                )
        return 0

    mundo.guiones["WOT-2026-440a"] = second_script
    mundo.puertas = [gate]
    mundo.corre()
    assert seen and seen[0][0] and seen[0][1] is None
    assert seen[-1][1] is not None
    assert _state(mundo, "WOT-2026-440g") == "integrada"
    assert _state(mundo, "WOT-2026-440a") == "integrada"


def test_440g_real_processes_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: toy runner and gate are real subprocesses outside the queue process.
    During: an external bash script calls both pasos through the injected variables.
    After: the runner sees no queue or project variables, while the gate sees only its pass.
    """
    world = _new(tmp_path, "real")
    world.apunta("WOT-2026-440g")
    script = world.root / "guion_real.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "for name, target in [('nuevas', 'tests/unit/test_x.py'), ('m1', 'tests/unit/test_rojo.py')]:\n"
        "    result = subprocess.run([os.environ['COLA_PYTEST_PYTHON'], '-B',\n"
        "        os.environ['COLA_PYTEST_PROGRAMA'], 'paso',\n"
        "        '--entrada', os.environ['COLA_PYTEST_ENTRADA'], '--nombre', name,\n"
        "        '--', target], check=False)\n"
        "    if result.returncode != 0:\n"
        "        raise SystemExit(result.returncode)\n",
        encoding="utf-8",
    )
    entry_path = cola._entry_paths(world.flight)[0]
    entry = cola._entry(entry_path)
    entry["guion"] = str(script)
    entry["guion_sha256"] = cola._sha256(script)
    cola._atomic_write(entry_path, entry)
    monkeypatch.setenv("AGENT_PROJECT_ROOT", str(world.root))
    rc = cola.main(
        [
            "correr",
            "--flight-dir",
            str(world.flight),
            "--project-root",
            str(world.destino),
            "--motor-root",
            str(world.motor),
            "--hasta",
            "2035-01-01T23:00:00+00:00",
            "--bash",
            sys.executable,
        ],
        cola.Entorno(),
    )
    assert rc == 0
    assert _state(world, "WOT-2026-440g") == "integrada"
    records = [
        json.loads(line)
        for line in (world.root / "llamadas.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    runners = [record for record in records if record["quien"] == "corredor"]
    gates = [record for record in records if record["quien"] == "puerta"]
    assert len(runners) == 2
    assert all(
        record["cola"] is False and record["agent"] is False for record in runners
    )
    assert len(gates) == 1
    assert gates[0]["cola"] is True and gates[0]["agent"] is False


def test_440g_status_says_if_the_queue_is_alive(
    mundo: Mundo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: exercise a real holder, a released stale file and a canonical lock.
    During: read estado JSON after each ownership transition.
    After: corredor_vivo reflects only a held cola_pytest.lock.
    """
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "from scripts.flight.cola_pytest import CerrojoCola\n"
        "with CerrojoCola(Path(sys.argv[1])):\n"
        "    print('LISTO', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(mundo.motor),
            str(Path(__file__).resolve().parents[2]),
        ],
        cwd=mundo.motor,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "LISTO"
        rc = cola.main(
            [
                "estado",
                "--flight-dir",
                str(mundo.flight),
                "--motor-root",
                str(mundo.motor),
                "--json",
            ],
            mundo.entorno(),
        )
        assert rc == 0
        live = json.loads(capsys.readouterr().out)
        assert live["corredor_vivo"] is True
    finally:
        assert process.stdin is not None
        process.stdin.close()
        process.wait(timeout=10)
    cola.main(
        [
            "estado",
            "--flight-dir",
            str(mundo.flight),
            "--motor-root",
            str(mundo.motor),
            "--json",
        ],
        mundo.entorno(),
    )
    released = json.loads(capsys.readouterr().out)
    assert released["corredor_vivo"] is False
    canonical = cola._runner_paths(mundo.motor).cross_worktree_lock.parent / (
        "pytest-canonical.lock"
    )
    canonical.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    cola.main(
        [
            "estado",
            "--flight-dir",
            str(mundo.flight),
            "--motor-root",
            str(mundo.motor),
            "--json",
        ],
        mundo.entorno(),
    )
    canonical_only = json.loads(capsys.readouterr().out)
    assert canonical_only["corredor_vivo"] is False


def test_440g_missing_script_does_not_stop_the_queue(mundo: Mundo) -> None:
    """Before: A and B are pointed and A's script is removed after pointing.
    During: run the queue with a green fake runner.
    After: A is no_verificable and B integrates normally.
    """
    mundo.apunta("WOT-2026-440a")
    mundo.apunta("WOT-2026-440b")
    mundo.codigos["m1"] = [1]
    script = Path(mundo.entrada("WOT-2026-440a")["guion"])
    script.unlink()
    mundo.corre()
    assert _state(mundo, "WOT-2026-440a") == "no_verificable"
    assert _state(mundo, "WOT-2026-440b") == "integrada"
