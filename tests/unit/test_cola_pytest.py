"""Complete queue contract cases for WOT-2026-440g.

Before: each case creates temporary Git repositories only.
During: fake scripts and gates exercise the queue without running pytest.
After: each case checks state, calls and boundary behavior.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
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


@pytest.fixture(autouse=True)
def _440h_short_tempdir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before: pytest may redirect TEMP to a long sandbox path.
    During: use the real short temporary directory for resultant checkouts and children.
    After: pytest restores tempfile.tempdir and TEMP, TMP and TMPDIR automatically.
    """
    from tests.conftest import REAL_SYSTEM_TEMP

    real_temp = str(REAL_SYSTEM_TEMP)
    monkeypatch.setattr(tempfile, "tempdir", real_temp)
    monkeypatch.setenv("TEMP", real_temp)
    monkeypatch.setenv("TMP", real_temp)
    monkeypatch.setenv("TMPDIR", real_temp)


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
        if changes.get("tras"):
            args.extend(["--tras", changes.pop("tras")])
        if "sin_rojo" in changes:
            args.extend(["--sin-rojo", changes.pop("sin_rojo")])
        if "primera" in changes:
            args.extend(["--primera", changes.pop("primera")])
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

    def conflict(w: Mundo, argv: list[str], env: dict[str, str], out: Path) -> int:
        _commit(
            w.motor,
            "src/WOT-2026-440a.py",
            "motor version\n",
            "motor conflict",
        )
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
    path = next(p for p in cola._entry_paths(world.flight) if "440a" in p.name)
    data = cola._entry(path)
    data["commit"] = second
    cola._atomic_write(path, data)

    def partial(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        _commit(
            w.motor,
            "src/WOT-2026-440a.py",
            "VALUE = 1\n",
            "previo equivalente al primer commit",
        )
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


def _440h_lines(changes: dict[int, str] | None = None) -> str:
    """Before: changes maps line numbers to ASCII values. During: build 20 lines.
    After: return a newline-terminated file for the toy Git repository.
    """
    values = changes or {}
    return "".join(
        f"{values.get(number, f'line {number}')}\n" for number in range(1, 21)
    )


def _440h_world(tmp_path: Path, name: str = "world") -> Mundo:
    """Before: tmp_path is isolated. During: add the 440h files to M.
    After: return a Mundo whose base contains a.txt and b.txt.
    """
    world = _new(tmp_path, name)
    _commit(world.motor, "a.txt", _440h_lines(), "440h a")
    _commit(world.motor, "b.txt", _440h_lines(), "440h b")
    world.base = _git(world.motor, "rev-parse", "HEAD")
    return world


def _440h_delivery(world: Mundo, ticket: str, relative: str, content: str) -> None:
    """Before: world has a base and a new ticket. During: create one delivery commit.
    After: store the hand-made worktree and pointed SHA in world.arboles.
    """
    tree = world.root / f"manual_{ticket}"
    _git(world.motor, "worktree", "add", "-q", "-b", ticket, str(tree), world.base)
    sha = _commit(tree, relative, content, f"{ticket}: 440h delivery")
    world.arboles[ticket] = (tree, sha)


def _440h_delivery_many(
    world: Mundo, ticket: str, files: list[tuple[str, str]]
) -> None:
    """Before: files describe ordered delivery commits. During: commit them by hand.
    After: store the worktree and final delivery SHA for queue or prever.
    """
    tree = world.root / f"manual_{ticket}"
    _git(world.motor, "worktree", "add", "-q", "-b", ticket, str(tree), world.base)
    sha = world.base
    for relative, content in files:
        sha = _commit(tree, relative, content, f"{ticket}: 440h delivery {relative}")
    world.arboles[ticket] = (tree, sha)


def test_440h_h01_same_file_is_red_before_the_batch(tmp_path: Path) -> None:
    """Before: M changes a.txt after the delivery is pointed. During: run the queue.
    After: the entry is red before any fake batch call.
    """
    world = _440h_world(tmp_path, "h01")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "440h motor")
    world.codigos["m1"] = [1]
    world.corre()
    entry = world.entrada("WOT-2026-440h")
    assert entry["estado"] == "roja_puerta", (
        f"h-01 estado: {entry['estado']} {entry['detalle']}"
    )
    assert entry["detalle"].startswith("antes de la tanda: FAIL"), (
        f"h-01 detalle: {entry['detalle']}"
    )
    assert "a.txt" in entry["detalle"], f"h-01 fichero: {entry['detalle']}"
    assert world.llamadas == [], f"h-01 llamadas: {world.llamadas}"


@pytest.mark.parametrize(
    "variant",
    ["vacio", "mezcla", "conflicto", "ya_vacio", "largo", "fichero"],
    ids=["vacio", "mezcla", "conflicto", "ya_vacio", "largo", "fichero"],
)
def test_440h_h16_only_a_proven_clash_is_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variant: str,
) -> None:
    """Before: one real or controlled preview has a candidate and M. During: call prever.
    After: stdout has one verdict and rc separates proven conflicts from uncertainty.
    """
    world = _440h_world(tmp_path, f"h16-{variant}")
    if variant in {"vacio", "mezcla", "conflicto"}:
        _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
        commit = world.arboles["WOT-2026-440h"][1]
        suffix = {
            "vacio": "",
            "mezcla": "Auto-merging a.txt",
            "conflicto": "CONFLICT (content): Merge conflict in a.txt",
        }[variant]
        monkeypatch.setattr(
            it,
            "_resultant_tree_checkout",
            lambda *args: (
                None,
                [
                    "FAIL conflicto al previsualizar el cherry-pick en el checkout temporal: "
                    + suffix
                ],
            ),
        )
    elif variant == "ya_vacio":
        _440h_delivery_many(
            world,
            "WOT-2026-440h",
            [
                ("a.txt", _440h_lines({2: "same"})),
                ("n.txt", "delivery\n"),
            ],
        )
        commit = world.arboles["WOT-2026-440h"][1]
        world.apunta("WOT-2026-440h")
        _commit(world.motor, "a.txt", _440h_lines({2: "same"}), "440h already applied")
    elif variant == "largo":
        names = [f"long{number:02d}_{'x' * 50}.txt" for number in range(1, 7)]
        for name in [*names, "zz.txt"]:
            _commit(world.motor, name, _440h_lines(), f"440h base {name}")
        world.base = _git(world.motor, "rev-parse", "HEAD")
        files = [(name, _440h_lines({15: "delivery"})) for name in names]
        files.append(("zz.txt", _440h_lines({2: "delivery"})))
        _440h_delivery_many(world, "WOT-2026-440h", files)
        commit = world.arboles["WOT-2026-440h"][1]
        world.apunta("WOT-2026-440h")
        for name in names:
            _commit(world.motor, name, _440h_lines({2: "motor"}), f"440h motor {name}")
        _commit(world.motor, "zz.txt", _440h_lines({2: "motor"}), "440h motor zz")
    else:
        _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
        commit = world.arboles["WOT-2026-440h"][1]
        world.apunta("WOT-2026-440h")
        monkeypatch.setattr(it, "_compare_blobs", lambda *args: (["a.txt"], {}))

    if variant in {"vacio", "mezcla", "conflicto"}:
        world.apunta("WOT-2026-440h")
    capsys.readouterr()
    rc = cola.main(
        [
            "prever",
            "--motor-root",
            str(world.motor),
            "--commit",
            commit,
            "--modo",
            "cherry-pick",
        ],
        world.entorno(),
    )
    output = capsys.readouterr().out
    expected_rc = {
        "vacio": 2,
        "mezcla": 2,
        "conflicto": 1,
        "ya_vacio": 1,
        "largo": 1,
        "fichero": 2,
    }[variant]
    assert rc == expected_rc, f"h-16 rc: {rc}"
    assert len(output.splitlines()) == 1, f"h-16 stdout: {output}"
    expected_prefix = (
        "FAIL" if variant in {"conflicto", "ya_vacio", "largo"} else "NO VERIFICABLE"
    )
    assert output.startswith(expected_prefix), f"h-16 stdout: {output}"
    if variant == "largo":
        assert "zz.txt" in output, f"h-16 fichero: {output}"
    if variant in {"vacio", "mezcla"}:
        assert "sin conflicto probado" in output, f"h-16 causa: {output}"
    elif variant == "fichero":
        assert "no se pudieron confirmar los ficheros" in output, (
            f"h-16 causa: {output}"
        )


def test_440h_h02_conflict_is_red_before_the_batch(tmp_path: Path) -> None:
    """Before: M and delivery edit the same line after pointing. During: run the queue.
    After: the entry is a proven red conflict before any batch call.
    """
    world = _440h_world(tmp_path, "h02")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({2: "delivery"}))
    world.apunta("WOT-2026-440h")
    _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "440h motor")
    world.codigos["m1"] = [1]
    world.corre()
    entry = world.entrada("WOT-2026-440h")
    assert entry["estado"] == "roja_puerta", (
        f"h-02 estado: {entry['estado']} {entry['detalle']}"
    )
    assert "CONFLICT" in entry["detalle"] and "a.txt" in entry["detalle"], (
        f"h-02 detalle: {entry['detalle']}"
    )
    assert world.llamadas == [], f"h-02 llamadas: {world.llamadas}"
    assert "[en conflicto: a.txt]" in entry["detalle"], (
        f"h-02 ficheros: {entry['detalle']}"
    )


def test_440h_h03_stale_views_are_red_before_the_batch(tmp_path: Path) -> None:
    """Before: M gets a canon without views after pointing. During: run the queue.
    After: stale pillar views reject the entry before any batch call.
    """
    world = _440h_world(tmp_path, "h03")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    _commit(
        world.motor,
        ".agent/rules/common/vuelo_pilares.md",
        "roto\n",
        "440h canon",
    )
    world.codigos["m1"] = [1]
    world.corre()
    entry = world.entrada("WOT-2026-440h")
    assert entry["estado"] == "roja_puerta", (
        f"h-03 estado: {entry['estado']} {entry['detalle']}"
    )
    assert "vistas de pilares" in entry["detalle"], f"h-03 detalle: {entry['detalle']}"
    assert world.llamadas == [], f"h-03 llamadas: {world.llamadas}"


