"""Pruebas del tick de latido en un vuelo aislado.

Before: cada prueba prepara artefactos temporales.
During: ejecuta main con un ejecutor que registra argumentos.
After: verifica rc, pantalla, recibos, entorno y ficheros.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path

import pytest
from scripts.flight import render_latido, tick_latido

from tests._espera import vence_tras


ROOT = Path(__file__).resolve().parents[2]
PYTHON = Path(sys.executable).as_posix()
NOW = 1_800_000_000.0
HANDLES = {
    c: f"mcp:launch:{c.lower()}" for c in ("CO-901", "CO-900", "CO-899", "CO-898")
}
ORDER = {
    "coordinadora": [
        "scan",
        "quota_tick",
        "stall",
        "self",
        "check_latido_alert_wiring",
        "ctx-CO-901",
        "ctx-CO-900",
        "check_roster_matches_acting_thread",
        "post_relevo_check",
        "tick_trace",
        "account_cycle",
    ],
    "supervisora": [
        "quota_tick",
        "ctx-CO-901",
        "ctx-CO-900",
        "check_roster_matches_acting_thread",
        "account_cycle",
    ],
}


class Mundo:
    """Vuelo sintetico con plantilla, roster, T3 y ejecutor observable."""

    def __init__(
        self,
        root: Path,
        monkeypatch,
        cupo: bool = True,
        motor: Path = ROOT,
        template: Path | None = None,
    ) -> None:
        """Before: root es temporal y el entorno puede estar contaminado.
        During: crea roster, latidos, T3 y tareas canonicas.
        After: deja un mundo limpio para un tick.
        """
        self.root, self.ops, self.flight = root, root / "ops", root / "flight"
        self.ops.mkdir(parents=True)
        self.flight.mkdir()
        (self.flight / "diseno").mkdir()
        self.roster = self.flight / "flight_roster.json"
        self.latidos = {
            "coordinadora": self.flight / "LATIDO_CO-901_v1.md",
            "supervisora": self.flight / "LATIDO_CO-900_sup_v1.md",
        }
        self.write_roster("CO-901", "CO-900")
        monkeypatch.setattr(
            tick_latido._guiones(),
            "indice_actividades",
            lambda _motor: {
                "A-99": {
                    "nombre": "actividad sintetica",
                    "programa": "scripts/flight/inventa_cosa.py",
                    "dueno": "activity.md:1",
                }
            },
        )
        monkeypatch.setattr(tick_latido._ci(), "revisa", lambda *_args: ([], 0))
        self.motor = motor
        for role, cadence in (("coordinadora", 15), ("supervisora", 30)):
            self.render(role, cadence, cupo, template)
        self.db = root / "t3.sqlite"
        connection = sqlite3.connect(self.db)
        connection.execute(
            "CREATE TABLE scheduled_tasks (task_id TEXT, thread_id TEXT, prompt TEXT, enabled INTEGER, schedule_json TEXT)"
        )
        connection.commit()
        connection.close()
        self.task("CO-901", self.task_text("coordinadora"), 15)
        self.task("CO-900", self.task_text("supervisora"), 30)
        monkeypatch.setenv("T3_STATE_DB", str(self.db))
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("USERPROFILE", str(root))
        monkeypatch.delenv("LATIDO_TICK_ID", raising=False)
        self.responses, self.views, self.environments = {}, [], []

    def render(
        self,
        role: str,
        cadence: int,
        cupo: bool,
        template: Path | None = None,
        cupo_spaces: int = 1,
        cupo_extra: str = "",
    ) -> None:
        """Before: role and cadence are canonical.
        During: render a complete heartbeat under the temporary root.
        After: the role heartbeat exists.
        """
        command = (
            f"{PYTHON} {self.motor.as_posix()}/scripts/flight/quota_tick.py"
            f"{' ' * cupo_spaces}--flight-dir {self.flight.as_posix()}{cupo_extra}"
            if cupo
            else ""
        )
        args = [
            "--from-template",
            "--roster",
            str(self.roster),
            "--rol",
            role,
            "--out",
            str(self.latidos[role]),
            "--vuelo-id",
            "vuelo-j",
            "--motor-root",
            self.motor.as_posix(),
            "--flight-dir",
            self.flight.as_posix(),
            "--ops-dir",
            self.ops.as_posix(),
            "--backlog",
            str(self.root / "backlog.md"),
            "--python",
            PYTHON,
            "--powershell",
            "C:/ps/powershell.exe",
            "--cadencia-min",
            str(cadence),
            "--latido-coordinadora",
            str(self.latidos["coordinadora"]),
            "--latido-supervisora",
            str(self.latidos["supervisora"]),
            "--comando-cupo-opcional",
            command,
        ]
        if template is not None:
            args.extend(["--template", str(template)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = render_latido._main(args)
        assert rc == 0, output.getvalue()

    def write_roster(
        self, coordinator: str, supervisor: str, coordinator_key: str = "orquestador"
    ) -> None:
        """Before: two role codes are supplied.
        During: write active roles and unrelated chain context.
        After: roster JSON is valid for task control.
        """
        data = {
            "active_roles": {
                coordinator_key: {
                    "threadId": HANDLES[coordinator],
                    "session_code": coordinator,
                    "since": "2020-01-01T00:00:00+00:00",
                },
                "supervisor": {
                    "threadId": HANDLES[supervisor],
                    "session_code": supervisor,
                },
            },
            "cadena_contexto": [
                {"threadId": HANDLES[c], "session_code": c}
                for c in ("CO-900", "CO-899", "CO-898")
            ],
        }
        self.roster.write_text(json.dumps(data), encoding="utf-8")

    def task_text(self, role: str) -> str:
        """Before: role has a rendered heartbeat path.
        During: build canonical task text by hand.
        After: return exact T3 task text without production helpers.
        """
        code = {"coordinadora": "CO-901", "supervisora": "CO-900"}[role]
        path = self.latidos[role].as_posix()
        return f"Latido de {code}, {role} del vuelo vuelo-j. Sigue ENTERO {path}. Su bloque de tick se ejecuta con {PYTHON} {ROOT.as_posix()}/scripts/flight/tick_latido.py --latido {path} --rol {role}, sin otro guion y sin filtrar su salida. Si el roster ya no te da este puesto, deshabilita esta tarea y para."

    def sql(self, query: str, *args: object) -> None:
        """Before: query targets temporary T3.
        During: execute and commit one fixture mutation.
        After: temporary state contains the mutation.
        """
        connection = sqlite3.connect(self.db)
        connection.execute(query, args)
        connection.commit()
        connection.close()

    def task(
        self,
        code: str,
        prompt: str,
        minutes: int,
        enabled: int = 1,
        plan: str | None = None,
    ) -> None:
        """Before: one task contract is supplied.
        During: insert it into temporary T3.
        After: task is stored with its exact interval.
        """
        schedule = plan or json.dumps({"type": "interval", "everyMs": minutes * 60000})
        self.sql(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
            f"task-{time.time_ns()}",
            HANDLES[code],
            prompt,
            enabled,
            schedule,
        )

    def edit(self, role: str, old: str, new: str, count: int = 1) -> None:
        """Before: old text occurs in a temporary heartbeat.
        During: replace the requested occurrences.
        After: the deliberate mutation is persisted.
        """
        path = self.latidos[role]
        text = path.read_text(encoding="utf-8")
        assert text.count(old) == count
        path.write_text(text.replace(old, new, count), encoding="utf-8")

    def edit_block(self, role: str, old: str, new: str) -> None:
        """Before: old text occurs in the selected tick block.
        During: replace it without touching duplicated prose outside the block.
        After: only the selected block is mutated.
        """
        path = self.latidos[role]
        text = path.read_text(encoding="utf-8")
        marker = (
            "LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1"
            if role == "supervisora"
            else "LATIDO_TICK_BLOCK_VERSION: 2"
        )
        start = text.index(f"<!-- {marker} -->")
        end = text.index(f"<!-- END {marker} -->", start)
        body = text[start:end]
        assert old in body
        path.write_text(
            text[:start] + body.replace(old, new, 1) + text[end:], encoding="utf-8"
        )

    def block(self, role: str) -> list[str]:
        """Before: role heartbeat has a marked block.
        During: extract non-empty commands.
        After: return commands in source order.
        """
        text = self.latidos[role].read_text(encoding="utf-8")
        marker = (
            "LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1"
            if role == "supervisora"
            else "LATIDO_TICK_BLOCK_VERSION: 2"
        )
        body = text.split(f"<!-- {marker} -->")[1].split(f"<!-- END {marker} -->")[0]
        return [line.strip() for line in body.splitlines() if line.strip()]

    @staticmethod
    def key(argv: list[str]) -> str:
        """Before: argv is a tokenized command.
        During: identify script and special variants.
        After: return stable command key.
        """
        match = re.search(
            r"(\w+)\.(?:py|ps1)\b", " ".join(argv).split("/scripts/", 1)[-1]
        )
        assert match is not None
        name = match.group(1)
        if name == "comms_alert":
            return "scan" if "--scan" in argv else "event"
        if name == "flight_stall_check":
            return "self" if "--self-check" in argv else "stall"
        if name == "ctx_tick":
            return "ctx-" + argv[argv.index("--session-code") + 1]
        return name

    def execute(self, argv: list[str], env: dict[str, str]) -> tuple:
        """Before: argv and env are isolated.
        During: record them and select fixture response.
        After: return deterministic rc and byte streams.
        """
        command, key = list(argv), self.key(list(argv))
        self.views.append(command)
        self.environments.append(dict(env))
        defaults = {
            "scan": (10, b"sin FAIL\n", b"", ""),
            "quota_tick": (0, b"QUOTA OK | a 10% | b 20%\n", b"", ""),
        }
        if key.startswith("ctx-"):
            defaults[key] = (
                0,
                f"CTX_LECTURA code={key[4:]} estado=OK tramo=1\n".encode(),
                b"",
                "",
            )
        result = self.responses.get(key, defaults.get(key, (0, b"bien\n", b"", "")))
        return result if len(result) == 4 else (*result, "")

    def tick(
        self, role: str = "coordinadora", now: float = NOW, extra: tuple[str, ...] = ()
    ) -> int:
        """Before: temporary heartbeat is ready.
        During: call main with recording executor and captured stdout.
        After: return rc and expose views and output.
        """
        self.views, self.environments = [], []
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = tick_latido.main(
                ["--latido", str(self.latidos[role]), "--rol", role, *extra],
                ejecuta=self.execute,
                ahora=now,
            )
        self.output = output.getvalue()
        self.keys = [self.key(view) for view in self.views]
        return rc

    def receipts(self) -> list[dict]:
        """Before: a tick may have appended JSONL.
        During: parse temporary receipt lines.
        After: return receipt dictionaries in order.
        """
        path = self.ops / "latido_ticks.jsonl"
        return (
            []
            if not path.exists()
            else [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
        )

    def clear_receipts(self) -> None:
        """Before: prior receipt rows may exist.
        During: remove only the temporary ledger.
        After: the next tick starts without rows.
        """
        (self.ops / "latido_ticks.jsonl").unlink(missing_ok=True)


@pytest.mark.parametrize(
    "role,expected",
    [("coordinadora", ORDER["coordinadora"]), ("supervisora", ORDER["supervisora"])],
    ids=["coordinadora", "supervisora"],
)
def test_599b_b01_dos_puestos_y_orden(tmp_path, monkeypatch, role, expected) -> None:
    """Before: both role heartbeats are clean. During: run one tick. After: exact V and event output."""
    world = Mundo(tmp_path, monkeypatch)
    assert world.tick(role) == 0
    assert world.keys == expected
    assert (
        world.keys.count("tick_trace") == 1
        if role == "coordinadora"
        else world.keys.count("tick_trace") == 0
    )
    if role == "coordinadora":
        assert world.keys.index("tick_trace") > world.keys.index(
            "check_roster_matches_acting_thread"
        )
    code = "CO-901" if role == "coordinadora" else "CO-900"
    project = (
        tmp_path / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(ROOT))
    ).as_posix()
    values = {
        "{{MOTOR_ROOT}}": ROOT.as_posix(),
        "{{PYTHON}}": PYTHON,
        "{{OPS_DIR}}": world.ops.as_posix(),
        "{{FLIGHT_DIR}}": world.flight.as_posix(),
        "{{BACKLOG}}": (tmp_path / "backlog.md").as_posix(),
        "{{POWERSHELL}}": "C:/ps/powershell.exe",
        "<project-dir>": project,
        "<project-dir-supervisora>": project,
        "<project-dir-coordinadora>": project,
        "<marker>": code,
        "<marker-supervisora>": "CO-900",
        "<marker-coordinadora>": "CO-901",
        "<roster-sha12>": sha256(world.roster.read_bytes()).hexdigest()[:12],
        "<guard-rc>": "0",
        "<quota-rc>": "0",
        "<quota-summary>": "QUOTA OK | a 10% | b 20%",
    }
    expected_views = []
    block_lines = [line for line in world.block(role) if "tick_trace.py" not in line]
    block_lines.extend(line for line in world.block(role) if "tick_trace.py" in line)
    for line in block_lines:
        if line.startswith("```") or any(
            marker in line for marker in ("<evento>", "<titulo>", "<mensaje>")
        ):
            continue
        command_line = line.split(" > ", 1)[0]
        tokens = [
            value
            for kind, value in tick_latido._wiring().tokenize(command_line)
            if kind == "word"
        ]
        rendered = []
        for token in tokens:
            for marker, value in values.items():
                token = token.replace(marker, value)
            rendered.append(token)
        expected_views.append(rendered)
    expected_views.append(
        [
            PYTHON,
            f"{ROOT.as_posix()}/scripts/flight/account_cycle.py",
            "reset-watch",
            "--cache",
            "NO_MEDIDO",
            "--thread-id",
            HANDLES[code],
        ]
    )
    assert world.views == expected_views
    assert "DE EVENTO" in world.output
    assert len(world.receipts()) == 1


@pytest.mark.parametrize("role", ("coordinadora", "supervisora"))
def test_231y_y13_tick_dos_puestos(tmp_path, monkeypatch, role: str) -> None:
    """y13-tick: both roles receive the own-script notice and state it."""
    world = Mundo(tmp_path, monkeypatch)
    (world.ops / "own.py").write_text("inventa_cosa.py\n", encoding="utf-8")
    assert world.tick(role) == 1
    assert (
        "AVISO guion-propio A-99 actividad sintetica: ops/own.py | manda activity.md:1"
        in world.output.splitlines()
    )
    assert world.receipts()[-1]["familias"] == {"guion-propio": 1}
    assert world.receipts()[-1]["rc"] == 1
    assert world.tick(role) == 0
    assert world.receipts()[-1]["familias"] == {}
    assert world.receipts()[-1]["rc"] == 0


def test_231y_y13_mapa_real(tmp_path, monkeypatch) -> None:
    """y13-mapa-real: the real activity index exposes A-05 and A-06 programs."""
    real = tick_latido._guiones().indice_actividades
    world = Mundo(tmp_path, monkeypatch)
    module = tick_latido._guiones()
    monkeypatch.setattr(module, "indice_actividades", real)
    (world.ops / "own.py").write_text("registry_ops.py asiento\n", encoding="utf-8")
    assert world.tick("coordinadora") == 1
    assert "AVISO guion-propio A-05" in world.output
    assert "AVISO guion-propio A-06" in world.output


def test_231y_y13_excepcion(tmp_path, monkeypatch) -> None:
    """y13-excepcion: detector failures preserve one receipt with rc 2."""
    world = Mundo(tmp_path, monkeypatch)
    module = tick_latido._guiones()

    def broken(*_args, **_kwargs):
        """Before: detector is called. During: raise a synthetic failure. After: no result exists."""
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(module, "revisa", broken)
    assert world.tick("coordinadora") == 2
    assert "NO_MEDIDO guion-propio" in world.output
    assert len(world.receipts()) == 1
    assert world.receipts()[0]["rc"] == 2


def test_599b_b02a_familias_y_recibo(tmp_path, monkeypatch) -> None:
    """Before: stall emits twelve families and stderr warning. During: run tick. After: exact family map and total."""
    world = Mundo(tmp_path, monkeypatch)
    keys = [
        "co-sin-asentar",
        "fila-sin-archivar-WOT-2026-000a",
        "gasto-presupuesto",
        "git-rebase_head-implantador-088z-202612-10dffe5c",
        "hueco-puestos-tr",
        "hueco-reloj-tr",
        "huerfano-064d72ec06df",
        "im-sin-asentar-IM-7-1",
        "im-sin-asentar-IM-8-1",
        "im-sin-asentar-tope-im",
        "im-tr-parado-IM-8-1",
        "indexador-raiz-sin-excluir",
        "supervisora-puesto-excedido",
        "inventada-nueva-9x",
    ]
    text = (
        "".join(
            f"limitado ({key}, URGENTE): ya\nURGENTE {key} rc_aviso=10\n"
            for key in keys
        )
        + "AVISO: linea sin clave zz\nNO_MEDIDO IM-3 hilo=z\n"
    )
    world.responses["stall"] = (1, text.encode(), b"AVISO por-stderr rc\n", "")
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {
        "co-sin-asentar": 1,
        "fila-sin-archivar": 1,
        "gasto-presupuesto": 1,
        "git-rebase_head-implantador": 1,
        "hueco-puestos-tr": 1,
        "hueco-reloj-tr": 1,
        "huerfano": 1,
        "im-sin-asentar": 2,
        "im-sin-asentar-tope-im": 1,
        "im-tr-parado": 1,
        "indexador-raiz-sin-excluir": 1,
        "supervisora-puesto-excedido": 1,
        "inventada-nueva": 1,
        "por-stderr": 1,
        "sin-clave": 1,
    }
    assert sum(world.receipts()[-1]["familias"].values()) == 16
    for family, count in world.receipts()[-1]["familias"].items():
        assert f"familia {family}: {count}" in world.output
    assert "avisos total: 16" in world.output
    assert "NO_MEDIDO IM-3 hilo=z" in world.output


def test_599b_b02b_stall_lines_complete(tmp_path, monkeypatch) -> None:
    """Before: stall emits status lines and an unkeyed warning. During: run tick. After: every line remains intact."""
    world = Mundo(tmp_path, monkeypatch)
    data = b"ASENTAR IM-1 hilo=x\nESPERA IM-2 hilo=y\nPAUSADA IM-4 hilo=w\nNO_MEDIDO IM-3 hilo=z\nASIENTO 1/3 orden\nCTX_LECTURA code=CO-901 estado=OK tramo=1\nAVISO: linea sin clave\n"
    world.responses["stall"] = (1, data, b"", "")
    assert world.tick() == 1
    for line in data.decode().splitlines():
        assert line in world.output


@pytest.mark.parametrize(
    "key",
    [
        "limitado",
        "limitado-nuevo",
        "quota",
        "resumen",
        "latido-tarea",
        "tick-fuera-de-guion",
        "ctx_tick",
        "familia",
    ],
    ids=[
        "limitado",
        "limitado-nuevo",
        "quota",
        "resumen",
        "latido-tarea",
        "tick-fuera",
        "ctx-tick",
        "familia",
    ],
)
def test_599b_b02d_familias_limitadas(tmp_path, monkeypatch, key) -> None:
    """Before: stall emits one candidate family. During: run tick. After: that family has one exact count."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["stall"] = (1, f"AVISO {key} x\n".encode(), b"", "")
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {key: 1}


