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


ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".agent" / "hooks" / "guard_model_level.py"
AGENTS = ROOT / ".agent" / "config" / "agents.json"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
DELEGATE = "mcp__t3-code__delegate_task"
LAUNCH = "mcp__t3-code__t3_thread_launch"
CONFIGURE = "mcp__t3-code__t3_thread_configure"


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


def test_roster_candidates_all_pass_real_hook(tmp_path):
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    backend_keys = config["ensemble_registry"]["backend_keys"]
    results = []
    for puesto in config["asignaciones"].values():
        for candidate in puesto["candidatos"]:
            tool_name, payload = _candidate_payload(candidate, backend_keys)
            result = _run(
                payload,
                ROOT,
                tool_name,
                env={**os.environ, "FLIGHT_DIR": str(tmp_path / "no-existe")},
            )
            results.append((candidate, result))
    rejected = [
        (candidate, result.returncode, result.stdout, result.stderr)
        for candidate, result in results
        if result.returncode != 0
    ]
    assert rejected == []


def _real_topology(tmp_path: Path, flight_id: str):
    principal = tmp_path / "principal"
    worktree = tmp_path / f"wt_{flight_id}"
    destination = tmp_path / "D"
    (principal / ".git").mkdir(parents=True)
    (principal / ".claude").mkdir()
    (principal / ".agent" / "config").mkdir(parents=True)
    (principal / ".agent" / "hooks").mkdir(parents=True)
    shutil.copy2(HOOK, principal / ".agent" / "hooks" / "guard_model_level.py")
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
    return principal, worktree, destination


def test_flight_branch_worktree_rejects_missing_cell_metadata(tmp_path):
    _, worktree, _ = _real_topology(tmp_path, "vuelo-1")
    payload = {"tool_name": LAUNCH, "tool_input": {}}
    result = _run(payload, worktree, LAUNCH)
    assert result.returncode == 2


def test_principal_main_branch_keeps_legacy_behavior(tmp_path):
    principal, _, _ = _real_topology(tmp_path, "vuelo-1")
    payload = {"tool_name": LAUNCH, "tool_input": {}}
    result = _run(payload, principal, LAUNCH)
    assert result.returncode == 0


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


def _real_env(flight: Path) -> dict:
    return {
        **os.environ,
        "FLIGHT_DIR": str(flight),
        "AGENT_MOTOR_ROOT": str(ROOT),
        "PYTHONPATH": str(ROOT),
    }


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
            "--lentes-previstas",
            '["opencode|nan/deepseek-v4-flash", "opencode|nan/mimo-v2.6-flash"]',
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
    cases = [
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": "claudeAgent_alvarovans",
                    "model": "claude-sonnet-5",
                },
                "title": "CELDA puesto=im.revisor familia_autor=codex",
            },
        ),
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": "codex_x",
                    "model": "gpt-5.6-luna",
                },
                "title": "CELDA puesto=tr.revisor familia_autor=claude",
            },
        ),
        (
            LAUNCH,
            {
                "modelSelection": {
                    "instanceId": "claudeAgent",
                    "model": "claude-sonnet-5-5",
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
        ("im.v1", "nan/qwen4-35b-a3b", "opencode_x"),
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


def test_real_configure_accepts_registered_im_mother(tmp_path):
    tree, flight = _real_cell_fixture(tmp_path)
    _produce_real_im_alta(tree, flight)
    payload = {
        "tool_name": CONFIGURE,
        "tool_input": {
            "threadId": "mcp:im-real",
            "modelSelection": {
                "provider": "claudeAgent_alvarovans",
                "model": "claude-sonnet-5",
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
    ("author_family", "model", "expected"),
    [
        ("codex", "nan/deepseek-v4-flash", 0),
        ("codex", "nan/mimo-v2.6-flash", 0),
        ("codex", "nan/glm5.3-flash", 2),
        ("deepseek", "nan/mimo-v2.6-flash", 0),
        ("deepseek", "nan/glm5.3-flash", 0),
        ("deepseek", "nan/qwen4-35b-a3b", 2),
    ],
)
def test_real_lens_staircase_allows_first_two_families(
    tmp_path, author_family, model, expected
):
    flight = tmp_path / "flight"
    flight.mkdir()
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    payload = {
        "tool_name": LAUNCH,
        "tool_input": {
            "modelSelection": {"instanceId": "nan", "model": model},
            "title": f"CELDA puesto=lentes_p34 familia_autor={author_family}",
        },
    }
    result = _run(
        payload,
        ROOT,
        LAUNCH,
        env={**os.environ, "FLIGHT_DIR": str(flight)},
    )
    assert result.returncode == expected, result.stderr


def test_all_real_posts_are_explicitly_reviewer_or_non_reviewer():
    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    posts = set(config["asignaciones"])
    hook = importlib.util.spec_from_file_location("guard_posts_test", HOOK)
    module = importlib.util.module_from_spec(hook)
    hook.loader.exec_module(module)
    assert module.REVIEWER_POSTS_REQUIRING_AUTHOR.isdisjoint(module.NON_REVIEWER_POSTS)
    assert posts == (module.REVIEWER_POSTS_REQUIRING_AUTHOR | module.NON_REVIEWER_POSTS)


def test_real_lens_rejects_none_author_sentinel(tmp_path):
    flight = tmp_path / "flight"
    flight.mkdir()
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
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
        ROOT,
        LAUNCH,
        env={**os.environ, "FLIGHT_DIR": str(flight)},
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
    flight = tmp_path / "flight"
    flight.mkdir()
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    evidence = tmp_path / "probe.txt"
    evidence.write_text("real probe evidence", encoding="utf-8")
    env = {**os.environ, "FLIGHT_DIR": str(flight)}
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
    rejected = _run(payload, ROOT, LAUNCH, env=env)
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
    accepted = _run(payload, ROOT, LAUNCH, env=env)
    assert accepted.returncode == 0, accepted.stderr
    receipt_path = flight / "reserve-receipts.jsonl"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["hora"] = "2020-01-01T00:00:00Z"
    receipt_path.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    expired = _run(payload, ROOT, LAUNCH, env=env)
    assert expired.returncode == 2


def test_rejection_command_round_trip_without_flight_dir(tmp_path):
    _principal, worktree, _flight_destination = _real_topology(tmp_path, "no-env")
    (worktree / ".agent" / "config").mkdir(parents=True)
    shutil.copy2(AGENTS, worktree / ".agent" / "config" / "agents.json")
    (worktree / "scripts" / "flight").mkdir(parents=True)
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