def test_440h_h04_no_clash_runs_the_batch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: M changes b.txt while delivery changes a.txt. During: run the queue.
    After: one batch runs and the entry integrates.
    """
    world = _440h_world(tmp_path, "h04")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    _commit(world.motor, "b.txt", _440h_lines({2: "motor"}), "440h motor")
    world.apunta("WOT-2026-440h")
    world.codigos["m1"] = [1]
    capsys.readouterr()
    world.corre()
    output = capsys.readouterr().out
    batches = [call for call in world.llamadas if call["tipo"] == "guion"]
    state = _state(world, "WOT-2026-440h")
    assert len(batches) == 1, f"h-04 tanda: {world.llamadas}"
    assert state == "integrada", f"h-04 estado: {state}"
    assert "NO VERIFICABLE" not in output, f"h-04 medida: {output}"


def test_440h_h05_ff_with_motor_ahead_is_red(tmp_path: Path) -> None:
    """Before: an ff delivery is pointed before M advances. During: run the queue.
    After: the fast-forward entry is red before any batch call.
    """
    world = _440h_world(tmp_path, "h05")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h", modo="ff")
    _commit(world.motor, "b.txt", _440h_lines({2: "motor"}), "440h motor")
    world.codigos["m1"] = [1]
    world.corre()
    state = _state(world, "WOT-2026-440h")
    assert state == "roja_puerta", f"h-05 estado: {state}"
    assert world.llamadas == [], f"h-05 llamadas: {world.llamadas}"


def test_440h_h06_batch_only_entry_is_not_checked(tmp_path: Path) -> None:
    """Before: a solo batch delivery clashes with M. During: run the queue.
    After: the batch runs and no door is called.
    """
    world = _440h_world(tmp_path, "h06")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h", solo=True)
    _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "440h motor")
    world.codigos["m1"] = [1]
    world.corre()
    batches = [call for call in world.llamadas if call["tipo"] == "guion"]
    state = _state(world, "WOT-2026-440h")
    assert len(batches) == 1, f"h-06 tanda: {world.llamadas}"
    assert state == "verde_sin_puerta", f"h-06 estado: {state}"


@pytest.mark.parametrize(
    "variant", ["rc2", "sin_fail", "plazo"], ids=["rc2", "sin_fail", "plazo"]
)
def test_440h_h07_not_measurable_runs_the_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variant: str,
) -> None:
    """Before: prever can be unverifiable, fail oddly or time out.
    During: run each child-process variant. After: warn and consume one batch.
    """
    world = _440h_world(tmp_path, f"h07-{variant}")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    capsys.readouterr()
    world.codigos["m1"] = [1]
    programs = {
        "rc2": "print('NO VERIFICABLE disco'); raise SystemExit(2)",
        "sin_fail": "1/0",
        "plazo": "import time; time.sleep(30)",
    }
    fake = tmp_path / f"prever-{variant}.py"
    fake.write_text(programs[variant], encoding="ascii")
    monkeypatch.setattr(cola, "__file__", str(fake))
    if variant == "plazo":
        monkeypatch.setattr(cola, "PREVER_TIMEOUT_SECONDS", 1)
    world.corre()
    output = capsys.readouterr().out
    batches = [call for call in world.llamadas if call["tipo"] == "guion"]
    warnings = [line for line in output.splitlines() if line.startswith("AVISO WOT-")]
    state = _state(world, "WOT-2026-440h")
    assert len(batches) == 1, f"h-07 tanda: {world.llamadas}"
    assert len(warnings) == 1, f"h-07 aviso: {output}"
    assert state == "integrada", f"h-07 estado: {state}"


@pytest.mark.parametrize(
    "variant", ["choque", "vistas", "sano"], ids=["choque", "vistas", "sano"]
)
def test_440h_h08_leaves_no_temporary_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    """Before: one clash, stale-view and healthy world is prepared.
    During: compare Git worktrees and motor state around the queue.
    After: no temporary tree or motor mutation remains.
    """
    world = _440h_world(tmp_path, f"h08-{variant}")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    if variant == "vistas":
        _commit(
            world.motor,
            ".agent/rules/common/vuelo_pilares.md",
            "roto\n",
            "440h canon",
        )
    elif variant == "choque":
        _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "440h motor")
    else:
        _commit(world.motor, "b.txt", _440h_lines({2: "motor"}), "440h motor")
    before_trees = _git(world.motor, "worktree", "list")
    before_head = _git(world.motor, "rev-parse", "HEAD")
    capsys.readouterr()
    world.corre()
    output = capsys.readouterr().out
    after_trees = _git(world.motor, "worktree", "list")
    after_head = _git(world.motor, "rev-parse", "HEAD")
    clean = _git(world.motor, "status", "--porcelain")
    state = _state(world, "WOT-2026-440h")
    expected = "roja_tanda" if variant == "sano" else "roja_puerta"
    assert after_trees == before_trees, f"h-08 arboles: {after_trees}"
    assert after_head == before_head, f"h-08 HEAD: {after_head}"
    assert clean == "", f"h-08 limpio: {clean}"
    assert state == expected, f"h-08 estado: {state}"
    assert "NO VERIFICABLE" not in output, f"h-08 medida: {output}"


@pytest.mark.parametrize("variant", ["sigue", "pausa"], ids=["sigue", "pausa"])
def test_440h_h09_the_queue_goes_on(tmp_path: Path, variant: str) -> None:
    """Before: a red first entry and a healthy second entry are pointed.
    During: run with or without the blocking-red option. After: queue behavior matches.
    """
    world = _440h_world(tmp_path, "h09")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    _440h_delivery(world, "WOT-2026-440i", "b.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h", bloquea=variant == "pausa")
    world.apunta("WOT-2026-440i")
    _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "440h motor")
    world.codigos["m1"] = [1]
    world.corre()
    pausa = world.flight / "cola_pytest" / "pausa.json"
    first = _state(world, "WOT-2026-440h")
    second = _state(world, "WOT-2026-440i")
    if variant == "sigue":
        assert second == "integrada", f"h-09 segunda: {second}"
        assert first == "roja_puerta", f"h-09 primera: {first}"
        assert not pausa.exists(), f"h-09 pausa: {pausa.exists()}"
    else:
        assert pausa.exists(), f"h-09 pausa: {pausa.exists()}"
        assert first == "roja_puerta", f"h-09 primera: {first}"
        assert second == "apuntada", f"h-09 segunda: {second}"


def test_440h_h13_judges_with_the_code_on_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: the in-process views checker is stale. During: run the queue.
    After: disk code lets the batch pass and the entry integrates.
    """
    world = _440h_world(tmp_path, "h13")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    monkeypatch.setattr(
        it,
        "check_pilares_views",
        lambda *args, **kwargs: (1, ["FAIL vistas viejas en memoria"]),
    )
    world.codigos["m1"] = [1]
    capsys.readouterr()
    world.corre()
    output = capsys.readouterr().out
    batches = [call for call in world.llamadas if call["tipo"] == "guion"]
    state = _state(world, "WOT-2026-440h")
    assert len(batches) == 1, f"h-13 tanda: {world.llamadas}"
    assert state == "integrada", f"h-13 estado: {state}"
    assert "NO VERIFICABLE" not in output, f"h-13 medida: {output}"


@pytest.mark.parametrize("variant", ["rojo", "aviso"], ids=["rojo", "aviso"])
def test_440h_h15_odd_text_does_not_kill_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    """Before: a child emits UTF-8 replacement text. During: run under cp1252.
    After: the runner emits ASCII escapes and remains successful.
    """
    world = _440h_world(tmp_path, f"h15-{variant}")
    if variant == "rojo":
        _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
        _440h_delivery(world, "WOT-2026-440i", "b.txt", _440h_lines({15: "delivery"}))
        world.apunta("WOT-2026-440h")
        world.apunta("WOT-2026-440i")
        first = world.entrada("WOT-2026-440h")
        first_commit = first["commit"]
        fake_body = (
            "import sys\n"
            f"first = {first_commit!r}\n"
            "commit = sys.argv[sys.argv.index('--commit') + 1]\n"
            "if commit == first:\n"
            "    sys.stdout.buffer.write(b'FAIL conflicto \\xef\\xbf\\xbd a.txt\\n')\n"
            "    raise SystemExit(1)\n"
            "raise SystemExit(0)\n"
        )
        fake = tmp_path / "prever-odd-rojo.py"
        fake.write_text(fake_body, encoding="ascii")
        monkeypatch.setattr(cola, "__file__", str(fake))
        world.codigos["m1"] = [1]
        output_buffer = io.BytesIO()
        output_stream = io.TextIOWrapper(output_buffer, encoding="cp1252")
        with contextlib.redirect_stdout(output_stream):
            rc = world.corre()
        output_stream.flush()
        output = output_buffer.getvalue()
        second = world.entrada("WOT-2026-440i")
        first_state = world.entrada("WOT-2026-440h")
        assert second["estado"] == "integrada", f"h-15 segunda: {second}"
        assert first_state["estado"] == "roja_puerta", f"h-15 primera: {first_state}"
        assert "\\ufffd" in first_state["detalle"], (
            f"h-15 detalle: {first_state['detalle']}"
        )
        assert rc == 0, f"h-15 rc: {rc}"
        assert b"\\ufffd" in output, f"h-15 bytes: {output!r}"
    else:
        _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
        world.apunta("WOT-2026-440h")
        fake = tmp_path / "prever-odd-aviso.py"
        fake.write_bytes(
            b"import sys\n"
            b"sys.stdout.buffer.write(b'NO VERIFICABLE \\xef\\xbf\\xbd\\n')\n"
            b"raise SystemExit(2)\n"
        )
        monkeypatch.setattr(cola, "__file__", str(fake))
        world.codigos["m1"] = [1]
        output_buffer = io.BytesIO()
        output_stream = io.TextIOWrapper(output_buffer, encoding="cp1252")
        with contextlib.redirect_stdout(output_stream):
            rc = world.corre()
        output_stream.flush()
        output = output_buffer.getvalue()
        batches = [call for call in world.llamadas if call["tipo"] == "guion"]
        state = _state(world, "WOT-2026-440h")
        assert len(batches) == 1, f"h-15 tanda: {world.llamadas}"
        assert state == "integrada", f"h-15 estado: {state}"
        assert rc == 0, f"h-15 rc: {rc}"
        assert b"\\ufffd" in output, f"h-15 bytes: {output!r}"