@pytest.mark.parametrize(
    "line,family",
    [
        ("AVISO", "sin-clave"),
        ("AVISO El x", "sin-clave"),
        ("AVISO: x", "sin-clave"),
        ("AVISO 9raro x", "sin-clave"),
        ("AVISO huerfano-deadbeefcafe x", "huerfano"),
    ],
    ids=["aviso", "texto", "dos-puntos", "raro", "huerfano"],
)
def test_599b_b02c_familia_exacta(line, family) -> None:
    """Before: one alert line is supplied. During: classify its key. After: family equals contract."""
    assert tick_latido._family(line) == family


@pytest.mark.parametrize(
    "responses,expected",
    [
        ({}, 0),
        ({"self": (0, b"AVISO algo x\n", b"", "")}, 1),
        ({"post_relevo_check": (1, b"x\n", b"", "")}, 1),
        ({"quota_tick": (3, b"QUOTA AVISO\n", b"", "")}, 1),
        ({"stall": (3, b"", b"", "")}, 3),
        ({"stall": (3, b"", b"", ""), "post_relevo_check": (1, b"x\n", b"", "")}, 3),
        ({"stall": (3, b"", b"", ""), "self": (2, b"x\n", b"", "")}, 2),
        ({"scan": (10, b"", b"", "")}, 0),
        ({"scan": (0, b"avisado\n", b"", "")}, 1),
        ({"scan": (2, b"", b"", "")}, 2),
        ({"post_relevo_check": (10, b"", b"", "")}, 1),
        ({"tick_trace": (2, b"", b"", "")}, 2),
        ({"tick_trace": (1, b"", b"", "")}, 1),
        ({"check_roster_matches_acting_thread": (3, b"", b"", "")}, 1),
        ({"self": (None, b"", b"", "tope")}, 2),
        (
            {
                "ctx-CO-900": (
                    0,
                    b"CTX_LECTURA code=CO-900 estado=NO_MEDIDO tramo=0\n",
                    b"",
                    "",
                )
            },
            1,
        ),
        (
            {
                "ctx-CO-901": (
                    0,
                    b"CTX_LECTURA code=CO-901 estado=HITO tramo=9\n",
                    b"",
                    "",
                )
            },
            1,
        ),
    ],
    ids=[f"fila-{i:02}" for i in range(1, 18)],
)
def test_599b_b03_rc_y_recibo(tmp_path, monkeypatch, responses, expected) -> None:
    """Before: one exact response row is configured. During: run tick. After: rc and receipt rc match."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses = responses
    assert world.tick() == expected
    assert world.receipts()[-1]["rc"] == expected


def test_599b_b04a_hueco_no_ejecutable(tmp_path, monkeypatch) -> None:
    """Before: one command has an unresolved angle marker. During: run tick. After: marker is named and skipped."""
    old_motor = tick_latido.MOTOR
    toy = tmp_path / "motor"
    template = toy / "prompts" / "vuelo_pilares_templates"
    template.mkdir(parents=True)
    path = template / "LATIDO_PLANTILLA.md"
    source = (ROOT / "prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    path.write_text(
        source.replace(
            "--backlog {{BACKLOG}}", "--backlog {{BACKLOG}} --x <hueco-raro>", 1
        ),
        encoding="utf-8",
    )
    try:
        monkeypatch.setattr(tick_latido, "MOTOR", toy)
        world = Mundo(tmp_path / "world", monkeypatch, motor=toy, template=path)
        assert world.tick() == 2
        assert "BLOQUE DISTINTO" not in world.output
        assert "NO EJECUTADA" in world.output
        assert "post_relevo_check.py" in world.output
        assert "hueco-raro" in world.output
        assert "post_relevo_check" not in world.keys
        assert len(world.keys) == 10
        file_data = Path(world.receipts()[-1]["salida"]).read_bytes()
        assert b"hueco-raro" in file_data
    finally:
        tick_latido.MOTOR = old_motor


@pytest.mark.parametrize(
    "operator", ["|", ">>", "2>"], ids=["pipe", "append", "stderr"]
)
def test_599b_b04b_operador_no_ejecutable(tmp_path, monkeypatch, operator) -> None:
    """Before: one command has a shell operator. During: run tick. After: operator is named and skipped."""
    old_motor = tick_latido.MOTOR
    toy = tmp_path / "motor"
    template = toy / "prompts" / "vuelo_pilares_templates"
    template.mkdir(parents=True)
    source = (ROOT / "prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    (template / "LATIDO_PLANTILLA.md").write_text(
        source.replace(
            "--backlog {{BACKLOG}}", "--backlog {{BACKLOG}} " + operator + " C:/x", 1
        ),
        encoding="utf-8",
    )
    try:
        monkeypatch.setattr(tick_latido, "MOTOR", toy)
        world = Mundo(
            tmp_path / "world",
            monkeypatch,
            motor=toy,
            template=template / "LATIDO_PLANTILLA.md",
        )
        assert world.tick() == 2
        assert "BLOQUE DISTINTO" not in world.output
        assert "post_relevo_check.py" in world.output
        assert f"operador={operator}" in world.output
        assert operator in world.output
        assert len(world.keys) == 10
        file_data = Path(world.receipts()[-1]["salida"]).read_bytes()
        assert f"operador={operator}".encode() in file_data
    finally:
        tick_latido.MOTOR = old_motor


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b04f_redireccion_no_final(tmp_path, monkeypatch, role) -> None:
    """Before: quota has a trailing argument after its redirect target. During: run. After: the command is skipped without a file side effect."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    good = next(line for line in world.block(role) if "quota_tick.py" in line)
    assert good.endswith("quota_last.txt")
    bad = good + " --z9"
    text = path.read_text(encoding="utf-8")
    assert (
        sum(
            good in line
            for line in text.splitlines()
            if "Marcadores declarados:" not in line
        )
        == 2
    )
    path.write_text(text.replace(good, bad), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    assert world.tick(role) == 2
    assert "NO EJECUTADA" in world.output
    assert "operador=>" in world.output
    assert "quota_tick" not in world.keys
    assert (world.ops / "quota_last.txt").exists() is False
    assert not list(tmp_path.glob("--z9"))


def test_599b_b04c_tope_mata_arbol(tmp_path, monkeypatch) -> None:
    """Before: child creates sleeping descendant. During: execute with one second limit. After: timeout is bounded and stdout survives."""
    monkeypatch.setattr(tick_latido, "TOPE_S", 1)
    pid_file = tmp_path / "nieto.pid"
    acabo = tmp_path / "acabo"
    grandchild_code = (
        f"import pathlib,time; time.sleep(120); pathlib.Path({str(acabo)!r}).touch()"
    )
    code = (
        "import pathlib,subprocess,sys,time;"
        "print('antes',flush=True);"
        f"p=subprocess.Popen([sys.executable,'-c',{grandchild_code!r}]);"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid));"
        "time.sleep(120)"
    )
    topes = vence_tras(
        monkeypatch,
        tick_latido,
        lambda: pid_file.exists() and pid_file.read_text().strip().isdigit(),
    )
    nieto_pid = None
    try:
        rc, stdout, _stderr, reason = tick_latido.ejecuta_orden(
            [sys.executable, "-c", code], os.environ.copy()
        )
        assert rc is None
        assert reason != ""
        assert topes == [1], f"e-03 b04c: topes={topes!r}"
        assert b"antes" in stdout, f"e-05 b04c: {stdout!r}"
        nieto_pid = int(pid_file.read_text())
        if os.name == "nt":
            tasklist = subprocess.run(
                ["tasklist", "/FI", f"PID eq {nieto_pid}", "/NH", "/FO", "CSV"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
            assert f'"{nieto_pid}"' not in tasklist, "e-03 b04c: el nieto sigue vivo"
            assert not acabo.exists(), "e-03 b04c: espero al nieto"
    finally:
        if (
            nieto_pid is None
            and pid_file.exists()
            and pid_file.read_text().strip().isdigit()
        ):
            nieto_pid = int(pid_file.read_text())
        if nieto_pid is not None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(nieto_pid)],
                    check=False,
                    capture_output=True,
                )
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(nieto_pid, 9)


