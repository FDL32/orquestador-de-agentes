"""WOT-2026-184r: a destination with its own team dispatches only models of the motor's panel."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import install_agent_system as ias  # noqa: E402


DELEGATE, LAUNCH, CONFIGURE = (
    f"mcp__t3-code__{name}"
    for name in ("delegate_task", "t3_thread_launch", "t3_thread_configure")
)
PANEL = json.loads((ROOT / ".agent/config/agents.json").read_text(encoding="utf-8"))
SONNET = PANEL["asignaciones"]["co_destino"]["candidatos"][0]["model"]
OPUS = PANEL["asignaciones"]["im.revisor"]["candidatos"][0]["model"]
HAIKU = "claude-haiku-5-5"
SWAPS = {
    old: new
    for old, new in PANEL["modelos_en_destinos"].items()
    if not old.startswith("_")
}
REVISOR = SWAPS.get(OPUS, OPUS)
BACKENDS = PANEL["ensemble_registry"]["backend_keys"]


def _active_model_outside_ladders(
    puestos: tuple[str, ...], table: dict[str, str] | None
) -> str:
    """Return the alphabetically first active model outside the given ladders and table."""
    ladder_models = {
        item.get("model") or BACKENDS[item["backend_key"]]["model"]
        for puesto in puestos
        for item in PANEL["asignaciones"][puesto]["candidatos"]
    }
    table_models = set(table or {}) | set((table or {}).values())
    available = sorted(
        entry["model"]
        for entry in BACKENDS.values()
        if entry.get("status") == "active"
        and entry.get("model")
        and entry["model"] not in ladder_models | table_models
    )
    assert available, "no active model remains outside the requested ladders and table"
    return available[0]


MOTOR_FILES = (
    ".claude/settings.json",
    ".agent/config/agents.json",
    ".agent/hooks/guard_bash_env_dump.py",
    ".agent/hooks/guard_model_level.py",
    "scripts/check_loop_execution.py",
    "scripts/flight/resolver_asignacion.py",
    "scripts/flight/tope_carpetas.py",
)
TITLE = "CO-LLM-3 · coordinadora de Toy"


def _team(tmp_path: Path, destinos: object = None) -> Path:
    """Build a toy destination, linked to a copy of this motor that is in no flight."""
    destination, workspace = tmp_path / "Toy", tmp_path / "vuelo"
    motor = _copy_motor(tmp_path / "motor")
    for root in (destination, workspace):
        (root / ".agent" / "config").mkdir(parents=True)
    rows = (
        [{"proyecto": "Toy", "siglas": "LLM"}, {"proyecto": "Otro", "siglas": "OTR"}]
        if destinos is None
        else destinos
    )
    (workspace / ".agent/config/destinos_con_equipo.json").write_text(
        json.dumps({"destinos": rows}), encoding="utf-8"
    )
    link = {
        "motor_root": str(motor),
        "motor_checkout": str(motor),
        "destination_root": str(destination),
        "motor_workspace_root": str(workspace),
    }
    (destination / ".agent/config/motor_destination_link.json").write_text(
        json.dumps(link), encoding="utf-8-sig"
    )
    return destination


def _copy_motor(motor: Path) -> Path:
    """Copy the files of this motor that the guard reads."""
    for name in MOTOR_FILES:
        (motor / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, motor / name)
    return motor


def _own_table(team: Path, motor: Path, table: object, premium: str = "") -> Path:
    """Link a destination to a copy of this motor with its own table and premium model."""
    panel = {**copy.deepcopy(PANEL), "modelos_en_destinos": table}
    for entry in panel["ensemble_registry"]["backend_keys"].values():
        if entry["status"] == "active":
            entry["nivel"] = "premium" if entry.get("model") == premium else "medio"
    (_copy_motor(motor) / ".agent/config/agents.json").write_text(
        json.dumps(panel), encoding="utf-8"
    )
    link = team / ".agent/config/motor_destination_link.json"
    data = json.loads(link.read_text(encoding="utf-8-sig"))
    link.write_text(json.dumps({**data, "motor_root": str(motor)}), encoding="utf-8")
    return team


def _commands(root: Path) -> dict[str, list[str]]:
    """Return the PreToolUse commands of a destination by matcher."""
    data = json.loads((root / ".claude/settings.json").read_text(encoding="utf-8"))
    return {
        entry["matcher"]: [hook["command"] for hook in entry["hooks"]]
        for entry in data["hooks"]["PreToolUse"]
    }


def _run(
    root: Path, tool: str, tool_input: dict, **extra: str
) -> subprocess.CompletedProcess[str]:
    """Run the installed command as Claude Code does, without the flight's environment."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("FLIGHT_DIR", "AGENT_MOTOR_ROOT", "AGENT_PROJECT_ROOT")
    }
    env.update({"PYTHONUTF8": "1", **extra})
    return subprocess.run(  # noqa: S602
        _commands(root)[tool][0],
        input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=root,
        env=env,
        shell=True,
    )


