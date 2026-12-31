from __future__ import annotations

import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.test_resolver_asignacion import panel_con_sonnet_200b


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
AGENTS = ROOT / ".agent" / "config" / "agents.json"
RESOLVER = ROOT / "scripts" / "flight" / "resolver_asignacion.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
DELEGATE = "mcp__t3-code__delegate_task"
LAUNCH = "mcp__t3-code__t3_thread_launch"
CONFIGURE = "mcp__t3-code__t3_thread_configure"
FAMILY_REMEDY = (
    "la lente claude-sonnet-5-6 es de la familia del revisor: escribe la cabecera "
    "CELDA puesto=lentes_p34 familia_autor=codex celda=im "
    "revisor=claude-opus-5-6, donde claude-opus-5-6 es el modelo con el que "
    "corre de verdad la sesion que revisa (la celda pidio claude-opus-5-6)"
)


def _expected_lens_pair(document, author_family):
    """Resuelve la pareja vigente mediante el resolvedor productivo."""
    from scripts.flight import resolver_asignacion as resolver

    assignments = document["asignaciones"]
    backend_keys = document["ensemble_registry"]["backend_keys"]
    reviewer = resolver.resolve(
        assignments,
        "im.revisor",
        backend_keys,
        excluir_familias=(author_family,),
    )
    panel = resolver.resolve_panel_lentes_p34(
        assignments,
        backend_keys,
        author_family,
        reviewer["info"]["familia"],
        celda="im",
    )
    return [
        f"{panel[role]['info']['backend']}|{panel[role]['info']['model']}"
        for role in ("revision_1", "revision_2")
    ]


def _command(tool_name: str) -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == tool_name:
            return group["hooks"][0]["command"]
    raise AssertionError(f"missing matcher: {tool_name}")


def _run(payload: dict, cwd: Path, tool_name: str, env: dict | None = None):
    return subprocess.run(  # noqa: S602
        _command(tool_name),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        shell=True,
    )


def _candidate_payload(candidate: dict, backend_keys: dict) -> tuple[str, dict]:
    code = candidate.get("backend_key") or candidate.get("registro_backend_key")
    entry = backend_keys.get(code) if code else None
    model = candidate.get("model") or (entry or {}).get("model")
    instance = (
        candidate.get("providerInstanceId")
        or candidate.get("instanceId")
        or ((entry or {}).get("backend") + "_roster" if entry else "")
    )
    assert isinstance(model, str) and model
    if candidate.get("tipo") == "t3_session":
        return LAUNCH, {
            "tool_name": LAUNCH,
            "tool_input": {"modelSelection": {"instanceId": instance, "model": model}},
        }
    return DELEGATE, {
        "tool_name": DELEGATE,
        "tool_input": {"target": {"providerInstanceId": instance, "model": model}},
    }


def _declared_model(puesto: str) -> str:
    """Return the model declared by the first candidate in the panel."""
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    return config["asignaciones"][puesto]["candidatos"][0]["model"]


def test_roster_candidates_all_pass_real_hook(tmp_path):
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    backend_keys = config["ensemble_registry"]["backend_keys"]
    state = tmp_path / "toy.sqlite"
    _229x_store(state)
    results = []
    rejected_paid = []
    for puesto, data in config["asignaciones"].items():
        for candidate in data["candidatos"]:
            tool_name, payload = _candidate_payload(candidate, backend_keys)
            result = _run(
                payload,
                ROOT,
                tool_name,
                env={
                    **os.environ,
                    "FLIGHT_DIR": str(tmp_path / "no-existe"),
                    "T3_STATE_DB": str(state),
                },
            )
            results.append((puesto, candidate, result))
            if _229x_solo_consulta_de_pago(candidate, config):
                rejected_paid.append((candidate, result))
    assert all(
        result.returncode == 2
        and "acceso-externo-pago" in result.stdout + result.stderr
        for _candidate, result in rejected_paid
    ), "x-08 sin cabecera: rc/stderr=" + repr(rejected_paid)
    rejected = [
        (candidate, result.returncode, result.stdout, result.stderr)
        for _puesto, candidate, result in results
        if result.returncode != 0 and not _229x_solo_consulta_de_pago(candidate, config)
    ]
    assert rejected == []


def _229x_solo_consulta_de_pago(candidato, config):
    """Before: candidato and config come from the panel.
    During: checks active external payment entries and whether another post declares the key.
    After: returns true only for a paid candidate declared solely by consultation.
    """
    key = candidato.get("backend_key") or candidato.get("registro_backend_key")
    entry = config["ensemble_registry"]["backend_keys"].get(key, {})
    if entry.get("status") != "active" or entry.get("acceso") != "externo_pago":
        return False
    declarations = [
        name
        for name, data in config["asignaciones"].items()
        if any(
            (item.get("backend_key") or item.get("registro_backend_key")) == key
            for item in data.get("candidatos", [])
        )
    ]
    return declarations == ["bucle_consulta"]


def _real_topology(tmp_path: Path, flight_id: str):
    principal = tmp_path / "principal"
    worktree = tmp_path / f"wt_{flight_id}"
    destination = tmp_path / "D"
    (principal / ".git").mkdir(parents=True)
    (principal / ".claude").mkdir()
    (principal / ".agent" / "config").mkdir(parents=True)
    (principal / ".agent" / "hooks").mkdir(parents=True)
    shutil.copy2(HOOK, principal / ".agent" / "hooks" / "guard_model_level.py")
    (principal / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "tope_carpetas.py",
        principal / "scripts" / "flight" / "tope_carpetas.py",
    )
    (principal / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    (principal / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    (principal / ".agent" / "config" / "motor_workspace.txt").write_text(
        "D\n", encoding="utf-8"
    )
    (destination / ".agent" / "runtime" / "flight" / flight_id).mkdir(parents=True)
    (
        destination / ".agent" / "runtime" / "flight" / flight_id / "flight_roster.json"
    ).write_text("{}", encoding="utf-8")
    worktree.mkdir()
    shutil.copy2(
        principal / ".claude" / "settings.json", worktree / ".claude.settings.json"
    )
    shutil.copy2(HOOK, worktree / ".guard_model_level.py")
    (worktree / ".git").write_text(
        f"gitdir: {principal / '.git' / 'worktrees' / worktree.name}\n",
        encoding="utf-8",
    )
    gitdir = principal / ".git" / "worktrees" / worktree.name
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text(
        f"ref: refs/heads/flight/{flight_id}", encoding="utf-8"
    )
    (principal / "bus").mkdir()
    shutil.copy2(
        ROOT / "bus" / "paired_destination.py",
        principal / "bus" / "paired_destination.py",
    )
    (worktree / ".claude").mkdir()
    shutil.copy2(
        principal / ".claude" / "settings.json", worktree / ".claude" / "settings.json"
    )
    (worktree / ".agent" / "hooks").mkdir(parents=True)
    shutil.copy2(HOOK, worktree / ".agent" / "hooks" / "guard_model_level.py")
    (worktree / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "tope_carpetas.py",
        worktree / "scripts" / "flight" / "tope_carpetas.py",
    )
    return principal, worktree, destination


def test_flight_branch_worktree_rejects_missing_cell_metadata(tmp_path):
    _, worktree, _ = _real_topology(tmp_path, "vuelo-1")
    payload = {"tool_name": LAUNCH, "tool_input": {}}
    result = _run(payload, worktree, LAUNCH)
    assert result.returncode == 2


def test_principal_main_branch_rejects_missing_dispatch_model(tmp_path):
    principal, _, _ = _real_topology(tmp_path, "vuelo-1")
    payload = {"tool_name": LAUNCH, "tool_input": {}}
    result = _run(payload, principal, LAUNCH)
    assert result.returncode == 2
    assert "modelo explicito ausente" in result.stdout + result.stderr


def test_two_flight_branches_resolve_their_own_rosters(tmp_path):
    principal, first, destination = _real_topology(tmp_path, "vuelo-1")
    second = tmp_path / "wt_vuelo-2"
    second.mkdir()
    (second / ".git").write_text(
        f"gitdir: {principal / '.git' / 'worktrees' / 'wt_vuelo-2'}\n",
        encoding="utf-8",
    )
    gitdir = principal / ".git" / "worktrees" / "wt_vuelo-2"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/flight/vuelo-2", encoding="utf-8")
    (destination / ".agent" / "runtime" / "flight" / "vuelo-2").mkdir()
    (
        destination / ".agent" / "runtime" / "flight" / "vuelo-2" / "flight_roster.json"
    ).write_text("{}")
    spec = importlib.util.spec_from_file_location("guard_topology_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._flight_from_root(first).name == "vuelo-1"
    assert module._flight_from_root(second).name == "vuelo-2"


def test_flight_dir_override_is_opt_in_for_direct_resolver(tmp_path, monkeypatch):
    """The model-level shortcut remains defaulted on but is bypassable."""
    principal, _worktree, _destination = _real_topology(tmp_path, "vuelo-1")
    fake_flight = tmp_path / "existing-flight-dir"
    fake_flight.mkdir()
    spec = importlib.util.spec_from_file_location("guard_override_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("FLIGHT_DIR", str(fake_flight))
    assert module._flight_from_root(principal) == fake_flight.resolve()
    assert module._flight_from_root(principal, honor_flight_dir_env=False) is None


def test_destino_cwd_uses_registered_motor_worktree_and_ignores_destino_agents(
    tmp_path, monkeypatch
):
    """m-03: cwd=D delegates registry and flight resolution to motor checkout."""
    principal, worktree, destino = _real_topology(tmp_path, "vuelo-cwd-d")
    flight_destination = destino / ".agent" / "runtime" / "flight" / "vuelo-cwd-d"
    (worktree / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(AGENTS, worktree / ".agent" / "config" / "agents.json")
    (destino / ".claude").mkdir(parents=True, exist_ok=True)
    (destino / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / ".claude" / "settings.json", destino / ".claude" / "settings.json"
    )
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_checkout": str(worktree.resolve()),
                "motor_root": str(principal.resolve()),
            }
        ),
        encoding="utf-8",
    )
    (destino / ".agent" / "config" / "agents.json").write_text(
        "{ this is deliberately invalid destino state", encoding="utf-8"
    )
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "claudeAgent",
                "model": _declared_model("co"),
            },
            "title": "CELDA puesto=co familia_autor=ninguna",
        },
    }
    monkeypatch.delenv("FLIGHT_DIR", raising=False)
    from_worktree = _run(payload, worktree, LAUNCH)
    from_destino = _run(payload, destino, LAUNCH)
    assert from_worktree.returncode == from_destino.returncode
    assert from_worktree.stdout == from_destino.stdout
    assert from_worktree.stderr == from_destino.stderr
    assert from_destino.returncode == 2
    assert "agents.json no carga" not in from_destino.stderr
    assert flight_destination.exists()
    assert principal.exists()