def test_599b_b04d_interprete_inexistente(tmp_path, monkeypatch) -> None:
    """Before: executable path does not exist. During: call ejecuta_orden. After: rc is None and reason names it."""
    rc, _stdout, _stderr, reason = tick_latido.ejecuta_orden(
        ["C:/no/existe/interprete.exe", "x"], os.environ.copy()
    )
    assert rc is None
    assert "interprete.exe" in reason


def test_599b_b04e_self_check_none(tmp_path, monkeypatch) -> None:
    """Before: self check returns execution failure. During: run tick. After: rc two and script plus reason are visible."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["self"] = (None, b"", b"", "motivo-self")
    assert world.tick() == 2
    assert "flight_stall_check" in world.output
    assert "motivo-self" in world.output


@pytest.mark.parametrize(
    "case", ["quitada", "sustituida", "repetida", "evento-relleno"]
)
def test_599b_b05_bloque_distinto(tmp_path, monkeypatch, case) -> None:
    """Before: coordinator block is mutated. During: run one closed mutation. After: mismatch and exact changed text are visible."""
    world = Mundo(tmp_path, monkeypatch)
    line = next(line for line in world.block("coordinadora") if "--self-check" in line)
    if case == "quitada":
        world.edit("coordinadora", line, "")
        esperado, shown = (
            [key for key in ORDER["coordinadora"] if key != "self"],
            "--self-check",
        )
    elif case == "sustituida":
        world.edit("coordinadora", line, "C:/otro/guion.py --z")
        esperado, shown = (
            [key for key in ORDER["coordinadora"] if key != "self"],
            "C:/otro/guion.py",
        )
    elif case == "repetida":
        world.edit("coordinadora", line, line + "\n" + line)
        esperado, shown = ORDER["coordinadora"], "--self-check"
    else:
        world.edit("coordinadora", "--event <evento>", "--event parada-x")
        esperado, shown = ORDER["coordinadora"], "parada-x"
    assert world.tick() == 2
    assert world.keys == esperado
    assert "BLOQUE DISTINTO" in world.output
    assert shown in world.output


@pytest.mark.parametrize(
    "kind",
    ["ops", "extra", "quota-script", "quota-option", "quota-python", "quota-destino"],
    ids=[
        "primera-ops",
        "anadida",
        "cupo-guion",
        "cupo-opcion",
        "cupo-interprete",
        "cupo-destino",
    ],
)
def test_599b_b05_manipulaciones_adicionales(tmp_path, monkeypatch, kind) -> None:
    """Before: coordinator block is canonical. During: mutate one closed line. After: exact matching commands remain."""
    world = Mundo(tmp_path, monkeypatch)
    if kind == "ops":
        old = next(line for line in world.block("coordinadora") if "--ops-dir" in line)
        new = old.replace(world.ops.as_posix(), "C:/otra/ops", 1)
        expected = [key for key in ORDER["coordinadora"] if key != "scan"]
    else:
        old = next(
            line for line in world.block("coordinadora") if "quota_tick.py" in line
        )
        if kind == "extra":
            world.edit_block("coordinadora", old, old + "\n" + old)
            new = old
            expected = ORDER["coordinadora"]
        elif kind == "quota-script":
            new = old.replace("quota_tick.py", "otro_quota.py", 1)
            expected = [key for key in ORDER["coordinadora"] if key != "quota_tick"]
        elif kind == "quota-option":
            new = old.replace("--flight-dir", "--soft 999 --flight-dir", 1)
            expected = [key for key in ORDER["coordinadora"] if key != "quota_tick"]
        elif kind == "quota-python":
            new = old.replace(PYTHON, "C:/otro/python.exe", 1)
            expected = [key for key in ORDER["coordinadora"] if key != "quota_tick"]
        else:
            new = old.replace("quota_last.txt", "otra.txt", 1)
            expected = [key for key in ORDER["coordinadora"] if key != "quota_tick"]
    if kind != "extra":
        world.edit_block("coordinadora", old, new)
    assert world.tick() == 2
    assert world.keys == expected
    assert "BLOQUE DISTINTO" in world.output
    assert new.splitlines()[-1] in world.output


@pytest.mark.parametrize("case", ["media", "primera"])
def test_599b_b05y_linea_ajena_recibo(tmp_path, monkeypatch, case) -> None:
    """Before: one command points to another motor. During: run tick. After: other commands run and receipt records it."""
    world = Mundo(tmp_path, monkeypatch)
    needle = "--self-check" if case == "media" else "--scan"
    missing = "self" if case == "media" else "scan"
    line = next(line for line in world.block("coordinadora") if needle in line)
    world.edit(
        "coordinadora",
        line,
        line.replace(ROOT.as_posix() + "/scripts", "C:/otro/motor/scripts"),
    )
    assert world.tick() == 2
    assert world.keys == [key for key in ORDER["coordinadora"] if key != missing]
    assert "NO EJECUTADA" in world.output
    assert "C:/otro/motor" in world.output
    assert len(world.receipts()) == 1


def test_599b_b05x_otro_motor_y_rol(tmp_path, monkeypatch) -> None:
    """Before: source is from another motor and role. During: run both checks. After: rc two and no command executes."""
    world = Mundo(tmp_path, monkeypatch)
    text = world.latidos["coordinadora"].read_text(encoding="utf-8")
    world.latidos["coordinadora"].write_text(
        text.replace(ROOT.as_posix() + "/scripts", "C:/otro/motor/scripts"),
        encoding="utf-8",
    )
    assert world.tick() == 2
    assert world.views == []
    world.latidos["supervisora"].write_text(
        world.latidos["coordinadora"].read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert world.tick("supervisora") == 2
    assert world.views == []


def test_599b_b06a_bytes_salida_y_fichero(tmp_path, monkeypatch) -> None:
    """Before: child streams contain arbitrary bytes. During: run tick. After: output file and receipt preserve bytes."""
    world = Mundo(tmp_path, monkeypatch)
    stdout, stderr = b"\xff\xfe uno\r\ndos\xc3\xb1\n", b"err\r\n\x00\xfe"
    world.responses["self"] = (0, stdout, stderr, "")
    world.responses["quota_tick"] = (0, b"QUOTA OK \xff\r\n", b"ruido-err", "")
    assert world.tick() == 0
    files = list(world.ops.glob("tick_coordinadora_CO-901_*.txt"))
    assert len(files) == 1
    data = files[0].read_bytes()
    assert stdout in data
    assert stderr in data
    assert b"QUOTA OK \xff\r\n" in data
    assert Path(world.receipts()[-1]["salida"]).name == files[0].name


def test_599b_b06b_cupo_stdout(tmp_path, monkeypatch) -> None:
    """Before: quota has stdout and stderr. During: run tick. After: quota_last contains exact stdout."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["quota_tick"] = (0, b"stdout exact\r\n", b"stderr ignored", "")
    assert world.tick() == 0
    assert (world.ops / "quota_last.txt").read_bytes() == b"stdout exact\r\n"


def test_599b_b06c_cupo_tope_conserva(tmp_path, monkeypatch) -> None:
    """Before: quota_last has prior content and quota times out. During: run tick. After: content remains and rc is two."""
    world = Mundo(tmp_path, monkeypatch)
    (world.ops / "quota_last.txt").write_bytes(b"old quota")
    world.responses["quota_tick"] = (None, b"medio", b"", "tope")
    assert world.tick() == 2
    assert (world.ops / "quota_last.txt").read_bytes() == b"old quota"


def test_599b_b06d_cupo_directorio(tmp_path, monkeypatch) -> None:
    """Before: quota_last is a directory. During: run tick. After: rc two and receipt exists."""
    world = Mundo(tmp_path, monkeypatch)
    (world.ops / "quota_last.txt").mkdir()
    assert world.tick() == 2
    assert len(world.receipts()) == 1


def test_599b_b06e_limpieza_edad(tmp_path, monkeypatch) -> None:
    """Before: outputs have ages eight and six days. During: run tick. After: only eight-day output is deleted."""
    world = Mundo(tmp_path, monkeypatch)
    names = {
        "tick_supervisora_CO-7_20260101T000000_000001.txt": 8,
        "tick_coordinadora_CO-8_20260101T000000_000001.txt": 6,
        "tick_trace.jsonl": 30,
        "tick_canonico_x.txt": 30,
    }
    for name, days in names.items():
        path = world.ops / name
        path.write_text("x", encoding="utf-8")
        os.utime(path, (NOW - days * 86400, NOW - days * 86400))
    world.tick(now=NOW)
    assert (
        world.ops / "tick_supervisora_CO-7_20260101T000000_000001.txt"
    ).exists() is False
    assert (
        world.ops / "tick_coordinadora_CO-8_20260101T000000_000001.txt"
    ).exists() is True
    assert (world.ops / "tick_trace.jsonl").exists() is True
    assert (world.ops / "tick_canonico_x.txt").exists() is True


def test_599b_b06f_fichero_registra_no_ejecutada(tmp_path, monkeypatch) -> None:
    """Before: one block line changes and post_relevo fails. During: run tick. After: file contains line, event, and reason."""
    world = Mundo(tmp_path, monkeypatch)
    line = next(line for line in world.block("coordinadora") if "--self-check" in line)
    changed = line.replace("--self-check", "--self-check --z9")
    world.edit("coordinadora", line, changed)
    world.responses["post_relevo_check"] = (None, b"", b"", "motivo-zz")
    assert world.tick() == 2
    data = Path(world.receipts()[-1]["salida"]).read_bytes()
    assert changed.encode() in data
    assert b"--event <evento>" in data
    assert b"motivo-zz" in data