def test_440h_h17_withdrawal_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: prever withdraws the entry in a child process. During: run the queue.
    After: withdrawal wins over the stale FAIL result without a batch call.
    """
    world = _440h_world(tmp_path, "h17")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    world.apunta("WOT-2026-440h")
    real_program = Path(cola.__file__).resolve()
    entry = world.entrada("WOT-2026-440h")
    fake = tmp_path / "prever-withdraw.py"
    fake.write_text(
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, {str(real_program)!r}, 'retirar', "
        f"'--flight-dir', {str(world.flight)!r}, '--entrada', {entry['id']!r}], "
        "check=False)\n"
        "print('FAIL x')\n"
        "raise SystemExit(1)\n",
        encoding="ascii",
    )
    monkeypatch.setattr(cola, "__file__", str(fake))
    rc = world.corre()
    state = _state(world, "WOT-2026-440h")
    assert state == "retirada", f"h-17 estado: {state}"
    assert world.llamadas == [], f"h-17 llamadas: {world.llamadas}"
    assert rc == 0, f"h-17 rc: {rc}"


@pytest.mark.parametrize("variant", ["cruce", "sin_medir"], ids=["cruce", "sin_medir"])
def test_440h_h10_pointing_warns_about_live_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    """Before: live and finished entries or an unreadable live commit are prepared.
    During: point a new delivery and capture the warning channel.
    After: one warning is emitted and stdout contains only the new entry id.
    """
    world = _440h_world(tmp_path, f"h10-{variant}")
    if variant == "cruce":
        _440h_delivery(world, "WOT-2026-440a", "a.txt", _440h_lines({15: "delivery"}))
        _440h_delivery(world, "WOT-2026-440b", "a.txt", _440h_lines({15: "delivery"}))
        world.apunta("WOT-2026-440a")
        world.apunta("WOT-2026-440b")
        finished_path = next(
            path
            for path in cola._entry_paths(world.flight)
            if path.name.endswith("WOT-2026-440b.json")
        )
        finished = cola._entry(finished_path)
        assert finished is not None, f"h-10 terminado: {finished}"
        finished["estado"] = "integrada"
        cola._atomic_write(finished_path, finished)
        _440h_delivery(world, "WOT-2026-440c", "a.txt", _440h_lines({15: "delivery"}))
        live_id = world.entrada("WOT-2026-440a")["id"]
        expected_file = "a.txt"
    else:
        _440h_delivery(world, "WOT-2026-440a", "a.txt", _440h_lines({15: "delivery"}))
        world.apunta("WOT-2026-440a")
        unreadable_path = next(
            path
            for path in cola._entry_paths(world.flight)
            if path.name.endswith("WOT-2026-440a.json")
        )
        unreadable = cola._entry(unreadable_path)
        assert unreadable is not None, f"h-10 entrada: {unreadable}"
        unreadable["commit"] = "f" * 40
        cola._atomic_write(unreadable_path, unreadable)
        _440h_delivery(world, "WOT-2026-440b", "b.txt", _440h_lines({15: "delivery"}))
        live_id = world.entrada("WOT-2026-440a")["id"]
        expected_file = "sin medir"
    capsys.readouterr()
    rc = world.apunta("WOT-2026-440c" if variant == "cruce" else "WOT-2026-440b")
    captured = capsys.readouterr()
    avisos = [line for line in captured.err.splitlines() if line.startswith("AVISO")]
    new_id = world.entrada("WOT-2026-440c" if variant == "cruce" else "WOT-2026-440b")[
        "id"
    ]
    assert len(avisos) == 1, f"h-10 avisos: {avisos}"
    assert live_id in avisos[0] and expected_file in avisos[0], (
        f"h-10 avisos: {avisos[0]}"
    )
    assert rc == 0, f"h-10 rc: {rc}"
    assert captured.out.splitlines() == [new_id], f"h-10 stdout: {captured.out}"


def test_440h_h11_pointing_warns_about_the_motor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: M changes one delivery file after its base. During: point the delivery.
    After: only that M overlap is warned and stdout remains the entry id.
    """
    world = _440h_world(tmp_path, "h11")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))
    _440l_amend(world, "WOT-2026-440h", "n.txt")
    # M already has the same content: a warning, not a rejection (440l).
    _commit(world.motor, "a.txt", _440h_lines({15: "delivery"}), "440h motor")
    capsys.readouterr()
    rc = world.apunta("WOT-2026-440h")
    captured = capsys.readouterr()
    avisos = [line for line in captured.err.splitlines() if line.startswith("AVISO")]
    entry_id = world.entrada("WOT-2026-440h")["id"]
    assert len(avisos) == 1, f"h-11 avisos: {avisos}"
    assert "M ya cambio" in avisos[0] and "a.txt" in avisos[0], (
        f"h-11 avisos: {avisos[0]}"
    )
    assert "n.txt" not in avisos[0], f"h-11 avisos: {avisos[0]}"
    assert rc == 0, f"h-11 rc: {rc}"
    assert captured.out.splitlines() == [entry_id], f"h-11 stdout: {captured.out}"


def test_440h_h12_a_failed_warning_does_not_stop_pointing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before: the warning helper raises while a valid delivery is prepared.
    During: point it through the guarded warning path. After: the entry survives.
    """
    world = _440h_world(tmp_path, "h12")
    _440h_delivery(world, "WOT-2026-440h", "a.txt", _440h_lines({15: "delivery"}))

    def fail(*args: Any, **kwargs: Any) -> None:
        """Before: the crossing check is called. During: raise a runtime failure.
        After: pointing must receive no exception from this helper.
        """
        raise RuntimeError("juguete de h12")

    monkeypatch.setattr(cola, "_cruces", fail, raising=False)
    capsys.readouterr()
    rc = world.apunta("WOT-2026-440h")
    captured = capsys.readouterr()
    entry = world.entrada("WOT-2026-440h")
    avisos = [line for line in captured.err.splitlines() if line.startswith("AVISO")]
    assert rc == 0, f"h-12 rc: {rc}"
    assert entry["estado"] == "apuntada", f"h-12 guardada: {entry}"
    assert len(avisos) == 1 and "sin medir" in avisos[0], f"h-12 aviso: {avisos}"
    assert captured.out.splitlines() == [entry["id"]], f"h-12 stdout: {captured.out}"


def _428k_world(tmp_path: Path, ticket: str, contesta, monkeypatch):
    """Before: ticket and a focal response define one queue toy.
    During: observe focal questions, measured runner calls and queue prechecks.
    After: return the world and all observations needed by the tests.
    """
    world = _new(tmp_path, "world")
    world.codigos["m1"] = [1]
    vistas = {"preguntas": [], "corren": [], "antes": [], "rcs": [], "medidas": []}
    original = world.ejecuta
    original_pregunta = cola._pregunta_previa

    def pregunta(motor, chosen):
        """Before: the queue is about to check the candidate before its door.
        During: call the production precheck and record its returned detail.
        After: return the unchanged precheck result to the queue.
        """
        result = original_pregunta(motor, chosen)
        vistas["medidas"].append(result)
        return result

    monkeypatch.setattr(cola, "_pregunta_previa", pregunta)

    def ejecuta(argv, cwd, env, salida, errores):
        """Before: argv is one child launched by the queue.
        During: record focal and measured calls, then dispatch the toy.
        After: return the configured or original child result.
        """
        programa = Path(argv[1]).name if len(argv) > 1 else ""
        if programa == "gate_focales.py":
            vistas["preguntas"].append(list(argv))
            salida.parent.mkdir(parents=True, exist_ok=True)
            return contesta(world, argv, salida)
        if programa == "run_pytest_safe.py" and world.paso_actual != "control":
            vistas["corren"].append(argv[argv.index("--") + 1 :])
            vistas["antes"].append(world.entrada(ticket).get("soltadas"))
        return original(argv, cwd, env, salida, errores)

    world.ejecuta = ejecuta
    return world, vistas


def _428k_respuesta(conserva=(), rc=0):
    """Before: conserva lists focal files that must remain in the batch.
    During: write the normal JSON focal response for every requested file.
    After: return the configured gate return code.
    """

    def contesta(world, argv, salida):
        """Before: argv contains a final --focal list.
        During: classify requested paths and write JSON to salida.
        After: return the requested synthetic gate code.
        """
        requested = argv[argv.index("--focal") + 1 :]
        focal = {
            value: "CONSERVAR" if value in conserva else "SOLTAR" for value in requested
        }
        salida.write_text(json.dumps({"m": "a" * 40, "focal": focal}), encoding="ascii")
        return rc

    return contesta


def _428k_paso(world, entry, vistas, nombre, objetivos, soltar=True, actual=None):
    """Before: entry identifies an active batch step.
    During: run one queue step and record its queue return code.
    After: append the result to the shared observations.
    """
    world.paso_actual = actual or nombre
    vistas["rcs"].append(
        cola.main(
            [
                "paso",
                "--flight-dir",
                str(world.flight),
                "--entrada",
                entry["id"],
                "--nombre",
                nombre,
                *(["--soltar"] if soltar else []),
                "--",
                *objetivos,
            ],
            world.entorno(),
        )
    )


@pytest.mark.parametrize(
    "variant", ["uno", "todos", "dos_pasos"], ids=["uno", "todos", "dos_pasos"]
)
def test_428k_k06_the_batch_releases_only_what_it_is_told(
    tmp_path: Path, variant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: focal answers release one, all, or two files.
    During: run the queue batch and its red control step.
    After: only released files are omitted and saved before the runner.
    """
    ticket = "WOT-2026-428k"
    X = "tests/unit/test_x.py"  # noqa: N806
    RJ = "tests/unit/test_rojo.py"  # noqa: N806
    world, vistas = _428k_world(
        tmp_path,
        ticket,
        _428k_respuesta(conserva=(RJ,) if variant == "uno" else ()),
        monkeypatch,
    )
    modo = "cherry-pick" if variant != "todos" else "ff"
    pasos = (
        "nuevas=verde,focal=verde,m1=rojo"
        if variant == "dos_pasos"
        else "nuevas=verde,m1=rojo"
    )
    world.apunta(ticket, pasos=pasos, modo=modo)
    entry = world.entrada(ticket)
    world.codigos["control"] = [1]

    def tanda(w, current):
        """Before: current is the queued entry.
        During: run the measured focal steps and the unmeasured red control.
        After: return success to the queue runner.
        """
        if variant == "dos_pasos":
            _428k_paso(w, current, vistas, "nuevas", [X])
            _428k_paso(w, current, vistas, "focal", [RJ])
        else:
            _428k_paso(w, current, vistas, "nuevas", [X, RJ])
        _428k_paso(w, current, vistas, "m1", [RJ], soltar=False, actual="control")
        return 0

    world.guiones[ticket] = tanda
    world.corre()
    saved = world.entrada(ticket)
    commit = entry["commit"]
    motor = Path(cola.__file__).resolve().parents[2]
    expected_released = [X] if variant == "uno" else [X, RJ]
    expected_question = [
        sys.executable,
        str(motor / "scripts" / "flight" / "gate_focales.py"),
        "--motor-root",
        str(motor),
        "--candidate",
        commit,
        "--json",
        *(["--cherry-pick"] if modo == "cherry-pick" else []),
        "--focal",
        *([X, RJ] if variant != "dos_pasos" else [X]),
    ]
    assert vistas["rcs"][:-1] == ([0] if variant != "dos_pasos" else [0, 0]), (
        f"k-06 rc: {vistas['rcs']}"
    )
    assert vistas["corren"] == ([[RJ]] if variant == "uno" else []), (
        f"k-06 corren: {vistas['corren']}"
    )
    assert vistas["antes"] == ([[X]] if variant == "uno" else []), (
        f"k-06 antes: {vistas['antes']}"
    )
    assert saved.get("soltadas") == sorted(expected_released), (
        f"k-06 guardadas: {saved}"
    )
    assert vistas["preguntas"][0] == expected_question, (
        f"k-06 pregunta: {vistas['preguntas']}"
    )
    assert saved["pasos"]["nuevas"]["rc"] == 0, f"k-06 paso: {saved}"
    assert saved["estado"] == "integrada", f"k-06 estado: {saved}"
    assert vistas["medidas"] == [None], f"k-06 medida: {vistas['medidas']}"


