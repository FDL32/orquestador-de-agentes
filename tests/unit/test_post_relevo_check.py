"""Tests for the post-rotation detector.

The fixtures model the three paths passed by the heartbeat and never use the
live flight files.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "flight" / "post_relevo_check.py"
)


def _load_module():
    """Load the detector module from its repository path.

    Before: the new detector path is part of the fixture repository.
    During: import the module without changing the process import path.
    After: return the loaded module for direct behavioral tests.
    """
    spec = importlib.util.spec_from_file_location("post_relevo_check", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, value: object) -> None:
    """Write a canonical JSON fixture.

    Before: path is inside a temporary test directory.
    During: serialize the value as UTF-8 JSON with one final newline.
    After: the detector can read the resulting file without normalization.
    """
    path.write_bytes((json.dumps(value, indent=2) + "\n").encode("utf-8"))


def _make_store(path: Path) -> Path:
    """Create the minimal read-only T3 projection schema for one test."""
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_threads ("
        "thread_id TEXT, project_id TEXT, title TEXT, runtime_mode TEXT, "
        "created_at TEXT, deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_runs ("
        "thread_id TEXT, status TEXT, ordinal INTEGER)"
    )
    connection.execute(
        "CREATE TABLE orchestration_v2_projection_messages ("
        "message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, "
        "created_at TEXT, payload_json TEXT)"
    )
    connection.commit()
    connection.close()
    return path


def _store_thread(path: Path, thread_id: str, *, settled: bool) -> None:
    """Add one hermetic CO row, optionally marked settled in its payload."""
    payload = {"status": "settled"} if settled else {}
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO orchestration_v2_projection_threads "
        "(thread_id, project_id, title, runtime_mode, created_at, deleted_at, "
        "payload_json, provider_instance_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            thread_id,
            "test",
            "CO fixture",
            "auto",
            "2026-11-16T17:00:00+00:00",
            None,
            json.dumps(payload),
            None,
        ),
    )
    connection.commit()
    connection.close()


def _store_message(
    path: Path, message_id: str, thread_id: str, sender_thread_id: str, created_at: str
) -> None:
    """Add a user message to the hermetic projection copy."""
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS orchestration_v2_projection_messages ("
        "message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, "
        "created_at TEXT, payload_json TEXT)"
    )
    connection.execute(
        "INSERT INTO orchestration_v2_projection_messages "
        "(message_id, thread_id, role, created_at, payload_json) VALUES (?, ?, ?, ?, ?)",
        (
            message_id,
            thread_id,
            "user",
            created_at,
            json.dumps({"senderThreadId": sender_thread_id}),
        ),
    )
    connection.commit()
    connection.close()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    """Write a fixture JSONL ledger with one object per line."""
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _t3_store(tmp_path, monkeypatch):
    """Use a temporary T3 store for every post-relevo test."""
    store = _make_store(tmp_path / "statev2.sqlite")
    monkeypatch.setenv("T3_STATE_DB", str(store))
    return store


def _write_ficha(path: Path, route: str) -> None:
    """Write the minimal real ficha shape consumed by cola_apta.

    Before: path is a temporary ficha location and route is disjoint.
    During: write a Files Likely Touched section with one route bullet.
    After: cola_apta can classify the live cell without a mocked decision.
    """
    path.write_text(
        "# Test ficha\n\n## Files Likely Touched\n\n- " + route + "\n",
        encoding="utf-8",
    )


def _fixture(tmp_path: Path, *, deadline="2026-11-16T17:07:00+00:00"):
    """Create a flight directory, operations directory, and backlog fixture.

    Before: tmp_path is an isolated pytest directory.
    During: create one active incoming coordinator and optional child sessions.
    After: return the three explicit paths and the mutable registry object.
    """
    flight = tmp_path / "flight"
    ops = tmp_path / "ops"
    flight.mkdir()
    ops.mkdir()
    registry = {
        "orquestador_activo": "CO-IN",
        "sessions": [
            {
                "code": "CO-IN",
                "role": "orquestadora",
                "started": "2026-11-16T17:00:00+00:00",
                "status": "ACTIVA (ACK medido 2026-11-16T17:00:00+00:00)",
                "post_relevo_plazo": deadline,
            },
            {
                "code": "IM-OLD",
                "role": "implantacion",
                "started": "2026-11-16T16:00:00+00:00",
                "status": "ACTIVA",
            },
        ],
    }
    _write_json(
        flight / "flight_roster.json",
        {"active_roles": {"orquestador": {"session_code": "CO-IN"}}},
    )
    _write_json(flight / "session_registry.json", registry)
    (flight / "roster_changes.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "backlog.md").write_text(
        "| Ticket | Title | Scope | State | Depends on | Reactivation |\n"
        "|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    return flight, ops, tmp_path / "backlog.md", registry


def _healthy_relevo(flight: Path, registry: dict) -> None:
    """Add two post-ACK IMs so the fixture has no unrelated post-relevo alert."""
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)


def _mark_relevo_without_package_step(flight: Path, ops: Path, paso_id: object) -> str:
    """Create the minimum real journals for a missing or present package step."""
    relevo_id = "CO-OLD->CO-IN:relevo-232v"
    _write_json(flight / "relevo_journal.json", {"relevo_id": relevo_id})
    _write_jsonl(
        flight / "roster_changes.jsonl",
        [{"change": "actor_identity", "relevo_id": relevo_id, "paso_id": paso_id}],
    )
    (ops / "relevo_pasos.jsonl").write_text("{}\n", encoding="utf-8")
    return relevo_id


@pytest.mark.parametrize("paso_id", [None, "", "   "])
def test_232v_v15b_empty_paso_id_emits_urgent_key(
    paso_id, tmp_path, monkeypatch
) -> None:
    """Null and blank actor-step identities are urgent and name the relevo."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, paso_id)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    expected_key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    matching = [call for call in calls if call[0][0] == expected_key]
    assert result.rc == 1
    assert len(matching) == 1
    assert matching[0][1]["level"] == "URGENTE"
    assert relevo_id in matching[0][0][1]


def test_232v_v15d_present_paso_id_is_silent(tmp_path, monkeypatch) -> None:
    """A non-blank actor-step identity produces no outside-package alert."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    _mark_relevo_without_package_step(flight, ops, "fase-A")
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0
    assert not any(
        call[0] == "post-relevo-CO-IN-relevo-fuera-de-guion" for call in calls
    )


def test_232v_v15e_without_package_steps_does_not_read_bad_journal(
    tmp_path, monkeypatch
) -> None:
    """Without package-step evidence, an unreadable journal stays out of scope."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    (flight / "relevo_journal.json").write_bytes(b"not-json")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0


def test_232v_v15j_bad_journal_with_package_steps_is_rc2(tmp_path) -> None:
    """Package-step evidence makes an unreadable relevo journal measurable failure."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    (ops / "relevo_pasos.jsonl").write_text("{}\n", encoding="utf-8")
    (flight / "relevo_journal.json").write_bytes(b"not-json")

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 2
    assert "relevo_journal.json" in result.message


def test_232v_v15g_rc10_retries_then_persists_relevo_id(tmp_path, monkeypatch) -> None:
    """Limited alert delivery does not consume the relevo; rc 0 does."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, None)
    outcomes = iter((10, 0))
    calls = []
    monkeypatch.setattr(
        module,
        "_alert",
        lambda *args, **kwargs: calls.append(args) or next(outcomes),
    )

    first = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    state_after_first = json.loads((ops / "post_relevo_state.json").read_text())
    second = module.evaluate(flight, ops, backlog, now="2026-11-16T17:21:00+00:00")
    state_after_second = json.loads((ops / "post_relevo_state.json").read_text())

    key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    assert first.rc == second.rc == 1
    assert [call[0] for call in calls].count(key) == 2
    assert state_after_first.get("relevo_fuera_de_guion") is None
    assert state_after_second["relevo_fuera_de_guion"] == relevo_id