def _delegate(puesto: str | None, model: str, autor: str = "codex") -> dict:
    """Build a delegate_task input with its cell header, or without it."""
    head = f"CELDA puesto={puesto} familia_autor={autor}\n" if puesto else ""
    backend = "claudeAgent" if model.startswith("claude") else "codex"
    return {
        "task": head + "haz esto",
        "target": {"providerInstanceId": backend, "model": model},
    }


def _launch(puesto: str, model: str, title: str, effort: str | None = "medium") -> dict:
    """Build a t3_thread_launch input."""
    selection = {"instanceId": "claudeAgent", "model": model}
    if effort:
        selection["options"] = [{"id": "effort", "value": effort}]
    return {
        "message": f"CELDA puesto={puesto} familia_autor=claude\narranca",
        "title": title,
        "modelSelection": selection,
    }


def _check(
    tag: str, result: subprocess.CompletedProcess[str], text: str | None
) -> None:
    """Expect a pass when ``text`` is ``None``, or a rejection that says ``text``."""
    want = 0 if text is None else 2
    seen = (
        f"{tag}: rc {result.returncode}, quiero {want}, con {text!r}: {result.stderr}"
    )
    assert result.returncode == want, seen
    assert text is None or text in result.stderr, f"{seen} | sin el texto"


def _installed(tmp_path: Path) -> Path:
    """Build a toy destination with a team and its installed settings."""
    destination = _team(tmp_path)
    assert ias.propagate_managed_claude_hooks(destination) is True, "r-01: no instala"
    return destination


def test_184r_installer_adds_the_guard_only_to_a_team(tmp_path: Path) -> None:
    """r-01: both guards for a destination of the list, none for the others; idempotent."""
    team = _installed(tmp_path / "a")
    commands = _commands(team)
    wanted = {
        "Bash": "guard_bash_env_dump.py",
        "Write|Edit|MultiEdit": "claude_guard_entry.py",
        **dict.fromkeys((DELEGATE, LAUNCH, CONFIGURE), "guard_model_level.py"),
    }
    assert set(commands) == set(wanted), f"r-01: herramientas {sorted(commands)}"
    for name, script in wanted.items():
        assert script in commands[name][0], f"r-01: {name} sin {script}"
    before = (team / ".claude/settings.json").read_bytes()
    assert ias.propagate_managed_claude_hooks(team) is True, "r-01: no repite"
    after = (team / ".claude/settings.json").read_bytes()
    assert after == before, "r-01: repetirlo cambia el fichero"

    other = _team(tmp_path / "b", [{"proyecto": "Otro", "siglas": "OTR"}])
    assert ias.propagate_managed_claude_hooks(other) is True, "r-01: no instala a otro"
    found = sorted(_commands(other))
    assert found == ["Write|Edit|MultiEdit"], f"r-01: a un destino sin equipo {found}"


def test_184r_installer_keeps_own_hooks_and_the_write_guard(tmp_path: Path) -> None:
    """r-01: a hook the destination had on a dispatch tool stays, after the guard."""
    team = _team(tmp_path)
    settings = team / ".claude/settings.json"
    settings.parent.mkdir()
    own = {"type": "command", "command": "echo propio"}
    settings.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": DELEGATE, "hooks": [own]}]}}),
        encoding="utf-8",
    )
    assert ias.propagate_managed_claude_hooks(team) is True, "r-01: no instala"
    commands = _commands(team)
    mine = commands.get(DELEGATE, [""])
    assert "guard_model_level.py" in mine[0], f"r-01: no va delante: {mine}"
    assert mine[1:] == ["echo propio"], f"r-01: el gancho propio no sigue: {mine}"
    write = commands["Write|Edit|MultiEdit"]
    assert len(write) == 1, f"r-01: mezclado con el de escritura: {write}"


