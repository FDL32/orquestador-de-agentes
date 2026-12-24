from __future__ import annotations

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
CHECKER = ROOT / "scripts" / "flight" / "check_cell_conformance.py"
RESOLVER = ROOT / "scripts" / "flight" / "resolver_asignacion.py"
SETTINGS = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
TOOL = "mcp__t3-code__t3_thread_configure"


def _tree(
    tmp_path: Path, *, model: str, levels: list[str], backend: str = "opencode"
) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".agent" / "config").mkdir(parents=True)
    (tmp_path / ".agent" / "hooks").mkdir()
    shutil.copy2(HOOK, tmp_path / ".agent" / "hooks" / "guard_model_level.py")
    (tmp_path / "scripts" / "flight").mkdir(parents=True)
    shutil.copy2(
        ROOT / "scripts" / "flight" / "registry_ops.py",
        tmp_path / "scripts" / "flight" / "registry_ops.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "flight" / "check_cell_conformance.py",
        tmp_path / "scripts" / "flight" / "check_cell_conformance.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "run_pytest_safe.py",
        tmp_path / "scripts" / "run_pytest_safe.py",
    )
    shutil.copy2(
        ROOT / "scripts" / "check_manager_role_for_suite.py",
        tmp_path / "scripts" / "check_manager_role_for_suite.py",
    )
    shutil.copytree(ROOT / "runtime", tmp_path / "runtime")
    shutil.copytree(ROOT / "bus", tmp_path / "bus")
    config = {
        "ensemble_registry": {
            "roles": {"U4": {"nivel": "base"}},
            "backend_keys": {
                "BA_TEST": {
                    "backend": backend,
                    "model": model,
                    "status": "active",
                    "niveles": levels,
                    "acceso": "cuenta_propia",
                }
            },
        }
    }
    (tmp_path / ".agent" / "config" / "agents.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(SETTINGS), encoding="utf-8"
    )
    return tmp_path


def _flight(tree: Path, registry: str | None = None) -> None:
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text("{}", encoding="utf-8")
    if registry is not None:
        (flight / "session_registry.json").write_text(registry, encoding="utf-8")
    (tree / ".test_flight_dir").write_text(str(flight), encoding="utf-8")


def _shim_command() -> str:
    for group in SETTINGS["hooks"]["PreToolUse"]:
        if group.get("matcher") == TOOL:
            return group["hooks"][0]["command"]
    raise AssertionError("t3_thread_configure matcher missing")


def _run(payload: dict, cwd: Path):
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "AGENT_MOTOR_ROOT": str(ROOT),
    }
    marker = cwd / ".test_flight_dir"
    if marker.is_file():
        env["FLIGHT_DIR"] = marker.read_text(encoding="utf-8")
    return subprocess.run(  # noqa: S602
        _shim_command(),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        shell=True,
    )


def _payload(model: str) -> dict:
    return {
        "tool_name": TOOL,
        "tool_input": {"modelSelection": {"provider": "opencode_x", "model": model}},
    }