def _materialize_template_latido(tmp_path: Path, output: Path) -> None:
    """Materialize one real coordinator heartbeat from the canonical template."""
    roster = tmp_path / "render-roster.json"
    _write_json(
        roster,
        {
            "active_roles": {
                "orquestador": {
                    "threadId": "mcp:launch:" + "a" * 64,
                    "session_code": "CO-IN",
                },
                "supervisor": {
                    "threadId": "mcp:launch:" + "b" * 64,
                    "session_code": "SUP-1",
                },
            },
            "cadena_contexto": [
                {
                    "threadId": "mcp:launch:" + "c" * 64,
                    "session_code": "CO-CTX",
                }
            ],
        },
    )
    root = MODULE_PATH.parents[2]
    canonical_template = (
        root / "prompts" / "vuelo_pilares_templates" / "LATIDO_PLANTILLA.md"
    )
    command = [
        sys.executable,
        str(root / "scripts" / "flight" / "render_latido.py"),
        "--from-template",
        "--template",
        str(canonical_template),
        "--roster",
        str(roster),
        "--rol",
        "coordinadora",
        "--vuelo-id",
        "vuelo-test-232l",
        "--motor-root",
        str(root),
        "--flight-dir",
        str(tmp_path / "flight"),
        "--ops-dir",
        str(tmp_path / "ops"),
        "--backlog",
        str(tmp_path / "backlog.md"),
        "--python",
        sys.executable,
        "--powershell",
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "--latido-coordinadora",
        str(tmp_path / "latido-coordinadora.md"),
        "--latido-supervisora",
        str(tmp_path / "latido-supervisora.md"),
        "--cadencia-min",
        "5",
        "--comando-cupo-opcional",
        "noop",
        "--out",
        str(output),
    ]
    result = subprocess.run(command, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout.decode("utf-8", errors="replace")


def test_wot502b_materialized_latido_has_single_generated_marker(tmp_path):
    """The complete materialized heartbeat contains one generated marker."""
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    output = _design(flight) / "LATIDO_CO-IN_v1_20261213.md"

    _materialize_template_latido(tmp_path, output)

    content = output.read_text(encoding="utf-8")
    assert content.count("<!-- GENERADO") == 1


def _design(flight: Path) -> Path:
    """Create and return the heartbeat design directory for a new fixture."""
    design = flight / "diseno"
    design.mkdir()
    return design


def test_no_marker_is_not_evaluated(tmp_path):
    """Missing deadline is an explicit fail-open result.

    Before: the incoming session has no deadline and no parseable ACK marker.
    During: evaluate the detector at a time after the expected window.
    After: return rc 0 and explain that no evaluation was possible.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path, deadline=None)
    registry["sessions"][0].pop("post_relevo_plazo")
    registry["sessions"][0]["status"] = "ACTIVA (ACK pendiente)"
    _write_json(flight / "session_registry.json", registry)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0
    assert "NO EVALUADO" in result.message


def test_wot232l_generated_latido_is_silent(tmp_path):
    """d-04/L-M1 control: a real template rendering passes parity silently."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    output = design / "LATIDO_CO-IN_v1_20261213.md"
    _materialize_template_latido(tmp_path, output)

    assert module._post_relevo_latido_check(flight, "CO-IN") is None


def test_wot232l_changed_latido_emits_sin_paridad(tmp_path, monkeypatch):
    """d-04/L-M2: the real checker rc 1 becomes an urgent detector key."""
    module = _load_module()
    flight, ops, backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    output = design / "LATIDO_CO-IN_v1_20261213.md"
    _materialize_template_latido(tmp_path, output)
    output.write_text(
        output.read_text(encoding="utf-8") + "\nmutacion\n", encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    key = "post-relevo-CO-IN-latido-sin-paridad"
    assert any(call[0] == key and "latido-sin-paridad" in call[1] for call in calls)
    assert "latido-sin-paridad" in result.message


def test_wot232l_missing_latido_emits_sin_fichero(tmp_path, monkeypatch):
    """d-04/L-M3: an existing design directory with no candidate is urgent."""
    module = _load_module()
    flight, ops, backlog, _registry = _fixture(tmp_path)
    _design(flight)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert any(call[0] == "post-relevo-CO-IN-latido-sin-fichero" for call in calls)


def test_wot232l_unreadable_latido_is_paridad_ilegible(tmp_path):
    """d-04/L-M4: the real checker rc 2 is not confused with rc 1."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    (design / "LATIDO_CO-IN_v1_20261213.md").write_text(
        "sin cabecera ni marcadores\n", encoding="utf-8"
    )

    result = module._post_relevo_latido_check(flight, "CO-IN")

    assert result is not None
    assert result[0] == "latido-paridad-ilegible"
    assert "latido-sin-paridad" not in result[0]


def test_wot232l_ambiguous_candidates_are_ilegible(tmp_path):
    """d-06/L-M8: equal date/version candidates never select the first file."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    for suffix in ("a", "b"):
        (design / f"LATIDO_CO-IN_v7_{suffix}_20261213.md").write_text(
            "irrelevante\n", encoding="utf-8"
        )

    result = module._post_relevo_latido_check(flight, "CO-IN")

    assert result is not None
    assert result[0] == "latido-paridad-ilegible"
    assert "misma fecha y version" in result[1]


def test_wot232l_selector_requires_exact_prefix(tmp_path):
    """d-06/L-M7: CO-32 does not accidentally select a CO-322 heartbeat."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    exact = design / "LATIDO_CO-32_v1_20261213.md"
    _materialize_template_latido(tmp_path, exact)
    (design / "LATIDO_CO-322_v99_20261214.md").write_text(
        "invalid newer decoy\n", encoding="utf-8"
    )

    assert module._post_relevo_latido_check(flight, "CO-32") is None


def test_wot232l_selector_excludes_supervisora_files(tmp_path):
    """d-06/L-M9: supervisor heartbeats are excluded from coordinator selection."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    exact = design / "LATIDO_CO-322_v1_20261213.md"
    _materialize_template_latido(tmp_path, exact)
    for marker in ("_sup_", "_supervisora_"):
        (design / f"LATIDO_CO-322{marker}v99_20261214.md").write_text(
            "invalid supervisor decoy\n", encoding="utf-8"
        )
    (design / "LATIDO_CO-322_v99_supervisora_20261214.md").write_text(
        "invalid supervisor decoy\n", encoding="utf-8"
    )

    assert module._post_relevo_latido_check(flight, "CO-322") is None


def test_wot232l_selector_uses_date_then_natural_version(tmp_path):
    """d-06/L-M10: newest date wins and v10 sorts after v9 naturally."""
    module = _load_module()
    flight, _ops, _backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    latest = design / "LATIDO_CO-IN_v10_20261214.md"
    _materialize_template_latido(tmp_path, latest)
    (design / "LATIDO_CO-IN_v9_20261214.md").write_text(
        "invalid lexical decoy\n", encoding="utf-8"
    )
    assert module._post_relevo_latido_check(flight, "CO-IN") is None

    older = design / "LATIDO_CO-IN_v99_20261213.md"
    older.write_text("invalid older date decoy\n", encoding="utf-8")
    assert module._post_relevo_latido_check(flight, "CO-IN") is None


def test_wot232l_old_fixture_without_design_stays_inert(tmp_path, monkeypatch):
    """d-05/L-M6: old fixtures without diseno ignore stray unreadable files."""
    module = _load_module()
    flight, ops, backlog, _registry = _fixture(tmp_path)
    (flight / "LATIDO_CO-IN_v1_20261213.md").write_text("ilegible\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert not any("latido-" in call[0] for call in calls)


def test_wot232l_alert_resolves_after_latido_regeneration(tmp_path, monkeypatch):
    """d-04/L-M5: regeneration resolves the owned heartbeat key automatically."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].append(
        {
            "code": "IM-NEW",
            "role": "implantacion",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    design = _design(flight)
    output = design / "LATIDO_CO-IN_v1_20261213.md"
    _materialize_template_latido(tmp_path, output)
    output.write_text(
        output.read_text(encoding="utf-8") + "\nmutacion\n", encoding="utf-8"
    )

    def seed_alert(key, _message, alert_dir, _session_code, *, level="URGENTE"):
        alerts = module._load_sibling("comms_alert.py")
        alerts.configure(str(alert_dir))
        alerts.mark_seen(key, level, owner="post_relevo")
        return 0

    monkeypatch.setattr(module, "_alert", seed_alert)
    first = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    assert first.rc == 1
    key = "post-relevo-CO-IN-latido-sin-paridad"
    assert key in json.loads((ops / "post_relevo_state.json").read_text())["active"]

    _materialize_template_latido(tmp_path, output)
    second = module.evaluate(flight, ops, backlog, now="2026-11-16T17:22:00+00:00")

    assert second.message == "OK: relevo atendido"
    assert key not in json.loads((ops / "post_relevo_state.json").read_text())["active"]


def test_wot232l_checker_ignores_roster_environment_override(tmp_path, monkeypatch):
    """deuda 3/L-M11: an unrelated roster env value cannot alter parity."""
    module = _load_module()
    flight, ops, backlog, _registry = _fixture(tmp_path)
    design = _design(flight)
    output = design / "LATIDO_CO-IN_v1_20261213.md"
    _materialize_template_latido(tmp_path, output)
    output.write_text(
        output.read_text(encoding="utf-8") + "\nmutacion\n", encoding="utf-8"
    )
    unrelated = tmp_path / "unrelated-roster.json"
    unrelated.write_text('{"active_roles": {}}', encoding="utf-8")
    monkeypatch.setenv("FLIGHT_ROSTER_PATH", str(unrelated))
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    alert = next(
        call for call in calls if call[0] == "post-relevo-CO-IN-latido-sin-paridad"
    )
    monkeypatch.delenv("FLIGHT_ROSTER_PATH", raising=False)
    monkeypatch.delenv("FLIGHT_LATIDO_FILES", raising=False)
    control = module._post_relevo_latido_check(flight, "CO-IN")

    assert control is not None
    assert alert[1] == f"CO-IN: {control[0]}: {control[1]}"


def test_m04_registry_with_non_object_session_is_unreadable(tmp_path):
    """m-04: post-relevo does not silently discard malformed registry rows."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].append("corrupta")
    _write_json(flight / "session_registry.json", registry)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 2
    assert result.message.startswith("ERROR: post-relevo no medible:")


def test_deadline_window_is_fail_open_until_expired(tmp_path, monkeypatch):
    """The detector does not evaluate or alert before the deadline.

    Before: the incoming session has a valid future post-rotation deadline.
    During: evaluate at a timestamp inside the seven-minute window.
    After: return rc 0 without creating detector alert state.
    """
    module = _load_module()
    flight, ops, backlog, _ = _fixture(tmp_path)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:06:59+00:00")
    expired = module.evaluate(flight, ops, backlog, now="2026-11-16T17:07:00+00:00")

    assert result.rc == 0
    assert "NO EVALUADO" in result.message
    assert expired.rc == 1
    assert calls


def test_less_than_two_live_ims_triggers_alert(tmp_path, monkeypatch):
    """An expired handoff with one live IM emits one post-rotation alert.

    Before: the deadline has passed and only one canonical live IM exists.
    During: evaluate using explicit paths and a fake alert backend.
    After: rc 1 and a single post-relevo key are reported.
    """
    module = _load_module()
    flight, ops, backlog, _ = _fixture(tmp_path)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert "menos de 2 IM" in result.message
    assert "post-relevo-CO-IN" in result.message
    assert "scripts/flight/post_relevo_check.py" in result.message
    assert calls[0][0] == "post-relevo-CO-IN"
    assert calls[0][1] in result.message
    assert calls[0][2:] == (ops, "CO-IN")
    state = json.loads((ops / "post_relevo_state.json").read_text(encoding="utf-8"))
    assert state["active"] == ["post-relevo-CO-IN"]


def test_wot248f_nivel_base_aviso_y_integridad_urgente(
    tmp_path, monkeypatch, _t3_store
):
    """D6: la clave base y la de P24 son AVISO; las de integridad, URGENTE.

    Before: el fixture representa un relevo vencido con una clave base activa.
    During: intercepta las llamadas a _alert y evalúa el detector con sus rutas temporales.
    After: base y -p24 (limpieza de hilos, sin decision del usuario) usan AVISO y
    cualquier clave de integridad conserva URGENTE.
    """
    module = _load_module()
    base_root = tmp_path / "base"
    base_root.mkdir()
    flight, ops, backlog, _ = _fixture(base_root)
    base_calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: base_calls.append((args, kwargs)) or 0
    )
    base_result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    assert base_result.rc == 1
    base = next(call for call in base_calls if call[0][0] == "post-relevo-CO-IN")
    assert base[1]["level"] == "AVISO"

    integrity_root = tmp_path / "integridad"
    integrity_root.mkdir()
    flight, ops, backlog, registry = _fixture(integrity_root)
    _add_relevo_rows(registry)
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=True)
    _store_message(
        _t3_store,
        "message-at-seat-wot248f",
        "thread-co-out",
        "thread-im-old",
        "2026-11-16T17:00:00+00:00",
    )
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    _write_jsonl(flight / "registry_changes.jsonl", [])
    integrity_calls = []
    monkeypatch.setattr(
        module,
        "_alert",
        lambda *args, **kwargs: integrity_calls.append((args, kwargs)) or 0,
    )
    integrity_result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00"
    )
    assert integrity_result.rc == 1
    levels = {args[0]: kwargs["level"] for args, kwargs in integrity_calls}
    integrity = {
        key: level
        for key, level in levels.items()
        if key not in ("post-relevo-CO-IN", "post-relevo-CO-IN-p24")
    }
    assert integrity
    assert set(integrity.values()) == {"URGENTE"}