@pytest.mark.parametrize(
    "rows",
    [
        [{"proyecto": "Toy"}],
        [{"proyecto": "Toy", "siglas": "llm"}],
        [{"proyecto": "Toy", "siglas": "LLM"}, {"proyecto": "toy", "siglas": "OTR"}],
        "Toy",
    ],
    ids=[
        "sin_siglas",
        "siglas_minusculas",
        "repetido",
        "no_es_lista",
    ],
)
def test_184r_a_bad_list_stops_installer_and_dispatch(tmp_path: Path, rows) -> None:
    """r-05: with a list that cannot be trusted nothing is written and nothing is launched."""
    team = _team(tmp_path, rows)
    done = ias.propagate_managed_claude_hooks(team)
    written = (team / ".claude/settings.json").exists()
    assert (done, written) == (False, False), "r-05: instala con la lista mala"
    good = _installed(tmp_path / "good")
    shutil.copytree(good / ".claude", team / ".claude")
    result = _run(team, DELEGATE, _delegate("im.revisor", REVISOR))
    _check("r-05", result, "destinos_con_equipo.json")


def test_184r_panel_models_pass_and_the_rest_do_not(tmp_path: Path) -> None:
    """r-02: every rung, once replaced, is good; anything else, no header or no model is not."""
    team = _installed(tmp_path)
    builder = PANEL["asignaciones"]["im.subagentes"]["candidatos"]
    claude = [item["model"] for item in builder if item.get("familia") == "claude"]
    assert len(set(claude)) > 1, "r-02: el panel ya no da dos peldaños que probar"
    for model in dict.fromkeys(SWAPS.get(name, name) for name in claude):
        _check("r-02", _run(team, DELEGATE, _delegate("im.subagentes", model)), None)
    for bad, text in (
        (_delegate("im.subagentes", "claude-inventado"), "no pertenece a la escalera"),
        (_delegate("inventado", OPUS), "no pertenece a la escalera"),
        (_delegate(None, OPUS), "cabecera CELDA ausente"),
        ({"task": "CELDA puesto=im.revisor familia_autor=codex"}, "modelo explicito"),
    ):
        _check("r-02", _run(team, DELEGATE, bad), text)


def test_184r_a_reviewer_is_not_of_the_authors_family(tmp_path: Path) -> None:
    """r-03: the same model reviews codex and not claude; an unknown author is rejected."""
    team = _installed(tmp_path)
    _check("r-03", _run(team, DELEGATE, _delegate("im.revisor", REVISOR)), None)
    for author, text in (("claude", "familia del autor"), ("nadie", "no verificable")):
        result = _run(team, DELEGATE, _delegate("im.revisor", REVISOR, author))
        _check(f"r-03 {author}", result, text)


@pytest.mark.parametrize(
    ("tool_input", "text"),
    [
        (_launch("co_destino", SONNET, TITLE), None),
        (_launch("co_destino", HAIKU, TITLE), "no pertenece a la escalera"),
        (_launch("co_destino", SONNET, TITLE, "high"), "effort=medium"),
        (_launch("co_destino", SONNET, TITLE, None), "effort=medium"),
        (_launch("co_destino", SONNET, "IM-LLM-3 · x"), "CO-<siglas>-n"),
        (_launch("co_destino", SONNET, "CO-OTR-3 · x"), "OTR no estan"),
        (_launch("co", OPUS, TITLE), "puesto=co_destino"),
        (_launch("supervisora", OPUS, TITLE), "puesto=co_destino"),
        (_launch("im.builder", SONNET, "IM-LLM-3 · x"), "no pertenece a la escalera"),
    ],
    ids=[
        "bien",
        "otro_modelo",
        "esfuerzo_alto",
        "sin_esfuerzo",
        "otro_titulo",
        "otras_siglas",
        "co",
        "supervisora",
        "builder",
    ],
)
def test_184r_co_destino_takes_model_effort_and_title(
    tmp_path: Path, tool_input, text
) -> None:
    """r-04: the post co_destino takes the model and effort of the panel and its own title."""
    _check("r-04", _run(_installed(tmp_path), LAUNCH, tool_input), text)