def _foreign_row_tree_183m(tmp_path: Path) -> Path:
    """Before: parte de un vuelo temporal. During: añade un alta ajena. After: devuelve el árbol preparado."""
    tree = _tree(tmp_path, model="synthetic-183m", levels=["base"])
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["BA_TEST"]["familia"] = "opencode"
    config["asignaciones"] = {
        "im.revisor": {"candidatos": [{"backend_key": "BA_TEST"}]}
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    _flight(
        tree,
        json.dumps(
            {
                "sessions": [
                    {
                        "role": "implantacion",
                        "status": "COMPLETED",
                        "celda_asignacion": {
                            "resolucion": {
                                "puestos": {"im.builder": {"familia": "codex"}}
                            }
                        },
                    },
                    {
                        "role": "triaje",
                        "threadId": "thread-183m-own",
                        "status": "ACTIVE",
                    },
                ]
            }
        ),
    )
    return tree


def _expected_lens_pair(document, author_family):
    """Derive the first two eligible lens families from the live declaration.

    Before: ``document`` contains the configured lens staircase and the author's
        family is known or explicitly unavailable.
    During: reproduce the production eligibility filter without importing the
        production resolver or hook.
    After: return the first two distinct eligible lens labels in staircase order.
    """
    staircase = document["asignaciones"]["lentes_p34"]
    levels = {"base": 0, "medio": 1, "alto": 2}
    allowed = levels[staircase["nivel"]]
    excluded = set(
        document["ensemble_registry"]["eligible_coverage"]["MANAGER_REVIEW:repo_motor"][
            "excluded_backend_keys"
        ]
    )
    backend_keys = document["ensemble_registry"]["backend_keys"]
    author_key = (author_family or "").casefold()
    seen_keys = set()
    seen_families = set()
    selected = []
    for candidate in staircase["candidatos"]:
        key = candidate.get("backend_key") or candidate.get("registro_backend_key")
        if not key or key in seen_keys or key in excluded:
            continue
        seen_keys.add(key)
        marker = candidate.get("cuenta_como_lente")
        explicit_coverage = isinstance(marker, dict) and bool(marker.get("messageId"))
        if candidate.get("auto_select") is False and not explicit_coverage:
            continue
        entry = backend_keys[key]
        family = entry["family"]
        family_key = family.casefold()
        if family_key == author_key or family_key in seen_families:
            continue
        entry_levels = entry.get("niveles") or [entry.get("nivel")]
        if not explicit_coverage and not any(
            levels[level] <= allowed for level in entry_levels
        ):
            continue
        selected.append(f"{entry['backend']}|{entry['model']}")
        seen_families.add(family_key)
        if len(selected) == 2:
            return selected
    raise AssertionError("la escalera no tiene dos familias elegibles")


def _lentes_previstas_json():
    """Return the current planned pair for the implantacion author scenario.

    Before: the test root contains the agents.json consumed by its copied
        production command.
    During: resolve the im.builder family and derive the pair from that file.
    After: return the pair encoded as the alta CLI expects it.
    """
    document = json.loads(
        (ROOT / ".agent" / "config" / "agents.json").read_text(encoding="utf-8")
    )
    author_candidate = document["asignaciones"]["im.builder"]["candidatos"][0]
    author_family = author_candidate.get("familia")
    if not author_family:
        author_key = author_candidate["backend_key"]
        author_family = document["ensemble_registry"]["backend_keys"][author_key][
            "family"
        ]
    return json.dumps(_expected_lens_pair(document, author_family))


def test_configure_strict_high_without_table_is_rejected(tmp_path):
    model = "opencode-go/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    result = _run(_payload(model), tree)
    assert result.returncode == 2
    assert "nivel-no-autorizado" in result.stdout + result.stderr


def test_configure_reads_model_selection_not_target(tmp_path):
    model = "opencode-go/high-model"
    tree = _tree(tmp_path, model=model, levels=["alto"])
    wrong_shape = {"tool_name": TOOL, "tool_input": {"target": {"model": model}}}
    not_verified = _run(wrong_shape, tree)
    assert not_verified.returncode == 0
    rejected = _run(_payload(model), tree)
    assert rejected.returncode == 2


@pytest.mark.parametrize("level", ["base", "medio"])
def test_configure_strict_opencode_go_literal_levels_are_allowed(tmp_path, level):
    model = f"opencode-go/test-{level}"
    tree = _tree(tmp_path, model=model, levels=[level])
    result = _run(_payload(model), tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": TOOL, "tool_input": {"modelSelection": "bad"}},
        {"tool_name": TOOL, "tool_input": {"modelSelection": {"model": ""}}},
    ],
)
def test_configure_malformed_model_selection_is_rejected(tmp_path, payload):
    tree = _tree(tmp_path, model="opencode-go/high-model", levels=["alto"])
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "modelo explicito ausente" in result.stdout + result.stderr


def test_configure_corrupt_flight_registry_is_inactive(tmp_path):
    tree = _tree(tmp_path, model="opencode-go/base-model", levels=["base"])
    _flight(tree, "{corrupt")
    result = _run(_payload("opencode-go/base-model"), tree)
    assert result.returncode == 2
    assert "registro de alta ilegible" in result.stdout + result.stderr


def test_configure_missing_flight_registry_is_ordinary_allow(tmp_path):
    tree = _tree(tmp_path, model="opencode-go/base-model", levels=["base"])
    _flight(tree)
    payload = _payload("opencode-go/base-model")
    payload["tool_input"]["threadId"] = "thread-183m-missing-registry"
    result = _run(payload, tree)
    assert result.returncode == 0