def test_p24_alert_is_aviso(tmp_path, monkeypatch):
    """Un CO sin asentar no pide ninguna decision: no debe interrumpir al usuario.

    Before: hay un CO activo fuera de la terna tras un relevo.
    During: evalua el detector capturando el nivel de cada alerta.
    After: la clave -p24 se emite como AVISO (registrada, sin toast ni Telegram).
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].append(
        {
            "code": "CO-OUT-1",
            "role": "orquestadora",
            "threadId": "co-out-1",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    levels = {}
    monkeypatch.setattr(
        module,
        "_alert",
        lambda *args, **kwargs: levels.update({args[0]: kwargs["level"]}) or 0,
    )

    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert levels["post-relevo-CO-IN-p24"] == "AVISO"


def test_reporta_a_counts_created_session_not_launched_by(tmp_path, monkeypatch):
    """The created-session branch uses reporta_a as its only parent field.

    Before: a new TR has a matching reporta_a but a different launched_by.
    During: evaluate after the incoming coordinator deadline.
    After: no-created is false and the remaining live-IM branch is observable.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
                "launched_by": "WRONG-PARENT",
            },
            {
                "code": "TR-NEW-1",
                "role": "triaje",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
                "launched_by": "WRONG-PARENT",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert "sin creados" not in result.reasons


def test_no_created_branch_triggers_with_two_live_ims(tmp_path, monkeypatch):
    """The no-created branch is independent from the live-IM threshold.

    Before: two live IMs satisfy the count but no IM/TR reports to the entrant.
    During: evaluate after the measured deadline.
    After: rc 1 contains only the no-created reason.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].append(
        {
            "code": "IM-SECOND",
            "role": "implantacion",
            "started": "2026-11-16T16:01:00+00:00",
            "status": "ACTIVA",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("sin IM/TR creados tras el ACTIVO con reporta_a",)


def test_unclaimed_apta_ticket_triggers_its_own_branch(tmp_path, monkeypatch):
    """An eligible unbriefed backlog row is an independent trigger.

    Before: live IM count and post-ACTIVO creations are both healthy.
    During: make the read-only cola_apta result expose one unclaimed APTA row.
    After: only the APTA reason remains and the detector returns rc 1.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"][1]["slot"] = "implantacion-970a"
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "slot": "implantacion-971a",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "slot": "implantacion-972a",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    registry["sessions"].append(
        {
            "code": "TR-NEW",
            "role": "triaje",
            "started": "2026-11-16T17:08:30+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    backlog.write_text(
        "| Prioridad | Ticket | Titulo | Scope | Estado | Depende de | Origen | Reactivation |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| Alta | WOT-2026-999a | Ready ticket | scripts/new.py | pending | - | test | - |\n",
        encoding="utf-8",
    )
    _write_ficha(tmp_path / "FICHA_WOT-2026-999a.md", "scripts/new.py")
    _write_ficha(tmp_path / "FICHA_WOT-2026-970a.md", "scripts/old.py")
    _write_ficha(tmp_path / "FICHA_WOT-2026-971a.md", "scripts/a.py")
    _write_ficha(tmp_path / "FICHA_WOT-2026-972a.md", "scripts/b.py")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("ficha APTA sin brief",)


def test_resolution_appends_public_ledger_row(tmp_path, monkeypatch):
    """Resolving a real alert appends the post-relevo ledger resolution row.

    Before: a real comms_alert state is seeded without displaying a toast.
    During: trigger, then clear the condition and evaluate the clean tick.
    After: the ledger contains one nine-field RESOLVED row for the detector.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)

    def seed_alert(key, _message, alert_dir, _session_code, *, level="URGENTE"):
        alerts = module._load_sibling("comms_alert.py")
        alerts.configure(str(alert_dir))
        alerts.mark_seen(key, level, owner="post_relevo")
        return 0

    monkeypatch.setattr(module, "_alert", seed_alert)
    first = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    assert first.rc == 1

    registry["sessions"].append(
        {
            "code": "IM-NEW",
            "role": "implantacion",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    clean = module.evaluate(flight, ops, backlog, now="2026-11-16T17:22:00+00:00")

    assert clean.rc == 0
    rows = [
        json.loads(line)
        for line in (ops / "comms_ledger.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    resolution = rows[-1]
    assert set(resolution) == {
        "ts",
        "by",
        "a",
        "modo",
        "resultado",
        "error",
        "providerInstanceId",
        "mensaje_id",
        "nota",
    }
    assert resolution["by"] == "post_relevo"
    assert resolution["mensaje_id"].startswith("post_relevo:")
    assert resolution["resultado"] == "RESOLVED"


def test_alert_key_is_stable_and_public_backoff_handles_repetition(
    tmp_path, monkeypatch
):
    """A repeated condition is delegated each tick to the public alert flow.

    Before: the same expired condition is evaluated twice.
    During: the fake alert backend records event and resolution operations.
    After: the public comms flow receives both ticks and the clean tick resolves the key.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    events = []
    monkeypatch.setattr(
        module,
        "_alert",
        lambda *args, **kwargs: events.append(("event", args)) or 0,
    )
    first = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    second = module.evaluate(flight, ops, backlog, now="2026-11-16T17:21:00+00:00")
    assert first.rc == second.rc == 1
    assert len(events) == 2

    registry["sessions"].append(
        {
            "code": "IM-NEW-2",
            "role": "implantacion",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    clean = module.evaluate(flight, ops, backlog, now="2026-11-16T17:22:00+00:00")
    assert clean.rc == 0
    assert json.loads((ops / "post_relevo_state.json").read_text())["active"] == []


def _real_alert_loader(module, monkeypatch):
    """Keep post-relevo alerting real while silencing only desktop PowerShell."""
    real_load = module._load_sibling
    alerts = real_load("comms_alert.py")
    monkeypatch.setattr(alerts, "notify", lambda *args, **kwargs: 0)

    def load(name):
        return alerts if name == "comms_alert.py" else real_load(name)

    monkeypatch.setattr(module, "_load_sibling", load)
    return alerts


_MISSING = object()


def _write_actor_identity(flight: Path, relevo_id: str, *, paso_id=_MISSING) -> None:
    """Write one actor identity row with an optional literal field omission."""
    row = {"change": "actor_identity", "relevo_id": relevo_id}
    if paso_id is not _MISSING:
        row["paso_id"] = paso_id
    (flight / "roster_changes.jsonl").write_text(
        json.dumps(row) + "\n", encoding="utf-8"
    )


def test_232v_v15a_missing_paso_id_uses_real_event(tmp_path, monkeypatch) -> None:
    """A legacy identity row without the field reaches the real alert event."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, None)
    _write_actor_identity(flight, relevo_id)
    alerts = _real_alert_loader(module, monkeypatch)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    ledger = [
        json.loads(line)
        for line in (ops / "comms_ledger.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert result.rc == 1
    assert any(
        row.get("a") == key and row.get("resultado") == "ALERT" for row in ledger
    )
    assert alerts.load_state()["event:" + key]["owner"] == "post_relevo"


def test_232v_v15c_only_other_relevo_identity_still_alerts(
    tmp_path, monkeypatch
) -> None:
    """An actor identity from another relevo does not satisfy the current one."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, None)
    _write_actor_identity(flight, "otro-relevo", paso_id="fase-A")
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    assert result.rc == 1
    assert any(call[0] == key and relevo_id in call[1] for call in calls)


def test_232v_v15d_present_paso_id_is_not_active(tmp_path, monkeypatch) -> None:
    """A valid package step is silent and leaves no owned urgent key active."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    _mark_relevo_without_package_step(flight, ops, "fase-A")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    state_path = ops / "post_relevo_state.json"
    state = (
        json.loads(state_path.read_text()) if state_path.exists() else {"active": []}
    )
    assert result.rc == 0
    assert "post-relevo-CO-IN-relevo-fuera-de-guion" not in state["active"]


def test_232v_v15f_real_ledger_resolves_and_preserves_relevo(
    tmp_path, monkeypatch
) -> None:
    """The real event and resolution ledger complete the second tick."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, None)
    alerts = _real_alert_loader(module, monkeypatch)

    first = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    _write_actor_identity(flight, relevo_id, paso_id="fase-A")
    second = module.evaluate(flight, ops, backlog, now="2026-11-16T17:21:00+00:00")

    key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    state = json.loads((ops / "post_relevo_state.json").read_text())
    ledger = [
        json.loads(line)
        for line in (ops / "comms_ledger.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert first.rc == 1
    assert second.rc == 0
    assert key not in state["active"]
    assert state["relevo_fuera_de_guion"] == relevo_id
    assert any(
        row.get("a") == key and row.get("resultado") == "RESOLVED" for row in ledger
    )
    assert alerts.load_state().get("event:" + key) is None


def test_232v_v15h_dry_run_does_not_store_relevo_id(tmp_path, monkeypatch) -> None:
    """Dry-run may report the key but never consumes its relevo identifier."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    relevo_id = _mark_relevo_without_package_step(flight, ops, None)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", alert_dry_run=True
    )

    state = json.loads((ops / "post_relevo_state.json").read_text())
    assert result.rc == 1
    assert state.get("relevo_fuera_de_guion") != relevo_id


def test_232v_v15i_new_relevo_without_identity_alerts_again(
    tmp_path, monkeypatch
) -> None:
    """A different journal relevo is not suppressed by the previous saved id."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    old_id = _mark_relevo_without_package_step(flight, ops, None)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )
    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    new_id = "CO-OTHER->CO-IN:relevo-232v-2"
    _write_json(flight / "relevo_journal.json", {"relevo_id": new_id})
    _write_actor_identity(flight, "otro-relevo", paso_id="fase-A")

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:21:00+00:00")

    key = "post-relevo-CO-IN-relevo-fuera-de-guion"
    assert old_id != new_id
    assert result.rc == 1
    assert sum(call[0] == key for call in calls) == 2


def test_232v_v15j_absent_journal_is_named_rc2(tmp_path) -> None:
    """Package-step evidence with no relevo journal is a named rc-2 error."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _healthy_relevo(flight, registry)
    (ops / "relevo_pasos.jsonl").write_text("{}\n", encoding="utf-8")

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 2
    assert "relevo_journal.json" in result.message


def test_232v_v17b_norma_has_exact_relevo_flow(tmp_path) -> None:
    """The normative section contains A-03 once and the exact ordered flow."""
    path = (
        Path(__file__).resolve().parents[2]
        / ".agent/rules/common/arranque_coordinadora_agnostica.md"
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    title = "## Monitorizacion de contexto y planificacion del relevo"
    index = lines.index(title)
    section = "\n".join(lines[index : index + 10])
    flow = [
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
    ]
    positions = [section.index(f"`{step}`") for step in flow]
    assert lines[index - 1].startswith("<!-- ACTIVIDAD: A-03")
    assert sum("ACTIVIDAD: A-03" in line for line in lines) == 1
    assert positions == sorted(positions)
    assert "scripts/flight/rotate_coordinator_real.py" not in section
    assert "render_latido.py --from-template" not in section
    assert "--parity --latido-file" not in section
    control = "scripts/flight/post_relevo_check.py#relevo-fuera-de-guion"
    a03 = next(line for line in lines if "ACTIVIDAD: A-03" in line)
    a04 = next(line for line in lines if "ACTIVIDAD: A-04" in line)
    assert "dueno=aqui" in a03
    assert f"control={control}" in a03
    assert f"control={control}" in a04
    assert "control=ninguno" not in a03 + a04


def test_m07_p24_se_anade_con_otra_razon_y_separa_dos_co(tmp_path, monkeypatch):
    """m-07: P24 no depende de reasons vacio y agrega todos los CO en una clave."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "CO-OUT-1",
                "role": "orquestadora",
                "threadId": "co-out-1",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
            },
            {
                "code": "CO-OUT-2",
                "role": "orquestadora",
                "threadId": "co-out-2",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    keys = {call[0] for call in calls}
    assert "menos de 2 IM vivos" in result.message
    assert keys == {
        "post-relevo-CO-IN",
        "post-relevo-CO-IN-p24",
    }
    assert len([call for call in calls if call[0] == "post-relevo-CO-IN-p24"]) == 1
    assert "CO-OUT-1, CO-OUT-2" in result.message


def test_m07_p24_resuelve_solo_co_desaparecido(tmp_path, monkeypatch):
    """m-07: desaparecer todos los CO resuelve la clave P24 agregada."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "CO-OUT-1",
                "role": "orquestadora",
                "threadId": "co-out-1",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
            },
            {
                "code": "CO-OUT-2",
                "role": "orquestadora",
                "threadId": "co-out-2",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(("alert", args)) or 0
    )
    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    registry["sessions"] = [
        item
        for item in registry["sessions"]
        if item["code"] not in {"CO-OUT-1", "CO-OUT-2"}
    ]
    _write_json(flight / "session_registry.json", registry)
    monkeypatch.setattr(
        module, "_resolve", lambda *args, **kwargs: calls.append(("resolve", args)) or 0
    )
    module.evaluate(flight, ops, backlog, now="2026-11-16T17:21:00+00:00")

    resolved = {args[0] for kind, args in calls if kind == "resolve"}
    assert resolved == {"post-relevo-CO-IN-p24"}


def test_m07_p24_detecta_co_asentable_fuera_de_la_terna(tmp_path, monkeypatch):
    """m-07: el tick posterior a gracia mide una CO asentable fuera de la terna."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].append(
        {
            "code": "IM-NEW-1",
            "role": "implantacion",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    registry["sessions"].append(
        {
            "code": "IM-NEW-2",
            "role": "implantacion",
            "started": "2026-11-16T17:08:30+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
        }
    )
    registry["sessions"].append(
        {
            "code": "CO-OUT",
            "role": "orquestadora",
            "threadId": "co-out-thread",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert "CO asentable fuera de la terna" in result.message
    assert calls


def test_p24_uses_t3_settlement_not_registry_status(tmp_path, monkeypatch, _t3_store):
    """CASCADA is current unless the T3 row itself says settled."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "CO-OUT",
                "role": "orquestadora",
                "threadId": "co-out-thread",
                "status": "CASCADA DE CONTEXTO (consultable)",
            },
            {
                "code": "CO-SET",
                "role": "orquestadora",
                "threadId": "co-set-thread",
                "status": "ACTIVA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "co-out-thread", settled=False)
    _store_thread(_t3_store, "co-set-thread", settled=True)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert "CO-OUT" in result.message
    assert "CO-SET" not in result.message


def test_p24_terna_contexto_head_is_inside_triad(tmp_path, monkeypatch, _t3_store):
    """A readable context head is excluded from P24 like an active role."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    roster = {
        "active_roles": {"orquestador": {"session_code": "CO-IN"}},
        "cadena_contexto": [
            {"threadId": "co-ancestor-thread", "session_code": "CO-ANC"}
        ],
    }
    _write_json(flight / "flight_roster.json", roster)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "CO-ANC",
                "role": "orquestadora",
                "threadId": "co-ancestor-thread",
                "status": "ACTIVA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "co-ancestor-thread", settled=False)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert "CO-ANC" not in result.message


@pytest.mark.parametrize("kind", ["missing", "corrupt"], ids=["missing", "corrupt"])
def test_p24_store_t3_no_medido_is_fail_closed(tmp_path, monkeypatch, kind):
    """An expired tick cannot return clean when T3 is unavailable."""
    module = _load_module()
    flight, ops, backlog, _ = _fixture(tmp_path)
    path = tmp_path / ("missing.sqlite" if kind == "missing" else "broken.sqlite")
    if kind == "corrupt":
        path.write_bytes(b"not sqlite")
    monkeypatch.setenv("T3_STATE_DB", str(path))

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc != 0
    assert "store T3 no medido" in result.message


def test_main_uses_explicit_store_before_environment(tmp_path, monkeypatch, capsys):
    """The optional CLI store is selected and remains read-only."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "CO-OUT",
                "role": "orquestadora",
                "threadId": "co-out-thread",
                "status": "ACTIVA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    explicit = _make_store(tmp_path / "explicit.sqlite")
    env_store = _make_store(tmp_path / "env.sqlite")
    _store_thread(explicit, "co-out-thread", settled=True)
    _store_thread(env_store, "co-out-thread", settled=False)
    monkeypatch.setenv("T3_STATE_DB", str(env_store))
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)
    explicit_before = explicit.read_bytes()
    env_before = env_store.read_bytes()
    common = [
        "--flight-dir",
        str(flight),
        "--ops-dir",
        str(ops),
        "--backlog",
        str(backlog),
        "--now",
        "2026-11-16T17:20:00+00:00",
    ]

    explicit_rc = module.main([*common, "--store", str(explicit)])
    explicit_output = capsys.readouterr().out
    env_rc = module.main(common)
    env_output = capsys.readouterr().out

    assert explicit_rc == 0
    assert "CO-OUT" not in explicit_output
    assert env_rc == 1
    assert "CO-OUT" in env_output
    assert explicit.read_bytes() == explicit_before
    assert env_store.read_bytes() == env_before


def test_p24_historic_registry_is_sane_without_toast(tmp_path, monkeypatch, _t3_store):
    """P24 ignores a realistic registry of historical cascade rows.

    Before: the isolated registry contains one active entrant, two live IMs, and
        approximately one hundred historical CO rows using production status text.
    During: run the real comms_alert event path with its notify operation disabled
        through the module API, so no desktop toast can be emitted.
    After: the sane registry produces no P24 alert and the alert ledger has no rows.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    incoming = registry["sessions"][0]
    incoming["post_relevo_plazo"] = "2026-11-16T17:07:00+00:00"
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
        ]
    )
    historical = ["CASCADA DE CONTEXTO", "SETTLED", "CASCADA ASENTADA EN T3"]
    registry["sessions"].extend(
        {
            "code": f"CO-HIST-{index:03d}",
            "role": "orquestadora",
            "threadId": f"co-hist-{index:03d}",
            "started": "2026-11-16T16:00:00+00:00",
            "status": historical[index % len(historical)],
        }
        for index in range(100)
    )
    _write_json(flight / "session_registry.json", registry)
    for index in range(100):
        _store_thread(_t3_store, f"co-hist-{index:03d}", settled=True)
    alerts = module._load_sibling("comms_alert.py")
    alerts.configure(str(ops))
    monkeypatch.setattr(alerts, "notify", lambda *args, **kwargs: 0)
    load_sibling = module._load_sibling
    monkeypatch.setattr(
        module,
        "_load_sibling",
        lambda name: alerts if name == "comms_alert.py" else load_sibling(name),
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0
    assert "P24" not in result.message
    assert not (ops / "comms_ledger.jsonl").exists()


def test_p24_uses_one_aggregated_alert_for_all_current_cos(tmp_path, monkeypatch):
    """P24 emits one aggregated alert, retaining every current CO identity."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"].extend(
        [
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": "CO-IN",
            },
            {
                "code": "CO-OUT-1",
                "role": "orquestadora",
                "threadId": "co-out-1",
                "status": "ACTIVA",
            },
            {
                "code": "CO-OUT-2",
                "role": "orquestadora",
                "threadId": "co-out-2",
                "status": "SUPERVISORA",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append(args) or 0
    )

    module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    p24_calls = [call for call in calls if call[0].endswith("-p24")]
    assert len(p24_calls) == 1
    assert "CO-OUT-1, CO-OUT-2" in p24_calls[0][1]


def _add_relevo_rows(registry, *, incoming="CO-IN", outgoing="CO-OUT"):
    """Add an outgoing coordinator and healthy post-relevo capacity rows."""
    registry["sessions"][0]["supersedes"] = outgoing
    next(item for item in registry["sessions"] if item["code"] == "IM-OLD")[
        "threadId"
    ] = "thread-im-old"
    registry["sessions"].extend(
        [
            {
                "code": outgoing,
                "role": "orquestadora",
                "threadId": "thread-co-out",
                "started": "2026-11-16T16:00:00+00:00",
                "status": "ASENTADA",
            },
            {
                "code": "IM-NEW-1",
                "role": "implantacion",
                "threadId": "thread-im-new-1",
                "started": "2026-11-16T17:08:00+00:00",
                "status": "ACTIVA",
                "reporta_a": incoming,
            },
            {
                "code": "IM-NEW-2",
                "role": "implantacion",
                "threadId": "thread-im-new-2",
                "started": "2026-11-16T17:08:30+00:00",
                "status": "ACTIVA",
                "reporta_a": incoming,
            },
        ]
    )


def _prepare_transferred_inherited(
    flight: Path, registry: dict[str, Any], store: Path
) -> None:
    """Materialize inherited sessions and their real registry transfer rows."""
    inherited = next(
        item for item in registry["sessions"] if item["code"] == "IM-NEW-1"
    )
    inherited.update(
        {
            "code": "IM-HEREDADO-1",
            "threadId": "thread-im-heredado-1",
            "started": "2026-11-16T16:00:00+00:00",
            "reporta_a": "CO-IN",
        }
    )
    inherited_two = dict(inherited)
    inherited_two.update({"code": "IM-HEREDADO-2", "threadId": "thread-im-heredado-2"})
    registry["sessions"] = [
        item
        for item in registry["sessions"]
        if item["code"] not in {"IM-NEW-1", "IM-NEW-2"}
    ] + [inherited, inherited_two]
    _write_json(flight / "session_registry.json", registry)
    _store_thread(store, "thread-co-out", settled=True)
    _write_jsonl(
        flight / "registry_changes.jsonl",
        [
            {
                "change": "traspaso",
                "detail": (
                    f"code={code} reporta_a CO-OUT -> CO-IN "
                    f"mensaje_id=traspaso-{code}-CO-IN"
                ),
            }
            for code in ("IM-HEREDADO-1", "IM-HEREDADO-2")
        ],
    )


def test_asiento_sin_drenar_alerts_when_outgoing_is_settled_without_drainage(
    tmp_path, monkeypatch, _t3_store
):
    """D-04/H7: a settled outgoing with traffic at its seat emits the urgent."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=True)
    _store_message(
        _t3_store,
        "message-at-seat",
        "thread-co-out",
        "thread-im-old",
        "2026-11-16T17:00:00+00:00",
    )
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    _write_jsonl(flight / "registry_changes.jsonl", [])
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert any("asiento-sin-drenar" in args[0] for args, _ in calls)
    assert any("asiento-sin-drenar" in reason for reason in result.reasons)


def test_wot248k_traspaso_nace_aviso_escala_en_900_y_ack_no_escala(tmp_path):
    module = _load_module()
    ops = tmp_path / "ops"
    ops.mkdir()
    event_name = "CO-1-traspaso-pendiente"
    (ops / "comms_alert_state.json").write_text(
        json.dumps(
            {
                "event:" + event_name: {
                    "level": "AVISO",
                    "first": 100.0,
                    "last": 100.0,
                    "n": 1,
                    "acked": False,
                }
            }
        ),
        encoding="utf-8",
    )
    assert module._traspaso_level(event_name, ops, now=999.0) == "AVISO"
    assert module._load_sibling("comms_alert.py")
    (ops / "comms_alert_state.json").write_text(
        json.dumps(
            {
                "event:" + event_name: {
                    "level": "AVISO",
                    "first": 100.0,
                    "last": 100.0,
                    "n": 1,
                    "acked": False,
                }
            }
        ),
        encoding="utf-8",
    )
    alerts = module._load_sibling("comms_alert.py")
    alerts.configure(str(ops))
    assert alerts.traspaso_estado(event_name, now=1000.0)["age"] == 900.0
    assert module._traspaso_level(event_name, ops, now=1000.0) == "URGENTE"
    (ops / "comms_alert_state.json").write_text(
        json.dumps(
            {
                "event:" + event_name: {
                    "level": "AVISO",
                    "first": 100.0,
                    "last": 100.0,
                    "n": 1,
                    "acked": True,
                }
            }
        ),
        encoding="utf-8",
    )
    assert module._traspaso_level(event_name, ops, now=5000.0) == "AVISO"


def test_traspaso_pendiente_alerts_live_session_still_reporting_outgoing(
    tmp_path, monkeypatch, _t3_store
):
    """D-04: after the deadline, a live IM/TR still on the outgoing is urgent."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    registry["sessions"].append(
        {
            "code": "TR-OLD",
            "role": "triaje",
            "threadId": "thread-tr-old",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=False)
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    _write_jsonl(flight / "registry_changes.jsonl", [])
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    pending = next(call for call in calls if "traspaso-pendiente" in call[0][0])
    assert pending[1]["level"] == "AVISO"
    assert any("TR-OLD" in reason for reason in result.reasons)
    observed = module._parse_ts("2026-11-16T17:20:00+00:00").timestamp()
    (ops / "comms_alert_state.json").write_text(
        json.dumps(
            {
                "event:post-relevo-CO-IN-traspaso-pendiente": {
                    "level": "AVISO",
                    "first": observed - 900,
                    "last": observed - 900,
                    "n": 1,
                    "acked": False,
                }
            }
        ),
        encoding="utf-8",
    )
    calls.clear()
    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    pending = next(call for call in calls if "traspaso-pendiente" in call[0][0])
    assert pending[1]["level"] == "URGENTE"


def test_supervisora_regex_matches_flight_stall_check_reference():
    """The post-relevo UUID marker stays aligned with the flight reference."""
    module = _load_module()
    path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "flight"
        / "flight_stall_check.py"
    )
    spec = importlib.util.spec_from_file_location("flight_stall_check_reference", path)
    assert spec is not None and spec.loader is not None
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)

    assert module._SUPERVISORA_ORDER_UUID_RE.pattern == (
        reference._SUPERVISORA_ORDER_UUID_RE.pattern
    )
    assert module._SUPERVISORA_ORDER_UUID_RE.flags == (
        reference._SUPERVISORA_ORDER_UUID_RE.flags
    )


def test_supervisora_puesto_marker_excludes_traspaso_pendiente(
    tmp_path, monkeypatch, _t3_store
):
    """A marked TR reporting to a supervisora is excluded from pending."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    next(item for item in registry["sessions"] if item["code"] == "CO-OUT")["role"] = (
        "supervisora"
    )
    registry["sessions"].append(
        {
            "code": "TR-SUPERVISORA",
            "role": "triaje",
            "threadId": "thread-tr-supervisora",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
            "nota": "puesto_supervisora:CO-OUT",
            "celda_asignacion": {
                "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
            },
        }
    )
    registry["sessions"].append(
        {
            "code": "IM-SUPERVISORA",
            "role": "implantacion",
            "threadId": "thread-im-supervisora",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
            "nota": "puesto_supervisora:CO-OUT",
            "celda_asignacion": {
                "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
            },
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert not any(
        code in reason
        for reason in result.reasons
        if "traspaso-pendiente" in reason
        for code in ("TR-SUPERVISORA", "IM-SUPERVISORA")
    )


def test_supervisora_puesto_marker_excludes_created_after(
    tmp_path, monkeypatch, _t3_store
):
    """A marked TR reporting to a supervisora is excluded from created-after."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"][0]["role"] = "supervisora"
    registry["sessions"].append(
        {
            "code": "TR-SUPERVISORA",
            "role": "triaje",
            "threadId": "thread-tr-supervisora",
            "started": "2026-11-16T17:08:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
            "nota": "puesto_supervisora:CO-IN",
            "celda_asignacion": {
                "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
            },
        }
    )
    registry["sessions"].append(
        {
            "code": "IM-SUPERVISORA",
            "role": "implantacion",
            "threadId": "thread-im-supervisora",
            "started": "2026-11-16T17:08:30+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-IN",
            "nota": "puesto_supervisora:CO-IN",
            "celda_asignacion": {
                "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
            },
        }
    )
    _write_json(flight / "session_registry.json", registry)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert "sin IM/TR creados tras el ACTIVO con reporta_a" in result.reasons


def test_missing_marker_still_counts_as_coordinator_capacity(
    tmp_path, monkeypatch, _t3_store
):
    """A supervisora parent without its marker does not exclude the TR."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    next(item for item in registry["sessions"] if item["code"] == "CO-OUT")["role"] = (
        "supervisora"
    )
    registry["sessions"].append(
        {
            "code": "TR-UNMARKED",
            "role": "triaje",
            "threadId": "thread-tr-unmarked",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert any("TR-UNMARKED" in reason for reason in result.reasons)


_226K_NOTE_MISSING = object()


def _226k_supervisora_row(code, role, *, note_marker=True, note=_226K_NOTE_MISSING):
    """Build one toy active IM/TR row reporting to the outgoing supervisor.

    Before: the caller supplies a role and optional note shape.
    During: create one active row with a valid toy supervisor order.
    After: return the mutable row for a focused detector fixture.
    """
    row = {
        "code": code,
        "role": role,
        "threadId": f"thread-{code.casefold()}",
        "started": "2026-11-16T16:30:00+00:00",
        "status": "ACTIVA",
        "reporta_a": "CO-OUT",
        "celda_asignacion": {
            "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
        },
    }
    if note_marker and note is _226K_NOTE_MISSING:
        row["nota"] = "puesto_supervisora:CO-OUT"
    elif note is not _226K_NOTE_MISSING:
        row["nota"] = note
    return row


def _226k_pending_result(tmp_path, monkeypatch, store, rows):
    """Evaluate a toy outgoing-supervisor registry and return its result.

    Before: ``rows`` are toy IM/TR rows and ``tmp_path`` is isolated.
    During: materialize the outgoing supervisor and run one detector tick.
    After: return the detector result without touching real flight artifacts.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    next(item for item in registry["sessions"] if item["code"] == "CO-OUT")["role"] = (
        "supervisora"
    )
    registry["sessions"].extend(rows)
    _write_json(flight / "session_registry.json", registry)
    _store_thread(store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)
    return module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")


def _226k_pending_codes(result):
    """Extract the exact pending-code list from the detector reason.

    Before: ``result`` contains a pending-transfer reason.
    During: isolate the text between the outgoing list and its semicolon.
    After: return the exact ordered code list used by the assertions.
    """
    reason = next(reason for reason in result.reasons if "traspaso-pendiente" in reason)
    listed = reason.split("vivos en la saliente ", 1)[1].split(";", 1)[0]
    return listed.split(", ") if listed else []


def test_226k_unmarked_row_is_claimed(tmp_path, monkeypatch, _t3_store) -> None:
    """Before: IM and TR report to a supervisor without a note marker.

    During: evaluate the outgoing-supervisor pending transfer.
    After: both rows remain claimed by the coordinator.
    """
    rows = [
        _226k_supervisora_row("IM-226K-1", "implantacion", note_marker=False),
        _226k_supervisora_row("TR-226K-1", "triaje", note_marker=False),
    ]
    result = _226k_pending_result(tmp_path, monkeypatch, _t3_store, rows)
    assert _226k_pending_codes(result) == ["IM-226K-1", "TR-226K-1"]


def test_226k_marked_row_is_not_claimed(tmp_path, monkeypatch, _t3_store) -> None:
    """Before: one IM has the exact marker and one does not.

    During: evaluate pending transfer ownership.
    After: only the unmarked IM is claimed.
    """
    rows = [
        _226k_supervisora_row("IM-226K-MARKED", "implantacion"),
        _226k_supervisora_row("IM-226K-PLAIN", "implantacion", note_marker=False),
    ]
    result = _226k_pending_result(tmp_path, monkeypatch, _t3_store, rows)
    assert _226k_pending_codes(result) == ["IM-226K-PLAIN"]


def test_226k_alert_says_how_to_mark(tmp_path, monkeypatch, _t3_store) -> None:
    """Before: an outgoing supervisor has one unmarked live row.

    During: evaluate the pending-transfer alert.
    After: its final instruction names the exact note command.
    """
    row = _226k_supervisora_row("IM-226K-ALERT", "implantacion", note_marker=False)
    result = _226k_pending_result(tmp_path, monkeypatch, _t3_store, [row])
    assert _226k_pending_codes(result) == ["IM-226K-ALERT"]
    reason = next(reason for reason in result.reasons if "traspaso-pendiente" in reason)
    assert reason.endswith(
        "; si alguna es del puesto de la supervisora, anota "
        "puesto_supervisora:CO-OUT con registry_ops.py nota --append"
    )


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        pytest.param(lambda row: None, True, id="solo"),
        pytest.param(
            lambda row: row.update(nota="algo | puesto_supervisora:CO-OUT"),
            True,
            id="tramos",
        ),
        pytest.param(
            lambda row: row.update(nota="a | puesto_supervisora:CO-OUT | b"),
            True,
            id="medio",
        ),
        pytest.param(
            lambda row: row.update(nota="  puesto_supervisora:CO-OUT  "),
            True,
            id="espacios",
        ),
        pytest.param(
            lambda row: row.update(
                nota="puesto_supervisora:CO-OTRA | puesto_supervisora:CO-OUT"
            ),
            True,
            id="dos",
        ),
        pytest.param(lambda row: row.update(role="triaje"), True, id="triaje"),
        pytest.param(
            lambda row: row.update(
                reporta_a="thread-co-out", nota="puesto_supervisora:thread-co-out"
            ),
            True,
            id="thread",
        ),
        pytest.param(
            lambda row: row.update(nota="puesto_supervisora:CO-OTRA"),
            False,
            id="otro",
        ),
        pytest.param(
            lambda row: row.update(nota="xpuesto_supervisora:CO-OUT"),
            False,
            id="prefijo",
        ),
        pytest.param(
            lambda row: row.update(nota="puesto_supervisora:CO-OUT1"),
            False,
            id="sufijo",
        ),
        pytest.param(
            lambda row: row.update(nota="es puesto_supervisora:CO-OUT de hoy"),
            False,
            id="frase",
        ),
        pytest.param(
            lambda row: row.update(nota="PUESTO_SUPERVISORA:co-out"),
            False,
            id="mayusculas",
        ),
        pytest.param(
            lambda row: row.update(nota="puesto_supervisora: CO-OUT"),
            False,
            id="espacio-colon",
        ),
        pytest.param(lambda row: row.update(nota=""), False, id="vacia"),
        pytest.param(lambda row: row.pop("nota"), False, id="sin-clave"),
        pytest.param(lambda row: row.update(nota=None), False, id="none"),
        pytest.param(lambda row: row.update(nota=7), False, id="numero"),
        pytest.param(
            lambda row: row.update(nota=["puesto_supervisora:CO-OUT"]),
            False,
            id="lista",
        ),
        pytest.param(
            lambda row: row.update(
                reporta_a="thread-missing", nota="puesto_supervisora:thread-missing"
            ),
            False,
            id="otro-padre",
        ),
        pytest.param(
            lambda row: row.pop("celda_asignacion"),
            False,
            id="sin-celda",
        ),
        pytest.param(
            lambda row: row.update(
                celda_asignacion={
                    "orden": {"messageId": "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"}
                }
            ),
            False,
            id="uuid-invalido",
        ),
        pytest.param(
            lambda row: row.update(
                reporta_a="CO-ORQ", nota="puesto_supervisora:CO-ORQ"
            ),
            False,
            id="padre-orquestadora",
        ),
        pytest.param(
            lambda row: row.update(role="orquestadora"),
            False,
            id="rol-orquestadora",
        ),
    ],
)
def test_226k_twins_agree(mutate, expected) -> None:
    """Before: one toy row exercises one supervisor-marker edge case.

    During: load both production modules by path and evaluate the same row.
    After: both twins return the expected identity result.
    """
    row = _226k_supervisora_row("IM-226K-TWIN", "implantacion")
    identity = {
        "CO-OUT": {"role": "supervisora"},
        "CO-ORQ": {"role": "orquestadora"},
        "thread-co-out": {"role": "supervisora"},
    }
    mutate(row)
    post_relevo = _load_module()
    path = MODULE_PATH.with_name("flight_stall_check.py")
    spec = importlib.util.spec_from_file_location("flight_stall_check_reference", path)
    assert spec is not None and spec.loader is not None
    flight_stall = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(flight_stall)
    assert post_relevo._is_supervisora_puesto(row, identity) is expected
    assert flight_stall._is_supervisora_puesto(row, identity) is expected


def test_226k_odd_notes_do_not_break_the_tick(tmp_path, monkeypatch, _t3_store) -> None:
    """Before: three outgoing rows have absent, null, and numeric notes.

    During: run one detector tick.
    After: all three are claimed and no malformed note raises an exception.
    """
    rows = [
        _226k_supervisora_row("IM-226K-MISSING", "implantacion", note_marker=False),
        _226k_supervisora_row("IM-226K-NONE", "implantacion", note=None),
        _226k_supervisora_row("IM-226K-NUMBER", "implantacion", note=7),
    ]
    result = _226k_pending_result(tmp_path, monkeypatch, _t3_store, rows)
    assert _226k_pending_codes(result) == [
        "IM-226K-MISSING",
        "IM-226K-NONE",
        "IM-226K-NUMBER",
    ]


def test_226k_real_shape_claims_only_unattended(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """Before: realistic IM/TR rows mix ordinary notes and the exact marker.

    During: evaluate the transfer tick.
    After: only the two unattended IM rows are claimed.
    """
    rows = [
        _226k_supervisora_row("IM-808-1", "implantacion", note="seguimiento"),
        _226k_supervisora_row("IM-825-1", "implantacion", note="nota corriente"),
        _226k_supervisora_row(
            "TR-878-1", "triaje", note="seguimiento | puesto_supervisora:CO-OUT"
        ),
        _226k_supervisora_row(
            "TR-879-1", "triaje", note="nota corriente | puesto_supervisora:CO-OUT"
        ),
    ]
    result = _226k_pending_result(tmp_path, monkeypatch, _t3_store, rows)
    assert _226k_pending_codes(result) == ["IM-808-1", "IM-825-1"]


def test_226k_unmarked_row_counts_as_created_capacity(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """Before: an IM after activation lacks the written supervisor marker.

    During: evaluate the created-after capacity rule.
    After: it is not removed from coordinator capacity.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    registry["sessions"][0]["role"] = "supervisora"
    registry["sessions"].append(
        _226k_supervisora_row("IM-226K-CREATED", "implantacion", note_marker=False)
        | {"reporta_a": "CO-IN", "started": "2026-11-16T17:08:00+00:00"}
    )
    _write_json(flight / "session_registry.json", registry)
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)
    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    assert "sin IM/TR creados tras el ACTIVO con reporta_a" not in result.reasons


def test_226k_p10_names_the_marker_and_views_are_fresh() -> None:
    """Before: P10 and its generated views are the repository artifacts.

    During: check the marker wording and invoke the view freshness checker.
    After: P10 names the marker once and the checker exits successfully.
    """
    root = MODULE_PATH.parents[2]
    p10 = next(
        line
        for line in (root / ".agent" / "rules" / "common" / "vuelo_pilares.md")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith("| P10 |")
    )
    marker = (
        "es un UUID valido y su nota lleva el tramo exacto "
        "puesto_supervisora:<reporta_a> (WOT-2026-226k); esas filas no computan"
    )
    assert p10.count(marker) == 1
    result = subprocess.run(
        [sys.executable, "scripts/flight/check_pilares_views_fresh.py", "--check"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0


def test_invalid_uuid_marker_still_counts_as_coordinator_capacity(
    tmp_path, monkeypatch, _t3_store
):
    """A supervisora parent with an invalid marker does not exclude the TR."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    next(item for item in registry["sessions"] if item["code"] == "CO-OUT")["role"] = (
        "supervisora"
    )
    registry["sessions"].append(
        {
            "code": "TR-INVALID",
            "role": "triaje",
            "threadId": "thread-tr-invalid",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
            "celda_asignacion": {
                "orden": {"messageId": "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"}
            },
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert any("TR-INVALID" in reason for reason in result.reasons)


def test_non_supervisora_parent_still_counts_as_coordinator_capacity(
    tmp_path, monkeypatch, _t3_store
):
    """A valid marker under a non-supervisora parent does not exclude the TR."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    registry["sessions"].append(
        {
            "code": "TR-NORMAL-PARENT",
            "role": "triaje",
            "threadId": "thread-tr-normal-parent",
            "started": "2026-11-16T16:30:00+00:00",
            "status": "ACTIVA",
            "reporta_a": "CO-OUT",
            "celda_asignacion": {
                "orden": {"messageId": "bbab7047-daf1-4639-8171-c5484e869ed2"}
            },
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert any("TR-NORMAL-PARENT" in reason for reason in result.reasons)


@pytest.mark.parametrize(
    "invalid_overrides",
    [
        {"a": "thread-wrong"},
        {"resultado": "fallido"},
        {"mensaje_id": "traspaso-IM-HEREDADO-CO-IN-incorrecto"},
        {"a": None},
    ],
)
def test_traspaso_sin_aviso_requires_valid_notice_row(
    tmp_path, monkeypatch, _t3_store, invalid_overrides
):
    """D-04/H8: every transfer notice field must match the real recipient."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    inherited = registry["sessions"][1]
    inherited.update(
        {
            "code": "IM-HEREDADO",
            "threadId": "thread-im-heredado",
            "started": "2026-11-16T16:00:00+00:00",
            "reporta_a": "CO-IN",
        }
    )
    _write_json(flight / "session_registry.json", registry)
    _store_thread(_t3_store, "thread-co-out", settled=True)
    row = {
        "mensaje_id": "traspaso-IM-HEREDADO-CO-IN",
        "a": "thread-im-heredado",
        "resultado": "enviado",
    }
    row.update(invalid_overrides)
    _write_jsonl(ops / "comms_ledger.jsonl", [row])
    _write_jsonl(
        flight / "registry_changes.jsonl",
        [
            {
                "change": "traspaso",
                "detail": (
                    "code=IM-HEREDADO reporta_a CO-OUT -> CO-IN "
                    "mensaje_id=traspaso-IM-HEREDADO-CO-IN"
                ),
            }
        ],
    )
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    pending = next(call for call in calls if "traspaso-sin-aviso" in call[0][0])
    assert pending[1]["level"] == "AVISO"


@pytest.mark.parametrize("ledger_side", ["flight", "ops"])
@pytest.mark.parametrize("malformed_line", ["not-json\n", "[]\n"])
def test_malformed_transfer_ledger_fails_closed(
    tmp_path, monkeypatch, _t3_store, ledger_side, malformed_line
):
    """D-04/H8: malformed ledger content remains a measurement error anywhere."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    _prepare_transferred_inherited(flight, registry, _t3_store)
    ledger_dir = flight if ledger_side == "flight" else ops
    if ledger_side == "flight":
        (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    (ledger_dir / "comms_ledger.jsonl").write_text(malformed_line, encoding="utf-8")
    monkeypatch.setattr(module, "_alert", lambda *args, **kwargs: 0)

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 2
    assert "no medible" in result.message


@pytest.mark.parametrize(
    ("ledger_location", "same_dir"),
    [("flight", False), ("ops", False), ("flight", True)],
)
def test_heredados_traspasados_y_avisados_no_trigger_created_after(
    tmp_path, monkeypatch, _t3_store, ledger_location, same_dir
):
    """D-04/H7: either ledger, including one shared path, satisfies the notice."""
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    _prepare_transferred_inherited(flight, registry, _t3_store)
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    effective_ops = flight if same_dir else ops
    ledger_dir = flight if same_dir or ledger_location == "flight" else ops
    _write_jsonl(
        ledger_dir / "comms_ledger.jsonl",
        [
            {
                "mensaje_id": f"traspaso-{code}-CO-IN",
                "a": thread_id,
                "resultado": "enviado",
            }
            for code, thread_id in (
                ("IM-HEREDADO-1", "thread-im-heredado-1"),
                ("IM-HEREDADO-2", "thread-im-heredado-2"),
            )
        ],
    )
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )

    result = module.evaluate(
        flight, effective_ops, backlog, now="2026-11-16T17:20:00+00:00"
    )

    assert result.rc == 0
    assert "sin IM/TR creados tras el ACTIVO" not in result.message
    assert calls == []


def test_alert_dry_run_forwards_dry_to_every_event(tmp_path, monkeypatch):
    """The CLI flag makes the shared alert event a dry-run."""
    module = _load_module()
    _flight, ops, _backlog, _ = _fixture(tmp_path)
    events = []

    class Alerts:
        """Minimal event backend recording the dry flag without a toast."""

        def configure(self, value):
            self.value = value

        def event(self, *args, **kwargs):
            events.append((args, kwargs))
            return 0

    alerts = Alerts()
    real_load = module._load_sibling
    monkeypatch.setattr(
        module,
        "_load_sibling",
        lambda name: alerts if name == "comms_alert.py" else real_load(name),
    )

    assert module._alert("dry-key", "dry-message", ops, "CO-IN", dry=True) == 0
    assert events[0][0][5] is True


def _530a_detail(code, *, incoming="CO-IN", outgoing="CO-OUT", exempt=False):
    detail = (
        f"code={code} reporta_a {outgoing} -> {incoming} "
        f"mensaje_id=traspaso-{code}-{incoming}"
    )
    return detail + (" aviso=EXENTO" if exempt else "")


def _530a_post_fixture(tmp_path, monkeypatch, store, details, notice_codes=()):
    """Build the 530a fixture and remove the legacy helper duplicate row."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    _prepare_transferred_inherited(flight, registry, store)
    unique_sessions = []
    seen_codes = set()
    for item in registry["sessions"]:
        code = item.get("code")
        if code in seen_codes:
            continue
        seen_codes.add(code)
        unique_sessions.append(item)
    registry["sessions"] = unique_sessions
    _write_json(flight / "session_registry.json", registry)
    _write_jsonl(
        flight / "registry_changes.jsonl",
        [{"change": "traspaso", "detail": detail} for detail in details],
    )
    _write_jsonl(
        ops / "comms_ledger.jsonl",
        [
            {
                "mensaje_id": f"traspaso-{code}-CO-IN",
                "a": f"thread-{code.lower()}",
                "resultado": "enviado",
            }
            for code in notice_codes
        ],
    )
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )
    return module, flight, ops, backlog, registry, calls


def test_530a_t06_exempt_for_incoming_is_not_reported(tmp_path, monkeypatch, _t3_store):
    module, flight, ops, backlog, _registry, calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [
            _530a_detail("IM-HEREDADO-1", exempt=True),
            _530a_detail("IM-HEREDADO-2"),
        ],
        ["IM-HEREDADO-2"],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0
    assert result.reasons == ()
    assert calls == []


def test_530a_t07_mark_for_another_incoming_does_not_count(
    tmp_path, monkeypatch, _t3_store
):
    module, flight, ops, backlog, _registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [
            _530a_detail("IM-HEREDADO-1", incoming="CO-B", exempt=True),
            _530a_detail("IM-HEREDADO-2"),
        ],
        ["IM-HEREDADO-2"],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-HEREDADO-1",)


def test_530a_t08_exempt_before_and_transferred_today_without_mark(
    tmp_path, monkeypatch, _t3_store
):
    module, flight, ops, backlog, _registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [
            _530a_detail("IM-HEREDADO-1", incoming="CO-B", exempt=True),
            _530a_detail("IM-HEREDADO-1"),
            _530a_detail("IM-HEREDADO-2"),
        ],
        ["IM-HEREDADO-2"],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-HEREDADO-1",)


def test_530a_t09_back_to_the_same_incoming_without_mark(
    tmp_path, monkeypatch, _t3_store
):
    module, flight, ops, backlog, _registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [
            _530a_detail("IM-HEREDADO-1", exempt=True),
            _530a_detail("IM-HEREDADO-1", incoming="CO-B"),
            _530a_detail("IM-HEREDADO-1"),
            _530a_detail("IM-HEREDADO-2"),
        ],
        ["IM-HEREDADO-2"],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-HEREDADO-1",)


def test_530a_t10_old_line_without_mark_nor_notice(tmp_path, monkeypatch, _t3_store):
    module, flight, ops, backlog, _registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [_530a_detail("IM-HEREDADO-1"), _530a_detail("IM-HEREDADO-2")],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-HEREDADO-1, IM-HEREDADO-2",)


def test_530a_t11_im_1_is_not_im_10(tmp_path, monkeypatch, _t3_store):
    module, flight, ops, backlog, registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [],
    )
    first = next(
        item for item in registry["sessions"] if item["code"] == "IM-HEREDADO-1"
    )
    second = next(
        item for item in registry["sessions"] if item["code"] == "IM-HEREDADO-2"
    )
    first.update({"code": "IM-1", "threadId": "thread-im-1"})
    second.update({"code": "IM-10", "threadId": "thread-im-10"})
    _write_json(flight / "session_registry.json", registry)
    _write_jsonl(
        flight / "registry_changes.jsonl",
        [
            {"change": "traspaso", "detail": _530a_detail("IM-1")},
            {"change": "traspaso", "detail": _530a_detail("IM-10", exempt=True)},
        ],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-1",)


def test_530a_t12_rc0_names_the_exempt_sessions(tmp_path, monkeypatch, _t3_store):
    module, flight, ops, backlog, _registry, calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [
            _530a_detail("IM-HEREDADO-2", exempt=True),
            _530a_detail("IM-HEREDADO-1", exempt=True),
        ],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 0
    assert (
        result.message
        == "OK: relevo atendido; exentas de aviso: IM-HEREDADO-1, IM-HEREDADO-2"
    )
    assert calls == []


def test_530a_t13_rc1_names_exempt_outside_reasons_and_alerts(
    tmp_path, monkeypatch, _t3_store
):
    module, flight, ops, backlog, _registry, calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [_530a_detail("IM-HEREDADO-1", exempt=True), _530a_detail("IM-HEREDADO-2")],
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 1
    assert result.reasons == ("traspaso-sin-aviso: IM-HEREDADO-2",)
    assert "; exentas de aviso: IM-HEREDADO-1; comando: " in result.message
    assert result.message.count("IM-HEREDADO-1") == 1
    assert all("IM-HEREDADO-1" not in reason for reason in result.reasons)
    assert calls
    alert_text = " ".join(args[1] for args, _kwargs in calls)
    assert "IM-HEREDADO-1" not in alert_text
    assert "exentas" not in alert_text


def test_530a_t14_without_exempt_the_message_is_todays(
    tmp_path, monkeypatch, _t3_store
):
    ok_module, ok_flight, ok_ops, ok_backlog, _registry, _calls = _530a_post_fixture(
        tmp_path / "ok",
        monkeypatch,
        _t3_store,
        [_530a_detail("IM-HEREDADO-1"), _530a_detail("IM-HEREDADO-2")],
        ["IM-HEREDADO-1", "IM-HEREDADO-2"],
    )
    ok_result = ok_module.evaluate(
        ok_flight, ok_ops, ok_backlog, now="2026-11-16T17:20:00+00:00"
    )
    assert ok_result.rc == 0
    assert ok_result.message == "OK: relevo atendido"

    missing_module, missing_flight, missing_ops, missing_backlog, _registry, _calls = (
        _530a_post_fixture(
            tmp_path / "missing",
            monkeypatch,
            _t3_store,
            [_530a_detail("IM-HEREDADO-1"), _530a_detail("IM-HEREDADO-2")],
        )
    )
    missing_result = missing_module.evaluate(
        missing_flight,
        missing_ops,
        missing_backlog,
        now="2026-11-16T17:20:00+00:00",
    )
    assert missing_result.rc == 1
    assert missing_result.message == (
        "post-relevo-CO-IN; traspaso-sin-aviso: IM-HEREDADO-1, IM-HEREDADO-2; "
        f"CO-IN: traspaso-sin-aviso: IM-HEREDADO-1, IM-HEREDADO-2; comando: "
        f"python scripts/flight/post_relevo_check.py --flight-dir {missing_flight} "
        f"--ops-dir {missing_ops} --backlog {missing_backlog} --store {_t3_store} "
        "--now 2026-11-16T17:20:00+00:00"
    )


def test_530a_t15_unreadable_change_log_is_rc_2(tmp_path, monkeypatch, _t3_store):
    module, flight, ops, backlog, _registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [_530a_detail("IM-HEREDADO-1")],
    )
    valid = json.dumps({"change": "traspaso", "detail": _530a_detail("IM-HEREDADO-1")})
    (flight / "registry_changes.jsonl").write_bytes(
        (valid + "\nnot-json\n").encode("utf-8")
    )

    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")

    assert result.rc == 2
    assert "registry_changes ilegible" in result.message


def test_530a_t16_what_the_transfer_writes_the_check_reads(
    tmp_path, monkeypatch, _t3_store
):
    module, flight, ops, backlog, registry, _calls = _530a_post_fixture(
        tmp_path,
        monkeypatch,
        _t3_store,
        [_530a_detail("IM-HEREDADO-1"), _530a_detail("IM-HEREDADO-2")],
        ["IM-HEREDADO-2"],
    )
    for item in registry["sessions"]:
        if item["code"] in {"IM-HEREDADO-1", "IM-HEREDADO-2"}:
            item["reporta_a"] = "CO-OUT"
    _write_json(flight / "session_registry.json", registry)
    (flight / "registry_changes.jsonl").unlink()
    command = [
        sys.executable,
        str(
            Path(__file__).resolve().parents[2]
            / "scripts"
            / "flight"
            / "registry_ops.py"
        ),
        "traspaso",
        "--de",
        "CO-OUT",
        "--a",
        "CO-IN",
        "--by",
        "tester",
        "--reason",
        "handoff",
        "--apply",
        "--sin-aviso",
        "IM-HEREDADO-1",
        "--registry",
        str(flight / "session_registry.json"),
        "--roster",
        str(flight / "flight_roster.json"),
        "--comms-ledger",
        str(ops / "comms_ledger.jsonl"),
    ]
    transfer = subprocess.run(command, capture_output=True, text=True, check=False)

    assert transfer.returncode == 0, transfer.stderr
    result = module.evaluate(flight, ops, backlog, now="2026-11-16T17:20:00+00:00")
    assert result.rc == 0
    assert result.message == "OK: relevo atendido; exentas de aviso: IM-HEREDADO-1"


_146Z_MISSING = object()


def _146z_relevo(tmp_path, monkeypatch, store, supervisor=_146Z_MISSING):
    """Build a healthy measurable relevo fixture for WOT-2026-146z.

    Before: ``tmp_path`` is an isolated directory and ``supervisor`` describes
        the roster supervisor variant for the case.
    During: materialize CO-OUT, two healthy incoming IMs, and a toy T3 store;
        run one clean baseline tick with the alert double installed.
    After: return the module, paths, registry, and captured alert calls.
    """
    module = _load_module()
    flight, ops, backlog, registry = _fixture(tmp_path)
    _add_relevo_rows(registry)
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    if supervisor is not _146Z_MISSING:
        roster["active_roles"]["supervisor"] = supervisor
    _write_json(flight / "flight_roster.json", roster)
    _write_json(flight / "session_registry.json", registry)
    _store_thread(store, "thread-co-out", settled=False)
    _write_jsonl(flight / "registry_changes.jsonl", [])
    (ops / "comms_ledger.jsonl").write_text("", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        module, "_alert", lambda *args, **kwargs: calls.append((args, kwargs)) or 0
    )
    baseline = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=store
    )
    assert baseline.rc == 0
    calls.clear()
    return module, flight, ops, backlog, registry, calls


def _146z_parent(registry, store, code, thread_id=None):
    """Append one supervisor parent row to a WOT-2026-146z registry.

    Before: ``registry`` is the mutable toy registry and ``store`` is its
        isolated T3 projection.
    During: append a supervisor parent and settle non-current parent threads.
    After: return no value; the registry and projection contain the parent row.
    """
    parent_thread = thread_id or f"thread-{code.casefold()}"
    if code != "CO-SUP":
        _store_thread(store, parent_thread, settled=True)
    registry["sessions"].append(
        {
            "code": code,
            "role": "supervisora",
            "threadId": parent_thread,
            "started": "2026-11-16T15:00:00+00:00",
            "status": "ACTIVA",
        }
    )


def test_146z_m09a_puesto_residue_claims_active_and_paused_only(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """M-09a: old-post live rows are claimed exactly.

    Before: the old supervisor owns active, paused, and delivered post rows.
    During: evaluate the residue with the current supervisor set to CO-OUT.
    After: only the active and paused codes are reported and the registry stays byte-identical.
    """
    module, flight, ops, backlog, registry, calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, {"session_code": "CO-OUT"}
    )
    _146z_parent(registry, _t3_store, "CO-OLD")
    registry["sessions"].extend(
        [
            _226k_supervisora_row("IM-146Z-A", "implantacion")
            | {"reporta_a": "CO-OLD", "nota": "puesto_supervisora:CO-OLD"},
            _226k_supervisora_row("TR-146Z-B", "triaje")
            | {
                "reporta_a": "CO-OLD",
                "status": "PAUSADA",
                "nota": "puesto_supervisora:CO-OLD",
            },
            _226k_supervisora_row("IM-146Z-DONE", "implantacion")
            | {
                "reporta_a": "CO-OLD",
                "status": "ENTREGADA",
                "nota": "puesto_supervisora:CO-OLD",
            },
        ]
    )
    _write_json(flight / "session_registry.json", registry)
    before = (flight / "session_registry.json").read_bytes()

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )

    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    assert result.rc == 1
    assert result.reasons == (
        "puesto-sin-trasladar: IM/TR vivos del puesto de la supervisora "
        "cuyo padre no es la vigente IM-146Z-A, TR-146Z-B",
    )
    assert [args[0] for args, _kwargs in calls].count(key) == 1
    assert (flight / "session_registry.json").read_bytes() == before


def test_146z_m09b_current_supervisor_parent_by_code_and_thread_is_clean(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """M-09b: code and thread parent identities are accepted.

    Before: two marked rows report to the current supervisor by code and thread.
    During: evaluate the residue after asserting both rows are valid post rows.
    After: the detector returns rc 0 without the residue alert key.
    """
    module, flight, ops, backlog, registry, calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, {"session_code": "CO-SUP"}
    )
    _146z_parent(registry, _t3_store, "CO-SUP", "thread-co-sup")
    code_row = _226k_supervisora_row("IM-146Z-CODE", "implantacion")
    thread_row = _226k_supervisora_row("TR-146Z-THREAD", "triaje")
    code_row.update({"reporta_a": "CO-SUP", "nota": "puesto_supervisora:CO-SUP"})
    thread_row.update(
        {
            "reporta_a": "thread-co-sup",
            "nota": "puesto_supervisora:thread-co-sup",
        }
    )
    registry["sessions"].extend([code_row, thread_row])
    _write_json(flight / "session_registry.json", registry)
    identity = module._supervisora_identity(registry["sessions"])
    assert module._is_supervisora_puesto(code_row, identity)
    assert module._is_supervisora_puesto(thread_row, identity)

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )

    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    assert result.rc == 0
    assert not any(args[0] == key for args, _kwargs in calls)


@pytest.mark.parametrize(
    "supervisor",
    [_146Z_MISSING, None, {"session_code": ""}],
    ids=["missing", "none", "blank"],
)
def test_146z_m09c_missing_supervisor_claims_even_when_parent_is_outgoing(
    tmp_path, monkeypatch, _t3_store, supervisor
) -> None:
    """M-09c: an unmeasured roster supervisor claims all.

    Before: the marked row reports to the outgoing supervisor and the roster
        supervisor is missing, null, or blank.
    During: evaluate each roster variant with the outgoing row settled.
    After: the row is reported under the residue key with rc 1.
    """
    module, flight, ops, backlog, registry, calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, supervisor
    )
    next(item for item in registry["sessions"] if item["code"] == "CO-OUT").update(
        {"role": "supervisora", "status": "ASENTADA"}
    )
    registry["sessions"].append(
        _226k_supervisora_row("TR-146Z-NOSUP", "triaje")
        | {"nota": "puesto_supervisora:CO-OUT"}
    )
    _write_json(flight / "session_registry.json", registry)

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )

    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    assert result.rc == 1
    assert result.reasons == (
        "puesto-sin-trasladar: IM/TR vivos del puesto de la supervisora "
        "cuyo padre no es la vigente TR-146Z-NOSUP",
    )
    assert [args[0] for args, _kwargs in calls].count(key) == 1


def test_146z_m09d_unmeasured_outgoing_still_claims_post_residue(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """M-09d: residue is independent of outgoing measurement.

    Before: the incoming row has no supersedes relation or predecessor thread.
    During: assert the outgoing code is unmeasurable, then evaluate the residue.
    After: the complete hand-written residue reason is reported with rc 1.
    """
    module, flight, ops, backlog, registry, calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, {"session_code": "CO-SUP"}
    )
    incoming = next(item for item in registry["sessions"] if item["code"] == "CO-IN")
    incoming.pop("supersedes")
    _146z_parent(registry, _t3_store, "CO-OLD")
    registry["sessions"].append(
        _226k_supervisora_row("IM-146Z-UNMEASURED", "implantacion")
        | {"reporta_a": "CO-OLD", "nota": "puesto_supervisora:CO-OLD"}
    )
    _write_json(flight / "session_registry.json", registry)
    roster = json.loads((flight / "flight_roster.json").read_text(encoding="utf-8"))
    assert module._outgoing_code(registry, incoming, roster) is None

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )

    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    assert result.rc == 1
    assert result.reasons == (
        "puesto-sin-trasladar: IM/TR vivos del puesto de la supervisora "
        "cuyo padre no es la vigente IM-146Z-UNMEASURED",
    )
    assert [args[0] for args, _kwargs in calls].count(key) == 1


@pytest.mark.parametrize(
    ("state_age", "acked", "expected"),
    [
        (None, False, "AVISO"),
        (899, False, "AVISO"),
        (900, False, "URGENTE"),
        (900, True, "AVISO"),
    ],
    ids=["new", "before-900", "at-900", "at-900-acked"],
)
def test_146z_m10a_puesto_residue_alert_level_uses_900_second_window(
    tmp_path, monkeypatch, _t3_store, state_age, acked, expected
) -> None:
    """M-10a: residue alert level follows shared state age.

    Before: shared alert state is absent, younger than 900 seconds, exactly 900,
        or acknowledged at exactly 900 seconds.
    During: evaluate the same residue case for each state variant.
    After: rc is 1 and the captured alert level matches the expected threshold.
    """
    module, flight, ops, backlog, registry, calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, {"session_code": "CO-IN"}
    )
    _146z_parent(registry, _t3_store, "CO-OLD")
    registry["sessions"].append(
        _226k_supervisora_row("TR-146Z-LEVEL", "triaje")
        | {"reporta_a": "CO-OLD", "nota": "puesto_supervisora:CO-OLD"}
    )
    _write_json(flight / "session_registry.json", registry)
    observed = module._parse_ts("2026-11-16T17:20:00+00:00").timestamp()
    if state_age is not None:
        _write_json(
            ops / "comms_alert_state.json",
            {
                "event:post-relevo-CO-IN-puesto-sin-trasladar": {
                    "level": "AVISO",
                    "first": observed - state_age,
                    "last": observed - state_age,
                    "n": 1,
                    "acked": acked,
                }
            },
        )

    result = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )

    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    pending = [call for call in calls if call[0][0] == key]
    assert result.rc == 1
    assert len(pending) == 1
    assert pending[0][1]["level"] == expected


def test_146z_m10b_corrected_parent_resolves_puesto_residue(
    tmp_path, monkeypatch, _t3_store
) -> None:
    """M-10b: correction resolves exactly the residue key.

    Before: a marked row reports to an old supervisor and activates the residue.
    During: correct its parent and marker to CO-SUP, then resolve stale state.
    After: only the residue key is resolved and it is absent from active state.
    """
    module, flight, ops, backlog, registry, _calls = _146z_relevo(
        tmp_path, monkeypatch, _t3_store, {"session_code": "CO-SUP"}
    )
    _146z_parent(registry, _t3_store, "CO-OLD")
    _146z_parent(registry, _t3_store, "CO-SUP")
    row = _226k_supervisora_row("IM-146Z-FIX", "implantacion")
    row.update({"reporta_a": "CO-OLD", "nota": "puesto_supervisora:CO-OLD"})
    registry["sessions"].append(row)
    _write_json(flight / "session_registry.json", registry)
    first = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:20:00+00:00", store=_t3_store
    )
    key = "post-relevo-CO-IN-puesto-sin-trasladar"
    assert first.rc == 1
    state_after_first = json.loads(
        (ops / "post_relevo_state.json").read_text(encoding="utf-8")
    )
    assert key in state_after_first["active"]

    row.update({"reporta_a": "CO-SUP", "nota": "puesto_supervisora:CO-SUP"})
    _write_json(flight / "session_registry.json", registry)
    identity = module._supervisora_identity(registry["sessions"])
    assert module._is_supervisora_puesto(row, identity)
    resolved = []
    monkeypatch.setattr(
        module, "_resolve", lambda value, _ops: resolved.append(value) or 0
    )
    second = module.evaluate(
        flight, ops, backlog, now="2026-11-16T17:21:00+00:00", store=_t3_store
    )

    state_after_second = json.loads(
        (ops / "post_relevo_state.json").read_text(encoding="utf-8")
    )
    assert second.rc == 0
    assert resolved == [key]
    assert key not in state_after_second["active"]