def test_184r_co_destino_is_not_a_child_and_configure_does_not_open_it(
    tmp_path: Path,
) -> None:
    """r-04: delegate_task cannot open it; changing a thread follows the replaced ladder."""
    team = _installed(tmp_path)
    child = {**_delegate("co_destino", SONNET), "title": TITLE}
    child["modelSelection"] = {"model": SONNET, "options": {"effort": "medium"}}
    _check("r-04 hijo", _run(team, DELEGATE, child), "solo para abrir un hilo")
    _own_table(team, tmp_path / "motor", {OPUS: HAIKU})
    outside_ladders = tuple(
        puesto
        for puesto in PANEL["asignaciones"]
        if puesto not in {"co", "co_destino", "supervisora"}
    )
    outside_model = _active_model_outside_ladders(outside_ladders, {OPUS: HAIKU})
    chosen = {"modelSelection": {"instanceId": "claudeAgent", "model": OPUS}}
    for model, text in (
        (OPUS, f"usa {HAIKU}"),
        (outside_model, "no pertenece"),
        (HAIKU, None),
    ):
        chosen["modelSelection"]["model"] = model
        _check(f"r-04 cambiar a {model}", _run(team, CONFIGURE, chosen), text)
    _check("r-04 sin modelo", _run(team, CONFIGURE, {"threadId": "x"}), None)
    empty = _run(team, CONFIGURE, {"modelSelection": {}})
    _check("r-04 modelo vacio", empty, "modelo explicito")


@pytest.mark.parametrize("puesto", ["im.revisor", "tr.triador", "lentes_p34"])
def test_184r_withdrawn_models_are_replaced(tmp_path: Path, puesto: str) -> None:
    """r-09: a model the user withdrew is rejected naming the one to use, which is good."""
    names = [
        item.get("model") or BACKENDS[item["backend_key"]]["model"]
        for item in PANEL["asignaciones"][puesto]["candidatos"]
    ]
    old = next(name for name in names if name.startswith("claude") and name != HAIKU)
    team = _own_table(_installed(tmp_path), tmp_path / "motor", {old: HAIKU})
    retired = _run(team, DELEGATE, _delegate(puesto, old))
    _check("r-09 retirado", retired, f"lanza {HAIKU}")
    _check("r-09 sustituto", _run(team, DELEGATE, _delegate(puesto, HAIKU)), None)


@pytest.mark.parametrize(
    ("table", "model", "text"),
    [
        ({}, OPUS, None),
        ({"_nota": "x", OPUS: HAIKU}, HAIKU, None),
        ({OPUS: HAIKU}, None, "no pertenece a la escalera"),
        (None, REVISOR, "sin la tabla"),
        ({OPUS: "claude-inventado"}, REVISOR, "no es un modelo activo"),
        ({OPUS: None}, REVISOR, "no es un modelo activo"),
        ({OPUS: SONNET, SONNET: HAIKU}, HAIKU, "esta retirado a su vez"),
        ({"claude-opus-5.6": HAIKU}, OPUS, "no esta en el registro"),
    ],
    ids=[
        "vacia",
        "nota",
        "sin_el_otro",
        "sin_tabla",
        "inventado",
        "nulo",
        "cadena",
        "clave_mala",
    ],
)
def test_184r_the_table_lives_in_the_motor(tmp_path: Path, table, model, text) -> None:
    """r-10: one line in the motor's file changes it; a table in doubt stops the launch."""
    team = _own_table(_installed(tmp_path), tmp_path / "motor", table)
    if model is None:
        model = _active_model_outside_ladders(("im.revisor",), table)
    _check("r-10", _run(team, DELEGATE, _delegate("im.revisor", model)), text)


def test_184x_the_table_does_not_reach_the_coordinator(tmp_path: Path) -> None:
    """r-11: co_destino uses its own row instead of the destination replacement table."""
    table = {SONNET: HAIKU}
    team = _own_table(_installed(tmp_path), tmp_path / "motor", table)
    for model, text in ((SONNET, None), (HAIKU, "no pertenece a la escalera")):
        _check(
            "r-11",
            _run(team, LAUNCH, _launch("co_destino", model, TITLE)),
            text,
        )