@pytest.mark.parametrize(
    "kind",
    [
        "rc1",
        "rc2",
        "no_json",
        "sin_focal",
        "focal_lista",
        "lanzar",
        "paso_rojo",
        "solo_tanda",
        "dos_puntos",
        "nada",
        "fuera_de_tanda",
    ],
    ids=[
        "rc1",
        "rc2",
        "no_json",
        "sin_focal",
        "focal_lista",
        "lanzar",
        "paso_rojo",
        "solo_tanda",
        "dos_puntos",
        "nada",
        "fuera_de_tanda",
    ],
)
def test_428k_k08_in_doubt_everything_runs(  # noqa: C901
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: the focal question is malformed, unsafe, or inapplicable.
    During: run the batch with its measured and control steps.
    After: all objectives run and the warning names the exact cause.
    """
    ticket = "WOT-2026-428k"
    X = "tests/unit/test_x.py"  # noqa: N806
    RJ = "tests/unit/test_rojo.py"  # noqa: N806
    cause = {
        "rc1": "rc=1",
        "rc2": "rc=2",
        "no_json": "JSONDecodeError",
        "sin_focal": "KeyError",
        "focal_lista": "AttributeError",
        "lanzar": "no arranca",
        "nada": "ninguna",
        "fuera_de_tanda": "ya no esta en tanda",
        "paso_rojo": "no vale aqui",
        "solo_tanda": "no vale aqui",
        "dos_puntos": "no vale aqui",
    }[kind]

    if kind == "no_json":

        def contesta(world, argv, salida):
            """Before: the focal command is requested. During: emit invalid JSON.
            After: return success so JSON decoding is the failure cause.
            """
            salida.write_text("esto no es json", encoding="ascii")
            return 0
    elif kind == "sin_focal":

        def contesta(world, argv, salida):
            """Before: the focal command is requested. During: omit focal data.
            After: return success so the missing key is the failure cause.
            """
            salida.write_text(json.dumps({"m": "a" * 40}), encoding="ascii")
            return 0
    elif kind == "focal_lista":

        def contesta(world, argv, salida):
            """Before: the focal command is requested. During: return a list.
            After: return success so list access is the failure cause.
            """
            salida.write_text(
                json.dumps({"m": "a" * 40, "focal": [X, RJ]}), encoding="ascii"
            )
            return 0
    elif kind == "lanzar":

        def contesta(world, argv, salida):
            """Before: the focal command is requested. During: raise startup failure.
            After: the queue must convert it to an AVISO and run all.
            """
            return (_ for _ in ()).throw(RuntimeError("no arranca"))
    elif kind == "fuera_de_tanda":

        def contesta(world, argv, salida):
            """Before: the focal command is requested in an active entry.
            During: interrupt the entry before saving the release response.
            After: the queue rejects saving and falls back to all objectives.
            """
            data = world.entrada(ticket)
            data["estado"] = "interrumpida"
            cola._atomic_write(
                cola._queue_dir(world.flight) / f"{data['id']}.json", data
            )
            return _428k_respuesta()(world, argv, salida)
    elif kind == "nada":
        contesta = _428k_respuesta(conserva=(X, RJ))
    else:
        contesta = _428k_respuesta(rc={"rc1": 1, "rc2": 2}.get(kind, 0))

    world, vistas = _428k_world(tmp_path, ticket, contesta, monkeypatch)
    world.apunta(ticket, solo=kind == "solo_tanda")
    nombre = "m1" if kind == "paso_rojo" else "nuevas"
    objetivos = [X, RJ] if kind != "dos_puntos" else [f"{X}::test_x"]
    world.codigos["control"] = [0] if kind == "paso_rojo" else [1]

    def tanda(w, current):
        """Before: current is the active queue entry.
        During: execute the measured step and then its control step.
        After: return success to the queue runner.
        """
        _428k_paso(w, current, vistas, nombre, objetivos)
        _428k_paso(
            w,
            current,
            vistas,
            "nuevas" if nombre == "m1" else "m1",
            [RJ],
            soltar=False,
            actual="control",
        )
        return 0

    world.guiones[ticket] = tanda
    world.corre()
    captured = capsys.readouterr()
    avisos = [
        line for line in captured.out.splitlines() if line.startswith("AVISO --soltar")
    ]
    current = world.entrada(ticket)
    assert vistas["corren"] == [objetivos], f"k-08 corren: {vistas['corren']}"
    assert "soltadas" not in current, f"k-08 soltadas: {current}"
    assert len(avisos) == 1, f"k-08 aviso: {captured.out}"
    assert len(vistas["preguntas"]) == (
        0 if kind in {"paso_rojo", "solo_tanda", "dos_puntos"} else 1
    ), f"k-08 pregunta: {vistas['preguntas']}"
    assert cause in avisos[0], f"k-08 causa: {avisos[0]}"
    assert vistas["medidas"] == ([] if kind == "solo_tanda" else [None]), (
        f"k-08 medida: {vistas['medidas']}"
    )


@pytest.mark.parametrize("requested", [True, False], ids=["con", "sin"])
def test_428k_k09_the_gate_always_gets_the_list(
    tmp_path: Path, requested: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: a queued entry reaches the door twice.
    During: optionally release both files through the real queue flow.
    After: both door calls receive the same complete saved list.
    """
    ticket = "WOT-2026-428k"
    X = "tests/unit/test_x.py"  # noqa: N806
    RJ = "tests/unit/test_rojo.py"  # noqa: N806
    world, vistas = _428k_world(tmp_path, ticket, _428k_respuesta(), monkeypatch)

    def movida(w, argv, env, out):
        """Before: the first door call is being made.
        During: write the expected non-verifiable gate response and fail once.
        After: the queue performs its second normal door call.
        """
        out.write_text(
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y\n",
            encoding="ascii",
        )
        return 2

    world.puertas = [movida]
    world.apunta(ticket, modo="cherry-pick")
    entry = world.entrada(ticket)

    def tanda(w, current):
        """Before: current is the active queue entry.
        During: optionally release both files and run the red control.
        After: return success to the queue runner.
        """
        if requested:
            _428k_paso(w, current, vistas, "nuevas", [X, RJ])
        else:
            _428k_paso(w, current, vistas, "nuevas", [X, RJ], soltar=False)
        w.codigos["control"] = [1]
        _428k_paso(w, current, vistas, "m1", [RJ], soltar=False, actual="control")
        return 0

    world.guiones[ticket] = tanda
    world.corre()
    current = world.entrada(ticket)
    commit = entry["commit"]
    expected = [
        sys.executable,
        str(world.motor.resolve() / "scripts" / "flight" / "integrate_ticket.py"),
        "--ticket",
        ticket,
        "--candidate",
        commit,
        "--project-root",
        str(world.destino.resolve()),
        "--motor-root",
        str(world.motor.resolve()),
        "--cherry-pick",
    ]
    if requested:
        expected.extend(["--soltadas", *sorted([X, RJ])])
    argvs = [
        _428g_sin_llamada(call["argv"])
        for call in world.llamadas
        if call["tipo"] == "puerta"
    ]
    assert argvs == [expected, expected], f"k-09 argv: {argvs}"
    assert len(argvs) == 2, f"k-09 llamadas: {argvs}"
    assert current["estado"] == "integrada", f"k-09 estado: {current}"
    assert vistas["medidas"] == [None], f"k-09 medida: {vistas['medidas']}"


def test_440n_no_process_of_the_queue_receives_a_credential(
    mundo: Mundo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before: the queue starts with invented credentials in its environment.
    During: run one entry whole. After: the script, the runner and the gate started
    without them, and with what a process needs to start.
    """
    names = {"ACME_API_KEY", "ACME_PAT", "ACCESO_PROVEEDOR"}
    for name in names:
        monkeypatch.setenv(name, "invented")
    mundo.codigos["m1"] = [1]
    mundo.apunta("WOT-2026-440n")
    mundo.corre()
    assert _state(mundo, "WOT-2026-440n") == "integrada"
    assert {call["tipo"] for call in mundo.llamadas} == {"guion", "corredor", "puerta"}
    for call in mundo.llamadas:
        present = {key.upper() for key in call["env_keys"]}
        assert not present & names, call["tipo"]
        assert {"PATH", "TEMP"} <= present, call["tipo"]


_ANTES, _DESPUES = "WOT-2026-440a", "WOT-2026-440b"


def _440l_amend(
    world: Mundo, ticket: str, relative: str, content: str = "own\n"
) -> None:
    """Before: ticket has one commit. During: add relative to that same commit.
    After: the delivery is still one commit, with another name.
    """
    tree = world.arboles[ticket][0]
    (tree / relative).parent.mkdir(parents=True, exist_ok=True)
    (tree / relative).write_text(content, encoding="utf-8")
    _git(tree, "add", "--", relative)
    _git(tree, "commit", "-q", "--amend", "--no-edit")
    world.arboles[ticket] = (tree, _git(tree, "rev-parse", "HEAD"))


def _440l_pair(tmp_path: Path, name: str, second: str = "encima") -> Mundo:
    """Before: tmp_path is isolated. During: point one delivery and prepare another
    that is made on top of it, or beside it with the same shared file.
    After: return the world; only the first one is in the queue.
    """
    world = _440h_world(tmp_path, name)
    world.codigos["m1"] = [1]
    _440h_delivery(world, _ANTES, "a.txt", _440h_lines({2: "first"}))
    assert world.apunta(_ANTES) == 0, "the first delivery is pointed"
    if second == "encima":
        world.base = world.arboles[_ANTES][1]
    _440h_delivery(world, _DESPUES, "a.txt", _440h_lines({2: "first", 15: "second"}))
    return world


def _440l_reject(world: Mundo, capsys, ticket: str, **changes: Any) -> str:
    """Before: ticket must not enter. During: point it. After: return its cause and
    prove that neither an entry nor an event was written.
    """
    events = (cola._queue_dir(world.flight) / "eventos.jsonl").read_bytes()
    entries = cola._entry_paths(world.flight)
    capsys.readouterr()
    assert world.apunta(ticket, **changes) == 2, "a proven clash is not pointed"
    assert cola._entry_paths(world.flight) == entries
    assert (cola._queue_dir(world.flight) / "eventos.jsonl").read_bytes() == events
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_440l_a_delivery_beside_another_names_it_and_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: two deliveries leave a.txt different and none is on top of the other.
    During: point the second. After: it names the first one, the file and the order.
    """
    world = _440l_pair(tmp_path, "l1", "al lado")
    ident = world.entrada(_ANTES)["id"]
    cause = _440l_reject(world, capsys, _DESPUES)
    assert ident in cause and "a.txt" in cause and f"--tras {ident}" in cause
    cause = _440l_reject(world, capsys, _DESPUES, tras=ident)
    assert "no esta hecha encima" in cause, "declaring it does not make it true"


def test_440l_sharing_a_file_with_the_same_content_is_compatible(
    tmp_path: Path,
) -> None:
    """Before: two deliveries make the same change in a.txt and each adds its own file.
    During: point both. After: neither has to wait for the other.
    """
    world = _440h_world(tmp_path, "l8")
    world.codigos["m1"] = [1]
    for ticket, own in ((_ANTES, "x.txt"), (_DESPUES, "y.txt")):
        _440h_delivery(world, ticket, "a.txt", _440h_lines({2: "same"}))
        _440l_amend(world, ticket, own)
        assert world.apunta(ticket) == 0, ticket
    world.corre()
    assert [_state(world, t) for t in (_ANTES, _DESPUES)] == ["integrada"] * 2


def test_440l_on_top_of_another_must_be_declared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the second is made on the first. During: point it bare, then with a
    name that is not alive. After: both causes say what to write.
    """
    world = _440l_pair(tmp_path, "l2")
    ident = world.entrada(_ANTES)["id"]
    _440h_delivery(world, "WOT-2026-440d", "b.txt", "another file\n")
    assert f"declara --tras {ident}" in _440l_reject(world, capsys, "WOT-2026-440d"), (
        "it carries the first one even without touching its files"
    )
    assert f"declara --tras {ident}" in _440l_reject(world, capsys, _DESPUES)
    cause = _440l_reject(world, capsys, _DESPUES, tras="0099-WOT-2026-440z")
    assert "no es una entrada viva" in cause
    alone = _440l_reject(world, capsys, _DESPUES, tras=ident, solo=True)
    assert "--tras no vale con --solo-tanda" in alone


def test_440l_the_declared_one_waits_and_enters_without_changing_a_byte(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: the second is shorter, so the queue would pick it first.
    During: run the queue. After: the first enters, the second is moved onto M and
    enters too, with the content it was pointed with and without running any hook.
    """
    with monkeypatch.context() as patch:
        # Git stores dates to the second, so both deliveries need a fixed old second.
        patch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00+00:00")
        world = _440l_pair(tmp_path, "l3")
    tree, pointed = world.arboles[_DESPUES]
    hook = world.motor / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        '#!/bin/sh\ntop=$(git rev-parse --show-toplevel)\ntouch "$top.hook"\n',
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    assert world.apunta(_DESPUES, tras=world.entrada(_ANTES)["id"], minutos=1) == 0
    assert world.corre() == 0
    first, second = world.entrada(_ANTES), world.entrada(_DESPUES)
    assert (first["estado"], second["estado"]) == ("integrada", "integrada"), second
    order = [
        Path(call["argv"][1]).stem for call in world.llamadas if call["tipo"] == "guion"
    ]
    assert order == [_ANTES, _DESPUES], "the shorter one waited for its turn"
    assert second["commit_apuntado"] == pointed != second["commit"]
    assert _git(tree, "rev-parse", f"{pointed}:a.txt") == _git(
        world.motor, "rev-parse", "HEAD:a.txt"
    ), "M has exactly what was tested"
    assert Path(f"{world.motor}.hook").exists(), "control: the hook does run in M"
    assert not Path(f"{tree}.hook").exists(), "a hook would leave a .venv in its tree"
    assert len(_git(world.motor, "log", "--format=%s", "HEAD~2..HEAD").split("\n")) == 2


def test_440l_the_declared_one_leaves_when_the_first_fails(tmp_path: Path) -> None:
    """Before: the gate of the first is red. During: run the queue.
    After: the second leaves without spending its batch and M has neither.
    """
    world = _440l_pair(tmp_path, "l4")
    head = _git(world.motor, "rev-parse", "HEAD")
    ident = world.entrada(_ANTES)["id"]
    assert world.apunta(_DESPUES, tras=ident) == 0
    world.puertas = [lambda _w, _argv, _env, out: out.write_text("FAIL x\n") and 1]
    world.corre()
    second = world.entrada(_DESPUES)
    assert second["estado"] == "retirada", second
    assert second["detalle"] == f"iba detras de {ident}: acabo roja_puerta"
    assert sum(call["tipo"] == "guion" for call in world.llamadas) == 1
    assert _git(world.motor, "rev-parse", "HEAD") == head


def test_440l_it_does_not_move_over_a_file_that_m_changed(tmp_path: Path) -> None:
    """Before: after the first enters, somebody changes the same file in M.
    During: the turn of the second comes. After: red, naming the file, and its tree
    keeps the pointed commit.
    """
    world = _440l_pair(tmp_path, "l5")
    tree, pointed = world.arboles[_DESPUES]
    ident = world.entrada(_ANTES)["id"]
    assert world.apunta(_DESPUES, tras=ident, minutos=600) == 0
    world.corre(hasta="2030-01-01T01:00:00+00:00")
    assert _state(world, _DESPUES) == "apuntada", "it does not fit yet"
    _commit(world.motor, "a.txt", _440h_lines({2: "first", 9: "foreign"}), "foreign")
    world.corre()
    second = world.entrada(_DESPUES)
    assert second["estado"] == "roja_puerta" and "a.txt" in second["detalle"], second
    assert _git(tree, "rev-parse", "HEAD") == pointed
    assert _git(tree, "status", "--porcelain") == ""


@pytest.mark.parametrize("variant", ["fichero", "ya_dentro", "vistas", "ff"])
def test_440l_what_the_gate_would_reject_today_is_not_pointed(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    """Before: M already moved, or the delivery lacks a view. During: point it with
    every way of making a checkout closed. After: the cause is the one of the gate.
    """
    world = _440h_world(tmp_path, f"l6-{variant}")
    world.apunta("WOT-2026-440z")
    ticket, changes = "WOT-2026-440h", {}
    expected = "M ya cambio estos ficheros: a.txt"
    _440h_delivery(world, ticket, "a.txt", _440h_lines({15: "delivery"}))
    if variant == "fichero":
        _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "motor")
    elif variant == "ya_dentro":
        _commit(world.motor, "b.txt", "other\n", "motor")
        _git(world.motor, "cherry-pick", world.arboles[ticket][1])
        tree = world.arboles[ticket][0]
        world.arboles[ticket] = (tree, _commit(tree, "c.txt", "new\n", "second"))
        expected = "ya esta en M con otro nombre"
    elif variant == "vistas":
        _440l_amend(
            world,
            ticket,
            "scripts/flight/check_pilares_views_fresh.py",
            "import sys\nprint('vistas viejas', sys.argv[1])\nraise SystemExit(1)\n",
        )
        assert world.apunta(ticket) == 0, "it touches no document: nobody asks"
        entry_id = world.entrada(ticket)["id"]
        order = ["retirar", "--flight-dir", str(world.flight), "--entrada", entry_id]
        cola.main(order, world.entorno())
        _440l_amend(world, ticket, "docs/x.md")
        expected = "vistas viejas --check"
    else:
        _commit(world.motor, "b.txt", "other\n", "motor")
        changes, expected = {"modo": "ff"}, "no permite fast-forward"

    def closed(*_args: Any) -> None:
        raise AssertionError(
            "pointing must not make a checkout: a batch may be running"
        )

    monkeypatch.setattr(it, "_resultant_tree_checkout", closed)
    assert expected in _440l_reject(world, capsys, ticket, **changes)


@pytest.mark.parametrize(
    "when", ["esperando", "corriendo", "m_cambia_lo_de_la_primera"]
)
def test_440l_a_third_one_goes_behind_the_second(tmp_path: Path, when: str) -> None:
    """Before: the third was made on the commit that the second was pointed with.
    During: point it while the second waits, or from inside its batch, when the
    second already has another commit; or M changes a file of the first ones after
    they entered. After: the three enter in order; only its own files matter.
    """
    world = _440l_pair(tmp_path, "l7")
    third = "WOT-2026-440c"
    world.base = world.arboles[_DESPUES][1]
    _440h_delivery(world, third, "b.txt", "third\n")
    assert world.apunta(_DESPUES, tras=world.entrada(_ANTES)["id"]) == 0

    def batch(w: Mundo, entry: dict[str, Any]) -> int:
        del w.guiones[_DESPUES]
        assert w.apunta(third, tras=entry["id"]) == 0, "its old name still counts"
        return w._script(_DESPUES)

    if when == "corriendo":
        world.guiones[_DESPUES] = batch
    else:
        ident = world.entrada(_DESPUES)["id"]
        later = 600 if when.startswith("m_") else 1
        assert world.apunta(third, tras=ident, minutos=later) == 0, "one name is enough"
    if when.startswith("m_"):
        world.corre(hasta="2030-01-01T01:00:00+00:00")
        assert _state(world, third) == "apuntada", "it does not fit yet"
        text = _440h_lines({2: "first", 9: "foreign", 15: "second"})
        _commit(world.motor, "a.txt", text, "foreign")
    world.corre()
    states = [_state(world, ticket) for ticket in (_ANTES, _DESPUES, third)]
    assert states == ["integrada"] * 3, world.entrada(third)["detalle"]


@pytest.mark.parametrize("variant", ["revertida", "intermedia", "borrada"])
def test_440l_pointing_answers_like_the_gate(tmp_path: Path, variant: str) -> None:
    """Before: M reverted the delivery, has its first step, or changed a file that it
    deletes. During: ask with trees only and with the real preview of the gate.
    After: both accept it, or both reject it and pointing names the file.
    """
    world, ticket = _440h_world(tmp_path, f"l9-{variant}"), "WOT-2026-440h"
    if variant == "intermedia":
        steps = [{5: "B", 15: "own"}, {5: "C", 15: "own"}]
        _440h_delivery_many(
            world, ticket, [("a.txt", _440h_lines(step)) for step in steps]
        )
        _commit(world.motor, "a.txt", _440h_lines({5: "B"}), "motor")
    else:
        _440h_delivery(world, ticket, "a.txt", _440h_lines({15: "delivery"}))
        _commit(world.motor, "b.txt", "other\n", "motor")
    tree, commit = world.arboles[ticket]
    if variant == "revertida":
        _git(world.motor, "cherry-pick", commit)
        _git(world.motor, "revert", "--no-edit", "HEAD")
    elif variant == "borrada":
        _git(tree, "rm", "-q", "a.txt")
        _git(tree, "commit", "-q", "--amend", "--no-edit")
        commit = _git(tree, "rev-parse", "HEAD")
        _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "motor")
    asked = cola._choque_con_m(world.motor, tree, commit, "cherry-pick", "")
    gate = cola._rechazo_previsto(world.motor, commit, "cherry-pick")
    if variant == "borrada":
        assert str(gate).startswith("FAIL"), gate
        assert str(asked).startswith("FAIL M ya cambio estos ficheros: a.txt"), asked
    else:
        assert (asked, gate) == (None, None)


@pytest.mark.parametrize("variant", ["m", "viva", "vistas"])
def test_440l_what_cannot_be_measured_is_a_warning(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str], variant: str
) -> None:
    """Before: Git cannot compare two trees, or the views checker breaks by itself.
    During: point the delivery. After: it enters, and a warning says what is missing.
    """
    ticket = _DESPUES
    if variant == "viva":
        world = _440l_pair(tmp_path, "l10", "al lado")
    else:
        world = _440h_world(tmp_path, f"l10-{variant}")
        _440h_delivery(world, ticket, "a.txt", _440h_lines({15: "delivery"}))
    if variant == "vistas":
        checker = "scripts/flight/check_pilares_views_fresh.py"
        _440l_amend(world, ticket, checker, "raise RuntimeError('roto')\n")
        _440l_amend(world, ticket, "docs/x.md")
    else:

        def silent(*_args: Any) -> list[str]:
            raise OSError("git calla")

        monkeypatch.setattr(cola, "_distintos", silent)
    capsys.readouterr()
    assert world.apunta(ticket) == 0, "what is not proven does not reject"
    expected = "vistas sin medir" if variant == "vistas" else "git calla"
    assert expected in capsys.readouterr().err
    assert _state(world, ticket) == "apuntada"