@pytest.mark.parametrize(
    "tool_fields",
    [{}, {"threadId": None}, {"threadId": ""}, {"threadId": "  "}, {"threadId": 7}],
    ids=["ausente", "null", "vacio", "espacios", "numero"],
)
def test_183m_modelo_sin_thread_id_utilizable_se_rechaza(tmp_path, tool_fields):
    tree = _foreign_row_tree_183m(tmp_path)
    payload = _payload("synthetic-183m")
    payload["tool_input"].update(tool_fields)
    result = _run(payload, tree)
    assert result.returncode == 2, result.stderr
    output = result.stdout + result.stderr
    assert "threadId" in output
    assert "parentThreadId" in output
    assert "orchestrator_capabilities" in output


def test_183m_consulta_sin_modelo_no_hereda_alta_ajena(tmp_path):
    tree = _foreign_row_tree_183m(tmp_path)
    result = _run({"tool_name": TOOL, "tool_input": {}}, tree)
    assert result.returncode == 0


@pytest.mark.parametrize("with_model", [True, False], ids=["con_modelo", "sin_modelo"])
def test_183m_registro_ilegible_sin_thread_id_sigue_inactivo(tmp_path, with_model):
    tree = _tree(tmp_path, model="synthetic-183m", levels=["base"])
    _flight(tree, "{corrupt")
    payload = (
        _payload("synthetic-183m")
        if with_model
        else {"tool_name": TOOL, "tool_input": {}}
    )
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "registro de alta ilegible" in result.stdout + result.stderr