def test_599b_b07a_mediciones(tmp_path, monkeypatch) -> None:
    """Before: guard and quota return failures. During: run tick. After: trace arguments carry exact measurements."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["check_roster_matches_acting_thread"] = (1, b"no\n", b"", "")
    world.responses["quota_tick"] = (3, b"otra\nQUOTA AVISO | a 9% | b\n", b"", "")
    assert world.tick() == 1
    trace = world.views[world.keys.index("tick_trace")]
    assert trace[trace.index("--guard-rc") + 1] == "1"
    assert trace[trace.index("--quota-rc") + 1] == "3"
    assert trace[trace.index("--quota-summary") + 1] == "QUOTA AVISO | a 9% | b"


def test_599b_b07b_guard_no_medido(tmp_path, monkeypatch) -> None:
    """Before: guard cannot execute. During: run tick. After: guard is unmeasured and quota rc is present."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["check_roster_matches_acting_thread"] = (None, b"", b"", "tope")
    assert world.tick() == 2
    trace = world.views[world.keys.index("tick_trace")]
    assert "--guard-rc" not in trace
    assert any(value.startswith("guard_rc=") for value in trace) is True
    assert "--quota-rc" in trace
    assert trace[trace.index("--unmeasured") + 1] == "guard_rc=guard no medido"


def test_599b_b07c_sin_cupo(tmp_path, monkeypatch) -> None:
    """Before: quota command is absent and trace fails. During: run tick. After: only quota fields are unmeasured."""
    world = Mundo(tmp_path, monkeypatch, cupo=False)
    world.responses["tick_trace"] = (1, b"TICK_TRACE degraded\n", b"", "")
    assert world.tick() == 1
    trace = world.views[world.keys.index("tick_trace")]
    fields = [
        trace[index + 1].split("=")[0]
        for index, value in enumerate(trace)
        if value == "--unmeasured"
    ]
    assert sorted(fields) == ["quota_rc", "quota_summary"]
    assert "--guard-rc" in trace
    assert "--quota-rc" not in trace
    assert "BLOQUE DISTINTO" not in world.output


def test_599b_b07d_sin_cupo_subproceso(tmp_path, monkeypatch) -> None:
    """Before: b07c arguments are captured. During: execute real tick_trace. After: rc is one."""
    world = Mundo(tmp_path, monkeypatch, cupo=False)
    world.responses["tick_trace"] = (1, b"TICK_TRACE degraded\n", b"", "")
    assert world.tick() == 1
    trace = world.views[world.keys.index("tick_trace")]
    result = subprocess.run(
        [sys.executable, "-B", *trace[1:]], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1


def test_599b_b07e_sin_linea_quota(tmp_path, monkeypatch) -> None:
    """Before: quota output has no QUOTA line. During: run tick. After: summary is unmeasured and quota rc is present."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["quota_tick"] = (0, b"nada\n", b"", "")
    assert world.tick() == 0
    trace = world.views[world.keys.index("tick_trace")]
    assert any(value.startswith("quota_summary=") for value in trace) is True
    assert "--quota-summary" not in trace
    assert "--quota-rc" in trace
    assert trace[trace.index("--unmeasured") + 1] == "quota_summary=cupo no medido"


def test_599b_b07f_roster_borrado(tmp_path, monkeypatch) -> None:
    """Before: roster file is absent. During: run tick. After: commands run and receipt is saved."""
    world = Mundo(tmp_path, monkeypatch)
    world.roster.unlink()
    assert world.tick() == 2
    assert world.keys == ORDER["coordinadora"]
    trace = world.views[world.keys.index("tick_trace")]
    assert any(value.startswith("roster_sha12=") for value in trace) is True
    assert "--roster-sha12" not in trace
    assert trace[trace.index("--unmeasured") + 1] == "roster_sha12=roster no medible"
    assert len(world.receipts()) == 1


def test_599b_b08_tick_id_compartido(tmp_path, monkeypatch) -> None:
    """Before: parent has no tick identity. During: run clean tick. After: children share receipt identity."""
    world = Mundo(tmp_path, monkeypatch)
    assert world.tick() == 0
    ids = {env.get("LATIDO_TICK_ID") for env in world.environments}
    assert len(ids) == 1
    assert ids == {world.receipts()[-1]["tick_id"]}
    present = "LATIDO_TICK_ID" in os.environ
    assert not present


@pytest.mark.parametrize("observer", ["coordinadora", "supervisora"])
@pytest.mark.parametrize("watched", ["propio", "otro"])
@pytest.mark.parametrize(
    "case", ["guion", "frase", "ruta", "dos", "ninguna", "deshabilitada", "intervalo"]
)
def test_599b_b09_tarea_por_puesto(
    tmp_path, monkeypatch, observer, watched, case
) -> None:
    """Before: canonical tasks exist. During: mutate one role task in one way. After: exact family warning is recorded."""
    world = Mundo(tmp_path, monkeypatch)
    role = (
        observer
        if watched == "propio"
        else ("supervisora" if observer == "coordinadora" else "coordinadora")
    )
    code = {"coordinadora": "CO-901", "supervisora": "CO-900"}[role]
    handle = HANDLES[code]
    text = world.task_text(role)
    cadence = {"coordinadora": 15, "supervisora": 30}[role]
    if case == "guion":
        world.sql(
            "UPDATE scheduled_tasks SET prompt=? WHERE thread_id=?",
            text.replace("tick_latido.py", "copia.sh"),
            handle,
        )
    elif case == "frase":
        world.sql(
            "UPDATE scheduled_tasks SET prompt=? WHERE thread_id=?",
            text + " Ojo.",
            handle,
        )
    elif case == "ruta":
        world.sql(
            "UPDATE scheduled_tasks SET prompt=? WHERE thread_id=?",
            text.replace(world.latidos[role].name, "LATIDO_CO-899_v1.md"),
            handle,
        )
    elif case == "dos":
        world.task(code, text, cadence)
    elif case == "ninguna":
        world.sql("DELETE FROM scheduled_tasks WHERE thread_id=?", handle)
    elif case == "deshabilitada":
        world.sql("UPDATE scheduled_tasks SET enabled=0 WHERE thread_id=?", handle)
    else:
        world.sql(
            "UPDATE scheduled_tasks SET schedule_json=? WHERE thread_id=?",
            json.dumps({"type": "interval", "everyMs": 60000}),
            handle,
        )
    familia = {
        "guion": "latido-tarea-texto-o-intervalo-distinto"
        if watched == "propio"
        else "latido-tarea-otro-texto-o-intervalo-distinto",
        "frase": "latido-tarea-texto-o-intervalo-distinto"
        if watched == "propio"
        else "latido-tarea-otro-texto-o-intervalo-distinto",
        "ruta": "latido-tarea-texto-o-intervalo-distinto"
        if watched == "propio"
        else "latido-tarea-otro",
        "dos": "latido-tarea-mas-de-una"
        if watched == "propio"
        else "latido-tarea-otro-mas-de-una",
        "ninguna": "latido-tarea-ninguna"
        if watched == "propio"
        else "latido-tarea-otro-ninguna",
        "deshabilitada": "latido-tarea-ninguna"
        if watched == "propio"
        else "latido-tarea-otro-ninguna",
        "intervalo": "latido-tarea-texto-o-intervalo-distinto"
        if watched == "propio"
        else "latido-tarea-otro-texto-o-intervalo-distinto",
    }[case]
    assert world.tick(observer) == 1
    assert world.receipts()[-1]["familias"] == {familia: 1}


@pytest.mark.parametrize("case", ["once", "ajeno-roto", "relevado-deshabilitado"])
def test_599b_b09b_no_cuentan(tmp_path, monkeypatch, case) -> None:
    """Before: one non-counting task variant exists. During: run canonical role. After: no task family is recorded."""
    world = Mundo(tmp_path, monkeypatch)
    if case == "once":
        world.task(
            "CO-901", "x", 1, plan='{"type":"once","runAt":"2027-01-01T00:00:00Z"}'
        )
    elif case == "ajeno-roto":
        world.sql(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
            "foreign",
            "mcp:ajeno",
            "x",
            1,
            "{",
        )
    else:
        world.task("CO-899", "x", 15, enabled=0)
    assert world.tick() == 0
    assert world.receipts()[-1]["familias"] == {}


def test_599b_b09c_tarea_viva_en_relevado(tmp_path, monkeypatch) -> None:
    """Before: a relieved chain task is alive. During: run the tick. After: the live-task family is recorded."""
    world = Mundo(tmp_path, monkeypatch)
    world.task("CO-899", "x", 15)
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {"latido-tarea-viva": 1}


def test_599b_b09c_roster_ya_no_da_el_puesto(tmp_path, monkeypatch) -> None:
    """Before: active roster assigns a different coordinator. During: run the tick. After: task and position families are recorded."""
    world = Mundo(tmp_path, monkeypatch)
    world.write_roster("CO-898", "CO-900")
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {
        "latido-tarea-puesto-distinto": 1,
        "latido-tarea-ninguna": 1,
    }


def test_599b_b09d_sin_t3(tmp_path, monkeypatch) -> None:
    """Before: T3 state is unavailable. During: run tick. After: rc two, NO_MEDIDO, and no new database."""
    world = Mundo(tmp_path, monkeypatch)
    missing = tmp_path / "missing.sqlite"
    monkeypatch.setenv("T3_STATE_DB", str(missing))
    assert world.tick() == 2
    assert "NO_MEDIDO" in world.output
    assert missing.exists() is False


@pytest.mark.parametrize(
    "case", ["sin-tabla", "plan-roto", "plan-cinco", "roster-roto"]
)
def test_599b_b09d_no_medido(tmp_path, monkeypatch, case) -> None:
    """Before: one T3 or roster measurement is malformed. During: run the tick. After: task measurement is unmeasured with rc two."""
    world = Mundo(tmp_path, monkeypatch)
    if case == "sin-tabla":
        world.sql("DROP TABLE scheduled_tasks")
    elif case == "plan-roto":
        world.sql(
            "UPDATE scheduled_tasks SET schedule_json=? WHERE thread_id=?",
            "{",
            HANDLES["CO-900"],
        )
    elif case == "plan-cinco":
        world.sql(
            "UPDATE scheduled_tasks SET schedule_json=? WHERE thread_id=?",
            "5",
            HANDLES["CO-901"],
        )
    else:
        world.roster.write_text("{", encoding="utf-8")
    assert world.tick() == 2
    assert "NO_MEDIDO latido-tarea" in world.output
    assert len(world.receipts()) == 1
    assert world.receipts()[-1]["rc"] == 2


def test_599b_b09e_dos_avisos(tmp_path, monkeypatch) -> None:
    """Before: other task differs and relevant chain task is alive. During: run tick. After: both warnings are visible."""
    world = Mundo(tmp_path, monkeypatch)
    world.sql(
        "UPDATE scheduled_tasks SET prompt=? WHERE thread_id=?",
        "otra cosa",
        HANDLES["CO-900"],
    )
    world.task("CO-899", "x", 15)
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {
        "latido-tarea-otro-texto-distinto": 1,
        "latido-tarea-viva": 1,
    }
    assert "CO-900" in world.output
    assert "CO-899" in world.output


def test_599b_b09e_sin_tarea_otro_un_aviso(tmp_path, monkeypatch) -> None:
    """Before: other task is absent. During: run tick. After: one missing-task family is recorded."""
    world = Mundo(tmp_path, monkeypatch)
    world.sql("DELETE FROM scheduled_tasks WHERE thread_id=?", HANDLES["CO-900"])
    assert world.tick() == 1
    assert world.receipts()[-1]["familias"] == {"latido-tarea-otro-ninguna": 1}


@pytest.mark.parametrize(
    "role,other,cadence",
    [("coordinadora", "supervisora", 30), ("supervisora", "coordinadora", 15)],
    ids=["coordinadora", "supervisora"],
)
def test_599b_b10a_recibo_edad(tmp_path, monkeypatch, role, other, cadence) -> None:
    """Before: other receipt is measured at two boundaries. During: tick at three cadences. After: exact warning boundary."""
    world = Mundo(tmp_path, monkeypatch)
    world.tick(other, now=NOW)
    assert world.tick(role, now=NOW + (cadence * 3 - 1) * 60) == 0
    assert "latido-recibo" not in world.output
    assert world.tick(role, now=NOW + (cadence * 3 + 1) * 60) == 1
    assert "latido-recibo" in world.output


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_599b_b10b_primera_vista(tmp_path, monkeypatch, role) -> None:
    """Before: no other receipt exists. During: tick at first and boundary times. After: exact 0, 0, and 1."""
    world = Mundo(tmp_path, monkeypatch)
    cadence = {"coordinadora": 30, "supervisora": 15}[role]
    assert world.tick(role, now=NOW) == 0
    assert world.tick(role, now=NOW + (cadence * 3 - 1) * 60) == 0
    assert world.tick(role, now=NOW + (cadence * 3 + 1) * 60) == 1


def test_599b_b10c_otro_rol_no_cuenta(tmp_path, monkeypatch) -> None:
    """Before: receipt has same code but other role and is old. During: run role tick. After: receipt warning is emitted."""
    world = Mundo(tmp_path, monkeypatch)
    world.tick("supervisora", now=NOW)
    receipt = world.receipts()[0]
    receipt["rol"], receipt["codigo"], receipt["otro_codigo"] = (
        "coordinadora",
        "CO-900",
        "CO-899",
    )
    (world.ops / "latido_ticks.jsonl").write_text(
        json.dumps(receipt) + "\n", encoding="utf-8"
    )
    assert world.tick("coordinadora", now=NOW + 60) == 0
    assert world.tick("coordinadora", now=NOW + 92 * 60) == 1
    assert "latido-recibo" in world.output


def test_599b_b10d_recibos_rotos(tmp_path, monkeypatch) -> None:
    """Before: one receipt line is broken and ledger can become a directory. During: run both states. After: rc 0 then 2."""
    world = Mundo(tmp_path, monkeypatch)
    assert world.tick() == 0
    receipt = world.receipts()[0]
    path = world.ops / "latido_ticks.jsonl"
    path.write_text("roto\n" + json.dumps(receipt) + "\n", encoding="utf-8")
    assert world.tick() == 0
    path.unlink()
    path.mkdir()
    assert world.tick() == 2


@pytest.mark.parametrize(
    "role", ["coordinadora", "supervisora"], ids=["coordinadora", "supervisora"]
)
def test_599b_b11_programar(tmp_path, monkeypatch, role) -> None:
    """Before: role heartbeat is canonical. During: request program mode. After: exact three lines and no ops files."""
    world = Mundo(tmp_path, monkeypatch)
    before = sorted(path.name for path in world.ops.iterdir())
    assert world.tick(role, extra=("--programar",)) == 0
    code, cadence = ("CO-901", 15) if role == "coordinadora" else ("CO-900", 30)
    assert world.output.splitlines() == [
        f"titulo: Latido {code}",
        "texto: " + world.task_text(role),
        f'intervalo: {{"type":"interval","everyMs":{cadence * 60000}}}',
    ]
    assert sorted(path.name for path in world.ops.iterdir()) == before
    assert re.search(r"Sigue ENTERO.*LATIDO_CO-", world.output) is not None


def test_599b_b11b_programar_texto_en_tarea(tmp_path, monkeypatch) -> None:
    """Before: canonical task text is stored in T3. During: run normal tick. After: task control accepts it."""
    world = Mundo(tmp_path, monkeypatch)
    world.sql("DELETE FROM scheduled_tasks")
    for role in ("coordinadora", "supervisora"):
        assert world.tick(role, extra=("--programar",)) == 0
        lines = world.output.splitlines()
        code = "CO-901" if role == "coordinadora" else "CO-900"
        interval = 900000 if role == "coordinadora" else 1800000
        world.task(code, lines[1][len("texto: ") :], interval // 60000)
    assert world.tick("coordinadora") == 0
    assert world.tick("supervisora") == 0


def test_599b_b12_session_role_arguments(tmp_path, monkeypatch) -> None:
    """Before: both role commands are clean. During: run tick. After: explicit session roles are preserved."""
    world = Mundo(tmp_path, monkeypatch)
    assert world.tick() == 0
    roles = {
        view[view.index("--session-code") + 1]: view[view.index("--role") + 1]
        for view in world.views
        if "--session-code" in view
    }
    assert roles["CO-900"] == "supervisora"
    assert roles["CO-901"] == "coordinadora"


def test_599b_b14_consola_cp1252(tmp_path, monkeypatch) -> None:
    """Before: output console cannot encode an arrow. During: run tick through cp1252. After: rc one and receipt survives."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["stall"] = (
        1,
        "AVISO inventada-x \u2192 \u4e2d\nAVISO: \u2192\n".encode(),
        b"",
        "",
    )
    raw = io.BytesIO()
    console = io.TextIOWrapper(
        raw, encoding="cp1252", errors="strict", write_through=True
    )
    with contextlib.redirect_stdout(console):
        rc = tick_latido.main(
            ["--latido", str(world.latidos["coordinadora"]), "--rol", "coordinadora"],
            ejecuta=world.execute,
            ahora=NOW,
        )
    assert rc == 1
    assert len(world.receipts()) == 1
    assert b"AVISO: \\u2192" in raw.getvalue()


