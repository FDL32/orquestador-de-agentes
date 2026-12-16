"""Contract tests for the shadow-mode flight role resolver."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "flight" / "flight_roles.py"
ROLE_KEY = ROOT / "scripts" / "flight" / "roster_role_key.py"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


flight_roles = _load_module(SCRIPT, "test_flight_roles_module")


def _seal(generation, coordinator, supervisor, ancestor):
    payload = {
        "generacion": generation,
        "coordinadora": {
            "threadId": coordinator["threadId"],
            "session_code": coordinator["session_code"],
        },
        "supervisora": {
            "threadId": supervisor["threadId"],
            "session_code": supervisor["session_code"],
        },
        "ancestro": {
            "threadId": ancestor["threadId"],
            "session_code": ancestor["session_code"],
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:12]


def _roster(
    *,
    alias="orquestador",
    state="ACTIVO",
    with_relevo=False,
    next_code="c-next",
    next_thread="t-next",
):
    coordinator = {
        "session_code": "c-coord",
        "threadId": "t-coord",
        "estado": state,
        "since": "2026-12-13T00:00:00Z",
        "set_by": "test",
        "predecessor_threadId": "t-supervisor",
    }
    supervisor = {
        "session_code": "c-supervisor",
        "threadId": "t-supervisor",
        "predecessor_threadId": "t-ancestor",
        "since": "2026-12-13T00:00:00Z",
        "set_by": "test",
    }
    ancestor = {"session_code": "c-ancestor", "threadId": "t-ancestor"}
    roster = {
        "schema_version": 1,
        "flight_id": "test-flight",
        "active_roles": {
            alias: coordinator,
            "supervisor": supervisor,
            "ancestro_directo": ancestor,
        },
        "cadena_contexto": [
            {
                "cerrado_por": "test",
                "hasta": "2026-12-13T00:00:00Z",
                "session_code": "c-ancestor",
                "threadId": "t-ancestor",
            }
        ],
    }
    if with_relevo:
        next_role = {"session_code": next_code, "threadId": next_thread}
        roster["relevo"] = {
            "generacion": 4,
            "transicion": None,
            "siguiente": next_role,
            "sello": _seal(4, coordinator, supervisor, ancestor),
        }
    return roster


def _write_flight(tmp_path, roster=None, registry=None):
    flight = tmp_path / "flight"
    flight.mkdir(parents=True)
    (flight / "flight_roster.json").write_text(
        json.dumps(roster or _roster()), encoding="utf-8"
    )
    if registry is not None:
        (flight / "session_registry.json").write_text(
            json.dumps(registry), encoding="utf-8"
        )
    return flight


def _run(flight, *args, cwd=None, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--flight-dir", str(flight)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot(path: Path):
    entries = {}
    for item in sorted(path.rglob("*")):
        rel = item.relative_to(path).as_posix()
        entries[rel] = (
            item.is_dir(),
            item.stat().st_mtime_ns,
            None if item.is_dir() else hashlib.sha256(item.read_bytes()).hexdigest(),
        )
    return entries


def test_v7_delegates_to_shared_resolver_and_does_not_redeclare_keys(tmp_path):
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "resolve_orchestrator_role" in source
    assert not any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "ROLE_KEYS"
            for target in node.targets
        )
        for node in ast.walk(tree)
    )
    roster = _roster()
    roster["active_roles"]["coordinadora"] = dict(roster["active_roles"]["orquestador"])
    _write_flight(tmp_path, roster)
    assert flight_roles.check_roster(roster)[0] == 3


@pytest.mark.parametrize(
    ("mutator", "violation"),
    [
        (
            lambda r: r["active_roles"]["supervisor"].update(session_code="c-ancestor"),
            "V1",
        ),
        (
            lambda r: r["active_roles"]["orquestador"].update(threadId="t-supervisor"),
            "V1",
        ),
        (
            lambda r: r["active_roles"]["orquestador"].update(
                predecessor_threadId="wrong"
            ),
            "V2a",
        ),
        (
            lambda r: r["active_roles"]["supervisor"].update(
                predecessor_threadId="wrong"
            ),
            "V2b",
        ),
        (lambda r: r.update(cadena_contexto=[{"threadId": "wrong"}]), "V3"),
        (lambda r: r.update(cadena_contexto=[]), "V3"),
        (lambda r: r.update(cadena_contexto={}), "V3"),
        (lambda r: r["active_roles"]["orquestador"].update(estado="UNKNOWN"), "V4"),
    ],
)
def test_v1_to_v4_invariants(mutator, violation):
    roster = _roster()
    mutator(roster)
    rc, violations = flight_roles.check_roster(
        roster, registry={"orquestador_activo": "c-coord"}
    )
    assert rc == 3
    assert violation in violations


def test_v4_legacy_pending_ack_is_valid_but_stable_gate_rejects():
    roster = _roster(state="PENDIENTE_ACK")
    assert flight_roles.check_roster(
        roster, registry={"orquestador_activo": "c-coord"}
    ) == (0, [])
    assert flight_roles.check_roster(
        roster, registry={"orquestador_activo": "c-coord"}, require_stable=True
    ) == (5, ["PENDIENTE_ACK"])


def test_v4_relevo_transition_must_match_pending_state():
    pending_without_transition = _roster(state="PENDIENTE_ACK", with_relevo=True)
    rc, violations = flight_roles.check_roster(
        pending_without_transition, registry={"orquestador_activo": "c-coord"}
    )
    assert rc == 3 and "V4" in violations
    active_with_transition = _roster(with_relevo=True)
    active_with_transition["relevo"]["transicion"] = {"fase": "A"}
    rc, violations = flight_roles.check_roster(
        active_with_transition, registry={"orquestador_activo": "c-coord"}
    )
    assert rc == 3 and "V4" in violations


def test_v5_seal_is_canonical_and_legacy_omits_it():
    roster = _roster(with_relevo=True)
    assert flight_roles.check_roster(
        roster, registry={"orquestador_activo": "c-coord"}
    ) == (0, [])
    roster["relevo"]["sello"] = "0" * 12
    rc, violations = flight_roles.check_roster(
        roster, registry={"orquestador_activo": "c-coord"}
    )
    assert rc == 3 and "V5" in violations
    legacy = _roster()
    assert flight_roles.check_roster(
        legacy, registry={"orquestador_activo": "c-coord"}
    ) == (0, [])


def test_v6_is_separate_from_get_and_whoami(tmp_path):
    roster = _roster()
    flight = _write_flight(tmp_path, roster, {"orquestador_activo": "wrong"})
    result = _run(flight, "check")
    assert result.returncode == 1
    assert "PROYECCION_PENDIENTE" in result.stderr
    result = _run(flight, "get", "coordinadora", "--campo", "code")
    assert result.returncode == 0 and result.stdout.strip() == "c-coord"
    result = _run(flight, "whoami", "--thread-id", "t-coord")
    assert result.returncode == 0 and "coordinadora" in result.stdout
    (flight / "session_registry.json").unlink()
    assert _run(flight, "check").returncode == 1
    assert _run(flight, "get", "coordinadora").returncode == 0


def test_get_alias_fields_and_whoami_all_roles(tmp_path):
    roster = _roster(with_relevo=True)
    flight = _write_flight(tmp_path, roster, {"orquestador_activo": "c-coord"})
    for role, thread, code in (
        ("coordinadora", "t-coord", "c-coord"),
        ("supervisora", "t-supervisor", "c-supervisor"),
        ("ancestro", "t-ancestor", "c-ancestor"),
        ("siguiente", "t-next", "c-next"),
    ):
        result = _run(flight, "whoami", "--thread-id", thread)
        assert result.returncode == 0
        assert json.loads(result.stdout) == {"rol": role, "code": code}
    assert _run(flight, "whoami", "--thread-id", "foreign").returncode == 4
    for field, expected in (
        (None, "t-coord"),
        ("code", "c-coord"),
        ("estado", "ACTIVO"),
    ):
        args = ["get", "coordinadora"]
        if field:
            args += ["--campo", field]
        result = _run(flight, *args)
        assert result.returncode == 0 and result.stdout.strip() == expected
    alias_roster = _roster(alias="coordinadora")
    alias_flight = _write_flight(
        tmp_path / "alias", alias_roster, {"orquestador_activo": "c-coord"}
    )
    result = _run(alias_flight, "get", "coordinadora", "--campo", "code")
    assert result.returncode == 0 and result.stdout.strip() == "c-coord"


def test_get_and_whoami_fail_closed_on_bad_roster_and_missing_role(tmp_path):
    flight = _write_flight(tmp_path, _roster())
    result = _run(flight, "get", "siguiente")
    assert result.returncode == 4 and result.stdout == ""
    for bad in (None, "not-json", {"active_roles": []}):
        (flight / "flight_roster.json").write_text(
            bad if isinstance(bad, str) else json.dumps(bad), encoding="utf-8"
        )
        result = _run(flight, "get", "coordinadora")
        assert result.returncode == 2 and result.stdout == ""


def test_get_rejects_a_field_absent_from_the_requested_role(tmp_path):
    flight = _write_flight(tmp_path, _roster(), {"orquestador_activo": "c-coord"})
    result = _run(flight, "get", "supervisora", "--campo", "estado")
    assert result.returncode == 2 and result.stdout == ""


def test_whoami_does_not_answer_on_an_incoherent_roster(tmp_path):
    roster = _roster()
    roster["active_roles"]["supervisor"]["predecessor_threadId"] = "wrong"
    flight = _write_flight(tmp_path, roster, {"orquestador_activo": "c-coord"})
    result = _run(flight, "whoami", "--thread-id", "t-coord")
    assert result.returncode == 3 and result.stdout == ""


def test_require_stable_cli_for_check_and_get(tmp_path):
    flight = _write_flight(
        tmp_path, _roster(state="PENDIENTE_ACK"), {"orquestador_activo": "c-coord"}
    )
    assert _run(flight, "check").returncode == 0
    assert _run(flight, "check", "--require-stable").returncode == 5
    assert _run(flight, "get", "coordinadora", "--require-stable").returncode == 5


def test_relevo_is_additive_for_ternary_reads(tmp_path):
    legacy = _write_flight(
        tmp_path / "legacy", _roster(), {"orquestador_activo": "c-coord"}
    )
    with_relevo = _write_flight(
        tmp_path / "relevo",
        _roster(with_relevo=True),
        {"orquestador_activo": "c-coord"},
    )
    for role, thread in (
        ("coordinadora", "t-coord"),
        ("supervisora", "t-supervisor"),
        ("ancestro", "t-ancestor"),
    ):
        left = _run(legacy, "get", role)
        right = _run(with_relevo, "get", role)
        assert (left.returncode, left.stdout) == (right.returncode, right.stdout)
        left = _run(legacy, "whoami", "--thread-id", thread)
        right = _run(with_relevo, "whoami", "--thread-id", thread)
        assert (left.returncode, left.stdout) == (right.returncode, right.stdout)
    assert flight_roles.check_roster(
        _roster(with_relevo=True), registry={"orquestador_activo": "c-coord"}
    ) == (0, [])


def test_no_subcommand_writes_to_flight_dir_and_writes_are_scoped():
    source = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    forbidden_attrs = {
        "open",
        "write_text",
        "write_bytes",
        "replace",
        "copy",
        "copy2",
        "move",
        "rename",
    }
    for node in ast.walk(source):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            flagged = node.func.attr in forbidden_attrs
        elif isinstance(node.func, ast.Name):
            flagged = node.func.id == "open"
        else:
            continue
        if not flagged:
            continue
        owner = next(
            (
                parent.name
                for parent in ast.walk(source)
                if isinstance(parent, ast.FunctionDef) and node in ast.walk(parent)
            ),
            "",
        )
        assert owner == "_rehearsal"


def test_each_subcommand_preserves_flight_bytes_and_mtimes(tmp_path):
    flight = _write_flight(
        tmp_path, _roster(with_relevo=True), {"orquestador_activo": "c-coord"}
    )
    commands = [
        ("get", "coordinadora"),
        ("whoami", "--thread-id", "t-coord"),
        ("check",),
    ]
    for index, command in enumerate(commands):
        before = _snapshot(flight)
        result = _run(flight, *command)
        assert result.returncode == 0
        assert _snapshot(flight) == before
        assert not (flight / f"unexpected-{index}").exists()
    work = tmp_path / "rehearsal-work"
    work.mkdir()
    before = _snapshot(flight)
    result = _run(flight, "rehearsal", "--work-dir", str(work))
    assert result.returncode == 0
    assert _snapshot(flight) == before


def test_rehearsal_promotion_is_only_in_copies(tmp_path):
    roster = _roster(with_relevo=True, next_code="c-new", next_thread="t-new")
    flight = _write_flight(tmp_path, roster, {"orquestador_activo": "c-coord"})
    before = _snapshot(flight)
    work = tmp_path / "work"
    work.mkdir()
    result = _run(flight, "rehearsal", "--work-dir", str(work), "--simulate-promotion")
    assert result.returncode == 0
    copied = json.loads((work / "flight_roster.json").read_text(encoding="utf-8"))
    copied_roles = copied["active_roles"]
    assert copied_roles["orquestador"]["session_code"] == "c-new"
    assert copied_roles["supervisor"]["threadId"] == "t-coord"
    assert copied_roles["ancestro_directo"]["threadId"] == "t-supervisor"
    assert copied["cadena_contexto"][0]["threadId"] == "t-supervisor"
    assert copied["relevo"]["siguiente"] is None
    assert _snapshot(flight) == before
    copied_registry = json.loads(
        (work / "session_registry.json").read_text(encoding="utf-8")
    )
    assert copied_registry["orquestador_activo"] == "c-new"


def test_rehearsal_rejects_invalid_work_dirs_without_copying(tmp_path):
    flight = _write_flight(tmp_path, _roster(), {"orquestador_activo": "c-coord"})
    missing = tmp_path / "missing"
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "x").write_text("x", encoding="utf-8")
    for work in (missing, nonempty, flight / "inside"):
        if work.name == "inside":
            work.mkdir()
        result = _run(flight, "rehearsal", "--work-dir", str(work))
        assert result.returncode == 2
        assert (
            list(work.iterdir()) == []
            if work.exists() and work.name == "inside"
            else True
        )


def test_module_does_not_read_or_print_environment(tmp_path):
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    forbidden = {"environ", "getenv"}
    assert not any(
        (isinstance(node, ast.Name) and node.id in forbidden)
        or (isinstance(node, ast.Attribute) and node.attr in forbidden)
        for node in ast.walk(tree)
    )
    flight = _write_flight(tmp_path, _roster(), {"orquestador_activo": "c-coord"})
    synthetic = "SYNTHETIC_FLIGHT_ROLES_SENTINEL"
    value = "synthetic-only-value"
    env = os.environ.copy()
    env[synthetic] = value
    for args in (
        ("get", "coordinadora"),
        ("whoami", "--thread-id", "t-coord"),
        ("check",),
    ):
        result = _run(flight, *args, env=env)
        assert value not in result.stdout
        assert value not in result.stderr
    work = tmp_path / "rehearsal-work"
    work.mkdir()
    result = _run(flight, "rehearsal", "--work-dir", str(work), env=env)
    assert value not in result.stdout
    assert value not in result.stderr


def test_isolated_cold_copy_executes_without_scripts_package(tmp_path):
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    copied_script = isolated / "flight_roles.py"
    shutil.copy2(SCRIPT, copied_script)
    shutil.copy2(ROLE_KEY, isolated / "roster_role_key.py")
    coherent = _write_flight(
        tmp_path / "coherent", _roster(), {"orquestador_activo": "c-coord"}
    )
    incoherent_roster = _roster()
    incoherent_roster["active_roles"]["supervisor"]["predecessor_threadId"] = "wrong"
    incoherent = _write_flight(
        tmp_path / "incoherent", incoherent_roster, {"orquestador_activo": "c-coord"}
    )
    cold_env = os.environ.copy()
    cold_env.pop("PYTHONPATH", None)
    for flight, expected in ((coherent, 0), (incoherent, 3)):
        result = subprocess.run(
            [sys.executable, str(copied_script), "check", "--flight-dir", str(flight)],
            cwd=tmp_path,
            env=cold_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected
    isolated_module = _load_module(copied_script, "test_flight_roles_isolated_copy")
    assert isolated_module.coordinator_code(_roster()) == "c-coord"


def test_realistic_roster_shape_and_legacy_supervisor_without_estado(tmp_path):
    roster = _roster()
    roster["active_roles"]["supervisor"].pop("estado", None)
    roster["cadena_contexto"] = [
        {
            "cerrado_por": f"close-{index}",
            "hasta": f"2026-12-13T00:{index % 60:02d}:00Z",
            "session_code": "c-ancestor" if index == 0 else f"c-{index}",
            "threadId": "t-ancestor" if index == 0 else f"t-{index}",
        }
        for index in range(310)
    ]
    flight = _write_flight(tmp_path, roster, {"orquestador_activo": "c-coord"})
    assert _run(flight, "check").returncode == 0
    for role, expected in (
        ("coordinadora", "t-coord"),
        ("supervisora", "t-supervisor"),
        ("ancestro", "t-ancestor"),
    ):
        result = _run(flight, "get", role)
        assert result.returncode == 0 and result.stdout.strip() == expected
    broken = json.loads(json.dumps(roster))
    del broken["active_roles"]["supervisor"]["predecessor_threadId"]
    broken_flight = _write_flight(
        tmp_path / "broken", broken, {"orquestador_activo": "c-coord"}
    )
    rc, violations = flight_roles.check_roster(
        broken, registry={"orquestador_activo": "c-coord"}
    )
    assert rc == 3 and "V2b" in violations
    assert _run(broken_flight, "check").returncode == 3


def test_library_api_matches_cli_and_has_no_io(tmp_path):
    source = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for name in ("read_roles", "check_roster", "coordinator_code"):
        function = next(
            node
            for node in source.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
        attrs = {
            node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)
        }
        assert not names.intersection({"open", "environ", "getenv"})
        assert not attrs.intersection(
            {"read_text", "read_bytes", "open", "environ", "getenv"}
        )
    roster = _roster(with_relevo=True)
    roles = flight_roles.read_roles(roster)
    assert flight_roles.coordinator_code(roster) == "c-coord"
    assert flight_roles.check_roster(roster, {"orquestador_activo": "c-coord"}) == (
        0,
        [],
    )
    assert roles["coordinadora"]["threadId"] == "t-coord"
    bad = _roster()
    bad["active_roles"]["supervisor"]["session_code"] = "c-ancestor"
    with pytest.raises(flight_roles.RolesError) as error:
        flight_roles.read_roles(bad)
    assert error.value.rc == 3 and "V1" in error.value.violations
    with pytest.raises(flight_roles.RolesError) as error:
        flight_roles.read_roles({"active_roles": []})
    assert error.value.rc == 2 and error.value.violations