@pytest.mark.parametrize("link_payload", [None, {"motor_root": "missing"}])
def test_destino_without_valid_motor_link_keeps_current_inactive_behavior(
    tmp_path, link_payload
):
    """Negative: absent or unusable links do not invent a flight registry root."""
    _principal, _worktree, destino = _real_topology(tmp_path, "vuelo-no-link")
    (destino / ".claude").mkdir(parents=True, exist_ok=True)
    (destino / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / ".claude" / "settings.json", destino / ".claude" / "settings.json"
    )
    if link_payload is not None:
        (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
            json.dumps(link_payload), encoding="utf-8"
        )
    result = _run({"tool_name": LAUNCH, "tool_input": {}}, destino, LAUNCH)
    assert result.returncode == 2


def test_destino_cwd_mutant_without_effective_motor_root_changes_verdict(
    tmp_path, monkeypatch, capsys
):
    """Mutation: returning D unchanged makes the C-3 probe diverge from W."""
    _principal, worktree, destino = _real_topology(tmp_path, "vuelo-mutant")
    (worktree / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(AGENTS, worktree / ".agent" / "config" / "agents.json")
    (destino / ".claude").mkdir(parents=True, exist_ok=True)
    (destino / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / ".claude" / "settings.json", destino / ".claude" / "settings.json"
    )
    (destino / ".agent" / "config" / "motor_destination_link.json").write_text(
        json.dumps(
            {
                "motor_checkout": str(worktree.resolve()),
                "motor_root": str(_principal.resolve()),
            }
        ),
        encoding="utf-8",
    )
    (destino / ".agent" / "config" / "agents.json").write_text(
        "{ invalid destino roster", encoding="utf-8"
    )
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "claudeAgent",
                "model": _declared_model("co"),
            },
            "title": "CELDA puesto=co familia_autor=ninguna",
        },
    }
    spec = importlib.util.spec_from_file_location("guard_model_level_mutant", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(destino)
    monkeypatch.setattr(module, "_effective_motor_root", lambda root: root)
    monkeypatch.setattr(
        "sys.stdin",
        type("S", (), {"read": staticmethod(lambda: json.dumps(payload))})(),
    )
    assert module.main() == 2
    assert "agents.json no carga" in capsys.readouterr().err


def test_settled_flight_worktree_is_not_cell_but_live_alta_is(tmp_path):
    _, flight_worktree, destination = _real_topology(tmp_path, "vuelo-1")
    flight = destination / ".agent" / "runtime" / "flight" / "vuelo-1"
    live_worktree = tmp_path / "implantador-live"
    live_worktree.mkdir()
    (live_worktree / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "check_cell_conformance.py",
        live_worktree / "scripts" / "flight" / "check_cell_conformance.py",
    )
    (flight / "session_registry.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "role": "triaje",
                        "status": "ASENTADA: conforme",
                        "worktree": str(flight_worktree),
                    },
                    {
                        "role": "implantacion",
                        "status": "ACTIVA (test)",
                        "worktree": str(live_worktree),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("guard_status_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert not module._is_registered_flight_worktree(flight, flight_worktree)
    assert module._is_registered_flight_worktree(flight, live_worktree)


def _real_cell_fixture(tmp_path: Path, *, registered: bool = False):
    tree = tmp_path / "motor-cell"
    (tree / ".claude").mkdir(parents=True)
    (tree / ".agent" / "config").mkdir(parents=True)
    (tree / ".agent" / "hooks").mkdir(parents=True)
    shutil.copy2(HOOK, tree / ".agent" / "hooks" / "guard_model_level.py")
    (tree / "scripts" / "flight").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "tope_carpetas.py",
        tree / "scripts" / "flight" / "tope_carpetas.py",
    )
    shutil.copy2(AGENTS, tree / ".agent" / "config" / "agents.json")
    (tree / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    flight = tmp_path / "D" / ".agent" / "runtime" / "flight" / "real-cell"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    if registered:
        (flight / "session_registry.json").write_text(
            json.dumps(
                {
                    "sessions": [
                        {"role": "implantacion", "worktree": str(tree.resolve())}
                    ]
                }
            ),
            encoding="utf-8",
        )
    return tree, flight


def _copy_cell_resolver(tree: Path) -> None:
    """Before: el guard necesita resolver local. During: copia el resolvedor al fixture. After: la escalera se lee del árbol probado."""
    target = tree / "scripts" / "flight" / "resolver_asignacion.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(RESOLVER, target)


def _synthetic_cell_panel(tmp_path: Path):
    """Before: existe el panel real copiado. During: añade tres candidatos claude sintéticos. After: devuelve árbol, vuelo y modelos aislados."""
    tree, flight = _real_cell_fixture(tmp_path)
    _copy_cell_resolver(tree)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    backend_keys = config["ensemble_registry"]["backend_keys"]
    models = {"X": "synthetic-x-229u", "Y": "synthetic-y-229u", "T": "synthetic-t-229u"}
    for key, model in models.items():
        backend_keys[key] = {
            "backend": "claude",
            "model": model,
            "status": "active",
            "family": "claude",
            "familia": "claude",
            "nivel": "medio",
            "niveles": ["medio"],
            "esfuerzo": "medio",
            "acceso": "cuenta_propia",
        }
    assignments = config["asignaciones"]
    assignments["analisis"] = {
        **assignments["analisis"],
        "candidatos": [{"backend_key": "X"}],
    }
    assignments["tr.triador"] = {
        **assignments["tr.triador"],
        "candidatos": [{"backend_key": "T"}],
    }
    assignments["tr.escritor"] = {
        **assignments["tr.escritor"],
        "candidatos": [{"backend_key": "T"}],
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return tree, flight, models


def _cell_payload(tool_name: str, puesto: str, model: str) -> dict:
    """Before: tool, puesto y modelo son válidos. During: forma la cabecera de celda de la vía. After: devuelve un payload ejecutable."""
    header = f"CELDA puesto={puesto} familia_autor=ninguna"
    if tool_name == LAUNCH:
        return {
            "tool_name": tool_name,
            "tool_input": {
                "modelSelection": {"instanceId": "claude_synthetic", "model": model},
                "title": header,
            },
        }
    return {
        "tool_name": tool_name,
        "tool_input": {
            "target": {"providerInstanceId": "claude_synthetic", "model": model},
            "task": header,
        },
    }


def _real_env(flight: Path) -> dict:
    return {
        **os.environ,
        "FLIGHT_DIR": str(flight),
        "AGENT_MOTOR_ROOT": str(ROOT),
        "PYTHONPATH": str(ROOT),
    }


_USUARIO_229X = "11111111-2222-3333-4444-555555555555"
_AGENTE_229X = "22222222-2222-2222-2222-222222222222"
_INEXISTENTE_229X = "33333333-3333-3333-3333-333333333333"


def _229x_store(path: Path) -> None:
    """Before: path identifies a temporary T3 SQLite store.
    During: creates the projection schema, one thread, and user and agent messages.
    After: leaves a store suitable for validate_user_message_id.
    """
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT, thread_id TEXT, created_at TEXT,
                updated_at TEXT, streaming INTEGER, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT
            );
            """
        )
        connection.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
            ("mcp:229x", "2026-12-27T10:00:00.000Z", "2026-12-27T10:00:00.000Z", None),
        )
        connection.executemany(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    _USUARIO_229X,
                    "mcp:229x",
                    "2026-12-27T10:01:00.000Z",
                    "2026-12-27T10:01:00.000Z",
                    0,
                    json.dumps(
                        {"createdBy": "user", "creationSource": "web", "text": "orden"}
                    ),
                ),
                (
                    _AGENTE_229X,
                    "mcp:229x",
                    "2026-12-27T10:02:00.000Z",
                    "2026-12-27T10:02:00.000Z",
                    0,
                    json.dumps(
                        {
                            "createdBy": "agent",
                            "creationSource": "mcp",
                            "text": "respuesta",
                        }
                    ),
                ),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def _229x_mundo(tmp_path: Path):
    """Before: the real cell fixture is available.
    During: adds synthetic consultation candidates and a registered undeclared model.
    After: returns tree, flight, and isolated environment with a toy state database.
    """
    tree, flight = _real_cell_fixture(tmp_path)
    _copy_cell_resolver(tree)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    registry = config["ensemble_registry"]["backend_keys"]
    assignments = config["asignaciones"]
    order = {"messageId": _USUARIO_229X}
    specs = [
        (
            "X229N",
            "opencode",
            "qwen",
            "nan/estricto-229x",
            "premium",
            "cuenta_propia",
            "active",
            order,
        ),
        (
            "X229P",
            "antigravity",
            "gemini",
            "pago-229x",
            "medio",
            "externo_pago",
            "active",
            order,
        ),
        (
            "X229W",
            "codex",
            "codex",
            "pendiente-229x",
            "medio",
            "cuenta_propia",
            "active",
            {"messageId": "PENDIENTE"},
        ),
        (
            "X229I",
            "codex",
            "codex",
            "inactivo-229x",
            "medio",
            "cuenta_propia",
            "archived",
            order,
        ),
    ]
    for key, backend, family, model, level, access, status, candidate_order in specs:
        entry = {
            "backend": backend,
            "model": model,
            "status": status,
            "family": family,
            "familia": family,
            "nivel": level,
            "niveles": [level],
            "esfuerzo": "medio",
            "acceso": access,
        }
        registry[key] = entry
        assignments["bucle_consulta"]["candidatos"].append(
            {
                "backend_key": key,
                "orden": candidate_order,
                "excepcion_nivel": {"messageId": _USUARIO_229X, "hasta": "premium"},
            }
        )
    registry["X229F"] = {
        **registry["BA282"],
        "backend": "claude",
        "family": "claude",
        "familia": "claude",
        "model": "claude-fable-5-1",
        "status": "active",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    state = tmp_path / "toy.sqlite"
    _229x_store(state)
    return tree, flight, {**_real_env(flight), "T3_STATE_DB": str(state)}


def _229x_payload(
    tool: str, header: str | None, model: str, instance: str = "codex_229x"
) -> dict:
    """Before: tool and model identify one dispatch route.
    During: places a two-line header in task or message and selects the model.
    After: returns a payload accepted by the process hook.
    """
    text = "consulta de prueba" if header is None else header + "\nconsulta de prueba"
    if tool == LAUNCH:
        return {
            "tool_name": tool,
            "tool_input": {
                "modelSelection": {"instanceId": instance, "model": model},
                "message": text,
            },
        }
    return {
        "tool_name": tool,
        "tool_input": {
            "target": {"providerInstanceId": instance, "model": model},
            "task": text,
        },
    }


def _229x_cab(
    puesto: str = "bucle_consulta",
    familia: str = "claude",
    autor: str = "claude-opus-5-6",
    orden: str | None = _USUARIO_229X,
) -> str:
    """Before: receives optional consultation header fields.
    During: emits fields in the canonical order.
    After: returns one valid or intentionally partial CELDA header.
    """
    parts = [f"CELDA puesto={puesto}"]
    if familia is not None:
        parts.append(f"familia_autor={familia}")
    if autor is not None:
        parts.append(f"autor={autor}")
    if orden is not None:
        parts.append(f"orden={orden}")
    return " ".join(parts)


def _229x_model(config: dict, key: str) -> tuple[str, str]:
    """Before: key names a declared backend entry.
    During: resolves its model and provider backend from the panel registry.
    After: returns model and provider instance.
    """
    entry = config["ensemble_registry"]["backend_keys"][key]
    return entry["model"], entry["backend"] + "_229x"


@pytest.mark.parametrize("tool", [DELEGATE, LAUNCH], ids=["delegate", "launch"])
def test_229x_x01_pasa_cualquier_declarado(tmp_path, tool):
    """Before: the real consultation candidates and a toy user store exist.
    During: dispatches every declared candidate with a complete consultation header.
    After: every candidate passes without creating a reserve receipt.
    """
    tree, flight = _real_cell_fixture(tmp_path)
    _copy_cell_resolver(tree)
    state = tmp_path / "x01.sqlite"
    _229x_store(state)
    env = {**_real_env(flight), "T3_STATE_DB": str(state)}
    config = json.loads(
        (tree / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    candidates = config["asignaciones"]["bucle_consulta"]["candidatos"]
    assert len(candidates) >= 2, "x-01: expected at least two consultation candidates"
    for candidate in candidates:
        code = candidate.get("backend_key") or candidate.get("registro_backend_key")
        model, instance = _229x_model(config, code)
        result = _run(
            _229x_payload(tool, _229x_cab(orden=_USUARIO_229X), model, instance),
            tree,
            tool,
            env,
        )
        assert result.returncode == 0, (
            f"x-01: rc={result.returncode} stderr={result.stderr}"
        )
    for name in (
        "reserve-receipts.jsonl",
        "reserve_receipts.jsonl",
        "registry_changes.jsonl",
    ):
        assert not (flight / name).exists(), f"x-01: unexpected receipt {name}"


@pytest.mark.parametrize(
    "case",
    ["sin_declarar", "pendiente", "inactivo", "con_recibo"],
    ids=["sin_declarar", "pendiente", "inactivo", "con_recibo"],
)
def test_229x_x02_modelo_no_admitido(tmp_path, case):
    """Before: a toy panel contains undeclared, pending, and inactive candidates.
    During: dispatches one invalid candidate, optionally with a current receipt.
    After: rejects it because the model is not declared as eligible.
    """
    tree, flight, env = _229x_mundo(tmp_path)
    config = json.loads(
        (tree / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    if case == "sin_declarar":
        model, instance = "gpt-5.6-luna", "codex_229x"
    else:
        key = {"pendiente": "X229W", "inactivo": "X229I", "con_recibo": "X229F"}[case]
        model, instance = _229x_model(config, key)
    if case == "con_recibo":
        receipt = {
            "puesto": "bucle_consulta",
            "motivo": "caida",
            "rc": 0,
            "hora": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "fallido": [model],
        }
        (flight / "reserve-receipts.jsonl").write_text(
            json.dumps(receipt) + "\n", encoding="utf-8"
        )
    result = _run(
        _229x_payload(DELEGATE, _229x_cab(orden=_USUARIO_229X), model, instance),
        tree,
        DELEGATE,
        env,
    )
    text = result.stdout + result.stderr
    assert result.returncode == 2, (
        f"x-02: rc={result.returncode} stderr={result.stderr}"
    )
    assert "modelo no declarado" in text, (
        f"x-02: rc={result.returncode} stderr={result.stderr}"
    )
    assert "Produce el recibo" not in text, (
        f"x-02: rc={result.returncode} stderr={result.stderr}"
    )


@pytest.mark.parametrize(
    "case",
    [
        "sin_orden",
        "mal_formada",
        "inexistente",
        "de_agente",
        "base_ausente",
        "user_msgs_roto",
        "resolvedor_roto",
    ],
    ids=[
        "sin_orden",
        "mal_formada",
        "inexistente",
        "de_agente",
        "base_ausente",
        "user_msgs_roto",
        "resolvedor_roto",
    ],
)
def test_229x_x03_orden_del_usuario(tmp_path, case):
    """Before: a valid Fable consultation dispatch and toy store are prepared.
    During: repeats it with one malformed, missing, foreign, or unreadable order.
    After: rejects the bad order with its specific verification reason.
    """
    tree, _flight, env = _229x_mundo(tmp_path)
    model = "claude-fable-5-2"
    good = _229x_payload(DELEGATE, _229x_cab(orden=_USUARIO_229X), model, "claude_229x")
    first = _run(good, tree, DELEGATE, env)
    assert first.returncode == 0, f"x-03: rc={first.returncode} stderr={first.stderr}"
    order = {
        "sin_orden": None,
        "mal_formada": "no-es-uuid",
        "inexistente": _INEXISTENTE_229X,
        "de_agente": _AGENTE_229X,
        "base_ausente": _USUARIO_229X,
        "user_msgs_roto": _USUARIO_229X,
        "resolvedor_roto": _USUARIO_229X,
    }[case]
    bad_env = dict(env)
    if case == "base_ausente":
        bad_env["T3_STATE_DB"] = str(tmp_path / "absent.sqlite")
    if case == "user_msgs_roto":
        (tree / "scripts" / "flight" / "user_msgs.py").write_text(
            "raise ImportError('broken user msgs')", encoding="utf-8"
        )
    if case == "resolvedor_roto":
        (tree / "scripts" / "flight" / "resolver_asignacion.py").write_text(
            "raise ImportError('broken resolver')", encoding="utf-8"
        )
    header = _229x_cab(orden=order)
    if case == "sin_orden":
        header = _229x_cab(orden=None)
    result = _run(
        _229x_payload(DELEGATE, header, model, "claude_229x"), tree, DELEGATE, bad_env
    )
    text = result.stdout + result.stderr
    expected = {
        "sin_orden": "falta orden=",
        "mal_formada": "bad-format",
        "inexistente": "message-missing",
        "de_agente": "not-user",
        "base_ausente": "store-error",
        "user_msgs_roto": "verificacion de consulta fallo",
        "resolvedor_roto": "verificacion de consulta fallo",
    }[case]
    assert result.returncode == 2, (
        f"x-03: rc={result.returncode} stderr={result.stderr}"
    )
    assert expected in text, f"x-03: rc={result.returncode} stderr={result.stderr}"
    assert "Produce el recibo" not in text, (
        f"x-03: rc={result.returncode} stderr={result.stderr}"
    )


@pytest.mark.parametrize(
    "family", ["ninguna", "familia-inventada-229x"], ids=["ninguna", "inventada"]
)
def test_229x_x04_autor_siempre(tmp_path, family):
    """Before: a declared Fable candidate and valid user order exist.
    During: sends a consultation header with an unknown author family.
    After: rejects the request as unverifiable.
    """
    tree, _flight, env = _229x_mundo(tmp_path)
    result = _run(
        _229x_payload(
            DELEGATE, _229x_cab(familia=family), "claude-fable-5-2", "claude_229x"
        ),
        tree,
        DELEGATE,
        env,
    )
    text = result.stdout + result.stderr
    assert result.returncode == 2, (
        f"x-04: rc={result.returncode} stderr={result.stderr}"
    )
    assert "familia de autor no verificable" in text, (
        f"x-04: rc={result.returncode} stderr={result.stderr}"
    )


@pytest.mark.parametrize(
    "case",
    [
        "sin_autor",
        "mismo_modelo",
        "otra_version",
        "otra_familia",
        "sin_registrar",
        "pase",
    ],
    ids=[
        "sin_autor",
        "mismo_modelo",
        "otra_version",
        "otra_familia",
        "sin_registrar",
        "pase",
    ],
)
def test_229x_x05_nadie_se_lee(tmp_path, case):
    """Before: the Fable reader and toy consultation panel are available.
    During: varies the declared author family and model relationship.
    After: rejects self-reading cases and accepts the independent Opus case.
    """
    tree, _flight, env = _229x_mundo(tmp_path)
    values = {
        "sin_autor": ("claude", None, "es de la familia del autor"),
        "mismo_modelo": (
            "claude",
            "claude-fable-5-2",
            "es el mismo modelo que el autor",
        ),
        "otra_version": (
            "claude",
            "claude-fable-5-1",
            "es el mismo modelo que el autor",
        ),
        "otra_familia": ("codex", "claude-opus-5-6", "no es un modelo de codex"),
        "sin_registrar": ("claude", "claude-opus-9-9", "no es un modelo de claude"),
        "pase": ("claude", "claude-opus-5-6", None),
    }
    family, author, expected = values[case]
    result = _run(
        _229x_payload(
            DELEGATE,
            _229x_cab(familia=family, autor=author),
            "claude-fable-5-2",
            "claude_229x",
        ),
        tree,
        DELEGATE,
        env,
    )
    text = result.stdout + result.stderr
    wanted_rc = 0 if case == "pase" else 2
    assert result.returncode == wanted_rc, (
        f"x-05: rc={result.returncode} stderr={result.stderr}"
    )
    if expected:
        assert expected in text, f"x-05: rc={result.returncode} stderr={result.stderr}"


@pytest.mark.parametrize(
    "case",
    ["orden_delante", "sin_familia", "otro_puesto_delante"],
    ids=["orden_delante", "sin_familia", "otro_puesto_delante"],
)
def test_229x_x06_cabecera_mal_escrita(tmp_path, case):
    """Before: a flight branch fixture and a valid consultation dispatch exist.
    During: sends malformed consultation headers or a valid header for another post.
    After: malformed consultation headers reject while another valid post governs.
    """
    _principal, tree, _destination = _real_topology(tmp_path, "vuelo-229x")
    (tree / ".agent" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(AGENTS, tree / ".agent" / "config" / "agents.json")
    state = tmp_path / "x06.sqlite"
    _229x_store(state)
    env = {
        **os.environ,
        "AGENT_MOTOR_ROOT": str(ROOT),
        "PYTHONPATH": str(ROOT),
        "T3_STATE_DB": str(state),
    }
    env.pop("FLIGHT_DIR", None)
    good = _run(
        _229x_payload(DELEGATE, _229x_cab(), "claude-fable-5-2", "claude_229x"),
        tree,
        DELEGATE,
        env,
    )
    assert good.returncode == 0, f"x-06: rc={good.returncode} stderr={good.stderr}"
    if case == "orden_delante":
        header = f"CELDA puesto=bucle_consulta familia_autor=claude orden={_USUARIO_229X} autor=claude-opus-5-6"
        result = _run(
            _229x_payload(DELEGATE, header, "claude-fable-5-2", "claude_229x"),
            tree,
            DELEGATE,
            env,
        )
        text = result.stdout + result.stderr
        assert result.returncode == 2, (
            f"x-06: rc={result.returncode} stderr={result.stderr}"
        )
        assert "cabecera de consulta mal formada" in text, (
            f"x-06: rc={result.returncode} stderr={result.stderr}"
        )
    elif case == "sin_familia":
        header = (
            f"CELDA puesto=bucle_consulta autor=claude-opus-5-6 orden={_USUARIO_229X}"
        )
        result = _run(
            _229x_payload(DELEGATE, header, "claude-fable-5-2", "claude_229x"),
            tree,
            DELEGATE,
            env,
        )
        text = result.stdout + result.stderr
        assert result.returncode == 2, (
            f"x-06: rc={result.returncode} stderr={result.stderr}"
        )
        assert "cabecera de consulta mal formada" in text, (
            f"x-06: rc={result.returncode} stderr={result.stderr}"
        )
    else:
        malformed = _229x_cab("bucle_consulta", None, "claude-opus-5-6", _USUARIO_229X)
        first = _run(
            _229x_payload(
                DELEGATE,
                _229x_cab("analisis", "claude", None, None) + "\n" + malformed,
                "claude-fable-5-2",
                "claude_229x",
            ),
            tree,
            DELEGATE,
            env,
        )
        assert first.returncode == 0, (
            f"x-06: rc={first.returncode} stderr={first.stderr}"
        )
        config = json.loads(
            (tree / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
        )
        candidate = config["asignaciones"]["bucle_consulta"]["candidatos"][1]
        code = candidate.get("backend_key") or candidate.get("registro_backend_key")
        entry = config["ensemble_registry"]["backend_keys"][code]
        second = _run(
            _229x_payload(
                DELEGATE,
                _229x_cab("analisis", "claude", None, None) + "\n" + _229x_cab(),
                entry["model"],
                entry["backend"] + "_229x",
            ),
            tree,
            DELEGATE,
            env,
        )
        text = second.stdout + second.stderr
        assert second.returncode == 2, (
            f"x-06: rc={second.returncode} stderr={second.stderr}"
        )
        assert "no pertenece a la escalera de analisis" in text, (
            f"x-06: rc={second.returncode} stderr={second.stderr}"
        )


@pytest.mark.parametrize(
    "puesto",
    [
        "co",
        "co_subagentes",
        "im.builder",
        "im.revisor",
        "tr.revisor",
        "lentes_p34",
        "analisis",
    ],
    ids=[
        "co",
        "co_subagentes",
        "im.builder",
        "im.revisor",
        "tr.revisor",
        "lentes_p34",
        "analisis",
    ],
)
def test_229x_x07_los_demas_puestos_igual(tmp_path, puesto):
    """Before: a synthetic paid model is declared only for consultation.
    During: dispatches it through another post with and without an order.
    After: both calls retain the other-post ladder rejection and consultation hint.
    """
    tree, _flight, env = _229x_mundo(tmp_path)
    for order in (_USUARIO_229X, None):
        header = _229x_cab(puesto, "claude", "claude-opus-5-6", order)
        result = _run(
            _229x_payload(DELEGATE, header, "pago-229x", "antigravity_229x"),
            tree,
            DELEGATE,
            env,
        )
        text = result.stdout + result.stderr
        assert result.returncode == 2, (
            f"x-07: rc={result.returncode} stderr={result.stderr}"
        )
        expected = (
            "modelo no elegible para lentes_p34"
            if puesto == "lentes_p34"
            else f"no pertenece a la escalera de {puesto}"
        )
        assert expected in text, f"x-07: rc={result.returncode} stderr={result.stderr}"
        assert "CELDA puesto=bucle_consulta" in text, (
            f"x-07: rc={result.returncode} stderr={result.stderr}"
        )


@pytest.mark.parametrize(
    "puesto",
    ["im.v1", "lente_de_cierre"],
    ids=["im.v1", "lente_de_cierre"],
)
@pytest.mark.parametrize(
    "variante",
    ["sin_recibo", "con_recibo", "con_orden", "panel_viejo"],
    ids=["sin_recibo", "con_recibo", "con_orden", "panel_viejo"],
)
def test_229y_y03_gancho_dice_que_usar(tmp_path, variante, puesto):
    """Before: el panel vigente retira dos puestos y el gancho los reconoce.
    During: prueba cada variante de recibo, orden y panel con DELEGATE y LAUNCH.
    After: ambas herramientas rechazan el puesto con su instruccion completa.
    """
    tree, flight = _real_cell_fixture(tmp_path)
    state = tmp_path / "229y.sqlite"
    _229x_store(state)
    env = {**_real_env(flight), "T3_STATE_DB": str(state)}
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    key = "BA273" if puesto == "im.v1" else "BA269"
    model, instance = _229x_model(config, key)
    if variante == "con_recibo":
        receipt = {
            "puesto": puesto,
            "motivo": "caida",
            "rc": 0,
            "hora": datetime.datetime.now(datetime.timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "fallido": [model],
        }
        (flight / "reserve-receipts.jsonl").write_text(
            json.dumps(receipt) + "\n", encoding="utf-8"
        )
    if variante == "panel_viejo":
        source = next(
            candidate
            for candidate in config["asignaciones"]["bucle_retro"]["candidatos"]
            if "orden" in candidate
        )
        config["asignaciones"][puesto] = {
            "candidatos": [{"backend_key": key, "orden": source["orden"]}]
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
    header = _229x_cab(
        puesto,
        "codex",
        None,
        _USUARIO_229X if variante == "con_orden" else None,
    )
    expected = {
        "im.v1": "im.v1 esta retirado: el diff previo al commit lo revisa im.revisor, y una lente se lanza con puesto=lentes_p34",
        "lente_de_cierre": "lente_de_cierre esta retirado: una lente se lanza con puesto=lentes_p34",
    }[puesto]
    for tool in (DELEGATE, LAUNCH):
        result = _run(
            _229x_payload(tool, header, model, instance),
            tree,
            tool,
            env,
        )
        text = result.stdout + result.stderr
        assert result.returncode == 2, (
            f"y-03: herramienta={tool} rc={result.returncode} salida={text}"
        )
        assert expected in text, (
            f"y-03: herramienta={tool} rc={result.returncode} salida={text}"
        )


@pytest.mark.parametrize(
    "case",
    [
        "estricto-con_cabecera",
        "estricto-sin_cabecera",
        "estricto-otro_puesto",
        "estricto-fuera_de_vuelo",
        "pago-con_cabecera",
        "pago-sin_cabecera",
        "pago-otro_puesto",
        "pago-fuera_de_vuelo",
    ],
    ids=[
        "estricto-con_cabecera",
        "estricto-sin_cabecera",
        "estricto-otro_puesto",
        "estricto-fuera_de_vuelo",
        "pago-con_cabecera",
        "pago-sin_cabecera",
        "pago-otro_puesto",
        "pago-fuera_de_vuelo",
    ],
)
def test_229x_x08_no_autoriza_fuera(tmp_path, case):
    """Before: strict and paid synthetic candidates are isolated in consultation.
    During: dispatches them with missing, foreign, valid, or absent flight context.
    After: only the complete consultation header authorizes each candidate.
    """
    tree, flight, env = _229x_mundo(tmp_path)
    strict = case.startswith("estricto")
    model = "nan/estricto-229x" if strict else "pago-229x"
    instance = "opencode_229x" if strict else "antigravity_229x"
    mode = case.split("-", 1)[1]
    header = _229x_cab() if mode == "con_cabecera" else None
    if mode == "otro_puesto":
        header = _229x_cab("co")
        receipt = {
            "puesto": "co",
            "motivo": "caida",
            "rc": 0,
            "hora": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "fallido": [model],
        }
        (flight / "reserve-receipts.jsonl").write_text(
            json.dumps(receipt) + "\n", encoding="utf-8"
        )
    call_env = dict(env)
    if mode == "fuera_de_vuelo":
        call_env["FLIGHT_DIR"] = str(tmp_path / "missing-flight")
    result = _run(
        _229x_payload(DELEGATE, header, model, instance), tree, DELEGATE, call_env
    )
    text = result.stdout + result.stderr
    if mode == "con_cabecera":
        assert result.returncode == 0, (
            f"x-08: rc={result.returncode} stderr={result.stderr}"
        )
    else:
        assert result.returncode == 2, (
            f"x-08: rc={result.returncode} stderr={result.stderr}"
        )
        expected = "nivel no autorizado" if strict else "acceso-externo-pago"
        assert expected in text, f"x-08: rc={result.returncode} stderr={result.stderr}"


def _produce_real_im_alta(tree: Path, flight: Path) -> Path:
    registry = flight / "session_registry.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "flight" / "registry_ops.py"),
            "alta",
            "--registry",
            str(registry),
            "--code",
            "R-ROSTER-183L",
            "--ticket",
            "WOT-2026-183l",
            "--role",
            "implantacion",
            "--slot",
            "implantacion",
            "--thread-id",
            "mcp:im-real",
            "--started",
            "2026-11-24T10:00:00+01:00",
            "--status",
            "ACTIVE",
            "--by",
            "test-183l",
            "--reason",
            "roster configure test",
            "--agents-json",
            str(AGENTS),
            "--apply",
            "--roster",
            str(flight / "flight_roster.json"),
            "--celda-de",
            "im",
            "--orden-message-id",
            "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
            "--motivo",
            "roster configure test",
        ],
        cwd=tree,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return registry


def test_real_im_and_tr_mothers_accept_real_launch_headers(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    panel_models = {
        puesto: config["asignaciones"][puesto]["candidatos"][0]["model"]
        for puesto in ("im.revisor", "co")
    }
    revisor_tr = config["ensemble_registry"]["backend_keys"][
        config["asignaciones"]["tr.revisor"]["candidatos"][0]["backend_key"]
    ]
    cases = [
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": "claudeAgent",
                    "model": panel_models["im.revisor"],
                },
                "title": "CELDA puesto=im.revisor familia_autor=codex",
            },
        ),
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": revisor_tr["backend"],
                    "model": revisor_tr["model"],
                },
                "title": "CELDA puesto=tr.revisor familia_autor=claude",
            },
        ),
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": "claudeAgent",
                    "model": panel_models["co"],
                },
                "title": "CELDA puesto=co familia_autor=ninguna",
            },
        ),
    ]
    for tool_name, tool_input in cases:
        result = _run(
            {"tool_name": tool_name, "tool_input": tool_input},
            tree,
            tool_name,
            env=_real_env(flight),
        )
        assert result.returncode == 0, result.stderr


def test_real_im_builder_and_lens_accept_from_registered_worktree(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path, registered=True)
    cases = [
        ("im.builder", "gpt-5.6-luna", "codex_x"),
        ("lentes_p34", "nan/qwen4-35b-a3b", "opencode_x"),
    ]
    for puesto, model, instance in cases:
        payload = {
            "tool_name": DELEGATE,
            "tool_input": {
                "target": {"providerInstanceId": instance, "model": model},
                "task": f"CELDA puesto={puesto} familia_autor=codex",
            },
        }
        result = _run(payload, tree, DELEGATE, env=_real_env(flight))
        assert result.returncode == 0, result.stderr


def test_registered_worktree_row_supplies_cell_but_not_header_post(tmp_path):
    """The active row supplies IM identity while the header keeps the post."""
    tree, flight = _real_cell_fixture(tmp_path, registered=True)
    (tree / "scripts" / "flight").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "registry_ops.py",
        tree / "scripts" / "flight" / "registry_ops.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "flight" / "check_cell_conformance.py",
        tree / "scripts" / "flight" / "check_cell_conformance.py",
    )
    (flight / "session_registry.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "role": "implantacion",
                        "status": "ACTIVA (test)",
                        "worktree": str(tree.resolve()),
                        "celda_asignacion": {
                            "resolucion": {
                                "puestos": {"im.builder": {"familia": "codex"}}
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    for model in ("nan/qwen4-35b-a3b", "nan/deepseek-v4-flash"):
        result = _run(
            {
                "tool_name": LAUNCH,
                "tool_input": {
                    "modelSelection": {"instanceId": "nan", "model": model},
                    "title": "CELDA puesto=lentes_p34 familia_autor=codex",
                },
            },
            tree,
            LAUNCH,
            env=_real_env(flight),
        )
        assert result.returncode == 0, result.stderr
    builder = _run(
        {
            "tool_name": DELEGATE,
            "tool_input": {
                "target": {
                    "providerInstanceId": "codex_x",
                    "model": "gpt-5.6-luna",
                },
                "task": "CELDA puesto=im.builder familia_autor=codex",
            },
        },
        tree,
        DELEGATE,
        env=_real_env(flight),
    )
    assert builder.returncode == 0, builder.stderr
    missing_header = _run(
        {
            "tool_name": LAUNCH,
            "tool_input": {
                "modelSelection": {
                    "instanceId": "nan",
                    "model": "nan/qwen4-35b-a3b",
                }
            },
        },
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert missing_header.returncode == 2
    assert "cabecera CELDA ausente o mal formada" in missing_header.stderr


def test_real_configure_accepts_registered_im_mother(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    _produce_real_im_alta(tree, flight)
    payload = {
        "tool_name": CONFIGURE,
        "tool_input": {
            "threadId": "mcp:im-real",
            "modelSelection": {
                "provider": "claudeAgent",
                "model": _declared_model("im.revisor"),
            },
        },
    }
    result = _run(payload, tree, CONFIGURE, env=_real_env(flight))
    assert result.returncode == 0, result.stderr


def test_real_im_reviewer_refuge_requires_and_accepts_receipt(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    model = "nan/mimo-v2.6-flash"
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {"instanceId": "opencode_x", "model": model},
            "title": "CELDA puesto=im.revisor familia_autor=codex",
        },
    }
    rejected = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert rejected.returncode == 2
    receipt = {
        "puesto": "im.revisor",
        "motivo": "caida",
        "rc": 0,
        "hora": datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "fallido": [model],
    }
    (flight / "reserve-receipts.jsonl").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
    accepted = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert accepted.returncode == 0, accepted.stderr


def test_real_co_reserve_requires_and_accepts_receipt(tmp_path):
    """WOT-2026-229q: claude-sonnet-5-5 sigue admitido como reserva de 'co'
    (mismo mecanismo para 'supervisora'), pero desviarse del preferente 5-6
    exige el recibo documentado, igual que cualquier otra reserva."""
    tree, flight = _real_cell_fixture(tmp_path)
    model = "claude-sonnet-5-5"
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {"instanceId": "claudeAgent", "model": model},
            "title": "CELDA puesto=co familia_autor=ninguna",
        },
    }
    rejected = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert rejected.returncode == 2
    receipt = {
        "puesto": "co",
        "motivo": "caida",
        "rc": 0,
        "hora": datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "fallido": [model],
    }
    (flight / "reserve-receipts.jsonl").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
    accepted = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert accepted.returncode == 0, accepted.stderr


def test_real_deepseek_author_cannot_review_with_deepseek_lens(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "opencode_x",
                "model": "nan/deepseek-v4-flash",
            },
            "title": "CELDA puesto=im.revisor familia_autor=deepseek",
        },
    }
    result = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert result.returncode == 2


def test_real_codex_author_cannot_review_with_ba05_codex_alias(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "codex_x",
                "model": "gpt-5.6-luna",
            },
            "title": "CELDA puesto=tr.revisor familia_autor=codex",
        },
    }
    result = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert result.returncode == 2


@pytest.mark.parametrize(
    ("author_family", "model_position"),
    [
        ("codex", 0),
        ("codex", 1),
        ("codex", 2),
        ("deepseek", 0),
        ("deepseek", 1),
        ("deepseek", 2),
    ],
)
def test_real_lens_staircase_allows_first_two_families(
    tmp_path, author_family, model_position
):
    document = json.loads(AGENTS.read_text(encoding="utf-8"))
    expected_pair = _expected_lens_pair(document, author_family)
    first_two_models = [label.split("|", 1)[1] for label in expected_pair]
    if model_position < 2:
        model = first_two_models[model_position]
        expected = 0
    else:
        model = next(
            document["ensemble_registry"]["backend_keys"][candidate["backend_key"]][
                "model"
            ]
            for candidate in document["asignaciones"]["lentes_p34"]["candidatos"]
            if candidate.get("backend_key")
            and document["ensemble_registry"]["backend_keys"][candidate["backend_key"]][
                "family"
            ].casefold()
            != author_family.casefold()
            and document["ensemble_registry"]["backend_keys"][candidate["backend_key"]][
                "model"
            ]
            not in first_two_models
        )
        expected = 2
    tree, flight = _real_cell_fixture(tmp_path)
    for relative in (
        Path("scripts/flight/registry_ops.py"),
        Path("scripts/flight/resolver_asignacion.py"),
        Path("scripts/flight/check_cell_conformance.py"),
        Path("scripts/check_loop_execution.py"),
        Path("scripts/flight/tope_carpetas.py"),
    ):
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {"instanceId": "nan", "model": model},
            "title": f"CELDA puesto=lentes_p34 familia_autor={author_family}",
        },
    }
    result = _run(
        payload,
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert result.returncode == expected, result.stderr


def test_real_lens_staircase_rejects_model_after_inverted_front(tmp_path):
    """Before: a model is admitted by the current first two families.

    During: move the next eligible family ahead of the second current family
        in a hermetic copy of the real document.
    After: the previously admitted model is rejected by the real hook (rc 2).
    """
    document = json.loads(AGENTS.read_text(encoding="utf-8"))
    current_pair = _expected_lens_pair(document, "deepseek")
    previously_admitted = current_pair[1].split("|", 1)[1]
    tree, flight = _real_cell_fixture(tmp_path)
    for relative in (
        Path("scripts/flight/registry_ops.py"),
        Path("scripts/flight/resolver_asignacion.py"),
        Path("scripts/flight/check_cell_conformance.py"),
        Path("scripts/check_loop_execution.py"),
        Path("scripts/flight/tope_carpetas.py"),
    ):
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)
    inverted_front = ("BA267", "BA257", "BA273")
    by_key = {
        candidate["backend_key"]: candidate
        for candidate in document["asignaciones"]["lentes_p34"]["candidatos"]
    }
    document["asignaciones"]["lentes_p34"]["candidatos"] = [
        *(by_key[key] for key in inverted_front),
        *[
            candidate
            for candidate in by_key.values()
            if candidate["backend_key"] not in inverted_front
        ],
    ]
    for order in document["asignaciones"]["lentes_p34"]["papeles"][
        "verificador"
    ].values():
        order.sort(key=lambda key: key != "BA267")
    (tree / ".agent" / "config" / "agents.json").write_text(
        json.dumps(document), encoding="utf-8"
    )
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {"instanceId": "nan", "model": previously_admitted},
            "title": "CELDA puesto=lentes_p34 familia_autor=deepseek",
        },
    }
    result = _run(
        payload,
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert result.returncode == 2, result.stderr
    assert "modelo no elegible para lentes_p34" in result.stderr, result.stderr


def test_all_real_posts_are_explicitly_reviewer_or_non_reviewer():
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    posts = set(config["asignaciones"])
    hook = importlib.util.spec_from_file_location("guard_posts_test", HOOK)
    module = importlib.util.module_from_spec(hook)
    hook.loader.exec_module(module)
    assert module.REVIEWER_POSTS_REQUIRING_AUTHOR.isdisjoint(module.NON_REVIEWER_POSTS)
    assert posts == (module.REVIEWER_POSTS_REQUIRING_AUTHOR | module.NON_REVIEWER_POSTS)


def test_real_lens_rejects_none_author_sentinel(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    for relative in (
        Path("scripts/flight/registry_ops.py"),
        Path("scripts/flight/resolver_asignacion.py"),
        Path("scripts/flight/check_cell_conformance.py"),
        Path("scripts/check_loop_execution.py"),
        Path("scripts/flight/tope_carpetas.py"),
    ):
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "nan",
                "model": "nan/deepseek-v4-flash",
            },
            "title": "CELDA puesto=lentes_p34 familia_autor=ninguna",
        },
    }
    result = _run(
        payload,
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert result.returncode == 2
    assert "familia de autor no verificable" in result.stdout + result.stderr


def test_unresolvable_model_family_is_fail_closed(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["asignaciones"]["im.revisor"] = {
        "candidatos": [{"backend_key": "BA_UNKNOWN"}]
    }
    config["ensemble_registry"]["backend_keys"]["BA_UNKNOWN"] = {
        "backend": "unknown_backend",
        "model": "unknown-model-183l",
        "status": "active",
        "niveles": ["base"],
        "acceso": "cuenta_propia",
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "unknown_backend_x",
                "model": "unknown-model-183l",
            },
            "title": "CELDA puesto=im.revisor familia_autor=codex",
        },
    }
    result = _run(payload, tree, LAUNCH, env=_real_env(flight))
    assert result.returncode == 2
    assert "familia no resoluble" in result.stdout + result.stderr


def test_rejection_command_round_trip_writes_accepted_receipt(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    for relative in (
        Path("scripts/flight/registry_ops.py"),
        Path("scripts/flight/resolver_asignacion.py"),
        Path("scripts/flight/check_cell_conformance.py"),
        Path("scripts/check_loop_execution.py"),
        Path("scripts/flight/tope_carpetas.py"),
    ):
        destination = tree / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)
    evidence = tmp_path / "probe.txt"
    evidence.write_text("real probe evidence", encoding="utf-8")
    env = _real_env(flight)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "title": "CELDA puesto=im.revisor familia_autor=codex",
            "modelSelection": {
                "instanceId": "nan",
                "model": "nan/deepseek-v4-flash",
            },
        },
    }
    rejected = _run(payload, tree, LAUNCH, env=env)
    assert rejected.returncode == 2
    prefix = "Produce el recibo con: "
    command = next(
        line.split(prefix, 1)[1]
        for line in rejected.stderr.splitlines()
        if prefix in line
    )
    command = (
        command.replace("<sin_cupo|caida|gate|familia_autor>", "caida")
        .replace("<rc-sonda>", "0")
        .replace("<ruta-evidencia>", str(evidence))
        .replace("$FLIGHT_DIR", str(flight))
    )
    recipe = subprocess.run(  # noqa: S602
        command,
        cwd=ROOT,
        env=env,
        shell=True,
        text=True,
        capture_output=True,
    )
    assert recipe.returncode == 0, recipe.stderr
    accepted = _run(payload, tree, LAUNCH, env=env)
    assert accepted.returncode == 0, accepted.stderr
    receipt_path = flight / "reserve-receipts.jsonl"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["hora"] = "2020-01-01T00:00:00Z"
    receipt_path.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    expired = _run(payload, tree, LAUNCH, env=env)
    assert expired.returncode == 2


def test_rejection_command_round_trip_without_flight_dir(tmp_path):
    _principal, worktree, _flight_destination = _real_topology(tmp_path, "no-env")
    (worktree / ".agent" / "config").mkdir(parents=True)
    shutil.copy2(AGENTS, worktree / ".agent" / "config" / "agents.json")
    (worktree / "scripts" / "flight").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "resolver_asignacion.py",
        worktree / "scripts" / "flight" / "resolver_asignacion.py",
    )
    evidence = tmp_path / "probe.txt"
    evidence.write_text("real probe evidence", encoding="utf-8")
    env = dict(os.environ)
    env.pop("FLIGHT_DIR", None)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "title": "CELDA puesto=im.revisor familia_autor=codex",
            "modelSelection": {
                "instanceId": "nan",
                "model": "nan/deepseek-v4-flash",
            },
        },
    }
    rejected = _run(payload, worktree, LAUNCH, env=env)
    assert rejected.returncode == 2
    prefix = "Produce el recibo con: "
    command = next(
        line.split(prefix, 1)[1]
        for line in rejected.stderr.splitlines()
        if prefix in line
    )
    command = (
        command.replace("<sin_cupo|caida|gate|familia_autor>", "caida")
        .replace("<rc-sonda>", "0")
        .replace("<ruta-evidencia>", str(evidence))
    )
    recipe = subprocess.run(  # noqa: S602
        command,
        cwd=worktree,
        env=env,
        shell=True,
        text=True,
        capture_output=True,
    )
    assert recipe.returncode == 0, recipe.stderr
    accepted = _run(payload, worktree, LAUNCH, env=env)
    assert accepted.returncode == 0, accepted.stderr


def test_roster_control_positive_rejects_premium_without_order(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    config = {
        "ensemble_registry": {
            "backend_keys": {
                "BA_POS": {
                    "backend": "kilo",
                    "model": "nan/glm5.3",
                    "status": "active",
                    "nivel": "premium",
                }
            }
        }
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    payload = {
        "tool_name": DELEGATE,
        "tool_input": {
            "target": {"providerInstanceId": "kilo_roster", "model": "nan/glm5.3"}
        },
    }
    result = _run(payload, tmp_path, DELEGATE)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


def test_real_co_model_outside_ladder_is_rejected(tmp_path):
    """WOT-2026-229q: un modelo fuera de la escalera declarada de 'co'
    se sigue rechazando con el hook real sobre el registro real, sin via de recibo."""
    tree, flight = _real_cell_fixture(tmp_path)
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {
                "instanceId": "claudeAgent",
                "model": "claude-sonnet-5-7",
            },
            "title": "CELDA puesto=co familia_autor=ninguna",
        },
    }
    result = _run(payload, tree, LAUNCH, env=_real_env(flight))
    output = result.stdout + result.stderr
    assert result.returncode == 2
    assert "no pertenece a la escalera de co" in output


@pytest.mark.parametrize(
    "puesto", ["im.revisor", "tr.triador", "tr.escritor", "analisis"]
)
def test_real_im_tr_panel_first_candidate_and_outside_ladder_negative(tmp_path, puesto):
    """IM/TR admiten el primer candidato declarado y rechazan un modelo ajeno."""
    tree, flight = _real_cell_fixture(tmp_path)
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    family_header = "codex" if puesto == "im.revisor" else "ninguna"
    accepted = _run(
        {
            "tool_name": LAUNCH,
            "tool_input": {
                "modelSelection": {
                    "instanceId": "claudeAgent",
                    "model": config["asignaciones"][puesto]["candidatos"][0]["model"],
                },
                "title": f"CELDA puesto={puesto} familia_autor={family_header}",
            },
        },
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert accepted.returncode == 0, accepted.stderr

    rejected = _run(
        {
            "tool_name": LAUNCH,
            "tool_input": {
                "modelSelection": {
                    "instanceId": "claudeAgent",
                    "model": "claude-sonnet-5-7",
                },
                "title": f"CELDA puesto={puesto} familia_autor={family_header}",
            },
        },
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert rejected.returncode == 2
    assert f"no pertenece a la escalera de {puesto}" in (
        rejected.stdout + rejected.stderr
    )


@pytest.mark.parametrize("tool_name", [LAUNCH, DELEGATE])
def test_real_analisis_first_candidate_and_missing_panel_negative(tmp_path, tool_name):
    """El puesto analisis lee su candidato en ambas vías; quitarlo cae con ningún modelo admitido."""
    tree, flight = _real_cell_fixture(tmp_path)
    _copy_cell_resolver(tree)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    model = config["asignaciones"]["analisis"]["candidatos"][0]["model"]
    payload = _cell_payload(tool_name, "analisis", model)
    accepted = _run(payload, tree, tool_name, env=_real_env(flight))
    assert accepted.returncode == 0, accepted.stderr
    assert not any(
        (flight / name).exists()
        for name in (
            "reserve-receipts.jsonl",
            "reserve_receipts.jsonl",
            "registry_changes.jsonl",
        )
    )
    config["asignaciones"].pop("analisis")
    config_path.write_text(json.dumps(config), encoding="utf-8")
    rejected = _run(payload, tree, tool_name, env=_real_env(flight))
    assert rejected.returncode == 2
    assert "Modelos admitidos: ninguno" in rejected.stdout + rejected.stderr


def _fixture_200b_registered_cell(
    tmp_path,
    *,
    author_family="codex",
    author_model="gpt-5.6-luna",
    reviewer_family="claude",
    reviewer_model="claude-opus-5-6",
    reviewer_post=True,
):
    """Before: existe un fixture de celda real con agentes y resolver local.
    During: instala el panel Sonnet y congela la fila IM completa.
    After: devuelve arbol, vuelo y modelos para las pruebas por stdin.
    """
    tree, flight = _real_cell_fixture(tmp_path)
    _copy_cell_resolver(tree)
    registry_target = tree / "scripts" / "flight" / "registry_ops.py"
    shutil.copy2(ROOT / "scripts" / "flight" / "registry_ops.py", registry_target)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "check_cell_conformance.py",
        tree / "scripts" / "flight" / "check_cell_conformance.py",
    )
    config_path = tree / ".agent" / "config" / "agents.json"
    document = panel_con_sonnet_200b(
        json.loads(config_path.read_text(encoding="utf-8"))
    )
    config_path.write_text(json.dumps(document), encoding="utf-8")
    (flight / "session_registry.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "role": "implantacion",
                        "status": "ACTIVA",
                        "worktree": str(tree.resolve()),
                        "celda_asignacion": {
                            "resolucion": {
                                "puestos": {
                                    "im.builder": {
                                        "familia": author_family,
                                        "model": author_model,
                                    },
                                    **(
                                        {
                                            "im.revisor": {
                                                "familia": reviewer_family,
                                                "model": reviewer_model,
                                            }
                                        }
                                        if reviewer_post
                                        else {}
                                    ),
                                }
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return tree, flight


def test_200b_g09_gancho_usa_revisor_congelado_y_revisor_header(tmp_path):
    """Before: la fila IM congela Opus y el panel contiene Sonnet.
    During: se prueban cabeceras con y sin revisor= por stdin del hook real.
    After: Sonnet necesita revisor=; la cabecera endurecida la rechaza y
        Qwen sigue siendo aceptada.
    """
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    base = {
        "tool_name": DELEGATE,
        "tool_input": {
            "target": {
                "providerInstanceId": "claude_x",
                "model": "claude-sonnet-5-6",
            }
        },
    }
    no_header = json.loads(json.dumps(base))
    no_header["tool_input"]["task"] = (
        "CELDA puesto=lentes_p34 familia_autor=codex celda=im"
    )
    result = _run(no_header, tree, DELEGATE, env=_real_env(flight))
    assert result.returncode == 2
    assert FAMILY_REMEDY in result.stderr

    accepted = json.loads(json.dumps(base))
    accepted["tool_input"]["task"] = (
        "CELDA puesto=lentes_p34 familia_autor=codex celda=im revisor=claude-opus-5-6"
    )
    result = _run(accepted, tree, DELEGATE, env=_real_env(flight))
    assert result.returncode == 0, result.stderr

    rejected = json.loads(json.dumps(base))
    rejected["tool_input"]["task"] = (
        "CELDA puesto=lentes_p34 familia_autor=codex celda=im revisor=claude-sonnet-5-6"
    )
    result = _run(rejected, tree, DELEGATE, env=_real_env(flight))
    assert result.returncode == 2


def test_200b_g09b_fila_congelada_gana_al_panel_vivo(tmp_path):
    """Before: la fila completa fija el revisor aunque la cabecera o el panel cambien.
    During: se sustituye el panel vivo por una variante Sonnet y se lanza la lente.
    After: la decisión sigue usando Opus congelado y no se afloja con el panel vivo.
    """
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    config_path = tree / ".agent" / "config" / "agents.json"
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["asignaciones"]["im.revisor"]["candidatos"][0]["backend_key"] = (
        "BA_SONNET_200B"
    )
    config_path.write_text(json.dumps(document), encoding="utf-8")
    payload = {
        "tool_name": DELEGATE,
        "tool_input": {
            "target": {"providerInstanceId": "claude_x", "model": "claude-sonnet-5-6"},
            "task": "CELDA puesto=lentes_p34 familia_autor=codex celda=im revisor=claude-opus-5-6",
        },
    }
    result = _run(payload, tree, DELEGATE, env=_real_env(flight))
    assert result.returncode == 0, result.stderr


def test_200b_g10_sin_revisor_header_rechaza_solo_su_familia(tmp_path):
    """Before: la fila completa tiene revisor Opus y no hay revisor= en la cabecera.
    During: se compara una lente de la familia del revisor con otra externa.
    After: Claude Sonnet se rechaza con remedio de cabecera y Qwen pasa.
    """
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    sonnet = {
        "tool_name": DELEGATE,
        "tool_input": {
            "target": {"providerInstanceId": "claude_x", "model": "claude-sonnet-5-6"},
            "task": "CELDA puesto=lentes_p34 familia_autor=codex celda=im",
        },
    }
    qwen = json.loads(json.dumps(sonnet))
    qwen["tool_input"]["target"]["providerInstanceId"] = "opencode_x"
    qwen["tool_input"]["target"]["model"] = "nan/qwen4-35b-a3b"
    sonnet_rc = _run(sonnet, tree, DELEGATE, env=_real_env(flight)).returncode
    assert sonnet_rc == 2
    qwen_rc = _run(qwen, tree, DELEGATE, env=_real_env(flight)).returncode
    assert qwen_rc == 0


def _p34_payload(tool_name, model, reviewer=None):
    header = "CELDA puesto=lentes_p34 familia_autor=codex celda=im"
    if reviewer is not None:
        header += f" revisor={reviewer}"
    if tool_name == LAUNCH:
        return {
            "tool_name": tool_name,
            "tool_input": {
                "modelSelection": {
                    "instanceId": "synthetic_p34",
                    "model": model,
                },
                "title": header,
            },
        }
    return {
        "tool_name": tool_name,
        "tool_input": {
            "target": {
                "providerInstanceId": "synthetic_p34",
                "model": model,
            },
            "task": header,
        },
    }


@pytest.mark.parametrize(
    ("row_family", "row_model", "header_reviewer", "model", "expected"),
    [
        ("claude", "claude-opus-5-6", "claude-opus-5-6", "claude-sonnet-5-6", 0),
        ("claude", "claude-opus-5-6", "claude-opus-5-6", "nan/qwen4-35b-a3b", 0),
        ("claude", "claude-opus-5-6", "claude-sonnet-5-6", "claude-sonnet-5-6", 2),
        ("claude", "claude-opus-5-6", "claude-sonnet-5-6", "nan/deepseek-v4-flash", 0),
        ("claude", "claude-sonnet-5-6", "claude-opus-5-6", "claude-sonnet-5-6", 2),
        ("claude", "claude-sonnet-5-6", "claude-opus-5-6", "nan/deepseek-v4-flash", 0),
        ("claude", "claude-opus-5-6", None, "claude-sonnet-5-6", 2),
        ("claude", "claude-opus-5-6", None, "nan/qwen4-35b-a3b", 0),
        ("claude", "claude-opus-5-6", "claude-rare-9", "claude-sonnet-5-6", 2),
        ("claude", "claude-opus-5-6", "claude-rare-9", "nan/qwen4-35b-a3b", 0),
        ("claude", "claude-opus-5-6", "claude-sonnet-5-9", "claude-sonnet-5-6", 2),
        (
            "deepseek",
            "nan/deepseek-v4-flash",
            "claude-sonnet-5-9",
            "claude-sonnet-5-6",
            2,
        ),
    ],
)
def test_200b_g09_matrix_ejercita_fila_y_cabecera(
    tmp_path, row_family, row_model, header_reviewer, model, expected
):
    """La decisión se mide por la fila congelada y el revisor explícito real."""
    tree, flight = _fixture_200b_registered_cell(
        tmp_path, reviewer_family=row_family, reviewer_model=row_model
    )
    result = _run(
        _p34_payload(DELEGATE, model, header_reviewer),
        tree,
        DELEGATE,
        env=_real_env(flight),
    )
    assert result.returncode == expected, result.stderr
    if model == "claude-sonnet-5-6" and header_reviewer is None:
        assert FAMILY_REMEDY in result.stderr


@pytest.mark.parametrize("header_reviewer", [None, "claude-opus-5-6"])
def test_200b_g09_sin_fila_launch_exige_solo_la_cabecera(tmp_path, header_reviewer):
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    (flight / "session_registry.json").write_text(
        json.dumps({"sessions": []}), encoding="utf-8"
    )
    for model, expected in (
        ("claude-sonnet-5-6", 2),
        ("nan/deepseek-v4-flash", 0),
        ("nan/qwen4-35b-a3b", 0),
    ):
        result = _run(
            _p34_payload(LAUNCH, model, header_reviewer),
            tree,
            LAUNCH,
            env=_real_env(flight),
        )
        assert result.returncode == expected, result.stderr


@pytest.mark.parametrize(
    ("posts", "header_reviewer"),
    [
        (None, None),
        (None, "claude-opus-5-6"),
        ({"im.revisor": None}, None),
        ({"im.revisor": {"familia": "claude"}}, None),
    ],
)
def test_200b_g09_sin_puesto_revisor_es_fila_incompleta(
    tmp_path, posts, header_reviewer
):
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    data = json.loads((flight / "session_registry.json").read_text(encoding="utf-8"))
    if posts is None:
        data["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"].pop(
            "im.revisor"
        )
    else:
        data["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"].update(posts)
    (flight / "session_registry.json").write_text(json.dumps(data), encoding="utf-8")
    for model, expected in (
        ("claude-sonnet-5-6", 2),
        ("nan/qwen4-35b-a3b", 0),
        ("nan/deepseek-v4-flash", 0),
    ):
        result = _run(
            _p34_payload(DELEGATE, model, header_reviewer),
            tree,
            DELEGATE,
            env=_real_env(flight),
        )
        assert result.returncode == expected, result.stderr


def test_200b_g09b_autor_con_modelo_sin_revisor_decide_la_familia(tmp_path):
    """Before: la fila congela un autor Claude Opus con modelo y ningun revisor.
    During: se piden una lente Sonnet y las dos de otras familias por stdin.
    After: con la fila incompleta el modelo del autor no cuenta: su familia
        entera queda fuera y las otras lentes salen como siempre.
    """
    tree, flight = _fixture_200b_registered_cell(
        tmp_path,
        author_family="claude",
        author_model="claude-opus-5-6",
        reviewer_post=False,
    )
    for model, expected in (
        ("claude-sonnet-5-6", 2),
        ("nan/qwen4-35b-a3b", 0),
        ("nan/deepseek-v4-flash", 0),
    ):
        payload = _p34_payload(DELEGATE, model)
        payload["tool_input"]["task"] = (
            "CELDA puesto=lentes_p34 familia_autor=claude celda=im"
        )
        result = _run(payload, tree, DELEGATE, env=_real_env(flight))
        assert result.returncode == expected, result.stderr


def test_200b_g09b_mutacion_real_del_modelo_vivo_no_pisa_la_fila(tmp_path):
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    candidate = config["asignaciones"]["im.revisor"]["candidatos"][0]
    key = candidate.get("backend_key") or candidate["registro_backend_key"]
    config["ensemble_registry"]["backend_keys"][key]["model"] = "claude-sonnet-5-6"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    result = _run(
        _p34_payload(DELEGATE, "claude-sonnet-5-6", "claude-opus-5-6"),
        tree,
        DELEGATE,
        env=_real_env(flight),
    )
    assert result.returncode == 0, result.stderr


def test_200b_g09b_recibo_deja_pasarla_sin_cabecera(tmp_path):
    tree, flight = _fixture_200b_registered_cell(tmp_path)
    receipt = {
        "puesto": "lentes_p34",
        "fallido": ["claude-sonnet-5-6"],
        "motivo": "gate",
        "rc": 0,
        "hora": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    (flight / "reserve-receipts.jsonl").write_text(
        json.dumps(receipt) + "\n", encoding="utf-8"
    )
    result = _run(
        _p34_payload(DELEGATE, "claude-sonnet-5-6"),
        tree,
        DELEGATE,
        env=_real_env(flight),
    )
    assert result.returncode == 0, result.stderr


def test_200b_g10_a6_autor_con_modelo_no_bloquea_familia_de_autor(tmp_path):
    """A6: con modelo de autor, la familia del autor no exige recibo."""
    spec = importlib.util.spec_from_file_location("guard_200b_a6", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._eligible_lens_specs = lambda *args, **kwargs: [
        {"info": {"model": "claude-opus-5-6"}},
        {"info": {"model": "nan/qwen4-35b-a3b"}},
    ]
    module._semantic_family = lambda *args, **kwargs: "claude"
    flight = tmp_path / "flight"
    flight.mkdir()
    result = module._cell_gate(
        ROOT,
        flight,
        None,
        ("lentes_p34", "claude", "im"),
        {"providerInstanceId": "claude_x"},
        "claude-opus-5-6",
        {},
        {},
        author_model="claude-sonnet-5-6",
        reviewer_family="codex",
        reviewer_model="gpt-5.6-luna",
    )
    assert result is None


@pytest.mark.parametrize("tool_name", [LAUNCH, DELEGATE])
def test_synthetic_cell_ladders_are_isolated_per_post(tmp_path, tool_name):
    """Cada puesto admite solo su escalera sintética; unirlas deja pasar los negativos."""
    tree, flight, models = _synthetic_cell_panel(tmp_path)
    cases = (
        ("analisis", "X", 0),
        ("tr.triador", "T", 0),
        ("tr.triador", "X", 2),
        ("analisis", "T", 2),
        ("analisis", "Y", 2),
    )
    for puesto, key, expected_rc in cases:
        result = _run(
            _cell_payload(tool_name, puesto, models[key]),
            tree,
            tool_name,
            env=_real_env(flight),
        )
        assert result.returncode == expected_rc, result.stderr
        if expected_rc == 2:
            assert f"no pertenece a la escalera de {puesto}" in (
                result.stdout + result.stderr
            )


def test_synthetic_analysis_second_candidate_is_not_eligible(tmp_path):
    """Analisis solo admite el primer candidato; dejar pasar el segundo tumba la aserción de elegibilidad."""
    tree, flight, models = _synthetic_cell_panel(tmp_path)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["X2"] = {
        **config["ensemble_registry"]["backend_keys"]["X"],
        "model": "synthetic-x2-229u",
    }
    config["asignaciones"]["analisis"]["candidatos"] = [
        {"backend_key": "X"},
        {"backend_key": "X2"},
    ]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    accepted = _run(
        _cell_payload(LAUNCH, "analisis", models["X"]),
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert accepted.returncode == 0, accepted.stderr
    rejected = _run(
        _cell_payload(LAUNCH, "analisis", "synthetic-x2-229u"),
        tree,
        LAUNCH,
        env=_real_env(flight),
    )
    assert rejected.returncode == 2
    assert "modelo no elegible para analisis" in rejected.stdout + rejected.stderr
    assert not any(
        (flight / name).exists()
        for name in (
            "reserve-receipts.jsonl",
            "reserve_receipts.jsonl",
            "registry_changes.jsonl",
        )
    )