@pytest.mark.parametrize("value", [None, {}], ids=["null", "objeto"])
def test_599b_b09f_cadena_no_lista(tmp_path, monkeypatch, value) -> None:
    """Before: cadena_contexto no es una lista. During: corre el tick. After: no calla el fallo y conserva artefactos."""
    world = Mundo(tmp_path, monkeypatch)
    roster = json.loads(world.roster.read_text(encoding="utf-8"))
    roster["cadena_contexto"] = value
    world.roster.write_text(json.dumps(roster), encoding="utf-8")

    assert world.tick() == 2
    assert "NO_MEDIDO latido-tarea" in world.output
    assert len(world.receipts()) == 1
    assert Path(world.receipts()[-1]["salida"]).read_bytes()


def test_599b_b06g_salida_antes_que_controles(tmp_path, monkeypatch) -> None:
    """Before: el control posterior lanza. During: termina una orden y falla el control. After: la salida ya existe."""
    world = Mundo(tmp_path, monkeypatch)
    monkeypatch.setattr(
        tick_latido,
        "_task_control_engine",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("control roto")),
    )

    assert world.tick() == 2
    files = list(world.ops.glob("tick_coordinadora_CO-901_*.txt"))
    assert len(files) == 1
    assert b"ORDEN" in files[0].read_bytes()


def test_599b_b07g_supervisora_sin_cupo(tmp_path, monkeypatch) -> None:
    """Before: la supervisora no tiene proveedor. During: corre el tick. After: el aviso cuenta y ninguna orden falla."""
    world = Mundo(tmp_path, monkeypatch, cupo=False)

    assert world.tick("supervisora") == 1
    assert "NO_MEDIDO cupo: el latido no trae orden de cupo" in world.output
    assert all(
        not item["estado"].startswith("NO EJECUTADA")
        for item in world.receipts()[-1]["ordenes"]
    )


def test_599b_b07h_roster_borrado_valores(tmp_path, monkeypatch) -> None:
    """Before: no existe roster. During: las mediciones previas siguen llegando a tick_trace. After: no se desplazan a otra opcion."""
    world = Mundo(tmp_path, monkeypatch)
    world.roster.unlink()

    assert world.tick() == 2
    trace = world.views[world.keys.index("tick_trace")]
    assert trace[trace.index("--guard-rc") + 1] == "0"
    assert trace[trace.index("--quota-rc") + 1] == "0"
    assert trace[trace.index("--quota-summary") + 1].startswith("QUOTA OK")


def _mutate_block_line(world: Mundo, role: str, key: str, suffix: str) -> str:
    """Mutate the uniquely identified command line and return its key."""
    lines = [
        line
        for line in world.block(role)
        if "--event" not in line and not line.startswith("```")
    ]
    line = next(line for line in lines if Mundo.key(line.split()) == key)
    world.edit_block(role, line, line + suffix)
    return key


@pytest.mark.parametrize(
    "role,changed",
    [
        *[
            ("coordinadora", key)
            for key in ORDER["coordinadora"]
            if key != "account_cycle"
        ],
        *[
            ("supervisora", key)
            for key in ORDER["supervisora"]
            if key != "account_cycle"
        ],
    ],
)
@pytest.mark.parametrize("suffix", [" --help", " > {tmp}/x.txt"])
def test_599b_b05z_cola(tmp_path, monkeypatch, role, changed, suffix) -> None:
    """Before: one block command is altered. During: run the role tick. After: only it is rejected."""
    world = Mundo(tmp_path, monkeypatch)
    suffix = suffix.format(tmp=tmp_path.as_posix())
    _mutate_block_line(world, role, changed, suffix)

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert changed not in world.keys
    assert world.keys == [key for key in ORDER[role] if key != changed]
    if role == "coordinadora" and changed in {
        "quota_tick",
        "check_roster_matches_acting_thread",
    }:
        assert "tick_trace" in world.keys
    if ">" in suffix:
        assert (tmp_path / "x.txt").exists() is False


_VALUE_MUTATIONS = (
    ("hilo-propio", "--thread-id"),
    ("hilo-otro", "--thread-id"),
    ("codigo-otro", "--session-code"),
    ("rol-guard", "--role"),
    ("latido-otro", "--latido-file"),
    ("backlog", "--backlog"),
    ("ops-dir", "--ops-dir"),
)
_VALUE_CASES = [
    (role, *case)
    for role in ("coordinadora", "supervisora")
    for case in _VALUE_MUTATIONS
    if role == "coordinadora"
    or case[0]
    in {
        "hilo-propio",
        "hilo-otro",
        "codigo-otro",
        "rol-guard",
    }
]


def _replace_option_once(
    world: Mundo, role: str, name: str, option: str
) -> tuple[str, str, str]:
    """Change the named command's exact option value and return old/new/key."""
    own = "CO-901" if role == "coordinadora" else "CO-900"
    other = "CO-900" if role == "coordinadora" else "CO-901"
    keys = {
        "hilo-propio": f"ctx-{own}",
        "hilo-otro": f"ctx-{other}",
        "codigo-otro": f"ctx-{other}",
        "rol-guard": "check_roster_matches_acting_thread",
        "latido-otro": "check_latido_alert_wiring",
        "backlog": "post_relevo_check",
        "ops-dir": "scan",
    }
    key = keys[name]
    line = next(
        line
        for line in world.block(role)
        if option in line
        and re.search(r"\w+\.(?:py|ps1)\b", line)
        and Mundo.key(line.split()) == key
    )
    parts = line.split()
    indexes = [index for index, value in enumerate(parts) if value == option]
    index = indexes[-1] if name == "latido-otro" else indexes[0]
    old = parts[index + 1]
    if name == "hilo-propio":
        replacement = old + "-roto"
    elif name == "hilo-otro":
        replacement = "mcp:launch:foreign"
    elif name == "codigo-otro":
        replacement = "CO-898"
    elif name == "rol-guard":
        replacement = "supervisor" if role == "coordinadora" else "orquestador"
    elif name == "latido-otro":
        replacement = (
            "supervisora=/tmp/foreign.md"
            if role == "coordinadora"
            else "coordinadora=/tmp/foreign.md"
        )
    elif name == "backlog":
        replacement = "backlog-roto.md"
    else:
        replacement = "ops-roto"
    assert replacement != old
    world.edit_block(role, line, line.replace(old, replacement, 1))
    return key, old, replacement


@pytest.mark.parametrize("role,name,option", _VALUE_CASES)
def test_599b_b05z_valor(tmp_path, monkeypatch, role, name, option) -> None:
    """Before: one marker value in the block is changed. During: run the tick. After: the line is rejected."""
    world = Mundo(tmp_path, monkeypatch)
    changed, old, new = _replace_option_once(world, role, name, option)
    assert new != old

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert changed not in world.keys
    assert world.keys == [key for key in ORDER[role] if key != changed]