def test_184r_only_a_premium_model_asks_for_an_order(tmp_path: Path) -> None:
    """r-02: every message that offers a premium model says it needs the user's order."""
    note = "(premium: solo con orden del usuario)"
    premium, other = (
        BACKENDS[item["backend_key"]]["model"]
        for item in PANEL["asignaciones"]["tr.subagentes"]["candidatos"][:2]
    )
    team = _own_table(_installed(tmp_path), tmp_path / "motor", {}, premium)
    for model, marked in ((premium, True), (other, False)):
        result = _run(team, DELEGATE, _delegate("tr.subagentes", model))
        _check("r-02 premium", result, None)
        assert (note in result.stdout) is marked, f"r-02: aviso mal puesto en {model}"
    chosen = {"modelSelection": {"instanceId": "x", "model": "claude-inventado"}}
    for tool, tool_input in (
        (DELEGATE, _delegate("tr.subagentes", "claude-inventado")),
        (CONFIGURE, chosen),
    ):
        result = _run(team, tool, tool_input)
        _check("r-02 premium", result, f"{premium} {note}")
        assert result.stderr.count(note) == 1, f"r-02: de mas: {result.stderr}"


def test_184r_a_team_cannot_print_its_environment(tmp_path: Path) -> None:
    """r-07: the installed command stops a full dump and lets the rest through."""
    team = _installed(tmp_path)
    assert "Bash" in _commands(team), "r-07: sin el control de claves"
    _check("r-07", _run(team, "Bash", {"command": "printenv"}), "")
    _check("r-07", _run(team, "Bash", {"command": "git status"}), None)


def test_184r_a_destination_without_team_is_judged_as_before(tmp_path: Path) -> None:
    """r-06: with the guard put by hand, the old out-of-flight rule still answers."""
    good = _installed(tmp_path / "good")
    other = _team(tmp_path / "other", [{"proyecto": "Otro", "siglas": "OTR"}])
    shutil.copytree(good / ".claude", other / ".claude")
    shutil.copy(ROOT / ".agent/config/agents.json", other / ".agent/config/agents.json")
    _check("r-06", _run(other, DELEGATE, _delegate(None, OPUS)), None)


def test_184r_a_flight_of_the_motor_does_not_cover_a_team(tmp_path: Path) -> None:
    """r-02: a team linked to a motor in flight is still judged by its own rule."""
    team = _installed(tmp_path)
    flight = tmp_path / "vuelo/.agent/runtime/flight/v"
    flight.mkdir(parents=True)
    env = {"FLIGHT_DIR": str(flight)}
    header = _run(team, DELEGATE, _delegate("co", OPUS), **env)
    _check("r-02 vuelo ajeno", header, "puesto=co_destino")


def test_184r_a_bad_list_does_not_stop_the_flight_of_the_motor(tmp_path: Path) -> None:
    """r-05: the repository that holds the flight launches as always, whatever the list says."""
    good = _installed(tmp_path / "good")
    _team(tmp_path, "Toy")
    home = tmp_path / "vuelo"
    flight = home / ".agent/runtime/flight/v"
    flight.mkdir(parents=True)
    shutil.copytree(good / ".claude", home / ".claude")
    link = ".agent/config/motor_destination_link.json"
    data = json.loads((tmp_path / "Toy" / link).read_text(encoding="utf-8-sig"))
    data["destination_root"] = str(home)
    (home / link).write_text(json.dumps(data), encoding="utf-8")
    builder = PANEL["asignaciones"]["im.builder"]["candidatos"][0]["backend_key"]
    tool_input = _delegate("im.builder", BACKENDS[builder]["model"])
    result = _run(home, DELEGATE, tool_input, FLIGHT_DIR=str(flight))
    _check("r-05 vuelo propio", result, None)


@pytest.mark.parametrize(
    ("title", "effort", "text"),
    [
        (TITLE, "medium", None),
        ("CO-480 · coordinadora activa", "medium", "CO-<siglas>-n"),
        ("CO-XYZ-1 · otra", "medium", "XYZ no estan"),
        (TITLE, "high", "effort=medium"),
    ],
    ids=[
        "vuelo_bien",
        "vuelo_motor",
        "vuelo_siglas",
        "vuelo_esfuerzo",
    ],
)
def test_184r_the_motor_opens_it_only_for_a_listed_destination(
    tmp_path: Path, title: str, effort: str, text: str | None
) -> None:
    """r-04: inside the flight of the motor, the post is not a way to a cheaper coordinator."""
    _team(tmp_path)
    flight = tmp_path / "vuelo/.agent/runtime/flight/v"
    flight.mkdir(parents=True)
    motor = _copy_motor(tmp_path / "motor")
    tool_input = _launch("co_destino", SONNET, title, effort)
    env = {"FLIGHT_DIR": str(flight), "AGENT_MOTOR_ROOT": str(ROOT)}
    _check("r-04 vuelo", _run(motor, LAUNCH, tool_input, **env), text)