def _configure_alta(
    tree: Path, *, family_marker: object = "opencode", role: str = "implantacion"
) -> None:
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["ensemble_registry"]["backend_keys"]["BA_TEST"]["familia"] = (
        "codex"
        if config["ensemble_registry"]["backend_keys"]["BA_TEST"]["backend"] == "codex"
        else "opencode"
    )
    post = {
        "implantacion": "im.revisor",
        "supervisora": "supervisora",
        "orquestadora": "co",
    }[role]
    config["asignaciones"] = {post: {"candidatos": [{"backend_key": "BA_TEST"}]}}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    registry = flight / "session_registry.json"
    registry.write_text(json.dumps({"sessions": []}), encoding="utf-8")
    roster = flight / "flight_roster.json"
    roster.write_text(
        json.dumps({"active_roles": {"orquestador": {"estado": "ACTIVO"}}}),
        encoding="utf-8",
    )
    args = [
        sys.executable,
        str(ROOT / "scripts" / "flight" / "registry_ops.py"),
        "alta",
        "--registry",
        str(registry),
        "--code",
        "R-CONFIG-183L",
        "--ticket",
        "WOT-2026-183l",
        "--role",
        role,
        "--slot",
        role,
        "--thread-id",
        "thread-configure-183l",
        "--started",
        "2026-11-24T10:00:00+01:00",
        "--status",
        "ACTIVE",
        "--by",
        "test-183l",
        "--reason",
        "configure hook test",
        "--agents-json",
        str(ROOT / ".agent" / "config" / "agents.json"),
        "--apply",
        "--roster",
        str(roster),
    ]
    if role in {"implantacion", "triaje"}:
        args.extend(
            [
                "--celda-de",
                "im" if role == "implantacion" else "tr",
                "--orden-message-id",
                "9c01c011-e0c0-414e-87a7-df5b5c02f32c",
                "--motivo",
                "configure hook test",
                "--lentes-previstas",
                _lentes_previstas_json(),
            ]
        )
    result = subprocess.run(
        args,
        cwd=tree,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    if family_marker is None and role in {"implantacion", "triaje"}:
        data = json.loads(registry.read_text(encoding="utf-8"))
        data["sessions"][0]["celda_asignacion"]["resolucion"]["puestos"][
            "im.builder" if role == "implantacion" else "tr.escritor"
        ].pop("familia", None)
        registry.write_text(json.dumps(data), encoding="utf-8")


def _synthetic_configure_fixture(tmp_path: Path, role: str):
    """Before: hay un vuelo temporal. During: declara A/B en la madre y otro puesto. After: devuelve árbol, vuelo y modelos."""
    tree = _tree(tmp_path, model="placeholder", levels=["medio"], backend="claude")
    _flight(tree)
    resolver_path = tree / "scripts" / "flight" / "resolver_asignacion.py"
    shutil.copy2(RESOLVER, resolver_path)
    config_path = tree / ".agent" / "config" / "agents.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    keys = config["ensemble_registry"]["backend_keys"]
    keys.clear()
    keys.update(
        {
            "A": {
                "backend": "claude",
                "model": "synthetic-a-229u",
                "family": "claude",
                "familia": "claude",
                "status": "active",
                "nivel": "medio",
                "niveles": ["medio"],
                "esfuerzo": "medio",
                "acceso": "cuenta_propia",
            },
            "B": {
                "backend": "claude",
                "model": "synthetic-b-229u",
                "family": "claude",
                "familia": "claude",
                "status": "active",
                "nivel": "medio",
                "niveles": ["medio"],
                "esfuerzo": "medio",
                "acceso": "cuenta_propia",
            },
        }
    )
    mother = "tr.triador" if role == "triaje" else "im.revisor"
    other = "tr.revisor" if role == "triaje" else "tr.triador"
    refuge = [{"backend_key": "A", "cuenta": "brabander"}]
    config["asignaciones"] = {
        mother: {
            "candidatos": [{"backend_key": "A"}],
            "nivel": "medio",
            "refugio": refuge,
            "orden": {"messageId": "9c01c011-e0c0-414e-87a7-df5b5c02f32c"},
        },
        other: {
            "candidatos": [{"backend_key": "B"}],
            "nivel": "medio",
            "refugio": refuge,
            "orden": {"messageId": "9c01c011-e0c0-414e-87a7-df5b5c02f32c"},
        },
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    flight = tree / ".agent" / "runtime" / "flight" / "f1"
    author_post = "tr.triador" if role == "triaje" else "im.builder"
    (flight / "session_registry.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "role": role,
                        "threadId": "thread-229u-configure",
                        "status": "ACTIVE",
                        "celda_asignacion": {
                            "resolucion": {
                                "puestos": {author_post: {"familia": "codex"}}
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return tree, flight, mother, other, "synthetic-a-229u", "synthetic-b-229u"


def test_configure_rejects_author_self_review(tmp_path):
    tree = _tree(tmp_path, model="gpt-5.6-luna", levels=["base"], backend="codex")
    _flight(tree)
    _configure_alta(tree)
    payload = _payload("gpt-5.6-luna")
    payload["tool_input"]["modelSelection"]["provider"] = "codex"
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "modelo no elegible" in result.stdout + result.stderr


def test_configure_rejects_registered_alta_without_author_family(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None)
    payload = _payload("opencode/base-model")
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 2
    assert "familia de autor no verificable" in result.stdout + result.stderr


def test_configure_without_model_and_without_author_family_keeps_legacy_allow(tmp_path):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None)
    payload = {
        "tool_name": TOOL,
        "tool_input": {"threadId": "thread-configure-183l"},
    }
    result = _run(payload, tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("role", ["supervisora", "orquestadora"])
def test_configure_non_reviewer_without_author_family_allows_model(tmp_path, role):
    tree = _tree(tmp_path, model="opencode/base-model", levels=["base"])
    _flight(tree)
    _configure_alta(tree, family_marker=None, role=role)
    payload = _payload("opencode/base-model")
    payload["tool_input"]["threadId"] = "thread-configure-183l"
    result = _run(payload, tree)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("role", "puesto_madre", "otro_puesto"),
    [
        ("triaje", "tr.triador", "tr.revisor"),
        ("implantacion", "im.revisor", "tr.triador"),
    ],
)
def test_configure_registered_cell_uses_mother_ladder(
    tmp_path, role, puesto_madre, otro_puesto
):
    """Configure admite A de la madre y rechaza B ajeno; mapas erróneos dejan pasar B."""
    tree, flight, mother, other, admitido, rechazado = _synthetic_configure_fixture(
        tmp_path, role
    )
    assert mother == puesto_madre
    assert other == otro_puesto
    for model, expected_rc in ((admitido, 0), (rechazado, 2)):
        payload = _payload(model)
        payload["tool_input"]["modelSelection"]["provider"] = "claude_synthetic"
        payload["tool_input"]["threadId"] = "thread-229u-configure"
        result = _run(payload, tree)
        assert result.returncode == expected_rc, result.stderr
        if expected_rc == 2:
            assert f"no pertenece a la escalera de {puesto_madre}" in (
                result.stdout + result.stderr
            )
    assert not any(
        (flight / name).exists()
        for name in (
            "reserve-receipts.jsonl",
            "reserve_receipts.jsonl",
            "registry_changes.jsonl",
        )
    )


def test_alta_account_posts_match_guard_and_checker():
    """Los dos mapas de alta son idénticos; cambiar uno solo rompe esta aserción."""
    modules = []
    for path, name in ((HOOK, "guard_alta_posts"), (CHECKER, "checker_alta_posts")):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    assert modules[0].ALTA_ACCOUNT_POSTS == modules[1].ALTA_ACCOUNT_POSTS