@pytest.mark.parametrize(
    "foreign", ["copia", "otro-motor", "disfrazado", "linea-de-mas"]
)
@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_cupo_ajeno(tmp_path, monkeypatch, role, foreign) -> None:
    """Before: quota is foreign in one of four forms. During: run. After: only quota is rejected."""
    world = Mundo(tmp_path, monkeypatch)
    good = f"{PYTHON} {ROOT.as_posix()}/scripts/flight/quota_tick.py --flight-dir {tmp_path.as_posix()}"
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    assert (
        sum(
            good in line
            for line in text.splitlines()
            if "Marcadores declarados:" not in line
        )
        == 2
    )
    bad = {
        "copia": f"{PYTHON} C:/otro/copia.py --flight-dir {tmp_path.as_posix()}",
        "otro-motor": f"{PYTHON} C:/otro/scripts/flight/quota_tick.py --flight-dir {tmp_path.as_posix()}",
        "disfrazado": (
            f"{PYTHON} C:/otro/copia.py {ROOT.as_posix()}/scripts/flight/quota_tick.py "
            f"--flight-dir {tmp_path.as_posix()}"
        ),
        "linea-de-mas": f"{PYTHON} C:/otro/copia.py --flight-dir {tmp_path.as_posix()}",
    }[foreign]
    text = text.replace(good, bad)
    if foreign == "linea-de-mas":
        marker = (
            "LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1"
            if role == "supervisora"
            else "LATIDO_TICK_BLOCK_VERSION: 2"
        )
        start = text.index(f"<!-- {marker} -->")
        first = text.index("\n", start) + 1
        text = text[:first] + "x.exe de.mas\n" + text[first:]
    path.write_text(text, encoding="utf-8")

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert all(
        view[1].startswith(ROOT.as_posix() + "/scripts/") for view in world.views
    )
    assert world.keys == [key for key in ORDER[role] if key != "quota_tick"]


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_linea_de_mas(tmp_path, monkeypatch, role) -> None:
    """Before: one extra line precedes the valid block. During: run. After: only that line is rejected."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    marker = (
        "LATIDO_TICK_BLOCK_SUPERVISORA_VERSION: 1"
        if role == "supervisora"
        else "LATIDO_TICK_BLOCK_VERSION: 2"
    )
    start = text.index(f"<!-- {marker} -->")
    first = text.index("\n", start) + 1
    extra = "x.exe de.mas"
    path.write_text(text[:first] + extra + "\n" + text[first:], encoding="utf-8")

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert all(
        view[1].startswith(ROOT.as_posix() + "/scripts/") for view in world.views
    )
    assert extra not in world.keys
    assert world.keys == ORDER[role]


@pytest.mark.parametrize("kind", ["ausente", "repetida", "token-menos"])
@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_cabecera(tmp_path, monkeypatch, role, kind) -> None:
    """Before: the marker header is malformed. During: run. After: no command executes."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    header = next(
        line for line in text.splitlines() if "Marcadores declarados:" in line
    )
    if kind == "ausente":
        text = text.replace(header + "\n", "", 1)
    elif kind == "repetida":
        text = text.replace(header, header + "\n" + header, 1)
    else:
        cadence = "15" if role == "coordinadora" else "30"
        text = text.replace(header, header.replace(f" {cadence} ", " ", 1), 1)
    path.write_text(text, encoding="utf-8")

    assert world.tick(role) == 2
    assert "cabecera de marcadores ilegible" in world.output
    assert world.views == []