def test_440l_the_order_is_measured_with_the_lock_free(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: two deliveries leave a.txt different. During: the first one is pointed
    just after the second measured an empty queue. After: the first did not find the
    lock taken, and the second measures again and is rejected.
    """
    world = _440h_world(tmp_path, "l11")
    _440h_delivery(world, _ANTES, "a.txt", _440h_lines({2: "first"}))
    _440h_delivery(world, _DESPUES, "a.txt", _440h_lines({15: "second"}))
    measure, inner = cola._exige_orden, []

    def meanwhile(*args: Any) -> None:
        measure(*args)
        if not inner:
            inner.append(None)
            inner[0] = world.apunta(_ANTES)

    monkeypatch.setattr(cola, "_exige_orden", meanwhile)
    rc = world.apunta(_DESPUES)
    assert inner == [0], "a running batch waits for that lock only one second"
    assert rc == 2, "it was measured against an old queue"
    assert "deja distinto a.txt" in capsys.readouterr().out
    assert [
        cola._entry(path)["ticket"] for path in cola._entry_paths(world.flight)
    ] == [_ANTES]


def test_440l_many_files_are_still_compared(tmp_path: Path) -> None:
    """Before: a delivery touches more files than fit in one command line.
    During: compare two commits that differ in a.txt and b.txt. After: only the
    one that belongs to the delivery is named, instead of an unmeasured clash.
    """
    world = _440h_world(tmp_path, "l12")
    _commit(world.motor, "a.txt", _440h_lines({2: "motor"}), "motor")
    head = _commit(world.motor, "b.txt", "other\n", "motor")
    paths = {f"{'x' * 90}/{number:05d}.txt" for number in range(30000)}
    assert cola._distintos(world.motor, world.base, head, paths | {"a.txt"}) == [
        "a.txt"
    ]


def test_440i_without_a_red_and_with_its_reason_it_enters(
    mundo: Mundo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: the delivery declares only a green step and explains the missing red.
    During: point and run it. After: the reason is stored and the gate integrates it.
    """
    assert (
        mundo.apunta(
            "WOT-2026-401a",
            pasos="focal=verde",
            sin_rojo="sin pruebas,\n orden del usuario",
        )
        == 0
    )
    assert mundo.entrada("WOT-2026-401a")["sin_rojo"] == (
        "sin pruebas, orden del usuario"
    )
    capsys.readouterr()
    mundo.corre()
    assert mundo.entrada("WOT-2026-401a")["estado"] == "integrada"
    assert len([call for call in mundo.llamadas if call["tipo"] == "puerta"]) == 1


def test_440i_without_a_red_and_without_a_reason_it_does_not_enter(
    mundo: Mundo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a delivery declares only a green step without an exemption reason.
    During: point it. After: pointing rejects it and names the missing option.
    """
    assert mundo.apunta("WOT-2026-402a", pasos="focal=verde") == 2
    captured = capsys.readouterr()
    assert "--sin-rojo" in captured.out + captured.err
    assert not cola._entry_paths(mundo.flight)


@pytest.mark.parametrize("option", ["sin_rojo", "primera"])
def test_440i_a_blank_reason_is_not_a_reason(
    mundo: Mundo, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    """Before: one of the marked options contains only whitespace and newlines.
    During: point the matching green-only or normal delivery. After: it is rejected.
    """
    changes: dict[str, Any] = {option: " \n "}
    if option == "sin_rojo":
        changes["pasos"] = "focal=verde"
    assert mundo.apunta("WOT-2026-403a", **changes) == 2
    captured = capsys.readouterr()
    assert f"--{option.replace('_', '-')} pide un motivo" in captured.out + captured.err
    assert not cola._entry_paths(mundo.flight)


@pytest.mark.parametrize(
    "changes",
    [
        {"sin_rojo": "x", "pasos": "nuevas=verde,m1=rojo"},
        {"sin_rojo": "x", "solo": True, "pasos": "focal=verde"},
    ],
)
def test_440i_the_reason_does_not_cover_a_contradiction(
    mundo: Mundo, capsys: pytest.CaptureFixture[str], changes: dict[str, Any]
) -> None:
    """Before: a reason is paired with a red step or with a solo batch.
    During: point the delivery. After: the contradictory exemption is rejected.
    """
    assert mundo.apunta("WOT-2026-404a", **changes) == 2
    captured = capsys.readouterr()
    assert "--sin-rojo sobra" in captured.out + captured.err
    assert not cola._entry_paths(mundo.flight)


@pytest.mark.parametrize(
    "changes",
    [
        {"sin_rojo": "x", "pasos": "focal=rojo"},
        {"solo": True, "pasos": "focal=rojo"},
    ],
)
def test_440i_one_green_is_always_needed(
    mundo: Mundo, capsys: pytest.CaptureFixture[str], changes: dict[str, Any]
) -> None:
    """Before: the declared steps contain only a red step.
    During: point the delivery with each allowed mode. After: a green step is required.
    """
    assert mundo.apunta("WOT-2026-405a", **changes) == 2
    captured = capsys.readouterr()
    assert "paso verde" in captured.out + captured.err
    assert not cola._entry_paths(mundo.flight)


def test_440i_a_failed_step_still_stops_it(mundo: Mundo) -> None:
    """Before: a green-only delivery has a written no-red reason.
    During: its only step fails and the queue runs. After: the gate is never called.
    """
    mundo.codigos["focal"] = [1]
    assert mundo.apunta("WOT-2026-406a", pasos="focal=verde", sin_rojo="x") == 0
    mundo.corre()
    assert mundo.entrada("WOT-2026-406a")["estado"] == "roja_tanda"
    assert not [call for call in mundo.llamadas if call["tipo"] == "puerta"]


def test_440i_the_marked_ones_go_first_as_they_came(mundo: Mundo) -> None:
    """Before: four entries have 5, 60, 50 and 6 minute estimates.
    During: mark the second and third as first and run the queue. After: marked order wins.
    """
    mundo.codigos["m1"] = [1]
    for ticket, minutes, first in zip(
        ("WOT-2026-401a", "WOT-2026-402a", "WOT-2026-403a", "WOT-2026-404a"),
        (5, 60, 50, 6),
        ("", "urge", "urge", ""),
        strict=True,
    ):
        changes: dict[str, Any] = {"minutos": minutes}
        if first:
            changes["primera"] = first
        assert mundo.apunta(ticket, **changes) == 0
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


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (
            [
                {"ticket": "A", "secuencia": 1, "minutos": 10, "adelantos": 2},
                {
                    "ticket": "B",
                    "secuencia": 2,
                    "minutos": 10,
                    "adelantos": 0,
                    "primera": "urge",
                },
            ],
            "B",
        ),
        (
            [
                {"ticket": "A", "secuencia": 1, "minutos": 10, "adelantos": 0},
                {
                    "ticket": "B",
                    "secuencia": 2,
                    "minutos": 90,
                    "adelantos": 0,
                    "primera": "urge",
                },
            ],
            "A",
        ),
        (
            [
                {
                    "ticket": "A",
                    "secuencia": 1,
                    "minutos": 20,
                    "adelantos": 0,
                    "primera": "",
                },
                {"ticket": "B", "secuencia": 2, "minutos": 11, "adelantos": 0},
            ],
            "B",
        ),
    ],
    ids=["adelantada", "no_cabe", "vacia"],
)
def test_440i_the_limits_of_the_choice(
    entries: list[dict[str, Any]], expected: str
) -> None:
    """Before: entries exercise first priority, the time limit and an empty marker.
    During: choose among them with one hour available. After: only fitting marks win.
    """
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    chosen = cola._choose(entries, now, now + timedelta(minutes=60))
    assert chosen is not None
    assert chosen["ticket"] == expected


def test_440i_both_reasons_are_seen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: one entry has both written reasons and the next one has neither.
    During: inspect JSON, text status and events. After: both reasons survive visibly.
    """
    world = _new(tmp_path, "i09")
    world.codigos["m1"] = [1]
    first_reason = "la otra \u2192 espera"
    assert (
        world.apunta(
            "WOT-2026-401a",
            pasos="focal=verde",
            sin_rojo="por esto",
            primera=first_reason,
        )
        == 0
    )
    assert world.apunta("WOT-2026-402a") == 0
    capsys.readouterr()
    assert (
        cola.main(
            ["estado", "--flight-dir", str(world.flight), "--json"], world.entorno()
        )
        == 0
    )
    status = json.loads(capsys.readouterr().out)
    marked = next(
        item for item in status["esperan"] if item["ticket"] == "WOT-2026-401a"
    )
    plain = next(
        item for item in status["esperan"] if item["ticket"] == "WOT-2026-402a"
    )
    assert (marked["sin_rojo"], marked["primera"]) == (
        "por esto",
        first_reason,
    )
    assert (plain["sin_rojo"], plain["primera"]) == ("", "")
    assert (
        cola.main(["estado", "--flight-dir", str(world.flight)], world.entorno()) == 0
    )
    output = capsys.readouterr().out
    assert output.isascii(), "a console may not know every character"
    assert output.count("por esto") == 1
    assert output.count("la otra") == 1
    assert output.count("primera=") == 1
    events = [
        json.loads(line)
        for line in (world.flight / "cola_pytest" / "eventos.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    pointed = {
        event["ticket"]: event for event in events if event["estado"] == "apuntada"
    }
    assert "por esto" in pointed["WOT-2026-401a"]["detalle"], "the event says why"
    assert "la otra" in pointed["WOT-2026-401a"]["detalle"], "the event says why"
    assert pointed["WOT-2026-402a"]["detalle"] == ""


def test_440i_an_older_entry_is_still_good(
    mundo: Mundo, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before: a normal entry is stored and then loses the two new JSON keys.
    During: inspect and run that older shape. After: status and integration still work.
    """
    mundo.codigos["m1"] = [1]
    assert mundo.apunta("WOT-2026-407a") == 0
    path = cola._entry_paths(mundo.flight)[0]
    data = cola._entry(path)
    assert data is not None
    data.pop("sin_rojo", None)
    data.pop("primera", None)
    cola._atomic_write(path, data)
    capsys.readouterr()
    assert (
        cola.main(["estado", "--flight-dir", str(mundo.flight)], mundo.entorno()) == 0
    )
    assert "Esperan:" in capsys.readouterr().out
    mundo.corre()
    assert mundo.entrada("WOT-2026-407a")["estado"] == "integrada"


def test_440i_a_marked_one_still_waits_for_the_one_below(tmp_path: Path) -> None:
    """Before: a marked delivery is declared behind another live delivery.
    During: add two unrelated entries and run. After: dependency order beats urgency.
    """
    world = _440l_pair(tmp_path, "i2")
    before_id = world.entrada(_ANTES)["id"]
    assert (
        world.apunta(
            _DESPUES,
            tras=before_id,
            primera="urge",
            minutos=100,
        )
        == 0
    )
    world.base = _git(world.motor, "rev-parse", "HEAD")
    world.codigos["m1"] = [1]
    assert world.apunta("WOT-2026-401a", minutos=5) == 0
    assert world.apunta("WOT-2026-402a", minutos=60) == 0
    assert world.corre() == 0
    order = [
        Path(call["argv"][1]).stem for call in world.llamadas if call["tipo"] == "guion"
    ]
    expected = ["WOT-2026-401a", _ANTES, _DESPUES, "WOT-2026-402a"]
    assert order == expected
    assert [_state(world, ticket) for ticket in expected] == ["integrada"] * 4


def _428g_sin_llamada(argv: list[str]) -> list[str]:
    """Before: argv puede llevar una opcion --llamada de la puerta.
    During: comprueba y retira una pareja --llamada con 32 hexadecimales minusculos.
    After: devuelve argv sin la pareja valida, o argv marcado si su forma es mala.
    """
    posiciones = [index for index, value in enumerate(argv) if value == "--llamada"]
    if len(posiciones) != 1:
        return [*argv, "LLAMADA MAL"]
    index = posiciones[0]
    if index + 1 >= len(argv):
        return [*argv, "LLAMADA MAL"]
    llamada = argv[index + 1]
    if (
        len(llamada) != 32
        or not llamada
        or not all(value in "0123456789abcdef" for value in llamada)
    ):
        return [*argv, "LLAMADA MAL"]
    return argv[:index] + argv[index + 2 :]


def _428g_numero_llamada(argv: list[str]) -> str:
    """Before: argv es una llamada posible a la puerta.
    During: localiza su unico valor inmediatamente posterior a --llamada.
    After: devuelve el numero observado o LLAMADA MAL si falta o se repite.
    """
    posiciones = [index for index, value in enumerate(argv) if value == "--llamada"]
    if len(posiciones) != 1 or posiciones[0] + 1 >= len(argv):
        return "LLAMADA MAL"
    return argv[posiciones[0] + 1]


def _428g_reescribe_llamada(world: Mundo, ticket: str, llamada: str) -> None:
    """Before: world has one receipt for ticket after a fake door applies it.
    During: replace only that receipt's call number with the supplied number.
    After: the receipt remains otherwise valid and points to the same integration.
    """
    directory = world.destino / it.RECEIPTS_REL
    for path in directory.glob("*.json"):
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("ticket") == ticket:
            value["llamada"] = llamada
            it.write_receipt(world.destino, value)


@pytest.mark.parametrize("modo", ["ff", "cherry-pick"], ids=["ff", "cherry"])
def test_428g_g09_each_call_has_its_own_number(tmp_path: Path, modo: str) -> None:
    """Before: one queued entry must retry its door after a moved HEAD.
    During: record each argv and the entry before both fake door calls.
    After: each call has a distinct saved number and the entry integrates.
    """
    ticket = "WOT-2026-440a"
    world = _new(tmp_path, f"g09a-{modo}")
    world.apunta(ticket, modo=modo)
    world.codigos["m1"] = [1]
    observed: list[tuple[list[str], Any]] = []

    def first(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        """Before: the first door call has acquired its fresh number.
        During: save its trailing arguments and entry numbers, then reject the call.
        After: the queue can retry with a second number.
        """
        entry = w.entrada(ticket)
        numbers = entry.get("numeros_puerta", "falta")
        observed.append(
            (
                argv[argv.index("--llamada") + 2 :],
                list(numbers) if isinstance(numbers, list) else numbers,
            )
        )
        out.write_text(
            "NO VERIFICABLE el HEAD del motor cambio durante la puerta de focales: evaluado x, actual y\n",
            encoding="ascii",
        )
        return 2

    def second(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        """Before: the retry has a second fresh number in its entry.
        During: record the retry state and apply the fake integration normally.
        After: the retry writes the valid receipt and returns success.
        """
        entry = w.entrada(ticket)
        numbers = entry.get("numeros_puerta", "falta")
        observed.append(
            (
                argv[argv.index("--llamada") + 2 :],
                list(numbers) if isinstance(numbers, list) else numbers,
            )
        )
        return w._door_default(argv, out)

    world.puertas = [first, second]
    world.corre()
    arg_tails = [item[0] for item in observed]
    numbers = [
        _428g_numero_llamada(call["argv"])
        for call in world.llamadas
        if call["tipo"] == "puerta"
    ]
    expected_tail = [] if modo == "ff" else ["--cherry-pick"]
    assert len(numbers) == 2 and all(
        len(value) == 32 and all(char in "0123456789abcdef" for char in value)
        for value in numbers
    ), f"g-09 pasadas: {numbers}"
    assert numbers[0] != numbers[1], f"g-09 distintos: {numbers}"
    assert arg_tails == [expected_tail, expected_tail], f"g-09 restos: {arg_tails}"
    assert [item[1] for item in observed] == [
        [numbers[0]],
        [numbers[0], numbers[1]],
    ], f"g-09 antes: {observed}"
    assert _state(world, ticket) == "integrada", f"g-09 estado: {world.entrada(ticket)}"


@pytest.mark.parametrize("modo", ["ff", "cherry-pick"], ids=["ff", "cherry"])
def test_428g_g09_a_receipt_of_another_call_is_not_ours(
    tmp_path: Path, modo: str
) -> None:
    """Before: a door applies the candidate but records another call number.
    During: reconcile the applied motor against the queue's own number.
    After: the entry pauses without receipt ownership despite a valid receipt.
    """
    ticket = "WOT-2026-440a"
    world = _new(tmp_path, f"g09b-{modo}")
    world.apunta(ticket, modo=modo)
    world.codigos["m1"] = [1]

    def foreign(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        """Before: the fake door has the queue call number in argv.
        During: apply the change, replace the receipt number, and return rc 2.
        After: reconciliation must reject that otherwise valid receipt as foreign.
        """
        rc = w._door_default(argv, out)
        _428g_reescribe_llamada(w, ticket, "f" * 32)
        out.write_text("NO VERIFICABLE x\n", encoding="ascii")
        return 2 if rc == 0 else rc

    world.puertas = [foreign]
    world.corre()
    receipts = [
        path
        for path in (world.destino / it.RECEIPTS_REL).glob("*.json")
        if json.loads(path.read_text(encoding="utf-8")).get("ticket") == ticket
    ]
    receipt = json.loads(receipts[0].read_text(encoding="utf-8")) if receipts else {}
    assert _state(world, ticket) == "integrada_sin_recibo", (
        f"g-09 estado: {world.entrada(ticket)}"
    )
    assert (world.flight / "cola_pytest" / "pausa.json").exists(), (
        f"g-09 pausa: {world.flight}"
    )
    assert len(receipts) == 1, f"g-09 recibos: {receipts}"
    assert it.receipt_problem(world.destino, receipt.get("tip", "")) is None, (
        f"g-09 valido: {receipt}"
    )


@pytest.mark.parametrize("modo", ["ff", "cherry-pick"], ids=["ff", "cherry"])
def test_428g_g09_our_receipt_is_ours(tmp_path: Path, modo: str) -> None:
    """Before: a door applies the candidate and records its argv number.
    During: return rc 2 so queue reconciliation must inspect that receipt.
    After: the matching receipt integrates the entry and leaves no pause.
    """
    ticket = "WOT-2026-440a"
    world = _new(tmp_path, f"g09c-{modo}")
    world.apunta(ticket, modo=modo)
    world.codigos["m1"] = [1]

    def ours(w: Mundo, argv: list[str], _env: dict[str, str], out: Path) -> int:
        """Before: the fake door has its generated number in argv.
        During: apply the change, retain that number, and return rc 2.
        After: reconciliation can match the receipt to this queue call.
        """
        rc = w._door_default(argv, out)
        number = argv[argv.index("--llamada") + 1]
        _428g_reescribe_llamada(w, ticket, number)
        out.write_text("NO VERIFICABLE x\n", encoding="ascii")
        return 2 if rc == 0 else rc

    world.puertas = [ours]
    world.corre()
    receipts = [
        path
        for path in (world.destino / it.RECEIPTS_REL).glob("*.json")
        if json.loads(path.read_text(encoding="utf-8")).get("ticket") == ticket
    ]
    receipt = json.loads(receipts[0].read_text(encoding="utf-8")) if receipts else {}
    assert _state(world, ticket) == "integrada", f"g-09 estado: {world.entrada(ticket)}"
    assert not (world.flight / "cola_pytest" / "pausa.json").exists(), (
        f"g-09 pausa: {world.flight}"
    )
    assert len(receipts) == 1, f"g-09 recibos: {receipts}"
    assert it.receipt_problem(world.destino, receipt.get("tip", "")) is None, (
        f"g-09 valido: {receipt}"
    )


@pytest.mark.parametrize(
    "variante",
    ["ff", "cherry-pick", "vacia", "rota"],
    ids=["ff", "cherry", "vacia", "rota"],
)
def test_428g_g09_an_entry_without_numbers(tmp_path: Path, variante: str) -> None:
    """Before: an entry is already applied and has legacy or malformed numbers.
    During: reconcile it without launching the script or the integration door.
    After: only the malformed number value loses receipt reconciliation.
    """
    ticket = "WOT-2026-440a"
    modo = "ff" if variante in {"vacia", "rota"} else variante
    world = _new(tmp_path, f"g09d-{variante}")
    world.apunta(ticket, modo=modo)
    world.codigos["m1"] = [1]
    path = next(p for p in cola._entry_paths(world.flight) if ticket in p.name)
    data = cola._entry(path)
    data["estado"] = "en_puerta"
    data["head_m"] = world.base
    if variante == "vacia":
        data["numeros_puerta"] = []
    elif variante == "rota":
        data["numeros_puerta"] = "x"
    cola._atomic_write(path, data)
    if modo == "ff":
        _git(world.motor, "merge", "--ff-only", data["commit"])
        receipt = {
            "schema": 1,
            "tip": data["commit"],
            "ticket": ticket,
            "mode": "integrate",
            "audit_ok": True,
            "merged": True,
            "head_after": data["commit"],
            "blobs": {},
        }
    else:
        merge_base = _git(world.motor, "merge-base", world.base, data["commit"])
        _git(world.motor, "cherry-pick", f"{merge_base}..{data['commit']}")
        head_after = _git(world.motor, "rev-parse", "HEAD")
        receipt = {
            "schema": 1,
            "tip": head_after,
            "ticket": ticket,
            "mode": "cherry-pick",
            "audit_ok": True,
            "merged": True,
            "head_after": head_after,
            "audited_tip": data["commit"],
            "merge_base": merge_base,
            "blobs": {},
        }
    it.write_receipt(world.destino, receipt)
    world.corre()
    expected = "integrada_sin_recibo" if variante == "rota" else "integrada"
    assert _state(world, ticket) == expected, f"g-09 estado: {world.entrada(ticket)}"
    assert not [
        call for call in world.llamadas if call["tipo"] in {"guion", "puerta"}
    ], f"g-09 puertas: {world.llamadas}"
    assert (world.flight / "cola_pytest" / "pausa.json").exists() is (
        variante == "rota"
    ), f"g-09 pausa: {world.flight}"


def test_428g_g09_a_rejected_entry_spends_none(tmp_path: Path) -> None:
    """Before: an ff entry is pointed and M advances with an unrelated commit.
    During: run the queue precheck before any door call can allocate a number.
    After: the entry is red and no script, door, or number was spent.
    """
    ticket = "WOT-2026-440a"
    world = _new(tmp_path, "g09e")
    world.apunta(ticket, modo="ff")
    _commit(world.motor, "ajeno.txt", "ajeno\n", "ajeno antes del ticket")
    world.corre()
    entry = world.entrada(ticket)
    assert "numeros_puerta" not in entry, f"g-09 numeros: {entry}"
    assert _state(world, ticket) == "roja_puerta", f"g-09 estado: {entry}"
    assert not [
        call for call in world.llamadas if call["tipo"] in {"guion", "puerta"}
    ], f"g-09 puertas: {world.llamadas}"