@pytest.mark.parametrize(
    "marker,old,new",
    [
        ("{{ID_PROPIO}}", "CO-901", "CO-898"),
        ("{{HILO_PROPIO}}", HANDLES["CO-901"], HANDLES["CO-898"]),
        ("{{ROL_ROSTER}}", "orquestador", "supervisor"),
        ("{{LATIDO_COORDINADORA}}", "LATIDO_CO-901_v1.md", "foreign.md"),
    ],
)
@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_cabecera_valor(
    tmp_path, monkeypatch, role, marker, old, new
) -> None:
    """Before: one header identity marker is changed. During: run. After: that marker is named and nothing runs."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    header_line = next(
        line for line in text.splitlines() if "Marcadores declarados:" in line
    )
    if marker == "{{ID_PROPIO}}":
        old = "CO-901" if role == "coordinadora" else "CO-900"
    elif marker == "{{HILO_PROPIO}}":
        old = HANDLES["CO-901" if role == "coordinadora" else "CO-900"]
    elif marker == "{{ROL_ROSTER}}":
        old = "orquestador" if role == "coordinadora" else "supervisor"
        new = "rol-roto"
    elif marker == "{{LATIDO_COORDINADORA}}":
        if role == "supervisora":
            marker = "{{LATIDO_SUPERVISORA}}"
            old = "LATIDO_CO-900_sup_v1.md"
        else:
            old = "LATIDO_CO-901_v1.md"
    if marker == "{{ROL_ROSTER}}":
        header_line = header_line.replace(f" {old} ", f" {new} ", 1)
    else:
        header_line = header_line.replace(old, new, 1)
    path.write_text(
        text.replace(
            next(
                line for line in text.splitlines() if "Marcadores declarados:" in line
            ),
            header_line,
            1,
        ),
        encoding="utf-8",
    )

    assert world.tick(role) == 2
    assert marker in world.output


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_paso7(tmp_path, monkeypatch, role) -> None:
    """Before: only step 7 disagrees with the header. During: run. After: quota ran and the contradiction remains."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    old = next(line for line in text.splitlines() if "Mide cupo y cuenta con `" in line)
    path.write_text(
        text.replace(old, old.replace("quota_tick.py", "copia.py"), 1), encoding="utf-8"
    )

    assert world.tick(role) == 2
    assert "{{COMANDO_CUPO_OPCIONAL}}" in world.output
    assert "BLOQUE DISTINTO" in world.output
    assert "quota_tick" in world.keys


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05w_clave_del_roster(tmp_path, monkeypatch, role) -> None:
    """Before: el roster usa la clave de coordinacion alternativa. During: renderiza y ejecuta ambos latidos. After: la clave alternativa no rompe el tick."""
    world = Mundo(tmp_path, monkeypatch)
    world.write_roster("CO-901", "CO-900", coordinator_key="coordinadora")
    world.render("coordinadora", 15, True)
    world.render("supervisora", 30, True)

    assert world.tick(role) == 0
    assert "BLOQUE DISTINTO" not in world.output
    assert world.keys == ORDER[role]


def test_599b_b05w_clave_supervisor_en_coordinadora(tmp_path, monkeypatch) -> None:
    """Before: la cabecera y el bloque de la coordinadora declaran supervisor. During: ejecuta el tick. After: la contradiccion de roster queda visible."""
    world = Mundo(tmp_path, monkeypatch)
    world.write_roster("CO-901", "CO-900", coordinator_key="coordinadora")
    world.render("coordinadora", 15, True)
    path = world.latidos["coordinadora"]
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    header_index = next(
        index for index, line in enumerate(lines) if "Marcadores declarados:" in line
    )
    header = lines[header_index]
    header_value = header.rfind(" coordinadora ")
    assert header_value >= 0
    lines[header_index] = (
        header[:header_value]
        + " supervisor "
        + header[header_value + len(" coordinadora ") :]
    )
    block_start = next(
        index
        for index, line in enumerate(lines)
        if "LATIDO_TICK_BLOCK_VERSION: 2" in line
    )
    block_end = next(
        index
        for index in range(block_start + 1, len(lines))
        if "END LATIDO_TICK_BLOCK_VERSION: 2" in lines[index]
    )
    block = "".join(lines[block_start : block_end + 1])
    role_value = block.rfind("--role coordinadora")
    assert role_value >= 0
    block = (
        block[:role_value]
        + "--role supervisor"
        + block[role_value + len("--role coordinadora") :]
    )
    lines[block_start : block_end + 1] = block.splitlines(keepends=True)
    path.write_text("".join(lines), encoding="utf-8")

    assert world.tick("coordinadora") == 2
    assert "{{ROL_ROSTER}}" in world.output


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05w_cupo_dos_espacios(tmp_path, monkeypatch, role) -> None:
    """Before: el comando de cupo tiene dos espacios antes de flight-dir. During: renderiza y ejecuta el tick. After: la comparacion del paso 7 acepta el espaciado."""
    world = Mundo(tmp_path, monkeypatch)
    world.render(role, 15 if role == "coordinadora" else 30, True, cupo_spaces=2)

    assert world.tick(role) == 0
    assert "BLOQUE DISTINTO" not in world.output


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_motor_escrito_distinto(tmp_path, monkeypatch, role) -> None:
    """Before: one block motor path uses different separators. During: run. After: that line is rejected."""
    world = Mundo(tmp_path, monkeypatch)
    motor = ROOT.as_posix()
    changed = "scan" if role == "coordinadora" else "quota_tick"
    line = next(
        line
        for line in world.block(role)
        if re.search(r"\w+\.(?:py|ps1)\b", line) and Mundo.key(line.split()) == changed
    )
    world.edit_block(role, line, line.replace(motor, motor.replace("/", "\\"), 1))

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert changed not in world.keys


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05z_motor_minusculas(tmp_path, monkeypatch, role) -> None:
    """Before: one command spells the motor in lowercase. During: run. After: literal parity rejects it."""
    world = Mundo(tmp_path, monkeypatch)
    motor = ROOT.as_posix()
    lowered = motor.lower()
    if motor == lowered:
        pytest.skip("la ruta del motor ya esta en minusculas")
    changed = "scan" if role == "coordinadora" else "quota_tick"
    line = next(
        line
        for line in world.block(role)
        if re.search(r"\w+\.(?:py|ps1)\b", line) and Mundo.key(line.split()) == changed
    )
    world.edit_block(role, line, line.replace(motor, lowered, 1))

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert changed not in world.keys


def _394f_payload(**changes: object) -> dict[str, object]:
    """Build the complete reset-watch fixture payload.

    Before: optional field overrides are supplied by one test case.
    During: start from all thirteen public reset-watch fields.
    After: return a JSON-compatible dictionary for the fake account_cycle call.
    """
    payload = {
        "resolucion": "ARMAR",
        "medida": "MEDIDO",
        "causa": "sesion_agotada",
        "cuenta": "cuenta-a",
        "ventana_agotada": "5h",
        "reset_esperado_utc": "2026-12-30T04:00:30Z",
        "wake_at_utc": "2026-12-30T04:01:30Z",
        "run_at_propuesto_utc": "2026-12-30T04:01:00Z",
        "ventana_disparo": "5h",
        "once": None,
        "lectura_fresca": True,
        "checked_at_utc": "2026-12-28T00:00:00Z",
        "rc": 10,
    }
    payload.update(changes)
    return payload


def _394f_response(**changes: object) -> tuple[int, bytes, bytes, str]:
    """Create one deterministic rc 10 account_cycle response.

    Before: reset-watch field overrides describe the case.
    During: serialize the complete payload as one stdout line.
    After: return the tuple consumed by Mundo.execute.
    """
    return 10, (json.dumps(_394f_payload(**changes)) + "\n").encode(), b"", ""


def _394f_monitor(tmp_path: Path, spaces: bool) -> Path:
    """Return the requested synthetic monitor path.

    Before: a temporary root is available.
    During: select the normal or spaced account directory.
    After: return the monitor path without creating it.
    """
    return tmp_path / ("mis cuentas" if spaces else "cuentas") / "cc-usage-monitor.ps1"


@pytest.mark.parametrize(
    "role,spaces",
    [
        ("coordinadora", False),
        ("coordinadora", True),
        ("supervisora", False),
        ("supervisora", True),
    ],
    ids=[
        "coordinadora-normal",
        "coordinadora-espacios",
        "supervisora-normal",
        "supervisora-espacios",
    ],
)
def test_394f_orden(tmp_path, monkeypatch, role, spaces) -> None:
    """Before: a heartbeat has a monitor-bearing quota command. During: run it. After: reset-watch is last."""
    world = Mundo(tmp_path, monkeypatch)
    monitor = _394f_monitor(tmp_path, spaces)
    world.render(
        role,
        15 if role == "coordinadora" else 30,
        True,
        cupo_extra=" --monitor "
        + ('"' + monitor.as_posix() + '"' if spaces else monitor.as_posix()),
    )
    world.responses["account_cycle"] = (0, b"ok\n", b"", "")
    rc = world.tick(role)
    assert world.keys.count("account_cycle") == 1, "f-01 veces: " + str(world.keys)
    assert world.keys[-1] == "account_cycle", "f-01 la ultima: " + str(world.keys)
    expected_cache = monitor.with_name("cc-usage-cache.json").as_posix()
    code = "CO-901" if role == "coordinadora" else "CO-900"
    expected = [
        PYTHON,
        ROOT.as_posix() + "/scripts/flight/account_cycle.py",
        "reset-watch",
        "--cache",
        expected_cache,
        "--thread-id",
        HANDLES[code],
    ]
    assert world.views[-1] == expected, "f-01 argumentos: " + str(world.views[-1])
    assert rc == 0, "f-01 rc: " + world.output


@pytest.mark.parametrize(
    "kind",
    ["sin-cupo", "sin-opcion", "sin-valor"],
    ids=["sin-cupo", "sin-opcion", "sin-valor"],
)
def test_394f_sin_monitor(tmp_path, monkeypatch, kind) -> None:
    """Before: the quota monitor is absent or malformed. During: run the tick. After: reset-watch reports NO_MEDIDO."""
    world = Mundo(tmp_path, monkeypatch)
    if kind == "sin-cupo":
        world.render("coordinadora", 15, False)
    elif kind == "sin-valor":
        world.render("coordinadora", 15, True, cupo_extra=" --monitor")
    else:
        world.render("coordinadora", 15, True, cupo_extra="")
    world.responses["account_cycle"] = (9, b'{"resolucion":"NO_MEDIDO"}\n', b"", "")
    rc = world.tick()
    caches = [
        view[view.index("--cache") + 1]
        for view in world.views
        if world.key(view) == "account_cycle"
    ]
    assert caches == ["NO_MEDIDO"], "f-02 cache: " + str(caches)
    assert rc == 1, "f-02 rc: " + world.output


@pytest.mark.parametrize(
    "role,resolucion,hora,ventana,task_id,spaces",
    [
        ("coordinadora", "ARMAR", "2026-12-30T04:01:00Z", "5h", None, False),
        (
            "coordinadora",
            "REARMAR",
            "2027-01-02T09:31:00.500000Z",
            "semanal",
            "tarea-vieja-7",
            True,
        ),
        ("supervisora", "ARMAR", "2026-12-30T04:01:00Z", "5h", None, False),
        (
            "supervisora",
            "REARMAR",
            "2027-01-02T09:31:00.500000Z",
            "semanal",
            "tarea-vieja-7",
            True,
        ),
    ],
    ids=[
        "coordinadora-ARMAR",
        "coordinadora-REARMAR",
        "supervisora-ARMAR",
        "supervisora-REARMAR",
    ],
)
def test_394f_tarea(
    tmp_path, monkeypatch, role, resolucion, hora, ventana, task_id, spaces
) -> None:
    """Before: reset-watch returns a valid ARMAR or REARMAR payload. During: run the tick. After: exact task lines exist."""
    world = Mundo(tmp_path, monkeypatch)
    monitor = _394f_monitor(tmp_path, spaces)
    world.render(
        role,
        15 if role == "coordinadora" else 30,
        True,
        cupo_extra=" --monitor "
        + ('"' + monitor.as_posix() + '"' if spaces else monitor.as_posix()),
    )
    world.responses["account_cycle"] = _394f_response(
        resolucion=resolucion,
        run_at_propuesto_utc=hora,
        ventana_disparo=ventana,
        once=None if task_id is None else {"task_id": task_id},
    )
    assert world.tick(role) == 1, "f-03 rc: " + world.output
    assert (
        world.output.splitlines().count("AVISO latido-reset " + resolucion + " " + hora)
        == 1
    ), "f-03 aviso: " + world.output
    lines = [
        line
        for line in world.output.splitlines()
        if line.startswith("TAREA latido-reset ")
    ]
    assert len(lines) == 1 and lines[0].isascii(), "f-03 veces: " + str(lines)
    task = json.loads(lines[0][len("TAREA latido-reset ") :])
    code = "CO-901" if role == "coordinadora" else "CO-900"
    assert task["titulo"] == "latido-reset " + code + " " + ventana, (
        "f-03 titulo: " + str(task["titulo"])
    )
    cache = monitor.with_name("cc-usage-cache.json").as_posix()
    monitor_text = '"' + monitor.as_posix() + '"' if spaces else monitor.as_posix()
    cache_text = '"' + cache + '"' if spaces else cache
    quota_header = (
        f"{PYTHON} {ROOT.as_posix()}/scripts/flight/quota_tick.py "
        f"--flight-dir {world.flight.as_posix()} --monitor {monitor_text} > "
        f"{world.ops.as_posix()}/quota_last.txt"
    )
    command_text = (
        f"{PYTHON} {ROOT.as_posix()}/scripts/flight/account_cycle.py reset-watch "
        f"--cache {cache_text} --thread-id {HANDLES[code]}"
    )
    bt = chr(96)
    expected_prompt = (
        f"Latido de reset de {bt}{code}{bt}, {bt}{role}{bt} del vuelo {bt}vuelo-j{bt}. Si el roster ya no te da este puesto, "
        f"borra esta tarea y para. Primero mide el cupo: {bt}{quota_header}{bt}. Despues ejecuta: {bt}{command_text}{bt} --disparo {bt}{ventana}{bt} --despertar {bt}{hora}{bt}. "
        "Si la salida dice MOVER, pasa a la cuenta que nombra, entre turnos, los IM y TR claude que esten en la de refugio; "
        "si no hay ninguno, no hagas nada. Si dice ARMAR, REARMAR o NO_MEDIDO y trae run_at_propuesto_utc, programa esta misma tarea "
        "para esa hora y cambia en este texto la ventana y la hora por las de la salida. En cualquier otro caso, nada mas."
    )
    assert task["prompt"] == expected_prompt, "f-03 prompt: " + task["prompt"]
    assert task == {
        "titulo": task["titulo"],
        "tipo": "once",
        "runAt": hora,
        "task_id": task_id,
        "prompt": task["prompt"],
    }, "f-03 tarea: " + str(task)


@pytest.mark.parametrize(
    "case,response,expected_rc,expected_lines",
    [
        ("rc0", (0, b'{"resolucion":"NINGUNA"}\n', b"", ""), 0, 0),
        ("rc9", (9, b'{"resolucion":"NO_MEDIDO"}\n', b"", ""), 1, 0),
        ("rc10-json-roto", (10, b'{"resolucion": "ARMAR"\n', b"", ""), 1, 1),
        ("rc10-sin-hora", _394f_response(run_at_propuesto_utc=None), 1, 1),
        ("rc2", (2, b"", b"error de uso", ""), 2, 0),
        ("sin-rc", (None, b"", b"", "tope"), 2, 0),
        ("rc10-sin-ventana", _394f_response(ventana_disparo=None), 1, 1),
        (
            "rc10-lista",
            (10, ("[" + json.dumps(_394f_payload()) + "]\n").encode(), b"", ""),
            1,
            1,
        ),
        ("rc10-mover", _394f_response(resolucion="MOVER"), 1, 1),
        (
            "rc10-rearmar-sin-once",
            _394f_response(resolucion="REARMAR", once=None),
            1,
            1,
        ),
        (
            "rc10-json-en-stderr",
            (10, b"", json.dumps(_394f_payload()).encode(), ""),
            1,
            1,
        ),
    ],
    ids=[
        "rc0",
        "rc9",
        "rc10-json-roto",
        "rc10-sin-hora",
        "rc2",
        "sin-rc",
        "rc10-sin-ventana",
        "rc10-lista",
        "rc10-mover",
        "rc10-rearmar-sin-once",
        "rc10-json-en-stderr",
    ],
)
def test_394f_rc(
    tmp_path, monkeypatch, case, response, expected_rc, expected_lines
) -> None:
    """Before: account_cycle returns one rc variant. During: run the coordinator tick. After: rc and warning policy are exact."""
    world = Mundo(tmp_path, monkeypatch)
    monitor = _394f_monitor(tmp_path, False)
    world.render(
        "coordinadora", 15, True, cupo_extra=" --monitor " + monitor.as_posix()
    )
    world.responses["account_cycle"] = response
    rc = world.tick()
    assert world.keys.count("account_cycle") == 1, "f-04 orden: " + str(world.keys)
    assert rc == expected_rc, "f-04 rc: " + world.output
    assert (
        world.output.splitlines().count("NO_MEDIDO latido-reset salida no esperada")
        == expected_lines
    ), "f-04 no esperada: " + world.output
    assert not any(
        line.startswith(("TAREA latido-reset", "AVISO latido-reset"))
        for line in world.output.splitlines()
    ), "f-04 sin tarea: " + world.output


def test_394f_registro(tmp_path, monkeypatch) -> None:
    """Before: account_cycle returns NO_MEDIDO. During: run the coordinator tick. After: txt, receipt and screen retain it."""
    world = Mundo(tmp_path, monkeypatch)
    world.responses["account_cycle"] = (9, b'{"resolucion":"NO_MEDIDO"}\n', b"", "")
    world.tick()
    receipt = world.receipts()[-1]
    data = Path(receipt["salida"]).read_text(encoding="utf-8")
    assert (
        sum(
            line.startswith("ORDEN ")
            and " reset-watch " in line
            and line.endswith(" rc=9")
            for line in data.splitlines()
        )
        == 1
    ), "f-05 fichero: " + data
    assert [
        item for item in receipt["ordenes"] if item["nombre"] == "account_cycle.py"
    ] == [{"nombre": "account_cycle.py", "estado": "ejecutada", "rc": 9}], (
        "f-05 recibo: " + str(receipt["ordenes"])
    )
    assert any(
        line.startswith("account_cycle.py rc 9 ") for line in world.output.splitlines()
    ), "f-05 pantalla: " + world.output


def _394f_cabecera_ajena(world: Mundo) -> None:
    """Replace only the coordinator header thread while preserving step zero.

    Before: the coordinator heartbeat has a canonical header and identity.
    During: change the first header occurrence of the own thread value.
    After: the identity parser still reports the original step-zero thread.
    """
    path = world.latidos["coordinadora"]
    text = path.read_text(encoding="utf-8")
    header = next(
        line
        for line in text.splitlines(keepends=True)
        if "Marcadores declarados:" in line
    )
    needle = "{{HILO_PROPIO}}" if "{{HILO_PROPIO}}" in header else HANDLES["CO-901"]
    changed = header.replace(needle, "mcp:launch:otro-hilo", 1)
    assert changed != header
    path.write_text(text.replace(header, changed, 1), encoding="utf-8")
    identity = tick_latido._identity(path.read_text(encoding="utf-8"), "coordinadora")
    assert identity["hilo"] == HANDLES["CO-901"]


def test_394f_hilo_distinto(tmp_path, monkeypatch) -> None:
    """Before: the header thread differs from step zero. During: run a valid REARMAR response. After: the mismatch is explicit and rc two."""
    world = Mundo(tmp_path, monkeypatch)
    monitor = _394f_monitor(tmp_path, False)
    world.render(
        "coordinadora", 15, True, cupo_extra=" --monitor " + monitor.as_posix()
    )
    _394f_cabecera_ajena(world)
    world.responses["account_cycle"] = _394f_response(
        resolucion="REARMAR",
        run_at_propuesto_utc="2027-01-02T09:31:00.500000Z",
        ventana_disparo="semanal",
        once={"task_id": "tarea-vieja-7"},
    )
    rc = world.tick()
    threads = [
        view[view.index("--thread-id") + 1]
        for view in world.views
        if world.key(view) == "account_cycle"
    ]
    assert threads == [HANDLES["CO-901"]], "f-01 paso cero: " + str(threads)
    assert not any(
        line.startswith(("TAREA latido-reset", "AVISO latido-reset"))
        for line in world.output.splitlines()
    ), "f-01 sin tarea: " + world.output
    assert (
        world.output.splitlines().count(
            "NO_MEDIDO latido-reset hilo distinto en la cabecera"
        )
        == 1
    ), "f-01 lo dice: " + world.output
    assert rc == 2, "f-01 rc 2: " + world.output


def test_394f_plantilla(tmp_path, monkeypatch) -> None:
    """Before: the engine template has the new step-seven sentence. During: inspect both rendered roles. After: the sentence is present once."""
    template = (ROOT / "prompts/vuelo_pilares_templates/LATIDO_PLANTILLA.md").read_text(
        encoding="utf-8"
    )
    phrase = (
        "Si el tick saca "
        + chr(96)
        + "TAREA latido-reset"
        + chr(96)
        + ", crea o cambia esa tarea puntual en este hilo con su titulo, hora y texto literales; "
        + "no uses los bloques LATIDO_RESET. Al relevar, la saliente borra la suya. Fondo: "
        + "\u00abAviso programado de retorno de cuenta\u00bb, "
        + chr(96)
        + "docs/protocol/ciclo_cuentas_madre_hija.md"
        + chr(96)
        + "."
    )
    assert template.count(phrase) == 1, "f-06 frase: " + str(template.count(phrase))
    assert "asegura el aviso puntual" not in template, "f-06 vieja: " + template
    world = Mundo(tmp_path, monkeypatch)
    for role in ("coordinadora", "supervisora"):
        rendered = world.latidos[role].read_text(encoding="utf-8")
        assert rendered.count(phrase) == 1, "f-06 puestos: " + role


def _394f_filas(world: Mundo) -> list[tuple]:
    """Read all synthetic scheduled-task rows without changing the database.

    Before: `world` owns the temporary SQLite store.
    During: query rows in stable task-id order and close the connection.
    After: return the complete row snapshot.
    """
    connection = sqlite3.connect(world.db)
    result = connection.execute(
        "SELECT * FROM scheduled_tasks ORDER BY task_id"
    ).fetchall()
    connection.close()
    return result


def test_394f_t3_intacto(tmp_path, monkeypatch) -> None:
    """Before: scheduled_tasks is captured. During: ARMAR and REARMAR ticks run. After: the control stays green also without the change and rows remain identical."""
    world = Mundo(tmp_path, monkeypatch)
    before = _394f_filas(world)
    for role in ("coordinadora", "supervisora"):
        world.responses["account_cycle"] = _394f_response()
        world.tick(role)
        world.responses["account_cycle"] = _394f_response(
            resolucion="REARMAR",
            ventana_disparo="semanal",
            run_at_propuesto_utc="2027-01-02T09:31:00.500000Z",
            once={"task_id": "tarea-vieja-7"},
        )
        world.tick(role)
    assert _394f_filas(world) == before, "f-03 t3: SQLite rows changed"


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b05x2_latido_entero_de_otro_motor(tmp_path, monkeypatch, role) -> None:
    """Before: every motor path in the heartbeat names another motor. During: run. After: no command executes."""
    world = Mundo(tmp_path, monkeypatch)
    path = world.latidos[role]
    text = path.read_text(encoding="utf-8")
    motor = ROOT.as_posix()
    text = text.replace(motor + "/scripts", "C:/otro/motor/scripts")
    header_lines = [
        line
        for line in text.splitlines(keepends=True)
        if "Marcadores declarados:" in line
    ]
    assert len(header_lines) == 1
    header = header_lines[0]
    assert header.count(f" {motor} ") == 1
    text = text.replace(header, header.replace(f" {motor} ", " C:/otro/motor ", 1), 1)
    path.write_text(text, encoding="utf-8")

    assert world.tick(role) == 2
    assert "BLOQUE DISTINTO" in world.output
    assert world.views == []


def _ejecuta_tick_como_proceso(
    tmp_path: Path, *args: str
) -> subprocess.CompletedProcess:
    """Before: args describe an isolated CLI invocation. During: run the script from tmp_path. After: return decoded process output."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "flight" / "tick_latido.py"), *args],
        capture_output=True,
        timeout=60,
        cwd=tmp_path,
    )
    result.stdout = result.stdout.decode(errors="replace")
    result.stderr = result.stderr.decode(errors="replace")
    return result


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b15_proceso_programar(tmp_path, monkeypatch, role) -> None:
    """Before: Mundo has a canonical coordinadora heartbeat. During: invoke --programar as a process. After: output and operations remain canonical."""
    world = Mundo(tmp_path, monkeypatch)
    before = sorted(path.name for path in world.ops.iterdir())
    code, cadence = ("CO-901", 15) if role == "coordinadora" else ("CO-900", 30)
    result = _ejecuta_tick_como_proceso(
        tmp_path,
        "--latido",
        str(world.latidos[role]),
        "--rol",
        role,
        "--programar",
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        f"titulo: Latido {code}",
        "texto: " + world.task_text(role),
        f'intervalo: {{"type":"interval","everyMs":{cadence * 60000}}}',
    ]
    assert result.stderr == ""
    assert sorted(path.name for path in world.ops.iterdir()) == before


@pytest.mark.parametrize("role", ["coordinadora", "supervisora"])
def test_599b_b15_proceso_latido_inexistente(tmp_path, monkeypatch, role) -> None:
    """Before: the requested heartbeat path is absent. During: invoke the process. After: the CLI reports the contract error."""
    Mundo(tmp_path, monkeypatch)
    result = _ejecuta_tick_como_proceso(
        tmp_path, "--latido", str(tmp_path / "no_existe.md"), "--rol", role
    )
    assert result.returncode == 2
    assert "TICK_LATIDO_ROTO" in result.stdout


def test_599b_b15_proceso_sin_argumentos(tmp_path) -> None:
    """Before: no CLI arguments are supplied. During: invoke the process. After: argparse returns its own error code."""
    result = _ejecuta_tick_como_proceso(tmp_path)
    assert result.returncode == 2
    assert "--latido" in result.stderr


def test_195b_p09_tick_pendiente(tmp_path, monkeypatch) -> None:
    """El tick coordinador muestra CI pendiente y guarda su estado."""
    real = tick_latido._ci().revisa
    world = Mundo(tmp_path, monkeypatch)
    seen = []

    def doble(orden):
        seen.append(orden)
        if orden[0] == "git":
            if "rev-parse" in orden:
                sha = "a" if orden[2] == str(tick_latido.MOTOR) else "d"
                return 0, sha * 40 + "\n"
            return 0, "https://github.com/x/repo.git\n"
        if orden[0:3] == ["gh", "run", "list"]:
            return 0, "[]"
        return 0, ""

    monkeypatch.setattr(
        tick_latido._ci(),
        "revisa",
        lambda *args: real(*args, corre=doble),
    )

    rc = world.tick()
    vio = repr((rc, world.output))

    assert rc == 1, vio
    assert "PENDIENTE ci motor" in world.output, vio
    assert "PENDIENTE ci destino" in world.output, vio
    assert (world.flight / "ci_publicado.json").exists(), vio
    assert world.receipts()[-1]["rc"] == 1, vio
    assert any(orden[:3] == ["git", "-C", str(tick_latido.MOTOR)] for orden in seen), (
        vio
    )


def test_195b_p09_tick_revienta(tmp_path, monkeypatch) -> None:
    """Un fallo del control CI no detiene el tick y deja recibo con rc uno."""
    world = Mundo(tmp_path, monkeypatch)

    def revienta(*_args, **_kwargs):
        raise RuntimeError("fallo sintetico")

    monkeypatch.setattr(tick_latido._ci(), "revisa", revienta)

    rc = world.tick()
    vio = repr((rc, world.output))

    assert rc == 1, vio
    assert "NO_MEDIDO ci: RuntimeError: fallo sintetico" in world.output, vio
    assert world.receipts()[-1]["rc"] == 1, vio


def test_195b_p09_tick_supervisora(tmp_path, monkeypatch) -> None:
    """La supervisora no llama al control CI ni crea su estado."""
    real = tick_latido._ci().revisa
    world = Mundo(tmp_path, monkeypatch)
    llamadas = []

    def doble(orden):
        llamadas.append(orden)
        return 0, ""

    monkeypatch.setattr(
        tick_latido._ci(),
        "revisa",
        lambda *args: real(*args, corre=doble),
    )

    rc = world.tick("supervisora")
    vio = repr((rc, world.output))

    assert rc == 0, vio
    assert not llamadas, vio
    assert not (world.flight / "ci_publicado.json").exists(), vio
    assert "ci motor" not in world.output and "CI motor" not in world.output, vio


def _etapa_p43(monkeypatch, etapa: str, desde: float = 0.0) -> None:
    """Before: el modulo de la ventana esta cargado. During: fija su etapa. After: el tick la lee."""
    modulo = tick_latido._ventana()
    monkeypatch.setattr(
        modulo, "mira", lambda *_args: modulo.Ventana(etapa, desde), raising=True
    )


def _pon(world: Mundo, code: str, enabled: int, minutes: int) -> str:
    """Before: hay un latido de ese puesto. During: cambia su estado. After: devuelve su id."""
    world.sql(
        "UPDATE scheduled_tasks SET enabled=?, schedule_json=? WHERE thread_id=?",
        enabled,
        json.dumps({"type": "interval", "everyMs": minutes * 60000}),
        HANDLES[code],
    )
    connection = sqlite3.connect(world.db)
    row = connection.execute(
        "SELECT task_id FROM scheduled_tasks WHERE thread_id=?", (HANDLES[code],)
    ).fetchone()
    connection.close()
    return row[0]


def _ordenes(world: Mundo) -> dict[str, dict]:
    """Before: ha corrido un tick. During: lee las llamadas de sus avisos. After: por familia."""
    return {
        line.split()[1]: json.loads(line.split(" schedule_task ", 1)[1])
        for line in world.output.splitlines()
        if " schedule_task " in line
    }


@pytest.mark.parametrize("etapa", ["ensayo", "suite"])
def test_236d_en_la_ventana_sobra_la_supervisora(tmp_path, monkeypatch, etapa) -> None:
    """Before: ventana abierta y los dos como siempre. During: tick. After: pausar una, espaciar la otra; hecho, calla."""
    world = Mundo(tmp_path, monkeypatch)
    _etapa_p43(monkeypatch, etapa)
    propia, otra = _pon(world, "CO-901", 1, 15), _pon(world, "CO-900", 1, 30)
    assert world.tick() == 1
    assert _ordenes(world) == {
        "latido-tarea-texto-o-intervalo-distinto": {
            "scheduledTaskId": propia,
            "enabled": True,
            "schedule": {"type": "interval", "everyMs": 1800000},
        },
        "latido-tarea-otro-sobra": {"scheduledTaskId": otra, "enabled": False},
    }
    assert world.tick("supervisora") == 1
    assert _ordenes(world)["latido-tarea-sobra"] == {
        "scheduledTaskId": otra,
        "enabled": False,
    }

    _pon(world, "CO-901", 1, 30)
    _pon(world, "CO-900", 0, 30)
    world.clear_receipts()
    assert world.tick() == 0
    assert world.tick(now=NOW + 5 * 3600) == 0
    assert world.receipts()[-1]["familias"] == {}
    assert f"P43 {etapa}" in world.output


def test_236d_esperando_el_push_sobran_los_dos(tmp_path, monkeypatch) -> None:
    """Before: suite acabada, sin publicar. During: tick de la activa. After: pausar tambien el suyo."""
    world = Mundo(tmp_path, monkeypatch)
    _etapa_p43(monkeypatch, "espera")
    propia = _pon(world, "CO-901", 1, 30)
    _pon(world, "CO-900", 0, 30)
    assert world.tick() == 1
    assert _ordenes(world) == {
        "latido-tarea-sobra": {"scheduledTaskId": propia, "enabled": False}
    }


def test_236d_en_la_ventana_sobra_el_de_otra_sesion(tmp_path, monkeypatch) -> None:
    """Before: ventana abierta y una IM con latido. During: tick. After: lo nombra; ni otro vuelo ni una tarea que solo lo menciona."""
    world = Mundo(tmp_path, monkeypatch)
    _etapa_p43(monkeypatch, "suite")
    _pon(world, "CO-901", 1, 30)
    _pon(world, "CO-900", 0, 30)
    plan = json.dumps({"type": "interval", "everyMs": 600000})
    textos = {
        "im": "LATIDO de IM-1 del vuelo-j.",
        "ajena": "Latido de IM-1 del vuelo-k.",
        "larga": "Latido de IM-1 del vuelo-j2.",
        "prefijo": "Latido de IM-1 del otro-vuelo-j.",
        "mencion": "Mira si acabo la suite del vuelo-j.",
    }
    for name, texto in textos.items():
        world.sql(
            "INSERT INTO scheduled_tasks VALUES (?,?,?,?,?)",
            f"task-{name}",
            f"mcp:{name}",
            texto,
            1,
            plan,
        )
    assert world.tick() == 1
    assert _ordenes(world) == {
        "latido-tarea-ajena-sobra": {"scheduledTaskId": "task-im", "enabled": False}
    }


@pytest.mark.parametrize("etapa", ["cerrada", "roja"])
def test_236d_fuera_de_la_ventana_falta_el_que_sigue_en_pausa(
    tmp_path, monkeypatch, etapa
) -> None:
    """Before: ventana cerrada y todo como en ella. During: tick. After: reactivar y volver a 15; hecho, calla."""
    world = Mundo(tmp_path, monkeypatch)
    world.tick("supervisora")
    ahora = NOW + 5 * 3600
    _etapa_p43(monkeypatch, etapa, ahora - 60)
    propia, otra = _pon(world, "CO-901", 1, 30), _pon(world, "CO-900", 0, 30)
    assert world.tick(now=ahora) == 1
    assert _ordenes(world) == {
        "latido-tarea-texto-o-intervalo-distinto": {
            "scheduledTaskId": propia,
            "enabled": True,
            "schedule": {"type": "interval", "everyMs": 900000},
        },
        "latido-tarea-otro-ninguna": {"scheduledTaskId": otra, "enabled": True},
    }
    _pon(world, "CO-901", 1, 15)
    _pon(world, "CO-900", 1, 30)
    assert world.tick(now=ahora) == 0
    assert world.receipts()[-1]["familias"] == {}
    assert world.tick(now=ahora + 2 * 3600) == 1
    assert "latido-recibo CO-900" in world.output


def test_236d_el_tick_mide_la_ventana_de_verdad(tmp_path, monkeypatch) -> None:
    """Before: un corte ilegible y luego una base sin ids. During: tick sin dobles. After: lo dice y sigue como fuera."""
    world = Mundo(tmp_path, monkeypatch)
    corte = world.flight / "diseno" / "tr1" / "corte" / "corte_sha.txt"
    corte.parent.mkdir(parents=True)
    corte.write_text("a medias", encoding="utf-8")
    assert world.tick() == 1
    assert "NO_MEDIDO latido-p43 ValueError" in world.output
    assert world.receipts()[-1]["familias"] == {}

    corte.unlink()
    world.sql("ALTER TABLE scheduled_tasks DROP COLUMN task_id")
    assert world.tick() == 1
    assert "NO_MEDIDO latido-p43 tareas" in world.output
